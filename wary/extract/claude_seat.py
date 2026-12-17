"""Run one text-only extraction or hook judgment with the signed-in Claude Code CLI (`claude-seat`)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import time

from jsonschema import Draft202012Validator, ValidationError

from wary.extract.api_billing import NotSentError
from wary.extract.codex_seat import judge_body, judge_schema, selection

# Keep Windows CreateProcessW argv comfortably below its 32,767-char ceiling.
_INLINE_SYSTEM_PROMPT_LIMIT = 8000
_FENCE_RE = re.compile(r'^\s*```(?:json)?\s*(.*?)\s*```\s*$', re.S | re.I)


def _resolve_executable(*, windows=None):
    """Find the native Claude Code CLI without executing a cmd.exe wrapper."""
    windows = os.name == 'nt' if windows is None else windows
    configured = (os.environ.get('WARY_CLAUDE_EXECUTABLE') or '').strip()
    if configured:
        path = Path(configured).expanduser()
        if (not path.is_absolute() or not path.is_file()
                or (windows and path.suffix.lower() != '.exe')
                or (not windows and not os.access(path, os.X_OK))):
            raise NotSentError(
                'The configured Claude Code executable is unavailable. After a CLI update, '
                'verify `claude` on PATH or correct WARY_CLAUDE_EXECUTABLE.'
            )
        return str(path.resolve())

    native = shutil.which('claude.exe' if windows else 'claude')
    if native:
        if not windows or Path(native).suffix.lower() == '.exe':
            return native

    if windows:
        # Check standard native Claude Code installer location first.
        local_native = Path.home() / '.local/bin/claude.exe'
        if local_native.is_file():
            return str(local_native.resolve())
        wrapper = shutil.which('claude.cmd') or shutil.which('claude')
        if not wrapper or Path(wrapper).suffix.lower() != '.cmd':
            return None
        try:
            shim = Path(wrapper).resolve()
            text = shim.read_text(encoding='utf-8-sig', errors='replace')
            matches = re.findall(
                r'"(?:%dp0%|%~dp0)[\\/](?P<path>[^"]+claude\.exe)"',
                text,
                flags=re.IGNORECASE,
            )
            if len(matches) == 1:
                candidate = (shim.parent / matches[0].replace('\\', '/')).resolve()
                if candidate.is_file():
                    return str(candidate)
            fallback = (shim.parent / 'node_modules/@anthropic-ai/claude-code/bin/claude.exe').resolve()
            if fallback.is_file():
                return str(fallback)
        except OSError:
            return None
    return None


def _run(command, *, folder, env, deadline, payload=None, cap=None):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError('Claude Code deadline expired before launch')
    process = subprocess.Popen(
        command,
        cwd=folder,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=os.name != 'nt',
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
    )
    try:
        left = max(0, deadline - time.monotonic())
        stdout, stderr = process.communicate(payload, timeout=min(left, cap) if cap else left)
    except BaseException:
        if os.name == 'nt':
            subprocess.run(
                ['taskkill', '/PID', str(process.pid), '/T', '/F'],
                capture_output=True,
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        process.kill()
        process.communicate()
        raise
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def _is_logged_in(auth_proc: subprocess.CompletedProcess) -> bool:
    if auth_proc.returncode != 0:
        return False
    raw = (auth_proc.stdout or b'').decode('utf-8', errors='replace').strip()
    if raw:
        try:
            doc = json.loads(raw)
            if isinstance(doc, dict) and 'loggedIn' in doc:
                return doc['loggedIn'] is True
        except ValueError:
            pass
    combined = (auth_proc.stdout + b'\n' + auth_proc.stderr).decode('utf-8', errors='replace').lower()
    if re.search(r'\bnot\s+logged\s+in\b', combined):
        return False
    return bool(re.search(r'\blogged\s+in\b', combined))


def _parse_envelope(raw_stdout: bytes) -> dict:
    text = raw_stdout.decode('utf-8', errors='replace').strip()
    if not text:
        return {}
    try:
        doc = json.loads(text)
        if isinstance(doc, dict):
            return doc
    except ValueError:
        pass
    # Handle any stray leading non-JSON diagnostic lines by checking from the last JSON object line.
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped.startswith('{') and stripped.endswith('}'):
            try:
                doc = json.loads(stripped)
                if isinstance(doc, dict):
                    return doc
            except ValueError:
                continue
    return {}


def _extract_structured_text(envelope: dict) -> str:
    if 'structured_output' in envelope and envelope['structured_output'] is not None:
        val = envelope['structured_output']
        return val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
    result = envelope.get('result')
    if isinstance(result, (dict, list)):
        return json.dumps(result, ensure_ascii=False)
    if isinstance(result, str):
        text = result.strip()
        m = _FENCE_RE.match(text)
        return m.group(1).strip() if m else text
    return ''


def _normalize_usage(raw_usage: dict | None) -> dict:
    usage = raw_usage if isinstance(raw_usage, dict) else {}
    inp = int(usage.get('input_tokens') or 0)
    cached = int(usage.get('cache_read_input_tokens') or 0)
    wrote = int(usage.get('cache_creation_input_tokens') or 0)
    out = int(usage.get('output_tokens') or 0)
    return {
        'input_tokens': inp + cached + wrote,
        'output_tokens': out,
        'total_tokens': inp + cached + wrote + out,
        'input_tokens_details': {
            'cached_tokens': cached,
            'cache_write_tokens': wrote,
        },
    }


def check_seat_status(*, timeout: float = 10.0) -> dict:
    """Check whether the native Claude Code CLI is installed and signed in without sending model prompts."""
    try:
        executable = _resolve_executable()
    except NotSentError as exc:
        return {
            'provider': 'claude-seat',
            'executable_found': False,
            'signed_in': False,
            'ok': False,
            'error': str(exc),
        }
    if not executable:
        return {
            'provider': 'claude-seat',
            'executable_found': False,
            'signed_in': False,
            'ok': False,
            'error': 'Install the native Claude Code CLI and sign in (`claude auth login`)',
        }
    env = os.environ.copy()
    for name in ('ANTHROPIC_API_KEY', 'ANTHROPIC_BASE_URL', 'ANTHROPIC_AUTH_TOKEN'):
        env.pop(name, None)
    env['WARY_HOOK_ENABLED'] = '0'
    deadline = time.monotonic() + timeout
    try:
        with tempfile.TemporaryDirectory(prefix='wary-claude-auth-') as folder:
            auth = _run([executable, 'auth', 'status'], folder=folder, env=env, deadline=deadline, cap=timeout)
    except (OSError, subprocess.TimeoutExpired, TimeoutError) as exc:
        return {
            'provider': 'claude-seat',
            'executable_found': True,
            'signed_in': False,
            'ok': False,
            'error': f'Could not verify Claude Code sign-in ({type(exc).__name__}); run `claude auth status`.',
        }
    if not _is_logged_in(auth):
        return {
            'provider': 'claude-seat',
            'executable_found': True,
            'signed_in': False,
            'ok': False,
            'error': 'Claude Code must be signed in (`claude auth login`) to use --provider claude-seat',
        }
    return {
        'provider': 'claude-seat',
        'executable_found': True,
        'signed_in': True,
        'ok': True,
        'error': None,
    }


def extract(body: dict, *, timeout: float) -> dict:
    """Run one text-only schema-constrained call through the signed-in Claude Code CLI."""
    deadline = time.monotonic() + timeout
    schema = (body.get('text', {}).get('format') or {}).get('schema')
    source = body.get('input')
    if not isinstance(source, str) or not isinstance(schema, dict) or body.get('tools'):
        raise NotSentError('Claude seat extraction accepts text and an output schema only')
    executable = _resolve_executable()
    if not executable:
        raise NotSentError('Install the native Claude Code CLI and sign in (`claude auth login`)')

    # Keep the CLI's subscription auth intact, strip ambient API keys so we never silently bill an API key,
    # and explicitly disable Wary hooks to guarantee zero recursive hook invocations.
    env = os.environ.copy()
    for name in ('ANTHROPIC_API_KEY', 'ANTHROPIC_BASE_URL', 'ANTHROPIC_AUTH_TOKEN'):
        env.pop(name, None)
    env['WARY_HOOK_ENABLED'] = '0'

    with tempfile.TemporaryDirectory(prefix='wary-claude-') as folder:
        auth = _run([executable, 'auth', 'status'], folder=folder, env=env, deadline=deadline, cap=15)
        if not _is_logged_in(auth):
            raise NotSentError('Claude Code must be signed in (`claude auth login`) to use --provider claude-seat')

        schema_json = json.dumps(schema, separators=(',', ':'), ensure_ascii=False)
        command = [
            executable, '-p', '--safe-mode', '--tools', '',
            '--no-session-persistence', '--output-format', 'json',
            '--json-schema', schema_json,
        ]
        model = str(body.get('model') or '').strip()
        if model and model != 'claude-default':
            command.extend(['--model', model])
        if effort := (body.get('reasoning') or {}).get('effort'):
            mapped_effort = {'minimal': 'low', 'xhigh': 'max'}.get(str(effort).lower(), str(effort).lower())
            if mapped_effort in ('low', 'medium', 'high', 'max'):
                command.extend(['--effort', mapped_effort])

        instructions = str(body.get('instructions') or '').strip()
        if instructions and len(instructions) <= _INLINE_SYSTEM_PROMPT_LIMIT:
            command.extend(['--system-prompt', instructions])
            payload_text = source
        else:
            payload_text = (instructions + '\n\n' if instructions else '') + source

        completed = _run(command, payload=payload_text.encode('utf-8'), folder=folder, env=env, deadline=deadline)
        envelope = _parse_envelope(completed.stdout)

        api_error = str(envelope.get('api_error') or '').strip().lower()
        result_msg = str(envelope.get('result') or '').strip().lower()
        if api_error == 'no_credential' or 'not logged in' in result_msg:
            raise NotSentError('Claude Code must be signed in (`claude auth login`) to use --provider claude-seat')
        if completed.returncode or envelope.get('is_error') is True:
            raise RuntimeError(
                f'Claude Code seat call failed (exit {completed.returncode}); check CLI sign-in, model and plan limits'
            )

        text = _extract_structured_text(envelope)
        if not text:
            raise RuntimeError('Claude Code returned no structured extraction output')

        usage = _normalize_usage(envelope.get('usage'))
        try:
            valid = Draft202012Validator(schema).is_valid(json.loads(text))
        except ValueError:
            valid = False
        if not valid:
            exc = ValidationError('Claude Code output does not match the requested schema')
            exc.wary_usage = usage
            raise exc

        model_usage = envelope.get('modelUsage') if isinstance(envelope.get('modelUsage'), dict) else {}
        served_model = next((k for k in model_usage if isinstance(k, str) and k.strip()), None)

        return {
            'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': text}]}],
            'status': 'completed',
            'service_tier': 'claude-seat',
            'usage': usage,
            '_wary': {
                'provider': 'claude-seat',
                'transport': 'claude -p',
                'auth': 'claude',
                'session_id': envelope.get('session_id'),
                'served_model': served_model,
            },
        }
