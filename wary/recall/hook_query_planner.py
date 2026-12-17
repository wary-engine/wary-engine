"""Intelligent multi-intent hook query planner with deterministic multi-clause fallback."""
from __future__ import annotations

import json
import os
import re
import socket
import time
import urllib.request
from urllib.parse import urlsplit

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)

from wary.extract import gpu
from wary.intake import owner
from wary.recall import hook_queries as _queries
from wary.recall import hook_select as _selector

HOOK_QUERY_PLANNER = 'hook-query-planner'
MAX_PLANNED_QUERIES = 5
MAX_PLANNED_QUERY_CHARS = 200
PLANNER_CONTEXT_CHARS = 2400
PLANNER_DEFAULT_TIMEOUT = 12.0

PLANNER_SYSTEM = (
    'You plan memory search queries for a retrieval hook. '
    'Given the user turn and recent conversation, return strictly JSON: {"queries": ["..."]}.\n'
    'Rules:\n'
    '- Emit 1 to 5 focused, self-contained queries (each under 200 characters).\n'
    '- Never mash multiple unrelated topics, named tools, threads, or examples into one blob query; '
    'emit a separate query for each distinct item.\n'
    '- When a turn combines a specific project or subject with a cross-cutting craft, style, workflow, '
    'or preference domain (such as writing prose, essays, or emails for a project; or reviewing '
    'architecture, security, or hardware decisions), emit at least one query for the project/subject '
    'AND at least one separate query for the owner\'s cross-cutting style, voice, craft, or preference '
    'rules so dense project records do not crowd them out.\n'
    '- Keep simple single-topic turns to 1 or 2 tight queries.\n'
    '- Use concrete nouns and phrases from the turn and conversation; do not invent facts or answer the user.'
)

_LEADING_CLAUSE_FILLER = re.compile(
    r'^(?:(?:and|or|also|plus|then|so|but|well|okay|ok|right|hey)\b[\s,:-]*|'
    r'(?:look\s+up|check|find|search(?:\s+for)?|pull\s+up|read|review|grab|show\s+me)\b[\s,:-]*|'
    r'(?:any\s+of(?:\s+the)?|all\s+of(?:\s+the)?|who\s+knows\s+how\s+many)\b[\s,:-]*)+',
    re.IGNORECASE,
)
_TRAILING_CLAUSE_FILLER = re.compile(
    r'(?:[\s,.:;-]+(?:etc|and\s+more|and\s+stuff|or\s+whatever|i(?:\'|’)m\s+sure\s+there(?:\'|’)s\s+more))+$',
    re.IGNORECASE,
)
_SENTENCE_SPLIT = re.compile(r'(?:[.!?\n]+|\s+;\s+|;\s+)')
_LIST_SPLIT = re.compile(r'(?:\s*,\s+|\s+(?:and|or)\s+)', re.IGNORECASE)
_META_ONLY_CLAUSE = re.compile(
    r'^(?:i(?:\'|’)m\s+sure\s+there(?:\'|’)s\s+more|i(?:\'|’)m\s+solving\s+it\s+with\s+this\s+use\s+case|'
    r'it(?:\'|’)s\s+off|that(?:\'|’)s\s+it|never\s+mind|let(?:\'|’)s\s+go)$',
    re.IGNORECASE,
)


def _clean_clause(raw: str) -> str:
    cleaned = re.sub(r'\s+', ' ', (raw or '').strip(' \t\r\n"\'()[]-:,;'))
    if not cleaned:
        return ''
    # Repeatedly strip leading conversational lead-ins (e.g. "And look up", "any of the who knows how many").
    for _ in range(3):
        nxt = _LEADING_CLAUSE_FILLER.sub('', cleaned).strip(' \t"\'()[]-:,;')
        if nxt == cleaned:
            break
        cleaned = nxt
    cleaned = _TRAILING_CLAUSE_FILLER.sub('', cleaned).strip(' \t"\'()[]-:,;')
    if _META_ONLY_CLAUSE.fullmatch(cleaned):
        return ''
    return cleaned


def _clip_clause(text: str, limit: int = MAX_PLANNED_QUERY_CHARS) -> str:
    text = re.sub(r'\s+', ' ', (text or '').strip())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    return cut[:cut.rfind(' ')] if ' ' in cut else cut


