"""Offline unit tests for URL preservation and rollback during guarded node merges in wary/graph/fold.py."""
from __future__ import annotations

from argparse import Namespace
from contextlib import contextmanager
import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from wary.graph import backup, concept_correspondence as cc, fold, repair_common as rc
from wary.intake import owner

GROUP = 'test-url-fold-group'
SURV_UUID = '11111111-1111-4111-8111-111111111111'
RET1_UUID = '22222222-2222-4222-8222-222222222222'
RET2_UUID = '33333333-3333-4333-8333-333333333333'

SOURCE_REF = 'chat:url-fold-fixture'
MSG_ID = 'msg-001'
MSG_TEXT = 'Router Alpha and Router Alpha Docs refer to the same product hardware.'
SOURCES = {
    SOURCE_REF: [
        {'id': MSG_ID, 'role': 'user', 'text': MSG_TEXT},
    ],
}
EVIDENCE = [{
    'source_ref': SOURCE_REF,
    'native_id': MSG_ID,
    'quote': MSG_TEXT,
    'start': 0,
}]


def _node(uid: str, name: str, *, label: str = 'Device', scope: str = 'project',
          url: str | None = None, url_variants: str | None = None, extra: dict | None = None) -> dict:
    props = {
        'uuid': uid,
        'group_id': GROUP,
        'name': name,
        owner.prop('scope'): scope,
        'created_at': {'$t': 'datetime', 'v': '2026-12-01T00:00:00Z'},
    }
    if url is not None:
        props[owner.prop('url')] = url
    if url_variants is not None:
        props[owner.prop('url_variants')] = url_variants
    if extra:
        props.update(extra)
    return {'uuid': uid, 'labels': sorted(['Entity', label]), 'props': props}


def _snapshot(node: dict) -> dict:
    return {
        'uuid': node['uuid'],
        'labels': list(node['labels']),
        'properties': {k: v for k, v in node['props'].items() if not k.endswith('_embedding')},
    }


def _make_plan_for_nodes(nodes: list[dict], survivor_uuid: str, retire_uuids: list[str],
                         *, read_order: list[str] | None = None):
    by_uuid = {n['uuid']: copy.deepcopy(n) for n in nodes}
    manifest = cc.make_manifest(GROUP, [_snapshot(n) for n in nodes], SOURCES, [])
    decisions = [
        cc.prepare_decision(
            manifest,
            SOURCES,
            subjects=[ret_uid, survivor_uuid],
            resolution='same',
            scope='shared',
            meaning=f'Reviewed merge {ret_uid} -> {survivor_uuid}',
            decided_by='reviewer',
            survivor_uuid=survivor_uuid,
            evidence=EVIDENCE,
        )
        for ret_uid in retire_uuids
    ]
    correspondence = cc.prepare_plan(manifest, SOURCES, decisions)
    assert correspondence['status'] == 'ready'

    def read(ids):
        ordered = read_order if read_order is not None else sorted(set(ids))
        wanted = set(ids)
        return [copy.deepcopy(by_uuid[u]) for u in ordered if u in wanted and u in by_uuid], []

    read.project_topology = []
    read.identities = lambda _ids: {'nodes': [], 'relationships': []}
    read.edge_types = lambda _ids: {}
    plan = fold.make_correspondence_plan(
        correspondence, SOURCES, read, {'kind': 'database', 'scratch': False},
    )
    return plan, by_uuid


@pytest.fixture(autouse=True)
def _pin_group(monkeypatch):
    monkeypatch.setattr(fold, 'GROUP', GROUP)
    monkeypatch.setattr(rc, 'G', GROUP)


def test_retire_url_promoted_when_survivor_has_no_url_or_empty_url():
    for survivor_url in (None, ''):
        surv = _node(SURV_UUID, 'Router Alpha', url=survivor_url)
        ret = _node(RET1_UUID, 'Router Alpha Spec', url='https://example.com/router-alpha')
        plan, _ = _make_plan_for_nodes([surv, ret], SURV_UUID, [RET1_UUID])

        updates = {u.get('property', fold.CONCEPT_PROPERTY): u for u in plan['survivor_property_updates']}
        url_prop = owner.prop('url')
        variants_prop = owner.prop('url_variants')

        assert url_prop in updates
        assert updates[url_prop]['after_value'] == 'https://example.com/router-alpha'
        assert updates[url_prop]['before_present'] is (survivor_url is not None)
        assert updates[url_prop]['before_value'] == survivor_url

        assert variants_prop in updates
        assert updates[variants_prop]['before_present'] is False
        assert updates[variants_prop]['before_value'] is None
        parsed_variants = json.loads(updates[variants_prop]['after_value'])
        assert parsed_variants == [{
            'node_uuid': RET1_UUID,
            'name': 'Router Alpha Spec',
            'url': 'https://example.com/router-alpha',
        }]


