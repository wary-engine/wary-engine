"""Deterministic pre-extraction complexity and length analyzer for conversation sources.

Stdlib-only, zero model calls, zero third-party or internal module dependencies. Computes transparent,
inspectable size, turn, window, and code-density signals from prepared messages, native
source items, or raw dialogue, assigns a deterministic complexity tier
(`light` | `standard` | `heavy`) with explicit flags and reasons, and maps tiers to
configurable extraction provider/model lanes.

Default thresholds are calibrated against real personal chat-export and daily coding
session distributions:
  - Short web Q&A chats (<= 8 effective messages, <= 15,000 chars, low code density)
    classify as `light` (suitable for fast/cheap OpenAI Flex routing when split routing
    is enabled).
  - Medium web chats and small incremental coding deltas classify as `standard`.
  - Multi-window sources, long dialogues (>= 35 messages or >= 60,000 chars), single
    oversized messages (>= 25,000 chars), high code-density chats, and substantive
    coding sessions classify as `heavy` (suitable for strongest / zero-marginal-cost
    lanes such as Antigravity when split routing is enabled).
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
import sys
from typing import Any, Iterable, Mapping, Sequence

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.extract import api_billing
from wary.intake import owner

TIERS: tuple[str, ...] = ('light', 'standard', 'heavy')
TIER_ORDER: dict[str, int] = {name: idx for idx, name in enumerate(TIERS)}

CHARS_PER_TOKEN: float = 3.0            # matches wary.extract.ingest:CHARS_PER_TOKEN
WINDOW_CHARS: int = 300_000             # matches wary/extract/prepare.py:WINDOW
INCREMENT_CONTEXT_MESSAGES: int = 8     # matches wary/extract/increment.py:CONTEXT_MESSAGES
INCREMENT_CONTEXT_CHARS: int = 40_000   # matches wary/extract/increment.py:CONTEXT_CHARS

CODING_FAMILIES: frozenset[str] = frozenset({'codex', 'claude-code', 'antigravity', 'gemini-cli', 'wary-workbench'})
WEB_CHAT_FAMILIES: frozenset[str] = frozenset({'chatgpt-native', 'claude-web', 'gemini-web', 'muse-web', 'grok-web', 'antigravity-remote'})
SOURCE_FAMILIES: tuple[str, ...] = (
    'codex', 'claude-code', 'antigravity', 'antigravity-remote', 'gemini-cli', 'wary-workbench', 'chatgpt-native', 'claude-web', 'gemini-web', 'muse-web', 'grok-web', 'other',
)
DEFAULT_OWNER_ROLES: frozenset[str] = frozenset({'user', 'owner', 'human'})

DEFAULT_LOCAL_MODEL = owner.local_llm_model()  # compatibility for callers displaying the default
DEFAULT_CLOUD_MODELS: dict[str, str] = {
    'extract_model': owner.DEFAULT_API_MODEL,
    'standing_model': owner.DEFAULT_API_MODEL,
    'open_model': owner.DEFAULT_API_MODEL,
}
PRIVATE_SESSION_ADAPTER = (Path(__file__).with_name('antigravity_call.py').is_file()
                           or owner.has_optional_extension('antigravity_call'))
ZERO_DOLLAR_ROUTES = {'light': 'local', 'standard': 'local',
                      'heavy': 'antigravity' if PRIVATE_SESSION_ADAPTER else 'local'}

_OPEN_FENCE_RE = re.compile(r'^[ \t]*(`{3,})(.*)$')
_CLOSE_FENCE_RE = re.compile(r'^[ \t]*(`{3,})[ \t]*$')
_INLINE_FENCE_RE = re.compile(r'`{3,}[^`\r\n]+`{3,}')
_SPEAKER_LINE_RE = re.compile(r'^([A-Za-z][A-Za-z0-9 _.-]{0,40}):[ \t]+(.*)$', re.DOTALL)
_ASSISTANT_SPEAKERS = frozenset({
    'assistant', 'chatgpt', 'claude', 'codex', 'antigravity', 'gemini', 'muse', 'grok', 'ai', 'model', 'bot',
})


@dataclass(frozen=True)
class ComplexityThresholds:
    """Explicit, inspectable thresholds governing tier classification and flags."""

    # Light tier ceilings (non-coding sources; all must hold with no heavy triggers)
    light_max_messages: int = 8
    light_max_chars: int = 15_000
    light_max_code_fences: int = 1
    light_max_code_ratio: float = 0.15
    light_code_ratio_min_chars: int = 1_500  # avoid bumping tiny 1-command Q&As out of light

    # Incremental grown-source small-delta rules (increment.py prepends up to 8 context turns)
    grown_small_delta_max_messages: int = 4
    grown_small_delta_max_chars: int = 10_000
    grown_light_max_effective_messages: int = 12

    # Heavy tier triggers (any single trigger promotes the source to heavy)
    heavy_min_messages: int = 35
    heavy_min_chars: int = 60_000
    heavy_max_msg_chars: int = 25_000
    heavy_min_code_fences: int = 8
    heavy_min_code_ratio: float = 0.30
    heavy_code_min_chars: int = 12_000

    # Coding-session triggers (codex / claude-code / antigravity / gemini-cli)
    coding_heavy_min_messages: int = 20
    coding_heavy_min_chars: int = 25_000
    coding_heavy_min_code_fences: int = 3
    coding_allow_light: bool = False


DEFAULT_THRESHOLDS = ComplexityThresholds()


@dataclass(frozen=True)
class RouteDecision:
    """Provider and model lane selected for a source's complexity tier."""

    provider: str
    extract_model: str
    standing_model: str
    open_model: str
    tier: str
    split_routing: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            'provider': self.provider,
            'extract_model': self.extract_model,
            'standing_model': self.standing_model,
            'open_model': self.open_model,
            'tier': self.tier,
            'split_routing': self.split_routing,
            'reason': self.reason,
        }


