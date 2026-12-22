"""Shared read-only structural graph-health queries for Graph Gallery, MCP readers, and specialist scouts.

Single source of truth for bounded Cypher diagnostics (`contract_matrix`, `supersession_candidates`,
`duplicate_names`, `duplicate_aliases`, `bloated_names`, `self_loops`, `untyped_or_isolated`,
`type_outliers` / `suspect_software_types`, `unreviewed_part_of`, `orphan_artifacts`, `side_stage_episodes`)
plus deterministic structural scout entrypoints (`list_zero_alias_nodes`, `inspect_graph_anomalies`,
`find_duplicate_node_candidates`).

Every query is strictly read-only (`READ` session / `routing_='r'`), pinned to one `group_id`, bounded by `LIMIT`,
and structured to filter/aggregate BEFORE checking `published_node()` so 24k+ entity graphs answer in sub-second
to low-second latency.
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Any

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)

from wary.graph import backup, records
from wary.intake import owner
from wary.recall import supersession

MAX_LIMIT = 100
DEFAULT_LIMIT = 30
SERVED_CONTRACTS = list(records.SERVED)
ALLOWED_LABELS = frozenset(records.SUBJECT_TYPES)

def _committed_edge(alias: str, group: str = '$g') -> str:
    """O(1) committed-edge filter for structural diagnostics (avoids nested full-graph legacy witness scans)."""
    return owner.schema_text(
        f"({alias}.group_id = {group} AND {alias}.wary_committed = true)"
    )


def _committed_node(alias: str, group: str = '$g') -> str:
    """O(degree) published-node filter for structural diagnostics across 24k+ entity graphs.

    Matches nodes reachable through a committed RELATES_TO edge, a committed screened MENTIONS episode,
    or a published wary-artifact passage—strictly excluding uncommitted/unscreened staged nodes without
    triggering quadratic `ep.uuid IN witness.episodes` scans across 70k+ edges.
    """
    return owner.schema_text(
        f"({alias}.group_id = {group} AND ("
        f"EXISTS {{ MATCH ({alias})-[link:RELATES_TO {{group_id:{group},wary_committed:true}}]-(:Entity {{group_id:{group}}}) }} "
        f"OR EXISTS {{ MATCH (ep:Episodic {{group_id:{group},wary_committed:true}})-[m:MENTIONS {{group_id:{group}}}]->({alias}) "
        f"WHERE coalesce(m.wary_committed,true) AND ep.wary_screen_status IN ['screen_passed','sanitized_note'] }} "
        f"OR ({alias}:Artifact AND {alias}.wary_contract='wary-artifact' AND "
        f"EXISTS {{ MATCH (:ArtifactPassage {{group_id:{group}}})-[:PASSAGE_OF {{group_id:{group}}}]->({alias}) }})))"
    )


_PUBLISHED_EDGE = _committed_edge('r', '$g')
_PUBLISHED_NODE = _committed_node('n', '$g')
_PUBLISHED_NODE_X = _committed_node('x', '$g')


def _bounded_limit(limit: int, *, default: int = DEFAULT_LIMIT) -> int:
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f'limit must be an integer between 1 and {MAX_LIMIT}.')
    return limit


def _validate_label(label: str | None) -> str | None:
    if label is None or label == '':
        return None
    if not isinstance(label, str) or label not in ALLOWED_LABELS:
        raise ValueError(f'label must be one of {", ".join(sorted(ALLOWED_LABELS))}.')
    return label


@contextmanager
def _read_session(session=None):
    """Yield caller's Neo4j session or open/close a short-lived strictly read-only session."""
    if session is not None:
        yield session
        return
    db = owner.neo4j_settings()['database']
    drv = backup.driver()
    try:
        with drv.session(database=db, default_access_mode='READ') as read_sess:
            yield read_sess
    finally:
        drv.close()


