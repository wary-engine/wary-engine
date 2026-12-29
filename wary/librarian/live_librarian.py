"""Run the configured model against the live read-only graph and retain a validated node organization plan."""
from __future__ import annotations

import argparse
import asyncio
from collections import deque
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from typing import Annotated, Any, Callable, Literal
from uuid import UUID

from openai import APIConnectionError, AsyncOpenAI, DefaultAsyncHttpxClient
from pydantic import BaseModel, ConfigDict, Field, ValidationError

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.extract import api_billing
from wary.extract import gpu
from wary.intake import holds, owner
from wary.graph import records
from wary.librarian.graph_evidence import GraphEvidence, GraphToolError, episode_references, read_graph_receipts
from wary.librarian.journal import Journal
from wary.librarian.runtime_min import (
    ROLE,
    CooperativeYieldRequested,
    LoggedChatTransport,
    format_tool_input_error,
    httpx,
    inline_tool_schema,
    job_owner,
)

GPU_BUSY_EXIT_CODE = 76  # Child exit protocol consumed by reconcile_pipeline.


class MaxTurnsError(RuntimeError):
    """Raised when the bounded Librarian tool loop reaches its configured turn cap."""


OLD_PROMPT = (
    'You are the Wary Engine Librarian organizing an area of the live graph in a bounded pass.\n'
    'Every discovered node gets a short handle (N1, N2, ...) and every episode gets a handle (E1, E2, ...). '
    'Pass those short handles (or exact UUIDs) to tools so you never mistype a UUID.\n'
    'Workflow:\n'
    '1. Call find_subjects with the full topic name and 1-2 broader stem keywords (for example, '
    '"Platform Migration", "Platform", "migration") plus resolve_nodes on exact titles, and '
    'call get_node_links on key anchors to see existing PART_OF parents and members.\n'
    '2. Call get_node_claims on every candidate node you plan to keep, merge, link, or rename. Then call '
    'get_source_episodes on at least one episode handle (E#) for EACH node you merge, link, or rename.\n'
    '3. Apply graph design principles:\n'
    '   - Converge one real-world effort onto ONE canonical shared Project (action="keep"). Merge '
    'duplicate Project nodes for that same effort into the canonical Project (action="merge").\n'
    '   - Merge ONLY nodes that share the exact same entity type (Project->Project, Topic->Topic) and '
    'same referent. Never merge a Topic or Event into a Project.\n'
    '   - Preserve meaningful sub-subjects (specific workstreams, design phases, or component tracks '
    'worth remembering even if deferred or dropped) as child nodes under the canonical '
    'Project with action="link". If several per-chat Topic copies cover the same deliberation, merge '
    'those same-type duplicates onto one surviving child Topic and link that survivor under the '
    'Project with a concise descriptive new_name. Never leave a child named identically to its parent.\n'
    '   - Do not invent micro-children for passing remarks. Use action="defer" when cross-type '
    'consolidation or missing context needs a later pass, and list uninspected discoveries in '
    'pending_node_uuids.\n'
    '4. Call submit_plan with your decisions (using N# handles or node UUIDs, never claim IDs) and '
    'opened E# episode handles. Leave new_name null unless renaming a kept or linked node. If '
    'submit_plan returns validation errors, open any missing E# episodes it lists and call submit_plan again.'
)

# Both exact replacements received owner approval on 2026-11-20.
_APPROVED_EDITS = (
    (
        'Never leave a child named identically to its parent.\n',
        'Never leave a child named identically to its parent. Rename a child only when its name '
        'matches the parent or a sibling, or is unclear on its own; do not append the parent name or '
        'the node\'s own type (Software, Artifact, Version) to a name that is already distinct.\n',
    ),
    (
        '   - Do not invent micro-children for passing remarks. Use action="defer" when cross-type '
        'consolidation or missing context needs a later pass, and list uninspected discoveries in '
        'pending_node_uuids.\n',
        '   - Do not invent micro-children for passing remarks. Use action="keep" with target_uuid null '
        'when the evidence shows a node is a distinct subject that should neither merge nor link (for '
        'example, a separate Device, Software or Artifact that cannot be placed under a Project or '
        'Topic). Use action="defer" only when the evidence cannot settle whether nodes are the same or '
        'related, and list uninspected discoveries in pending_node_uuids.\n',
    ),
)
PROMPT = OLD_PROMPT
for _old, _new in _APPROVED_EDITS:
    assert PROMPT.count(_old) == 1, _old
    PROMPT = PROMPT.replace(_old, _new)


class NodeDecision(BaseModel):
    model_config = ConfigDict(extra='forbid')
    node_uuid: str
    action: Literal['keep', 'merge', 'link', 'defer']
    target_uuid: str | None = None
    new_name: str | None = None
    episode_uuids: list[str] = Field(default_factory=list)
    reason: str


class _FindSubjectsArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')
    keywords: list[str]


class _ResolveNodesArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')
    names: list[str]


class _GetNodeLinksArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')
    node_uuids: list[str]


class _GetNodeClaimsArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')
    node_uuids: list[str]
    limit_per_node: Annotated[int, Field(ge=1, le=15)] = 6


class _GetSourceEpisodesArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')
    episode_uuids: list[str]


class _SubmitPlanArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')
    decisions: list[NodeDecision]
    summary: str = ''


def _schema_limits(params_schema: dict[str, Any]) -> dict[str, str]:
    properties = params_schema.get('properties', {})
    limits: dict[str, str] = {}
    for name, spec in properties.items():
        if not isinstance(spec, dict):
            continue
        for low, high in (('minimum', 'maximum'), ('minItems', 'maxItems')):
            if spec.get(low) is not None or spec.get(high) is not None:
                limits[name] = f"{spec.get(low, '')}..{spec.get(high, '')}"
    return limits


def _build_tool_spec(name: str, description: str, arg_model: type[BaseModel]) -> tuple[dict[str, Any], dict[str, str]]:
    params = inline_tool_schema(arg_model.model_json_schema())
    spec = {
        'type': 'function',
        'function': {
            'name': name,
            'description': description,
            'parameters': params,
        },
    }
    return spec, _schema_limits(params)


def _resolve_endpoint(args) -> dict[str, Any]:
    """Resolve local, cloud OpenAI, or BYOM provider routing for V1 reconciliation."""
    explicit_profile = getattr(args, 'profile', None) or None
    explicit_provider = getattr(args, 'provider', None) or None
    profile = explicit_profile or owner.default_profile(provider=explicit_provider)
    selected_provider = explicit_provider or owner.active_provider(profile) or ('local' if profile == 'local' else 'openai')
    model_id = owner.env('RECURRING_MODEL') or owner.role_model('librarian', 'LIBRARIAN_MODEL', provider=selected_provider)
    if owner.is_seat_provider(selected_provider):
        settings = owner.provider_config(selected_provider)
        effort = (owner.env('RECURRING_EFFORT') if 'WARY_RECURRING_EFFORT' in os.environ else
                  owner.env('LIBRARIAN_REASONING_EFFORT') or owner._unexpanded(settings.get('reasoning_effort')) or None)
        return dict(profile=profile, provider=selected_provider, model_id=model_id, local=False,
                    native=True, reasoning_effort=effort, extra_body={})
    is_local = api_billing.local_enabled(model_id, provider=selected_provider, profile=profile)
    if is_local:
        local_prov = selected_provider if owner.provider_is_local(selected_provider) else None
        base_url = owner.local_llm_api_base(model_id, provider=local_prov)
        api_key = owner.local_llm_api_key(model_id, provider=local_prov)
        effort = owner.local_reasoning_effort(model_id, provider=local_prov)
        route_provider = local_prov or 'local'
        extra_body: dict[str, Any] = {'repeat_penalty': 1.12}
        if effort:
            extra_body['reasoning_effort'] = effort
    else:
        route_provider = api_billing.check_route(model_id, provider=selected_provider, profile=profile)
        base_url = api_billing.provider_api_url(route_provider)
        api_key = api_billing.inference_credential(provider=route_provider, url=base_url)
        settings = owner.provider_config(route_provider)
        effort = owner.env('LIBRARIAN_REASONING_EFFORT') or owner._unexpanded(settings.get('reasoning_effort')) or None
        extra_body = {'reasoning_effort': effort} if effort else {}
    if 'WARY_RECURRING_EFFORT' in os.environ:
        effort = owner.env('RECURRING_EFFORT')
        extra_body.pop('reasoning_effort', None)
        if effort:
            extra_body['reasoning_effort'] = effort
    return dict(
        profile=profile,
        provider=route_provider,
        model_id=model_id,
        local=is_local,
        base_url=base_url,
        api_key=api_key,
        reasoning_effort=effort,
        extra_body=extra_body,
    )


