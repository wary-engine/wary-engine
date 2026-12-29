"""Install, inspect, or uninstall the Wary Chat Export Native Messaging bridge.

Usage:
  python install_bridge.py install [--browser chrome|edge|brave|all] [--extension-id <id>]
  python install_bridge.py status
  python install_bridge.py uninstall [--browser chrome|edge|brave|all]

Registers the local Native Messaging host ("dev.wary.chat_export") for Chrome,
Edge, and/or Brave so the scoped MV3 extension can stream exported conversations
directly to disk for any CLI, AI harness, or scheduled task.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shlex
import re
import shutil
import stat
import sys
import urllib.error
import urllib.request
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parent
EXT_DIR = TOOL_DIR / "extension"
EXPORTER_FILES = ("claude.js", "chatgpt.js", "gemini.js", "muse.js", "antigravity.js", "bulk.js")
HOST_NAME = "dev.wary.chat_export"
EXT_ID_RE = re.compile(r"^[a-p]{32}$")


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


def derive_extension_id_from_key(pub_key_b64: str) -> str:
    der = base64.b64decode(pub_key_b64)
    digest_hex = hashlib.sha256(der).hexdigest()[:32]
    return "".join(chr(ord("a") + int(ch, 16)) for ch in digest_hex)


def default_extension_id() -> str:
    manifest = json.loads((EXT_DIR / "manifest.json").read_text(encoding="utf-8"))
    key = manifest.get("key")
    if not key:
        raise ValueError("extension/manifest.json has no pinned public key")
    return derive_extension_id_from_key(key)


def sync_extension_exporters() -> list[str]:
    """Keep extension/exporters/*.js byte-identical to the canonical scripts."""
    dst_dir = EXT_DIR / "exporters"
    dst_dir.mkdir(parents=True, exist_ok=True)
    updated: list[str] = []
    for fname in EXPORTER_FILES:
        src = TOOL_DIR / fname
        dst = dst_dir / fname
        src_bytes = src.read_bytes()
        if not dst.exists() or dst.read_bytes() != src_bytes:
            dst.write_bytes(src_bytes)
            updated.append(fname)
    return updated


def check_exporter_parity() -> dict[str, bool]:
    dst_dir = EXT_DIR / "exporters"
    out: dict[str, bool] = {}
    for fname in EXPORTER_FILES:
        src = TOOL_DIR / fname
        dst = dst_dir / fname
        out[fname] = src.exists() and dst.exists() and src.read_bytes() == dst.read_bytes()
    return out


def _windows_registry_paths(browser: str) -> list[tuple[str, str]]:
    all_keys = [
        ("chrome", rf"Software\Google\Chrome\NativeMessagingHosts\{HOST_NAME}"),
        ("edge", rf"Software\Microsoft\Edge\NativeMessagingHosts\{HOST_NAME}"),
        ("brave", rf"Software\BraveSoftware\Brave-Browser\NativeMessagingHosts\{HOST_NAME}"),
    ]
    if browser == "all":
        return all_keys
    return [pair for pair in all_keys if pair[0] == browser]


def _posix_manifest_paths(browser: str) -> list[tuple[str, Path]]:
    home = Path.home()
    if sys.platform == "darwin":
        all_paths = [
            ("chrome", home / "Library/Application Support/Google/Chrome/NativeMessagingHosts" / f"{HOST_NAME}.json"),
            ("edge", home / "Library/Application Support/Microsoft Edge/NativeMessagingHosts" / f"{HOST_NAME}.json"),
            ("brave", home / "Library/Application Support/BraveSoftware/Brave-Browser/NativeMessagingHosts" / f"{HOST_NAME}.json"),
        ]
    else:
        all_paths = [
            ("chrome", home / ".config/google-chrome/NativeMessagingHosts" / f"{HOST_NAME}.json"),
            ("chromium", home / ".config/chromium/NativeMessagingHosts" / f"{HOST_NAME}.json"),
            ("edge", home / ".config/microsoft-edge/NativeMessagingHosts" / f"{HOST_NAME}.json"),
            ("brave", home / ".config/BraveSoftware/Brave-Browser/NativeMessagingHosts" / f"{HOST_NAME}.json"),
        ]
    if browser == "all":
        return all_paths
    return [pair for pair in all_paths if pair[0] == browser]


def _browser_targets(browser: str) -> list[tuple[str, str]] | list[tuple[str, Path]]:
    if sys.platform == "win32":
        return _windows_registry_paths(browser)
    return _posix_manifest_paths(browser)


def _unsupported_browser_error(browser: str) -> str:
    if browser == "chromium":
        return f"ERROR: --browser {browser} is only supported on Linux"
    supported = ", ".join(b for b, _ in _browser_targets("all"))
    return f"ERROR: --browser {browser} is not supported on {sys.platform} (supported: {supported}, all)"


def _write_launcher(state_dir: Path, python_exe: Path, bridge_script: Path) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        launcher = state_dir / "wary_chat_export_host.cmd"
        esc_py = str(python_exe).replace("%", "%%")
        esc_script = str(bridge_script).replace("%", "%%")
        esc_state = str(state_dir).replace("%", "%%")
        content = (
            "@echo off\r\n"
            "chcp 65001 >nul\r\n"
            f'"{esc_py}" -u "{esc_script}" --state-dir "{esc_state}" %*\r\n'
        )
        launcher.write_text(content, encoding="utf-8", newline="")
        return launcher
    launcher = state_dir / "wary_chat_export_host.sh"
    command = shlex.join((str(python_exe), "-u", str(bridge_script), "--state-dir", str(state_dir)))
    content = f'#!/bin/sh\nexec {command} "$@"\n'
    launcher.write_text(content, encoding="utf-8", newline="")
    launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return launcher


def cmd_install(args: argparse.Namespace) -> int:
    targets = _browser_targets(args.browser)
    if not targets:
        print(_unsupported_browser_error(args.browser), file=sys.stderr)
        return 2

    updated = sync_extension_exporters()
    ext_ids = [default_extension_id()]
    for extra in args.extension_id or []:
        extra = extra.strip().lower()
        if not EXT_ID_RE.match(extra):
            print(f"ERROR: invalid Chrome extension ID {extra!r} (expected 32 chars a-p)", file=sys.stderr)
            return 2
        if extra not in ext_ids:
            ext_ids.append(extra)

    state_dir = Path(args.state_dir).resolve() if args.state_dir else default_state_dir()
    # Preserve POSIX .venv/bin/python symlink path instead of dereferencing to base system Python.
    python_exe = Path(os.path.abspath(args.python)) if args.python else Path(os.path.abspath(sys.executable))
    bridge_script = (TOOL_DIR / "bridge_host.py").resolve()
    if not bridge_script.is_file():
        print(f"ERROR: missing {bridge_script}", file=sys.stderr)
        return 1

    launcher = _write_launcher(state_dir, python_exe, bridge_script)
    manifest_obj = {
        "name": HOST_NAME,
        "description": "Wary Engine Chat Export Local Bridge",
        "path": str(launcher),
        "type": "stdio",
        "allowed_origins": [f"chrome-extension://{eid}/" for eid in ext_ids],
    }

    registered: list[str] = []
    if sys.platform == "win32":
        import winreg

        manifest_path = state_dir / f"{HOST_NAME}.json"
        manifest_path.write_text(json.dumps(manifest_obj, indent=2), encoding="utf-8")
        for bname, key_path in targets:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                winreg.SetValueEx(key, "", 0, winreg.REG_SZ, str(manifest_path))
            registered.append(f"{bname}: HKCU\\{key_path} -> {manifest_path}")
    else:
        for bname, mpath in targets:
            mpath.parent.mkdir(parents=True, exist_ok=True)
            mpath.write_text(json.dumps(manifest_obj, indent=2), encoding="utf-8")
            registered.append(f"{bname}: {mpath}")

    print("Wary Chat Export Bridge installed.")
    print(f"  Extension ID:   {ext_ids[0]}")
    print(f"  Extension dir:  {EXT_DIR}")
    print(f"  Native launcher:{launcher}")
    if updated:
        print(f"  Synced scripts: {', '.join(updated)}")
    for entry in registered:
        print(f"  Registered:     {entry}")
    print("\nOne-time browser step (Chrome, Edge, or Brave):")
    print("  1. Open brave://extensions, chrome://extensions, or edge://extensions and turn on Developer mode.")
    print(f"  2. Click 'Load unpacked' and select: {EXT_DIR}")
    print("     (Extension Details opens automatically; toggle 'Allow in Incognito' / 'Allow in Private' / 'Allow in InPrivate' once if you use private-window accounts.)")
    print("  3. Verify with: python cli.py status")
    return 0


def cmd_uninstall(args: argparse.Namespace) -> int:
    targets = _browser_targets(args.browser)
    if not targets:
        print(_unsupported_browser_error(args.browser), file=sys.stderr)
        return 2

    state_dir = Path(args.state_dir).resolve() if args.state_dir else default_state_dir()
    removed: list[str] = []
    if sys.platform == "win32":
        import winreg

        for bname, key_path in targets:
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key_path)
                removed.append(f"{bname}: HKCU\\{key_path}")
            except FileNotFoundError:
                pass
        still_registered = False
        for _bname, key_path in _windows_registry_paths("all"):
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path):
                    still_registered = True
                    break
            except FileNotFoundError:
                pass
        if not still_registered:
            for fname in (f"{HOST_NAME}.json", "wary_chat_export_host.cmd"):
                p = state_dir / fname
                if p.exists():
                    p.unlink()
                    removed.append(str(p))
    else:
        for bname, mpath in targets:
            if mpath.exists():
                mpath.unlink()
                removed.append(f"{bname}: {mpath}")
        still_registered = any(mpath.exists() for _bname, mpath in _posix_manifest_paths("all"))
        if not still_registered:
            launcher = state_dir / "wary_chat_export_host.sh"
            if launcher.exists():
                launcher.unlink()
                removed.append(str(launcher))

    if removed:
        print("Removed:")
        for item in removed:
            print(f"  - {item}")
    else:
        print("Nothing was registered.")
    return 0


def probe_bridges(state_dir: Path) -> list[dict]:
    bridges_dir = state_dir / "bridges"
    if not bridges_dir.is_dir():
        return []
    live: list[dict] = []
    for p in sorted(bridges_dir.glob("bridge-*.json")):
        try:
            desc = json.loads(p.read_text(encoding="utf-8"))
            url = f"http://127.0.0.1:{desc['port']}/health"
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {desc['token']}"})
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                live.append({"descriptor": str(p), **data})
        except Exception:
            pass
    return live


def cmd_status(args: argparse.Namespace) -> int:
    state_dir = Path(args.state_dir).resolve() if args.state_dir else default_state_dir()
    ext_id = default_extension_id()
    parity = check_exporter_parity()
    registrations: dict[str, str | None] = {}

    if sys.platform == "win32":
        import winreg

        for bname, key_path in _windows_registry_paths("all"):
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                    val, _ = winreg.QueryValueEx(key, "")
                    registrations[bname] = val
            except FileNotFoundError:
                registrations[bname] = None
    else:
        for bname, mpath in _posix_manifest_paths("all"):
            registrations[bname] = str(mpath) if mpath.exists() else None

    live = probe_bridges(state_dir)
    report = {
        "extension_id": ext_id,
        "extension_dir": str(EXT_DIR),
        "exporter_parity": parity,
        "registrations": registrations,
        "live_bridges": live,
    }
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"Extension ID:   {ext_id}")
        print(f"Extension dir:  {EXT_DIR}")
        print(f"Exporter sync:  {'OK' if all(parity.values()) else parity}")
        for bname, val in registrations.items():
            print(f"Registered ({bname}): {val or 'NOT INSTALLED'}")
        if live:
            for b in live:
                inc = b.get('incognito_allowed')
                inc_tag = f" incognito={'allowed' if inc else 'disabled'}" if isinstance(inc, bool) else ""
                print(f"Live bridge:    {b.get('browser')} pid={b.get('pid')} ext={b.get('extension_id')} connected={b.get('connected')}{inc_tag}")
        else:
            print("Live bridge:    NONE (load the unpacked extension in Chrome, Edge, or Brave, or open the browser)")
    return 0 if live and all(parity.values()) else 1


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure") and (getattr(sys.stdout, "encoding", "") or "").lower().replace("_", "").replace("-", "") != "utf8":
        sys.stdout.reconfigure(encoding="utf-8", errors=getattr(sys.stdout, "errors", None))
    parser = argparse.ArgumentParser(description="Manage the Wary Chat Export Native Messaging bridge.")
    parser.add_argument("--state-dir", help="Override bridge state directory")
    sub = parser.add_subparsers(dest="command", required=True)

    p_inst = sub.add_parser("install", help="Register Native Messaging host for Chrome, Edge, Brave, and Linux Chromium")
    p_inst.add_argument("--browser", choices=("chrome", "chromium", "edge", "brave", "all"), default="all")
    p_inst.add_argument("--extension-id", action="append", help="Additional allowed extension ID(s)")
    p_inst.add_argument("--python", help="Explicit Python executable for the native host launcher")
    p_inst.set_defaults(func=cmd_install)

    p_stat = sub.add_parser("status", help="Inspect host registration, exporter parity, and live bridge health")
    p_stat.add_argument("--json", action="store_true")
    p_stat.set_defaults(func=cmd_status)

    p_un = sub.add_parser("uninstall", help="Remove Native Messaging host registration")
    p_un.add_argument("--browser", choices=("chrome", "chromium", "edge", "brave", "all"), default="all")
    p_un.set_defaults(func=cmd_uninstall)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
