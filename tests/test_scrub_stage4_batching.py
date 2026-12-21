import json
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
