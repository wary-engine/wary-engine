"""Fold named assistants and software stored as many nodes onto the one node new writes already use.

A named Software, Artifact or Assistant is one shared node across conversations
(records.entity_key with person_names.thing_shareable). Nodes written before that are one per conversation. This moves
the old relationships onto the shared node and removes the emptied nodes. No model call: a survivor that has to be
created copies its name embedding from a retired node of the same name.

    python -X utf8 -m wary.graph.fold population OUT.json [--from-backup BACKUP_DIR] [--include-single]
    python -X utf8 -m wary.graph.fold plan NAMES.json OUT_DIR [--from-backup BACKUP_DIR]
    python -X utf8 -m wary.graph.fold plan-correspondence PLAN.json SOURCES.json OUT_DIR --from-backup BACKUP_DIR
    python -X utf8 -m wary.graph.fold apply PLAN.json --confirm DIGEST --backup BACKUP_DIR
    python -X utf8 -m wary.graph.fold rollback RECEIPT.json --confirm DIGEST

NAMES.json is the reviewed list: [["Graphiti", "Software"], ["Claude", "Assistant"], ...]. Only Software and Assistant
are accepted; files (Artifact) share names across projects and need a per-case reading first.
plan-correspondence is a separate exact-ID adapter for sealed native-source-reviewed non-Person decisions.
It keeps the supplied existing typed survivor and scope, retains compatible properties and immutable identity
history, pins complete backup PART_OF topology, and feeds the same executor. Unknown property conflicts refuse.
The writer's reviewed-key resolver inherits these exact prior keys; arbitrary aliases remain discovery only.

population (2026-11-11) writes that list for every name the sharing rule treats as one thing and the graph stores as
more than one node: the rule's whole population, not a hand-picked nineteen. The name shown is the survivor's stored
name when the survivor exists, otherwise the spelling the most nodes carry (ties: first in sort order). It also writes
OUT.detail.json (nodes and spellings per name) for reading before the list is used. --include-single adds names held as
one node under an old per-conversation id; they are one node already, so the default leaves them out.

--from-backup reads a verified wary.graph.backup backup instead of a database: no connection is opened. The rows are
shaped exactly as the database queries return them, so the plan's before-images are the ones apply re-reads from the
graph; a plan made offline is refused at apply if anything it touches has changed since the backup. plan now also
lists, as a problem, any relationship the fold would turn into a node joined to itself (apply already refused these).

Guards, the same contract as the person cleanup (wary/graph/repair_common.py):
- Manual apply needs --confirm and WARY_NAMED_FOLD_APPROVED to equal the plan's full digest. Only the Librarian's
  explicit delegated entry point accepts a staged reconciliation with pinned native witnesses for every effect.
  Both use the same transaction and rollback receipt. Rollback still requires both human confirmations.
- apply needs a verified backup of the target group, at most 24 hours old, that holds every node and
  relationship the plan touches. --skip-backup-verification checks the manifest's group and records its hash,
  while bypassing the backup file checksums, freshness limit and scan for touched items.
- apply re-reads every touched node and relationship and refuses if any differs from the plan's before-image.
- apply and rollback hold the machine-wide lease (wary/extract/gpu.py) the nightly and the person cleanup also take.
- receipt.json seals the prepared rollback data before the transaction. After the database acknowledges commit,
  committed.json records its time and binds both digests. A prepared receipt without a matching marker leaves
  the outcome unknown; check the live before/after images before deciding whether to retry.
- exact predicted after-images cover every survivor and its incident relationships; apply checks them before commit,
  and rollback refuses any later change before its first mutation. Old receipts without this boundary refuse safely.
- every write statement checks its affected-row count; a mismatch aborts the transaction.
Database operations use the configured Neo4j target and credentials."""
import argparse, collections, copy, hashlib, json, os, sys
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.graph import backup
from wary.extract import gpu
from wary.intake import owner
from wary.graph import person_names
from wary.graph import records
from wary.graph import repair_common as rc

ROOT = owner.ROOT

GROUP = owner.default_group()
APPROVAL_ENV = 'WARY_NAMED_FOLD_APPROVED'
LABELS = ('Software', 'Assistant')
T = list(backup.TEMPORAL)
NODE = ('RETURN n.uuid AS uuid, labels(n) AS labels, properties(n) AS props, [k IN keys(n) | [k, valueType(n[k])]] AS types, '
        + backup.TEXT.format(v='n'))
REL = ('RETURN type(r) AS type, a.uuid AS start, b.uuid AS end, labels(a) AS start_labels, labels(b) AS end_labels, '
       'properties(r) AS props, [k IN keys(r) | [k, valueType(r[k])]] AS types, ' + backup.TEXT.format(v='r'))


@contextmanager
def _fold_lock():
    from wary.intake.process_lock import locked
    lock_path = backup.projection_path(GROUP) / 'ingest.lock'
    with locked(lock_path, timeout=0):
        yield


def enc(row) -> dict:
    row = dict(row)
    row['props'] = backup.encode(row['props'], dict(row.pop('types')), dict(row.pop('text')))
    if 'labels' in row:
        row['labels'] = sorted(row['labels'])
    for side in ('start_labels', 'end_labels'):
        if side in row:  # the label the uuid index is on
            row[side] = 'Entity' if 'Entity' in row[side] else sorted(row[side])[0]
    return row