def test_survivor_no_url_multiple_retired_urls_are_deterministic_and_deduplicated():
    surv = _node(SURV_UUID, 'Router Alpha')
    ret1 = _node(RET1_UUID, 'Router Spec A', url='https://example.com/spec-a')
    ret2 = _node(RET2_UUID, 'Router Spec B', url='https://example.com/spec-b')

    plan_asc, _ = _make_plan_for_nodes([surv, ret1, ret2], SURV_UUID, [RET1_UUID, RET2_UUID],
                                       read_order=[SURV_UUID, RET1_UUID, RET2_UUID])
    plan_desc, _ = _make_plan_for_nodes([surv, ret1, ret2], SURV_UUID, [RET1_UUID, RET2_UUID],
                                        read_order=[RET2_UUID, SURV_UUID, RET1_UUID])

    assert plan_asc['survivor_property_updates'] == plan_desc['survivor_property_updates']
    updates = {u.get('property', fold.CONCEPT_PROPERTY): u for u in plan_asc['survivor_property_updates']}
    assert updates[owner.prop('url')]['after_value'] == 'https://example.com/spec-a'
    assert json.loads(updates[owner.prop('url_variants')]['after_value']) == [
        {'node_uuid': RET1_UUID, 'name': 'Router Spec A', 'url': 'https://example.com/spec-a'},
        {'node_uuid': RET2_UUID, 'name': 'Router Spec B', 'url': 'https://example.com/spec-b'},
    ]


def test_survivor_has_url_and_retired_has_different_url_preserves_canonical_and_variants():
    surv = _node(SURV_UUID, 'Router Alpha', url='https://example.com/canonical')
    ret = _node(RET1_UUID, 'Router Alpha Mirror', url='https://example.com/mirror')
    plan, _ = _make_plan_for_nodes([surv, ret], SURV_UUID, [RET1_UUID])

    updates = {u.get('property', fold.CONCEPT_PROPERTY): u for u in plan['survivor_property_updates']}
    assert owner.prop('url') not in updates  # survivor keeps its canonical wary_url
    variants = json.loads(updates[owner.prop('url_variants')]['after_value'])
    assert variants == [
        {'node_uuid': SURV_UUID, 'name': 'Router Alpha', 'url': 'https://example.com/canonical'},
        {'node_uuid': RET1_UUID, 'name': 'Router Alpha Mirror', 'url': 'https://example.com/mirror'},
    ]


def test_survivor_and_retired_url_variants_merge_and_deduplicate_cleanly():
    prior_surv_variants = json.dumps([
        {'node_uuid': SURV_UUID, 'name': 'Router Alpha', 'url': 'https://example.com/v1'},
        {'node_uuid': '00000000-0000-4000-8000-000000000009', 'name': 'Old Spec', 'url': 'https://example.com/v2'},
    ], sort_keys=True, separators=(',', ':'))
    retired_variants = json.dumps([
        {'node_uuid': '00000000-0000-4000-8000-000000000010', 'name': 'Dup Spec', 'url': 'https://example.com/v2'},
        {'node_uuid': '00000000-0000-4000-8000-000000000011', 'name': 'Rev Spec', 'url': 'https://example.com/v3'},
    ], sort_keys=True, separators=(',', ':'))

    # Case A: Both survivor and retired carry url_variants (must merge without retained_property conflict).
    surv = _node(SURV_UUID, 'Router Alpha', url='https://example.com/v1', url_variants=prior_surv_variants)
    ret = _node(RET1_UUID, 'Router Alpha Alt', url='https://example.com/v2', url_variants=retired_variants)
    plan, _ = _make_plan_for_nodes([surv, ret], SURV_UUID, [RET1_UUID])
    updates = {u.get('property', fold.CONCEPT_PROPERTY): u for u in plan['survivor_property_updates']}
    assert owner.prop('url') not in updates
    merged = json.loads(updates[owner.prop('url_variants')]['after_value'])
    assert [v['url'] for v in merged] == [
        'https://example.com/v1',
        'https://example.com/v2',
        'https://example.com/v3',
    ]

    # Case B: Survivor has no URL/variants, retired has only url_variants -> promotes first URL and preserves variants.
    surv_empty = _node(SURV_UUID, 'Router Alpha')
    ret_variants_only = _node(RET1_UUID, 'Router Alpha Legacy', url_variants=retired_variants)
    plan_b, _ = _make_plan_for_nodes([surv_empty, ret_variants_only], SURV_UUID, [RET1_UUID])
    updates_b = {u.get('property', fold.CONCEPT_PROPERTY): u for u in plan_b['survivor_property_updates']}
    assert updates_b[owner.prop('url')]['after_value'] == 'https://example.com/v2'
    assert [v['url'] for v in json.loads(updates_b[owner.prop('url_variants')]['after_value'])] == [
        'https://example.com/v2',
        'https://example.com/v3',
    ]

    # Case C: Same URL on both sides with no prior variants emits no redundant URL/variants updates.
    surv_same = _node(SURV_UUID, 'Router Alpha', url='https://example.com/same')
    ret_same = _node(RET1_UUID, 'Router Alpha Copy', url='https://example.com/same')
    plan_c, _ = _make_plan_for_nodes([surv_same, ret_same], SURV_UUID, [RET1_UUID])
    updates_c = {u.get('property', fold.CONCEPT_PROPERTY): u for u in plan_c['survivor_property_updates']}
    assert owner.prop('url') not in updates_c
    assert owner.prop('url_variants') not in updates_c


