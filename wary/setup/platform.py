"""Cross-platform host discovery, GPU routing, Neo4j discovery, skill linking, and opt-in CPU ONNX bootstrap."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, wait as _wait_futures
import ctypes
import errno
import hashlib
import io
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, urlopen


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open_loopback(req: Request, *, timeout: float):
    """Open a loopback HTTP request with proxies and redirects disabled so credentials never leave the configured origin."""
    opener = build_opener(ProxyHandler({}), _NoRedirectHandler())
    return opener.open(req, timeout=timeout)

SUPPORTED_CLIENTS = ("codex", "claude", "antigravity", "copilot", "cursor", "gemini-cli", "windsurf")

# Exact upstream ONNX artifacts for explicit opt-in CPU fallback when no suitable GPU exists.
CPU_ONNX_MODELS: dict[str, dict[str, Any]] = {
    "nomic-embed-text-v1.5": {
        "subdir": "nomic-embed-text-v1.5",
        "files": {
            "model_quantized.onnx": "https://huggingface.co/nomic-ai/nomic-embed-text-v1.5/resolve/main/onnx/model_quantized.onnx",
            "tokenizer.json": "https://huggingface.co/nomic-ai/nomic-embed-text-v1.5/resolve/main/tokenizer.json",
        },
    },
    "ms-marco-MiniLM-L6-v2": {
        "subdir": "ms-marco-MiniLM-L6-v2",
        "files": {
            "model.onnx": "https://huggingface.co/cross-encoder/ms-marco-MiniLM-L6-v2/resolve/main/onnx/model.onnx",
            "tokenizer.json": "https://huggingface.co/cross-encoder/ms-marco-MiniLM-L6-v2/resolve/main/tokenizer.json",
        },
    },
}


def default_state_root(*, home: Path | None = None, ignore_env: bool = False) -> Path:
    """Canonical per-user Wary installation/state root across Windows, macOS, and Linux."""
    if home is None and not ignore_env:
        env_root = (os.environ.get("WARY_STATE_ROOT") or "").strip()
        if env_root:
            return Path(env_root).expanduser().resolve()
        here = Path(__file__).resolve()
        if (
            len(here.parents) >= 3
            and here.parent.name == "setup"
            and here.parents[1].name == "wary"
            and here.parents[2].name in ("site-packages", "dist-packages")
        ):
            venv_candidates: list[Path] = []
            for ancestor in here.parents:
                if ancestor.name in (".venv", "venv"):
                    venv_candidates.append(ancestor.parent)
                    break
            prefix = Path(sys.prefix).resolve()
            if prefix.name in (".venv", "venv") and prefix.parent not in venv_candidates:
                venv_candidates.append(prefix.parent)
            for parent in venv_candidates:
                if (parent / "config/wary.yaml").is_file() or (parent / "data/screen.txt").is_file():
                    return parent
    user_home = (home or Path.home()).expanduser()
    if sys.platform == "win32":
        local_app = (os.environ.get("LOCALAPPDATA") or "").strip() if home is None else ""
        base = Path(local_app) if local_app else (user_home / "AppData/Local")
        return (base / "Wary").resolve()
    if sys.platform == "darwin":
        return (user_home / "Library/Application Support/Wary").resolve()
    xdg = (os.environ.get("XDG_DATA_HOME") or "").strip() if home is None else ""
    base = Path(xdg) if xdg else (user_home / ".local/share")
    return (base / "wary").resolve()


def is_real_console_stdin() -> bool:
    """Return True only when stdin is a real interactive console (rejects Windows NUL device and pipes)."""
    stream = sys.stdin
    if stream is None:
        return False
    isatty_fn = getattr(stream, "isatty", None)
    if not callable(isatty_fn) or not isatty_fn():
        return False
    if os.name != "nt":
        return True
    try:
        fd = stream.fileno()
    except (AttributeError, io.UnsupportedOperation, OSError, ValueError):
        # Allow in-process unit test TTY fakes (StringIO subclasses without OS fileno).
        return True
    try:
        import msvcrt
        handle = msvcrt.get_osfhandle(fd)
        mode = ctypes.c_uint32()
        return bool(ctypes.windll.kernel32.GetConsoleMode(ctypes.c_void_p(handle), ctypes.byref(mode)))
    except (OSError, AttributeError, ValueError):
        return False


def normalize_executable_path(path: Path) -> Path:
    """Normalize an executable path without dereferencing POSIX venv symlinks to base Python."""
    return Path(os.path.abspath(os.path.expanduser(str(path))))


def _escape_cmd_percent(text: str) -> str:
    """Double literal '%' characters so cmd.exe batch files do not expand them as env vars."""
    return text.replace("%", "%%")


def _windows_wary_target_cmd(python_exe: Path | None = None) -> str:
    """Return a direct Windows .exe invocation for Wary CLI with literal '%' escaped for batch files."""
    py = normalize_executable_path(python_exe or Path(sys.executable))
    wary_exe = py.parent / "wary.exe"
    if wary_exe.is_file():
        return f'"{_escape_cmd_percent(str(wary_exe))}"'
    return f'"{_escape_cmd_percent(str(py))}" -m wary'


def install_cli_shim(state_root: Path, *, python_exe: Path | None = None) -> Path:
    """Write a durable `<state_root>/bin/wary[.cmd]` launcher pointing at this venv."""
    resolved_state = state_root.expanduser().resolve()
    assert_not_dev_runtime(resolved_state)
    bin_dir = resolved_state / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    py = normalize_executable_path(python_exe or Path(sys.executable))
    if os.name == "nt":
        target_cmd = f"{_windows_wary_target_cmd(py)} %*"
        shim = bin_dir / "wary.cmd"
        shim.write_text(
            f'@echo off\r\nchcp 65001 >nul\r\nREM Wary Engine CLI launcher\r\nsetlocal\r\nif not defined WARY_STATE_ROOT set "WARY_STATE_ROOT={_escape_cmd_percent(str(resolved_state))}"\r\n{target_cmd}\r\n',
            encoding="utf-8",
            newline="",
        )
        return shim
    import shlex
    wary_bin = py.parent / "wary"
    target_cmd = f'exec {shlex.quote(str(wary_bin))} "$@"' if wary_bin.is_file() else f'exec {shlex.quote(str(py))} -m wary "$@"'
    shim = bin_dir / "wary"
    shim.write_text(
        '#!/bin/sh\n# Wary Engine CLI launcher\n'
        f'if [ -z "${{WARY_STATE_ROOT:-}}" ]; then export WARY_STATE_ROOT={shlex.quote(str(resolved_state))}; fi\n'
        f'{target_cmd}\n',
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return shim


_WIN_TASK_OWNERSHIP_PS = (
    "$ErrorActionPreference = 'Stop'\n"
    "$name = $env:WARY_TASK_NAME\n"
    "$launcher = [System.IO.Path]::GetFullPath($env:WARY_TASK_LAUNCHER)\n"
    "$sysRoot = if ($env:SystemRoot) { $env:SystemRoot } else { 'C:\\Windows' }\n"
    "$sysConhost = [System.IO.Path]::GetFullPath([System.IO.Path]::Combine($sysRoot, 'System32', 'conhost.exe'))\n"
    "$existing = $null\n"
    "try {\n"
    "  $existing = Get-ScheduledTask -TaskName $name -TaskPath '\\' -ErrorAction Stop\n"
    "} catch {\n"
    "  if ($_.CategoryInfo.Category -eq 'ObjectNotFound' -and $_.FullyQualifiedErrorId -like 'CmdletizationQuery_NotFound*') {\n"
    "    $existing = $null\n"
    "  } else {\n"
    "    throw\n"
    "  }\n"
    "}\n"
    "if ($null -ne $existing) {\n"
    "  $actions = @($existing.Actions)\n"
    "  $owned = $false\n"
    "  if ($actions.Count -eq 1) {\n"
    "    $exe = ([string]$actions[0].Execute).Trim().Trim('\"')\n"
    "    $arg = [string]$actions[0].Arguments\n"
    "    $isConhost = $exe -match '(?i)^conhost(\\.exe)?$'\n"
    "    if (-not $isConhost -and $exe -match '^(?:[A-Za-z]:[\\\\/]|\\\\\\\\)') {\n"
    "      try {\n"
    "        $isConhost = [System.IO.Path]::GetFullPath($exe).Equals($sysConhost, [System.StringComparison]::OrdinalIgnoreCase)\n"
    "      } catch { $isConhost = $false }\n"
    "    }\n"
    "    if ($isConhost -and $arg -match '(?i)^\\s*--headless\\s+(?:\"([^\"]+)\"|(\\S+))\\s*$') {\n"
    "      $cand = if ($Matches[1]) { $Matches[1] } else { $Matches[2] }\n"
    "      $cand = $cand.Trim()\n"
    "      if ($cand -match '^(?:[A-Za-z]:[\\\\/]|\\\\\\\\)') {\n"
    "        try {\n"
    "          if ([System.IO.Path]::GetFullPath($cand).Equals($launcher, [System.StringComparison]::OrdinalIgnoreCase)) {\n"
    "            $owned = $true\n"
    "          }\n"
    "        } catch {}\n"
    "      }\n"
    "    }\n"
    "  }\n"
    "  if (-not $owned) {\n"
    "    $summary = ($actions | ForEach-Object { \"$($_.Execute) $($_.Arguments)\".Trim() }) -join '; '\n"
    "    [Console]::Error.WriteLine(\"WARY_TASK_UNOWNED: Existing scheduled task '$name' points to [$summary], not [$launcher]. Inspect or remove it manually before retrying.\")\n"
    "    exit 3\n"
    "  }\n"
    "}\n"
)

_WIN_TASK_REGISTER_PS = (
    _WIN_TASK_OWNERSHIP_PS
    + "$u = [Security.Principal.WindowsIdentity]::GetCurrent().Name\n"
    + "$action = New-ScheduledTaskAction -Execute $sysConhost -Argument ('--headless \"' + $launcher + '\"')\n"
    + "if ($env:WARY_TASK_KIND -eq 'logon') {\n"
    + "  $trigger = New-ScheduledTaskTrigger -AtLogOn -User $u\n"
    + "} else {\n"
    + "  $trigger = New-ScheduledTaskTrigger -Daily -At $env:WARY_TASK_TIME\n"
    + "}\n"
    + "$principal = New-ScheduledTaskPrincipal -UserId $u -LogonType Interactive -RunLevel Limited\n"
    + "$settingsArgs = @{ AllowStartIfOnBatteries = $true; DontStopIfGoingOnBatteries = $true }\n"
    + "if ($env:WARY_TASK_UNLIMITED -eq '1') { $settingsArgs['ExecutionTimeLimit'] = [TimeSpan]::Zero }\n"
    + "if ($env:WARY_TASK_START_AVAIL -eq '1') { $settingsArgs['StartWhenAvailable'] = $true }\n"
    + "$settings = New-ScheduledTaskSettingsSet @settingsArgs\n"
    + "if ($null -ne $existing) {\n"
    + "  Register-ScheduledTask -TaskName $name -TaskPath '\\' -Description $env:WARY_TASK_DESC -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null\n"
    + "} else {\n"
    + "  Register-ScheduledTask -TaskName $name -TaskPath '\\' -Description $env:WARY_TASK_DESC -Action $action -Trigger $trigger -Principal $principal -Settings $settings | Out-Null\n"
    + "}\n"
)

_WIN_TASK_UNREGISTER_PS = (
    _WIN_TASK_OWNERSHIP_PS
    + "if ($null -eq $existing) {\n"
    + "  Write-Output 'NOT_FOUND'\n"
    + "  exit 0\n"
    + "}\n"
    + "Unregister-ScheduledTask -TaskName $name -TaskPath '\\' -Confirm:$false\n"
    + "Write-Output 'REMOVED'\n"
)


def _windows_powershell_exe() -> str:
    return shutil.which("powershell.exe") or r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"


def register_windows_user_task(
    *,
    task_name: str,
    launcher: Path,
    description: str,
    trigger_kind: str,
    at_time: str | None = None,
    unlimited_runtime: bool = False,
    start_when_available: bool = False,
    runner=None,
) -> dict[str, Any]:
    """Register or safely update a user-scoped, non-admin Windows Scheduled Task running conhost.exe --headless."""
    if trigger_kind not in ("logon", "daily"):
        raise ValueError(f"Unsupported trigger_kind: {trigger_kind!r}")
    if trigger_kind == "daily" and not at_time:
        raise ValueError("Daily task requires at_time (HH:MM).")
    env = os.environ.copy()
    env.update({
        "WARY_TASK_NAME": task_name,
        "WARY_TASK_LAUNCHER": str(launcher.expanduser().resolve()),
        "WARY_TASK_DESC": description,
        "WARY_TASK_KIND": trigger_kind,
        "WARY_TASK_TIME": at_time or "",
        "WARY_TASK_UNLIMITED": "1" if unlimited_runtime else "0",
        "WARY_TASK_START_AVAIL": "1" if start_when_available else "0",
    })
    cmd = [_windows_powershell_exe(), "-NoProfile", "-NonInteractive", "-Command", _WIN_TASK_REGISTER_PS]
    run_fn = subprocess.run if runner is None else runner
    proc = run_fn(
        cmd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"Could not register Windows scheduled task {task_name!r}: {detail}")
    return {
        "platform": "win32",
        "task": task_name,
        "description": description,
        "enabled": True,
        "launcher": str(launcher.expanduser().resolve()),
        "scope": "current_user_limited",
    }


def unregister_windows_user_task(
    *,
    task_name: str,
    launcher: Path,
    runner=None,
) -> dict[str, Any]:
    """Remove an owned Windows Scheduled Task; refuses to remove tasks pointing to another launcher."""
    env = os.environ.copy()
    env.update({
        "WARY_TASK_NAME": task_name,
        "WARY_TASK_LAUNCHER": str(launcher.expanduser().resolve()),
    })
    cmd = [_windows_powershell_exe(), "-NoProfile", "-NonInteractive", "-Command", _WIN_TASK_UNREGISTER_PS]
    run_fn = subprocess.run if runner is None else runner
    proc = run_fn(
        cmd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"Could not remove Windows scheduled task {task_name!r}: {detail}")
    out_text = (proc.stdout or "").strip()
    return {
        "platform": "win32",
        "task": task_name,
        "enabled": False,
        "removed": "NOT_FOUND" not in out_text,
    }


def register_darwin_launch_agent(
    *,
    plist_path: Path,
    label: str,
    runner=None,
    launchctl_exe: str | None = None,
    uid: int | None = None,
) -> dict[str, Any]:
    """Load an already-written macOS LaunchAgent plist via launchctl without falsely reporting enabled on failure."""
    lc = launchctl_exe or shutil.which("launchctl")
    run_fn = subprocess.run if runner is None else runner
    resolved_uid = uid if uid is not None else (os.getuid() if hasattr(os, "getuid") else 501)
    domain = f"gui/{resolved_uid}"
    activated = False
    action_required: str | None = None
    if lc:
        run_fn([lc, "bootout", domain, str(plist_path)], capture_output=True, text=True)
        proc = run_fn([lc, "bootstrap", domain, str(plist_path)], capture_output=True, text=True)
        if proc.returncode != 0:
            proc = run_fn([lc, "load", "-w", str(plist_path)], capture_output=True, text=True)
        activated = proc.returncode == 0
        if not activated:
            detail = (proc.stderr or proc.stdout or "").strip()[:200]
            action_required = (
                f"Wrote LaunchAgent plist, but `launchctl bootstrap`/`load` failed ({detail}). "
                f'Run `launchctl bootstrap {domain} "{plist_path}"` in a logged-in macOS GUI session.'
            )
    else:
        action_required = (
            "Wrote LaunchAgent plist, but `launchctl` was not found on PATH; "
            f'run `launchctl bootstrap {domain} "{plist_path}"` manually.'
        )
    out: dict[str, Any] = {
        "platform": "darwin",
        "label": label,
        "plist": str(plist_path),
        "enabled": activated,
        "plist_written": True,
    }
    if action_required:
        out["action_required"] = action_required
    return out


def _launchctl_not_loaded(detail: str) -> bool:
    low = (detail or "").lower()
    return any(
        tok in low
        for tok in (
            "could not find service",
            "could not find specified service",
            "no such process",
            "not loaded",
        )
    )


def unregister_darwin_launch_agent(
    *,
    plist_path: Path,
    label: str,
    runner=None,
    launchctl_exe: str | None = None,
    uid: int | None = None,
) -> dict[str, Any]:
    """Unload a macOS LaunchAgent via launchctl before removing its plist; fail closed if unload fails."""
    lc = launchctl_exe or shutil.which("launchctl")
    run_fn = subprocess.run if runner is None else runner
    resolved_uid = uid if uid is not None else (os.getuid() if hasattr(os, "getuid") else 501)
    domain = f"gui/{resolved_uid}"
    existed = plist_path.exists()
    unloaded = False
    if lc:
        r1 = run_fn([lc, "bootout", f"{domain}/{label}"], capture_output=True, text=True)
        last_detail = (r1.stderr or r1.stdout or "").strip()
        if r1.returncode == 0:
            unloaded = True
        elif existed:
            r2 = run_fn([lc, "bootout", domain, str(plist_path)], capture_output=True, text=True)
            last_detail = (r2.stderr or r2.stdout or last_detail).strip()
            if r2.returncode == 0:
                unloaded = True
            else:
                r3 = run_fn([lc, "unload", "-w", str(plist_path)], capture_output=True, text=True)
                last_detail = (r3.stderr or r3.stdout or last_detail).strip()
                if r3.returncode == 0:
                    unloaded = True
                elif not _launchctl_not_loaded(last_detail):
                    raise RuntimeError(
                        f"Could not unload macOS LaunchAgent {label!r} via launchctl ({last_detail[:200]}); "
                        f'preserved {plist_path}. Run `launchctl bootout {domain}/{label}` in a logged-in macOS GUI session.'
                    )
        elif not _launchctl_not_loaded(last_detail):
            raise RuntimeError(
                f"Could not verify macOS LaunchAgent {label!r} removal via launchctl ({last_detail[:200]}). "
                f"Run `launchctl bootout {domain}/{label}` in a logged-in macOS GUI session."
            )
    elif existed:
        raise RuntimeError(
            f"Could not unload macOS LaunchAgent {label!r}: `launchctl` was not found on PATH; preserved {plist_path}. "
            f'Run `launchctl bootout {domain}/{label}` before removing the plist.'
        )
    plist_path.unlink(missing_ok=True)
    return {
        "platform": "darwin",
        "label": label,
        "plist": str(plist_path),
        "enabled": False,
        "unloaded": unloaded,
        "removed": existed,
    }


def register_bin_on_user_path(
    bin_dir: Path,
    *,
    allow_system_edit: bool = True,
    home: Path | None = None,
) -> dict[str, Any]:
    """Idempotently add `<state_root>/bin` to the persistent user PATH so `wary` works from any terminal."""
    resolved = bin_dir.expanduser().resolve()
    norm_target = os.path.normcase(str(resolved).rstrip("\\/"))
    if not allow_system_edit or os.environ.get("WARY_NO_PATH_UPDATE") or os.environ.get("COLD_GATE_SETUP"):
        return {
            "registered": False,
            "already_on_path": False,
            "skipped": True,
            "bin_dir": str(resolved),
        }
    import tempfile
    temp_root = Path(tempfile.gettempdir()).resolve()
    if resolved.is_relative_to(temp_root):
        return {
            "registered": False,
            "already_on_path": False,
            "skipped": True,
            "reason": "temporary_directory",
            "bin_dir": str(resolved),
        }
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
                try:
                    existing, reg_type = winreg.QueryValueEx(key, "Path")
                except FileNotFoundError:
                    existing, reg_type = "", winreg.REG_EXPAND_SZ
                parts = [p.strip() for p in str(existing).split(";") if p.strip()]
                if any(os.path.normcase(p.rstrip("\\/")) == norm_target for p in parts):
                    return {"registered": True, "already_on_path": True, "bin_dir": str(resolved)}
                parts.append(str(resolved))
                winreg.SetValueEx(key, "Path", 0, reg_type, ";".join(parts))
            try:
                # Notify Explorer / new terminals of the updated HKCU Environment without blocking.
                ctypes.windll.user32.SendMessageTimeoutW(
                    0xFFFF, 0x001A, 0, "Environment", 0x0002, 1000, ctypes.byref(ctypes.c_ulong())
                )
            except (OSError, AttributeError):
                pass
            return {"registered": True, "already_on_path": False, "bin_dir": str(resolved), "restart_terminal": True}
        except OSError as exc:
            return {
                "registered": False,
                "already_on_path": False,
                "bin_dir": str(resolved),
                "error": type(exc).__name__,
                "action_required": (
                    f"Could not update Windows user PATH ({type(exc).__name__}). "
                    f"If running inside an agent sandbox (such as Codex), re-run `wary setup --init` outside "
                    f"the sandbox, pass `--no-path` to skip, or add {resolved} to your user PATH manually."
                ),
            }

    # macOS / Linux: link into ~/.local/bin/wary and ensure export in shell rc when needed.
    user_home = (home or Path.home()).expanduser().resolve()
    try:
        local_bin = user_home / ".local/bin"
        local_bin.mkdir(parents=True, exist_ok=True)
        shim = resolved / "wary"
        link = local_bin / "wary"
        if shim.is_file():
            if link.is_symlink():
                try:
                    existing_target = Path(os.path.abspath(os.path.join(str(link.parent), os.readlink(link))))
                except OSError:
                    existing_target = None
                if existing_target != shim:
                    is_wary_owned = (
                        not link.exists()
                        or (existing_target is not None and existing_target.name == "wary" and existing_target.parent.name == "bin")
                    )
                    if not is_wary_owned:
                        return {
                            "registered": False,
                            "already_on_path": False,
                            "bin_dir": str(resolved),
                            "error": "ExistingUnownedEntry",
                            "action_required": f"Refused to overwrite non-Wary symlink at {link}; add {resolved} to PATH manually.",
                        }
                    link.unlink()
                    os.symlink(shim, link)
            elif link.exists():
                return {
                    "registered": False,
                    "already_on_path": False,
                    "bin_dir": str(resolved),
                    "error": "ExistingUnownedEntry",
                    "action_required": f"Refused to overwrite existing file at {link}; add {resolved} to PATH manually.",
                }
            else:
                os.symlink(shim, link)
        profile_updated: list[str] = []
        marker = "# wary-cli-path"
        export_line = f'export PATH="{resolved}:$PATH"  {marker}\n'
        rc_targets = [user_home / rc_name for rc_name in (".zshrc", ".bashrc") if (user_home / rc_name).is_file()]
        if not rc_targets and sys.platform == "darwin":
            rc_targets = [user_home / ".zshrc"]
        for rc_path in rc_targets:
            text = rc_path.read_text(encoding="utf-8", errors="replace") if rc_path.is_file() else ""
            if str(resolved) not in text and marker not in text:
                sep = "" if (not text or text.endswith("\n")) else "\n"
                rc_path.write_text(text + sep + export_line, encoding="utf-8")
                profile_updated.append(str(rc_path))
        return {
            "registered": True,
            "already_on_path": False,
            "bin_dir": str(resolved),
            "profiles_updated": profile_updated,
            "restart_terminal": bool(profile_updated),
        }
    except OSError as exc:
        return {
            "registered": False,
            "already_on_path": False,
            "bin_dir": str(resolved),
            "error": type(exc).__name__,
            "action_required": (
                f"Could not register {resolved} on user PATH ({type(exc).__name__}). "
                f"If running inside an agent sandbox, re-run `wary setup --init` outside the sandbox, "
                f"pass `--no-path` to skip, or add `export PATH=\"{resolved}:$PATH\"` to your shell profile."
            ),
        }


def is_dev_runtime_root(root: Path) -> bool:
    """Return True when root (or any ancestor, e.g. <dev_root>/data) is a developer multi-plane installation."""
    resolved = root.expanduser().resolve()
    for candidate in (resolved, *resolved.parents):
        try:
            if candidate.joinpath("runtime", "current", "private-runtime.json").is_file():
                return True
        except OSError:
            continue
    return False


def assert_not_dev_runtime(root: Path) -> None:
    """Refuse overwriting a developer multi-plane installation."""
    if is_dev_runtime_root(root):
        raise ValueError(f"Refused: {root} contains a developer multi-plane installation.")


def _run_probe(cmd: list[str], *, timeout: int = 8) -> str:
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(cmd, **kwargs)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return (proc.stdout or "").strip() if proc.returncode == 0 else ""


def detect_gpu() -> dict[str, Any]:
    """Detect local GPU hardware and recommend GPU/BYOM vs CPU ONNX embedding fallback."""
    gpus: list[str] = []
    has_suitable = False
    reason = "No suitable discrete or Apple Silicon GPU detected; CPU ONNX Nomic fallback is available."

    nvidia = shutil.which("nvidia-smi")
    if nvidia:
        out = _run_probe([nvidia, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"])
        for line in out.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if not parts or not parts[0]:
                continue
            gpus.append(f"{parts[0]} ({parts[1]} MiB)" if len(parts) > 1 and parts[1] else parts[0])
            try:
                if len(parts) > 1 and int(float(parts[1])) >= 6000:
                    has_suitable = True
            except ValueError:
                has_suitable = True
        if has_suitable:
            reason = "NVIDIA GPU detected; recommend local GPU runtime (llama.cpp, Ollama, or LM Studio) or BYOM."

    if not gpus and sys.platform == "darwin":
        out = _run_probe(["system_profiler", "SPDisplaysDataType"])
        for line in out.splitlines():
            m = re.match(r"\s*Chipset Model:\s*(.+)", line)
            if m:
                model = m.group(1).strip()
                gpus.append(model)
                if re.search(r"\bApple M\d|\bRadeon Pro\b|\bAMD\b", model, re.I):
                    has_suitable = True
        if has_suitable:
            reason = "Apple Silicon / discrete macOS GPU detected; recommend local GPU runtime (llama.cpp, Ollama, or LM Studio) or BYOM."

    if not gpus and os.name == "nt":
        ps = shutil.which("powershell.exe")
        if ps:
            out = _run_probe([
                ps, "-NoProfile", "-NonInteractive", "-Command",
                "Get-CimInstance Win32_VideoController | ForEach-Object { \"$($_.Name)|$($_.AdapterRAM)\" }",
            ])
            for line in out.splitlines():
                name, _, ram = line.partition("|")
                name = name.strip()
                if not name:
                    continue
                gpus.append(name)
                if re.search(r"NVIDIA|GeForce|RTX|Radeon\s+(RX|Pro|80[56]0S|7900|7800|6900|6800)|Arc\s+A\d", name, re.I):
                    has_suitable = True
            if has_suitable:
                reason = "Capable GPU detected; recommend local GPU runtime (llama.cpp, Ollama, or LM Studio) or BYOM."

    if not gpus and sys.platform.startswith("linux"):
        lspci = shutil.which("lspci")
        if lspci:
            out = _run_probe([lspci])
            for line in out.splitlines():
                if re.search(r"VGA|3D|Display", line, re.I):
                    gpus.append(line.strip())
                    if re.search(r"NVIDIA|AMD/ATI.*(Radeon|RX|Instinct)", line, re.I):
                        has_suitable = True
            if has_suitable:
                reason = "Capable Linux GPU detected; recommend local GPU runtime (llama.cpp, Ollama, or LM Studio) or BYOM."

    return {
        "platform": sys.platform,
        "arch": platform.machine(),
        "gpus": gpus,
        "has_suitable_gpu": has_suitable,
        "recommendation": "gpu_local_or_byom" if has_suitable else "cpu_onnx_fallback",
        "reason": reason,
    }


_DISALLOWED_LOCAL_CTRL_RE = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029]")
_MAX_LOCAL_DISCOVERY_BYTES = 524_288  # 512 KiB cap per loopback discovery response
_LOCAL_DISCOVERY_DEFAULT_TIMEOUT = 0.75
_LOCAL_DISCOVERY_WALL_BUDGET = 2.5
_OLLAMA_SHOW_CAP = 16
_LLAMA_ROUTER_PROPS_CAP = 8
_LLAMA_META_KEYS = frozenset({"n_ctx_train", "vocab_type", "n_embd", "n_params", "n_vocab"})
_LLAMA_EMBED_FLAGS = frozenset({
    "--embedding",
    "--embeddings",
    "--embedding=1",
    "--embedding=true",
    "--embeddings=1",
    "--embeddings=true",
})
_EMBEDDING_FAMILY_SUBSTRS = ("bert", "bge", "mxbai", "minilm", "nomic-embed", "snowflake-arctic-embed")
_EMBEDDING_FAMILY_EXACT_OR_PREFIX = ("e5", "gte")


def _positive_int(value: Any) -> int | None:
    return value if type(value) is int and value > 0 else None


def _clean_model_id(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    candidate = raw.strip()
    if not candidate or _DISALLOWED_LOCAL_CTRL_RE.search(candidate):
        return None
    return candidate


def _is_embedding_family(details: Any) -> bool:
    """Detect embedding-only model families (e.g. Ollama <0.6.4 fallback without capabilities[])."""
    if not isinstance(details, dict):
        return False
    families: list[str] = []
    fam = details.get("family")
    if isinstance(fam, str) and fam.strip():
        families.append(fam.strip().lower())
    raw_fams = details.get("families")
    if isinstance(raw_fams, list):
        for item in raw_fams:
            if isinstance(item, str) and item.strip():
                families.append(item.strip().lower())
    for name in families:
        if any(sub in name for sub in _EMBEDDING_FAMILY_SUBSTRS):
            return True
        if any(name == p or name.startswith(f"{p}-") or name.startswith(f"{p}_") for p in _EMBEDDING_FAMILY_EXACT_OR_PREFIX):
            return True
    return False


def _is_connection_refused_error(exc: BaseException) -> bool:
    if isinstance(exc, ConnectionRefusedError):
        return True
    if isinstance(exc, URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, ConnectionRefusedError):
            return True
        if isinstance(reason, OSError) and getattr(reason, "errno", None) in (errno.ECONNREFUSED, 10061, 61, 111):
            return True
    if isinstance(exc, OSError) and getattr(exc, "errno", None) in (errno.ECONNREFUSED, 10061, 61, 111):
        return True
    return False


def _is_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    if isinstance(exc, URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return True
    return False


def _extract_local_model_ids(payload: Any, *, max_models: int = 50) -> list[str]:
    """Extract ordered, deduplicated model IDs from OpenAI `/v1/models`, LM Studio, or Ollama `/api/tags` JSON payloads."""
    candidate_lists: list[list[Any]] = []
    if isinstance(payload, dict):
        if isinstance(payload.get("data"), list):
            candidate_lists.append(payload["data"])
        if isinstance(payload.get("models"), list):
            candidate_lists.append(payload["models"])
        if not candidate_lists:
            return []
    elif isinstance(payload, list):
        candidate_lists.append(payload)
    else:
        return []
    models: list[str] = []
    seen: set[str] = set()
    for raw_items in candidate_lists:
        for item in raw_items:
            candidate: str | None = None
            if isinstance(item, str):
                candidate = _clean_model_id(item)
            elif isinstance(item, dict):
                for key in ("id", "key", "name", "model"):
                    val = _clean_model_id(item.get(key))
                    if val:
                        candidate = val
                        break
            if candidate and candidate not in seen:
                seen.add(candidate)
                models.append(candidate)
                if len(models) >= max_models:
                    return models
        if models:
            break
    return models


def _classify_local_llm_endpoint(
    base_url: str,
    *,
    configured: bool = False,
    api_base: str | None = None,
    detected_kind: str | None = None,
) -> tuple[str, str]:
    """Return `(server_kind, openai_compatible_api_base)` from response-signature classification (never port guessing)."""
    cleaned = base_url.rstrip("/")
    kind = detected_kind or ("configured" if configured else "openai-compatible")
    if api_base:
        return kind, api_base.rstrip("/")
    if cleaned.endswith("/v1"):
        resolved_base = cleaned
    elif cleaned.endswith("/api/tags"):
        resolved_base = cleaned[: -len("/api/tags")] + "/v1"
    else:
        resolved_base = f"{cleaned}/v1"
    return kind, resolved_base


def _configured_local_llm_probes(configured_url: str) -> tuple[str, tuple[tuple[str, str], ...], tuple[str, int]] | None:
    """Validate a configured loopback LLM URL and derive ordered `(probe_url, api_base)` pairs."""
    if not configured_url or _DISALLOWED_LOCAL_CTRL_RE.search(configured_url) or any(ch.isspace() for ch in configured_url):
        return None
    parsed = urlsplit(configured_url)
    host = (parsed.hostname or "").strip().lower()
    if parsed.scheme not in ("http", "https") or host not in ("127.0.0.1", "localhost", "::1"):
        return None
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        return None
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return None
    if not (1 <= port <= 65535):
        return None

    base = configured_url.rstrip("/")
    for suffix in ("/chat/completions", "/responses"):
        if base.endswith(suffix):
            base = base[: -len(suffix)].rstrip("/")
            break

    origin_key = ("127.0.0.1" if host == "localhost" else host, port)
    path_only = urlsplit(base).path.rstrip("/")
    if path_only.endswith("/api/tags"):
        root = base[: -len("/api/tags")].rstrip("/")
        probes = ((base, f"{root}/v1"), (f"{root}/v1/models", f"{root}/v1"))
    elif path_only.endswith("/models"):
        api_base = base[: -len("/models")].rstrip("/")
        probes = ((base, api_base),)
    elif path_only.endswith("/v1"):
        probes = ((f"{base}/models", base),)
    elif path_only:
        probes = ((f"{base}/models", base), (f"{base}/v1/models", f"{base}/v1"))
    else:
        probes = ((f"{base}/v1/models", f"{base}/v1"), (f"{base}/api/tags", f"{base}/v1"))
    return base, probes, origin_key


def _probe_loopback_json(
    url: str,
    *,
    timeout: float = _LOCAL_DISCOVERY_DEFAULT_TIMEOUT,
    api_key: str | None = None,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    deadline: float | None = None,
    query_params: dict[str, str] | None = None,
) -> tuple[str, int | None, Any]:
    """Perform a single loopback JSON probe with strict origin/body/content-type guards.

    Returns `(outcome, http_status, payload)` where `outcome` is one of:
    `ok`, `auth_required`, `loading`, `not_found`, `http_error`, `non_json`, `refused`, `timeout`, `error`.
    Never sends an `Authorization` header unless `api_key` is explicitly provided and non-empty.
    """
    if not url or _DISALLOWED_LOCAL_CTRL_RE.search(url) or any(ch.isspace() for ch in url):
        return "error", None, None
    parsed = urlsplit(url)
    host = (parsed.hostname or "").strip().lower()
    if parsed.scheme not in ("http", "https") or host not in ("127.0.0.1", "localhost", "::1"):
        return "error", None, None
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        return "error", None, None

    eff_timeout = timeout
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0.01:
            return "timeout", None, None
        eff_timeout = min(timeout, remaining)

    target_url = url
    if query_params:
        qs = "&".join(f"{quote(str(k), safe='')}={quote(str(v), safe='')}" for k, v in query_params.items())
        target_url = f"{url}?{qs}"

    headers = {"Accept": "application/json", "User-Agent": "WaryEngine-Setup/1.0"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    data: bytes | None = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body, ensure_ascii=True).encode("utf-8")

    def _is_html_headers(hdrs: Any) -> bool:
        if hdrs is None:
            return False
        getter = getattr(hdrs, "get", None)
        if not callable(getter):
            return False
        ctype = str(getter("Content-Type") or "").split(";", 1)[0].strip().lower()
        return ctype in ("text/html", "application/xhtml+xml")

    req = Request(target_url, data=data, headers=headers, method=method)
    try:
        with _open_loopback(req, timeout=eff_timeout) as resp:
            status = getattr(resp, "status", 200)
            if status in (401, 403):
                return "auth_required", status, None
            if status == 503:
                if _is_html_headers(getattr(resp, "headers", None)):
                    return "non_json", status, None
                raw_503 = resp.read(_MAX_LOCAL_DISCOVERY_BYTES + 1)
                if len(raw_503) > _MAX_LOCAL_DISCOVERY_BYTES:
                    return "non_json", status, None
                try:
                    return "loading", status, json.loads(raw_503.decode("utf-8", errors="replace"))
                except ValueError:
                    return "loading", status, raw_503.decode("utf-8", errors="replace")[:512]
            if status in (404, 405, 501):
                return "not_found", status, None
            if status != 200:
                return "http_error", status, None
            if _is_html_headers(getattr(resp, "headers", None)):
                return "non_json", status, None
            raw = resp.read(_MAX_LOCAL_DISCOVERY_BYTES + 1)
            if len(raw) > _MAX_LOCAL_DISCOVERY_BYTES:
                return "non_json", status, None
            try:
                payload = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                return "non_json", status, None
            return "ok", status, payload
    except HTTPError as exc:
        try:
            code = getattr(exc, "code", None)
            if code in (401, 403):
                return "auth_required", code, None
            if code == 503:
                if _is_html_headers(getattr(exc, "headers", None)):
                    return "non_json", code, None
                try:
                    raw_503 = exc.read(_MAX_LOCAL_DISCOVERY_BYTES + 1)
                except Exception:
                    return "http_error", code, None
                if len(raw_503) > _MAX_LOCAL_DISCOVERY_BYTES:
                    return "non_json", code, None
                txt = raw_503.decode("utf-8", errors="replace")
                try:
                    return "loading", code, json.loads(txt)
                except ValueError:
                    return "loading", code, txt[:512]
            if code in (404, 405, 501):
                return "not_found", code, None
            return "http_error", code, None
        finally:
            try:
                exc.close()
            except Exception:
                pass
    except Exception as exc:
        if _is_connection_refused_error(exc):
            return "refused", None, None
        if _is_timeout_error(exc):
            return "timeout", None, None
        return "error", None, None


def _probe_local_llm_details(
    url: str,
    *,
    timeout: float = _LOCAL_DISCOVERY_DEFAULT_TIMEOUT,
    api_key: str | None = None,
) -> tuple[bool, list[str]]:
    """Verify a loopback LLM API responds HTTP 200 with >=1 extractable model ID and return `(ready, model_ids)`."""
    outcome, _status, payload = _probe_loopback_json(url, timeout=timeout, api_key=api_key)
    if outcome != "ok":
        return False, []
    models = _extract_local_model_ids(payload)
    return bool(models), models


def _probe_local_llm_http(
    url: str,
    *,
    timeout: float = _LOCAL_DISCOVERY_DEFAULT_TIMEOUT,
    api_key: str | None = None,
) -> bool:
    """Verify a loopback LLM API responds HTTP 200 with at least one loaded/available model (no redirects or proxies)."""
    ok, _models = _probe_local_llm_details(url, timeout=timeout, api_key=api_key)
    return ok


_DEFAULT_PROBE_LOCAL_LLM_HTTP = _probe_local_llm_http


def _build_discovered_server(
    *,
    label: str,
    api_base: str,
    kind: str,
    status: str,
    chat_models: list[str] | None = None,
    embedding_models: list[str] | None = None,
    loaded_models: list[str] | None = None,
    context_lengths: dict[str, int] | None = None,
    extra_models: list[str] | None = None,
) -> dict[str, Any]:
    chat = list(dict.fromkeys(chat_models or ()))
    embed = [m for m in dict.fromkeys(embedding_models or ()) if m not in chat]
    loaded = list(dict.fromkeys(loaded_models or ()))
    ordered_models = list(dict.fromkeys([*chat, *(extra_models or ()), *embed]))
    return {
        "url": label,
        "api_base": api_base.rstrip("/"),
        "kind": kind,
        "status": status,
        "models": ordered_models,
        "chat_models": chat,
        "embedding_models": embed,
        "loaded_models": loaded,
        "context_lengths": dict(context_lengths or {}),
    }


def _try_ollama_origin(
    origin_root: str,
    label: str,
    *,
    timeout: float,
    api_key: str | None,
    deadline: float | None,
) -> tuple[dict[str, Any] | None, bool]:
    """Probe Ollama native endpoints (`/api/tags` -> `/api/ps` + bounded `/api/show`, fallback `/v1/models`).

    Returns `(server_or_None, fatal_stop)` where `fatal_stop` is True on connection refused or timeout.
    """
    api_base = f"{origin_root}/v1"
    outcome, _st, payload = _probe_loopback_json(
        f"{origin_root}/api/tags",
        timeout=timeout,
        api_key=api_key,
        deadline=deadline,
    )
    if outcome in ("refused", "timeout"):
        return None, True
    if outcome == "auth_required":
        return _build_discovered_server(label=label, api_base=api_base, kind="ollama", status="auth_required"), True
    if outcome != "ok" or not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
        return None, False

    raw_models = payload["models"]
    # Require Ollama /api/tags item shape when non-empty (name/model/digest/details/modified_at).
    if raw_models and not any(
        isinstance(item, dict) and any(k in item for k in ("name", "model", "digest", "details", "modified_at"))
        for item in raw_models
    ):
        return None, False

    if not raw_models:
        # Empty /api/tags: check /v1/models fallback (preserves compat with proxy/override setups) before idle_unloaded.
        o2, _st2, p2 = _probe_loopback_json(
            f"{origin_root}/v1/models",
            timeout=timeout,
            api_key=api_key,
            deadline=deadline,
        )
        if o2 == "ok":
            fb_models = _extract_local_model_ids(p2)
            if fb_models:
                return _build_discovered_server(
                    label=label,
                    api_base=api_base,
                    kind="ollama",
                    status="ready",
                    chat_models=fb_models,
                ), True
        if o2 == "auth_required":
            return _build_discovered_server(label=label, api_base=api_base, kind="ollama", status="auth_required"), True
        return _build_discovered_server(label=label, api_base=api_base, kind="ollama", status="idle_unloaded"), True

    ordered_ids: list[str] = []
    details_by_id: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()
    for item in raw_models:
        if not isinstance(item, dict):
            continue
        mid = _clean_model_id(item.get("name")) or _clean_model_id(item.get("model"))
        if not mid or mid in seen:
            continue
        seen.add(mid)
        ordered_ids.append(mid)
        if isinstance(item.get("details"), dict):
            details_by_id[mid] = item["details"]
        if len(ordered_ids) >= 50:
            break

    if not ordered_ids:
        return None, False

    loaded_models: list[str] = []
    context_lengths: dict[str, int] = {}
    ps_outcome, _ps_st, ps_payload = _probe_loopback_json(
        f"{origin_root}/api/ps",
        timeout=timeout,
        api_key=api_key,
        deadline=deadline,
    )
    if ps_outcome == "ok" and isinstance(ps_payload, dict) and isinstance(ps_payload.get("models"), list):
        for pitem in ps_payload["models"]:
            if not isinstance(pitem, dict):
                continue
            pmid = _clean_model_id(pitem.get("name")) or _clean_model_id(pitem.get("model"))
            if not pmid:
                continue
            if pmid not in loaded_models:
                loaded_models.append(pmid)
            ctx = _positive_int(pitem.get("context_length"))
            if ctx is not None:
                context_lengths[pmid] = ctx

    # Classify capabilities via bounded POST /api/show (loaded models first, <= 16 models; never loads models).
    loaded_set = set(loaded_models)
    show_order = [*[m for m in ordered_ids if m in loaded_set], *[m for m in ordered_ids if m not in loaded_set]]
    roles: dict[str, str] = {}
    for mid in show_order[:_OLLAMA_SHOW_CAP]:
        if deadline is not None and (deadline - time.monotonic()) <= 0.05:
            break
        so, _sst, spayload = _probe_loopback_json(
            f"{origin_root}/api/show",
            method="POST",
            body={"model": mid},
            timeout=timeout,
            api_key=api_key,
            deadline=deadline,
        )
        if so == "ok" and isinstance(spayload, dict):
            caps = spayload.get("capabilities")
            if isinstance(caps, list) and caps:
                norm_caps = {str(c).strip().lower() for c in caps if isinstance(c, str)}
                if "completion" in norm_caps:
                    roles[mid] = "chat"
                elif "embedding" in norm_caps:
                    roles[mid] = "embedding"
                else:
                    roles[mid] = "other"
            else:
                show_details = spayload.get("details") if isinstance(spayload.get("details"), dict) else details_by_id.get(mid)
                roles[mid] = "embedding" if _is_embedding_family(show_details) else "unknown"
            if mid not in context_lengths and isinstance(spayload.get("model_info"), dict):
                for mk, mv in spayload["model_info"].items():
                    if isinstance(mk, str) and mk.endswith(".context_length"):
                        ctx = _positive_int(mv)
                        if ctx is not None:
                            context_lengths[mid] = ctx
                            break
        else:
            roles[mid] = "embedding" if _is_embedding_family(details_by_id.get(mid)) else "unknown"
            if so in ("refused", "timeout"):
                break

    for mid in ordered_ids:
        if mid not in roles:
            roles[mid] = "embedding" if _is_embedding_family(details_by_id.get(mid)) else "unknown"

    chat_models = [m for m in ordered_ids if roles.get(m) in ("chat", "unknown")]
    embedding_models = [m for m in ordered_ids if roles.get(m) == "embedding"]
    other_models = [m for m in ordered_ids if roles.get(m) == "other"]
    if chat_models:
        status = "ready"
    elif embedding_models:
        status = "embedding_only"
    else:
        status = "idle_unloaded"
    return _build_discovered_server(
        label=label,
        api_base=api_base,
        kind="ollama",
        status=status,
        chat_models=chat_models,
        embedding_models=embedding_models,
        loaded_models=[m for m in loaded_models if m in seen],
        context_lengths=context_lengths,
        extra_models=other_models,
    ), True


def _try_lmstudio_origin(
    origin_root: str,
    label: str,
    *,
    timeout: float,
    api_key: str | None,
    deadline: float | None,
) -> tuple[dict[str, Any] | None, bool]:
    """Probe LM Studio native endpoints (`/api/v1/models` 0.4.0+ -> `/api/v0/models` 0.3.6+)."""
    api_base = f"{origin_root}/v1"

    # 1. LM Studio 0.4.0+: GET /api/v1/models
    o1, _st1, p1 = _probe_loopback_json(
        f"{origin_root}/api/v1/models",
        timeout=timeout,
        api_key=api_key,
        deadline=deadline,
    )
    if o1 in ("refused", "timeout"):
        return None, True
    if o1 == "auth_required":
        return _build_discovered_server(label=label, api_base=api_base, kind="lm-studio", status="auth_required"), True
    if o1 == "ok" and isinstance(p1, dict) and isinstance(p1.get("models"), list):
        items = p1["models"]
        is_lms_v1 = (not items and "data" not in p1) or any(
            isinstance(it, dict)
            and (
                "key" in it
                or "loaded_instances" in it
                or str(it.get("type") or "").strip().lower() in ("llm", "vlm", "embedding", "embeddings", "decision")
            )
            for it in items
        )
        if is_lms_v1:
            chat_models: list[str] = []
            embedding_models: list[str] = []
            loaded_models: list[str] = []
            context_lengths: dict[str, int] = {}
            other_models: list[str] = []
            for it in items:
                if not isinstance(it, dict):
                    continue
                mid = _clean_model_id(it.get("key")) or _clean_model_id(it.get("id"))
                if not mid:
                    continue
                mtype = str(it.get("type") or "").strip().lower()
                loaded_instances = it.get("loaded_instances")
                is_loaded = isinstance(loaded_instances, list) and len(loaded_instances) > 0
                ctx = None
                if is_loaded and isinstance(loaded_instances[0], dict):
                    cfg = loaded_instances[0].get("config")
                    if isinstance(cfg, dict):
                        ctx = _positive_int(cfg.get("context_length"))
                if ctx is None:
                    ctx = _positive_int(it.get("max_context_length"))
                if ctx is not None:
                    context_lengths[mid] = ctx
                if is_loaded and mid not in loaded_models:
                    loaded_models.append(mid)
                if mtype in ("llm", "vlm", ""):
                    if mid not in chat_models:
                        chat_models.append(mid)
                elif mtype in ("embedding", "embeddings"):
                    if mid not in embedding_models:
                        embedding_models.append(mid)
                else:
                    if mid not in other_models:
                        other_models.append(mid)
            if any(m in loaded_models for m in chat_models):
                status = "ready"
            elif chat_models:
                status = "idle_unloaded"
            elif embedding_models:
                status = "embedding_only"
            else:
                status = "idle_unloaded"
            return _build_discovered_server(
                label=label,
                api_base=api_base,
                kind="lm-studio",
                status=status,
                chat_models=chat_models,
                embedding_models=embedding_models,
                loaded_models=loaded_models,
                context_lengths=context_lengths,
                extra_models=other_models,
            ), True

    # 2. LM Studio 0.3.6+: GET /api/v0/models
    o0, _st0, p0 = _probe_loopback_json(
        f"{origin_root}/api/v0/models",
        timeout=timeout,
        api_key=api_key,
        deadline=deadline,
    )
    if o0 in ("refused", "timeout"):
        return None, True
    if o0 == "auth_required":
        return _build_discovered_server(label=label, api_base=api_base, kind="lm-studio", status="auth_required"), True
    if o0 == "ok" and isinstance(p0, dict) and isinstance(p0.get("data"), list):
        items = p0["data"]
        is_lms_v0 = (not items) or any(
            isinstance(it, dict)
            and (
                "state" in it
                or "max_context_length" in it
                or "loaded_context_length" in it
                or str(it.get("type") or "").strip().lower() in ("llm", "vlm", "embeddings", "embedding")
            )
            for it in items
        )
        if is_lms_v0:
            chat_models = []
            embedding_models = []
            loaded_models = []
            context_lengths = {}
            other_models = []
            for it in items:
                if not isinstance(it, dict):
                    continue
                mid = _clean_model_id(it.get("id"))
                if not mid:
                    continue
                mtype = str(it.get("type") or "").strip().lower()
                is_loaded = str(it.get("state") or "").strip().lower() == "loaded"
                ctx = _positive_int(it.get("loaded_context_length")) or _positive_int(it.get("max_context_length"))
                if ctx is not None:
                    context_lengths[mid] = ctx
                if is_loaded and mid not in loaded_models:
                    loaded_models.append(mid)
                if mtype in ("llm", "vlm", ""):
                    if mid not in chat_models:
                        chat_models.append(mid)
                elif mtype in ("embedding", "embeddings"):
                    if mid not in embedding_models:
                        embedding_models.append(mid)
                else:
                    if mid not in other_models:
                        other_models.append(mid)
            if any(m in loaded_models for m in chat_models):
                status = "ready"
            elif chat_models:
                status = "idle_unloaded"
            elif embedding_models:
                status = "embedding_only"
            else:
                status = "idle_unloaded"
            return _build_discovered_server(
                label=label,
                api_base=api_base,
                kind="lm-studio",
                status=status,
                chat_models=chat_models,
                embedding_models=embedding_models,
                loaded_models=loaded_models,
                context_lengths=context_lengths,
                extra_models=other_models,
            ), True

    return None, False


def _is_loading_503_payload(payload: Any) -> bool:
    """Return True only when a 503 payload explicitly indicates an LLM server loading a model."""
    if payload is None:
        return False
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            if err.get("type") == "unavailable_error":
                return True
            msg = err.get("message")
            if isinstance(msg, str) and "loading" in msg.lower():
                return True
        elif isinstance(err, str) and "loading" in err.lower():
            return True
        status_val = payload.get("status")
        if isinstance(status_val, str) and "loading" in status_val.lower():
            return True
        return False
    if isinstance(payload, str):
        return "loading model" in payload.lower()
    return False


def _try_openai_or_llama_origin(
    origin_root: str,
    label: str,
    models_url: str,
    api_base: str,
    *,
    is_configured: bool,
    probe_health_first: bool,
    allow_props: bool,
    timeout: float,
    api_key: str | None,
    deadline: float | None,
) -> tuple[dict[str, Any] | None, bool]:
    """Probe `llama-server` (`/health` -> `/v1/models` -> `/props`) or generic OpenAI-compatible `/v1/models`."""
    llama_health_seen = False
    if probe_health_first:
        ho, _hst, hpayload = _probe_loopback_json(
            f"{origin_root}/health",
            timeout=timeout,
            api_key=api_key,
            deadline=deadline,
        )
        if ho in ("refused", "timeout"):
            return None, True
        if ho == "loading" and _is_loading_503_payload(hpayload):
            return _build_discovered_server(label=label, api_base=api_base, kind="llama-server", status="loading"), True
        if ho == "ok" and isinstance(hpayload, dict):
            hstatus = str(hpayload.get("status") or "").strip().lower()
            if hstatus == "ok":
                llama_health_seen = True
            elif "loading" in hstatus:
                return _build_discovered_server(label=label, api_base=api_base, kind="llama-server", status="loading"), True

    mo, _mst, mpayload = _probe_loopback_json(
        models_url,
        timeout=timeout,
        api_key=api_key,
        deadline=deadline,
    )
    if mo in ("refused", "timeout"):
        return None, True
    if mo == "auth_required":
        kind = "llama-server" if llama_health_seen else ("configured" if is_configured else "openai-compatible")
        return _build_discovered_server(label=label, api_base=api_base, kind=kind, status="auth_required"), True
    if mo == "loading" and _is_loading_503_payload(mpayload):
        kind = "llama-server" if (llama_health_seen or not is_configured) else "configured"
        return _build_discovered_server(label=label, api_base=api_base, kind=kind, status="loading"), True
    if mo != "ok":
        return None, False

    raw_lists: list[list[Any]] = []
    if isinstance(mpayload, dict):
        if isinstance(mpayload.get("data"), list):
            raw_lists.append(mpayload["data"])
        if isinstance(mpayload.get("models"), list):
            raw_lists.append(mpayload["models"])
    elif isinstance(mpayload, list):
        raw_lists.append(mpayload)

    is_llama = False
    is_ollama = False
    is_lmstudio = False
    router_mode = False
    loading_any = False
    chat_models: list[str] = []
    embedding_models: list[str] = []
    loaded_models: list[str] = []
    context_lengths: dict[str, int] = {}
    seen_ids: set[str] = set()

    for raw_items in raw_lists:
        batch_added = 0
        for item in raw_items:
            mid: str | None = None
            if isinstance(item, str):
                mid = _clean_model_id(item)
            elif isinstance(item, dict):
                for key in ("id", "key", "name", "model"):
                    mid = _clean_model_id(item.get(key))
                    if mid:
                        break
            if not mid or mid in seen_ids:
                continue
            seen_ids.add(mid)
            batch_added += 1

            is_embed = False
            if isinstance(item, dict):
                owned_by = str(item.get("owned_by") or "").strip().lower()
                if owned_by in ("llama.cpp", "llamacpp"):
                    is_llama = True
                elif owned_by == "library":
                    is_ollama = True
                elif owned_by == "organization_owner":
                    is_lmstudio = True

                meta = item.get("meta")
                if isinstance(meta, dict) and any(k in meta for k in _LLAMA_META_KEYS):
                    is_llama = True
                    ctx_train = _positive_int(meta.get("n_ctx_train"))
                    if ctx_train is not None:
                        context_lengths[mid] = ctx_train

                st_obj = item.get("status")
                if isinstance(st_obj, dict) and isinstance(st_obj.get("value"), str):
                    is_llama = True
                    router_mode = True
                    sval = st_obj["value"].strip().lower()
                    sargs = [str(a).strip().lower() for a in (st_obj.get("args") or []) if isinstance(a, str)]
                    if any(a in _LLAMA_EMBED_FLAGS for a in sargs):
                        is_embed = True
                    if sval == "loaded":
                        loaded_models.append(mid)
                    elif sval == "loading":
                        loading_any = True
                if item.get("embedding") is True or item.get("is_embedding") is True:
                    is_embed = True

            if is_embed:
                embedding_models.append(mid)
            else:
                chat_models.append(mid)
            if len(seen_ids) >= 50:
                break
        if batch_added:
            break

    if not seen_ids and not is_llama and not llama_health_seen:
        return None, False

    # Probe llama-server /props (or /props?model=<mid> across loaded models in router mode, chat first).
    should_probe_props = allow_props and (is_llama or llama_health_seen or (not is_configured and bool(seen_ids)))
    if should_probe_props:
        if router_mode and loaded_models:
            chat_set = set(chat_models)
            probe_order = [
                *[m for m in loaded_models if m in chat_set],
                *[m for m in loaded_models if m not in chat_set],
            ][:_LLAMA_ROUTER_PROPS_CAP]
            for mid in probe_order:
                if deadline is not None and (deadline - time.monotonic()) <= 0.05:
                    break
                po, _pst, ppayload = _probe_loopback_json(
                    f"{origin_root}/props",
                    query_params={"model": mid},
                    timeout=timeout,
                    api_key=api_key,
                    deadline=deadline,
                )
                if po in ("refused", "timeout"):
                    break
                if po == "ok" and isinstance(ppayload, dict) and any(
                    k in ppayload for k in ("default_generation_settings", "model_alias", "model_path", "chat_template", "modalities")
                ):
                    is_llama = True
                    dgs = ppayload.get("default_generation_settings")
                    n_ctx = _positive_int(dgs.get("n_ctx")) if isinstance(dgs, dict) else None
                    if n_ctx is not None:
                        context_lengths[mid] = n_ctx
        elif not router_mode:
            po, _pst, ppayload = _probe_loopback_json(
                f"{origin_root}/props",
                timeout=timeout,
                api_key=api_key,
                deadline=deadline,
            )
            if po == "ok" and isinstance(ppayload, dict) and any(
                k in ppayload for k in ("default_generation_settings", "model_alias", "model_path", "chat_template", "modalities")
            ):
                is_llama = True
                dgs = ppayload.get("default_generation_settings")
                n_ctx = _positive_int(dgs.get("n_ctx")) if isinstance(dgs, dict) else None
                if ppayload.get("is_embedding") is True or ppayload.get("embeddings") is True:
                    embedding_models = list(dict.fromkeys([*embedding_models, *chat_models]))
                    chat_models = []
                for mid in [*chat_models, *embedding_models]:
                    if mid not in loaded_models:
                        loaded_models.append(mid)
                    if n_ctx is not None:
                        context_lengths[mid] = n_ctx

    if not seen_ids and not is_llama:
        return None, False

    if is_ollama:
        kind = "ollama"
    elif is_lmstudio:
        kind = "lm-studio"
    elif is_llama:
        kind = "llama-server"
    elif is_configured:
        kind = "configured"
    else:
        kind = "openai-compatible"

    if router_mode:
        if any(m in loaded_models for m in chat_models):
            status = "ready"
        elif loading_any:
            status = "loading"
        elif chat_models:
            status = "idle_unloaded"
        elif embedding_models:
            status = "embedding_only"
        else:
            status = "idle_unloaded"
    else:
        if chat_models:
            status = "ready"
        elif embedding_models:
            status = "embedding_only"
        else:
            status = "idle_unloaded"

    return _build_discovered_server(
        label=label,
        api_base=api_base,
        kind=kind,
        status=status,
        chat_models=chat_models,
        embedding_models=embedding_models,
        loaded_models=loaded_models,
        context_lengths=context_lengths,
    ), True


def _probe_local_llm_target(
    base: str,
    label: str,
    probe_pairs: tuple[tuple[str, str], ...],
    target_key: str | None,
    is_configured: bool,
    strategy: str,
    *,
    timeout: float,
    deadline: float | None,
) -> dict[str, Any] | None:
    parsed = urlsplit(base)
    origin_root = f"{parsed.scheme}://{parsed.netloc}"
    path_only = parsed.path.rstrip("/")

    if strategy == "ollama":
        srv, stop = _try_ollama_origin(origin_root, label, timeout=timeout, api_key=target_key, deadline=deadline)
        if srv is not None or stop:
            return srv
        srv, _ = _try_openai_or_llama_origin(
            origin_root,
            label,
            f"{origin_root}/v1/models",
            f"{origin_root}/v1",
            is_configured=is_configured,
            probe_health_first=False,
            allow_props=True,
            timeout=timeout,
            api_key=target_key,
            deadline=deadline,
        )
        return srv

    if strategy == "lm-studio":
        srv, stop = _try_lmstudio_origin(origin_root, label, timeout=timeout, api_key=target_key, deadline=deadline)
        if srv is not None or stop:
            return srv
        srv, _ = _try_openai_or_llama_origin(
            origin_root,
            label,
            f"{origin_root}/v1/models",
            f"{origin_root}/v1",
            is_configured=is_configured,
            probe_health_first=False,
            allow_props=True,
            timeout=timeout,
            api_key=target_key,
            deadline=deadline,
        )
        return srv

    if strategy == "llama":
        srv, _ = _try_openai_or_llama_origin(
            origin_root,
            label,
            f"{origin_root}/v1/models",
            f"{origin_root}/v1",
            is_configured=is_configured,
            probe_health_first=True,
            allow_props=True,
            timeout=timeout,
            api_key=target_key,
            deadline=deadline,
        )
        return srv

    # Configured custom URL strategy:
    # - Custom non-standard subpaths (e.g. /openai) stay strictly on their configured probe_pairs.
    # - Standard root or /v1 URLs probe native Ollama and LM Studio capability APIs first so
    #   configured Ollama/LM Studio origins do not short-circuit on /v1/models without capability data.
    has_custom_subpath = bool(path_only) and path_only not in ("/v1", "/v1/models", "/api/tags")
    if not has_custom_subpath:
        auth_seen = False
        for fn in (_try_ollama_origin, _try_lmstudio_origin):
            srv, stop = fn(origin_root, label, timeout=timeout, api_key=target_key, deadline=deadline)
            if srv is not None:
                if srv.get("status") == "auth_required":
                    auth_seen = True
                    break
                return srv
            if stop:
                return None
        srv, _ = _try_openai_or_llama_origin(
            origin_root,
            label,
            f"{origin_root}/v1/models",
            f"{origin_root}/v1",
            is_configured=True,
            probe_health_first=True,
            allow_props=True,
            timeout=timeout,
            api_key=target_key,
            deadline=deadline,
        )
        if srv is not None:
            return srv
        if auth_seen:
            return _build_discovered_server(
                label=label,
                api_base=f"{origin_root}/v1",
                kind="configured",
                status="auth_required",
            )
        return None

    for models_url, candidate_api_base in probe_pairs:
        srv, stop = _try_openai_or_llama_origin(
            origin_root,
            label,
            models_url,
            candidate_api_base,
            is_configured=True,
            probe_health_first=False,
            allow_props=False,
            timeout=timeout,
            api_key=target_key,
            deadline=deadline,
        )
        if srv is not None or stop:
            return srv
    return None


def detect_local_llm_runtime(
    *,
    timeout: float = _LOCAL_DISCOVERY_DEFAULT_TIMEOUT,
    wall_timeout: float = _LOCAL_DISCOVERY_WALL_BUDGET,
) -> dict[str, Any]:
    """Probe loopback OpenAI-compatible, Ollama, LM Studio, and llama-server APIs in parallel with capability classification."""
    configured_url = (os.environ.get("WARY_LOCAL_LLM_URL") or "").strip() or None
    configured_key = (os.environ.get("WARY_LOCAL_LLM_API_KEY") or "").strip() or None
    targets: list[tuple[str, str, tuple[tuple[str, str], ...], str | None, bool, str]] = []
    seen_bases: set[str] = set()
    seen_origins: set[tuple[str, int]] = set()
    if configured_url:
        normalized = _configured_local_llm_probes(configured_url)
        if normalized is not None:
            base, probe_pairs, origin_key = normalized
            seen_bases.add(base)
            seen_origins.add(origin_key)
            targets.append((base, configured_url, probe_pairs, configured_key, True, "configured"))
    for base, probe_pairs, strategy in (
        ("http://127.0.0.1:18082", (("http://127.0.0.1:18082/v1/models", "http://127.0.0.1:18082/v1"),), "llama"),
        (
            "http://127.0.0.1:11434",
            (
                ("http://127.0.0.1:11434/api/tags", "http://127.0.0.1:11434/v1"),
                ("http://127.0.0.1:11434/v1/models", "http://127.0.0.1:11434/v1"),
            ),
            "ollama",
        ),
        (
            "http://127.0.0.1:1234",
            (
                ("http://127.0.0.1:1234/api/v1/models", "http://127.0.0.1:1234/v1"),
                ("http://127.0.0.1:1234/api/v0/models", "http://127.0.0.1:1234/v1"),
                ("http://127.0.0.1:1234/v1/models", "http://127.0.0.1:1234/v1"),
            ),
            "lm-studio",
        ),
        ("http://127.0.0.1:8080", (("http://127.0.0.1:8080/v1/models", "http://127.0.0.1:8080/v1"),), "llama"),
    ):
        parsed = urlsplit(base)
        origin = ("127.0.0.1", parsed.port or 80)
        if base not in seen_bases and origin not in seen_origins:
            seen_bases.add(base)
            seen_origins.add(origin)
            targets.append((base, base, probe_pairs, None, False, strategy))

    use_detailed = _probe_local_llm_http is _DEFAULT_PROBE_LOCAL_LLM_HTTP
    endpoints: list[str] = []
    discovered_servers: list[dict[str, Any]] = []
    models_by_endpoint: dict[str, list[str]] = {}

    if not use_detailed:
        for base, label, probe_pairs, target_key, is_configured, _strategy in targets:
            for u, candidate_api_base in probe_pairs:
                if bool(_probe_local_llm_http(u, timeout=timeout, api_key=target_key)):
                    kind, api_base = _classify_local_llm_endpoint(base, configured=is_configured, api_base=candidate_api_base)
                    srv = _build_discovered_server(label=label, api_base=api_base, kind=kind, status="ready")
                    endpoints.append(label)
                    discovered_servers.append(srv)
                    models_by_endpoint[label] = []
                    break
        return {
            "ready": bool(endpoints),
            "endpoints": endpoints,
            "configured_url": configured_url,
            "probed": True,
            "discovered_servers": discovered_servers,
            "models_by_endpoint": models_by_endpoint,
        }

    eff_wall = max(wall_timeout, timeout)
    deadline = time.monotonic() + eff_wall
    results_by_idx: dict[int, dict[str, Any] | None] = {}
    if len(targets) <= 1:
        for idx, (base, label, probe_pairs, target_key, is_configured, strategy) in enumerate(targets):
            results_by_idx[idx] = _probe_local_llm_target(
                base,
                label,
                probe_pairs,
                target_key,
                is_configured,
                strategy,
                timeout=timeout,
                deadline=deadline,
            )
    else:
        pool = ThreadPoolExecutor(max_workers=len(targets))
        try:
            future_to_idx = {
                pool.submit(
                    _probe_local_llm_target,
                    base,
                    label,
                    probe_pairs,
                    target_key,
                    is_configured,
                    strategy,
                    timeout=timeout,
                    deadline=deadline,
                ): idx
                for idx, (base, label, probe_pairs, target_key, is_configured, strategy) in enumerate(targets)
            }
            done, not_done = _wait_futures(future_to_idx, timeout=eff_wall)
            for fut in done:
                idx = future_to_idx[fut]
                try:
                    results_by_idx[idx] = fut.result()
                except Exception:
                    results_by_idx[idx] = None
            for fut in not_done:
                fut.cancel()
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    for idx in range(len(targets)):
        srv = results_by_idx.get(idx)
        if srv is None:
            continue
        discovered_servers.append(srv)
        usable_models = srv["chat_models"] or srv["models"]
        if srv["status"] == "ready" and usable_models:
            endpoints.append(srv["url"])
            models_by_endpoint[srv["url"]] = list(usable_models)

    return {
        "ready": bool(endpoints),
        "endpoints": endpoints,
        "configured_url": configured_url,
        "probed": True,
        "discovered_servers": discovered_servers,
        "models_by_endpoint": models_by_endpoint,
    }


def _probe_local_embedding_http(
    url: str,
    *,
    timeout: float = 0.35,
    api_key: str | None = None,
    model: str = "nomic-local",
) -> bool:
    """Verify a loopback OpenAI-compatible /v1/embeddings endpoint returns a finite numeric vector (no redirects or proxies)."""
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").strip().lower()
        if parsed.scheme not in ("http", "https") or host not in ("127.0.0.1", "localhost", "::1"):
            return False
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "WaryEngine-Setup/1.0",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        body = json.dumps({"model": model, "input": "ping"}).encode("utf-8")
        req = Request(url, data=body, headers=headers, method="POST")
        with _open_loopback(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return False
            payload = json.loads(resp.read(262144).decode("utf-8", errors="replace"))
            if not isinstance(payload, dict):
                return False
            data = payload.get("data")
            if not isinstance(data, list) or not data or not isinstance(data[0], dict):
                return False
            vec = data[0].get("embedding")
            if not isinstance(vec, list) or not vec:
                return False
            return all(
                isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)
                for x in vec
            )
    except Exception:
        return False


def detect_local_embedding_runtime(*, timeout: float = 0.35) -> dict[str, Any]:
    """Probe whether the effective loopback embedding endpoint returns a finite numeric vector."""
    raw_configured = (os.environ.get("WARY_LOCAL_EMBEDDING_URL") or "").strip() or None
    configured_key = (os.environ.get("WARY_LOCAL_EMBEDDING_API_KEY") or "").strip() or "local-loopback"
    model = (os.environ.get("WARY_LOCAL_EMBEDDING_MODEL") or "").strip() or "nomic-local"
    targets: list[tuple[str, str, tuple[str, ...], str]] = []
    valid_configured_url: str | None = None
    if raw_configured:
        parsed = urlsplit(raw_configured)
        host = (parsed.hostname or "").strip().lower()
        try:
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
        except ValueError:
            port = None
        if parsed.scheme in ("http", "https") and host in ("127.0.0.1", "localhost", "::1") and port and 1 <= port <= 65535:
            valid_configured_url = raw_configured
            base = raw_configured.rstrip("/")
            if base.endswith("/embeddings"):
                probe_urls = (base,)
            elif base.endswith("/v1"):
                probe_urls = (f"{base}/embeddings",)
            else:
                probe_urls = (f"{base}/v1/embeddings",)
            targets.append((base, raw_configured, probe_urls, configured_key))
    else:
        default_base = "http://127.0.0.1:18081"
        targets.append((default_base, f"{default_base}/v1", (f"{default_base}/v1/embeddings",), "local-loopback"))
    endpoints: list[str] = []
    for _base, label, probe_urls, target_key in targets:
        if any(_probe_local_embedding_http(u, timeout=timeout, api_key=target_key, model=model) for u in probe_urls):
            endpoints.append(label)
    return {
        "ready": bool(endpoints),
        "endpoints": endpoints,
        "configured_url": valid_configured_url,
        "probed": True,
    }


def _seat_route_for_clients(
    has_codex: bool,
    has_claude: bool,
    *,
    codex_signed_in: Any,
    claude_signed_in: Any,
) -> dict[str, Any] | None:
    codex_auth = codex_signed_in is not False
    claude_auth = claude_signed_in is not False

    def _entry(provider: str, model: str, authorized: bool) -> dict[str, Any]:
        return {"provider": provider, "model": model, "qualified": True, "authorized": authorized}

    if has_codex and has_claude:
        both_signed_out = (codex_signed_in is False) and (claude_signed_in is False)
        # Prefer the signed-in seat as primary if sign-in status distinguishes the two.
        if claude_signed_in is True and codex_signed_in is False:
            return {
                "profile": "no_gpu_codex_and_claude",
                "llm_provider": "claude-seat",
                "embedder_backend": "onnx",
                "ready": True,
                "sign_in_required": False,
                "extraction": {"provider": "claude-seat", "model": "sonnet"},
                "selector": {"provider": "claude-seat", "model": "haiku"},
                "role_routes": {
                    "extraction": [
                        _entry("claude-seat", "sonnet", True),
                        _entry("codex-seat", "codex-default", False),
                    ],
                    "selector": [
                        _entry("claude-seat", "haiku", True),
                        _entry("codex-seat", "codex-default", False),
                    ],
                },
                "note": (
                    "No suitable GPU detected; Claude Code is signed in while Codex is signed out. "
                    "Defaulting extraction and judging to signed-in claude-seat with CPU ONNX embeddings "
                    "(codex-seat stays unauthorized until you run `codex login`)."
                ),
            }
        if codex_signed_in is True and claude_signed_in is False:
            return {
                "profile": "no_gpu_codex_and_claude",
                "llm_provider": "codex-seat",
                "embedder_backend": "onnx",
                "ready": True,
                "sign_in_required": False,
                "extraction": {"provider": "codex-seat", "model": "codex-default"},
                "selector": {"provider": "codex-seat", "model": "codex-default"},
                "role_routes": {
                    "extraction": [
                        _entry("codex-seat", "codex-default", True),
                        _entry("claude-seat", "sonnet", False),
                    ],
                    "selector": [
                        _entry("codex-seat", "codex-default", True),
                        _entry("claude-seat", "haiku", False),
                    ],
                },
                "note": (
                    "No suitable GPU detected; Codex is signed in while Claude Code is signed out. "
                    "Defaulting extraction and judging to signed-in codex-seat with CPU ONNX embeddings "
                    "(claude-seat stays unauthorized until you sign into Claude Code)."
                ),
            }
        return {
            "profile": "no_gpu_codex_and_claude",
            "llm_provider": "codex-seat",
            "embedder_backend": "onnx",
            "ready": not both_signed_out,
            "sign_in_required": both_signed_out,
            "extraction": {"provider": "codex-seat", "model": "codex-default"},
            "selector": {"provider": "claude-seat", "model": "haiku"},
            "role_routes": {
                "extraction": [
                    _entry("codex-seat", "codex-default", codex_auth),
                    _entry("claude-seat", "sonnet", claude_auth),
                ],
                "selector": [
                    _entry("claude-seat", "haiku", claude_auth),
                    _entry("codex-seat", "codex-default", codex_auth),
                ],
            },
            "note": (
                "No suitable GPU detected; both Codex and Claude Code are installed, but neither is signed in yet. "
                "Sign in (`codex login` or `claude`) and set `authorized: true` in config/wary.yaml "
                "before running seat-backed extraction or hook judging."
                if both_signed_out
                else "No suitable GPU detected; both Codex and Claude Code are installed. "
                "Defaulting nightly extraction to signed-in Codex (codex-seat) and turn-time hook judging to fast Claude Haiku (claude-seat), "
                "with CPU ONNX embeddings and both clients wired."
            ),
        }
    if has_codex:
        signed_out = codex_signed_in is False
        return {
            "profile": "no_gpu_codex_only",
            "llm_provider": "codex-seat",
            "embedder_backend": "onnx",
            "ready": not signed_out,
            "sign_in_required": signed_out,
            "extraction": {"provider": "codex-seat", "model": "codex-default"},
            "selector": {"provider": "codex-seat", "model": "codex-default"},
            "role_routes": {
                "extraction": [_entry("codex-seat", "codex-default", codex_auth)],
                "selector": [_entry("codex-seat", "codex-default", codex_auth)],
            },
            "note": (
                "No suitable GPU detected; Codex is installed but signed out. "
                "Routes are recorded as `authorized: false` until you run `codex login` and set `authorized: true` in config/wary.yaml."
                if signed_out
                else "No suitable GPU detected; Codex is installed. "
                "Defaulting nightly extraction and turn-time hook judging to signed-in Codex (codex-seat) with CPU ONNX embeddings."
            ),
        }
    if has_claude:
        signed_out = claude_signed_in is False
        return {
            "profile": "no_gpu_claude_only",
            "llm_provider": "claude-seat",
            "embedder_backend": "onnx",
            "ready": not signed_out,
            "sign_in_required": signed_out,
            "extraction": {"provider": "claude-seat", "model": "sonnet"},
            "selector": {"provider": "claude-seat", "model": "haiku"},
            "role_routes": {
                "extraction": [_entry("claude-seat", "sonnet", claude_auth)],
                "selector": [_entry("claude-seat", "haiku", claude_auth)],
            },
            "note": (
                "No suitable GPU detected; Claude Code is installed but signed out. "
                "Routes are recorded as `authorized: false` until you sign into Claude Code and set `authorized: true` in config/wary.yaml."
                if signed_out
                else "No suitable GPU detected; Claude Code is installed. "
                "Defaulting nightly extraction to Claude Sonnet and turn-time hook judging to Claude Haiku (claude-seat, zero extra API key) "
                "with CPU ONNX embeddings."
            ),
        }
    return None


def recommend_routes(
    gpu: dict[str, Any],
    detected_clients: list[str],
    *,
    seat_auth: dict[str, Any] | None = None,
    local_runtime_ready: bool | None = None,
    local_embedding_ready: bool = False,
    local_llm_runtime: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Recommend default extraction, hook-judge, and embedder routes from host GPU, local runtime availability, detected harnesses, and seat sign-in."""
    clients = [c.lower() for c in (detected_clients or [])]
    has_gpu = bool((gpu or {}).get("has_suitable_gpu"))
    has_codex = "codex" in clients
    has_claude = "claude" in clients
    auth = seat_auth if isinstance(seat_auth, dict) else {}
    codex_signed_in = auth.get("codex-seat", {}).get("signed_in") if isinstance(auth.get("codex-seat"), dict) else None
    claude_signed_in = auth.get("claude-seat", {}).get("signed_in") if isinstance(auth.get("claude-seat"), dict) else None
    seat_route = _seat_route_for_clients(
        has_codex,
        has_claude,
        codex_signed_in=codex_signed_in,
        claude_signed_in=claude_signed_in,
    )
    discovered_servers = (
        local_llm_runtime.get("discovered_servers")
        if isinstance(local_llm_runtime, dict) and isinstance(local_llm_runtime.get("discovered_servers"), list)
        else []
    )
    primary_local = next(
        (
            srv
            for srv in discovered_servers
            if isinstance(srv, dict)
            and srv.get("status", "ready") == "ready"
            and (srv.get("chat_models") or srv.get("models"))
        ),
        None,
    )
    effective_local_ready = local_runtime_ready
    if effective_local_ready is None and isinstance(local_llm_runtime, dict) and local_llm_runtime.get("probed"):
        effective_local_ready = bool(local_llm_runtime.get("ready"))

    if has_gpu or (effective_local_ready is True and primary_local is not None):
        primary_seat = seat_route["llm_provider"] if seat_route else ""
        primary_signed_out = (
            (primary_seat == "codex-seat" and codex_signed_in is False)
            or (primary_seat == "claude-seat" and claude_signed_in is False)
        )
        if has_gpu and effective_local_ready is False and seat_route is not None and not primary_signed_out:
            gpu_names = ", ".join((gpu or {}).get("gpus") or []) or "capable GPU"
            return {
                **seat_route,
                "profile": "gpu_detected_using_seat",
                "local_gpu_available": True,
                "local_runtime_ready": False,
                "note": (
                    f"Capable GPU detected ({gpu_names}), but no local LLM API is responding on loopback "
                    "(:18082 / Ollama :11434 / LM Studio :1234 / llama-server :8080). Defaulting to your signed-in "
                    f"{seat_route['llm_provider']} so Wary works immediately at $0 (run `wary setup --download-cpu-onnx` "
                    "to enable in-process CPU ONNX embeddings); start llama-server, Ollama, or LM Studio anytime to switch to 100% local GPU inference."
                ),
            }
        embedder_backend = "http" if local_embedding_ready else "onnx"
        if primary_local is not None:
            raw_chat = primary_local.get("chat_models") or primary_local.get("models") or []
            discovered_models = [str(m) for m in raw_chat if isinstance(m, str) and m.strip()]
            loaded_set = {str(m) for m in (primary_local.get("loaded_models") or []) if isinstance(m, str) and m.strip()}
            loaded_chat = [m for m in discovered_models if m in loaded_set]
            chosen_model = loaded_chat[0] if loaded_chat else (discovered_models[0] if discovered_models else "local-model")
        else:
            discovered_models = []
            chosen_model = "local-model"
        if primary_local is not None:
            model_desc = ", ".join(discovered_models[:3]) if discovered_models else "local-model"
            if len(discovered_models) > 3:
                model_desc += f" (+{len(discovered_models) - 3} more)"
            prefix = (
                f"Detected local {primary_local.get('kind', 'openai-compatible')} server at "
                f"{primary_local.get('api_base') or primary_local.get('url')} ({model_desc}): "
            )
        else:
            prefix = "Suitable GPU detected: "
        gpu_note = (
            f"{prefix}local inference and verified loopback embeddings are recommended first; "
            "configure or confirm your local model IDs or BYOM endpoint."
            if local_embedding_ready
            else f"{prefix}local chat inference is recommended, paired with in-process ONNX embeddings "
            "(run `wary setup --download-cpu-onnx`) because no loopback embedding server responded on :18081 or WARY_LOCAL_EMBEDDING_URL."
        )
        out: dict[str, Any] = {
            "profile": "gpu_local",
            "llm_provider": "local",
            "embedder_backend": embedder_backend,
            "local_embedding_ready": bool(local_embedding_ready),
            "extraction": {"provider": "local", "model": chosen_model},
            "selector": {"provider": "local", "model": chosen_model},
            "role_routes": {},
            "note": gpu_note,
        }
        if primary_local is not None:
            out["discovered_local_llm"] = primary_local
        return out
    if seat_route is not None:
        return seat_route
    return {
        "profile": "no_gpu_byom",
        "llm_provider": "openai",
        "embedder_backend": "onnx",
        "extraction": {"provider": "openai", "model": "gpt-6.1-terra"},
        "selector": {"provider": "openai", "model": "gpt-6-luna"},
        "role_routes": {},
        "note": "No suitable GPU or signed-in CLI harness detected; configure an OpenAI/BYOM API provider or install Claude Code / Codex.",
    }


