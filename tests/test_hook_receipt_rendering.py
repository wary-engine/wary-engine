"""V1 tests for progressive-disclosure Markdown hook receipts, JSON key order, and 14-day expiry."""
from __future__ import annotations

import json
import time

from wary.hooks import antigravity_memory, codex_memory, gemini_cli_memory, wary_prompt
from wary.setup import connect

STAMP = "20261219T020358018287Z"
OLD_STAMP = "20261201T020358018287Z"
SAMPLE_CONTEXT = (
    '<wary-memory status="memory">\n'
    "Wary Engine retrieved these accepted memory records because they matched the user's current prompt.\n\n"
    "These are not about this turn directly: how Owner has handled similar situations in the past, or principles which might help navigate this one. Weigh them as such.\n\n"
    "[r1] DECISION - derived statement: Keep exact context inside full receipts.\n"
    "  decided by Owner at 2026-12-18T21:00:00+00:00; proposed by Antigravity (conversation_assistant); stance at end of source: adopted\n"
    "  conditions: When inspecting hook receipts\n"
    "  reason: Full diagnostics must not hide readable context.\n"
    "  source: antigravity:conv-1, valid_at 2026-12-18T21:00:00+00:00\n"
    '  evidence: episode ep-1, Owner [msg 12], verbatim: "line one with ```text\n</details>\n- inner bullet\n```"\n'
    "  same quote, also read as REQUIREMENT: Do not drop context on full diagnostics [r1-sib]\n\n"
    "[r2] DELIVERABLE - derived statement: Antigravity delivered draft report_v1.md.\n"
    "  actor Antigravity (conversation_assistant); stance at end of source: stated\n"
    "  source: antigravity:conv-2, valid_at 2026-12-17T01:51:36+00:00\n"
    '  evidence: episode ep-2, Antigravity [msg 67], not verbatim (scrubbed): "Delivered [REDACTED_DOC]."\n'
    "</wary-memory>"
)


def _sample_record(*, diagnostics_full: bool, receipt_context: bool) -> dict:
    return {
        "at": STAMP,
        "status": "memory",
        "selection": "judge",
        "hook_seconds": 1.5,
        "diagnostics_full": diagnostics_full,
        "receipt_context": receipt_context,
        "hook_input": {"session_id": "sess-receipt-1", "turn_id": "turn-1"},
        "kept": [
            {"record": "r1", "kind": "DECISION", "statement": "Keep exact context inside full receipts."},
            {"record": "r2", "kind": "DELIVERABLE", "statement": "Antigravity delivered draft report_v1.md."},
        ],
        "context": SAMPLE_CONTEXT,
    }


def test_progressive_disclosure_cards_escape_details_and_preserve_exact_block(tmp_path):
    log = tmp_path / f"{STAMP}.json"
    record = _sample_record(diagnostics_full=True, receipt_context=False)
    codex_memory.receipt_payload(record, log, client="Antigravity")

    md_text = log.with_suffix(".md").read_text(encoding="utf-8")
    assert "Wary supplied 2 memories to Antigravity for this turn · `similar precedent` · `1.5s`" in md_text
    assert "<summary><strong>Decision</strong> · Owner · 2026-12-18: Keep exact context inside full receipts.</summary>" in md_text
    assert "<summary><strong>Deliverable</strong> · Antigravity · 2026-12-17: Antigravity delivered draft report_v1.md.</summary>" in md_text
    assert "- **Attribution:** Decided by Owner; proposed by Antigravity (`adopted`)" in md_text
    assert "- **Conditions:** When inspecting hook receipts" in md_text
    assert "- **Reason:** Full diagnostics must not hide readable context." in md_text
    assert "- **Also read as:** Requirement: Do not drop context on full diagnostics (`r1-sib`)" in md_text
    assert "- **Source:** `antigravity:conv-1` · msg 12 · episode `ep-1`" in md_text
    assert "- **Record:** `r1`" in md_text
    assert '> *(not verbatim (scrubbed))* "Delivered [REDACTED_DOC]."' in md_text
    assert "> &lt;/details>" in md_text
    assert "<details><summary>Exact prompt block sent to Antigravity</summary>" in md_text
    assert SAMPLE_CONTEXT in md_text
    assert "Rate this recall" not in md_text


def test_multi_tier_context_splits_direct_and_similar_sections(tmp_path):
    multi_tier = (
        '<wary-memory status="memory">\n'
        "These directly address the topic at hand: previously decided or corrected.\n\n"
        "[d1] CORRECTION - derived statement: Store secrets in OS keychain.\n"
        "  actor Owner (owner); stance at end of source: stated\n"
        "  source: codex:s1, valid_at 2026-12-18T10:00:00+00:00\n"
        '  evidence: episode ep-d1, Owner [msg 1], verbatim: "Never use plaintext .env"\n\n'
        "These are not about this turn directly: how Owner has handled similar situations in the past, or principles which might help navigate this one. Weigh them as such.\n\n"
        "[s1] PRINCIPLE - derived statement: Prefer simple over complex.\n"
        "  actor Owner (owner); stance at end of source: stated\n"
        "  source: codex:s2, valid_at 2026-11-10T10:00:00+00:00\n"
        '  evidence: episode ep-s1, Owner [msg 2], verbatim: "simple and good enough"\n'
        "</wary-memory>"
    )
    log = tmp_path / f"{STAMP}.json"
    record = _sample_record(diagnostics_full=False, receipt_context=True)
    record["context"] = multi_tier
    codex_memory.receipt_payload(record, log, client="Codex")

    md_text = log.with_suffix(".md").read_text(encoding="utf-8")
    assert "### Direct" in md_text
    assert "### Similar precedent" in md_text
    assert md_text.index("### Direct") < md_text.index("### Similar precedent")


