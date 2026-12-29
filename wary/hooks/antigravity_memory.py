"""Antigravity lifecycle hook adapter: shared Wary Engine retrieval, receipt generation, and visible delivery.

Reuses wary_prompt.hook_main() for retrieval and retention and codex_memory for the shared Markdown receipt
(plus legacy <wary-delivery> envelope when WARY_ANTIGRAVITY_DELIVERY=envelope). By default, visible receipts
and SessionStart notices are delivered via Antigravity's native `metadata.user_markdown` field so the UI
renders them inline without injecting a receipt-display instruction into model context. Handles both
SessionStart (morning review notice) and PreInvocation (per-turn memory injection). Because Antigravity fires
PreInvocation before every model call in a tool loop, scan backwards through the transcript so memory retrieval
runs once per user prompt and skips mid-turn tool continuations (even when tool outputs exceed 256 KB) and
subagent sessions.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys

if __package__:
    from .codex_memory import delivery_envelope, receipt_payload, selection_status, should_surface
    from .wary_prompt import TAIL, _load_module, antigravity_user_text, failure_notice, hook_main as main, status_line
else:
    _pkg_parent = str(Path(__file__).resolve().parents[2])
    if _pkg_parent not in sys.path:
        sys.path.insert(0, _pkg_parent)
    from wary.hooks.codex_memory import delivery_envelope, receipt_payload, selection_status, should_surface
    from wary.hooks.wary_prompt import TAIL, _load_module, antigravity_user_text, failure_notice, hook_main as main, status_line

antigravity_worker_kind = _load_module('case_studies').antigravity_worker_kind
owner = _load_module('owner')


def _use_envelope() -> bool:
    """Return True when explicitly configured for legacy <wary-delivery> text envelopes."""
    return (owner.env('ANTIGRAVITY_DELIVERY') or '').strip().lower() in ('envelope', 'legacy', 'text')


def _is_empty_system_step(entry: dict) -> bool:
    """Return True for a metadata-only SYSTEM_MESSAGE (e.g. native user_markdown SessionStart step)."""
    return entry.get('type') == 'SYSTEM_MESSAGE' and not str(entry.get('content') or '').strip()


_WARY_MEMORY_OPEN_RE = re.compile(r'(?m)^<wary-memory\b')
_PREINVOCATION_PREFIX = 'The following system message was injected by a PreInvocation hook:'


def _is_wary_memory_step(entry: dict) -> bool:
    """Return True for a PreInvocation-injected <wary-memory> SYSTEM_MESSAGE step."""
    if entry.get('type') != 'SYSTEM_MESSAGE':
        return False
    src = entry.get('source')
    if src and src != 'SYSTEM_SDK':
        return False
    content = str(entry.get('content') or '')
    if not _WARY_MEMORY_OPEN_RE.search(content):
        return False
    if src == 'SYSTEM_SDK':
        return True
    stripped = content.lstrip()
    return stripped.startswith(_PREINVOCATION_PREFIX) or '<SYSTEM_MESSAGE>\n' + _PREINVOCATION_PREFIX in stripped


def _trace_enabled() -> bool:
    return (owner.env('ANTIGRAVITY_HOOK_TRACE') or '').strip().lower() in ('1', 'true', 'yes', 'on')


def _safe_token_tag(token: str) -> str:
    """Strip any prompt text from a dedup/skip token before writing a prompt-free diagnostic trace."""
    if not token:
        return ''
    parts = token.split(':', 2)
    if parts[0] in ('step', 'after', 'mid-turn') and len(parts) >= 2:
        return f'{parts[0]}:{parts[1]}'
    if parts[0] in ('no-tx', 'new-tx', 'empty-tx', 'err-tx'):
        return parts[0]
    return parts[0][:48]


def _step_seen_marker(session: str, dedup_token: str) -> Path | None:
    """Return a session-scoped `.seen` marker path for an Antigravity `step:` dedup token."""
    if not dedup_token.startswith('step:'):
        return None
    try:
        from wary.hooks import wary_prompt
        if not wary_prompt.SESSION_ID.fullmatch(session):
            return None
        out, _ = wary_prompt.session_folders(session)
        digest = hashlib.sha256(f'{session}\0antigravity\0{dedup_token}'.encode('utf-8')).hexdigest()[:24]
        return out / f'{digest}.seen'
    except (OSError, ValueError):
        return None


def _write_hook_trace(
    *,
    event: str,
    session: str,
    payload: dict | None,
    has_input: bool,
    recovered: bool,
    should_run: bool,
    reason: str,
    prompt_id: str | None = None,
) -> None:
    """Append one opt-in prompt-free JSONL line when WARY_ANTIGRAVITY_HOOK_TRACE=1 (fail-open)."""
    if not _trace_enabled():
        return
    try:
        from wary.hooks import wary_prompt
        trace_path = wary_prompt.MEMORY / 'antigravity-trace.jsonl'
        trace_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            'at': datetime.now(timezone.utc).isoformat(),
            'event': event,
            'session': session,
            'invocation_num': (payload or {}).get('invocationNum'),
            'initial_num_steps': (payload or {}).get('initialNumSteps'),
            'has_input': has_input,
            'recovered_from_transcript': recovered,
            'should_run': should_run,
            'reason': _safe_token_tag(reason),
            'prompt_id': prompt_id,
        }
        with trace_path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(entry, ensure_ascii=False) + '\n')
    except Exception:  # noqa: BLE001 - tracing must never break the hook
        pass


def _system_step(text: str, *, user_markdown: str | None = None) -> dict:
    """Build an Antigravity injectSteps payload.

    By default, visible receipts and status notices are passed via `metadata.user_markdown` so
    Antigravity renders them inline for the user without injecting a receipt-display instruction
    into model context (which triggers Gemini's thought summarizer to hallucinate blocked prompt
    injections). Antigravity fixed the `proto_utils.go` `metadata` panic in v1.5.29; set
    `WARY_ANTIGRAVITY_DELIVERY=envelope` on older unpatched builds to omit `metadata` and fall
    back to the `<wary-delivery>` text wrapper.
    """
    step: dict = {'systemMessage': text}
    if user_markdown:
        step['metadata'] = {'user_markdown': user_markdown}
    return {'injectSteps': [{'systemMessage': step}]}


def _iter_transcript_lines_reverse(stream, size: int):
    """Yield complete non-empty JSONL lines from the end of stream backwards in TAIL blocks."""
    end = size
    carry = b''
    while end > 0:
        start = max(0, end - TAIL)
        stream.seek(start)
        block = stream.read(end - start) + carry
        lines = block.split(b'\n')
        carry = lines.pop(0) if start > 0 else b''
        for line in reversed(lines):
            if line.strip():
                yield line
        end = start
    if carry.strip():
        yield carry


def _review_snapshot_notice(loose_ends, state: Path, *, label: str = 'Loose-ends review') -> str | None:
    review_path = state / 'review.json'
    if not review_path.is_file():
        return None
    snap = json.loads(review_path.read_text(encoding='utf-8'))
    if not isinstance(snap, dict) or not isinstance(snap.get('at'), str) or not isinstance(snap.get('items'), list):
        raise ValueError('review.json is invalid')
    written = datetime.fromisoformat(snap['at'])
    now = datetime.now(written.tzinfo or timezone.utc)
    review_date = (written.astimezone().date() if written.tzinfo else written.date()).isoformat()
    report_path = state / 'review.md'
    if now - written > loose_ends.MAX_AGE:
        return f"{label} is stale: last written {review_date}. Report: {report_path}"
    today = date.today()
    open_count = 0
    closed_count = 0
    gap_count = 0
    for item in snap['items']:
        if not isinstance(item, dict):
            continue
        action = loose_ends.action_for(state, item)
        if loose_ends.actionable(item, action, today):
            open_count += 1
        elif item.get('status') == 'settled' or action.get('action') in ('settle', 'dismiss'):
            closed_count += 1
        elif item.get('status') in ('recheck', 'unavailable') and not (
            action.get('action') == 'defer' and date.fromisoformat(action['until']) > today
        ):
            gap_count += 1
    if open_count:
        extra = f", {gap_count} need recheck" if gap_count else ''
        return f"{label} {review_date}: {open_count} big, 0 little open, {closed_count} closed{extra}. {report_path}"
    if gap_count:
        return f"{label} {review_date}: {gap_count} workstream item(s) need an evidence recheck. {report_path}"
    return None


def _session_start_is_worker(payload: dict | None) -> bool:
    if not isinstance(payload, dict):
        return False
    raw_input = str(payload.get('lastUserInput') or payload.get('prompt') or '')
    if raw_input and antigravity_worker_kind({'type': 'USER_INPUT', 'content': raw_input}):
        return True
    transcript = payload.get('transcriptPath') or payload.get('transcript_path')
    if transcript:
        path = Path(transcript)
        if path.is_file():
            try:
                with path.open('rb') as stream:
                    for raw_line in stream:
                        if not raw_line.strip():
                            continue
                        obj = json.loads(raw_line)
                        if antigravity_worker_kind(obj):
                            return True
                        break
            except (OSError, ValueError):
                pass
    return False


def _claim_session_start_offer(state: Path, session: str, lines: list[str]) -> bool:
    """Atomically claim today's SessionStart notice once per status signature."""
    day = date.today().isoformat()
    markers = state / 'review-offers'
    try:
        markers.mkdir(parents=True, exist_ok=True)
        signature = '|'.join(['antigravity-session-start', day, *lines])
        marker = markers / f'{day}-{hashlib.sha256(signature.encode("utf-8")).hexdigest()[:16]}.json'
        with marker.open('x', encoding='utf-8') as stream:
            json.dump(
                {'at': datetime.now(timezone.utc).isoformat(), 'session': session, 'lines': lines},
                stream,
            )
        return True
    except FileExistsError:
        return False
    except OSError:
        return True


