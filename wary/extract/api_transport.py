"""Shared-budget accounting and opt-in local receipt tracing for graph SDK calls."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import uuid

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.extract import api_billing
from wary.extract import concurrent_budget
from wary.extract import model_receipts
from wary.intake import owner

ROOT = owner.ROOT
TRACE_ROOT = ROOT / 'data/state/api-traces'
EXPERIMENT = 'wary-api-transport'
MAX_SELECTOR_TOKENS = 2048
DEFAULT_SELECTOR_LIMIT = 512


class BudgetRefusal(RuntimeError):
    """A shared-ledger refusal before an SDK request reaches the wire."""


def trace_directory(run_id: str) -> Path:
    """Resolve an active local API trace directory created by `api_transport start` (no MLflow required)."""
    if not re.fullmatch(r'[0-9a-f]{32}', run_id):
        raise ValueError('Invalid WARY_API_TRACE_RUN')
    root = TRACE_ROOT.resolve()
    folder = (root / run_id).resolve()
    marker = folder / 'trace.json'
    if not folder.is_relative_to(root) or folder.parent != root or not marker.is_file():
        raise ValueError('API trace requires an active local trace created by api_transport start')
    meta = json.loads(marker.read_text(encoding='utf-8'))
    if meta.get('status') != 'RUNNING' or meta.get('experiment') != EXPERIMENT:
        raise ValueError('API trace requires an active local trace created by api_transport start')
    return folder


def classifier_rates(model, official, provider=None):
    # https://developers.openai.com/api/docs/models/gpt-4.1-mini (standard, USD per million text tokens).
    standard = (dict(input=0.40, cached=0.10, output=1.60)
                if official and model in ('gpt-4.1-mini', 'gpt-4.1-mini-2025-04-14') else None)
    return api_billing._rates_for(model, provider, fallback=standard)


def usage_cost(payload, rates, classification, *, decisions=False):
    if not isinstance(payload, dict):
        return None
    usage = payload.get('usage')
    if not isinstance(usage, dict):
        return None
    if decisions:
        inputs = next((usage[k] for k in ('total_input_tokens', 'inputTokens', 'input_tokens')
                       if usage.get(k) is not None), None)
        outputs = next((usage[k] for k in ('total_output_tokens', 'outputTokens', 'output_tokens')
                        if usage.get(k) is not None), 0)
        if any(type(n) is not int or n < 0 for n in (inputs, outputs)):
            return None
        return (inputs * rates['input'] + outputs * rates['output']) / 1e6
    inputs = usage.get('prompt_tokens')
    outputs = usage.get('completion_tokens') if classification else 0
    cached = (usage.get('prompt_tokens_details') or {}).get('cached_tokens', 0)
    if (any(type(n) is not int or n < 0 for n in (inputs, outputs, cached)) or cached > inputs
            or payload.get('service_tier') not in (None, 'default', 'standard')):
        return None
    return ((inputs - cached) * rates['input'] + cached * rates['cached'] + outputs * rates['output']) / 1e6


async def send(request, dispatch, *, operation, base_url, input_rate, provider=None,
               selector_token_limit=DEFAULT_SELECTOR_LIMIT, **options):
    """One actual HTTP POST. Only the request and response bodies go into opt-in trace receipts."""
    if operation not in ('classifier', 'selector', 'decisions_selector', 'embeddings'):
        raise ValueError('Unexpected graph inference operation')
    decisions = operation == 'decisions_selector'
    selector = operation == 'selector'
    classification = operation in ('classifier', 'selector')
    path = 'decisions' if decisions else ('chat/completions' if classification else 'embeddings')
    if request.method != 'POST' or str(request.url) != f"{base_url.rstrip('/')}/{path}":
        raise ValueError('Unexpected graph inference destination or operation')
    options['follow_redirects'] = False
    trace = owner.env('API_TRACE_RUN')
    trace_receipts_env = owner.env('API_TRACE_RECEIPTS')
    guarded = owner.env('CONCURRENT_BUDGET') == '1'
    if (trace or trace_receipts_env) and (not guarded or not Path(owner.env('LEDGER') or '').is_absolute()):
        raise ValueError('API tracing requires the shared absolute ledger and concurrent budget')
    concurrent_budget._caller_gate()
    if not guarded and not selector and not decisions:
        return await dispatch(request, **options)
    wire = request.content
    body = json.loads(wire)
    auth_header = request.headers.get('authorization', '').removeprefix('Bearer ').strip()
    goog_header = request.headers.get('x-goog-api-key', '').strip()
    secrets = tuple(
        s.encode() for s in (goog_header, auth_header)
        if api_billing.is_real_transport_secret(s, str(request.url))
    )
    if any(secret in wire for secret in secrets):
        raise ValueError('Graph inference body contains the transport credential')
    if decisions:
        questions = body.get('questions')
        if (not isinstance(body.get('model'), str) or not body['model'].strip()
                or 'input' not in body or body.get('stream') or body.get('tools')
                or not isinstance(questions, dict) or not 1 <= len(questions) <= 1000
                or any(not isinstance(q, dict) or q.get('type') not in ('choice', 'bool', 'noul', 'score')
                       or not isinstance(q.get('instructions'), str) or not q['instructions'].strip()
                       for q in questions.values())):
            raise ValueError('Expected a bounded Decisions API selector payload')
        if not guarded:
            response = await dispatch(request, **options)
            raw = await response.aread()
            if any(secret in raw for secret in secrets):
                raise ValueError('Provider echoed the transport credential in the response body')
            return response
        rates = classifier_rates(body['model'], api_billing._official(base_url), provider)
        ceiling = (len(wire) * max(rates['input'], rates['cached'])) / 1e6
    elif classification:
        max_tokens = body.get('max_tokens', 0)
        if selector:
            if 'max_completion_tokens' in body:
                if 'max_tokens' in body:
                    raise ValueError('Specify only one selector completion token limit')
                max_tokens = body['max_completion_tokens']
            response_format = body.get('response_format')
            if type(selector_token_limit) is not int or not 1 <= selector_token_limit <= MAX_SELECTOR_TOKENS:
                raise ValueError(f'Configure a selector token limit from 1 to {MAX_SELECTOR_TOKENS}')
            if (type(max_tokens) is not int or not 1 <= max_tokens <= selector_token_limit or body.get('stream') or body.get('tools')
                    or not isinstance(response_format, dict) or response_format.get('type') != 'json_object'):
                raise ValueError(f'Expected a bounded JSON selector with 1–{selector_token_limit} output tokens')
        elif type(max_tokens) is not int or max_tokens != 1 or 'max_completion_tokens' in body or body.get('stream') or body.get('tools'):
            raise ValueError('Expected the bounded one-token relevance classifier')
        if not guarded:
            response = await dispatch(request, **options)
            raw = await response.aread()
            if any(secret in raw for secret in secrets):
                raise ValueError('Provider echoed the transport credential in the response body')
            return response
        rates = classifier_rates(body['model'], api_billing._official(base_url), provider)
        ceiling = (len(wire) * max(rates['input'], rates['cached']) + max_tokens * rates['output']) / 1e6
    else:
        if not math.isfinite(input_rate) or input_rate <= 0:
            raise ValueError('Configure a positive embedding input rate for budgeted calls')
        rates = dict(input=input_rate, cached=input_rate, output=0.)
        ceiling = sum(len(t.encode('utf-8')) + 1 for t in body['input']) * input_rate / 1e6
    folder = trace_directory(trace) if trace else None
    receipt_path = Path(trace_receipts_env) if trace_receipts_env else (folder / 'model-receipts.jsonl' if folder else None)
    try:
        token = concurrent_budget.reserve(ceiling, dict(model=body['model'], input=wire.decode('utf-8')))
    except SystemExit as exc:
        # Let SDK callers distinguish a budget refusal from a transport failure.
        raise BudgetRefusal(str(exc)) from None
    rid = None
    if folder:
        try:
            folder = folder / 'api-calls' / token[1]
            folder.mkdir(parents=True, exist_ok=False)
            (folder / 'request.json').write_bytes(wire)
        except BaseException:
            concurrent_budget.settle(token, 0., status='uncharged', counts_call=False)
            raise
    if receipt_path is not None:
        try:
            intent = model_receipts.record_intent(
                receipt_path,
                stage=EXPERIMENT,
                role=f'api_transport_{operation}',
                route=str(request.url),
                requested_model=body.get('model'),
                request_payload=wire,
                estimated_usd=ceiling,
                local=False,
                attempt_id=token[1],
            )
            rid = intent['receipt_id']
        except BaseException:
            concurrent_budget.settle(token, 0., status='uncharged', counts_call=False)
            raise
    amount = status_code = raw_payload = err_name = None
    try:
        response = await dispatch(request, **options)
        status_code = response.status_code
        raw = await response.aread()
        if any(secret in raw for secret in secrets):
            raise ValueError('Provider echoed the transport credential in the response body')
        raw_payload = raw
        if folder:
            (folder / 'response.json').write_bytes(raw)
        if response.is_success:
            amount = usage_cost(json.loads(raw), rates, classification, decisions=decisions)
        return response
    except BaseException as exc:
        err_name = type(exc).__name__
        if folder:
            (folder / 'error.json').write_text(json.dumps(dict(error_type=err_name)), encoding='utf-8')
        raise
    finally:
        status = 'uncertain' if amount is None else 'settled'
        concurrent_budget.settle(token, amount, status=status)
        if folder:
            (folder / 'settlement.json').write_text(json.dumps(dict(status=status, http_status=status_code,
                ceiling=ceiling, dollars=amount if amount is not None else ceiling)), encoding='utf-8')
        if receipt_path is not None and rid is not None:
            served = model_receipts.served_model_from_response(raw_payload) if raw_payload else None
            try:
                model_receipts.record_outcome(
                    receipt_path,
                    receipt_id=rid,
                    event='settled' if status == 'settled' else ('error' if err_name else 'uncertain'),
                    stage=EXPERIMENT,
                    role=f'api_transport_{operation}',
                    route=str(request.url),
                    requested_model=body.get('model'),
                    served_model=served,
                    response_payload=raw_payload,
                    estimated_usd=ceiling,
                    settled_usd=amount,
                    local=False,
                    error=err_name,
                    metadata=dict(http_status=status_code),
                )
            except Exception:
                pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('start', 'finish'))
    parser.add_argument('run_id', nargs='?')
    args = parser.parse_args()
    if args.action == 'start':
        if args.run_id:
            parser.error('start takes no run ID')
        run_id = uuid.uuid4().hex
        folder = TRACE_ROOT / run_id
        (folder / 'api-calls').mkdir(parents=True, exist_ok=False)
        (folder / 'trace.json').write_text(
            json.dumps(dict(run_id=run_id, experiment=EXPERIMENT, status='RUNNING',
                            started_utc=datetime.now(timezone.utc).isoformat()), indent=2) + '\n',
            encoding='utf-8',
        )
        print(run_id)
    else:
        if not args.run_id:
            parser.error('finish requires the run ID')
        directory = trace_directory(args.run_id)
        incomplete = []
        for call in (directory / 'api-calls').glob('*'):
            settlement = call / 'settlement.json'
            if (not (call / 'response.json').is_file() or not settlement.is_file()
                    or json.loads(settlement.read_text(encoding='utf-8'))['status'] != 'settled'):
                incomplete.append(call.name)
        marker = directory / 'trace.json'
        meta = json.loads(marker.read_text(encoding='utf-8'))
        meta['status'] = 'FAILED' if incomplete else 'FINISHED'
        meta['finished_utc'] = datetime.now(timezone.utc).isoformat()
        meta['incomplete'] = incomplete
        marker.write_text(json.dumps(meta, indent=2) + '\n', encoding='utf-8')
        print(json.dumps(dict(run_id=args.run_id, incomplete=incomplete)))


if __name__ == '__main__':
    main()
