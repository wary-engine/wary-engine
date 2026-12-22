"""Principles layer: narrow extraction of generalizable working principles under wary-record.

    python wary/extract/principles_extract.py --layer principles --prepare REF --output DIR
    python wary/extract/principles_extract.py --output DIR
    python wary/extract/principles_extract.py --accept --output DIR

Records are kind PRINCIPLE: stance `stated` when the owner states it as general guidance, stance `proposed`
when generalized from a concrete decision or correction. Standing promotion is evaluated at retrieval time
when the quoted words appear in configured governing files (`context_assembly.standing_in`).
Uses the same contract (`wary-record`), source rendering, evidence rules, validation and acceptance path as
`contract_extract.py`.
"""
import argparse
import json
import os
from pathlib import Path
import sys
import time

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.extract import contract_extract as ce
from wary.extract import model_receipts
from wary.intake import owner
from wary.extract import prepare as prep
from wary.extract import api_billing as sb

ROOT = owner.ROOT
_OWNER = owner.owner_name()
_OWNER_ROLE = owner.owner_role()

LEDGER = Path(owner.env('LEDGER') or (ROOT / 'data/state/principles-budget.jsonl'))
LIMITS = dict(dollars=5.0, calls=120)
MODEL = owner.role_model('extract', 'EXTRACT_MODEL', owner.DEFAULT_API_MODEL)
EXPERIMENT = 'wary-capture-layers'
SENT = 'sent.json'  # written before the POST; a folder holding it without response.json was posted and never saved
# A batch runner (`ingest.py`) charges its own ledger and cap and names its experiment.
if owner.env('LEDGER'):
    LEDGER = Path(owner.env('LEDGER'))
    dollars_raw = owner.env('BUDGET_DOLLARS')
    calls_raw = owner.env('BUDGET_CALLS')
    if dollars_raw is None:
        raise KeyError('WARY_BUDGET_DOLLARS')
    if calls_raw is None:
        raise KeyError('WARY_BUDGET_CALLS')
    LIMITS = dict(dollars=float(dollars_raw), calls=int(calls_raw))
EXPERIMENT = owner.env('EXPERIMENT', EXPERIMENT)

PROMPT_VERSION = 'v6-decision-scope'

TARGET = f"""Read this conversation and pull out any general rule, maxim, proverb, or lasting lesson {_OWNER} states, applies to a new edge case, or adopts from someone else. If this chat is just troubleshooting, questions, or comparing options with no general lesson, return {{"records": [], "overlaps": [], "coverage_gaps": ""}}.

Count it when {_OWNER}:
- states a rule that applies beyond this task (`stance: stated`),
- uses a saying, quote, or proverb as real guidance (`stance: stated`),
- draws a general lesson from a mistake (`stance: stated` if {_OWNER} stated the rule, or `proposed` if you generalized it from a concrete case),
- tests where an existing rule does or doesn't apply (`stance: stated`), or
- explicitly adopts a general rule drafted by the assistant or another source (`stance: adopted`, `actor_role` = real author, {_OWNER}'s sign-off in `adoption`).

Skip questions, one-off task instructions, and comparisons about a single item or place. One entry per distinct principle; cite the sharpest span (code copies the exact quote). Put any proposed principle that overlaps a stated one in `overlaps`."""

FIELDS = f"""Fields per record:
- `key`: K1, K2, ...
- `kind`: PRINCIPLE (`actor_role`: `{_OWNER_ROLE}` when stated/proposed, or the real author when adopted).
- `actor_name`: name if another person/source, else empty.
- `stance`: `stated`, `proposed`, or `adopted`.
- `adoption`: empty unless `adopted` (then {_OWNER}'s sign-off span).
- `statement`: for `stated` or `adopted`, {_OWNER}'s or the author's exact words from the cited span (context in `[brackets]` only adds); for `proposed`, one short plain sentence.
- `subject` and `subject_type`: concrete topic/tool/person as named in the chat (use `Software` only for real programs/tools/services, not concepts).
- `conditions`: what work was underway here (never invent future contexts); else empty.
- `reason`: brief reason if stated; else empty.
- `evidence`: span selector(s) from the source.
- `uncertainty`: only if ambiguous; else empty.
- `overlaps`: proposed principles dropped because they repeat a stated one (`proposed`, `stated_key`, `how`: `restated`|`occasion`, `why`)."""

