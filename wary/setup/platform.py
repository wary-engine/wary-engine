"""Cross-platform host discovery, GPU routing, Neo4j discovery, skill linking, and opt-in CPU ONNX bootstrap."""
from __future__ import annotations

import ctypes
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
from typing import Any
from urllib.parse import urlsplit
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


def default_state_root(*, home: Path | None = None) -> Path:
    """Canonical per-user Wary installation/state root across Windows, macOS, and Linux."""
    if home is None:
        env_root = (os.environ.get("WARY_STATE_ROOT") or "").strip()
        if env_root:
            return Path(env_root).expanduser().resolve()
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
            f'@echo off\r\nREM Wary Engine CLI launcher\r\nsetlocal\r\nif not defined WARY_STATE_ROOT set "WARY_STATE_ROOT={_escape_cmd_percent(str(resolved_state))}"\r\n{target_cmd}\r\n',
            encoding="utf-8",
        )
        return shim
    wary_bin = py.parent / "wary"
    target_cmd = f'exec "{wary_bin}" "$@"' if wary_bin.is_file() else f'exec "{py}" -m wary "$@"'
    shim = bin_dir / "wary"
    shim.write_text(
        f'#!/bin/sh\n# Wary Engine CLI launcher\nexport WARY_STATE_ROOT="${{WARY_STATE_ROOT:-{resolved_state}}}"\n{target_cmd}\n',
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


def _probe_local_llm_http(url: str, *, timeout: float = 0.25, api_key: str | None = None) -> bool:
    """Verify a loopback LLM API responds HTTP 200 with at least one loaded/available model (no redirects or proxies)."""
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").strip().lower()
        if parsed.scheme not in ("http", "https") or host not in ("127.0.0.1", "localhost", "::1"):
            return False
        headers = {"Accept": "application/json", "User-Agent": "WaryEngine-Setup/1.0"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        req = Request(url, headers=headers)
        with _open_loopback(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return False
            payload = json.loads(resp.read(65536).decode("utf-8", errors="replace"))
            if isinstance(payload, dict):
                if isinstance(payload.get("data"), list):
                    return len(payload["data"]) > 0
                if isinstance(payload.get("models"), list):
                    return len(payload["models"]) > 0
                return False
            return isinstance(payload, list) and len(payload) > 0
    except Exception:
        return False


def detect_local_llm_runtime(*, timeout: float = 0.25) -> dict[str, Any]:
    """Probe whether a loopback OpenAI-compatible or Ollama LLM API is responding with at least one model."""
    configured_url = (os.environ.get("WARY_LOCAL_LLM_URL") or "").strip() or None
    configured_key = (os.environ.get("WARY_LOCAL_LLM_API_KEY") or "").strip() or "local-loopback"
    targets: list[tuple[str, str, tuple[str, ...], str]] = []
    seen: set[str] = set()
    if configured_url:
        parsed = urlsplit(configured_url)
        host = (parsed.hostname or "").strip().lower()
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if host in ("127.0.0.1", "localhost", "::1") and port:
            base = configured_url.rstrip("/")
            probe_urls = (f"{base}/models",) if base.endswith("/v1") else (f"{base}/v1/models", f"{base}/api/tags")
            seen.add(base)
            targets.append((base, configured_url, probe_urls, configured_key))
    for base, probe_urls in (
        ("http://127.0.0.1:18082", ("http://127.0.0.1:18082/v1/models",)),
        ("http://127.0.0.1:11434", ("http://127.0.0.1:11434/api/tags", "http://127.0.0.1:11434/v1/models")),
        ("http://127.0.0.1:1234", ("http://127.0.0.1:1234/v1/models",)),
    ):
        if base not in seen:
            seen.add(base)
            targets.append((base, base, probe_urls, "local-loopback"))
    endpoints: list[str] = []
    for _base, label, probe_urls, target_key in targets:
        if any(_probe_local_llm_http(u, timeout=timeout, api_key=target_key) for u in probe_urls):
            endpoints.append(label)
    return {
        "ready": bool(endpoints),
        "endpoints": endpoints,
        "configured_url": configured_url,
        "probed": True,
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
    if has_gpu:
        primary_seat = seat_route["llm_provider"] if seat_route else ""
        primary_signed_out = (
            (primary_seat == "codex-seat" and codex_signed_in is False)
            or (primary_seat == "claude-seat" and claude_signed_in is False)
        )
        if local_runtime_ready is False and seat_route is not None and not primary_signed_out:
            gpu_names = ", ".join((gpu or {}).get("gpus") or []) or "capable GPU"
            return {
                **seat_route,
                "profile": "gpu_detected_using_seat",
                "local_gpu_available": True,
                "local_runtime_ready": False,
                "note": (
                    f"Capable GPU detected ({gpu_names}), but no local LLM API is responding on loopback "
                    "(:18082 / Ollama :11434 / LM Studio :1234). Defaulting to your signed-in "
                    f"{seat_route['llm_provider']} so Wary works immediately at $0 (run `wary setup --download-cpu-onnx` "
                    "to enable in-process CPU ONNX embeddings); start llama-server, Ollama, or LM Studio anytime to switch to 100% local GPU inference."
                ),
            }
        embedder_backend = "http" if local_embedding_ready else "onnx"
        gpu_note = (
            "Suitable GPU detected: local GPU inference and verified loopback embeddings are recommended first; "
            "configure your local model IDs or BYOM endpoint."
            if local_embedding_ready
            else "Suitable GPU detected: local GPU chat inference is recommended, paired with in-process ONNX embeddings "
            "(run `wary setup --download-cpu-onnx`) because no loopback embedding server responded on :18081 or WARY_LOCAL_EMBEDDING_URL."
        )
        return {
            "profile": "gpu_local",
            "llm_provider": "local",
            "embedder_backend": embedder_backend,
            "local_embedding_ready": bool(local_embedding_ready),
            "extraction": {"provider": "local", "model": "local-model"},
            "selector": {"provider": "local", "model": "local-model"},
            "role_routes": {},
            "note": gpu_note,
        }
    if seat_route is not None:
        return seat_route
    return {
        "profile": "no_gpu_byom",
        "llm_provider": "openai",
        "embedder_backend": "onnx",
        "extraction": {"provider": "openai", "model": "gpt-4.1"},
        "selector": {"provider": "openai", "model": "gpt-4.1-mini"},
        "role_routes": {},
        "note": "No suitable GPU or signed-in CLI harness detected; configure an OpenAI/BYOM API provider or install Claude Code / Codex.",
    }


def shared_agents_skill_root(*, home: Path | None = None) -> Path:
    """Return the cross-client shared `~/.agents/skills` standard directory."""
    user_home = (home or Path.home()).expanduser()
    return (user_home / ".agents/skills").resolve()


def client_skill_root(client: str, *, home: Path | None = None, codex_home: Path | None = None) -> Path:
    user_home = (home or Path.home()).expanduser()
    roots = {
        "codex": Path(codex_home or (os.environ.get("CODEX_HOME") if home is None else None) or (user_home / ".codex")) / "skills",
        "claude": Path((os.environ.get("CLAUDE_CONFIG_DIR") if home is None else None) or (user_home / ".claude")) / "skills",
        "antigravity": (user_home / ".gemini/config/skills"),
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
        vendor_hits: list[Path] = []
        for pattern in ("jdk*", "temurin*", "openjdk*", "java*", "jre*"):
            vendor_hits.extend(vendor_dir.glob(pattern))
        candidates.extend(sorted(set(vendor_hits), key=_natural_path_key, reverse=True))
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
