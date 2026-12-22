"""Open layer: unfinished thinking as wary-record records (QUESTION, OPTION, HYPOTHESIS, PROPOSAL, INTERPRETATION, COMMITMENT).

    python -m wary.extract.layer_open run --model gpt-4.1 --variant wide --split dev|test|all [--ref PREFIX ...]
    python -m wary.extract.layer_open stage REF MESSAGES_JSON --run DIR
    python -m wary.extract.layer_open merge COMBINED ACCEPTED MESSAGES_JSON
    python -m wary.extract.layer_open prompt [--variant wide]
"""
import argparse
import contextlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner

ROOT = owner.ROOT
# principles_extract reads this at import when a ledger is named; the cap that binds is the dollar one
if not owner.env('BUDGET_CALLS'):
    os.environ['WARY_BUDGET_CALLS'] = '2000'
from wary.extract import calls
from wary.extract import contract_extract as ce
from wary.extract import prepare as prep

_OWNER = owner.owner_name()
records = ce.records
RUN = Path(owner.env('OPEN_DIR') or (ROOT / 'data/state/open'))
CASES = Path(owner.env('OPEN_CASES') or (RUN / 'cases.json'))
EXPERIMENT = 'wary-kinds-open'
MAX_OUTPUT = 24000

KINDS = ['QUESTION']
LEGACY_WIDE_KINDS = ['QUESTION', 'OPTION', 'HYPOTHESIS', 'PROPOSAL', 'INTERPRETATION', 'COMMITMENT']

# --- the instruction -------------------------------------------------------------------------------------------

PROMPT_VERSION = 'v7-eli5-pruned'

HEAD_MANY = f"""Read {_OWNER}'s numbered turns (assistant turns are context only) and pull out {_OWNER}'s open thinking across the kinds below. Decisions, corrections, principles, and standing requirements belong to other passes. Record what {_OWNER} says as {_OWNER} says it; if you decline or doubt a reading, note its message number in coverage_gaps."""

HEAD_ONE = """Read {owner}'s numbered turns (assistant turns are context only; never cite them) and pull out {what}. Skip decisions, corrections, principles, and standing requirements (other passes handle those). If nothing fits, return {{"records": [], "coverage_gaps": ""}}."""

WHAT = dict(QUESTION=f"what {_OWNER} asks", OPTION=f"the alternatives {_OWNER} weighs", HYPOTHESIS=f"what {_OWNER} suspects, fears or guesses",
            PROPOSAL=f"what {_OWNER} floats", INTERPRETATION=f"how {_OWNER} reads things and people",
            COMMITMENT=f"what {_OWNER} says they will do")

KIND_RULES = dict(
    QUESTION=f"""- QUESTION: something {_OWNER} asks to find out, check, verify, or get judgment on (including short follow-ups like "What do you think?" or "Like it?"). Record what was asked, not the answer. Skip pure task commands ("draw it", "rewrite this") and jokes. Stance open.""",
    OPTION=f"""- OPTION: an alternative {_OWNER} raises or weighs against another: a candidate named, an either/or ("X or Y",
  "X vs Y"), "should I look at...", "what about...", "I could...", a version being compared, a path {_OWNER} says they may or may
  not take. It competes with something else on the table, named or implied. A question about whether one thing is right,
  big enough or stable is not an option, and neither is a preference or a filter stated ("not X because I want Y").
  Consideration is not selection: a choice made belongs to the decision pass.
  If set aside or put off by {_OWNER}, use stance rejected or deferred and give the reason; otherwise open.""",
    HYPOTHESIS=f"""- HYPOTHESIS: {_OWNER}'s tentative explanation, suspicion, worry, expectation or guess about how things are, will be or came
  to be ("might", "maybe", "perhaps", "my concern is", "my sense is", "I heard", a question that voices a suspicion such as
  "did X change this?"). Keep it tentative in the statement and keep it {_OWNER}'s reading: a reading of another person's
  motive, feeling or background is never a fact about that person. A question that only asks the assistant what something
  is, or whether its plan is sound, is a question and not a hypothesis. A settled belief, a flat assertion and a reading
  stated plainly are not hypotheses, and "I think" is conviction as often as doubt: record it only when the words or
  the moment show uncertainty. Stance stated.""",
    PROPOSAL=f"""- PROPOSAL: a suggestion or plan {_OWNER} puts forward that nobody has settled: "I'm thinking...", "I was
  thinking...", a list of names or wording offered, how {_OWNER} would run something, a question to ask someone else.
  Not a request for a task, not what {_OWNER} says they will do or have settled (an intention owned is a decision,
  recorded elsewhere), and not text pasted or drafted for a deliverable. Only {_OWNER}'s own: an assistant's proposal is not
  recorded here. Stance proposed.""")

# A layer is one call: its kinds and, where a kind's rule is narrowed for it, the rule it gets instead.
RULE_OWN = f"""- PROPOSAL: a suggestion or plan {_OWNER} puts forward that nobody has settled: "I'm thinking...", "I was
  thinking...", a list of names or wording offered, how {_OWNER} would run something, a question to ask someone else. Not
  a request for a task, and not what {_OWNER} says they will do or have settled (an intention owned is a decision, recorded
  elsewhere). Only {_OWNER}'s own: an assistant's proposal is recorded by a separate pass. Stance proposed."""
