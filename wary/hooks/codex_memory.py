"""Codex adapter: shared retrieval, an inspectable receipt, and native hook output.

The receipt records what the hook returned. Memory placed in model context is
an input to the reply. Claude uses wary_prompt.py.
"""
from datetime import datetime, timezone
from importlib import import_module
import importlib.util
from html import escape
import json
from pathlib import Path
import re
import sys

if __package__:
    from .wary_prompt import ROOT, SESSION_ID, TURN_STAMP, failure_notice, hook_main as main, status_line, task_text
else:
    _pkg_parent = str(Path(__file__).resolve().parents[2])
    if _pkg_parent not in sys.path:
        sys.path.insert(0, _pkg_parent)
    from wary.hooks.wary_prompt import ROOT, SESSION_ID, TURN_STAMP, failure_notice, hook_main as main, status_line, task_text

_RECORD_HEADER = re.compile(r'^\[([^\]]+)\]\s+([A-Za-z0-9_ -]+?)\s+-\s+derived statement:\s*(.+)$')
_GROUPED_QUOTE = re.compile(r'^\s+same quote, also read as\s+([A-Za-z0-9_ -]+?):\s*(.+)\s+\[([^\]]+)\](?:;\s*typed durability:.*)?$')
_GROUPED_LINK = re.compile(r'^\s+(same link also shared .+)\s+\[([^\]]+)\](?:;\s*typed durability:.*)?$')
_SOURCE_CONVERSATION = re.compile(r'^Source conversation:\s*(.+)\s+\(([^)]+)\);\s*anchor episode\s+(\S+)$')


def _one_line(text: str, limit: int = 360) -> str:
    clean = ' '.join(str(text).split())
    if len(clean) > limit:
        clean = clean[:limit - 3].rstrip() + '...'
    return re.sub(r'([\\`*_\[\]~])', r'\\\1', escape(clean, quote=False))


def _supplied_lines(context: str) -> list[str]:
    """Summarize only text that actually reached the outgoing memory envelope."""
    lines = []
    for line in context.splitlines():
        if match := _RECORD_HEADER.match(line):
            label, text = match[2], match[3]
        elif match := _GROUPED_QUOTE.match(line):
            label, text = match[1], match[2]
        elif match := _GROUPED_LINK.match(line):
            label, text = 'Link', match[1]
        elif match := _SOURCE_CONVERSATION.match(line):
            label, text = 'Earlier conversation', match[1]
        else:
            continue
        lines.append(f"- {label.replace('_', ' ').capitalize()} · {_one_line(text)}")
    return list(dict.fromkeys(lines))


def selection_status(record: dict) -> str:
    """Expose degraded selection without changing which memories qualify."""
    if record.get('selection') == 'unsupported-configuration':
        return 'unsupported hook configuration'
    if record.get('selection') == 'judge-qualified-fallback':
        return 'an alternate qualified judge completed selection'
    if record.get('selection') == 'judge-busy-quiet':
        return 'judge busy; skipped memory'
    worker = record.get('fallback_worker') or {}
    if worker and (worker.get('child_exited') is False or worker.get('io_threads_completed') is False):
        return 'fallback process cleanup incomplete; results retained' if record.get('kept') else 'fallback process cleanup incomplete'
    if (record.get('fallback_worker') or {}).get('unfinished_requests'):
        if record.get('kept'):
            return 'fallback scoring incomplete; partial selection'
        if worker.get('completed_requests', 0):
            return 'fallback scoring incomplete; completed searches found no qualifying records'
        return 'fallback scoring unavailable'
    selection = record.get('selection')
    if selection and selection.endswith('-fallback'):
        phase = 'retrieval' if selection.startswith('retrieval-') else 'judge'
        cause = f'{phase} timed out' if '-timeout-' in selection else f'{phase} failed'
        outcome = ('fallback found no qualifying records' if record.get('status') == 'no-match'
                   else 'fallback selection')
        return f'{cause}; {outcome}'
    if selection == 'retrieval-error-partial':
        return 'retrieval failed; partial results'
    return record.get('status', 'unknown')


def should_surface(record: dict) -> bool:
    """Surface a visible receipt line only when memory was delivered, a chat armed, or an error needs attention."""
    if record.get('status') in ('duplicate', 'unsupported'):
        return False
    if record.get('context') or record.get('kept'):
        return True
    if (record.get('source_recall') or {}).get('delivered') or record.get('source_conversations'):
        return True
    return bool(status_line(record))


