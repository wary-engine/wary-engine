"""Standing layer: pruned ELI5 extraction of REQUIREMENT, PREFERENCE and COMMITMENT records beside governing and principles.

    python -m wary.extract.layer_standing run --model gpt-4.1 --split dev [--variant one|split] [--ref PREFIX ...] [--tag NAME]
    python -m wary.extract.layer_standing review BASE_FOLDER --reviewer gpt-4.1
    python -m wary.extract.layer_standing stage REF MESSAGES_JSON --run DIR

Uses plain-English instructions, compact-assistant owner-floor rendering, one logged call per message window,
and `records.validate` before returning accepted or refused records (`refused` lists validation failures, never
dropped silently). Evidence selects numbered span IDs and code materializes exact source text.
"""
from __future__ import annotations

import argparse
import contextlib
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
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
from wary.extract import calls
from wary.extract import model_receipts
from wary.intake import owner
from wary.graph import records
from wary.extract import prepare as prep
from wary.extract.prepare import windows

ROOT = owner.ROOT
_OWNER = owner.owner_name()
_OWNER_ROLE = owner.owner_role()

PROMPT_VERSION = 'v5-eli5-pruned'
CONTRACT = records.CONTRACT
LAYER = 'standing'
KINDS = ['REQUIREMENT', 'PREFERENCE', 'COMMITMENT']
EXPERIMENT = owner.env('EXPERIMENT', 'wary-kinds-standing')  # a pipeline run names its own
RUN_ROOT = Path(owner.env('STANDING_DIR') or (ROOT / 'data/state/standing'))
OUT_ROOT = RUN_ROOT / 'standing'
CASES = Path(owner.env('STANDING_CASES') or (RUN_ROOT / 'cases.json'))
OPENAI_WINDOW = 300_000   # characters of one call's source
MAX_OUTPUT = 16_384
LOCAL_MAX_OUTPUT = 16_384

# --- the instruction ----------------------------------------------------------------------------------------------

HEAD = """Read {owner}'s numbered turns (assistant turns are context only; never cite them) and pull out what {owner} explicitly states across these {count}. If nothing fits, return {{"records": []}}.
"""

SECTIONS = dict(
    REQUIREMENT=f"""- REQUIREMENT: something {_OWNER} says must happen, must not happen, or tells the assistant to do. Skip bare "ok/thanks" and open questions.""",
    PREFERENCE=f"""- PREFERENCE: {_OWNER}'s personal taste or leaning ("I like X better", "too heavy", "I'd rather..."). Not a neutral observation or opinion about how something works.""",
    COMMITMENT=f"""- COMMITMENT: something {_OWNER} says they will actually do ("I'll...", "we're going to..."). Skip "maybe" or "what if".""",
    STATUS=f"""- STATUS: {_OWNER}'s own report of current progress, state, or blocker on a piece of work (never assistant status).""",
)

READING = f"""Rules:
- Cite only {_OWNER}'s numbered spans (never assistant context or third-party pasted quotes). One entry per distinct point.
- Skip status updates (unless STATUS is requested), guesses, and open questions.
- Fields: `kind`, `statement` (one short plain third-person sentence preserving qualifiers), `subject` (concrete name as stated; never use `Software` for abstract concepts or topics), `subject_type`, `conditions` (scope if narrow, else empty), `reason` (brief if stated, else empty), `evidence` (span selector), `uncertainty` (only if ambiguous, else empty)."""


def instruction(kinds: list[str]) -> str:
    """The standing layer's instruction for the kinds asked (all three, or one for the split variant)."""
    count = 'kinds of thing' if len(kinds) > 1 else 'kind of thing'
    return '\n\n'.join([HEAD.format(owner=_OWNER, count=count).rstrip()] + [SECTIONS[k] for k in kinds] + [READING])


SUBJECT_TYPES = ['Person', 'Assistant', 'Organization', 'Project', 'Topic', 'Device', 'Software', 'Artifact', 'Event',
                 'Location']


def schema(kinds: list[str]) -> dict:
    quoted = {'type': 'array', 'minItems': 1, 'items': {
        'type': 'object', 'additionalProperties': False, 'required': ['message', 'quote'],
        'properties': {'message': {'type': 'integer'}, 'quote': {'type': 'string'}}}}
    props = dict(kind={'type': 'string', 'enum': kinds}, statement={'type': 'string'}, subject={'type': 'string'},
                 subject_type={'type': 'string', 'enum': SUBJECT_TYPES}, conditions={'type': 'string'},
                 reason={'type': 'string'}, evidence=quoted, uncertainty={'type': 'string'})
    return {'type': 'object', 'additionalProperties': False, 'required': ['records'], 'properties': {
        'records': {'type': 'array', 'items': {'type': 'object', 'additionalProperties': False,
                                               'required': list(props), 'properties': props}}}}


