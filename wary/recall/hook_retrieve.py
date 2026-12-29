"""Retrieve accepted claims, exact subjects and optional source windows over MCP."""
from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime
import json
import math
import re
import time
from uuid import UUID

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner
from wary.graph import person_names
from wary.recall import supersession
from wary.recall.hook_queries import _content_tokens, _override
from wary.recall.hook_render import assertion_candidates, assertion_leaves, neutral_placement_enabled


CANDIDATES = 8        # results asked of each search


# Grouped assertions: groups multiple revisions of the same reviewed assertion via search_claims(group_assertions=True).
GROUP_ASSERTIONS = True


# Relevance floor on the local MiniLM cross-encoder's logit (rerank_score is its sigmoid).
# Calibrated 2026-11-28 across live real vs. quiet prompts: -5.0 (~0.0067, aligned with PASSAGE/ARTIFACT floors)
# drops near-zero quiet-turn noise ("weather today" -6.21, "hello there" -5.50, "Tokyo time" -8.08) while retaining
# real matches (-0.89..+7.34). Override via WARY_FLOOR_LOGIT if needed.
FLOOR_LOGIT = float(owner.env('FLOOR_LOGIT', '-5.0'))
FLOOR = 1 / (1 + math.exp(-FLOOR_LOGIT))


def unwrap_exceptions(exc: BaseException) -> list[BaseException]:
    """Recursively flatten nested BaseExceptionGroup/TaskGroup wrappers into leaf exceptions."""
    if isinstance(exc, BaseExceptionGroup):
        leaves: list[BaseException] = []
        for sub in exc.exceptions:
            leaves.extend(unwrap_exceptions(sub))
        return leaves or [exc]
    return [exc]


def format_error(exc: BaseException, limit: int = 300) -> str:
    """Format an exception with nested TaskGroup/ExceptionGroup wrappers stripped to leaf causes."""
    parts: list[str] = []
    for leaf in unwrap_exceptions(exc):
        msg = f'{type(leaf).__name__}: {leaf}'
        if msg not in parts:
            parts.append(msg)
    return '; '.join(parts)[:limit]


def _normalize_before(before: str | None) -> str | None:
    if before is None:
        return None
    from wary.recall.node_reads import normalize_before
    return normalize_before(before)


def matches(claims: list[dict]) -> bool:
    return any(c.get('rerank_score') is not None and c['rerank_score'] >= c.get('rerank_floor', _override('FLOOR', FLOOR)) for c in claims)


async def call(session, tool: str, arguments: dict, field: str) -> dict:
    response = await session.call_tool(tool, arguments)
    v2 = hasattr(response, 'structured_content')  # mcp 2 renamed the result fields to snake case
    structured = response.structured_content if v2 else response.structuredContent
    failed = response.is_error if v2 else response.isError
    if failed:
        detail = structured or (response.content[0].text if response.content else 'tool call failed')
        raise ValueError(f'{tool} error: {str(detail)[:300]}')
    payload = structured or json.loads(response.content[0].text)
    # Vendor TypedDict tools such as search_nodes use an MCP `result` envelope; Wary readers return dicts.
    if isinstance(payload.get('result'), dict) and field not in payload:
        payload = payload['result']
    if 'error' in payload or not isinstance(payload.get(field), list):
        raise ValueError(f"{tool} error: {payload.get('error', 'malformed reply')}")
    return payload


def _reader_call(session, tool: str, arguments: dict, field: str):
    return _override('call', call)(session, tool, arguments, field)


def retrieval_branches(texts, episodes=0, passages=0, artifacts=0, attachment_query: str | None = None):
    branches = [dict(stage=f'search_claims[{i+1}]', query=text, status='not_started') for i, text in enumerate(texts)]
    attach_query = (attachment_query or '').strip() or (texts[0] if texts else '')
    branches += [dict(stage=name, query=attach_query, status='not_started') for name, enabled in
                 [('search_episodes', episodes), ('search_passages', passages), ('search_artifacts', artifacts)]
                 if enabled and attach_query]
    return branches


def unsupported_setting(reason: str) -> dict:
    return dict(status='unavailable', selection='unsupported-configuration', error=reason, context='',
                searches=[], kept=[], omitted=[])


async def retrieve(url: str, texts: list[str], gate: bool=False, recent: int=0, episodes: int=0, limit: int=CANDIDATES, before: str | None=None, rerank: bool=True, passages: int=0, artifacts: int=0, progress: dict | None=None, projects: list | None=None, concurrent: bool=False, exclude_kinds: list[str] | None=None, retry_claims: bool=True, attachment_query: str | None=None) -> dict:
    """Read one session. A gated search checks the first result before searching further, then reads episodes
    and attachments in order. Ungated claim and attachment reads overlap, with completed results retained in
    request order. Episodes follow the claims. retry_claims allows flat and unscoped retries. before cuts source time.
    The concurrent keyword is retained for existing callers; ungated searches always overlap."""
    before = _normalize_before(before)
    cut = dict(before=before) if before else {}
    claim_cut = dict(cut, exclude_kinds=exclude_kinds) if exclude_kinds is not None else cut
    order = {} if rerank else dict(rerank=False)
    from mcp import ClientSession
    try:
        from mcp.client.streamable_http import streamable_http_client as transport
    except ImportError:
        from mcp.client.streamable_http import streamablehttp_client as transport
    out = progress if progress is not None else {}
    out.update(searches=[], recent=[], episodes=[], passages=[], retrieval_stage='connect')
    if recent:
        raise ValueError('recent must be 0. The reader does not expose a latest-record feed.')
    attach_query = (attachment_query or '').strip() or (texts[0] if texts else '')
    branches = retrieval_branches(texts, episodes, passages, artifacts, attachment_query=attach_query)
    out['branch_coverage'] = branches

    async def branch(session, stage, tool, arguments, field):
        row = next((b for b in branches if b['stage'] == stage))
        row['status'] = 'running'
        row.pop('error', None)
        row.pop('count', None)
        start = time.perf_counter()
        try:
            payload = await _reader_call(session, tool, arguments, field)
            row.update(status='complete', count=len(payload[field]))
            return payload
        except BaseException as exc:
            leaves = unwrap_exceptions(exc)
            leaf = leaves[0]
            row.update(status='cancelled' if isinstance(leaf, asyncio.CancelledError) else 'failed', error=type(leaf).__name__)
            raise
        finally:
            row['seconds'] = time.perf_counter() - start
    started = time.perf_counter()
    async with transport(url) as (read, write, *_):
        async with ClientSession(read, write) as session:
            out['retrieval_stage'] = 'initialize'
            await session.initialize()
            requested = {name for name, enabled in [('search_passages', passages), ('search_artifacts', artifacts)] if enabled}
            if requested:
                from mcp.types import PaginatedRequestParams
                out['retrieval_stage'] = 'check optional tools'
                page = await session.list_tools()
                available = {tool.name for tool in page.tools}
                while requested - available and (cursor := (getattr(page, 'next_cursor', None) or getattr(page, 'nextCursor', None))):
                    page = await session.list_tools(params=PaginatedRequestParams(cursor=cursor))
                    available.update((tool.name for tool in page.tools))
                if (missing := (requested - available)):
                    out['configuration_error'] = 'Reader does not provide the configured hook tools: ' + ', '.join(sorted(missing))
                    return out

            async def one_search(number: int, text: str, stage: str) -> dict:
                project = projects[number] if projects and number < len(projects) else None
                start = time.perf_counter()
                arguments = dict(query=text, limit=limit, verbose=True, **claim_cut, **order)
                grouped = None
                if _override('GROUP_ASSERTIONS', GROUP_ASSERTIONS):
                    try:
                        answer = await branch(session, stage, 'search_claims', dict(arguments, group_assertions=True, **dict(project=project) if project else {}), 'assertions')
                        units = assertion_candidates(answer['assertions'])
                        grouped = dict(grouped=True, units=len(answer['assertions']), counts=answer.get('counts'), candidate_window=answer.get('candidate_window'), ordering=answer.get('ordering'), limitations=answer.get('limitations'), units_without_leaves=len(answer['assertions']) - len(units))
                        answer['claims'] = units
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        if not retry_claims:
                            raise
                        grouped, answer = (dict(grouped=False, grouped_fallback=f'{type(exc).__name__}: {exc}'[:300]), None)
                if grouped and grouped.get('grouped'):
                    payload = answer
                else:
                    payload = await branch(session, stage, 'search_claims', dict(arguments, project=project) if project else arguments, 'claims')
                scope = (payload.get('retrieval') or {}).get('project_scope') if project else None
                unresolved = bool(project) and (scope or {}).get('status') not in ('resolved', 'resolved_set')
                if unresolved and retry_claims:
                    payload = await branch(session, stage, 'search_claims', arguments, 'claims')
                if rerank and any((c.get('rerank_score') is None for c in payload['claims'])):
                    reasons = sorted({c.get('rerank_reason') for c in payload['claims'] if c.get('rerank_score') is None and c.get('rerank_reason')})
                    row = next((b for b in branches if b['stage'] == stage))
                    if 'classifier disabled' in reasons:
                        row.update(status='failed', error='rerank classifier disabled')
                        out['configuration_error'] = 'Reader returned records without requested rerank scores because API claim reranking is disabled (rerank_max_passages=0 / hybrid-unscored). Set rerank_max_passages > 0 for scored hook selection, or switch to the local profile with MiniLM reranking.'
                        return dict(query=text, group=payload.get('group'), seconds=time.perf_counter() - start, claims=payload['claims'], retrieval=payload.get('retrieval'), **grouped or {}, **dict(project=project, project_scope=scope, project_unresolved=unresolved) if project else {})
                    suffix = f" ({', '.join(reasons)})" if reasons else ''
                    row.update(status='failed', error=f'missing rerank score{suffix}')
                    raise ValueError(f'search_claims returned records without requested rerank scores{suffix}')
                return dict(query=text, group=payload.get('group'), seconds=time.perf_counter() - start, claims=payload['claims'], retrieval=payload.get('retrieval'), **grouped or {}, **dict(project=project, project_scope=scope, project_unresolved=unresolved) if project else {})

            async def read_episodes():
                out['retrieval_stage'] = 'search_episodes'
                out['episodes'] = (await branch(session, 'search_episodes', 'search_episodes', dict(query=attach_query, limit=episodes, **cut), 'episodes'))['episodes']

            async def optional(field, count, error_key):
                tool = 'search_' + field
                if gate:
                    out['retrieval_stage'] = tool
                out[field] = []
                try:
                    payload = await branch(session, tool, tool, dict(query=attach_query, limit=count, **cut), field)
                    out[field] = payload[field]
                except Exception as exc:
                    out[error_key] = f'{type(exc).__name__}: {exc}'[:300]
            attachments = [(field, count, error_key) for field, count, error_key in [('passages', passages, 'passage_error'), ('artifacts', artifacts, 'artifact_error')] if count and attach_query]
            if gate:
                for number, text in enumerate(texts):
                    if out['searches'] and (not matches(out['searches'][0]['claims'])):
                        for pending in branches:
                            if pending['stage'].startswith('search_claims') and pending['status'] == 'not_started':
                                pending['status'] = 'gated_after_prompt_no_match'
                        break
                    out['retrieval_stage'] = f'search_claims[{number + 1}]'
                    out['searches'].append(await one_search(number, text, out['retrieval_stage']))
                    if out.get('configuration_error'):
                        return out
                if episodes and attach_query:
                    await read_episodes()
                for attachment in attachments:
                    await optional(*attachment)
            else:
                slots = [None] * len(texts)
                errors = [None] * len(texts)

                async def store_search(number, text):
                    try:
                        slots[number] = await one_search(number, text, f'search_claims[{number + 1}]')
                        out['searches'] = [result for result in slots if result is not None]
                    except Exception as exc:
                        errors[number] = format_error(exc)
                        out['search_failures'] = [error for error in errors if error is not None]
                        raise

                async def read_claims():
                    results = await asyncio.gather(*(store_search(n, text) for n, text in enumerate(texts)), return_exceptions=True)
                    if results and (not out['searches']):
                        raise results[0]
                    if episodes and attach_query:
                        await read_episodes()
                out['retrieval_stage'] = 'retrieval[concurrent]'
                try:
                    results = await asyncio.gather(read_claims(), *(optional(*a) for a in attachments), return_exceptions=True)
                    for result in results:
                        if isinstance(result, BaseException):
                            raise result
                finally:
                    interrupted = [b['stage'] for b in branches if b['status'] == 'cancelled']
                    if len(interrupted) == 1:
                        out['retrieval_stage'] = interrupted[0]
                    elif len(interrupted) > 1:
                        out['retrieval_stage'] = 'retrieval[concurrent]'
    out['retrieval_stage'] = 'complete'
    out['retrieval_seconds'] = time.perf_counter() - started
    return out


