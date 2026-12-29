"""Unified command-line interface for Wary Engine (`wary <command> [args...]`)."""
from __future__ import annotations

from importlib import import_module, metadata, util as importlib_util
import os
import sys


_ALL_CORE_COMMANDS: tuple[tuple[str, str, str, str], ...] = (
    ('example', 'wary.setup.example', 'main', 'Run the fictional Lantern Seed Library handoff offline'),
    ('setup', 'wary.setup.cli', 'main', 'Inspect host, initialize state, link skills, and configure CPU ONNX fallback'),
    ('database', 'wary.setup.database', 'main', 'Initialize, start, stop, and inspect Wary loopback Neo4j Community'),
    ('connect', 'wary.setup.connect', 'main', 'Register Wary read-only MCP server, trust rules, and client hooks'),
    ('admit', 'wary.intake.admit', 'main', 'Preview and explicitly approve source transcripts'),
    ('preflight', 'wary.intake.preflight', 'main', 'Verify admission, screening, and source readiness'),
    ('ingest', 'wary.extract.ingest', 'main', 'Batch extract and project admitted sources'),
    ('schedule', 'wary.intake.recurring', 'main', 'Configure and run scheduled session and browser-export ingestion'),
    ('ingest-live', 'wary.extract.live_ingest', 'main', 'Prepare and commit zero-API live session captures'),
    ('serve', 'wary.recall.serve', 'main', 'Run the read-only MCP memory server'),
    ('brief', 'wary.recall.brief', 'main', 'Read sourced handoffs, patterns, decisions, and source footprints'),
    ('hook', 'wary.hooks.wary_prompt', 'cli', 'Run or inspect turn-time hooks (status/on/off/arm/antigravity/codex/gemini-cli)'),
)

_ALL_OPS_COMMANDS: tuple[tuple[str, str, str, str], ...] = (
    ('exchange', 'wary.graph.record_exchange', 'main', 'Transfer accepted records and refresh canonical graph snapshots'),
    ('export', 'wary.recall.okf_export', 'main', 'Export a one-way read-only OKF or Markdown inspection bundle'),
    ('gallery', 'wary.recall.graph_gallery', 'main', 'Launch the loopback read-only Graph Gallery UI'),
    ('reconcile', 'wary.librarian.reconcile_pipeline', 'main', 'Run bounded 3-tier Live Librarian reconciliation'),
    ('currency', 'wary.graph.currency', 'main', 'Stage and review temporal transitions (replaces/refines/suspends)'),
    ('fold', 'wary.graph.fold', 'main', 'Apply or roll back sealed structural folds'),
    ('audit', 'wary.graph.audit', 'main', 'Run read-only graph provenance and hygiene audits'),
    ('loose-ends', 'wary.recall.loose_ends', 'main', 'Build or inspect the loose-ends review queue'),
    ('case-studies', 'wary.intake.case_studies', 'main', 'Collect and verify structured interaction observations'),
    ('reset-group', 'wary.graph.reset_group', 'main', 'Reset a single disposable group cleanly'),
)


def _installed_commands(rows: tuple[tuple[str, str, str, str], ...]) -> tuple[tuple[str, str, str, str], ...]:
    out: list[tuple[str, str, str, str]] = []
    for row in rows:
        try:
            if importlib_util.find_spec(row[1]) is not None:
                out.append(row)
        except (ImportError, ValueError):
            pass
    return tuple(out)


CORE_COMMANDS: tuple[tuple[str, str, str, str], ...] = _installed_commands(_ALL_CORE_COMMANDS)
OPS_COMMANDS: tuple[tuple[str, str, str, str], ...] = _installed_commands(_ALL_OPS_COMMANDS)


def _optional_commands() -> tuple[tuple[str, str, str, str], ...]:
    extra: list[tuple[str, str, str, str]] = []
    try:
        from wary.intake import owner
        ext = owner.load_optional_extension('cli_commands')
        for row in getattr(ext, 'OPTIONAL_COMMANDS', ()) if ext is not None else ():
            if isinstance(row, tuple) and len(row) == 4 and importlib_util.find_spec(row[1]) is not None:
                extra.append(row)
    except Exception:
        pass
    return tuple(extra)