# Variants: one call per window for all three kinds, or one call per kind per window.
VARIANTS = dict(one=[KINDS], split=[[k] for k in KINDS])


# --- reading a source -------------------------------------------------------------------------------------------

def safe(ref: str) -> str:
    return re.sub(r'[^A-Za-z0-9._-]', '_', ref)[:120]


def sha(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def load_messages(path: Path) -> tuple[str, list[dict]]:
    """(ref, messages) from a case file ({ref, messages: [...]}) or the pipeline's prepared messages (a list)."""
    data = json.loads(path.read_text(encoding='utf-8'))
    return (data['ref'], data['messages']) if isinstance(data, dict) else (None, data)


def render(messages: list[dict]) -> str:
    """Owner turns numbered for span selection; assistant turns compacted as unnumbered context only."""
    from wary.extract import floor_spans
    return floor_spans.render_gated(messages, owner_only=True, compact_assistant=True)


# --- calls ------------------------------------------------------------------------------------------------------

class UnreadableWindow(RuntimeError):
    pass


def ask(model: str, kinds: list[str], text: str, tags: dict, checkpoint: Path | None = None,
        note: dict | None = None, *, instruction_text=None, response_schema=None) -> tuple[dict, str, float]:
    """One window, one kinds-set: (parsed output, receipt id, dollars). One logged call (calls.py): cloud
    models and local inference share the standing ledger lane (the local caller holds the GPU). The
    checkpoint is this layer's cache file, written as soon as the response arrives."""
    local = calls.local(model)
    try:
        out, rid = calls.call(instruction_text or instruction(kinds), text, response_schema or schema(kinds), 'standing_records',
                              dict(tags, kind='standing') if local else tags, LOCAL_MAX_OUTPUT if local else MAX_OUTPUT,
                              model, experiment=EXPERIMENT, lane='standing',
                              checkpoint=checkpoint, note=note)
    except json.JSONDecodeError as exc:
        # The call is logged and its response kept; the window is declared unread, never guessed at.
        raise UnreadableWindow(f'output not JSON (cut at the output allowance?): {exc}; {tags}') from exc
    return out, rid, 0.0


def dollars_of(rids: list[str]) -> float:
    """What the ledger charged these receipt runs (the ledger row carries receipt_id and dollars)."""
    ledger = owner.env('LEDGER')
    if not ledger or not Path(ledger).exists():
        return 0.0
    wanted = set(rids)
    rows = [json.loads(x) for x in Path(ledger).read_text(encoding='utf-8').splitlines() if x.strip()]
    return sum(r['dollars'] for r in rows if (model_receipts.artifact_tracking_ref(r)[1]) in wanted)


# --- records ----------------------------------------------------------------------------------------------------

def snap(quote: str, text: str) -> str:
    """A quote the model typed with straight quotes, other dashes or other whitespace, restored to the source's own
    characters when every excerpt is found that way (2026-10-30: 'We're' for 'We’re' left the quote only normalized).
    Words are never changed: an excerpt that does not match as written, apart from quote marks, dashes and
    whitespace, is returned as given and left for the quote check to judge."""
    def pattern(part: str) -> str:
        out = []
        for ch in part:
            if ch in "'‘’":
                out.append("['‘’]")
            elif ch in '"“”':
                out.append('["“”]')
            elif ch in '-–—':
                out.append('[-–—]')
            elif ch.isspace():
                # One \s+ per run of whitespace avoids catastrophic backtracking on padded markdown tables.
                if not out or out[-1] != r'\s+':
                    out.append(r'\s+')
            else:
                out.append(re.escape(ch))
        return ''.join(out)
    found = []
    for part in re.split(r'(\.\.\.|…)', quote):
        if part in ('...', '…') or not part.strip():
            found.append(part)
            continue
        lead, core, trail = part[:len(part) - len(part.lstrip())], part.strip(), part[len(part.rstrip()):]
        hit = re.search(pattern(core), records.spaced(text))
        found.append(lead + (records.spaced(text)[hit.start():hit.end()] if hit else core) + trail)
    return ''.join(found)


def expand(raw: list[dict], messages: list[dict]) -> tuple[list[dict], list[dict]]:
    """The model's narrow records as full wary-record records, split into (kept, refused). Code fills what code
    knows. A record validate or the quote check refuses is returned in `refused` with its problems, never dropped."""
    by_n = {m['n']: m for m in messages}
    kept, refused = [], []
    for i, r in enumerate(raw, 1):
        evidence = [dict(message=e['message'], quote=snap(e['quote'], by_n[e['message']]['text'])
                         if e['message'] in by_n else e['quote']) for e in r['evidence']]
        rec = dict(key=f'K{i}', statement=r['statement'].strip(), kind=r['kind'], actor_role=owner.owner_role(), actor_name='',
                   stance='stated', adoption=[], subject=r['subject'].strip(), subject_type=r['subject_type'],
                   conditions=r['conditions'].strip(), reason=r['reason'].strip(), evidence=evidence,
                   uncertainty=r['uncertainty'].strip(), changes=[])
        for field in ('entity_resolution', 'entity_reference', 'subject_reference'):
            if field in r:
                rec[field] = r[field]
        records.repair_record_quotes(rec, messages)
        problems = []
        for e in evidence:
            m = by_n.get(e['message'])
            if m is None:
                problems.append(f"unknown message {e['message']}")
            elif m['role'] != 'user':
                problems.append(f"quote is in [{e['message']}], which is not {_OWNER}'s turn")
            else:
                e['match'] = records.match(e['quote'], m['text'])
        (refused if problems else kept).append(dict(rec, problems=problems) if problems else rec)
    # Validation owns the rest: unknown kinds, quotes not in the message, an actor without his words behind it.
    report = records.validate(dict(records=kept, coverage_gaps=''), messages)
    bad = {p['key']: p['problems'] for p in report['problems']}
    final = []
    for rec in kept:
        if rec['key'] in bad:
            refused.append(dict(rec, problems=bad[rec['key']]))
        else:
            final.append(rec)
    # Keys stay K1.. in the model's order, so a refused record's key is still the one the model gave it.
    return final, refused


def merge_duplicates(recs: list[dict]) -> list[dict]:
    """Remove exact repeated readings only; sharing evidence does not make distinct claims equivalent."""
    seen, out = set(), []
    for r in recs:
        sig = json.dumps({k: v for k, v in r.items() if k not in ('key', 'review')}, sort_keys=True, ensure_ascii=False)
        if sig not in seen:
            seen.add(sig)
            out.append(r)
    return out


def scoring_rows(artifact: dict, messages: list[dict]) -> list[dict]:
    """One row per evidence quote of each stored record: the source ref, native message id, the kind, the quote."""
    by_n = {m['n']: m for m in messages}
    # A quote joined with ... is several excerpts; the scoring row carries the first, an exact substring of the message.
    return [dict(ref=artifact['ref'], message_id=by_n[e['message']]['id'], kind=r['kind'],
                 quote=records.exact_parts(e['quote'])[0] if '...' in e['quote'] or '…' in e['quote'] else e['quote'])
            for r in artifact['records'] for e in r['evidence']]


def run_source(ref: str, messages: list[dict], model: str, variant: str, workers: int, cache: Path | None) -> dict:
    """All calls for one source: windows x kind-sets. A finished call is cached by its exact input, so a rerun pays
    for nothing it already has. Returns dict(raw, calls=[...], rids, seconds)."""
    limit = owner.local_window_chars() if calls.local(model) else OPENAI_WINDOW
    wins = windows(messages, limit)
    context = prep.entity_context(ref, messages)
    jobs = [(i, kinds, wins[i]) for i in range(len(wins)) for kinds in VARIANTS[variant]]
    raw, call_rows, skipped, streak = [], [], [], []

    def one(job):
        i, kinds, win = job
        instr, text, sch = prep.entity_request(ref, win, instruction(kinds), render(win), schema(kinds), context)
        path = cache / f'{calls.key(model, instr, text, sch)}.json' if cache else None
        got = json.loads(path.read_text(encoding='utf-8')) if path and path.exists() else {}
        if 'output' in got:
            return job, got['output'], model_receipts.artifact_tracking_ref(got)[1] or '', 0.0, 'cached'
        tags = dict(kind='standing', ref=ref, window=f'{i + 1}/{len(wins)}', layer='+'.join(kinds).lower(), variant=variant)
        try:
            request_args = dict(instruction_text=instr, response_schema=sch)
            output, rid, cost = ask(model, kinds, text, tags, path, dict(kinds=kinds, ref=ref, window=i + 1), **request_args)
        except UnreadableWindow as exc:
            streak.append(1)
            if len(streak) >= 3:  # repeated failures stop the loop rather than masking a broken model/endpoint
                raise RuntimeError(f'three unreadable windows in a row for {model}; stopping: {exc}') from exc
            return job, None, None, 0.0, str(exc)
        streak.clear()
        if path:  # the parsed output beside the response calls.call saved, read as before on a rerun
            saved = json.loads(path.read_text(encoding='utf-8'))
            path.write_text(json.dumps(dict(saved, output=output), indent=1, ensure_ascii=False), encoding='utf-8')
        return job, output, rid, cost, 'called'

    start = time.perf_counter()
    results = []
    if calls.local(model) or workers <= 1:  # the GPU takes one caller at a time
        results = [one(j) for j in jobs]
    else:
        with ThreadPoolExecutor(workers) as pool:
            futures = [pool.submit(one, j) for j in jobs]
            for f in futures:
                results.append(f.result())
    rids = []
    for job, output, rid, cost, how in results:
        if output is None:
            skipped.append(dict(window=job[0] + 1, kinds=job[1], why=how))
            continue
        from wary.extract.evidence_spans import record_output
        output = prep.decorate_entity_output(record_output(output, job[2]), context)
        raw += output['records']
        rids.append(rid)
        call_rows.append(dict(window=job[0] + 1, kinds=job[1], receipt_id=rid, how=how))
    return dict(raw=raw, calls=call_rows, rids=rids, skipped=skipped, windows=len(wins), seconds=time.perf_counter() - start,
                **({'entity_bindings': context['manifest'], 'entity_manifests': {context['manifest']['manifest_digest']: context['manifest']}}
                   if context is not None else {}))



# --- review -----------------------------------------------------------------------------------------------------
# One call per window checks the records the extractor returned against the source and adds what it missed. It is a
# measured option, not a given: the run notes compare precision and recall with and without it.

REVIEW = """You review memory records another model extracted from one conversation between {owner} and an AI assistant. You see every message, numbered, and the records. The records are of three kinds, defined below. Check each record against the source and answer for each: keep, or reject. Reject a record that misstates what {owner} said, is the assistant's or someone else's words rather than {owner}'s own, is broader than {owner}'s words support, or is not of its kind under the definitions below. When unsure, keep it and say what is unclear in the reason.
Then go through {owner}'s turns and add any record of these kinds that is missing, in the same form as the records given (kind, statement, subject, subject_type, conditions, reason, evidence, uncertainty); add nothing that the definitions below exclude.

{definitions}

{reading}"""


def review_instruction() -> str:
    return REVIEW.format(owner=_OWNER, definitions='\n\n'.join(SECTIONS[k] for k in KINDS), reading=READING)


def review_schema() -> dict:
    rec = schema(KINDS)['properties']['records']['items']
    verdict = {'type': 'object', 'additionalProperties': False, 'required': ['key', 'verdict', 'reason'], 'properties': {
        'key': {'type': 'string'}, 'verdict': {'type': 'string', 'enum': ['keep', 'reject']}, 'reason': {'type': 'string'}}}
    return {'type': 'object', 'additionalProperties': False, 'required': ['verdicts', 'additions'], 'properties': {
        'verdicts': {'type': 'array', 'items': verdict}, 'additions': {'type': 'array', 'items': rec}}}


def review_input(win: list[dict], recs: list[dict]) -> str:
    shown = [dict(key=r['key'], kind=r['kind'], statement=r['statement'], subject=r['subject'],
                  subject_type=r['subject_type'], conditions=r['conditions'], reason=r['reason'],
                  evidence=[dict(message=e['message'], quote=e['quote']) for e in r['evidence']],
                  uncertainty=r['uncertainty']) for r in recs]
    return render(win) + '\n\nRECORDS\n' + json.dumps(shown, ensure_ascii=False, indent=1)


def review_source(ref: str, messages: list[dict], art: dict, reviewer: str, cache: Path | None) -> dict:
    """Review a source's stored records window by window. Returns dict(kept, rejected, added, rids): `rejected` carries
    the reviewer's reason (surfaced, never dropped silently), `added` are the reviewer's records, checked like any."""
    from wary.extract import calls
    local = calls.local(reviewer)
    wins = windows(messages, owner.local_window_chars() if local else OPENAI_WINDOW)
    inst, sch = review_instruction(), review_schema()
    kept, rejected, added, rids = [], [], [], []
    for i, win in enumerate(wins):
        ns = {m['n'] for m in win}
        recs = [r for r in art['records'] if min(e['message'] for e in r['evidence']) in ns]
        text = review_input(win, recs)
        key = sha('\x1f'.join(('review', reviewer, inst, text)))[:20]
        path = cache / f'{key}.json' if cache else None
        if path and path.exists():
            got = json.loads(path.read_text(encoding='utf-8'))
            out, rid = got['output'], model_receipts.artifact_tracking_ref(got)[1] or ''
        else:
            out, rid = calls.call(inst, text, sch, 'standing_review',
                                  dict(kind='standing_review', ref=ref, window=f'{i + 1}/{len(wins)}'),
                                  MAX_OUTPUT // 2 if local else MAX_OUTPUT,
                                  model=reviewer, experiment=EXPERIMENT, lane='standing')
            if path:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(dict(output=out, receipt_id=rid, model=reviewer, ref=ref, window=i + 1),
                                           indent=1, ensure_ascii=False), encoding='utf-8')
        rids.append(rid)
        said = {v['key']: v for v in out['verdicts']}
        for r in recs:
            v = said.get(r['key'])
            (rejected if v and v['verdict'] == 'reject' else kept).append(dict(r, review_reason=v['reason'] if v else 'no verdict') if v and v['verdict'] == 'reject' else r)
        added += out['additions']
    return dict(kept=kept, rejected=rejected, added=added, rids=rids)


