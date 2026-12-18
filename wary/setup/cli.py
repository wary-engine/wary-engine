"""Unified cross-platform setup and discovery CLI (`wary setup`)."""
from __future__ import annotations

import argparse
import getpass
import json
import os
from pathlib import Path
import re
import shutil
import sys
from typing import Any

from wary.intake import owner
from wary.setup.connect import ALL_CONNECT_CLIENTS, DEFAULT_MCP_URL, connect_client
from wary.setup.database import _resolve_neo4j_password
from wary.setup.platform import (
    SUPPORTED_CLIENTS,
    assert_not_dev_runtime,
    default_state_root,
    detect_clients,
    detect_gpu,
    detect_local_embedding_runtime,
    detect_local_llm_runtime,
    discover_neo4j,
    download_cpu_onnx_models,
    install_cli_shim,
    install_skills,
    is_dev_runtime_root,
    is_real_console_stdin,
    recommend_routes,
    register_bin_on_user_path,
    resolve_client,
    shared_agents_skill_root,
    sync_durable_kit,
)

DEFAULT_SCREEN_RULES_TEXT = (
    "# Confidential screening rules applied before reading or ingesting personal transcripts.\n"
    "# Edit this file locally or run `wary setup --screen` in your own terminal.\n"
    "# Never paste confidential client names into an AI chat to populate this file.\n"
    "#\n"
    "# Syntax: one rule per line (`name: <literal>` or `pattern: <regex>`).\n"
    "# Examples (uncomment and replace with your own confidential terms or code formats):\n"
    "#   name: Acme Corp\n"
    "#   pattern: (?i)MATTER-[0-9]{4}\n"
    "#\n"
    "# Wary fails closed until at least one rule is active OR you explicitly confirm\n"
    "# no confidential screening rules are needed for this installation (by running\n"
    "# `wary setup --screen` in your local terminal or adding `policy: no-confidential-rules`).\n"
)


def _find_kit_root(explicit: Path | None = None, *, state_root: Path | None = None) -> Path | None:
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(explicit)
    here = Path(__file__).resolve()
    # Wheel-bundled kit assets (`wary/_kit/`) win over an arbitrary cwd so an installed wheel
    # is never hijacked by an older extracted ZIP folder during upgrades (`--kit-root` still overrides).
    bundled_kit = here.parents[1] / "_kit"
    candidates.append(bundled_kit)
    candidates.append(Path.cwd())
    candidates.extend(here.parents[:4])
    if state_root is not None:
        candidates.append(state_root / "kit")
    for cand in candidates:
        if (cand / "skills").is_dir() and (
            (cand / "config/wary.yaml.example").is_file()
            or (cand / "wary.yaml.example").is_file()
            or (cand / "screen/rules.txt").is_file()
        ):
            return cand.resolve()
    return None


def _apply_recommended_routes_to_yaml(raw: str, routes: dict[str, Any]) -> str:
    """Apply zero-API device/harness defaults to a freshly initialized config/wary.yaml template.

    Never switches a fresh install silently to a metered API provider (e.g. `openai`);
    only applies signed-in seat defaults (`codex-seat`, `claude-seat`) when detected on no-GPU hosts.
    """
    import yaml

    text = raw.replace("group_id: ${GRAPHITI_GROUP_ID}", "group_id: wary-dev-local")
    if str(routes.get("embedder_backend") or "").strip().lower() == "onnx":
        if "backend: onnx" not in text and "# backend: http" in text:
            text = text.replace("# backend: http", "backend: onnx", 1)
    provider = str(routes.get("llm_provider") or "local").strip()
    role_routes = routes.get("role_routes") or {}
    if not owner.is_seat_provider(provider):
        return text
    text = re.sub(r"(?m)^(\s*provider:\s*)local(\s*)$", rf"\g<1>{provider}\g<2>", text, count=1)
    if role_routes:
        dumped = yaml.safe_dump({"role_routes": role_routes}, sort_keys=False).splitlines()
        indented = "\n".join(f"  {line}" for line in dumped) + "\n"
        text, replaced = re.subn(
            r"(?m)^(\s*provider:\s*[^\r\n]+\r?\n)",
            lambda m: m.group(1) + indented,
            text,
            count=1,
        )
        if not replaced:
            text = text.rstrip("\n") + "\n" + indented
    return text


