"""Build the candidate pool and record the judge's exact request and verdict."""
from __future__ import annotations

from contextlib import nullcontext
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
import time

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.extract import api_billing
from wary.extract import model_receipts
from wary.intake import owner
from wary.recall import selection_representation
from wary.recall import supersession
from wary.recall.hook_queries import PROJECT_SCOPE, TASK_CONTEXT, TASK_QUERIES, _content_tokens, _override
from wary.recall.hook_render import EVIDENCE_GROUPS, assertion_leaves, judge_line, typed_edge_facet
from wary.recall.hook_retrieve import (
    GENERIC_PROJECT_WORDS as _GENERIC_PROJECT_WORDS,
    RANKED_SUBJECT_SEARCH,
    _domain_tokens,
)


# Compatibility aliases for report/replay scripts. Live calls resolve these per request.
JUDGE_URL = api_billing.local_chat_url()
JUDGE_MODEL = owner.local_llm_model()


BATCH_WAIT = 15.0  # longest a hook waits for a background GPU lease
_BATCH_OBSERVED = ContextVar('hook_batch_observed', default=None)
_OUTER_DEADLINE = ContextVar('hook_outer_deadline', default=None)
HOOK_JUDGE = 'memory hook judge (wary.recall.context_assembly)'  # the judge's GPU owner label


JUDGE_CANDIDATES = 12   # records the judge reads: the best of every search, by score
JUDGE_CONTEXT = 2500    # characters of conversation before the prompt
JUDGE_PROMPT = int(owner.env('JUDGE_PROMPT', '3000'))  # cap on prompt text sent to judge so huge pastes do not time out
# Extreme-noise floor for ambient broad-search candidates before judging.
# Calibrated 2026-12-06 on 250 recent live turns: real workstation/project hits extend down to -8.97 while
# 7/8 kept records below -9.0 were pure keyword noise (-9.09..-10.36). Override via WARY_JUDGE_BROAD_FLOOR_LOGIT.
JUDGE_BROAD_FLOOR_LOGIT = float(owner.env('JUDGE_BROAD_FLOOR_LOGIT', '-9.0'))
JUDGE_BROAD_FLOOR = 1 / (1 + math.exp(-JUDGE_BROAD_FLOOR_LOGIT))
# Two-question judge prompts ask whether candidates directly decide the turn or offer relevant precedent;
# code constrains "direct" slots to DIRECT_KINDS.
JUDGE_TWO_QUESTION = True
DIRECT_KINDS = frozenset({'DECISION', 'CORRECTION', 'REQUIREMENT'})
CONTEXT_KINDS = frozenset({'PRINCIPLE', 'PHILOSOPHY', 'PREFERENCE', 'COMMITMENT', 'OPTION', 'PROPOSAL', 'DELIVERABLE',
                           'PROJECT_STATE', 'PROJECT_RISK', 'PROJECT_PURPOSE', 'PROJECT_ROLE', 'PROJECT_RESPONSIBILITY',
                           'PROJECT_LINK', 'PROJECT_GAIN', 'STATE_EVENT', 'NODE PROPERTY', 'NODE RELATIONSHIP'})
# Kinds whose meaning is tied to a specific project/moment; never surface cross-project in ambient turns
# when their project_names are disjoint from the active workspace/conversation context.
PROJECT_LOCAL_KINDS = frozenset({'PROJECT_STATE', 'PROJECT_RISK', 'PROJECT_PURPOSE', 'PROJECT_ROLE',
                                 'PROJECT_RESPONSIBILITY', 'PROJECT_LINK', 'PROJECT_GAIN',
                                 'COMMITMENT', 'PROPOSAL', 'DELIVERABLE'})
AMBIENT_EXCLUDED_KINDS = frozenset({'QUESTION', 'HYPOTHESIS', 'REACTION', 'INTERPRETATION', 'STATUS', 'PART_OF'})
LITERAL_ONLY_KINDS = frozenset({'REFERENCE', 'USES', 'OWNS', 'SERVES'})
_NODE_PROPERTY_SCAFFOLD = re.compile(
    r';\s*source time [^;]+;\s*currentness unknown\.\s*'
    r'(?:Source quote:|Extracted from graph edge [^;]*;\s*cited episode:)\s*',
    re.IGNORECASE,
)
_EPHEMERAL_UNIT = (
    r'(?:task|request|run|build|commit|turn|session|chat|conversation|exchange|pass|stretch|audit|export|test|'
    r'acceptance\s+test|review|reply|message|email|draft|report|handoff|check|sweep|prompt|job|wave|investigation|'
    r'comparison|search|goal|audition|exercise|illustration|edit|cleanup|issue|question|revision|memo|plan|'
    r'update(?:\s+and\s+subsequent\s+installation)?)'
)
_ONE_OFF_TASK_CONDITION = re.compile(
    rf'(?:\b(?:for|on|in)\s+(?:this|that)\s+(?:[A-Za-z0-9_./+-]+\s+){{0,4}}{_EPHEMERAL_UNIT}\b(?:\s+task)?\s*(?:only\b|\.?$)|'
    r'\b(?:for|on|in)\s+the\s+(?:[A-Za-z0-9_./+-]+\s+){0,6}(?:task|build|run|pass|wave|sweep|commit|turn|session|chat|'
    r'conversation|investigation|handoff|stretch|audit)\b(?:\s+task)?\s+only\b|'
    rf'\b(?:for|on|in)\s+the\s+(?:current|latest|present|immediate)\s+(?:[A-Za-z0-9_./+-]+\s+){{0,4}}{_EPHEMERAL_UNIT}\b(?:\s+only\b|\.?$)|'
    r'^\s*only\s+(?:for|on|in)\s+(?:this|that|the)\s+(?:[A-Za-z0-9_./+-]+\s+){0,6}(?:task|request|build|run|pass|wave|sweep|commit|turn|'
    r'session|chat|conversation|investigation|handoff|stretch|audit)\b(?:\s+task)?\.?\s*$|'
    rf'^\s*(?:this|that)\s+(?:[A-Za-z0-9_./+-]+\s+){{0,4}}{_EPHEMERAL_UNIT}\b\s+only\b)',
    re.IGNORECASE,
)


def is_one_off_task_record(c: dict) -> bool:
    """True for a DIRECT_KINDS record explicitly tagged by extraction conditions as one-off ('for this task only', 'in this conversation', etc.)."""
    if c.get('kind') not in DIRECT_KINDS:
        return False
    return bool(_ONE_OFF_TASK_CONDITION.search(str(c.get('conditions') or '')))


def _project_distinctive_tokens(project_names: list[str] | None) -> set[str]:
    tokens: set[str] = set()
    for name in project_names or []:
        for word in re.findall(r'[A-Za-z0-9]{3,}', str(name)):
            low = word.casefold()
            if low not in _GENERIC_PROJECT_WORDS:
                tokens.add(low)
            for part in re.findall(r'[A-Z]+(?=[A-Z][a-z]|\d|\b)|[A-Z]?[a-z]+|\d+', word):
                plow = part.casefold()
                if len(plow) >= 3 and plow not in _GENERIC_PROJECT_WORDS:
                    tokens.add(plow)
    return tokens


def is_unrelated_project_local(c: dict, context_tokens: frozenset[str] | set[str]) -> bool:
    """True for a project-local kind whose project_names are completely disjoint from the active turn/workspace context."""
    if not context_tokens or c.get('kind') not in PROJECT_LOCAL_KINDS:
        return False
    proj_tokens = _project_distinctive_tokens(c.get('project_names'))
    if not proj_tokens:
        return False
    return not (proj_tokens & context_tokens)