def apply_review(art: dict, messages: list[dict], got: dict, reviewer: str) -> dict:
    """The artifact after review: records the reviewer kept (their keys unchanged, so the raw and reviewed artifacts
    name a record alike), plus its additions (new keys after the highest, expanded and checked like any record).
    Rejected records stay listed, with the reviewer's reason, in `rejected_by_review`."""
    extra, extra_refused = expand(got['added'], messages)
    top = max([int(r['key'][1:]) for r in art['records'] if r['key'][1:].isdigit()] + [0])
    for i, r in enumerate(extra, 1):
        r['key'] = f'K{top + i}'
    recs = merge_duplicates([dict(r, review='accepted') for r in got['kept']] + [dict(r, review='added') for r in extra])
    flags = records.validate(dict(records=recs, coverage_gaps=''), messages)['flags']
    return dict(art, records=recs, flags=flags, refused=art['refused'] + extra_refused,
                rejected_by_review=got['rejected'], reviewer=reviewer,
                extraction_run=art['extraction_run'] + '+' + '+'.join(got['rids']))


def review_edits(art: dict, receipt_ids: list[str]) -> dict:
    """The reviewer's rejections in the shape review_queue.from_review reads (review-edits.json beside a meta.json
    naming ref and layer), so rejected records reach the review queue rather than staying hidden."""
    return dict(reviewer=f"{art.get('reviewer')}, layer_standing.py", receipt_id=receipt_ids[0] if receipt_ids else None,
                edits=[dict(action='reject', key=r['key'], message=min(e['message'] for e in r['evidence']),
                            reason=r['review_reason']) for r in art['rejected_by_review']], unsure=[])