def shared_agents_skill_root(*, home: Path | None = None) -> Path:
    """Return the cross-client shared `~/.agents/skills` standard directory."""
    user_home = (home or Path.home()).expanduser()
    return (user_home / ".agents/skills").resolve()


def antigravity_config_dir(*, home: Path | None = None) -> Path:
    """Return Antigravity's active config dir (`~/.gemini/config`, falling back to `~/.gemini/antigravity` when unmigrated)."""
    user_home = (home or Path.home()).expanduser()
    modern_dir = user_home / ".gemini/config"
    legacy_dir = user_home / ".gemini/antigravity"
    modern_active = (
        (modern_dir / ".migrated").exists()
        or (modern_dir / "mcp_config.json").is_file()
        or (modern_dir / "skills").exists()
    )
    if legacy_dir.is_dir() and not modern_active:
        return legacy_dir.resolve()
    return modern_dir.resolve()


def client_skill_root(client: str, *, home: Path | None = None, codex_home: Path | None = None) -> Path:
    user_home = (home or Path.home()).expanduser()
    roots = {
        "codex": Path(codex_home or (os.environ.get("CODEX_HOME") if home is None else None) or (user_home / ".codex")) / "skills",
        "claude": Path((os.environ.get("CLAUDE_CONFIG_DIR") if home is None else None) or (user_home / ".claude")) / "skills",
        "antigravity": antigravity_config_dir(home=home) / "skills",
        "copilot": Path((os.environ.get("COPILOT_HOME") if home is None else None) or (user_home / ".copilot")) / "skills",
        "cursor": (user_home / ".cursor/skills"),
        "gemini-cli": (user_home / ".gemini/skills"),
        "windsurf": (user_home / ".codeium/windsurf/skills"),
    }
    if client not in roots:
        raise ValueError(f"Unsupported client {client!r}. Choose from: {', '.join(SUPPORTED_CLIENTS)}.")
    return roots[client].expanduser().resolve()


