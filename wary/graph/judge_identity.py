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
from concurrent.futures import CancelledError, ThreadPoolExecutor
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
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


def card(c):
    return f"{c['kind']} (stance {c['stance']}): {c['statement']}"


def text(pair):
    return f"{_prompt(same_msg=_same_natives(pair))}\n\nEARLIER RECORD\n{card(pair['old_claim'])}\n\nNEW RECORD\n{card(pair['new'])}"


def parts(pair):
    """text(pair) as (fixed prompt, per-call records): the cached prefix and the rest."""
    prompt_text = _prompt(same_msg=_same_natives(pair))
    return prompt_text, f"\n\nEARLIER RECORD\n{card(pair['old_claim'])}\n\nNEW RECORD\n{card(pair['new'])}"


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


def request(pair, model, *, legacy_budget=False):
    """Build the inference request or reproduce an earlier 2048-token wire for receipt verification."""
    active_model = model_id(model)
    active_schema = schema_for(pair)
    if is_local(model):
        body = dict(model=active_model, temperature=0, max_tokens=2048,
                    messages=[{'role': 'user', 'content': text(pair)}],
                    response_format={'type': 'json_schema', 'json_schema': {
                        'name': 'judgment', 'schema': active_schema, 'strict': True}})
        local_cfg = owner.provider_config(owner._local_provider_name(active_model))
        effort = owner.local_reasoning_effort(active_model)
        if not legacy_budget:
            configured_budget = local_cfg.get('identity_max_tokens')
            if configured_budget is not None:
                body['max_tokens'] = int(configured_budget)
            elif effort:
                body['max_tokens'] = 8192
        if effort:
            body['reasoning_effort'] = effort
        return api_billing.apply_local_reasoning_guard(body)
    body = dict(model=active_model, max_output_tokens=2000, store=False,
                text={'format': {'type': 'json_schema', 'name': 'judgment', 'schema': active_schema, 'strict': True}})
    api_billing.with_cache(body, *parts(pair))
    return body


def dispatch(pair, model):
    body = request(pair, model)
    local = is_local(model)
    effort_enabled = str(body.get('reasoning_effort') or '').strip().lower() not in ('', 'none')
    max_attempts = 2 if (local and effort_enabled) else 1
    resp = None
    for attempt in range(max_attempts):
        try:
            if local:
                with api_billing._gpu().inference_owner(owner.local_llm_api_base(body['model']), 'identity judgment', wait=None):
                    local_cfg = owner.provider_config(owner._local_provider_name(body['model']))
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
        choices = (resp.get('choices') or []) if isinstance(resp, dict) else []
        if (attempt + 1 < max_attempts
                and any(isinstance(choice, dict) and choice.get('finish_reason') == 'length' for choice in choices)):
            # A stochastic local reasoning loop at $0 gets one bounded retry with the identical wire.
            continue
        break
    return body, resp, judgment_output(resp), 0.0 if local else responses_dollars(resp, body['model'])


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


def saved_results(run_dir, pairs, model):
    """Reuse exact request/pair matches, retaining provider schema refusals without a verdict."""
    prior = {}
    results_file = run_dir / 'results.jsonl'
    if results_file.exists():
        prior = {r['i']: r for r in map(json.loads, results_file.read_text(encoding='utf-8').splitlines())}
    results = []
    for path in sorted((run_dir / 'calls').glob('*.json')):
        i = int(path.stem)
        if not 0 <= i < len(pairs):
            raise RuntimeError(f'Saved identity call index is outside its pair set: {path}')
        pair = pairs[i]
        call = json.loads(path.read_text(encoding='utf-8'))
        expected = request(pair, model)
        matches = call['request'] == expected
        if not matches and is_local(model):
            matches = call['request'] == request(pair, model, legacy_budget=True)
        if not matches or ('pair' in call and call['pair'] != pair):
            raise RuntimeError(f'Saved identity request/pair changed: {path}')
        response = call.get('response') or {}
        out = judgment_output(response)
        reason = judgment_failure(response)
        if not reason and (not out or out.get('verdict') not in schema_for(pair)['properties']['verdict']['enum']
                           or not isinstance(out.get('why'), str)):
            raise RuntimeError(f'Saved identity response has no valid verdict; retain for review: {path}')
        paid = 0.0 if is_local(model) else responses_dollars(response, call['request']['model'])
        result = row(i, pair, out, dollars=paid, error=reason)
        if i in prior:
            old = prior[i]
            fields = ('ref', 'key', 'old', 'new', 'old_claim', 'verdict', 'why', 'dollars')
            if any(old[k] != result[k] for k in fields) or (reason and old.get('error') != result['error']):
                raise RuntimeError(f'Saved identity result disagrees with raw IO/pair: {path}')
            result = old
        results.append(result)
    return results


