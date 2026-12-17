"""Logical record identity: which claim a record is, stable across re-extraction and re-projection.

Every session has a UUID and every message has a fixed place within that thread, so logical identity separates:

- the logical id (`wary_logical_id`, here): which claim. Feedback, relations, and labels key on it.
- the record id and edge uuid (`records.plan`): one stored revision of that claim; they change with the artifact.

A logical id is minted once from what the source fixes, never from extraction order or the quote's wording:
the session ref, the record's kind, the native id of its primary message and the character offset of the cited
span in that message, plus the earliest span cited in any other message. After that it is carried, not recomputed:

1. exact: same kind, statement and stance as a claim already known for this source;
2. otherwise each known claim of the same family sharing a cited native message is a candidate, and a recorded same-claim judgment
   (a model call, `judge_identity.py`, recorded in local JSONL receipts) decides: same (carry), supersedes (new id, linked to the
   old), different (next candidate) or unsure (new id, pair flagged for review). An undecided candidate is pending:
   projection refuses until it is judged. A supersedes verdict never retires the old claim here: both
   stand, the pair is flagged, the new edge carries the lineage, and `supersession_proposals()` lists it as a replaces
   for review; a reviewed replaces is applied by `projector.py --relations`, like any relation;
3. no candidate: mint.

The registry is per source and group-independent: `data/state/record-identity/<digest(ref)[:16]>.jsonl`. Rows are
'assigned' (one per projected revision), 'judgment' and 'voided' (retires a revision's assignment; `assignments()`). Pure functions here; the writer records rows.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys


if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner

ROOT = owner.ROOT
# WARY_IDENTITY_REGISTRY points a run at its own copy: the registry is group-independent, so a disposable graph
# group alone does not isolate it (2026-10-23). The default below is the development registry, not a production one:
# wary ingest requires --registry for any group that is not wary-dev-.
REGISTRY = Path(owner.env('IDENTITY_REGISTRY') or ROOT / 'data/state/record-identity')
VERDICTS = ('same', 'supersedes', 'different', 'unsure')


def digest(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def plain(text: str) -> str:
    text = text.replace('’', "'").replace('‘', "'").replace('“', '"').replace('”', '"')
    text = re.sub(r'[*_`#>|]', '', text)
    return ' '.join(text.lower().split())


def offset(quote: str, text: str) -> int:
    """Character offset of the cited span in its native message; -1 when it can't be placed."""
    if quote in text:
        return text.index(quote)
    words = plain(quote).split()
    if not words:
        return -1
    # A normalized match: find the first word's position, then confirm the rest follows in plain form.
    lowered = text.lower()
    start = lowered.find(words[0])
    while start != -1:
        if plain(text[start:]).startswith(' '.join(words)):
            return start
        start = lowered.find(words[0], start + 1)
    return -1


def facts(artifact: dict, messages: dict) -> dict:
    """Per record key: kind, statement, stance, cited native ids and primary anchor.

    messages maps the artifact's message number n to dict(id=native id, text=..., role=...).
    Primary: for a DECISION, the owner's earliest cited message (their act); otherwise the earliest cited message.
    """
    out = {}
    for r in artifact['records']:
        cited = [e for e in r['evidence']] + [e for a in r.get('adoption', []) for e in a['evidence'] if 'message' in e]
        cited.sort(key=lambda e: int(e['message']))
        natives = []
        for e in cited:
            native = messages[int(e['message'])]['id']
            if native not in natives:
                natives.append(native)
        pool = [e for e in cited if messages[int(e['message'])].get('role') == 'user'] if r['kind'] == 'DECISION' else []
        first = (pool or cited)[0]
        message = messages[int(first['message'])]
        # Secondary: the earliest span cited outside the primary message (for a decision, what the owner adopted), so
        # two decisions adopted by one short reply stay apart on what the source fixes.
        other = next((e for e in cited if messages[int(e['message'])]['id'] != message['id']), None)
        second = messages[int(other['message'])] if other else None
        out[r['key']] = dict(kind=r['kind'], statement=r['statement'], stance=r['stance'], natives=natives,
                             primary=dict(native=message['id'], offset=(first['quote_repair']['spans'][0][0]
                                          if first.get('quote_repair') else offset(first['quote'], message.get('text') or ''))),
                             secondary=dict(native=second['id'], offset=(other['quote_repair']['spans'][0][0]
                                            if other.get('quote_repair') else offset(other['quote'], second.get('text') or '')))
                             if other else None)
        if r.get('renamed'):  # shared read: the lens's recorded rename (optional shared_read extension apply)
            out[r['key']]['renamed'] = {k: r['renamed'][k] for k in ('from_kind', 'lens', 'why', 'run', 'model')
                                        if k in r['renamed']}
    return out