def _init_state_root(
    state_root: Path,
    kit_root: Path | None,
    *,
    recommended_routes: dict[str, Any] | None = None,
) -> list[str]:
    assert_not_dev_runtime(state_root)
    created: list[str] = []
    config_dir = state_root / "config"
    data_dir = state_root / "data"
    config_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)

    config_dst = config_dir / "wary.yaml"
    if not config_dst.exists():
        raw: str | None = None
        candidates: list[Path] = []
        if kit_root is not None:
            candidates.extend((kit_root / "config/wary.yaml.example", kit_root / "wary.yaml.example"))
        code_base = Path(__file__).resolve().parents[2]
        candidates.extend((code_base.joinpath("config", "wary.yaml.example"), code_base.joinpath("distribution", "wary.yaml.example")))
        template_src = next((p for p in candidates if p.is_file()), None)
        if template_src is not None:
            raw = template_src.read_text(encoding="utf-8")
        else:
            try:
                from importlib.resources import files
                res = files("wary.config").joinpath("wary.yaml.example")
                if res.is_file():
                    raw = res.read_text(encoding="utf-8")
            except Exception:
                raw = None
        if raw is not None:
            if recommended_routes is not None:
                routes = recommended_routes
            else:
                gpu = detect_gpu()
                local_ready = (
                    detect_local_llm_runtime()["ready"]
                    if gpu.get("has_suitable_gpu") or owner.env("LOCAL_LLM_URL")
                    else False
                )
                embed_ready = (
                    detect_local_embedding_runtime()["ready"]
                    if gpu.get("has_suitable_gpu") or owner.env("LOCAL_EMBEDDING_URL")
                    else False
                )
                routes = recommend_routes(
                    gpu,
                    detect_clients(),
                    local_runtime_ready=local_ready,
                    local_embedding_ready=embed_ready,
                )
            config_dst.write_text(
                _apply_recommended_routes_to_yaml(raw, routes),
                encoding="utf-8",
            )
            created.append(str(config_dst))

    env_dst = state_root / ".env"
    if not env_dst.exists():
        env_dst.write_text("# Private Wary settings. Process environment variables also work.\n", encoding="utf-8")
        created.append(str(env_dst))

    screen_dst = data_dir / "screen.txt"
    if not screen_dst.exists():
        screen_src = (kit_root / "screen/rules.txt") if kit_root else None
        if screen_src and screen_src.is_file():
            shutil.copyfile(screen_src, screen_dst)
        else:
            screen_dst.write_text(DEFAULT_SCREEN_RULES_TEXT, encoding="utf-8")
        created.append(str(screen_dst))
    if kit_root is not None and kit_root.is_dir():
        sync_durable_kit(kit_root, state_root)
    return created


