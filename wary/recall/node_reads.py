"""Deterministic exact-name resolution and exact-subject canonical reads.

The batch cap bounds transport requests, never the matching population. Reads
are separate queries, not an atomic or historical ingestion-state snapshot.
"""
import asyncio
from collections import Counter
import contextlib
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
import json
from pathlib import Path
import re
import sys
import threading
import time
from uuid import UUID

if __package__:
    from wary.intake import owner
else:
    from wary.intake import owner

MAX_BATCH = 50
NEAR_MATCH_LIMIT = 5
NEAR_MATCH_CYPHER_POOL = 50
_WORD_RE = re.compile(r'\w+')
_FOLD_SEP_RE = re.compile(r'[\s\-_]+')
_CYPHER_FOLD_SEPS = ("' '", "'-'", "'_'", "'\\t'", "'\\n'", "'\\r'", "'\\u00a0'")
_DATE_ONLY_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_MAX_CATALOG_ENTRIES = 16


def _fold_lookup_key(text: str) -> str:
    """Fold whitespace, hyphens, and underscores on lowercased stripped text for fallback lookup."""
    if not isinstance(text, str):
        return ''
    return _FOLD_SEP_RE.sub('', text.strip().lower())


def _is_valid_folded_key(folded: str) -> bool:
    return len(folded) >= 3 and any(ch.isalnum() for ch in folded)


def _cypher_fold_expr(expr: str) -> str:
    """Cypher equivalent of `_fold_lookup_key` stripping spaces, hyphens, underscores, tabs, CR/LF, and NBSP."""
    out = f'toLower({expr})'
    for sep in _CYPHER_FOLD_SEPS:
        out = f"replace({out}, {sep}, '')"
    return out


def _matches_word_boundary(entity: dict, pattern: re.Pattern) -> bool:
    en = entity['name']
    if isinstance(en, str) and pattern.search(en):
        return True
    for alias in entity['aliases']:
        if isinstance(alias, str) and pattern.search(alias):
            return True
    for term in entity.get('url_terms', ()):
        if isinstance(term, str) and pattern.search(term):
            return True
    return False


def _rank_near_match_rows(rows, req_stripped: str, req_low: str, req_folded: str,
                          limit: int = NEAR_MATCH_LIMIT) -> list[dict]:
    """Deterministically rank non-catalog Cypher near-match candidate rows with EntityCatalog parity."""
    if limit <= 0 or not _is_valid_folded_key(req_folded) or not rows:
        return []
    pattern: re.Pattern | None = None
    allow_folded_contains = len(req_folded) >= 5
    hits: list[tuple[int, int, str, str, dict, list[str]]] = []
    seen_uuids: set[str] = set()

    for row in rows:
        uid = row.get('uuid')
        if isinstance(uid, str):
            if uid in seen_uuids:
                continue
            seen_uuids.add(uid)
        en = row.get('name')
        aliases = [a for a in (row.get('aliases') or []) if isinstance(a, str)]
        low_name = en.lower() if isinstance(en, str) else ''
        low_aliases = [a.lower() for a in aliases]
        if len(req_folded) == 3:
            in_name = req_low in low_name
            in_alias = False
            if low_aliases:
                for a in low_aliases:
                    if req_low in a:
                        in_alias = True
                        break
            if not in_name and not in_alias:
                continue
            if pattern is None:
                pattern = _mention_pattern(req_stripped)
            if in_name and isinstance(en, str) and pattern.search(en):
                rank, basis = 0, ['word_boundary']
            elif in_alias and any(pattern.search(a) for a in aliases):
                rank, basis = 1, ['word_boundary']
            else:
                continue
        else:
            folded_name = _fold_lookup_key(en) if isinstance(en, str) else ''
            folded_aliases = [fa for a in aliases if (fa := _fold_lookup_key(a))]
            if low_name.startswith(req_low):
                rank, basis = 0, ['substring']
            elif folded_name.startswith(req_folded):
                rank, basis = 0, ['folded_substring']
            elif low_aliases and any(a.startswith(req_low) for a in low_aliases):
                rank, basis = 1, ['substring']
            elif folded_aliases and any(fa.startswith(req_folded) for fa in folded_aliases):
                rank, basis = 1, ['folded_substring']
            else:
                exact_in = (req_low in low_name) or (bool(low_aliases) and any(req_low in a for a in low_aliases))
                if exact_in:
                    if pattern is None:
                        pattern = _mention_pattern(req_stripped)
                    wb = (isinstance(en, str) and bool(pattern.search(en))) or any(pattern.search(a) for a in aliases)
                    if wb:
                        rank, basis = 1, ['word_boundary']
                    else:
                        rank, basis = 2, ['substring']
                elif allow_folded_contains and (
                    req_folded in folded_name or (bool(folded_aliases) and any(req_folded in fa for fa in folded_aliases))
                ):
                    rank, basis = 2, ['folded_substring']
                else:
                    continue
        labels = list(row.get('labels') or [])
        name_str = en if isinstance(en, str) else ''
        uuid_str = uid if isinstance(uid, str) else ''
        hits.append((
            rank,
            len(name_str),
            name_str,
            uuid_str,
            dict(
                uuid=uid,
                name=en,
                labels=labels,
                types=sorted(x for x in labels if x != 'Entity'),
                aliases=list(row.get('aliases') or []),
            ),
            basis,
        ))

    hits.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    return [dict(cand, match_basis=basis) for _, _, _, _, cand, basis in hits[:limit]]


def normalize_before(before: str | None) -> str | None:
    """Validate and normalize an ISO-8601 `before` cutoff.

    Accepts timezone-aware ISO timestamps unchanged and expands unambiguous ISO calendar dates
    (`YYYY-MM-DD`) to midnight UTC (`YYYY-MM-DDT00:00:00+00:00`). Rejects naive clock timestamps
    (missing timezone offset) and malformed values.
    """
    if before is None:
        return None
    if not isinstance(before, str) or len(before) > 64:
        raise ValueError('Before requires a timezone-aware ISO timestamp (or YYYY-MM-DD date).')
    raw = before.strip()
    if not raw:
        raise ValueError('Before requires a timezone-aware ISO timestamp (or YYYY-MM-DD date).')
    try:
        if _DATE_ONLY_RE.fullmatch(raw):
            datetime.fromisoformat(raw)
            return f'{raw}T00:00:00+00:00'
        if datetime.fromisoformat(raw.replace('Z', '+00:00')).utcoffset() is None:
            raise ValueError
        return raw
    except (ValueError, AttributeError):
        raise ValueError('Before requires a timezone-aware ISO timestamp (or YYYY-MM-DD date).') from None
_CATALOG_LOCK = threading.Lock()
_ENTITY_CATALOG: dict[tuple[str, str, str], '_CatalogEntry'] = {}
_SYNC_LOAD_LOCKS: dict[tuple[str, str, str], threading.Lock] = {}
_INFLIGHT_LOADS: dict[tuple[int, tuple[str, str, str]], asyncio.Task] = {}
_CATALOG_GENERATION = 0


def _side_citation(episode, edge):
    return (owner.schema_text(f"({episode}.wary_screen_status IS NULL AND {episode}.wary_committed IS NULL AND "
            f"(({episode}.wary_source_kind='article' AND {episode}.wary_body_sha256 IS NOT NULL AND "
            f"{edge}.wary_contract='wary-link' AND {edge}.name='REFERENCE') OR ({episode}.wary_source_kind='email' "
            f"AND {episode}.wary_contract='wary-email' AND {episode}.wary_body_hash IS NOT NULL AND {edge}.wary_contract='wary-email')))"))


def _published_artifact_episode(alias, group='$group'):
    return (owner.schema_text(f"{alias}.wary_source_kind='artifact' AND {alias}.wary_screen_status IS NULL AND {alias}.wary_body_sha256 IS NOT NULL "
            f"AND EXISTS {{ MATCH (_wary_pub_part:ArtifactPassage {{group_id:{group}}})-[:PASSAGE_OF {{group_id:{group}}}]->"
            f"(_wary_pub_doc:Artifact {{group_id:{group},wary_contract:'wary-artifact'}}) WHERE _wary_pub_part.episode={alias}.uuid AND "
            f"_wary_pub_part.work=_wary_pub_doc.uuid AND _wary_pub_part.revision={alias}.wary_revision AND {alias}.wary_source_ref='document:' + _wary_pub_doc.wary_document_id }}"))


def published_artifact_episode_for_passage(passage_alias, episode_alias, group='$group'):
    """Fast O(1)-hop equivalent of `published_episode` when `passage_alias` is already a bound `ArtifactPassage`."""
    screened = owner.schema_text(f"{episode_alias}.wary_screen_status IN ['screen_passed','sanitized_note']")
    direct_artifact = owner.schema_text(
        f"{episode_alias}.wary_committed IS NULL AND {episode_alias}.wary_source_kind='artifact' "
        f"AND {episode_alias}.wary_screen_status IS NULL AND {episode_alias}.wary_body_sha256 IS NOT NULL "
        f"AND {passage_alias}.revision={episode_alias}.wary_revision "
        f"AND EXISTS {{ MATCH ({passage_alias})-[:PASSAGE_OF {{group_id:{group}}}]->"
        f"(_wary_pub_doc:Artifact {{group_id:{group},wary_contract:'wary-artifact'}}) "
        f"WHERE {passage_alias}.work=_wary_pub_doc.uuid "
        f"AND {episode_alias}.wary_source_ref='document:' + _wary_pub_doc.wary_document_id }}"
    )
    return owner.schema_text(
        f"({episode_alias}.group_id={group} AND (({episode_alias}.wary_committed = true AND {screened}) "
        f"OR ({direct_artifact})))"
    )


def episode_before(node: str) -> str:
    # Neo4j breaks ties between equal instants by timezone. Compare epoch seconds and nanos only.
    return (f'($before IS NULL OR [{node}.valid_at.epochSeconds, {node}.valid_at.nanosecond] '
            '< [datetime($before).epochSeconds, datetime($before).nanosecond])')


def published_episode(alias, group='$group'):
    """Published original evidence; derived accounts require their lifecycle reader."""
    screened = owner.schema_text(f"{alias}.wary_screen_status IN ['screen_passed','sanitized_note']")
    side_guard = owner.schema_text(
        f"({alias}.wary_screen_status IS NULL AND "
        f"(({alias}.wary_source_kind='article' AND {alias}.wary_body_sha256 IS NOT NULL) OR "
        f"({alias}.wary_source_kind='email' AND {alias}.wary_contract='wary-email' AND {alias}.wary_body_hash IS NOT NULL)))"
    )
    citation = (
        f"(({screened} OR {side_guard}) AND "
        + owner.schema_text(
            f"EXISTS {{ MATCH (:Entity {{group_id: {group}}})-[_wary_pub_witness:RELATES_TO {{group_id: {group},wary_committed:true}}]->"
            f"(:Entity {{group_id: {group}}}) WHERE {alias}.uuid IN _wary_pub_witness.episodes AND "
            f"({screened} OR {_side_citation(alias, '_wary_pub_witness')}) }}"
        )
        + ")"
    )
    artifact = _published_artifact_episode(alias, group)
    email = (owner.schema_text(f"{alias}.wary_source_kind='email' AND {alias}.wary_contract='wary-email' AND {alias}.wary_screen_status IS NULL "
             f"AND {alias}.wary_body_hash IS NOT NULL AND EXISTS {{ MATCH ({alias})-[:MENTIONS {{group_id:{group}}}]->"
             f"(_wary_pub_mail:Email {{group_id:{group},wary_contract:'wary-email'}})-[_wary_pub_sent:RELATES_TO {{group_id:{group},wary_contract:'wary-email'}}]-"
             f"(:Entity {{group_id: {group}}}) WHERE _wary_pub_mail.wary_email_key={alias}.wary_email_key AND _wary_pub_sent.name IN ['SENT','TO','CC','QUOTES'] "
             f"AND _wary_pub_sent.wary_email_key=_wary_pub_mail.wary_email_key AND {alias}.uuid IN _wary_pub_sent.episodes AND coalesce(_wary_pub_sent.wary_committed,true) }}"))
    return (owner.schema_text(f"({alias}.group_id={group} AND NOT ("
            f"coalesce({alias}.wary_source_ref,'') STARTS WITH 'document:context-account/') "
            f"AND CASE WHEN {alias}.wary_committed IS NOT NULL "
            f"THEN {alias}.wary_committed AND {screened} ELSE (({artifact}) OR ({email}) OR ({citation})) END)"))


