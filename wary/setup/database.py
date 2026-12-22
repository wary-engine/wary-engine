"""Cross-platform lifecycle manager for Wary's loopback-only Neo4j Community 5 instance (`wary database`)."""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any
from urllib.parse import urlsplit

import psutil

from wary.intake import owner
from wary.intake.process_lock import locked
from wary.setup.platform import (
    _resolve_java_candidate,
    assert_not_dev_runtime,
    default_state_root,
    discover_java_home,
    discover_neo4j,
    install_cli_shim,
    is_dev_runtime_root,
    is_real_console_stdin,
    register_darwin_launch_agent,
    register_windows_user_task,
    unregister_darwin_launch_agent,
    unregister_windows_user_task,
)

DEFAULT_PORT = 19187
MARKER = "wary-neo4j5-v2"


def _atomic_write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _neo4j_config_text(db_dir: Path, port: int) -> str:
    lines = [
        "server.default_listen_address=127.0.0.1",
        "server.default_advertised_address=127.0.0.1",
        f"server.bolt.listen_address=127.0.0.1:{port}",
        f"server.bolt.advertised_address=127.0.0.1:{port}",
        "server.http.enabled=false",
        "server.https.enabled=false",
        "dbms.security.auth_enabled=true",
        "dbms.usage_report.enabled=false",
        "server.memory.heap.initial_size=128m",
        "server.memory.heap.max_size=512m",
        "server.memory.pagecache.size=128m",
    ]
    for role in ("data", "logs", "run", "plugins", "import", "transaction.logs.root"):
        lines.append(f"server.directories.{role}={(db_dir / role).as_posix()}")
    return "\n".join(lines) + "\n"


def validate_neo4j_home(home: Path) -> Path:
    resolved = home.expanduser().resolve()
    launcher = resolved / "bin" / ("neo4j.bat" if os.name == "nt" else "neo4j")
    lib = resolved / "lib"
    if not launcher.is_file() or not lib.is_dir():
        raise ValueError(f"Neo4j Community installation missing bin/neo4j or lib/: {resolved}")
    if list(lib.glob("neo4j-enterprise-*.jar")):
        raise ValueError("`wary database` manages Neo4j Community 5.24+ installations (Enterprise jar detected).")
    versions = [re.fullmatch(r"neo4j-5\.(\d+)\.\d+\.jar", jar.name) for jar in lib.glob("neo4j-5.*.jar")]
    if not any(v and int(v.group(1)) >= 24 for v in versions):
        calver = sorted(jar.name for jar in lib.glob("neo4j-202*.jar"))
        if calver:
            raise ValueError(
                f"Detected Neo4j CalVer ({calver[0]}) in {resolved}, but `wary database` requires Neo4j Community 5.24+ "
                "(5.26 LTS recommended). Download Neo4j Community 5.26 LTS from https://neo4j.com/deployment-center/ "
                "(unversioned `brew install neo4j` installs 2025/2026+ CalVer)."
            )
        raise ValueError(f"Neo4j Community 5.24 or newer 5.x required in {resolved}.")
    return resolved


def resolve_neo4j_home(state_root: Path, explicit: Path | None = None) -> Path | None:
    if explicit is not None:
        return validate_neo4j_home(explicit)
    discovered = discover_neo4j(state_root=state_root)
    rec = discovered.get("recommended_neo4j_home")
    return Path(rec) if rec else None


def validate_java_home(home: Path) -> Path:
    resolved = _resolve_java_candidate(home)
    if resolved is None:
        raise ValueError(f"Java installation missing bin/java: {home.expanduser().resolve()}")
    return resolved


def _upsert_env_values(env_path: Path, updates: dict[str, str], *, state_root: Path | None = None) -> None:
    if _env_file_is_dev_runtime(env_path, state_root=state_root):
        raise ValueError(f"Refused: {env_path} belongs to a developer multi-plane installation or user-level roaming env.")
    if state_root is not None and _env_file_belongs_to_other_state(env_path, state_root):
        raise ValueError(f"Refused: {env_path} belongs to another Wary installation outside {state_root}.")
    existing = env_path.read_text(encoding="utf-8-sig") if env_path.is_file() else ""
    lines = existing.splitlines()
    remaining = dict(updates)
    managed = set(updates)
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            cand = stripped[7:].strip() if stripped.startswith("export ") else stripped
            key = cand.split("=", 1)[0].strip()
            if key in managed:
                if key in remaining:
                    out.append(f"{key}={remaining.pop(key)}")
                # Drop any duplicate assignments for keys we just updated so last-wins readers see the new value.
                continue
        out.append(line)
    for key, val in remaining.items():
        out.append(f"{key}={val}")
    text = "\n".join(out).rstrip("\n") + "\n"
    _atomic_write_bytes(env_path, text.encode("utf-8"))


