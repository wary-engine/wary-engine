"""Tests for wary.recall.graph_traversal, hybrid resolve_nodes, opt-in walk telemetry, and opt-in hook flags."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from wary.intake import owner
from wary.recall import graph_traversal, hook_render, hook_retrieve, node_reads, serve


def _uid(n: int) -> str:
    return f'00000000-0000-4000-8000-{n:012d}'


class _FakeEmbedder:
    def __init__(self, vectors: dict[str, list[float]] | None = None, *, fail: bool = False):
        self.vectors = vectors or {}
        self.fail = fail
        self.calls: list[str] = []

    async def create(self, text: str) -> list[float]:
        self.calls.append(text)
        if self.fail:
            raise RuntimeError('embedder offline')
        return self.vectors.get(text, [1.0, 0.0])


class _FakeDriver:
    def __init__(self, handler, *, catalog_enabled: bool = False):
        self._handler = handler
        self._wary_catalog_enabled = catalog_enabled
        self.queries: list[tuple[str, dict]] = []

    async def execute_query(self, query: str, **params):
        assert params.get('routing_') == 'r', f'Expected read routing on query: {query[:100]}'
        self.queries.append((query, params))
        return self._handler(query, params), None, None


def _make_server(driver, embedder=None, *, group: str = 'wary-test'):
    client = SimpleNamespace(driver=driver, embedder=embedder)

    class _Svc:
        async def get_client(self):
            return client

    return SimpleNamespace(
        config=SimpleNamespace(graphiti=SimpleNamespace(group_id=group)),
        graphiti_service=_Svc(),
    )


def test_resolve_nodes_exact_preserves_folded_normalization_and_near_matches():
    node_reads.invalidate_catalog()
    u_desk = _uid(41)
    u_lamp = _uid(42)
    catalog_rows = [
        dict(uuid=u_desk, name='Cedar Desk Lamp', labels=['Entity', 'Device'], aliases=['desk-lamp'], attributes={}, domain_properties=[]),
        dict(uuid=u_lamp, name='Cedar Lantern Pro', labels=['Entity', 'Device'], aliases=[], attributes={}, domain_properties=[]),
    ]

    def handler(query, params):
        if 'AS entity_count' in query:
            return [dict(entity_count=2, episode_count=4, edge_count=2)]
        if 'OPTIONAL MATCH (pass:ArtifactPassage' in query:
            return catalog_rows
        return []

    driver = _FakeDriver(handler, catalog_enabled=True)
    srv = _make_server(driver)
    # Default mode='exact' keeps separator-folded fallback and near_matches on miss.
    res = asyncio.run(serve.node_resolve(srv, ['cedardesklamp', 'Cedar']))
    assert 'error' not in res
    by_req = {r['requested']: r for r in res['results']}
    assert [m['uuid'] for m in by_req['cedardesklamp']['matches']] == [u_desk]
    assert 'folded_name' in by_req['cedardesklamp']['matches'][0]['match_basis']
    assert by_req['Cedar']['matches'] == []
    assert {nm['uuid'] for nm in by_req['Cedar']['near_matches']} == {u_desk, u_lamp}


def test_resolve_nodes_hybrid_fuses_semantic_lexical_folded_url_stem_and_graph_proximity():
    node_reads.invalidate_catalog()
    graph_traversal._ENTITY_VECTOR_INDEX_STATE.clear()

    u_narrator = _uid(1)
    u_workstation = _uid(2)
    u_vendor = _uid(3)
    u_center = _uid(4)
    u_ambig_near = _uid(5)
    u_ambig_far = _uid(6)

    catalog_rows = [
        dict(uuid=u_narrator, name='Narrator Alpha', labels=['Entity', 'Topic'], aliases=['Studio narrator'], attributes={}, domain_properties=[]),
        dict(uuid=u_workstation, name='Compact Workstation X1', labels=['Entity', 'Device'], aliases=['Workstation-X1'], attributes={}, domain_properties=[]),
        dict(uuid=u_vendor, name='Northwind Gear Co', labels=['Entity', 'Organization'], aliases=[], attributes={owner.prop('url'): 'https://northwindgear.example/cart'}, domain_properties=[]),
        dict(uuid=u_center, name='Home Automation', labels=['Entity', 'Project'], aliases=[], attributes={}, domain_properties=[]),
        dict(uuid=u_ambig_near, name='Voice Engine', labels=['Entity', 'Software'], aliases=['voice'], attributes={}, domain_properties=[]),
        dict(uuid=u_ambig_far, name='Voice Notes', labels=['Entity', 'Topic'], aliases=['voice'], attributes={}, domain_properties=[]),
    ]

    def handler(query, params):
        if 'AS entity_count' in query:
            return [dict(entity_count=6, episode_count=10, edge_count=5)]
        if 'OPTIONAL MATCH (pass:ArtifactPassage' in query:
            return catalog_rows
        if 'SHOW VECTOR INDEXES' in query:
            return []
        if 'vector.similarity.cosine' in query:
            vec = params['vector']
            if vec == [0.9, 0.1]:  # "vocal model" -> pure semantic hit on Narrator Alpha + Voice Engine
                return [
                    dict(uuid=u_narrator, score=0.88),
                    dict(uuid=u_ambig_near, score=0.72),
                    dict(uuid=_uid(999), score=0.95),  # unpublished node must be filtered out by catalog.by_uuid
                ]
            if vec == [0.1, 0.9]:  # tied semantic hits for "voice"
                return [dict(uuid=u_ambig_far, score=0.80), dict(uuid=u_ambig_near, score=0.80)]
            return []
        if 'MATCH (c:Entity' in query and 'WITH DISTINCT m LIMIT 64' not in query:
            assert 'suspended_by' in query
            return [dict(uuid=u_ambig_near)]
        if 'WITH DISTINCT m LIMIT 64' in query:
            return []
        return []

    driver = _FakeDriver(handler, catalog_enabled=True)
    embedder = _FakeEmbedder({
        'vocal model': [0.9, 0.1],
        'Compact X1': [0.0, 0.0],
        'WorkstationX1': [0.0, 0.0],
        'northwindgear': [0.0, 0.0],
        'voice': [0.1, 0.9],
    })
    srv = _make_server(driver, embedder)

    # 1. Pure semantic hit + multi-token hit + folded alias hit + URL domain stem hit.
    res = asyncio.run(serve.node_resolve(
        srv, ['vocal model', 'Compact X1', 'WorkstationX1', 'northwindgear'], mode='hybrid', limit=5,
    ))
    assert 'error' not in res
    assert res['mode'] == 'hybrid'
    assert res['channels']['semantic']['status'] == 'ok'
    assert res['channels']['lexical']['status'] == 'catalog'

    by_req = {r['requested']: r for r in res['results']}
    # "vocal model" finds Narrator Alpha via semantic embedding despite zero string overlap, and filters unpublished _uid(999).
    vocal_ids = [m['uuid'] for m in by_req['vocal model']['matches']]
    assert vocal_ids[0] == u_narrator
    assert _uid(999) not in vocal_ids
    assert 'semantic' in by_req['vocal model']['matches'][0]['match_basis']

    # "Compact X1" matches "Compact Workstation X1" via all_tokens despite non-contiguous words.
    assert by_req['Compact X1']['matches'][0]['uuid'] == u_workstation
    assert 'all_tokens' in by_req['Compact X1']['matches'][0]['match_basis']

    # "WorkstationX1" matches "Workstation-X1" via separator-folded lookup.
    assert by_req['WorkstationX1']['matches'][0]['uuid'] == u_workstation
    assert 'folded_alias' in by_req['WorkstationX1']['matches'][0]['match_basis']

    # "northwindgear" resolves via URL domain stem indexed in EntityCatalog.
    assert by_req['northwindgear']['matches'][0]['uuid'] == u_vendor
    assert 'exact_alias' in by_req['northwindgear']['matches'][0]['match_basis']

    # 2. Graph-proximity disambiguation promotes the candidate 1 hop from center_node_uuid.
    prox = asyncio.run(serve.node_resolve(srv, ['voice'], mode='hybrid', center_node_uuid=u_center, limit=5))
    matches = prox['results'][0]['matches']
    assert matches[0]['uuid'] == u_ambig_near
    assert matches[0]['graph_distance'] == 1
    assert 'graph_hop_1' in matches[0]['match_basis']
    assert matches[1]['uuid'] == u_ambig_far
    assert matches[1]['graph_distance'] is None


def test_resolve_nodes_hybrid_degrades_honestly_when_embedder_fails():
    node_reads.invalidate_catalog()
    graph_traversal._ENTITY_VECTOR_INDEX_STATE.clear()
    u_box = _uid(10)

    def handler(query, params):
        if 'SHOW VECTOR INDEXES' in query:
            return []
        if 'CONTAINS $q' in query:
            return [dict(uuid=u_box, exact_name=True, exact_alias=False)]
        if 'n.uuid IN $uuids' in query:
            return [dict(uuid=u_box, name='Workstation X1', labels=['Entity', 'Device'], aliases=[], attributes={}, domain_properties=[])]
        return []

    driver = _FakeDriver(handler, catalog_enabled=False)
    srv = _make_server(driver, _FakeEmbedder(fail=True))
    res = asyncio.run(serve.node_resolve(srv, ['Workstation X1'], mode='hybrid'))
    assert res['channels']['semantic']['status'] == 'degraded'
    assert res['channels']['semantic']['error']
    assert res['results'][0]['matches'][0]['uuid'] == u_box


def test_traverse_neighborhood_ppr_weights_reviewed_links_blocks_hubs_and_excludes_suspended():
    u_seed = _uid(100)
    u_reviewed = _uid(101)
    u_noisy_hub = _uid(102)
    u_person = _uid(103)
    u_person_leak = _uid(104)
    u_leaf_good = _uid(105)
    u_leaf_noise = _uid(106)
    u_suspended = _uid(107)

    def handler(query, params):
        if 'n.uuid IN $uuids' in query:
            return [dict(uuid=u_seed, name='Voice Assistant', labels=['Entity', 'Project'], aliases=[], attributes={}, domain_properties=[])]
        if 'VARIANT_OF' in query:
            return []
        if 'UNWIND $frontier AS uid' in query:
            assert 'CASE WHEN ANY(lbl IN labels(b) WHERE lbl IN ["User", "Person", "Actor", "Assistant"]) THEN 3' in query
            assert 'allowed_hub_uuids' in params
            if params.get('before') is None and 'coalesce(r.wary_current, true) = true' in query:
                assert 'suspended_by' in query
            frontier = set(params['frontier'])
            assert u_person not in frontier, 'Person hub must not be expanded into next frontier'
            rows = []
            if u_seed in frontier:
                rows.extend([
                    dict(
                        anchor=u_seed, neighbor=u_reviewed, neighbor_name='Local Hardware',
                        neighbor_labels=['Entity', 'Project'], neighbor_aliases=[],
                        uuid=_uid(201), logical='L1', kind='PART_OF', fact='Reviewed link',
                        source_node_uuid=u_seed, target_node_uuid=u_reviewed,
                        contract=owner.contract('concept-correspondence-1'), actor_role='librarian',
                        stance='stated', current=True, valid_at=None, invalid_at=None, relations='[]', episodes=[],
                    ),
                    dict(
                        anchor=u_seed, neighbor=u_noisy_hub, neighbor_name='Generic Hub',
                        neighbor_labels=['Entity', 'Topic'], neighbor_aliases=[],
                        uuid=_uid(202), logical='L2', kind='PART_OF', fact='Unreviewed placement',
                        source_node_uuid=u_seed, target_node_uuid=u_noisy_hub,
                        contract=owner.contract('project'), actor_role='assistant',
                        stance='proposed', current=True, valid_at='2026-12-01T00:00:00Z', invalid_at=None, relations='[]', episodes=[_uid(301)],
                    ),
                    dict(
                        anchor=u_seed, neighbor=u_person, neighbor_name='Owner Person',
                        neighbor_labels=['Entity', 'Person'], neighbor_aliases=[],
                        uuid=_uid(203), logical='L3', kind='DECISION', fact='Owner stated decision',
                        source_node_uuid=u_person, target_node_uuid=u_seed,
                        contract=owner.contract('record'), actor_role='owner',
                        stance='stated', current=True, valid_at='2026-12-02T00:00:00Z', invalid_at=None, relations='[]', episodes=[_uid(302)],
                    ),
                    # Suspended claim with null invalid_at must be filtered out on history=False (and visible before suspension or history=True).
                    dict(
                        anchor=u_seed, neighbor=u_suspended, neighbor_name='Suspended Branch',
                        neighbor_labels=['Entity', 'Topic'], neighbor_aliases=[],
                        uuid=_uid(208), logical='L-SUSP', kind='DECISION', fact='Temporarily paused branch',
                        source_node_uuid=u_seed, target_node_uuid=u_suspended,
                        contract=owner.contract('record'), actor_role='owner',
                        stance='stated', current=True, valid_at='2026-12-01T00:00:00Z', invalid_at=None,
                        relations=json.dumps([{'how': 'suspended_by', 'logical': 'L-PAUSE', 'at': '2026-12-05T00:00:00Z'}]),
                        episodes=[_uid(308)],
                    ),
                ])
            if u_reviewed in frontier:
                rows.append(dict(
                    anchor=u_reviewed, neighbor=u_leaf_good, neighbor_name='Workstation X1',
                    neighbor_labels=['Entity', 'Device'], neighbor_aliases=[],
                    uuid=_uid(204), logical='L4', kind='OWNS', fact='Uses Workstation X1',
                    source_node_uuid=u_reviewed, target_node_uuid=u_leaf_good,
                    contract=owner.contract('world'), actor_role='owner',
                    stance='stated', current=True, valid_at='2026-12-03T00:00:00Z', invalid_at=None, relations='[]', episodes=[_uid(303)],
                ))
            if u_noisy_hub in frontier:
                for idx in range(6):
                    leaf_id = u_leaf_noise if idx == 0 else _uid(400 + idx)
                    rows.append(dict(
                        anchor=u_noisy_hub, neighbor=leaf_id, neighbor_name=f'Noise Leaf {idx}',
                        neighbor_labels=['Entity', 'Topic'], neighbor_aliases=[],
                        uuid=_uid(500 + idx), logical=f'N{idx}', kind='PART_OF', fact='Unrelated child',
                        source_node_uuid=leaf_id, target_node_uuid=u_noisy_hub,
                        contract=owner.contract('project'), actor_role='assistant',
                        stance='proposed', current=True, valid_at='2026-12-01T00:00:00Z', invalid_at=None, relations='[]', episodes=[],
                    ))
            if u_person in frontier:
                rows.append(dict(
                    anchor=u_person, neighbor=u_person_leak, neighbor_name='Leaked Unrelated Project',
                    neighbor_labels=['Entity', 'Project'], neighbor_aliases=[],
                    uuid=_uid(299), logical='LEAK', kind='DECISION', fact='Should never be reached',
                    source_node_uuid=u_person, target_node_uuid=u_person_leak,
                    contract=owner.contract('record'), actor_role='owner',
                    stance='stated', current=True, valid_at='2026-12-01T00:00:00Z', invalid_at=None, relations='[]', episodes=[],
                ))
            return rows
        return []

    driver = _FakeDriver(handler)
    srv = _make_server(driver)
    res = asyncio.run(serve.graph_traverse(srv, mode='neighborhood', seed_node_uuids=[u_seed], hops=2, limit=25))

    assert 'error' not in res
    assert res['mode'] == 'neighborhood'
    node_map = {n['uuid']: n for n in res['nodes']}
    assert u_person in node_map
    assert u_person_leak not in node_map
    assert u_suspended not in node_map  # suspended edge never leaks on history=False!
    assert any(h['uuid'] == u_person for h in res['damped_hub_barriers'])
    assert node_map[u_person]['ppr_score'] == 0.0
    domain_positions = [i for i, n in enumerate(res['nodes']) if n['uuid'] in (u_reviewed, u_leaf_good)]
    person_pos = next(i for i, n in enumerate(res['nodes']) if n['uuid'] == u_person)
    assert all(pos < person_pos for pos in domain_positions)

    assert node_map[u_reviewed]['ppr_score'] > node_map[u_noisy_hub]['ppr_score']
    assert node_map[u_leaf_good]['ppr_score'] > node_map[u_leaf_noise]['ppr_score']
    tiers = {e['uuid']: e['trust_tier'] for e in res['edges']}
    assert tiers[_uid(201)] == 'reviewed_structural'
    assert tiers[_uid(202)] == 'unreviewed_placement'

    # Historical replay BEFORE suspension (2026-12-04 < 2026-12-05) keeps u_suspended visible; after hides it.
    res_before = asyncio.run(serve.graph_traverse(
        srv, mode='neighborhood', seed_node_uuids=[u_seed], hops=1, before='2026-12-04T00:00:00Z',
    ))
    assert u_suspended in {n['uuid'] for n in res_before['nodes']}
    res_after = asyncio.run(serve.graph_traverse(
        srv, mode='neighborhood', seed_node_uuids=[u_seed], hops=1, before='2026-12-06T00:00:00Z',
    ))
    assert u_suspended not in {n['uuid'] for n in res_after['nodes']}

    # history=True explicitly includes suspended edge.
    res_hist = asyncio.run(serve.graph_traverse(
        srv, mode='neighborhood', seed_node_uuids=[u_seed], hops=1, history=True,
    ))
    assert u_suspended in {n['uuid'] for n in res_hist['nodes']}


def test_traverse_bridges_skips_person_hubs_excludes_suspended_and_falls_back_to_co_conversation():
    u_a = _uid(11)
    u_b = _uid(12)
    u_mid = _uid(13)
    u_person = _uid(14)
    u_island = _uid(15)
    u_susp_mid = _uid(16)

    def handler(query, params):
        if 'n.uuid IN $uuids' in query:
            all_nodes = {
                u_a: dict(uuid=u_a, name='Workstation X1', labels=['Entity', 'Device'], aliases=[], attributes={}, domain_properties=[]),
                u_b: dict(uuid=u_b, name='Local Models', labels=['Entity', 'Topic'], aliases=[], attributes={}, domain_properties=[]),
                u_island: dict(uuid=u_island, name='Voice PE', labels=['Entity', 'Device'], aliases=[], attributes={}, domain_properties=[]),
            }
            return [all_nodes[u] for u in params['uuids'] if u in all_nodes]
        if 'VARIANT_OF' in query:
            return []
        if 'UNWIND $frontier AS uid' in query:
            assert 'CASE WHEN ANY(lbl IN labels(b) WHERE lbl IN ["User", "Person", "Actor", "Assistant"]) THEN 3' in query
            assert 'allowed_hub_uuids' in params
            frontier = set(params['frontier'])
            rows = []
            if u_a in frontier:
                rows.extend([
                    dict(anchor=u_a, neighbor=u_person, neighbor_name='Owner Person', neighbor_labels=['Entity', 'Person'],
                         neighbor_aliases=[], uuid=_uid(601), logical='P1', kind='OWNS', fact='Owns X1',
                         source_node_uuid=u_person, target_node_uuid=u_a, contract=owner.contract('world'),
                         actor_role='owner', stance='stated', current=True, valid_at='2026-12-01T00:00:00Z', invalid_at=None, relations='[]', episodes=[]),
                    dict(anchor=u_a, neighbor=u_mid, neighbor_name='ROCm Runtime', neighbor_labels=['Entity', 'Software'],
                         neighbor_aliases=[], uuid=_uid(602), logical='B1', kind='USES', fact='X1 runs ROCm',
                         source_node_uuid=u_a, target_node_uuid=u_mid, contract=owner.contract('world'),
                         actor_role='owner', stance='stated', current=True, valid_at='2026-12-02T00:00:00Z', invalid_at=None, relations='[]', episodes=[]),
                    # Suspended bridge edge must not connect u_a -> u_island on history=False.
                    dict(anchor=u_a, neighbor=u_susp_mid, neighbor_name='Retired Bridge', neighbor_labels=['Entity', 'Software'],
                         neighbor_aliases=[], uuid=_uid(605), logical='S1', kind='USES', fact='Suspended link',
                         source_node_uuid=u_a, target_node_uuid=u_susp_mid, contract=owner.contract('record'),
                         actor_role='owner', stance='stated', current=True, valid_at='2026-12-01T00:00:00Z', invalid_at=None,
                         relations=json.dumps([{'how': 'suspended_by', 'logical': 'S2', 'at': '2026-12-04T00:00:00Z'}]), episodes=[]),
                ])
            if u_b in frontier:
                rows.extend([
                    dict(anchor=u_b, neighbor=u_person, neighbor_name='Owner Person', neighbor_labels=['Entity', 'Person'],
                         neighbor_aliases=[], uuid=_uid(603), logical='P2', kind='DECISION', fact='Person spoke on models',
                         source_node_uuid=u_person, target_node_uuid=u_b, contract=owner.contract('record'),
                         actor_role='owner', stance='stated', current=True, valid_at='2026-12-01T00:00:00Z', invalid_at=None, relations='[]', episodes=[]),
                    dict(anchor=u_b, neighbor=u_mid, neighbor_name='ROCm Runtime', neighbor_labels=['Entity', 'Software'],
                         neighbor_aliases=[], uuid=_uid(604), logical='B2', kind='PROJECT_LINK', fact='Local models run on ROCm',
                         source_node_uuid=u_b, target_node_uuid=u_mid, contract=owner.contract('record'),
                         actor_role='owner', stance='stated', current=True, valid_at='2026-12-03T00:00:00Z', invalid_at=None, relations='[]', episodes=[]),
                ])
            if u_island in frontier:
                rows.append(dict(
                    anchor=u_island, neighbor=u_susp_mid, neighbor_name='Retired Bridge', neighbor_labels=['Entity', 'Software'],
                    neighbor_aliases=[], uuid=_uid(606), logical='S3', kind='USES', fact='Island linked to retired bridge',
                    source_node_uuid=u_island, target_node_uuid=u_susp_mid, contract=owner.contract('record'),
                    actor_role='owner', stance='stated', current=True, valid_at='2026-12-01T00:00:00Z', invalid_at=None, relations='[]', episodes=[],
                ))
            return rows
        if 'UNWIND $pairs AS pair' in query:
            # Verify Neo4j 5.26 LTS temporal ORDER BY and unambiguous aggregation (no unaggregated title in coalesce).
            assert 'ORDER BY CASE WHEN first_at IS NULL THEN 1 ELSE 0 END ASC, first_at DESC' in query
            assert 'ORDER BY valid_at' not in query
            assert 'head([x IN collect(title) + collect(ep2.wary_conversation_title) WHERE x IS NOT NULL AND x <> ""]) AS conversation_title' in query
            assert 'coalesce(title,' not in query
            return [dict(
                from_uuid=u_a, to_uuid=u_island,
                conversation_id='conv:vocal-arch-1', conversation_title='Vocal model architecture',
                valid_at='2026-12-06T12:00:00Z', episode_uuids=[_uid(701), _uid(702)],
            )]
        return []

    driver = _FakeDriver(handler)
    srv = _make_server(driver)
    res = asyncio.run(serve.graph_traverse(
        srv, mode='bridges', seed_node_uuids=[u_a], target_node_uuids=[u_b, u_island], hops=3,
    ))
    assert 'error' not in res
    assert len(res['paths']) == 1
    path_node_ids = [n['uuid'] for n in res['paths'][0]['nodes']]
    assert path_node_ids == [u_a, u_mid, u_b]
    assert u_person not in path_node_ids
    assert u_susp_mid not in path_node_ids
    assert len(res['co_conversation_bridges']) == 1
    assert res['co_conversation_bridges'][0]['bridge_type'] == 'unlinked_island_co_occurrence'
    assert res['co_conversation_bridges'][0]['to_uuid'] == u_island


def test_traverse_claim_chain_walks_both_directions_and_honors_supersession():
    e1, e2, e3, e_susp = _uid(801), _uid(802), _uid(803), _uid(804)
    rec1 = dict(
        uuid=e1, logical='src:K1', kind='DECISION', statement='Initial Vulkan backend choice',
        contract=owner.contract('record'), actor_role='owner', stance='stated',
        current=False, valid_at='2026-12-01T00:00:00Z', invalid_at='2026-12-06T00:00:00Z',
        source_node_uuid=_uid(1), target_node_uuid=_uid(2), target_name='Local GPU', target_labels=['Entity', 'Device'],
        relations='[]', changes='[]', episodes=[_uid(901)],
    )
    rec2 = dict(
        uuid=e2, logical='src:K2', kind='CORRECTION', statement='Refine Vulkan with flash attention',
        contract=owner.contract('record'), actor_role='owner', stance='stated',
        current=False, valid_at='2026-12-03T00:00:00Z', invalid_at='2026-12-06T00:00:00Z',
        source_node_uuid=_uid(1), target_node_uuid=_uid(2), target_name='Local GPU', target_labels=['Entity', 'Device'],
        relations=json.dumps([{'logical': 'src:K1', 'how': 'refines'}]), changes='[]', episodes=[_uid(902)],
    )
    rec3 = dict(
        uuid=e3, logical='src:K3', kind='DECISION', statement='Switch local runtime to ROCm0',
        contract=owner.contract('record'), actor_role='owner', stance='stated',
        current=True, valid_at='2026-12-06T00:00:00Z', invalid_at=None,
        source_node_uuid=_uid(1), target_node_uuid=_uid(2), target_name='Local GPU', target_labels=['Entity', 'Device'],
        relations=json.dumps([{'logical': 'src:K1', 'how': 'replaces'}]), changes='[]', episodes=[_uid(903)],
    )
    rec_susp = dict(
        uuid=e_susp, logical='src:KSUSP', kind='DECISION', statement='Pause staging rollout',
        contract=owner.contract('record'), actor_role='owner', stance='stated',
        current=True, valid_at='2026-12-02T00:00:00Z', invalid_at=None,
        source_node_uuid=_uid(1), target_node_uuid=_uid(2), target_name='Local GPU', target_labels=['Entity', 'Device'],
        relations=json.dumps([{'logical': 'src:KPAUSE', 'how': 'suspended_by', 'at': '2026-12-07T00:00:00Z'}]),
        changes='[]', episodes=[_uid(904)],
    )
    all_recs = [rec1, rec2, rec3, rec_susp]

    def handler(query, params):
        if 'r.uuid = $key' in query:
            # Verify Neo4j 5.26 LTS pre-RETURN WITH r ORDER BY on temporal r.valid_at.
            assert 'WITH r ORDER BY coalesce(r.wary_current, true) DESC' in query
            assert query.rindex('ORDER BY') < query.rindex('RETURN ')
            key = params['key']
            return [r for r in all_recs if r['uuid'] == key or r['logical'] == key]
        if 'CONTAINS $k1' in query:
            assert query.rindex('ORDER BY') < query.rindex('RETURN ')
            k1, k2 = params['k1'], params['k2']
            return [r for r in all_recs if k1 in r['relations'] or (k2 and k2 in r['relations'])]
        if '[datetime($seed_at).epochSeconds' in query:
            # Even if mock returns a suspended ruling, Python filter excludes it from later_subject_rulings!
            return [rec_susp]
        return []

    driver = _FakeDriver(handler)
    srv = _make_server(driver)

    # Starting from OLD claim K1 walks FORWARD to discover K2 (refines) and K3 (replaces).
    forward = asyncio.run(serve.graph_traverse(srv, mode='claim_chain', claim_id='src:K1', hops=2))
    assert forward['standing_summary']['status'] == 'superseded'
    assert forward['standing_summary']['superseded_by'] == ['src:K3']
    assert forward['standing_summary']['refined_by'] == ['src:K2']
    assert {r['logical'] for r in forward['records']} == {'src:K1', 'src:K2', 'src:K3'}
    assert forward['later_subject_rulings'] == []  # suspended claim must not leak as active later ruling!

    # Starting from NEW claim K3 walks BACKWARD to K1 and marks K3 current.
    backward = asyncio.run(serve.graph_traverse(srv, mode='claim_chain', claim_id=e3, hops=2))
    assert backward['standing_summary']['status'] == 'current'
    assert any(rel['from_key'] == 'src:K3' and rel['to_key'] == 'src:K1' and rel['how'] == 'replaces'
               for rel in backward['relations'])
    assert 'later_subject_rulings' in backward

    # Direct suspended_by on seed claim sets status='suspended' now, and 'current' before suspension timestamp!
    susp_now = asyncio.run(serve.graph_traverse(srv, mode='claim_chain', claim_id='src:KSUSP', hops=1))
    assert susp_now['standing_summary']['status'] == 'suspended'
    assert susp_now['standing_summary']['suspended_by'] == ['src:KPAUSE']

    susp_before = asyncio.run(serve.graph_traverse(
        srv, mode='claim_chain', claim_id='src:KSUSP', hops=1, before='2026-12-05T00:00:00Z',
    ))
    assert susp_before['standing_summary']['status'] == 'current'
    assert susp_before['standing_summary']['suspended_by'] == []


def test_traverse_claim_chain_by_edge_uuid_pulls_same_logical_revisions_and_later_subject_rulings():
    e_old, e_curr, e_later = _uid(811), _uid(812), _uid(813)
    subj = _uid(820)
    r_old = dict(
        uuid=e_old, logical='src:REV', kind='DECISION', statement='Earlier revision',
        contract=owner.contract('record'), actor_role='owner', stance='stated',
        current=False, valid_at='2026-12-01T00:00:00Z', invalid_at=None,
        source_node_uuid=_uid(1), target_node_uuid=subj, target_name='Workstation', target_labels=['Entity', 'Device'],
        relations='[]', changes='[]', episodes=[_uid(901)],
    )
    r_curr = dict(
        uuid=e_curr, logical='src:REV', kind='DECISION', statement='Current revision',
        contract=owner.contract('record'), actor_role='owner', stance='stated',
        current=True, valid_at='2026-12-04T00:00:00Z', invalid_at=None,
        source_node_uuid=_uid(1), target_node_uuid=subj, target_name='Workstation', target_labels=['Entity', 'Device'],
        relations='[]', changes='[]', episodes=[_uid(902)],
    )
    r_later = dict(
        uuid=e_later, logical='src:LATER', kind='CORRECTION', statement='Later correction on Workstation',
        contract=owner.contract('record'), actor_role='owner', stance='stated',
        current=True, valid_at='2026-12-06T00:00:00Z', invalid_at=None,
        source_node_uuid=_uid(1), target_node_uuid=subj, target_name='Workstation', target_labels=['Entity', 'Device'],
        relations='[]', changes='[]', episodes=[_uid(903)],
    )

    def handler(query, params):
        if 'r.uuid = $key' in query:
            key = params['key']
            return [r for r in (r_curr, r_old) if r['uuid'] == key or r['logical'] == key]
        if 'CONTAINS $k1' in query:
            return []
        if '[datetime($seed_at).epochSeconds' in query:
            assert 'toString(r.valid_at) >' not in query
            return [r_later]
        return []

    srv = _make_server(_FakeDriver(handler))
    res = asyncio.run(serve.graph_traverse(srv, mode='claim_chain', claim_id=e_old, hops=2))
    assert {r['uuid'] for r in res['records']} == {e_old, e_curr}
    assert res['standing_summary']['revision_count'] == 2
    assert len(res['later_subject_rulings']) == 1
    assert res['later_subject_rulings'][0]['uuid'] == e_later


def test_traverse_conversation_digest_resolves_episode_excludes_suspended_and_pages():
    ep1, ep2, ep3 = _uid(911), _uid(912), _uid(913)
    target_uid = _uid(920)
    art_uid = _uid(930)

    def handler(query, params):
        if 'RETURN ep.wary_conversation_id AS cid' in query or ('RETURN ep.' in query and 'AS cid' in query):
            return [dict(cid='conv:hold-review-1')]
        if 'collect(ep.uuid) AS ep_uuids' in query:
            assert 'WITH collect(ep) AS candidates UNWIND candidates AS ep' in query
            return [dict(
                ep_uuids=[ep1, ep2, ep3], title='Hold mechanism review',
                first_valid_at='2026-12-06T01:00:00Z', last_valid_at='2026-12-06T02:00:00Z',
            )]
        if 'ARTIFACT_IN' in query:
            # Verify Neo4j 5.26 LTS publication gate on Artifact doc and pre-ORDER BY WITH projection.
            assert 'WITH DISTINCT doc, ep.uuid AS episode_uuid WHERE ' in query
            assert graph_traversal.published_node('doc') in query
            assert ' WITH doc, episode_uuid ORDER BY doc.name, doc.uuid LIMIT 20 RETURN ' in query
            return [dict(uuid=art_uid, name='holds-design.md', document_id='doc-1', artifact_kind='markdown', episode_uuid=ep2)]
        if 'MENTIONS' in query and 'RELATES_TO' in query:
            assert ']->(n)' in query
            assert query.rindex('ORDER BY') < query.rindex('RETURN ')
            return [
                dict(uuid=_uid(941), logical='c:1', kind='REQUIREMENT', statement='Separate schedule from locks',
                     contract=owner.contract('record'), actor_role='owner', stance='stated', current=True,
                     valid_at='2026-12-06T01:05:00Z', invalid_at=None, source_node_uuid=_uid(1),
                     target_node_uuid=target_uid, target_name='holds.py', target_labels=['Entity', 'Artifact'],
                     _relations='[]', episodes=[ep1]),
                dict(uuid=_uid(943), logical='c:susp', kind='DECISION', statement='Suspended hold rule',
                     contract=owner.contract('record'), actor_role='owner', stance='stated', current=True,
                     valid_at='2026-12-06T01:20:00Z', invalid_at=None, source_node_uuid=_uid(1),
                     target_node_uuid=target_uid, target_name='holds.py', target_labels=['Entity', 'Artifact'],
                     _relations=json.dumps([{'how': 'suspended_by', 'logical': 'c:2', 'at': '2026-12-06T01:40:00Z'}]),
                     episodes=[ep2]),
                dict(uuid=_uid(942), logical='c:2', kind='DECISION', statement='Adopt holds.json scoped registry',
                     contract=owner.contract('record'), actor_role='owner', stance='adopted', current=True,
                     valid_at='2026-12-06T01:45:00Z', invalid_at=None, source_node_uuid=_uid(1),
                     target_node_uuid=target_uid, target_name='holds.py', target_labels=['Entity', 'Artifact'],
                     _relations='[]', episodes=[ep3]),
            ]
        return []

    driver = _FakeDriver(handler)
    srv = _make_server(driver)
    res = asyncio.run(serve.graph_traverse(srv, mode='conversation', episode_uuid=ep1, limit=1, offset=0))
    assert 'error' not in res
    assert res['conversation']['conversation_id'] == 'conv:hold-review-1'
    assert res['conversation']['total_episodes'] == 3
    assert res['conversation']['first_episode_uuid'] == ep1
    assert res['conversation']['last_episode_uuid'] == ep3
    assert res['total_claims'] == 2  # suspended claim filtered out cleanly
    assert len(res['claims']) == 1
    assert '_relations' not in res['claims'][0]
    assert res['next_offset'] == 1
    assert res['entities'][0]['name'] == 'holds.py'
    assert res['entities'][0]['claim_count'] == 2
    assert res['artifacts'][0]['name'] == 'holds-design.md'


def test_traverse_graph_and_resolve_nodes_validate_bounds_and_sanitize_errors():
    def failing_handler(query, params):
        raise RuntimeError('bolt://secret-host:7687 Cypher syntax details')

    srv = _make_server(_FakeDriver(failing_handler))

    bad_mode = asyncio.run(serve.graph_traverse(srv, mode='bogus'))
    assert 'error' in bad_mode and 'neighborhood' in bad_mode['error']

    bad_resolve = asyncio.run(serve.node_resolve(srv, ['x'], mode='bogus'))
    assert 'error' in bad_resolve and 'hybrid' in bad_resolve['error']

    bad_hops = asyncio.run(serve.graph_traverse(srv, mode='neighborhood', seed_node_uuids=[_uid(1)], hops=9))
    assert 'error' in bad_hops

    bad_bridges = asyncio.run(serve.graph_traverse(srv, mode='bridges', seed_node_uuids=[_uid(1)]))
    assert 'error' in bad_bridges

    sanitized = asyncio.run(serve.graph_traverse(srv, mode='neighborhood', seed_node_uuids=[_uid(1)]))
    assert sanitized == {'error': 'Graph traversal failed; retry later.'}
    assert 'secret-host' not in json.dumps(sanitized)


def test_walk_telemetry_opt_in_schema_zero_text_leak_and_fail_open(monkeypatch, tmp_path):
    walk_file = tmp_path / 'telemetry' / 'walks.jsonl'
    seed_u = _uid(700)
    nbr_u = _uid(701)
    edge_u = _uid(702)
    pass_u = _uid(703)
    work_u = _uid(704)
    secret_query = 'CONFIDENTIAL_QUERY_STRING_NEVER_LOG_ME'
    secret_quote = 'VERBATIM_TRANSCRIPT_QUOTE_NEVER_LOG_ME'

    # 1. Off by default: zero file created when WARY_MCP_WALK_LOG is unset.
    monkeypatch.delenv('WARY_MCP_WALK_LOG', raising=False)
    srv_off = _make_server(_FakeDriver(lambda q, p: []))
    asyncio.run(serve.node_resolve(srv_off, [secret_query]))
    assert not walk_file.exists()

    # 2. Enabled: logs exact 9-key non-content JSONL across all 6 instrumented tools.
    monkeypatch.setenv('WARY_MCP_WALK_LOG', str(walk_file))
    node_reads.invalidate_catalog()

    async def fake_resolve_nodes(driver, group, names):
        return dict(
            group=group,
            results=[dict(requested=names[0], matches=[dict(uuid=nbr_u, name='Target')], match_count=1, near_matches=[])],
        )

    async def fake_get_node_claims(driver, group, node_uuids, **kw):
        return dict(
            group=group,
            results=[dict(node_uuid=node_uuids[0], claims=[dict(uuid=edge_u, target_node_uuid=nbr_u, statement=secret_quote)])],
        )

    async def fake_get_node_links(driver, group, node_uuids, **kw):
        return dict(
            group=group,
            links=[dict(from_node=dict(uuid=seed_u, name='Seed'), to_node=dict(uuid=nbr_u, name='Neighbor'), type='PART_OF')],
        )

    async def fake_traverse(driver, group, **kw):
        return dict(
            group=group, mode='neighborhood',
            nodes=[dict(uuid=seed_u, is_seed=True, hop=0), dict(uuid=nbr_u, is_seed=False, hop=2)],
            edges=[dict(uuid=edge_u, fact=secret_quote)],
        )

    async def fake_read_claims(client, group, query, **kw):
        return [dict(uuid=edge_u, target_node_uuid=nbr_u, statement=secret_quote)]

    async def fake_read_passages(client, group, query, **kw):
        return [dict(uuid=pass_u, work=work_u, text=secret_quote)]

    srv_on = _make_server(_FakeDriver(lambda q, p: []))
    with patch.object(node_reads, 'resolve_nodes', fake_resolve_nodes), \
         patch.object(node_reads, 'get_node_claims', fake_get_node_claims), \
         patch.object(node_reads, 'get_node_links', fake_get_node_links), \
         patch.object(graph_traversal, 'traverse', fake_traverse), \
         patch('wary.graph.records.read_claims', fake_read_claims), \
         patch.object(owner, 'load_optional_extension', return_value=SimpleNamespace(read_passages=fake_read_passages)):
        asyncio.run(serve.node_resolve(srv_on, [secret_query]))
        asyncio.run(serve.node_read(srv_on, 'get_node_claims', [seed_u]))
        asyncio.run(serve.node_read(srv_on, 'get_node_links', [seed_u]))
        asyncio.run(serve.graph_traverse(srv_on, mode='neighborhood', seed_node_uuids=[seed_u]))
        asyncio.run(serve.claim_search(srv_on, secret_query))
        asyncio.run(serve.passage_search(srv_on, secret_query))
        # Also test a zero-hit + malformed non-UUID input to verify zero_hit=True and zero raw-text leakage.
        asyncio.run(serve.graph_traverse(srv_on, mode='claim_chain', claim_id=secret_query))

    raw_text = walk_file.read_text(encoding='utf-8')
    assert secret_query not in raw_text
    assert secret_quote not in raw_text

    rows = [json.loads(line) for line in raw_text.splitlines() if line.strip()]
    assert len(rows) == 7
    expected_keys = {'ts', 'tool', 'group', 'seed_uuids', 'reached_uuids', 'hop_count', 'result_count', 'zero_hit', 'duration_ms'}
    for row in rows:
        assert set(row.keys()) == expected_keys
        assert row['group'] == 'wary-test'
        assert isinstance(row['duration_ms'], (int, float)) and row['duration_ms'] >= 0.0
        assert isinstance(row['zero_hit'], bool)
        assert isinstance(row['hop_count'], int) and row['hop_count'] >= 0

    assert [r['tool'] for r in rows] == [
        'resolve_nodes', 'get_node_claims', 'get_node_links', 'traverse_graph',
        'search_claims', 'search_passages', 'traverse_graph',
    ]
    assert rows[0]['reached_uuids'] == [nbr_u] and rows[0]['zero_hit'] is False
    assert rows[1]['seed_uuids'] == [seed_u] and edge_u in rows[1]['reached_uuids'] and rows[1]['hop_count'] == 1
    assert rows[2]['seed_uuids'] == [seed_u] and rows[2]['reached_uuids'] == [nbr_u] and rows[2]['result_count'] == 1
    assert rows[3]['seed_uuids'] == [seed_u] and rows[3]['reached_uuids'] == [nbr_u] and rows[3]['hop_count'] == 2
    assert rows[4]['result_count'] == 1 and nbr_u in rows[4]['reached_uuids']
    assert rows[5]['result_count'] == 1 and pass_u in rows[5]['reached_uuids']
    # Malformed non-UUID claim_id must NOT appear in seed_uuids.
    assert rows[6]['seed_uuids'] == []

    # 3. Fail-open on unwritable path (directory instead of file): MCP call still succeeds cleanly.
    unwritable_dir = tmp_path / 'cannot_open_dir'
    unwritable_dir.mkdir()
    monkeypatch.setenv('WARY_MCP_WALK_LOG', str(unwritable_dir))
    with patch.object(node_reads, 'resolve_nodes', fake_resolve_nodes):
        ok_res = asyncio.run(serve.node_resolve(srv_on, ['Target']))
    assert 'error' not in ok_res
    assert ok_res['results'][0]['matches'][0]['uuid'] == nbr_u


def test_hook_incoming_members_flag_default_off_and_bounded_enabled(monkeypatch):
    u_proj = _uid(850)
    u_child = _uid(851)
    u_person = _uid(852)
    u_mega = _uid(860)
    u_mega_match = _uid(861)
    u_mega_noise = _uid(862)

    proj_mention = dict(
        uuid=u_proj, name='Project Orion', labels=['Entity', 'Project'],
        mentions=[dict(text_index=0, start=0, end=13, matched='Project Orion', stored='Project Orion')],
    )
    child_claim = dict(
        record='c-child-1', logical='log-child-1', kind='DECISION',
        statement='Use low-power radio relay on Satellite Module.',
        target_node_uuid=u_child, valid_at='2026-12-01T00:00:00Z',
        evidence=[], relations=[],
    )

    def _run_subject(mentions, prompt_text, *, incoming_members, incoming_counts, claims_by_uid):
        seen_calls = []

        async def reader(session, tool, arguments, field):
            seen_calls.append((tool, dict(arguments)))
            if tool == 'resolve_mentions':
                return {'matches': mentions}
            if tool == 'get_node_claims':
                return {'results': [dict(node_uuid=uid, claims=claims_by_uid.get(uid, [])) for uid in arguments['node_uuids']]}
            if tool == 'get_node_links':
                reply = {'links': []}
                if arguments.get('include_incoming_members'):
                    reply['incoming_members'] = list(incoming_members)
                    reply['incoming_member_counts'] = dict(incoming_counts)
                return reply
            raise AssertionError(tool)

        @asynccontextmanager
        async def transport(*args):
            yield None, None

        with patch('mcp.ClientSession', return_value=AsyncMock()), \
             patch('mcp.client.streamable_http.streamable_http_client', transport), \
             patch.object(hook_retrieve, '_reader_call', reader):
            res = asyncio.run(hook_retrieve.subject_candidates('offline', [prompt_text]))
        return res, seen_calls

    incoming = [
        dict(
            from_node=dict(uuid=u_child, name='Satellite Module', labels=['Entity', 'Hardware']),
            to_node=dict(uuid=u_proj, name='Project Orion', labels=['Entity', 'Project']),
            type='PART_OF', edge_uuid=_uid(870), contract=owner.contract('project'), navigation_direction='incoming',
        ),
        dict(
            from_node=dict(uuid=u_person, name='Team Member', labels=['Entity', 'Person']),
            to_node=dict(uuid=u_proj, name='Project Orion', labels=['Entity', 'Project']),
            type='PART_OF', edge_uuid=_uid(871), contract=owner.contract('project'), navigation_direction='incoming',
        ),
    ]

    # 1. Default off: does NOT pass include_incoming_members and does NOT pull child claims.
    monkeypatch.delenv('WARY_HOOK_INCOMING_MEMBERS', raising=False)
    assert hook_retrieve.hook_incoming_members_enabled() is False
    res_off, calls_off = _run_subject(
        [proj_mention], 'Project Orion status',
        incoming_members=incoming, incoming_counts={u_proj: 2},
        claims_by_uid={u_proj: [], u_child: [child_claim]},
    )
    link_calls_off = [args for tool, args in calls_off if tool == 'get_node_links']
    assert link_calls_off and 'include_incoming_members' not in link_calls_off[0]
    assert [c['record'] for c in res_off['claims']] == []

    # 2. Enabled: passes include_incoming_members=True, expands non-barrier child, skips Person barrier.
    monkeypatch.setenv('WARY_HOOK_INCOMING_MEMBERS', '1')
    assert hook_retrieve.hook_incoming_members_enabled() is True
    res_on, calls_on = _run_subject(
        [proj_mention], 'Project Orion status',
        incoming_members=incoming, incoming_counts={u_proj: 2},
        claims_by_uid={u_proj: [], u_child: [child_claim]},
    )
    link_calls_on = [args for tool, args in calls_on if tool == 'get_node_links']
    assert link_calls_on and link_calls_on[0].get('include_incoming_members') is True
    assert [c['record'] for c in res_on['claims']] == ['c-child-1']
    assert u_person not in {n['uuid'] for n in res_on['nodes']}

    # 3. Mega-hub guard (>60 incoming members): keeps overlapping child and blocks zero-overlap noise.
    mega_mention = dict(
        uuid=u_mega, name='Enterprise Platform', labels=['Entity', 'Project'],
        mentions=[dict(text_index=0, start=0, end=19, matched='Enterprise Platform', stored='Enterprise Platform')],
    )
    mega_incoming = [
        dict(
            from_node=dict(uuid=u_mega_match, name='Telemetry Pipeline', labels=['Entity', 'Software']),
            to_node=dict(uuid=u_mega, name='Enterprise Platform', labels=['Entity', 'Project']),
            type='PART_OF', edge_uuid=_uid(880), contract=owner.contract('project'), navigation_direction='incoming',
        ),
        dict(
            from_node=dict(uuid=u_mega_noise, name='Cafeteria Menu', labels=['Entity', 'Topic']),
            to_node=dict(uuid=u_mega, name='Enterprise Platform', labels=['Entity', 'Project']),
            type='PART_OF', edge_uuid=_uid(881), contract=owner.contract('project'), navigation_direction='incoming',
        ),
    ]
    res_mega, _ = _run_subject(
        [mega_mention], 'Enterprise Platform telemetry latency',
        incoming_members=mega_incoming, incoming_counts={u_mega: 95},
        claims_by_uid={u_mega: [], u_mega_match: [], u_mega_noise: []},
    )
    mega_node_ids = {n['uuid'] for n in res_mega['nodes']}
    assert u_mega_match in mega_node_ids
    assert u_mega_noise not in mega_node_ids
    assert any(w.get('reason') == 'mega-hub incoming member without context overlap' for w in res_mega['withheld_links'])


def test_hook_neutral_placement_flag_default_off_and_neutral_enabled(monkeypatch):
    part_of_link = dict(
        from_node=dict(uuid=_uid(950), name='Audio Node'),
        to_node=dict(uuid=_uid(951), name='Home Lab'),
        type='PART_OF',
        edge_uuid=_uid(952),
        contract=owner.contract('project'),
        stance='proposed',
        witness=dict(kind='DECISION', statement='Audio Node belongs to Home Lab'),
    )
    cand_via = dict(
        record='rec-1', kind='DECISION', valid_at='2026-12-01T00:00:00Z',
        statement='Keep local voice model isolated.',
        subject_discovery=dict(uuid=_uid(950), name='Audio Node', via_link=part_of_link),
    )
    cand_direct = dict(
        record='rec-2', kind='DECISION', valid_at='2026-12-02T00:00:00Z',
        statement='Use neutral routing for codename subsystem.',
        graph_placement=[dict(from_name='Codename Sub', to_name='Parent Program', type='PART_OF', contract=owner.contract('project'))],
    )

    # 1. Default off: preserves legacy structural_route wording and does NOT emit graph placement for direct claims.
    monkeypatch.delenv('WARY_HOOK_NEUTRAL_PLACEMENT', raising=False)
    assert hook_render.neutral_placement_enabled() is False
    legacy_via_line = hook_render.judge_line('R01', cand_via)
    assert 'structural route: Audio Node PART_OF Home Lab (placement stance: proposed; not record ownership)' in legacy_via_line
    assert 'graph placement:' not in legacy_via_line
    legacy_direct_line = hook_render.judge_line('R02', cand_direct)
    assert 'graph placement:' not in legacy_direct_line

    # 2. Enabled: renders strictly neutral factual `child PART_OF parent` with ZERO editorial warning banner.
    monkeypatch.setenv('WARY_HOOK_NEUTRAL_PLACEMENT', '1')
    assert hook_render.neutral_placement_enabled() is True
    neutral_via_line = hook_render.judge_line('R01', cand_via)
    assert 'graph placement: Audio Node PART_OF Home Lab' in neutral_via_line
    assert 'placement stance:' not in neutral_via_line
    assert '[unrelated project cluster' not in neutral_via_line
    assert hook_render.structural_route(part_of_link) == 'Audio Node PART_OF Home Lab'

    neutral_direct_line = hook_render.judge_line('R02', cand_direct)
    assert 'graph placement: Codename Sub PART_OF Parent Program' in neutral_direct_line
    assert '[unrelated project cluster' not in neutral_direct_line

    # Qualified selection representation mode also emits neutral placement without warning banner.
    monkeypatch.setenv('WARY_SELECTION_REPRESENTATION', 'qualified')
    qual_via_line = hook_render.judge_line('R01', cand_via)
    assert 'graph placement: Audio Node PART_OF Home Lab' in qual_via_line
    assert 'structural route:' not in qual_via_line
    assert '[unrelated project cluster' not in qual_via_line
    monkeypatch.delenv('WARY_SELECTION_REPRESENTATION', raising=False)

    # 3. subject_snapshot attaches graph_placement ONLY when WARY_HOOK_NEUTRAL_PLACEMENT=1.
    state = dict(
        route='literal', stage='complete',
        nodes={_uid(950): dict(node=dict(name='Audio Node', labels=['Entity', 'Hardware'], attributes={}), queries=['Audio Node'])},
        rows=[dict(node_uuid=_uid(950), claims=[dict(record='rec-3', kind='DECISION', statement='Keep quiet.')])],
        links=[],
        placements_by_node={_uid(950): [dict(from_uuid=_uid(950), from_name='Audio Node', to_uuid=_uid(951), to_name='Home Lab', type='PART_OF', contract=owner.contract('project'))]},
    )
    snap_on = hook_retrieve.subject_snapshot(state, None)
    assert snap_on['claims'][0]['graph_placement'][0]['to_name'] == 'Home Lab'

    monkeypatch.delenv('WARY_HOOK_NEUTRAL_PLACEMENT', raising=False)
    snap_off = hook_retrieve.subject_snapshot(state, None)
    assert 'graph_placement' not in snap_off['claims'][0]


def test_traverse_graph_full_profile_only_and_core_turn1_budget(monkeypatch):
    monkeypatch.setattr(serve, '_artifacts_enabled', lambda: False)
    monkeypatch.setattr(serve, '_notes_enabled', lambda: False)
    monkeypatch.setattr(serve.owner, 'has_optional_extension', lambda name: False)

    def _build(profile: str):
        instr = serve._build_mcp_instructions(
            artifacts_enabled=False, notes_enabled=False, links_enabled=True, tool_profile=profile,
        )
        srv = SimpleNamespace(
            mcp=serve.MCPServer(f'Wary {profile}', instructions=instr),
            GraphitiService=type('DummyService', (), {'initialize': staticmethod(lambda self, **kw: None)}),
            config=SimpleNamespace(
                server=SimpleNamespace(tool_profile=profile),
                graphiti=SimpleNamespace(group_id='wary-test'),
                database=SimpleNamespace(providers=SimpleNamespace(neo4j=SimpleNamespace(database='neo4j'))),
            ),
            graphiti_service=None,
        )
        serve.register_read_tools(srv, tool_profile=profile)
        serve.restrict(srv, tool_profile=profile)
        return srv, instr

    core_srv, core_instr = _build('core')
    core_tools = core_srv.mcp._tool_manager.list_tools()
    core_names = {t.name for t in core_tools}
    assert len(core_tools) == 12
    assert 'traverse_graph' not in core_names
    assert 'resolve_nodes' in core_names
    core_schema_chars = len(json.dumps([
        {'name': t.name, 'description': t.description, 'inputSchema': t.parameters} for t in core_tools
    ]))
    assert core_schema_chars + len(core_instr) < 11_000

    full_srv, full_instr = _build('full')
    full_tools = full_srv.mcp._tool_manager.list_tools()
    full_by_name = {t.name: t for t in full_tools}
    assert len(full_tools) == 18
    assert 'traverse_graph' in full_by_name
    assert 'traverse_graph' in full_instr
    ann = full_by_name['traverse_graph'].annotations
    dumped = ann.model_dump(by_alias=True) if hasattr(ann, 'model_dump') else {}
    assert dumped.get('readOnlyHint', getattr(ann, 'read_only_hint', None)) is True
    assert dumped.get('destructiveHint', getattr(ann, 'destructive_hint', None)) is False
    resolve_props = full_by_name['resolve_nodes'].parameters.get('properties') or {}
    assert {'names', 'mode', 'center_node_uuid', 'limit'} <= set(resolve_props)


def test_expand_one_hop_guards_null_contract_and_preserves_variant_of_direction():
    u_parent = _uid(1101)
    u_variant = _uid(1102)
    u_legacy = _uid(1103)
    seen_queries: list[tuple[str, dict]] = []

    def handler(query, params):
        seen_queries.append((query, dict(params)))
        if 'n.uuid IN $uuids' in query:
            return [dict(uuid=u_parent, name='Parent Family', labels=['Entity', 'Software'], aliases=[], attributes={}, domain_properties=[])]
        if 'VARIANT_OF' in query:
            assert 'coalesce(startNode(r).name, "") + " VARIANT_OF " + coalesce(endNode(r).name, "") AS fact' in query
            assert 'a.name + " VARIANT_OF " + b.name' not in query
            return [dict(
                anchor=u_parent, neighbor=u_variant, neighbor_name='Child Variant',
                neighbor_labels=['Entity', 'Software'], neighbor_aliases=[],
                uuid=_uid(1110), logical=None, kind='VARIANT_OF',
                fact='Child Variant VARIANT_OF Parent Family',
                source_node_uuid=u_variant, target_node_uuid=u_parent,
                contract=owner.contract('assistant-family'), actor_role=None, stance='stated',
                current=True, valid_at=None, invalid_at=None, relations=None, episodes=[],
            )]
        if 'UNWIND $frontier AS uid' in query:
            assert '($before IS NULL OR coalesce(r.wary_contract, "") <> $cc_contract)' in query
            assert 'r.wary_contract <> $cc_contract' not in query
            return [dict(
                anchor=u_parent, neighbor=u_legacy, neighbor_name='Legacy Target',
                neighbor_labels=['Entity', 'Topic'], neighbor_aliases=[],
                uuid=_uid(1111), logical='L-NULL-CONTRACT', kind='USES', fact='Legacy uncontracted link',
                source_node_uuid=u_parent, target_node_uuid=u_legacy,
                contract=None, actor_role=None, stance='stated',
                current=True, valid_at='2026-12-01T00:00:00Z', invalid_at=None, relations='[]', episodes=[],
            )]
        return []

    srv = _make_server(_FakeDriver(handler))
    res = asyncio.run(serve.graph_traverse(srv, mode='neighborhood', seed_node_uuids=[u_parent], hops=1))
    assert 'error' not in res
    v_edges = [e for e in res['edges'] if e['kind'] == 'VARIANT_OF']
    assert len(v_edges) == 1
    assert v_edges[0]['fact'] == 'Child Variant VARIANT_OF Parent Family'
    assert v_edges[0]['source_node_uuid'] == u_variant
    assert v_edges[0]['target_node_uuid'] == u_parent

    res_hist = asyncio.run(serve.graph_traverse(
        srv, mode='neighborhood', seed_node_uuids=[u_parent], hops=1, before='2026-12-05T00:00:00Z',
    ))
    assert any(e['uuid'] == _uid(1111) for e in res_hist['edges'])


def test_trace_claim_chain_json_quotes_lookup_tokens_and_avoids_reciprocal_false_truncation():
    e1, e2, e3, e10, e10_child = _uid(1201), _uid(1202), _uid(1203), _uid(1210), _uid(1211)
    rec1 = dict(
        uuid=e1, logical='src:K1', kind='DECISION', statement='Initial rule K1',
        contract=owner.contract('record'), actor_role='owner', stance='stated',
        current=False, valid_at='2026-12-01T00:00:00Z', invalid_at='2026-12-03T00:00:00Z',
        source_node_uuid=_uid(1), target_node_uuid=_uid(2), target_name='Core Module', target_labels=['Entity', 'Software'],
        relations=json.dumps([{'logical': 'src:K2', 'how': 'replaced_by', 'at': '2026-12-03T00:00:00Z'}]),
        changes='[]', episodes=[_uid(1250)],
    )
    rec2 = dict(
        uuid=e2, logical='src:K2', kind='DECISION', statement='Replacement rule K2',
        contract=owner.contract('record'), actor_role='owner', stance='stated',
        current=True, valid_at='2026-12-03T00:00:00Z', invalid_at=None,
        source_node_uuid=_uid(1), target_node_uuid=_uid(2), target_name='Core Module', target_labels=['Entity', 'Software'],
        relations=json.dumps([{'logical': 'src:K1', 'how': 'replaces'}]),
        changes='[]', episodes=[_uid(1251)],
    )
    rec10 = dict(
        uuid=e10, logical='src:K10', kind='DECISION', statement='Unrelated rule K10',
        contract=owner.contract('record'), actor_role='owner', stance='stated',
        current=False, valid_at='2026-12-01T00:00:00Z', invalid_at='2026-12-04T00:00:00Z',
        source_node_uuid=_uid(1), target_node_uuid=_uid(2), target_name='Core Module', target_labels=['Entity', 'Software'],
        relations='[]', changes='[]', episodes=[_uid(1252)],
    )
    rec10_child = dict(
        uuid=e10_child, logical='src:K10_CHILD', kind='DECISION', statement='Replaces K10 only',
        contract=owner.contract('record'), actor_role='owner', stance='stated',
        current=True, valid_at='2026-12-04T00:00:00Z', invalid_at=None,
        source_node_uuid=_uid(1), target_node_uuid=_uid(2), target_name='Core Module', target_labels=['Entity', 'Software'],
        relations=json.dumps([{'logical': 'src:K10', 'how': 'replaces'}]),
        changes='[]', episodes=[_uid(1253)],
    )
    rec3 = dict(
        uuid=e3, logical='src:K3', kind='CORRECTION', statement='Refines K2',
        contract=owner.contract('record'), actor_role='owner', stance='stated',
        current=True, valid_at='2026-12-05T00:00:00Z', invalid_at=None,
        source_node_uuid=_uid(1), target_node_uuid=_uid(2), target_name='Core Module', target_labels=['Entity', 'Software'],
        relations=json.dumps([{'logical': 'src:K2', 'how': 'refines'}]),
        changes='[]', episodes=[_uid(1254)],
    )

    active_recs = [rec1, rec2, rec10, rec10_child]
    seen_incoming_tokens: list[tuple[str, str | None]] = []

    def handler(query, params):
        if 'r.uuid = $key' in query:
            key = params['key']
            return [r for r in active_recs if r['uuid'] == key or r['logical'] == key]
        if 'CONTAINS $k1' in query:
            k1, k2 = params['k1'], params['k2']
            seen_incoming_tokens.append((k1, k2))
            return [r for r in active_recs if k1 in r['relations'] or (k2 and k2 in r['relations'])]
        return []

    srv = _make_server(_FakeDriver(handler))

    # 1. Exact JSON-quoted lookup prevents "src:K1" from matching "src:K10", and reciprocal link K2->K1 at depth==hops keeps limit_hit=False.
    res_fwd = asyncio.run(serve.graph_traverse(srv, mode='claim_chain', claim_id='src:K1', hops=1))
    assert 'error' not in res_fwd
    assert ('"src:K1"', json.dumps(e1, ensure_ascii=False)) in seen_incoming_tokens
    assert {r['logical'] for r in res_fwd['records']} == {'src:K1', 'src:K2'}
    assert res_fwd['limit_hit'] is False

    # 2. Walking backward from K2 to K1 at depth==hops also sees already-visited K2 from incoming_query without false limit_hit.
    res_bwd = asyncio.run(serve.graph_traverse(srv, mode='claim_chain', claim_id='src:K2', hops=1))
    assert 'error' not in res_bwd
    assert {r['logical'] for r in res_bwd['records']} == {'src:K1', 'src:K2'}
    assert res_bwd['limit_hit'] is False

    # 3. Adding an unvisited hop-2 neighbor K3 DOES trigger limit_hit=True when hops=1.
    active_recs.append(rec3)
    res_trunc = asyncio.run(serve.graph_traverse(srv, mode='claim_chain', claim_id='src:K1', hops=1))
    assert res_trunc['limit_hit'] is True


def test_conversation_digest_clean_not_found_omits_error_key():
    missing_ep = _uid(1301)
    srv = _make_server(_FakeDriver(lambda q, p: []))
    res = asyncio.run(serve.graph_traverse(srv, mode='conversation', episode_uuid=missing_ep))
    assert 'error' not in res
    assert res['conversation'] is None
    assert res['unavailable_episode_uuid'] == missing_ep
    assert res['claims'] == []
    assert res['artifacts'] == []


def test_find_bridges_tracks_remaining_depth_per_node_on_asymmetric_overlap():
    # Graph: S1 -- T1 -- M1 -- M2 -- N1 -- S2.
    # With seeds=[S1, S2], targets=[T1], hops=4 (half_left=2, half_right=2):
    # Left grow touches T1 at step=1 (remaining depth 1, so M1 is seen but not expanded).
    # Right grow starts at T1 with remaining depth 2, so T1 MUST be expanded deeper to expand M1 -> M2
    # and uncover the 4-hop bridge S2 -- N1 -- M2 -- M1 -- T1.
    u_s1, u_s2, u_t1 = _uid(1401), _uid(1402), _uid(1403)
    u_m1, u_m2, u_n1 = _uid(1404), _uid(1405), _uid(1406)

    names = {
        u_s1: 'Seed One', u_s2: 'Seed Two', u_t1: 'Target One',
        u_m1: 'Mid One', u_m2: 'Mid Two', u_n1: 'Hop One',
    }
    undirected_edges = [
        (u_s1, u_t1, _uid(1451), 'S1 links T1'),
        (u_t1, u_m1, _uid(1452), 'T1 links M1'),
        (u_m1, u_m2, _uid(1453), 'M1 links M2'),
        (u_m2, u_n1, _uid(1454), 'M2 links N1'),
        (u_n1, u_s2, _uid(1455), 'N1 links S2'),
    ]

    def handler(query, params):
        if 'n.uuid IN $uuids' in query:
            return [
                dict(uuid=u, name=names[u], labels=['Entity', 'Project'], aliases=[], attributes={}, domain_properties=[])
                for u in params['uuids'] if u in names
            ]
        if 'VARIANT_OF' in query:
            return []
        if 'UNWIND $frontier AS uid' in query:
            frontier = set(params['frontier'])
            rows = []
            for a, b, euid, fact in undirected_edges:
                if a in frontier:
                    rows.append(dict(
                        anchor=a, neighbor=b, neighbor_name=names[b], neighbor_labels=['Entity', 'Project'],
                        neighbor_aliases=[], uuid=euid, logical=euid, kind='PROJECT_LINK', fact=fact,
                        source_node_uuid=a, target_node_uuid=b, contract=owner.contract('record'),
                        actor_role='owner', stance='stated', current=True,
                        valid_at='2026-12-01T00:00:00Z', invalid_at=None, relations='[]', episodes=[],
                    ))
                if b in frontier:
                    rows.append(dict(
                        anchor=b, neighbor=a, neighbor_name=names[a], neighbor_labels=['Entity', 'Project'],
                        neighbor_aliases=[], uuid=euid, logical=euid, kind='PROJECT_LINK', fact=fact,
                        source_node_uuid=a, target_node_uuid=b, contract=owner.contract('record'),
                        actor_role='owner', stance='stated', current=True,
                        valid_at='2026-12-01T00:00:00Z', invalid_at=None, relations='[]', episodes=[],
                    ))
            return rows
        return []

    srv = _make_server(_FakeDriver(handler))
    res = asyncio.run(serve.graph_traverse(
        srv, mode='bridges', seed_node_uuids=[u_s1, u_s2], target_node_uuids=[u_t1], hops=4,
    ))
    assert 'error' not in res
    by_pair = {(p['from_uuid'], p['to_uuid']): [n['uuid'] for n in p['nodes']] for p in res['paths']}
    assert by_pair.get((u_s1, u_t1)) == [u_s1, u_t1]
    assert by_pair.get((u_s2, u_t1)) == [u_s2, u_n1, u_m2, u_m1, u_t1]


def test_hook_placements_by_node_excludes_hub_barriers_and_contextless_homonyms(monkeypatch):
    monkeypatch.setenv('WARY_HOOK_NEUTRAL_PLACEMENT', '1')
    monkeypatch.delenv('WARY_HOOK_INCOMING_MEMBERS', raising=False)

    u_nova_match = _uid(1501)
    u_nova_homonym = _uid(1502)
    u_person = _uid(1503)
    u_asst = _uid(1504)
    u_proj_engine = _uid(1510)
    u_proj_food = _uid(1511)

    prompt_text = 'Nova engine latency with Jordan Blake and Helper Bot'
    mentions = [
        dict(
            uuid=u_nova_match, name='Nova Engine', labels=['Entity', 'Software'],
            mentions=[dict(text_index=0, start=0, end=4, matched='Nova', stored='nova')],
        ),
        dict(
            uuid=u_nova_homonym, name='Nova Bakery', labels=['Entity', 'Organization'],
            mentions=[dict(text_index=0, start=0, end=4, matched='Nova', stored='nova')],
        ),
        dict(
            uuid=u_person, name='Jordan Blake', labels=['Entity', 'Person'],
            mentions=[dict(text_index=0, start=25, end=37, matched='Jordan Blake', stored='Jordan Blake')],
        ),
        dict(
            uuid=u_asst, name='Helper Bot', labels=['Entity', 'Assistant'],
            mentions=[dict(text_index=0, start=42, end=52, matched='Helper Bot', stored='Helper Bot')],
        ),
    ]
    claims_by_uid = {
        u_nova_match: [dict(record='c-match', logical='log-match', kind='DECISION', statement='Keep Nova Engine lean.', target_node_uuid=u_nova_match, valid_at='2026-12-01T00:00:00Z', evidence=[], relations=[])],
        u_nova_homonym: [dict(record='c-hom', logical='log-hom', kind='DECISION', statement='Bakery hours.', target_node_uuid=u_nova_homonym, valid_at='2026-12-01T00:00:00Z', evidence=[], relations=[])],
        u_person: [dict(record='c-person', logical='log-person', kind='DECISION', statement='Jordan note.', target_node_uuid=u_person, valid_at='2026-12-01T00:00:00Z', evidence=[], relations=[])],
        u_asst: [dict(record='c-asst', logical='log-asst', kind='DECISION', statement='Assistant note.', target_node_uuid=u_asst, valid_at='2026-12-01T00:00:00Z', evidence=[], relations=[])],
    }
    raw_links = [
        # Valid overlapping ambiguous-alias placement -> MUST be kept.
        dict(
            from_node=dict(uuid=u_nova_match, name='Nova Engine', labels=['Entity', 'Software']),
            to_node=dict(uuid=u_proj_engine, name='Engine Platform', labels=['Entity', 'Project']),
            type='PART_OF', edge_uuid=_uid(1521), contract=owner.contract('project'), cited_logical='log-match',
        ),
        # Contextless ambiguous-alias homonym placement -> MUST be excluded.
        dict(
            from_node=dict(uuid=u_nova_homonym, name='Nova Bakery', labels=['Entity', 'Organization']),
            to_node=dict(uuid=u_proj_food, name='Food Chain', labels=['Entity', 'Project']),
            type='PART_OF', edge_uuid=_uid(1522), contract=owner.contract('project'), cited_logical='log-hom',
        ),
        # Person hub-barrier placement -> MUST be excluded.
        dict(
            from_node=dict(uuid=u_person, name='Jordan Blake', labels=['Entity', 'Person']),
            to_node=dict(uuid=u_proj_engine, name='Engine Platform', labels=['Entity', 'Project']),
            type='PART_OF', edge_uuid=_uid(1523), contract=owner.contract('project'), cited_logical='log-person',
        ),
        # Assistant hub-barrier placement -> MUST be excluded.
        dict(
            from_node=dict(uuid=u_asst, name='Helper Bot', labels=['Entity', 'Assistant']),
            to_node=dict(uuid=u_proj_engine, name='Engine Platform', labels=['Entity', 'Project']),
            type='PART_OF', edge_uuid=_uid(1524), contract=owner.contract('project'), cited_logical='log-asst',
        ),
    ]

    async def reader(session, tool, arguments, field):
        if tool == 'resolve_mentions':
            return {'matches': mentions}
        if tool == 'get_node_claims':
            return {'results': [dict(node_uuid=uid, claims=claims_by_uid.get(uid, [])) for uid in arguments['node_uuids']]}
        if tool == 'get_node_links':
            return {'links': raw_links}
        raise AssertionError(tool)

    @asynccontextmanager
    async def transport(*args):
        yield None, None

    state: dict = {}
    with patch('mcp.ClientSession', return_value=AsyncMock()), \
         patch('mcp.client.streamable_http.streamable_http_client', transport), \
         patch.object(hook_retrieve, '_reader_call', reader):
        res = asyncio.run(hook_retrieve.subject_candidates('offline', [prompt_text], progress=state, source_recall=True))

    placements = state['placements_by_node']
    assert u_nova_match in placements
    assert placements[u_nova_match][0]['to_name'] == 'Engine Platform'
    assert u_nova_homonym not in placements
    assert u_person not in placements
    assert u_asst not in placements

    by_rec = {c['record']: c for c in res['claims']}
    assert 'graph_placement' in by_rec['c-match']
    assert 'graph_placement' not in by_rec['c-hom']
    assert 'graph_placement' not in by_rec['c-person']
    assert 'graph_placement' not in by_rec.get('c-asst', {})


def test_personalized_pagerank_seed_weights_bias_dangling_and_validation():
    u_strong = _uid(1601)
    u_weak = _uid(1602)
    u_strong_nbr = _uid(1603)
    u_weak_nbr = _uid(1604)
    u_dangle = _uid(1605)
    edges = [
        dict(source_node_uuid=u_strong, target_node_uuid=u_strong_nbr, trust_tier='governing_record', current=True),
        dict(source_node_uuid=u_weak, target_node_uuid=u_weak_nbr, trust_tier='governing_record', current=True),
    ]
    # Uniform (default) gives symmetric mass to u_strong_nbr and u_weak_nbr.
    uniform = graph_traversal._personalized_pagerank([u_strong, u_weak], edges)
    assert abs(uniform[u_strong_nbr] - uniform[u_weak_nbr]) < 1e-6

    # Weighted teleportation biases both seeds and their neighbors cleanly, including positive dangling restart mass.
    weighted = graph_traversal._personalized_pagerank(
        [u_strong, u_weak, u_dangle],
        edges,
        seed_weights={u_strong: 0.6, u_weak: 0.1, u_dangle: 0.3},
    )
    assert weighted[u_strong] > weighted[u_weak]
    assert weighted[u_strong_nbr] > weighted[u_weak_nbr]
    assert weighted[u_dangle] > 0.0
    assert abs(sum(weighted.values()) - 1.0) < 1e-5
    strong_mass = weighted[u_strong] + weighted[u_strong_nbr]
    weak_mass = weighted[u_weak] + weighted[u_weak_nbr]
    assert abs((strong_mass / weak_mass) - 6.0) < 1e-4

    # All-zero weights fall back cleanly to uniform personalization; duplicate seed IDs are deduplicated
    # and conserve full probability mass 1.0.
    zero_fallback = graph_traversal._personalized_pagerank(
        [u_strong, u_strong, u_weak],
        edges,
        seed_weights={u_strong: 0.0, u_weak: 0.0},
    )
    assert abs(zero_fallback[u_strong_nbr] - zero_fallback[u_weak_nbr]) < 1e-6
    assert abs(sum(zero_fallback.values()) - 1.0) < 1e-5

    # Invalid seed weights fail closed.
    for bad in (-0.5, float('nan'), float('inf'), True, 'high'):
        with pytest.raises(ValueError):
            graph_traversal._personalized_pagerank([u_strong], edges, seed_weights={u_strong: bad})



