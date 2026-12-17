"""Pure preparation of reviewed, native-source-pinned subject correspondence.

No names are matched, no graph is written and no extraction switch is changed.
The existing repair executor may consume a ready plan's explicit UUID groups.
Original node/edge snapshots and all evidence remain in the manifest/receipts.
"""
from __future__ import annotations

import copy
import json
from collections import deque
from pathlib import Path

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.extract import entity_binding as eb
from wary.intake import owner

CONTRACT = owner.contract('concept-correspondence-1')
RESOLUTIONS = ('same', 'part', 'related', 'distinct', 'unresolved')
HISTORY_PROPERTY = owner.prop('concept_correspondence')


class CorrespondenceRefused(ValueError):
    pass


def stored_history(properties: dict) -> list[dict]:
    """Read prior reviewed identity receipts, not arbitrary aliases or fresh model proposals."""
    if HISTORY_PROPERTY not in properties:
        return []
    try:
        entries = json.loads(properties[HISTORY_PROPERTY])
    except (TypeError, ValueError) as exc:
        raise CorrespondenceRefused('Malformed stored correspondence history') from exc
    if not isinstance(entries, list):
        raise CorrespondenceRefused('Correspondence history must be a JSON-text array')
    seen = set()
    for entry in entries:
        if (not isinstance(entry, dict) or not entry.get('ruling_id') or entry['ruling_id'] in seen
                or entry.get('resolution') not in RESOLUTIONS or not entry.get('group')
                or not entry.get('evidence') or not entry.get('subjects')):
            raise CorrespondenceRefused('Invalid or duplicate stored ruling identity')
        _check_seal(entry, 'entry_digest')
        subjects = entry['subjects']
        if (not isinstance(subjects, list) or len(subjects) < 2
                or any(not isinstance(s, dict) or not s.get('uuid') or not s.get('name') for s in subjects)
                or len({s['uuid'] for s in subjects}) != len(subjects)
                or (entry['resolution'] == 'same' and entry.get('survivor_uuid') not in {s['uuid'] for s in subjects})):
            raise CorrespondenceRefused('Stored correspondence lacks exact subject identities')
        seen.add(entry['ruling_id'])
    return entries


def history_mapping(entries: list[dict], group: str, mapping: dict | None = None) -> dict:
    """Resolve immutable historical identity chains and refuse contradictions before effects/reuse.

    A new explicit mapping can join earlier canonicals; their original receipt
    endpoints remain unchanged. Cycles, incompatible terminal choices and any
    prior nonmerge collapsed by the resulting chain require review.
    """
    unique, links = {}, {}
    for entry in entries:
        # Reuse exactly the same stored-receipt validation at read and preparation.
        stored_history({HISTORY_PROPERTY: json.dumps([entry])})
        if entry['group'] != group:
            raise CorrespondenceRefused('Stored correspondence belongs to another group')
        previous = unique.get(entry['ruling_id'])
        if previous is not None and previous != entry:
            raise CorrespondenceRefused('Inherited ruling ID has conflicting correspondence content')
        unique[entry['ruling_id']] = entry
        for subject in entry['subjects']:
            links.setdefault(subject['uuid'], set())
            if entry['resolution'] == 'same' and subject['uuid'] != entry['survivor_uuid']:
                links[subject['uuid']].add(entry['survivor_uuid'])
    for old, new in (mapping or {}).items():
        if old != new:
            links.setdefault(old, set()).add(new)
            links.setdefault(new, set())
    terminals, visiting = {}, set()

    def terminal(uid):
        if uid in visiting:
            raise CorrespondenceRefused('Historical canonical identity cycle requires review')
        if uid not in terminals:
            visiting.add(uid)
            targets = {terminal(target) for target in links.get(uid, ())}
            visiting.remove(uid)
            if len(targets) > 1:
                raise CorrespondenceRefused('Historical canonical-choice conflict requires review')
            terminals[uid] = next(iter(targets)) if targets else uid
        return terminals[uid]

    for uid in links:
        terminal(uid)
    for entry in unique.values():
        if entry['resolution'] != 'same':
            targets = [terminal(s['uuid']) for s in entry['subjects']]
            if len(set(targets)) != len(targets):
                raise CorrespondenceRefused('Historical nonmerge-component conflict: ' + entry['ruling_id'])
    return {uid: target for uid, target in terminals.items() if uid != target}