def _model_client(journal, endpoint, *, cpu_only, max_dollars, request_timeout):
    if endpoint.get('native'):
        from wary.librarian.codex_transport import CodexSeatClient
        return CodexSeatClient(journal, effort=endpoint['reasoning_effort'], timeout=request_timeout, provider=endpoint['provider'])
    transport = LoggedChatTransport(
        journal, pause_after=None, endpoint_url=endpoint['base_url'], local=endpoint['local'],
        lease_label='Live Librarian', cpu_only=cpu_only, provider=endpoint['provider'], max_dollars=max_dollars)
    return AsyncOpenAI(base_url=endpoint['base_url'], api_key=endpoint['api_key'], max_retries=0,
                       http_client=DefaultAsyncHttpxClient(transport=transport,
                           timeout=httpx.Timeout(60, read=request_timeout), trust_env=False))


async def _run_tool_loop(
    client: AsyncOpenAI,
    *,
    model: str,
    instructions: str,
    user_prompt: str,
    tool_specs: list[dict[str, Any]],
    dispatch_tool: Callable[[str, str], Any],
    accepted_holder: dict[str, Any],
    journal: Journal,
    max_turns: int | None,
    max_tokens: int,
    extra_body: dict[str, Any] | None = None,
    temperature: float = 0.1,
    is_local: bool = True,
) -> str:
    """Plain OpenAI Chat Completions multi-turn tool loop (zero openai-agents dependency)."""
    messages: list[dict[str, Any]] = [
        {'role': 'system', 'content': instructions},
        {'role': 'user', 'content': user_prompt},
    ]
    reasoning_cloud = (not is_local) and api_billing.is_openai_reasoning_model(model)
    turn = 0
    while max_turns is None or turn < max_turns:
        turn += 1
        kwargs: dict[str, Any] = dict(
            model=model,
            messages=messages,
            tools=tool_specs,
            parallel_tool_calls=False,
        )
        if reasoning_cloud:
            kwargs['max_completion_tokens'] = max_tokens
        else:
            kwargs['temperature'] = temperature
            kwargs['max_tokens'] = max_tokens
        if extra_body:
            kwargs['extra_body'] = extra_body
        try:
            completion = await client.chat.completions.create(**kwargs)
        except APIConnectionError as exc:
            if isinstance(exc.__cause__, (*api_billing.NOT_SENT, CooperativeYieldRequested)):
                raise exc.__cause__ from None
            raise
        choices = getattr(completion, 'choices', None) or []
        if not choices:
            return ''
        msg = choices[0].message
        tool_calls = list(getattr(msg, 'tool_calls', None) or [])
        assistant_msg: dict[str, Any] = {'role': 'assistant', 'content': msg.content or ''}
        if tool_calls:
            assistant_msg['tool_calls'] = [
                {
                    'id': tc.id,
                    'type': 'function',
                    'function': {
                        'name': tc.function.name,
                        'arguments': tc.function.arguments or '{}',
                    },
                }
                for tc in tool_calls
            ]
        messages.append(assistant_msg)
        if not tool_calls:
            return msg.content or ''
        for tc in tool_calls:
            tool_name = tc.function.name
            raw_args = tc.function.arguments or '{}'
            output = await dispatch_tool(tool_name, raw_args)
            journal.event('tool_result', dict(agent='Live Librarian', tool=tool_name, result=output))
            messages.append({'role': 'tool', 'tool_call_id': tc.id, 'content': output})
            if tool_name == 'submit_plan' and 'plan' in accepted_holder:
                return output
    raise MaxTurnsError(f'Max turns ({max_turns}) exceeded')


class HandleRegistry:
    """Deterministic invocation-local short handles (N1.., E1..) -> canonical UUIDs."""

    def __init__(self):
        self.node_to_handle: dict[str, str] = {}
        self.handle_to_node: dict[str, str] = {}
        self.ep_to_handle: dict[str, str] = {}
        self.handle_to_ep: dict[str, str] = {}

    def node(self, uid: str) -> str:
        if uid not in self.node_to_handle:
            h = f'N{len(self.node_to_handle) + 1}'
            self.node_to_handle[uid] = h
            self.handle_to_node[h] = uid
        return self.node_to_handle[uid]

    def ep(self, uid: str) -> str:
        if uid not in self.ep_to_handle:
            h = f'E{len(self.ep_to_handle) + 1}'
            self.ep_to_handle[uid] = h
            self.handle_to_ep[h] = uid
        return self.ep_to_handle[uid]

    def resolve_node(self, token: str | None) -> str | None:
        if token is None:
            return None
        t = token.strip()
        if not t or t.lower() in {'null', 'none'}:
            return None
        if t.upper() in self.handle_to_node:
            return self.handle_to_node[t.upper()]
        hex_only = ''.join(ch for ch in t.lower() if ch in '0123456789abcdef')
        if len(hex_only) == 32:
            for uid in self.node_to_handle:
                if uid.replace('-', '') == hex_only:
                    return uid
        return t

    def resolve_ep(self, token: str) -> str:
        t = token.strip()
        if t.upper() in self.handle_to_ep:
            return self.handle_to_ep[t.upper()]
        hex_only = ''.join(ch for ch in t.lower() if ch in '0123456789abcdef')
        if len(hex_only) == 32:
            for uid in self.ep_to_handle:
                if uid.replace('-', '') == hex_only:
                    return uid
        return t


def _clean_types(labels):
    return sorted(x for x in (labels or []) if x != 'Entity')


def _artifact_doc_meta(seed_meta: dict | None, node_info: dict | None) -> dict[str, Any]:
    """Extract indexed document metadata (contract, artifact kind, passage/carrier counts) for Librarian visibility."""
    sm = seed_meta if isinstance(seed_meta, dict) else {}
    info = node_info if isinstance(node_info, dict) else {}
    attrs = info.get('attributes') if isinstance(info.get('attributes'), dict) else {}
    contract = sm.get('contract') or info.get('contract') or attrs.get(owner.prop('contract'))
    artifact_kind = sm.get('artifact_kind') or info.get('artifact_kind') or attrs.get(owner.prop('artifact_kind'))
    passages = int(sm.get('passages') or info.get('passages') or 0)
    artifact_in = int(sm.get('artifact_in') or info.get('artifact_in') or 0)
    is_indexed_doc = (
        contract == owner.contract('artifact')
        or bool(artifact_kind)
        or passages > 0
        or artifact_in > 0
    )
    if not is_indexed_doc:
        return {}
    out: dict[str, Any] = {}
    if contract:
        out['contract'] = contract
    if artifact_kind:
        out['artifact_kind'] = artifact_kind
    if passages > 0:
        out['passages'] = passages
    if artifact_in > 0:
        out['artifact_in'] = artifact_in
    return out


def _format_artifact_meta_suffix(meta: dict[str, Any]) -> str:
    parts = []
    if meta.get('contract'):
        parts.append(f"contract={meta['contract']}")
    if meta.get('artifact_kind'):
        parts.append(f"artifact_kind={meta['artifact_kind']}")
    if meta.get('passages'):
        parts.append(f"passages={meta['passages']}")
    if meta.get('artifact_in'):
        parts.append(f"artifact_in={meta['artifact_in']}")
    return (', ' + ', '.join(parts)) if parts else ''


def read_receipts(journal):
    yield from read_graph_receipts(journal.db)