def decompose_multi_topic(prompt: str, max_queries: int = MAX_PLANNED_QUERIES) -> list[str]:
    """Deterministically split a multi-topic / list-shaped prompt into focused sub-queries.

    Returns [] for simple single-topic turns so standard query building remains unchanged.
    """
    base = _queries.search_text(_queries.own_words(prompt), strip_uris=True)
    if not base or len(base) < 35:
        return []
    # Respect annotation-formatted prompts already split by annotation_queries().
    if _queries.parser_sections(prompt) is not None:
        return []

    raw_parts: list[str] = []
    for sentence in _SENTENCE_SPLIT.split(base):
        sentence = sentence.strip()
        if not sentence:
            continue
        # Only subdivide sentences that actually enumerate multiple clauses/items.
        if len(sentence) >= 30 and _LIST_SPLIT.search(sentence):
            subparts = [p.strip() for p in _LIST_SPLIT.split(sentence) if p.strip()]
            substantive_subs = [
                c for p in subparts
                if (c := _clean_clause(p)) and len(c) >= 8 and len(_queries._content_tokens(c)) >= 2
            ]
            if len(substantive_subs) >= 2:
                raw_parts.extend(substantive_subs)
                continue
        cleaned = _clean_clause(sentence)
        if cleaned and len(cleaned) >= 8 and len(_queries._content_tokens(cleaned)) >= 2:
            raw_parts.append(cleaned)

    # Dedupe preserving order while dropping exact-substring redundant noise.
    deduped: list[str] = []
    seen_keys: set[str] = set()
    for part in raw_parts:
        clipped = _clip_clause(part)
        key = clipped.casefold()
        if not clipped or key in seen_keys:
            continue
        seen_keys.add(key)
        deduped.append(clipped)

    if len(deduped) < 2:
        return []
    return deduped[:max(1, int(max_queries))]


def _planner_mode(explicit_mode: str | None = None) -> str:
    raw = explicit_mode if explicit_mode is not None else owner.env('HOOK_QUERY_PLANNER')
    val = str(raw or 'auto').strip().lower()
    if val in ('0', 'false', 'off', 'no', 'disabled'):
        return 'off'
    if val in ('1', 'true', 'on', 'yes', 'force'):
        return 'on'
    return 'auto'


def _parse_planner_reply(text: str, max_queries: int) -> list[str]:
    raw = (text or '').strip()
    if not raw:
        return []
    if raw.startswith('```'):
        raw = re.sub(r'^```(?:json)?\s*|\s*```$', '', raw, flags=re.IGNORECASE | re.DOTALL).strip()
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError('Planner reply must be a JSON object')
    items = data.get('queries')
    if not isinstance(items, list):
        raise ValueError('Planner reply missing queries list')
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            continue
        q = _clip_clause(item)
        key = q.casefold()
        if len(q) >= 4 and key not in seen:
            seen.add(key)
            out.append(q)
        if len(out) >= max_queries:
            break
    return out


