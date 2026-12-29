"""Accepted memory records (contract wary-record): validate, accept, project into a development group, read back.

Contract and mapping: docs/RECORD-CONTRACT.md. The loader's `--records` mode
calls `project` after its usual admission and Scrub gates. Projection writes through Graphiti's persistence
methods only (EpisodicNode/EntityNode/EntityEdge/EpisodicEdge.save), never add_episode or add_triplet, so no
extraction or deduplication call is made; the LLM client is blocked while it runs.
"""
from __future__ import annotations

from datetime import datetime, timezone
import copy
import hashlib
import json
import os
from pathlib import Path
import math
import re
import sys
import uuid as uuidlib
import warnings

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.graph import identity
from wary.intake import owner
from wary.graph import person_names
from wary.recall import selection_representation
from wary.recall import supersession
from wary.extract import prepare
from wary.extract.evidence_spans import quote_origin

CONTRACT = owner.contract('record')
# Production names carry no version suffix: schema transitions archive and reload rather than upgrading in place.
# The extractor writes no `changes`; accept() sets it empty on every record, and the currency stage relates new
# records to prior ones through wary_relations (wary/graph/currency.py).
# LEGACY: prior contract label kept only so existing content-addressed artifacts remain readable under the same digest.
LEGACY = (owner.contract('record-5'),)
# Committed records the reader serves, each as written under its own contract.
# Only `STARTS WITH 'wary-record'` is ever a prefix test, and no other contract starts with wary-record; the rest are
# compared whole, so wary-email and wary-email-project (or wary-project and wary-project-context) never match each other.
SERVED = (owner.contract('record'), owner.contract('link'), owner.contract('email'), owner.contract('email-project'), owner.contract('project'), owner.contract('philosophy'), owner.contract('world'),
          owner.contract('project-context'), owner.contract('observation'), owner.contract('resonance'))
LINK_KINDS = ('REFERENCE', 'REACTION')
EMAIL_KINDS = ('QUOTES', 'SERVES')
PHILOSOPHY_KINDS = ('PHILOSOPHY',)
WORLD_KINDS = ('OWNS', 'USES')
DELIVERABLE_KINDS = ('DELIVERABLE',)
STATE_KINDS = ('STATE_EVENT',)
# Side passes beside the record contract that carry wary_source_ref and wary_logical_id: a revision of the source's records
# neither retires nor relinks them, and the relation pass doesn't relate them.
SIDE_CONTRACTS = (owner.contract('link'), owner.contract('philosophy'), owner.contract('project-context'), owner.contract('facet'), owner.contract('observation'), owner.contract('resonance'))
ACTS = ('adopted', 'rejected', 'deferred')
ROOT = owner.ROOT
NAMESPACE = uuidlib.UUID('6f0c7a52-3d1e-4b8a-9c55-2f1e8d0b7a10')
# INTERPRETATION and COMMITMENT are written by the open layer (wary/extract/layer_open.py).
KINDS = ('PROPOSAL', 'DECISION', 'REQUIREMENT', 'PREFERENCE', 'QUESTION', 'OPTION', 'HYPOTHESIS', 'CORRECTION',
         'STATUS', 'PRINCIPLE', 'RESONANCE', 'INTERPRETATION', 'COMMITMENT')
PROJECT_KINDS = ('PROJECT_PURPOSE', 'PROJECT_ROLE', 'PROJECT_STATE', 'PROJECT_RISK', 'PROJECT_GAIN', 'PROJECT_LINK',
                 'PROJECT_RESPONSIBILITY')
# Shared read and clean-room lenses (wary/extract/lenses.py): lens kinds projected under the record contract.
LENS_KINDS = PROJECT_KINDS + PHILOSOPHY_KINDS + DELIVERABLE_KINDS + WORLD_KINDS + STATE_KINDS
LIBRARIAN_KINDS = tuple(dict.fromkeys(KINDS + LINK_KINDS + EMAIL_KINDS + PHILOSOPHY_KINDS + WORLD_KINDS + LENS_KINDS + ('PART_OF',)))
# Owner-reviewed cross-project structural bridges (contract wary-librarian-bridge):
# never in SERVED, KINDS, LENS_KINDS, or LIBRARIAN_KINDS so they never masquerade as owner claims.
BRIDGE_KINDS: tuple[str, ...] = ('GOVERNS', 'DEPENDS_ON', 'RUNS_ON')
# The thin edge an add is projected as (Project addressable, facet queryable), never served or related as a claim of
# its own: not in SERVED, and in SIDE_CONTRACTS below. Its name must not start with wary-record (see above).
FACET_CONTRACT = owner.contract('facet')
ROLES = ('conversation_assistant', 'other_named', 'unidentified')
STANCES = ('stated', 'proposed', 'adopted', 'rejected', 'deferred', 'open')
SUBJECT_TYPES = ('Person', 'Assistant', 'Organization', 'Project', 'Topic', 'Device', 'Software', 'Artifact', 'Event',
                 'Location', 'Possession', 'Service')
UNIDENTIFIED = 'shared text (author not identified)'
DEV_PREFIX = owner.DEV_PREFIX
# Conversation-export fields that change when the same chat grows or is touched, and so describe the export, not any
# one message. Updated_at changes without changing message identity or content; projection ignores only MUTABLE_CONVERSATION_FIELDS.
MUTABLE_CONVERSATION_FIELDS = ('updated_at',)


def allowed_roles() -> tuple[str, ...]:
    return tuple(dict.fromkeys((owner.owner_role(), *owner.owner_legacy_roles(), *ROLES)))