def gallery_queries() -> dict[str, str]:
    """Return the 7 Gallery diagnostic Cypher templates keyed by view name (uses ONLY `$g` and `$contracts`).

    Every query filters anomalous candidates and applies a bounded pre-limit BEFORE `published_node()`
    so Graph Gallery and structural scouts never scan 24k+ entities through nested `EXISTS` predicates.
    """
    not_suspended = supersession.suspended_by_exclusion_cypher('r')
    return {
        'contract_matrix': owner.schema_text(
            'MATCH (:Entity {group_id:$g})-[r:RELATES_TO {group_id:$g}]->(:Entity {group_id:$g}) '
            'RETURN coalesce(r.wary_contract, \'(none)\') AS contract, coalesce(r.name, \'(none)\') AS kind, count(r) AS total, '
            f'sum(CASE WHEN r.wary_committed=true AND r.wary_current=true AND r.invalid_at IS NULL AND {not_suspended} THEN 1 ELSE 0 END) AS current, '
            f'sum(CASE WHEN r.invalid_at IS NOT NULL OR coalesce(r.wary_current,false)=false OR NOT ({not_suspended}) THEN 1 ELSE 0 END) AS historical, '
            'sum(CASE WHEN r.valid_at = r.created_at THEN 1 ELSE 0 END) AS eq_created, '
            'sum(CASE WHEN r.wary_source_ref IS NULL OR r.wary_source_ref=\'\' THEN 1 ELSE 0 END) AS missing_source_ref, '
            'sum(CASE WHEN r.wary_evidence IS NULL OR r.wary_evidence=\'\' OR r.wary_evidence=\'[]\' THEN 1 ELSE 0 END) AS missing_evidence, '
            'sum(CASE WHEN size(coalesce(r.episodes,[]))=0 THEN 1 ELSE 0 END) AS missing_episodes '
            'ORDER BY total DESC, contract, kind'
        ),
        'supersession_candidates': (
            owner.schema_text(
                'MATCH (:Entity {group_id:$g})-[r:RELATES_TO {group_id:$g}]->(s:Entity {group_id:$g}) '
                f'WHERE r.wary_committed=true AND r.wary_current=true AND r.invalid_at IS NULL AND {not_suspended} '
                'AND r.name IN [\'DECISION\',\'CORRECTION\',\'REQUIREMENT\',\'OWNS\',\'USES\',\'PROJECT_STATE\'] '
                'AND r.valid_at IS NOT NULL AND NOT s:Person '
                'WITH s, count(r) AS active_records, collect(DISTINCT r.name) AS kinds, '
                'count(DISTINCT substring(toString(r.valid_at),0,10)) AS distinct_days, '
                'toString(min(r.valid_at)) AS earliest_valid, toString(max(r.valid_at)) AS latest_valid '
                'WHERE active_records >= 3 AND distinct_days >= 2 '
                'RETURN s.uuid AS uuid, s.name AS name, labels(s) AS labels, s.wary_scope AS scope, '
                'active_records, distinct_days, kinds, earliest_valid, latest_valid '
                'ORDER BY distinct_days DESC, active_records DESC, s.name LIMIT 35'
            )
        ),
        'duplicate_names': (
            owner.schema_text(
                'MATCH (n:Entity {group_id:$g}) WHERE n.name IS NOT NULL AND trim(n.name) <> \'\' '
                'WITH replace(replace(replace(toLower(trim(n.name)), \' \', \'\'), \'-\', \'\'), \'_\', \'\') AS norm_key, collect(n) AS raw_nodes '
                'WHERE size(raw_nodes) > 1 '
                'WITH norm_key, raw_nodes, size(raw_nodes) AS raw_count ORDER BY raw_count DESC, norm_key LIMIT 70 '
                'UNWIND raw_nodes[0..6] AS x '
                f'WITH norm_key, x WHERE {_PUBLISHED_NODE_X} '
                'CALL (x) { MATCH (:Entity {group_id:$g})-[r:RELATES_TO {group_id:$g}]->(x) '
                'WHERE r.wary_contract IN $contracts AND r.wary_committed=true '
                f'AND r.wary_current=true AND r.invalid_at IS NULL AND {not_suspended} RETURN count(r) AS in_current }} '
                'CALL (x) { MATCH (x)-[r:RELATES_TO {group_id:$g}]->(:Entity {group_id:$g}) '
                'WHERE r.wary_contract IN $contracts AND r.wary_committed=true '
                f'AND r.wary_current=true AND r.invalid_at IS NULL AND {not_suspended} RETURN count(r) AS out_current }} '
                'WITH norm_key, collect({uuid:x.uuid, name:x.name, labels:labels(x), scope:x.wary_scope, '
                'in_current:in_current, out_current:out_current}) AS candidates '
                'WHERE size(candidates) > 1 '
                'RETURN norm_key, size(candidates) AS node_count, candidates ORDER BY node_count DESC, norm_key LIMIT 35'
            )
        ),
        'duplicate_aliases': owner.schema_text(
            'MATCH (n:Entity {group_id:$g}) WHERE size(coalesce(n.wary_aliases,[])) > 0 '
            'WITH n, n.wary_aliases AS raw_aliases '
            'UNWIND raw_aliases AS a '
            'WITH n, raw_aliases, collect(DISTINCT toLower(trim(a))) AS uniq_aliases '
            'WHERE size(raw_aliases) > size(uniq_aliases) OR toLower(trim(n.name)) IN uniq_aliases '
            'WITH n, raw_aliases, size(raw_aliases) - size(uniq_aliases) AS duplicate_count, '
            'toLower(trim(n.name)) IN uniq_aliases AS repeats_name '
            'ORDER BY duplicate_count DESC, repeats_name DESC, n.name, n.uuid LIMIT 120 '
            f'WHERE {_PUBLISHED_NODE} '
            'RETURN n.uuid AS uuid, n.name AS name, labels(n) AS labels, n.wary_scope AS scope, raw_aliases AS aliases, '
            'duplicate_count, repeats_name LIMIT 40'
        ),
        'bloated_names': (
            owner.schema_text(
                'MATCH (n:Entity {group_id:$g}) WHERE size(coalesce(n.name,\'\')) >= 65 '
                'WITH n ORDER BY size(n.name) DESC, n.uuid LIMIT 120 '
                f'WHERE {_PUBLISHED_NODE} '
                'WITH n LIMIT 40 '
                'CALL (n) { MATCH (n)-[r:RELATES_TO {group_id:$g}]-(:Entity {group_id:$g}) WHERE r.wary_committed=true '
                'RETURN count(DISTINCT r) AS records } '
                'RETURN n.uuid AS uuid, n.name AS name, size(n.name) AS length, labels(n) AS labels, n.wary_scope AS scope, records '
                'ORDER BY length DESC, n.uuid'
            )
        ),
        'self_loops': owner.schema_text(
            'MATCH (n:Entity {group_id:$g})-[r:RELATES_TO {group_id:$g}]->(n) '
            'WITH n, r ORDER BY r.valid_at DESC, r.uuid LIMIT 120 '
            f'WHERE {_PUBLISHED_EDGE} '
            'RETURN n.uuid AS uuid, n.name AS name, labels(n) AS labels, r.uuid AS edge_uuid, r.name AS kind, '
            'r.wary_contract AS contract, r.fact AS fact, r.wary_current AS current LIMIT 40'
        ),
        'untyped_or_isolated': owner.schema_text(
            'MATCH (n:Entity {group_id:$g}) '
            'WHERE size(labels(n)) <= 1 '
            'OR (NOT EXISTS { MATCH (n)-[:RELATES_TO {group_id:$g}]-(:Entity {group_id:$g}) } '
            'AND NOT EXISTS { MATCH (:Episodic {group_id:$g})-[m:MENTIONS {group_id:$g}]->(n) WHERE coalesce(m.wary_committed,true) }) '
            'WITH n, size(labels(n)) <= 1 AS untyped, '
            'NOT EXISTS { MATCH (n)-[:RELATES_TO {group_id:$g}]-(:Entity {group_id:$g}) } AS no_records, '
            'NOT EXISTS { MATCH (:Episodic {group_id:$g})-[m:MENTIONS {group_id:$g}]->(n) WHERE coalesce(m.wary_committed,true) } AS no_mentions '
            'ORDER BY untyped DESC, n.name, n.uuid LIMIT 120 '
            f'WHERE {_PUBLISHED_NODE} '
            'WITH n, untyped, no_records, no_mentions LIMIT 40 '
            'CALL (n) { MATCH ({group_id:$g})-[p:PASSAGE_OF {group_id:$g}]->(n) RETURN count(p) AS passages } '
            'RETURN n.uuid AS uuid, n.name AS name, labels(n) AS labels, n.wary_scope AS scope, untyped, no_records, no_mentions, passages '
            'ORDER BY untyped DESC, (passages = 0) DESC, n.name, n.uuid'
        ),
    }


