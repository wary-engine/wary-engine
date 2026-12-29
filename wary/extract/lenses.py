"""Clean-room declarative lens engine for focused extraction passes (`DELIVERABLE`, `WORLD`, `PROJECT`, `STATE`, `RESONANCE`).

Replaces ad-hoc duplicated side-pass runners with one small `LensSpec` engine built
directly on V1's shared primitives (`evidence_spans`, `floor_spans`, `owner`).

Config gating:
- `extract.lenses` defaults to `[]` (OFF) so V1 Core stays lean and unchanged unless opted in.
- Opt in via `wary.yaml` (`extract.lenses: [deliverable, world, project, state, resonance]`), `WARY_LENSES`, or explicit
  `--lenses` on `wary ingest-live prepare`.
- Prompts carry explicit `wording_reviewed` flags so unreviewed wording stays visible for
  owner sign-off before any production model run.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Callable
from urllib.parse import unquote as _url_unquote, urlsplit as _urlsplit
import uuid

if not __package__:
    _pkg_parent = str(Path(__file__).resolve().parents[2])
    if _pkg_parent not in sys.path:
        sys.path.insert(0, _pkg_parent)

from wary.extract import evidence_spans
from wary.extract import floor_spans
from wary.intake import owner

_SPAN_PART_SPLIT_RE = re.compile(r'\s*,\s*')
_WORLD_CATEGORY_WORDS: frozenset[str] = frozenset({
    'device', 'service', 'possession', 'software', 'item', 'thing', 'hardware', 'plan',
})
# Hardware/manufacturer brand tokens guarded against pretrained-prior hallucination
# (e.g. expanding "My x14 arrived" to "Lenovo X14" when "lenovo" never appeared in the chat).
_WORLD_BRAND_TOKENS: frozenset[str] = frozenset({
    'lenovo', 'asus', 'apple', 'dell', 'hp', 'samsung', 'google', 'motorola', 'sony',
    'microsoft', 'acer', 'msi', 'lg', 'ubiquiti', 'garmin', 'ulefone', 'nokia', 'oneplus',
    'xiaomi', 'huawei', 'netgear', 'arris', 'wouxun', 'baofeng', 'bosch', 'makita',
    'dewalt', 'milwaukee', 'honda', 'toyota', 'ford', 'subaru', 'canon', 'nikon',
    'bose', 'sonos', 'dyson', 'synology', 'framework',
})
_WORLD_TOKEN_RE = re.compile(r'[a-z0-9]+')


def _unstated_world_brands(item_name: str, messages: list[dict]) -> list[str]:
    """Return known brand tokens in `item_name` that never appear anywhere in `messages`."""
    item_tokens = set(_WORLD_TOKEN_RE.findall(item_name.casefold()))
    present_brands = sorted(item_tokens & _WORLD_BRAND_TOKENS)
    if not present_brands:
        return []
    corpus = '\n'.join(str(m.get('text') or '') for m in messages).casefold()
    corpus_tokens = set(_WORLD_TOKEN_RE.findall(corpus))
    missing: list[str] = []
    for brand in present_brands:
        if len(brand) <= 3:
            if brand not in corpus_tokens:
                missing.append(brand)
        elif brand not in corpus_tokens and brand not in corpus:
            missing.append(brand)
    return missing


_STATE_GENERIC_SUBJECTS: frozenset[str] = frozenset({
    'status', 'state', 'update', 'event', 'metric', 'milestone', 'schedule', 'fact', 'item', 'thing',
})
STATE_EVENT_KINDS: tuple[str, ...] = ('status', 'milestone', 'metric', 'schedule')
STATE_SUBJECT_TYPES: tuple[str, ...] = (
    'Project', 'Software', 'Device', 'Service', 'Event',
    'Organization', 'Person', 'Location', 'Artifact', 'Possession', 'Topic',
)
_RESONANCE_GENERIC_SUBJECTS: frozenset[str] = frozenset({
    'assistant', 'ai', 'model', 'bot', 'response', 'reply', 'message', 'answer',
    'praise', 'resonance', 'reaction', 'compliment', 'output', 'idea', 'thing', 'item',
    'good', 'win', 'work', 'chat', 'conversation',
})
RESONANCE_SUBJECT_TYPES: tuple[str, ...] = (
    'Topic', 'Artifact', 'Project', 'Software', 'Device', 'Service',
    'Event', 'Organization', 'Person', 'Location', 'Possession',
)
_RESONANCE_QUOTE_LINE_RE = re.compile(r'^\s*>\s?')
_RESONANCE_AT_HEADER_RE = re.compile(
    r'^\s*@\[[^\]]+\]\s+is\s+a\s+\[(?:Text Block|Quote)\]\s*:\s*$',
    re.IGNORECASE,
)
LOCAL_COMPACT_WINDOW_CHARS = 65_000
CLOUD_COMPACT_WINDOW_CHARS = 140_000
LOCAL_WORLD_MAX_TOKENS = 16_384
LOCAL_LENS_MAX_TOKENS = 8_192
CLOUD_LENS_MAX_TOKENS = 8_192

# Universal generic basenames that lose artifact identity if stripped of parent path context.
_GENERIC_DELIVERABLE_BASENAMES: frozenset[str] = frozenset({
    'readme.md', 'readme.txt', 'readme.rst', 'readme',
    'index.html', 'index.htm', 'index.js', 'index.ts', 'index.tsx', 'index.jsx', 'index.py', 'index.md',
    'skill.md', 'report.md', 'summary.md', 'handoff.md', 'notes.md', 'changelog.md', 'todo.md', 'plan.md',
    'manifest.json', 'package.json', 'package-lock.json', 'tsconfig.json', 'pyproject.toml', 'setup.py',
    'setup.cfg', 'cargo.toml', 'go.mod', 'makefile', 'dockerfile', 'docker-compose.yml', 'docker-compose.yaml',
    'requirements.txt', 'license', 'license.md', '.env', '.gitignore',
    'config.json', 'config.yaml', 'config.yml', 'config.toml', 'settings.json', 'status.json',
    'skills.json', 'plugin.json', 'hooks.json', 'mcp_config.json',
    '__init__.py', 'init.py', '__main__.py', 'main.py', 'app.py', 'server.py', 'cli.py', 'run.py', 'utils.py',
    'test.py', 'tests.py', 'schema.json', 'results.json', 'output.json', 'data.json', 'metadata.json',
})

# Generic container directories that should walk one parent higher when qualifying a generic filename/dir.
_GENERIC_PARENT_DIRS: frozenset[str] = frozenset({
    'src', 'lib', 'app', 'pkg', 'bin', 'docs', 'doc', 'config', 'conf',
    'data', 'runs', 'reports', 'backups', 'outputs', 'output', 'scripts',
    'tests', 'test', 'assets', 'static', 'public', 'dist', 'build', 'skills',
})

_DRIVE_OR_TILDE_RE = re.compile(r'^(?:[A-Za-z]:|~)$')
_FILE_URI_RE = re.compile(r'^file://', re.IGNORECASE)
_URL_SCHEME_RE = re.compile(r'^[A-Za-z][A-Za-z0-9+.-]*://')
_TRAILING_PAREN_RE = re.compile(r'^(?P<head>.+?)\s+(?P<paren>\([^()]*\))$')
_TRAILING_EMDASH_FILELIST_RE = re.compile(r'^(?P<head>.+)\s+[—–]\s+(?P<tail>[^—–]+)$')
_TRAILING_HYPHEN_FILELIST_RE = re.compile(r'^(?P<head>.+)\s+-\s+(?P<tail>(?:(?![—–]|\s+-\s+).)+)$')
_COMMON_FILE_EXT_RE = re.compile(
    r'\.(?:md|txt|rst|py|js|ts|tsx|jsx|json|jsonl|yaml|yml|toml|html|htm|css|ps1|sh|bat|cmd|csv|tsv|sql|xml|pdf|docx|xlsx|pptx|zip|tar|gz|log|ini|cfg)$',
    re.IGNORECASE,
)


def _split_top_level_compound(text: str) -> list[tuple[str, str]]:
    """Split a compound deliverable ref on top-level separators without splitting inside `(...)` or `{...}`."""
    parts: list[tuple[str, str]] = []
    buf: list[str] = []
    paren_depth = 0
    brace_depth = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == '(':
            paren_depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ')':
            paren_depth = max(0, paren_depth - 1)
            buf.append(ch)
            i += 1
            continue
        if ch == '{':
            brace_depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == '}':
            brace_depth = max(0, brace_depth - 1)
            buf.append(ch)
            i += 1
            continue
        if paren_depth == 0 and brace_depth == 0:
            matched_sep = ''
            for sep in (', ', '; ', ' + ', ' & ', ' / '):
                if text.startswith(sep, i):
                    matched_sep = sep
                    break
            if matched_sep:
                parts.append((''.join(buf).strip(), matched_sep))
                buf = []
                i += len(matched_sep)
                continue
        buf.append(ch)
        i += 1
    parts.append((''.join(buf).strip(), ''))
    return parts


def _shorten_single_deliverable_path(token: str) -> str:
    """Shorten a single filesystem path to a clean Artifact subject, preserving context for generic basenames."""
    text = token.strip()
    if not text:
        return text
    if _FILE_URI_RE.match(text):
        try:
            parsed = _urlsplit(text)
        except ValueError:
            return text
        decoded_path = _url_unquote(parsed.path or '')
        netloc = _url_unquote(parsed.netloc or '')
        if netloc and netloc.lower() != 'localhost':
            tail = decoded_path.lstrip('/')
            decoded_path = f'{netloc}/{tail}' if tail else netloc
        else:
            decoded_path = re.sub(r'^/([A-Za-z]:)', r'\1', decoded_path)
        if not decoded_path.strip('/'):
            return text
        text = decoded_path
    elif _URL_SCHEME_RE.match(text):
        return text

    # Preserve a trailing parenthetical qualifier only when the path sits outside the parentheses.
    trailing_paren = ''
    m = _TRAILING_PAREN_RE.match(text)
    if m:
        head = m.group('head').strip()
        if '/' not in head and '\\' not in head:
            # Slashes occur only inside the parenthetical (e.g. "foo (global ~/.agents/skills)") -> leave intact.
            return text
        text = head
        trailing_paren = ' ' + m.group('paren').strip()

    if '/' not in text and '\\' not in text:
        return token.strip()

    had_trailing_slash = text.endswith(('/', '\\'))
    norm = text.replace('\\', '/').rstrip('/')
    if not norm:
        return token.strip()

    raw_parts = [seg.strip() for seg in norm.split('/') if seg.strip() and seg.strip() != '.']
    if not raw_parts:
        return token.strip()

    # If a non-final segment ends with a common file extension (e.g. "README.md/learning README/Foo.md"),
    # the slashes are prose item separators rather than a directory hierarchy -> keep intact.
    if any(_COMMON_FILE_EXT_RE.search(seg) for seg in raw_parts[:-1]):
        return token.strip()

    # Reject unbalanced parentheses or invalid colons in path segments (outside a leading Windows drive).
    for idx, seg in enumerate(raw_parts):
        if seg.count('(') != seg.count(')'):
            return token.strip()
        if ':' in seg and not (idx == 0 and _DRIVE_OR_TILDE_RE.match(seg)):
            return token.strip()

    usable = [seg for seg in raw_parts if not _DRIVE_OR_TILDE_RE.match(seg)]
    if not usable:
        return norm + trailing_paren

    base = usable[-1]
    base_low = base.lower()
    needs_context = (
        base_low in _GENERIC_DELIVERABLE_BASENAMES
        or (had_trailing_slash and base_low in _GENERIC_PARENT_DIRS)
        or ('{' in base and '}' in base)
    )
    if not needs_context:
        return base + trailing_paren

    collected = [base]
    for seg in reversed(usable[:-1]):
        if seg == '..':
            break
        collected.append(seg)
        if seg.lower() not in _GENERIC_PARENT_DIRS or len(collected) >= 3:
            break
    return '/'.join(reversed(collected)) + trailing_paren


def _trim_bloated_dash_filelist(text: str) -> str:
    """Strip an oversized trailing dash-separated file list before compound splitting/path shortening."""
    if len(text) <= 80:
        return text
    result = text
    trimmed_dash_list = False
    for pattern in (_TRAILING_EMDASH_FILELIST_RE, _TRAILING_HYPHEN_FILELIST_RE):
        dash_match = pattern.match(result)
        if not dash_match:
            continue
        head = dash_match.group('head').strip()
        tail = dash_match.group('tail').strip()
        if len(head) >= 8 and tail.count(',') >= 2:
            result = head
            trimmed_dash_list = True
            break
    if trimmed_dash_list:
        paren_match = _TRAILING_PAREN_RE.match(result)
        if paren_match:
            head = paren_match.group('head').strip()
            paren = paren_match.group('paren').strip()
            inner = paren[1:-1].strip()
            if len(head) >= 8 and (
                inner.lower().startswith(('merged ', 'isolated ', 'commit '))
                or ',' in inner or ';' in inner or len(paren) > 30
            ):
                result = head
    return result


def _trim_bloated_trailing_paren(subject: str) -> str:
    """Drop an oversized trailing parenthetical file-list dump while artifact_ref keeps the full ref."""
    if len(subject) <= 80:
        return subject
    paren_match = _TRAILING_PAREN_RE.match(subject)
    if paren_match:
        head = paren_match.group('head').strip()
        paren = paren_match.group('paren').strip()
        inner = paren[1:-1].strip()
        if len(head) >= 8 and (',' in inner or ';' in inner or ' + ' in inner or len(paren) > 30):
            return head
    return subject


def _deliverable_subject(ref_text: str) -> str:
    """Derive a clean, disambiguated Artifact subject from a deliverable `ref`."""
    cleaned = ' '.join(str(ref_text or '').split()).strip()
    if not cleaned:
        return ''
    trimmed = _trim_bloated_dash_filelist(cleaned)
    parts = _split_top_level_compound(trimmed)
    if len(parts) == 1:
        result = _shorten_single_deliverable_path(parts[0][0]) or trimmed
        return _trim_bloated_trailing_paren(result)
    rebuilt: list[str] = []
    for piece, sep in parts:
        rebuilt.append(_shorten_single_deliverable_path(piece) if piece else '')
        if sep:
            rebuilt.append(sep)
    result = ''.join(rebuilt).strip() or trimmed
    return _trim_bloated_trailing_paren(result)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def enabled_lenses(config: dict | None = None) -> list[str]:
    """Return opted-in clean-room lens names (default: `[]`, strictly gated off)."""
    raw_env = owner.env('LENSES')
    if raw_env is not None:
        names = [p.strip().lower() for p in re.split(r'[,\s;]+', raw_env) if p.strip()]
    else:
        cfg = owner.load_config() if config is None else config
        ext = cfg.get('extract') if isinstance(cfg, dict) else None
        raw_cfg = ext.get('lenses') if isinstance(ext, dict) else None
        if raw_cfg is None:
            names = []
        elif isinstance(raw_cfg, str):
            names = [p.strip().lower() for p in re.split(r'[,\s;]+', raw_cfg) if p.strip()]
        elif isinstance(raw_cfg, (list, tuple)):
            names = [str(item).strip().lower() for item in raw_cfg if str(item).strip()]
        else:
            raise ValueError('extract.lenses must be a list of lens names')
    deduped = list(dict.fromkeys(names))
    available = registered_lens_specs()
    unknown = [name for name in deduped if name not in available]
    if unknown:
        raise ValueError(f'Unknown lens(es): {", ".join(unknown)}. Registered: {", ".join(sorted(available))}')
    return deduped


def materialize_multi_span(
    selector: str,
    messages: list[dict],
    *,
    owner_only: bool = False,
) -> list[dict]:
    """Materialize a single span, contiguous range (`12.1-3`), or comma-separated list (`75.2,79.1`).

    Every component span is strictly verified via `evidence_spans.materialize` (raising
    `evidence_spans.SpanRefused` on any malformed, cross-message-range, or out-of-bounds selector).
    When `owner_only=True`, every component must also sit strictly on the owner's floor.
    """
    if not isinstance(selector, str) or not selector.strip():
        raise evidence_spans.SpanRefused(f'Invalid evidence span: {selector!r}')
    parts = [part for part in _SPAN_PART_SPLIT_RE.split(selector.strip()) if part]
    if not parts:
        raise evidence_spans.SpanRefused(f'Invalid evidence span: {selector!r}')
    by_num = {m['n']: m for m in messages}
    materialized: list[dict] = []
    for part in parts:
        ev = evidence_spans.materialize({'span': part}, messages)
        if owner_only:
            msg = by_num.get(ev['message'])
            ok, reason = floor_spans.check_owner_floor(msg or {}, ev)
            if not ok:
                raise evidence_spans.SpanRefused(f'Evidence span {part!r} violates owner floor ({reason})')
        materialized.append(ev)
    return materialized


# ---------------------------------------------------------------------------
# Verbatim clean-room prompts (parameterized by {owner}; reviewed and approved by owner)
# ---------------------------------------------------------------------------

DELIVERABLE_KINDS: tuple[str, ...] = (
    'script', 'file', 'patch', 'report', 'tool', 'config',
    'document', 'email', 'memo', 'dataset', 'workflow',
)

_EPHEMERAL_HANDOFF_REF_RE = re.compile(
    r'(?:^|[/\\_\-\s(])(?:handoff(?:[-_.\s)]|$)'
    r'|(?:claude|codex|antigravity|gemini)[-_]to[-_](?:claude|codex|antigravity|gemini)'
    r'|prompt\s+for\s+a\s+(?:new|dedicated|fresh)\s+session)',
    re.IGNORECASE,
)


def _is_ephemeral_handoff_ref(ref_text: str) -> bool:
    """True only when every component of `ref_text` is a disposable handoff note, mailbox msg, or next-chat prompt."""
    cleaned = str(ref_text or '').strip()
    if not cleaned:
        return False
    parts = [piece for piece, _sep in _split_top_level_compound(cleaned) if piece]
    return bool(parts) and all(bool(_EPHEMERAL_HANDOFF_REF_RE.search(piece)) for piece in parts)


DELIVERABLE_PROMPT_TEMPLATE = """Pull out concrete, durable outputs actually produced, revised, or delivered in this conversation (a saved script, file, patch, report, tool, config, document, email, memo, dataset, or workflow). If nothing qualifies, return {{"deliverables": []}}.