def _all_commands() -> dict[str, tuple[str, str, str]]:
    table: dict[str, tuple[str, str, str]] = {}
    for name, mod, fn, desc in (*CORE_COMMANDS, *OPS_COMMANDS, *_optional_commands()):
        table[name] = (mod, fn, desc)
    return table


def _package_version() -> str:
    for dist_name in ('wary-engine', 'wary'):
        try:
            return metadata.version(dist_name)
        except metadata.PackageNotFoundError:
            continue
    try:
        mod = import_module('wary')
        return str(getattr(mod, '__version__', '1.0.1'))
    except Exception:
        return '1.0.1'


def _format_ops_help() -> str:
    ops = (*OPS_COMMANDS, *_optional_commands())
    lines = [
        'usage: wary ops [<command> [args...]]',
        '',
        'Operations & review commands (also callable directly as `wary <command>`):',
    ]
    for name, _mod, _fn, desc in ops:
        lines.append(f'  {name:<16} {desc}')
    lines.extend([
        '',
        'Run `wary <command> --help` for command-specific options.',
    ])
    return '\n'.join(lines)


def _format_help(*, show_all: bool = False) -> str:
    ops = (*OPS_COMMANDS, *_optional_commands())
    lines = [
        'usage: wary [-h] [-V] <command> [args...]',
        '',
        'Wary Engine: zero-trust temporal memory for AI agents.',
        '',
        'Day-1 core commands:',
    ]
    for name, _mod, _fn, desc in CORE_COMMANDS:
        lines.append(f'  {name:<16} {desc}')
    lines.append('')
    lines.append('Operations & review commands:')
    if show_all:
        for name, _mod, _fn, desc in ops:
            lines.append(f'  {name:<16} {desc}')
    else:
        ops_names = ', '.join(name for name, _mod, _fn, _desc in ops)
        lines.append(f'  {ops_names}')
        lines.append('  Run `wary ops --help` (or `wary --help --all`) for descriptions; all commands also work directly.')
    lines.extend([
        '',
        'Hook adapters:',
        '  wary hook [status|on|off|arm|forget|feedback|purge]   Claude Code hook & switch control',
        '  wary hook antigravity                                 Antigravity PreInvocation/SessionStart hook',
        '  wary hook codex                                       Codex UserPromptSubmit hook',
        '  wary hook gemini-cli                                  Gemini CLI BeforeAgent hook',
        '',
        'Run `wary <command> --help` for command-specific options.',
    ])
    return '\n'.join(lines)


def _dispatch_ops(rest: list[str]) -> int:
    if not rest or rest[0] in ('-h', '--help', 'help', 'list', '--all'):
        print(_format_ops_help())
        return 0
    sub, sub_rest = rest[0], rest[1:]
    ops_table = {name: (mod, fn, desc) for name, mod, fn, desc in (*OPS_COMMANDS, *_optional_commands())}
    if sub not in ops_table:
        print(f'wary ops: unknown command {sub!r}\n\n{_format_ops_help()}', file=sys.stderr)
        return 2
    mod_name, fn_name, _desc = ops_table[sub]
    mod = import_module(mod_name)
    fn = getattr(mod, fn_name)
    return _invoke([f'wary {sub}', *sub_rest], fn)


def _invoke(argv_for_cmd: list[str], fn, *args, **kwargs) -> int:
    old_argv = sys.argv
    try:
        sys.argv = argv_for_cmd
        rc = fn(*args, **kwargs)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        if isinstance(code, int):
            return code
        print(code, file=sys.stderr)
        return 1
    finally:
        sys.argv = old_argv
    return 0 if rc is None else int(rc)


def _hook_disabled_by_env() -> bool:
    val = (os.environ.get('WARY_HOOK_ENABLED') or '').strip().lower()
    return val in ('0', 'false', 'off', 'no')