def _zero_alias_query(label: str | None, url_only: bool) -> str:
    label_clause = f' AND "{label}" IN labels(n)' if label else ' AND NOT n:Person AND NOT n:Assistant'
    url_filter = " AND (r.fact CONTAINS 'http://' OR r.fact CONTAINS 'https://')" if url_only else ''
    not_suspended = supersession.suspended_by_exclusion_cypher('r')
    return (
        owner.schema_text(
            'MATCH (:Entity {group_id:$g})-[r:RELATES_TO {group_id:$g}]->(n:Entity {group_id:$g}) '
            f'WHERE r.wary_committed=true AND r.wary_current=true AND r.invalid_at IS NULL AND {not_suspended} '
            f'AND r.wary_contract IN $contracts{url_filter} '
            f'AND size(coalesce(n.wary_aliases,[])) = 0{label_clause} '
            'WITH n, count(r) AS in_current, '
            'sum(CASE WHEN r.fact CONTAINS \'http://\' OR r.fact CONTAINS \'https://\' THEN 1 ELSE 0 END) AS url_edges '
            'WHERE in_current >= $min_records '
            'WITH n, in_current, url_edges '
            'ORDER BY url_edges DESC, in_current DESC, n.name, n.uuid LIMIT $limit '
            'RETURN n.uuid AS uuid, n.name AS name, labels(n) AS labels, n.wary_scope AS scope, '
            'in_current AS mentions, in_current, url_edges'
        )
    )