def detect_clients(
    *,
    home: Path | None = None,
    codex_home: Path | None = None,
    check_path: bool | None = None,
) -> list[str]:
    """Return installed/active AI coding harnesses detected on this host."""
    user_home = (home or Path.home()).expanduser()
    probe_host = (home is None) if check_path is None else check_path
    detected: list[str] = []

    codex_dir = Path(codex_home or (os.environ.get("CODEX_HOME") if probe_host else None) or (user_home / ".codex")).expanduser()
    if codex_dir.is_dir() or (probe_host and (shutil.which("codex") or shutil.which("codex.exe"))):
        detected.append("codex")

    claude_dir = Path((os.environ.get("CLAUDE_CONFIG_DIR") if probe_host else None) or (user_home / ".claude")).expanduser()
    if claude_dir.is_dir() or (probe_host and (shutil.which("claude") or shutil.which("claude.exe"))):
        detected.append("claude")

    agy_dirs = (
        user_home / ".gemini/antigravity",
        user_home / ".gemini/antigravity-cli",
        user_home / ".gemini/antigravity-ide",
        user_home / ".gemini/config",
    )
    if any(d.is_dir() for d in agy_dirs) or (probe_host and (os.environ.get("ANTIGRAVITY_AGENT") or shutil.which("agy"))):
        detected.append("antigravity")

    copilot_dir = Path((os.environ.get("COPILOT_HOME") if probe_host else None) or (user_home / ".copilot")).expanduser()
    if copilot_dir.is_dir():
        detected.append("copilot")

    cursor_dir = user_home / ".cursor"
    if cursor_dir.is_dir() or (probe_host and (shutil.which("cursor") or shutil.which("cursor.cmd") or shutil.which("cursor.exe"))):
        detected.append("cursor")

    # Never detect gemini-cli from a bare ~/.gemini directory alone, because Antigravity
    # also stores state under ~/.gemini/antigravity and ~/.gemini/config.
    gemini_settings = user_home / ".gemini/settings.json"
    gemini_tmp = user_home / ".gemini/tmp"
    if (
        gemini_settings.is_file()
        or gemini_tmp.is_dir()
        or (probe_host and (shutil.which("gemini") or shutil.which("gemini.cmd") or shutil.which("gemini.exe")))
    ):
        detected.append("gemini-cli")

    windsurf_dir = user_home / ".codeium/windsurf"
    if windsurf_dir.is_dir() or (probe_host and (shutil.which("windsurf") or shutil.which("windsurf.cmd") or shutil.which("windsurf.exe"))):
        detected.append("windsurf")

    return detected


