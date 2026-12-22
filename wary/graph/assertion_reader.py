"""Opt-in assertion read over unchanged, eligible records.claim leaves.

Correspondence lookup may inspect retained family history, including later
witnesses. Only its identity/seal is public; evidence always comes from the
separately eligible hydrated leaves. No model, index or durable singleton ID.
"""
from __future__ import annotations

from copy import deepcopy

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner

from wary.graph.assertion_correspondence import validate_entry


class AssertionCorrespondenceError(ValueError):
    """A stored identity anomaly, safe to disclose without provider/source payloads."""
    def __init__(self, reason, *, row=None, group_id=None):
        super().__init__(reason)
        row = row or {}
        self.detail = dict(code='assertion_correspondence_anomaly', reason=reason,
                           edge_uuid=str(row.get('uuid') or '')[:160],
                           source_logical_id=str(row.get('source_logical_id') or '')[:200],
                           assertion_group_id=str(group_id or row.get('assertion_group_id') or '')[:160])


def resolve_entries(rows):
    """Validate metadata hosts and resolve each original source family exactly once."""
    by_family, by_group, hosts = {}, {}, {}
    for row in rows:
        text, group_id = row.get('correspondence'), row.get('assertion_group_id')
        if text is None and group_id is None:
            continue
        if not text or not group_id:
            raise AssertionCorrespondenceError('Incomplete assertion correspondence properties', row=row)
        try:
            entry = validate_entry(text, group_id=group_id)
        except ValueError as exc:
            raise AssertionCorrespondenceError('Malformed or unsealed stored correspondence', row=row) from exc
        witness = next((w for w in entry['witnesses'] if w['edge_uuid'] == row['uuid']), None)
        actual = (row['record_id'], row['source_logical_id'], row['source_ref'])
        if witness is None or actual != (witness['record_id'], witness['source_logical_id'], witness['source_ref']):
            raise AssertionCorrespondenceError('Correspondence is not attached to its original witness', row=row)
        if group_id in by_group and by_group[group_id] != entry:
            raise AssertionCorrespondenceError('Conflicting assertion correspondence seals', row=row)
        by_group[group_id] = entry
        hosts[row['uuid']] = entry
        for logical in entry['source_logical_ids']:
            if logical in by_family and by_family[logical] != entry:
                raise AssertionCorrespondenceError('Source family belongs to conflicting assertion groups', row=row)
            by_family[logical] = entry
    return by_family, hosts


def grouped_leaves(candidates, hydrated, mapping, *, limit, candidate_window):
    """Pure assembly; callers supply ranked candidates and complete eligible families."""
    if type(limit) is not int or limit < 1:
        raise ValueError('Assertion limit must be a positive integer')
    units, seen, record_edges = {}, {}, {}
    for leaf in candidates:
        logical, uid = leaf['logical'], leaf['uuid']
        entry = mapping.get(logical)
        key = ('group', entry['assertion_group_id']) if entry else ('family', logical) if logical else ('edge', uid)
        if key not in units:
            units[key] = dict(assertion_group_id=entry['assertion_group_id'] if entry else None,
                              representative_logical_id=entry['representative_logical_id'] if entry else logical,
                              review_plan_revision=entry['review_plan_revision'] if entry else None,
                              correspondence_digest=entry['entry_digest'] if entry else None,
                              best_candidate_uuid=uid, source_families={})
    # Candidates first preserve their original per-family order and scores;
    # additional eligible revisions never gain a query score from a sibling.
    for leaf in [*candidates, *hydrated]:
        logical, uid = leaf['logical'], leaf['uuid']
        if uid in seen:
            old = {k: v for k, v in seen[uid].items() if k not in ('rerank_score', 'superseded_match')}
            new = {k: v for k, v in leaf.items() if k not in ('rerank_score', 'superseded_match')}
            if old != new:
                raise AssertionCorrespondenceError('Conflicting leaf payload for one original edge',
                                                   row=dict(uuid=uid, source_logical_id=logical))
            continue
        entry = mapping.get(logical)
        key = ('group', entry['assertion_group_id']) if entry else ('family', logical) if logical else ('edge', uid)
        if key not in units:
            continue
        record_id = leaf.get('record')
        if record_id and record_id in record_edges and record_edges[record_id] != uid:
            raise AssertionCorrespondenceError('One original record identity has conflicting edges',
                                               row=dict(uuid=uid, source_logical_id=logical))
        if record_id:
            record_edges[record_id] = uid
        seen[uid] = leaf
        family = units[key]['source_families'].setdefault(logical or uid, dict(logical=logical, revisions=[]))
        family['revisions'].append(deepcopy(leaf))
    ordered = []
    for unit in units.values():
        families = unit['source_families']
        representative = families.get(unit['representative_logical_id'])
        display = (representative or next(iter(families.values())))['revisions'][0]
        ordered.append(dict(unit,
                            representative_logical_id=unit['representative_logical_id'] if representative else None,
                            source_families=list(families.values()),
                            display_leaf_uuid=display['uuid'], display_logical_id=display['logical'],
                            display_statement=display['statement'],
                            display_basis='eligible representative family' if representative else
                                          'best-ranked eligible fallback',
                            evidence_interpretation='Source revisions and repeated drafts are not independent corroboration.'))
    returned = ordered[:limit]
    return dict(assertions=returned,
                counts=dict(ranked_candidate_leaves=len(candidates), hydrated_eligible_leaves=len(seen),
                            units_before_limit=len(ordered), requested_unit_limit=limit, returned_units=len(returned),
                            returned_leaves=sum(len(f['revisions']) for u in returned for f in u['source_families']),
                            omitted_units_due_to_limit=max(0, len(ordered)-limit), underfilled=len(returned)<limit),
                candidate_window=dict(limit=candidate_window, filled=len(candidates)>=candidate_window,
                                      finite=True, continuation=False),
                ordering='best original eligible candidate order; no repetition-score aggregation',
                limitations=['Finite ranked candidate window; grouping can underfill the requested unit limit.',
                             'Hydration completes eligible source families only for units found in that window.',
                             'Source-time/currentness semantics match ordinary search, not historical ingestion time.',
                             'Search, metadata and hydration are separate read queries, not an atomic snapshot.'])