def _duplicate_candidates_query(label: str | None) -> str:
    label_clause = f' AND "{label}" IN labels(n)' if label else ''
    not_suspended = supersession.suspended_by_exclusion_cypher('r')
    return (
        owner.schema_text(
            'MATCH (n:Entity {group_id:$g}) WHERE n.name IS NOT NULL AND trim(n.name) <> \'\' '
            f'{label_clause} '
            'WITH replace(replace(replace(toLower(trim(n.name)), \' \', \'\'), \'-\', \'\'), \'_\', \'\') AS norm_key, collect(n) AS raw_nodes '
            'WHERE size(raw_nodes) > 1 '
            'WITH norm_key, raw_nodes, size(raw_nodes) AS raw_count ORDER BY raw_count DESC, norm_key LIMIT $scan_limit '
            'UNWIND raw_nodes[0..6] AS x '
            f'WITH norm_key, x WHERE {_PUBLISHED_NODE_X} '
            'CALL (x) { MATCH (:Entity {group_id:$g})-[r:RELATES_TO {group_id:$g}]->(x) '
            f'WHERE r.wary_contract IN $contracts AND r.wary_committed=true AND r.wary_current=true AND r.invalid_at IS NULL AND {not_suspended} '
            'RETURN count(r) AS in_current } '
            'CALL (x) { MATCH (x)-[r:RELATES_TO {group_id:$g}]->(:Entity {group_id:$g}) '
            f'WHERE r.wary_contract IN $contracts AND r.wary_committed=true AND r.wary_current=true AND r.invalid_at IS NULL AND {not_suspended} '
            'RETURN count(r) AS out_current } '
            'WITH norm_key, collect({uuid:x.uuid, name:x.name, labels:labels(x), scope:x.wary_scope, '
            'aliases:coalesce(x.wary_aliases,[]), in_current:in_current, out_current:out_current}) AS candidates '
            'WHERE size(candidates) > 1 '
            'RETURN norm_key, size(candidates) AS node_count, candidates '
            'ORDER BY node_count DESC, norm_key LIMIT $limit'
        )
    )