OVERLAPS = {'type': 'array', 'items': {'type': 'object', 'additionalProperties': False,
                                       'required': ['proposed', 'stated_key', 'how', 'why'], 'properties': {
                                           'proposed': {'type': 'string'}, 'stated_key': {'type': 'string'},
                                           'how': {'type': 'string', 'enum': ['restated', 'occasion']},
                                           'why': {'type': 'string'}}}}
RULES = '\n'.join(line for line in ce.EVIDENCE.split('\n')
                  if not line.startswith(f'- Record substantive proposals {_OWNER} never answered'))

GOVERNING_TARGET = f"""Read this conversation and pull out {_OWNER}'s lasting decisions and corrections—things a later agent still needs to follow after this chat ends. If none, return {{"records": [], "coverage_gaps": ""}}.

- CORRECTION: {_OWNER} calls out or redirects something the assistant got wrong (wrong call, tone, scope, or premise), including when {_OWNER} sets a new rule to fix it (`actor_role: {_OWNER_ROLE}`, `stance: stated`, `adoption: []`).
- DECISION: {_OWNER} settles a choice or direction on their own (`stance: stated`), or approves/rejects/defers a specific proposal from the assistant or another author (`actor_role` = proposer, `stance: adopted|rejected|deferred`, `evidence` = proposal span, `adoption` = {_OWNER}'s reply span).

Skip one-off errands that end with this task ("run this", "open the PR", "go ahead", "dig into this"), open questions, and brainstorming.
Record where {_OWNER} landed (skip positions abandoned later in the same chat). One entry per distinct call; don't repeat follow-up restatements.
Preserve {_OWNER}'s qualifiers. Possibilities, suggestions, evaluations, and hypotheses are not settled choices. Saying something may be useful does not decide to use it; saying something may explain a result does not establish the cause."""

GOVERNING_FIELDS = f"""Fields per record:
- `key`: K1, K2, ...
- `kind`: `DECISION` or `CORRECTION`.
- `actor_role`, `actor_name`, `stance`, `adoption`: as defined above.
- `statement`: one short plain sentence preserving the cited author's proposition, including its polarity. For `adopted`, `rejected` or `deferred`, state what that author proposed; stance and adoption describe the owner's response. Never replace a rejected proposal with the opposite direction the owner wanted. For owner-authored records, state what the owner decided or corrected.
- `subject` and `subject_type`: concrete topic/tool/project/person as named (use `Software` only for real programs/tools/services, not concepts).
- `conditions`: narrow scope if limited ("for this draft only", "until X"), else empty.
- `reason`: brief reason if stated; else empty.
- `evidence`: span selector(s) from the source.
- `uncertainty`: only if ambiguous; else empty."""

LAYERS = dict(
    principles=dict(instruction=TARGET + '\n\n' + FIELDS + '\n\n' + RULES, kinds=['PRINCIPLE']),
    governing=dict(instruction=GOVERNING_TARGET + '\n\n' + GOVERNING_FIELDS + '\n\n' + RULES,
                   kinds=['DECISION', 'CORRECTION']))


def schema(kinds):
    s = json.loads(json.dumps(ce.SCHEMA))
    item_props = s['properties']['records']['items']['properties']
    item_props['kind']['enum'] = kinds
    item_props['actor_role']['enum'] = list(ce.records.allowed_roles())
    item_props['adoption']['items']['properties']['by']['enum'] = [ce.owner.owner_role()]
    if kinds == ['PRINCIPLE']:
        s['properties']['overlaps'] = OVERLAPS
        s['required'].append('overlaps')
    return s


