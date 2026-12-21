"""Opt-in broad canonical search: filter relationships before channel limits.

No separate store, subject restriction or persistent eligible-ID cache. The semantic channel uses the claim vector
index when it is ONLINE (index_online) and the exact scan otherwise.
Use the vendor's embedding, cosine scale, channel sizes and RRF unchanged.
"""
import asyncio
import os
import re
import time

from pathlib import Path
import sys

if __package__:
    from wary.recall import node_reads
    from wary.intake import owner
    from wary.recall import project_scope
    from wary.recall import supersession
else:
    from wary.recall import node_reads
    from wary.intake import owner
    from wary.recall import project_scope
    from wary.recall import supersession

from graphiti_core.edges import get_entity_edge_from_record
from graphiti_core.models.edges.edge_db_queries import get_entity_edge_return_query
from graphiti_core.search.search_utils import DEFAULT_MIN_SCORE, fulltext_query, rrf

published_edge = node_reads.published_edge

VERSION = 'canonical-broad-1'
DIRECT_KINDS = frozenset({'DECISION', 'CORRECTION', 'REQUIREMENT'})
SUPERSEDED_PROBE_LIMIT = 6
SUPERSEDED_SCAN_CAP = 256
SUPERSEDED_MAX_HOPS = 3
_QUERY_TOKEN_RE = re.compile(r'[a-z0-9]+')
_QUERY_STOPWORDS = frozenset({
    'the', 'and', 'for', 'with', 'that', 'this', 'from', 'what', 'about', 'into',
    'your', 'our', 'are', 'was', 'were', 'not', 'but', 'have', 'has', 'had', 'use',
})
# Eligible now, or as of $before (a timezone-aware ISO time, for replaying a past turn): the same rule as the legacy
# reader's eligible-id query (records._legacy_search_edges): a current committed record of a served contract, valid
# before that moment, and not yet replaced then (invalid_at null, or set at or after $before). With $before null it is
# exactly the original current-only rule, plus exclusion of active `suspended_by` links (whose invalid_at stays null).
CURRENT = (
    owner.schema_text('e.group_id = $group AND e.wary_committed = true AND e.wary_contract IN $contracts '
    'AND e.wary_current = true AND ($kind IS NULL OR e.name = $kind) '
    'AND ($before IS NULL OR e.valid_at < datetime($before)) '
    'AND (e.invalid_at IS NULL OR ($before IS NOT NULL AND e.invalid_at >= datetime($before))) '
    'AND ($before IS NOT NULL OR ') + supersession.suspended_by_exclusion_cypher('e') + ') AND ' + published_edge('e')
)


def eligibility(*, history=False, scope=None, exclude_kinds=None):
    """Shared relationship eligibility for ranked search and assertion hydration.

    Source time/currentness retain the existing reader semantics; this is not an
    ingestion-time reconstruction. Values remain bound query parameters.
    """
    rule = CURRENT if not history and scope is None else (
        owner.schema_text('e.group_id = $group AND e.wary_committed = true AND e.wary_contract IN $contracts '
        'AND ($history OR e.wary_current = true) AND ($kind IS NULL OR e.name = $kind) '
        'AND ($before IS NULL OR e.valid_at < datetime($before)) '
        'AND ($history OR e.invalid_at IS NULL OR ($before IS NOT NULL AND e.invalid_at >= datetime($before))) '
        'AND ($history OR $before IS NOT NULL OR ') + supersession.suspended_by_exclusion_cypher('e') + ') AND '
        + published_edge('e'))
    if exclude_kinds:
        rule += ' AND NOT (e.name IN $exclude_kinds)'
    if scope is not None:
        rule += ' AND ' + project_scope.owned_expression(
            edge='e', start='startNode(e).uuid', end='endNode(e).uuid',
            ids='$project_uuids', names='$project_names')
    return rule


def superseded_probe_eligibility() -> str:
    """Bounded eligibility for the `replaced_by` side-probe (history=False only)."""
    return (
        owner.schema_text(
            'e.group_id = $group AND e.invalid_at IS NOT NULL '
            'AND ($before IS NULL OR e.invalid_at < datetime($before)) '
            "AND coalesce(e.wary_relations, '') CONTAINS 'replaced_by' "
            'AND e.wary_committed = true AND e.wary_contract IN $contracts '
            'AND e.wary_current = true AND ($before IS NULL OR e.valid_at < datetime($before)) AND '
        )
        + published_edge('e')
    )