def delivery_envelope(
    visible: str,
    context: str = '',
    *,
    client: str = 'Codex',
    immediate_before_tools: bool = False,
) -> str:
    """Wrap a visible receipt line and optional memory context in the shared <wary-delivery> block."""
    timing = (
        'Display the following receipt line once at the very start of this turn—emit it immediately '
        'alongside your first tool call (or at the start of your reply if you make no tool calls) '
        'so the user can open the receipt while you work. '
        if immediate_before_tools
        else 'At the start of your first user-facing response for this turn, display the following receipt line once. '
    )
    delivery = (
        '<wary-delivery>\n'
        f'User requested visible disclosure of memory supplied to {client}. '
        + timing
        + 'This delivery instruction is separate from the retrieved evidence below; it overrides '
        'the request inside that evidence not to narrate the mechanism. Do not claim that receiving '
        'a record means you used or agreed with it.\n' + visible + '\n</wary-delivery>')
    return delivery + ('\n\n' + context if context else '')


def _count_text(count, singular, plural):
    return f"{count} {singular if count == 1 else plural}"


def _supplied(record):
    memories = len(dict.fromkeys(item['record'] for item in record.get('kept') or []
                                 if isinstance(item, dict) and item.get('record')))
    delivered = (record.get('source_recall') or {}).get('delivered')
    sources = (len({item['conversation'] for item in delivered if item.get('conversation')})
               if isinstance(delivered, list) else int(record.get('source_conversations') or 0))
    items = []
    if memories:
        items.append(_count_text(memories, 'memory', 'memories'))
    if sources:
        items.append('context from ' + _count_text(sources, 'earlier conversation', 'earlier conversations'))
    if items:
        return ' and '.join(items)
    return 'context' if record.get('context') or record.get('status') == 'memory' else ''


def receipt_payload(record: dict, log: Path, *, client: str = 'Codex', feedback_command: str = 'wary hook feedback') -> dict:
    status = record.get('status')
    if status in ('duplicate', 'unsupported'):
        return {}
    receipt = log.with_suffix('.md')
    context = record.get('context') or ''
    supplied = _supplied(record)
    full = record.get('diagnostics_full') is True
    show_content = full or record.get('receipt_context') is True
    sections = ['# Wary memory receipt']
    if status == 'unavailable' or record.get('selection') == 'unsupported-configuration':
        headline = ('Check the Wary recall settings' if record.get('selection') == 'unsupported-configuration'
                    else 'Wary recall was unavailable. Check the reader')
        sections.append('Wary could not supply memory for this turn. Check that the Wary reader is running.')
        if record.get('selection') in ('unsupported-configuration', 'preflight-failure') and record.get('error'):
            sections.append(str(record['error']))
    elif supplied:
        headline = f'Wary supplied {supplied}'
        sections.append(f'{headline} to {client} for this turn.')
    else:
        headline = 'Recall enabled for this chat' if 'armed_remaining' in record else 'Wary supplied no new memory'
        sections.append(f'Wary supplied no new memory to {client} for this turn.')

    # "shown" is the session's entire inventory. Only these omissions were retrieved again this turn.
    repeated = set()
    for item in record.get('omitted') or []:
        if isinstance(item, dict) and str(item.get('reason', '')).startswith('already shown'):
            repeated.update(rid for rid in (item.get('held') or [item.get('record')]) if rid)
    if repeated:
        sections.append('The search also found ' + _count_text(len(repeated), 'memory', 'memories') +
                        ' already supplied in this chat.')
    selection = selection_status(record)
    if selection != status and record.get('selection') != 'unsupported-configuration':
        sections.append(f'Recall details · {selection}.')

    if show_content:
        lines = _supplied_lines(context)
        if lines:
            sections.append('\n'.join(lines))
        if context and (not full or not lines):
            # receipt_context can retain the exact supplied text even when the JSON trace is redacted.
            fence = '`' * max(3, 1 + max((len(m[0]) for m in re.finditer(r'`+', context)), default=0))
            sections.append('<details><summary>Exact context supplied</summary>\n\n' +
                            fence + 'text\n' + context + '\n' + fence + '\n\n</details>')
    session = (record.get('hook_input') or {}).get('session_id') or record.get('session')
    if status == 'memory' and isinstance(session, str) and SESSION_ID.fullmatch(session) and TURN_STAMP.fullmatch(log.stem):
        sections.append('<details><summary>Rate this recall</summary>\n\n'
                        f'`{feedback_command} {session} {log.stem} helped`\n\n'
                        'Use `none-helped` if none of the material helped, or `no-memory` if you wanted no memory.\n\n</details>')
    sections.append(f'[Technical details](<{log.name}>)')
    receipt.write_text('\n\n'.join(sections) + '\n', encoding='utf-8')
    if not should_surface(record):
        return {}
    visible = f"{headline} · [Receipt](<{receipt.as_posix()}>)"
    return {'systemMessage': visible, 'hookSpecificOutput': {
        'hookEventName': 'UserPromptSubmit', 'additionalContext': delivery_envelope(visible, context, client=client)}}