def mint(ref: str, f: dict, salt: str = '') -> str:
    second = f.get('secondary')
    anchor = '\x1f'.join((ref, f['kind'], str(f['primary']['native']), str(f['primary']['offset']),
                          f"{second['native']}@{second['offset']}" if second else '', salt))
    return f"{digest(ref)[:16]}:{digest(anchor)[:12]}"


RENAME_PROTECTED = ('DECISION', 'CORRECTION', 'PRINCIPLE')  # shared read: never the source of a lens rename
NEAR = 3  # closest other claims of the source by wording, judged besides those sharing a cited message


def family(kind: str) -> str:
    """Principles and governing records are extracted by separate layers and never stand for each other:
    a governing paraphrase must not take a stated principle's id and leave the owner's verbatim words out of
    current memory. Identity candidates come from the same family only. RESONANCE is praise for a quoted span,
    never the decision or correction in the same message, so it is a family of its own.
    The open layer's kinds each keep a family of their own: a question citing a message is never the
    decision in it. The standing layer's REQUIREMENT, PREFERENCE and STATUS are one family, apart from the governing
    records they often share a message with ("keep it short" and a CORRECTION)."""
    if kind in ('QUESTION', 'OPTION', 'HYPOTHESIS', 'PROPOSAL', 'INTERPRETATION', 'COMMITMENT'):
        return 'open:' + kind
    if kind in ('REQUIREMENT', 'PREFERENCE', 'STATUS'):
        return 'standing'
    # Shared read and clean-room lenses keep isolated families so they never stand for a governing decision.
    if kind == 'DELIVERABLE':
        return 'deliverable'
    if kind in ('OWNS', 'USES'):
        return 'world:' + kind
    if kind.startswith('PROJECT_') or kind == 'PHILOSOPHY':
        return 'lens:' + kind
    return 'principle' if kind == 'PRINCIPLE' else 'resonance' if kind == 'RESONANCE' else 'governing'


_BASE_STOP = frozenset('a an and are as at be but by for from has have in is it its not of on or so that the '
                       'this to was were will with user should'.split())
STOP = set(_BASE_STOP)


def _stop_words() -> set[str]:
    extras = {tok.lower() for alias in owner.owner_aliases() for tok in alias.split() if tok and '@' not in tok}
    return set(_BASE_STOP) | extras


def overlap(words: set, statement: str) -> float:
    stop = _stop_words()
    a = words - stop
    b = set(plain(statement).split()) - stop
    return len(a & b) / len(a | b) if a and b else 0.0


def signature(f: dict) -> str:
    """What a judgment is about on the new side: the claim's kind, wording and stance."""
    return digest('\x1f'.join((f['kind'], plain(f['statement']), f['stance'])))[:16]


def path(ref: str) -> Path:
    return REGISTRY / f'{digest(ref)[:16]}.jsonl'


def rows(ref: str) -> list[dict]:
    p = path(ref)
    return [json.loads(line) for line in p.read_text(encoding='utf-8').split('\n') if line.strip()] if p.exists() else []


def append(ref: str, **row) -> None:
    p = path(ref)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(dict(at=datetime.now(timezone.utc).isoformat(timespec='seconds'), ref=ref, **row),
                                ensure_ascii=False) + '\n')


