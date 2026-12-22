"""Read-only, group-scoped inspection of the records-mode graph; no LLM calls.

Run with the pinned runtime Python. Reports are evidence slices, not an adjudicator
or a complete project summary. Source bodies require a separate exact episode read.
The views read what the writers produce today: record kinds as edge names, relations
and changes in the wary_relations and wary_changes JSON properties, aliases in wary_aliases,
project membership in PART_OF edges, provenance in each edge's `episodes` list.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner
from wary.recall import project_scope, supersession

REPO = owner.ROOT
# Record kinds as the writers produce them today (records.KINDS, plus optional extension contracts).
GOVERNING = ["DECISION", "REQUIREMENT", "CORRECTION", "PREFERENCE", "PRINCIPLE", "INTERPRETATION", "COMMITMENT"]
STATUS_KINDS = ["STATUS", "QUESTION", "OPTION", "PROPOSAL", "HYPOTHESIS", "RESONANCE", "REACTION"]
LIMITATIONS = [
    "Missing extraction is not evidence that a source contains no relevant fact.",
    "Graph connectivity and counts describe coverage, not importance or authority.",
    "Native invalidation is not proof of explicit supersession; inspect source episodes.",
    "Requirements accumulate unless an evidenced scoped change explicitly replaces them.",
    "Attribution fields are model extractions; audit them against the retained source.",
    owner.schema_text("Bounded rows and name-based focus can omit relevant facts; inspect truncation and aliases (wary_aliases)."),
    "Source counts describe retained episodes, not completeness against all approved raw sources.",
    "Pages across calls are not an atomic snapshot; concurrent changes can shift offsets.",
    owner.schema_text("Relations and changes are read from the wary_relations and wary_changes JSON properties by text match, not parsed; a relation exists only once reviewed and applied."),
    "Project dossiers reach facts with a Project/Topic endpoint, a matching record project_names annotation, or an endpoint with a current PART_OF edge to it (a model's assignment, not a fact of the source); scope_gaps does not establish project membership.",
    "Dossier slices hold the project's own facts: an endpoint is the project, or the fact's own project_names annotation names it. A fact reached only because an endpoint is a member (a shared subject such as one tool used by many projects) is in dossier_subject_only, counted in dossier_scope_counts, never dropped. project_names is matched by project name.",
    owner.schema_text("Provenance applies each contract's own rule: record, philosophy, world, project-context and email (SENT, TO, CC, QUOTES) edges must cite an existing episode in `episodes`; PART_OF, SERVES and IN_THREAD carry none by design; REFERENCE cites only a fetched article's episode and REACTION none (their evidence is in wary_evidence, not checked here). Any cited episode must exist."),
    "Every message of a loaded source is an episode; an uncited one is coverage, not damage. A source is an orphan when none of its episodes is cited by an edge's `episodes` list or mentions an entity; its `finding` comes from the group's projection ledger: no_records_extracted (committed, no edges: nothing to record), committed_records_missing or not_committed (damage).",
    "A duplicate episode is one message (source, message ids, body hash) stored more than once; the parts of a split long message differ in body and are not duplicates.",
]

# Every query constrains both fact endpoints and the edge itself to the selected group.
from wary.recall.node_reads import published_node, published_episode, published_edge

FACTS = """
MATCH (a:Entity {group_id: $group})-[r:RELATES_TO {group_id: $group}]->(b:Entity {group_id: $group})
WHERE """ + published_edge('r') + owner.schema_text(""" AND ($focus = '' OR toLower(a.name) CONTAINS $focus OR toLower(b.name) CONTAINS $focus
       OR any(alias IN coalesce(a.wary_aliases, []) + coalesce(b.wary_aliases, []) WHERE toLower(alias) CONTAINS $focus)
       OR toLower(r.fact) CONTAINS $focus)
