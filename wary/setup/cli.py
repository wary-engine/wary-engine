"""Unified cross-platform setup and discovery CLI (`wary setup`)."""
from __future__ import annotations

import argparse
import getpass
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

from wary.intake import owner
from wary.setup.connect import ALL_CONNECT_CLIENTS, DEFAULT_MCP_URL, connect_client, inspect_config_warnings
from wary.setup.database import _remove_env_keys, _resolve_neo4j_password, _target_env_file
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
    normalize_executable_path,
    recommend_routes,
    register_bin_on_user_path,
    resolve_client,
    shared_agents_skill_root,
    sync_durable_kit,
)

DEFAULT_SCREEN_RULES_TEXT = (
    "# Confidential screening rules applied before reading or ingesting personal transcripts.\n"
    "# Author rules with your onboarding agent, edit this file locally, or run `wary setup --screen`.\n"
    "# If you have strict NDA literal names you cannot type into a cloud AI chat, add those `name:` lines locally.\n"
    "#\n"
    "# Syntax: one rule per line (`name: <literal>` or `pattern: <regex>`).\n"
    "# Examples (uncomment and replace with your own confidential terms or code formats):\n"
    "#   name: Acme Corp\n"
    "#   name: Project Falcon\n"
    "#   pattern: (?i)\\bMATTER-[0-9]{4}\\b\n"
    "#   pattern: (?i)@clientdomain\\.com\\b\n"
    "#\n"
    "# Wary fails closed until at least one rule is active OR you explicitly confirm\n"
    "# no confidential screening rules are needed for this installation (by adding\n"
    "# `policy: no-confidential-rules` or confirming via `wary setup --screen`).\n"
)

_SECRET_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
_DEFAULT_SECRET_KEYS = ("NEO4J_PASSWORD", "OPENAI_API_KEY")
_SECRET_PROMPTS: dict[str, str] = {
    "NEO4J_PASSWORD": "Neo4j password (paste or type once; leave blank to keep existing/skip)",
    "OPENAI_API_KEY": "OpenAI API key (paste or type once; leave blank for local/$0 capture)",
    "XAI_API_KEY": "xAI (Grok) API key (paste or type once; leave blank to skip)",
    "OPENROUTER_API_KEY": "OpenRouter API key (paste or type once; leave blank to skip)",
    "ANTHROPIC_API_KEY": "Anthropic API key (paste or type once; leave blank to skip)",
    "GEMINI_API_KEY": "Gemini API key (paste or type once; leave blank to skip)",
}


def _os_vault_label() -> str:
    if sys.platform == "win32":
        return "Windows Credential Manager"
    if sys.platform == "darwin":
        return "macOS Keychain"
    return "OS Keychain"


def _normalize_secret_keys(keys: list[str] | tuple[str, ...] | None) -> tuple[str, ...]:
    if not keys:
        return _DEFAULT_SECRET_KEYS
    normalized: list[str] = []
    seen: set[str] = set()
    for raw_item in keys:
        for part in str(raw_item or "").split(","):
            key = part.strip()
            if not key:
                continue
            if not _SECRET_KEY_RE.fullmatch(key):
                raise ValueError(
                    f"Invalid secret key name {key!r}; expected uppercase env-var identifier (e.g. NEO4J_PASSWORD, OPENAI_API_KEY)."
                )
            if key not in seen:
                seen.add(key)
                normalized.append(key)
    if not normalized:
        return _DEFAULT_SECRET_KEYS
    return tuple(normalized)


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


_DISALLOWED_YAML_CTRL_RE = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029]")


def _safe_loopback_http_api_url(raw_url: str, yaml_mod: Any) -> str | None:
    """Validate a discovered local LLM `api_base` before writing into `config/wary.yaml`."""
    api_base = str(raw_url or "").strip()
    if not api_base or _DISALLOWED_YAML_CTRL_RE.search(api_base) or any(ch.isspace() for ch in api_base):
        return None
    from urllib.parse import urlsplit

    parsed_api = urlsplit(api_base)
    host = (parsed_api.hostname or "").strip().lower()
    if parsed_api.scheme != "http" or host not in ("127.0.0.1", "localhost", "::1"):
        return None
    if parsed_api.username or parsed_api.password or parsed_api.query or parsed_api.fragment:
        return None
    try:
        port = parsed_api.port
    except ValueError:
        return None
    if port is not None and not (1 <= port <= 65535):
        return None
    try:
        loaded = yaml_mod.safe_load(f"api_url: {api_base}\n")
    except Exception:
        return None
    if not isinstance(loaded, dict) or type(loaded.get("api_url")) is not str or loaded["api_url"] != api_base:
        return None
    return api_base