# The semantic channel's vector index. The index returns its
# global nearest k before eligibility, so k is set well above the 2 * pool eligible needed (evaluated across
# real queries; live has a lower eligible share, hence 4,000). Without the index, or with
# WARY_CLAIM_INDEX=off disables the index and falls back to the exact scan.
import weakref

INDEX = 'claim_fact_embedding'
_INDEX_STATE: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def index_k_max() -> int:
    raw = owner.env('VECTOR_K_MAX') or owner.env('CLAIM_INDEX_K_MAX', '32000')
    return max(1, int(raw))


def index_k(limit: int | None = None) -> int:
    raw = owner.env('VECTOR_K') or owner.env('CLAIM_INDEX_K', '4000')
    base = max(1, int(raw))
    if limit is not None and limit > 0:
        base = max(base, min(index_k_max(), limit * 8))
    return base


def _row_value(row, key):
    try:
        return row[key]
    except (KeyError, TypeError, IndexError):
        return None


async def index_online(driver) -> bool:
    """A missing or populating index is checked again on the next request."""
    if owner.env('CLAIM_INDEX', 'on') == 'off':
        return False
    try:
        cached = _INDEX_STATE.get(driver)
    except TypeError:
        cached = None
    if not cached:
        try:
            rows, _, _ = await driver.execute_query(
                'SHOW VECTOR INDEXES YIELD name, state WHERE name = $name RETURN state', name=INDEX, routing_='r')
            state = bool(rows) and rows[0]['state'] == 'ONLINE'
        except Exception:
            state = False
        try:
            _INDEX_STATE[driver] = state
        except TypeError:
            pass
        return state
    return cached


async def _query_semantic_index(driver, vector, eligible: str, returned: str, arguments: dict, *,
                                kind=None, before=None, exclude_kinds=None):
    """Run the claim vector index query streaming lazily to $limit, widening k only when saturated."""
    k = index_k(arguments['limit'])
    max_k = max(k, index_k_max())
    attempts = 0
    while True:
        attempts += 1
        # Vector index yields in descending score order; stream straight to LIMIT $limit instead of
        # eagerly collecting and filtering all k relationships before truncating.
        rows, _, _ = await driver.execute_query(
            'CALL db.index.vector.queryRelationships($index, $k, $vector) YIELD relationship AS e, score '
            'WHERE score > $min_score AND startNode(e):Entity AND endNode(e):Entity AND ' + eligible +
            ' RETURN ' + returned + ', score AS _search_score LIMIT $limit',
            index=INDEX, vector=vector, k=k, min_score=DEFAULT_MIN_SCORE, **arguments, routing_='r')
        if len(rows) >= arguments['limit'] or k >= max_k:
            return rows, k, attempts
        raw_count = _row_value(rows[0], '_vector_raw_count') if rows else None
        tail_score = _row_value(rows[0], '_vector_tail_score') if rows else None
        if raw_count is None and tail_score is None and node_reads.supports_catalog(driver):
            probe, _, _ = await driver.execute_query(
                'CALL db.index.vector.queryRelationships($index, $k, $vector) YIELD relationship AS e, score '
                'WITH count(*) AS _vector_raw_count, min(score) AS _vector_tail_score '
                'RETURN _vector_raw_count, _vector_tail_score',
                index=INDEX, vector=vector, k=k, routing_='r')
            if probe:
                raw_count = _row_value(probe[0], '_vector_raw_count')
                tail_score = _row_value(probe[0], '_vector_tail_score')
        saturated = (raw_count is not None and raw_count >= k
                     and (tail_score is None or tail_score > DEFAULT_MIN_SCORE))
        narrow_zero = (not rows and node_reads.supports_catalog(driver)
                       and (kind is not None or before is not None or bool(exclude_kinds)))
        if not saturated and not narrow_zero:
            return rows, k, attempts
        next_k = min(max_k, k * 4)
        if next_k <= k:
            return rows, k, attempts
        k = next_k