def _remove_env_keys(env_path: Path, keys: tuple[str, ...] | list[str], *, state_root: Path | None = None) -> bool:
    """Remove plaintext assignments for named keys from a `.env` file without disturbing other settings."""
    if not env_path.is_file():
        return False
    if _env_file_is_dev_runtime(env_path, state_root=state_root):
        raise ValueError(f"Refused: {env_path} belongs to a developer multi-plane installation or user-level roaming env.")
    if state_root is not None and _env_file_belongs_to_other_state(env_path, state_root):
        raise ValueError(f"Refused: {env_path} belongs to another Wary installation outside {state_root}.")
    targets = {str(k).strip() for k in keys if str(k).strip()}
    if not targets:
        return False
    existing = env_path.read_text(encoding="utf-8-sig")
    out: list[str] = []
    removed = False
    for line in existing.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            cand = stripped[7:].strip() if stripped.startswith("export ") else stripped
            key = cand.split("=", 1)[0].strip()
            if key in targets:
                removed = True
                continue
        out.append(line)
    if not removed:
        return False
    text = ("\n".join(out).rstrip("\n") + "\n") if out else ""
    _atomic_write_bytes(env_path, text.encode("utf-8"))
    return True


def _read_dotenv_value(env_path: Path, key: str) -> str | None:
    """Read a single KEY=VALUE entry from a `.env` file using python-dotenv parsing (last-wins, comment-safe)."""
    if not env_path.is_file():
        return None
    try:
        from dotenv import dotenv_values
        values = dotenv_values(env_path)
        val = values.get(key)
        return val.strip() if isinstance(val, str) and val.strip() else None
    except ImportError:
        pass
    except OSError:
        return None
    try:
        lines = env_path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return None
    found: str | None = None
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        k, v = line.split("=", 1)
        if k.strip() != key:
            continue
        val = v.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        elif " #" in val:
            val = val.split(" #", 1)[0].strip()
        found = val.strip() or None
    return found


def _path_is_within(path: Path, root: Path) -> bool:
    try:
        path.expanduser().resolve().relative_to(root.expanduser().resolve())
        return True
    except (OSError, ValueError):
        return False


def _is_user_roaming_env(env_path: Path) -> bool:
    """Return True when env_path targets a user-level roaming `wary.env` file."""
    try:
        resolved = env_path.expanduser().resolve()
    except OSError:
        resolved = env_path
    for candidate in owner._user_env_paths():
        try:
            if resolved == candidate.expanduser().resolve():
                return True
        except OSError:
            if resolved == candidate:
                return True
    if os.name == "nt":
        try:
            home_roaming = Path.home().joinpath("AppData", "Roaming", "wary", "wary.env").resolve()
            if resolved == home_roaming:
                return True
        except (OSError, RuntimeError):
            pass
    return False


def _env_path_inside_dev_runtime(env_path: Path) -> bool:
    """Return True when env_path sits inside a developer multi-plane runtime directory tree."""
    try:
        return is_dev_runtime_root(env_path.expanduser().resolve().parent)
    except OSError:
        return False


def _process_state_root_is_dev_runtime() -> bool:
    raw = owner.env("STATE_ROOT")
    if not raw:
        return False
    try:
        return is_dev_runtime_root(Path(raw))
    except OSError:
        return False


def _declared_state_root(env_path: Path) -> Path | None:
    declared = _read_dotenv_value(env_path, "WARY_STATE_ROOT")
    if not declared:
        return None
    try:
        return Path(declared).expanduser().resolve()
    except OSError:
        return None


def _env_file_is_dev_runtime(env_path: Path, *, state_root: Path | None = None) -> bool:
    """Return True when env_path is a user-level roaming wary.env, sits in or targets a dev runtime,
    or is written without matching non-dev state ownership while process WARY_STATE_ROOT points to a dev runtime."""
    if _is_user_roaming_env(env_path) or _env_path_inside_dev_runtime(env_path):
        return True
    try:
        exists = env_path.is_file()
    except OSError:
        return state_root is None or not _path_is_within(env_path, state_root)
    declared = _declared_state_root(env_path) if exists else None
    if declared is not None and is_dev_runtime_root(declared):
        return True
    if _process_state_root_is_dev_runtime():
        if state_root is not None:
            resolved_state = state_root.expanduser().resolve()
            if is_dev_runtime_root(resolved_state):
                return True
            if _path_is_within(env_path, resolved_state):
                return False
            if declared is not None and declared == resolved_state:
                return False
            return True
        if declared is None:
            return True
        explicit_env = owner.env("ENV_FILE")
        if explicit_env:
            try:
                if env_path.expanduser().resolve() == Path(explicit_env).expanduser().resolve():
                    return True
            except OSError:
                return True
    return False


def _env_file_belongs_to_other_state(env_path: Path, state_root: Path) -> bool:
    """Return True unless env_path lives inside state_root or explicitly declares WARY_STATE_ROOT resolving to it."""
    resolved_state = state_root.expanduser().resolve()
    if _is_user_roaming_env(env_path) or _env_path_inside_dev_runtime(env_path):
        return True
    in_state = _path_is_within(env_path, resolved_state)
    try:
        exists = env_path.is_file()
    except OSError:
        # An unreadable/ACL-locked WARY_ENV_FILE outside state_root belongs to another installation.
        return not in_state
    declared = _declared_state_root(env_path) if exists else None
    if declared is not None:
        return is_dev_runtime_root(declared) or declared != resolved_state
    return not in_state


