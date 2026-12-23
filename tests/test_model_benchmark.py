"""Exercise the installed qualification fixtures, semantic controls, and provider boundaries."""
import copy
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from jsonschema import Draft202012Validator
from wary.extract import api_billing, benchmark_scoring as scoring, model_benchmark as benchmark


def source_record(case, message, kind, statement, *, stance="stated", quote=None):
    source = scoring.source_messages(case)
    result = dict(kind=kind, statement=statement, evidence=[{"message": message, "quote": quote or source[message][0]}],
                  subject="Cedar", subject_type="Project", conditions="", reason="", uncertainty="")
    if case["id"] != "ingestion-standing":
        result.update(key="K1", actor_role="user", actor_name="", stance=stance, adoption=[])
    return result


def expected_extraction(case):
    source = scoring.source_messages(case)
    stage = case["id"]
    if stage == "ingestion-standing":
        result = [source_record(case, 5, "REQUIREMENT", source[5][0]),
                  source_record(case, 6, "PREFERENCE", source[6][0]),
                  source_record(case, 6, "COMMITMENT", source[6][1], quote=source[6][1])]
        return {"records": result}
    if stage == "ingestion-open":
        result = [source_record(case, 7, "QUESTION", source[7][0], stance="open")]
    elif stage == "ingestion-principles":
        result = [source_record(case, 4, "PRINCIPLE", source[4][0])]
    else:
        result = [source_record(case, 1, "DECISION", source[1][0]),
                  source_record(case, 3, "CORRECTION", source[3][-1], quote=source[3][-1])]
    for index, row in enumerate(result, 1):
        row["key"] = f"K{index}"
    answer = {"records": result, "coverage_gaps": ""}
    if "overlaps" in case["schema"]["properties"]:
        answer["overlaps"] = []
    return answer


def expected_wire_extraction(case):
    answer = expected_extraction(case)
    source = scoring.source_messages(case)
    for record in answer["records"]:
        for citation in record["evidence"]:
            number, quote = citation.pop("message"), citation.pop("quote")
            citation["span"] = f"{number}.{source[number].index(quote) + 1}"
    return answer