async def resolve_replacement_chain(
    driver,
    group: str,
    seeds: list[tuple[str | None, object]],
    *,
    contracts,
    kind: str | None = None,
    kinds: list[str] | None = None,
    before: str | None = None,
    scope: dict | None = None,
    exclude_kinds: list[str] | None = None,
    existing_logicals: set[str] | frozenset[str] = frozenset(),
    existing_uuids: set[str] | frozenset[str] = frozenset(),
    max_hops: int = SUPERSEDED_MAX_HOPS,
) -> tuple[list, dict]:
    """Resolve active replacement targets from `replaced_by.logical` chains up to `max_hops` hops.

    Cycle-guarded via `seen_logicals`. Every emitted edge must satisfy the exact active
    `eligibility(history=False, scope=scope, exclude_kinds=exclude_kinds)` query and the
    temporal non-superseded check so out-of-scope, future, uncommitted, or suspended edges never leak.
    """
    returned = get_entity_edge_return_query(driver.provider)
    logical_prop = owner.prop('logical_id')
    relations_prop = owner.prop('relations')

    seen_logicals: set[str] = {lid for lid in existing_logicals if isinstance(lid, str) and lid}
    for seed_logical, _ in seeds:
        if isinstance(seed_logical, str) and seed_logical.strip():
            seen_logicals.add(seed_logical.strip())

    frontier: list[str] = []
    for _, raw_relations in seeds:
        for target in supersession.replacement_logicals(raw_relations, before=before):
            if target not in seen_logicals:
                seen_logicals.add(target)
                frontier.append(target)

    if not frontier or max_hops < 1:
        return [], dict(hops=0, resolved_count=0, visited_logicals=len(seen_logicals))

    active_eligible = eligibility(history=False, scope=scope, exclude_kinds=exclude_kinds)
    active_extra = ' AND e.name IN $kinds' if kinds is not None else ''
    active_args = dict(group=group, contracts=list(contracts), kind=kind, before=before, history=False)
    if exclude_kinds:
        active_args['exclude_kinds'] = list(exclude_kinds)
    if scope is not None:
        active_args.update(project_uuids=scope['ids'], project_names=scope['names'])
    if kinds is not None:
        active_args['kinds'] = list(kinds)

    active_query = (
        owner.schema_text(
            'MATCH (:Entity)-[e:RELATES_TO]->(:Entity) '
            'WHERE e.group_id = $group AND e.wary_logical_id IN $logicals AND '
        )
        + active_eligible
        + active_extra
        + ' RETURN ' + returned
    )
    intermediate_query = (
        owner.schema_text(
            'MATCH (:Entity)-[e:RELATES_TO]->(:Entity) '
            'WHERE e.group_id = $group AND e.wary_logical_id IN $logicals AND '
        )
        + superseded_probe_eligibility()
        + owner.schema_text(' RETURN e.wary_logical_id AS logical, e.wary_relations AS relations')
    )

    resolved: list = []
    seen_uuids: set[str] = set(existing_uuids)
    resolved_logicals: set[str] = {lid for lid in existing_logicals if isinstance(lid, str) and lid}
    hops_used = 0

    for hop in range(1, max_hops + 1):
        if not frontier:
            break
        hops_used = hop
        order_index = {lid: idx for idx, lid in enumerate(frontier)}
        active_rows, _, _ = await driver.execute_query(
            active_query, logicals=list(frontier), **active_args, routing_='r',
        )
        found_active_logicals: set[str] = set()
        hop_edges: list = []
        for row in active_rows:
            edge = get_entity_edge_from_record(row, driver.provider)
            lid = edge.attributes.get(logical_prop)
            if supersession.is_actively_superseded(edge.attributes.get(relations_prop), before=before):
                continue
            if lid:
                found_active_logicals.add(lid)
                if lid in resolved_logicals:
                    continue
            if edge.uuid in seen_uuids:
                continue
            hop_edges.append(edge)
        hop_edges.sort(key=lambda e: (order_index.get(e.attributes.get(logical_prop), len(order_index)), e.uuid))
        for edge in hop_edges:
            lid = edge.attributes.get(logical_prop)
            if lid and lid in resolved_logicals:
                continue
            if edge.uuid in seen_uuids:
                continue
            seen_uuids.add(edge.uuid)
            if lid:
                resolved_logicals.add(lid)
            resolved.append(edge)

        if hop >= max_hops:
            break
        unresolved_frontier = [lid for lid in frontier if lid not in found_active_logicals]
        if not unresolved_frontier:
            break
        inter_rows, _, _ = await driver.execute_query(
            intermediate_query,
            group=group, contracts=list(contracts), before=before,
            logicals=unresolved_frontier, routing_='r',
        )
        inter_by_logical: dict[str, list] = {}
        for row in inter_rows:
            lid = _row_value(row, 'logical')
            if lid:
                inter_by_logical.setdefault(lid, []).append(_row_value(row, 'relations'))
        next_frontier: list[str] = []
        for lid in unresolved_frontier:
            for raw_rel in inter_by_logical.get(lid, ()):
                for nxt in supersession.replacement_logicals(raw_rel, before=before):
                    if nxt not in seen_logicals:
                        seen_logicals.add(nxt)
                        next_frontier.append(nxt)
        frontier = next_frontier

    return resolved, dict(hops=hops_used, resolved_count=len(resolved), visited_logicals=len(seen_logicals))


