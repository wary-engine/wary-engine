"""Opt-in, read-only assembly of one selected assertion family before review.

No review or effect is made. The explicit registry must match the writer's
configured identity.REGISTRY. Separate graph queries are not an atomic snapshot.
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
from uuid import UUID

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.graph import assertion_reader
from wary.graph import currency
from wary.graph import identity
from wary.intake import owner
from wary.graph import records
from wary.graph import belief_family_guard as guard


def _uuid(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError('expected a canonical UUID')
    return value


def _policy(value, subject):
    guard._eligibility(value)
    if (value['contracts'] != list(records.SERVED) or value['subject_uuid'] != subject or
            value['kind'] is not None or value['scope'] is not None or
            not isinstance(value['kinds'], list) or not value['kinds']):
        raise ValueError('eligibility must explicitly match the exact-subject reader policy')
    allowed = records.KINDS + records.LINK_KINDS + records.PHILOSOPHY_KINDS + records.WORLD_KINDS + records.LENS_KINDS
    if len(set(value['kinds'])) != len(value['kinds']) or any(k not in allowed for k in value['kinds']):
        raise ValueError('invalid kinds')
    if value['before'] is not None:
        if not isinstance(value['before'], str):
            raise ValueError('before must be timezone-aware')
        before = datetime.fromisoformat(value['before'].replace('Z', '+00:00'))
        if before.utcoffset() is None:
            raise ValueError('before must be timezone-aware')


def _ledger(side, registry):
    """Use writer path and identity rules; do not turn an absent ledger into a digest."""
    if Path(registry).resolve() != identity.REGISTRY.resolve():
        return dict(status='hold', reason='registry_configuration_mismatch', registry_digest=None)
    logical, source, revision = side['logical'], side['source'], side['revision']
    head = logical.split(':')[0]
    if not re.fullmatch(r'[A-Za-z0-9_-]+', head):
        return dict(status='hold', reason='registry_identity_malformed', registry_digest=None)
    path = Path(registry) / (head + '.jsonl')
    try:
        content = path.read_bytes()
    except OSError:
        return dict(status='hold', reason='registry_unavailable', registry_digest=None, path=str(path))
    if head != identity.digest(source)[:16]:
        return dict(status='hold', reason='registry_source_identity_mismatch', registry_digest=None, path=str(path))
    try:
        rows = [json.loads(line) for line in content.decode('utf-8').splitlines() if line.strip()]
        record_head, record_revision, record_key = side['record'].split(':')
        if record_head != head or record_revision != revision[:12]:
            return dict(status='hold', reason='registry_record_identity_mismatch', registry_digest=None, path=str(path))
        assigned = identity.assignments(rows)
        matches = [rec for row in assigned if row.get('revision') == revision and row.get('ref') == source
                   for rec in row['records'] if rec.get('logical') == logical and rec.get('key') == record_key]
        if len(matches) != 1 or identity.current(logical, rows) != logical:
            return dict(status='hold', reason='registry_identity_unavailable_or_retargeted', registry_digest=None, path=str(path))
    except (ValueError, KeyError, TypeError, AttributeError, UnicodeError):
        return dict(status='hold', reason='registry_malformed', registry_digest=None, path=str(path))
    return dict(status='ready_for_review', path=str(path), registry_digest=hashlib.sha256(content).hexdigest())


_DISCOVER = object()


async def assemble(driver, group, subject, assertion_group_id, edge_uuids, eligibility, registry):
    """Read selected eligible edges and their complete sealed family; never infer review."""
    from graphiti_core.edges import get_entity_edge_from_record
    from graphiti_core.models.edges.edge_db_queries import get_entity_edge_return_query
    from wary.recall import canonical_search

    discover = assertion_group_id is _DISCOVER
    result = dict(status='hold', group=group, subject_uuid=subject, assertion_group_id=None if discover else assertion_group_id,
                  selected_edge_uuids=edge_uuids, eligibility=eligibility, unit=None, sides=[], holds=[],
                  limitations=['Separate read queries are not an atomic graph snapshot.',
                               'This is prereview evidence, not a review or an effect authorization.'])
    try:
        _uuid(subject)
        if not isinstance(group, str) or not group.strip() or (not discover and not isinstance(assertion_group_id, str)):
            raise ValueError('group and grouped-unit id are required')
        if not isinstance(edge_uuids, list) or not edge_uuids or len(set(edge_uuids)) != len(edge_uuids):
            raise ValueError('select distinct edge UUIDs')
        for uid in edge_uuids:
            _uuid(uid)
        _policy(eligibility, subject)
        query = ('MATCH (:Entity)-[e:RELATES_TO]->(t:Entity) WHERE ' +
                 canonical_search.eligibility(history=eligibility['history']) +
                 ' AND t.uuid = $subject_uuid AND e.name IN $kinds AND e.uuid IN $selected RETURN ' +
                 get_entity_edge_return_query(driver.provider) +
                 owner.schema_text(', e.wary_revision AS pin_revision, e.wary_source_ref AS pin_source, e.valid_at AS pin_valid, '
                 't.name AS pin_subject ORDER BY CASE WHEN e.valid_at IS NULL THEN 1 ELSE 0 END ASC, e.valid_at DESC, e.uuid ASC'))
        rows, _, _ = await driver.execute_query(query, group=group, contracts=eligibility['contracts'],
            kind=None, kinds=eligibility['kinds'], history=eligibility['history'], before=eligibility['before'],
            subject_uuid=subject, selected=edge_uuids, routing_='r')
        edges = [(row, get_entity_edge_from_record(row, driver.provider)) for row in rows]
        if len(edges) != len(edge_uuids) or {e.uuid for _, e in edges} != set(edge_uuids):
            raise guard.FamilyHold('selected_edges_missing_ineligible_or_nonunique')
        leaves = [records.claim(e) for _, e in edges]
        grouped = await assertion_reader.read_grouped(driver, group, leaves, contracts=eligibility['contracts'],
            render=records.claim, limit=len(leaves), history=eligibility['history'], kind=None,
            before=eligibility['before'], scope=None, kinds=eligibility['kinds'], subject_uuid=subject,
            candidate_window=len(leaves))
        units = grouped['assertions']
        if len(units) != 1 or (not discover and units[0]['assertion_group_id'] != assertion_group_id):
            raise guard.FamilyHold('selected_edges_not_in_requested_group')
        unit = units[0]
        result['assertion_group_id'] = unit['assertion_group_id']
        guard._canonical_unit(unit)
        hydrated = {leaf['uuid']: leaf for family in unit['source_families'] for leaf in family['revisions']}
        if not set(edge_uuids) <= set(hydrated):
            raise guard.FamilyHold('selected_edges_not_in_hydrated_group')
        result['unit'] = unit
        async def exact_rows():
            return await driver.execute_query(query, group=group, contracts=eligibility['contracts'],
                kind=None, kinds=eligibility['kinds'], history=eligibility['history'], before=eligibility['before'],
                subject_uuid=subject, selected=edge_uuids, routing_='r')
        checked, _, _ = await exact_rows()
        checked_edges = {e.uuid: (r, e) for r in checked for e in [get_entity_edge_from_record(r, driver.provider)]}
        if len(checked) != len(edge_uuids) or set(checked_edges) != set(edge_uuids):
            raise guard.FamilyHold('selected_edges_changed_during_read')
        def side_from(raw, edge):
            leaf = records.claim(edge)
            attrs = edge.attributes
            valid = raw['pin_valid']
            valid = valid.iso_format() if hasattr(valid, 'iso_format') else (str(valid) if valid else None)
            row = dict(logical=leaf['logical'], uuid=leaf['uuid'], record=leaf['record'], source=raw['pin_source'],
                revision=raw['pin_revision'], kind=edge.name, fact=edge.fact, valid_at=valid,
                subject_name=raw['pin_subject'], actor_role=attrs.get(owner.prop('actor_role')),
                evidence=json.loads(attrs.get(owner.prop('evidence')) or '[]'), adoption=json.loads(attrs.get(owner.prop('adoption')) or '[]'))
            if any(not row[k] for k in ('logical', 'uuid', 'record', 'source', 'revision', 'kind', 'fact')):
                raise guard.FamilyHold('endpoint_evidence_missing')
            return currency.side(row)
        for (raw, edge), leaf in zip(edges, leaves):
            if hydrated[edge.uuid] != leaf:
                raise guard.FamilyHold('selected_edge_changed_during_read')
            side = side_from(raw, edge)
            if side != side_from(*checked_edges[edge.uuid]):
                raise guard.FamilyHold('selected_raw_side_changed_during_read')
            authority = _ledger(side, registry)
            result['sides'].append(dict(side=side, family=dict(unit=unit, eligibility=eligibility,
                registry_digest=authority['registry_digest']), authority=authority))
            if authority['status'] == 'hold':
                result['holds'].append(dict(edge_uuid=edge.uuid, reason=authority['reason']))
        if not result['holds']:
            result['status'] = 'ready_for_review'
    except assertion_reader.AssertionCorrespondenceError as exc:
        result['holds'].append(dict(reason='family_correspondence_invalid', detail=exc.detail))
    except guard.FamilyHold as exc:
        result['holds'].append(dict(reason=exc.reason))
    except (KeyError, TypeError, ValueError, OSError) as exc:
        result['holds'].append(dict(reason='unreviewable_input_or_data', detail=str(exc)))
    return result


def parse_args():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--group', required=True)
    ap.add_argument('--subject', required=True)
    ap.add_argument('--assertion-group', required=True)
    ap.add_argument('--edge', action='append', required=True)
    ap.add_argument('--eligibility', type=Path, required=True, help='JSON file with full exact-subject eligibility')
    ap.add_argument('--registry', type=Path, required=True, help='must equal configured WARY_IDENTITY_REGISTRY')
    ap.add_argument('--uri', required=True, help='explicit loopback Neo4j URI')
    ap.add_argument('--database', required=True)
    args = ap.parse_args()
    try:
        eligibility = json.loads(args.eligibility.read_text(encoding='utf-8'))
        _uuid(args.subject)
        if len(set(args.edge)) != len(args.edge):
            raise ValueError('select distinct edge UUIDs')
        for uid in args.edge:
            _uuid(uid)
        _policy(eligibility, args.subject)
    except (OSError, ValueError, TypeError, guard.FamilyHold) as exc:
        ap.error(str(exc))
    return args, eligibility


def read_driver(uri, database):
    from neo4j import AsyncGraphDatabase
    from graphiti_core.driver.driver import GraphProvider
    cfg = owner.neo4j_settings()
    class ReadDriver:
        provider = GraphProvider.NEO4J
        def __init__(self):
            self.raw = AsyncGraphDatabase.driver(uri, auth=(cfg['user'], cfg['password']))
        async def execute_query(self, query, **params):
            return await self.raw.execute_query(query, database_=database, **params)
    return ReadDriver()


_EDGE_SIDE_FIELDS = (
    'logical', 'uuid', 'record', 'source', 'revision', 'kind', 'fact',
    'valid_at', 'subject', 'actor_role', 'evidence', 'adoption',
)
_ALLOWED_SIDE_KEYS = frozenset(_EDGE_SIDE_FIELDS) | {'content', 'project_names', 'conversation_title'}


def _same_edge_side(live_side: dict, selected_side: dict) -> bool:
    """Compare live Neo4j edge fields against a selected side that may also carry hydrated referent context."""
    if not isinstance(live_side, dict) or not isinstance(selected_side, dict):
        return False
    if not set(selected_side) <= _ALLOWED_SIDE_KEYS:
        return False
    if any(k not in selected_side for k in (*_EDGE_SIDE_FIELDS, 'content')):
        return False
    if 'project_names' in selected_side:
        raw_projects = selected_side['project_names']
        if not isinstance(raw_projects, list) or not raw_projects or any(not isinstance(p, str) for p in raw_projects):
            return False
        if raw_projects != currency._clean_project_names(raw_projects):
            return False
    if 'conversation_title' in selected_side:
        raw_title = selected_side['conversation_title']
        if not isinstance(raw_title, str) or not raw_title or raw_title != currency._clean_conversation_title(raw_title):
            return False
    try:
        if currency.content_hash(selected_side) != selected_side['content']:
            return False
        if any(live_side.get(k) != selected_side.get(k) for k in _EDGE_SIDE_FIELDS):
            return False
        return currency.edge_content_hash(live_side) == currency.edge_content_hash(selected_side)
    except (KeyError, TypeError):
        return False


async def selected_families(group, sides, subjects):
    """Resolve each distinct selection once. Review never stamps changed content or a partial family."""
    cfg = owner.neo4j_settings()
    driver = read_driver(cfg['uri'], cfg['database'])
    pins = {}
    try:
        for uid, side in sides.items():
            subject = subjects.get(uid)
            if not subject:
                pins[uid] = dict(hold='source subject missing; reselect this pair')
                continue
            policy = dict(contracts=list(records.SERVED), history=True, kind=None, before=None, scope=None,
                          kinds=list(dict.fromkeys((*records.KINDS, *records.LINK_KINDS, *records.PHILOSOPHY_KINDS,
                                                    *records.WORLD_KINDS, *records.LENS_KINDS))), subject_uuid=subject)
            result = await assemble(driver, group, subject, _DISCOVER, [uid], policy, identity.REGISTRY)
            if result['status'] != 'ready_for_review':
                pins[uid] = dict(hold=result['holds'])
            elif not _same_edge_side(result['sides'][0]['side'], side):
                pins[uid] = dict(hold='selected endpoint changed; reselect this pair')
            else:
                pins[uid] = dict(family=result['sides'][0]['family'])
    finally:
        await driver.raw.close()
    return pins


async def main(args, eligibility):
    from wary.extract.runtime_profile import canonical_target
    cfg = owner.neo4j_settings()
    uri, database = canonical_target(args.uri, args.database)
    if canonical_target(cfg['uri'], cfg['database']) != (uri, database):
        raise ValueError('explicit target does not match configured writer target')
    if args.registry.resolve() != identity.REGISTRY.resolve():
        raise ValueError('explicit registry does not match configured writer registry')
    driver = read_driver(uri, database)
    try:
        result = await assemble(driver, args.group, args.subject, args.assertion_group, args.edge, eligibility, args.registry)
    finally:
        await driver.raw.close()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result['status'] == 'ready_for_review' else 2


if __name__ == '__main__':
    parsed, policy = parse_args()
    raise SystemExit(asyncio.run(main(parsed, policy)))
