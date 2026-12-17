"""Serve the configured Wary Engine group over read-only MCP with Wary Engine's memory model.

Writes reach the graph only through offline admission and ingestion (`wary ingest`),
which applies source admission, holdouts and Scrub. This server builds an isolated
MCPServer directly over graphiti_core, registers only the allowlisted Graphiti read
tools alongside Wary Engine's read tools, and verifies via restrict() that zero write
tools are exposed.

    wary serve --config config/wary.yaml ...
"""

import asyncio
import hashlib
import importlib
import importlib.util
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID
from typing import Annotated

from pydantic import Field

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner

from wary.extract import memory_model
from wary.recall.node_reads import episode_before as _episode_before, normalize_before, published_episode, published_edge, published_node
from wary.extract import runtime_profile

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:
    from mcp.server.fastmcp import FastMCP as MCPServer
from mcp.types import ToolAnnotations

def _has_optional_module(dotted: str) -> bool:
    try:
        if importlib.util.find_spec(dotted) is not None:
            return True
    except (ModuleNotFoundError, ValueError):
        pass
    candidate = owner.CODE_ROOT.joinpath(*dotted.split('.'))
    return candidate.with_suffix('.py').is_file() or (candidate / '__init__.py').is_file()


def _notes_enabled() -> bool:
    return _has_optional_module('wary.intake.phone_notes')


def _artifacts_enabled() -> bool:
    return (
        _has_optional_module('wary.intake.note_projection')
        or owner.has_optional_extension('artifacts')
    )


TOOL_PROFILES = ("core", "full")
DEFAULT_TOOL_PROFILE = "core"


def resolve_tool_profile(server=None, tool_profile: str | None = None) -> str:
    """Resolve and validate the MCP tool profile (`core` default or `full`)."""
    raw = tool_profile
    if raw is None and server is not None:
        raw = getattr(getattr(getattr(server, "config", None), "server", None), "tool_profile", None)
    if raw is None:
        raw = owner.env("MCP_TOOL_PROFILE") or DEFAULT_TOOL_PROFILE
    profile = str(raw).strip().lower()
    if profile not in TOOL_PROFILES:
        raise ValueError(f"Unsupported MCP tool_profile {raw!r}; expected one of {', '.join(TOOL_PROFILES)}")
    return profile


def _build_mcp_instructions(
    *,
    artifacts_enabled: bool | None = None,
    notes_enabled: bool | None = None,
    tool_profile: str | None = None,
) -> str:
    if artifacts_enabled is None:
        artifacts_enabled = _artifacts_enabled()
    if notes_enabled is None:
        notes_enabled = _notes_enabled()
    profile = resolve_tool_profile(tool_profile=tool_profile)
    lines = [
        "Read-only Wary Engine temporal memory graph pinned to one group (zero write/delete tools).",
        "",
        "Lookup order:",
        "- Claims & wording: search_claims (semantic + reranked claims with authorship, adoption, evidence UUIDs) and search_episodes (BM25 verbatim source turns).",
        "- Known subject: resolve_nodes -> get_node_claims (defaults to DECISION/CORRECTION/REQUIREMENT); resolve_mentions finds stored names in text; get_node_links reads containment/project edges.",
        "- Source context: get_source_windows (position='around'|'tail'|'head') for bounded neighboring turns; get_source_episodes for complete verbatim text.",
        "- Inventories & audits: inspect_graph (view='projects'|'dossier'|...) or prepared_view (topic inventory).",
    ]
    if artifacts_enabled and notes_enabled:
        lines.append(
            "- Artifacts & notes: search_artifacts (chat artifacts, uploads, notes); get_note pages an admitted standalone note by work UUID (carry projection token)."
        )
    elif artifacts_enabled:
        lines.append("- Artifacts: search_artifacts (indexed chat artifacts and uploads).")
    if profile == "full":
        lines.append(
            "- Legacy Graphiti reads (full profile): search_nodes, search_memory_facts, get_entity_edge, get_episodes, get_episode_entities."
        )
    lines.append(
        "Guardrails: separate owner decisions from assistant proposals and derived claims; verify material quotes in source episodes; uninvalidated records are not automatically current truth or owner adoption."
    )
    return "\n".join(lines)


MCP_INSTRUCTIONS = _build_mcp_instructions()

READ_ONLY_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)

_FINGERPRINT_FILES = (
    Path(__file__).resolve(),
    Path(__file__).resolve().with_name("node_reads.py"),
    Path(__file__).resolve().with_name("prepared_view.py"),
    Path(__file__).resolve().with_name("canonical_search.py"),
    Path(__file__).resolve().with_name("graph_health.py"),
    Path(__file__).resolve().parents[1] / "graph" / "records.py",
)


def code_fingerprint() -> str:
    """Short deterministic SHA-256 over core recall/serve modules on disk for stale-daemon detection."""
    digest = hashlib.sha256()
    paths = list(_FINGERPRINT_FILES)
    opt_artifacts = Path(__file__).resolve().with_name('artifact_search.py')
    if opt_artifacts.is_file():
        paths.append(opt_artifacts)
    for path in paths:
        digest.update(path.name.encode('utf-8') + b'\x00')
        try:
            digest.update(path.read_bytes())
        except OSError:
            digest.update(b'<missing>')
        digest.update(b'\x00')
    return digest.hexdigest()[:16]


_STARTUP_FINGERPRINT = code_fingerprint()
_STARTED_AT = datetime.now(timezone.utc).isoformat()

GraphitiConfig = runtime_profile.GraphitiConfig
GraphitiService = runtime_profile.GraphitiService
config: GraphitiConfig | None = None
graphiti_service: GraphitiService | None = None
mcp = MCPServer("Wary Engine Read-Only MCP", instructions=MCP_INSTRUCTIONS)


def health_payload(server=None) -> dict:
    """Structured live-surface parity payload for /health and stale-daemon verification."""
    target = sys.modules[__name__] if server is None else server
    cfg = getattr(target, "config", None)
    group = getattr(getattr(cfg, "graphiti", None), "group_id", None)
    neo4j_cfg = getattr(getattr(getattr(cfg, "database", None), "providers", None), "neo4j", None)
    database = getattr(neo4j_cfg, "database", None)
    tool_names = sorted(tool.name for tool in target.mcp._tool_manager.list_tools())
    instructions = getattr(target.mcp, "instructions", None) or ""
    from wary.recall import node_reads
    svc = getattr(target, "graphiti_service", None)
    driver = getattr(getattr(svc, "client", None), "driver", None)
    bound_database = getattr(driver, "_database", None)
    if isinstance(bound_database, str) and bound_database:
        database = bound_database
    catalog_enabled = (
        node_reads.supports_catalog(driver) if driver is not None
        else owner.env("ENTITY_CATALOG", "on").strip().lower() not in ("0", "false", "off", "no")
    )
    cache_needed = catalog_enabled and node_reads._catalog_ttl() > 0
    count = (node_reads.cached_entity_count(driver, group, database=database)
             if cache_needed and driver is not None and group else None)
    catalog_ready = not cache_needed or count is not None
    recall = getattr(svc, "recall_readiness", None)
    if recall:
        recall = dict(recall)
        if cache_needed:
            if catalog_ready:
                recall["entity_catalog"] = "ready"
            elif recall.get("entity_catalog") == "ready":
                recall["entity_catalog"] = "starting"
    status = "healthy"
    if cfg is None or svc is None or driver is None or not catalog_ready:
        status = "starting"
    elif getattr(svc, "local_components", None) is not None and (recall or {}).get("status") != "ready":
        status = "degraded" if (recall or {}).get("status") == "degraded" else "starting"
    return {
        "status": status,
        "recall_readiness": recall,
        "service": "wary-mcp",
        "group": group,
        "database": database,
        "schema_prefix": owner.SCHEMA_PREFIX,
        "entity_catalog_enabled": catalog_enabled,
        "entity_catalog_ready": catalog_ready,
        "entity_catalog_entities": count or 0,
        "tool_profile": resolve_tool_profile(target),
        "tool_count": len(tool_names),
        "tool_names": tool_names,
        "code_fingerprint": _STARTUP_FINGERPRINT,
        "instructions_sha256": hashlib.sha256(instructions.encode("utf-8")).hexdigest()[:16] if instructions else None,
        "started_at": _STARTED_AT,
    }