""")
# Enumerate from the matching projects, not every fact followed by two correlated membership lookups.
# Record annotations are an independent route: they must not require a PART_OF edge.
# Audit retains historical facts and marks their temporal state below; current membership is navigation only.
DOSSIER_PROJECTS = """
MATCH (p:Entity {group_id: $group})
WHERE (p:Project OR p:Topic) AND """ + published_node('p') + owner.schema_text(""" AND
      (toLower(p.name) CONTAINS $focus OR any(alias IN coalesce(p.wary_aliases, []) WHERE toLower(alias) CONTAINS $focus))
WITH collect(p) AS projects
WITH projects, """) + project_scope.tokens_expression() + """ AS project_names_in_focus
"""
DOSSIER_DIRECT = """
    WITH projects, project_names_in_focus
    UNWIND projects AS p
    MATCH (p)-[r:RELATES_TO {group_id: $group}]-(other:Entity {group_id: $group})
    RETURN startNode(r) AS a, r, endNode(r) AS b
    UNION
    WITH projects, project_names_in_focus
    MATCH (a:Entity {group_id: $group})-[r:RELATES_TO {group_id: $group}]->(b:Entity {group_id: $group})
    WHERE any(n IN coalesce(r.project_names, []) WHERE n IN project_names_in_focus)
    RETURN a, r, b
"""
DOSSIER_MEMBERS = owner.schema_text("""
    UNION
    WITH projects, project_names_in_focus
    UNWIND projects AS p
    MATCH (member:Entity {group_id: $group})-[po:RELATES_TO {group_id: $group}]->(p)
    WHERE po.name = 'PART_OF' AND coalesce(po.wary_current, true) = true AND po.invalid_at IS NULL
    MATCH (member)-[r:RELATES_TO {group_id: $group}]-(other:Entity {group_id: $group})
    RETURN startNode(r) AS a, r, endNode(r) AS b
""")


def dossier_candidates(members=True):
    return (DOSSIER_PROJECTS + "CALL {\n" + DOSSIER_DIRECT + (DOSSIER_MEMBERS if members else "") +
            "}\nWITH DISTINCT projects, project_names_in_focus, a, r, b\nWHERE a.group_id = $group AND b.group_id = $group AND "
            + published_edge('r') + "\n")


DOSSIER_FACTS = dossier_candidates()
# Record-level project scope: a fact is the project's own when an endpoint IS
# the project or its own project_names annotation names the project. PART_OF keeps one
# supporting record per subject, and a shared subject is a member of every project that placed it, so membership alone
# reaches other projects' facts unless scoped explicitly.
RECORD_SCOPE = project_scope.owned_expression(ids='[p IN projects | p.uuid]', names='project_names_in_focus')
DOSSIER_RECORD = dossier_candidates(members=False) + "AND " + RECORD_SCOPE + "\n"
DOSSIER_SUBJECT_ONLY = DOSSIER_FACTS + "AND NOT " + RECORD_SCOPE + "\n"
FACT_ROW = """
RETURN a.uuid AS subject_uuid, a.name AS subject, labels(a) AS subject_labels,
       b.uuid AS target_uuid, b.name AS target, labels(b) AS target_labels,
       r {.*, fact_embedding: null} AS fact,
       CASE WHEN r.invalid_at IS NOT NULL AND r.invalid_at <= datetime($at) THEN 'invalidated_by_at'
            WHEN r.valid_at IS NOT NULL AND r.valid_at > datetime($at) THEN 'not_yet_valid_at'
            ELSE 'not_invalidated_at' END AS temporal_status