# Backward-compatibility alias for older callers/tests.
is_one_off_task_requirement = is_one_off_task_record
SUBJECT_POOL_CAP = 3
SOURCE_RECALL_JUDGE = (
    "For factual recall, a SOURCE CONVERSATION can be direct evidence of what was recommended or discussed, "
    "even if the user never acknowledged it. Preserve who said what. Treat a recommendation as the assistant’s "
    "proposal unless the source establishes the user’s adoption. Select only evidence that bears on this request.")


def _judge_system(two_question: bool, who: str | None=None) -> str:
    name = who or owner.owner_name()
    if two_question:
        second = f'Second question, whether or not direct records were found: would the <Context> benefit from making the assistant aware of how {name} has handled similar situations in the past, or of principles which might help the assistant navigate it? If yes, list those under "similar". Keep only records that add useful context beyond the direct answer; either list may be empty. A record that shares words with the <Context> but not the situation belongs in neither list. '
        return f'Here are records of things {name} has said in earlier conversations. They were matched based on the <Context> of the current thread. First question: do any of them directly address the topic at hand in the <Context>? That is, has this been previously decided or corrected? If yes, serve those to the assistant: list them under "direct". ' + second + 'If neither question has a yes, return both lists empty; that is a good answer. Reply with JSON only: {"direct": ["<record id>", ...], "similar": ["<record id>", ...]}'
    return f"""You decide which memory records, if any, the assistant should see before it answers {name}'s new message. The records are statements extracted from {name}'s earlier conversations. Remove a record only if it clearly does not bear on this message or the work underway in the conversation. Keep a record that could inform the answer, including a decision, correction or principle that applies to the situation even when the message does not mention it. Do not keep a record that concerns other work. Reply with JSON only: {{"pass": ["<record id>", ...]}}"""


JUDGE_SYSTEM_TWO_QUESTION = _judge_system(True)
JUDGE_SYSTEM = _judge_system(False)


_SOURCE_SHA256 = None


def source_sha256() -> str | None:
    """Fingerprint the five loaded hook modules once per process."""
    global _SOURCE_SHA256
    if _SOURCE_SHA256 is None:
        import hashlib
        directory = Path(__file__).resolve().parent
        names = ('context_assembly.py', 'hook_queries.py', 'hook_retrieve.py', 'hook_select.py', 'hook_render.py')
        digest = hashlib.sha256()
        try:
            for name in names:
                digest.update(name.encode('utf-8') + b'\0')
                digest.update((directory / name).read_bytes())
                digest.update(b'\0')
            _SOURCE_SHA256 = digest.hexdigest()
        except OSError:
            _SOURCE_SHA256 = ''
    return _SOURCE_SHA256 or None


def label_identity(c: dict) -> dict:
    """What a judge label stood for, copied from the candidate as retrieved; a missing field stays None. A passage
    or an artifact keeps its own identity and is never given a record's. extraction_revision is the extraction's own
    field, which for some contracts is a tag (wary-philosophy) and not a content revision."""
    if 'artifact' in c:
        p = c['artifact']
        return dict(type='artifact_passage', record=c.get('record'), uuid=p.get('uuid'), kind=c.get('kind'),
                    chat_ref=p.get('chat_ref'), title=p.get('title'))
    if 'passage' in c:
        p = c['passage']
        return dict(type='article_passage', record=c.get('record'), uuid=p.get('uuid'), kind=c.get('kind'),
                    url=p.get('url'))
    group = c.get('assertion')
    return dict(type={'NODE PROPERTY': 'node_property', 'NODE RELATIONSHIP': 'node_relationship'}.get(c.get('kind'), 'record'),
                record=c.get('record'), logical=c.get('logical'), uuid=c.get('uuid'),
                kind=c.get('kind'), extraction_revision=(c.get('extraction') or {}).get('revision'),
                 **(dict(durability=c['durability']) if typed_edge_facet(c) else {}),
                source_ref=c.get('source_ref'), identity=c.get('identity'),
                **(dict(subject_discovery=c['subject_discovery']) if c.get('subject_discovery') else {}),
                **(dict(subject_discoveries=c['subject_discoveries']) if c.get('subject_discoveries') else {}),
                **(dict(assertion={k: group.get(k) for k in ('assertion_group_id', 'representative_logical_id',
                                                             'review_plan_revision', 'correspondence_digest',
                                                             'display_basis', 'families')}) if group else {}))


def _is_direct_eligible(entry: dict) -> bool:
    """True when a candidate entry may occupy the `direct` tier."""
    return 'source_window' in entry or any(
        leaf.get('kind') in DIRECT_KINDS and leaf.get('contract') != owner.contract('observation')
        for leaf in assertion_leaves(entry)
    )


def _validate_route_selection(answer, labels, *, two_question: bool, decisions: bool) -> dict:
    fields = ('direct', 'similar') if (two_question or decisions) else ('pass',)
    if not isinstance(answer, dict):
        raise ValueError('Judge returned an invalid label selection')
    if decisions or not two_question:
        if set(answer) != set(fields):
            raise ValueError('Judge returned an invalid label selection')
    else:
        if not answer or not set(answer).issubset({'direct', 'similar'}):
            raise ValueError('Judge returned an invalid label selection')
    for key in answer:
        value = answer[key]
        if not isinstance(value, list) or any(not isinstance(p, str) or p not in labels for p in value):
            raise ValueError('Judge returned an invalid label selection')
    return {field: list(answer.get(field, [])) for field in fields}


def complementary_selection(answer: dict, labels: dict) -> tuple[list, dict]:
    """Preserve selected context beside direct evidence without upgrading its authority."""
    direct = list(dict.fromkeys(str(x) for x in answer.get('direct') or []))
    similar = list(dict.fromkeys(str(x) for x in answer.get('similar') or [] if str(x) not in direct))
    # A source window can directly answer a recall request. An attachment supplies reference material.
    held = [p for p in direct if p in labels and not _is_direct_eligible(labels[p])]
    similar += [p for p in held if any(k in labels[p] for k in ('artifact', 'passage'))
                or any(leaf.get('kind') in (CONTEXT_KINDS - {'PROJECT_STATE'}) | LITERAL_ONLY_KINDS
                       or leaf.get('contract') == owner.contract('observation')
                       for leaf in assertion_leaves(labels[p]))]
    kept_direct = [p for p in direct if p not in held]
    # Context complements direct evidence; kind demotion does not erase it.
    similar = list(dict.fromkeys(similar))
    passed = kept_direct + similar
    tiers = dict(direct=kept_direct, similar=similar, not_direct_kind=held)
    return passed, tiers


def judge_exposure(labels: dict, shown: dict, system: str) -> dict:
    """Receipt telemetry: offered label source identities, exact shown line hashes, and selector parameters."""
    import hashlib
    two_question = _override('JUDGE_TWO_QUESTION', JUDGE_TWO_QUESTION)
    return dict(labels={k: label_identity(c) for k, c in labels.items()},
                line_sha256={k: hashlib.sha256(line.encode('utf-8')).hexdigest() for k, line in shown.items()},
                selector=dict(source_sha256=source_sha256(),
                              system_sha256=hashlib.sha256(system.encode('utf-8')).hexdigest(),
                              format='two-question+context-2' if two_question else 'single-1',
                              context_policy='complementary' if two_question else None,
                              direct_kinds=sorted(DIRECT_KINDS) if two_question else None,
                              switches=dict(JUDGE_TWO_QUESTION=two_question,
                                            PROJECT_SCOPE=_override('PROJECT_SCOPE', PROJECT_SCOPE),
                                            TASK_CONTEXT=_override('TASK_CONTEXT', TASK_CONTEXT),
                                            TASK_QUERIES=_override('TASK_QUERIES', TASK_QUERIES),
                                            EVIDENCE_GROUPS=_override('EVIDENCE_GROUPS', EVIDENCE_GROUPS),
                                            selection_representation=selection_representation.mode()),
                              model=owner.role_model('selector', 'SELECTOR_MODEL', provider='local')))


