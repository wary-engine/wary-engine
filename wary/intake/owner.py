"""Owner identity and non-secret configuration seam for Wary Engine.

Reads non-secret settings (such as owner display name, role, slug, and aliases)
from environment overrides and an optional YAML config file, falling back to
neutral defaults (`User` / `user`). Checks `WARY_*` environment variables and
`wary.yaml` configuration paths cleanly.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import sys
from typing import Iterable, Iterator
from urllib.parse import urlsplit


def _platform_user_state_root() -> Path:
    """Canonical per-user Wary state root across Windows, macOS, and Linux."""
    user_home = Path.home().expanduser()
    if sys.platform == 'win32':
        local_app = (os.environ.get('LOCALAPPDATA') or '').strip()
        base = Path(local_app) if local_app else user_home.joinpath('AppData', 'Local')
        return (base / 'Wary').resolve()
    if sys.platform == 'darwin':
        return user_home.joinpath('Library', 'Application Support', 'Wary').resolve()
    xdg = (os.environ.get('XDG_DATA_HOME') or '').strip()
    base = Path(xdg) if xdg else user_home.joinpath('.local', 'share')
    return (base / 'wary').resolve()


def _is_installed_package(module_file: Path | None = None) -> bool:
    here = Path(module_file or __file__).resolve()
    return (
        len(here.parents) >= 3
        and here.parent.name == 'intake'
        and here.parents[1].name == 'wary'
        and here.parents[2].name in ('site-packages', 'dist-packages')
    )


def _code_root(module_file: Path | None = None) -> Path:
    here = Path(module_file or __file__).resolve()
    # Canonical `wary/intake/owner.py` layout (depth 2 inside package root).
    if len(here.parents) >= 3 and here.parent.name == 'intake' and here.parents[1].name == 'wary':
        candidate = here.parents[2]
        if candidate.name in ('site-packages', 'dist-packages'):
            return Path.cwd().resolve()
        return candidate
    return here.parents[1]


def _default_root(module_file: Path | None = None) -> Path:
    explicit = (os.environ.get('WARY_STATE_ROOT') or '').strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    here = Path(module_file or __file__).resolve()
    if _is_installed_package(here):
        venv_candidates: list[Path] = []
        for ancestor in here.parents:
            if ancestor.name in ('.venv', 'venv'):
                venv_candidates.append(ancestor.parent)
                break
        if module_file is None:
            prefix = Path(sys.prefix).resolve()
            if prefix.name in ('.venv', 'venv') and prefix.parent not in venv_candidates:
                venv_candidates.append(prefix.parent)
        for parent in venv_candidates:
            if (parent / 'config/wary.yaml').is_file() or (parent / 'data/screen.txt').is_file():
                return parent
        return _platform_user_state_root()
    return _code_root(here)


CODE_ROOT = _code_root()
ROOT = _default_root()

DEFAULT_OWNER_NAME = 'User'
DEFAULT_OWNER_ROLE = 'user'
DEFAULT_OWNER_SLUG = 'user'
DEFAULT_GROUP = 'wary-memory'
DEFAULT_LOCAL_LLM_URL = 'http://127.0.0.1:18082'
DEFAULT_LOCAL_LLM_MODEL = 'local-model'
DEFAULT_LOCAL_EMBEDDING_URL = 'http://127.0.0.1:18081/v1'
DEFAULT_LOCAL_API_KEY = 'local-loopback'
DEFAULT_API_MODEL = 'gpt-6.1-terra'
DEFAULT_MCP_URL = 'http://127.0.0.1:18090/mcp/'
DEFAULT_NEO4J_URI = 'bolt://127.0.0.1:7687'
DEFAULT_NEO4J_USER = 'neo4j'
DEFAULT_NEO4J_DATABASE = 'neo4j'
DEFAULT_OWNER_ROLES = frozenset({'user'})
DEFAULT_OWNER_SLUGS = frozenset({'user'})

_VAR_PATTERN = re.compile(r'\$\{([A-Za-z_][A-Za-z0-9_]*)(?::([^}]*))?\}')
_CONFIG_CACHE: tuple[tuple[str | None, int | None, int | None], dict] | None = None


def env_prefixes() -> tuple[str, ...]:
    """Return the active environment variable prefix (`('WARY_',)`)."""
    return ('WARY_',)


def env(suffix: str, default: str | None = None) -> str | None:
    """Read `WARY_<SUFFIX>`, returning stripped non-empty text."""
    clean = suffix[5:] if suffix.startswith('WARY_') else suffix
    val = os.environ.get(f'WARY_{clean}')
    if val is not None:
        stripped = val.strip()
        if stripped:
            return stripped
    return default


def _load_dotenv_fallback(path: Path, allowed_keys: frozenset[str] | None = None) -> None:
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        if line.startswith('export '):
            line = line[7:].strip()
        key, val = line.split('=', 1)
        key = key.strip()
        if not key or key in os.environ:
            continue
        if allowed_keys is not None and key not in allowed_keys:
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        os.environ.setdefault(key, val)


def _no_dotenv() -> bool:
    return (os.environ.get('WARY_NO_DOTENV') or '').strip().lower() in ('1', 'true', 'yes', 'on')


def _guard_third_party_dotenv() -> None:
    """Keep third-party bare load_dotenv() (e.g. graphiti_core) from walking parent dirs under WARY_NO_DOTENV=1."""
    if not _no_dotenv():
        return
    try:
        import dotenv
    except ImportError:
        return
    orig = getattr(dotenv, 'load_dotenv', None)
    if orig is None or getattr(orig, '_wary_guarded', False):
        return

    def _guarded_load_dotenv(dotenv_path=None, *args, **kwargs):
        if dotenv_path is None and _no_dotenv():
            return False
        return orig(dotenv_path=dotenv_path, *args, **kwargs)

    _guarded_load_dotenv._wary_guarded = True  # type: ignore[attr-defined]
    dotenv.load_dotenv = _guarded_load_dotenv


def _user_env_paths() -> tuple[Path, ...]:
    try:
        home = Path.home()
    except RuntimeError:
        return ()
    if os.name == 'nt' and os.environ.get('APPDATA'):
        appdata = Path(os.environ['APPDATA'])
        return (
            appdata / 'wary/wary.env',
            home / '.config/wary/wary.env',
        )
    return (
        home / '.config/wary/wary.env',
    )


def _is_readable_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def load_env_defaults() -> None:
    """Load optional `.env` defaults without overwriting process environment variables."""
    global ROOT
    if _no_dotenv():
        _guard_third_party_dotenv()
        return
    old_root = ROOT
    seen: set[Path] = set()
    candidates: tuple[Path, ...] = (old_root / '.env', CODE_ROOT / '.env')
    explicit = env('ENV_FILE')
    if explicit:
        path = Path(explicit)
        if not path.is_file():
            raise FileNotFoundError(f'Explicit Wary environment file does not exist: {path}')
        candidates = (path,)
    elif not any(_is_readable_file(candidate) for candidate in candidates):
        user_env = next((candidate for candidate in _user_env_paths() if _is_readable_file(candidate)), None)
        if user_env is not None:
            candidates = (user_env,)

    def _apply_dotenv(candidate: Path) -> None:
        try:
            resolved = candidate.resolve()
        except OSError:
            resolved = candidate
        if resolved in seen or not _is_readable_file(candidate):
            return
        seen.add(resolved)
        try:
            from dotenv import load_dotenv
            load_dotenv(candidate, override=False)
        except ImportError:
            _load_dotenv_fallback(candidate)
        except OSError:
            return

    for candidate in candidates:
        _apply_dotenv(candidate)
    if not explicit:
        explicit_state = (os.environ.get('WARY_STATE_ROOT') or '').strip()
        if explicit_state:
            new_root = Path(explicit_state).expanduser().resolve()
            if new_root != old_root:
                ROOT = new_root
                _apply_dotenv(new_root / '.env')


load_env_defaults()
ROOT = _default_root()

_CRED_TYPE_GENERIC = 1
_CRED_PERSIST_LOCAL_MACHINE = 2
_ERROR_NOT_FOUND = 1168
_WIN_CRED_API = None


def _no_keychain() -> bool:
    return (os.environ.get('WARY_NO_KEYCHAIN') or '').strip().lower() in ('1', 'true', 'yes', 'on')


def _win_cred_api():
    """Lazily bind Win32 advapi32 credential functions without touching the OS vault at import time."""
    global _WIN_CRED_API
    if _WIN_CRED_API is not None:
        return _WIN_CRED_API
    import ctypes
    from ctypes import wintypes

    class _CREDENTIALW(ctypes.Structure):
        _fields_ = [
            ('Flags', wintypes.DWORD),
            ('Type', wintypes.DWORD),
            ('TargetName', wintypes.LPWSTR),
            ('Comment', wintypes.LPWSTR),
            ('LastWritten', wintypes.FILETIME),
            ('CredentialBlobSize', wintypes.DWORD),
            ('CredentialBlob', ctypes.c_void_p),
            ('Persist', wintypes.DWORD),
            ('AttributeCount', wintypes.DWORD),
            ('Attributes', ctypes.c_void_p),
            ('TargetAlias', wintypes.LPWSTR),
            ('UserName', wintypes.LPWSTR),
        ]

    advapi32 = ctypes.WinDLL('advapi32', use_last_error=True)
    advapi32.CredReadW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(_CREDENTIALW)),
    ]
    advapi32.CredReadW.restype = wintypes.BOOL
    advapi32.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIALW), wintypes.DWORD]
    advapi32.CredWriteW.restype = wintypes.BOOL
    advapi32.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    advapi32.CredDeleteW.restype = wintypes.BOOL
    advapi32.CredFree.argtypes = [ctypes.c_void_p]
    advapi32.CredFree.restype = None
    _WIN_CRED_API = (advapi32, _CREDENTIALW)
    return _WIN_CRED_API


def _decode_windows_blob(raw: bytes) -> str | None:
    if not raw:
        return None
    if len(raw) % 2 == 0:
        try:
            text = raw.decode('utf-16-le').lstrip('\ufeff').rstrip('\x00').strip()
            return text or None
        except UnicodeDecodeError:
            pass
    try:
        text = raw.decode('utf-8').rstrip('\x00').strip()
        return text or None
    except UnicodeDecodeError:
        return None


def _read_windows_credential(target: str) -> str | None:
    import ctypes

    advapi32, cred_cls = _win_cred_api()
    ptr = ctypes.POINTER(cred_cls)()
    if not advapi32.CredReadW(target, _CRED_TYPE_GENERIC, 0, ctypes.byref(ptr)):
        return None
    try:
        cred = ptr.contents
        size = int(cred.CredentialBlobSize or 0)
        if size <= 0 or not cred.CredentialBlob:
            return None
        raw = ctypes.string_at(cred.CredentialBlob, size)
    finally:
        advapi32.CredFree(ctypes.cast(ptr, ctypes.c_void_p))
    return _decode_windows_blob(raw)


def _write_windows_credential(target: str, value: str, *, username: str = 'wary') -> None:
    import ctypes

    advapi32, cred_cls = _win_cred_api()
    blob = value.encode('utf-16-le')
    buf = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
    cred = cred_cls()
    cred.Type = _CRED_TYPE_GENERIC
    cred.TargetName = target
    cred.CredentialBlobSize = len(blob)
    cred.CredentialBlob = ctypes.addressof(buf)
    cred.Persist = _CRED_PERSIST_LOCAL_MACHINE
    cred.UserName = str(username or 'wary')
    if not advapi32.CredWriteW(ctypes.byref(cred), 0):
        err = ctypes.get_last_error()
        raise OSError(err, f'Windows Credential Manager write failed for {target!r} (winerror={err})')


def _delete_windows_credential(target: str) -> bool:
    import ctypes

    advapi32, _ = _win_cred_api()
    if advapi32.CredDeleteW(target, _CRED_TYPE_GENERIC, 0):
        return True
    err = ctypes.get_last_error()
    if err == _ERROR_NOT_FOUND:
        return False
    raise OSError(err, f'Windows Credential Manager delete failed for {target!r} (winerror={err})')


def _read_keyring_secret(service: str, name: str) -> str | None:
    import importlib.util

    if importlib.util.find_spec('keyring') is None:
        return None
    try:
        import keyring
        val = keyring.get_password(service, name)
    except Exception:
        return None
    return val.strip() if isinstance(val, str) and val.strip() else None


_MACOS_KEYCHAIN_TOKEN_RE = re.compile(r'^[A-Za-z0-9._:@/+][A-Za-z0-9._:@/+-]{0,127}$')
_MACOS_SECURITY_HEX_RE = re.compile(r'^password:\s*0x([0-9A-Fa-f]+)(?:\s|$)')
_MACOS_SECURITY_QUOTED_RE = re.compile(r'^password:\s*"(.*)"$')


def _valid_macos_keychain_token(text: str) -> bool:
    return bool(_MACOS_KEYCHAIN_TOKEN_RE.fullmatch(text or ''))


def _parse_macos_security_password(output: str) -> str | None:
    for raw_line in (output or '').splitlines():
        line = raw_line.strip()
        if not line.startswith('password:'):
            continue
        m_hex = _MACOS_SECURITY_HEX_RE.match(line)
        if m_hex:
            try:
                val = bytes.fromhex(m_hex.group(1)).decode('utf-8').strip()
            except (ValueError, UnicodeDecodeError):
                return None
            return val or None
        m_quoted = _MACOS_SECURITY_QUOTED_RE.match(line)
        if m_quoted:
            val = m_quoted.group(1).strip()
            return val or None
    return None


def _read_macos_keychain(service: str, name: str) -> str | None:
    import subprocess

    security_bin = '/usr/bin/security'
    if not Path(security_bin).is_file():
        return None
    if not (_valid_macos_keychain_token(service) and _valid_macos_keychain_token(name)):
        return None
    try:
        proc = subprocess.run(
            [security_bin, 'find-generic-password', '-s', service, '-a', name, '-g'],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return _parse_macos_security_password(proc.stderr or '')


def _write_macos_keychain(service: str, name: str, value: str) -> None:
    import subprocess

    security_bin = '/usr/bin/security'
    if not Path(security_bin).is_file():
        raise RuntimeError('macOS /usr/bin/security binary not found for Keychain storage')
    if not (_valid_macos_keychain_token(service) and _valid_macos_keychain_token(name)):
        raise ValueError(f'Unsupported macOS Keychain identifier: {service!r}:{name!r}')
    # Pipe via `security -i` using hex `-X` so the secret never appears in process argv or quotes.
    script = f'add-generic-password -U -s {service} -a {name} -X {value.encode("utf-8").hex()}\n'
    try:
        proc = subprocess.run(
            [security_bin, '-i'],
            input=script,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise OSError(f'macOS Keychain write failed for {service}:{name} ({type(exc).__name__})') from None
    # `security -i` prints subcommand errors to stderr while still exiting 0 on EOF; check both and verify readback.
    if proc.returncode != 0 or (proc.stderr or '').strip():
        raise OSError(f'macOS Keychain write failed for {service}:{name} (exit={proc.returncode})')
    if _read_macos_keychain(service, name) != value.strip():
        raise OSError(f'macOS Keychain write verification failed for {service}:{name}')


def _delete_macos_keychain(service: str, name: str) -> bool:
    import subprocess

    security_bin = '/usr/bin/security'
    if not Path(security_bin).is_file():
        raise RuntimeError('macOS /usr/bin/security binary not found for Keychain deletion')
    if not (_valid_macos_keychain_token(service) and _valid_macos_keychain_token(name)):
        raise ValueError(f'Unsupported macOS Keychain identifier: {service!r}:{name!r}')
    try:
        proc = subprocess.run(
            [security_bin, 'delete-generic-password', '-s', service, '-a', name],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise OSError(f'macOS Keychain delete failed for {service}:{name} ({type(exc).__name__})') from None
    if proc.returncode == 0:
        return True
    if proc.returncode == 44:  # errSecItemNotFound
        return False
    raise OSError(f'macOS Keychain delete failed for {service}:{name} (exit={proc.returncode})')


def _secret_target(name: str, service: str | None = None) -> tuple[str, str, str]:
    clean = str(name or '').strip()
    prefix = (service or env('KEYCHAIN_SERVICE') or 'wary').strip() or 'wary'
    return prefix, clean, f'{prefix}:{clean}'


def vault_secret(name: str, *, service: str | None = None) -> str | None:
    """Resolve a secret strictly from the host OS credential vault (never `os.environ` or `.env`)."""
    prefix, clean, target = _secret_target(name, service)
    if not clean or _no_keychain():
        return None
    if sys.platform == 'win32':
        return _read_windows_credential(target)
    found = _read_keyring_secret(prefix, clean)
    if found is not None:
        return found
    if sys.platform == 'darwin':
        return _read_macos_keychain(prefix, clean)
    return None


def secret(name: str, *, service: str | None = None) -> str | None:
    """Resolve a secret lazily: explicit process env (or loaded `.env`) -> OS credential vault."""
    _, clean, _ = _secret_target(name, service)
    if not clean:
        return None
    val = (os.environ.get(clean) or '').strip()
    if val:
        return val
    if _no_dotenv() or _no_keychain():
        return None
    return vault_secret(clean, service=service)


def store_secret(name: str, value: str, *, username: str = 'wary', service: str | None = None) -> str:
    """Store a secret in the host OS credential vault and return its target name."""
    prefix, clean, target = _secret_target(name, service)
    if not clean:
        raise ValueError('Secret name must be non-empty')
    if not isinstance(value, str) or not value.strip():
        raise ValueError('Secret value must be a non-empty string')
    if sys.platform == 'win32':
        _write_windows_credential(target, value, username=username)
        return target
    import importlib.util
    if importlib.util.find_spec('keyring') is not None:
        try:
            import keyring
            keyring.set_password(prefix, clean, value)
            return target
        except Exception as exc:
            if sys.platform != 'darwin':
                raise OSError(f'OS keychain write failed for {target!r} ({type(exc).__name__})') from None
    if sys.platform == 'darwin':
        _write_macos_keychain(prefix, clean, value)
        return target
    raise RuntimeError('OS keychain storage requires Windows Credential Manager, macOS Keychain, or the optional keyring package')


def delete_secret(name: str, *, service: str | None = None) -> bool:
    """Remove a secret from the host OS credential vault; return False when already absent."""
    prefix, clean, target = _secret_target(name, service)
    if not clean:
        raise ValueError('Secret name must be non-empty')
    if sys.platform == 'win32':
        return _delete_windows_credential(target)
    import importlib.util
    if importlib.util.find_spec('keyring') is not None:
        try:
            import keyring
            keyring.delete_password(prefix, clean)
            return True
        except Exception as exc:
            if type(exc).__name__ == 'PasswordDeleteError':
                return False
            if sys.platform != 'darwin':
                raise OSError(f'OS keychain delete failed for {target!r} ({type(exc).__name__})') from None
    if sys.platform == 'darwin':
        return _delete_macos_keychain(prefix, clean)
    raise RuntimeError('OS keychain deletion requires Windows Credential Manager, macOS Keychain, or the optional keyring package')


def schema_prefix() -> str:
    """Return the validated Neo4j property/contract schema prefix (default: `'wary'`).

    Always interpolates exact indexed property names into Cypher — never uses Cypher `coalesce()`.
    """
    raw = (env('SCHEMA_PREFIX') or 'wary').strip().lower()
    if not re.fullmatch(r'[a-z][a-z0-9]{1,15}', raw):
        raise ValueError(f'Invalid WARY_SCHEMA_PREFIX: {raw!r}')
    return raw


SCHEMA_PREFIX = schema_prefix()
PROP_PREFIX = f'{SCHEMA_PREFIX}_'
CONTRACT_PREFIX = f'{SCHEMA_PREFIX}-'
EP_PREFIX = f'{SCHEMA_PREFIX}2:'
DEV_PREFIX = f'{SCHEMA_PREFIX}-dev-'


def prop(name: str) -> str:
    """Return an exact indexed Neo4j property name under the active schema prefix."""
    return f'{SCHEMA_PREFIX}_{name}'


def contract(name: str) -> str:
    """Return an exact contract identifier under the active schema prefix."""
    return f'{SCHEMA_PREFIX}-{name}'


_SCHEMA_TOKEN_RE = re.compile(
    r'(?:\b|(?<=%27))wary(_[a-z0-9_]*|'
    r'-(?:record(?:-[a-z0-9]+)?|facet|observation|resonance|dev-[A-Za-z0-9_-]*|dev-|project(?:-[a-z0-9_-]+)?|'
    r'link|email(?:-[a-z0-9_-]+)?|philosophy|world|artifact|concept-correspondence(?:-[a-z0-9_-]+)?|'
    r'assertion-correspondence(?:-[a-z0-9_-]+)?|same-claim(?:-[a-z0-9_-]+)?|person(?:-[a-z0-9_-]+)?|'
    r'entity-binding|assistant-family|conversation|backup(?:-[a-z0-9_-]+)?|mem(?:-[a-z0-9_-]+)?|'
    r'extractor|copies|scratch-copy(?:-[a-z0-9_-]+)?|rerank-passage)|'
    r'2:)'
)


def schema_text(text: str) -> str:
    """Adapt a canonical `wary_*` / `wary-*` / `wary2:` Cypher or schema string to active SCHEMA_PREFIX."""
    if SCHEMA_PREFIX == 'wary':
        return text
    return _SCHEMA_TOKEN_RE.sub(lambda m: f'{SCHEMA_PREFIX}{m.group(1)}', text)


def schema_dict(mapping=None, /, **kwargs) -> dict:
    """Return a dict with leading `wary_` keys adapted to active SCHEMA_PREFIX."""
    out = {}
    if mapping:
        for k, v in dict(mapping).items():
            out[schema_text(k) if isinstance(k, str) else k] = v
    for k, v in kwargs.items():
        out[schema_text(k)] = v
    return out


def _user_config_paths() -> tuple[Path, ...]:
    try:
        home = Path.home()
    except RuntimeError:
        return ()  # An isolated process can still use an explicit or installed config.
    if os.name == 'nt' and os.environ.get('APPDATA'):
        appdata = Path(os.environ['APPDATA'])
        return (
            appdata / 'wary/config.yaml',
            home / '.config/wary/config.yaml',
        )
    return (
        home / '.config/wary/config.yaml',
    )


def _existing_config_paths(candidates: Iterable[Path]) -> Iterator[Path]:
    for candidate in candidates:
        try:
            if candidate.is_file():
                yield candidate
        except OSError:
            continue


def _readable_config_path(candidates: Iterable[Path]) -> Path | None:
    for candidate in candidates:
        try:
            with candidate.open('rb'):
                return candidate
        except OSError:
            continue
    return None


def _user_config_path() -> Path | None:
    return _readable_config_path(_existing_config_paths(_user_config_paths()))


def _config_candidates(root: Path | None = None, *, honor_explicit: bool = False) -> tuple[bool, Iterable[Path]]:
    if root is not None and not honor_explicit:
        return False, _existing_config_paths((
            root / 'config/wary.yaml',
            root / 'config/wary.yaml.example',
        ))
    explicit = env('CONFIG') or os.environ.get('CONFIG_PATH')
    if explicit:
        candidate = Path(explicit)
        if not candidate.is_file():
            raise FileNotFoundError(f'Explicit Wary configuration does not exist: {candidate}')
        return True, (candidate.resolve(),)
    base = ROOT if root is None else root
    candidates = (
        base / 'config/wary.yaml',
        *_user_config_paths(),
        CODE_ROOT / 'config/wary.yaml',
        base / 'config/wary.yaml.example',
        CODE_ROOT / 'config/wary.yaml.example',
        Path(__file__).resolve().parents[1] / 'config/wary.yaml.example',
    )
    return False, _existing_config_paths(candidates)


def config_path() -> Path | None:
    """Resolve the active non-secret config YAML file, if one exists."""
    explicit, candidates = _config_candidates()
    if explicit:
        candidate = next(iter(candidates))
        with candidate.open('rb'):
            return candidate
    return _readable_config_path(candidates)


def _strip_comment(line: str) -> str:
    quote = None
    escaped = False
    for index, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if quote == '"' and ch == '\\':
            escaped = True
            continue
        if ch in ('"', "'"):
            if quote is None:
                quote = ch
            elif quote == ch:
                quote = None
        elif ch == '#' and quote is None:
            return line[:index]
    return line


def _scalar(raw: str):
    value = raw.strip()
    if not value or value in ('null', 'Null', 'NULL', '~'):
        return None
    if value[0] in ('"', "'") and (len(value) < 2 or value[-1] != value[0]):
        raise ValueError('unterminated quoted scalar')
    if value.startswith('[') and not value.endswith(']'):
        raise ValueError('unterminated list')
    if value.startswith('{'):
        try:
            return json.loads(value)
        except ValueError:
            raise ValueError('invalid or unsupported inline mapping (install PyYAML for full YAML syntax)') from None
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        value = value[1:-1]
    elif value.startswith('[') and value.endswith(']'):
        inner = value[1:-1].strip()
        if not inner:
            return []
        return [_scalar(part) for part in inner.split(',')]
    elif value in ('true', 'True'):
        return True
    elif value in ('false', 'False'):
        return False
    elif re.fullmatch(r'-?(?:0|[1-9][0-9]*)', value):
        return int(value)
    return value


def _expand_vars(value):
    """Recursively expand `${VAR}` and `${VAR:default}` templates against `os.environ`."""
    if isinstance(value, str):
        def expand(match: re.Match[str]) -> str:
            name, default = match.group(1), match.group(2)
            if name in os.environ:
                return os.environ[name]
            return '' if default is None else default

        return _VAR_PATTERN.sub(expand, value)
    if isinstance(value, dict):
        return {k: _expand_vars(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_vars(v) for v in value]
    return value


def _parse_simple_yaml(text: str) -> dict:
    """Minimal stdlib YAML mapping/list parser for `-I` isolated environments without PyYAML."""
    root: dict = {}
    child_indents = {}
    stack: list[tuple[int, dict | list | None, dict | None, str | None]] = [(-1, root, None, None)]
    for line_number, raw_line in enumerate(text.splitlines(), 1):
        cleaned = _strip_comment(raw_line).rstrip()
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(' '))
        stripped = cleaned.lstrip(' ')
        is_list_item = stripped.startswith('- ')
        while len(stack) > 1 and (indent < stack[-1][0] or (indent == stack[-1][0] and not is_list_item)):
            stack.pop()
        top_indent, container, parent_dict, parent_key = stack[-1]
        if container is None and parent_dict is not None and parent_key is not None:
            container = [] if is_list_item else {}
            parent_dict[parent_key] = container
            stack[-1] = (top_indent, container, None, None)
        if stripped.startswith('\t') or indent != child_indents.setdefault(id(container), indent):
            raise ValueError(f'unexpected indentation on line {line_number}')
        if is_list_item:
            if not isinstance(container, list):
                raise ValueError(f'unexpected list item on line {line_number}')
            container.append(_scalar(stripped[2:]))
            continue
        separator = _mapping_separator(stripped)
        if separator is None or not isinstance(container, dict):
            raise ValueError(f'expected a mapping on line {line_number}')
        key, rest = stripped[:separator], stripped[separator + 1:]
        key = key.strip().strip('"\'')
        if not key:
            raise ValueError(f'empty setting on line {line_number}')
        rest = rest.strip()
        if not rest:
            container[key] = {}
            stack.append((indent, None, container, key))
        else:
            container[key] = _scalar(rest)
    return root


def _mapping_separator(text: str) -> int | None:
    quote = None
    escaped = False
    for pos, ch in enumerate(text):
        if escaped:
            escaped = False
        elif quote == '"' and ch == '\\':
            escaped = True
        elif ch in ('"', "'"):
            if quote is None:
                quote = ch
            elif quote == ch:
                quote = None
        elif ch == ':' and quote is None and (pos + 1 == len(text) or text[pos + 1].isspace()):
            return pos
    return None


def load_config(*, root: Path | None = None, honor_explicit: bool = False) -> dict:
    """Load non-secret YAML configuration, caching on path and stat metadata."""
    global _CONFIG_CACHE
    explicit, candidates = _config_candidates(root, honor_explicit=honor_explicit)
    for path in candidates:
        try:
            stat = path.stat()
            stamp = (str(path), stat.st_mtime_ns, stat.st_size)
            if _CONFIG_CACHE is not None and _CONFIG_CACHE[0] == stamp:
                with path.open('rb'):
                    return _expand_vars(_CONFIG_CACHE[1])
            text = path.read_text(encoding='utf-8')
            break
        except OSError:
            if explicit:
                raise
    else:
        return {}
    try:
        import yaml
    except ImportError:
        try:
            data = _parse_simple_yaml(text)
        except ValueError as exc:
            raise ValueError(f'Invalid YAML configuration in {path}: {exc}') from None
    else:
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            mark = getattr(exc, 'problem_mark', None)
            where = f' at line {mark.line + 1}, column {mark.column + 1}' if mark else ''
            raise ValueError(f'Invalid YAML configuration in {path}{where}') from None
        if data is None and not any(_strip_comment(line).strip() for line in text.splitlines()):
            data = {}
        if not isinstance(data, dict):
            raise ValueError(f'Expected a YAML settings mapping in {path}')
    for section in ('owner', 'server', 'graphiti', 'llm', 'embedder', 'database'):
        if data.get(section) is not None and not isinstance(data[section], dict):
            raise ValueError(f'Expected {section} to be a YAML settings mapping in {path}')
    _CONFIG_CACHE = (stamp, data)
    return _expand_vars(data)


def _owner_section(*, root: Path | None = None, honor_explicit: bool = False) -> dict:
    section = load_config(root=root, honor_explicit=honor_explicit).get('owner')
    return section if isinstance(section, dict) else {}


def _clean_text(value) -> str:
    return ' '.join(str(value or '').split()).strip()


def owner_name(*, root: Path | None = None, honor_explicit: bool = False) -> str:
    env_val = _clean_text(env('OWNER_NAME'))
    if env_val:
        return env_val
    cfg_val = _clean_text(_owner_section(root=root, honor_explicit=honor_explicit).get('name'))
    return cfg_val or DEFAULT_OWNER_NAME


def owner_role(*, root: Path | None = None, honor_explicit: bool = False) -> str:
    env_val = _clean_text(env('OWNER_ROLE'))
    if env_val:
        return env_val
    cfg_val = _clean_text(_owner_section(root=root, honor_explicit=honor_explicit).get('role'))
    return cfg_val or DEFAULT_OWNER_ROLE


def owner_slug(*, root: Path | None = None, honor_explicit: bool = False) -> str:
    env_val = _clean_text(env('OWNER_SLUG'))
    raw = env_val or _clean_text(_owner_section(root=root, honor_explicit=honor_explicit).get('slug')) or DEFAULT_OWNER_SLUG
    sanitized = re.sub(r'[^a-z0-9_-]+', '-', raw.lower()).strip('-')
    return sanitized or DEFAULT_OWNER_SLUG


def _normalize_alias(value: str | None) -> str:
    return ' '.join(re.sub(r'\([^)]*\)', ' ', str(value or '')).split()).strip(' ,;').lower()


def owner_aliases() -> tuple[str, ...]:
    base = [
        'user',
        _normalize_alias(owner_name()),
        _normalize_alias(owner_role()),
        _normalize_alias(owner_slug()),
    ]
    raw_env = env('OWNER_ALIASES')
    extra: list[str] = []
    if raw_env is not None:
        extra = [_normalize_alias(item) for item in re.split(r'[;,]', raw_env)]
    else:
        cfg_aliases = _owner_section().get('aliases')
        if isinstance(cfg_aliases, (list, tuple)):
            extra = [_normalize_alias(item) for item in cfg_aliases]
        elif isinstance(cfg_aliases, str):
            extra = [_normalize_alias(item) for item in cfg_aliases.split(',')]
    return tuple(dict.fromkeys(alias for alias in (*base, *extra) if alias))


def is_configured_owner(value: object, *, root: Path | None = None, honor_explicit: bool = False) -> bool:
    """Write authorization matches only this installation's configured identity."""
    return isinstance(value, str) and value.strip().casefold() in {
        owner_name(root=root, honor_explicit=honor_explicit).casefold(),
        owner_slug(root=root, honor_explicit=honor_explicit).casefold(),
        owner_role(root=root, honor_explicit=honor_explicit).casefold(),
    }


