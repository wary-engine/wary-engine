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
    from .wary_prompt import ROOT, SESSION_ID, TURN_STAMP, failure_notice, hook_main as main, owner, status_line, task_text
else:
    _pkg_parent = str(Path(__file__).resolve().parents[2])
    if _pkg_parent not in sys.path:
        sys.path.insert(0, _pkg_parent)
    from wary.hooks.wary_prompt import ROOT, SESSION_ID, TURN_STAMP, failure_notice, hook_main as main, owner, status_line, task_text

_RECORD_HEADER = re.compile(r'^\[([^\]]+)\]\s+([A-Za-z0-9_ -]+?)\s+-\s+derived statement:\s*(.+)$')
_GROUPED_QUOTE = re.compile(r'^\s+same quote, also read as\s+([A-Za-z0-9_ -]+?):\s*(.+)\s+\[([^\]]+)\](?:;\s*typed durability:.*)?$')
_GROUPED_LINK = re.compile(r'^\s+(same link also shared .+)\s+\[([^\]]+)\](?:;\s*typed durability:.*)?$')
_SOURCE_CONVERSATION = re.compile(r'^Source conversation:\s*(.+)\s+\(([^)]+)\);\s*anchor episode\s+(\S+)$')
_PASSAGE_HEADER = re.compile(r'^\[passage\s+([^\]]+)\]\s+"(.+?)"\s+(\S+)\s*(.*)$')
_ARTIFACT_HEADER = re.compile(r'^\[artifact passage\s+([^\]]+)\]\s+(.+)$')
_DECIDED_LINE = re.compile(
    r'^\s+decided by\s+(.+?)\s+at\s+([^;]+);\s*proposed by\s+(.+?)\s*\(([^)]+)\);\s*stance at end of source:\s*(.+)$'
)
_ACTOR_LINE = re.compile(r'^\s+actor\s+(.+?)\s*\(([^)]+)\);\s*stance at end of source:\s*(.+)$')
_ACTOR_UNKNOWN_LINE = re.compile(r'^\s+actor not established;\s*stance at end of source:\s*(.+)$')
_SOURCE_LINE = re.compile(r'^\s+source:\s*(.+?),\s*valid_at\s*(.+)$')
_EVIDENCE_PREFIX = re.compile(r'^\s+evidence(?:\s+\[[^\]]+\])?:\s*(.+)$')
_EVIDENCE_BODY = re.compile(
    r'^(.*?)(?:,\s*([^,]+?)\s+\[msg\s+(\d+)\])?,\s*(verbatim|not verbatim(?:\s*\(scrubbed\))?):\s*"(.*)$',
    flags=re.DOTALL,
)
_CHANGE_LINE = re.compile(
    r'^\s+(?:changes:|(?:replaced by|refined by|suspended by|replaces|refines|suspends)\b)(.+)$'
)
_TIER_PREFIXES = (
    ('These directly address the topic at hand:', 'Direct'),
    ('Other decisions and corrections ', 'Same subject'),
    ('These are not about this turn directly:', 'Similar precedent'),
    ('Context for understanding this exchange:', 'Similar precedent'),
)
_SECTION_STOP_PREFIXES = (
    'Wary Engine retrieved these accepted memory records',
    'Need more:',
    'Also matched but left out for space',
    'Source turns for factual recall.',
    'Source messages matching the words',
    'Saved articles whose text matches',
    'Artifacts whose text matches',
)


def _one_line(text: str, limit: int = 360) -> str:
    clean = ' '.join(str(text).split())
    if len(clean) > limit:
        clean = clean[:limit - 3].rstrip() + '...'
    return re.sub(r'([\\`*_\[\]~])', r'\\\1', escape(clean, quote=False))


def _summary_text(text: str, limit: int = 240) -> str:
    clean = ' '.join(str(text).split())
    if len(clean) > limit:
        clean = clean[:limit - 3].rstrip() + '...'
    return escape(clean, quote=False)


