"""Three-tier node reconciliation and hierarchy pipeline (cluster -> model run -> guarded stage -> gated apply).

Tier 1 (`cluster`): Deterministic candidate clustering ($0, no LLM). Reuses `person_names.thing_shareable` to skip
    source-local contextual labels ("Assistant", "you", "PRD", "Team newsletter") and groups shareable duplicates,
    unreviewed Project umbrella defects (same-name/65-char children), and cross-type title collisions into bounded
    packets ordered by graph impact.
Tier 2 (`run`): Runs the configured local, cloud, or BYOM model (`live_librarian.py --seed-packet`) under plain
    OpenAI Chat Completions tool calling, local GPU admission (when local), and local receipt logging.
Tier 3 (`stage`): Extracts verified native-source spans and model attribution from each run's receipts,
    prepares sealed `wary-concept-correspondence-1` plans via `fold.prepare_reviewed_plan` (isolating per-packet blockers),
    and splits output into:
      - `staged/plan.json` + `staged/staged_summary.json` (ready for guarded apply; NO database writes during `stage`),
      - `staged/exceptions.json` + `REPORT.md` (compact Tier 3 Exception Queue for deferred/cross-type/conflicted cases).
Manual `apply` uses the fold's two human confirmations. A sweep with explicit
`--auto-apply` delegates only this wave's source-verified reconciliation plan.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.extract import gpu
from wary.graph import backup
from wary.graph import concept_correspondence as cc
from wary.intake import holds, owner
from wary.graph import person_names
from wary.intake.process_lock import locked
from wary.graph import records
from wary.librarian.graph_evidence import canonical_role, episode_references, read_graph_receipts

ROOT = owner.ROOT

GROUP = owner.default_group()
AGENT_PYTHON = owner.resolve_python('WARY_AGENT_PYTHON')
LIVE_LIBRARIAN = Path(__file__).resolve().with_name('live_librarian.py')
DEFAULT_BACKUP = Path(owner.env('RECONCILE_BACKUP') or (ROOT / 'data/backups/latest'))
DEFAULT_MERGE_READINESS = Path(owner.env('MERGE_READINESS') or (ROOT / 'data/runs/reconcile/merge-readiness.json'))
LATEST_POINTER = ROOT / 'data/runs/reconciliation-latest.json'
WORKSPACE_EXCLUDES_NAME = 'excluded_packets.txt'
YIELD_EXIT_CODE = 75
GPU_BUSY_EXIT_CODE = 76  # Child exit only. A deferred reconciliation wave exits 0.
DEFERRED_PASS_STATUSES = frozenset({'yielded_to_owner', 'gpu_busy'})

GENERIC_TOPIC_NAMES = frozenset({
    'reflection', 'testing', 'architecture', 'documentation', 'workflow', 'performance',
    'debugging', 'planning', 'configuration', 'deployment', 'security', 'design',
})


def _active_owner_yield() -> dict | None:
    gate = holds.caller_nightly_gate()
    if gate is not None and not gate['allowed']:
        return dict(reason=gate['reason'], nightly_gate=gate, scope=gate.get('scope', 'nightly'))
    return gpu.active_yield_request(target='reconcile')


def _yield_summary(stage: str, req: dict, **extra) -> dict:
    reason = str(req.get('reason') or 'Owner requested GPU yield')
    print(f'[reconcile] Yielded cleanly to owner request during {stage}: {reason}', flush=True)
    return dict(status='yielded_to_owner', stage=stage, reason=reason, yield_request=req, **extra)


def _is_cooperative_yield_exit(job: Path, stderr: str) -> dict | None:
    last_err = job / 'last-error.json'
    if last_err.is_file():
        try:
            err_data = json.loads(last_err.read_text(encoding='utf-8'))
            if err_data.get('error_type') == 'CooperativeYieldRequested':
                return _active_owner_yield() or dict(reason=err_data.get('error') or 'CooperativeYieldRequested')
        except (OSError, ValueError):
            pass
    if 'CooperativeYieldRequested' in (stderr or ''):
        return _active_owner_yield() or dict(reason='CooperativeYieldRequested')
    return None


def _gpu_busy_trace_reason(stderr: str) -> str | None:
    # Read the terminal exception in each traceback branch. A mention in a source line,
    # a chained cause of another failure, or one Busy in a mixed group is insufficient.
    if not isinstance(stderr, str):
        return None
    lines = [line.lstrip(' \t|+').rstrip() for line in stderr.splitlines()]
    branches = []
    last = ''
    for line in lines:
        if re.fullmatch(r'-{2,}(?: \d+ -{2,})?', line):
            if last and not re.fullmatch(r'(?:Base)?ExceptionGroup: .* \(\d+ sub-exceptions?\)', last):
                branches.append(last)
            last = ''
        elif line:
            last = line
    if last:
        branches.append(last)

    reasons = []
    for branch in branches:
        match = re.fullmatch(r'wary\.extract\.gpu\.Busy:\s*(.+)', branch)
        if match is None:
            # Older launchers imported the same lease module as plain gpu.
            match = re.fullmatch(r'gpu\.Busy:\s*(GPU in use: .+; waited [\d.]+ s)', branch)
        if match is None:
            return None
        reasons.append(match[1])
    return '; '.join(dict.fromkeys(reasons)) or None


def _is_gpu_busy_exit(job: Path, returncode: int | None, stderr: str) -> str | None:
    if returncode != GPU_BUSY_EXIT_CODE:
        return _gpu_busy_trace_reason(stderr or '')
    try:
        receipt = json.loads((job / 'gpu_busy.json').read_text(encoding='utf-8'))
        if isinstance(receipt, dict) and receipt.get('status') == 'gpu_busy' and receipt.get('reason'):
            return str(receipt['reason'])
    except (OSError, ValueError):
        pass
    return _gpu_busy_trace_reason(stderr or '') or 'GPU lease unavailable'


def _is_transient_gpu_busy_pass(folder: Path, res: dict) -> bool:
    if res.get('status') != 'process_error':
        return False
    return bool(_is_gpu_busy_exit(folder, res.get('returncode'), res.get('stderr') or res.get('error') or ''))


def _load_fold():
    from wary.graph import fold
    return fold


def norm_key(text: str) -> str:
    return re.sub(r'[^a-z0-9]+', '', (text or '').lower())


def is_cluster_shareable(types: list[str], name: str) -> bool:
    if not name or not name.strip() or not types or 'Person' in types:
        return False
    primary = types[0]
    if primary in person_names.THING_LABELS:
        return person_names.thing_shareable(primary, name)
    cleaned = person_names.clean(name)
    lowered = cleaned.lower()
    words = lowered.split()
    if not words or lowered in person_names.GENERIC_PHRASES:
        return False
    if len(words) == 1 and words[0] in (person_names.GENERIC_THINGS | GENERIC_TOPIC_NAMES):
        return False
    if len(norm_key(cleaned)) < 3:
        return False
    return True


def _stored_nonmerge_pairs(nodes_by_uuid: dict[str, dict]) -> set[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    for n in nodes_by_uuid.values():
        raw = (n.get('props') or {}).get(owner.prop('concept_correspondence'))
        if not raw:
            continue
        try:
            entries = cc.stored_history({owner.prop('concept_correspondence'): raw})
        except cc.CorrespondenceRefused:
            continue
        for e in entries:
            if e.get('resolution') in {'distinct', 'part', 'related'}:
                uids = sorted(s['uuid'] for s in e.get('subjects', []) if s.get('uuid'))
                for i, a in enumerate(uids):
                    for b in uids[i + 1:]:
                        pairs.add((a, b))
    return pairs


def _scope():
    cfg = owner.neo4j_settings()
    return dict(database=cfg['database'], group=GROUP, target_id=owner.neo4j_target_id(cfg))


def _check_scope(header, expected):
    """A missing pin is unknown. A declared different source is a different workspace."""
    for key, value in expected.items():
        if header.get(key) is not None and header[key] != value:
            raise ValueError(f'Reconciliation {key} differs from the selected graph. Use its own workspace.')
    return all(header.get(key) == value for key, value in expected.items())


def cmd_cluster(args):
    ws = Path(args.workspace)
    ws.mkdir(parents=True, exist_ok=True)
    packets_dir = ws / 'packets'
    packets_dir.mkdir(parents=True, exist_ok=True)

    scope = _scope()
    with backup.driver() as driver, driver.session(database=scope['database'], default_access_mode='READ') as s:
        raw_nodes = s.run(
            owner.schema_text('MATCH (n:Entity {group_id:$g}) '
            'CALL (n) { MATCH (:Entity {group_id:$g})-[r:RELATES_TO {group_id:$g}]->(n) '
            '  WHERE r.wary_committed=true AND r.wary_current=true AND r.invalid_at IS NULL RETURN count(r) AS in_c } '
            'CALL (n) { MATCH (n)-[r:RELATES_TO {group_id:$g}]->(:Entity {group_id:$g}) '
            '  WHERE r.wary_committed=true AND r.wary_current=true AND r.invalid_at IS NULL RETURN count(r) AS out_c } '
            'CALL (n) { MATCH (:Episodic {group_id:$g})-[m:MENTIONS {group_id:$g}]->(n) RETURN count(m) AS mentions } '
            'CALL (n) { MATCH ({group_id:$g})-[p:PASSAGE_OF {group_id:$g}]->(n) RETURN count(p) AS passages } '
            'CALL (n) { MATCH (n)-[a:ARTIFACT_IN {group_id:$g}]->(:Episodic {group_id:$g}) RETURN count(a) AS artifact_in } '
            'RETURN n.uuid AS uuid, n.name AS name, labels(n) AS labels, n.wary_scope AS scope, '
            'n.wary_aliases AS aliases, n.wary_contract AS contract, n.wary_artifact_kind AS artifact_kind, '
            'n{.wary_concept_correspondence} AS props, in_c, out_c, mentions, passages, artifact_in'),
            g=GROUP,
        ).data()

        part_of_rows = s.run(
            owner.schema_text('MATCH (a:Entity {group_id:$g})-[r:RELATES_TO {group_id:$g}]->(b:Entity {group_id:$g}) '
            'WHERE r.name="PART_OF" AND r.wary_committed=true AND r.wary_current=true AND r.invalid_at IS NULL '
            'RETURN a.uuid AS src, b.uuid AS dst, r.uuid AS uuid, coalesce(r.wary_contract, "wary-project") AS contract'),
            g=GROUP,
        ).data()

    by_uuid: dict[str, dict] = {}
    skipped_person = 0
    skipped_contextual = 0
    by_stem: dict[str, set[str]] = defaultdict(set)

    for row in raw_nodes:
        types = sorted(x for x in (row['labels'] or []) if x != 'Entity')
        row['types'] = types
        by_uuid[row['uuid']] = row
        if 'Person' in types:
            skipped_person += 1
            continue
        if not is_cluster_shareable(types, row['name'] or ''):
            skipped_contextual += 1
            continue
        k = norm_key(row['name'] or '')
        if k:
            by_stem[k].add(row['uuid'])
        for alias in (row['aliases'] or []):
            if is_cluster_shareable(types, alias):
                ka = norm_key(alias)
                if ka:
                    by_stem[ka].add(row['uuid'])

    if args.merge_readiness and Path(args.merge_readiness).exists():
        mr = json.loads(Path(args.merge_readiness).read_text(encoding='utf-8'))
        for idx, g in enumerate(mr.get('groups', [])):
            live_ids = [
                n['uuid'] for n in g.get('nodes', [])
                if n['uuid'] in by_uuid and is_cluster_shareable(by_uuid[n['uuid']]['types'], by_uuid[n['uuid']]['name'] or '')
            ]
            if len(live_ids) >= 2:
                key = norm_key(by_uuid[live_ids[0]]['name']) or f'mr{idx}'
                by_stem[key].update(live_ids)

    nonmerge_pairs = _stored_nonmerge_pairs(by_uuid)
    reviewed_links = {
        (r['src'], r['dst']) for r in part_of_rows if r['contract'] == owner.contract('concept-correspondence-1')
    }
    active_links = {(r['src'], r['dst']) for r in part_of_rows}
    children_by_parent: dict[str, list[dict]] = defaultdict(list)
    for r in part_of_rows:
        if r['src'] in by_uuid and r['dst'] in by_uuid and r['src'] != r['dst']:
            children_by_parent[r['dst']].append(r)

    def node_entry(uid: str) -> dict:
        n = by_uuid[uid]
        entry = dict(
            node_uuid=uid,
            node_name=n['name'],
            node_types=n['types'],
            scope=n['scope'],
            aliases=n['aliases'] or [],
            in_claims=n['in_c'],
            out_claims=n['out_c'],
            mentions=n['mentions'],
            passages=int(n.get('passages') or 0),
            artifact_in=int(n.get('artifact_in') or 0),
        )
        if n.get('contract'):
            entry['contract'] = n['contract']
        if n.get('artifact_kind'):
            entry['artifact_kind'] = n['artifact_kind']
        return entry

    packets = []
    seen_sets: set[tuple[str, ...]] = set()
    artifact_contract = owner.contract('artifact')

    # 1. Same-type duplicate packets and mixed-type collision packets
    def _is_indexed_doc(uid: str) -> bool:
        n = by_uuid[uid]
        return bool(
            int(n.get('passages') or 0) > 0
            or int(n.get('artifact_in') or 0) > 0
            or n.get('contract') == artifact_contract
        )

    for stem, raw_uids in sorted(by_stem.items()):
        if len(raw_uids) < 2:
            continue
        type_tuples = {tuple(by_uuid[u]['types']) for u in raw_uids}
        same_type = len(type_tuples) == 1
        if same_type:
            uids = sorted(
                raw_uids,
                key=lambda u: (
                    -(1 if _is_indexed_doc(u) else 0),
                    -int(by_uuid[u].get('passages') or 0),
                    -int(by_uuid[u].get('artifact_in') or 0),
                    -(by_uuid[u]['in_c'] + by_uuid[u]['out_c']),
                    by_uuid[u]['name'] or '',
                    u,
                ),
            )
        else:
            uids = sorted(
                raw_uids,
                key=lambda u: (
                    -(by_uuid[u]['in_c'] + by_uuid[u]['out_c']),
                    -(1 if _is_indexed_doc(u) else 0),
                    -int(by_uuid[u].get('passages') or 0),
                    -int(by_uuid[u].get('artifact_in') or 0),
                    by_uuid[u]['name'] or '',
                    u,
                ),
            )
        # Skip 2-node pairs already settled by a reviewed PART_OF/nonmerge correspondence,
        # or mixed-type pairs already linked via an active PART_OF edge (project_umbrella handles same-name rename hygiene).
        if len(uids) == 2:
            a, b = sorted(uids)
            if (a, b) in nonmerge_pairs or (a, b) in reviewed_links or (b, a) in reviewed_links:
                continue
            if not same_type and ((a, b) in active_links or (b, a) in active_links):
                continue
        sig = tuple(sorted(uids[:12]))
        if sig in seen_sets:
            continue
        seen_sets.add(sig)

        kind = 'same_type_duplicates' if same_type else 'mixed_type_cluster'
        lead_name = by_uuid[uids[0]]['name']
        total_claims = sum(by_uuid[u]['in_c'] + by_uuid[u]['out_c'] for u in uids)
        pid = f"{'dup' if same_type else 'mix'}-{stem[:22]}-{hashlib.sha256(','.join(sorted(uids)).encode()).hexdigest()[:6]}"

        if same_type:
            question = (
                f"Reconcile duplicate {by_uuid[uids[0]]['types'][0]} nodes for {lead_name!r}. "
                f"Verify from their claims and source episodes whether they refer to the exact same entity "
                f"(keep one canonical anchor and merge true same-type duplicates) or distinct project-specific items "
                f"(give distinct descriptive names or defer if ambiguous)."
            )
        else:
            question = (
                f"Organize the cross-type subject cluster around {lead_name!r} "
                f"(types present: {sorted('/'.join(t) for t in type_tuples)}). "
                f"Merge only identical-type duplicates; if a Topic, Event, or Artifact is a sub-aspect or deliverable "
                f"of a Project in this cluster, link it under that Project (with a distinct name if needed); "
                f"use defer when genuine cross-type ambiguity remains."
            )

        defects = ['duplicate_normalized_name']
        if not same_type:
            defects.append('mixed_entity_types')
        priority = total_claims * 2 + len(uids) * 8 + (15 if same_type else 5)
        packets.append(dict(
            packet_id=pid,
            kind=kind,
            focus_title=lead_name,
            stem=stem,
            priority_score=priority,
            total_candidates=len(uids),
            total_claims=total_claims,
            defect_signals=defects,
            question=question,
            seed_nodes=[node_entry(u) for u in uids[:12]],
            overflow_node_uuids=uids[12:],
        ))

    # 2. Project umbrella hygiene packets (same-name unreviewed children, 65+ char truncated children, duplicate child stems)
    for puid, rels in children_by_parent.items():
        parent = by_uuid[puid]
        if 'Project' not in parent['types']:
            continue
        p_stem = norm_key(parent['name'] or '')
        unrev_uids = []
        for r in rels:
            if r['contract'] != owner.contract('concept-correspondence-1') and r['src'] in by_uuid and 'Person' not in by_uuid[r['src']]['types']:
                if r['src'] not in unrev_uids:
                    unrev_uids.append(r['src'])
        if not unrev_uids:
            continue

        same_name = [u for u in unrev_uids if norm_key(by_uuid[u]['name'] or '') == p_stem]
        bloated = [u for u in unrev_uids if len(by_uuid[u]['name'] or '') >= 65]
        child_stems: dict[str, list[str]] = defaultdict(list)
        for u in unrev_uids:
            ck = norm_key(by_uuid[u]['name'] or '')
            if ck:
                child_stems[ck].append(u)
        dup_children = [u for ck, members in child_stems.items() if len(members) >= 2 for u in members]

        flagged = list(dict.fromkeys([*same_name, *bloated, *dup_children]))
        if not flagged:
            continue

        ordered_kids = sorted(
            flagged,
            key=lambda u: (
                0 if u in same_name else (1 if u in bloated else 2),
                -(by_uuid[u]['in_c'] + by_uuid[u]['out_c']),
                u,
            ),
        )
        batch_uids = [puid, *ordered_kids[:10]]
        sig = tuple(sorted(batch_uids))
        if sig in seen_sets:
            continue
        seen_sets.add(sig)

        defects = []
        if same_name:
            defects.append(f'same_name_children:{len(same_name)}')
        if bloated:
            defects.append(f'bloated_65char_children:{len(bloated)}')
        if dup_children:
            defects.append(f'duplicate_child_stems:{len(dup_children)}')

        total_claims = sum(by_uuid[u]['in_c'] + by_uuid[u]['out_c'] for u in batch_uids)
        pid = f"umb-{p_stem[:22]}-{hashlib.sha256(puid.encode()).hexdigest()[:6]}"
        question = (
            f"Organize Project {parent['name']!r} and its unreviewed child subjects. "
            f"Keep {parent['name']!r} as the canonical Project anchor, merge any duplicate same-type Project or "
            f"duplicate child Topic copies that cover the exact same deliberation, and rename/link distinct child "
            f"sub-topics under {parent['name']!r} with concise descriptive titles (never identical to the parent)."
        )
        priority = total_claims + len(same_name) * 20 + len(bloated) * 15 + len(dup_children) * 8
        packets.append(dict(
            packet_id=pid,
            kind='project_umbrella',
            focus_title=parent['name'],
            stem=p_stem,
            priority_score=priority,
            total_candidates=1 + len(ordered_kids),
            total_claims=total_claims,
            defect_signals=defects,
            question=question,
            seed_nodes=[node_entry(u) for u in batch_uids],
            overflow_node_uuids=ordered_kids[10:],
        ))

    # Wave A (`same_type_duplicates` + `project_umbrella`) drains ahead of Wave B (`mixed_type_cluster`), ordered by impact.
    wave_order = {'same_type_duplicates': 0, 'project_umbrella': 0, 'mixed_type_cluster': 1}
    packets.sort(key=lambda p: (wave_order.get(p['kind'], 2), -p['priority_score'], p['packet_id']))

    by_kind = defaultdict(int)
    for p in packets:
        by_kind[p['kind']] += 1

    manifest = dict(
        generated_at=datetime.now(timezone.utc).isoformat(),
        **scope,
        total_graph_entities=len(raw_nodes),
        skipped_person_entities=skipped_person,
        skipped_contextual_entities=skipped_contextual,
        packet_count=len(packets),
        packets_by_kind=dict(by_kind),
        packets=[
            {k: p[k] for k in ('packet_id', 'kind', 'focus_title', 'priority_score', 'total_candidates', 'total_claims', 'defect_signals')}
            for p in packets
        ],
    )
    with locked(ws / 'staged/publication.lock'):
        manifest_path = ws / 'packets.json'
        if manifest_path.exists():
            _check_scope(json.loads(manifest_path.read_text(encoding='utf-8')), scope)
        # A new scoped header must never attest an old stage through the gallery pointer.
        _withdraw_stage(ws / 'staged')
        for p in packets:
            _publish_json(packets_dir / f"{p['packet_id']}.json", dict(p, **scope))
        _publish_json(manifest_path, manifest)
    print(json.dumps({k: v for k, v in manifest.items() if k != 'packets'}, indent=2))


def _display_path(path: Path) -> str:
    path = path.resolve()
    return str(path.relative_to(ROOT) if path.is_relative_to(ROOT) else path)


def _active_passes(packet_dir: Path) -> list[Path]:
    passes = sorted((p for p in packet_dir.glob('pass*') if p.is_dir() and p.name[4:].isdigit()),
                    key=lambda p: int(p.name[4:]))
    # A standalone retry starts a new chain. Legacy pass1 and explicit
    # continuations (--prior-result) keep their original cumulative behavior.
    start = max((i for i, p in enumerate(passes) if (p / 'attempt.json').exists()), default=0)
    return passes[start:]


def _pass_result(folder: Path) -> dict:
    try:
        marker = folder / 'attempt.json'
        attempt = {}
        if marker.exists():
            attempt = json.loads(marker.read_text(encoding='utf-8'))
            if attempt.get('status') in DEFERRED_PASS_STATUSES:
                return attempt
            if attempt['status'] != 'complete':
                result = dict(attempt, status='process_error',
                              error=attempt.get('error') or attempt.get('stderr')
                              or 'Librarian attempt has no completion receipt')
                return dict(result, status='gpu_busy') if _is_transient_gpu_busy_pass(folder, result) else result
        result = json.loads((folder / 'result.json').read_text(encoding='utf-8'))
        if not isinstance(result, dict) or not isinstance(result.get('status'), str):
            raise ValueError('result.json is missing a Librarian status')
        config = folder / 'config.json'
        if config.exists():
            config_data = json.loads(config.read_text(encoding='utf-8'))
            if not isinstance(config_data, dict):
                raise ValueError('Librarian config must be an object')
            recorded_model = config_data.get('model')
            if recorded_model and result.get('model') and result['model'] != recorded_model:
                raise ValueError('Librarian result model differs from its run config')
            if recorded_model:
                result['model'] = recorded_model
        if result.get('model') is not None and not isinstance(result['model'], str):
            raise ValueError('Librarian model receipt must be a model ID')
        if _is_transient_gpu_busy_pass(folder, result):
            result['status'] = 'gpu_busy'
        if attempt.get('database') and attempt.get('group'):
            scope = {key: attempt[key] for key in ('database', 'group', 'target_id') if attempt.get(key)}
            _check_scope(result, scope)
            return dict(result, **scope)
        return result
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return dict(status='process_error', error=str(exc))


def _run_packet(ws: Path, pid: str, args, scope) -> dict:
    req = _active_owner_yield()
    if req is not None:
        return dict(packet_id=pid, cached=False, status='yielded_to_owner',
                    reason=req.get('reason'), yield_request=req)
    pdir = ws / 'runs' / pid
    seed_path = ws / 'packets' / f'{pid}.json'
    with locked(pdir / 'attempt.lock'):
        passes = _active_passes(pdir)
        if passes and not args.force:
            cache = _pass_result(passes[-1])
            if cache['status'] != 'process_error' and cache['status'] not in DEFERRED_PASS_STATUSES:
                return dict(packet_id=pid, cached=True, status=cache['status'], model_calls=cache.get('model_calls'),
                            decisions=len((cache.get('plan') or {}).get('decisions', [])))
        req = _active_owner_yield()
        if req is not None:
            return dict(packet_id=pid, cached=False, status='yielded_to_owner',
                        reason=req.get('reason'), yield_request=req)
        number = int(passes[-1].name[4:]) + 1 if passes else 1
        job = pdir / f'pass{number}'
        marker = job / 'attempt.json'
        with locked(ws / 'staged/publication.lock'):
            if scope and (not seed_path.is_file() or
                          not _check_scope(json.loads(seed_path.read_text(encoding='utf-8')), scope)):
                scope = {}
            _withdraw_stage(ws / 'staged')
            job.mkdir()
            _publish_json(marker, dict(status='running', **scope))
        runner = Path(owner.env('RECONCILE_RUNNER')).resolve() if owner.env('RECONCILE_RUNNER') else LIVE_LIBRARIAN
        cmd = [str(AGENT_PYTHON), '-B', str(runner), '--seed-packet', str(seed_path),
               '--job', str(job), '--max-calls', str(args.max_calls)]
        if getattr(args, 'profile', None):
            cmd.extend(['--profile', str(args.profile)])
        if getattr(args, 'provider', None):
            cmd.extend(['--provider', str(args.provider)])
        if getattr(args, 'max_dollars', None) is not None:
            cmd.extend(['--max-dollars', str(args.max_dollars)])
        yielded_req = None
        try:
            proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                                  encoding='utf-8', errors='replace')
            if proc.returncode:
                busy_reason = _is_gpu_busy_exit(job, proc.returncode, proc.stderr)
                if busy_reason is not None:
                    attempt_outcome = dict(status='gpu_busy', reason=busy_reason, returncode=proc.returncode)
                else:
                    yielded_req = _is_cooperative_yield_exit(job, proc.stderr)
                    attempt_outcome = dict(status='process_error', returncode=proc.returncode,
                                           error=proc.stderr.strip() or f'Librarian exited with code {proc.returncode}')
            else:
                result = json.loads((job / 'result.json').read_text(encoding='utf-8'))
                if not isinstance(result, dict) or not isinstance(result.get('status'), str):
                    raise ValueError('result.json is missing a Librarian status')
                attempt_outcome = result if result['status'] in ('process_error', 'gpu_busy') else None
        except (OSError, ValueError) as exc:
            attempt_outcome = dict(status='process_error', error=str(exc))
        if yielded_req is not None:
            _publish_json(marker, dict(status='yielded_to_owner', reason=yielded_req.get('reason'),
                                       yield_request=yielded_req, **scope))
            return dict(packet_id=pid, cached=False, status='yielded_to_owner',
                        reason=yielded_req.get('reason'), yield_request=yielded_req)
        if attempt_outcome:
            _publish_json(marker, dict(attempt_outcome, **scope))
            return dict(packet_id=pid, cached=False, **attempt_outcome)
        _publish_json(marker, dict(status='complete', **scope))
        return dict(packet_id=pid, cached=False, status=result['status'], model_calls=result.get('model_calls'),
                    graph_reads=result.get('graph_reads'), decisions=len((result.get('plan') or {}).get('decisions', [])))


def cmd_run(args):
    ws = Path(args.workspace).resolve()
    manifest_path = ws / 'packets.json'
    if not manifest_path.exists():
        raise SystemExit(f'Missing packets.json in {ws}; run `cluster` first.')
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    scope = _scope()
    if not _check_scope(manifest, scope):
        scope = {}
    wanted = set(args.packet_ids or [])
    selected = []
    for row in manifest['packets']:
        if len(selected) >= args.limit:
            break
        if wanted and row['packet_id'] not in wanted:
            continue
        if args.kind and row['kind'] != args.kind:
            continue
        selected.append(row['packet_id'])

    ran = []
    busy = None
    yielded_req = _active_owner_yield()
    if yielded_req is None:
        for pid in selected:
            req = _active_owner_yield()
            if req is not None:
                yielded_req = req
                break
            res = _run_packet(ws, pid, args, scope)
            ran.append(res)
            if res.get('status') == 'yielded_to_owner':
                yielded_req = res.get('yield_request') or _active_owner_yield() or dict(
                    reason=res.get('reason') or 'Owner requested GPU yield'
                )
                break
            if res.get('status') == 'gpu_busy':
                busy = res
                break
    if yielded_req is not None:
        summary = _yield_summary('run', yielded_req, selected=len(selected), runs=ran)
        print(json.dumps(summary, indent=2))
        return summary
    status = 'incomplete' if any(r['status'] == 'process_error' for r in ran) else 'complete'
    summary = dict(status=status, selected=len(selected), runs=ran)
    if status == 'complete' and busy is not None:
        summary.update(status='gpu_busy', stage='run', reason=busy.get('reason') or 'GPU lease unavailable')
    print(json.dumps(summary, indent=2))
    return summary


def _episode_witness(ep: dict, anchors: list[dict]):
    """Resolve a stored claim quote against the opened episode's native message identity and body."""
    meta = ep.get('metadata') or {}
    stored_ref = meta.get(owner.prop('source_ref'))
    text = ep.get('content')
    role = meta.get(owner.prop('actor_role'))
    if (not isinstance(stored_ref, str) or not stored_ref.strip() or not isinstance(text, str)
            or role not in {'user', 'assistant', 'system'}):
        return None
    native = meta.get(owner.prop('native_metadata')) or {}
    if isinstance(native, str):
        try:
            native = json.loads(native)
        except ValueError:
            return None
    if not isinstance(native, dict):
        return None
    if meta.get(owner.prop('body_sha256')) and meta[owner.prop('body_sha256')] != hashlib.sha256(text.encode()).hexdigest():
        return None
    if any(canonical_role(native[k]) != role for k in ('role', 'native_sender') if native.get(k)):
        return None
    native_id = native.get('id') or native.get('native_id')
    # The loader stores SHA-256(native message ID) in wary_message_ids. A hash can
    # corroborate an anchor's native ID, but is never itself a native ID.
    hashes = meta.get(owner.prop('message_ids')) or []
    for anchor in anchors:
        ref = anchor.get('source_ref')
        if (not isinstance(ref, str) or not ref.strip()
                or stored_ref not in (ref, hashlib.sha256(ref.encode()).hexdigest())
                or canonical_role(anchor.get('role')) != role):
            continue
        anchor_id = anchor.get('native_id')
        mid = native_id or anchor_id
        if (not isinstance(mid, str) or not mid.strip() or (anchor_id and anchor_id != mid)
                or (not native_id and not hashes)):
            continue
        if hashes and hashes != [hashlib.sha256(mid.encode('utf-8')).hexdigest()]:
            continue
        quote = anchor.get('quote')
        if not isinstance(quote, str) or not quote.strip() or anchor.get('verbatim') is False:
            continue
        start = text.find(quote)
        if start < 0 or text.find(quote, start + 1) >= 0:
            continue
        return (dict(id=mid, role=role, text=text),
                dict(source_ref=ref, native_id=mid, quote=quote, start=start))
    return None