def owner_legacy_roles() -> frozenset[str]:
    """Optional additional owner role identifiers accepted on historical read paths."""
    raw_env = env('OWNER_LEGACY_ROLES')
    items: list[str] = []
    if raw_env is not None:
        items = [item.strip().lower() for item in re.split(r'[;,]', raw_env) if item.strip()]
    else:
        cfg_val = _owner_section().get('legacy_roles')
        if isinstance(cfg_val, (list, tuple)):
            items = [str(item).strip().lower() for item in cfg_val if str(item).strip()]
        elif isinstance(cfg_val, str):
            items = [item.strip().lower() for item in re.split(r'[;,]', cfg_val) if item.strip()]
    return frozenset(items)


def is_owner_role(role: str | None) -> bool:
    if not isinstance(role, str):
        return False
    norm = role.strip().lower()
    return norm in DEFAULT_OWNER_ROLES or norm == owner_role().lower() or norm in owner_legacy_roles()


def display_name_for_role(role: str | None) -> str:
    """Display name for a stored actor/decider role, mapping recognized owner roles to owner_name()."""
    if is_owner_role(role):
        return owner_name()
    return str(role).strip() if role else owner_name()


def is_owner_name(name: str | None) -> bool:
    if not isinstance(name, str):
        return False
    norm = _normalize_alias(name)
    return bool(norm) and norm in owner_aliases()


