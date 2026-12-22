"""V1 regression tests for upgrade ergonomics: Antigravity unmigrated fallback, stale-model warnings, and Windows task-host shutdown."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _doc_file(public_rel: str, *dev_parts: str) -> Path | None:
    dev_path = ROOT.joinpath(*dev_parts)
    if dev_path.is_file():
        return dev_path
    pub_path = ROOT / public_rel
    if pub_path.is_file():
        return pub_path
    return None


def test_antigravity_unmigrated_fallback_for_mcp_connect_and_skills(tmp_path, monkeypatch):
    from wary.setup import connect, platform as sp

    monkeypatch.setenv("WARY_NO_HEALTH_PROBE", "1")
    skills_src = tmp_path / "kit/skills"
    (skills_src / "wary-traverse").mkdir(parents=True)
    (skills_src / "wary-traverse/SKILL.md").write_text("---\nname: wary-traverse\n---\nbody\n", encoding="utf-8")

    # 1. Unmigrated Antigravity install (`~/.gemini/antigravity` exists, no `~/.gemini/config/.migrated` or modern config):
    #    both MCP connect and skill root fall back to `~/.gemini/antigravity`.
    legacy_home = tmp_path / "legacy-home"
    (legacy_home / ".gemini/antigravity").mkdir(parents=True)
    legacy_state = tmp_path / "legacy-state"
    assert sp.antigravity_config_dir(home=legacy_home) == (legacy_home / ".gemini/antigravity").resolve()
    assert sp.client_skill_root("antigravity", home=legacy_home) == (legacy_home / ".gemini/antigravity/skills").resolve()

    out_legacy = connect.connect_client("antigravity", url="http://127.0.0.1:18090/mcp/", home=legacy_home, state_root=legacy_state)
    legacy_cfg = (legacy_home / ".gemini/antigravity/mcp_config.json").resolve()
    assert Path(out_legacy["files_modified"][0]) == legacy_cfg
    assert not (legacy_home / ".gemini/config/mcp_config.json").exists()
    legacy_wary = json.loads(legacy_cfg.read_text(encoding="utf-8"))["mcpServers"]["wary"]
    assert legacy_wary["url"] == "http://127.0.0.1:18090/mcp/"
    assert legacy_wary["serverUrl"] == "http://127.0.0.1:18090/mcp/"

    installed_legacy = sp.install_skills(skills_src, "antigravity", state_root=legacy_state, home=legacy_home, stream=io.StringIO())
    assert installed_legacy["wary-traverse"] == (legacy_home / ".gemini/antigravity/skills").resolve() / "wary-traverse/SKILL.md"
    assert (legacy_home / ".gemini/antigravity/skills/wary-traverse/SKILL.md").is_file()

    # 2. Migrated install (`~/.gemini/antigravity` AND `~/.gemini/config/.migrated`): uses `~/.gemini/config`, writes canonical `url`, and clears legacy `serverUrl`.
    migrated_home = tmp_path / "migrated-home"
    (migrated_home / ".gemini/antigravity").mkdir(parents=True)
    (migrated_home / ".gemini/config").mkdir(parents=True)
    (migrated_home / ".gemini/config/.migrated").write_text("", encoding="utf-8")
    (migrated_home / ".gemini/config/mcp_config.json").write_text(
        json.dumps({"mcpServers": {"wary": {"serverUrl": "http://127.0.0.1:18090/mcp/", "disabled": False}}}),
        encoding="utf-8",
    )
    migrated_state = tmp_path / "migrated-state"
    assert sp.antigravity_config_dir(home=migrated_home) == (migrated_home / ".gemini/config").resolve()

    out_migrated = connect.connect_client("antigravity", url="http://127.0.0.1:18090/mcp/", home=migrated_home, state_root=migrated_state)
    migrated_cfg = (migrated_home / ".gemini/config/mcp_config.json").resolve()
    assert Path(out_migrated["files_modified"][0]) == migrated_cfg
    assert not (migrated_home / ".gemini/antigravity/mcp_config.json").exists()
    migrated_wary = json.loads(migrated_cfg.read_text(encoding="utf-8"))["mcpServers"]["wary"]
    assert migrated_wary == {"url": "http://127.0.0.1:18090/mcp/", "disabled": False}
    assert "serverUrl" not in migrated_wary

    installed_migrated = sp.install_skills(skills_src, "antigravity", state_root=migrated_state, home=migrated_home, stream=io.StringIO())
    assert installed_migrated["wary-traverse"] == (migrated_home / ".gemini/config/skills").resolve() / "wary-traverse/SKILL.md"

    # 3. Fresh install (no `~/.gemini/antigravity`): uses `~/.gemini/config`.
    fresh_home = tmp_path / "fresh-home"
    fresh_home.mkdir()
    assert sp.antigravity_config_dir(home=fresh_home) == (fresh_home / ".gemini/config").resolve()

    # 4. Pre-seeded modern config alongside legacy dir (without `.migrated`): keeps `~/.gemini/config`.
    preseeded_home = tmp_path / "preseeded-home"
    (preseeded_home / ".gemini/antigravity").mkdir(parents=True)
    (preseeded_home / ".gemini/config").mkdir(parents=True)
    (preseeded_home / ".gemini/config/mcp_config.json").write_text('{"mcpServers":{}}\n', encoding="utf-8")
    assert sp.antigravity_config_dir(home=preseeded_home) == (preseeded_home / ".gemini/config").resolve()


def test_obsolete_codex_model_flagged_across_setup_and_connect_without_mutating_yaml(tmp_path, monkeypatch, capsys):
    from wary.setup import cli as setup_cli, connect

    monkeypatch.setenv("WARY_NO_HEALTH_PROBE", "1")
    monkeypatch.setenv("WARY_NO_PATH_UPDATE", "1")
    fake_home = tmp_path / "home"
    (fake_home / ".codex").mkdir(parents=True)
    (fake_home / ".cursor").mkdir(parents=True)
    state = tmp_path / "state"
    cfg_path = state / "config/wary.yaml"
    cfg_path.parent.mkdir(parents=True)
    stale_yaml = (
        "llm:\n"
        "  provider: codex-seat\n"
        "  model: GPT-5.4-mini\n"
        "  role_routes:\n"
        "    extraction:\n"
        "      - {provider: codex-seat, model: gpt-5.4-mini, qualified: true, authorized: true}\n"
        "  roles:\n"
        "    selector: gpt-5.4-mini\n"
        "  providers:\n"
        "    codex-seat:\n"
        "      model: gpt-5.4-mini\n"
        "      roles:\n"
        "        standing: GPT-5.4-mini\n"
    )
    cfg_path.write_text(stale_yaml, encoding="utf-8")

    # 1. Direct inspection finds all obsolete codex-seat references (case-insensitive) without modifying YAML.
    warnings = connect.inspect_config_warnings(state)
    assert len(warnings) == 1
    assert warnings[0]["code"] == "obsolete_codex_model"
    assert warnings[0]["locations"] == [
        "llm.role_routes.extraction[0].model",
        "llm.providers.codex-seat.model",
        "llm.providers.codex-seat.roles.standing",
        "llm.model",
        "llm.roles.selector",
    ]
    assert "codex-default" in warnings[0]["message"]
    assert cfg_path.read_text(encoding="utf-8") == stale_yaml

    # 1b. Honors WARY_CONFIG when state_root is omitted, while keeping explicit state_root isolated.
    other_state = tmp_path / "clean-state"
    (other_state / "config").mkdir(parents=True)
    (other_state / "config/wary.yaml").write_text("llm:\n  provider: local\n", encoding="utf-8")
    monkeypatch.setenv("WARY_CONFIG", str(cfg_path))
    assert len(connect.inspect_config_warnings(None)) == 1
    assert connect.inspect_config_warnings(other_state) == []
    monkeypatch.delenv("WARY_CONFIG", raising=False)

    # 2. Surfaced in `wary setup --status` (JSON + text) and `wary setup --init` (text).
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setenv("CODEX_HOME", str(fake_home / ".codex"))
    monkeypatch.setattr(setup_cli, "detect_gpu", lambda: {"has_suitable_gpu": False, "gpus": [], "recommendation": "cpu_onnx_fallback"})
    monkeypatch.setattr(setup_cli, "_probe_seat_auth", lambda clients: {})
    monkeypatch.setattr(setup_cli, "discover_neo4j", lambda **kw: {"running_bolt_ports": [], "neo4j_homes": [], "java_found": False})

    assert setup_cli.main(["--status", "--state-root", str(state), "--json"]) == 0
    status_json = json.loads(capsys.readouterr().out)
    assert len(status_json.get("config_warnings") or []) == 1

    assert setup_cli.main(["--status", "--state-root", str(state)]) == 0
    status_txt = capsys.readouterr().out
    assert "gpt-5.4-mini" in status_txt and "codex-default" in status_txt

    assert setup_cli.main(["--init", "--no-path", "--state-root", str(state)]) == 0
    init_txt = capsys.readouterr().out
    assert "gpt-5.4-mini" in init_txt and "codex-default" in init_txt
    assert cfg_path.read_text(encoding="utf-8") == stale_yaml

    # 3. Surfaced in `wary connect` single-client JSON and deduplicated once in `wary connect --client all` text.
    monkeypatch.setattr(connect, "detect_clients", lambda **kw: ["codex", "cursor"])
    assert connect.main(["--client", "codex", "--state-root", str(state), "--json"]) == 0
    conn_json = json.loads(capsys.readouterr().out)
    assert len(conn_json.get("config_warnings") or []) == 1

    assert connect.main(["--client", "all", "--state-root", str(state)]) == 0
    conn_all_txt = capsys.readouterr().out
    assert conn_all_txt.count("obsolete Codex seat model") == 1

    # 4. Clean config (using `codex-default` or another provider) produces zero warnings.
    cfg_path.write_text(
        "llm:\n"
        "  provider: codex-seat\n"
        "  role_routes:\n"
        "    extraction:\n"
        "      - {provider: codex-seat, model: codex-default, qualified: true, authorized: true}\n"
        "  providers:\n"
        "    openai:\n"
        "      model: gpt-5.4-mini\n",
        encoding="utf-8",
    )
    assert connect.inspect_config_warnings(state) == []


def test_windows_task_host_detection_and_autostart_launcher(tmp_path, monkeypatch):
    from wary.recall import serve
    from wary.setup import database

    # 1. `_find_windows_task_conhost` matches start-services.cmd (even without env var) and ignores detached launchers.
    class FakeParent:
        def __init__(self, pid: int, name: str, cmdline: list[str], ctime: float = 1000.0):
            self.pid = pid
            self._name = name
            self._cmdline = cmdline
            self._ctime = ctime

        def name(self) -> str:
            return self._name

        def cmdline(self) -> list[str]:
            return self._cmdline

        def create_time(self) -> float:
            return self._ctime

    monkeypatch.setattr(serve.sys, "platform", "win32")
    monkeypatch.delenv("WARY_WATCH_TASK_HOST", raising=False)

    class FakePsutil:
        Error = Exception

        def __init__(self, parents):
            self._parents = parents

        def Process(self):
            return SimpleNamespace(parents=lambda: self._parents)

    monkeypatch.setitem(
        sys.modules,
        "psutil",
        FakePsutil([
            FakeParent(20, "cmd.exe", ["cmd.exe", "/c", r"C:\Wary\bin\start-services.cmd"]),
            FakeParent(10, "conhost.exe", [r"C:\Windows\System32\conhost.exe", "--headless", r"C:\Wary\bin\start-services.cmd"], 4242.5),
        ]),
    )
    assert serve._find_windows_task_conhost() == (10, 4242.5)

    # Detached PowerShell launchers exit intentionally after spawning background services -> must NEVER be watched!
    monkeypatch.setitem(
        sys.modules,
        "psutil",
        FakePsutil([
            FakeParent(30, "powershell.exe", ["powershell.exe", "-File", r"C:\Wary\bin\Start-DetachedServices.ps1"]),
            FakeParent(11, "conhost.exe", [r"C:\Windows\System32\conhost.exe", "--headless", "powershell.exe", "-File", r"C:\Wary\bin\Start-DetachedServices.ps1"], 5000.0),
        ]),
    )
    assert serve._find_windows_task_conhost() is None

    # Explicit WARY_WATCH_TASK_HOST=1 matches any headless conhost ancestor.
    monkeypatch.setenv("WARY_WATCH_TASK_HOST", "1")
    assert serve._find_windows_task_conhost() == (11, 5000.0)

    # 1b. `_build_mcp_app` passes host= when accepted (MCPServer) and omits it for no-host FastMCP fallback.
    seen_calls: list[object] = []
    serve._build_mcp_app(lambda *, host="127.0.0.1": seen_calls.append(("host", host)), host="127.0.0.1")
    serve._build_mcp_app(lambda: seen_calls.append(("no_host", None)), host="127.0.0.1")
    assert seen_calls == [("host", "127.0.0.1"), ("no_host", None)]

    # 2. `configure_autostart()` on Windows writes WARY_WATCH_TASK_HOST=1 into bin/start-services.cmd.
    state = tmp_path / "auto-state"
    state.mkdir()
    monkeypatch.setattr(database.sys, "platform", "win32")
    monkeypatch.setattr(database, "install_cli_shim", lambda root: (root / "bin").mkdir(parents=True, exist_ok=True) or (root / "bin/wary.cmd"))
    monkeypatch.setattr(database, "register_windows_user_task", lambda **kw: {"platform": "win32", "enabled": True, "launcher": str(kw["launcher"])})
    res = database.configure_autostart(state)
    assert res["enabled"] is True
    launcher_text = (state / "bin/start-services.cmd").read_text(encoding="utf-8")
    assert 'set "WARY_WATCH_TASK_HOST=1"' in launcher_text
    assert "serve --transport http --host 127.0.0.1 --port 18090" in launcher_text


@pytest.mark.skipif(sys.platform != "win32", reason="Windows conhost.exe --headless Scheduled Task stop behavior")
def test_windows_conhost_termination_stops_serve_and_cmd_tree_cleanly(tmp_path):
    import psutil

    conhost_exe = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "conhost.exe"
    if not conhost_exe.is_file():
        pytest.skip("conhost.exe not available")
    if "_wary_cold_guard" in sys.modules or os.environ.get("WARY_COLD_PYTEST_TIMINGS"):
        pytest.skip("Real conhost.exe + loopback TCP bind lifecycle test requires unrestricted OS process/socket creation")

    ready_file = tmp_path / "srv.ready"
    done_file = tmp_path / "srv.done"
    runner_py = tmp_path / "run_serve.py"
    launcher_cmd = tmp_path / "start-services.cmd"

    runner_py.write_text(
        "import asyncio, os, pathlib, sys\n"
        "from contextlib import asynccontextmanager\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        "from starlette.applications import Starlette\n"
        "from starlette.responses import JSONResponse\n"
        "from starlette.routing import Route\n"
        "from wary.recall import serve\n"
        "class MiniMCP:\n"
        "    settings = type('S', (), {'log_level': 'warning'})()\n"
        "    def streamable_http_app(self, host='127.0.0.1'):\n"
        "        @asynccontextmanager\n"
        "        async def lifespan(_app):\n"
        f"            pathlib.Path({str(ready_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
        "            yield\n"
        "        async def ok(req): return JSONResponse({'ok': True})\n"
        "        return Starlette(routes=[Route('/health', ok)], lifespan=lifespan)\n"
        "async def main():\n"
        "    task_host = serve._find_windows_task_conhost()\n"
        "    assert task_host is not None, 'expected headless conhost ancestor'\n"
        "    await serve._serve_http_or_sse(MiniMCP(), transport='http', host='127.0.0.1', port=0, task_host=task_host)\n"
        f"    pathlib.Path({str(done_file)!r}).write_text('stopped', encoding='utf-8')\n"
        "asyncio.run(main())\n",
        encoding="utf-8",
    )
    launcher_cmd.write_text(
        f'@echo off\r\nset "WARY_WATCH_TASK_HOST=1"\r\n"{sys.executable}" -B "{runner_py}"\r\n',
        encoding="utf-8",
        newline="",
    )

    conhost = subprocess.Popen([str(conhost_exe), "--headless", str(launcher_cmd)])
    ancestors: list[int] = []
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and not ready_file.is_file():
            time.sleep(0.1)
        assert ready_file.is_file(), "Server did not reach Starlette lifespan startup under conhost --headless"
        srv_pid = int(ready_file.read_text(encoding="utf-8").strip())
        srv_proc = psutil.Process(srv_pid)
        ancestors = [srv_proc.pid]
        for p in srv_proc.parents():
            if p.pid == conhost.pid:
                break
            ancestors.append(p.pid)

        # Simulate `Stop-ScheduledTask "Wary Services"` terminating only conhost.exe.
        conhost.terminate()
        conhost.wait(timeout=5)

        stop_deadline = time.monotonic() + 6.0
        while time.monotonic() < stop_deadline and any(psutil.pid_exists(pid) for pid in ancestors):
            time.sleep(0.1)
        assert not any(psutil.pid_exists(pid) for pid in ancestors), f"Orphaned processes survived conhost stop: {[p for p in ancestors if psutil.pid_exists(p)]}"
        assert done_file.is_file() and done_file.read_text(encoding="utf-8") == "stopped"
    finally:
        if conhost.poll() is None:
            conhost.kill()
        for pid in ancestors:
            if psutil.pid_exists(pid):
                try:
                    psutil.Process(pid).kill()
                except psutil.Error:
                    pass


def test_upgrade_docs_cover_stop_upgrade_refresh_restart_and_skip_fresh_steps():
    setup_md = ROOT / "site/setup.md"
    if setup_md.is_file():
        text = setup_md.read_text(encoding="utf-8")
        assert "## Already installed? Upgrade in place" in text
        assert text.index("## Already installed? Upgrade in place") < text.index("## 1. Install into a dedicated virtual environment")
        assert 'Stop-ScheduledTask -TaskName "Wary Services"' in text
        assert "setup --install-skills" in text
        assert "connect --client antigravity" in text
        assert "init-embeddings" in text and "database start --home" in text

    install_md = ROOT / "site/install.md"
    if install_md.is_file():
        assert "https://waryengine.com/setup.md" in install_md.read_text(encoding="utf-8")

    for doc in (
        _doc_file("docs/INSTALL-AGENT.md", "distribution", "v1_docs", "INSTALL-AGENT.md"),
        _doc_file("docs/VERSIONING.md", "distribution", "v1_docs", "VERSIONING.md"),
        _doc_file("AGENTS.md", "distribution", "v1_docs", "AGENTS.md"),
    ):
        if doc is not None:
            text = doc.read_text(encoding="utf-8")
            assert 'Stop-ScheduledTask -TaskName "Wary Services"' in text
            assert "wary connect --client antigravity" in text