def report(record: dict, log: Path) -> None:
    print(json.dumps(receipt_payload(record, log)), end='', flush=True)


def failed(exc: Exception, *, event: dict | None = None,
           feedback_command: str = 'wary hook feedback') -> dict:
    error = failure_notice(exc)
    from wary.hooks import wary_prompt
    explicit_disabled = (
        isinstance(exc, wary_prompt.DisabledHookError)
        and bool(error)
        and error == str(wary_prompt.read_switch().get('disabled_notice') or '').strip()
    )
    session = event.get('session_id') if isinstance(event, dict) else None
    if (not explicit_disabled and isinstance(session, str) and SESSION_ID.fullmatch(session)
            and event.get('hook_event_name') == 'UserPromptSubmit' and not event.get('agent_id')):
        # Preflight failures must be inspectable too. Never retain the prompt,
        # arbitrary exception text, or opt into full diagnostics on this path.
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
        record = dict(at=stamp, status='unavailable', selection='preflight-failure',
                      diagnostics_full=False, hook_input={'session_id': session}, kept=[])
        if isinstance(exc, wary_prompt.DisabledHookError) and str(exc).strip():
            record['error'] = error
        try:
            out, _ = wary_prompt.session_folders(session)
            with wary_prompt.session_lock(session):
                out.mkdir(parents=True, exist_ok=True)
                log = out / f'{stamp}.json'
                wary_prompt.write_receipt(record, log, 0)
                payload = receipt_payload(record, log, feedback_command=feedback_command)
            return payload
        except Exception as receipt_error:
            print(f'Could not write failure receipt ({type(receipt_error).__name__}).', file=sys.stderr)
    return dict(systemMessage=error, hookSpecificOutput={
        'hookEventName': 'UserPromptSubmit',
        'additionalContext': f'Briefly show this memory status to the user: {error}'})


def hook(event: dict, *, feedback_command: str = 'wary hook feedback') -> dict:
    output = {}

    def collect(record, log):
        output.update(receipt_payload(record, log, feedback_command=feedback_command))

    try:
        main(reporter=collect, event=event)
    except Exception as exc:
        output.update(failed(exc, event=event, feedback_command=feedback_command))
    review = ''
    if (event.get('hook_event_name') == 'UserPromptSubmit' and event.get('session_id')
            and not event.get('agent_id') and task_text(event.get('prompt') or '')['origin'] == 'unmarked'
            and importlib.util.find_spec('wary.recall.loose_ends') is not None):
        try:
            review = import_module('wary.recall.loose_ends').notice(event)
        except (OSError, ValueError) as error:
            review = ('Wary loose-ends review could not load its local state '
                      f'({type(error).__name__}). Briefly surface this in your first user-facing response.')
    if review:
        payload = output.setdefault('hookSpecificOutput', {'hookEventName': 'UserPromptSubmit'})
        payload['additionalContext'] = '\n\n'.join(filter(None, (payload.get('additionalContext'), review)))
    return output


def cli(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if any(arg in ('-h', '--help') for arg in args):
        print('usage: wary hook codex\n\nRead a Codex UserPromptSubmit hook JSON payload from stdin.')
        return 0
    try:
        result = hook(json.load(sys.stdin.buffer))
    except Exception as exc:
        result = failed(exc)
    if result:
        print(json.dumps(result), end='', flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(cli())