def is_owner_prefix(line: str) -> bool:
    if not isinstance(line, str):
        return False
    lowered = line.lower()
    prefixes = tuple(f'{p.lower()}:' for p in dict.fromkeys((owner_name(), 'User', *owner_aliases())) if p)
    return lowered.startswith(prefixes)


def owner_names_pattern() -> str:
    """Regex alternation of recognized owner display names (escaped, longest first)."""
    names = [n for n in dict.fromkeys((owner_name(), 'User', *owner_aliases())) if n]
    names.sort(key=len, reverse=True)
    return '|'.join(re.escape(n) for n in names)


def assistant_aliases() -> dict[str, tuple[str, str]]:
    """Optional extra assistant alias -> (canonical_name, family) mapping from env or owner config."""
    out: dict[str, tuple[str, str]] = {}
    sources: list[dict] = []
    cfg_raw = _owner_section().get('assistant_aliases')
    if isinstance(cfg_raw, dict):
        sources.append(cfg_raw)
    env_raw = env('ASSISTANT_ALIASES')
    if env_raw:
        try:
            parsed = json.loads(env_raw)
        except ValueError as exc:
            raise ValueError('WARY_ASSISTANT_ALIASES must be a JSON object') from exc
        if not isinstance(parsed, dict):
            raise ValueError('WARY_ASSISTANT_ALIASES must be a JSON object')
        sources.append(parsed)
    for raw in sources:
        for key, val in raw.items():
            k = _clean_text(key).lower()
            if not k:
                continue
            if isinstance(val, (list, tuple)) and len(val) >= 2:
                canon, family = _clean_text(val[0]), _clean_text(val[1])
            elif isinstance(val, dict):
                canon = _clean_text(val.get('canonical') or val.get('name'))
                family = _clean_text(val.get('family'))
            elif isinstance(val, str):
                parts = [p.strip() for p in re.split(r'\s*(?:->|:|\|)\s*', val, maxsplit=1)]
                canon = _clean_text(parts[0])
                family = _clean_text(parts[1]) if len(parts) > 1 and parts[1] else canon
            else:
                canon, family = '', ''
            if canon and family:
                out[k] = (canon, family)
    return out