# Read tools registered directly against graphiti_core alongside Wary Engine's typed read tools below.
# Default `core` profile exposes only `get_status` plus Wary's typed tools; `--tool-profile full` adds LEGACY_READ_TOOLS.
# restrict() checks at startup that no write tools or unexpected names exist on the MCP server.
CORE_READ_TOOLS = ("get_status",)
LEGACY_READ_TOOLS = ("search_nodes", "search_memory_facts", "get_entity_edge", "get_episodes", "get_episode_entities")
READ_TOOLS = (*CORE_READ_TOOLS, *LEGACY_READ_TOOLS)
MAX_SOURCE_EPISODES = 20
MAX_SOURCE_ANCHORS = 6
SOURCE_WINDOW_RADIUS = 3
SOURCE_WINDOW_EXCERPT = 4_000
def _source_metadata_fields() -> tuple[str, ...]:
    return (
        owner.prop('actor'), owner.prop('actor_role'), owner.prop('event_type'), owner.prop('conversation_id'),
        owner.prop('source_ref'), owner.prop('source_kind'), owner.prop('message_ids'), owner.prop('time_basis'),
        owner.prop('policy'), owner.prop('projection'), owner.prop('body_sha256'), owner.prop('title'), owner.prop('title_basis'),
        owner.prop('conversation_title'), owner.prop('project_hint'), owner.prop('screen_status'), owner.prop('native_metadata'),
        owner.prop('source_capture_sha256'), owner.prop('source_coverage'),
    )


SOURCE_METADATA_FIELDS = _source_metadata_fields()


async def graph_inspection(server, view="projects", focus="", limit=100, at=None, offset=0, source_client=None) -> dict:
    """Execute only the finite read-only audit catalog in the configured group."""
    import json
    from datetime import datetime, timezone
    from wary.graph import audit
    from wary.recall.brief import BRIEF_VIEWS, graph_report

    views = ["all", "dossier", *audit.QUERIES, *BRIEF_VIEWS]
    if not isinstance(view, str) or view not in views:
        return {"error": "Unknown audit view.", "views": views}
    if not isinstance(focus, str) or len(focus) > 250:
        return {"error": "Focus must be a string of at most 250 characters."}
    if source_client is not None and (view != "brief_handoff" or not isinstance(source_client, str)
                                      or not source_client.strip() or len(source_client) > 100):
        return {"error": "Use source_client only with brief_handoff and supply a client name of 1 to 100 characters."}
    if type(limit) is not int or not 1 <= limit <= 500:
        return {"error": "Limit must be an integer between 1 and 500 rows per slice."}
    if type(offset) is not int or offset < 0:
        return {"error": "Offset must be a nonnegative integer."}
    if offset and view in ("all", "dossier"):
        return {"error": "Page one named slice, such as dossier_governing, using its next_offset."}
    if view == "dossier" and not focus.strip():
        return {"error": "A dossier requires an explicit project/topic name or recorded alias."}
    if view in BRIEF_VIEWS and at is not None:
        return {"error": "Briefs read published records and their retained history. Omit at for these views."}
    if at is not None:
        try:
            if not isinstance(at, str) or datetime.fromisoformat(at.replace("Z", "+00:00")).tzinfo is None:
                raise ValueError
        except ValueError:
            return {"error": "At requires a timezone-aware ISO timestamp."}
    at = at or datetime.now(timezone.utc).isoformat()
    config = getattr(server, "config", None)
    group = getattr(getattr(config, "graphiti", None), "group_id", None)
    service = getattr(server, "graphiti_service", None)
    if not group or service is None:
        return {"error": "Graph inspection is unavailable until the configured group is initialized."}
    try:
        client = await service.get_client()
        if view in BRIEF_VIEWS:
            try:
                result = await graph_report(client.driver, group, view.removeprefix("brief_"),
                                            focus, limit, offset, source_client)
            except ValueError as exc:
                return {"error": str(exc)}
            return json.loads(json.dumps(result, default=str))
        slices = {}
        for name in audit.selected_views(view):
            records, _, _ = await client.driver.execute_query(
                audit.QUERIES[name], **audit.parameters(group, focus, at, limit, offset), routing_="r")
            slices[name] = audit.slice_rows([dict(row) for row in records], limit, offset)
        audit.annotate(group, slices)
        result = dict(group=group, focus=focus, temporal_at=at,
                      generated_at=datetime.now(timezone.utc).isoformat(),
                      limitations=[*audit.LIMITATIONS, "MCP slices are separate read queries, not an atomic snapshot."],
                      slices=slices)
        # Native Neo4j temporal values must cross MCP's JSON boundary as strings.
        return json.loads(json.dumps(result, default=str))
    except Exception:
        return {"error": "Read-only graph inspection failed; retry later."}


def source_episode_ids(episode_uuids: list[str], limit: int) -> list[str]:
    if not isinstance(episode_uuids, list) or not 1 <= len(episode_uuids) <= limit:
        raise ValueError(f"Request between 1 and {limit} episode UUIDs.")
    try:
        if any(not isinstance(value, str) or str(UUID(value)) != value for value in episode_uuids):
            raise ValueError
    except (ValueError, AttributeError) as exc:
        raise ValueError("Episode IDs must be canonical UUID strings.") from exc
    return list(dict.fromkeys(episode_uuids))


async def source_episodes(server, episode_uuids: list[str]) -> dict:
    """Resolve exact source references without exposing another graph group."""
    try:
        requested = source_episode_ids(episode_uuids, MAX_SOURCE_EPISODES)
    except ValueError as exc:
        return {"error": str(exc)}
    config = getattr(server, "config", None)
    group = getattr(getattr(config, "graphiti", None), "group_id", None)
    service = getattr(server, "graphiti_service", None)
    if not group or service is None:
        return {"error": "Source lookup is unavailable until the configured group is initialized."}
    try:
        from graphiti_core.nodes import EpisodicNode
        client = await service.get_client()
        episodes = await EpisodicNode.get_by_uuids(client.driver, requested)
        found = {e.uuid: e for e in episodes if e.group_id == group and e.uuid in requested}
        metadata = {}
        if found:
            rows, _, _ = await client.driver.execute_query(
                'MATCH (e:Episodic {group_id: $group}) WHERE e.uuid IN $uuids AND ' + published_episode('e') + ' '
                'RETURN e.uuid AS uuid, properties(e) AS metadata',
                group=group, uuids=list(found), routing_='r')
            metadata = {row['uuid']: {key: value for key, value in row.get('metadata', {}).items()
                                      if key in SOURCE_METADATA_FIELDS}
                        for row in rows if row['uuid'] in found}
        return {
            "episodes": [{"uuid": value, "group_id": group,
                          "content": found[value].content,
                          "source": found[value].source.value,
                          "source_description": found[value].source_description,
                          "valid_at": found[value].valid_at.isoformat(),
                          "created_at": found[value].created_at.isoformat(),
                          "metadata": metadata.get(value, {})}
                         for value in requested if value in metadata],
            "unavailable_episode_uuids": [value for value in requested if value not in metadata],
        }
    except Exception:
        # Provider exceptions may contain queries, connection details or source data.
        return {"error": "Source lookup failed; retry later."}


