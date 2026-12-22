"""Shared execution contract for reviewed graph repairs and folds (`wary/graph/fold.py`).

Enforces:
- canonical plan hash recomputation (everything except `observed_at` and `plan_digest`) verified against
  both `--confirm` and the approval environment variable before any model call or write;
- applied receipts embed the reviewed plan itself so rollback never trusts an editable path;
- verified `wary.graph.backup` manifest check covering affected UUIDs;
- Neo4j temporal property preservation (`DateTime`, `Date`, `Time`, `Duration`);
- strict affected-row count assertions inside every write statement.
"""
import hashlib
import json
import os
from pathlib import Path
import sys
from datetime import datetime, timezone

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner

G = owner.default_group()
BACKUP_MAX_AGE_HOURS = 24


class Refused(SystemExit):
    pass


def canonical(plan: dict) -> str:
    body = {k: v for k, v in plan.items() if k not in ('observed_at', 'plan_digest')}
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False, default=str).encode('utf-8')).hexdigest()


def gate(plan: dict, confirm: str | None, env_name: str) -> None:
    """Refuse unless the plan's recomputed canonical hash equals the full approved digest given twice."""
    recomputed = canonical(plan)
    if recomputed != plan.get('plan_digest'):
        raise Refused(f'refused: plan payload does not match its stored digest (recomputed {recomputed[:16]})')
    actual = owner.env(env_name) if env_name.startswith(owner.env_prefixes()) else os.environ.get(env_name)
    if not confirm or confirm != recomputed or actual != recomputed:
        raise Refused(f'refused: --confirm and {env_name} must both equal the full reviewed digest {recomputed}.')
    if plan.get('problems'):
        raise Refused(f"refused: plan has problems {plan['problems']}")


def _load_verified(backup_dir: str):
    """wary.graph.backup's own verifier: format and every file's sha256."""
    from wary.graph import backup as bk
    try:
        return bk.load_backup(Path(backup_dir))
    except (SystemExit, OSError, ValueError, KeyError) as exc:
        raise Refused(f'refused: backup failed verification: {exc!r}')


def check_backup(backup_dir: str | None, must_contain: list[str], max_age_hours: float | None = BACKUP_MAX_AGE_HOURS,
                 *, recovery_target=None) -> dict:
    """Verify a wary.graph.backup backup of this group whose parsed nodes/relationships hold every affected UUID."""
    if not backup_dir:
        raise Refused(f'refused: --backup DIR (a python -m wary.graph.backup backup of {G}) is required')
    manifest, graph = _load_verified(backup_dir)
    if manifest.get('group') != G:
        raise Refused(f"refused: backup is of group {manifest.get('group')}, not {G}")
    if recovery_target is not None:
        from wary.graph import backup
        origin = manifest.get('neo4j', {})
        if (not origin.get('uri') or not origin.get('database') or
                owner.neo4j_target_id(origin) != owner.neo4j_target_id(recovery_target)):
            raise Refused('refused: backup belongs to a different Neo4j instance')
        try:
            backup.require_complete(Path(backup_dir), manifest, graph)
        except (SystemExit, KeyError, OSError, ValueError, TypeError) as exc:
            raise Refused(f'refused: backup lacks required recovery state: {exc}') from exc
    age = (datetime.now(timezone.utc) - datetime.fromisoformat(manifest['created_at'])).total_seconds() / 3600
    if age < -5 / 60:
        raise Refused('refused: backup timestamp is in the future')
    if max_age_hours is not None and age > max_age_hours:
        raise Refused(f'refused: backup is {age:.1f} h old (limit {max_age_hours} h)')
    ids = {n['uuid'] for n in graph['nodes']} | {r['props'].get('uuid') for r in graph['relationships']}
    missing = [u for u in must_contain if u not in ids]
    if missing:
        raise Refused(f'refused: backup does not hold stored records for {missing}')
    d = Path(backup_dir)
    return dict(dir=str(d.resolve()), created_at=manifest['created_at'],
                manifest_sha256=hashlib.sha256((d / 'manifest.json').read_bytes()).hexdigest())