@dataclass(frozen=True)
class ComplexityReport:
    """Deterministic complexity and length assessment for one conversation source."""

    ref: str
    source_family: str
    tier: str
    flags: tuple[str, ...]
    reasons: tuple[str, ...]
    total_messages: int
    user_messages: int
    effective_messages: int
    effective_user_messages: int
    is_grown: bool
    delta_messages: int | None
    context_messages: int
    raw_chars: int
    effective_chars: int
    est_tokens: int
    est_windows: int
    code_fences: int
    code_chars: int
    code_ratio: float
    max_msg_chars: int
    p90_msg_chars: int

    def recommended_route(
        self,
        *,
        split_routing: bool = False,
        default_provider: str | None = None,
        tier_routes: Mapping[str, str | Mapping[str, str]] | None = None,
    ) -> RouteDecision:
        return recommended_route(
            self,
            split_routing=split_routing,
            default_provider=default_provider,
            tier_routes=tier_routes,
        )

    def to_dict(
        self,
        *,
        include_route: bool = False,
        split_routing: bool = False,
        default_provider: str | None = None,
        tier_routes: Mapping[str, str | Mapping[str, str]] | None = None,
    ) -> dict[str, Any]:
        data: dict[str, Any] = {
            'ref': self.ref,
            'source_family': self.source_family,
            'tier': self.tier,
            'flags': list(self.flags),
            'reasons': list(self.reasons),
            'total_messages': self.total_messages,
            'user_messages': self.user_messages,
            'effective_messages': self.effective_messages,
            'effective_user_messages': self.effective_user_messages,
            'is_grown': self.is_grown,
            'delta_messages': self.delta_messages,
            'context_messages': self.context_messages,
            'raw_chars': self.raw_chars,
            'effective_chars': self.effective_chars,
            'est_tokens': self.est_tokens,
            'est_windows': self.est_windows,
            'code_fences': self.code_fences,
            'code_chars': self.code_chars,
            'code_ratio': self.code_ratio,
            'max_msg_chars': self.max_msg_chars,
            'p90_msg_chars': self.p90_msg_chars,
        }
        if include_route:
            data['recommended_route'] = self.recommended_route(
                split_routing=split_routing,
                default_provider=default_provider,
                tier_routes=tier_routes,
            ).to_dict()
        return data


def report_from_dict(data: Mapping[str, Any]) -> ComplexityReport:
    """Reconstruct a ComplexityReport from its `to_dict()` JSON representation."""
    return ComplexityReport(
        ref=str(data.get('ref') or ''),
        source_family=str(data.get('source_family') or 'other'),
        tier=str(data['tier']),
        flags=tuple(str(f) for f in (data.get('flags') or ())),
        reasons=tuple(str(r) for r in (data.get('reasons') or ())),
        total_messages=int(data['total_messages']),
        user_messages=int(data['user_messages']),
        effective_messages=int(data['effective_messages']),
        effective_user_messages=int(data['effective_user_messages']),
        is_grown=bool(data['is_grown']),
        delta_messages=None if data.get('delta_messages') is None else int(data['delta_messages']),
        context_messages=int(data.get('context_messages') or 0),
        raw_chars=int(data['raw_chars']),
        effective_chars=int(data['effective_chars']),
        est_tokens=int(data['est_tokens']),
        est_windows=int(data['est_windows']),
        code_fences=int(data['code_fences']),
        code_chars=int(data['code_chars']),
        code_ratio=float(data['code_ratio']),
        max_msg_chars=int(data['max_msg_chars']),
        p90_msg_chars=int(data['p90_msg_chars']),
    )