def _score_lexical_subset(query: str, rows: list[dict], limit: int) -> list[str]:
    """Deterministic token-overlap lexical ranking over a small indexed `replaced_by` edge subset."""
    all_tokens = [t for t in dict.fromkeys(_QUERY_TOKEN_RE.findall(query.lower())) if len(t) >= 2]
    tokens = [t for t in all_tokens if t not in _QUERY_STOPWORDS] or all_tokens
    if not tokens:
        return []
    query_norm = ' '.join(all_tokens)
    scored: list[tuple[int, float, int, str]] = []
    for row in rows:
        uid = _row_value(row, 'uuid')
        if not uid:
            continue
        hay = f"{_row_value(row, 'name') or ''} {_row_value(row, 'fact') or ''}".lower()
        hay_tokens = set(_QUERY_TOKEN_RE.findall(hay))
        hits = sum(1 for tok in tokens if tok in hay_tokens or (len(tok) >= 4 and tok in hay))
        phrase = 1 if query_norm and query_norm in hay else 0
        if hits > 0 or phrase > 0:
            scored.append((phrase, hits / len(tokens), hits, uid))
    scored.sort(key=lambda item: (-item[0], -item[1], -item[2], item[3]))
    return [uid for _, _, _, uid in scored[:limit]]


async def follow_superseded_replacements(
    client,
    group: str,
    query: str,
    contracts,
    kind: str | None,
    trace: dict,
    before: str | None = None,
    *,
    scope: dict | None = None,
    exclude_kinds: list[str] | None = None,
    vector: list[float] | None = None,
    existing_logicals: set[str] | frozenset[str] = frozenset(),
    existing_uuids: set[str] | frozenset[str] = frozenset(),
    probe_limit: int = SUPERSEDED_PROBE_LIMIT,
    max_hops: int = SUPERSEDED_MAX_HOPS,
    scan_cap: int = SUPERSEDED_SCAN_CAP,
) -> list:
    """Indexed `replaced_by` pre-check + bounded top-6 lexical/semantic seed selection -> active replacement follow.

    Avoids draining the global Lucene fulltext index when a group has zero or <= `scan_cap` replaced edges.
    """
    if not query.strip() or (scope is not None and not scope.get('ids')):
        return []
    start = time.perf_counter()
    driver = client.driver
    probe_eligible = superseded_probe_eligibility()

    # Step 1: Fast indexed pre-check via invalid_at_edge_index (fetches lightweight fields up to scan_cap + 1).
    scan_rows, _, _ = await driver.execute_query(
        owner.schema_text(
            'MATCH (:Entity {group_id: $group})-[e:RELATES_TO {group_id: $group}]->(:Entity {group_id: $group}) '
            'WHERE '
        )
        + probe_eligible
        + owner.schema_text(
            ' RETURN e.uuid AS uuid, e.name AS name, e.fact AS fact, '
            'e.wary_logical_id AS logical, e.wary_relations AS relations, '
            'CASE WHEN $vector IS NOT NULL AND e.fact_embedding IS NOT NULL '
            'THEN vector.similarity.cosine(e.fact_embedding, $vector) ELSE null END AS _sem_score '
            'LIMIT $cap'
        ),
        group=group, contracts=list(contracts), before=before, vector=vector,
        cap=scan_cap + 1, routing_='r',
    )

    if not scan_rows:
        trace['superseded_follow'] = dict(
            mode='empty',
            scanned=0,
            probe_lexical=0,
            probe_semantic=0,
            seeds=0,
            resolved_count=0,
            injected_uuids=[],
            hops=0,
            seconds=round(time.perf_counter() - start, 4),
        )
        return []

    seeds: list[tuple[str | None, object]] = []
    if len(scan_rows) <= scan_cap:
        mode = 'indexed_subset'
        by_uuid = {_row_value(r, 'uuid'): r for r in scan_rows if _row_value(r, 'uuid')}
        lex_uuids = _score_lexical_subset(query, scan_rows, probe_limit)
        sem_scored: list[tuple[float, str]] = []
        if vector is not None:
            for r in scan_rows:
                uid = _row_value(r, 'uuid')
                sc = _row_value(r, '_sem_score')
                if uid and sc is not None and float(sc) > DEFAULT_MIN_SCORE:
                    sem_scored.append((float(sc), uid))
        else:
            embedder_obj = getattr(client, 'embedder', None)
            if embedder_obj is not None and by_uuid:
                embedder = embedder_obj.for_queries() if hasattr(embedder_obj, 'for_queries') else embedder_obj
                vec = await embedder.create(query.replace('\n', ' '))
                sem_rows, _, _ = await driver.execute_query(
                    'MATCH (:Entity {group_id: $group})-[e:RELATES_TO {group_id: $group}]->(:Entity {group_id: $group}) '
                    'WHERE e.uuid IN $uuids AND e.fact_embedding IS NOT NULL '
                    'WITH e, vector.similarity.cosine(e.fact_embedding, $vector) AS score '
                    'WHERE score > $min_score RETURN e.uuid AS uuid, score AS _sem_score '
                    'ORDER BY score DESC LIMIT $limit',
                    group=group, uuids=list(by_uuid.keys()), vector=vec,
                    min_score=DEFAULT_MIN_SCORE, limit=probe_limit, routing_='r',
                )
                for r in sem_rows:
                    uid = _row_value(r, 'uuid')
                    sc = _row_value(r, '_sem_score')
                    if uid and sc is not None and uid in by_uuid:
                        sem_scored.append((float(sc), uid))
        sem_scored.sort(key=lambda item: (-item[0], item[1]))
        sem_uuids = [uid for _, uid in sem_scored[:probe_limit]]
        if not lex_uuids and not sem_uuids:
            trace['superseded_follow'] = dict(
                mode=mode,
                scanned=len(scan_rows),
                probe_lexical=0,
                probe_semantic=0,
                seeds=0,
                resolved_count=0,
                injected_uuids=[],
                hops=0,
                seconds=round(time.perf_counter() - start, 4),
            )
            return []
        ordered_probe, _ = rrf([lex_uuids, sem_uuids])
        for uid in ordered_probe[:probe_limit]:
            row = by_uuid[uid]
            seeds.append((_row_value(row, 'logical'), _row_value(row, 'relations')))
        lex_count, sem_count = len(lex_uuids), len(sem_uuids)
    else:
        mode = 'overflow_probe'
        returned = get_entity_edge_return_query(driver.provider)
        probe_args = dict(group=group, contracts=list(contracts), before=before, limit=probe_limit)

        async def probe_lexical():
            text = fulltext_query(query, [group], driver)
            if not text:
                return []
            rows, _, _ = await driver.execute_query(
                'CALL db.index.fulltext.queryRelationships("edge_name_and_fact", $query) '
                'YIELD relationship AS e, score '
                'WHERE startNode(e):Entity AND endNode(e):Entity AND ' + probe_eligible +
                ' RETURN ' + returned + ', score AS _search_score LIMIT $limit',
                query=text, **probe_args, routing_='r',
            )
            return [get_entity_edge_from_record(row, driver.provider) for row in rows]

        async def probe_semantic():
            vec = vector
            if vec is None:
                embedder_obj = getattr(client, 'embedder', None)
                if embedder_obj is None:
                    return []
                embedder = embedder_obj.for_queries() if hasattr(embedder_obj, 'for_queries') else embedder_obj
                vec = await embedder.create(query.replace('\n', ' '))
            rows, _, _ = await driver.execute_query(
                'MATCH (:Entity)-[e:RELATES_TO]->(:Entity) WHERE ' + probe_eligible +
                ' AND e.fact_embedding IS NOT NULL '
                'WITH e, vector.similarity.cosine(e.fact_embedding, $vector) AS score '
                'WHERE score > $min_score RETURN ' + returned + ', score AS _search_score '
                'ORDER BY score DESC LIMIT $limit',
                vector=vec, min_score=DEFAULT_MIN_SCORE, **probe_args, routing_='r',
            )
            return [get_entity_edge_from_record(row, driver.provider) for row in rows]

        tasks = [asyncio.create_task(probe_lexical()), asyncio.create_task(probe_semantic())]
        try:
            probe_channels = await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        probe_by_uuid = {edge.uuid: edge for channel in probe_channels for edge in channel}
        lex_count, sem_count = len(probe_channels[0]), len(probe_channels[1])
        if not probe_by_uuid:
            trace['superseded_follow'] = dict(
                mode=mode,
                scanned=len(scan_rows),
                probe_lexical=lex_count,
                probe_semantic=sem_count,
                seeds=0,
                resolved_count=0,
                injected_uuids=[],
                hops=0,
                seconds=round(time.perf_counter() - start, 4),
            )
            return []
        ordered_probe, _ = rrf([[edge.uuid for edge in channel] for channel in probe_channels])
        logical_prop = owner.prop('logical_id')
        relations_prop = owner.prop('relations')
        for uid in ordered_probe[:probe_limit]:
            edge = probe_by_uuid[uid]
            seeds.append((edge.attributes.get(logical_prop), edge.attributes.get(relations_prop)))

    resolved, chain_meta = await resolve_replacement_chain(
        driver,
        group,
        seeds,
        contracts=contracts,
        kind=kind,
        before=before,
        scope=scope,
        exclude_kinds=exclude_kinds,
        existing_logicals=existing_logicals,
        existing_uuids=existing_uuids,
        max_hops=max_hops,
    )
    trace['superseded_follow'] = dict(
        mode=mode,
        scanned=len(scan_rows),
        probe_lexical=lex_count,
        probe_semantic=sem_count,
        seeds=len(seeds),
        resolved_count=len(resolved),
        injected_uuids=[edge.uuid for edge in resolved],
        hops=chain_meta['hops'],
        seconds=round(time.perf_counter() - start, 4),
    )
    return resolved