def published_edge(alias, group='$group'):
    """Legacy relations require a screened episode's reciprocal citation. Explicit false is final."""
    return (owner.schema_text(f"({alias}.group_id = {group} AND startNode({alias}).group_id = {group} "
            f"AND endNode({alias}).group_id = {group} AND ({alias}.wary_committed = true OR "
            f"({alias}.wary_committed IS NULL AND EXISTS {{ MATCH (_wary_pub_vouched:Episodic {{group_id:{group},wary_committed:true}}) "
            f"WHERE _wary_pub_vouched.wary_screen_status = 'screen_passed' AND {alias}.uuid IN _wary_pub_vouched.entity_edges }})) "
            f"AND NOT EXISTS {{ UNWIND coalesce({alias}.episodes, []) AS _wary_pub_cited WITH _wary_pub_cited WHERE NOT EXISTS {{ "
            f"MATCH (_wary_pub_w:Episodic {{group_id:{group},uuid:_wary_pub_cited}}) WHERE (_wary_pub_w.wary_screen_status IN ['screen_passed','sanitized_note'] "
            f"AND coalesce(_wary_pub_w.wary_committed,true)) OR {_side_citation('_wary_pub_w', alias)} "
            f"OR ({_published_artifact_episode('_wary_pub_w', group)}) }} RETURN _wary_pub_cited }})"))


def published_node(alias, group='$group'):
    """A staged entity becomes discoverable through a published edge or a published source mention."""
    return (owner.schema_text(f"({alias}.group_id = {group} AND (EXISTS {{ MATCH ({alias})-[_wary_pub_link:RELATES_TO {{group_id:{group},"
            f"wary_committed:true}}]-(_wary_pub_peer:Entity {{group_id: {group}}}) WHERE {published_edge('_wary_pub_link', group)} }} "
            f"OR EXISTS {{ MATCH (_wary_pub_ep:Episodic)-[_wary_pub_mention:MENTIONS {{group_id:{group}}}]->"
            f"({alias}) WHERE coalesce(_wary_pub_mention.wary_committed,true) AND ") + published_episode('_wary_pub_ep', group) + owner.schema_text(" } OR "
            f"({alias}:Artifact AND {alias}.wary_contract='wary-artifact' AND EXISTS {{ MATCH (_wary_pub_pass:ArtifactPassage "
            f"{{group_id:{group}}})-[:PASSAGE_OF {{group_id:{group}}}]->({alias}) MATCH (_wary_pub_rev:Episodic "
            f"{{group_id:{group},uuid:_wary_pub_pass.episode}}) WHERE _wary_pub_rev.wary_source_kind='artifact' AND "
            f"_wary_pub_rev.wary_source_ref='document:' + {alias}.wary_document_id AND _wary_pub_rev.wary_body_sha256 IS NOT NULL AND "
            f"_wary_pub_rev.wary_revision=_wary_pub_pass.revision AND _wary_pub_pass.work={alias}.uuid AND "
            f"((_wary_pub_rev.wary_committed IS NULL AND _wary_pub_rev.wary_screen_status IS NULL) OR "
            f"(_wary_pub_rev.wary_committed=true AND _wary_pub_rev.wary_screen_status IN ['screen_passed','sanitized_note'])) }})))"))

DEFAULT_KINDS = ('DECISION', 'CORRECTION', 'REQUIREMENT', 'STATE_EVENT')
ORDERING = 'source valid_at DESC, nulls last, edge UUID ASC; not authority or relevance'

# Return native domain properties without pulling the potentially enormous
# embedding vectors into ordinary entity-resolution responses.
PROPERTY_COLUMNS = (owner.schema_text("n { .wary_contract, .wary_scope, .wary_url, .wary_attribute_evidence } AS attributes, "
    "[k IN keys(n) WHERE NOT k IN ['uuid','name','group_id','summary','created_at','labels'] "
    "AND NOT k STARTS WITH 'wary_' AND NOT k ENDS WITH '_embedding' | [k, n[k]]] AS domain_properties"))


def _attributes(row):
    result = dict(row.get('attributes') or {})
    result.update(dict(row.get('domain_properties') or []))
    return result


CATALOG_WATERMARK_QUERY = (
    'RETURN count { MATCH (:Entity {group_id: $group}) } AS entity_count, '
    'count { MATCH (:Episodic {group_id: $group}) } AS episode_count, '
    'count { MATCH ()-[:RELATES_TO {group_id: $group}]->() } AS edge_count'
)

# Set-based equivalent of `MATCH (n:Entity {group_id: $group}) WHERE published_node('n')`.
# Pre-collects the small artifact and null-committed episode sets once instead of evaluating
# nested EXISTS scans per entity, cutting cold catalog load from >60s to ~2.5s on ~26k entities.
CATALOG_LOAD_QUERY = (
    owner.schema_text(
        "OPTIONAL MATCH (pass:ArtifactPassage {group_id: $group})-[:PASSAGE_OF {group_id: $group}]->"
        "(doc:Artifact {group_id: $group, wary_contract: 'wary-artifact'}) "
        "OPTIONAL MATCH (rev:Episodic {group_id: $group, uuid: pass.episode}) "
        "WHERE NOT (coalesce(rev.wary_source_ref,'') STARTS WITH 'document:context-account/') "
        "AND rev.wary_source_kind = 'artifact' AND rev.wary_body_sha256 IS NOT NULL "
        "AND rev.wary_revision = pass.revision AND pass.work = doc.uuid "
        "AND rev.wary_source_ref = 'document:' + doc.wary_document_id "
        "WITH collect(DISTINCT CASE WHEN rev IS NOT NULL AND rev.wary_screen_status IS NULL THEN rev.uuid END) AS pub_art_eps_raw, "
        "collect(DISTINCT CASE WHEN rev IS NOT NULL AND ((rev.wary_committed IS NULL AND rev.wary_screen_status IS NULL) "
        "OR (rev.wary_committed = true AND rev.wary_screen_status IN ['screen_passed','sanitized_note'])) "
        "THEN doc.uuid END) AS pub_art_nodes_raw "
        "WITH [x IN pub_art_eps_raw WHERE x IS NOT NULL] AS pub_art_eps, "
        "[x IN pub_art_nodes_raw WHERE x IS NOT NULL] AS pub_art_nodes "
        "OPTIONAL MATCH (ne:Episodic {group_id: $group}) "
        "WHERE ne.wary_committed IS NULL "
        "AND NOT (coalesce(ne.wary_source_ref,'') STARTS WITH 'document:context-account/') "
        "AND (ne.wary_screen_status IN ['screen_passed','sanitized_note'] "
        "OR (ne.wary_screen_status IS NULL AND ("
        "(ne.wary_source_kind = 'article' AND ne.wary_body_sha256 IS NOT NULL) "
        "OR (ne.wary_source_kind = 'email' AND ne.wary_contract = 'wary-email' AND ne.wary_body_hash IS NOT NULL)))) "
        "WITH pub_art_eps, pub_art_nodes, collect(DISTINCT ne.uuid) AS candidate_null_eps "
        "CALL (pub_art_eps, pub_art_nodes, candidate_null_eps) { "
        "MATCH (ep:Episodic {group_id: $group})-[m:MENTIONS {group_id: $group}]->(n:Entity {group_id: $group}) "
        "WHERE ep.wary_committed = true AND ep.wary_screen_status IN ['screen_passed','sanitized_note'] "
        "AND NOT (coalesce(ep.wary_source_ref,'') STARTS WITH 'document:context-account/') "
        "AND coalesce(m.wary_committed, true) "
        "RETURN DISTINCT n "
        "UNION "
        "MATCH (a:Entity {group_id: $group})-[r:RELATES_TO {group_id: $group, wary_committed: true}]->(b:Entity {group_id: $group}) "
        "WHERE NOT EXISTS { "
        "UNWIND coalesce(r.episodes, []) AS cited WITH cited WHERE NOT EXISTS { "
        "MATCH (w:Episodic {group_id: $group, uuid: cited}) "
        "WHERE (w.wary_screen_status IN ['screen_passed','sanitized_note'] AND coalesce(w.wary_committed, true)) "
        "OR "
    ) + _side_citation('w', 'r') + owner.schema_text(
        " OR w.uuid IN pub_art_eps } RETURN cited } "
        "UNWIND [a, b] AS n "
        "RETURN DISTINCT n "
        "UNION "
        "UNWIND pub_art_nodes AS uid "
        "MATCH (n:Entity {group_id: $group, uuid: uid}) "
        "RETURN DISTINCT n "
        "UNION "
        "UNWIND pub_art_eps AS uid "
        "MATCH (ep:Episodic {group_id: $group, uuid: uid})-[m:MENTIONS {group_id: $group}]->(n:Entity {group_id: $group}) "
        "WHERE ep.wary_committed IS NULL AND NOT (coalesce(ep.wary_source_ref,'') STARTS WITH 'document:context-account/') "
        "AND coalesce(m.wary_committed, true) "
        "RETURN DISTINCT n "
        "UNION "
        "MATCH (ep:Episodic {group_id: $group})-[:MENTIONS {group_id: $group}]->"
        "(mail:Email {group_id: $group, wary_contract: 'wary-email'})-"
        "[sent:RELATES_TO {group_id: $group, wary_contract: 'wary-email'}]-(:Entity {group_id: $group}) "
        "WHERE ep.wary_committed IS NULL AND NOT (coalesce(ep.wary_source_ref,'') STARTS WITH 'document:context-account/') "
        "AND ep.wary_source_kind = 'email' AND ep.wary_contract = 'wary-email' "
        "AND ep.wary_screen_status IS NULL AND ep.wary_body_hash IS NOT NULL "
        "AND mail.wary_email_key = ep.wary_email_key AND sent.name IN ['SENT','TO','CC','QUOTES'] "
        "AND sent.wary_email_key = mail.wary_email_key AND ep.uuid IN sent.episodes "
        "AND coalesce(sent.wary_committed, true) "
        "MATCH (ep)-[m:MENTIONS {group_id: $group}]->(n:Entity {group_id: $group}) "
        "WHERE coalesce(m.wary_committed, true) "
        "RETURN DISTINCT n "
        "UNION "
        "MATCH (:Entity {group_id: $group})-[witness:RELATES_TO {group_id: $group, wary_committed: true}]->(:Entity {group_id: $group}) "
        "UNWIND coalesce(witness.episodes, []) AS cited "
        "WITH witness, cited "
        "WHERE cited IN candidate_null_eps "
        "MATCH (ep:Episodic {group_id: $group, uuid: cited}) "
        "WHERE NOT (coalesce(ep.wary_source_ref,'') STARTS WITH 'document:context-account/') "
        "AND (ep.wary_screen_status IN ['screen_passed','sanitized_note'] OR "
    ) + _side_citation('ep', 'witness') + owner.schema_text(
        ") MATCH (ep)-[m:MENTIONS {group_id: $group}]->(n:Entity {group_id: $group}) "
        "WHERE coalesce(m.wary_committed, true) "
        "RETURN DISTINCT n "
        "} "
        "WITH DISTINCT n "
        "RETURN n.uuid AS uuid, n.name AS name, labels(n) AS labels, "
        "coalesce(n.wary_aliases, []) AS aliases, "
    ) + PROPERTY_COLUMNS
)


def _catalog_ttl() -> float:
    return max(0.0, float(owner.env('ENTITY_CATALOG_TTL', '300')))


def _catalog_watermark_ttl() -> float:
    return max(0.0, float(owner.env('ENTITY_CATALOG_WATERMARK_TTL', '15')))


def _catalog_refresh_wait() -> float:
    return max(0.0, float(owner.env('ENTITY_CATALOG_REFRESH_WAIT', '0.25')))