def build_state(receipts, registry: HandleRegistry | None = None, seed_nodes: list[dict] | None = None):
    reg = registry or HandleRegistry()
    nodes = {}
    opened = set()
    claim_ids = set()
    episodes = set()
    evidence = {}
    part_of = {}

    def record_node(uid, name, labels, scope=None):
        if not uid:
            return
        h = reg.node(uid)
        entry = nodes.setdefault(uid, dict(uuid=uid, handle=h, name=name or '', types=_clean_types(labels), scope=scope))
        if name and not entry['name']:
            entry['name'] = name
        if labels and not entry['types']:
            entry['types'] = _clean_types(labels)
        if scope and not entry.get('scope'):
            entry['scope'] = scope

    for s in (seed_nodes or []):
        record_node(s['node_uuid'], s.get('node_name') or s.get('name'), s.get('node_types') or s.get('types'))

    for tool, _args, value in receipts:
        if tool == 'inspect_graph':
            slices = value.get('slices') if isinstance(value.get('slices'), dict) else {'projects': value}
            for sname, sdata in (slices or {}).items():
                for row in (sdata.get('rows') if isinstance(sdata, dict) else None) or []:
                    if sname == 'projects' and row.get('uuid') and row.get('labels'):
                        record_node(row['uuid'], row.get('name'), row.get('labels'))
                    fact = row.get('fact')
                    if isinstance(fact, dict) and fact.get('uuid'):
                        claim_ids.add(fact['uuid'])
        elif tool == 'resolve_nodes':
            for row in value.get('results', []):
                for match in row.get('matches', []):
                    scope = (match.get('attributes') or {}).get(owner.prop('scope'))
                    record_node(match['uuid'], match.get('name'), match.get('labels'), scope=scope)
        elif tool == 'get_node_claims':
            for row in value.get('results', []):
                if row.get('available'):
                    uid = row['node_uuid']
                    info = row.get('node') or {}
                    record_node(uid, info.get('name'), info.get('labels'), scope=info.get('scope'))
                    opened.add(uid)
                    eps = evidence.setdefault(uid, set())
                    for claim in row.get('claims', []):
                        if claim.get('uuid'):
                            claim_ids.add(claim['uuid'])
                        for _, anchor in episode_references(claim):
                            reg.ep(anchor['episode'])
                            eps.add(anchor['episode'])
                    for m in row.get('mention_episodes', []):
                        if m.get('episode'):
                            reg.ep(m['episode'])
                            eps.add(m['episode'])
        elif tool == 'get_node_links':
            for link in [*value.get('links', []), *value.get('incoming_members', [])]:
                src, dst = link.get('from_node') or {}, link.get('to_node') or {}
                record_node(src.get('uuid'), src.get('name'), src.get('labels'), scope=src.get('scope'))
                record_node(dst.get('uuid'), dst.get('name'), dst.get('labels'), scope=dst.get('scope'))
                if link.get('type') == 'PART_OF' and src.get('uuid') and dst.get('uuid'):
                    key = (src['uuid'], dst['uuid'])
                    contract = link.get('contract') or owner.contract('project')
                    if part_of.get(key) != owner.contract('concept-correspondence-1'):
                        part_of[key] = contract
        elif tool == 'get_source_episodes':
            for ep in value.get('episodes', []):
                if ep.get('uuid'):
                    reg.ep(ep['uuid'])
                    episodes.add(ep['uuid'])
    return dict(nodes=nodes, opened=opened, claim_ids=claim_ids, episodes=episodes,
                evidence=evidence, part_of=part_of, registry=reg)


def _fmt_eps(ep_ids, reg: HandleRegistry):
    return [reg.ep(e) for e in sorted(ep_ids)[:4]]