async def search_edges(client, group, query, pool, contracts, kind, trace, before=None, *, scope=None, history=False,
                       exclude_kinds: list[str] | None = None):
    driver = client.driver
    returned = get_entity_edge_return_query(driver.provider)
    arguments = dict(group=group, contracts=list(contracts), kind=kind, limit=2 * pool, before=before)
    trace.update(strategy=VERSION, pool=pool, channel_limit=2 * pool, before=before,
                 eligibility='published served-contract records in group/kind; current flags reflect the present projection, before limits source time',
                 channels={}, snapshot='separate canonical read queries, not an atomic snapshot')
    eligible = eligibility(history=history, scope=scope, exclude_kinds=exclude_kinds)
    if exclude_kinds:
        arguments['exclude_kinds'] = list(exclude_kinds)
        trace['exclude_kinds'] = arguments['exclude_kinds']
    if history:
        arguments['history'] = True
    if scope is not None:
        arguments.update(project_uuids=scope['ids'], project_names=scope['names'], history=bool(history))
        trace.update(strategy='project-scoped-exact-1', effective_strategy='project-scoped-exact-1',
                     eligibility='record-owned project endpoints/exact annotations; committed served-contract group/kind; '
                                 'history/current and source-time before rules preserved')
        if not scope['ids']:
            return []
    if not query.strip():
        return []

    captured_vector: dict[str, list[float]] = {}

    async def lexical():
        start = time.perf_counter()
        text = fulltext_query(query, [group], driver)
        if not text:
            rows = []
        else:
            # Fulltext index yields in descending score order; stream straight to LIMIT $limit
            # instead of eagerly filtering every Lucene hit through published_edge() before top-k.
            # Do not put a limit inside the procedure: eligibility still precedes top-k.
            rows, _, _ = await driver.execute_query(
                'CALL db.index.fulltext.queryRelationships("edge_name_and_fact", $query) '
                'YIELD relationship AS e, score '
                'WHERE startNode(e):Entity AND endNode(e):Entity AND ' + eligible +
                ' RETURN ' + returned + ', score AS _search_score LIMIT $limit',
                query=text, **arguments, routing_='r')
        lex_scores = [round(float(v), 4) for r in rows if (v := _row_value(r, '_search_score')) is not None]
        trace['channels']['lexical'] = dict(seconds=time.perf_counter()-start, count=len(rows),
                                            query=text, ids=[r['uuid'] for r in rows],
                                            **(dict(scores=lex_scores) if len(lex_scores) == len(rows) and lex_scores else {}))
        return [get_entity_edge_from_record(row, driver.provider) for row in rows]

    async def semantic():
        start = time.perf_counter()
        embedder = client.embedder.for_queries() if hasattr(client.embedder, 'for_queries') else client.embedder
        vector = await embedder.create(query.replace('\n', ' '))
        captured_vector['v'] = vector
        embedding_seconds = time.perf_counter()-start
        start = time.perf_counter()
        rows, how, fallback, used_k, attempts = None, 'exact', None, None, 0
        if scope is None and await index_online(driver):
            try:
                rows, used_k, attempts = await _query_semantic_index(
                    driver, vector, eligible, returned, arguments,
                    kind=kind, before=before, exclude_kinds=exclude_kinds)
                how = 'index'
            except Exception as error:  # an index query that fails falls back to the exact scan, and says so
                try:
                    _INDEX_STATE.pop(driver, None)
                except TypeError:
                    pass
                fallback = f'{type(error).__name__}: {error}'[:300]
                rows, how, used_k, attempts = None, 'exact', None, 0
        if rows is None:
            rows, _, _ = await driver.execute_query(
                'MATCH (:Entity)-[e:RELATES_TO]->(:Entity) WHERE ' + eligible +
                ' WITH e, vector.similarity.cosine(e.fact_embedding, $vector) AS score '
                'WHERE score > $min_score RETURN ' + returned + ', score AS _search_score ORDER BY score DESC LIMIT $limit',
                vector=vector, min_score=DEFAULT_MIN_SCORE, **arguments, routing_='r')
        sem_scores = [round(float(v), 4) for r in rows if (v := _row_value(r, '_search_score')) is not None]
        sem_cosines = [round(2.0 * s - 1.0, 4) for s in sem_scores] if how == 'index' else sem_scores
        trace['channels']['semantic'] = dict(seconds=time.perf_counter()-start, count=len(rows),
                                             embedding_seconds=embedding_seconds, method=how,
                                             index_k=used_k if how == 'index' else None,
                                             index_attempts=attempts if how == 'index' else 0,
                                             fallback=fallback,
                                             min_score=DEFAULT_MIN_SCORE, ids=[r['uuid'] for r in rows],
                                             **(dict(scores=sem_scores, cosines=sem_cosines) if len(sem_scores) == len(rows) and sem_scores else {}))
        return [get_entity_edge_from_record(row, driver.provider) for row in rows]

    tasks = [asyncio.create_task(lexical()), asyncio.create_task(semantic())]
    try:
        channels = await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    if not history:
        relations_prop = owner.prop('relations')
        channels = [
            [edge for edge in channel
             if not supersession.is_actively_superseded(edge.attributes.get(relations_prop), before=before)]
            for channel in channels
        ]
    by_uuid = {edge.uuid: edge for channel in channels for edge in channel}
    # Vendor ordering matters for tied fusion scores: lexical, then semantic.
    ordered, scores = rrf([[edge.uuid for edge in channel] for channel in channels])
    floor = []
    if exclude_kinds and len(ordered) > pool:
        # Give semantically matched direct evidence half of the ambient pool before filling by RRF.
        # Place it first so the hook's subject slots cannot displace the reserved evidence.
        floor = [edge.uuid for edge in channels[1] if edge.name in DIRECT_KINDS][:pool // 2]
        trace['direct_semantic_floor'] = floor
    retained = list(dict.fromkeys([*floor, *ordered]))[:pool]
    retained_ids = set(retained)
    trace['fusion'] = [dict(uuid=uid, score=score, retained=uid in retained_ids)
                       for uid, score in zip(ordered, scores)]
    retained_edges = [by_uuid[uid] for uid in retained]
    if not history:
        logical_prop = owner.prop('logical_id')
        existing_logicals = {
            lid for edge in retained_edges
            if isinstance((lid := edge.attributes.get(logical_prop)), str) and lid
        }
        injected = await follow_superseded_replacements(
            client, group, query, contracts, kind, trace, before=before,
            scope=scope, exclude_kinds=exclude_kinds, vector=captured_vector.get('v'),
            existing_logicals=existing_logicals, existing_uuids=retained_ids,
        )
        if injected:
            retained_edges.extend(injected)
    return retained_edges
