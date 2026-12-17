"""Config-driven shared-gateway and resident hook-lane detection.

Supports any loopback slot-scheduling gateway declared in `config/wary.yaml`
(`admission.mode: gateway` / `gateway_url`) or via `WARY_SHARED_GATEWAY_URL`,
plus opt-in local `:18083` gateway routing via `WARY_SHARED_GATEWAY=1` or
`<WARY_STATE_ROOT>/config/shared-gateway.enabled`.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

SHARED_PORT = 18083
SHARED_BASE = f"http://127.0.0.1:{SHARED_PORT}"
SHARED_ROUTES = (
    SHARED_BASE,
    f"{SHARED_BASE}/v1",
    f"{SHARED_BASE}/background/v1",
)


def _origin(url) -> tuple[str, str, int] | None:
    text = str(url or "").strip()
    if not text:
        return None
    parsed = urlsplit(text)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    host = "127.0.0.1" if parsed.hostname == "localhost" else parsed.hostname
    default_port = 443 if parsed.scheme == "https" else 80
    return (parsed.scheme, host, parsed.port or default_port)


def _legacy_sentinel_present() -> bool:
    from wary.intake import owner

    state = os.getenv("WARY_STATE_ROOT")
    base = Path(state) if state else owner.ROOT
    for rel in ("config/shared-gateway.enabled",):
        try:
            if (base / rel).is_file():
                return True
        except OSError:
            continue
    return False


def _shared_opt_in_env() -> str | None:
    return os.getenv("WARY_SHARED_GATEWAY")


def configured_gateways() -> tuple[str, ...]:
    """Return active gateway base URLs from config/env plus local `:18083` when opted in."""
    from wary.intake import owner

    bases: list[str] = list(owner.configured_gateway_bases())
    setting = _shared_opt_in_env()
    if setting == "1" or (setting is None and _legacy_sentinel_present()):
        if SHARED_BASE not in bases:
            bases.append(SHARED_BASE)
    return tuple(bases)


def shared_enabled() -> bool:
    setting = _shared_opt_in_env()
    if setting == "0":
        # Explicit opt-out disables legacy :18083 sentinel; config-declared gateways still apply if set.
        from wary.intake import owner
        return bool(owner.configured_gateway_bases())
    if setting == "1":
        return True
    return bool(configured_gateways())


def _matching_gateway_base(url) -> str | None:
    if not url:
        return None
    target_origin = _origin(url)
    if target_origin is None:
        return None
    text = str(url).rstrip("/")
    parsed = urlsplit(text)
    path = parsed.path.rstrip("/")
    valid_path = path in ("", "/v1", "/background/v1") or path.startswith(("/v1/", "/background/v1/"))
    if not valid_path:
        return None
    for base in configured_gateways():
        if _origin(base) == target_origin:
            return base
    return None


def shared_route(url) -> bool:
    if not shared_enabled() or not url:
        return False
    return _matching_gateway_base(url) is not None


def hook_route(url) -> bool:
    """True when `url` targets the configured resident hook loopback server (not a shared gateway)."""
    if not url or shared_route(url):
        return False
    target = _origin(url)
    if target is None:
        return False
    from wary.intake import owner

    gateway_origins = {_origin(b) for b in configured_gateways()}
    gateway_origins.add(("http", "127.0.0.1", SHARED_PORT))

    candidates: set[tuple[str, str, int]] = set()
    default_origin = _origin(owner.DEFAULT_LOCAL_LLM_URL)
    if default_origin is not None:
        candidates.add(default_origin)
    try:
        cfg_url = owner.provider_config(owner._local_provider_name()).get("api_url")
        cfg_origin = _origin(cfg_url)
        if cfg_origin is not None and cfg_origin not in gateway_origins:
            candidates.add(cfg_origin)
    except Exception:
        pass
    try:
        # Also recognize an explicitly configured selector model's provider URL,
        # without absorbing ephemeral WARY_LOCAL_LLM_URL batch server overrides.
        sel_model = owner.role_model("selector", "SELECTOR_MODEL", provider="local")
        sel_url = owner.provider_config(owner._local_provider_name(sel_model)).get("api_url")
        sel_origin = _origin(sel_url)
        if sel_origin is not None and sel_origin not in gateway_origins:
            candidates.add(sel_origin)
    except Exception:
        pass
    return target in candidates


def shared_health(url: str | None = None, *, timeout: float = 0.5) -> dict | None:
    """Probe a loopback shared gateway `/health` endpoint without proxies."""
    base = _matching_gateway_base(url) if url else None
    if base is None:
        gateways = configured_gateways()
        base = gateways[0] if gateways else SHARED_BASE
    req = Request(f"{base}/health", method="GET")
    try:
        with build_opener(ProxyHandler({})).open(req, timeout=timeout) as response:
            data = json.load(response)
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def shared_background_workers(url, *, override_env: str | None = None, timeout: float = 0.5) -> int:
    """Return safe background worker concurrency for `url` (1 for private/exclusive endpoints)."""
    if not shared_route(url):
        return 1
    if override_env:
        raw = (os.getenv(override_env) or "").strip()
        if raw:
            try:
                return max(1, min(4, int(raw)))
            except ValueError:
                pass
    from wary.intake import owner

    adm = owner.endpoint_admission(url)
    health = shared_health(url=url, timeout=timeout) or {}
    max_bg = health.get("max_background")
    if isinstance(max_bg, int) and max_bg >= 1:
        return max(1, min(4, max_bg))
    slots = health.get("slots")
    if isinstance(slots, int) and slots >= 2:
        return max(1, min(4, slots - 1))
    if isinstance(adm.get("max_background"), int) and adm["max_background"] >= 1:
        return max(1, min(4, adm["max_background"]))
    if isinstance(adm.get("slots"), int) and adm["slots"] >= 2:
        return max(1, min(4, adm["slots"] - 1))
    return 1