def dig(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()


def rel_key(r: dict) -> str:
    return r['props'].get('uuid') or f"{r['type']}|{r['start']}|{r['end']}"


def _active_structural_bridge_key(
    row: dict,
    remap: dict[str, str],
    *,
    group: str | None = None,
) -> tuple[str, str, str, str] | None:
    """Return `(contract, predicate, remapped_start, remapped_end)` for active structural bridges in `group`, else None."""
    if row.get('type') != 'RELATES_TO':
        return None
    props = row.get('props') or {}
    target_group = GROUP if group is None else group
    if props.get('group_id') != target_group:
        return None
    bridge_contract = owner.contract('librarian-bridge')
    if props.get(owner.prop('contract')) != bridge_contract:
        return None
    if props.get('invalid_at') is not None:
        return None
    raw_cur = props.get(owner.prop('current'))
    if (True if raw_cur is None else raw_cur) is not True:
        return None
    predicate = props.get('name')
    if not isinstance(predicate, str) or not predicate:
        return None
    start = remap.get(row['start'], row['start'])
    end = remap.get(row['end'], row['end'])
    return (bridge_contract, predicate, start, end)


def _duplicate_structural_bridge_problems(
    moved_rels: list[dict],
    survivor_rels: list[dict],
    remap: dict[str, str],
    *,
    group: str | None = None,
) -> list[str]:
    """Detect active structural bridges in `group` that would collide on `(contract, predicate, start, end)` after merge."""
    target_group = GROUP if group is None else group
    moved_keys = {rel_key(r) for r in moved_rels}
    seen: dict[tuple[str, str, str, str], str] = {}
    problems: list[str] = []
    # Unchanged survivor relationships first (exclude edges already in moved_rels so shared edges are checked once).
    for r in sorted(survivor_rels, key=lambda row: (row.get('type', ''), rel_key(row))):
        rk = rel_key(r)
        if rk in moved_keys:
            continue
        bkey = _active_structural_bridge_key(r, remap, group=target_group)
        if bkey is not None and bkey not in seen:
            seen[bkey] = rk
    for r in sorted(moved_rels, key=lambda row: (row.get('type', ''), rel_key(row))):
        bkey = _active_structural_bridge_key(r, remap, group=target_group)
        if bkey is None:
            continue
        _, predicate, start, end = bkey
        if start == end:
            continue  # Self-loops are already refused by the dedicated self-loop guard.
        rk = rel_key(r)
        prior = seen.get(bkey)
        if prior is not None and prior != rk:
            problems.append(
                f"duplicate active structural bridge ({predicate}) on {start} -> {end} after merge: {prior} and {rk}"
            )
        else:
            seen[bkey] = rk
    return problems


def read_touched(s, node_ids: list[str]) -> tuple[list[dict], list[dict]]:
    nodes = [enc(r.data()) for r in s.run('MATCH (n:Entity {group_id: $g}) WHERE n.uuid IN $u ' + NODE, g=GROUP, u=node_ids, temporal=T)]
    rels = [enc(r.data()) for r in s.run('MATCH (a)-[r]->(b) WHERE (a:Entity AND a.uuid IN $u) OR (b:Entity AND b.uuid IN $u) ' + REL,
                                         u=node_ids, temporal=T)]
    return nodes, rels


def read_project_topology(session):
    """Read the same complete group PART_OF boundary at planning and transaction time."""
    return (enc(r.data()) for r in session.run(
        'MATCH (a)-[r:RELATES_TO {group_id:$g}]->(b) WHERE r.name = "PART_OF" ' + REL, g=GROUP, temporal=T))


def read_reconcile_topology(session):
    """Pin each full row once. The stage's repeated cycle checks only need its structural fields."""
    rows, before = [], {}
    fields = ('uuid', 'name', 'group_id', 'source_uuid', 'target_uuid', owner.prop('contract'), owner.prop('source_ref'),
              owner.prop('current'), owner.prop('committed'), 'invalid_at')
    for row in read_project_topology(session):
        key = rel_key(row)
        if key in before:
            raise rc.Refused('refused: duplicate relationship identity in PART_OF topology')
        before[key] = dig(row)
        props = row['props']
        rows.append(dict(row, props={k: props[k] for k in fields if k in props}))
    return rows, before


LISTING = ('MATCH (n:Entity {group_id: $g}) WHERE any(l IN labels(n) WHERE l IN $labels) '
           'RETURN n.uuid AS uuid, n.name AS name, [l IN labels(n) WHERE l IN $labels][0] AS label')


def database_source(s):
    listing = [r.data() for r in s.run(LISTING, g=GROUP, labels=list(LABELS))]
    read = lambda ids: read_touched(s, ids)
    read.project_topology = list(read_project_topology(s))
    read.identities = lambda ids: read_identities(s, ids)
    read.edge_types = lambda ids: read_edge_types(s, ids)
    return listing, read, dict(kind='database', scratch=False)


def backup_source(directory: str):
    """The same listing and the same touched rows, from a verified backup and no database. Rows are shaped as enc()
    shapes the database's, so their digests equal the ones apply computes from the graph."""
    manifest, graph = backup.load_backup(Path(directory))  # checks the format and every file's sha256
    if manifest.get('group') != GROUP:
        raise SystemExit(f"backup is of group {manifest.get('group')}, not {GROUP}")
    labels = {n['uuid']: n['labels'] for n in graph['nodes']}

    def side(u):
        return 'Entity' if 'Entity' in labels[u] else sorted(labels[u])[0]
    entities = {n['uuid']: dict(uuid=n['uuid'], labels=sorted(n['labels']), props=n['props'])
                for n in graph['nodes'] if 'Entity' in n['labels'] and n['props'].get('group_id') == GROUP}
    rels = [dict(type=r['type'], start=r['start'], end=r['end'], start_labels=side(r['start']), end_labels=side(r['end']), props=r['props'])
            for r in graph['relationships']]
    touching = collections.defaultdict(set)
    for i, r in enumerate(rels):
        touching[r['start']].add(i)
        touching[r['end']].add(i)
    listing = [dict(uuid=u, name=n['props'].get('name'), label=[l for l in n['labels'] if l in LABELS][0])
               for u, n in entities.items() if any(l in LABELS for l in n['labels'])]

    def read(ids):
        ids = [u for u in sorted(set(ids)) if u in entities]
        return [entities[u] for u in ids], [rels[i] for i in sorted({i for u in ids for i in touching[u]})]
    read.project_topology = [r for r in rels if r['type'] == 'RELATES_TO' and r['props'].get('name') == 'PART_OF']
    # A new relationship's UUID may already belong to a node or a relationship
    # outside its endpoint incident sets. Apply also checks the live global IDs.
    read.identities = lambda ids: dict(
        nodes=[n for n in graph['nodes'] if n['uuid'] in set(ids)],
        relationships=[r for r in rels if r['props'].get('uuid') in set(ids)])
    read.edge_types = lambda ids: {r['props']['uuid']: dict(r['types']) for r in graph['relationships']
                                   if r['props'].get('uuid') in set(ids)}
    return listing, read, dict(kind='backup', dir=str(Path(directory).resolve()), created_at=manifest['created_at'])


def shared_groups(listing: list[dict]) -> dict:
    """Stored Software and Assistant nodes by the key new writes use; only names the sharing rule shares."""
    stored = collections.defaultdict(list)
    for r in listing:
        if r['name'] and person_names.thing_shareable(r['label'], r['name']):
            stored[records.entity_key('x', r['label'], r['name'])].append(r)
    return stored


def make_plan(names: list[tuple], listing: list[dict], read, source: dict) -> dict:
    problems, groups = [], []
    stored = shared_groups(listing)
    for name, label in names:
        if label not in LABELS:
            problems.append(f'{name}: {label} is not accepted')
            continue
        if not person_names.thing_shareable(label, name):
            problems.append(f'{name}: the sharing rule keeps this per conversation')
            continue
        key = records.entity_key('x', label, name)
        members = sorted(stored.get(key, []), key=lambda m: m['uuid'])
        shown = records.canonical_name(label, name)
        survivor = records.ident(GROUP, 'entity', *key)
        retire = [m['uuid'] for m in members if m['uuid'] != survivor]
        if not retire:
            continue  # already one node
        groups.append(dict(name=shown, label=label, survivor=survivor, survivor_exists=any(m['uuid'] == survivor for m in members),
                           spellings=sorted({m['name'] for m in members}), retire=retire))
    return plan_groups(groups, read, source, problems)


_UNMOVABLE_DOCUMENT_REL_TYPES = frozenset({'PASSAGE_OF', 'ARTIFACT_IN'})


def _indexed_document_contracts() -> frozenset[str]:
    return frozenset({owner.contract('artifact')})


def _retire_document_and_uuid_problems(nodes: list[dict], rels: list[dict], *,
                                       remap: dict[str, str], retired_self: set[str]) -> list[str]:
    """Return blocking problems when retiring nodes carry indexed document contracts or unmovable edges."""
    problems: list[str] = []
    doc_contracts = _indexed_document_contracts()
    contract_prop = owner.prop('contract')
    for n in nodes:
        props = n.get('props') or {}
        contract = props.get(contract_prop)
        if contract in doc_contracts:
            problems.append(
                f"cannot retire indexed document node {n['uuid']} ({props.get('name')!r}, contract={contract!r}); "
                f"keep the indexed document as survivor instead"
            )
    doc_rel_samples: dict[str, tuple[int, str]] = {}
    for r in rels:
        if remap.get(r['start'], r['start']) == remap.get(r['end'], r['end']):
            if (rel_key(r) in retired_self and r['type'] == 'RELATES_TO'
                    and r['props'].get('name') == 'PART_OF'
                    and r['props'].get(contract_prop) == owner.contract('project')):
                continue
        if r['type'] in _UNMOVABLE_DOCUMENT_REL_TYPES:
            rtype = r['type']
            count, sample = doc_rel_samples.get(rtype, (0, rel_key(r)))
            doc_rel_samples[rtype] = (count + 1, sample)
            continue
        raw_uuid = (r.get('props') or {}).get('uuid')
        if not isinstance(raw_uuid, str) or not raw_uuid.strip() or '|' in raw_uuid:
            problems.append(
                f"moved relationship {rel_key(r)} ({r['type']}) lacks an exact uuid property required for rollback"
            )
    for rtype in sorted(doc_rel_samples):
        count, sample = doc_rel_samples[rtype]
        problems.append(
            f"cannot retire node carrying {rtype} document links ({count} edge(s), e.g. {sample}); "
            f"passage work pointers pin the document UUID (keep the indexed document as survivor instead)"
        )
    return problems


def plan_groups(groups, read, source, problems, **extra):
    """One plan/receipt engine for reviewed groups; discovery and correspondence supply only the groups."""
    retire_all = sorted({u for g in groups for u in g['retire']})
    clash = set(retire_all) & {g['survivor'] for g in groups}
    if clash:
        problems.append(f'nodes both retired and surviving: {sorted(clash)}')
    twice = [u for u, c in collections.Counter(u for g in groups for u in g['retire']).items() if c > 1]
    if twice:
        problems.append(f'nodes retired by two names: {sorted(twice)}')
    nodes, rels = read(retire_all)
    survivors, survivor_rels = read(sorted(g['survivor'] for g in groups if g['survivor_exists']))
    retired_self = set((extra.get('correspondence') or {}).get('retired_self_part_of_uuids') or ())
    remap = {u: g['survivor'] for g in groups for u in g['retire']}
    for r in rels:
        if remap.get(r['start'], r['start']) == remap.get(r['end'], r['end']):
            if (rel_key(r) in retired_self and r['type'] == 'RELATES_TO'
                    and r['props'].get('name') == 'PART_OF' and r['props'].get(owner.prop('contract')) == owner.contract('project')):
                continue
            problems.append(f"{rel_key(r)} ({r['type']}, {r['props'].get('name')}) would join a node to itself: {r['start']} -> {r['end']}")
    problems.extend(_retire_document_and_uuid_problems(nodes, rels, remap=remap, retired_self=retired_self))
    problems.extend(_duplicate_structural_bridge_problems(rels, survivor_rels, remap, group=GROUP))
    plan = dict(kind='named-thing-fold', group=GROUP, observed_at=datetime.now(timezone.utc).isoformat(), source=source, groups=groups,
                before=dict(nodes={n['uuid']: dig(n) for n in nodes}, relationships={rel_key(r): dig(r) for r in rels},
                            survivors={n['uuid']: dig(n) for n in survivors}),
                counts=dict(names=len(groups), nodes_retired=len(retire_all), survivors_to_create=sum(not g['survivor_exists'] for g in groups),
                            relationships_touched=len(rels)), problems=problems)
    if len(plan['before']['relationships']) != len(rels):
        plan['problems'].append('two touched relationships share a key')
    plan.update(extra)
    plan['plan_digest'] = rc.canonical(plan)
    return plan


def make_correspondence_plan(correspondence, sources, read, source, *, _validated_nodes=None):
    """Adapt reviewed exact-ID correspondence; no label/name guess, new executor or writer change."""
    from wary.graph import concept_correspondence as cc
    cc.validate_plan(correspondence, sources, _validated_nodes=_validated_nodes)
    if correspondence['group'] != GROUP or correspondence['status'] != 'ready':
        raise rc.Refused('refused: correspondence must be ready for the production group')
    if source.get('kind') not in ('backup', 'database') or not hasattr(read, 'project_topology'):
        raise rc.Refused('refused: exact-ID preparation requires a complete project topology read')
    wanted = {u for g in correspondence['same_groups'] for u in g['member_uuids']}
    nodes, _ = read(sorted(wanted))
    by_uuid = {n['uuid']: n for n in nodes}
    reviewed = {n['uuid']: n for n in correspondence['manifest']['nodes']}
    if set(by_uuid) != wanted:
        raise rc.Refused('refused: reviewed members are missing from the backup')
    for u, node in by_uuid.items():
        snapshot = dict(uuid=u, labels=sorted(node['labels']),
                        properties={k: v for k, v in node['props'].items() if not k.endswith('_embedding')})
        if snapshot != dict(reviewed[u], labels=sorted(reviewed[u]['labels'])):
            raise rc.Refused(f'refused: reviewed snapshot changed: {u}')
        correspondence_label(node)
    # Re-evaluate the reviewed mapping over the backup's COMPLETE membership topology. The original
    # receipt seals and native evidence remain unchanged; the refreshed inventory adds this topology.
    topology = read.project_topology
    memberships = [dict(uuid=r['props']['uuid'], type=r['type'], source=r['start'], target=r['end'], properties=r['props'])
                   for r in topology]
    edge_ids = set()
    for edge in memberships:
        eid = cc._validate_relationship(edge)
        if eid in edge_ids:
            raise cc.CorrespondenceRefused('Relationships require unique UUID/type/endpoints')
        edge_ids.add(eid)
    sorted_memberships = sorted(memberships, key=lambda e: e['uuid'])
    corr_manifest = correspondence['manifest']
    sources_match = (
        isinstance(sources, dict)
        and sources.keys() == corr_manifest['sources'].keys()
        and all(len(corr_manifest['sources'][ref]['source_native_ids']) == len(sources[ref]) for ref in sources)
    )
    if not (sources_match and sorted_memberships == corr_manifest['relationships']):
        refreshed = cc.make_manifest(GROUP, corr_manifest['nodes'], sources, sorted_memberships)
        refreshed_nodes = {node['uuid']: node for node in refreshed['nodes']}
        checked = cc._prepare_plan_core(
            refreshed, sources, correspondence['decisions'],
            retire_self_part_of_uuids=correspondence.get('retired_self_part_of_uuids', ()),
            _validated_nodes=refreshed_nodes,
        )
        if checked['status'] != 'ready' or checked['mapping'] != correspondence['mapping']:
            raise rc.Refused(f"refused: complete-backup Project topology conflicts with correspondence: {checked['conflicts']}")
    groups = reviewed_groups(correspondence, by_uuid)
    updates = concept_property_updates(dict(groups=groups, correspondence=correspondence),
                                       [by_uuid[g['survivor']] for g in groups],
                                       [by_uuid[u] for g in groups for u in g['retire']])
    before = (read.project_topology_before if hasattr(read, 'project_topology_before')
              else {rel_key(r): dig(r) for r in topology})
    plan = plan_groups(groups, read, source, [], correspondence=correspondence,
        project_topology_before=before, survivor_property_updates=updates)
    # This also refuses any moved-edge identity collision rather than losing a semantic assertion.
    retired = {u for g in groups for u in g['retire']}
    survivors = {g['survivor'] for g in groups}
    retired_nodes, old = read(sorted(retired))
    survivor_nodes, survivor_rels = read(sorted(survivors))
    new_nodes, enrich, new, _ = prepare_changes(plan, retired_nodes, old, survivor_nodes, survivor_rels)
    expected_after(survivor_nodes, survivor_rels, old, new_nodes, new, enrich, updates)
    return plan


def reviewed_groups(correspondence, by_uuid):
    groups = []
    for group in correspondence['same_groups']:
        survivor = group['survivor_uuid']
        members = group['member_uuids']
        label = correspondence_label(by_uuid[survivor])
        if any(correspondence_label(by_uuid[u]) != label for u in members):
            raise rc.Refused('refused: correspondence members have mixed typed labels')
        groups.append(dict(name=by_uuid[survivor]['props']['name'], label=label, survivor=survivor,
            survivor_exists=True, spellings=sorted({by_uuid[u]['props']['name'] for u in members}),
            retire=sorted(set(members)-{survivor}), decision_ids=group['decision_ids']))
    return groups


def prepare_reviewed_plan(manifest, sources, decisions, read, source, *, previous=None,
                          reviewed_operations=(), structural_sources=None, retire_self_part_of_uuids=()):
    """Prepare effects only; a Librarian proposal is not a reviewed native ruling or write authority.

    read/source come from backup_source(). Validation refusals remain visible and no
    executable plan escapes a blocked result. Nonmerge decisions remain sealed in
    correspondence; this adapter does not invent a predicate for vague relatedness.
    """
    from wary.graph import concept_correspondence as cc
    correspondence = None
    try:
        validated_nodes = cc.validate_manifest(manifest, sources)
        correspondence = cc.prepare_plan(manifest, sources, decisions, previous=previous,
                                         retire_self_part_of_uuids=retire_self_part_of_uuids,
                                         _validated_nodes=validated_nodes)
        if correspondence['status'] != 'ready':
            return dict(status='blocked', correspondence=correspondence, effect_plan=None,
                        blockers=correspondence['conflicts'])
        effect = make_correspondence_plan(correspondence, sources, read, source,
                                          _validated_nodes=validated_nodes)
        if reviewed_operations:
            operations = [cc.validate_operation(op, manifest, sources, structural_sources=structural_sources,
                                                _validated_nodes=validated_nodes)
                          for op in reviewed_operations]
            effect = add_reviewed_operations(effect, operations, read)
        if effect['problems']:
            return dict(status='blocked', correspondence=correspondence, effect_plan=None,
                        blockers=[dict(kind='effect-refused', reason=p) for p in effect['problems']])
        # Retained nonmerge rulings are review output, not executable graph work.
        # Do not dispatch an empty fold or let its receipt claim an applied review.
        executable = bool(effect['groups'] or effect.get('operation_property_updates') or effect.get('edge_property_updates')
                          or effect.get('new_structural_relationships'))
        return dict(status='ready' if executable else 'reviewed_retained_only',
                    correspondence=correspondence, effect_plan=effect if executable else None, blockers=[],
                    nonmerge_disposition='retained in sealed correspondence; no relationship effect',
                    dispositions=[dict(ruling_id=d['ruling_id'], resolution=d['resolution'],
                        effect='identity_fold_prepared' if d['resolution']=='same' else 'retained_only',
                        applied=False) for d in correspondence['decisions']],
                    operation_dispositions=effect.get('operation_dispositions', []))
    except (cc.CorrespondenceRefused, rc.Refused, ValueError) as exc:
        return dict(status='blocked', correspondence=correspondence, effect_plan=None,
                    blockers=[dict(kind='effect-refused', reason=str(exc))])


def affected_survivor_ids(plan):
    """Fold survivors plus independently reviewed patch targets/relationship endpoints."""
    return sorted({g['survivor'] for g in plan['groups']} | set(plan['before']['survivors']))


def reviewed_relationship_id(operation):
    from wary.graph import concept_correspondence as cc
    return records.ident(GROUP, cc.CONTRACT, 'PART_OF', operation['source_uuid'], operation['target_uuid'])


def reviewed_edge_updates(operations, identities, type_maps):
    """Exact before/after for an existing edge; no graph metadata is invented."""
    from wary.graph import concept_correspondence as cc
    from wary.graph import graph_write
    output, dispositions = [], []
    for op in operations:
        cc._check_seal(op, 'receipt_digest')
        uid = op['edge_uuid']
        rows = [r for r in identities['relationships'] if r['props'].get('uuid') == uid]
        if identities['nodes'] or len(rows) != 1:
            raise rc.Refused('refused: reviewed edge UUID missing, duplicated or collides with a node')
        row = rows[0]
        expected = op['edge_snapshot']
        if uid not in type_maps:
            raise rc.Refused('refused: reviewed edge property types missing')
        before = dict(uuid=uid, type=row['type'], source=row['start'], target=row['end'], properties=row['props'], types=type_maps[uid])
        if op['group'] != GROUP or expected['properties'].get('group_id') != GROUP:
            raise rc.Refused('refused: reviewed edge belongs to another group')
        values = graph_write.typed_edge_attributes(expected['properties']['name'], op['attributes'])
        extra = owner.schema_dict(wary_attribute_evidence=json.dumps(op['attribute_evidence'], ensure_ascii=False))
        evidence = graph_write.attribute_evidence(values, extra)
        try:
            additions = graph_write.existing_property_additions(expected['properties']['name'], uid,
                expected['properties'], dict(values, **extra), evidence)
        except graph_write.AttributeConflict as exc:
            raise rc.Refused('refused: reviewed edge has conflicting stored property or evidence') from exc
        after = copy.deepcopy(expected)
        for key, value in additions.items():
            after['properties'][key] = value
            after['types'][key] = 'STRING NOT NULL'
        if before not in (expected, after):
            raise rc.Refused('refused: reviewed edge differs from exact before or after image')
        if before != after:
            output.append(dict(uuid=uid, source=expected['source'], target=expected['target'],
                               before=expected, after=after, attributes=additions))
        dispositions.append(dict(operation_id=op['operation_id'], operation=op['operation'],
                                 effect='operation_prepared' if before != after else 'retained_only', applied=False))
    return output, dispositions


def require_edge_operation_nodes(operations, nodes):
    by_uuid = {n['uuid']: n for n in nodes}
    for op in operations:
        for expected in op['node_snapshots']:
            node = by_uuid.get(expected['uuid'])
            actual = None if node is None else dict(uuid=node['uuid'], labels=sorted(node['labels']),
                properties={k:v for k,v in node['props'].items() if not k.endswith('_embedding')})
            if actual != dict(expected, labels=sorted(expected['labels'])):
                raise rc.Refused('refused: reviewed edge endpoint snapshot changed')


def reviewed_operation_changes(plan, operations, nodes, identities):
    """Pure reviewed additions, using the same property merge as the ordinary writer.

    No structural embedding or source time is manufactured. Exact existing edges
    are retained; only genuinely absent relationship IDs become creation rows.
    """
    from wary.graph import concept_correspondence as cc
    from wary.graph import graph_write
    by_uuid = {n['uuid']:n for n in nodes}
    originals = {}
    for op in operations:
        cc._check_seal(op, 'receipt_digest')
        for snapshot in op['node_snapshots']:
            uid = snapshot['uuid']
            normalized = dict(snapshot, labels=sorted(snapshot['labels']))
            if uid in originals and originals[uid] != normalized:
                raise rc.Refused('refused: operations disagree on original node snapshot: ' + uid)
            originals[uid] = normalized
    def retitle_additions(props, op):
        aliases = records.clean_aliases(op['new_name'], [*(props.get(owner.prop('aliases')) or []), op['old_name']])
        target = owner.schema_dict(name=op['new_name'], wary_aliases=aliases,
                      wary_retitle_receipt=json.dumps(op, ensure_ascii=False, sort_keys=True))
        return {k: v for k, v in target.items() if props.get(k) != v}

    ordered_ops = sorted(operations, key=lambda item: (item['operation'] == 'add_relationship', item['operation_id']))
    replay_images = copy.deepcopy(originals)
    for op in ordered_ops:
        if op['operation'] == 'property_patch':
            uid = op['target_uuid']
            domain = graph_write.attributes(op['label'], op['attributes'])
            extra = owner.schema_dict(wary_attribute_evidence=json.dumps(op['attribute_evidence'], ensure_ascii=False))
            evidence = graph_write.attribute_evidence(domain, extra)
            replay_images[uid]['properties'].update(graph_write.existing_property_additions(op['label'], uid,
                replay_images[uid]['properties'], dict(domain, **extra), evidence))
        elif op['operation'] == 'retitle_node':
            uid = op['target_uuid']
            replay_images[uid]['properties'].update(retitle_additions(replay_images[uid]['properties'], op))
    for uid, snapshot in originals.items():
        current = by_uuid.get(uid)
        actual = None if current is None else dict(uuid=uid, labels=sorted(current['labels']),
            properties={k:v for k,v in current['props'].items() if not k.endswith('_embedding')})
        if actual not in (snapshot, replay_images[uid]):
            raise rc.Refused('refused: reviewed operation node snapshot changed outside its exact after-image: ' + uid)
    virtual = copy.deepcopy(by_uuid)
    group_aliases = {}
    for g in plan.get('groups', []):
        if g['survivor'] in virtual:
            had = set(virtual[g['survivor']]['props'].get(owner.prop('aliases')) or [])
            aliases = records.clean_aliases(g['name'], had | set(g['spellings']))
            if aliases != sorted(virtual[g['survivor']]['props'].get(owner.prop('aliases')) or []):
                group_aliases[g['survivor']] = aliases
                virtual[g['survivor']]['props'][owner.prop('aliases')] = aliases
    for row in plan.get('survivor_property_updates', []):
        virtual[row['uuid']]['props'][row.get('property', CONCEPT_PROPERTY)] = row['after_value']
    updates, relationships, dispositions = [], [], []
    by_op_id = {}
    for op in ordered_ops:
        cc._check_seal(op, 'receipt_digest')
        if op['group'] != GROUP:
            raise rc.Refused('refused: reviewed operation belongs to another group')
        changed = False
        if op['operation'] == 'property_patch':
            uid = op['target_uuid']
            domain = graph_write.attributes(op['label'], op['attributes'])
            extra = owner.schema_dict(wary_attribute_evidence=json.dumps(op['attribute_evidence'], ensure_ascii=False))
            evidence = graph_write.attribute_evidence(domain, extra)
            additions = graph_write.existing_property_additions(op['label'], uid,
                virtual[uid]['props'], dict(domain, **extra), evidence)
            virtual[uid]['props'].update(additions)
            changed = bool(additions)
        elif op['operation'] == 'retitle_node':
            uid = op['target_uuid']
            additions = retitle_additions(virtual[uid]['props'], op)
            virtual[uid]['props'].update(additions)
            changed = bool(additions)
        elif op['operation'] == 'add_relationship' and op['predicate'] == 'PART_OF':
            uid = reviewed_relationship_id(op)
            a, b = op['source_uuid'], op['target_uuid']
            both_artifacts = all(set(by_uuid[u]['labels']) == {'Entity', 'Artifact'} for u in (a, b))
            valid_project_part = (all('Person' not in by_uuid[u]['labels'] for u in (a, b))
                                  and bool({'Project', 'Topic'} & set(by_uuid[b]['labels'])))
            if a == b or not (both_artifacts or valid_project_part):
                raise rc.Refused('refused: structural PART_OF requires Artifact-to-Artifact or a Project/Topic target')
            def shown(endpoint):
                fields = virtual[endpoint]['props']
                url = fields.get(owner.prop('url'))
                return fields['name'] + (f' ({url})' if isinstance(url, str) and url.strip() else '')
            if not plan['observed_at'].endswith('+00:00'):
                raise rc.Refused('refused: generated structural creation time is not UTC')
            stamp = plan['observed_at'][:-6]
            if '.' in stamp:
                stamp = stamp.rstrip('0').rstrip('.')
            props = owner.schema_dict(uuid=uid, group_id=GROUP, name='PART_OF', source_uuid=a, target_uuid=b,
                fact=f'{shown(a)} is structurally part of {shown(b)}.',
                # This is a generated UTC instant, not a copied Neo4j temporal value.
                # Neo4j's toString(datetime(...)) trims fractional zeros and uses Z.
                episodes=[], created_at={'$t':'datetime', 'v':stamp + 'Z'},
                wary_contract=cc.CONTRACT, wary_review='reviewed structural relationship',
                wary_committed=True, wary_current=True, wary_source_time_known=False,
                wary_reviewer=op['reviewer'], wary_operation_id=op['operation_id'],
                wary_operation_digest=op['receipt_digest'],
                wary_operation_receipt=json.dumps(op, ensure_ascii=False, sort_keys=True),
                wary_evidence=json.dumps(dict(native_references=op['evidence'],
                    structural_witnesses=op['structural_witnesses']), ensure_ascii=False, sort_keys=True),
                wary_uncertainty='Reviewed structural containment; no owner authorship or adoption; source time unknown.')
            graph_write.edge_attributes('PART_OF', {k:v for k,v in props.items()
                if k not in graph_write.CORE_EDGE and k not in ('created_at',)})
            proposed = dict(type='RELATES_TO', start=a, end=b,
                            start_labels='Entity', end_labels='Entity', props=props)
            existing = [r for r in [*identities['relationships'], *relationships] if r['props'].get('uuid') == uid]
            if any(n['uuid'] == uid for n in identities['nodes']) or len(existing) > 1:
                raise rc.Refused('refused: structural relationship UUID collision: ' + uid)
            if existing:
                stored = existing[0]['props']
                try:
                    prior = json.loads(stored[owner.prop('operation_receipt')])
                    cc._check_seal(prior, 'receipt_digest')
                    if any(prior[key] != op[key] for key in ('contract','operation_id','operation','group',
                            'source_uuid','target_uuid','predicate','evidence','structural_witnesses',
                            'source_time_known','authorship')):
                        raise ValueError('prior receipt has different meaning/witnesses')
                    if stored[owner.prop('operation_digest')] != prior['receipt_digest'] or stored[owner.prop('reviewer')] != prior['reviewer']:
                        raise ValueError('prior receipt provenance differs')
                except (KeyError, TypeError, ValueError) as exc:
                    raise rc.Refused('refused: existing structural receipt is invalid: ' + uid) from exc
                # A later review can agree while retaining the earlier reviewer,
                # receipt and application time exactly; never overwrite them.
                review_fields = {'created_at',owner.prop('reviewer'),owner.prop('operation_digest'),owner.prop('operation_receipt')}
                semantics = lambda row: dict(row, props={k:v for k,v in row['props'].items() if k not in review_fields})
                if semantics(existing[0]) != semantics(proposed):
                    raise rc.Refused('refused: existing structural relationship differs: ' + uid)
            else:
                relationships.append(proposed)
                changed = True
        else:
            raise rc.Refused('refused: unsupported reviewed operation')
        by_op_id[op['operation_id']] = dict(operation_id=op['operation_id'], operation=op['operation'],
            effect='operation_prepared' if changed else 'retained_only', applied=False)
    dispositions = [by_op_id[op['operation_id']] for op in operations]
    # One final patch per property, with the original value/absence for rollback.
    for uid, node in virtual.items():
        base = dict(by_uuid[uid]['props'])
        if uid in group_aliases:
            base[owner.prop('aliases')] = group_aliases[uid]
        for row in plan.get('survivor_property_updates', []):
            if row['uuid'] == uid:
                base[row.get('property', CONCEPT_PROPERTY)] = row['after_value']
        for key, value in sorted(node['props'].items()):
            if value != base.get(key):
                updates.append(dict(uuid=uid, property=key, before_present=key in by_uuid[uid]['props'],
                    before_value=by_uuid[uid]['props'].get(key), after_value=value))
    return updates, relationships, dispositions


def add_reviewed_operations(plan, operations, read):
    """Extend the existing plan's exact boundary; not an alternate executor."""
    unique = {}
    for op in operations:
        if op['operation_id'] in unique and unique[op['operation_id']] != op:
            raise rc.Refused('refused: one native operation has conflicting immutable receipts')
        unique[op['operation_id']] = op
    operations = [unique[key] for key in sorted(unique)]
    edge_ops = [op for op in operations if op['operation'] == 'edge_property_patch']
    if edge_ops and (len(edge_ops) != 1 or len(operations) != 1 or plan['groups']):
        raise rc.Refused('refused: edge property operation must be an isolated review')
    retire = {u for g in plan['groups'] for u in g['retire']}
    touched = {n['uuid'] for op in operations for n in op['node_snapshots']}
    if touched & retire:
        raise rc.Refused('refused: operation targets a retiring identity; review again after the fold')
    ids = sorted(touched | set(affected_survivor_ids(plan)))
    nodes, rels = read(ids)
    if touched - {n['uuid'] for n in nodes}:
        raise rc.Refused('refused: operation target/endpoint missing from verified backup')
    relationship_ids = [reviewed_relationship_id(op) for op in operations if op['operation'] == 'add_relationship'] + [op['edge_uuid'] for op in edge_ops]
    if relationship_ids and not hasattr(read, 'identities'):
        raise rc.Refused('refused: structural operation requires complete backup identity lookup')
    identities = read.identities(relationship_ids) if relationship_ids else dict(nodes=[], relationships=[])
    require_edge_operation_nodes(edge_ops, nodes)
    updates, new, dispositions = reviewed_operation_changes(plan, [op for op in operations if op not in edge_ops], nodes, identities)
    if edge_ops and not hasattr(read, 'edge_types'):
        raise rc.Refused('refused: exact backup edge property types required')
    edge_updates, edge_dispositions = reviewed_edge_updates(edge_ops, identities, read.edge_types(relationship_ids) if edge_ops else {})
    dispositions.extend(edge_dispositions)
    # A new containment edge may close a path through existing edges or another
    # addition. Check it against the entire pinned topology, after fold mapping.
    from wary.graph import concept_correspondence as cc
    remap = {u:g['survivor'] for g in plan['groups'] for u in g['retire']}
    adjacency = collections.defaultdict(set)
    for row in [*read.project_topology, *new]:
        adjacency[remap.get(row['start'], row['start'])].add(remap.get(row['end'], row['end']))
    reachable_cache = {}
    for row in new:
        end = row['end']
        seen = reachable_cache.get(end)
        if seen is None:
            pending, seen = [end], set()
            while pending:
                uid = pending.pop()
                if uid not in seen:
                    seen.add(uid)
                    pending.extend(adjacency[uid] - seen)
            reachable_cache[end] = seen
        if row['start'] in seen:
            raise rc.Refused('refused: reviewed structural PART_OF creates a cycle')
    out = cc._clone_value(plan)
    out['before']['survivors'] = {n['uuid']:dig(n) for n in nodes}
    out['before']['survivor_relationships'] = fingerprints(nodes, rels)['relationships']
    out.update(reviewed_operations=operations, operation_property_updates=updates,
               new_structural_relationships=new, operation_dispositions=dispositions)
    if edge_ops:
        out['edge_property_updates'] = edge_updates
    out['counts'].update(reviewed_operations=len(operations), property_fields_added=len(updates),
                         edge_property_fields_added=sum(len(op['attributes']) for op in edge_ops
                                                        if any(u['uuid'] == op['edge_uuid'] for u in edge_updates)),
                         structural_relationships_created=len(new))
    out['plan_digest'] = rc.canonical(out)
    return out


def read_identities(session, uuids):
    """Global UUID preflight, including non-Entity nodes and unrelated endpoints."""
    if not uuids:
        return dict(nodes=[], relationships=[])
    nodes = [enc(r.data()) for r in session.run('MATCH (n) WHERE n.uuid IN $u ' + NODE, u=uuids, temporal=T)]
    rels = [enc(r.data()) for r in session.run('MATCH (a)-[r]->(b) WHERE r.uuid IN $u ' + REL, u=uuids, temporal=T)]
    return dict(nodes=nodes, relationships=rels)


def read_edge_types(session, uuids):
    if not uuids:
        return {}
    rows = list(session.run('MATCH ()-[r]->() WHERE r.uuid IN $u '
                            'RETURN r.uuid AS uuid, [k IN keys(r) | [k, valueType(r[k])]] AS types', u=uuids))
    if len(rows) != len(uuids) or len({r['uuid'] for r in rows}) != len(rows):
        raise rc.Refused('refused: reviewed edge property type read is not unique')
    return {r['uuid']:dict(r['types']) for r in rows}


def require_new_relationship_ids(session, rows):
    identities = read_identities(session, [r['props']['uuid'] for r in rows])
    if identities['nodes'] or identities['relationships']:
        raise rc.Refused('refused: new structural relationship UUID appeared before apply')


def prepared_property_updates(plan, survivors, retired, identities, edge_types=None):
    """Recompute both sources of patches, then emit one final assignment per field."""
    base = concept_property_updates(plan, survivors, retired)
    if base != plan.get('survivor_property_updates', []):
        raise rc.Refused('refused: correspondence property patches differ from the reviewed plan')
    added = []
    if plan.get('reviewed_operations'):
        edge_ops = [op for op in plan['reviewed_operations'] if op['operation'] == 'edge_property_patch']
        require_edge_operation_nodes(edge_ops, survivors)
        added, relationships, dispositions = reviewed_operation_changes(plan, [op for op in plan['reviewed_operations'] if op not in edge_ops], survivors, identities)
        edge_updates, edge_dispositions = reviewed_edge_updates(edge_ops, identities, edge_types or {})
        dispositions.extend(edge_dispositions)
        if (added != plan['operation_property_updates'] or relationships != plan['new_structural_relationships']
                or dispositions != plan['operation_dispositions'] or edge_updates != plan.get('edge_property_updates', [])):
            raise rc.Refused('refused: reviewed operation effects differ from the prepared plan')
    combined = {(row['uuid'], row.get('property', CONCEPT_PROPERTY)):row for row in [*base, *added]}
    return [combined[key] for key in sorted(combined)]


def cmd_correspondence(a):
    correspondence = json.loads(Path(a.correspondence).read_text(encoding='utf-8'))
    sources = json.loads(Path(a.sources).read_text(encoding='utf-8'))
    _, read, source = backup_source(a.from_backup)
    plan = make_correspondence_plan(correspondence, sources, read, source)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"plan-{plan['plan_digest'][:12]}.json"
    path.write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding='utf-8')
    print(json.dumps(dict(plan=str(path), digest=plan['plan_digest'], counts=plan['counts'], problems=plan['problems']), indent=1))