SOURCE_WINDOW_QUERY = owner.schema_text("""
UNWIND $anchors AS uid
MATCH (a:Episodic {group_id: $group, uuid: uid, wary_screen_status: 'screen_passed'})
WHERE """) + published_episode('a') + owner.schema_text(""" AND a.wary_actor_role IN ['user', 'assistant'] AND a.wary_conversation_id <> ''
  AND a.content IS NOT NULL AND a.valid_at IS NOT NULL
  AND """) + _episode_before('a') + owner.schema_text("""
WITH collect(a) AS anchors, collect(DISTINCT a.wary_conversation_id) AS conversations
WHERE size(anchors) > 0
MATCH (e:Episodic {group_id: $group, wary_screen_status: 'screen_passed'})
WHERE e.wary_conversation_id IN conversations AND e.wary_actor_role IN ['user', 'assistant']
  AND e.content IS NOT NULL AND e.valid_at IS NOT NULL
  AND """) + _episode_before('e') + owner.schema_text("""
UNWIND [a IN anchors WHERE a.wary_conversation_id = e.wary_conversation_id AND
        (a.wary_source_ref IS NULL OR e.wary_source_ref = a.wary_source_ref)] AS a
// Restrict the legacy publication-witness search to this anchor's own conversation and source.
WITH a, collect(e) AS candidates
UNWIND candidates AS e
WITH a, e WHERE """) + published_episode('e') + owner.schema_text("""
WITH a, e, [a.valid_at.epochSeconds, a.valid_at.nanosecond, a.uuid] AS anchor_pos,
           [e.valid_at.epochSeconds, e.valid_at.nanosecond, e.uuid] AS pos ORDER BY pos
WITH a,
     collect(e) AS all_eps,
     collect(CASE WHEN pos < anchor_pos THEN e END) AS earlier_all,
     collect(CASE WHEN pos > anchor_pos THEN e END) AS later_all
WITH a, all_eps,
     size(all_eps) AS total_eps,
     size(earlier_all) + 1 AS anchor_index,
     CASE $position
       WHEN 'tail' THEN all_eps[CASE WHEN size(all_eps) > (2 * $radius + 1) THEN size(all_eps) - (2 * $radius + 1) ELSE 0 END..]
       WHEN 'head' THEN all_eps[..(2 * $radius + 1)]
       ELSE earlier_all[-$radius..] + [a] + later_all[..$radius]
     END AS selected,
     CASE $position
       WHEN 'tail' THEN CASE WHEN size(all_eps) > (2 * $radius + 1) THEN size(all_eps) - (2 * $radius + 1) + 1 ELSE 1 END
       WHEN 'head' THEN 1
       ELSE CASE WHEN size(earlier_all) > $radius THEN size(earlier_all) - $radius + 1 ELSE 1 END
     END AS start_idx
RETURN a.uuid AS anchor_uuid,
       $position AS position,
       anchor_index AS anchor_index,
       total_eps AS conversation_total_episodes,
       start_idx AS window_start_index,
       start_idx + size(selected) - 1 AS window_end_index,
       start_idx - 1 AS more_earlier,
       total_eps - (start_idx + size(selected) - 1) AS more_later,
       all_eps[0].uuid AS first_episode_uuid,
       all_eps[-1].uuid AS last_episode_uuid,
       [e IN selected | {
    uuid: e.uuid, valid_at: split(toString(e.valid_at), '[')[0], content: substring(e.content, 0, $excerpt),
    content_truncated: size(e.content) > $excerpt,
    metadata: e { .wary_actor_role, .wary_actor, .wary_conversation_id, .wary_conversation_title,
                  .wary_message_ids, .wary_source_kind },
    native: e.wary_native_metadata
}] AS episodes
""")


def source_window_native_ids(episodes: list[dict]) -> None:
    """Expose the native message and conversation identifiers without returning unrelated native metadata."""
    import json

    for episode in episodes:
        try:
            native = json.loads(episode.pop("native", None) or "{}")
        except (ValueError, TypeError):
            continue
        if not isinstance(native, dict):
            continue
        conversation = native.get("native_conversation")
        url = conversation.get("url") if isinstance(conversation, dict) else None
        for name, value in (
            ("native_message_id", native.get("id")),
            ("native_conversation_id", native.get("native_conversation_id")),
            ("native_conversation_url", url),
        ):
            if isinstance(value, str) and value:
                episode["metadata"][name] = value


SOURCE_WINDOW_POSITIONS = ("around", "tail", "head")


async def source_windows(server, episode_uuids: list[str], before: str | None = None,
                         position: str = "around") -> dict:
    """Read bounded source neighborhoods in the pinned group, starting only at supplied episode UUIDs."""
    try:
        requested = source_episode_ids(episode_uuids, MAX_SOURCE_ANCHORS)
        if not isinstance(position, str) or position not in SOURCE_WINDOW_POSITIONS:
            raise ValueError(f"Position must be one of {', '.join(SOURCE_WINDOW_POSITIONS)}.")
        if before is not None:
            before = normalize_before(before)
    except ValueError as exc:
        return {"error": str(exc)}
    group = getattr(getattr(getattr(server, "config", None), "graphiti", None), "group_id", None)
    service = getattr(server, "graphiti_service", None)
    if not group or service is None:
        return {"error": "Source lookup is unavailable until the configured group is initialized."}
    try:
        client = await service.get_client()
        rows, _, _ = await client.driver.execute_query(
            SOURCE_WINDOW_QUERY, anchors=requested, group=group, before=before,
            position=position, radius=SOURCE_WINDOW_RADIUS, excerpt=SOURCE_WINDOW_EXCERPT, routing_="r")
        windows = {row["anchor_uuid"]: dict(row) for row in rows}
        for window in windows.values():
            source_window_native_ids(window["episodes"])
        return {
            "group": group,
            "windows": [windows[uid] for uid in requested if uid in windows],
            "unavailable_episode_uuids": [uid for uid in requested if uid not in windows],
        }
    except Exception:
        return {"error": "Source window lookup failed; retry later."}


async def node_read(server, operation, values, **options) -> dict:
    """Shared deterministic node readers, scoped to the initialized group."""
    import json
    from wary.recall import node_reads
    group = getattr(getattr(getattr(server, 'config', None), 'graphiti', None), 'group_id', None)
    service = getattr(server, 'graphiti_service', None)
    if not group or service is None:
        return {'error': 'Node lookup is unavailable until the configured group is initialized.'}
    try:
        client = await service.get_client()
        result = await getattr(node_reads, operation)(client.driver, group, values, **options)
        return json.loads(json.dumps(result, default=str))
    except ValueError as exc:
        from wary.graph.assertion_reader import AssertionCorrespondenceError
        if isinstance(exc, AssertionCorrespondenceError):
            return dict(error='Stored assertion correspondence needs review.', anomaly=exc.detail)
        return {'error': str(exc)}
    except Exception:
        return {'error': 'Node lookup failed; retry later.'}


MAX_SEARCH_QUERY_CHARS = 2000


async def claim_search(server, query, limit=10, history=False, kind=None, before=None, rerank=True, project=None,
                       group_assertions=False, exclude_kinds: list[str] | None = None) -> dict:
    """Accepted records (contract wary-record and the side passes in records.SERVED) in the configured group only, with authorship, adoption and evidence."""
    import json
    from wary.graph import records

    if not isinstance(query, str) or not query.strip() or len(query) > MAX_SEARCH_QUERY_CHARS:
        return {"error": f"Query must be a non-empty string of at most {MAX_SEARCH_QUERY_CHARS} characters."}
    if type(limit) is not int or not 1 <= limit <= 50:
        return {"error": "Limit must be an integer between 1 and 50."}
    if type(group_assertions) is not bool:
        return {"error": "group_assertions must be a boolean."}
    from wary.recall import project_scope
    try:
        project_scope.request(project)
    except ValueError as exc:
        return {"error": str(exc)}
    if project is not None and not project_scope.enabled():
        return dict(error='Project-scoped search is disabled in this reader process.',
                    retrieval=dict(project_scope=project_scope.disabled(project)))
    allowed = records.LIBRARIAN_KINDS
    if kind is not None and exclude_kinds is not None:
        return {"error": "Specify either kind or exclude_kinds."}
    if kind is not None and kind not in allowed:
        return {"error": f"Kind must be one of {', '.join(allowed)}."}
    if exclude_kinds is not None and (not isinstance(exclude_kinds, list) or any(k not in allowed for k in exclude_kinds)):
        return {"error": f"exclude_kinds must be a list drawn from {', '.join(allowed)}."}
    if before is not None:
        try:
            before = normalize_before(before)
        except ValueError as exc:
            return {"error": str(exc)}
    config = getattr(server, "config", None)
    group = getattr(getattr(config, "graphiti", None), "group_id", None)
    service = getattr(server, "graphiti_service", None)
    if not group or service is None:
        return {"error": "Claim search is unavailable until the configured group is initialized."}
    try:
        client = await service.get_client()
        trace = {}
        claims = await records.read_claims(client, group, query, limit=limit, history=bool(history), kind=kind,
                                           before=before, rerank=rerank is not False, trace=trace, exclude_kinds=exclude_kinds,
                                           **(dict(project=project) if project is not None else {}),
                                           **(dict(group_assertions=True) if group_assertions else {}))
        payload = claims if group_assertions else dict(claims=claims)
        return json.loads(json.dumps(dict(group=group, **payload, retrieval=trace), default=str))
    except records.ClaimScoringError as exc:
        return dict(error=str(exc), status='reranker-unavailable')
    except Exception as exc:
        if group_assertions:
            from wary.graph.assertion_reader import AssertionCorrespondenceError
            if isinstance(exc, AssertionCorrespondenceError):
                return dict(error='Stored assertion correspondence needs review.', anomaly=exc.detail)
        return {"error": "Claim search failed; retry later."}


EPISODE_SEARCH_DEFAULT_CHARS = 1_500
EPISODE_SEARCH_MIN_CHARS = 200
EPISODE_SEARCH_MAX_CHARS = 20_000