def supports_catalog(driver) -> bool:
    """Use the in-memory per-group entity catalog for live Neo4j/Graphiti drivers (or opt-in test drivers)."""
    if driver is None:
        return False
    if owner.env('ENTITY_CATALOG', 'on').strip().lower() in ('0', 'false', 'off', 'no'):
        return False
    explicit = getattr(driver, '_wary_catalog_enabled', None)
    if explicit is not None:
        return bool(explicit)
    return any(
        (getattr(cls, '__module__', '') or '').startswith(('neo4j.', 'graphiti_core.'))
        for cls in type(driver).__mro__
    )


@lru_cache(maxsize=8192)
def _mention_pattern(name: str) -> re.Pattern:
    return re.compile(r'(?<!\w)(?<!\w-)' + re.escape(name) + r'(?!\w)(?!-\w)', re.IGNORECASE)


def _row_field(row, key, default=None):
    try:
        return row[key]
    except (KeyError, TypeError, IndexError):
        return default


def _watermark_from_rows(rows) -> tuple[int, int, int] | None:
    if not rows:
        return None
    first = rows[0]
    ec = _row_field(first, 'entity_count')
    ep = _row_field(first, 'episode_count')
    rc = _row_field(first, 'edge_count')
    if ec is None or ep is None or rc is None:
        return None
    return (int(ec), int(ep), int(rc))


def _clean_catalog_aliases(name: object, raw_aliases: object) -> list[str]:
    """Normalize and deduplicate entity aliases for in-memory catalog indexing."""
    if not isinstance(raw_aliases, (list, tuple, set)):
        return []
    norm_name = ' '.join(name.strip().split()).lower() if isinstance(name, str) else ''
    cleaned_aliases: list[str] = []
    seen: dict[str, int] = {}
    for item in raw_aliases:
        if not isinstance(item, str):
            continue
        cleaned = ' '.join(item.strip().split())
        if not cleaned:
            continue
        low = cleaned.lower()
        if low == norm_name:
            continue
        pos = seen.get(low)
        if pos is None:
            seen[low] = len(cleaned_aliases)
            cleaned_aliases.append(cleaned)
        elif cleaned_aliases[pos] == low and cleaned != low:
            cleaned_aliases[pos] = cleaned
    return cleaned_aliases


class EntityCatalog:
    """Immutable in-memory index over all published Entity nodes for one group.

    Supports O(1) exact and separator-folded name/alias lookups (`resolve_nodes`, with
    bounded `near_matches` on miss), rarest-token inverted-index word-boundary mention
    matching (`resolve_mentions`), zero-query Project/Topic filtering (`projects`),
    and fast substring search (`search_substring`).
    """

    __slots__ = ('entities', 'by_exact', 'by_folded', 'by_uuid', 'projects', '_by_token', '_symbol_entries', '_search_rows', '_folded_blobs')

    def __init__(self, entities: list[dict], by_exact: dict[str, list[int]],
                 by_folded: dict[str, list[int]], by_uuid: dict[str, int],
                 projects: list[dict],
                 by_token: dict[str, list[tuple[int, str, str, str]]],
                 symbol_entries: list[tuple[int, str, str, str]],
                 search_rows: list[tuple[int, str, tuple[str, ...], str, tuple[str, ...]]],
                 folded_blobs: tuple[str, ...]):
        self.entities = entities
        self.by_exact = by_exact
        self.by_folded = by_folded
        self.by_uuid = by_uuid
        self.projects = projects
        self._by_token = by_token
        self._symbol_entries = symbol_entries
        self._search_rows = search_rows
        self._folded_blobs = folded_blobs

    @classmethod
    def from_rows(cls, rows) -> 'EntityCatalog':
        from wary.recall.url_fields import extract_url_fields

        entities: list[dict] = []
        by_exact: dict[str, list[int]] = {}
        by_folded: dict[str, list[int]] = {}
        by_uuid: dict[str, int] = {}
        projects: list[dict] = []
        search_rows: list[tuple[int, str, tuple[str, ...], str, tuple[str, ...]]] = []
        folded_blobs: list[str] = []
        raw_entries: list[tuple[int, str, str, str, tuple[str, ...]]] = []
        df: Counter[str] = Counter()

        for row in rows:
            uid = _row_field(row, 'uuid')
            name = _row_field(row, 'name')
            labels = list(_row_field(row, 'labels') or [])
            aliases = _clean_catalog_aliases(name, _row_field(row, 'aliases'))
            attrs = _attributes(row) if isinstance(row, dict) else _attributes(dict(row))
            idx = len(entities)
            seen_exact: set[str] = set()
            seen_folded: set[str] = set()
            low_name = name.lower() if isinstance(name, str) else ''
            folded_name = _fold_lookup_key(name) if isinstance(name, str) else ''
            if folded_name == low_name:
                folded_name = low_name
            if isinstance(name, str):
                seen_exact.add(low_name)
                by_exact.setdefault(low_name, []).append(idx)
                if _is_valid_folded_key(folded_name):
                    seen_folded.add(folded_name)
                    by_folded.setdefault(folded_name, []).append(idx)
            low_aliases: list[str] = []
            folded_aliases: list[str] = []
            for a in aliases:
                al = a.lower()
                low_aliases.append(al)
                if al not in seen_exact:
                    seen_exact.add(al)
                    by_exact.setdefault(al, []).append(idx)
                fa = _fold_lookup_key(a)
                if fa:
                    folded_aliases.append(fa)
                if _is_valid_folded_key(fa) and fa not in seen_folded:
                    seen_folded.add(fa)
                    by_folded.setdefault(fa, []).append(idx)

            # Deterministic URL/domain/stem indexing (zero LLM calls; does not mutate stored aliases).
            url_sources = [v for k in (owner.prop('url'), 'url') if isinstance((v := attrs.get(k)), str) and v]
            if isinstance(name, str) and ('://' in name or '.' in name):
                url_sources.append(name)
            url_terms: list[str] = []
            if url_sources:
                extracted = extract_url_fields(' '.join(url_sources))
                for term in (*extracted.domains, *extracted.domain_stems, *extracted.repo_slugs):
                    tl = term.lower()
                    if tl not in seen_exact:
                        seen_exact.add(tl)
                        by_exact.setdefault(tl, []).append(idx)
                        url_terms.append(term)
                        low_aliases.append(tl)
                        ft = _fold_lookup_key(term)
                        if ft:
                            folded_aliases.append(ft)
                        if _is_valid_folded_key(ft) and ft not in seen_folded:
                            seen_folded.add(ft)
                            by_folded.setdefault(ft, []).append(idx)
            entities.append(dict(
                uuid=uid, name=name, labels=labels, aliases=aliases,
                url_terms=tuple(url_terms), attributes=attrs,
            ))
            if isinstance(uid, str) and uid:
                by_uuid[uid] = idx
            deduped_folded_aliases = tuple(dict.fromkeys(folded_aliases))
            search_rows.append((
                idx,
                low_name,
                tuple(low_aliases),
                folded_name,
                deduped_folded_aliases,
            ))
            folded_blobs.append(
                folded_name if not deduped_folded_aliases else '\x00'.join((folded_name, *deduped_folded_aliases))
            )

            if ('Project' in labels or 'Topic' in labels) and isinstance(uid, str) and uid and isinstance(name, str) and name:
                projects.append(dict(uuid=uid, name=name, aliases=list(aliases)))

            for stored, basis in [(name, 'name'), *[(a, 'alias') for a in aliases], *[(u, 'alias') for u in url_terms]]:
                if not isinstance(stored, str) or not stored.strip():
                    continue
                needle = stored.lower()
                toks = tuple(dict.fromkeys(_WORD_RE.findall(needle)))
                for tok in toks:
                    df[tok] += 1
                raw_entries.append((idx, stored, needle, basis, toks))

        by_token: dict[str, list[tuple[int, str, str, str]]] = {}
        symbol_entries: list[tuple[int, str, str, str]] = []
        for idx, stored, needle, basis, toks in raw_entries:
            entry = (idx, stored, needle, basis)
            if not toks:
                symbol_entries.append(entry)
            else:
                rarest = min(toks, key=lambda t: (df[t], -len(t), t))
                by_token.setdefault(rarest, []).append(entry)

        return cls(entities, by_exact, by_folded, by_uuid, projects, by_token, symbol_entries, search_rows, tuple(folded_blobs))

    def _near_matches(self, req: str, limit: int = NEAR_MATCH_LIMIT) -> list[dict]:
        req_stripped = req.strip()
        req_folded = _fold_lookup_key(req_stripped)
        if limit <= 0 or not _is_valid_folded_key(req_folded):
            return []
        req_low = req_stripped.lower()
        same_req = req_folded == req_low
        pattern: re.Pattern | None = None
        top: list[tuple[tuple[int, int, str, str], dict, list[str]]] = []
        worst_rank = 3
        worst_len = 0
        entities = self.entities
        search_rows = self._search_rows
        folded_blobs = self._folded_blobs

        if len(req_folded) == 3:
            for idx, blob in enumerate(folded_blobs):
                if req_folded not in blob:
                    continue
                e = entities[idx]
                en = e['name']
                name_str = en if isinstance(en, str) else ''
                len_name = len(name_str)
                if worst_rank == 0 and len_name > worst_len:
                    continue
                _, low_name, low_aliases, _folded_name, _folded_aliases = search_rows[idx]
                in_name = req_low in low_name
                in_alias = False
                if not in_name:
                    if worst_rank == 0 or (worst_rank == 1 and len_name > worst_len) or not low_aliases:
                        continue
                    for a in low_aliases:
                        if req_low in a:
                            in_alias = True
                            break
                    if not in_alias:
                        continue
                if pattern is None:
                    pattern = _mention_pattern(req_stripped)
                if in_name and isinstance(en, str) and pattern.search(en):
                    rank = 0
                elif worst_rank > 0 and not (worst_rank == 1 and len_name > worst_len):
                    if not in_alias and low_aliases:
                        for a in low_aliases:
                            if req_low in a:
                                in_alias = True
                                break
                    if not in_alias:
                        continue
                    matched_alias = False
                    for a in e['aliases']:
                        if isinstance(a, str) and pattern.search(a):
                            matched_alias = True
                            break
                    if not matched_alias:
                        for u in e.get('url_terms', ()):
                            if isinstance(u, str) and pattern.search(u):
                                matched_alias = True
                                break
                    if not matched_alias:
                        continue
                    rank = 1
                else:
                    continue
                uuid_str = e['uuid'] if isinstance(e['uuid'], str) else ''
                key = (rank, len_name, name_str, uuid_str)
                if len(top) < limit:
                    top.append((key, e, ['word_boundary']))
                    if len(top) == limit:
                        top.sort(key=lambda item: item[0])
                        worst_rank, worst_len = top[-1][0][0], top[-1][0][1]
                elif key < top[-1][0]:
                    top[-1] = (key, e, ['word_boundary'])
                    top.sort(key=lambda item: item[0])
                    worst_rank, worst_len = top[-1][0][0], top[-1][0][1]
        else:
            allow_folded_contains = len(req_folded) >= 5
            for idx, blob in enumerate(folded_blobs):
                if req_folded not in blob:
                    continue
                e = entities[idx]
                en = e['name']
                name_str = en if isinstance(en, str) else ''
                len_name = len(name_str)
                if worst_rank == 0 and len_name > worst_len:
                    continue
                _, low_name, low_aliases, folded_name, folded_aliases = search_rows[idx]
                if low_name.startswith(req_low):
                    rank, basis = 0, ['substring']
                elif (not same_req or folded_name is not low_name) and folded_name.startswith(req_folded):
                    rank, basis = 0, ['folded_substring']
                elif worst_rank == 0 or (worst_rank == 1 and len_name > worst_len):
                    continue
                else:
                    alias_exact_prefix = False
                    if low_aliases:
                        for a in low_aliases:
                            if a.startswith(req_low):
                                alias_exact_prefix = True
                                break
                    if alias_exact_prefix:
                        rank, basis = 1, ['substring']
                    else:
                        alias_folded_prefix = False
                        if folded_aliases:
                            for fa in folded_aliases:
                                if fa.startswith(req_folded):
                                    alias_folded_prefix = True
                                    break
                        if alias_folded_prefix:
                            rank, basis = 1, ['folded_substring']
                        else:
                            exact_in = req_low in low_name
                            if not exact_in and low_aliases:
                                for a in low_aliases:
                                    if req_low in a:
                                        exact_in = True
                                        break
                            if exact_in:
                                if pattern is None:
                                    pattern = _mention_pattern(req_stripped)
                                if _matches_word_boundary(e, pattern):
                                    rank, basis = 1, ['word_boundary']
                                elif worst_rank >= 2 and not (worst_rank == 2 and len_name > worst_len):
                                    rank, basis = 2, ['substring']
                                else:
                                    continue
                            elif allow_folded_contains and worst_rank >= 2 and not (worst_rank == 2 and len_name > worst_len):
                                folded_in = (not same_req or folded_name is not low_name) and (req_folded in folded_name)
                                if not folded_in and folded_aliases:
                                    for fa in folded_aliases:
                                        if req_folded in fa:
                                            folded_in = True
                                            break
                                if folded_in:
                                    rank, basis = 2, ['folded_substring']
                                else:
                                    continue
                            else:
                                continue
                uuid_str = e['uuid'] if isinstance(e['uuid'], str) else ''
                key = (rank, len_name, name_str, uuid_str)
                if len(top) < limit:
                    top.append((key, e, basis))
                    if len(top) == limit:
                        top.sort(key=lambda item: item[0])
                        worst_rank, worst_len = top[-1][0][0], top[-1][0][1]
                elif key < top[-1][0]:
                    top[-1] = (key, e, basis)
                    top.sort(key=lambda item: item[0])
                    worst_rank, worst_len = top[-1][0][0], top[-1][0][1]

        if len(top) < limit:
            top.sort(key=lambda item: item[0])
        return [
            dict(
                uuid=e['uuid'],
                name=e['name'],
                labels=list(e['labels']),
                types=sorted(x for x in e['labels'] if x != 'Entity'),
                aliases=list(e['aliases']),
                match_basis=basis,
            )
            for _, e, basis in top
        ]

    def resolve_nodes(self, requested: list[str]) -> list[dict]:
        results = []
        for name in requested:
            req_low = name.lower()
            matches = []
            for idx in self.by_exact.get(req_low, ()):
                e = self.entities[idx]
                en = e['name']
                aliases = e['aliases']
                url_terms = e.get('url_terms', ())
                name_match = isinstance(en, str) and en.lower() == req_low
                matched_aliases = [a for a in aliases if isinstance(a, str) and a.lower() == req_low]
                matched_url_terms = [u for u in url_terms if isinstance(u, str) and u.lower() == req_low]
                if not name_match and not matched_aliases and not matched_url_terms:
                    continue
                if matched_url_terms:
                    matched_aliases = [*matched_aliases, *matched_url_terms]
                matches.append(dict(
                    uuid=e['uuid'],
                    name=en,
                    labels=list(e['labels']),
                    aliases=list(aliases),
                    matched_aliases=matched_aliases,
                    attributes=dict(e['attributes']),
                    types=sorted(x for x in e['labels'] if x != 'Entity'),
                    match_basis=(['name'] if name_match else []) + (['alias'] if matched_aliases else []),
                ))
            if not matches:
                req_folded = _fold_lookup_key(name)
                if _is_valid_folded_key(req_folded):
                    for idx in self.by_folded.get(req_folded, ()):
                        e = self.entities[idx]
                        en = e['name']
                        aliases = e['aliases']
                        url_terms = e.get('url_terms', ())
                        folded_name_match = isinstance(en, str) and _fold_lookup_key(en) == req_folded
                        matched_folded_aliases = list(dict.fromkeys([
                            *(a for a in aliases if isinstance(a, str) and _fold_lookup_key(a) == req_folded),
                            *(u for u in url_terms if isinstance(u, str) and _fold_lookup_key(u) == req_folded),
                        ]))
                        if not folded_name_match and not matched_folded_aliases:
                            continue
                        matches.append(dict(
                            uuid=e['uuid'],
                            name=en,
                            labels=list(e['labels']),
                            aliases=list(aliases),
                            matched_aliases=matched_folded_aliases,
                            attributes=dict(e['attributes']),
                            types=sorted(x for x in e['labels'] if x != 'Entity'),
                            match_basis=(['folded_name'] if folded_name_match else []) + (['folded_alias'] if matched_folded_aliases else []),
                        ))
            matches.sort(key=lambda m: (m['name'] or '', m['uuid'] or ''))
            near_matches = [] if matches else self._near_matches(name)
            results.append(dict(requested=name, matches=matches, match_count=len(matches),
                                ambiguous=len(matches) > 1, truncated=False,
                                near_matches=near_matches))
        return results

    def resolve_mentions(self, requested: list[str]) -> list[dict]:
        lowered = [text.lower() for text in requested]
        found_by_entity: dict[int, list[dict]] = {}
        by_token = self._by_token
        symbols = self._symbol_entries

        for index, (text, low) in enumerate(zip(requested, lowered)):
            text_tokens = set(_WORD_RE.findall(low))
            candidates: list[tuple[int, str, str, str]] = []
            for tok in text_tokens:
                bucket = by_token.get(tok)
                if bucket:
                    candidates.extend(bucket)
            if symbols:
                candidates.extend(symbols)
            for idx, stored, needle, basis in candidates:
                if needle not in low:
                    continue
                pattern = _mention_pattern(stored)
                hits = None
                for hit in pattern.finditer(text):
                    if hits is None:
                        hits = found_by_entity.setdefault(idx, [])
                    hits.append(dict(text_index=index, start=hit.start(), end=hit.end(),
                                     matched=hit.group(), stored=stored, basis=basis))

        matches = []
        for idx, found in found_by_entity.items():
            e = self.entities[idx]
            found.sort(key=lambda x: (x['text_index'], x['start'], -(x['end'] - x['start']), x['stored']))
            matches.append(dict(uuid=e['uuid'], name=e['name'], labels=list(e['labels']),
                                aliases=list(e['aliases']), attributes=dict(e['attributes']),
                                mentions=found))
        matches.sort(key=lambda x: (x['mentions'][0]['text_index'], x['mentions'][0]['start'],
                                    -(x['mentions'][0]['end'] - x['mentions'][0]['start']),
                                    x['name'] or '', x['uuid'] or ''))
        return matches

    def search_substring(self, q: str, limit: int = 51) -> list[dict]:
        ql = q.lower()
        hits = []
        for idx, low_name, low_aliases, _folded_name, _folded_aliases in self._search_rows:
            if ql == low_name:
                rank = 0
            elif ql in low_aliases:
                rank = 1
            elif ql in low_name or any(ql in a for a in low_aliases):
                rank = 2
            else:
                continue
            e = self.entities[idx]
            hits.append((rank, e['name'] or '', e['uuid'] or '', e))
        hits.sort(key=lambda item: (item[0], item[1], item[2]))
        out = []
        for rank, _, _, e in hits[:limit]:
            out.append(dict(
                uuid=e['uuid'],
                name=e['name'],
                labels=list(e['labels']),
                scope=e['attributes'].get(owner.prop('scope')),
                aliases=list(e['aliases']),
                _rank=rank,
            ))
        return out

    def matching_projects(self, pattern: re.Pattern, *, label: str = 'Project') -> list[dict]:
        out = []
        for e in self.entities:
            if label not in e['labels']:
                continue
            name = e['name']
            aliases = [a for a in e['aliases'] if isinstance(a, str)]
            if (isinstance(name, str) and pattern.fullmatch(name)) or any(pattern.fullmatch(a) for a in aliases):
                out.append(dict(uuid=e['uuid'], name=name, aliases=aliases))
        return out