def require_project_topology(session, plan):
    """Pin ALL group PART_OF links, including middle paths outside affected endpoints."""
    operations = plan.get('reviewed_operations', [])
    if (not plan['groups'] and operations
            and all(op.get('operation') in ('property_patch', 'retitle_node') for op in operations)
            and not plan.get('new_structural_relationships') and not plan.get('edge_property_updates')):
        # Node-property patches cannot move or add relationships. The executor
        # still checks the affected nodes and their complete incident boundaries.
        return
    if 'project_topology_before' not in plan:
        if plan.get('correspondence') or operations or plan.get('new_structural_relationships'):
            raise rc.Refused('refused: reviewed structural plan is missing its complete PART_OF topology witness')
        return
    expected = plan['project_topology_before']
    seen = set()
    for row in read_project_topology(session):
        key = rel_key(row)
        if key in seen or expected.get(key) != dig(row):
            raise rc.Refused('refused: complete PART_OF topology changed since reviewed planning')
        seen.add(key)
    if seen != expected.keys():
        raise rc.Refused('refused: complete PART_OF topology changed since reviewed planning')


def cmd_plan(a):
    names = [tuple(x) for x in json.loads(Path(a.names).read_text(encoding='utf-8'))]
    if a.from_backup:
        plan = make_plan(names, *backup_source(a.from_backup))
    else:
        with backup.driver() as d, d.session(database=owner.neo4j_settings()['database']) as s:
            plan = make_plan(names, *database_source(s))
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"plan-{plan['plan_digest'][:12]}.json"
    path.write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding='utf-8')
    print(json.dumps(dict(plan=str(path), digest=plan['plan_digest'], source=plan['source'], counts=plan['counts'],
                          problems=plan['problems'][:20], problem_count=len(plan['problems'])), indent=1))