verbatim = ce.records.verbatim  # owned with the contract; records.accept runs it too


def prepare(layer, ref, output, *, allow_scrubbed: bool = True):
    """The gate and the request build live in wary/extract/prepare.py (shared by every layer); this layer's table goes in."""
    prep.layer(ref, output, layer, LAYERS[layer], schema, MODEL, ce, sb, Path(__file__),
               allow_scrubbed=allow_scrubbed)


def _receipt_path() -> Path:
    explicit = owner.env('MODEL_RECEIPTS')
    if explicit:
        return Path(explicit)
    return LEDGER.with_name('model-receipts.jsonl')


def open_receipt(output, meta, body, transport=None, *, ceiling: float | None = None):
    """Record pre-send dispatch intent in local JSONL receipts before any inference."""
    receipt_path = _receipt_path()
    is_local = sb.local_enabled(body['model'])
    route = sb.model_destination(body['model'])
    intent = model_receipts.record_intent(
        receipt_path,
        stage=EXPERIMENT,
        role=f"extract_{meta['layer']}",
        prompt_sha256=meta.get('instruction_sha256'),
        source_ref=meta['ref'],
        route=route,
        requested_model=body['model'],
        request_payload=(output / 'request.json').read_bytes(),
        estimated_usd=ceiling,
        local=is_local,
        metadata=dict(layer=meta['layer'], output=output.name, contract=meta['contract'],
                      authorization=owner.env('RUN_AUTHORIZATION') or 'local-principles-extract',
                      **(dict(transport=transport) if transport else {})),
    )
    return receipt_path, intent['receipt_id']


def send(output):
    inventory = prep.window_inventory(output)
    if inventory is not None:
        return send_windows(output, inventory)
    body, meta = ce.load_json(output / 'request.json'), ce.load_json(output / 'meta.json')
    if (output / 'response.json').exists():
        raise SystemExit('Already sent; one call per run directory')
    marker = output / SENT
    if marker.exists():
        # An earlier send posted and never saved a response: it may have been served and billed. Never post again blind.
        prep.fail('refused', f'{meta["ref"]} needs review: {marker} says a call was posted ({marker.read_text(encoding="utf-8")[:200]}) '
                  'but no response was saved; check the provider before sending again')
    rows = [json.loads(line) for line in LEDGER.read_text(encoding='utf-8').splitlines()] if LEDGER.exists() else []
    # Conservative: every input token at the write rate, standard tier, whatever the cache or flex do.
    ceiling = sb.ceiling(sb.input_chars(body), body['max_output_tokens'], ce.CHARS_PER_TOKEN, model=body['model'])
    refused = sb.refusal(rows, ceiling, LIMITS)
    if refused:
        prep.fail('budget', refused)
    receipt_path, rid = open_receipt(output, meta, body, ceiling=ceiling)
    ce.save(marker, dict(at=time.time(), pid=os.getpid(), model=body['model'], ceiling=ceiling, receipt_id=rid))
    start = time.perf_counter()
    wrong_tier = None
    is_local = sb.local_enabled(body['model'])
    try:
        data = sb.post_responses(body)
    except sb.NOT_SENT as exc:
        marker.unlink()  # refused before any request went out (a budget cap, or flex unavailable past its wait)
        try:
            model_receipts.record_outcome(
                receipt_path, receipt_id=rid, event='refused_before_send', stage=EXPERIMENT,
                role=f"extract_{meta['layer']}", prompt_sha256=meta.get('instruction_sha256'),
                source_ref=meta['ref'], requested_model=body['model'], local=is_local, error=str(exc),
            )
        except Exception:
            pass
        raise
    except SystemExit as e:
        if not str(e.code).startswith('served at service_tier'):
            marker.unlink()  # refused before the request (post_responses' own tier check)
            try:
                model_receipts.record_outcome(
                    receipt_path, receipt_id=rid, event='refused_before_send', stage=EXPERIMENT,
                    role=f"extract_{meta['layer']}", prompt_sha256=meta.get('instruction_sha256'),
                    source_ref=meta['ref'], requested_model=body['model'], local=is_local, error=str(e),
                )
            except Exception:
                pass
            raise
        # Served and billed at a tier that is not flex: keep what was paid for, then stop.
        wrong_tier, kept = e, getattr(e, 'response', None) or {}
        data = dict(error_type='WrongTier', message=str(e.code), usage=kept.get('usage'),
                    service_tier=kept.get('service_tier'), response=kept or None)
    except Exception as e:
        data = {'error_type': type(e).__name__, 'message': str(e)}
    finish(output, data, time.perf_counter() - start, run=(receipt_path, rid))
    if wrong_tier:
        raise wrong_tier