def resolve_client(
    requested: str | None = None,
    *,
    home: Path | None = None,
    codex_home: Path | None = None,
    interactive: bool = False,
) -> tuple[str | None, list[str]]:
    """Auto-select the sole detected client; ask or require --client only if multiple are detected."""
    detected = detect_clients(home=home, codex_home=codex_home)
    if requested:
        choice = requested.strip().lower()
        if choice not in SUPPORTED_CLIENTS:
            raise ValueError(f"Choose one of: {', '.join(SUPPORTED_CLIENTS)}.")
        return choice, detected
    if len(detected) == 1:
        return detected[0], detected
    if interactive and is_real_console_stdin():
        options = detected or list(SUPPORTED_CLIENTS)
        default = options[0]
        raw = input(f"Multiple or no clients detected ({'/'.join(options)}; Enter for {default}): ").strip().lower()
        choice = raw or default
        if choice not in SUPPORTED_CLIENTS:
            raise ValueError(f"Choose one of: {', '.join(SUPPORTED_CLIENTS)}.")
        return choice, detected
    return None, detected


def _port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _is_neo4j_home(path: Path) -> bool:
    if not path.is_dir():
        return False
    lib = path / "lib"
    bin_dir = path / "bin"
    if not (lib.is_dir() and bin_dir.is_dir()):
        return False
    launcher = bin_dir / ("neo4j.bat" if os.name == "nt" else "neo4j")
    if not launcher.is_file():
        return False
    for jar in lib.glob("neo4j-5.*.jar"):
        m = re.fullmatch(r"neo4j-5\.(\d+)\.\d+\.jar", jar.name)
        if m and int(m.group(1)) >= 24:
            return True
    return False


