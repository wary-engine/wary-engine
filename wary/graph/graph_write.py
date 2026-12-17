"""Shared graph writer for entities and edges.

There is one graph: extraction layers exist to divide extraction scope rather than restrict graph
connectivity. Multiple layers route through this module to normalize names, resolve shared labels,
and persist validated EntityNode/EntityEdge objects. Layers keep their own prompts, edge kinds, and contract names.

What it does, the steps every layer repeated:
  node(): canonical name -> key (records.entity_key, or the layer's own key parts) -> shared resolution
          (records.resolve_shared, for shared labels) -> save once with bookkeeping and validated attributes.
  edge(): save once with its embedding, then confirm it is in the graph.

A thing's properties are Graphiti's native attributes, stored as plain node properties
(graphiti_core nodes.py:570-572). Declared entity fields retain their model validation; additional named
properties can use Neo4j primitive values without first changing every entity type.

Ids never move: they come from records.ident / records.entity_key exactly as each layer made them before.
No model call. Graph writes happen only when a layer calls node() or edge().
"""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import sys

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner

from wary.graph import records

# Graphiti's own fields on a node and an edge (graphiti_core nodes.py / edges.py save and read-back). An attribute
# with one of these names would either be dropped (nodes.py keeps the core value) or overwrite it (the driver
# operations path), so neither is allowed.
CORE_NODE = frozenset('uuid name name_embedding group_id summary created_at labels'.split())
CORE_EDGE = frozenset('uuid source_node_uuid target_node_uuid name fact fact_embedding group_id episodes created_at '
                      'expired_at valid_at invalid_at reference_time'.split())
BOOKKEEPING = owner.PROP_PREFIX  # Wary's own bookkeeping (wary_contract, wary_scope, wary_evidence, ...): never a property


class AttributeRefused(ValueError):
    """A reserved attribute name or a value Neo4j cannot store."""


class AttributeConflict(AttributeRefused):
    """An existing identity has incompatible content; a reviewed correction is required."""

    def __init__(self, message: str, *, details: dict | None = None):
        self.details = details or {}
        super().__init__(message + (': ' + json.dumps(self.details, ensure_ascii=False, default=str)
                                    if self.details else ''))


def _primitive(value) -> bool:
    if isinstance(value, (str, int, float, bool)):
        return True
    return isinstance(value, list) and all(isinstance(v, (str, int, float, bool)) for v in value) \
        and len({type(v) for v in value}) <= 1


def attributes(label: str, values: dict | None, core=CORE_NODE) -> dict:
    """Validate native properties, including any fields declared on the entity type."""
    if not values:
        return {}
    from wary.extract import memory_model
    if not isinstance(values, dict) or any(not isinstance(k, str) or not k.strip() for k in values):
        raise AttributeRefused(f'{label}: attribute names must be nonempty strings')
    bad = sorted(k for k in values if k in core or k.startswith(BOOKKEEPING))
    if bad:
        raise AttributeRefused(f'{label}: reserved attribute names {bad}')
    model = memory_model.ENTITY_TYPES.get(label)
    declared = set(getattr(model, 'model_fields', {}) or {})
    if model is None:
        raise AttributeRefused(f'{label}: unknown entity type')
    unstorable = sorted(k for k, v in values.items() if not _primitive(v))
    if unstorable:
        raise AttributeRefused(f'{label}: {unstorable} are not a string, number, boolean or list of one of those')
    model(**{k: v for k, v in values.items() if k in declared})
    return dict(values)