def infer_source_family(ref: str = '', kind: str = '', source_family: str | None = None) -> str:
    """Normalize a source ref/kind into a canonical family name."""
    if source_family:
        raw = source_family.strip().lower()
        alias = {
            'chatgpt': 'chatgpt-native',
            'chatgpt-export': 'chatgpt-native',
            'chatgpt-native': 'chatgpt-native',
            'claude': 'claude-web',
            'claude-export': 'claude-web',
            'claude-web': 'claude-web',
            'claude_code': 'claude-code',
            'claude-code': 'claude-code',
            'codex': 'codex',
            'antigravity': 'antigravity',
            'antigravity-remote': 'antigravity-remote',
            'antigravity_remote': 'antigravity-remote',
            'gemini-cli': 'gemini-cli',
            'gemini_cli': 'gemini-cli',
            'gemini': 'gemini-web',
            'gemini-web': 'gemini-web',
            'muse': 'muse-web',
            'muse-web': 'muse-web',
            'grok': 'grok-web',
            'grok-web': 'grok-web',
            'wary-workbench': 'wary-workbench',
            'wary_workbench': 'wary-workbench',
            'workbench': 'wary-workbench',
        }
        return alias.get(raw, raw if raw in SOURCE_FAMILIES else 'other')

    lowered_ref = (ref or '').strip().lower()
    prefix = lowered_ref.partition(':')[0] if ':' in lowered_ref else ''
    prefix_map = {
        'codex': 'codex',
        'claude-code': 'claude-code',
        'antigravity': 'antigravity',
        'antigravity-remote': 'antigravity-remote',
        'gemini-cli': 'gemini-cli',
        'gemini-web': 'gemini-web',
        'muse-web': 'muse-web',
        'grok-web': 'grok-web',
        'wary-workbench': 'wary-workbench',
        'chatgpt-native': 'chatgpt-native',
        'chatgpt-export': 'chatgpt-native',
        'claude-web': 'claude-web',
        'claude-export': 'claude-web',
    }
    if prefix in prefix_map:
        return prefix_map[prefix]
    # Also recognize sanitized run filenames from wary.extract.ingest:name() (':' -> '_')
    for key, family in prefix_map.items():
        if lowered_ref.startswith(f'{key}_'):
            return family

    lowered_kind = (kind or '').strip().lower()
    if 'claude code' in lowered_kind:
        return 'claude-code'
    if 'codex' in lowered_kind:
        return 'codex'
    if 'antigravity remote' in lowered_kind or 'antigravity chat' in lowered_kind:
        return 'antigravity-remote'
    if 'antigravity' in lowered_kind:
        return 'antigravity'
    if 'workbench' in lowered_kind:
        return 'wary-workbench'
    if 'gemini cli' in lowered_kind:
        return 'gemini-cli'
    if 'gemini' in lowered_kind:
        return 'gemini-web'
    if 'muse' in lowered_kind:
        return 'muse-web'
    if 'grok' in lowered_kind:
        return 'grok-web'
    if 'chatgpt' in lowered_kind:
        return 'chatgpt-native'
    if 'claude' in lowered_kind:
        return 'claude-web'
    return 'other'


def count_code_fences(text: str) -> tuple[int, int]:
    """Count closed triple-backtick code blocks and total fenced characters in `text`.

    Handles nested backtick fences (e.g. ``` inside ````), multi-line blocks, and
    single-line inline triple-backtick blocks, while ignoring unclosed prose mentions.
    """
    if not text or '```' not in text:
        return 0, 0
    fences = 0
    code_chars = 0
    in_fence_ticks = 0
    block_chars = 0
    for line in text.splitlines(keepends=True):
        stripped_eol = line.rstrip('\r\n')
        if in_fence_ticks:
            block_chars += len(line)
            close_match = _CLOSE_FENCE_RE.match(stripped_eol)
            if close_match and len(close_match.group(1)) >= in_fence_ticks:
                fences += 1
                code_chars += block_chars
                in_fence_ticks = 0
                block_chars = 0
            continue
        open_match = _OPEN_FENCE_RE.match(stripped_eol)
        if open_match:
            ticks = open_match.group(1)
            rest = open_match.group(2)
            if ticks in rest:
                inline = list(_INLINE_FENCE_RE.finditer(stripped_eol))
                if inline:
                    fences += len(inline)
                    code_chars += sum(len(m.group(0)) for m in inline)
                    continue
            if '`' not in rest:
                in_fence_ticks = len(ticks)
                block_chars = len(line)
                continue
        if '```' in stripped_eol:
            inline = list(_INLINE_FENCE_RE.finditer(stripped_eol))
            if inline:
                fences += len(inline)
                code_chars += sum(len(m.group(0)) for m in inline)
    return fences, min(code_chars, len(text))


def estimate_windows(messages: Sequence[Mapping[str, Any]], window_chars: int = WINDOW_CHARS) -> int:
    """Count consecutive message windows using the same greedy rule as `wary/extract/prepare.py:windows`."""
    if window_chars < 1:
        raise ValueError('window_chars must be positive')
    if not messages:
        return 0
    count = 1
    size = 0
    has_current = False
    for message in messages:
        length = len(str(message.get('text') or ''))
        if has_current and size + length > window_chars:
            count += 1
            size = 0
        size += length
        has_current = True
    return count


def _message_number(message: Mapping[str, Any], fallback_n: int) -> int:
    raw_n = message.get('n')
    if isinstance(raw_n, int) and not isinstance(raw_n, bool):
        return raw_n
    return fallback_n


