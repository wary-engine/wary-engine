"""Owner-parameterized floor splitter and structural speaker-gating renderer.

Separates owner-authored text inside a user turn from attached material,
quoted third-party emails/threads, blockquotes, and pasted assistant excerpts
using configured owner identity (`owner.owner_name()`, `owner.owner_aliases()`),
with zero hardcoded personal names or organization strings.
"""
from __future__ import annotations

import re

from wary.extract import evidence_spans
from wary.intake import owner

_ATTACH_BEGIN_RE = re.compile(r'^\s*\[BEGIN ATTACHED MATERIAL:[^\]]*\]\s*$')
_ATTACH_END_RE = re.compile(r'^\s*\[END ATTACHED MATERIAL\]\s*$')
_HEADER_RE = re.compile(r'^(From|Sent|Date|To|Cc|Subject)\s*:\s*(.*)$', re.IGNORECASE)
_SPEAKER_LABEL_RE = re.compile(r'^([A-Za-z][A-Za-z0-9 ._/\-]{0,38})\s*:\s+\S')
_ASSISTANT_LABELS = frozenset({
    'assistant', 'chatgpt', 'claude', 'codex', 'gemini', 'muse', 'grok', 'antigravity', 'copilot', 'bot', 'ai',
})
_BLOCKQUOTE_RE = re.compile(r'^\s*>')
_DIVIDER_RE = re.compile(r'^\s*[-_=*]{3,}\s*$')
_ORIGINAL_MSG_RE = re.compile(r'^\s*-{2,}\s*(?:Original Message|Forwarded message)\s*-{2,}\s*$', re.IGNORECASE)
_ANTIGRAVITY_QUOTE_RE = re.compile(
    r'^\s*@\[[^\]]+\]\s+is\s+a\s+\[(?:Text Block|Quote)\]\s*:\s*$',
    re.IGNORECASE,
)


def _is_owner_label(label: str) -> bool:
    clean = (label or '').strip()
    if not clean:
        return False
    if owner.is_owner_name(clean) or owner.is_owner_role(clean):
        return True
    low = clean.lower()
    if low in ('human', 'me'):
        return True
    aliases = {a.strip().lower() for a in owner.owner_aliases() if a and a.strip()}
    if low in aliases:
        return True
    # Match "Name <email>" email header forms against owner display name / aliases.
    for alias in aliases | {owner.owner_name().strip().lower()}:
        if alias and len(alias) >= 3 and re.search(rf'(?<![A-Za-z0-9]){re.escape(alias)}(?![A-Za-z0-9])', low):
            return True
    return False


def _is_assistant_label(label: str) -> bool:
    low = (label or '').strip().lower()
    if low in _ASSISTANT_LABELS:
        return True
    for key, values in owner.assistant_aliases().items():
        if low == key.lower() or low in {v.lower() for v in values}:
            return True
    return False


def split(text: str) -> list[dict]:
    """Split user-turn text into contiguous floor segments with exact character offsets.

    Each segment is `{"start": int, "end": int, "holder": "owner"|"attached"|"third_party", "reason": str, "text": str}`.
    """
    if not text:
        return []
    lines = text.splitlines(keepends=True)
    raw_segs: list[dict] = []
    offset = 0
    in_attached = False
    in_forwarded = False
    in_antigravity_quote = False
    header_run = 0
    header_saw_dated_or_from = False
    header_saw_owner_from = False
    current_holder = 'owner'
    current_reason = 'user_turn'

    for line in lines:
        start = offset
        end = offset + len(line)
        offset = end
        stripped = line.strip()

        if _ATTACH_BEGIN_RE.match(stripped):
            in_attached = True
            holder, reason = 'attached', 'attached_material'
        elif in_attached:
            holder, reason = 'attached', 'attached_material'
            if _ATTACH_END_RE.match(stripped):
                in_attached = False
        elif in_antigravity_quote or _ANTIGRAVITY_QUOTE_RE.match(stripped):
            in_antigravity_quote = True
            holder, reason = 'third_party', 'antigravity_quote'
        elif _ORIGINAL_MSG_RE.match(stripped):
            in_forwarded = True
            header_run = 0
            header_saw_dated_or_from = False
            header_saw_owner_from = False
            current_holder, current_reason = 'third_party', 'forwarded_header'
            holder, reason = current_holder, current_reason
        elif _BLOCKQUOTE_RE.match(line):
            holder, reason = 'third_party', 'blockquote'
        else:
            hm = _HEADER_RE.match(stripped)
            if hm:
                key, val = hm.group(1).lower(), hm.group(2).strip()
                header_run += 1
                if key in ('sent', 'date'):
                    header_saw_dated_or_from = True
                if key == 'from' and not _is_owner_label(val):
                    in_forwarded = True
                    header_saw_dated_or_from = True
                    header_saw_owner_from = False
                    current_holder, current_reason = 'third_party', 'email_from_other'
                elif key == 'from' and _is_owner_label(val):
                    in_forwarded = False
                    header_saw_dated_or_from = False
                    header_saw_owner_from = True
                    current_holder, current_reason = 'owner', 'email_from_owner'
                elif header_run >= 2 and header_saw_dated_or_from and not in_forwarded and not header_saw_owner_from:
                    in_forwarded = True
                    current_holder, current_reason = 'third_party', 'email_header_block'
                holder, reason = current_holder, current_reason
            else:
                header_run = 0
                header_saw_dated_or_from = False
                header_saw_owner_from = False
                if not stripped:
                    holder, reason = current_holder, current_reason
                elif _DIVIDER_RE.match(stripped):
                    in_forwarded = False
                    current_holder, current_reason = 'owner', 'after_divider'
                    holder, reason = current_holder, current_reason
                else:
                    sm = _SPEAKER_LABEL_RE.match(stripped)
                    if sm:
                        label = sm.group(1).strip()
                        if _is_owner_label(label):
                            in_forwarded = False
                            current_holder, current_reason = 'owner', 'owner_speaker_label'
                        elif _is_assistant_label(label):
                            current_holder, current_reason = 'third_party', 'pasted_assistant'
                        elif in_forwarded:
                            current_holder, current_reason = 'third_party', 'forwarded_body'
                    holder, reason = ('third_party', 'forwarded_body') if in_forwarded else (current_holder, current_reason)

        if raw_segs and raw_segs[-1]['holder'] == holder and raw_segs[-1]['reason'] == reason:
            raw_segs[-1]['end'] = end
        else:
            raw_segs.append({
                'start': start,
                'end': end,
                'holder': holder,
                'reason': reason,
            })
    for seg in raw_segs:
        seg['text'] = text[seg['start']:seg['end']]
    return raw_segs