def reviewed_keys(properties: dict, group: str) -> dict:
    """Only exact reviewed identity keys resolving to this live canonical can be reused.

    Member names remain useful discovery evidence. They do not establish that a
    later source with a different native/key identity denotes the same referent.
    """
    entries = stored_history(properties)
    mapping = history_mapping(entries, group)
    uid = properties['uuid']
    if mapping.get(uid, uid) != uid:
        raise CorrespondenceRefused('Stored node is not the terminal reviewed canonical identity')
    return {s['uuid']:uid for entry in entries if entry['resolution'] == 'same'
            for s in entry['subjects'] if mapping.get(s['uuid'], s['uuid']) == uid}


def _seal(row, field):
    return dict(row, **{field: eb._digest(row)})


def _check_seal(row, field):
    if row.get(field) != eb._digest({k: v for k, v in row.items() if k != field}):
        raise CorrespondenceRefused(f'{field} changed')


def make_manifest(group: str, nodes: list[dict], sources: dict[str, list[dict]],
                  relationships: list[dict] | None = None) -> dict:
    """Pin exact graph inventory and selected native messages; caller supplies real snapshots."""
    if not isinstance(group, str) or not group or not nodes or not sources:
        raise CorrespondenceRefused('Group, node inventory and native sources are required')
    seen = set()
    for node in nodes:
        props = node.get('properties') or {}
        uid = node.get('uuid')
        if (not isinstance(uid, str) or not uid or uid in seen or props.get('uuid') != uid
                or props.get('group_id') != group or not props.get('name') or not props.get(owner.prop('scope'))
                or not node.get('labels') or any(not isinstance(v, str) for v in node['labels'])):
            raise CorrespondenceRefused('Nodes require unique UUIDs and exact group/name/scope/labels')
        seen.add(uid)
    pins = {ref: dict(source_ref=ref, source_digest=eb.source_digest(ref, messages),
                      source_native_ids=[m.get('id') or m.get('native_id') for m in messages])
            for ref, messages in sorted(sources.items())}
    edges = copy.deepcopy(relationships or [])
    edge_ids = set()
    for edge in edges:
        if (not edge.get('uuid') or edge['uuid'] in edge_ids or not edge.get('type')
                or not edge.get('source') or not edge.get('target')):
            raise CorrespondenceRefused('Relationships require unique UUID/type/endpoints')
        edge_ids.add(edge['uuid'])
    return _seal(dict(contract=CONTRACT, group=group, nodes=sorted(copy.deepcopy(nodes), key=lambda n: n['uuid']),
                      sources=pins, relationships=sorted(edges, key=lambda e: e['uuid'])), 'manifest_digest')


def validate_manifest(manifest: dict, sources: dict[str, list[dict]]) -> dict:
    _check_seal(manifest, 'manifest_digest')
    if manifest.get('contract') != CONTRACT:
        raise CorrespondenceRefused('Unknown correspondence contract')
    selected = {}
    try:
        for ref, pin in manifest['sources'].items():
            selected[ref] = eb.pinned_messages(pin, sources[ref])
    except (KeyError, eb.BindingRefused) as exc:
        raise CorrespondenceRefused(f'Native source changed or missing: {exc}') from exc
    rebuilt = make_manifest(manifest['group'], manifest['nodes'], selected, manifest['relationships'])
    if rebuilt != manifest:
        raise CorrespondenceRefused('Inventory is not its validated representation')
    return {node['uuid']: node for node in manifest['nodes']}


def _evidence(evidence: list[dict], manifest: dict, sources: dict[str, list[dict]], decided_by: str) -> list[dict]:
    spans = []
    for e in evidence:
        ref, native_id, quote = e.get('source_ref'), e.get('native_id'), e.get('quote')
        if ref not in manifest['sources'] or not isinstance(quote, str) or not quote:
            raise CorrespondenceRefused('Ruling requires a pinned native source and nonempty exact quote')
        selected = eb.pinned_messages(manifest['sources'][ref], sources[ref])
        by_id, _ = eb._native(selected)
        message = by_id.get(native_id)
        if message is None:
            raise CorrespondenceRefused('Ruling native message is absent from the pinned source')
        text = message.get('text') or ''
        start = e.get('start')
        if start is None:
            if text.count(quote) != 1:
                raise CorrespondenceRefused('Quote must be unique or supply its exact character offset')
            start = text.index(quote)
        if type(start) is not int or start < 0 or text[start:start + len(quote)] != quote:
            raise CorrespondenceRefused('Ruling quote/character span does not match its native source')
        if owner.is_owner_name(decided_by) and message.get('role') != 'user':
            raise CorrespondenceRefused(f'An owner ({decided_by}) ruling must cite a native user turn')
        span = dict(source_ref=ref, source_digest=eb.source_digest(ref, [message]),
                    native_id=native_id, role=message.get('role'), start=start, end=start + len(quote), quote=quote)
        if span not in spans:
            spans.append(span)
    if not spans:
        raise CorrespondenceRefused('A reviewed correspondence cannot lack evidence')
    return sorted(spans, key=lambda e: (e['source_ref'], e['native_id'], e['start']))


