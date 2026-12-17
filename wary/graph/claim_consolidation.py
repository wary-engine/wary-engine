"""Pure review groups over unchanged source claim/revision families.

Edge UUID identifies a stored attestation/revision; wary_logical_id identifies its
existing source claim family. A separate assertion_group_id groups reviewed
equivalent families. No source IDs, qualifiers or currentness are rewritten.
Native files/hashes/spans need caller validation. No graph/public-reader contract.
"""
from __future__ import annotations
from copy import deepcopy
import hashlib
import json

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner

WRITER_GATES = [
    'wary.graph.projector retraction mutates matching logical-ID rows before its count-one check; do not rekey independent current attestations onto that ID.',
    'wary.graph.projector relation endpoints expect one current row per source logical ID; grouping must not change endpoint cardinality.',
    'wary/graph/records.py commit indexes new revision rows by source logical ID and can overwrite collisions; existing core merge/currentness rules remain authoritative.',
]


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(',', ':')).encode('utf-8')).hexdigest()


def _evidence(record):
    evidence = record.get(owner.prop('evidence')) or []
    return json.loads(evidence) if isinstance(evidence, str) else evidence


def inventory(rows):
    """Pin edge UUIDs; repeated source logical IDs legitimately contain revisions."""
    found = {}
    for row in rows:
        record = row['record']
        uid, lid = record.get('uuid'), record.get(owner.prop('logical_id'))
        if not uid or not lid or uid in found:
            raise ValueError(f'Missing/duplicate edge UUID or missing source logical ID: edge_uuid={uid!r}, logical_id={lid!r}')
        evidence = _evidence(record)
        if not evidence or any(not e.get('native_id') for e in evidence):
            raise ValueError(f'Attestation {uid} needs native evidence')
        if not record.get(owner.prop('source_ref')):
            raise ValueError(f'Attestation {uid} needs a source reference')
        found[uid] = row
    return found


def resolve(logical_id, plan):
    """Resolve a source family to a separate staging group, never a new source ID."""
    return plan['source_logical_to_group'].get(logical_id)


def _family(logical, rows):
    natives = {(r['record'][owner.prop('source_ref')], tuple(sorted(e['native_id'] for e in _evidence(r['record'])))) for r in rows}
    revisions = {r['record'].get(owner.prop('revision')) for r in rows if r['record'].get(owner.prop('revision'))}
    if len(rows) == 1:
        basis = 'one stored source attestation'
    elif len(natives) == 1 and len(revisions) > 1:
        basis = 'pre-existing source revision history; not independent repetition'
    elif len(natives) > 1:
        basis = 'pre-existing source identity with multiple native attestations; not a new equivalence ruling'
    else:
        basis = 'pre-existing same-logical stored rows; revision distinction not established'
    return dict(source_logical_id=logical, identity_basis=basis,
                edge_uuids=sorted(r['record']['uuid'] for r in rows), revisions=sorted(revisions),
                current_edge_uuids=sorted(r['record']['uuid'] for r in rows if r['record'].get(owner.prop('current')) is True),
                historical_edge_uuids=sorted(r['record']['uuid'] for r in rows if r['record'].get(owner.prop('current')) is False),
                unknown_currentness_edge_uuids=sorted(r['record']['uuid'] for r in rows if not isinstance(r['record'].get(owner.prop('current')), bool)))