@dataclass
class _CatalogEntry:
    catalog: EntityCatalog
    watermark: tuple[int, int, int] | None
    loaded_at: float
    checked_at: float


def _catalog_cache_key(driver, group: str, database: str | None, cache_key: str | None) -> tuple[str, str, str]:
    target = cache_key if cache_key is not None else f'driver:{id(driver)}'
    bound = getattr(driver, '_database', None)
    return (target, database or (bound if isinstance(bound, str) else ''), group)


def cached_entity_count(driver, group: str, *, database: str | None = None) -> int | None:
    """Return None on a cold cache, or the size of this driver's bound database/group catalog."""
    with _CATALOG_LOCK:
        entry = _ENTITY_CATALOG.get(_catalog_cache_key(driver, group, database, None))
        return len(entry.catalog.entities) if entry is not None else None


def _store_catalog(key: tuple[str, str, str], entry: _CatalogEntry) -> None:
    with _CATALOG_LOCK:
        _ENTITY_CATALOG[key] = entry
        if len(_ENTITY_CATALOG) > _MAX_CATALOG_ENTRIES:
            oldest = min(_ENTITY_CATALOG.items(), key=lambda kv: kv[1].checked_at)[0]
            if oldest != key:
                _ENTITY_CATALOG.pop(oldest, None)


def invalidate_catalog(group: str | None = None) -> int:
    """Clear cached entity catalogs for one group (or all groups when group is None)."""
    global _CATALOG_GENERATION
    with _CATALOG_LOCK:
        _CATALOG_GENERATION += 1
        if group is None:
            removed = len(_ENTITY_CATALOG)
            _ENTITY_CATALOG.clear()
            _INFLIGHT_LOADS.clear()
            return removed
        keys = [k for k in _ENTITY_CATALOG if k[2] == group]
        for k in keys:
            _ENTITY_CATALOG.pop(k, None)
        inflight_keys = [tk for tk in _INFLIGHT_LOADS if tk[1][2] == group]
        for tk in inflight_keys:
            _INFLIGHT_LOADS.pop(tk, None)
        return len(keys)


def _sync_reload_lock(key: tuple[str, str, str]) -> threading.Lock:
    with _CATALOG_LOCK:
        lock = _SYNC_LOAD_LOCKS.get(key)
        if lock is None:
            if len(_SYNC_LOAD_LOCKS) >= _MAX_CATALOG_ENTRIES * 4:
                _SYNC_LOAD_LOCKS.clear()
            lock = threading.Lock()
            _SYNC_LOAD_LOCKS[key] = lock
        return lock


def _consume_task_exception(task: asyncio.Task) -> None:
    if not task.cancelled():
        try:
            task.exception()
        except Exception:
            pass