def prepare_decision(manifest: dict, sources: dict[str, list[dict]], *, subjects: list[str], resolution: str,
                     scope: str, meaning: str, decided_by: str, survivor_uuid: str | None = None,
                     evidence: list[dict], part_uuid: str | None = None, whole_uuid: str | None = None) -> dict:
    nodes = validate_manifest(manifest, sources)
    if (resolution not in RESOLUTIONS or not isinstance(scope, str) or not scope.strip()
            or not isinstance(meaning, str) or not meaning.strip() or not decided_by):
        raise CorrespondenceRefused('Explicit resolution, scoped meaning and reviewer are required')
    if (len(subjects) < 2 or len(set(subjects)) != len(subjects) or set(subjects) - set(nodes)):
        raise CorrespondenceRefused('Correspondence requires distinct supplied UUIDs')
    if resolution == 'same':
        if survivor_uuid not in subjects:
            raise CorrespondenceRefused('Same decision requires one supplied survivor UUID')
    elif survivor_uuid is not None:
        raise CorrespondenceRefused('A nonmerge decision cannot select a survivor')
    if resolution == 'part':
        if len(subjects) != 2 or {part_uuid, whole_uuid} != set(subjects):
            raise CorrespondenceRefused('Part relation requires explicit part/whole direction')
    elif part_uuid is not None or whole_uuid is not None:
        raise CorrespondenceRefused('Only part correspondence can specify part/whole endpoints')
    spans = _evidence(evidence, manifest, sources, decided_by)
    # Identity derives from native ruling spans and exact scoped subjects, never extraction/run numbering.
    anchor = dict(group=manifest['group'], subjects=sorted(subjects), scope=scope,
                  evidence=[{k: e[k] for k in ('source_ref', 'native_id', 'start', 'end')} for e in spans])
    out = dict(contract=CONTRACT, ruling_id='concept:' + eb._digest(anchor), group=manifest['group'],
               manifest_digest=manifest['manifest_digest'], subjects=sorted(subjects), resolution=resolution,
               scope=scope, meaning=meaning, decided_by=decided_by, evidence=spans,
               node_snapshots=[copy.deepcopy(nodes[uid]) for uid in sorted(subjects)])
    if resolution == 'same':
        out['survivor_uuid'] = survivor_uuid
    if resolution == 'part':
        out.update(part_uuid=part_uuid, whole_uuid=whole_uuid)
    return _seal(out, 'receipt_digest')


def validate_decision(decision: dict, manifest: dict, sources: dict[str, list[dict]]) -> dict:
    _check_seal(decision, 'receipt_digest')
    rebuilt = prepare_decision(manifest, sources, **{k: decision[k] for k in
        ('subjects', 'resolution', 'scope', 'meaning', 'decided_by', 'evidence')},
        survivor_uuid=decision.get('survivor_uuid'), part_uuid=decision.get('part_uuid'), whole_uuid=decision.get('whole_uuid'))
    # Original inventory provenance stays immutable. A refreshed inventory may add sources/nodes,
    # but the exact selected node snapshots and native ruling messages must remain the same.
    refreshed = dict(rebuilt, manifest_digest=decision.get('manifest_digest'))
    refreshed = _seal({k: v for k, v in refreshed.items() if k != 'receipt_digest'}, 'receipt_digest')
    if decision != refreshed:
        raise CorrespondenceRefused('Decision changed or belongs to another pinned inventory')
    return decision