def _safe_blockquote(text: str, *, prefix: str = '', quoted: bool = True) -> str:
    # Neutralize raw HTML details/summary tags inside quoted source bytes so they cannot close a receipt card.
    safe = re.sub(r'<(/?(?:details|summary)\b)', r'&lt;\1', str(text), flags=re.IGNORECASE)
    body = f'"{safe}"' if quoted else safe
    if prefix:
        body = f'{prefix}{body}'
    return '\n'.join('> ' + line if line else '>' for line in body.splitlines())


def _safe_inline(text: str) -> str:
    clean = ' '.join(str(text).split())
    return re.sub(r'<(/?(?:details|summary)\b)', r'&lt;\1', clean, flags=re.IGNORECASE)


def _unwrap_memory_lines(context: str) -> list[str]:
    raw_lines = context.splitlines()
    if raw_lines and raw_lines[0].lstrip().startswith('<wary-memory'):
        raw_lines = raw_lines[1:]
    if raw_lines and raw_lines[-1].strip() == '</wary-memory>':
        raw_lines = raw_lines[:-1]
    return raw_lines


def _is_top_level_boundary(line: str) -> bool:
    if not line or line[0].isspace():
        return False
    if (
        _RECORD_HEADER.match(line)
        or _SOURCE_CONVERSATION.match(line)
        or _PASSAGE_HEADER.match(line)
        or _ARTIFACT_HEADER.match(line)
        or line.startswith('[episode ')
    ):
        return True
    if any(line.startswith(prefix) for prefix, _ in _TIER_PREFIXES):
        return True
    return any(line.startswith(prefix) for prefix in _SECTION_STOP_PREFIXES)