OWNER_NAME = owner_name()
OWNER_ROLE = owner_role()
OWNER_SLUG = owner_slug()
OWNER_ALIASES = owner_aliases()


def relabel_dialogue(rows: list[dict]) -> list[dict]:
    """Label the submitting person without changing native identity or evidence."""
    name = owner_name()
    return [dict(row, speaker=name) if row.get('role') == 'user' else dict(row)
            for row in rows]


def configured_group(config: dict | None = None, *, profile: str | None = None) -> str | None:
    """Resolve a group explicitly configured in the environment or YAML."""
    load_env_defaults()
    config = load_config() if config is None else config
    local_active = (profile or default_profile(config)) == 'local'
    candidates = (
        (env('GROUP_ID'), env('LOCAL_GROUP'), _clean_text(os.environ.get('GRAPHITI_GROUP_ID')))
        if local_active
        else (env('GROUP_ID'), _clean_text(os.environ.get('GRAPHITI_GROUP_ID')))
    )
    for val in candidates:
        clean = _clean_text(val)
        if clean:
            return clean
    cfg = config.get('graphiti')
    if isinstance(cfg, dict):
        val = _clean_text(cfg.get('group_id'))
        if val and '${' not in val:
            return val
    return None


def default_group() -> str:
    return configured_group() or DEFAULT_GROUP


