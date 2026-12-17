"""Read-only decision briefs over scoped, evidence-verified claim rows."""
from __future__ import annotations

from datetime import datetime, timezone
from html import escape
import re

from wary.intake import owner


_ACTS = {'adopted', 'rejected', 'deferred'}
_FORWARD = {'replaces', 'refines', 'suspends'}
_REVERSE = {'replaced_by': 'replaces', 'refined_by': 'refines', 'suspended_by': 'suspends'}


def _time(row):
    try:
        at = datetime.fromisoformat(str(row.get('decided_at') or row.get('valid_at')).replace('Z', '+00:00'))
        return at.astimezone(timezone.utc) if at.tzinfo else datetime.min.replace(tzinfo=timezone.utc)
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)


def _record(row):
    keys = ('record', 'uuid', 'logical', 'source_ref', 'subject', 'kind', 'statement', 'actor', 'actor_role',
            'stance', 'conditions', 'reason', 'uncertainty', 'valid_at', 'invalid_at', 'current', 'decided_at',
            'decided_by', 'evidence')
    return {key: row.get(key) for key in keys}


def _inline(text):
    return re.sub(r'([\\`*_\[\]|~])', r'\\\1', escape(' '.join(str(text).splitlines()), quote=False))


def _quote_lines(evidence):
    lines = []
    for span in evidence:
        if not span.get('quote'):
            continue
        where = [span.get('source_ref') or span.get('conversation_id')]
        episode = span.get('episode_uuid') or span.get('episode')
        if episode:
            where.append(f'episode {episode}')
        if span.get('message') is not None:
            where.append(f"message {span['message']}")
        role = span.get('actor_role') or span.get('role')
        if role:
            where.append(role)
        lines += ['', ' · '.join(_inline(w) for w in where if w), '',
                  *['> ' + _inline(line) for line in span['quote'].splitlines()]]
    return lines


def _record_lines(record):
    title = record.get('statement') or '(statement unavailable)'
    role = record.get('actor_role') or 'unknown role'
    details = [record.get('kind'), record.get('decided_at') or record.get('valid_at'),
               f"{record.get('actor') or 'Unidentified actor'} ({role})",
               f"recorded stance {record['stance']}" if record.get('stance') else None,
               record.get('record') or record.get('uuid')]
    lines = [f'**Derived record** {_inline(title)}', '', ' · '.join(_inline(d) for d in details if d)]
    for key in ('conditions', 'reason', 'uncertainty'):
        if record.get(key):
            lines += ['', f"**{key.capitalize()}** {_inline(record[key])}"]
    if record.get('invalid_at'):
        lines += ['', f"Historical record, invalidated at {record['invalid_at']}."]
    elif record.get('current') is False:
        lines += ['', 'Historical projection revision.']
    return lines + _quote_lines(record.get('evidence') or [])


def _responses(row):
    return [dict(act, evidence=list(act.get('evidence') or [])) for act in row.get('adoption') or []]


def _owner_words(span):
    return (span.get('quote') and (span.get('actor_role') or span.get('role')) == 'user'
            and not span.get('quoted') and span.get('verbatim') is True)


def _disposition(row, responses):
    if not responses and row.get('kind') == 'PROPOSAL' and row.get('stance') in ('proposed', 'open', None):
        return 'no recorded disposition'
    stance = row.get('stance')
    if (row.get('kind') in ('DECISION', 'PRINCIPLE') and stance in _ACTS and responses
            and all(act.get('stance') == stance and act.get('reviewed') is True
                    and act.get('owner_act', act.get('by') == 'user') is True
                    and any(_owner_words(span) for span in act['evidence']) for act in responses)):
        return stance
    return 'unverified'


def _on_proposal(row):
    return (row.get('kind') in ('DECISION', 'PRINCIPLE')
            and not row.get('owner_actor', row.get('actor_role') == 'user')
            and (row.get('adoption') or row.get('stance') in _ACTS))


