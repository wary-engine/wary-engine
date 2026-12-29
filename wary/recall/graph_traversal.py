"""Bounded read-only graph traversal and hybrid entity resolution for Wary Engine MCP.

Provides four graph-native read primitives plus hybrid semantic/lexical/graph-proximity
entity discovery, all strictly read-only (`routing_='r'`), pinned to one `group_id`,
filtered through Wary Engine's publication and supersession predicates, and free of
embedding payloads:

1. `resolve_nodes_hybrid`: RRF fusion across vector similarity on `Entity.name_embedding`,
   in-memory `EntityCatalog` exact/alias/folded/URL-stem/token matching, and optional
   1-2 hop hub-excluded proximity from `center_node_uuid`.
2. `traverse_neighborhood`: 1-3 hop typed subgraph expansion with hub-actor barriers and
   Personalized PageRank (PPR) weighting by edge provenance tier.
3. `find_bridges`: hub-excluded bidirectional BFS shortest paths between node islands
   (up to 4 hops) with co-conversation fallback for unlinked graph islands.
4. `trace_claim_chain`: bidirectional supersession, refinement, and revision lineage
   across `wary_relations` and same-`wary_logical_id` revisions.
5. `conversation_digest`: chronological spine of accepted claims, mentioned entities,
   and linked artifacts for one conversation (by `conversation_id` or anchor `episode_uuid`).
"""
from __future__ import annotations

from collections import deque
from collections.abc import Mapping
import json
import math
import re
from typing import Any
from uuid import UUID
import weakref

if __package__:
    from wary.graph import records
    from wary.intake import owner
    from wary.recall import node_reads, supersession
else:
    from wary.graph import records
    from wary.intake import owner
    from wary.recall import node_reads, supersession

published_edge = node_reads.published_edge
published_episode = node_reads.published_episode
published_node = node_reads.published_node

TRAVERSE_MODES = ('neighborhood', 'bridges', 'claim_chain', 'conversation')
RESOLVE_MODES = ('exact', 'hybrid')

HUB_BARRIER_LABELS = frozenset({'User', 'Person', 'Actor', 'Assistant'})
_BRIDGE_FORBIDDEN_LABELS = frozenset({'Person', 'User', 'Actor'})
_UNSET = object()

GOVERNING_KINDS = frozenset({
    'DECISION', 'CORRECTION', 'REQUIREMENT', 'PRINCIPLE', 'PREFERENCE', 'COMMITMENT',
})
DOMAIN_LINK_KINDS = frozenset({
    'PROJECT_LINK', 'PROJECT_RESPONSIBILITY', 'PROJECT_PURPOSE', 'PROJECT_ROLE',
    'PROJECT_STATE', 'PROJECT_RISK', 'PROJECT_GAIN', 'DELIVERABLE', 'REFERENCE',
    'OWNS', 'USES', 'STATE_EVENT',
})
DEFAULT_TRAVERSAL_KINDS = tuple(dict.fromkeys((
    'PART_OF',
    *records.BRIDGE_KINDS,
    *sorted(DOMAIN_LINK_KINDS),
    *sorted(GOVERNING_KINDS),
    'HYPOTHESIS', 'QUESTION',
)))

MAX_SEEDS = 8
MAX_NEIGHBORHOOD_HOPS = 3
MAX_BRIDGE_HOPS = 4
MAX_CHAIN_HOPS = 3
MAX_SUBGRAPH_NODES = 60
MAX_SUBGRAPH_EDGES = 120
MAX_PER_NODE_EDGES = 12
MAX_CHAIN_RECORDS = 24
MAX_HYBRID_NAMES = 10
MAX_LIMIT = 50
MIN_SEMANTIC_SCORE = 0.35
RRF_K = 60

_WORD_RE = re.compile(r'\w+')
_ENTITY_VECTOR_INDEX_STATE: weakref.WeakKeyDictionary[Any, str | None] = weakref.WeakKeyDictionary()
_INVERSE_TO_FORWARD = {
    'replaced_by': 'replaces',
    'suspended_by': 'suspends',
    'refined_by': 'refines',
}


def _valid_uuid(value: Any, label: str = 'UUID') -> str:
    if not isinstance(value, str):
        raise ValueError(f'{label} must be a canonical UUID string.')
    try:
        if str(UUID(value)) != value:
            raise ValueError
    except (ValueError, AttributeError):
        raise ValueError(f'{label} must be a canonical UUID string.') from None
    return value


def _valid_uuid_list(values: Any, label: str, *, min_len: int = 1, max_len: int = MAX_SEEDS) -> list[str]:
    if not isinstance(values, list) or not min_len <= len(values) <= max_len:
        raise ValueError(f'{label} must be a list of {min_len} to {max_len} canonical UUID strings.')
    return list(dict.fromkeys(_valid_uuid(v, label) for v in values))


def _valid_int(value: Any, name: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f'{name} must be an integer between {low} and {high}.')
    return value


def _valid_bool(value: Any, name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f'{name} must be a boolean.')
    return value


def _valid_kinds(
    kinds: list[str] | None,
    *,
    default: tuple[str, ...] | None = None,
    include_bridges: bool = True,
) -> list[str] | None:
    if kinds is None:
        return list(default) if default is not None else None
    allowed = (
        tuple(dict.fromkeys((*records.LIBRARIAN_KINDS, *records.BRIDGE_KINDS)))
        if include_bridges
        else records.LIBRARIAN_KINDS
    )
    if not isinstance(kinds, list) or not kinds or any(not isinstance(k, str) or k not in allowed for k in kinds):
        raise ValueError(f'kinds must be a nonempty list drawn from {", ".join(allowed)}.')
    return list(dict.fromkeys(kinds))


def _json_list(raw: Any) -> list[dict]:
    if raw is None:
        return []
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return []
    return [item for item in parsed if isinstance(item, dict)] if isinstance(parsed, list) else []


def _edge_trust_tier(contract: str | None, kind: str | None, *, stance: Any = _UNSET) -> str:
    bridge_contract = owner.contract('librarian-bridge')
    if contract == bridge_contract:
        if kind in records.BRIDGE_KINDS and (stance is _UNSET or stance == 'reviewed'):
            return 'reviewed_structural'
        return 'unreviewed_placement'
    if kind in records.BRIDGE_KINDS:
        return 'unreviewed_placement'
    if contract == owner.contract('concept-correspondence-1'):
        return 'reviewed_structural'
    if contract == owner.contract('assistant-family') or kind == 'VARIANT_OF':
        return 'assistant_family'
    if contract == owner.contract('project') and kind == 'PART_OF':
        return 'unreviewed_placement'
    if kind in GOVERNING_KINDS:
        return 'governing_record'
    if kind in DOMAIN_LINK_KINDS:
        return 'domain_link'
    return 'committed_record'


def _bridge_edge_cypher(edge_alias: str, start_alias: str, end_alias: str, *, include_before: bool = True) -> str:
    """Strict Cypher gate allowing valid reviewed structural bridges while rejecting malformed/unreviewed ones."""
    before_guard = '$before IS NULL AND ' if include_before else ''
    return (
        owner.schema_text(
            f'((coalesce({edge_alias}.wary_contract, "") <> $bridge_contract '
            f'AND NOT ({edge_alias}.name IN $bridge_kinds)) OR ('
            f'{before_guard}'
            f'{edge_alias}.wary_contract = $bridge_contract '
            f'AND {edge_alias}.name IN $bridge_kinds '
            f'AND {edge_alias}.wary_committed = true '
            f'AND {edge_alias}.wary_current = true '
            f'AND {edge_alias}.invalid_at IS NULL '
            f'AND {edge_alias}.wary_stance = "reviewed" '
            f'AND coalesce(trim({edge_alias}.wary_reviewed_by), "") <> "" '
            f'AND {edge_alias}.wary_source_time_known = false '
            f'AND size(coalesce({edge_alias}.episodes, [])) > 0 '
            f'AND {start_alias}.uuid <> {end_alias}.uuid '
            f'AND NOT {start_alias}:Person AND NOT {end_alias}:Person '
            f'AND NOT {start_alias}:User AND NOT {end_alias}:User '
            f'AND NOT {start_alias}:Actor AND NOT {end_alias}:Actor '
        )
        + f'AND {published_node(start_alias)} AND {published_node(end_alias)}))'
    )


def _hop_row_bridge_ok(
    row: Mapping[str, Any],
    *,
    bridge_contract: str,
    before: str | None,
    anchor_labels_by_uuid: Mapping[str, list[str]] | None = None,
) -> bool:
    """Defense-in-depth Python validation for reviewed structural bridges alongside Cypher."""
    row_dict = dict(row)
    contract = row_dict.get('contract')
    kind = row_dict.get('kind')
    is_bridge_contract = contract == bridge_contract
    is_bridge_kind = kind in records.BRIDGE_KINDS
    if not (is_bridge_contract or is_bridge_kind):
        return True
    if not (is_bridge_contract and is_bridge_kind):
        return False
    if before is not None:
        return False
    if row_dict.get('committed') is not True:
        return False
    raw_current = row_dict.get('raw_current') if 'raw_current' in row_dict else row_dict.get('current')
    if raw_current is not True:
        return False
    if row_dict.get('invalid_at') is not None:
        return False
    if row_dict.get('stance') != 'reviewed':
        return False
    reviewed_by = row_dict.get('reviewed_by')
    if not isinstance(reviewed_by, str) or not reviewed_by.strip():
        return False
    if row_dict.get('source_time_known') is not False:
        return False
    episodes = row_dict.get('episodes')
    if not isinstance(episodes, list) or not episodes:
        return False
    for ep in episodes:
        if not isinstance(ep, str):
            return False
        try:
            if str(UUID(ep)) != ep:
                return False
        except (ValueError, AttributeError):
            return False
    src_uuid = row_dict.get('source_node_uuid')
    dst_uuid = row_dict.get('target_node_uuid')
    if (
        not isinstance(src_uuid, str)
        or not src_uuid.strip()
        or not isinstance(dst_uuid, str)
        or not dst_uuid.strip()
        or src_uuid == dst_uuid
    ):
        return False
    anchor = row_dict.get('anchor')
    neighbor = row_dict.get('neighbor')
    if anchor and neighbor and anchor == neighbor:
        return False
    anchor_labels = set(row_dict.get('anchor_labels') or ())
    if anchor and anchor_labels_by_uuid and anchor in anchor_labels_by_uuid:
        anchor_labels.update(anchor_labels_by_uuid[anchor] or ())
    neighbor_labels = set(row_dict.get('neighbor_labels') or ())
    if (_BRIDGE_FORBIDDEN_LABELS & anchor_labels) or (_BRIDGE_FORBIDDEN_LABELS & neighbor_labels):
        return False
    return True


