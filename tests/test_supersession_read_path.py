"""Tests for V1 read-path supersession: replaces follow, suspends cutoff, chains, cycles, and indexes."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from graphiti_core.driver.driver import GraphProvider
import pytest

from wary.extract import runtime_profile
from wary.graph import backup, records
from wary.intake import owner
from wary.recall import canonical_search, context_assembly, hook_retrieve, hook_select, node_reads, supersession


def _iso_dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def _edge_row(
    *,
    uuid: str,
    logical: str,
    record_id: str,
    fact: str,
    kind: str = 'DECISION',
    valid_at: str = '2026-11-01T12:00:00+00:00',
    invalid_at: str | None = None,
    source_uuid: str = '11111111-1111-5111-8111-111111111111',
    target_uuid: str = '22222222-2222-5222-8222-222222222222',
    relations: list[dict] | None = None,
    compact_relations: bool = False,
    committed: bool = True,
    current: bool = True,
    contract: str | None = None,
    project_names: list[str] | None = None,
    fact_embedding: list[float] | None = None,
    search_score: float = 0.85,
) -> dict:
    rel_text = None
    if relations is not None:
        rel_text = (
            json.dumps(relations, separators=(',', ':'), sort_keys=True)
            if compact_relations
            else json.dumps(relations, ensure_ascii=False)
        )
    attrs = {
        owner.prop('contract'): contract or records.CONTRACT,
        owner.prop('committed'): committed,
        owner.prop('current'): current,
        owner.prop('record_id'): record_id,
        owner.prop('logical_id'): logical,
        owner.prop('actor'): 'Project Owner',
        owner.prop('actor_role'): owner.owner_role(),
        owner.prop('stance'): 'stated',
        owner.prop('source_ref'): 'codex:sess-test',
        owner.prop('evidence'): json.dumps([{'quote': fact, 'role': 'user', 'message': 1, 'match': 'exact'}]),
        owner.prop('adoption'): '[]',
        owner.prop('changes'): '[]',
        owner.prop('relations'): rel_text,
        'project_names': project_names or [],
    }
    return {
        'uuid': uuid,
        'name': kind,
        'group_id': 'wary-dev-test',
        'fact': fact,
        'source_node_uuid': source_uuid,
        'target_node_uuid': target_uuid,
        'episodes': ['ep-1'],
        'created_at': _iso_dt(valid_at),
        'valid_at': _iso_dt(valid_at),
        'invalid_at': _iso_dt(invalid_at) if invalid_at else None,
        'expired_at': None,
        'fact_embedding': fact_embedding if fact_embedding is not None else [1.0, 0.0],
        'attributes': attrs,
        '_search_score': search_score,
    }


def _row_to_edge(row: dict):
    from graphiti_core.edges import get_entity_edge_from_record
    return get_entity_edge_from_record(row, GraphProvider.NEO4J)


class _InMemoryNeo4jDriver:
    """Deterministic fake Neo4j async driver supporting canonical search, side-probe, chain hops, and node reads."""

    provider = GraphProvider.NEO4J
    fulltext_syntax = ''

    def __init__(self, rows: list[dict], nodes: dict[str, dict] | None = None):
        self.rows = list(rows)
        self.nodes = nodes or {
            '22222222-2222-5222-8222-222222222222': {
                'uuid': '22222222-2222-5222-8222-222222222222',
                'name': 'LayoutEngine',
                'labels': ['Entity', 'Project'],
                'aliases': [],
                'scope': 'shared',
            },
            '33333333-3333-5333-8333-333333333333': {
                'uuid': '33333333-3333-5333-8333-333333333333',
                'name': 'GridRenderer',
                'labels': ['Entity', 'Software'],
                'aliases': [],
                'scope': 'shared',
            },
        }
        self.queries: list[tuple[str, dict]] = []

    def _matches_active(self, row: dict, params: dict, *, history: bool, check_scope: bool, check_exclude: bool) -> bool:
        attrs = row['attributes']
        if row['group_id'] != params.get('group'):
            return False
        if attrs.get(owner.prop('committed')) is not True:
            return False
        if attrs.get(owner.prop('contract')) not in (params.get('contracts') or ()):
            return False
        if not history and attrs.get(owner.prop('current')) is not True:
            return False
        kind = params.get('kind')
        if kind is not None and row['name'] != kind:
            return False
        kinds = params.get('kinds')
        if kinds is not None and row['name'] not in kinds:
            return False
        if check_exclude and params.get('exclude_kinds') and row['name'] in params['exclude_kinds']:
            return False
        before = params.get('before')
        before_dt = supersession.parse_instant(before) if before else None
        if before_dt is not None:
            if row['valid_at'] is None or not (row['valid_at'] < before_dt):
                return False
        if not history:
            if row['invalid_at'] is not None:
                if before_dt is None or not (row['invalid_at'] >= before_dt):
                    return False
            if before_dt is None:
                rel = attrs.get(owner.prop('relations')) or ''
                if '"how": "suspended_by"' in rel or '"how":"suspended_by"' in rel:
                    return False
        if check_scope and params.get('project_uuids') is not None:
            pids = set(params.get('project_uuids') or ())
            pnames = {n.casefold() for n in (params.get('project_names') or ())}
            row_pnames = {n.casefold() for n in (attrs.get('project_names') or ())}
            if row['source_node_uuid'] not in pids and row['target_node_uuid'] not in pids and not (row_pnames & pnames):
                return False
        return True

    def _matches_probe(self, row: dict, params: dict) -> bool:
        attrs = row['attributes']
        if row['group_id'] != params.get('group'):
            return False
        if attrs.get(owner.prop('committed')) is not True or attrs.get(owner.prop('current')) is not True:
            return False
        if attrs.get(owner.prop('contract')) not in (params.get('contracts') or ()):
            return False
        if row['invalid_at'] is None:
            return False
        before = params.get('before')
        before_dt = supersession.parse_instant(before) if before else None
        if before_dt is not None:
            if row['valid_at'] is None or not (row['valid_at'] < before_dt):
                return False
            if not (row['invalid_at'] < before_dt):
                return False
        rel = attrs.get(owner.prop('relations')) or ''
        return 'replaced_by' in rel

    def _lexical_hit(self, row: dict, query_text: str) -> bool:
        tokens = [t.strip('"*():').lower() for t in str(query_text).split() if len(t.strip('"*():')) >= 3]
        tokens = [t for t in tokens if t not in ('and', 'or', 'group_id', 'wary-dev-test')]
        hay = f"{row['name']} {row['fact']}".lower()
        return any(tok in hay for tok in tokens)

    def _cosine(self, a: list[float], b: list[float]) -> float:
        dot = sum(x * y for x, y in zip(a, b))
        na = sum(x * x for x in a) ** 0.5
        nb = sum(y * y for y in b) ** 0.5
        return dot / (na * nb) if na and nb else 0.0

    async def execute_query(self, cypher: str, **params):
        self.queries.append((cypher, dict(params)))
        if 'SHOW VECTOR INDEXES' in cypher:
            return ([{'state': 'POPULATING'}], None, None)

        # Node lookup for get_node_claims
        if 'MATCH (n:Entity {group_id: $group}) WHERE n.uuid IN $uuids' in cypher:
            out = [self.nodes[u] for u in params.get('uuids', ()) if u in self.nodes]
            return (out, None, None)

        # Fast indexed pre-check scan for replaced_by edges (canonical_search.follow_superseded_replacements)
        if 'AS _sem_score LIMIT $cap' in cypher:
            vec = params.get('vector')
            out = []
            for row in self.rows:
                if not self._matches_probe(row, params):
                    continue
                sem_score = None
                if vec is not None and row.get('fact_embedding'):
                    sem_score = self._cosine(row['fact_embedding'], vec)
                out.append({
                    'uuid': row['uuid'],
                    'name': row['name'],
                    'fact': row['fact'],
                    'logical': row['attributes'].get(owner.prop('logical_id')),
                    'relations': row['attributes'].get(owner.prop('relations')),
                    '_sem_score': sem_score,
                })
            return (out[: params.get('cap', 257)], None, None)

        # Subset semantic scoring for legacy path when vector was not pre-computed
        if 'WHERE e.uuid IN $uuids AND e.fact_embedding IS NOT NULL' in cypher:
            uuids = set(params.get('uuids') or ())
            vec = params['vector']
            min_score = params.get('min_score', 0.0)
            scored = []
            for row in self.rows:
                if row['uuid'] in uuids and row.get('fact_embedding'):
                    sc = self._cosine(row['fact_embedding'], vec)
                    if sc > min_score:
                        scored.append((sc, {'uuid': row['uuid'], '_sem_score': sc}))
            scored.sort(key=lambda item: -item[0])
            return ([r for _, r in scored[: params.get('limit', 6)]], None, None)

        # Intermediate replacement chain lookup or node_reads replaced-edge probe
        if 'RETURN e.wary_logical_id AS logical, e.wary_relations AS relations' in cypher:
            out = []
            logicals = params.get('logicals')
            subj = params.get('subject_uuid')
            for row in self.rows:
                if not self._matches_probe(row, params):
                    continue
                if logicals is not None and row['attributes'].get(owner.prop('logical_id')) not in logicals:
                    continue
                if subj is not None and row['target_node_uuid'] != subj:
                    continue
                out.append({
                    'logical': row['attributes'].get(owner.prop('logical_id')),
                    'relations': row['attributes'].get(owner.prop('relations')),
                })
            return (out, None, None)

        # Active replacement chain lookup by wary_logical_id IN $logicals
        if 'e.wary_logical_id IN $logicals' in cypher:
            logicals = set(params.get('logicals') or ())
            check_scope = 'project_uuids' in params
            check_exclude = 'exclude_kinds' in params
            out = [
                row for row in self.rows
                if row['attributes'].get(owner.prop('logical_id')) in logicals
                and self._matches_active(row, params, history=False, check_scope=check_scope, check_exclude=check_exclude)
            ]
            return (out, None, None)

        # Incoming node claims query
        if '(subject:Entity {group_id: $group, uuid: $subject_uuid})' in cypher:
            subj = params['subject_uuid']
            history = bool(params.get('history'))
            out = [
                row for row in self.rows
                if row['target_node_uuid'] == subj
                and self._matches_active(row, params, history=history, check_scope=False, check_exclude=False)
            ]
            out.sort(key=lambda r: (r['valid_at'] is None, -(r['valid_at'].timestamp()) if r['valid_at'] else 0.0, r['uuid']))
            return (out, None, None)

        # Lexical fulltext query (primary or superseded side-probe)
        if 'db.index.fulltext.queryRelationships' in cypher:
            is_probe = "CONTAINS 'replaced_by'" in cypher
            history = bool(params.get('history'))
            check_scope = 'project_uuids' in params
            check_exclude = 'exclude_kinds' in params
            out = []
            for row in self.rows:
                ok = (
                    self._matches_probe(row, params)
                    if is_probe
                    else self._matches_active(row, params, history=history, check_scope=check_scope, check_exclude=check_exclude)
                )
                if ok and self._lexical_hit(row, params.get('query', '')):
                    out.append(row)
            return (out[: params.get('limit', 10)], None, None)

        # Semantic exact scan (primary or superseded side-probe)
        if 'vector.similarity.cosine' in cypher:
            is_probe = "CONTAINS 'replaced_by'" in cypher
            history = bool(params.get('history'))
            check_scope = 'project_uuids' in params
            check_exclude = 'exclude_kinds' in params
            vec = params['vector']
            min_score = params.get('min_score', 0.0)
            scored = []
            for row in self.rows:
                ok = (
                    self._matches_probe(row, params)
                    if is_probe
                    else self._matches_active(row, params, history=history, check_scope=check_scope, check_exclude=check_exclude)
                )
                if not ok or not row.get('fact_embedding'):
                    continue
                score = self._cosine(row['fact_embedding'], vec)
                if score > min_score:
                    scored.append((score, dict(row, _search_score=score)))
            scored.sort(key=lambda item: -item[0])
            return ([r for _, r in scored[: params.get('limit', 10)]], None, None)

        return ([], None, None)


class _FixedEmbedder:
    def __init__(self, vec: list[float]):
        self.vec = vec
        self.calls = 0

    async def create(self, text: str) -> list[float]:
        self.calls += 1
        return list(self.vec)


class _KeywordReranker:
    max_passages = None

    async def rank(self, query: str, passages: list[str]) -> list[tuple[str, float]]:
        q_tokens = {tok.lower() for tok in query.split() if len(tok) >= 3}
        scored = []
        for p in passages:
            low = p.lower()
            hits = sum(1 for tok in q_tokens if tok in low)
            scored.append((p, 0.95 if hits else 0.05))
        scored.sort(key=lambda item: -item[1])
        return scored


def test_supersession_pure_helpers_and_historical_boundaries():
    assert supersession.parse_relations(None) == []
    assert supersession.parse_relations('') == []
    assert supersession.parse_relations('{bad json') == []
    assert supersession.parse_relations('{"not": "a list"}') == []

    rels = [
        {'how': 'replaced_by', 'logical': 'L2', 'at': '2026-12-10T10:00:00.123456789Z'},
        {'how': 'replaced_by', 'logical': 'L2', 'at': '2026-12-10T10:00:00Z'},
        {'how': 'suspended_by', 'logical': 'L3', 'at': '2026-12-12T00:00:00+00:00'},
        {'how': 'refined_by', 'logical': 'L4', 'at': '2026-12-01T00:00:00Z'},
    ]
    raw_json = json.dumps(rels)
    assert len(supersession.active_inverse_links(raw_json)) == 3
    assert supersession.replacement_logicals(raw_json) == ['L2']
    assert supersession.is_actively_superseded(raw_json) is True

    # Before replacement: still active (PRINCIPLES #9 historical replay)
    assert supersession.active_inverse_links(raw_json, before='2026-12-09') == []
    assert supersession.is_actively_superseded(raw_json, before='2026-12-09') is False
    assert supersession.replacement_logicals(raw_json, before='2026-12-09') == []

    # Exactly at replacement instant: not yet < before
    assert supersession.is_actively_superseded(raw_json, before='2026-12-10T10:00:00Z') is False

    # Between replacement and suspension
    assert supersession.replacement_logicals(raw_json, before='2026-12-11T00:00:00Z') == ['L2']
    assert supersession.is_actively_superseded(raw_json, before='2026-12-11T00:00:00Z', include_suspended=False) is True

    # Suspended only
    susp = [{'how': 'suspended_by', 'logical': 'L-pause', 'at': '2026-12-12T00:00:00+00:00'}]
    assert supersession.is_actively_superseded(susp, include_suspended=True) is True
    assert supersession.is_actively_superseded(susp, include_suspended=False) is False
    assert supersession.is_actively_superseded(susp, before='2026-12-11T00:00:00+00:00') is False
    assert supersession.is_actively_superseded(susp, before='2026-12-13T00:00:00+00:00') is True


def test_replaces_follow_surfaces_active_replacement_with_rerank_suffix(monkeypatch):
    monkeypatch.setenv('WARY_CLAIM_SEARCH', 'canonical')
    old_row = _edge_row(
        uuid='e-old',
        logical='L-old',
        record_id='h1:r1:K1',
        fact='Use vintage phosphor layout for comic panels.',
        valid_at='2026-11-01T10:00:00+00:00',
        invalid_at='2026-12-05T10:00:00+00:00',
        relations=[{
            'how': 'replaced_by',
            'logical': 'L-new',
            'record': 'h2:r2:K1',
            'at': '2026-12-05T10:00:00+00:00',
            'statement': 'Switch to crisp monochrome vector layout for panels.',
        }],
        fact_embedding=[1.0, 0.0],
    )
    new_row = _edge_row(
        uuid='e-new',
        logical='L-new',
        record_id='h2:r2:K1',
        fact='Switch to crisp monochrome vector layout for panels.',
        valid_at='2026-12-05T10:00:00+00:00',
        invalid_at=None,
        relations=[{
            'how': 'replaces',
            'logical': 'L-old',
            'record': 'h1:r1:K1',
            'statement': 'Use vintage phosphor layout for comic panels.',
        }],
        fact_embedding=[0.0, 1.0],
    )
    driver = _InMemoryNeo4jDriver([old_row, new_row])
    embedder = _FixedEmbedder([1.0, 0.0])  # matches old_row, orthogonal to new_row
    client = SimpleNamespace(driver=driver, embedder=embedder, cross_encoder=_KeywordReranker())
    trace = {}

    out = asyncio.run(records.read_claims(client, 'wary-dev-test', 'vintage phosphor', limit=5, trace=trace))

    assert [c['logical'] for c in out] == ['L-new']
    assert out[0]['superseded_match'] is True
    assert out[0]['rerank_score'] == pytest.approx(0.95)
    assert trace['superseded_follow']['mode'] == 'indexed_subset'
    assert trace['superseded_follow']['injected_uuids'] == ['e-new']
    assert embedder.calls == 1  # query embedding reused by semantic side-probe
    # Zero second global Lucene fulltext drain on <= 256 replaced edges
    ft_queries = [q for q, _ in driver.queries if 'db.index.fulltext.queryRelationships' in q]
    assert len(ft_queries) == 1

    # rerank_passage appends compact replaces suffix on active replacement
    passage = records.rerank_passage(_row_to_edge(new_row))
    assert 'replaces: Use vintage phosphor layout for comic panels.' in passage
    assert context_assembly.scoring_passage(records.claim(_row_to_edge(new_row))) == passage


def test_zero_replaced_edges_skips_fulltext_drain_and_part_of_only_node_claims_skips_probe(monkeypatch):
    monkeypatch.setenv('WARY_CLAIM_SEARCH', 'canonical')
    active_row = _edge_row(
        uuid='e-active-only', logical='L-only', record_id='h1:r1:K1',
        fact='Keep nightly batch window quiet.',
        valid_at='2026-11-01T10:00:00+00:00', invalid_at=None,
        relations=[], fact_embedding=[1.0, 0.0],
    )
    driver = _InMemoryNeo4jDriver([active_row])
    client = SimpleNamespace(driver=driver, embedder=_FixedEmbedder([1.0, 0.0]), cross_encoder=_KeywordReranker())
    trace = {}
    out = asyncio.run(records.read_claims(client, 'wary-dev-test', 'nightly batch', limit=5, trace=trace))
    assert [c['logical'] for c in out] == ['L-only']
    assert trace['superseded_follow']['mode'] == 'empty'
    assert trace['superseded_follow']['scanned'] == 0
    assert len([q for q, _ in driver.queries if 'db.index.fulltext.queryRelationships' in q]) == 1

    # node_reads.get_node_claims(kinds=['PART_OF']) must skip replaced-edge probe when claim_kinds is empty
    subj_uid = '22222222-2222-5222-8222-222222222222'
    driver_po = _InMemoryNeo4jDriver([active_row])
    asyncio.run(node_reads.get_node_claims(driver_po, 'wary-dev-test', [subj_uid], kinds=['PART_OF'], history=False))
    assert not any('RETURN e.wary_logical_id AS logical, e.wary_relations AS relations' in q for q, _ in driver_po.queries)


def test_injected_replacement_survives_rerank_cap_and_unranked_limit_at_scale(monkeypatch):
    """30 primary hits + 1 injected replacement must survive selected[:cap] (cap=10) and edges[:limit] (limit=10)."""
    monkeypatch.setenv('WARY_CLAIM_SEARCH', 'canonical')
    primary_rows = [
        _edge_row(
            uuid=f'e-prim-{i:02d}',
            logical=f'L-prim-{i:02d}',
            record_id=f'h:r:P{i:02d}',
            fact=f'Primary panel note {i} discussing general comic layout framing.',
            valid_at=f'2026-11-{(i % 28) + 1:02d}T10:00:00+00:00',
            invalid_at=None,
            fact_embedding=[0.95, 0.05],
            search_score=0.90 - i * 0.005,
        )
        for i in range(1, 31)
    ]
    old_row = _edge_row(
        uuid='e-old-scale',
        logical='L-old-scale',
        record_id='h:r:OLD',
        fact='Use vintage phosphor palette for comic layout framing.',
        valid_at='2026-10-01T10:00:00+00:00',
        invalid_at='2026-12-05T10:00:00+00:00',
        relations=[{'how': 'replaced_by', 'logical': 'L-new-scale', 'at': '2026-12-05T10:00:00+00:00'}],
        fact_embedding=[1.0, 0.0],
    )
    new_row = _edge_row(
        uuid='e-new-scale',
        logical='L-new-scale',
        record_id='h:r:NEW',
        fact='Switch to monochrome slate palette.',
        valid_at='2026-12-05T10:00:00+00:00',
        invalid_at=None,
        relations=[{'how': 'replaces', 'logical': 'L-old-scale', 'statement': 'Use vintage phosphor palette for comic layout framing.'}],
        fact_embedding=[0.0, 1.0],
    )
    rows = [*primary_rows, old_row, new_row]

    # 1. Capped reranker (max_passages=10) scores injected replacement and promotes it to rank 0
    class _CappedReranker:
        max_passages = 10

        def __init__(self):
            self.seen_batches: list[list[str]] = []

        async def rank(self, query: str, passages: list[str]) -> list[tuple[str, float]]:
            self.seen_batches.append(list(passages))
            scored = [(p, 0.99 if 'vintage phosphor' in p.lower() else 0.25) for p in passages]
            scored.sort(key=lambda item: -item[1])
            return scored

    ce_capped = _CappedReranker()
    client_capped = SimpleNamespace(
        driver=_InMemoryNeo4jDriver(rows), embedder=_FixedEmbedder([1.0, 0.0]), cross_encoder=ce_capped,
    )
    out_reranked = asyncio.run(records.read_claims(
        client_capped, 'wary-dev-test', 'vintage phosphor comic layout', limit=10, rerank=True,
    ))
    assert len(ce_capped.seen_batches[0]) == 10
    assert any('vintage phosphor' in p.lower() for p in ce_capped.seen_batches[0])
    assert out_reranked[0]['logical'] == 'L-new-scale'
    assert out_reranked[0]['superseded_match'] is True

    # 2. Unranked (rerank=False) with limit=10 still retains injected replacement inside edges[:10]
    client_unranked = SimpleNamespace(
        driver=_InMemoryNeo4jDriver(rows), embedder=_FixedEmbedder([1.0, 0.0]), cross_encoder=None,
    )
    out_unranked = asyncio.run(records.read_claims(
        client_unranked, 'wary-dev-test', 'vintage phosphor comic layout', limit=10, rerank=False,
    ))
    assert len(out_unranked) == 10
    assert any(c['logical'] == 'L-new-scale' and c.get('superseded_match') is True for c in out_unranked)

    # 3. Disabled classifier (max_passages=0 -> ranked=[]) with limit=10 still retains injected replacement
    class _DisabledReranker:
        max_passages = 0

        async def rank(self, query: str, passages: list[str]):
            return []

    client_disabled = SimpleNamespace(
        driver=_InMemoryNeo4jDriver(rows), embedder=_FixedEmbedder([1.0, 0.0]), cross_encoder=_DisabledReranker(),
    )
    out_disabled = asyncio.run(records.read_claims(
        client_disabled, 'wary-dev-test', 'vintage phosphor comic layout', limit=10, rerank=True,
    ))
    assert len(out_disabled) == 10
    assert any(c['logical'] == 'L-new-scale' and c.get('superseded_match') is True for c in out_disabled)


def test_replaces_follow_historical_replay_and_history_true(monkeypatch):
    monkeypatch.setenv('WARY_CLAIM_SEARCH', 'canonical')
    old_row = _edge_row(
        uuid='e-old',
        logical='L-old',
        record_id='h1:r1:K1',
        fact='Use vintage phosphor layout for comic panels.',
        valid_at='2026-11-01T10:00:00+00:00',
        invalid_at='2026-12-05T10:00:00+00:00',
        relations=[{'how': 'replaced_by', 'logical': 'L-new', 'at': '2026-12-05T10:00:00+00:00'}],
        fact_embedding=[1.0, 0.0],
    )
    new_row = _edge_row(
        uuid='e-new',
        logical='L-new',
        record_id='h2:r2:K1',
        fact='Switch to crisp monochrome vector layout for comic panels.',
        valid_at='2026-12-05T10:00:00+00:00',
        invalid_at=None,
        relations=[{'how': 'replaces', 'logical': 'L-old', 'statement': 'Use vintage phosphor layout for comic panels.'}],
        fact_embedding=[1.0, 0.0],
    )
    driver = _InMemoryNeo4jDriver([old_row, new_row])
    client = SimpleNamespace(driver=driver, embedder=_FixedEmbedder([1.0, 0.0]), cross_encoder=_KeywordReranker())

    # before < invalid_at: historical replay returns old record and NOT the future replacement
    before_out = asyncio.run(records.read_claims(
        client, 'wary-dev-test', 'comic panels', limit=5, history=False, before='2026-12-01T00:00:00+00:00',
    ))
    assert [c['logical'] for c in before_out] == ['L-old']
    assert 'superseded_match' not in before_out[0]

    # history=True returns both old and new records
    hist_out = asyncio.run(records.read_claims(
        client, 'wary-dev-test', 'comic panels', limit=5, history=True,
    ))
    assert {c['logical'] for c in hist_out} == {'L-old', 'L-new'}


def test_replaces_follow_respects_scope_and_exclude_kinds_and_never_duplicates(monkeypatch):
    monkeypatch.setenv('WARY_CLAIM_SEARCH', 'canonical')
    old_row = _edge_row(
        uuid='e-old',
        logical='L-old',
        record_id='h1:r1:K1',
        fact='Use legacy queue runner.',
        valid_at='2026-11-01T10:00:00+00:00',
        invalid_at='2026-12-05T10:00:00+00:00',
        relations=[{'how': 'replaced_by', 'logical': 'L-new', 'at': '2026-12-05T10:00:00+00:00'}],
        project_names=['Alpha'],
        fact_embedding=[1.0, 0.0],
    )
    out_of_scope_new = _edge_row(
        uuid='e-new-oos',
        logical='L-new',
        record_id='h2:r2:K1',
        kind='STATUS',
        fact='Retired legacy queue runner completely.',
        valid_at='2026-12-05T10:00:00+00:00',
        invalid_at=None,
        relations=[{'how': 'replaces', 'logical': 'L-old', 'statement': 'Use legacy queue runner.'}],
        project_names=['Beta'],
        target_uuid='33333333-3333-5333-8333-333333333333',
        fact_embedding=[0.0, 1.0],
    )
    driver = _InMemoryNeo4jDriver([old_row, out_of_scope_new])
    client = SimpleNamespace(driver=driver, embedder=_FixedEmbedder([1.0, 0.0]), cross_encoder=_KeywordReranker())

    # Excluded kind ('STATUS') must never leak via replacement follow
    excluded_out = asyncio.run(records.read_claims(
        client, 'wary-dev-test', 'legacy queue', limit=5, exclude_kinds=['STATUS'],
    ))
    assert excluded_out == []

    # Scope gate must reject replacement outside scope
    edges = asyncio.run(canonical_search.search_edges(
        client, 'wary-dev-test', 'legacy queue', 10, records.SERVED, None, {},
        scope={'ids': ['22222222-2222-5222-8222-222222222222'], 'names': ['Alpha']},
    ))
    assert edges == []

    # Already-present logical ID must never be duplicated
    direct_new = dict(out_of_scope_new, name='DECISION', fact_embedding=[1.0, 0.0])
    driver_dup = _InMemoryNeo4jDriver([old_row, direct_new])
    client_dup = SimpleNamespace(driver=driver_dup, embedder=_FixedEmbedder([1.0, 0.0]), cross_encoder=_KeywordReranker())
    dup_out = asyncio.run(records.read_claims(client_dup, 'wary-dev-test', 'legacy queue', limit=5))
    assert [c['logical'] for c in dup_out] == ['L-new']
    assert 'superseded_match' not in dup_out[0]


def test_suspends_suppressed_on_current_and_visible_historically_across_all_surfaces(monkeypatch):
    monkeypatch.setenv('WARY_CLAIM_SEARCH', 'canonical')
    # Verify Cypher clauses handle both compact and spaced JSON forms
    assert '"how": "suspended_by"' in canonical_search.CURRENT
    assert '"how":"suspended_by"' in canonical_search.CURRENT
    assert '"how": "suspended_by"' in canonical_search.eligibility(history=False)

    subj_uid = '22222222-2222-5222-8222-222222222222'
    suspended_row = _edge_row(
        uuid='e-susp',
        logical='L-susp',
        record_id='h1:r1:K1',
        fact='Pause automated rollout on staging.',
        valid_at='2026-11-01T10:00:00+00:00',
        invalid_at=None,  # projector.py leaves invalid_at NULL for suspends!
        relations=[{'how': 'suspended_by', 'logical': 'L-resume', 'at': '2026-12-10T00:00:00+00:00'}],
        compact_relations=True,
        target_uuid=subj_uid,
        fact_embedding=[1.0, 0.0],
    )
    driver = _InMemoryNeo4jDriver([suspended_row])
    client = SimpleNamespace(driver=driver, embedder=_FixedEmbedder([1.0, 0.0]), cross_encoder=_KeywordReranker())

    # 1. canonical_search / records.read_claims
    assert asyncio.run(records.read_claims(client, 'wary-dev-test', 'automated rollout', history=False)) == []
    assert asyncio.run(records.read_claims(
        client, 'wary-dev-test', 'automated rollout', history=False, before='2026-12-15T00:00:00+00:00',
    )) == []
    before_claims = asyncio.run(records.read_claims(
        client, 'wary-dev-test', 'automated rollout', history=False, before='2026-12-05T00:00:00+00:00',
    ))
    assert [c['logical'] for c in before_claims] == ['L-susp']
    hist_claims = asyncio.run(records.read_claims(client, 'wary-dev-test', 'automated rollout', history=True))
    assert [c['logical'] for c in hist_claims] == ['L-susp']

    # 2. node_reads.get_node_claims
    nc_now = asyncio.run(node_reads.get_node_claims(driver, 'wary-dev-test', [subj_uid], history=False))
    assert nc_now['results'][0]['claims'] == []
    assert nc_now['results'][0]['eligible_leaf_count'] == 0

    nc_after = asyncio.run(node_reads.get_node_claims(
        driver, 'wary-dev-test', [subj_uid], history=False, before='2026-12-15T00:00:00+00:00',
    ))
    assert nc_after['results'][0]['claims'] == []

    nc_before = asyncio.run(node_reads.get_node_claims(
        driver, 'wary-dev-test', [subj_uid], history=False, before='2026-12-05T00:00:00+00:00',
    ))
    assert [c['logical'] for c in nc_before['results'][0]['claims']] == ['L-susp']

    nc_hist = asyncio.run(node_reads.get_node_claims(driver, 'wary-dev-test', [subj_uid], history=True))
    assert [c['logical'] for c in nc_hist['results'][0]['claims']] == ['L-susp']

    # 3. hook_select.ambient_pool defense-in-depth
    susp_claim = dict(records.claim(_row_to_edge(suspended_row)), rerank_score=0.9)
    repl_claim = dict(
        susp_claim,
        record='h1:r1:K2',
        logical='L-repl-old',
        statement='Deprecated staging cadence policy.',
        relations=[{'how': 'replaced_by', 'logical': 'L-new', 'at': '2026-12-10T00:00:00+00:00'}],
    )
    active_claim = dict(
        susp_claim,
        record='h1:r1:K3',
        logical='L-ok',
        statement='Keep canary checks enabled on staging.',
        relations=[],
    )

    def _run_pool(*, before=None, history=False):
        found = {'searches': [{'query': 'rollout', 'claims': [susp_claim, repl_claim, active_claim]}], 'recent': []}
        return hook_select.ambient_pool(found, [], frozenset(), None, '', 10, [], before=before, history=history)

    kept_now, dropped_now, _ = _run_pool(before=None, history=False)
    assert [c['logical'] for c in kept_now] == ['L-ok']
    assert {d['record'] for d in dropped_now if d['reason'] == 'superseded or suspended record'} == {'h1:r1:K1', 'h1:r1:K2'}

    kept_after, _, _ = _run_pool(before='2026-12-15T00:00:00+00:00', history=False)
    assert [c['logical'] for c in kept_after] == ['L-ok']

    kept_before, _, _ = _run_pool(before='2026-12-05T00:00:00+00:00', history=False)
    assert {c['logical'] for c in kept_before} == {'L-susp', 'L-repl-old', 'L-ok'}

    kept_hist, _, _ = _run_pool(before=None, history=True)
    assert {c['logical'] for c in kept_hist} == {'L-susp', 'L-repl-old', 'L-ok'}


def test_chained_replacement_and_cycle_guard_terminate_cleanly(monkeypatch):
    monkeypatch.setenv('WARY_CLAIM_SEARCH', 'canonical')
    # Chain A -> B -> C (2 hops)
    row_a = _edge_row(
        uuid='e-a', logical='L-A', record_id='h:r:A', fact='Policy alpha v1 original wording.',
        valid_at='2026-10-01T00:00:00+00:00', invalid_at='2026-11-01T00:00:00+00:00',
        relations=[{'how': 'replaced_by', 'logical': 'L-B', 'at': '2026-11-01T00:00:00+00:00'}],
        fact_embedding=[1.0, 0.0],
    )
    row_b = _edge_row(
        uuid='e-b', logical='L-B', record_id='h:r:B', fact='Policy beta v2 interim.',
        valid_at='2026-11-01T00:00:00+00:00', invalid_at='2026-12-01T00:00:00+00:00',
        relations=[{'how': 'replaced_by', 'logical': 'L-C', 'at': '2026-12-01T00:00:00+00:00'}],
        fact_embedding=[0.0, 1.0],
    )
    row_c = _edge_row(
        uuid='e-c', logical='L-C', record_id='h:r:C', fact='Policy gamma v3 final active.',
        valid_at='2026-12-01T00:00:00+00:00', invalid_at=None,
        relations=[{'how': 'replaces', 'logical': 'L-B', 'statement': 'Policy beta v2 interim.'}],
        fact_embedding=[0.0, 1.0],
    )
    driver_chain = _InMemoryNeo4jDriver([row_a, row_b, row_c])
    client_chain = SimpleNamespace(driver=driver_chain, embedder=_FixedEmbedder([1.0, 0.0]), cross_encoder=_KeywordReranker())
    trace_chain = {}
    out_chain = asyncio.run(records.read_claims(client_chain, 'wary-dev-test', 'alpha original', limit=5, trace=trace_chain))
    assert [c['logical'] for c in out_chain] == ['L-C']
    assert out_chain[0]['superseded_match'] is True
    assert trace_chain['superseded_follow']['hops'] == 2

    # Cycle A -> B -> A must terminate cleanly without infinite loop
    cyc_a = _edge_row(
        uuid='e-ca', logical='L-CYC-A', record_id='h:r:CA', fact='Loopback anchor alpha.',
        valid_at='2026-10-01T00:00:00+00:00', invalid_at='2026-11-01T00:00:00+00:00',
        relations=[{'how': 'replaced_by', 'logical': 'L-CYC-B', 'at': '2026-11-01T00:00:00+00:00'}],
        fact_embedding=[1.0, 0.0],
    )
    cyc_b = _edge_row(
        uuid='e-cb', logical='L-CYC-B', record_id='h:r:CB', fact='Second bounce beta.',
        valid_at='2026-11-01T00:00:00+00:00', invalid_at='2026-12-01T00:00:00+00:00',
        relations=[{'how': 'replaced_by', 'logical': 'L-CYC-A', 'at': '2026-12-01T00:00:00+00:00'}],
        fact_embedding=[0.0, 1.0],
    )
    driver_cyc = _InMemoryNeo4jDriver([cyc_a, cyc_b])
    client_cyc = SimpleNamespace(driver=driver_cyc, embedder=_FixedEmbedder([1.0, 0.0]), cross_encoder=_KeywordReranker())
    trace_cyc = {}
    out_cyc = asyncio.run(records.read_claims(client_cyc, 'wary-dev-test', 'Loopback anchor', limit=5, trace=trace_cyc))
    assert out_cyc == []
    assert trace_cyc['superseded_follow']['hops'] == 1
    assert trace_cyc['superseded_follow']['resolved_count'] == 0

    # 3-hop chain A -> B -> C -> D resolves D; 4-hop chain A -> B -> C -> D -> E stops at 3 hops
    r1 = _edge_row(uuid='e-1', logical='L-1', record_id='h:r:1', fact='Hop chain genesis token.',
                   valid_at='2026-09-01T00:00:00+00:00', invalid_at='2026-10-01T00:00:00+00:00',
                   relations=[{'how': 'replaced_by', 'logical': 'L-2', 'at': '2026-10-01T00:00:00+00:00'}],
                   fact_embedding=[1.0, 0.0])
    r2 = _edge_row(uuid='e-2', logical='L-2', record_id='h:r:2', fact='Hop 1.',
                   valid_at='2026-10-01T00:00:00+00:00', invalid_at='2026-11-01T00:00:00+00:00',
                   relations=[{'how': 'replaced_by', 'logical': 'L-3', 'at': '2026-11-01T00:00:00+00:00'}],
                   fact_embedding=[0.0, 1.0])
    r3 = _edge_row(uuid='e-3', logical='L-3', record_id='h:r:3', fact='Hop 2.',
                   valid_at='2026-11-01T00:00:00+00:00', invalid_at='2026-12-01T00:00:00+00:00',
                   relations=[{'how': 'replaced_by', 'logical': 'L-4', 'at': '2026-12-01T00:00:00+00:00'}],
                   fact_embedding=[0.0, 1.0])
    r4_active = _edge_row(uuid='e-4', logical='L-4', record_id='h:r:4', fact='Hop 3 terminal active.',
                          valid_at='2026-12-01T00:00:00+00:00', invalid_at=None,
                          relations=[{'how': 'replaces', 'logical': 'L-3', 'statement': 'Hop 2.'}],
                          fact_embedding=[0.0, 1.0])
    c3 = SimpleNamespace(driver=_InMemoryNeo4jDriver([r1, r2, r3, r4_active]),
                         embedder=_FixedEmbedder([1.0, 0.0]), cross_encoder=_KeywordReranker())
    t3 = {}
    out3 = asyncio.run(records.read_claims(c3, 'wary-dev-test', 'genesis token', limit=5, trace=t3))
    assert [c['logical'] for c in out3] == ['L-4']
    assert t3['superseded_follow']['hops'] == 3

    r4_replaced = _edge_row(uuid='e-4', logical='L-4', record_id='h:r:4', fact='Hop 3 replaced.',
                            valid_at='2026-12-01T00:00:00+00:00', invalid_at='2026-12-10T00:00:00+00:00',
                            relations=[{'how': 'replaced_by', 'logical': 'L-5', 'at': '2026-12-10T00:00:00+00:00'}],
                            fact_embedding=[0.0, 1.0])
    r5_active = _edge_row(uuid='e-5', logical='L-5', record_id='h:r:5', fact='Hop 4 beyond cap.',
                          valid_at='2026-12-10T00:00:00+00:00', invalid_at=None,
                          fact_embedding=[0.0, 1.0])
    c4 = SimpleNamespace(driver=_InMemoryNeo4jDriver([r1, r2, r3, r4_replaced, r5_active]),
                         embedder=_FixedEmbedder([1.0, 0.0]), cross_encoder=_KeywordReranker())
    t4 = {}
    out4 = asyncio.run(records.read_claims(c4, 'wary-dev-test', 'genesis token', limit=5, trace=t4))
    assert out4 == []
    assert t4['superseded_follow']['hops'] == 3


def test_read_claims_legacy_strategy_and_grouped_assertions_preserve_superseded_match(monkeypatch):
    monkeypatch.setenv('WARY_CLAIM_SEARCH', 'legacy')
    old_row = _edge_row(
        uuid='e-old', logical='L-old', record_id='h1:r1:K1',
        fact='Use amber lamp banner.',
        valid_at='2026-11-01T10:00:00+00:00', invalid_at='2026-12-05T10:00:00+00:00',
        relations=[{'how': 'replaced_by', 'logical': 'L-new', 'at': '2026-12-05T10:00:00+00:00'}],
        fact_embedding=[1.0, 0.0],
    )
    new_row = _edge_row(
        uuid='e-new', logical='L-new', record_id='h2:r2:K1',
        fact='Use navy heraldic seal.',
        valid_at='2026-12-05T10:00:00+00:00', invalid_at=None,
        relations=[{'how': 'replaces', 'logical': 'L-old', 'statement': 'Use amber lamp banner.'}],
        fact_embedding=[0.0, 1.0],
    )
    driver = _InMemoryNeo4jDriver([old_row, new_row])
    client = SimpleNamespace(driver=driver, embedder=_FixedEmbedder([1.0, 0.0]), cross_encoder=_KeywordReranker())

    async def fake_legacy(*args, **kwargs):
        return []

    with patch.object(records, '_legacy_search_edges', side_effect=fake_legacy):
        out_legacy = asyncio.run(records.read_claims(client, 'wary-dev-test', 'amber lamp', limit=5))
    assert [c['logical'] for c in out_legacy] == ['L-new']
    assert out_legacy[0]['superseded_match'] is True

    # Grouped assertion hydration must stay consistent with superseded_match=True (no AssertionCorrespondenceError)
    monkeypatch.setenv('WARY_CLAIM_SEARCH', 'canonical')
    grouped = asyncio.run(records.read_claims(
        client, 'wary-dev-test', 'amber lamp', limit=5, group_assertions=True,
    ))
    assert len(grouped['assertions']) == 1
    leaf = grouped['assertions'][0]['source_families'][0]['revisions'][0]
    assert leaf['logical'] == 'L-new'
    assert leaf['superseded_match'] is True


def test_rerank_passage_zero_drift_on_unlinked_records():
    base_row = _edge_row(
        uuid='e-plain', logical='L-plain', record_id='h:r:P',
        fact='Keep build artifacts inside the worktree.',
        relations=None,
    )
    empty_row = _edge_row(
        uuid='e-empty', logical='L-empty', record_id='h:r:E',
        fact='Keep build artifacts inside the worktree.',
        relations=[],
    )
    inverse_only_row = _edge_row(
        uuid='e-inv', logical='L-inv', record_id='h:r:I',
        fact='Keep build artifacts inside the worktree.',
        relations=[{'how': 'replaced_by', 'logical': 'L-next', 'statement': 'Something newer'}],
    )
    expected = f'DECISION by {owner.display_name_for_role(owner.owner_role())}, stated: Keep build artifacts inside the worktree.'
    assert records.rerank_passage(_row_to_edge(base_row)) == expected
    assert records.rerank_passage(_row_to_edge(empty_row)) == expected
    assert records.rerank_passage(_row_to_edge(inverse_only_row)) == expected

    refines_row = _edge_row(
        uuid='e-ref', logical='L-ref', record_id='h:r:R',
        fact='Keep build artifacts inside the worktree, except logs.',
        relations=[{'how': 'refines', 'logical': 'L-plain', 'statement': 'Keep build artifacts inside the worktree.'}],
    )
    assert records.rerank_passage(_row_to_edge(refines_row)) == (
        f'{expected.replace("worktree.", "worktree, except logs.")} '
        '| replaces: Keep build artifacts inside the worktree.'
    )


def test_get_node_claims_follows_cross_subject_active_replacement():
    old_subj = '22222222-2222-5222-8222-222222222222'
    new_subj = '33333333-3333-5333-8333-333333333333'
    old_row = _edge_row(
        uuid='e-old-s1', logical='L-s1', record_id='h:r:S1',
        fact='Use LayoutEngine v1.',
        valid_at='2026-11-01T00:00:00+00:00',
        invalid_at='2026-12-05T00:00:00+00:00',
        target_uuid=old_subj,
        relations=[{'how': 'replaced_by', 'logical': 'L-s2', 'at': '2026-12-05T00:00:00+00:00'}],
    )
    new_row = _edge_row(
        uuid='e-new-s2', logical='L-s2', record_id='h:r:S2',
        fact='Migrate rendering to GridRenderer.',
        valid_at='2026-12-05T00:00:00+00:00',
        invalid_at=None,
        target_uuid=new_subj,
        relations=[{'how': 'replaces', 'logical': 'L-s1', 'statement': 'Use LayoutEngine v1.'}],
    )
    driver = _InMemoryNeo4jDriver([old_row, new_row])

    now = asyncio.run(node_reads.get_node_claims(driver, 'wary-dev-test', [old_subj], history=False))
    claims_now = now['results'][0]['claims']
    assert [c['logical'] for c in claims_now] == ['L-s2']
    assert claims_now[0]['superseded_match'] is True
    assert claims_now[0]['target_node_uuid'] == new_subj

    # Historical cutoff before replacement returns L-s1 on old_subj and NOT future L-s2
    hist = asyncio.run(node_reads.get_node_claims(
        driver, 'wary-dev-test', [old_subj], history=False, before='2026-12-01T00:00:00+00:00',
    ))
    assert [c['logical'] for c in hist['results'][0]['claims']] == ['L-s1']


def test_node_hop_filters_suspended_claims_with_real_projector_relation_shape():
    assert hook_retrieve.NODE_HOP is True
    assert not hasattr(supersession, 'forward_target_subjects')
    # Real projector.py link shape: {record, logical, how, statement, why, effect_id} (no synthetic subject keys)
    direct_hit = {
        'record': 'h:r:new',
        'logical': 'L-new',
        'uuid': 'e-new',
        'kind': 'DECISION',
        'statement': 'Use GridRenderer for export layout.',
        'source_node_uuid': 'actor-1',
        'target_node_uuid': 'subj-new',
        'valid_at': '2026-12-05T00:00:00+00:00',
        'relations': [{
            'record': 'h:r:old',
            'logical': 'L-old',
            'how': 'replaces',
            'statement': 'Use LayoutEngine for export layout.',
            'why': 'Migrated renderer.',
            'effect_id': 'eff-123',
        }],
    }
    seen_subjects: list[list[str]] = []

    async def fake_fetch(url, subjects, *, before=None, context_tokens=frozenset(), include_neighbors=True):
        seen_subjects.append(list(subjects))
        return {
            'results': [
                {
                    'node_uuid': 'subj-new',
                    'node': {'name': 'GridRenderer', 'labels': ['Entity', 'Software']},
                    'available': True,
                    'eligible_leaf_count': 2,
                    'truncated': False,
                    'claims': [
                        {
                            'record': 'h:r:new-active',
                            'logical': 'L-new-active',
                            'uuid': 'e-new-active',
                            'kind': 'REQUIREMENT',
                            'statement': 'Keep GridRenderer DPI at 300 for export layout.',
                            'valid_at': '2026-12-01T00:00:00+00:00',
                            'relations': [],
                        },
                        {
                            'record': 'h:r:new-susp',
                            'logical': 'L-new-susp',
                            'uuid': 'e-new-susp',
                            'kind': 'DECISION',
                            'statement': 'Suspended layout rule.',
                            'valid_at': '2026-11-15T00:00:00+00:00',
                            'relations': [{'how': 'suspended_by', 'logical': 'L-x', 'at': '2026-12-02T00:00:00+00:00'}],
                        },
                    ],
                },
            ],
            'neighbor_links': {},
            'expanded_neighbors': [],
            'link_error': None,
        }

    verdict = {'kept': [direct_hit], 'tier': {'h:r:new': 'direct'}}
    with patch.object(hook_retrieve, '_node_hop_fetch', side_effect=fake_fetch):
        res = hook_retrieve.node_hop('http://offline', 'export layout dpi', '', verdict, [direct_hit], frozenset(), 10.0)

    assert seen_subjects == [['subj-new']]
    assert res['status'] == 'candidates_ready'
    assert [c['record'] for c in res['candidates']] == ['h:r:new-active']


def test_backup_and_runtime_profile_create_rel_wary_logical_id_index():
    executed: list[str] = []

    class _FakeResult:
        def consume(self):
            return None

    class _FakeSession:
        def run(self, cypher, **kwargs):
            executed.append(cypher)
            return _FakeResult()

    backup.ensure_indexes(_FakeSession())
    assert any(
        'CREATE INDEX rel_wary_logical_id IF NOT EXISTS FOR ()-[r:RELATES_TO]-() ON (r.wary_logical_id)' in q
        for q in executed
    )

    async_executed: list[str] = []

    class _FakeAsyncDriver:
        async def execute_query(self, cypher, **kwargs):
            async_executed.append(cypher)
            return ([], None, None)

    asyncio.run(runtime_profile._ensure_wary_indexes(_FakeAsyncDriver()))
    assert 'CREATE INDEX rel_wary_logical_id IF NOT EXISTS FOR ()-[r:RELATES_TO]-() ON (r.wary_logical_id)' in async_executed
    assert set(backup.WARY_RANGE_INDEXES).issubset(async_executed)
