"""Tests for v1.0.0-alpha.46: Claude skill deduplication, `wary hook on` all-chats switch, seat dry-run readiness, and Windows deep-path snapshots."""
from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess

import pytest

from wary.extract import claude_seat, codex_seat, ingest
from wary.hooks import wary_prompt
from wary.intake import owner
from wary.setup import cli as setup_cli, connect, platform


def _skills_source(base: Path, names: list[str]) -> Path:
    src = base / "kit-src" / "skills"
    for name in names:
        (src / name).mkdir(parents=True)
        (src / name / "SKILL.md").write_text(f"---\nname: {name}\n---\n{name} body\n", encoding="utf-8")
    return src


def _enable_plugin(home: Path, enabled: bool) -> None:
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps({"enabledPlugins": {"wary@wary": enabled}}), encoding="utf-8")


def test_standalone_install_when_plugin_not_enabled(tmp_path):
    home, state = tmp_path / "home", tmp_path / "home" / "Wary"
    _enable_plugin(home, False)
    src = _skills_source(tmp_path, ["wary-traverse", "wary-reorient"])
    platform.install_skills(src, "claude", state_root=state, home=home, stream=io.StringIO())
    assert sorted(p.name for p in (home / ".claude/skills").iterdir()) == ["wary-reorient", "wary-traverse"]


def test_plugin_enabled_removes_managed_standalone_and_keeps_customized(tmp_path):
    home, state = tmp_path / "home", tmp_path / "home" / "Wary"
    src = _skills_source(tmp_path, ["wary-traverse", "wary-reorient"])
    _enable_plugin(home, False)
    platform.install_skills(src, "claude", state_root=state, home=home, stream=io.StringIO())

    custom = home / ".claude/skills/wary-loose-ends"
    custom.mkdir(parents=True)
    (custom / "SKILL.md").write_text("my own version\n", encoding="utf-8")
    (src / "wary-loose-ends").mkdir()
    (src / "wary-loose-ends/SKILL.md").write_text("---\nname: wary-loose-ends\n---\nshipped\n", encoding="utf-8")
    unrelated = home / ".claude/skills/not-wary"
    unrelated.mkdir(parents=True)
    (unrelated / "SKILL.md").write_text("someone else's skill\n", encoding="utf-8")

    (state / "claude-plugin/wary").mkdir(parents=True)
    _enable_plugin(home, True)
    log = io.StringIO()
    installed = platform.install_skills(src, "claude", state_root=state, home=home, stream=log)

    left = sorted(p.name for p in (home / ".claude/skills").iterdir() if not p.name.startswith("."))
    assert left == ["not-wary", "wary-loose-ends"], log.getvalue()
    assert (custom / "SKILL.md").read_text(encoding="utf-8") == "my own version\n"
    assert all(path.is_file() for path in installed.values()), installed
    assert sorted(p.name for p in (state / "claude-plugin/wary/skills").iterdir()) == ["wary-loose-ends", "wary-reorient", "wary-traverse"]
    assert (state / "kit/skills/wary-traverse/SKILL.md").is_file()


def test_plugin_enabled_without_staged_plugin_dir_returns_durable_paths(tmp_path):
    home, state = tmp_path / "home", tmp_path / "home" / "Wary"
    src = _skills_source(tmp_path, ["wary-traverse"])
    _enable_plugin(home, True)
    installed = platform.install_skills(src, "claude", state_root=state, home=home, stream=io.StringIO())
    assert installed["wary-traverse"] == state / "kit/skills/wary-traverse/SKILL.md"
    assert installed["wary-traverse"].is_file()


def test_remove_is_idempotent(tmp_path):
    home, state = tmp_path / "home", tmp_path / "home" / "Wary"
    _enable_plugin(home, False)
    src = _skills_source(tmp_path, ["wary-traverse"])
    platform.install_skills(src, "claude", state_root=state, home=home, stream=io.StringIO())
    assert platform.remove_managed_client_skills("claude", state_root=state, home=home, stream=io.StringIO()) == ["wary-traverse"]
    assert platform.remove_managed_client_skills("claude", state_root=state, home=home, stream=io.StringIO()) == []