def _extract_journal_witnesses(journal_path: Path) -> tuple[dict[str, list[dict]], dict[str, dict]]:
    """Extract native-pinned messages (`sources`) and per-episode exact witnesses from `journal.sqlite`."""
    sources_by_ref: dict[str, dict[str, dict]] = defaultdict(dict)
    ep_witness: dict[str, dict] = {}
    anchors_by_ep: dict[str, list[dict]] = defaultdict(list)
    episodes = []

    if not journal_path.exists():
        return {}, {}
    with closing(sqlite3.connect(journal_path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        for tool, _, val in read_graph_receipts(db, group=GROUP):
            if tool == 'get_node_claims':
                for row in val.get('results', []):
                    for claim in row.get('claims', []):
                        for _, anchor in episode_references(claim):
                            ep_id = anchor.get('episode')
                            if ep_id:
                                source_ref = anchor.get('source_ref') or claim.get('source_ref')
                                anchors_by_ep[ep_id].append(dict(anchor, source_ref=source_ref))
            elif tool == 'get_source_episodes':
                episodes.extend(val.get('episodes', []))

    conflicts = set()
    episode_images = {}
    changed_episodes = set()
    for ep in episodes:
        ep_id = ep.get('uuid')
        if not ep_id:
            continue
        image = (ep.get('metadata'), ep.get('content'))
        if episode_images.setdefault(ep_id, image) != image:
            changed_episodes.add(ep_id)
            continue
        resolved = _episode_witness(ep, anchors_by_ep[ep_id])
        if resolved is None:
            continue
        msg, span = resolved
        ref, mid = span['source_ref'], span['native_id']
        prior = sources_by_ref[ref].setdefault(mid, msg)
        if prior != msg:
            conflicts.add((ref, mid))
        ep_witness[ep_id] = span

    for ref, mid in conflicts:
        del sources_by_ref[ref][mid]
    ep_witness = {ep: w for ep, w in ep_witness.items()
                  if ep not in changed_episodes and (w['source_ref'], w['native_id']) not in conflicts}

    sources = {
        ref: [sources_by_ref[ref][nid] for nid in sorted(sources_by_ref[ref])]
        for ref in sorted(sources_by_ref) if sources_by_ref[ref]
    }
    return sources, ep_witness


def _sources_compatible(accumulated: dict[tuple[str, str], dict], candidate: dict[str, list[dict]]) -> bool:
    """Return True iff every (source_ref, native_id) row in `candidate` agrees with `accumulated`."""
    for ref, rows in candidate.items():
        for row in rows:
            key = (ref, row['id'])
            existing = accumulated.get(key)
            if existing is not None and existing != row:
                return False
    return True


def _record_source_messages(accumulated: dict[tuple[str, str], dict], sources: dict[str, list[dict]]) -> None:
    for ref, rows in sources.items():
        for row in rows:
            accumulated[(ref, row['id'])] = row


def _build_staged_operations_preview(bundles: list[dict]) -> tuple[list[dict], list[dict]]:
    all_exec_decisions: list[dict] = []
    preview: list[dict] = []
    for b in bundles:
        linked_noop = {(r['node_uuid'], r['target_uuid']) for r in b.get('already_linked') or []}
        for d in b['exec_decisions']:
            all_exec_decisions.append(d)
            uid = d['node_uuid']
            target = d.get('target_uuid')
            present = d['action'] == 'link' and (uid, target) in linked_noop
            if present and not d.get('new_name'):
                continue  # already-stored reviewed link: nothing to stage or approve
            by_u = b['by_uuid']
            preview.append(dict(
                packet_id=b['packet']['packet_id'],
                focus_title=b['packet'].get('focus_title'),
                action=d['action'],
                node_uuid=uid,
                node_name=by_u[uid]['props'].get('name'),
                node_types=[x for x in by_u[uid]['labels'] if x != 'Entity'],
                target_uuid=target,
                target_name=by_u[target]['props'].get('name') if target and target in by_u else None,
                new_name=d.get('new_name'),
                reason=d.get('reason'),
                episode_uuids=d.get('episode_uuids') or [],
                part_of_already_present=present,
            ))
    return all_exec_decisions, preview


def _prepare_unified_bundles(
    fold_mod,
    session,
    bundles: list[dict],
    ws_name: str,
    backup_path: Path,
    *,
    project_topology,
    excluded_packets: list[str],
    unmatched_exclude_packets: list[str],
    workspace_exclude_file: str | None,
) -> tuple[dict | None, dict[str, list[dict]], list[dict], list[dict], list[dict]]:
    """Prepare one unified fold plan across `bundles`, isolating any failing bundle without discarding innocent ones."""
    def _try_batch(batch: list[dict]) -> tuple[dict, dict[str, list[dict]]]:
        exec_decisions, _ = _build_staged_operations_preview(batch)
        merged_sources = _merge_journal_sources([b['sources'] for b in batch])
        try:
            res = _prepare_packet_bundle(
                fold_mod, session, {'packet_id': 'combined-staged'},
                exec_decisions, merged_sources,
                f'staged-batch:{ws_name}', backup_path, project_topology=project_topology,
                excluded_packets=excluded_packets,
                unmatched_exclude_packets=unmatched_exclude_packets,
                workspace_exclude_file=workspace_exclude_file,
            )
            return res, merged_sources
        except (cc.CorrespondenceRefused, fold_mod.rc.Refused, ValueError) as exc:
            return dict(status='exception', reason=str(exc)), merged_sources

    if not bundles:
        return None, {}, [], [], []

    unified, unified_sources = _try_batch(bundles)
    if unified.get('status') == 'ready':
        _, preview = _build_staged_operations_preview(bundles)
        return unified['effect_plan'], unified_sources, bundles, preview, []

    if len(bundles) == 1:
        packet = bundles[0]['packet']
        exc_row = _make_exception(
            packet_id=packet['packet_id'],
            focus_title=packet.get('focus_title') or packet['packet_id'],
            category=unified.get('category', 'combined_plan_refused'),
            question='Which packets can safely execute together?',
            proposal='Review the combined fold refusal and restage compatible packets.',
            pros_cons=[],
            nodes=unified.get('nodes', []),
            raw_reason=unified.get('reason', unified.get('status', 'combined_plan_refused')),
        )
        return None, {}, [], [], [exc_row]

    # Isolate offending bundle(s) greedily so one bad or mutually incompatible bundle
    # never discards unrelated ready bundles or stamps its error onto them.
    kept: list[dict] = []
    kept_plan: dict | None = None
    kept_sources: dict[str, list[dict]] = {}
    isolated_exceptions: list[dict] = []
    for b in bundles:
        candidate = [*kept, b]
        res, cand_sources = _try_batch(candidate)
        if res.get('status') == 'ready':
            kept = candidate
            kept_plan = res['effect_plan']
            kept_sources = cand_sources
            continue
        # Distinguish a bundle that fails on its own from a clean cross-bundle collision
        # that can simply wait for the next wave once `kept` applies.
        solo, _ = _try_batch([b]) if kept else (res, cand_sources)
        if solo.get('status') != 'ready':
            packet = b['packet']
            isolated_exceptions.append(_make_exception(
                packet_id=packet['packet_id'],
                focus_title=packet.get('focus_title') or packet['packet_id'],
                category=solo.get('category', 'combined_plan_refused'),
                question='Which packets can safely execute together?',
                proposal='Review the isolated fold refusal and restage this packet.',
                pros_cons=[],
                nodes=solo.get('nodes', []),
                raw_reason=solo.get('reason', solo.get('status', 'combined_plan_refused')),
            ))
    _, preview = _build_staged_operations_preview(kept)
    return kept_plan, kept_sources, kept, preview, isolated_exceptions


def _merge_journal_sources(journals: list[dict]) -> dict:
    """One body and role per native key, including across passes and staged packets."""
    messages = {}
    for sources in journals:
        for ref, rows in sources.items():
            for row in rows:
                key = (ref, row['id'])
                if messages.setdefault(key, row) != row:
                    messages[key] = None
    merged = defaultdict(list)
    for (ref, _), row in sorted(messages.items()):
        if row is not None:
            merged[ref].append(row)
    return dict(merged)


def _cited_episodes(decision: dict) -> list[str]:
    return list(dict.fromkeys([*(decision.get('episode_uuids') or []),
                               *(decision.get('target_episode_uuids') or [])]))


def _make_exception(*, packet_id: str, focus_title: str, category: str, question: str,
                    proposal: str, pros_cons: list[dict], nodes: list[dict], raw_reason: str = '') -> dict:
    from importlib import util as importlib_util
    exc_seed = f"{packet_id}:{category}:{','.join(sorted(n.get('uuid','') for n in nodes))}"
    has_gallery = importlib_util.find_spec('wary.recall.graph_gallery') is not None
    host = owner.env('GALLERY_HOST', '127.0.0.1')
    host = {'0.0.0.0': '127.0.0.1', '::': '::1'}.get(host, host)
    if ':' in host and not host.startswith('['):
        host = f'[{host}]'
    port = int(owner.env('GALLERY_PORT') or 18096)
    return dict(
        exception_id='exc-' + hashlib.sha256(exc_seed.encode()).hexdigest()[:10],
        packet_id=packet_id,
        focus_title=focus_title,
        category=category,
        question_for_owner=question,
        proposal=proposal,
        pros_cons=pros_cons,
        raw_reason=raw_reason,
        nodes=[
            dict(
                uuid=n.get('uuid'),
                name=n.get('name'),
                types=n.get('types'),
                **({'gallery_url': f"http://{host}:{port}/#subject={n.get('uuid')}"} if has_gallery else {}),
            )
            for n in nodes
        ],
    )


def _stored_cycle_exception(packet_id: str, pmeta: dict, node_uuids: list[str], chain: str, *,
                            nodes: list[dict] | None = None, names: dict | None = None,
                            raw_reason: str = '') -> dict:
    """One owner question per stored PART_OF cycle (same id whether the Librarian or the fold found it)."""
    known = {n['uuid']: n for n in (nodes or [])}
    rows = [known.get(u) or dict(uuid=u, name=(names or {}).get(u), types=None) for u in sorted(set(node_uuids))]
    return _make_exception(
        packet_id=packet_id,
        focus_title=pmeta.get('focus_title', packet_id),
        category='preexisting_part_of_cycle',
        question=f"Which stored PART_OF edge in the cycle {chain} is wrong?",
        proposal=("The graph already holds this PART_OF cycle; no Librarian pass can repair it, and the fold "
                  "holds any merge that touches it. Retire the mistaken edge through the guarded fold, then re-stage "
                  "this packet."),
        pros_cons=[
            dict(severity='big', side='pro', point='Stops the Librarian retry loop on a defect it did not create and cannot fix.'),
            dict(severity='little', side='con', point='Merges touching the cycle stay held until the stored edge is corrected.'),
        ],
        nodes=rows,
        raw_reason=raw_reason or chain,
    )


def _prepare_packet_bundle(fold_mod, session, packet: dict, decisions: list[dict],
                           sources: dict[str, list[dict]],
                           source_label: str, backup_path: Path, *, project_topology=None,
                           excluded_packets: list[str] | None = None,
                           unmatched_exclude_packets: list[str] | None = None,
                           workspace_exclude_file: str | None = None):
    """Validate and prepare one packet's executable operations in isolation so any blocker stays localized."""
    exec_decisions = [
        d for d in decisions
        if d['action'] == 'merge'
        or (d['action'] == 'link' and d.get('target_uuid'))
        or (d['action'] in {'keep', 'link'} and d.get('new_name'))
    ]
    if not exec_decisions:
        return dict(status='noop')

    touched_ids = sorted({
        uid
        for d in exec_decisions
        for uid in (d.get('node_uuid'), d.get('target_uuid'))
        if uid
    })
    read = lambda ids: fold_mod.read_touched(session, ids)
    if project_topology is None:
        project_topology = fold_mod.read_reconcile_topology(session)
    read.project_topology, read.project_topology_before = project_topology
    read.identities = lambda ids: fold_mod.read_identities(session, ids)
    read.edge_types = lambda ids: fold_mod.read_edge_types(session, ids)

    nodes, incident_rels = read(touched_ids)
    by_uuid = {n['uuid']: n for n in nodes}
    missing = sorted(set(touched_ids) - set(by_uuid))
    if missing:
        return dict(status='exception', category='stale_node_inventory',
                    missing_uuids=missing, reason=f'Nodes retired or absent since run: {missing}', nodes=[])

    snapshots = [
        dict(uuid=n['uuid'], labels=n['labels'], properties={
            k: v for k, v in n['props'].items() if not k.endswith('_embedding')
        })
        for n in nodes
    ]
    topology = [
        dict(uuid=r['props']['uuid'], type=r['type'], source=r['start'], target=r['end'], properties=r['props'])
        for r in read.project_topology
    ]
    current_parts = {
        (r['start'], r['end']): r['props']['uuid'] for r in incident_rels
        if r['type'] == 'RELATES_TO' and r['props'].get('name') == 'PART_OF'
        and r['props'].get('group_id') == fold_mod.GROUP and r['props'].get('uuid')
        and r['props'].get('source_uuid', r['start']) == r['start']
        and r['props'].get('target_uuid', r['end']) == r['end']
        and r['props'].get(owner.prop('committed')) is True and r['props'].get(owner.prop('current')) is True
        and r['props'].get('invalid_at') is None
    }
    already_linked = []
    pending = []
    unresolved_reasons = []
    unresolved_nodes = []
    native_keys = {(ref, m['id']) for ref, rows in sources.items() for m in rows}
    for d in exec_decisions:
        uid, target = d['node_uuid'], d.get('target_uuid')
        linked = d['action'] == 'link' and (uid, target) in current_parts
        if linked:
            already_linked.append(dict(node_uuid=uid, target_uuid=target, edge_uuid=current_parts[uid, target]))
        rename = d.get('new_name') and by_uuid[uid]['props'].get('name') != d['new_name']
        if (d['action'] == 'keep' or linked) and not rename:
            continue
        pending.append(d)
        witnesses = d['_journal_witnesses']
        unresolved = [ep for ep in _cited_episodes(d) if ep not in witnesses
                      or (witnesses[ep]['source_ref'], witnesses[ep]['native_id']) not in native_keys]
        gaps = []
        if not d.get('episode_uuids'):
            gaps.append('no source episode cited')
        if d['action'] == 'merge' and not d.get('target_episode_uuids'):
            gaps.append('no merge-target episode cited')
        if unresolved:
            gaps.append('unresolved episodes: ' + ', '.join(unresolved))
        if gaps:
            unresolved_reasons.append(f"Decision on {uid}: " + '; '.join(gaps))
            unresolved_nodes.append(dict(uuid=uid, name=d.get('node_name'), types=d.get('node_types')))
    if unresolved_reasons:
        return dict(status='exception', category='missing_native_witness', reason=' | '.join(unresolved_reasons),
                    nodes=unresolved_nodes, already_linked=already_linked)
    if not pending:
        return dict(status='noop', already_linked=already_linked)
    exec_decisions = pending
    manifest = cc.make_manifest(fold_mod.GROUP, snapshots, sources, topology)
    validated_nodes = cc.validate_manifest(manifest, sources)

    merges = {d['node_uuid']: d['target_uuid'] for d in exec_decisions if d['action'] == 'merge'}
    retire_self_uuids = []
    for edge in topology:
        ra = merges.get(edge['source'], edge['source'])
        rb = merges.get(edge['target'], edge['target'])
        if ra == rb and (ra, rb) != (edge['source'], edge['target']):
            if (edge.get('properties') or {}).get(owner.prop('contract')) == owner.contract('project'):
                retire_self_uuids.append(edge['uuid'])

    cc_decisions = []
    operations = []
    reconcile_witnesses = {}
    for d in exec_decisions:
        uid = d['node_uuid']
        act = d['action']
        target = d.get('target_uuid')
        all_eps = _cited_episodes(d)
        witnesses = {e: d['_journal_witnesses'][e] for e in all_eps}
        spans = list(witnesses.values())
        reviewer = d.get('_reviewer') or 'local model'
        origin = d.get('_source_label') or source_label
        meaning = f"Live Librarian, {reviewer} ({origin}): {d['reason']} [episodes: {all_eps}]"
        if act == 'merge':
            cc_decisions.append(cc.prepare_decision(
                manifest, sources,
                subjects=[uid, target],
                resolution='same',
                scope='shared',
                meaning=meaning,
                decided_by=reviewer,
                survivor_uuid=target,
                evidence=spans,
                _validated_nodes=validated_nodes,
            ))
            reconcile_witnesses[cc_decisions[-1]['ruling_id']] = witnesses
        elif act in {'keep', 'link'}:
            new_name = d.get('new_name')
            cur_name = by_uuid[uid]['props'].get('name')
            if new_name and new_name != cur_name:
                operations.append(cc.prepare_retitle_operation(
                    manifest, sources,
                    target_uuid=uid,
                    new_name=new_name,
                    meaning=meaning,
                    evidence=spans,
                    reviewer=reviewer,
                    _validated_nodes=validated_nodes,
                ))
                reconcile_witnesses[operations[-1]['operation_id']] = witnesses
            if act == 'link' and target:
                # An active directed edge already satisfies this request. An obsolete
                # edge or an occupied UUID still goes through the fold's collision guard.
                if (uid, target) in current_parts:
                    continue
                # Artifact-to-Artifact PART_OF requires structural_witnesses; route to exception queue if proposed without one
                src_labels = set(by_uuid[uid]['labels'])
                dst_labels = set(by_uuid[target]['labels'])
                if src_labels == {'Entity', 'Artifact'} and dst_labels == {'Entity', 'Artifact'}:
                    return dict(
                        status='exception',
                        category='artifact_containment_witness_required',
                        reason=f"Artifact->Artifact PART_OF ({by_uuid[uid]['props'].get('name')} -> {by_uuid[target]['props'].get('name')}) requires imported page navigation witness.",
                        nodes=[
                            dict(uuid=uid, name=by_uuid[uid]['props'].get('name'), types=['Artifact']),
                            dict(uuid=target, name=by_uuid[target]['props'].get('name'), types=['Artifact']),
                        ],
                    )
                operations.append(cc.prepare_part_operation(
                    manifest, sources,
                    source_uuid=uid,
                    target_uuid=target,
                    evidence=spans,
                    reviewer=reviewer,
                    _validated_nodes=validated_nodes,
                ))
                reconcile_witnesses[operations[-1]['operation_id']] = witnesses

    if not cc_decisions and not operations:
        return dict(status='noop', already_linked=already_linked)

    source_meta = dict(
        reconcile_witnesses=reconcile_witnesses,
        kind='database',
        scratch=False,
        existing_backup=str(backup_path.resolve()),
        topology='complete-group-part-of',
    )
    if excluded_packets or unmatched_exclude_packets or workspace_exclude_file:
        source_meta['excluded_packets'] = sorted(dict.fromkeys(excluded_packets or ()))
        if unmatched_exclude_packets:
            source_meta['unmatched_exclude_packets'] = sorted(dict.fromkeys(unmatched_exclude_packets))
        if workspace_exclude_file:
            source_meta['workspace_exclude_file'] = workspace_exclude_file
    prepared = fold_mod.prepare_reviewed_plan(
        manifest, sources, cc_decisions, read, source_meta,
        reviewed_operations=operations,
        retire_self_part_of_uuids=retire_self_uuids,
    )
    if prepared['status'] != 'ready':
        node_summaries = [
            dict(uuid=n['uuid'], name=n['props'].get('name'), types=[x for x in n['labels'] if x != 'Entity'])
            for n in nodes
        ]
        blockers = prepared.get('blockers') or []
        stored_cycle = _stored_part_of_cycle(topology, blockers)
        if stored_cycle is not None:
            names = {n['uuid']: n['props'].get('name') for n in nodes}
            chain = ' -> '.join(f"{names.get(u) or u} ({u[:8]})" for u in stored_cycle['path'])
            cycle_nodes = sorted(set(stored_cycle['path']))
            return dict(
                status='exception',
                category='preexisting_part_of_cycle',
                reason=(f"Stored graph already contains PART_OF cycle {chain} "
                        f"(edges {stored_cycle['edge_uuids']}, contracts {stored_cycle['contracts']}); "
                        f"the proposed merge only renames an endpoint of it."),
                cycle_chain=chain,
                cycle_node_uuids=cycle_nodes,
                nodes=[s for s in node_summaries if s['uuid'] in cycle_nodes],
            )
        blocker_reasons = [
            str(b.get('reason') or '')
            for b in blockers
            if isinstance(b, dict)
        ]
        if any(
            'cannot retire indexed document node' in r
            or 'cannot retire node carrying PASSAGE_OF' in r
            or 'cannot retire node carrying ARTIFACT_IN' in r
            for r in blocker_reasons
        ):
            category = 'indexed_artifact_retire_blocked'
        elif any('lacks an exact uuid property required for rollback' in r for r in blocker_reasons):
            category = 'unmovable_relationship_id'
        else:
            category = 'fold_guard_refused'
        return dict(
            status='exception',
            category=category,
            reason=json.dumps(blockers, ensure_ascii=False),
            nodes=node_summaries,
        )
    return dict(
        status='ready',
        touched_ids=touched_ids,
        exec_decisions=exec_decisions,
        sources=sources,
        source_label=source_label,
        effect_plan=prepared['effect_plan'],
        retire_self_uuids=retire_self_uuids,
        by_uuid=by_uuid,
        already_linked=already_linked,
    )


def _stored_part_of_cycle(topology: list[dict], blockers: list) -> dict | None:
    """Recognize the fold's exact cycle only if its edges closed in the original graph."""
    edges = {edge['uuid']: edge for edge in topology}
    first = None
    for blocker in blockers:
        if not isinstance(blocker, dict) or blocker.get('kind') != 'PART_OF-cycle':
            return None
        ids = blocker.get('edge_uuids') or []
        if not ids or any(uid not in edges for uid in ids):
            return None
        # concept_correspondence records the remapped edge followed by the
        # predecessor walk backwards from its source. Undo that walk.
        ordered = [edges[ids[0]], *(edges[uid] for uid in reversed(ids[1:]))]
        if any(a['target'] != b['source'] for a, b in zip(ordered, [*ordered[1:], ordered[0]])):
            return None
        if first is None:
            first = dict(path=[ordered[0]['source'], *(edge['target'] for edge in ordered)],
                         edge_uuids=[edge['uuid'] for edge in ordered],
                         contracts=[(edge.get('properties') or {}).get(owner.prop('contract'), owner.contract('project'))
                                    for edge in ordered])
    return first


def _withdraw_stage(staged: Path) -> None:
    """Call under publication.lock before replacing an attempt or staged publication."""
    (staged / 'plan.json').unlink(missing_ok=True)
    (staged / 'staged_summary.json').unlink(missing_ok=True)


def _load_excluded_packet_ids(exclude_packets=None, exclude_file=None) -> list[str]:
    """Parse explicit owner packet exclusions from CLI flags and/or UTF-8 text file(s)."""
    requested: set[str] = set()
    raw_flags = [exclude_packets] if isinstance(exclude_packets, str) else list(exclude_packets or [])
    for entry in raw_flags:
        if entry is None:
            continue
        if not isinstance(entry, str):
            raise ValueError(f'Expected packet ID string for --exclude-packets, got {entry!r}')
        for part in entry.split(','):
            pid = part.strip()
            if pid:
                requested.add(pid)
    raw_files = [exclude_file] if isinstance(exclude_file, (str, Path)) else list(exclude_file or [])
    for file_item in raw_files:
        if file_item is None:
            continue
        path = Path(file_item)
        if not path.exists():
            raise SystemExit(f'Exclude file not found: {path}')
        if path.is_dir() or not path.is_file():
            raise SystemExit(f'Exclude path is not a regular file: {path}')
        try:
            text = path.read_text(encoding='utf-8-sig')
        except (OSError, UnicodeDecodeError) as exc:
            raise SystemExit(f'Failed to read exclude file {path}: {exc}') from exc
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith('#'):
                continue
            if ' #' in stripped or '\t#' in stripped:
                stripped = re.split(r'\s+#', stripped, maxsplit=1)[0].strip()
            if stripped:
                requested.add(stripped)
    return sorted(requested)


def _load_stage_excludes(args) -> tuple[list[str], list[str], str | None]:
    """Load explicit CLI excludes and optional persistent workspace excludes (<workspace>/excluded_packets.txt)."""
    cli_excludes = _load_excluded_packet_ids(
        getattr(args, 'exclude_packets', None),
        getattr(args, 'exclude_file', None),
    )
    ws_excludes: list[str] = []
    workspace_exclude_file: str | None = None
    if not getattr(args, 'no_workspace_excludes', False):
        ws_path = Path(args.workspace) / WORKSPACE_EXCLUDES_NAME
        if ws_path.is_symlink():
            raise SystemExit(f'Workspace exclude file must not be a symlink: {ws_path}')
        if ws_path.exists():
            if not ws_path.is_file():
                raise SystemExit(f'Workspace exclude path is not a regular file: {ws_path}')
            ws_excludes = _load_excluded_packet_ids(exclude_file=[ws_path])
            workspace_exclude_file = _display_path(ws_path)
    return cli_excludes, ws_excludes, workspace_exclude_file


def _validate_workspace_excludes(
    ws_excludes: list[str],
    workspace_exclude_file: str | None,
    *,
    applied_pids: set[str],
    run_pids: set[str],
    pkt_meta_by_id: dict[str, dict],
    prior_exc_pids: set[str],
) -> None:
    """Fail closed if persistent <workspace>/excluded_packets.txt cites already-applied or unknown packet IDs."""
    if not ws_excludes:
        return
    ws_set = set(ws_excludes)
    already_applied = sorted(ws_set & applied_pids)
    unknown = sorted(
        pid for pid in ws_set - applied_pids
        if pid not in run_pids and pid not in pkt_meta_by_id and pid not in prior_exc_pids
    )
    problems = []
    if already_applied:
        problems.append('already-applied packet ID(s): ' + ', '.join(already_applied))
    if unknown:
        problems.append('unknown packet ID(s) not in runs/ or packets.json: ' + ', '.join(unknown))
    if problems:
        label = workspace_exclude_file or WORKSPACE_EXCLUDES_NAME
        raise SystemExit(f"Workspace exclude file {label} failed validation ({'; '.join(problems)}).")


def cmd_stage(args):
    cli_excludes, ws_excludes, workspace_exclude_file = _load_stage_excludes(args)
    requested_excludes = sorted(set(cli_excludes) | set(ws_excludes))
    req = _active_owner_yield()
    if req is not None:
        summary = _yield_summary('stage', req, workspace=_display_path(Path(args.workspace)))
        print(json.dumps(summary, indent=2))
        return summary
    staged = Path(args.workspace) / 'staged'
    with locked(staged / 'publication.lock'):
        req = _active_owner_yield()
        if req is not None:
            summary = _yield_summary('stage', req, workspace=_display_path(Path(args.workspace)))
            print(json.dumps(summary, indent=2))
            return summary
        return _stage_locked(
            args,
            requested_excludes=requested_excludes,
            ws_excludes=ws_excludes,
            workspace_exclude_file=workspace_exclude_file,
        )


def _publish_json(path, value):
    # All writers to this workspace hold publication.lock. Readers see complete JSON.
    temp = path.with_suffix(path.suffix + '.tmp')
    try:
        temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _stage_locked(
    args,
    *,
    requested_excludes: list[str] | None = None,
    ws_excludes: list[str] | None = None,
    workspace_exclude_file: str | None = None,
):
    if requested_excludes is None and ws_excludes is None and workspace_exclude_file is None:
        cli_excludes, ws_excludes, workspace_exclude_file = _load_stage_excludes(args)
        requested_excludes = sorted(set(cli_excludes) | set(ws_excludes))
    else:
        ws_excludes = list(ws_excludes or [])
        requested_excludes = sorted(set(requested_excludes or []) | set(ws_excludes))
    requested_exclude_set = set(requested_excludes)
    matched_excludes: set[str] = set()
    applied_pids: set[str] = set()
    scope = _scope()
    ws = Path(args.workspace)
    runs_root = ws / 'runs'
    staged_dir = ws / 'staged'
    staged_dir.mkdir(parents=True, exist_ok=True)
    fold_mod = _load_fold()
    backup_path = Path(args.backup)

    packets_manifest = json.loads((ws / 'packets.json').read_text(encoding='utf-8')) if (ws / 'packets.json').exists() else {'packets': []}
    pkt_meta_by_id = {p['packet_id']: p for p in packets_manifest.get('packets', [])}
    scope_verified = _check_scope(packets_manifest, scope)

    exceptions: list[dict] = []
    ready_bundles: list[dict] = []
    kept_distinct_count = 0
    inspected_packets = 0
    reviewers = set()
    evaluated_pids: set[str] = set()
    retired_failed_pids: set[str] = set()
    gpu_busy_errors: dict[str, set[str]] = defaultdict(set)
    transient_gpu_busy_deferred = 0
    already_linked_noops: list[dict] = []
    stale_decisions = []

    run_dirs = [pdir for pdir in (sorted(runs_root.glob('*')) if runs_root.exists() else []) if pdir.is_dir()]
    run_pids = {pdir.name for pdir in run_dirs}
    already_applied_packets = 0
    prior_exc_path = staged_dir / 'exceptions.json'
    prior_exceptions: dict[str, dict] = {}
    archived_stale: dict[str, dict] = {}
    prior_queue = {}
    if prior_exc_path.exists():
        prior_queue = json.loads(prior_exc_path.read_text(encoding='utf-8'))
        for ex in prior_queue.get('exceptions', []):
            if ex.get('exception_id'):
                prior_exceptions[ex['exception_id']] = ex
        for ex in prior_queue.get('archived_stale_exceptions', []):
            if ex.get('exception_id'):
                archived_stale[ex['exception_id']] = ex

    for pdir in run_dirs:
        applied_file = pdir / 'applied.json'
        if applied_file.exists():
            applied = json.loads(applied_file.read_text(encoding='utf-8'))
            scope_verified = _check_scope(applied, scope) and scope_verified
            already_applied_packets += 1
            applied_pids.add(pdir.name)

    _validate_workspace_excludes(
        ws_excludes,
        workspace_exclude_file,
        applied_pids=applied_pids,
        run_pids=run_pids,
        pkt_meta_by_id=pkt_meta_by_id,
        prior_exc_pids={ex['packet_id'] for ex in prior_exceptions.values() if ex.get('packet_id')},
    )

    # Withdraw the prior publication after workspace metadata, scope, and
    # exclude preflight pass, and before opening Neo4j or inspecting packet
    # passes so a failed replacement cannot leave a stale predecessor executable.
    _withdraw_stage(staged_dir)

    with backup.driver() as driver, driver.session(database=scope['database'], default_access_mode='READ') as session:
        project_topology = None  # read once per wave, from the live group, independently of the backup
        for pdir in run_dirs:
            req = _active_owner_yield()
            if req is not None:
                summary = _yield_summary('stage', req, workspace=_display_path(ws), inspected_packets=inspected_packets)
                print(json.dumps(summary, indent=2))
                return summary
            pid = pdir.name
            if pid in applied_pids:
                continue
            if pid in requested_exclude_set:
                matched_excludes.add(pid)
                continue
            pmeta = pkt_meta_by_id.get(pid, {'packet_id': pid, 'focus_title': pid, 'kind': 'unknown'})
            pass_results = [(p, _pass_result(p)) for p in _active_passes(pdir)]
            if pkt_meta_by_id and pid not in pkt_meta_by_id and all(
                    res['status'] == 'process_error' or res['status'] in DEFERRED_PASS_STATUSES
                    for _, res in pass_results):
                retired_failed_pids.add(pid)
            passes = []
            for folder, res in pass_results:
                if res['status'] == 'gpu_busy':
                    scope_verified = _check_scope(res, scope) and scope_verified
                    transient_gpu_busy_deferred += 1
                    if isinstance(res.get('error'), str):
                        gpu_busy_errors[pid].add(res['error'])
                    else:
                        gpu_busy_errors.setdefault(pid, set())
                elif res['status'] != 'yielded_to_owner':
                    passes.append((folder, res))
            if not passes:
                continue
            inspected_packets += 1
            evaluated_pids.add(pid)

            combined_decisions: dict[str, dict] = {}
            journal_sources = []
            held_failed = False

            for folder, res in passes:
                rf = folder / 'result.json'
                scope_verified = _check_scope(res, scope) and scope_verified
                if res.get('status') == 'process_error':
                    held_failed = True
                    reason = res.get('error') or res.get('stderr') or 'Librarian process failed'
                    failure = _make_exception(
                        packet_id=pid, focus_title=pmeta.get('focus_title', pid), category='process_error',
                        question=f"Can the failed Librarian attempt for {pmeta.get('focus_title', pid)!r} be rerun?",
                        proposal=f"Inspect {_display_path(folder)} and retry this packet after correcting the failure.",
                        pros_cons=[], nodes=[], raw_reason=reason,
                    )
                    if pid in retired_failed_pids:
                        archived_stale[failure['exception_id']] = dict(failure, archive_reason='packet_retired')
                    else:
                        exceptions.append(failure)
                    continue
                if res.get('status') != 'proposal' or not res.get('plan'):
                    held_failed = True
                    exceptions.append(_make_exception(
                        packet_id=pid,
                        focus_title=pmeta.get('focus_title', pid),
                        category='held_run',
                        question=f"Should we re-run or manually inspect held packet {pmeta.get('focus_title', pid)!r}?",
                        proposal=f"Librarian halted without a valid plan ({res.get('hold_reason') or res.get('status')}). Re-run with higher --max-calls or frontier review.",
                        pros_cons=[
                            dict(severity='little', side='pro', point='Held run caused zero graph mutations.'),
                            dict(severity='little', side='con', point='Candidate cluster remains unreconciled until re-run.'),
                        ],
                        nodes=[],
                        raw_reason=str(res.get('hold_reason') or ''),
                    ))
                    continue

                srcs, wits = _extract_journal_witnesses(rf.parent / 'journal.sqlite')
                journal_sources.append(srcs)

                rel_label = _display_path(rf)
                reviewer = res.get('model') or 'local model'
                reviewers.add(reviewer)
                for d in res['plan'].get('decisions', []):
                    uid = d['node_uuid']
                    if uid in combined_decisions and combined_decisions[uid]['action'] == 'merge':
                        continue
                    combined_decisions[uid] = dict(d, _source_label=rel_label, _reviewer=reviewer, _journal_witnesses={
                        ep: wits[ep] for ep in _cited_episodes(d) if ep in wits})
                for cyc in res['plan'].get('preexisting_part_of_cycles') or []:
                    exceptions.append(_stored_cycle_exception(
                        pid, pmeta, cyc['node_uuids'],
                        ' -> '.join(f'{n} ({u[:8]})' for n, u in zip(cyc.get('names') or [], cyc['node_uuids'])),
                        names=dict(zip(cyc['node_uuids'], cyc.get('names') or [])),
                    ))

            if held_failed or not combined_decisions:
                continue

            # Retain the historical deferred category in exception IDs across restaging.
            deferred = [d for d in combined_decisions.values() if d['action'] == 'defer']
            for d in deferred:
                is_cross_type = pmeta.get('kind') == 'mixed_type_cluster' or 'type' in (d.get('reason') or '').lower()
                cat = 'mixed_type_ambiguity' if is_cross_type else 'model_deferred'
                exceptions.append(_make_exception(
                    packet_id=pid,
                    focus_title=pmeta.get('focus_title', pid),
                    category=cat,
                    question=(
                        f"How should {d.get('node_name')!r} ({'/'.join(d.get('node_types') or [])}) "
                        f"relate to {pmeta.get('focus_title', pid)!r}?"
                    ),
                    proposal=(
                        f"{d['_reviewer']} deferred automatic action: {d.get('reason')} — "
                        f"Keep separate if independent, or link via PART_OF if subordinate to a Project."
                    ),
                    pros_cons=[
                        dict(severity='big', side='pro', point='Prevents collapsing cross-type or insufficiently evidenced subjects automatically.'),
                        dict(severity='little', side='con', point='Leaves both nodes active in search until adjudicated or left distinct.'),
                    ],
                    nodes=[dict(uuid=d['node_uuid'], name=d.get('node_name'), types=d.get('node_types'))],
                    raw_reason=d.get('reason') or '',
                ))

            non_deferred = [d for d in combined_decisions.values() if d['action'] != 'defer']
            combined_sources = _merge_journal_sources(journal_sources)
            for d in non_deferred:
                if d['action'] == 'keep' and not d.get('new_name'):
                    kept_distinct_count += 1

            try:
                while True:
                    if project_topology is None and non_deferred:
                        project_topology = fold_mod.read_reconcile_topology(session)
                    outcome = _prepare_packet_bundle(
                        fold_mod, session, pmeta, non_deferred,
                        combined_sources,
                        non_deferred[0]['_source_label'] if non_deferred else pid,
                        backup_path, project_topology=project_topology,
                    )
                    missing = set(outcome.get('missing_uuids') or [])
                    if not missing:
                        break
                    remaining = []
                    for decision in non_deferred:
                        absent = missing.intersection((decision['node_uuid'], decision.get('target_uuid')))
                        if absent:
                            stale_decisions.append(dict(packet_id=pid, node_uuid=decision['node_uuid'],
                                                        target_uuid=decision.get('target_uuid'), action=decision['action'],
                                                        missing_uuids=sorted(absent), source=decision['_source_label']))
                        else:
                            remaining.append(decision)
                    non_deferred = remaining
            except (cc.CorrespondenceRefused, fold_mod.rc.Refused, ValueError) as exc:
                outcome = dict(status='exception', category='preparation_error', reason=str(exc), nodes=[])

            for row in outcome.get('already_linked') or []:
                already_linked_noops.append(dict(packet_id=pid, **row))
            if outcome['status'] == 'exception' and outcome['category'] == 'preexisting_part_of_cycle':
                exceptions.append(_stored_cycle_exception(
                    pid, pmeta, outcome['cycle_node_uuids'], outcome['cycle_chain'],
                    nodes=outcome['nodes'], raw_reason=outcome['reason'],
                ))
            elif outcome['status'] == 'exception' and outcome['category'] == 'missing_native_witness':
                exceptions.append(_make_exception(
                    packet_id=pid, focus_title=pmeta.get('focus_title', pid), category=outcome['category'],
                    question='Can the cited episodes be traced to exact quotations in their native messages?',
                    proposal='Resolve the missing source citations and restage this packet.',
                    pros_cons=[dict(severity='big', side='con', point=outcome['reason'])],
                    nodes=outcome['nodes'], raw_reason=outcome['reason'],
                ))
            elif outcome['status'] == 'exception':
                exceptions.append(_make_exception(
                    packet_id=pid,
                    focus_title=pmeta.get('focus_title', pid),
                    category=outcome['category'],
                    question=f"Resolve guard refusal on cluster {pmeta.get('focus_title', pid)!r} before folding?",
                    proposal=f"Deterministic fold guard blocked auto-staging: {outcome['reason']}. Review conflicting properties or topology.",
                    pros_cons=[
                        dict(severity='big', side='pro', point='Hard invariant caught a property/topology conflict before any database write.'),
                        dict(severity='little', side='con', point='Requires explicit survivor property choice or separate handling.'),
                    ],
                    nodes=outcome.get('nodes') or [],
                    raw_reason=outcome['reason'],
                ))
            elif outcome['status'] == 'ready':
                # Drop per-packet effect_plan (which retains full 14k+ PART_OF topology copies)
                # once isolation validation succeeds; the unified batch builds the staged plan.
                ready_bundles.append(dict(packet=pmeta, **{k: v for k, v in outcome.items() if k != 'effect_plan'}))

        for ex in prior_exceptions.values():
            pid = ex.get('packet_id')
            if pid and pid in requested_exclude_set and pid not in applied_pids:
                matched_excludes.add(pid)
        for pid in requested_exclude_set:
            if pid in pkt_meta_by_id and pid not in applied_pids:
                matched_excludes.add(pid)
        excluded_packets = sorted(matched_excludes)
        unmatched_exclude_packets = sorted(requested_exclude_set - matched_excludes)

        # Combine non-overlapping ready bundles into one unified staged `plan.json`
        req = _active_owner_yield()
        if req is not None:
            summary = _yield_summary('stage', req, workspace=_display_path(ws), inspected_packets=inspected_packets)
            print(json.dumps(summary, indent=2))
            return summary
        combined_plan = None
        merged_sources: dict[str, list[dict]] = {}
        staged_operations_preview = []
        used_nodes: set[str] = set()
        used_messages: dict[tuple[str, str], dict] = {}
        accepted_bundles = []
        for b in ready_bundles:
            if set(b['touched_ids']) & used_nodes:
                # Overlapping packet: stage in next wave rather than colliding in one transaction
                continue
            if not _sources_compatible(used_messages, b['sources']):
                # Conflicting native message row for a shared (source_ref, native_id):
                # defer this packet to a later wave rather than nulling out shared witness rows.
                continue
            used_nodes.update(b['touched_ids'])
            _record_source_messages(used_messages, b['sources'])
            accepted_bundles.append(b)

        if accepted_bundles:
            combined_plan, merged_sources, accepted_bundles, staged_operations_preview, batch_exceptions = _prepare_unified_bundles(
                fold_mod,
                session,
                accepted_bundles,
                ws.name,
                backup_path,
                project_topology=project_topology,
                excluded_packets=excluded_packets,
                unmatched_exclude_packets=unmatched_exclude_packets,
                workspace_exclude_file=workspace_exclude_file,
            )
            exceptions.extend(batch_exceptions)
        if combined_plan is None:
            (staged_dir / 'sources.json').unlink(missing_ok=True)

    # Re-evaluation replaces earlier queue entries. Keep open deferrals for other packets,
    # and retain archived rows even after their run directory is gone.
    merged_exc_map = {}
    for exc_id, ex in prior_exceptions.items():
        pid = ex.get('packet_id')
        if pid in evaluated_pids or pid in matched_excludes:
            continue
        if ex.get('category') == 'stale_node_inventory':
            archived_stale[exc_id] = ex
            continue
        if ex.get('category') == 'process_error':
            if pid in retired_failed_pids or (pkt_meta_by_id and pid and pid not in pkt_meta_by_id
                                             and pid not in run_pids):
                archived_stale[exc_id] = dict(ex, archive_reason='packet_retired')
                continue
            raw_reason = ex.get('raw_reason') or ''
            if pid in gpu_busy_errors and isinstance(raw_reason, str) and (
                    raw_reason in gpu_busy_errors[pid] or _gpu_busy_trace_reason(raw_reason)):
                continue
        merged_exc_map[exc_id] = ex
    for ex in exceptions:
        merged_exc_map[ex['exception_id']] = ex
    all_exceptions = list(merged_exc_map.values())
    archived_stale_exceptions = [ex for exc_id, ex in archived_stale.items() if exc_id not in merged_exc_map]
    if any(ex.get('packet_id') not in evaluated_pids and ex.get('packet_id') not in matched_excludes
           for ex in prior_exceptions.values()):
        scope_verified = _check_scope(prior_queue, scope) and scope_verified
    # Explicit nulls prevent an unscoped historical pass/exception inheriting a new packet header.
    published_scope = scope if scope_verified else dict.fromkeys(scope)

    summary = dict(
        **published_scope,
        staged_at=datetime.now(timezone.utc).isoformat(),
        status='incomplete' if any(ex['category'] == 'process_error' for ex in all_exceptions) else 'complete',
        workspace=_display_path(ws),
        applied_to_production=False,
        reviewer=', '.join(sorted(reviewers)) or 'local model',
        counts=dict(
            total_packets_in_workspace=len(pkt_meta_by_id),
            packets_previously_applied=already_applied_packets,
            packets_excluded=len(excluded_packets),
            packets_evaluated_by_model=inspected_packets,
            packets_staged_ready=len(accepted_bundles),
            staged_operations=len(staged_operations_preview),
            merges_staged=sum(1 for x in staged_operations_preview if x['action'] == 'merge'),
            retitles_staged=sum(1 for x in staged_operations_preview if x.get('new_name')),
            part_of_links_staged=sum(1 for x in staged_operations_preview
                                     if x['action'] == 'link' and not x.get('part_of_already_present')),
            part_of_links_already_present=len(already_linked_noops),
            relationships_to_move=(combined_plan or {}).get('counts', {}).get('relationships_touched', 0),
            kept_anchors=kept_distinct_count,
            tier3_exceptions=len(all_exceptions),
            transient_gpu_busy_deferred=transient_gpu_busy_deferred,
            archived_stale_exceptions=len(archived_stale_exceptions),
        ),
        plan_digest=(combined_plan or {}).get('plan_digest'),
        plan_path=_display_path(staged_dir / 'plan.json') if combined_plan else None,
        workspace_exclude_file=workspace_exclude_file,
        excluded_packets=excluded_packets,
        unmatched_exclude_packets=unmatched_exclude_packets,
        operations=staged_operations_preview,
        already_linked_noops=already_linked_noops,
        stale_decisions=stale_decisions,
        archived_stale_exceptions=archived_stale_exceptions,
    )
    _publish_json(staged_dir / 'exceptions.json', dict(
        **published_scope,
        generated_at=summary['staged_at'],
        workspace=summary['workspace'],
        exception_count=len(all_exceptions),
        exceptions=all_exceptions,
        archived_stale_exceptions=archived_stale_exceptions,
    ))

    _write_markdown_report(ws / 'REPORT.md', packets_manifest, summary, all_exceptions)
    if combined_plan is not None:
        _publish_json(staged_dir / 'sources.json', merged_sources)
        _publish_json(staged_dir / 'plan.json', combined_plan)
    # The summary is the commit record for the plan/summary pair. Apply takes the
    # same lock and requires both the recorded digest and the recomputed plan hash.
    _publish_json(staged_dir / 'staged_summary.json', summary)
    pointer = LATEST_POINTER
    pointer.parent.mkdir(parents=True, exist_ok=True)
    with locked(pointer.with_suffix('.lock')):
        _publish_json(pointer, dict(
            **published_scope,
            updated_at=summary['staged_at'],
            workspace=summary['workspace'],
            staged_summary=str((staged_dir / 'staged_summary.json').resolve()),
            exceptions=str((staged_dir / 'exceptions.json').resolve()),
            report=str((ws / 'REPORT.md').resolve()),
        ))
    print(json.dumps({k: v for k, v in summary.items() if k != 'operations'}, indent=2))
    return summary


def _render_applied_report(ws: Path, summary: dict):
    packets = ws / 'packets.json'
    manifest = json.loads(packets.read_text(encoding='utf-8')) if packets.exists() else {}
    queue = json.loads((ws / 'staged/exceptions.json').read_text(encoding='utf-8'))
    _write_markdown_report(ws / 'REPORT.md', manifest, summary, queue['exceptions'])


def _write_markdown_report(path: Path, packets_manifest: dict, summary: dict, exceptions: list[dict]):
    c = summary['counts']
    applied = summary.get('applied_to_production') or summary.get('applied_to_scratch')
    state = 'Staged preview'
    if applied:
        state = 'Scratch rehearsal' if summary.get('applied_to_scratch') else 'Applied to production'
    lines = [f'# Node reconciliation — {state}', '', f'## Decision for {owner.owner_name()}', '']
    if summary.get('plan_digest') and not applied:
        lines.append(f"Apply the staged batch of {c['staged_operations']} operations?")
    if exceptions:
        lines.append('One open item requires review.' if len(exceptions) == 1 else
                     f'{len(exceptions)} open items require review.')
    elif applied or not summary.get('plan_digest'):
        lines.append('No Tier 3 decision is pending.')
    if summary.get('applied_to_scratch'):
        lines.append('The production plan remains staged.')
    lines += ['', '## Tier 3 exception queue', '']
    if not exceptions:
        lines.append('_Zero exceptions in this batch._')
    else:
        for exc in exceptions:
            lines.append(f"### `{exc['exception_id']}` — {exc['focus_title']} (`{exc['category']}`)")
            lines.append(f"- **Question:** {exc['question_for_owner']}")
            lines.append(f"- **Proposal:** {exc['proposal']}")
            for pc in exc.get('pros_cons', []):
                lines.append(f"- **[{pc['severity'].capitalize()} {pc['side'].capitalize()}]** {pc['point']}")
            if exc.get('nodes'):
                node_links = ', '.join(f"{n['name']} (`{'/'.join(n.get('types') or [])}`, `{n['uuid'][:8]}`)" for n in exc['nodes'])
                lines.append(f"- **Nodes:** {node_links}")
            lines.append('')

    lines += ['', '## Batch audit', '',
              f"- Scanned {packets_manifest.get('total_graph_entities', 0)} entities. "
              f"Evaluated {c['packets_evaluated_by_model']} packets.",
              f"- {state}. {c['merges_staged']} merges, {c['retitles_staged']} retitles, "
              f"{c['part_of_links_staged']} directed PART_OF links.",
              f"- {c.get('part_of_links_already_present', 0)} links already present. "
              f"{len(summary.get('stale_decisions', []))} decisions pruned for absent endpoints.",
              f"- {c.get('transient_gpu_busy_deferred', 0)} Librarian attempts deferred due to GPU contention.",
              f"- {len(summary.get('archived_stale_exceptions', []))} stale exceptions archived.",
              f"- Plan digest `{summary.get('plan_digest') or 'none'}`."]
    if summary.get('workspace_exclude_file'):
        lines.append(f"- Workspace exclude file loaded: `{summary['workspace_exclude_file']}`.")
    if summary.get('excluded_packets'):
        lines.append(
            f"- Explicitly excluded {len(summary['excluded_packets'])} packet(s) by owner request: "
            + ', '.join(f'`{pid}`' for pid in summary['excluded_packets']) + '.'
        )
    if summary.get('unmatched_exclude_packets'):
        lines.append(
            f"- Unmatched exclude packet ID(s) not present in unapplied workspace runs: "
            + ', '.join(f'`{pid}`' for pid in summary['unmatched_exclude_packets']) + '.'
        )
    if applied:
        receipt = (ROOT / summary['receipt_path']).resolve()
        url = (receipt.relative_to(path.parent.resolve()).as_posix()
               if receipt.is_relative_to(path.parent.resolve()) else receipt.as_uri())
        lines.extend([f"- Applied at {summary['applied_at']} with `{summary['authorization']}` authorization.",
                      f"- [Rollback receipt](<{url}>)."])
        if summary.get('skip_backup_verification'):
            lines.append('- `--skip-backup-verification` bypassed the independent backup check. '
                         'The transaction checked live before-images.')
    lines += ['', '### ' + ('Applied operations' if applied else 'Staged operations'), '',
              '| Packet | Action | Node | Target / Survivor | New Title | Reviewer reasoning |',
              '|---|---|---|---|---|---|']
    for op in summary.get('operations', []):
        lines.append(
            f"| `{op['packet_id']}` | `{op['action']}` | {op['node_name']} (`{'/'.join(op['node_types'])}`, `{op['node_uuid'][:8]}`) | "
            f"{(op['target_name'] + ' (`' + op['target_uuid'][:8] + '`)') if op.get('target_uuid') else '—'} | "
            f"{op.get('new_name') or '—'} | {(op.get('reason') or '').replace('|', '/')} |"
        )
    if not summary.get('operations'):
        lines.append('| — | — | No executable operations staged | — | — | — |')

    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')


def cmd_apply(args):
    return _apply_staged(args, delegated=False)


def _apply_staged(args, *, delegated):
    with locked(Path(args.workspace) / 'staged/publication.lock'):
        return _apply_published(args, delegated=delegated)


def _apply_published(args, *, delegated):
    scope = _scope()
    ws = Path(args.workspace)
    staged_dir = ws / 'staged'
    plan_path = staged_dir / 'plan.json'
    if not plan_path.exists():
        raise SystemExit(f'No staged plan found at {plan_path}')
    plan = json.loads(plan_path.read_text(encoding='utf-8'))
    digest = plan['plan_digest']
    if args.confirm != digest:
        raise SystemExit(f'Refusing apply: --confirm must equal exact plan_digest {digest}')
    sum_path = staged_dir / 'staged_summary.json'
    fold_mod = _load_fold()
    summary = fold_mod.current_staged_summary(plan_path, plan)
    if not _check_scope(summary, scope):
        raise SystemExit('Stage this packet from source evidence pinned to the selected Neo4j target.')
    if not plan.get('source', {}).get('reconcile_witnesses') or 'project_topology_before' not in plan:
        raise SystemExit('Restage this reconciliation plan with full native evidence and topology.')
    fold_args = argparse.Namespace(
        plan=str(plan_path),
        confirm=digest,
        backup=str(Path(args.backup)),
        skip_backup_verification=args.skip_backup_verification,
    )
    sources = json.loads((staged_dir / 'sources.json').read_text(encoding='utf-8')) if delegated else None
    for gate in (holds.check_gate('reconcile'), holds.caller_nightly_gate()):
        if gate is not None and not gate['allowed']:
            return _yield_summary('pre_apply', dict(reason=gate['reason'], gate=gate),
                                  gate=gate, workspace=_display_path(ws), auto_apply_skipped=True)
    if delegated:
        receipt_path = fold_mod.apply_delegated_reconcile(fold_args, sources=sources)
    else:
        receipt_path = fold_mod.apply_human_confirmed(fold_args, plan_path, plan)
    # The executor returns this transaction's receipt only after commit.
    receipt_path = receipt_path.resolve()
    receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
    receipt_rel = str(receipt_path.relative_to(ROOT)) if receipt_path.is_relative_to(ROOT) else str(receipt_path)
    commit = json.loads(receipt_path.with_name('committed.json').read_text(encoding='utf-8'))
    if (commit.get('state') != 'committed' or commit.get('plan_digest') != digest
            or commit.get('receipt_digest') != receipt['receipt_digest']):
        raise SystemExit('The fold commit marker does not match the rollback receipt. Verify the graph before retry.')
    applied_at = commit['committed_at']
    summary.update(applied_to_production=True, applied_to_scratch=False,
                   applied_at=applied_at, receipt_path=receipt_rel, authorization=receipt['authorization'],
                   skip_backup_verification=receipt['backup'].get('verification_skipped', False))
    _publish_json(sum_path, summary)
    applied_pids = sorted({op['packet_id'] for op in summary.get('operations', []) if op.get('packet_id')})
    for pid in applied_pids:
        marker = ws / 'runs' / pid / 'applied.json'
        if marker.parent.exists():
            _publish_json(marker, dict(
                group=summary['group'], database=summary['database'], target_id=summary['target_id'],
                applied_at=applied_at,
                plan_digest=digest,
                receipt_path=receipt_rel,
            ))
    _render_applied_report(ws, summary)
    return receipt_path


def cmd_sweep(args):
    """End-to-end wave: refresh Tier 1 cluster -> run N untouched packets -> Tier 3 stage -> optional auto-apply."""
    if args.auto_apply and args.skip_backup_verification:
        raise SystemExit('Delegated reconciliation requires a verified backup; remove --skip-backup-verification.')
    ws = Path(args.workspace)
    cli_excludes, ws_excludes, workspace_exclude_file = _load_stage_excludes(args)
    excluded_set = set(cli_excludes) | set(ws_excludes)
    req = _active_owner_yield()
    if req is not None:
        return _yield_summary('sweep', req, workspace=_display_path(ws))
    cmd_cluster(argparse.Namespace(workspace=ws, merge_readiness=args.merge_readiness))
    req = _active_owner_yield()
    if req is not None:
        return _yield_summary('sweep', req, workspace=_display_path(ws))
    manifest = json.loads((ws / 'packets.json').read_text(encoding='utf-8'))
    if ws_excludes:
        scope = _scope()
        runs_root = ws / 'runs'
        run_dirs = [p for p in sorted(runs_root.glob('*')) if p.is_dir()] if runs_root.exists() else []
        run_pids = {p.name for p in run_dirs}
        applied_pids: set[str] = set()
        for pdir in run_dirs:
            applied_file = pdir / 'applied.json'
            if applied_file.exists():
                _check_scope(json.loads(applied_file.read_text(encoding='utf-8')), scope)
                applied_pids.add(pdir.name)
        prior_exc_path = ws / 'staged' / 'exceptions.json'
        prior_exc_pids: set[str] = set()
        if prior_exc_path.exists():
            prior_queue = json.loads(prior_exc_path.read_text(encoding='utf-8'))
            prior_exc_pids = {ex['packet_id'] for ex in prior_queue.get('exceptions', []) if ex.get('packet_id')}
        pkt_meta_by_id = {p['packet_id']: p for p in manifest.get('packets', [])}
        _validate_workspace_excludes(
            ws_excludes,
            workspace_exclude_file,
            applied_pids=applied_pids,
            run_pids=run_pids,
            pkt_meta_by_id=pkt_meta_by_id,
            prior_exc_pids=prior_exc_pids,
        )
    retryable = DEFERRED_PASS_STATUSES
    if getattr(args, 'retry_errors', False):
        retryable = retryable | {'process_error'}
    untouched = []
    for row in manifest.get('packets', []):
        if len(untouched) >= args.limit:
            break
        if args.kind and row['kind'] != args.kind:
            continue
        if row['packet_id'] in excluded_set:
            continue
        pdir = ws / 'runs' / row['packet_id']
        if (pdir / 'applied.json').exists():
            continue
        passes = _active_passes(pdir)
        if passes and _pass_result(passes[-1]).get('status') not in retryable:
            continue
        untouched.append(row['packet_id'])
    wave = {}
    if untouched:
        wave = cmd_run(argparse.Namespace(
            workspace=ws, limit=len(untouched), kind=None,
            packet_ids=untouched, max_calls=args.max_calls, force=False,
            profile=getattr(args, 'profile', None),
            provider=getattr(args, 'provider', None),
            max_dollars=getattr(args, 'max_dollars', None),
        ))
        if isinstance(wave, dict) and wave.get('status') == 'yielded_to_owner':
            return wave
    req = _active_owner_yield()
    if req is not None:
        return _yield_summary('sweep', req, workspace=_display_path(ws))
    summary = cmd_stage(argparse.Namespace(
        workspace=ws,
        backup=args.backup,
        exclude_packets=getattr(args, 'exclude_packets', []),
        exclude_file=getattr(args, 'exclude_file', []),
        no_workspace_excludes=getattr(args, 'no_workspace_excludes', False),
    ))
    if isinstance(summary, dict) and summary.get('status') == 'yielded_to_owner':
        return summary
    if wave.get('status') == 'incomplete' or summary.get('status') == 'incomplete':
        print('Sweep incomplete. See staged/exceptions.json and REPORT.md for failed Librarian attempts.')
        return dict(status='incomplete')
    if wave.get('status') == 'gpu_busy':
        return wave
    if args.auto_apply:
        # Safety invariant: check cooperative yield BEFORE entering atomic Neo4j fold apply,
        # and NEVER interrupt mid-commit once `_apply_staged` begins.
        req = _active_owner_yield()
        if req is not None:
            return _yield_summary('pre_apply', req, workspace=_display_path(ws), auto_apply_skipped=True)
        digest = summary.get('plan_digest')
        if digest and summary.get('counts', {}).get('staged_operations', 0) > 0:
            applied = _apply_staged(argparse.Namespace(
                workspace=ws,
                confirm=digest,
                backup=args.backup,
                skip_backup_verification=args.skip_backup_verification,
            ), delegated=True)
            if isinstance(applied, dict) and applied.get('status') == 'yielded_to_owner':
                return applied
            summary = json.loads((ws / 'staged/staged_summary.json').read_text(encoding='utf-8'))
    return summary


def _active_process_error_info(pdir: Path) -> tuple[str | None, str | None, list[dict]]:
    """Inspect all passes in `_active_passes(pdir)` for recoverable `process_error` chains.

    Returns `(latest_pass_name, combined_error_text, pass_results)` when at least one pass is
    `process_error` and every other pass in the active chain is either `process_error` or a
    deferred pass (`gpu_busy` / `yielded_to_owner`). Returns `(None, None, pass_results)` if
    any pass is a completed proposal or `held_run` (which must never be archived by `archive-errors`).
    """
    passes = _active_passes(pdir)
    if not passes:
        return None, None, []
    results = [(folder, _pass_result(folder)) for folder in passes]
    err_entries = [(folder, res) for folder, res in results if res.get('status') == 'process_error']
    if not err_entries:
        return None, None, [res for _, res in results]
    allowed_statuses = {'process_error'} | DEFERRED_PASS_STATUSES
    if any(res.get('status') not in allowed_statuses for _, res in results):
        return None, None, [res for _, res in results]
    latest_err_folder, _ = err_entries[-1]
    err_texts = [str(res.get('error') or res.get('stderr') or '') for _, res in err_entries]
    return latest_err_folder.name, '\n'.join(t for t in err_texts if t), [res for _, res in results]


def cmd_archive_errors(args):
    """Explicitly and reversibly archive dead historical `process_error` runs so packets re-enter the untouched queue."""
    all_errors = bool(getattr(args, 'all_errors', False))
    matches = [m for m in (getattr(args, 'match', None) or []) if isinstance(m, str)]
    if not all_errors:
        if not matches or any(not m.strip() for m in matches):
            raise SystemExit('archive-errors requires non-empty --match SUBSTRING or --all-errors')
    dry_run = bool(getattr(args, 'dry_run', False))
    ws = Path(args.workspace).resolve()
    runs_root = ws / 'runs'
    staged_dir = ws / 'staged'
    staged_dir.mkdir(parents=True, exist_ok=True)
    scope = _scope()

    def _error_matches(text: str) -> bool:
        return all_errors or any(m in text for m in matches)

    with locked(staged_dir / 'publication.lock'):
        saw_scope = False
        scope_verified = True
        manifest_path = ws / 'packets.json'
        packets_manifest = json.loads(manifest_path.read_text(encoding='utf-8')) if manifest_path.exists() else {}
        if packets_manifest:
            saw_scope = True
            scope_verified = _check_scope(packets_manifest, scope) and scope_verified
        active_pids = {p['packet_id'] for p in packets_manifest.get('packets', []) if p.get('packet_id')}

        exc_path = staged_dir / 'exceptions.json'
        exc_doc = json.loads(exc_path.read_text(encoding='utf-8')) if exc_path.exists() else None
        if exc_doc is not None:
            saw_scope = True
            scope_verified = _check_scope(exc_doc, scope) and scope_verified

        matched: list[dict] = []
        remaining_active_errors = 0
        run_dirs = [p for p in (sorted(runs_root.glob('*')) if runs_root.exists() else []) if p.is_dir()]
        evaluated_run_pids: set[str] = set()
        for pdir in run_dirs:
            pid = pdir.name
            if active_pids and pid not in active_pids:
                continue
            if (pdir / 'applied.json').exists():
                evaluated_run_pids.add(pid)
                continue
            latest_pass, err_text, pass_results = _active_process_error_info(pdir)
            for res in pass_results:
                saw_scope = True
                scope_verified = _check_scope(res, scope) and scope_verified
            if any(res.get('status') not in DEFERRED_PASS_STATUSES for res in pass_results):
                evaluated_run_pids.add(pid)
            if latest_pass is None or err_text is None:
                continue
            if not _error_matches(err_text):
                remaining_active_errors += 1
                continue
            matched.append(dict(
                packet_id=pid,
                pdir=pdir,
                latest_pass=latest_pass,
                error_excerpt=err_text[:500],
            ))

        # Also identify active process_error rows in staged/exceptions.json whose runs/<pid>
        # directory is absent or has only deferred active passes (e.g., pass2=yielded_to_owner),
        # matching _stage_locked()'s preservation rule so they do not leave status='incomplete' stuck.
        orphan_exc_pids: set[str] = set()
        if exc_doc is not None:
            for ex in exc_doc.get('exceptions') or []:
                if ex.get('category') != 'process_error':
                    continue
                pid = ex.get('packet_id')
                if not pid or pid in evaluated_run_pids:
                    continue
                if active_pids and pid not in active_pids:
                    continue
                raw_reason = str(ex.get('raw_reason') or '')
                if _error_matches(raw_reason):
                    orphan_exc_pids.add(pid)
                else:
                    remaining_active_errors += 1

        now_utc = datetime.now(timezone.utc)
        stamp = now_utc.strftime('%Y%m%dT%H%M%SZ')
        archive_root = ws / 'archived_errors'
        archive_dir = archive_root / stamp
        if archive_dir.exists():
            archive_dir = archive_root / now_utc.strftime('%Y%m%dT%H%M%S%fZ')

        published_scope = scope if (saw_scope and scope_verified) else dict.fromkeys(scope)
        archived_records: list[dict] = []
        archived_exception_ids: list[str] = []
        skipped_busy: list[str] = []
        archive_manifest_path: Path | None = None

        if dry_run:
            matched_pids_dry = {item['packet_id'] for item in matched} | orphan_exc_pids
            if exc_doc is not None and matched_pids_dry:
                for ex in exc_doc.get('exceptions') or []:
                    if ex.get('category') == 'process_error' and ex.get('packet_id') in matched_pids_dry:
                        archived_exception_ids.append(ex.get('exception_id') or ex['packet_id'])
            archived_records = [
                dict(
                    packet_id=item['packet_id'],
                    original_path=_display_path(item['pdir']),
                    latest_pass=item['latest_pass'],
                    error_excerpt=item['error_excerpt'],
                )
                for item in matched
            ]
        elif matched or orphan_exc_pids:
            moved_pids: set[str] = set()
            try:
                for item in matched:
                    pdir = item['pdir']
                    pid = item['packet_id']
                    try:
                        # Briefly check per-packet lock so we never race a running attempt,
                        # then release before moving on Windows.
                        with locked(pdir / 'attempt.lock', timeout=0):
                            if (pdir / 'applied.json').exists():
                                continue
                            rechecked_pass, rechecked_err, _ = _active_process_error_info(pdir)
                            if rechecked_pass is None or rechecked_err is None or not _error_matches(rechecked_err):
                                continue
                        archive_dir.mkdir(parents=True, exist_ok=True)
                        dest = archive_dir / pid
                        shutil.move(str(pdir), str(dest))
                    except (TimeoutError, PermissionError, OSError):
                        skipped_busy.append(pid)
                        remaining_active_errors += 1
                        continue
                    moved_pids.add(pid)
                    archived_records.append(dict(
                        packet_id=pid,
                        original_path=_display_path(pdir),
                        archived_path=_display_path(dest),
                        latest_pass=rechecked_pass,
                        error_excerpt=rechecked_err[:500],
                    ))
            finally:
                # Always flush exception cleanup + audit manifest for any packets moved or
                # orphan exceptions matched, even if a later packet errored.
                clean_pids = moved_pids | orphan_exc_pids
                if clean_pids:
                    archive_dir.mkdir(parents=True, exist_ok=True)
                    archive_manifest_path = archive_dir / 'manifest.json'
                    if exc_doc is not None:
                        kept_exc: list[dict] = []
                        stale_exc = list(exc_doc.get('archived_stale_exceptions') or [])
                        seen_stale = {e.get('exception_id') for e in stale_exc if e.get('exception_id')}
                        for ex in exc_doc.get('exceptions') or []:
                            if ex.get('category') == 'process_error' and ex.get('packet_id') in clean_pids:
                                eid = ex.get('exception_id')
                                if eid:
                                    archived_exception_ids.append(eid)
                                archived_row = dict(
                                    ex,
                                    archive_reason='archived_error_recovery',
                                    archived_errors_manifest=_display_path(archive_manifest_path),
                                )
                                if not eid or eid not in seen_stale:
                                    stale_exc.append(archived_row)
                                    if eid:
                                        seen_stale.add(eid)
                            else:
                                kept_exc.append(ex)
                        exc_doc['exceptions'] = kept_exc
                        exc_doc['exception_count'] = len(kept_exc)
                        exc_doc['archived_stale_exceptions'] = stale_exc
                        _publish_json(exc_path, exc_doc)

                    if archived_records or archived_exception_ids:
                        _publish_json(archive_manifest_path, dict(
                            archived_at=now_utc.isoformat(),
                            workspace=_display_path(ws),
                            **published_scope,
                            match_substrings=matches,
                            all_errors=all_errors,
                            archived_count=len(archived_records),
                            archived_exception_ids=archived_exception_ids,
                            orphan_exception_packets=sorted(orphan_exc_pids),
                            skipped_busy_packets=skipped_busy,
                            archived_packets=archived_records,
                        ))
                        _withdraw_stage(staged_dir)
                    else:
                        archive_manifest_path = None
                        if archive_dir.is_dir() and not any(archive_dir.iterdir()):
                            archive_dir.rmdir()

    summary = dict(
        status='ok',
        dry_run=dry_run,
        workspace=_display_path(ws),
        match_substrings=matches,
        all_errors=all_errors,
        archived_count=len(archived_records),
        archived_exception_count=len(archived_exception_ids),
        orphan_exception_packets=sorted(orphan_exc_pids),
        skipped_busy_packets=skipped_busy,
        remaining_active_process_errors=remaining_active_errors,
        manifest_path=_display_path(archive_manifest_path) if archive_manifest_path else None,
        archived_packets=[r['packet_id'] for r in archived_records],
    )
    print(json.dumps(summary, indent=2))
    return summary


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest='cmd', required=True)

    p_cluster = sub.add_parser('cluster', help='Tier 1: build prioritized deterministic reconciliation packets ($0)')
    p_cluster.add_argument('--workspace', type=Path, required=True)
    p_cluster.add_argument('--merge-readiness', type=Path, default=DEFAULT_MERGE_READINESS)
    p_cluster.set_defaults(func=cmd_cluster)

    p_run = sub.add_parser('run', help='Tier 2: run Live Librarian on selected packets (local, cloud, or BYOM)')
    p_run.add_argument('--workspace', type=Path, required=True)
    p_run.add_argument('--limit', type=int, default=5)
    p_run.add_argument('--kind', choices=['same_type_duplicates', 'project_umbrella', 'mixed_type_cluster'], default=None)
    p_run.add_argument('--packet-ids', nargs='*', default=None)
    p_run.add_argument('--max-calls', type=int, default=0, help='Optional call limit; 0 lets the model finish.')
    p_run.add_argument('--profile', choices=['local', 'api'], default=None,
                       help='Runtime profile (local or api); defaults to configured wary.yaml profile.')
    p_run.add_argument('--provider', default=None,
                       help='Named LLM provider (e.g. local, openai, openrouter).')
    p_run.add_argument('--max-dollars', type=float, default=None,
                       help='Optional per-packet USD spend cap for metered cloud/BYOM providers.')
    p_run.add_argument('--force', action='store_true')
    p_run.set_defaults(func=cmd_run)

    p_stage = sub.add_parser('stage', help='Tier 3: validate native witnesses, prepare guarded plan & isolate Exception Queue (no DB writes)')
    p_stage.add_argument('--workspace', type=Path, required=True)
    p_stage.add_argument('--backup', type=Path, default=DEFAULT_BACKUP)
    p_stage.add_argument(
        '--exclude-packets',
        action='append',
        default=[],
        help='Packet ID(s) to explicitly exclude from staging (comma-separated and/or repeatable).',
    )
    p_stage.add_argument(
        '--exclude-file',
        type=Path,
        action='append',
        default=[],
        help='UTF-8 text file listing packet IDs to exclude (one per line; blank lines and # comments ignored).',
    )
    p_stage.add_argument(
        '--no-workspace-excludes',
        action='store_true',
        help=f'Ignore persistent {WORKSPACE_EXCLUDES_NAME} in the workspace directory.',
    )
    p_stage.set_defaults(func=cmd_stage)

    p_apply = sub.add_parser('apply', help='Human apply: --confirm and WARY_NAMED_FOLD_APPROVED must both match the digest')
    p_apply.add_argument('--workspace', type=Path, required=True)
    p_apply.add_argument('--confirm', required=True)
    p_apply.add_argument('--backup', type=Path, default=DEFAULT_BACKUP)
    p_apply.add_argument('--skip-backup-verification', action='store_true')
    p_apply.set_defaults(func=cmd_apply)

    p_sweep = sub.add_parser('sweep', help='Incremental wave: cluster -> model run -> guarded stage -> optional auto-apply')
    p_sweep.add_argument('--workspace', type=Path,
                         default=Path(owner.env('RECONCILE_WORKSPACE') or (ROOT / 'data/runs/reconcile')))
    p_sweep.add_argument('--limit', type=int, default=8)
    p_sweep.add_argument('--kind', choices=['same_type_duplicates', 'project_umbrella', 'mixed_type_cluster'], default=None)
    p_sweep.add_argument('--max-calls', type=int, default=0, help='Optional call limit; 0 lets the model finish.')
    p_sweep.add_argument('--profile', choices=['local', 'api'], default=None,
                         help='Runtime profile (local or api); defaults to configured wary.yaml profile.')
    p_sweep.add_argument('--provider', default=None,
                         help='Named LLM provider (e.g. local, openai, openrouter).')
    p_sweep.add_argument('--max-dollars', type=float, default=None,
                         help='Optional per-packet USD spend cap for metered cloud/BYOM providers.')
    p_sweep.add_argument('--merge-readiness', type=Path, default=DEFAULT_MERGE_READINESS)
    p_sweep.add_argument('--backup', type=Path, default=DEFAULT_BACKUP)
    p_sweep.add_argument('--auto-apply', action='store_true',
                         help='Delegate guarded routine folds, retitles and PART_OF links staged by this sweep')
    p_sweep.add_argument('--retry-errors', action='store_true',
                         help='Retry active packets whose latest Librarian attempt failed')
    p_sweep.add_argument('--skip-backup-verification', action='store_true')
    p_sweep.add_argument(
        '--exclude-packets',
        action='append',
        default=[],
        help='Packet ID(s) to explicitly exclude from sweep execution and staging (comma-separated and/or repeatable).',
    )
    p_sweep.add_argument(
        '--exclude-file',
        type=Path,
        action='append',
        default=[],
        help='UTF-8 text file listing packet IDs to exclude (one per line; blank lines and # comments ignored).',
    )
    p_sweep.add_argument(
        '--no-workspace-excludes',
        action='store_true',
        help=f'Ignore persistent {WORKSPACE_EXCLUDES_NAME} in the workspace directory.',
    )
    p_sweep.add_argument('--result', type=Path, help='Write this invocation outcome, including deferred work')
    p_sweep.set_defaults(func=cmd_sweep)

    p_archive = sub.add_parser(
        'archive-errors',
        help='Explicitly and reversibly archive dead historical process_error runs into archived_errors/<utc-ts>/',
    )
    p_archive.add_argument('--workspace', type=Path, required=True)
    p_archive_sel = p_archive.add_mutually_exclusive_group(required=True)
    p_archive_sel.add_argument(
        '--match',
        action='append',
        default=None,
        help='Archive only active process_error packets whose latest error text contains this substring (repeatable).',
    )
    p_archive_sel.add_argument(
        '--all-errors',
        action='store_true',
        help='Archive all active process_error packets (never touches applied, completed, held_run, or semantic exceptions).',
    )
    p_archive.add_argument('--dry-run', action='store_true', help='Report matching process_error packets without moving files.')
    p_archive.set_defaults(func=cmd_archive_errors)

    args = ap.parse_args()
    result = args.func(args)
    if getattr(args, 'result', None) is not None:
        _publish_json(args.result, result if isinstance(result, dict) else dict(status='incomplete'))
    if isinstance(result, dict):
        if result.get('status') == 'yielded_to_owner':
            raise SystemExit(YIELD_EXIT_CODE)
        if result.get('status') == 'incomplete':
            raise SystemExit(1)


if __name__ == '__main__':
    main()