async def catalog_for_group(driver, group: str, *, database: str | None = None,
                            cache_key: str | None = None) -> EntityCatalog:
    """Load or reuse the published entity catalog for `group`, using stale-while-revalidate on warm caches.

    Slow catalog reloads (e.g. 27k+ entities after background ingestion writes) run inside a detached
    background task shielded from per-request hook timeouts and build the token index off the event loop,
    preventing caller-cancellation livelocks when hook budgets are shorter than a full catalog load.
    """
    key = _catalog_cache_key(driver, group, database, cache_key)
    ttl = _catalog_ttl()
    wm_ttl = _catalog_watermark_ttl()
    now = time.monotonic()
    route = {'database_': database} if database else {}

    if ttl <= 0:
        rows, _, _ = await driver.execute_query(CATALOG_LOAD_QUERY, group=group, routing_='r', **route)
        return await asyncio.to_thread(EntityCatalog.from_rows, rows)

    with _CATALOG_LOCK:
        entry = _ENTITY_CATALOG.get(key)
    if entry is not None and (now - entry.loaded_at) < ttl and (now - entry.checked_at) < wm_ttl:
        return entry.catalog

    loop = asyncio.get_running_loop()
    task_key = (id(loop), key)

    async def _refresh(existing: _CatalogEntry | None, expected_gen: int) -> EntityCatalog:
        try:
            checked = time.monotonic()
            wm_rows, _, _ = await driver.execute_query(CATALOG_WATERMARK_QUERY, group=group, routing_='r', **route)
            wm = _watermark_from_rows(wm_rows)
            # Counts detect structural changes between full loads. Renames and alias edits keep the counts.
            if (existing is not None and checked - existing.loaded_at < ttl
                    and wm is not None and wm == existing.watermark):
                with _CATALOG_LOCK:
                    if _CATALOG_GENERATION == expected_gen and _ENTITY_CATALOG.get(key) is existing:
                        existing.checked_at = checked
                return existing.catalog
            rows, _, _ = await driver.execute_query(CATALOG_LOAD_QUERY, group=group, routing_='r', **route)
            catalog = await asyncio.to_thread(EntityCatalog.from_rows, rows)
            loaded = time.monotonic()
            with _CATALOG_LOCK:
                if _CATALOG_GENERATION == expected_gen:
                    _ENTITY_CATALOG[key] = _CatalogEntry(catalog=catalog, watermark=wm, loaded_at=loaded, checked_at=loaded)
                    if len(_ENTITY_CATALOG) > _MAX_CATALOG_ENTRIES:
                        oldest = min(_ENTITY_CATALOG.items(), key=lambda kv: kv[1].checked_at)[0]
                        if oldest != key:
                            _ENTITY_CATALOG.pop(oldest, None)
            return catalog
        except Exception:
            if existing is not None:
                with _CATALOG_LOCK:
                    if _CATALOG_GENERATION == expected_gen and _ENTITY_CATALOG.get(key) is existing:
                        existing.checked_at = time.monotonic()
            raise
        finally:
            current = asyncio.current_task()
            with _CATALOG_LOCK:
                if _INFLIGHT_LOADS.get(task_key) is current:
                    _INFLIGHT_LOADS.pop(task_key, None)

    with _CATALOG_LOCK:
        entry = _ENTITY_CATALOG.get(key)
        now = time.monotonic()
        if entry is not None and (now - entry.loaded_at) < ttl and (now - entry.checked_at) < wm_ttl:
            return entry.catalog
        task = _INFLIGHT_LOADS.get(task_key)
        already_running = task is not None and not task.done() and task.get_loop() is loop
        if not already_running:
            if len(_INFLIGHT_LOADS) >= _MAX_CATALOG_ENTRIES * 4:
                for tk, t in list(_INFLIGHT_LOADS.items()):
                    if t.done():
                        _INFLIGHT_LOADS.pop(tk, None)
            gen = _CATALOG_GENERATION
            task = loop.create_task(_refresh(entry, gen))
            task.add_done_callback(_consume_task_exception)
            _INFLIGHT_LOADS[task_key] = task

    # Warm cache with refresh already running: serve immediately with zero added wait.
    if entry is not None and already_running:
        return entry.catalog

    # Warm cache starting a refresh: allow fast watermark checks / small reloads to complete inline
    # within the short grace cap, then serve the warm catalog while the detached task finishes in background.
    if entry is not None:
        wait_cap = _catalog_refresh_wait()
        if wait_cap <= 0:
            return entry.catalog
        try:
            return await asyncio.wait_for(asyncio.shield(task), wait_cap)
        except (asyncio.TimeoutError, TimeoutError):
            return entry.catalog
        except Exception:
            return entry.catalog

    # Cold cache: shield the shared load task so a short hook timeout does not cancel it before storing.
    return await asyncio.shield(task)


def _run_sync(driver_or_session, query: str, group: str, database: str | None) -> list[dict]:
    if hasattr(driver_or_session, 'run'):
        return driver_or_session.run(query, group=group).data()
    kwargs = {'database_': database} if database else {}
    res = driver_or_session.execute_query(query, {'group': group}, **kwargs)
    return [r.data() if hasattr(r, 'data') else dict(r) for r in res.records]


def sync_catalog_for_group(driver_or_session, group: str, *, database: str | None = None,
                           cache_key: str | None = None) -> EntityCatalog:
    """Synchronous counterpart to `catalog_for_group` for Neo4j Session / sync Driver callers."""
    key = _catalog_cache_key(driver_or_session, group, database, cache_key)
    ttl = _catalog_ttl()
    wm_ttl = _catalog_watermark_ttl()
    now = time.monotonic()

    if ttl > 0:
        with _CATALOG_LOCK:
            entry = _ENTITY_CATALOG.get(key)
        if entry is not None and (now - entry.loaded_at) < ttl and (now - entry.checked_at) < wm_ttl:
            return entry.catalog

    with _sync_reload_lock(key):
        now = time.monotonic()
        with _CATALOG_LOCK:
            entry = _ENTITY_CATALOG.get(key)
        if ttl > 0 and entry is not None and (now - entry.loaded_at) < ttl and (now - entry.checked_at) < wm_ttl:
            return entry.catalog
        wm = _watermark_from_rows(_run_sync(driver_or_session, CATALOG_WATERMARK_QUERY, group, database))
        if entry is not None and now - entry.loaded_at < ttl and wm is not None and wm == entry.watermark:
            with _CATALOG_LOCK:
                if _ENTITY_CATALOG.get(key) is entry:
                    entry.checked_at = now
            return entry.catalog
        rows = _run_sync(driver_or_session, CATALOG_LOAD_QUERY, group, database)
        catalog = EntityCatalog.from_rows(rows)
        loaded = time.monotonic()
        _store_catalog(key, _CatalogEntry(catalog=catalog, watermark=wm, loaded_at=loaded, checked_at=loaded))
        return catalog


def _batch(values, label):
    if not isinstance(values, list) or not 1 <= len(values) <= MAX_BATCH:
        raise ValueError(f'Request between 1 and {MAX_BATCH} {label}.')
    if any(not isinstance(v, str) or not v.strip() for v in values):
        raise ValueError(f'{label} must be nonempty strings.')
    return list(dict.fromkeys(values))


async def resolve_nodes(driver, group, names):
    requested = _batch(names, 'names')
    if supports_catalog(driver):
        catalog = await catalog_for_group(driver, group)
        results = await asyncio.to_thread(catalog.resolve_nodes, requested)
    else:
        rows, _, _ = await driver.execute_query(
            owner.schema_text('UNWIND $names AS requested MATCH (n:Entity {group_id: $group}) '
            'WHERE (toLower(n.name) = toLower(requested) OR '
            'any(a IN coalesce(n.wary_aliases, []) WHERE toLower(a) = toLower(requested))) AND ') + published_node('n') + owner.schema_text(' '
            'RETURN requested, n.uuid AS uuid, n.name AS name, labels(n) AS labels, '
            'coalesce(n.wary_aliases, []) AS aliases, ')
            + PROPERTY_COLUMNS + owner.schema_text(', '
            'toLower(n.name) = toLower(requested) AS name_match, '
            '[a IN coalesce(n.wary_aliases, []) WHERE toLower(a) = toLower(requested)] AS matched_aliases '
            'ORDER BY requested, name, uuid'), group=group, names=requested, routing_='r')
        exact_by_req: dict[str, list[dict]] = {name: [] for name in requested}
        for row in rows:
            req = row['requested']
            if req not in exact_by_req:
                continue
            candidate = {k: row[k] for k in ('uuid', 'name', 'labels', 'aliases', 'matched_aliases')}
            candidate['attributes'] = _attributes(row)
            candidate['types'] = sorted(x for x in row['labels'] if x != 'Entity')
            candidate['match_basis'] = (['name'] if row['name_match'] else []) + (['alias'] if row['matched_aliases'] else [])
            exact_by_req[req].append(candidate)

        fold_name_cypher = _cypher_fold_expr('n.name')
        fold_alias_cypher = _cypher_fold_expr('a')
        miss_meta: dict[str, tuple[str, str, str]] = {}
        folded_keys_list: list[str] = []
        seen_fk: set[str] = set()
        for name in requested:
            if exact_by_req[name]:
                continue
            req_stripped = name.strip()
            req_low = req_stripped.lower()
            req_folded = _fold_lookup_key(req_stripped)
            miss_meta[name] = (req_stripped, req_low, req_folded)
            if _is_valid_folded_key(req_folded) and req_folded not in seen_fk:
                seen_fk.add(req_folded)
                folded_keys_list.append(req_folded)

        folded_by_key: dict[str, list[dict]] = {}
        if folded_keys_list:
            folded_rows, _, _ = await driver.execute_query(
                owner.schema_text(
                    'UNWIND $folded_keys AS folded '
                    'MATCH (n:Entity {group_id: $group}) '
                    f'WHERE ({fold_name_cypher} = folded OR '
                    f'any(a IN coalesce(n.wary_aliases, []) WHERE {fold_alias_cypher} = folded)) AND '
                ) + published_node('n') + owner.schema_text(
                    ' RETURN folded, n.uuid AS uuid, n.name AS name, labels(n) AS labels, '
                    'coalesce(n.wary_aliases, []) AS aliases, '
                ) + PROPERTY_COLUMNS + owner.schema_text(
                    f', {fold_name_cypher} = folded AS folded_name_match, '
                    f'[a IN coalesce(n.wary_aliases, []) WHERE {fold_alias_cypher} = folded] AS matched_aliases '
                    'ORDER BY folded, name, uuid'
                ),
                group=group, folded_keys=folded_keys_list, routing_='r',
            )
            for row in folded_rows:
                fk = row.get('folded')
                if not isinstance(fk, str):
                    continue
                matched_aliases = list(dict.fromkeys(row.get('matched_aliases') or []))
                folded_name_match = bool(row.get('folded_name_match'))
                if not folded_name_match and not matched_aliases:
                    continue
                labels = list(row.get('labels') or [])
                folded_by_key.setdefault(fk, []).append(dict(
                    uuid=row['uuid'],
                    name=row['name'],
                    labels=labels,
                    aliases=list(row.get('aliases') or []),
                    matched_aliases=matched_aliases,
                    attributes=_attributes(row),
                    types=sorted(x for x in labels if x != 'Entity'),
                    match_basis=(['folded_name'] if folded_name_match else []) + (['folded_alias'] if matched_aliases else []),
                ))
            for bucket in folded_by_key.values():
                bucket.sort(key=lambda m: (m['name'] or '', m['uuid'] or ''))

        near_cache: dict[tuple[str, str], list[dict]] = {}
        results = []
        for name in requested:
            matches = exact_by_req[name]
            near_matches: list[dict] = []
            if not matches:
                req_stripped, req_low, req_folded = miss_meta[name]
                if _is_valid_folded_key(req_folded):
                    folded_hits = folded_by_key.get(req_folded)
                    if folded_hits:
                        matches = [
                            dict(
                                m,
                                labels=list(m['labels']),
                                aliases=list(m['aliases']),
                                matched_aliases=list(m['matched_aliases']),
                                attributes=dict(m['attributes']),
                                types=list(m['types']),
                                match_basis=list(m['match_basis']),
                            )
                            for m in folded_hits
                        ]
                    else:
                        cache_key = (req_low, req_folded)
                        if cache_key not in near_cache:
                            if len(req_folded) == 3:
                                near_rows, _, _ = await driver.execute_query(
                                    owner.schema_text(
                                        'MATCH (n:Entity {group_id: $group}) '
                                        'WHERE (toLower(n.name) CONTAINS $req_low '
                                        'OR any(a IN coalesce(n.wary_aliases, []) WHERE toLower(a) CONTAINS $req_low)) '
                                        'AND '
                                    ) + published_node('n') + owner.schema_text(
                                        ' WITH n, '
                                        'CASE WHEN toLower(n.name) CONTAINS $req_low THEN 0 ELSE 1 END AS pre_rank '
                                        'ORDER BY pre_rank ASC, size(coalesce(n.name, "")) ASC, n.name ASC, n.uuid ASC '
                                        'LIMIT $pool '
                                        'RETURN n.uuid AS uuid, n.name AS name, labels(n) AS labels, '
                                        'coalesce(n.wary_aliases, []) AS aliases'
                                    ),
                                    group=group,
                                    req_low=req_low,
                                    pool=NEAR_MATCH_CYPHER_POOL,
                                    routing_='r',
                                )
                            else:
                                near_rows, _, _ = await driver.execute_query(
                                    owner.schema_text(
                                        'MATCH (n:Entity {group_id: $group}) '
                                        'WHERE (toLower(n.name) CONTAINS $req_low '
                                        'OR any(a IN coalesce(n.wary_aliases, []) WHERE toLower(a) CONTAINS $req_low) '
                                        f'OR {fold_name_cypher} STARTS WITH $folded '
                                        f'OR any(a IN coalesce(n.wary_aliases, []) WHERE {fold_alias_cypher} STARTS WITH $folded) '
                                        'OR ($allow_folded_contains AND ('
                                        f'{fold_name_cypher} CONTAINS $folded '
                                        f'OR any(a IN coalesce(n.wary_aliases, []) WHERE {fold_alias_cypher} CONTAINS $folded)))) '
                                        'AND '
                                    ) + published_node('n') + owner.schema_text(
                                        ' WITH n, '
                                        'CASE '
                                        'WHEN toLower(n.name) STARTS WITH $req_low THEN 0 '
                                        f'WHEN {fold_name_cypher} STARTS WITH $folded THEN 0 '
                                        'WHEN any(a IN coalesce(n.wary_aliases, []) WHERE toLower(a) STARTS WITH $req_low) THEN 1 '
                                        f'WHEN any(a IN coalesce(n.wary_aliases, []) WHERE {fold_alias_cypher} STARTS WITH $folded) THEN 1 '
                                        'WHEN toLower(n.name) CONTAINS $req_low OR any(a IN coalesce(n.wary_aliases, []) WHERE toLower(a) CONTAINS $req_low) THEN 2 '
                                        'ELSE 3 END AS rank '
                                        'ORDER BY rank ASC, size(coalesce(n.name, "")) ASC, n.name ASC, n.uuid ASC '
                                        'LIMIT $pool '
                                        'RETURN n.uuid AS uuid, n.name AS name, labels(n) AS labels, '
                                        'coalesce(n.wary_aliases, []) AS aliases'
                                    ),
                                    group=group,
                                    req_low=req_low,
                                    folded=req_folded,
                                    allow_folded_contains=len(req_folded) >= 5,
                                    pool=NEAR_MATCH_CYPHER_POOL,
                                    routing_='r',
                                )
                            near_cache[cache_key] = _rank_near_match_rows(
                                near_rows, req_stripped, req_low, req_folded, limit=NEAR_MATCH_LIMIT,
                            )
                        near_matches = [
                            dict(
                                n,
                                labels=list(n['labels']),
                                types=list(n['types']),
                                aliases=list(n['aliases']),
                                match_basis=list(n['match_basis']),
                            )
                            for n in near_cache[cache_key]
                        ]
            results.append(dict(requested=name, matches=matches, match_count=len(matches),
                                ambiguous=len(matches) > 1, truncated=False,
                                near_matches=near_matches))
    return dict(group=group, results=results, requested_count=len(names), unique_request_count=len(requested),
                batch_limit=MAX_BATCH,
                scope='case-insensitive whole stored name/alias equality with space/hyphen/underscore fallback and bounded near_matches on miss',
                limitations=['Matching is not session referent binding; no candidate is automatically selected.',
                             'near_matches are bounded lexical suggestions on miss, not resolved matches.'])