def _edge_weight(tier: str, *, current: bool = True) -> float:
    base = {
        'reviewed_structural': 2.0,
        'assistant_family': 1.4,
        'governing_record': 1.3,
        'domain_link': 1.2,
        'committed_record': 0.9,
        'unreviewed_placement': 0.55,
    }.get(tier, 0.8)
    return base if current else base * 0.5


def _edge_temporal_filter(alias: str, *, history: bool, before: str | None) -> str:
    if history:
        if before is None:
            return 'true'
        return (
            f'({alias}.valid_at IS NOT NULL AND '
            f'[{alias}.valid_at.epochSeconds, {alias}.valid_at.nanosecond] < '
            f'[datetime($before).epochSeconds, datetime($before).nanosecond])'
        )
    if before is None:
        return (
            owner.schema_text(f'coalesce({alias}.wary_current, true) = true AND {alias}.invalid_at IS NULL AND ')
            + supersession.suspended_by_exclusion_cypher(alias)
        )
    return owner.schema_text(
        f'coalesce({alias}.wary_current, true) = true '
        f'AND {alias}.valid_at IS NOT NULL '
        f'AND [{alias}.valid_at.epochSeconds, {alias}.valid_at.nanosecond] < '
        f'[datetime($before).epochSeconds, datetime($before).nanosecond] '
        f'AND ({alias}.invalid_at IS NULL OR '
        f'[{alias}.invalid_at.epochSeconds, {alias}.invalid_at.nanosecond] >= '
        f'[datetime($before).epochSeconds, datetime($before).nanosecond])'
    )


def _node_card(row: dict) -> dict:
    labels = list(row.get('labels') or [])
    return dict(
        uuid=row['uuid'],
        name=row.get('name'),
        labels=labels,
        types=sorted(lbl for lbl in labels if lbl != 'Entity'),
        aliases=list(row.get('aliases') or []),
    )


async def _fetch_published_nodes(driver, group: str, uuids: list[str]) -> dict[str, dict]:
    if not uuids:
        return {}
    if node_reads.supports_catalog(driver):
        catalog = await node_reads.catalog_for_group(driver, group)
        found = {}
        for uid in uuids:
            idx = catalog.by_uuid.get(uid)
            if idx is not None:
                entry = catalog.entities[idx]
                found[uid] = dict(
                    uuid=entry['uuid'],
                    name=entry['name'],
                    labels=list(entry['labels']),
                    types=sorted(lbl for lbl in entry['labels'] if lbl != 'Entity'),
                    aliases=list(entry['aliases']),
                    attributes=dict(entry['attributes']),
                )
        return found
    rows, _, _ = await driver.execute_query(
        'MATCH (n:Entity {group_id: $group}) WHERE n.uuid IN $uuids AND ' + published_node('n') + owner.schema_text(
            ' RETURN n.uuid AS uuid, n.name AS name, labels(n) AS labels, '
            'coalesce(n.wary_aliases, []) AS aliases, '
        ) + node_reads.PROPERTY_COLUMNS,
        group=group, uuids=uuids, routing_='r',
    )
    out = {}
    for row in rows:
        item = dict(row)
        labels = list(item.get('labels') or [])
        out[item['uuid']] = dict(
            uuid=item['uuid'],
            name=item.get('name'),
            labels=labels,
            types=sorted(lbl for lbl in labels if lbl != 'Entity'),
            aliases=list(item.get('aliases') or []),
            attributes=node_reads._attributes(item),
        )
    return out


async def _entity_vector_index(driver) -> str | None:
    try:
        if driver in _ENTITY_VECTOR_INDEX_STATE:
            return _ENTITY_VECTOR_INDEX_STATE[driver]
    except TypeError:
        pass
    try:
        rows, _, _ = await driver.execute_query(
            "SHOW VECTOR INDEXES YIELD name, state, entityType, labelsOrTypes, properties "
            "WHERE state = 'ONLINE' AND entityType = 'NODE' "
            "AND 'Entity' IN labelsOrTypes AND 'name_embedding' IN properties "
            "RETURN name LIMIT 1",
            routing_='r',
        )
        found = rows[0]['name'] if rows else None
    except Exception:
        found = None
    try:
        _ENTITY_VECTOR_INDEX_STATE[driver] = found
    except TypeError:
        pass
    return found


def _lexical_candidates_from_catalog(catalog: node_reads.EntityCatalog, query: str, limit: int) -> list[tuple[str, str]]:
    """Return ordered `(uuid, basis)` pairs from exact, folded, alias/URL-stem, token-overlap, and substring matches."""
    q_stripped = query.strip()
    q_low = q_stripped.lower()
    q_folded = node_reads._fold_lookup_key(q_stripped)
    q_tokens = set(_WORD_RE.findall(q_low))
    scored: list[tuple[tuple, str, str]] = []
    seen: set[str] = set()

    # Tier 0-1: exact whole name/alias/URL-stem lookup in O(1).
    for idx in catalog.by_exact.get(q_low, ()):
        ent = catalog.entities[idx]
        uid = ent['uuid']
        if not uid or uid in seen:
            continue
        seen.add(uid)
        en = (ent.get('name') or '').lower()
        basis = 'exact_name' if en == q_low else 'exact_alias'
        scored.append(((0 if basis == 'exact_name' else 1, 0, ent.get('name') or '', uid), uid, basis))

    # Tier 2: separator-folded exact name/alias/URL-stem lookup (d5e7821 normalization parity).
    if node_reads._is_valid_folded_key(q_folded):
        for idx in catalog.by_folded.get(q_folded, ()):
            ent = catalog.entities[idx]
            uid = ent['uuid']
            if not uid or uid in seen:
                continue
            seen.add(uid)
            en = ent.get('name')
            is_folded_name = isinstance(en, str) and node_reads._fold_lookup_key(en) == q_folded
            basis = 'folded_name' if is_folded_name else 'folded_alias'
            scored.append(((2, 0 if is_folded_name else 1, en or '', uid), uid, basis))

    # Tier 3-5: substring and multi-token overlap across catalog names/aliases/URL stems.
    for row in catalog._search_rows:
        idx, low_name, low_aliases = row[0], row[1], row[2]
        ent = catalog.entities[idx]
        uid = ent['uuid']
        if not uid or uid in seen:
            continue
        substr_hit = (q_low in low_name) or any(q_low in a for a in low_aliases)
        best_overlap = 0
        best_jaccard = 0.0
        if q_tokens:
            for text in (low_name, *low_aliases):
                if not text:
                    continue
                t_tokens = set(_WORD_RE.findall(text))
                if not t_tokens:
                    continue
                overlap = len(q_tokens & t_tokens)
                if overlap > best_overlap:
                    best_overlap = overlap
                    best_jaccard = overlap / len(q_tokens | t_tokens)
                elif overlap == best_overlap and overlap > 0:
                    best_jaccard = max(best_jaccard, overlap / len(q_tokens | t_tokens))
        if not substr_hit and best_overlap == 0:
            continue
        if q_tokens and best_overlap == len(q_tokens):
            tier = 3
            basis = 'all_tokens'
        elif substr_hit:
            tier = 4
            basis = 'substring'
        else:
            tier = 5
            basis = 'token_overlap'
        seen.add(uid)
        scored.append(((tier, -round(best_jaccard, 4), ent.get('name') or '', uid), uid, basis))

    scored.sort(key=lambda item: item[0])
    return [(uid, basis) for _, uid, basis in scored[:limit]]


async def _graph_distances(driver, group: str, center_uuid: str, candidate_uuids: list[str]) -> dict[str, int]:
    """Bounded 1-hop and hub-excluded 2-hop distances from center_uuid to candidate_uuids."""
    targets = [u for u in dict.fromkeys(candidate_uuids) if u != center_uuid]
    if not targets:
        return {center_uuid: 0} if center_uuid in candidate_uuids else {}
    distances: dict[str, int] = {}
    if center_uuid in candidate_uuids:
        distances[center_uuid] = 0
    edge_ok = published_edge('r')
    not_susp = supersession.suspended_by_exclusion_cypher('r')
    bridge_contract = owner.contract('librarian-bridge')
    bridge_kinds = list(records.BRIDGE_KINDS)
    bridge_ok = _bridge_edge_cypher('r', 'c', 't', include_before=False)
    rows1, _, _ = await driver.execute_query(
        owner.schema_text(
            'MATCH (c:Entity {group_id: $group, uuid: $center})-[r:RELATES_TO {group_id: $group}]-(t:Entity {group_id: $group}) '
            'WHERE t.uuid IN $targets AND coalesce(r.wary_current, true) = true AND r.invalid_at IS NULL AND '
        ) + not_susp + ' AND ' + bridge_ok + ' AND ' + edge_ok + ' RETURN DISTINCT t.uuid AS uuid',
        group=group, center=center_uuid, targets=targets,
        bridge_contract=bridge_contract, bridge_kinds=bridge_kinds, routing_='r',
    )
    for row in rows1:
        distances[row['uuid']] = 1
    remaining = [u for u in targets if u not in distances]
    if remaining:
        edge_ok1 = published_edge('r1')
        edge_ok2 = published_edge('r2')
        not_susp1 = supersession.suspended_by_exclusion_cypher('r1')
        not_susp2 = supersession.suspended_by_exclusion_cypher('r2')
        bridge_ok1 = _bridge_edge_cypher('r1', 'c', 'm', include_before=False)
        bridge_ok2 = _bridge_edge_cypher('r2', 'm', 't', include_before=False)
        rows2, _, _ = await driver.execute_query(
            owner.schema_text(
                'MATCH (c:Entity {group_id: $group, uuid: $center})-[r1:RELATES_TO {group_id: $group}]-(m:Entity {group_id: $group}) '
                'WHERE NONE(lbl IN labels(m) WHERE lbl IN ["User", "Person", "Actor", "Assistant"]) '
                'AND coalesce(r1.wary_current, true) = true AND r1.invalid_at IS NULL AND '
            ) + not_susp1 + ' AND ' + bridge_ok1 + ' AND ' + edge_ok1 + ' '
            'WITH DISTINCT m LIMIT 64 '
            + owner.schema_text(
                'MATCH (m)-[r2:RELATES_TO {group_id: $group}]-(t:Entity {group_id: $group}) '
                'WHERE t.uuid IN $targets AND coalesce(r2.wary_current, true) = true AND r2.invalid_at IS NULL AND '
            ) + not_susp2 + ' AND ' + bridge_ok2 + ' AND ' + edge_ok2 + ' RETURN DISTINCT t.uuid AS uuid',
            group=group, center=center_uuid, targets=remaining,
            bridge_contract=bridge_contract, bridge_kinds=bridge_kinds, routing_='r',
        )
        for row in rows2:
            distances.setdefault(row['uuid'], 2)
    return distances