def keyed(art: dict, prefix: str = 'T') -> list[dict]:
    """The artifact's records with keys the combined artifact can hold beside the governing (K, R), principles (P) and
    star (S) keys: K3 becomes T3. combine_layers imports this, so the rename is written once."""
    return [dict(r, key=prefix + r['key'][1:] if r['key'].startswith('K') else prefix + r['key'],
                 changes=[dict(c, key=prefix + c['key'][1:]) for c in r['changes']]) for r in art['records']]


def artifact_for(ref: str, messages: list[dict], model: str, got: dict) -> dict:
    final, refused = expand(got['raw'], messages)
    final = merge_duplicates(final)
    for i, r in enumerate(final, 1):  # keys follow the stored order, like the other layers'
        r['key'] = f'K{i}'
    flags = records.validate(dict(records=final, coverage_gaps=''), messages)['flags']  # as records.accept stores them
    return dict(contract=CONTRACT, upgraded_from=None, flags=flags, ref=ref, extractor=model,
                extraction_run='+'.join(got['rids']), raw_sha256=sha(json.dumps(got['raw'], sort_keys=True)),
                edits_sha256=None, coverage_gaps='; '.join(f"window {s['window']} not read ({s['why']})" for s in got['skipped']),
                rejected=[], refused=refused, records=final, layer=LAYER,
                **{k: got[k] for k in ('entity_bindings', 'entity_manifests') if k in got})


