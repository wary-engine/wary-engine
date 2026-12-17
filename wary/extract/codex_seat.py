"""Run one text-only extraction with the signed-in Codex CLI."""
from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import signal
import time
import tempfile
import warnings

from jsonschema import Draft202012Validator, ValidationError

from wary.extract.api_billing import NotSentError


def _resolve_executable(*, windows=None, machine=None):
    """Find the native CLI, including the official npm installation on Windows.

    Read the standard npm shim only to locate its package; never execute a shell
    wrapper. Follow the CLI's native package layout without scanning other apps.
    """
    windows = os.name == 'nt' if windows is None else windows
    configured = (os.environ.get('WARY_CODEX_EXECUTABLE') or '').strip()
    if configured:
        path = Path(configured).expanduser()
        if (not path.is_absolute() or not path.is_file()
                or (windows and path.suffix.lower() != '.exe')
                or (not windows and not os.access(path, os.X_OK))):
            raise NotSentError('The configured Codex executable is unavailable. After a CLI/app update, '
                               'rerun schedule enable from a signed-in terminal with Codex available, '
                               'or correct WARY_CODEX_EXECUTABLE.')
        return str(path.resolve())
    native = shutil.which('codex.exe' if windows else 'codex')
    if native or not windows:
        return native
    wrapper = shutil.which('codex.cmd') or shutil.which('codex')
    if not wrapper or Path(wrapper).suffix.lower() != '.cmd':
        return None
    architecture = (machine or platform.machine()).lower()
    target = {'amd64': ('x64', 'x86_64'), 'x86_64': ('x64', 'x86_64'),
              'x64': ('x64', 'x86_64'), 'arm64': ('arm64', 'aarch64'),
              'aarch64': ('arm64', 'aarch64')}.get(architecture)
    if target is None:
        return None
    try:
        shim = Path(wrapper).resolve()
        matches = re.findall(
            r'"(?:%dp0%|%~dp0)[\\/](?P<path>(?:node_modules[\\/]|\.\.[\\/])'
            r'@openai[\\/]codex[\\/]bin[\\/]codex\.js)"',
            shim.read_text(encoding='utf-8-sig'), flags=re.IGNORECASE)
        if len(matches) != 1:
            return None
        entry = (shim.parent / matches[0].replace('\\', '/')).resolve()
        package = entry.parent.parent
        metadata = json.loads((package / 'package.json').read_text(encoding='utf-8'))
        if (not entry.is_file() or metadata.get('name') != '@openai/codex'
                or metadata.get('bin', {}).get('codex') != 'bin/codex.js'):
            return None
        arch, triple_arch = target
        platform_package = '@openai/codex-win32-' + arch
        triple = triple_arch + '-pc-windows-msvc'
        # Node resolves a nested optional dependency before its hoisted sibling;
        # older official packages carry vendor/ directly in the main package.
        vendors = [package / 'node_modules' / platform_package / 'vendor',
                   package.parent / ('codex-win32-' + arch) / 'vendor', package / 'vendor']
        for vendor in vendors:
            executable = vendor / triple / 'bin/codex.exe'
            if executable.is_file():
                return str(executable.resolve())
    except (OSError, UnicodeError, ValueError, TypeError, AttributeError):
        return None
    return None


def _startup_warning(message) -> str:
    # Managed requirements can include local paths. Only retain the warning class.
    if isinstance(message, str):
        if message.startswith('Ignoring unknown `features` requirement '):
            return 'CLI ignored an unknown managed feature requirement'
        if message.startswith('Under-development features enabled: '):
            return 'CLI reported enabled under-development features'
    raise RuntimeError('Codex reported an unrecognized extraction error item')