def prepare_plan(manifest: dict, sources: dict[str, list[dict]], decisions: list[dict],
                 previous: list[dict] | None = None, *,
                 retire_self_part_of_uuids: list[str] | tuple[str, ...] = ()) -> dict:
    """Return ready UUID groups or visible blockers. No executable mapping escapes a blocked plan.

    Previous receipts carry established canonical choices when new evidence joins a component.
    A refreshed inventory may add sources/nodes. Their original node snapshots and cited native
    messages must still match; changed identity snapshots require explicit review.
    """
    nodes = validate_manifest(manifest, sources)
    old = previous or []
    all_decisions = {}
    for d in [*old, *decisions]:
        validate_decision(d, manifest, sources)
        if d['ruling_id'] in all_decisions and all_decisions[d['ruling_id']] != d:
            raise CorrespondenceRefused('One native ruling has conflicting immutable receipts')
        all_decisions[d['ruling_id']] = d
    rows = sorted(all_decisions.values(), key=lambda d: d['ruling_id'])
    parent = {uid: uid for uid in nodes}

    def root(uid):
        while parent[uid] != uid:
            uid = parent[uid]
        return uid

    for d in rows:
        if d['resolution'] == 'same':
            for uid in d['subjects'][1:]:
                parent[root(uid)] = root(d['subjects'][0])
    components = {}
    for uid in nodes:
        components.setdefault(root(uid), []).append(uid)
    conflicts, groups, mapping = [], [], {}
    for members in components.values():
        if len(members) < 2:
            continue
        same = [d for d in rows if d['resolution'] == 'same' and set(d['subjects']) <= set(members)]
        # Every reviewed survivor must agree, including the earlier canonical choice.
        survivors = {d['survivor_uuid'] for d in same}
        labels = {tuple(sorted(set(nodes[uid]['labels']) - {'Entity'})) for uid in members}
        if len(survivors) != 1:
            conflicts.append(dict(kind='canonical-choice-conflict', subjects=members, decision_ids=[d['ruling_id'] for d in same]))
        if len(labels) != 1:
            conflicts.append(dict(kind='label-conflict', subjects=members,
                                  labels={uid: nodes[uid]['labels'] for uid in members}))
        if len({d['scope'] for d in same}) != 1:
            conflicts.append(dict(kind='scope-conflict', subjects=members, decision_ids=[d['ruling_id'] for d in same]))
        if len(survivors) == 1:
            survivor = next(iter(survivors))
            groups.append(dict(survivor_uuid=survivor, member_uuids=sorted(members), decision_ids=[d['ruling_id'] for d in same]))
            mapping.update({uid: survivor for uid in members if uid != survivor})
    for d in rows:
        if d['resolution'] != 'same' and len({root(uid) for uid in d['subjects']}) < len(d['subjects']):
            conflicts.append(dict(kind='nonmerge-component-conflict', resolution=d['resolution'],
                                  decision_id=d['ruling_id'], subjects=d['subjects']))
    # Project self-membership and cycles are graph meaning conflicts, never cleanup casualties.
    allowed_retire_self = set(retire_self_part_of_uuids or ())
    retired_self = []
    adjacency = {}
    for edge in manifest['relationships']:
        a, b = mapping.get(edge['source'], edge['source']), mapping.get(edge['target'], edge['target'])
        props = edge.get('properties') or {}
        name = props.get('name') or edge['type']
        if name != 'PART_OF':
            continue
        if a == b and (a, b) != (edge['source'], edge['target']):
            if edge['uuid'] in allowed_retire_self and props.get(owner.prop('contract')) == owner.contract('project'):
                retired_self.append(edge['uuid'])
                continue
            conflicts.append(dict(kind='self-PART_OF', edge_uuid=edge['uuid'], source=edge['source'], target=edge['target'],
                                  source_ref=props.get(owner.prop('source_ref')), after=a))
        adjacency.setdefault(a, []).append((b, edge))
    # Check a return path for every remapped edge. One DFS back-edge per component can miss a
    # second cycle involving the changed endpoint when an unrelated cycle already exists.
    seen_cycles = set()
    for a, outgoing in adjacency.items():
        for b, changed in outgoing:
            if a == b or not (changed['source'] in mapping or changed['target'] in mapping):
                continue
            pending, predecessor = deque([b]), {b: None}
            while pending and a not in predecessor:
                for target, edge in adjacency.get(pending.popleft(), []):
                    if target not in predecessor:
                        predecessor[target] = edge
                        pending.append(target)
            if a not in predecessor:
                continue
            trail, node = [changed], a
            while node != b:
                edge = predecessor[node]
                trail.append(edge)
                node = mapping.get(edge['source'], edge['source'])
            key = tuple(sorted(e['uuid'] for e in trail))
            if key not in seen_cycles:
                seen_cycles.add(key)
                conflicts.append(dict(kind='PART_OF-cycle', edge_uuids=[e['uuid'] for e in trail],
                                      source_refs=[(e.get('properties') or {}).get(owner.prop('source_ref')) for e in trail]))
    out_plan = dict(contract=CONTRACT, group=manifest['group'], manifest=copy.deepcopy(manifest), decisions=rows,
                    status='blocked' if conflicts else 'ready', same_groups=[] if conflicts else groups,
                    mapping={} if conflicts else mapping, nonmerges=[d for d in rows if d['resolution'] != 'same'],
                    conflicts=conflicts)
    if allowed_retire_self:
        out_plan['retired_self_part_of_uuids'] = sorted(retired_self) if not conflicts else sorted(allowed_retire_self)
    return _seal(out_plan, 'plan_digest')


