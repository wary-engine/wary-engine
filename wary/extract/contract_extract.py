"""Cloud extraction to the record contract: one logged call per source, then code validation.

Contract: docs/RECORD-CONTRACT.md (version below; validation is wary.graph.records.validate, owned with the contract).
The instruction keeps the baseline wording up to its output format, then the contract, then the evidence rules.
The source goes through the production adapter whole, with an index and the capture's declared gaps; nothing is
clipped. Run in two steps when preparation and sending are separated:
  python -m wary.extract.contract_extract --prepare-only --ref REF --output DIR
  python -m wary.extract.contract_extract --output DIR
Every attempt counts against the configured budget (`BUDGET`). Nothing goes to the graph directly; review and
records.accept handle acceptance.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import urllib.error

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.extract import model_receipts
from wary.intake import owner
from wary.graph import records

ROOT = owner.ROOT

_OWNER = owner.owner_name()
_OWNER_ROLE = owner.owner_role()

CONTRACT_VERSION = owner.contract('record')
_RECORDS_SRC = Path(__file__).resolve().parents[1] / 'graph/records.py'
CONTRACT_DOC = next((p for p in (ROOT / 'docs/RECORD-CONTRACT.md', _RECORDS_SRC) if p.exists()), _RECORDS_SRC)
assert records.CONTRACT == CONTRACT_VERSION, 'validator and extractor disagree on the contract'
KINDS = list(records.KINDS)  # memory_model.ACT_DESCRIPTIONS
SUBJECT_TYPES = list(records.SUBJECT_TYPES)  # memory_model.ENTITY_DESCRIPTIONS

BUDGET = dict(dollars=float(owner.env('BUDGET_DOLLARS') or 2.0),
              calls=int(owner.env('BUDGET_CALLS') or 20),
              ledger=Path(owner.env('LEDGER') or (ROOT / 'data/state/extract-budget.jsonl')))
from wary.extract import api_billing
MODEL = owner.role_model('extract', 'EXTRACT_MODEL', owner.DEFAULT_API_MODEL)
RATES = api_billing.RATES  # $ per million tokens: plain input, cached read, 30m cache write, output
CHARS_PER_TOKEN = 3.0  # conservative for preflight
INPUT_LIMIT = 200_000  # estimated tokens; below the long-context boundary
RETRIES = 2  # transient failures only (429, 5xx, timeouts); a bad answer is never retried
TRANSIENT = (429, 500, 502, 503, 504)

# Baseline instruction sentences up to output format.
BASE = f"""Build useful memory for the next assistant working with {_OWNER}. Preserve {_OWNER}'s aims,
constraints, choices, reasons, corrections and substantive open questions. Follow changes over time.
An assistant recommendation or a pasted report is not {_OWNER}'s commitment. Preserve meaningful
assistant ideas as assistant ideas when they matter. Sending text does not establish its authorship.
Do not turn questions, conditions, humor or limited approvals into broader settled facts.
Write concrete, self-contained entries, combining related evidence where useful. Avoid an inventory
of conversational requests. Cite original message numbers. Missing evidence means unresolved,
not permission to fill a gap."""
assert BASE.endswith('Missing evidence means unresolved,\nnot permission to fill a gap.')
CONTRACT = f"""
Return one record per coherent statement. Split a statement when its parts differ in who said it, its stance, its
conditions or whether it can change on its own; keep a coherent list together when those are shared.
- key: K1, K2, ... in order.
- statement: the readable memory, self-contained.
- kind: the act. PROPOSAL (put forward by its author), DECISION ({_OWNER}'s explicit choice: their own, or their
  acceptance, rejection or deferral of another author's proposal; then it is one DECISION record whose actor_role
  and evidence stay the proposer's, with stance matching {_OWNER}'s act and the act in adoption), REQUIREMENT, PREFERENCE, PRINCIPLE, QUESTION, OPTION (considered or set aside),
  HYPOTHESIS (explicitly tentative), CORRECTION, STATUS (reported work or acquisition state), RESONANCE (praise or delight
  at an identified output or idea; understated praise such as "That's a clean improvement" counts,
  and a reply can be both a correction and praise: record both; a message that quotes a passage and adds only "*" or
  "star" is {_OWNER} starring it: a RESONANCE for the quoted passage).
- actor_role: who originally said or proposed it. {_OWNER_ROLE}; conversation_assistant (the assistant in this
  conversation); other_named (another identified author, such as an AI whose text {_OWNER} pasted under its name);
  unidentified (text {_OWNER} shared without an identifiable author).