def test_connect_claude_removes_standalone_duplicates_when_plugin_installs(tmp_path, monkeypatch):
    home, state = tmp_path / "home", tmp_path / "home" / "Wary"
    src = _skills_source(tmp_path, ["wary-traverse", "wary-reorient"])
    _enable_plugin(home, False)
    platform.install_skills(src, "claude", state_root=state, home=home, stream=io.StringIO())
    assert sorted(p.name for p in (home / ".claude/skills").iterdir()) == ["wary-reorient", "wary-traverse"]

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setattr(connect.shutil, "which", lambda name: "claude.exe" if "claude" in name else None)
    monkeypatch.setattr(
        connect.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "ok\n", ""),
    )
    res = connect.connect_claude(
        connect.DEFAULT_MCP_URL,
        home=None,
        state_root=state,
        skills_source=src,
        register_hook=True,
    )
    assert res["plugin_installed"] is True
    assert res["standalone_skills_removed"] == ["wary-reorient", "wary-traverse"]
    assert list((home / ".claude/skills").iterdir()) == []


def test_wary_hook_on_enables_all_chats_after_arm_or_off(tmp_path, monkeypatch, capsys):
    mem_dir = tmp_path / "memory"
    monkeypatch.setattr(wary_prompt, "MEMORY", mem_dir)
    monkeypatch.setattr(wary_prompt, "SWITCH", mem_dir / "settings.json")

    wary_prompt.control(["arm", "1"])
    armed = json.loads((mem_dir / "settings.json").read_text(encoding="utf-8"))
    assert armed["enabled"] is True and armed["all"] is False and armed["arm"] == 1

    wary_prompt.control(["off"])
    off = json.loads((mem_dir / "settings.json").read_text(encoding="utf-8"))
    assert off["enabled"] is False and off["all"] is False

    wary_prompt.control(["on"])
    on = json.loads((mem_dir / "settings.json").read_text(encoding="utf-8"))
    assert on["enabled"] is True and on["all"] is True
    capsys.readouterr()


def test_seat_status_reports_missing_signed_out_and_signed_in(monkeypatch):
    monkeypatch.setattr(claude_seat, "_resolve_executable", lambda: None)
    missing = claude_seat.check_seat_status()
    assert missing["ok"] is False and missing["executable_found"] is False and missing["signed_in"] is False

    monkeypatch.setattr(claude_seat, "_resolve_executable", lambda: "claude.exe")
    monkeypatch.setattr(
        claude_seat,
        "_run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, b'{"loggedIn": false}', b""),
    )
    out = claude_seat.check_seat_status()
    assert out["ok"] is False and out["executable_found"] is True and out["signed_in"] is False

    monkeypatch.setattr(
        claude_seat,
        "_run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, b'{"loggedIn": true}', b""),
    )
    ok = claude_seat.check_seat_status()
    assert ok["ok"] is True and ok["signed_in"] is True

    monkeypatch.setattr(codex_seat, "_resolve_executable", lambda: "codex.exe")
    monkeypatch.setattr(
        codex_seat,
        "_run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, b"Logged in using ChatGPT\n", b""),
    )
    cx_ok = codex_seat.check_seat_status()
    assert cx_ok["ok"] is True and cx_ok["signed_in"] is True


def test_ingest_dry_run_fails_closed_when_seat_signed_out(tmp_path, monkeypatch, capsys):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("llm:\n  provider: claude-seat\nembedder:\n  provider: local\n", encoding="utf-8")
    monkeypatch.setenv("WARY_CONFIG", str(cfg))
    monkeypatch.setenv("WARY_NO_KEYCHAIN", "1")
    monkeypatch.setenv("WARY_NO_DOTENV", "1")
    monkeypatch.setenv("WARY_SCRUB_PATTERNS", r"\bTEST-\d{4}\b")
    monkeypatch.setattr(owner, "_CONFIG_CACHE", None)
    monkeypatch.setattr(
        ingest,
        "_check_seat_readiness",
        lambda provider: {
            "provider": provider,
            "executable_found": True,
            "signed_in": False,
            "ok": False,
            "error": "Claude Code must be signed in (`claude auth login`) to use --provider claude-seat",
        },
    )
    monkeypatch.setattr(ingest, "run", lambda cmd, env, *_: None)
    with pytest.raises(SystemExit, match="Claude Code must be signed in"):
        ingest.main([
            "--selection", "personal",
            "--run", str(tmp_path / "run"),
            "--group", "wary-dev-seat-dryrun",
            "--provider", "claude-seat",
            "--dry-run",
        ])
    preview = json.loads(capsys.readouterr().out.strip().splitlines()[-1])["inference_routes"]
    assert preview["seat_status"]["signed_in"] is False
    assert not (tmp_path / "run").exists()