def validate_plan(plan: dict, sources: dict[str, list[dict]]) -> dict:
    _check_seal(plan, 'plan_digest')
    rebuilt = prepare_plan(plan['manifest'], sources, plan['decisions'],
                           retire_self_part_of_uuids=plan.get('retired_self_part_of_uuids', ()))
    if rebuilt != plan:
        raise CorrespondenceRefused('Plan differs from its source-backed preparation')
    return plan


def _operation_inventory(manifest, sources, subjects, *, allow_person=False):
    """Reviewed effects name existing, exactly typed nodes, never a guessed name."""
    from wary.extract import memory_model
    nodes = validate_manifest(manifest, sources)
    if not subjects or len(set(subjects)) != len(subjects) or set(subjects) - set(nodes):
        raise CorrespondenceRefused('Operation requires distinct existing inventory UUIDs')
    selected = [copy.deepcopy(nodes[uid]) for uid in sorted(subjects)]
    for node in selected:
        kinds = set(node['labels']) - {'Entity'}
        allowed = set(memory_model.ENTITY_TYPES) - (set() if allow_person else {'Person'})
        if 'Entity' not in node['labels'] or len(kinds) != 1 or not kinds <= allowed:
            raise CorrespondenceRefused('Operation requires exactly one supported entity type')
    return selected


def _operation_receipt(manifest, *, operation, subjects, reviewer, evidence, **payload):
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise CorrespondenceRefused('Operation requires explicit reviewer provenance')
    # Operation identity follows native witnesses and exact targets/fields, not a
    # run number or reviewer name. A changed reading of the same witness conflicts.
    anchor = dict(group=manifest['group'], operation=operation,
                  subjects=sorted(n['uuid'] for n in subjects),
                  fields=sorted(payload.get('attributes', {})),
                  source_uuid=payload.get('source_uuid'), target_uuid=payload.get('target_uuid'),
                  evidence=[{k: e[k] for k in ('source_ref', 'native_id', 'start', 'end', 'edge_uuid') if k in e}
                            for e in evidence])
    return _seal(dict(contract=CONTRACT, operation_id='operation:' + eb._digest(anchor),
        operation=operation, group=manifest['group'], manifest_digest=manifest['manifest_digest'],
        reviewer=reviewer, evidence=evidence, node_snapshots=subjects, **payload), 'receipt_digest')