def _episode_excerpt(content: str | None, query: str, max_chars: int) -> tuple[str, int, bool, int]:
    """Return a verbatim match-centered substring bounded to max_chars: (text, total_chars, truncated, offset)."""
    text = content or ""
    total = len(text)
    if total <= max_chars:
        return text, total, False, 0
    tokens = sorted(dict.fromkeys(re.findall(r"\w{2,}", query)), key=lambda t: (-len(t), t.lower()))
    match_pos = None
    for tok in tokens:
        m = re.search(r"(?<!\w)" + re.escape(tok) + r"(?!\w)", text, re.IGNORECASE)
        if m is not None:
            match_pos = m.start()
            break
    if match_pos is None:
        for tok in tokens:
            pos = text.lower().find(tok.lower())
            if pos >= 0:
                match_pos = pos
                break
    if match_pos is None:
        return text[:max_chars], total, True, 0
    lead = max_chars // 4
    start = max(0, min(match_pos - lead, total - max_chars))
    if start > 0:
        # Snap forward to a nearby paragraph or whitespace boundary without moving past match_pos.
        para = text.find("\n\n", start, min(match_pos, start + 160))
        if para >= 0:
            start = para + 2
        else:
            ws = text.find(" ", start, min(match_pos, start + 60))
            if ws >= 0:
                start = ws + 1
    end = min(total, start + max_chars)
    return text[start:end], total, True, start


async def episode_search(server, query, limit=5, before=None, max_chars=EPISODE_SEARCH_DEFAULT_CHARS,
                         conversation_id: str | None = None) -> dict:
    """Graphiti's episode full-text (BM25) search over the configured group's stored source messages."""
    if not isinstance(query, str) or not query.strip() or len(query) > MAX_SEARCH_QUERY_CHARS:
        return {"error": f"Query must be a non-empty string of at most {MAX_SEARCH_QUERY_CHARS} characters."}
    if type(limit) is not int or not 1 <= limit <= 20:
        return {"error": "Limit must be an integer between 1 and 20."}
    if type(max_chars) is not int or not EPISODE_SEARCH_MIN_CHARS <= max_chars <= EPISODE_SEARCH_MAX_CHARS:
        return {"error": f"max_chars must be an integer between {EPISODE_SEARCH_MIN_CHARS} and {EPISODE_SEARCH_MAX_CHARS}."}
    if conversation_id is not None:
        if not isinstance(conversation_id, str) or not conversation_id.strip() or len(conversation_id) > 200:
            return {"error": "conversation_id must be a non-empty string of at most 200 characters."}
        conversation_id = conversation_id.strip()
    if before is not None:
        try:
            before = normalize_before(before)
        except ValueError as exc:
            return {"error": str(exc)}
    config = getattr(server, "config", None)
    group = getattr(getattr(config, "graphiti", None), "group_id", None)
    service = getattr(server, "graphiti_service", None)
    if not group or service is None:
        return {"error": "Episode search is unavailable until the configured group is initialized."}
    try:
        from graphiti_core.search.search_utils import fulltext_query
        client = await service.get_client()
        text = fulltext_query(query, [group], client.driver)
        if not text:
            return {"group": group, "episodes": []}
        pool = max(limit * 20, 300)
        # Lucene already streams descending score. Sorting after the publication
        # predicate forces all pooled legacy witnesses to be checked even when
        # the first few results suffice. Preserve the candidate ceiling and
        # eligibility checks, then stop as soon as the requested count is ready.
        conv_filter = owner.schema_text(" AND ($conversation_id IS NULL OR e.wary_conversation_id = $conversation_id)")
        rows, _, _ = await client.driver.execute_query(
            'CALL db.index.fulltext.queryNodes("episode_content", $query) YIELD node AS e, score '
            'WHERE e:Episodic AND e.group_id = $group AND ' + _episode_before('e') + conv_filter + ' '
            'WITH e, score LIMIT $pool '
            'WHERE ' + published_episode('e') + owner.schema_text(
                " RETURN e.uuid AS uuid, split(toString(e.valid_at), '[')[0] AS valid_at, "
                "e.source_description AS source_description, "
                "e.wary_conversation_id AS conversation_id, e.wary_conversation_title AS conversation_title, "
                "e.wary_actor AS actor, e.wary_actor_role AS actor_role, e.wary_source_kind AS source_kind, "
                "e.content AS content LIMIT $limit"
            ),
            query=text, group=group, before=before, conversation_id=conversation_id, pool=pool, limit=limit, routing_='r')
        episodes = []
        for row in rows:
            item = dict(row)
            excerpt, total_chars, truncated, offset = _episode_excerpt(item.get("content"), query, max_chars)
            item["content"] = excerpt
            item["content_chars"] = total_chars
            item["content_truncated"] = truncated
            if truncated:
                item["content_offset"] = offset
            episodes.append(item)
        return {"group": group, "episodes": episodes}
    except Exception:
        return {"error": "Episode search failed; retry later."}


async def passage_search(server, query, limit=3, before=None) -> dict:
    """Passages of saved articles in the configured group, best per work, with who saved it when."""
    import json
    try:
        links = owner.load_optional_extension('links')
    except ImportError:
        return {"error": "Passage search is unavailable; links module is not installed."}

    if not isinstance(query, str) or not query.strip() or len(query) > MAX_SEARCH_QUERY_CHARS:
        return {"error": f"Query must be a non-empty string of at most {MAX_SEARCH_QUERY_CHARS} characters."}
    if type(limit) is not int or not 1 <= limit <= 10:
        return {"error": "Limit must be an integer between 1 and 10."}
    if before is not None:
        try:
            before = normalize_before(before)
        except ValueError as exc:
            return {"error": str(exc)}
    config = getattr(server, "config", None)
    group = getattr(getattr(config, "graphiti", None), "group_id", None)
    service = getattr(server, "graphiti_service", None)
    if not group or service is None:
        return {"error": "Passage search is unavailable until the configured group is initialized."}
    try:
        client = await service.get_client()
        found = await links.read_passages(client, group, query, limit=limit, before=before)
        return json.loads(json.dumps(dict(group=group, passages=found), default=str))
    except Exception:
        return {"error": "Passage search failed; retry later."}


async def artifact_search(server, query, limit=3, before=None) -> dict:
    """Passages of generated chat artifacts and uploads in the configured group, best per
    artifact, with its kind, chat and author (the assistant, or not established for an upload; never the owner)."""
    import json
    try:
        artifacts = importlib.import_module('wary.recall.artifact_search')
    except ImportError:
        return {'error': 'Artifact search is unavailable; artifact_search module is not installed.'}
    if not isinstance(query, str) or not query.strip() or len(query) > MAX_SEARCH_QUERY_CHARS:
        return {'error': f'Query must be a non-empty string of at most {MAX_SEARCH_QUERY_CHARS} characters.'}
    if type(limit) is not int or not 1 <= limit <= 10:
        return {'error': 'Limit must be an integer between 1 and 10.'}
    if before is not None:
        try:
            before = normalize_before(before)
        except ValueError as exc:
            return {'error': str(exc)}
    config = getattr(server, 'config', None)
    group = getattr(getattr(config, 'graphiti', None), 'group_id', None)
    service = getattr(server, 'graphiti_service', None)
    if not group or service is None:
        return {'error': 'Artifact search is unavailable until the configured group is initialized.'}
    try:
        client = await service.get_client()
        found = await artifacts.read_artifact_passages(client, group, query, limit=limit, before=before)
        response = dict(group=group, artifacts=found)
        return json.loads(json.dumps(response, default=str))
    except Exception:
        return {'error': 'Artifact search failed; retry later.'}


async def note_source(server, document: str, projection: str | None = None,
                      after: int = -1, limit: int = 6) -> dict:
    try:
        artifacts = importlib.import_module('wary.recall.artifact_search')
    except ImportError:
        return {'error': 'Note reading is unavailable; artifact_search module is not installed.'}
    read_note = artifacts.read_note
    try:
        document = str(UUID(document))
    except (ValueError, TypeError, AttributeError):
        return {'error': 'Document must be the work UUID returned by search_artifacts.'}
    if projection is not None and (not isinstance(projection, str) or not re.fullmatch(r'[a-f0-9]{64}', projection)):
        return {'error': 'Projection must be the exact token returned by search_artifacts or get_note.'}
    if type(after) is not int or after < -1 or type(limit) is not int or not 1 <= limit <= 20:
        return {'error': 'after must be an integer >= -1; limit must be an integer from 1 to 20.'}
    group = getattr(getattr(getattr(server, 'config', None), 'graphiti', None), 'group_id', None)
    service = getattr(server, 'graphiti_service', None)
    if not group or service is None:
        return {'error': 'Note reading is unavailable until the configured group is initialized.'}
    try:
        client = await service.get_client()
        return dict(group=group, **await read_note(client.driver, group, document, projection, after, limit))
    except Exception:
        return {'error': 'Note reading failed; retry later.'}


