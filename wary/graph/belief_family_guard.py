"""Read-only reviewed endpoint and grouped-family freshness check.

Call within the existing Neo4j transaction and serialized writer lease. This
module does not acquire either boundary or write. Old reviews lacking captured
family, eligibility, or registry evidence are held; nothing is reconstructed
and attributed to a past reviewer.
"""
from __future__ import annotations

import hashlib
import json
import re

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner


class FamilyHold(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


class TransactionDriver:
    """Graphiti reader adapter: every query uses the caller's transaction."""
    def __init__(self, tx, driver):
        self.tx = tx
        self.provider = driver.provider

    async def execute_query(self, query, **params):
        params.pop('routing_', None)
        result = await self.tx.run(query, **params)
        return await result.data(), None, None


def _strip_allowed_exact_links(relations: list, allowed: list[dict]) -> list:
    """Remove at most one exact match per allowed non-invalidating link dict."""
    if not allowed:
        return list(relations)
    remaining = [
        link for link in allowed
        if isinstance(link, dict) and link.get('how') not in ('replaced_by', 'suspended_by')
    ]
    if not remaining:
        return list(relations)
    kept = []
    for rel in relations:
        matched_idx = None
        if isinstance(rel, dict) and rel.get('how') not in ('replaced_by', 'suspended_by'):
            for idx, candidate in enumerate(remaining):
                if rel == candidate:
                    matched_idx = idx
                    break
        if matched_idx is not None:
            remaining.pop(matched_idx)
        else:
            kept.append(rel)
    return kept


def _canonical_unit(unit, *, allowed_links_by_uuid=None):
    """Compare source contents and seals, not search ranking or presentation."""
    if not isinstance(unit, dict):
        raise FamilyHold('family_evidence_missing')
    headers = ('assertion_group_id', 'representative_logical_id', 'review_plan_revision', 'correspondence_digest')
    if any(k not in unit for k in headers) or not isinstance(unit.get('source_families'), list):
        raise FamilyHold('family_evidence_malformed')
    families = unit['source_families']
    if not families:
        raise FamilyHold('family_evidence_empty')
    output = []
    for family in families:
        if (not isinstance(family, dict) or set(family) != {'logical', 'revisions'}
                or not isinstance(family['logical'], str) or not family['logical']
                or not isinstance(family['revisions'], list) or not family['revisions']):
            raise FamilyHold('family_evidence_malformed')
        revisions = []
        for leaf in family['revisions']:
            if not isinstance(leaf, dict) or not leaf.get('uuid') or leaf.get('logical') != family['logical']:
                raise FamilyHold('family_evidence_malformed')
            cleaned = {k: v for k, v in leaf.items() if k not in ('rerank_score', 'project_match')}
            if allowed_links_by_uuid and isinstance(cleaned.get('relations'), list):
                allowed = allowed_links_by_uuid.get(leaf['uuid'])
                if allowed:
                    cleaned['relations'] = _strip_allowed_exact_links(cleaned['relations'], allowed)
            revisions.append(cleaned)
        revisions.sort(key=lambda x: x['uuid'])
        if len({r['uuid'] for r in revisions}) != len(revisions):
            raise FamilyHold('family_evidence_duplicate')
        output.append(dict(logical=family['logical'], revisions=revisions))
    output.sort(key=lambda x: x['logical'])
    if len({f['logical'] for f in output}) != len(output):
        raise FamilyHold('family_evidence_duplicate')
    if unit['assertion_group_id'] is None:
        if (len(output) != 1 or unit['representative_logical_id'] != output[0]['logical']
                or unit['review_plan_revision'] is not None or unit['correspondence_digest'] is not None):
            raise FamilyHold('family_evidence_malformed')
    elif (not all(unit[k] for k in ('assertion_group_id', 'review_plan_revision', 'correspondence_digest'))
          or (unit['representative_logical_id'] is not None and
              not isinstance(unit['representative_logical_id'], str))):
        raise FamilyHold('family_evidence_malformed')
    return {**{k: unit[k] for k in headers}, 'source_families': output}


def _eligibility(value):
    required = {'contracts', 'history', 'kind', 'before', 'scope', 'kinds', 'subject_uuid'}
    if not isinstance(value, dict) or set(value) != required or type(value['history']) is not bool:
        raise FamilyHold('eligibility_evidence_missing')
    if (not isinstance(value['contracts'], list) or not value['contracts'] or
            any(not isinstance(c, str) or not c for c in value['contracts']) or
            (value['kinds'] is not None and
             (not isinstance(value['kinds'], list) or any(not isinstance(k, str) for k in value['kinds']))) or
            (value['scope'] is not None and
             (not isinstance(value['scope'], dict) or not isinstance(value['scope'].get('ids'), list) or
              not isinstance(value['scope'].get('names'), list)))):
        raise FamilyHold('eligibility_evidence_malformed')


async def verify_reviewed_side(tx, driver, group, side, unit, eligibility, registry_digest, *,
                               allowed_links_by_uuid=None):
    """Return exact checked pins and digest, or raise FamilyHold(reason).

    `unit` is the untouched assertion_reader grouped unit reviewed with this
    side; `eligibility` captures contracts, history, kind, before, scope,
    kinds and subject_uuid. `registry_digest` is SHA-256 of the actual configured
    source registry bytes captured before review. Whole-file pinning is
    conservative: an unrelated append also holds. Ranking is not freshness.
    When `allowed_links_by_uuid` is supplied (exact non-invalidating link dicts
    derived per pinned edge UUID from verified non-undone APPLIED receipts in
    the same reviewed batch), at most one exact match per receipted link is
    stripped on that specific edge UUID so sequential pairs sharing an active
    endpoint do not self-invalidate; `replaced_by` and `suspended_by` links are
    never stripped.
    """
    from wary.graph import assertion_reader
    from wary.graph import currency
    from wary.graph import identity
    from wary.graph import records
    from graphiti_core.driver.driver import GraphProvider
    from graphiti_core.edges import get_entity_edge_from_record
    from graphiti_core.models.edges.edge_db_queries import get_entity_edge_return_query

    if driver.provider != GraphProvider.NEO4J:
        raise FamilyHold('neo4j_transaction_required')
    fields = ('logical', 'uuid', 'record', 'source', 'revision', 'kind', 'fact', 'valid_at',
              'actor_role', 'evidence', 'adoption', 'content')
    if not isinstance(side, dict) or any(k not in side for k in fields) or any(not side[k] for k in fields[:7]):
        raise FamilyHold('endpoint_evidence_missing')
    if currency.content_hash(side) != side['content']:
        raise FamilyHold('reviewed_content_digest_mismatch')
    _eligibility(eligibility)
    if not isinstance(registry_digest, str) or not re.fullmatch('[0-9a-f]{64}', registry_digest):
        raise FamilyHold('registry_evidence_missing')
    registry = identity.REGISTRY / (side['logical'].split(':')[0] + '.jsonl')
    try:
        actual_registry = hashlib.sha256(registry.read_bytes()).hexdigest()
    except OSError as exc:
        raise FamilyHold('registry_unavailable') from exc
    try:
        followed = identity.follow(side['logical'])
    except (ValueError, KeyError, TypeError) as exc:
        raise FamilyHold('registry_malformed') from exc
    if actual_registry != registry_digest or followed != side['logical']:
        raise FamilyHold('registry_changed_or_alias_retargeted')
    expected = _canonical_unit(unit)
    if not any(f['logical'] == side['logical'] and any(r['uuid'] == side['uuid'] for r in f['revisions'])
               for f in expected['source_families']):
        raise FamilyHold('endpoint_not_in_reviewed_family')

    adapter = TransactionDriver(tx, driver)
    query = ('MATCH (:Entity)-[e:RELATES_TO {uuid: $uuid, group_id: $group}]->(:Entity) '
             'RETURN ' + get_entity_edge_return_query(driver.provider) + owner.schema_text(', e.wary_revision AS pin_revision, '
             'e.wary_source_ref AS pin_source, e.valid_at AS pin_valid'))

    async def fetch(uid):
        found, _, _ = await adapter.execute_query(query, uuid=uid, group=group)
        if len(found) != 1:
            raise FamilyHold('endpoint_not_unique_or_missing')
        return found[0], get_entity_edge_from_record(found[0], driver.provider)

    raw, edge = await fetch(side['uuid'])
    leaf = records.claim(edge)
    valid = raw['pin_valid']
    valid = valid.iso_format() if hasattr(valid, 'iso_format') else (str(valid) if valid else None)
    attrs = edge.attributes
    current = dict(logical=leaf['logical'], uuid=leaf['uuid'], record=leaf['record'], source=raw['pin_source'],
                   revision=raw['pin_revision'], kind=edge.name, fact=edge.fact, valid_at=valid,
                   actor_role=attrs.get(owner.prop('actor_role')), evidence=json.loads(attrs.get(owner.prop('evidence')) or '[]'),
                   adoption=json.loads(attrs.get(owner.prop('adoption')) or '[]'))
    if any(current[k] != side[k] for k in ('logical', 'uuid', 'record', 'source', 'revision')):
        raise FamilyHold('endpoint_identity_changed')
    if currency.edge_content_hash(current) != currency.edge_content_hash(side):
        raise FamilyHold('endpoint_content_changed')
    best = unit.get('best_candidate_uuid')
    if not isinstance(best, str) or not best:
        raise FamilyHold('family_evidence_malformed')
    _, best_edge = (raw, edge) if best == side['uuid'] else await fetch(best)
    def render(e):
        return dict(records.claim(e), rerank_score=None)
    try:
        result = await assertion_reader.read_grouped(adapter, group, [render(best_edge)],
            contracts=eligibility['contracts'], render=render, limit=1,
            history=eligibility['history'], kind=eligibility['kind'], before=eligibility['before'],
            scope=eligibility['scope'], kinds=eligibility['kinds'], subject_uuid=eligibility['subject_uuid'])
        assertions = result['assertions']
        if len(assertions) != 1 or _canonical_unit(assertions[0], allowed_links_by_uuid=allowed_links_by_uuid) != expected:
            raise FamilyHold('family_membership_or_content_changed')
    except FamilyHold:
        raise
    except assertion_reader.AssertionCorrespondenceError as exc:
        raise FamilyHold('family_correspondence_invalid') from exc
    except (TypeError, KeyError, ValueError) as exc:
        raise FamilyHold('family_evidence_malformed_or_unreadable') from exc
    pins = dict(side=side, family=expected, eligibility=eligibility, registry_digest=registry_digest)
    digest = hashlib.sha256(json.dumps(pins, sort_keys=True, ensure_ascii=False, default=str).encode('utf-8')).hexdigest()
    return dict(pins=pins, snapshot_digest=digest)


async def capture_side_state(tx, driver, group, side, unit, eligibility, registry_digest):
    """Capture exact post/pre effect state without changing the reviewed eligibility.

    The endpoint is read even when no longer current. Family absence means no
    eligible family leaves were found after resolving and checking all metadata;
    it never creates prereview evidence. Caller compares this entire return value
    with the receipt inside the same transaction and holds its writer lease.
    """
    from wary.graph import assertion_reader
    from wary.recall import canonical_search
    from wary.graph import currency
    from wary.graph import identity
    from wary.graph import records
    from graphiti_core.driver.driver import GraphProvider
    from graphiti_core.edges import get_entity_edge_from_record
    from graphiti_core.models.edges.edge_db_queries import get_entity_edge_return_query

    if driver.provider != GraphProvider.NEO4J:
        raise FamilyHold('neo4j_transaction_required')
    expected = _canonical_unit(unit)
    _eligibility(eligibility)
    if not isinstance(side, dict) or any(not side.get(k) for k in ('uuid', 'logical', 'record', 'source', 'revision', 'content')):
        raise FamilyHold('endpoint_evidence_missing')
    try:
        if currency.content_hash(side) != side['content']:
            raise FamilyHold('reviewed_content_digest_mismatch')
    except (KeyError, TypeError) as exc:
        raise FamilyHold('endpoint_evidence_malformed') from exc
    if not isinstance(registry_digest, str) or not re.fullmatch('[0-9a-f]{64}', registry_digest):
        raise FamilyHold('registry_evidence_missing')
    registry = identity.REGISTRY / (side['logical'].split(':')[0] + '.jsonl')
    try:
        actual_registry = hashlib.sha256(registry.read_bytes()).hexdigest()
        followed = identity.follow(side['logical'])
    except OSError as exc:
        raise FamilyHold('registry_unavailable') from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise FamilyHold('registry_malformed') from exc
    if actual_registry != registry_digest or followed != side['logical']:
        raise FamilyHold('registry_changed_or_alias_retargeted')
    if not any(f['logical'] == side['logical'] and any(r['uuid'] == side['uuid'] for r in f['revisions'])
               for f in expected['source_families']):
        raise FamilyHold('endpoint_not_in_reviewed_family')
    adapter = TransactionDriver(tx, driver)
    edge_return = get_entity_edge_return_query(driver.provider)
    raw, _, _ = await adapter.execute_query(
        'MATCH (:Entity)-[e:RELATES_TO {uuid: $uuid, group_id: $group}]->(:Entity) RETURN ' + edge_return +
        owner.schema_text(', e.wary_revision AS pin_revision, e.wary_source_ref AS pin_source, e.valid_at AS pin_valid, '
        'e.invalid_at AS pin_invalid, e.expired_at AS pin_expired, e.wary_current AS pin_current, '
        'e.wary_relations AS pin_relations, e.wary_retracted AS pin_retracted'), uuid=side['uuid'], group=group)
    if len(raw) != 1:
        raise FamilyHold('endpoint_not_unique_or_missing')
    raw = raw[0]
    edge = get_entity_edge_from_record(raw, driver.provider)
    leaf = records.claim(edge)
    def stamp(v):
        return v.iso_format() if hasattr(v, 'iso_format') else (str(v) if v is not None else None)
    attrs = edge.attributes
    try:
        current = dict(logical=leaf['logical'], uuid=leaf['uuid'], record=leaf['record'], source=raw['pin_source'],
            revision=raw['pin_revision'], kind=edge.name, fact=edge.fact, valid_at=stamp(raw['pin_valid']),
            actor_role=attrs.get(owner.prop('actor_role')), evidence=json.loads(attrs.get(owner.prop('evidence')) or '[]'),
            adoption=json.loads(attrs.get(owner.prop('adoption')) or '[]'))
        if any(current[k] != side[k] for k in ('logical', 'uuid', 'record', 'source', 'revision')):
            raise FamilyHold('endpoint_identity_changed')
        if currency.edge_content_hash(current) != currency.edge_content_hash(side):
            raise FamilyHold('endpoint_content_changed')
    except (KeyError, TypeError, json.JSONDecodeError) as exc:
        raise FamilyHold('endpoint_evidence_malformed') from exc
    endpoint = dict(uuid=side['uuid'], logical=side['logical'], record=side['record'], source=side['source'],
        revision=side['revision'], content=side['content'], current=raw['pin_current'],
        invalid_at=stamp(raw['pin_invalid']), expired_at=stamp(raw['pin_expired']),
        relations=raw['pin_relations'], retracted=raw['pin_retracted'])

    async def metadata(logicals):
        rows, _, _ = await adapter.execute_query(
            owner.schema_text('MATCH ()-[e:RELATES_TO]->() WHERE e.group_id = $group AND e.wary_committed = true '
            'AND e.wary_contract IN $contracts AND e.wary_logical_id IN $logicals '
            'AND (e.wary_assertion_group_id IS NOT NULL OR e.wary_assertion_correspondence IS NOT NULL) '
            'RETURN e.uuid AS uuid, e.wary_record_id AS record_id, e.wary_logical_id AS source_logical_id, '
            'e.wary_source_ref AS source_ref, e.wary_assertion_group_id AS assertion_group_id, '
            'e.wary_assertion_correspondence AS correspondence'), group=group,
            contracts=list(eligibility['contracts']), logicals=sorted(logicals))
        return [dict(r) for r in rows]
    try:
        logicals = {f['logical'] for f in expected['source_families']}
        first = await metadata(logicals)
        mapping, _ = assertion_reader.resolve_entries(first)
        expanded = logicals | {lid for entry in mapping.values() for lid in entry['source_logical_ids']}
        meta = first if expanded == logicals else await metadata(expanded)
        mapping, hosts = assertion_reader.resolve_entries(meta)
        for entry in mapping.values():
            if any(hosts.get(w['edge_uuid']) != entry for w in entry['witnesses']):
                raise FamilyHold('family_correspondence_witness_missing')
        args = dict(group=group, contracts=list(eligibility['contracts']), logicals=sorted(expanded),
                    kind=eligibility['kind'], before=eligibility['before'], history=eligibility['history'])
        scope = eligibility['scope']
        if scope is not None:
            args.update(project_uuids=scope['ids'], project_names=scope['names'])
        extra = ''
        if eligibility['kinds'] is not None:
            args['kinds'] = list(eligibility['kinds'])
            extra += ' AND e.name IN $kinds'
        if eligibility['subject_uuid'] is not None:
            args['subject_uuid'] = eligibility['subject_uuid']
            extra += ' AND endNode(e).uuid = $subject_uuid'
        candidates, _, _ = await adapter.execute_query(
            'MATCH (:Entity)-[e:RELATES_TO]->(:Entity) WHERE ' +
            canonical_search.eligibility(history=eligibility['history'], scope=scope) + extra +
            owner.schema_text(' AND e.wary_logical_id IN $logicals RETURN ') + edge_return + ' ORDER BY e.uuid', **args)
        family_by_content = {}
        def render(e): return dict(records.claim(e), rerank_score=None)
        for candidate in candidates:
            seed = render(get_entity_edge_from_record(candidate, driver.provider))
            grouped = await assertion_reader.read_grouped(adapter, group, [seed], contracts=eligibility['contracts'],
                render=render, limit=1, history=eligibility['history'], kind=eligibility['kind'],
                before=eligibility['before'], scope=scope, kinds=eligibility['kinds'],
                subject_uuid=eligibility['subject_uuid'])
            if len(grouped['assertions']) != 1:
                raise FamilyHold('family_changed_during_snapshot')
            family = _canonical_unit(grouped['assertions'][0])
            family_by_content[json.dumps(family, sort_keys=True, ensure_ascii=False, default=str)] = family
        family = [family_by_content[k] for k in sorted(family_by_content)]
        # Preserve exact validated host values, including the observed absence of metadata.
        meta.sort(key=lambda r: r['uuid'])
    except FamilyHold:
        raise
    except assertion_reader.AssertionCorrespondenceError as exc:
        raise FamilyHold('family_correspondence_invalid') from exc
    except (TypeError, KeyError, ValueError) as exc:
        raise FamilyHold('family_evidence_malformed_or_unreadable') from exc
    return dict(endpoint=endpoint, family=family, metadata=meta, registry_digest=actual_registry)