def _parse_context_items(context: str) -> list[dict]:
    """Parse delivered <wary-memory> text into structured receipt items without inventing data."""
    lines = _unwrap_memory_lines(context)
    items: list[dict] = []
    tier = ''
    idx = 0
    total = len(lines)

    while idx < total:
        line = lines[idx]
        if not line.strip():
            idx += 1
            continue

        matched_tier = next((label for prefix, label in _TIER_PREFIXES if line.startswith(prefix)), None)
        if matched_tier is not None:
            tier = matched_tier
            idx += 1
            continue

        if any(line.startswith(prefix) for prefix in _SECTION_STOP_PREFIXES):
            idx += 1
            continue

        if match := _RECORD_HEADER.match(line):
            item: dict = {
                'type': 'record',
                'record_id': match[1].strip(),
                'kind': match[2].strip(),
                'statement': match[3].strip(),
                'tier': tier,
                'speaker': '',
                'attribution': '',
                'date': '',
                'source': '',
                'conditions': '',
                'reason': '',
                'uncertainty': '',
                'changes': [],
                'quotes': [],
                'grouped': [],
            }
            idx += 1
            while idx < total:
                cur = lines[idx]
                if not cur.strip():
                    # Look ahead past blank lines for either a new top-level block or more fields of this record.
                    nxt = idx + 1
                    while nxt < total and not lines[nxt].strip():
                        nxt += 1
                    if nxt >= total or _is_top_level_boundary(lines[nxt]):
                        idx = nxt
                        break
                    idx += 1
                    continue
                if _is_top_level_boundary(cur):
                    break

                if m := _DECIDED_LINE.match(cur):
                    decided_by, _, actor, _, stance = (part.strip() for part in m.groups())
                    item['speaker'] = decided_by
                    if actor and actor != decided_by:
                        item['attribution'] = f'Decided by {decided_by}; proposed by {actor} (`{stance}`)'
                    else:
                        item['attribution'] = f'{decided_by} (`{stance}`)'
                elif m := _ACTOR_LINE.match(cur):
                    actor, _, stance = (part.strip() for part in m.groups())
                    item['speaker'] = actor
                    item['attribution'] = f'{actor} (`{stance}`)'
                elif m := _ACTOR_UNKNOWN_LINE.match(cur):
                    item['attribution'] = f'Unknown speaker (`{m[1].strip()}`)'
                elif m := _SOURCE_LINE.match(cur):
                    item['source'] = m[1].strip()
                    valid_at = m[2].strip()
                    if re.match(r'^\d{4}-\d{2}-\d{2}', valid_at):
                        item['date'] = valid_at[:10]
                elif cur.startswith('  conditions:'):
                    item['conditions'] = cur.partition(':')[2].strip()
                elif cur.startswith('  reason:'):
                    item['reason'] = cur.partition(':')[2].strip()
                elif cur.startswith('  uncertainty:'):
                    item['uncertainty'] = cur.partition(':')[2].strip()
                elif _CHANGE_LINE.match(cur):
                    item['changes'].append(cur.strip())
                elif m := _GROUPED_QUOTE.match(cur):
                    item['grouped'].append(f"{m[1].replace('_', ' ').capitalize()}: {m[2].strip()} (`{m[3].strip()}`)")
                elif m := _GROUPED_LINK.match(cur):
                    item['grouped'].append(f"{m[1].strip()} (`{m[2].strip()}`)")
                elif m := _EVIDENCE_PREFIX.match(cur):
                    body = m[1]
                    if ev_m := _EVIDENCE_BODY.match(body):
                        where, ev_speaker, ev_msg, mark, quote_part = ev_m.groups()
                        quote_lines = [quote_part]
                        # Consume continuation lines of a multiline verbatim quote until closing quote at a field/block boundary.
                        while True:
                            nxt_line = lines[idx + 1] if idx + 1 < total else None
                            at_boundary = (
                                nxt_line is None
                                or not nxt_line.strip()
                                or _is_top_level_boundary(nxt_line)
                                or (
                                    nxt_line.startswith('  ')
                                    and (
                                        _EVIDENCE_PREFIX.match(nxt_line)
                                        or _GROUPED_QUOTE.match(nxt_line)
                                        or _GROUPED_LINK.match(nxt_line)
                                        or nxt_line.startswith('  also recorded as ')
                                        or re.match(r"^\s+[^:\n]+'s (?:reply|response)\b", nxt_line) is not None
                                    )
                                )
                            )
                            if at_boundary and quote_lines[-1].endswith('"'):
                                break
                            if nxt_line is None or _is_top_level_boundary(nxt_line):
                                break
                            if (
                                nxt_line.startswith('  ')
                                and (
                                    _EVIDENCE_PREFIX.match(nxt_line)
                                    or _GROUPED_QUOTE.match(nxt_line)
                                    or _GROUPED_LINK.match(nxt_line)
                                    or nxt_line.startswith('  also recorded as ')
                                )
                            ):
                                break
                            idx += 1
                            quote_lines.append(nxt_line)
                        if quote_lines[-1].endswith('"'):
                            quote_lines[-1] = quote_lines[-1][:-1]
                        quote_text = '\n'.join(quote_lines)
                        item['quotes'].append({
                            'where': where.strip(),
                            'speaker': (ev_speaker or '').strip(),
                            'msg': (ev_msg or '').strip(),
                            'mark': mark.strip(),
                            'quote': quote_text,
                        })
                        if not item['speaker'] and ev_speaker:
                            item['speaker'] = ev_speaker.strip()
                idx += 1
            items.append(item)
            continue

        if match := _SOURCE_CONVERSATION.match(line):
            title, ref, anchor = (part.strip() for part in match.groups())
            excerpts = []
            idx += 1
            while idx < total and not _is_top_level_boundary(lines[idx]):
                if lines[idx].strip():
                    excerpts.append(lines[idx])
                idx += 1
            while idx < total and lines[idx].startswith('[episode '):
                ep_lines = [lines[idx]]
                idx += 1
                while idx < total and not _is_top_level_boundary(lines[idx]):
                    ep_lines.append(lines[idx])
                    idx += 1
                excerpts.append('\n'.join(ep_lines).strip())
            items.append({
                'type': 'source_conversation',
                'title': title,
                'ref': ref,
                'anchor': anchor,
                'excerpts': excerpts,
                'tier': tier,
            })
            continue

        if match := _PASSAGE_HEADER.match(line):
            pid, title, url, meta = (part.strip() for part in match.groups())
            body_lines = []
            idx += 1
            while idx < total and not _is_top_level_boundary(lines[idx]):
                body_lines.append(lines[idx])
                idx += 1
            items.append({
                'type': 'passage',
                'uuid': pid,
                'title': title,
                'url': url,
                'meta': meta,
                'body': '\n'.join(body_lines).strip(),
                'tier': tier,
            })
            continue

        if match := _ARTIFACT_HEADER.match(line):
            aid, header = match[1].strip(), match[2].strip()
            body_lines = []
            idx += 1
            while idx < total and not _is_top_level_boundary(lines[idx]):
                body_lines.append(lines[idx])
                idx += 1
            items.append({
                'type': 'artifact',
                'uuid': aid,
                'header': header,
                'body': '\n'.join(body_lines).strip(),
                'tier': tier,
            })
            continue

        idx += 1

    return items