def context_indices_for(
    messages: Sequence[Mapping[str, Any]],
    new_indices: Sequence[int],
    *,
    count: int = INCREMENT_CONTEXT_MESSAGES,
    chars: int = INCREMENT_CONTEXT_CHARS,
) -> list[int]:
    """Compute earlier context message numbers shown before `new_indices` (mirrors `wary/extract/increment.py:context_of`)."""
    if not new_indices:
        return []
    ordered_ns = [_message_number(m, idx) for idx, m in enumerate(messages, 1)]
    by_n = {n: str(m.get('text') or '') for n, m in zip(ordered_ns, messages)}
    first_new = min(new_indices)
    if first_new not in by_n:
        raise ValueError(f'Unknown message index in new_indices: {first_new}')
    first_pos = ordered_ns.index(first_new)
    picked: list[int] = []
    used = 0
    for pos in range(first_pos - 1, -1, -1):
        if len(picked) >= count:
            break
        n = ordered_ns[pos]
        size = len(by_n[n])
        if picked and used + size > chars:
            break
        picked.append(n)
        used += size
    return list(reversed(picked))


def _p90(values: Sequence[int]) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(0.90 * len(ordered)) - 1))
    return ordered[idx]


def _is_user_message(message: Mapping[str, Any], owner_roles: frozenset[str]) -> bool:
    role = str(message.get('role') or '').strip().lower()
    if role:
        return role in owner_roles
    speaker = str(message.get('speaker') or '').strip().lower()
    return bool(speaker) and speaker not in _ASSISTANT_SPEAKERS