def api_selector_model(llm: dict) -> str | None:
    if 'providers' in llm:
        llm = owner.provider_config(owner.active_provider() or 'openai')
    return (owner.env('SELECTOR_MODEL') or (llm.get('roles') or {}).get('selector')
            or llm.get('selector_model') or llm.get('small_model')
            or owner.env('MODEL') or owner._unexpanded(llm.get('model')))


GEMINI_DECISIONS_THRESHOLD = 0.50


def _decisions_threshold(settings: dict) -> float:
    raw = owner.env('DECISIONS_THRESHOLD')
    val = raw if raw is not None else settings.get('threshold', GEMINI_DECISIONS_THRESHOLD)
    try:
        threshold = float(val) if not isinstance(val, bool) else math.nan
    except (TypeError, ValueError):
        threshold = math.nan
    if not math.isfinite(threshold) or not (0.0 < threshold < 1.0):
        raise ValueError(f'Decisions selector threshold must be between 0 and 1, got {val!r}')
    return threshold


def _gemini_decisions_questions(labels: dict[str, dict], owner_label: str, *,
                                preceding_question: bool = False, source_recall: bool = False) -> dict[str, dict]:
    """Translate Wary's two-question hook rubric into one typed 3-way choice question per candidate."""
    extra = []
    if preceding_question:
        extra.append(
            'Read each source exchange in order: a user reply that settles the assistant question asked about the '
            'current request is direct evidence; only attribute a detail to the user when the reply supports it.'
        )
    if source_recall:
        extra.append(
            'For factual recall, a SOURCE CONVERSATION can be direct evidence of what was recommended or discussed; '
            'treat an assistant recommendation as a proposal unless the source establishes adoption.'
        )
    suffix = (' ' + ' '.join(extra)) if extra else ''
    questions: dict[str, dict] = {}
    for label in labels:
        questions[label] = {
            'type': 'choice',
            'instructions': (
                f"Given {owner_label}'s current thread and new message in <Context>, decide whether candidate record "
                f"[{label}] should be shown to the assistant before it answers. Judge [{label}] by the actual "
                f"situation and referent in <Context>, not mere surface word overlap.{suffix}"
            ),
            'criteria': {
                'direct': (
                    f"[{label}] directly addresses the topic at hand in <Context>: a prior decision, "
                    f"correction, or requirement by {owner_label} that governs or settles what is being asked or decided now."
                ),
                'similar': (
                    f"[{label}] adds genuinely useful context beyond a direct answer: how {owner_label} handled a "
                    "related situation, an applicable principle, or relevant ongoing history that helps the "
                    "assistant navigate <Context>."
                ),
                'skip': (
                    f"[{label}] does not apply to the actual situation in <Context>, only shares surface "
                    "words or homonyms with a different topic/project, is inapplicable or stale for this turn, "
                    "or adds noise."
                ),
            },
        }
    return questions


_DECISION_CHOICES = frozenset({'direct', 'similar', 'skip'})


def _parse_gemini_decisions(answered: dict, labels: dict[str, dict], *,
                            threshold: float = GEMINI_DECISIONS_THRESHOLD) -> tuple[dict, dict]:
    """Convert Decisions API probability maps into Wary direct/similar label lists via coherent marginal P(keep)."""
    answers = answered.get('answers') if isinstance(answered, dict) else None
    if not isinstance(answers, dict):
        raise ValueError('Decisions API response missing answers mapping')
    if set(answers) != set(labels):
        missing = sorted(set(labels) - set(answers))
        extra = sorted(set(answers) - set(labels))
        if missing:
            raise ValueError(f'Decisions API response missing answer for offered label {missing[0]}')
        raise ValueError(f'Decisions API response returned unexpected label {extra[0]}')
    direct: list[str] = []
    similar: list[str] = []
    scores: dict[str, dict] = {}
    for label in labels:
        entry = answers.get(label)
        if not isinstance(entry, dict):
            raise ValueError(f'Decisions API response missing answer for offered label {label}')
        choice = entry.get('choice')
        if choice is not None and choice not in _DECISION_CHOICES:
            raise ValueError(f'Decisions API returned invalid choice for {label}: {choice!r}')
        probs = entry.get('probabilities')
        if not isinstance(probs, dict) or set(probs) != _DECISION_CHOICES:
            raise ValueError(f'Decisions API response missing required choice probabilities for {label}')
        parsed_probs = {}
        for key in ('direct', 'similar', 'skip'):
            raw_val = probs[key]
            if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
                raise ValueError(f'Decisions API returned non-numeric probability for {label}.{key}')
            val = float(raw_val)
            if not math.isfinite(val) or val < 0.0 or val > 1.0:
                raise ValueError(f'Decisions API returned out-of-range probability for {label}')
            parsed_probs[key] = val
        total_prob = parsed_probs['direct'] + parsed_probs['similar'] + parsed_probs['skip']
        if abs(total_prob - 1.0) > 0.05:
            raise ValueError(f'Decisions API probabilities for {label} do not sum to 1 (sum={total_prob:.4f})')
        p_direct, p_similar, p_skip = parsed_probs['direct'], parsed_probs['similar'], parsed_probs['skip']
        p_keep = p_direct + p_similar
        if p_keep >= threshold:
            if p_direct >= p_similar and _is_direct_eligible(labels[label]):
                direct.append(label)
            else:
                similar.append(label)
        scores[label] = dict(
            choice=choice,
            p_keep=round(p_keep, 4),
            p_direct=round(p_direct, 4),
            p_similar=round(p_similar, 4),
            p_skip=round(p_skip, 4),
        )
    return dict(direct=direct, similar=similar), scores


async def api_decisions_reply(base_url, key, wire, timeout, attempt, *, provider=None):
    import asyncio
    import httpx
    from wary.extract import api_transport

    async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=timeout) as client:
        request = client.build_request('POST', attempt['url'], content=wire,
                                       headers={'x-goog-api-key': key, 'Content-Type': 'application/json'})

        async def dispatch(request, **options):
            attempt['sent'] = True
            return await client.send(request, **options)

        response = await asyncio.wait_for(api_transport.send(
            request, dispatch, operation='decisions_selector', base_url=base_url, input_rate=0, provider=provider,
        ), timeout)
        attempt['http_status'] = response.status_code
        return response


async def api_selector_reply(base_url, key, wire, timeout, attempt, *, provider=None, token_limit=None):
    import asyncio
    import httpx
    from wary.extract import api_transport

    async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=timeout) as client:
        request = client.build_request('POST', attempt['url'], content=wire,
                                       headers={'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'})

        async def dispatch(request, **options):
            attempt['sent'] = True
            return await client.send(request, **options)

        response = await asyncio.wait_for(api_transport.send(
            request, dispatch, operation='selector', base_url=base_url, input_rate=0, provider=provider,
            selector_token_limit=token_limit if token_limit is not None else api_transport.DEFAULT_SELECTOR_LIMIT,
        ), timeout)
        attempt['http_status'] = response.status_code
        return response


def _bound_judge_prompt(prompt: str, limit: int | None = None) -> str:
    """Keep huge pasted code/SVG/CSS prompts bounded for local judge prefill while preserving opening and closing prose."""
    cap = _override('JUDGE_PROMPT', JUDGE_PROMPT) if limit is None else limit
    if cap <= 0 or len(prompt) <= cap:
        return prompt
    head = (cap * 2) // 3
    tail = max(cap - head, 200)
    omitted = len(prompt) - head - tail
    if omitted <= 40:
        return prompt[:cap]
    return f'{prompt[:head]}\n...[truncated {omitted} chars]...\n{prompt[-tail:]}'