def prepare(rows, decisions, prior=None):
    """Preserve all revisions; explicit rulings alone join different source families.

    Decision members are witness edge UUIDs. Their entire logical revision families
    travel with the group. Mechanical gates compare witnesses, not older revisions
    already sharing source identity. representative_logical_id selects a display
    family and seeds a separate stable staging key; it never replaces a source ID.
    The v1 input canonical_logical_id spelling is accepted for saved packets only.
    """
    by_uuid = inventory(rows)
    families = {}
    for uid in sorted(by_uuid):
        row = by_uuid[uid]
        families.setdefault(row['record'][owner.prop('logical_id')], []).append(row)
    parents = {logical: logical for logical in families}

    def root(logical):
        while parents[logical] != logical:
            logical = parents[logical]
        return logical

    checked = []
    for decision in decisions:
        members = decision['members']
        if len(members) < 2 or len(members) != len(set(members)):
            raise ValueError('A decision needs distinct member edge UUIDs')
        if any(uid not in by_uuid for uid in members):
            raise ValueError('Decision names a missing inventory edge')
        if decision['verdict'] not in ('same', 'distinct', 'unresolved'):
            raise ValueError('Only same, distinct and unresolved are assertion decisions')
        if not decision.get('reviewer') or not decision.get('reason') or not decision.get('source_context'):
            raise ValueError('Decision needs reviewer, reason and source context')
        checked.append(deepcopy(decision))
        if decision['verdict'] != 'same':
            continue
        witnesses = [by_uuid[uid] for uid in members]
        logicals = {r['record'][owner.prop('logical_id')] for r in witnesses}
        representative = decision.get('representative_logical_id', decision.get('canonical_logical_id'))
        if representative not in logicals:
            raise ValueError('Representative must be an existing source logical ID among witnesses')
        if len(logicals) > 1:
            for field in (owner.prop('contract'), 'name', owner.prop('stance'), 'invalid_at', owner.prop('ended')):
                if len({json.dumps(r['record'].get(field), sort_keys=True) for r in witnesses}) != 1:
                    raise ValueError(f'New equivalence decision crosses witness {field}')
            for field in ('actor_uuid', 'subject_uuid'):
                if len({r.get(field) for r in witnesses}) != 1:
                    raise ValueError(f'New equivalence decision needs resolved witness {field}')
            for logical in logicals:
                parents[root(logical)] = root(representative)

    components = {}
    for logical in families:
        components.setdefault(root(logical), set()).add(logical)
    groups = []
    for logicals in components.values():
        rulings = [d for d in checked if d['verdict'] == 'same' and
                   {by_uuid[u]['record'][owner.prop('logical_id')] for u in d['members']} <= logicals]
        choices = {d.get('representative_logical_id', d.get('canonical_logical_id')) for d in rulings}
        if len(choices) > 1:
            raise ValueError('Connected rulings disagree on representative/group identity')
        representative = next(iter(choices)) if choices else next(iter(logicals))
        group_id = 'assertion-group:' + digest(['reviewed assertion group', representative])
        if prior:
            for old in prior['groups']:
                if len(old['source_logical_ids']) > 1 and logicals.intersection(old['source_logical_ids']):
                    if not set(old['source_logical_ids']).issubset(logicals):
                        raise ValueError('A previously reviewed group cannot silently split')
                    if representative != old['representative_logical_id']:
                        raise ValueError('Accepted representative and group identity must be carried')
                    group_id = old['assertion_group_id']
        selected = [r for logical in sorted(logicals) for r in families[logical]]
        groups.append(_group(selected, logicals, representative, group_id, families))
    mapping = {logical: g['assertion_group_id'] for g in groups for logical in g['source_logical_ids']}
    for d in checked:
        if d['verdict'] != 'same':
            owners = [mapping[by_uuid[u]['record'][owner.prop('logical_id')]] for u in d['members']]
            if len(set(owners)) != len(owners):
                detail = dict(edge_uuids=d['members'], source_logical_ids=[by_uuid[u]['record'][owner.prop('logical_id')] for u in d['members']])
                raise ValueError('Distinct/unresolved ruling conflicts with pre-existing identity or reviewed equivalence: ' + json.dumps(detail, sort_keys=True))
    if prior:
        for old in prior['groups']:
            if len(old['source_logical_ids']) > 1 and not set(old['source_logical_ids']).issubset(mapping):
                raise ValueError('A previously reviewed group cannot silently disappear')
    groups.sort(key=lambda g: g['assertion_group_id'])
    output = dict(format='claim-consolidation-review-v2', mode='review-only; no graph/public-reader contract',
        inventory_digest=digest([by_uuid[k] for k in sorted(by_uuid)]), decisions=checked,
        groups=groups, source_logical_to_group=mapping, source_logical_ids_unchanged=True,
        coverage=dict(input_attestations=len(rows), retained_attestations=sum(len(g['attestations']) for g in groups),
                      source_logical_families=len(families), preexisting_additional_family_rows=len(rows)-len(families),
                      assertion_groups=len(groups), reviewed_identity_family_joins=len(families)-len(groups),
                      every_attestation_accounted_once=True),
        evidence_interpretation='Source revisions and repeated native attestations remain distinguishable; independent corroboration is not inferred.',
        source_validation=dict(status='not performed by prepare/preflight',
            boundary='Native files, hashes, excerpts and spans require caller validation; source_context is supplied metadata.'),
        writer_gates=list(WRITER_GATES), graph_rekeys=[], apply_ready=False,
        remaining_gates=['Caller validation of native source hashes, excerpt parity and quoted spans',
                        'Reviewed separate group persistence and ordinary-reader/old-ID behavior',
                        'Existing core registry merge and currentness semantics must remain intact',
                        'Any future writer requires atomic receipt, rollback and live readback'])
    output['revision'] = digest(output)
    return output