def cmd_population(a):
    if a.from_backup:
        listing, _, source = backup_source(a.from_backup)
    else:
        with backup.driver() as d, d.session(database=owner.neo4j_settings()['database']) as s:
            listing, _, source = database_source(s)
    groups = shared_groups(listing)
    names, detail, single = [], [], 0
    for key, members in sorted(groups.items()):
        survivor = records.ident(GROUP, 'entity', *key)
        if all(m['uuid'] == survivor for m in members):
            continue  # one node, already the one new writes use
        if len(members) == 1:
            single += 1
            if not a.include_single:
                continue
        kept = [m['name'] for m in members if m['uuid'] == survivor]
        count = collections.Counter(m['name'] for m in members)
        name = kept[0] if kept else sorted(count, key=lambda n: (-count[n], n))[0]
        names.append([name, key[1]])
        detail.append(dict(name=name, label=key[1], nodes=len(members), survivor_exists=bool(kept),
                           spellings=dict(sorted(count.items()))))
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(names, ensure_ascii=False, indent=0), encoding='utf-8')
    out.with_suffix('.detail.json').write_text(json.dumps(dict(source=source, single_node_names_under_an_old_id=single,
                                                               include_single=bool(a.include_single), names=detail),
                                                          ensure_ascii=False, indent=1), encoding='utf-8')
    print(json.dumps(dict(out=str(out), source=source, software_and_assistant_nodes=len(listing),
                          nodes_the_rule_shares=sum(len(m) for m in groups.values()), names=len(names),
                          nodes=sum(d['nodes'] for d in detail), surplus=sum(d['nodes'] - 1 for d in detail),
                          single_node_names_under_an_old_id=single), indent=1))