def test_setup_status_includes_seat_auth_for_detected_clients(tmp_path, monkeypatch):
    monkeypatch.setattr(setup_cli, "detect_clients", lambda: ["claude"])
    monkeypatch.setattr(setup_cli, "detect_gpu", lambda: {"has_suitable_gpu": False, "gpus": [], "recommendation": "cpu_onnx_fallback"})
    monkeypatch.setattr(setup_cli, "discover_neo4j", lambda state_root=None: {"running_bolt_ports": [], "neo4j_homes": [], "java_found": False})
    monkeypatch.setattr(
        claude_seat,
        "check_seat_status",
        lambda timeout=8.0: {"provider": "claude-seat", "executable_found": True, "signed_in": False, "ok": False, "error": "signed out"},
    )
    report = setup_cli.collect_status(state_root=tmp_path / "Wary")
    assert report["seat_auth"]["claude-seat"]["signed_in"] is False
    assert "codex-seat" not in report["seat_auth"]


def test_claude_is_logged_in_rejects_not_logged_in_and_nonzero_exit():
    assert claude_seat._is_logged_in(subprocess.CompletedProcess(["claude"], 0, b"Not logged in\n", b"")) is False
    assert claude_seat._is_logged_in(subprocess.CompletedProcess(["claude"], 1, b'{"loggedIn": true}', b"")) is False
    assert claude_seat._is_logged_in(subprocess.CompletedProcess(["claude"], 0, b'{"loggedIn": true}', b"")) is True
    assert claude_seat._is_logged_in(subprocess.CompletedProcess(["claude"], 0, b"Logged in as user\n", b"")) is True


def test_skill_dedup_preserves_directory_with_extra_user_helper_file(tmp_path):
    home, state = tmp_path / "home", tmp_path / "home" / "Wary"
    src = _skills_source(tmp_path, ["wary-traverse"])
    _enable_plugin(home, False)
    platform.install_skills(src, "claude", state_root=state, home=home, stream=io.StringIO())
    # Replace symlink/copy with a real directory containing the shipped SKILL.md plus a user-added helper.
    entry = home / ".claude/skills/wary-traverse"
    platform._remove_existing_entry(entry)
    entry.mkdir(parents=True)
    (entry / "SKILL.md").write_bytes((src / "wary-traverse/SKILL.md").read_bytes())
    (entry / "my-notes.md").write_text("keep me\n", encoding="utf-8")

    (state / "claude-plugin/wary").mkdir(parents=True)
    _enable_plugin(home, True)
    platform.install_skills(src, "claude", state_root=state, home=home, stream=io.StringIO())
    assert (entry / "my-notes.md").read_text(encoding="utf-8") == "keep me\n"


def test_connect_claude_does_not_remove_standalone_skills_when_plugin_update_fails(tmp_path, monkeypatch):
    home, state = tmp_path / "home", tmp_path / "home" / "Wary"
    src = _skills_source(tmp_path, ["wary-traverse"])
    _enable_plugin(home, False)
    platform.install_skills(src, "claude", state_root=state, home=home, stream=io.StringIO())

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setattr(connect.shutil, "which", lambda name: "claude.exe" if "claude" in name else None)

    def fake_run(cmd, **kw):
        if "install" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "already installed")
        if "update" in cmd and "wary@wary" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "update failed")
        return subprocess.CompletedProcess(cmd, 0, "ok\n", "")

    monkeypatch.setattr(connect.subprocess, "run", fake_run)
    res = connect.connect_claude(connect.DEFAULT_MCP_URL, home=None, state_root=state, skills_source=src, register_hook=True)
    assert res["plugin_installed"] is False
    assert (home / ".claude/skills/wary-traverse/SKILL.md").is_file()