def _extra_anomaly_queries() -> dict[str, str]:
    type_outliers_q = owner.schema_text(
        'MATCH (n:Entity:Software {group_id:$g}) '
        'WHERE (size(coalesce(n.name,\'\')) >= 65 '
        'OR toLower(trim(n.name)) IN $non_sw_single '
        'OR any(h IN $non_sw_heads WHERE toLower(trim(n.name)) ENDS WITH (\' \' + h))) '
        'WITH n ORDER BY size(n.name) DESC, n.name, n.uuid LIMIT $scan_limit '
        f'WHERE {_PUBLISHED_NODE} '
        'RETURN n.uuid AS uuid, n.name AS name, labels(n) AS labels, n.wary_scope AS scope '
        'LIMIT $limit'
    )
    return {
        'type_outliers': type_outliers_q,
        'suspect_software_types': type_outliers_q,
        'unreviewed_part_of': owner.schema_text(
            'MATCH (a:Entity {group_id:$g})-[r:RELATES_TO {group_id:$g}]->(b:Entity {group_id:$g}) '
            'WHERE r.name = \'PART_OF\' AND r.wary_committed=true AND r.wary_current=true AND r.invalid_at IS NULL '
            'AND coalesce(r.wary_stance, \'proposed\') = \'proposed\' '
            'WITH a, r, b ORDER BY r.valid_at DESC, r.uuid LIMIT $scan_limit '
            'RETURN a.uuid AS source_uuid, a.name AS source_name, labels(a) AS source_labels, '
            'b.uuid AS target_uuid, b.name AS target_name, labels(b) AS target_labels, '
            'r.wary_contract AS contract, r.wary_stance AS stance, left(coalesce(r.fact,\'\'), 180) AS fact '
            'LIMIT $limit'
        ),
        'orphan_artifacts': owner.schema_text(
            'MATCH (n:Entity:Artifact {group_id:$g}) '
            'WHERE NOT EXISTS { MATCH (n)-[:RELATES_TO {group_id:$g}]-(:Entity {group_id:$g}) } '
            'WITH n, NOT EXISTS { MATCH (:Episodic {group_id:$g})-[m:MENTIONS {group_id:$g}]->(n) '
            'WHERE coalesce(m.wary_committed,true) } AS no_mentions '
            'ORDER BY no_mentions DESC, n.name, n.uuid LIMIT $scan_limit '
            f'WHERE {_PUBLISHED_NODE} '
            'RETURN n.uuid AS uuid, n.name AS name, labels(n) AS labels, n.wary_scope AS scope, no_mentions '
            'LIMIT $limit'
        ),
        'side_stage_episodes': owner.schema_text(
            'MATCH (e:Episodic {group_id:$g}) '
            'WHERE e.wary_source_kind = $side_kind '
            'RETURN e.uuid AS episode_uuid, e.name AS name, e.wary_source_ref AS source_ref, '
            'toString(e.valid_at) AS valid_at, left(coalesce(e.content,\'\'), 120) AS excerpt '
            'ORDER BY e.valid_at DESC, e.uuid LIMIT $limit'
        ),
    }


DEFAULT_ANOMALY_CHECKS = (
    'type_outliers',
    'unreviewed_part_of',
    'orphan_artifacts',
    'self_loops',
    'bloated_names',
    'duplicate_aliases',
    'side_stage_episodes',
)
ALL_ANOMALY_CHECKS = tuple(dict.fromkeys((
    *DEFAULT_ANOMALY_CHECKS,
    'suspect_software_types',
    'untyped_or_isolated',
    'duplicate_names',
    'supersession_candidates',
    'contract_matrix',
)))