def llm_config() -> dict:
    """Read the pipeline LLM settings mapping from the active YAML config."""
    return load_config().get('llm') or {}


SEAT_PROVIDERS: tuple[str, ...] = ('codex-seat', 'claude-seat')


def is_seat_provider(name: str | None) -> bool:
    return name in SEAT_PROVIDERS


def default_profile(config: dict | None = None, *, provider: str | None = None) -> str:
    """Select the local runtime for a fully local configuration unless a profile is pinned."""
    pinned = env('PROFILE')
    if pinned:
        return pinned
    config = load_config() if config is None else config
    llm = provider or env('LLM_PROVIDER') or env('PROVIDER') or (config.get('llm') or {}).get('provider')
    if is_seat_provider(llm):
        return 'local'
    embedder = env('EMBEDDER_PROVIDER') or (config.get('embedder') or {}).get('provider')
    return 'local' if embedder == 'local' and provider_is_local(llm, config) else 'api'


def profile_llm_provider(profile: str | None, config: dict) -> str | None:
    """Choose inference alongside the selected embedding profile, preserving mixed routes."""
    configured = (config.get('llm') or {}).get('provider')
    if profile == 'local':
        return configured if (is_seat_provider(configured) or provider_is_local(configured, config)) else 'local'
    embedding = env('EMBEDDER_PROVIDER') or (config.get('embedder') or {}).get('provider')
    if profile == 'api' and configured == 'local' and embedding == 'local':
        # An API profile selected against the all-local template uses the cloud preset.
        return 'openai'
    return _unexpanded(configured) or None


def active_provider(profile: str | None = None) -> str | None:
    profile = profile if profile is not None else env('PROFILE')
    return env('LLM_PROVIDER') or env('PROVIDER') or profile_llm_provider(profile, load_config())


def provider_config(name: str | None = None, config: dict | None = None) -> dict:
    """Resolve shared LLM settings with overrides from the selected named provider."""
    cfg = llm_config() if config is None else (config.get('llm') or {})
    name = name or active_provider()
    shared = {k: v for k, v in cfg.items() if k not in ('provider', 'providers')}
    if cfg.get('provider') and name != cfg['provider']:
        for key in ('api_url', 'api_key', 'api_key_env', 'local', 'protocol',
                    'model', 'small_model', 'models', 'aliases', 'roles',
                    'context_window', 'reasoning_effort', 'window_chars'):
            shared.pop(key, None)
        for key in [k for k in shared if k.endswith('_model')]:
            shared.pop(key, None)
    selected = (cfg.get('providers') or {}).get(name) or {}
    if not isinstance(selected, dict):
        raise ValueError(f'Expected an LLM settings mapping for {name!r}')
    merged = dict(shared, **selected)
    for key in ('roles', 'rates'):
        if key in shared or key in selected:
            merged[key] = dict(shared.get(key) or {}, **(selected.get(key) or {}))
    return merged


def role_routes(role: str, *, required: bool = True) -> list[dict]:
    """Return explicitly authorized and qualified assignments, ordered within each transport class."""
    llm = llm_config()
    routes = llm.get('role_routes', {})
    if not isinstance(routes, dict):
        raise ValueError('llm.role_routes must be a mapping')
    if role not in routes:
        return []
    rows = routes[role]
    if not isinstance(rows, list):
        raise ValueError(f'llm.role_routes.{role} must be a list')
    eligible = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError(f'Invalid {role} route')
        if row.get('authorized') is not True or row.get('qualified') is not True:
            continue
        provider, model = row.get('provider'), row.get('model')
        if not all(isinstance(s, str) and s.strip() and s == s.strip() for s in (provider, model)):
            raise ValueError(f'{role} requires a named provider and model')
        if provider not in ('local', 'openai', *SEAT_PROVIDERS) and provider not in (llm.get('providers') or {}):
            raise ValueError(f'{role} provider {provider!r} is not configured')
        if (
            provider == 'antigravity'
            or (model == 'codex-default' and provider != 'codex-seat')
            or (model == 'claude-default' and provider != 'claude-seat')
        ):
            raise ValueError(f'{role} requires an explicitly supported provider and model')
        effort = row.get('effort')
        if effort is not None and (not isinstance(effort, str) or not effort.strip()):
            raise ValueError(f'Invalid {role} effort')
        served = row.get('served_model')
        if served is not None and (not isinstance(served, str) or not served.strip()):
            raise ValueError(f'Invalid {role} served model')
        priority = row.get('priority')
        if priority is not None and (isinstance(priority, bool) or not isinstance(priority, int)):
            raise ValueError(f'Invalid {role} priority')
        route_timeout = row.get('timeout')
        if route_timeout is not None:
            if isinstance(route_timeout, bool) or not isinstance(route_timeout, (int, float)):
                raise ValueError(f'Invalid {role} timeout')
            route_timeout = float(route_timeout)
            if not (route_timeout > 0) or route_timeout == float('inf') or route_timeout != route_timeout:
                raise ValueError(f'Invalid {role} timeout')
        eligible.append(dict(
            provider=provider,
            model=model,
            effort=effort,
            **({'served_model': served} if served else {}),
            **({'priority': priority} if priority is not None else {}),
            **({'timeout': route_timeout} if route_timeout is not None else {}),
        ))
    if not eligible and required:
        raise ValueError(f'No authorized, qualified {role} route')
    # Explicit integer priority overrides class order; otherwise prefer local GPU (0),
    # then signed-in seat providers in configured order (1), then hosted API (2).
    return sorted(eligible, key=lambda row: (
        0 if 'priority' in row else 1,
        row.get('priority', 0),
        0 if provider_is_local(row['provider']) else
        1 if is_seat_provider(row['provider']) else 2,
    ))


def provider_is_local(name: str | None, config: dict | None = None) -> bool:
    if name == 'local':
        return True
    if not name:
        return False
    settings = provider_config(name, config)
    return settings.get('local') is True or bool(_normalize_loopback_base(_unexpanded(settings.get('api_url'))))


def _normalize_loopback_base(raw: str, *, strict: bool = False) -> str | None:
    text = (raw or '').strip()
    if not text:
        return None
    parsed = urlsplit(text)
    try:
        host = parsed.hostname or ''
        address = ipaddress.ip_address('127.0.0.1' if host == 'localhost' else host)
    except ValueError:
        address = None
    if (parsed.scheme != 'http' or address is None or not address.is_loopback
            or parsed.username or parsed.password or parsed.query or parsed.fragment):
        if strict:
            raise ValueError('Local LLM URL must be an explicit HTTP loopback endpoint')
        return None
    host = f'[{address}]' if address.version == 6 else str(address)
    port = f':{parsed.port}' if parsed.port else ''
    return f'http://{host}{port}'


def _local_provider_name(model: str | None = None, *, provider: str | None = None) -> str:
    if provider and provider != 'local' and provider_is_local(provider):
        return provider
    active = active_provider()
    if active and active != 'local' and provider_is_local(active):
        return active
    providers = llm_config().get('providers') or {}
    if model:
        for name in providers:
            if provider_is_local(name) and model in local_model_aliases(name):
                return name
    if 'local' in providers:
        return 'local'
    configured = llm_config().get('provider')
    if configured and provider_is_local(configured):
        return configured
    if _normalize_loopback_base(_unexpanded((providers.get('openai') or {}).get('api_url'))):
        return 'openai'  # Legacy local profile used the OpenAI-compatible client.
    return 'local'