_SYSTEM_NON_JDK_ROOTS = frozenset({"/", "/usr", "/usr/local"})


def _natural_path_key(path: Path) -> tuple[tuple[int, int | str], ...]:
    parts = re.split(r"(\d+)", path.name)
    return tuple((1, int(tok)) if tok.isdigit() else (0, tok.lower()) for tok in parts if tok)


def _is_java_home(path: Path) -> bool:
    if not path.is_dir():
        return False
    if os.name != "nt" and path.as_posix().rstrip("/") in ("", "/usr", "/usr/local"):
        return False
    try:
        posix = path.expanduser().resolve().as_posix().rstrip("/") or "/"
    except OSError:
        posix = path.as_posix().rstrip("/") or "/"
    if os.name != "nt" and posix in _SYSTEM_NON_JDK_ROOTS:
        return False
    java_name = "java.exe" if os.name == "nt" else "java"
    return (path / "bin" / java_name).is_file()


def _resolve_java_candidate(path: Path) -> Path | None:
    """Resolve a JDK/JRE home directory directly, via macOS Contents/Home, or one level inside an extracted ZIP."""
    try:
        resolved = path.expanduser().resolve()
    except OSError:
        return None
    if _is_java_home(resolved):
        return resolved
    mac_home = resolved / "Contents/Home"
    if _is_java_home(mac_home):
        return mac_home.resolve()
    if resolved.is_dir():
        try:
            children = sorted(resolved.iterdir(), key=_natural_path_key, reverse=True)
        except OSError:
            children = []
        for child in children:
            if not child.is_dir():
                continue
            if _is_java_home(child):
                return child.resolve()
            child_mac = child / "Contents/Home"
            if _is_java_home(child_mac):
                return child_mac.resolve()
    return None


