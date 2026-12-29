"""Provider-agnostic autonomous CLI for exporting ChatGPT, Claude, Gemini, Muse, and Antigravity Remote conversations.

Works identically from any AI agent harness (Antigravity, Codex, Claude Code,
Cursor, Gemini CLI), terminal, or Windows Task Scheduler / cron. Talks over
authenticated loopback HTTP to the local Native Messaging bridge hosted by the
user's real signed-in Chrome, Edge, or Brave browser — never touching cookies/tokens
and never triggering browser Save As dialogs.

Commands:
  python cli.py status [--site chatgpt|claude|gemini|muse|antigravity|all] [--include-muse] [--include-antigravity]
  python cli.py list --site chatgpt|claude|gemini|muse|antigravity [--updated-since <ISO> | --state-file <path>]
  python cli.py export --url <url> [--url ...] --dest <dir> [--dry-run]
  python cli.py bulk --site chatgpt|claude|gemini|muse|antigravity|all [--include-muse] [--include-antigravity] --dest <export_root> [--incremental --state-file <path>]
  python cli.py stop

Note: `--site all` covers default background-safe sites (`chatgpt`, `claude`, `gemini`) so
unattended runs never exit 4 when optional sites (`muse.ai` or `antigravity.google.com`) are
unused or closed. Pass `--site antigravity` (or `--site all --include-antigravity`) for cloud
Antigravity Remote runs, and `--site muse` (or `--site all --include-muse`) when a visible
signed-in `muse.ai` tab is open.

Exit codes:
  0  Success
  1  Export, validation, or finalization error
  2  CLI argument error
  3  No live browser bridge connected
  4  Target site not signed in (user must sign in in Chrome, Edge, or Brave)
  5  Stopped early by HTTP 429 rate limit (partial output preserved; safe to resume)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

TOOL_DIR = Path(__file__).resolve().parent
VALIDATE_PY = TOOL_DIR / "validate.py"
FINALIZE_PY = TOOL_DIR / "finalize.py"

CHATGPT_URL_RE = re.compile(r"https?://(?:www\.)?(?:chatgpt\.com|chat\.openai\.com)/(?:g/[^/]+/)?c/([0-9a-fA-F-]+)")
CLAUDE_URL_RE = re.compile(r"https?://(?:www\.)?claude\.ai/chat/([0-9a-fA-F-]+)")
GEMINI_URL_RE = re.compile(r"https?://gemini\.google\.com/(?:u/\d+/)?(?:app|gem/[^/]+)/([0-9a-zA-Z_-]+)")
MUSE_URL_RE = re.compile(r"https?://(?:www\.)?muse\.ai/thread/([0-9a-fA-F-]{36})")
ANTIGRAVITY_URL_RE = re.compile(r"https?://antigravity\.google\.com/(?:u/\d+/)?remote/(?:c/)?([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})")

BACKGROUND_SITES = ("chatgpt", "claude", "gemini")
ALL_SITES = ("chatgpt", "claude", "gemini", "muse", "antigravity")

DEFAULT_PACE = {
    "chatgpt": {"gap": 10000, "floor": 10000, "jitter": 5000, "slowOn429": True},
    "claude": {"gap": 1000, "floor": 1000, "jitter": 500, "slowOn429": True},
    "gemini": {"gap": 2500, "floor": 2500, "jitter": 1000, "slowOn429": True},
    # Muse: one gateway socket to the account's own VM; a short gap is gentle enough (15 sessions in ~12s observed).
    "muse": {"gap": 1500, "floor": 1500, "jitter": 500, "slowOn429": True},
    "antigravity": {"gap": 1500, "floor": 1500, "jitter": 500, "slowOn429": True},
}


def default_state_dir() -> Path:
    env_dir = (os.environ.get("WARY_CHAT_EXPORT_STATE_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "wary-chat-export"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "wary-chat-export"
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else (Path.home() / ".local" / "share")
    return base / "wary-chat-export"


def kebab(text: str | None) -> str:
    norm = unicodedata.normalize("NFKD", text or "untitled").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", norm).strip("-")[:60]
    return slug or "untitled"


def parse_chat_url(url: str) -> tuple[str, str]:
    m = CHATGPT_URL_RE.search(url)
    if m:
        return "chatgpt", m.group(1)
    m = CLAUDE_URL_RE.search(url)
    if m:
        return "claude", m.group(1)
    m = GEMINI_URL_RE.search(url)
    if m:
        return "gemini", m.group(1).removeprefix("c_")
    m = MUSE_URL_RE.search(url)
    if m:
        return "muse", m.group(1).lower()
    m = ANTIGRAVITY_URL_RE.search(url)
    if m:
        return "antigravity", m.group(1).lower()
    raise ValueError(f"unrecognized chat URL (expected chatgpt.com/c/<id>, claude.ai/chat/<id>, gemini.google.com/app/<id>, muse.ai/thread/<id>, or antigravity.google.com/remote/<uuid>): {url}")


class BridgeClient:
    def __init__(self, host: str, port: int, token: str, info: dict[str, Any], *, incognito: bool = False) -> None:
        self.base_url = f"http://{host}:{port}"
        self.token = token
        self.info = info
        self.incognito = incognito
        self._context_checked = False

    def _req(self, method: str, path: str, body: dict[str, Any] | None = None, *, timeout: float = 120.0) -> dict[str, Any]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Authorization": f"Bearer {self.token}"}
        if data is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw)
                msg = payload.get("error") or raw
            except Exception:
                msg = raw
            raise RuntimeError(f"bridge HTTP {exc.code}: {msg}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"bridge unreachable ({self.base_url}): {exc.reason}") from exc

    def health(self) -> dict[str, Any]:
        return self._req("GET", "/health", timeout=5.0)

    def rpc(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 180.0) -> dict[str, Any]:
        if method in {"check_auth", "list", "export_items", "bulk_start"} and (not self._context_checked or (params or {}).get("open_chat")):
            capability = self._req("POST", "/rpc", {"method": "ping", "params": {}, "timeout": 10}, timeout=15)["result"]
            if capability.get("browser_context_selection") is not True:
                raise RuntimeError("Reload Wary Chat Export Bridge in the browser before exporting: account selection requires the updated extension.")
            if (params or {}).get("open_chat") and capability.get("conversation_page_open") is not True:
                raise RuntimeError("Reload Wary Chat Export Bridge: opening conversation pages requires the updated extension.")
            self._context_checked = True
        scoped_params = {**(params or {}), "incognito": self.incognito}
        return self._req("POST", "/rpc", {"method": method, "params": scoped_params, "timeout": timeout}, timeout=timeout + 15.0)

    def job(self, job_id: str) -> dict[str, Any]:
        return self._req("GET", f"/job/{job_id}", timeout=10.0)["job"]


def discover_bridges(state_dir: Path, browser_filter: str = "auto", *, incognito: bool = False) -> list[BridgeClient]:
    bridges_dir = state_dir / "bridges"
    if not bridges_dir.is_dir():
        return []
    clients: list[BridgeClient] = []
    for path in sorted(bridges_dir.glob("bridge-*.json")):
        try:
            desc = json.loads(path.read_text(encoding="utf-8"))
            client = BridgeClient(desc.get("host", "127.0.0.1"), int(desc["port"]), str(desc["token"]), desc, incognito=incognito)
            health = client.health()
            if not health.get("connected"):
                continue
            client.info.update(health)
            if browser_filter != "auto" and str(client.info.get("browser", "")).lower() != browser_filter.lower():
                continue
            clients.append(client)
        except Exception:
            # Prune stale bridge descriptors left behind by abruptly killed browser processes.
            try:
                pid = int(json.loads(path.read_text(encoding="utf-8")).get("pid", 0))
                if pid > 0 and not _pid_alive(pid):
                    path.unlink(missing_ok=True)
            except Exception:
                pass
    return clients


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            return exit_code.value == 259  # STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def pick_bridge(state_dir: Path, browser: str, site: str | None = None, *, incognito: bool = False) -> BridgeClient:
    bridges = discover_bridges(state_dir, browser, incognito=incognito)
    if not bridges:
        print(
            "ERROR: No live Wary Chat Export Bridge connected.\n"
            "Ensure Chrome, Edge, or Brave is open with the Wary Chat Export Bridge extension loaded.\n"
            f"Run: python \"{TOOL_DIR / 'install_bridge.py'}\" status",
            file=sys.stderr,
        )
        raise SystemExit(3)
    if len(bridges) == 1 or site is None:
        return bridges[0]
    # Prefer a bridge that already has a signed-in session for the target site.
    for b in bridges:
        try:
            res = b.rpc("check_auth", {"site": site, "open_if_missing": False}, timeout=20.0)["result"]
            if res.get("signed_in"):
                return b
        except Exception:
            pass
    return bridges[0]


def collect_existing_id_prefixes(export_root: Path, site: str | None = None) -> list[str]:
    """Scan _incoming and sorted site/project dirs for already-exported 8-char conversation ID prefixes."""
    prefixes: set[str] = set()
    candidates: list[Path] = []
    incoming = export_root / "_incoming"
    if incoming.is_dir():
        candidates.extend(incoming.glob("*.json"))
    site_dirs = [export_root / site] if site else [export_root / s for s in ALL_SITES]
    for sdir in site_dirs:
        if sdir.is_dir():
            candidates.extend(sdir.glob("*/*.json"))
    for p in candidates:
        if "__" in p.name or p.name.startswith("_listing-"):
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            conv = data.get("conversation") or {}
            if site and str(conv.get("source", "")).lower() != site:
                continue
            cid = conv.get("id")
            if isinstance(cid, str) and len(cid) >= 8:
                prefixes.add(cid[:8])
        except Exception:
            pass
    return sorted(prefixes)


def diff_listings(prev_path: Path, curr_path: Path) -> dict[str, Any]:
    """Report IDs absent from a later complete listing of the same site."""
    prev = json.loads(prev_path.read_text(encoding="utf-8"))
    curr = json.loads(curr_path.read_text(encoding="utf-8"))
    files = {"prev_file": str(prev_path), "curr_file": str(curr_path)}
    for label, listing in (("previous", prev), ("current", curr)):
        if not isinstance(listing, dict) or listing.get("complete") is not True or listing.get("issues") != []:
            return {**files, "comparable": False, "reason": f"{label} listing has unverified coverage", "vanished": []}
        chats = listing.get("chats")
        if not isinstance(chats, list) or any(not isinstance(c, dict) or not isinstance(c.get("id"), str)
                                              or not c["id"] for c in chats):
            return {**files, "comparable": False, "reason": f"{label} listing lacks valid chat IDs", "vanished": []}
    if prev.get("site") not in ALL_SITES or curr.get("site") != prev["site"]:
        return {**files, "comparable": False, "reason": "listings must identify the same site", "vanished": []}
    curr_ids = {c["id"] for c in curr["chats"]}
    vanished = [
        {"id": c["id"], "name": c.get("name"), "updated": c.get("updated")}
        for c in prev["chats"] if c["id"] not in curr_ids
    ]
    return {
        "comparable": True,
        **files,
        "prev_count": len(prev["chats"]),
        "curr_count": len(curr["chats"]),
        "vanished_count": len(vanished),
        "vanished": vanished,
    }


def find_previous_listing(
    runs_dir: Path,
    site: str,
    exclude: Path | None = None,
    *,
    exclude_dir: Path | None = None,
) -> Path | None:
    if not runs_dir.is_dir():
        return None
    exclude_res = exclude.resolve() if exclude else None
    exclude_dir_res = exclude_dir.resolve() if exclude_dir else None
    seen: set[Path] = set()
    matches: list[Path] = []
    for pattern in (f"*/_listing-{site}-*.json", f"*/_incoming/_listing-{site}-*.json"):
        for p in runs_dir.glob(pattern):
            try:
                res = p.resolve()
            except OSError:
                continue
            if res in seen:
                continue
            if exclude_res is not None and res == exclude_res:
                continue
            if exclude_dir_res is not None and (res == exclude_dir_res or res.is_relative_to(exclude_dir_res)):
                continue
            seen.add(res)
            matches.append(p)
    if not matches:
        return None
    matches.sort(key=lambda x: x.stat().st_mtime, reverse=True)
    return matches[0]


def run_validator(target: Path) -> tuple[int, str]:
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(VALIDATE_PY), str(target)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def run_finalize(export_root: Path, inventory_path: Path) -> tuple[int, str]:
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(FINALIZE_PY), str(export_root), str(inventory_path), str(VALIDATE_PY)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def _parse_iso_utc(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_cutoff(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        try:
            return _parse_iso_utc(value).isoformat().replace("+00:00", "Z")
        except (ValueError, OverflowError):
            pass
    raise ValueError("updated-since cutoff must be a valid ISO timestamp")


def _read_cutoff_state(path: Path) -> dict[str, Any]:
    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state, dict):
        raise ValueError("incremental state must be a JSON object")
    return state


def _site_updated_since(state_obj: dict[str, Any], site: str) -> str | None:
    per_site = state_obj.get("sites")
    if (isinstance(per_site, dict) and isinstance(per_site.get(site), dict)
            and per_site[site].get("user_id")):
        return per_site[site].get("next_updated_since")
    # A site-only watermark does not establish which account was exported.
    # Reconcile once without a cutoff, then retain only account-bound watermarks.
    return None


def cmd_status(args: argparse.Namespace) -> int:
    state_dir = Path(args.state_dir).resolve() if args.state_dir else default_state_dir()
    bridges = discover_bridges(state_dir, args.browser, incognito=args.incognito)
    if not bridges:
        payload = {"ok": False, "error": "no live bridge connected", "bridges": []}
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print("NO BRIDGE CONNECTED. Open Chrome, Edge, or Brave with the Wary Chat Export Bridge extension loaded.")
        return 3

    if args.site == "all":
        sites = list(BACKGROUND_SITES)
        if getattr(args, "include_muse", False):
            sites.append("muse")
        if getattr(args, "include_antigravity", False):
            sites.append("antigravity")
    else:
        sites = [args.site]
    results = []
    all_signed_in = True
    for b in bridges:
        ping = b.rpc("ping", {}, timeout=15.0)["result"]
        auth_map = {}
        for s in sites:
            try:
                auth = b.rpc("check_auth", {"site": s, "open_if_missing": not args.no_open}, timeout=45.0)["result"]
            except RuntimeError as exc:
                auth = {"site": s, "signed_in": False, "status": None, "error": str(exc)}
            auth_map[s] = auth
            if not auth.get("signed_in"):
                all_signed_in = False
        results.append({
            "browser": b.info.get("browser"),
            "pid": b.info.get("pid"),
            "extension_id": ping.get("extension_id"),
            "version": ping.get("version"),
            "incognito_allowed": ping.get("incognito_allowed"),
            "open_tabs": ping.get("open_tabs"),
            "active_jobs": ping.get("active_jobs"),
            "auth": auth_map,
        })

    if args.json:
        print(json.dumps({"ok": all_signed_in, "bridges": results}, indent=2))
    else:
        for r in results:
            inc = r.get("incognito_allowed")
            inc_tag = f", incognito={'allowed' if inc else 'disabled'}" if isinstance(inc, bool) else ""
            print(f"Bridge: {r['browser']} (pid={r['pid']}, ext={r['extension_id']}, v{r['version']}{inc_tag})")
            for s, a in r["auth"].items():
                if a.get("signed_in"):
                    state = f"SIGNED IN (user_id={a.get('user_id')})"
                elif a.get("error"):
                    state = f"UNAVAILABLE ({a.get('error')})"
                else:
                    state = f"SIGNED OUT (HTTP {a.get('status')})"
                print(f"  {s:8s}: {state}")
    return 0 if all_signed_in else 4


def cmd_list(args: argparse.Namespace) -> int:
    try:
        cutoff = args.updated_since
        if cutoff is None and args.state_file:
            cutoff = _site_updated_since(_read_cutoff_state(Path(args.state_file)), args.site)
        updated_since = _normalize_cutoff(cutoff)
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    state_dir = Path(args.state_dir).resolve() if args.state_dir else default_state_dir()
    bridge = pick_bridge(state_dir, args.browser, args.site, incognito=args.incognito)
    skip = collect_existing_id_prefixes(Path(args.skip_dir), args.site) if args.skip_dir else []
    params: dict[str, Any] = {
        "site": args.site,
        "skip": skip,
        "updated_since": updated_since,
        "save_listing": bool(args.save_to),
        "listing_name": args.listing_name,
    }
    if args.save_to:
        dest = Path(args.save_to).resolve()
        dest.mkdir(parents=True, exist_ok=True)
        params["dest_dir"] = str(dest)
        params["job_id"] = uuid.uuid4().hex

    res = bridge.rpc("list", params, timeout=180.0)["result"]
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        r = res["result"]
        print(
            f"{r.get('site')}: found={r.get('found')} to_export={r.get('to_export')} "
            f"unchanged={r.get('unchanged')} skipped={r.get('skipped')} "
            f"complete={r.get('complete')} listed_at={r.get('listed_at')}"
        )
        if r.get("issues"):
            print("ISSUES:", json.dumps(r["issues"]))
    return 0 if res.get("result", {}).get("complete") else 1


def cmd_export(args: argparse.Namespace) -> int:
    state_dir = Path(args.state_dir).resolve() if args.state_dir else default_state_dir()
    grouped: dict[str, list[dict[str, Any]]] = {}

    for url in args.url or []:
        site, cid = parse_chat_url(url)
        grouped.setdefault(site, []).append({"id": cid, "name": None, "relation": args.relation})
    for cid in args.id or []:
        if not args.site:
            print("ERROR: --site is required when using --id", file=sys.stderr)
            return 2
        grouped.setdefault(args.site, []).append({"id": cid, "name": None, "relation": args.relation})

    if not grouped:
        print("ERROR: supply at least one --url or --id", file=sys.stderr)
        return 2

    if args.open_chat and (sum(len(v) for v in grouped.values()) != 1 or set(grouped) != {"chatgpt"}):
        print("ERROR: --open-chat requires exactly one ChatGPT conversation", file=sys.stderr)
        return 2

    if args.name:
        total = sum(len(v) for v in grouped.values())
        if total != 1:
            print("ERROR: --name can only be used when exporting a single chat", file=sys.stderr)
            return 2
        for items in grouped.values():
            items[0]["name"] = args.name

    dest = Path(args.dest).resolve()
    if not args.dry_run:
        dest.mkdir(parents=True, exist_ok=True)

    all_rows: list[dict[str, Any]] = []
    any_error = False

    for site, items in grouped.items():
        bridge = pick_bridge(state_dir, args.browser, site, incognito=args.incognito)
        auth = bridge.rpc("check_auth", {"site": site}, timeout=45.0)["result"]
        if not auth.get("signed_in"):
            print(f"ERROR: Not signed in to {site} in {bridge.info.get('browser')}. Sign in and retry.", file=sys.stderr)
            return 4

        # Resolve real chat titles first if any item has no explicit name.
        if any(not it["name"] for it in items):
            dry = bridge.rpc(
                "export_items",
                {"site": site, "items": [{**it, "name": it["name"] or f"{site}-{it['id'][:8]}"} for it in items], "dry_run": True, "open_chat": args.open_chat, "expected_user_id": auth.get("user_id")},
                timeout=120.0,
            )["result"]["rows"]
            by_id = {r.get("id"): r for r in dry if r.get("id")}
            for it in items:
                if not it["name"]:
                    title = by_id.get(it["id"], {}).get("title")
                    prefix = {"chatgpt": "chatgpt-", "gemini": "gemini-", "muse": "muse-", "antigravity": "antigravity-"}.get(site, "")
                    it["name"] = f"{prefix}{kebab(title)}-{it['id'][:8]}"
            if args.dry_run:
                all_rows.extend(dry)
                for row in dry:
                    if row.get("error"):
                        any_error = True
                continue

        job_id = uuid.uuid4().hex
        params: dict[str, Any] = {
            "site": site,
            "items": items,
            "dry_run": args.dry_run,
            "open_chat": args.open_chat,
            "expected_user_id": auth.get("user_id"),
            "job_id": job_id,
        }
        if not args.dry_run:
            params["dest_dir"] = str(dest)
        res = bridge.rpc("export_items", params, timeout=max(180.0, len(items) * 60.0))["result"]
        rows = res.get("rows", [])
        all_rows.extend(rows)
        for row in rows:
            if row.get("error"):
                any_error = True

    validation = None
    if not args.dry_run and not args.no_validate and not any_error:
        rc, out = run_validator(dest)
        validation = {"ok": rc == 0, "output": out}
        if rc != 0:
            any_error = True

    if args.json:
        print(json.dumps({"ok": not any_error, "dry_run": args.dry_run, "dest": str(dest), "rows": all_rows, "validation": validation}, indent=2))
    else:
        for r in all_rows:
            if r.get("error"):
                print(f"FAIL {r.get('id')}: {r['error']}")
            else:
                print(f"OK   {r.get('file')}: {r.get('title')} | {r.get('messages')} msgs | {len(r.get('artifacts', []))} artifacts")
                for u in r.get("upload_errors") or []:
                    print(f"WARN   {u}")
        if validation:
            print("\nValidation:")
            print(validation["output"])
    return 1 if any_error else 0


def bind_account_checkpoint(path: Path, site: str, user_id: str) -> None:
    """Bind even an interrupted initial pull without moving its time cutoff."""
    state = _read_cutoff_state(path) if path.is_file() else {}
    entry = state.setdefault("sites", {}).setdefault(site, {})
    if entry.get("user_id") and entry["user_id"] != user_id:
        raise ValueError("Account differs from this checkpoint; export refused.")
    if entry.get("user_id") == user_id:
        return
    legacy_cutoff = entry.pop("next_updated_since", None)
    if legacy_cutoff is None and site in ("chatgpt", "claude"):
        legacy_cutoff = state.get("next_updated_since")
    if legacy_cutoff is not None:
        entry["legacy_next_updated_since"] = legacy_cutoff
    entry["user_id"] = user_id
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        pending.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


def _run_bulk_for_site(
    bridge: BridgeClient,
    site: str,
    export_root: Path,
    *,
    updated_since: str | None,
    skip: list[str],
    pace: dict[str, Any],
    max_chats: int | None,
    expected_user_id: str | None,
    checkpoint_path: Path | None,
    listing_name: str | None,
    poll_interval: float,
    quiet: bool,
) -> dict[str, Any]:
    auth = bridge.rpc("check_auth", {"site": site}, timeout=45.0)["result"]
    if not auth.get("signed_in"):
        return {"site": site, "signed_in": False, "auth": auth}

    user_id = auth.get("user_id")
    if not user_id or (expected_user_id and user_id != expected_user_id):
        return {"site": site, "signed_in": True, "user_id": user_id, "error": "Account identity missing or different from this checkpoint; export refused."}

    if checkpoint_path is not None:
        bind_account_checkpoint(checkpoint_path, site, user_id)

    incoming = export_root / "_incoming"
    incoming.mkdir(parents=True, exist_ok=True)
    job_id = uuid.uuid4().hex

    start_resp = bridge.rpc(
        "bulk_start",
        {
            "site": site,
            "expected_user_id": user_id,
            "skip": skip,
            "updated_since": updated_since,
            "listing": listing_name,
            "pace": pace,
            "max_chats": max_chats,
            "job_id": job_id,
            "dest_dir": str(incoming),
        },
        timeout=300.0,
    )["result"]

    if start_resp.get("error"):
        return {"site": site, "signed_in": True, "user_id": auth.get("user_id"), "error": start_resp["error"], "list_result": start_resp.get("list_result")}

    tab_id = start_resp.get("tab_id")
    list_result = start_resp.get("list_result") or {}
    if not quiet:
        print(
            f"[{site}] listed found={list_result.get('found')} to_export={list_result.get('to_export')} "
            f"unchanged={list_result.get('unchanged')} skipped={list_result.get('skipped')} "
            f"complete={list_result.get('complete')}",
            file=sys.stderr,
        )

    last_printed = ""
    checked_errors = 0
    access_stop_sent = False
    try:
        while True:
            snap = bridge.job(job_id)
            prog = snap.get("last_progress") or {}
            line = (
                f"[{site}] {prog.get('next', 0)}/{prog.get('total', list_result.get('to_export', 0))} "
                f"written={prog.get('written', 0)} files={snap.get('files_written_count', 0)} "
                f"errors={prog.get('errors', 0)} 429s={prog.get('waits_429', 0)} gap_ms={prog.get('gap_ms')}"
            )
            if not quiet and line != last_printed:
                print(line, file=sys.stderr)
                last_printed = line

            # A denied conversation can signal a browser verification challenge.
            # Preserve progress and stop instead of repeating denied reads account-wide.
            errors = int(prog.get("errors") or 0)
            if errors > checked_errors and not access_stop_sent and not snap.get("done"):
                checked_errors = errors
                status = bridge.rpc("bulk_status", {"job_id": job_id, "tab_id": tab_id}, timeout=20.0)["result"]
                if any(re.search(r": HTTP (401|403)$", error) for error in status.get("errors", [])):
                    bridge.rpc("bulk_stop", {"job_id": job_id, "tab_id": tab_id}, timeout=15.0)
                    access_stop_sent = True
                    if not quiet:
                        print(f"[{site}] Access denied; stopping. Check the signed-in browser page, then resume.", file=sys.stderr)

            if snap.get("done"):
                return {
                    "site": site,
                    "signed_in": True, "user_id": auth.get("user_id"),
                    "job_id": job_id,
                    "list_result": list_result,
                    "files_written": snap.get("files_written", []),
                    "bytes_written": snap.get("bytes_written", 0),
                    "tab_closed": snap.get("tab_closed", False),
                    "error": snap.get("error"),
                    "final": snap.get("done_payload") or {"status": prog},
                }

            # Periodically confirm the tab is still alive if no progress event arrived for 60s.
            if time.time() - float(snap.get("updated_at", 0)) > 60.0:
                st = bridge.rpc("bulk_status", {"job_id": job_id, "tab_id": tab_id}, timeout=20.0)["result"]
                if st.get("closed"):
                    return {
                        "site": site,
                        "signed_in": True, "user_id": auth.get("user_id"),
                        "job_id": job_id,
                        "list_result": list_result,
                        "files_written": snap.get("files_written", []),
                        "tab_closed": True,
                        "error": st.get("error") or "target tab closed mid-run",
                        "final": {"status": prog},
                    }
                if st.get("loaded") and not st.get("status", {}).get("running"):
                    return {
                        "site": site,
                        "signed_in": True, "user_id": auth.get("user_id"),
                        "job_id": job_id,
                        "list_result": list_result,
                        "files_written": snap.get("files_written", []),
                        "bytes_written": snap.get("bytes_written", 0),
                        "final": st,
                    }

            time.sleep(poll_interval)
    except KeyboardInterrupt:
        if not quiet:
            print(f"\n[{site}] Ctrl+C received; stopping browser export cleanly...", file=sys.stderr)
        try:
            bridge.rpc("bulk_stop", {"job_id": job_id, "tab_id": tab_id}, timeout=15.0)
        except Exception:
            pass
        raise


def cmd_bulk(args: argparse.Namespace) -> int:
    state_dir = Path(args.state_dir).resolve() if args.state_dir else default_state_dir()
    export_root = Path(args.dest).resolve()
    inventory_path = Path(args.inventory).resolve() if args.inventory else (export_root / "inventory.json")

    if args.site == "all":
        sites = list(BACKGROUND_SITES)
        if getattr(args, "include_muse", False):
            sites.append("muse")
        if getattr(args, "include_antigravity", False):
            sites.append("antigravity")
    else:
        sites = [args.site]

    state_path = Path(args.state_file).resolve() if args.state_file else None
    try:
        state_obj = _read_cutoff_state(state_path) if state_path and state_path.is_file() else {}
        explicit_since = _normalize_cutoff(args.updated_since)
        cutoffs = dict.fromkeys(sites, explicit_since)
        if args.incremental and explicit_since is None:
            if state_path is None:
                raise ValueError("--incremental requires --state-file <path> or --updated-since <ISO>")
            if state_path.is_file():
                state_obj = _read_cutoff_state(state_path)
                cutoffs = {site: _normalize_cutoff(_site_updated_since(state_obj, site)) for site in sites}
            else:
                print(
                    f"NOTE: --state-file {state_path} does not exist yet; running initial pull without updated-since cutoff.",
                    file=sys.stderr,
                )
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    export_root.mkdir(parents=True, exist_ok=True)
    site_reports: list[dict[str, Any]] = []
    used_since_by_site: dict[str, str | None] = {}
    any_signed_out = False
    any_rate_limited = False
    any_error = False

    any_exported_site = False
    for site in sites:
        bridge = pick_bridge(state_dir, args.browser, site, incognito=args.incognito)
        skip = collect_existing_id_prefixes(export_root, site) if not args.no_skip_existing else []
        site_since = cutoffs[site]
        used_since_by_site[site] = site_since
        pace = dict(DEFAULT_PACE[site])
        if args.pace_gap is not None:
            pace["gap"] = args.pace_gap
            pace["floor"] = args.pace_gap
        if args.pace_jitter is not None:
            pace["jitter"] = args.pace_jitter
        if args.no_slow_on_429:
            pace["slowOn429"] = False

        rep = _run_bulk_for_site(
            bridge,
            site,
            export_root,
            updated_since=site_since,
            skip=skip,
            pace=pace,
            max_chats=args.max_chats,
            expected_user_id=((state_obj.get("sites") or {}).get(site) or {}).get("user_id"),
            checkpoint_path=state_path,
            listing_name=args.listing_name if len(sites) == 1 else None,
            poll_interval=args.poll_interval,
            quiet=args.json,
        )
        site_reports.append(rep)
        if not rep.get("signed_in"):
            any_signed_out = True
            continue
        any_exported_site = any_exported_site or bool(rep.get("job_id"))
        if rep.get("error") or rep.get("tab_closed"):
            any_error = True
        final = rep.get("final") or {}
        st = final.get("status") or {}
        if st.get("rate_limited"):
            any_rate_limited = True
        if st.get("crash") or st.get("errors", 0) > 0 or st.get("listing_complete") is not True:
            any_error = True
        if st.get("done") is not True:
            any_error = True
            if not rep.get("error") and not st.get("crash") and not st.get("rate_limited"):
                rep["error"] = "Export stopped before completion. Resume with the same destination and state file."
                break

    if any_signed_out:
        partial_finalize = None
        if any_exported_site and not args.no_finalize:
            rc, out = run_finalize(export_root, inventory_path)
            partial_finalize = {"ok": rc == 0, "output": out}
        if args.json:
            print(json.dumps({"ok": False, "signed_out": True, "sites": site_reports, "finalize": partial_finalize}, indent=2))
        else:
            for rep in site_reports:
                if not rep.get("signed_in"):
                    print(f"SIGNED OUT: {rep['site']} — sign in inside Chrome, Edge, or Brave and rerun.")
            if partial_finalize:
                print("Finalized completed sites before exiting:")
                print(partial_finalize["output"])
        return 4

    finalize_result = None
    if not args.no_finalize and any_exported_site:
        rc, out = run_finalize(export_root, inventory_path)
        finalize_result = {"ok": rc == 0, "output": out}
        if rc != 0:
            any_error = True

    # Copy validated _listing-*.json beside inventory.json when inventory sits in a separate run dir.
    listing_diffs: list[dict[str, Any]] = []
    incoming = export_root / "_incoming"
    for rep in site_reports:
        site = rep["site"]
        lfile = (rep.get("final") or {}).get("listing_file")
        if not lfile:
            continue
        src_listing = incoming / lfile
        if not src_listing.is_file():
            continue
        target_listing = src_listing
        if inventory_path.parent.resolve() != incoming.resolve():
            inventory_path.parent.mkdir(parents=True, exist_ok=True)
            copied = inventory_path.parent / lfile
            shutil.copyfile(src_listing, copied)
            target_listing = copied
        prev_listing = None
        if args.prev_listing and len(sites) == 1:
            prev_listing = Path(args.prev_listing).resolve()
        elif args.prev_runs_dir:
            prev_listing = find_previous_listing(
                Path(args.prev_runs_dir).resolve(),
                site,
                exclude=target_listing,
                exclude_dir=export_root,
            )
        if prev_listing and prev_listing.is_file():
            listing_diffs.append(diff_listings(prev_listing, target_listing))

    state_updated = False
    run_ok = (
        not any_error
        and not any_rate_limited
        and not any_signed_out
        and (finalize_result is None or finalize_result["ok"])
    )
    def _truncated_by_max_chats(rep: dict[str, Any], cap: int | None) -> bool:
        if cap is None:
            return False
        lr = rep.get("list_result") or {}
        if lr.get("truncated") is True or lr.get("capped") is True:
            return True
        if lr.get("complete") is False:
            return True
        to_export = lr.get("to_export")
        if not isinstance(to_export, int):
            return True
        found = lr.get("found")
        if isinstance(found, int):
            unchanged = lr.get("unchanged") if isinstance(lr.get("unchanged"), int) else 0
            skipped = lr.get("skipped") if isinstance(lr.get("skipped"), int) else 0
            eligible = max(0, found - unchanged - skipped)
            return eligible > to_export or to_export > cap
        return to_export >= cap

    can_advance_state = run_ok and all(not _truncated_by_max_chats(rep, args.max_chats) for rep in site_reports)
    if args.update_state and state_path and can_advance_state:
        old_state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.is_file() else {}
        per_site = old_state.setdefault("sites", {})
        listed_times: list[datetime] = []
        for rep in site_reports:
            listed_raw = rep.get("list_result", {}).get("listed_at")
            if not listed_raw:
                continue
            dt = _parse_iso_utc(listed_raw)
            listed_times.append(dt)
            site_next = _format_iso_utc(dt - timedelta(minutes=5))
            per_site[rep["site"]] = {
                **per_site.get(rep["site"], {}),
                "user_id": rep["user_id"],
                "next_updated_since": site_next,
                "last_run": export_root.name,
                "last_run_lists_taken": _format_iso_utc(dt),
            }
        if listed_times:
            earliest = min(listed_times)
            if "chatgpt" in per_site and per_site["chatgpt"].get("next_updated_since"):
                old_state["next_updated_since"] = per_site["chatgpt"]["next_updated_since"]
                old_state["last_run_lists_taken"] = per_site["chatgpt"].get("last_run_lists_taken", _format_iso_utc(earliest))
            else:
                old_state["next_updated_since"] = _format_iso_utc(earliest - timedelta(minutes=5))
                old_state["last_run_lists_taken"] = _format_iso_utc(earliest)
            old_state["last_run"] = export_root.name
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps(old_state, indent=2) + "\n", encoding="utf-8")
            state_updated = True

    summary = {
        "ok": run_ok,
        "partial_canary": args.max_chats is not None,
        "rate_limited": any_rate_limited,
        "export_root": str(export_root),
        "inventory": str(inventory_path),
        "updated_since": used_since_by_site,
        "state_updated": state_updated,
        "sites": site_reports,
        "finalize": finalize_result,
        "listing_diffs": listing_diffs,
    }
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        for rep in site_reports:
            st = (rep.get("final") or {}).get("status") or {}
            print(
                f"{rep['site']:8s}: written={st.get('written', 0)}/{st.get('total', 0)} "
                f"msgs={st.get('messages', 0)} errors={st.get('errors', 0)} warns={st.get('warns', 0)} "
                f"rate_limited={st.get('rate_limited')} listing_complete={st.get('listing_complete')} done={st.get('done')}"
            )
            if rep.get("error"):
                print(f"  ERROR: {rep['error']}")
            for err in (rep.get("final") or {}).get("errors") or []:
                print(f"  ERROR: {err}")
            for w in (rep.get("final") or {}).get("warns") or []:
                print(f"  WARN:  {w}")
        if finalize_result:
            print(f"\nFinalize: {finalize_result['output']}")
        for diff in listing_diffs:
            if not diff.get("comparable"):
                print(f"Listing diff skipped: {diff.get('reason')}")
            elif diff.get("vanished_count"):
                print(f"CHATS ABSENT FROM CURRENT LISTING ({diff['vanished_count']}):")
                for v in diff["vanished"]:
                    print(f"  - {v['name']} (last updated {v.get('updated')}) [{v['id']}]")
            else:
                print(f"Listing diff: 0 vanished chats ({diff['prev_count']} -> {diff['curr_count']})")
        if state_updated:
            print(f"Updated state file: {state_path}")

    if any_rate_limited:
        return 5
    return 0 if run_ok else 1


def cmd_stop(args: argparse.Namespace) -> int:
    state_dir = Path(args.state_dir).resolve() if args.state_dir else default_state_dir()
    bridges = discover_bridges(state_dir, args.browser, incognito=args.incognito)
    if not bridges:
        print("No live bridge connected.", file=sys.stderr)
        return 3
    stopped = []
    for b in bridges:
        ping = b.rpc("ping", {}, timeout=10.0)["result"]
        for jid in ping.get("active_jobs") or []:
            res = b.rpc("bulk_stop", {"job_id": jid}, timeout=15.0)["result"]
            stopped.append({"browser": b.info.get("browser"), "job_id": jid, "result": res})
    print(json.dumps({"stopped": stopped}, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure") and (getattr(sys.stdout, "encoding", "") or "").lower().replace("_", "").replace("-", "") != "utf8":
        sys.stdout.reconfigure(encoding="utf-8", errors=getattr(sys.stdout, "errors", None))
    parser = argparse.ArgumentParser(description="Autonomous provider-agnostic ChatGPT, Claude, Gemini, Muse, and Antigravity Remote chat exporter.")
    parser.add_argument("--incognito", action="store_true", help="Use only an already-open private window; never fall back to the normal account")
    parser.add_argument("--state-dir", help="Override bridge state directory")
    parser.add_argument("--browser", choices=("auto", "chrome", "chromium", "edge", "brave"), default="auto")
    sub = parser.add_subparsers(dest="command", required=True)

    p_st = sub.add_parser("status", help="Check bridge connectivity and site sign-in state")
    p_st.add_argument("--site", choices=("chatgpt", "claude", "gemini", "muse", "antigravity", "all"), default="all")
    p_st.add_argument("--include-muse", action="store_true", help="Include foreground-tab muse.ai when --site all")
    p_st.add_argument("--include-antigravity", action="store_true", help="Include antigravity.google.com Remote Agents when --site all")
    p_st.add_argument("--no-open", action="store_true", help="Do not open a background tab if none is open")
    p_st.add_argument("--json", action="store_true")
    p_st.set_defaults(func=cmd_status)

    p_ls = sub.add_parser("list", help="Enumerate chats on ChatGPT, Claude, Gemini, Muse, or Antigravity Remote")
    p_ls.add_argument("--site", choices=("chatgpt", "claude", "gemini", "muse", "antigravity"), required=True)
    p_ls.add_argument("--updated-since", help="ISO UTC timestamp filter")
    p_ls.add_argument("--state-file", help="Read next_updated_since from a state JSON file")
    p_ls.add_argument("--skip-dir", help="Skip 8-char IDs already exported under this directory")
    p_ls.add_argument("--save-to", help="Stream _listing-<site>-<date>.json directly to this directory")
    p_ls.add_argument("--listing-name", help="Override listing filename")
    p_ls.add_argument("--json", action="store_true")
    p_ls.set_defaults(func=cmd_list)

    p_ex = sub.add_parser("export", help="Export specific chat URLs or IDs")
    p_ex.add_argument("--url", action="append", help="Chat URL (chatgpt.com/c/..., claude.ai/chat/..., gemini.google.com/app/..., muse.ai/thread/..., or antigravity.google.com/remote/<uuid>; Muse main chat: --site muse --id <session uuid>)")
    p_ex.add_argument("--site", choices=("chatgpt", "claude", "gemini", "muse", "antigravity"), help="Site when passing --id")
    p_ex.add_argument("--id", action="append", help="Conversation ID (requires --site)")
    p_ex.add_argument("--dest", required=True, help="Destination directory for exported JSON and companions")
    p_ex.add_argument("--name", help="Explicit file stem (single-chat export only)")
    p_ex.add_argument("--relation", help="Optional relation tag")
    p_ex.add_argument("--open-chat", action="store_true", help="Open one ChatGPT conversation in a temporary tab before reading it (legacy-chat recovery)")
    p_ex.add_argument("--dry-run", action="store_true")
    p_ex.add_argument("--no-validate", action="store_true")
    p_ex.add_argument("--json", action="store_true")
    p_ex.set_defaults(func=cmd_export)

    p_bk = sub.add_parser("bulk", help="Run whole-account or incremental export with streaming writes")
    p_bk.add_argument("--site", choices=("chatgpt", "claude", "gemini", "muse", "antigravity", "all"), default="all")
    p_bk.add_argument("--include-muse", action="store_true", help="Include foreground-tab muse.ai when --site all")
    p_bk.add_argument("--include-antigravity", action="store_true", help="Include antigravity.google.com Remote Agents when --site all")
    p_bk.add_argument("--dest", required=True, help="Export root directory (writes to <dest>/_incoming then sorts)")
    p_bk.add_argument("--inventory", help="Inventory output path (default <dest>/inventory.json)")
    p_bk.add_argument("--incremental", action="store_true", help="Pull only chats updated after state file timestamp")
    p_bk.add_argument("--updated-since", help="Explicit ISO UTC timestamp filter")
    p_bk.add_argument("--state-file", help="State file holding next_updated_since (e.g. data/runs/chat-export-state.json)")
    p_bk.add_argument("--update-state", action="store_true", help="Advance state file when run completes cleanly")
    p_bk.add_argument("--prev-listing", help="Previous _listing-<site>-*.json to diff for deleted chats")
    p_bk.add_argument("--prev-runs-dir", help="Runs directory to auto-locate prior _listing-<site>-*.json")
    p_bk.add_argument("--no-skip-existing", action="store_true", help="Re-export IDs already present in --dest")
    p_bk.add_argument("--max-chats", type=int, help="Cap exported chats per site (0 or more)")
    p_bk.add_argument("--pace-gap", type=int, help="Override base delay between chats in ms")
    p_bk.add_argument("--pace-jitter", type=int, help="Override random jitter in ms")
    p_bk.add_argument("--no-slow-on-429", action="store_true")
    p_bk.add_argument("--listing-name", help="Override _listing filename (single site only)")
    p_bk.add_argument("--poll-interval", type=float, default=5.0)
    p_bk.add_argument("--no-finalize", action="store_true")
    p_bk.add_argument("--json", action="store_true")
    p_bk.set_defaults(func=cmd_bulk)

    p_stop = sub.add_parser("stop", help="Gracefully stop active bulk export jobs")
    p_stop.set_defaults(func=cmd_stop)

    args = parser.parse_args(argv)
    if args.command == "bulk" and args.max_chats is not None and args.max_chats < 0:
        p_bk.error("--max-chats must be zero or greater")
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
