"""Format a source-linked handoff from records already scoped by the reader."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from html import escape
import json
import re

from wary.intake import owner as owner_config
from wary.intake.chat_export_sources import _CORE_PREFIX


_OPEN_KINDS = frozenset({'QUESTION', 'PROPOSAL', 'OPTION', 'HYPOTHESIS', 'COMMITMENT'})
_SETTLED_KINDS = frozenset({'DECISION', 'CORRECTION', 'REQUIREMENT'})
_EXPORT_CLIENTS = {prefix.removesuffix(':'): client for client, prefix in _CORE_PREFIX.items()}
_CLIENTS = {
    'codex': 'Codex',
    'codex session': 'Codex',
    'claude-code': 'Claude Code',
    'claude code': 'Claude Code',
    'claude code session': 'Claude Code',
    'antigravity': 'Antigravity',
    'antigravity session': 'Antigravity',
    'gemini-cli': 'Gemini CLI',
    'gemini cli': 'Gemini CLI',
    'gemini cli session': 'Gemini CLI',
    'chatgpt': 'ChatGPT',
    'chatgpt data export': 'ChatGPT',
    'claude': 'Claude',
    'claude data export': 'Claude',
}


def _get(row, *keys):
    """Read normalized fields or preserved graph properties without loading owner config."""
    attrs = next((row[key] for key in ('attrs', 'attributes', 'props') if isinstance(row.get(key), Mapping)), {})
    mappings = (row, attrs)
    for key in keys:
        for spelling in (key, 'wary_' + key):
            for data in mappings:
                value = data.get(spelling)
                if value is not None and value != '':
                    return value
    return None


def _text(value):
    if isinstance(value, str):
        return value.strip() or None
    return None


def _array(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return ()
    return value if isinstance(value, (list, tuple)) else ()


def _client_name(value):
    name = _text(value)
    return _CLIENTS.get(name.casefold(), name) if name else None


def _client(data, source_ref):
    explicit = _text(_get(data, 'source_client'))
    if explicit:
        return _client_name(explicit)
    kind = (_text(_get(data, 'source_kind')) or '').casefold()
    if kind in ('chat export', 'chat export json'):
        # ref_for writes a provider namespace before the opaque conversation ID.
        namespace, _, conversation = (source_ref or '').partition(':')
        return _EXPORT_CLIENTS.get(namespace) if conversation.strip() else None
    return _CLIENTS.get(kind)


def _citations(row, spans, *, external=False):
    row_ref = _text(_get(row, 'source_ref'))
    for span in spans:
        if not isinstance(span, Mapping) or span.get('verbatim') is not True:
            continue
        if span.get('outside_source') or span.get('external'):
            continue
        if span.get('match') not in (None, 'exact'):
            continue
        quote = span.get('quote')
        episode = _text(span.get('episode_uuid'))
        if not _text(quote) or not episode:
            continue
        conversation = _text(_get(span, 'conversation_id'))
        ref = _text(_get(span, 'source_ref', 'source'))
        if not external:
            ref = ref or row_ref
        role = _text(span.get('actor_role'))
        quoted = bool(span.get('quoted')) or (role or '').casefold() == 'quoted'
        yield dict(quote=quote, episode_uuid=episode, conversation_id=conversation, source_ref=ref,
                   actor_role=role, source_client=_client(span, ref), quoted=quoted, verbatim=True)


def _owner_quote(citation):
    return not citation['quoted'] and owner_config.is_owner_role(citation['actor_role'])


def _state(row, kind, stance, direct_owner, owner_act):
    if kind == 'STATUS':
        status = (_text(_get(row, 'work_status', 'status')) or '').casefold()
        if status in {'done', 'completed'}:
            return 'settled'
        if stance == 'open' or status in {'pending', 'open', 'ongoing', 'under way', 'blocked', 'interrupted'}:
            return 'open'
        return 'unknown'
    if stance in {'open', 'proposed', 'deferred'}:
        return 'open'
    if kind in _OPEN_KINDS:
        return 'unknown' if stance in {'adopted', 'rejected'} else 'open'
    if kind not in _SETTLED_KINDS:
        return 'unknown'
    if direct_owner:
        return 'settled'
    if kind == 'DECISION' and owner_act and stance in {'adopted', 'rejected'}:
        return 'settled'
    return 'unknown'


def _inline(value):
    value = escape(' '.join((value or 'Unknown').split()), quote=False)
    return re.sub(r'([\\\x60*_\[\]])', r'\\\1', value)


def _markdown(items, uncited, truncated):
    lines = ['# Handoff']
    for state, label in (('settled', 'Settled work'), ('open', 'Still open'), ('unknown', 'State unknown')):
        lines.extend(('', f'## {label}', ''))
        selected = [item for item in items if item['state'] == state]
        if not selected:
            lines.append('Unknown from the included records.')
        for item in selected:
            kind = _inline(item['kind'])
            stance = ' (' + _inline(item['stance']) + ')' if item['stance'] else ''
            actor = _inline(item['actor'])
            if item['actor_role']:
                role = item['actor_role'].replace('_', ' ')
                actor += f' ({_inline(role)})'
            owner = _inline(item['owner'])
            lines.append(f'- **{kind}{stance}** {_inline(item["statement"])}')
            lines.append(f'  - Actor — {actor}. Work owner — {owner}.')
            if item['decided_by']:
                lines.append(f'  - Decision attributed to — {_inline(item["decided_by"])}.')
            for evidence in item['evidence']:
                origin = ' [quoted speech]' if evidence['quoted'] else ''
                lines.append(f'  - Source {_inline(evidence["episode_uuid"])} ({_inline(evidence["source_client"])}){origin} '
                             f'— “{_inline(evidence["quote"])}”')
    if uncited:
        lines.extend(('', f'Records without a usable source quotation and reference — {uncited}.'))
    if truncated:
        lines.extend(('', 'Additional cited records are outside this brief’s item limit.'))
    return '\n'.join(lines) + '\n'


def handoff(rows: Iterable[Mapping], *, limit: int = 20, source_client: str | None = None) -> dict:
    """Return Markdown and structured cited items, preserving the caller's input order.

    Rows may expose normalized claim names or original properties in attrs.
    The reader must mark quotations verbatim and attach their verified episode UUID.
    Client names use explicit provenance, including provider namespaces for chat exports.
    A client filter uses only the record's primary citations, before the item limit.
    The reader owns scope and access. Configured attribution uses Wary's owner-role policy.
    """
    if type(limit) is not int or limit < 1:
        raise ValueError('limit must be a positive integer')
    wanted_client = _client_name(source_client)
    if source_client is not None and not wanted_client:
        raise ValueError('source_client must be a nonempty string')
    if wanted_client:
        wanted_client = wanted_client.casefold()
    items, seen = [], set()
    uncited = 0
    truncated = False
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        # Observations can carry an exact owner quote under a model-nominated kind.
        if _get(row, 'contract', owner_config.prop('contract')) == owner_config.contract('observation'):
            continue
        if (_get(row, 'current') is False or _get(row, 'committed') is False
                or _get(row, 'invalid_at') or _get(row, 'expired_at') or _get(row, 'ended') is True):
            continue
        # The projector applies reviewed links without closing timestamps for suspensions.
        # An inverse link is enough to exclude the older record, even outside a complete result window.
        if any(isinstance(link, Mapping) and link.get('how') in ('suspended_by', 'replaced_by')
               for link in _array(_get(row, 'relations'))):
            continue
        record = _text(_get(row, 'record', 'record_id', 'uuid'))
        if record and record in seen:
            continue
        statement = _text(_get(row, 'statement', 'fact'))
        if not statement:
            continue
        cited = list(_citations(row, _array(row.get('evidence'))))
        clients = {cite['source_client'] for cite in cited if cite['source_client']}
        if wanted_client and not any(client.casefold() == wanted_client for client in clients):
            continue
        if not cited:
            uncited += 1
            continue
        kind = (_text(_get(row, 'kind', 'name')) or '').upper() or None
        stance = (_text(_get(row, 'stance', 'decision_status')) or '').casefold() or None
        actor_role = _text(_get(row, 'actor_role'))
        direct_owner = owner_config.is_owner_role(actor_role) and any(_owner_quote(cite) for cite in cited)
        # A proposal's quote alone cannot ground its adoption. A reviewed act can
        # supply a separate native user citation.
        acts = [cite for act in _array(_get(row, 'adoption')) if isinstance(act, Mapping)
                and act.get('reviewed') is True and act.get('stance') == stance
                for cite in _citations(row, _array(act.get('evidence')), external=True)
                if _owner_quote(cite)]
        owner_act = bool(acts) and stance in {'adopted', 'rejected', 'deferred'}
        state = _state(row, kind, stance, direct_owner, owner_act)
        if record:
            seen.add(record)
        if len(items) >= limit:
            truncated = True
            continue
        evidence = list({tuple(cite.items()): cite for cite in (*cited, *acts)}.values())
        actor = _text(_get(row, 'actor'))
        owner = _text(_get(row, 'assignee', 'owner')) or (actor if kind == 'COMMITMENT' else None)
        decided_by = None
        if kind == 'DECISION' and (direct_owner or owner_act) and stance in {'stated', 'adopted', 'rejected', 'deferred'}:
            decided_by = _text(_get(row, 'decided_by'))
        items.append(dict(record_id=record, kind=kind, stance=stance, state=state, statement=statement,
                          actor=actor, actor_role=actor_role, owner=owner, decided_by=decided_by,
                          source_client=next(iter(clients)) if len(clients) == 1 else None, evidence=evidence))
    return dict(markdown=_markdown(items, uncited, truncated), items=items,
                uncited_count=uncited, truncated=truncated)
