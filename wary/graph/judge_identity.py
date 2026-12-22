"""Same-claim judgment for logical record identity (`identity.py`).

When a re-extracted record shares a cited message with a claim already known for its source but differs in
wording or stance, a model decides: same, supersedes, different or unsure. Each run is one directory with every
request and response, sealed into append-only local JSONL receipts (`model_receipts.py`).

    python -I -m wary.graph.judge_identity PAIRS.jsonl --model local|cloud|MODEL --out NAME
    python -I -m wary.graph.judge_identity PAIRS.jsonl --model cloud --out NAME --log-stopped WHY

A run that stops (the budget or call cap, an interrupt) still writes results.jsonl for the pairs it judged and seals
a FAILED receipt with the reason, then exits non-zero as before. --log-stopped seals a run that stopped without
that from its saved calls, with no model call.
Resume reuses exact request-verified saved calls without rebilling or overwriting them. Ingest supplies one
identity worker per concurrent source; standalone cloud runs keep an eight-worker default.

Local judge: owner.local_llm_url() (one request at a time). Cloud judge: charged to LEDGER
(WARY_LEDGER or data/state/identity-judgments/budget.jsonl).
"""
import argparse
from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.extract import api_billing
from wary.extract import model_receipts
from wary.graph import identity
from wary.graph.identity import (
    CAPSULE_FIELDS,
    CAPSULE_MATERIAL_FIELDS,
    COMPLETE_CONVERSATION_CONTEXT,
    CONTEXT_MODES,
    LEGACY_CONTEXT,
    _HEX64_RE,
    canonical_json,
    canonical_sha256,
    pair_core,
    pair_identity_sha256_from_pair as pair_identity_sha256,
    validate_context_mode,
)
from wary.intake import owner

ROOT = owner.ROOT
RUNS = Path(owner.env('IDENTITY_RUNS') or (ROOT / 'data/state/identity-judgments'))
LEDGER = RUNS / 'budget.jsonl'
BUDGET = 20.0
# A batch runner (`ingest.py`) charges its own ledger and cap.
if owner.env('LEDGER'):
    LEDGER = Path(owner.env('LEDGER'))
    budget_raw = owner.env('BUDGET_DOLLARS')
    if budget_raw is None:
        raise KeyError('WARY_BUDGET_DOLLARS')
    BUDGET = float(budget_raw)
RATES = api_billing.RATES  # per million tokens; api_billing.cost(usage, tier) is the formula
PROMPT_VERSION = owner.contract('same-claim-2')
EXPERIMENT = 'wary-record-identity'
DEFAULT_LOCAL_BATCH_SIZE = 10
DEFAULT_CLOUD_BATCH_SIZE = 1
BATCH_MAX_PROMPT_CHARS = 32_000
BATCH_LOCAL_MIN_MAX_TOKENS = 8192


class PreflightNotSent(RuntimeError):
    """Verified before-send refusal from local contextual preflight before any provider post."""

    def __init__(self, body: dict, cause: BaseException):
        self.body = body
        self.cause = cause
        super().__init__(f'{type(cause).__name__}: {cause}')


def _iso_at(value: object) -> str:
    if hasattr(value, 'isoformat'):
        return value.isoformat()
    if isinstance(value, str) and value.strip():
        return value
    raise ValueError(f'Complete-conversation message requires a timestamp string or datetime, got {value!r}')


def build_source_context(
    ref: str,
    *,
    native_session_id: str,
    source_sha256: str,
    dialogue_sha256: str,
    messages: list[dict],
) -> dict:
    """Construct the canonical complete-conversation context object for one verified source."""
    if not isinstance(ref, str) or not ref.strip():
        raise ValueError('source_context requires a non-empty source_ref')
    if not isinstance(native_session_id, str) or not native_session_id.strip():
        raise ValueError('source_context requires a non-empty native_session_id')
    if not isinstance(source_sha256, str) or not _HEX64_RE.fullmatch(source_sha256):
        raise ValueError('source_context requires a 64-hex source_sha256')
    if not isinstance(dialogue_sha256, str) or not _HEX64_RE.fullmatch(dialogue_sha256):
        raise ValueError('source_context requires a 64-hex dialogue_sha256')
    if not isinstance(messages, list) or not messages:
        raise ValueError('Complete-conversation context requires a non-empty full message list')
    formatted = []
    seen_ids: set[str] = set()
    for expected_ordinal, msg in enumerate(messages, 1):
        if not isinstance(msg, dict):
            raise ValueError('Complete-conversation message must be an object')
        ordinal = msg.get('source_ordinal', msg.get('n'))
        if type(ordinal) is not int or ordinal != expected_ordinal:
            raise ValueError(
                f'Complete-conversation context requires contiguous ordinals starting at 1; '
                f'expected {expected_ordinal}, got {ordinal!r}'
            )
        native_id = msg.get('native_message_id', msg.get('id'))
        if not isinstance(native_id, str) or not native_id.strip():
            raise ValueError(f'Complete-conversation message {ordinal} lacks native_message_id')
        if native_id in seen_ids:
            raise ValueError(f'Duplicate native_message_id in complete-conversation context: {native_id!r}')
        seen_ids.add(native_id)
        role = msg.get('role')
        speaker = msg.get('speaker')
        text_val = msg.get('text')
        if not isinstance(role, str) or not role.strip():
            raise ValueError(f'Complete-conversation message {ordinal} lacks role')
        if not isinstance(speaker, str) or not speaker.strip():
            raise ValueError(f'Complete-conversation message {ordinal} lacks speaker')
        if not isinstance(text_val, str):
            raise ValueError(f'Complete-conversation message {ordinal} text must be str')
        at_iso = _iso_at(msg.get('at'))
        body_sha = hashlib.sha256(text_val.encode('utf-8')).hexdigest()
        if 'body_sha256' in msg and msg['body_sha256'] != body_sha:
            raise ValueError(f'Complete-conversation message {ordinal} body_sha256 mismatch')
        formatted.append({
            'source_ordinal': ordinal,
            'native_message_id': native_id,
            'role': role,
            'speaker': speaker,
            'at': at_iso,
            'body_sha256': body_sha,
            'text': text_val,
        })
    return {
        'source_ref': ref,
        'native_session_id': native_session_id,
        'source_sha256': source_sha256,
        'dialogue_sha256': dialogue_sha256,
        'dialogue_coverage': [m['source_ordinal'] for m in formatted],
        'messages': formatted,
    }


def validate_source_context(
    source_context: object,
    *,
    expected_ref: str | None = None,
    expected_source_sha256: str | None = None,
) -> dict[str, dict]:
    """Validate a complete-conversation source_context and return native_message_id -> message."""
    if not isinstance(source_context, dict):
        raise ValueError('source_context must be a dict')
    required = {'source_ref', 'native_session_id', 'source_sha256', 'dialogue_sha256', 'dialogue_coverage', 'messages'}
    if set(source_context) != required:
        raise ValueError('source_context has unexpected or missing fields')
    if expected_ref is not None and source_context['source_ref'] != expected_ref:
        raise ValueError(f"source_context ref {source_context['source_ref']!r} disagrees with {expected_ref!r}")
    if expected_source_sha256 is not None and source_context['source_sha256'] != expected_source_sha256:
        raise ValueError('source_context source_sha256 disagrees with expected source bytes')
    rebuilt = build_source_context(
        source_context['source_ref'],
        native_session_id=source_context['native_session_id'],
        source_sha256=source_context['source_sha256'],
        dialogue_sha256=source_context['dialogue_sha256'],
        messages=source_context['messages'],
    )
    if source_context['dialogue_coverage'] != rebuilt['dialogue_coverage'] or source_context['messages'] != rebuilt['messages']:
        raise ValueError('source_context coverage or message bodies failed integrity verification')
    return {m['native_message_id']: m for m in rebuilt['messages']}


def source_context_sha256(source_context: dict) -> str:
    validate_source_context(source_context)
    return canonical_sha256(source_context)


def verify_pair_anchors(pair: dict, source_context: dict) -> dict[str, list[dict]]:
    """Verify both old_claim and new anchors exist in source_context with valid bounds."""
    by_id = validate_source_context(source_context, expected_ref=pair.get('ref'))
    resolved: dict[str, list[dict]] = {}
    for side, field in (('old', 'old_claim'), ('new', 'new')):
        claim = pair.get(field)
        if not isinstance(claim, dict):
            raise ValueError(f'Identity pair missing {field}')
        natives = claim.get('natives')
        if not isinstance(natives, list) or not natives:
            raise ValueError(f'Identity pair {field} lacks cited native message IDs')
        cited = []
        seen = set()
        for nid in natives:
            if not isinstance(nid, str) or nid not in by_id:
                raise ValueError(f'Identity pair {field} cites native message absent from complete conversation: {nid!r}')
            if nid not in seen:
                seen.add(nid)
                cited.append(by_id[nid])
        for anchor_name in ('primary', 'secondary'):
            anchor = claim.get(anchor_name)
            if anchor is None:
                if anchor_name == 'primary' and 'primary' in claim:
                    raise ValueError(f'Identity pair {field} primary anchor cannot be null')
                continue
            if not isinstance(anchor, dict):
                raise ValueError(f'Identity pair {field} {anchor_name} anchor must be an object')
            nid = anchor.get('native')
            off = anchor.get('offset')
            if not isinstance(nid, str) or nid not in by_id:
                raise ValueError(f'Identity pair {field} {anchor_name} native absent from complete conversation: {nid!r}')
            if type(off) is not int or off < -1 or off > len(by_id[nid]['text']):
                raise ValueError(f'Identity pair {field} {anchor_name} offset out of range: {off!r}')
        resolved[side] = cited
    return resolved


def build_capsule(
    pair: dict,
    request_body: dict,
    *,
    context_mode: str,
    source_ref: str,
    accepted_sha256: str,
    source_sha256: str | None,
    source_context: dict | None,
    route: str,
) -> dict:
    """Compute the non-recursive canonical UTF-8 capsule for one pair and its effective request."""
    mode = validate_context_mode(context_mode)
    if pair.get('ref') != source_ref:
        raise ValueError(f"Pair ref {pair.get('ref')!r} disagrees with capsule source_ref {source_ref!r}")
    if not isinstance(accepted_sha256, str) or not _HEX64_RE.fullmatch(accepted_sha256):
        raise ValueError('Capsule requires a 64-hex accepted_sha256')
    if not isinstance(route, str) or not route.strip():
        raise ValueError('Capsule requires a non-empty route')
    if not isinstance(request_body, dict) or '_judge_input' in request_body or 'judge_input' in request_body:
        raise ValueError('Effective request body must be a plain request object without embedded capsule metadata')
    if mode == LEGACY_CONTEXT:
        if source_context is not None:
            raise ValueError('Legacy capsule must not carry source_context')
        if source_sha256 is not None and (not isinstance(source_sha256, str) or not _HEX64_RE.fullmatch(source_sha256)):
            raise ValueError('Legacy capsule source_sha256 must be 64-hex or null')
        ctx_sha = None
    else:
        if source_context is None:
            raise ValueError('complete-conversation capsule requires source_context')
        if not isinstance(source_sha256, str) or not _HEX64_RE.fullmatch(source_sha256):
            raise ValueError('complete-conversation capsule requires a 64-hex source_sha256')
        validate_source_context(source_context, expected_ref=source_ref, expected_source_sha256=source_sha256)
        verify_pair_anchors(pair, source_context)
        ctx_sha = source_context_sha256(source_context)
    material = {
        'mode': mode,
        'source_ref': source_ref,
        'accepted_sha256': accepted_sha256,
        'source_sha256': source_sha256,
        'source_context_sha256': ctx_sha,
        'pair_identity_sha256': pair_identity_sha256(pair),
        'route': route,
        'effective_request_object_sha256': canonical_sha256(request_body),
    }
    return {**material, 'input_fingerprint': canonical_sha256(material)}


