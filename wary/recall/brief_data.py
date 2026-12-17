"""Read a bounded page of published V1 claims and their independently checked source spans."""
from __future__ import annotations

from types import SimpleNamespace

from wary.graph import records
from wary.intake import owner
from wary.recall import node_reads, project_scope


DEFAULT_LIMIT = 200
MAX_LIMIT = 500
ORDER = 'e.valid_at IS NULL ASC, e.valid_at DESC, e.uuid ASC'


def _dialogue_part(part):
    """Native dialogue prefixes and continuation positions come from projector.episode_parts."""
    content = part['content'] or ''
    speaker = part.get('actor')
    if speaker and part.get('actor_role') in ('user', 'assistant'):
        for prefix in (f'{speaker}: ', f'{speaker} (continued): '):
            if content.startswith(prefix):
                return content[len(prefix):], len(prefix)
    return content, 0


def _verified(span, episodes, source_ref):
    """Bind only the quoted characters to published episodes cited by this exact edge."""
    quote = span.get('quote')
    anchor = span.get('episode')
    source_ref = span.get('source_ref') or span.get('source') or source_ref
    if (span.get('match') != 'exact' or span.get('outside_source') or 'external' in span or not isinstance(quote, str)
            or not quote.strip() or not isinstance(anchor, str) or anchor not in episodes
            or not isinstance(source_ref, str) or not source_ref):
        return None
    ep = episodes[anchor]
    allowed_refs = {source_ref, records.digest(source_ref)}
    native = span.get('native_id')

    def same_message(part):
        return (part['source_ref'] in allowed_refs and part['conversation_id'] == ep['conversation_id']
                and (not native or not part['message_ids'] or records.digest(str(native)) in part['message_ids']))

    if not same_message(ep):
        return None
    ranges = span.get('episode_ranges')
    if ranges is not None:
        # V1 splits at double newlines. Source coordinates name each retained slice in order.
        if (not isinstance(ranges, list) or not ranges or not all(isinstance(b, dict) for b in ranges)
                or ranges[0].get('episode') != anchor):
            return None
        pieces, ids = [], []
        next_position = None
        for bounds in ranges:
            uid = bounds.get('episode')
            part = episodes.get(uid) if isinstance(uid, str) else None
            start, end = bounds.get('start'), bounds.get('end')
            if (not part or uid in ids or not same_message(part) or type(start) is not int or type(end) is not int):
                return None
            text, prefix = _dialogue_part(part)
            if not prefix <= start < end <= len(part['content'] or ''):
                return None
            if len(ranges) > 1:
                # Establish adjacency before re-inserting the paragraph separator removed by the projector.
                name = (part.get('name') or '').rsplit(':', 2)
                if (len(name) != 3 or not name[1].isdecimal() or not native or not part['message_ids']
                        or not prefix or part['actor_role'] != ep['actor_role']):
                    return None
                position = int(name[1])
                if next_position is not None and (position != next_position or start != prefix):
                    return None
                if len(ids) < len(ranges) - 1 and end != len(part['content']):
                    return None
                first_prefix = len(part['actor']) + 2 if part['content'].startswith(f"{part['actor']}: ") else 0
                next_position = position + first_prefix + len(text) + 2
            pieces.append(part['content'][start:end])
            ids.append(uid)
        if '\n\n'.join(pieces) != quote:
            return None
    else:
        if quote not in _dialogue_part(ep)[0]:
            return None
        ids = [anchor]

    role = span.get('role')
    if span.get('quoted'):
        role = 'quoted'
    elif owner.is_owner_role(role):
        role = 'user' if ep['actor_role'] == 'user' else 'unknown'
    elif role in ('assistant', 'conversation_assistant'):
        role = 'assistant' if ep['actor_role'] == 'assistant' else 'unknown'
    elif role not in ('attachment', 'placeholder', 'mixed', 'unknown'):
        role = 'unknown'
    # A quoted passage can live inside the owner's turn. Preserve both roles separately.
    out = {k: span[k] for k in ('native_id', 'message', 'quoted', 'evidence_range', 'episode_ranges') if k in span}
    return dict(out, quote=quote, episode=anchor, episode_uuid=anchor, episode_uuids=ids,
                source_ref=source_ref, conversation_id=ep['conversation_id'], actor_role=role, role=role,
                container_role=ep['actor_role'], source_kind=ep.get('source_kind'),
                speaker=ep.get('actor') if role in ('user', 'assistant') else None,
                match='exact', verbatim=True)