def test_connect_claude_removes_prior_direct_hook_when_migrating_to_plugin(tmp_path, monkeypatch):
    import sys

    home, state = tmp_path / "home", tmp_path / "home" / "Wary"
    src = _skills_source(tmp_path, ["wary-traverse"])
    settings_path = home / ".claude/settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps({
        "hooks": {
            "UserPromptSubmit": [
                {"hooks": [{"type": "command", "command": f'"{sys.executable}" -m wary hook', "timeout": 120}]},
                {"hooks": [{"type": "command", "command": '"python" /work/wary-tools/hooks/notify.py', "timeout": 30}]},
            ]
        }
    }), encoding="utf-8")

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setattr(connect.shutil, "which", lambda name: "claude.exe" if "claude" in name else None)
    monkeypatch.setattr(connect.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "ok\n", ""))
    res = connect.connect_claude(connect.DEFAULT_MCP_URL, home=None, state_root=state, skills_source=src, register_hook=True)
    assert res["plugin_installed"] is True
    assert res.get("prior_direct_hook_removed") is True
    updated = json.loads(settings_path.read_text(encoding="utf-8"))
    cmds = [h["command"] for g in updated["hooks"]["UserPromptSubmit"] for h in g["hooks"]]
    assert cmds == ['"python" /work/wary-tools/hooks/notify.py']


