"""Prepared views: one project or topic's whole answer, built live from the graph on every call. Read-only, no model calls.

The hook delivers a few top records per prompt, which cannot hold a complete topic inventory. A prepared view is the
whole set for one project or topic:
- discovery: seed Project (or Topic) nodes by name/accepted-alias pattern -> current child projects -> current member
  subjects -> current records whose SUBJECT (target end) is a member; plus current records whose fact matches the
  topic's fact pattern;
- a revision: the digest of every material dependency (record edges, PART_OF edges at the seed projects, the project set,
  artifact documents, the policy), so a caller can tell when the graph under the view changed;
- an optional curated overlay (`data/state/prepared-views/<slug>.entries.json` if present): entries attached to records
  pinned by logical id and content digest. Pins are looked up in the graph directly, not inside discovery, so a record
  discovery misses is still found. Only fully matched entries render. Revised and gone pins are reported by ID. A curated entry never hides a
  record: every discovered record no entry holds is listed by conversation.
- project scope: each record carries scope 'record' (its own project_names names a view project or its accepted alias, or its own
  fact matches the topic) or 'subject_only' (reached only through its subject's PART_OF membership). The answer lists
  record-scoped records first and subject-only records apart, with their count; none is dropped.

    python -m wary.recall.prepared_view TOPIC [--offset N] [--limit N] [--per-conversation N] [--conversation TITLE]
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace

if __package__:
    from wary.recall import node_reads
    from wary.intake import owner
    from wary.graph import records
    from wary.recall import selection_representation
    from wary.recall import supersession
else:
    from wary.recall import node_reads
    from wary.intake import owner
    from wary.graph import records
    from wary.recall import selection_representation
    from wary.recall import supersession

ROOT = owner.ROOT

published_edge = node_reads.published_edge
published_episode = node_reads.published_episode
published_node = node_reads.published_node

G = owner.default_group()
VIEWS_DIR = ROOT / 'data/state/prepared-views'
SNAPSHOT_FIELDS = ('kind', 'statement', 'conditions', 'stance', 'uncertainty', 'reason', 'actor', 'actor_role', 'evidence',
                   'adoption', 'changes', 'valid_at', 'invalid_at', 'current')  # what an entry's content_digest pins

PROJECT_SCOPE = ('record: an endpoint is a view project, the record\'s own project_names carries a view project name or accepted alias, or its own fact matches '
                 'record_fact_pattern. subject_only: reached only because its subject (target end) has a current PART_OF '
                 'edge to one of the view\'s projects; kept, counted and listed apart, never dropped.')
EXPAND_RULE = (owner.schema_text('project -> child projects (PART_OF) -> member subjects (PART_OF) -> current records whose SUBJECT (target end) is that member, never records the member authored; '
               'plus current records with a view-project endpoint or matching project_names, and those whose fact matches record_fact_pattern; plus wary-artifact documents ARTIFACT_IN the '
               'records\' episodes'))
TOPICS: dict[str, dict] = {}


def _slug(topic: str) -> str:
    return re.sub(r'[^a-z0-9_-]+', '-', topic.strip().lower()).strip('-') or 'topic'


def _same_scope(doc: dict, database: str, group: str) -> bool:
    return (doc.get('database') == database and doc.get('group_id') == group
            and doc.get('target_id') == _target_id(database))


def _target_id(database: str) -> str:
    return owner.neo4j_target_id(dict(owner.neo4j_settings(), database=database))


def topic_spec(topic: str, group: str = G, database: str | None = None) -> dict:
    """Resolve a topic specification dynamically from an explicit TOPICS override, an optional local overlay file under
    `data/state/prepared-views/<slug>.entries.json`, or a graph-native lexical pattern for the requested project/topic."""
    if not isinstance(topic, str) or not topic.strip():
        raise ValueError('Topic must be a non-empty project or topic name.')
    key = topic.strip()
    if key in TOPICS:
        return TOPICS[key]
    slug = _slug(key)
    entries_path = VIEWS_DIR / f'{slug}.entries.json'
    has_overlay = False
    if entries_path.is_file():
        try:
            doc = json.loads(entries_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            doc = {}
        has_overlay = isinstance(doc, dict) and _same_scope(doc, database or _db(), group)
        if has_overlay and isinstance(doc.get('spec'), dict):
            spec = dict(doc['spec'])
            spec['entries'] = entries_path
            return spec
    tokens = [re.escape(part) for part in key.split() if part]
    phrase = r'\s+'.join(tokens)
    word_pat = rf'(?i)\b{phrase}\b' if re.match(r'^\w', key) and re.search(r'\w$', key) else rf'(?i){phrase}'
    return dict(
        id_prefix=f'{slug}-view',
        seed_pattern=rf'(?i).*{phrase}.*',
        fact_pattern=rf'(?i).*{word_pat[4:]}.*',
        entries=entries_path if has_overlay else None,
        fallback_topic_nodes=True,
        policy=dict(
            version='v8-dynamic-graph-topic-scope',
            project_name_pattern=rf'(?i){phrase}',
            record_fact_pattern=word_pat,
            expand=EXPAND_RULE,
            project_scope=PROJECT_SCOPE,
            current_only=True,
        ),
    )

CURRENT = owner.schema_text(
    "{v}.wary_committed=true AND coalesce({v}.wary_current, true) AND {v}.invalid_at IS NULL AND "
    + supersession.suspended_by_exclusion_cypher("{v}")
)
EPISODES = ("OPTIONAL MATCH (e:Episodic {group_id:$g}) WHERE e.uuid IN r.episodes AND " + published_episode('e', '$g') + owner.schema_text(" "
            "WITH r, a, b, collect(DISTINCT {uuid:e.uuid, conversation:e.wary_conversation_id, title:e.wary_conversation_title, "
            "valid_at:toString(e.valid_at)}) AS eps "))


def sha(x) -> str:
    return hashlib.sha256(json.dumps(x, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()


def _native(t):
    return t.to_native() if t is not None and hasattr(t, 'to_native') else t


def _qualified(row: dict) -> dict:
    """The canonical reading of one record edge row (props, kind, fact, edge uuid)."""
    props = {k: v for k, v in row['props'].items() if not k.endswith('embedding')}
    edge = SimpleNamespace(attributes=props, name=row['kind'], fact=row['fact'], uuid=row['edge'],
                           valid_at=_native(props.get('valid_at')), invalid_at=_native(props.get('invalid_at')))
    return selection_representation.qualified_record(records.claim(edge))


def _chats(eps: list[dict]) -> list[dict]:
    """Conversations a record cites, by title and first episode date."""
    by = {}
    for e in eps:
        if e.get('conversation'):
            c = by.setdefault(e['conversation'], dict(id=e['conversation'], title=e.get('title'), date=e.get('valid_at')))
            if e.get('valid_at') and (not c['date'] or e['valid_at'] < c['date']):
                c['date'] = e['valid_at']
    return sorted(by.values(), key=lambda c: c['id'])


def _db() -> str:
    return owner.neo4j_settings()['database']


def _source_chats(driver, rows: list[dict], group: str, database: str) -> None:
    """Records with no conversation on their episodes (link and reaction records: their side episodes carry none) get
    their source conversation from wary_source_ref, whose conversation id is wary-conversation:sha256(ref)[:16]
    (wary.graph.projector). Adds eps entries marked via_source; changes nothing a revision covers."""
    need = {}
    for r in rows:
        if not any(e.get('conversation') for e in r['eps']):
            ref = r['props'].get(owner.prop('source_ref')) or r['props'].get(owner.prop('world_source'))
            if ref:
                need[r['edge']] = owner.schema_text('wary-conversation:') + hashlib.sha256(ref.encode('utf-8')).hexdigest()[:16]
    if not need:
        return
    found = {x['id']: x for x in (r.data() for r in driver.execute_query(
        owner.schema_text("MATCH (e:Episodic {group_id:$g}) WHERE e.wary_conversation_id IN $ids AND e.wary_conversation_title IS NOT NULL AND ") + published_episode('e', '$g') + owner.schema_text(" "
        "RETURN e.wary_conversation_id AS id, head(collect(e.wary_conversation_title)) AS title, min(toString(e.valid_at)) AS valid_at"),
        {'g': group, 'ids': sorted(set(need.values()))}, database_=database).records)}
    for r in rows:
        c = found.get(need.get(r['edge']))
        if c:
            r['eps'] = r['eps'] + [dict(uuid=None, conversation=c['id'], title=c['title'], valid_at=c['valid_at'], via_source=True)]


_LUCENE_STOP_WORDS = frozenset({
    'a', 'an', 'and', 'are', 'as', 'at', 'be', 'but', 'by', 'for', 'if', 'in', 'into', 'is', 'it',
    'no', 'not', 'of', 'on', 'or', 'such', 'that', 'the', 'their', 'then', 'there', 'these', 'they',
    'this', 'to', 'was', 'will', 'with',
})
_SIMPLE_PHRASE_RE = re.compile(r'^\\b([A-Za-z0-9]+(?:\\s\+[A-Za-z0-9]+)*)\\b$')
_BRANCH_EXACT_RE = re.compile(r'^\\b([A-Za-z0-9]{2,})\\b$')
_BRANCH_PLURAL_RE = re.compile(r'^\\b([A-Za-z0-9]{2,})s\?\\b$')
_BRANCH_PREFIX_RE = re.compile(r'^\\b([A-Za-z0-9]{2,})$')


def _fact_fulltext_query(fact_pattern: str, group: str) -> str | None:
    """Build a sound (zero-false-negative) Lucene prefilter for `edge_name_and_fact`, or None when exact scan is required.

    Returns '' when `fact_pattern` is provably unsatisfiable (e.g., '(?!)').
    """
    if not fact_pattern or fact_pattern == '(?!)':
        return ''
    escaped_group = group.replace('\\', '\\\\').replace('"', '\\"')
    body = fact_pattern
    if body.startswith('(?i)'):
        body = body[4:]
    if body.startswith('.*'):
        body = body[2:]
    if body.endswith('.*'):
        body = body[:-2]
    phrase = _SIMPLE_PHRASE_RE.fullmatch(body)
    if phrase:
        tokens = [t.lower() for t in re.split(r'\\s\+', phrase.group(1))
                  if len(t) >= 2 and t.lower() not in _LUCENE_STOP_WORDS]
        if tokens:
            return f'group_id:"{escaped_group}" AND (' + ' AND '.join(f'fact:{t}' for t in tokens) + ')'
        return None
    if body.startswith('(') and body.endswith(')') and '(' not in body[1:-1] and ')' not in body[1:-1]:
        clauses = []
        for branch in body[1:-1].split('|'):
            m_exact = _BRANCH_EXACT_RE.fullmatch(branch)
            if m_exact:
                w = m_exact.group(1).lower()
                if w in _LUCENE_STOP_WORDS:
                    return None
                clauses.append(f'fact:{w}')
                continue
            m_plural = _BRANCH_PLURAL_RE.fullmatch(branch)
            if m_plural:
                w = m_plural.group(1).lower()
                if w in _LUCENE_STOP_WORDS:
                    return None
                clauses.append(f'(fact:{w} OR fact:{w}s)')
                continue
            m_prefix = _BRANCH_PREFIX_RE.fullmatch(branch)
            if m_prefix:
                w = m_prefix.group(1).lower()
                clauses.append(f'fact:{w}*')
                continue
            return None
        if clauses:
            return f'group_id:"{escaped_group}" AND (' + ' OR '.join(clauses) + ')'
    return None


def build(driver, topic: str, group: str = G, database: str | None = None) -> dict:
    """The topic's view over the graph as it is now: discovery, records in canonical form, artifacts and the revision."""
    db = database or _db()
    spec = topic_spec(topic, group, db)
    queries = {}

    def run(name, cypher, **p):
        queries[name] = cypher
        return [r.data() for r in driver.execute_query(cypher, {'g': group, **p}, database_=db).records]

    from wary.recall import project_scope
    use_indexed = node_reads.supports_catalog(driver)
    seeds = None
    if use_indexed:
        try:
            seed_re = re.compile(spec['seed_pattern'])
        except re.error:
            seed_re = None
        if seed_re is not None:
            catalog = node_reads.sync_catalog_for_group(driver, group, database=db, cache_key=_target_id(db))
            seeds = catalog.matching_projects(seed_re, label='Project')
            if not seeds and spec.get('fallback_topic_nodes'):
                seeds = catalog.matching_projects(seed_re, label='Topic')
    if seeds is None:
        seeds = run('seed_projects', owner.schema_text("MATCH (n:Project {group_id:$g}) WHERE (n.name =~ $pat OR any(a IN coalesce(n.wary_aliases, []) WHERE a =~ $pat)) AND ") + published_node('n', '$g') + owner.schema_text(" "
                    "RETURN n.uuid AS uuid, n.name AS name, coalesce(n.wary_aliases, []) AS aliases"),
                    pat=spec['seed_pattern'])
        if not seeds and spec.get('fallback_topic_nodes'):
            seeds = run('seed_topics', owner.schema_text("MATCH (n:Topic {group_id:$g}) WHERE (n.name =~ $pat OR any(a IN coalesce(n.wary_aliases, []) WHERE a =~ $pat)) AND ") + published_node('n', '$g') + owner.schema_text(" "
                        "RETURN n.uuid AS uuid, n.name AS name, coalesce(n.wary_aliases, []) AS aliases"),
                        pat=spec['seed_pattern'])
    seed_ids = [s['uuid'] for s in seeds]
    children = run('child_projects', "MATCH (c:Entity {group_id:$g})-[m:RELATES_TO {group_id:$g, name:'PART_OF'}]->(p:Entity {group_id:$g}) "
                   "WHERE (c:Project OR c:Topic) AND p.uuid IN $ids AND " + CURRENT.format(v='m') + owner.schema_text(" RETURN c.uuid AS uuid, c.name AS name, "
                   "coalesce(c.wary_aliases, []) AS aliases, p.name AS parent"), ids=seed_ids) if seed_ids else []
    parents = run('parent_projects', "MATCH (p:Entity {group_id:$g})-[m:RELATES_TO {group_id:$g, name:'PART_OF'}]->(x:Entity {group_id:$g}) "
                  "WHERE p.uuid IN $ids AND (x:Project OR x:Topic) AND " + CURRENT.format(v='m') + " RETURN p.name AS project, x.name AS parent", ids=seed_ids) if seed_ids else []
    scope = project_scope.context(seeds + children)
    project_ids = scope['ids']
    view_projects = set(scope['names'])
    via_project = run('records_via_projects',
                      "MATCH (s:Entity {group_id:$g})-[m:RELATES_TO {group_id:$g, name:'PART_OF'}]->(p:Entity {group_id:$g}) WHERE p.uuid IN $ids AND " + CURRENT.format(v='m') + owner.schema_text(" "
                      "MATCH (:Entity {group_id:$g})-[r:RELATES_TO {group_id:$g}]->(s) WHERE r.name <> 'PART_OF' AND r.wary_record_id IS NOT NULL "
                      "AND ") + CURRENT.format(v='r') + " RETURN DISTINCT r.uuid AS edge, p.name AS project, s.name AS subject", ids=project_ids) if project_ids else []
    ft_query = _fact_fulltext_query(spec.get('fact_pattern') or '', group)
    if ft_query == '':
        via_text = []
    elif ft_query and use_indexed:
        try:
            via_text = run('records_via_fact_pattern',
                           owner.schema_text('CALL db.index.fulltext.queryRelationships("edge_name_and_fact", $ft) YIELD relationship AS r '
                           'WHERE r.group_id = $g AND startNode(r).group_id = $g AND endNode(r).group_id = $g '
                           "AND r.name <> 'PART_OF' AND r.wary_record_id IS NOT NULL AND ") + CURRENT.format(v='r') + ' '
                           'AND r.fact =~ $pat RETURN DISTINCT r.uuid AS edge',
                           ft=ft_query, pat=spec['fact_pattern'])
        except Exception:
            via_text = run('records_via_fact_pattern',
                           owner.schema_text("MATCH ({group_id:$g})-[r:RELATES_TO {group_id:$g}]->({group_id:$g}) WHERE r.name <> 'PART_OF' AND r.wary_record_id IS NOT NULL "
                           "AND ") + CURRENT.format(v='r') + " AND r.fact =~ $pat RETURN r.uuid AS edge", pat=spec['fact_pattern'])
    else:
        via_text = run('records_via_fact_pattern',
                       owner.schema_text("MATCH ({group_id:$g})-[r:RELATES_TO {group_id:$g}]->({group_id:$g}) WHERE r.name <> 'PART_OF' AND r.wary_record_id IS NOT NULL "
                       "AND ") + CURRENT.format(v='r') + " AND r.fact =~ $pat RETURN r.uuid AS edge", pat=spec['fact_pattern'])
    if not project_ids and not view_projects:
        via_record_scope = []
    elif use_indexed:
        scope_edges: dict[str, dict] = {}
        if project_ids:
            for row in run('records_via_record_scope_endpoints',
                           owner.schema_text("UNWIND $ids AS pid MATCH (p:Entity {group_id:$g, uuid:pid})-[r:RELATES_TO {group_id:$g}]-(:Entity {group_id:$g}) "
                           "WHERE r.name <> 'PART_OF' AND r.wary_record_id IS NOT NULL AND ") + CURRENT.format(v='r') + " "
                           "RETURN DISTINCT r.uuid AS edge", ids=project_ids):
                scope_edges[row['edge']] = row
        if view_projects:
            for row in run('records_via_record_scope_annotations',
                           owner.schema_text("MATCH (a:Entity {group_id:$g})-[r:RELATES_TO {group_id:$g}]->(b:Entity {group_id:$g}) "
                           "WHERE r.name <> 'PART_OF' AND r.wary_record_id IS NOT NULL AND ") + CURRENT.format(v='r') + " "
                           "AND r.project_names IS NOT NULL AND any(n IN r.project_names WHERE n IN $names) "
                           "RETURN DISTINCT r.uuid AS edge", names=sorted(view_projects)):
                scope_edges[row['edge']] = row
        via_record_scope = list(scope_edges.values())
    else:
        via_record_scope = run('records_via_record_scope',
                               owner.schema_text("MATCH (a:Entity {group_id:$g})-[r:RELATES_TO {group_id:$g}]->(b:Entity {group_id:$g}) "
                               "WHERE r.name <> 'PART_OF' AND r.wary_record_id IS NOT NULL AND ") + CURRENT.format(v='r') + " "
                               "AND " + project_scope.owned_expression() + " "
                               "RETURN DISTINCT r.uuid AS edge", ids=project_ids, names=sorted(view_projects))
    found = {}
    for row in via_project:
        f = found.setdefault(row['edge'], dict(projects=set(), subjects=set(), routes=set()))
        f['projects'].add(row['project'])
        f['subjects'].add(row['subject'])
        f['routes'].add('project')
    for row in via_text:
        found.setdefault(row['edge'], dict(projects=set(), subjects=set(), routes=set()))['routes'].add('fact_pattern')
    for row in via_record_scope:
        found.setdefault(row['edge'], dict(projects=set(), subjects=set(), routes=set()))['routes'].add('record_scope')
    details = run('record_details', "MATCH (a {group_id:$g})-[r:RELATES_TO {group_id:$g}]->(b {group_id:$g}) WHERE r.uuid IN $ids AND " + published_edge('r','$g') + " " + EPISODES +
                  "RETURN r.uuid AS edge, r.name AS kind, r.fact AS fact, r{.*, fact_embedding: null} AS props, a.name AS subject_a, b.name AS subject_b, eps",
                  ids=sorted(found)) if found else []
    deps_part_of = run('dependency_part_of_edges',
                       "MATCH (x:Entity {group_id:$g})-[p:RELATES_TO {group_id:$g, name:'PART_OF'}]->(y:Project {group_id:$g}) WHERE y.uuid IN $ids AND " + published_edge('p', '$g') + owner.schema_text(" "
                       "RETURN p.uuid AS uuid, x.uuid AS source, y.uuid AS target, p.wary_record_id AS record, "
                       "coalesce(p.wary_current, true) AS current, toString(p.invalid_at) AS invalid_at "
                       "UNION "
                       "MATCH (x:Entity {group_id:$g})-[p:RELATES_TO {group_id:$g, name:'PART_OF'}]->(y:Project {group_id:$g}) WHERE x.uuid IN $ids AND ") + published_edge('p', '$g') + owner.schema_text(" "
                       "RETURN p.uuid AS uuid, x.uuid AS source, y.uuid AS target, p.wary_record_id AS record, "
                       "coalesce(p.wary_current, true) AS current, toString(p.invalid_at) AS invalid_at"), ids=project_ids) if project_ids else []
    artifact_eps = sorted({ep['uuid'] for r in details for ep in r['eps'] if ep['uuid']})
    artifacts = run('artifacts_on_record_episodes',
                    owner.schema_text("MATCH (w:Artifact {group_id:$g, wary_contract:'wary-artifact'})-[:ARTIFACT_IN {group_id:$g}]->(e:Episodic {group_id:$g}) "
                    "WHERE e.uuid IN $eps AND ") + published_episode('e', '$g') + " AND " + published_node('w', '$g') + owner.schema_text(" "
                    "OPTIONAL MATCH (pa:ArtifactPassage {group_id:$g})-[:PASSAGE_OF {group_id:$g}]->(w), "
                    "(rev:Episodic {group_id:$g}) WHERE rev.uuid=pa.episode AND pa.work=w.uuid AND "
                    "pa.revision=rev.wary_revision AND ") + published_episode('rev', '$g') + owner.schema_text(" "
                    "WITH w, e, collect(DISTINCT [pa.uuid, pa.episode]) AS passages, "
                    "[k IN keys(w) WHERE NOT k ENDS WITH 'embedding' | [k, toString(w[k])]] AS node_props "
                    "RETURN DISTINCT w.wary_document_id AS document, w.name AS name, w.wary_artifact_kind AS kind, "
                    "e.wary_conversation_id AS conversation, passages, node_props"),
                    eps=artifact_eps) if artifact_eps else []

    conversations = {r['edge']: sorted({(e['conversation'], e['title']) for e in r['eps'] if e['conversation']}) for r in details}
    _source_chats(driver, details, group, db)  # chats only; 'conversations' keeps the episode-cited set the specimen had
    entries = []
    for r in details:
        qual = _qualified(r)
        if supersession.is_actively_superseded(qual.get('relations')):
            continue
        f = found[r['edge']]
        convs = conversations[r['edge']]
        own = sorted(set(r['props'].get('project_names') or []) & view_projects)
        entries.append(dict(qual, subjects=sorted({r['subject_a'], r['subject_b']}), projects=sorted(f['projects']),
                            routes=sorted(f['routes']), conversations=[dict(id=c, title=t) for c, t in convs],
                            chats=_chats(r['eps']), episodes=sorted(e['uuid'] for e in r['eps'] if e['uuid']),
                            scope='record' if own or 'fact_pattern' in f['routes'] or 'record_scope' in f['routes'] else 'subject_only', record_projects=own))
    entries.sort(key=lambda e: ((e['conversations'][0]['id'] if e['conversations'] else ''), e['valid_at'] or '', e['logical'] or e['uuid']))
    policy = spec['policy']
    dependencies = dict(
        records=sorted((e['uuid'], e['logical'] or '', (e.get('extraction') or {}).get('revision') or '', e['record'] or '',
                        str(e.get('current')), e.get('invalid_at') or '', e['scope'], tuple(e['record_projects']),
                        sha(e['relations']) if e.get('relations') else '') for e in entries),
        part_of=sorted((p['uuid'], p['source'], p['target'], p['record'] or '', str(p['current']), p['invalid_at'] or '') for p in deps_part_of),
        projects=sorted(project_ids),
        project_names_and_aliases=sorted(view_projects),
        artifacts=sorted((a['document'], sha(sorted(map(tuple, a['node_props']))), sha(sorted(map(tuple, a['passages'])))) for a in artifacts),
        policy=sha(policy), expand=False)
    return dict(
        topic=topic, database=db, group_id=group, target_id=_target_id(db),
        view_id=f"{spec['id_prefix']}:{sha(policy)[:16]}", revision=sha(dependencies)[:16],
        revision_covers=("record edge uuid, logical id, extraction revision, record id, current flag, invalid_at, project scope and "
                         "the view projects its own project_names carries; PART_OF edges into "
                         "or out of the seed/child projects (uuid, endpoints, record, current, invalid_at); the project set and accepted names/aliases; each "
                         "artifact document's non-embedding properties and its passages; the discovery policy. "
                         "Not covered: episode content and native source text, entity names, the curated overlay (reported separately)."),
        policy=policy, queries=queries,
        discovery=dict(seed_projects=sorted(s['name'] for s in seeds), child_projects=sorted((c['name'], c['parent']) for c in children),
                       project_names_and_aliases=sorted(view_projects),
                       seed_parents=sorted((p['project'], p['parent']) for p in parents),
                       records_via_project=len({r['edge'] for r in via_project}), records_via_fact=len(via_text), records_total=len(entries),
                       records_record_scope=sum(e['scope'] == 'record' for e in entries),
                       records_subject_only=sum(e['scope'] == 'subject_only' for e in entries)),
        entries=entries, artifacts=sorted(artifacts, key=lambda a: (a['conversation'] or '', a['document'])),
        unresolved=['Discovery is lexical on project names/accepted aliases and record facts; records about the topic that never use these words '
                    'are missed unless a matched project holds them. Curated entries pin such records directly.',
                    'Record-level annotation scope matches exact stored project names/accepted aliases; overlapping names on different UUIDs remain ambiguous.'])


