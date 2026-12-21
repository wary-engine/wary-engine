"""Tests for Gemini CLI BeforeAgent hook adapter and JSON session transcript context reading."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _isolated_env(state_root: Path, *, mcp_url: str | None = None) -> dict[str, str]:
    if mcp_url is None:
        # In the offline cold-consumer gate, sockets are audit-blocked; an out-of-range port exercises
        # the exact same subprocess fail-open + receipt redaction path without opening a host socket.
        cold_guarded = "_wary_cold_guard" in sys.modules or bool(os.environ.get("WARY_COLD_PYTEST_TIMINGS"))
        mcp_url = "http://127.0.0.1:99999/mcp/" if cold_guarded else "http://127.0.0.1:19999/mcp/"
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("WARY_", "OPENAI_", "GRAPHITI_", "NEO4J_"))
    }
    env.update(
        {
            "WARY_STATE_ROOT": str(state_root),
            "WARY_MEMORY_DIR": str(state_root / "data/state/memory"),
            "WARY_MCP_URL": mcp_url,
            "WARY_NO_DOTENV": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    return env


def test_wary_hook_gemini_cli_help_exits_zero():
    proc = subprocess.run(
        [sys.executable, "-m", "wary", "hook", "gemini-cli", "--help"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0
    assert "gemini-cli" in proc.stdout.lower()
    assert "beforeagent" in proc.stdout.lower()


def test_wary_hook_gemini_cli_subprocess_fail_open_and_privacy_receipt(tmp_path):
    state_root = tmp_path / "wary-state"
    mem_dir = state_root / "data/state/memory"
    mem_dir.mkdir(parents=True)
    (mem_dir / "settings.json").write_text(
        json.dumps({"enabled": True, "all": True, "judge": False}),
        encoding="utf-8",
    )

    secret_prompt = "Unique prompt text that must stay redacted in default receipts"
    event = {
        "session_id": "gem-session-01",
        "hook_event_name": "BeforeAgent",
        "prompt": secret_prompt,
        "cwd": str(tmp_path),
    }

    started = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-m", "wary", "hook", "gemini-cli"],
        input=json.dumps(event),
        cwd=ROOT,
        env=_isolated_env(state_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    elapsed = time.perf_counter() - started

    assert proc.returncode == 0
    assert elapsed < 10.0, f"Unreachable loopback MCP should fail open quickly (took {elapsed:.2f}s)"
    out = json.loads(proc.stdout)
    assert out["hookSpecificOutput"]["hookEventName"] == "BeforeAgent"
    assert "Wary" in out["systemMessage"]

    session_dir = mem_dir / "turns" / "gem-session-01"
    json_receipts = [p for p in session_dir.glob("*.json") if p.name != "operator-status.json"]
    assert len(json_receipts) == 1
    receipt_text = json_receipts[0].read_text(encoding="utf-8")
    receipt_doc = json.loads(receipt_text)
    assert receipt_doc["diagnostics_full"] is False
    assert secret_prompt not in receipt_text


def test_gemini_cli_hook_delivery_silence_filtering_failure_and_dedup(tmp_path, monkeypatch):
    from wary.hooks import gemini_cli_memory, wary_prompt
    from wary.recall import context_assembly

    mem_dir = tmp_path / "memory"
    mem_dir.mkdir(parents=True)
    (mem_dir / "settings.json").write_text(
        json.dumps({"enabled": True, "all": True, "judge": False}),
        encoding="utf-8",
    )
    monkeypatch.setattr(wary_prompt, "MEMORY", mem_dir)
    monkeypatch.setattr(wary_prompt, "SWITCH", mem_dir / "settings.json")
    monkeypatch.setattr(wary_prompt, "ERROR_LOG", mem_dir / "errors.log")

    # 1. Non-BeforeAgent and subagent events return {} silently.
    assert gemini_cli_memory.hook({"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": "hi"}) == {}
    assert (
        gemini_cli_memory.hook(
            {"hook_event_name": "BeforeAgent", "session_id": "s1", "agent_id": "worker-1", "prompt": "hi"}
        )
        == {}
    )
    assert gemini_cli_memory.hook({"hook_event_name": "BeforeAgent", "prompt": "hi"}) == {}

    # 2. Memory delivery uses hookEventName="BeforeAgent" and mentions Gemini CLI in <wary-delivery>.
    monkeypatch.setattr(
        context_assembly,
        "assemble",
        lambda *a, **kw: {
            "status": "memory",
            "selection": "floor",
            "context": "<wary-memory>\n[rec-1] DECISION - derived statement: Keep Bolt on loopback.\n</wary-memory>",
            "kept": [{"record": "rec-1"}],
            "omitted": [],
            "source_conversations": 0,
        },
    )
    ev = {"hook_event_name": "BeforeAgent", "session_id": "gem-s2", "prompt": "How should we bind Neo4j?", "turn_id": "t1"}
    delivered = gemini_cli_memory.hook(ev)
    assert delivered["hookSpecificOutput"]["hookEventName"] == "BeforeAgent"
    assert "supplied to Gemini CLI" in delivered["hookSpecificOutput"]["additionalContext"]
    assert "<wary-delivery>" in delivered["hookSpecificOutput"]["additionalContext"]
    assert "Keep Bolt on loopback." in delivered["hookSpecificOutput"]["additionalContext"]

    # 3. Duplicate prompt with same turn_id suppresses re-delivery cleanly.
    assert gemini_cli_memory.hook(ev) == {}

    # 4. Quiet no-match returns {}.
    monkeypatch.setattr(
        context_assembly,
        "assemble",
        lambda *a, **kw: {"status": "no-match", "selection": "floor", "context": "", "kept": [], "omitted": []},
    )
    quiet = gemini_cli_memory.hook(
        {"hook_event_name": "BeforeAgent", "session_id": "gem-s2", "prompt": "What time is it?", "turn_id": "t2"}
    )
    assert quiet == {}

    # 5. failed() writes a privacy-safe receipt when original event is BeforeAgent (no agent_id, not disabled).
    fail_out = gemini_cli_memory.failed(
        RuntimeError("boom"),
        event={"hook_event_name": "BeforeAgent", "session_id": "gem-fail-1", "prompt": "secret"},
    )
    assert fail_out["hookSpecificOutput"]["hookEventName"] == "BeforeAgent"
    fail_files = list((mem_dir / "turns" / "gem-fail-1").glob("*.json"))
    assert len(fail_files) == 1
    assert "secret" not in fail_files[0].read_text(encoding="utf-8")

    # 6. failed() skips receipt writing for subagents and explicit_disabled tripwire.
    gemini_cli_memory.failed(
        RuntimeError("boom"),
        event={"hook_event_name": "BeforeAgent", "session_id": "gem-sub-1", "agent_id": "sub", "prompt": "x"},
    )
    assert not (mem_dir / "turns" / "gem-sub-1").exists()

    (mem_dir / "settings.json").write_text(
        json.dumps({"enabled": True, "all": True, "disabled_notice": "Paused for maintenance."}),
        encoding="utf-8",
    )
    disabled_out = gemini_cli_memory.hook(
        {"hook_event_name": "BeforeAgent", "session_id": "gem-dis-1", "prompt": "hello"}
    )
    assert disabled_out["hookSpecificOutput"]["hookEventName"] == "BeforeAgent"
    assert "Paused for maintenance." in disabled_out["systemMessage"]
    assert not (mem_dir / "turns" / "gem-dis-1").exists()


def test_gemini_cli_malformed_stdin_fails_open_exit_zero(tmp_path):
    state_root = tmp_path / "wary-state"
    proc = subprocess.run(
        [sys.executable, "-m", "wary", "hook", "gemini-cli"],
        input="{malformed json",
        cwd=ROOT,
        env=_isolated_env(state_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert proc.returncode == 0
    out = json.loads(proc.stdout)
    assert out["hookSpecificOutput"]["hookEventName"] == "BeforeAgent"


def test_wary_prompt_reads_gemini_cli_json_session_and_handles_edge_cases(tmp_path, monkeypatch):
    from wary.hooks import wary_prompt

    session_file = tmp_path / "session-2026-12-17.json"
    doc = {
        "sessionId": "gem-abc-123",
        "messages": [
            {
                "id": "m1",
                "type": "user",
                "timestamp": "2026-12-17T10:00:00Z",
                "content": "<wary-memory>old injected note</wary-memory>\nFirst question about Neo4j ports.",
            },
            {
                "id": "m2",
                "type": "gemini",
                "timestamp": "2026-12-17T10:00:05Z",
                "content": [{"text": "Use Bolt port 19187 on loopback."}],
            },
            {
                "id": "m3",
                "type": "user",
                "timestamp": "2026-12-17T10:01:00Z",
                "content": [{"text": "Follow-up about backups."}],
            },
            {
                "id": "m4",
                "type": "user",
                "timestamp": "2026-12-17T10:02:00Z",
                "content": "Current submitted prompt.",
            },
        ],
    }
    session_file.write_text(json.dumps(doc), encoding="utf-8")

    window: dict = {}
    conv = wary_prompt.conversation_text(str(session_file), "Current submitted prompt.", window=window)
    assert "First question about Neo4j ports." in conv
    assert "Use Bolt port 19187 on loopback." in conv
    assert "Follow-up about backups." in conv
    assert "old injected note" not in conv
    assert "Current submitted prompt." not in conv
    assert window["scope"] == "transcript tail"

    prev, info = wary_prompt.previous_prompt(str(session_file), "Current submitted prompt.")
    assert prev == "Follow-up about backups."
    assert info["previous_uuid"] == "m3"
    assert info["previous_timestamp"] == "2026-12-17T10:01:00Z"

    # Truncated JSON fails open gracefully.
    trunc = tmp_path / "truncated.json"
    trunc.write_text('{"sessionId": "gem-t", "messages": [{"type": "user", "content": "hi"', encoding="utf-8")
    assert wary_prompt.conversation_text(str(trunc), "now") == ""
    assert wary_prompt.previous_prompt(str(trunc), "now")[0] is None

    # Oversize JSON file beyond CONVERSATION_TAIL / SCAN returns empty / None and marks telemetry visibly.
    monkeypatch.setattr(wary_prompt, "CONVERSATION_TAIL", 64)
    monkeypatch.setattr(wary_prompt, "SCAN", 64)
    oversize_window: dict = {}
    assert wary_prompt.conversation_text(str(session_file), "Current submitted prompt.", window=oversize_window) == ""
    assert oversize_window.get("gemini_json_oversize") is True
    prev_over, info_over = wary_prompt.previous_prompt(str(session_file), "Current submitted prompt.")
    assert prev_over is None
    assert info_over.get("gemini_json_oversize") is True