def send_windows(output, inventory=None):
    """Complete every pinned child before publishing a source-level aggregate.

    The aggregate is a local receipt, not another provider response or paid call.
    Earlier successful responses remain immutable when a later window waits/fails.
    """
    inventory = inventory or prep.window_inventory(output)
    if inventory is None:
        raise ValueError('Core window inventory is required')
    def validate_saved(row, completed):
        child = output / row['directory']
        if not (child / 'run.json').exists():
            raise ValueError('Core window has a saved response without final receipts; inspect it before resuming')
        run = ce.load_json(child / 'run.json')
        if run.get('status') != 'FINISHED':
            ce.save(output / 'window-progress.json', dict(status='incomplete', completed=completed,
                                                        blocked=row['directory']))
            resp = ce.load_json(child / 'response.json') if (child / 'response.json').exists() else {}
            if resp.get('error_type'):
                prep.fail('transport', f"Core extraction window {row['directory']} failed in transport: "
                          f"{resp.get('error_type')}: {resp.get('message') or ''}")
            raise ValueError('Core extraction window did not finish; source remains incomplete')
        prep.validate_window_child(child)

    # Refuse every already-saved child before spending on any missing sibling.
    saved_completed = []
    for row in inventory['windows']:
        if (output / row['directory'] / 'response.json').exists():
            validate_saved(row, saved_completed)
            saved_completed.append(row['directory'])
    completed = []
    for row in inventory['windows']:
        child = output / row['directory']
        if not (child / 'response.json').exists():
            send(child)
        validate_saved(row, completed)
        completed.append(row['directory'])
    # Revalidate the entire inventory after model calls, before any aggregation.
    prep.window_inventory(output)
    if (output / 'response.json').exists():
        return
    from wary.extract.layer_standing import merge_duplicates
    messages = ce.load_json(output / 'messages.json')
    rows, gaps, overlaps, sources, runs = [], [], [], [], []
    for row in inventory['windows']:
        child = output / row['directory']
        parsed = ce.load_json(child / 'records.json')
        run = ce.load_json(child / 'run.json')
        mapping = {record['key']: f'K{len(rows) + i}' for i, record in enumerate(parsed['records'], 1)}
        rows.extend(dict(record, key=mapping[record['key']]) for record in parsed['records'])
        overlaps.extend(dict(overlap, stated_key=mapping.get(overlap.get('stated_key'), overlap.get('stated_key')))
                        for overlap in parsed.get('overlaps', []))
        gaps.append(parsed.get('coverage_gaps', ''))
        sources.append(parsed)
        runs.append(run)
    rows = merge_duplicates(rows)
    # Preserve deterministic global keys after exact duplicate removal.
    aggregate = dict(records=rows, coverage_gaps=ce.records.merge_coverage_gaps(*gaps),
                     **prep.merge_entity_receipts(*sources))
    if any('overlaps' in source for source in sources):
        aggregate['overlaps'] = overlaps
    checked = ce.records.validate(aggregate, messages)
    checked['problems'] += verbatim(aggregate, messages)
    receipt = dict(contract='wary-core-window-aggregate-1', status='completed',
                   source_pin=inventory['source_pin'], windows=completed,
                   semantic_continuity=inventory['semantic_continuity'])
    ce.save(output / 'records.json', aggregate)
    import hashlib
    receipt['records_sha256'] = hashlib.sha256((output / 'records.json').read_bytes()).hexdigest()
    receipt['child_outputs'] = [dict(directory=row['directory'], **{
        name: hashlib.sha256((output / row['directory'] / name).read_bytes()).hexdigest()
        for name in ('response.json', 'records.json', 'run.json')}) for row in inventory['windows']]
    ce.save(output / 'validation.json', checked)
    ce.save(output / 'window-progress.json', dict(status='complete', completed=completed))
    ce.save(output / 'run.json', dict(status='FINISHED', aggregation=receipt['contract'],
        receipt_id='+'.join(str(run.get('receipt_id') or '') for run in runs),
        seconds=sum(float(run.get('seconds') or 0) for run in runs),
        dollars=sum(float(run.get('dollars') or 0) for run in runs), windows=len(completed)))
    # This marker is last: the existing source caller only sees a completed
    # response once all child records and aggregate validation have been saved.
    ce.save(output / 'response.json', receipt)