class MissingReceipt(RuntimeError):
    """Validated saved calls exist, but their durable receipt needs offline completion."""


def _call_digests(run_dir: Path, results: list[dict] | None = None) -> dict[str, str]:
    digests = {}
    if results is not None:
        names = [f"{r['i']:04d}.json" for r in results]
    else:
        names = sorted(p.name for p in (run_dir / 'calls').glob('*.json'))
    for name in names:
        path = run_dir / 'calls' / name
        if path.is_file():
            digests[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return digests


def _receipt_file(run_dir: Path) -> Path:
    return run_dir / 'model-receipts.jsonl'


def logged_run(run_dir, results):
    """Recover a prior receipt only when every reused call matches its sealed raw IO digests."""
    receipt_file = _receipt_file(run_dir)
    expected = _call_digests(run_dir, results)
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
            if expected and all(sealed.get(name) == digest for name, digest in expected.items()):
                verified = model_receipts.verify_attempt(
                    receipt_file, summary.receipt_id, require_settled=False
                )
                if verified['status'] in ('settled', 'error'):
                    return summary.receipt_id
    # Read-only legacy SQLite receipt fallback when an optional local tracking store exists on disk.
    database = ROOT / 'data/mlflow/tracking.db'
    if database.is_file():
        with sqlite3.connect(database.as_uri() + '?mode=ro', uri=True) as db:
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
                   (run_dir / 'calls' / f"{r['i']:04d}.json").read_bytes() for r in results):
                return run_id
    raise MissingReceipt(f'Saved identity verdicts have no matching exact-IO receipt: {run_dir}')


def reconcile_ledger(name, run_dir, results):
    """A kill can fall between raw-response save and cost append. Restore that cost once, never reset spend."""
    with api_billing.concurrent_budget.locked(LEDGER.with_suffix(LEDGER.suffix + '.identity.lock')):
        rows = [json.loads(l) for l in LEDGER.read_text(encoding='utf-8').splitlines() if l.strip()] if LEDGER.exists() else []
        for result in results:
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
            LEDGER.parent.mkdir(parents=True, exist_ok=True)
            with LEDGER.open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(entry) + '\n')
            rows.append(entry)


def log_receipt(run_dir, params, metrics, status='FINISHED'):
    """Seal the run directory's exact call digests, prompt, and results into local JSONL receipts."""
    receipt_file = _receipt_file(run_dir)
    digests = _call_digests(run_dir)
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
    manifest_payload = json.dumps(dict(params=params, call_digests=digests), sort_keys=True, ensure_ascii=False)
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
        metadata=dict(run_dir=str(run_dir), params=params, call_count=len(digests)),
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


def finish(run_dir, args, pairs, results, started, stopped=None):
    """Write results.jsonl and prompt.txt and seal a durable local receipt with every call's exact request/response
    digests (calls/), whether the run finished or stopped. A stopped run is recorded as FAILED with the reason."""
    results = sorted(results, key=lambda r: r['i'])
    (run_dir / 'results.jsonl').write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in results),
                                           encoding='utf-8')
    (run_dir / 'prompt.txt').write_text(_prompt(), encoding='utf-8')
    counts = {}
    for r in results:
        counts[r['verdict'] or 'error'] = counts.get(r['verdict'] or 'error', 0) + 1
    metrics = dict(pairs=len(pairs), judged=len(results), seconds=round(time.time() - started, 1),
                   dollars=round(sum(r.get('dollars') or 0 for r in results), 4), **{f'n_{k}': v for k, v in counts.items()})
    params = dict(model=args.model, prompt=PROMPT_VERSION, pairs=args.pairs)
    if stopped is not None:
        params['stopped'] = (stopped if isinstance(stopped, str) else f'{type(stopped).__name__}: {stopped}')[:480]
    run = log_receipt(run_dir, params, metrics, 'FAILED' if stopped is not None else 'FINISHED')
    summary = dict(receipt_id=run, **metrics, **({'stopped': params['stopped']} if stopped is not None else {}))
    (run_dir / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(summary))


