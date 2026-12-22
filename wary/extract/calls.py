"""One logged model call: the single call path every extraction layer and pipeline module uses.

    output, receipt_id = calls.call(instruction, text, schema, 'records', tags, max_output, model,
                                    experiment='wary-ingest', lane='kinds-open', checkpoint=out / 'calls' / f'{key}.json')

Cloud and local inference use api_billing. The run's dollar cap includes every call still out at its ceiling.
Exact request/response bytes, prompt digest, served-model provenance, and cost/usage are persisted to local
append-only JSONL receipts (`model_receipts.py`), and one row goes to the run's ledger.

checkpoint: a file for this exact request. Present with a response, it is read instead of calling, so a resumed run pays
for nothing it already has. The response is written there as soon as it arrives, before receipt outcome or ledger writes
can fail. A failed call writes no checkpoint, so it is asked again on the next run. key() gives the name the standing
layer has always used (model, instruction, text and schema), so existing caches still hit.

Reply not JSON: json.JSONDecodeError, after the call is logged and checkpointed (the response is kept; nothing is
guessed). Any other failure: RuntimeError after it is logged. A cap refusal: BudgetStop, before anything is sent.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import threading
import time

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.extract import model_receipts
from wary.intake import owner
from wary.intake.process_lock import atomic_write_text, locked

ROOT = owner.ROOT
# OpenAI pricing page, Tools (fetched 2026-10-30): "Web search (all models)" $10.00 / 1k calls, search content tokens
# billed at model rates (in usage). No Flex discount is listed for tool calls, so none is assumed.
SEARCH_DOLLARS = 0.01
PART_TOKENS = 30_000  # ceiling allowance per attached file or web search (the cap's estimate, not a price)
LEDGER_LOCK = threading.Lock()  # serializes ledger/in-flight accounting while calls run in parallel
IN_FLIGHT = {}                  # thread id -> ceiling of the call it has out, counted against the cap


class BudgetStop(Exception):
    pass


def _api_billing():
    if __package__:
        from wary.extract import api_billing as sb
        return sb
    from wary.extract import api_billing as sb
    return sb


def local(model: str) -> bool:
    return _api_billing().local_enabled(model)


def key(model: str, instruction: str, text: str, schema: dict, effort: str | None = None) -> str:
    """The checkpoint name for one exact request (the standing layer's cache key; an effort, when given, joins it)."""
    effort = owner.extraction_effort(model, effort)
    parts = (model, instruction, text, json.dumps(schema, sort_keys=True)) + ((effort,) if effort else ())
    return hashlib.sha256('\x1f'.join(parts).encode()).hexdigest()[:20]


def _receipt_path(*, ledger: Path | None = None, checkpoint: Path | None = None) -> Path:
    explicit = owner.env('MODEL_RECEIPTS')
    if explicit:
        return Path(explicit)
    if ledger is not None:
        return ledger.with_name('model-receipts.jsonl')
    if checkpoint is not None:
        return checkpoint.parent / 'model-receipts.jsonl'
    return model_receipts.receipt_path_for(None)


def _saved_tracking_id(saved: dict) -> str:
    _, ref = model_receipts.artifact_tracking_ref(saved)
    return ref or ''


def ingest_checkpoint(experiment: str, lane: str, tags: dict, body: dict, *, url: str | None = None) -> Path | None:
    """Identity of a complete logical dispatch inside this source's ingest run."""
    folder = owner.env('INGEST_CALL_CACHE')
    if not folder:
        return None
    sb = _api_billing()
    model = body['model']
    if url is not None:
        route = ['local', url]
    else:
        provider = sb.check_route(model)
        if provider == 'local':
            route = ['local', sb.local_chat_url(model)]
        elif owner.is_seat_provider(provider):
            route = [provider, model]
        elif provider == 'antigravity':
            adapter = sb._agy()
            model_id = adapter.resolve_model(model, (body.get('reasoning') or {}).get('effort'))
            route = ['antigravity', model_id, owner.env('AGY_PROFILE', adapter.DEFAULT_PROFILE)]
        elif sb.official_responses(provider):
            route = ['openai', sb.tier_wanted()]
        else:
            route = [provider, sb.provider_api_url(provider), owner.provider_config(provider).get('protocol')]
    identity = dict(body=body, route=route, experiment=experiment, lane=lane, tags=tags)
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()
    return Path(folder) / f'{digest}.json'


def load_checkpoint(path: Path | None) -> dict | None:
    return json.loads(path.read_text(encoding='utf-8')) if path is not None and path.exists() else None


def _save(path: Path, value: dict) -> None:
    """Temp then replace: a checkpoint is never torn."""
    atomic_write_text(path, json.dumps(value, indent=1, ensure_ascii=False))


def append_ledger_row(ledger: Path, row: dict, *, already_locked: bool = False) -> None:
    """Append one complete JSONL row under a cross-process ledger lock."""
    ledger.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(row) + '\n').encode('utf-8')
    if already_locked:
        with ledger.open('ab') as f:
            f.write(line)
            f.flush()
        return
    with locked(ledger.with_name(ledger.name + '.lock'), timeout=15):
        with ledger.open('ab') as f:
            f.write(line)
            f.flush()