def _response_lines(responses):
    lines = []
    for act in responses:
        who = act.get('by') or 'unidentified'
        review = 'reviewed' if act.get('reviewed') is True else 'unreviewed'
        lines += ['', f"Recorded response by {_inline(who)} · {_inline(act.get('stance') or 'unknown')} · {review} · "
                      f"{_inline(act.get('origin') or 'unknown origin')}"]
        lines += _quote_lines(act['evidence'])
    return lines


def _decision_record(row):
    record = _record(row)
    if _on_proposal(row):
        record['responses'] = _responses(row)
        record['disposition'] = _disposition(row, record['responses'])
    return record


def _decision_lines(record):
    lines = _record_lines(record)
    if 'disposition' in record:
        lines += ['', f"**Proposal disposition** {record['disposition']}", *_response_lines(record['responses'])]
    return lines


def proposals(rows, *, limit=20):
    """Report only proposal records and attributed choices on someone else's proposal."""
    items = []
    for row in sorted(rows, key=_time, reverse=True):
        kind = row.get('kind')
        if (not row.get('evidence') or row.get('contract') == owner.contract('observation')
                or (kind != 'PROPOSAL' and not _on_proposal(row))):
            continue
        responses = _responses(row)
        items.append(dict(proposal=_record(row), proposer=row.get('actor'), proposer_role=row.get('actor_role'),
                          disposition=_disposition(row, responses), responses=responses))
    count = len(items)
    items = items[:max(0, limit)]
    lines = ['# Proposal dispositions']
    if not items:
        lines += ['', 'No cited proposals to display in the selected records.']
    for item in items:
        lines += ['', f"## {item['disposition'].capitalize()}", '', *_record_lines(item['proposal']),
                  *_response_lines(item['responses'])]
    return dict(items=items, total=count, markdown='\n'.join(lines))


def changes(rows, *, limit=20):
    """Render each applied currency relation once, then dated decisions without such links."""
    cited = [row for row in rows if row.get('evidence') and (row.get('record') or row.get('uuid'))
             and row.get('contract') != owner.contract('observation')]
    by_id = {row.get('record') or row['uuid']: row for row in cited}
    links = {}
    linked_ids = set()
    for record_id, row in by_id.items():
        for link in row.get('relations') or []:
            how, peer_id = link.get('how'), link.get('record')
            if not peer_id or peer_id == record_id or how not in _FORWARD and how not in _REVERSE:
                continue
            if how in _REVERSE:
                older, newer, relation = record_id, peer_id, _REVERSE[how]
            else:
                older, newer, relation = peer_id, record_id, how
            key = (older, newer, relation)
            if key in links:
                continue
            earlier = by_id.get(older)
            later = by_id.get(newer)
            links[key] = dict(type='change', relation=relation,
                              earlier=_decision_record(earlier) if earlier else dict(record=older),
                              later=_decision_record(later) if later else dict(record=newer),
                              why=link.get('why') if earlier and later else None,
                              effect_id=link.get('effect_id'))
            linked_ids.update((older, newer))
    items = sorted(links.values(), key=lambda item: _time(item['later']), reverse=True)
    for record_id, row in sorted(by_id.items(), key=lambda pair: _time(pair[1]), reverse=True):
        if record_id not in linked_ids and row.get('kind') in ('DECISION', 'CORRECTION'):
            items.append(dict(type='unlinked', record=_decision_record(row)))
    count = len(items)
    items = items[:max(0, limit)]
    lines = ['# Decision change history']
    if not items:
        lines += ['', 'No cited decisions, corrections or reviewed changes to display in the selected records.']
    for item in items:
        if item['type'] == 'unlinked':
            lines += ['', '## No reviewed change link', '', *_decision_lines(item['record'])]
            continue
        lines += ['', f"## Later record {item['relation']} earlier record"]
        for side in ('earlier', 'later'):
            record = item[side]
            lines += ['', f"**{side.capitalize()}**", '']
            if record.get('evidence'):
                lines += _decision_lines(record)
            else:
                lines += [f"Linked record {record['record']} has no source evidence in this selection."]
        if item['why']:
            lines += ['', f"**Reviewer's account** {_inline(item['why'])}"]
    return dict(items=items, total=count, markdown='\n'.join(lines))