def log_stopped(run_dir, args, pairs, why):
    """No model call: seal an earlier stopped run from the calls it saved (calls/NNNN.json, each
    the exact request and response). Verdicts and dollars are read from the saved responses."""
    results = saved_results(run_dir, pairs, args.model)
    reconcile_ledger(args.out, run_dir, results)
    finish(run_dir, args, pairs, results, time.time(), stopped=why)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('pairs')
    ap.add_argument('--model', required=True,
                    help='local, cloud, or a configured model ID')
    ap.add_argument('--out', required=True)
    ap.add_argument('--log-stopped', metavar='WHY', help='seal an earlier stopped run from its saved calls; no model call')
    args = ap.parse_args()
    local = is_local(args.model)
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
    run_dir = RUNS / 'judgments' / args.out
    (run_dir / 'calls').mkdir(parents=True, exist_ok=True)
    if args.log_stopped:
        return log_stopped(run_dir, args, pairs, args.log_stopped)
    fn = lambda pair: dispatch(pair, args.model)
    started = time.time()
    results = saved_results(run_dir, pairs, args.model)
    if not local:
        reconcile_ledger(args.out, run_dir, results)
    saved = {r['i'] for r in results}

    def one(i_pair):
        i, pair = i_pair
        if not local and api_billing.check_route(model_id(args.model)) not in ('local', 'antigravity', *owner.SEAT_PROVIDERS) and spent() >= BUDGET:
            raise SystemExit(f'budget: refused before sending: identity dollar cap (${BUDGET:g}) already reached')
        t = time.time()
        try:
            body, resp, out, dollars = fn(pair)
        except api_billing.NOT_SENT:
            raise
        except Exception as error:  # noqa: BLE001 - one pair's failure leaves it pending; the others keep their verdicts
            print(f'pair {i}: {type(error).__name__}: {error}', file=sys.stderr, flush=True)
            return row(i, pair, seconds=round(time.time() - t, 2), error=f'{type(error).__name__}: {error}'[:400])
        with (run_dir / 'calls' / f'{i:04d}.json').open('x', encoding='utf-8') as stream:
            stream.write(json.dumps(dict(pair=pair, request=body, response=resp), indent=1, ensure_ascii=False))
        result = row(i, pair, out, round(time.time() - t, 2), dollars, error=judgment_failure(resp))
        if not local:
            reconcile_ledger(args.out, run_dir, [result])
        return result

    stopped = None
    with ThreadPoolExecutor(workers) as pool:
        futures = [pool.submit(one, i_pair) for i_pair in enumerate(pairs) if i_pair[0] not in saved]
        for future in futures:
            try:
                results.append(future.result())
            except CancelledError:
                continue
            except BaseException as error:  # noqa: BLE001 - a budget or call-cap stop (SystemExit) or an interrupt:
                if stopped is None:      # the pairs already judged are written and sealed below, then it is raised
                    stopped = error
                    for other in futures:
                        other.cancel()
    try:
        finish(run_dir, args, pairs, results, started, stopped)
    except Exception as error:  # noqa: BLE001 - on a stop, the stop's own reason is what the caller must see
        if stopped is None:
            raise
        print(f'sealing the stopped run failed ({type(error).__name__}: {error}); its calls are in {run_dir}; '
              'seal them with --log-stopped', file=sys.stderr, flush=True)
    if stopped is not None:
        raise stopped


if __name__ == '__main__':
    main()