# Kept records' nodes (2026-11-13). Receipt telemetry only: nothing is injected or selected from it. Every record is
# an edge between two nodes, so a record the judge kept already names exactly which things the turn touched, with no
# name to guess and nothing that depends on how the graph is organized today. The
# receipt gets each kept record's two node uuids, read with the reader's existing get_entity_edge. It is the first
# hop of starting from a node; the second, a node's own decisions and corrections, waits for the graph side's read.
# A failure is written to the receipt and changes nothing else. Switch back: False.
KEPT_NODES = True
KEPT_NODES_SECONDS = 8.0  # generous ceiling for post-assembly kept_nodes / node_hop lookup


async def edge_nodes(url: str, edges: list[str]) -> dict:
    """Edge uuid -> its source and target node uuids, from the reader's get_entity_edge; one session, all at once."""
    from mcp import ClientSession
    try:
        from mcp.client.streamable_http import streamable_http_client as transport
    except ImportError:
        from mcp.client.streamable_http import streamablehttp_client as transport

    async def one(session, uuid):
        response = await session.call_tool('get_entity_edge', dict(uuid=uuid))
        v2 = hasattr(response, 'structured_content')
        payload = (response.structured_content if v2 else response.structuredContent) or json.loads(response.content[0].text)
        if isinstance(payload, dict) and payload.get('error'):
            raise ValueError(str(payload['error'])[:200])
        edge = payload.get('result') if isinstance(payload, dict) and isinstance(payload.get('result'), dict) else payload
        if not isinstance(edge, dict) or not edge.get('source_node_uuid'):
            raise ValueError(str(payload)[:200])
        return dict(source_node_uuid=edge.get('source_node_uuid'), target_node_uuid=edge.get('target_node_uuid'),
                    edge_name=edge.get('name'))
    async with transport(url) as (read, write, *_):
        async with ClientSession(read, write) as session:
            await session.initialize()
            answers = await asyncio.gather(*(one(session, u) for u in edges), return_exceptions=True)
    return {u: (a if isinstance(a, dict) else dict(error=f'{type(a).__name__}: {a}'[:200])) for u, a in zip(edges, answers)}


def kept_nodes(url: str, kept: list[dict]) -> dict:
    """The receipt's kept_nodes: for each kept record and each other leaf of its assertion, the record, its edge uuid
    and that edge's two nodes. In the graph's convention the target is the record's subject and the source its actor."""
    leaves = [leaf for c in kept for leaf in assertion_leaves(c) if leaf.get('uuid') and 'artifact' not in leaf
              and 'passage' not in leaf]
    if not leaves:
        return dict(records=[])
    start = time.perf_counter()
    nodes: dict[str, dict] = {}
    missing: list[str] = []
    for leaf in leaves:
        uid = leaf['uuid']
        src, tgt = leaf.get('source_node_uuid'), leaf.get('target_node_uuid')
        if src and tgt:
            nodes[uid] = dict(source_node_uuid=src, target_node_uuid=tgt, edge_name=leaf.get('kind'))
        elif uid not in nodes and uid not in missing:
            missing.append(uid)
    if missing:
        lookup_edges = _override('edge_nodes', edge_nodes)
        try:
            nodes.update(asyncio.run(asyncio.wait_for(lookup_edges(url, missing), KEPT_NODES_SECONDS)))
        except BaseException as exc:  # noqa: BLE001 - telemetry must never cost the turn its memory
            if isinstance(exc, KeyboardInterrupt):
                raise
            if not nodes:
                return dict(records=[], error=format_error(exc), seconds=time.perf_counter() - start)
            for uid in missing:
                nodes.setdefault(uid, dict(error=format_error(exc)))
    return dict(records=[dict(record=leaf['record'], uuid=leaf['uuid'], kind=leaf.get('kind'), **nodes.get(leaf['uuid'], {}))
                         for leaf in leaves], seconds=time.perf_counter() - start)


# Node hop: for records judged directly relevant in Pass 1 (or high-confidence calibrated `similar`
# hits when no `direct` claim was kept), follow their non-actor subject nodes (and bounded 1-hop
# reviewed/linked neighbors on live turns) to surface unseen standing claims, strictly filtered for
# mega-hubs/hygiene and re-judged in Pass 2 before anything enters context.
# Override via WARY_NODE_HOP=0|false|no|off to disable.
NODE_HOP = (owner.env('NODE_HOP', '1') or '1').strip().lower() not in ('0', 'false', 'no', 'off')
NODE_HOP_KINDS = ('DECISION', 'CORRECTION', 'REQUIREMENT', 'PRINCIPLE', 'STATE_EVENT')
NODE_HOP_MAX_SUBJECTS = 6
NODE_HOP_MAX_NEIGHBORS = 4
NODE_HOP_LIMIT_PER_NODE = 20
NODE_HOP_MAX_CANDIDATES = 8
NODE_HOP_MEGA_HUB_CLAIMS = 40
NODE_HOP_MEGA_HUB_INCOMING = 60
NODE_HOP_MEGA_HUB_INCOMING_KEEP = 4
NODE_HOP_HUB_BARRIER_LABELS = frozenset({'Person', 'User', 'Actor', 'Assistant'})
_DEFAULT_NODE_HOP_SIMILAR_MIN_P_KEEP = 0.70


def _parse_node_hop_similar_min_p_keep(raw, *, default: float = _DEFAULT_NODE_HOP_SIMILAR_MIN_P_KEEP) -> float:
    """Parse a finite (0.0, 1.0] p_keep threshold, falling back cleanly to default on invalid values."""
    if raw is None or isinstance(raw, bool):
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(value) or not (0.0 < value <= 1.0):
        return default
    return value


NODE_HOP_SIMILAR_MIN_P_KEEP = _parse_node_hop_similar_min_p_keep(owner.env('NODE_HOP_SIMILAR_MIN_P_KEEP'))
_BRIDGE_FORBIDDEN_LABELS = frozenset({'Person', 'User', 'Actor'})
HOOK_INCOMING_MEMBERS_CAP = 6


def _bridge_link_predicate(link: dict) -> str | None:
    if not isinstance(link, dict):
        return None
    link_type = link.get('type')
    if not isinstance(link_type, str) or not link_type:
        return None
    for alias_key in ('predicate', 'relation'):
        if alias_key in link and link[alias_key] != link_type:
            return None
    return link_type


def _is_bridge_link_candidate(link: dict) -> bool:
    if not isinstance(link, dict):
        return False
    from wary.graph import records
    if link.get('contract') == owner.contract('librarian-bridge'):
        return True
    return any(link.get(k) in records.BRIDGE_KINDS for k in ('type', 'predicate', 'relation'))


def _bridge_link_endpoints(link: dict) -> tuple[dict | None, dict | None]:
    nav_from = link.get('navigation_from')
    nav_to = link.get('navigation_to')
    if isinstance(nav_from, dict) and isinstance(nav_to, dict):
        return nav_from, nav_to
    return None, None


def _is_valid_reviewed_bridge_link(link: dict, *, before: str | None = None) -> bool:
    """Validate reviewed structural bridge link payloads strictly (withheld when `before` is set)."""
    if before is not None or not isinstance(link, dict):
        return False
    from wary.graph import records
    if link.get('contract') != owner.contract('librarian-bridge'):
        return False
    pred = _bridge_link_predicate(link)
    if pred not in records.BRIDGE_KINDS:
        return False
    edge_uuid = link.get('edge_uuid')
    if not isinstance(edge_uuid, str) or not edge_uuid.strip():
        return False
    if link.get('committed') is not True:
        return False
    if link.get('current') is not True:
        return False
    if link.get('source_time_known') is not False:
        return False
    if 'invalid_at' not in link or link.get('invalid_at') is not None:
        return False
    if link.get('stance') != 'reviewed':
        return False
    reviewed_by = link.get('reviewed_by')
    if not isinstance(reviewed_by, str) or not reviewed_by.strip():
        return False
    episodes = link.get('episodes')
    if not isinstance(episodes, list) or not episodes:
        return False
    for ep in episodes:
        if not isinstance(ep, str):
            return False
        try:
            if str(UUID(ep)) != ep:
                return False
        except (ValueError, AttributeError):
            return False
    direction = link.get('navigation_direction')
    if direction not in ('outgoing', 'incoming'):
        return False
    from_node = link.get('from_node')
    to_node = link.get('to_node')
    nav_from = link.get('navigation_from')
    nav_to = link.get('navigation_to')
    for node_ref in (from_node, to_node, nav_from, nav_to):
        if not isinstance(node_ref, dict):
            return False
        uid = node_ref.get('uuid')
        name = node_ref.get('name')
        if not isinstance(uid, str) or not uid.strip():
            return False
        if not isinstance(name, str) or not name.strip():
            return False
        if _BRIDGE_FORBIDDEN_LABELS & set(node_ref.get('labels') or ()):
            return False
    if from_node['uuid'] == to_node['uuid']:
        return False
    if direction == 'outgoing':
        if nav_from['uuid'] != from_node['uuid'] or nav_to['uuid'] != to_node['uuid']:
            return False
    else:
        if nav_from['uuid'] != to_node['uuid'] or nav_to['uuid'] != from_node['uuid']:
            return False
    return True


def hook_incoming_members_enabled() -> bool:
    """Opt-in flag (`WARY_HOOK_INCOMING_MEMBERS=1`, default off) enabling bounded incoming PART_OF expansion."""
    return (owner.env('HOOK_INCOMING_MEMBERS', '0') or '0').strip().lower() in ('1', 'true', 'yes', 'on')

# Subject discovery is independent of a direct record. These are transport/work bounds, not relevance thresholds:
# the existing judge still decides whether the resulting evidence bears on this turn.
SUBJECT_SEARCH = True
RANKED_SUBJECT_SEARCH = False
SUBJECT_NODES = 10  # vendor search_nodes default; distinct UUIDs across the turn's queries
SUBJECT_CLAIM_BATCH = 4      # small chunks so one giant hub node never starves sibling specific nodes
SUBJECT_SECONDS = 30.0       # generous ambient cap so literal subject lookup completes without starving the judge
SUBJECT_RECALL_SECONDS = 45.0  # headroom for explicit factual-recall source windows (e.g. specific product or hardware specs)


DISCOURSE_WORDS = frozenset(
    'it we you me us they them go work read turn context session records sources recent'.split())
GENERIC_MENTIONS = person_names.FUNCTION_WORDS | person_names.OPENERS | DISCOURSE_WORDS


def _is_hyphen_compound_fragment(span: dict, texts: list[str] | None) -> bool:
    """True when a matched mention sits directly inside a hyphenated compound (e.g. 're-enablement' -> 'Enablement')."""
    if not texts:
        return False
    ti = span.get('text_index')
    start = span.get('start')
    end = span.get('end')
    if not isinstance(ti, int) or not isinstance(start, int) or not isinstance(end, int):
        return False
    if ti < 0 or ti >= len(texts):
        return False
    src = texts[ti]
    if start >= 2 and src[start - 1] == '-' and src[start - 2].isalnum():
        return True
    if end + 1 < len(src) and src[end] == '-' and src[end + 1].isalnum():
        return True
    return False