def create_nodes(t, nodes: list[dict]) -> int:
    made = 0
    for n in nodes:
        label = ':'.join(f'`{x}`' for x in n['labels'])
        made += t.run(f'UNWIND $rows AS row CREATE (n:{label}) SET n = row.props ' + backup.TEMPORAL_SET.format(v='n') +
                      'WITH n, row UNWIND row.vectors AS kv CALL db.create.setNodeVectorProperty(n, kv[0], kv[1])',
                      rows=[backup.split(n['props'])]).consume().counters.nodes_created
    return made


def create_rels(t, rels: list[dict]) -> int:
    by, made = collections.defaultdict(list), 0
    for r in rels:
        by[(r['type'], r['start_labels'], r['end_labels'])].append(dict(backup.split(r['props']), start=r['start'], end=r['end']))
    for (kind, a, b), rows in by.items():
        for i in range(0, len(rows), 500):  # rows per statement: a size choice, not a filter
            made += t.run(f'UNWIND $rows AS row MATCH (a:`{a}` {{uuid: row.start}}), (b:`{b}` {{uuid: row.end}}) '
                          f'CREATE (a)-[r:`{kind}`]->(b) SET r = row.props ' + backup.TEMPORAL_SET.format(v='r') +
                          'WITH r, row UNWIND row.vectors AS kv CALL db.create.setRelationshipVectorProperty(r, kv[0], kv[1])',
                          rows=rows[i:i + 500]).consume().counters.relationships_created
    return made


def need(got: int, want: int, what: str):
    if got != want:
        raise RuntimeError(f'{what}: {got}, expected {want}')


def fingerprints(nodes, rels):
    """Exact encoded properties, labels and endpoints, including unchanged survivor relationships."""
    node_pins = {n['uuid']: dig(n) for n in nodes}
    rel_pins = {rel_key(r): dig(r) for r in rels}
    if len(node_pins) != len(nodes) or len(rel_pins) != len(rels):
        raise rc.Refused('refused: duplicate node/relationship identity in rollback boundary')
    return dict(nodes=node_pins, relationships=rel_pins)


CONCEPT_PROPERTY = owner.prop('concept_correspondence')


def correspondence_label(node):
    """Exact-ID support is separate from automatic name harvesting."""
    from wary.extract import memory_model
    labels = set(node['labels'])
    kinds = labels - {'Entity'}
    # Person consolidation keeps its separate person/collective safeguards. Every
    # other declared type can use explicit reviewed UUIDs; no automatic name rule is widened.
    if ('Entity' not in labels or len(kinds) != 1 or not kinds <= set(memory_model.ENTITY_TYPES) - {'Person'}
            or not node['props'].get(owner.prop('scope'))):
        raise rc.Refused('refused: correspondence requires an existing exactly typed non-Person entity and explicit scope')
    return next(iter(kinds))


def correspondence_entries(node):
    """Read immutable history from either side of a fold; never rewrite old ruling endpoints."""
    from wary.graph import concept_correspondence as cc
    try:
        return cc.stored_history(node['props'])
    except cc.CorrespondenceRefused as exc:
        raise rc.Refused('refused: stored correspondence entry seal differs or history is invalid: ' + str(exc)) from exc


def retained_property_updates(plan, survivors, retired_nodes):
    """Keep compatible node values and native witnesses; unequal scalars require review.

    Core identity/display/time fields belong to the selected survivor. Aliases and
    correspondence history have their own additive handlers. Every other field is
    preserved or refused, including unfamiliar bookkeeping; nothing is silently lost.
    """
    from wary.graph import graph_write
    from wary.extract import memory_model
    skip = {'uuid', 'name', 'group_id', 'created_at', 'name_embedding', owner.prop('aliases'), CONCEPT_PROPERTY}
    nodes = {n['uuid']: n for n in [*survivors, *retired_nodes]}
    updates = []
    for group in plan['groups']:
        original = nodes[group['survivor']]['props']
        combined = dict(original)
        for uid in sorted(group['retire']):
            if uid not in nodes:
                continue  # Legacy callers may request provenance alone; preparation/apply supply all nodes.
            incoming = nodes[uid]['props']
            # A reviewed identity ruling is allowed to join source-local copies.
            # Their original scopes/contracts remain sealed in the immutable
            # correspondence snapshots; the surviving entity is shared.
            # Validate property evidence/receipts before retaining them. The native
            # source check is the writer's earlier responsibility, not inferred here.
            domain = {k:v for k,v in incoming.items() if k in getattr(
                memory_model.ENTITY_TYPES.get(group['label']), 'model_fields', {}) and v is not None}
            if domain:
                graph_write.attributes(group['label'], domain)
                graph_write.attribute_evidence(domain, incoming)
            for key, value in incoming.items():
                if key in skip or key in {owner.prop('scope'), owner.prop('contract'), owner.prop('url'), owner.prop('url_variants')} or value is None:
                    continue
                prior = combined.get(key)
                if key in (owner.prop('attribute_evidence'), owner.prop('entity_bindings')):
                    try:
                        if key == owner.prop('entity_bindings'):
                            old = graph_write.binding_receipts(prior)
                            new = graph_write.binding_receipts(value)
                            merged = old + [v for v in new if v not in old]
                        else:
                            old = json.loads(prior or '{}')
                            new = json.loads(value)
                            if not isinstance(old, dict) or not isinstance(new, dict):
                                raise ValueError('not evidence maps')
                            merged = dict(old)
                            for field, spans in new.items():
                                if not isinstance(spans, list) or not isinstance(merged.get(field, []), list):
                                    raise ValueError('not evidence lists')
                                merged[field] = merged.get(field, []) + [v for v in spans if v not in merged.get(field, [])]
                        combined[key] = json.dumps(merged, ensure_ascii=False, sort_keys=True)
                    except (TypeError, ValueError) as exc:
                        raise rc.Refused(f'refused: malformed retained {key}: {uid}') from exc
                elif key == owner.prop('roles') and isinstance(value, list) and (prior is None or isinstance(prior, list)):
                    combined[key] = (prior or []) + [v for v in value if v not in (prior or [])]
                elif prior is None or (key == 'summary' and prior == ''):
                    if not graph_write._primitive(value):
                        raise rc.Refused(f'refused: unsupported retained property {key} on {uid}; explicit review required')
                    combined[key] = value
                elif prior != value and not (key == 'summary' and value == ''):
                    raise rc.Refused('refused: incompatible retained node property ' + json.dumps(dict(
                        survivor=group['survivor'], retired=uid, field=key, stored=prior, incoming=value,
                        stored_evidence=combined.get(owner.prop('attribute_evidence')),
                        incoming_evidence=incoming.get(owner.prop('attribute_evidence'))), ensure_ascii=False))
        for key in sorted(combined):
            if key not in skip and combined[key] != original.get(key):
                updates.append(dict(uuid=group['survivor'], property=key, before_present=key in original,
                                    before_value=original.get(key), after_value=combined[key]))
    return updates


def _parse_url_variants(raw) -> list[dict]:
    if raw is None or raw == '':
        return []
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, list):
            raise ValueError('not a list')
        out = []
        for item in parsed:
            if not isinstance(item, dict) or not isinstance(item.get('url'), str) or not item['url'].strip():
                raise ValueError('invalid url_variants entry')
            out.append(item)
        return out
    except (TypeError, ValueError) as exc:
        raise rc.Refused(owner.schema_text('refused: malformed existing wary_url_variants')) from exc