def assignments(registry: list[dict]) -> list[dict]:
    """The 'assigned' rows still in force, in order. A later 'voided' row retires every earlier assignment of its
    revision (2026-10-23: one made under a since-fixed rule, a principle's id carried by a governing record); the
    next projection of that revision assigns it again, from the judgments already recorded. History keeps both."""
    kept = []
    for row in registry:
        if row['type'] == 'assigned':
            kept.append(row)
        elif row['type'] == 'voided':
            kept = [r for r in kept if r['revision'] != row['revision']]
    return kept


def known(registry: list[dict]) -> dict:
    """Latest known form of each logical id for the source. A claim merged into another is no longer its own."""
    claims = {}
    for row in assignments(registry):
        for rec in row['records']:
            claims[rec['logical']] = rec
        for old in row.get('merged', {}):
            claims.pop(old, None)
    return claims


def aliases(registry: list[dict]) -> dict:
    """Merged logical id -> the logical id that carries it now."""
    found = {}
    for row in assignments(registry):
        found.update(row.get('merged', {}))
    return found


def judgments(registry: list[dict]) -> dict:
    """(old logical id, new signature) -> latest verdict row."""
    found = {}
    for row in registry:
        if row['type'] == 'judgment':
            found[(row['old'], row['new_signature'])] = row
    return found


def assign(ref: str, new: dict, registry: list[dict]) -> dict:
    """Logical ids for one revision's records. Returns dict(ids, how, lineage, pending, flagged, merged, standing).

    pending lists (key, old logical) pairs that need a same-claim judgment; the caller must not project while
    any remain. Deterministic for a given registry.
    """
    prior = known(registry)
    verdicts = judgments(registry)
    ids, how, lineage, pending, flagged, merged = {}, {}, {}, [], [], {}
    taken = set()
    exact = {}
    for logical, rec in prior.items():
        exact.setdefault((rec['kind'], plain(rec['statement']), rec['stance']), []).append(logical)
    order = sorted(new, key=lambda k: (new[k]['primary']['native'] or '', new[k]['primary']['offset'], k))
    for key in order:
        f = new[key]
        for logical in exact.get((f['kind'], plain(f['statement']), f['stance']), []):
            if logical not in taken:
                ids[key], how[key] = logical, 'exact'
                taken.add(logical)
                break
    # Shared read: a record a lens renamed carries the claim it was under its earlier kind when that claim
    # matches exactly (the kind before the rename, statement and stance). This recorded path is the only one that
    # crosses families; the family guard below stays for everything else, and a governing record is never the
    # source of a rename (other layers cannot override the governing layer).
    for key in order:
        source = (new[key].get('renamed') or {}).get('from_kind')
        if key in ids or not source or source in RENAME_PROTECTED:
            continue
        f = new[key]
        for logical in exact.get((source, plain(f['statement']), f['stance']), []):
            if logical not in taken:
                ids[key], how[key] = logical, 'lens_rename'
                taken.add(logical)
                break
    for key in order:
        if key in ids:
            continue
        f = new[key]
        mine = set(f['natives'])
        open_ = [logical for logical in prior if logical not in taken and family(prior[logical]['kind']) == family(f['kind'])]
        sharing = sorted((logical for logical in open_ if mine & set(prior[logical]['natives'])),
                         key=lambda logical: (-len(mine & set(prior[logical]['natives'])), logical))
        # A later development cites later messages (the user answering what was open, a reversal): the source's
        # closest other claims by wording are candidates too, so a within-chat supersession can be linked.
        words = set(plain(f['statement']).split())
        near = sorted((logical for logical in open_ if logical not in sharing),
                      key=lambda logical: (-overlap(words, prior[logical]['statement']), logical))
        candidates = sharing + [logical for logical in near[:NEAR] if overlap(words, prior[logical]['statement']) > 0]
        decided = None
        waiting = False
        for logical in candidates:
            row = verdicts.get((logical, signature(f)))
            if row is None:
                pending.append((key, logical))
                waiting = True
                continue
            if row['verdict'] == 'different':
                continue
            decided = (logical, row['verdict'])
            break
        if decided and decided[1] == 'same':
            ids[key], how[key] = decided[0], 'same_claim'
            taken.add(decided[0])
            # One record restating two earlier ones (a verbatim quote spanning two paraphrased points): the others
            # become aliases of the carried id, so what hangs off them follows instead of being stranded.
            for logical in candidates[candidates.index(decided[0]) + 1:]:
                row = verdicts.get((logical, signature(f)))
                if row is None:
                    pending.append((key, logical))
                elif row['verdict'] == 'same' and logical not in taken:
                    merged[logical] = key
                    taken.add(logical)
            continue
        if waiting and not decided:
            continue  # cannot mint while a candidate might still be this claim
        if decided:
            lineage[key] = dict(how=decided[1], logical=decided[0], statement=prior[decided[0]]['statement'])
            # A supersedes is a proposal until reviewed (the judge's supersedes is unmeasured: 0 of 200 blind labels).
            flagged.append((key, decided[0]))
        how[key] = 'minted' if not decided else decided[1]
        ids[key] = None
    # Mint last, so a minted id can never take a carried one.
    used = set(ids.values()) | set(prior)
    for key in order:
        if key in ids and ids[key] is None:
            salt, logical = '', mint(ref, new[key])
            n = 0
            while logical in used:
                n += 1
                salt = f"{signature(new[key])}:{n}"
                logical = mint(ref, new[key], salt)
            ids[key] = logical
            used.add(logical)
    if pending:
        ids = {k: v for k, v in ids.items() if v is not None}
    # Never soften by omission: a known claim the new extraction neither carries nor merges stays standing
    # (the writer keeps its edge current) and is flagged for review, never quietly retired. A superseded one
    # stands too until a reviewed replaces retires it.
    dropped = [logical for logical in prior if logical not in taken]
    return dict(ids=ids, how=how, lineage=lineage, pending=pending, flagged=flagged,
                merged={old: ids.get(key) for old, key in merged.items()}, standing=dropped)