def _safe_yaml_model_scalar(raw_model: str, yaml_mod: Any) -> str | None:
    """Return a YAML-safe scalar representation for a discovered local model ID, or None if unsafe."""
    first = str(raw_model or "").strip()
    if not first or len(first) > 200 or _DISALLOWED_YAML_CTRL_RE.search(first):
        return None
    if (
        re.fullmatch(r"[A-Za-z0-9._:/@-]{1,200}", first)
        and first[0] not in ("@", "-", ":")
        and not first.endswith(":")
    ):
        try:
            loaded = yaml_mod.safe_load(f"model: {first}\n")
        except Exception:
            loaded = None
        if isinstance(loaded, dict) and type(loaded.get("model")) is str and loaded["model"] == first:
            return first
    quoted = json.dumps(first, ensure_ascii=True)
    try:
        loaded = yaml_mod.safe_load(f"model: {quoted}\n")
    except Exception:
        return None
    if isinstance(loaded, dict) and type(loaded.get("model")) is str and loaded["model"] == first:
        return quoted
    return None


def _apply_recommended_routes_to_yaml(raw: str, routes: dict[str, Any]) -> str:
    """Apply zero-API device/harness defaults to a freshly initialized config/wary.yaml template.

    Never switches a fresh install silently to a metered API provider (e.g. `openai`);
    only applies signed-in seat defaults (`codex-seat`, `claude-seat`) when detected on no-GPU hosts.
    """
    import yaml

    text = raw.replace("group_id: ${GRAPHITI_GROUP_ID}", "group_id: wary-memory")
    if str(routes.get("embedder_backend") or "").strip().lower() == "onnx":
        if "backend: onnx" not in text and "# backend: http" in text:
            text = text.replace("# backend: http", "backend: onnx", 1)
    provider = str(routes.get("llm_provider") or "local").strip()
    role_routes = routes.get("role_routes") or {}
    if provider == "local":
        discovered = routes.get("discovered_local_llm")
        if isinstance(discovered, dict):
            safe_api = _safe_loopback_http_api_url(str(discovered.get("api_base") or ""), yaml)
            if safe_api:
                text = re.sub(
                    r"(?m)^(\s*api_url:\s*)http://127\.0\.0\.1:18082/v1(\s*)$",
                    lambda m: f"{m.group(1)}{safe_api}{m.group(2)}",
                    text,
                    count=1,
                )
            raw_chat = discovered.get("chat_models") or discovered.get("models") or []
            models = [str(m).strip() for m in raw_chat if isinstance(m, str) and m.strip()]
            loaded_set = {str(m).strip() for m in (discovered.get("loaded_models") or []) if isinstance(m, str) and m.strip()}
            loaded_chat = [m for m in models if m in loaded_set]
            chosen = loaded_chat[0] if loaded_chat else (models[0] if models else None)
            yaml_model = _safe_yaml_model_scalar(chosen, yaml) if chosen else None
            if yaml_model:
                text = re.sub(
                    r"(?m)^(\s*model:\s*)local-model(\s*)$",
                    lambda m: f"{m.group(1)}{yaml_model}{m.group(2)}",
                    text,
                    count=1,
                )
        return text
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
                local_llm_runtime = (
                    detect_local_llm_runtime()
                    if gpu.get("has_suitable_gpu") or owner.env("LOCAL_LLM_URL")
                    else {"ready": False, "endpoints": [], "configured_url": None, "probed": False}
                )
                embed_ready = (
                    detect_local_embedding_runtime()["ready"]
                    if gpu.get("has_suitable_gpu") or owner.env("LOCAL_EMBEDDING_URL")
                    else False
                )
                routes = recommend_routes(
                    gpu,
                    detect_clients(),
                    local_runtime_ready=local_llm_runtime["ready"],
                    local_embedding_ready=embed_ready,
                    local_llm_runtime=local_llm_runtime,
                )
            config_dst.write_text(
                _apply_recommended_routes_to_yaml(raw, routes),
                encoding="utf-8",
            )
            created.append(str(config_dst))

    env_dst = state_root / ".env"
    if not env_dst.exists():
        env_dst.write_text(
            "# Non-secret Wary settings (e.g. NEO4J_URI, NEO4J_DATABASE, NEO4J_USER).\n"
            "# Store passwords and API keys in Windows Credential Manager / OS Keychain via `wary setup --secrets --window`.\n",
            encoding="utf-8",
        )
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


def _read_isolated_dotenv_map(env_path: Path) -> dict[str, str]:
    """Read key=value entries from one `.env` file without mutating os.environ."""
    if owner._no_dotenv() or not env_path.is_file():
        return {}
    out: dict[str, str] = {}
    try:
        for raw in env_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                v = v[1:-1]
            if k:
                out[k] = v
    except OSError:
        return {}
    return out


def _resolve_configured_group(state_root: Path, *, explicit_state_root: bool) -> str:
    """Resolve the active group_id for `state_root` without leaking default `.env` into explicit `--state-root`."""
    honor_explicit = not explicit_state_root
    cfg = owner.load_config(root=state_root, honor_explicit=honor_explicit)
    if not explicit_state_root:
        return owner.configured_group(cfg) or owner.DEFAULT_GROUP
    dotenv_map = _read_isolated_dotenv_map(state_root / ".env")
    local_active = owner.default_profile(cfg) == "local"
    env_keys = ("WARY_GROUP_ID", "WARY_LOCAL_GROUP", "GRAPHITI_GROUP_ID") if local_active else ("WARY_GROUP_ID", "GRAPHITI_GROUP_ID")
    for key in env_keys:
        val = " ".join(str(dotenv_map.get(key) or "").split()).strip()
        if val:
            return val
    gcfg = cfg.get("graphiti")
    if isinstance(gcfg, dict):
        val = " ".join(str(gcfg.get("group_id") or "").split()).strip()
        if val and "${" not in val:
            return val
    return owner.DEFAULT_GROUP