def discover_java_home(*, state_root: Path | None = None, home: Path | None = None) -> Path | None:
    """Locate a usable Java runtime (preferring remembered/portable `<state_root>/vendor/jdk*` ZIPs over ambient JAVA_HOME/PATH)."""
    root = state_root or default_state_root(home=home)
    candidates: list[Path] = []
    remembered = root / "java-home.txt"
    if remembered.is_file():
        text = remembered.read_text(encoding="utf-8", errors="replace").strip()
        if text:
            candidates.append(Path(text))
    vendor_dir = root / "vendor"
    if vendor_dir.is_dir():
        _java_prefixes = (
            "jdk", "temurin", "openjdk", "java", "jre",
            "amazon-corretto", "corretto", "zulu", "microsoft-jdk", "semeru", "graalvm", "sapmachine",
        )

        def _parse_java_major(name: str) -> int:
            low = name.lower()
            stripped = re.sub(
                r"(?:^|[._\-+])(?:x86_64|x64|x86|amd64|aarch64|arm64|win64|win32|linux64|ppc64le|s390x|riscv64)(?=$|[._\-+])",
                "",
                low,
            )
            legacy = re.search(r"(?:^|[^0-9.])1\.(\d+)(?:[^0-9]|$)", stripped)
            if legacy:
                val = int(legacy.group(1))
                if 5 <= val <= 99:
                    return val
            anchored = [
                int(m.group(1))
                for m in re.finditer(
                    r"(?:openjdk|jdk|jre|temurin|java|corretto|zulu|hotspot)[-_@]?(\d{1,2})(?=[u.+_\- ]|$)",
                    stripped,
                )
            ]
            valid_anchored = [n for n in anchored if 8 <= n <= 99]
            if valid_anchored:
                return max(valid_anchored)
            dotted = [
                int(m.group(1))
                for m in re.finditer(r"(?<![0-9.])(\d{1,2})\.\d+", stripped)
            ]
            valid_dotted = [n for n in dotted if 8 <= n <= 99]
            if valid_dotted:
                return max(valid_dotted)
            standalone = [
                int(m.group(1))
                for m in re.finditer(r"(?:^|[-_@ ])(\d{1,2})(?=$|[-_@ u])", stripped)
            ]
            return max((n for n in standalone if 8 <= n <= 99), default=0)

        def _java_vendor_rank(path: Path) -> tuple[int, int, int, tuple[tuple[int, int | str], ...]]:
            major = _parse_java_major(path.name)
            return (
                1 if major == 21 else 0,
                1 if major >= 21 else 0,
                major,
                _natural_path_key(path),
            )

        try:
            vendor_hits = [
                child
                for child in vendor_dir.iterdir()
                if child.name.lower().startswith(_java_prefixes)
            ]
        except OSError:
            vendor_hits = []
        candidates.extend(sorted(vendor_hits, key=_java_vendor_rank, reverse=True))
    env_java = (os.environ.get("JAVA_HOME") or "").strip() if home is None else ""
    if env_java:
        candidates.append(Path(env_java))
    if sys.platform == "darwin" and home is None:
        java_home_helper = Path("/usr/libexec/java_home")
        if java_home_helper.is_file():
            for helper_args in ([str(java_home_helper), "-v", "21"], [str(java_home_helper)]):
                probed = _run_probe(helper_args)
                if probed:
                    candidates.append(Path(probed))
        jvm_dir = Path("/Library/Java/JavaVirtualMachines")
        if jvm_dir.is_dir():
            candidates.extend(sorted(jvm_dir.glob("*.jdk"), key=_natural_path_key, reverse=True))
        for brew_jdk in (
            Path("/opt/homebrew/opt/openjdk@21/libexec/openjdk.jdk/Contents/Home"),
            Path("/usr/local/opt/openjdk@21/libexec/openjdk.jdk/Contents/Home"),
        ):
            candidates.append(brew_jdk)

    for cand in candidates:
        resolved = _resolve_java_candidate(cand)
        if resolved is not None:
            return resolved

    if home is None:
        java_exe = shutil.which("java") or shutil.which("java.exe")
        if java_exe:
            raw_exe = Path(java_exe)
            # Never treat macOS's Apple `/usr/bin/java` placeholder stub as an installed JDK.
            if sys.platform == "darwin" and raw_exe.as_posix() == "/usr/bin/java":
                return None
            try:
                resolved_exe = raw_exe.resolve()
            except OSError:
                resolved_exe = raw_exe
            parent_home = resolved_exe.parent.parent
            if _is_java_home(parent_home):
                return parent_home
    return None