# --- CLI --------------------------------------------------------------------------------------------------------

def cases(split: str | None, refs: list[str] | None) -> list[tuple[str, dict]]:
    data = json.loads(CASES.read_text(encoding='utf-8'))['sources']
    out = [(r, c) for r, c in data.items() if (not split or split == 'all' or c['split'] == split)
           and (not refs or any(r.split(':', 1)[1].startswith(p) or r.startswith(p) for p in refs))]
    return out


def lock_gpu(name: str, wait_minutes: float = 0, model: str | None = None):
    """Local extraction shares the GPU with the live hook judge and other agents' batches: one user at a time, machine-wide
    (wary/extract/gpu.py). A context manager: held for the block, released on any exit. With wait_minutes it waits that long
    for the card, then raises gpu.Busy."""
    from wary.extract import gpu
    return gpu.inference_owner(owner.local_llm_api_base(model), name, wait=wait_minutes * 60)


def write_scoring(folder: Path, rows_all: dict) -> None:
    """scoring-dev.json and scoring-test.json from this invocation's sources (a split not run is left as it was), and
    scoring.json as every split's rows found in the folder together."""
    for pick in ('dev', 'test'):
        if any(split == pick for split, _ in rows_all.values()):
            rows = [r for split, rs in rows_all.values() if split == pick for r in rs]
            (folder / f'scoring-{pick}.json').write_text(json.dumps(rows, indent=1, ensure_ascii=False), encoding='utf-8')
    every = [r for pick in ('dev', 'test') if (folder / f'scoring-{pick}.json').exists()
             for r in json.loads((folder / f'scoring-{pick}.json').read_text(encoding='utf-8'))]
    (folder / 'scoring.json').write_text(json.dumps(every, indent=1, ensure_ascii=False), encoding='utf-8')