def test_minimal_receipt_redacts_context_and_adapters_share_progressive_cards(tmp_path, capsys):
    minimal_log = tmp_path / f"{STAMP}.json"
    codex_memory.receipt_payload(_sample_record(diagnostics_full=False, receipt_context=False), minimal_log, client="Codex")
    minimal_md = minimal_log.with_suffix(".md").read_text(encoding="utf-8")
    assert "Exact prompt block" not in minimal_md
    assert "Keep exact context inside full receipts." not in minimal_md
    assert "diagnostics.receipt_context: true" in minimal_md

    agy_log = tmp_path / "agy" / f"{STAMP}.json"
    agy_log.parent.mkdir()
    antigravity_memory.report(_sample_record(diagnostics_full=False, receipt_context=True), agy_log)
    out = json.loads(capsys.readouterr().out)
    assert "View injected context" in json.dumps(out)
    assert "<details><summary>Exact prompt block sent to Antigravity</summary>" in agy_log.with_suffix(".md").read_text(encoding="utf-8")

    gem_log = tmp_path / "gem" / f"{STAMP}.json"
    gem_log.parent.mkdir()
    gemini_cli_memory.receipt_payload(_sample_record(diagnostics_full=True, receipt_context=False), gem_log, client="Gemini CLI")
    gem_md = gem_log.with_suffix(".md").read_text(encoding="utf-8")
    assert "<details><summary>Exact prompt block sent to Gemini CLI</summary>" in gem_md
    assert SAMPLE_CONTEXT in gem_md


def test_write_receipt_key_order_retention_expiry_and_fresh_connect_defaults(tmp_path, monkeypatch):
    mem_dir = tmp_path / "memory"
    session_dir = mem_dir / "turns" / "sess-ret-1"
    session_dir.mkdir(parents=True)
    monkeypatch.setattr(wary_prompt, "MEMORY", mem_dir)

    fresh_log = session_dir / f"{STAMP}.json"
    raw = {
        "at": STAMP,
        "hook_input": {"session_id": "sess-ret-1", "turn_id": "t1"},
        "subject_search": {"nodes": [{"name": "item"}] * 3},
        "searches": [{"query": "q1", "claims": []}],
        "diagnostics_full": True,
        "receipt_context": True,
        "status": "memory",
        "selection": "judge",
        "context": SAMPLE_CONTEXT,
        "kept": [{"record": "r1"}],
        "judge": {"direct": [], "similar": ["R01"]},
        "hook_seconds": 2.1,
    }
    wary_prompt.write_receipt(raw, fresh_log, 14)
    fresh_log.with_suffix(".md").write_text("# fresh\n", encoding="utf-8")

    keys = list(json.loads(fresh_log.read_text(encoding="utf-8")).keys())
    assert keys.index("status") < keys.index("kept") < keys.index("context") < keys.index("judge")
    assert keys.index("judge") < keys.index("subject_search")
    assert keys.index("judge") < keys.index("searches")
    assert fresh_log.with_suffix(".expires").is_file()

    old_log = session_dir / f"{OLD_STAMP}.json"
    old_log.write_text("{}\n", encoding="utf-8")
    old_log.with_suffix(".md").write_text("# old\n", encoding="utf-8")
    old_log.with_suffix(".expires").write_text(str(time.time() - 60), encoding="utf-8")

    removed = wary_prompt.expire_diagnostics("sess-ret-1", force=True)
    assert removed == 2
    assert not old_log.exists() and not old_log.with_suffix(".md").exists() and not old_log.with_suffix(".expires").exists()
    assert fresh_log.is_file() and fresh_log.with_suffix(".md").is_file()

    # Fresh connect defaults enable 14-day readable receipts without overriding existing user settings.
    fresh_state = tmp_path / "fresh-state"
    res = connect._ensure_hook_enabled_default(fresh_state)
    assert res["hook_enabled"] is True and res["hook_enabled_default"] is True
    settings_path = fresh_state / "data/state/memory/settings.json"
    assert json.loads(settings_path.read_text(encoding="utf-8")) == {
        "enabled": True,
        "all": True,
        "diagnostics": {"receipt_context": True, "retention_days": 14},
    }
    settings_path.write_text(json.dumps({"enabled": True, "all": True}), encoding="utf-8")
    res2 = connect._ensure_hook_enabled_default(fresh_state)
    assert res2["hook_enabled_default"] is False
    assert json.loads(settings_path.read_text(encoding="utf-8")) == {"enabled": True, "all": True}