class _FakeResult:
    def __init__(self, rows=None, *, nodes_created=0, nodes_deleted=0, rels_created=0, rels_deleted=0):
        self._rows = list(rows or [])
        self._counters = SimpleNamespace(
            nodes_created=nodes_created,
            nodes_deleted=nodes_deleted,
            relationships_created=rels_created,
            relationships_deleted=rels_deleted,
        )

    def __iter__(self):
        return iter(SimpleNamespace(data=lambda r=row: copy.deepcopy(r)) for row in self._rows)

    def single(self):
        return self._rows[0] if self._rows else None

    def consume(self):
        return SimpleNamespace(counters=self._counters)


class _FakeNeo4jStore:
    """In-memory Neo4j subset implementing exact SET n += {k: None} removal semantics for fold apply/rollback."""

    def __init__(self, nodes: list[dict]):
        self.nodes = {n['uuid']: copy.deepcopy(n) for n in nodes}

    def run(self, query: str, **params):
        if 'RETURN n.uuid AS uuid, labels(n) AS labels' in query:
            rows = []
            for uid in params.get('u', []):
                n = self.nodes.get(uid)
                if n is not None:
                    rows.append({'uuid': n['uuid'], 'labels': list(n['labels']), 'props': copy.deepcopy(n['props'])})
            return _FakeResult(rows)
        if 'WHERE r.name = "PART_OF"' in query or 'MATCH (a)-[r]->(b)' in query or 'MATCH (a)-[r:RELATES_TO]->(b)' in query:
            if 'DELETE r' in query:
                return _FakeResult(rels_deleted=0)
            if 'RETURN count(r) AS c' in query:
                return _FakeResult([{'c': 0}])
            return _FakeResult([])
        if 'MATCH ()-[r]->() WHERE r.uuid IN $u DELETE r' in query:
            return _FakeResult(rels_deleted=0)
        if 'UNWIND $rows AS row CREATE (n:' in query:
            created = 0
            label_segment = query.split('CREATE (n:', 1)[1].split(')', 1)[0]
            labels = sorted(lbl.strip('`') for lbl in label_segment.split(':'))
            for row in params['rows']:
                props = copy.deepcopy(row['props'])
                for k, tname, v in row.get('temporal', []):
                    props[k] = {'$t': tname, 'v': v}
                self.nodes[props['uuid']] = {'uuid': props['uuid'], 'labels': labels, 'props': props}
                created += 1
            return _FakeResult(nodes_created=created)
        if 'SET n.wary_aliases = row.aliases' in query:
            count = 0
            for row in params['rows']:
                if row['uuid'] in self.nodes:
                    self.nodes[row['uuid']]['props'][owner.prop('aliases')] = list(row['aliases'])
                    count += 1
            return _FakeResult([{'c': count}])
        if 'REMOVE n.wary_aliases' in query:
            n = self.nodes.get(params['u'])
            if n is not None:
                n['props'].pop(owner.prop('aliases'), None)
                return _FakeResult([{'c': 1}])
            return _FakeResult([{'c': 0}])
        if 'SET n.wary_aliases = $a' in query:
            n = self.nodes.get(params['u'])
            if n is not None:
                n['props'][owner.prop('aliases')] = list(params['a'])
                return _FakeResult([{'c': 1}])
            return _FakeResult([{'c': 0}])
        if 'UNWIND $rows AS row MATCH (n:Entity' in query and 'SET n += row.properties' in query:
            count = 0
            for row in params['rows']:
                n = self.nodes.get(row['uuid'])
                if n is not None:
                    for k, v in row['properties'].items():
                        if v is None:
                            n['props'].pop(k, None)
                        else:
                            n['props'][k] = v
                    count += 1
            return _FakeResult([{'c': count}])
        if 'MATCH (n:Entity {uuid:$u, group_id:$g}) SET n += $properties' in query:
            n = self.nodes.get(params['u'])
            if n is not None:
                for k, v in params['properties'].items():
                    if v is None:
                        n['props'].pop(k, None)
                    else:
                        n['props'][k] = v
                return _FakeResult([{'c': 1}])
            return _FakeResult([{'c': 0}])
        if 'DELETE n' in query:
            deleted = 0
            for uid in params['u']:
                if uid in self.nodes:
                    del self.nodes[uid]
                    deleted += 1
            return _FakeResult(nodes_deleted=deleted)
        raise AssertionError(f'Unhandled query in fake Neo4j store: {query}')

    def execute_write(self, fn):
        return fn(self)