def _materialize(raw):
    props = dict(raw['edge'])
    props.pop('fact_embedding', None)
    edge = SimpleNamespace(attributes=props, name=props['name'], fact=props['fact'], uuid=props['uuid'],
                           valid_at=props.get('valid_at'), invalid_at=props.get('invalid_at'),
                           source_node_uuid=raw['source_uuid'], target_node_uuid=raw['target_uuid'])
    row = records.claim(edge)
    # records.claim supplies an owner display default for DECISION. Briefs distinguish an absent attribution.
    if not props.get(owner.prop('decided_by')):
        row['decided_by'] = None
    episodes = {part['uuid']: part for part in raw['sources']}
    verified = omitted = 0

    def check(spans):
        nonlocal verified, omitted
        accepted = []
        for span in spans:
            result = _verified(span, episodes, row['source_ref'])
            if result is None:
                omitted += 1
            else:
                accepted.append(result)
        verified += len(accepted)
        return accepted

    row['evidence'] = check(row['evidence'])
    for entry in row['adoption']:
        entry['evidence'] = check(entry['evidence'])
        entry['owner_act'] = owner.is_owner_role(entry.get('by'))
    row.update(owner_actor=owner.is_owner_role(row['actor_role']), subject=raw['target_name'],
               target_name=raw['target_name'], source_name=raw['source_name'],
               attributes={k: v.isoformat() if hasattr(v, 'isoformat') else v for k, v in props.items()})
    return row, verified, omitted


async def load_brief_records(driver, group, *, project='', limit=DEFAULT_LIMIT, offset=0, kinds=None):
    """Return one page in source-time order. History includes superseded records.

    Unresolved or ambiguous scope never falls back to the whole group. The edge and
    its published source bodies are read in the same query. Only checked spans populate
    evidence; attributes retain the projected properties. Later pages can see a newer graph.
    """
    if not isinstance(group, str) or not group.strip() or group != group.strip() or '\x00' in group:
        raise ValueError('A nonempty pinned graph group is required')
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f'limit must be between 1 and {MAX_LIMIT}')
    if type(offset) is not int or offset < 0:
        raise ValueError('offset must be a nonnegative integer')
    if kinds is not None:
        if (not isinstance(kinds, (list, tuple, set, frozenset)) or not kinds
                or any(not isinstance(kind, str) or not kind.strip() for kind in kinds)):
            raise ValueError('kinds must be a nonempty collection of record kinds')
        kinds = sorted(set(kinds))
    args = dict(group=group, contracts=list(records.SERVED), offset=offset, fetch=limit + 1)
    eligible = (owner.schema_text('e.wary_committed = true AND e.wary_contract IN $contracts AND ')
                + node_reads.published_edge('e'))
    scope = summary = None
    if project != '':
        if project is None:
            raise ValueError('Project must be a nonempty name/alias focus or UUID string')
        project_scope.request(project)
        if not project_scope.enabled():
            raise ValueError('Project-scoped reads are disabled')
        scope, summary = await project_scope.resolve(driver, group, project)
        if not scope['ids']:
            raise ValueError('Project scope did not resolve in the pinned group')
        if len(scope['ids']) != 1:
            raise ValueError('Project scope matched multiple projects; select a project UUID')
        # An annotation shared by two projects cannot establish which one owns this record.
        names = sorted(set(scope['names']) - set(scope.get('annotation_collision_names', [])))
        args.update(project_uuids=scope['ids'], project_names=names)
        eligible += ' AND ' + project_scope.owned_expression(edge='e', ids='$project_uuids', names='$project_names')
    if kinds is not None:
        eligible += ' AND e.name IN $kinds'
        args['kinds'] = kinds
    query = (
        'MATCH (a:Entity {group_id:$group})-[e:RELATES_TO {group_id:$group}]->(b:Entity {group_id:$group}) WHERE ' + eligible +
        f' WITH a,e,b ORDER BY {ORDER} SKIP $offset LIMIT $fetch '
        'CALL (e) { UNWIND coalesce(e.episodes, []) AS uid WITH DISTINCT uid '
        'MATCH (ep:Episodic {group_id:$group,uuid:uid}) WHERE ' + node_reads.published_episode('ep') +
        owner.schema_text(' RETURN collect(ep{.uuid,.content,.name, actor:ep.wary_actor, source_ref:ep.wary_source_ref, '
                          'message_ids:ep.wary_message_ids, actor_role:ep.wary_actor_role, source_kind:ep.wary_source_kind, '
                          'conversation_id:ep.wary_conversation_id}) AS sources } ') +
        'RETURN a.name AS source_name, a.uuid AS source_uuid, b.name AS target_name, b.uuid AS target_uuid, '
        f'e{{.*,fact_embedding:null}} AS edge, sources ORDER BY {ORDER}'
    )
    result, _, _ = await driver.execute_query(query, **args, routing_='r')
    rows = []
    verified = omitted = 0
    for raw in result[:limit]:
        row, checked, skipped = _materialize(raw)
        rows.append(row)
        verified += checked
        omitted += skipped
    truncated = len(result) > limit
    coverage = dict(group=group, project_scope=summary, offset=offset, limit=limit, returned=len(rows),
                    next_offset=offset + len(rows) if truncated else None, truncated=truncated,
                    history=True, kinds=kinds, verified_spans=verified, omitted_spans=omitted)
    return dict(rows=rows, truncated=truncated, coverage=coverage)