Skip:
- brainstorming, requests ("write me a script"), plain Q&A, intermediate checks, cancelled plans, or pre-existing files merely read as context,
- disposable session handoff notes, agent mailbox messages, or paste-into-next-chat prompts (`claude-to-codex.md`, handoff memos).

Rules:
- Emit ONE atomic entry per distinct final artifact using its final revised state — never emit duplicate entries for earlier drafts of the same file, and never combine multiple files into one comma-separated `ref`.
- {selector_instruction}
- `ref`: exact filename, path, or specific artifact title from the chat (never invent a path).
- `kind`: pick the best label from the enum.
- `span`: exact `[n.i]` span where this artifact was produced or delivered.
- `summary`: one short plain phrase naming what it does and its final state.
- `confirmation_span`: optional `[n.i]` span from {owner}'s turn confirming acceptance/delivery, else `null`.

Return strict JSON matching the schema."""

WORLD_PROMPT_TEMPLATE = """Record only concrete physical items {owner} (or {owner}'s household) currently owns, runs, or just bought/replaced, and recurring real-world personal, household, or transit services {owner} actively uses or pays for (marking any item stopped or replaced by the end of the chat); exclude all software, apps, websites, media, book titles, employer/work tools, generic unnamed devices (e.g. bare "phone" or "laptop" with no model/OS), anecdotal clothing/props, unrelated non-household third-party possessions, and all hypotheticals, scenario/tier examples, shortlist options, or contemplated purchases (even when phrased in present tense like "at those tiers, I have X" or "if I bought X"). Deduplicate to one entry per concrete item and holder using the clearest span in {owner}'s numbered turns. If nothing qualifies, return {{"items": []}}.

{selector_instruction}

Fields per item:
- item_name: short concrete name using ONLY brand/model words actually stated in the conversation (NEVER guess or infer an unstated brand or manufacturer from memory, e.g. write "X14", not "Lenovo X14", when only "x14" was said; omit retail/condition fluff; NEVER write a category word like "Device" or "Service" here).
- category: Device (physical hardware or appliance), Service (recurring real-world utility, ISP/internet plan, transit line, or personal/household service), or Possession (other concrete physical belonging).
- kind: OWNS (physical item actually owned, bought, received, or called "my X" / "<person>'s X"; never hypothetical tier or shortlist candidates) or USES (physical hardware {owner} runs without claiming ownership, or a recurring real-world utility/ISP/transit/personal service {owner} actively uses or pays for).
- holder: who owns or uses the item — "{owner}" for {owner}'s own items, "household" for shared household items/utilities, or the named household/family member (e.g. "Sam") when explicitly attributed to that person ("Sam's laptop", "her watch"). Never attribute another person's possession to {owner}.
- span: exact span ID from {owner}'s numbered turns (never cite unnumbered context).
- ended_span: span ID of a later {owner} turn explicitly stating the item was unplugged, replaced, sold, returned, cancelled, or stopped by the end of the chat; otherwise null."""

_PROJECT_KINDS_SET: frozenset[str] = frozenset((
    'PROJECT_PURPOSE',
    'PROJECT_ROLE',
    'PROJECT_STATE',
    'PROJECT_RISK',
    'PROJECT_GAIN',
    'PROJECT_LINK',
    'PROJECT_RESPONSIBILITY',
))

# Verbatim sticky-tab PROJECT segmentation prompt reviewed and approved on 2026-12-02 (anti-slash-merge polish).
PROJECT_PROMPT_TEMPLATE = """You are a segmentation specialist. Identify active, ongoing projects {owner} is working on in this conversation.

**Definition:** A continuous, multi-step effort with a goal (e.g., work initiatives, builds, moves). Do NOT segment one-off how-to questions, troubleshooting, quick advice, casual Q&A, jokes, or passing tangents. If no project is active, return `{{"segments": []}}`.

**Rules:**
1. **Naming:** Use {owner}'s own plain, concrete words (never abstract synonyms). If {owner} pivots to a new effort or weaves back to an earlier one, reuse the exact project name.
2. **Continuity:** If a project from `KNOWN PROJECTS` is active, emit a segment using its exact name, even if not re-introduced.
3. **No Over-splitting or Slash-merging:** Use one overarching project name per effort — do NOT split sub-topics of one effort into separate projects, and NEVER combine two distinct independent efforts with "/" or "&" into a single segment (emit one segment per distinct effort).
4. **Provenance:** `anchor_span` must be a single, exact, dotted span ID (e.g., "12.1") from {owner}'s numbered floor in THIS window. Never use bare integers or IDs from `[EARLIER WINDOW CONTEXT]` headers.
5. **Ranges:** `start_turn` and `end_turn` must bound only the numbered [N] turns in THIS window where the project is active. Skip casual setup turns.

Return strict JSON matching the schema."""

# Clean-room STATE lens prompt reviewed and approved on 2026-12-23 (Seam 4: 13 real chats, 93.1% P / 90.0% R / 91.5% F1, 0 span refusals).
STATE_PROMPT_TEMPLATE = """Pull out concrete, durable factual state reports, completed milestones, numeric metrics or rates, and schedule updates explicitly stated by {owner} in {owner}'s numbered turns (assistant turns are context only; never cite them). If nothing qualifies, return {{"events": []}}.

Include only:
- `status`: current operational state, outage, recovery, active blocker, or cleared blocker (e.g., "the build server is back online", "the staging deploy is blocked on DNS").
- `milestone`: a concrete event that happened, cleared, landed, shipped, or closed (e.g., "the final venue invoice cleared", "the permit was approved").
- `metric`: a concrete figure, amount, rate, balance, multiplier, quota, or price that holds or changed (e.g., "the annual bonus came in at $4,200", "the dining multiplier changed to 3x").
- `schedule`: a concrete date, window, deadline, or rescheduling (e.g., "the closing date moved to June 14").

Skip:
- decisions, rules, preferences, requirements, commitments, or principles ("we should use X", "never do Y", "I'll do Z next week"); other layers handle those,
- physical possessions owned or recurring household/transit services used without a state or rate change; the world lens handles those,
- open questions, guesses, hypotheticals, contemplated plans, or conditional "if/what-if" scenarios,
- ephemeral turn-local chatter ("I pasted the log below", "let me run tests", "looking at line 42"),
- assistant-reported status or pasted third-party material.

Rules:
- Emit ONE atomic entry per distinct factual state or event. Deduplicate repeats within the same chat to the clearest/latest span.
- {selector_instruction}
- `subject`: concrete name of the system, account, event, project, card, or thing whose state holds or changed (never a generic label like "Status" or "Update").
- `subject_type`: pick the closest label from the enum (never use `Software` for abstract concepts or topics).
- `state_kind`: pick `status`, `milestone`, `metric`, or `schedule`.
- `statement`: one short plain third-person factual sentence preserving exact numbers, units, dates, and qualifiers.
- `related_entity`: concrete name of one directly affected project, goal, system, or event if explicitly named in the same span, else `null`.
- `span`: exact `[n.i]` span ID from {owner}'s numbered floor (never cite unnumbered context).

Return strict JSON matching the schema."""

# Clean-room RESONANCE lens prompt (owner wording approved & Seam 4 evaluated 2026-12-27).
RESONANCE_PROMPT_TEMPLATE = """Pull out moments where {owner} expresses genuine positive reaction, earned delight, or praise for a specific assistant output, move, framing, or idea in {owner}'s numbered turns (assistant turns and quoted blocks are context only; never cite them). If nothing qualifies, return {{"resonances": []}}.

Include:
- Explicit delight, earned laughter, or strong praise ("nailed it", "spot on", "music to my ears", "I love that framing", "lolol good quote reference").
- Understated or conversational shorthand praise that goes beyond routine approval ("good looks", "good man", "ideal", "beauty", "heads up play", "heads up change", "clean improvement", "nice one", "you did good", "you sound well aligned", "let it be so").
- Positive reaction emojis used as live praise, earned delight, or respect in context (e.g., "🍻", "🤙", "🤜🤛", "🔥", "🎯", "👏", "🙌", "😂", "🤣", "💯", "🥂").
- Explicit starring ("*" or "* resonance" or "star" under a quoted passage).
- Mixed turns: a single reply can carry both a correction/decision and genuine praise; still capture the praise.

Skip:
- Routine operational sign-offs, bare acknowledgements, or plain go-aheads without praise ("ok", "got it", "thanks", "looks good", "sounds good", "good on the rest", "go", "yes", "approved", "ship it").
- Mixed-mostly-critique turns where a light compliment immediately pivots into rejecting or faulting the same thing ("cool but out of place", "cool but unpredictable and not useful").
- Negative, skeptical, awkward, or tired emojis (e.g., "😅" which signals slight dissatisfaction, "😓", "😳", "😪", "😬", "👎") and emoji sequences discussed as examples rather than live feedback (e.g., "🤜🤛🤙😓😳😪😅").
- Non-reactive, hypothetical, question, or negated uses of praise words ("what is the ideal temp?", "not ideal", "X would be ideal", "I don't think it nailed it", "I don't love that", "thanks for the heads up").
- Nostalgia, literal nouns, or remarks unrelated to an output or idea ("I used to love that", "not competing on beauty").
- Assistant self-praise or third-party pasted text.

Rules:
- Emit ONE atomic entry per distinct positive reaction. Deduplicate repeats of the same reaction within a chat.
- {selector_instruction}
- `subject`: concrete short name of the specific idea, move, framing, draft, tool, or topic that earned the reaction (never generic "Assistant", "Response", "Reply", or "Resonance").
- `subject_type`: default to `Topic` for an idea, framing, diagnosis, approach, workflow, or judgment call; `Artifact` for a document, write-up, chart, canvas, file, or skill; `Software` for a tool, code change, or software feature; `Project` for a named workstream or campaign; use `Person`, `Organization`, `Location`, or `Device` ONLY for a literally named human, organization, location, or physical hardware device (never `Person` for an assistant, workflow, or framing; never `Device` for a document, write-up, or graph).
- `what_landed`: one short plain third-person sentence naming the specific idea, move, or quality that earned {owner}'s reaction; do not merely repeat the praise words or turn one reaction into a universal style rule.
- `span`: exact `[n.i]` span ID from {owner}'s numbered floor where {owner} expresses the reaction (never cite unnumbered context).

Return strict JSON matching the schema."""


def _deliverable_prompt() -> str:
    return DELIVERABLE_PROMPT_TEMPLATE.format(
        owner=owner.owner_name(),
        selector_instruction=evidence_spans.SELECTOR_INSTRUCTION,
    )


def _deliverable_schema() -> dict:
    item_props = {
        'ref': {'type': 'string'},
        'kind': {'type': 'string', 'enum': list(DELIVERABLE_KINDS)},
        'span': dict(evidence_spans.SELECTOR_SCHEMA),
        'summary': {'type': 'string'},
        'confirmation_span': {'anyOf': [dict(evidence_spans.SELECTOR_SCHEMA), {'const': ''}, {'type': 'null'}]},
    }
    return {
        'type': 'object',
        'additionalProperties': False,
        'required': ['deliverables'],
        'properties': {
            'deliverables': {
                'type': 'array',
                'items': {
                    'type': 'object',
                    'additionalProperties': False,
                    'required': list(item_props),
                    'properties': item_props,
                },
            },
        },
    }


def _world_prompt() -> str:
    return WORLD_PROMPT_TEMPLATE.format(
        owner=owner.owner_name(),
        selector_instruction=evidence_spans.SELECTOR_INSTRUCTION,
    )


def _world_schema() -> dict:
    item_props = {
        'item_name': {'type': 'string'},
        'category': {'type': 'string', 'enum': ['Device', 'Service', 'Possession']},
        'kind': {'type': 'string', 'enum': ['OWNS', 'USES']},
        'holder': {'type': 'string'},
        'span': dict(evidence_spans.SELECTOR_SCHEMA),
        'ended_span': {'anyOf': [dict(evidence_spans.SELECTOR_SCHEMA), {'type': 'null'}]},
    }
    return {
        'type': 'object',
        'additionalProperties': False,
        'required': ['items'],
        'properties': {
            'items': {
                'type': 'array',
                'items': {
                    'type': 'object',
                    'additionalProperties': False,
                    'required': list(item_props),
                    'properties': item_props,
                },
            },
        },
    }


def _project_prompt() -> str:
    return PROJECT_PROMPT_TEMPLATE.format(owner=owner.owner_name())


def _project_schema() -> dict:
    item_props = {
        'project': {'type': 'string'},
        'start_turn': {'type': 'integer'},
        'end_turn': {'type': 'integer'},
        'anchor_span': dict(evidence_spans.SELECTOR_SCHEMA),
        'summary': {'type': 'string'},
    }
    return {
        'type': 'object',
        'additionalProperties': False,
        'required': ['segments'],
        'properties': {
            'segments': {
                'type': 'array',
                'items': {
                    'type': 'object',
                    'additionalProperties': False,
                    'required': list(item_props),
                    'properties': item_props,
                },
            },
        },
    }


def _state_prompt() -> str:
    return STATE_PROMPT_TEMPLATE.format(
        owner=owner.owner_name(),
        selector_instruction=evidence_spans.SELECTOR_INSTRUCTION,
    )


def _state_schema() -> dict:
    item_props = {
        'subject': {'type': 'string'},
        'subject_type': {'type': 'string', 'enum': list(STATE_SUBJECT_TYPES)},
        'state_kind': {'type': 'string', 'enum': list(STATE_EVENT_KINDS)},
        'statement': {'type': 'string'},
        'related_entity': {'anyOf': [{'type': 'string'}, {'type': 'null'}]},
        'span': dict(evidence_spans.SELECTOR_SCHEMA),
    }
    return {
        'type': 'object',
        'additionalProperties': False,
        'required': ['events'],
        'properties': {
            'events': {
                'type': 'array',
                'items': {
                    'type': 'object',
                    'additionalProperties': False,
                    'required': list(item_props),
                    'properties': item_props,
                },
            },
        },
    }


def resonance_prefilter_matches(messages: list[dict]) -> bool:
    """Lossless structural gate: skip non-conversational or 1-turn sources lacking any user turn after an assistant turn.

    For incremental grown-source slices (`min(n) > 1`), earlier turns are already committed so any
    non-empty owner turn in the new slice qualifies.
    """
    non_empty = [m for m in (messages or ()) if str(m.get('text') or '').strip()]
    if not non_empty:
        return False
    nums = [int(m['n']) for m in non_empty if isinstance(m.get('n'), int)]
    if nums and min(nums) > 1:
        return any((m.get('role') or '').strip().lower() == 'user' for m in non_empty)
    saw_assistant = False
    for msg in non_empty:
        role = (msg.get('role') or '').strip().lower()
        if role == 'assistant':
            saw_assistant = True
        elif role == 'user' and saw_assistant:
            return True
    return False


def _resonance_prompt() -> str:
    return RESONANCE_PROMPT_TEMPLATE.format(
        owner=owner.owner_name(),
        selector_instruction=evidence_spans.SELECTOR_INSTRUCTION,
    )


def _resonance_schema() -> dict:
    item_props = {
        'subject': {'type': 'string'},
        'subject_type': {'type': 'string', 'enum': list(RESONANCE_SUBJECT_TYPES)},
        'what_landed': {'type': 'string'},
        'span': dict(evidence_spans.SELECTOR_SCHEMA),
    }
    return {
        'type': 'object',
        'additionalProperties': False,
        'required': ['resonances'],
        'properties': {
            'resonances': {
                'type': 'array',
                'items': {
                    'type': 'object',
                    'additionalProperties': False,
                    'required': list(item_props),
                    'properties': item_props,
                },
            },
        },
    }


def _materialize_deliverable(item: dict, messages: list[dict], index: int) -> dict | None:
    ref_text = str(item.get('ref') or '').strip()
    kind_label = str(item.get('kind') or '').strip() or 'artifact'
    summary = str(item.get('summary') or '').strip()
    if not ref_text or not summary:
        raise ValueError('deliverable item requires non-empty ref and summary')
    if _is_ephemeral_handoff_ref(ref_text):
        return None
    by_num = {m['n']: m for m in messages}
    ev_list = materialize_multi_span(item.get('span', ''), messages, owner_only=False)
    # Every deliverable span must come from a real user/assistant speaker span (never attached material).
    for ev in ev_list:
        msg = by_num[ev['message']]
        bounds = ev.get('evidence_range')
        if bounds:
            holder = floor_spans.holder_at(msg, bounds[0], bounds[1])
        else:
            start = msg['text'].index(ev['quote'])
            holder = floor_spans.holder_at(msg, start, start + len(ev['quote']))
        if holder not in ('owner', 'assistant'):
            raise evidence_spans.SpanRefused(f'Deliverable span sits outside speaker text ({holder})')
    conf_raw = (item.get('confirmation_span') or '').strip() if isinstance(item.get('confirmation_span'), str) else ''
    if conf_raw:
        try:
            ev_list.extend(materialize_multi_span(conf_raw, messages, owner_only=True))
        except (evidence_spans.SpanRefused, ValueError):
            pass

    primary_msg = by_num[ev_list[0]['message']]
    primary_role = (primary_msg.get('role') or '').strip().lower()
    produced_by = 'owner' if primary_role == 'user' else 'assistant'
    actor_role = owner.owner_role() if produced_by == 'owner' else 'conversation_assistant'
    subject = _deliverable_subject(ref_text) or ref_text
    for ev in ev_list:
        ev.setdefault('match', 'exact')
    return {
        'key': f'D{index}',
        'kind': 'DELIVERABLE',
        'statement': f'{primary_msg.get("speaker") or produced_by} delivered {kind_label} {ref_text}: {summary}',
        'subject': subject,
        'subject_type': 'Artifact',
        'actor_role': actor_role,
        'actor_name': '',
        'stance': 'stated',
        'adoption': [],
        'changes': [],
        'conditions': '',
        'reason': '',
        'uncertainty': '',
        'evidence': ev_list,
        'lens': 'deliverable',
        'deliverable_kind': kind_label,
        'artifact_ref': ref_text,
        'produced_by': produced_by,
        'review': 'code-checked, not reviewed',
    }


def _materialize_world(item: dict, messages: list[dict], index: int) -> dict:
    kind = str(item.get('kind') or '').strip().upper()
    if kind not in ('OWNS', 'USES'):
        raise ValueError(f'world kind must be OWNS or USES, got {kind!r}')
    category = str(item.get('category') or '').strip()
    if category not in ('Device', 'Service', 'Possession'):
        raise ValueError(f'world category invalid: {category!r}')
    item_name = str(item.get('item_name') or '').strip()
    if not item_name:
        raise ValueError('world item requires non-empty item_name')
    if item_name.casefold() in _WORLD_CATEGORY_WORDS:
        raise ValueError(f'world item_name cannot be category label: {item_name!r}')
    ev_list = materialize_multi_span(item.get('span', ''), messages, owner_only=True)
    for ev in ev_list:
        ev.setdefault('match', 'exact')
    ended_raw = item.get('ended_span')
    ended_ev = materialize_multi_span(ended_raw, messages, owner_only=True) if isinstance(ended_raw, str) and ended_raw.strip() else []
    for ev in ended_ev:
        ev.setdefault('match', 'exact')
    if ended_ev:
        ev_max = max(ev['message'] for ev in ev_list)
        end_max = max(ev['message'] for ev in ended_ev)
        if end_max < ev_max:
            raise ValueError(f'world ended_span (message {end_max}) precedes evidence span (message {ev_max})')
    unstated = _unstated_world_brands(item_name, messages)
    if unstated:
        raise ValueError(f"world item_name introduces unstated brand token(s): {', '.join(unstated)}")
    raw_holder = str(item.get('holder') or '').strip()
    if not raw_holder or owner.is_owner_name(raw_holder):
        holder = owner.owner_name()
        subject_phrase = owner.owner_name()
    elif raw_holder.casefold() == 'household':
        holder = 'household'
        subject_phrase = 'household'
    else:
        holder = raw_holder
        subject_phrase = raw_holder
    verb = 'owns' if kind == 'OWNS' else 'uses'
    return {
        'key': f'W{index}',
        'kind': kind,
        'statement': f'{subject_phrase} {verb} {item_name}.',
        'subject': item_name,
        'subject_type': category,
        'actor_role': owner.owner_role(),
        'actor_name': '',
        'stance': 'stated',
        'adoption': [],
        'changes': [],
        'conditions': '',
        'reason': '',
        'uncertainty': '',
        'evidence': ev_list,
        'lens': 'world',
        'holder': holder,
        'ended': bool(ended_ev),
        'ended_evidence': ended_ev,
        'review': 'code-checked, not reviewed',
    }


def render_overlap_context(prior_messages: list[dict]) -> str:
    """Render earlier-window overlap turns with unbracketed headers so models never cite them as `[N.i]` spans."""
    if not prior_messages:
        return ''
    blocks: list[str] = []
    for msg in prior_messages:
        num = msg['n']
        speaker = str(msg.get('speaker') or msg.get('role') or 'speaker').strip()
        text = str(msg.get('text') or '').strip()
        blocks.append(f'Earlier turn {num} ({speaker}, context only — do not cite):\n{text}')
    return '[EARLIER WINDOW CONTEXT]\n' + '\n\n'.join(blocks) + '\n[END EARLIER WINDOW CONTEXT]'


def _materialize_project(item: dict, messages: list[dict], index: int) -> dict:
    raw_project = item.get('project')
    raw_summary = item.get('summary')
    project = raw_project.strip() if isinstance(raw_project, str) else ''
    summary = raw_summary.strip() if isinstance(raw_summary, str) else ''
    if not project or not summary:
        raise ValueError('project segment requires non-empty project and summary')

    start_turn = item.get('start_turn')
    end_turn = item.get('end_turn')
    if type(start_turn) is not int or type(end_turn) is not int:
        raise ValueError(f'project segment start_turn and end_turn must be integers, got ({start_turn!r}, {end_turn!r})')
    if start_turn > end_turn:
        raise ValueError(f'project segment has inverted turn range: start_turn ({start_turn}) > end_turn ({end_turn})')

    if not messages:
        raise ValueError('project segment cannot materialize against empty messages')
    min_n = min(m['n'] for m in messages)
    max_n = max(m['n'] for m in messages)
    clamped_start = max(min_n, start_turn)
    clamped_end = min(max_n, end_turn)
    if clamped_start > clamped_end:
        raise ValueError(
            f'project segment turn range [{start_turn}, {end_turn}] lies outside window [{min_n}, {max_n}]'
        )

    ev_list = materialize_multi_span(item.get('anchor_span', ''), messages, owner_only=True)
    for ev in ev_list:
        ev.setdefault('match', 'exact')

    return {
        'key': f'PJ{index}',
        'kind': 'PROJECT_STATE',
        'statement': summary,
        'subject': project,
        'subject_type': 'Project',
        'actor_role': owner.owner_role(),
        'actor_name': '',
        'stance': 'stated',
        'adoption': [],
        'changes': [],
        'conditions': '',
        'reason': '',
        'uncertainty': '',
        'evidence': ev_list,
        'lens': 'project',
        'start_turn': clamped_start,
        'end_turn': clamped_end,
        'summary': summary,
        'review': 'code-checked, not reviewed',
    }


def _materialize_state(item: dict, messages: list[dict], index: int) -> dict:
    raw_subject = item.get('subject')
    raw_statement = item.get('statement')
    subject = raw_subject.strip() if isinstance(raw_subject, str) else ''
    statement = raw_statement.strip() if isinstance(raw_statement, str) else ''
    if not subject or not statement:
        raise ValueError('state event requires non-empty subject and statement')
    if subject.casefold() in _STATE_GENERIC_SUBJECTS:
        raise ValueError(f'state subject cannot be generic label: {subject!r}')
    subject_type = str(item.get('subject_type') or '').strip()
    if subject_type not in STATE_SUBJECT_TYPES:
        raise ValueError(f'state subject_type invalid: {subject_type!r}')
    state_kind = str(item.get('state_kind') or '').strip().lower()
    if state_kind not in STATE_EVENT_KINDS:
        raise ValueError(f'state_kind invalid: {state_kind!r}')
    raw_related = item.get('related_entity')
    if raw_related is not None and not isinstance(raw_related, str):
        raise ValueError(f'state related_entity must be string or null, got {type(raw_related).__name__}')
    related_entity = raw_related.strip() if isinstance(raw_related, str) else ''
    if related_entity.casefold() == subject.casefold():
        related_entity = ''

    ev_list = materialize_multi_span(item.get('span', ''), messages, owner_only=True)
    for ev in ev_list:
        ev.setdefault('match', 'exact')

    rec = {
        'key': f'ST{index}',
        'kind': 'STATE_EVENT',
        'statement': statement,
        'subject': subject,
        'subject_type': subject_type,
        'actor_role': owner.owner_role(),
        'actor_name': '',
        'stance': 'stated',
        'adoption': [],
        'changes': [],
        'conditions': '',
        'reason': '',
        'uncertainty': '',
        'evidence': ev_list,
        'lens': 'state',
        'state_kind': state_kind,
        'review': 'code-checked, not reviewed',
    }
    if related_entity:
        rec['related_entity'] = related_entity
    return rec


def _state_dedupe_key(rec: dict) -> tuple:
    ev_sig = tuple(
        (e.get('message'), str(e.get('quote') or ''))
        for e in (rec.get('evidence') or ())
        if isinstance(e, dict)
    )
    norm_stmt = ' '.join(str(rec.get('statement') or '').split()).casefold()
    return (
        ev_sig,
        str(rec.get('subject') or '').casefold(),
        str(rec.get('state_kind') or '').casefold(),
        norm_stmt,
    )


_RESONANCE_REPLY_COMMENT_RE = re.compile(r'<!--\s*reply\b[^>]*-->', re.IGNORECASE)
_RESONANCE_AT_TAG_RE = re.compile(r'@\[([^\]]+)\]')


def _extract_at_quote_blocks(text: str) -> list[tuple[str, str]]:
    """Parse individual `@[Tag] is a [Text Block|Quote]:` appendix blocks in order."""
    lines = text.splitlines()
    blocks: list[tuple[str, list[str]]] = []
    cur_tag: str | None = None
    cur_lines: list[str] = []
    header_re = re.compile(r'^\s*@\[([^\]]+)\]\s+is\s+a\s+\[(?:Text Block|Quote)\]\s*:\s*$', re.IGNORECASE)
    for ln in lines:
        m = header_re.match(ln)
        if m:
            if cur_tag is not None:
                blocks.append((cur_tag, cur_lines))
            cur_tag = m.group(1)
            cur_lines = []
        elif cur_tag is not None:
            cur_lines.append(ln)
    if cur_tag is not None:
        blocks.append((cur_tag, cur_lines))
    return [(tag, '\n'.join(blines)) for tag, blines in blocks]


def _matched_quoted_assistant_evidence(
    owner_msg: dict,
    cited_ev: dict,
    messages: list[dict],
) -> dict | None:
    """Attach the earlier assistant span ONLY when directly quoted for `cited_ev` (never an unrelated quote)."""
    from wary.graph import records

    text = str(owner_msg.get('text') or '')
    quote = str(cited_ev.get('quote') or '')
    if not text or not quote:
        return None
    bounds = cited_ev.get('evidence_range')
    if isinstance(bounds, (list, tuple)) and len(bounds) == 2 and all(isinstance(x, int) for x in bounds):
        span_start, span_end = bounds
    else:
        span_start = text.find(quote)
        if span_start < 0:
            return None
        span_end = span_start + len(quote)

    candidates: list[str] = []
    # 1. Antigravity `@[Tag]` reference inside the cited owner span itself.
    span_tags = _RESONANCE_AT_TAG_RE.findall(text[span_start:span_end])
    if span_tags:
        blocks = _extract_at_quote_blocks(text)
        # Match ordinal occurrence of the referenced tag among owner-floor occurrences before/at span_end.
        prior_body = text[:span_start]
        target_tag = span_tags[0]
        tag_ordinal = sum(1 for t in _RESONANCE_AT_TAG_RE.findall(prior_body) if t == target_tag)
        matching_blocks = [body for tag, body in blocks if tag == target_tag]
        chosen_body = matching_blocks[tag_ordinal] if tag_ordinal < len(matching_blocks) else (
            matching_blocks[0] if len(matching_blocks) == 1 else ''
        )
        cleaned = [ln.strip() for ln in chosen_body.splitlines() if len(ln.strip()) >= 12]
        if cleaned:
            candidates.append(max(cleaned, key=len))
    else:
        # 2. Markdown blockquote immediately preceding `span_start` with no intervening non-blank owner prose.
        segs = floor_spans.split(text)
        for seg in reversed(segs):
            if seg['end'] > span_start:
                continue
            if seg.get('reason') == 'blockquote':
                between = _RESONANCE_REPLY_COMMENT_RE.sub('', text[seg['end']:span_start])
                if not between.strip():
                    lines = [_RESONANCE_QUOTE_LINE_RE.sub('', ln).strip() for ln in str(seg.get('text') or '').splitlines()]
                    cleaned = [ln for ln in lines if len(ln) >= 12]
                    if cleaned:
                        candidates.append(max(cleaned, key=len))
                break
            elif str(seg.get('text') or '').strip():
                # Intervening non-blockquote segment before the cited span -> no directly preceding quote.
                between = _RESONANCE_REPLY_COMMENT_RE.sub('', str(seg.get('text') or ''))
                if between.strip():
                    break
    if not candidates:
        return None

    owner_n = owner_msg['n']
    earlier_asst = [
        m for m in reversed(messages)
        if (m.get('role') or '').strip().lower() == 'assistant' and m['n'] < owner_n
    ]
    for piece in candidates:
        for asst in earlier_asst:
            asst_text = str(asst.get('text') or '')
            if piece in asst_text:
                return {'message': asst['n'], 'quote': piece, 'match': 'exact'}
            if records.match(piece, asst_text) != 'none':
                spaced_asst = records.spaced(asst_text)
                spaced_piece = records.spaced(piece)
                idx = spaced_asst.find(spaced_piece)
                if idx >= 0:
                    return {'message': asst['n'], 'quote': asst_text[idx:idx + len(spaced_piece)], 'match': 'exact'}
    return None


def _materialize_resonance(item: dict, messages: list[dict], index: int) -> dict:
    raw_subject = item.get('subject')
    raw_what = item.get('what_landed')
    subject = ' '.join(raw_subject.split()).strip() if isinstance(raw_subject, str) else ''
    what_landed = ' '.join(raw_what.split()).strip() if isinstance(raw_what, str) else ''
    if not subject or not what_landed:
        raise ValueError('resonance item requires non-empty subject and what_landed')
    if subject.casefold() in _RESONANCE_GENERIC_SUBJECTS:
        raise ValueError(f'resonance subject cannot be generic label: {subject!r}')
    subject_type = str(item.get('subject_type') or '').strip()
    if subject_type not in RESONANCE_SUBJECT_TYPES:
        raise ValueError(f'resonance subject_type invalid: {subject_type!r}')
    if subject_type == 'Person' and 'assistant' in subject.casefold():
        subject_type = 'Topic'

    ev_list = materialize_multi_span(item.get('span', ''), messages, owner_only=True)
    for ev in ev_list:
        ev.setdefault('match', 'exact')

    by_num = {m['n']: m for m in messages}
    primary_msg = by_num.get(ev_list[0]['message'])
    if primary_msg is not None:
        asst_ev = _matched_quoted_assistant_evidence(primary_msg, ev_list[0], messages)
        if asst_ev is not None:
            ev_list.append(asst_ev)

    who = owner.owner_name()
    detail = what_landed.rstrip('.')
    statement = f'{who} expressed resonance with {subject}: {detail}.'
    return {
        'key': f'RS{index}',
        'kind': 'RESONANCE',
        'statement': statement,
        'subject': subject,
        'subject_type': subject_type,
        'actor_role': owner.owner_role(),
        'actor_name': '',
        'stance': 'stated',
        'adoption': [],
        'changes': [],
        'conditions': '',
        'reason': '',
        'uncertainty': "what landed is the extractor's reading; the cited reaction span is verbatim",
        'evidence': ev_list,
        'lens': 'resonance',
        'valence': 'positive',
        'review': 'code-checked, not reviewed',
    }


def _resonance_dedupe_key(rec: dict) -> tuple:
    owner_ev = tuple(
        (e.get('message'), str(e.get('quote') or ''))
        for e in (rec.get('evidence') or ())
        if isinstance(e, dict)
    )
    first_ev = owner_ev[0] if owner_ev else (None, '')
    return (first_ev[0], first_ev[1].casefold(), str(rec.get('subject') or '').casefold())


def _merge_turn_ranges(raw_ranges: list[tuple[int, int]]) -> list[list[int]]:
    """Sort and merge overlapping or adjacent `[s1..e1]` + `[s2..e2]` ranges when `s2 <= e1 + 1`."""
    if not raw_ranges:
        return []
    ordered = sorted(raw_ranges)
    merged: list[list[int]] = [[ordered[0][0], ordered[0][1]]]
    for start, end in ordered[1:]:
        if start <= merged[-1][1] + 1:
            if end > merged[-1][1]:
                merged[-1][1] = end
        else:
            merged.append([start, end])
    return merged


def segment_conversation_projects(project_records: list[dict]) -> list[dict]:
    """Deterministically group materialized `project` lens records into per-project conversation segments.

    Groups by case-insensitive canonical project name (preserving first-seen casing), merges overlapping
    or adjacent sticky-tab turn ranges (`s2 <= e1 + 1`) while keeping distinct woven ranges separate,
    and remains backward-compatible with older `PROJECT_*` records that only carry `evidence` messages.
    """
    grouped: dict[str, dict] = {}
    for rec in project_records or ():
        if not isinstance(rec, dict):
            continue
        kind = str(rec.get('kind') or '').strip()
        if kind and kind not in _PROJECT_KINDS_SET:
            continue
        project_name = ' '.join(str(rec.get('subject') or rec.get('project') or '').split()).strip()
        if not project_name:
            continue
        canon = project_name.casefold()
        bucket = grouped.get(canon)
        if bucket is None:
            bucket = {
                'project': project_name,
                'record_keys': [],
                'kinds': set(),
                'raw_ranges': [],
                'message_numbers': set(),
                'summaries': [],
                'linked_by_cf': {},
                'record_count': 0,
            }
            grouped[canon] = bucket
        bucket['record_count'] += 1
        key = str(rec.get('key') or '').strip()
        if key and key not in bucket['record_keys']:
            bucket['record_keys'].append(key)
        if kind:
            bucket['kinds'].add(kind)

        ev_msgs: list[int] = []
        for ev in rec.get('evidence') or ():
            if isinstance(ev, dict):
                msg_n = ev.get('message')
                if type(msg_n) is int:
                    bucket['message_numbers'].add(msg_n)
                    ev_msgs.append(msg_n)

        start_turn = rec.get('start_turn')
        end_turn = rec.get('end_turn')
        if type(start_turn) is int and type(end_turn) is int and start_turn <= end_turn:
            bucket['raw_ranges'].append((start_turn, end_turn))
        else:
            for msg_n in ev_msgs:
                bucket['raw_ranges'].append((msg_n, msg_n))

        summary_text = ' '.join(str(rec.get('summary') or rec.get('statement') or '').split()).strip()
        if summary_text and summary_text not in bucket['summaries']:
            bucket['summaries'].append(summary_text)

        other = ' '.join(str(rec.get('other_project') or '').split()).strip()
        if other:
            bucket['linked_by_cf'].setdefault(other.casefold(), other)

    segments: list[dict] = []
    for bucket in grouped.values():
        ranges = _merge_turn_ranges(bucket['raw_ranges'])
        msg_nums = sorted(bucket['message_numbers'])
        overall_range = [ranges[0][0], ranges[-1][1]] if ranges else ([msg_nums[0], msg_nums[-1]] if msg_nums else [])
        seg = {
            'project': bucket['project'],
            'ranges': ranges,
            'message_range': overall_range,
            'record_keys': bucket['record_keys'],
            'summaries': bucket['summaries'],
            'record_count': bucket['record_count'],
            'kinds': sorted(bucket['kinds']),
            'message_numbers': msg_nums,
        }
        if bucket['linked_by_cf']:
            seg['linked_projects'] = sorted(bucket['linked_by_cf'].values())
        segments.append(seg)

    segments.sort(
        key=lambda seg: (
            seg['message_range'][0] if seg['message_range'] else float('inf'),
            seg['project'].casefold(),
            seg['project'],
        )
    )
    return segments


@dataclass(frozen=True)
class LensSpec:
    name: str
    prefix: str
    kinds: tuple[str, ...]
    identity_family: str
    allowed_subject_types: tuple[str, ...]
    list_key: str
    owner_only: bool
    has_critic: bool
    prompt_version: str
    wording_reviewed: bool
    build_prompt: Callable[[], str]
    build_schema: Callable[[], dict]
    materialize_item: Callable[[dict, list[dict], int], dict]
    build_critic_prompt: Callable[[], str] | None = None
    build_critic_schema: Callable[[], dict] | None = None
    extra_fields: tuple[str, ...] = field(default_factory=tuple)
    prefilter: Callable[[list[dict]], bool] | None = None
    local_window_chars: int | None = None
    dedupe_key: Callable[[dict], tuple] | None = None


# Verbatim DELIVERABLE v2 (2026-12-03), WORLD Option B tightened (2026-12-02), PROJECT v3 (2026-12-02).
LENS_SPECS: dict[str, LensSpec] = {
    'deliverable': LensSpec(
        name='deliverable',
        prefix='D',
        kinds=('DELIVERABLE',),
        identity_family='deliverable',
        allowed_subject_types=('Artifact',),
        list_key='deliverables',
        owner_only=False,
        has_critic=False,
        prompt_version='v2-eli5-dedup',
        wording_reviewed=True,
        build_prompt=_deliverable_prompt,
        build_schema=_deliverable_schema,
        materialize_item=_materialize_deliverable,
        extra_fields=('deliverable_kind', 'artifact_ref', 'produced_by'),
    ),
    'world': LensSpec(
        name='world',
        prefix='W',
        kinds=('OWNS', 'USES'),
        identity_family='world',
        allowed_subject_types=('Device', 'Service', 'Possession'),
        list_key='items',
        owner_only=True,
        has_critic=False,
        prompt_version='v4-holder-grounded',
        wording_reviewed=True,
        build_prompt=_world_prompt,
        build_schema=_world_schema,
        materialize_item=_materialize_world,
        extra_fields=('holder', 'ended', 'ended_evidence'),
    ),
    # Prefix 'PJ' avoids colliding with combine_layers' 'P' prefix reserved for the principles layer.
    # Verbatim sticky-tab PROJECT segmentation prompt reviewed and approved on 2026-12-02.
    'project': LensSpec(
        name='project',
        prefix='PJ',
        kinds=('PROJECT_STATE',),
        identity_family='project',
        allowed_subject_types=('Project',),
        list_key='segments',
        owner_only=True,
        has_critic=False,
        prompt_version='v3-wholechat-antimerge',
        wording_reviewed=True,
        build_prompt=_project_prompt,
        build_schema=_project_schema,
        materialize_item=_materialize_project,
        extra_fields=('start_turn', 'end_turn', 'summary'),
    ),
    # Prefix 'ST' avoids colliding with combine_layers' K/P/PR/T/S/O and lens D/W/PJ/PH prefixes.
    # Clean-room STATE prompt reviewed & approved on 2026-12-23 (13 real chats, 91.5% F1, 0 span refusals).
    'state': LensSpec(
        name='state',
        prefix='ST',
        kinds=('STATE_EVENT',),
        identity_family='lens:STATE_EVENT',
        allowed_subject_types=STATE_SUBJECT_TYPES,
        list_key='events',
        owner_only=True,
        has_critic=False,
        prompt_version='v1-state-events',
        wording_reviewed=True,
        build_prompt=_state_prompt,
        build_schema=_state_schema,
        materialize_item=_materialize_state,
        extra_fields=('state_kind', 'related_entity'),
        dedupe_key=_state_dedupe_key,
    ),
    # Prefix 'RS' avoids colliding with combine_layers' K/P/PR/T/S/O and lens D/W/PJ/PH/ST prefixes.
    # Reuses core RESONANCE kind and its isolated 'resonance' identity family.
    # 2026-12-27 Seam 4 real-chat eval (18 conversations: 10/10 target recall, 8/8 lookalike rejections, 0 span refusals; Pass-2 15/15 clean subject_types) + owner approval.
    'resonance': LensSpec(
        name='resonance',
        prefix='RS',
        kinds=('RESONANCE',),
        identity_family='resonance',
        allowed_subject_types=RESONANCE_SUBJECT_TYPES,
        list_key='resonances',
        owner_only=True,
        has_critic=False,
        prompt_version='v1-resonance-praise',
        wording_reviewed=True,
        build_prompt=_resonance_prompt,
        build_schema=_resonance_schema,
        materialize_item=_materialize_resonance,
        extra_fields=('valence',),
        prefilter=resonance_prefilter_matches,
        dedupe_key=_resonance_dedupe_key,
    ),
}


def registered_lens_specs() -> dict[str, LensSpec]:
    """Read configured extension lenses while preserving the built-in names."""
    if not owner.has_optional_extension('lens_extensions'):
        return LENS_SPECS
    return {**owner.load_optional_extension('lens_extensions').LENS_SPECS, **LENS_SPECS}


def materialize_lens_output(lens: str, raw_output: dict, messages: list[dict]) -> tuple[list[dict], list[dict]]:
    """Deterministically materialize & floor-check a raw lens JSON output into `(accepted, refused)`."""
    spec = registered_lens_specs().get(lens)
    if spec is None:
        raise ValueError(f'Unknown clean-room lens: {lens!r}')
    raw_items = raw_output.get(spec.list_key)
    if not isinstance(raw_items, list):
        raise ValueError(f'Lens {lens!r} output must include list key {spec.list_key!r}')
    accepted: list[dict] = []
    refused: list[dict] = []
    for raw_item in raw_items:
        if not isinstance(raw_item, dict):
            refused.append({'raw': raw_item, 'problems': ['item_not_object']})
            continue
        try:
            rec = spec.materialize_item(raw_item, messages, len(accepted) + 1)
            if rec is not None:
                accepted.append(rec)
        except (evidence_spans.SpanRefused, ValueError, KeyError) as exc:
            refused.append(dict(raw_item, problems=[f'{type(exc).__name__}: {exc}']))
    return accepted, refused


def build_live_packet(
    lens: str,
    messages: list[dict],
    note: str = '',
    known_projects: list[str] | tuple[str, ...] | None = None,
    prior_context: list[dict] | tuple[dict, ...] | None = None,
    compact_assistant: bool | None = None,
    screen_list=None,
) -> dict | None:
    """Plug-in seam called by `wary.extract.live_ingest._resolve_lens_packet()` and batch staging.

    Returns `None` for core V1 layers (`governing`, `principles`, `standing`, `open`)
    so existing core layer prompts stay untouched; builds packets for clean-room lenses.
    Owner-only lenses (`world`, `project`, `state`, `resonance`) default to compact-assistant whole-chat rendering.
    """
    from wary.intake import scrub
    spec = registered_lens_specs().get(lens)
    if spec is None:
        return None
    instruction = spec.build_prompt()
    schema = spec.build_schema()
    safe_note = scrub.redact_context_text(note, screen_list) if (screen_list is not None and screen_list.rule_count > 0 and note) else note
    prefix = (safe_note.rstrip() + '\n\n') if safe_note.strip() else ''
    known_clean: list[str] = []
    if lens == 'project' and known_projects:
        seen_known: set[str] = set()
        for raw_proj in known_projects:
            cleaned = str(raw_proj or '').strip()
            if not cleaned or cleaned.casefold() in seen_known:
                continue
            if screen_list is not None and screen_list.rule_count > 0 and scrub.screen(cleaned, screen_list).flagged:
                continue
            seen_known.add(cleaned.casefold())
            known_clean.append(cleaned)
    known_block = ('KNOWN PROJECTS:\n' + '\n'.join(f'- {name}' for name in known_clean) + '\n\n') if known_clean else ''
    overlap_rendered = render_overlap_context(list(prior_context)) if prior_context else ''
    overlap_block = (overlap_rendered + '\n\n') if overlap_rendered else ''
    use_compact = spec.owner_only if compact_assistant is None else bool(compact_assistant)
    rendered_dialogue = floor_spans.render_gated(
        messages,
        owner_only=spec.owner_only,
        compact_assistant=use_compact,
    )
    source_text = prefix + known_block + overlap_block + rendered_dialogue
    if screen_list is not None and screen_list.rule_count > 0:
        scrub.assert_screen_clean(source_text, screen_list, label=f'stage-3 {lens} packet')
    prompt_text = (
        f'{instruction}\n\n'
        f'OUTPUT CONTRACT: Return ONLY a single valid JSON object matching schema.json '
        f'(no prose before or after JSON). Write it to your assigned output path.\n\n'
        f'{source_text}'
    )
    packet = {
        'lens': spec.name,
        'kinds': list(spec.kinds),
        'list_key': spec.list_key,
        'owner_only': spec.owner_only,
        'compact_assistant': use_compact,
        'dialogue_chars': len(rendered_dialogue),
        'prompt_version': spec.prompt_version,
        'wording_reviewed': spec.wording_reviewed,
        'instruction': instruction,
        'source_text': source_text,
        'prompt_text': prompt_text,
        'schema': schema,
        'instruction_sha256': _sha256(instruction),
        'schema_sha256': _sha256(json.dumps(schema, sort_keys=True)),
    }
    if known_clean:
        packet['known_projects'] = known_clean
    if spec.has_critic and spec.build_critic_prompt and spec.build_critic_schema:
        critic_inst = spec.build_critic_prompt()
        critic_schema = spec.build_critic_schema()
        packet['critic_instruction'] = critic_inst
        packet['critic_schema'] = critic_schema
        packet['critic_instruction_sha256'] = _sha256(critic_inst)
    return packet


# ---------------------------------------------------------------------------
# Unified merge seam & self-contained V1 batch runner (zero private-tree imports)
# ---------------------------------------------------------------------------

def _safe_name(ref: str) -> str:
    return re.sub(r'[^A-Za-z0-9._-]', '_', ref)[:80]


def _write_json_atomic(path: Path, payload: dict | list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(payload, indent=1, ensure_ascii=False), encoding='utf-8')
    tmp.replace(path)


def _layer_relpath(path: Path) -> str:
    resolved = path.resolve()
    return str(resolved.relative_to(owner.ROOT) if resolved.is_relative_to(owner.ROOT) else resolved)


def _source_pins_compatible(base_pin: dict, part_pin: dict) -> bool:
    """Verify two artifacts pin the same source snapshot and growth slice.

    Normal sources match identically. Grown/incremental sources allow a lens staged on
    `<n>.new.json` (`coverage == new_messages`) to merge into a combined artifact built
    from `<n>.json` (`coverage == context + new_messages`) when all invariant source
    identity fields match.
    """
    if base_pin == part_pin:
        return True
    if not isinstance(base_pin, dict) or not isinstance(part_pin, dict):
        return False
    invariant_keys = ('ref', 'source_sha256', 'native_session_id', 'dialogue_sha256', 'new_messages', 'episode_delta')
    if any(base_pin.get(k) != part_pin.get(k) for k in invariant_keys):
        return False
    window_keys = {'coverage', 'coverage_sha256'}
    extra_keys = (set(base_pin) | set(part_pin)) - set(invariant_keys) - window_keys
    if any(base_pin.get(k) != part_pin.get(k) for k in extra_keys):
        return False
    new_msgs = base_pin.get('new_messages')
    if not isinstance(new_msgs, list) or not new_msgs:
        return False
    if 'coverage' in base_pin or 'coverage' in part_pin:
        base_cov = base_pin.get('coverage')
        part_cov = part_pin.get('coverage')
        if not isinstance(base_cov, list) or not isinstance(part_cov, list):
            return False
        if part_cov != new_msgs or not set(part_cov) <= set(base_cov):
            return False
    if base_pin.get('coverage_sha256') and not part_pin.get('coverage_sha256'):
        return False
    return True


def merge_into_combined(
    combined_path: Path,
    lens_artifact_paths: list[Path] | dict[str, Path],
    messages_path: Path | None = None,
) -> dict:
    """Merge clean-room lens `accepted.json` artifact(s) into a combined artifact, preserving `layers` as `dict[str, str]`.

    Shared by both `wary.extract.ingest` and `wary.extract.live_ingest`. Checks `ref`, `source_pin`,
    and duplicate keys, merges graphability/entity receipts, re-runs `records.validate()`, and is
    idempotent on replay when a lens is already recorded in `combined['layers']`.
    """
    from wary.extract import prepare as prep
    from wary.graph import records

    combined_path = Path(combined_path)
    base = json.loads(combined_path.read_text(encoding='utf-8'))
    raw_layers = base.get('layers')
    if isinstance(raw_layers, dict):
        layers = dict(raw_layers)
    elif isinstance(raw_layers, list):
        layers = {str(k): '' for k in raw_layers}
    else:
        layers = {}

    if isinstance(lens_artifact_paths, dict):
        items = [(k, Path(v)) for k, v in lens_artifact_paths.items()]
    else:
        items = [(None, Path(p)) for p in lens_artifact_paths]

    existing_keys = {r['key'] for r in base.get('records') or []}
    records_list = list(base.get('records') or [])
    runs = [base.get('extraction_run') or '']
    merged_counts: dict[str, int] = {}
    skipped: list[str] = []
    parts_loaded: list[dict] = []

    for explicit_name, lpath in items:
        part = json.loads(lpath.read_text(encoding='utf-8'))
        lens_name = explicit_name or str(part.get('layer') or '').strip()
        if not lens_name or lens_name not in registered_lens_specs():
            raise ValueError(f'merge_into_combined: unsupported lens {lens_name!r} from {lpath}')
        if part.get('ref') != base.get('ref'):
            raise ValueError(f'lens {lens_name!r} ref {part.get("ref")!r} != combined ref {base.get("ref")!r}')
        if base.get('source_pin') and part.get('source_pin') and not _source_pins_compatible(base['source_pin'], part['source_pin']):
            raise ValueError(f'lens {lens_name!r} and combined artifact have different source_pin')
        if lens_name in layers:
            skipped.append(lens_name)
            continue
        lens_records = list(part.get('records') or [])
        for rec in lens_records:
            if rec['key'] in existing_keys:
                raise ValueError(f"{base.get('ref')}: duplicate record key {rec['key']!r} while merging lens {lens_name!r}")
            existing_keys.add(rec['key'])
            records_list.append(rec)
        layers[lens_name] = _layer_relpath(lpath)
        if part.get('extraction_run'):
            runs.append(part['extraction_run'])
        merged_counts[lens_name] = len(lens_records)
        parts_loaded.append(part)

    if not merged_counts:
        return dict(ref=base.get('ref'), status='already_merged', merged={}, skipped=skipped)

    merged = dict(
        base,
        records=records_list,
        layers=layers,
        extraction_run='+'.join(x for x in runs if x),
        coverage_gaps=records.merge_coverage_gaps(
            *(a.get('coverage_gaps', '') for a in (base, *parts_loaded))),
    )
    merged.update(records.graphability_scope(base, *parts_loaded))
    for part in parts_loaded:
        merged.update(prep.merge_entity_receipts(merged, part))

    if messages_path is not None and Path(messages_path).is_file():
        msgs = json.loads(Path(messages_path).read_text(encoding='utf-8'))
        checked = records.validate({'records': merged['records'], 'coverage_gaps': ''}, msgs)
        if checked['problems']:
            raise ValueError(f"{base.get('ref')}: combined artifact failed validation after lens merge: {checked['problems']}")

    _write_json_atomic(combined_path, merged)
    return dict(ref=base.get('ref'), status='lenses_merged', merged=merged_counts, skipped=skipped,
                total_records=len(merged['records']))


def window_messages(
    messages: list[dict],
    *,
    max_chars: int,
    overlap_turns: int = 2,
    owner_only: bool = True,
    compact_assistant: bool = True,
) -> list[tuple[list[dict], list[dict]]]:
    """Return `[(prior_context, window_msgs), ...]`, preferring one whole-chat pass whenever compacted text fits."""
    if not messages:
        return []
    per_msg = [
        len(floor_spans.render_gated([m], owner_only=owner_only, compact_assistant=compact_assistant))
        for m in messages
    ]
    total_len = sum(per_msg) + 2 * max(0, len(per_msg) - 1)
    if total_len <= max_chars:
        return [([], list(messages))]
    windows: list[tuple[list[dict], list[dict]]] = []
    start = 0
    n = len(messages)
    while start < n:
        end = start + 1
        cur_len = per_msg[start]
        while end < n and cur_len + 2 + per_msg[end] <= max_chars:
            cur_len += 2 + per_msg[end]
            end += 1
        prior = messages[max(0, start - overlap_turns):start] if start > 0 and overlap_turns > 0 else []
        windows.append((list(prior), list(messages[start:end])))
        start = end
    return windows


async def query_known_projects(group: str, ref: str) -> list[str]:
    """Read-only Neo4j lookup of canonical Project names in `group` excluding projects mentioned ONLY in `ref`."""
    from wary.graph import projector as loader
    service = await loader.graphiti(read_only=True, require_reranker=False)
    try:
        driver = service.client.driver
        rows, _, _ = await driver.execute_query(
            owner.schema_text(
                'MATCH ()-[e:RELATES_TO {group_id: $group}]->(p:Entity:Project {group_id: $group}) '
                'WHERE e.wary_current = true '
                "AND (coalesce(e.wary_contract, '') STARTS WITH 'wary-record' OR e.wary_contract = 'wary-project-context') "
                'WITH p.name AS name, collect(DISTINCT e.wary_source_ref) AS refs '
                'WHERE name IS NOT NULL AND trim(name) <> "" '
                'AND any(r IN refs WHERE r IS NOT NULL AND r <> $ref) '
                'RETURN name ORDER BY size(refs) DESC, name LIMIT 100'
            ),
            group=group, ref=ref,
        )
        return [str(r['name']).strip() for r in rows if r.get('name') and str(r['name']).strip()]
    finally:
        await service.client.close()


def _dedupe_lens_records(lens: str, records_list: list[dict]) -> list[dict]:
    """Deterministically deduplicate cross-window records and renumber lens keys cleanly."""
    spec = registered_lens_specs()[lens]
    deduped: list[dict] = []
    seen: dict[tuple, int] = {}
    for rec in records_list:
        if lens == 'world':
            sig = (
                str(rec.get('holder') or owner.owner_name()).casefold(),
                str(rec.get('subject') or '').casefold(),
                str(rec.get('kind') or '').upper(),
            )
            if sig in seen:
                prev = deduped[seen[sig]]
                if rec.get('ended') and not prev.get('ended'):
                    prev['ended'] = True
                    prev['ended_evidence'] = rec.get('ended_evidence') or []
                continue
            seen[sig] = len(deduped)
            deduped.append(dict(rec))
        elif lens == 'deliverable':
            norm_subj = _deliverable_subject(str(rec.get('artifact_ref') or rec.get('subject') or '')).casefold()
            sig = (norm_subj,)
            if sig in seen:
                # Latest revision wins while retaining earlier owner confirmation evidence if latest lacks it.
                prev = deduped[seen[sig]]
                updated = dict(rec)
                prev_ev = list(prev.get('evidence') or [])
                new_ev = list(updated.get('evidence') or [])
                if len(prev_ev) > 1 and len(new_ev) == 1:
                    existing_pairs = {(e.get('message'), e.get('quote')) for e in new_ev}
                    extras = [e for e in prev_ev[1:] if (e.get('message'), e.get('quote')) not in existing_pairs]
                    if extras:
                        updated['evidence'] = new_ev + extras
                deduped[seen[sig]] = updated
                continue
            seen[sig] = len(deduped)
            deduped.append(dict(rec))
        else:
            sig = spec.dedupe_key(rec) if spec.dedupe_key else (
                str(rec.get('subject') or '').casefold(), rec.get('start_turn'), rec.get('end_turn'))
            if sig in seen:
                continue
            seen[sig] = len(deduped)
            deduped.append(dict(rec))
    for idx, rec in enumerate(deduped, 1):
        rec['key'] = f'{spec.prefix}{idx}'
    return deduped


def _lens_model(lens: str, explicit: str | None = None) -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    env_key = f'{lens.upper()}_MODEL'
    return owner.role_model(lens, env_key, owner.role_model('extract', 'EXTRACT_MODEL', owner.DEFAULT_API_MODEL))


def stage_lens(
    lens: str,
    ref: str,
    messages_path: Path,
    run_dir: Path,
    *,
    group: str | None = None,
    known_projects_list: list[str] | None = None,
    model: str | None = None,
    max_tokens: int | None = None,
) -> dict:
    """Run one clean-room lens (`world`, `project`, `deliverable`, `state`, `resonance`) on prepared messages via `calls.call`."""
    from wary.extract import calls
    from wary.extract import gpu
    from wary.extract import prepare as prep
    from wary.graph import records
    from wary.graph import review_queue

    spec = registered_lens_specs().get(lens)
    if spec is None:
        raise ValueError(f'Unknown clean-room lens: {lens!r}')
    source_name = _safe_name(ref)
    out_dir = Path(run_dir).resolve() / lens / source_name
    messages_path = Path(messages_path).resolve()
    messages = json.loads(messages_path.read_text(encoding='utf-8'))
    pin = prep.prepared_pin(messages_path, ref, messages)
    active_group = group or owner.default_group()

    accepted_path = out_dir / 'accepted.json'
    if accepted_path.is_file():
        previous = json.loads(accepted_path.read_text(encoding='utf-8'))
        if previous.get('source_pin') != pin:
            raise ValueError(f'{lens} lens checkpoint differs from prepared source; use a new run')
        previous = records.refresh_graphability(accepted_path, messages, group=active_group)
        return dict(
            status=f'{lens}_extracted',
            ref=ref,
            lens=lens,
            reused=True,
            records=len(previous.get('records') or []),
            refused=len(previous.get('refused') or []),
            path=str(accepted_path),
        )

    active_model = _lens_model(lens, model)
    is_local = calls.local(active_model)
    if spec.prefilter is not None and not spec.prefilter(messages):
        inst_sha = _sha256(spec.build_prompt())
        artifact = {
            'contract': records.CONTRACT,
            'ref': ref,
            'source_pin': pin,
            'extractor': f'rule:{lens}-prefilter',
            'layer': lens,
            'prompt_version': spec.prompt_version,
            'wording_reviewed': spec.wording_reviewed,
            'extraction_run': f'lens-{lens}-prefilter-{uuid.uuid4().hex[:12]}',
            'instruction_sha256': inst_sha,
            'prefilter_skipped': True,
            'refused': [],
            'records': [],
        }
        artifact = records.apply_graphability(artifact, messages, group=active_group)
        _write_json_atomic(out_dir / 'messages.json', messages)
        _write_json_atomic(out_dir / 'records.model.json', {'windows': [], 'prefilter_skipped': True})
        _write_json_atomic(accepted_path, artifact)
        return dict(
            status=f'{lens}_extracted',
            ref=ref,
            lens=lens,
            model=f'rule:{lens}-prefilter',
            windows=0,
            prefilter_skipped=True,
            records=0,
            refused=0,
            path=str(accepted_path),
        )
    use_compact = spec.owner_only
    max_chars = LOCAL_COMPACT_WINDOW_CHARS if is_local else CLOUD_COMPACT_WINDOW_CHARS
    if is_local and spec.local_window_chars is not None:
        max_chars = owner.local_window_chars(spec.local_window_chars)
    elif not use_compact:
        max_chars = owner.local_window_chars(50_000) if is_local else 90_000
    wins = window_messages(
        messages,
        max_chars=max_chars,
        overlap_turns=2,
        owner_only=spec.owner_only,
        compact_assistant=use_compact,
    )
    if spec.owner_only:
        wins = [(prior, part) for prior, part in wins if any((m.get('role') or '').lower() == 'user' for m in part)]

    tok_budget = max_tokens
    if tok_budget is None:
        tok_budget = (LOCAL_WORLD_MAX_TOKENS if lens == 'world' else LOCAL_LENS_MAX_TOKENS) if is_local else CLOUD_LENS_MAX_TOKENS
    effort = owner.local_reasoning_effort(active_model) if is_local else None
    experiment = owner.env('EXPERIMENT') or 'wary-ingest'

    all_accepted: list[dict] = []
    all_refused: list[dict] = []
    raw_windows: list[dict] = []
    receipts: list[str] = []
    inst_sha = ''

    from wary.intake import scrub as _scrub
    loaded_screen = _scrub.ScreenList.load()
    active_screen = loaded_screen if loaded_screen.rule_count > 0 else None
    with (gpu.inference_owner(owner.local_llm_api_base(active_model), f'lenses stage {lens} {active_model}', wait=None) if is_local else contextlib.nullcontext()):
        for idx, (prior, part) in enumerate(wins, 1):
            pkt = build_live_packet(
                lens,
                part,
                known_projects=known_projects_list if lens == 'project' else None,
                prior_context=prior if prior else None,
                compact_assistant=use_compact,
                screen_list=active_screen,
            )
            assert pkt is not None
            inst_sha = pkt['instruction_sha256']
            ck_key = calls.key(active_model, pkt['instruction'], pkt['source_text'], pkt['schema'], effort=effort)
            ck_path = out_dir / 'calls' / f'w{idx}-{ck_key}.json'
            raw_out, rid = calls.call(
                pkt['instruction'],
                pkt['source_text'],
                pkt['schema'],
                f'lens_{lens}',
                dict(stage=f'lens:{lens}', ref=ref, window=f'{idx}/{len(wins)}'),
                tok_budget,
                active_model,
                effort=effort,
                experiment=experiment,
                lane=f'lens_{lens}',
                checkpoint=ck_path,
            )
            raw_windows.append(dict(window=idx, receipt_id=rid, output=raw_out))
            if rid:
                receipts.append(rid)
            acc, ref_items = materialize_lens_output(lens, raw_out, part)
            all_accepted.extend(acc)
            all_refused.extend(dict(r, window=idx) for r in ref_items)

    deduped = _dedupe_lens_records(lens, all_accepted)
    artifact = {
        'contract': records.CONTRACT,
        'ref': ref,
        'source_pin': pin,
        'extractor': active_model,
        'layer': lens,
        'prompt_version': spec.prompt_version,
        'wording_reviewed': spec.wording_reviewed,
        'extraction_run': '+'.join(receipts) or f'lens-{lens}-{uuid.uuid4().hex[:12]}',
        'instruction_sha256': inst_sha,
        'refused': all_refused,
        'records': deduped,
    }
    artifact = records.apply_graphability(artifact, messages, group=active_group)
    checked = records.validate({'records': artifact['records'], 'coverage_gaps': ''}, messages)
    if checked['problems']:
        raise ValueError(f'{ref}: {lens} lens records failed validation: {checked["problems"]}')
    if lens == 'project':
        artifact['project_segments'] = segment_conversation_projects(artifact['records'])

    _write_json_atomic(out_dir / 'messages.json', messages)
    _write_json_atomic(out_dir / 'records.model.json', {'windows': raw_windows})
    _write_json_atomic(accepted_path, artifact)
    if artifact.get('refused'):
        review_queue.from_refused(accepted_path)

    return dict(
        status=f'{lens}_extracted',
        ref=ref,
        lens=lens,
        model=active_model,
        windows=len(wins),
        records=len(artifact['records']),
        refused=len(artifact.get('refused') or []),
        path=str(accepted_path),
    )


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, 'reconfigure') and (getattr(sys.stdout, 'encoding', '') or '').lower().replace('_', '').replace('-', '') != 'utf8':
        sys.stdout.reconfigure(encoding='utf-8', errors=getattr(sys.stdout, 'errors', None))
    ap = argparse.ArgumentParser(prog='wary.extract.lenses', description='Clean-room lens batch runner (known|stage|merge)')
    sub = ap.add_subparsers(dest='cmd', required=True)

    p_known = sub.add_parser('known', help='Read canonical known project names from Neo4j for a source')
    p_known.add_argument('ref')
    p_known.add_argument('--run', type=Path, required=True)
    p_known.add_argument('--group', help='Target group (defaults to the configured graph group)')

    p_stage = sub.add_parser('stage', help='Run one clean-room lens over prepared messages')
    p_stage.add_argument('lens', choices=sorted(registered_lens_specs()))
    p_stage.add_argument('ref')
    p_stage.add_argument('messages', type=Path)
    p_stage.add_argument('--run', type=Path, required=True)
    p_stage.add_argument('--group')
    p_stage.add_argument('--known-file', type=Path, help='Optional JSON file written by `known`')
    p_stage.add_argument('--model')

    p_merge = sub.add_parser('merge', help='Merge one or more staged clean-room lens artifacts into combined/accepted.json')
    p_merge.add_argument('combined', type=Path)
    p_merge.add_argument('messages', type=Path)
    p_merge.add_argument('artifacts', type=Path, nargs='+')

    args = ap.parse_args(argv)
    owner.load_env_defaults()
    if args.cmd == 'known':
        from wary.intake import scrub as _scrub
        group = args.group or owner.default_group()
        projects = asyncio.run(query_known_projects(group, args.ref))
        active_screen = _scrub.ScreenList.load()
        if active_screen.rule_count > 0:
            projects = [p for p in projects if not _scrub.screen(str(p), active_screen).flagged]
        out_path = args.run.resolve() / 'project' / _safe_name(args.ref) / 'known.json'
        _write_json_atomic(out_path, dict(ref=args.ref, group=group, known_projects=projects))
        print(json.dumps(dict(status='lenses_known', ref=args.ref, count=len(projects), path=str(out_path)), ensure_ascii=False))
        return 0
    if args.cmd == 'stage':
        known_list = None
        if args.known_file and args.known_file.is_file():
            known_list = (json.loads(args.known_file.read_text(encoding='utf-8')).get('known_projects') or [])
        summary = stage_lens(
            args.lens,
            args.ref,
            args.messages,
            args.run,
            group=args.group,
            known_projects_list=known_list,
            model=args.model,
        )
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    res = merge_into_combined(args.combined, list(args.artifacts), messages_path=args.messages)
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