def test_recurring_capture_skips_snapshot_for_withdrawn_and_does_not_starve_cap(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from wary.intake import personal_sources as personal, recurring_sources, scrub

    monkeypatch.setattr(owner, "ROOT", tmp_path)
    monkeypatch.setattr(personal, "MANIFEST", tmp_path / "data/state/personal-sources.json")
    monkeypatch.setenv("WARY_NO_DOTENV", "1")
    screen = tmp_path / "screen.txt"
    screen.write_text("pattern: UNMATCHED_ALPHA46_TEST\n", encoding="utf-8")
    monkeypatch.setattr(scrub, "SCREEN_PATH", screen)

    src_dir = tmp_path / "native"
    src_dir.mkdir()

    def write_rollout(name: str, sid: str, ts: str, text: str) -> Path:
        p = src_dir / name
        rows = [
            {"type": "session_meta", "timestamp": ts, "payload": {"id": sid, "source": "cli"}},
            {"type": "response_item", "timestamp": ts, "payload": {
                "type": "message", "id": f"m-{sid}", "role": "user",
                "content": [{"type": "input_text", "text": text}],
            }},
        ]
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        return p

    p_new = write_rollout("rollout-2026-12-15T10-00-00-11111111-1111-4111-8111-111111111111.jsonl",
                          "11111111-1111-4111-8111-111111111111", "2026-12-15T10:00:00Z", "Newest chat one.")
    p_old = write_rollout("rollout-2026-12-10T10-00-00-22222222-2222-4222-8222-222222222222.jsonl",
                          "22222222-2222-4222-8222-222222222222", "2026-12-10T10:00:00Z", "Older chat two.")
    scopes = [{"kind": "codex", "path": str(src_dir)}]
    now_iso = datetime.now(timezone.utc).isoformat()

    # Run 1 with max_sources=1: admits newest only, does NOT write snapshot for deferred older chat!
    r1 = recurring_sources.capture_sources(scopes, tmp_path / "run1", approved_by="Owner", approved_at=now_iso, max_sources=1)
    assert not r1["errors"]
    assert len(r1["sources"]) == 1 and "11111111" in r1["sources"][0]["ref"]
    assert r1.get("deferred_by_max_sources") == 1
    assert len(list((tmp_path / "run1/snaps").rglob("*.jsonl"))) == 1

    # Run 2 with max_sources=1: newest is unchanged, so older eligible chat MUST NOT be starved!
    r2 = recurring_sources.capture_sources(scopes, tmp_path / "run2", approved_by="Owner", approved_at=now_iso, max_sources=1)
    assert not r2["errors"]
    assert any("22222222" in ref for ref in r2["refs"]), r2

    # Mark newest withdrawn, append new bytes to it, and verify Run 3 writes ZERO snapshot for withdrawn source!
    manifest = json.loads(personal.MANIFEST.read_text(encoding="utf-8"))
    for row in manifest["sources"]:
        if "11111111" in row["ref"]:
            row["withdrawn_at"] = now_iso
    personal.MANIFEST.write_text(json.dumps(manifest), encoding="utf-8")
    write_rollout(p_new.name, "11111111-1111-4111-8111-111111111111", "2026-12-16T10:00:00Z", "Sensitive post-withdrawal text.")

    r3 = recurring_sources.capture_sources(scopes, tmp_path / "run3", approved_by="Owner", approved_at=now_iso, max_sources=5)
    assert not r3["errors"]
    assert any(ex.get("reason") == "withdrawn by owner" for ex in r3["excluded"])
    snaps3 = list((tmp_path / "run3").rglob("*.jsonl"))
    assert not any("11111111" in s.name for s in snaps3), snaps3


def test_retired_durable_skill_with_extra_user_file_is_preserved(tmp_path):
    home, state = tmp_path / "home", tmp_path / "home" / "Wary"
    src = _skills_source(tmp_path, ["wary-traverse"])
    old_durable = state / "kit/skills/wary-onboard"
    old_durable.mkdir(parents=True)
    (old_durable / "SKILL.md").write_text("old shipped\n", encoding="utf-8")
    (old_durable / "custom-helper.txt").write_text("do not delete\n", encoding="utf-8")
    ledger = state / "kit" / platform.MANAGED_SKILLS_LEDGER
    ledger.write_text(json.dumps({
        "schema": "wary-managed-skills-v1",
        "skills": {"wary-onboard": [platform._sha256_bytes(b"old shipped\n")]},
    }), encoding="utf-8")

    _enable_plugin(home, False)
    platform.install_skills(src, "claude", state_root=state, home=home, stream=io.StringIO())
    assert (old_durable / "custom-helper.txt").read_text(encoding="utf-8") == "do not delete\n"


def test_connect_claude_runs_plugin_update_when_install_exits_zero_with_already(tmp_path, monkeypatch):
    home, state = tmp_path / "home", tmp_path / "home" / "Wary"
    src = _skills_source(tmp_path, ["wary-traverse"])
    _enable_plugin(home, False)
    platform.install_skills(src, "claude", state_root=state, home=home, stream=io.StringIO())

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setattr(connect.shutil, "which", lambda name: "claude.exe" if "claude" in name else None)
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(list(cmd))
        if cmd[1:3] == ["plugin", "install"]:
            # Claude Code CLI returns exit 0 with "already installed" when upgrading an existing plugin.
            return subprocess.CompletedProcess(cmd, 0, "Plugin wary@wary is already installed.\n", "")
        return subprocess.CompletedProcess(cmd, 0, "ok\n", "")

    monkeypatch.setattr(connect.subprocess, "run", fake_run)
    res = connect.connect_claude(connect.DEFAULT_MCP_URL, home=None, state_root=state, skills_source=src, register_hook=True)
    assert res["plugin_installed"] is True
    assert res["plugin_updated"] is True
    assert any(c[1:4] == ["plugin", "update", "wary@wary"] for c in calls), calls
    assert any(c[1:5] == ["plugin", "marketplace", "update", "wary"] for c in calls), calls
    assert list((home / ".claude/skills").iterdir()) == []

    # Same exit-0 "already" path must keep standalone skills AND NOT register a duplicate direct hook if plugin update fails.
    platform.install_skills(src, "claude", state_root=state, home=home, stream=io.StringIO())
    settings_path = home / ".claude/settings.json"

    def fake_run_fail_update(cmd, **kw):
        if cmd[1:3] == ["plugin", "install"]:
            return subprocess.CompletedProcess(cmd, 0, "Plugin wary@wary is already installed.\n", "")
        if cmd[1:4] == ["plugin", "update", "wary@wary"]:
            return subprocess.CompletedProcess(cmd, 1, "", "cache lock error")
        return subprocess.CompletedProcess(cmd, 0, "ok\n", "")

    monkeypatch.setattr(connect.subprocess, "run", fake_run_fail_update)
    res_fail = connect.connect_claude(connect.DEFAULT_MCP_URL, home=None, state_root=state, skills_source=src, register_hook=True)
    assert res_fail["plugin_updated"] is False
    assert res_fail["plugin_installed"] is False
    assert res_fail["plugin_already_present"] is True
    assert res_fail["plugin_update_failed"] is True
    assert "cache lock error" in res_fail["plugin_update_error"]
    assert res_fail["hook_registered"] is False
    assert (home / ".claude/skills/wary-traverse/SKILL.md").is_file()
    # Must NOT have added a duplicate direct hook on top of the existing installed plugin.
    fail_settings = json.loads(settings_path.read_text(encoding="utf-8"))
    assert "UserPromptSubmit" not in fail_settings.get("hooks", {})

    # A failed marketplace update must fail closed even when enabledPlugins was not pre-set and install would exit 0.
    fresh_home = tmp_path / "fresh_home"
    fresh_state = fresh_home / "Wary"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(fresh_home / ".claude"))
    platform.install_skills(src, "claude", state_root=fresh_state, home=fresh_home, stream=io.StringIO())
    mkt_calls: list[list[str]] = []

    def fake_run_fail_marketplace_no_flag(cmd, **kw):
        mkt_calls.append(list(cmd))
        if cmd[1:4] == ["plugin", "marketplace", "add"]:
            return subprocess.CompletedProcess(cmd, 1, "", "already exists")
        if cmd[1:5] == ["plugin", "marketplace", "update", "wary"]:
            return subprocess.CompletedProcess(cmd, 1, "", "marketplace index locked")
        return subprocess.CompletedProcess(cmd, 0, "ok\n", "")

    monkeypatch.setattr(connect.subprocess, "run", fake_run_fail_marketplace_no_flag)
    res_mkt = connect.connect_claude(connect.DEFAULT_MCP_URL, home=None, state_root=fresh_state, skills_source=src, register_hook=True)
    assert res_mkt["marketplace_updated"] is False
    assert res_mkt["plugin_updated"] is False
    assert res_mkt["plugin_installed"] is False
    assert res_mkt["plugin_update_failed"] is True
    assert res_mkt["hook_registered"] is False
    assert not any(c[1:3] == ["mcp", "add"] for c in mkt_calls), mkt_calls
    assert not any(c[1:3] == ["plugin", "install"] for c in mkt_calls), mkt_calls
    assert "marketplace index locked" in res_mkt["plugin_update_error"]
    assert (fresh_home / ".claude/skills/wary-traverse/SKILL.md").is_file()
    if (fresh_home / ".claude/settings.json").is_file():
        assert "UserPromptSubmit" not in json.loads((fresh_home / ".claude/settings.json").read_text(encoding="utf-8")).get("hooks", {})

    # TimeoutExpired or OSError during marketplace update must also trip plugin_update_failed and skip fallbacks.
    for exc_obj in (subprocess.TimeoutExpired(["claude"], 20), OSError("cli spawn error")):
        err_calls: list[list[str]] = []

        def fake_run_raise(cmd, **kw):
            err_calls.append(list(cmd))
            if cmd[1:4] == ["plugin", "marketplace", "add"]:
                return subprocess.CompletedProcess(cmd, 1, "", "already exists")
            if cmd[1:5] == ["plugin", "marketplace", "update", "wary"]:
                raise exc_obj
            return subprocess.CompletedProcess(cmd, 0, "ok\n", "")

        monkeypatch.setattr(connect.subprocess, "run", fake_run_raise)
        res_exc = connect.connect_claude(connect.DEFAULT_MCP_URL, home=None, state_root=fresh_state, skills_source=src, register_hook=True)
        assert res_exc["plugin_update_failed"] is True
        assert res_exc["plugin_installed"] is False
        assert res_exc["hook_registered"] is False
        assert not any(c[1:3] == ["mcp", "add"] for c in err_calls), err_calls