ORDER BY r.valid_at, r.created_at, r.uuid SKIP $offset LIMIT $take
"""
RECORD_ROW = FACT_ROW.replace("RETURN ", "RETURN 'record' AS project_scope, ", 1)
SUBJECT_ONLY_ROW = FACT_ROW.replace("RETURN ", "RETURN 'subject_only' AS project_scope, ", 1)
# wary_relations / wary_changes are json.dumps text (default separators in records.py: '"how": "replaces"',
# or compact separators in projector.py: '"how":"replaces"').
HAS_RELATION = owner.schema_text("r.wary_relations IS NOT NULL AND r.wary_relations <> '[]'")
HAS_CHANGES = owner.schema_text("r.wary_changes IS NOT NULL AND r.wary_changes <> '[]'")
TRANSITION = ("(r.invalid_at IS NOT NULL OR r.expired_at IS NOT NULL OR (" + HAS_RELATION + ") OR ("
              + HAS_CHANGES + ") OR r.name = 'CORRECTION')")
# Which edges must cite an episode in `episodes`, per contract (LIMITATIONS; see record contract docs).
PROVENANCE_RULE = owner.schema_text("""CASE WHEN r.wary_contract IN ['wary-project', 'wary-email-project'] THEN 'none_by_design'
            WHEN r.wary_contract = 'wary-email' AND r.name = 'IN_THREAD' THEN 'none_by_design'
            WHEN r.wary_contract = 'wary-link' THEN 'only_if_article_fetched'
            ELSE 'required' END""")
CURRENT_PART_OF = owner.schema_text("coalesce(po.wary_current, true) = true AND po.invalid_at IS NULL")
QUERIES = {
    "inventory": """
MATCH (n {group_id: $group})
UNWIND labels(n) AS label
RETURN label, count(*) AS nodes ORDER BY nodes DESC, label SKIP $offset LIMIT $take
""",
    "schema_coverage": owner.schema_text("""
MATCH (:Entity {group_id: $group})-[r:RELATES_TO {group_id: $group}]->(:Entity {group_id: $group})
WITH coalesce(r.wary_contract, '(none)') AS contract, r
UNWIND ['authored_by', 'wary_record_id', 'wary_logical_id', 'wary_evidence', 'wary_stance', 'wary_actor_role'] AS field
RETURN contract, field, count(*) AS facts,
       sum(CASE WHEN r[field] IS NOT NULL THEN 1 ELSE 0 END) AS populated,
       sum(CASE WHEN r[field] IS NULL THEN 1 ELSE 0 END) AS missing
ORDER BY contract, field SKIP $offset LIMIT $take
"""),
    "relations": owner.schema_text("""
MATCH (a:Entity {group_id: $group})-[r:RELATES_TO {group_id: $group}]->(b:Entity {group_id: $group})
RETURN coalesce(r.wary_contract, '(none)') AS contract, r.name AS relation, count(*) AS facts,
       sum(CASE WHEN r.invalid_at IS NOT NULL THEN 1 ELSE 0 END) AS invalidated,
       sum(CASE WHEN r.wary_relations CONTAINS '"how": "replaces"' OR r.wary_relations CONTAINS '"how":"replaces"' THEN 1 ELSE 0 END) AS replaces,
       sum(CASE WHEN r.wary_relations CONTAINS '"how": "refines"' OR r.wary_relations CONTAINS '"how":"refines"' THEN 1 ELSE 0 END) AS refines,
       sum(CASE WHEN r.wary_relations CONTAINS '"how": "suspends"' OR r.wary_relations CONTAINS '"how":"suspends"' THEN 1 ELSE 0 END) AS suspends,
       sum(CASE WHEN """) + HAS_CHANGES + """ THEN 1 ELSE 0 END) AS with_changes,
       sum(CASE WHEN size(coalesce(r.episodes, [])) = 0 THEN 1 ELSE 0 END) AS no_episodes
ORDER BY facts DESC, contract, relation SKIP $offset LIMIT $take
""",
    "projects": """
MATCH (n:Entity {group_id: $group})
WHERE (n:Project OR n:Topic)""" + owner.schema_text(""" AND ($focus = '' OR toLower(n.name) CONTAINS $focus
      OR any(alias IN coalesce(n.wary_aliases, []) WHERE toLower(alias) CONTAINS $focus))