async def prepared_view_answer(server, topic="", offset=0, limit=10, per_conversation=3, conversation=None) -> dict:
    """One project or topic's whole answer, built live from the graph: optional curated entries
    with each pinned record's status, then every other discovered record by conversation, paged. Read-only, no model calls."""
    import asyncio
    import json
    from wary.recall import prepared_view

    if not isinstance(topic, str) or not topic.strip() or len(topic) > 250:
        return {"error": "Topic must be a non-empty project or topic name of at most 250 characters."}
    for name, value, low, high in (("offset", offset, 0, 100000), ("limit", limit, 1, 50), ("per_conversation", per_conversation, 1, 50)):
        if type(value) is not int or not low <= value <= high:
            return {"error": f"{name} must be an integer between {low} and {high}."}
    if conversation is not None and (not isinstance(conversation, str) or not conversation.strip() or len(conversation) > 300):
        return {"error": "Conversation must be a chat title or conversation id of at most 300 characters."}
    config = getattr(server, "config", None)
    group = getattr(getattr(config, "graphiti", None), "group_id", None)
    service = getattr(server, 'graphiti_service', None)
    if not group or service is None:
        return {"error": "Prepared views are unavailable until the configured group is initialized."}

    try:
        client = await service.get_client()
        driver = client.driver
        database = driver._database
        if not database:
            raise ValueError('No resolved database')
        loop = asyncio.get_running_loop()

        from wary.recall import node_reads
        catalog_enabled = node_reads.supports_catalog(driver)

        class PreparedViewReader:
            """Run the synchronous view builder's reads on the initialized driver's own event loop."""
            _wary_catalog_enabled = catalog_enabled

            def execute_query(self, query, parameters, *, database_):
                read = driver.client.execute_query(query, parameters_=parameters, database_=database_, routing_='r')
                return asyncio.run_coroutine_threadsafe(read, loop).result()

        found = await asyncio.to_thread(prepared_view.answer, PreparedViewReader(), topic.strip(), offset=offset,
                                        limit=limit, per_conversation=per_conversation, conversation=conversation,
                                        group=group, database=database)
        return json.loads(json.dumps(dict(group=group, **found), default=str))
    except Exception:
        return {"error": "Prepared view failed; retry later."}


def restrict(server, *, tool_profile: str | None = None) -> None:
    """Keep only the allowlisted read tools for the active profile and register Wary Engine's typed read tools."""
    profile = resolve_tool_profile(server, tool_profile)
    expected_read = READ_TOOLS if profile == "full" else CORE_READ_TOOLS
    artifacts_on = _artifacts_enabled()
    notes_on = _notes_enabled()
    registered = [tool.name for tool in server.mcp._tool_manager.list_tools()]
    missing = [name for name in expected_read if name not in registered]
    if missing:
        raise RuntimeError(f"vendor read tools missing from the server, refusing to start: {', '.join(missing)}")
    for name in registered:
        if name not in expected_read:
            server.mcp.remove_tool(name)
    initialize = server.GraphitiService.initialize

    async def initialize_with_model(self):
        if runtime_profile.local():
            await runtime_profile.initialize_local(self, read_only=True, require_reranker=False)
        else:
            runtime_profile.assert_api_target_compatible(self)
            await initialize(self, read_only=True)
        memory_model.apply(self)

    server.GraphitiService.initialize = initialize_with_model

    @server.mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def inspect_graph(view: str = "projects", focus: str = "", limit: int = 100,
                            at: str | None = None,
                            offset: Annotated[int, Field(strict=True, ge=0)] = 0,
                            source_client: str | None = None) -> dict:
        """Read-only graph audit views (projects, dossier, dossier_scope_counts, dossier_subject_only,
        semantics, status, governing, provenance, orphan_sources, duplicate_episodes, unclassified,
        schema_coverage, episode_metadata, uncited_episodes, scope_gaps). For source-backed work reports use
        brief_handoff, brief_corrections, brief_changes, brief_proposals or brief_wins. Unknown view returns allowlist.
        Pass focus for dossier, optional ISO at, and page with next_offset. Verify quotes via get_source_episodes."""
        return await graph_inspection(server, view=view, focus=focus, limit=limit, at=at, offset=offset,
                                      source_client=source_client)

    @server.mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def get_source_episodes(episode_uuids: list[str]) -> dict:
        """Read up to 20 exact source episode UUIDs with full verbatim body, valid_at/created_at,
        and source metadata. Missing or out-of-group UUIDs are reported unavailable."""
        return await source_episodes(server, episode_uuids)

    @server.mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def get_source_windows(episode_uuids: list[str], before: str | None = None,
                                 position: str = "around") -> dict:
        """Read bounded neighboring turns (up to 6 anchor episode UUIDs) in each anchor's conversation.
        position='around' (+/-3 turns), 'tail' (final 7 turns), or 'head' (opening 7 turns).
        Reports anchor_index, conversation_total_episodes, more_earlier/more_later, first/last UUIDs.
        before is an optional timezone-aware ISO cutoff. Open full text via get_source_episodes."""
        return await source_windows(server, episode_uuids, before, position=position)

    @server.mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def resolve_nodes(names: list[str]) -> dict:
        """Exact case-insensitive lookup of 1-50 stored node names/aliases in this group (no fuzzy match)."""
        return await node_read(server, 'resolve_nodes', names)

    @server.mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def resolve_mentions(texts: list[str]) -> dict:
        """Find stored node names/aliases occurring at word boundaries in bounded texts (candidates only)."""
        return await node_read(server, 'resolve_mentions', texts)

    @server.mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def get_node_links(node_uuids: list[str], before: str | None = None,
                             include_incoming_members: bool = False) -> dict:
        """Read assistant-family, project-placement, and reviewed containment links (withheld when before is set)."""
        return await node_read(server, 'get_node_links', node_uuids, before=before,
                               include_incoming_members=include_incoming_members)

    @server.mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def get_node_claims(node_uuids: list[str], kinds: list[str] | None = None,
                              limit_per_node: int = 10, history: bool = False,
                              before: str | None = None, group_assertions: bool = False,
                              after: dict | None = None, include_outgoing: bool = False) -> dict:
        """Read exact TARGET-subject claims for 1-50 node UUIDs (default kinds: DECISION, CORRECTION, REQUIREMENT;
        limit_per_node 1-50; sorted valid_at desc). Pass history/before, group_assertions, or cursor after."""
        return await node_read(server, 'get_node_claims', node_uuids, kinds=kinds,
                               limit_per_node=limit_per_node, history=history,
                               before=before, group_assertions=group_assertions, after=after,
                               include_outgoing=include_outgoing)

    @server.mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def search_claims(query: str, limit: int = 10, history: bool = False, kind: str | None = None,
                            before: str | None = None, rerank: bool = True, project: str | None = None,
                            group_assertions: bool = False, exclude_kinds: list[str] | None = None) -> dict:
        """Search accepted memory records (current committed only unless history=true). Returns derived statements,
        kind, actor/authored_by, decided_by/decided_at, separate owner adoption, and verbatim evidence UUIDs
        (verify via get_source_episodes). Filter by kind or exclude_kinds, ISO cutoff before, or project name/UUID
        (unresolved scope returns 0). group_assertions=true groups reviewed revisions; rerank=false skips cross-encoder."""
        return await claim_search(server, query, limit=limit, history=history, kind=kind, before=before,
                                  rerank=rerank, project=project, group_assertions=group_assertions,
                                  exclude_kinds=exclude_kinds)

    @server.mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def search_episodes(query: str, limit: int = 5, before: str | None = None,
                              max_chars: int = EPISODE_SEARCH_DEFAULT_CHARS,
                              conversation_id: str | None = None) -> dict:
        """BM25 keyword search over verbatim source messages (returns UUID, metadata, and match-centered excerpt,
        max_chars 200-20000). Pass conversation_id to search inside one chat, or ISO cutoff before."""
        return await episode_search(server, query, limit=limit, before=before, max_chars=max_chars,
                                    conversation_id=conversation_id)

    if owner.has_optional_extension('links'):
        @server.mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
        async def search_passages(query: str, limit: int = 3, before: str | None = None) -> dict:
            """Search saved-link article text by meaning and keyword (reference text, not owner views). Optional ISO before."""
            return await passage_search(server, query, limit=limit, before=before)

    if artifacts_on:
        @server.mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
        async def search_artifacts(query: str, limit: int = 3, before: str | None = None) -> dict:
            """Search chat artifacts, uploads, and admitted notes by meaning and keyword (reference material, not owner decisions).
            For standalone notes, page original text via get_note using work UUID and projection token. Optional ISO before."""
            return await artifact_search(server, query, limit=limit, before=before)

    if notes_on:
        @server.mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
        async def get_note(document: str, projection: str | None = None, after: int = -1, limit: int = 6) -> dict:
            """Page admitted standalone Markdown note passages in source order by work UUID (limit 1-20; carry projection token and next_after)."""
            return await note_source(server, document, projection, after, limit)

    @server.mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def prepared_view(topic: str, offset: int = 0, limit: int = 10, per_conversation: int = 3,
                            conversation: str | None = None) -> dict:
        """Full live project/topic inventory built from Neo4j (unattached + subject_only records grouped by conversation,
        plus optional curated overlay entries when present). Pass a recorded Project/Topic name or claim keyword as topic;
        page with next_offset; conversation= expands one matched chat within topic."""
        return await prepared_view_answer(server, topic=topic, offset=offset, limit=limit,
                                          per_conversation=per_conversation, conversation=conversation)