def validate_plan(decisions_input, receipts, *, pending_input=None, summary='',
                  registry: HandleRegistry | None = None, seed_nodes: list[dict] | None = None):
    state = build_state(receipts, registry=registry, seed_nodes=seed_nodes)
    nodes, opened = state['nodes'], state['opened']
    claim_ids, episodes = state['claim_ids'], state['episodes']
    evidence, part_of = state['evidence'], state['part_of']
    reg = state['registry']

    if isinstance(decisions_input, str):
        try:
            text = decisions_input.strip()
            if text.startswith('```') and text.endswith('```'):
                text = text.split('\n', 1)[1].rsplit('```', 1)[0]
            parsed = json.loads(text)
            decisions_raw = parsed['decisions']
            pending_input = parsed.get('pending_node_uuids', pending_input)
            summary = parsed.get('summary', summary)
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            return None, [f'invalid_json_plan: {exc}']
    else:
        decisions_raw = [d.model_dump() if hasattr(d, 'model_dump') else dict(d) for d in (decisions_input or [])]

    if not isinstance(decisions_raw, list) or not decisions_raw:
        return None, ['decisions array must be nonempty']

    errors = []
    seen = {}
    normalized_rows = []
    for idx, orig in enumerate(decisions_raw):
        row = dict(orig)
        raw_uid = row.get('node_uuid')
        uid = reg.resolve_node(raw_uid) if isinstance(raw_uid, str) else raw_uid
        raw_target = row.get('target_uuid')
        target = reg.resolve_node(raw_target) if isinstance(raw_target, str) else raw_target
        action = row.get('action')
        raw_sources = row.get('episode_uuids')
        reason = (row.get('reason') or '').strip()

        if uid in claim_ids:
            errors.append(f'decisions[{idx}]: {raw_uid} is a claim_uuid, not a node_uuid; use N# handles from find_subjects/resolve_nodes/get_node_links')
            continue
        if uid in reg.ep_to_handle:
            errors.append(f'decisions[{idx}]: {raw_uid} ({reg.ep_to_handle[uid]}) is an episode_uuid, not a node_uuid; remove this row or use the N# node handle')
            continue
        if uid not in nodes:
            errors.append(f'decisions[{idx}]: node {raw_uid!r} was not discovered in this run; pass its N# handle')
            continue
        if uid in seen:
            errors.append(f'decisions[{idx}]: duplicate decision for node {reg.node(uid)} ({uid})')
            continue
        if action not in {'keep', 'merge', 'link', 'defer'}:
            errors.append(f'decisions[{idx}]: unknown action {action!r}')
            continue
        ignored_target = None
        if action in {'keep', 'defer'} and target is not None:
            # keep/defer place nothing; drop an echoed target like an echoed new_name,
            # but retain what was sent so the decision row stays auditable.
            if target != uid:
                ignored_target = raw_target
            target = None
        if target in claim_ids or target in reg.ep_to_handle:
            errors.append(f'decisions[{idx}] ({reg.node(uid)}): target_uuid must be a node, got {raw_target!r} (claim/episode UUID)')
            continue
        if not reason:
            errors.append(f'decisions[{idx}]: reason is required')
        if not isinstance(raw_sources, list):
            errors.append(f'decisions[{idx}]: episode_uuids must be a list')
            sources = []
        else:
            sources = list(dict.fromkeys(reg.resolve_ep(s) for s in raw_sources if isinstance(s, str) and s.strip()))

        unopened_eps = [s for s in sources if s not in episodes]
        if unopened_eps:
            errors.append(
                f'decisions[{idx}]: episodes {_fmt_eps(unopened_eps, reg)} were not opened yet; '
                f'call get_source_episodes first'
            )

        new_name = row.get('new_name')
        if isinstance(new_name, str):
            new_name = new_name.strip()
            if not new_name or new_name.lower() in {'null', 'none'}:
                new_name = None
        else:
            new_name = None
        if action in {'merge', 'defer'}:
            # Retiring/deferred nodes do not keep a separate renamed title; ignore echoed names.
            new_name = None
        elif new_name and new_name.lower() == (nodes[uid]['name'] or '').lower():
            new_name = None

        row['node_uuid'] = uid
        row['target_uuid'] = target
        row['new_name'] = new_name
        row['episode_uuids'] = sources
        if ignored_target is not None:
            row['ignored_target_uuid'] = ignored_target

        if new_name:
            if uid not in opened:
                errors.append(f'decisions[{idx}]: call get_node_claims on {reg.node(uid)} before renaming it')
            elif evidence.get(uid) and not (set(sources) & evidence[uid]):
                opened_opts = episodes & evidence[uid]
                hint = (f'already-opened episodes for {reg.node(uid)}: {_fmt_eps(opened_opts, reg)}'
                        if opened_opts else f'open one via get_source_episodes from: {_fmt_eps(evidence[uid], reg)}')
                errors.append(f'decisions[{idx}]: renaming {reg.node(uid)} requires citing an opened episode ({hint})')

        if action == 'merge':
            if not target or target == uid or target not in nodes:
                errors.append(f'decisions[{idx}] ({reg.node(uid)}): merge requires a distinct discovered target_uuid (got {raw_target!r})')
            else:
                for ep_node in (uid, target):
                    if ep_node not in opened:
                        errors.append(f'decisions[{idx}]: call get_node_claims on {reg.node(ep_node)} before merging')
                if nodes[uid]['types'] != nodes[target]['types']:
                    errors.append(
                        f"decisions[{idx}]: cannot merge {reg.node(uid)} ({nodes[uid]['types']}) into "
                        f"{reg.node(target)} ({nodes[target]['types']}); merge requires identical entity types. "
                        f"Use action='link' (with a descriptive new_name if needed) to place a child under a Project."
                    )
                if 'Person' in nodes[uid]['types']:
                    errors.append(f'decisions[{idx}]: Person nodes use separate safeguards; use defer')
                direct_contracts = {part_of.get((uid, target)), part_of.get((target, uid))} - {None}
                if owner.contract('concept-correspondence-1') in direct_contracts:
                    errors.append(
                        f'decisions[{idx}]: merging {reg.node(uid)} and {reg.node(target)} collapses a reviewed PART_OF link; '
                        f'keep/link as a child instead'
                    )
                elif direct_contracts:
                    row['retires_unreviewed_part_of'] = True
                if not sources:
                    errors.append(f'decisions[{idx}]: merge requires opened episode_uuids')
                if uid in opened and evidence.get(uid) and not (set(sources) & evidence[uid]):
                    opened_opts = episodes & evidence[uid]
                    hint = (f'already-opened options for {reg.node(uid)}: {_fmt_eps(opened_opts, reg)}'
                            if opened_opts else f'call get_source_episodes on one of {reg.node(uid)} episodes: {_fmt_eps(evidence[uid], reg)}')
                    errors.append(
                        f'decisions[{idx}]: merge {reg.node(uid)} -> {reg.node(target)} requires citing an opened episode '
                        f'from {reg.node(uid)} ({hint})'
                    )
                if target in opened and evidence.get(target) and not ((set(sources) | episodes) & evidence[target]):
                    errors.append(
                        f'decisions[{idx}]: merge {reg.node(uid)} -> {reg.node(target)} requires opening at least one episode '
                        f'from target {reg.node(target)} via get_source_episodes: {_fmt_eps(evidence[target], reg)}'
                    )
                elif target in opened and evidence.get(target):
                    row['target_episode_uuids'] = sorted((set(sources) & evidence[target]) or (episodes & evidence[target]))[:3]
        elif action == 'link':
            if not target or target == uid or target not in nodes:
                errors.append(f'decisions[{idx}] ({reg.node(uid)}): link requires a distinct discovered target_uuid (got {raw_target!r})')
            else:
                if uid not in opened:
                    errors.append(f'decisions[{idx}]: call get_node_claims on {reg.node(uid)} before linking')
                if not ({'Project', 'Topic'} & set(nodes[target]['types'])):
                    errors.append(f"decisions[{idx}]: link target {reg.node(target)} must be a Project or Topic (got {nodes[target]['types']})")
                if 'Person' in nodes[uid]['types']:
                    errors.append(f'decisions[{idx}]: cannot link Person {reg.node(uid)} via PART_OF')
                if not sources:
                    errors.append(f'decisions[{idx}]: link requires opened episode_uuids for {reg.node(uid)}')
                elif uid in opened and evidence.get(uid) and not (set(sources) & evidence[uid]):
                    opened_opts = episodes & evidence[uid]
                    hint = (f'already-opened options for {reg.node(uid)}: {_fmt_eps(opened_opts, reg)}'
                            if opened_opts else f'call get_source_episodes on one of {reg.node(uid)} episodes: {_fmt_eps(evidence[uid], reg)}')
                    errors.append(
                        f'decisions[{idx}]: link {reg.node(uid)} -> {reg.node(target)} requires citing an opened episode '
                        f'from {reg.node(uid)} ({hint})'
                    )
        seen[uid] = row
        normalized_rows.append(row)

    merges = {uid: row['target_uuid'] for uid, row in seen.items() if row.get('action') == 'merge' and row.get('target_uuid')}
    for uid, target in merges.items():
        if target in merges:
            errors.append(f'chained merge {reg.node(uid)} -> {reg.node(target)} -> {reg.node(merges[target])}: merge directly into final survivor')
    sibling_names = {}
    for uid, row in seen.items():
        if row.get('action') == 'link' and row.get('target_uuid') in seen:
            t_act = seen[row['target_uuid']].get('action')
            if t_act == 'merge':
                errors.append(f"link {reg.node(uid)} -> {reg.node(row['target_uuid'])}: target is retiring via merge; link directly to survivor {reg.node(merges[row['target_uuid']])}")
        if row.get('action') == 'link' and row.get('target_uuid') in nodes:
            target = row['target_uuid']
            child_name = (row.get('new_name') or nodes[uid]['name'] or '').strip()
            parent_row = seen.get(target) or {}
            parent_name = (parent_row.get('new_name') or nodes[target]['name'] or '').strip()
            if child_name and parent_name and child_name.lower() == parent_name.lower():
                errors.append(
                    f'link {reg.node(uid)} -> {reg.node(target)}: child and parent would both be named {child_name!r}; '
                    f'provide a specific descriptive new_name for {reg.node(uid)} (or merge duplicate same-type siblings first)'
                )
            elif child_name:
                sib_key = (target, child_name.lower())
                if sib_key in sibling_names:
                    prev_uid = sibling_names[sib_key]
                    errors.append(
                        f'link {reg.node(uid)} and {reg.node(prev_uid)} under {reg.node(target)} both use child name {child_name!r}; '
                        f'merge same-type duplicates onto one child node, or give distinct children distinct names'
                    )
                else:
                    sibling_names[sib_key] = uid

    # PART_OF cycles: fail only on cycles this plan introduces. A cycle already
    # stored in the graph cannot be repaired by this pass and would otherwise
    # trap every resubmission; it is recorded on the plan for review instead.
    baseline = {}
    for (a, b) in part_of:
        baseline.setdefault(a, set()).add(b)
    adjacency = {}
    edge_origin = {}
    introduced = set()
    edge_sources = {}
    for (a, b), contract in part_of.items():
        ra, rb = merges.get(a, a), merges.get(b, b)
        if ra == rb and (ra, rb) != (a, b):
            if contract == owner.contract('concept-correspondence-1') or nodes[a]['types'] != nodes[b]['types']:
                errors.append(f'existing PART_OF {reg.node(a)} -> {reg.node(b)} becomes a self-link after merge')
        elif ra != rb:
            adjacency.setdefault(ra, set()).add(rb)
            edge_sources.setdefault((ra, rb), []).append((a, b))
            if (ra, rb) != (a, b):
                edge_origin[(ra, rb)] = f'merging {reg.node(a)} into {reg.node(ra)} (carrying existing {reg.node(a)} -> {reg.node(b)})'
                if (ra, rb) not in part_of:
                    introduced.add((ra, rb))
            else:
                edge_origin.setdefault((ra, rb), f'existing {reg.node(a)} -> {reg.node(b)}')
    for uid, row in seen.items():
        if row.get('action') == 'link' and row.get('target_uuid'):
            ra, rb = merges.get(uid, uid), merges.get(row['target_uuid'], row['target_uuid'])
            adjacency.setdefault(ra, set()).add(rb)
            if (ra, rb) not in part_of:
                edge_origin[(ra, rb)] = f'proposed link {reg.node(uid)} -> {reg.node(row["target_uuid"])}'
                introduced.add((ra, rb))
    reported_cycles = set()
    reverse = {}
    for a, neighbors in adjacency.items():
        for b in neighbors:
            reverse.setdefault(b, set()).add(a)
    for ra, rb in sorted(introduced):
        path = _new_part_of_cycle(adjacency, reverse, edge_sources, ra, rb)
        if path is None:
            continue
        canon = tuple(sorted(path[:-1]))
        if canon in reported_cycles:
            continue
        reported_cycles.add(canon)
        chain = ' -> '.join(f"{reg.node(x)} ({nodes[x]['name']!r})" for x in path)
        causes = [edge_origin.get((path[i], path[i + 1]), '') for i in range(len(path) - 1)]
        errors.append(
            f'PART_OF cycle {chain} via [{"; ".join(c for c in causes if c)}]; '
            f'use action="link" or action="defer" instead of merging across an intermediate parent/child'
        )
    preexisting_cycles = []
    seen_existing = set()
    for a in sorted(baseline):
        for b in sorted(baseline[a]):
            back = _part_of_path(baseline, b, a)
            if back is None:
                continue
            cycle = [a, *back]
            canon = tuple(sorted(set(cycle)))
            if canon in seen_existing:
                continue
            seen_existing.add(canon)
            preexisting_cycles.append(dict(node_uuids=cycle, names=[nodes[x]['name'] for x in cycle]))

    pending_extra = []
    for raw_p in (pending_input or []):
        p_uid = reg.resolve_node(raw_p) if isinstance(raw_p, str) else raw_p
        if p_uid in claim_ids or p_uid not in nodes:
            errors.append(f'pending_node_uuids entry {raw_p!r} is not a discovered node')
        elif p_uid not in seen:
            pending_extra.append(p_uid)

    if errors:
        return None, errors

    for row in list(normalized_rows):
        target = row.get('target_uuid')
        if target and target in nodes and target not in seen:
            auto_keep = dict(
                node_uuid=target,
                action='keep',
                target_uuid=None,
                new_name=None,
                episode_uuids=sorted(episodes & evidence.get(target, set()))[:3],
                reason='Canonical target anchor retained by merge/link decisions.',
            )
            normalized_rows.insert(0, auto_keep)
            seen[target] = auto_keep

    for row in normalized_rows:
        info = nodes.get(row['node_uuid']) or {}
        row['node_name'] = info.get('name')
        row['node_types'] = info.get('types')
        if row.get('target_uuid') in nodes:
            row['target_name'] = nodes[row['target_uuid']].get('name')

    addressed = set(seen)
    pending = sorted((set(nodes) - addressed) | set(pending_extra))
    plan = dict(summary=summary.strip(), decisions=normalized_rows, pending_node_uuids=pending)
    if preexisting_cycles:
        plan['preexisting_part_of_cycles'] = preexisting_cycles
    return plan, None