def session_start_notice(payload: dict | None = None) -> dict:
    """Loose-ends review notice for Antigravity SessionStart (metadata.user_markdown by default; envelope omits metadata)."""
    if (owner.env('HOOK_ENABLED') or '').strip().lower() in ('off', '0', 'false', 'no'):
        return {}
    if (owner.env('LOOSE_ENDS_HOOK') or '').strip().lower() in ('off', '0', 'false', 'no'):
        return {}
    if _session_start_is_worker(payload):
        return {}
    try:
        loose_ends = _load_module('loose_ends')
        state = loose_ends.state_dir()
    except Exception:
        return {}
    latest = state / 'latest.json'
    review = state / 'review.json'
    if not latest.is_file() and not review.is_file():
        return {}
    lines: list[str] = []
    try:
        if latest.is_file():
            s = json.loads(latest.read_text(encoding='utf-8'))
            if not isinstance(s, dict):
                raise ValueError('latest.json is not an object')
            if s.get('failed'):
                lines.append(f"Loose-ends review {s.get('date')} FAILED: {s['failed']}. Report: {s.get('report')}")
            elif isinstance(s.get('big'), int) and isinstance(s.get('little'), int):
                if not isinstance(s.get('date'), str) or s['date'] < (date.today() - timedelta(days=1)).isoformat():
                    lines.append(f"Loose-ends review is stale: last written {s.get('date')}. Report: {s.get('report')}")
                    if Path(str(s.get('report') or '')).name != 'review.md':
                        snap_msg = _review_snapshot_notice(loose_ends, state, label='Workstream review')
                        if snap_msg:
                            lines.append(snap_msg)
                elif s.get('big') or s.get('little'):
                    lines.append(
                        f"Loose-ends review {s['date']}: {s['big']} big, {s['little']} little open, "
                        f"{s.get('closed', 0)} closed. {s.get('report')}"
                    )
                    if Path(str(s.get('report') or '')).name != 'review.md':
                        snap_msg = _review_snapshot_notice(loose_ends, state, label='Workstream review')
                        if snap_msg:
                            lines.append(snap_msg)
                else:
                    snap_msg = _review_snapshot_notice(loose_ends, state)
                    if snap_msg:
                        lines.append(snap_msg)
            else:
                snap_msg = _review_snapshot_notice(loose_ends, state)
                if snap_msg:
                    lines.append(snap_msg)
                elif isinstance(s.get('date'), str) and s['date'] < (date.today() - timedelta(days=1)).isoformat():
                    lines.append(f"Loose-ends review is stale: last written {s.get('date')}. Report: {s.get('report')}")
        else:
            snap_msg = _review_snapshot_notice(loose_ends, state)
            if snap_msg:
                lines.append(snap_msg)
    except (OSError, ValueError):
        lines.append('Loose-ends review state is unreadable. Check Wary loose-ends status.')
    if not lines:
        return {}
    session = str((payload or {}).get('conversationId') or (payload or {}).get('session_id') or '')
    if session and not _claim_session_start_offer(state, session, lines):
        return {}
    notice = '\n'.join(lines)
    if _use_envelope():
        return _system_step(
            '<wary-delivery>\n'
            'Wary morning review status — include these lines once at the top of this turn '
            '(alongside your first tool call, or at the start of your reply if you make no '
            'tool calls):\n' + notice + '\n</wary-delivery>'
        )
    return _system_step('', user_markdown=notice)