def save_response(path: Path, data: dict, rid: str, *, model: str, note: dict | None = None,
                  served_model: str | None = None, model_mismatch: bool = False) -> None:
    """Save a returned response and its tracking receipt ID before validation."""
    payload = dict(note or {}, model=model, receipt_id=rid, response=data)
    if served_model:
        payload['served_model'] = served_model
    if model_mismatch:
        payload['model_mismatch'] = True
    _save(path, payload)


def _record_refused(receipt_path: Path, rid: str, *, stage: str, role: str, prompt_sha: str | None,
                    source_ref: str | None, route: str | None, model: str, local_call: bool,
                    error: str) -> None:
    """Record a pre-send refusal without masking the refusal exception."""
    try:
        model_receipts.record_outcome(
            receipt_path,
            receipt_id=rid,
            event='refused_before_send',
            stage=stage,
            role=role,
            prompt_sha256=prompt_sha,
            source_ref=source_ref,
            route=route,
            requested_model=model,
            local=local_call,
            error=error,
        )
    except Exception as exc:
        print(f'Could not record refused receipt {rid}: {exc}', file=sys.stderr, flush=True)


def reply_text(data: dict) -> str:
    """The model's text from a Responses API body or a local chat completion."""
    if 'choices' in data:
        return data['choices'][0]['message']['content']
    return ''.join(c.get('text', '') for o in data.get('output', []) if o.get('type') == 'message'
                   for c in o.get('content', []))


def parse(data: dict, receipt_id: str | None) -> dict:
    """The reply as JSON. A local reply that ran on to max_tokens inside a string is not JSON:
    the error names why it stopped and the receipt that holds it."""
    if reason := _api_billing().schema_failure(data):
        raise json.JSONDecodeError(f'{reason} (receipt {receipt_id})', reply_text(data), 0)
    try:
        return json.loads(reply_text(data))
    except json.JSONDecodeError as exc:
        stopped = (data.get('choices') or [{}])[0].get('finish_reason') if 'choices' in data else data.get('status')
        raise json.JSONDecodeError(f'{exc.msg} (stopped: {stopped}; receipt {receipt_id})', exc.doc, exc.pos) from None


def _route_label(sb, model: str, *, is_local: bool) -> str:
    if is_local:
        return sb.local_chat_url(model)
    provider = sb.check_route(model)
    if provider in ('antigravity', *owner.SEAT_PROVIDERS):
        return provider
    if sb.official_responses(provider):
        return sb.provider_api_url(provider) + '/responses'
    return sb.provider_api_url(provider) + '/chat/completions'


