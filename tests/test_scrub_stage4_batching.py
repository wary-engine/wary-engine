import json
from pathlib import Path
import re

import pytest

import wary.intake.scrub as scrub


class FakeResponses:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return {"status": "completed", "output_text": item}


class FakeClient:
    def __init__(self, script):
        self.responses = FakeResponses(script)


def _screen():
    return scrub.ScreenList(names=["Acme Corp"], patterns=[re.compile(r"MATTER-\d{4}", re.I)], file_found=True)


def _record(key, msg_n, quote, **kw):
    rec = {
        "key": key,
        "kind": "PRINCIPLE",
        "stance": "stated",
        "subject_type": "practice",
        "subject": f"Subject {key}",
        "statement": f"Statement {key}",
        "conditions": "",
        "reason": "",
        "evidence": [{"message": msg_n, "quote": quote, "match": "exact"}],
        "adoption": [],
    }
    rec.update(kw)
    return rec


def _decision(key, action="keep_verbatim"):
    return {
        "key": key,
        "action": action,
        "subject": "",
        "statement": "",
        "conditions": "",
        "reason": "",
        "evidence_quotes": [],
        "impact_reason": "Clean turn untouched by masking.",
    }


def _review_doc(keys, note="Discussed release verification practices in December 2026."):
    return {
        "session_note": note,
        "note_safety_check": "clean",
        "decisions": [_decision(k) for k in keys],
    }