def analyze_messages(
    messages: Sequence[Mapping[str, Any]],
    *,
    ref: str = '',
    kind: str = '',
    source_family: str | None = None,
    new_indices: Sequence[int] | None = None,
    context_indices: Sequence[int] | None = None,
    full_total_messages: int | None = None,
    full_user_messages: int | None = None,
    full_raw_chars: int | None = None,
    thresholds: ComplexityThresholds = DEFAULT_THRESHOLDS,
    window_chars: int | None = None,
    chars_per_token: float = CHARS_PER_TOKEN,
    owner_roles: frozenset[str] = DEFAULT_OWNER_ROLES,
) -> ComplexityReport:
    """Analyze a sequence of message dicts and return a deterministic ComplexityReport."""
    if chars_per_token <= 0:
        raise ValueError('chars_per_token must be positive')
    if window_chars is None:
        window_chars = owner.local_window_chars() if api_billing.local_enabled() else WINDOW_CHARS
    all_messages = list(messages)
    family = infer_source_family(ref=ref, kind=kind, source_family=source_family)
    ordered_ns = [_message_number(m, idx) for idx, m in enumerate(all_messages, 1)]
    by_n = dict(zip(ordered_ns, all_messages))
    if len(by_n) != len(ordered_ns):
        raise ValueError('Duplicate message numbers in messages sequence')

    slice_messages = len(all_messages)
    total_messages = max(slice_messages, int(full_total_messages)) if full_total_messages is not None else slice_messages
    slice_user_messages = sum(1 for m in all_messages if _is_user_message(m, owner_roles))
    user_messages = max(slice_user_messages, int(full_user_messages)) if full_user_messages is not None else slice_user_messages
    slice_raw_chars = sum(len(str(m.get('text') or '')) for m in all_messages)
    raw_chars = max(slice_raw_chars, int(full_raw_chars)) if full_raw_chars is not None else slice_raw_chars

    is_grown = False
    delta_messages: int | None = None
    ctx_ns: list[int] = []
    delta_chars = slice_raw_chars

    if new_indices is not None:
        unique_new = list(dict.fromkeys(int(n) for n in new_indices))
        unknown = [n for n in unique_new if n not in by_n]
        if unknown:
            raise ValueError(f'new_indices references unknown message number(s): {unknown}')
        if len(unique_new) < total_messages:
            is_grown = True
            delta_messages = len(unique_new)
            delta_chars = sum(len(str(by_n[n].get('text') or '')) for n in unique_new)
            if context_indices is not None:
                unique_ctx = list(dict.fromkeys(int(n) for n in context_indices))
                unknown_ctx = [n for n in unique_ctx if n not in by_n]
                if unknown_ctx:
                    raise ValueError(f'context_indices references unknown message number(s): {unknown_ctx}')
                new_set = set(unique_new)
                ctx_ns = [n for n in unique_ctx if n not in new_set]
            elif unique_new:
                ctx_ns = context_indices_for(all_messages, unique_new)
            selected_set = set(ctx_ns) | set(unique_new)
            effective_slice = [m for n, m in zip(ordered_ns, all_messages) if n in selected_set]
        else:
            effective_slice = all_messages
    else:
        effective_slice = all_messages

    effective_messages = len(effective_slice)
    effective_user_messages = sum(1 for m in effective_slice if _is_user_message(m, owner_roles))
    lengths = [len(str(m.get('text') or '')) for m in effective_slice]
    effective_chars = sum(lengths)
    est_tokens = round(effective_chars / chars_per_token) if effective_chars else 0
    est_windows = estimate_windows(effective_slice, window_chars=window_chars)

    code_fences = 0
    code_chars = 0
    for message in effective_slice:
        fences, chars = count_code_fences(str(message.get('text') or ''))
        code_fences += fences
        code_chars += chars
    code_ratio = round(code_chars / effective_chars, 4) if effective_chars else 0.0
    max_msg_chars = max(lengths, default=0)
    p90_msg_chars = _p90(lengths)

    is_coding = family in CODING_FAMILIES
    is_web = family in WEB_CHAT_FAMILIES

    flags: list[str] = []
    heavy_reasons: list[str] = []

    if est_windows > 1:
        flags.append('multi_window')
        heavy_reasons.append(f'multi_window: {est_windows} windows (> {window_chars:,} chars/window)')

    if effective_chars >= thresholds.heavy_min_chars or effective_messages >= thresholds.heavy_min_messages:
        flags.append('long_dialogue')
        if effective_chars >= thresholds.heavy_min_chars:
            heavy_reasons.append(f'long_dialogue: {effective_chars:,} effective chars >= {thresholds.heavy_min_chars:,}')
        if effective_messages >= thresholds.heavy_min_messages:
            heavy_reasons.append(
                f'long_dialogue: {effective_messages} effective messages >= {thresholds.heavy_min_messages}'
            )

    if max_msg_chars >= thresholds.heavy_max_msg_chars:
        flags.append('huge_message')
        heavy_reasons.append(f'huge_message: max message {max_msg_chars:,} chars >= {thresholds.heavy_max_msg_chars:,}')

    if code_fences >= thresholds.heavy_min_code_fences or (
        code_ratio >= thresholds.heavy_min_code_ratio and effective_chars >= thresholds.heavy_code_min_chars
    ):
        flags.append('high_code_density')
        if code_fences >= thresholds.heavy_min_code_fences:
            heavy_reasons.append(f'high_code_density: {code_fences} code fences >= {thresholds.heavy_min_code_fences}')
        else:
            heavy_reasons.append(
                f'high_code_density: code_ratio {code_ratio:.2f} >= {thresholds.heavy_min_code_ratio:.2f} '
                f'on {effective_chars:,} chars'
            )

    if is_coding:
        flags.append('coding_session')
        if (
            effective_messages >= thresholds.coding_heavy_min_messages
            or effective_chars >= thresholds.coding_heavy_min_chars
            or code_fences >= thresholds.coding_heavy_min_code_fences
        ):
            heavy_reasons.append(
                f'coding_session: {family} ({effective_messages} msgs, {effective_chars:,} chars, '
                f'{code_fences} code fences)'
            )

    small_delta = False
    if is_grown and delta_messages == 0:
        flags.append('empty_delta')
    elif (
        is_grown
        and delta_messages is not None
        and 0 < delta_messages <= thresholds.grown_small_delta_max_messages
        and delta_chars <= thresholds.grown_small_delta_max_chars
        and effective_chars <= thresholds.light_max_chars
    ):
        small_delta = True
        flags.append('grown_small_delta')

    if total_messages == 0:
        flags.append('empty_source')

    reasons: list[str]
    if heavy_reasons:
        tier = 'heavy'
        reasons = heavy_reasons
    elif effective_messages == 0:
        tier = 'light'
        reasons = ['empty_delta: no new messages to extract' if is_grown else 'empty_source: no messages']
    else:
        max_light_msgs = (
            thresholds.grown_light_max_effective_messages if small_delta else thresholds.light_max_messages
        )
        code_blocks_light = code_fences > thresholds.light_max_code_fences or (
            code_ratio >= thresholds.light_max_code_ratio and code_chars >= thresholds.light_code_ratio_min_chars
        )
        qualifies_light = (
            (thresholds.coding_allow_light or not is_coding)
            and effective_messages <= max_light_msgs
            and effective_chars <= thresholds.light_max_chars
            and not code_blocks_light
        )
        if qualifies_light:
            tier = 'light'
            if is_web and not is_grown:
                flags.append('short_web_chat')
                reasons = [f'short_web_chat: {effective_messages} msgs, {effective_chars:,} chars']
            elif small_delta:
                reasons = [
                    f'grown_small_delta: {delta_messages} new msgs ({delta_chars:,} chars), '
                    f'{effective_messages} effective msgs ({effective_chars:,} chars)'
                ]
            else:
                reasons = [f'light: {effective_messages} msgs, {effective_chars:,} chars']
        else:
            tier = 'standard'
            reasons = []
            if is_coding and not thresholds.coding_allow_light:
                reasons.append(f'coding_session: {family} below heavy triggers floors at standard')
            if effective_messages > max_light_msgs:
                reasons.append(f'messages: {effective_messages} > light cap {max_light_msgs}')
            if effective_chars > thresholds.light_max_chars:
                reasons.append(f'chars: {effective_chars:,} > light cap {thresholds.light_max_chars:,}')
            if code_blocks_light:
                reasons.append(f'code: {code_fences} fences, {code_chars:,} code chars ({code_ratio:.2f})')
            if not reasons:
                reasons.append('standard: within middle complexity band')

    return ComplexityReport(
        ref=ref,
        source_family=family,
        tier=tier,
        flags=tuple(flags),
        reasons=tuple(reasons),
        total_messages=total_messages,
        user_messages=user_messages,
        effective_messages=effective_messages,
        effective_user_messages=effective_user_messages,
        is_grown=is_grown,
        delta_messages=delta_messages,
        context_messages=len(ctx_ns),
        raw_chars=raw_chars,
        effective_chars=effective_chars,
        est_tokens=est_tokens,
        est_windows=est_windows,
        code_fences=code_fences,
        code_chars=code_chars,
        code_ratio=code_ratio,
        max_msg_chars=max_msg_chars,
        p90_msg_chars=p90_msg_chars,
    )