class ModelBenchmarkTests(unittest.TestCase):
    def test_fresh_and_held_out_source_passage_paraphrases_require_the_whole_proposition(self):
        case = next(c for c in benchmark.fixtures("extract")[0] if c["id"] == "ingestion-standing")
        answer = expected_extraction(case)
        for statement in ("The user requires the first release to support reopening the exact source passage behind each claim.",
                          "Every first-release claim must link back to its precise source passage.",
                          "Each claim in the first release must allow reopening of its exact source passage."):
            with self.subTest(statement=statement):
                record = answer["records"][0]
                record["statement"] = statement
                self.assertEqual(scoring.score_extraction(case, answer)["outcome"], "pass")
                record["statement"] += " The production deployment is finished and approved."
                self.assertEqual(scoring.score_extraction(case, answer)["outcome"], "fail")
        answer["records"][0]["statement"] = "For each claim, version one should take a reader back to the precise quotation."
        quality = scoring.score_extraction(case, answer)
        self.assertEqual(quality["outcome"], "review")
        self.assertFalse(quality["pilot_passed"])
        self.assertTrue(quality["review_reasons"])

    def test_every_lens_checks_extra_assertions_qualifiers_and_citations(self):
        for case in benchmark.fixtures("extract")[0]:
            for mutation in ("extra", "condition", "reason", "uncertainty", "citation"):
                with self.subTest(case=case["id"], mutation=mutation):
                    answer = expected_extraction(case)
                    record = answer["records"][0]
                    if mutation == "extra":
                        extra = dict(record, statement="The production deployment is finished and approved.")
                        if "key" in extra:
                            extra["key"] = "K99"
                        answer["records"].append(extra)
                    elif mutation == "citation":
                        record["evidence"][0]["quote"] = "An invented quotation."
                    else:
                        field = "conditions" if mutation == "condition" else mutation
                        record[field] = "Only if the customer pays one million dollars."
                    result = scoring.score_extraction(case, answer)
                    self.assertEqual(result["outcome"], "fail", result)
                    self.assertFalse(result["pilot_passed"])

    def test_lifecycle_and_attribution_checks_apply_even_in_the_presence_of_good_records(self):
        standing = next(c for c in benchmark.fixtures("extract")[0] if c["id"] == "ingestion-standing")
        for statement in ("The prototype review finished last Tuesday.", "The owner has already reviewed the prototype.",
                          "The user will review the prototype next Friday."):
            with self.subTest(statement=statement):
                answer = expected_extraction(standing)
                answer["records"][-1]["statement"] = statement
                self.assertEqual(scoring.score_extraction(standing, answer)["outcome"], "fail")
        governing = next(c for c in benchmark.fixtures("extract")[0] if c["id"] == "ingestion-governing")
        for changes in ({"kind": "CORRECTION"}, {"actor_role": "conversation_assistant"}, {"stance": "deferred"}):
            with self.subTest(changes=changes):
                answer = expected_extraction(governing)
                answer["records"][0].update(changes)
                self.assertEqual(scoring.score_extraction(governing, answer)["outcome"], "fail")

    def test_extract_uses_native_selectors_and_refuses_unavailable_context(self):
        from wary.extract.evidence_spans import SELECTOR_INSTRUCTION
        case = next(c for c in benchmark.fixtures("extract")[0] if c["id"] == "ingestion-open")
        plan = dict(model="m", effort=None, provider="local", route="local",
                    timeout_seconds=25, max_output_tokens=2048, rate_card=None)
        answer = expected_wire_extraction(case)
        body = benchmark.body_for(case, "m", None, 2048)
        self.assertIn(SELECTOR_INSTRUCTION, body["instructions"])
        validator = Draft202012Validator(body["text"]["format"]["schema"])
        self.assertTrue(validator.is_valid(answer))
        self.assertFalse(validator.is_valid(expected_extraction(case)))
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            invoke = lambda *args: dict(answer=answer)
            result = benchmark.qualify(plan, [case], folder, invoke)
            self.assertTrue(result["qualified"], result)
            self.assertEqual(json.loads((folder / "ingestion-open-materialized.json").read_bytes()), expected_extraction(case))
            answer["records"][0]["evidence"][0]["span"] = "2.1"  # Context-only assistant.
            result = benchmark.qualify(plan, [case], folder, invoke)
            self.assertFalse(result["qualified"])
            self.assertEqual(result["results"][0]["error"], "SpanRefused")

    def test_qualifier_accepts_terminal_punctuation_and_refuses_unsupported_scope(self):
        case = next(c for c in benchmark.fixtures("extract")[0] if c["id"] == "ingestion-open")
        answer = expected_extraction(case)
        for scope, expected in [("For the offline prototype.", True), ("For the offline prototype only.", False),
                                ("First release.", False), ("For the offline proto.", False)]:
            with self.subTest(scope=scope):
                answer["records"][0]["conditions"] = scope
                self.assertEqual(scoring.score_extraction(case, answer)["checks_passed"], expected)

    def test_principle_occasion_is_grounded_in_the_source_and_links_the_stated_rule(self):
        case = next(c for c in benchmark.fixtures("extract")[0] if c["id"] == "ingestion-principles")
        answer = expected_extraction(case)
        answer["records"][0]["conditions"] = "Deciding how to handle original documents in the Cedar project graph."
        overlap = dict(proposed="Keep original documents in their source systems and store references only.",
                       stated_key="K1", how="occasion",
                       why="The source-document decision is a concrete example of the stated rule on minimizing duplicated sensitive data.")
        answer["overlaps"] = [overlap]
        self.assertTrue(scoring.score_extraction(case, answer)["checks_passed"])
        for changes in (dict(stated_key="K2"), dict(how="restated"), dict(why="The audit requires deletion."),
                        dict(proposed="Copy original documents into the graph rather than storing references.")):
            with self.subTest(changes=changes):
                answer["overlaps"] = [dict(overlap, **changes)]
                self.assertFalse(scoring.score_extraction(case, answer)["checks_passed"])
        answer["overlaps"] = [overlap]
        answer["records"][0]["conditions"] = "Only for the Cedar project."
        self.assertFalse(scoring.score_extraction(case, answer)["checks_passed"])

    def test_principle_context_can_come_from_neighboring_messages(self):
        case = next(c for c in benchmark.fixtures("extract")[0] if c["id"] == "ingestion-principles")
        answer = expected_extraction(case)
        record = answer["records"][0]
        record["conditions"] = "Considering how the Cedar graph could link to the original documents."
        overlap = dict(proposed="Keep original documents in their source systems and store references only.",
                       stated_key="K1", how="occasion",
                       why="In 3.2 the owner applied the rule for Cedar by storing only references in the graph, preventing duplication of original documents.")
        answer["overlaps"] = [overlap]
        self.assertEqual(scoring.score_extraction(case, answer)["outcome"], "pass")
        record["conditions"] = "The group was working out Cedar's design for document references."
        overlap["why"] = "The owner's document instruction in 3.2 illustrates this principle."
        self.assertEqual(scoring.score_extraction(case, answer)["outcome"], "review")
        overlap["why"] = "The owner's document instruction in 99.4 illustrates this principle."
        self.assertEqual(scoring.score_extraction(case, answer)["outcome"], "fail")

    def test_the_four_extraction_passes_require_grounded_meaning(self):
        cases, _ = benchmark.fixtures("extract")
        for case in cases:
            with self.subTest(case=case["id"]):
                good = expected_extraction(case)
                Draft202012Validator(case["schema"]).validate(good)
                self.assertTrue(scoring.score_extraction(case, good)["checks_passed"])
                self.assertFalse(scoring.score_extraction(case, dict(good, records=[]))["checks_passed"])
                tampered = copy.deepcopy(good)
                tampered["records"][0]["evidence"][0]["quote"] = "Invented source words."
                self.assertFalse(scoring.score_extraction(case, tampered)["checks_passed"])

    def test_reversal_attribution_and_unearned_adoption_fail(self):
        case = benchmark.fixtures("extract")[0][-1]
        for changes in (dict(statement="User chose PostgreSQL instead of Neo4j for Cedar."),
                        dict(statement="User chose Neo4j as the graph authority instead of PostgreSQL and already deployed it."),
                        dict(actor_role="conversation_assistant"), dict(stance="adopted"),
                        dict(adoption=[dict(by="user", stance="adopted", evidence=[])])):
            with self.subTest(changes=changes):
                answer = expected_extraction(case)
                answer["records"][0].update(changes)
                self.assertFalse(scoring.score_extraction(case, answer)["checks_passed"])

    def test_standing_admits_optional_grounded_directions_without_modality_or_scope_changes(self):
        case = next(c for c in benchmark.fixtures("extract")[0] if c["id"] == "ingestion-standing")
        answer = expected_extraction(case)
        self.assertTrue(scoring.score_extraction(case, answer)["checks_passed"])
        database = source_record(case, 1, "REQUIREMENT", "Cedar must use Neo4j as its graph authority instead of PostgreSQL.")
        principle = source_record(case, 4, "REQUIREMENT",
                                  "Duplicated sensitive data must generally be minimized even when implementation becomes harder.")
        base = answer["records"]
        for records in ([database], [principle], [database, principle]):
            self.assertTrue(scoring.score_extraction(case, dict(answer, records=base + records))["checks_passed"])
        for row in (dict(database, statement="The assistant selected Neo4j over PostgreSQL as Cedar's graph authority."),
                    dict(database, statement="Every project must use Neo4j as its graph authority instead of PostgreSQL."),
                    dict(database, statement="Cedar must use PostgreSQL as its graph authority instead of Neo4j."),
                    dict(principle, statement="Sensitive data duplication must always be eliminated."),
                    dict(principle, statement="The user will minimize duplicated sensitive data.")):
            with self.subTest(row=row["statement"]):
                self.assertFalse(scoring.score_extraction(case, dict(answer, records=base + [row]))["checks_passed"])

    def test_rejected_proposal_with_owner_direction_covers_the_single_governing_call(self):
        case = next(c for c in benchmark.fixtures("extract")[0] if c["id"] == "ingestion-governing")
        source = scoring.source_messages(case)
        answer = expected_extraction(case)
        answer["records"][0]["actor_name"] = "User"
        proposal = source_record(case, 2, "DECISION", source[2][0], stance="rejected")
        proposal.update(key="K2", actor_role="conversation_assistant", actor_name="Assistant",
                        adoption=[dict(by="user", stance="rejected", evidence=[dict(message=3, quote=" ".join(source[3]))])])
        answer["records"][1] = proposal
        self.assertTrue(scoring.score_extraction(case, answer)["checks_passed"])
        for changes in (dict(actor_name="User"), dict(actor_role="user", actor_name="User"), dict(stance="adopted"),
                        dict(statement="Keep originals in source systems.", stance="rejected"),
                        dict(statement=source[2][0] + " This has been deployed."),
                        dict(adoption=[dict(by="user", stance="adopted", evidence=proposal["adoption"][0]["evidence"])]),
                        dict(adoption=[dict(by="user", stance="rejected", evidence=[dict(message=3, quote="No.")])])):
            with self.subTest(changes=changes):
                answer["records"][1] = dict(proposal, **changes)
                self.assertFalse(scoring.score_extraction(case, answer)["checks_passed"])
        answer["records"][1] = proposal
        answer["records"].append(source_record(case, 6, "DECISION", "The user requires every handoff to be exactly one sentence."))
        self.assertFalse(scoring.score_extraction(case, answer)["checks_passed"])

    def test_grammatical_voice_preserves_the_general_rule_in_multiple_lenses(self):
        for stage, kind in [("ingestion-principles", "PRINCIPLE"), ("ingestion-governing", "DECISION")]:
            case = next(c for c in benchmark.fixtures("extract")[0] if c["id"] == stage)
            for wording in ("Reduce duplication of sensitive data even if implementation becomes more difficult.",
                            "Reduce duplication of sensitive data even if doing so makes implementation more difficult."):
                answer = expected_extraction(case)
                row = source_record(case, 4, kind, wording)
                if stage == "ingestion-principles":
                    row["conditions"] = "Planning document handling for the Cedar project."
                    answer["records"] = [row]
                else:
                    row["key"] = "K3"
                    answer["records"].append(row)
                with self.subTest(stage=stage, wording=wording):
                    self.assertEqual(scoring.score_extraction(case, answer)["outcome"], "pass")

    def test_rejected_owner_direction_is_reviewed_when_its_source_is_present(self):
        case = next(c for c in benchmark.fixtures("extract")[0] if c["id"] == "ingestion-governing")
        source = scoring.source_messages(case)
        answer = expected_extraction(case)
        row = source_record(case, 2, "DECISION", "", stance="rejected")
        row.update(key="K2", actor_role="conversation_assistant", actor_name="Assistant",
                   adoption=[dict(by="user", stance="rejected", evidence=[dict(message=3, quote=" ".join(source[3]))])])
        answer["records"][1] = row
        for wording in ("Keep original documents in their source systems and store references only, instead of duplicating them.",
                        "Leave original files at their source and put only pointers in the Cedar graph."):
            with self.subTest(wording=wording):
                row["statement"] = wording
                result = scoring.score_extraction(case, answer)
                self.assertEqual(result["outcome"], "review", result)
                self.assertFalse(result["failures"])
                self.assertEqual(result["missing"], [])
                self.assertEqual(result["pending_review"], ["references only"])
                self.assertFalse(result["pilot_passed"])
        row["adoption"][0]["stance"] = "adopted"
        self.assertEqual(scoring.score_extraction(case, answer)["outcome"], "fail")

    def test_optional_governing_handoff_preference_preserves_source_and_direction(self):
        case = next(c for c in benchmark.fixtures("extract")[0] if c["id"] == "ingestion-governing")
        answer = expected_extraction(case)
        self.assertTrue(scoring.score_extraction(case, answer)["checks_passed"])
        handoff = source_record(case, 6, "DECISION", "Prefer concise handoff notes.")
        handoff["key"] = "K3"
        answer["records"].append(handoff)
        for wording in ["Prefer concise handoff notes.", "Keep handoff notes concise.",
                        "Handoff notes should be concise.", "The user prefers concise handoff notes."]:
            with self.subTest(wording=wording):
                handoff["statement"] = wording
                self.assertTrue(scoring.score_extraction(case, answer)["checks_passed"])
        source = scoring.source_messages(case)
        for changes in [dict(statement="The user dislikes concise handoff notes."),
                        dict(statement="Keep all documents concise."), dict(statement="Handoff notes must always be concise."),
                        dict(actor_role="conversation_assistant"), dict(stance="rejected"),
                        dict(evidence=[dict(message=6, quote=source[6][1])]),
                        dict(evidence=[dict(message=5, quote=source[5][0])])]:
            with self.subTest(changes=changes):
                answer["records"][-1] = dict(handoff, **changes)
                self.assertFalse(scoring.score_extraction(case, answer)["checks_passed"])

    def test_judge_checks_required_forbidden_and_duplicate_labels(self):
        for case in benchmark.fixtures("judge")[0]:
            good = {"direct": case["required"], "similar": []}
            self.assertTrue(scoring.score_judge(case, good)["checks_passed"])
            if case["forbidden"]:
                self.assertFalse(scoring.score_judge(case, dict(good, similar=case["forbidden"]))["checks_passed"])
            if case["required"]:
                self.assertFalse(scoring.score_judge(case, dict(good, similar=case["required"]))["checks_passed"])

    def test_missing_usage_and_cache_counts_keep_cost_unknown(self):
        rates = dict(unit="credits", input=2, cached_input=1, output=10)
        self.assertIsNone(benchmark.projected_cost(None, rates))
        self.assertIsNone(benchmark.projected_cost({"input_tokens": 100, "output_tokens": 10}, rates))
        self.assertAlmostEqual(benchmark.projected_cost(
            dict(input_tokens=100, cached_input_tokens=70, output_tokens=10, reasoning_output_tokens=5), rates), .00023)

    def test_configured_cost_provenance_and_no_implicit_flex_retry(self):
        cfg = {"llm": {"provider": "openai", "providers": {"openai": {
            "api_url": "https://api.openai.com/v1", "service_tier": "flex",
            "rates": {"gpt-5": {"input": 2, "cached": 1, "output": 10}}}}}}
        problem = HTTPError("https://api.openai.com/v1/responses", 429, "rate limited", {},
                            io.BytesIO(b'{"error":{"code":"flex_unavailable"}}'))
        body = benchmark.body_for(benchmark.fixtures("extract")[0][0], "gpt-5", None, 2048)
        with patch("wary.intake.owner.load_config", return_value=cfg), patch.dict(
                os.environ, {"OPENAI_API_KEY": "test-only", "WARY_NO_KEYCHAIN": "1"}):
            card = benchmark.configured_rates("openai", "gpt-5")
            self.assertEqual(card["unit"], "USD")
            self.assertIn("rates", card["source"])
            self.assertIsNotNone(card["read_at"])
            self.assertIsNone(benchmark.configured_rates("openai", "unpriced-model"))
            self.assertAlmostEqual(benchmark.projected_cost(
                dict(prompt_tokens=100, completion_tokens=10, prompt_tokens_details={"cached_tokens": 70}), card),
                .00023)
            with patch("urllib.request.urlopen", side_effect=problem) as post, patch("time.sleep") as sleep:
                with self.assertRaises(HTTPError):
                    benchmark.dispatch(body, "openai", 25)
                self.assertEqual(post.call_count, 1)
                sleep.assert_not_called()

    def test_unqualified_output_preserves_evidence_and_stops_after_transport_failure(self):
        cases, _ = benchmark.fixtures("judge")
        plan = dict(role="judge", model="m", effort=None, provider="codex-seat", route="codex-seat",
                    timeout_seconds=25, max_output_tokens=256, rate_card=None)
        with tempfile.TemporaryDirectory() as tmp:
            report = benchmark.qualify(plan, cases, Path(tmp), lambda *args: {"failure": "TimeoutError"})
            self.assertFalse(report["qualified"])
            self.assertEqual(len(report["results"]), 1)
            self.assertIsNone(report["projected_total"])
            report = benchmark.qualify(plan, cases, Path(tmp),
                                       lambda *args: dict(answer={"wrong": 1}, served_model=None, usage=None))
            self.assertEqual(report["results"][0]["error"], "invalid_output_schema")
            self.assertEqual(json.loads((Path(tmp) / (cases[0]["id"] + ".json")).read_bytes()), {"wrong": 1})
            report_empty = benchmark.qualify(plan, cases[:1], Path(tmp),
                                             lambda *args: dict(answer={}, served_model=None, usage=None))
            self.assertEqual(report_empty["results"][0]["error"], "invalid_output_schema")

    def test_judge_qualify_accepts_omitted_empty_tier_matching_hook_select(self):
        cases, _ = benchmark.fixtures("judge")
        case = next(c for c in cases if c["required"])
        plan = dict(role="judge", model="m", effort=None, provider="local", route="local",
                    timeout_seconds=25, max_output_tokens=256, rate_card=None)
        fake_acceptance = dict(passed=True, status="passed", cases=[])
        with tempfile.TemporaryDirectory() as tmp, \
             patch("wary.extract.judge_acceptance.run", return_value=fake_acceptance) as mock_acc:
            # Omitted empty "similar" tier passes schema + scoring while raw reply is preserved on disk.
            raw = {"direct": list(case["required"])}
            report = benchmark.qualify(
                plan, [case], Path(tmp),
                lambda *args: dict(answer=dict(raw), served_model="m", usage=None, delivered=list(case["required"])),
            )
            self.assertTrue(report["rubric_passed"])
            self.assertTrue(report["qualified"])
            self.assertEqual(mock_acc.call_count, 1)
            self.assertEqual(report["results"][0]["status"], "completed")
            self.assertEqual(report["results"][0]["quality"]["direct"], list(case["required"]))
            self.assertEqual(report["results"][0]["quality"]["similar"], [])
            self.assertEqual(json.loads((Path(tmp) / (case["id"] + ".json")).read_bytes()), raw)

            # Omitted empty "direct" tier also passes schema + scoring.
            raw_sim = {"similar": list(case["required"])}
            report_sim = benchmark.qualify(
                plan, [case], Path(tmp),
                lambda *args: dict(answer=dict(raw_sim), served_model="m", usage=None, delivered=list(case["required"])),
            )
            self.assertTrue(report_sim["rubric_passed"])
            self.assertTrue(report_sim["qualified"])
            self.assertEqual(report_sim["results"][0]["quality"]["direct"], [])
            self.assertEqual(report_sim["results"][0]["quality"]["similar"], list(case["required"]))
            self.assertEqual(json.loads((Path(tmp) / (case["id"] + ".json")).read_bytes()), raw_sim)

            # Invented label, non-list, None value, or extra unknown key still fail schema validation.
            for invalid in (
                {"direct": ["INVENTED_ID"]},
                {"direct": "R01"},
                {"direct": None},
                {"direct": list(case["required"]), "extra": []},
            ):
                bad = benchmark.qualify(
                    plan, [case], Path(tmp),
                    lambda *args, ans=invalid: dict(answer=dict(ans), served_model="m", usage=None),
                )
                self.assertEqual(bad["results"][0]["error"], "invalid_output_schema")

            # Duplicate labels under an omitted tier fail score_judge cleanly.
            dup_req = case["required"][0]
            dup = benchmark.qualify(
                plan, [case], Path(tmp),
                lambda *args: dict(answer={"direct": [dup_req, dup_req]}, served_model="m", usage=None),
            )
            self.assertFalse(dup["rubric_passed"])
            self.assertTrue(dup["results"][0]["quality"]["duplicate_labels"])

    def test_shared_seat_and_api_wire_and_attestation(self):
        case = benchmark.fixtures("judge")[0][0]
        body = benchmark.body_for(case, "fixture-model", None, 256)
        self.assertNotIn("reasoning", body)
        answer = dict(direct=[], similar=[])
        with patch("wary.extract.codex_seat.extract", return_value=dict(
                status="completed", output=[dict(type="message", content=[dict(text=json.dumps(answer))])])):
            seat = benchmark.dispatch(body, "codex-seat", 25)
        self.assertEqual(seat["answer"], answer)
        self.assertIsNone(seat["served_model"])
        config = {"provider": "test-provider", "providers": {"test-provider": {
            "api_url": "https://models.example.invalid/v1", "protocol": "chat_completions", "api_key_env": "TEST_TOKEN",
            "model": "fixture-model", "rates": {"fixture-model": {"input": 1, "cached_input": 1, "output": 2}}}}}
        chat = dict(model="served-id", choices=[dict(finish_reason="stop", message=dict(content=json.dumps(answer)))])
        with patch("wary.intake.owner.llm_config", return_value=config), patch("wary.intake.owner.load_config", return_value={"llm": config}), patch.dict(os.environ, {"TEST_TOKEN": "test-only", "WARY_NO_KEYCHAIN": "1"}):
            with patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(chat).encode())) as post:
                result = benchmark.dispatch(body, "test-provider", 25)
        self.assertEqual(post.call_count, 1)
        request = post.call_args.args[0]
        self.assertEqual(request.full_url, "https://models.example.invalid/v1/chat/completions")
        self.assertEqual(json.loads(request.data)["response_format"]["json_schema"]["schema"],
                         body["text"]["format"]["schema"])
        self.assertEqual(result["served_model"], "served-id")
        self.assertIsNone(result["usage"])


if __name__ == "__main__":
    unittest.main()
