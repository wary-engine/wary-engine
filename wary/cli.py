"""Unified command-line interface for Wary Engine (`wary <command> [args...]`)."""
from __future__ import annotations

from importlib import import_module, metadata, util as importlib_util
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
        return str(getattr(mod, '__version__', '1.0.0'))
    except Exception:
        return '1.0.0'


def _format_help() -> str:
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
    for name, _mod, _fn, desc in (*OPS_COMMANDS, *_optional_commands()):
        lines.append(f'  {name:<16} {desc}')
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


def _dispatch_hook(rest: list[str]) -> int:
    if rest and rest[0] == 'antigravity':
        mod = import_module('wary.hooks.antigravity_memory')
        return _invoke(['wary hook antigravity', *rest[1:]], mod.cli, rest[1:])
    if rest and rest[0] == 'codex':
        mod = import_module('wary.hooks.codex_memory')
        return _invoke(['wary hook codex', *rest[1:]], mod.cli, rest[1:])
    if rest and rest[0] == 'gemini-cli':
        mod = import_module('wary.hooks.gemini_cli_memory')
        return _invoke(['wary hook gemini-cli', *rest[1:]], mod.cli, rest[1:])
    if rest and rest[0] == 'prompt':
        rest = rest[1:]
    mod = import_module('wary.hooks.wary_prompt')
    return _invoke(['wary hook', *rest], mod.cli, rest, prog='wary hook')


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ('-h', '--help', 'help'):
        if args and args[0] == 'help' and len(args) > 1:
            return main([args[1], *args[2:], '--help'])
        print(_format_help())
        return 0
    if args[0] in ('-V', '--version'):
        print(f'wary {_package_version()}')
        return 0

    cmd, rest = args[0], args[1:]
    if cmd == 'hook':
        return _dispatch_hook(rest)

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