def _materialize_verbatim_statements(parsed: dict, messages: list[dict]) -> dict:
    """When a stated/adopted PRINCIPLE selects valid source spans but lightly paraphrases `statement`,
    materialize `statement` directly from the resolved span quotes (zero LLM verbatim-retyping)."""
    recs = parsed.get('records')
    if not isinstance(recs, list) or not recs:
        return parsed
    out_recs = []
    for rec in recs:
        if (isinstance(rec, dict) and rec.get('kind') == 'PRINCIPLE'
                and rec.get('stance') in ('stated', 'adopted')
                and verbatim({'records': [rec]}, messages)):
            quotes = [str(e.get('quote') or '').strip() for e in (rec.get('evidence') or []) if isinstance(e, dict) and e.get('quote')]
            if quotes:
                candidate = dict(rec, statement=' ... '.join(quotes))
                if not verbatim({'records': [candidate]}, messages):
                    rec = candidate
        out_recs.append(rec)
    return dict(parsed, records=out_recs)


def finish(output, data, seconds, run=None, tier=None, transport=None):
    """Everything after the HTTP call: response.json, ledger row, records/validation, run.json, receipt outcome.
    `data` is the response body (or the error dict send builds); a Batch API result arrives with tier 'batch'."""
    body, meta = ce.load_json(output / 'request.json'), ce.load_json(output / 'meta.json')
    if (output / 'response.json').exists():
        raise SystemExit('Already finished; one call per run directory')
    # The paid response is saved first, before the ledger or receipt outcome can fail: a rerun must find it, not pay again.
    ce.save(output / 'response.json', data)
    receipt_errors = []
    if run is not None:
        receipt_path, rid = run
    else:
        try:
            receipt_path, rid = open_receipt(output, meta, body, transport=transport)
        except Exception as e:
            receipt_path, rid = None, None
            receipt_errors.append(f'open_receipt {type(e).__name__}: {str(e)[:300]}')
            print(f'Receipt intent failed for {output.name}: {receipt_errors[-1]}', file=sys.stderr, flush=True)
    is_local = sb.local_enabled(body['model'])
    meta_block = data.get('_wary') or {}
    served_model = meta_block.get('served_model') or meta_block.get('resolved_model') or model_receipts.served_model_from_response(data)
    mismatch = model_receipts.check_served_model(body['model'], served_model, local=is_local, stage=f"extract_{meta['layer']}")
    ceiling = sb.ceiling(sb.input_chars(body), body['max_output_tokens'], ce.CHARS_PER_TOKEN, model=body['model'])
    tier = tier or data.get('service_tier')
    dollars = sb.cost(data['usage'], tier, model=body['model']) if data.get('usage') else (
        0.0 if data.get('error_type') in ('HTTPError', 'BatchError') else ceiling)
    from wary.extract import calls as _calls
    _calls.append_ledger_row(
        LEDGER,
        dict(at=time.time(), lane=meta['layer'], label=output.name, model=body['model'],
             served_model=served_model, model_mismatch=mismatch, receipt_id=rid,
             usage=data.get('usage'), dollars=dollars, seconds=seconds,
             service_tier=tier, fell_back=meta_block.get('fell_back'),
             **({'batch': transport} if transport else {})),
    )
    text = ''.join(c.get('text', '') for o in data.get('output', []) if o.get('type') == 'message'
                   for c in o.get('content', []))
    (output / 'output.txt').write_text(text, encoding='utf-8')
    status, report = 'FAILED', {}
    if data.get('status') == 'completed':
        parsed = json.loads(text)
        if (output / 'entity-context.json').exists():
            ce.save(output / 'records.model.json', parsed)
        from wary.extract import entity_binding
        from wary.extract.evidence_spans import SpanRefused
        try:
            parsed = prep.saved_entity_output(parsed, output)
        except (entity_binding.BindingRefused, SpanRefused) as exc:
            # The paid raw response is already retained. A refused reading is
            # a failed, visible reading, never a half-finished RUNNING run.
            refusal = dict(type=type(exc).__name__, reason=str(exc))
            span_refusal = isinstance(exc, SpanRefused)
            ce.save(output / ('evidence-refusal.json' if span_refusal else 'entity-refusal.json'), refusal)
            report = dict(problems=[dict(key='evidence' if span_refusal else 'entity_context',
                                         problems=[str(exc)])], flags=[])
            ce.save(output / 'validation.json', report)
        else:
            msgs_loaded = ce.load_json(output / 'messages.json')
            parsed = _materialize_verbatim_statements(parsed, msgs_loaded)
            ce.save(output / 'records.json', parsed)
            report = ce.records.validate(parsed, msgs_loaded)
            report['problems'] += verbatim(parsed, msgs_loaded)
            ce.save(output / 'validation.json', report)
            if parsed.get('overlaps'):
                ce.save(output / 'overlaps.json', parsed['overlaps'])
            status = 'FINISHED'
    if receipt_path is not None and rid is not None:
        try:
            model_receipts.record_outcome(
                receipt_path,
                receipt_id=rid,
                event='settled' if status == 'FINISHED' else 'error',
                stage=EXPERIMENT,
                role=f"extract_{meta['layer']}",
                prompt_sha256=meta.get('instruction_sha256'),
                source_ref=meta['ref'],
                requested_model=body['model'],
                served_model=served_model,
                model_mismatch=mismatch,
                service_tier=tier,
                response_payload=(output / 'response.json').read_bytes(),
                usage=data.get('usage'),
                estimated_usd=ceiling,
                settled_usd=dollars,
                local=is_local,
                error=data.get('message') if status != 'FINISHED' else None,
                metadata=dict(layer=meta['layer'], seconds=seconds, problems=len(report.get('problems', [])),
                              flags=len(report.get('flags', [])), **(dict(batch=transport) if transport else {})),
            )
        except Exception as e:
            receipt_errors.append(f'record_outcome {type(e).__name__}: {str(e)[:300]}')
            print(f'Receipt outcome failed for {output.name}: {receipt_errors[-1]}', file=sys.stderr, flush=True)
    run_record = dict(receipt_id=rid, status=status, seconds=seconds, dollars=dollars,
                      served_model=served_model, model_mismatch=mismatch,
                      usage=data.get('usage'), service_tier=tier, problems=len(report.get('problems', [])),
                      flags=len(report.get('flags', [])), **({'batch': transport} if transport else {}))
    ce.save(output / 'run.json', dict(run_record, receipt_error=receipt_errors or None))
    model_receipts.maybe_mirror_mlflow(
        experiment=EXPERIMENT,
        run_name=f"{meta['layer']}-{output.name}",
        tags=dict(layer=meta['layer'], source_ref=meta['ref'], contract=meta['contract'], receipt_id=rid or ''),
        metrics=dict(seconds=seconds, dollars=dollars),
    )
    print(json.dumps(dict(ref=meta['ref'], layer=meta['layer'], status=status, seconds=round(seconds, 1),
                          dollars=round(dollars, 4),
                          records=len(json.loads(text)['records']) if status == 'FINISHED' else None,
                          problems=len(report.get('problems', [])), flags=len(report.get('flags', [])),
                          overlaps=len(json.loads(text).get('overlaps', [])) if status == 'FINISHED' else None)))


