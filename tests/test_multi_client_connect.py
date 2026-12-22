"""Wave 1 multi-client detection, skill roots, and MCP/hook connection tests."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys

import pytest


def test_detect_clients_isolation_and_gemini_antigravity_separation(tmp_path, monkeypatch):
    from wary.setup import platform as sp

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path / "host-copilot"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "host-codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "host-claude"))

    assert sp.detect_clients(home=fake_home) == []

    # Antigravity writes ~/.gemini/antigravity and ~/.gemini/config; that must NEVER trigger gemini-cli.
    (fake_home / ".gemini/antigravity").mkdir(parents=True)
    (fake_home / ".gemini/config").mkdir(parents=True)
    assert sp.detect_clients(home=fake_home) == ["antigravity"]

    # Adding ~/.gemini/settings.json triggers gemini-cli.
    (fake_home / ".gemini/settings.json").write_text("{}\n", encoding="utf-8")
    assert sp.detect_clients(home=fake_home) == ["antigravity", "gemini-cli"]

    # Removing settings.json and adding ~/.gemini/tmp also triggers gemini-cli.
    (fake_home / ".gemini/settings.json").unlink()
    (fake_home / ".gemini/tmp").mkdir(parents=True)
    assert sp.detect_clients(home=fake_home) == ["antigravity", "gemini-cli"]

    # Cursor, Windsurf, and Copilot dirs under isolated home are detected cleanly.
    (fake_home / ".cursor").mkdir()
    (fake_home / ".codeium/windsurf").mkdir(parents=True)
    (fake_home / ".copilot").mkdir()
    assert sp.detect_clients(home=fake_home) == [
        "antigravity",
        "copilot",
        "cursor",
        "gemini-cli",
        "windsurf",
    ]


def test_client_skill_roots_for_all_supported_clients_and_env_isolation(tmp_path, monkeypatch):
    from wary.setup import platform as sp

    assert set(sp.SUPPORTED_CLIENTS) == {
        "codex",
        "claude",
        "antigravity",
        "copilot",
        "cursor",
        "gemini-cli",
        "windsurf",
    }

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    custom_copilot = tmp_path / "custom-copilot"
    monkeypatch.setenv("COPILOT_HOME", str(custom_copilot))

    # Explicit home= ignores host COPILOT_HOME.
    assert sp.client_skill_root("copilot", home=fake_home) == (fake_home / ".copilot/skills").resolve()
    assert sp.client_skill_root("cursor", home=fake_home) == (fake_home / ".cursor/skills").resolve()
    assert sp.client_skill_root("gemini-cli", home=fake_home) == (fake_home / ".gemini/skills").resolve()
    assert sp.client_skill_root("windsurf", home=fake_home) == (fake_home / ".codeium/windsurf/skills").resolve()

    # When home is None, COPILOT_HOME is respected.
    assert sp.client_skill_root("copilot") == (custom_copilot / "skills").resolve()


def test_connect_cursor_and_windsurf_preserve_existing_servers_and_fail_closed(tmp_path, monkeypatch):
    from wary.setup import connect

    monkeypatch.setenv("WARY_NO_HEALTH_PROBE", "1")
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    # Cursor: preserves existing servers and writes mcpServers.wary.url.
    cursor_cfg = fake_home / ".cursor/mcp.json"
    cursor_cfg.parent.mkdir(parents=True)
    cursor_cfg.write_text(json.dumps({"mcpServers": {"other": {"url": "http://127.0.0.1:9999/mcp/"}}}), encoding="utf-8")

    cur = connect.connect_client("cursor", url="http://127.0.0.1:18090/mcp/", home=fake_home, register_hook=True)
    assert cur["mcp_registered"] is True
    assert cur["mcp_trusted"] is False
    assert cur["hook_registered"] is False
    assert "beforeSubmitPrompt" in cur["note"]
    cur_doc = json.loads(cursor_cfg.read_text(encoding="utf-8"))
    assert cur_doc["mcpServers"]["other"] == {"url": "http://127.0.0.1:9999/mcp/"}
    assert cur_doc["mcpServers"]["wary"] == {"url": "http://127.0.0.1:18090/mcp/"}

    # Windsurf: preserves existing servers and writes mcpServers.wary.serverUrl.
    windsurf_cfg = fake_home / ".codeium/windsurf/mcp_config.json"
    windsurf_cfg.parent.mkdir(parents=True)
    windsurf_cfg.write_text(json.dumps({"mcpServers": {"keep": {"serverUrl": "http://127.0.0.1:8888/mcp/"}}}), encoding="utf-8")

    ws = connect.connect_client("windsurf", url="http://127.0.0.1:18090/mcp/", home=fake_home, register_hook=True)
    assert ws["mcp_registered"] is True
    assert ws["mcp_trusted"] is False
    assert ws["hook_registered"] is False
    assert "pre_user_prompt" in ws["note"]
    ws_doc = json.loads(windsurf_cfg.read_text(encoding="utf-8"))
    assert ws_doc["mcpServers"]["keep"] == {"serverUrl": "http://127.0.0.1:8888/mcp/"}
    assert ws_doc["mcpServers"]["wary"] == {"serverUrl": "http://127.0.0.1:18090/mcp/"}

    # Fail-closed when mcpServers is not a dict: raises ValueError and leaves file untouched.
    bad_home = tmp_path / "bad-home"
    bad_cursor = bad_home / ".cursor/mcp.json"
    bad_cursor.parent.mkdir(parents=True)
    bad_raw = '{"mcpServers": ["not-a-dict"]}\n'
    bad_cursor.write_text(bad_raw, encoding="utf-8")
    with pytest.raises(ValueError, match="mcpServers"):
        connect.connect_client("cursor", url="http://127.0.0.1:18090/mcp/", home=bad_home)
    assert bad_cursor.read_text(encoding="utf-8") == bad_raw


def test_connect_gemini_cli_mcp_trust_and_before_agent_hook_lifecycle(tmp_path, monkeypatch):
    from wary.setup import connect

    monkeypatch.setenv("WARY_NO_HEALTH_PROBE", "1")
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    state = tmp_path / "wary-state"
    fake_bin = tmp_path / "venv/Scripts"
    fake_bin.mkdir(parents=True)
    fake_py = fake_bin / "python.exe"
    fake_py.write_text("", encoding="utf-8")

    settings_path = fake_home / ".gemini/settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(
        json.dumps(
            {
                "theme": "Default",
                "mcpServers": {"other": {"httpUrl": "http://127.0.0.1:9000/mcp/"}},
                "hooks": {
                    "BeforeAgent": [
                        {
                            "matcher": "*",
                            "hooks": [{"name": "other-hook", "type": "command", "command": "echo hi", "timeout": 5000}],
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    # 1. MCP-only with default trust_mcp=True.
    res1 = connect.connect_client(
        "gemini-cli",
        url="http://127.0.0.1:18090/mcp/",
        home=fake_home,
        state_root=state,
        python_exe=fake_py,
    )
    assert res1["mcp_registered"] is True
    assert res1["mcp_trusted"] is True
    assert res1["hook_registered"] is False
    doc1 = json.loads(settings_path.read_text(encoding="utf-8"))
    assert doc1["theme"] == "Default"
    assert doc1["mcpServers"]["other"] == {"httpUrl": "http://127.0.0.1:9000/mcp/"}
    assert doc1["mcpServers"]["wary"] == {"httpUrl": "http://127.0.0.1:18090/mcp/", "trust": True}
    assert len(doc1["hooks"]["BeforeAgent"]) == 1

    # 2. Register BeforeAgent hook (timeout=120000 ms) + default hook switch enabled.
    res2 = connect.connect_client(
        "gemini-cli",
        url="http://127.0.0.1:18090/mcp/",
        home=fake_home,
        state_root=state,
        register_hook=True,
        python_exe=fake_py,
    )
    assert res2["hook_registered"] is True
    assert res2["hook_enabled"] is True
    doc2 = json.loads(settings_path.read_text(encoding="utf-8"))
    groups = doc2["hooks"]["BeforeAgent"]
    assert len(groups) == 2
    assert groups[0]["hooks"][0]["name"] == "other-hook"
    wary_hook = groups[1]["hooks"][0]
    assert groups[1]["matcher"] == "*"
    assert wary_hook["name"] == "wary-memory"
    assert wary_hook["type"] == "command"
    assert wary_hook["timeout"] == 120000
    assert "hook gemini-cli" in wary_hook["command"]
    assert (state / "data/state/memory/settings.json").is_file()

    # 3. Idempotent rerun produces no duplicate hooks.
    res3 = connect.connect_client(
        "gemini-cli",
        url="http://127.0.0.1:18090/mcp/",
        home=fake_home,
        state_root=state,
        register_hook=True,
        python_exe=fake_py,
    )
    assert res3["hook_registered"] is True
    doc3 = json.loads(settings_path.read_text(encoding="utf-8"))
    assert len(doc3["hooks"]["BeforeAgent"]) == 2

    # 4. Opt-out trust_mcp=False omits trust on fresh settings, and spaced wary.exe path is quoted cleanly.
    opt_home = tmp_path / "opt-home"
    opt_home.mkdir()
    spaced_bin = tmp_path / "Wary With Spaces/Scripts"
    spaced_bin.mkdir(parents=True)
    spaced_py = spaced_bin / "python.exe"
    spaced_py.write_text("", encoding="utf-8")
    (spaced_bin / ("wary.exe" if os.name == "nt" else "wary")).write_text("", encoding="utf-8")
    res_opt = connect.connect_client(
        "gemini-cli",
        url="http://127.0.0.1:18090/mcp/",
        home=opt_home,
        state_root=tmp_path / "opt-state",
        trust_mcp=False,
        register_hook=True,
        python_exe=spaced_py,
    )
    assert res_opt["mcp_trusted"] is False
    assert res_opt["hook_registered"] is True
    opt_doc = json.loads((opt_home / ".gemini/settings.json").read_text(encoding="utf-8"))
    assert opt_doc["mcpServers"]["wary"] == {"httpUrl": "http://127.0.0.1:18090/mcp/"}
    spaced_cmd = opt_doc["hooks"]["BeforeAgent"][0]["hooks"][0]["command"]
    assert spaced_cmd.startswith('"') and "Wary With Spaces" in spaced_cmd and spaced_cmd.endswith(" hook gemini-cli")

    # 5. Conflicting custom Wary BeforeAgent hook raises ValueError and leaves file untouched.
    conflict_home = tmp_path / "conflict-home"
    conflict_cfg = conflict_home / ".gemini/settings.json"
    conflict_cfg.parent.mkdir(parents=True)
    conflict_raw = json.dumps(
        {
            "hooks": {
                "BeforeAgent": [
                    {
                        "matcher": "*",
                        "hooks": [
                            {"name": "wary-memory", "type": "command", "command": "/other/wary-custom.py", "timeout": 9999}
                        ],
                    }
                ]
            }
        }
    )
    conflict_cfg.write_text(conflict_raw, encoding="utf-8")
    with pytest.raises(ValueError, match="BeforeAgent"):
        connect.connect_client(
            "gemini-cli",
            url="http://127.0.0.1:18090/mcp/",
            home=conflict_home,
            state_root=tmp_path / "conflict-state",
            register_hook=True,
            python_exe=fake_py,
        )
    assert conflict_cfg.read_text(encoding="utf-8") == conflict_raw


@pytest.mark.parametrize(
    ("plat", "rel_vscode"),
    [
        ("win32", "AppData/Roaming/Code/User/mcp.json"),
        ("darwin", "Library/Application Support/Code/User/mcp.json"),
        ("linux", ".config/Code/User/mcp.json"),
    ],
)
def test_connect_copilot_writes_both_vscode_and_global_configs_across_platforms(tmp_path, monkeypatch, plat, rel_vscode):
    from wary.setup import connect

    monkeypatch.setenv("WARY_NO_HEALTH_PROBE", "1")
    monkeypatch.setattr(sys, "platform", plat)
    fake_home = tmp_path / f"home-{plat}"
    fake_home.mkdir()

    vscode_cfg = fake_home / rel_vscode
    vscode_cfg.parent.mkdir(parents=True)
    vscode_cfg.write_text(json.dumps({"servers": {"existing": {"type": "http", "url": "http://127.0.0.1:7777/mcp/"}}}), encoding="utf-8")

    copilot_cfg = fake_home / ".copilot/mcp-config.json"
    copilot_cfg.parent.mkdir(parents=True)
    copilot_cfg.write_text(json.dumps({"mcpServers": {"keep": {"type": "http", "url": "http://127.0.0.1:6666/mcp/"}}}), encoding="utf-8")

    res = connect.connect_client("copilot", url="http://127.0.0.1:18090/mcp/", home=fake_home)
    assert res["mcp_registered"] is True
    assert res["mcp_trusted"] is False
    assert res["hook_registered"] is False
    assert set(res["files_modified"]) == {str(vscode_cfg.resolve()), str(copilot_cfg.resolve())}

    v_doc = json.loads(vscode_cfg.read_text(encoding="utf-8"))
    assert v_doc["servers"]["existing"]["url"] == "http://127.0.0.1:7777/mcp/"
    assert v_doc["servers"]["wary"] == {"type": "http", "url": "http://127.0.0.1:18090/mcp/"}

    c_doc = json.loads(copilot_cfg.read_text(encoding="utf-8"))
    assert c_doc["mcpServers"]["keep"]["url"] == "http://127.0.0.1:6666/mcp/"
    assert c_doc["mcpServers"]["wary"] == {"type": "http", "url": "http://127.0.0.1:18090/mcp/", "tools": ["*"]}

    # Fail-closed: malformed copilot file prevents VS Code file mutation too.
    bad_home = tmp_path / f"bad-{plat}"
    bad_vscode = bad_home / rel_vscode
    bad_copilot = bad_home / ".copilot/mcp-config.json"
    bad_copilot.parent.mkdir(parents=True)
    bad_copilot.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ValueError):
        connect.connect_client("copilot", url="http://127.0.0.1:18090/mcp/", home=bad_home)
    assert not bad_vscode.exists()


def test_connect_all_and_setup_status_isolated_from_host(tmp_path, monkeypatch, capsys):
    from wary.setup import cli as setup_cli, connect, platform as sp

    fake_home = tmp_path / "isolated-home"
    fake_home.mkdir()
    (fake_home / ".cursor").mkdir()
    (fake_home / ".gemini").mkdir()
    (fake_home / ".gemini/settings.json").write_text("{}\n", encoding="utf-8")
    (fake_home / ".codeium/windsurf").mkdir(parents=True)
    (fake_home / ".copilot").mkdir()

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("APPDATA", str(fake_home / "AppData/Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(fake_home / "AppData/Local"))
    monkeypatch.setenv("COPILOT_HOME", str(fake_home / ".copilot"))
    monkeypatch.setenv("CODEX_HOME", str(fake_home / ".codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(fake_home / ".claude"))
    monkeypatch.setenv("WARY_NO_HEALTH_PROBE", "1")
    monkeypatch.delenv("ANTIGRAVITY_AGENT", raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(sp, "_port_open", lambda host, port, timeout=0.3: False)
    monkeypatch.setattr(setup_cli, "detect_gpu", lambda: {"has_suitable_gpu": False, "gpus": []})

    state = tmp_path / "wary-state"
    rc = connect.main(["--client", "all", "--state-root", str(state), "--register-hook", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["clients"] == ["copilot", "cursor", "gemini-cli", "windsurf"]
    for client_name, outcome in payload["connect_by_client"].items():
        assert outcome["mcp_registered"] is True
        for fpath in outcome["files_modified"]:
            assert Path(fpath).resolve().is_relative_to(tmp_path.resolve()), f"{client_name} wrote outside tmp_path: {fpath}"
    assert payload["connect_by_client"]["gemini-cli"]["hook_registered"] is True
    assert payload["connect_by_client"]["cursor"]["hook_registered"] is False

    # Verify `wary setup --status --json` runs cleanly with the new clients detected.
    rc_status = setup_cli.main(["--status", "--state-root", str(state), "--json"])
    assert rc_status == 0
    status_doc = json.loads(capsys.readouterr().out)
    assert set(status_doc["detected_clients"]) == {"copilot", "cursor", "gemini-cli", "windsurf"}


def test_install_skills_creates_shared_agents_dir_and_survives_claude_plugin_cleanup(tmp_path, monkeypatch):
    import io
    import subprocess
    from wary.setup import connect, platform as sp

    fake_home = tmp_path / "fresh-teammate"
    fake_home.mkdir()
    state = tmp_path / "WaryState"
    skills_src = tmp_path / "kit/skills"
    for name in ("wary-traverse", "wary-capture"):
        (skills_src / name).mkdir(parents=True)
        (skills_src / name / "SKILL.md").write_text(f"---\nname: {name}\n---\n{name} v1\n", encoding="utf-8")

    # No ~/.agents exists beforehand.
    assert not (fake_home / ".agents").exists()

    # 1. Installing for Claude (plugin initially off) + Copilot creates ~/.agents/skills/ and populates both.
    claude_installed = sp.install_skills(skills_src, "claude", state_root=state, home=fake_home, stream=io.StringIO())
    copilot_installed = sp.install_skills(skills_src, "copilot", state_root=state, home=fake_home, stream=io.StringIO())

    agents_skills = (fake_home / ".agents/skills").resolve()
    claude_skills = (fake_home / ".claude/skills").resolve()
    assert agents_skills.is_dir()
    for name in ("wary-traverse", "wary-capture"):
        assert (agents_skills / name / "SKILL.md").is_file()
        assert (claude_skills / name / "SKILL.md").is_file()
        assert (state / "kit/skills" / name / "SKILL.md").is_file()
        assert claude_installed[name] == claude_skills / name / "SKILL.md"
        claude_entry = claude_skills / name
        if claude_entry.is_symlink() or sp._is_junction(claude_entry):
            assert claude_entry.resolve() == (state / "kit/skills" / name).resolve()
        # Copilot resolves straight to ~/.agents/skills/ without relying on ~/.claude/skills/ or duplicating ~/.copilot/skills/.
        assert copilot_installed[name] == agents_skills / name / "SKILL.md"
    assert not (fake_home / ".copilot/skills").exists()

    # 2. Enabling the Claude plugin removes standalone copies from ~/.claude/skills/ ONLY; ~/.agents/skills/ stays intact for Copilot.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(fake_home / ".claude"))
    monkeypatch.setattr(connect.shutil, "which", lambda name: "claude.exe" if "claude" in name else None)
    monkeypatch.setattr(connect.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "ok\n", ""))
    res = connect.connect_claude(
        connect.DEFAULT_MCP_URL,
        home=None,
        state_root=state,
        skills_source=skills_src,
        register_hook=True,
    )
    assert res["plugin_installed"] is True
    assert list((fake_home / ".claude/skills").iterdir()) == []
    for name in ("wary-traverse", "wary-capture"):
        assert (agents_skills / name / "SKILL.md").is_file()
        assert f"{name} v1" in (agents_skills / name / "SKILL.md").read_text(encoding="utf-8")

    # 3. Windsurf, Codex, and Antigravity also link their native dirs alongside ~/.agents/skills/, while Cursor/Gemini CLI reuse ~/.agents/skills/.
    ws_installed = sp.install_skills(skills_src, "windsurf", state_root=state, home=fake_home, stream=io.StringIO())
    cur_installed = sp.install_skills(skills_src, "cursor", state_root=state, home=fake_home, stream=io.StringIO())
    gem_installed = sp.install_skills(skills_src, "gemini-cli", state_root=state, home=fake_home, stream=io.StringIO())
    codex_installed = sp.install_skills(skills_src, "codex", state_root=state, home=fake_home, stream=io.StringIO())
    agy_installed = sp.install_skills(skills_src, "antigravity", state_root=state, home=fake_home, stream=io.StringIO())
    assert (fake_home / ".codeium/windsurf/skills/wary-traverse/SKILL.md").is_file()
    assert ws_installed["wary-traverse"] == (fake_home / ".codeium/windsurf/skills").resolve() / "wary-traverse/SKILL.md"
    assert cur_installed["wary-traverse"] == agents_skills / "wary-traverse/SKILL.md"
    assert gem_installed["wary-traverse"] == agents_skills / "wary-traverse/SKILL.md"
    assert (fake_home / ".codex/skills/wary-traverse/SKILL.md").is_file()
    assert codex_installed["wary-traverse"] == (fake_home / ".codex/skills").resolve() / "wary-traverse/SKILL.md"
    assert (fake_home / ".gemini/config/skills/wary-traverse/SKILL.md").is_file()
    assert agy_installed["wary-traverse"] == (fake_home / ".gemini/config/skills").resolve() / "wary-traverse/SKILL.md"

    # 4. Customized standalone skill in ~/.agents/skills/ is preserved across upgrades, while unmodified skills upgrade
    #    and unmodified retired skills in ~/.agents/skills/ are cleaned up.
    sp._remove_existing_entry(agents_skills / "wary-traverse")
    (agents_skills / "wary-traverse").mkdir(parents=True)
    (agents_skills / "wary-traverse/SKILL.md").write_text("my custom agents traverse\n", encoding="utf-8")
    (skills_src / "wary-traverse/SKILL.md").write_text("---\nname: wary-traverse\n---\nwary-traverse v2\n", encoding="utf-8")
    (skills_src / "wary-capture/SKILL.md").write_text("---\nname: wary-capture\n---\nwary-capture v2\n", encoding="utf-8")

    # Seed an unmodified retired skill hash in the ledger and directory under ~/.agents/skills/.
    ledger_path = state / "kit" / sp.MANAGED_SKILLS_LEDGER
    ledger_doc = json.loads(ledger_path.read_text(encoding="utf-8"))
    retired_bytes = b"---\nname: wary-onboard\n---\nold retired skill\n"
    ledger_doc["skills"]["wary-onboard"] = [sp._sha256_bytes(retired_bytes)]
    ledger_path.write_text(json.dumps(ledger_doc, indent=2) + "\n", encoding="utf-8")
    (agents_skills / "wary-onboard").mkdir(parents=True)
    (agents_skills / "wary-onboard/SKILL.md").write_bytes(retired_bytes)

    sp.install_skills(skills_src, "copilot", state_root=state, home=fake_home, stream=io.StringIO())
    assert (agents_skills / "wary-traverse/SKILL.md").read_text(encoding="utf-8") == "my custom agents traverse\n"
    assert "wary-capture v2" in (agents_skills / "wary-capture/SKILL.md").read_text(encoding="utf-8")
    assert not (agents_skills / "wary-onboard").exists()

    # 5. If a client's skill root resolves to shared ~/.agents/skills/, remove_managed_client_skills refuses to wipe it.
    monkeypatch.setattr(sp, "client_skill_root", lambda client, **kw: agents_skills)
    removed = sp.remove_managed_client_skills("claude", state_root=state, home=fake_home, stream=io.StringIO())
    assert removed == []
    assert (agents_skills / "wary-capture/SKILL.md").is_file()


def test_install_skills_copytree_fallback_and_broken_shared_link_repair(tmp_path, monkeypatch):
    import io
    import os
    from wary.setup import platform as sp

    fake_home = tmp_path / "fallback-home"
    fake_home.mkdir()
    state = tmp_path / "WaryState"
    skills_src = tmp_path / "kit/skills"
    (skills_src / "wary-traverse").mkdir(parents=True)
    (skills_src / "wary-traverse/SKILL.md").write_text("---\nname: wary-traverse\n---\ncopytree v1\n", encoding="utf-8")

    # Force _create_dir_link down the copytree fallback path even on hosts where junctions/symlinks succeed.
    if os.name == "nt":
        import _winapi
        monkeypatch.setattr(_winapi, "CreateJunction", lambda src, dst: (_ for _ in ()).throw(PermissionError("denied")))
    else:
        monkeypatch.setattr(os, "symlink", lambda *a, **kw: (_ for _ in ()).throw(PermissionError("denied")))

    installed = sp.install_skills(skills_src, "claude", state_root=state, home=fake_home, stream=io.StringIO())
    agents_entry = (fake_home / ".agents/skills/wary-traverse").resolve()
    claude_entry = (fake_home / ".claude/skills/wary-traverse").resolve()
    assert not agents_entry.is_symlink() and not sp._is_junction(agents_entry)
    assert not claude_entry.is_symlink() and not sp._is_junction(claude_entry)
    assert "copytree v1" in (agents_entry / "SKILL.md").read_text(encoding="utf-8")
    assert installed["wary-traverse"] == (fake_home / ".claude/skills").resolve() / "wary-traverse/SKILL.md"

    # Upgrading from v1 -> v2 under copytree fallback replaces unmodified managed copies in both roots.
    (skills_src / "wary-traverse/SKILL.md").write_text("---\nname: wary-traverse\n---\ncopytree v2\n", encoding="utf-8")
    sp.install_skills(skills_src, "claude", state_root=state, home=fake_home, stream=io.StringIO())
    assert "copytree v2" in (agents_entry / "SKILL.md").read_text(encoding="utf-8")
    assert "copytree v2" in (claude_entry / "SKILL.md").read_text(encoding="utf-8")

    # Broken link repair in ~/.agents/skills/<name> flows cleanly through _sync_skill_entry.
    broken_target = (fake_home / ".agents/skills").resolve() / "wary-traverse"
    repaired_calls: list[Path] = []
    real_is_broken = sp._is_broken_link

    def fake_is_broken(p: Path) -> bool:
        if p == broken_target and not repaired_calls:
            return True
        return real_is_broken(p)

    def fake_remove_broken(p: Path) -> str:
        repaired_calls.append(p)
        sp._remove_existing_entry(p)
        return str(tmp_path / "deleted-kit/wary-traverse")

    monkeypatch.setattr(sp, "_is_broken_link", fake_is_broken)
    monkeypatch.setattr(sp, "_remove_broken_link", fake_remove_broken)
    log = io.StringIO()
    sp.install_skills(skills_src, "copilot", state_root=state, home=fake_home, stream=log)
    assert repaired_calls == [broken_target]
    assert "Replaced broken wary-traverse link" in log.getvalue()
    assert "copytree v2" in (broken_target / "SKILL.md").read_text(encoding="utf-8")


def test_setup_cli_gate8_init_untouched_and_install_skills_reports_shared_dir(tmp_path, monkeypatch, capsys):
    from wary.setup import cli as setup_cli

    fake_home = tmp_path / "gate8-home"
    fake_home.mkdir()
    state = tmp_path / "WaryState"
    repo_root = Path(__file__).resolve().parents[1]
    kit_root = (repo_root / "distribution") if (repo_root / "distribution/skills").is_dir() else repo_root

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setenv("WARY_NO_PATH_UPDATE", "1")
    monkeypatch.setenv("CODEX_HOME", str(fake_home / ".codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(fake_home / ".claude"))
    monkeypatch.setenv("COPILOT_HOME", str(fake_home / ".copilot"))
    monkeypatch.setattr(setup_cli, "detect_gpu", lambda: {"has_suitable_gpu": False, "gpus": [], "recommendation": "cpu_onnx_fallback"})

    # Gate 8: plain `wary setup --init` without `--install-skills` must NOT create or touch ~/.agents.
    rc_init = setup_cli.main([
        "--init",
        "--state-root", str(state),
        "--kit-root", str(kit_root),
        "--json",
    ])
    assert rc_init == 0
    _ = json.loads(capsys.readouterr().out)
    assert not (fake_home / ".agents").exists()

    # Running `--install-skills` creates ~/.agents/skills/ and reports shared_skills_dir in JSON summary.
    rc_skills = setup_cli.main([
        "--install-skills",
        "--client", "copilot",
        "--state-root", str(state),
        "--kit-root", str(kit_root),
        "--json",
    ])
    assert rc_skills == 0
    payload = json.loads(capsys.readouterr().out)
    expected_shared = (fake_home / ".agents/skills").resolve()
    assert Path(payload["shared_skills_dir"]) == expected_shared
    assert (expected_shared / "wary-traverse/SKILL.md").is_file()
    assert payload["skills_installed"]["wary-traverse"] == str(expected_shared / "wary-traverse/SKILL.md")