def attribute_evidence(domain: dict, extra: dict | None) -> dict:
    """Validate the adapter's checked native provenance, not a second model's account of the property.

    Empty legacy payloads remain valid. Source substring checking belongs to the adapter, which has the native body;
    this writer requires its source/message identity and exact quoted evidence for every supplied domain field.
    """
    text = (extra or {}).get(owner.prop('attribute_evidence'))
    if text is None:
        if domain:
            raise AttributeRefused(owner.schema_text('domain attributes require wary_attribute_evidence'))
        return {}
    try:
        evidence = json.loads(text)
    except (TypeError, ValueError):
        raise AttributeRefused(owner.schema_text('wary_attribute_evidence must be a JSON object')) from None
    if not isinstance(evidence, dict) or set(evidence) != set(domain):
        raise AttributeRefused(owner.schema_text('wary_attribute_evidence must name exactly the supplied domain attributes'))
    for field, spans in evidence.items():
        if not isinstance(spans, list) or not spans:
            raise AttributeRefused(f'{field}: native attribute evidence must be a nonempty list')
        for span in spans:
            if not isinstance(span, dict) or any(not isinstance(span.get(k), str) or not span[k].strip()
                                               for k in ('source_ref', 'native_id', 'quote')):
                raise AttributeRefused(f'{field}: attribute evidence requires source_ref, native_id and quote')
            if span.get('role', 'user') != 'user' or span.get('match', 'exact') != 'exact':
                raise AttributeRefused(f'{field}: attribute evidence must be an exact user quotation')
    return evidence


def binding_receipts(text) -> list[dict]:
    """Only explicit binding decision receipts have additive node-bookkeeping semantics."""
    if text is None:
        return []
    try:
        receipts = json.loads(text)
    except (TypeError, ValueError):
        raise AttributeRefused(owner.schema_text('wary_entity_bindings must be a JSON receipt list')) from None
    if not isinstance(receipts, list):
        raise AttributeRefused(owner.schema_text('wary_entity_bindings must be a JSON receipt list'))
    for receipt in receipts:
        if (not isinstance(receipt, dict) or any(not isinstance(receipt.get(k), str) or not receipt[k]
                for k in ('manifest_digest', 'source_digest', 'source_ref', 'resolved_uuid', 'resolved_label'))
                or receipt.get('resolution') not in ('reuse', 'distinct', 'unresolved')
                or not isinstance(receipt.get('evidence'), list) or not receipt['evidence']):
            raise AttributeRefused(owner.schema_text('wary_entity_bindings contains an unpinned decision receipt'))
    return receipts


def existing_property_additions(label, uuid, stored, properties, evidence, receipts=()):
    """Pure existing-node merge, after attributes/evidence/receipts validation.

    Keeps unknown stored fields; returns only missing/equal-value witness additions
    and refuses unequal values. Both ordinary node writes and reviewed plan
    preparation must validate incoming payloads with the shared helpers first.
    """
    additions = {}
    try:
        old_evidence = json.loads(stored.get(owner.prop('attribute_evidence')) or '{}')
        if not isinstance(old_evidence, dict):
            raise ValueError('not an object')
    except (TypeError, ValueError):
        raise AttributeConflict(f'{label} {uuid}: stored attribute evidence is not a JSON object') from None
    for k, value in properties.items():
        if k in (owner.prop('attribute_evidence'), owner.prop('entity_bindings')):
            continue  # Exact new native evidence is unioned below, without replacing earlier support.
        if value is None:
            continue
        old = stored.get(k)
        if old is None:
            additions[k] = value
        elif old != value and k == owner.prop('aliases') and isinstance(old, list) and isinstance(value, list):
            cleaned = records.clean_aliases(stored.get('name') or '', [*old, *value])
            if cleaned != old:
                additions[k] = cleaned
        elif old != value and k == owner.prop('roles') and isinstance(old, list) and isinstance(value, list):
            additions[k] = old + [v for v in value if v not in old]
        elif old != value and k not in (owner.prop('contract'), owner.prop('scope')):
            raise AttributeConflict(f'{label} {uuid}: conflicting attribute {k}', details=dict(
                field=k, stored=old, incoming=value, stored_evidence=old_evidence.get(k, []),
                incoming_evidence=evidence.get(k, [])))
    if evidence:
        combined = dict(old_evidence)
        for k, spans in evidence.items():
            prior = combined.get(k, [])
            if not isinstance(prior, list):
                raise AttributeConflict(f'{label} {uuid}: stored {k} evidence is not a list')
            combined[k] = prior + [s for s in spans if s not in prior]
        if combined != old_evidence:
            additions[owner.prop('attribute_evidence')] = json.dumps(combined, ensure_ascii=False)
    if receipts:
        previous = binding_receipts(stored.get(owner.prop('entity_bindings')))
        combined = previous + [r for r in receipts if r not in previous]
        if combined != previous:
            additions[owner.prop('entity_bindings')] = json.dumps(combined, ensure_ascii=False, sort_keys=True)
    return additions