RULE_ENGAGED = f"""- PROPOSAL (by the assistant): a proposal the assistant made that {_OWNER}'s very next reply was about, without adopting or
  rejecting it: {_OWNER} asked about it, objected to part of it, built on it or answered it with something else. The assistant is
  the actor and the quote is the assistant's own proposal; cite {_OWNER}'s reply as evidence too. A proposal {_OWNER} adopts or
  rejects is a decision, recorded elsewhere; one {_OWNER}'s reply ignores, or an assistant's answer to a question, is not a
  proposal. Stance proposed."""
# Extra kinds from the archive spec; measured as extra layers.
EXPERIMENTAL = dict(
    INTERPRETATION=f"""- INTERPRETATION: {_OWNER}'s reading of what something or someone is, means or is like: what a document, answer or
  someone's words signal, the character of a place or group, why something is so. It is {_OWNER}'s reading in their words, never a
  fact about the thing or person. Not a question, a plan or a guess. Stance stated.""",
    COMMITMENT=f"""- COMMITMENT: what {_OWNER} explicitly commits to do, with its conditions: an intended action or plan owned ("I'll
  start with...", "when the lease ends, we're relocating..."), including a willingness stated. Stance stated.""")
STANCE = dict(QUESTION='open', OPTION=f'open (rejected or deferred only when {_OWNER} sets it aside)', HYPOTHESIS='stated',
              PROPOSAL='proposed', INTERPRETATION='stated', COMMITMENT='stated')

COMMON = f"""Keep each record's stated reason with it. Keep tentative wording tentative and keep {_OWNER}'s qualifiers. Cite original
message numbers."""

LAYER_TABLE = dict(
    open=dict(kinds=KINDS),
    question=dict(kinds=['QUESTION']), option=dict(kinds=['OPTION']), hypothesis=dict(kinds=['HYPOTHESIS']),
    proposal=dict(kinds=['PROPOSAL']),
    own=dict(kinds=['PROPOSAL']),
    engaged=dict(kinds=['PROPOSAL'], rules=dict(PROPOSAL=RULE_ENGAGED)),
    interp=dict(kinds=['INTERPRETATION']), commit=dict(kinds=['COMMITMENT']),
    open5=dict(kinds=LEGACY_WIDE_KINDS[:5]),
    ask=dict(kinds=['QUESTION', 'OPTION']), think=dict(kinds=['HYPOTHESIS', 'PROPOSAL', 'INTERPRETATION', 'COMMITMENT']),
    wide=dict(kinds=LEGACY_WIDE_KINDS))
# A variant is the layers a source goes through, each its own call (per window of a long source):
# 'question' / 'one' runs the pruned QUESTION layer (0.965 Firm F1 locally; STATUS moved to PROJECT lens,
# COMMITMENT moved to standing, INTERPRETATION/HYPOTHESIS/PROPOSAL pruned to raw-message backstop);
# 'ask' adds OPTION; 'wide'/'four'/'narrow' remain available for explicit opt-in or replay.
VARIANTS = dict(
    question=['question'],
    one=['open'], four=['question', 'option', 'hypothesis', 'proposal'],
    narrow=['question', 'option', 'hypothesis', 'own', 'engaged'], extra=['interp', 'commit'], five=['open5'], wide=['wide'],
    two=['ask', 'think'], narrow6=['question', 'option', 'hypothesis', 'own', 'interp', 'commit'])


def kinds_of(layer):
    return LAYER_TABLE[layer]['kinds']


def allow_experimental(variant):
    """Experiments only: let records.validate take INTERPRETATION and COMMITMENT for this process."""
    missing = {k for layer in VARIANTS[variant] for k in kinds_of(layer)} - set(records.KINDS)
    if missing:
        records.KINDS = tuple(records.KINDS) + tuple(sorted(missing))


def fields(kinds):
    """The contract's field text with this layer's kind, stance and adoption lines."""
    text = ce.CONTRACT
    text = text.replace(text[text.index('- kind:'):text.index('- actor_role:')],
                        f"- kind: {', '.join(kinds)}, as defined above.\n")
    text = text.replace(text[text.index('- stance:'):text.index('- adoption:')],
                        '- stance: ' + '; '.join(f'{k} {STANCE[k]}' for k in kinds) + '.\n')
    text = text.replace(text[text.index('- adoption:'):text.index('- subject and subject_type:')],
                        "- adoption: always empty; an adopted or rejected proposal belongs to the decision pass.\n")
    names = [k.lower() for k in kinds]
    return text.replace('Return one record per coherent statement.', 'Return one record per ' + (
        ', '.join(names[:-1]) + ' or ' + names[-1] if len(names) > 1 else names[0]) + '.')


def rules():
    """The contract's evidence rules for this layer: adoption is not recorded here, and a proposal never answered
    is recorded only when the owner engaged with it (PROPOSAL above)."""
    gone = (f'- Record substantive proposals {_OWNER} never answered', f'- When {_OWNER} adopts, rejects or defers what someone else wrote')
    lines, skip = [], False
    for line in ce.EVIDENCE.split('\n'):
        if line.startswith('- '):
            skip = line.startswith(gone)
        if not skip:
            lines.append(line)
    text = '\n'.join(lines)
    swap = "keeps its own author; record the owner's\n  response to it as adoption."
    assert swap in text, 'contract evidence wording moved'
    return text.replace(swap, f'keeps its own author; record only what {_OWNER} explicitly says about it.')


RULES = rules()


def instruction(layer):
    """The instruction of a layer (a name in LAYER_TABLE)."""
    kinds, over = kinds_of(layer), LAYER_TABLE[layer].get('rules', {})
    known = {**KIND_RULES, **EXPERIMENTAL}
    head = HEAD_MANY if len(kinds) > 1 else HEAD_ONE.format(owner=_OWNER, what=WHAT[kinds[0]])
    return '\n'.join([head, *[over.get(k, known[k]) for k in kinds], COMMON, fields(kinds), RULES])