def _target_env_file(state_root: Path) -> Path:
    """Resolve the dotenv target file, honoring explicit WARY_ENV_FILE unless it belongs to another state root."""
    explicit_env = owner.env("ENV_FILE")
    if explicit_env:
        candidate = Path(explicit_env).expanduser()
        if not _env_file_belongs_to_other_state(candidate, state_root):
            return candidate
    return state_root / ".env"


def _resolve_neo4j_password(state_root: Path) -> str | None:
    """Resolve NEO4J_PASSWORD honoring WARY_NO_DOTENV and WARY_ENV_FILE before falling back to `<state_root>/.env`."""
    direct = owner.secret("NEO4J_PASSWORD")
    if direct:
        return direct
    if owner._no_dotenv():
        return None
    return _read_dotenv_value(_target_env_file(state_root), "NEO4J_PASSWORD")


def _store_or_fallback_password(state_root: Path, password: str) -> str:
    """Store NEO4J_PASSWORD in Windows Credential Manager / OS keychain by default; fall back to dotenv only if unavailable."""
    try:
        owner.store_secret("NEO4J_PASSWORD", password)
    except (RuntimeError, OSError):
        _upsert_env_values(_target_env_file(state_root), {"NEO4J_PASSWORD": password}, state_root=state_root)
        return "dotenv_fallback"
    os.environ.pop("NEO4J_PASSWORD", None)
    try:
        _remove_env_keys(_target_env_file(state_root), ("NEO4J_PASSWORD",), state_root=state_root)
    except (OSError, ValueError):
        pass
    return "os_credential_vault"


def _port_open(port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def _configured_port(state_root: Path, explicit_port: int | None = None) -> int:
    if explicit_port is not None:
        return explicit_port
    marker = state_root / "database/instance.json"
    if marker.is_file():
        try:
            spec = json.loads(marker.read_text(encoding="utf-8"))
            if isinstance(spec.get("port"), int):
                return spec["port"]
        except (OSError, ValueError):
            pass
    uri = (os.environ.get("WARY_LOCAL_NEO4J_URI") or os.environ.get("NEO4J_URI") or "").strip()
    if uri:
        parsed = urlsplit(uri)
        if parsed.port:
            return parsed.port
    return DEFAULT_PORT


def _read_owner_record(db_dir: Path) -> dict[str, Any] | None:
    path = db_dir / "run/wary-owner.json"
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else None
    except (OSError, ValueError):
        return None


def _verified_running_pid(db_dir: Path) -> int | None:
    info = _read_owner_record(db_dir)
    if not info:
        return None
    pid = info.get("pid")
    started = info.get("started")
    if not isinstance(pid, int) or not isinstance(started, (int, float)):
        return None
    try:
        proc = psutil.Process(pid)
        if proc.is_running() and abs(proc.create_time() - float(started)) < 2.0:
            return pid
    except (psutil.Error, OSError):
        pass
    return None


def _clean_neo4j_env(home: Path, db_dir: Path, *, state_root: Path | None = None, java_home: Path | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("NEO4J_", "OPENAI_", "GRAPHITI_"))}
    env["NEO4J_HOME"] = str(home)
    env["NEO4J_CONF"] = str(db_dir / "conf")
    resolved_java = validate_java_home(java_home) if java_home is not None else discover_java_home(state_root=state_root)
    if resolved_java is not None:
        java_bin = str(resolved_java / "bin")
        existing_entries: list[str] = []
        if os.name == "nt":
            for k in [k for k in env if k.upper() == "JAVA_HOME"]:
                env.pop(k, None)
            for k in [k for k in env if k.upper() == "PATH"]:
                raw = env.pop(k, "") or ""
                existing_entries.extend(p for p in raw.split(os.pathsep) if p)
        else:
            raw = env.get("PATH") or ""
            existing_entries = [p for p in raw.split(os.pathsep) if p]
        env["JAVA_HOME"] = str(resolved_java)
        filtered = [p for p in existing_entries if os.path.normcase(p) != os.path.normcase(java_bin)]
        env["PATH"] = os.pathsep.join([java_bin, *filtered]) if filtered else java_bin
    return env


_WIN_CMD_UNSAFE_CHARS = frozenset('&|<>^%!"\r\n\x00')


def _validate_windows_neo4j_password(password: str) -> None:
    if os.name != "nt":
        return
    if any(ch in _WIN_CMD_UNSAFE_CHARS for ch in password) or password.endswith("\\"):
        raise ValueError(
            "Windows neo4j-admin.bat cannot safely accept shell metacharacters (& | < > ^ % ! \" CR LF) "
            "or a trailing backslash. Choose a password without those characters or leave blank to auto-generate one."
        )


