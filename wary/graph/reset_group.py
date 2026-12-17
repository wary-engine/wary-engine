"""Reset one memory group: archive its state, then delete its nodes and edges (replaces the dated archive/cleanup scripts).

    python wary/graph/reset_group.py GROUP                       # dry run: what would happen, nothing changed
    python wary/graph/reset_group.py wary-dev-X --apply
    python -m wary.graph.reset_group wary-memory --apply --confirm wary-memory --backup DIR

Run with the Graphiti environment (e.g. wary reset-group or python wary/graph/reset_group.py). Dry run reads the graph (counts only) and the files.

--apply, in this order: refuses if an ingest process holds the group; deletes the group's relationships and nodes in
one write transaction (refusing if any relationship crosses out of the group, and rolling back unless the group
reads back empty); archives the contents of the group's projection folder (except the permanent writer lock) and its rows of the
relation log into data/state/archives/reset-GROUP-<stamp>/, with a reset.json that says what was done. The
group-independent identity registry is left alone: a fresh load is meant to resolve to the same identities.

A group not starting with wary-dev- needs the group named twice (--group is the positional; --confirm repeats it) and
--backup DIR, a wary.graph.backup backup of that same group taken within the last hour (BACKUP_MAX_AGE).
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import sys

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner

ROOT = owner.ROOT
from wary.graph import backup
from wary.intake.process_lock import locked, relation_log_lock
PROJECTION = ROOT / 'data/state/record-projection'
ARCHIVES = ROOT / 'data/state/archives'
DEV_PREFIX = owner.DEV_PREFIX
BACKUP_MAX_AGE = timedelta(hours=1)   # "just taken"


def relation_log() -> Path:
    return backup.relation_log()


def graph_driver():
    return backup.driver(), backup.owner.neo4j_settings()['database']


def check_group(group: str, confirm: str | None, backup_dir: Path | None, now=None, *, database=None, registry=None):
    backup.projection_path(group, PROJECTION)
    if group.startswith(DEV_PREFIX) and backup_dir is None:
        return
    if not group.startswith(DEV_PREFIX) and confirm != group:
        raise SystemExit(f'{group} is not a {DEV_PREFIX}* group: name it twice (GROUP and --confirm {group})')
    if not backup_dir:
        raise SystemExit(f'{group} is not a {DEV_PREFIX}* group: --backup DIR (a python -m wary.graph.backup backup of it, taken within the last hour) is required')
    manifest_path = Path(backup_dir) / 'manifest.json'
    if not manifest_path.is_file():
        raise SystemExit(f'no manifest.json in {backup_dir}')
    try:
        manifest, graph = backup.load_backup(backup_dir)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise SystemExit(f'backup verification failed: {exc}') from exc
    if manifest.get('group') != group or graph.get('group') != group:
        raise SystemExit(f'{backup_dir} is not a backup of {group}')
    target = backup.owner.neo4j_settings()
    origin = manifest.get('neo4j') or {}
    if (not origin.get('uri') or not origin.get('database') or
            backup.owner.neo4j_target_id(origin) != backup.owner.neo4j_target_id(dict(target, database=database or target['database']))):
        raise SystemExit('backup belongs to a different Neo4j URI or database')
    if not graph.get('nodes') or backup.counts(graph) != manifest.get('counts'):
        raise SystemExit('backup graph is empty or its counts differ from the manifest')
    made = datetime.fromisoformat(manifest['created_at'])
    if made.tzinfo is None:
        made = made.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    if now - made > BACKUP_MAX_AGE or made > now + timedelta(minutes=5):
        raise SystemExit(f'the backup of {group} in {backup_dir} was made {made.isoformat()}; take a fresh one (within {BACKUP_MAX_AGE})')
    directory = backup.effective_registry(registry)
    if not manifest.get('registry') or backup.extended(manifest['registry']) != backup.extended(directory):
        raise SystemExit('backup registry differs from the effective writer registry; select the writer registry and take a fresh backup')
    backup.require_complete(backup_dir, manifest, graph)
    projection = backup.projection_path(group, PROJECTION)
    names = {p.name for p in projection.iterdir() if p.name != 'ingest.lock'} if projection.exists() else set()
    files = manifest['files']
    if names != {Path(rel).name for rel in files if Path(rel).parent == Path('projection')}:
        raise SystemExit('projection state changed after backup')
    for rel, meta in files.items():
        prefix = Path(rel).parent
        if prefix in (Path('registry'), Path('projection')):
            path = backup.extended((directory if prefix == Path('registry') else projection) / Path(rel).name)
            if not path.is_file() or backup.sha(path.read_bytes()) != meta['sha256']:
                raise SystemExit(f'checkpoint changed after backup: {rel}')
    live_rows = [json.loads(line) for line in split_relation_log(relation_log(), group)[1].splitlines()]
    saved_rows = [json.loads(line) for line in backup.extended(Path(backup_dir) / 'relations/log.jsonl').read_bytes().splitlines()
                  ] if 'relations/log.jsonl' in files else []
    if live_rows != saved_rows:
        raise SystemExit('relation journal changed after backup')
    return backup.graph_fingerprint(graph)


counts = backup.group_counts
delete = backup.delete_group_tx


def split_relation_log(path: Path, group: str):
    """(kept bytes, removed bytes): the log's rows for the group are separated byte for byte."""
    if not path.exists():
        return None, b''
    kept, removed = [], []
    for line in path.read_bytes().splitlines(keepends=True):
        try:
            mine = bool(line.strip()) and json.loads(line).get('group') == group
        except ValueError:
            mine = False
        (removed if mine else kept).append(line)
    return b''.join(kept), b''.join(removed)