def validate_capsule(
    capsule: object,
    *,
    expected_mode: str | None = None,
    expected_ref: str | None = None,
) -> dict:
    try:
        validated = identity.validate_judge_input(capsule, row_ref=expected_ref)
    except identity.IdentityJudgmentConflict as exc:
        raise ValueError(str(exc)) from exc
    if expected_mode is not None and validated['mode'] != validate_context_mode(expected_mode):
        raise ValueError(f"Capsule mode {validated['mode']!r} disagrees with expected {expected_mode!r}")
    return validated


def _same_natives(pair: dict) -> bool:
    """True when old and new records cite the exact same non-empty set of native messages."""
    old_n = set((pair.get('old_claim') or {}).get('natives') or [])
    new_n = set((pair.get('new') or {}).get('natives') or [])
    return bool(old_n and new_n and old_n == new_n)


def _prompt(who: str | None = None, *, same_msg: bool = False) -> str:
    name = who or owner.owner_name()
    if same_msg:
        return f"""You keep the identity of memory records extracted from one of {name}'s conversations with an AI assistant.
Compare an EARLIER record and a NEW record extracted from the EXACT SAME message(s) in that conversation. Because both cite the exact same message(s), the new record cannot supersede an earlier turn — decide whether they are same, different, or unsure.

- same: both record the same point (the same decision, correction, principle, requirement, question or other claim), even if worded differently, quoted instead of paraphrased, cited more or less fully, given more or less context, or with its stance read differently from the same evidence (for example proposed versus stated).
- different: they record different points that happen to share a message: two decisions in one reply, a correction and praise of the same text, a broad rule and a specific instruction, or the same topic with a different claim about it.
- unsure: what is shown is not enough to tell.

A shared topic is not the same claim. A narrower or broader point is different unless one plainly restates the other. Merging two points {name} made separately loses one of them, so when in doubt between same and different, choose different."""
    return f"""You keep the identity of memory records extracted from one of {name}'s conversations with an AI assistant.
Compare an EARLIER record and a NEW record from that conversation and decide their relationship.

- same: both record the same point (the same decision, correction, principle, requirement, question or other claim), even if worded differently, quoted instead of paraphrased, cited more or less fully, given more or less context, or with its stance read differently from the same evidence (for example proposed versus stated).
- supersedes: the NEW record is a later development on the same matter that changes what the EARLIER one recorded: {name} answered what was open, reversed or replaced a decision, or a proposal was adopted or rejected after the earlier record was made. The earlier record stops being current. Restating, emphasizing, or applying the same point or principle in a later turn is same, NEVER supersedes — supersedes requires the earlier record to stop being true or current.
- different: they record different points in the conversation: two separate decisions, a correction and praise, a broad rule and a specific instruction, or the same topic with a different claim about it.
- unsure: what is shown is not enough to tell.

A shared topic is not the same claim. A narrower or broader point is different unless one plainly restates the other. Merging two points {name} made separately loses one of them, so when in doubt between same and different, choose different."""


PROMPT = _prompt()

SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['verdict', 'why'], 'properties': {
    'verdict': {'type': 'string', 'enum': ['same', 'supersedes', 'different', 'unsure']},
    'why': {'type': 'string'}}}

SAME_MESSAGE_SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['verdict', 'why'], 'properties': {
    'verdict': {'type': 'string', 'enum': ['same', 'different', 'unsure']},
    'why': {'type': 'string'}}}


def schema_for(pair: dict | None = None) -> dict:
    """Restrict verdict enum when both records cite the exact same native message(s)."""
    if pair is not None and _same_natives(pair):
        return SAME_MESSAGE_SCHEMA
    return SCHEMA


def _batch_prompt(who: str | None = None) -> str:
    """Batch version of wary-same-claim-2 rules preserving every single-pair constraint."""
    name = who or owner.owner_name()
    return f"""You keep the identity of memory records extracted from one of {name}'s conversations with an AI assistant.
Compare each numbered PAIR of an EARLIER record and a NEW record independently and decide their relationship.

- same: both record the same point (the same decision, correction, principle, requirement, question or other claim), even if worded differently, quoted instead of paraphrased, cited more or less fully, given more or less context, or with its stance read differently from the same evidence (for example proposed versus stated).
- supersedes: the NEW record is a later development on the same matter that changes what the EARLIER one recorded: {name} answered what was open, reversed or replaced a decision, or a proposal was adopted or rejected after the earlier record was made. The earlier record stops being current. Restating, emphasizing, or applying the same point or principle in a later turn is same, NEVER supersedes — supersedes requires the earlier record to stop being true or current. NEVER choose supersedes for a pair marked [SAME MESSAGE] (both records cite the exact same message(s), so the new record cannot supersede an earlier turn — choose same, different, or unsure).
- different: they record different points in the conversation: two separate decisions, a correction and praise, a broad rule and a specific instruction, or the same topic with a different claim about it.
- unsure: what is shown is not enough to tell.

A shared topic is not the same claim. A narrower or broader point is different unless one plainly restates the other. Merging two points {name} made separately loses one of them, so when in doubt between same and different, choose different.

Return JSON with a "judgments" array containing one object {{"i": <pair_index>, "verdict": ..., "why": ...}} for every PAIR shown below."""


def _batch_item_block(i: int, pair: dict) -> str:
    tag = ' [SAME MESSAGE — verdict must be same, different, or unsure; never supersedes]' if _same_natives(pair) else ''
    return f"PAIR {i}{tag}\nEARLIER RECORD\n{card(pair['old_claim'])}\nNEW RECORD\n{card(pair['new'])}"


def batch_schema(indexed_pairs: list[tuple[int, dict]] | None = None) -> dict:
    """Structured-JSON schema for a multi-pair legacy batch judgment."""
    all_same_msg = bool(indexed_pairs) and all(_same_natives(pair) for _, pair in indexed_pairs)
    verdict_enum = ['same', 'different', 'unsure'] if all_same_msg else ['same', 'supersedes', 'different', 'unsure']
    item = {
        'type': 'object',
        'additionalProperties': False,
        'required': ['i', 'verdict', 'why'],
        'properties': {
            'i': {'type': 'integer'},
            'verdict': {'type': 'string', 'enum': verdict_enum},
            'why': {'type': 'string'},
        },
    }
    return {
        'type': 'object',
        'additionalProperties': False,
        'required': ['judgments'],
        'properties': {
            'judgments': {'type': 'array', 'items': item},
        },
    }


def batch_parts(indexed_pairs: list[tuple[int, dict]], *, who: str | None = None) -> tuple[str, str]:
    """batch_text(indexed_pairs) as (fixed prompt, per-batch numbered pairs)."""
    if not indexed_pairs:
        raise ValueError('batch_parts requires at least one indexed pair')
    fixed = _batch_prompt(who=who)
    varying = '\n\n' + '\n\n'.join(_batch_item_block(i, pair) for i, pair in indexed_pairs)
    return fixed, varying


def batch_text(indexed_pairs: list[tuple[int, dict]], *, who: str | None = None) -> str:
    fixed, varying = batch_parts(indexed_pairs, who=who)
    return f'{fixed}{varying}'


def _is_batchable_pair(pair: object) -> bool:
    if not isinstance(pair, dict):
        return False
    old_claim = pair.get('old_claim')
    new_claim = pair.get('new')
    return (
        isinstance(old_claim, dict)
        and isinstance(new_claim, dict)
        and all(k in old_claim for k in ('kind', 'stance', 'statement'))
        and all(k in new_claim for k in ('kind', 'stance', 'statement'))
    )