def judge_schema(labels, *, two_question=True):
    """Pure output contract: select only actual candidate labels, including none."""
    labels = list(labels)
    if not labels or len(set(labels)) != len(labels) or any(not isinstance(label, str) or not label for label in labels):
        raise ValueError('Judge candidates require distinct nonempty labels')
    fields = ['direct', 'similar'] if two_question else ['pass']
    return dict(type='object', required=fields, additionalProperties=False,
                properties={k: {'type': 'array', 'items': {'type': 'string', 'enum': labels}} for k in fields})


def judge_body(model, effort, system, user, labels, *, two_question=True):
    schema = judge_schema(labels, two_question=two_question)
    body = dict(model=model, instructions=system, input=user,
                text={'format': dict(type='json_schema', name='memory_judge', strict=True, schema=schema)})
    if effort:
        body['reasoning'] = {'effort': effort}
    return body


def selection(reply):
    return json.loads(reply['output'][-1]['content'][-1]['text'])


def _run(command, *, folder, env, deadline, payload=None, cap=None):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError('Codex deadline expired before launch')
    process = subprocess.Popen(command, cwd=folder, env=env, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               start_new_session=os.name != 'nt',
                               creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    try:
        left = max(0, deadline - time.monotonic())
        stdout, stderr = process.communicate(payload, timeout=min(left, cap) if cap else left)
    except BaseException:
        # Kill the group before reaping the native CLI so workers cannot survive a timeout or cancellation.
        if os.name == 'nt':
            subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'], capture_output=True,
                           check=False, creationflags=subprocess.CREATE_NO_WINDOW)
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        process.kill()
        process.communicate()
        raise
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def check_seat_status(*, timeout: float = 10.0) -> dict:
    """Check whether the native Codex CLI is installed and signed in with ChatGPT without sending prompts."""
    try:
        executable = _resolve_executable()
    except NotSentError as exc:
        return {
            'provider': 'codex-seat',
            'executable_found': False,
            'signed_in': False,
            'ok': False,
            'error': str(exc),
        }
    if not executable:
        return {
            'provider': 'codex-seat',
            'executable_found': False,
            'signed_in': False,
            'ok': False,
            'error': 'Install the native Codex CLI and sign in with ChatGPT',
        }
    env = os.environ.copy()
    for name in ('CODEX_API_KEY', 'OPENAI_API_KEY', 'OPENAI_BASE_URL', 'OPENAI_API_BASE'):
        env.pop(name, None)
    deadline = time.monotonic() + timeout
    try:
        with tempfile.TemporaryDirectory(prefix='wary-codex-auth-') as folder:
            login = _run([executable, 'login', 'status'], folder=folder, env=env, deadline=deadline, cap=timeout)
    except (OSError, subprocess.TimeoutExpired, TimeoutError) as exc:
        return {
            'provider': 'codex-seat',
            'executable_found': True,
            'signed_in': False,
            'ok': False,
            'error': f'Could not verify Codex sign-in ({type(exc).__name__}); run `codex login status`.',
        }
    if login.returncode or b'logged in using chatgpt' not in (login.stdout + login.stderr).lower():
        return {
            'provider': 'codex-seat',
            'executable_found': True,
            'signed_in': False,
            'ok': False,
            'error': 'Codex must be signed in with ChatGPT to use --provider codex-seat',
        }
    return {
        'provider': 'codex-seat',
        'executable_found': True,
        'signed_in': True,
        'ok': True,
        'error': None,
    }