def cmd_run(a) -> None:
    if hasattr(sys.stdout, 'reconfigure') and (getattr(sys.stdout, 'encoding', '') or '').lower().replace('_', '').replace('-', '') != 'utf8':
        sys.stdout.reconfigure(encoding='utf-8', errors=getattr(sys.stdout, 'errors', None))
    for suffix in ('LEDGER', 'BUDGET_DOLLARS'):
        if not owner.env(suffix):
            raise SystemExit(f'WARY_{suffix} is not set; the run states its own ledger and cap')
    folder = OUT_ROOT / (a.model + (f'-{a.tag}' if a.tag else ''))
    folder.mkdir(parents=True, exist_ok=True)
    lock = lock_gpu('layer_standing.py ' + a.model, a.gpu_wait, a.model) if calls.local(a.model) else contextlib.nullcontext()
    with lock:
        rows_all, report, rids = {}, [], []
        picked = cases(a.split, a.ref)

        def one_source(item):
            ref, c = item
            _, messages = load_messages(ROOT / c['file'])
            inner = 1 if calls.local(a.model) else len(VARIANTS[a.variant])
            return item, messages, run_source(ref, messages, a.model, a.variant, inner, folder / 'calls')

        # Sources go side by side (Flex answers in seconds or minutes); the local GPU takes one caller at a time on the
        # main thread so re-entrant gpu.owner() in api_billing.post_local_chat sees the thread-local lock depth.
        if calls.local(a.model) or a.workers <= 1:
            finished = [one_source(i) for i in picked]
        else:
            with ThreadPoolExecutor(a.workers) as pool:
                finished = [f.result() for f in as_completed([pool.submit(one_source, i) for i in picked])]
        for (ref, c), messages, got in sorted(finished, key=lambda x: x[0][0]):
            art = artifact_for(ref, messages, a.model, got)
            problems = records.validate(dict(records=art['records'], coverage_gaps=''), messages)['problems']
            assert not problems, f'{ref}: stored records fail validation: {problems}'
            rows = scoring_rows(art, messages)
            (folder / f'{safe(ref)}.json').write_text(json.dumps(rows, indent=1, ensure_ascii=False), encoding='utf-8')
            (folder / f'{safe(ref)}.artifact.json').write_text(json.dumps(art, indent=1, ensure_ascii=False), encoding='utf-8')
            rows_all[ref] = (c['split'], rows)
            rids += got['rids']
            report.append(dict(ref=ref, split=c['split'], windows=got['windows'], calls=len(got['calls']),
                               skipped=got['skipped'], records=len(art['records']), refused=len(art['refused']),
                               seconds=round(got['seconds'], 1)))
            print(json.dumps(report[-1]), flush=True)
        write_scoring(folder, rows_all)
        (folder / f'run-{a.split}.json').write_text(json.dumps(dict(
            model=a.model, variant=a.variant, prompt=PROMPT_VERSION, split=a.split, experiment=EXPERIMENT,
            instruction_sha256={'+'.join(k): sha(instruction(k)) for ks in VARIANTS.values() for k in ks},
            sources=report, receipt_ids=rids, dollars=round(dollars_of(rids), 4)), indent=1), encoding='utf-8')
        print(json.dumps(dict(folder=str(folder.relative_to(ROOT)), dollars=round(dollars_of(rids), 4), calls=len(rids))))