def _emit_hook_startup_failure(client: str, exc: Exception) -> int:
    """Fail open with valid client protocol JSON when a turn-time hook cannot even import."""
    import json

    notice = f'Wary memory unavailable for this turn ({type(exc).__name__}).'
    if client == 'antigravity':
        if (os.environ.get('WARY_ANTIGRAVITY_DELIVERY') or '').strip().lower() in ('envelope', 'legacy', 'text'):
            text = (
                '<wary-delivery>\n'
                'Wary memory status — include this line at the start of your reply:\n'
                f'Memory delivery status: {notice}\n'
                '</wary-delivery>'
            )
            payload = {'injectSteps': [{'systemMessage': {'systemMessage': text}}]}
        else:
            payload = {
                'injectSteps': [
                    {
                        'systemMessage': {
                            'systemMessage': '',
                            'metadata': {'user_markdown': f'Memory delivery status: {notice}'},
                        }
                    }
                ]
            }
        sys.stdout.write(json.dumps(payload))
        sys.stdout.flush()
        return 0
    if client == 'gemini-cli':
        payload = {
            'systemMessage': notice,
            'hookSpecificOutput': {
                'hookEventName': 'BeforeAgent',
                'additionalContext': f'Briefly show this memory status to the user: {notice}',
            },
        }
        print(json.dumps(payload), end='', flush=True)
        return 0
    if client == 'codex':
        payload = {
            'systemMessage': notice,
            'hookSpecificOutput': {
                'hookEventName': 'UserPromptSubmit',
                'additionalContext': f'Briefly show this memory status to the user: {notice}',
            },
        }
        print(json.dumps(payload), end='', flush=True)
        return 0
    payload = {
        'systemMessage': notice,
        'hookSpecificOutput': {
            'hookEventName': 'UserPromptSubmit',
            'additionalContext': notice,
        },
    }
    print(json.dumps(payload), end='', flush=True)
    return 0


class _BytesWriteTracker:
    """Proxy stdout.buffer writes back to the parent `_StdoutWriteTracker`."""

    def __init__(self, wrapped, parent: '_StdoutWriteTracker'):
        self._wrapped = wrapped
        self._parent = parent

    def write(self, data):
        if data:
            self._parent.wrote = True
        return self._wrapped.write(data)

    def writelines(self, lines):
        buffered = list(lines)
        if any(buffered):
            self._parent.wrote = True
        return self._wrapped.writelines(buffered)

    def flush(self):
        return self._wrapped.flush()

    def __getattr__(self, name):
        return getattr(self._wrapped, name)


class _StdoutWriteTracker:
    """Detect whether a turn-time hook already emitted bytes to stdout before raising."""

    def __init__(self, wrapped):
        self._wrapped = wrapped
        self.wrote = False

    def write(self, data):
        if data:
            self.wrote = True
        return self._wrapped.write(data)

    def writelines(self, lines):
        buffered = list(lines)
        if any(buffered):
            self.wrote = True
        return self._wrapped.writelines(buffered)

    @property
    def buffer(self):
        return _BytesWriteTracker(self._wrapped.buffer, self)

    def flush(self):
        return self._wrapped.flush()

    def __getattr__(self, name):
        return getattr(self._wrapped, name)


def _run_hook_fail_open(client: str, module_name: str, argv: list[str], prog_args: list[str], *, prog: str | None = None) -> int:
    orig_stdout = sys.stdout
    tracker = _StdoutWriteTracker(orig_stdout)
    sys.stdout = tracker  # type: ignore[assignment]
    try:
        mod = import_module(module_name)
        if prog is not None:
            return _invoke(prog_args, mod.cli, argv, prog=prog)
        return _invoke(prog_args, mod.cli, argv)
    except Exception as exc:  # noqa: BLE001 - turn-time hooks must fail open
        sys.stdout = orig_stdout
        if tracker.wrote:
            # Never append a second JSON object onto already-emitted protocol stdout.
            print(f'wary hook post-emit error ({type(exc).__name__}).', file=sys.stderr)
            return 0
        return _emit_hook_startup_failure(client, exc)
    finally:
        sys.stdout = orig_stdout