def _property_evidence(spans, manifest, sources, reviewer, target_uuid):
    """Keep exact native spans distinct when they cite different pinned graph edges."""
    checked = []
    for span in spans:
        for evidence in _evidence([span], manifest, sources, reviewer):
            evidence['match'] = 'exact'
            if 'edge_uuid' in span:
                edge_uuid = span['edge_uuid']
                edges = [edge for edge in manifest['relationships'] if edge['uuid'] == edge_uuid]
                if len(edges) != 1:
                    raise CorrespondenceRefused('Property origin requires one pinned edge')
                edge = edges[0]
                props = edge.get('properties') or {}
                episodes = props.get('episodes', [])
                if (edge['type'] != 'RELATES_TO' or props.get('uuid') != edge_uuid
                        or props.get('group_id') != manifest['group']
                        or target_uuid not in (edge['source'], edge['target'])
                        or not isinstance(props.get('fact'), str) or not props['fact']
                        or not isinstance(episodes, list)
                        or any(not isinstance(uid, str) or not uid for uid in episodes)):
                    raise CorrespondenceRefused('Property origin requires an exact group edge, fact, episodes and target endpoint')
                try:
                    cited = json.loads(props.get(owner.prop('evidence')) or '[]')
                except (TypeError, ValueError) as exc:
                    raise CorrespondenceRefused('Property origin has malformed edge evidence') from exc
                if not isinstance(cited, list) or any(not isinstance(e, dict) for e in cited):
                    raise CorrespondenceRefused('Property origin has malformed edge evidence')
                episode_ids = [*episodes, *(e['episode'] for e in cited if e.get('episode'))]
                if any(not isinstance(uid, str) or not uid for uid in episode_ids):
                    raise CorrespondenceRefused('Property origin has malformed episode citations')
                # The edge is the source of truth for its fact and citations;
                # keep the stable reference rather than another copy of both.
                evidence.update(origin_kind='edge_extraction', edge_uuid=edge_uuid)
            if evidence not in checked:
                checked.append(evidence)
    if not checked:
        raise CorrespondenceRefused('A reviewed correspondence cannot lack evidence')
    return sorted(checked, key=lambda e: (e['source_ref'], e['native_id'], e['start'], e.get('edge_uuid', '')))


def prepare_property_operation(manifest, sources, *, target_uuid, attributes, attribute_evidence, reviewer):
    """Seal a reviewed field patch; this is neither a write nor execution authority.

    The executor uses the shared writer's additive/conflict rules against its full
    current before-image. Native quote checking here does not establish the field's
    semantic reading; the named reviewer owns that reading.
    """
    from wary.graph import graph_write
    nodes = _operation_inventory(manifest, sources, [target_uuid], allow_person=True)
    label = next(iter(set(nodes[0]['labels']) - {'Entity'}))
    try:
        values = graph_write.attributes(label, attributes)
        if not values or not isinstance(attribute_evidence, dict) or set(attribute_evidence) != set(values):
            raise CorrespondenceRefused('Property operation requires values and evidence for exactly those fields')
        checked = {field: _property_evidence(spans, manifest, sources, reviewer, target_uuid)
                   for field, spans in attribute_evidence.items()}
        graph_write.attribute_evidence(values, owner.schema_dict(wary_attribute_evidence=json.dumps(checked, ensure_ascii=False)))
    except graph_write.AttributeRefused as exc:
        raise CorrespondenceRefused(str(exc)) from exc
    evidence = sorted({(e['source_ref'], e['native_id'], e['start'], e['end'], e.get('edge_uuid', '')):e
                       for spans in checked.values() for e in spans}.values(),
                      key=lambda e: (e['source_ref'], e['native_id'], e['start'], e.get('edge_uuid', '')))
    return _operation_receipt(manifest, operation='property_patch', subjects=nodes,
        reviewer=reviewer, evidence=evidence, target_uuid=target_uuid, label=label,
        attributes=values, attribute_evidence=checked)


def prepare_retitle_operation(manifest, sources, *, target_uuid, new_name, meaning, evidence, reviewer):
    """Seal a reviewed rename of an existing non-Person node; preserves prior name in aliases."""
    nodes = _operation_inventory(manifest, sources, [target_uuid])
    old_name = nodes[0]['properties']['name']
    if not isinstance(new_name, str) or not new_name.strip() or new_name != new_name.strip():
        raise CorrespondenceRefused('Retitle requires a trimmed nonempty new_name')
    if new_name == old_name:
        raise CorrespondenceRefused('Retitle new_name must differ from current name')
    if not isinstance(meaning, str) or not meaning.strip():
        raise CorrespondenceRefused('Retitle requires an explicit meaning')
    native = _evidence(evidence, manifest, sources, reviewer)
    return _operation_receipt(manifest, operation='retitle_node', subjects=nodes,
        reviewer=reviewer, evidence=native, target_uuid=target_uuid,
        old_name=old_name, new_name=new_name, meaning=meaning.strip())