@pytest.mark.parametrize(
    'survivor_initial_url,survivor_initial_variants',
    [
        (None, None),
        ('', None),
        ('https://example.com/original-survivor', None),
        (
            'https://example.com/original-survivor',
            json.dumps([
                {'node_uuid': SURV_UUID, 'name': 'Router Alpha', 'url': 'https://example.com/original-survivor'},
                {'node_uuid': '00000000-0000-4000-8000-000000000099', 'name': 'Prior Alias', 'url': 'https://example.com/prior'},
            ], sort_keys=True, separators=(',', ':')),
        ),
    ],
)
def test_apply_and_rollback_restore_exact_url_before_images(
    tmp_path, monkeypatch, survivor_initial_url, survivor_initial_variants,
):
    surv = _node(SURV_UUID, 'Router Alpha', url=survivor_initial_url, url_variants=survivor_initial_variants)
    ret = _node(RET1_UUID, 'Router Alpha Datasheet', url='https://example.com/retired-datasheet')
    plan, _ = _make_plan_for_nodes([surv, ret], SURV_UUID, [RET1_UUID])

    plan_path = tmp_path / 'plan.json'
    plan_path.write_text(json.dumps(plan), encoding='utf-8')
    bk_dir = tmp_path / 'backup'
    bk_dir.mkdir()
    manifest_bytes = json.dumps({'group': GROUP, 'created_at': '2026-12-20T00:00:00+00:00'}).encode('utf-8')
    (bk_dir / 'manifest.json').write_bytes(manifest_bytes)

    store = _FakeNeo4jStore([surv, ret])

    @contextmanager
    def fake_driver():
        class _Session:
            def __enter__(self):
                return store

            def __exit__(self, *_a):
                return False

        yield SimpleNamespace(session=lambda **_kw: _Session())

    @contextmanager
    def fake_lock():
        yield

    monkeypatch.setattr(fold, '_fold_lock', fake_lock)
    monkeypatch.setattr(fold, 'enc', lambda row: copy.deepcopy(row))
    monkeypatch.setattr(backup, 'driver', fake_driver)
    monkeypatch.setattr(owner, 'local_embedding_uses_gpu', lambda: False)
    monkeypatch.setattr(owner, 'neo4j_settings', lambda: {'database': 'neo4j'})
    monkeypatch.setenv(fold.APPROVAL_ENV, plan['plan_digest'])

    apply_args = Namespace(
        plan=str(plan_path),
        confirm=plan['plan_digest'],
        backup=str(bk_dir),
        skip_backup_verification=True,
    )
    receipt_path = fold.apply_human_confirmed(apply_args, plan_path, plan)
    receipt = json.loads(receipt_path.read_text(encoding='utf-8'))

    # Forward apply assertions: retired node deleted, survivor carries URL + url_variants truthfully.
    assert RET1_UUID not in store.nodes
    after_props = store.nodes[SURV_UUID]['props']
    expected_url = (
        survivor_initial_url
        if survivor_initial_url
        else 'https://example.com/retired-datasheet'
    )
    assert after_props[owner.prop('url')] == expected_url
    variants = json.loads(after_props[owner.prop('url_variants')])
    assert any(v['url'] == 'https://example.com/retired-datasheet' for v in variants)
    if survivor_initial_variants:
        assert [v['url'] for v in variants] == [
            'https://example.com/original-survivor',
            'https://example.com/prior',
            'https://example.com/retired-datasheet',
        ]
    elif survivor_initial_url:
        assert [v['url'] for v in variants] == [
            'https://example.com/original-survivor',
            'https://example.com/retired-datasheet',
        ]
    else:
        assert [v['url'] for v in variants] == ['https://example.com/retired-datasheet']
    assert receipt['after_images']['nodes'][SURV_UUID] == fold.dig(store.nodes[SURV_UUID])

    # Rollback assertions: exact before-image restored on survivor and retired node recreated.
    rb_args = Namespace(
        receipt=str(receipt_path),
        confirm=plan['plan_digest'],
        skip_backup_verification=True,
    )
    fold.cmd_rollback(rb_args)

    assert RET1_UUID in store.nodes
    restored_surv = store.nodes[SURV_UUID]['props']
    if survivor_initial_url is None:
        assert owner.prop('url') not in restored_surv
    else:
        assert restored_surv[owner.prop('url')] == survivor_initial_url
    if survivor_initial_variants is None:
        assert owner.prop('url_variants') not in restored_surv
    else:
        assert restored_surv[owner.prop('url_variants')] == survivor_initial_variants
    assert fold.dig(store.nodes[SURV_UUID]) == plan['before']['survivors'][SURV_UUID]
    assert fold.dig(store.nodes[RET1_UUID]) == plan['before']['nodes'][RET1_UUID]
    assert store.nodes[RET1_UUID]['props'][owner.prop('url')] == 'https://example.com/retired-datasheet'