def _new_part_of_cycle(adjacency, reverse, edge_sources, start, child):
    """Find a projected cycle that cannot be walked as one closed path before the merge."""
    back = _part_of_path(adjacency, child, start)
    if not back:
        return None
    if (start, child) not in edge_sources:
        return [start, *back]
    can_return = {start}
    todo = [start]
    while todo:
        for prev in reverse.get(todo.pop(), ()):
            if prev not in can_return:
                can_return.add(prev)
                todo.append(prev)
    # Keep (original starting node, original current node) for each way to
    # traverse this path. A proposed link with no stored counterpart starts empty.
    pending = [([start, child], set(edge_sources.get((start, child), ())))]
    while pending:
        path, origins = pending.pop()
        tail = path[-1]
        for nxt in sorted(adjacency.get(tail, ())):
            if nxt not in can_return or (nxt != start and nxt in path):
                continue
            continuations = {(first, b) for first, last in origins
                             for a, b in edge_sources.get((tail, nxt), ()) if a == last}
            if nxt == start:
                if not any(a == b for a, b in continuations):
                    return [*path, nxt]
            else:
                pending.append(([*path, nxt], continuations))
    return None


def _part_of_path(adjacency, start, goal):
    """Shortest directed PART_OF path start ->* goal as a node list ending at goal, or None."""
    if start == goal:
        return [goal]
    previous = {start: None}
    queue = deque([start])
    while queue:
        cur = queue.popleft()
        for nxt in sorted(adjacency.get(cur, ())):
            if nxt in previous:
                continue
            previous[nxt] = cur
            if nxt == goal:
                path = [goal]
                while previous[path[-1]] is not None:
                    path.append(previous[path[-1]])
                return path[::-1]
            queue.append(nxt)
    return None


def _resolve_uuid_list(field, values, resolver, limit=50):
    if not isinstance(values, list) or not 1 <= len(values) <= limit:
        raise ValueError(f'{field} requires 1..{limit} handles or UUID strings')
    out = []
    for idx, val in enumerate(values):
        resolved = resolver(val) if isinstance(val, str) else None
        try:
            ok = isinstance(resolved, str) and str(UUID(resolved)) == resolved
        except (ValueError, AttributeError):
            ok = False
        if not ok:
            raise ValueError(f'{field}[{idx}]={val!r} is not a known handle or canonical UUID')
        if resolved not in out:
            out.append(resolved)
    return out