def extract(body: dict, *, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    schema = (body.get('text', {}).get('format') or {}).get('schema')
    source = body.get('input')
    if not isinstance(source, str) or not isinstance(schema, dict) or body.get('tools'):
        raise NotSentError('Codex seat extraction accepts text and an output schema only')
    executable = _resolve_executable()
    if not executable:
        raise NotSentError('Install the native Codex CLI and sign in with ChatGPT')
    # Preserve host networking and policy settings. The CLI owns its sign-in.
    env = os.environ.copy()
    for name in ('CODEX_API_KEY', 'OPENAI_API_KEY', 'OPENAI_BASE_URL', 'OPENAI_API_BASE'):
        env.pop(name, None)
    with tempfile.TemporaryDirectory(prefix='wary-codex-') as folder:
        login = _run([executable, 'login', 'status'], folder=folder, env=env, deadline=deadline, cap=30)
        if login.returncode or b'logged in using chatgpt' not in (login.stdout + login.stderr).lower():
            raise NotSentError('Codex must be signed in with ChatGPT to use --provider codex-seat')
        schema_path = Path(folder) / 'schema.json'
        schema_path.write_text(json.dumps(schema), encoding='utf-8')
        command = [executable, 'exec', '--ephemeral', '--ignore-user-config', '--skip-git-repo-check',
                   '--sandbox', 'read-only', '-c', 'forced_login_method="chatgpt"',
                   '-c', 'web_search="disabled"', '-c', 'project_doc_max_bytes=0',
                   '--enable', 'skip_host_skill_discovery', '--output-schema', str(schema_path), '--json']
        for feature in ('shell_tool', 'unified_exec', 'apps', 'plugins', 'hooks', 'computer_use', 'memories',
                        'browser_use', 'browser_use_external', 'image_generation', 'view_image', 'multi_agent'):
            command.extend(['--disable', feature])
        if body['model'] != 'codex-default':
            command.extend(['--model', body['model']])
        if effort := (body.get('reasoning') or {}).get('effort'):
            command.extend(['-c', f'model_reasoning_effort={json.dumps(effort)}'])
        # Keep the ordinary lens instruction and source slice. Codex receives the
        # same JSON schema as the API or local extractor, through its native option.
        instructions = body.get('instructions', '')
        prompt = (instructions + '\n\n' if instructions else '') + source
        completed = _run([*command, '-'], payload=prompt.encode('utf-8'), folder=folder, env=env, deadline=deadline)
        if completed.returncode:
            raise RuntimeError(f'Codex exec failed (exit {completed.returncode}); check CLI sign-in, model and plan limits')
        messages, usage, thread_id = [], None, None
        diagnostics = []
        for line in completed.stdout.splitlines():
            event = json.loads(line)
            kind = event['type']
            if kind in ('error', 'turn.failed'):
                raise RuntimeError('Codex extraction failed; inspect the CLI diagnostic locally')
            if kind == 'thread.started':
                thread_id = event.get('thread_id')
            elif kind in ('item.started', 'item.updated', 'item.completed'):
                item = event['item']
                if usage is not None:
                    raise RuntimeError('Codex returned an item after completing the extraction')
                if item['type'] == 'error' and kind == 'item.completed':
                    diagnostics.append(_startup_warning(item.get('message')))
                elif item['type'] not in ('agent_message', 'reasoning'):
                    raise RuntimeError('Codex used an unexpected extraction item')
                elif item['type'] == 'agent_message' and kind == 'item.completed':
                    messages.append(item['text'])
            elif kind == 'turn.completed':
                usage = event.get('usage') or {}
        if not messages or usage is None:
            raise RuntimeError('Codex returned no completed extraction')
        text = messages[-1]
        # A validation exception normally echoes the model output, including source text.
        try:
            valid = Draft202012Validator(schema).is_valid(json.loads(text))
        except ValueError:
            valid = False
        if not valid:
            exc = ValidationError('Codex output does not match the requested schema')
            exc.wary_usage = usage
            raise exc
        diagnostics = list(dict.fromkeys(diagnostics))
        for diagnostic in diagnostics:
            warnings.warn(diagnostic, RuntimeWarning, stacklevel=2)
        return {
            'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': text}]}],
            'status': 'completed', 'service_tier': 'codex-seat', 'usage': usage,
            '_wary': {'provider': 'codex-seat', 'transport': 'codex exec', 'auth': 'chatgpt',
                      'thread_id': thread_id, 'diagnostics': diagnostics},
        }