def _set_initial_password(
    home: Path,
    db_dir: Path,
    password: str,
    *,
    state_root: Path | None = None,
    java_home: Path | None = None,
) -> bool:
    admin_bin = home / "bin" / ("neo4j-admin.bat" if os.name == "nt" else "neo4j-admin")
    if not admin_bin.is_file():
        return False
    if os.name == "nt":
        if any(ch in _WIN_CMD_UNSAFE_CHARS for ch in str(admin_bin)):
            raise ValueError("Neo4j home path contains unsupported Windows shell metacharacters.")
        _validate_windows_neo4j_password(password)
        comspec = os.environ.get("ComSpec", "cmd.exe")
        cmd: list[str] | str = f'"{comspec}" /d /s /c ""{admin_bin}" dbms set-initial-password "{password}""'
    else:
        cmd = [str(admin_bin), "dbms", "set-initial-password", password]
    kwargs: dict[str, Any] = {
        "cwd": home,
        "env": _clean_neo4j_env(home, db_dir, state_root=state_root, java_home=java_home),
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 45,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(cmd, **kwargs)
    except (subprocess.TimeoutExpired, OSError):
        # Never allow TimeoutExpired to dump the password-bearing command argv into a traceback.
        return False
    return proc.returncode == 0


def _init_database_internal(
    state_root: Path,
    *,
    neo4j_home: Path | None = None,
    java_home: Path | None = None,
    port: int | None = None,
    password: str | None = None,
) -> tuple[dict[str, Any], str]:
    """Prepare loopback-only Neo4j Community config and return `(public_result, chosen_password)`."""
    resolved_state = state_root.expanduser().resolve()
    assert_not_dev_runtime(resolved_state)
    resolved_home = resolve_neo4j_home(resolved_state, neo4j_home)
    if resolved_home is None:
        raise ValueError(
            "No Neo4j Community 5.24+ installation found. Extract Neo4j Community 5.26 LTS into "
            f"{resolved_state / 'vendor' / 'neo4j'} and pass `--home PATH`."
        )
    resolved_java = validate_java_home(java_home) if java_home is not None else discover_java_home(state_root=resolved_state)
    resolved_state.mkdir(parents=True, exist_ok=True)
    (resolved_state / "neo4j-home.txt").write_text(str(resolved_home) + "\n", encoding="utf-8")
    if java_home is not None and resolved_java is not None:
        (resolved_state / "java-home.txt").write_text(str(resolved_java) + "\n", encoding="utf-8")

    db_dir = resolved_state / "database"
    chosen_port = _configured_port(resolved_state, port)
    uri = f"bolt://127.0.0.1:{chosen_port}"
    marker = db_dir / "instance.json"

    with locked(resolved_state / "database.lock", timeout=10):
        existing_secret = password or _resolve_neo4j_password(resolved_state)
        if existing_secret:
            chosen_password = existing_secret
            storage = "existing"
        else:
            if is_real_console_stdin():
                entered = getpass.getpass("Neo4j password (press Enter to generate a strong random password): ").strip()
                chosen_password = entered or secrets.token_urlsafe(32)
            else:
                chosen_password = secrets.token_urlsafe(32)
            _validate_windows_neo4j_password(chosen_password)
            storage = _store_or_fallback_password(resolved_state, chosen_password)

        if password is not None:
            _validate_windows_neo4j_password(chosen_password)
            storage = _store_or_fallback_password(resolved_state, chosen_password)
        elif not marker.is_file():
            _validate_windows_neo4j_password(chosen_password)

        for sub in ("conf", "data", "logs", "run", "plugins", "import", "transaction.logs.root"):
            (db_dir / sub).mkdir(parents=True, exist_ok=True)
        conf_path = db_dir / "conf/neo4j.conf"
        conf_path.write_text(_neo4j_config_text(db_dir, chosen_port), encoding="utf-8")

        initial_password_applied = False
        if not marker.is_file():
            initial_password_applied = _set_initial_password(
                resolved_home,
                db_dir,
                chosen_password,
                state_root=resolved_state,
                java_home=resolved_java,
            )
            spec = {
                "format": MARKER,
                "port": chosen_port,
                "uri": uri,
                "database": "neo4j",
                "password_sha256": hashlib.sha256(chosen_password.encode("utf-8")).hexdigest(),
                "password_storage": storage,
                "initial_password_applied": initial_password_applied,
            }
            _atomic_write_bytes(marker, (json.dumps(spec, indent=2) + "\n").encode("utf-8"))

        _upsert_env_values(
            _target_env_file(resolved_state),
            {
                "NEO4J_URI": uri,
                "NEO4J_DATABASE": "neo4j",
                "NEO4J_USER": "neo4j",
                "WARY_LOCAL_NEO4J_URI": uri,
                "WARY_LOCAL_NEO4J_DATABASE": "neo4j",
            },
            state_root=resolved_state,
        )
    return (
        {
            "status": "initialized",
            "neo4j_home": str(resolved_home),
            "database_dir": str(db_dir),
            "uri": uri,
            "port": chosen_port,
            "password_storage": storage,
            "initial_password_applied": initial_password_applied,
        },
        chosen_password,
    )


def init_database(
    state_root: Path,
    *,
    neo4j_home: Path | None = None,
    java_home: Path | None = None,
    port: int | None = None,
    password: str | None = None,
) -> dict[str, Any]:
    """Prepare loopback-only Neo4j Community config, remember home, and store password in Credential Manager / keychain."""
    result, _ = _init_database_internal(state_root, neo4j_home=neo4j_home, java_home=java_home, port=port, password=password)
    return result


def _verify_bolt_login(uri: str, password: str, *, allow_initial_alter: bool = False) -> bool:
    from neo4j import GraphDatabase
    from neo4j.exceptions import AuthError, DriverError, Neo4jError, ServiceUnavailable

    try:
        with GraphDatabase.driver(uri, auth=("neo4j", password), connection_timeout=3, max_transaction_retry_time=0) as drv:
            with drv.session(database="neo4j") as session:
                session.run("RETURN 1").consume()
        return True
    except AuthError:
        if not allow_initial_alter:
            raise
        try:
            with GraphDatabase.driver(uri, auth=("neo4j", "neo4j"), connection_timeout=3, max_transaction_retry_time=0) as drv:
                with drv.session(database="system") as session:
                    session.run("ALTER CURRENT USER SET PASSWORD FROM $old TO $new", old="neo4j", new=password).consume()
            return True
        except (AuthError, DriverError, Neo4jError, ServiceUnavailable):
            return False
    except (DriverError, Neo4jError, ServiceUnavailable, OSError):
        return False


def start_database(
    state_root: Path,
    *,
    neo4j_home: Path | None = None,
    java_home: Path | None = None,
    port: int | None = None,
    wait_seconds: int = 90,
) -> dict[str, Any]:
    """Initialize if needed and start Wary's managed loopback Neo4j instance cleanly in the background."""
    resolved_state = state_root.expanduser().resolve()
    assert_not_dev_runtime(resolved_state)
    db_dir = resolved_state / "database"
    chosen_port = _configured_port(resolved_state, port)
    uri = f"bolt://127.0.0.1:{chosen_port}"

    existing_pid = _verified_running_pid(db_dir)
    if existing_pid is not None and _port_open(chosen_port):
        return {"status": "already_running", "pid": existing_pid, "uri": uri, "port": chosen_port}

    init_password: str | None = None
    if not (db_dir / "instance.json").is_file() or neo4j_home is not None or java_home is not None:
        _, init_password = _init_database_internal(
            resolved_state,
            neo4j_home=neo4j_home,
            java_home=java_home,
            port=chosen_port,
        )

    resolved_home = resolve_neo4j_home(resolved_state, neo4j_home)
    if resolved_home is None:
        raise ValueError("Neo4j home not configured. Run `wary database init --home PATH`.")

    password = init_password or _resolve_neo4j_password(resolved_state)
    if not password:
        raise ValueError(
            "NEO4J_PASSWORD is not configured. Run `wary setup --secrets --window --key NEO4J_PASSWORD` "
            "(or `wary setup --secrets` in your terminal)."
        )

    if _port_open(chosen_port):
        if _verify_bolt_login(uri, password):
            return {"status": "external_running", "uri": uri, "port": chosen_port}
        raise ValueError(f"Port {chosen_port} is already in use by another process that did not accept Wary credentials.")

    log_path = db_dir / "logs/wary-console.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    env = _clean_neo4j_env(resolved_home, db_dir, state_root=resolved_state, java_home=java_home)
    if os.name == "nt":
        cmd = [os.environ.get("ComSpec", "cmd.exe"), "/d", "/c", str(resolved_home / "bin/neo4j.bat"), "console"]
        popen_kwargs: dict[str, Any] = {
            "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        }
    else:
        cmd = [str(resolved_home / "bin/neo4j"), "console"]
        popen_kwargs = {"start_new_session": True}

    with log_path.open("ab") as log_stream:
        proc = subprocess.Popen(
            cmd,
            cwd=resolved_home,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_stream,
            stderr=subprocess.STDOUT,
            **popen_kwargs,
        )

    owner_file = db_dir / "run/wary-owner.json"
    ps_proc = psutil.Process(proc.pid)
    _atomic_write_bytes(
        owner_file,
        (json.dumps({
            "pid": proc.pid,
            "started": ps_proc.create_time(),
            "port": chosen_port,
            "uri": uri,
            "log": str(log_path),
        }, indent=2) + "\n").encode("utf-8"),
    )

    deadline = time.monotonic() + max(5, wait_seconds)
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            owner_file.unlink(missing_ok=True)
            raise RuntimeError(f"Neo4j exited early (code {proc.returncode}). Inspect {log_path}.")
        if _port_open(chosen_port) and _verify_bolt_login(uri, password, allow_initial_alter=True):
            return {
                "status": "started",
                "pid": proc.pid,
                "uri": uri,
                "port": chosen_port,
                "log": str(log_path),
            }
        time.sleep(1.0)

    stop_database(resolved_state)
    raise RuntimeError(f"Neo4j did not become ready on {uri} within {wait_seconds}s. Inspect {log_path}.")


def stop_database(state_root: Path) -> dict[str, Any]:
    """Stop only the verified Wary-managed Neo4j process tree."""
    resolved_state = state_root.expanduser().resolve()
    db_dir = resolved_state / "database"
    owner_file = db_dir / "run/wary-owner.json"
    pid = _verified_running_pid(db_dir)
    if pid is None:
        owner_file.unlink(missing_ok=True)
        return {"status": "not_running"}
    try:
        parent = psutil.Process(pid)
        family = [*reversed(parent.children(recursive=True)), parent]
        for child in family:
            try:
                child.terminate()
            except psutil.NoSuchProcess:
                pass
        _, alive = psutil.wait_procs(family, timeout=15)
        for child in alive:
            try:
                child.kill()
            except psutil.NoSuchProcess:
                pass
        psutil.wait_procs(alive, timeout=5)
    finally:
        owner_file.unlink(missing_ok=True)
    return {"status": "stopped", "pid": pid}


def database_status(state_root: Path) -> dict[str, Any]:
    resolved_state = state_root.expanduser().resolve()
    db_dir = resolved_state / "database"
    port = _configured_port(resolved_state)
    disc = discover_neo4j(state_root=resolved_state)
    managed_pid = _verified_running_pid(db_dir)
    return {
        "state_root": str(resolved_state),
        "database_dir": str(db_dir),
        "initialized": (db_dir / "instance.json").is_file(),
        "managed_pid": managed_pid,
        "port": port,
        "uri": f"bolt://127.0.0.1:{port}",
        "bolt_listening": _port_open(port),
        "neo4j_password_configured": bool(_resolve_neo4j_password(resolved_state)),
        **disc,
    }


def configure_autostart(state_root: Path, *, disable: bool = False) -> dict[str, Any]:
    """Register or remove OS sign-in autostart for Wary Neo4j + read-only MCP reader."""
    from xml.sax.saxutils import escape as xml_escape

    resolved_state = state_root.expanduser().resolve()
    assert_not_dev_runtime(resolved_state)
    shim = install_cli_shim(resolved_state)
    if sys.platform == "win32":
        from wary.setup.platform import _windows_wary_target_cmd

        task_name = "Wary Services"
        launcher = resolved_state / "bin/start-services.cmd"
        if disable:
            return unregister_windows_user_task(task_name=task_name, launcher=launcher, runner=subprocess.run)
        esc_state = str(resolved_state).replace("%", "%%")
        target_cmd = _windows_wary_target_cmd()
        launcher.write_text(
            "@echo off\r\n"
            "chcp 65001 >nul\r\n"
            "REM Wary Engine: Sign-in launcher for local Neo4j graph and read-only MCP memory reader\r\n"
            "setlocal\r\n"
            f'set "WARY_STATE_ROOT={esc_state}"\r\n'
            'set "WARY_WATCH_TASK_HOST=1"\r\n'
            f"{target_cmd} database start\r\n"
            "if errorlevel 1 exit /b %errorlevel%\r\n"
            f"{target_cmd} serve --transport http --host 127.0.0.1 --port 18090\r\n",
            encoding="utf-8",
            newline="",
        )
        return register_windows_user_task(
            task_name=task_name,
            launcher=launcher,
            description="Wary Engine: local Neo4j graph and read-only MCP memory reader.",
            trigger_kind="logon",
            unlimited_runtime=True,
            runner=subprocess.run,
        )

    if sys.platform == "darwin":
        label = "dev.wary.services"
        plist_path = Path.home() / f"Library/LaunchAgents/{label}.plist"
        if disable:
            return unregister_darwin_launch_agent(plist_path=plist_path, label=label, runner=subprocess.run)
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        import shlex
        launcher = resolved_state / "bin/start-services.sh"
        launcher.parent.mkdir(parents=True, exist_ok=True)
        q_state = shlex.quote(str(resolved_state))
        q_shim = shlex.quote(str(shim))
        launcher.write_text(
            f"#!/bin/sh\n# Wary Engine: Sign-in launcher for local Neo4j graph and read-only MCP memory reader\n"
            f"export WARY_STATE_ROOT={q_state}\n"
            f"{q_shim} database start || exit $?\n"
            f"exec {q_shim} serve --transport http --host 127.0.0.1 --port 18090\n",
            encoding="utf-8",
            newline="",
        )
        launcher.chmod(0o755)
        plist_path.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0"><dict>\n'
            f'  <key>Label</key><string>{label}</string>\n'
            f'  <key>ProgramArguments</key><array><string>{xml_escape(str(launcher))}</string></array>\n'
            '  <key>RunAtLoad</key><true/>\n'
            '</dict></plist>\n',
            encoding="utf-8",
            newline="",
        )
        res = register_darwin_launch_agent(plist_path=plist_path, label=label, runner=subprocess.run)
        res["launcher"] = str(launcher)
        return res

    unit_path = Path.home() / ".config/systemd/user/wary-services.service"
    systemctl = shutil.which("systemctl")
    if disable:
        existed = unit_path.exists()
        if existed:
            if not systemctl:
                raise RuntimeError(
                    f"Could not disable wary-services.service: `systemctl` not found on PATH; preserved {unit_path}. "
                    "Disable and stop wary-services.service manually before deleting the unit file."
                )
            dis = subprocess.run([systemctl, "--user", "disable", "--now", "wary-services.service"], capture_output=True, text=True)
            detail = (dis.stderr or dis.stdout or "").strip()
            low = detail.lower()
            bus_error = "connect to bus" in low or "dbus" in low or "failed to get d-bus" in low
            benign = (not bus_error) and any(
                tok in low
                for tok in (
                    "unit wary-services.service not loaded",
                    "unit wary-services.service does not exist",
                    "wary-services.service does not exist",
                    "wary-services.service not-found",
                )
            )
            if dis.returncode != 0 and not benign:
                raise RuntimeError(
                    f"Could not disable wary-services.service via systemctl ({detail[:200]}); preserved {unit_path}. "
                    "Run `systemctl --user disable --now wary-services.service` in a user systemd session."
                )
        unit_path.unlink(missing_ok=True)
        if systemctl:
            subprocess.run([systemctl, "--user", "daemon-reload"], capture_output=True, text=True)
        return {"platform": "linux", "unit": str(unit_path), "enabled": False, "removed": existed}
    import shlex
    launcher = resolved_state / "bin/start-services.sh"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    q_state = shlex.quote(str(resolved_state))
    q_shim = shlex.quote(str(shim))
    launcher.write_text(
        f"#!/bin/sh\n# Wary Engine: Sign-in launcher for local Neo4j graph and read-only MCP memory reader\n"
        f"export WARY_STATE_ROOT={q_state}\n"
        f"{q_shim} database start || exit $?\n"
        f"exec {q_shim} serve --transport http --host 127.0.0.1 --port 18090\n",
        encoding="utf-8",
    )
    launcher.chmod(0o755)
    esc_state_sd = str(resolved_state).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    esc_launcher_sd = str(launcher).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    unit_path.parent.mkdir(parents=True, exist_ok=True)
    unit_path.write_text(
        "[Unit]\nDescription=Wary Engine Neo4j and Read-Only MCP Reader\n\n"
        f'[Service]\nEnvironment="WARY_STATE_ROOT={esc_state_sd}"\n'
        f'ExecStart="{esc_launcher_sd}"\nRestart=on-failure\n\n'
        "[Install]\nWantedBy=default.target\n",
        encoding="utf-8",
    )
    activated = False
    action_required = None
    if systemctl:
        rl = subprocess.run([systemctl, "--user", "daemon-reload"], capture_output=True, text=True)
        en = subprocess.run([systemctl, "--user", "enable", "--now", "wary-services.service"], capture_output=True, text=True) if rl.returncode == 0 else rl
        activated = rl.returncode == 0 and en.returncode == 0
        if not activated:
            action_required = (
                "Wrote systemd user service, but `systemctl --user daemon-reload && systemctl --user enable --now wary-services.service` failed "
                f"({(en.stderr or en.stdout).strip()[:200]}). Run it from a user session with systemd --user active."
            )
    else:
        action_required = "Wrote systemd user service, but `systemctl` was not found on PATH; enable wary-services.service manually."
    out: dict[str, Any] = {"platform": "linux", "unit": str(unit_path), "enabled": activated, "unit_written": True}
    if action_required:
        out["action_required"] = action_required
    return out


def init_local_embeddings(state_root: Path, *, config_path: Path | None = None) -> dict[str, Any]:
    """Initialize Graphiti indexes and embedding-profile.json on a verified-empty local Neo4j database."""
    import asyncio
    from wary.extract import runtime_profile

    resolved_state = state_root.expanduser().resolve()
    assert_not_dev_runtime(resolved_state)
    if config_path is not None:
        cfg_path = config_path.expanduser().resolve()
        if not cfg_path.is_file():
            raise FileNotFoundError(f"Config file not found: {cfg_path}")
    else:
        default_cfg = resolved_state / "config/wary.yaml"
        cfg_path = default_cfg if default_cfg.is_file() else None

    prev_root = owner.ROOT
    prev_rp_root = runtime_profile.ROOT
    prev_env = dict(os.environ)
    env_file_override = (prev_env.get("WARY_ENV_FILE") or "").strip()
    no_dotenv = owner._no_dotenv()
    try:
        owner.ROOT = resolved_state
        runtime_profile.ROOT = resolved_state
        os.environ["WARY_STATE_ROOT"] = str(resolved_state)
        if not no_dotenv:
            from dotenv import dotenv_values

            def _pop_loaded_from(path: Path) -> None:
                try:
                    if not path.is_file():
                        return
                    loaded = dotenv_values(path)
                except OSError:
                    return
                for key, prev_val in loaded.items():
                    if key and key != "WARY_STATE_ROOT" and prev_val is not None and os.environ.get(key) == prev_val:
                        os.environ.pop(key, None)

            target_env = _target_env_file(resolved_state)
            override_path = Path(env_file_override).expanduser() if env_file_override else None
            try:
                using_override = bool(
                    override_path is not None
                    and override_path.resolve() == target_env.resolve()
                )
            except OSError:
                using_override = bool(override_path is not None and override_path == target_env)

            if not using_override:
                if override_path is not None:
                    _pop_loaded_from(override_path)
                    os.environ.pop("WARY_ENV_FILE", None)
                if resolved_state != prev_root.resolve():
                    _pop_loaded_from(prev_root.resolve() / ".env")
                for user_env in owner._user_env_paths():
                    _pop_loaded_from(user_env)

            if target_env.is_file():
                os.environ["WARY_ENV_FILE"] = str(target_env)
                for k, v in dotenv_values(target_env).items():
                    if k and k != "WARY_STATE_ROOT" and v is not None:
                        os.environ.setdefault(k, v)
                password = _resolve_neo4j_password(resolved_state)
            elif not using_override:
                os.environ.pop("WARY_ENV_FILE", None)
                # Resolve OS credential vault password before muting ambient .env fallback.
                password = _resolve_neo4j_password(resolved_state)
                os.environ["WARY_NO_DOTENV"] = "1"
            else:
                password = _resolve_neo4j_password(resolved_state)
        else:
            password = _resolve_neo4j_password(resolved_state)
        owner._CONFIG_CACHE = None
        return asyncio.run(
            runtime_profile.initialize_empty_local_embedding_registry(
                config_path=cfg_path,
                neo4j_password=password,
            )
        )
    finally:
        owner.ROOT = prev_root
        runtime_profile.ROOT = prev_rp_root
        for key in list(os.environ):
            if key not in prev_env:
                os.environ.pop(key, None)
        for key, val in prev_env.items():
            if os.environ.get(key) != val:
                os.environ[key] = val
        owner._CONFIG_CACHE = None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="wary database",
        description="Initialize, start, stop, and inspect Wary's loopback-only Neo4j Community 5 database.",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    p_st = sub.add_parser("status", help="Inspect Neo4j installation, port, and password readiness")
    p_st.add_argument("--state-root", type=Path, default=None)
    p_st.add_argument("--json", action="store_true")

    p_init = sub.add_parser("init", help="Configure loopback Neo4j Community and store password in OS keychain")
    p_init.add_argument("--home", type=Path, default=None, help="Neo4j Community 5.24+ directory")
    p_init.add_argument("--java-home", type=Path, default=None, help="Portable Java 21 JDK/JRE directory (optional; auto-discovers <state_root>/vendor/jdk*)")
    p_init.add_argument("--port", type=int, default=None, help=f"Loopback Bolt port (default: {DEFAULT_PORT})")
    p_init.add_argument("--state-root", type=Path, default=None)
    p_init.add_argument("--json", action="store_true")

    p_start = sub.add_parser("start", help="Initialize if needed and start managed loopback Neo4j")
    p_start.add_argument("--home", type=Path, default=None, help="Neo4j Community 5.24+ directory")
    p_start.add_argument("--java-home", type=Path, default=None, help="Portable Java 21 JDK/JRE directory (optional; auto-discovers <state_root>/vendor/jdk*)")
    p_start.add_argument("--port", type=int, default=None)
    p_start.add_argument("--wait", type=int, default=90, help="Seconds to wait for Bolt readiness (default: 90)")
    p_start.add_argument("--state-root", type=Path, default=None)
    p_start.add_argument("--json", action="store_true")

    p_stop = sub.add_parser("stop", help="Stop Wary's managed loopback Neo4j process")
    p_stop.add_argument("--state-root", type=Path, default=None)
    p_stop.add_argument("--json", action="store_true")

    p_auto = sub.add_parser("autostart", help="Register or remove OS sign-in startup for Neo4j + read-only MCP reader")
    p_auto.add_argument("--disable", action="store_true", help="Remove sign-in startup registration")
    p_auto.add_argument("--state-root", type=Path, default=None)
    p_auto.add_argument("--json", action="store_true")

    p_emb = sub.add_parser(
        "init-embeddings",
        help="Safely initialize Graphiti indexes and local embedding registry on a verified-empty Neo4j database",
    )
    p_emb.add_argument("--config", type=Path, default=None, help="Path to config/wary.yaml")
    p_emb.add_argument("--state-root", type=Path, default=None)
    p_emb.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    state_root = (args.state_root or default_state_root()).expanduser().resolve()
    try:
        if args.action == "status":
            result = database_status(state_root)
        elif args.action == "init":
            result = init_database(state_root, neo4j_home=args.home, java_home=args.java_home, port=args.port)
        elif args.action == "start":
            result = start_database(
                state_root,
                neo4j_home=args.home,
                java_home=args.java_home,
                port=args.port,
                wait_seconds=args.wait,
            )
        elif args.action == "stop":
            result = stop_database(state_root)
        elif args.action == "init-embeddings":
            result = init_local_embeddings(state_root, config_path=args.config)
        else:
            result = configure_autostart(state_root, disable=args.disable)
    except (ValueError, RuntimeError, OSError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"status": "error", "error": str(exc)}, indent=2))
        else:
            print(f"wary database error: {exc}", file=sys.stderr)
        return 1

    autostart_failed = args.action == "autostart" and not args.disable and result.get("enabled") is False
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        status_label = "action_required" if autostart_failed else result.get("status", "ok")
        detail = result.get("uri", result.get("state_root", result.get("unit", "")))
        print(f"wary database {args.action}: {status_label}" + (f" ({detail})" if detail else ""))
        if result.get("action_required"):
            print(f"  action_required: {result['action_required']}", file=sys.stderr)
        if result.get("password_storage") == "dotenv_fallback":
            print("  note: OS credential vault unavailable; NEO4J_PASSWORD saved to .env fallback.", file=sys.stderr)
    return 1 if autostart_failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