def resolve_selector_route() -> tuple[str | None, bool, dict]:
    """Resolve `(model, is_local, settings)` consistently for both candidate assembly and judge dispatch."""
    routes = owner.role_routes('selector')
    if routes:
        route = routes[0]
        return route['model'], owner.provider_is_local(route['provider']), owner.provider_config(route['provider'])
    provider = owner.active_provider()
    settings = owner.provider_config(provider or 'openai')
    model = api_selector_model(settings)
    if not provider and not model and not (owner.env('API_URL') or os.environ.get('OPENAI_API_URL')):
        model = owner.role_model('selector', 'SELECTOR_MODEL', provider='local')
    local = api_billing.local_enabled(model)
    local_provider = provider if provider and owner.provider_is_local(provider) else None
    if local and (local_provider or not model):
        model = owner.role_model('selector', 'SELECTOR_MODEL', provider=local_provider or 'local')
    return model, local, settings


def _token_usage(usage):
    if not isinstance(usage, dict):
        return None
    counts = {k: v for k, v in usage.items() if k in (
        'input_tokens', 'output_tokens', 'cached_input_tokens', 'cache_write_input_tokens',
        'reasoning_output_tokens', 'prompt_tokens', 'completion_tokens', 'total_tokens'
    ) and type(v) is int and v >= 0}
    for src, dst in (('total_input_tokens', 'input_tokens'), ('inputTokens', 'input_tokens'),
                     ('total_output_tokens', 'output_tokens'), ('outputTokens', 'output_tokens')):
        if type(usage.get(src)) is int and usage[src] >= 0:
            counts.setdefault(dst, usage[src])
    for bucket in ('input_tokens_details', 'prompt_tokens_details', 'output_tokens_details', 'completion_tokens_details'):
        values = usage.get(bucket)
        if isinstance(values, dict):
            for key, name in [('cached_tokens', 'cached_input_tokens'), ('cache_write_tokens', 'cache_write_input_tokens'),
                              ('reasoning_tokens', 'reasoning_output_tokens')]:
                if type(values.get(key)) is int and values[key] >= 0:
                    counts.setdefault(name, values[key])
    return counts or None


def judge_records(prompt: str, conversation: str, candidates: list[dict], timeout: float) -> dict:
    """Apply only prequalified, authorized alternatives within the hook's remaining time."""
    deadline = time.monotonic() + timeout
    routes = owner.role_routes('selector')
    if not routes:
        return _judge_once(prompt, conversation, candidates, max(0, deadline - time.monotonic()))
    attempts = []
    from wary.intake.process_lock import wait_deadline
    outer_token = _OUTER_DEADLINE.set(time.perf_counter() + timeout)
    try:
        with wait_deadline(timeout):
            for i, route in enumerate(routes):
                left = deadline - time.monotonic()
                if left <= 0:
                    error = TimeoutError('No time left for the configured judge')
                    error.wary_judge_attempt = dict(attempts=attempts)
                    raise error
                attempt_timeout = min(left, route['timeout']) if route.get('timeout') else left
                try:
                    verdict = _judge_once(prompt, conversation, candidates, attempt_timeout, route=route)
                except Exception as exc:
                    from wary.extract.api_transport import BudgetRefusal
                    attempt = getattr(exc, 'wary_judge_attempt', {})
                    attempts.append(dict(provider=route['provider'], requested_model=route['model'], effort=route['effort'],
                                         served_model=attempt.get('served_model'), status=type(exc).__name__, receipt_id=attempt.get('receipt_id'),
                                         usage=attempt.get('usage'), service_tier=attempt.get('service_tier'), sent=attempt.get('sent', False)))
                    exc.wary_judge_attempt = dict(attempt, attempts=attempts)
                    if isinstance(exc, BudgetRefusal) or i + 1 == len(routes):
                        raise
                else:
                    attempts.append(dict(provider=route['provider'], requested_model=route['model'], effort=route['effort'],
                                         served_model=verdict['call'].get('served_model'), status='settled',
                                         receipt_id=verdict['call'].get('receipt_id'), usage=verdict['call'].get('usage'), service_tier=verdict['call'].get('service_tier'), sent=True))
                    verdict['call'].update(attempts=attempts, degraded=i > 0)
                    return verdict
    finally:
        _OUTER_DEADLINE.reset(outer_token)


def _judge_once(prompt, conversation, candidates, timeout, *, route=None, qualification_probe=False):
    from wary.intake.process_lock import wait_deadline
    outer_dl = _OUTER_DEADLINE.get()
    lock_budget = max(timeout, outer_dl - time.perf_counter()) if outer_dl is not None else timeout
    with wait_deadline(lock_budget):
        return _dispatch_judge(prompt, conversation, candidates, timeout, route, qualification_probe)