def content_digest(rec: dict) -> str:
    payload = {k: rec.get(k) for k in SNAPSHOT_FIELDS}
    if rec.get('relations'):
        payload['relations'] = rec['relations']
    return sha(payload)


def overlay(driver, view: dict, doc: dict, group: str = G, database: str | None = None) -> dict:
    """Curated entries over the live graph. Each pin is looked up by logical id among CURRENT record edges:
    current = same content digest; revised = a current edge exists but its content changed; gone = no current edge."""
    db = database or _db()
    if not _same_scope(doc, db, group) or not _same_scope(view, db, group):
        raise ValueError('The overlay and its view must both belong to the active database and group on this Neo4j target.')
    pins = sorted({r['logical'] for r in doc['correspondence']})
    rows = [r.data() for r in driver.execute_query(
        owner.schema_text("MATCH (a {group_id:$g})-[r:RELATES_TO {group_id:$g}]->(b {group_id:$g}) WHERE r.wary_logical_id IN $ids AND ") + CURRENT.format(v='r') + " AND " + published_edge('r','$g') + " " + EPISODES +
        "RETURN r.uuid AS edge, r.name AS kind, r.fact AS fact, r{.*, fact_embedding: null} AS props, eps", {'g': group, 'ids': pins}, database_=db).records]
    _source_chats(driver, rows, group, db)
    live = {}
    for row in rows:
        rec = _qualified(row)
        if supersession.is_actively_superseded(rec.get('relations')):
            continue
        live.setdefault(rec['logical'], []).append((rec, _chats(row['eps'])))
    in_view = {e['logical'] for e in view['entries'] if e.get('logical')}
    scope_of = {e['logical']: e['scope'] for e in view['entries'] if e.get('logical')}
    attached_in_view = set()
    out = []
    revised, gone = set(), set()
    for ent in doc['entries']:
        atts = []
        requested = [c for c in doc['correspondence'] if c['entry'] == ent['entry']]
        for c in requested:
            now = live.get(c['logical'], [])
            match = next(((r, ch) for r, ch in now if content_digest(r) == c['content_digest']), None)
            if match is None:
                (revised if now else gone).add(c['logical'])
                continue
            rec, chats = match
            atts.append(dict(role=c['role'], basis=c['basis'], status='current', kind=rec['kind'],
                             statement=rec['statement'], pinned_statement=None,
                             chats=[dict(title=x['title'], date=(x['date'] or '')[:10], id=x['id']) for x in chats],
                             in_discovery=c['logical'] in in_view, scope=scope_of.get(c['logical']), logical=c['logical']))
        if atts and len(atts) == len(requested):
            attached_in_view.update(a['logical'] for a in atts if a['in_discovery'])
            out.append(dict({k: v for k, v in ent.items() if v is not None}, attachments=atts))
    return dict(entries=out, attached_in_view=attached_in_view, curator=doc.get('curator'),
                related_not_entries=doc.get('related_not_entries', []) if out else [],
                pins=len(pins), pins_current=sum(1 for e in out for a in e['attachments'] if a['status'] == 'current'),
                pins_revised=sorted(revised), pins_gone=sorted(gone))