def _probe_loopback(url: str, timeout: float = 0.3) -> bool:
    parsed = urlsplit(url)
    host = parsed.hostname
    if not host:
        return False
    port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _post_planner(endpoint: str, key: str | None, body: dict, timeout: float) -> dict:
    wire = json.dumps(body, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(endpoint, data=wire, headers={'Content-Type': 'application/json'})
    if key:
        req.add_unredirected_header('Authorization', f'Bearer {key}')
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8'))


def plan_queries(
    prompt: str,
    conversation: str = '',
    *,
    timeout: float = PLANNER_DEFAULT_TIMEOUT,
    max_queries: int = MAX_PLANNED_QUERIES,
    mode: str | None = None,
    local_selector: bool = True,
    url: str | None = None,
    model: str | None = None,
) -> dict:
    """Plan 1..max_queries focused memory search queries using local LLM intelligence with fail-open fallback.

    Returns a transparent receipt dict:
      {'status': 'planned'|'decomposed'|'skipped'|'fallback',
       'queries': list[str], 'seconds': float, 'model': str|None,
       'fallback_used': bool, 'error': str|None}
    """
    start = time.perf_counter()
    eff_mode = _planner_mode(mode)
    cap = max(1, min(int(max_queries), 8))
    decomposed = decompose_multi_topic(prompt, max_queries=cap)

    # Skip live LLM when disabled, when selector is remote/paid in auto mode, or inside hermetic pytest auto runs.
    use_llm = (eff_mode == 'on') or (
        eff_mode == 'auto'
        and local_selector
        and not os.environ.get('PYTEST_CURRENT_TEST')
    )
    if not use_llm:
        status = 'decomposed' if decomposed else 'skipped'
        return {
            'status': status,
            'queries': decomposed,
            'seconds': round(time.perf_counter() - start, 3),
            'model': None,
            'fallback_used': bool(decomposed),
            'error': None,
        }

    resolved_model = model
    resolved_base = url
    key = None
    try:
        if not resolved_model:
            cand_model, cand_local, _ = _selector.resolve_selector_route()
            if cand_local:
                resolved_model = cand_model
        if not resolved_model:
            resolved_model = owner.role_model('selector', 'SELECTOR_MODEL', provider='local')
        if not resolved_base:
            resolved_base = owner.local_llm_api_base(resolved_model)
        key = owner.local_llm_api_key(resolved_model)
    except Exception as exc:
        return {
            'status': 'fallback' if decomposed else 'skipped',
            'queries': decomposed,
            'seconds': round(time.perf_counter() - start, 3),
            'model': resolved_model,
            'fallback_used': True,
            'error': f'{type(exc).__name__}: {exc}'[:240],
        }

    endpoint = resolved_base.rstrip('/') + '/chat/completions'
    if eff_mode == 'auto' and not _probe_loopback(endpoint):
        return {
            'status': 'fallback' if decomposed else 'skipped',
            'queries': decomposed,
            'seconds': round(time.perf_counter() - start, 3),
            'model': resolved_model,
            'fallback_used': True,
            'error': 'local planner endpoint unreachable',
        }

    clean_turn = _queries.search_text(_queries.own_words(prompt), strip_uris=True)
    if not clean_turn:
        return {
            'status': 'skipped',
            'queries': [],
            'seconds': round(time.perf_counter() - start, 3),
            'model': resolved_model,
            'fallback_used': False,
            'error': None,
        }

    conv_tail = (conversation or '')[-PLANNER_CONTEXT_CHARS:].strip()
    user_payload = (
        f'<RecentConversation>\n{conv_tail}\n</RecentConversation>\n\n'
        f'<CurrentUserTurn>\n{clean_turn[:1500]}\n</CurrentUserTurn>'
        if conv_tail else
        f'<CurrentUserTurn>\n{clean_turn[:1500]}\n</CurrentUserTurn>'
    )
    body = {
        'model': resolved_model,
        'temperature': 0,
        'max_tokens': 200,
        'response_format': {'type': 'json_object'},
        'messages': [
            {'role': 'system', 'content': PLANNER_SYSTEM},
            {'role': 'user', 'content': user_payload},
        ],
    }

    try:
        total_budget = max(0.5, float(timeout))
        planner_deadline = time.monotonic() + total_budget
        with gpu.foreground_intent(HOOK_QUERY_PLANNER, ttl_seconds=max(30.0, total_budget + 15.0)), \
                gpu.inference_owner(
                    endpoint, HOOK_QUERY_PLANNER,
                    wait=max(0.1, planner_deadline - time.monotonic()),
                    priority=True, model=resolved_model,
                ):
            http_left = planner_deadline - time.monotonic()
            if http_left < 0.25:
                raise TimeoutError('no time left for query planner after GPU wait')
            answered = _post_planner(endpoint, key, body, timeout=http_left)
        content = answered['choices'][0]['message']['content']
        planned = _parse_planner_reply(content, cap)
        if not planned:
            raise ValueError('Planner returned empty queries list')
        return {
            'status': 'planned',
            'queries': planned,
            'seconds': round(time.perf_counter() - start, 3),
            'model': resolved_model,
            'fallback_used': False,
            'error': None,
        }
    except Exception as exc:
        return {
            'status': 'fallback' if decomposed else 'skipped',
            'queries': decomposed,
            'seconds': round(time.perf_counter() - start, 3),
            'model': resolved_model,
            'fallback_used': True,
            'error': f'{type(exc).__name__}: {exc}'[:240],
        }