def _inspect_group_state(state_root: Path, *, explicit_state_root: bool = False) -> dict[str, Any]:
    """Read configured graphiti.group_id and durable-group authorization state cleanly."""
    from wary.graph import records

    dest_path = (state_root / "data/state/destinations.json").resolve()
    honor_explicit = not explicit_state_root
    try:
        group = _resolve_configured_group(state_root, explicit_state_root=explicit_state_root)
    except Exception:
        group = owner.DEFAULT_GROUP
    try:
        authorized = records.is_durable_group_authorized(
            group,
            state_root=state_root,
            honor_explicit_config=honor_explicit,
        )
        err = None
    except Exception as exc:
        authorized = False
        err = f"{type(exc).__name__}: {exc}"
    info: dict[str, Any] = {
        "configured_group": group,
        "durable_group_authorized": authorized,
        "destinations_path": str(dest_path),
    }
    if err:
        info["durable_group_error"] = err
    elif not authorized:
        info["durable_group_action"] = f"wary setup --authorize-group {group}"
    return info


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
    except Exception as exc:
        is_env_err = "SCRUB_PATTERNS" in str(exc)
        return {
            "screen_path": str(screen_path),
            "screen_exists": screen_path.is_file(),
            "screen_rules_count": 0,
            "screen_policy": "error",
            "screen_configured": False,
            "screen_error": "invalid_scrub_patterns_env" if is_env_err else "invalid_screen_file",
            "screen_action_required": (
                "Fix invalid syntax in the WARY_SCRUB_PATTERNS environment variable. "
                "Do not echo private screening terms back into logs."
                if is_env_err
                else f"Fix syntax errors in {screen_path} with the user (or via optional `wary setup --screen`). "
                     "Do not echo private screening terms back into logs."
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
            f"Guide the user in chat to define screening rules for {screen_path}: give concrete category examples "
            "(client/project names, matter/ticket code formats, domains, or 'none' for personal installs), "
            "convert their plain-English input into validated `name:` / `pattern:` entries, and show every proposed rule "
            "with a plain-English explainer before writing the file. If they have strict NDA literal names they cannot "
            "type into a cloud AI chat, build regex patterns from a fake format example and let them add those private "
            f"`name:` lines locally in {screen_path} (or optional `wary setup --screen`)."
        )
    elif policy == "owner_confirmed_empty":
        info["screen_note"] = (
            f"Owner explicitly confirmed no confidential screening rules in {screen_path} (`policy: no-confidential-rules`). "
            f"Add `name:` or `pattern:` lines anytime in {screen_path} or via `wary setup --screen`."
        )
    else:
        info["screen_note"] = (
            f"{count} active screening rule(s) loaded from {screen_path}. "
            f"Update rules with your onboarding agent, edit {screen_path} directly, or run `wary setup --screen` locally "
            "(keep strict NDA literal names out of cloud AI chat if required)."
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
    print("Enter confidential client/project names, domains, or regex patterns, one per line:", flush=True)
    print("  Literal names:  name: Acme Corp    or    name: Project Falcon", flush=True)
    print("  Code/ID regex:  pattern: (?i)\\bMATTER-[0-9]{4}\\b   or   pattern: (?i)@client\\.com\\b", flush=True)
    print("  (Plain text without a prefix is saved as `name: <text>`. Press Enter on a blank line when done.)", flush=True)

    added = 0
    new_lines: list[str] = []
    eof_hit = False
    confirmed_no_rules = False
    while True:
        try:
            raw = input("screen rule> ").strip()
        except EOFError:
            eof_hit = True
            break
        if not raw:
            break
        lower = raw.lower()
        if lower.startswith("policy:"):
            pol_val = raw[7:].strip().lower()
            if pol_val == "no-confidential-rules":
                new_lines.append(scrub.NO_RULES_POLICY_LINE)
                confirmed_no_rules = True
                break
            print("  Unknown policy line (expected `policy: no-confidential-rules`); try again.", flush=True)
            continue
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


def configure_secrets_interactive(
    *,
    keys: list[str] | tuple[str, ...] | None = None,
    state_root: Path | None = None,
    auto_close: bool = False,
) -> dict[str, Any]:
    """Prompt securely in a local terminal and store credentials in Windows Credential Manager / OS Keychain (never .env)."""
    target_keys = _normalize_secret_keys(keys)
    if not is_real_console_stdin():
        key_flags = " ".join(f"--key {k}" for k in target_keys) if keys else ""
        hint = f"wary setup --secrets --window {key_flags}".strip()
        raise SystemExit(
            f"`wary setup --secrets` must be run directly in your local terminal "
            f"(or launched in a dedicated prompt window via `{hint}`; never piped through AI chat). "
            "Secrets are stored in Windows Credential Manager or your OS keychain, never in .env."
        )
    vault_label = _os_vault_label()
    print(f"\nWary Engine - Local Credential Vault ({vault_label})", flush=True)
    print("Paste (Ctrl+V or right-click) or type once and press Enter. Input stays hidden.", flush=True)
    print(f"Secrets are stored directly in {vault_label} (never written to .env or AI chat).\n", flush=True)

    saved: list[str] = []
    scrubbed: list[str] = []
    scrub_warnings: list[str] = []
    resolved_state = state_root.expanduser().resolve() if state_root is not None else None
    env_path = _target_env_file(resolved_state) if resolved_state is not None else None

    try:
        for name in target_keys:
            prompt_label = _SECRET_PROMPTS.get(name, f"{name} (paste or type once; leave blank to skip)")
            existing = bool(owner.vault_secret(name))
            suffix = " [already set]" if existing else ""
            try:
                val = getpass.getpass(f"{prompt_label}{suffix}: ").strip()
            except EOFError:
                break
            if not val:
                continue
            owner.store_secret(name, val)
            os.environ.pop(name, None)
            saved.append(name)
            if env_path is not None:
                try:
                    if _remove_env_keys(env_path, (name,), state_root=resolved_state):
                        scrubbed.append(name)
                except (OSError, ValueError) as exc:
                    warn = f"Warning: saved {name} to {vault_label}, but could not remove plaintext line from {env_path} ({exc})."
                    scrub_warnings.append(warn)
                    print(f"  {warn}", flush=True)
    except (RuntimeError, OSError, ValueError) as exc:
        print(f"\nERROR: Could not store credential in {vault_label}: {exc}", flush=True)
        if auto_close:
            try:
                input("Press Enter to close this window...")
            except EOFError:
                pass
        raise SystemExit(f"Failed to store credential in {vault_label}: {exc}") from None

    if saved:
        print(f"\nSaved {len(saved)} secret(s) to {vault_label}: {', '.join(saved)}.", flush=True)
        if scrubbed and env_path is not None:
            print(f"Removed plaintext copy of {', '.join(scrubbed)} from {env_path}.", flush=True)
    else:
        print(f"\nNo new secrets entered ({vault_label} unchanged).", flush=True)
    if auto_close:
        print("Done. Closing window...", flush=True)
        time.sleep(1.5)
    configured_vault = {k: bool(owner.vault_secret(k)) for k in target_keys}
    result: dict[str, Any] = {
        "saved_keys": saved,
        "configured_keys": configured_vault,
        "scrubbed_dotenv_keys": scrubbed,
        "storage": "os_credential_vault",
        "vault": vault_label,
        "neo4j_password_configured": bool(owner.vault_secret("NEO4J_PASSWORD")),
    }
    if scrub_warnings:
        result["warnings"] = scrub_warnings
    return result


_POSIX_WINDOW_FORWARD_ENV = (
    "PYTHONPATH",
    "WARY_STATE_ROOT",
    "WARY_ENV_FILE",
    "WARY_KEYCHAIN_SERVICE",
    "WARY_NO_DOTENV",
    "WARY_NO_KEYCHAIN",
)


def _write_posix_secrets_wrapper(tmp_dir: Path, child_cmd: list[str], done_path: Path) -> Path:
    """Create a 0700 POSIX wrapper preserving cwd/routing env and atomically publishing child exit status."""
    script_path = tmp_dir / "prompt.sh"
    lines = ["#!/bin/sh"]
    try:
        cwd = os.getcwd()
    except OSError:
        cwd = ""
    if cwd:
        lines.append(f"cd {shlex.quote(cwd)} || true")
    for env_key in _POSIX_WINDOW_FORWARD_ENV:
        val = os.environ.get(env_key)
        if val:
            lines.append(f"export {env_key}={shlex.quote(val)}")
    lines.extend([
        f"DONE={shlex.quote(str(done_path))}",
        "rc=1",
        "publish_rc() {",
        "  if [ ! -f \"$DONE\" ]; then",
        "    printf '%s\\n' \"$rc\" > \"$DONE.tmp\" && mv -f \"$DONE.tmp\" \"$DONE\"",
        "  fi",
        "}",
        "trap 'publish_rc' EXIT HUP INT TERM",
        shlex.join(child_cmd),
        "rc=$?",
        "publish_rc",
        "exit \"$rc\"",
    ])
    script_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(script_path, 0o700)
    return script_path


def _poll_sentinel_exit_code(done_path: Path, *, manual_cmd: str, timeout: float = 600.0, proc: Any = None) -> int:
    deadline = time.monotonic() + timeout
    while not done_path.is_file():
        if proc is not None and proc.poll() is not None and proc.returncode != 0 and not done_path.is_file():
            raise SystemExit(
                f"Credential prompt terminal exited with status {proc.returncode}. Run `{manual_cmd}` in your own local terminal."
            )
        if time.monotonic() >= deadline:
            raise SystemExit(f"Timed out waiting for credential window. Run `{manual_cmd}` in your own local terminal.")
        time.sleep(0.25)
    raw_rc = done_path.read_text(encoding="utf-8").strip()
    return int(raw_rc) if raw_rc.lstrip("-").isdigit() else 1


def _find_linux_terminal_command(wrapper_cmd: list[str]) -> list[str] | None:
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return None
    candidates: tuple[tuple[str, list[str]], ...] = (
        ("gnome-terminal", ["--wait", "--"]),
        ("konsole", ["--nofork", "-e"]),
        ("xfce4-terminal", ["--disable-server", "-x"]),
        ("kitty", ["--"]),
        ("alacritty", ["-e"]),
        ("xterm", ["-e"]),
        ("x-terminal-emulator", ["-e"]),
    )
    for binary, prefix in candidates:
        resolved = shutil.which(binary)
        if resolved:
            return [resolved, *prefix, *wrapper_cmd]
    return None


def launch_secrets_window(
    state_root: Path,
    *,
    keys: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Open a dedicated local terminal window for `--secrets` so the user can paste/type once into OS Credential Vault."""
    target_keys = _normalize_secret_keys(keys)
    resolved_state = state_root.expanduser().resolve()
    python_exe = normalize_executable_path(Path(sys.executable))
    child_cmd = [
        str(python_exe),
        "-B",
        "-m",
        "wary",
        "setup",
        "--secrets",
        "--state-root",
        str(resolved_state),
        "--auto-close",
    ]
    for key in target_keys:
        child_cmd.extend(["--key", key])

    manual_cmd = "wary setup --secrets " + " ".join(f"--key {k}" for k in target_keys)
    rc: int

    if sys.platform == "win32":
        create_new_console = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010)
        try:
            proc = subprocess.Popen(
                child_cmd,
                stdin=None,
                stdout=None,
                stderr=None,
                close_fds=True,
                creationflags=create_new_console,
            )
            rc = proc.wait()
        except OSError as exc:
            raise SystemExit(
                f"Could not open a credential prompt window ({exc}). Run `{manual_cmd}` in your own local terminal."
            ) from None
    elif sys.platform == "darwin":
        osascript = "/usr/bin/osascript"
        if not Path(osascript).is_file():
            raise SystemExit(f"macOS Terminal launcher unavailable. Run `{manual_cmd}` in your own local terminal.")
        tmp_dir = Path(tempfile.mkdtemp(prefix="wary-secrets-"))
        done_path = tmp_dir / "exit.code"
        try:
            script_path = _write_posix_secrets_wrapper(tmp_dir, child_cmd, done_path)
            shell_cmd = f"{shlex.quote(str(script_path))}; exit"
            osa_args = [
                osascript,
                "-e", "on run argv",
                "-e", 'tell application "Terminal"',
                "-e", "activate",
                "-e", "do script (item 1 of argv)",
                "-e", "end tell",
                "-e", "end run",
                "--",
                shell_cmd,
            ]
            launch = subprocess.run(osa_args, capture_output=True, text=True, timeout=15)
            if launch.returncode != 0:
                raise SystemExit(f"Could not open macOS Terminal window. Run `{manual_cmd}` in your own local terminal.")
            rc = _poll_sentinel_exit_code(done_path, manual_cmd=manual_cmd)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
    else:
        tmp_dir = Path(tempfile.mkdtemp(prefix="wary-secrets-"))
        done_path = tmp_dir / "exit.code"
        try:
            script_path = _write_posix_secrets_wrapper(tmp_dir, child_cmd, done_path)
            term_cmd = _find_linux_terminal_command(["/bin/sh", str(script_path)])
            if term_cmd is None:
                raise SystemExit(
                    f"No graphical terminal emulator detected for `--window`. Run `{manual_cmd}` directly in your local terminal."
                )
            try:
                proc = subprocess.Popen(term_cmd, stdin=None, stdout=None, stderr=None, close_fds=True)
            except OSError as exc:
                raise SystemExit(
                    f"Could not open a credential prompt window ({exc}). Run `{manual_cmd}` in your own local terminal."
                ) from None
            rc = _poll_sentinel_exit_code(done_path, manual_cmd=manual_cmd, proc=proc)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    if rc != 0:
        raise SystemExit(
            f"Credential prompt window exited with status {rc}. Run `{manual_cmd}` in your own local terminal to retry."
        )
    configured_vault = {k: bool(owner.vault_secret(k)) for k in target_keys}
    for key, ok in configured_vault.items():
        if ok:
            os.environ.pop(key, None)
    return {
        "launched_window": True,
        "requested_keys": list(target_keys),
        "configured_keys": configured_vault,
        "storage": "os_credential_vault",
        "vault": _os_vault_label(),
        "neo4j_password_configured": bool(owner.vault_secret("NEO4J_PASSWORD")),
    }


def _set_cpu_onnx_in_yaml(config_path: Path) -> bool:
    """Enable embedder.local.backend: onnx in config/wary.yaml without clobbering user settings."""
    if not config_path.is_file():
        return False
    import yaml

    text = config_path.read_bytes().decode("utf-8")
    try:
        parsed = yaml.safe_load(text) or {}
    except Exception:
        parsed = {}
    if isinstance(parsed, dict):
        emb = parsed.get("embedder")
        loc = emb.get("local") if isinstance(emb, dict) else None
        if isinstance(loc, dict) and str(loc.get("backend") or "").strip().lower() == "onnx":
            return False

    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    emb_idx = None
    emb_indent = 0
    for idx, line in enumerate(lines):
        stripped = line.lstrip()
        if stripped.startswith("embedder:") and not stripped.startswith("#"):
            emb_idx = idx
            emb_indent = len(line) - len(stripped)
            break
    if emb_idx is None:
        return False

    # Find the end of the `embedder:` section and the `local:` subsection inside it.
    emb_end = len(lines)
    local_idx = None
    local_indent = 0
    for idx in range(emb_idx + 1, len(lines)):
        line = lines[idx]
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(stripped)
        if indent <= emb_indent:
            emb_end = idx
            break
        if local_idx is None and stripped.startswith("local:"):
            local_idx = idx
            local_indent = indent

    if local_idx is None:
        return False

    direct_indent: int | None = None
    backend_idx: int | None = None
    comment_backend_idx: int | None = None
    comment_backend_indent: int | None = None
    for idx in range(local_idx + 1, emb_end):
        line = lines[idx]
        stripped = line.lstrip()
        if not stripped:
            continue
        indent = len(line) - len(stripped)
        if not stripped.startswith("#"):
            if indent <= local_indent:
                break
            if direct_indent is None:
                direct_indent = indent
            if indent == direct_indent and re.match(r"^backend\s*:", stripped):
                backend_idx = idx
                break
        elif indent > local_indent and re.match(r"^#\s*backend\s*:", stripped):
            if comment_backend_idx is None and (direct_indent is None or indent == direct_indent):
                comment_backend_idx = idx
                comment_backend_indent = indent

    eff_indent = (
        direct_indent
        if direct_indent is not None
        else (comment_backend_indent if comment_backend_indent is not None else local_indent + 2)
    )
    child_indent = " " * eff_indent

    if backend_idx is not None:
        lines[backend_idx] = f"{child_indent}backend: onnx"
    elif comment_backend_idx is not None and (direct_indent is None or comment_backend_indent == direct_indent):
        lines[comment_backend_idx] = f"{child_indent}backend: onnx"
    else:
        lines.insert(local_idx + 1, f"{child_indent}backend: onnx")

    updated = newline.join(lines) + (newline if text.endswith(("\n", "\r")) else "")
    try:
        verify = yaml.safe_load(updated)
    except yaml.YAMLError:
        return False
    if not (
        isinstance(verify, dict)
        and isinstance(verify.get("embedder"), dict)
        and isinstance(verify["embedder"].get("local"), dict)
        and str(verify["embedder"]["local"].get("backend") or "").strip().lower() == "onnx"
    ):
        return False
    config_path.write_text(updated, encoding="utf-8", newline="")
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


def collect_status(
    *,
    state_root: Path | None = None,
    kit_root: Path | None = None,
    probe_local: bool = False,
) -> dict[str, Any]:
    root = (state_root or default_state_root()).expanduser().resolve()
    detected_clients = detect_clients()
    gpu = detect_gpu()
    local_llm_runtime = (
        detect_local_llm_runtime()
        if probe_local or gpu.get("has_suitable_gpu") or owner.env("LOCAL_LLM_URL")
        else {"ready": False, "endpoints": [], "configured_url": None, "probed": False}
    )
    local_embedding_runtime = (
        detect_local_embedding_runtime()
        if probe_local or gpu.get("has_suitable_gpu") or owner.env("LOCAL_EMBEDDING_URL")
        else {"ready": False, "endpoints": [], "configured_url": None, "probed": False}
    )
    seat_auth = _probe_seat_auth(detected_clients)
    recommended_routes = recommend_routes(
        gpu,
        detected_clients,
        seat_auth=seat_auth,
        local_runtime_ready=local_llm_runtime["ready"],
        local_embedding_ready=local_embedding_runtime["ready"],
        local_llm_runtime=local_llm_runtime,
    )
    neo4j = discover_neo4j(state_root=root)
    dev_runtime_present = is_dev_runtime_root(root)
    screen_info = _inspect_screen_state(root)
    group_info = _inspect_group_state(root, explicit_state_root=(state_root is not None))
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
    config_warnings = inspect_config_warnings(state_root)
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
        **group_info,
        "models_dir": str(root / "models"),
        "cpu_onnx_nomic_ready": nomic_ready,
        "cpu_onnx_minilm_ready": minilm_ready,
        **({"seat_auth": seat_auth} if seat_auth else {}),
        **({"local_onnx_smoke": onnx_smoke} if onnx_smoke is not None else {}),
        **({"config_warnings": config_warnings} if config_warnings else {}),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="wary setup",
        description="Cross-platform Wary Engine host discovery, state initialization, skill linking, CPU ONNX fallback, and MCP trust setup.",
    )
    parser.add_argument("--status", action="store_true", help="Inspect OS, GPU, Neo4j, detected clients, and state root (read-only)")
    parser.add_argument("--probe-local", action="store_true", help="Probe loopback local LLM/embedding servers (:18082, Ollama :11434, LM Studio :1234, llama-server :8080) even without a detected GPU")
    parser.add_argument("--init", action="store_true", help="Initialize private state directory, config/wary.yaml, .env, data/screen.txt, durable kit/, and CLI PATH shim")
    parser.add_argument("--authorize-group", nargs="?", const="", default=None, metavar="GROUP", help="Authorize a durable group (default: configured group_id, e.g. wary-memory) in data/state/destinations.json")
    parser.add_argument("--approval-words", default=None, help="Optional explicit owner approval words recorded with --authorize-group")
    parser.add_argument("--no-path", action="store_true", help="Skip registering `<state_root>/bin` on user PATH during --init")
    parser.add_argument("--screen", action="store_true", help="Optional local terminal fallback to review/add confidential screening rules in data/screen.txt")
    parser.add_argument("--secrets", action="store_true", help="Save Neo4j/API credentials into Windows Credential Manager / OS Keychain (never .env)")
    parser.add_argument("--window", action="store_true", help="Open a dedicated local terminal window for --secrets so you can paste or type once and close")
    parser.add_argument("--key", action="append", dest="secret_keys", default=None, help="Secret env-var name(s) to store with --secrets (repeatable, e.g. --key NEO4J_PASSWORD)")
    parser.add_argument("--auto-close", action="store_true", help=argparse.SUPPRESS)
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
    if args.window and not args.secrets:
        parser.error("--window requires --secrets.")
    if args.secret_keys and not args.secrets:
        parser.error("--key requires --secrets.")
    if args.approval_words is not None and args.authorize_group is None:
        parser.error("--approval-words requires --authorize-group.")

    explicit_state_root = args.state_root is not None
    state_root = (args.state_root or default_state_root()).expanduser().resolve()
    kit_root = _find_kit_root(args.kit_root, state_root=state_root)
    any_action = any((
        args.init, args.authorize_group is not None, args.screen, args.secrets, args.install_skills,
        args.neo4j_home is not None, args.download_cpu_onnx, args.connect, args.trust_mcp,
    ))

    if args.status or not any_action:
        report = collect_status(state_root=args.state_root, kit_root=kit_root, probe_local=args.probe_local)
        if args.json:
            print(json.dumps(report, indent=2, ensure_ascii=False))
        else:
            print(f"Wary setup status ({report['platform']}, Python {report['python']})")
            print(f"  state_root:       {report['state_root']}")
            print(f"  detected_clients: {', '.join(report['detected_clients']) or 'none'} (auto={report['auto_selected_client'] or 'prompt'})")
            print(f"  gpu:              {', '.join(report['gpu']['gpus']) or 'none'} -> {report['gpu']['recommendation']}")
            llm_rt = report.get("local_llm_runtime")
            if isinstance(llm_rt, dict) and llm_rt.get("probed"):
                servers = llm_rt.get("discovered_servers") or []
                if servers:
                    formatted: list[str] = []
                    for srv in servers:
                        kind = srv.get("kind") or "local"
                        api_base = srv.get("api_base") or srv.get("url") or ""
                        status = str(srv.get("status") or "ready")
                        status_tag = f" ({status})" if status != "ready" else ""
                        chat_models = [str(m) for m in (srv.get("chat_models") or []) if m]
                        embed_models = [str(m) for m in (srv.get("embedding_models") or []) if m]
                        models = chat_models or [str(m) for m in (srv.get("models") or []) if m]
                        if status == "embedding_only" and embed_models:
                            shown = ", ".join(embed_models[:4])
                            if len(embed_models) > 4:
                                shown += f" (+{len(embed_models) - 4} more)"
                            formatted.append(f"{kind} {api_base}{status_tag} [embed: {shown}]")
                        elif models:
                            shown = ", ".join(models[:4])
                            if len(models) > 4:
                                shown += f" (+{len(models) - 4} more)"
                            formatted.append(f"{kind} {api_base}{status_tag} [models: {shown}]")
                        else:
                            formatted.append(f"{kind} {api_base}{status_tag}")
                    print(f"  local_llm:        {'; '.join(formatted)}")
                elif llm_rt.get("endpoints"):
                    print(f"  local_llm:        {', '.join(llm_rt['endpoints'])}")
                else:
                    print("  local_llm:        none responding (:18082, :11434, :1234, :8080)")
            rec = report["recommended_routes"]
            print(
                f"  routes:           {rec['profile']} "
                f"(extract={rec['extraction']['provider']}/{rec['extraction']['model']}, "
                f"judge={rec['selector']['provider']}/{rec['selector']['model']}, "
                f"embedder={rec['embedder_backend']})"
            )
            print(f"  neo4j:            bolt_ports={report['neo4j']['running_bolt_ports']} homes={report['neo4j']['neo4j_homes']} java={report['neo4j']['java_found']}")
            print(f"  screening:        policy={report['screen_policy']} configured={report['screen_configured']} rules={report['screen_rules_count']} ({report['screen_path']})")
            if report.get("durable_group_error"):
                grp_state = f"error ({report['durable_group_error']})"
            elif report.get("durable_group_authorized"):
                grp_state = "authorized"
            else:
                grp_state = "unapproved (run `wary setup --authorize-group`)"
            print(f"  group:            {report.get('configured_group', owner.DEFAULT_GROUP)} ({grp_state})")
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
            for warning in report.get("config_warnings") or []:
                msg = warning.get("message") if isinstance(warning, dict) else str(warning)
                if msg:
                    print(f"  warning:          {msg}")
        return 0

    assert_not_dev_runtime(state_root)
    summary: dict[str, Any] = {"state_root": str(state_root)}

    if args.init:
        detected = detect_clients()
        seat_auth = _probe_seat_auth(detected)
        gpu = detect_gpu()
        local_llm_runtime = (
            detect_local_llm_runtime()
            if args.probe_local or gpu.get("has_suitable_gpu") or owner.env("LOCAL_LLM_URL")
            else {"ready": False, "endpoints": [], "configured_url": None, "probed": False}
        )
        local_embedding_runtime = (
            detect_local_embedding_runtime()
            if args.probe_local or gpu.get("has_suitable_gpu") or owner.env("LOCAL_EMBEDDING_URL")
            else {"ready": False, "endpoints": [], "configured_url": None, "probed": False}
        )
        rec_routes = recommend_routes(
            gpu,
            detected,
            seat_auth=seat_auth,
            local_runtime_ready=local_llm_runtime["ready"],
            local_embedding_ready=local_embedding_runtime["ready"],
            local_llm_runtime=local_llm_runtime,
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
            summary["secrets_interactive"] = configure_secrets_interactive(state_root=state_root)

    if args.screen:
        summary["screen_interactive"] = configure_screen_interactive(_effective_screen_path(state_root))

    if args.init or args.screen:
        summary.update(_inspect_screen_state(state_root))

    if args.authorize_group is not None:
        from wary.graph import records

        honor_explicit = not explicit_state_root
        target_group = args.authorize_group.strip()
        if not target_group:
            target_group = _resolve_configured_group(state_root, explicit_state_root=explicit_state_root)
        try:
            auth_res = records.authorize_durable_group(
                target_group,
                state_root=state_root,
                honor_explicit_config=honor_explicit,
                words=args.approval_words,
            )
        except records.ProjectionRefused as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        summary["authorized_group"] = auth_res
        summary.update(_inspect_group_state(state_root, explicit_state_root=explicit_state_root))
    elif args.init:
        summary.update(_inspect_group_state(state_root, explicit_state_root=explicit_state_root))

    if args.secrets:
        if args.window:
            summary["secrets_interactive"] = launch_secrets_window(state_root, keys=args.secret_keys)
        else:
            summary["secrets_interactive"] = configure_secrets_interactive(
                keys=args.secret_keys,
                state_root=state_root,
                auto_close=args.auto_close,
            )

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

    if args.init or args.install_skills or args.connect or args.trust_mcp:
        config_warnings = inspect_config_warnings(args.state_root)
        if config_warnings:
            summary["config_warnings"] = config_warnings

    path_reg = summary.get("path_registration") if isinstance(summary.get("path_registration"), dict) else None
    path_error = path_reg.get("error") if path_reg else None

    if args.json:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    else:
        print(f"Wary setup state root: {summary['state_root']}")
        if summary.get("cli_shim"):
            print(f"  cli_shim: {summary['cli_shim']}")
        if isinstance(summary.get("authorized_group"), dict):
            ag = summary["authorized_group"]
            print(f"  group:    {ag['group']} ({ag['status']} in {ag['destinations_path']})")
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
        if summary.get("cpu_onnx_models"):
            model_names = ", ".join(sorted(summary["cpu_onnx_models"]))
            yaml_note = "enabled in config/wary.yaml" if summary.get("yaml_backend_onnx_set") else (
                "config/wary.yaml unchanged (already onnx or run `wary setup --init` first)"
            )
            print(f"  onnx:     ready ({model_names}); {yaml_note}")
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
        sec_info = summary.get("secrets_interactive")
        if isinstance(sec_info, dict):
            cfg_keys = sec_info.get("configured_keys") or {}
            status_pairs = ", ".join(f"{k}={'set' if v else 'unset'}" for k, v in cfg_keys.items())
            vault_name = sec_info.get("vault") or sec_info.get("storage") or "os_credential_vault"
            print(f"  secrets:  {vault_name} ({status_pairs or 'unchanged'})")
        for warning in summary.get("config_warnings") or []:
            msg = warning.get("message") if isinstance(warning, dict) else str(warning)
            if msg:
                print(f"  warning:  {msg}")

    if path_error:
        detail = path_reg.get("action_required") or f"Failed to register {path_reg.get('bin_dir')} on user PATH ({path_error})."
        print(f"ERROR: {detail}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