def schema(kinds):
    s = json.loads(json.dumps(ce.SCHEMA))
    s['properties']['records']['items']['properties']['kind']['enum'] = list(kinds)
    return s


REVIEW_NOTE = """
This is the open layer: kinds QUESTION, OPTION, HYPOTHESIS and PROPOSAL, all {owner}'s own{extra}. Decisions, corrections
and principles belong to other passes: reject a record that is really one of those. Keep tentative wording tentative and
each stated reason with its record. A question that only has the assistant do a task, a flat assertion or a settled
belief is not a record. A record's statement is the extractor's readable summary, not {owner}'s words: fix it only when it
misstates or overreaches the source; the quotes belong in evidence."""
EXTRA_NOTE = dict(INTERPRETATION=f"""INTERPRETATION is {_OWNER}'s reading of what something or someone is, means or is like""",
                  COMMITMENT=f"""COMMITMENT is what {_OWNER} commits to do, with its conditions""")


def review_note(layer):
    """The review prompt's layer note, naming the kinds this layer extracts (the contract kinds first)."""
    more = [EXTRA_NOTE[k] for k in kinds_of(layer) if k in EXTRA_NOTE]
    return REVIEW_NOTE.format(owner=_OWNER, extra=(' (and, in this layer, ' + '; '.join(more) + ')') if more else '')


def register(variant='one'):
    """Put this variant's layers into principles_extract's tables (and review_extract when installed)."""
    from wary.extract import principles_extract as pe
    try:
        rx = owner.load_optional_extension('review_extract')
    except ImportError:
        rx = None
    for name in VARIANTS[variant]:
        pe.LAYERS[name] = dict(instruction=instruction(name), kinds=list(kinds_of(name)))
        if rx is not None:
            rx.LAYER_NOTE[name] = review_note(name)
    return rx


# --- sources ---------------------------------------------------------------------------------------------------

def name_of(ref):
    return re.sub(r'[^A-Za-z0-9._-]', '_', ref)[:80]


def load_cases():
    return json.loads(CASES.read_text(encoding='utf-8'))['sources']


def load_messages(ref, entry):
    doc = json.loads((ROOT / entry['file']).read_text(encoding='utf-8'))
    return [dict(m, at=datetime.fromisoformat(m['at'])) for m in doc['messages']], doc


RUN_WINDOW = None  # run --window: characters per window for a cloud model (window-size comparison, 2026-11-03); None is prepare.WINDOW


def windows(messages, size=None):
    """Consecutive message runs of about `size` characters (prepare.windows' rule); default prepare.WINDOW (300k)."""
    from wary.extract import prepare
    return prepare.windows(messages, prepare.WINDOW if size is None else size)


def key_parts(prefix, i):
    return f'{prefix}{i}'


# --- calls -----------------------------------------------------------------------------------------------------

def setup_budget(experiment=None):
    global EXPERIMENT
    EXPERIMENT = experiment or EXPERIMENT
    if not owner.env('LEDGER'):
        os.environ['WARY_LEDGER'] = str(RUN / 'budget.jsonl')
    if not owner.env('BUDGET_DOLLARS'):
        os.environ['WARY_BUDGET_DOLLARS'] = '8'
    RUN.mkdir(parents=True, exist_ok=True)
    return calls


LOCAL_MAX_OUTPUT = 16_384


def render(messages, layer='question'):
    """Owner turns numbered with compacted assistant context for pruned owner-only layers; full dual floor for engaged/legacy."""
    if layer in ('open', 'question', 'ask'):
        from wary.extract import floor_spans
        return floor_spans.render_gated(messages, owner_only=True, compact_assistant=True)
    return ce.render(messages, [], numbered=True)


def call_model(instr, text, sch, schema_name, tags, model, effort=None, max_output=MAX_OUTPUT, checkpoint=None, note=None):
    """Log one call in this layer's experiment and ledger lane. For a local model, the caller holds the GPU."""
    local = calls.local(model)
    return calls.call(instr, text, sch, schema_name, tags, LOCAL_MAX_OUTPUT if local else max_output, model, experiment=EXPERIMENT,
                      lane='open', effort=effort, checkpoint=checkpoint, note=note)


def extract_call(instr, kinds, text, tags, model, effort=None, checkpoint=None, note=None, response_schema=None):
    return call_model(instr, text, response_schema or schema(kinds), 'records', tags, model, effort, checkpoint=checkpoint, note=note)


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding='utf-8')