def holder_at(
    message: dict,
    start: int,
    end: int,
    *,
    _segs: list[dict] | None = None,
    _regions: list[tuple[int, int, str]] | None = None,
) -> str:
    """Return floor holder ('owner', 'assistant', 'attached', 'third_party', 'mixed') for [start, end]."""
    role = (message.get('role') or '').strip().lower()
    if role != 'user':
        return 'assistant' if role == 'assistant' else 'third_party'
    text = message.get('text') or ''
    if start < 0 or end <= start or end > len(text):
        return 'unknown'
    origin = (
        evidence_spans._range_origin(_regions, start, end)
        if _regions is not None
        else evidence_spans.range_origin(message, start, end)
    )
    if origin != 'speaker':
        return 'attached' if origin == 'attachment' else origin
    segs = _segs if _segs is not None else split(text)
    holders = {
        seg['holder']
        for seg in segs
        if seg['end'] > start and seg['start'] < end and seg['text'].strip()
    }
    if not holders:
        return 'owner'
    return next(iter(holders)) if len(holders) == 1 else 'mixed'


def check_owner_floor(message: dict, evidence: dict) -> tuple[bool, str]:
    """Check whether materialized evidence sits strictly inside owner-authored floor text."""
    role = (message.get('role') or '').strip().lower()
    if role != 'user':
        return False, f'non_user_role:{role or "unknown"}'
    text = message.get('text') or ''
    bounds = evidence.get('evidence_range')
    if isinstance(bounds, list) and len(bounds) == 2 and all(isinstance(x, int) for x in bounds):
        start, end = bounds
    else:
        quote = evidence.get('quote') or ''
        if not quote or quote not in text:
            return False, 'quote_not_located'
        start = text.index(quote)
        end = start + len(quote)
    holder = holder_at(message, start, end)
    return (holder == 'owner'), holder


def render_gated(
    messages: list[dict],
    *,
    owner_only: bool = True,
    compact_assistant: bool = False,
    asst_head: int = 300,
    asst_tail: int = 200,
) -> str:
    """Render conversation with structural speaker gating for span selection.

    When `owner_only=True`, numbered `[n.i]` span IDs appear ONLY on owner-floor
    segments of user turns; assistant turns and pasted/attached third-party blocks
    are rendered unnumbered with `[context only — do not cite]`. When
    `compact_assistant=True` alongside `owner_only=True`, long non-user turns are
    trimmed to head/tail context excerpts while every owner-floor span stays verbatim.

    When `owner_only=False` (e.g. DELIVERABLE), both owner-floor user spans and
    assistant speaker spans receive numbered `[n.i]` IDs while attached/third-party
    blocks inside user turns remain unnumbered context.
    """
    blocks: list[str] = []
    for message in messages:
        num = message['n']
        role = (message.get('role') or '').strip().lower()
        header = f"[{num}] {message.get('at') or ''} {message.get('speaker') or ''} ({role})"
        text = message.get('text') or ''
        if owner_only and role != 'user':
            if compact_assistant and len(text) > asst_head + asst_tail + 40:
                omitted = len(text) - asst_head - asst_tail
                shown = (
                    f'{text[:asst_head].rstrip()}\n'
                    f'[... {omitted} chars assistant output omitted ...]\n'
                    f'{text[-asst_tail:].lstrip()}'
                )
            else:
                shown = text
            blocks.append(f'{header} [context only — do not cite]\n{shown}')
            continue
        spans = evidence_spans.units(text)
        lines: list[str] = [header]
        msg_segs = split(text) if role == 'user' else None
        msg_regions = evidence_spans._regions(message) if role == 'user' else None
        for idx, (start, end) in enumerate(spans, 1):
            piece = text[start:end]
            holder = holder_at(message, start, end, _segs=msg_segs, _regions=msg_regions)
            citable = (holder == 'owner') if owner_only else (holder in ('owner', 'assistant'))
            if citable:
                lines.append(f'[{num}.{idx}] {piece}')
            else:
                lines.append(f'[context only — do not cite] {piece}')
        blocks.append('\n'.join(lines))
    return '\n\n'.join(blocks)


def render_compact_owner_chat(
    messages: list[dict],
    *,
    asst_head: int = 300,
    asst_tail: int = 200,
) -> str:
    """Render a whole conversation with 100% verbatim owner-floor `[n.i]` spans and compact assistant excerpts."""
    return render_gated(
        messages,
        owner_only=True,
        compact_assistant=True,
        asst_head=asst_head,
        asst_tail=asst_tail,
    )
