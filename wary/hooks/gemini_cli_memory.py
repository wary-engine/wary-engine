"""Gemini CLI BeforeAgent hook adapter: shared Wary retrieval, inspectable receipt, and BeforeAgent output.

Reuses wary_prompt.hook_main() for retrieval, switch handling, and retention, and codex_memory for
the shared Markdown receipt and <wary-delivery> envelope. Always fails open (exit 0, protocol JSON
alone on stdout) so hook errors or an unreachable MCP reader never block a user prompt.
"""
from __future__ import annotations

from datetime import datetime, timezone
from importlib import import_module
import importlib.util
import json
from pathlib import Path
import sys

if __package__:
    from wary.intake import owner
    from .codex_memory import delivery_envelope, receipt_payload, selection_status, should_surface
    from .wary_prompt import ROOT, SESSION_ID, TURN_STAMP, failure_notice, hook_main as main, status_line, task_text
else:
    _pkg_parent = str(Path(__file__).resolve().parents[2])
    if _pkg_parent not in sys.path:
        sys.path.insert(0, _pkg_parent)
    from wary.intake import owner
    from wary.hooks.codex_memory import delivery_envelope, receipt_payload, selection_status, should_surface
    from wary.hooks.wary_prompt import ROOT, SESSION_ID, TURN_STAMP, failure_notice, hook_main as main, status_line, task_text

__all__ = (
    'ROOT',
    'cli',
    'delivery_envelope',
    'failed',
    'hook',
    'receipt_payload',
    'selection_status',
    'should_surface',
)


def _as_before_agent(payload: dict) -> dict:
    """Translate the shared receipt payload envelope to Gemini CLI's BeforeAgent hookEventName."""
    if not payload:
        return {}
    out = dict(payload)
    hso = out.get('hookSpecificOutput')
    if isinstance(hso, dict):
        updated = dict(hso)
        updated['hookEventName'] = 'BeforeAgent'
        out['hookSpecificOutput'] = updated
    return out


def failed(
    exc: Exception,
    *,
    event: dict | None = None,
    feedback_command: str = 'wary hook feedback',
) -> dict:
    """Build a fail-open BeforeAgent notice and write a privacy-safe failure receipt when session is valid."""
    error = failure_notice(exc)
    from wary.hooks import wary_prompt

    explicit_disabled = False
    if isinstance(exc, wary_prompt.DisabledHookError) and bool(error):
        try:
            explicit_disabled = error == str(wary_prompt.read_switch().get('disabled_notice') or '').strip()
        except Exception:  # noqa: BLE001
            explicit_disabled = False
    session = event.get('session_id') if isinstance(event, dict) else None
    if (
        not explicit_disabled
        and isinstance(event, dict)
        and isinstance(session, str)
        and SESSION_ID.fullmatch(session)
        and event.get('hook_event_name') == 'BeforeAgent'
        and not event.get('agent_id')
    ):
        # Preflight failures stay inspectable without retaining prompts or opting into full diagnostics.
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
        record = dict(
            at=stamp,
            status='unavailable',
            selection='preflight-failure',
            diagnostics_full=False,
            hook_input={'session_id': session},
            kept=[],
        )
        if isinstance(exc, wary_prompt.DisabledHookError) and str(exc).strip():
            record['error'] = error
        try:
            out, _ = wary_prompt.session_folders(session)
            with wary_prompt.session_lock(session):
                out.mkdir(parents=True, exist_ok=True)
                log = out / f'{stamp}.json'
                wary_prompt.write_receipt(record, log, 0)
                payload = _as_before_agent(
                    receipt_payload(record, log, client='Gemini CLI', feedback_command=feedback_command)
                )
            return payload
        except Exception as receipt_error:
            print(f'Could not write failure receipt ({type(receipt_error).__name__}).', file=sys.stderr)
    return {
        'systemMessage': error,
        'hookSpecificOutput': {
            'hookEventName': 'BeforeAgent',
            'additionalContext': f'Briefly show this memory status to the user: {error}',
        },
    }


def hook(event: dict, *, feedback_command: str = 'wary hook feedback') -> dict:
    """Process one Gemini CLI BeforeAgent event dict and return BeforeAgent hook output JSON."""
    if not isinstance(event, dict):
        return {}
    if event.get('hook_event_name') != 'BeforeAgent' or event.get('agent_id') or not event.get('session_id'):
        return {}

    translated = dict(event)
    translated['hook_event_name'] = 'UserPromptSubmit'
    output: dict = {}

    def collect(record: dict, log: Path) -> None:
        payload = _as_before_agent(
            receipt_payload(record, log, client='Gemini CLI', feedback_command=feedback_command)
        )
        if payload:
            output.update(payload)

    try:
        main(reporter=collect, event=translated)
    except Exception as exc:
        output.update(failed(exc, event=event, feedback_command=feedback_command))
    review = ''
    hook_off = (owner.env('HOOK_ENABLED') or '').strip().lower() in ('0', 'false', 'off', 'no')
    loose_ends_off = (owner.env('LOOSE_ENDS_HOOK') or '').strip().lower() in ('0', 'false', 'off', 'no')
    if (
        not hook_off
        and not loose_ends_off
        and task_text(event.get('prompt') or '')['origin'] == 'unmarked'
        and importlib.util.find_spec('wary.recall.loose_ends') is not None
    ):
        try:
            review = import_module('wary.recall.loose_ends').notice(translated)
        except (OSError, ValueError, KeyError, TypeError) as error:
            review = (
                'Wary loose-ends review could not load its local state '
                f'({type(error).__name__}). Briefly surface this in your first user-facing response.'
            )
    if review:
        payload = output.setdefault('hookSpecificOutput', {'hookEventName': 'BeforeAgent'})
        payload['additionalContext'] = '\n\n'.join(filter(None, (payload.get('additionalContext'), review)))
    return output


def cli(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if any(arg in ('-h', '--help') for arg in args):
        print('usage: wary hook gemini-cli\n\nRead a Gemini CLI BeforeAgent hook JSON payload from stdin.')
        return 0
    event: dict | None = None
    try:
        loaded = json.load(sys.stdin.buffer)
        if isinstance(loaded, dict):
            event = loaded
            result = hook(loaded)
        else:
            result = {}
    except Exception as exc:
        result = failed(exc, event=event)
    if result:
        print(json.dumps(result), end='', flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(cli())