def run_window(ref, entry, part, layer, model, tag, effort, out, windex, wtotal, review, run_dir=None, calls_dir=None,
               full_messages=None):
    """One layer over one window of one source: the pipeline-shaped run directory, then optionally one review call.
    calls_dir: where each call's response is kept by its exact request (wary/extract/calls.py), so a resumed stage asks only
    the windows it has no answer for (2026-11-03: every window was asked again)."""
    from wary.extract import calls
    kinds = kinds_of(layer)
    instr = instruction(layer)
    text = render(part, layer)
    context = prep.entity_context(ref, full_messages if full_messages is not None else part)
    instr, text, response_schema = prep.entity_request(ref, part, instr, text, schema(kinds), context)
    run_dir = run_dir or out / 'artifacts' / name_of(ref) / layer / f'w{windex}'
    tags = dict(kind='open_layer', ref=ref, layer=layer, window=f'{windex}/{wtotal}', variant=tag, prompt=PROMPT_VERSION,
                split=entry['split'],
                kinds=','.join(kinds))
    checkpoint = calls_dir / f'{calls.key(model, instr, text, response_schema, effort)}.json' if calls_dir else None
    request_args = dict(response_schema=response_schema)
    parsed, rid = extract_call(instr, kinds, text, dict(tags, stage='extract'), model, effort, checkpoint,
                               dict(ref=ref, layer=layer, window=windex), **request_args)
    msgs = [dict(m, at=m['at'].isoformat()) for m in part]
    write_json(run_dir / 'messages.json', msgs)
    if context is not None:
        prep.pin_entity_context(run_dir, context)
        write_json(run_dir / 'records.model.json', parsed)
    from wary.extract.evidence_spans import record_output
    parsed = prep.decorate_entity_output(record_output(parsed, part), context)
    write_json(run_dir / 'request.json', dict(model=model, instructions=instr, input=text, effort=effort,
                                              schema=response_schema, note='the exact request is in receipt ' + rid))
    write_json(run_dir / 'records.json', parsed)
    report = records.validate(parsed, msgs)
    write_json(run_dir / 'validation.json', report)
    write_json(run_dir / 'meta.json', dict(
        ref=ref, source_sha256=entry.get('source_sha256'), contract=ce.CONTRACT_VERSION, model=model, layer=layer,
        instruction_sha256=ce.sha(instr), schema_sha256=ce.sha(json.dumps(response_schema, sort_keys=True)),
        declared_gaps=[], messages=len(part), window=f'{windex}/{wtotal}', target=f"{layer}: {', '.join(kinds)} only"))
    write_json(run_dir / 'run.json', dict(receipt_id=rid, status='FINISHED', problems=len(report['problems']),
                                          flags=len(report['flags'])))
    result = dict(run_dir=run_dir, raw=parsed, problems=report['problems'], receipts=[rid], reviewed=None)
    if review:
        result['reviewed'], extra = review_window(run_dir, layer, model_for_review(review), tags)
        result['receipts'].append(extra)
    return result


def model_for_review(review):
    return review if isinstance(review, str) else owner.role_model('open', default=owner.DEFAULT_API_MODEL)


def review_window(run_dir, layer, model, tags):
    """The pipeline's own review prompt (review_extract.build), sent as one logged call at high effort; each edit is
    checked by review_extract.check, then applied with records.accept on a scratch copy (never the review queue)."""
    try:
        rx = owner.load_optional_extension('review_extract')
    except ImportError as exc:
        raise RuntimeError('review_extract is not installed; automated review is unavailable') from exc
    body, meta, messages, raw = rx.build(run_dir)
    blocks = body['input'][0]['content']
    instr, text = blocks[0]['text'], blocks[1]['text']
    parsed, rid = call_model(instr, text, rx.schema(layer), 'review_edits', dict(tags, stage='review'), model, effort='high',
                             max_output=32000)
    kept, held = rx.check(parsed['edits'], raw, messages)
    edits = dict(reviewer=f'automated review, {model}, layer_open (receipt {rid})', receipt_id=rid, edits=kept,
                 unsure=parsed['unsure'] + held)
    write_json(run_dir / 'review-edits.json', edits)
    scratch = ROOT / 'data/scratch/ingest-tmp'
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch, ignore_cleanup_errors=True) as tmp:
        copy = Path(tmp) / run_dir.name
        shutil.copytree(run_dir, copy, ignore=shutil.ignore_patterns('accepted.json'))
        try:
            accepted = records.accept(copy)
            ok = dict(ok=True)
        except Exception as exc:  # noqa: BLE001 - surfaced in the file, never swallowed
            accepted, ok = None, dict(ok=False, error=f'{type(exc).__name__}: {exc}')
    write_json(run_dir / 'review-result.json', dict(receipt_id=rid, held=len(held), edits=len(kept), accept=ok,
                                                    unsure=parsed['unsure'], held_edits=held))
    if accepted is None:  # a review that cannot be applied leaves the raw records, and says so
        return None, rid
    write_json(run_dir / 'accepted.json', accepted)
    return accepted['records'], rid


def merge_records(parts):
    """Records of several layers and windows as one list; keys renumbered in order, changes renamed alike. Identity
    never rests on these keys (it anchors on the cited span), so a renumbering moves nothing."""
    out = []
    for recs in parts:
        rename = {r['key']: f'K{len(out) + i + 1}' for i, r in enumerate(recs)}
        out += [dict(r, key=rename[r['key']], changes=[dict(c, key=rename[c['key']]) for c in r.get('changes', [])
                                                       if c['key'] in rename]) for r in recs]
    return out


def score_rows(ref, recs, messages):
    """One row per record: the native id of its primary message (user's earliest cited message; an assistant proposal
    engaged with keeps the assistant's) and the quote cited there. Nothing numbered by this process."""
    by_n = {m['n']: m for m in messages}
    rows = []
    for r in recs:
        cited = sorted(r['evidence'], key=lambda e: e['message'])
        mine = [e for e in cited if by_n[e['message']]['role'] == 'user']
        first = (mine or cited)[0] if owner.is_owner_role(r['actor_role']) else cited[0]
        text = by_n[first['message']]['text']
        # a quote the model joined from excerpts with "..." scores as its first excerpt, an exact span of the message
        spaced = records.spaced(text)  # one character for one, so an offset in it is an offset in the message
        found = [(spaced.index(x), len(x)) for x in records.exact_parts(first['quote']) if x in spaced]
        rows.append(dict(ref=ref, message_id=by_n[first['message']]['id'], kind=r['kind'],
                         quote=text[found[0][0]:found[0][0] + found[0][1]] if found else first['quote']))
    return rows