async def resolve_mentions(driver, group, texts):
    """Find whole stored names/aliases in bounded text; return every matching typed identity."""
    requested = _batch(texts, 'texts')
    if any(len(text) > 12000 for text in requested):
        raise ValueError('Each mention text is limited to 12000 characters.')
    if supports_catalog(driver):
        catalog = await catalog_for_group(driver, group)
        matches = catalog.resolve_mentions(requested)
    else:
        lowered = [text.lower() for text in requested]
        rows, _, _ = await driver.execute_query(
            owner.schema_text('MATCH (n:Entity {group_id: $group}) '
            'WHERE any(t IN $lowered WHERE (n.name IS NOT NULL AND n.name <> "" AND t CONTAINS toLower(n.name)) OR '
            'any(a IN coalesce(n.wary_aliases, []) WHERE a IS NOT NULL AND a <> "" AND t CONTAINS toLower(a))) AND ')
            + published_node('n') + owner.schema_text(' '
            'RETURN n.uuid AS uuid, n.name AS name, labels(n) AS labels, '
            'coalesce(n.wary_aliases, []) AS aliases, ')
            + PROPERTY_COLUMNS,
            group=group, lowered=lowered, routing_='r')
        matches = []
        for row in rows:
            names = [(row.get('name'), 'name')] + [(a, 'alias') for a in (row.get('aliases') or [])]
            found = []
            for name, basis in names:
                if not isinstance(name, str) or not name.strip():
                    continue
                needle = name.lower()
                targets = [(index, text) for index, (text, low) in enumerate(zip(requested, lowered)) if needle in low]
                if not targets:
                    continue
                pattern = _mention_pattern(name)
                for index, text in targets:
                    for hit in pattern.finditer(text):
                        found.append(dict(text_index=index, start=hit.start(), end=hit.end(),
                                          matched=hit.group(), stored=name, basis=basis))
            if found:
                found.sort(key=lambda x: (x['text_index'], x['start'], -(x['end'] - x['start']), x['stored']))
                matches.append(dict(uuid=row['uuid'], name=row['name'], labels=row['labels'],
                                    aliases=row.get('aliases') or [], attributes=_attributes(row),
                                    mentions=found))
        matches.sort(key=lambda x: (x['mentions'][0]['text_index'], x['mentions'][0]['start'],
                                    -(x['mentions'][0]['end'] - x['mentions'][0]['start']), x['name'], x['uuid']))
    return dict(group=group, matches=matches, unique_texts=requested,
                requested_count=len(texts), unique_request_count=len(requested),
                truncated=False, scope='case-insensitive stored name/alias matches at Unicode word boundaries',
                limitations=['Text matches are candidate identities, not session referent binding.',
                             'Database lowercase substring prefilter and Python Unicode boundaries may differ for some scripts.',
                             'Node catalog and later claim reads are separate snapshots.'])