WITH n ORDER BY n.name, n.uuid
WHERE """) + published_node('n') + owner.schema_text("""
WITH n SKIP $offset LIMIT $take
RETURN n.uuid AS uuid, n.name AS name, labels(n) AS labels, n.summary AS summary,
       coalesce(n.wary_aliases, []) AS aliases,
       n.wary_concept_correspondence AS correspondence,
       count { MATCH (n)<-[po:RELATES_TO {group_id: $group, name: 'PART_OF'}]-(:Entity {group_id: $group})
               WHERE """) + CURRENT_PART_OF + """ } AS part_of_members,
       count { MATCH (n)-[:RELATES_TO {group_id: $group}]-(:Entity {group_id: $group}) } AS fact_links,
       count { MATCH (n)<-[po:RELATES_TO {group_id: $group, name: 'PART_OF'}]-(:Entity {group_id: $group})
                     <-[r:RELATES_TO {group_id: $group}]-(:Entity {group_id: $group})
               WHERE """ + CURRENT_PART_OF + """ AND r.name IN $governing }
       + count { MATCH (n)<-[r:RELATES_TO {group_id: $group}]-(:Entity {group_id: $group})
                 WHERE r.name IN $governing } AS governing_fact_links
""",
    "governing": FACTS + "AND r.name IN $governing\n" + FACT_ROW,
    "user_governing": FACTS + "AND r.name IN $governing AND r.authored_by = 'user'\n" + FACT_ROW,
    "attribution": FACTS + owner.schema_text("AND (r.name IN $governing OR (r.authored_by IS NULL AND r.wary_contract STARTS WITH 'wary-record'))\n") + FACT_ROW,
    "timeline": FACTS + FACT_ROW,
    "transitions": FACTS + "AND " + TRANSITION + "\n" + FACT_ROW,
    "semantics": FACTS + "AND (" + HAS_RELATION + ")\n" + FACT_ROW,
    "status": FACTS + "AND r.name IN $status_kinds\n" + FACT_ROW,
    "scope_gaps": FACTS + owner.schema_text("""AND r.wary_contract STARTS WITH 'wary-record'
AND NOT (a:Project OR a:Topic OR b:Project OR b:Topic)
AND NOT EXISTS { MATCH (b)-[po:RELATES_TO {group_id: $group, name: 'PART_OF'}]->(:Entity {group_id: $group})
                 WHERE """) + CURRENT_PART_OF + """ }
""" + FACT_ROW,
    "dossier_entities": """
MATCH (p:Entity {group_id: $group})
WHERE (p:Project OR p:Topic)""" + owner.schema_text(""" AND
      (toLower(p.name) CONTAINS $focus OR any(alias IN coalesce(p.wary_aliases, []) WHERE toLower(alias) CONTAINS $focus))
WITH p ORDER BY p.name, p.uuid
WHERE """) + published_node('p') + owner.schema_text("""
WITH p SKIP $offset LIMIT $take
RETURN p.uuid AS uuid, p.name AS name, labels(p) AS labels, p.wary_aliases AS aliases, p.summary AS summary
"""),
    "dossier_facts": DOSSIER_RECORD + RECORD_ROW,
    "dossier_governing": DOSSIER_RECORD + "AND r.name IN $governing\n" + RECORD_ROW,
    "dossier_user_governing": DOSSIER_RECORD + "AND r.name IN $governing AND r.authored_by = 'user'\n" + RECORD_ROW,
    "dossier_transitions": DOSSIER_RECORD + "AND " + TRANSITION + "\n" + RECORD_ROW,
    # Reached only through an endpoint's membership: listed apart, every kind, so nothing the old dossier showed is lost.
    "dossier_subject_only": DOSSIER_SUBJECT_ONLY + SUBJECT_ONLY_ROW,
    "dossier_scope_counts": DOSSIER_FACTS + """WITH CASE WHEN """ + RECORD_SCOPE + """ THEN 'record' ELSE 'subject_only' END AS project_scope,
     r.name IN $governing AS governing