def resolve(record_id: str) -> str | None:
    """Today's (revisioned) record id -> logical id, from the registry. Re-keys band events and labels."""
    head, revision, key = record_id.split(':')
    p = REGISTRY / f'{head}.jsonl'
    if not p.exists():
        return None
    registry = [json.loads(line) for line in p.read_text(encoding='utf-8').split('\n') if line.strip()]
    found = next((rec['logical'] for row in assignments(registry) if row['revision'].startswith(revision)
                  for rec in row['records'] if rec['key'] == key), None)
    return current(found, registry) if found else None


def current(logical: str, registry: list[dict]) -> str:
    """Follow merges to the logical id that carries a claim now."""
    merged = aliases(registry)
    seen = set()
    while logical in merged and logical not in seen:
        seen.add(logical)
        logical = merged[logical]
    return logical


def supersession_proposals(registry: list[dict]) -> list[dict]:
    """Each supersedes lineage the source has recorded, as a replaces row for review (projector.py --relations applies it
    once a reviewer sets reviewed: true). Endpoints are logical ids; the old claim is the one the judgment named."""
    rows, seen = [], set()
    for row in assignments(registry):
        for rec in row['records']:
            line = rec.get('lineage')
            if line and line['how'] == 'supersedes' and (rec['logical'], line['logical']) not in seen:
                seen.add((rec['logical'], line['logical']))
                rows.append(dict(newer_logical=rec['logical'], earlier_logical=line['logical'], relation='replaces',
                                 reviewed=False, origin='identity', newer_statement=rec['statement'],
                                 earlier_statement=line['statement']))
    return rows


def follow(logical: str) -> str:
    """Any source's logical id -> the id that carries its claim now (merges followed), from that source's registry.
    The registry file is named by the id's head, digest(ref)[:16]."""
    p = REGISTRY / f"{logical.split(':')[0]}.jsonl"
    if not p.exists():
        return logical
    return current(logical, [json.loads(line) for line in p.read_text(encoding='utf-8').split('\n') if line.strip()])