def test_claude_migration_preserves_matcher_other_venv_and_customized_hooks(tmp_path, monkeypatch):
    import os

    home, state = tmp_path / "home", tmp_path / "home" / "Wary"
    src = _skills_source(tmp_path, ["wary-traverse"])
    bin_dir = tmp_path / "venv" / ("Scripts" if os.name == "nt" else "bin")
    bin_dir.mkdir(parents=True)
    fake_py = bin_dir / ("python.exe" if os.name == "nt" else "python")
    other_py = tmp_path / "other_venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    wrapper_exe = bin_dir / ("mywrapper.exe" if os.name == "nt" else "mywrapper")
    fake_py.write_text("", encoding="utf-8")
    wrapper_exe.write_text("", encoding="utf-8")

    settings_path = home / ".claude/settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps({
        "hooks": {
            "UserPromptSubmit": [
                # 1. Standard default hook for THIS venv -> MUST be removed on plugin migration.
                {"hooks": [{"type": "command", "command": f'"{fake_py}" -m wary hook', "timeout": 120}]},
                # 2. Matcher-scoped hook for OTHER venv -> MUST be preserved!
                {"matcher": "project-foo", "hooks": [{"type": "command", "command": f'"{other_py}" -m wary hook', "timeout": 120}]},
                # 3. Customized timeout (75s) for THIS venv -> MUST be preserved!
                {"hooks": [{"type": "command", "command": f'"{fake_py}" -m wary hook', "timeout": 75}]},
                # 4. Same-dir non-Python wrapper -> MUST be preserved!
                {"hooks": [{"type": "command", "command": f'"{wrapper_exe}" -m wary hook', "timeout": 120}]},
                # 5. Bare `python` with unknown venv -> MUST be preserved!
                {"hooks": [{"type": "command", "command": '"python" -m wary hook', "timeout": 120}]},
            ]
        }
    }), encoding="utf-8")

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setattr(connect.shutil, "which", lambda name: "claude.exe" if "claude" in name else None)
    monkeypatch.setattr(connect.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "ok\n", ""))
    res = connect.connect_claude(
        connect.DEFAULT_MCP_URL,
        home=None,
        state_root=state,
        skills_source=src,
        register_hook=True,
        python_exe=fake_py,
    )
    assert res["plugin_installed"] is True
    assert res.get("prior_direct_hook_removed") is True
    assert len(res.get("preserved_wary_hooks", [])) == 4
    updated = json.loads(settings_path.read_text(encoding="utf-8"))
    remaining = updated["hooks"]["UserPromptSubmit"]
    assert len(remaining) == 4
    assert remaining[0].get("matcher") == "project-foo"
    assert remaining[1]["hooks"][0]["timeout"] == 75
    assert wrapper_exe.name in remaining[2]["hooks"][0]["command"]
    assert remaining[3]["hooks"][0]["command"] == '"python" -m wary hook'

    # Direct hook merge must also refuse to overwrite a custom 75s timeout or custom statusMessage or non-Python wrapper.
    for bad_hook in (
        {"type": "command", "command": f'"{fake_py}" -m wary hook', "timeout": 75},
        {"type": "command", "command": f'"{fake_py}" -m wary hook', "timeout": 120, "statusMessage": "Custom label"},
        {"type": "command", "command": f'"{wrapper_exe}" -m wary hook', "timeout": 120},
    ):
        direct_doc = {"hooks": {"UserPromptSubmit": [{"hooks": [bad_hook]}]}}
        target_entry = {"type": "command", "command": f'"{fake_py}" -m wary hook', "statusMessage": "Wary memory", "timeout": 120}
        with pytest.raises(ValueError, match="existing Wary prompt hook differs"):
            connect._merge_user_prompt_hook(direct_doc, target_entry)