async def resolve_nodes_hybrid(
    client,
    group: str,
    names: list[str],
    *,
    center_node_uuid: str | None = None,
    limit: int = 10,
) -> dict:
    """Hybrid RRF entity discovery fusing semantic name embeddings, catalog lexical/URL-stem matches, and graph proximity."""
    if not isinstance(names, list) or not 1 <= len(names) <= MAX_HYBRID_NAMES:
        raise ValueError(f'Hybrid mode accepts between 1 and {MAX_HYBRID_NAMES} queries.')
    if any(not isinstance(v, str) or not v.strip() or len(v) > 200 for v in names):
        raise ValueError('Each hybrid query must be a non-empty string of at most 200 characters.')
    requested = list(dict.fromkeys(v.strip() for v in names))
    limit = _valid_int(limit, 'limit', 1, 30)
    if center_node_uuid is not None:
        center_node_uuid = _valid_uuid(center_node_uuid, 'center_node_uuid')

    driver = client.driver
    pool = max(limit * 4, 40)
    catalog = await node_reads.catalog_for_group(driver, group) if node_reads.supports_catalog(driver) else None
    embedder = getattr(client, 'embedder', None)
    query_embedder = embedder.for_queries() if embedder is not None and hasattr(embedder, 'for_queries') else embedder

    semantic_status = 'ok'
    semantic_error: str | None = None
    vec_index = await _entity_vector_index(driver) if query_embedder is not None else None
    if query_embedder is None:
        semantic_status = 'unavailable'
        semantic_error = 'No embedder configured on reader.'

    results = []
    for query in requested:
        # 1. Lexical channel (O(1) catalog exact/alias/folded/URL-stem + token/substring, or Cypher fallback).
        lexical_pairs: list[tuple[str, str]] = []
        if catalog is not None:
            lexical_pairs = _lexical_candidates_from_catalog(catalog, query, pool)
        else:
            q_low = query.lower()
            rows, _, _ = await driver.execute_query(
                owner.schema_text(
                    'MATCH (n:Entity {group_id: $group}) '
                    'WHERE (toLower(n.name) CONTAINS $q OR '
                    'any(a IN coalesce(n.wary_aliases, []) WHERE toLower(a) CONTAINS $q)) '
                    'WITH n LIMIT $pool WHERE '
                ) + published_node('n') + owner.schema_text(
                    ' RETURN n.uuid AS uuid, toLower(n.name) = $q AS exact_name, '
                    'any(a IN coalesce(n.wary_aliases, []) WHERE toLower(a) = $q) AS exact_alias'
                ),
                group=group, q=q_low, pool=pool, routing_='r',
            )
            ranked_lex = sorted(
                rows,
                key=lambda r: (0 if r['exact_name'] else 1 if r['exact_alias'] else 2, r['uuid']),
            )
            lexical_pairs = [
                (r['uuid'], 'exact_name' if r['exact_name'] else 'exact_alias' if r['exact_alias'] else 'substring')
                for r in ranked_lex[:pool]
            ]
        lexical_basis = dict(lexical_pairs)
        lexical_order = [uid for uid, _ in lexical_pairs]

        # 2. Semantic channel over Entity.name_embedding.
        semantic_scores: dict[str, float] = {}
        semantic_order: list[str] = []
        if query_embedder is not None:
            try:
                vector = await query_embedder.create(query.replace('\n', ' '))
                s_rows = None
                if vec_index:
                    try:
                        k = max(pool * 4, 160)
                        max_k = max(k, 2560)
                        while True:
                            s_rows, _, _ = await driver.execute_query(
                                'CALL db.index.vector.queryNodes($index, $k, $vector) YIELD node AS n, score '
                                'WHERE n.group_id = $group AND score > $min_score '
                                'RETURN n.uuid AS uuid, score LIMIT $pool',
                                index=vec_index, k=k, vector=vector,
                                group=group, min_score=MIN_SEMANTIC_SCORE, pool=pool, routing_='r',
                            )
                            if len(s_rows) >= pool:
                                break
                            # On multi-group databases, another group may saturate the global top-k index slice.
                            try:
                                probe, _, _ = await driver.execute_query(
                                    'CALL db.index.vector.queryNodes($index, $k, $vector) YIELD node AS n, score '
                                    'WITH count(*) AS raw_count, min(score) AS tail_score '
                                    'RETURN raw_count, tail_score',
                                    index=vec_index, k=k, vector=vector, routing_='r',
                                )
                            except Exception:
                                break
                            first_probe = probe[0] if probe and isinstance(probe[0], Mapping) else {}
                            raw_count = first_probe.get('raw_count')
                            tail_score = first_probe.get('tail_score')
                            saturated = (
                                isinstance(raw_count, int)
                                and raw_count >= k
                                and (tail_score is None or tail_score > MIN_SEMANTIC_SCORE)
                            )
                            if not saturated:
                                break
                            if k >= max_k:
                                s_rows = None
                                break
                            k = min(max_k, k * 4)
                    except Exception:
                        try:
                            _ENTITY_VECTOR_INDEX_STATE.pop(driver, None)
                        except TypeError:
                            pass
                        vec_index = None
                        s_rows = None
                if s_rows is None:
                    s_rows, _, _ = await driver.execute_query(
                        'MATCH (n:Entity {group_id: $group}) WHERE n.name_embedding IS NOT NULL '
                        'WITH n, vector.similarity.cosine(n.name_embedding, $vector) AS score '
                        'WHERE score > $min_score '
                        'WITH n, score ORDER BY score DESC LIMIT $pool '
                        'RETURN n.uuid AS uuid, score',
                        group=group, vector=vector, min_score=MIN_SEMANTIC_SCORE, pool=pool, routing_='r',
                    )
                raw_ids = [r['uuid'] for r in s_rows if r.get('uuid')]
                if catalog is not None:
                    allowed_ids = {uid for uid in raw_ids if uid in catalog.by_uuid}
                elif raw_ids:
                    pub_rows, _, _ = await driver.execute_query(
                        'MATCH (n:Entity {group_id: $group}) WHERE n.uuid IN $uuids AND ' + published_node('n') +
                        ' RETURN n.uuid AS uuid',
                        group=group, uuids=raw_ids, routing_='r',
                    )
                    allowed_ids = {r['uuid'] for r in pub_rows}
                else:
                    allowed_ids = set()
                for row in s_rows:
                    uid = row.get('uuid')
                    if uid in allowed_ids and uid not in semantic_scores:
                        semantic_scores[uid] = round(float(row['score']), 4)
                        semantic_order.append(uid)
            except Exception as exc:
                semantic_status = 'degraded'
                semantic_error = f'{type(exc).__name__}: semantic channel unavailable'

        # 3. Optional graph-proximity channel from center_node_uuid.
        candidate_union = list(dict.fromkeys([*lexical_order, *semantic_order]))
        distances: dict[str, int] = {}
        proximity_order: list[str] = []
        if center_node_uuid and candidate_union:
            distances = await _graph_distances(driver, group, center_node_uuid, candidate_union)
            proximity_order = [
                uid for uid, _ in sorted(distances.items(), key=lambda kv: (kv[1], kv[0]))
            ]

        # 4. RRF fusion (with exact/folded anchor boost so exact identities stay visible).
        rrf_scores: dict[str, float] = {}
        for rank, uid in enumerate(semantic_order, start=1):
            rrf_scores[uid] = rrf_scores.get(uid, 0.0) + 1.0 / (RRF_K + rank)
        for rank, uid in enumerate(lexical_order, start=1):
            lex_b = lexical_basis.get(uid)
            weight = 1.35 if lex_b in ('exact_name', 'exact_alias') else (
                1.2 if lex_b in ('folded_name', 'folded_alias') else 1.0
            )
            rrf_scores[uid] = rrf_scores.get(uid, 0.0) + weight / (RRF_K + rank)
        for rank, uid in enumerate(proximity_order, start=1):
            rrf_scores[uid] = rrf_scores.get(uid, 0.0) + 0.85 / (RRF_K + rank)

        ordered_ids = sorted(
            rrf_scores,
            key=lambda uid: (-rrf_scores[uid], -(semantic_scores.get(uid) or 0.0), uid),
        )
        truncated = len(ordered_ids) > limit
        top_ids = ordered_ids[:limit]
        hydrated = await _fetch_published_nodes(driver, group, top_ids)

        matches = []
        for uid in top_ids:
            node = hydrated.get(uid)
            if node is None:
                continue
            basis = []
            if uid in lexical_basis:
                basis.append(lexical_basis[uid])
            if uid in semantic_scores:
                basis.append('semantic')
            if uid in distances:
                basis.append(f'graph_hop_{distances[uid]}')
            matches.append(dict(
                uuid=node['uuid'],
                name=node['name'],
                labels=node['labels'],
                types=node['types'],
                aliases=node['aliases'],
                attributes=node['attributes'],
                match_basis=basis,
                rrf_score=round(rrf_scores[uid], 6),
                semantic_score=semantic_scores.get(uid),
                graph_distance=distances.get(uid),
            ))
        results.append(dict(
            requested=query,
            matches=matches,
            match_count=len(matches),
            total_candidates=len(ordered_ids),
            ambiguous=len(matches) > 1,
            truncated=truncated,
        ))

    return dict(
        group=group,
        mode='hybrid',
        results=results,
        requested_count=len(names),
        unique_request_count=len(requested),
        limit=limit,
        center_node_uuid=center_node_uuid,
        channels=dict(
            semantic=dict(status=semantic_status, index=vec_index or 'cosine_scan', error=semantic_error),
            lexical=dict(status='catalog' if catalog is not None else 'cypher'),
            graph_distance=dict(enabled=bool(center_node_uuid)),
        ),
        limitations=[
            'Hybrid matches fuse semantic name similarity, lexical/folded/URL-stem matches, and optional graph proximity.',
            'Returned matches are candidate identities, not automatic session referent binding.',
        ],
    )