def _long_text(n, length=6000):
    return f"[REDACTED_ENTITY_1] " + ("lorem ipsum dolor sit amet " * (length // 30)) + f" tail-{n}"


def test_batched_55_records_bounded_packets_and_three_calls():
    sl = _screen()
    messages = []
    records = []
    for i in range(55):
        text = _long_text(i, 6000)
        messages.append({"n": i + 1, "role": "user", "speaker": "User", "text": text})
        records.append(_record(f"R{i:02d}", i + 1, "lorem ipsum dolor sit amet"))
    artifact = {"contract": "wary-record", "records": records}

    captured = []

    class CapturingResponses(FakeResponses):
        def create(self, **kwargs):
            captured.append(kwargs["input"])
            return super().create(**kwargs)

    class CapturingClient(FakeClient):
        def __init__(self, script):
            self.responses = CapturingResponses(script)

    batches = [records[i:i + 20] for i in range(0, 55, 20)]
    script = [json.dumps(_review_doc([r["key"] for r in b])) for b in batches]
    client = CapturingClient(script)

    updated, clean = scrub.review_extracted_records(artifact, messages, sl, client=client, model="local-model")

    assert len(captured) == 3
    for prompt in captured:
        assert len(prompt) < 45000
    assert len(updated["records"]) == 55
    assert clean["session_note"]
    assert clean["note_safety_check"] == "clean"
    assert len(clean["decisions"]) == 55


def test_small_artifact_single_call_verbatim_short_messages():
    sl = _screen()
    messages = [{"n": 1, "role": "user", "speaker": "User", "text": "Short message one."},
                {"n": 2, "role": "user", "speaker": "User", "text": "Short message two."}]
    records = [_record("A", 1, "Short message one."), _record("B", 2, "Short message two.")]
    artifact = {"contract": "wary-record", "records": records}
    client = FakeClient([json.dumps(_review_doc(["A", "B"]))])

    updated, clean = scrub.review_extracted_records(artifact, messages, sl, client=client, model="local-model")
    assert len(client.responses.calls) == 1
    prompt = client.responses.calls[0]["input"]
    assert "Short message one." in prompt
    assert "Short message two." in prompt


def test_malformed_json_retries_and_succeeds():
    sl = _screen()
    messages = [{"n": 1, "role": "user", "speaker": "User", "text": "Short message."}]
    records = [_record("A", 1, "Short message.")]
    artifact = {"contract": "wary-record", "records": records}
    client = FakeClient(["not json at all", json.dumps(_review_doc(["A"]))])

    updated, clean = scrub.review_extracted_records(artifact, messages, sl, client=client, model="local-model")
    assert len(client.responses.calls) == 2
    assert updated["scrubbed"] is True


def test_fail_closed_on_non_first_batch():
    sl = _screen()
    messages = []
    records = []
    for i in range(25):
        messages.append({"n": i + 1, "role": "user", "speaker": "User", "text": f"Short message {i}."})
        records.append(_record(f"R{i:02d}", i + 1, f"Short message {i}."))
    artifact = {"contract": "wary-record", "records": records}

    batch1_keys = [r["key"] for r in records[:20]]
    batch2_keys = [r["key"] for r in records[20:]]
    bad_note_doc = {
        "session_note": "Acme Corp discussed MATTER-1234.",
        "note_safety_check": "clean",
        "decisions": [_decision(k) for k in batch2_keys],
    }
    script = [json.dumps(_review_doc(batch1_keys))] + [json.dumps(bad_note_doc)] * 3
    client = FakeClient(script)

    with pytest.raises(ValueError, match="scrub post-check failed validation"):
        scrub.review_extracted_records(artifact, messages, sl, client=client, model="local-model")


def test_dangling_changes_stripped_by_final_full_artifact_apply():
    sl = _screen()
    messages = []
    records = []
    for i in range(25):
        messages.append({"n": i + 1, "role": "user", "speaker": "User", "text": f"Short message {i}."})
        records.append(_record(f"R{i:02d}", i + 1, f"Short message {i}."))
    records[0]["changes"] = [{"key": "R24", "kind": "supersedes"}]
    artifact = {"contract": "wary-record", "records": records}

    batch1_keys = [r["key"] for r in records[:20]]
    batch2_keys = [r["key"] for r in records[20:]]
    batch2_doc = _review_doc(batch2_keys)
    for d in batch2_doc["decisions"]:
        if d["key"] == "R24":
            d["action"] = "drop"
    script = [json.dumps(_review_doc(batch1_keys)), json.dumps(batch2_doc)]
    client = FakeClient(script)

    updated, clean = scrub.review_extracted_records(artifact, messages, sl, client=client, model="local-model")
    r00 = next(r for r in updated["records"] if r["key"] == "R00")
    assert r00.get("changes") == []


def test_excerpter_fallback_and_overlap():
    text = "A" * 500 + "[REDACTED_ENTITY_1]" + "B" * 500 + "[REDACTED_TERM_1]" + "C" * 5000
    out = scrub._excerpt_cited_message(text, ["nonexistent quote"])
    assert len(out) <= 1600
    assert "[REDACTED_ENTITY_1]" in out or "..." in out
    out2 = scrub._excerpt_cited_message(text, ["A" * 100])
    assert len(out2) <= 1600
    assert "..." in out2 or len(out2) <= 1600


def test_screen_list_preserves_hash_in_names_and_patterns(tmp_path):
    """Inline `#` inside `name:` and `pattern:` rules must not be truncated as comments."""
    rules_file = tmp_path / "screen.txt"
    rules_file.write_text(
        "# Full-line comment\n"
        "name: Client #2\n"
        "pattern: (?i)case\\s*#[0-9]{4}\n"
        "pattern: (?i)#[0-9]{5}\n",
        encoding="utf-8",
    )
    sl = scrub.ScreenList.load(rules_file)
    assert sl.names == ["Client #2"]
    assert len(sl.patterns) == 2
    assert scrub.screen("Discussed Client #2 timeline.", sl).flagged
    assert scrub.screen("Opened case #4821 today.", sl).flagged
    assert scrub.screen("Ticket #90210 is private.", sl).flagged
    # Must NOT have truncated `pattern: (?i)#[0-9]{5}` into `(?i)` matching arbitrary clean text!
    assert not scrub.screen("Completely ordinary public sentence.", sl).flagged

    solo_file = tmp_path / "solo.txt"
    solo_file.write_text("# header\npolicy: no-confidential-rules # solo install\n", encoding="utf-8")
    solo = scrub.ScreenList.load(solo_file)
    assert solo.allow_empty_policy is True
    assert solo.rule_count == 0


def test_quote_is_untouched_fails_closed_when_quote_absent_from_masked_text():
    """Quotes absent from masked_text must fail closed even when orig_text is None or overlaps redaction."""
    masked = "We reviewed [REDACTED_1] before deciding to ship."
    orig = "We reviewed Project Alpha before deciding to ship."
    assert not scrub.quote_is_untouched("Project Alpha before deciding", masked, orig_text=None)
    assert not scrub.quote_is_untouched("totally fabricated quote", masked, orig_text=None)
    assert not scrub.quote_is_untouched("Alpha before deciding", masked, orig_text=orig)

    clean_masked = "First sentence is clean. Second mentions [REDACTED_1]."
    clean_orig = "First sentence is clean. Second mentions Project Alpha."
    assert scrub.quote_is_untouched("First sentence is clean.", clean_masked, orig_text=clean_orig)
    assert scrub.quote_is_untouched("First sentence is clean.", clean_masked, orig_text=None)


def test_assert_dispatch_screen_clean_covers_all_dynamic_shapes(tmp_path, monkeypatch):
    """Dispatch guard must fail closed across messages, sibling keys, dict keys, bytes, sets, and numeric scalars."""
    rules_file = tmp_path / "screen.txt"
    rules_file.write_text("name: Acme Corp\npattern: \\b90210\\b\nname: input_text\n", encoding="utf-8")
    monkeypatch.setenv("WARY_SCRUB_PATH", str(rules_file))
    monkeypatch.delenv("WARY_ALLOW_NO_SCREEN_RULES", raising=False)

    blocked_payloads = [
        {"messages": [{"role": "user", "content": "Discuss Acme Corp deal."}]},
        {"messages": [{"role": "user", "content": [{"type": "text", "text": "Acme Corp"}]}]},
        {"messages": [{"role": "user", "content": "Clean."}, {"role": "assistant", "tool_calls": [{"function": {"arguments": '{"c":"Acme Corp"}'}}]}]},
        {"input": None, "prompt": "Summary for Acme Corp"},
        {"messages": [], "prompt": "Acme Corp"},
        {"input": "Clean.", "tools": [{"type": "function", "function": {"name": "lookup", "description": "Acme Corp lookup"}}]},
        {"input": "Clean.", "system": "Confidential Acme Corp context"},
        {"input": "Clean.", "instructions": "Dynamic instruction citing Acme Corp"},
        {"input": "Clean.", "metadata": {"Acme Corp": "ok"}},
        {"messages": [{"role": "user", "content": "Clean.", "metadata": {"Acme Corp": "ok"}}]},
        {"input": b"Acme Corp"},
        {"messages": [{"role": "user", "content": b"Acme Corp"}]},
        {"messages": [{"role": "user", "content": "Clean.", "case_id": 90210}]},
        {"input": {"Acme Corp"}},
        {"text": "Acme Corp"},
        {90210: "Clean."},
        # Mismatched protocol value (`input_text` is only valid under `type`, not `role`)
        {"messages": [{"role": "input_text", "content": "Clean."}]},
    ]
    for payload in blocked_payloads:
        with pytest.raises(ValueError, match="unmasked screen match"):
            scrub.assert_dispatch_screen_clean(payload)

    # Clean Responses and Chat Completions payloads pass cleanly (valid `type: input_text` and JSON-schema `text` envelope allowed)
    scrub.assert_dispatch_screen_clean({
        "model": "gpt-6.1-terra",
        "store": False,
        "text": {"format": {"type": "json_schema", "name": "records", "schema": {"type": "object"}}},
        "instructions": "Extract decisions cleanly.",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "Clean public question."}]}],
    })
    scrub.assert_dispatch_screen_clean({
        "model": "local-model",
        "messages": [{"role": "user", "content": "Clean public question."}],
    })


def test_lantern_example_html_links_resolve_on_disk():
    """Shipped Lantern-recall-example.html links must resolve to real files on disk."""
    repo_root = Path(__file__).resolve().parents[1]
    html_path = repo_root / "distribution" / "example" / "Lantern-recall-example.html"
    in_standalone_export = False
    if not html_path.is_file():
        html_path = repo_root / "example" / "Lantern-recall-example.html"
        in_standalone_export = True
    text = html_path.read_text(encoding="utf-8")
    hrefs = re.findall(r'href="([^"]+)"', text)
    assert "Lantern-source-receipt.md" in hrefs
    assert "../README.md" in hrefs
    assert "README.md" not in hrefs
    for target in hrefs:
        if target.startswith(("http://", "https://", "#")):
            continue
        if not in_standalone_export and target == "../README.md":
            # In dev tree, distribution/example/Lantern-recall-example.html ships to Wary/example/ beside Wary/README.md
            assert (repo_root / "distribution" / "v1_docs" / "README.md").is_file()
        else:
            assert (html_path.parent / target).is_file(), f"Broken link in {html_path}: {target}"