RETURN project_scope, count(*) AS facts, sum(CASE WHEN governing THEN 1 ELSE 0 END) AS governing_facts
ORDER BY project_scope SKIP $offset LIMIT $take
""",
    # Two findings, each against the edge's own contract: a required edge citing no episode, and any edge citing
    # an episode that is not in the group.
    "provenance": owner.schema_text("""
MATCH (a:Entity {group_id: $group})-[r:RELATES_TO {group_id: $group}]->(b:Entity {group_id: $group})
WHERE r.wary_committed = true
WITH a, b, r, """) + PROVENANCE_RULE + owner.schema_text(""" AS rule
UNWIND CASE WHEN size(coalesce(r.episodes, [])) = 0 THEN [null] ELSE r.episodes END AS episode_uuid
OPTIONAL MATCH (ep:Episodic {group_id: $group, uuid: episode_uuid})
WITH a, b, r, rule, episode_uuid, ep
WHERE (episode_uuid IS NULL AND rule = 'required') OR (episode_uuid IS NOT NULL AND ep IS NULL)
RETURN r.uuid AS fact_uuid, r.name AS relation, r.wary_contract AS contract, rule, a.name AS subject, b.name AS target,
       episode_uuid, CASE WHEN episode_uuid IS NULL THEN 'no_supporting_episode' ELSE 'unavailable_supporting_episode' END AS finding
ORDER BY fact_uuid, episode_uuid SKIP $offset LIMIT $take
"""),
    # Records mode loads every message of a source as an episode and cites only the ones its records rest on, so an
    # uncited message is coverage, not damage (uncited user turns may be audited separately). Counted here by
    # source kind and speaker; the damage checks are orphan_sources and duplicate_episodes (2026-11-04, first run on Neo4j).
    "uncited_episodes": owner.schema_text("""
MATCH ()-[r:RELATES_TO {group_id: $group}]->()
UNWIND coalesce(r.episodes, []) AS cited_uuid
WITH collect(DISTINCT cited_uuid) AS cited
MATCH (ep:Episodic {group_id: $group})
WITH ep, ep.uuid IN cited AS is_cited, EXISTS { MATCH (ep)-[:MENTIONS]->(:Entity {group_id: $group}) } AS mentions
RETURN coalesce(ep.wary_source_kind, '(none)') AS source_kind, coalesce(ep.wary_actor_role, '(none)') AS actor_role,
       count(*) AS episodes, sum(CASE WHEN is_cited OR mentions THEN 0 ELSE 1 END) AS uncited
ORDER BY source_kind, actor_role SKIP $offset LIMIT $take
"""),
    # A source none of whose episodes is cited or mentions an entity. annotate() reads the group's projection ledger to say
    # which: committed with no records (a short chat nothing was extracted from) or never committed (a load that stopped
    # before its records were written). Episodes without wary_source_ref are each their own source here.
    "orphan_sources": """
MATCH ()-[r:RELATES_TO {group_id: $group}]->()
UNWIND coalesce(r.episodes, []) AS cited_uuid
WITH collect(DISTINCT cited_uuid) AS cited
MATCH (ep:Episodic {group_id: $group})
WHERE """ + published_episode('ep') + owner.schema_text("""
WITH cited, coalesce(ep.wary_source_ref, ep.uuid) AS source, collect(ep) AS eps
WHERE none(e IN eps WHERE e.uuid IN cited OR EXISTS { MATCH (e)-[:MENTIONS]->(:Entity {group_id: $group}) })
RETURN source, size(eps) AS episodes, eps[0].source_description AS source_description,
       eps[0].wary_source_kind AS source_kind, eps[0].wary_conversation_title AS title,
       [e IN eps | e.wary_actor_role] AS actor_roles
