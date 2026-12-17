"""Bind a group's file checkpoints to the Neo4j destination that produced them."""
import json
from pathlib import Path

from wary.intake import owner
from wary.intake.process_lock import locked

PIN = 'neo4j-target.json'


def matches(directory, target_id):
    path = directory / PIN
    if not path.exists():
        return False
    if json.loads(path.read_text(encoding='utf-8')) != {'target_id': target_id}:
        raise ValueError(f'Projection checkpoint for {directory.name} belongs to another Neo4j target. '
                         'Use its original database, a fresh group, or a separate WARY_STATE_ROOT.')
    return True


def bind(directory, target_id):
    """Atomically publish a first binding, including for concurrent standalone writers."""
    if matches(directory, target_id):
        return
    with locked(directory.parent.parent / 'projection-target-locks' / (directory.name + '.lock')):
        if matches(directory, target_id):
            return
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / PIN
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps({'target_id': target_id}), encoding='utf-8')
        temporary.replace(path)


def _run_proves(run, group, target_id, ref, revision, source_hash):
    """The original completed batch can also vouch for a revision with no graph claim edges."""
    if run is None:
        return False
    from wary.extract.ingest import name
    from wary.graph.records import digest
    status = run / 'status.json'
    done = run / 'done' / (name(ref) + '.json')
    accepted = run / 'combined' / name(ref) / 'accepted.json'
    if not all(path.is_file() for path in (status, done, accepted)):
        return False
    pins = json.loads(status.read_text(encoding='utf-8'))
    receipt = json.loads(done.read_text(encoding='utf-8'))
    return (pins.get('group') == group and pins.get('target_id') == target_id
            and receipt.get('ref') == ref and receipt.get('source_hash') == source_hash
            and digest(json.dumps(json.loads(accepted.read_text(encoding='utf-8')), sort_keys=True)) == revision)


def _graph_revisions(group, settings):
    from neo4j import GraphDatabase
    from neo4j.exceptions import DriverError, Neo4jError
    from wary.extract.runtime_profile import canonical_target
    uri, database = canonical_target(settings['uri'], settings['database'])
    query = owner.schema_text(
        'MATCH ()-[r:RELATES_TO {group_id:$group}]->() WHERE r.wary_revision IS NOT NULL '
        'AND r.wary_source_ref IS NOT NULL RETURN DISTINCT r.wary_source_ref AS ref, '
        'r.wary_revision AS revision, r.wary_committed AS committed')
    try:
        with GraphDatabase.driver(uri, auth=(settings['user'], settings['password']), connection_timeout=5) as driver:
            with driver.session(database=database, default_access_mode='READ') as session:
                return {(r['ref'], r['revision'], r['committed'] is True) for r in session.run(query, group=group)}
    except (DriverError, Neo4jError, OSError) as error:
        raise ValueError(f'Cannot verify the legacy checkpoint for {group} on the configured Neo4j target '
                         f'({type(error).__name__}). Check the original database and connection.') from error


def check(directory: Path, settings, *, write=False, run=None):
    """Legacy files have no target. Corroborate each revision before carrying that history forward."""
    target_id = owner.neo4j_target_id(settings)
    if matches(directory, target_id):
        return
    ledger = directory / 'projected.jsonl'
    if ledger.is_file() and ledger.stat().st_size:
        revisions = {}
        for line in ledger.read_text(encoding='utf-8').splitlines():
            if line.strip():
                row = json.loads(line)
                if row.get('status') in ('planned', 'committed'):
                    revisions[row['ref'], row['revision']] = row
        pending = {key for key, row in revisions.items()
                   if not _run_proves(run, directory.name, target_id, *key, row['source_hash'])}
        if pending:
            found = _graph_revisions(directory.name, settings)
            for ref, revision in pending:
                committed = revisions[ref, revision]['status'] == 'committed'
                if (ref, revision, True) not in found and (committed or (ref, revision, False) not in found):
                    raise ValueError(f'Cannot verify the legacy projection checkpoint for {directory.name} '
                                     'on this Neo4j target. Resume its original completed run on the original '
                                     'database, or use a fresh group or a verified backup restore.')
    if write:
        bind(directory, target_id)