def _dispatch_hook(rest: list[str]) -> int:
    if rest and rest[0] == 'antigravity':
        sub_args = rest[1:]
        is_help = any(arg in ('-h', '--help') for arg in sub_args)
        if not is_help and _hook_disabled_by_env():
            sys.stdout.write('{}')
            sys.stdout.flush()
            return 0
        if is_help:
            mod = import_module('wary.hooks.antigravity_memory')
            return _invoke(['wary hook antigravity', *sub_args], mod.cli, sub_args)
        return _run_hook_fail_open('antigravity', 'wary.hooks.antigravity_memory', sub_args, ['wary hook antigravity', *sub_args])
    if rest and rest[0] == 'codex':
        sub_args = rest[1:]
        is_help = any(arg in ('-h', '--help') for arg in sub_args)
        if not is_help and _hook_disabled_by_env():
            return 0
        if is_help:
            mod = import_module('wary.hooks.codex_memory')
            return _invoke(['wary hook codex', *sub_args], mod.cli, sub_args)
        return _run_hook_fail_open('codex', 'wary.hooks.codex_memory', sub_args, ['wary hook codex', *sub_args])
    if rest and rest[0] == 'gemini-cli':
        sub_args = rest[1:]
        is_help = any(arg in ('-h', '--help') for arg in sub_args)
        if not is_help and _hook_disabled_by_env():
            return 0
        if is_help:
            mod = import_module('wary.hooks.gemini_cli_memory')
            return _invoke(['wary hook gemini-cli', *sub_args], mod.cli, sub_args)
        return _run_hook_fail_open('gemini-cli', 'wary.hooks.gemini_cli_memory', sub_args, ['wary hook gemini-cli', *sub_args])
    if rest and rest[0] == 'prompt':
        rest = rest[1:]
    is_turn_hook = not rest
    if is_turn_hook and _hook_disabled_by_env():
        return 0
    if not is_turn_hook:
        mod = import_module('wary.hooks.wary_prompt')
        return _invoke(['wary hook', *rest], mod.cli, rest, prog='wary hook')
    return _run_hook_fail_open('prompt', 'wary.hooks.wary_prompt', rest, ['wary hook', *rest], prog='wary hook')


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    # Honor leading --state-root <DIR> before importing owner/hook modules (binds GUI IDE hooks to custom state roots).
    while args and (args[0] == '--state-root' or args[0].startswith('--state-root=')):
        if args[0] == '--state-root':
            if len(args) < 2 or not args[1].strip():
                print('wary: --state-root requires a directory path', file=sys.stderr)
                return 2
            raw_state = args[1]
            args = args[2:]
        else:
            raw_state = args[0].split('=', 1)[1]
            if not raw_state.strip():
                print('wary: --state-root requires a directory path', file=sys.stderr)
                return 2
            args = args[1:]
        from pathlib import Path as _Path
        os.environ['WARY_STATE_ROOT'] = str(_Path(raw_state).expanduser().resolve())
    if not args or args[0] in ('-h', '--help', 'help'):
        if args and args[0] == 'help' and len(args) > 1 and not (len(args) == 2 and args[1] == '--all'):
            if args[1] == '--all':
                rest = [a for a in args[2:] if a != '--all']
                return main([*rest, '--help'])
            return main([args[1], *args[2:], '--help'])
        show_all = '--all' in args[1:]
        print(_format_help(show_all=show_all))
        return 0
    if args[0] in ('-V', '--version'):
        print(f'wary {_package_version()}')
        return 0

    cmd, rest = args[0], args[1:]
    if cmd == 'hook':
        return _dispatch_hook(rest)
    if cmd == 'ops':
        return _dispatch_ops(rest)

    commands = _all_commands()
    if cmd not in commands:
        print(f'wary: unknown command {cmd!r}\n\n{_format_help()}', file=sys.stderr)
        return 2

    mod_name, fn_name, _desc = commands[cmd]
    mod = import_module(mod_name)
    fn = getattr(mod, fn_name)
    return _invoke([f'wary {cmd}', *rest], fn)


if __name__ == '__main__':
    raise SystemExit(main())