def discover_neo4j(*, state_root: Path | None = None, home: Path | None = None) -> dict[str, Any]:
    """Auto-discover running loopback Neo4j Bolt ports, installed Neo4j Community directories, and Java homes."""
    user_home = (home or Path.home()).expanduser()
    root = state_root or default_state_root(home=home)

    running_ports = [port for port in (7687, 19187) if _port_open("127.0.0.1", port)]
    candidates: list[Path] = []
    remembered = root / "neo4j-home.txt"
    if remembered.is_file():
        text = remembered.read_text(encoding="utf-8", errors="replace").strip()
        if text:
            candidates.append(Path(text))
    env_home = (os.environ.get("NEO4J_HOME") or "").strip()
    if env_home:
        candidates.append(Path(env_home))
    vendor_dir = root / "vendor"
    if vendor_dir.is_dir():
        candidates.extend(sorted(vendor_dir.glob("neo4j*")))
    if sys.platform == "darwin":
        brew = shutil.which("brew")
        if brew:
            prefix = _run_probe([brew, "--prefix", "neo4j"])
            if prefix:
                candidates.append(Path(prefix) / "libexec")
                candidates.append(Path(prefix))
    if os.name == "nt":
        for base in (Path("C:/"), user_home, user_home / "Downloads"):
            if base.is_dir():
                candidates.extend(sorted(base.glob("neo4j-community-5*")))
    else:
        for base in (Path("/opt"), Path("/usr/local"), user_home):
            if base.is_dir():
                candidates.extend(sorted(base.glob("neo4j*")))

    homes: list[str] = []
    seen: set[Path] = set()
    for cand in candidates:
        try:
            resolved = cand.expanduser().resolve()
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        if _is_neo4j_home(resolved):
            homes.append(str(resolved))

    java_home = discover_java_home(state_root=root, home=home)
    if java_home is not None:
        java_found = True
    elif home is None and sys.platform != "darwin":
        java_found = bool(shutil.which("java") or shutil.which("java.exe"))
    else:
        java_found = False
    docker_exe = shutil.which("docker") or shutil.which("docker.exe")
    return {
        "running_bolt_ports": running_ports,
        "neo4j_homes": homes,
        "recommended_neo4j_home": homes[0] if homes else None,
        "java_found": java_found,
        "java_home": str(java_home) if java_home is not None else None,
        "docker_found": bool(docker_exe),
    }


def _is_junction(path: Path) -> bool:
    """Return True when path is a Windows NTFS junction (Python 3.11+ compatible)."""
    if os.name != "nt":
        return False
    if hasattr(path, "is_junction"):
        return path.is_junction()
    try:
        st = os.lstat(path)
    except OSError:
        return False
    reparse_tag = getattr(st, "st_reparse_tag", 0)
    if reparse_tag:
        return reparse_tag == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)) and not path.is_symlink()


def _is_broken_link(path: Path) -> bool:
    """Return True when path is a symlink or NTFS junction pointing to a missing target."""
    if not os.path.lexists(path) or path.exists():
        return False
    return path.is_symlink() or _is_junction(path)


def _remove_broken_link(path: Path) -> str:
    try:
        target = os.readlink(path)
    except OSError:
        target = "missing target"
    try:
        if _is_junction(path):
            os.rmdir(path)
        else:
            path.unlink()
    except OSError:
        path.unlink()
    return target


def _create_dir_link(target: Path, link_path: Path) -> None:
    try:
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(target), str(link_path))
        else:
            os.symlink(str(target), str(link_path), target_is_directory=True)
    except OSError:
        shutil.copytree(target, link_path, dirs_exist_ok=True)