def call(instruction: str, text: str, schema: dict, schema_name: str, tags: dict, max_output: int, model: str, *,
         experiment: str, lane: str, effort: str | None = None, local_default_effort: str | None = None,
         parts: list | None = None, tools: list | None = None,
         checkpoint: Path | None = None, note: dict | None = None) -> tuple[dict, str]:
    """(parsed output, receipt_id). note: fields kept in the checkpoint beside the response (ref, window, kinds)."""
    saved = load_checkpoint(checkpoint)
    if saved is not None:
        rid = _saved_tracking_id(saved)
        if 'output' in saved:
            return saved['output'], rid
        return parse(saved['response'], rid), rid
    sb = _api_billing()
    body = dict(model=model, max_output_tokens=max_output, store=False,
                text={'format': {'type': 'json_schema', 'name': schema_name, 'schema': schema, 'strict': True}})
    if effort := owner.extraction_effort(model, effort):
        body['reasoning'] = {'effort': effort}
    is_local = local(model)
    if not is_local and sb.uses_explicit_cache(model):
        # Cache only the static instruction prefix; keep the unique conversation body uncached.
        sb.with_cache(body, instruction, '\n\n' + text, parts=parts)
    else:
        body['instructions'] = instruction
        if parts:  # an image or PDF the model reads itself, beside the text
            body['input'] = [{'role': 'user', 'content': [{'type': 'input_text', 'text': text}, *parts]}]
        else:
            body['input'] = text
    if tools:
        body['tools'] = tools
    from wary.intake import scrub as _scrub
    _scrub.assert_dispatch_screen_clean(body, label=f'stage-3 {lane} dispatch')
    prompt_sha = model_receipts.prompt_digest(instruction)
    if is_local:
        return _local(
            body, schema_name, tags, experiment, lane, checkpoint, note,
            prompt_sha=prompt_sha, local_default_effort=local_default_effort,
        )
    if checkpoint is None:
        checkpoint = ingest_checkpoint(experiment, lane, tags, body)
        saved = load_checkpoint(checkpoint)
        if saved is not None:
            rid = _saved_tracking_id(saved)
            output = parse(saved['response'], rid)
            if tools:
                _add_search_receipts(output, saved['response'])
            return output, rid
    ledger_raw = owner.env('LEDGER')
    if not ledger_raw:
        raise KeyError('WARY_LEDGER')
    cap_raw = owner.env('BUDGET_DOLLARS')
    if cap_raw is None:
        raise KeyError('WARY_BUDGET_DOLLARS')
    ledger = Path(ledger_raw)
    cap = float(cap_raw)
    receipt_path = _receipt_path(ledger=ledger, checkpoint=checkpoint)
    route = _route_label(sb, model, is_local=False)
    # A file or a web search reads text the character count can't see: allow for PART_TOKENS more per file or search.
    extra = PART_TOKENS * (len(parts or []) + len(tools or []))
    ceiling = (sb.ceiling(len(instruction) + len(text) + len(json.dumps(schema)) + extra, max_output, model=model)
               * sb.price_multiplier(model))
    me = threading.get_ident()
    source_ref = tags.get('ref') if isinstance(tags, dict) else None
    with LEDGER_LOCK:
        spent = sum(json.loads(x)['dollars'] for x in ledger.read_text(encoding='utf-8').split('\n') if x.strip()) \
            if ledger.exists() else 0.0
        out = sum(IN_FLIGHT.values())
        if spent + out + ceiling > cap:
            # 'budget: refused' is what ingest reads as a budget stop for the whole batch.
            raise BudgetStop(f'budget: refused: {spent:.4f} spent, {out:.4f} out, this call up to {ceiling:.4f}, cap {cap}')
        IN_FLIGHT[me] = ceiling
    try:
        intent = model_receipts.record_intent(
            receipt_path,
            stage=experiment,
            role=lane,
            prompt_sha256=prompt_sha,
            source_ref=source_ref,
            route=route,
            requested_model=model,
            request_payload=json.dumps(body, ensure_ascii=False, sort_keys=True),
            estimated_usd=ceiling,
            local=False,
            metadata=dict(tags=tags, schema_name=schema_name, **({'reasoning_effort': effort} if effort else {})),
        )
    except Exception:
        with LEDGER_LOCK:
            IN_FLIGHT.pop(me, None)
        raise
    rid = intent['receipt_id']
    start, status, stop = time.perf_counter(), 'FINISHED', None
    try:
        data = sb.post_responses(body)
    except sb.NOT_SENT as exc:
        with LEDGER_LOCK:
            IN_FLIGHT.pop(me, None)
        _record_refused(receipt_path, rid, stage=experiment, role=lane, prompt_sha=prompt_sha,
                        source_ref=source_ref, route=route, model=model, local_call=False, error=str(exc))
        raise
    except SystemExit as exc:
        if not str(exc.code).startswith('served at service_tier') or not getattr(exc, 'response', None):
            with LEDGER_LOCK:
                IN_FLIGHT.pop(me, None)
            _record_refused(receipt_path, rid, stage=experiment, role=lane, prompt_sha=prompt_sha,
                            source_ref=source_ref, route=route, model=model, local_call=False, error=str(exc))
            raise
        # Served and billed at a tier that is not flex: keep and charge what was paid for, then stop.
        data, status, stop = exc.response, 'FAILED', exc
    except Exception as exc:  # noqa: BLE001 - logged, then raised
        data, status = dict(error=repr(exc)), 'FAILED'
    seconds = time.perf_counter() - start
    meta_block = data.get('_wary') or {}
    served_model = meta_block.get('served_model') or meta_block.get('resolved_model') or model_receipts.served_model_from_response(data)
    mismatch = model_receipts.check_served_model(model, served_model, local=False, stage=f'{experiment}/{lane}', warn=False)
    if checkpoint is not None and status == 'FINISHED':
        save_response(checkpoint, data, rid, model=model, note=note, served_model=served_model, model_mismatch=mismatch)
    tier = meta_block.get('tier') or data.get('service_tier')
    dollars = sb.cost(data.get('usage'), tier=tier, model=model) if data.get('usage') else 0.0
    searches = sum(o.get('type') == 'web_search_call' for o in data.get('output', []))
    if not sb.antigravity_enabled(model):
        dollars += searches * SEARCH_DOLLARS
    with LEDGER_LOCK:
        try:
            # The charge first: a store that fails below must not leave a paid call uncounted or its ceiling held.
            append_ledger_row(
                ledger,
                dict(tags, at=time.time(), lane=lane, model=model, served_model=served_model,
                     model_mismatch=mismatch, receipt_id=rid, tier=tier, searches=searches,
                     usage=data.get('usage'), dollars=dollars, seconds=seconds, status=status),
            )
        finally:
            IN_FLIGHT.pop(me, None)
    wire = sb.chat_payload(body) if meta_block.get('protocol') == 'chat_completions' else body
    model_receipts.record_outcome(
        receipt_path,
        receipt_id=rid,
        event='settled' if status == 'FINISHED' else 'error',
        stage=experiment,
        role=lane,
        prompt_sha256=prompt_sha,
        source_ref=source_ref,
        route=route,
        requested_model=model,
        served_model=served_model,
        model_mismatch=mismatch,
        service_tier=tier,
        response_payload=json.dumps(data, ensure_ascii=False, sort_keys=True),
        usage=data.get('usage'),
        estimated_usd=ceiling,
        settled_usd=dollars,
        local=False,
        error=str(data.get('error')) if status != 'FINISHED' else None,
        metadata=dict(tags=tags, seconds=seconds, searches=searches),
    )
    model_receipts.maybe_mirror_mlflow(
        experiment=experiment,
        run_name=f'{lane}:{rid}',
        tags=dict(tags, model=model, receipt_id=rid, **({'served_model': served_model} if served_model else {})),
        metrics=dict(seconds=seconds, dollars=dollars),
        artifacts={'request.json': json.dumps(wire, ensure_ascii=False), 'response.json': json.dumps(data, ensure_ascii=False)},
    )
    if stop is not None:
        raise stop
    if status != 'FINISHED':
        raise RuntimeError(f'{schema_name} call failed ({tags}): {data.get("error")}')
    output = parse(data, rid)
    if tools:
        _add_search_receipts(output, data)
    return output, rid