def local_model_aliases(name: str) -> set[str]:
    cfg = (llm_config().get('providers') or {}).get(name) or {}
    models = cfg.get('models') or ()
    aliases = cfg.get('aliases') or ()
    if isinstance(models, dict):
        models = (*models, *models.values())
    if isinstance(models, str):
        models = (models,)
    if isinstance(aliases, str):
        aliases = (aliases,)
    return {value for value in (cfg.get('model'), *models, *aliases) if isinstance(value, str) and value}


def local_llm_api_base(model: str | None = None, *, endpoint: str | None = None,
                       provider: str | None = None) -> str:
    """Resolve a loopback API base, retaining any configured path prefix."""
    cfg = provider_config(_local_provider_name(model, provider=provider))
    override = env('API_URL') or os.environ.get('OPENAI_API_URL')
    raw = (endpoint or env('LOCAL_LLM_URL') or (override if _normalize_loopback_base(override or '') else None)
           or _unexpanded(cfg.get('api_url')))
    if not raw:
        return DEFAULT_LOCAL_LLM_URL + '/v1'
    origin = _normalize_loopback_base(raw, strict=True)
    path = urlsplit(raw).path.rstrip('/').removesuffix('/chat/completions').removesuffix('/responses')
    return origin + (path or '/v1')


def local_llm_url(model: str | None = None, *, provider: str | None = None) -> str:
    """Resolve the local loopback LLM origin (without the API path)."""
    return _normalize_loopback_base(local_llm_api_base(model, provider=provider), strict=True)


def local_llm_api_key(model: str | None = None, *, provider: str | None = None) -> str:
    return _local_credential('LOCAL_LLM_API_KEY', provider_config(_local_provider_name(model, provider=provider)))


def _local_credential(env_key: str, settings: dict) -> str:
    key_env = _unexpanded(settings.get('api_key_env'))
    key = env(env_key) or (secret(key_env) if key_env else None) or settings.get('api_key')
    key = str(key or '').strip()
    if not key:
        return DEFAULT_LOCAL_API_KEY
    official = secret('OPENAI_API_KEY')
    return key if key != (official or '').strip() else DEFAULT_LOCAL_API_KEY


def local_llm_model(provider: str | None = None) -> str:
    """Resolve the configured local LLM model identifier."""
    env_val = env('LOCAL_LLM_MODEL')
    if env_val:
        return env_val
    llm = llm_config()
    name = provider if provider and provider != 'local' else _local_provider_name()
    entry = (llm.get('providers') or {}).get(name) or {}
    configured = _unexpanded(entry.get('model'))
    if configured:
        return configured
    if (provider or active_provider()) in (None, 'local', name) and (
            llm.get('provider') in (None, 'local', name) or provider_is_local(llm.get('provider'))):
        return _unexpanded(llm.get('model')) or _unexpanded(os.environ.get('MODEL_NAME')) or DEFAULT_LOCAL_LLM_MODEL
    return DEFAULT_LOCAL_LLM_MODEL


def role_model(role: str, env_key: str | None = None, default: str | None = None, *,
               provider: str | None = None) -> str:
    selected = provider or active_provider()
    if (role in ('extract', 'standing', 'open', 'principles', 'governing')
            and selected and selected == env('QUALIFIED_EXTRACTION_PROVIDER') and env('QUALIFIED_EXTRACTION_MODEL')):
        return env('QUALIFIED_EXTRACTION_MODEL')
    if selected == 'codex-seat':
        settings = provider_config(selected)
        return ((settings.get('roles') or {}).get(role) or settings.get('model') or 'codex-default')
    if selected == 'claude-seat':
        settings = provider_config(selected)
        role_default = 'haiku' if role == 'selector' else 'sonnet'
        return ((settings.get('roles') or {}).get(role) or settings.get('model') or role_default)
    local = selected is not None and provider_is_local(selected)
    settings = provider_config(_local_provider_name() if local and selected == 'local' else selected)
    return (env(env_key or f'{role.upper()}_MODEL') or _unexpanded((settings.get('roles') or {}).get(role))
            or _unexpanded(settings.get(f'{role}_model')) or (local_llm_model(selected) if local else
                env('MODEL') or _unexpanded(settings.get('model')) or _unexpanded(os.environ.get('MODEL_NAME')))
            or default or DEFAULT_API_MODEL)


def local_context_size(default: int = 131072, *, model: str | None = None) -> int:
    settings = provider_config(_local_provider_name(model))
    return int(env('LOCAL_CTX_SIZE') or os.environ.get('LOCAL_CTX_SIZE') or settings.get('context_window') or default)


def extraction_effort(model: str, default: str | None = None) -> str | None:
    if (env('QUALIFIED_EXTRACTION_MODEL') == model and env('QUALIFIED_EXTRACTION_PROVIDER')
            and env('QUALIFIED_EXTRACTION_PROVIDER') == active_provider()):
        return env('QUALIFIED_EXTRACTION_EFFORT') or None
    return default


def local_reasoning_effort(model: str | None = None, *, provider: str | None = None) -> str | None:
    settings = provider_config(_local_provider_name(model, provider=provider))
    return extraction_effort(model, env('LOCAL_REASONING_EFFORT') or _unexpanded(settings.get('reasoning_effort')) or None)