def inspect_antigravity_transcript(transcript: str | None, prompt: str, *, raw_input: str | None = None) -> tuple[bool, str]:
    """Return (should_run, dedup_token) for an Antigravity PreInvocation call.

    Skips:
    - Subagents and headless workers, including an invocation arriving before its transcript.
    - Mid-turn tool continuations or background/subagent wakeups (where the latest entry is GENERIC,
      PLANNER_RESPONSE, or SYSTEM_MESSAGE and the latest USER_INPUT in the transcript already matches prompt).
    """
    worker_kind = antigravity_worker_kind({'type': 'USER_INPUT', 'content': prompt if raw_input is None else raw_input})
    if worker_kind:
        return False, worker_kind
    if not transcript:
        return True, f'no-tx:{prompt}'
    path = Path(transcript)
    if not path.exists():
        return True, f'new-tx:{prompt}'
    try:
        size = path.stat().st_size
        with path.open('rb') as stream:
            checked_head = 0
            for raw_line in stream:
                if not raw_line.strip():
                    continue
                try:
                    head_obj = json.loads(raw_line)
                except ValueError:
                    break
                worker_kind = antigravity_worker_kind(head_obj)
                if worker_kind:
                    return False, worker_kind
                checked_head += 1
                is_hook_head = (
                    head_obj.get('type') == 'SYSTEM_MESSAGE'
                    and (
                        '<wary-delivery>' in str(head_obj.get('content') or '')
                        or _is_empty_system_step(head_obj)
                    )
                )
                if not is_hook_head or checked_head >= 3:
                    break

            last_entry = None
            last_user = None
            answered_after_last_user = False
            for line in _iter_transcript_lines_reverse(stream, size):
                if last_entry is None:
                    try:
                        candidate = json.loads(line)
                    except ValueError:
                        continue
                    # Native user_markdown-only SessionStart steps carry no `content` for the model;
                    # do not let them mask the preceding Turn-1 USER_INPUT as a mid-turn continuation.
                    if _is_empty_system_step(candidate):
                        continue
                    last_entry = candidate
                    if last_entry.get('type') == 'USER_INPUT' and last_entry.get('source') == 'USER_EXPLICIT':
                        last_user = last_entry
                        break
                    if last_entry.get('type') == 'PLANNER_RESPONSE' or _is_wary_memory_step(last_entry):
                        answered_after_last_user = True
                    continue
                if (b'"USER_INPUT"' not in line
                        and b'"PLANNER_RESPONSE"' not in line
                        and b'wary-memory' not in line):
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if obj.get('type') == 'USER_INPUT' and obj.get('source') == 'USER_EXPLICIT':
                    last_user = obj
                    break
                if obj.get('type') == 'PLANNER_RESPONSE' or _is_wary_memory_step(obj):
                    answered_after_last_user = True
        if last_entry is None:
            return True, f'empty-tx:{prompt}'
        last_user_req = (antigravity_user_text(last_user.get('content') or '', include_mentions=False) or '') if last_user else ''
        last_user_text = (antigravity_user_text(last_user.get('content') or '') or '') if last_user else ''
        norm_prompt = (antigravity_user_text(raw_input if raw_input is not None else prompt, include_mentions=False) or prompt).strip()

        if last_entry.get('type') == 'USER_INPUT' and last_entry.get('source') == 'USER_EXPLICIT':
            step_idx = last_entry.get('step_index', 0)
            return True, f'step:{step_idx}:{norm_prompt}'

        # Latest transcript step is GENERIC, PLANNER_RESPONSE, or SYSTEM_MESSAGE.
        # Compare request text without `<ADDITIONAL_METADATA>` skill/mention expansions so slash commands
        # and `@`-mentions do not re-trigger memory retrieval on mid-turn tool continuations.
        if last_user is not None and norm_prompt in (last_user_req.strip(), last_user_text.strip()):
            step_idx = last_user.get('step_index', 0)
            if not answered_after_last_user:
                # Queued/interleaved USER_INPUT followed only by a finishing GENERIC tool result
                # or async task SYSTEM_MESSAGE has not been answered by the model or served memory yet.
                return True, f'step:{step_idx}:{norm_prompt}'
            return False, f'mid-turn:{step_idx}'

        prev_step = last_user.get('step_index', -1) if last_user is not None else -1
        return True, f'after:{prev_step}:{norm_prompt}'
    except OSError:
        return True, f'err-tx:{prompt}'