def digest(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def plain(text: str) -> str:
    """Comparison form for quotes: case, whitespace, curly quotes and markdown marks don't count."""
    text = text.replace('’', "'").replace('‘', "'").replace('“', '"').replace('”', '"')
    text = re.sub(r'[*_`#>|]', '', text)
    return ' '.join(text.lower().split())


def quote_parts(quote: str) -> list[str]:
    """Models join excerpts with ellipses; each excerpt must appear."""
    parts = re.split(r'\.\.\.|…', quote)
    return [p for p in (plain(p).strip(' "\'.,;:') for p in parts) if len(p) > 3]


# A no-break or other Unicode space is the same space to a reader: a quote typed with an ordinary space where the
# source has U+00A0 is still word for word (2026-10-28, codex 09-25 K9: review tried to "restore" the NBSP, emitted
# a mangled escape, and the check refused its own edit). One character for one, so offsets into the source hold.
SPACES = str.maketrans(dict.fromkeys('            '
                                     '   　', ' '))


def spaced(text: str) -> str:
    return text.translate(SPACES)


def exact_parts(quote: str) -> list[str]:
    parts = re.split(r'\.\.\.|…', spaced(quote))
    return [p for p in (p.strip().strip('"\'“”‘’').strip() for p in parts) if p]


def ordered_spans(parts: list[str], text: str) -> list[tuple[int, int]] | None:
    """Locate non-overlapping excerpts in source order; repeated words consume distinct spans."""
    spans, end = [], 0
    for part in parts:
        start = text.find(part, end)
        if start < 0:
            return None
        end = start + len(part)
        spans.append((start, end))
    return spans if spans else None


def repair_quote(quote: str, text: str) -> dict | None:
    """Mark omitted lines, never change words. Only failed multiline quotes with exact ordered lines qualify.

    Offsets are into the source (Unicode spaces are compared one for one). This repairs syntax, not meaning.
    Existing explicit ellipses are handled by match, not guessed here.
    """
    if match(quote, text) != 'none' or '...' in quote or '…' in quote:
        return None
    lines = [line.strip() for line in spaced(quote).split('\n') if line.strip()]
    if len(lines) < 2:
        return None
    spans = ordered_spans(lines, spaced(text))
    if spans is None:
        return None
    repaired = text[spans[0][0]:spans[0][1]]
    omitted = False
    for (_, end), (start, stop) in zip(spans, spans[1:]):
        gap = text[end:start]
        omitted |= bool(gap.strip())
        repaired += (' ... ' if gap.strip() else gap) + text[start:stop]
    if not omitted or match(repaired, text) != 'exact':
        return None
    return dict(quote=repaired, original=quote, spans=[list(s) for s in spans])


def repair_record_quotes(record: dict, messages: list[dict]) -> None:
    """Acceptance-only repair; raw model output and pure validation remain untouched."""
    by_n = {m['n']: m['text'] for m in messages}
    evidence = record.get('evidence', []) + [e for a in record.get('adoption', [])
                                            for e in a.get('evidence', []) if 'message' in e]
    for e in evidence:
        if e.get('message') not in by_n:
            continue
        repair = repair_quote(e['quote'], by_n[e['message']])
        if repair:
            e['quote'] = repair['quote']
            e['quote_repair'] = dict(method='ordered-exact-lines', original=repair['original'], spans=repair['spans'])
            e['match'] = 'exact'


def match(quote: str, text: str) -> str:
    """exact: every excerpt is a byte-for-byte substring, Unicode spaces read as a space; normalized: only after
    plain(); else none. A normalized match is never presented as a verbatim quotation."""
    text = spaced(text)
    exact = exact_parts(quote)
    if ordered_spans(exact, text) is not None:
        return 'exact'
    # quote_parts is a retrieval helper that drops short fragments; validation must check every excerpt.
    loose = [plain(p).strip(' "\'.,;:') for p in exact]
    if loose and all(loose) and ordered_spans(loose, plain(text)) is not None:
        return 'normalized'
    return 'none'


LIST_ITEM = re.compile(r'^\s*(?:[-*•]|\d+[.)])\s+')
SENTENCE_CAP = 600  # characters of a widened span kept, centred on the span, when a "sentence" runs on


def span_bounds(quote: str, text: str) -> tuple[int, int] | None:
    """Where an exact quote's excerpts sit in the message: from the first excerpt's start to the last one's end."""
    parts = exact_parts(quote)
    text = spaced(text)
    spans = ordered_spans(parts, text)
    if spans is None:
        return None
    return spans[0][0], spans[-1][1]


def sentence_of(quote: str, text: str, bounds=None) -> str | None:
    """The whole sentence or list item holding an exact quote (2026-10-22, evidence packet: a span cut mid-sentence
    proves the words exist but not what they meant). A list item keeps its lead-in line. None when not exact."""
    bounds = bounds if bounds is not None else span_bounds(quote, text)
    if bounds is None:
        return None
    start, end = bounds
    line_start = text.rfind('\n', 0, start) + 1
    line_end = text.find('\n', end)
    line_end = len(text) if line_end < 0 else line_end
    line = text[line_start:line_end]
    if LIST_ITEM.match(line):
        lead, cursor = '', line_start - 1
        while cursor > 0:
            prev_start = text.rfind('\n', 0, cursor) + 1
            prev = text[prev_start:cursor]
            if prev.strip() and not LIST_ITEM.match(prev):
                # The lead-in is the sentence that introduces the list, not the whole paragraph before it.
                lead = re.split(r'(?<=[.!?])\s+', prev.strip())[-1] + '\n'
                break
            cursor = prev_start - 1
        item = line.strip()
        if len(item) > SENTENCE_CAP:
            item = item[:SENTENCE_CAP] + '…'
        return lead + item
    else:
        ends = [m.end() for m in re.finditer(r'[.!?](?=\s)', text[line_start:start])]
        s = line_start + (ends[-1] if ends else 0)
        m = re.search(r'[.!?](?=\s|$)', text[end:line_end])
        e = end + m.end() if m else line_end
        found = text[s:e].strip()
        if len(found) > SENTENCE_CAP:  # a run-on "sentence": keep the stretch centred on the span
            middle = (start + end) // 2 - s
            lo = max(0, min(len(found) - SENTENCE_CAP, middle - SENTENCE_CAP // 2))
            found = ('…' if lo else '') + found[lo:lo + SENTENCE_CAP] + ('…' if lo + SENTENCE_CAP < len(found) else '')
        return found


QUOTED = re.compile(r'^\s*>')
REPLY_MARK = re.compile(r'^\s*<!--\s*reply\b')


def reply_under(text: str, line_index: int) -> str | None:
    """Owner's words directly under a quoted ('>') block that starts at or contains line line_index: from the end of
    that block to the next quoted block or reply marker."""
    lines = text.split('\n')
    i = line_index
    while i < len(lines) and QUOTED.match(lines[i]):
        i += 1
    out = []
    while i < len(lines) and not QUOTED.match(lines[i]) and not REPLY_MARK.match(lines[i]):
        out.append(lines[i])
        i += 1
    # Two or more blank lines is where the user moves on to another point in the same message.
    said = re.split(r'\n\s*\n\s*\n', '\n'.join(out).strip())[0].strip()
    if len(said) > SENTENCE_CAP:
        said = said[:SENTENCE_CAP] + '…'
    return said or None


def quoted_context(quote: str, text: str, bounds=None) -> dict:
    """For a span in an owner message: whether it sits in a '>' block the user quoted (the words are someone else's,
    nested in their turn), and what the user wrote under that block."""
    bounds = bounds if bounds is not None else span_bounds(quote, text)
    if bounds is None:
        return {}
    index = text.count('\n', 0, bounds[0])
    if not QUOTED.match(text.split('\n')[index]):
        return {}
    return dict(quoted=True, reply=reply_under(text, index))


def reply_to(quote: str, later: list[dict]) -> dict:
    """For a span in an assistant's message: the owner's reply under it when the next user message quotes it back."""
    probe = plain(next(iter(exact_parts(quote)), ''))[:60]
    for m in later:
        if m.get('role') == 'assistant':
            break
        if m.get('role') != 'user' or len(probe) < 12:
            continue
        lines = (m.get('text') or '').split('\n')
        for i, line in enumerate(lines):
            if QUOTED.match(line) and probe in plain(line):
                said = reply_under(m['text'], i)
                if said and quote_origin(m, said) == 'speaker':
                    return dict(reply=said, reply_message=m['n'])
    return {}


def mid_sentence(quote: str, text: str) -> bool:
    """A span that starts or ends inside a sentence: a review flag, not a refusal."""
    bounds = span_bounds(quote, text)
    if bounds is None:
        return False
    start, end = bounds
    before = text[:start].rstrip(' \t')
    starts_clean = not before or before[-1] in '\n.!?:"“(' or LIST_ITEM.match(text[text.rfind('\n', 0, start) + 1:end])
    after = text[end:]
    ends_clean = text[:end].rstrip()[-1:] in ('.', '!', '?', '"', '”', ')') or not after.strip() or after.startswith('\n')
    return not (starts_clean and ends_clean)


def verbatim(records: dict, messages: list[dict]) -> list[dict]:
    """A stated principle keeps the owner's exact words (preserving capitalization): outside [brackets],
    which may only add context, every excerpt is byte for byte in one of their cited messages. An adopted principle is its
    author's words the same way, in the messages its evidence cites ("word for word"). Proposed principles
    are the extractor's generalization and aren't checked."""
    text = {m['n']: m for m in messages if m['role'] == 'user'}
    anyone = {m['n']: m for m in messages}
    problems = []
    for r in records['records']:
        if r['kind'] != 'PRINCIPLE' or r['stance'] not in ('stated', 'adopted'):
            continue
        said = text if r['stance'] == 'stated' else anyone
        cited = [(said[e['message']], e) for e in r['evidence'] if e.get('message') in said]
        def supported(part, message, evidence):
            if part not in spaced(message['text']):
                return False
            if r['stance'] != 'stated' and r.get('actor_role') in ('other_named', 'unidentified'):
                return True
            if (evidence.get('evidence_range') and part in spaced(evidence['quote'])
                    and quote_origin(message, evidence['quote'], evidence=evidence) == 'speaker'):
                return True
            return quote_origin(message, part) == 'speaker'
        parts = exact_parts(re.sub(r'\[[^\]]*\]', '...', r['statement']))
        missing = [p for p in parts if not any(supported(p, m, e) for m, e in cited)]
        if not parts or missing:
            problems.append(dict(key=r['key'], problems=[f"{r['stance']} principle not verbatim: {p[:80]}" for p in missing]
                                 or [f"{r['stance']} principle has no words of its author outside brackets"]))
    return problems


def _evidence_origin(message: dict, evidence: dict, *, scrubbed: bool = False) -> str:
    origin = quote_origin(message, evidence.get('quote'), evidence=evidence)
    if origin != 'unknown':
        return origin
    if scrubbed and evidence.get('match') == 'scrubbed':
        saved = evidence.get('evidence_origin')
        if saved in ('speaker', 'attachment', 'placeholder'):
            return saved
        if isinstance(evidence.get('quote'), str) and evidence['quote'].strip():
            return 'speaker'
    return 'unknown'


def check_evidence(evidence, by_n, label, problems, flags, *, scrubbed: bool = False):
    roles = set()
    for e in evidence:
        m = by_n.get(e['message'])
        if not m:
            problems.append(f"{label}: unknown message {e['message']}")
            continue
        if _evidence_origin(m, e, scrubbed=scrubbed) == 'speaker':
            roles.add(m['role'])
        if e.get('quote_repair'):
            flags.append(f"{label}: quote repaired with explicit omissions in [{e['message']}] (ordered exact lines)")
        if scrubbed and e.get('match') == 'scrubbed':
            flags.append(f"{label}: quote sanitized by scrub post-check in [{e['message']}] (non-verbatim)")
            continue
        found = match(e['quote'], m['text'])
        if found == 'none':
            problems.append(f"{label}: quote not in [{e['message']}]: {e['quote'][:80]}")
        elif found == 'normalized':
            flags.append(f"{label}: quote matches [{e['message']}] only after normalization: {e['quote'][:80]}")
        elif mid_sentence(e['quote'], m['text']):
            flags.append(f"{label}: quote cut mid-sentence in [{e['message']}]: {e['quote'][:80]}")
    return roles


def check_pressed(pressed: dict | None, problems: list) -> bool:
    """True when a ☆ press event file exists, records a RESONANCE and says when it was pressed."""
    if not pressed:
        return False
    try:
        event = json.loads((ROOT / pressed['path']).read_text(encoding='utf-8'))
    except (KeyError, OSError, ValueError):
        problems.append(f"pressed: no readable event at {pressed.get('path')}")
        return True
    if event.get('kind') != 'RESONANCE' or not event.get('at'):
        problems.append(f"pressed: {pressed['path']} is not a RESONANCE press with a time")
    return True


def check_external(e: dict) -> str | None:
    """Evidence outside the capture: the quote must appear verbatim in the named repository file, and the
    clarification must say when it was stated, because that is when the decision it establishes was made."""
    try:
        stated_at(e)
    except (KeyError, ValueError):
        return f"external evidence without a valid stated_at: {e.get('external')}"
    path = (ROOT / e['external']).resolve()
    if ROOT not in path.parents or not path.is_file():
        return f"external evidence file not in the repository: {e['external']}"
    if e['quote'] not in path.read_text(encoding='utf-8'):
        return f"external quote not in {e['external']}: {e['quote'][:80]}"
    return None


def stated_at(e: dict) -> datetime:
    at = datetime.fromisoformat(e['stated_at'])
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


SUBJECT_MAX_CHARS = 80
_INTERNAL_SENTENCE_RE = re.compile(r'\b([A-Za-z]{2,})([.!?])\s+[A-Z]')
_NON_SENTENCE_ABBREVS = frozenset({
    'inc', 'corp', 'ltd', 'dept', 'rev', 'ver', 'dr', 'mr', 'mrs', 'ms', 'st', 'jr', 'sr', 'vs', 'etc',
})
_URI_OR_PATH_RE = re.compile(r'^(?:[A-Za-z][A-Za-z0-9+.-]*://|[A-Za-z]:[/\\]|/|~/)')


def _has_internal_sentence(text: str, words: list[str]) -> bool:
    """True when multi-word prose contains an internal sentence boundary (excluding short names and corporate abbrevs)."""
    if len(words) < 5:
        return False
    for match in _INTERNAL_SENTENCE_RE.finditer(text):
        word, punct = match.group(1).lower(), match.group(2)
        if punct == '.' and word in _NON_SENTENCE_ABBREVS:
            continue
        return True
    return False


def subject_bloat_flags(subject: str, subject_type: str = '') -> list[str]:
    """Non-blocking review flags for bloated, sentence-length, or comma-list record subjects.

    Flags never refuse or drop an owner record; they surface noisy entity names for review.
    """
    subj = ' '.join(str(subject or '').split()).strip()
    if not subj:
        return []
    flags: list[str] = []
    if len(subj) > SUBJECT_MAX_CHARS:
        flags.append(f'subject: bloated name ({len(subj)} chars > {SUBJECT_MAX_CHARS}): {subj[:80]}')
    words = subj.split()
    is_path_like = bool(_URI_OR_PATH_RE.match(subj)) and len(words) == 1
    if not is_path_like and (
        _has_internal_sentence(subj, words)
        or (len(words) >= 6 and subj[-1] in '.?!' and not _FILE_EXT_RE.search(subj))
    ):
        flags.append(f'subject: sentence-like subject ({len(subj)} chars): {subj[:80]}')
    if subject_type != 'Person' and len(subj) > 40:
        parts = [p.strip() for p in subj.split(',') if p.strip()]
        if len(parts) >= 3:
            flags.append(f'subject: comma-list subject ({len(subj)} chars): {subj[:80]}')
    return flags


def validate(records: dict, messages: list[dict]) -> dict:
    """Code checks only; meaning is the reviewer's. Returns problems and flags per key, and coverage."""
    by_n = {m['n']: m for m in messages}
    who = owner.owner_name()
    scrubbed = bool(records.get('scrubbed'))
    problems, flags_out, keys = [], [], []
    for r in records['records']:
        found, flags = [], []
        if r['key'] in keys:
            found.append('duplicate key')
        for field, allowed in (('kind', KINDS + LENS_KINDS), ('actor_role', allowed_roles()), ('stance', STANCES),
                               ('subject_type', SUBJECT_TYPES)):
            if r[field] not in allowed:
                found.append(f'{field} not in contract: {r[field]}')
        if r['actor_role'] == 'other_named' and not r['actor_name'].strip():
            found.append('other_named without actor_name')
        flags.extend(subject_bloat_flags(r.get('subject') or '', r.get('subject_type') or ''))
        roles = check_evidence(r['evidence'], by_n, 'evidence', found, flags, scrubbed=scrubbed)
        if r.get('ended_evidence'):
            check_evidence(r['ended_evidence'], by_n, 'ended_evidence', found, flags, scrubbed=scrubbed)
        # An explicit star/reaction press without a message uses its event record.
        if owner.is_owner_role(r['actor_role']) and 'user' not in roles and not check_pressed(r.get('pressed'), found):
            found.append(f"actor {r['actor_role']} but no evidence from {who}'s messages")
        if r['actor_role'] == 'conversation_assistant' and 'assistant' not in roles:
            found.append('actor conversation_assistant but no assistant evidence')
        # A DECISION belongs to the owner. When it is explicit acceptance, rejection or deferral of another
        # author's proposal, actor_role and evidence stay the proposer's and the act is the adoption entry, with
        # its own evidence: in the source, or a later explicit clarification, which makes the decision at that
        # later time. A proposal never answered stays a PROPOSAL.
        acts = {a['stance'] for a in r.get('adoption', [])}
        if not owner.is_owner_role(r['actor_role']):
            if len(acts) > 1:
                found.append(f"conflicting acts by {who}: {sorted(acts)}")
            elif acts and r['kind'] == 'PRINCIPLE':
                # A principle someone else wrote and the owner adopted keeps its author verbatim with adoption.
                # Rejected or deferred guidance stays a governing DECISION.
                if acts != {'adopted'} or r['stance'] != 'adopted':
                    found.append(f"a principle from another author is stored only when {who} adopted it, with stance adopted")
            elif acts and (r['kind'] != 'DECISION' or r['stance'] not in acts):
                found.append(f"{who}'s explicit act on another author's proposal is a DECISION with that stance")
            if r['kind'] == 'DECISION' and not acts:
                found.append(f"DECISION on another author's proposal without {who}'s explicit act")
            if r['stance'] in ACTS and not acts:
                found.append(f"stance {r['stance']} on another author's record without {who}'s explicit act")
        if 'adoption' in r:
            if owner.is_owner_role(r['actor_role']) and r['adoption']:
                found.append(f'adoption on a record {who} authored')
            for a in r['adoption']:
                if not owner.is_owner_role(a['by']) or a['stance'] not in ('adopted', 'rejected', 'deferred'):
                    found.append(f"adoption not by owner role or invalid stance {a['stance']}")
                if a.get('origin') == 'later_clarification':
                    for e in a['evidence']:
                        issue = check_external(e)
                        if issue:
                            found.append('adoption: ' + issue)
                elif 'user' not in check_evidence(a['evidence'], by_n, 'adoption', found, flags, scrubbed=scrubbed):
                    found.append(f"adoption without evidence from {who}'s messages")
                if a.get('origin') != 'later_clarification':
                    proposals = [e['message'] for e in r['evidence'] if 'message' in e]
                    replies = [e['message'] for e in a['evidence'] if 'message' in e]
                    if proposals and replies and max(replies) < min(proposals):
                        found.append('adoption evidence precedes the cited proposal')
        for c in r.get('changes') or []:  # an extractor response has none until accept() sets it empty
            if c['key'] not in keys:
                found.append(f"changes {c['key']}, not an earlier record")
        keys.append(r['key'])
        if found:
            problems.append(dict(key=r['key'], problems=found))
        if flags:
            flags_out.append(dict(key=r['key'], flags=flags))
    cited = {e['message'] for r in records['records'] for e in r['evidence'] + [
        x for a in r.get('adoption', []) for x in a['evidence'] if 'message' in x]}
    uncited = [m['n'] for m in messages if m['role'] == 'user' and m['n'] not in cited]
    return dict(contract=CONTRACT, records=len(records['records']), problems=problems, flags=flags_out,
                uncited_user_messages=uncited, coverage_gaps=records.get('coverage_gaps', ''))


def accept(run_dir: Path) -> dict:
    """Apply review-edits.json to the raw records; write accepted.json. Raw output stays untouched."""
    run_dir = Path(run_dir)
    from wary.extract.prepare import validate_window_completion
    validate_window_completion(run_dir)
    meta = json.loads((run_dir / 'meta.json').read_text(encoding='utf-8'))
    raw = json.loads((run_dir / 'records.json').read_text(encoding='utf-8'))
    messages = json.loads((run_dir / 'messages.json').read_text(encoding='utf-8'))
    edits = json.loads((run_dir / 'review-edits.json').read_text(encoding='utf-8'))
    run = json.loads((run_dir / 'run.json').read_text(encoding='utf-8'))
    if meta['contract'] not in (CONTRACT, *LEGACY):
        raise ValueError(f"unknown contract {meta['contract']}")
    # A deep copy: matches are stamped onto evidence below, and raw_sha256 must hash the file as written.
    working = json.loads(json.dumps(raw))
    by_key = {r['key']: dict(r) for r in working['records']}
    # The model writes no changes; every derived record carries an empty list (raw records.json untouched).
    for r in by_key.values():
        r['changes'] = []
    for r in by_key.values():
        # The model's own adoption entries are its reading until review confirms them.
        r['adoption'] = [dict(a) if a.get('origin') else dict(a, origin='model', reviewed=False)
                         for a in r.get('adoption', [])]
    status = {k: 'accepted' for k in by_key}
    restored = add_backs(meta, edits, by_key, run_dir)
    for edit in edits['edits']:
        if edit['action'] == 'add_record':
            # A record the extractor missed, written by the reviewer with source evidence; validated like any other.
            record = dict(edit['record'])
            record['changes'] = []
            if record.get('key') in by_key:
                raise ValueError(f"add_record key {record.get('key')} already exists")
            record['adoption'] = [dict(a, origin='review', reviewed=True) for a in record.get('adoption', [])]
            by_key[record['key']] = record
            status[record['key']] = 'added'
            continue
        key = edit['key']
        if key not in by_key:
            raise ValueError(f'edit for unknown record {key}')
        if edit['action'] == 'reject':
            status[key] = 'restored' if key in restored else 'rejected'
        elif edit['action'] == 'replace':
            if edit['field'] not in by_key[key] or edit['field'] in ('key', 'adoption'):
                raise ValueError(f"cannot replace {edit['field']}")
            by_key[key][edit['field']] = edit['value']
            status[key] = 'edited'
        elif edit['action'] == 'add_adoption':
            entry = dict(edit['adoption'], reviewed=True)
            if entry.get('origin') not in ('review', 'later_clarification'):
                raise ValueError('add_adoption origin must be review or later_clarification')
            by_key[key]['adoption'] = by_key[key]['adoption'] + [entry]
            status[key] = 'edited'
        elif edit['action'] == 'confirm_adoption':
            pending = [a for a in by_key[key]['adoption'] if not a.get('reviewed')]
            if not pending:
                raise ValueError(f'no unreviewed adoption to confirm on {key}')
            for a in pending:
                a['reviewed'] = True
        elif edit['action'] == 'remove_adoption':
            # A wrong adoption reading is dropped without losing the record; the edit log keeps what was removed.
            kept = [a for a in by_key[key]['adoption'] if a['stance'] != edit['stance'] or a.get('reviewed')]
            if len(kept) == len(by_key[key]['adoption']):
                raise ValueError(f"no unreviewed {edit['stance']} adoption to remove on {key}")
            by_key[key]['adoption'] = kept
            status[key] = 'edited'
        else:
            raise ValueError(edit['action'])
    # No second model reads the source (automated review was replaced by the code check below). The code check
    # stands in for its confirmation: a model's reading of the owner's act counts when every quote it cites is found in
    # an owner message. A DECISION by another author left with no such act is not the owner's decision: it is rejected
    # and queued for review, never loaded as adopted and never a stop for the whole source.
    for record in by_key.values():
        repair_record_quotes(record, messages)
    by_message = {m['n']: m for m in messages}
    texts = {m['n']: m['text'] for m in messages}
    unconfirmed = []
    for k, r in by_key.items():
        for a in r.get('adoption', []):
            if a.get('reviewed') or a.get('origin') != 'model':
                continue
            cited = [e for e in a.get('evidence', []) if 'message' in e]
            if cited and all(by_message.get(e['message'], {}).get('role') == 'user'
                             and quote_origin(by_message[e['message']], e['quote'], evidence=e) == 'speaker'
                             and match(e['quote'], texts[e['message']]) != 'none'
                             for e in cited):
                a.update(reviewed=True, checked_by='code')
        if (status[k] != 'rejected' and r['kind'] == 'DECISION' and not owner.is_owner_role(r['actor_role'])
                and not all(a.get('reviewed') for a in r.get('adoption', [])) and not edits['edits']):
            status[k] = 'rejected'
            unconfirmed.append(k)
    if unconfirmed:
        from wary.graph import review_queue
        for k in unconfirmed:
            review_queue.add('rejected', meta['ref'],
                             f"{owner.owner_name()}'s act on this proposal is not in their own words where the "
                             'extractor cited it (code check; no automated review)', layer=meta.get('layer', ''), key=k,
                             item=dict(statement=by_key[k]['statement'], adoption=by_key[k].get('adoption')),
                             where=str(run_dir))
    kept = [dict(by_key[k], review=status[k]) for k in by_key if status[k] != 'rejected']
    kept_keys = {r['key'] for r in kept}
    for r in kept:
        r['changes'] = [c for c in r['changes'] if c['key'] in kept_keys]
    checked = validate(dict(records=kept, coverage_gaps=raw.get('coverage_gaps', '')), messages)
    # Review may bracket context onto a stated principle, never reword it; this covers any layer's review.
    checked['problems'] += verbatim(dict(records=kept), messages)
    if checked['problems'] and not edits['edits']:
        # With no review to repair it, a record that fails its own checks (a quote not in the message it cites) is
        # refused and queued; the rest of the source goes on.
        from wary.graph import review_queue
        bad = {p['key']: p['problems'] for p in checked['problems'] if p.get('key') in kept_keys}
        for k, problems in bad.items():
            status[k] = 'rejected'
            review_queue.add('rejected', meta['ref'], '; '.join(problems)[:300], layer=meta.get('layer', ''), key=k,
                             item=dict(statement=by_key[k]['statement']), where=str(run_dir))
        kept = [r for r in kept if r['key'] not in bad]
        kept_keys = {r['key'] for r in kept}
        for r in kept:
            r['changes'] = [c for c in r['changes'] if c['key'] in kept_keys]
        checked = validate(dict(records=kept, coverage_gaps=raw.get('coverage_gaps', '')), messages)
        checked['problems'] += verbatim(dict(records=kept), messages)
    # An unreviewed reading of the owner's act never becomes an accepted decision.
    unreviewed = [r['key'] for r in kept if r['kind'] == 'DECISION' and not owner.is_owner_role(r['actor_role'])
                  and not all(a.get('reviewed') for a in r['adoption'])]
    if checked['problems'] or unreviewed:
        raise ValueError(f"accepted records still fail validation: {checked['problems']}; "
                         f"DECISION without a reviewed act by {owner.owner_name()}: {unreviewed}")
    # Each evidence carries its match, so the reader never calls a normalized quote verbatim.
    by_n = {m['n']: m['text'] for m in messages}
    for r in kept:
        for e in r['evidence'] + [x for a in r['adoption'] for x in a['evidence'] if 'message' in x]:
            e['match'] = match(e['quote'], by_n[e['message']])
    # The contract its meta.json names (LEGACY included), so re-accepting an artifact written before the rename hashes to
    # the same revision; upgraded_from stays in the shape (always None now) for the same reason.
    artifact = dict(contract=meta['contract'], upgraded_from=None, flags=checked['flags'],
                    ref=meta['ref'], extractor=meta['model'], extraction_run=run.get('receipt_id') or run.get('mlflow_run'),
                    raw_sha256=digest(json.dumps(raw, sort_keys=True)), edits_sha256=digest(json.dumps(edits, sort_keys=True)),
                    coverage_gaps=raw.get('coverage_gaps', ''), rejected=[k for k, s in status.items() if s == 'rejected'],
                    records=kept)
    if meta.get('source_pin'):
        pin = meta['source_pin']
        if (pin['ref'] != meta['ref'] or pin['source_sha256'] != meta['source_sha256']
                or pin['coverage'] != [m['n'] for m in messages]
                or pin['coverage_sha256'] != prepare.dialogue_sha256(messages)):
            raise ValueError('stage input disagrees with its source receipt')
        artifact['source_pin'] = pin
    # Entity choices pin the exact inventory each extraction stage read. Preserve those immutable receipts through
    # acceptance; plan() validates them against the complete native source before any projection.
    for field in ('entity_bindings', 'entity_manifests'):
        if field in raw:
            artifact[field] = copy.deepcopy(raw[field])
    if any(s == 'restored' for s in status.values()):  # only then, so an artifact without one keeps its revision
        artifact['restored'] = [k for k, s in status.items() if s == 'restored']
    # Open windows retain local K keys until the open layer merges them; its check runs on the final keys.
    if meta.get('layer') in ('governing', 'principles'):
        entity_messages = run_dir / 'entity-source-messages.json'
        full = json.loads(entity_messages.read_bytes()) if entity_messages.is_file() else messages
        artifact = apply_graphability(artifact, full)
    from wary.intake.process_lock import atomic_write_text
    atomic_write_text(run_dir / 'accepted.json', json.dumps(artifact, indent=1, ensure_ascii=False))
    return artifact


def add_backs(meta: dict, edits: dict, by_key: dict, run_dir: Path) -> set[str]:
    """Keys of rejected records approved for add-back (review_queue.add_back): the resolved rejection by its queue
    row id, or a later rejection in the same source and layer of the same statement (a re-extraction rejects it
    again under another key or reason). Matching is by id and plain text, no model."""
    from wary.graph import review_queue
    layer = meta.get('layer', run_dir.parent.name)  # as review_queue.from_review names it
    backs = review_queue.added_back(meta['ref'], layer)
    if not backs:
        return set()
    settled = {b['settles'] for b in backs}
    statements = {plain(b['item']['statement']) for b in backs if b['item'].get('statement')}
    return {e['key'] for e in edits['edits'] if e['action'] == 'reject' and e['key'] in by_key and (
        review_queue.row_id('rejected', meta['ref'], layer, e['key'], e.get('reason', '')) in settled
        or plain(by_key[e['key']]['statement']) in statements)}


def add_back_pending(layer_dir: Path) -> bool:
    """A layer's accepted.json still leaves out a record the owner said to add back: accept must run again."""
    accepted = Path(layer_dir) / 'accepted.json'
    if not accepted.exists() or not json.loads(accepted.read_text(encoding='utf-8')).get('rejected'):
        return False
    meta = json.loads((Path(layer_dir) / 'meta.json').read_text(encoding='utf-8'))
    edits = json.loads((Path(layer_dir) / 'review-edits.json').read_text(encoding='utf-8'))
    raw = json.loads((Path(layer_dir) / 'records.json').read_text(encoding='utf-8'))
    restored = add_backs(meta, edits, {r['key']: r for r in raw['records']}, Path(layer_dir))
    return bool(restored & set(json.loads(accepted.read_text(encoding='utf-8'))['rejected']))


def add_back_run(ref: str, group: str) -> Path | None:
    """The run directory where a record the owner said to add back is still left out, if any. The
    source re-runs there: its extraction and review are checkpointed, so only accept onward runs again."""
    from wary.graph import review_queue
    for layer in ('governing', 'principles'):
        for b in review_queue.added_back(ref, layer):
            if b.get('group') not in (None, group) or not b.get('where'):
                continue
            layer_dir = ROOT / b['where']
            if add_back_pending(layer_dir):
                return layer_dir.parents[1]
    return None


# --- projection -------------------------------------------------------------------------------------------

class ProjectionRefused(RuntimeError):
    pass


class LoadedArtifact(dict):
    """Keep the local receipt location outside the JSON used for stable revision identity."""
    path: Path


def load_artifact(path):
    artifact = LoadedArtifact(json.loads(Path(path).read_text(encoding='utf-8')))
    artifact.path = Path(path).resolve()
    return artifact


def _legacy_receipt(artifact):
    """Recover the original stage witnesses of an unchanged, full-dialogue artifact."""
    path = getattr(artifact, 'path', None)
    if path is None:
        raise ProjectionRefused('missing source receipt; open the original stage or re-extract')
    def read(path):
        return json.loads(path.read_text(encoding='utf-8'))
    try:
        layers = artifact.get('layers')
        if layers and (not {'governing', 'principles'} <= set(layers)
                       or set(layers) - {'governing', 'principles', 'standing', 'open'}):
            raise ValueError('unknown legacy layer set')
        receipts, restored, runs = [], [], []
        expected_coverage = None
        for layer in (['governing', 'principles', 'standing', 'open'] if layers else ['governing']):
            if layers and layer not in layers:
                continue
            # Resolve only siblings in the original run. Historical paths may describe another installation.
            stage = path.parents[2] / layer / path.parent.name if layers else path.parent
            source = read(stage / 'accepted.json')
            if source['ref'] != artifact['ref'] or not source.get('extraction_run'):
                raise ValueError('layer identity mismatch')
            messages = read(stage / 'messages.json')
            if [m['n'] for m in messages] != list(range(1, len(messages) + 1)):
                raise ValueError('incomplete legacy coverage')
            dialogue = prepare.dialogue_sha256(messages, legacy=True)
            if expected_coverage is not None and dialogue != expected_coverage:
                raise ValueError('layers saw different messages')
            expected_coverage = dialogue
            if layer in ('governing', 'principles'):
                meta = read(stage / 'meta.json')
                run_meta = read(stage / 'run.json')
                run_ref = run_meta.get('receipt_id') or run_meta.get('mlflow_run')
                if (meta['ref'] != source['ref'] or meta.get('increment') or meta['messages'] != len(messages)
                        or not re.fullmatch('[a-f0-9]{64}', meta.get('source_sha256') or '')
                        or run_ref != source['extraction_run']
                        or digest(json.dumps(read(stage / 'records.json'), sort_keys=True)) != source['raw_sha256']
                        or digest(json.dumps(read(stage / 'review-edits.json'), sort_keys=True)) != source['edits_sha256']):
                    raise ValueError('stage identity, review or coverage mismatch')
                receipts.append(meta['source_sha256'])
            prefix = {'governing': '', 'principles': 'P', 'standing': 'T', 'open': 'O'}[layer]
            def key(k):
                return prefix + (k[1:] if k.startswith('K') else k) if prefix else k
            restored.extend(dict(r, key=key(r['key']), changes=[dict(c, key=key(c['key'])) for c in r['changes']])
                            for r in source['records'])
            runs.append(source['extraction_run'])
        if (len(set(receipts)) != 1 or '+'.join(runs) != artifact['extraction_run']
                or restored != artifact['records']):
            raise ValueError('combined artifact differs from its original accepted layers')
        return dict(ref=artifact['ref'], source_sha256=receipts[0], dialogue_sha256=expected_coverage,
                    coverage=[m['n'] for m in messages], coverage_sha256=expected_coverage)
    except (OSError, ValueError, TypeError, KeyError, IndexError) as exc:
        raise ProjectionRefused('unverified legacy artifact; restore its original stage receipts or re-extract') from exc


def verify_source_pin(item, artifact, blocks):
    legacy = 'source_pin' not in artifact
    pin = _legacy_receipt(artifact) if legacy else artifact['source_pin']
    if pin.get('ref') != item['ref'] or not item.get('source_sha256') or pin.get('source_sha256') != item['source_sha256']:
        raise ProjectionRefused('accepted artifact and currently admitted source bytes differ')
    selected = pin.get('coverage')
    if (not isinstance(selected, list) or any(type(i) is not int or not 1 <= i <= len(blocks) for i in selected)
            or sorted(set(selected)) != selected):
        raise ProjectionRefused('invalid selected dialogue coverage')
    fresh = pin.get('new_messages')
    if fresh is None:
        if selected != list(range(1, len(blocks) + 1)):
            raise ProjectionRefused('partial source coverage lacks an incremental receipt')
    elif pin.get('episode_delta') is True:
        if not fresh or selected != fresh:
            raise ProjectionRefused('selected dialogue differs from native episode delta')
    elif (not isinstance(fresh, list) or not fresh or type(fresh[0]) is not int or fresh[0] <= 1
          or fresh != list(range(fresh[0], len(blocks) + 1)) or not set(fresh) <= set(selected)):
        raise ProjectionRefused('incremental source coverage differs from its selected suffix')
    from wary.extract.increment import cited
    covered = set(selected)
    if any(not cited(r) <= covered for r in artifact['records']):
        raise ProjectionRefused('accepted record cites a message outside the extraction coverage')
    native = (item.get('source_admission') or {}).get('native_session_id') or item.get('native_conversation_id') or item['ref']
    if 'native_session_id' in pin and pin['native_session_id'] != native:
        raise ProjectionRefused('accepted artifact dialogue identity or extraction coverage differs')
    blocks_hash = prepare.dialogue_sha256(blocks, legacy=legacy)
    selected_hash = prepare.dialogue_sha256([blocks[i-1] for i in selected], legacy=legacy)
    if pin.get('scrubbed'):
        if not artifact.get('scrubbed'):
            raise ProjectionRefused('scrubbed source pin requires Stage-4 reviewed scrubbed artifact')
        if (pin.get('scrub_dialogue_sha256') != blocks_hash
                or pin.get('coverage_sha256') != selected_hash):
            raise ProjectionRefused('accepted artifact scrubbed dialogue or coverage differs')
        if item.get('raw_dialogue_sha256') and item['raw_dialogue_sha256'] != pin.get('dialogue_sha256'):
            raise ProjectionRefused('accepted artifact raw dialogue identity differs')
        return pin
    if pin.get('dialogue_sha256') != blocks_hash or pin.get('coverage_sha256') != selected_hash:
        raise ProjectionRefused('accepted artifact dialogue identity or extraction coverage differs')
    return pin


async def verify_increment_prefix(driver, group, pin, parts, blocks, *, replay=False, raw_blocks=None):
    if not pin or not pin.get('new_messages'):
        return
    if pin.get('episode_delta') is True:
        from wary.extract.increment import episode_delta
        if pin.get('scrubbed'):
            # Re-check scrubbed episode_delta against BOTH committed sanitized_note rows (via opaque raw
            # block fingerprints, never fingerprinting masked blocks) and earlier verbatim screen_passed
            # episodes (e.g. a previously clean conversation that later grew and triggered Scrub).
            from wary.extract import prepare as _prepare
            from wary.graph.projector import episode_parts
            item_raw_fps = list(pin.get('block_fingerprints') or [])
            if raw_blocks is not None:
                if (len(raw_blocks) != len(blocks)
                        or item_raw_fps != [_prepare.block_fingerprint(b) for b in raw_blocks]):
                    raise ProjectionRefused('accepted artifact block fingerprints differ from source')
            verbatim_blocks = raw_blocks if raw_blocks is not None else blocks
            verbatim_parts = episode_parts(verbatim_blocks, 0)
            try:
                fresh = await episode_delta(
                    driver,
                    group,
                    pin['ref'],
                    verbatim_parts,
                    verbatim_blocks,
                    replay=replay,
                    raw_block_fingerprints=item_raw_fps,
                )
            except ValueError as exc:
                raise ProjectionRefused(str(exc)) from exc
        else:
            try:
                fresh = await episode_delta(driver, group, pin['ref'], parts, blocks, replay=replay)
            except ValueError as exc:
                raise ProjectionRefused(str(exc)) from exc
        expected = pin['new_messages']
        if not (set(fresh) <= set(expected) if replay else fresh == expected):
            raise ProjectionRefused('published native episode coverage changed after extraction')
        return
    if pin.get('scrubbed'):
        prefix_count = pin['new_messages'][0] - 1
        item_raw_fps = list(pin.get('block_fingerprints') or [])
        from wary.extract import prepare as _prepare
        from wary.extract.increment import episode_delta
        from wary.graph.projector import episode_parts
        if raw_blocks is not None:
            if (len(raw_blocks) != len(blocks)
                    or item_raw_fps != [_prepare.block_fingerprint(b) for b in raw_blocks]):
                raise ProjectionRefused('accepted artifact block fingerprints differ from source')
        verbatim_blocks = (raw_blocks if raw_blocks is not None else blocks)[:prefix_count]
        verbatim_parts = episode_parts(verbatim_blocks, 0)
        try:
            uncovered = await episode_delta(
                driver,
                group,
                pin['ref'],
                verbatim_parts,
                verbatim_blocks,
                replay=replay,
                raw_block_fingerprints=item_raw_fps[:prefix_count],
            )
        except ValueError as exc:
            raise ProjectionRefused(str(exc)) from exc
        if uncovered:
            raise ProjectionRefused('incremental scrubbed artifact needs the verified published prefix in this group')
        return
    ids = {b['id'] for b in blocks[:pin['new_messages'][0]-1]}
    prefix = [p for p in parts if p['messages'] and p['messages'][0] in ids]
    from wary.recall.node_reads import published_episode
    rows, _, _ = await driver.execute_query(
        'MATCH (ep:Episodic {group_id:$group}) WHERE ep.uuid IN $ids AND ' + published_episode('ep') +
        ' RETURN ep.uuid AS uuid, ep.content AS content, properties(ep) AS props, ep.valid_at AS valid_at',
        group=group, ids=[p['uuid'] for p in prefix], routing_='r')
    stored = {r['uuid']: r for r in rows}
    for p in prefix:
        r = stored.get(p['uuid'])
        if not episode_as_planned(r, p):
            raise ProjectionRefused('incremental artifact needs the verified published prefix in this group; replay it first')


DESTINATIONS = ROOT / 'data/state/destinations.json'


def group_directory(root: Path, group: str) -> Path:
    """All projection consumers address exactly one named child, including on Windows."""
    import ntpath
    if (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', group) or group.endswith('.') or group == DEV_PREFIX
            or (ntpath.isreserved(group) if hasattr(ntpath, 'isreserved') else Path(group).is_reserved())):
        raise ProjectionRefused('projection path must be one group name strictly inside the projection root')
    root = root.resolve()
    target = (root / group).resolve()
    if target.parent != root or target.name != group:
        raise ProjectionRefused('projection path must stay strictly inside the projection root as a direct child')
    return target


def _write_json_atomic(dest_path: Path, payload: dict) -> None:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_name(f'.{dest_path.name}.{os.getpid()}.{uuidlib.uuid4().hex[:8]}.tmp')
    try:
        tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        os.replace(tmp_path, dest_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def is_durable_group_authorized(
    group: str,
    *,
    state_root: Path | None = None,
    honor_explicit_config: bool = False,
) -> bool:
    """Return True when `group` is a disposable wary-dev-* group or authorized in data/state/destinations.json."""
    target_root = (state_root or ROOT).expanduser().resolve()
    group_directory(target_root / 'data/state/record-projection', group)
    if group.startswith(DEV_PREFIX):
        return True
    dest_path = DESTINATIONS if state_root is None else (target_root / 'data/state/destinations.json')
    if not dest_path.exists():
        return False
    try:
        data = json.loads(dest_path.read_text(encoding='utf-8'))
    except ValueError as exc:
        raise ProjectionRefused(f'Invalid JSON in {dest_path}: {exc}') from None
    if not isinstance(data, dict):
        raise ProjectionRefused(f'Expected a JSON object in {dest_path}')
    approved = data.get('durable', [])
    if approved is None:
        return False
    if not isinstance(approved, list):
        raise ProjectionRefused(f'Expected "durable" list in {dest_path}')
    owner_root = None if state_root is None else target_root
    return any(
        isinstance(d, dict)
        and d.get('group') == group
        and owner.is_configured_owner(d.get('approved_by'), root=owner_root, honor_explicit=honor_explicit_config)
        and bool(str(d.get('words') or '').strip())
        for d in approved
    )


def authorize_durable_group(
    group: str,
    *,
    state_root: Path | None = None,
    honor_explicit_config: bool = False,
    approved_by: str | None = None,
    words: str | None = None,
) -> dict:
    """Record explicit owner authorization for a durable group in data/state/destinations.json."""
    target_root = (state_root or ROOT).expanduser().resolve()
    clean_group = str(group or '').strip()
    if not clean_group:
        raise ProjectionRefused('Specify a non-empty durable group name to authorize.')
    group_directory(target_root / 'data/state/record-projection', clean_group)
    if clean_group.startswith(DEV_PREFIX):
        raise ProjectionRefused(
            f'{clean_group} uses the disposable {DEV_PREFIX}* prefix and does not need durable authorization '
            'in data/state/destinations.json.'
        )
    owner_root = None if state_root is None else target_root
    approver = str(approved_by or owner.owner_name(root=owner_root, honor_explicit=honor_explicit_config)).strip()
    if not owner.is_configured_owner(approver, root=owner_root, honor_explicit=honor_explicit_config):
        raise ProjectionRefused(
            f'approved_by={approver!r} does not match the configured owner identity for {target_root}.'
        )
    explicit_words = str(words).strip() if words is not None else ''
    if words is not None and not explicit_words:
        raise ProjectionRefused('approval words must be non-empty when provided.')
    approval_words = explicit_words or f'Owner authorized durable group {clean_group} via wary setup --authorize-group'

    dest_path = DESTINATIONS if state_root is None else (target_root / 'data/state/destinations.json')
    if dest_path.exists():
        try:
            payload = json.loads(dest_path.read_text(encoding='utf-8'))
        except ValueError as exc:
            raise ProjectionRefused(f'Invalid JSON in {dest_path}: {exc}') from None
        if not isinstance(payload, dict):
            raise ProjectionRefused(f'Expected a JSON object in {dest_path}')
        durable = payload.get('durable')
        if durable is None:
            durable = []
        elif not isinstance(durable, list):
            raise ProjectionRefused(f'Expected "durable" list in {dest_path}')
    else:
        payload = {}
        durable = []

    today = datetime.now(timezone.utc).date().isoformat()
    for idx, entry in enumerate(durable):
        if (
            isinstance(entry, dict)
            and entry.get('group') == clean_group
            and owner.is_configured_owner(entry.get('approved_by'), root=owner_root, honor_explicit=honor_explicit_config)
            and bool(str(entry.get('words') or '').strip())
        ):
            if explicit_words and entry.get('words') != explicit_words:
                updated = {
                    'group': clean_group,
                    'approved_by': approver,
                    'date': today,
                    'words': explicit_words,
                }
                durable[idx] = updated
                payload['durable'] = durable
                _write_json_atomic(dest_path, payload)
                return {'status': 'updated', 'group': clean_group, 'entry': updated, 'destinations_path': str(dest_path)}
            return {
                'status': 'already_authorized',
                'group': clean_group,
                'entry': dict(entry),
                'destinations_path': str(dest_path),
            }

    record = {
        'group': clean_group,
        'approved_by': approver,
        'date': today,
        'words': approval_words,
    }
    durable.append(record)
    payload['durable'] = durable
    _write_json_atomic(dest_path, payload)
    return {'status': 'authorized', 'group': clean_group, 'entry': record, 'destinations_path': str(dest_path)}


def dev_group(group: str) -> str:
    """A group records mode may write: a disposable wary-dev-* group, or a durable one approved by name in
    data/state/destinations.json ({"durable": [{"group", "approved_by", "date", "words"}]}).
    The approval names its group and records the authorizing words; nothing widens the guard by prefix."""
    if is_durable_group_authorized(group):
        return group
    raise ProjectionRefused(
        f'records mode writes only to a {DEV_PREFIX}* group or an approved durable destination '
        f'(data/state/destinations.json); {group} is neither. '
        f'Authorize it explicitly with: wary setup --authorize-group {group}'
    )


def refuse_legacy_copy_settings():
    if any(owner.env(name) for name in ('SCRATCH_COPY', 'SCRATCH_RUN', 'SCRATCH_STATE',
                                        'SCRATCH_MANIFEST', 'SCRATCH_REFS')):
        raise ProjectionRefused('Clear legacy scratch-copy settings before using the configured graph and state root.')


def record_path(group: str) -> Path:
    refuse_legacy_copy_settings()
    root = ROOT / 'data/state/record-projection'
    return group_directory(root, dev_group(group)) / 'projected.jsonl'


def ident(group: str, *parts: str) -> str:
    return str(uuidlib.uuid5(NAMESPACE, '\x1f'.join((group, *parts))))


# People, organizations and projects are one node per group whatever source names them (shared across sources).
# Other subjects stay keyed by source. Names compare using Graphiti's exact normalization.
SHARED_LABELS = ('Person', 'Organization', 'Project')
# Graphiti's own fuzzy threshold (0.9) merges automatically; pairs at or above NEAR_MISS are logged for review.
# 0.5 is a reporting floor, not a merge rule: e.g. Platform Migration Program / Platform Migrations scores 0.72.
NEAR_MISS = 0.5


def __getattr__(name: str):
    if name == 'OWNER_NAMES':
        return owner.owner_aliases()
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')


def canonical_name(label: str, name: str) -> str:
    """The one spelling a Person is stored and keyed under, whichever writer meets it. Outlook's "Last, First"
    becomes "First Last"; a directory title in parentheses goes ("Morgan, Taylor (Project Manager, ...)"); owner
    aliases collapse to owner.owner_name(). Other labels keep the name as given."""
    if label != 'Person':
        return name
    name = ' '.join(re.sub(r'\([^)]*\)', ' ', name).split())
    if owner.is_owner_name(name):
        return owner.owner_name()
    parts = [p.strip() for p in name.split(',')]
    # Not a list: "Alex M., Jordan P." is two people, not "Jordan P. Alex M.".
    if not any(c.isdigit() for c in name) and person_names.inversion(parts):
        name = f'{parts[1]} {parts[0]}'
        if owner.is_owner_name(name):
            return owner.owner_name()
    return name


# Words a project or organization name may end with or drop without becoming different work: "Platform Migration program"
# and "Platform Migrations" refer to one program.
GENERIC_TAIL = ('program', 'programme', 'project', 'initiative', 'effort')


def exact_form(name: str) -> str:
    """Lower case, whitespace collapsed: local copy of Graphiti exact normalization so a vendor upgrade cannot move stored entity keys."""
    return re.sub(r'[\s]+', ' ', name.lower()).strip()


# Graphiti's deterministic fuzzy-match thresholds copied locally so a vendor change cannot silently alter entity identity.
FUZZY_THRESHOLD = 0.9          # dedup_helpers._FUZZY_JACCARD_THRESHOLD
NAME_ENTROPY_THRESHOLD = 1.5   # _NAME_ENTROPY_THRESHOLD
MIN_NAME_LENGTH = 6            # _MIN_NAME_LENGTH
MIN_TOKEN_COUNT = 2            # _MIN_TOKEN_COUNT


def fuzzy_form(name: str) -> str:
    """dedup_helpers._normalize_name_for_fuzzy: alphanumerics and apostrophes, whitespace collapsed."""
    return ' '.join(''.join(c if c.isalnum() or c == "'" else ' ' for c in exact_form(name)).split())


def shingles(fuzzy: str) -> set[str]:
    """dedup_helpers._shingles: 3-grams of the fuzzy form without spaces."""
    cleaned = fuzzy.replace(' ', '')
    if len(cleaned) < 2:
        return {cleaned} if cleaned else set()
    return {cleaned[i:i + 3] for i in range(len(cleaned) - 2)}


def jaccard(a: set[str], b: set[str]) -> float:
    """dedup_helpers._jaccard_similarity."""
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    union = len(a | b)
    return len(a & b) / union if union else 0.0


def specific(fuzzy: str) -> bool:
    """dedup_helpers._has_high_entropy: a name long and varied enough to trust a fuzzy match on."""
    if len(fuzzy) < MIN_NAME_LENGTH and len(fuzzy.split()) < MIN_TOKEN_COUNT:
        return False
    counts = {}
    for char in fuzzy.replace(' ', ''):
        counts[char] = counts.get(char, 0) + 1
    total = sum(counts.values())
    entropy = -sum(c / total * math.log2(c / total) for c in counts.values()) if total else 0.0
    return entropy >= NAME_ENTROPY_THRESHOLD


def name_key(label: str, name: str) -> str:
    """The comparison form two spellings of one shared entity agree on, by rule, no model. Every label: lower case,
    collapsed whitespace (Graphiti's exact normalization). Project and Organization also: punctuation as space,
    each word singular, a trailing generic word dropped. People keep the exact form, so "Alex" and "Alex Chen"
    stay apart for review. Other labels also: a hyphen or dash as space (2026-11-02: placement missed
    "writing preferences and judgment profile" when the model wrote "writing-preferences"). Their entity key is the
    lower-cased name, not this, so no node key changes; Person keeps hyphens, since its key is this form."""
    exact = exact_form(name)
    if label == 'Person':
        return exact
    if label not in ('Project', 'Organization'):
        return ' '.join(re.sub(r'[-‐-―]+', ' ', exact).split())
    words = ''.join(c if c.isalnum() else ' ' for c in exact).split()
    singular = [w[:-3] + 'y' if w.endswith('ies') and len(w) > 4 else
                w[:-1] if w.endswith('s') and len(w) > 3 and not w.endswith(('ss', 'us', 'is')) else w for w in words]
    while len(singular) > 1 and singular[-1] in GENERIC_TAIL:
        singular.pop()
    return ' '.join(singular) or exact


SEPARATE = '(someone else)'  # a person_decisions value: this source's person of that name is not a known one


PERSON_DECISIONS = ROOT / 'data/state/person-decisions'


def person_decision_path(ref: str, group: str | None = None) -> Path:
    """Where one source's person decisions live. Owner decisions are facts about the source and serve every
    group: PERSON_DECISIONS/<source>.json. Model decisions belong to the group whose run made them:
    PERSON_DECISIONS/groups/<group>/<source>.json, so a decision made in a disposable group never reaches production."""
    refuse_legacy_copy_settings()
    name = f'{digest(ref)[:16]}.json'
    if group is None:
        return PERSON_DECISIONS / name
    if not group or Path(group).name != group:
        raise ValueError(f'not a group name: {group!r}')
    return PERSON_DECISIONS / 'groups' / group / name


def person_decision_entries(ref: str, group: str) -> dict:
    """name -> decision entry for one source in one group: the group's model decisions, with owner overrides over them."""
    merged = {}
    for path in (person_decision_path(ref, group), person_decision_path(ref)):
        if path.exists():
            merged.update(json.loads(path.read_text(encoding='utf-8'))['decisions'])
    return merged


def person_decisions(ref: str, group: str) -> dict:
    """name -> full name, decided for one source (owner decisions or group model decisions); empty when none."""
    return {name: d['person'] for name, d in person_decision_entries(ref, group).items()}


OWNER_ROLES_FILE = PERSON_DECISIONS / 'roles.json'


refuse_legacy_copy_settings()


def owner_roles() -> dict:
    """relation -> person, owner relation map ({"wife": {"person": "...", ...}}): maps one-person relations
    onto the resolved person with the relation kept as a role attribute rather than creating a descriptor node.
    Only one-person relations (person_names.ONE_PERSON_RELATIONS) belong here; plural relations resolve in chat."""
    if not OWNER_ROLES_FILE.exists():
        return {}
    return {k.lower(): v['person'] for k, v in json.loads(OWNER_ROLES_FILE.read_text(encoding='utf-8')).get('roles', {}).items()}


def person_for(ref: str, group: str, name: str, decided: dict | None = None) -> tuple[str, bool, str | None]:
    """The one lookup every Person writer makes before keying a name (so project context and other writers align on
    resolved names such as Taylor -> Taylor Vance). Returns (name to key, separate, role): the owner's or group's
    decision for this source; "someone else" as separate; a one-person relation to the owner mapped through roles, with
    the relation kept as the role. decided: the source's decisions when the caller already holds them."""
    written = name
    name = canonical_name('Person', name)
    decided = person_decisions(ref, group) if decided is None else decided
    if decided.get(name) == SEPARATE:
        return name, True, None
    role = written.strip() if person_names.kind(written) == 'descriptor' else None
    if name in decided:
        return decided[name], False, role
    relation = person_names.relation(name)
    if relation and relation[1] and relation[0] in owner_roles():
        return owner_roles()[relation[0]], False, role
    return name, False, role


def named_in_source(name: str, candidates: list[str], messages: list[dict]) -> dict | None:
    """A bare first name settled by the same source (for example, a message pasting "From: Vance, Taylor
    <taylor.vance@example.com>" settles bare "Taylor" among candidate full names). Exactly one candidate written in
    full anywhere in the source, as "First Last", "Last, First" or first.last@, settles it; returns that candidate with
    the message and the exact characters that show it. Two or none: None, and the name goes on as before."""
    import unicodedata
    first = name.strip().lower()
    hits = {}
    for c in candidates:
        words = c.split()
        if len(words) < 2 or words[0].lower() != first:
            continue
        given, last = re.escape(words[0]), re.escape(words[-1])
        pattern = re.compile(rf'\b{given}\s+(?:\w\.\s+)?{last}\b|\b{last},\s*{given}\b|\b{given}[._]{last}\s*[@＠]',
                             re.IGNORECASE)
        for m in messages:
            text = m.get('text') or ''
            found = pattern.search(text) or pattern.search(unicodedata.normalize('NFKC', text))
            if found:
                hits[c] = dict(person=c, message=m.get('n'), native_id=m.get('id'), quote=found.group(0))
                break
    return next(iter(hits.values())) if len(hits) == 1 else None


async def source_person(driver, group: str, ref: str, name: str, messages: list[dict] | None) -> tuple[str, bool]:
    """person_for, then a bare first name settled by its own source (named_in_source) against the group's people with
    that first name, for writers that resolve a Person outside records.plan (project context, reactions). Returns
    (name to key, separate). A name nothing settles goes on unchanged to resolve_shared, as before."""
    name, separate, _ = person_for(ref, group, name)
    if separate or not messages or owner.is_owner_name(name) or len(name.split()) != 1 or person_names.kind(name) != 'name':
        return name, separate
    rows, _, _ = await driver.execute_query(
        owner.schema_text('MATCH (n:Entity:Person {group_id: $group}) WHERE n.wary_scope = "shared" RETURN n.name AS name'), group=group)
    found = person_match(name, [dict(uuid=r['name'], name=r['name'], planned=False) for r in rows])
    candidates = [found[1]['name']] if found and found[0] == 'merge' else (found[1] if found else [])
    hit = named_in_source(name, candidates, messages) if len(candidates) > 1 else None
    return (hit['person'] if hit else name), False


def entity_key(ref: str, label: str, name: str) -> tuple:
    """Key parts for ident(group, 'entity', *key). Shared across sources for SHARED_LABELS.

    A Person is shared only when it is a name: a description ("the new guy",
    "candidate with distributed-systems experience") or a list is the source's own node, so it cannot merge across
    conversations or absorb a real person. A description by the owner's one-person relations ("User's wife") is one
    shared node whatever the apostrophe. Without a source (ref "", as backup.py calls it) the key is unchanged."""
    name = canonical_name(label, name)
    if ref and ('[REDACTED' in name.upper()
                or name.lower() in ('confidential organization', 'confidential identifier', 'confidential detail')):
        return (ref, label, name.lower())
    if label == 'Person' and owner.is_owner_name(name):
        return (owner.owner_slug(),)
    if label == 'Person' and ref:
        relation = person_names.relation(name)
        if relation and relation[1]:
            return ('shared', label, f"{owner.owner_slug()}'s {relation[0]}")
        if not person_names.shareable(name):
            return (ref, label, name.lower())
    if label in SHARED_LABELS:
        return ('shared', label, name_key(label, name))
    # Named software, files and assistants are one node across chats; a generic or descriptive one stays its chat's
    # (person_names.thing_shareable). Exact key only: no fuzzy or first-word merging for things. Topic stays per chat.
    if label in person_names.THING_LABELS and ref and person_names.thing_shareable(label, name):
        return ('shared', label, name_key(label, name))
    return (ref, label, name.lower())


def shared_key(key: tuple, ref: str) -> bool:
    """Whether an entity_key is one node across sources (it is not keyed by this source)."""
    return key[0] != ref


class _ShingleIndex:
    """Exact prefix-filtered inverted 3-gram index for Jaccard >= threshold over labeled entities.

    Proof of zero false negatives: sorting every shingle set by a single global total order
    (document frequency ascending, then shingle string) ensures that any two non-empty sets A, B
    with jaccard(A, B) >= t must intersect within their respective prefixes of length
    |S| - ceil(t * |S|) + 1 and satisfy t * |A| <= |B| <= |A| / t. Pairs of empty-shingle sets
    (whose jaccard is 1.0) are tracked explicitly in an empty bucket per label.
    """

    def __init__(self, rows: list[dict], labels: tuple[str, ...] = SHARED_LABELS, threshold: float = NEAR_MISS):
        self.rows = rows
        self.labels = tuple(labels)
        self.threshold = float(threshold)
        self.grams: list[set[str]] = [shingles(fuzzy_form(r['name'])) for r in rows]
        self._df: dict[str, int] = {}
        self._postings: dict[str, dict[str, list[int]]] = {lbl: {} for lbl in self.labels}
        self._empty: dict[str, list[int]] = {lbl: [] for lbl in self.labels}

        for g in self.grams:
            for gram in g:
                self._df[gram] = self._df.get(gram, 0) + 1

        for idx, (row, g) in enumerate(zip(rows, self.grams)):
            row_labels = [lbl for lbl in self.labels if lbl in row['labels']]
            if not row_labels:
                continue
            if not g:
                for lbl in row_labels:
                    self._empty[lbl].append(idx)
                continue
            prefix = self._prefix(g)
            for lbl in row_labels:
                bucket = self._postings[lbl]
                for gram in prefix:
                    bucket.setdefault(gram, []).append(idx)

    def _prefix(self, g: set[str]) -> list[str]:
        m = len(g)
        if m == 0:
            return []
        min_overlap = max(1, min(m, math.ceil(self.threshold * m - 1e-12)))
        prefix_len = m - min_overlap + 1
        ordered = sorted(g, key=lambda s: (self._df.get(s, 0), s))
        return ordered[:prefix_len]

    def query(self, name: str, label: str) -> list[tuple[float, dict]]:
        """All rows carrying `label` with jaccard(shingles(fuzzy_form(name)), grams[r]) >= threshold,
        ordered by score DESC with original row order preserved on ties."""
        if label not in self._postings:
            return []
        q = shingles(fuzzy_form(name))
        if not q:
            return [(1.0, self.rows[idx]) for idx in self._empty[label]]
        q_len = len(q)
        t = self.threshold
        postings = self._postings[label]
        candidates: set[int] = set()
        for gram in self._prefix(q):
            hits = postings.get(gram)
            if hits:
                candidates.update(hits)
        scored: list[tuple[float, int, dict]] = []
        for idx in candidates:
            r_grams = self.grams[idx]
            r_len = len(r_grams)
            if r_len < t * q_len - 1e-12 or q_len < t * r_len - 1e-12:
                continue
            score = jaccard(q, r_grams)
            if score >= t:
                scored.append((score, idx, self.rows[idx]))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [(score, row) for score, _, row in scored]

    def pairs(self) -> list[dict]:
        """Every unordered pair (i < j) sharing a label in `self.labels` with jaccard >= threshold,
        preserving exact tie-breaking order of the pairwise scan."""
        t = self.threshold
        seen: set[tuple[int, int]] = set()
        matched: list[tuple[float, int, int, str]] = []

        for lbl in self.labels:
            empties = self._empty[lbl]
            for pos, i in enumerate(empties):
                for j in empties[pos + 1:]:
                    pair = (i, j)
                    if pair in seen:
                        continue
                    seen.add(pair)
                    first_lbl = next(x for x in self.labels if x in self.rows[i]['labels'] and x in self.rows[j]['labels'])
                    matched.append((1.0, i, j, first_lbl))

            for idxs in self._postings[lbl].values():
                if len(idxs) < 2:
                    continue
                for pos, i in enumerate(idxs):
                    gi = self.grams[i]
                    li = len(gi)
                    for j in idxs[pos + 1:]:
                        pair = (i, j) if i < j else (j, i)
                        if pair in seen:
                            continue
                        gj = self.grams[j]
                        lj = len(gj)
                        if lj < t * li - 1e-12 or li < t * lj - 1e-12:
                            continue
                        seen.add(pair)
                        score = jaccard(gi, gj)
                        if score >= t:
                            a_idx, b_idx = pair
                            first_lbl = next(
                                x for x in self.labels
                                if x in self.rows[a_idx]['labels'] and x in self.rows[b_idx]['labels']
                            )
                            matched.append((round(score, 3), a_idx, b_idx, first_lbl))

        matched.sort(key=lambda item: (-item[0], item[1], item[2]))
        return [dict(label=lbl, a=self.rows[i]['name'], b=self.rows[j]['name'], score=score)
                for score, i, j, lbl in matched]


def find_near_misses(rows: list[dict], threshold: float = NEAR_MISS) -> list[dict]:
    """Pure in-memory near-miss detection over shared entity rows using prefix-filtered Jaccard indexing."""
    return _ShingleIndex(rows, labels=SHARED_LABELS, threshold=threshold).pairs()


async def resolve_shared(driver, group: str, entities: list[dict], embedder=None, *, persist: bool = True,
                         reviewed_only: bool = False) -> tuple[dict, list[dict]]:
    """Map new shared entities onto an existing node Graphiti's deterministic matcher would merge them with.

    entities: dicts with uuid, name, label. Returns ({new uuid: (existing uuid, existing name)}, near misses).
    An exact-key hit needs nothing here: it already has the existing node's uuid. persist=False defers spelling/alias
    writes until projection has checked that its existing record edges are compatible with the resolved endpoints.
    Sealed reviewed identity keys take precedence, including same-source scoped replay. Names/aliases alone never
    extend a reviewed ruling to a different key. Legacy fuzzy/address/first-name behavior remains shared-only."""
    wanted = [e for e in entities if not owner.is_owner_name(e['name'])
              and not e.get('explicit_binding')  # accepted source-qualified choices never enter fuzzy/name remapping
              and (e['label'] != 'Person' or (person_names.shareable(e['name'])
                   and e.get('scope', 'shared') == 'shared'))]  # never a list, description or source-scoped Person
    if not wanted:
        return {}, []
    wanted_labels = sorted({e['label'] for e in wanted})
    needs_shared_scan = (not reviewed_only) and any(
        e['label'] in SHARED_LABELS and e.get('scope', 'shared') == 'shared' for e in wanted
    )
    where_scope = (
        owner.schema_text('(n.wary_scope = "shared" OR (n.wary_scope IN $scopes AND n.wary_concept_correspondence IS NOT NULL))')
        if needs_shared_scan else
        owner.schema_text('(n.uuid IN $wanted_uuids OR (n.wary_scope IN $scopes AND n.wary_concept_correspondence IS NOT NULL))')
    )
    rows, _, _ = await driver.execute_query(
        'MATCH (n:Entity {group_id: $group}) WHERE ' + where_scope + owner.schema_text(' '
        'AND any(l IN labels(n) WHERE l IN $labels) '
        'RETURN n.uuid AS uuid, n.name AS name, labels(n) AS labels, n.wary_address AS address, '
        'n.wary_concept_correspondence AS correspondence, n.wary_scope AS scope, n.wary_aliases AS aliases'),
        group=group, labels=wanted_labels,
        scopes=sorted({e.get('scope', 'shared') for e in wanted}),
        wanted_uuids=sorted({e['uuid'] for e in wanted}))
    # A stored Person that is not a name ("Alice and Bob", "System Agent's claim that ...", written before
    # wary-person-name-1) and the owner's node are never a merge target: the owner is resolved by owner aliases alone,
    # and a list or description absorbing "Alice" or "System" is how real people were lost.
    owner_uuids = {ident(group, 'entity', slug) for slug in (owner.owner_slug(), *owner.owner_legacy_roles())}
    rows = [r for r in rows if r['uuid'] not in owner_uuids and not owner.is_owner_name(r['name'])
            and ('Person' not in r['labels'] or person_names.shareable(r['name']) or r.get('address'))]
    all_by_uuid = {r['uuid']: r for r in rows}
    remap, near = {}, []
    # Reuse only exact identity keys in sealed reviewed sameness, never arbitrary aliases/names.
    # Explicit source bindings were excluded above and remain authoritative.
    from wary.graph import concept_correspondence as cc
    reviewed, history_keys, history_names = {}, {}, {}
    for row in rows:
        if row.get('correspondence') is None:
            continue
        try:
            keys = cc.reviewed_keys(owner.schema_dict(uuid=row['uuid'], wary_concept_correspondence=row['correspondence']), group)
        except cc.CorrespondenceRefused as exc:
            raise ProjectionRefused('reviewed identity history requires repair: ' + str(exc)) from exc
        history_keys[row['uuid']] = sorted(keys)
        history_names[row['uuid']] = sorted({s['name'] for entry in cc.stored_history(
            {owner.prop('concept_correspondence'):row['correspondence']}) if entry['resolution']=='same'
            for s in entry['subjects'] if s['uuid'] in keys})
        for label in set(row['labels']) - {'Entity', 'Person'}:
            for uid in keys:
                key = (label, row.get('scope', 'shared'), uid)
                reviewed.setdefault(key, {})[row['uuid']] = row
    pinned = set()
    for entity in wanted:
        choices = reviewed.get((entity['label'], entity.get('scope', 'shared'), entity['uuid']), {})
        if not choices:
            continue
        if len(choices) != 1:
            raise ProjectionRefused('reviewed identity key is ambiguous; source binding required: ' + entity['name'])
        target = next(iter(choices.values()))
        if entity['uuid'] != target['uuid'] and entity['uuid'] in all_by_uuid:
            raise ProjectionRefused('reviewed identity still has a stored peer; guarded consolidation required: ' + entity['name'])
        if entity['uuid'] != target['uuid']:
            remap[entity['uuid']] = (target['uuid'], target['name'])
        near.append(dict(label=entity['label'], name=entity['name'], existing=target['name'],
                         existing_uuid=target['uuid'], score=None, merged=entity['uuid']!=target['uuid'],
                         rule='reviewed identity', historical_keys=history_keys[target['uuid']],
                         historical_names=history_names[target['uuid']]))
        pinned.add(entity['uuid'])
    if reviewed_only:
        return remap, near  # Read-only, no heuristic remap or spelling/alias persistence.
    # Legacy heuristics remain confined to shared entities/types. Source-scoped
    # reviewed replay above never opens source-scoped names to fuzzy matching.
    rows = [row for row in rows if row.get('scope', 'shared') == 'shared']
    shared_by_uuid = {r['uuid']: r for r in rows}
    # An address is one person whatever the name beside it (a paste can show only "alex.chen@example.com").
    by_address = {r['address'].lower(): r for r in rows if r.get('address') and 'Person' in r['labels']}
    for e in wanted:
        hit = by_address.get((e.get('address') or '').lower())
        if e['label'] == 'Person' and hit and hit['uuid'] != e['uuid']:
            remap[e['uuid']] = (hit['uuid'], hit['name'])
    fuzzy_index = _ShingleIndex(rows, labels=SHARED_LABELS, threshold=NEAR_MISS) if needs_shared_scan and rows else None
    for e in wanted:
        if e['uuid'] in pinned or e['label'] not in SHARED_LABELS or e.get('scope', 'shared') != 'shared':
            continue
        existing_key = shared_by_uuid.get(e['uuid'])
        if existing_key:
            if e['label'] in ('Project', 'Organization'):
                spellings = [existing_key['name'], *(existing_key.get('aliases') or [])]
                if any(not name.isascii() for name in spellings) and any(
                        name_key(e['label'], name) != name_key(e['label'], e['name']) for name in spellings):
                    raise ProjectionRefused('stored entity key has conflicting Unicode names; owner identity review required')
            continue
        if e['label'] in ('Project', 'Organization') and not e['name'].isascii():
            # Existing keys may have discarded every non-ASCII letter. Keep the stored UUID
            # only when the name and all stored aliases still identify this exact spelling.
            ascii_name = re.sub('[^a-z0-9]+', ' ', exact_form(e['name'])).strip()
            legacy = ident(group, 'entity', 'shared', e['label'], name_key(e['label'], ascii_name))
            old = shared_by_uuid.get(legacy)
            if old and e['label'] in old['labels']:
                names = {name_key(e['label'], s) for s in [old['name'], *(old.get('aliases') or [])]}
                if names != {name_key(e['label'], e['name'])}:
                    raise ProjectionRefused('legacy entity key lost Unicode name distinctions; owner identity review required')
                remap[e['uuid']] = (old['uuid'], old['name'])
            continue
        if fuzzy_index is None:
            continue
        fuzzy = fuzzy_form(e['name'])
        scored = fuzzy_index.query(e['name'], e['label'])
        if not scored:
            continue
        score, best = scored[0]
        if score >= FUZZY_THRESHOLD and specific(fuzzy):
            remap[e['uuid']] = (best['uuid'], best['name'])
        near += [dict(label=e['label'], name=e['name'], existing=r['name'], existing_uuid=r['uuid'],
                      score=round(s, 3), merged=e['uuid'] in remap and r['uuid'] == remap[e['uuid']][0])
                 for s, r in scored if s >= NEAR_MISS]
    # People: a first name alone is the one full name it matches, in either order and within one plan (for example,
    # "Alex" and "Alex Chen": unambiguous first-name matches resolve directly, while multi-match names are queued).
    existing_by_first: dict[str, list[dict]] = {}
    for r in rows:
        if 'Person' not in r['labels']:
            continue
        words = (r['name'] or '').split()
        if words:
            existing_by_first.setdefault(words[0].lower(), []).append(
                dict(uuid=r['uuid'], name=r['name'], planned=False))
    wanted_people_by_first: dict[str, list[dict]] = {}
    for x in wanted:
        if x['label'] != 'Person':
            continue
        words = (x['name'] or '').split()
        if words:
            wanted_people_by_first.setdefault(words[0].lower(), []).append(x)
    for e in wanted:
        if (e['label'] != 'Person' or e.get('scope', 'shared') != 'shared' or e['uuid'] in remap
                or e['uuid'] in shared_by_uuid):
            continue
        words = (e['name'] or '').split()
        if not words:
            continue
        first = words[0].lower()
        pool = list(existing_by_first.get(first, ())) + [
            dict(uuid=x['uuid'], name=x['name'], planned=True)
            for x in wanted_people_by_first.get(first, ())
            if x['uuid'] != e['uuid'] and x['uuid'] not in remap]
        found = person_match(e['name'], pool)
        if found and found[0] == 'merge':
            remap[e['uuid']] = (found[1]['uuid'], found[1]['name'])
            near.append(dict(label='Person', name=e['name'], existing=found[1]['name'],
                             existing_uuid=found[1]['uuid'], score=None, merged=True, rule='first name'))
        elif found:
            from wary.graph import review_queue
            review_queue.add('ambiguous', '', f"person name {e['name']!r} matches more than one person",
                             key=e['name'], item=dict(name=e['name'], candidates=found[1]), group=group)
            near.append(dict(label='Person', name=e['name'], existing=', '.join(found[1]), score=None, merged=False,
                             rule='first name, ambiguous'))
    # One entity, several spellings (for example "alex", "alex chen", and "alex.chen@example.com"): the node shows its
    # fullest name and keeps the others as wary_aliases. An existing node is renamed in place; its name embedding is
    # refreshed when an embedder is given.
    incoming = {e['uuid']: e for e in wanted}
    for new, (target, shown) in list(remap.items()):
        spelling = incoming[new]['name']
        best = shown if new in pinned else fullest(shown, spelling, incoming[new]['label'])
        remap[new] = (target, best)
    if persist:
        await persist_shared_names(driver, group, wanted, remap, embedder, shared_by_uuid)
    return remap, near


def clean_aliases(name: str, aliases) -> list[str]:
    """Normalize whitespace, drop empty/self-referential aliases (case-insensitively), and deduplicate case-insensitively."""
    own = ' '.join((name or '').strip().split()).lower()
    by_key = {}
    for raw in aliases or ():
        if not isinstance(raw, str):
            continue
        norm = ' '.join(raw.strip().split())
        if not norm or norm.lower() == own:
            continue
        key = norm.lower()
        prior = by_key.get(key)
        if prior is None or (prior.islower() and not norm.islower()):
            by_key[key] = norm
    return sorted(by_key.values())


async def persist_shared_names(driver, group: str, entities: list[dict], remap: dict, embedder=None,
                               existing: dict | None = None) -> None:
    """Persist the already-decided spelling changes only after a caller's write preflight passes."""
    if not remap:
        return
    rows, _, _ = await driver.execute_query(
        owner.schema_text('MATCH (n:Entity {group_id: $group}) WHERE n.uuid IN $uuids '
        'RETURN n.uuid AS uuid, n.name AS name, n.wary_aliases AS aliases'),
        group=group, uuids=sorted({v[0] for v in remap.values()}))
    stored = {r['uuid']: r for r in rows}
    if existing is None:
        existing = stored
    incoming = {e['uuid']: e for e in entities}
    owner_uuids = {ident(group, 'entity', slug) for slug in (owner.owner_slug(), *owner.owner_legacy_roles())}
    changed = False
    for new, (target, best) in remap.items():
        if target not in existing or target in owner_uuids:
            continue
        shown = existing[target]['name']
        spelling = incoming[new]['name']
        prior_aliases = (stored.get(target) or existing[target]).get('aliases') or []
        cleaned = clean_aliases(best, [*prior_aliases, shown, spelling])
        await driver.execute_query(
            owner.schema_text('MATCH (n:Entity {uuid: $uuid, group_id: $group}) SET n.name = $best, n.wary_aliases = $aliases'),
            uuid=target, group=group, best=best, aliases=cleaned)
        changed = True
        if target in stored:
            stored[target] = dict(stored[target], name=best, aliases=cleaned)
        existing[target] = dict(existing[target], name=best, aliases=cleaned)
        if best != shown and embedder is not None:
            vector = await embedder.create(input_data=[best.replace('\n', ' ')])
            await driver.execute_query('MATCH (n:Entity {uuid: $uuid, group_id: $group}) SET n.name_embedding = $v',
                                       uuid=target, group=group, v=vector)
    if changed:
        from wary.recall import node_reads as _node_reads
        _node_reads.invalidate_catalog(group)


def fullest(a: str, b: str, label: str | None = None) -> str:
    """The spelling a merged entity shows: a name over an address, then more words, then the longer. A Person never
    takes a spelling that is not a name (e.g., "Alice" must not become "Alice and Bob"), and the owner stays owner_name."""
    if label == 'Person':
        for candidate in (a, b):
            if owner.is_owner_name(candidate):
                return owner.owner_name()
    rank = lambda n: (label != 'Person' or person_names.shareable(n), '@' not in n, len(n.split()), len(n))  # noqa: E731
    return max((a, b), key=rank)


def person_match(name: str, pool: list[dict]) -> tuple | None:
    """('merge', person) when a first name alone and a full name are unambiguously one person; ('ambiguous', names)
    when several could be; None when nothing matches. pool: dicts with uuid, name and planned (in the same plan,
    not yet in the graph). A full name merges only into an existing first-name node, never a planned one, so two
    names in one plan cannot merge into each other."""
    words = name.split()
    if not words or not person_names.shareable(name) or owner.is_owner_name(name):
        return None
    # Only names take part, never a list or a description, and never the owner's node (P1, P2; 2026-11-09).
    pool = [p for p in pool if not owner.is_owner_name(p['name']) and person_names.kind(p['name']) == 'name']
    first = words[0].lower()
    full = {p['name']: p for p in pool if len(p['name'].split()) >= 2 and p['name'].split()[0].lower() == first}
    if len(words) == 1:
        if len(full) == 1:
            return ('merge', next(iter(full.values())))
        return ('ambiguous', sorted(full)) if full else None
    single = [p for p in pool if not p['planned'] and p['name'].lower() == first]
    if not single:
        return None
    others = sorted(n for n in full if name_key('Person', n) != name_key('Person', name))
    return ('ambiguous', [name] + others) if others else ('merge', single[0])


async def near_misses(driver, group: str) -> list[dict]:
    """Every pair of shared nodes with one label scoring >= NEAR_MISS, whatever order they arrived in: the review list.
    resolve_shared only sees what already exists, so two spellings from one source never meet there."""
    rows, _, _ = await driver.execute_query(
        owner.schema_text('MATCH (n:Entity {group_id: $group}) WHERE n.wary_scope = "shared" AND NOT n.uuid IN $owner_uuids '
        'AND any(l IN labels(n) WHERE l IN $labels) RETURN n.uuid AS uuid, n.name AS name, labels(n) AS labels'),
        group=group, labels=list(SHARED_LABELS),
        owner_uuids=sorted({ident(group, 'entity', slug) for slug in (owner.owner_slug(), *owner.owner_legacy_roles())}))
    return find_near_misses([dict(r) for r in rows], threshold=NEAR_MISS)


def apply_remap(group: str, p: dict, remap: dict) -> None:
    """Point a plan's records and mentions at the existing nodes resolve_shared chose."""
    if not remap:
        return
    p['entities'] = [dict(e, uuid=remap[e['uuid']][0], name=remap[e['uuid']][1]) if e['uuid'] in remap else e
                     for e in p['entities']]
    p['entities'] = list({e['uuid']: e for e in p['entities']}.values())
    for e in p['edges']:
        e['source'] = remap.get(e['source'], (e['source'],))[0]
        e['target'] = remap.get(e['target'], (e['target'],))[0]
        if e['source'] == e['target']:
            raise ProjectionRefused(f"record {e['attributes'].get(owner.prop('record_id'), e['uuid'])}: "
                                    f"self-loop RELATES_TO edge refused ({e['source']} -> {e['target']})")
    mentions = {}
    for m in p['mentions']:
        target = remap.get(m['entity'], (m['entity'],))[0]
        mid = ident(group, 'mentions', m['episode'], target)
        mentions[mid] = dict(m, uuid=mid, entity=target)
    p['mentions'] = list(mentions.values())


def log(group: str, **entry) -> None:
    path = record_path(group)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps({'at': datetime.now(timezone.utc).isoformat(timespec='seconds'), **entry}) + '\n'
    with path.open('a+b') as f:
        # A kill mid-write leaves a final line with no newline; the next entry starts on its own line, so it is
        # never glued onto the torn one (which readers skip).
        if f.seek(0, 2):
            f.seek(-1, 2)
            torn = f.read(1) != b'\n'
        else:
            torn = False
        f.write((b'\n' if torn else b'') + line.encode('utf-8'))


_LEDGER: dict = {}  # path -> ((mtime_ns, size), rows): the ledger is read once per process until the file changes


def ledger(group: str) -> list[dict]:
    """The projection ledger's rows, parsed once per process and again only when the file changed. A line that is not
    valid JSON (a write cut off by a kill) is skipped with a warning, never a crash: every source's projection reads
    this file, so one torn line must not stop the load."""
    path = record_path(group)
    if not path.exists():
        return []
    stat = path.stat()
    stamp = (stat.st_mtime_ns, stat.st_size)
    cached = _LEDGER.get(path)
    if cached and cached[0] == stamp:
        return cached[1]
    rows = []
    for number, line in enumerate(path.read_text(encoding='utf-8').split('\n'), 1):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            warnings.warn(f'{path}: line {number} is not valid JSON (torn write?); skipped', stacklevel=2)
    _LEDGER[path] = (stamp, rows)
    return rows


def last_entry(group: str, ref: str, revision: str) -> dict | None:
    found = None
    for row in ledger(group):
        if row['ref'] == ref and row['revision'] == revision:
            found = row
    return found


def committed_revision(group: str, ref: str, other_than: str) -> bool:
    return any(row['ref'] == ref and row['status'] == 'committed' and row['revision'] != other_than
               for row in ledger(group))


def complete_identity(entry: dict, registry: Path | None = None, *, check_only: bool = False) -> int:
    """Finish the exact committed assignment before ingest may skip its projection.

    Registry is explicit because ingest's child environment need not match this
    process's import-time identity.REGISTRY. No graph read, re-plan or model call.
    A legacy incomplete row or conflicting/voided assignment stays a visible refusal.
    With check_only, return the number of rows to repair without writing them.
    """
    if entry.get('status') != 'committed':
        raise ProjectionRefused('identity completion requires a committed projection')
    refuse_legacy_copy_settings()
    ref, revision = entry['ref'], entry['revision']
    path = Path(registry if registry is not None else identity.REGISTRY) / f'{identity.digest(ref)[:16]}.jsonl'
    raw = path.read_bytes().decode('utf-8') if path.exists() else ''
    try:
        rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
    except ValueError as exc:
        raise ProjectionRefused(f'identity registry is malformed; preserved for review: {path}') from exc
    active = [r for r in identity.assignments(rows) if r['revision'] == revision]
    receipt = entry.get('identity_completion')
    if receipt is None:
        if not active:
            raise ProjectionRefused('legacy committed projection has no identity assignment or recovery payload; '
                                    'resume its pinned original artifacts before new capture')
        return 0
    if (entry.get('identity_completion_sha256') != digest(json.dumps(receipt, sort_keys=True))
            or receipt.get('assignment', {}).get('revision') != revision
            or receipt.get('assignment', {}).get('type') != 'assigned'):
        raise ProjectionRefused('committed identity recovery payload does not match its pinned digest/revision')
    assignment = receipt['assignment']
    if (not active and any(r['type'] == 'voided' and r.get('revision') == revision for r in rows)
            and receipt.get('registry_before_sha256') != digest(json.dumps(rows, sort_keys=True))):
        # A new explicit projection may reassign a voided revision. Its receipt
        # pins the history it actually planned from; a later void cannot be undone
        # by replaying an older committed receipt.
        raise ProjectionRefused('committed identity assignment was explicitly voided; recovery cannot restore it')
    # Compare JSON forms: ledger round trips legitimately turn tuple pairs into lists.
    same = lambda a, b: json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    if len(active) > 1 or (active and not same({k: active[0].get(k) for k in assignment}, assignment)):
        raise ProjectionRefused('committed identity recovery conflicts with the existing assignment')
    additions = [] if active else [assignment]
    for rename in receipt['renames']:
        matched = [r for r in rows if r['type'] == 'lens_rename' and r.get('revision') == revision
                   and r.get('key') == rename['key']]
        if any(not same({k: r.get(k) for k in rename}, rename) for r in matched):
            raise ProjectionRefused('committed identity recovery conflicts with a lens rename')
        if not matched:
            additions.append(rename)
    if additions and not check_only:
        # One source has one writer under ingestion's group/source ownership. Atomic
        # replacement leaves either all prior bytes or complete additional rows on kill.
        # Preserve history verbatim; never skip or rewrite malformed existing evidence.
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + '.finalize.tmp')
        at = datetime.now(timezone.utc).isoformat(timespec='seconds')
        suffix = ''.join(json.dumps(dict(at=at, ref=ref, **r), ensure_ascii=False) + '\n' for r in additions)
        with temporary.open('w', encoding='utf-8', newline='') as stream:
            stream.write(raw + ('\n' if raw and not raw.endswith('\n') else '') + suffix)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    return len(additions)


def spanning(candidates: list[dict], wanted: list[str], quote: str | None = None) -> list[dict] | None:
    """The fewest consecutive episodes of one message whose text, rejoined, holds every excerpt.

    episode_parts splits an oversized message at paragraphs and prefixes each later piece "<speaker> (continued): ";
    dropping that prefix and rejoining with the blank line it was cut at restores the message's own text, so a quote
    is still checked against contiguous source words across split episodes. Shortest run first, so every episode named holds part
    of the quote. None when no run holds it.
    """
    ordered = sorted(candidates, key=lambda p: p['position'])
    for length in range(2, len(ordered) + 1):
        for i in range(len(ordered) - length + 1):
            run = ordered[i:i + length]
            joined = '\n\n'.join([run[0]['body']] + [p['body'].removeprefix(f"{p['speaker']} (continued): ")
                                                     for p in run[1:]])
            if (match(quote, joined) != 'none' if quote is not None else all(w in plain(joined) for w in wanted)):
                return run
    return None


ASSISTANT_BY_SOURCE = {
    'chatgpt-native': 'ChatGPT',
    'chatgpt-export': 'ChatGPT',
    'claude-web': 'Claude',
    'claude-export': 'Claude',
    'claude-code': 'Claude',
    'codex': 'Codex',
    'antigravity': 'Antigravity',
    'antigravity-remote': 'Antigravity',
    'gemini-cli': 'Gemini',
    'gemini-web': 'Gemini',
    'muse-web': 'Muse',
    'grok-web': 'Grok',
    'wary-workbench': 'Wary Workbench',
}
_SOURCE_SURFACES = {
    'chatgpt-native': 'chatgpt',
    'chatgpt-export': 'chatgpt',
    'claude-web': 'claude-web',
    'claude-export': 'claude-web',
    'claude-code': 'claude',
    'codex': 'codex',
    'antigravity': 'antigravity',
    'antigravity-remote': 'antigravity-remote',
    'gemini-cli': 'gemini-cli',
    'gemini-web': 'gemini-web',
    'muse-web': 'muse-web',
    'grok-web': 'grok-web',
    'wary-workbench': 'workbench',
}
_UUID8_RE = re.compile(r'([0-9a-f]{8})-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{8,12}', re.IGNORECASE)
_SCOPED_PREFIX_RE = re.compile(r'^\[[a-z0-9_-]+:[a-z0-9_-]+\]\s+', re.IGNORECASE)


def source_tag(ref: str) -> str:
    """Short stable `surface:id8` tag for a source-scoped generic artifact."""
    head, tail = ref.split(':', 1) if ':' in ref else ('src', ref)
    surface = _SOURCE_SURFACES.get(head, head)
    uuids = _UUID8_RE.findall(tail)
    short = uuids[-1].lower() if uuids else (tail if 0 < len(tail) <= 12 and '/' not in tail else digest(ref)[:8])
    return f'{surface}:{short}'


def scoped_artifact_name(ref: str, name: str) -> str:
    """Prefix a source-scoped generic Artifact display name while preserving UNIDENTIFIED and idempotency."""
    if not ref or name == UNIDENTIFIED or _SCOPED_PREFIX_RE.match(name):
        return name
    return f'[{source_tag(ref)}] {name}'


def chat_assistant(ref: str, messages: list[dict] | None = None) -> str | None:
    """The assistant a chat talks to, as its own messages name it (1,343 of the 1,376 prepared chats of the 2026-11-05
    rebuild name it on every assistant message), else as its source says (chatgpt-native ChatGPT, claude-web and
    claude-code Claude, codex Codex). None for a source with neither."""
    named = next((m.get('speaker') for m in messages or [] if m.get('role') == 'assistant' and m.get('speaker')), None)
    return named or ASSISTANT_BY_SOURCE.get(ref.split(':', 1)[0])


# Assistant family hierarchy: generic mentions land on a family node (ChatGPT, Claude, Codex, Gemini), while named
# surfaces ("Claude Code", "Claude Desktop") keep their own node linked to their family by VARIANT_OF. That edge
# stays outside RELATES_TO so retrieval/currency walks do not confuse variants, while backup and reset preserve it.
# Custom named personas may be supplied via owner.assistant_aliases() in config.yaml / WARY_ASSISTANT_ALIASES.
ASSISTANT_NAMES = tuple(dict.fromkeys(ASSISTANT_BY_SOURCE.values()))
ASSISTANT_FAMILIES = {name.casefold(): name for name in ASSISTANT_NAMES}
ASSISTANT_VARIANTS = {'claude code': ('Claude Code', 'Claude'), 'claude.ai': ('claude.ai', 'Claude'),
                      'claude web': ('claude.ai', 'Claude'), 'claude desktop': ('Claude Desktop', 'Claude'),
                      'gemini cli': ('Gemini CLI', 'Gemini')}
FAMILY_EDGE = 'VARIANT_OF'
FAMILY_CONTRACT = owner.contract('assistant-family')


def _assistant_variants() -> dict[str, tuple[str, str]]:
    return {**ASSISTANT_VARIANTS, **owner.assistant_aliases()}


def named_assistant(name: str) -> str | None:
    key = ' '.join(name.casefold().split())
    if key in ASSISTANT_FAMILIES:
        return ASSISTANT_FAMILIES[key]
    variant = _assistant_variants().get(key)
    return variant[0] if variant else None


def assistant_family(name: str) -> str | None:
    """The family a named surface or persona belongs to ("Claude Code" -> Claude, or configured alias), else None."""
    found = _assistant_variants().get(' '.join(name.lower().split()))
    return found[1] if found else None


async def link_variants(driver, group: str, entities: list[dict]) -> int:
    """Tie each variant node among entities (dicts with uuid, name, label) to its family node with one VARIANT_OF, when
    both exist; idempotent, so a later projection adds a tie whose family node was missing. Returns ties made."""
    made = 0
    for e in entities:
        family = assistant_family(e['name']) if e.get('label') == 'Assistant' else None
        if not family:
            continue
        family_uuid = ident(group, 'entity', *entity_key('-', 'Assistant', family))
        rows, _, _ = await driver.execute_query(
            owner.schema_text(f'MATCH (v:Entity {{uuid: $v, group_id: $group}}), (f:Entity {{uuid: $f, group_id: $group}}) '
            f'MERGE (v)-[r:{FAMILY_EDGE} {{group_id: $group}}]->(f) '
            'ON CREATE SET r.uuid = $uid, r.wary_contract = $contract, r.created_at = datetime() '
            'RETURN r.uuid = $uid AS made'), v=e['uuid'], f=family_uuid, group=group, contract=FAMILY_CONTRACT,
            uid=ident(group, 'variant-of', e['uuid'], family_uuid))
        made += sum(1 for r in rows if r['made'])
    return made


_NON_SOFTWARE_SINGLE_WORDS = frozenset("""
    children child parent parents family families wife husband son daughter kids kid baby toddler mother father
    mom dad brother sister mindset relationship relationships principle principles strategy strategies ethics
    health fitness diet nutrition retirement budget finances parenting marriage clothing garden gardening
    """.split())
_NON_SOFTWARE_CONCEPT_HEADS = frozenset("""
    family families relationship relationships principle principles mindset strategy strategies acceptance
    restriction nesting analogy guidance philosophy ethics policy culture governance discipline taxonomy
    hierarchy approach methodology procedure procedures checklist checklists marketing modularization
    comparison tradeoff tradeoffs boundary boundaries failure decision decisions discussion overview
    summary recap
    """.split())
_SOFTWARE_QUALIFIER_WORDS = frozenset("""
    subprocess terminal script plugin library sdk cli api server client engine database db app tool bot agent
    model service platform framework runtime hook extractor index search schema driver package module extension
    browser os editor ide mcp parser renderer runner loader router worker daemon process thread container image
    kernel compiler linter formatter tracker monitor scanner checker validator adapter wrapper bridge gateway
    proxy store cache queue pipeline harness workbench gallery vault sync backup export import
    """.split())
_CLAUSE_SIGNAL_WORDS = frozenset("""
    that which who whose recognizing regarding concerning about between when where while because
    """.split())
_PROSE_LINK_WORDS = frozenset("""
    of to and vs versus instead across
    """.split())
_FILE_EXT_RE = re.compile(r'\.[a-z0-9]{1,6}$', re.IGNORECASE)
_ALNUM_RE = re.compile(r'[^a-z0-9]+')


def normalize_software_label(name: str, label: str) -> str:
    """Deterministically prevent obvious non-software concepts/clauses from landing as :Software."""
    if label != 'Software':
        return label
    raw = ' '.join((name or '').split()).strip()
    if not raw:
        return label
    raw_words = raw.split()
    # Preserve single-token file paths, repo slugs, URLs, and filenames (e.g. wary/graph/records.py, owner/repo).
    if len(raw_words) == 1 and ('/' in raw or '\\' in raw or _FILE_EXT_RE.search(raw)):
        return label
    # Multi-sentence prose or long 6+ word descriptions are Topics, not concrete Software.
    if _has_internal_sentence(raw, raw_words):
        return 'Topic'
    if len(raw) >= 65 and len(raw_words) >= 6:
        return 'Topic'
    text = person_names.clean(name)
    if not text:
        return label
    # Comma-separated list of 3+ distinct items (e.g. "production Neo4j, release staging, scheduled tasks, ...").
    comma_parts = [p.strip() for p in text.split(',') if p.strip()]
    words = text.lower().replace('_', ' ').split()
    if not words:
        return label
    if len(comma_parts) >= 3 and len(words) >= 4:
        return 'Topic'
    # Preserve short filename phrases (e.g. "restore-codex-projects.py", "Python script.py").
    if len(words) <= 3 and _FILE_EXT_RE.search(text) and ',' not in text:
        return label
    # Preserve single-token CamelCase / code identifiers (e.g., Graphiti, PowerShell, SQLite, Neo4j).
    if len(words) == 1:
        if any(ch.isdigit() for ch in text) or re.search(r'[a-z][A-Z]', text):
            return label
        return 'Topic' if words[0].strip('.,;:') in _NON_SOFTWARE_SINGLE_WORDS else label
    # Evaluate grammatical clause structure and concept head nouns BEFORE software modifier checks so
    # "Library First Principle" (head=principle) and "The schema change that restricted..." reclassify to Topic,
    # while "Python Library" (head=library) and "child subprocess" (head=subprocess) stay Software.
    if words[0] in person_names.OPENERS and len(words) >= 6:
        if any(w.strip('.,;:') in _CLAUSE_SIGNAL_WORDS for w in words):
            return 'Topic'
        if (not any(w.strip('.,;:') in _SOFTWARE_QUALIFIER_WORDS for w in words)
                and any(w.strip('.,;:') in _PROSE_LINK_WORDS for w in words)):
            return 'Topic'
    last = words[-1].strip('.,;:')
    if last in _NON_SOFTWARE_CONCEPT_HEADS:
        return 'Topic'
    if last in ('skill', 'skills') and any(
        w.strip('.,;:') in ('family', 'families', 'parent', 'child', 'children', 'reasoning', 'multi-family')
        for w in words[:-1]
    ):
        return 'Topic'
    if any(w.strip('.,;:') in _SOFTWARE_QUALIFIER_WORDS for w in words):
        return label
    return label


def url_aliases_for_subject(name: str, label: str, statement: str, evidence: list[dict]) -> list[str]:
    """Deterministic zero-LLM URL/domain-stem and repo-slug alias extraction for a record subject."""
    if label in ('Person', 'Assistant') or not isinstance(name, str) or not name.strip():
        return []
    from wary.recall.url_fields import domain_stem, extract_url_fields

    candidates: list[str] = []
    if '://' in name or '.' in name:
        direct = extract_url_fields(name)
        candidates.extend((*direct.domains, *direct.domain_stems, *direct.repo_slugs))

    context_parts = [statement or '']
    for ev in evidence or ():
        if isinstance(ev, dict):
            q = ev.get('quote') or ev.get('sentence')
            if isinstance(q, str) and q:
                context_parts.append(q)
    blob = ' '.join(context_parts)
    if 'http://' in blob.lower() or 'https://' in blob.lower() or '.' in blob:
        extracted = extract_url_fields(blob)
        c_name = _ALNUM_RE.sub('', name.lower())
        if len(c_name) >= 4:
            for dom in extracted.domains:
                stem = domain_stem(dom) or ''
                c_stem = _ALNUM_RE.sub('', stem)
                if stem and stem in extracted.domain_stems and len(c_stem) >= 5 and (
                    c_stem in c_name or (len(c_name) >= 5 and c_name in c_stem)
                ):
                    candidates.extend((dom, stem))
            for slug in extracted.repo_slugs:
                if '/' in slug:
                    repo = slug.split('/', 1)[1]
                    c_repo = _ALNUM_RE.sub('', repo.lower())
                    if len(c_repo) >= 5 and c_repo in c_name:
                        candidates.extend((slug, repo))
    return clean_aliases(name, candidates)


def thing_for(label: str, name: str, assistant: str | None, acting: bool) -> tuple[str, str]:
    """(name, label) for a generic name of an assistant, resolved from the chat: "Assistant", "conversation assistant",
    and "you" map to the chat's assistant; "AI" is the chat's assistant when it acts, and the Topic "AI" when it is what
    a statement is about; "another AI" and every other name pass unchanged. Also prevents obvious non-software concepts
    from landing under :Software."""
    if label not in ('Assistant', 'Software'):
        return name, label
    canonical = named_assistant(name)
    if canonical:
        return canonical, 'Assistant'
    alias = person_names.assistant_alias(name)
    if assistant and (alias == 'self' or (alias == 'general' and acting)):
        return assistant, 'Assistant'
    if alias == 'general' and not acting:
        return 'AI', 'Topic'
    return name, normalize_software_label(name, label)


def actor_entity(record: dict, assistant: str) -> tuple[str, str, str | None]:
    """(name, label, authored_by)."""
    role = record['actor_role']
    if owner.is_owner_role(role):
        return owner.owner_name(), 'Person', 'user'
    if role == 'conversation_assistant':
        return assistant, 'Assistant', 'model'
    if role == 'other_named':
        name = record['actor_name'].strip()
        if person_names.assistant_alias(name) == 'self':  # "the assistant" named as an actor is this chat's
            return assistant, 'Assistant', 'model'
        canonical = named_assistant(name)
        if canonical:
            return canonical, 'Assistant', 'model'
        return name, 'Person', 'imported'
    return UNIDENTIFIED, 'Artifact', None


def _entity_resolver(group, ref, assistant, entities, members):
    """Resolve node identities consistently in acceptance and projection."""
    decided = person_decisions(ref, group)

    def entity(name, label, scoped, whole=False, acting=False):
        name, label = thing_for(label, name, assistant, acting)  # "Assistant", "you", "AI" from this chat
        if label == 'Person' and not whole and person_names.is_list(name):
            # Several people named together ("Alice Morgan, Bob Chen and Carol Diaz"): each is their own
            # shared node, and the record's subject is this source's node for the group, its names delimited.
            people = [canonical_name('Person', x) for x in person_names.people(name)]
            people = [decided.get(x, x) for x in people]  # resolved members
            uid = entity(person_names.joined(people), 'Person', True, whole=True)
            members[uid] = [entity(x, 'Person', True) for x in people]
            entities[uid]['members'] = people
            return uid
        written = name
        name = canonical_name(label, name)
        separate = False
        if label == 'Person':  # wary-person: resolve per-source person decisions and owner roles
            name, separate, _ = person_for(ref, group, written, decided)
        # "Someone else": this source's person of that name is its own, never merged with the known ones.
        key = (ref, label, name.lower()) if separate else entity_key(ref, label, name)
        uid = ident(group, 'entity', *key)
        shared = not scoped or key[0] != ref
        shown = scoped_artifact_name(ref, name) if label == 'Artifact' and not shared else name
        entities.setdefault(uid, dict(uuid=uid, name=shown, label=label, scope='shared' if shared else ref))
        if shown != name:
            extra = entities[uid].setdefault('extra', {})
            extra[owner.prop('aliases')] = clean_aliases(shown, [*(extra.get(owner.prop('aliases')) or []), name])
        # A person named by role or relation ("the new guy", "User's wife", or a resolved descriptor)
        # keeps that role on the node, so the description is an attribute, not an identity.
        if label == 'Person' and person_names.kind(written) == 'descriptor':
            entities[uid].setdefault('roles', [])
            if written not in entities[uid]['roles']:
                entities[uid]['roles'].append(written)
        return uid

    return entity


def _record_endpoints(r, artifact, messages, group, assistant, entity):
    """Resolve the binary edge before any graph-dependent merge."""
    from wary.extract import entity_binding
    bound = None
    actor_name, actor_label, authored_by = actor_entity(r, assistant)
    actor = entity(actor_name, actor_label, not (actor_label == 'Person' and owner.is_owner_name(actor_name)), acting=True)
    # memory_model: a DECISION's source is the person deciding. The proposer stays in wary_actor and is
    # mentioned by its evidence episodes.
    decider = entity(owner.owner_name(), 'Person', False) if r['kind'] == 'DECISION' else actor
    if r['kind'] in WORLD_KINDS:
        holder = str(r.get('holder') or '').strip()
        if holder and not owner.is_owner_name(holder) and holder.casefold() != 'household':
            decider = entity(holder, 'Person', True)
    if r.get('subject_reference'):
        try:
            manifest = entity_binding.get_manifest(r['subject_reference'], artifact)
            bound = entity_binding.bind(r['subject_reference'], manifest, artifact['ref'], messages,
                                        r['subject_type'], r['subject'], group)
        except entity_binding.BindingRefused as exc:
            raise ProjectionRefused(f"record {r['key']} entity binding: {exc}") from exc
        subject = bound['uuid']
    else:
        if 'entity_resolution' in r or 'entity_reference' in r:
            raise ProjectionRefused(f"record {r['key']} entity choice was not decorated against its source inventory")
        subject = entity(r['subject'], r['subject_type'], True)
    return actor_name, authored_by, actor, decider, subject, bound


GRAPHABILITY_REFUSALS = frozenset({'coincident_endpoints', 'depends_on_refused_record'})


def merge_coverage_gaps(*values):
    """Retain whole warnings verbatim, first-seen order, without splitting prior aggregates."""
    warnings = []
    for value in values:
        if value is None or value == '':
            continue
        if not isinstance(value, str):
            raise ValueError('coverage_gaps must be a string')
        if value not in warnings:
            warnings.append(value)
    return '\n\n'.join(warnings)


def graphability_scope(*artifacts):
    groups = {a['graphability_group'] for a in artifacts if a.get('graphability_group')}
    if len(groups) > 1:
        raise ProjectionRefused('Graphability review belongs to different destination groups; re-accept the original rows')
    return {'graphability_group': groups.pop()} if groups else {}


def _check_graphability_group(artifact, group):
    if artifact.get('graphability_group') not in (None, group):
        raise ProjectionRefused('Graphability review belongs to another group; re-accept the original rows for this destination')


def partition_graphable(artifact, messages, *, group=None):
    """Keep the original keys and citations of both publishable and refused records."""
    group = group or owner.default_group()
    _check_graphability_group(artifact, group)
    ref = artifact['ref']
    by_number = {m.get('n', n): m for n, m in enumerate(messages, 1)}
    assistant = chat_assistant(ref, messages) or 'assistant'
    entity = _entity_resolver(group, ref, assistant, {}, {})
    kept, refused, blocked = [], [], set()
    for r in artifact['records']:
        _, _, _, source, subject, _ = _record_endpoints(r, artifact, messages, group, assistant, entity)
        # Validated changes always point to an earlier record; this also holds transitive dependents.
        dependencies = [c['key'] for c in r.get('changes') or [] if c['key'] in blocked]
        if source == subject:
            code = 'coincident_endpoints'
            why = f"{r['kind']} source and subject resolve to the same graph entity ({source}); record held for review"
        elif dependencies:
            code = 'depends_on_refused_record'
            why = f"Record depends on a refused record ({', '.join(dependencies)}); retain the original changes for review"
        else:
            kept.append(r)
            continue
        blocked.add(r['key'])
        citations = []
        for e in r['evidence']:
            msg = by_number.get(e.get('message'))
            if msg and (native := msg.get('id') or msg.get('native_id')):
                when = msg.get('at')
                citations.append(dict(message=e['message'], native_id=native, role=msg.get('role'),
                                      at=when.isoformat() if isinstance(when, datetime) else when))
        refused.append(dict(r, refusal_code=code, refusal_group=group, refusal_citations=citations, problems=[why]))
    return kept, refused


def apply_graphability(artifact, messages, *, group=None):
    group = group or owner.default_group()
    kept, refused = partition_graphable(artifact, messages, group=group)
    if not refused:
        return artifact
    return dict(artifact, graphability_group=group, records=kept, refused=[*(artifact.get('refused') or []), *refused])


def refresh_graphability(path, messages, *, group=None):
    """Recheck a persisted stage without rewriting unchanged evidence; republish a missed queue receipt on retry."""
    from wary.graph import review_queue
    from wary.extract.calls import _save
    path = Path(path)
    artifact = json.loads(path.read_bytes())
    updated = apply_graphability(artifact, messages, group=group)
    if updated is not artifact:
        _save(path, updated)
    if updated.get('refused'):
        review_queue.from_refused(path)
    return updated


def plan(group: str, item: dict, artifact: dict, parts: list[dict], blocks: list[dict],
         registry: list[dict] | None = None, *, expected_pairs: dict | None = None) -> dict:
    """Everything the writer will create, with deterministic ids. Pure: no graph or model calls.

    registry: the source's identity rows (identity.rows); logical ids are assigned from it (wary/graph/identity.py).
    expected_pairs: optional immutable contextual qualification map pre-validated outside plan(); None keeps legacy mode.
    """
    ref = item['ref']
    _check_graphability_group(artifact, group)
    if artifact['contract'] not in (CONTRACT, *LEGACY):
        raise ProjectionRefused(f"unknown contract {artifact['contract']}")
    if artifact['ref'] != ref:
        raise ProjectionRefused('artifact is for a different source')
    revision = digest(json.dumps(artifact, sort_keys=True))
    messages = {n: dict(b, n=n) for n, b in enumerate(blocks, 1)}
    try:
        # A revision already assigned keeps its ids exactly; otherwise assign from what the source has known.
        done = next((row for row in identity.assignments(registry or []) if row['revision'] == revision), None)
        assigned = (dict(ids={x['key']: x['logical'] for x in done['records']},
                         how={x['key']: x['how'] for x in done['records']},
                         lineage={x['key']: x['lineage'] for x in done['records'] if x.get('lineage')},
                         pending=[], flagged=done.get('flagged', []), merged=done.get('merged', {}),
                         standing=done.get('standing', []))
                    if done else (identity.assign(ref, identity.facts(artifact, messages), registry or [])
                                  if expected_pairs is None else
                                  identity.assign(ref, identity.facts(artifact, messages), registry or [],
                                                  expected_pairs=expected_pairs)))
    except KeyError as exc:
        raise ProjectionRefused(f'record cites unknown message {exc}') from None
    except identity.IdentityJudgmentConflict as exc:
        raise ProjectionRefused(str(exc)) from None
    if assigned['pending']:
        raise ProjectionRefused(f"identity judgment pending: {assigned['pending']}")
    # A Scrub note carries no dialogue blocks and no records; nothing then needs the assistant's name.
    assistant = chat_assistant(ref, blocks) or 'assistant'  # its own speaker name, else its source's (2026-11-10)
    n_to_block = {n: b for n, b in enumerate(blocks, 1)}
    scrubbed = bool(artifact.get('scrubbed'))
    sanitized_part = None
    if scrubbed:
        if len(parts) != 1 or not parts[0].get('sanitized_note'):
            raise ProjectionRefused('scrubbed artifact must project exclusively through one sanitized_note episode')
        sanitized_part = parts[0]
    pin = artifact.get('source_pin') or {}
    if pin.get('episode_delta') is True and sanitized_part is None:
        # The full native conversation verifies the pin and preserves evidence numbering.
        # Only the selected messages belong to this incremental projection.
        fresh_ids = {n_to_block[n]['id'] for n in pin['new_messages']}
        parts = [part for part in parts if part['messages'] and part['messages'][0] in fresh_ids]
    episodes = {}
    for part in parts:
        name = owner.EP_PREFIX + digest(ref) + ':' + str(part['position']) + ':' + digest(part['body'])
        part['name'] = name
        part['uuid'] = ident(group, 'episode', name)
        episodes[name] = part
    by_message = {}
    for part in parts:
        if part['messages'] and not part.get('sanitized_note'):  # a Scrub note anchors across its covered messages
            by_message.setdefault(part['messages'][0], []).append(part)
    entities, edges, mentions = {}, [], {}
    bound_subjects = {}
    bound_references = []

    members = {}  # constituent people mentioned along with a list node
    entity = _entity_resolver(group, ref, assistant, entities, members)

    def speaker_support(evidence, role):
        return any((m := messages.get(e.get('message'), {})).get('role') == role
                   and _evidence_origin(m, e, scrubbed=scrubbed) == 'speaker' for e in evidence)

    issues = verbatim(artifact, list(messages.values()))
    if issues:
        raise ProjectionRefused(f"record {issues[0]['key']} lacks its author's verbatim principle")
    # Deterministic PROJECT-segment propagation: map every clean-room `project` lens [start_turn, end_turn]
    # span onto all records whose evidence falls inside that turn window (replaces the retired project assignment pass).
    project_segments = [
        (str(rec['subject']).strip(), rec['start_turn'], rec['end_turn'])
        for rec in artifact['records']
        if rec.get('kind') in PROJECT_KINDS
        and rec.get('lens') == 'project'
        and type(rec.get('start_turn')) is int
        and type(rec.get('end_turn')) is int
        and str(rec.get('subject') or '').strip()
    ]
    ids = {r['key']: f"{digest(ref)[:16]}:{revision[:12]}:{r['key']}" for r in artifact['records']}
    for r in artifact['records']:
        attributed = ('user' if owner.is_owner_role(r['actor_role']) else
                      'assistant' if r['actor_role'] == 'conversation_assistant' else None)
        if attributed and not speaker_support(r['evidence'], attributed):
            issues = []
            if not check_pressed(r.get('pressed'), issues) or issues:
                raise ProjectionRefused(f"record {r['key']} lacks evidence authored by its attributed speaker")
        for adoption_item in r.get('adoption', []):
            if adoption_item.get('origin') != 'later_clarification' and not speaker_support(adoption_item['evidence'], 'user'):
                raise ProjectionRefused(f"record {r['key']} lacks owner-authored adoption evidence")
        actor_name, authored_by, actor, decider, subject, bound = _record_endpoints(
            r, artifact, blocks, group, assistant, entity)
        if decider == subject:
            raise ProjectionRefused(f"record {r['key']}: self-loop RELATES_TO edge refused ({decider} -> {subject})")
        if bound is not None:
            existing_entity = entities.get(subject)
            if existing_entity and existing_entity['label'] != bound['label']:
                raise ProjectionRefused(f"record {r['key']} entity binding conflicts with an already planned type")
            entities.setdefault(subject, dict(uuid=subject, name=bound['name'], label=bound['label'], scope=bound['scope']))
            entities[subject]['explicit_binding'] = True
            extra = entities[subject].setdefault('extra', {})
            receipts = json.loads(extra.get(owner.prop('entity_bindings')) or '[]')
            if bound['decision'] not in receipts:
                receipts.append(bound['decision'])
            extra.update(bound['attributes'])
            extra[owner.prop('entity_bindings')] = json.dumps(receipts, ensure_ascii=False, sort_keys=True)
            bound_subjects[r['key']] = bound
            bound_references.append(r['subject_reference'])
        times, episode_uuids = [], []

        def locate(e, targets):
            block = n_to_block.get(e['message'])
            if block is None:
                raise ProjectionRefused(f"record {r['key']} cites unknown message {e['message']}")
            text = block.get('text') or ''
            origin = _evidence_origin(block, e, scrubbed=scrubbed)
            if sanitized_part is not None:
                part = sanitized_part
                times.append(block['at'])
                if part['uuid'] not in episode_uuids:
                    episode_uuids.append(part['uuid'])
                for target in targets:
                    mid = ident(group, 'mentions', part['uuid'], target)
                    mentions[mid] = dict(uuid=mid, episode=part['uuid'], entity=target)
                is_scrub_quote = scrubbed and e.get('match') == 'scrubbed'
                verified_match = 'scrubbed' if is_scrub_quote else (e['match'] if 'match' in e else match(e['quote'], text))
                if verified_match == 'none':
                    raise ProjectionRefused(f"record {r['key']}: evidence does not match message {e['message']}")
                bounds = None if is_scrub_quote else e.get('evidence_range')
                sent = None if is_scrub_quote else sentence_of(e['quote'], text, bounds)
                if sent and ('[REDACTED' in sent.upper()):
                    sent = None
                nested = (
                    {} if (is_scrub_quote or origin != 'speaker')
                    else quoted_context(e['quote'], text, bounds) if block.get('role') == 'user'
                    else reply_to(e['quote'], [dict(n_to_block[k], n=k) for k in range(e['message'] + 1, len(n_to_block) + 1)])
                )
                if nested:
                    nested = dict(nested)
                    if nested.get('reply') and '[REDACTED' in str(nested['reply']).upper():
                        nested.pop('reply', None)
                        nested.pop('reply_message', None)
                    if nested.get('quoted') and '[REDACTED' in str(nested['quoted']).upper():
                        nested.pop('quoted', None)
                return dict(message=e['message'], native_id=block.get('id'), episode=part['uuid'], quote=e['quote'],
                            match=verified_match,
                            role=block.get('role') if origin == 'speaker' else origin,
                            speaker=block.get('speaker') if origin == 'speaker' else None,
                            sentence=sent, **nested,
                            **({'quote_repair': e['quote_repair']} if e.get('quote_repair') else {}))

            candidates = by_message.get(block.get('id'), [])
            wanted = quote_parts(e['quote'])
            bounds = e.get('evidence_range')
            episode_ranges = []
            if bounds is not None:
                if origin == 'unknown':
                    raise ProjectionRefused(f"record {r['key']} has invalid native evidence coordinates")
                run = []
                for index, candidate in enumerate(candidates):
                    prefix = f"{block['speaker']}: " if not index else f"{block['speaker']} (continued): "
                    start = (candidate['position'] - candidates[0]['position'] - len(block['speaker']) - 2) if index else 0
                    end = start + len(candidate['body']) - len(prefix)
                    left, right = max(bounds[0], start), min(bounds[1], end)
                    if left < right and candidate['body'][len(prefix):] == block['text'][start:end]:
                        run.append(candidate)
                        episode_ranges.append(dict(episode=candidate['uuid'], start=left-start+len(prefix),
                                                   end=right-start+len(prefix)))
            else:
                part = next((p for p in candidates if match(e['quote'], p['body']) != 'none'), None)
                run = [part] if part is not None else spanning(candidates, wanted, quote=e['quote'])
            if not run:
                raise ProjectionRefused(f"record {r['key']}: quote not found in the episode for [{e['message']}]")
            # A quote across a split message cites every episode it crosses; the first is where it starts.
            part = run[0]
            times.append(part['at'])
            for p in run:
                if p['uuid'] not in episode_uuids:
                    episode_uuids.append(p['uuid'])
                for target in targets:
                    mid = ident(group, 'mentions', p['uuid'], target)
                    mentions[mid] = dict(uuid=mid, episode=p['uuid'], entity=target)
            # Native speaker and the whole sentence: the quote alone stays the exact span checked.
            # A span quoted ('>') in a user turn is nested in that turn; user words under a quote travel with it.
            if origin != 'speaker':
                nested = {}
            elif block.get('role') == 'user':
                nested = quoted_context(e['quote'], text, bounds)
            else:
                later = [dict(n_to_block[k], n=k) for k in range(e['message'] + 1, len(n_to_block) + 1)]
                nested = reply_to(e['quote'], later)
            verified_match = e['match'] if 'match' in e else match(e['quote'], text)
            if verified_match == 'none':
                raise ProjectionRefused(f"record {r['key']}: evidence does not match message {e['message']}")
            return dict(message=e['message'], native_id=block.get('id'), episode=part['uuid'], quote=e['quote'],
                        match=verified_match,
                        role=block.get('role') if origin == 'speaker' else origin,
                        speaker=block.get('speaker') if origin == 'speaker' else None,
                        sentence=sentence_of(e['quote'], text, bounds), **nested,
                        **(dict(evidence_range=bounds, episode_ranges=episode_ranges) if bounds is not None else {}),
                        **({'quote_repair': e['quote_repair']} if e.get('quote_repair') else {}))

        extra_holders = [decider] if decider != actor else []
        evidence = [locate(e, (actor, subject, *extra_holders, *members.get(actor, []), *members.get(subject, [])))
                    for e in r['evidence']]
        subj_ent = entities.get(subject)
        if subj_ent is not None:
            url_aliases = url_aliases_for_subject(subj_ent['name'], subj_ent['label'], r['statement'], evidence)
            if url_aliases:
                extra = subj_ent.setdefault('extra', {})
                extra[owner.prop('aliases')] = clean_aliases(
                    subj_ent['name'], [*(extra.get(owner.prop('aliases')) or []), *url_aliases])
        owner_node = entity(owner.owner_name(), 'Person', False) if r['adoption'] else None
        source_times = len(times)
        adoption = [dict(a, evidence=[locate(e, (owner_node, subject)) if 'message' in e else dict(e)
                                      for e in a['evidence']]) for a in r['adoption']]
        # A decision is made when the owner acts: own evidence, act's in-source messages, or when a later
        # clarification was stated. The proposal's own time stays with its evidence.
        acted = times[source_times:] + [stated_at(e) for a in r['adoption'] for e in a['evidence'] if 'external' in e]
        decided_at = max(acted or times) if r['kind'] == 'DECISION' else None
        before_end = len(times)
        ended_evidence = (
            [locate(e, (actor, subject, *extra_holders, *members.get(actor, []), *members.get(subject, [])))
             for e in r['ended_evidence']]
            if r['kind'] in WORLD_KINDS and r.get('ended_evidence') else []
        )
        valid_at = decided_at or max(times[:before_end])
        invalid_at = max(times[before_end:]) if ended_evidence and len(times) > before_end else None
        seg_projects = sorted({
            proj for proj, st, en in project_segments
            if any(st <= e['message'] <= en for e in r.get('evidence') or [] if type(e.get('message')) is int)
        })
        attributes = owner.schema_dict(
            wary_record_id=ids[r['key']], wary_source_ref=ref, wary_contract=CONTRACT, wary_revision=revision,
            wary_committed=False, wary_current=False, wary_stance=r['stance'], wary_actor=actor_name,
            wary_actor_role=r['actor_role'], wary_conditions=r['conditions'], wary_reason=r['reason'],
            wary_uncertainty=r['uncertainty'], wary_evidence=json.dumps(evidence, ensure_ascii=False),
            wary_adoption=json.dumps(adoption, ensure_ascii=False),
            wary_changes=json.dumps([dict(record=ids[c['key']], how=c['how']) for c in r['changes']]),
            wary_extractor=artifact['extractor'], wary_extraction_run=artifact['extraction_run'],
            wary_artifact=revision, wary_review=r['review'], project_names=seg_projects,
            wary_logical_id=assigned['ids'][r['key']], wary_identity=assigned['how'][r['key']],
            wary_lineage=json.dumps(assigned['lineage'].get(r['key']), ensure_ascii=False))
        if authored_by:
            attributes['authored_by'] = authored_by
        if scrubbed:
            attributes[owner.prop('scrubbed')] = True
            attributes[owner.prop('scrub_impact')] = json.dumps(
                r.get('scrub_impact') or {'impacted': False, 'action': 'kept_verbatim'},
                ensure_ascii=False, sort_keys=True)
        if r['key'] in bound_subjects:
            bound = bound_subjects[r['key']]
            attributes[owner.prop('entity_binding')] = json.dumps(bound['decision'], ensure_ascii=False, sort_keys=True)
            if bound['decision']['resolution'] == 'unresolved':
                attributes[owner.prop('entity_pending')] = True
                note = 'Entity identity unresolved; the source-scoped mention remains provisional.'
                if note not in attributes[owner.prop('uncertainty')]:
                    attributes[owner.prop('uncertainty')] = '; '.join(x for x in (attributes[owner.prop('uncertainty')], note) if x)
        if r['kind'] == 'DECISION':
            attributes[owner.prop('decided_by')] = owner.owner_slug()
            attributes[owner.prop('decided_at')] = decided_at.isoformat()
            if r['stance'] in ACTS:
                attributes['decision_status'] = r['stance']
        if r['kind'] in DELIVERABLE_KINDS:
            attributes[owner.prop('lens')] = r.get('lens') or 'deliverable'
            for key in ('deliverable_kind', 'artifact_ref', 'produced_by'):
                val = r.get(key)
                if val not in (None, ''):
                    attributes[owner.prop(key)] = val
        elif r['kind'] in WORLD_KINDS:
            attributes[owner.prop('lens')] = r.get('lens') or 'world'
            if r.get('holder') not in (None, ''):
                attributes[owner.prop('holder')] = r['holder']
            if 'ended' in r:
                attributes[owner.prop('ended')] = bool(r['ended'])
            if ended_evidence:
                attributes[owner.prop('ended_evidence')] = json.dumps(ended_evidence, ensure_ascii=False)
        elif r['kind'] in PROJECT_KINDS and (r.get('lens') == 'project' or artifact.get('shared') is None):
            attributes[owner.prop('lens')] = r.get('lens') or 'project'
            for key in ('who', 'who_type', 'role', 'other_project', 'link_kind'):
                val = r.get(key)
                if val not in (None, ''):
                    attributes[owner.prop(key)] = val
            for key in ('start_turn', 'end_turn'):
                val = r.get(key)
                if type(val) is int:
                    attributes[owner.prop(key)] = val
            if r.get('ended'):
                attributes[owner.prop('ended')] = True
            if r.get('reading'):
                attributes[owner.prop('reading')] = True
        elif r['kind'] in PHILOSOPHY_KINDS and (r.get('lens') == 'philosophy' or artifact.get('shared') is None):
            attributes[owner.prop('lens')] = r.get('lens') or 'philosophy'
            if r.get('engages') not in (None, ''):
                attributes[owner.prop('engages')] = r['engages']
            if 'open' in r:
                attributes[owner.prop('open')] = bool(r['open'])
        elif r['kind'] in STATE_KINDS:
            attributes[owner.prop('lens')] = r.get('lens') or 'state'
            for key in ('state_kind', 'related_entity'):
                val = r.get(key)
                if val not in (None, ''):
                    if scrubbed and key == 'related_entity' and '[REDACTED' in str(val).upper():
                        continue
                    attributes[owner.prop(key)] = val
        elif r['kind'] == 'RESONANCE' and r.get('lens') == 'resonance':
            attributes[owner.prop('lens')] = 'resonance'
            if r.get('valence') not in (None, ''):
                attributes['valence'] = r['valence']
        if artifact.get('shared') is not None:  # the shared read's lenses were merged into this artifact (switch on)
            shared_attributes(attributes, r, actor_name, authored_by, evidence, adoption, decided_at)
        edges.append(dict(uuid=ident(group, 'record', ids[r['key']]), name=r['kind'], fact=r['statement'],
                          source=decider, target=subject, episodes=episode_uuids, valid_at=valid_at,
                          **({'invalid_at': invalid_at} if invalid_at is not None else {}),
                          attributes=attributes))
        # An add naming a project other than the record's subject is projected as a thin facet edge to that Project:
        # the Project stays addressable and the facet queryable, without a second claim (shared read, section 2).
        adds = r.get('adds') or []
        if adds:
            try:
                shared_read = owner.load_optional_extension('shared_read')
            except ImportError as exc:
                raise ProjectionRefused('shared_read module is required to project shared-read facets') from exc
            for i, add in enumerate(adds):
                kind = shared_read.FACET_KIND.get(add.get('facet', ''))
                if not kind or not add.get('project'):
                    continue
                project_node = entity(add['project'], 'Project', True)
                if project_node == subject:
                    continue
                facet_id = f"{ids[r['key']]}:facet:{i}"
                edges.append(dict(
                    uuid=ident(group, 'facet', facet_id), name=kind, fact=add.get('statement') or r['statement'],
                    source=decider, target=project_node, episodes=episode_uuids, valid_at=decided_at or max(times),
                    attributes=owner.schema_dict(
                        wary_record_id=facet_id, wary_source_ref=ref, wary_contract=FACET_CONTRACT, wary_revision=revision,
                        wary_committed=False, wary_current=False, wary_adds_to=assigned['ids'][r['key']],
                        wary_adds_to_record=ids[r['key']], wary_facet=add['facet'], wary_project=add['project'],
                        wary_lens=add.get('lens', ''), wary_quote=add.get('quote', ''), wary_extractor=add.get('model', ''),
                        wary_extraction_run=add.get('run', ''), wary_actor=actor_name, wary_actor_role=r['actor_role'],
                        wary_evidence=json.dumps(evidence, ensure_ascii=False), wary_review='code-checked, not reviewed',
                        **{owner.schema_text(f'wary_{k}'): add[k] for k in ('who', 'who_type', 'role', 'ended', 'other_project', 'link_kind')
                           if add.get(k) not in (None, '')})))
    return dict(ref=ref, revision=revision, episodes=list(episodes.values()), entities=list(entities.values()),
                edges=edges, mentions=list(mentions.values()), identity=assigned, shared=artifact.get('shared') is not None,
                entity_references=bound_references,
                entity_manifests=artifact.get('entity_manifests', {}),
                entity_bindings=artifact.get('entity_bindings'),
                assigned=[dict(key=r['key'], logical=assigned['ids'][r['key']], how=assigned['how'][r['key']],
                               lineage=assigned['lineage'].get(r['key']),
                               **{k: v for k, v in identity.facts(artifact, messages)[r['key']].items()})
                          for r in artifact['records']])


def shared_attributes(attributes: dict, r: dict, actor_name: str, authored_by, evidence, adoption, decided_at) -> None:
    """A record of a legacy shared-read artifact: computes content_revision natively (or via optional
    shared_read if present) and preserves lens readings/renames for historical artifact compatibility."""
    content = dict(r, actor_name=actor_name, authored_by=authored_by, evidence=evidence, adoption=adoption,
                   **(dict(decided_by=owner.owner_slug(), decided_at=decided_at.isoformat()) if r['kind'] == 'DECISION' else {}))
    try:
        shared_read = owner.load_optional_extension('shared_read')
    except ImportError:
        shared_read = None
    if shared_read is not None:
        attributes[owner.prop('content_revision')] = shared_read.content_revision(content, CONTRACT)
    else:
        canonical_payload = json.dumps(dict(contract=CONTRACT, **{k: v for k, v in content.items() if v not in (None, '', [], {})}),
                                       sort_keys=True, separators=(',', ':'), ensure_ascii=False, default=str)
        attributes[owner.prop('content_revision')] = digest(canonical_payload)
    if r.get('adds'):
        attributes[owner.prop('adds')] = json.dumps(r['adds'], ensure_ascii=False)
    if r.get('renamed'):
        attributes[owner.prop('renamed')] = json.dumps(r['renamed'], ensure_ascii=False)
    if r.get('lens'):
        attributes[owner.prop('lens')] = r['lens']
        lens_spec = shared_read.LENSES.get(r['lens']) if shared_read is not None else None
        if lens_spec:
            for k in lens_spec['fields']:
                value = r.get(k)
                if value in (None, ''):
                    continue
                attributes[owner.schema_text(f'wary_{k}')] = json.dumps(value, ensure_ascii=False) if isinstance(value, dict) else value


class NoInference:
    """Stands in for the LLM client during projection: any extraction or dedup call is a defect."""

    def __getattr__(self, name):
        raise ProjectionRefused(f'LLM client used during projection ({name})')


ANNOTATIONS = ('project_names',)
# These belong to downstream writers, not to an extraction revision. Existing edges retain their own values during
# replay (including historical edges); new edges still inherit/verify the current logical claim's annotations.
DERIVED_ATTRIBUTES = (owner.prop('committed'), owner.prop('current'), *ANNOTATIONS)


async def inherit_annotations(driver, group: str, p: dict) -> None:
    """Downstream annotations follow the same logical claim across a new projection revision.

    Read before saving/verifying the new edges, so both first publication and replay
    expect the preserved attributes. New claims receive no inferred annotation here.
    """
    # A shared-read facet edge (wary-facet) is not a claim and has no logical id of its own; every other edge has one.
    claims = [e for e in p['edges'] if owner.prop('logical_id') in e['attributes']]
    rows, _, _ = await driver.execute_query(
        owner.schema_text('MATCH ()-[e:RELATES_TO {group_id: $group, wary_source_ref: $ref}]->() '
        'WHERE e.wary_current = true AND e.wary_committed = true AND e.wary_logical_id IN $logical '
        'RETURN e.wary_logical_id AS logical, e.fact AS fact, properties(e) AS annotations'),
        group=group, ref=p['ref'], logical=[e['attributes'][owner.prop('logical_id')] for e in claims])
    inherited, embeddings = {}, {}
    for row in rows:
        values = {k: row['annotations'][k] for k in ANNOTATIONS if row['annotations'].get(k) is not None}
        if row['logical'] in inherited and inherited[row['logical']] != values:
            raise ProjectionRefused('current logical claim has conflicting downstream annotations')
        inherited[row['logical']] = values
        vector = row['annotations'].get('fact_embedding')
        if vector:
            embeddings[row['logical']] = (row.get('fact'), vector)
    for edge in claims:
        edge['attributes'].update(inherited.get(edge['attributes'][owner.prop('logical_id')], {}))
        previous = embeddings.get(edge['attributes'][owner.prop('logical_id')])
        # initialize_local has already checked this database's embedding identity/dimensions. Identical text
        # under the same logical id reuses its existing vector; a changed fact still goes to the embedder.
        if previous and previous[0] == edge['fact']:
            edge['fact_embedding'] = previous[1]


SIDE_STAGE_SOURCE_KIND = 'conversation (written by a side stage)'


async def upgrade_side_stage_episodes(driver, group: str, episodes: list[dict], present: set[str]) -> int:
    """Upgrade content-identical placeholder episodes written by side_episode.py to authoritative full metadata.

    Only updates an existing episode when its stored wary_source_kind equals SIDE_STAGE_SOURCE_KIND and its
    content, wary_source_ref, and wary_body_sha256 match the planned authoritative episode byte-for-byte.
    Any genuine content or metadata mismatch stays untouched so verify() still refuses it.
    """
    existing_parts = [part for part in episodes if part['uuid'] in present]
    if not existing_parts:
        return 0
    rows, _, _ = await driver.execute_query(
        owner.schema_text(
            'MATCH (e:Episodic {group_id: $group}) WHERE e.uuid IN $uuids '
            'AND e.wary_source_kind = $side_kind '
            'RETURN e.uuid AS uuid, e.content AS content, e.wary_source_ref AS source_ref, '
            'e.wary_body_sha256 AS body_sha256'
        ),
        group=group,
        uuids=[part['uuid'] for part in existing_parts],
        side_kind=SIDE_STAGE_SOURCE_KIND,
    )
    by_uuid = {r['uuid']: r for r in rows}
    upgraded = 0
    for part in existing_parts:
        row = by_uuid.get(part['uuid'])
        if not row:
            continue
        meta = part['metadata']
        if (row.get('content') != part['body']
                or row.get('source_ref') != meta.get(owner.prop('source_ref'))
                or row.get('body_sha256') != meta.get(owner.prop('body_sha256'))):
            continue
        await driver.execute_query(
            owner.schema_text(
                'MATCH (e:Episodic {group_id: $group, uuid: $uuid}) '
                'WHERE e.wary_source_kind = $side_kind AND e.content = $body '
                'SET e.source_description = $description, e += $metadata'
            ),
            group=group,
            uuid=part['uuid'],
            side_kind=SIDE_STAGE_SOURCE_KIND,
            body=part['body'],
            description=part['description'],
            metadata=meta,
        )
        upgraded += 1
    return upgraded


def _same_native_time(actual, expected):
    """Compare source instants without truncating Neo4j's sub-microsecond precision."""
    if (getattr(actual, 'nanosecond', 0) % 1000 != getattr(expected, 'nanosecond', 0) % 1000):
        return False
    actual = actual.to_native() if hasattr(actual, 'to_native') else actual
    expected = expected.to_native() if hasattr(expected, 'to_native') else expected
    return (isinstance(actual, datetime) and isinstance(expected, datetime)
            and actual.utcoffset() is not None and expected.utcoffset() is not None and actual == expected)


def _codex_metadata_row(row, part, source_type):
    """Exact old-source comparison; native metadata alone may be absent."""
    native_key = owner.prop('native_metadata')
    expected_source = getattr(source_type, 'value', source_type)
    if (not row or row.get('eligible') is not True or row.get('uuid') != part['uuid']
            or row.get('content') != part['body'] or row.get('name') != part['name']
            or not _same_native_time(row.get('valid_at'), part['at']) or row.get('source') != expected_source
            or row.get('source_description') != part['description']
            or any(row['props'].get(k) != v for k, v in part['metadata'].items() if k != native_key)
            or row['props'].get(native_key) not in (None, part['metadata'][native_key])):
        raise ProjectionRefused('codex native metadata: stored source differs from exact replay')
    return row['props'].get(native_key) is None


def _codex_metadata_query(*, lock=False):
    from wary.recall.node_reads import published_episode
    # A dependent self-assignment acquires the node write lock before the fresh
    # read. It changes no value, including when the property is absent.
    acquire = 'SET e.wary_native_metadata = e.wary_native_metadata ' if lock else ''
    return owner.schema_text('/* codex-native-metadata */ MATCH (e:Episodic {group_id:$group}) '
        'WHERE e.uuid IN $uuids ' + acquire +
        'RETURN e.uuid AS uuid, e.name AS name, e.content AS content, e.valid_at AS valid_at, '
        'e.source AS source, e.source_description AS source_description, properties(e) AS props, '
        + published_episode('e') + ' AS eligible')


async def preflight_codex_native_metadata(driver, group, item, artifact, blocks, p, present, previous, source_type):
    """Read-only preflight for a committed, source-identical Codex records replay.

    Never repairs a new source, flagged note, changed native field or other adapter.
    All static conflicts are discovered before any normal projection effects.
    """
    if item.get('kind') != 'Codex session':
        return []
    native_key = owner.prop('native_metadata')
    parts = [part for part in p['episodes'] if part['uuid'] in present and native_key in part['metadata']]
    if not parts:
        return []
    rows, _, _ = await driver.execute_query(_codex_metadata_query(), group=group,
                                            uuids=[part['uuid'] for part in parts])
    if len(rows) != len(parts) or len({row['uuid'] for row in rows}) != len(parts):
        raise ProjectionRefused('codex native metadata: source episodes not unique')
    by_uuid = {row['uuid']: row for row in rows}
    source_pin = artifact.get('source_pin') or {}
    exact_replay = bool(previous and previous.get('status') == 'committed'
        and previous.get('revision') == p['revision'] and previous.get('ref') == item['ref']
        and previous.get('source_sha256') == source_pin.get('source_sha256') == item.get('source_sha256')
        and previous.get('dialogue_sha256') == source_pin.get('dialogue_sha256'))
    if (not exact_replay and
            all(by_uuid[part['uuid']]['props'].get(native_key) == part['metadata'][native_key] for part in parts)):
        return []  # ordinary interrupted/new projection recovery has no augmentation to perform
    by_id = {b.get('id'): b for b in blocks}
    for part in parts:
        try:
            native = json.loads(part['metadata'][native_key])
            nid = native['id']
            block = by_id[nid]
            if (not isinstance(nid, str) or not nid.strip() or part['messages'] != [nid]
                    or part['at'] is None or block.get('at') != part['at']
                    or block.get('role') != part['metadata'].get(owner.prop('actor_role'))
                    or block.get('speaker') != part['metadata'].get(owner.prop('actor'))
                    or part['metadata'].get(owner.prop('message_ids')) != [digest(nid)]
                    or part['metadata'].get(owner.prop('body_sha256')) != digest(part['body'])
                    or part['metadata'].get(owner.prop('source_kind')) != 'Codex session'
                    or part['metadata'].get(owner.prop('screen_status')) != 'screen_passed'):
                raise ValueError
        except (KeyError, ValueError, TypeError):
            raise ProjectionRefused('codex native metadata: missing genuine native source pins') from None
    missing = [part for part in parts if _codex_metadata_row(by_uuid.get(part['uuid']), part, source_type)]
    if missing or exact_replay:
        pin = verify_source_pin(item, artifact, blocks)
        if not exact_replay:
            raise ProjectionRefused('codex native metadata: exact committed source replay required')
    return parts if missing else []


async def fill_codex_native_metadata(driver, group, parts, source_type):
    """Atomically fill absent native metadata after locking and rechecking every row.

    A later projection failure may leave this exact augmentation committed. Replay
    recognizes identical JSON and is safe; it never treats this fill as full success.
    """
    if not parts:
        return 0
    async with driver.transaction() as tx:
        locked = {}
        for part in sorted(parts, key=lambda part: part['uuid']):
            rows = await (await tx.run(_codex_metadata_query(lock=True), group=group,
                                      uuids=[part['uuid']])).data()
            if len(rows) != 1:
                raise ProjectionRefused('codex native metadata: source episode disappeared or duplicated')
            locked[part['uuid']] = rows[0]
        missing = [part for part in parts if _codex_metadata_row(locked[part['uuid']], part, source_type)]
        for part in missing:
            rows = await (await tx.run(owner.schema_text(
                '/* codex-native-metadata-fill */ MATCH (e:Episodic {group_id:$group,uuid:$uuid}) '
                'WHERE e.wary_native_metadata IS NULL '
                'SET e.wary_native_metadata=$native RETURN e.wary_native_metadata AS native'),
                group=group, uuid=part['uuid'], native=part['metadata'][owner.prop('native_metadata')])).data()
            if len(rows) != 1 or rows[0]['native'] != part['metadata'][owner.prop('native_metadata')]:
                raise ProjectionRefused('codex native metadata: exact fill failed')
    return len(missing)


async def existing(driver, group, labels_uuids):
    rows, _, _ = await driver.execute_query(
        'MATCH (n:Episodic {group_id: $group}) WHERE n.uuid IN $uuids RETURN n.uuid AS uuid '
        'UNION MATCH (n:Entity {group_id: $group}) WHERE n.uuid IN $uuids RETURN n.uuid AS uuid '
        'UNION MATCH ()-[e:RELATES_TO {group_id: $group}]->() WHERE e.uuid IN $uuids RETURN e.uuid AS uuid '
        'UNION MATCH ()-[e:MENTIONS {group_id: $group}]->() WHERE e.uuid IN $uuids RETURN e.uuid AS uuid',
        group=group, uuids=labels_uuids)
    return {row['uuid'] for row in rows}


async def project(service, group: str, item: dict, artifact: dict, parts: list[dict], blocks: list[dict],
                  episode_metadata, persist_episode_metadata, source_type, source_hash: str, *,
                  expected_pairs: dict | None = None, raw_blocks: list[dict] | None = None) -> dict:
    """Write one accepted artifact. Returns counts; raises ProjectionRefused on any mismatch."""
    from graphiti_core.nodes import EpisodicNode
    from wary.graph import graph_write, projection_target
    from wary.extract import entity_binding

    checkpoint = record_path(group)
    # A sanitized note has no transcript-derived records or source blocks. It is produced
    # from the current screen result; the artifact contributes no content to that write.
    pin = None
    if blocks or artifact['records'] or not parts or not all(p['metadata'].get(owner.prop('screen_status')) == 'sanitized_note' for p in parts):
        pin = verify_source_pin(item, artifact, blocks)
    registry_before = identity.rows(item['ref'])
    p = (plan(group, item, artifact, parts, blocks, registry_before)
         if expected_pairs is None else
         plan(group, item, artifact, parts, blocks, registry_before, expected_pairs=expected_pairs))
    previous = last_entry(group, p['ref'], p['revision'])
    if previous and previous['source_hash'] != source_hash:
        raise ProjectionRefused('source changed since this artifact was planned')
    projection_target.check(checkpoint.parent, owner.neo4j_settings(), write=True)
    client = service.client
    driver, embedder = client.driver, client.embedder
    await verify_increment_prefix(driver, group, pin, parts, blocks,
                                  replay=bool(previous and previous['status'] in ('planned', 'committed')),
                                  raw_blocks=raw_blocks)
    await inherit_annotations(driver, group, p)
    llm, client.llm_client = client.llm_client, NoInference()
    counts = dict(episodes=0, entities=0, edges=0, mentions=0, embeddings=0)
    now = datetime.now(timezone.utc)
    try:
        try:
            by_manifest = {}
            for reference in p.get('entity_references') or []:
                by_manifest.setdefault(reference['manifest_digest'], []).append(reference)
            for references in by_manifest.values():
                manifest = entity_binding.get_manifest(references[0], p)
                await entity_binding.check_targets(driver, group, manifest, references)
        except entity_binding.BindingRefused as exc:
            raise ProjectionRefused(f'entity binding preflight: {exc}') from exc
        resolution_entities = p['entities']
        remap, near = await resolve_shared(driver, group, resolution_entities, embedder, persist=False)
        apply_remap(group, p, remap)
        everything = ([e['uuid'] for e in p['episodes']] + [e['uuid'] for e in p['entities']]
                      + [e['uuid'] for e in p['edges']] + [m['uuid'] for m in p['mentions']])
        present = await existing(driver, group, everything)
        p['_preserved_edge_ids'] = {e['uuid'] for e in p['edges'] if e['uuid'] in present}
        # Shared identities (owner, orgs, people) legitimately exist from another source's projection. Episodes, entities and
        # mentions are keyed by source, not revision, so a committed earlier revision of this source owns them too.
        shared = {e['uuid'] for e in p['entities'] if e['scope'] == 'shared'}
        if committed_revision(group, p['ref'], other_than=p['revision']):
            shared |= ({e['uuid'] for e in p['episodes']} | {e['uuid'] for e in p['entities']}
                       | {m['uuid'] for m in p['mentions']})
        if present - shared and not previous:
            raise ProjectionRefused('objects for this artifact exist with no record entry')
        # A changed entity key can leave a same-revision stored record pointing at its old subject. Refuse before
        # creating the newly planned subjects, episodes or mentions; the old endpoint needs an explicit repair.
        try:
            await graph_write.preflight_edges(driver, group, p['edges'], DERIVED_ATTRIBUTES)
            await graph_write.preflight_nodes(driver, group, [dict(uuid=e['uuid'], name=e['name'], label=e['label'],
                contract=CONTRACT, scope=e['scope'], ref=p['ref'], extra=dict(**e.get('extra', {}),
                **({owner.prop('members'): e['members']} if e.get('members') else {}),
                **({owner.prop('roles'): e['roles']} if e.get('roles') else {}))) for e in p['entities']])
        except graph_write.AttributeRefused as exc:
            raise ProjectionRefused(f'projection preflight: {exc}') from exc
        metadata_parts = await preflight_codex_native_metadata(
            driver, group, item, artifact, blocks, p, present, previous, source_type)
        metadata_filled = await fill_codex_native_metadata(driver, group, metadata_parts, source_type)
        if metadata_filled:
            counts['metadata_filled'] = metadata_filled
        await persist_shared_names(driver, group, resolution_entities, remap, embedder)
        # The export's changing fields (updated_at) live here, per projection, not on each episode.
        state = dict(conversation_state=conversation_state(item)) if conversation_state(item) else {}
        state.update(source_sha256=item.get('source_sha256'), dialogue_sha256=prepare.dialogue_sha256(blocks))
        log(group, status='planned', ref=p['ref'], revision=p['revision'], source_hash=source_hash,
            contract=CONTRACT, ids=dict(episodes=len(p['episodes']), entities=len(p['entities']),
                                        edges=len(p['edges']), mentions=len(p['mentions'])),
            entity_matches=near, **state)
        await upgrade_side_stage_episodes(driver, group, p['episodes'], present)
        for part in p['episodes']:
            if part['uuid'] in present:
                continue
            await EpisodicNode(uuid=part['uuid'], name=part['name'], group_id=group, labels=[], created_at=now,
                               source=source_type, source_description=part['description'], content=part['body'],
                               valid_at=part['at'], entity_edges=[]).save(driver)
            await persist_episode_metadata(service, part['uuid'], part['body'], part['metadata'])
            counts['episodes'] += 1
        for e in p['entities']:
            made = await graph_write.node(driver, embedder, group, uuid=e['uuid'], name=e['name'], label=e['label'],
                contract=CONTRACT, scope=e['scope'], ref=p['ref'], resolve=False, now=now,
                extra=dict(**e.get('extra', {}), **({owner.prop('members'): e['members']} if e.get('members') else {}),
                           **({owner.prop('roles'): e['roles']} if e.get('roles') else {})))
            counts['embeddings'] += int(made['created'])
            counts['entities'] += int(made['created'])
        await link_variants(driver, group, p['entities'])  # VARIANT_OF, not RELATES_TO
        for e in p['edges']:
            made = await graph_write.edge(driver, embedder, group, uuid=e['uuid'], source=e['source'],
                target=e['target'], name=e['name'], fact=e['fact'], episodes=e['episodes'], now=now,
                valid_at=e['valid_at'], reference_time=e['valid_at'], invalid_at=e.get('invalid_at'),
                attributes=e['attributes'], fact_embedding=e.get('fact_embedding'),
                ignored_attributes=DERIVED_ATTRIBUTES)
            counts['embeddings'] += int(made and not e.get('fact_embedding'))
            counts['edges'] += int(made)
        pending_mentions = [m for m in p['mentions'] if m['uuid'] not in present]
        if pending_mentions:
            # A previously committed episode can acquire new mentions during a revision.
            # Insert the publication flag in the creation transaction, before readers can see the link.
            await driver.execute_query(
                owner.schema_text('UNWIND $mentions AS m MATCH (ep:Episodic {group_id:$group,uuid:m.episode}), '
                '(n:Entity {group_id:$group,uuid:m.entity}) MERGE (ep)-[r:MENTIONS {uuid:m.uuid}]->(n) '
                'ON CREATE SET r.group_id=$group, r.created_at=$now, r.wary_committed=false'),
                mentions=pending_mentions, group=group, now=now)
            counts['mentions'] = len(pending_mentions)
        await verify(driver, group, p)
        await commit(driver, group, p)
        await close_ended_world_edges(driver, group, p)
        completion = dict(assignment=dict(type='assigned', revision=p['revision'], records=p['assigned'],
            flagged=p['identity']['flagged'], merged=p['identity']['merged'], standing=p['identity']['standing']),
            registry_before_sha256=digest(json.dumps(registry_before, sort_keys=True)),
            renames=[dict(type='lens_rename', revision=p['revision'], key=a['key'], logical=a['logical'],
                          to_kind=a['kind'], **a.get('renamed', {}))
                     for a in p['assigned'] if a['how'] == 'lens_rename'])
        committed = dict(status='committed', ref=p['ref'], revision=p['revision'], source_hash=source_hash,
            contract=CONTRACT, written=counts, identity_completion=completion,
            identity_completion_sha256=digest(json.dumps(completion, sort_keys=True)), **state)
        log(group, **committed)
        complete_identity(committed)
    except Exception as exc:
        if counts.get('metadata_filled'):
            raise ProjectionRefused(
                f"projection failed after exact native metadata fill ({counts['metadata_filled']} episodes); "
                f'identical replay is safe, projection is not complete: {exc}') from exc
        raise
    finally:
        client.llm_client = llm
    return dict(revision=p['revision'], **counts)


def stable_conversation(native: dict) -> dict:
    """A conversation's export record without MUTABLE_CONVERSATION_FIELDS: what every episode of it may carry."""
    return {k: v for k, v in native.items() if k not in MUTABLE_CONVERSATION_FIELDS}


def conversation_state(item: dict) -> dict:
    """The export's MUTABLE_CONVERSATION_FIELDS for this source (empty for sources with no native_conversation)."""
    native = item.get('native_conversation') or {}
    return {k: native[k] for k in MUTABLE_CONVERSATION_FIELDS if k in native}


def _without_mutable(native_json: str) -> str | None:
    """wary_native_metadata re-serialized with MUTABLE_CONVERSATION_FIELDS removed from native_conversation, and nothing
    else touched; None when it is not a JSON object."""
    try:
        native = json.loads(native_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(native, dict):
        return None
    if isinstance(native.get('native_conversation'), dict):
        native['native_conversation'] = stable_conversation(native['native_conversation'])
    return json.dumps(native, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def _native_metadata_matches(stored: str, planned: str) -> bool:
    """Compare wary_native_metadata strictly, except for two narrow legacy allowances:
    1. MUTABLE_CONVERSATION_FIELDS stored on old episodes inside native_conversation.
    2. An additive `native_model` key on the planned side that was absent on the stored episode
       (never a changed or removed `native_model`, and never any other differing key).
    """
    old_s = _without_mutable(stored)
    new_s = _without_mutable(planned)
    if old_s is None or new_s is None:
        return False
    if old_s == new_s:
        return True
    try:
        old = json.loads(old_s)
        new = json.loads(new_s)
    except (TypeError, ValueError):
        return False
    if isinstance(old, dict) and isinstance(new, dict) and 'native_model' not in old and 'native_model' in new:
        trimmed = {k: v for k, v in new.items() if k != 'native_model'}
        return old == trimmed
    return False


def episode_as_planned(row: dict | None, part: dict) -> bool:
    """A stored episode matches its plan: content and every planned metadata value exactly. The allowances for
    wary_native_metadata are MUTABLE_CONVERSATION_FIELDS removed from native_conversation, and an additive
    `native_model` absent from an older stored episode (native ids, times, url and the rest still checked)."""
    if (not row or row['content'] != part['body']
            or not _same_native_time(row.get('valid_at'), part.get('at'))):
        return False
    for key, value in part['metadata'].items():
        stored = row['props'].get(key)
        if stored == value:
            continue
        if key != owner.prop('native_metadata') or not isinstance(stored, str) or not isinstance(value, str):
            return False
        if not _native_metadata_matches(stored, value):
            return False
    return True


async def verify(driver, group, p):
    """Fresh read of every planned object: content, endpoints, attributes and episode metadata."""
    rows, _, _ = await driver.execute_query(
        'MATCH (e:Episodic {group_id: $group}) WHERE e.uuid IN $uuids RETURN e.uuid AS uuid, e.content AS content, '
        'e.valid_at AS valid_at, properties(e) AS props', group=group, uuids=[e['uuid'] for e in p['episodes']])
    got = {r['uuid']: r for r in rows}
    for part in p['episodes']:
        if not episode_as_planned(got.get(part['uuid']), part):
            raise ProjectionRefused(f"episode not as planned: {part['name']}")
    rows, _, _ = await driver.execute_query(
        owner.schema_text('MATCH (n:Entity {group_id: $group}) WHERE n.uuid IN $uuids RETURN n.uuid AS uuid, n.name AS name, '
        'n.wary_aliases AS aliases, labels(n) AS labels, size(n.name_embedding) AS dims'),
        group=group, uuids=[e['uuid'] for e in p['entities']])
    got = {r['uuid']: r for r in rows}
    for e in p['entities']:
        row = got.get(e['uuid'])
        # Identity is name_key (plan's entity key), so the node may carry another spelling of the same name. A shared
        # node renamed to its fullest spelling keeps the others as wary_aliases (resolve_shared): "Morgan", keyed and
        # created first, became "Morgan Lee" with "Morgan" as an alias, and a later plan of "Morgan" was refused until
        # all spellings resolved cleanly. Any of its names is the planned one.
        names = [row['name'], *(row.get('aliases') or [])] if row else []
        if row and e['label'] == 'Artifact' and e['scope'] == p['ref']:
            # Pre-scoping generic Artifact nodes kept the unscoped display name ("Config") under the
            # same source-scoped entity UUID; accept it when its scoped form matches the planned name.
            names.extend(scoped_artifact_name(p['ref'], x) for x in list(names))
        if (not row or name_key(e['label'], e['name']) not in {name_key(e['label'], x) for x in names}
                or e['label'] not in row['labels'] or not row['dims']):
            raise ProjectionRefused(f"entity not as planned: {e['name']}")
    rows, _, _ = await driver.execute_query(
        'MATCH (s)-[e:RELATES_TO {group_id: $group}]->(t) WHERE e.uuid IN $uuids RETURN e.uuid AS uuid, '
        's.uuid AS source, t.uuid AS target, e.name AS name, e.fact AS fact, e.episodes AS episodes, '
        'e.invalid_at AS invalid_at, size(e.fact_embedding) AS dims, properties(e) AS props',
        group=group, uuids=[e['uuid'] for e in p['edges']])
    seen = {}
    for r in rows:
        if r['uuid'] in seen:
            raise ProjectionRefused(f"duplicate record edge {r['uuid']}")
        seen[r['uuid']] = r

    def _same_time(actual, expected) -> bool:
        if expected is None:
            return True
        if actual is None:
            return False
        a = actual.to_native() if hasattr(actual, 'to_native') else actual
        b = expected.to_native() if hasattr(expected, 'to_native') else expected
        return a == b

    for e in p['edges']:
        row = seen.get(e['uuid'])
        ignored = DERIVED_ATTRIBUTES if e['uuid'] in p.get('_preserved_edge_ids', ()) else (owner.prop('committed'), owner.prop('current'))
        expected = {k: v for k, v in e['attributes'].items() if k not in ignored}
        if (not row or row['source'] != e['source'] or row['target'] != e['target'] or row['name'] != e['name']
                or row['fact'] != e['fact'] or list(row['episodes']) != e['episodes'] or not row['dims']
                or not _same_time(row.get('invalid_at'), e.get('invalid_at'))
                or any(row['props'].get(k) != v for k, v in expected.items())):
            raise ProjectionRefused(f"record not as planned: {e['attributes'][owner.prop('record_id')]}")
    rows, _, _ = await driver.execute_query(
        'MATCH (:Episodic)-[m:MENTIONS {group_id: $group}]->(:Entity) WHERE m.uuid IN $uuids RETURN count(m) AS n',
        group=group, uuids=[m['uuid'] for m in p['mentions']])
    if rows[0]['n'] != len(p['mentions']):
        raise ProjectionRefused('mentions not as planned')


async def commit(driver, group, p):
    """This revision becomes committed and current; earlier revisions of the source stay as history.

    What was applied to a claim (relations, and the invalidation a 'replaces' sets) follows its logical id from the
    revision that was current to the new one, so a re-projection doesn't strand it on a non-current edge. A merged
    claim's state follows it to the id that carries it (2026-10-23): its relations move over with their endpoints
    renamed, on both sides, and a link that would join the claim to itself is dropped. Merging an invalidated claim
    with a standing one is refused, never settled by whichever edge is read first. An identity supersedes retires
    nothing here: both claims stand and the new edge carries the lineage until a reviewed replaces is applied
    (identity.supersession_proposals, projector.py --relations).

    Every write is one statement, so one transaction: the links and the change of current revision become visible
    together, and a replay recomputes the same writes, which are idempotent.
    """
    merged = {old: new for old, new in p['identity']['merged'].items() if new}
    rows, _, _ = await driver.execute_query(
        owner.schema_text('MATCH ()-[e:RELATES_TO {group_id: $group, wary_source_ref: $ref}]->() '
        "WHERE e.wary_logical_id IS NOT NULL AND coalesce(e.wary_contract, '') STARTS WITH 'wary-record' "
        'AND (e.wary_revision = $revision OR e.wary_current = true) '
        'RETURN e.uuid AS uuid, e.wary_revision AS revision, e.wary_logical_id AS logical, e.wary_record_id AS record, '
        'e.fact AS fact, e.valid_at AS valid_at, e.invalid_at AS invalid_at, e.expired_at AS expired_at, '
        'e.wary_relations AS relations'),
        group=group, ref=p['ref'], revision=p['revision'])
    new ={r['logical']: r for r in rows if r['revision'] == p['revision']}
    old = [r for r in rows if r['revision'] != p['revision']]
    # Counterparts elsewhere in the group that name a merged claim keep their link, renamed.
    others = []
    if merged:
        others, _, _ = await driver.execute_query(
            owner.schema_text('MATCH ()-[e:RELATES_TO {group_id: $group}]->() WHERE e.wary_current = true AND e.wary_relations IS NOT NULL '
            'AND e.wary_revision <> $revision AND any(m IN $merged WHERE e.wary_relations CONTAINS m) '
            'RETURN e.uuid AS uuid, e.wary_logical_id AS logical, e.wary_relations AS relations, '
            'e.invalid_at AS invalid_at, e.expired_at AS expired_at'),
            group=group, revision=p['revision'], merged=list(merged))

    def iso(value):
        return None if value is None else (value.iso_format() if hasattr(value, 'iso_format') else str(value))

    def rename(links, owner):
        out, seen = [], set()
        for x in links:
            x = dict(x)
            if x.get('logical') in merged:
                x['logical'] = merged[x['logical']]
                if x['logical'] in new:
                    x['record'], x['statement'] = new[x['logical']]['record'], new[x['logical']]['fact']
            if x.get('logical') == owner or (x.get('logical'), x['how']) in seen:
                continue
            seen.add((x.get('logical'), x['how']))
            out.append(x)
        return out

    updates = {}
    for logical, n in new.items():
        before = [o for o in old if merged.get(o['logical'], o['logical']) == logical]
        states = {(iso(o['invalid_at']), iso(o['expired_at'])) for o in before}
        if len({state[0] for state in states}) > 1:
            raise ProjectionRefused(f"merge would join invalidated and standing claims under {logical}: "
                                    f"{sorted((o['logical'], iso(o['invalid_at']) or '') for o in before)}")
        links = json.loads(n['relations'] or '[]') + [x for o in before for x in json.loads(o['relations'] or '[]')]
        invalid = next(iter(states), (None, None))[0]
        expired = min((state[1] for state in states if state[1]), default=None)
        updates[n['uuid']] = dict(uuid=n['uuid'], links=rename(links, logical),
                                  invalid_at=iso(n['invalid_at']) or invalid, expired_at=iso(n['expired_at']) or expired)
    for o in others:
        updates[o['uuid']] = dict(uuid=o['uuid'], links=rename(json.loads(o['relations']), o['logical']),
                                  invalid_at=iso(o['invalid_at']), expired_at=iso(o['expired_at']))
    keep = set(p['identity']['standing'])
    facets = bool(p.get('shared'))  # a shared-read plan (records.plan): its facet edges retire with its records
    writes = [dict(u, links=json.dumps(u['links'], ensure_ascii=False) if u['links'] else None)
              for u in updates.values()]
    # Publish reverse citations when the verified relationships commit, including on reused episodes.
    # Preserve earlier revisions' references and make replay idempotent.
    citations = {}
    for edge in p.get('edges', []):
        for episode in edge.get('episodes', []):
            citations.setdefault(episode, []).append(edge['uuid'])
    await driver.execute_query(
        owner.schema_text('UNWIND $writes AS u '
        'MATCH ()-[e:RELATES_TO {uuid: u.uuid, group_id: $group}]->() '
        # Each update carries the edge's whole list, so an emptied one (a merge made its last link reflexive) clears.
        'SET e.wary_relations = u.links, '
        'e.invalid_at = CASE WHEN u.invalid_at IS NULL THEN e.invalid_at ELSE datetime(u.invalid_at) END, '
        'e.expired_at = CASE WHEN u.expired_at IS NULL THEN e.expired_at ELSE datetime(u.expired_at) END '
        'WITH count(e) AS written '
        # Only the record contract's edges (wary-record) are this revision's to retire: every side pass's edge from the
        # same source (links, philosophy, world, project...) carries wary_source_ref too and is left alone (2026-11-03,
        # an allowlist, so a new pass cannot be retired by writing wary_source_ref).
        'MATCH ()-[e:RELATES_TO {group_id: $group, wary_source_ref: $ref}]->() '
        "WHERE coalesce(e.wary_contract, '') STARTS WITH 'wary-record' ")
        # The shared read's facet edges (wary-facet) belong to the record revision that projected them and follow it.
        # Only a shared-read plan adds this clause, so every other projection sends the query text unchanged.
        + (owner.schema_text("OR e.wary_contract = 'wary-facet' ") if facets else '')
        # A claim this revision does not carry, merge or supersede stays standing on its earlier edge
        # (identity.assign), a superseded one included until a reviewed replaces retires it; a facet stands with it.
        + (owner.schema_text('SET e.wary_current = (e.wary_revision = $revision OR '
           '(e.wary_current = true AND coalesce(e.wary_logical_id, e.wary_adds_to) IN $keep)), ') if facets else
           owner.schema_text('SET e.wary_current = (e.wary_revision = $revision OR (e.wary_current = true AND e.wary_logical_id IN $keep)), '))
        + owner.schema_text('e.wary_committed = CASE WHEN e.wary_revision = $revision THEN true ELSE e.wary_committed END '
        # The revision's episodes are committed with it (2026-11-03, wary/extract/increment.py): projection saves episodes
        # before this, so one a failed projection left is never read as processed. count(*) keeps one row when the
        # source has no record edges.
        'WITH count(*) AS retired UNWIND $episodes AS u '
        'MATCH (x:Episodic {group_id: $group, uuid: u}) SET x.wary_committed = true, '
        'x.entity_edges = coalesce(x.entity_edges, []) + [id IN coalesce($citations[u], []) '
        'WHERE NOT id IN coalesce(x.entity_edges, [])] '
        'WITH count(x) AS published UNWIND $mentions AS mid '
        'MATCH (:Episodic {group_id:$group})-[m:MENTIONS {uuid:mid,group_id:$group}]->(:Entity {group_id:$group}) '
        'SET m.wary_committed=true'),
        writes=writes, group=group, ref=p['ref'], revision=p['revision'], keep=sorted(keep),
        episodes=[e['uuid'] for e in p.get('episodes', [])], citations=citations,
        mentions=[m['uuid'] for m in p.get('mentions', [])])


async def close_ended_world_edges(driver, group: str, p: dict) -> int:
    """Close earlier open WORLD (OWNS/USES) edges on the same shared entity when a committed record marks it ended.

    Idempotent across replays; closes both clean-room `wary-record` edges and legacy `wary-world` edges strictly
    older than the ended evidence timestamp.
    """
    ended = [
        dict(uuid=e['uuid'], source=e['source'], target=e['target'], kind=e['name'],
             invalid_at=e['invalid_at'].isoformat() if hasattr(e['invalid_at'], 'isoformat') else str(e['invalid_at']))
        for e in p.get('edges', [])
        if e.get('name') in WORLD_KINDS and e.get('invalid_at') is not None
    ]
    if not ended:
        return 0
    rows, _, _ = await driver.execute_query(
        owner.schema_text(
            'UNWIND $ended AS x '
            'MATCH (s:Entity {group_id: $group, uuid: x.source})-[e:RELATES_TO {group_id: $group}]->(t:Entity {group_id: $group, uuid: x.target}) '
            'WHERE e.name = x.kind AND e.uuid <> x.uuid AND e.invalid_at IS NULL '
            "AND (coalesce(e.wary_contract, '') STARTS WITH 'wary-record' OR e.wary_contract = 'wary-world') "
            'AND (e.valid_at IS NULL OR e.valid_at < datetime(x.invalid_at)) '
            'SET e.invalid_at = datetime(x.invalid_at) '
            'RETURN count(e) AS closed'
        ),
        ended=ended, group=group,
    )
    return int(rows[0]['closed']) if rows else 0


# --- read ---------------------------------------------------------------------------------------------------

DROP = ('source_uuid', 'target_uuid')


def claim(edge, history: dict | None = None) -> dict:
    a = {k: v for k, v in edge.attributes.items() if k not in DROP}
    typed = {}
    if a.get('durability') is not None:
        from wary.graph import graph_write
        from wary.extract import memory_model
        if edge.name in memory_model.STANDING:
            typed['durability'] = graph_write.typed_edge_attributes(
                edge.name, {'durability': a['durability']})['durability']
            if a.get(owner.prop('attribute_evidence')) is not None:
                stored = json.loads(a[owner.prop('attribute_evidence')])
                if not isinstance(stored, dict):
                    raise ValueError('stored edge attribute evidence is not an object')
                if 'durability' in stored:
                    spans = graph_write.attribute_evidence({'durability': typed['durability']},
                        {owner.prop('attribute_evidence'): json.dumps({'durability': stored['durability']}, ensure_ascii=False)})
                    typed['attribute_evidence'] = {'durability': spans['durability']}
    evidence = [dict(e, verbatim=e.get('match') == 'exact') for e in json.loads(a.get(owner.prop('evidence')) or '[]')]
    adoption = []
    for entry in json.loads(a.get(owner.prop('adoption')) or '[]'):
        entry = dict(entry, evidence=[dict(e, verbatim=e.get('match') == 'exact') if 'message' in e
                                      else dict(e, verbatim=False, outside_source=True) for e in entry['evidence']])
        adoption.append(entry)
    # Shared read (2026-11-09): the lens readings added to a record, its rename and its content version ride with it.
    # Present only on a shared-read record, so every other claim reads exactly as before.
    shared = {k: v for k, v in (('adds', json.loads(a.get(owner.prop('adds')) or '[]')),
                                ('renamed', json.loads(a.get(owner.prop('renamed')) or 'null')),
                                ('content_revision', a.get(owner.prop('content_revision')))) if v}
    if a.get(owner.prop('contract')) == owner.contract('observation'):
        shared['case_ref'] = a.get(owner.prop('case_ref'))
        shared['case_refs'] = a.get(owner.prop('case_refs')) or ([shared['case_ref']] if shared['case_ref'] else [])
        shared['model_nomination'] = dict(
            authored_by=a.get(owner.prop('model_authored_by')), feedback_state=a.get(owner.prop('model_feedback_state')),
            classifications=json.loads(a.get(owner.prop('model_classifications')) or '[]'),
            observation=a.get(owner.prop('model_observation')), interpretation=a.get(owner.prop('model_interpretation')),
            suggested_handling=a.get(owner.prop('model_suggested_handling')),
            case_study=json.loads(a.get(owner.prop('model_case_study')) or 'null'),
        )
    correction = {}
    for key in ('deliverable_kind', 'artifact_ref', 'produced_by', 'holder',
                'who', 'who_type', 'role', 'other_project', 'link_kind',
                'state_kind', 'related_entity'):
        value = a.get(owner.prop(key))
        if isinstance(value, str):
            value = value.strip()
        if value:
            correction[key] = value
    for key in ('start_turn', 'end_turn'):
        value = a.get(owner.prop(key))
        if type(value) is int:
            correction[key] = value
    if owner.prop('ended') in a and a.get(owner.prop('ended')) is not None:
        correction['ended'] = bool(a.get(owner.prop('ended')))
    if owner.prop('reading') in a and a.get(owner.prop('reading')) is not None:
        correction['reading'] = bool(a.get(owner.prop('reading')))
    decided_by = None
    if edge.name == 'DECISION':
        raw_decider = a.get(owner.prop('decided_by'))
        decided_by = owner.display_name_for_role(raw_decider) if raw_decider else owner.owner_name()
    return dict(record=a.get(owner.prop('record_id')), logical=a.get(owner.prop('logical_id')), contract=a.get(owner.prop('contract')),
                kind=edge.name, statement=edge.fact, project_names=a.get('project_names'), **shared, **correction, **typed,
                decided_by=decided_by, decided_at=a.get(owner.prop('decided_at')),
                actor=a.get(owner.prop('actor')), actor_role=a.get(owner.prop('actor_role')), authored_by=a.get('authored_by'),
                stance=a.get(owner.prop('stance')), valence=a.get('valence'),
                conditions=a.get(owner.prop('conditions')), reason=a.get(owner.prop('reason')), uncertainty=a.get(owner.prop('uncertainty')),
                evidence=evidence, adoption=adoption, changes=json.loads(a.get(owner.prop('changes')) or '[]'),
                valid_at=edge.valid_at.isoformat() if edge.valid_at else None,
                # World facts keep the conversation in wary_world_source; email and PART_OF edges only in their evidence.
                source_ref=a.get(owner.prop('source_ref')) or a.get(owner.prop('world_source'))
                or next((e['source'] for e in evidence if e.get('source')), None),
                relations=json.loads(a.get(owner.prop('relations')) or '[]'),
                identity=a.get(owner.prop('identity')), lineage=json.loads(a.get(owner.prop('lineage')) or 'null'),
                invalid_at=edge.invalid_at.isoformat() if edge.invalid_at else None,
                current=a.get(owner.prop('current')), extraction=dict(model=a.get(owner.prop('extractor')), run=a.get(owner.prop('extraction_run')),
                                                             review=a.get(owner.prop('review')), revision=a.get(owner.prop('revision'))),
                uuid=edge.uuid,
                source_node_uuid=getattr(edge, 'source_node_uuid', None),
                target_node_uuid=getattr(edge, 'target_node_uuid', None),
                **(dict(scrubbed=True, scrub_impact=json.loads(a.get(owner.prop('scrub_impact')) or 'null'))
                   if a.get(owner.prop('scrubbed')) else {}))


RERANK = owner.contract('rerank-passage')
POOL = 30  # RRF candidates handed to the reranker; each channel draws 2 * POOL


class ClaimScoringError(ValueError):
    """Candidates were retrieved, but the configured reranker could not score them."""


def rerank_passage(edge) -> str:
    """Reranker input only, never stored: kind, decider or author, stance and owner's adoption ahead of the
    statement. An unreviewed adoption says so, so ranking text cannot turn it into a confirmed decision."""
    if selection_representation.mode()=='qualified':
        return selection_representation.text(claim(edge))
    a = edge.attributes
    role = a.get(owner.prop('actor_role'))
    adoptions = json.loads(a.get(owner.prop('adoption')) or '[]')
    decider = owner.display_name_for_role(a.get(owner.prop('decided_by')) or owner.owner_role())
    if edge.name == 'DECISION':
        head = f'DECISION by {decider}' + ('' if owner.is_owner_role(role) else f', proposed by {role}')
    elif edge.name == 'DELIVERABLE' and a.get(owner.prop('artifact_ref')):
        head = f"DELIVERABLE [{a[owner.prop('artifact_ref')]}] by {role}"
    elif edge.name == 'STATE_EVENT' and a.get(owner.prop('state_kind')):
        related = a.get(owner.prop('related_entity'))
        tag = f"{a[owner.prop('state_kind')]}; related: {related}" if related else a[owner.prop('state_kind')]
        head = f"STATE_EVENT [{tag}] by {role}"
    else:
        head = f'{edge.name} by {role}'
    head += f", {a.get(owner.prop('stance'))}"
    for entry in adoptions:
        adopter = owner.display_name_for_role(entry.get('by'))
        head += f", {entry['stance']} by {adopter}" + ('' if entry.get('reviewed') else ' (unreviewed)') + (
            ' (later clarification)' if entry.get('origin') == 'later_clarification' else '')
    return f'{head}: {edge.fact}' + supersession.rerank_suffix(a.get(owner.prop('relations')))


def search_strategy(history=False, before=None):
    """Use the configured reader for current and historical claims.

    Canonical eligibility supports history directly; forcing history through
    the legacy all-eligible-ID scan makes otherwise bounded queries unresponsive.
    The explicit legacy setting remains available for comparison and rollback.
    """
    requested = owner.env('CLAIM_SEARCH', 'legacy')
    if requested not in ('legacy', 'canonical'):
        raise ValueError('WARY_CLAIM_SEARCH must be legacy or canonical')
    return requested


async def read_claims(client, group: str, query: str, limit: int = 10, history: bool = False,
                      kind: str | None = None, before: str | None = None, rerank: bool = True,
                      trace: dict | None = None, project: str | None = None,
                      group_assertions: bool = False, exclude_kinds: list[str] | None = None) -> list[dict] | dict:
    """Graphiti hybrid search pinned to the group, reranked by the configured cross-encoder; only committed,
    current records unless history is asked for, and only one kind when kind is given (DECISION: every
    owner decision, including acceptance, rejection or deferral of someone else's proposal).
    before (timezone-aware ISO time) filters by source time. Current-only lookup uses today's
    projected revision flags, including when an earlier source-time cutoff is requested."""
    from graphiti_core.driver.driver import GraphProvider
    if type(group_assertions) is not bool:
        raise ValueError('group_assertions must be a boolean')
    if group_assertions and client.driver.provider != GraphProvider.NEO4J:
        raise ValueError('Assertion grouping requires the Neo4j reader')
    from wary.recall import named_scope, project_scope
    project_scope.request(project)
    trace = trace if trace is not None else {}
    # The vendor legacy lexical limit runs before its eligible-ID filter. Opt-in exclusions
    # need the canonical channels, which apply eligibility before both limits.
    filtered_neo4j = bool(exclude_kinds) and client.driver.provider == GraphProvider.NEO4J
    pool = max(POOL, limit if filtered_neo4j else limit * 3)
    def empty_result():
        if group_assertions:
            from wary.graph.assertion_reader import grouped_leaves
            return grouped_leaves([], [], {}, limit=limit, candidate_window=pool)
        return []
    if project is not None and not project_scope.enabled():
        trace['project_scope'] = project_scope.disabled(project)
        return empty_result()
    strategy = search_strategy(history, before)
    if client.driver.provider != GraphProvider.NEO4J:
        strategy = 'legacy'
    trace.update(strategy=strategy, requested=owner.env('CLAIM_SEARCH', 'legacy'),
                 selection_representation=selection_representation.mode(),
                 temporal_legacy=bool(history and strategy == 'legacy'), before=before)
    scope = None
    named = named_scope.requested(query) if project is None else ''
    if named and client.driver.provider == GraphProvider.NEO4J and project_scope.enabled():
        # Dossier focus can resolve by substring. Only an exact name or accepted alias
        # establishes this question's identity; otherwise use the record's own source.
        resolved, _ = await project_scope.resolve(client.driver, group, named)
        if len(resolved['resolved']) == 1 and not resolved['annotation_collision_names']:
            identity = resolved['resolved'][0]
            if any(alias.casefold() == named.casefold() for alias in [identity['name'], *identity['aliases']]):
                scope = resolved
    if project is not None:
        if client.driver.provider != GraphProvider.NEO4J:
            raise ValueError('Project-scoped search requires the Neo4j reader.')
        scope, trace['project_scope'] = await project_scope.resolve(client.driver, group, project)
        trace['effective_strategy'] = 'project-scoped-exact-1'
        if not scope['ids']:
            trace.update(strategy='project-scoped-exact-1', channels={})
            return empty_result()
    exclusions = dict(exclude_kinds=exclude_kinds) if exclude_kinds else {}
    if strategy == 'canonical' or scope is not None or filtered_neo4j:
        from wary.recall import canonical_search
        edges = await canonical_search.search_edges(client, group, query, pool, SERVED, kind, trace,
                                                    before=before, **exclusions,
                                                    **(dict(scope=scope, history=history) if scope is not None or history else {}))
    else:
        edges = await _legacy_search_edges(client, group, query, limit, history, kind, before, **exclusions)
        if not history and client.driver.provider == GraphProvider.NEO4J:
            from wary.recall import canonical_search
            logical_prop = owner.prop('logical_id')
            existing_logicals = {
                lid for e in edges
                if isinstance((lid := e.attributes.get(logical_prop)), str) and lid
            }
            extra = await canonical_search.follow_superseded_replacements(
                client, group, query, SERVED, kind, trace, before=before,
                scope=scope, exclude_kinds=exclude_kinds,
                existing_logicals=existing_logicals, existing_uuids={e.uuid for e in edges},
            )
            if extra:
                edges = [*edges, *extra]
    relations_prop = owner.prop('relations')
    edges = [e for e in edges if e.attributes.get(owner.prop('contract')) in SERVED
             and e.attributes.get(owner.prop('committed')) and (history or e.attributes.get(owner.prop('current')))
             and (not exclude_kinds or e.name not in exclude_kinds)
             and (history or not supersession.is_actively_superseded(e.attributes.get(relations_prop), before=before))]
    superseded_matched_uuids = set((trace.get('superseded_follow') or {}).get('injected_uuids') or ())
    if scope is not None:
        edges = [e for e in edges if project_scope.owns(scope, e.source_node_uuid, e.target_node_uuid,
                                                       e.attributes.get('project_names'))]
    # Same rendering/reranking block for both candidate paths.
    scores = {}
    score_policy = {}
    selected_questions = {}
    source_questions = {}
    if named:
        trace['named_scope'] = dict(requested=named, basis='catalog' if scope is not None else 'source')
        if scope is None:
            if client.driver.provider == GraphProvider.NEO4J:
                from wary.recall import decision_context
                source_questions = await decision_context.read_questions(client.driver, group, edges, before)
            edges = [e for e in edges if named_scope.claim_matches(named, claim(e), source_questions.get(e.uuid))]
    def _reserve_superseded_slots(items: list, max_items: int, is_superseded) -> list:
        if max_items <= 0 or len(items) <= max_items:
            return items[:max(0, max_items)]
        sup = [item for item in items if is_superseded(item)]
        if not sup:
            return items[:max_items]
        sup_ids = {id(item) for item in sup}
        primary = [item for item in items if id(item) not in sup_ids]
        reserve = min(len(sup), max(1, max_items // 2))
        return primary[: max(0, max_items - reserve)] + sup[:reserve]

    ranked = []
    if rerank and edges:
        from graphiti_core.cross_encoder.openai_reranker_client import OpenAIRerankerClient
        if client.cross_encoder is None:
            raise ClaimScoringError('Claim search found candidates but no reranker is configured')
        passages = {}
        for edge in edges:
            passages.setdefault(rerank_passage(edge), []).append(edge)
        cap = getattr(client.cross_encoder, 'max_passages', None)
        ordered_passages = list(passages)
        if cap is None:
            selected = ordered_passages
        elif superseded_matched_uuids:
            selected = _reserve_superseded_slots(
                ordered_passages, cap,
                lambda p: any(e.uuid in superseded_matched_uuids for e in passages[p]),
            )
        else:
            selected = ordered_passages[:cap]
        from wary.extract.local_profile import MiniLMReranker, LazyMiniLMReranker
        from wary.recall.hook_retrieve import RECALL_QUESTION
        questions = {}
        contextual = {}
        if (client.driver.provider == GraphProvider.NEO4J
                and isinstance(client.cross_encoder, (MiniLMReranker, LazyMiniLMReranker))
                and RECALL_QUESTION.search(query)):
            from wary.recall import decision_context
            questions = (source_questions if named and scope is None else
                         await decision_context.read_questions(client.driver, group, edges, before))
            if named and scope is None:
                selected_questions.update({uid: q for uid, q in questions.items()
                                           if named_scope.mentioned(named, [q['question']])})
            contextual = {edge.uuid: passage + '\n' + decision_context.exchange(questions[edge.uuid])
                          for passage, candidates in passages.items() for edge in candidates if edge.uuid in questions}
        batch = list(dict.fromkeys([*selected, *contextual.values()]))
        reranker_stats = None
        try:
            if batch:
                ce = client.cross_encoder
                has_stats = callable(getattr(type(ce), 'rank_with_stats', None)) or (
                    isinstance(getattr(ce, '__dict__', None), dict)
                    and 'rank_with_stats' in ce.__dict__
                    and callable(ce.__dict__['rank_with_stats'])
                )
                if has_stats:
                    ranked, reranker_stats = await ce.rank_with_stats(query, batch)
                else:
                    ranked = await ce.rank(query, batch)
            else:
                ranked = []
            if (len(ranked) != len(batch) or set(batch) != {p for p, _ in ranked}
                    or not all(math.isfinite(score) for _, score in ranked)):
                raise ClaimScoringError('Claim reranker did not return a finite score for every candidate passage')
        except Exception as exc:
            if cap is None:
                if isinstance(exc, ClaimScoringError):
                    raise
                raise ClaimScoringError('Claim search found candidates but the configured reranker failed to score them') from exc
            ranked = []
        if isinstance(reranker_stats, dict):
            trace['reranker'] = reranker_stats
        if cap is not None:
            score_policy = dict(rerank_method='api-classifier' if ranked else 'hybrid-unscored', rerank_limit=cap)
            if not ranked:
                score_policy['rerank_reason'] = 'classifier disabled' if not cap else 'classifier unavailable'
        if ranked and (cap is not None or isinstance(client.cross_encoder, OpenAIRerankerClient)):
            # This provider scores a binary relevance decision as P(True).
            score_policy['rerank_floor'] = 0.5
        if ranked:
            edges = [edge for passage, _ in ranked if passage in passages for edge in passages[passage]]
        scores = {edge.uuid: score for passage, score in ranked if passage in passages for edge in passages[passage]}
        if contextual:
            from wary.recall.hook_select import JUDGE_BROAD_FLOOR
            from wary.recall.hook_retrieve import FLOOR
            by_passage = dict(ranked)
            for uid, passage in contextual.items():
                # A question can supply the subject, but cannot rescue an irrelevant answer.
                if scores[uid] >= JUDGE_BROAD_FLOOR and by_passage[passage] >= FLOOR and by_passage[passage] > scores[uid]:
                    scores[uid] = by_passage[passage]
                    selected_questions[uid] = questions[uid]
            edges.sort(key=lambda e: scores[e.uuid], reverse=True)
    if superseded_matched_uuids and not (rerank and ranked) and limit > 0 and len(edges) > limit:
        kept_head = _reserve_superseded_slots(edges, limit, lambda e: e.uuid in superseded_matched_uuids)
        kept_ids = {id(e) for e in kept_head}
        edges = kept_head + [e for e in edges if id(e) not in kept_ids]
    def rendered(edge):
        leaf = claim(edge)
        if named and scope is None and not named_scope.claim_matches(named, leaf, source_questions.get(edge.uuid)):
            return None  # Group hydration can discover additional, independently sourced revisions.
        return dict(leaf, rerank_score=scores.get(edge.uuid), **score_policy,
                 **(dict(superseded_match=True) if edge.uuid in superseded_matched_uuids else {}),
                 **(dict(named_scope=named) if named else {}),
                 **(dict(preceding_question=selected_questions[edge.uuid]) if edge.uuid in selected_questions else {}),
                 **(dict(project_match=project_scope.match(scope, edge.source_node_uuid, edge.target_node_uuid,
                                                           edge.attributes.get('project_names')))
                    if scope is not None else {}))
    if group_assertions:
        from wary.graph import assertion_reader
        trace['group_assertions'] = True
        return await assertion_reader.read_grouped(
            client.driver, group, [rendered(edge) for edge in edges], contracts=SERVED, render=rendered,
            limit=limit, history=history, kind=kind, before=before, scope=scope,
            candidate_window=pool,
            **(dict(kinds=[k for k in LIBRARIAN_KINDS if k not in exclude_kinds]) if exclude_kinds else {}))
    return [rendered(edge) for edge in edges[:limit]]


async def _legacy_search_edges(client, group, query, limit, history, kind, before, *,
                               exclude_kinds: list[str] | None = None):
    """Original eligible-ID/native Graphiti search, retained for comparison/rollback."""
    from graphiti_core.search.search_config import EdgeReranker, EdgeSearchConfig, EdgeSearchMethod, SearchConfig
    from graphiti_core.search.search_filters import SearchFilters
    from wary.recall.node_reads import published_edge
    # Constrain native search to eligible records; vector candidates are filtered
    # before their limit. Vendor fulltext caps candidates before this filter, so
    # lexical recall can still be crowded by history. Recheck returned state below.
    rows, _, _ = await client.driver.execute_query(
        owner.schema_text('MATCH ()-[e:RELATES_TO {group_id: $group, wary_committed: true}]->() '
        'WHERE e.wary_contract IN $contracts AND ($history OR e.wary_current = true) AND ($kind IS NULL OR e.name = $kind) '
        'AND ($exclude_kinds IS NULL OR NOT (e.name IN $exclude_kinds)) '
        'AND ($before IS NULL OR e.valid_at < datetime($before)) AND ') + published_edge('e') + ' '
        # A record replaced by a later one (relation pass, invalid_at) is history, except when replaying a moment
        # before its replacement. Active `suspended_by` links are also excluded when $before is null.
        'AND ($history OR e.invalid_at IS NULL OR ($before IS NOT NULL AND e.invalid_at >= datetime($before))) '
        'AND ($history OR $before IS NOT NULL OR ' + supersession.suspended_by_exclusion_cypher('e') + ') '
        'RETURN e.uuid AS uuid',
        group=group, contracts=list(SERVED), history=history, kind=kind, before=before,
        exclude_kinds=list(exclude_kinds) if exclude_kinds else None, routing_='r')
    eligible = [row['uuid'] for row in rows]
    if not eligible:
        return []
    config = SearchConfig(edge_config=EdgeSearchConfig(
        search_methods=[EdgeSearchMethod.bm25, EdgeSearchMethod.cosine_similarity], reranker=EdgeReranker.rrf),
        limit=max(POOL, limit * 3))
    results = await client.search_(query, config=config, group_ids=[group],
                                   search_filter=SearchFilters(edge_uuids=eligible))
    return results.edges


async def evidence_text(driver, group: str, episode_uuids: list[str]) -> dict:
    from wary.recall.node_reads import published_episode
    rows, _, _ = await driver.execute_query(
        'MATCH (e:Episodic {group_id: $group}) WHERE e.uuid IN $uuids AND ' + published_episode('e') +
        ' RETURN e.uuid AS uuid, e.content AS content, '
        'e.valid_at AS valid_at', group=group, uuids=episode_uuids)
    return {r['uuid']: dict(content=r['content'], valid_at=str(r['valid_at'])) for r in rows}