def _dispatch_judge(prompt, conversation, candidates, timeout, route, qualification_probe):
    """The configured judge keeps candidates that bear on this turn. Returns the kept records and the exact
    request and reply. Records are shown as their statement line under short labels in deterministic MiniLM
    rank order, plus the date and any reviewed change from a linked record."""
    start = time.perf_counter()
    outer_deadline = _OUTER_DEADLINE.get()
    if outer_deadline is None:
        outer_deadline = start + timeout
    import urllib.error
    import urllib.request
    two_question = _override('JUDGE_TWO_QUESTION', JUDGE_TWO_QUESTION)
    provider = route['provider'] if route else owner.active_provider()
    if route:
        model, local, settings = (route['model'], owner.provider_is_local(provider), owner.provider_config(provider))
    else:
        model, local, settings = resolve_selector_route()
    seat = owner.is_seat_provider(provider)
    decisions = not local and (not seat) and (str(settings.get('protocol') or '').strip().lower() == 'gemini_decisions')
    order = list(candidates)
    labels = {f'R{i:02d}': c for i, c in enumerate(order, 1)}
    shown = {k: judge_line(k, c) for k, c in labels.items()}
    lines = '\n'.join(shown.values())
    owner_label = owner.owner_name()
    judge_prompt = _bound_judge_prompt(prompt)
    if two_question or decisions:
        user = f"<Context>\nThe thread so far (oldest first, truncated):\n{conversation[-JUDGE_CONTEXT:]}\n\n{owner_label}'s new message:\n{judge_prompt}\n</Context>\n\nCandidate records:\n" + lines
    else:
        user = f"Conversation so far (oldest first, truncated):\n{conversation[-JUDGE_CONTEXT:]}\n\n{owner_label}'s new message:\n{judge_prompt}\n\nCandidate records:\n" + lines
    system = _judge_system(two_question, owner_label)
    has_preceding_question = any((c.get('preceding_question') for c in candidates))
    has_source_recall = any((e['role'] == 'assistant' for c in candidates for e in c.get('source_window', {}).get('episodes', [])))
    if has_preceding_question:
        system += '\n\nRead each source exchange in order. The assistant question identifies what was being decided. A user reply that settles the choice asked about in the current request is direct evidence. Only attribute a choice or detail to the user when the reply supports it.'
    if has_source_recall:
        system += '\n\n' + SOURCE_RECALL_JUDGE
    decisions_threshold = None
    seat_transport = None
    if seat:
        if not route:
            label = 'Claude' if provider == 'claude-seat' else 'Codex'
            raise ValueError(f'{label} judge requires a qualified, authorized selector assignment')
        if provider == 'claude-seat':
            from wary.extract import claude_seat as seat_transport
        else:
            from wary.extract import codex_seat as seat_transport
    body = dict(model=model, temperature=0, response_format=dict(type='json_object'), messages=[dict(role='system', content=system), dict(role='user', content=user)])
    exposure = judge_exposure(labels, shown, system)
    attempt = dict(url=owner.local_llm_api_base(model, provider=provider) + '/chat/completions' if local and route else api_billing.local_chat_url(model) if local else provider if seat else None, provider=provider, sent=False, receipt_id=None, **exposure)
    if not local:
        exposure['selector'].update(route=provider if seat else 'gemini-decisions' if decisions else 'api-selector', model=None)
    memory_dir = Path(owner.env('MEMORY_DIR') or owner.ROOT / 'data/state/memory')
    receipt_path = Path(owner.env('HOOK_RECEIPTS') or memory_dir / 'hook-receipts.jsonl')
    content_mode = 'exact' if owner.env('HOOK_DIAGNOSTICS') == 'full' else 'metadata_only'
    prompt_sha = model_receipts.prompt_digest(system)
    rid = None
    raw_reply_bytes: bytes | None = None
    served_model: str | None = None
    model_mismatch = False
    outcome_event = 'error'

    def record_intent_safe(wire_bytes: bytes):
        nonlocal rid
        try:
            rec = model_receipts.record_intent(receipt_path, stage='hook-judge', role='hook_selector', prompt_sha256=prompt_sha, route=attempt['url'], requested_model=model, request_payload=wire_bytes, lock_timeout=max(0.0, timeout - (time.perf_counter() - start)), content_mode=content_mode, local=local)
            rid = rec['receipt_id']
            attempt['receipt_id'] = rid
        except Exception as exc:
            attempt['receipt_state'] = 'write_failed'
            attempt['receipt_error'] = f'{type(exc).__name__}: {exc}'
            if route and (not local):
                raise

    def record_outcome_safe():
        if rid is None:
            return
        try:
            model_receipts.record_outcome(receipt_path, receipt_id=rid, event=outcome_event, stage='hook-judge', role='hook_selector', prompt_sha256=prompt_sha, route=attempt['url'], requested_model=model, served_model=served_model, model_mismatch=model_mismatch, response_payload=raw_reply_bytes, lock_timeout=min(2.0, max(0.0, outer_deadline - time.perf_counter())), content_mode=content_mode, local=local, error=attempt.get('error'), usage=attempt.get('usage'), service_tier=provider if seat else 'gemini-decisions' if decisions else None, metadata=dict(seconds=round(time.perf_counter() - start, 3), provider=provider, effort=(route or {}).get('effort')))
            attempt['receipt_state'] = 'recorded'
        except Exception as exc:
            attempt['receipt_state'] = 'write_failed'
            attempt['receipt_error'] = f'{type(exc).__name__}: {exc}'
    try:
        if seat:
            body = seat_transport.judge_body(model, (route or {}).get('effort'), system, user, labels, two_question=two_question)
            key = None
            exposure['selector']['model'] = model
        elif local:
            if route and settings.get('api_url'):
                expected = owner.local_llm_api_base(model, endpoint=settings['api_url'], provider=provider)
                if attempt['url'] != expected + '/chat/completions':
                    raise api_billing.NotSentError('Local endpoint differs from the qualified provider configuration')
            key = owner.local_llm_api_key(model, provider=provider) if route else owner.local_llm_api_key(model)
            exposure['selector']['model'] = model
            if (effort := (route.get('effort') if route else owner.local_reasoning_effort(model))):
                body['reasoning_effort'] = effort
                api_billing.apply_local_reasoning_guard(body)
            if any((False for c in candidates)):
                pass
        elif decisions:
            if not model:
                raise ValueError('Decisions judge requires a configured model')
            decisions_threshold = _decisions_threshold(settings)
            provider = provider if route else api_billing.check_route(model)
            base_url = api_billing.provider_api_url(provider)
            expected = settings.get('api_url')
            if not expected or api_billing.normalize_api_url(expected) != base_url:
                raise api_billing.NotSentError('API endpoint differs from the qualified provider configuration')
            if api_billing._official(base_url):
                raise api_billing.NotSentError('Decisions protocol cannot dispatch to the OpenAI endpoint')
            key = api_billing.inference_credential(provider=provider, url=base_url)
            questions = _gemini_decisions_questions(labels, owner_label, preceding_question=has_preceding_question, source_recall=has_source_recall)
            body = dict(model=model, input=user, questions=questions)
            attempt['url'] = f'{base_url}/decisions'
            prompt_sha = model_receipts.prompt_digest(json.dumps(questions, sort_keys=True, ensure_ascii=False))
            exposure['selector'].update(model=model, format='gemini-decisions-choice-1', context_policy='complementary', direct_kinds=sorted(DIRECT_KINDS), system_sha256=prompt_sha, threshold=decisions_threshold)
        else:
            from wary.extract import api_transport
            if not model:
                raise ValueError('API judge requires a configured model')
            provider = provider if route else api_billing.check_route(model)
            if provider == 'antigravity':
                raise ValueError('The API judge requires an OpenAI-compatible inference endpoint')
            base_url = api_billing.provider_api_url(provider)
            if route:
                expected = settings.get('api_url') or (api_billing.OPENAI_URL if provider == 'openai' else None)
                if not expected or api_billing.normalize_api_url(expected) != base_url:
                    raise api_billing.NotSentError('API endpoint differs from the qualified provider configuration')
            key = api_billing.inference_credential(provider=provider, url=base_url)
            attempt['url'] = f'{base_url}/chat/completions'
            exposure['selector']['model'] = model
            configured_limit = owner.env('SELECTOR_MAX_TOKENS')
            if configured_limit is None:
                configured_limit = settings.get('selector_max_tokens')
            reasoning = api_billing.is_openai_reasoning_model(model)
            default_limit = api_transport.MAX_SELECTOR_TOKENS if reasoning else 256
            token_limit = int(configured_limit) if configured_limit is not None else default_limit
            if reasoning:
                del body['temperature']
                body['max_completion_tokens'] = token_limit
            else:
                body['max_tokens'] = token_limit
            if route and route['effort']:
                body['reasoning_effort'] = route['effort']
            if api_billing._official(base_url):
                body['service_tier'] = 'default'
        wire = json.dumps(body).encode()
        if not seat and api_billing.is_real_transport_secret(key, attempt.get('url')) and (key.encode() in wire):
            raise ValueError('Graph inference body contains the transport credential')
        attempt.update(request=body, serialized_request=wire.decode('utf-8'))
        record_intent_safe(wire)
        from wary.extract.api_transport import BudgetRefusal
        if seat:
            try:
                with api_billing._zero_cost_reservation(body, refusal=BudgetRefusal):
                    left = timeout - (time.perf_counter() - start)
                    if left <= 0:
                        label = 'Claude' if provider == 'claude-seat' else 'Codex'
                        raise TimeoutError(f'No time left for the {label} judge')
                    attempt['sent'] = True
                    answered = seat_transport.extract(body, timeout=left)
            except api_billing.NotSentError:
                attempt['sent'] = False
                raise
            raw_reply = json.dumps(answered).encode()
        elif local:
            from wary.extract import gpu
            from wary.extract.shared_gateway import shared_route
            request = urllib.request.Request(attempt['url'], data=wire, headers={'Content-Type': 'application/json'})
            request.add_unredirected_header('Authorization', f'Bearer {key}')
            wait = max(timeout - (time.perf_counter() - start) - 1.0, 0.0)
            adm = owner.endpoint_admission(attempt['url'], model=model)
            policy = owner.hook_contention_config()
            if shared_route(attempt['url']) or adm['mode'] in ('none', 'gateway'):
                lease_ctx = gpu.inference_owner(attempt['url'], HOOK_JUDGE, wait=wait, priority=True, model=model)
            else:
                eff_pool = adm['pool'] if adm['pool'] != 'default' else None
                eff_lane = adm['lane'] or 'hook'
                allow_lanes = adm['mode'] == 'lanes'
                held = gpu.blocking_holder(eff_lane, pool=eff_pool, allow_lanes=allow_lanes)
                if held and (not held.startswith(HOOK_JUDGE)):
                    attempt['gpu_batch_holder'] = held
                    attempt['gpu_contention_policy'] = policy['on_busy']
                    if policy['on_busy'] == 'quiet':
                        batch_budget = policy['batch_wait_seconds'] if policy['batch_wait_seconds'] is not None else BATCH_WAIT
                        observed = _BATCH_OBSERVED.get()
                        elapsed = time.monotonic() - observed[1] if observed and observed[0] == held else 0.0
                        wait = min(wait, max(gpu.POLL, batch_budget - elapsed))
                    attempt['gpu_batch_wait_budget'] = wait
                lease_ctx = gpu.inference_owner(attempt['url'], HOOK_JUDGE, wait=wait, priority=True, resource=eff_lane, pool=eff_pool, model=model)
            reservation = api_billing._zero_cost_reservation(dict(model=model, input=body['messages']), refusal=BudgetRefusal) if route else nullcontext()
            adm_pool = adm.get('pool', 'default') if isinstance(adm, dict) else 'default'
            fg_pool = adm_pool if adm_pool != 'default' else None
            with gpu.foreground_intent(HOOK_JUDGE, pool=fg_pool, ttl_seconds=max(30.0, float(timeout) + 15.0)), lease_ctx, reservation:
                left = timeout - (time.perf_counter() - start)
                if left < 0.5:
                    raise TimeoutError('no time left for the judge')
                attempt['sent'] = True
                if route:
                    import asyncio
                    import httpx

                    async def local_reply():
                        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=left) as client:
                            response = await client.post(attempt['url'], content=wire, headers={'Content-Type': 'application/json', 'Authorization': f'Bearer {key}'})
                            response.raise_for_status()
                            return response.content
                    raw_reply = asyncio.run(asyncio.wait_for(local_reply(), left))
                else:
                    with urllib.request.urlopen(request, timeout=left) as response:
                        raw_reply = response.read()
        elif decisions:
            import asyncio
            left = timeout - (time.perf_counter() - start)
            if left < 0.25:
                raise TimeoutError('no time left for the judge')
            response = asyncio.run(api_decisions_reply(base_url, key, wire, left, attempt, provider=provider))
            raw_reply = response.content
        else:
            import asyncio
            left = timeout - (time.perf_counter() - start)
            if left < 0.5:
                raise TimeoutError('no time left for the judge')
            response = asyncio.run(api_selector_reply(base_url, key, wire, left, attempt, provider=provider, token_limit=token_limit))
            raw_reply = response.content
        raw_reply_bytes = raw_reply
        attempt['response'] = raw_reply.decode('utf-8', errors='replace')
        if not (local or seat):
            response.raise_for_status()
        answered = json.loads(raw_reply)
        decision_scores = None
        if decisions:
            answer, decision_scores = _parse_gemini_decisions(answered, labels, threshold=decisions_threshold)
            reply = json.dumps(answer, ensure_ascii=False)
        else:
            reply = answered['output'][-1]['content'][-1]['text'] if seat else answered['choices'][0]['message']['content']
        attempt['service_tier'] = 'local' if local else provider if seat else 'gemini-decisions' if decisions else answered.get('service_tier') or body.get('service_tier')
        attempt['usage'] = _token_usage(answered.get('usage'))
        served_model = model_receipts.served_model_from_response(answered)
        attempt['served_model'] = served_model
        if route:
            expected_model = route.get('served_model') or model
            model_mismatch = served_model != expected_model if route.get('served_model') else bool(served_model and served_model != expected_model)
        else:
            model_mismatch = model_receipts.check_served_model(model, served_model, local=local, stage='hook_selector')
        exposure['selector']['model_reported'] = served_model
        exposure['selector']['served_model'] = served_model
        exposure['selector']['model_mismatch'] = model_mismatch
        attempt['model_mismatch'] = model_mismatch
        if not decisions:
            answer = json.loads(reply)
        tiers, by_record = ({}, {})
        if route:
            answer = _validate_route_selection(answer, labels, two_question=two_question, decisions=decisions)
            if model_mismatch and (not qualification_probe):
                raise ValueError('Qualified judge served-model identity changed')
        if two_question or decisions:
            passed, tiers = complementary_selection(answer, labels)
            by_record = {labels[p]['record']: name for name in ('similar', 'direct') for p in tiers[name] if p in labels}
        else:
            passed = [str(x) for x in answer['pass']]
        kept = [labels[p] for p in passed if p in labels]
        outcome_event = 'settled'
    except Exception as exc:
        if getattr(exc, 'wary_usage', None):
            attempt['usage'] = _token_usage(exc.wary_usage)
        if isinstance(exc, urllib.error.HTTPError):
            attempt['http_status'] = exc.code
            try:
                raw_reply = exc.read()
                raw_reply_bytes = raw_reply
                attempt['response'] = raw_reply.decode('utf-8', errors='replace')
            except Exception as body_error:
                attempt['response_error'] = type(body_error).__name__
        attempt.update(error=type(exc).__name__ if route and content_mode == 'metadata_only' else f'{type(exc).__name__}: {exc}', seconds=time.perf_counter() - start)
        exc.wary_judge_attempt = attempt
        raise
    finally:
        record_outcome_safe()
    return dict(kept=kept, tier=by_record, call=dict(model=body['model'], url=attempt['url'], provider=provider, usage=attempt.get('usage'), service_tier=attempt.get('service_tier'), system=system, user=user, reply=reply, **tiers, **exposure, **{'decision_scores': decision_scores} if decision_scores is not None else {}, **{k: v for k, v in attempt.items() if k.startswith(('receipt_', 'served_model', 'model_mismatch'))}, invented=[p for p in passed if p not in labels], seconds=time.perf_counter() - start))