def answer(driver, topic: str, offset: int = 0, limit: int = 10, per_conversation: int = 3,
           conversation: str | None = None, group: str = G, database: str | None = None) -> dict:
    """The tool's answer: curated entries first, then every discovered record no entry holds, by conversation
    (paged over conversations, at most per_conversation statements each; conversation=<title or id> lists all of one),
    then the revision and policy. The same offset pages the record and subject-only conversation lists independently;
    each list reports its own next_offset. References are chat titles and dates; ids last."""
    started = time.perf_counter()
    db = database or _db()
    view = build(driver, topic, group, db)
    spec = topic_spec(topic, group, db)
    path = spec.get('entries')
    doc = json.loads(Path(path).read_text(encoding='utf-8')) if path and Path(path).exists() else None
    ov = overlay(driver, view, doc, group, db) if doc and _same_scope(doc, db, group) else None
    held = ov['attached_in_view'] if ov else set()

    def grouped(scope):
        by_conv = {}
        for e in view['entries']:
            if e.get('logical') in held or e['scope'] != scope:
                continue
            for c in (e['chats'] or [dict(id='', title='(no conversation)', date='')]):
                g = by_conv.setdefault(c['id'], dict(id=c['id'], title=c['title'], date=(c['date'] or '')[:10], records=[]))
                rec_out = dict(kind=e['kind'], statement=e['statement'], projects=e['projects'], routes=e['routes'],
                               scope=e['scope'], logical=e['logical'])
                if e.get('relations'):
                    rec_out['relations'] = e['relations']
                g['records'].append(rec_out)
                break  # a record is listed once, under the first conversation it cites
        return sorted(by_conv.values(), key=lambda g: (-len(g['records']), g['date'], g['title'] or '', g['id']))

    def paged(convs, start):
        if conversation:
            return [dict(g, total=len(g['records'])) for g in convs if conversation in (g['id'], g['title'])]
        return [dict(g, total=len(g['records']), records=g['records'][:per_conversation]) for g in convs[start:start + limit]]

    convs, apart = grouped('record'), grouped('subject_only')
    page = paged(convs, offset)
    apart_page = paged(apart, offset)
    conversation_note = None
    if conversation and not page and not apart_page:
        conversation_note = (
            f"No records matched topic={topic!r} within conversation={conversation!r}. "
            "prepared_view scopes by Project/Topic name or claim wording first and filters conversation= "
            "only inside those matches; pass a Project/Topic or keyword as topic, or use search_episodes "
            "and get_source_windows to inspect a specific chat."
        )
    return dict(
        topic=topic, view_id=view['view_id'], revision=view['revision'],
        how_to_read=('entries: curated inventory (proposed, not reviewed); each attachment says whether its record is still current. '
                     'unattached: every other record that is the view\'s by its own content (its project_names names a view project '
                     'or its fact matches the topic), by conversation, most records first. '
                     'subject_only: records reached only because their subject is placed in a view project; the record itself does '
                     'not name the project, so it may belong to another project that shares the subject. Listed apart, not dropped. '
                     'offset pages each list independently; follow that list\'s next_offset, or use conversation to read all its records. '
                     'A record about the topic that uses none of the policy words and sits in no matched project is not here.'),
        **(dict(conversation_note=conversation_note) if conversation_note else {}),
        entries=ov['entries'] if ov else [],
        overlay=dict(curator=ov['curator'], pinned_records=ov['pins'], attachments_current=ov['pins_current'],
                     attachments_total=sum(len(e['attachments']) for e in ov['entries']), revised=ov['pins_revised'], gone=ov['pins_gone'],
                     related_not_entries=ov['related_not_entries']) if ov else None,
        unattached=dict(conversations=len(convs), records=sum(len(g['records']) for g in convs), offset=offset,
                        next_offset=None if conversation or offset + limit >= len(convs) else offset + limit,
                        per_conversation=None if conversation else per_conversation, page=page),
        subject_only=dict(records=sum(len(g['records']) for g in apart), conversations=len(apart),
                          held_by_entries=sum(1 for e in view['entries'] if e['scope'] == 'subject_only' and e.get('logical') in held),
                          offset=offset, next_offset=None if conversation or offset + limit >= len(apart) else offset + limit,
                          shown_conversations=len(apart_page),
                          per_conversation=None if conversation else per_conversation, page=apart_page),
        discovery=view['discovery'], unresolved=view['unresolved'], policy=view['policy'],
        revision_covers=view['revision_covers'], build_seconds=round(time.perf_counter() - started, 3))


def _driver():
    from neo4j import GraphDatabase
    cfg = owner.neo4j_settings()
    return GraphDatabase.driver(cfg['uri'], auth=(cfg['user'], cfg['password']),
                                notifications_min_severity='OFF')


if __name__ == '__main__':
    import argparse
    if hasattr(sys.stdout, 'reconfigure') and (getattr(sys.stdout, 'encoding', '') or '').lower().replace('_', '').replace('-', '') != 'utf8':
        sys.stdout.reconfigure(encoding='utf-8', errors=getattr(sys.stdout, 'errors', None))
    ap = argparse.ArgumentParser()
    ap.add_argument('topic', help='project or topic name to build a prepared view for')
    ap.add_argument('--offset', type=int, default=0)
    ap.add_argument('--limit', type=int, default=10)
    ap.add_argument('--per-conversation', type=int, default=3)
    ap.add_argument('--conversation')
    a = ap.parse_args()
    with _driver() as d:
        print(json.dumps(answer(d, a.topic, a.offset, a.limit, a.per_conversation, a.conversation), indent=1, ensure_ascii=False, default=str))