def _effective_screen_path(state_root: Path) -> Path:
    explicit = (owner.env("SCRUB_PATH") or "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (state_root / "data/screen.txt").resolve()


def _inspect_screen_state(state_root: Path) -> dict[str, Any]:
    """Read screening rule counts and effective policy safely without ever returning confidential terms."""
    from wary.intake import scrub

    explicit = (owner.env("SCRUB_PATH") or "").strip()
    screen_path = _effective_screen_path(state_root)
    try:
        loaded = scrub.ScreenList.load(None if explicit else screen_path)
    except Exception:
        return {
            "screen_path": str(screen_path),
            "screen_exists": screen_path.is_file(),
            "screen_rules_count": 0,
            "screen_policy": "error",
            "screen_configured": False,
            "screen_error": "invalid_screen_file",
            "screen_action_required": (
                f"Inspect {screen_path} locally or run `wary setup --screen` in your terminal. "
                "Do not ask the user to paste confidential names into AI chat."
            ),
        }
    count = loaded.rule_count
    policy = loaded.effective_policy()
    configured = loaded.is_configured
    info: dict[str, Any] = {
        "screen_path": str(screen_path),
        "screen_exists": loaded.file_found,
        "screen_rules_count": count,
        "screen_policy": policy,
        "screen_allow_empty_policy": loaded.allow_empty_policy,
        "screen_configured": configured,
    }
    if not configured:
        info["screen_action_required"] = (
            f"Ask the user to run `wary setup --screen` in their own terminal (or edit {screen_path} locally) "
            "to add confidential client names/patterns or explicitly confirm no confidential rules are needed "
            "(never collect confidential names in AI chat)."
        )
    elif policy == "owner_confirmed_empty":
        info["screen_note"] = (
            f"Owner explicitly confirmed no confidential screening rules in {screen_path} (`policy: no-confidential-rules`). "
            "Add `name:` or `pattern:` lines locally anytime via `wary setup --screen`."
        )
    else:
        info["screen_note"] = (
            f"{count} active screening rule(s) loaded from {screen_path}. "
            "To add private client names locally, edit that file directly or run `wary setup --screen` in your terminal "
            "(never paste confidential names into AI chat)."
        )
    return info


def configure_screen_interactive(screen_path: Path) -> dict[str, Any]:
    """Prompt the human directly in their local terminal to review/add screening rules or explicitly opt into zero rules."""
    if not is_real_console_stdin():
        raise SystemExit(
            f"`wary setup --screen` must be run directly in your local terminal (never piped through an AI chat). "
            f"Edit {screen_path} locally to add `name: ...`, `pattern: ...`, or `policy: no-confidential-rules`."
        )
    from wary.intake import scrub

    screen_path.parent.mkdir(parents=True, exist_ok=True)
    if not screen_path.is_file():
        screen_path.write_text(DEFAULT_SCREEN_RULES_TEXT, encoding="utf-8")

    loaded = scrub.ScreenList.load(screen_path)
    print(f"\nLocal confidential screening setup ({screen_path})", flush=True)
    print(
        f"Active rules currently loaded: {len(loaded.names)} name(s), {len(loaded.patterns)} pattern(s) "
        f"(policy={loaded.effective_policy()}).",
        flush=True,
    )
    print("Enter confidential client/project names or regex patterns, one per line:", flush=True)
    print("  Examples:  name: Acme Corp   or   pattern: (?i)MATTER-[0-9]{4}", flush=True)
    print("  (Plain text without a prefix is saved as `name: <text>`. Press Enter on a blank line when done.)", flush=True)

    added = 0
    new_lines: list[str] = []
    eof_hit = False
    while True:
        try:
            raw = input("screen rule> ").strip()
        except EOFError:
            eof_hit = True
            break
        if not raw:
            break
        lower = raw.lower()
        if lower.startswith("pattern:"):
            expr = raw[8:].strip()
            if not expr:
                print("  Pattern cannot be empty; try again.", flush=True)
                continue
            try:
                scrub._compile_pattern(expr)
            except (re.error, ValueError) as exc:
                print(f"  Invalid regex pattern ({exc}); try again.", flush=True)
                continue
            new_lines.append(f"pattern: {expr}")
            added += 1
        elif lower.startswith("name:"):
            val = raw[5:].strip()
            if not val:
                print("  Name cannot be empty; try again.", flush=True)
                continue
            new_lines.append(f"name: {val}")
            added += 1
        else:
            new_lines.append(f"name: {raw}")
            added += 1

    confirmed_no_rules = False
    if not new_lines and loaded.rule_count == 0 and not loaded.allow_empty_policy and not eof_hit:
        print(
            "\nNo screening rules are active. Wary fails closed on admission, ingestion, and nightly capture "
            "until you add a rule or explicitly confirm no confidential screening rules are needed.",
            flush=True,
        )
        try:
            confirm = input("Type 'NO RULES' to confirm no confidential rules for this install (or press Enter to stay fail-closed): ").strip()
        except EOFError:
            confirm = ""
        if confirm.upper() == "NO RULES":
            new_lines.append(scrub.NO_RULES_POLICY_LINE)
            confirmed_no_rules = True

    if new_lines:
        existing_text = screen_path.read_text(encoding="utf-8")
        sep = "" if (not existing_text or existing_text.endswith("\n")) else "\n"
        screen_path.write_text(existing_text + sep + "\n".join(new_lines) + "\n", encoding="utf-8")
    final_loaded = scrub.ScreenList.load(screen_path)
    if confirmed_no_rules:
        print(
            f"Recorded `{scrub.NO_RULES_POLICY_LINE}` in {screen_path}. "
            "You can add confidential rules anytime via `wary setup --screen`.",
            flush=True,
        )
    else:
        print(
            f"Saved {added} new rule(s). Total active rules in {screen_path}: "
            f"{len(final_loaded.names)} name(s), {len(final_loaded.patterns)} pattern(s) "
            f"(policy={final_loaded.effective_policy()}).",
            flush=True,
        )
    return {
        "screen_path": str(screen_path),
        "added_rules": added,
        "total_rules": final_loaded.rule_count,
        "confirmed_no_rules": confirmed_no_rules,
        "screen_policy": final_loaded.effective_policy(),
    }


def configure_secrets_interactive() -> dict[str, Any]:
    """Prompt securely in the local terminal and store credentials in Windows Credential Manager / OS keychain."""
    if not is_real_console_stdin():
        raise SystemExit(
            "`wary setup --secrets` must be run directly in your local terminal (never through AI chat). "
            "Secrets are stored in Windows Credential Manager or your OS keychain."
        )
    print("\nLocal credential vault setup (stored in Windows Credential Manager / OS keychain, never printed).", flush=True)
    saved: list[str] = []
    for name, prompt_label in (
        ("NEO4J_PASSWORD", "Neo4j password (leave blank to keep existing or skip): "),
        ("OPENAI_API_KEY", "Optional OpenAI API key (leave blank for local/$0 capture): "),
    ):
        existing = bool(owner.secret(name))
        suffix = " [already set]" if existing else ""
        try:
            val = getpass.getpass(f"{prompt_label.rstrip(': ')}{suffix}: ").strip()
        except EOFError:
            break
        if val:
            owner.store_secret(name, val)
            saved.append(name)
    print(f"Saved {len(saved)} secret(s) to OS credential vault.", flush=True)
    return {"saved_keys": saved, "neo4j_password_configured": bool(owner.secret("NEO4J_PASSWORD"))}


def _set_cpu_onnx_in_yaml(config_path: Path) -> bool:
    """Enable embedder.local.backend: onnx in config/wary.yaml without clobbering user settings."""
    if not config_path.is_file():
        return False
    text = config_path.read_text(encoding="utf-8")
    if "backend: onnx" in text:
        return False
    if "# backend: http" in text:
        updated = text.replace("# backend: http", "backend: onnx", 1)
    elif "\r\n  local:\r\n" in text:
        updated = text.replace("\r\n  local:\r\n", "\r\n  local:\r\n    backend: onnx\r\n", 1)
    elif "\n  local:\n" in text:
        updated = text.replace("\n  local:\n", "\n  local:\n    backend: onnx\n", 1)
    else:
        return False
    config_path.write_text(updated, encoding="utf-8")
    return True


def _probe_seat_auth(detected_clients: list[str]) -> dict[str, Any]:
    seat_auth: dict[str, Any] = {}
    if "claude" in detected_clients:
        try:
            from wary.extract import claude_seat
            seat_auth["claude-seat"] = claude_seat.check_seat_status(timeout=8.0)
        except Exception as exc:
            seat_auth["claude-seat"] = {"provider": "claude-seat", "executable_found": False, "signed_in": False, "ok": False, "error": type(exc).__name__}
    if "codex" in detected_clients:
        try:
            from wary.extract import codex_seat
            seat_auth["codex-seat"] = codex_seat.check_seat_status(timeout=8.0)
        except Exception as exc:
            seat_auth["codex-seat"] = {"provider": "codex-seat", "executable_found": False, "signed_in": False, "ok": False, "error": type(exc).__name__}
    return seat_auth


def collect_status(*, state_root: Path | None = None, kit_root: Path | None = None) -> dict[str, Any]:
    root = (state_root or default_state_root()).expanduser().resolve()
    detected_clients = detect_clients()
    gpu = detect_gpu()
    local_llm_runtime = (
        detect_local_llm_runtime()
        if gpu.get("has_suitable_gpu") or owner.env("LOCAL_LLM_URL")
        else {"ready": False, "endpoints": [], "configured_url": None, "probed": False}
    )
    local_embedding_runtime = (
        detect_local_embedding_runtime()
        if gpu.get("has_suitable_gpu") or owner.env("LOCAL_EMBEDDING_URL")
        else {"ready": False, "endpoints": [], "configured_url": None, "probed": False}
    )
    seat_auth = _probe_seat_auth(detected_clients)
    recommended_routes = recommend_routes(
        gpu,
        detected_clients,
        seat_auth=seat_auth,
        local_runtime_ready=local_llm_runtime["ready"],
        local_embedding_ready=local_embedding_runtime["ready"],
    )
    neo4j = discover_neo4j(state_root=root)
    dev_runtime_present = is_dev_runtime_root(root)
    screen_info = _inspect_screen_state(root)
    embedder_dir = Path(owner.env("EMBEDDER_DIR")).expanduser() if owner.env("EMBEDDER_DIR") else (root / "models/nomic-embed-text-v1.5")
    reranker_dir = Path(owner.env("RERANKER_DIR")).expanduser() if owner.env("RERANKER_DIR") else (root / "models/ms-marco-MiniLM-L6-v2")
    nomic_ready = (
        (embedder_dir / "tokenizer.json").is_file()
        and any((embedder_dir / f).is_file() for f in ("model_quantized.onnx", "model.onnx"))
    )
    minilm_ready = (
        (reranker_dir / "tokenizer.json").is_file()
        and (reranker_dir / "model.onnx").is_file()
    )
    onnx_smoke: dict[str, Any] | None = None
    if nomic_ready or minilm_ready:
        try:
            from wary.extract import local_profile
            onnx_smoke = local_profile.smoke_check_local_onnx(state_root=root)
        except Exception as exc:
            onnx_smoke = {"ok": False, "checked": [], "skipped": [], "errors": {"import": f"{type(exc).__name__}: {exc}"}}
    return {
        "platform": sys.platform,
        "python": sys.version.split()[0],
        "python_executable": str(Path(sys.executable).resolve()),
        "state_root": str(root),
        "dev_runtime_guard_triggered": dev_runtime_present,
        "kit_root": str(kit_root) if kit_root else None,
        "durable_kit_dir": str(root / "kit"),
        "detected_clients": detected_clients,
        "auto_selected_client": detected_clients[0] if len(detected_clients) == 1 else None,
        "gpu": gpu,
        "local_llm_runtime": local_llm_runtime,
        "local_embedding_runtime": local_embedding_runtime,
        "recommended_routes": recommended_routes,
        "neo4j": neo4j,
        "config_exists": (root / "config/wary.yaml").is_file(),
        "neo4j_password_configured": bool(_resolve_neo4j_password(root)),
        "cli_shim_path": str(root / "bin" / ("wary.cmd" if os.name == "nt" else "wary")),
        **screen_info,
        "models_dir": str(root / "models"),
        "cpu_onnx_nomic_ready": nomic_ready,
        "cpu_onnx_minilm_ready": minilm_ready,
        **({"seat_auth": seat_auth} if seat_auth else {}),
        **({"local_onnx_smoke": onnx_smoke} if onnx_smoke is not None else {}),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="wary setup",
        description="Cross-platform Wary Engine host discovery, state initialization, skill linking, CPU ONNX fallback, and MCP trust setup.",
    )
    parser.add_argument("--status", action="store_true", help="Inspect OS, GPU, Neo4j, detected clients, and state root (read-only)")
    parser.add_argument("--init", action="store_true", help="Initialize private state directory, config/wary.yaml, .env, data/screen.txt, durable kit/, and CLI PATH shim")
    parser.add_argument("--no-path", action="store_true", help="Skip registering `<state_root>/bin` on user PATH during --init")
    parser.add_argument("--screen", action="store_true", help="Interactively review/add confidential screening rules locally in your terminal (never via AI chat)")
    parser.add_argument("--secrets", action="store_true", help="Interactively save Neo4j/API credentials into Windows Credential Manager / OS keychain locally")
    parser.add_argument("--install-skills", action="store_true", help="Copy bundled skills to durable state root and link into the detected or named client")
    parser.add_argument("--client", choices=(*ALL_CONNECT_CLIENTS, "all"), default=None, help="Target client (auto-selected if only one is detected; pass `all` for every detected harness)")
    parser.add_argument("--state-root", type=Path, default=None, help="Override private Wary state root")
    parser.add_argument("--kit-root", type=Path, default=None, help="Path to extracted Wary folder containing skills/ and config/")
    parser.add_argument("--neo4j-home", type=Path, default=None, help="Record Neo4j Community installation folder in state root")
    parser.add_argument("--download-cpu-onnx", action="store_true", help="Explicitly download CPU ONNX Nomic + MiniLM models (fallback when no suitable GPU exists)")
    parser.add_argument("--connect", action="store_true", help="Register and trust loopback read-only MCP server in the selected client")
    parser.add_argument("--trust-mcp", action="store_true", help="Write read-only MCP auto-approval trust (enabled by default with --connect)")
    parser.add_argument("--no-trust-mcp", action="store_true", help="Skip writing read-only MCP auto-approval trust when connecting")
    parser.add_argument("--register-hook", action="store_true", help="Also register turn-time recall hook when connecting codex/claude/gemini-cli")
    parser.add_argument("--mcp-url", default=DEFAULT_MCP_URL, help=f"Loopback MCP URL (default: {DEFAULT_MCP_URL})")
    parser.add_argument("--json", action="store_true", help="Print structured JSON output")
    args = parser.parse_args(argv)
    if args.trust_mcp and args.no_trust_mcp:
        parser.error("Cannot combine --trust-mcp and --no-trust-mcp.")

    state_root = (args.state_root or default_state_root()).expanduser().resolve()
    kit_root = _find_kit_root(args.kit_root, state_root=state_root)
    any_action = any((
        args.init, args.screen, args.secrets, args.install_skills, args.neo4j_home is not None,
        args.download_cpu_onnx, args.connect, args.trust_mcp,
    ))

    if args.status or not any_action:
        report = collect_status(state_root=state_root, kit_root=kit_root)
        if args.json:
            print(json.dumps(report, indent=2, ensure_ascii=False))
        else:
            print(f"Wary setup status ({report['platform']}, Python {report['python']})")
            print(f"  state_root:       {report['state_root']}")
            print(f"  detected_clients: {', '.join(report['detected_clients']) or 'none'} (auto={report['auto_selected_client'] or 'prompt'})")
            print(f"  gpu:              {', '.join(report['gpu']['gpus']) or 'none'} -> {report['gpu']['recommendation']}")
            rec = report["recommended_routes"]
            print(
                f"  routes:           {rec['profile']} "
                f"(extract={rec['extraction']['provider']}/{rec['extraction']['model']}, "
                f"judge={rec['selector']['provider']}/{rec['selector']['model']}, "
                f"embedder={rec['embedder_backend']})"
            )
            print(f"  neo4j:            bolt_ports={report['neo4j']['running_bolt_ports']} homes={report['neo4j']['neo4j_homes']} java={report['neo4j']['java_found']}")
            print(f"  screening:        policy={report['screen_policy']} configured={report['screen_configured']} rules={report['screen_rules_count']} ({report['screen_path']})")
            print(f"  cpu_onnx_ready:   nomic={report['cpu_onnx_nomic_ready']} minilm={report['cpu_onnx_minilm_ready']}")
            if isinstance(report.get("seat_auth"), dict):
                parts = []
                for sname, sinfo in sorted(report["seat_auth"].items()):
                    state = "signed_in" if sinfo.get("signed_in") else ("signed_out" if sinfo.get("executable_found") else "missing")
                    parts.append(f"{sname}={state}")
                print(f"  seat_auth:        {', '.join(parts)}")
            if isinstance(report.get("local_onnx_smoke"), dict):
                sm = report["local_onnx_smoke"]
                smoke_line = f"ok={sm['ok']} checked={sm.get('checked', [])}"
                if sm.get("errors"):
                    smoke_line += f" errors={sm['errors']}"
                print(f"  local_onnx_smoke: {smoke_line}")
        return 0

    assert_not_dev_runtime(state_root)
    summary: dict[str, Any] = {"state_root": str(state_root)}

    if args.init:
        detected = detect_clients()
        seat_auth = _probe_seat_auth(detected)
        gpu = detect_gpu()
        local_llm_runtime = (
            detect_local_llm_runtime()
            if gpu.get("has_suitable_gpu") or owner.env("LOCAL_LLM_URL")
            else {"ready": False, "endpoints": [], "configured_url": None, "probed": False}
        )
        local_embedding_runtime = (
            detect_local_embedding_runtime()
            if gpu.get("has_suitable_gpu") or owner.env("LOCAL_EMBEDDING_URL")
            else {"ready": False, "endpoints": [], "configured_url": None, "probed": False}
        )
        rec_routes = recommend_routes(
            gpu,
            detected,
            seat_auth=seat_auth,
            local_runtime_ready=local_llm_runtime["ready"],
            local_embedding_ready=local_embedding_runtime["ready"],
        )
        summary["recommended_routes"] = rec_routes
        summary["initialized_files"] = _init_state_root(state_root, kit_root, recommended_routes=rec_routes)
        shim = install_cli_shim(state_root)
        summary["cli_shim"] = str(shim)
        allow_path = not args.no_path
        summary["path_registration"] = register_bin_on_user_path(shim.parent, allow_system_edit=allow_path)
        if not args.json and not args.screen and is_real_console_stdin():
            summary["screen_interactive"] = configure_screen_interactive(_effective_screen_path(state_root))
        if not args.json and not args.secrets and is_real_console_stdin() and not _resolve_neo4j_password(state_root):
            summary["secrets_interactive"] = configure_secrets_interactive()

    if args.screen:
        summary["screen_interactive"] = configure_screen_interactive(_effective_screen_path(state_root))

    if args.init or args.screen:
        summary.update(_inspect_screen_state(state_root))

    if args.secrets:
        summary["secrets_interactive"] = configure_secrets_interactive()

    if args.neo4j_home is not None:
        resolved_neo4j = args.neo4j_home.expanduser().resolve()
        if not resolved_neo4j.is_dir():
            raise SystemExit(f"Neo4j directory does not exist: {resolved_neo4j}")
        state_root.mkdir(parents=True, exist_ok=True)
        (state_root / "neo4j-home.txt").write_text(str(resolved_neo4j) + "\n", encoding="utf-8")
        summary["neo4j_home"] = str(resolved_neo4j)

    if args.install_skills:
        if kit_root is None or not (kit_root / "skills").is_dir():
            raise SystemExit("Cannot find bundled skills/ directory. Run from the extracted Wary folder or pass --kit-root.")
        if args.client == "all":
            targets = [c for c in detect_clients() if c in SUPPORTED_CLIENTS]
            if not targets:
                raise SystemExit(f"No supported clients detected. Pass --client ({'|'.join(SUPPORTED_CLIENTS)}) explicitly.")
        else:
            target_client = args.client
            if target_client == "claude-desktop":
                target_client = "claude"
            if target_client is None:
                target_client, detected = resolve_client(None, interactive=not args.json)
                if target_client is None:
                    raise SystemExit(
                        f"Detected clients: {detected or ['none']}. Pass --client ({'|'.join(SUPPORTED_CLIENTS)}|all) explicitly."
                    )
            targets = [target_client]
        by_client: dict[str, dict[str, str]] = {}
        for client_name in targets:
            installed = install_skills(
                kit_root / "skills",
                client_name,
                state_root=state_root,
                kit_root=kit_root,
                stream=sys.stderr if args.json else sys.stdout,
            )
            by_client[client_name] = {k: str(v) for k, v in installed.items()}
        summary["durable_skills_dir"] = str(state_root / "kit/skills")
        summary["shared_skills_dir"] = str(shared_agents_skill_root())
        if len(targets) == 1:
            summary["skills_installed"] = by_client[targets[0]]
            summary["client"] = targets[0]
        else:
            summary["skills_installed_by_client"] = by_client
            summary["skills_installed"] = by_client[targets[0]]
            summary["clients"] = targets
            summary["client"] = "all"

    if args.download_cpu_onnx:
        gpu = detect_gpu()
        if gpu["has_suitable_gpu"] and not args.json:
            print(
                f"Note: suitable GPU detected ({', '.join(gpu['gpus'])}); "
                "configuring in-process ONNX embeddings (used whenever no dedicated loopback embedding server is running).",
                flush=True,
            )
        downloaded = download_cpu_onnx_models(state_root / "models", allow_download=True)
        yaml_updated = _set_cpu_onnx_in_yaml(state_root / "config/wary.yaml")
        summary["cpu_onnx_models"] = {k: str(v) for k, v in downloaded.items()}
        summary["yaml_backend_onnx_set"] = yaml_updated

    if args.connect or args.trust_mcp:
        target_client = args.client or summary.get("client")
        if target_client == "all":
            connect_targets = [c for c in detect_clients() if c in ALL_CONNECT_CLIENTS]
            if not connect_targets:
                raise SystemExit(f"No supported clients detected. Pass --client ({'|'.join(ALL_CONNECT_CLIENTS)}) explicitly.")
            results_by_client = {
                c: connect_client(
                    c,
                    url=args.mcp_url,
                    state_root=state_root,
                    trust_mcp=not args.no_trust_mcp,
                    register_hook=args.register_hook,
                )
                for c in connect_targets
            }
            summary["connect_by_client"] = results_by_client
            summary["connect"] = results_by_client[connect_targets[0]]
        else:
            if target_client is None:
                target_client, detected = resolve_client(None, interactive=not args.json)
                if target_client is None:
                    raise SystemExit(
                        f"Detected clients: {detected or ['none']}. Pass --client ({'|'.join(ALL_CONNECT_CLIENTS)}|all) explicitly."
                    )
            summary["connect"] = connect_client(
                target_client,
                url=args.mcp_url,
                state_root=state_root,
                trust_mcp=not args.no_trust_mcp,
                register_hook=args.register_hook,
            )

    path_reg = summary.get("path_registration") if isinstance(summary.get("path_registration"), dict) else None
    path_error = path_reg.get("error") if path_reg else None

    if args.json:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    else:
        print(f"Wary setup state root: {summary['state_root']}")
        if summary.get("cli_shim"):
            print(f"  cli_shim: {summary['cli_shim']}")
        if path_reg is not None:
            if path_reg.get("registered"):
                note = "already on user PATH" if path_reg.get("already_on_path") else "added to user PATH (open a new terminal to use `wary`)"
                print(f"  path:     {note} ({path_reg.get('bin_dir')})")
            elif path_reg.get("skipped"):
                reason = f" ({path_reg['reason']})" if path_reg.get("reason") else ""
                print(f"  path:     skipped{reason}")
        if summary.get("skills_installed_by_client"):
            for cname, cmap in summary["skills_installed_by_client"].items():
                print(f"  skills:   {len(cmap)} installed for {cname}")
        elif summary.get("skills_installed"):
            print(f"  skills:   {len(summary['skills_installed'])} installed for {summary.get('client')}")
        if summary.get("connect_by_client"):
            for conn in summary["connect_by_client"].values():
                rstate = "reachable" if conn.get("reader_reachable") else "unreachable"
                print(f"  connect:  {conn['client']} -> {conn['url']} (reader={rstate}, mcp_trusted={conn['mcp_trusted']}, hook={conn['hook_registered']})")
        elif summary.get("connect"):
            conn = summary["connect"]
            rstate = "reachable" if conn.get("reader_reachable") else "unreachable"
            print(f"  connect:  {conn['client']} -> {conn['url']} (reader={rstate}, mcp_trusted={conn['mcp_trusted']}, hook={conn['hook_registered']})")
        rec_init = summary.get("recommended_routes")
        if isinstance(rec_init, dict) and rec_init.get("sign_in_required"):
            print(f"  routes:   sign-in required ({rec_init.get('note')})")

    if path_error:
        detail = path_reg.get("action_required") or f"Failed to register {path_reg.get('bin_dir')} on user PATH ({path_error})."
        print(f"ERROR: {detail}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