async def get_node_links(driver, group, node_uuids, *, before=None, include_incoming_members=False):
    """Bounded outgoing assistant-family links, project placements, and reviewed containment links."""
    if type(include_incoming_members) is not bool:
        raise ValueError('include_incoming_members must be a boolean.')
    requested = _batch(node_uuids, 'node UUIDs')
    try:
        if any(str(UUID(v)) != v for v in requested):
            raise ValueError
    except (ValueError, AttributeError):
        raise ValueError('Node IDs must be canonical UUID strings.') from None
    if before is not None:
        before = normalize_before(before)
        return dict(group=group, links=[], requested_count=len(node_uuids), unique_request_count=len(requested),
                    withheld='Structural links have no source-time provenance; not used for historical cutoff.')
    rows, _, _ = await driver.execute_query(
        owner.schema_text('MATCH (a:Entity:Assistant {group_id: $group})-[r:VARIANT_OF]->'
        '(b:Entity:Assistant {group_id: $group}) '
        'WHERE a.uuid IN $uuids AND r.group_id = $group AND r.wary_contract = $contract '
        'RETURN a.uuid AS from_uuid, a.name AS from_name, labels(a) AS from_labels, '
        'r.uuid AS edge_uuid, b.uuid AS to_uuid, b.name AS to_name, labels(b) AS to_labels '
        'ORDER BY from_uuid, to_uuid, edge_uuid'), group=group, uuids=requested,
        contract=owner.contract('assistant-family'), routing_='r')
    links = [dict(from_node=dict(uuid=r['from_uuid'], name=r['from_name'], labels=r['from_labels']),
                  type='VARIANT_OF', edge_uuid=r['edge_uuid'],
                  to_node=dict(uuid=r['to_uuid'], name=r['to_name'], labels=r['to_labels']),
                  contract=owner.contract('assistant-family')) for r in rows]
    placements, _, _ = await driver.execute_query(
        owner.schema_text('MATCH (a:Entity {group_id: $group})-[e:RELATES_TO]->(b:Entity:Project {group_id: $group}) '
        'WHERE a.uuid IN $uuids AND NOT a:Person AND e.group_id = $group AND e.name = $kind '
        'AND e.wary_contract = $contract AND e.wary_committed = true AND e.wary_current = true AND e.invalid_at IS NULL '
        'RETURN a.uuid AS from_uuid, a.name AS from_name, labels(a) AS from_labels, e.uuid AS edge_uuid, '
        'b.uuid AS to_uuid, b.name AS to_name, labels(b) AS to_labels, e.wary_record AS cited_logical, '
        'e.wary_stance AS stance, e.wary_uncertainty AS uncertainty, e.wary_evidence AS evidence '
        'ORDER BY from_uuid, to_uuid, edge_uuid'), group=group, uuids=requested,
        kind='PART_OF', contract=owner.contract('project'), routing_='r')
    for row in placements:
        links.append(dict(from_node=dict(uuid=row['from_uuid'], name=row['from_name'], labels=row['from_labels']),
                          type='PART_OF', edge_uuid=row['edge_uuid'],
                          to_node=dict(uuid=row['to_uuid'], name=row['to_name'], labels=row['to_labels']),
                          contract=owner.contract('project'), cited_logical=row['cited_logical'], stance=row['stance'],
                          uncertainty=row['uncertainty'], evidence=row['evidence']))
    incoming_members, incoming_counts = [], {}
    if include_incoming_members:
        count_rows, _, _ = await driver.execute_query(
            owner.schema_text('MATCH (a:Entity {group_id: $group})-[e:RELATES_TO]->(b:Entity:Project {group_id: $group}) '
            'WHERE b.uuid IN $uuids AND NOT a:Person AND e.group_id = $group AND e.name = $kind '
            'AND e.wary_contract = $contract AND e.wary_committed = true AND e.wary_current = true AND e.invalid_at IS NULL '
            'RETURN b.uuid AS to_uuid, count(DISTINCT a.uuid) AS member_count'),
            group=group, uuids=requested, kind='PART_OF', contract=owner.contract('project'), routing_='r')
        incoming_counts = {r['to_uuid']: r['member_count'] for r in count_rows}
        member_rows, _, _ = await driver.execute_query(
            owner.schema_text('MATCH (a:Entity {group_id: $group})-[e:RELATES_TO]->(b:Entity:Project {group_id: $group}) '
            'WHERE b.uuid IN $uuids AND NOT a:Person AND e.group_id = $group AND e.name = $kind '
            'AND e.wary_contract = $contract AND e.wary_committed = true AND e.wary_current = true AND e.invalid_at IS NULL '
            'WITH b.uuid AS to_uuid, b.name AS to_name, labels(b) AS to_labels, '
            'a.uuid AS from_uuid, a.name AS from_name, labels(a) AS from_labels, a.wary_scope AS from_scope, '
            'collect(e.uuid)[0] AS edge_uuid, '
            'CASE WHEN a:Project THEN 0 WHEN a:Topic THEN 1 WHEN a:Event THEN 2 ELSE 3 END AS rank '
            'ORDER BY to_uuid, rank, from_name, from_uuid '
            'WITH to_uuid, collect({from_uuid: from_uuid, from_name: from_name, from_labels: from_labels, '
            'from_scope: from_scope, to_uuid: to_uuid, to_name: to_name, to_labels: to_labels, edge_uuid: edge_uuid})[0..30] AS rows '
            'UNWIND rows AS row RETURN row'),
            group=group, uuids=requested, kind='PART_OF', contract=owner.contract('project'), routing_='r')
        for r in member_rows:
            row = r['row']
            incoming_members.append(dict(
                from_node=dict(uuid=row['from_uuid'], name=row['from_name'], labels=row['from_labels'], scope=row.get('from_scope')),
                type='PART_OF', edge_uuid=row['edge_uuid'],
                to_node=dict(uuid=row['to_uuid'], name=row['to_name'], labels=row['to_labels']),
                contract=owner.contract('project'), navigation_direction='incoming'))
    _struct_cols = owner.schema_text(
        'RETURN a.uuid AS from_uuid, a.name AS from_name, labels(a) AS from_labels, e.uuid AS edge_uuid, '
        'b.uuid AS to_uuid, b.name AS to_name, labels(b) AS to_labels, e.fact AS fact, '
        'e.wary_review AS review, e.wary_reviewer AS reviewer, e.wary_operation_id AS operation_id, '
        'e.wary_operation_digest AS operation_digest, '
        'e.wary_committed AS committed, e.wary_current AS current, e.wary_source_time_known AS source_time_known, '
        'e.invalid_at AS invalid_at, '
        'e.wary_uncertainty AS uncertainty, e.wary_evidence AS evidence'
    )
    _struct_filter = owner.schema_text(
        'AND NOT a:Person AND NOT b:Person AND e.group_id = $group AND e.name = $kind '
        'AND e.wary_contract = $contract '
    )
    structural, _, _ = await driver.execute_query(
        'MATCH (a:Entity {group_id: $group})-[e:RELATES_TO]->(b:Entity {group_id: $group}) '
        'WHERE a.uuid IN $uuids ' + _struct_filter + _struct_cols + ' '
        'UNION '
        'MATCH (a:Entity {group_id: $group})-[e:RELATES_TO]->(b:Entity {group_id: $group}) '
        'WHERE b.uuid IN $uuids ' + _struct_filter + _struct_cols,
        group=group, uuids=requested,
        kind='PART_OF', contract=owner.contract('concept-correspondence-1'), routing_='r')
    structural = sorted(
        structural,
        key=lambda r: (str(r.get('from_uuid') or ''), str(r.get('to_uuid') or ''), str(r.get('edge_uuid') or '')),
    )
    anomalies, excluded = [], []
    for row in structural:
        if row.get('committed') is False or row.get('current') is False:
            excluded.append(dict(edge_uuid=row.get('edge_uuid'), reason='uncommitted or noncurrent'))
            continue
        if (row.get('review') != 'reviewed structural relationship' or row.get('committed') is not True or
                row.get('current') is not True or row.get('source_time_known') is not False or
                row.get('invalid_at') is not None):
            anomalies.append(dict(edge_uuid=row.get('edge_uuid'), reason='reviewed structural edge has invalid state markers'))
            continue
        try:
            evidence = json.loads(row['evidence'])
            both_artifacts = 'Artifact' in row['from_labels'] and 'Artifact' in row['to_labels']
            if (not isinstance(evidence, dict) or not isinstance(evidence.get('native_references'), list)
                    or not evidence['native_references'] or not isinstance(evidence.get('structural_witnesses'), list)
                    or (both_artifacts and not evidence['structural_witnesses'])
                    or (not both_artifacts and not ({'Project', 'Topic'} & set(row['to_labels'])))):
                raise ValueError('missing source witnesses')
            for ref in evidence['native_references']:
                if not isinstance(ref, dict) or any(not isinstance(ref.get(k), str) or not ref[k].strip()
                                                    for k in ('source_ref', 'native_id', 'role', 'quote', 'source_digest')):
                    raise ValueError('invalid native reference')
                if (type(ref.get('start')) is not int or type(ref.get('end')) is not int or ref['start'] < 0 or
                        ref['end'] <= ref['start'] or ref['end'] - ref['start'] != len(ref['quote']) or
                        not re.fullmatch(r'[0-9a-f]{64}', ref['source_digest'])):
                    raise ValueError('invalid native character span')
            for ref in evidence['structural_witnesses']:
                if not isinstance(ref, dict) or any(not isinstance(ref.get(k), str) or not ref[k].strip()
                                                    for k in ('source_path', 'sha256', 'locator', 'quote', 'role')):
                    raise ValueError('invalid structural witness')
                if (ref['role'] != 'imported_page_navigation' or type(ref.get('start')) is not int or
                        type(ref.get('end')) is not int or ref['start'] < 0 or ref['end'] <= ref['start'] or
                        ref['end'] - ref['start'] != len(ref['quote']) or not re.fullmatch(r'[0-9a-f]{64}', ref['sha256'])):
                    raise ValueError('invalid structural character span')
            if any(not isinstance(row.get(k), str) or not row[k].strip() for k in ('reviewer', 'operation_id', 'operation_digest')):
                raise ValueError('missing review metadata')
        except (KeyError, TypeError, ValueError):
            anomalies.append(dict(edge_uuid=row.get('edge_uuid'), reason='reviewed structural edge has invalid evidence'))
            continue
        start = dict(uuid=row['from_uuid'], name=row['from_name'], labels=row['from_labels'])
        end = dict(uuid=row['to_uuid'], name=row['to_name'], labels=row['to_labels'])
        for origin, destination, direction in ((start, end, 'outgoing'), (end, start, 'incoming')):
            if origin['uuid'] in requested:
                links.append(dict(from_node=start, to_node=end, type='PART_OF', edge_uuid=row['edge_uuid'],
                                  contract=owner.contract('concept-correspondence-1'), navigation_from=origin,
                                  navigation_to=destination, navigation_direction=direction, fact=row['fact'],
                                  review=row['review'], reviewer=row['reviewer'], operation_id=row['operation_id'],
                                  operation_digest=row['operation_digest'], uncertainty=row['uncertainty'],
                                  evidence=evidence))
    from wary.graph import records
    bridge_contract = owner.contract('librarian-bridge')
    bridge_kinds = list(records.BRIDGE_KINDS)
    _bridge_cols = owner.schema_text(
        'RETURN a.uuid AS from_uuid, a.name AS from_name, labels(a) AS from_labels, e.uuid AS edge_uuid, '
        'b.uuid AS to_uuid, b.name AS to_name, labels(b) AS to_labels, e.name AS predicate, e.fact AS fact, '
        'e.wary_contract AS contract, e.wary_stance AS stance, e.wary_review AS review, '
        'e.wary_reviewed_by AS reviewed_by, e.wary_reviewed_at AS reviewed_at, '
        'e.wary_committed AS committed, e.wary_current AS current, '
        'e.wary_source_time_known AS source_time_known, e.invalid_at AS invalid_at, '
        'e.wary_uncertainty AS uncertainty, e.wary_evidence AS evidence, '
        'coalesce(e.episodes, []) AS episodes'
    )
    _bridge_filter = (
        owner.schema_text(
            'AND a.uuid <> b.uuid '
            'AND NOT a:Person AND NOT b:Person '
            'AND NOT a:User AND NOT b:User '
            'AND NOT a:Actor AND NOT b:Actor '
            'AND e.group_id = $group '
            'AND e.wary_contract = $bridge_contract '
            'AND e.name IN $bridge_kinds '
            'AND e.wary_committed = true '
            'AND e.wary_current = true '
            'AND e.wary_source_time_known = false '
            'AND e.invalid_at IS NULL '
            "AND e.wary_stance = 'reviewed' "
            "AND coalesce(trim(e.wary_reviewed_by), '') <> '' "
            'AND size(coalesce(e.episodes, [])) > 0 '
        )
        + 'AND ' + published_node('a') + ' AND ' + published_node('b') + ' AND ' + published_edge('e') + ' '
    )
    bridges, _, _ = await driver.execute_query(
        'MATCH (a:Entity {group_id: $group})-[e:RELATES_TO]->(b:Entity {group_id: $group}) '
        'WHERE a.uuid IN $uuids ' + _bridge_filter + _bridge_cols + ' '
        'UNION '
        'MATCH (a:Entity {group_id: $group})-[e:RELATES_TO]->(b:Entity {group_id: $group}) '
        'WHERE b.uuid IN $uuids ' + _bridge_filter + _bridge_cols,
        group=group, uuids=requested,
        bridge_contract=bridge_contract, bridge_kinds=bridge_kinds, routing_='r')
    bridges = sorted(
        (dict(r) for r in bridges),
        key=lambda r: (
            str(r.get('from_uuid') or ''),
            str(r.get('to_uuid') or ''),
            str(r.get('predicate') or r.get('name') or ''),
            str(r.get('edge_uuid') or ''),
        ),
    )
    forbidden_bridge_labels = frozenset({'Person', 'User', 'Actor'})
    seen_bridge_edges: set[str] = set()
    for row in bridges:
        edge_uid = row.get('edge_uuid')
        if isinstance(edge_uid, str) and edge_uid.strip() and edge_uid in seen_bridge_edges:
            continue
        if row.get('committed') is False or row.get('current') is False:
            excluded.append(dict(edge_uuid=edge_uid, reason='uncommitted or noncurrent'))
            continue
        predicate = row.get('predicate') or row.get('name')
        from_labels = list(row.get('from_labels') or [])
        to_labels = list(row.get('to_labels') or [])
        row_contract = row.get('contract')
        if (
            not isinstance(edge_uid, str)
            or not edge_uid.strip()
            or row_contract != bridge_contract
            or predicate not in records.BRIDGE_KINDS
            or not isinstance(row.get('from_uuid'), str)
            or not row['from_uuid'].strip()
            or not isinstance(row.get('to_uuid'), str)
            or not row['to_uuid'].strip()
            or row['from_uuid'] == row['to_uuid']
            or (forbidden_bridge_labels & set(from_labels))
            or (forbidden_bridge_labels & set(to_labels))
            or row.get('committed') is not True
            or row.get('current') is not True
            or row.get('source_time_known') is not False
            or row.get('invalid_at') is not None
            or row.get('stance') != 'reviewed'
            or not isinstance(row.get('reviewed_by'), str)
            or not row['reviewed_by'].strip()
        ):
            anomalies.append(dict(edge_uuid=edge_uid, reason='reviewed structural bridge has invalid state markers'))
            continue
        try:
            raw_ev = row.get('evidence')
            evidence = json.loads(raw_ev) if isinstance(raw_ev, str) else raw_ev
            if not isinstance(evidence, dict):
                raise ValueError('missing bridge evidence')
            ev_uuids = evidence.get('evidence_uuids')
            if (
                not isinstance(ev_uuids, list)
                or not ev_uuids
                or any(not isinstance(u, str) or str(UUID(u)) != u for u in ev_uuids)
            ):
                raise ValueError('invalid bridge evidence_uuids')
            episodes = row.get('episodes')
            if (
                not isinstance(episodes, list)
                or not episodes
                or any(not isinstance(u, str) or str(UUID(u)) != u for u in episodes)
            ):
                raise ValueError('invalid bridge episodes')
            if not set(ev_uuids).issubset(set(episodes)):
                raise ValueError('bridge evidence_uuids must be subset of episodes')
        except (KeyError, TypeError, ValueError):
            anomalies.append(dict(edge_uuid=edge_uid, reason='reviewed structural bridge has invalid evidence'))
            continue
        seen_bridge_edges.add(edge_uid)
        start = dict(uuid=row['from_uuid'], name=row.get('from_name'), labels=from_labels)
        end = dict(uuid=row['to_uuid'], name=row.get('to_name'), labels=to_labels)
        for origin, destination, direction in ((start, end, 'outgoing'), (end, start, 'incoming')):
            if origin['uuid'] in requested:
                links.append(dict(
                    from_node=start,
                    to_node=end,
                    type=predicate,
                    predicate=predicate,
                    relation=predicate,
                    edge_uuid=edge_uid,
                    contract=bridge_contract,
                    navigation_from=origin,
                    navigation_to=destination,
                    navigation_direction=direction,
                    fact=row.get('fact'),
                    committed=True,
                    current=True,
                    source_time_known=False,
                    invalid_at=None,
                    stance=row.get('stance'),
                    review=row.get('review'),
                    reviewed_by=row['reviewed_by'].strip(),
                    reviewed_at=row.get('reviewed_at'),
                    uncertainty=row.get('uncertainty'),
                    evidence=evidence,
                    episodes=list(episodes),
                ))
    out = dict(group=group, links=links, anomalies=anomalies, excluded=excluded,
               requested_count=len(node_uuids), unique_request_count=len(requested),
               limitations=['VARIANT_OF links carry no source quotation or source-time currentness.',
                            owner.schema_text('wary-project PART_OF is an unreviewed placement hypothesis, not record ownership or adoption.'),
                            'Reviewed PART_OF and structural bridge links support navigation in either direction; edge direction is unchanged.',
                            'Only the listed VARIANT_OF, PART_OF, and reviewed structural bridge contracts are read.'])
    if include_incoming_members:
        out.update(incoming_members=incoming_members, incoming_member_counts=incoming_counts)
    return out