ORDER BY source SKIP $offset LIMIT $take
"""),
    # One message stored twice with the same body: a reload that did not reuse the episode. A long message split into
    # parts shares its message id but not its body, so it is not counted.
    "duplicate_episodes": owner.schema_text("""
MATCH (ep:Episodic {group_id: $group})
WHERE ep.wary_message_ids IS NOT NULL AND ep.wary_body_sha256 IS NOT NULL
WITH ep.wary_source_ref AS source, ep.wary_message_ids AS message_ids, ep.wary_body_sha256 AS body, collect(ep) AS eps
WHERE size(eps) > 1
RETURN source, message_ids, size(eps) AS copies, [e IN eps | e.uuid] AS uuids, [e IN eps | e.created_at] AS created,
       [e IN eps | EXISTS { MATCH (e)-[:MENTIONS]->(:Entity {group_id: $group}) }] AS mentions
ORDER BY source, body SKIP $offset LIMIT $take
"""),
    # Side-module nodes (Email, Thread, works, passages, Projects) are reached through edges, not MENTIONS.
    "unclassified": """
MATCH (n:Entity {group_id: $group})
WHERE """ + published_node('n') + """
WITH n, size([label IN labels(n) WHERE label <> 'Entity']) = 0 AS lacks_type,
     NOT EXISTS { MATCH (:Episodic {group_id: $group})-[:MENTIONS]->(n) } AS lacks_episode_mention,
     NOT EXISTS { MATCH (n)-[:RELATES_TO {group_id: $group}]-(:Entity {group_id: $group}) } AS lacks_edge
WHERE lacks_type OR (lacks_episode_mention AND lacks_edge)
RETURN n.uuid AS uuid, n.name AS name, labels(n) AS labels, lacks_type, lacks_episode_mention, lacks_edge
ORDER BY name, uuid SKIP $offset LIMIT $take
""",
    "sources": """
MATCH (ep:Episodic {group_id: $group})
WHERE """ + published_episode('ep') + """
OPTIONAL MATCH (s:Saga {group_id: $group})-[:HAS_EPISODE]->(ep)
RETURN s.uuid AS saga_uuid, s.name AS saga, ep.source_description AS source_description,
       count(DISTINCT ep) AS episodes, min(ep.valid_at) AS first_reference_time,
       max(ep.valid_at) AS last_reference_time
ORDER BY saga, source_description, saga_uuid SKIP $offset LIMIT $take
""",
    # Article and email episodes (wary_source_kind) carry a different field set from message episodes.
    "episode_metadata": owner.schema_text("""
MATCH (ep:Episodic {group_id: $group})
WITH coalesce(ep.wary_source_kind, '(none)') AS source_kind, ep
UNWIND ['wary_actor', 'wary_actor_role', 'wary_conversation_id', 'wary_source_ref', 'wary_source_kind',
        'wary_message_ids', 'wary_time_basis', 'wary_policy', 'wary_projection', 'wary_body_sha256',
        'wary_event_type', 'wary_title', 'wary_title_basis', 'wary_conversation_title', 'wary_project_hint', 'wary_screen_status'] AS field
RETURN source_kind, field, count(*) AS episodes,
       sum(CASE WHEN ep[field] IS NOT NULL THEN 1 ELSE 0 END) AS populated,
       sum(CASE WHEN ep[field] IS NULL THEN 1 ELSE 0 END) AS missing
ORDER BY source_kind, field SKIP $offset LIMIT $take
"""),
    "episode_coverage": """