def _personalized_pagerank(
    seed_ids: list[str],
    edges: list[dict],
    *,
    barrier_ids: set[str] | None = None,
    alpha: float = 0.85,
    iterations: int = 20,
    seed_weights: Mapping[str, float] | None = None,
) -> dict[str, float]:
    """Deterministic weighted Personalized PageRank over a small undirected local subgraph.

    Non-seed hub-barrier nodes (User/Person/Actor/Assistant) are excluded from mass circulation
    so author/actor edges do not turn the owner into a high-rank dead-end sink.
    Optional `seed_weights` biases teleportation and dangling-mass restart toward stronger seeds;
    when omitted (or all valid seed weights are 0), falls back to uniform seed mass.
    """
    if seed_weights is not None:
        for uid, weight in seed_weights.items():
            if isinstance(weight, bool) or not isinstance(weight, (int, float)) or not math.isfinite(weight) or float(weight) < 0.0:
                raise ValueError(f'seed_weights[{uid!r}] must be a finite non-negative float, got {weight!r}')
    barriers = (barrier_ids or set()) - set(seed_ids)
    adj: dict[str, dict[str, float]] = {uid: {} for uid in dict.fromkeys(seed_ids)}
    for edge in edges:
        u = edge['source_node_uuid']
        v = edge['target_node_uuid']
        if u in barriers or v in barriers:
            continue
        w = _edge_weight(edge['trust_tier'], current=bool(edge.get('current', True)))
        adj.setdefault(u, {})
        adj.setdefault(v, {})
        if u == v:
            continue
        adj[u][v] = adj[u].get(v, 0.0) + w
        adj[v][u] = adj[v].get(u, 0.0) + w

    nodes = list(adj)
    if not nodes:
        return {}
    valid_seeds = [u for u in dict.fromkeys(seed_ids) if u in adj]
    if not valid_seeds:
        return {u: 0.0 for u in nodes}
    personalization = {u: 0.0 for u in nodes}
    if seed_weights is not None:
        raw_weights = {u: float(seed_weights.get(u, 0.0)) for u in valid_seeds}
        total_w = sum(raw_weights.values())
        if total_w > 0.0:
            for u in valid_seeds:
                personalization[u] = raw_weights[u] / total_w
        else:
            seed_mass = 1.0 / len(valid_seeds)
            for u in valid_seeds:
                personalization[u] = seed_mass
    else:
        seed_mass = 1.0 / len(valid_seeds)
        for u in valid_seeds:
            personalization[u] = seed_mass
    ranks = dict(personalization)
    totals = {u: sum(nbrs.values()) for u, nbrs in adj.items()}

    for _ in range(iterations):
        next_ranks = {u: (1.0 - alpha) * personalization[u] for u in nodes}
        dangling = sum(ranks[u] for u in nodes if totals[u] == 0.0)
        if dangling:
            for u in valid_seeds:
                next_ranks[u] += alpha * dangling * personalization[u]
        for u, nbrs in adj.items():
            deg = totals[u]
            if deg <= 0.0:
                continue
            share = alpha * ranks[u] / deg
            for v, w in nbrs.items():
                next_ranks[v] += share * w
        delta = sum(abs(next_ranks[u] - ranks[u]) for u in nodes)
        ranks = next_ranks
        if delta < 1e-6:
            break
    return ranks


async def _expand_one_hop(
    driver,
    group: str,
    frontier: list[str],
    *,
    kinds: list[str],
    history: bool,
    before: str | None,
    per_node_limit: int = MAX_PER_NODE_EDGES,
    total_limit: int = MAX_SUBGRAPH_EDGES,
    exclude_hub_neighbors: bool = False,
    allowed_hub_uuids: list[str] | None = None,
    include_variants: bool = True,
    anchor_labels_by_uuid: Mapping[str, list[str]] | None = None,
) -> tuple[list[dict], bool]:
    temporal = _edge_temporal_filter('r', history=history, before=before)
    cc_contract = owner.contract('concept-correspondence-1')
    bridge_contract = owner.contract('librarian-bridge')
    bridge_kinds = list(records.BRIDGE_KINDS)
    proj_contract = owner.contract('project')
    hub_check = 'ANY(lbl IN labels(b) WHERE lbl IN ["User", "Person", "Actor", "Assistant"])'
    hub_filter = (
        f' AND (NOT {hub_check} OR b.uuid IN $allowed_hub_uuids)'
        if exclude_hub_neighbors
        else ''
    )
    bridge_filter = _bridge_edge_cypher('r', 'a', 'b', include_before=True)
    query = (
        'UNWIND $frontier AS uid '
        'MATCH (a:Entity {group_id: $group, uuid: uid}) '
        'CALL (a) { '
        '  MATCH (a)-[r:RELATES_TO {group_id: $group}]-(b:Entity {group_id: $group}) '
        '  WHERE r.name IN $kinds AND '
        + owner.schema_text(
            '($before IS NULL OR coalesce(r.wary_contract, "") <> $cc_contract) AND '
            '($before IS NULL OR coalesce(r.wary_contract, "") <> $bridge_contract) AND '
        )
        + temporal + ' AND ' + bridge_filter + hub_filter + ' AND ' + published_edge('r') + ' '
        + owner.schema_text(
            '  WITH r, b, '
            f'  CASE WHEN {hub_check} THEN 3 '
            '       WHEN r.wary_contract = $cc_contract THEN 0 '
            '       WHEN r.wary_contract = $bridge_contract AND r.name IN $bridge_kinds THEN 0 '
            '       WHEN r.wary_contract = $proj_contract AND r.name = "PART_OF" THEN 2 '
            '       ELSE 1 END AS tier_rank '
            '  ORDER BY tier_rank ASC, CASE WHEN r.valid_at IS NULL THEN 1 ELSE 0 END ASC, '
            '           r.valid_at DESC, r.uuid ASC '
            '  LIMIT $per_node_limit '
            '  RETURN r, b '
        ) +
        '} '
        'RETURN a.uuid AS anchor, labels(a) AS anchor_labels, '
        'b.uuid AS neighbor, b.name AS neighbor_name, labels(b) AS neighbor_labels, '
        + owner.schema_text(
            'coalesce(b.wary_aliases, []) AS neighbor_aliases, '
            'r.uuid AS uuid, r.wary_logical_id AS logical, r.name AS kind, r.fact AS fact, '
            'startNode(r).uuid AS source_node_uuid, endNode(r).uuid AS target_node_uuid, '
            'r.wary_contract AS contract, r.wary_actor_role AS actor_role, r.wary_stance AS stance, '
            'r.wary_committed AS committed, '
            'coalesce(r.wary_current, true) AS current, r.wary_current AS raw_current, '
            'r.wary_reviewed_by AS reviewed_by, r.wary_source_time_known AS source_time_known, '
            "split(toString(r.valid_at), '[')[0] AS valid_at, "
            "split(toString(r.invalid_at), '[')[0] AS invalid_at, "
            'r.wary_relations AS relations, '
            'coalesce(r.episodes, []) AS episodes '
        ) +
        'LIMIT $total_limit'
    )
    rows, _, _ = await driver.execute_query(
        query,
        group=group, frontier=frontier, kinds=kinds, before=before,
        cc_contract=cc_contract, bridge_contract=bridge_contract,
        bridge_kinds=bridge_kinds, proj_contract=proj_contract,
        allowed_hub_uuids=list(allowed_hub_uuids or ()),
        per_node_limit=per_node_limit, total_limit=total_limit + 1,
        routing_='r',
    )
    truncated = len(rows) > total_limit
    raw_rows = [dict(r) for r in rows[:total_limit]]
    out: list[dict] = []
    for row in raw_rows:
        if not _hop_row_bridge_ok(
            row,
            bridge_contract=bridge_contract,
            before=before,
            anchor_labels_by_uuid=anchor_labels_by_uuid,
        ):
            continue
        if not history and supersession.is_actively_superseded(row.get('relations'), before=before):
            continue
        out.append(row)

    # Include assistant-family VARIANT_OF links only when allowed by `kinds`, hub barriers, and publication gates.
    if before is None and include_variants:
        v_rows, _, _ = await driver.execute_query(
            owner.schema_text(
                'UNWIND $frontier AS uid '
                'MATCH (a:Entity {group_id: $group, uuid: uid})-[r:VARIANT_OF {group_id: $group}]-(b:Entity {group_id: $group}) '
                'WHERE r.wary_contract = $contract'
            ) + hub_filter + ' AND ' + published_node('b') + owner.schema_text(
                ' RETURN a.uuid AS anchor, b.uuid AS neighbor, b.name AS neighbor_name, labels(b) AS neighbor_labels, '
                'coalesce(b.wary_aliases, []) AS neighbor_aliases, '
                'r.uuid AS uuid, null AS logical, "VARIANT_OF" AS kind, '
                'coalesce(startNode(r).name, "") + " VARIANT_OF " + coalesce(endNode(r).name, "") AS fact, '
                'startNode(r).uuid AS source_node_uuid, endNode(r).uuid AS target_node_uuid, '
                'r.wary_contract AS contract, null AS actor_role, "stated" AS stance, '
                'true AS current, null AS valid_at, null AS invalid_at, null AS relations, [] AS episodes '
                'LIMIT 24'
            ),
            group=group, frontier=frontier, contract=owner.contract('assistant-family'),
            allowed_hub_uuids=list(allowed_hub_uuids or ()), routing_='r',
        )
        out.extend(dict(r) for r in v_rows)
    return out, truncated