def run_source(ref, entry, model, variant, effort, review, out, tag):
    messages, doc = load_messages(ref, entry)
    parts = windows(messages, owner.local_window_chars(48_000) if calls.local(model) else RUN_WINDOW)
    parts = [p for p in parts if any(m['role'] == 'user' for m in p)]
    layers = VARIANTS[variant]
    jobs = [(layer, i + 1, part) for i, part in enumerate(parts) for layer in layers]
    results, failed = [], []
    for layer, i, part in jobs:
        try:
            results.append(run_window(ref, entry, part, layer, model, tag, effort, out, i, len(parts), review,
                                      full_messages=messages))
        except Exception as exc:  # noqa: BLE001 - a window that fails is surfaced with its cause, not hidden
            if isinstance(exc, calls.BudgetStop):
                raise
            failed.append(dict(layer=layer, window=i, error=f'{type(exc).__name__}: {exc}'[:400]))
            write_json(out / 'artifacts' / name_of(ref) / layer / f'w{i}' / 'failed.json', failed[-1])
            if len(failed) >= 3 and failed[-3]['window'] >= i - 2:  # repeated failures stop the source
                raise RuntimeError(f'{ref}: {len(failed)} windows failed, stopping: {failed[-1]["error"]}') from exc
    final, problems = [], []
    for r in results:
        recs = r['reviewed'] if r['reviewed'] is not None else r['raw']['records']
        final.append(recs)
        problems += r['problems']
    merged = merge_records(final)
    rows = score_rows(ref, merged, messages)
    write_json(out / f'{name_of(ref)}.json', rows)
    write_json(out / 'artifacts' / name_of(ref) / 'summary.json', dict(
        ref=ref, split=entry['split'], windows=len(parts), layers=list(layers), records=len(merged),
        problems=problems, failed_windows=failed, receipts=[x for r in results for x in r['receipts']],
        review_applied=[r['reviewed'] is not None for r in results] if review else None))
    return dict(ref=ref, split=entry['split'], records=len(merged), problems=len(problems), failed_windows=len(failed))


def rebuild(out, cases):
    """The scoring files of a finished run again from its stored records (no model call): accepted.json where a review
    was applied, else the raw records."""
    for ref, entry in cases.items():
        base = out / 'artifacts' / name_of(ref)
        if not base.exists():
            continue
        messages, _ = load_messages(ref, entry)
        parts = []
        for window in sorted(base.glob('*/w*'), key=lambda d: (d.name, d.parent.name)):
            accepted, raw = window / 'accepted.json', window / 'records.json'
            if not accepted.exists() and not raw.exists():  # a window that failed (failed.json says why)
                continue
            parts.append(json.loads((accepted if accepted.exists() else raw).read_text(encoding='utf-8'))['records'])
        write_json(out / f'{name_of(ref)}.json', score_rows(ref, merge_records(parts), messages))
    combine_split(out, cases)


def reaccept_tag(tag, cases):
    """Apply the stored review edits of a reviewed run again (no model call): used after a fix to how edits are applied."""
    out = RUN / tag
    scratch = ROOT / 'data/scratch/ingest-tmp'
    scratch.mkdir(parents=True, exist_ok=True)
    for window in sorted((out / 'artifacts').glob('*/*/w*')):
        result = json.loads((window / 'review-result.json').read_text(encoding='utf-8'))
        (window / 'accepted.json').unlink(missing_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch, ignore_cleanup_errors=True) as tmp:
            copy = Path(tmp) / window.name
            shutil.copytree(window, copy, ignore=shutil.ignore_patterns('accepted.json'))
            try:
                accepted = records.accept(copy)
                result['accept'] = dict(ok=True)
            except Exception as exc:  # noqa: BLE001 - surfaced in the file
                accepted, result['accept'] = None, dict(ok=False, error=f'{type(exc).__name__}: {exc}')
        if accepted is not None:
            write_json(window / 'accepted.json', accepted)
        write_json(window / 'review-result.json', result)
        print(window.parent.parent.name[-12:], window.name, result['accept'])
    rebuild(out, cases)


def review_tag(src, review_model, cases, workers=4, split='dev'):
    """Review a finished run's stored extractions (no extraction call): the run is copied to <tag>-review, each window
    of each layer gets one review call (review_extract's prompt, high effort), and the scoring files are rebuilt from
    what the review left."""
    out = src.with_name(src.name + '-review')
    if out.exists():
        raise SystemExit(f'{out} exists')
    wanted = {name_of(r) for r, e in cases.items() if split == 'all' or e['split'] == split}
    shutil.copytree(src / 'artifacts', out / 'artifacts', ignore=lambda d, names: [
        n for n in names if Path(d).name == 'artifacts' and n not in wanted])
    jobs = []
    for window in sorted((out / 'artifacts').glob('*/*/w*')):
        ref = next(r for r in cases if name_of(r) == window.parent.parent.name)
        jobs.append((window, window.parent.name, dict(kind='open_layer', ref=ref, layer=window.parent.name,
                                                      window=window.name, variant=out.name, prompt=PROMPT_VERSION,
                                                      split=cases[ref]['split'])))
    done, failures = [], []

    def one(window, layer, tags):
        try:
            review_window(window, layer, review_model, tags)
            done.append(window.parent.parent.name + '/' + window.name)
        except Exception as exc:  # noqa: BLE001 - surfaced, never swallowed
            failure = dict(window=str(window), error=f'{type(exc).__name__}: {exc}'[:500])
            failures.append(failure)
            print(json.dumps(failure), flush=True)

    if calls.local(review_model):
        with acquire_gpu('layer_open review ' + review_model, review_model):
            for job in jobs:
                one(*job)
    else:
        with ThreadPoolExecutor(workers) as pool:
            for future in as_completed([pool.submit(one, *job) for job in jobs]):
                future.result()
    rebuild(out, cases)
    write_json(out / f"run-summary-{datetime.now().strftime('%H%M%S')}.json",
               dict(tag=out.name, source=src.name, review_model=review_model, reviewed=len(done), failures=failures))
    return len(failures)