async def node(driver, embedder, group: str, *, name: str, label: str, contract: str, scope: str = 'shared',
               ref: str = '', key: tuple | None = None, resolve: bool = True, attrs: dict | None = None,
               extra: dict | None = None, now: datetime, uuid: str | None = None,
               _validate_only: bool = False) -> dict:
    """The node for a thing, saved once. key: the layer's own key parts when it has them (artifacts keys a document by
    its id); otherwise records.entity_key(ref, label, name). resolve: map onto an existing shared node Graphiti's matcher
    would merge with (records.resolve_shared), for shared labels. extra: wary_-prefixed bookkeeping only.
    uuid: an already resolved projection identity, never re-keyed. Existing properties are retained; supported
    missing values are added, unequal domain values are refused. wary_contract/wary_scope describe the original writer
    and are retained when another layer reuses the node. wary_roles is additive, as in records.project.
    Returns dict(uuid, name, created)."""
    from graphiti_core.nodes import EntityNode
    # Validate before resolution too: resolve_shared can persist a fuller spelling/alias.
    domain = attributes(label, attrs)
    if extra and any(not k.startswith(BOOKKEEPING) for k in extra):
        raise AttributeRefused(owner.schema_text(f'{label}: extra holds bookkeeping only (wary_...), got {sorted(extra)}'))
    if extra and any(v is not None and not _primitive(v) for v in extra.values()):
        raise AttributeRefused(f'{label}: bookkeeping values must be Neo4j primitives')
    evidence = attribute_evidence(domain, extra)
    receipts = binding_receipts((extra or {}).get(owner.prop('entity_bindings')))
    if receipts and resolve:
        raise AttributeRefused('Explicitly bound nodes require resolve=False')
    properties = owner.schema_dict(domain, **(extra or {}), wary_scope=scope, wary_contract=contract)
    raw_shown = records.canonical_name(label, name)
    computed_uuid = uuid or records.ident(group, 'entity', *(key or records.entity_key(ref, label, raw_shown)))
    shown = records.scoped_artifact_name(ref, raw_shown) if label == 'Artifact' and scope == ref and ref else raw_shown
    if shown != raw_shown:
        aliases = records.clean_aliases(shown, [*(properties.get(owner.prop('aliases')) or []), raw_shown])
        if aliases:
            properties[owner.prop('aliases')] = aliases
    entity = dict(uuid=computed_uuid, name=shown, label=label, scope=scope)
    if any(r['resolved_uuid'] != entity['uuid'] or r['resolved_label'] != label for r in receipts):
        raise AttributeRefused('Entity binding receipt does not match the node identity/type')
    if _validate_only and resolve:
        raise AttributeRefused('Node preflight requires a precomputed identity and resolve=False')
    if resolve:
        remap, _ = await records.resolve_shared(driver, group, [entity], embedder)
        if entity['uuid'] in remap:
            entity['uuid'], entity['name'] = remap[entity['uuid']]
    if await records.existing(driver, group, [entity['uuid']]):
        rows, _, _ = await driver.execute_query(
            'MATCH (n:Entity {uuid: $uuid, group_id: $group}) RETURN properties(n) AS props, labels(n) AS labels',
            uuid=entity['uuid'], group=group)
        if len(rows) != 1 or label not in rows[0]['labels']:
            raise AttributeConflict(f'{label} {entity["uuid"]}: existing identity has incompatible labels')
        stored = rows[0]['props']
        additions = existing_property_additions(label, entity['uuid'], stored, properties, evidence, receipts)
        if additions and not _validate_only:
            # Patch only supported additions; saving a reconstructed EntityNode would drop unrelated properties.
            await driver.execute_query('MATCH (n:Entity {uuid: $uuid, group_id: $group}) SET n += $additions',
                                       uuid=entity['uuid'], group=group, additions=additions)
        return dict(uuid=entity['uuid'], name=stored.get('name', entity['name']), created=False)
    if _validate_only:
        return dict(uuid=entity['uuid'], name=entity['name'], created=True)
    n = EntityNode(uuid=entity['uuid'], name=entity['name'], group_id=group, labels=[label], created_at=now,
                   summary='', attributes=properties)
    await n.generate_name_embedding(embedder)
    await n.save(driver)
    return dict(uuid=entity['uuid'], name=entity['name'], created=True)