def test_hooks_use_branded_status_message_and_upgrade_same_venv_python_to_wary_exe(tmp_path):
    import os

    home, state = tmp_path / "home", tmp_path / "home" / "Wary"
    bin_dir = tmp_path / "venv" / ("Scripts" if os.name == "nt" else "bin")
    bin_dir.mkdir(parents=True)
    fake_py = bin_dir / ("python.exe" if os.name == "nt" else "python")
    fake_wary = bin_dir / ("wary.exe" if os.name == "nt" else "wary")
    fake_py.write_text("", encoding="utf-8")
    fake_wary.write_text("", encoding="utf-8")

    # Pre-seed an alpha.46 Codex hooks.json using `python -m wary hook codex` from the SAME venv.
    codex_hooks = home / ".codex/hooks.json"
    codex_hooks.parent.mkdir(parents=True, exist_ok=True)
    old_args = [fake_py.as_posix(), "-m", "wary", "hook", "codex"]
    old_entry = {
        "type": "command",
        "command": f"'{old_args[0]}' -m wary hook codex",
        "timeout": 120,
    }
    if os.name == "nt":
        old_entry["commandWindows"] = "& " + " ".join(f"'{a}'" for a in old_args)
    codex_hooks.write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [old_entry]}]}}), encoding="utf-8")

    res_cx = connect.connect_codex(
        connect.DEFAULT_MCP_URL,
        home=home,
        state_root=state,
        register_hook=True,
        python_exe=fake_py,
    )
    assert res_cx["hook_registered"] is True
    cx_doc = json.loads(codex_hooks.read_text(encoding="utf-8"))
    cx_hook = cx_doc["hooks"]["UserPromptSubmit"][0]["hooks"][0]
    assert cx_hook["statusMessage"] == "Wary memory"
    assert fake_wary.name in cx_hook["command"] and "hook codex" in cx_hook["command"]
    assert "-m wary" not in cx_hook["command"]
    if os.name == "nt":
        assert fake_wary.name in cx_hook["commandWindows"] and "'hook' 'codex'" in cx_hook["commandWindows"]

    # Claude direct settings & staged plugin hooks also carry statusMessage and prefer wary binary.
    claude_settings = home / ".claude/settings.json"
    claude_settings.parent.mkdir(parents=True, exist_ok=True)
    claude_settings.write_text(
        json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": f'"{fake_py}" -m wary hook', "timeout": 120}]}]}}),
        encoding="utf-8",
    )
    res_cl = connect.connect_claude(
        connect.DEFAULT_MCP_URL,
        home=home,
        state_root=state,
        register_hook=True,
        python_exe=fake_py,
    )
    assert res_cl["hook_registered"] is True
    cl_doc = json.loads(claude_settings.read_text(encoding="utf-8"))
    cl_hook = cl_doc["hooks"]["UserPromptSubmit"][0]["hooks"][0]
    assert cl_hook["statusMessage"] == "Wary memory"
    assert fake_wary.name in cl_hook["command"] and "-m wary" not in cl_hook["command"]
    plugin_hooks = json.loads((state / "claude-plugin/wary/hooks/hooks.json").read_text(encoding="utf-8"))
    pl_hook = plugin_hooks["hooks"]["UserPromptSubmit"][0]["hooks"][0]
    assert pl_hook["statusMessage"] == "Wary memory"
    assert fake_wary.name in pl_hook["command"]

    # A Wary hook pointing at a DIFFERENT venv must still fail closed rather than silently overwriting.
    other_py = tmp_path / "other_venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    codex_hooks.write_text(
        json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": f"'{other_py.as_posix()}' -m wary hook codex", "timeout": 120}]}]}}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="existing Wary prompt hook differs"):
        connect.connect_codex(
            connect.DEFAULT_MCP_URL,
            home=home,
            state_root=state,
            register_hook=True,
            python_exe=fake_py,
        )