def _to_node_result(node) -> dict:
    attrs = {k: v for k, v in (node.attributes or {}).items() if "embedding" not in k.lower()}
    return dict(
        uuid=node.uuid,
        name=node.name,
        labels=list(node.labels or []),
        created_at=node.created_at.isoformat() if node.created_at else None,
        summary=node.summary,
        group_id=node.group_id,
        attributes=attrs,
    )


def _format_fact_result(edge) -> dict:
    result = edge.model_dump(mode="json", exclude={"fact_embedding"})
    (result.get("attributes") or {}).pop("fact_embedding", None)
    return result


def _pinned_group(server, requested: str | list[str] | None = None) -> tuple[str | None, dict | None]:
    configured = getattr(getattr(getattr(server, "config", None), "graphiti", None), "group_id", None)
    if not configured:
        return None, dict(error="Configured group_id is unavailable.")
    if requested is None:
        return configured, None
    if isinstance(requested, str):
        items = [requested.strip()] if requested.strip() else []
    elif isinstance(requested, list):
        if any(not isinstance(g, str) or not g.strip() for g in requested):
            return None, dict(error="group_ids entries must be non-empty strings.")
        items = [g.strip() for g in requested]
    else:
        return None, dict(error="group_ids must be a string or list of strings.")
    if items and any(item != configured for item in items):
        return None, dict(error=f"Cross-group reads are disabled; server is pinned to group {configured!r}.")
    return configured, None


def _parse_iso_cutoff(raw: str | None, field: str):
    if raw is None:
        return None
    from datetime import datetime, timezone
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{field} must be a non-empty ISO timestamp string.")
    parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _edge_dt(value):
    if value is None:
        return None
    from datetime import timezone
    if hasattr(value, "to_native"):
        value = value.to_native()
    if getattr(value, "tzinfo", None) is None:
        value = value.replace(tzinfo=timezone.utc)
    return value