def _parse_stamp(value: str | None) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    try:
        dt = (datetime.strptime(raw, '%Y%m%dT%H%M%S%f%z')
              if re.fullmatch(r'\d{8}T\d{12}Z', raw) else datetime.fromisoformat(raw.replace('Z', '+00:00')))
    except ValueError:
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo is not None else None


def same_uncompacted_session(c: dict, session_id: str | None, compacted_since: str | None, *,
                             visible_since: str | None = None, recall_requested: bool = False) -> bool:
    """True for a source from this native chat that the host still has in its working context."""
    provider, _, ref = str(c.get('source_ref') or '').partition(':')
    if not session_id or provider not in ('claude-code', 'antigravity', 'codex'):
        return False
    if provider == 'codex':
        name = ref.replace('\\', '/').rsplit('/', 1)[-1]
        if name.endswith('.jsonl'):
            stem = name[:-6]
            # Forked Codex rollout files have parentID_childID; only the final ID owns this transcript.
            ref = re.sub(r'^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-', '', stem).rsplit('_', 1)[-1]
    if ref.casefold() != session_id.casefold():
        return False
    compacted_dt = _parse_stamp(compacted_since)
    visible_dt = _parse_stamp(visible_since) if recall_requested else None
    boundary = (max(compacted_dt, visible_dt) if compacted_dt and visible_dt
                else visible_dt or compacted_dt)
    if boundary is None:
        return True
    valid_dt = _parse_stamp(c.get('valid_at'))
    if valid_dt is None:
        return False  # unknown source time cannot prove the host already has this evidence
    return valid_dt >= boundary