def _resolve_anomaly_checks(
    kind: str | None,
    checks: list[str] | tuple[str, ...] | None,
) -> tuple[list[str], dict[str, str]]:
    if checks is not None:
        selected = list(checks)
    elif kind is None or kind == '' or kind == 'all':
        selected = list(DEFAULT_ANOMALY_CHECKS)
    else:
        selected = [kind]
    unknown = [c for c in selected if c not in ALL_ANOMALY_CHECKS]
    if unknown:
        raise ValueError(f'Unknown anomaly check(s): {", ".join(unknown)}. Allowed: {", ".join(ALL_ANOMALY_CHECKS)}.')
    all_q = {**gallery_queries(), **_extra_anomaly_queries()}
    return selected, {name: all_q[name] for name in selected}


def _anomaly_params(group: str, limit: int) -> dict[str, Any]:
    return {
        'g': group,
        'contracts': SERVED_CONTRACTS,
        'limit': limit,
        'scan_limit': min(limit * 3, MAX_LIMIT * 3),
        'side_kind': records.SIDE_STAGE_SOURCE_KIND,
        'non_sw_single': sorted(records._NON_SOFTWARE_SINGLE_WORDS),
        'non_sw_heads': sorted(records._NON_SOFTWARE_CONCEPT_HEADS),
    }


def _postprocess_anomaly_rows(name: str, rows: list[dict[str, Any]], lim: int) -> list[dict[str, Any]]:
    data = [dict(r) for r in rows][:lim]
    if name in ('type_outliers', 'suspect_software_types'):
        data = [r for r in data if records.normalize_software_label(r.get('name') or '', 'Software') != 'Software']
    return data


def list_zero_alias_nodes(
    group: str,
    *,
    min_mentions: int = 2,
    min_records: int | None = None,
    label: str | None = None,
    url_only: bool = False,
    limit: int = DEFAULT_LIMIT,
    session=None,
) -> dict[str, Any]:
    """Bounded read-only scout for high-traffic published entities carrying zero `wary_aliases`."""
    lim = _bounded_limit(limit)
    lbl = _validate_label(label)
    threshold = min_mentions if min_records is None else min_records
    if type(threshold) is not int or threshold < 0:
        raise ValueError('min_mentions must be a nonnegative integer.')
    with _read_session(session) as read_sess:
        items = read_sess.run(
            _zero_alias_query(lbl, bool(url_only)),
            g=group, contracts=SERVED_CONTRACTS, min_records=threshold, limit=lim,
        ).data()
    return {
        'group': group,
        'label': lbl,
        'min_mentions': threshold,
        'min_records': threshold,
        'url_only': bool(url_only),
        'count': len(items),
        'nodes': items,
    }


def find_duplicate_node_candidates(
    group: str,
    *,
    label: str | None = None,
    limit: int = DEFAULT_LIMIT,
    session=None,
) -> dict[str, Any]:
    """Bounded read-only scout for normalized-name duplicate entity clusters."""
    lim = _bounded_limit(limit)
    lbl = _validate_label(label)
    with _read_session(session) as read_sess:
        clusters = read_sess.run(
            _duplicate_candidates_query(lbl),
            g=group, contracts=SERVED_CONTRACTS, limit=lim, scan_limit=min(lim * 3, MAX_LIMIT * 3),
        ).data()
    return {
        'group': group,
        'label': lbl,
        'cluster_count': len(clusters),
        'clusters': clusters,
    }