def _parse_plain_dialogue(raw_text: str) -> list[dict[str, Any]]:
    """Best-effort parse of plain `Speaker: text` dialogue blocks when structured messages are unavailable."""
    stripped = raw_text.strip()
    if not stripped:
        return []
    blocks = [chunk.strip() for chunk in re.split(r'\n\s*\n', stripped) if chunk.strip()]
    messages: list[dict[str, Any]] = []
    for block in blocks:
        match = _SPEAKER_LINE_RE.match(block)
        if match:
            speaker = match.group(1).strip()
            body = match.group(2).strip()
            role = 'assistant' if speaker.lower() in _ASSISTANT_SPEAKERS else 'user'
            messages.append({'role': role, 'speaker': speaker, 'text': body})
        elif messages:
            messages[-1]['text'] = f"{messages[-1]['text']}\n\n{block}"
        else:
            messages.append({'role': 'user', 'speaker': 'User', 'text': block})
    return messages


def _flat_export_messages(raw_messages: Sequence[Any]) -> list[dict[str, Any]]:
    """Extract visible user/assistant turns (including inline attachment text) from a flat chat-export list."""
    out: list[dict[str, Any]] = []
    for m in raw_messages:
        if not isinstance(m, Mapping):
            continue
        role = m.get('role')
        if role not in (None, 'user', 'assistant', 'owner', 'human'):
            continue
        text = str(m.get('text') or '').strip()
        parts = [text] if text else []
        for attachment in m.get('attachments') or ():
            if isinstance(attachment, Mapping) and isinstance(attachment.get('content'), str) and attachment['content'].strip():
                parts.append(attachment['content'].strip())
        combined = '\n\n'.join(parts)
        if not combined:
            continue
        row = dict(m)
        row['text'] = combined
        out.append(row)
    return out


def analyze_item(
    item: Mapping[str, Any],
    *,
    source_family: str | None = None,
    new_indices: Sequence[int] | None = None,
    context_indices: Sequence[int] | None = None,
    thresholds: ComplexityThresholds = DEFAULT_THRESHOLDS,
    window_chars: int | None = None,
    chars_per_token: float = CHARS_PER_TOKEN,
    owner_roles: frozenset[str] = DEFAULT_OWNER_ROLES,
) -> ComplexityReport:
    """Analyze a `projector.sources()` item dict or flat chat-export dict without modifying it."""
    ref = str(item.get('ref') or '')
    kind = str(item.get('kind') or '')

    if isinstance(item.get('conversation'), Mapping):
        conv = item['conversation']
        src = str(conv.get('source') or '')
        cid = str(conv.get('id') or '')
        if src == 'ChatGPT':
            ref = ref or (f'chatgpt-native:{cid}' if cid else '')
            kind = kind or 'ChatGPT chat'
        elif src == 'Claude':
            ref = ref or (f'claude-web:{cid}' if cid else '')
            kind = kind or 'Claude chat'
        elif src == 'Gemini':
            ref = ref or (f'gemini-web:{cid}' if cid else '')
            kind = kind or 'Gemini chat'
        elif src == 'Muse':
            ref = ref or (f'muse-web:{cid}' if cid else '')
            kind = kind or 'Muse chat'
        elif src == 'Grok':
            ref = ref or (f'grok-web:{cid}' if cid else '')
            kind = kind or 'Grok chat'
        elif src == 'Antigravity':
            ref = ref or (f'antigravity-remote:{cid}' if cid else '')
            kind = kind or 'Antigravity chat'

    messages: Sequence[Mapping[str, Any]]
    dialogue_fn = item.get('dialogue')
    if callable(dialogue_fn) and isinstance(item.get('raw'), str):
        messages = dialogue_fn(item['raw'])
    elif isinstance(item.get('messages'), list):
        messages = _flat_export_messages(item['messages'])
    elif isinstance(item.get('raw'), str):
        return analyze_source(
            item['raw'],
            ref=ref,
            kind=kind,
            source_family=source_family,
            new_indices=new_indices,
            context_indices=context_indices,
            thresholds=thresholds,
            window_chars=window_chars,
            chars_per_token=chars_per_token,
            owner_roles=owner_roles,
        )
    else:
        raise ValueError(f'Item {ref or "<unnamed>"} carries neither dialogue+raw nor a messages list')

    return analyze_messages(
        messages,
        ref=ref,
        kind=kind,
        source_family=source_family,
        new_indices=new_indices,
        context_indices=context_indices,
        thresholds=thresholds,
        window_chars=window_chars,
        chars_per_token=chars_per_token,
        owner_roles=owner_roles,
    )