def combine_split(out, cases):
    for split in ('dev', 'test'):
        rows = []
        for ref, entry in cases.items():
            p = out / f'{name_of(ref)}.json'
            if entry['split'] == split and p.exists():
                rows += json.loads(p.read_text(encoding='utf-8'))
        if rows:
            write_json(out / f'{split}.json', rows)


# --- the pipeline stage -----------------------------------------------------------------------------------------
# Open layer writes DIR/open/<source>/accepted.json in the standard accept shape, then merge() puts its records
# into the source's combined artifact. STAGE_MODEL / STAGE_VARIANT / STAGE_REVIEW govern this stage independently.
STAGE_MODEL = owner.role_model('open', 'OPEN_MODEL', owner.DEFAULT_API_MODEL)
STAGE_VARIANT = owner.env('OPEN_VARIANT', 'question')
STAGE_REVIEW = owner.env('OPEN_REVIEW') or None


def accept_window(run_dir, reviewed):
    """records.accept for one window's run directory. A record that fails validation on its own is refused and listed
    (records.refused.json), never dropped silently and never stored; the rest go through accept unchanged. Without a
    review call the accepted records say so (review: 'code-checked, not reviewed', the words the links, world_state and project_context modules use), not 'accepted'."""
    msgs = json.loads((run_dir / 'messages.json').read_text(encoding='utf-8'))
    raw = json.loads((run_dir / 'records.json').read_text(encoding='utf-8'))
    refused = []
    if not (run_dir / 'accepted.json').exists():
        keep = []
        for original in raw['records']:
            r = json.loads(json.dumps(original))  # preserve the exact raw response before evidence repair
            records.repair_record_quotes(r, msgs)
            found = records.validate(dict(records=[dict(r, changes=[])], coverage_gaps=''), msgs)['problems']
            (refused if found else keep).append(dict(r, problems=found[0]['problems']) if found else r)
        write_json(run_dir / 'records.raw.json', raw)
        write_json(run_dir / 'records.json', dict(raw, records=keep))
        write_json(run_dir / 'records.refused.json', refused)
        if (run_dir / 'review-edits.json').exists():  # a review whose edits could not be applied: kept aside, records unreviewed
            (run_dir / 'review-edits.json').replace(run_dir / 'review-edits.not-applied.json')
        write_json(run_dir / 'review-edits.json', dict(reviewer='none: no review call was made or its edits did not apply',
                                                       edits=[], unsure=[]))
        accepted = records.accept(run_dir)
        if not reviewed:
            accepted['records'] = [dict(r, review='code-checked, not reviewed') for r in accepted['records']]
            write_json(run_dir / 'accepted.json', accepted)
    else:  # a window accepted by an earlier run keeps the refusals it listed then (2026-11-03: a resume returned none)
        refused = json.loads((run_dir / 'records.refused.json').read_text(encoding='utf-8'))
    accepted = json.loads((run_dir / 'accepted.json').read_text(encoding='utf-8'))
    return accepted, refused