def local_window_chars(default: int = 36000) -> int:
    settings = provider_config(_local_provider_name())
    window = env('LOCAL_WINDOW_CHARS') or settings.get('window_chars')
    if window:
        return int(window)
    context = local_context_size()
    # Leave room for the instruction, schema and generated output on short contexts.
    return min(default, max(1, (context - 8192) * 2 // 3)) if context <= 32768 else default


def resolve_python(env_var: str, rel_venv: str | None = None) -> Path:
    """Resolve Python interpreter: explicit env var -> optional relative venv -> sys.executable."""
    if env_var.startswith('WARY_'):
        explicit = env(env_var) or ''
    else:
        explicit = (os.environ.get(env_var) or '').strip()
    if explicit:
        return Path(explicit)
    if rel_venv:
        base = ROOT / rel_venv
        rel_candidates = ('Scripts/python.exe', 'bin/python') if os.name == 'nt' else ('bin/python', 'Scripts/python.exe')
        for rel in rel_candidates:
            candidate = base / rel
            if candidate.is_file():
                return candidate
    return Path(sys.executable)


def _unexpanded(value: str | None) -> str:
    text = str(value or '').strip()
    return '' if not text or '${' in text else text


def neo4j_settings() -> dict[str, str]:
    """Resolve Neo4j connection settings from process env, `.env` defaults, and YAML config."""
    load_env_defaults()
    local_active = default_profile() == 'local'
    db = load_config().get('database')
    neo = ((db.get('providers') or {}).get('neo4j') or {}) if isinstance(db, dict) else {}
    if not isinstance(neo, dict):
        neo = {}
    uri = (
        (_clean_text(env('LOCAL_NEO4J_URI')) if local_active else '')
        or _clean_text(os.environ.get('NEO4J_URI'))
        or _unexpanded(_clean_text(neo.get('uri')))
        or DEFAULT_NEO4J_URI
    )
    user = (
        _clean_text(os.environ.get('NEO4J_USER'))
        or _unexpanded(_clean_text(neo.get('username')))
        or DEFAULT_NEO4J_USER
    )
    password = (
        os.environ.get('NEO4J_PASSWORD')
        or _unexpanded(str(neo.get('password') or ''))
        or secret('NEO4J_PASSWORD')
        or ''
    )
    database = (
        (_clean_text(env('LOCAL_NEO4J_DATABASE')) if local_active else '')
        or _clean_text(os.environ.get('NEO4J_DATABASE'))
        or _unexpanded(_clean_text(neo.get('database')))
        or DEFAULT_NEO4J_DATABASE
    )
    return {'uri': uri, 'user': user, 'password': password, 'database': database}


def neo4j_target_id(settings=None) -> str:
    """Stable non-secret host/port/database digest for receipts across Wary processes."""
    cfg = neo4j_settings() if settings is None else settings
    parsed = urlsplit(cfg['uri'])
    host = (parsed.hostname or '').lower()
    if not host or not str(cfg.get('database') or '').strip():
        raise ValueError('A Neo4j host and database are required')
    if host == 'localhost':
        host = '127.0.0.1'
    try:
        addr = ipaddress.ip_address(host)
        host = str(getattr(addr, 'ipv4_mapped', None) or addr)
    except ValueError:
        pass
    endpoint = f"[{host}]" if ':' in host else host
    identity = f"bolt://{endpoint}:{parsed.port or 7687}\n{cfg['database'].strip().lower()}"
    return hashlib.sha256(identity.encode()).hexdigest()


def mcp_url() -> str:
    """Resolve the local read-only Wary Engine MCP streamable-HTTP endpoint URL."""
    val = env('MCP_URL')
    if val:
        return val
    cfg = load_config()
    mcp_cfg = cfg.get('mcp')
    if isinstance(mcp_cfg, dict):
        val = _unexpanded(str(mcp_cfg.get('url') or ''))
        if val:
            return val
    if env('MCP_PORT') or env('MCP_HOST'):
        srv = cfg.get('server') or {}
        host = env('MCP_HOST') or srv.get('host') or '127.0.0.1'
        host = {'0.0.0.0': '127.0.0.1', '::': '::1'}.get(host, host)
        port = int(env('MCP_PORT') or srv.get('port') or 18090)
        if not 1 <= port <= 65535:
            raise ValueError('MCP port must be in the range 1–65535')
        host = f'[{host}]' if ':' in host and not host.startswith('[') else host
        return f'http://{host}:{port}/mcp/'
    srv_cfg = cfg.get('server')
    if isinstance(srv_cfg, dict):
        raw_port = srv_cfg.get('port')
        try:
            port = int(raw_port) if raw_port is not None and str(raw_port).strip() else None
        except (TypeError, ValueError):
            port = None
        if port is not None and 1 <= port <= 65535:
            raw_host = _unexpanded(str(srv_cfg.get('host') or ''))
            if not raw_host or raw_host == '0.0.0.0':
                connect_host = '127.0.0.1'
            elif raw_host == '::':
                connect_host = '[::1]'
            elif ':' in raw_host and not raw_host.startswith('['):
                connect_host = f'[{raw_host}]'
            else:
                connect_host = raw_host
            return f'http://{connect_host}:{port}/mcp/'
    return DEFAULT_MCP_URL


def local_embedding_config() -> dict:
    cfg = load_config().get('embedder') or {}
    providers = cfg.get('providers') or {}
    name = env('EMBEDDER_PROVIDER') or cfg.get('provider')
    selected = providers.get(name) or {}
    base = _normalize_loopback_base(_unexpanded(selected.get('api_url') or cfg.get('api_url')))
    if name == 'local' or selected.get('local') is True or base:
        return {**cfg, **selected, **(cfg.get('local') or {})}
    legacy = providers.get('openai') or {}
    if not _normalize_loopback_base(_unexpanded(legacy.get('api_url'))):
        legacy = {}
    shared = cfg if not name and not cfg.get('api_url') else {}
    return {**shared, **legacy, **(providers.get('local') or {}), **(cfg.get('local') or {})}


def local_embedding_url() -> str:
    """Resolve the local loopback OpenAI-compatible embedding base URL (ending in /v1)."""
    raw = env('LOCAL_EMBEDDING_URL') or _unexpanded(local_embedding_config().get('api_url'))
    if not raw:
        return DEFAULT_LOCAL_EMBEDDING_URL
    base = _normalize_loopback_base(raw, strict=True)
    path = urlsplit(raw).path.rstrip('/').removesuffix('/embeddings')
    return base + (path or '/v1')


def local_embedding_api_key() -> str:
    return _local_credential('LOCAL_EMBEDDING_API_KEY', local_embedding_config())


def local_embedding_uses_gpu() -> bool:
    """Whether the local embedding server uses the GPU and must serialize with local LLM GPU jobs.

    Defaults to False because local embeddings run on CPU (`--device none --n-gpu-layers 0`).
    Opt in via `WARY_LOCAL_EMBEDDING_GPU=1` or `embedder.local.gpu: true` (or a non-CPU `device`).
    """
    raw_env = env('LOCAL_EMBEDDING_GPU')
    if raw_env is not None:
        return raw_env.strip().lower() in ('1', 'true', 'yes', 'on')
    cfg = local_embedding_config()
    val = cfg.get('gpu')
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ('1', 'true', 'yes', 'on')
    device = str(cfg.get('device') or '').strip().lower()
    return bool(device and device not in ('none', 'cpu'))


_SLUG_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,31}$')
_ADMISSION_MODES = frozenset({'none', 'exclusive', 'lanes', 'gateway'})


def state_root() -> Path:
    """Cross-platform Wary state home (WARY_STATE_ROOT -> ROOT)."""
    configured = env('STATE_ROOT')
    if configured:
        return Path(configured).expanduser().resolve()
    return ROOT


def _valid_slug(value: object, *, kind: str) -> str:
    cleaned = str(value or '').strip().lower()
    if not _SLUG_RE.fullmatch(cleaned):
        raise ValueError(f'Invalid {kind} {value!r}: expected lowercase slug [a-z0-9_-]')
    return cleaned


def _url_origin(raw: object) -> tuple[str, str, int] | None:
    text = str(raw or '').strip()
    if not text:
        return None
    parsed = urlsplit(text)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        return None
    host = '127.0.0.1' if parsed.hostname == 'localhost' else parsed.hostname
    default_port = 443 if parsed.scheme == 'https' else 80
    return (parsed.scheme, host, parsed.port or default_port)


def _match_provider_for_url(url: str | None, *, provider: str | None = None, model: str | None = None) -> tuple[str | None, dict]:
    cfg = llm_config()
    providers = cfg.get('providers') or {}
    if provider and isinstance(providers.get(provider), dict):
        return provider, provider_config(provider)
    target_origin = _url_origin(url)
    if target_origin is not None and isinstance(providers, dict):
        for name, settings in providers.items():
            if not isinstance(settings, dict):
                continue
            cand_origin = _url_origin(_unexpanded(settings.get('api_url')))
            if cand_origin == target_origin:
                return name, provider_config(name)
            adm = settings.get('admission')
            if isinstance(adm, dict):
                gw_origin = _url_origin(_unexpanded(adm.get('gateway_url')))
                if gw_origin == target_origin:
                    return name, provider_config(name)
    if model:
        try:
            name = _local_provider_name(model)
            if isinstance(providers.get(name), dict):
                return name, provider_config(name)
        except Exception:
            pass
    return provider, (provider_config(provider) if provider else {})


def endpoint_admission(url: str | None = None, *, provider: str | None = None,
                       model: str | None = None) -> dict[str, object]:
    """Resolve bulkhead resource-pool and concurrency admission policy for an inference endpoint.

    Configured per provider under `llm.providers.<name>.admission` (or pool templates under
    `admission.pools.<pool>`) in `config/wary.yaml`:
      - mode: 'none' | 'exclusive' | 'lanes' | 'gateway'
      - pool: named resource pool slug (default 'default'; remote endpoints default to 'remote' + mode 'none')
      - lane: named co-resident lane under `mode: lanes` (e.g. 'hook', 'batch', 'extract')
      - slots / max_background / gateway_url: optional gateway/slot metadata
    """
    matched_name, settings = _match_provider_for_url(url, provider=provider, model=model)
    explicit_adm = settings.get('admission') if isinstance(settings.get('admission'), dict) else {}

    # Shorthand keys directly on the provider mapping remain supported.
    raw_pool = explicit_adm.get('pool') or settings.get('resource_pool')
    raw_mode = explicit_adm.get('mode') or settings.get('admission_mode')
    raw_lane = explicit_adm.get('lane') or settings.get('admission_lane')
    raw_slots = explicit_adm.get('slots') if 'slots' in explicit_adm else settings.get('slots')
    raw_max_bg = explicit_adm.get('max_background') if 'max_background' in explicit_adm else settings.get('max_background')
    raw_gw = explicit_adm.get('gateway_url') or settings.get('gateway_url')

    # Merge optional top-level `admission.pools.<pool>` defaults when a pool is named.
    if raw_pool:
        pool_slug = _valid_slug(raw_pool, kind='resource pool')
        top_pools = (load_config().get('admission') or {}).get('pools') or {}
        pool_tpl = top_pools.get(pool_slug) if isinstance(top_pools, dict) else None
        if isinstance(pool_tpl, dict):
            raw_mode = raw_mode or pool_tpl.get('mode')
            raw_slots = raw_slots if raw_slots is not None else pool_tpl.get('slots')
            raw_max_bg = raw_max_bg if raw_max_bg is not None else pool_tpl.get('max_background')
            raw_gw = raw_gw or pool_tpl.get('gateway_url')
    else:
        pool_slug = None

    eff_url = url or _unexpanded(settings.get('api_url'))
    is_loopback = bool(_normalize_loopback_base(eff_url or '')) if eff_url else (
        matched_name == 'local' or settings.get('local') is True
    )

    configured_explicitly = bool(raw_mode or raw_pool or raw_lane or raw_gw)
    if raw_mode is not None:
        mode = str(raw_mode).strip().lower()
        if mode not in _ADMISSION_MODES:
            raise ValueError(f'Invalid admission mode {raw_mode!r}; expected one of {sorted(_ADMISSION_MODES)}')
    elif raw_gw:
        mode = 'gateway'
    elif raw_lane:
        mode = 'lanes'
    elif not is_loopback:
        mode = 'none'
    else:
        mode = 'exclusive'

    pool = pool_slug or ('default' if is_loopback else 'remote')
    lane = _valid_slug(raw_lane, kind='admission lane') if raw_lane else None
    slots = int(raw_slots) if raw_slots is not None and str(raw_slots).strip() else None
    max_bg = int(raw_max_bg) if raw_max_bg is not None and str(raw_max_bg).strip() else None
    gateway_url = str(_unexpanded(raw_gw)).strip().rstrip('/') if raw_gw else (
        str(eff_url).strip().rstrip('/') if mode == 'gateway' and eff_url else None
    )
    return {
        'provider': matched_name,
        'pool': pool,
        'mode': mode,
        'lane': lane,
        'slots': slots,
        'max_background': max_bg,
        'gateway_url': gateway_url,
        'explicit': configured_explicitly,
    }


def configured_gateway_bases() -> tuple[str, ...]:
    """Return configured gateway base URLs from `wary.yaml` or `WARY_SHARED_GATEWAY_URL`."""
    bases: list[str] = []
    env_gw = env('SHARED_GATEWAY_URL')
    if env_gw and env_gw.strip():
        bases.append(env_gw.strip().rstrip('/'))
    cfg = load_config()
    providers = (cfg.get('llm') or {}).get('providers') or {}
    if isinstance(providers, dict):
        for settings in providers.values():
            if not isinstance(settings, dict):
                continue
            adm = settings.get('admission') if isinstance(settings.get('admission'), dict) else {}
            mode = str(adm.get('mode') or settings.get('admission_mode') or '').strip().lower()
            raw_gw = adm.get('gateway_url') or settings.get('gateway_url')
            if mode == 'gateway' or raw_gw:
                candidate = _unexpanded(raw_gw or settings.get('api_url'))
                if candidate and candidate.strip():
                    base = candidate.strip().rstrip('/')
                    for suffix in ('/background/v1', '/v1'):
                        if base.endswith(suffix):
                            base = base[:-len(suffix)]
                            break
                    if base and base not in bases:
                        bases.append(base)
    pools = (cfg.get('admission') or {}).get('pools') or {}
    if isinstance(pools, dict):
        for pool_cfg in pools.values():
            if not isinstance(pool_cfg, dict):
                continue
            raw_gw = _unexpanded(pool_cfg.get('gateway_url'))
            if raw_gw and raw_gw.strip():
                base = raw_gw.strip().rstrip('/')
                if base not in bases:
                    bases.append(base)
    return tuple(bases)


def hook_contention_config() -> dict[str, object]:
    """Resolve foreground hook contention/shedding policy (`on_busy`: 'quiet' | 'wait', `batch_wait_seconds`)."""
    cfg = load_config()
    section = cfg.get('hook') if isinstance(cfg.get('hook'), dict) else {}
    contention = section.get('contention') if isinstance(section.get('contention'), dict) else {}
    if not contention:
        llm_section = cfg.get('llm') if isinstance(cfg.get('llm'), dict) else {}
        if isinstance(llm_section.get('hook_contention'), dict):
            contention = llm_section['hook_contention']

    raw_mode = env('HOOK_ON_BUSY')
    if raw_mode is None:
        raw_mode = contention.get('on_busy')
    on_busy = str(raw_mode or 'quiet').strip().lower()
    if on_busy not in ('quiet', 'wait'):
        raise ValueError(f'Invalid hook contention on_busy policy {raw_mode!r}; expected "quiet" or "wait"')

    raw_wait = env('HOOK_BATCH_WAIT')
    if raw_wait is None:
        raw_wait = contention.get('batch_wait_seconds')
    batch_wait = None
    if raw_wait is not None and str(raw_wait).strip() != '':
        batch_wait = max(0.0, float(raw_wait))
    return {'on_busy': on_busy, 'batch_wait_seconds': batch_wait}


def schedule_config(scope: str) -> dict[str, object]:
    """Return optional `schedule.<scope>` mapping from `config/wary.yaml`."""
    sched = load_config().get('schedule')
    if not isinstance(sched, dict):
        return {}
    entry = sched.get(scope.strip().lower())
    return dict(entry) if isinstance(entry, dict) else {}


def _parse_bool_flag(raw: object, default: bool) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in ('1', 'true', 'yes', 'on'):
        return True
    if text in ('0', 'false', 'no', 'off'):
        return False
    return default


def _parse_string_list(raw: object) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        items = [part.strip() for part in re.split(r'[,\n;]+', raw) if part.strip()]
        return tuple(dict.fromkeys(items))
    if isinstance(raw, (list, tuple, set)):
        items = [str(part).strip() for part in raw if str(part).strip()]
        return tuple(dict.fromkeys(items))
    return ()


def links_config(config: dict | None = None) -> dict:
    """Return the `links` section from configuration (always a dict)."""
    cfg = load_config() if config is None else config
    section = cfg.get('links')
    return dict(section) if isinstance(section, dict) else {}


def links_enabled(config: dict | None = None) -> bool:
    """True when saved-link extraction and passage search are enabled (recommended default: True)."""
    env_val = env('LINKS_ENABLED')
    if env_val is not None:
        return _parse_bool_flag(env_val, True)
    return _parse_bool_flag(links_config(config).get('enabled'), True)


def links_fetch_enabled(config: dict | None = None) -> bool:
    """True when outbound HTTP fetching of saved URLs is enabled (recommended default: True; False for offline mode)."""
    env_val = env('LINKS_FETCH')
    if env_val is not None:
        return _parse_bool_flag(env_val, True)
    return _parse_bool_flag(links_config(config).get('fetch'), True)


def links_exclude_hosts(config: dict | None = None) -> tuple[str, ...]:
    """Optional extra hosts (exact or subdomain) excluded from link fetching and reading."""
    cfg_hosts = _parse_string_list(links_config(config).get('exclude_hosts'))
    env_hosts = _parse_string_list(env('LINKS_EXCLUDE_HOSTS'))
    return tuple(dict.fromkeys(h.lower().lstrip('.') for h in (*cfg_hosts, *env_hosts) if h.strip()))


def links_exclude_paths(config: dict | None = None) -> tuple[str, ...]:
    """Optional extra URL path prefixes excluded from link fetching and reading."""
    cfg_paths = _parse_string_list(links_config(config).get('exclude_paths'))
    env_paths = _parse_string_list(env('LINKS_EXCLUDE_PATHS'))
    return tuple(dict.fromkeys(p.lower() for p in (*cfg_paths, *env_paths) if p.strip()))


def optional_extensions_dir() -> Path | None:
    """Optional external extension directory configured via `WARY_EXTENSIONS_DIR` or `extensions.dir`."""
    raw = env('EXTENSIONS_DIR')
    if raw is None:
        ext_cfg = load_config().get('extensions')
        raw = _clean_text(ext_cfg.get('dir')) if isinstance(ext_cfg, dict) else None
    if not raw:
        return None
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = ROOT / candidate
    try:
        return candidate.resolve() if candidate.is_dir() else None
    except OSError:
        return None


def optional_extension_path(filename: str) -> Path | None:
    """Return path to an existing optional extension script under `WARY_EXTENSIONS_DIR`."""
    ext_dir = optional_extensions_dir()
    if ext_dir is None:
        return None
    candidate = ext_dir / filename
    try:
        return candidate if candidate.is_file() else None
    except OSError:
        return None


def has_optional_extension(name: str) -> bool:
    """True when an optional extension script `<name>.py` exists under `WARY_EXTENSIONS_DIR`."""
    filename = name if name.endswith('.py') else f'{name}.py'
    return optional_extension_path(filename) is not None


def load_optional_extension(name: str):
    """Load an optional external extension module configured via `WARY_EXTENSIONS_DIR` / `WARY_EXTENSIONS_PACKAGE`."""
    import importlib
    import importlib.util

    ext_dir = optional_extensions_dir()
    if ext_dir is None:
        raise ImportError(f'optional extension {name!r} is not installed')
    candidate = ext_dir / f'{name}.py'
    if not candidate.is_file():
        raise ImportError(f'optional extension {name!r} is not installed')
    existing = sys.modules.get(name)
    if existing is not None:
        mod_file = getattr(existing, '__file__', None)
        if mod_file and Path(mod_file).resolve() == candidate.resolve():
            return existing
    pkg_root = (env('EXTENSIONS_PACKAGE') or ext_dir.name).strip()
    pkg_name = f'{pkg_root}.{name}' if pkg_root else name
    existing_pkg = sys.modules.get(pkg_name)
    if existing_pkg is not None:
        return existing_pkg
    try:
        mod = importlib.import_module(pkg_name)
    except (ImportError, ModuleNotFoundError):
        ext_dir_str = str(ext_dir)
        if ext_dir_str not in sys.path:
            sys.path.insert(0, ext_dir_str)
        try:
            mod = importlib.import_module(name)
        except (ImportError, ModuleNotFoundError):
            spec = importlib.util.spec_from_file_location(pkg_name, candidate)
            if spec is None or spec.loader is None:
                raise ImportError(f'cannot load optional extension {name!r}')
            mod = importlib.util.module_from_spec(spec)
            sys.modules[pkg_name] = mod
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
            return mod
    sys.modules.setdefault(name, mod)
    sys.modules.setdefault(pkg_name, mod)
    return mod