def prepare_part_operation(manifest, sources, *, source_uuid, target_uuid, evidence,
                           structural_witnesses=(), structural_sources=None, reviewer):
    """Reviewed directed containment: Artifact-to-Artifact or Entity-to-Project/Topic."""
    import hashlib
    nodes = _operation_inventory(manifest, sources, [source_uuid, target_uuid])
    by_id = {n['uuid']: n for n in nodes}
    both_artifacts = all(set(n['labels']) == {'Entity', 'Artifact'} for n in nodes)
    if not both_artifacts and not ({'Project', 'Topic'} & set(by_id[target_uuid]['labels'])):
        raise CorrespondenceRefused('Structural PART_OF requires Artifact-to-Artifact or a Project/Topic target')
    native = _evidence(evidence, manifest, sources, reviewer)
    if not isinstance(structural_witnesses, (list, tuple)) or (both_artifacts and not structural_witnesses):
        raise CorrespondenceRefused('Structural PART_OF requires exact imported navigation evidence')
    checked = []
    for witness in structural_witnesses:
        path, quote = witness.get('source_path'), witness.get('quote')
        raw = (structural_sources or {}).get(path)
        if isinstance(raw, str):
            raw = raw.encode('utf-8')
        if (not isinstance(raw, bytes) or not isinstance(quote, str) or not quote
                or witness.get('role') != 'imported_page_navigation'
                or not isinstance(witness.get('locator'), str) or not witness['locator'].strip()
                or hashlib.sha256(raw).hexdigest() != witness.get('sha256')):
            raise CorrespondenceRefused('Structural witness requires a pinned source, locator, imported role and exact quote')
        try:
            text = raw.decode('utf-8')
        except UnicodeError as exc:
            raise CorrespondenceRefused('Structural witness is not UTF-8 text') from exc
        if text.count(quote) != 1:
            raise CorrespondenceRefused('Structural navigation quote must occur exactly once in its pinned source')
        checked.append(dict(source_path=path, sha256=witness['sha256'], locator=witness['locator'], quote=quote,
                            role='imported_page_navigation', start=text.index(quote),
                            end=text.index(quote)+len(quote)))
    checked.sort(key=lambda w: (w['source_path'], w['start']))
    return _operation_receipt(manifest, operation='add_relationship', subjects=nodes,
        reviewer=reviewer, evidence=native, source_uuid=source_uuid, target_uuid=target_uuid,
        predicate='PART_OF', structural_witnesses=checked,
        source_time_known=False, authorship='reviewed structural relationship; no owner authorship or adoption')


def prepare_edge_property_operation(manifest, sources, *, edge_uuid, attributes, attribute_evidence, reviewer):
    """Seal typed additions to one exact existing relationship; no mutation or approval."""
    from wary.graph import graph_write
    nodes = validate_manifest(manifest, sources)
    matches = [e for e in manifest['relationships'] if e['uuid'] == edge_uuid]
    if len(matches) != 1:
        raise CorrespondenceRefused('Edge operation requires one existing relationship')
    edge = copy.deepcopy(matches[0])
    props = edge.get('properties') or {}
    if (edge['type'] != 'RELATES_TO' or not isinstance(edge.get('types'), dict) or set(edge['types']) != set(props) or
            props.get('uuid') != edge_uuid or
            props.get('group_id') != manifest['group'] or props.get(owner.prop('committed')) is not True or
            props.get(owner.prop('current')) is not True or edge['source'] == edge['target'] or
            any(u not in nodes for u in (edge['source'], edge['target']))):
        raise CorrespondenceRefused('Edge operation requires current committed group edge and exact endpoints')
    try:
        values = graph_write.typed_edge_attributes(props.get('name'), attributes)
        if any(k in props and props[k] != value for k, value in values.items()):
            raise CorrespondenceRefused('Existing typed edge field conflicts with reviewed value')
        if not isinstance(attribute_evidence, dict) or set(attribute_evidence) != set(values):
            raise CorrespondenceRefused('Edge operation requires evidence for exactly its fields')
        checked = {field: [dict(e, match='exact') for e in _evidence(spans, manifest, sources, reviewer)]
                   for field, spans in attribute_evidence.items()}
        graph_write.attribute_evidence(values, owner.schema_dict(wary_attribute_evidence=json.dumps(checked, ensure_ascii=False)))
        if any(span['source_ref'] != props.get(owner.prop('source_ref')) for spans in checked.values() for span in spans):
            raise CorrespondenceRefused('Edge evidence must belong to the existing source')
    except graph_write.AttributeRefused as exc:
        raise CorrespondenceRefused(str(exc)) from exc
    evidence = sorted({(e['source_ref'], e['native_id'], e['start'], e['end']):e
                       for spans in checked.values() for e in spans}.values(),
                      key=lambda e: (e['source_ref'], e['native_id'], e['start']))
    subjects = [copy.deepcopy(nodes[u]) for u in sorted((edge['source'], edge['target']))]
    receipt = _operation_receipt(manifest, operation='edge_property_patch', subjects=subjects,
        reviewer=reviewer, evidence=evidence, edge_uuid=edge_uuid, edge_snapshot=edge,
        attributes=values, attribute_evidence=checked)
    # Edge identity participates in the new operation ID; existing operation IDs stay unchanged.
    receipt['operation_id'] = 'operation:' + eb._digest(dict(base=receipt['operation_id'], edge_uuid=edge_uuid))
    return _seal({k:v for k,v in receipt.items() if k != 'receipt_digest'}, 'receipt_digest')