def literal_mention_matches(matches: list[dict], texts: list[str] | None = None) -> list[dict]:
    """Filter each exact stored name or alias before ambiguous identities compete for the literal node budget."""
    accepted = []
    for node in matches:
        if person_names.is_owner(node['name']):
            continue
        is_person = 'Person' in node['labels']
        if is_person and not person_names.shareable(node['name']):
            continue
        occurrences = []
        for span in node.get('mentions') or []:
            stored, matched = span['stored'], span['matched']
            term = stored.casefold()
            acronym = len(stored) <= 3 and stored.isupper() and stored.isalpha()
            if term != matched.casefold() or (acronym and stored != matched):
                continue
            if _is_hyphen_compound_fragment(span, texts):
                continue
            if (person_names.is_owner(stored) or term in person_names.GENERIC_THINGS
                    or term in person_names.GENERIC_PHRASES or (not acronym and term in GENERIC_MENTIONS)):
                continue
            if is_person and not person_names.shareable(stored):
                continue
            if any(not person_names.thing_shareable(label, stored) for label in node['labels']
                   if label in person_names.THING_LABELS):
                continue
            occurrences.append(span)
        if occurrences:
            accepted.append(dict(node, mentions=occurrences))
    return accepted


def subject_properties(node: dict, before: str | None) -> list[dict]:
    """Source-pinned domain fields; undated properties cannot answer a historical cutoff."""
    if before:
        return []
    attrs = node.get('attributes') or {}
    if not isinstance(attrs, dict):
        return []
    if not attrs.get(owner.prop('contract')):
        return []
    try:
        witnesses = json.loads(attrs.get(owner.prop('attribute_evidence')) or '{}')
    except (TypeError, ValueError):
        return []
    if not isinstance(witnesses, dict):
        return []
    out = []
    for field in sorted(witnesses):
        value, spans = attrs.get(field), witnesses.get(field)
        if (not isinstance(field, str) or field.startswith(owner.PROP_PREFIX) or value is None
                or not isinstance(value, (str, int, float, bool, list))
                or isinstance(value, str) and not value.strip() or not isinstance(spans, list)):
            continue
        checked = [s for s in spans if isinstance(s, dict) and
                   all(isinstance(s.get(k), str) and s[k].strip() for k in ('source_ref', 'native_id', 'quote')) and
                   s.get('role', 'user') == 'user' and s.get('match', 'exact') == 'exact']
        if checked:
            out.append(dict(field=field, value=value, evidence=checked))
    return out


_GENERIC_PLACEMENT_LABELS = frozenset({'Topic', 'Artifact'})
_PROPER_IDENTITY_LABELS = frozenset({'Project', 'Person', 'Organization', 'Software', 'Hardware', 'Document', 'Service', 'Tool'})
_PLAIN_COMMON_WORD = re.compile(r'^[A-Za-z][a-z]{2,}$')
GENERIC_PROJECT_WORDS = frozenset({
    'project', 'projects', 'system', 'systems', 'list', 'build', 'builds', 'plan', 'plans', 'task', 'tasks',
    'work', 'workflow', 'status', 'dev', 'development', 'implementation', 'design', 'setup', 'config',
    'configuration', 'engine', 'app', 'apps', 'tool', 'tools', 'model', 'review', 'update', 'guide',
    'guidance', 'management', 'deployment', 'strategy', 'harness', 'investigation', 'pilot', 'chat',
    'session', 'memory', 'agent', 'agents', 'issue', 'issues', 'test', 'testing', 'full', 'new', 'current',
    'local', 'using', 'personal', 'internal', 'base', 'file', 'files', 'data', 'code', 'repo', 'phase',
    'step', 'run', 'runs', 'active', 'change', 'changes', 'fix', 'fixes', 'cleanup', 'audit',
})
_GENERIC_SINGLE_WORD_PROJECT_NODES = GENERIC_PROJECT_WORDS | frozenset({
    'hook', 'hooks', 'release', 'branch', 'feature', 'service', 'services', 'keyword', 'keywords',
    'script', 'scripts', 'prompt', 'prompts', 'record', 'records', 'claim', 'claims', 'graph',
    'node', 'nodes', 'study', 'enablement', 'report', 'error', 'bug', 'check', 'doc', 'docs',
    'client', 'server',
})
GENERIC_SOFTWARE_WORDS = frozenset({
    'hook', 'hooks', 'memory', 'script', 'scripts', 'service', 'services', 'prompt', 'prompts',
    'feature', 'branch', 'release', 'review', 'build', 'tool', 'tools', 'app', 'apps', 'system',
    'engine', 'model', 'agent', 'client', 'server', 'code', 'file', 'files', 'test', 'tests',
    'check', 'report', 'log', 'logs', 'cache', 'index', 'store', 'graph', 'node', 'query',
    'search', 'config', 'setup', 'workflow', 'pipeline', 'plugin', 'skill', 'command',
})
_GENERIC_SOFTWARE_LABELS = frozenset({'Software', 'Tool', 'Service'})
_SPECIFIC_NON_SOFTWARE_LABELS = frozenset({'Person', 'Organization', 'Hardware', 'Document'})


def _is_generic_placement_node(node: dict) -> bool:
    """True for generic Topic/Artifact nodes without a distinctive entity label."""
    labels = set(node.get('labels') or ())
    return bool(labels & _GENERIC_PLACEMENT_LABELS) and not (labels & _PROPER_IDENTITY_LABELS)


def _is_single_word_common_noun_node(node: dict, occs: list[tuple[tuple, int, dict]]) -> bool:
    """True when a generic Topic/Artifact node only matched via a single plain word (e.g. 'bar', 'mods', 'buttons'),
    when a Project node is a single generic task/project word (e.g. 'build', 'Memory', 'review'),
    or when a Software/Tool/Service node is a single generic software noun (e.g. 'hook', 'memory', 'service')."""
    if not occs:
        return False
    name = (node.get('name') or '').strip()
    if not _PLAIN_COMMON_WORD.fullmatch(name):
        return False
    if not all(len(k[3].split()) == 1 and re.fullmatch(r'[a-z]{3,}', k[3]) for k, _, _ in occs):
        return False
    if _is_generic_placement_node(node):
        return True
    labels = set(node.get('labels') or ())
    low = name.casefold()
    if 'Project' in labels and low in _GENERIC_SINGLE_WORD_PROJECT_NODES:
        return True
    if (labels & _GENERIC_SOFTWARE_LABELS) and not (labels & _SPECIFIC_NON_SOFTWARE_LABELS):
        return low in GENERIC_SOFTWARE_WORDS
    return False