def ambient_pool(found, subject_found, shown, session_id, compacted_since, limit, offered, *,
                 visible_since: str = '', recall_requested: bool = False,
                 context_tokens: frozenset[str] = frozenset(),
                 before: str | None = None, history: bool = False):
    """Apply ambient eligibility once across routes, before allocating slots. Keep per-query scores for fallback."""
    ranked_subject_search = _override('RANKED_SUBJECT_SEARCH', RANKED_SUBJECT_SEARCH)
    broad_floor = _override('JUDGE_BROAD_FLOOR', JUDGE_BROAD_FLOOR)
    dropped, discoveries = {}, {}
    for c in subject_found:
        via = c.get('subject_discovery') or {}
        if (via.get('route') == 'literal' or (ranked_subject_search and via.get('route') == 'ranked')) and not any(
                v.get('record') in shown for v in assertion_leaves(c)):
            routes = discoveries.setdefault(c['record'], [])
            if via not in routes:
                routes.append(via)

    def omit(c, reason, **details):
        dropped.setdefault(c['record'], dict(record=c['record'], kind=c.get('kind'), score=c.get('rerank_score'),
                                              reason=reason, **details))

    def eligible(c, *, from_broad: bool = False):
        routes = discoveries.get(c['record'], [])
        literal = any(via.get('route') == 'literal' and not via.get('via_link') for via in routes)
        if (from_broad and not recall_requested and not routes
                and c.get('rerank_score') is not None and c['rerank_score'] < broad_floor):
            omit(c, 'below ambient noise floor')
            return None
        leaves = assertion_leaves(c)
        keep = []
        for leaf in leaves:
            kind = leaf.get('kind')
            if same_uncompacted_session(leaf, session_id, compacted_since,
                                        visible_since=visible_since, recall_requested=recall_requested):
                omit(leaf, 'current uncompacted session')
            elif not history and supersession.is_actively_superseded(leaf.get('relations'), before=before):
                omit(leaf, 'superseded or suspended record')
            elif leaf.get('contract') != owner.contract('observation') and (
                    kind in AMBIENT_EXCLUDED_KINDS or (kind in LITERAL_ONLY_KINDS and not literal)):
                omit(leaf, 'non-governing kind')
            elif is_one_off_task_record(leaf) and not recall_requested:
                omit(leaf, 'one-off task record')
            elif (not recall_requested and not literal and leaf.get('contract') != owner.contract('observation')
                  and is_unrelated_project_local(leaf, context_tokens)):
                omit(leaf, 'unrelated project-local record')
            else:
                keep.append(leaf)
        if not keep:
            return None
        if before:
            pruned_keep = []
            changed = False
            for leaf in keep:
                raw_rels = leaf.get('relations')
                if raw_rels:
                    as_of = supersession.relations_as_of(raw_rels, before=before)
                    if len(as_of) != len(raw_rels):
                        leaf = dict(leaf, relations=as_of)
                        changed = True
                pruned_keep.append(leaf)
            keep = pruned_keep
        else:
            changed = False
        if len(keep) != len(leaves):
            # Retain independently eligible sources of a reviewed assertion even if its original display leaf was filtered.
            ids = {v['record'] for v in keep}
            group = c['assertion']
            families = [dict(f, revisions=[v for v in f['revisions'] if v['record'] in ids]) for f in group.get('families', [])]
            c = dict(keep[0], assertion=dict(group, families=[f for f in families if f['revisions']], siblings=keep[1:]))
        elif changed:
            if isinstance(c.get('assertion'), dict):
                c = dict(keep[0], assertion=dict(c['assertion'], siblings=keep[1:]))
            else:
                c = keep[0]
        if routes:
            c = dict(c, subject_discovery=routes[0], subject_discoveries=routes)
        return c

    def score_key(c):
        score = c.get('rerank_score')
        return (score is None, -score if score is not None else 0)

    best, positions = {}, {}
    for search in found['searches']:
        rows = []
        for rank, original in enumerate(search['claims']):
            c = eligible(original, from_broad=True)
            if c is None:
                continue
            rows.append(c)
            key = c['record']
            positions[key] = min(rank, positions.get(key, rank))
            if key not in best or score_key(c) < score_key(best[key]):
                best[key] = c
        search['claims'] = rows
    found['recent'] = [c for r in found['recent'] if (c := eligible(r)) is not None]
    for c in found['recent']:
        best.setdefault(c['record'], c)
    broad = sorted(best.values(), key=lambda c: (*score_key(c), positions.get(c['record'], limit)))
    subject = {}
    for original in subject_found:
        if original['record'] not in discoveries:
            continue
        c = eligible(original)
        if c is not None and c['record'] not in best:
            routes = c.get('subject_discoveries') or [c.get('subject_discovery') or {}]
            if (not recall_requested and context_tokens
                    and all(via.get('common_noun') for via in routes)):
                matched_names = {str(via.get('name') or '').casefold() for via in routes}
                stmt = str(c.get('statement') or '')
                if c.get('kind') == 'NODE PROPERTY':
                    stmt = _NODE_PROPERTY_SCAFFOLD.sub(' ', stmt)
                cand_tokens = (_content_tokens(stmt)
                               | _project_distinctive_tokens(c.get('project_names'))) - matched_names
                if not (cand_tokens & (context_tokens - matched_names)):
                    omit(c, 'common-noun subject without context overlap')
                    continue
            subject.setdefault(c['record'], c)

    def governance(c):
        kind = c.get('kind')
        return {'DECISION': 0, 'CORRECTION': 1, 'REQUIREMENT': 2, 'PRINCIPLE': 3}.get(
            kind, 4 if kind in CONTEXT_KINDS else 5)

    def evidence_quotes(c):
        return [text.casefold() for e in c.get('evidence') or []
                if (text := (e.get('quote') or e.get('sentence') or '').strip())]

    def quotes_overlap(a, b):
        qa, qb = evidence_quotes(a), evidence_quotes(b)
        if not qa or not qb:
            return False
        for xa in qa:
            ta = set(re.findall(r'\w+', xa))
            for xb in qb:
                if xa == xb or xa in xb or xb in xa:
                    return True
                tb = set(re.findall(r'\w+', xb))
                if ta and tb and len(ta & tb) / min(len(ta), len(tb)) >= 0.5:
                    return True
        return False

    messages, duplicates = {}, set()
    for c in [*broad, *subject.values()]:
        evidence = c.get('evidence') or []
        if not evidence or not c.get('source_ref') or c.get('assertion') or c.get('contract') == owner.contract('observation'):
            continue
        native = evidence[0].get('native_id')
        if not native:
            continue
        key = (c['source_ref'], native)
        messages.setdefault(key, []).append(c)
    for group in messages.values():
        if len(group) < 2:
            continue
        kept_reps = []
        for c in sorted(group, key=lambda item: (governance(item), score_key(item))):
            rep = next((r for r in kept_reps if quotes_overlap(r, c)), None)
            if rep is not None:
                duplicates.add(c['record'])
                omit(c, 'same source message', representative=rep['record'])
            else:
                kept_reps.append(c)
    by_statement = {}
    for c in [*broad, *subject.values()]:
        if c['record'] in duplicates or c.get('assertion') or c.get('contract') == owner.contract('observation'):
            continue
        norm = ' '.join(re.findall(r'[a-z0-9]+', str(c.get('statement') or '').casefold()))
        if len(norm) >= 12:
            # The same words can be a proposal in one exchange and a decision in another.
            key = (norm, c.get('kind'), c.get('stance'), c.get('actor_role'), c.get('actor'))
            by_statement.setdefault(key, []).append(c)
    for group in by_statement.values():
        if len(group) < 2:
            continue
        ordered = sorted(group, key=lambda item: (governance(item), score_key(item)))
        rep = ordered[0]
        for dup in ordered[1:]:
            duplicates.add(dup['record'])
            omit(dup, 'duplicate statement', representative=rep['record'])
    def _is_literal_only(c: dict) -> bool:
        leaves = assertion_leaves(c)
        return bool(leaves) and all(
            leaf.get('kind') in LITERAL_ONLY_KINDS
            and leaf.get('contract') != owner.contract('observation')
            for leaf in leaves
        )

    def _subject_kind_tier(c: dict) -> int:
        kind = c.get('kind')
        if kind in DIRECT_KINDS:
            return 0
        if kind in CONTEXT_KINDS:
            return 1
        if _is_literal_only(c):
            return 3
        return 2

    def _subject_is_direct(c: dict) -> bool:
        ppr_hop = c.get('_ppr_hop')
        if isinstance(ppr_hop, int) and not isinstance(ppr_hop, bool):
            return ppr_hop == 0
        routes = c.get('subject_discoveries') or ([c['subject_discovery']] if c.get('subject_discovery') else [])
        return any(
            isinstance(via, dict) and via.get('route') == 'literal' and not via.get('via_link')
            for via in routes
        )

    owner_tokens = _content_tokens(owner.owner_name())
    distinctive_ctx = (
        (_domain_tokens(' '.join(sorted(context_tokens))) - _GENERIC_PROJECT_WORDS - owner_tokens)
        if context_tokens else set()
    )

    def _subject_context_overlap(c: dict) -> int:
        if not distinctive_ctx or c.get('rerank_score') is not None:
            return 0
        stmt = str(c.get('statement') or '')
        if c.get('kind') == 'NODE PROPERTY':
            stmt = _NODE_PROPERTY_SCAFFOLD.sub(' ', stmt)
        cand_tokens = _domain_tokens(stmt) - _GENERIC_PROJECT_WORDS - owner_tokens
        return len(cand_tokens & distinctive_ctx)

    def _subject_node_key(c: dict) -> str:
        tgt = c.get('target_node_uuid')
        if isinstance(tgt, str) and tgt:
            return tgt
        via = c.get('subject_discovery')
        if isinstance(via, dict) and isinstance(via.get('uuid'), str) and via['uuid']:
            return via['uuid']
        routes = c.get('subject_discoveries')
        if isinstance(routes, list):
            for route in routes:
                if isinstance(route, dict) and isinstance(route.get('uuid'), str) and route['uuid']:
                    return route['uuid']
        return str(c.get('record') or '')

    def _diversify_by_subject_node(items: list[dict]) -> list[dict]:
        """Interleave distinct subject nodes round-robin within each unscored (kind, direct) tier."""
        if len(items) <= 1:
            return items
        out: list[dict] = []
        grouped: dict[tuple[int, bool, int], list[dict]] = {}
        group_order: list[tuple[int, bool, int]] = []
        for item in items:
            is_unscored = item.get('rerank_score') is None
            gkey = (
                _subject_kind_tier(item),
                is_unscored,
                (0 if _subject_is_direct(item) else 1) if is_unscored else 0,
            )
            if gkey not in grouped:
                grouped[gkey] = []
                group_order.append(gkey)
            grouped[gkey].append(item)
        for gkey in group_order:
            if not gkey[1]:  # scored claims keep exact MiniLM rerank_score order
                out.extend(grouped[gkey])
                continue
            by_node: dict[str, list[dict]] = {}
            node_order: list[str] = []
            for item in grouped[gkey]:
                nkey = _subject_node_key(item)
                if nkey not in by_node:
                    by_node[nkey] = []
                    node_order.append(nkey)
                by_node[nkey].append(item)
            if len(node_order) <= 1:
                out.extend(grouped[gkey])
                continue
            offsets = {nk: 0 for nk in node_order}
            while True:
                progressed = False
                for nk in node_order:
                    idx_n = offsets[nk]
                    nlist = by_node[nk]
                    if idx_n < len(nlist):
                        out.append(nlist[idx_n])
                        offsets[nk] = idx_n + 1
                        progressed = True
                if not progressed:
                    break
        return out

    broad = [c for c in broad if c['record'] not in duplicates]
    subject_only = _diversify_by_subject_node(sorted(
        (c for r, c in subject.items() if r not in duplicates),
        key=lambda c: (
            _subject_kind_tier(c),
            score_key(c),
            0 if _subject_is_direct(c) else 1,
            -_subject_context_overlap(c),
        ),
    ))
    broad_primary = [c for c in broad if not _is_literal_only(c)]
    broad_literal = [c for c in broad if _is_literal_only(c)]
    subject_primary = [c for c in subject_only if not _is_literal_only(c)]
    subject_literal = [c for c in subject_only if _is_literal_only(c)]
    if len(offered) > limit:
        prioritized = sorted(offered, key=lambda c: 'source_window' not in c)
        for extra in prioritized[limit:]:
            omit(extra, 'candidate limit')
        offered = prioritized[:limit]
    def allocate(slots):
        if slots <= 0:
            return []
        subject_budget = min(SUBJECT_POOL_CAP, slots)
        reserved_subject = subject_primary[:subject_budget]
        chosen_broad = broad_primary[:slots - len(reserved_subject)]
        remaining = slots - len(chosen_broad) - len(reserved_subject)
        extra_broad_literal = broad_literal[:remaining] if remaining > 0 else []
        remaining -= len(extra_broad_literal)
        extra_subject_budget = subject_budget - len(reserved_subject)
        extra_subject_literal = (
            subject_literal[:min(extra_subject_budget, remaining)]
            if remaining > 0 and extra_subject_budget > 0
            else []
        )
        return chosen_broad + reserved_subject + extra_broad_literal + extra_subject_literal

    selected = allocate(limit - len(offered))
    ids = {c['record'] for c in selected}
    # Both fallback scorers read found['searches'] directly. No rejected record may re-enter by that route.
    for search in found['searches']:
        search['claims'] = [c for c in search['claims'] if c['record'] in ids]
    found['recent'] = [c for c in found['recent'] if c['record'] in ids]
    without_attachments = allocate(limit)
    info = dict(broad=len(broad), subject=len(subject_only), combined=len(broad)+len(subject_only), limit=limit,
                omitted=[c['record'] for c in [*broad,*subject_only] if c['record'] not in ids],
                displaced_by_passages=[c['record'] for c in without_attachments if c['record'] not in ids],
                broad_selected=sum(c['record'] in best for c in selected),
                subject_only_selected=sum(c['record'] not in best for c in selected))
    return selected + offered, list(dropped.values()), info