MATCH (ep:Episodic {group_id: $group})
WITH ep ORDER BY ep.valid_at, ep.uuid
WHERE """ + published_episode('ep') + """
WITH ep SKIP $offset LIMIT $take
OPTIONAL MATCH (ep)-[:MENTIONS]->(n:Entity {group_id: $group})
WITH ep, count(DISTINCT n) AS mentioned_entities
OPTIONAL MATCH (:Entity {group_id: $group})-[r:RELATES_TO {group_id: $group}]->(:Entity {group_id: $group})
WHERE ep.uuid IN coalesce(r.episodes, [])
RETURN ep.uuid AS uuid, ep.name AS name, ep.valid_at AS reference_time,
       ep.created_at AS recorded_time, ep.source_description AS source_description,
       mentioned_entities, count(DISTINCT r) AS supported_facts,
       ep {.*, content: null, entity_edges: null} AS metadata
""",
}


DOSSIER_VIEWS = ["dossier_entities", "dossier_scope_counts", "dossier_facts", "dossier_governing", "dossier_user_governing",
                 "dossier_transitions", "dossier_subject_only"]


def selected_views(view):
    return list(QUERIES) if view == "all" else DOSSIER_VIEWS if view == "dossier" else [view]


def parameters(group, focus, at, limit, offset=0):
    return dict(group=group, focus=focus.lower(), at=at, governing=GOVERNING,
                status_kinds=STATUS_KINDS, take=limit + 1, offset=offset)


def slice_rows(rows, limit, offset=0):
    truncated = len(rows) > limit
    return dict(rows=rows[:limit], returned=min(len(rows), limit), truncated=truncated,
                limit=limit, offset=offset, next_offset=offset + limit if truncated else None)


def _suspended_at(relations, at) -> bool:
    """Return True when `relations` carries a `suspended_by` link active at or before `at`."""
    target_dt = supersession.parse_instant(at)
    for link in supersession.parse_relations(relations):
        if link.get('how') != 'suspended_by':
            continue
        raw_at = link.get('at')
        if target_dt is not None and raw_at is not None and str(raw_at).strip():
            link_dt = supersession.parse_instant(raw_at)
            if link_dt is not None and link_dt > target_dt:
                continue
        return True
    return False


def _apply_temporal_suspension(rows, at):
    rel_key = owner.prop('relations')
    for row in rows:
        if row.get('temporal_status') != 'not_invalidated_at':
            continue
        fact = row.get('fact')
        if isinstance(fact, dict) and _suspended_at(fact.get(rel_key), at):
            row['temporal_status'] = 'suspended_by_relation'
    return rows


def collect(tx, views, *, group, focus, at, limit, offset=0):
    """One graph read transaction; limit+1 makes every truncated slice explicit."""
    params = parameters(group, focus, at, limit, offset)
    slices = {}
    for view in views:
        rows = _apply_temporal_suspension([dict(row) for row in tx.run(QUERIES[view], **params)], at)
        slices[view] = slice_rows(rows, limit, offset)
    return slices


def projection_ledger(group):
    """The group's projection ledger (wary/graph/records.py `log`): sha256(ref), as episodes carry it in wary_source_ref, to the
    last entry for that source (retaining matching planned `ids` on committed entries). Read-only; a missing ledger or a torn line gives no entry."""
    import hashlib
    folder = REPO / "data/state/record-projection"
    if not group or Path(group).name != group:
        return {}
    last = {}
    planned_ids = {}
    path = folder / group / "projected.jsonl"
    for line in path.read_text(encoding="utf-8").split('\n') if path.exists() else []:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("ref"):
            key = hashlib.sha256(entry["ref"].encode("utf-8")).hexdigest()
            if entry.get("status") == "planned" and isinstance(entry.get("ids"), dict):
                planned_ids[(key, entry.get("revision"))] = entry["ids"]
            elif entry.get("status") == "committed" and "ids" not in entry:
                ids = planned_ids.get((key, entry.get("revision")))
                if ids is not None:
                    entry = {**entry, "ids": ids}
            last[key] = entry
    return last


def annotate(group, slices, ledger=None):
    """Give each orphan source its projection status: committed with no records, or never committed (damage)."""
    if "orphan_sources" not in slices:
        return slices
    ledger = projection_ledger(group) if ledger is None else ledger
    for row in slices["orphan_sources"]["rows"]:
        entry = ledger.get(row["source"]) or {}
        row["ref"], row["projection"] = entry.get("ref"), entry.get("status")
        expected_edges = (entry.get("written") or {}).get("edges") or (entry.get("ids") or {}).get("edges")
        row["finding"] = ("no_records_extracted" if entry.get("status") == "committed" and not expected_edges
                          else "committed_records_missing" if entry.get("status") == "committed"
                          else "not_committed")
    return slices


def report(driver, *, views, group, focus="", at=None, limit=100, database="neo4j", offset=0):
    if not group:
        raise ValueError("group is required")
    at = at or datetime.now(timezone.utc).isoformat()
    # Access mode and execute_read constrain intent; the static catalog contains only reads.
    with driver.session(database=database, default_access_mode="READ") as session:
        slices = session.execute_read(collect, views, group=group, focus=focus, at=at, limit=limit, offset=offset)
    annotate(group, slices)
    return dict(group=group, focus=focus, temporal_at=at,
                generated_at=datetime.now(timezone.utc).isoformat(),
                limitations=LIMITATIONS, slices=slices)


def render(data):
    lines = [f"Wary Engine audit: {data['group']} | temporal view {data['temporal_at']}"]
    for name, section in data["slices"].items():
        lines.append(f"\n{name}: {section['returned']} rows; offset={section['offset']}; next_offset={section['next_offset']}; truncated={section['truncated']}")
        lines.extend(json.dumps(row, ensure_ascii=False, default=str) for row in section["rows"])
    lines.append("\nLimits:\n" + "\n".join("- " + value for value in data["limitations"]))
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--view", choices=["all", "dossier", *QUERIES], default="all")
    parser.add_argument("--focus", default="", help="case-insensitive name/fact substring; not semantic retrieval")
    parser.add_argument("--at", help="timezone-aware ISO time for fact validity; includes history rows")
    parser.add_argument("--limit", type=int, default=100, help="rows per slice (1..10000)")
    parser.add_argument("--offset", type=int, default=0, help="nonnegative row offset; page one named slice")
    parser.add_argument("--format", choices=["json", "report"], default="json")
    parser.add_argument("--group", required=True, help="graph group to inspect (e.g. wary-memory or a disposable dev group)")
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= 10000:
        parser.error("--limit must be between 1 and 10000")
    if args.offset < 0:
        parser.error("--offset must be a nonnegative integer")
    if args.offset and args.view in ("all", "dossier"):
        parser.error("--offset requires one named slice, such as dossier_governing")
    if args.at:
        try:
            if datetime.fromisoformat(args.at.replace("Z", "+00:00")).tzinfo is None:
                raise ValueError
        except ValueError:
            parser.error("--at requires a timezone-aware ISO timestamp")
    try:
        from neo4j import GraphDatabase
        cfg = owner.neo4j_settings()
        if not cfg["password"]:
            raise RuntimeError("missing configuration")
        with GraphDatabase.driver(cfg["uri"],
                                  auth=(cfg["user"], cfg["password"]),
                                  notifications_min_severity="OFF") as driver:
            data = report(driver, views=selected_views(args.view), group=args.group,
                          focus=args.focus, at=args.at, limit=args.limit, offset=args.offset,
                          database=cfg["database"])
        print(json.dumps(data, ensure_ascii=False, default=str, indent=2)
              if args.format == "json" else render(data))
        return 0
    except Exception:
        # Provider errors can carry queries, credentials or source text.
        print(json.dumps({"error": "Read-only audit failed; check the local runtime and Neo4j configuration."}))
        return 1


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure") and (getattr(sys.stdout, "encoding", "") or "").lower().replace("_", "").replace("-", "") != "utf8":
        sys.stdout.reconfigure(encoding="utf-8", errors=getattr(sys.stdout, "errors", None))
    raise SystemExit(main())