def test_malformed_url_variants_refuses_cleanly():
    surv_bad = _node(SURV_UUID, 'Router Alpha', url_variants='{"not": "a list"}')
    ret = _node(RET1_UUID, 'Router Alpha Spec', url='https://example.com/spec')
    with pytest.raises(rc.Refused, match='malformed existing'):
        _make_plan_for_nodes([surv_bad, ret], SURV_UUID, [RET1_UUID])

    surv_ok = _node(SURV_UUID, 'Router Alpha')
    ret_bad = _node(RET1_UUID, 'Router Alpha Spec', url_variants='not-json')
    with pytest.raises(rc.Refused, match='malformed existing'):
        _make_plan_for_nodes([surv_ok, ret_bad], SURV_UUID, [RET1_UUID])


def test_chained_two_step_merge_preserves_original_url_provenance():
    """In Node_Orig -> Node_Mid -> Node_Surv, Node_Orig's original URL provenance must survive step 2."""
    orig_uuid = RET1_UUID
    mid_uuid = RET2_UUID
    surv_uuid = SURV_UUID

    # Step 1: Node_Orig (has URL) -> Node_Mid (no URL).
    node_orig = _node(orig_uuid, 'Router Orig Listing', url='https://example.com/router-orig')
    node_mid = _node(mid_uuid, 'Router Mid Draft')
    plan1, _ = _make_plan_for_nodes([node_mid, node_orig], mid_uuid, [orig_uuid])
    upd1 = {u.get('property', fold.CONCEPT_PROPERTY): u for u in plan1['survivor_property_updates']}
    assert upd1[owner.prop('url')]['after_value'] == 'https://example.com/router-orig'

    # Materialize Node_Mid after Step 1 (now carrying promoted wary_url + wary_url_variants citing Node_Orig).
    mid_after_step1 = copy.deepcopy(node_mid)
    for row in plan1['survivor_property_updates']:
        mid_after_step1['props'][row.get('property', fold.CONCEPT_PROPERTY)] = row['after_value']
    assert json.loads(mid_after_step1['props'][owner.prop('url_variants')]) == [{
        'node_uuid': orig_uuid,
        'name': 'Router Orig Listing',
        'url': 'https://example.com/router-orig',
    }]

    # Step 2: Node_Mid (now retired) -> Node_Surv (no URL).
    node_surv = _node(surv_uuid, 'Router Canonical')
    plan2, _ = _make_plan_for_nodes([node_surv, mid_after_step1], surv_uuid, [mid_uuid])
    upd2 = {u.get('property', fold.CONCEPT_PROPERTY): u for u in plan2['survivor_property_updates']}
    assert upd2[owner.prop('url')]['after_value'] == 'https://example.com/router-orig'
    final_variants = json.loads(upd2[owner.prop('url_variants')]['after_value'])
    assert final_variants == [{
        'node_uuid': orig_uuid,
        'name': 'Router Orig Listing',
        'url': 'https://example.com/router-orig',
    }]