async def traverse_neighborhood(
    driver,
    group: str,
    seed_node_uuids: list[str],
    *,
    hops: int = 2,
    kinds: list[str] | None = None,
    history: bool = False,
    before: str | None = None,
    limit: int = 25,
) -> dict:
    """Hub-damped multi-hop typed subgraph expansion ranked by Personalized PageRank."""
    seeds = _valid_uuid_list(seed_node_uuids, 'seed_node_uuids', min_len=1, max_len=MAX_SEEDS)
    hops = _valid_int(hops, 'hops', 1, MAX_NEIGHBORHOOD_HOPS)
    history = _valid_bool(history, 'history')
    limit = _valid_int(limit, 'limit', 1, MAX_LIMIT)
    selected_kinds = _valid_kinds(kinds, default=DEFAULT_TRAVERSAL_KINDS)
    if before is not None:
        before = node_reads.normalize_before(before)

    published_seeds = await _fetch_published_nodes(driver, group, seeds)
    unavailable = [uid for uid in seeds if uid not in published_seeds]
    valid_seeds = [uid for uid in seeds if uid in published_seeds]
    if not valid_seeds:
        return dict(
            group=group, mode='neighborhood', hops=hops, kinds=selected_kinds,
            nodes=[], edges=[], unavailable_node_uuids=unavailable, limit_hit=False,
        )

    nodes: dict[str, dict] = {
        uid: dict(_node_card(published_seeds[uid]), hop=0, is_seed=True)
        for uid in valid_seeds
    }
    edges: dict[str, dict] = {}
    frontier = list(valid_seeds)
    visited_frontier = set(valid_seeds)
    limit_hit = False
    damped_hubs: list[dict] = []

    for hop in range(1, hops + 1):
        if not frontier:
            break
        rows, step_trunc = await _expand_one_hop(
            driver, group, frontier, kinds=selected_kinds, history=history, before=before,
            include_variants=(kinds is None),
            anchor_labels_by_uuid={uid: nodes[uid]['labels'] for uid in frontier if uid in nodes},
        )
        limit_hit |= step_trunc
        next_frontier: list[str] = []
        for row in rows:
            anchor = row.get('anchor')
            neighbor = row.get('neighbor')
            edge_uid = row.get('uuid')
            if anchor not in visited_frontier or not neighbor or not edge_uid:
                continue
            if neighbor not in nodes:
                if len(nodes) >= MAX_SUBGRAPH_NODES:
                    limit_hit = True
                    continue
                n_labels = list(row.get('neighbor_labels') or [])
                nodes[neighbor] = dict(
                    uuid=neighbor,
                    name=row.get('neighbor_name'),
                    labels=n_labels,
                    types=sorted(lbl for lbl in n_labels if lbl != 'Entity'),
                    aliases=list(row.get('neighbor_aliases') or []),
                    hop=hop,
                    is_seed=False,
                )
                if HUB_BARRIER_LABELS & set(n_labels):
                    damped_hubs.append(dict(uuid=neighbor, name=row.get('neighbor_name'), labels=n_labels))
                elif hop < hops:
                    next_frontier.append(neighbor)
                    visited_frontier.add(neighbor)
            if edge_uid not in edges:
                if len(edges) >= MAX_SUBGRAPH_EDGES:
                    limit_hit = True
                    continue
                stance_arg = row['stance'] if 'stance' in row else _UNSET
                tier = _edge_trust_tier(row.get('contract'), row.get('kind'), stance=stance_arg)
                edges[edge_uid] = dict(
                    uuid=edge_uid,
                    logical=row.get('logical'),
                    kind=row.get('kind'),
                    fact=row.get('fact'),
                    source_node_uuid=row.get('source_node_uuid'),
                    target_node_uuid=row.get('target_node_uuid'),
                    contract=row.get('contract'),
                    trust_tier=tier,
                    actor_role=row.get('actor_role'),
                    stance=row.get('stance'),
                    current=bool(True if row.get('current') is None else row.get('current')),
                    valid_at=row.get('valid_at'),
                    invalid_at=row.get('invalid_at'),
                    episodes=list(row.get('episodes') or []),
                    hop=hop,
                    **(dict(reviewed_by=row['reviewed_by']) if row.get('reviewed_by') else {}),
                )
        frontier = next_frontier

    edge_list = list(edges.values())
    barrier_ids = {h['uuid'] for h in damped_hubs}
    ppr = _personalized_pagerank(valid_seeds, edge_list, barrier_ids=barrier_ids)
    ranked_nodes = sorted(
        (dict(node, ppr_score=round(ppr.get(uid, 0.0), 6)) for uid, node in nodes.items()),
        key=lambda n: (
            0 if n['is_seed'] else (2 if n['uuid'] in barrier_ids else 1),
            -n['ppr_score'], n['hop'], n.get('name') or '', n['uuid'],
        ),
    )
    kept_nodes = ranked_nodes[:limit]
    if len(ranked_nodes) > limit:
        limit_hit = True
    kept_ids = {n['uuid'] for n in kept_nodes}
    kept_edges = [
        e for e in sorted(
            edge_list,
            key=lambda e: (e['hop'], -_edge_weight(e['trust_tier'], current=e['current']), e.get('valid_at') or '', e['uuid']),
        )
        if e['source_node_uuid'] in kept_ids and e['target_node_uuid'] in kept_ids
    ]

    return dict(
        group=group,
        mode='neighborhood',
        hops=hops,
        kinds=selected_kinds,
        history=history,
        before=before,
        nodes=kept_nodes,
        edges=kept_edges,
        total_discovered_nodes=len(nodes),
        total_discovered_edges=len(edges),
        damped_hub_barriers=damped_hubs[:12],
        unavailable_node_uuids=unavailable,
        limit_hit=limit_hit,
        limitations=[
            'Personalized PageRank weights reviewed structural links highest and unreviewed PART_OF hypotheses lowest.',
            'Expansion stops at User/Person/Actor/Assistant hubs rather than fanning through people or assistants.',
            'Open cited episode UUIDs via get_source_windows or get_source_episodes before asserting standing.',
        ],
    )