def _render_item_card(item: dict) -> str:
    kind_type = item['type']
    if kind_type == 'record':
        kind_label = escape(item['kind'].replace('_', ' ').capitalize(), quote=False)
        head_bits = [f'<strong>{kind_label}</strong>']
        if item.get('speaker'):
            head_bits.append(escape(item['speaker'], quote=False))
        if item.get('date'):
            head_bits.append(escape(item['date'], quote=False))
        summary = ' · '.join(head_bits) + ': ' + _summary_text(item['statement'])

        body_parts: list[str] = []
        for q in item.get('quotes') or []:
            mark = q.get('mark') or 'verbatim'
            prefix = '' if mark == 'verbatim' else f'*({mark})* '
            body_parts.append(_safe_blockquote(q['quote'], prefix=prefix, quoted=True))

        meta: list[str] = []
        if item.get('attribution'):
            meta.append(f"- **Attribution:** {_safe_inline(item['attribution'])}")
        if item.get('conditions'):
            meta.append(f"- **Conditions:** {_safe_inline(item['conditions'])}")
        if item.get('reason'):
            meta.append(f"- **Reason:** {_safe_inline(item['reason'])}")
        if item.get('uncertainty'):
            meta.append(f"- **Uncertainty:** {_safe_inline(item['uncertainty'])}")
        for change in item.get('changes') or []:
            meta.append(f"- **Change:** {_safe_inline(change)}")
        for extra in item.get('grouped') or []:
            meta.append(f"- **Also read as:** {_safe_inline(extra)}")

        src_bits: list[str] = []
        if item.get('source'):
            src_bits.append(f"`{item['source']}`")
        primary_q = (item.get('quotes') or [None])[0]
        if primary_q and primary_q.get('msg'):
            src_bits.append(f"msg {primary_q['msg']}")
        if primary_q and primary_q.get('where'):
            where = primary_q['where']
            if ep_m := re.search(r'episode\s+([A-Za-z0-9-]+)', where):
                src_bits.append(f"episode `{ep_m[1]}`")
            elif not item.get('source'):
                src_bits.append(_safe_inline(where))
        if src_bits:
            meta.append('- **Source:** ' + ' · '.join(src_bits))
        if item.get('record_id'):
            meta.append(f"- **Record:** `{item['record_id']}`")
        if meta:
            body_parts.append('\n'.join(meta))

        inner = '\n\n'.join(body_parts)
        return f'<details>\n<summary>{summary}</summary>\n\n{inner}\n\n</details>'

    if kind_type == 'source_conversation':
        summary = f"<strong>Earlier conversation</strong> · {_summary_text(item['title'])}"
        body_parts = [f"- **Source:** `{item['ref']}` · anchor episode `{item['anchor']}`"]
        if item.get('excerpts'):
            body_parts.append(_safe_blockquote('\n\n'.join(item['excerpts'][:2]), quoted=False))
        return f"<details>\n<summary>{summary}</summary>\n\n" + '\n\n'.join(body_parts) + '\n\n</details>'

    if kind_type == 'passage':
        summary = f"<strong>Saved article</strong> · {_summary_text(item['title'])}"
        body_parts = [f"- **URL:** {item['url']} · passage `{item['uuid']}`"]
        if item.get('body'):
            body_parts.append(_safe_blockquote(item['body'], quoted=False))
        return f"<details>\n<summary>{summary}</summary>\n\n" + '\n\n'.join(body_parts) + '\n\n</details>'

    summary = f"<strong>Artifact</strong> · {_summary_text(item['header'])}"
    body_parts = [f"- **Artifact:** `{item['uuid']}`"]
    if item.get('body'):
        body_parts.append(_safe_blockquote(item['body'], quoted=False))
    return f"<details>\n<summary>{summary}</summary>\n\n" + '\n\n'.join(body_parts) + '\n\n</details>'