async def investigate(args):
    prior_plan = None
    seed_nodes = []
    seed_packet = None
    prior_decided = set()
    prior_pending = []
    if args.seed_packet is not None:
        seed_packet = json.loads(args.seed_packet.read_text(encoding='utf-8'))
        for s in seed_packet.get('seed_nodes', []):
            seed_nodes.append(s)
    if args.prior_result is not None:
        prior_data = json.loads(args.prior_result.read_text(encoding='utf-8'))
        prior_plan = prior_data.get('plan') or {}
        for d in prior_plan.get('decisions', []):
            prior_decided.add(d['node_uuid'])
            if d.get('action') == 'keep' and d['node_uuid'] not in {s['node_uuid'] for s in seed_nodes}:
                seed_nodes.append(d)
        prior_pending = [u for u in prior_plan.get('pending_node_uuids', []) if u not in prior_decided]

    question_text = args.question or (seed_packet or {}).get('question') or ''
    if not question_text.strip():
        raise ValueError('Either --question or a seed packet with question is required')

    endpoint = _resolve_endpoint(args)
    model_id = endpoint['model_id']
    max_dollars = getattr(args, 'max_dollars', None)
    config = dict(
        model=model_id,
        provider=endpoint['provider'],
        local=endpoint['local'],
        question=question_text,
        prior_result=str(args.prior_result) if args.prior_result else None,
        seed_packet=str(args.seed_packet) if args.seed_packet else None,
        prompt_sha256=sha256(PROMPT.encode()).hexdigest(),
        max_calls=args.max_calls or None,
        token_budget=getattr(args, 'token_budget', 0) or None,
        max_output_tokens=8192,
        request_timeout=getattr(args, 'request_timeout', 0) or None,
    )
    if max_dollars is not None:
        config['max_dollars'] = float(max_dollars)
    effort = endpoint['reasoning_effort']
    if effort:
        config['reasoning_effort'] = effort
    cpu_only = getattr(args, 'cpu_only', False)
    if cpu_only:
        config['cpu_only'] = True
    folder = args.job
    if (folder / 'result.json').exists():
        print((folder / 'result.json').read_text(encoding='utf-8'))
        return
    journal = Journal(folder, config)
    registry = HandleRegistry()
    accepted_holder = {}

    with closing(journal.db):
        if journal.pending():
            raise RuntimeError('Previous request reservation is unresolved')
        journal.save('config.json', config)
        journal.save('prompts.json', dict(
            librarian=PROMPT,
            old_librarian=OLD_PROMPT,
            wording_shown=True,
            wording_approved_by='project owner',
            wording_approved_on='2026-11-20',
        ))
        build_state(list(read_receipts(journal)), registry=registry, seed_nodes=seed_nodes)
        seed_by_uuid = {s['node_uuid']: s for s in seed_nodes if isinstance(s, dict) and s.get('node_uuid')}

        async with GraphEvidence(owner.mcp_url(), journal=journal) as graph:

            async def find_subjects(keywords: list[str]) -> str:
                """Search Project and Topic nodes by 1..5 substring keywords plus exact name/alias matches.
                Returns short node handles (N1, N2, ...) alongside canonical UUIDs."""
                if not isinstance(keywords, list) or not 1 <= len(keywords) <= 5:
                    raise ValueError('Supply 1..5 nonempty search keywords')
                cleaned = [k.strip() for k in keywords if isinstance(k, str) and k.strip()]
                if not cleaned:
                    raise ValueError('Supply 1..5 nonempty search keywords')
                by_uuid = {}
                resolved = await graph.call('resolve_nodes', dict(names=cleaned))
                for row in resolved.get('results', []):
                    for m in row.get('matches', []):
                        if m['uuid'] in prior_decided and m['uuid'] not in {d['node_uuid'] for d in seed_nodes if d.get('node_name')}:
                            continue
                        item = dict(
                            handle=registry.node(m['uuid']),
                            name=m['name'],
                            types=_clean_types(m.get('labels')),
                            scope=(m.get('attributes') or {}).get(owner.prop('scope')),
                            aliases=m.get('aliases') or [],
                            source='exact_name_or_alias',
                        )
                        doc_meta = _artifact_doc_meta(seed_by_uuid.get(m['uuid']), m)
                        if doc_meta:
                            item.update(doc_meta)
                        by_uuid[m['uuid']] = item
                for kw in cleaned:
                    view = await graph.call('inspect_graph', dict(view='projects', focus=kw, limit=35, offset=0))
                    rows = (view.get('slices', {}).get('projects', {}).get('rows')
                            if isinstance(view.get('slices'), dict) else view.get('rows')) or []
                    for r in rows:
                        uid = r.get('uuid')
                        if not uid or (uid in prior_decided and uid not in {d['node_uuid'] for d in seed_nodes if d.get('node_name')}):
                            continue
                        entry = by_uuid.setdefault(uid, dict(
                            handle=registry.node(uid),
                            name=r.get('name'),
                            types=_clean_types(r.get('labels')),
                            scope=None,
                            aliases=r.get('aliases') or [],
                            source='project_topic_search',
                        ))
                        entry['part_of_members'] = r.get('part_of_members', 0)
                        entry['fact_links'] = r.get('fact_links', 0)
                items = sorted(by_uuid.values(), key=lambda x: (
                    0 if 'Project' in x['types'] else 1,
                    -(x.get('part_of_members') or 0),
                    -(x.get('fact_links') or 0),
                    x['name'] or '',
                    x['handle'],
                ))
                return json.dumps(dict(candidate_count=len(items), candidates=items[:20],
                                       remaining_queued_for_later_passes=max(0, len(items) - 20)), ensure_ascii=False)

            async def resolve_nodes(names: list[str]) -> str:
                """Resolve exact stored names or aliases to all matching typed node handles (N#)."""
                if not isinstance(names, list) or not names:
                    raise ValueError('Supply at least 1 nonempty node name')
                cleaned = list(dict.fromkeys(n.strip() for n in names if isinstance(n, str) and n.strip()))
                if not cleaned:
                    raise ValueError('Supply at least 1 nonempty node name')
                compact = []
                for offset in range(0, len(cleaned), 40):
                    reply = await graph.call('resolve_nodes', dict(names=cleaned[offset:offset + 40]))
                    for row in reply.get('results', []):
                        matches = []
                        for m in row.get('matches', []):
                            item = dict(
                                handle=registry.node(m['uuid']),
                                name=m['name'],
                                types=_clean_types(m.get('labels')),
                                scope=(m.get('attributes') or {}).get(owner.prop('scope')),
                                aliases=m.get('aliases') or [],
                            )
                            doc_meta = _artifact_doc_meta(seed_by_uuid.get(m['uuid']), m)
                            if doc_meta:
                                item.update(doc_meta)
                            matches.append(item)
                        compact.append(dict(
                            requested=row['requested'],
                            matches=matches,
                        ))
                return json.dumps(dict(results=compact), ensure_ascii=False)

            async def get_node_links(node_uuids: list[str]) -> str:
                """Read outgoing and incoming PART_OF / structural links for N# handles."""
                ids = _resolve_uuid_list('node_uuids', node_uuids, registry.resolve_node, limit=50)
                try:
                    reply = await graph.call('get_node_links', dict(node_uuids=ids, include_incoming_members=True))
                except GraphToolError:
                    reply = await graph.call('get_node_links', dict(node_uuids=ids))
                out_links = [dict(
                    from_handle=registry.node(l['from_node']['uuid']),
                    from_name=l['from_node']['name'],
                    from_types=_clean_types(l['from_node'].get('labels')),
                    type=l['type'],
                    to_handle=registry.node(l['to_node']['uuid']),
                    to_name=l['to_node']['name'],
                    to_types=_clean_types(l['to_node'].get('labels')),
                    contract=l.get('contract'),
                ) for l in reply.get('links', [])]
                in_links = [dict(
                    from_handle=registry.node(l['from_node']['uuid']),
                    from_name=l['from_node']['name'],
                    from_types=_clean_types(l['from_node'].get('labels')),
                    from_scope=l['from_node'].get('scope'),
                    type=l['type'],
                    to_handle=registry.node(l['to_node']['uuid']),
                    to_name=l['to_node']['name'],
                ) for l in reply.get('incoming_members', [])]
                counts_by_handle = {registry.node(k): v for k, v in (reply.get('incoming_member_counts') or {}).items()}
                return json.dumps(dict(
                    outgoing_or_reviewed_links=out_links,
                    incoming_project_members=in_links,
                    incoming_member_counts=counts_by_handle,
                ), ensure_ascii=False)

            async def _fetch_claims(ids_chunk: list[str], limit_n: int):
                base_args = dict(
                    node_uuids=ids_chunk,
                    kinds=list(records.LIBRARIAN_KINDS),
                    limit_per_node=min(limit_n, 20),
                    history=True,
                    group_assertions=False,
                    verbose=True,
                )
                try:
                    return await graph.call('get_node_claims', dict(base_args, include_outgoing=True))
                except GraphToolError:
                    return await graph.call('get_node_claims', base_args)

            async def get_node_claims(
                node_uuids: list[str],
                limit_per_node: Annotated[int, Field(ge=1, le=15)] = 6,
            ) -> str:
                """Read claims (and PART_OF witnesses for zero-claim Projects) for 1..15 N# node handles.
                Returns episode_handles (E1, E2, ...) to pass to get_source_episodes."""
                ids = _resolve_uuid_list('node_uuids', node_uuids, registry.resolve_node, limit=15)
                results = []
                for offset in range(0, len(ids), 25):
                    reply = await _fetch_claims(ids[offset:offset + 25], limit_per_node)
                    for row in reply.get('results', []):
                        info = row.get('node') or {}
                        claims = []
                        for c in row.get('claims', []):
                            ep_ids = list(dict.fromkeys(a['episode'] for _, a in episode_references(c)))
                            ep_handles = [registry.ep(eid) for eid in ep_ids]
                            claims.append(dict(
                                kind=c.get('kind'),
                                direction=c.get('direction', 'incoming'),
                                valid_at=c.get('valid_at'),
                                statement=c.get('statement') or c.get('fact'),
                                source_ref=c.get('source_ref'),
                                episode_handles=ep_handles,
                            ))
                        mention_handles = [
                            registry.ep(m['episode'])
                            for m in row.get('mention_episodes', [])
                            if m.get('episode')
                        ]
                        entry = dict(
                            handle=registry.node(row['node_uuid']),
                            available=row.get('available', False),
                            name=info.get('name'),
                            types=_clean_types(info.get('labels')),
                            scope=info.get('scope'),
                            aliases=info.get('aliases') or [],
                            total_eligible_claims=row.get('eligible_leaf_count', 0),
                            truncated=row.get('truncated', False),
                            claims=claims,
                        )
                        doc_meta = _artifact_doc_meta(seed_by_uuid.get(row['node_uuid']), info)
                        if doc_meta:
                            entry.update(doc_meta)
                        if mention_handles:
                            entry['mention_episode_handles'] = mention_handles
                        results.append(entry)
                return json.dumps(dict(results=results), ensure_ascii=False)

            async def get_source_episodes(episode_uuids: list[str]) -> str:
                """Open exact original source episodes by E# handle (auto-chunked)."""
                ids = _resolve_uuid_list('episode_uuids', episode_uuids, registry.resolve_ep, limit=60)
                eps, unavail = [], []
                for offset in range(0, len(ids), 20):
                    reply = await graph.call('get_source_episodes', dict(episode_uuids=ids[offset:offset + 20]))
                    for e in reply.get('episodes', []):
                        eps.append(dict(
                            episode_handle=registry.ep(e['uuid']),
                            valid_at=e.get('valid_at'),
                            source_description=e.get('source_description'),
                            content=(e.get('content') or '')[:1800],
                        ))
                    unavail.extend(registry.ep(u) for u in reply.get('unavailable_episode_uuids', []))
                return json.dumps(dict(
                    episodes=eps,
                    unavailable_episodes=unavail,
                ), ensure_ascii=False)

            async def submit_plan(
                decisions: list[NodeDecision],
                summary: str = '',
            ) -> str:
                """Validate and submit node decisions for this pass using N# node handles and E# episode handles.
                Unaddressed discovered nodes are automatically recorded as pending for the next pass."""
                prior_receipts = list(read_receipts(journal))
                linked_already = {
                    uid
                    for tool, args_used, _val in prior_receipts
                    if tool == 'get_node_links'
                    for uid in (args_used.get('node_uuids') or [])
                }
                pre_state = build_state(prior_receipts, registry=registry, seed_nodes=seed_nodes)
                need_links = []
                for d in decisions:
                    tokens = (d.node_uuid, d.target_uuid) if d.action in {'link', 'merge'} else (d.node_uuid,)
                    for raw_tok in tokens:
                        resolved = registry.resolve_node(raw_tok) if isinstance(raw_tok, str) else None
                        if resolved and resolved in pre_state['nodes'] and resolved not in linked_already and resolved not in need_links:
                            need_links.append(resolved)
                for offset in range(0, len(need_links), 30):
                    chunk = need_links[offset:offset + 30]
                    try:
                        await graph.call('get_node_links', dict(node_uuids=chunk, include_incoming_members=True))
                    except GraphToolError:
                        await graph.call('get_node_links', dict(node_uuids=chunk))
                plan, errors = validate_plan(
                    decisions,
                    list(read_receipts(journal)),
                    summary=summary,
                    registry=registry,
                    seed_nodes=seed_nodes,
                )
                if errors:
                    return json.dumps(dict(status='invalid_plan', errors=errors), ensure_ascii=False)
                accepted_holder['plan'] = plan
                return json.dumps(dict(
                    status='plan_accepted',
                    decided_count=len(plan['decisions']),
                    pending_count=len(plan['pending_node_uuids']),
                ), ensure_ascii=False)

            tool_registry: dict[str, tuple[type[BaseModel], Callable[..., Any], dict[str, str]]] = {}
            tool_specs: list[dict[str, Any]] = []
            for name, arg_model, fn in (
                ('find_subjects', _FindSubjectsArgs, find_subjects),
                ('resolve_nodes', _ResolveNodesArgs, resolve_nodes),
                ('get_node_links', _GetNodeLinksArgs, get_node_links),
                ('get_node_claims', _GetNodeClaimsArgs, get_node_claims),
                ('get_source_episodes', _GetSourceEpisodesArgs, get_source_episodes),
                ('submit_plan', _SubmitPlanArgs, submit_plan),
            ):
                spec, limits = _build_tool_spec(name, (fn.__doc__ or '').strip(), arg_model)
                tool_specs.append(spec)
                tool_registry[name] = (arg_model, fn, limits)

            async def dispatch_tool(tool_name: str, raw_args: str) -> str:
                entry = tool_registry.get(tool_name)
                if entry is None:
                    return format_tool_input_error(tool_name, ValueError(f'Unknown tool {tool_name!r}'))
                arg_model, fn, limits = entry
                try:
                    parsed_raw = json.loads(raw_args) if raw_args.strip() else {}
                    if not isinstance(parsed_raw, dict):
                        return json.dumps(dict(
                            status='invalid_arguments',
                            error=f'Invalid JSON input for tool {tool_name}',
                            field_errors=[dict(
                                field='(arguments)', type='object_type',
                                message='Tool arguments must be a JSON object',
                            )],
                            **(dict(limits=limits) if limits else {}),
                        ), ensure_ascii=False)
                    validated = arg_model.model_validate(parsed_raw)
                except (json.JSONDecodeError, ValidationError) as exc:
                    return format_tool_input_error(tool_name, exc, limits=limits)
                try:
                    return await fn(**{field: getattr(validated, field) for field in arg_model.model_fields})
                except ValueError as exc:
                    return format_tool_input_error(tool_name, exc, limits=limits)

            async with _model_client(journal, endpoint, cpu_only=cpu_only, max_dollars=max_dollars,
                                     request_timeout=config['request_timeout']) as client:
                user_prompt = question_text
                if prior_plan is not None:
                    anchor_names = list(dict.fromkeys(
                        d.get('node_name') for d in seed_nodes if d.get('node_name')
                    ))
                    exact_pending = set()
                    if anchor_names:
                        resolved_exact = await graph.call('resolve_nodes', dict(names=anchor_names[:20]))
                        for r in resolved_exact.get('results', []):
                            for m in r.get('matches', []):
                                if m['uuid'] in set(prior_pending):
                                    exact_pending.add(m['uuid'])
                    ordered_pending = sorted(prior_pending, key=lambda u: (0 if u in exact_pending else 1, u))
                    kept_lines = [
                        f"- {registry.node(d['node_uuid'])}: {d.get('node_name')!r} {d.get('node_types')}"
                        for d in seed_nodes if d.get('node_name')
                    ]
                    batch_ids = ordered_pending[:10]
                    pre_claims = await _fetch_claims(batch_ids, 4)
                    batch_lines = []
                    for row in pre_claims.get('results', []):
                        uid = row['node_uuid']
                        info = row.get('node') or {}
                        h = registry.node(uid)
                        sample_eps = []
                        for c in row.get('claims', []):
                            for _, a in episode_references(c):
                                eh = registry.ep(a['episode'])
                                if eh not in sample_eps:
                                    sample_eps.append(eh)
                        for m in row.get('mention_episodes', []):
                            if m.get('episode'):
                                eh = registry.ep(m['episode'])
                                if eh not in sample_eps:
                                    sample_eps.append(eh)
                        doc_suffix = _format_artifact_meta_suffix(_artifact_doc_meta(seed_by_uuid.get(uid), info))
                        batch_lines.append(
                            f"- {h}: {info.get('name')!r} {_clean_types(info.get('labels'))} "
                            f"(scope={info.get('scope')}, claims={row.get('eligible_leaf_count', 0)}{doc_suffix}, episodes={sample_eps[:3]})"
                        )
                    user_prompt = (
                        f"{question_text}\n\n"
                        f"Continuation from prior pass:\n"
                        f"Canonical anchor(s) already kept:\n" + '\n'.join(kept_lines) + "\n"
                        f"Already decided node count: {len(prior_decided)} (excluded from search; do not re-decide them).\n"
                        f"Pending candidate batch for this pass:\n" + '\n'.join(batch_lines) + "\n"
                        f"Inspect claims/links on these N# handles (and merge same-type duplicates that cover the same "
                        f"candidate deliberation before linking the survivor under N1 with a distinct descriptive new_name), "
                        f"open supporting E# episodes via get_source_episodes, and call submit_plan."
                    )
                elif seed_packet is not None and seed_nodes:
                    batch_ids = [s['node_uuid'] for s in seed_nodes[:12]]
                    batch_set = set(batch_ids)
                    want_incoming = seed_packet.get('kind') == 'project_umbrella'
                    pre_claims = await _fetch_claims(batch_ids, 5)
                    try:
                        pre_links = await graph.call(
                            'get_node_links',
                            dict(node_uuids=batch_ids, include_incoming_members=want_incoming),
                        )
                    except GraphToolError:
                        pre_links = await graph.call('get_node_links', dict(node_uuids=batch_ids))
                    batch_lines = []
                    pre_ep_uuids: list[str] = []
                    for row in pre_claims.get('results', []):
                        uid = row['node_uuid']
                        info = row.get('node') or {}
                        h = registry.node(uid)
                        sample_eps = []
                        stmts = []
                        for c in row.get('claims', []):
                            st = (c.get('statement') or c.get('fact') or '').strip()
                            if st and len(stmts) < 2:
                                stmts.append(f"[{c.get('kind')}] {st[:110]}")
                            for _, a in episode_references(c):
                                ep_u = a['episode']
                                eh = registry.ep(ep_u)
                                if eh not in sample_eps:
                                    sample_eps.append(eh)
                                if len(sample_eps) <= 2 and ep_u not in pre_ep_uuids and len(pre_ep_uuids) < 12:
                                    pre_ep_uuids.append(ep_u)
                        for m in row.get('mention_episodes', []):
                            if m.get('episode'):
                                ep_u = m['episode']
                                eh = registry.ep(ep_u)
                                if eh not in sample_eps:
                                    sample_eps.append(eh)
                                if len(sample_eps) <= 2 and ep_u not in pre_ep_uuids and len(pre_ep_uuids) < 12:
                                    pre_ep_uuids.append(ep_u)
                        doc_suffix = _format_artifact_meta_suffix(_artifact_doc_meta(seed_by_uuid.get(uid), info))
                        batch_lines.append(
                            f"- {h}: {info.get('name')!r} {_clean_types(info.get('labels'))} "
                            f"(scope={info.get('scope')}, aliases={info.get('aliases') or []}, "
                            f"claims={row.get('eligible_leaf_count', 0)}{doc_suffix}, episodes={sample_eps[:4]})"
                            + (f"\n    sample claims: {'; '.join(stmts)}" if stmts else '')
                        )
                    # Pre-open top supporting episodes so the model does not burn tool turns retrying submit_plan.
                    pre_ep_lines: list[str] = []
                    if pre_ep_uuids:
                        try:
                            pre_eps = await graph.call('get_source_episodes', dict(episode_uuids=pre_ep_uuids))
                            for ep in (pre_eps.get('episodes') or [])[:12]:
                                eu = ep.get('uuid')
                                body_s = ' '.join(str(ep.get('content') or '').split())[:240]
                                if eu not in pre_ep_uuids or not body_s:
                                    continue
                                eh = registry.ep(eu)
                                pre_ep_lines.append(f"- {eh}: {body_s}")
                        except GraphToolError:
                            pass
                    link_lines = []
                    raw_links = list(pre_links.get('links') or [])
                    if want_incoming:
                        raw_links.extend(pre_links.get('incoming_members') or [])
                    for l in raw_links[:20]:
                        fu, tu = l['from_node']['uuid'], l['to_node']['uuid']
                        # Never mint selectable N# handles for unrelated non-seed incoming children (prevents noop spam).
                        fh = registry.node(fu) if (fu in batch_set or l in (pre_links.get('links') or [])) else f"(context:{l['from_node']['name']!r})"
                        th = registry.node(tu) if (tu in batch_set or l in (pre_links.get('links') or [])) else f"(context:{l['to_node']['name']!r})"
                        link_lines.append(
                            f"- {fh} ({l['from_node']['name']!r}) -[{l['type']} ({l.get('contract') or owner.contract('project')})]-> "
                            f"{th} ({l['to_node']['name']!r})"
                        )
                    ep_block = (
                        "\nPre-opened source episodes (already verified in your journal):\n" + '\n'.join(pre_ep_lines)
                        if pre_ep_lines else '\nNo supporting episode text was returned.'
                    )
                    user_prompt = (
                        f"{question_text}\n\n"
                        f"Pre-loaded candidate packet ({seed_packet.get('packet_id', 'packet')} — {seed_packet.get('kind', 'cluster')}):\n"
                        + '\n'.join(batch_lines)
                        + ("\nExisting PART_OF / structural links (context only; do NOT re-decide already-linked nodes outside the candidate list):\n" + '\n'.join(link_lines) if link_lines else '\nExisting PART_OF / structural links: none')
                        + ep_block
                        + "\n\nClaims and links for N1.. above are already opened in your journal. "
                        "Before citing an episode whose text is missing here, open it with get_source_episodes. "
                        "Apply the graph design rules to the candidate nodes and call submit_plan."
                    )

                token = ROLE.set('Live Librarian')
                final_output = None
                held_exc_reason = None
                try:
                    final_output = await _run_tool_loop(
                        client,
                        model=model_id,
                        instructions=PROMPT,
                        user_prompt=user_prompt,
                        tool_specs=tool_specs,
                        dispatch_tool=dispatch_tool,
                        accepted_holder=accepted_holder,
                        journal=journal,
                        max_turns=config['max_calls'],
                        max_tokens=config['max_output_tokens'],
                        extra_body=endpoint['extra_body'],
                        is_local=endpoint['local'],
                    )
                except Exception as exc:
                    if isinstance(exc, MaxTurnsError) or type(exc).__name__ == 'MaxTurnsExceeded':
                        held_exc_reason = f'{type(exc).__name__}: {exc}'
                        journal.save('last-error.json', dict(error_type=type(exc).__name__, error=str(exc)))
                    else:
                        journal.save('last-error.json', dict(error_type=type(exc).__name__, error=str(exc)))
                        raise
                finally:
                    ROLE.reset(token)

                reads = journal.db.execute(
                    "SELECT COUNT(*) FROM events WHERE kind='graph_read'"
                ).fetchone()[0]
                calls = journal.db.execute(
                    "SELECT COUNT(*) FROM calls WHERE state='complete'"
                ).fetchone()[0]
                plan = accepted_holder.get('plan')
                reason = held_exc_reason
                if plan is None and final_output is not None:
                    plan, errs = validate_plan(final_output, list(read_receipts(journal)),
                                               registry=registry, seed_nodes=seed_nodes)
                    reason = '; '.join(errs) if errs else None
                if plan is not None and prior_plan is not None:
                    now_decided = prior_decided | {d['node_uuid'] for d in plan['decisions']}
                    plan['pending_node_uuids'] = sorted(
                        (set(prior_pending) | set(plan['pending_node_uuids'])) - now_decided
                    )
                status = 'proposal' if plan is not None else ('held_max_turns' if held_exc_reason else 'held_invalid_plan')
                out = dict(
                    status=status,
                    effect_authority='none',
                    model=model_id,
                    model_calls=calls,
                    graph_reads=reads,
                    hold_reason=reason,
                    plan=plan,
                    answer=final_output,
                )
                journal.save('result.json', out)
                print(json.dumps(dict(status=status, model_calls=calls, graph_reads=reads,
                                      decisions=len(plan['decisions']) if plan else 0,
                                      pending=len(plan['pending_node_uuids']) if plan else 0)))