def report(record: dict, log: Path) -> None:
    if record.get('status') in ('duplicate', 'unsupported'):
        sys.stdout.write('{}')
        sys.stdout.flush()
        return
    context = record.get('context') or ''
    count = len(record.get('kept') or [])
    delivered_sources = (record.get('source_recall') or {}).get('delivered') or []
    sources = len(delivered_sources) if delivered_sources else int(record.get('source_conversations') or 0)
    returned = f'{count} records'
    if sources:
        returned += f" + {sources} source conversation{'s' if sources != 1 else ''}"
    receipt_payload(record, log, client='Antigravity')
    if not should_surface(record):
        sys.stdout.write('{}')
        sys.stdout.flush()
        return
    receipt = log.with_suffix('.md')
    show_content = record.get('diagnostics_full') is True or record.get('receipt_context') is True
    label = 'View injected context' if show_content else 'View memory receipt'
    visible = f"Memory: {returned} ({selection_status(record)}) · [{label}]({receipt.resolve().as_uri()})"
    if status := status_line(record):
        visible += ' · ' + status
    if _use_envelope():
        output = _system_step(
            delivery_envelope(visible, context, client='Antigravity', immediate_before_tools=True)
        )
    else:
        output = _system_step(context, user_markdown=visible)
    sys.stdout.write(json.dumps(output))
    sys.stdout.flush()