def _url_property_updates(group: dict, survivor_node: dict, retired_by_uuid: dict[str, dict]) -> list[dict]:
    """Preserve canonical wary_url and deduplicated wary_url_variants across merged nodes.

    When the survivor lacks wary_url, promote the first non-empty retired URL in deterministic
    sorted-UUID order and keep every distinct original URL with its source UUID/name.
    """
    url_prop = owner.prop('url')
    variants_prop = owner.prop('url_variants')
    props = survivor_node['props']
    raw_survivor_url = props.get(url_prop)
    survivor_url = raw_survivor_url if isinstance(raw_survivor_url, str) and raw_survivor_url.strip() else None

    prior_variants_raw = props.get(variants_prop)
    old_variants = _parse_url_variants(prior_variants_raw)

    combined: list[dict] = []
    seen_urls: set[str] = set()

    def add_variant(item: dict) -> None:
        url = item['url']
        if url not in seen_urls:
            seen_urls.add(url)
            combined.append(item)

    for item in old_variants:
        add_variant(item)

    if survivor_url is not None:
        add_variant(dict(node_uuid=survivor_node['uuid'], name=props.get('name'), url=survivor_url))

    retired_had_variants = False
    promoted_url: str | None = None
    for uid in sorted(group['retire']):
        node = retired_by_uuid.get(uid)
        if node is None:
            continue
        nprops = node['props']
        nurl = nprops.get(url_prop)
        has_nurl = isinstance(nurl, str) and bool(nurl.strip())
        if has_nurl and survivor_url is None and promoted_url is None:
            promoted_url = nurl
        retired_variants = _parse_url_variants(nprops.get(variants_prop))
        if retired_variants:
            retired_had_variants = True
            for item in retired_variants:
                if survivor_url is None and promoted_url is None:
                    promoted_url = item['url']
                add_variant(item)
        if has_nurl:
            add_variant(dict(node_uuid=uid, name=nprops.get('name'), url=nurl))

    updates: list[dict] = []
    url_promoted = survivor_url is None and promoted_url is not None
    if url_promoted:
        updates.append(dict(
            uuid=group['survivor'],
            property=url_prop,
            before_present=url_prop in props and raw_survivor_url is not None,
            before_value=raw_survivor_url,
            after_value=promoted_url,
        ))

    should_write_variants = bool(combined) and (
        len(combined) > 1 or url_promoted or retired_had_variants or bool(old_variants)
    )
    if should_write_variants and combined != old_variants:
        updates.append(dict(
            uuid=group['survivor'],
            property=variants_prop,
            before_present=variants_prop in props and prior_variants_raw is not None,
            before_value=prior_variants_raw,
            after_value=json.dumps(combined, ensure_ascii=False, sort_keys=True, separators=(',', ':')),
        ))
    return updates


def concept_property_updates(plan, survivors, retired_nodes=()):
    """Immutable history and compatible property transfer; ordinary name plans retain their old contract."""
    if 'correspondence' not in plan:
        return []
    from wary.graph import concept_correspondence as cc
    decisions = {d['ruling_id']: d for d in plan['correspondence']['decisions']}
    nodes = {n['uuid']: n for n in survivors}
    updates = []
    for group in plan['groups']:
        if (group['survivor'] not in nodes
                or group['label'] != correspondence_label(nodes[group['survivor']])):
            raise rc.Refused('refused: concept provenance needs an existing correctly typed survivor')
        props = nodes[group['survivor']]['props']
        present = CONCEPT_PROPERTY in props
        raw = props.get(CONCEPT_PROPERTY)
        entries = correspondence_entries(nodes[group['survivor']])
        by_id = {entry['ruling_id']: entry for entry in entries}
        added = False
        retired = {n['uuid']: n for n in retired_nodes}
        for uid in sorted(group['retire']):
            for entry in correspondence_entries(retired[uid]) if uid in retired else []:
                if entry['ruling_id'] in by_id:
                    if by_id[entry['ruling_id']] != entry:
                        raise rc.Refused('refused: an inherited ruling ID has conflicting correspondence content')
                    continue
                entries.append(entry)
                by_id[entry['ruling_id']] = entry
                added = True
        for ruling_id in sorted(group['decision_ids']):
            decision = decisions[ruling_id]
            cc._check_seal(decision, 'receipt_digest')
            entry = {key: decision[key] for key in ('group','ruling_id','resolution','scope','meaning','decided_by','evidence','survivor_uuid')}
            entry['subjects'] = [dict(uuid=n['uuid'], name=n['properties']['name']) for n in decision['node_snapshots']]
            entry['ruling_receipt_digest'] = decision['receipt_digest']
            entry['application'] = dict(subject_selection_by='implementation', survivor_selection_by='implementation')
            entry['entry_digest'] = cc.eb._digest(entry)
            if ruling_id in by_id:
                if by_id[ruling_id] != entry:
                    raise rc.Refused('refused: an existing ruling ID has conflicting correspondence content')
                continue
            entries.append(entry)
            by_id[ruling_id] = entry
            added = True
        try:
            cc.history_mapping(entries, plan.get('group', GROUP), {
                uid:g['survivor'] for g in plan['groups'] for uid in g['retire']})
        except cc.CorrespondenceRefused as exc:
            raise rc.Refused('refused: ' + str(exc)) from exc
        if added:
            updates.append(dict(uuid=group['survivor'], before_present=present, before_value=raw,
                after_value=json.dumps(entries, ensure_ascii=False, sort_keys=True, separators=(',', ':'))))
        # Source-local scope and contract values are retained in each sealed
        # ruling snapshot. A consolidated identity is shared across those scopes.
        if props.get(owner.prop('scope')) != 'shared':
            updates.append(dict(uuid=group['survivor'], property=owner.prop('scope'), before_present=True,
                                before_value=props.get(owner.prop('scope')), after_value='shared'))
        updates.extend(_url_property_updates(group, nodes[group['survivor']], retired))
    return updates + retained_property_updates(plan, survivors, retired_nodes)


def expected_after(survivors, survivor_rels, old, new_nodes, new_rels, enrich, property_updates=(), edge_updates=()):
    """Predict the state rollback may undo, before the transaction and its receipt are written."""
    nodes = {n['uuid']: dict(n, props=dict(n['props'])) for n in survivors + new_nodes}
    for row in enrich:
        nodes[row['uuid']]['props'][owner.prop('aliases')] = row['aliases']
    for row in property_updates:
        nodes[row['uuid']]['props'][row.get('property', CONCEPT_PROPERTY)] = row['after_value']
    # A relationship may be seen from both an old node and a survivor. Replace it once.
    removed = {rel_key(r) for r in old}
    rels = [copy.deepcopy(r) for r in survivor_rels if rel_key(r) not in removed] + new_rels
    for update in edge_updates:
        target = [r for r in rels if rel_key(r) == update['uuid']]
        if len(target) != 1:
            raise rc.Refused('refused: reviewed edge absent or duplicated in after-image')
        target[0]['props'].update(update['attributes'])
    return fingerprints(list(nodes.values()), rels)


def require_images(session, ids, expected, what):
    actual = fingerprints(*read_touched(session, ids))
    if actual != expected:
        raise rc.Refused(f'refused: {what}; no transaction changes committed')


def prepare_changes(plan, nodes, old, survivors_before, survivor_rels):
    """The existing apply transformation, isolated so its exact saved rows can be rehearsed without a database."""
    kept = {n['uuid']: n for n in survivors_before}
    by_uuid = {n['uuid']: n for n in nodes}
    remap = {u: g['survivor'] for g in plan['groups'] for u in g['retire']}

    def aliases(g):
        had = set(kept.get(g['survivor'], dict(props={}))['props'].get(owner.prop('aliases')) or [])
        for u in g['retire']:
            had |= set(by_uuid[u]['props'].get(owner.prop('aliases')) or [])
        return records.clean_aliases(g['name'], had | set(g['spellings']))

    new_nodes = []
    for g in plan['groups']:
        if g['survivor'] in kept:
            continue
        members = [by_uuid[u] for u in g['retire']]
        base = (sorted((m for m in members if m['props']['name'] == g['name']), key=lambda m: m['uuid']) or
                sorted(members, key=lambda m: m['uuid']))[0]
        props = owner.schema_dict(base['props'], uuid=g['survivor'], name=g['name'], wary_scope='shared', summary='',
                     created_at=min((m['props']['created_at'] for m in members), key=lambda v: v['v']))
        props.pop(owner.prop('aliases'), None)
        if aliases(g):
            props[owner.prop('aliases')] = aliases(g)
        new_nodes.append(dict(uuid=g['survivor'], labels=base['labels'], props=props))
    enrich = [dict(uuid=g['survivor'], aliases=aliases(g)) for g in plan['groups']
              if g['survivor'] in kept and aliases(g) != sorted(kept[g['survivor']]['props'].get(owner.prop('aliases')) or [])]
    # Mention identity is derived from its episode and entity. Use the projector's survivor identity on replay.
    seen = {r['props']['uuid']:r for r in survivor_rels if r['type'] == 'MENTIONS' and r['end'] in kept}
    retired_self = set((plan.get('correspondence') or {}).get('retired_self_part_of_uuids') or ())
    doc_problems = _retire_document_and_uuid_problems(nodes, old, remap=remap, retired_self=retired_self)
    if doc_problems:
        raise rc.Refused('refused: ' + '; '.join(doc_problems))
    new, dropped = [], []
    for r in sorted(old, key=lambda r: (r['type'], rel_key(r))):
        start, end = remap.get(r['start'], r['start']), remap.get(r['end'], r['end'])
        if start == end:
            if (rel_key(r) in retired_self and r['type'] == 'RELATES_TO'
                    and r['props'].get('name') == 'PART_OF' and r['props'].get(owner.prop('contract')) == owner.contract('project')):
                dropped.append(r)
                continue
            raise rc.Refused(f"refused: {rel_key(r)} would join a node to itself")
        props = dict(r['props'])
        if r['type'] == 'MENTIONS':
            if props['uuid'] != records.ident(GROUP, 'mentions', r['start'], r['end']):
                raise rc.Refused(f"refused: mention {props['uuid']} does not carry the id the projector derives; not safe to re-key")
            props['uuid'] = records.ident(GROUP, 'mentions', start, end)
            if props['uuid'] in seen:
                existing = seen[props['uuid']]
                # Creation time is provenance too. Different metadata is not a
                # duplicate merely because endpoints derive the same UUID.
                if existing['props'] != props or (existing['start'], existing['end']) != (start, end):
                    raise rc.Refused(f"refused: rekeyed mention metadata collision: {rel_key(r)}")
                dropped.append(r)
                continue
            seen[props['uuid']] = dict(r, start=start, end=end, props=props)
        if 'source_uuid' in props:
            props['source_uuid'], props['target_uuid'] = start, end
        new.append(dict(r, start=start, end=end, props=props))
    bridge_conflicts = _duplicate_structural_bridge_problems(old, survivor_rels, remap, group=plan.get('group', GROUP))
    if bridge_conflicts:
        raise rc.Refused('refused: ' + '; '.join(bridge_conflicts))
    new.extend(plan.get('new_structural_relationships', []))
    # Duplicate identities must refuse before the transaction or receipt.
    fingerprints(new_nodes, new)
    return new_nodes, enrich, new, dropped