async def get_node_claims(driver, group, node_uuids, *, kinds=None, limit_per_node=10,
                          history=False, before=None, group_assertions=False, after=None,
                          include_outgoing=False):
    from wary.graph import records
    from wary.recall import canonical_search, supersession
    from graphiti_core.edges import get_entity_edge_from_record
    from graphiti_core.models.edges.edge_db_queries import get_entity_edge_return_query

    def _edge_return_no_embedding(provider) -> str:
        return get_entity_edge_return_query(provider).replace(
            'properties(e) AS attributes',
            'e{.*, fact_embedding: null} AS attributes',
        )

    requested = _batch(node_uuids, 'node UUIDs')
    try:
        if any(str(UUID(v)) != v for v in requested):
            raise ValueError
    except (ValueError, AttributeError):
        raise ValueError('Node IDs must be canonical UUID strings.') from None
    if type(limit_per_node) is not int or not 1 <= limit_per_node <= 50:
        raise ValueError('Limit per node must be an integer between 1 and 50.')
    if type(history) is not bool or type(group_assertions) is not bool or type(include_outgoing) is not bool:
        raise ValueError('history, group_assertions and include_outgoing must be booleans.')
    if after is not None:
        if len(requested) != 1 or group_assertions or not isinstance(after, dict) or set(after) != {'valid_at', 'uuid'}:
            raise ValueError('After requires one node, ungrouped reads, and valid_at/uuid cursor fields.')
        try:
            if str(UUID(after['uuid'])) != after['uuid']:
                raise ValueError
            if after['valid_at'] is not None and datetime.fromisoformat(after['valid_at'].replace('Z', '+00:00')).utcoffset() is None:
                raise ValueError
        except (TypeError, ValueError, AttributeError):
            raise ValueError('After requires a canonical edge UUID and timezone-aware source time or null.') from None
    allowed = records.LIBRARIAN_KINDS
    if kinds is None:
        selected = list(DEFAULT_KINDS)
    elif not isinstance(kinds, list) or not kinds or any(not isinstance(k, str) or k not in allowed for k in kinds):
        raise ValueError(f'Kinds must be a nonempty list drawn from {", ".join(allowed)}.')
    else:
        selected = list(dict.fromkeys(kinds))
    if before is not None:
        before = normalize_before(before)
    nodes, _, _ = await driver.execute_query(
        'MATCH (n:Entity {group_id: $group}) WHERE n.uuid IN $uuids AND ' + published_node('n') + owner.schema_text(' '
        'RETURN n.uuid AS uuid, n.name AS name, labels(n) AS labels, coalesce(n.wary_aliases, []) AS aliases, '
        'n.wary_scope AS scope, n.wary_contract AS contract, n.wary_artifact_kind AS artifact_kind, '
        'COUNT { MATCH (:ArtifactPassage {group_id: $group})-[:PASSAGE_OF]->(n) } + '
        'COUNT { MATCH (:ArticlePassage {group_id: $group})-[:PASSAGE_OF]->(n) } AS passages, '
        'COUNT { MATCH (n)-[:ARTIFACT_IN {group_id: $group}]->(:Episodic {group_id: $group}) } AS artifact_in'),
        group=group, uuids=requested, routing_='r')
    artifact_contract = owner.contract('artifact')
    found = {}
    for row in nodes:
        d = dict(row)
        node_info = {k: d[k] for k in ('uuid', 'name', 'labels', 'aliases', 'scope') if k in d}
        contract = d.get('contract')
        artifact_kind = d.get('artifact_kind')
        passages = int(d.get('passages') or 0)
        artifact_in = int(d.get('artifact_in') or 0)
        if contract == artifact_contract or artifact_kind or passages > 0 or artifact_in > 0:
            if contract:
                node_info['contract'] = contract
            if artifact_kind:
                node_info['artifact_kind'] = artifact_kind
            if passages > 0:
                node_info['passages'] = passages
            if artifact_in > 0:
                node_info['artifact_in'] = artifact_in
        found[d['uuid']] = node_info
    results = []
    for uid in requested:
        result = dict(node_uuid=uid, available=uid in found, node=found.get(uid))
        if uid not in found:
            results.append(dict(result, eligible_leaf_count=None, returned_unit_count=0, truncated=False,
                                **({'assertions': []} if group_assertions else {'claims': []})))
            continue
        claim_kinds = [kind for kind in selected if kind != 'PART_OF']
        rows, _, _ = await driver.execute_query(
            'MATCH (:Entity)-[e:RELATES_TO]->(subject:Entity {group_id: $group, uuid: $subject_uuid}) WHERE ' +
            canonical_search.eligibility(history=history) +
            ' AND e.name IN $kinds RETURN ' +
            _edge_return_no_embedding(driver.provider) +
            ' ORDER BY CASE WHEN e.valid_at IS NULL THEN 1 ELSE 0 END ASC, e.valid_at DESC, e.uuid ASC',
            group=group, contracts=list(records.SERVED), kind=None,
            kinds=claim_kinds, history=history,
            before=before, subject_uuid=uid, routing_='r')
        leaves = [records.claim(get_entity_edge_from_record(row, driver.provider)) for row in rows]
        if not history:
            leaves = [leaf for leaf in leaves if not supersession.is_actively_superseded(leaf.get('relations'), before=before)]
            if claim_kinds:
                replaced_rows, _, _ = await driver.execute_query(
                    'MATCH (:Entity)-[e:RELATES_TO]->(subject:Entity {group_id: $group, uuid: $subject_uuid}) WHERE '
                    + canonical_search.superseded_probe_eligibility()
                    + owner.schema_text(' RETURN e.wary_logical_id AS logical, e.wary_relations AS relations'),
                    group=group, contracts=list(records.SERVED), before=before, subject_uuid=uid, routing_='r',
                )
                if replaced_rows:
                    seeds = [(_row_field(row, 'logical'), _row_field(row, 'relations')) for row in replaced_rows]
                    existing_logicals = {leaf.get('logical') for leaf in leaves if leaf.get('logical')}
                    existing_uuids = {leaf.get('uuid') for leaf in leaves if leaf.get('uuid')}
                    followed_edges, _ = await canonical_search.resolve_replacement_chain(
                        driver,
                        group,
                        seeds,
                        contracts=records.SERVED,
                        kinds=claim_kinds,
                        before=before,
                        existing_logicals=existing_logicals,
                        existing_uuids=existing_uuids,
                    )
                    if followed_edges:
                        for edge in followed_edges:
                            leaf = records.claim(edge)
                            leaf['superseded_match'] = True
                            leaves.append(leaf)
                        leaves.sort(key=lambda item: (
                            (dt := supersession.parse_instant(item.get('valid_at'))) is None,
                            -dt.timestamp() if dt is not None else 0.0,
                            str(item.get('uuid') or ''),
                        ))
        if not leaves and 'PART_OF' in selected and 'Project' in found[uid]['labels']:
            # An incoming project placement names the member and cites that member's
            # record. Retrieve its native evidence; the placement summary is not a quote.
            placements, _, _ = await driver.execute_query(
                owner.schema_text('MATCH (member:Entity {group_id:$group})-[e:RELATES_TO]->'
                '(project:Entity:Project {group_id:$group,uuid:$subject_uuid}) '
                'WHERE e.name = "PART_OF" AND e.wary_contract = "wary-project" '
                'AND e.group_id = $group AND e.wary_committed = true AND e.wary_current = true AND e.invalid_at IS NULL '
                f'AND ($before IS NOT NULL OR {supersession.suspended_by_exclusion_cypher("e")}) '
                'AND ($before IS NULL OR e.valid_at < datetime($before)) '
                'MATCH (:Entity)-[w:RELATES_TO]->(member) WHERE w.wary_logical_id = e.wary_record '
                'AND w.group_id = $group AND w.wary_committed = true AND w.wary_current = true AND w.invalid_at IS NULL '
                f'AND ($before IS NOT NULL OR {supersession.suspended_by_exclusion_cypher("w")}) '
                'AND ($before IS NULL OR w.valid_at < datetime($before)) '
                'WITH e, member, collect(w) AS witnesses WHERE size(witnesses) = 1 '
                'WITH e, member, witnesses[0] AS w RETURN ') + _edge_return_no_embedding(driver.provider) +
                owner.schema_text(', member.uuid AS member_uuid, w.uuid AS witness_uuid, w.wary_evidence AS witness_evidence, '
                'w.wary_relations AS witness_relations, '
                'coalesce(w.wary_source_ref, w.wary_world_source) AS witness_source '
                'ORDER BY e.valid_at DESC, e.uuid ASC'),
                group=group, subject_uuid=uid, before=before, routing_='r')
            for row in placements:
                leaf = records.claim(get_entity_edge_from_record(row, driver.provider))
                if not history and (
                    supersession.is_actively_superseded(leaf.get('relations'), before=before)
                    or supersession.is_actively_superseded(_row_field(row, 'witness_relations'), before=before)
                ):
                    continue
                leaf['evidence'] = [dict(anchor, verbatim=anchor.get('match') == 'exact')
                                    for anchor in json.loads(row['witness_evidence'] or '[]')]
                leaf['source_ref'] = row['witness_source'] or leaf['source_ref']
                leaf['membership_source'] = dict(member_uuid=row['member_uuid'], record_uuid=row['witness_uuid'])
                leaves.append(leaf)
        if include_outgoing and not group_assertions and not leaves:
            out_rows, _, _ = await driver.execute_query(
                'MATCH (subject:Entity {group_id: $group, uuid: $subject_uuid})-[e:RELATES_TO]->(:Entity) WHERE ' +
                canonical_search.eligibility(history=history) +
                ' AND e.name IN $kinds RETURN ' +
                _edge_return_no_embedding(driver.provider) +
                ' ORDER BY CASE WHEN e.valid_at IS NULL THEN 1 ELSE 0 END ASC, e.valid_at DESC, e.uuid ASC',
                group=group, contracts=list(records.SERVED), kind=None,
                kinds=[*selected, 'PART_OF'] if kinds is None else selected, history=history,
                before=before, subject_uuid=uid, routing_='r')
            for row in out_rows:
                leaf = records.claim(get_entity_edge_from_record(row, driver.provider))
                if not history and supersession.is_actively_superseded(leaf.get('relations'), before=before):
                    continue
                leaf['direction'] = 'outgoing'
                leaves.append(leaf)
            if not leaves:
                mentions, _, _ = await driver.execute_query(
                    owner.schema_text('MATCH (ep:Episodic {group_id:$group})-[m:MENTIONS {group_id:$group}]->'
                    '(n:Entity {group_id:$group,uuid:$subject_uuid}) '
                    'WHERE coalesce(m.wary_committed,true) AND ($before IS NULL OR ep.valid_at < datetime($before)) AND ') + published_episode('ep') + owner.schema_text(' '
                    'RETURN ep.uuid AS episode, toString(ep.valid_at) AS valid_at, ep.wary_source_ref AS source_ref '
                    'ORDER BY ep.valid_at DESC, ep.uuid ASC LIMIT 5'),
                    group=group, subject_uuid=uid, before=before, routing_='r')
                result['mention_episodes'] = [dict(row) for row in mentions]
        if group_assertions:
            from wary.graph import assertion_reader
            grouped = await assertion_reader.read_grouped(
                driver, group, leaves, contracts=records.SERVED, render=records.claim,
                limit=limit_per_node, history=history, before=before, kinds=selected, subject_uuid=uid,
                candidate_window=max(1, len(leaves)))
            # This endpoint enumerates the exact eligible subject population, not
            # the finite text-search candidate window described by the assembler.
            count = grouped['counts']['units_before_limit']
            result.update(assertions=grouped['assertions'], counts=grouped['counts'], eligible_assertion_unit_count=count)
            returned = len(grouped['assertions'])
        else:
            count = len(leaves)
            start = 0
            if after is not None:
                positions = [i for i, leaf in enumerate(leaves)
                             if leaf.get('uuid') == after['uuid'] and leaf.get('valid_at') == after['valid_at']]
                if len(positions) != 1:
                    raise ValueError('Cursor record is no longer in the eligible subject population; restart paging.')
                start = positions[0] + 1
            result['claims'] = leaves[start:start + limit_per_node]
            returned = len(result['claims'])
            count = len(leaves) - start
            if returned and count > returned:
                last = result['claims'][-1]
                result['next_cursor'] = dict(valid_at=last.get('valid_at'), uuid=last['uuid'])
        result.update(eligible_leaf_count=len(leaves), returned_unit_count=returned,
                      eligible_leaf_count_basis='candidate query before hydration; separate read snapshot',
                      count_unit='assertion units' if group_assertions else 'leaves', truncated=count > returned)
        results.append(result)
    return dict(group=group, results=results, kinds=selected, limit_per_node=limit_per_node,
                history=history, before=before, group_assertions=group_assertions, ordering=ORDERING,
                batch_limit=MAX_BATCH, requested_count=len(node_uuids), unique_request_count=len(requested),
                limitations=['Node metadata, candidates and group hydration are separate read queries, not an atomic snapshot.',
                             'A cursor resumes only while its exact row remains eligible; pages are not an atomic snapshot.',
                             'Cutoff/history concern source-time eligibility, not historical ingestion state.',
                             'Exact TARGET subject membership is distinct from project ownership or PART_OF.'])