def _gpu_busy_reason(exc: BaseException) -> str | None:
    if isinstance(exc, gpu.Busy):
        return str(exc) or 'GPU lease unavailable'
    if isinstance(exc, BaseExceptionGroup):
        reasons = [_gpu_busy_reason(child) for child in exc.exceptions]
        if all(reasons):
            return '; '.join(dict.fromkeys(reasons))
    # OpenAI wraps transport exceptions before the Agents SDK or task group sees them.
    if isinstance(exc, APIConnectionError) and exc.__cause__ is not None:
        return _gpu_busy_reason(exc.__cause__)
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--question', default='')
    parser.add_argument('--job', type=Path, required=True)
    parser.add_argument('--prior-result', type=Path, default=None)
    parser.add_argument('--seed-packet', type=Path, default=None)
    parser.add_argument('--max-calls', type=int, default=0, help='Optional call limit; 0 lets the agent finish.')
    parser.add_argument('--token-budget', type=int, default=0, help='Optional aggregate budget; 0 is unlimited.')
    parser.add_argument('--request-timeout', type=float, default=0,
                        help='Optional inference read timeout in seconds; 0 waits for completion.')
    parser.add_argument('--profile', choices=['local', 'api'], default=None,
                        help='Runtime profile (local or api); defaults to configured config/wary.yaml profile.')
    parser.add_argument('--provider', default=None,
                        help='Named LLM provider (e.g. local, openai, openrouter); defaults to active profile provider.')
    parser.add_argument('--max-dollars', type=float, default=None,
                        help='Optional USD spend ceiling for metered cloud/BYOM providers.')
    parser.add_argument('--cpu-only', action='store_true', help='The configured local model server runs entirely on CPU.')
    args = parser.parse_args()
    if args.max_calls < 0 or args.token_budget < 0 or args.request_timeout < 0:
        parser.error('call, token, and timeout limits must be nonnegative')
    if args.max_dollars is not None and args.max_dollars < 0:
        parser.error('max-dollars must be nonnegative')
    with job_owner(args.job):
        try:
            asyncio.run(investigate(args))
        except (gpu.Busy, BaseExceptionGroup, APIConnectionError) as exc:
            reason = _gpu_busy_reason(exc)
            if reason is None:
                raise
            receipt = dict(status='gpu_busy', reason=reason)
            (args.job / 'gpu_busy.json').write_text(json.dumps(receipt) + '\n', encoding='utf-8')
            print(json.dumps(receipt), flush=True)
            raise SystemExit(GPU_BUSY_EXIT_CODE) from None


if __name__ == '__main__':
    main()
