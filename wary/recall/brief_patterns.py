"""Read-only reports over published claim rows and their verified evidence spans."""

from collections import defaultdict
from html import escape
import re

from wary.intake import owner
from wary.intake.personal_sources import native_key
from wary.recall import supersession


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _md(text):
    """Render source text literally, including starred passages and table delimiters."""
    text = escape(text, quote=False)
    text = re.sub(r'([\\`*_\[\]|~])', r'\\\1', text)
    return '<br>'.join(text.splitlines())


def _record_events(rows, kind):
    contracts = {owner.contract('record'), owner.contract('record-5'), owner.contract('resonance')}
    events = []
    seen = set()
    for row in rows:
        # An observation can also be named RESONANCE from a model-nominated
        # "success". The observation's user quote does not certify that label.
        if (row.get('kind') != kind or row.get('contract') not in contracts
                or row.get('current') is not True or row.get('invalid_at')
                or supersession.is_actively_superseded(row.get('relations'))
                or row.get('stance') != 'stated'
                or row.get('authored_by') not in (None, 'user')
                or not owner.is_owner_role(row.get('actor_role'))):
            continue
        record = row.get('record')
        source = row.get('source_ref')
        subject = row.get('subject')
        if not all(_text(value) for value in (record, source, subject, row.get('statement'))):
            continue
        evidence = []
        for span in row.get('evidence') or ():
            if (span.get('verbatim') is not True or span.get('quoted')
                    or span.get('source_ref') != source
                    or not all(_text(span.get(k)) for k in ('quote', 'episode_uuid', 'conversation_id'))):
                continue
            evidence.append(span)
        conversation_ids = {span['conversation_id'] for span in evidence}
        if len(conversation_ids) != 1:
            continue
        owner_spans = [span for span in evidence if owner.is_owner_role(span.get('actor_role'))]
        if not owner_spans or record in seen:
            continue
        seen.add(record)
        events.append(dict(record=record, logical=row.get('logical'), subject=subject,
                           target_node_uuid=row.get('target_node_uuid'), statement=row['statement'],
                           conversation_id=owner_spans[0]['conversation_id'], source_ref=source,
                           valid_at=row.get('valid_at'), invalid_at=row.get('invalid_at'),
                           evidence=owner_spans,
                           assistant_evidence=[span for span in evidence if span.get('actor_role')
                                               in ('assistant', 'conversation_assistant')]))
    return sorted(events, key=lambda e: (e['valid_at'] or '', e['record']), reverse=True)


def _passages(spans):
    return '<br>'.join(f'{_md(span["quote"])} (episode {_md(span["episode_uuid"])})' for span in spans)


def _limit(value):
    if type(value) is not int or value < 1:
        raise ValueError('limit must be a positive integer')
    return value


def corrections(rows, *, limit=20):
    """Compare owner corrections under the same recorded subject across independent chats."""
    limit = _limit(limit)
    groups = defaultdict(dict)
    for event in _record_events(rows, 'CORRECTION'):
        key = ' '.join(event['subject'].casefold().split())
        # One recent correction represents each conversation in this comparison.
        groups[key].setdefault(event['conversation_id'], event)

    items = []
    for conversations in groups.values():
        events = []
        sources = set()
        episodes = set()
        for event in conversations.values():
            cited = {span['episode_uuid'] for span in event['evidence']}
            # The browser exporter and personal archive can admit the same native chat.
            # Their projected conversation and episode UUIDs include the intake prefix.
            ref = event['source_ref']
            source_key = native_key(ref, ref.partition(':')[2])
            if source_key not in sources and episodes.isdisjoint(cited):
                events.append(event)
                sources.add(source_key)
                episodes.update(cited)
        if len(events) >= 2:
            items.append(dict(subject=events[0]['subject'], conversation_count=len(events), passages=events))
    items.sort(key=lambda item: (-item['conversation_count'], item['subject'].casefold()))
    shown = items[:limit]
    lines = ['# Recurring corrections', '']
    if shown:
        lines += ['Compared by recorded subject name, with one correction per conversation. '
                  'The passages show what the owner corrected on each occasion.', '']
    for item in shown:
        lines += [f'## {_md(item["subject"])} ({item["conversation_count"]} conversations)', '',
                  '| Owner passage | Owner passage |', '| --- | --- |']
        cells = []
        for event in item['passages']:
            cells.append(f'**{_md(event["source_ref"])}**<br>{_passages(event["evidence"])}')
        for index in range(0, len(cells), 2):
            pair = cells[index:index + 2]
            lines.append('| ' + ' | '.join(pair + [''] * (2 - len(pair))) + ' |')
        lines.append('')
    if not shown:
        lines.append('No recorded subject has verified owner corrections from two distinct conversations.')
    return dict(items=shown, total=len(items), markdown='\n'.join(lines).rstrip())


def wins(rows, *, limit=20):
    """Show contextual praise for an identified output or idea and its cited source."""
    limit = _limit(limit)
    events = _record_events(rows, 'RESONANCE')
    shown = events[:limit]
    lines = ['# Earned wins', '']
    for event in shown:
        lines += [f'## {_md(event["subject"])}', '',
                  f'Record interpretation — {_md(event["statement"])}', '',
                  f'Owner reaction from {_md(event["source_ref"])}', '',
                  f'> {_passages(event["evidence"])}', '']
        if event['assistant_evidence']:
            lines += ['Assistant passage cited in the same record', '',
                      f'> {_passages(event["assistant_evidence"])}', '']
    if not shown:
        lines.append('No accepted praise record has an identified subject and a verified owner passage.')
    return dict(items=shown, total=len(events), markdown='\n'.join(lines).rstrip())