def _skip_backup_meta(directory: str) -> dict:
    bdir = Path(directory).resolve()
    mpath = bdir / 'manifest.json'
    if not mpath.is_file():
        raise rc.Refused(f'refused: backup manifest missing at {mpath}')
    raw = mpath.read_bytes()
    manifest = json.loads(raw.decode('utf-8'))
    if manifest.get('group') != GROUP:
        raise rc.Refused(f"refused: backup group {manifest.get('group')} != {GROUP}")
    return dict(
        dir=str(bdir),
        created_at=manifest.get('created_at'),
        manifest_sha256=hashlib.sha256(raw).hexdigest(),
        verification_skipped=True,
        bypassed_protection='backup file checksums, freshness and touched-item containment skipped; live before/after-image checks and pre-transaction receipt remain active',
    )


def current_staged_summary(plan_path, plan):
    summary_path = plan_path.with_name('staged_summary.json')
    if not summary_path.is_file():
        raise rc.Refused('This staging publication is incomplete. Stage again.')
    summary = json.loads(summary_path.read_text(encoding='utf-8'))
    digest = rc.canonical(plan)
    if (plan.get('plan_digest') != digest or summary.get('plan_digest') != digest
            or summary.get('applied_to_production')):
        raise rc.Refused('The staged summary must identify this unapplied plan. Stage again.')
    return summary


def cmd_apply(a):
    plan_path = Path(a.plan)
    # A direct wary fold invocation on a Librarian publication uses its manual
    # entry point, so it acquires the workspace lock and publishes the same report.
    if (plan_path.name == 'plan.json' and plan_path.parent.name == 'staged'
            and ((plan_path.parent / 'publication.lock').exists()
                 or (plan_path.parent / 'staged_summary.json').exists())):
        from wary.librarian import reconcile_pipeline
        return reconcile_pipeline.cmd_apply(argparse.Namespace(**vars(a), workspace=plan_path.parent.parent))
    plan = json.loads(plan_path.read_text(encoding='utf-8'))
    return apply_human_confirmed(a, plan_path, plan)


def apply_human_confirmed(a, plan_path, plan):
    rc.gate(plan, a.confirm, APPROVAL_ENV)
    if os.environ.get(APPROVAL_ENV) != a.confirm:
        raise rc.Refused(f'refused: {APPROVAL_ENV} must equal the full reviewed digest')
    return _apply(a, plan_path, plan, authorization='human_confirmed')


def apply_delegated_reconcile(a, *, sources):
    """Internal Librarian entry point. Manual fold CLI cannot select this authorization."""
    if getattr(a, 'skip_backup_verification', False):
        raise rc.Refused('refused: delegated reconciliation requires a verified backup')
    from wary.graph import concept_correspondence as cc
    plan_path = Path(a.plan)
    plan = json.loads(plan_path.read_text(encoding='utf-8'))
    digest = rc.canonical(plan)
    if a.confirm != digest or plan.get('plan_digest') != digest or plan.get('problems'):
        raise rc.Refused('refused: delegated reconciliation requires an intact, problem-free staged digest')
    source = plan.get('source', {})
    correspondence = plan.get('correspondence')
    if (plan.get('kind') != 'named-thing-fold' or plan.get('group') != GROUP
            or source.get('kind') != 'database' or source.get('scratch') is not False
            or not isinstance(plan.get('project_topology_before'), dict) or not correspondence
            or correspondence.get('group') != GROUP or correspondence.get('status') != 'ready'):
        raise rc.Refused('refused: delegation requires a reviewed reconciliation with a preserved topology witness')
    cc.validate_plan(correspondence, sources)
    manifest = correspondence['manifest']
    validated_nodes = {n['uuid']: n for n in manifest['nodes']}
    by_uuid = {n['uuid']: dict(labels=n['labels'], props=n['properties']) for n in manifest['nodes']}
    if plan['groups'] != reviewed_groups(correspondence, by_uuid):
        raise rc.Refused('refused: delegated fold groups differ from witnessed merge decisions')
    effects = {}
    for decision in correspondence['decisions']:
        if decision['resolution'] != 'same':
            raise rc.Refused('refused: only reviewed identity merges can retire nodes in a delegated fold')
        effects[decision['ruling_id']] = decision['evidence']
    operations = plan.get('reviewed_operations', [])
    for op in operations:
        if not (op['operation'] == 'retitle_node' or
                (op['operation'] == 'add_relationship' and op.get('predicate') == 'PART_OF')):
            raise rc.Refused('refused: delegated operations are limited to retitle and PART_OF')
        cc.validate_operation(op, manifest, sources, _validated_nodes=validated_nodes)
        effects[op['operation_id']] = op['evidence']
    if plan.get('edge_property_updates') or (not operations and
            (plan.get('operation_property_updates') or plan.get('new_structural_relationships'))):
        raise rc.Refused('refused: staged effects exceed the reviewed reconciliation')
    coverage = source.get('reconcile_witnesses')
    if not effects or not isinstance(coverage, dict) or coverage.keys() != effects.keys():
        raise rc.Refused('refused: every delegated effect must carry its cited episode witnesses')
    fields = ('source_ref', 'native_id', 'quote', 'start')
    for effect_id, evidence in effects.items():
        witnesses = coverage[effect_id]
        if (not isinstance(witnesses, dict) or not witnesses or not all(witnesses)
                or not all(isinstance(span, dict) for span in witnesses.values())
                or {tuple(span.get(k) for k in fields) for span in witnesses.values()}
                != {tuple(span[k] for k in fields) for span in evidence}):
            raise rc.Refused('refused: cited episodes must resolve to the sealed exact native witnesses')
    return _apply(a, plan_path, plan, authorization='delegated_reconcile')