def stage(ref, messages_path, run, model=None, variant=None, review=None):
    """One source through this layer: windows, one call per layer and window, optional review, accept; one artifact."""
    model, variant = model or STAGE_MODEL, variant or STAGE_VARIANT
    review = review if review is not None else STAGE_REVIEW
    lacking = {k for layer in VARIANTS[variant] for k in kinds_of(layer)} - set(records.KINDS)
    if lacking:
        raise SystemExit(f'kinds {sorted(lacking)} are not in records.KINDS: use the one variant or add them to records.KINDS')
    out = Path(run).resolve() / 'open' / name_of(ref)
    msgs = json.loads(Path(messages_path).read_text(encoding='utf-8'))
    pin = prep.prepared_pin(messages_path, ref, msgs)
    messages = [dict(m, at=datetime.fromisoformat(m['at']) if isinstance(m['at'], str) else m['at']) for m in msgs]
    context = prep.entity_context(ref, messages)
    if (out / 'accepted.json').exists():
        previous = json.loads((out / 'accepted.json').read_text(encoding='utf-8'))
        if previous.get('source_pin') != pin:
            raise ValueError('open layer checkpoint differs from prepared source; use a new run')
        prep.check_entity_artifact(previous, context)
        previous = records.refresh_graphability(out / 'accepted.json', msgs)
        print(json.dumps(dict(ref=ref, layer='open', status='already done',
                              records=len(previous['records']), refused=len(previous.get('refused', [])))))
        return 0
    setup_budget(owner.env('EXPERIMENT'))
    register(variant)
    parts = [p for p in windows(messages, owner.local_window_chars(48_000) if calls.local(model) else None) if any(m['role'] == 'user' for m in p)]
    results, kept, refused, runs, gaps = [], [], [], [], []
    from wary.extract import gpu
    with (gpu.inference_owner(owner.local_llm_api_base(model), f'layer_open stage {model}', wait=None) if calls.local(model) else contextlib.nullcontext()):
        for i, part in enumerate(parts, 1):
            for layer in VARIANTS[variant]:
                run_dir = out / layer / f'w{i}'
                res = run_window(ref, dict(split='pipeline', source_sha256=None), part, layer, model, 'stage', None, None, i,
                                 len(parts), review, run_dir=run_dir, calls_dir=out / 'calls', full_messages=messages)
                accepted, bad = accept_window(run_dir, res['reviewed'] is not None)
                kept.append(accepted['records'])
                refused += [dict(r, layer=layer, window=i) for r in bad]
                runs += res['receipts']
                gaps.append(res['raw'].get('coverage_gaps', ''))
    merged = merge_records(kept)
    checked = records.validate(dict(records=merged, coverage_gaps=''), msgs)
    if checked['problems']:
        raise SystemExit(f"{ref}: open layer records fail validation: {checked['problems']}")
    artifact = dict(contract=ce.CONTRACT_VERSION, ref=ref, source_pin=pin, extractor=model, layer='open', variant=variant,
                    prompt_version=PROMPT_VERSION, extraction_run='+'.join(runs), flags=checked['flags'],
                    coverage_gaps=records.merge_coverage_gaps(*gaps), refused=refused, review=review, records=merged)
    context = prep.entity_context(ref, messages)
    if context is not None:
        artifact.update(entity_bindings=context['manifest'],
                        entity_manifests={context['manifest']['manifest_digest']: context['manifest']})
    artifact = records.apply_graphability(artifact, msgs)
    write_json(out / 'messages.json', msgs)
    prep.pin_entity_context(out, context)
    write_json(out / 'accepted.json', artifact)
    from wary.graph import review_queue
    review_queue.from_refused(out / 'accepted.json')
    print(json.dumps(dict(ref=ref, layer='open', model=model, variant=variant, review=review, windows=len(parts),
                          records=len(artifact['records']), refused=len(artifact['refused']), flags=len(checked['flags']),
                          coverage_gaps=bool(artifact['coverage_gaps']))))
    return 0


def merge(combined, accepted, messages_path):
    """Put this layer's accepted records into the source's combined artifact (the one artifact per source that
    records.commit projects). Keys get an O prefix (K3 becomes O3) with their changes renamed alike; the artifact's
    extraction_run and layers name this layer; validation runs again on the merged records. Run twice, it merges once."""
    base = json.loads(Path(combined).read_text(encoding='utf-8'))
    part = json.loads(Path(accepted).read_text(encoding='utf-8'))
    if not base.get('source_pin') or base['source_pin'] != part.get('source_pin'):
        raise ValueError('open and combined layers must have the same admitted dialogue and coverage')
    if part['ref'] != base['ref']:
        raise SystemExit(f"open layer is for {part['ref']}, the combined artifact for {base['ref']}")
    scope = records.graphability_scope(base, part)
    if 'open' in base.get('layers', {}):
        held_keys = {'O' + r['key'][1:] for r in part.get('refused', [])
                     if r.get('refusal_code') in records.GRAPHABILITY_REFUSALS}
        if ((scope and not base.get('graphability_group'))
                or any(r['key'] in held_keys for r in base['records'])):
            raise ValueError('open layer has new review holds; resume the source with wary ingest to rebuild the merge')
        print(json.dumps(dict(ref=base['ref'], layer='open', status='already merged')))
        return 0
    rename = {r['key']: 'O' + r['key'][1:] for r in part['records']}
    taken = {r['key'] for r in base['records']}
    if taken & set(rename.values()):
        raise SystemExit(f'open layer keys collide with the combined artifact: {sorted(taken & set(rename.values()))}')
    extra = [dict(r, key=rename[r['key']], changes=[dict(c, key=rename[c['key']]) for c in r.get('changes', [])])
             for r in part['records']]
    msgs = json.loads(Path(messages_path).read_text(encoding='utf-8'))
    merged = dict(base, records=base['records'] + extra, layers=dict(base.get('layers', {}), open=str(accepted)),
                  extraction_run=f"{base['extraction_run']}+{part['extraction_run']}",
                  coverage_gaps=records.merge_coverage_gaps(base.get('coverage_gaps', ''), part.get('coverage_gaps', '')))
    merged.update(scope)
    merged.update(prep.merge_entity_receipts(base, part))
    checked = records.validate(dict(records=merged['records'], coverage_gaps=''), msgs)
    if checked['problems']:
        raise SystemExit(f"{base['ref']}: {checked['problems']}")
    temporary = Path(str(combined) + '.tmp')
    temporary.write_text(json.dumps(merged, indent=1, ensure_ascii=False), encoding='utf-8')
    temporary.replace(Path(combined))
    print(json.dumps(dict(ref=base['ref'], layer='open', merged=len(extra), refused=len(part.get('refused', [])))))
    return 0



def acquire_gpu(who, model=None):
    """Machine-wide GPU ownership (wary/extract/gpu.py) for a local-model run: a context manager, refused at once if the card is busy."""
    from wary.extract import gpu
    return gpu.inference_owner(owner.local_llm_api_base(model), who, wait=0)