def test_windows_database_autostart_uses_non_admin_user_task_with_ownership_guard(tmp_path, monkeypatch):
    import os
    from wary.setup import database

    if os.name != "nt":
        pytest.skip("Windows scheduled task test")

    state = tmp_path / "WaryState"
    state.mkdir()
    captured: list[tuple[list[str], dict]] = []

    def fake_run(cmd, **kwargs):
        captured.append((list(cmd), kwargs))
        out = "REMOVED\n" if "Unregister-ScheduledTask" in cmd[-1] else ""
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(database.subprocess, "run", fake_run)
    res = database.configure_autostart(state)
    assert res["enabled"] is True and res["task"] == "Wary Services" and res["scope"] == "current_user_limited"
    assert "Wary Engine" in res["description"]
    launcher = Path(res["launcher"])
    assert launcher.is_file()
    launcher_text = launcher.read_text(encoding="utf-8")
    assert "REM Wary Engine:" in launcher_text
    assert "database start" in launcher_text
    assert "serve --transport http" in launcher_text

    reg_cmd, reg_kw = captured[0]
    script = reg_cmd[-1]
    assert reg_kw["env"]["WARY_TASK_KIND"] == "logon"
    assert reg_kw["env"]["WARY_TASK_UNLIMITED"] == "1"
    assert "-AtLogOn -User $u" in script
    assert "-LogonType Interactive -RunLevel Limited" in script
    assert "AllowStartIfOnBatteries" in script and "DontStopIfGoingOnBatteries" in script
    assert "[TimeSpan]::Zero" in script
    assert "WARY_TASK_UNOWNED" in script
    assert "-TaskPath '\\'" in script
    assert "CmdletizationQuery_NotFound" in script
    assert "ObjectNotFound" in script
    assert "System32" in script and "conhost.exe" in script
    assert "if errorlevel 1 exit /b %errorlevel%" in launcher_text
    assert 'start "" /B' not in launcher_text

    # Ownership refusal (exit 3) surfaces as RuntimeError on both enable and disable.
    def fake_unowned(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd,
            3,
            "",
            "WARY_TASK_UNOWNED: Existing scheduled task 'Wary Services' points to [other.ps1], not [start-services.cmd].",
        )

    monkeypatch.setattr(database.subprocess, "run", fake_unowned)
    with pytest.raises(RuntimeError, match="WARY_TASK_UNOWNED"):
        database.configure_autostart(state)
    with pytest.raises(RuntimeError, match="WARY_TASK_UNOWNED"):
        database.configure_autostart(state, disable=True)