async def subject_candidates(url: str, texts: list[str], before: str | None = None, progress: dict | None = None,
                             mention_texts: list[str] | None = None, route: str = 'literal',
                             source_recall: bool = False, context_tokens: frozenset[str] = frozenset()) -> dict:
    """Discover distinct candidate subjects, then read eligible incoming typed claims; no referent is merged."""
    from wary.graph import records
    from mcp import ClientSession
    try:
        from mcp.client.streamable_http import streamable_http_client as transport
    except ImportError:
        from mcp.client.streamable_http import streamablehttp_client as transport
    before = _normalize_before(before)
    subject_limit = _override('SUBJECT_NODES', SUBJECT_NODES)
    nodes, searches, batches, rows, links, overflow, withheld_links = {}, [], [], [], [], [], []
    state = progress if progress is not None else {}
    if route not in ('literal', 'ranked'):
        raise ValueError('Unknown subject discovery route.')
    state.update(route=route, stage='connect', nodes=nodes, searches=searches, rows=rows, links=links,
                 unresolved_capacity=overflow, withheld_links=withheld_links, link_error=None, link_withheld=None,
                 kinds=[], read_errors=[], mention_error=None, mentions=[], mention_capacity=[],
                 generic_mentions_skipped=[])
    prefetch_tasks: list[asyncio.Task] = []
    @contextlib.asynccontextmanager
    async def _cancel_pending():
        try:
            yield
        finally:
            for task in prefetch_tasks:
                if not task.done():
                    task.cancel()
    async with transport(url) as (read, write, *_):
        async with ClientSession(read, write) as session, _cancel_pending():
            state['stage'] = 'initialize'
            await session.initialize()
            kinds = list(dict.fromkeys(records.KINDS + records.LINK_KINDS + records.EMAIL_KINDS +
                                       records.PHILOSOPHY_KINDS + records.WORLD_KINDS + records.LENS_KINDS))
            state['kinds'] = kinds
            async def read_subjects(ids, stage):
                state['stage'] = stage
                batch_size = max(1, _override('SUBJECT_CLAIM_BATCH', SUBJECT_CLAIM_BATCH))
                def _is_single_word_project_hub(uid: str) -> bool:
                    nd = (nodes.get(uid) or {}).get('node') or {}
                    labels = nd.get('labels') or []
                    name = (nd.get('name') or '').strip()
                    return 'Project' in labels and len(name.split()) == 1
                non_hubs = [uid for uid in ids if not _is_single_word_project_hub(uid)]
                hubs = [uid for uid in ids if _is_single_word_project_hub(uid)]
                # Keep single-word Project hubs isolated in solo chunks so a slow hub read never stalls specific nodes.
                chunks = [non_hubs[i:i + batch_size] for i in range(0, len(non_hubs), batch_size)]
                chunks.extend([[uid] for uid in hubs])
                async def one(chunk):
                    arguments = dict(node_uuids=chunk, kinds=kinds, limit_per_node=50, verbose=True)
                    if before:
                        arguments['before'] = before
                    try:
                        rows.extend((await _reader_call(session, 'get_node_claims', arguments, 'results'))['results'])
                    except Exception as exc:
                        for uid in chunk:
                            state['read_errors'].append(dict(stage=stage, node_uuid=uid,
                                                             error=f'{type(exc).__name__}: {exc}'[:300]))
                await asyncio.gather(*(one(chunk) for chunk in chunks))
            # Match literal turn/session text against the complete group catalog, independently of search ranking.
            # Keep all typed identities sharing a matched span together; record groups that do not fit.
            literal_texts = list(dict.fromkeys(t for t in (texts[:1] if mention_texts is None else mention_texts) if t))
            state['mention_inputs'] = literal_texts if route == 'literal' else []
            mention_reply = None
            matches = []
            prefetch_query = ''
            prefetch_task = None
            async def finish_recall():
                if route == 'literal' and source_recall and literal_texts and mention_reply is not None:
                    recall = state['source_recall'] = {'status': 'reading'}
                    try:
                        state['source_windows'] = await asyncio.wait_for(
                            recall_windows(session, dict(mention_reply, matches=matches), rows, before, recall,
                                           literal_texts[0], prefetched=(prefetch_query, prefetch_task)),
                            SOURCE_RECALL_SECONDS)
                    except Exception as exc:
                        recall.update(status='unavailable', error=f'{type(exc).__name__}: {exc}'[:300])
            try:
                if route != 'literal' or not literal_texts:
                    raise StopAsyncIteration
                if source_recall:
                    early = RECOMMENDATION_TARGET.search(literal_texts[0])
                    if early:
                        early_lit = (early['after'] or early['before']).strip(' \t"\'`').casefold()
                        if 3 <= len(early_lit) <= 80 and any(ch.isalnum() for ch in early_lit):
                            prefetch_query = _normalize_recall_query(early_lit)
                            prefetch_task = asyncio.create_task(_reader_call(
                                session, 'search_episodes',
                                dict(query=prefetch_query, limit=12, before=before), 'episodes'))
                            prefetch_tasks.append(prefetch_task)
                state['stage'] = 'resolve_mentions'
                mention_reply = await _reader_call(session, 'resolve_mentions', dict(texts=literal_texts), 'matches')
                matches = literal_mention_matches(mention_reply['matches'], texts=literal_texts)
                state['mentions'] = [dict(uuid=m['uuid'], name=m['name'], labels=m['labels'],
                                          mentions=m.get('mentions', [])) for m in matches]
                groups = {}
                for m in matches:
                    for mention in m.get('mentions') or []:
                        key = (mention['text_index'], mention['start'], mention['end'], mention['matched'].casefold())
                        groups.setdefault(key, {})[m['uuid']] = m
                # Track nodes reached ONLY through a single-word multi-homonym alias (not exact node name),
                # so link expansion does not flood the pool with unrelated parent projects.
                uid_occurrences: dict[str, list[tuple[tuple, int, dict]]] = {}
                for key, grp in groups.items():
                    for uid, node in grp.items():
                        uid_occurrences.setdefault(uid, []).append((key, len(grp), node))
                ambiguous_alias_nodes: dict[str, str] = {}
                common_noun_nodes: dict[str, str] = {}
                for uid, occs in uid_occurrences.items():
                    if occs and all(
                        gsize > 1 and len(k[3].split()) == 1
                        and (nd.get('name') or '').strip().casefold() != k[3]
                        for k, gsize, nd in occs
                    ):
                        ambiguous_alias_nodes[uid] = occs[0][0][3]
                    if occs and _is_single_word_common_noun_node(occs[0][2], occs):
                        common_noun_nodes[uid] = occs[0][0][3]
                state['ambiguous_alias_nodes'] = ambiguous_alias_nodes
                state['common_noun_nodes'] = common_noun_nodes
                # An assistant's name can locate a transcript. Reading every claim on the
                # assistant is useful only when explicit recall actually resolves to it.
                recall_target = recall_subject({'matches': matches}, literal_texts[0]) if source_recall else None
                targeted_ids = recall_target[1] if recall_target else set()
                # Overlapping occurrences connect identity sets: capacity must never split a collision indirectly.
                components = []
                for key in sorted(groups, key=lambda k: (k[0], k[1], -(k[2] - k[1]), k[3])):
                    group = {uid: node for uid, node in groups[key].items()
                             if 'Assistant' not in node['labels'] or uid in targeted_ids}
                    if not group:
                        continue
                    joined = [c for c in components if set(c['nodes']) & set(group)]
                    keys = [key]
                    for component in joined:
                        group.update(component['nodes'])
                        keys.extend(component['keys'])
                        components.remove(component)
                    components.append(dict(keys=keys, nodes=group))
                components.sort(key=lambda c: (
                    (1 if not source_recall and all(uid in common_noun_nodes for uid in c['nodes']) else 0),
                    min((k[0], k[1], -(k[2] - k[1]), k[3]) for k in c['keys']),
                ))
                for component in components:
                    key = min(component['keys'], key=lambda k: (k[0], k[1], -(k[2] - k[1]), k[3]))
                    group = component['nodes']
                    fresh = [uid for uid in group if uid not in nodes]
                    if (not source_recall and fresh and len(group) >= 3
                            and all(uid in common_noun_nodes for uid in group)):
                        state['generic_mentions_skipped'].append(dict(
                            text_index=key[0], start=key[1], end=key[2],
                            matched=key[3], omitted_uuids=fresh,
                            reason='generic common-noun homonym group',
                        ))
                        continue
                    if len(nodes) + len(fresh) > subject_limit:
                        state['mention_capacity'].append(dict(text_index=key[0], start=key[1], end=key[2],
                                                              matched=key[3], omitted_uuids=fresh))
                        continue
                    for uid, node in group.items():
                        basis = f'literal text {key[0]} [{key[1]}:{key[2]}]: {key[3]}'
                        if uid not in nodes:
                            nodes[uid] = dict(node=node, queries=[])
                        if basis not in nodes[uid]['queries']:
                            nodes[uid]['queries'].append(basis)
                if nodes:
                    if source_recall:
                        await read_subjects(list(nodes), 'mention_claims')
                    else:
                        specific_ids = [uid for uid in nodes if uid not in common_noun_nodes]
                        generic_ids = [uid for uid in nodes if uid in common_noun_nodes]
                        if specific_ids:
                            await read_subjects(specific_ids, 'mention_claims')
                        if generic_ids:
                            await read_subjects(generic_ids, 'mention_claims_generic')
            except StopAsyncIteration:
                pass
            except Exception as exc:  # older reader or failed literal route; keep independent search available
                state['mention_error'] = f'{type(exc).__name__}: {exc}'[:300]
            direct_limit = subject_limit // 2
            for number, query in enumerate(texts if route == 'ranked' else []):
                state['stage'] = 'search_nodes'
                response = await _reader_call(session, 'search_nodes', dict(query=query, max_nodes=subject_limit), 'nodes')
                found = response['nodes']
                searches.append(dict(query=query, returned=len(found), at_limit=len(found) >= subject_limit))
                batches.append((query, found))
                # Give each remaining query an initial share; read completed subjects before a later search can stall.
                remaining_queries = len(texts) - number
                quota = max(1, (direct_limit - len(nodes) + remaining_queries - 1) // remaining_queries)
                fresh = []
                for node in found:
                    uid = node.get('uuid')
                    if not uid:
                        continue
                    if uid not in nodes and len(fresh) < quota and len(nodes) < direct_limit:
                        nodes[uid] = dict(node=node, queries=[])
                        fresh.append(uid)
                    if uid in nodes and query not in nodes[uid]['queries']:
                        nodes[uid]['queries'].append(query)
                if fresh:
                    await read_subjects(fresh, 'direct_claims')
            if not nodes:
                await finish_recall()
                state['stage'] = 'complete'
                return subject_snapshot(state, before)
            # Resolve returned names against exact names and aliases as well. Ambiguous typed matches remain
            # separate candidates; they are not a declaration that either one is the session's referent.
            names = list(dict.fromkeys(n['node']['name'] for n in nodes.values() if n['node'].get('name')))
            state['stage'] = 'resolve_nodes'
            resolved = (await _reader_call(session, 'resolve_nodes', dict(names=names), 'results'))['results'] if names and route == 'ranked' else []
            direct_ids = set(nodes)
            for result in resolved:
                for match in result.get('matches') or []:
                    uid = match.get('uuid')
                    if not uid:
                        continue
                    basis = f"exact name or alias: {result.get('requested')}"
                    if uid in nodes:
                        if basis not in nodes[uid]['queries']:
                            nodes[uid]['queries'].append(basis)
                        continue
                    if len(nodes) >= subject_limit:
                        overflow.append(dict(uuid=uid, name=match.get('name'), requested=result.get('requested')))
                        continue
                    nodes[uid] = dict(node=match, queries=[basis])
            # Fill unused exact-match slots with remaining node-search results, retaining omissions in the receipt.
            for query, batch in batches:
                for node in batch:
                    uid = node.get('uuid')
                    if not uid:
                        continue
                    if uid in nodes:
                        if query not in nodes[uid]['queries']:
                            nodes[uid]['queries'].append(query)
                        continue
                    if len(nodes) < subject_limit:
                        nodes[uid] = dict(node=node, queries=[query])
                    else:
                        overflow.append(dict(uuid=uid, name=node.get('name'), requested=query))
            alternative_ids = [uid for uid in nodes if uid not in direct_ids]
            if alternative_ids:
                await read_subjects(alternative_ids, 'alternative_claims')
            raw_links = []
            raw_incoming_members = []
            incoming_member_counts: dict[str, int] = {}
            include_incoming = hook_incoming_members_enabled()
            try:
                state['stage'] = 'get_node_links'
                link_args = dict(node_uuids=list(nodes), before=before)
                if include_incoming:
                    link_args['include_incoming_members'] = True
                link_reply = await _reader_call(session, 'get_node_links', link_args, 'links')
                raw_links = link_reply['links']
                if include_incoming:
                    raw_incoming_members = link_reply.get('incoming_members') or []
                    incoming_member_counts = link_reply.get('incoming_member_counts') or {}
                    state['incoming_member_counts'] = incoming_member_counts
                state['link_withheld'] = link_reply.get('withheld')
                state['link_anomalies'] = link_reply.get('anomalies') or []
                state['link_excluded'] = link_reply.get('excluded') or []
            except Exception as exc:  # reader may predate this additive tool; retain direct subject claims
                state['link_error'] = f'{type(exc).__name__}: {exc}'[:300]
            # A PART_OF edge is only a proposed placement. Follow it only when its own cited subject record
            # survived the normal eligible read; the source record accompanies the route, not project ownership.
            by_subject = {r.get('node_uuid'): r for r in rows}
            ambiguous_alias_nodes = state.get('ambiguous_alias_nodes') or {}
            common_noun_nodes = state.get('common_noun_nodes') or {}
            prompt_context_tokens = _domain_tokens(' '.join(literal_texts)) | set(context_tokens)
            # Record factual PART_OF placements for optional neutral placement rendering,
            # excluding withheld hub-barrier (e.g. Assistant/Person) and contextless homonym links.
            placements_by_node: dict[str, list[dict]] = {}

            def _record_placement(lk: dict) -> None:
                if lk.get('type') != 'PART_OF':
                    return
                fn = lk.get('from_node') or {}
                tn = lk.get('to_node') or {}
                fu, tu = fn.get('uuid'), tn.get('uuid')
                fname, tname = fn.get('name'), tn.get('name')
                if not fu or not tu or not fname or not tname:
                    return
                if NODE_HOP_HUB_BARRIER_LABELS & set(fn.get('labels') or ()):
                    return
                if route == 'literal' and 'Assistant' in (tn.get('labels') or ()) and tu not in nodes:
                    return
                nav_from = lk.get('navigation_from')
                matched_alias = ambiguous_alias_nodes.get(fu)
                if not matched_alias and isinstance(nav_from, dict):
                    matched_alias = ambiguous_alias_nodes.get(nav_from.get('uuid'))
                if matched_alias:
                    link_tokens = (_domain_tokens(str(fname)) | _domain_tokens(str(tname))) - {matched_alias}
                    if not ((prompt_context_tokens - {matched_alias}) & link_tokens):
                        return
                bucket = placements_by_node.setdefault(fu, [])
                if not any(p['to_uuid'] == tu for p in bucket):
                    bucket.append(dict(
                        from_uuid=fu, from_name=fname, to_uuid=tu, to_name=tname,
                        contract=lk.get('contract'), type='PART_OF',
                    ))

            for link in raw_links:
                _record_placement(link)
            accepted, new_nodes = [], []
            for link in raw_links:
                is_cc = link.get('contract') == owner.contract('concept-correspondence-1')
                is_bridge_cand = _is_bridge_link_candidate(link)
                if is_bridge_cand:
                    if not _is_valid_reviewed_bridge_link(link, before=before):
                        withheld_links.append(dict(edge_uuid=link.get('edge_uuid'),
                                                   reason='structural bridge failed state or cutoff guard'))
                        continue
                    reviewed = True
                    source, target = _bridge_link_endpoints(link)
                else:
                    reviewed = is_cc
                    source = link['navigation_from'] if reviewed else link['from_node']
                    target = link['navigation_to'] if reviewed else link['to_node']
                if not isinstance(source, dict) or not isinstance(target, dict) or source.get('uuid') not in nodes:
                    continue
                link_type = link.get('type') or _bridge_link_predicate(link)
                if link_type == 'PART_OF' and 'Assistant' in (source.get('labels') or []):
                    withheld_links.append(dict(edge_uuid=link.get('edge_uuid'),
                                               reason='assistant placement does not identify the task project'))
                    continue
                if route == 'literal' and 'Assistant' in (target.get('labels') or []) and target['uuid'] not in nodes:
                    withheld_links.append(dict(edge_uuid=link.get('edge_uuid'),
                                               reason='linked assistant is not an explicit recall target'))
                    continue
                matched_alias = ambiguous_alias_nodes.get(source['uuid'])
                if matched_alias:
                    link_tokens = (_domain_tokens(str(source.get('name') or ''))
                                   | _domain_tokens(str(target.get('name') or ''))) - {matched_alias}
                    if not ((prompt_context_tokens - {matched_alias}) & link_tokens):
                        withheld_links.append(dict(edge_uuid=link.get('edge_uuid'),
                            reason='ambiguous alias homonym without context overlap'))
                        continue
                if link_type == 'PART_OF' and not reviewed:
                    cited = link.get('cited_logical')
                    subject_row = by_subject.get(source['uuid'], {})
                    witness = next((c for c in by_subject.get(source['uuid'], {}).get('claims', [])
                                    if cited and c.get('logical') == cited), None)
                    if not witness:
                        withheld_links.append(dict(edge_uuid=link.get('edge_uuid'),
                            reason=('missing cited logical ID' if not cited else
                                    'cited record not in returned page; subject truncated' if subject_row.get('truncated') else
                                    'cited subject record not returned as eligible')))
                        continue
                    if not source_recall and (source['uuid'] in common_noun_nodes or _is_generic_placement_node(source)):
                        matched_terms = _domain_tokens(str(source.get('name') or ''))
                        if source['uuid'] in common_noun_nodes:
                            matched_terms.add(common_noun_nodes[source['uuid']])
                        target_tokens = (_domain_tokens(str(target.get('name') or ''))
                                         | _domain_tokens(' '.join(witness.get('project_names') or []))) - matched_terms
                        if target_tokens and not ((prompt_context_tokens - matched_terms) & target_tokens):
                            withheld_links.append(dict(edge_uuid=link.get('edge_uuid'),
                                reason='unreviewed generic-node placement without context overlap'))
                            continue
                    link = dict(link, witness=witness)
                accepted.append(link)
                uid = target['uuid']
                if uid not in nodes and len(nodes) < 50:
                    nodes[uid] = dict(node=target, queries=nodes[source['uuid']]['queries'], via_link=link)
                    new_nodes.append(uid)
                elif uid not in nodes:
                    overflow.append(dict(uuid=uid, name=target.get('name'), requested=link_type))
            if include_incoming and raw_incoming_members:
                seed_ids = set(nodes)
                incoming_by_anchor: dict[str, list[dict]] = {}
                for lk in raw_incoming_members:
                    dst = lk.get('to_node') or {}
                    anchor_uid = dst.get('uuid')
                    if anchor_uid in seed_ids:
                        incoming_by_anchor.setdefault(anchor_uid, []).append(lk)
                for anchor_uid, inc_list in incoming_by_anchor.items():
                    if anchor_uid in ambiguous_alias_nodes or (not source_recall and anchor_uid in common_noun_nodes):
                        continue
                    total_inc = int(incoming_member_counts.get(anchor_uid) or len(inc_list))
                    is_mega = total_inc > NODE_HOP_MEGA_HUB_INCOMING
                    cap = NODE_HOP_MEGA_HUB_INCOMING_KEEP if is_mega else HOOK_INCOMING_MEMBERS_CAP
                    ranked_inc: list[tuple[int, str, str, dict, dict, dict]] = []
                    for lk in inc_list:
                        fn = lk.get('from_node') or {}
                        dst = lk.get('to_node') or {}
                        fuid = fn.get('uuid')
                        flabels = fn.get('labels') or []
                        if not fuid or fuid in nodes or (NODE_HOP_HUB_BARRIER_LABELS & set(flabels)):
                            continue
                        overlap = len(_domain_tokens(str(fn.get('name') or '')) & prompt_context_tokens) if prompt_context_tokens else 0
                        if is_mega and overlap == 0:
                            withheld_links.append(dict(
                                edge_uuid=lk.get('edge_uuid'),
                                reason='mega-hub incoming member without context overlap',
                            ))
                            continue
                        ranked_inc.append((overlap, str(fn.get('name') or ''), fuid, lk, fn, dst))
                    ranked_inc.sort(key=lambda item: (-item[0], item[1], item[2]))
                    for _, _, fuid, lk, fn, dst in ranked_inc[:cap]:
                        enriched_lk = dict(
                            lk,
                            navigation_direction='incoming',
                            navigation_from=dst,
                            navigation_to=fn,
                        )
                        _record_placement(enriched_lk)
                        accepted.append(enriched_lk)
                        if fuid not in nodes and len(nodes) < 50:
                            nodes[fuid] = dict(node=fn, queries=nodes[anchor_uid]['queries'], via_link=enriched_lk)
                            new_nodes.append(fuid)
                        elif fuid not in nodes:
                            overflow.append(dict(uuid=fuid, name=fn.get('name'), requested='PART_OF_INCOMING'))
            state['placements_by_node'] = placements_by_node
            links.extend(accepted)
            if new_nodes:
                await read_subjects(new_nodes, 'linked_claims')
            await finish_recall()
    state['stage'] = 'complete'
    return subject_snapshot(state, before)


def subject_snapshot(state: dict, before: str | None) -> dict:
    """Render only completed reads; node attributes can survive a later interrupted claim or link read."""
    nodes, rows, links = state.get('nodes', {}), state.get('rows', []), state.get('links', [])
    claims, receipt = [], []
    by_node = {row.get('node_uuid'): row for row in rows}
    for uid, entry in nodes.items():
        row = by_node.get(uid, {})
        node = entry['node']
        properties = subject_properties(node, before)
        attrs = node.get('attributes') if isinstance(node.get('attributes'), dict) else {}
        provided = [f for f, value in attrs.items() if isinstance(f, str) and not f.startswith(owner.PROP_PREFIX)
                    and f not in ('uuid', 'name', 'group_id', 'summary', 'created_at', 'labels')
                    and not f.endswith('_embedding') and value is not None]
        withheld = [f for f in provided if f not in {p['field'] for p in properties}]
        receipt.append(dict(uuid=uid, name=node.get('name'), labels=node.get('labels'), queries=entry['queries'],
                            claims_read=uid in by_node,
                            eligible=row.get('eligible_leaf_count'), returned=row.get('returned_unit_count'),
                            truncated=row.get('truncated'), next_cursor=row.get('next_cursor'),
                            properties=[p['field'] for p in properties],
                            withheld_properties=withheld,
                            property_withholding_reason=('historical cutoff or missing/invalid source evidence'
                                                         if withheld else None), via_link=entry.get('via_link')))
        common_noun_nodes = state.get('common_noun_nodes') or {}
        common_flag = dict(common_noun=True) if uid in common_noun_nodes else {}
        placements_by_node = state.get('placements_by_node') or {}
        attach_placement = neutral_placement_enabled()
        for claim in row.get('claims') or []:
            if claim.get('record'):
                placement_extra = {}
                if attach_placement:
                    node_placements = list(placements_by_node.get(uid) or [])
                    tgt_uid = claim.get('target_node_uuid')
                    if tgt_uid and tgt_uid != uid:
                        node_placements.extend(placements_by_node.get(tgt_uid) or [])
                    if node_placements:
                        placement_extra['graph_placement'] = node_placements
                claims.append(dict(claim, subject_discovery=dict(uuid=uid, name=node.get('name'),
                                   queries=entry['queries'], via_link=entry.get('via_link'), route=state.get('route'),
                                   **common_flag), **placement_extra))
                for link in links:
                    destination = link.get('navigation_to') or link['to_node']
                    if destination['uuid'] == uid and link != entry.get('via_link'):
                        claims.append(dict(claim, subject_discovery=dict(uuid=uid, name=node.get('name'),
                                           queries=entry['queries'], via_link=link, route=state.get('route'),
                                           **common_flag), **placement_extra))
        for prop in properties:
            import hashlib
            span = prop['evidence'][0]
            # Support can grow without changing this value; a changed value must not be suppressed as already shown.
            value_text = (prop['value'] if isinstance(prop['value'], str)
                          else json.dumps(prop['value'], ensure_ascii=False, sort_keys=True))
            revision = hashlib.sha256(value_text.encode('utf-8')).hexdigest()
            source_at = span.get('at')
            try:
                if not isinstance(source_at, str) or datetime.fromisoformat(source_at.replace('Z', '+00:00')).utcoffset() is None:
                    source_at = None
            except ValueError:
                source_at = None
            origin = (f"Extracted from graph edge {span.get('edge_uuid', '')}; cited episode: {span['quote']}"
                      if span.get('origin_kind') == 'edge_extraction' else f"Source quote: {span['quote']}")
            claims.append(dict(record=f"node-property:{uid}:{prop['field']}:{revision}", kind='NODE PROPERTY',
                               statement=f"{node.get('name')}: {prop['field']} = {value_text}; "
                                         f"source time {source_at or 'unknown'}; currentness unknown. {origin}",
                               valid_at=source_at,
                               source_ref=span['source_ref'], evidence=prop['evidence'], relations=[],
                               uncertainty='Property currentness is unknown.' if source_at else
                                           'Property source time and currentness are unknown.',
                               subject_discovery=dict(uuid=uid, name=node.get('name'), queries=entry['queries'],
                                                      via_link=entry.get('via_link'), route=state.get('route'),
                                                      **common_flag)))
    for link in links:
        if link.get('contract') == owner.contract('concept-correspondence-1'):
            source = link['navigation_from']
            refs = (link.get('evidence') or {}).get('native_references') or []
            claims.append(dict(record=f"node-relationship:{link['edge_uuid']}", kind='NODE RELATIONSHIP',
                               statement=f"{str(link.get('fact') or '').rstrip('. ')}; reviewed structural relationship, source time unknown; "
                                         'imported page navigation supports containment, not owner adoption.',
                               source_ref=refs[0].get('source_ref') if refs else None, valid_at=None,
                               relations=[], evidence=[],
                               subject_discovery=dict(uuid=source['uuid'], name=source.get('name'),
                                                      queries=nodes[source['uuid']]['queries'], via_link=link,
                                                      route=state.get('route'))))
    return dict(route=state.get('route'), stage=state.get('stage'), searches=state.get('searches', []), nodes=receipt, claims=claims,
                kinds=state.get('kinds', []), unresolved_capacity=state.get('unresolved_capacity', []),
                links=links, withheld_links=state.get('withheld_links', []), link_error=state.get('link_error'),
                link_withheld=state.get('link_withheld'), link_anomalies=state.get('link_anomalies', []),
                link_excluded=state.get('link_excluded', []), read_errors=state.get('read_errors', []),
                mentions=state.get('mentions', []), mention_capacity=state.get('mention_capacity', []),
                generic_mentions_skipped=state.get('generic_mentions_skipped', []),
                mention_error=state.get('mention_error'), mention_inputs=state.get('mention_inputs', []),
                eligibility='claim reads: served contract, group, committed/current, invalid-at and source cutoff; '
                            'node properties: stored primitive values and attribute evidence, source time where present')


def selected_subject_continuations(kept: list[dict], subject: dict, before: str | None) -> list[dict]:
    """Expose an exact next page only for a subject represented in kept context."""
    selected = {discovery['uuid'] for c in kept
                for discovery in (c.get('subject_discoveries') or [c.get('subject_discovery')])
                if isinstance(discovery, dict) and discovery.get('uuid')}
    out, seen = [], set()
    for route in subject.get('routes') or []:
        for node in route.get('nodes') or []:
            uid, cursor = node.get('uuid'), node.get('next_cursor')
            if (uid not in selected or uid in seen or node.get('truncated') is not True
                    or not isinstance(cursor, dict) or set(cursor) != {'valid_at', 'uuid'}
                    or type(node.get('eligible')) is not int or type(node.get('returned')) is not int):
                continue
            args = dict(node_uuids=[uid], kinds=route['kinds'], limit_per_node=50,
                        history=False, group_assertions=False, after=cursor)
            if before:
                args['before'] = before
            out.append(dict(uuid=uid, name=node.get('name') or uid, eligible=node.get('eligible'),
                            returned=node.get('returned'), arguments=args))
            seen.add(uid)
    return out


async def node_claims(url: str, nodes: list[str], *, before: str | None = None,
                      limit_per_node: int = NODE_HOP_LIMIT_PER_NODE) -> list[dict]:
    """The reader's per-node results for these node uuids: each node's standing claims."""
    before = _normalize_before(before)
    from mcp import ClientSession
    try:
        from mcp.client.streamable_http import streamable_http_client as transport
    except ImportError:
        from mcp.client.streamable_http import streamablehttp_client as transport
    out: list[dict] = []
    async with transport(url) as (read, write, *_):
        async with ClientSession(read, write) as session:
            await session.initialize()
            for i in range(0, len(nodes), SUBJECT_CLAIM_BATCH):
                batch = nodes[i:i + SUBJECT_CLAIM_BATCH]
                args: dict = dict(node_uuids=batch, kinds=list(NODE_HOP_KINDS), limit_per_node=limit_per_node, verbose=True)
                if before:
                    args['before'] = before
                reply = await _reader_call(session, 'get_node_claims', args, 'results')
                out.extend(reply['results'])
    return out


async def _node_hop_fetch(url: str, subjects: list[str], *, before: str | None = None,
                          context_tokens: frozenset[str] = frozenset(),
                          include_neighbors: bool = True) -> dict:
    """Single-session bounded fetch for Pass-2 NODE_HOP: optional 1-hop guarded links + standing claims."""
    before = _normalize_before(before)
    direct_subjects = list(dict.fromkeys(subjects))[:NODE_HOP_MAX_SUBJECTS]
    from mcp import ClientSession
    try:
        from mcp.client.streamable_http import streamable_http_client as transport
    except ImportError:
        from mcp.client.streamable_http import streamablehttp_client as transport

    neighbor_links: dict[str, dict] = {}
    top_neighbors: list[str] = []
    link_error: str | None = None
    results: list[dict] = []

    async with transport(url) as (read, write, *_):
        async with ClientSession(read, write) as session:
            await session.initialize()
            if include_neighbors and before is None and direct_subjects:
                try:
                    link_reply = await _reader_call(
                        session,
                        'get_node_links',
                        dict(node_uuids=direct_subjects, include_incoming_members=True),
                        'links',
                    )
                except Exception as exc:  # noqa: BLE001 - link expansion is optional; keep direct subjects
                    link_error = format_error(exc)
                    link_reply = {}
                subject_set = set(direct_subjects)
                scored: dict[str, tuple[int, int, dict]] = {}

                def consider(uid: str | None, labels: list[str] | None, prio: int, overlap: int, lk: dict) -> None:
                    if not uid or uid in subject_set:
                        return
                    if NODE_HOP_HUB_BARRIER_LABELS & set(labels or ()):
                        return
                    prev = scored.get(uid)
                    cand = (prio, overlap, lk)
                    if prev is None or (cand[0], cand[1]) > (prev[0], prev[1]):
                        scored[uid] = cand

                for lk in link_reply.get('links') or []:
                    is_cc = lk.get('contract') == owner.contract('concept-correspondence-1')
                    is_bridge_cand = _is_bridge_link_candidate(lk)
                    if is_bridge_cand:
                        if not _is_valid_reviewed_bridge_link(lk, before=before):
                            continue
                        reviewed = True
                        src, dst = _bridge_link_endpoints(lk)
                    else:
                        reviewed = is_cc
                        src = lk.get('navigation_from') if reviewed else (lk.get('from_node') or {})
                        dst = lk.get('navigation_to') if reviewed else (lk.get('to_node') or {})
                    if not isinstance(src, dict) or not isinstance(dst, dict):
                        continue
                    if src.get('uuid') not in subject_set:
                        continue
                    overlap = len(_domain_tokens(str(dst.get('name') or '')) & context_tokens) if context_tokens else 0
                    if reviewed:
                        consider(dst.get('uuid'), dst.get('labels'), 2, overlap, lk)
                    elif lk.get('type') == 'PART_OF':
                        if not _is_generic_placement_node(src) or overlap > 0 or not context_tokens:
                            consider(dst.get('uuid'), dst.get('labels'), 1, overlap, lk)

                incoming_counts = link_reply.get('incoming_member_counts') or {}
                incoming_by_anchor: dict[str, list[dict]] = {}
                for lk in link_reply.get('incoming_members') or []:
                    dst = lk.get('to_node') or {}
                    anchor_uid = dst.get('uuid')
                    if anchor_uid in subject_set:
                        incoming_by_anchor.setdefault(anchor_uid, []).append(lk)
                for anchor_uid, inc_list in incoming_by_anchor.items():
                    total_inc = int(incoming_counts.get(anchor_uid) or len(inc_list))
                    is_mega = total_inc > NODE_HOP_MEGA_HUB_INCOMING
                    cap = NODE_HOP_MEGA_HUB_INCOMING_KEEP if is_mega else 6
                    ranked_inc: list[tuple[int, str, dict, list[str]]] = []
                    for lk in inc_list:
                        fn = lk.get('from_node') or {}
                        fuid = fn.get('uuid')
                        flabels = fn.get('labels') or []
                        if not fuid or fuid in subject_set or (NODE_HOP_HUB_BARRIER_LABELS & set(flabels)):
                            continue
                        overlap = len(_domain_tokens(str(fn.get('name') or '')) & context_tokens) if context_tokens else 0
                        if (is_mega or context_tokens) and overlap == 0:
                            continue
                        ranked_inc.append((overlap, fuid, lk, flabels))
                    ranked_inc.sort(key=lambda item: (-item[0], item[1]))
                    for overlap, fuid, lk, flabels in ranked_inc[:cap]:
                        consider(fuid, flabels, 0, overlap, lk)

                ranked_neighbors = sorted(
                    scored.items(),
                    key=lambda kv: (-kv[1][0], -kv[1][1], kv[0]),
                )[:NODE_HOP_MAX_NEIGHBORS]
                for uid, (_, _, lk) in ranked_neighbors:
                    top_neighbors.append(uid)
                    neighbor_links[uid] = lk

            fetch_ids = list(dict.fromkeys([*direct_subjects, *top_neighbors]))
            for i in range(0, len(fetch_ids), SUBJECT_CLAIM_BATCH):
                batch = fetch_ids[i:i + SUBJECT_CLAIM_BATCH]
                args: dict = dict(node_uuids=batch, kinds=list(NODE_HOP_KINDS), limit_per_node=NODE_HOP_LIMIT_PER_NODE, verbose=True)
                if before:
                    args['before'] = before
                reply = await _reader_call(session, 'get_node_claims', args, 'results')
                results.extend(reply['results'])

    return dict(
        results=results,
        neighbor_links=neighbor_links,
        expanded_neighbors=top_neighbors,
        link_error=link_error,
    )


def _calibrated_p_keep_by_record(call_meta) -> dict[str, float]:
    """Extract validated {record_id: p_keep} scores from a calibrated selector call receipt."""
    if not isinstance(call_meta, dict):
        return {}
    decision_scores = call_meta.get('decision_scores')
    labels = call_meta.get('labels')
    if not isinstance(decision_scores, dict) or not isinstance(labels, dict):
        return {}
    out: dict[str, float] = {}
    for lbl, score_info in decision_scores.items():
        if not isinstance(lbl, str) or not isinstance(score_info, dict):
            continue
        info = labels.get(lbl)
        if not isinstance(info, dict):
            continue
        rec = info.get('record')
        if not isinstance(rec, str) or not rec:
            continue
        raw_p = score_info.get('p_keep')
        if isinstance(raw_p, bool) or not isinstance(raw_p, (int, float)):
            continue
        p_val = float(raw_p)
        # Align with hook_select._parse_gemini_decisions's 0.05 simplex tolerance
        # (slightly unnormalized API probabilities near p_skip=0 can sum to 1.00..1.05).
        if not math.isfinite(p_val) or not (0.0 <= p_val <= 1.05):
            continue
        p_val = min(p_val, 1.0)
        prev = out.get(rec)
        if prev is None or p_val > prev:
            out[rec] = p_val
    return out


def node_hop(url: str, prompt: str, conversation: str, verdict: dict, candidates: list[dict], shown: frozenset,
             budget: float, *, before: str | None = None, context_tokens: frozenset[str] = frozenset(),
             session_id: str | None = None, compacted_since: str = '', visible_since: str = '',
             recall_requested: bool = False, include_neighbors: bool = True) -> dict:
    """Gather bounded, hub-guarded, pre-filtered Pass-2 candidates from Pass-1 `direct` or
    high-confidence calibrated `similar` subject nodes.

    Returns the receipt block plus `'candidates'` (at most NODE_HOP_MAX_CANDIDATES) for the caller to
    re-judge via `judge_records` — never injects unjudged claims into context.
    """
    start = time.perf_counter()
    kept_records = verdict.get('kept') or ()
    tier_map = verdict.get('tier') or {}
    seeds = [
        c for c in kept_records
        if tier_map.get(c.get('record')) == 'direct' and c.get('uuid')
        and 'artifact' not in c and 'passage' not in c and 'source_window' not in c
    ]
    seed_tier = 'direct'
    seed_min_p_keep: float | None = None
    if not seeds:
        min_p_keep = _parse_node_hop_similar_min_p_keep(
            _override('NODE_HOP_SIMILAR_MIN_P_KEEP', NODE_HOP_SIMILAR_MIN_P_KEEP),
        )
        p_keep_by_record = _calibrated_p_keep_by_record(verdict.get('call'))
        if p_keep_by_record:
            scored_similar: list[tuple[float, str, dict]] = []
            for c in kept_records:
                rec = c.get('record')
                if (not rec or tier_map.get(rec) != 'similar' or not c.get('uuid')
                        or 'artifact' in c or 'passage' in c or 'source_window' in c):
                    continue
                p_keep = p_keep_by_record.get(rec)
                if p_keep is None:
                    leaf_scores = [
                        p_keep_by_record[leaf['record']]
                        for leaf in assertion_leaves(c)
                        if isinstance(leaf.get('record'), str) and leaf['record'] in p_keep_by_record
                    ]
                    p_keep = max(leaf_scores) if leaf_scores else None
                if p_keep is not None and p_keep >= min_p_keep:
                    scored_similar.append((p_keep, rec, c))
            if scored_similar:
                scored_similar.sort(key=lambda item: (-item[0], item[1]))
                seeds = [item[2] for item in scored_similar]
                seed_tier = 'similar'
                seed_min_p_keep = min_p_keep
    if not seeds:
        return dict(status='no direct record')
    hop: dict = {'seed_tier': seed_tier}
    if seed_min_p_keep is not None:
        hop['seed_min_p_keep'] = seed_min_p_keep
    try:
        edges: dict[str, dict] = {}
        missing_uuids: list[str] = []
        for c in seeds:
            uid = c['uuid']
            src, tgt = c.get('source_node_uuid'), c.get('target_node_uuid')
            if not tgt and isinstance(c.get('subject_discovery'), dict):
                tgt = c['subject_discovery'].get('uuid')
            if tgt:
                edges[uid] = dict(source_node_uuid=src, target_node_uuid=tgt, edge_name=c.get('kind'))
            elif uid not in edges and uid not in missing_uuids:
                missing_uuids.append(uid)
        if missing_uuids:
            lookup_edges = _override('edge_nodes', edge_nodes)
            fetched_edges = asyncio.run(asyncio.wait_for(
                lookup_edges(url, missing_uuids),
                max(0.1, min(budget, KEPT_NODES_SECONDS)),
            ))
            edges.update(fetched_edges)
        diagnostics = {uid: e['error'] for uid, e in edges.items() if isinstance(e, dict) and e.get('error')}
        if diagnostics:
            hop.update(edge_errors=diagnostics, edge_lookup='failed' if len(diagnostics) == len(edges) else 'partial')
        actors = {e.get('source_node_uuid') for e in edges.values() if isinstance(e, dict) and e.get('source_node_uuid')}
        subjects = list(dict.fromkeys(
            edges[c['uuid']]['target_node_uuid'] for c in seeds
            if isinstance(edges.get(c['uuid']), dict)
            and edges[c['uuid']].get('target_node_uuid')
            and edges[c['uuid']]['target_node_uuid'] not in actors
        ))[:NODE_HOP_MAX_SUBJECTS]
        if not subjects:
            return dict(hop, status=f"edge lookup {hop['edge_lookup']}" if diagnostics else 'no subject node to follow',
                        seconds=round(time.perf_counter() - start, 3))
        ctx_tokens = frozenset(context_tokens) | _domain_tokens(prompt) | _domain_tokens(conversation[-2500:])
        left = budget - (time.perf_counter() - start)
        if left < 0.25:
            return dict(hop, status='budget exhausted', followed=[c['record'] for c in seeds if c['uuid'] not in diagnostics],
                        seconds=round(time.perf_counter() - start, 3))
        patched_claims = _override('node_claims', node_claims)
        neighbor_links: dict[str, dict] = {}
        expanded_neighbors: list[str] = []
        if patched_claims is not node_claims:
            results = asyncio.run(asyncio.wait_for(patched_claims(url, subjects), max(0.1, min(left, KEPT_NODES_SECONDS))))
        else:
            fetched = asyncio.run(asyncio.wait_for(
                _node_hop_fetch(
                    url, subjects, before=before, context_tokens=ctx_tokens,
                    include_neighbors=include_neighbors,
                ),
                max(0.1, min(left, KEPT_NODES_SECONDS)),
            ))
            results = fetched['results']
            neighbor_links = fetched['neighbor_links']
            expanded_neighbors = fetched['expanded_neighbors']
            if fetched.get('link_error'):
                hop['link_error'] = fetched['link_error']

        from wary.recall import hook_select as _select
        held = {leaf.get('record') for c in candidates for leaf in assertion_leaves(c)} | set(shown)
        subject_set = set(subjects)
        nodes, fresh = [], {}
        meta_by_rec: dict[str, tuple[int, int, int, str]] = {}
        kind_rank_map = {'CORRECTION': 0, 'DECISION': 1, 'REQUIREMENT': 2, 'PRINCIPLE': 3}

        for r in results:
            n_uid = r.get('node_uuid')
            node_meta = r.get('node') or {}
            n_labels = list(node_meta.get('labels') or [])
            n_name = str(node_meta.get('name') or '')
            eligible_count = r.get('eligible_leaf_count')
            if NODE_HOP_HUB_BARRIER_LABELS & set(n_labels):
                nodes.append(dict(
                    node_uuid=n_uid, name=n_name or None, labels=n_labels,
                    available=r.get('available'), eligible=eligible_count,
                    returned=len(r.get('claims') or []), truncated=r.get('truncated'),
                    skipped='hub_barrier', new=[],
                ))
                continue
            is_mega_hub = isinstance(eligible_count, int) and eligible_count > NODE_HOP_MEGA_HUB_CLAIMS
            is_direct_subj = n_uid in subject_set
            via_lk = neighbor_links.get(n_uid)
            if not is_direct_subj and via_lk and _is_bridge_link_candidate(via_lk) and not _is_valid_reviewed_bridge_link(via_lk, before=before):
                nodes.append(dict(
                    node_uuid=n_uid, name=n_name or None, labels=n_labels,
                    available=r.get('available'), eligible=eligible_count,
                    returned=len(r.get('claims') or []), truncated=r.get('truncated'),
                    skipped='bridge_withheld', new=[],
                ))
                continue
            is_reviewed_link = bool(
                via_lk and (
                    via_lk.get('contract') == owner.contract('concept-correspondence-1')
                    or _is_valid_reviewed_bridge_link(via_lk, before=before)
                )
            )
            kept_for_node: list[str] = []
            filtered_mega = 0
            for c in r.get('claims') or []:
                rec = c.get('record')
                if not rec or rec in fresh:
                    continue
                leaves = assertion_leaves(c)
                if any(supersession.is_actively_superseded(leaf.get('relations'), before=before) for leaf in leaves):
                    continue
                if any(leaf.get('record') in held for leaf in leaves):
                    continue
                if any(_select.same_uncompacted_session(
                    leaf, session_id, compacted_since, visible_since=visible_since, recall_requested=recall_requested,
                ) for leaf in leaves):
                    continue
                if not recall_requested and any(_select.is_one_off_task_record(leaf) for leaf in leaves):
                    continue
                if not recall_requested and not is_direct_subj and any(
                    _select.is_unrelated_project_local(leaf, ctx_tokens) for leaf in leaves
                ):
                    continue
                claim_tokens = _domain_tokens(f"{c.get('statement') or ''} {n_name}")
                overlap = len(claim_tokens & ctx_tokens) if ctx_tokens else 0
                if is_mega_hub and ctx_tokens and overlap == 0:
                    filtered_mega += 1
                    continue
                enriched = dict(
                    c,
                    via_node=n_uid,
                    subject_discovery=dict(
                        uuid=n_uid,
                        name=n_name or None,
                        via_link=via_lk,
                        route='node_hop',
                    ),
                )
                fresh[rec] = enriched
                kept_for_node.append(rec)
                src_prio = 0 if (is_direct_subj or is_reviewed_link) else 1
                k_rank = kind_rank_map.get(str(c.get('kind') or ''), 4)
                meta_by_rec[rec] = (src_prio, overlap, k_rank, str(c.get('valid_at') or ''))

            node_entry = dict(
                node_uuid=n_uid, name=n_name or None, labels=n_labels,
                available=r.get('available'), eligible=eligible_count,
                returned=len(r.get('claims') or []), truncated=r.get('truncated'),
                is_mega_hub=is_mega_hub, new=kept_for_node,
            )
            if filtered_mega:
                node_entry['mega_hub_filtered'] = filtered_mega
            if not is_direct_subj:
                node_entry['expanded_neighbor'] = True
            nodes.append(node_entry)

        # Deterministic ranking: direct/reviewed-link first, then context overlap, kind priority, recency.
        ranked_records = sorted(
            fresh.keys(),
            key=lambda rec: (
                meta_by_rec[rec][0],
                -meta_by_rec[rec][1],
                meta_by_rec[rec][2],
                tuple(-ord(ch) for ch in meta_by_rec[rec][3]),
                rec,
            ),
        )[:NODE_HOP_MAX_CANDIDATES]
        ordered = [fresh[rec] for rec in ranked_records]

        block = dict(
            hop,
            followed=[c['record'] for c in seeds if c['uuid'] not in diagnostics],
            direct_subjects=len(subjects),
            expanded_neighbors=len(expanded_neighbors),
            nodes=nodes,
            offered=ranked_records,
            total_fresh=len(fresh),
        )
        if not ordered:
            return dict(block, status='nothing new on those nodes', seconds=round(time.perf_counter() - start, 3))
        return dict(block, status='candidates_ready', candidates=ordered, seconds=round(time.perf_counter() - start, 3))
    except BaseException as exc:  # noqa: BLE001 - the hop must never cost the turn what it already has
        if isinstance(exc, KeyboardInterrupt):
            raise
        return dict(hop, status='failed', error=format_error(exc), seconds=round(time.perf_counter() - start, 3),
                    **(dict(judge_attempt=exc.wary_judge_attempt) if getattr(exc, 'wary_judge_attempt', None) else {}))


async def search_all(url: str, texts: list[str], gate: bool = False) -> list[dict]:
    return (await _override('retrieve', retrieve)(url, texts, gate))['searches']


# Regex and source-window recall route.
SOURCE_RECALL_WINDOWS = 2  # distinct conversations delivered for one explicitly resolved subject
SOURCE_RECALL_SECONDS = 20.0  # generous ceiling for live source-window recall inside the hook deadline
SOURCE_RECALL_EXCERPT = 650  # per turn, centered on the literal subject when present
_LINK_GENERIC_TOKENS = frozenset({'option', 'options', 'item', 'items', 'choice', 'choices', 'standout'})
RECALL_QUESTION = re.compile(
    r'(?is)(?:\b(?:which|what|when|where|who|how|remind me)\b.{0,180}'
    r'\b(?:(?:did|was|were|had)\s+(?:i|we|you|the assistant|an?\s+agent)\b|'
    r'(?:i|we|you|the assistant|an?\s+agent)\s+(?:said|asked|chose|picked|considered|wanted|discussed|decided|had|'
    r'recommended|suggested|proposed|left(?:\s+off)?|leave|looked\s+into|researched|compared|'
    r'talked\s+about|mentioned|bought|ordered|settled)\b|'
    r'(?:your|earlier|previous|prior)\s+(?:recommendation|suggestion|proposal|pick)s?\b)|'
    r'\b(?:one\s+of\s+(?:my|our)|in\s+(?:an?\s+)?(?:earlier|previous|prior))\s+'
    r'(?:sessions?|chats?|conversations?)\b.{0,180}'
    r'\b(?:looking\s+into|looked\s+into|working\s+on|talking\s+about|talked\s+about|'
    r'discussing|discussed|comparing|compared|researching|researched|left(?:\s+off)?|find|where)\b|'
    # A named speaker can be a person or a harness. Asking what they said is a
    # history request even when the current turn never calls them "the assistant".
    r'\bwhat\s+did\s+[\w-]+(?:\s+(?-i:[A-Z][\w-]*))*\s+say\b|'
    r'(?:\A|[.!?]\s+)(?:(?:please|can you|could you)\s+)?'
    r'(?:recall\s+(?:the|my|our|your|what)\b|'
    r'(?:read|open|find)\s+(?:the\s+)?(?:prior|previous|earlier|last)\s+'
    r'(?:[\w-]+\s+)?(?:transcript|session|chat|conversation)\b))')
RECOMMENDATION_TARGET = re.compile(
    r'\b(?:recommend(?:ed|ation)?|suggest(?:ed|ion)?|propos(?:ed|al))\s+(?:about|for|on)\s+'
    r'(?P<after>[^,?!\n]+?)(?=[,?!\n]|\s+(?:at the end|last time)\b|$)|'
    r'\b(?:which|what)\s+(?P<before>[^,?!\n]+?)\s+did\s+(?:i|we|you|the assistant|an?\s+agent)\s+'
    r'(?:recommend|suggest|propose|settle\s+on|decide\s+on|pick|choose|land\s+on|go\s+with)\b',
    re.I)
RECOMMENDATION_CUE = re.compile(
    r'\b(?:recommend(?:ed|ation)?|suggest(?:ed|ion)?|propos(?:ed|al)|standout)\b', re.I)
RECALL_AT_END = re.compile(r'\b(?:at the end|(?:final|last) (?:recommendation|suggestion|proposal))\b', re.I)


def _domain_tokens(text: str) -> set[str]:
    return (_content_tokens(text)
            - GENERIC_MENTIONS
            - person_names.GENERIC_THINGS
            - _LINK_GENERIC_TOKENS)


def _disambiguate_uuids(uuids: set[str], matched_term: str, prompt: str,
                        nodes_by_id: dict[str, dict], rows: list[dict] | None) -> set[str]:
    if len(uuids) <= 1:
        return set(uuids)
    prompt_tokens = _domain_tokens(prompt) - _domain_tokens(matched_term)
    if not prompt_tokens:
        return set()
    claims_by_uid = {r.get('node_uuid'): r.get('claims') or [] for r in (rows or [])}
    scored = []
    for uid in uuids:
        node = nodes_by_id.get(uid) or {}
        name = str(node.get('name') or '')
        bag = _domain_tokens(name)
        for claim in claims_by_uid.get(uid) or []:
            bag |= _domain_tokens(str(claim.get('statement') or ''))
        bag -= _domain_tokens(matched_term)
        overlap = len(prompt_tokens & bag)
        if overlap > 0:
            exact_name = int(name.strip().casefold() == matched_term)
            scored.append(((overlap, exact_name), uid))
    if not scored:
        return set()
    scored.sort(reverse=True)
    if len(scored) == 1 or scored[0][0] > scored[1][0]:
        return {scored[0][1]}
    return set()


def recall_subject(matches: dict, prompt: str = '', rows: list[dict] | None = None) -> tuple[str, set[str]] | None:
    """Resolve a subject or use a literal recall/recommendation target without forcing an ambiguous entity binding."""
    terms: dict[str, set[str]] = {}
    nodes_by_id: dict[str, dict] = {}
    for match in matches.get('matches') or []:
        if match.get('uuid'):
            nodes_by_id[match['uuid']] = match
        for span in match.get('mentions') or []:
            term = span.get('matched', '').strip().casefold()
            if (span.get('text_index') == 0 and len(term) >= 3 and any(ch.isalnum() for ch in term)
                    and term not in {'assistant', 'the assistant', 'you', 'user', 'the user'}
                    and not owner.is_owner_name(term)):
                terms.setdefault(term, set()).add(match['uuid'])
    # Multiword names and letter/digit identifiers are more specific than ordinary single-word aliases.
    best = max(terms, key=lambda t: (' ' in t or any(ch.isdigit() for ch in t), len(t)), default=None)
    target = RECOMMENDATION_TARGET.search(prompt)
    if target:
        literal = (target['after'] or target['before']).strip(' \t"\'`').casefold()
        if 3 <= len(literal) <= 80 and any(ch.isalnum() for ch in literal):
            # A prior recommendation or settled choice can be a source-only mention or contain a homonym mention.
            matching = terms.get(literal) or set()
            matched_term = literal
            if not matching:
                for candidate_term in sorted(terms, key=len, reverse=True):
                    if re.search(rf'(?<!\w){re.escape(candidate_term)}(?!\w)', literal):
                        matching = terms[candidate_term]
                        matched_term = candidate_term
                        break
            resolved = _disambiguate_uuids(matching, matched_term, prompt, nodes_by_id, rows)
            return literal, resolved
    if best:
        if len(terms[best]) == 1:
            return best, terms[best]
        resolved = _disambiguate_uuids(terms[best], best, prompt, nodes_by_id, rows)
        # Keep the literal subject for bounded source search even when entity homonyms tie; the judge decides.
        return best, resolved
    return None


def recall_excerpt(content: str, match: re.Match | None) -> str:
    if len(content) <= SOURCE_RECALL_EXCERPT:
        return content
    if match is None:
        return content[:SOURCE_RECALL_EXCERPT]
    # The paragraph before the name often supplies a detail or recommendation about it.
    paragraph = content.rfind('\n\n', 0, match.start())
    previous = content.rfind('\n\n', 0, paragraph) if paragraph >= 0 else -1
    start = max(previous + 2 if previous >= 0 else 0, match.start() - SOURCE_RECALL_EXCERPT // 2)
    return content[start:start + SOURCE_RECALL_EXCERPT]


def _normalize_recall_query(term: str) -> str:
    return re.sub(r'\s+', ' ', re.sub(r'[/|,]+', ' ', term)).strip() or term


async def recall_windows(session, mention_reply: dict, rows: list[dict], before: str | None,
                         trace: dict, prompt: str = '',
                         prefetched: tuple[str, asyncio.Task | None] | None = None) -> list[dict]:
    """Follow cited turns and literal source hits into their bounded native conversation windows."""
    subject = recall_subject(mention_reply, prompt, rows=rows)
    if subject is None:
        trace['status'] = 'no unambiguous subject in turn'
        return []
    term, ids = subject
    search_query = _normalize_recall_query(term)
    mention_terms = sorted(
        {
            span.get('matched', '').strip().casefold()
            for match in mention_reply.get('matches') or []
            for span in match.get('mentions') or []
            if span.get('text_index') == 0 and len(span.get('matched', '').strip()) >= 3
        },
        key=len,
        reverse=True,
    )
    embedded_mentions = [t for t in mention_terms if re.search(rf'(?<!\w){re.escape(t)}(?!\w)', term)]
    core_terms: list[str] = []
    qualifiers: set[str] = set()
    if embedded_mentions and embedded_mentions[0] != term:
        core_terms = [embedded_mentions[0]]
        qualifiers = _domain_tokens(search_query) - _domain_tokens(embedded_mentions[0])
    elif '/' in term or '|' in term:
        parts = [p.strip() for p in re.split(r'[/|]+', term) if len(p.strip()) >= 3]
        core_terms = [t for part in parts for t in (part.split() if len(part.split()) > 1 else [part]) if len(t) >= 3]
        qualifiers = _domain_tokens(search_query)
    if not ids and len(search_query.split()) == 1:
        extra = sorted(_domain_tokens(prompt) - _domain_tokens(search_query))[:2]
        if extra:
            search_query = f'{search_query} {" ".join(extra)}'
            qualifiers |= set(extra)
    trace.update(term=term, search_query=search_query, subject_uuids=sorted(ids))
    exact_pattern = re.compile(r'(?<!\w)' + re.escape(term) + r'(?!\w)', re.I)
    prefer_end = bool(RECALL_AT_END.search(prompt))
    cited = {}
    for e in (e for row in rows if row.get('node_uuid') in ids
        for c in row.get('claims') or [] for leaf in assertion_leaves(c)
        for e in leaf.get('evidence') or [] if e.get('episode')):
        cited.setdefault(e['episode'], e.get('quote') or e.get('sentence') or '')
    cited_ids = list(cited)[:2]
    recommendation = bool(RECOMMENDATION_TARGET.search(prompt) or RECOMMENDATION_CUE.search(prompt))
    if prefetched and prefetched[1] is not None and prefetched[0] == search_query:
        searched = await prefetched[1]
    else:
        if prefetched and prefetched[1] is not None and not prefetched[1].done():
            prefetched[1].cancel()
        searched = await _reader_call(session, 'search_episodes', dict(query=search_query, limit=12,
                                                                before=before), 'episodes')
    pattern = exact_pattern
    matched_eps = [e for e in searched['episodes'] if pattern.search(e['content'])]
    if core_terms and ('/' in term or '|' in term or not matched_eps):
        pattern = re.compile(r'(?<!\w)(?:' + '|'.join(re.escape(t) for t in core_terms) + r')(?!\w)', re.I)
        matched_eps = [e for e in searched['episodes'] if pattern.search(e['content'])]
    hit_content = {e['uuid']: e['content'] for e in matched_eps if not e.get('content_truncated')}
    hits = [e['uuid'] for e in matched_eps]
    lexical = hits
    if recommendation and hits:
        # Several hits in one conversation should consume one window. Keep the strongest qualifier match
        # (or latest matching assistant turn when asked what it suggested at the end).
        # Reuse conversation_id and actor_role already returned by search_episodes instead of paying an extra
        # get_source_episodes round-trip across up to 20 hits; fall back only for older readers that omit them.
        if all(e.get('conversation_id') and e.get('actor_role') for e in matched_eps):
            candidate_eps = [
                dict(e, metadata={owner.prop('conversation_id'): e['conversation_id'],
                                  owner.prop('actor_role'): e['actor_role']})
                for e in matched_eps
            ]
        else:
            opened = await _reader_call(session, 'get_source_episodes', dict(episode_uuids=hits), 'episodes')
            candidate_eps = opened['episodes']
        by_conversation = {}
        for e in candidate_eps:
            metadata = e.get('metadata') or {}
            chat = metadata.get(owner.prop('conversation_id'))
            if chat and metadata.get(owner.prop('actor_role')) == 'assistant':
                previous = by_conversation.get(chat)
                q_new = sum(1 for q in qualifiers if re.search(rf'(?<!\w){re.escape(q)}(?!\w)', e['content'], re.I))
                q_prev = (sum(1 for q in qualifiers if re.search(rf'(?<!\w){re.escape(q)}(?!\w)', previous['content'], re.I))
                          if previous is not None else -1)
                if (previous is None or q_new > q_prev
                        or (q_new == q_prev and prefer_end
                            and datetime.fromisoformat(e['valid_at']) > datetime.fromisoformat(previous['valid_at']))):
                    by_conversation[chat] = e
        lexical = [e['uuid'] for e in by_conversation.values()]
    anchors = list(dict.fromkeys(lexical + cited_ids if recommendation else cited_ids + lexical))[:6]
    trace.update(cited=cited_ids, lexical=hits, anchors=anchors)
    if not anchors:
        trace['status'] = 'no source anchors'
        return []
    result = await _reader_call(session, 'get_source_windows', dict(episode_uuids=anchors, before=before), 'windows')
    # The window reader already enforced group, source, and cutoff on these UUIDs.
    # Resolve the few truncated cited anchors whose full text the lexical search didn't return.
    reopen = list(dict.fromkeys(e['uuid'] for w in result['windows'] for e in w.get('episodes') or []
                                if e.get('content_truncated') and e['uuid'] in cited_ids and e['uuid'] not in hit_content))
    if reopen:
        full = await _reader_call(session, 'get_source_episodes', dict(episode_uuids=reopen), 'episodes')
        hit_content.update({e['uuid']: e['content'] for e in full['episodes'] if e['uuid'] in reopen})
        trace['unavailable_truncated_anchors'] = [uid for uid in reopen if uid not in hit_content]
    candidates = []
    for window in result['windows']:
        episodes = [dict(e, content=hit_content[e['uuid']]) if e.get('content_truncated') and e['uuid'] in hit_content
                    else e for e in window.get('episodes') or []]
        opened = next((e for e in episodes if e['uuid'] == window['anchor_uuid']), None)
        if not opened:
            continue
        meta = opened['metadata']
        turns = []
        for index, e in enumerate(episodes):
            role = e['metadata'].get(owner.prop('actor_role'))
            body = e['content']
            literal = max(pattern.finditer(body), key=lambda match: match.start(), default=None) if prefer_end else pattern.search(body)
            quote = cited.get(e['uuid'])
            previous = episodes[index - 1] if index else None
            reply = (role == 'user' and len(body) <= SOURCE_RECALL_EXCERPT // 2 and previous and
                     previous['metadata'].get(owner.prop('actor_role')) == 'assistant' and pattern.search(previous['content']))
            if literal:
                excerpt = recall_excerpt(body, literal)
            elif quote and quote in body:
                excerpt = quote
            elif reply:
                excerpt = body
            else:
                continue
            native_id = e['metadata'].get('native_message_id')
            turns.append(dict(uuid=e['uuid'], role=role, valid_at=e['valid_at'], native_id=native_id,
                              message_ids=e['metadata'].get(owner.prop('message_ids')) or [], matched=bool(literal),
                              text=excerpt, position=index))
        user_match = any(t['matched'] and t['role'] == 'user' for t in turns)
        user_cited = any(t['uuid'] in cited and t['role'] == 'user' for t in turns)
        assistant_match = any(t['matched'] and t['role'] == 'assistant' for t in turns)
        if not (user_match or assistant_match):
            continue
        assistant_match_only = assistant_match and not (user_match or user_cited)
        anchor_index = episodes.index(opened)
        # Alias-bearing turns carry the subject. Keep the cited anchor and adjoining turns for user responses.
        ordered = sorted(turns, key=lambda t: (not t['matched'], abs(t['position'] - anchor_index)))
        selected = ordered[:5]
        user_turn = next((t for t in ordered if t['role'] == 'user'), None)
        if user_turn and not any(t['role'] == 'user' for t in selected):
            selected[-1] = user_turn
        final_reply = (prefer_end and meta.get(owner.prop('actor_role')) == 'assistant' and
                       episodes[-1]['uuid'] == window['anchor_uuid'])
        window_text = ' '.join(t['text'] for t in selected)
        qualifier_hits = sum(1 for q in qualifiers if re.search(rf'(?<!\w){re.escape(q)}(?!\w)', window_text, re.I))
        candidates.append(dict(source_window=True, anchor_uuid=window['anchor_uuid'], uuid=meta[owner.prop('conversation_id')],
                               title=meta.get(owner.prop('conversation_title')) or 'Earlier conversation',
                               url=meta.get('native_conversation_url'),
                               episodes=sorted(selected, key=lambda t: t['position']),
                               score=(bool(final_reply), qualifier_hits, user_match, user_cited, sum(t['matched'] for t in turns)),
                               cited=user_cited,
                               assistant_match_only=assistant_match_only,
                               valid_at=max((x['valid_at'] for x in turns), key=datetime.fromisoformat)))
    candidates.sort(key=lambda w: (w['score'], datetime.fromisoformat(w['valid_at'])), reverse=True)
    windows = list({w['uuid']: w for w in reversed(candidates)}.values())
    windows.sort(key=lambda w: (w['score'], datetime.fromisoformat(w['valid_at'])), reverse=True)
    offered = windows[:SOURCE_RECALL_WINDOWS]
    # Give assistant-supplied material a chance to reach the judge within the existing budget.
    assistant_window = next((w for w in windows if w['assistant_match_only']), None)
    if assistant_window and not any(w['assistant_match_only'] for w in offered):
        offered[-1] = assistant_window
    trace.update(status='complete', windows=[dict(conversation=w['uuid'], anchor=w['anchor_uuid'],
                 assistant_match_only=w['assistant_match_only'], episodes=[e['uuid'] for e in w['episodes']]) for w in windows])
    return offered