def _latest_explicit_user_content(transcript: str) -> str | None:
    """Return the latest unanswered explicit USER_INPUT step's raw content, or None if already answered."""
    if not transcript:
        return None
    path = Path(transcript)
    if not path.is_file():
        return None
    try:
        with path.open('rb') as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            for line in _iter_transcript_lines_reverse(stream, size):
                if (b'"USER_INPUT"' not in line
                        and b'"PLANNER_RESPONSE"' not in line
                        and b'wary-memory' not in line):
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if _is_empty_system_step(entry):
                    continue
                if entry.get('type') == 'PLANNER_RESPONSE' or _is_wary_memory_step(entry):
                    return None
                if entry.get('type') == 'USER_INPUT' and entry.get('source') == 'USER_EXPLICIT':
                    raw_content = entry.get('content')
                    return raw_content if isinstance(raw_content, str) and raw_content.strip() else None
    except OSError:
        return None
    return None


def _current_step_id(payload: dict, dedup_token: str) -> str | None:
    """Return the current Antigravity USER_INPUT step_index as a prompt_id when available."""
    raw_step = payload.get('stepIndex')
    if raw_step is None:
        raw_step = payload.get('step_index')
    if raw_step is not None and str(raw_step).strip():
        return str(raw_step).strip()
    if dedup_token.startswith('step:'):
        parts = dedup_token.split(':', 2)
        if len(parts) >= 2 and parts[1].strip():
            return parts[1].strip()
    return None