def plan(group: str, session, *, verified_backup=False) -> dict:
    from wary.graph import projection_target
    projection = backup.projection_path(group, PROJECTION)
    if verified_backup:
        projection_target.matches(projection, owner.neo4j_target_id())
    else:
        projection_target.check(projection, owner.neo4j_settings())
    log = relation_log()
    kept, removed = split_relation_log(log, group)
    return dict(group=group, graph=counts(session, group), projection=str(projection) if projection.exists() else None,
                projection_files=sum(1 for p in projection.rglob('*') if p.is_file()) if projection.exists() else 0,
                relation_log=str(log), relation_rows=len(removed.splitlines()), _kept=kept, _removed=removed)


def apply(group: str, session, found: dict, stamp: str, checkpoint=None) -> dict:
    archive = ARCHIVES / f'reset-{group}-{stamp}'
    if archive.exists():
        raise SystemExit(f'archive folder exists: {archive}')
    log = Path(found['relation_log'])
    if split_relation_log(log, group) != (found['_kept'], found['_removed']):
        raise SystemExit('the relation log changed since planning; nothing was changed')
    def checked_delete(tx, group):
        if checkpoint is not None and backup.graph_fingerprint(backup.export(tx, group)) != checkpoint:
            raise SystemExit('live graph changed after backup; take a fresh backup before reset')
        return delete(tx, group)
    deleted = session.execute_write(checked_delete, group)
    archive.mkdir(parents=True)
    moved = None
    projection = backup.projection_path(group, PROJECTION)
    for child in projection.iterdir():
        if child.name == 'ingest.lock':
            continue  # Keep the writer's lock at its original path, including after reset.
        dest = archive / 'projection'
        dest.mkdir(exist_ok=True)
        shutil.move(str(child), str(dest / child.name))
        moved = str(dest)
    if found['_removed']:
        (archive / 'relations.jsonl').write_bytes(found['_removed'])
        temp = log.with_suffix('.reset.tmp')
        temp.write_bytes(found['_kept'])
        temp.replace(log)
    result = dict(group=group, reset_at=stamp, deleted=deleted, projection_archived=moved,
                  relation_rows_archived=len(found['_removed'].splitlines()),
                  identity_registry='left in place (group-independent)')
    (archive / 'reset.json').write_text(json.dumps(result, indent=1), encoding='utf-8')
    return dict(result, archive=str(archive))


def main(argv=None, driver=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('group')
    ap.add_argument('--apply', action='store_true')
    ap.add_argument('--confirm', help=owner.schema_text('the group name again; required for a group not starting with wary-dev-'))
    ap.add_argument('--backup', type=Path, help='a python -m wary.graph.backup backup of the group, taken within the last hour')
    ap.add_argument('--registry', type=Path, help='identity registry used by the writer and its backup')
    args = ap.parse_args(argv)
    projection = backup.projection_path(args.group, PROJECTION)
    opened = driver or graph_driver()
    d, database = opened
    try:
        with d.session(database=database) as session:
            if not args.apply:
                checkpoint = check_group(args.group, args.confirm, args.backup, database=database, registry=args.registry)
                if checkpoint is not None and backup.graph_fingerprint(backup.export(session, args.group)) != checkpoint:
                    raise SystemExit('live graph changed after backup')
                found = plan(args.group, session, verified_backup=checkpoint is not None)
                shown = {k: v for k, v in found.items() if not k.startswith('_')}
                print(json.dumps(dict(mode='dry run', would=shown, apply='re-run with --apply'), indent=1))
                return 0
            stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
            try:
                with locked(projection / 'ingest.lock', timeout=0):
                    with relation_log_lock(relation_log()):
                        checkpoint = check_group(args.group, args.confirm, args.backup, database=database, registry=args.registry)
                        found = plan(args.group, session, verified_backup=checkpoint is not None)
                        print(json.dumps(apply(args.group, session, found, stamp, checkpoint), indent=1))
            except TimeoutError as exc:
                raise SystemExit(f'another writer holds group {args.group} or its shared relation log ({exc})') from exc
            return 0
    finally:
        d.close()


if __name__ == '__main__':
    sys.exit(main())