async def read_grouped(driver, group, candidates, *, contracts, render, limit=10,
                       history=False, kind=None, before=None, scope=None, candidate_window=30,
                       kinds=None, subject_uuid=None):
    """Resolve retained witness metadata, then hydrate with ordinary search eligibility."""
    if not candidates:
        return grouped_leaves([], [], {}, limit=limit, candidate_window=candidate_window)
    from graphiti_core.edges import get_entity_edge_from_record
    from graphiti_core.models.edges.edge_db_queries import get_entity_edge_return_query
    from wary.recall import canonical_search, supersession

    async def metadata(logicals):
        rows, _, _ = await driver.execute_query(
            owner.schema_text('MATCH ()-[e:RELATES_TO]->() WHERE e.group_id = $group AND e.wary_committed = true '
            'AND e.wary_contract IN $contracts AND e.wary_logical_id IN $logicals '
            'AND (e.wary_assertion_group_id IS NOT NULL OR e.wary_assertion_correspondence IS NOT NULL) '
            'RETURN e.uuid AS uuid, e.wary_record_id AS record_id, e.wary_logical_id AS source_logical_id, '
            'e.wary_source_ref AS source_ref, e.wary_assertion_group_id AS assertion_group_id, '
            'e.wary_assertion_correspondence AS correspondence'),
            group=group, contracts=list(contracts), logicals=sorted(logicals), routing_='r')
        return [dict(row) for row in rows]

    logicals = {leaf['logical'] for leaf in candidates if leaf.get('logical')}
    first = await metadata(logicals)
    mapping, _ = resolve_entries(first)
    expanded = logicals | {lid for entry in mapping.values() for lid in entry['source_logical_ids']}
    rows = first if expanded == logicals else await metadata(expanded)
    mapping, hosts = resolve_entries(rows)
    # Every sealed witness must still be a committed, served member in this group.
    for entry in mapping.values():
        if any(hosts.get(w['edge_uuid']) != entry for w in entry['witnesses']):
            raise AssertionCorrespondenceError('Correspondence witness missing or changed',
                                               group_id=entry['assertion_group_id'])
    args = dict(group=group, contracts=list(contracts), logicals=sorted(expanded),
                candidate_uuids=[leaf['uuid'] for leaf in candidates],
                kind=kind, before=before, history=bool(history))
    if scope is not None:
        args.update(project_uuids=scope['ids'], project_names=scope['names'])
    extra = ''
    if kinds is not None:
        args['kinds'] = list(kinds)
        extra += ' AND e.name IN $kinds'
    followed_uuids = [leaf['uuid'] for leaf in candidates if leaf.get('superseded_match') and leaf.get('uuid')]
    followed_logicals = {leaf['logical'] for leaf in candidates if leaf.get('superseded_match') and leaf.get('logical')}
    if followed_logicals:
        for lid in list(followed_logicals):
            entry = mapping.get(lid)
            if entry is not None:
                followed_logicals.update(entry['source_logical_ids'])
    if subject_uuid is not None:
        args['subject_uuid'] = subject_uuid
        if followed_uuids or followed_logicals:
            clauses = ['endNode(e).uuid = $subject_uuid']
            if followed_uuids:
                args['followed_uuids'] = followed_uuids
                clauses.append('e.uuid IN $followed_uuids')
            if followed_logicals:
                args['followed_logicals'] = sorted(followed_logicals)
                clauses.append(owner.schema_text('e.wary_logical_id IN $followed_logicals'))
            extra += ' AND (' + ' OR '.join(clauses) + ')'
        else:
            extra += ' AND endNode(e).uuid = $subject_uuid'
    rows, _, _ = await driver.execute_query(
        owner.schema_text(
            'CALL () { '
            'MATCH (:Entity)-[e:RELATES_TO]->(:Entity) '
            'WHERE e.group_id = $group AND e.uuid IN $candidate_uuids RETURN e '
            'UNION '
            'MATCH (:Entity)-[e:RELATES_TO]->(:Entity) '
            'WHERE e.group_id = $group AND e.wary_logical_id IN $logicals RETURN e '
            '} WITH DISTINCT e WHERE '
        ) +
        canonical_search.eligibility(history=history, scope=scope) +
        extra +
        ' RETURN ' + get_entity_edge_return_query(driver.provider) +
        ' ORDER BY e.uuid', **args, routing_='r')
    hydrated = [leaf for row in rows if (leaf := render(get_entity_edge_from_record(row, driver.provider))) is not None]
    if not history:
        hydrated = [leaf for leaf in hydrated if not supersession.is_actively_superseded(leaf.get('relations'), before=before)]
    # Separate queries can observe a transition between search and hydration. Never
    # retain an old candidate merely because it was eligible in the earlier query.
    eligible_ids = {leaf['uuid'] for leaf in hydrated}
    candidates = [leaf for leaf in candidates if leaf['uuid'] in eligible_ids]
    return grouped_leaves(candidates, hydrated, mapping, limit=limit, candidate_window=candidate_window)