def cmd_review(a) -> None:
    """Review the stored records of a finished run folder with a second model: a new folder, <base>+review-<reviewer>,
    in the same shape, with every rejected record listed (with the reviewer's reason) in the artifact and run.json."""
    if hasattr(sys.stdout, 'reconfigure') and (getattr(sys.stdout, 'encoding', '') or '').lower().replace('_', '').replace('-', '') != 'utf8':
        sys.stdout.reconfigure(encoding='utf-8', errors=getattr(sys.stdout, 'errors', None))
    base = OUT_ROOT / a.base
    folder = OUT_ROOT / f'{a.base}+review-{a.reviewer}'
    folder.mkdir(parents=True, exist_ok=True)
    data = json.loads(CASES.read_text(encoding='utf-8'))['sources']
    picked = [(r, c) for r, c in data.items() if (base / f'{safe(r)}.artifact.json').exists()
              and (a.split == 'all' or c['split'] == a.split)]

    def one(item):
        ref, c = item
        _, messages = load_messages(ROOT / c['file'])
        art = json.loads((base / f'{safe(ref)}.artifact.json').read_text(encoding='utf-8'))
        return item, messages, art, review_source(ref, messages, art, a.reviewer, folder / 'calls')

    if calls.local(a.reviewer):
        with lock_gpu('layer_standing review ' + a.reviewer, 0, a.reviewer):
            finished = [one(item) for item in picked]
    else:
        with ThreadPoolExecutor(a.workers) as pool:
            finished = [f.result() for f in as_completed([pool.submit(one, i) for i in picked])]
    rows_all, report, rids = {}, [], []
    for (ref, c), messages, art, got in sorted(finished, key=lambda x: x[0][0]):
        out = apply_review(art, messages, got, a.reviewer)
        extra_n = len(out['records']) - sum(1 for r in out['records'] if r['key'] in {k['key'] for k in got['kept']})
        problems = records.validate(dict(records=out['records'], coverage_gaps=''), messages)['problems']
        assert not problems, f'{ref}: stored records fail validation: {problems}'
        rows = scoring_rows(out, messages)
        (folder / f'{safe(ref)}.json').write_text(json.dumps(rows, indent=1, ensure_ascii=False), encoding='utf-8')
        (folder / f'{safe(ref)}.artifact.json').write_text(json.dumps(out, indent=1, ensure_ascii=False), encoding='utf-8')
        rows_all[ref] = (c['split'], rows)
        rids += got['rids']
        report.append(dict(ref=ref, split=c['split'], before=len(art['records']), rejected=len(got['rejected']),
                           added=extra_n, refused_additions=len(out['refused']) - len(art['refused']),
                           after=len(out['records'])))
        print(json.dumps(report[-1]), flush=True)
    write_scoring(folder, rows_all)
    (folder / f'run-{a.split}.json').write_text(json.dumps(dict(
        base=a.base, reviewer=a.reviewer, prompt=PROMPT_VERSION, split=a.split, experiment=EXPERIMENT,
        review_instruction_sha256=sha(review_instruction()), sources=report, receipt_ids=rids,
        dollars=round(dollars_of(rids), 4)), indent=1), encoding='utf-8')
    print(json.dumps(dict(folder=str(folder.relative_to(ROOT)), dollars=round(dollars_of(rids), 4), calls=len(rids))))


def cmd_stage(a) -> None:
    """The pipeline entry: one source's prepared messages in, DIR/standing/<source>/accepted.json out. Skipped when
    accepted.json is there, so a resumed run never pays twice."""
    if hasattr(sys.stdout, 'reconfigure') and (getattr(sys.stdout, 'encoding', '') or '').lower().replace('_', '').replace('-', '') != 'utf8':
        sys.stdout.reconfigure(encoding='utf-8', errors=getattr(sys.stdout, 'errors', None))
    _, messages = load_messages(a.messages)
    pin = prep.prepared_pin(a.messages, a.ref, messages)
    # The pipeline's folder name for the source (wary.extract.ingest name(): 80 characters), which combine_layers reads.
    # safe() keeps 120 for the experiment folders; at 120 every Codex ref (over 80) was written where combine never
    # looked, and the source failed "combined artifact lacks the standing layer" (nightly test run, 2026-11-03).
    out = a.run / LAYER / safe(a.ref)[:80]
    context = prep.entity_context(a.ref, messages)
    if (out / 'accepted.json').exists():
        previous = json.loads((out / 'accepted.json').read_text(encoding='utf-8'))
        if previous.get('source_pin') != pin:
            raise ValueError('standing layer checkpoint differs from prepared source; use a new run')
        if re.search(r'window \d+ not read \(', previous.get('coverage_gaps') or ''):
            raise ValueError('Standing checkpoint contains unread windows; retain it as incomplete evidence and use a new run')
        prep.check_entity_artifact(previous, context)
        previous = records.refresh_graphability(out / 'accepted.json', messages)
        print(json.dumps(dict(status='standing_extracted', ref=a.ref, records=len(previous['records']),
                              refused=len(previous.get('refused', [])), skipped=True)))
        return
    from wary.extract import gpu
    with (gpu.inference_owner(owner.local_llm_api_base(a.model), f'layer_standing stage {a.model}') if calls.local(a.model) else contextlib.nullcontext()):
        got = run_source(a.ref, messages, a.model, a.variant, a.workers, out / 'calls')
    art = artifact_for(a.ref, messages, a.model, got)
    out.mkdir(parents=True, exist_ok=True)
    prep.pin_entity_context(out, context)
    (out / 'messages.json').write_text(a.messages.read_text(encoding='utf-8'), encoding='utf-8')
    (out / 'records.json').write_text(json.dumps(art, indent=1, ensure_ascii=False), encoding='utf-8')  # before review
    coverage = dict(status='incomplete' if got['skipped'] else 'complete',
                    windows=got['windows'], completed_calls=got['calls'], skipped=got['skipped'])
    (out / 'window-coverage.json').write_text(json.dumps(coverage, indent=1, ensure_ascii=False), encoding='utf-8')
    if got['skipped']:
        # Successful exact-request caches and raw failed replies remain available,
        # but a partial reading must never become this source's accepted layer.
        raise RuntimeError('Standing extraction has unread windows; source remains incomplete. See window-coverage.json')
    rejected = 0
    if a.reviewer and a.reviewer != 'none':
        with (gpu.inference_owner(owner.local_llm_api_base(a.reviewer), f'layer_standing review {a.reviewer}') if calls.local(a.reviewer) else contextlib.nullcontext()):
            review = review_source(a.ref, messages, art, a.reviewer, out / 'calls')
        art = apply_review(art, messages, review, a.reviewer)
        rejected = len(art['rejected_by_review'])
        # What the reviewer rejected, where review_queue.from_run / from_review read it.
        (out / 'meta.json').write_text(json.dumps(dict(ref=a.ref, layer=LAYER, contract=CONTRACT, model=a.model,
                                                       variant=a.variant, prompt=PROMPT_VERSION), indent=1), encoding='utf-8')
        (out / 'review-edits.json').write_text(json.dumps(review_edits(art, review['rids']), indent=1, ensure_ascii=False),
                                               encoding='utf-8')
    else:
        # records.project stores each record's review as wary_review, and every record must say: with no review call these
        # say so, in the words the open layer uses.
        art = dict(art, records=[dict(r, review='code-checked, not reviewed') for r in art['records']])
    art['source_pin'] = pin
    art = records.apply_graphability(art, messages)
    problems = records.validate(dict(records=art['records'], coverage_gaps=''), messages)['problems']
    assert not problems, f"{a.ref}: stored records fail validation: {problems}"
    (out / 'accepted.json').write_text(json.dumps(art, indent=1, ensure_ascii=False), encoding='utf-8')
    from wary.graph import review_queue
    review_queue.from_refused(out / 'accepted.json')
    print(json.dumps(dict(status='standing_extracted', ref=a.ref, records=len(art['records']),
                          refused=len(art['refused']), rejected_by_review=rejected, skipped=bool(got['skipped']))))


