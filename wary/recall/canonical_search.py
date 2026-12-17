"""Opt-in broad canonical search: filter relationships before channel limits.

No separate store, subject restriction or persistent eligible-ID cache. The semantic channel uses the claim vector
index when it is ONLINE (index_online) and the exact scan otherwise.
Use the vendor's embedding, cosine scale, channel sizes and RRF unchanged.
"""
import asyncio
import os
import time

from pathlib import Path
import sys

if __package__:
    from wary.recall import node_reads
    from wary.intake import owner
    from wary.recall import project_scope
else:
    from wary.recall import node_reads
    from wary.intake import owner
    from wary.recall import project_scope

from graphiti_core.edges import get_entity_edge_from_record
from graphiti_core.models.edges.edge_db_queries import get_entity_edge_return_query
from graphiti_core.search.search_utils import DEFAULT_MIN_SCORE, fulltext_query, rrf

published_edge = node_reads.published_edge

VERSION = 'canonical-broad-1'
DIRECT_KINDS = frozenset({'DECISION', 'CORRECTION', 'REQUIREMENT'})
# Eligible now, or as of $before (a timezone-aware ISO time, for replaying a past turn): the same rule as the legacy
# reader's eligible-id query (records._legacy_search_edges): a current committed record of a served contract, valid
# before that moment, and not yet replaced then (invalid_at null, or set at or after $before). With $before null it is
# exactly the original current-only rule.
CURRENT = (
    owner.schema_text('e.group_id = $group AND e.wary_committed = true AND e.wary_contract IN $contracts '
    'AND e.wary_current = true AND ($kind IS NULL OR e.name = $kind) '
    'AND ($before IS NULL OR e.valid_at < datetime($before)) '
    'AND (e.invalid_at IS NULL OR ($before IS NOT NULL AND e.invalid_at >= datetime($before))) AND ') + published_edge('e')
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
        'AND ($history OR e.invalid_at IS NULL OR ($before IS NOT NULL AND e.invalid_at >= datetime($before))) AND ')
        + published_edge('e'))
    if exclude_kinds:
        rule += ' AND NOT (e.name IN $exclude_kinds)'
    if scope is not None:
        rule += ' AND ' + project_scope.owned_expression(
            edge='e', start='startNode(e).uuid', end='endNode(e).uuid',
            ids='$project_uuids', names='$project_names')
    return rule


# The semantic channel's vector index. The index returns its
# global nearest k before eligibility, so k is set well above the 2 * pool eligible needed (evaluated across
# real queries; live has a lower eligible share, hence 4,000). Without the index, or with
# WARY_CLAIM_INDEX=off disables the index and falls back to the exact scan.
INDEX = 'claim_fact_embedding'
_INDEX_STATE = {}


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
    if not _INDEX_STATE.get(id(driver)):
        try:
            rows, _, _ = await driver.execute_query(
                'SHOW VECTOR INDEXES YIELD name, state WHERE name = $name RETURN state', name=INDEX, routing_='r')
            _INDEX_STATE[id(driver)] = bool(rows) and rows[0]['state'] == 'ONLINE'
        except Exception:
            _INDEX_STATE[id(driver)] = False
    return _INDEX_STATE[id(driver)]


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
                _INDEX_STATE.pop(id(driver), None)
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
    return [by_uuid[uid] for uid in retained]