def unshown(found: dict, shown: frozenset) -> list[dict]:
    """Drop records the session already holds from every search and the recency feed; return what was dropped."""
    dropped = {}
    for claims in [s['claims'] for s in found['searches']] + [found['recent']]:
        for c in claims:
            held = [leaf.get('record') for leaf in assertion_leaves(c) if leaf.get('record') in shown]
            if held:
                dropped.setdefault(c['record'], dict(record=c['record'], score=c.get('rerank_score'),
                                                     reason='already shown' if c['record'] in held
                                                     else 'already shown (another leaf of its assertion)',
                                                     **(dict(held=held) if c.get('assertion') else {})))
        claims[:] = [c for c in claims if not any(leaf.get('record') in shown for leaf in assertion_leaves(c))]
    return list(dropped.values())


def assistant_only_reactions(verdict: dict, searches: list[dict]) -> bool:
    """Check whether only the assistant-expanded search retrieved a packet of one-off reactions.

    The caller supplies the ordinary task_queries pair: owner history first, assistant history second.
    Preserve explicit subject matches, reviewed links, and grouped readings on either route.
    """
    selections = verdict['kept']
    if not selections or len(searches) != 2:
        return False
    for claim in selections:
        if (verdict.get('tier', {}).get(claim['record']) != 'similar' or claim.get('kind') != 'REACTION'
                or claim.get('subject_discovery') or claim.get('assertion') or claim.get('relations')):
            return False
    owner_hits, assistant_hits = ({leaf['record'] for claim in search['claims'] for leaf in assertion_leaves(claim)}
                                  for search in searches)
    return {claim['record'] for claim in selections} <= assistant_hits - owner_hits