def _add_search_receipts(output: dict, data: dict) -> None:
    """Keep what the search opened from the response itself."""
    output['_sources'] = sorted({a['url'] for o in data.get('output', []) if o.get('type') == 'message'
                                 for c in o.get('content', []) for a in c.get('annotations', [])
                                 if a.get('type') == 'url_citation'})
    output['_searches'] = [o.get('action') for o in data.get('output', []) if o.get('type') == 'web_search_call']


def _local(logical, schema_name, tags, experiment, lane, checkpoint, note, *, prompt_sha: str | None = None,
           local_default_effort: str | None = None):
    """Log and checkpoint one schema-constrained local call."""
    sb = _api_billing()
    model = logical['model']
    body = sb.chat_payload(logical)
    if body.get('tools'):
        raise sb.NotSentError('The local extraction path does not support tools')
    body.pop('reasoning_effort', None)
    default_effort = str(local_default_effort or '').strip() or None
    effort = owner.local_reasoning_effort(model) or default_effort
    if effort:
        body['reasoning_effort'] = effort
    body['temperature'] = 0
    body = sb.apply_local_reasoning_guard(body)
    if checkpoint is None:
        checkpoint = ingest_checkpoint(experiment, lane, tags, body)
        saved = load_checkpoint(checkpoint)
        if saved is not None:
            rid = _saved_tracking_id(saved)
            return parse(saved['response'], rid), rid
    ledger_raw = owner.env('LEDGER')
    ledger = Path(ledger_raw) if ledger_raw else None
    receipt_path = _receipt_path(ledger=ledger, checkpoint=checkpoint)
    route = _route_label(sb, model, is_local=True)
    source_ref = tags.get('ref') if isinstance(tags, dict) else None
    intent = model_receipts.record_intent(
        receipt_path,
        stage=experiment,
        role=lane,
        prompt_sha256=prompt_sha,
        source_ref=source_ref,
        route=route,
        requested_model=model,
        request_payload=json.dumps(body, ensure_ascii=False, sort_keys=True),
        local=True,
        metadata=dict(tags=tags, schema_name=schema_name, **({'reasoning_effort': effort} if effort else {})),
    )
    rid = intent['receipt_id']
    start, status = time.perf_counter(), 'FINISHED'
    try:
        body, data, meta = sb.post_local_chat(
            body['messages'], body['max_tokens'], model=model,
            response_format=body.get('response_format'),
            temperature=body['temperature'],
            reasoning_effort=body.get('reasoning_effort'),
            budget_body=logical,
        )
        data = dict(data, _wary=dict(data.get('_wary') or {}, **meta))
    except sb.NOT_SENT as exc:
        _record_refused(receipt_path, rid, stage=experiment, role=lane, prompt_sha=prompt_sha,
                        source_ref=source_ref, route=route, model=model, local_call=True, error=str(exc))
        raise
    except Exception as exc:  # noqa: BLE001 - logged, then raised
        data, status = dict(error=repr(exc), body=exc.read().decode(errors='replace')[:2000] if hasattr(exc, 'read') else ''), 'FAILED'
    seconds = time.perf_counter() - start
    meta_block = data.get('_wary') or {}
    served_model = meta_block.get('served_model') or meta_block.get('resolved_model') or model_receipts.served_model_from_response(data)
    mismatch = model_receipts.check_served_model(model, served_model, local=True, stage=f'{experiment}/{lane}', warn=True)
    if checkpoint is not None and status == 'FINISHED':
        save_response(checkpoint, data, rid, model=model, note=note, served_model=served_model, model_mismatch=mismatch)
    with LEDGER_LOCK:
        if ledger is not None:
            append_ledger_row(
                ledger,
                dict(tags, at=time.time(), lane=lane, model=model, served_model=served_model,
                     model_mismatch=mismatch, receipt_id=rid, usage=data.get('usage'),
                     dollars=0.0, seconds=seconds, status=status),
            )
    model_receipts.record_outcome(
        receipt_path,
        receipt_id=rid,
        event='settled' if status == 'FINISHED' else 'error',
        stage=experiment,
        role=lane,
        prompt_sha256=prompt_sha,
        source_ref=source_ref,
        route=route,
        requested_model=model,
        served_model=served_model,
        model_mismatch=mismatch,
        response_payload=json.dumps(data, ensure_ascii=False, sort_keys=True),
        usage=data.get('usage'),
        local=True,
        error=str(data.get('error')) if status != 'FINISHED' else None,
        metadata=dict(tags=tags, seconds=seconds),
    )
    model_receipts.maybe_mirror_mlflow(
        experiment=experiment,
        run_name=f'{lane}:{rid}',
        tags=dict(tags, model=model, local='true', receipt_id=rid, **({'served_model': served_model} if served_model else {})),
        metrics=dict(seconds=seconds, dollars=0.0),
        artifacts={'request.json': json.dumps(body, ensure_ascii=False), 'response.json': json.dumps(data, ensure_ascii=False)},
    )
    if status != 'FINISHED':
        raise RuntimeError(f'{schema_name} call failed ({tags}): {data.get("error")}')
    return parse(data, rid), rid
