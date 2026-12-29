"""Regression tests for v1.0.0-alpha.54 onboarding UX fixes:
1. Antigravity MCP config path (~/.gemini/config/mcp_config.json) & client detection across Antigravity surfaces.
2. Credential Manager / OS Keychain popup window (`wary setup --secrets --window --key`), `.env` plaintext scrub,
   real `os.environ` shadowing resistance (`vault_secret`), POSIX `.venv` symlink preservation, and macOS/Linux launchers.
3. Zero-dependency macOS native `/usr/bin/security` Keychain backend (stderr/readback errors, UTF-8 hex decoding, token guards).
4. Step 3 agent-led screening guidance without forcing a terminal bounce.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]


def test_antigravity_connect_uses_gemini_config_path_and_detects_all_surfaces(tmp_path, monkeypatch):
    from wary.setup import connect, platform as sp

    monkeypatch.setenv("WARY_NO_HEALTH_PROBE", "1")
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    # Pre-seed existing server plus stale `url` and legacy `serverUrl` keys on `wary` inside ~/.gemini/config/mcp_config.json.
    cfg_path = fake_home / ".gemini/config/mcp_config.json"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "other": {"url": "http://127.0.0.1:9999/mcp"},
                    "wary": {
                        "url": "http://127.0.0.1:18090/old",
                        "serverUrl": "http://127.0.0.1:18090/legacy",
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    out = connect.connect_client("antigravity", url="http://127.0.0.1:18090/mcp/", home=fake_home, trust_mcp=True)
    assert out["mcp_registered"] is True
    assert Path(out["files_modified"][0]) == cfg_path.resolve()
    assert not (fake_home / ".gemini/antigravity/mcp_config.json").exists()

    doc = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert doc["mcpServers"]["other"] == {"url": "http://127.0.0.1:9999/mcp"}
    assert doc["mcpServers"]["wary"] == {"url": "http://127.0.0.1:18090/mcp/", "disabled": False}
    assert "serverUrl" not in doc["mcpServers"]["wary"]

    # Client detection: .gemini/config, .gemini/antigravity-cli, .gemini/antigravity-ide, and .gemini/antigravity
    # must each detect antigravity and NEVER falsely detect gemini-cli.
    for rel in (".gemini/config", ".gemini/antigravity-cli", ".gemini/antigravity-ide", ".gemini/antigravity"):
        h = tmp_path / f"surf-{rel.replace('/', '_')}"
        (h / rel).mkdir(parents=True)
        assert sp.detect_clients(home=h) == ["antigravity"]


def test_secrets_interactive_ignores_env_shadowing_scrubs_dotenv_and_isolates_scrub_errors(tmp_path, monkeypatch, capsys):
    from wary.intake import owner
    from wary.setup import cli as setup_cli

    state = tmp_path / "state"
    state.mkdir()
    env_file = state / ".env"
    env_file.write_text(
        "# Non-secret settings\n"
        "NEO4J_URI=bolt://127.0.0.1:19187\n"
        "NEO4J_PASSWORD=old-plaintext-pw\n"
        "XAI_API_KEY=old-plaintext-xai\n"
        "NEO4J_USER=neo4j\n",
        encoding="utf-8",
    )

    vault: dict[str, str] = {}
    monkeypatch.delenv("WARY_ENV_FILE", raising=False)
    monkeypatch.delenv("WARY_NO_KEYCHAIN", raising=False)
    # Seed os.environ with plaintext `.env` values while the real OS vault is empty!
    monkeypatch.setenv("NEO4J_PASSWORD", "old-plaintext-pw")
    monkeypatch.setenv("XAI_API_KEY", "old-plaintext-xai")
    monkeypatch.setattr(setup_cli, "is_real_console_stdin", lambda: True)
    monkeypatch.setattr(owner.sys, "platform", "win32")
    monkeypatch.setattr(owner, "_read_windows_credential", lambda target: vault.get(target))
    monkeypatch.setattr(owner, "_write_windows_credential", lambda target, val, **kw: vault.__setitem__(target, val))

    # 1. Real os.environ shadowing check: pressing Enter when key is ONLY in os.environ/.env
    #    must NOT print `[already set]` and must report configured_keys[k] = False (not in vault).
    seen_prompts: list[str] = []

    def fake_blank_prompt(prompt=""):
        seen_prompts.append(prompt)
        return ""

    monkeypatch.setattr(setup_cli.getpass, "getpass", fake_blank_prompt)
    blank_res = setup_cli.configure_secrets_interactive(keys=["NEO4J_PASSWORD"], state_root=state)
    capsys.readouterr()
    assert "[already set]" not in seen_prompts[0]
    assert blank_res["saved_keys"] == []
    assert blank_res["configured_keys"] == {"NEO4J_PASSWORD": False}
    assert blank_res["neo4j_password_configured"] is False

    # 2. Entering real secrets stores in vault, pops os.environ, scrubs `.env`, and never leaks values.
    entered = iter(["fresh-super-secret-pw", "xai-live-secret-999"])
    monkeypatch.setattr(setup_cli.getpass, "getpass", lambda prompt="": next(entered))

    res = setup_cli.configure_secrets_interactive(
        keys=["NEO4J_PASSWORD,XAI_API_KEY"],
        state_root=state,
        auto_close=False,
    )
    out = capsys.readouterr().out

    assert vault == {"wary:NEO4J_PASSWORD": "fresh-super-secret-pw", "wary:XAI_API_KEY": "xai-live-secret-999"}
    assert res["saved_keys"] == ["NEO4J_PASSWORD", "XAI_API_KEY"]
    assert res["configured_keys"] == {"NEO4J_PASSWORD": True, "XAI_API_KEY": True}
    assert res["scrubbed_dotenv_keys"] == ["NEO4J_PASSWORD", "XAI_API_KEY"]
    assert res["storage"] == "os_credential_vault"
    assert "NEO4J_PASSWORD" not in os.environ and "XAI_API_KEY" not in os.environ
    assert "fresh-super-secret-pw" not in out and "xai-live-secret-999" not in out
    assert "fresh-super-secret-pw" not in json.dumps(res) and "xai-live-secret-999" not in json.dumps(res)

    env_after = env_file.read_text(encoding="utf-8")
    assert "NEO4J_URI=bolt://127.0.0.1:19187" in env_after
    assert "NEO4J_USER=neo4j" in env_after
    assert "NEO4J_PASSWORD" not in env_after
    assert "XAI_API_KEY" not in env_after

    # 3. A locked/unwritable `.env` during scrub must warn without failing vault save or aborting remaining keys.
    monkeypatch.setattr(setup_cli, "_remove_env_keys", lambda *a, **kw: (_ for _ in ()).throw(PermissionError("locked")))
    entered_two = iter(["pw-two", "openai-key-two"])
    monkeypatch.setattr(setup_cli.getpass, "getpass", lambda prompt="": next(entered_two))
    warn_res = setup_cli.configure_secrets_interactive(keys=["NEO4J_PASSWORD", "OPENAI_API_KEY"], state_root=state)
    warn_out = capsys.readouterr().out
    assert warn_res["saved_keys"] == ["NEO4J_PASSWORD", "OPENAI_API_KEY"]
    assert len(warn_res.get("warnings") or []) == 2
    assert "Warning: saved NEO4J_PASSWORD" in warn_out
    assert "pw-two" not in warn_out and "openai-key-two" not in warn_out

    # Invalid secret key names fail closed before prompting.
    with pytest.raises(ValueError, match="Invalid secret key name"):
        setup_cli.configure_secrets_interactive(keys=["bad-key;rm"], state_root=state)

    # Non-TTY invocation guides caller to --window while keeping 'local terminal' contract.
    monkeypatch.setattr(setup_cli, "is_real_console_stdin", lambda: False)
    with pytest.raises(SystemExit) as exc_info:
        setup_cli.configure_secrets_interactive(keys=["NEO4J_PASSWORD"], state_root=state)
    msg = str(exc_info.value)
    assert "local terminal" in msg and "--window" in msg


def test_launch_secrets_window_win32_darwin_linux_and_venv_symlink(tmp_path, monkeypatch):
    from wary.intake import owner
    from wary.setup import cli as setup_cli

    state = tmp_path / "state"
    state.mkdir()

    # --- Windows: CREATE_NEW_CONSOLE, detached pipes, clears stale parent env when vaulted ---
    captured: dict[str, object] = {}

    class FakeProc:
        def wait(self) -> int:
            return 0

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return FakeProc()

    monkeypatch.setattr(setup_cli.sys, "platform", "win32")
    monkeypatch.setattr(owner.sys, "platform", "win32")
    monkeypatch.delenv("WARY_NO_KEYCHAIN", raising=False)
    monkeypatch.setenv("NEO4J_PASSWORD", "stale-env-pw")
    monkeypatch.setenv("OPENAI_API_KEY", "stale-env-only-not-in-vault")
    monkeypatch.setattr(owner, "_read_windows_credential", lambda target: "vaulted" if target == "wary:NEO4J_PASSWORD" else None)
    monkeypatch.setattr(setup_cli.subprocess, "Popen", fake_popen)

    res = setup_cli.launch_secrets_window(state, keys=["NEO4J_PASSWORD", "OPENAI_API_KEY"])
    assert res["launched_window"] is True
    assert res["configured_keys"] == {"NEO4J_PASSWORD": True, "OPENAI_API_KEY": False}
    assert "NEO4J_PASSWORD" not in os.environ  # popped once confirmed in vault
    assert os.environ.get("OPENAI_API_KEY") == "stale-env-only-not-in-vault"
    cmd = captured["cmd"]
    assert isinstance(cmd, list) and "--secrets" in cmd and "--auto-close" in cmd
    kwargs = captured["kwargs"]
    assert isinstance(kwargs, dict)
    assert kwargs["stdin"] is None and kwargs["stdout"] is None and kwargs["stderr"] is None
    assert kwargs["creationflags"] == getattr(setup_cli.subprocess, "CREATE_NEW_CONSOLE", 0x00000010)

    # --- macOS: preserves POSIX venv symlink, passes argv cleanly to osascript (space-safe TMPDIR), forwards cwd/env ---
    spaced_tmp = tmp_path / "Jane Doe tmp"
    spaced_tmp.mkdir()
    monkeypatch.setattr(setup_cli.sys, "platform", "darwin")
    monkeypatch.setattr(owner.sys, "platform", "darwin")
    normalized_calls: list[Path] = []
    monkeypatch.setattr(setup_cli.sys, "executable", "/opt/wary/.venv/bin/python")
    monkeypatch.setattr(setup_cli, "normalize_executable_path", lambda p: normalized_calls.append(p) or p)
    monkeypatch.setenv("WARY_KEYCHAIN_SERVICE", "wary-custom")
    monkeypatch.setattr(setup_cli.tempfile, "mkdtemp", lambda prefix="": str(spaced_tmp / "run-1"))
    (spaced_tmp / "run-1").mkdir()

    orig_is_file = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda self: True if self.as_posix() == "/usr/bin/osascript" else orig_is_file(self))
    monkeypatch.setattr(owner, "vault_secret", lambda name, **kw: "ok" if name == "NEO4J_PASSWORD" else None)

    osa_captured: dict[str, object] = {}

    def fake_osa_run(argv, **kw):
        osa_captured["argv"] = list(argv)
        script_file = spaced_tmp / "run-1/prompt.sh"
        osa_captured["script"] = script_file.read_text(encoding="utf-8")
        (spaced_tmp / "run-1/exit.code").write_text("0\n", encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(setup_cli.subprocess, "run", fake_osa_run)
    mac_res = setup_cli.launch_secrets_window(state, keys=["NEO4J_PASSWORD"])
    assert mac_res["launched_window"] is True and mac_res["configured_keys"] == {"NEO4J_PASSWORD": True}
    osa_argv = osa_captured["argv"]
    assert isinstance(osa_argv, list) and "on run argv" in osa_argv and "--" in osa_argv
    assert "Jane Doe tmp" in osa_argv[-1] and osa_argv[-1].endswith("; exit")
    # Shell-quoted path preserves spaces without AppleScript string interpolation.
    assert "'" in osa_argv[-1]
    script_body = str(osa_captured["script"])
    assert normalized_calls == [Path("/opt/wary/.venv/bin/python")]
    assert str(Path("/opt/wary/.venv/bin/python")) in script_body
    assert "export WARY_KEYCHAIN_SERVICE=wary-custom" in script_body
    assert 'mv -f "$DONE.tmp" "$DONE"' in script_body

    # --- Linux: propagates real child exit status via sentinel even when terminal emulator exits 0 ---
    linux_tmp = tmp_path / "linux-run"
    linux_tmp.mkdir()
    monkeypatch.setattr(setup_cli.sys, "platform", "linux")
    monkeypatch.setattr(setup_cli.tempfile, "mkdtemp", lambda prefix="": str(linux_tmp))
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(setup_cli.shutil, "which", lambda name: "/usr/bin/xterm" if name == "xterm" else None)

    class DaemonTermProc:
        returncode = 0

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    def fake_linux_popen(cmd, **kw):
        # Simulate daemonizing terminal returning 0 while child script exited with status 1!
        (linux_tmp / "exit.code").write_text("1\n", encoding="utf-8")
        return DaemonTermProc()

    monkeypatch.setattr(setup_cli.subprocess, "Popen", fake_linux_popen)
    with pytest.raises(SystemExit, match="exited with status 1"):
        setup_cli.launch_secrets_window(state, keys=["NEO4J_PASSWORD"])

    # Parser rejects --window or --key without --secrets.
    with pytest.raises(SystemExit):
        setup_cli.main(["--window"])
    with pytest.raises(SystemExit):
        setup_cli.main(["--key", "NEO4J_PASSWORD"])


def test_database_store_password_scrubs_dotenv_isolates_scrub_errors_and_guards_foreign_env(tmp_path, monkeypatch):
    from wary.setup import database

    state = tmp_path / "db-state"
    state.mkdir()
    env_file = state / ".env"
    env_file.write_text("NEO4J_URI=bolt://127.0.0.1:19187\nNEO4J_PASSWORD=stale-pw\n", encoding="utf-8")

    stored: dict[str, str] = {}
    monkeypatch.delenv("WARY_ENV_FILE", raising=False)
    monkeypatch.setenv("NEO4J_PASSWORD", "stale-pw")
    monkeypatch.setattr(database.owner, "store_secret", lambda name, val, **kw: stored.__setitem__(name, val) or f"wary:{name}")

    storage = database._store_or_fallback_password(state, "brand-new-vault-pw")
    assert storage == "os_credential_vault"
    assert stored["NEO4J_PASSWORD"] == "brand-new-vault-pw"
    assert "NEO4J_PASSWORD" not in os.environ
    env_text = env_file.read_text(encoding="utf-8")
    assert "NEO4J_URI=bolt://127.0.0.1:19187" in env_text
    assert "NEO4J_PASSWORD" not in env_text

    # If `.env` scrub fails after vault write succeeds, must STILL return os_credential_vault and never write plaintext!
    monkeypatch.setattr(database, "_remove_env_keys", lambda *a, **kw: (_ for _ in ()).throw(PermissionError("locked")))
    upsert_called: list[bool] = []
    monkeypatch.setattr(database, "_upsert_env_values", lambda *a, **kw: upsert_called.append(True))
    assert database._store_or_fallback_password(state, "vault-pw-2") == "os_credential_vault"
    assert upsert_called == []

    # Foreign `.env` outside state_root must be refused by `_remove_env_keys`.
    monkeypatch.undo()
    other_env = tmp_path / "other/.env"
    other_env.parent.mkdir()
    other_env.write_text("NEO4J_PASSWORD=foreign-secret\n", encoding="utf-8")
    with pytest.raises(ValueError, match="another Wary installation"):
        database._remove_env_keys(other_env, ("NEO4J_PASSWORD",), state_root=state)
    assert "foreign-secret" in other_env.read_text(encoding="utf-8")


def test_macos_native_keychain_handles_utf8_hex_silent_stderr_failure_and_token_guards(monkeypatch):
    from wary.intake import owner
    import importlib.util
    import subprocess as _sp

    monkeypatch.setattr(owner.sys, "platform", "darwin")
    monkeypatch.delenv("NEO4J_PASSWORD", raising=False)
    monkeypatch.delenv("WARY_NO_DOTENV", raising=False)
    monkeypatch.delenv("WARY_NO_KEYCHAIN", raising=False)
    monkeypatch.setattr(owner.Path, "is_file", lambda self: self.as_posix() == "/usr/bin/security")
    orig_find_spec = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a, **kw: None if name == "keyring" else orig_find_spec(name, *a, **kw))

    # 1. Non-ASCII UTF-8 roundtrip via `-X <hex>` write and `find-generic-password -g` `0x<HEX>` readback.
    calls: list[tuple[list[str], str | None]] = []
    utf8_pw = "café-päss-42"
    utf8_hex = utf8_pw.encode("utf-8").hex()

    def fake_run_ok(cmd, **kwargs):
        calls.append((list(cmd), kwargs.get("input")))
        if "-i" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "find-generic-password" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr=f'password: 0x{utf8_hex}  "caf..."\n')
        if "delete-generic-password" in cmd:
            return SimpleNamespace(returncode=44, stdout="", stderr="not found")
        raise AssertionError(f"Unexpected security invocation: {cmd}")

    monkeypatch.setattr(_sp, "run", fake_run_ok)
    target = owner.store_secret("NEO4J_PASSWORD", utf8_pw)
    assert target == "wary:NEO4J_PASSWORD"
    write_argv, write_stdin = calls[0]
    assert write_argv == ["/usr/bin/security", "-i"]
    assert utf8_pw not in " ".join(write_argv)
    assert write_stdin is not None and f"-X {utf8_hex}" in write_stdin
    assert owner.secret("NEO4J_PASSWORD") == utf8_pw
    assert owner.delete_secret("NEO4J_PASSWORD") is False

    # 2. `security -i` exiting 0 with non-empty stderr (e.g. errSecInteractionNotAllowed) MUST raise OSError!
    def fake_run_stderr_fail(cmd, **kwargs):
        return SimpleNamespace(returncode=0, stdout="", stderr="security: SecKeychainAddGenericPassword: User interaction is not allowed.\n")

    monkeypatch.setattr(_sp, "run", fake_run_stderr_fail)
    with pytest.raises(OSError, match="macOS Keychain write failed"):
        owner.store_secret("NEO4J_PASSWORD", "some-secret")

    # 3. Token validation rejects leading `-` (flag injection) and `#` (comment delimiter).
    with pytest.raises(ValueError, match="Unsupported macOS Keychain identifier"):
        owner.store_secret("-evil", "some-secret")
    with pytest.raises(ValueError, match="Unsupported macOS Keychain identifier"):
        owner.store_secret("bad#comment", "some-secret")


def _kit_source_root() -> Path:
    dev_dist = ROOT / "distribution"
    return dev_dist if (dev_dist / "skills").is_dir() else ROOT


def _doc_file(public_rel: str, *dev_parts: str) -> Path | None:
    dev_path = ROOT.joinpath(*dev_parts)
    if dev_path.is_file():
        return dev_path
    pub_path = ROOT / public_rel
    if pub_path.is_file():
        return pub_path
    return None


def test_step3_unconfigured_screen_guides_in_chat_and_docs_stay_aligned(tmp_path):
    from wary.setup import cli as setup_cli

    state = tmp_path / "fresh"
    setup_cli._init_state_root(state, _kit_source_root())
    env_text = (state / ".env").read_text(encoding="utf-8")
    assert "Credential Manager" in env_text
    assert "--secrets --window" in env_text

    screen_state = setup_cli._inspect_screen_state(state)
    assert screen_state["screen_configured"] is False
    action = screen_state["screen_action_required"]
    assert "in chat" in action
    assert "plain-English explainer" in action

    onboard_path = _doc_file("skills/wary-util-onboard/SKILL.md", "distribution", "skills", "wary-util-onboard", "SKILL.md")
    if onboard_path is not None:
        onboard_skill = onboard_path.read_text(encoding="utf-8")
        assert "wary setup --secrets --window" in onboard_skill
        assert "plain-English explainer" in onboard_skill

    assert not ROOT.joinpath("distribution", "v1_docs", "INSTALL-HUMAN.md").exists()
    assert not (ROOT / "docs/INSTALL-HUMAN.md").exists()

    install_overview_path = _doc_file("docs/INSTALL.md", "distribution", "v1_docs", "INSTALL.md")
    if install_overview_path is not None:
        install_overview = install_overview_path.read_text(encoding="utf-8")
        assert "https://waryengine.com/install.md" in install_overview
        assert "https://waryengine.com/install/" in install_overview
        assert "https://antigravity.google/download" in install_overview
        assert "https://claude.ai/download" in install_overview
        assert "https://chatgpt.com/download" in install_overview
        assert "INSTALL-HUMAN.md" not in install_overview

    install_agent_path = _doc_file("docs/INSTALL-AGENT.md", "distribution", "v1_docs", "INSTALL-AGENT.md")
    if install_agent_path is not None:
        install_agent = install_agent_path.read_text(encoding="utf-8")
        assert "~/.gemini/config/mcp_config.json" in install_agent
        assert "NEO4J_PASSWORD=YOUR_DISPOSABLE_DATABASE_PASSWORD" not in install_agent
        assert "https://antigravity.google/download" in install_agent
        assert "https://claude.ai/download" in install_agent
        assert "https://chatgpt.com/download" in install_agent
        assert "INSTALL-HUMAN.md" not in install_agent

    add_ide_skill = _doc_file(".agents/skills/wary-util-add-ide/SKILL.md", ".agents", "skills", "wary-util-add-ide", "SKILL.md")
    if add_ide_skill is not None:
        assert "INSTALL-HUMAN.md" not in add_ide_skill.read_text(encoding="utf-8")

    release_builder_path = ROOT.joinpath("distribution", "build_v1_release.py")
    if release_builder_path.is_file():
        assert "NEO4J_PASSWORD=change-me" not in release_builder_path.read_text(encoding="utf-8")


def test_codex_seat_defaults_to_codex_default_without_obsolete_model_id(monkeypatch):
    import subprocess
    from wary.extract import codex_seat
    from wary.intake import owner
    from wary.setup import platform as sp

    # No hardcoded obsolete `gpt-5.4-mini` remains in V1 platform defaults, YAML template, or AGENTS guide.
    for path in (
        _doc_file("wary/setup/platform.py", "wary", "setup", "platform.py"),
        _doc_file("config/wary.yaml.example", "distribution", "wary.yaml.example"),
        _doc_file("AGENTS.md", "distribution", "v1_docs", "AGENTS.md"),
    ):
        if path is not None:
            assert "gpt-5.4-mini" not in path.read_text(encoding="utf-8")

    no_gpu = {"has_suitable_gpu": False, "gpus": []}
    for clients, auth in (
        (["codex"], {"codex-seat": {"signed_in": True}}),
        (["codex", "claude"], {"codex-seat": {"signed_in": True}, "claude-seat": {"signed_in": True}}),
        (["codex", "claude"], {"codex-seat": {"signed_in": True}, "claude-seat": {"signed_in": False}}),
        (["codex", "claude"], {"codex-seat": {"signed_in": False}, "claude-seat": {"signed_in": True}}),
    ):
        rec = sp.recommend_routes(no_gpu, clients, seat_auth=auth)
        codex_entries = [
            row
            for rows in rec["role_routes"].values()
            for row in rows
            if row["provider"] == "codex-seat"
        ]
        assert codex_entries and all(row["model"] == "codex-default" for row in codex_entries)

    # owner.role_routes accepts codex-default on codex-seat and claude-default on claude-seat,
    # while rejecting mismatched sentinels and antigravity.
    cfg = {
        "llm": {
            "provider": "codex-seat",
            "role_routes": {
                "extraction": [
                    {"provider": "codex-seat", "model": "codex-default", "qualified": True, "authorized": True},
                    {"provider": "claude-seat", "model": "claude-default", "qualified": True, "authorized": True},
                ]
            },
        }
    }
    monkeypatch.setattr(owner, "load_config", lambda **_: cfg)
    routes = owner.role_routes("extraction")
    assert [(r["provider"], r["model"]) for r in routes] == [
        ("codex-seat", "codex-default"),
        ("claude-seat", "claude-default"),
    ]

    for bad_provider, bad_model in (
        ("openai", "codex-default"),
        ("claude-seat", "codex-default"),
        ("codex-seat", "claude-default"),
        ("antigravity", "any-model"),
    ):
        bad_cfg = {
            "llm": {
                "provider": "local",
                "providers": {"antigravity": {}},
                "role_routes": {
                    "extraction": [
                        {"provider": bad_provider, "model": bad_model, "qualified": True, "authorized": True},
                    ]
                },
            }
        }
        monkeypatch.setattr(owner, "load_config", lambda _c=bad_cfg, **_: _c)
        with pytest.raises(ValueError, match="explicitly supported"):
            owner.role_routes("extraction")

    # codex_seat.extract omits `--model` when model == 'codex-default' so Codex CLI uses its active default.
    seen_cmd: list[str] = []
    monkeypatch.setattr(codex_seat, "_resolve_executable", lambda **kw: "codex")

    def fake_run(cmd, **kw):
        if "login" in cmd:
            return subprocess.CompletedProcess(cmd, 0, b"Logged in using ChatGPT", b"")
        seen_cmd.extend(cmd)
        events = [
            {"type": "item.completed", "item": {"type": "agent_message", "text": '{"direct":[],"similar":[]}'}},
            {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}},
        ]
        return subprocess.CompletedProcess(cmd, 0, "\n".join(json.dumps(e) for e in events).encode(), b"")

    monkeypatch.setattr(codex_seat, "_run", fake_run)
    body = codex_seat.judge_body("codex-default", None, "Decide.", "Input.", ["R1"])
    assert codex_seat.selection(codex_seat.extract(body, timeout=10)) == {"direct": [], "similar": []}
    assert "--model" not in seen_cmd


def test_portable_jdk_zip_discovery_java_home_injection_and_mcp_trust_warning(tmp_path, monkeypatch):
    from wary.setup import connect, database, platform as sp

    # Simulate corporate machine with legacy ambient JAVA_HOME=jdk-8 and multiple extracted ZIPs
    # under <state_root>/vendor/jdk/ (jdk-8u412, jdk-21.0.9+1, jdk-21.0.10+7):
    # natural numeric sort must select jdk-21.0.10+7 and beat corporate ambient JAVA_HOME!
    state = tmp_path / "WaryState"
    java_name = "java.exe" if os.name == "nt" else "java"
    corp_jdk8 = tmp_path / "CorporateJava/jdk-8u401"
    (corp_jdk8 / "bin").mkdir(parents=True)
    (corp_jdk8 / "bin" / java_name).write_bytes(b"")

    for name in ("jdk-8u412", "jdk-21.0.9+1", "jdk-21.0.10+7"):
        d = state / "vendor/jdk" / name
        (d / "bin").mkdir(parents=True)
        (d / "bin" / java_name).write_bytes(b"")
    jdk_inner = state / "vendor/jdk/jdk-21.0.10+7"

    monkeypatch.setenv("JAVA_HOME", str(corp_jdk8))
    # Put corporate jdk8 AHEAD of jdk_inner on PATH to verify _clean_neo4j_env promotes jdk_inner to index 0!
    monkeypatch.setenv("PATH", os.pathsep.join([str(corp_jdk8 / "bin"), str(jdk_inner / "bin")]))
    monkeypatch.setattr(sp.shutil, "which", lambda name: None)
    monkeypatch.setattr(sp, "_port_open", lambda host, port, timeout=0.3: False)

    found = sp.discover_java_home(state_root=state)
    assert found == jdk_inner.resolve()

    disc = sp.discover_neo4j(state_root=state)
    assert disc["java_found"] is True
    assert disc["java_home"] == str(jdk_inner.resolve())

    # _clean_neo4j_env injects JAVA_HOME and forces <jdk>/bin to index 0 ahead of corporate jdk8.
    neo = tmp_path / "neo4j-community-5.26.2"
    (neo / "bin").mkdir(parents=True)
    (neo / "lib").mkdir(parents=True)
    (neo / "bin" / ("neo4j.bat" if os.name == "nt" else "neo4j")).write_text("#!/bin/sh\n", encoding="utf-8")
    (neo / "lib/neo4j-5.26.2.jar").write_bytes(b"")
    env = database._clean_neo4j_env(neo, state / "database", state_root=state)
    assert env["JAVA_HOME"] == str(jdk_inner.resolve())
    path_parts = env["PATH"].split(os.pathsep)
    assert path_parts[0] == str((jdk_inner / "bin").resolve())
    assert sum(1 for p in path_parts if os.path.normcase(p) == os.path.normcase(str((jdk_inner / "bin").resolve()))) == 1
    if os.name == "nt":
        assert [k for k in env if k.upper() == "JAVA_HOME"] == ["JAVA_HOME"]
        assert [k for k in env if k.upper() == "PATH"] == ["PATH"]

    # Explicit init_database(..., java_home=alt_jdk) persists java-home.txt and becomes top priority.
    alt_jdk = tmp_path / "Downloads/temurin-21"
    (alt_jdk / "bin").mkdir(parents=True)
    (alt_jdk / "bin" / java_name).write_bytes(b"")
    monkeypatch.setattr(database.owner, "store_secret", lambda name, val, **kw: f"wary:{name}")
    monkeypatch.setattr(database.owner, "secret", lambda name, **kw: "pw")
    monkeypatch.setattr(database, "_set_initial_password", lambda *a, **kw: True)
    database.init_database(state, neo4j_home=neo, java_home=alt_jdk)
    assert (state / "java-home.txt").read_text(encoding="utf-8").strip() == str(alt_jdk.resolve())
    assert sp.discover_java_home(state_root=state) == alt_jdk.resolve()

    # macOS `/usr/bin/java` Apple stub must NEVER return JAVA_HOME=/usr or java_found=True.
    empty_state = tmp_path / "EmptyMacState"
    empty_state.mkdir()
    monkeypatch.setattr(sp.sys, "platform", "darwin")
    monkeypatch.delenv("JAVA_HOME", raising=False)
    monkeypatch.setattr(sp.shutil, "which", lambda name: "/usr/bin/java" if name == "java" else None)
    monkeypatch.setattr(sp, "_run_probe", lambda cmd, **kw: None)
    orig_is_dir = Path.is_dir
    monkeypatch.setattr(
        Path,
        "is_dir",
        lambda self: False if self.as_posix() in ("/Library/Java/JavaVirtualMachines", "/opt/homebrew/opt/openjdk@21/libexec/openjdk.jdk/Contents/Home", "/usr/local/opt/openjdk@21/libexec/openjdk.jdk/Contents/Home") else orig_is_dir(self),
    )
    assert sp.discover_java_home(state_root=empty_state) is None
    mac_disc = sp.discover_neo4j(state_root=empty_state)
    assert mac_disc["java_found"] is False and mac_disc["java_home"] is None

    # Connect output warns visibly when read-only MCP auto-trust is disabled on claude/codex/gemini-cli.
    lines = connect._format_connect_line({
        "client": "claude",
        "url": "http://127.0.0.1:18090/mcp/",
        "mcp_trusted": False,
        "hook_registered": True,
        "hook_enabled": True,
        "reader_reachable": True,
        "reader_health": {"checked": True, "reachable": True},
    })
    assert any("read-only MCP auto-approval is OFF" in line for line in lines)

    onboard_path = _doc_file("skills/wary-util-onboard/SKILL.md", "distribution", "skills", "wary-util-onboard", "SKILL.md")
    if onboard_path is not None:
        onboard_skill = onboard_path.read_text(encoding="utf-8")
        assert "--no-trust-mcp" in onboard_skill
        assert "Adoptium Temurin 21 portable ZIP" in onboard_skill

    for doc_path in (
        ROOT / "site/setup.md",
        _doc_file("AGENTS.md", "distribution", "v1_docs", "AGENTS.md"),
        _doc_file("docs/INSTALL.md", "distribution", "v1_docs", "INSTALL.md"),
        _doc_file("docs/INSTALL-AGENT.md", "distribution", "v1_docs", "INSTALL-AGENT.md"),
        onboard_path,
    ):
        if doc_path is not None and doc_path.is_file():
            doc_text = doc_path.read_text(encoding="utf-8")
            for banned in (
                "Do not double-confirm",
                "auto-mode classifier",
                "route around the permission classifier",
                "never pass `--no-trust-mcp` unilaterally",
            ):
                assert banned not in doc_text, f"{doc_path} still contains {banned!r}"