def _local_batch_max_tokens(active_model: str, base_max_tokens: int, pair_count: int) -> int:
    """Scale local batch output budget while staying safely inside the configured local context window."""
    ctx_window = owner.local_context_size(api_billing.LOCAL_CONTEXT_WINDOW, model=active_model)
    desired = max(base_max_tokens, BATCH_LOCAL_MIN_MAX_TOKENS, min(16384, 512 * pair_count))
    if ctx_window < desired + 4096:
        return min(desired, max(512, ctx_window // 2))
    return desired


def _local_batch_prompt_char_cap(active_model: str, *, base_max_tokens: int | None = None, batch_size: int = DEFAULT_LOCAL_BATCH_SIZE) -> int:
    """Bound local batch prompt character budget to the configured local context window."""
    ctx_window = owner.local_context_size(api_billing.LOCAL_CONTEXT_WINDOW, model=active_model)
    if base_max_tokens is None:
        local_cfg = owner.provider_config(owner._local_provider_name(active_model))
        effort = owner.local_reasoning_effort(active_model) or None
        configured = local_cfg.get('identity_max_tokens')
        base_max_tokens = int(configured) if configured is not None else (8192 if effort else 2048)
    reserve = _local_batch_max_tokens(active_model, base_max_tokens, max(2, batch_size))
    # Conservative 1.6 chars/token + 512-token headroom guarantees estimate_chat_tokens(messages) + max_tokens <= ctx_window.
    prompt_tokens_budget = max(0, ctx_window - reserve - 512)
    return min(BATCH_MAX_PROMPT_CHARS, int(prompt_tokens_budget * 1.6))


def resolve_batch_size(
    model,
    *,
    batch_size: int | None = None,
    context_mode: str = LEGACY_CONTEXT,
    local: bool | None = None,
) -> int:
    """Resolve effective legacy batch size (complete-conversation and <=8K local contexts stay single-pair)."""
    mode = validate_context_mode(context_mode)
    if mode != LEGACY_CONTEXT:
        return 1
    is_loc = is_local(model) if local is None else bool(local)
    chosen: int
    if batch_size is not None:
        if type(batch_size) is not int or batch_size < 1:
            raise ValueError('batch_size must be a positive integer')
        chosen = batch_size
    else:
        raw_env = owner.env('IDENTITY_BATCH_SIZE')
        if raw_env is not None and str(raw_env).strip():
            try:
                parsed = int(str(raw_env).strip())
            except ValueError as exc:
                raise ValueError(f'WARY_IDENTITY_BATCH_SIZE must be a positive integer, got {raw_env!r}') from exc
            if parsed < 1:
                raise ValueError('WARY_IDENTITY_BATCH_SIZE must be positive')
            chosen = parsed
        else:
            chosen = DEFAULT_LOCAL_BATCH_SIZE if is_loc else DEFAULT_CLOUD_BATCH_SIZE
    if is_loc and chosen > 1:
        active_model = model_id(model)
        ctx_window = owner.local_context_size(api_billing.LOCAL_CONTEXT_WINDOW, model=active_model)
        if ctx_window <= BATCH_LOCAL_MIN_MAX_TOKENS:
            return 1
    return chosen


def group_pairs_for_batching(
    indexed_pairs: list[tuple[int, dict]],
    batch_size: int,
    *,
    max_prompt_chars: int = BATCH_MAX_PROMPT_CHARS,
    who: str | None = None,
) -> list[list[tuple[int, dict]]]:
    """Group unjudged pairs by (ref, key) into bounded chunks of up to batch_size and max_prompt_chars."""
    if type(batch_size) is not int or batch_size < 1:
        raise ValueError('batch_size must be a positive integer')
    if batch_size <= 1 or len(indexed_pairs) <= 1:
        return [[item] for item in indexed_pairs]
    batchable: list[tuple[int, dict]] = []
    singles: list[list[tuple[int, dict]]] = []
    for item in indexed_pairs:
        if _is_batchable_pair(item[1]):
            batchable.append(item)
        else:
            singles.append([item])
    if len(batchable) <= 1:
        return [[item] for item in batchable] + singles
    # Keep pairs sharing (ref, key) contiguous, and keep keys from the same ref adjacent.
    by_ref_key: dict[tuple[str, str], list[tuple[int, dict]]] = {}
    for item in batchable:
        _i, pair = item
        by_ref_key.setdefault((str(pair.get('ref') or ''), str(pair.get('key') or '')), []).append(item)
    by_ref: dict[str, list[tuple[int, dict]]] = {}
    for (ref_k, _key_k), items in by_ref_key.items():
        by_ref.setdefault(ref_k, []).extend(items)
    ordered = [item for items in by_ref.values() for item in items]

    base_chars = len(_batch_prompt(who=who))
    chunks: list[list[tuple[int, dict]]] = []
    current: list[tuple[int, dict]] = []
    current_chars = base_chars
    for i, pair in ordered:
        block_chars = len(_batch_item_block(i, pair)) + 2
        if current and (len(current) >= batch_size or current_chars + block_chars > max_prompt_chars):
            chunks.append(current)
            current = [(i, pair)]
            current_chars = base_chars + block_chars
        else:
            current.append((i, pair))
            current_chars += block_chars
    if current:
        chunks.append(current)
    chunks.extend(singles)
    return chunks


def card(c):
    return f"{c['kind']} (stance {c['stance']}): {c['statement']}"


def _cited_original_blocks(messages: list[dict]) -> str:
    blocks = []
    for msg in messages:
        header = json.dumps({
            'source_ordinal': msg['source_ordinal'],
            'native_message_id': msg['native_message_id'],
            'role': msg['role'],
            'speaker': msg['speaker'],
            'at': msg['at'],
            'body_sha256': msg['body_sha256'],
        }, ensure_ascii=False)
        blocks.append(f"CITED ORIGINAL\n{header}\n{msg['text']}")
    return '\n\n'.join(blocks)


def _data_section(pair: dict, *, context_mode: str = LEGACY_CONTEXT, source_context: dict | None = None) -> str:
    mode = validate_context_mode(context_mode)
    if mode == LEGACY_CONTEXT:
        if source_context is not None:
            raise ValueError('Legacy identity rendering must not receive source_context')
        return f"\n\nEARLIER RECORD\n{card(pair['old_claim'])}\n\nNEW RECORD\n{card(pair['new'])}"
    if source_context is None:
        raise ValueError('complete-conversation identity rendering requires source_context')
    anchors = verify_pair_anchors(pair, source_context)
    old_cited = _cited_original_blocks(anchors['old'])
    new_cited = _cited_original_blocks(anchors['new'])
    conv_json = json.dumps({'source_conversation': source_context}, ensure_ascii=False, indent=2)
    return (
        f"\n\nEARLIER RECORD\n{card(pair['old_claim'])}\n\n{old_cited}"
        f"\n\nNEW RECORD\n{card(pair['new'])}\n\n{new_cited}"
        f"\n\nSOURCE CONVERSATION\n{conv_json}"
    )


def text(pair, *, context_mode: str = LEGACY_CONTEXT, source_context: dict | None = None, who: str | None = None):
    return f"{_prompt(who=who, same_msg=_same_natives(pair))}{_data_section(pair, context_mode=context_mode, source_context=source_context)}"


def parts(pair, *, context_mode: str = LEGACY_CONTEXT, source_context: dict | None = None, who: str | None = None):
    """text(pair) as (fixed prompt, per-call records): the cached prefix and the rest."""
    prompt_text = _prompt(who=who, same_msg=_same_natives(pair))
    return prompt_text, _data_section(pair, context_mode=context_mode, source_context=source_context)


def spent():
    rows = [json.loads(l) for l in LEDGER.read_text(encoding='utf-8').splitlines()] if LEDGER.exists() else []
    return sum(r['dollars'] for r in rows)


def is_local(model):
    if model == 'local':
        return True
    if model == 'cloud':
        return False
    return api_billing.local_enabled(model)


def model_id(model):
    if model == 'local':
        return owner.role_model('identity', 'IDENTITY_MODEL', owner.local_llm_model(), provider='local')
    if model == 'cloud':
        provider = owner.active_provider()
        if api_billing.local_enabled(provider=provider):
            provider = owner.llm_config().get('provider') or 'openai'
            if api_billing.local_enabled(provider=provider):
                provider = 'openai'
        return owner.role_model('identity', 'IDENTITY_MODEL', owner.DEFAULT_API_MODEL, provider=provider)
    return model


def freeze_request_settings(model, *, who: str | None = None) -> dict:
    """Resolve route, model, and generation settings once so pure request building reads no ambient env."""
    local = is_local(model)
    active_model = model_id(model)
    route = 'local' if local else api_billing.check_route(active_model)
    owner_who = who if who is not None else owner.owner_name()
    if local:
        local_cfg = owner.provider_config(owner._local_provider_name(active_model))
        effort = owner.local_reasoning_effort(active_model) or None
        configured_budget = local_cfg.get('identity_max_tokens')
        if configured_budget is not None:
            max_tokens = int(configured_budget)
        elif effort:
            max_tokens = 8192
        else:
            max_tokens = 2048
        return {
            'model': model,
            'model_id': active_model,
            'local': True,
            'route': route,
            'who': owner_who,
            'max_tokens': max_tokens,
            'reasoning_effort': effort,
        }
    return {
        'model': model,
        'model_id': active_model,
        'local': False,
        'route': route,
        'who': owner_who,
        'max_output_tokens': 2000,
        'explicit_cache': api_billing.uses_explicit_cache(active_model, provider=route),
    }


def _apply_cloud_input(body: dict, fixed: str, varying: str, *, explicit_cache: bool | None) -> dict:
    """Populate cloud Responses `input` via api_billing.with_cache, honoring a frozen explicit_cache flag when supplied."""
    if explicit_cache is None:
        return api_billing.with_cache(body, fixed, varying)
    if not explicit_cache:
        body['input'] = fixed + varying
        return body
    body.pop('instructions', None)
    body['input'] = [{'role': 'user', 'content': [
        {'type': 'input_text', 'text': fixed, 'prompt_cache_breakpoint': dict(api_billing.BREAKPOINT)},
        {'type': 'input_text', 'text': varying},
    ]}]
    body['prompt_cache_options'] = {'mode': 'explicit'}
    return body


def _build_request_body(
    pair: dict,
    *,
    mode: str,
    source_context: dict | None,
    active_model: str,
    local: bool,
    who: str | None,
    legacy_budget: bool,
    max_tokens: int,
    reasoning_effort: str | None,
    max_output_tokens: int,
    explicit_cache: bool | None,
) -> dict:
    """Single shared local/cloud wire builder used by both live and frozen-settings request() paths."""
    active_schema = schema_for(pair)
    if local:
        rendered = (
            text(pair)
            if (mode == LEGACY_CONTEXT and source_context is None and who is None) else
            text(pair, context_mode=mode, source_context=source_context, who=who)
        )
        body = dict(
            model=active_model,
            temperature=0,
            max_tokens=2048 if legacy_budget else max_tokens,
            messages=[{'role': 'user', 'content': rendered}],
            response_format={'type': 'json_schema', 'json_schema': {
                'name': 'judgment', 'schema': active_schema, 'strict': True}},
        )
        if reasoning_effort:
            body['reasoning_effort'] = reasoning_effort
        return api_billing.apply_local_reasoning_guard(body)
    rendered_parts = (
        parts(pair)
        if (mode == LEGACY_CONTEXT and source_context is None and who is None) else
        parts(pair, context_mode=mode, source_context=source_context, who=who)
    )
    body = dict(
        model=active_model,
        max_output_tokens=max_output_tokens,
        store=False,
        text={'format': {'type': 'json_schema', 'name': 'judgment', 'schema': active_schema, 'strict': True}},
    )
    return _apply_cloud_input(body, *rendered_parts, explicit_cache=explicit_cache)


def request(
    pair,
    model,
    *,
    legacy_budget: bool = False,
    context_mode: str = LEGACY_CONTEXT,
    source_context: dict | None = None,
    settings: dict | None = None,
):
    """Build the inference request or reproduce an earlier 2048-token wire for receipt verification."""
    mode = validate_context_mode(context_mode)
    if legacy_budget and mode != LEGACY_CONTEXT:
        raise ValueError('legacy_budget=True is only permitted in legacy identity context mode')
    if settings is not None:
        local = bool(settings['local'])
        active_model = settings['model_id']
        who = settings.get('who')
        max_tokens = int(settings['max_tokens']) if local else 2048
        reasoning_effort = settings.get('reasoning_effort') or None if local else None
        max_output_tokens = int(settings.get('max_output_tokens', 2000))
        explicit_cache = (bool(settings['explicit_cache']) if 'explicit_cache' in settings else None) if not local else None
        return _build_request_body(
            pair,
            mode=mode,
            source_context=source_context,
            active_model=active_model,
            local=local,
            who=who,
            legacy_budget=legacy_budget,
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort,
            max_output_tokens=max_output_tokens,
            explicit_cache=explicit_cache,
        )
    active_model = model_id(model)
    local = is_local(model)
    max_tokens = 2048
    reasoning_effort = None
    if local:
        local_cfg = owner.provider_config(owner._local_provider_name(active_model))
        reasoning_effort = owner.local_reasoning_effort(active_model) or None
        if not legacy_budget:
            configured_budget = local_cfg.get('identity_max_tokens')
            if configured_budget is not None:
                max_tokens = int(configured_budget)
            elif reasoning_effort:
                max_tokens = 8192
    return _build_request_body(
        pair,
        mode=mode,
        source_context=source_context,
        active_model=active_model,
        local=local,
        who=None,
        legacy_budget=legacy_budget,
        max_tokens=max_tokens,
        reasoning_effort=reasoning_effort,
        max_output_tokens=2000,
        explicit_cache=None,
    )


def dispatch(
    pair,
    model,
    *,
    context_mode: str = LEGACY_CONTEXT,
    source_context: dict | None = None,
    settings: dict | None = None,
    before_send=None,
):
    mode = validate_context_mode(context_mode)
    body = (request(pair, model) if (mode == LEGACY_CONTEXT and source_context is None and settings is None)
            else request(pair, model, context_mode=mode, source_context=source_context, settings=settings))
    local = bool(settings['local']) if settings is not None else is_local(model)
    effort_enabled = str(body.get('reasoning_effort') or '').strip().lower() not in ('', 'none')
    max_attempts = 2 if (local and effort_enabled) else 1
    resp = None
    for attempt in range(max_attempts):
        try:
            if local:
                with api_billing._gpu().inference_owner(owner.local_llm_api_base(body['model']), 'identity judgment', wait=None):
                    if before_send is not None:
                        before_send()
                    if mode == COMPLETE_CONVERSATION_CONTEXT:
                        try:
                            api_billing.preflight_local_body(owner.local_llm_api_base(body['model']), body)
                        except (api_billing.LocalContextLimit, api_billing.NotSentError) as exc:
                            raise PreflightNotSent(body, exc) from exc
                    local_cfg = owner.provider_config(owner._local_provider_name(body['model']))
                    timeout_cfg = local_cfg.get('identity_timeout')
                    if timeout_cfg is not None:
                        timeout = None if str(timeout_cfg).strip().lower() in ('none', '0', '') else float(timeout_cfg)
                    else:
                        timeout = None if effort_enabled else 600
                    resp = api_billing.post_local_body(api_billing.local_chat_url(body['model']), body, timeout=timeout)
            else:
                if before_send is not None:
                    before_send()
                if api_billing.check_route(body['model']) == 'local':
                    raise api_billing.NotSentError('A cloud identity judgment requires an explicitly configured cloud provider')
                resp = api_billing.post_responses(body, timeout=600)
        except urllib.error.HTTPError as e:
            resp = dict(error_type='HTTPError', status=e.code, body=e.read().decode())
        served = model_receipts.served_model_from_response(resp) if isinstance(resp, dict) else None
        model_receipts.check_served_model(body['model'], served, local=local, stage='identity_judge')
        choices = (resp.get('choices') or []) if isinstance(resp, dict) else []
        if (attempt + 1 < max_attempts
                and any(isinstance(choice, dict) and choice.get('finish_reason') == 'length' for choice in choices)):
            # A stochastic local reasoning loop at $0 gets one bounded retry with the identical wire.
            continue
        break
    return body, resp, judgment_output(resp), 0.0 if local else responses_dollars(resp, body['model'])


_DEFAULT_DISPATCH = dispatch
_DEFAULT_POST_LOCAL_BODY = api_billing.post_local_body
_DEFAULT_PREFLIGHT_LOCAL_BODY = api_billing.preflight_local_body


def _build_batch_request_body(
    indexed_pairs: list[tuple[int, dict]],
    *,
    active_model: str,
    local: bool,
    who: str | None,
    max_tokens: int,
    reasoning_effort: str | None,
    max_output_tokens: int,
    explicit_cache: bool | None,
) -> dict:
    active_schema = batch_schema(indexed_pairs)
    if local:
        batch_max_tokens = _local_batch_max_tokens(active_model, max_tokens, len(indexed_pairs))
        body = dict(
            model=active_model,
            temperature=0,
            max_tokens=batch_max_tokens,
            messages=[{'role': 'user', 'content': batch_text(indexed_pairs, who=who)}],
            response_format={'type': 'json_schema', 'json_schema': {
                'name': 'judgment_batch', 'schema': active_schema, 'strict': True}},
        )
        if reasoning_effort:
            body['reasoning_effort'] = reasoning_effort
        return api_billing.apply_local_reasoning_guard(body)
    batch_max_output = max(max_output_tokens, min(16384, 512 * len(indexed_pairs) + 1024))
    body = dict(
        model=active_model,
        max_output_tokens=batch_max_output,
        store=False,
        text={'format': {'type': 'json_schema', 'name': 'judgment_batch', 'schema': active_schema, 'strict': True}},
    )
    return _apply_cloud_input(body, *batch_parts(indexed_pairs, who=who), explicit_cache=explicit_cache)


def batch_request(
    indexed_pairs: list[tuple[int, dict]],
    model,
    *,
    settings: dict | None = None,
) -> dict:
    """Build one legacy multi-pair inference request for >=2 distinct indexed pairs."""
    if not isinstance(indexed_pairs, list) or len(indexed_pairs) < 2:
        raise ValueError('batch_request requires at least 2 indexed pairs')
    seen_indices: set[int] = set()
    for i, pair in indexed_pairs:
        if type(i) is not int or i < 0 or i in seen_indices:
            raise ValueError(f'batch_request requires unique non-negative int indices, got {i!r}')
        if not _is_batchable_pair(pair):
            raise ValueError(f'batch_request pair at index {i} is missing required claim fields')
        seen_indices.add(i)
    if settings is not None:
        local = bool(settings['local'])
        active_model = settings['model_id']
        who = settings.get('who')
        max_tokens = int(settings['max_tokens']) if local else 2048
        reasoning_effort = settings.get('reasoning_effort') or None if local else None
        max_output_tokens = int(settings.get('max_output_tokens', 2000))
        explicit_cache = (bool(settings['explicit_cache']) if 'explicit_cache' in settings else None) if not local else None
        return _build_batch_request_body(
            indexed_pairs,
            active_model=active_model,
            local=local,
            who=who,
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort,
            max_output_tokens=max_output_tokens,
            explicit_cache=explicit_cache,
        )
    active_model = model_id(model)
    local = is_local(model)
    max_tokens = 2048
    reasoning_effort = None
    if local:
        local_cfg = owner.provider_config(owner._local_provider_name(active_model))
        reasoning_effort = owner.local_reasoning_effort(active_model) or None
        configured_budget = local_cfg.get('identity_max_tokens')
        if configured_budget is not None:
            max_tokens = int(configured_budget)
        elif reasoning_effort:
            max_tokens = 8192
    return _build_batch_request_body(
        indexed_pairs,
        active_model=active_model,
        local=local,
        who=None,
        max_tokens=max_tokens,
        reasoning_effort=reasoning_effort,
        max_output_tokens=2000,
        explicit_cache=None,
    )


def parse_batch_output(response, indexed_pairs: list[tuple[int, dict]]) -> dict[int, dict]:
    """Strictly parse and per-pair validate a batch response.

    Fail closed (return {}) whenever any entry is not an object, lacks a valid int index,
    references an index outside expected_by_i (e.g. 1-based shifted indices), or duplicates an index.
    """
    if judgment_failure(response):
        return {}
    try:
        if isinstance(response, dict) and response.get('choices'):
            raw = json.loads(response['choices'][0]['message']['content'])
        else:
            raw = responses_output(response)
    except (KeyError, IndexError, TypeError, ValueError):
        return {}
    if not isinstance(raw, dict) or set(raw.keys()) != {'judgments'} or not isinstance(raw.get('judgments'), list):
        return {}
    expected_by_i = {i: pair for i, pair in indexed_pairs}
    seen_indices: set[int] = set()
    for item in raw['judgments']:
        if not isinstance(item, dict):
            return {}
        idx = item.get('i')
        if type(idx) is not int or idx not in expected_by_i or idx in seen_indices:
            return {}
        seen_indices.add(idx)
    valid: dict[int, dict] = {}
    for item in raw['judgments']:
        if set(item.keys()) != {'i', 'verdict', 'why'}:
            continue
        idx = item['i']
        verdict = item['verdict']
        why = item['why']
        allowed = schema_for(expected_by_i[idx])['properties']['verdict']['enum']
        if isinstance(verdict, str) and verdict in allowed and isinstance(why, str):
            valid[idx] = {'verdict': verdict, 'why': why}
    return valid


def _preflight_local_batch(base_url: str, body: dict, local_cfg: dict) -> None:
    """Check local batch context fit before reserving a concurrent_budget call slot."""
    ctx_window = owner.local_context_size(api_billing.LOCAL_CONTEXT_WINDOW, model=body['model'])
    est_tokens = api_billing.estimate_chat_tokens(body['messages'])
    api_billing._check_local_context(est_tokens, body['max_tokens'], ctx_window)
    preflight = str(local_cfg.get('preflight') or 'auto').strip().lower()
    if preflight not in ('auto', 'llama_cpp', 'estimate'):
        raise api_billing.NotSentError('Local preflight must be auto, llama_cpp, or estimate')
    if preflight == 'estimate':
        return
    if api_billing.post_local_body is _DEFAULT_POST_LOCAL_BODY or api_billing.preflight_local_body is not _DEFAULT_PREFLIGHT_LOCAL_BODY:
        try:
            api_billing.preflight_local_body(base_url, body)
        except urllib.error.HTTPError as exc:
            if preflight != 'auto' or exc.code not in (404, 405, 501):
                raise
            exc.close()


def dispatch_batch(
    indexed_pairs: list[tuple[int, dict]],
    model,
    *,
    settings: dict | None = None,
):
    """Send one legacy multi-pair batch judgment call and return (body, resp, valid_by_i, dollars)."""
    body = batch_request(indexed_pairs, model, settings=settings)
    local = bool(settings['local']) if settings is not None else is_local(model)
    effort_enabled = str(body.get('reasoning_effort') or '').strip().lower() not in ('', 'none')
    try:
        if local:
            base_url = owner.local_llm_api_base(body['model'])
            with api_billing._gpu().inference_owner(base_url, 'identity judgment batch', wait=None):
                local_cfg = owner.provider_config(owner._local_provider_name(body['model']))
                _preflight_local_batch(base_url, body, local_cfg)
                timeout_cfg = local_cfg.get('identity_timeout')
                if timeout_cfg is not None:
                    timeout = None if str(timeout_cfg).strip().lower() in ('none', '0', '') else float(timeout_cfg)
                else:
                    timeout = None if effort_enabled else 600
                resp = api_billing.post_local_body(api_billing.local_chat_url(body['model']), body, timeout=timeout)
        else:
            if api_billing.check_route(body['model']) == 'local':
                raise api_billing.NotSentError('A cloud identity judgment requires an explicitly configured cloud provider')
            resp = api_billing.post_responses(body, timeout=600)
    except urllib.error.HTTPError as e:
        resp = dict(error_type='HTTPError', status=e.code, body=e.read().decode())
    served = model_receipts.served_model_from_response(resp) if isinstance(resp, dict) else None
    model_receipts.check_served_model(body['model'], served, local=local, stage='identity_judge')
    return body, resp, parse_batch_output(resp, indexed_pairs), 0.0 if local else responses_dollars(resp, body['model'])


def judgment_failure(response):
    choices = (response.get('choices') or []) if isinstance(response, dict) else []
    if any(isinstance(choice, dict) and choice.get('finish_reason') == 'length' for choice in choices):
        return 'Identity response reached its output limit before completion'
    return api_billing.schema_failure(response)


def judgment_output(response):
    if judgment_failure(response):
        return None
    if isinstance(response, dict) and response.get('choices'):
        return json.loads(response['choices'][0]['message']['content'])
    return responses_output(response)


def responses_output(resp):
    """The judgment in a Responses API reply, or None."""
    if api_billing.schema_failure(resp):
        return None
    out = None
    for item in resp.get('output') or []:
        for c in item.get('content') or []:
            if c.get('type') == 'output_text':
                out = json.loads(c['text'])
    return out


def responses_dollars(resp, model=None):
    return api_billing.cost(resp.get('usage') or {}, resp.get('service_tier'), model=model or model_id('cloud'))


def row(i, pair, out=None, seconds=0.0, dollars=0.0, error=None):
    """One pair's result, the same shape whatever happened to it (resolve_pending.py reads every field)."""
    return dict(i=i, ref=pair['ref'], key=pair['key'], old=pair['old'], new=pair['new'], old_claim=pair['old_claim'],
                verdict=(out or {}).get('verdict'), why=(out or {}).get('why'), seconds=seconds, dollars=dollars,
                error=error if error else (None if out else 'no parsable output'))


def not_sent_row(i: int, pair: dict, request_body: dict, capsule: dict, *, error: str, seconds: float = 0.0) -> dict:
    """Verified before-send refusal row (zero provider call file, zero provider receipt, held pending)."""
    if not isinstance(error, str) or not error.strip():
        raise ValueError('not-sent row requires a non-empty refusal reason')
    validate_capsule(capsule, expected_ref=pair['ref'])
    return {
        'i': i,
        'ref': pair['ref'],
        'key': pair['key'],
        'old': pair['old'],
        'judge_input': capsule,
        'request': request_body,
        'dispatch_state': 'not-sent',
        'verdict': None,
        'why': None,
        'error': error,
        'action': 'hold_pending',
        'provider_response': None,
        'provider_receipt_id': None,
        'seconds': seconds,
        'dollars': 0.0,
        'new': pair['new'],
        'old_claim': pair['old_claim'],
    }


def _route_for(model, settings: dict | None = None) -> str:
    if settings is not None and settings.get('route'):
        return settings['route']
    return 'local' if is_local(model) else api_billing.check_route(model_id(model))


def saved_results(
    run_dir,
    pairs,
    model,
    *,
    context_mode: str = LEGACY_CONTEXT,
    source_contexts: dict[str, dict] | None = None,
    accepted_digests: dict[str, str] | None = None,
    settings: dict | None = None,
    include_not_sent: bool = False,
):
    """Reuse exact request/pair matches, retaining provider schema refusals and verified before-send refusals."""
    mode = validate_context_mode(context_mode)
    local = bool(settings['local']) if settings is not None else is_local(model)
    route = _route_for(model, settings) if mode == COMPLETE_CONVERSATION_CONTEXT else None
    if mode == COMPLETE_CONVERSATION_CONTEXT:
        if source_contexts is None or accepted_digests is None:
            raise ValueError('complete-conversation saved_results requires source_contexts and accepted_digests')
    prior = {}
    results_file = run_dir / 'results.jsonl'
    if results_file.exists():
        for line in results_file.read_text(encoding='utf-8').splitlines():
            if not line.strip():
                continue
            item = json.loads(line)
            prior[item['i']] = item
    results = []
    seen_call_indices: set[int] = set()
    calls_dir = run_dir / 'calls'
    call_paths = sorted(calls_dir.glob('*.json')) if calls_dir.is_dir() else []
    for path in call_paths:
        i = int(path.stem)
        if not 0 <= i < len(pairs):
            raise RuntimeError(f'Saved identity call index is outside its pair set: {path}')
        seen_call_indices.add(i)
        pair = pairs[i]
        raw_bytes = path.read_bytes()
        call = json.loads(raw_bytes.decode('utf-8'))
        if 'batch' in call:
            if mode != LEGACY_CONTEXT:
                raise RuntimeError(f'Batched identity call is only permitted in legacy context mode: {path}')
            batch_meta = call.get('batch')
            if not isinstance(batch_meta, dict):
                raise RuntimeError(f'Saved batched identity metadata is malformed: {path}')
            batch_indices = batch_meta.get('batch_indices')
            batch_pairs = batch_meta.get('pairs')
            if (not isinstance(batch_indices, list) or len(batch_indices) < 2
                    or not isinstance(batch_pairs, list) or len(batch_pairs) != len(batch_indices)
                    or any(type(idx) is not int or not 0 <= idx < len(pairs) for idx in batch_indices)
                    or len(set(batch_indices)) != len(batch_indices)
                    or i not in batch_indices):
                raise RuntimeError(f'Saved batched identity indices are invalid: {path}')
            if any(bpair != pairs[idx] for idx, bpair in zip(batch_indices, batch_pairs)):
                raise RuntimeError(f'Saved identity request/pair changed: {path}')
            if 'pair' in call and call['pair'] != pair:
                raise RuntimeError(f'Saved identity request/pair changed: {path}')
            indexed_batch = [(idx, pairs[idx]) for idx in batch_indices]
            expected = batch_request(indexed_batch, model, settings=settings)
            if call.get('request') != expected:
                raise RuntimeError(f'Saved identity request/pair changed: {path}')
            derived_capsule = None
            response = call.get('response') or {}
            reason = judgment_failure(response)
            parsed_batch = parse_batch_output(response, indexed_batch)
            out = parsed_batch.get(i)
            if not reason and (not out or out.get('verdict') not in schema_for(pair)['properties']['verdict']['enum']
                               or not isinstance(out.get('why'), str)):
                raise RuntimeError(f'Saved identity response has no valid verdict; retain for review: {path}')
            billing_index = next((idx for idx in batch_indices if idx in parsed_batch), batch_indices[0])
            paid = 0.0 if (local or i != billing_index) else responses_dollars(response, call['request']['model'])
        else:
            src_ctx = source_contexts[pair['ref']] if mode == COMPLETE_CONVERSATION_CONTEXT else None
            if mode == LEGACY_CONTEXT and settings is None:
                expected = request(pair, model)
            else:
                expected = request(pair, model, context_mode=mode, source_context=src_ctx, settings=settings)
            matches = call.get('request') == expected
            if not matches and mode == LEGACY_CONTEXT and local:
                matches = call.get('request') == (
                    request(pair, model, legacy_budget=True)
                    if settings is None else
                    request(pair, model, legacy_budget=True, context_mode=LEGACY_CONTEXT, settings=settings)
                )
            if mode == COMPLETE_CONVERSATION_CONTEXT:
                if not matches or 'pair' not in call or call['pair'] != pair or pair_core(call['pair']) != pair_core(pair):
                    raise RuntimeError(f'Saved identity request/pair changed: {path}')
                acc_sha = accepted_digests.get(pair['ref'])
                expected_capsule = build_capsule(
                    pair,
                    expected,
                    context_mode=mode,
                    source_ref=pair['ref'],
                    accepted_sha256=acc_sha,
                    source_sha256=src_ctx['source_sha256'],
                    source_context=src_ctx,
                    route=route,
                )
                derived_capsule = build_capsule(
                    pair,
                    call['request'],
                    context_mode=mode,
                    source_ref=pair['ref'],
                    accepted_sha256=acc_sha,
                    source_sha256=src_ctx['source_sha256'],
                    source_context=src_ctx,
                    route=route,
                )
                if derived_capsule != expected_capsule:
                    raise RuntimeError(f'Saved identity call capsule mismatch: {path}')
                if '_judge_input' in call['pair'] and call['pair']['_judge_input'] != derived_capsule:
                    raise RuntimeError(f'Saved identity call _judge_input tampered: {path}')
            else:
                if not matches or ('pair' in call and call['pair'] != pair):
                    raise RuntimeError(f'Saved identity request/pair changed: {path}')
                derived_capsule = None
            response = call.get('response') or {}
            out = judgment_output(response)
            reason = judgment_failure(response)
            if not reason and (not out or out.get('verdict') not in schema_for(pair)['properties']['verdict']['enum']
                               or not isinstance(out.get('why'), str)):
                raise RuntimeError(f'Saved identity response has no valid verdict; retain for review: {path}')
            paid = 0.0 if local else responses_dollars(response, call['request']['model'])
        result = row(i, pair, out, dollars=paid, error=reason)
        if i in prior:
            old = prior[i]
            if old.get('dispatch_state') == 'not-sent':
                raise RuntimeError(f'Saved identity call conflicts with not-sent result row: {path}')
            fields = ('ref', 'key', 'old', 'new', 'old_claim', 'verdict', 'why', 'dollars')
            if any(old[k] != result[k] for k in fields) or (reason and old.get('error') != result['error']):
                raise RuntimeError(f'Saved identity result disagrees with raw IO/pair: {path}')
            if mode == COMPLETE_CONVERSATION_CONTEXT and 'judge_input' in old and old['judge_input'] != derived_capsule:
                raise RuntimeError(f'Saved identity result capsule disagrees with call: {path}')
            result = dict(old)
        if mode == COMPLETE_CONVERSATION_CONTEXT:
            result['judge_input'] = derived_capsule
            result['call_file_sha256'] = hashlib.sha256(raw_bytes).hexdigest()
        results.append(result)

    want_not_sent = include_not_sent or mode == COMPLETE_CONVERSATION_CONTEXT
    for i in sorted(prior):
        old = prior[i]
        if old.get('dispatch_state') != 'not-sent':
            continue
        if not isinstance(i, int) or isinstance(i, bool) or not 0 <= i < len(pairs):
            raise RuntimeError(f'Saved not-sent identity index is outside its pair set: {i!r}')
        if i in seen_call_indices:
            raise RuntimeError(f'Saved not-sent identity row cannot coexist with calls/{i:04d}.json')
        if (old.get('verdict') is not None or old.get('why') is not None
                or old.get('provider_response') is not None or old.get('provider_receipt_id') is not None
                or old.get('action') != 'hold_pending' or old.get('dollars') != 0.0
                or not isinstance(old.get('error'), str) or not old['error'].strip()):
            raise RuntimeError(f'Saved not-sent identity row is malformed at index {i}')
        pair = pairs[i]
        if pair_core(old) != pair_core(pair):
            raise RuntimeError(f'Saved not-sent identity pair changed at index {i}')
        src_ctx = source_contexts[pair['ref']] if mode == COMPLETE_CONVERSATION_CONTEXT else None
        expected_req = request(pair, model, context_mode=mode, source_context=src_ctx, settings=settings)
        if old.get('request') != expected_req:
            raise RuntimeError(f'Saved not-sent identity request changed at index {i}; retain unfinished batch for explicit disposition')
        row_capsule = old.get('judge_input')
        validate_capsule(row_capsule, expected_mode=mode, expected_ref=pair['ref'])
        if mode == COMPLETE_CONVERSATION_CONTEXT:
            acc_sha = accepted_digests.get(pair['ref'])
            expected_capsule = build_capsule(
                pair,
                expected_req,
                context_mode=mode,
                source_ref=pair['ref'],
                accepted_sha256=acc_sha,
                source_sha256=src_ctx['source_sha256'],
                source_context=src_ctx,
                route=route,
            )
            derived_capsule = build_capsule(
                pair,
                old['request'],
                context_mode=mode,
                source_ref=pair['ref'],
                accepted_sha256=acc_sha,
                source_sha256=src_ctx['source_sha256'],
                source_context=src_ctx,
                route=route,
            )
            if derived_capsule != expected_capsule or row_capsule != expected_capsule:
                raise RuntimeError(f'Saved not-sent identity capsule changed at index {i}')
        if want_not_sent:
            results.append(dict(old))
    results.sort(key=lambda r: r['i'])
    return results


class MissingReceipt(RuntimeError):
    """Validated saved calls exist, but their durable receipt needs offline completion."""


def _call_digests(run_dir: Path, results: list[dict] | None = None) -> dict[str, str]:
    digests = {}
    if results is not None:
        names = [f"{r['i']:04d}.json" for r in results if r.get('dispatch_state') != 'not-sent']
    else:
        calls_dir = run_dir / 'calls'
        names = sorted(p.name for p in calls_dir.glob('*.json')) if calls_dir.is_dir() else []
    for name in names:
        path = run_dir / 'calls' / name
        if path.is_file():
            digests[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return digests


def _failed_batches_info(run_dir: Path) -> tuple[dict[str, str], float]:
    """Return (filename -> sha256, total_dollars) for retained paid failed-batch IO under failed-batches/."""
    fb_dir = run_dir / 'failed-batches'
    if not fb_dir.is_dir():
        return {}, 0.0
    digests: dict[str, str] = {}
    total_dollars = 0.0
    for path in sorted(fb_dir.glob('*.json')):
        if not path.is_file():
            continue
        raw = path.read_bytes()
        digests[path.name] = hashlib.sha256(raw).hexdigest()
        doc = json.loads(raw.decode('utf-8'))
        resp = doc.get('response') or {}
        req = doc.get('request') or {}
        if isinstance(resp, dict) and resp.get('usage'):
            total_dollars += responses_dollars(resp, req.get('model'))
        else:
            total_dollars += float(doc.get('dollars') or 0.0)
    return digests, total_dollars


def _save_failed_batch(
    run_dir: Path,
    batch_indices: list[int],
    batch_pairs: list[dict],
    batch_body: dict | None,
    batch_resp: object,
    batch_dollars: float,
) -> tuple[str, Path]:
    """Retain raw request/response IO for a paid failed batch outside calls/*.json without overwriting prior attempts."""
    fb_dir = run_dir / 'failed-batches'
    fb_dir.mkdir(parents=True, exist_ok=True)
    base_stem = f'batch-{batch_indices[0]:04d}'
    payload = json.dumps(
        dict(
            batch_indices=batch_indices,
            pairs=batch_pairs,
            request=batch_body,
            response=batch_resp,
            dollars=batch_dollars,
        ),
        indent=1,
        ensure_ascii=False,
    )
    suffix = 1
    while True:
        stem = base_stem if suffix == 1 else f'{base_stem}-{suffix}'
        path = fb_dir / f'{stem}.json'
        try:
            with path.open('x', encoding='utf-8', newline='\n') as stream:
                stream.write(payload)
            return stem, path
        except FileExistsError:
            suffix += 1


def _receipt_file(run_dir: Path) -> Path:
    return run_dir / 'model-receipts.jsonl'


def logged_run(
    run_dir,
    results,
    *,
    context_mode: str = LEGACY_CONTEXT,
    capsules_sha256: str | None = None,
):
    """Recover a prior receipt only when every reused call matches its sealed raw IO digests.

    Returns None cleanly for a verified not-sent-only run (zero provider calls, zero fabricated receipt).
    """
    mode = validate_context_mode(context_mode)
    sent_results = [r for r in results if r.get('dispatch_state') != 'not-sent']
    not_sent_results = [r for r in results if r.get('dispatch_state') == 'not-sent']
    if not sent_results and not_sent_results:
        calls_dir = run_dir / 'calls'
        if calls_dir.is_dir() and any(calls_dir.glob('*.json')):
            raise RuntimeError(f'Not-sent identity run unexpectedly contains provider call files: {run_dir}')
        summary_file = run_dir / 'summary.json'
        if summary_file.is_file():
            summary = json.loads(summary_file.read_text(encoding='utf-8'))
            if summary.get('judged', 0) == 0 and summary.get('receipt_id') is not None:
                raise RuntimeError(f'All-not-sent identity summary carries a fabricated provider receipt: {summary_file}')
            if (mode == COMPLETE_CONVERSATION_CONTEXT and capsules_sha256 is not None
                    and 'capsules_sha256' in summary and summary['capsules_sha256'] != capsules_sha256):
                raise RuntimeError(f'All-not-sent identity summary capsule digest mismatch: {summary_file}')
        return None
    receipt_file = _receipt_file(run_dir)
    expected = _call_digests(run_dir, sent_results)
    expected_failed_batches, _ = _failed_batches_info(run_dir)
    if receipt_file.is_file():
        scan = model_receipts.scan_receipts(receipt_file)
        if scan.torn_lines:
            raise RuntimeError(f'Identity receipt log has corrupt lines: {receipt_file}')
        # Check newest attempts first
        for summary in reversed(list(scan.attempts.values())):
            if summary.status not in ('settled', 'error') or summary.outcome is None:
                continue
            meta = summary.outcome.get('metadata') or {}
            sealed = meta.get('call_digests') or {}
            sealed_fb = meta.get('failed_batch_digests') or {}
            if (expected_failed_batches
                    and not all(sealed_fb.get(name) == digest for name, digest in expected_failed_batches.items())):
                continue
            if (expected or expected_failed_batches) and all(sealed.get(name) == digest for name, digest in expected.items()):
                verified = model_receipts.verify_attempt(
                    receipt_file, summary.receipt_id, require_settled=False
                )
                if verified['status'] in ('settled', 'error'):
                    req_bytes = verified.get('request_bytes')
                    if mode == COMPLETE_CONVERSATION_CONTEXT:
                        if req_bytes is None:
                            continue
                        try:
                            manifest = json.loads(req_bytes.decode('utf-8'))
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            continue
                        if not isinstance(manifest, dict):
                            continue
                        manifest_digests = manifest.get('call_digests') or {}
                        manifest_params = manifest.get('params') or {}
                        if not all(manifest_digests.get(name) == digest for name, digest in expected.items()):
                            continue
                        if manifest_params.get('identity_context', LEGACY_CONTEXT) != mode:
                            continue
                        if capsules_sha256 is not None and manifest_params.get('capsules_sha256') != capsules_sha256:
                            continue
                    elif req_bytes is not None:
                        # Preserve historical legacy receipts (which may lack top-level manifest call_digests),
                        # while enforcing manifest call_digests whenever present and never letting legacy mode
                        # adopt an explicitly contextual receipt.
                        try:
                            manifest = json.loads(req_bytes.decode('utf-8'))
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            manifest = None
                        if isinstance(manifest, dict):
                            manifest_params = manifest.get('params')
                            if (isinstance(manifest_params, dict)
                                    and manifest_params.get('identity_context', LEGACY_CONTEXT) != LEGACY_CONTEXT):
                                continue
                            if 'call_digests' in manifest:
                                manifest_digests = manifest.get('call_digests')
                                if not isinstance(manifest_digests, dict) or not all(
                                    manifest_digests.get(name) == digest for name, digest in expected.items()
                                ):
                                    continue
                            if expected_failed_batches:
                                manifest_fb = manifest.get('failed_batch_digests')
                                if not isinstance(manifest_fb, dict) or not all(
                                    manifest_fb.get(name) == digest for name, digest in expected_failed_batches.items()
                                ):
                                    continue
                    return summary.receipt_id
    # Read-only legacy SQLite receipt fallback when an optional local tracking store exists on disk (legacy mode only).
    database = ROOT / 'data/mlflow/tracking.db'
    if mode == LEGACY_CONTEXT and database.is_file():
        from contextlib import closing
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as db:
            runs = db.execute("SELECT r.run_uuid,r.artifact_uri FROM runs r JOIN tags t ON t.run_uuid=r.run_uuid "
                              "WHERE t.key='run_dir' AND t.value=? AND r.status IN ('FINISHED','FAILED') "
                              "ORDER BY r.start_time DESC", (str(run_dir),)).fetchall()
        for run_id, uri in runs:
            parsed = urllib.parse.urlparse(uri)
            if parsed.scheme != 'file':
                continue
            artifacts = Path(urllib.request.url2pathname(parsed.path))
            if parsed.netloc:
                artifacts = Path('//' + parsed.netloc + str(artifacts))
            if all((artifacts / 'calls' / f"{r['i']:04d}.json").is_file() and
                   (artifacts / 'calls' / f"{r['i']:04d}.json").read_bytes() ==
                   (run_dir / 'calls' / f"{r['i']:04d}.json").read_bytes() for r in sent_results):
                return run_id
    raise MissingReceipt(f'Saved identity verdicts have no matching exact-IO receipt: {run_dir}')


def reconcile_ledger(name, run_dir, results):
    """A kill can fall between raw-response save and cost append. Restore that cost once, never reset spend."""
    from wary.extract import calls as _calls
    with api_billing.concurrent_budget.locked(LEDGER.with_name(LEDGER.name + '.lock')):
        rows = [json.loads(l) for l in LEDGER.read_text(encoding='utf-8').splitlines() if l.strip()] if LEDGER.exists() else []
        for result in results:
            if result.get('dispatch_state') == 'not-sent':
                if result.get('dollars'):
                    raise RuntimeError('Not-sent identity row cannot carry provider charges')
                continue
            if not result['dollars']:
                continue
            matches = [r for r in rows if r.get('run') == name and r.get('call') == result['i']]
            if len(matches) > 1 or (matches and Decimal(str(matches[0]['dollars'])) != Decimal(str(result['dollars']))):
                raise RuntimeError('Saved identity cost conflicts with the ledger; retain for reconciliation')
            if matches:
                continue
            call = json.loads((run_dir / 'calls' / f"{result['i']:04d}.json").read_text(encoding='utf-8'))
            entry = dict(run=name, call=result['i'], dollars=result['dollars'],
                         service_tier=(call.get('response') or {}).get('service_tier'))
            _calls.append_ledger_row(LEDGER, entry, already_locked=True)
            rows.append(entry)
        fb_dir = run_dir / 'failed-batches'
        if fb_dir.is_dir():
            for fb_path in sorted(fb_dir.glob('*.json')):
                if not fb_path.is_file():
                    continue
                doc = json.loads(fb_path.read_text(encoding='utf-8'))
                resp = doc.get('response') or {}
                req = doc.get('request') or {}
                fb_dollars = responses_dollars(resp, req.get('model')) if (isinstance(resp, dict) and resp.get('usage')) else float(doc.get('dollars') or 0.0)
                if not fb_dollars:
                    continue
                call_id = fb_path.stem
                matches = [r for r in rows if r.get('run') == name and r.get('call') == call_id]
                if len(matches) > 1 or (matches and Decimal(str(matches[0]['dollars'])) != Decimal(str(fb_dollars))):
                    raise RuntimeError('Saved failed-batch identity cost conflicts with the ledger; retain for reconciliation')
                if matches:
                    continue
                entry = dict(run=name, call=call_id, dollars=fb_dollars,
                             service_tier=resp.get('service_tier') if isinstance(resp, dict) else None)
                _calls.append_ledger_row(LEDGER, entry, already_locked=True)
                rows.append(entry)


def log_receipt(run_dir, params, metrics, status='FINISHED'):
    """Seal the run directory's exact call digests, prompt, and results into local JSONL receipts."""
    receipt_file = _receipt_file(run_dir)
    digests = _call_digests(run_dir)
    failed_batch_digests, _ = _failed_batches_info(run_dir)
    prompt_sha = model_receipts.prompt_digest(_prompt())
    model = params.get('model') or ''
    local = is_local(model)
    active_model = model_id(model) if model else None
    served_models = set()
    mismatches = []
    for name in sorted(digests):
        call_data = json.loads((run_dir / 'calls' / name).read_text(encoding='utf-8'))
        served = model_receipts.served_model_from_response(call_data.get('response'))
        if served:
            served_models.add(served)
            if model_receipts.check_served_model(active_model, served, local=local, stage='identity_judge', warn=False):
                mismatches.append(dict(call=name, requested=active_model, served=served))
    for name in sorted(failed_batch_digests):
        fb_data = json.loads((run_dir / 'failed-batches' / name).read_text(encoding='utf-8'))
        served = model_receipts.served_model_from_response(fb_data.get('response'))
        if served:
            served_models.add(served)
            if model_receipts.check_served_model(active_model, served, local=local, stage='identity_judge', warn=False):
                mismatches.append(dict(call=f'failed-batches/{name}', requested=active_model, served=served))
    manifest_obj = dict(params=params, call_digests=digests)
    if failed_batch_digests:
        manifest_obj['failed_batch_digests'] = failed_batch_digests
    manifest_payload = json.dumps(manifest_obj, sort_keys=True, ensure_ascii=False)
    results_bytes = (run_dir / 'results.jsonl').read_bytes() if (run_dir / 'results.jsonl').is_file() else b''
    intent = model_receipts.record_intent(
        receipt_file,
        stage=EXPERIMENT,
        role='identity_judge',
        prompt_sha256=prompt_sha,
        run_id=run_dir.name,
        route=api_billing.model_destination(active_model),
        requested_model=active_model,
        request_payload=manifest_payload,
        estimated_usd=metrics.get('dollars', 0.0),
        local=local,
        metadata=dict(run_dir=str(run_dir), params=params, call_count=len(digests),
                      **({'failed_batch_digests': failed_batch_digests} if failed_batch_digests else {})),
    )
    rid = intent['receipt_id']
    served_summary = next(iter(served_models)) if len(served_models) == 1 else (','.join(sorted(served_models)) if served_models else None)
    model_receipts.record_outcome(
        receipt_file,
        receipt_id=rid,
        event='settled' if status == 'FINISHED' else 'error',
        stage=EXPERIMENT,
        role='identity_judge',
        prompt_sha256=prompt_sha,
        run_id=run_dir.name,
        requested_model=active_model,
        served_model=served_summary,
        model_mismatch=bool(mismatches),
        response_payload=results_bytes,
        settled_usd=metrics.get('dollars', 0.0),
        local=local,
        error=params.get('stopped') if status != 'FINISHED' else None,
        metadata=dict(run_dir=str(run_dir), metrics=metrics, call_digests=digests,
                      **({'failed_batch_digests': failed_batch_digests} if failed_batch_digests else {}),
                      **({'mismatches': mismatches} if mismatches else {})),
    )
    model_receipts.maybe_mirror_mlflow(
        experiment=EXPERIMENT,
        run_name=run_dir.name,
        params=params,
        metrics=metrics,
        tags=dict(run_dir=str(run_dir), receipt_id=rid),
    )
    return rid


def _write_utf8(path: Path, text_data: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', encoding='utf-8', newline='\n') as stream:
        stream.write(text_data)


def finish(
    run_dir,
    args,
    pairs,
    results,
    started,
    stopped=None,
    *,
    context_mode: str = LEGACY_CONTEXT,
    capsules_sha256: str | None = None,
):
    """Write results.jsonl and prompt.txt and seal a durable local receipt with every call's exact request/response
    digests (calls/), whether the run finished or stopped. A stopped run is recorded as FAILED with the reason.
    An all-not-sent run writes its settled summary with zero fabricated provider receipt."""
    mode = validate_context_mode(context_mode)
    results = sorted(results, key=lambda r: r['i'])
    _write_utf8(run_dir / 'results.jsonl', ''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in results))
    _write_utf8(run_dir / 'prompt.txt', _prompt())
    sent_results = [r for r in results if r.get('dispatch_state') != 'not-sent']
    not_sent_results = [r for r in results if r.get('dispatch_state') == 'not-sent']
    counts = {}
    for r in sent_results:
        counts[r['verdict'] or 'error'] = counts.get(r['verdict'] or 'error', 0) + 1
    if not_sent_results:
        counts['not_sent'] = len(not_sent_results)
    failed_batch_digests, failed_batch_dollars = _failed_batches_info(run_dir)
    metrics = dict(
        pairs=len(pairs),
        judged=len(sent_results),
        **({'not_sent': len(not_sent_results)} if not_sent_results else {}),
        **({'failed_batches': len(failed_batch_digests)} if failed_batch_digests else {}),
        seconds=round(time.time() - started, 1),
        dollars=round(sum(r.get('dollars') or 0 for r in sent_results) + failed_batch_dollars, 4),
        **{f'n_{k}': v for k, v in counts.items()},
    )
    params = dict(model=args.model, prompt=PROMPT_VERSION, pairs=args.pairs)
    if mode != LEGACY_CONTEXT:
        params['identity_context'] = mode
    if capsules_sha256 is not None:
        params['capsules_sha256'] = capsules_sha256
    if stopped is not None:
        params['stopped'] = (stopped if isinstance(stopped, str) else f'{type(stopped).__name__}: {stopped}')[:480]
    call_digests = _call_digests(run_dir)
    if not sent_results and not call_digests and not failed_batch_digests and not_sent_results:
        summary = dict(
            receipt_id=None,
            dispatch_state='not-sent',
            **({'identity_context': mode} if mode != LEGACY_CONTEXT else {}),
            **({'capsules_sha256': capsules_sha256} if capsules_sha256 is not None else {}),
            **metrics,
            **({'stopped': params['stopped']} if stopped is not None else {}),
        )
        _write_utf8(run_dir / 'summary.json', json.dumps(summary, indent=2, ensure_ascii=False) + '\n')
        print(json.dumps(summary))
        return
    run = log_receipt(run_dir, params, metrics, 'FAILED' if stopped is not None else 'FINISHED')
    summary = dict(
        receipt_id=run,
        **({'identity_context': mode} if mode != LEGACY_CONTEXT else {}),
        **({'capsules_sha256': capsules_sha256} if capsules_sha256 is not None else {}),
        **metrics,
        **({'stopped': params['stopped']} if stopped is not None else {}),
    )
    _write_utf8(run_dir / 'summary.json', json.dumps(summary, indent=2, ensure_ascii=False) + '\n')
    print(json.dumps(summary))


def log_stopped(
    run_dir,
    args,
    pairs,
    why,
    *,
    context_mode: str = LEGACY_CONTEXT,
    source_contexts: dict[str, dict] | None = None,
    accepted_digests: dict[str, str] | None = None,
    settings: dict | None = None,
    capsules_sha256: str | None = None,
):
    """No model call: seal an earlier stopped run from the calls it saved (calls/NNNN.json, each
    the exact request and response). Verdicts and dollars are read from the saved responses."""
    mode = validate_context_mode(context_mode)
    if mode == LEGACY_CONTEXT:
        results = saved_results(run_dir, pairs, args.model)
    else:
        results = saved_results(
            run_dir,
            pairs,
            args.model,
            context_mode=mode,
            source_contexts=source_contexts,
            accepted_digests=accepted_digests,
            settings=settings,
            include_not_sent=True,
        )
    reconcile_ledger(args.out, run_dir, results)
    finish(run_dir, args, pairs, results, time.time(), stopped=why, context_mode=mode, capsules_sha256=capsules_sha256)


def _load_context_bundle(context_file: Path, model: str, pairs: list[dict], *, require_recheck: bool = True):
    doc = json.loads(context_file.read_text(encoding='utf-8'))
    if not isinstance(doc, dict) or doc.get('mode') != COMPLETE_CONVERSATION_CONTEXT:
        raise ValueError(f'Invalid complete-conversation context bundle: {context_file}')
    raw_sources = doc.get('sources')
    if not isinstance(raw_sources, dict) or not raw_sources:
        raise ValueError(f'Context bundle lacks verified sources: {context_file}')
    source_contexts: dict[str, dict] = {}
    accepted_digests: dict[str, str] = {}
    for ref, entry in raw_sources.items():
        if not isinstance(entry, dict) or 'source_context' not in entry or 'accepted_sha256' not in entry:
            raise ValueError(f'Context bundle entry for {ref!r} is incomplete')
        validate_source_context(entry['source_context'], expected_ref=ref)
        source_contexts[ref] = entry['source_context']
        accepted_digests[ref] = entry['accepted_sha256']
    frozen_settings = doc.get('settings') if isinstance(doc.get('settings'), dict) else freeze_request_settings(model)
    recheck = doc.get('recheck')
    if require_recheck:
        if not isinstance(recheck, dict):
            raise ValueError(f'Context bundle lacks required before-send recheck metadata: {context_file}')
        for ref in sorted({p['ref'] for p in pairs}):
            info = recheck.get(ref)
            if not isinstance(info, dict) or not isinstance(info.get('accepted_path'), str) or not info['accepted_path'].strip():
                raise ValueError(
                    f'Context bundle lacks required before-send recheck accepted_path for {ref!r}: {context_file}'
                )
    elif not isinstance(recheck, dict):
        recheck = {}
    expected_capsules = []
    for pair in pairs:
        ref = pair['ref']
        if ref not in source_contexts:
            raise ValueError(f'Context bundle lacks complete conversation for {ref!r}')
        src_ctx = source_contexts[ref]
        req_body = request(
            pair,
            model,
            context_mode=COMPLETE_CONVERSATION_CONTEXT,
            source_context=src_ctx,
            settings=frozen_settings,
        )
        capsule = build_capsule(
            pair,
            req_body,
            context_mode=COMPLETE_CONVERSATION_CONTEXT,
            source_ref=ref,
            accepted_sha256=accepted_digests[ref],
            source_sha256=src_ctx['source_sha256'],
            source_context=src_ctx,
            route=frozen_settings['route'],
        )
        if '_judge_input' in pair and pair['_judge_input'] != capsule:
            raise ValueError(f"Pair _judge_input disagrees with reconstructed capsule for {pair.get('key')!r}")
        expected_capsules.append(capsule)
    return source_contexts, accepted_digests, frozen_settings, expected_capsules, canonical_sha256(expected_capsules), recheck


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('pairs')
    ap.add_argument('--model', required=True,
                    help='local, cloud, or a configured model ID')
    ap.add_argument('--out', required=True)
    ap.add_argument('--log-stopped', metavar='WHY', help='seal an earlier stopped run from its saved calls; no model call')
    ap.add_argument('--identity-context', choices=CONTEXT_MODES, default=LEGACY_CONTEXT,
                    help='identity request context mode (default: legacy)')
    ap.add_argument('--context-file', type=Path, default=None,
                    help='verified complete-conversation context bundle (required with --identity-context complete-conversation)')
    ap.add_argument('--batch-size', type=int, default=None,
                    help='pairs per legacy judgment call (default: 10 local, 1 cloud; env WARY_IDENTITY_BATCH_SIZE)')
    args = ap.parse_args()
    mode = validate_context_mode(args.identity_context)
    if mode == COMPLETE_CONVERSATION_CONTEXT and args.context_file is None:
        ap.error('--identity-context complete-conversation requires --context-file')
    if mode == LEGACY_CONTEXT and args.context_file is not None:
        ap.error('--context-file is only permitted with --identity-context complete-conversation')
    if args.batch_size is not None and args.batch_size < 1:
        ap.error('--batch-size must be positive')
    if mode != LEGACY_CONTEXT and args.batch_size is not None and args.batch_size > 1:
        ap.error('--batch-size > 1 is only supported in legacy identity context mode')
    local = is_local(args.model)
    try:
        batch_size = resolve_batch_size(args.model, batch_size=args.batch_size, context_mode=mode, local=local)
    except ValueError as exc:
        ap.error(str(exc))
    if local:
        from wary.extract.shared_gateway import shared_background_workers
        workers = shared_background_workers(
            owner.local_llm_api_base(model_id(args.model)),
            override_env='WARY_IDENTITY_WORKERS',
        )
    else:
        workers = int(owner.env('IDENTITY_WORKERS') or 8)
    if workers < 1:
        ap.error('WARY_IDENTITY_WORKERS must be positive')
    pairs = [json.loads(l) for l in Path(args.pairs).read_text(encoding='utf-8').splitlines() if l.strip()]
    source_contexts = None
    accepted_digests = None
    frozen_settings = None
    expected_capsules = None
    capsules_sha256 = None
    recheck_by_ref = {}
    if mode == COMPLETE_CONVERSATION_CONTEXT:
        source_contexts, accepted_digests, frozen_settings, expected_capsules, capsules_sha256, recheck_by_ref = (
            _load_context_bundle(args.context_file, args.model, pairs, require_recheck=not bool(args.log_stopped))
        )
        local = bool(frozen_settings['local'])
    run_dir = RUNS / 'judgments' / args.out
    (run_dir / 'calls').mkdir(parents=True, exist_ok=True)
    if args.log_stopped:
        return log_stopped(
            run_dir,
            args,
            pairs,
            args.log_stopped,
            context_mode=mode,
            source_contexts=source_contexts,
            accepted_digests=accepted_digests,
            settings=frozen_settings,
            capsules_sha256=capsules_sha256,
        )
    if mode == LEGACY_CONTEXT:
        fn = lambda pair: dispatch(pair, args.model)
    else:
        def _before_send_for(pair):
            info = recheck_by_ref.get(pair['ref'])
            if not isinstance(info, dict) or not isinstance(info.get('accepted_path'), str) or not info['accepted_path'].strip():
                def _fail_closed():
                    raise api_billing.NotSentError(
                        f"{pair['ref']}: missing before-send recheck accepted_path; refusing contextual send"
                    )
                return _fail_closed
            def _check():
                from wary.graph import resolve_pending as _rp
                _rp.recheck_before_send(
                    pair['ref'],
                    accepted_path=info['accepted_path'],
                    expected_accepted_sha256=accepted_digests[pair['ref']],
                    expected_source_context=source_contexts[pair['ref']],
                    source_manifest=info.get('source_manifest'),
                )
            return _check
        fn = lambda pair: dispatch(
            pair,
            args.model,
            context_mode=mode,
            source_context=source_contexts[pair['ref']],
            settings=frozen_settings,
            before_send=_before_send_for(pair),
        )
    started = time.time()
    if mode == LEGACY_CONTEXT:
        results = saved_results(run_dir, pairs, args.model)
    else:
        results = saved_results(
            run_dir,
            pairs,
            args.model,
            context_mode=mode,
            source_contexts=source_contexts,
            accepted_digests=accepted_digests,
            settings=frozen_settings,
            include_not_sent=True,
        )
    if not local:
        reconcile_ledger(args.out, run_dir, results)
    saved = {r['i'] for r in results}
    results_lock = threading.Lock()
    stop_event = threading.Event()

    def _record_result(res):
        with results_lock:
            results.append(res)

    def _check_cloud_budget():
        if not local and api_billing.check_route(model_id(args.model)) not in ('local', 'antigravity', *owner.SEAT_PROVIDERS) and spent() >= BUDGET:
            stop_event.set()
            raise SystemExit(f'budget: refused before sending: identity dollar cap (${BUDGET:g}) already reached')

    def one(i_pair):
        i, pair = i_pair
        _check_cloud_budget()
        t = time.time()
        try:
            body, resp, out, dollars = fn(pair)
        except PreflightNotSent as refused:
            if mode != COMPLETE_CONVERSATION_CONTEXT or expected_capsules is None:
                raise
            return not_sent_row(
                i,
                pair,
                refused.body,
                expected_capsules[i],
                error=str(refused)[:400],
                seconds=round(time.time() - t, 2),
            )
        except (*api_billing.NOT_SENT, SystemExit, KeyboardInterrupt):
            stop_event.set()
            raise
        except Exception as error:  # noqa: BLE001 - one pair's failure leaves it pending; the others keep their verdicts
            print(f'pair {i}: {type(error).__name__}: {error}', file=sys.stderr, flush=True)
            return row(i, pair, seconds=round(time.time() - t, 2), error=f'{type(error).__name__}: {error}'[:400])
        with (run_dir / 'calls' / f'{i:04d}.json').open('x', encoding='utf-8', newline='\n') as stream:
            stream.write(json.dumps(dict(pair=pair, request=body, response=resp), indent=1, ensure_ascii=False))
        result = row(i, pair, out, round(time.time() - t, 2), dollars, error=judgment_failure(resp))
        if mode == COMPLETE_CONVERSATION_CONTEXT and expected_capsules is not None:
            result['judge_input'] = expected_capsules[i]
        if not local:
            reconcile_ledger(args.out, run_dir, [result])
        return result

    def run_single(i_pair):
        if stop_event.is_set():
            return
        _record_result(one(i_pair))

    def run_chunk(chunk):
        if stop_event.is_set():
            return
        if len(chunk) <= 1 or not all(_is_batchable_pair(pair) for _, pair in chunk):
            for i_pair in chunk:
                if stop_event.is_set():
                    return
                _record_result(one(i_pair))
            return
        _check_cloud_budget()
        if stop_event.is_set():
            return
        batch_indices = [idx for idx, _ in chunk]
        batch_pairs = [pair for _, pair in chunk]
        t = time.time()
        batch_body = None
        batch_resp = None
        valid_map: dict[int, dict] = {}
        batch_dollars = 0.0
        try:
            batch_body, batch_resp, valid_map, batch_dollars = dispatch_batch(chunk, args.model)
        except (*api_billing.NOT_SENT, SystemExit, KeyboardInterrupt):
            stop_event.set()
            raise
        except Exception as error:  # noqa: BLE001 - fail-closed fallback to single-pair dispatch for unresolved pairs
            print(f'batch {batch_indices}: {type(error).__name__}: {error}; falling back to single-pair',
                  file=sys.stderr, flush=True)
            valid_map = {}
        elapsed = time.time() - t
        if not local and batch_dollars > 0 and not valid_map:
            fb_stem, _ = _save_failed_batch(run_dir, batch_indices, batch_pairs, batch_body, batch_resp, batch_dollars)
            from wary.extract import calls as _calls
            _calls.append_ledger_row(
                LEDGER,
                dict(run=args.out, call=fb_stem, dollars=batch_dollars,
                     service_tier=(batch_resp or {}).get('service_tier') if isinstance(batch_resp, dict) else None),
            )
        if valid_map:
            billing_index = next(idx for idx in batch_indices if idx in valid_map)
            per_pair_seconds = round(elapsed / len(valid_map), 2)
            batch_meta = dict(batch_indices=batch_indices, pairs=batch_pairs)
            for i, pair in chunk:
                if i not in valid_map:
                    continue
                pair_dollars = batch_dollars if i == billing_index else 0.0
                call_doc = dict(pair=pair, batch=batch_meta, request=batch_body, response=batch_resp)
                with (run_dir / 'calls' / f'{i:04d}.json').open('x', encoding='utf-8', newline='\n') as stream:
                    stream.write(json.dumps(call_doc, indent=1, ensure_ascii=False))
                res = row(i, pair, valid_map[i], per_pair_seconds, pair_dollars, error=None)
                if not local:
                    reconcile_ledger(args.out, run_dir, [res])
                _record_result(res)
        for i, pair in chunk:
            if i not in valid_map:
                if stop_event.is_set():
                    return
                _record_result(one((i, pair)))

    unjudged = [i_pair for i_pair in enumerate(pairs) if i_pair[0] not in saved]
    use_batching = (mode == LEGACY_CONTEXT and batch_size > 1 and dispatch is _DEFAULT_DISPATCH and len(unjudged) > 1)
    stopped = None
    with ThreadPoolExecutor(workers) as pool:
        if use_batching:
            prompt_char_cap = (
                _local_batch_prompt_char_cap(model_id(args.model), batch_size=batch_size)
                if local else BATCH_MAX_PROMPT_CHARS
            )
            chunks = group_pairs_for_batching(unjudged, batch_size, max_prompt_chars=prompt_char_cap)
            futures = [pool.submit(run_chunk, chunk) for chunk in chunks]
        else:
            futures = [pool.submit(run_single, i_pair) for i_pair in unjudged]
        try:
            for future in as_completed(futures):
                try:
                    future.result()
                except CancelledError:
                    continue
                except BaseException as error:  # noqa: BLE001 - a budget or call-cap stop (SystemExit) or an interrupt:
                    if stopped is None:      # the pairs already judged are written and sealed below, then it is raised
                        stopped = error
                        stop_event.set()
                        for other in futures:
                            other.cancel()
        except BaseException as error:  # noqa: BLE001 - KeyboardInterrupt while awaiting workers
            if stopped is None:
                stopped = error
                stop_event.set()
                for other in futures:
                    other.cancel()
    try:
        if mode == LEGACY_CONTEXT:
            finish(run_dir, args, pairs, results, started, stopped)
        else:
            finish(run_dir, args, pairs, results, started, stopped, context_mode=mode, capsules_sha256=capsules_sha256)
    except Exception as error:  # noqa: BLE001 - on a stop, the stop's own reason is what the caller must see
        if stopped is None:
            raise
        print(f'sealing the stopped run failed ({type(error).__name__}: {error}); its calls are in {run_dir}; '
              'seal them with --log-stopped', file=sys.stderr, flush=True)
    if stopped is not None:
        raise stopped


if __name__ == '__main__':
    main()