async def find_bridges(
    driver,
    group: str,
    seed_node_uuids: list[str],
    *,
    target_node_uuids: list[str] | None = None,
    hops: int = 3,
    kinds: list[str] | None = None,
    history: bool = False,
    before: str | None = None,
    limit: int = 15,
) -> dict:
    """Hub-excluded shortest paths between two node sets (or pairwise within seeds), plus co-conversation fallback."""
    seeds = _valid_uuid_list(seed_node_uuids, 'seed_node_uuids', min_len=1, max_len=MAX_SEEDS)
    if target_node_uuids is not None:
        targets = _valid_uuid_list(target_node_uuids, 'target_node_uuids', min_len=1, max_len=MAX_SEEDS)
    else:
        if len(seeds) < 2:
            raise ValueError('Bridges mode requires target_node_uuids or at least two seed_node_uuids.')
        targets = []
    hops = _valid_int(hops, 'hops', 1, MAX_BRIDGE_HOPS)
    history = _valid_bool(history, 'history')
    limit = _valid_int(limit, 'limit', 1, MAX_LIMIT)
    selected_kinds = _valid_kinds(kinds, default=DEFAULT_TRAVERSAL_KINDS)
    if before is not None:
        before = node_reads.normalize_before(before)

    all_requested = list(dict.fromkeys([*seeds, *targets]))
    published = await _fetch_published_nodes(driver, group, all_requested)
    unavailable = [uid for uid in all_requested if uid not in published]
    valid_seeds = [uid for uid in seeds if uid in published]
    valid_targets = [uid for uid in targets if uid in published]

    pairs: list[tuple[str, str]] = []
    if targets:
        for a in valid_seeds:
            for b in valid_targets:
                if a != b and (a, b) not in pairs and (b, a) not in pairs:
                    pairs.append((a, b))
    else:
        for i, a in enumerate(valid_seeds):
            for b in valid_seeds[i + 1:]:
                pairs.append((a, b))

    if not pairs:
        return dict(
            group=group, mode='bridges', hops=hops, paths=[], co_conversation_bridges=[],
            unavailable_node_uuids=unavailable, limit_hit=False,
        )

    # Expand bounded undirected published neighborhoods up to ceil(hops / 2) from each endpoint side.
    half_left = (hops + 1) // 2
    half_right = hops // 2
    nodes_meta: dict[str, dict] = {uid: _node_card(published[uid]) for uid in published}
    adj: dict[str, list[dict]] = {}
    expanded_rem: dict[str, int] = {}
    seen_adj_edges: set[tuple[str, str, str]] = set()
    limit_hit = False

    allowed_endpoints = list(dict.fromkeys([*valid_seeds, *valid_targets]))

    async def _grow(start_ids: list[str], depth: int, *, node_cap: int) -> None:
        nonlocal limit_hit
        frontier = list(dict.fromkeys(start_ids))
        for step in range(depth):
            rem = depth - step
            frontier = [u for u in frontier if expanded_rem.get(u, 0) < rem]
            if not frontier:
                break
            rows, step_trunc = await _expand_one_hop(
                driver, group, frontier, kinds=selected_kinds, history=history, before=before,
                per_node_limit=16, total_limit=160,
                exclude_hub_neighbors=True, allowed_hub_uuids=allowed_endpoints,
                include_variants=(kinds is None),
                anchor_labels_by_uuid={uid: nodes_meta[uid]['labels'] for uid in frontier if uid in nodes_meta},
            )
            limit_hit |= step_trunc
            for u in frontier:
                if rem > expanded_rem.get(u, 0):
                    expanded_rem[u] = rem
            next_frontier: list[str] = []
            next_rem = rem - 1
            for row in rows:
                a = row.get('anchor')
                b = row.get('neighbor')
                euid = row.get('uuid')
                if not a or not b or not euid:
                    continue
                if b not in nodes_meta:
                    n_labels = list(row.get('neighbor_labels') or [])
                    nodes_meta[b] = dict(
                        uuid=b, name=row.get('neighbor_name'), labels=n_labels,
                        types=sorted(lbl for lbl in n_labels if lbl != 'Entity'),
                        aliases=list(row.get('neighbor_aliases') or []),
                    )
                stance_arg = row['stance'] if 'stance' in row else _UNSET
                tier = _edge_trust_tier(row.get('contract'), row.get('kind'), stance=stance_arg)
                edge_rec = dict(
                    uuid=euid, kind=row.get('kind'), fact=row.get('fact'),
                    source_node_uuid=row.get('source_node_uuid'),
                    target_node_uuid=row.get('target_node_uuid'),
                    contract=row.get('contract'), trust_tier=tier,
                    current=bool(True if row.get('current') is None else row.get('current')),
                    valid_at=row.get('valid_at'), episodes=list(row.get('episodes') or []),
                    **(dict(reviewed_by=row['reviewed_by']) if row.get('reviewed_by') else {}),
                )
                if (a, b, euid) not in seen_adj_edges:
                    seen_adj_edges.add((a, b, euid))
                    adj.setdefault(a, []).append(dict(neighbor=b, edge=edge_rec))
                if (b, a, euid) not in seen_adj_edges:
                    seen_adj_edges.add((b, a, euid))
                    adj.setdefault(b, []).append(dict(neighbor=a, edge=edge_rec))
                is_hub = bool(HUB_BARRIER_LABELS & set(nodes_meta[b]['labels']))
                if not is_hub and next_rem > 0 and expanded_rem.get(b, 0) < next_rem:
                    if len(nodes_meta) < node_cap:
                        next_frontier.append(b)
                    else:
                        limit_hit = True
            frontier = list(dict.fromkeys(next_frontier))

    use_right_pass = half_right > 0 and bool(targets)
    left_cap = MAX_SUBGRAPH_NODES if use_right_pass else MAX_SUBGRAPH_NODES * 2
    await _grow(valid_seeds, max(1, half_left), node_cap=left_cap)
    if use_right_pass:
        await _grow(valid_targets, half_right, node_cap=max(MAX_SUBGRAPH_NODES * 2, len(nodes_meta) + MAX_SUBGRAPH_NODES))

    # Shortest hub-excluded path per pair via BFS on the verified published subgraph.
    paths: list[dict] = []
    unbridged_pairs: list[tuple[str, str]] = []
    for src, dst in pairs:
        q = deque([(src, [src], [])])
        best_len: int | None = None
        pair_paths: list[tuple[list[str], list[dict]]] = []
        seen_depth: dict[str, int] = {src: 0}
        while q:
            curr, node_path, edge_path = q.popleft()
            dist = len(edge_path)
            if best_len is not None and dist >= best_len:
                continue
            if dist >= hops:
                continue
            seen_edges_here: set[tuple[str, str]] = set()
            for item in adj.get(curr, ()):
                nxt = item['neighbor']
                edge = item['edge']
                key = (nxt, edge['uuid'])
                if key in seen_edges_here or nxt in node_path:
                    continue
                seen_edges_here.add(key)
                if nxt == dst:
                    found_len = dist + 1
                    if best_len is None or found_len <= best_len:
                        best_len = found_len
                        pair_paths.append(([*node_path, dst], [*edge_path, edge]))
                    continue
                if HUB_BARRIER_LABELS & set(nodes_meta.get(nxt, {}).get('labels') or ()):
                    continue
                if dist + 1 < hops and seen_depth.get(nxt, hops + 1) >= dist + 1:
                    seen_depth[nxt] = dist + 1
                    q.append((nxt, [*node_path, nxt], [*edge_path, edge]))
        if not pair_paths:
            unbridged_pairs.append((src, dst))
            continue
        seen_node_paths: set[tuple[str, ...]] = set()
        for n_path, e_path in pair_paths:
            sig = tuple(n_path)
            if sig in seen_node_paths:
                continue
            seen_node_paths.add(sig)
            paths.append(dict(
                from_uuid=src,
                to_uuid=dst,
                hops=len(e_path),
                nodes=[nodes_meta.get(u, dict(uuid=u)) for u in n_path],
                edges=e_path,
            ))
            if len(seen_node_paths) >= 3 or len(paths) >= limit:
                limit_hit |= len(paths) >= limit
                break
        if len(paths) >= limit:
            break

    # Co-conversation fallback for pairs with zero entity-edge bridges (surfaces unlinked islands).
    co_conv_bridges: list[dict] = []
    if unbridged_pairs and len(co_conv_bridges) < limit:
        ep_before = (
            '($before IS NULL OR [ep.valid_at.epochSeconds, ep.valid_at.nanosecond] '
            '< [datetime($before).epochSeconds, datetime($before).nanosecond])'
        )
        rows, _, _ = await driver.execute_query(
            owner.schema_text(
                'UNWIND $pairs AS pair '
                'MATCH (ep1:Episodic {group_id: $group})-[m1:MENTIONS {group_id: $group}]->(a:Entity {group_id: $group, uuid: pair[0]}) '
                'WHERE coalesce(m1.wary_committed, true) AND ep1.wary_conversation_id <> "" AND '
                + ep_before.replace('ep.', 'ep1.') + ' '
                'WITH DISTINCT pair, ep1 '
                'WHERE ' + published_episode('ep1') + ' '
                'WITH pair, ep1.wary_conversation_id AS cid, '
                'head([x IN collect(ep1.wary_conversation_title) WHERE x IS NOT NULL AND x <> ""]) AS title, '
                'min(ep1.valid_at) AS first_at, '
                'collect(DISTINCT ep1.uuid)[0..3] AS ep1_uuids '
                'MATCH (ep2:Episodic {group_id: $group, wary_conversation_id: cid})-[m2:MENTIONS {group_id: $group}]->(b:Entity {group_id: $group, uuid: pair[1]}) '
                'WHERE coalesce(m2.wary_committed, true) AND '
                + ep_before.replace('ep.', 'ep2.') + ' '
                'WITH pair, cid, title, first_at, ep1_uuids, ep2 '
                'WHERE ' + published_episode('ep2') + ' '
                'WITH pair, cid, first_at, ep1_uuids, '
                'head([x IN collect(title) + collect(ep2.wary_conversation_title) WHERE x IS NOT NULL AND x <> ""]) AS conversation_title, '
                'collect(DISTINCT ep2.uuid)[0..3] AS ep2_uuids '
                'WITH pair, cid, conversation_title, first_at, ep1_uuids + ep2_uuids AS episode_uuids '
                'ORDER BY CASE WHEN first_at IS NULL THEN 1 ELSE 0 END ASC, first_at DESC, cid ASC '
                'LIMIT $limit '
                'RETURN pair[0] AS from_uuid, pair[1] AS to_uuid, cid AS conversation_id, '
                'conversation_title, '
                "split(toString(first_at), '[')[0] AS valid_at, "
                'episode_uuids'
            ),
            group=group, pairs=[[a, b] for a, b in unbridged_pairs[:16]], before=before, limit=limit, routing_='r',
        )
        for row in rows:
            co_conv_bridges.append(dict(
                from_uuid=row['from_uuid'],
                from_name=nodes_meta.get(row['from_uuid'], {}).get('name'),
                to_uuid=row['to_uuid'],
                to_name=nodes_meta.get(row['to_uuid'], {}).get('name'),
                bridge_type='unlinked_island_co_occurrence',
                conversation_id=row['conversation_id'],
                conversation_title=row['conversation_title'],
                valid_at=row['valid_at'],
                episode_uuids=list(dict.fromkeys(row.get('episode_uuids') or [])),
            ))

    return dict(
        group=group,
        mode='bridges',
        hops=hops,
        paths=paths[:limit],
        co_conversation_bridges=co_conv_bridges,
        unbridged_pairs=[dict(from_uuid=a, to_uuid=b) for a, b in unbridged_pairs],
        unavailable_node_uuids=unavailable,
        limit_hit=limit_hit,
        limitations=[
            'Shortest paths exclude User/Person/Actor/Assistant intermediate hubs.',
            'co_conversation_bridges indicate unlinked graph islands sharing a conversation, not verified dependencies.',
        ],
    )