def batch_result(result_path):
    """A Batch API result ({custom_id, batch_id, seconds, status_code, body, error}) as the
    response body a direct call would have returned (or the error dict send builds), and its transport tags."""
    result = ce.load_json(result_path)
    transport = dict(transport='batch', batch_id=result['batch_id'], custom_id=result['custom_id'],
                     seconds_basis='batch elapsed, created to completed')
    if result.get('status_code') == 200 and result.get('body'):
        data = dict(result['body'], _wary=dict(tier_requested='batch', fell_back=False, first_error=None))
    else:
        data = {'error_type': 'BatchError', 'status_code': result.get('status_code'),
                'message': json.dumps(result.get('error') or result.get('body'))[:2000]}
    return data, result['seconds'], transport


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure') and (getattr(sys.stdout, 'encoding', '') or '').lower().replace('_', '').replace('-', '') != 'utf8':
        sys.stdout.reconfigure(encoding='utf-8', errors=getattr(sys.stdout, 'errors', None))
    p = argparse.ArgumentParser()
    p.add_argument('--layer', choices=sorted(LAYERS), default='principles')
    p.add_argument('--prepare')
    p.add_argument('--accept', action='store_true')
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--finish', type=Path, help='a Batch API result for this run directory (optional batch extension); no call')
    p.add_argument('--strict-scrub', action='store_true', help='Refuse Scrub-flagged sources instead of masking for extraction')
    a = p.parse_args()
    if a.prepare:
        # A run operator can park the next prepare subprocess at a source/stage
        # boundary without interrupting an already-sent request.
        pause = a.output.resolve().parents[1] / 'pause-before-prepare'
        if pause.exists():
            ce.save(pause.with_name('paused-prepare.json'), dict(pid=os.getpid(), ref=a.prepare,
                                                               output=str(a.output), at=time.time()))
            while pause.exists():
                time.sleep(1)
        try:
            prepare(a.layer, a.prepare, a.output, allow_scrubbed=not a.strict_scrub)
        except prep.NotAdmitted as why:
            prep.fail('not_admitted', why)
        except prep.ScrubFlagged as why:
            prep.fail('scrub_flagged', why)
    elif a.accept:
        accepted = ce.records.accept(a.output)
        if accepted.get('refused'):
            from wary.graph import review_queue
            review_queue.from_refused(a.output / 'accepted.json')
        print(len(accepted['records']), 'records accepted,', len(accepted.get('refused', [])), 'refused')
    elif a.finish:
        data, seconds, transport = batch_result(a.finish)
        finish(a.output, data, seconds, tier='batch', transport=transport)
    else:
        req_model = (ce.load_json(a.output / 'request.json').get('model')
                     if (a.output / 'request.json').exists() else MODEL)
        owner.load_env_defaults()
        route = sb.check_route(req_model)
        if route not in ('local', 'antigravity', *owner.SEAT_PROVIDERS):
            sb.inference_credential(provider=route)
        send(a.output)