def _render_cards(items: list[dict]) -> list[str]:
    tiers = list(dict.fromkeys(it['tier'] for it in items if it.get('tier')))
    if len(tiers) <= 1:
        return [_render_item_card(it) for it in items]
    blocks: list[str] = []
    active_tier = None
    for it in items:
        it_tier = it.get('tier') or ''
        if it_tier and it_tier != active_tier:
            active_tier = it_tier
            blocks.append(f'### {it_tier}')
        blocks.append(_render_item_card(it))
    return blocks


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
    items = _parse_context_items(context) if (show_content and context) else []
    sections = ['# Wary memory receipt']
    if status == 'unavailable' or record.get('selection') == 'unsupported-configuration':
        headline = ('Check the Wary recall settings' if record.get('selection') == 'unsupported-configuration'
                    else 'Wary recall was unavailable. Check the reader')
        sections.append('Wary could not supply memory for this turn. Check that the Wary reader is running.')
        if record.get('selection') in ('unsupported-configuration', 'preflight-failure') and record.get('error'):
            sections.append(str(record['error']))
    elif supplied:
        headline = f'Wary supplied {supplied}'
        meta_bits: list[str] = []
        tiers = list(dict.fromkeys(it['tier'] for it in items if it.get('tier')))
        if len(tiers) == 1:
            meta_bits.append(f'`{tiers[0].lower()}`')
        if isinstance(record.get('hook_seconds'), (int, float)):
            meta_bits.append(f"`{record['hook_seconds']:.1f}s`")
        suffix = (' · ' + ' · '.join(meta_bits)) if meta_bits else '.'
        sections.append(f'{headline} to {client} for this turn{suffix}')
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
        if items:
            sections.extend(_render_cards(items))
        elif lines := _supplied_lines(context):
            sections.append('\n'.join(lines))
        if context:
            # Always keep the exact supplied prompt block one click away whenever content retention is enabled.
            fence = '`' * max(3, 1 + max((len(m[0]) for m in re.finditer(r'`+', context)), default=0))
            sections.append(f'<details><summary>Exact prompt block sent to {escape(client, quote=False)}</summary>\n\n' +
                            fence + 'text\n' + context + '\n' + fence + '\n\n</details>')
    elif supplied:
        sections.append(
            'Memory details are hidden by your hook settings. Set `diagnostics.receipt_context: true` '
            'with a positive `diagnostics.retention_days` in `settings.json` to inspect supplied memories here.'
        )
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
    explicit_disabled = False
    if isinstance(exc, wary_prompt.DisabledHookError) and bool(error):
        try:
            explicit_disabled = error == str(wary_prompt.read_switch().get('disabled_notice') or '').strip()
        except Exception:  # noqa: BLE001
            explicit_disabled = False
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
    hook_off = (owner.env('HOOK_ENABLED') or '').strip().lower() in ('0', 'false', 'off', 'no')
    loose_ends_off = (owner.env('LOOSE_ENDS_HOOK') or '').strip().lower() in ('0', 'false', 'off', 'no')
    if (not hook_off and not loose_ends_off
            and event.get('hook_event_name') == 'UserPromptSubmit' and event.get('session_id')
            and not event.get('agent_id') and task_text(event.get('prompt') or '')['origin'] == 'unmarked'
            and importlib.util.find_spec('wary.recall.loose_ends') is not None):
        try:
            review = import_module('wary.recall.loose_ends').notice(event)
        except (OSError, ValueError, KeyError, TypeError) as error:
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