# Default per-layer configuration (not read from WARY_EXTRACT_MODEL, which targets core record extractors):
#   WARY_STANDING_MODEL        extraction model (a configured cloud or local model ID)
#   WARY_STANDING_VARIANT      split (one call per kind per window) or one (all three kinds in one call)
#   WARY_STANDING_REVIEWER     a model id, or none for no review call
DEFAULT_MODEL = owner.role_model('standing', 'STANDING_MODEL', owner.DEFAULT_API_MODEL)
DEFAULT_VARIANT = owner.env('STANDING_VARIANT', 'one')
DEFAULT_REVIEWER = owner.env('STANDING_REVIEWER', 'none')


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest='cmd', required=True)
    r = sub.add_parser('run')
    r.add_argument('--model', default=DEFAULT_MODEL)
    r.add_argument('--variant', choices=sorted(VARIANTS), default=DEFAULT_VARIANT)
    r.add_argument('--split', choices=('dev', 'test', 'all'), default='dev')
    r.add_argument('--ref', nargs='*')
    r.add_argument('--tag', default='')
    r.add_argument('--workers', type=int, default=4)
    r.add_argument('--gpu-wait', type=float, default=0, help='minutes to wait for the GPU lock (local only)')
    v = sub.add_parser('review')
    v.add_argument('base', help='a finished run folder name under standing/')
    v.add_argument('--reviewer', default=owner.role_model('standing', 'STANDING_REVIEWER', owner.DEFAULT_API_MODEL))
    v.add_argument('--split', choices=('dev', 'test', 'all'), default='dev')
    v.add_argument('--workers', type=int, default=5)
    s = sub.add_parser('stage')
    s.add_argument('ref')
    s.add_argument('messages', type=Path)
    s.add_argument('--run', type=Path, required=True)
    s.add_argument('--model', default=DEFAULT_MODEL)
    s.add_argument('--variant', choices=sorted(VARIANTS), default=DEFAULT_VARIANT)
    s.add_argument('--workers', type=int, default=4)
    s.add_argument('--reviewer', default=DEFAULT_REVIEWER, help="a model id, or 'none' for no review call")
    args = p.parse_args()
    if args.cmd != 'stage':
        {'run': cmd_run, 'review': cmd_review}[args.cmd](args)
    else:
        from wary.extract import calls
        from wary.extract import prepare
        try:
            cmd_stage(args)
        except calls.BudgetStop as stop:  # typed for wary.extract.ingest, not found in the traceback's words
            prepare.fail('budget', str(stop))