MANAGED_SKILLS_LEDGER = ".wary-managed-skills.json"
RETIRED_MANAGED_SKILLS: tuple[str, ...] = (
    "wary-morning-review",
    "wary-onboard",
    "wary-chat-export",
)
DURABLE_KIT_DIRS = ("docs", "example", "tools/chat-export", "screen")
DURABLE_KIT_FILES = (
    "config/wary.yaml.example",
    "README.md",
    "AGENTS.md",
    "Wary-Quick-Reference.pdf",
    "Wary-Security-Guide.pdf",
    "SECURITY.md",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "LICENSE",
    "NOTICE",
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _load_managed_skill_hashes(ledger_path: Path) -> dict[str, list[str]]:
    if not ledger_path.is_file():
        return {}
    try:
        raw = json.loads(ledger_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    skills = raw.get("skills") if isinstance(raw.get("skills"), dict) else raw
    out: dict[str, list[str]] = {}
    for key, vals in skills.items():
        if isinstance(key, str) and isinstance(vals, list):
            out[key] = [v for v in vals if isinstance(v, str) and len(v) == 64]
    return out


def _save_managed_skill_hashes(ledger_path: Path, managed: dict[str, list[str]]) -> None:
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema": "wary-managed-skills-v1", "skills": {k: sorted(set(v)) for k, v in sorted(managed.items())}}
    ledger_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _remove_existing_entry(path: Path) -> None:
    if not os.path.lexists(path):
        return
    if _is_junction(path):
        os.rmdir(path)
    elif path.is_symlink() or path.is_file():
        path.unlink()
    else:
        shutil.rmtree(path)


def _is_prior_wary_kit_target(path: Path) -> bool:
    """Return True when a skill symlink/junction points inside an extracted Wary kit or prior durable root."""
    if not (path.is_symlink() or _is_junction(path)):
        return False
    try:
        resolved = path.resolve()
    except OSError:
        return False
    if resolved.parent.name != "skills":
        return False
    kit_base = resolved.parent.parent
    if (kit_base / MANAGED_SKILLS_LEDGER).is_file():
        return True
    pkg_manifest = kit_base / "PACKAGE-SHA256.json"
    if pkg_manifest.is_file():
        try:
            doc = json.loads(pkg_manifest.read_text(encoding="utf-8-sig"))
            if isinstance(doc, dict) and doc.get("schema") == "wary-package-sha256-v1":
                return True
            if isinstance(doc, dict) and not doc:
                # Minimal test fixture marker alongside skills/wary-*
                return resolved.name.startswith("wary-")
        except (OSError, ValueError):
            pass
    pyproject = kit_base / "pyproject.toml"
    if pyproject.is_file():
        try:
            text = pyproject.read_text(encoding="utf-8-sig", errors="replace")
            if re.search(r'(?m)^\s*name\s*=\s*["\']wary(?:-engine)?["\']', text):
                return True
        except OSError:
            pass
    return False


CLAUDE_PLUGIN_ID = "wary@wary"


def _dir_has_only_managed_skill_files(entry: Path) -> bool:
    """Return True when a skill entry is a link or a directory containing only SKILL.md (no extra user files)."""
    if entry.is_symlink() or _is_junction(entry):
        return True
    if not entry.is_dir():
        return False
    try:
        children = list(entry.iterdir())
    except OSError:
        return False
    return all(child.is_file() and child.name == "SKILL.md" for child in children)


def claude_plugin_delivers_skills(*, home: Path | None = None) -> bool:
    """Return True when Claude Code has `wary@wary` enabled, so Wary skills ship inside the plugin."""
    user_home = (home or Path.home()).expanduser()
    claude_dir = Path((os.environ.get("CLAUDE_CONFIG_DIR") if home is None else None) or (user_home / ".claude")).expanduser()
    try:
        doc = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    plugins = doc.get("enabledPlugins") if isinstance(doc, dict) else None
    return isinstance(plugins, dict) and plugins.get(CLAUDE_PLUGIN_ID) is True


def remove_managed_client_skills(
    client: str,
    *,
    state_root: Path | None = None,
    home: Path | None = None,
    codex_home: Path | None = None,
    stream=None,
) -> list[str]:
    """Remove Wary-managed standalone skills from a client's skill root while preserving customized copies.

    Used when another channel (the Claude Code `wary@wary` plugin) delivers the same skills so the
    client never loads two copies. An entry counts as Wary-managed when it links to the durable store,
    links into an extracted Wary kit, or its SKILL.md matches a hash Wary has shipped.
    """
    out = sys.stdout if stream is None else stream
    resolved_state = (state_root or default_state_root(home=home)).expanduser().resolve()
    durable_kit = resolved_state / "kit"
    durable_skills_root = durable_kit / "skills"
    managed = _load_managed_skill_hashes(durable_kit / MANAGED_SKILLS_LEDGER)
    names = set(managed) | set(RETIRED_MANAGED_SKILLS)
    if durable_skills_root.is_dir():
        names |= {p.name for p in durable_skills_root.iterdir() if p.is_dir()}
    root = client_skill_root(client, home=home, codex_home=codex_home)
    shared_root = shared_agents_skill_root(home=home)
    try:
        same_as_shared = root.resolve() == shared_root.resolve()
    except OSError:
        same_as_shared = root == shared_root
    if same_as_shared:
        print(
            f"Skipped removing standalone skills from {root} because it resolves to shared {shared_root}.",
            file=out,
            flush=True,
        )
        return []
    removed: list[str] = []
    for name in sorted(names):
        entry = root / name
        if not os.path.lexists(entry):
            continue
        if _is_broken_link(entry):
            _remove_broken_link(entry)
            removed.append(name)
            continue
        try:
            links_to_store = (entry.is_symlink() or _is_junction(entry)) and entry.resolve() == (durable_skills_root / name).resolve()
        except OSError:
            links_to_store = False
        md = entry / "SKILL.md"
        only_managed = _dir_has_only_managed_skill_files(entry)
        hash_known = only_managed and md.is_file() and _sha256_bytes(md.read_bytes()) in set(managed.get(name, ()))
        if links_to_store or _is_prior_wary_kit_target(entry) or hash_known:
            _remove_existing_entry(entry)
            removed.append(name)
            print(f"Removed standalone {name} at {entry}; the {CLAUDE_PLUGIN_ID} plugin provides it.", file=out, flush=True)
        else:
            print(f"Kept your customized {name} at {entry}; the {CLAUDE_PLUGIN_ID} plugin also provides it.", file=out, flush=True)
    return removed


def sync_durable_kit(kit_root: Path, state_root: Path) -> Path:
    """Copy durable kit assets (docs, tools/chat-export, example, templates) into `<state_root>/kit/`."""
    assert_not_dev_runtime(state_root)
    src_root = kit_root.expanduser().resolve()
    durable_kit = (state_root.expanduser().resolve() / "kit")
    if src_root == durable_kit:
        return durable_kit
    durable_kit.mkdir(parents=True, exist_ok=True)
    for rel_dir in DURABLE_KIT_DIRS:
        src = src_root / rel_dir
        if src.is_dir():
            dst = durable_kit / rel_dir
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src, dst, dirs_exist_ok=True)
    for rel_file in DURABLE_KIT_FILES:
        src = src_root / rel_file
        if src.is_file():
            dst = durable_kit / rel_file
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
    return durable_kit


_SHARED_AGENTS_NATIVE_CLIENTS: frozenset[str] = frozenset({"copilot", "cursor", "gemini-cli"})


def _sync_skill_entry(
    dest: Path,
    durable_skill_dir: Path,
    *,
    name: str,
    known_hashes: set[str],
    upgraded_durable: bool,
    out,
) -> Path:
    """Install, upgrade, repair, or preserve a single skill link/directory at `dest`."""
    if _is_broken_link(dest):
        missing = _remove_broken_link(dest)
        print(f"Replaced broken {name} link at {dest} (missing target: {missing}).", file=out, flush=True)

    link_target: Path | None = durable_skill_dir
    if os.path.lexists(dest):
        if not (dest / "SKILL.md").is_file():
            raise ValueError(f"Inspect {dest} before retrying. Existing {name} directory has no SKILL.md file.")
        existing_sha = _sha256_bytes((dest / "SKILL.md").read_bytes())
        existing_resolved = dest.resolve()
        if existing_resolved == durable_skill_dir.resolve():
            if upgraded_durable:
                print(f"Upgraded {name} at {dest}.", file=out, flush=True)
            else:
                print(f"{name} is already installed at {dest}.", file=out, flush=True)
            link_target = None
        elif _is_prior_wary_kit_target(dest) or (existing_sha in known_hashes and _dir_has_only_managed_skill_files(dest)):
            _remove_existing_entry(dest)
            print(f"Upgraded {name} at {dest} to durable store.", file=out, flush=True)
            link_target = durable_skill_dir
        else:
            print(f"Kept your customized {name} at {dest}.", file=out, flush=True)
            link_target = None

    if link_target is not None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".wary-install-", dir=dest.parent) as stage:
            staged = Path(stage) / name
            _create_dir_link(link_target, staged)
            try:
                staged.rename(dest)
            except FileExistsError:
                print(f"{name} already exists at {dest}.", file=out, flush=True)
            else:
                print(f"Installed {name} at {dest}.", file=out, flush=True)
    return dest / "SKILL.md"


def install_skills(
    skills_source: Path,
    client: str,
    *,
    state_root: Path | None = None,
    kit_root: Path | None = None,
    home: Path | None = None,
    codex_home: Path | None = None,
    stream=None,
) -> dict[str, Path]:
    """Copy skills into durable `<state_root>/kit/skills/`, sync shared `~/.agents/skills/`, and link `client`."""
    source_root = skills_source.expanduser().resolve()
    if not source_root.is_dir():
        raise FileNotFoundError(f"Bundled skills directory not found: {source_root}")
    skill_dirs = sorted(
        p for p in source_root.iterdir()
        if p.is_dir() and (p / "SKILL.md").is_file() and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", p.name)
    )
    if not skill_dirs:
        raise ValueError(f"No valid skill directories with SKILL.md found under {source_root}.")

    resolved_state = (state_root or default_state_root(home=home)).expanduser().resolve()
    assert_not_dev_runtime(resolved_state)

    inferred_kit = kit_root or (source_root.parent if source_root.name == "skills" else None)
    if inferred_kit is not None and inferred_kit.is_dir():
        durable_kit = sync_durable_kit(inferred_kit, resolved_state)
    else:
        durable_kit = resolved_state / "kit"
        durable_kit.mkdir(parents=True, exist_ok=True)

    durable_skills_root = durable_kit / "skills"
    durable_skills_root.mkdir(parents=True, exist_ok=True)
    ledger_path = durable_kit / MANAGED_SKILLS_LEDGER
    managed = _load_managed_skill_hashes(ledger_path)

    out = sys.stdout if stream is None else stream
    user_home = (home or Path.home()).expanduser()
    raw_shared_root = user_home / ".agents/skills"
    if _is_broken_link(raw_shared_root):
        missing = _remove_broken_link(raw_shared_root)
        print(f"Replaced broken shared skills root at {raw_shared_root} (missing target: {missing}).", file=out, flush=True)
    shared_root = shared_agents_skill_root(home=home)
    shared_root.mkdir(parents=True, exist_ok=True)

    root = client_skill_root(client, home=home, codex_home=codex_home)
    try:
        root_same_as_shared = root.resolve() == shared_root
    except OSError:
        root_same_as_shared = root == shared_root
    native_shared_only = client in _SHARED_AGENTS_NATIVE_CLIENTS

    via_plugin = client == "claude" and claude_plugin_delivers_skills(home=home)
    plugin_root = resolved_state / "claude-plugin/wary"
    plugin_skills = plugin_root / "skills"
    if via_plugin:
        print(
            f"Delivering {len(skill_dirs)} Wary skills for claude through the {CLAUDE_PLUGIN_ID} plugin "
            f"(shared root: {shared_root}; stable store: {durable_skills_root}).",
            file=out,
            flush=True,
        )
    elif native_shared_only or root_same_as_shared:
        print(
            f"Installing {len(skill_dirs)} Wary skills for {client} into {shared_root} "
            f"(stable store: {durable_skills_root}).",
            file=out,
            flush=True,
        )
    else:
        print(
            f"Installing {len(skill_dirs)} Wary skills for {client} into {root} and {shared_root} "
            f"(stable store: {durable_skills_root}).",
            file=out,
            flush=True,
        )
        root.mkdir(parents=True, exist_ok=True)

    installed: dict[str, Path] = {}
    for src in skill_dirs:
        name = src.name
        new_bytes = (src / "SKILL.md").read_bytes()
        new_sha = _sha256_bytes(new_bytes)
        known_hashes = set(managed.get(name, ()))

        durable_skill_dir = durable_skills_root / name
        durable_skill_md = durable_skill_dir / "SKILL.md"
        upgraded_durable = False
        if src.resolve() != durable_skill_dir.resolve():
            if not durable_skill_md.is_file():
                shutil.copytree(src, durable_skill_dir, dirs_exist_ok=True)
            else:
                cur_sha = _sha256_bytes(durable_skill_md.read_bytes())
                if cur_sha == new_sha:
                    pass
                elif cur_sha in known_hashes and _dir_has_only_managed_skill_files(durable_skill_dir):
                    shutil.rmtree(durable_skill_dir)
                    shutil.copytree(src, durable_skill_dir)
                    upgraded_durable = True
                else:
                    print(f"Kept your customized durable {name} at {durable_skill_dir}.", file=out, flush=True)
        known_hashes.add(new_sha)
        managed[name] = sorted(known_hashes)

        shared_skill_md = _sync_skill_entry(
            shared_root / name,
            durable_skill_dir,
            name=name,
            known_hashes=known_hashes,
            upgraded_durable=upgraded_durable,
            out=out,
        )

        if via_plugin:
            installed[name] = (plugin_skills / name / "SKILL.md") if plugin_root.is_dir() else durable_skill_md
            continue

        if root_same_as_shared:
            installed[name] = shared_skill_md
            continue

        dest = root / name
        if native_shared_only:
            if _is_broken_link(dest):
                missing = _remove_broken_link(dest)
                print(f"Removed broken {name} link at {dest} (missing target: {missing}).", file=out, flush=True)
            if os.path.lexists(dest):
                installed[name] = _sync_skill_entry(
                    dest,
                    durable_skill_dir,
                    name=name,
                    known_hashes=known_hashes,
                    upgraded_durable=upgraded_durable,
                    out=out,
                )
            else:
                installed[name] = shared_skill_md
            continue

        installed[name] = _sync_skill_entry(
            dest,
            durable_skill_dir,
            name=name,
            known_hashes=known_hashes,
            upgraded_durable=upgraded_durable,
            out=out,
        )

    cleanup_bases = [shared_root]
    if not root_same_as_shared:
        cleanup_bases.append(root)
    active_names = {src.name for src in skill_dirs}
    for old_name in RETIRED_MANAGED_SKILLS:
        if old_name in active_names:
            continue
        old_known = set(managed.get(old_name, ()))
        for base in cleanup_bases:
            old_link = base / old_name
            if not os.path.lexists(old_link):
                continue
            if _is_broken_link(old_link):
                _remove_broken_link(old_link)
                print(f"Removed retired broken skill link {old_name} at {old_link}.", file=out, flush=True)
            else:
                old_md = old_link / "SKILL.md"
                is_unmodified = _is_prior_wary_kit_target(old_link) or (
                    _dir_has_only_managed_skill_files(old_link)
                    and old_md.is_file()
                    and _sha256_bytes(old_md.read_bytes()) in old_known
                )
                if is_unmodified:
                    _remove_existing_entry(old_link)
                    print(f"Removed retired Wary skill {old_name} at {old_link}.", file=out, flush=True)
                else:
                    print(f"Kept customized legacy skill {old_name} at {old_link}.", file=out, flush=True)
        old_durable = durable_skills_root / old_name
        if os.path.lexists(old_durable):
            old_durable_md = old_durable / "SKILL.md"
            if _dir_has_only_managed_skill_files(old_durable) and (
                not old_durable_md.is_file() or _sha256_bytes(old_durable_md.read_bytes()) in old_known
            ):
                _remove_existing_entry(old_durable)

    _save_managed_skill_hashes(ledger_path, managed)
    staged_plugin_skills = resolved_state / "claude-plugin/wary/skills"
    if plugin_root.is_dir() and durable_skills_root.is_dir():
        if staged_plugin_skills.exists():
            shutil.rmtree(staged_plugin_skills)
        shutil.copytree(
            durable_skills_root,
            staged_plugin_skills,
            ignore=shutil.ignore_patterns(*RETIRED_MANAGED_SKILLS),
        )
    if via_plugin:
        remove_managed_client_skills("claude", state_root=resolved_state, home=home, stream=out)
    return installed


def download_cpu_onnx_models(
    models_root: Path,
    *,
    allow_download: bool = False,
    timeout: int = 120,
) -> dict[str, Path]:
    """Explicit opt-in download of CPU ONNX Nomic embedder and MiniLM reranker weights."""
    if not allow_download:
        raise ValueError("CPU ONNX model download requires explicit opt-in (allow_download=True).")
    models_root = models_root.expanduser().resolve()
    models_root.mkdir(parents=True, exist_ok=True)
    result: dict[str, Path] = {}
    for key, spec in CPU_ONNX_MODELS.items():
        target_dir = models_root / spec["subdir"]
        target_dir.mkdir(parents=True, exist_ok=True)
        for filename, url in spec["files"].items():
            dest = target_dir / filename
            if dest.is_file() and dest.stat().st_size > 0:
                print(f"Already present: {dest}", flush=True)
                continue
            print(f"Downloading {key}/{filename}...", flush=True)
            req = Request(url, headers={"User-Agent": "WaryEngine-Setup/1.0"})
            tmp = target_dir / f".{filename}.download"
            try:
                with urlopen(req, timeout=timeout) as resp, tmp.open("wb") as out:
                    while True:
                        chunk = resp.read(1024 * 256)
                        if not chunk:
                            break
                        out.write(chunk)
                if not tmp.is_file() or tmp.stat().st_size == 0:
                    raise ValueError(f"Empty download received for {url}")
                if filename.endswith(".json"):
                    json.loads(tmp.read_text(encoding="utf-8"))
                os.replace(tmp, dest)
            finally:
                tmp.unlink(missing_ok=True)
        result[key] = target_dir
    return result