def _group(rows, logicals, representative, group_id, families):
    rows = sorted(rows, key=lambda r: r['record']['uuid'])
    evidence = {}
    for row in rows:
        record = row['record']
        for item in _evidence(record):
            payload = dict(source_ref=record[owner.prop('source_ref')], evidence=item)
            entry = evidence.setdefault(digest(payload), dict(payload, attestations=[]))
            entry['attestations'].append(record['uuid'])
    candidates = families[representative]
    current = [r for r in candidates if r['record'].get(owner.prop('current')) is True]
    if len(current) == 1:
        display, basis = current[0]['record']['fact'], 'one explicitly current representative-family revision; not an eligibility decision'
    elif len({r['record']['fact'] for r in candidates}) == 1:
        display, basis = candidates[0]['record']['fact'], 'representative-family revisions agree on text; not an eligibility decision'
    else:
        display, basis = None, 'multiple representative-family readings; no representative statement selected'
    return dict(assertion_group_id=group_id, representative_logical_id=representative,
                representative_statement=display, representative_statement_basis=basis,
                source_logical_ids=sorted(logicals),
                identity_basis='reviewed equivalence between source families' if len(logicals)>1 else 'pre-existing source logical identity',
                source_families=[_family(logical, families[logical]) for logical in sorted(logicals)],
                attestations=deepcopy(rows), evidence_union=[evidence[k] for k in sorted(evidence)])


def preflight(plan, rows):
    """Refuse supplied-row drift/tampering; no native-source validation or apply qualification."""
    clean = {k: v for k, v in plan.items() if k != 'revision'}
    if digest(clean) != plan.get('revision'):
        raise ValueError('Plan revision mismatch')
    rebuilt = prepare(rows, plan['decisions'], prior=plan)
    if rebuilt != plan:
        raise ValueError('Snapshot or planned payload changed; review a fresh plan')
    return dict(verified=True, apply_ready=False, revision=plan['revision'], coverage=plan['coverage'],
                source_validation=plan['source_validation'], writer_gates=plan['writer_gates'])