def analyze_source(
    source: Sequence[Mapping[str, Any]] | Mapping[str, Any] | str | Path,
    *,
    ref: str = '',
    kind: str = '',
    source_family: str | None = None,
    new_indices: Sequence[int] | None = None,
    context_indices: Sequence[int] | None = None,
    thresholds: ComplexityThresholds = DEFAULT_THRESHOLDS,
    window_chars: int | None = None,
    chars_per_token: float = CHARS_PER_TOKEN,
    owner_roles: frozenset[str] = DEFAULT_OWNER_ROLES,
) -> ComplexityReport:
    """Unified entry point accepting a messages list, source item dict, JSON/raw dialogue string, or file Path."""
    if isinstance(source, Path):
        text = source.read_text(encoding='utf-8-sig')
        report = analyze_source(
            text,
            ref=ref,
            kind=kind,
            source_family=source_family,
            new_indices=new_indices,
            context_indices=context_indices,
            thresholds=thresholds,
            window_chars=window_chars,
            chars_per_token=chars_per_token,
            owner_roles=owner_roles,
        )
        if not report.ref:
            inferred_family = infer_source_family(ref=source.stem, kind=kind, source_family=source_family)
            if inferred_family != report.source_family and report.source_family == 'other':
                return analyze_source(
                    text,
                    ref=source.stem,
                    kind=kind,
                    source_family=source_family,
                    new_indices=new_indices,
                    context_indices=context_indices,
                    thresholds=thresholds,
                    window_chars=window_chars,
                    chars_per_token=chars_per_token,
                    owner_roles=owner_roles,
                )
            return ComplexityReport(**{**report.__dict__, 'ref': source.stem})
        return report
    if isinstance(source, Mapping):
        merged = dict(source)
        if ref and not merged.get('ref'):
            merged['ref'] = ref
        if kind and not merged.get('kind'):
            merged['kind'] = kind
        return analyze_item(
            merged,
            source_family=source_family,
            new_indices=new_indices,
            context_indices=context_indices,
            thresholds=thresholds,
            window_chars=window_chars,
            chars_per_token=chars_per_token,
            owner_roles=owner_roles,
        )
    if isinstance(source, str):
        trimmed = source.lstrip()
        if trimmed.startswith(('[', '{')):
            try:
                parsed = json.loads(trimmed)
            except ValueError:
                parsed = None
            if isinstance(parsed, list):
                return analyze_messages(
                    parsed,
                    ref=ref,
                    kind=kind,
                    source_family=source_family,
                    new_indices=new_indices,
                    context_indices=context_indices,
                    thresholds=thresholds,
                    window_chars=window_chars,
                    chars_per_token=chars_per_token,
                    owner_roles=owner_roles,
                )
            if isinstance(parsed, Mapping):
                return analyze_source(
                    parsed,
                    ref=ref,
                    kind=kind,
                    source_family=source_family,
                    new_indices=new_indices,
                    context_indices=context_indices,
                    thresholds=thresholds,
                    window_chars=window_chars,
                    chars_per_token=chars_per_token,
                    owner_roles=owner_roles,
                )
        return analyze_messages(
            _parse_plain_dialogue(source),
            ref=ref,
            kind=kind,
            source_family=source_family,
            new_indices=new_indices,
            context_indices=context_indices,
            thresholds=thresholds,
            window_chars=window_chars,
            chars_per_token=chars_per_token,
            owner_roles=owner_roles,
        )
    return analyze_messages(
        source,
        ref=ref,
        kind=kind,
        source_family=source_family,
        new_indices=new_indices,
        context_indices=context_indices,
        thresholds=thresholds,
        window_chars=window_chars,
        chars_per_token=chars_per_token,
        owner_roles=owner_roles,
    )


def default_split_provider(tier: str, provider: str | None = None) -> str:
    active = provider or owner.active_provider()
    if PRIVATE_SESSION_ADAPTER and active in (None, 'antigravity'):
        return 'openai' if tier == 'light' else 'antigravity'
    return active or 'openai'


def validate_provider(provider: str) -> None:
    # Producer names also identify per-provider ledger files.
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]*', provider):
        raise ValueError(f'Invalid extraction provider name {provider!r}')
    api_billing.check_route(None, provider=provider)


def _normalize_lane(spec: str | Mapping[str, str], fallback_provider: str) -> dict[str, str]:
    settings = {'provider': spec} if isinstance(spec, str) else spec
    provider = str(settings.get('provider') or fallback_provider).strip().lower()
    validate_provider(provider)
    lane = {'provider': provider}
    for field, default in DEFAULT_CLOUD_MODELS.items():
        role = field.removesuffix('_model')
        lane[field] = str(settings.get(field) or owner.role_model(role, field.upper(), default, provider=provider))
    return lane