async def preflight_nodes(driver, group: str, planned: list[dict]) -> set[str]:
    """Validate all precomputed node payloads, including conflicts within the batch, without writes/embeddings.

    Entries use node() kwargs and require uuid. Domain and bookkeeping checks are the same code as the actual save.
    Call under the writer lease before creating any semantic objects; this is not a transaction across later saves.
    """
    found, seen = set(), {}
    for entry in planned:
        if not entry.get('uuid'):
            raise AttributeRefused('Node preflight requires explicit UUIDs')
        payload = dict(entry)
        payload['resolve'] = False
        payload['_validate_only'] = True
        payload.setdefault('now', datetime.now())
        result = await node(driver, None, group, **payload)
        if not result['created']:
            found.add(entry['uuid'])
        properties = dict(entry.get('attrs') or {}, **(entry.get('extra') or {}))
        prior = seen.setdefault(entry['uuid'], dict(label=entry['label'], properties={}))
        if prior['label'] != entry['label']:
            raise AttributeConflict(f'{entry["uuid"]}: planned nodes have incompatible labels')
        for k, value in properties.items():
            if (k in prior['properties'] and prior['properties'][k] != value
                    and k not in (owner.prop('contract'), owner.prop('scope'), owner.prop('roles'), owner.prop('aliases'),
                                  owner.prop('attribute_evidence'), owner.prop('entity_bindings'))):
                raise AttributeConflict(f'{entry["uuid"]}: planned nodes conflict in {k}',
                                        details=dict(field=k, stored=prior['properties'][k], incoming=value))
            prior['properties'][k] = value
    return found


def edge_attributes(name: str, values: dict) -> None:
    bad = sorted(k for k in values if k in CORE_EDGE)
    if bad:
        raise AttributeRefused(f'{name}: reserved edge attribute names {bad}')
    bad = sorted(k for k, v in values.items() if v is not None and not _primitive(v))
    if bad:
        raise AttributeRefused(f'{name}: {bad} are not Neo4j primitives; encode maps as JSON text first')


def typed_edge_attributes(name: str, values: dict) -> dict:
    """Validate explicit domain fields against the existing edge model."""
    from wary.extract import memory_model
    model = memory_model.EDGE_TYPES.get(name)
    if not isinstance(values, dict) or not values or model is None or any(not isinstance(v, str) for v in values.values()):
        raise AttributeRefused(f'{name}: declared scalar text edge fields required')
    bad = sorted(k for k in values if k in CORE_EDGE or k.startswith(BOOKKEEPING)
                 or k not in model.model_fields)
    if bad:
        raise AttributeRefused(f'{name}: undeclared or reserved edge fields {bad}')
    edge_attributes(name, values)
    try:
        checked = model(**values).model_dump(exclude_unset=True)
    except ValueError as exc:
        raise AttributeRefused(f'{name}: invalid declared edge field value') from exc
    if checked != values:
        raise AttributeRefused(f'{name}: edge field value would be coerced')
    return dict(values)


def check_edge(row: dict, planned: dict, ignored_attributes=()) -> None:
    """An existing edge must retain the planned meaning, endpoints, evidence and supplied time fields."""
    for k in ('source', 'target', 'name', 'fact', 'episodes'):
        if row.get(k) != planned.get(k):
            raise AttributeConflict(f'{planned["name"]} {planned["uuid"]}: existing edge differs in {k}', details=dict(
                field=k, stored=row.get(k), incoming=planned.get(k),
                stored_evidence=row['props'].get(owner.prop('evidence')), incoming_evidence=planned['attributes'].get(owner.prop('evidence'))))
    for k in ('valid_at', 'reference_time', 'invalid_at'):
        expected = planned.get(k)
        actual = row.get(k)
        if expected is not None and actual != expected:
            raise AttributeConflict(f'{planned["name"]} {planned["uuid"]}: existing edge differs in {k}',
                                    details=dict(field=k, stored=actual, incoming=expected))
    for k, value in planned['attributes'].items():
        if k not in ignored_attributes and row['props'].get(k) != value:
            raise AttributeConflict(f'{planned["name"]} {planned["uuid"]}: existing edge differs in attribute {k}',
                                    details=dict(field=k, stored=row['props'].get(k), incoming=value))