async def trace_claim_chain(
    driver,
    group: str,
    claim_id: str,
    *,
    hops: int = 3,
    before: str | None = None,
) -> dict:
    """Bidirectional supersession, refinement, suspension, and same-logical revision lineage."""
    if not isinstance(claim_id, str) or not claim_id.strip() or len(claim_id) > 200:
        raise ValueError('claim_id must be a non-empty edge UUID or logical ID (max 200 chars).')
    seed_key = claim_id.strip()
    hops = _valid_int(hops, 'hops', 1, MAX_CHAIN_HOPS)
    if before is not None:
        before = node_reads.normalize_before(before)
    before_dt = supersession.parse_instant(before) if before is not None else None

    bridge_contract = owner.contract('librarian-bridge')
    bridge_kinds = list(records.BRIDGE_KINDS)
    bridge_exclude = owner.schema_text(
        'coalesce(r.wary_contract, "") <> $bridge_contract AND NOT (r.name IN $bridge_kinds)'
    )
    before_clause = (
        '($before IS NULL OR (r.valid_at IS NOT NULL AND '
        '[r.valid_at.epochSeconds, r.valid_at.nanosecond] < '
        '[datetime($before).epochSeconds, datetime($before).nanosecond]))'
    )
    claim_return = owner.schema_text(
        'r.uuid AS uuid, r.wary_logical_id AS logical, r.name AS kind, r.fact AS statement, '
        'r.wary_contract AS contract, r.wary_actor_role AS actor_role, r.wary_stance AS stance, '
        'coalesce(r.wary_current, true) AS current, '
        "split(toString(r.valid_at), '[')[0] AS valid_at, "
        "split(toString(r.invalid_at), '[')[0] AS invalid_at, "
        'startNode(r).uuid AS source_node_uuid, endNode(r).uuid AS target_node_uuid, '
        'endNode(r).name AS target_name, labels(endNode(r)) AS target_labels, '
        'r.wary_relations AS relations, r.wary_changes AS changes, coalesce(r.episodes, []) AS episodes'
    )
    by_key_query = (
        'MATCH (:Entity {group_id: $group})-[r:RELATES_TO {group_id: $group}]->(:Entity {group_id: $group}) '
        + owner.schema_text('WHERE (r.uuid = $key OR r.wary_logical_id = $key) AND ')
        + bridge_exclude + ' AND '
        + before_clause + ' AND ' + published_edge('r') + ' '
        + owner.schema_text(
            'WITH r ORDER BY coalesce(r.wary_current, true) DESC, '
            'CASE WHEN r.valid_at IS NULL THEN 1 ELSE 0 END ASC, r.valid_at DESC, r.uuid ASC LIMIT 6 '
        )
        + 'RETURN ' + claim_return
    )
    incoming_query = (
        'MATCH (:Entity {group_id: $group})-[r:RELATES_TO {group_id: $group}]->(:Entity {group_id: $group}) '
        + owner.schema_text(
            'WHERE r.wary_committed = true AND r.wary_relations IS NOT NULL AND r.wary_relations <> "[]" '
            'AND (r.wary_relations CONTAINS $k1 OR ($k2 IS NOT NULL AND r.wary_relations CONTAINS $k2)) AND '
        )
        + bridge_exclude + ' AND '
        + before_clause + ' AND ' + published_edge('r') + ' '
        + 'WITH r ORDER BY CASE WHEN r.valid_at IS NULL THEN 1 ELSE 0 END ASC, r.valid_at DESC, r.uuid ASC LIMIT 25 '
        + 'RETURN ' + claim_return
    )

    queue: deque[tuple[str, int]] = deque([(seed_key, 0)])
    visited_keys: set[str] = set()
    records_by_uuid: dict[str, dict] = {}
    raw_relations_by_uuid: dict[str, Any] = {}
    relations: list[dict] = []
    seen_relations: set[tuple[str, str, str]] = set()
    unresolved: list[str] = []
    truncated = False
    seed_uuid: str | None = None

    def _format_record(row: dict) -> dict:
        return dict(
            uuid=row['uuid'],
            logical=row.get('logical'),
            kind=row.get('kind'),
            statement=row.get('statement'),
            contract=row.get('contract'),
            actor_role=row.get('actor_role'),
            stance=row.get('stance'),
            current=bool(row.get('current', True)),
            valid_at=row.get('valid_at'),
            invalid_at=row.get('invalid_at'),
            source_node_uuid=row.get('source_node_uuid'),
            target_node_uuid=row.get('target_node_uuid'),
            target_name=row.get('target_name'),
            target_labels=list(row.get('target_labels') or []),
            episodes=list(row.get('episodes') or []),
        )

    def _add_rel(frm: str, to: str, how: str, direction: str) -> None:
        sig = (frm, to, how)
        if sig not in seen_relations:
            seen_relations.add(sig)
            relations.append(dict(from_key=frm, to_key=to, how=how, direction=direction))

    def _inverse_link_active(link: dict) -> bool:
        if before_dt is None:
            return True
        raw_at = link.get('at')
        if raw_at is not None and str(raw_at).strip():
            at_dt = supersession.parse_instant(raw_at)
            if at_dt is not None and not (at_dt < before_dt):
                return False
        return True

    while queue and len(records_by_uuid) < MAX_CHAIN_RECORDS:
        key, depth = queue.popleft()
        if key in visited_keys:
            continue
        visited_keys.add(key)
        rows, _, _ = await driver.execute_query(
            by_key_query, group=group, key=key, before=before,
            bridge_contract=bridge_contract, bridge_kinds=bridge_kinds, routing_='r',
        )
        rows = [
            row for raw in rows
            if (row := dict(raw)).get('contract') != bridge_contract
            and row.get('kind') not in records.BRIDGE_KINDS
        ]
        if not rows:
            unresolved.append(key)
            continue
        for idx, row in enumerate(rows):
            uid = row['uuid']
            logical = row.get('logical')
            if seed_uuid is None and idx == 0:
                seed_uuid = uid
            if uid not in records_by_uuid:
                if len(records_by_uuid) >= MAX_CHAIN_RECORDS:
                    truncated = True
                    break
                records_by_uuid[uid] = _format_record(row)
                raw_relations_by_uuid[uid] = row.get('relations')
            # If started by edge UUID, also pull sibling revisions sharing the same logical ID.
            if logical and logical != key and logical not in visited_keys:
                queue.append((logical, depth))
            visited_keys.add(uid)
            from_id = logical or uid

            # Links stored directly on this record (forward: replaces/refines/suspends; inverse: replaced_by/refined_by/suspended_by).
            for link in _json_list(row.get('relations')):
                target = link.get('logical') or link.get('uuid')
                how = link.get('how') or link.get('relation')
                if not (isinstance(target, str) and target.strip() and isinstance(how, str) and how.strip()):
                    continue
                target_clean = target.strip()
                how_clean = how.strip()
                if how_clean in _INVERSE_TO_FORWARD:
                    if not _inverse_link_active(link):
                        continue
                    _add_rel(target_clean, from_id, _INVERSE_TO_FORWARD[how_clean], 'forward')
                else:
                    _add_rel(from_id, target_clean, how_clean, 'backward')
                if target_clean not in visited_keys:
                    if depth < hops:
                        queue.append((target_clean, depth + 1))
                    else:
                        truncated = True

            # Forward links (later records that replaced / refined / suspended this record).
            k1 = json.dumps(logical or uid, ensure_ascii=False)
            k2 = json.dumps(uid, ensure_ascii=False) if logical and uid != logical else None
            inc_rows, _, _ = await driver.execute_query(
                incoming_query, group=group, k1=k1, k2=k2, before=before,
                bridge_contract=bridge_contract, bridge_kinds=bridge_kinds, routing_='r',
            )
            targets_match = {k for k in (logical, uid) if k}
            for inc_raw in inc_rows:
                inc = dict(inc_raw)
                if inc.get('contract') == bridge_contract or inc.get('kind') in records.BRIDGE_KINDS:
                    continue
                inc_links = _json_list(inc.get('relations'))
                matched = [
                    lnk for lnk in inc_links
                    if (lnk.get('logical') or lnk.get('uuid')) in targets_match
                    and (lnk.get('how') or lnk.get('relation')) not in _INVERSE_TO_FORWARD
                ]
                if not matched:
                    continue
                inc_uid = inc['uuid']
                inc_logical = inc.get('logical')
                inc_from = inc_logical or inc_uid
                if inc_uid not in records_by_uuid:
                    if len(records_by_uuid) >= MAX_CHAIN_RECORDS:
                        truncated = True
                        continue
                    records_by_uuid[inc_uid] = _format_record(inc)
                    raw_relations_by_uuid[inc_uid] = inc.get('relations')
                for lnk in matched:
                    how = str(lnk.get('how') or lnk.get('relation') or 'relates')
                    _add_rel(inc_from, from_id, how, 'forward')
                if inc_from not in visited_keys:
                    if depth < hops:
                        queue.append((inc_from, depth + 1))
                    else:
                        truncated = True

    if seed_uuid is None:
        return dict(
            group=group, mode='claim_chain', claim_id=seed_key, seed_claim=None,
            standing_summary=dict(status='not_found', superseded_by=[], refined_by=[], suspended_by=[]),
            records=[], relations=[], unresolved_keys=unresolved, limit_hit=False,
        )

    seed_rec = records_by_uuid[seed_uuid]
    seed_raw_rels = raw_relations_by_uuid.get(seed_uuid)
    seed_keys = {k for k in (seed_rec['uuid'], seed_rec.get('logical')) if k}
    superseded_by = [r['from_key'] for r in relations if r['to_key'] in seed_keys and r['how'] == 'replaces']
    refined_by = [r['from_key'] for r in relations if r['to_key'] in seed_keys and r['how'] == 'refines']
    suspended_by = [r['from_key'] for r in relations if r['to_key'] in seed_keys and r['how'] == 'suspends']

    # Also honor direct inverse supersession links on the seed claim at `before` via shared supersession helper.
    for inv in supersession.active_inverse_links(seed_raw_rels, before=before):
        target_key = inv.get('logical') or inv.get('uuid')
        if not isinstance(target_key, str) or not target_key.strip():
            continue
        target_clean = target_key.strip()
        if inv.get('how') == 'replaced_by' and target_clean not in superseded_by:
            superseded_by.append(target_clean)
        elif inv.get('how') == 'suspended_by' and target_clean not in suspended_by:
            suspended_by.append(target_clean)

    inv_dt = supersession.parse_instant(seed_rec.get('invalid_at'))
    invalidated_at_cutoff = inv_dt is not None and (before_dt is None or inv_dt < before_dt)

    if superseded_by:
        status = 'superseded'
    elif suspended_by or supersession.is_actively_superseded(seed_raw_rels, before=before):
        status = 'suspended'
    elif not seed_rec['current'] or invalidated_at_cutoff:
        status = 'historical'
    elif refined_by:
        status = 'refined'
    else:
        status = 'current'

    ordered_records = sorted(
        records_by_uuid.values(),
        key=lambda rec: (rec.get('valid_at') or '', rec['uuid']),
    )
    # Surface newer active rulings on the exact same subject when no explicit supersession edge exists yet.
    later_subject_rulings: list[dict] = []
    seed_valid_dt = supersession.parse_instant(seed_rec.get('valid_at'))
    if seed_rec.get('target_node_uuid') and seed_valid_dt is not None:
        later_temporal = _edge_temporal_filter('r', history=False, before=before)
        later_rows, _, _ = await driver.execute_query(
            owner.schema_text(
                'MATCH (a:Entity {group_id: $group})-[r:RELATES_TO {group_id: $group}]->(b:Entity {group_id: $group, uuid: $subject}) '
                'WHERE r.wary_committed = true '
                'AND r.name IN ["DECISION", "CORRECTION", "REQUIREMENT"] '
                'AND coalesce(r.wary_contract, "") <> $bridge_contract '
                'AND r.valid_at IS NOT NULL '
                'AND [r.valid_at.epochSeconds, r.valid_at.nanosecond] > '
                '[datetime($seed_at).epochSeconds, datetime($seed_at).nanosecond] '
                'AND NOT r.uuid IN $seen_uuids AND '
            ) + later_temporal + ' '
            'WITH r, a, b '
            'WHERE ' + published_edge('r') + ' '
            'WITH r, a, b ORDER BY CASE WHEN r.valid_at IS NULL THEN 1 ELSE 0 END ASC, r.valid_at DESC, r.uuid ASC LIMIT 5 '
            'RETURN ' + claim_return,
            group=group, subject=seed_rec['target_node_uuid'], seed_at=seed_valid_dt.isoformat(),
            seen_uuids=list(records_by_uuid), before=before,
            bridge_contract=bridge_contract, routing_='r',
        )
        later_subject_rulings = [
            _format_record(row)
            for raw in later_rows
            if (row := dict(raw)).get('contract') != bridge_contract
            and row.get('kind') not in records.BRIDGE_KINDS
            and not supersession.is_actively_superseded(row.get('relations'), before=before)
        ]

    return dict(
        group=group,
        mode='claim_chain',
        claim_id=seed_key,
        hops=hops,
        before=before,
        seed_claim=seed_rec,
        standing_summary=dict(
            status=status,
            superseded_by=list(dict.fromkeys(superseded_by)),
            refined_by=list(dict.fromkeys(refined_by)),
            suspended_by=list(dict.fromkeys(suspended_by)),
            revision_count=sum(1 for rec in ordered_records if seed_rec.get('logical') and rec.get('logical') == seed_rec.get('logical')),
        ),
        records=ordered_records,
        relations=relations,
        later_subject_rulings=later_subject_rulings,
        unresolved_keys=unresolved,
        limit_hit=bool(queue) or truncated,
        limitations=[
            owner.schema_text('Follows reviewed wary_relations links (replaces, refines, suspends) and same-logical revisions.'),
            'later_subject_rulings lists newer active rulings on the same subject node even when no explicit relation edge links them.',
        ],
    )