def run(*, session_holder: dict | None = None) -> None:
    def _emit_stdout(text: str) -> None:
        if session_holder is not None:
            session_holder['emitted'] = True
        sys.stdout.write(text)
        sys.stdout.flush()

    raw = sys.stdin.buffer.read().decode('utf-8')
    if not raw.strip():
        _emit_stdout('{}')
        return
    payload = json.loads(raw)
    hook_event = payload.get('hookEventName') or payload.get('hook_event_name') or ''
    if hook_event == 'SessionStart':
        _emit_stdout(json.dumps(session_start_notice(payload)))
        return
    if hook_event != 'PreInvocation':
        _emit_stdout('{}')
        return
    if (owner.env('HOOK_ENABLED') or '').strip().lower() in ('0', 'false', 'off', 'no'):
        _emit_stdout('{}')
        return
    session = str(payload.get('conversationId') or payload.get('session_id') or '')
    if session_holder is not None and session:
        session_holder['session'] = session
    raw_input = str(payload.get('lastUserInput') or payload.get('prompt') or '')
    has_input = bool(raw_input.strip())
    prompt = antigravity_user_text(raw_input) or raw_input.strip()
    transcript = payload.get('transcriptPath') or payload.get('transcript_path')
    recovered = False
    if not prompt and transcript:
        latest_raw = _latest_explicit_user_content(str(transcript))
        if latest_raw:
            raw_input = latest_raw
            prompt = antigravity_user_text(latest_raw) or ''
            recovered = bool(prompt)
    if not session or not prompt:
        _write_hook_trace(
            event=hook_event, session=session, payload=payload,
            has_input=has_input, recovered=recovered, should_run=False,
            reason='missing-session' if not session else 'empty-prompt',
        )
        _emit_stdout('{}')
        return
    should_run, dedup_token = inspect_antigravity_transcript(transcript, prompt, raw_input=raw_input)
    step_marker = _step_seen_marker(session, dedup_token) if should_run else None
    if should_run and step_marker is not None and step_marker.is_file():
        _write_hook_trace(
            event=hook_event, session=session, payload=payload,
            has_input=has_input, recovered=recovered, should_run=False,
            reason=f'already-seen:{_safe_token_tag(dedup_token)}',
            prompt_id=_current_step_id(payload, dedup_token),
        )
        _emit_stdout('{}')
        return
    prompt_id = _current_step_id(payload, dedup_token) if should_run else None
    _write_hook_trace(
        event=hook_event, session=session, payload=payload,
        has_input=has_input, recovered=recovered, should_run=should_run,
        reason=dedup_token, prompt_id=prompt_id,
    )
    if not should_run:
        _emit_stdout('{}')
        return
    normalized_event = {
        'hook_event_name': 'UserPromptSubmit',
        'session_id': session,
        'prompt': prompt,
        'transcript_path': transcript,
        # The native dedup key includes prompt text. Persist only an opaque turn identifier.
        'turn_id': hashlib.sha256(dedup_token.encode('utf-8')).hexdigest()[:24],
        **({'prompt_id': prompt_id} if prompt_id is not None else {}),
        'cwd': payload.get('cwd'),
        'model': payload.get('modelName'),
    }
    state = {'emitted': False}

    def wrapped_report(record: dict, log: Path) -> None:
        if step_marker is not None and record.get('status') != 'unavailable':
            try:
                step_marker.parent.mkdir(parents=True, exist_ok=True)
                step_marker.touch()
            except OSError:
                pass
        report(record, log)
        state['emitted'] = True
        if session_holder is not None:
            session_holder['emitted'] = True

    main(reporter=wrapped_report, event=normalized_event, dedup_token=dedup_token)
    if not state['emitted']:
        _emit_stdout('{}')


def failed(exc: Exception, *, session: str | None = None) -> dict:
    """Record a minimal prompt-free unavailable receipt when Antigravity PreInvocation fails early."""
    error = failure_notice(exc)
    from wary.hooks import wary_prompt
    explicit_disabled = False
    if isinstance(exc, wary_prompt.DisabledHookError) and bool(error):
        try:
            explicit_disabled = error == str(wary_prompt.read_switch().get('disabled_notice') or '').strip()
        except Exception:  # noqa: BLE001
            explicit_disabled = False
    if not explicit_disabled and isinstance(session, str) and wary_prompt.SESSION_ID.fullmatch(session):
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
                receipt_payload(record, log, client='Antigravity')
            receipt = log.with_suffix('.md')
            visible = f"Memory: unavailable (preflight-failure) · [View memory receipt]({receipt.resolve().as_uri()})"
            if _use_envelope():
                return _system_step(
                    delivery_envelope(visible, '', client='Antigravity', immediate_before_tools=True)
                )
            return _system_step('', user_markdown=visible)
        except Exception as receipt_error:
            print(f'Could not write failure receipt ({type(receipt_error).__name__}).', file=sys.stderr)
    if _use_envelope():
        return _system_step(
            '<wary-delivery>\n'
            'Wary memory status — include this line at the start of your reply:\n'
            f'Memory delivery status: {error}\n</wary-delivery>'
        )
    return _system_step('', user_markdown=f'Memory delivery status: {error}')


def cli(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if any(arg in ('-h', '--help') for arg in args):
        print('usage: wary hook antigravity\n\nRead an Antigravity PreInvocation/SessionStart hook JSON payload from stdin.')
        return 0
    holder: dict = {'session': None, 'emitted': False}
    try:
        run(session_holder=holder)
    except Exception as exc:  # noqa: BLE001
        if not holder.get('emitted') and not getattr(sys.stdout, 'wrote', False):
            sys.stdout.write(json.dumps(failed(exc, session=holder.get('session'))))
            sys.stdout.flush()
        else:
            print(f'wary hook antigravity post-emit error ({type(exc).__name__}).', file=sys.stderr)
    return 0


if __name__ == '__main__':
    raise SystemExit(cli())