def backup_node_property(backup_dir: str, uuid: str, prop: str, expect_digest: str | None = None):
    """One stored property of one node from a verified backup; optionally digest-checked against the plan."""
    _, graph = _load_verified(backup_dir)
    for n in graph['nodes']:
        if n['uuid'] == uuid:
            value = n['props'].get(prop)
            if expect_digest is not None and hashlib.sha256(json.dumps(value).encode()).hexdigest() != expect_digest:
                raise Refused(f'refused: backup {prop} of {uuid} does not match the planned digest')
            return value
    raise Refused(f'refused: backup has no node {uuid}')


def capture(d, edge_ids: list[str], node_ids: list[str] = ()) -> dict:
    """Exact after-images: every property (present/absent kept; embeddings as digests) of the given edges and nodes."""
    def norm(raw):
        out = {}
        for k, v in sorted(raw.items()):
            out[k] = {'__digest__': hashlib.sha256(json.dumps(v).encode()).hexdigest()} if k.endswith('embedding') else encode(v)
        return out
    db = owner.neo4j_settings()['database']
    edges = {r['u']: dict(source=r['s'], target=r['t'], props=norm(r['p'])) for r in (x.data() for x in d.execute_query(
        "MATCH (s)-[e:RELATES_TO {group_id:$g}]->(t) WHERE e.uuid IN $ids RETURN e.uuid AS u, s.uuid AS s, t.uuid AS t, properties(e) AS p",
        {'g': G, 'ids': list(edge_ids)}, database_=db).records)}
    nodes = {r['u']: norm(r['p']) for r in (x.data() for x in d.execute_query(
        "MATCH (n:Entity {group_id:$g}) WHERE n.uuid IN $ids RETURN n.uuid AS u, properties(n) AS p",
        {'g': G, 'ids': list(node_ids)}, database_=db).records)}
    return dict(edges=edges, nodes=nodes)


def same_capture(now: dict, then: dict) -> list[str]:
    """IDs whose exact state differs, including IDs missing on either side."""
    diff = []
    for kind in ('edges', 'nodes'):
        for u in sorted(set(now[kind]) | set(then[kind])):
            if json.dumps(now[kind].get(u), sort_keys=True, default=str) != json.dumps(then[kind].get(u), sort_keys=True, default=str):
                diff.append(u)
    return diff


def file_state(path: Path) -> dict:
    import base64
    return dict(present=path.exists(), bytes_b64=base64.b64encode(path.read_bytes()).decode() if path.exists() else None)


def restore_file(path: Path, state: dict) -> None:
    import base64
    if state['present']:
        tmp = path.with_suffix(path.suffix + '.restore')
        tmp.write_bytes(base64.b64decode(state['bytes_b64']))
        os.replace(tmp, path)
    elif path.exists():
        path.unlink()
    if file_state(path) != state:
        raise RuntimeError(f'{path} not restored to its recorded state')


def encode(v):
    """JSON-safe value that keeps Neo4j temporal types restorable."""
    name = type(v).__name__
    if name in ('DateTime', 'Date', 'Time', 'Duration') and type(v).__module__.startswith('neo4j'):
        return {'__neo4j__': name, 'iso': v.iso_format()}
    if isinstance(v, list):
        return [encode(x) for x in v]
    return v


def is_temporal(v):
    return isinstance(v, dict) and '__neo4j__' in v


def set_clause(var: str, key: str, value, params: dict, idx: int) -> str:
    """Cypher SET fragment restoring one property with its type; params gains the value."""
    p = f'v{idx}'
    if is_temporal(value):
        params[p] = value['iso']
        fn = {'DateTime': 'datetime', 'Date': 'date', 'Time': 'time', 'Duration': 'duration'}[value['__neo4j__']]
        return f'{var}.`{key}` = {fn}(${p})'
    params[p] = value
    return f'{var}.`{key}` = ${p}'


def expect(result, field: str, n: int, what: str):
    """Assert an affected-row count from a transaction statement's summary counters."""
    got = getattr(result.consume().counters, field)
    if got != n:
        raise RuntimeError(f'{what}: expected {field}={n}, got {got}; transaction aborted')