async def conversation_digest(
    driver,
    group: str,
    *,
    conversation_id: str | None = None,
    episode_uuid: str | None = None,
    kinds: list[str] | None = None,
    history: bool = False,
    before: str | None = None,
    limit: int = 25,
    offset: int = 0,
) -> dict:
    """Chronological spine of accepted claims, top subjects, and linked artifacts for one conversation."""
    if not conversation_id and not episode_uuid:
        raise ValueError('Conversation mode requires conversation_id or episode_uuid.')
    if conversation_id is not None:
        if not isinstance(conversation_id, str) or not conversation_id.strip() or len(conversation_id) > 200:
            raise ValueError('conversation_id must be a non-empty string of at most 200 characters.')
        conversation_id = conversation_id.strip()
    if episode_uuid is not None:
        episode_uuid = _valid_uuid(episode_uuid, 'episode_uuid')
    history = _valid_bool(history, 'history')
    limit = _valid_int(limit, 'limit', 1, MAX_LIMIT)
    offset = _valid_int(offset, 'offset', 0, 10_000)
    selected_kinds = _valid_kinds(kinds, default=None, include_bridges=False)
    if before is not None:
        before = node_reads.normalize_before(before)

    if conversation_id is None and episode_uuid is not None:
        # Materialize the single matched episode via WITH before evaluating published_episode()
        # so Neo4j never plans a full-graph legacy witness scan ahead of the uuid filter.
        ep_rows, _, _ = await driver.execute_query(
            'MATCH (ep:Episodic {group_id: $group, uuid: $uid}) '
            'WITH collect(ep) AS candidates UNWIND candidates AS ep '
            'WITH ep WHERE ' + published_episode('ep') + owner.schema_text(' RETURN ep.wary_conversation_id AS cid'),
            group=group, uid=episode_uuid, routing_='r',
        )
        if not ep_rows or not ep_rows[0].get('cid'):
            return dict(
                group=group, mode='conversation', conversation=None,
                claims=[], entities=[], artifacts=[], total_claims=0,
                next_offset=None,
                unavailable_episode_uuid=episode_uuid,
            )
        conversation_id = ep_rows[0]['cid']

    ep_before = (
        '($before IS NULL OR [ep.valid_at.epochSeconds, ep.valid_at.nanosecond] '
        '< [datetime($before).epochSeconds, datetime($before).nanosecond])'
    )
    ep_rows, _, _ = await driver.execute_query(
        owner.schema_text(
            'MATCH (ep:Episodic {group_id: $group, wary_conversation_id: $cid}) '
            'WHERE ep.valid_at IS NOT NULL AND ' + ep_before + ' '
            'WITH collect(ep) AS candidates UNWIND candidates AS ep '
            'WITH ep WHERE ' + published_episode('ep') + ' '
            'WITH ep ORDER BY ep.valid_at.epochSeconds ASC, ep.valid_at.nanosecond ASC, ep.uuid ASC '
            'RETURN collect(ep.uuid) AS ep_uuids, '
            'head([x IN collect(ep.wary_conversation_title) WHERE x IS NOT NULL AND x <> ""]) AS title, '
            "split(toString(min(ep.valid_at)), '[')[0] AS first_valid_at, "
            "split(toString(max(ep.valid_at)), '[')[0] AS last_valid_at"
        ),
        group=group, cid=conversation_id, before=before, routing_='r',
    )
    if not ep_rows or not ep_rows[0].get('ep_uuids'):
        return dict(
            group=group, mode='conversation', conversation=None,
            claims=[], entities=[], artifacts=[], total_claims=0, next_offset=None,
        )
    ep_meta = ep_rows[0]
    ep_uuids: list[str] = list(ep_meta['ep_uuids'])
    conversation_info = dict(
        conversation_id=conversation_id,
        title=ep_meta.get('title'),
        total_episodes=len(ep_uuids),
        first_valid_at=ep_meta.get('first_valid_at'),
        last_valid_at=ep_meta.get('last_valid_at'),
        first_episode_uuid=ep_uuids[0],
        last_episode_uuid=ep_uuids[-1],
    )

    bridge_contract = owner.contract('librarian-bridge')
    bridge_kinds = list(records.BRIDGE_KINDS)
    temporal = _edge_temporal_filter('r', history=history, before=before)
    kind_filter = 'AND ($kinds IS NULL OR r.name IN $kinds)'
    # Anchor through directional incoming subject edges so owner/person nodes with
    # tens of thousands of outgoing actor edges are never fanned out, and apply a WITH barrier
    # before published_edge() so legacy witness checks run only on this chat's matched claims.
    claim_rows, _, _ = await driver.execute_query(
        owner.schema_text(
            'MATCH (ep:Episodic {group_id: $group})-[m:MENTIONS {group_id: $group}]->(n:Entity {group_id: $group}) '
            'WHERE ep.uuid IN $ep_uuids AND coalesce(m.wary_committed, true) '
            'WITH collect(DISTINCT n) AS mentioned '
            'UNWIND mentioned AS n '
            'MATCH (a:Entity {group_id: $group})-[r:RELATES_TO {group_id: $group}]->(n) '
            'WHERE r.wary_contract IN $contracts '
            'AND coalesce(r.wary_contract, "") <> $bridge_contract AND NOT (r.name IN $bridge_kinds) '
            'AND any(uid IN coalesce(r.episodes, []) WHERE uid IN $ep_uuids) '
            + kind_filter + ' AND ' + temporal + ' '
            'WITH DISTINCT r, a, n AS b '
            'WHERE ' + published_edge('r') + ' '
            'WITH r, a, b ORDER BY CASE WHEN r.valid_at IS NULL THEN 1 ELSE 0 END ASC, r.valid_at ASC, r.uuid ASC '
            'RETURN r.uuid AS uuid, r.wary_logical_id AS logical, r.name AS kind, r.fact AS statement, '
            'r.wary_contract AS contract, r.wary_actor_role AS actor_role, r.wary_stance AS stance, '
            'coalesce(r.wary_current, true) AS current, '
            "split(toString(r.valid_at), '[')[0] AS valid_at, "
            "split(toString(r.invalid_at), '[')[0] AS invalid_at, "
            'a.uuid AS source_node_uuid, b.uuid AS target_node_uuid, '
            'b.name AS target_name, labels(b) AS target_labels, '
            'r.wary_relations AS _relations, '
            'coalesce(r.episodes, []) AS episodes'
        ),
        group=group, ep_uuids=ep_uuids, contracts=list(records.SERVED),
        bridge_contract=bridge_contract, bridge_kinds=bridge_kinds,
        kinds=selected_kinds, before=before, routing_='r',
    )
    all_claims: list[dict] = []
    for raw in claim_rows:
        item = dict(raw)
        if item.get('contract') == bridge_contract or item.get('kind') in records.BRIDGE_KINDS:
            continue
        raw_rels = item.pop('_relations', None)
        if not history and supersession.is_actively_superseded(raw_rels, before=before):
            continue
        all_claims.append(item)
    page_claims = all_claims[offset:offset + limit]
    next_offset = offset + len(page_claims) if offset + len(page_claims) < len(all_claims) else None

    # Summarize subjects touched by the conversation's claims.
    subject_counts: dict[str, dict] = {}
    for c in all_claims:
        t_uid = c.get('target_node_uuid')
        if not t_uid:
            continue
        slot = subject_counts.setdefault(
            t_uid,
            dict(
                uuid=t_uid,
                name=c.get('target_name'),
                labels=list(c.get('target_labels') or []),
                claim_count=0,
                kinds=[],
            ),
        )
        slot['claim_count'] += 1
        if c.get('kind') and c['kind'] not in slot['kinds']:
            slot['kinds'].append(c['kind'])
    top_entities = sorted(
        subject_counts.values(),
        key=lambda e: (-e['claim_count'], e.get('name') or '', e['uuid']),
    )[:20]

    # Collect published Artifact documents linked to this conversation's episodes.
    # Project ep.uuid as episode_uuid before published_node('doc') so outer `ep` cannot
    # capture the internal `(ep:Episodic)` mention probe inside published_node().
    art_rows, _, _ = await driver.execute_query(
        owner.schema_text(
            'MATCH (doc:Artifact {group_id: $group, wary_contract: "wary-artifact"})-[rel:ARTIFACT_IN {group_id: $group}]->(ep:Episodic {group_id: $group}) '
            'WHERE ep.uuid IN $ep_uuids '
            'WITH DISTINCT doc, ep.uuid AS episode_uuid '
            'WHERE '
        ) + published_node('doc') + owner.schema_text(
            ' WITH doc, episode_uuid ORDER BY doc.name, doc.uuid LIMIT 20 '
            'RETURN doc.uuid AS uuid, doc.name AS name, doc.wary_document_id AS document_id, '
            'doc.wary_artifact_kind AS artifact_kind, episode_uuid'
        ),
        group=group, ep_uuids=ep_uuids, routing_='r',
    )
    artifacts = [dict(r) for r in art_rows]

    return dict(
        group=group,
        mode='conversation',
        conversation=conversation_info,
        claims=page_claims,
        total_claims=len(all_claims),
        offset=offset,
        limit=limit,
        next_offset=next_offset,
        entities=top_entities,
        artifacts=artifacts,
        limitations=[
            'Chronological spine covers accepted claims citing episodes in this conversation.',
            'Use get_source_windows(position="tail"|"around") or get_source_episodes to verify verbatim turns.',
        ],
    )


async def traverse(
    driver,
    group: str,
    *,
    mode: str = 'neighborhood',
    seed_node_uuids: list[str] | None = None,
    target_node_uuids: list[str] | None = None,
    claim_id: str | None = None,
    conversation_id: str | None = None,
    episode_uuid: str | None = None,
    hops: int | None = None,
    kinds: list[str] | None = None,
    history: bool = False,
    before: str | None = None,
    limit: int = 25,
    offset: int = 0,
) -> dict:
    """Unified dispatch for read-only multi-hop graph traversal modes."""
    if not isinstance(mode, str) or mode not in TRAVERSE_MODES:
        raise ValueError(f'mode must be one of {", ".join(TRAVERSE_MODES)}.')
    if mode == 'neighborhood':
        return await traverse_neighborhood(
            driver, group, seed_node_uuids or [],
            hops=2 if hops is None else hops, kinds=kinds, history=history, before=before, limit=limit,
        )
    if mode == 'bridges':
        return await find_bridges(
            driver, group, seed_node_uuids or [],
            target_node_uuids=target_node_uuids,
            hops=3 if hops is None else hops, kinds=kinds, history=history, before=before, limit=limit,
        )
    if mode == 'claim_chain':
        return await trace_claim_chain(
            driver, group, claim_id or '',
            hops=3 if hops is None else hops, before=before,
        )
    return await conversation_digest(
        driver, group,
        conversation_id=conversation_id, episode_uuid=episode_uuid,
        kinds=kinds, history=history, before=before, limit=limit, offset=offset,
    )