def recommended_route(
    report_or_tier: ComplexityReport | str,
    *,
    split_routing: bool = False,
    default_provider: str | None = None,
    tier_routes: Mapping[str, str | Mapping[str, str]] | None = None,
) -> RouteDecision:
    """Map a complexity report or tier to its configured extraction provider and model lane.

    When `split_routing` is False (default), every tier routes to `default_provider`.
    When `split_routing` is True, `tier_routes` overrides the configured provider by tier.
    The private Antigravity adapter preserves its original default split when installed.
    """
    tier = report_or_tier.tier if isinstance(report_or_tier, ComplexityReport) else str(report_or_tier).strip().lower()
    if tier not in TIER_ORDER:
        raise ValueError(f'Unknown complexity tier {tier!r}; expected one of {TIERS}')
    chosen = (default_provider or owner.active_provider() or '').strip().lower()
    base_provider = chosen or 'openai'

    if not split_routing:
        lane = _normalize_lane(base_provider, base_provider)
        if tier_routes and tier in tier_routes:
            override = _normalize_lane(tier_routes[tier], base_provider)
            if override['provider'] == base_provider:
                lane = override
        return RouteDecision(
            provider=lane['provider'],
            extract_model=lane['extract_model'],
            standing_model=lane['standing_model'],
            open_model=lane['open_model'],
            tier=tier,
            split_routing=False,
            reason=f'single-provider mode ({base_provider})',
        )

    effective_spec: str | Mapping[str, str] = (
        tier_routes[tier] if tier_routes and tier in tier_routes else default_split_provider(tier, chosen or None)
    )
    lane = _normalize_lane(effective_spec, base_provider)
    return RouteDecision(
        provider=lane['provider'],
        extract_model=lane['extract_model'],
        standing_model=lane['standing_model'],
        open_model=lane['open_model'],
        tier=tier,
        split_routing=True,
        reason=f'split-routing tier={tier} -> {lane["provider"]}',
    )


def parse_tier_filter(spec: str | Iterable[str] | None) -> tuple[str, ...]:
    """Parse `--complexity light,standard,heavy` (or an iterable) into canonical unique tiers."""
    if spec is None:
        return TIERS
    raw_items = [part.strip().lower() for part in spec.split(',')] if isinstance(spec, str) else [
        str(part).strip().lower() for part in spec
    ]
    items = [item for item in raw_items if item]
    if not items:
        raise ValueError(f'Complexity filter cannot be empty; expected a subset of {TIERS}')
    unknown = [item for item in items if item not in TIER_ORDER]
    if unknown:
        raise ValueError(f'Unknown complexity tier(s): {", ".join(unknown)}; expected a subset of {", ".join(TIERS)}')
    return tuple(sorted(set(items), key=TIER_ORDER.__getitem__))


def summarize_reports(
    reports: Iterable[ComplexityReport],
    *,
    split_routing: bool = False,
    default_provider: str | None = None,
    tier_routes: Mapping[str, str | Mapping[str, str]] | None = None,
) -> dict[str, Any]:
    """Aggregate complexity counts, size totals, flag frequencies, and routed provider counts."""
    items = list(reports)
    by_tier = {tier: 0 for tier in TIERS}
    by_family: Counter[str] = Counter()
    by_flag: Counter[str] = Counter()
    by_provider: Counter[str] = Counter()
    for report in items:
        by_tier[report.tier] += 1
        by_family[report.source_family] += 1
        for flag in report.flags:
            by_flag[flag] += 1
        route = recommended_route(
            report,
            split_routing=split_routing,
            default_provider=default_provider,
            tier_routes=tier_routes,
        )
        by_provider[route.provider] += 1
    return {
        'total_sources': len(items),
        'by_tier': by_tier,
        'by_family': dict(sorted(by_family.items())),
        'by_flag': dict(sorted(by_flag.items())),
        'by_provider': dict(sorted(by_provider.items())),
        'total_messages': sum(r.total_messages for r in items),
        'effective_messages': sum(r.effective_messages for r in items),
        'effective_chars': sum(r.effective_chars for r in items),
        'est_tokens': sum(r.est_tokens for r in items),
        'est_windows': sum(r.est_windows for r in items),
        'multi_window_sources': sum(1 for r in items if r.est_windows > 1),
        'grown_sources': sum(1 for r in items if r.is_grown),
    }


def _main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='Inspect deterministic complexity/length tiers for conversation JSON files.')
    ap.add_argument('paths', nargs='+', type=Path, help='prepared message JSON files, chat-export JSON files, or directories')
    ap.add_argument('--split-routing', action='store_true', help='show split-routing provider assignments')
    ap.add_argument('--zero-dollar', action='store_true', help='show the nightly zero-dollar routes')
    ap.add_argument('--default-provider', help='provider name (defaults to the configured inference route)')
    ap.add_argument('--summary-only', action='store_true', help='print only the aggregate summary JSON')
    args = ap.parse_args(argv)

    files: list[Path] = []
    for path in args.paths:
        if path.is_dir():
            files.extend(sorted(p for p in path.rglob('*.json') if not p.name.endswith(('.new.json', '.source-pin.json'))))
        else:
            files.append(path)

    reports = [analyze_source(path) for path in files]
    split_routing = args.split_routing or args.zero_dollar
    tier_routes = ZERO_DOLLAR_ROUTES if args.zero_dollar else None
    if not args.summary_only:
        for report in reports:
            print(json.dumps(
                report.to_dict(include_route=True, split_routing=split_routing, default_provider=args.default_provider,
                               tier_routes=tier_routes),
                ensure_ascii=False,
            ))
    summary = summarize_reports(
        reports,
        split_routing=split_routing,
        default_provider=args.default_provider,
        tier_routes=tier_routes,
    )
    print(json.dumps({'summary': summary}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(_main())