def preview_groups(plan, eligible_leaves, *, limit=10):
    """Offline grouping of supplied already-eligible, ranked records.claim leaves.

    This validates the pinned review representation and identity correspondence,
    not native sources or leaf eligibility. It neither hydrates missing members nor
    applies time/project/currentness filters. Whole supplied leaves are retained.
    Output is a diagnostic preview, not an implemented public/storage contract.
    """
    if type(limit) is not int or limit < 1:
        raise ValueError('Preview unit limit must be a positive integer')
    if not isinstance(plan, dict) or plan.get('format') != 'claim-consolidation-review-v2':
        raise ValueError('Preview requires a pinned v2 review plan')
    try:
        pinned = [r for group in plan['groups'] for r in group['attestations']]
        preflight(plan, pinned)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f'Invalid pinned review plan: {exc}') from exc
    reviewed = {logical: group for group in plan['groups'] if len(group['source_logical_ids']) > 1
                for logical in group['source_logical_ids']}
    pinned_edges = {r['record']['uuid']: r['record'] for r in pinned}
    pinned_records = {}
    for row in pinned:
        record = row['record']
        record_id = record.get(owner.prop('record_id'))
        if not isinstance(record_id, str) or not record_id or record_id in pinned_records:
            raise ValueError(f'Missing/duplicate pinned record identity: {record_id!r}, edge_uuid={record["uuid"]}')
        pinned_records[record_id] = record
    sources = {}
    for row in pinned:
        sources.setdefault(row['record'][owner.prop('logical_id')], set()).add(row['record'][owner.prop('source_ref')])
    units, seen_edges, seen_records, seen_families = {}, set(), set(), set()
    for leaf in eligible_leaves:
        if not isinstance(leaf, dict):
            raise ValueError('Each eligible leaf must be a records.claim dictionary')
        uid, record, logical = (leaf.get(k) for k in ('uuid', 'record', 'logical'))
        if any(not isinstance(v, str) or not v for v in (uid, record, logical)):
            raise ValueError(f'Leaf needs original edge/record/logical IDs: {uid!r}, {record!r}, {logical!r}')
        if not isinstance(leaf.get('statement'), str):
            raise ValueError(f'Eligible leaf needs its original statement: edge_uuid={uid}')
        if uid in seen_edges or record in seen_records:
            raise ValueError(f'Duplicate eligible leaf identity: edge_uuid={uid}, record_id={record}')
        for known in (pinned_edges.get(uid), pinned_records.get(record)):
            if known and (uid, record, logical) != (known['uuid'], known[owner.prop('record_id')], known[owner.prop('logical_id')]):
                raise ValueError(f'Eligible leaf conflicts with pinned source identity: {uid}, {record}, {logical}')
        if logical in sources and leaf.get('source_ref') not in sources[logical]:
            raise ValueError(f'Eligible source conflicts with pinned family: {logical}, edge_uuid={uid}')
        seen_edges.add(uid)
        seen_records.add(record)
        seen_families.add(logical)
        correspondence = reviewed.get(logical)
        key = ('reviewed', correspondence['assertion_group_id']) if correspondence else ('family', logical)
        if key not in units:
            units[key] = dict(assertion_group_id=correspondence['assertion_group_id'] if correspondence else None,
                              representative_logical_id=correspondence['representative_logical_id'] if correspondence else logical,
                              best_candidate_uuid=uid, source_families={})
        unit = units[key]
        family = unit['source_families'].setdefault(logical, dict(logical=logical, revisions=[]))
        family['revisions'].append(deepcopy(leaf))
    ordered = []
    for unit in units.values():
        families = unit['source_families']
        representative = families.get(unit['representative_logical_id'])
        display = (representative or next(iter(families.values())))['revisions'][0]
        ordered.append(dict(unit, source_families=list(families.values()),
                            display_leaf_uuid=display['uuid'], display_logical_id=display['logical'],
                            display_statement=display['statement'],
                            display_basis='eligible representative family' if representative else 'best-ranked supplied eligible fallback',
                            support='supplied eligible leaves only; no hydration or completeness claim'))
    returned = ordered[:limit]
    return dict(mode='offline preview; public/storage contract unimplemented', plan_revision=plan['revision'],
                units=returned,
                counts=dict(supplied_eligible_leaves=len(seen_edges), supplied_source_families=len(seen_families),
                            units_before_limit=len(ordered), requested_unit_limit=limit, returned_units=len(returned),
                            returned_leaves=sum(len(f['revisions']) for unit in returned for f in unit['source_families']),
                            omitted_units_due_to_limit=max(0, len(ordered)-limit)),
                ordering='best original candidate order; no repetition-score aggregation',
                limitation='Finite supplied eligible leaf window only. No hydration, eligibility decision, overfetch or exhaustive-recall claim.',
                source_validation=deepcopy(plan['source_validation']), apply_ready=False)