- actor_name: the author's name for other_named, otherwise empty.
- stance: stated, proposed, adopted, rejected, deferred or open, as of the end of this conversation. An assistant
  suggestion {_OWNER} never took up stays proposed.
- adoption: when {_OWNER} adopts, rejects or defers something another author wrote, that act: by {_OWNER_ROLE}, its stance, and
  evidence from {_OWNER}'s own message. Empty when {_OWNER} is the author or never responded.
- subject and subject_type: the one thing the statement is mainly about, named as the source names it. For a person,
  use their name wherever the conversation gives it, not a description ("the candidate", "the new guy"); use a
  description only when the conversation never names them. When several people are named together, list their names
  as the source does. Use Software only for concrete programs, libraries, tools, scripts, packages, or services \
(e.g. Neo4j, Python, Claude Code, restore-codex-projects.py)—never for conceptual nouns, skill families, principles, \
or multi-word clauses describing a change; classify those as Topic.
- conditions: when or where it applies, if the source limits it; otherwise empty.
  conditions describe only what the source says up to that point. Never refer to later records or later events.
- reason: the stated reason, if any; otherwise empty.
- evidence: the messages where the statement originates, each quoting the complete sentence or list item copied from
  that message (a list item with its list's lead-in line), never a fragment cut mid-sentence.
- uncertainty: what is ambiguous or missing in the evidence; empty if nothing. A deliberately open choice is a stance,
  not uncertainty.
Also return coverage_gaps: material you could not see or could not place (missing attachments, unclear referents)."""
# One rule per class of observed extraction error; no case answers.
EVIDENCE = f"""
Reading the source:
- SOURCE INDEX lists every message and DECLARED GAPS lists what the capture does not contain. SOURCE holds every
  message's complete text; nothing has been removed or shortened.
- A user message is {_OWNER}'s envelope. Text {_OWNER} sends as personal direction is theirs, even when another agent drafted it:
  a brief, goal prompt or relay pasted to open or steer the work ("From {_OWNER}", a prompt carried into a new
  session). Text pasted under someone else's name, or quoted for reaction, keeps its own author; record the owner's
  response to it as adoption. When the author is unclear, use unidentified. Uncertainty is only for a real
  ambiguity in what was decided or what it covers. Never comment on who drafted a message or how it is written: text
  {_OWNER} sends as personal direction is {_OWNER}'s.
- When the assistant restates, names or reframes {_OWNER}'s aims, that framing is the assistant's unless {_OWNER} says or
  confirms it directly.
- Details about a persona, character, agent or example describe that persona, not {_OWNER}.
- When {_OWNER} adopts, rejects or defers what someone else wrote, keep that author as actor_role and record {_OWNER}'s act in
  adoption, with evidence from {_OWNER}'s own message. That explicit act makes the record a DECISION; a proposal never
  answered stays a PROPOSAL. A few words that act on the proposal, such as asking for it to be saved, generated or
  carried out, are an explicit act.
- Record substantive proposals {_OWNER} never answered, with stance proposed. Going unanswered is not rejection.
- Copy each quotation character for character from the cited message, including capitalization and punctuation.
  Join separate sentences from one message with ... Quote a list item on its own; never prefix a heading ("Rules:")
  that does not directly precede it."""
INSTRUCTION = BASE + '\n' + CONTRACT + '\n' + EVIDENCE

QUOTED = {'type': 'array', 'minItems': 1, 'items': {
    'type': 'object', 'additionalProperties': False, 'required': ['message', 'quote'],
    'properties': {'message': {'type': 'integer'}, 'quote': {'type': 'string'}}}}
SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['records', 'coverage_gaps'], 'properties': {
    'coverage_gaps': {'type': 'string'},
    'records': {'type': 'array', 'items': {'type': 'object', 'additionalProperties': False, 'required': [
        'key', 'statement', 'kind', 'actor_role', 'actor_name', 'stance', 'adoption', 'subject', 'subject_type',
        'conditions', 'reason', 'evidence', 'uncertainty'], 'properties': {
        'key': {'type': 'string'},
        'statement': {'type': 'string'},
        'kind': {'type': 'string', 'enum': KINDS},
        'actor_role': {'type': 'string', 'enum': list(records.allowed_roles())},
        'actor_name': {'type': 'string'},
        'stance': {'type': 'string', 'enum': list(records.STANCES)},
        'adoption': {'type': 'array', 'items': {'type': 'object', 'additionalProperties': False,
                     'required': ['by', 'stance', 'evidence'], 'properties': {
                         'by': {'type': 'string', 'enum': [_OWNER_ROLE]},
                         'stance': {'type': 'string', 'enum': ['adopted', 'rejected', 'deferred']},
                         'evidence': QUOTED}}},
        'subject': {'type': 'string'},
        'subject_type': {'type': 'string', 'enum': SUBJECT_TYPES},
        'conditions': {'type': 'string'},
        'reason': {'type': 'string'},
        'evidence': QUOTED,
        'uncertainty': {'type': 'string'}}}}}}
# wary-record (2026-11-04): the model no longer writes `changes`; records.accept sets it empty on every derived record,
# and the currency stage (wary/graph/currency.py) relates new records to prior ones through wary_relations.

ATTACHED = '[BEGIN ATTACHED MATERIAL'


def sha(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def save(path, value):
    """Temp file then replace: a kill mid-write never leaves a truncated file (a paid response.json especially)."""
    temp = path.with_name(path.name + '.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    temp.replace(path)


def load_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def render(messages, gaps, *, numbered=False):
    """Index, declared gaps, then every message whole. Message text is the adapter's, byte for byte."""
    index = '\n'.join(f"[{m['n']}] {m['at']:%Y-%m-%d %H:%M} {m['speaker']} ({m['role']}), {len(m['text']):,} chars"
                      + (f", {m['text'].count(ATTACHED)} marked attachment block(s)" if ATTACHED in m['text'] else '')
                      for m in messages)
    declared = '\n'.join(f"- [{g['n']}] {g['category'].replace('_', ' ')} ({g['field']} {g['index']})" for g in gaps)
    if numbered:
        from wary.extract.evidence_spans import render as evidence_render
        body = evidence_render(messages)
    else:
        body = '\n\n'.join(f"[{m['n']}] {m['at']:%Y-%m-%d %H:%M} {m['speaker']} ({m['role']})\n{m['text']}"
                           for m in messages)
    return f"SOURCE INDEX\n{index}\n\nDECLARED GAPS\n{declared or '- none declared by the capture'}\n\nSOURCE\n{body}"


def prepare(args):
    from wary.extract import runtime_profile
    runtime_profile.configure()
    from wary.graph import projector as loader
    item = next((i for i in loader.sources() if i['ref'] == args.ref), None)  # exact: a prefix could pick another source
    if item is None:
        raise SystemExit(f'{args.ref} is not a source ref')
    from wary.extract import prepare as prep
    prep.gate(loader, item)
    messages = prep.parse(item)
    by_id = {m['id']: m['n'] for m in messages}
    gaps = [dict(g, n=by_id.get(g['message_id'])) for g in item.get('accepted_coverage_gaps') or []]
    if any(g['n'] is None for g in gaps):
        raise SystemExit('A declared gap names a message the adapter did not return')
    context = prep.entity_context(item['ref'], messages)
    instr, source_text, response_schema = prep.entity_request(
        item['ref'], messages, INSTRUCTION, render(messages, gaps, numbered=True), SCHEMA, context)
    selected_model = getattr(args, 'model', None) or owner.env('EXTRACT_MODEL') or MODEL
    body = {'model': selected_model,
            'max_output_tokens': args.max_output_tokens, 'store': False,
            'text': {'format': {'type': 'json_schema', 'name': 'records', 'schema': response_schema, 'strict': True}}}
    if effort := owner.extraction_effort(selected_model):
        body['reasoning'] = {'effort': effort}
    api_billing.with_cache(body, instr, source_text)
    input_chars = api_billing.input_chars(body)
    estimate = input_chars / CHARS_PER_TOKEN
    if estimate > INPUT_LIMIT:
        # Continuation needs the stretch interface (Protocol, "Oversized input"); this unit doesn't clip to fit.
        raise SystemExit(f'Refused: ~{estimate:,.0f} input tokens exceeds {INPUT_LIMIT:,}. Extract this source in '
                         'stretches (new messages, accepted prior memory, retrieved antecedents); not implemented here.')
    args.output.mkdir(parents=True, exist_ok=False)
    prep.pin_entity_context(args.output, context)
    save(args.output / 'request.json', body)
    save(args.output / 'messages.json', [dict(m, at=m['at'].isoformat()) for m in messages])
    save(args.output / 'meta.json', dict(
        ref=item['ref'], source_sha256=item['source_sha256'], source_pin=prep.source_pin(item, messages, messages),
        contract=CONTRACT_VERSION,
        contract_doc_sha256=sha(CONTRACT_DOC.read_text(encoding='utf-8')), model=body['model'],
        instruction_sha256=sha(instr), schema_sha256=sha(json.dumps(response_schema, sort_keys=True)),
        extractor_sha256=sha(Path(__file__).read_text(encoding='utf-8')), declared_gaps=gaps,
        messages=len(messages), input_chars=input_chars, estimated_input_tokens=round(estimate),
        sees='every adapter message, whole, in order; index and declared gaps prepended'))
    print(item['ref'], len(messages), 'messages', input_chars, 'characters prepared')


def spent():
    rows = [json.loads(line) for line in BUDGET['ledger'].read_text(encoding='utf-8').splitlines()] \
        if BUDGET['ledger'].exists() else []
    return len(rows), sum(r['dollars'] for r in rows)


def charge(**row):
    from wary.extract import calls as _calls
    _calls.append_ledger_row(BUDGET['ledger'], row)


def cost(usage, tier=None, model=None):
    """plain x input + cached x read + writes x write + output x output, halved for a flex response."""
    return api_billing.cost(usage, tier, model=model or MODEL)


def call(body, label, rid):
    """One request with bounded transient retries; every attempt is charged and returned."""
    model = body.get('model') or MODEL
    api_billing.check_route(model)
    from wary.intake import scrub as _scrub
    _scrub.assert_dispatch_screen_clean(body, label='stage-3 dispatch payload')
    ceiling = api_billing.ceiling(api_billing.input_chars(body), body['max_output_tokens'], CHARS_PER_TOKEN, model=model)
    ceiling *= api_billing.price_multiplier(model)
    attempts = []
    for attempt in range(1, RETRIES + 2):
        calls, dollars = spent()
        if calls + 1 > BUDGET['calls'] or dollars + ceiling > BUDGET['dollars']:
            attempts.append(dict(attempt=attempt, status='refused_budget', calls=calls, dollars=dollars, ceiling=ceiling))
            return None, attempts
        start, stopped = time.perf_counter(), None
        try:
            data = api_billing.post_responses(body)
            transient = False
        except SystemExit as e:
            if not getattr(e, 'response', None):
                raise
            data, transient, stopped = e.response, False, e
        except Exception as e:
            data = {'error_type': type(e).__name__, 'message': str(e)}
            if isinstance(e, urllib.error.HTTPError):
                data['body'] = e.read().decode()
            transient = (isinstance(e, urllib.error.HTTPError) and e.code in TRANSIENT) or \
                (isinstance(e, (urllib.error.URLError, TimeoutError)) and not isinstance(e, urllib.error.HTTPError))
        seconds = time.perf_counter() - start
        if data.get('usage'):
            dollars_used = cost(data['usage'], data.get('service_tier'), model=model)
        elif data.get('error_type') == 'HTTPError':
            dollars_used = 0.0  # refused by the server before generating; still counts as a call
        else:
            dollars_used = ceiling  # lost connection or no usage reported: charge what it could have cost
        status = 'refused_service_tier' if stopped else data.get('status', data.get('error_type'))
        charge(label=label, receipt_id=rid, attempt=attempt, seconds=seconds, status=status,
               usage=data.get('usage'), dollars=dollars_used)
        attempts.append(dict(attempt=attempt, seconds=seconds, status=status,
                             usage=data.get('usage'), dollars=dollars_used))
        if stopped is not None:
            stopped.attempts = attempts
            raise stopped
        if not ('error_type' in data and transient):
            return data, attempts
    return data, attempts


def send(args):
    body = load_json(args.output / 'request.json')
    meta = load_json(args.output / 'meta.json')
    if (args.output / 'response.json').exists():
        raise SystemExit('Already sent; one call per run directory')
    lock = BUDGET['ledger'].parent / 'locks' / f"{sha(meta['ref'] + meta['instruction_sha256'])[:16]}.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    try:
        handle = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)  # one job per source and version
    except FileExistsError:
        raise SystemExit(f'Another job holds {lock}')
    try:
        receipt_path = Path(owner.env('MODEL_RECEIPTS') or BUDGET['ledger'].with_name('model-receipts.jsonl'))
        is_local = api_billing.local_enabled(body['model'])
        intent = model_receipts.record_intent(
            receipt_path,
            stage='wary-extract',
            role='extract_contract',
            prompt_sha256=meta.get('instruction_sha256'),
            source_ref=meta['ref'],
            route=api_billing.model_destination(body['model']),
            requested_model=body['model'],
            request_payload=(args.output / 'request.json').read_bytes(),
            local=is_local,
            metadata=dict(contract=meta['contract'], output=args.output.name,
                          authorization=owner.env('RUN_AUTHORIZATION') or 'local-extract'),
        )
        rid = intent['receipt_id']
        status, text, report, attempts, stopped, data = 'FAILED', '', {}, [], None, None
        try:
            try:
                data, attempts = call(body, args.output.name, rid)
            except SystemExit as e:
                if not getattr(e, 'response', None):
                    raise
                data, attempts, stopped = e.response, e.attempts, e
                report = dict(error=str(e))
            if data is None:
                data = {'error_type': 'BudgetRefused', 'message': 'approved budget cannot cover this request'}
            text = ''.join(c.get('text', '') for item in data.get('output', []) if item.get('type') == 'message'
                           for c in item.get('content', []))
            (args.output / 'output.txt').write_text(text, encoding='utf-8')
            save(args.output / 'response.json', data)
            if not stopped and data.get('status') == 'completed':
                parsed = json.loads(text)
                from wary.extract import prepare as prep
                if (args.output / 'entity-context.json').exists():
                    save(args.output / 'records.model.json', parsed)
                parsed = prep.saved_entity_output(parsed, args.output)
                save(args.output / 'records.json', parsed)
                report = records.validate(parsed, load_json(args.output / 'messages.json'))
                save(args.output / 'validation.json', report)
                status = 'FINISHED'
        except api_billing.NOT_SENT as exc:
            try:
                model_receipts.record_outcome(
                    receipt_path, receipt_id=rid, event='refused_before_send', stage='wary-extract',
                    role='extract_contract', prompt_sha256=meta.get('instruction_sha256'),
                    source_ref=meta['ref'], requested_model=body['model'], local=is_local, error=str(exc),
                )
            except Exception:
                pass
            raise
        except Exception as e:  # parse or validation error: the run still ends with its raw output
            report = dict(error=f'{type(e).__name__}: {e}')
        served_model = model_receipts.served_model_from_response(data) if isinstance(data, dict) else None
        mismatch = model_receipts.check_served_model(body['model'], served_model, local=is_local, stage='extract_contract')
        run_meta = dict(receipt_id=rid, status=status, attempts=attempts,
                        served_model=served_model, model_mismatch=mismatch,
                        seconds=sum(a.get('seconds', 0) for a in attempts),
                        usage=(attempts[-1].get('usage') if attempts else None),
                        dollars=sum(a.get('dollars', 0) for a in attempts),
                        artifact='candidate' if status == 'FINISHED' and not report.get('problems') else 'failed',
                        problems=len(report.get('problems', [])), flags=len(report.get('flags', [])),
                        error=report.get('error'))
        save(args.output / 'run.json', run_meta)
        model_receipts.record_outcome(
            receipt_path,
            receipt_id=rid,
            event='settled' if status == 'FINISHED' else 'error',
            stage='wary-extract',
            role='extract_contract',
            prompt_sha256=meta.get('instruction_sha256'),
            source_ref=meta['ref'],
            requested_model=body['model'],
            served_model=served_model,
            model_mismatch=mismatch,
            response_payload=(args.output / 'response.json').read_bytes() if (args.output / 'response.json').exists() else None,
            usage=run_meta['usage'],
            settled_usd=run_meta['dollars'],
            local=is_local,
            error=run_meta['error'],
            metadata=dict(attempts=len(attempts), seconds=run_meta['seconds'], artifact=run_meta['artifact']),
        )
        model_receipts.maybe_mirror_mlflow(
            experiment='wary-extract',
            run_name='extract-' + args.output.name,
            params={k: meta[k] for k in ('model', 'contract', 'contract_doc_sha256', 'instruction_sha256', 'schema_sha256', 'source_sha256') if k in meta},
            metrics=dict(seconds=run_meta['seconds'], attempts=len(attempts), dollars=run_meta['dollars']),
            tags=dict(source_ref=meta['ref'], contract=meta['contract'], receipt_id=rid),
        )
        print(json.dumps({k: v for k, v in run_meta.items() if k != 'attempts'}))
        if stopped is not None:
            raise stopped
    finally:
        os.close(handle)
        lock.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ref')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--model', default=MODEL)
    parser.add_argument('--max-output-tokens', type=int, default=16000)
    parser.add_argument('--prepare-only', action='store_true')
    args = parser.parse_args()
    prepare(args) if args.prepare_only else send(args)


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure') and (getattr(sys.stdout, 'encoding', '') or '').lower().replace('_', '').replace('-', '') != 'utf8':
        sys.stdout.reconfigure(encoding='utf-8', errors=getattr(sys.stdout, 'errors', None))
    main()