def inspect_graph_anomalies(
    group: str,
    *,
    kind: str = 'all',
    checks: list[str] | tuple[str, ...] | None = None,
    limit: int = DEFAULT_LIMIT,
    session=None,
) -> dict[str, Any]:
    """Bounded read-only structural health audit across selected anomaly checks."""
    lim = _bounded_limit(limit)
    selected, qmap = _resolve_anomaly_checks(kind, checks)
    params = _anomaly_params(group, lim)
    results: dict[str, dict[str, Any]] = {}
    total = 0
    with _read_session(session) as read_sess:
        for name in selected:
            raw = read_sess.run(qmap[name], **params).data()
            data = _postprocess_anomaly_rows(name, raw, lim)
            results[name] = {'count': len(data), 'rows': data}
            if name != 'contract_matrix':
                total += len(data)
    return {'group': group, 'kind': kind, 'limit': lim, 'total_flagged': total, 'checks': results}


async def list_zero_alias_nodes_async(
    driver,
    group: str,
    *,
    min_mentions: int = 2,
    min_records: int | None = None,
    label: str | None = None,
    url_only: bool = False,
    limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    """Async variant for `graphiti_core` async Neo4j drivers."""
    lim = _bounded_limit(limit)
    lbl = _validate_label(label)
    threshold = min_mentions if min_records is None else min_records
    if type(threshold) is not int or threshold < 0:
        raise ValueError('min_mentions must be a nonnegative integer.')
    rows, _, _ = await driver.execute_query(
        _zero_alias_query(lbl, bool(url_only)),
        g=group, contracts=SERVED_CONTRACTS, min_records=threshold, limit=lim, routing_='r',
    )
    items = [dict(r) for r in rows]
    return {
        'group': group,
        'label': lbl,
        'min_mentions': threshold,
        'min_records': threshold,
        'url_only': bool(url_only),
        'count': len(items),
        'nodes': items,
    }


async def find_duplicate_node_candidates_async(
    driver,
    group: str,
    *,
    label: str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    lim = _bounded_limit(limit)
    lbl = _validate_label(label)
    rows, _, _ = await driver.execute_query(
        _duplicate_candidates_query(lbl),
        g=group, contracts=SERVED_CONTRACTS, limit=lim, scan_limit=min(lim * 3, MAX_LIMIT * 3), routing_='r',
    )
    clusters = [dict(r) for r in rows]
    return {
        'group': group,
        'label': lbl,
        'cluster_count': len(clusters),
        'clusters': clusters,
    }


async def inspect_graph_anomalies_async(
    driver,
    group: str,
    *,
    kind: str = 'all',
    checks: list[str] | tuple[str, ...] | None = None,
    limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    lim = _bounded_limit(limit)
    selected, qmap = _resolve_anomaly_checks(kind, checks)
    params = _anomaly_params(group, lim)
    results: dict[str, dict[str, Any]] = {}
    total = 0
    for name in selected:
        rows, _, _ = await driver.execute_query(qmap[name], **params, routing_='r')
        data = _postprocess_anomaly_rows(name, rows, lim)
        results[name] = {'count': len(data), 'rows': data}
        if name != 'contract_matrix':
            total += len(data)
    return {'group': group, 'kind': kind, 'limit': lim, 'total_flagged': total, 'checks': results}


GOVERNING_CONTRADICTION_KINDS = ('DECISION', 'CORRECTION', 'REQUIREMENT')


def list_contradiction_candidates(
    group: str, limit: int = 15, session=None, *, before: str | None = None,
) -> dict[str, Any]:
    """Scout current, same-subject claims (same-kind or cross-kind governing) that warrant source review.

    Matches same-kind pairs across all followed kinds as well as cross-kind governing pairs among
    DECISION, CORRECTION, and REQUIREMENT on the same subject. Compares differing fact strings
    from distinct sources; does not adjudicate meaning, compare different subjects, or infer ties.
    """
    from datetime import datetime
    from wary.graph import currency
    from wary.recall import supersession

    if not isinstance(group, str) or not group.strip():
        raise ValueError('A graph group is required.')
    lim = _bounded_limit(limit)
    if before is not None:
        cutoff = datetime.fromisoformat(before)
        if cutoff.utcoffset() is None:
            raise ValueError('before must include a time zone.')
        before = cutoff.isoformat()
    # Bound both the seed scan and expansions per seed before globally ranking.
    # In historical `before` mode, fetch headroom so Python temporal `suspended_by` filtering does not underfill `limit`.
    scan_limit = min(lim * 12, 500)
    mates_per_seed = 3
    fetch_limit = min(max(lim * 4, lim + 20), 200) if before is not None else lim
    later_not_suspended = supersession.suspended_by_exclusion_cypher('later')
    earlier_not_suspended = supersession.suspended_by_exclusion_cypher('earlier')
    statement = owner.schema_text(f'''
        MATCH (:Entity {{group_id:$g}})-[later:RELATES_TO {{group_id:$g}}]->(subject:Entity {{group_id:$g}})
        WHERE later.wary_committed = true AND later.wary_current = true
          AND later.wary_contract IN $contracts AND later.name IN $kinds
          AND later.invalid_at IS NULL AND later.valid_at IS NOT NULL
          AND ($before IS NULL OR later.valid_at < datetime($before))
          AND ($before IS NOT NULL OR {later_not_suspended})
          AND later.wary_logical_id IS NOT NULL AND later.wary_source_ref IS NOT NULL
        WITH subject, later ORDER BY later.valid_at DESC, later.uuid LIMIT $scan_limit
        CALL (subject, later) {{
            MATCH (:Entity {{group_id:$g}})-[earlier:RELATES_TO {{group_id:$g}}]->(subject)
            WHERE earlier.wary_committed = true AND earlier.wary_current = true
              AND earlier.wary_contract IN $contracts
              AND (earlier.name = later.name
                   OR (earlier.name IN $governing_kinds AND later.name IN $governing_kinds))
              AND earlier.invalid_at IS NULL AND earlier.valid_at < later.valid_at
              AND ($before IS NOT NULL OR {earlier_not_suspended})
              AND earlier.wary_logical_id <> later.wary_logical_id
              AND earlier.wary_source_ref <> later.wary_source_ref
              AND earlier.fact <> later.fact
            RETURN earlier ORDER BY earlier.valid_at DESC, earlier.uuid LIMIT $mates_per_seed
        }}
        WITH subject, earlier, later
        ORDER BY later.valid_at DESC, earlier.valid_at DESC, later.uuid, earlier.uuid LIMIT $fetch_limit
        RETURN subject.uuid AS subject_uuid, subject.name AS subject_name, later.name AS kind,
               {{uuid:earlier.uuid, logical:earlier.wary_logical_id, kind:earlier.name,
                valid_at:toString(earlier.valid_at)}} AS earlier,
               {{uuid:later.uuid, logical:later.wary_logical_id, kind:later.name,
                valid_at:toString(later.valid_at)}} AS later,
               earlier.wary_relations AS _earlier_relations,
               later.wary_relations AS _later_relations
    ''')
    with _read_session(session) as read_sess:
        rows = read_sess.run(
            statement, g=group, contracts=SERVED_CONTRACTS, kinds=list(currency.FOLLOWED),
            governing_kinds=list(GOVERNING_CONTRADICTION_KINDS),
            before=before, scan_limit=scan_limit, mates_per_seed=mates_per_seed, fetch_limit=fetch_limit,
        ).data()
    cleaned_rows = []
    for raw_row in rows:
        row = dict(raw_row)
        e_rel = row.pop('_earlier_relations', None)
        l_rel = row.pop('_later_relations', None)
        if before is not None and (
            supersession.is_actively_superseded(e_rel, before=before)
            or supersession.is_actively_superseded(l_rel, before=before)
        ):
            continue
        cleaned_rows.append(row)
        if len(cleaned_rows) >= lim:
            break
    candidates = [dict(row, candidate_id=currency.pair_id(row['earlier'], row['later'])) for row in cleaned_rows]
    return {'group': group, 'before': before, 'limit': lim, 'scan_limit': scan_limit,
            'mates_per_seed': mates_per_seed, 'count': len(candidates), 'candidates': candidates}