async def preflight_edges(driver, group: str, planned: list[dict], ignored_attributes=()) -> set[str]:
    """Read/validate every already-stored planned edge before a projection creates any objects. No writes."""
    by_id = {}
    for e in planned:
        if e.get('source') == e.get('target'):
            raise AttributeRefused(f'{e["name"]} {e["uuid"]}: self-loop RELATES_TO edge refused ({e.get("source")} -> {e.get("target")})')
        edge_attributes(e['name'], e['attributes'])
        if e['uuid'] in by_id:
            previous = by_id[e['uuid']]
            fields = ('source', 'target', 'name', 'fact', 'episodes', 'valid_at', 'reference_time', 'invalid_at', 'attributes')
            if any(previous.get(k) != e.get(k) for k in fields):
                raise AttributeConflict(f'planned edges with one UUID have incompatible content: {e["uuid"]}',
                    details=dict(stored_evidence=previous['attributes'].get(owner.prop('evidence')),
                                 incoming_evidence=e['attributes'].get(owner.prop('evidence'))))
        by_id[e['uuid']] = e
    if not planned:
        return set()
    rows, _, _ = await driver.execute_query(
        'MATCH (s)-[e:RELATES_TO {group_id: $group}]->(t) WHERE e.uuid IN $uuids RETURN e.uuid AS uuid, '
        's.uuid AS source, t.uuid AS target, e.name AS name, e.fact AS fact, e.episodes AS episodes, '
        'e.valid_at AS valid_at, e.reference_time AS reference_time, e.invalid_at AS invalid_at, properties(e) AS props',
        group=group, uuids=[e['uuid'] for e in planned])
    seen = set()
    for row in rows:
        if row['uuid'] in seen:
            raise AttributeConflict(f'duplicate existing edge {row["uuid"]}')
        seen.add(row['uuid'])
        check_edge(row, by_id[row['uuid']], ignored_attributes)
    return seen


async def edge(driver, embedder, group: str, *, uuid: str, source: str, target: str, name: str, fact: str,
               attributes: dict, now: datetime, valid_at: datetime | None = None,
               reference_time: datetime | None = None, episodes: list | None = None,
               fact_embedding: list | None = None, ignored_attributes=(), invalid_at: datetime | None = None) -> bool:
    """The edge, saved once with its embedding. attributes: the layer's wary_ bookkeeping and act attributes, as before.
    Returns True when written, False when it already existed. Raises if it is not in the graph after saving."""
    from graphiti_core.edges import EntityEdge
    if valid_at is None:
        raise AttributeRefused(f'{name} {uuid}: valid_at is required and must not fall back to ingestion time')
    if source == target:
        raise AttributeRefused(f'{name} {uuid}: self-loop RELATES_TO edge refused ({source} -> {target})')
    edge_attributes(name, attributes)
    ref_at = reference_time or valid_at
    if await records.existing(driver, group, [uuid]):
        found = await preflight_edges(driver, group, [dict(uuid=uuid, source=source, target=target, name=name,
            fact=fact, episodes=episodes or [], valid_at=valid_at, reference_time=ref_at,
            invalid_at=invalid_at, attributes=attributes)], ignored_attributes)
        if uuid not in found:
            raise AttributeConflict(f'{name} {uuid}: existing identity is not a RELATES_TO edge')
        return False
    e = EntityEdge(uuid=uuid, group_id=group, source_node_uuid=source, target_node_uuid=target, name=name, fact=fact,
                   episodes=episodes or [], created_at=now, valid_at=valid_at, reference_time=ref_at,
                   invalid_at=invalid_at, attributes=attributes, fact_embedding=fact_embedding)
    if not e.fact_embedding:
        await e.generate_embedding(embedder)
    await e.save(driver)
    if not await records.existing(driver, group, [uuid]):
        raise RuntimeError(f'{name} {source} -> {target} not in the graph after writing')
    return True