def main():
    if hasattr(sys.stdout, 'reconfigure') and (getattr(sys.stdout, 'encoding', '') or '').lower().replace('_', '').replace('-', '') != 'utf8':
        sys.stdout.reconfigure(encoding='utf-8', errors=getattr(sys.stdout, 'errors', None))
    p = argparse.ArgumentParser()
    p.add_argument('command', choices=('run', 'prompt', 'rescore', 'review', 'reaccept', 'stage', 'merge'))
    p.add_argument('tag', nargs='?', help='rescore and review: the run tag; stage: the source ref; merge: the combined artifact')
    p.add_argument('files', nargs='*', help='stage: MESSAGES_JSON; merge: OPEN_ACCEPTED MESSAGES_JSON')
    p.add_argument('--run', type=Path, help='stage: the pipeline run directory (DIR/open/<source>/ is written)')
    p.add_argument('--model', default=STAGE_MODEL)
    p.add_argument('--variant', default='one', choices=sorted(VARIANTS))
    p.add_argument('--split', default='dev', choices=('dev', 'test', 'all'))
    p.add_argument('--ref', action='append', default=[], help='only sources whose ref contains this')
    p.add_argument('--effort', choices=('low', 'medium', 'high'), help='reasoning effort for the extraction call')
    p.add_argument('--review', nargs='?', const=model_for_review(True), help='also run the review call (optional model override)')
    p.add_argument('--workers', type=int, default=4)
    p.add_argument('--tag-suffix', default='')
    p.add_argument('--window', type=int, help='run: characters per window for a cloud model (default prepare.WINDOW, 300,000)')
    a = p.parse_args()
    if a.command == 'stage':
        from wary.extract import calls
        from wary.extract import prepare
        try:
            sys.exit(stage(a.tag, a.files[0], a.run, a.model if '--model' in sys.argv else None,
                           a.variant if '--variant' in sys.argv else None, a.review))
        except calls.BudgetStop as stop:  # typed for wary.extract.ingest, not found in the traceback's words
            prepare.fail('budget', str(stop))
    if a.command == 'merge':
        sys.exit(merge(a.tag, a.files[0], a.files[1]))
    if a.command == 'prompt':
        for layer in VARIANTS[a.variant]:
            print(f'=== layer {layer}: {", ".join(kinds_of(layer))} ===\n{instruction(layer)}\n')
        return
    global RUN_WINDOW
    RUN_WINDOW = a.window
    cases = load_cases()
    chosen = {r: e for r, e in cases.items() if (a.split == 'all' or e['split'] == a.split)
              and (not a.ref or any(x in r for x in a.ref))}
    tag = f"{PROMPT_VERSION}-{a.variant}-{a.model}{'-review' if a.review else ''}{'-' + a.effort if a.effort else ''}{a.tag_suffix}"
    out = RUN / tag
    if a.command == 'rescore':
        rebuild(RUN / a.tag, cases)
        return
    if a.command == 'reaccept':
        allow_experimental(a.variant)
        reaccept_tag(a.tag, cases)
        return
    if a.command == 'review':
        allow_experimental(a.variant)
        register(a.variant)
        setup_budget()
        sys.exit(1 if review_tag(RUN / a.tag, model_for_review(a.review), cases, a.workers,
                                 'all' if a.split == 'all' else a.split) else 0)
    register(a.variant)
    allow_experimental(a.variant)
    from wary.extract import calls
    setup_budget()
    for layer in VARIANTS[a.variant]:  # the exact prompt of this run, kept beside it
        (RUN / 'prompts').mkdir(parents=True, exist_ok=True)
        (RUN / 'prompts' / f'{PROMPT_VERSION}-{a.variant}-{layer}.txt').write_text(instruction(layer), encoding='utf-8')
    gpu = calls.local(a.model)
    failures, done = [], []
    with (acquire_gpu('layer_open ' + tag, a.model) if gpu else contextlib.nullcontext()):
        if gpu or a.workers <= 1:
            for ref, e in chosen.items():
                try:
                    done.append(run_source(ref, e, a.model, a.variant, a.effort, a.review, out, tag))
                    print(json.dumps(done[-1]), flush=True)
                except calls.BudgetStop as exc:
                    failures.append(dict(ref=ref, error=str(exc)))
                    break
                except Exception as exc:  # noqa: BLE001 - surfaced, never swallowed
                    failures.append(dict(ref=ref, error=f'{type(exc).__name__}: {exc}'[:600]))
                    print(json.dumps(failures[-1]), flush=True)
        else:
            with ThreadPoolExecutor(a.workers) as pool:
                futures = {pool.submit(run_source, ref, e, a.model, a.variant, a.effort, a.review, out, tag): ref
                           for ref, e in chosen.items()}
                for f in as_completed(futures):
                    try:
                        done.append(f.result())
                        print(json.dumps(done[-1]), flush=True)
                    except calls.BudgetStop as exc:
                        failures.append(dict(ref=futures[f], error=str(exc)))
                        for g in futures:
                            g.cancel()
                    except Exception as exc:  # noqa: BLE001 - surfaced, never swallowed
                        failures.append(dict(ref=futures[f], error=f'{type(exc).__name__}: {exc}'[:600]))
                        print(json.dumps(failures[-1]), flush=True)
    combine_split(out, cases)
    write_json(out / f"run-summary-{datetime.now().strftime('%H%M%S')}.json", dict(tag=tag, model=a.model, variant=a.variant, effort=a.effort, review=a.review,
                                              sources=done, failures=failures))
    ledger_val = owner.env('LEDGER')
    if not ledger_val:
        raise KeyError('WARY_LEDGER')
    ledger_path = Path(ledger_val)
    spent = sum(json.loads(x)['dollars'] for x in ledger_path.read_text(encoding='utf-8').splitlines()
                if x.strip())
    print(json.dumps(dict(tag=tag, sources=len(done), failures=len(failures), ledger_dollars_total=round(spent, 4))))
    sys.exit(1 if failures else 0)


if __name__ == '__main__':
    main()