def validate_operation(operation, manifest, sources, *, structural_sources=None):
    """Rebuild every field from pinned native/cache input before any effect planning."""
    _check_seal(operation, 'receipt_digest')
    current = validate_manifest(manifest, sources)
    original = {n['uuid']:n for n in operation['node_snapshots']}
    if not original or set(original) - set(current):
        raise CorrespondenceRefused('Reviewed operation subjects are absent from current inventory')
    # Preserve the original sealed before-image. The effect planner must admit
    # only that exact image or this operation batch's exact additive after-image;
    # rebuilding on an arbitrary newer snapshot would launder a stale review.
    original_edges = manifest['relationships']
    if operation.get('operation') == 'edge_property_patch':
        if sum(e['uuid'] == operation['edge_uuid'] for e in original_edges) != 1:
            raise CorrespondenceRefused('Reviewed edge is absent from current inventory')
        original_edges = [operation['edge_snapshot'] if e['uuid'] == operation['edge_uuid'] else e for e in original_edges]
    reviewed_manifest = make_manifest(manifest['group'],
        [original.get(uid, node) for uid, node in current.items()], sources, original_edges)
    common = dict(reviewer=operation['reviewer'])
    if operation.get('operation') == 'property_patch':
        rebuilt = prepare_property_operation(reviewed_manifest, sources, target_uuid=operation['target_uuid'],
            attributes=operation['attributes'], attribute_evidence=operation['attribute_evidence'], **common)
    elif operation.get('operation') == 'edge_property_patch':
        rebuilt = prepare_edge_property_operation(reviewed_manifest, sources, edge_uuid=operation['edge_uuid'],
            attributes=operation['attributes'], attribute_evidence=operation['attribute_evidence'], **common)
    elif operation.get('operation') == 'retitle_node':
        rebuilt = prepare_retitle_operation(reviewed_manifest, sources, target_uuid=operation['target_uuid'],
            new_name=operation['new_name'], meaning=operation['meaning'],
            evidence=operation['evidence'], **common)
    elif operation.get('operation') == 'add_relationship':
        rebuilt = prepare_part_operation(reviewed_manifest, sources, source_uuid=operation['source_uuid'],
            target_uuid=operation['target_uuid'], evidence=operation['evidence'],
            structural_witnesses=operation.get('structural_witnesses', ()), structural_sources=structural_sources, **common)
    else:
        raise CorrespondenceRefused('Unknown reviewed operation')
    # As for correspondence rulings, an expanded inventory may preserve an
    # earlier immutable receipt only when its exact selected snapshots and native
    # evidence still match. Do not rewrite the original inventory provenance.
    rebuilt['manifest_digest'] = operation['manifest_digest']
    rebuilt = _seal({k:v for k,v in rebuilt.items() if k != 'receipt_digest'}, 'receipt_digest')
    if rebuilt != operation:
        raise CorrespondenceRefused('Reviewed operation differs from its source-backed preparation')
    return operation


def append_receipt(path: Path, receipt: dict) -> bool:
    """Append-only local JSONL helper; explicit path only. Caller serializes ownership.

    This verifies the seal, not source meaning. Call validate_decision before persistence.
    No default path, live registry, overwrite or consumer activation is provided.
    """
    _check_seal(receipt, 'receipt_digest')
    path = Path(path)
    if path.exists():
        for line in path.read_text(encoding='utf-8').splitlines():
            row = json.loads(line)
            _check_seal(row, 'receipt_digest')
            if row['ruling_id'] == receipt['ruling_id']:
                if row != receipt:
                    raise CorrespondenceRefused('Stored native ruling is immutable')
                return False
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a', encoding='utf-8', newline='\n') as f:
        f.write(json.dumps(receipt, ensure_ascii=False, sort_keys=True) + '\n')
    return True