def _write_durable_json(path, payload):
    """Publish a complete file after flushing its contents; a partial temporary file is never a commit marker."""
    pending = path.with_suffix('.tmp')
    try:
        with pending.open('x', encoding='utf-8') as stream:
            json.dump(payload, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


def _backup_must_contain(plan: dict) -> list[str]:
    """Return every UUID mutated by fold apply/rollback that the verified backup must hold.

    Untouched `before['survivor_relationships']` stay enforced by live Neo4j
    before/after boundary checks (`require_images` / `fingerprints`) but are
    excluded from backup containment so live ingests onto active hubs after a
    fresh backup do not invalidate an otherwise sound 24-hour backup window.
    """
    before = plan['before']
    retire = sorted({u for g in plan['groups'] for u in g['retire']} | set(before['nodes']))
    survivors = list(before['survivors'])
    moved_rels = [k for k in before['relationships'] if '|' not in k]
    patched_edges = [
        op['edge_uuid']
        for op in plan.get('reviewed_operations', [])
        if op.get('operation') == 'edge_property_patch' and op.get('edge_uuid')
    ]
    return list(dict.fromkeys([*retire, *survivors, *moved_rels, *patched_edges]))


def _apply(a, plan_path, plan, *, authorization):
    if plan.get('source', {}).get('scratch', False) is not False:
        raise rc.Refused('Refusing a legacy scratch plan against the configured database.')
    retire = sorted({u for g in plan['groups'] for u in g['retire']})
    if getattr(a, 'skip_backup_verification', False):
        bk = _skip_backup_meta(a.backup)
        print(json.dumps(dict(disclosure='--skip-backup-verification used', bypassed=bk['bypassed_protection'])))
    else:
        bk = rc.check_backup(a.backup, _backup_must_contain(plan),
                             max_age_hours=rc.BACKUP_MAX_AGE_HOURS,
                             recovery_target=owner.neo4j_settings() if authorization == 'delegated_reconcile' else None)
    gpu_guard = (
        gpu.owner('named-thing fold (wary/graph/fold.py)', wait=60)
        if owner.local_embedding_uses_gpu()
        else nullcontext()
    )
    with _fold_lock(), gpu_guard, backup.driver() as d, d.session(database=owner.neo4j_settings()['database']) as s:
        nodes, old = read_touched(s, retire)
        if {n['uuid']: dig(n) for n in nodes} != plan['before']['nodes'] or {rel_key(r): dig(r) for r in old} != plan['before']['relationships']:
            raise rc.Refused('refused: the graph has changed since the plan was made; plan again')
        survivor_ids = affected_survivor_ids(plan)
        survivors_before, survivor_rels = read_touched(s, survivor_ids)
        if {n['uuid']: dig(n) for n in survivors_before} != plan['before']['survivors']:
            raise rc.Refused('refused: a surviving node has changed since the plan was made; plan again')
        if ('survivor_relationships' in plan['before']
                and fingerprints(survivors_before, survivor_rels)['relationships'] != plan['before']['survivor_relationships']):
            raise rc.Refused('refused: affected incident relationships changed since reviewed preparation')
        new_nodes, enrich, new, dropped = prepare_changes(plan, nodes, old, survivors_before, survivor_rels)
        if any(not row['props'].get('uuid') or '|' in row['props']['uuid'] for row in new):
            raise rc.Refused('refused: moved relationships must carry exact IDs for rollback')
        edge_ids = [reviewed_relationship_id(op) for op in plan.get('reviewed_operations', [])
                    if op['operation'] == 'add_relationship'] + [op['edge_uuid'] for op in plan.get('reviewed_operations', [])
                                                                 if op['operation'] == 'edge_property_patch']
        updates = prepared_property_updates(plan, survivors_before, nodes, read_identities(s, edge_ids),
                                            read_edge_types(s, [op['edge_uuid'] for op in plan.get('reviewed_operations', []) if op['operation'] == 'edge_property_patch']))
        prepared_at = datetime.now(timezone.utc)
        receipt_path = plan_path.parent / f"applied-{prepared_at.strftime('%Y%m%dT%H%M%S.%fZ')}" / 'receipt.json'
        receipt_path.parent.mkdir(parents=True)
        receipt = dict(plan=plan, state='prepared', prepared_at=prepared_at.isoformat(),
                       authorization=authorization, backup=bk, scratch=False, retired_nodes=nodes, old_relationships=old,
                       survivors_before=survivors_before, survivors_enriched=enrich,
                       new_nodes=new_nodes, new_relationship_ids=[rel_key(r) for r in new], dropped_duplicate_mentions=[rel_key(r) for r in dropped],
                       mentions_rekeyed=sum(r['type'] == 'MENTIONS' for r in new))
        if updates:
            receipt['survivor_property_updates'] = updates
        edge_updates = plan.get('edge_property_updates', [])
        if edge_updates:
            receipt['edge_property_updates'] = edge_updates
        receipt['after_images'] = expected_after(survivors_before, survivor_rels, old, new_nodes, new, enrich, updates, edge_updates)
        receipt['receipt_digest'] = dig(receipt)
        _write_durable_json(receipt_path, receipt)

        def work(t):
            require_project_topology(t, plan)
            require_images(t, retire, dict(nodes=plan['before']['nodes'], relationships=plan['before']['relationships']),
                           'retired-node before-images changed before apply')
            require_images(t, survivor_ids, fingerprints(survivors_before, survivor_rels),
                           'survivor boundary changed before apply')
            require_new_relationship_ids(t, plan.get('new_structural_relationships', []))
            if edge_updates:
                edge_uuids = [u['uuid'] for u in edge_updates]
                actual, _ = reviewed_edge_updates([op for op in plan['reviewed_operations'] if op['operation'] == 'edge_property_patch'],
                                                  read_identities(t, edge_uuids), read_edge_types(t, edge_uuids))
                if actual != edge_updates:
                    raise rc.Refused('refused: reviewed edge before-image changed in transaction')
            need(t.run('MATCH (a)-[r]->(b) WHERE (a:Entity AND a.uuid IN $u) OR (b:Entity AND b.uuid IN $u) DELETE r', u=retire)
                 .consume().counters.relationships_deleted, len(old), 'relationships removed from retired nodes')
            need(create_nodes(t, new_nodes), len(new_nodes), 'survivors created')
            need(t.run(owner.schema_text('UNWIND $rows AS row MATCH (n:Entity {uuid: row.uuid, group_id: $g}) SET n.wary_aliases = row.aliases RETURN count(n) AS c'),
                       rows=enrich, g=GROUP).single()['c'], len(enrich), 'existing survivors given aliases')
            if updates:
                need(t.run('UNWIND $rows AS row MATCH (n:Entity {uuid:row.uuid, group_id:$g}) '
                           'SET n += row.properties RETURN count(n) AS c',
                           rows=[dict(uuid=row['uuid'], properties={row.get('property', CONCEPT_PROPERTY):row['after_value']})
                                 for row in updates], g=GROUP).single()['c'], len(updates), 'retained properties/history appended')
            for row in edge_updates:
                count = t.run('MATCH (a:Entity {uuid:$a})-[r:RELATES_TO {uuid:$u, group_id:$g}]->(b:Entity {uuid:$b}) '
                              'SET r += $properties RETURN count(r) AS c', a=row['source'], b=row['target'],
                              u=row['uuid'], g=GROUP, properties=row['attributes']).single()['c']
                need(count, 1, 'reviewed edge properties added')
                if read_edge_types(t, [row['uuid']])[row['uuid']] != row['after']['types']:
                    raise rc.Refused('refused: reviewed edge after-image property types differ')
            need(create_rels(t, new), len(new), 'relationships created on survivors')
            need(t.run('MATCH (n:Entity {group_id: $g}) WHERE n.uuid IN $u AND NOT (n)--() DELETE n', g=GROUP, u=retire)
                 .consume().counters.nodes_deleted, len(retire), 'retired nodes removed')
            need(t.run('MATCH (a)-[r:RELATES_TO]->(b) WHERE (a.uuid IN $u OR b.uuid IN $u) AND (r.source_uuid <> a.uuid OR r.target_uuid <> b.uuid) '
                       'RETURN count(r) AS c', u=survivor_ids).single()['c'], 0, 'relationships whose stored ends disagree')
            require_images(t, survivor_ids, receipt['after_images'], 'fold after-images differ from its receipt')
        s.execute_write(work)
        marker_path = receipt_path.with_name('committed.json')
        try:
            _write_durable_json(marker_path, dict(state='committed', committed_at=datetime.now(timezone.utc).isoformat(),
                plan_digest=plan['plan_digest'], receipt_digest=receipt['receipt_digest']))
        except OSError as exc:
            raise RuntimeError(f'Fold committed, but the commit marker could not be saved. '
                               f'Check the live images against {receipt_path} before retrying.') from exc
    print(json.dumps(dict(receipt=str(receipt_path), commit_marker=str(marker_path), authorization=authorization, names=len(plan['groups']), nodes_retired=len(retire), survivors_created=len(new_nodes),
                          relationships_moved=len(new), duplicate_mentions_dropped=len(dropped)), indent=1))
    return receipt_path


def cmd_rollback(a):
    receipt = json.loads(Path(a.receipt).read_text(encoding='utf-8'))
    plan = receipt['plan']
    rc.gate(plan, a.confirm, APPROVAL_ENV)
    if 'after_images' not in receipt or receipt.get('receipt_digest') != dig({k: v for k, v in receipt.items() if k != 'receipt_digest'}):
        raise rc.Refused('refused: receipt has no intact exact after-images; use the verified backup, never an unguarded rollback')
    if receipt.get('scratch') is not False:
        raise rc.Refused('refused: this receipt was written against the other database')
    if getattr(a, 'skip_backup_verification', False) or receipt['backup'].get('verification_skipped'):
        bk = _skip_backup_meta(receipt['backup']['dir'])
        print(json.dumps(dict(disclosure='--skip-backup-verification used', bypassed=bk['bypassed_protection'])))
    else:
        bk = rc.check_backup(receipt['backup']['dir'], _backup_must_contain(plan), max_age_hours=None)
    # Older receipts use earlier prose for the skipped checks. Compare the
    # pinned manifest identity and verification mode independently of wording.
    if ({k: v for k, v in bk.items() if k != 'bypassed_protection'}
            != {k: v for k, v in receipt['backup'].items() if k != 'bypassed_protection'}):
        raise rc.Refused('refused: rollback backup differs from the verified apply backup')
    ids = [k for k in receipt['new_relationship_ids'] if '|' not in k]
    need(len(ids), len(receipt['new_relationship_ids']), 'moved relationships that carry an id')
    gpu_guard = (
        gpu.owner('named-thing fold rollback', wait=60)
        if owner.local_embedding_uses_gpu()
        else nullcontext()
    )
    with _fold_lock(), gpu_guard, backup.driver() as d, d.session(database=owner.neo4j_settings()['database']) as s:
        def work(t):
            survivor_ids = affected_survivor_ids(plan)
            require_images(t, survivor_ids, receipt['after_images'], 'a survivor or its relationships changed after apply; restore from backup instead')
            for row in receipt.get('edge_property_updates', []):
                found = read_identities(t, [row['uuid']])
                pending, _ = reviewed_edge_updates([op for op in plan['reviewed_operations'] if op['operation'] == 'edge_property_patch'],
                                                   found, read_edge_types(t, [row['uuid']]))
                if pending:
                    raise rc.Refused('refused: reviewed edge no longer has exact after-image')
                original = row['before']['properties']
                values = {k: original.get(k) for k in row['attributes']}
                count = t.run('MATCH (a:Entity {uuid:$a})-[r:RELATES_TO {uuid:$u, group_id:$g}]->(b:Entity {uuid:$b}) '
                              'SET r += $properties RETURN count(r) AS c', a=row['source'], b=row['target'],
                              u=row['uuid'], g=GROUP, properties=values).single()['c']
                need(count, 1, 'reviewed edge properties restored')
                if read_edge_types(t, [row['uuid']])[row['uuid']] != row['before']['types']:
                    raise rc.Refused('refused: reviewed edge rollback property types differ')
            need(t.run('MATCH ()-[r]->() WHERE r.uuid IN $u DELETE r', u=ids).consume().counters.relationships_deleted, len(ids), 'moved relationships removed')
            need(t.run('MATCH (n:Entity {group_id: $g}) WHERE n.uuid IN $u AND NOT (n)--() DELETE n', g=GROUP, u=[n['uuid'] for n in receipt['new_nodes']])
                 .consume().counters.nodes_deleted, len(receipt['new_nodes']), 'created survivors removed')
            was = {n['uuid']: n['props'].get(owner.prop('aliases')) for n in receipt['survivors_before']}
            for e in receipt['survivors_enriched']:
                if was[e['uuid']] is None:
                    c = t.run(owner.schema_text('MATCH (n:Entity {uuid: $u, group_id: $g}) REMOVE n.wary_aliases RETURN count(n) AS c'), u=e['uuid'], g=GROUP).single()['c']
                else:
                    c = t.run(owner.schema_text('MATCH (n:Entity {uuid: $u, group_id: $g}) SET n.wary_aliases = $a RETURN count(n) AS c'), u=e['uuid'], g=GROUP, a=was[e['uuid']]).single()['c']
                need(c, 1, 'survivor aliases restored')
            original_survivors = {n['uuid']:n['props'] for n in receipt['survivors_before']}
            for row in receipt.get('survivor_property_updates', []):
                props = original_survivors[row['uuid']]
                key = row.get('property', CONCEPT_PROPERTY)
                count = t.run('MATCH (n:Entity {uuid:$u, group_id:$g}) '
                              'SET n += $properties RETURN count(n) AS c',
                              u=row['uuid'], g=GROUP, properties={key:props.get(key)}).single()['c']
                need(count, 1, 'exact retained property/history restored')
            need(create_nodes(t, receipt['retired_nodes']), len(receipt['retired_nodes']), 'retired nodes restored')
            need(create_rels(t, receipt['old_relationships']), len(receipt['old_relationships']), 'relationships restored')
            require_images(t, sorted({u for g in plan['groups'] for u in g['retire']}),
                           dict(nodes=plan['before']['nodes'], relationships=plan['before']['relationships']),
                           'rollback did not restore retired-node before-images')
            restored_survivors, _ = read_touched(t, sorted(plan['before']['survivors']))
            if {n['uuid']: dig(n) for n in restored_survivors} != plan['before']['survivors']:
                raise rc.Refused('refused: rollback did not restore survivor before-images; no transaction changes committed')
            if 'survivor_relationships' in plan['before']:
                require_images(t, sorted(plan['before']['survivors']), dict(nodes=plan['before']['survivors'],
                    relationships=plan['before']['survivor_relationships']), 'rollback did not restore the complete operation boundary')
        s.execute_write(work)
        nodes, old = read_touched(s, sorted({u for g in plan['groups'] for u in g['retire']}))
        if {n['uuid']: dig(n) for n in nodes} != plan['before']['nodes'] or {rel_key(r): dig(r) for r in old} != plan['before']['relationships']:
            raise SystemExit('ROLLBACK DID NOT RESTORE THE BEFORE-IMAGES; restore from the backup')
        survivors, _ = read_touched(s, sorted(plan['before']['survivors']))
        if {n['uuid']: dig(n) for n in survivors} != plan['before']['survivors']:
            raise SystemExit('ROLLBACK DID NOT RESTORE A SURVIVING NODE; restore from the backup')
        if 'survivor_relationships' in plan['before']:
            require_images(s, sorted(plan['before']['survivors']), dict(nodes=plan['before']['survivors'],
                relationships=plan['before']['survivor_relationships']), 'rollback operation boundary differs')
    print('rolled back; before-images verified')


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='command', required=True)
    p = sub.add_parser('population'); p.add_argument('out'); p.add_argument('--from-backup'); p.add_argument('--include-single', action='store_true')
    p = sub.add_parser('plan'); p.add_argument('names'); p.add_argument('out'); p.add_argument('--from-backup')
    p = sub.add_parser('plan-correspondence'); p.add_argument('correspondence'); p.add_argument('sources'); p.add_argument('out')
    p.add_argument('--from-backup', required=True)
    p = sub.add_parser('apply'); p.add_argument('plan'); p.add_argument('--confirm'); p.add_argument('--backup')
    p.add_argument('--skip-backup-verification', action='store_true')
    p = sub.add_parser('rollback'); p.add_argument('receipt'); p.add_argument('--confirm')
    p.add_argument('--skip-backup-verification', action='store_true')
    a = ap.parse_args()
    {'population': cmd_population, 'plan': cmd_plan, 'plan-correspondence': cmd_correspondence,
     'apply': cmd_apply, 'rollback': cmd_rollback}[a.command](a)


if __name__ == '__main__':
    main()