def register_read_tools(server, *, tool_profile: str | None = None) -> None:
    """Register allowlisted Graphiti read tools for the active profile (`core`: get_status; `full`: +5 legacy tools)."""
    profile = resolve_tool_profile(server, tool_profile)

    @server.mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def get_status() -> dict:
        """Get the status of the Wary Engine read-only MCP server and database connection."""
        svc = getattr(server, "graphiti_service", None)
        if svc is None:
            return dict(status="error", message="Graphiti service not initialized")
        try:
            client = await svc.get_client()
            group, err = _pinned_group(server)
            if err:
                return err
            rows, _, _ = await client.driver.execute_query(
                'MATCH (n {group_id:$group}) RETURN count(n) AS n', group=group, routing_='r')
            provider_name = svc.config.database.provider
            resolved = getattr(svc, 'resolved_neo4j_target', None) or {}
            target_uri = resolved.get('uri') or svc.config.database.providers.neo4j.uri
            target_db = resolved.get('database') or client.driver._database
            return dict(status="ok", group=group, database=target_db, group_nodes=rows[0]['n'],
                        target_id=owner.neo4j_target_id(dict(
                            uri=target_uri,
                            database=target_db)) if provider_name == 'neo4j' else None,
                        message=f"Wary Engine Read-Only MCP server is connected to {provider_name}")
        except Exception as exc:
            # Provider exceptions may contain queries, connection details or source data.
            return dict(
                status="error",
                message=f"Wary Engine Read-Only MCP server is running but database connection failed ({type(exc).__name__}); retry later.",
            )

    if profile != "full":
        return

    @server.mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def search_nodes(
        query: str,
        group_ids: str | list[str] | None = None,
        max_nodes: int = 10,
        entity_types: list[str] | None = None,
        center_node_uuid: str | None = None,
    ) -> dict:
        """Search for nodes (entities) in the configured graph memory group, returning up to max_nodes (1–100)."""
        if type(max_nodes) is not int or not 1 <= max_nodes <= 100:
            return dict(error="max_nodes must be between 1 and 100")
        svc = getattr(server, "graphiti_service", None)
        if svc is None:
            return dict(error="Graphiti service not initialized")
        group, err = _pinned_group(server, group_ids)
        if err is not None:
            return err
        try:
            from graphiti_core.search.search_config_recipes import (
                NODE_HYBRID_SEARCH_NODE_DISTANCE,
                NODE_HYBRID_SEARCH_RRF,
            )
            from graphiti_core.search.search_filters import SearchFilters

            client = await svc.get_client()
            node_config = NODE_HYBRID_SEARCH_NODE_DISTANCE if center_node_uuid else NODE_HYBRID_SEARCH_RRF
            # Keep the recipe's candidate pool for smaller requests because publication is checked after search.
            node_config = node_config.model_copy(update={'limit': max(node_config.limit, max_nodes)})
            results = await client.search_(
                query=query,
                config=node_config,
                group_ids=[group],
                center_node_uuid=center_node_uuid,
                search_filter=SearchFilters(node_labels=entity_types),
            )
            allowed, _, _ = await client.driver.execute_query(
                'MATCH (n:Entity {group_id:$group}) WHERE n.uuid IN $ids AND ' + published_node('n') +
                ' RETURN n.uuid AS uuid', ids=[n.uuid for n in results.nodes or []], group=group, routing_='r')
            eligible = {row['uuid'] for row in allowed}
            nodes = [n for n in (results.nodes or []) if n.group_id == group and n.uuid in eligible][:max_nodes]
            if not nodes:
                return dict(message="No relevant nodes found", nodes=[])
            return dict(message="Nodes retrieved successfully", nodes=[_to_node_result(n) for n in nodes])
        except Exception as exc:
            # Provider exceptions may contain queries, connection details or source data.
            return dict(error=f"Node search failed ({type(exc).__name__}); retry later.")

    @server.mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def search_memory_facts(
        query: str,
        group_ids: str | list[str] | None = None,
        max_facts: int = 10,
        center_node_uuid: str | None = None,
        edge_types: list[str] | None = None,
        valid_at_after: str | None = None,
        valid_at_before: str | None = None,
        invalid_at_after: str | None = None,
        invalid_at_before: str | None = None,
    ) -> dict:
        """Search the configured graph memory group for relevant facts (entity edges)."""
        svc = getattr(server, "graphiti_service", None)
        if svc is None:
            return dict(error="Graphiti service not initialized")
        if max_facts <= 0:
            return dict(error="max_facts must be a positive integer")
        group, err = _pinned_group(server, group_ids)
        if err is not None:
            return err
        try:
            v_after = _parse_iso_cutoff(valid_at_after, "valid_at_after")
            v_before = _parse_iso_cutoff(valid_at_before, "valid_at_before")
            i_after = _parse_iso_cutoff(invalid_at_after, "invalid_at_after")
            i_before = _parse_iso_cutoff(invalid_at_before, "invalid_at_before")
        except ValueError as exc:
            return dict(error=str(exc))
        has_temporal_filter = any(x is not None for x in (v_after, v_before, i_after, i_before))
        try:
            from graphiti_core.search.search_filters import SearchFilters

            client = await svc.get_client()
            fetch_limit = max(max_facts * 5, 50) if has_temporal_filter else max_facts
            relevant_edges = await client.search(
                group_ids=[group],
                query=query,
                num_results=fetch_limit,
                center_node_uuid=center_node_uuid,
                search_filter=SearchFilters(edge_types=edge_types),
            )
            allowed, _, _ = await client.driver.execute_query(
                'MATCH ()-[e:RELATES_TO {group_id:$group}]->() WHERE e.uuid IN $ids AND ' + published_edge('e') +
                ' RETURN e.uuid AS uuid', ids=[e.uuid for e in relevant_edges or []], group=group, routing_='r')
            eligible = {row['uuid'] for row in allowed}
            filtered = []
            for edge in relevant_edges or []:
                if getattr(edge, "group_id", None) != group or edge.uuid not in eligible:
                    continue
                ev = _edge_dt(getattr(edge, "valid_at", None))
                ei = _edge_dt(getattr(edge, "invalid_at", None))
                if v_after is not None and (ev is None or ev < v_after):
                    continue
                if v_before is not None and (ev is None or ev > v_before):
                    continue
                if i_after is not None and (ei is None or ei < i_after):
                    continue
                if i_before is not None and (ei is None or ei > i_before):
                    continue
                filtered.append(edge)
                if len(filtered) >= max_facts:
                    break
            if not filtered:
                return dict(message="No relevant facts found", facts=[])
            return dict(message="Facts retrieved successfully", facts=[_format_fact_result(e) for e in filtered])
        except Exception as exc:
            # Provider exceptions may contain queries, connection details or source data.
            return dict(error=f"Fact search failed ({type(exc).__name__}); retry later.")

    @server.mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def get_entity_edge(uuid: str, group_id: str | None = None) -> dict:
        """Get an entity edge from the configured graph memory group by its UUID."""
        svc = getattr(server, "graphiti_service", None)
        if svc is None:
            return dict(error="Graphiti service not initialized")
        group, err = _pinned_group(server, group_id)
        if err is not None:
            return err
        try:
            from graphiti_core.edges import EntityEdge

            client = await svc.get_client()
            edge = await EntityEdge.get_by_uuid(client.driver, uuid)
            allowed, _, _ = await client.driver.execute_query(
                'MATCH ()-[e:RELATES_TO {group_id:$group,uuid:$uuid}]->() WHERE ' + published_edge('e') +
                ' RETURN e.uuid AS uuid', uuid=uuid, group=group, routing_='r')
            if edge is None or getattr(edge, "group_id", None) != group or not allowed:
                return dict(error=f"Entity edge {uuid} not found in group {group!r}")
            return _format_fact_result(edge)
        except Exception as exc:
            # Provider exceptions may contain queries, connection details or source data.
            return dict(error=f"Entity edge lookup failed ({type(exc).__name__}); retry later.")

    @server.mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def get_episodes(group_ids: str | list[str] | None = None, max_episodes: int = 10) -> dict:
        """Get episodes from the configured graph memory group."""
        svc = getattr(server, "graphiti_service", None)
        if svc is None:
            return dict(error="Graphiti service not initialized")
        group, err = _pinned_group(server, group_ids)
        if err is not None:
            return err
        try:
            from datetime import datetime, timezone
            from graphiti_core.nodes import EpisodicNode

            client = await svc.get_client()
            if type(max_episodes) is not int or not 1 <= max_episodes <= 100:
                return dict(error='max_episodes must be between 1 and 100')
            rows, _, _ = await client.driver.execute_query(
                'MATCH (e:Episodic {group_id:$group}) WHERE ' + published_episode('e') +
                ' RETURN e.uuid AS uuid ORDER BY e.created_at DESC, e.uuid LIMIT $limit',
                group=group, limit=max_episodes, routing_='r')
            ids = [row['uuid'] for row in rows]
            episodes = [ep for ep in await EpisodicNode.get_by_uuids(client.driver, ids) if ep.group_id == group
                        and ep.uuid in ids] if ids else []
            episodes.sort(key=lambda ep: ep.created_at or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
            episodes = episodes[:max_episodes]
            if not episodes:
                return dict(message="No episodes found", episodes=[])
            return dict(
                message="Episodes retrieved successfully",
                episodes=[
                    dict(
                        uuid=ep.uuid,
                        name=ep.name,
                        content=ep.content,
                        created_at=ep.created_at.isoformat() if ep.created_at else None,
                        source=ep.source.value if hasattr(ep.source, "value") else str(ep.source),
                        source_description=ep.source_description,
                        group_id=ep.group_id,
                    )
                    for ep in episodes
                ],
            )
        except Exception as exc:
            # Provider exceptions may contain queries, connection details or source data.
            return dict(error=f"Episode lookup failed ({type(exc).__name__}); retry later.")

    @server.mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def get_episode_entities(episode_uuids: list[str], group_id: str | None = None) -> dict:
        """Get entities mentioned by these episodes and facts citing them in the configured group."""
        svc = getattr(server, "graphiti_service", None)
        if svc is None:
            return dict(error="Graphiti service not initialized")
        if not episode_uuids:
            return dict(error="episode_uuids must contain at least one UUID")
        group, err = _pinned_group(server, group_id)
        if err is not None:
            return err
        try:
            from graphiti_core.nodes import get_entity_node_from_record
            from graphiti_core.models.nodes.node_db_queries import get_entity_node_return_query

            client = await svc.get_client()
            driver = client.driver
            episodes, _, _ = await driver.execute_query(
                'MATCH (ep:Episodic {group_id:$group}) WHERE ep.uuid IN $uuids AND ' + published_episode('ep') + owner.schema_text(
                    " RETURN ep.uuid AS uuid, ep.entity_edges AS edge_ids, "
                    "split(toString(ep.valid_at), '[')[0] AS valid_at, "
                    "ep.wary_conversation_id AS conversation_id, "
                    "ep.wary_conversation_title AS conversation_title, "
                    "ep.wary_actor AS actor, ep.wary_actor_role AS actor_role"
                ),
                uuids=episode_uuids, group=group, routing_='r')
            allowed_uuids = [ep['uuid'] for ep in episodes]
            if not allowed_uuids:
                return dict(
                    message=f"No requested episodes found in group {group!r}",
                    episodes=[],
                    nodes=[],
                    edges=[],
                )
            nodes, _, _ = await driver.execute_query(
                owner.schema_text('MATCH (ep:Episodic {group_id:$group})-[m:MENTIONS {group_id:$group}]->(n:Entity {group_id:$group}) '
                'WHERE ep.uuid IN $uuids AND coalesce(m.wary_committed,true) AND ') + published_node('n') +
                ' RETURN DISTINCT ' + get_entity_node_return_query(driver.provider),
                uuids=allowed_uuids, group=group, routing_='r')
            node_uuids = sorted({row['uuid'] for row in nodes if row.get('uuid')})
            legacy_ids = sorted({uid for ep in episodes for uid in ep['edge_ids'] or []})
            edge_cols = (
                'RETURN e.uuid AS uuid, e.name AS name, e.fact AS fact, a.uuid AS source_node_uuid, '
                "b.uuid AS target_node_uuid, e.group_id AS group_id, split(toString(e.created_at),'[')[0] AS created_at, "
                "split(toString(e.valid_at),'[')[0] AS valid_at, split(toString(e.invalid_at),'[')[0] AS invalid_at"
            )
            by_edge_uuid: dict[str, dict] = {}
            if node_uuids:
                by_nodes, _, _ = await driver.execute_query(
                    'UNWIND $node_uuids AS nid '
                    'MATCH (n:Entity {group_id:$group, uuid:nid})-[e:RELATES_TO {group_id:$group}]-(:Entity {group_id:$group}) '
                    'WITH DISTINCT e, startNode(e) AS a, endNode(e) AS b '
                    'WHERE any(uid IN e.episodes WHERE uid IN $uuids) AND ' + published_edge('e') + ' ' + edge_cols,
                    node_uuids=node_uuids, uuids=allowed_uuids, group=group, routing_='r')
                for row in by_nodes:
                    by_edge_uuid[row['uuid']] = dict(row)
            if legacy_ids:
                by_legacy, _, _ = await driver.execute_query(
                    'UNWIND $legacy_ids AS eid '
                    'MATCH (a:Entity {group_id:$group})-[e:RELATES_TO {group_id:$group, uuid:eid}]->(b:Entity {group_id:$group}) '
                    'WHERE (any(uid IN e.episodes WHERE uid IN $uuids) OR size(coalesce(e.episodes, [])) = 0) AND '
                    + published_edge('e') + ' ' + edge_cols,
                    legacy_ids=legacy_ids, uuids=allowed_uuids, group=group, routing_='r')
                for row in by_legacy:
                    by_edge_uuid.setdefault(row['uuid'], dict(row))
            edges = [by_edge_uuid[uid] for uid in sorted(by_edge_uuid)]
            episode_meta = [
                {k: row[k] for k in ("uuid", "valid_at", "conversation_id", "conversation_title", "actor", "actor_role")
                 if k in row}
                for row in (dict(ep) for ep in episodes)
            ]
            result = dict(
                message=f"Retrieved provenance for {len(allowed_uuids)} episode(s)",
                episodes=episode_meta,
                nodes=[_to_node_result(get_entity_node_from_record(row, driver.provider)) for row in nodes],
                edges=edges,
            )
            if not result["nodes"] and not result["edges"]:
                result["note"] = (
                    "No extracted entities or claims directly cite these episode UUIDs. "
                    "Call get_source_windows on the UUID(s) to read neighboring turns in the same conversation."
                )
            return result
        except Exception as exc:
            # Provider exceptions may contain queries, connection details or source data.
            return dict(error=f"Episode provenance lookup failed ({type(exc).__name__}); retry later.")


def _is_loopback(host: str) -> bool:
    import ipaddress
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


async def _warm_component(name, operation):
    try:
        # Startup has its own budget, independent of the much shorter per-prompt deadline.
        async with asyncio.timeout(30):
            await operation
    except Exception as exc:
        print(f"Reader startup could not warm {name} ({type(exc).__name__}).", file=sys.stderr)
        return "unavailable"
    return "ready"


async def _warm_entity_catalog(client, group):
    from wary.recall import node_reads
    if not group or not node_reads.supports_catalog(client.driver):
        return "disabled"
    if node_reads._catalog_ttl() <= 0:
        return "uncached"  # Reads explicitly load fresh rows on every request.
    return await _warm_component("entity catalog", node_reads.catalog_for_group(client.driver, group))


async def _warm_recall(service, group, server):
    """Warm the serving process using local reads and neutral model input before HTTP/SSE listens."""
    client = await service.get_client()
    readiness = dict(status="unprobed", claim_search="unprobed", reranker="unprobed",
                     entity_catalog=await _warm_entity_catalog(client, group))
    # Only initialize_local attaches these loopback Nomic / CPU MiniLM components.
    # API and BYOM inference may be metered; the catalog uses Neo4j alone.
    local = getattr(service, "local_components", None)
    if local is None:
        return readiness
    from wary.recall.hook_retrieve import CANDIDATES, GROUP_ASSERTIONS
    probe = "What did we decide previously?"
    empty = False

    async def search():
        import json
        nonlocal empty
        # Use the real floor hook's tool and limits. Decision context and grouped assertion
        # hydration run distinct database queries; a flat, unranked check cannot warm them.
        await server.list_tools()
        reply = await server.call_tool("search_claims", dict(query=probe, limit=CANDIDATES,
                                                            group_assertions=GROUP_ASSERTIONS))
        payload = reply.structured_content or json.loads(reply.content[0].text)
        if payload.get("status") == "reranker-unavailable":
            readiness["reranker"] = "unavailable"
            return
        hits = payload.get("assertions" if GROUP_ASSERTIONS else "claims")
        if reply.is_error or "error" in payload or not isinstance(hits, list):
            raise ValueError("Claim search did not return a valid tool result")
        empty = not hits
        if hits:
            readiness["reranker"] = "ready"

    async def rank():
        import math
        [(passage, score)] = await local.reranker.rank(probe, [probe])
        if passage != probe or not math.isfinite(score):
            raise ValueError("No finite score for the readiness passage")

    readiness["claim_search"] = await _warm_component("local claim search", search())
    if empty:
        # An empty group can legitimately bypass both model calls in the search above.
        readiness["claim_search"] = await _warm_component("local embedding", local.embedder.for_queries().create(probe))
        readiness["reranker"] = await _warm_component("local reranker", rank())
    readiness["status"] = ("ready" if readiness["claim_search"] == readiness["reranker"] == "ready" else "degraded")
    return readiness


def _register_health_route(server):
    from starlette.responses import JSONResponse

    retry_task = None
    retry_after = 0

    async def retry(service, group):
        nonlocal retry_after
        try:
            if (getattr(service, "local_components", None) is not None
                    and (getattr(service, "recall_readiness", None) or {}).get("status") != "ready"):
                service.recall_readiness = await _warm_recall(service, group, server.mcp)
            else:
                # Hosted models stay unprobed. This retries only a local database read.
                await _warm_entity_catalog(service.client, group)
        except Exception as exc:
            print(f"Reader readiness retry failed ({type(exc).__name__}).", file=sys.stderr)
        finally:
            retry_after = asyncio.get_running_loop().time() + 5

    @server.mcp.custom_route("/health", methods=["GET"])
    async def health_check(request):
        nonlocal retry_task
        payload = health_payload(server)
        if payload["status"] == "healthy":
            return JSONResponse(payload)
        svc = server.graphiti_service
        if (getattr(getattr(svc, "client", None), "driver", None) is not None and payload["group"]
                and (retry_task is None or retry_task.done()) and asyncio.get_running_loop().time() >= retry_after):
            retry_task = asyncio.create_task(retry(svc, payload["group"]))
        return JSONResponse(payload, status_code=503)


async def _run_server() -> None:
    import argparse
    import os

    global config, graphiti_service, mcp, MCP_INSTRUCTIONS, SOURCE_METADATA_FIELDS
    parser = argparse.ArgumentParser(description="Run the Wary Engine read-only MCP server")
    parser.add_argument("--config", type=Path, help="Path to YAML configuration file")
    parser.add_argument("--transport", choices=["sse", "stdio", "http"])
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    parser.add_argument("--tool-profile", choices=list(TOOL_PROFILES),
                        help="Exposed MCP tool surface: core (default, typed Wary tools) or full (+5 legacy Graphiti read tools)")
    parser.add_argument("--llm-provider")
    parser.add_argument("--api-key", help="Credential for the selected LLM endpoint")
    parser.add_argument("--embedder-provider")
    parser.add_argument("--embedder-api-key", help="Credential for the selected embedding endpoint")
    parser.add_argument("--database-provider", choices=["neo4j"])
    parser.add_argument("--model")
    parser.add_argument("--small-model")
    parser.add_argument("--temperature", type=float)
    parser.add_argument("--embedder-model")
    parser.add_argument("--group-id")
    parser.add_argument("--user-id")
    args = parser.parse_args()
    if args.config:
        os.environ["CONFIG_PATH"] = str(args.config)
        os.environ["WARY_CONFIG"] = str(args.config)
        owner._CONFIG_CACHE = None
    if args.llm_provider:
        os.environ["WARY_LLM_PROVIDER"] = args.llm_provider
    if args.embedder_provider:
        os.environ["WARY_EMBEDDER_PROVIDER"] = args.embedder_provider
    runtime_profile.configure()
    config = GraphitiConfig(args.config, cli_args=args)
    if config.server.transport != "stdio" and not _is_loopback(config.server.host):
        parser.error('personal HTTP and SSE listeners require a loopback host')
    SOURCE_METADATA_FIELDS = _source_metadata_fields()
    active_profile = resolve_tool_profile(tool_profile=config.server.tool_profile)
    MCP_INSTRUCTIONS = _build_mcp_instructions(tool_profile=active_profile)
    mcp = MCPServer("Wary Engine Read-Only MCP", instructions=MCP_INSTRUCTIONS)
    self_module = sys.modules[__name__]
    register_read_tools(self_module, tool_profile=active_profile)
    restrict(self_module, tool_profile=active_profile)

    _register_health_route(self_module)

    graphiti_service = GraphitiService(config, runtime_profile.SEMAPHORE_LIMIT)
    try:
        await graphiti_service.initialize()
    except runtime_profile.EmbeddingRegistryMissingError as exc:
        if runtime_profile.local():
            hint = (
                "The read-only MCP reader never writes to Neo4j. On a fresh empty local database, establish "
                "the local embedding space first with `wary database init-embeddings` (or run your first "
                "`wary ingest --profile local` with `WARY_LOCAL_ALLOW_EMPTY_REBUILD=1`), then start `wary serve` again."
            )
        else:
            hint = (
                "The read-only MCP reader never writes to Neo4j. On a fresh API-profile database, run your first "
                "`wary ingest --profile api ...` to establish the API embedding registry (do not run local-only "
                "`wary database init-embeddings` on an API-profile database), then start `wary serve` again."
            )
        print(f"wary serve error: {exc}\n  {hint}", file=sys.stderr)
        raise SystemExit(1) from None
    if config.server.transport == "stdio":
        # Direct MCP callers retain immediate access to lexical and traversal tools.
        asyncio.create_task(_warm_entity_catalog(await graphiti_service.get_client(), config.graphiti.group_id))
        await mcp.run_stdio_async()
    else:
        graphiti_service.recall_readiness = await _warm_recall(graphiti_service, config.graphiti.group_id, mcp)
        if config.server.transport == "sse":
            await mcp.run_sse_async(host=config.server.host, port=config.server.port)
        else:
            await mcp.run_streamable_http_async(host=config.server.host, port=config.server.port)


def main() -> None:
    import asyncio
    asyncio.run(_run_server())


if __name__ == "__main__":
    main()
