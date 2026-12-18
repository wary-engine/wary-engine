"""Runtime transport, journal, and tool-schema helpers for Librarian reconciliation."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import importlib
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import ValidationError


def _load_httpx():
    """Match the HTTP client library used by the installed openai package (`httpx` or `httpx2`)."""
    try:
        from openai import DefaultAsyncHttpxClient
        for base in DefaultAsyncHttpxClient.__mro__:
            root = base.__module__.split('.', 1)[0]
            if root in ('httpx', 'httpx2'):
                return importlib.import_module(root)
    except Exception:
        pass
    try:
        import httpx as mod
        return mod
    except ImportError:
        import httpx2 as mod
        return mod


httpx = _load_httpx()

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.extract import api_billing
from wary.extract import concurrent_budget
from wary.extract import gpu
from wary.extract import model_receipts
from wary.intake import holds, owner

ROLE = ContextVar('memory_agent_role', default='unknown')
CPU_INFERENCE_TIMEOUT = 480


@contextmanager
def job_owner(folder):
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / 'owner.lock').open('a+b') as stream:
        stream.seek(0, 2)
        if stream.tell() == 0:
            stream.write(b'0')
            stream.flush()
        stream.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == 'nt':
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


class CooperativeYieldRequested(RuntimeError):
    """Raised when an owner cooperative GPU yield request asks a batch job to stop before the next model call."""

    def __init__(self, message: str, *, request: dict | None = None):
        super().__init__(message)
        self.request = dict(request) if isinstance(request, dict) else {}


def _billable_usage(usage: object) -> dict | None:
    """Return usable chat/Responses token counts, or None for an unknown charge."""
    if not isinstance(usage, dict):
        return None
    inputs = usage.get('input_tokens', usage.get('prompt_tokens'))
    outputs = usage.get('output_tokens', usage.get('completion_tokens'))
    details = usage.get('input_tokens_details', usage.get('prompt_tokens_details'))
    if details is None:
        details = {}
    if not isinstance(details, dict):
        return None
    cached = details.get('cached_tokens')
    written = details.get('cache_write_tokens')
    cached = 0 if cached is None else cached
    written = 0 if written is None else written
    if any(type(value) is not int or value < 0 for value in (inputs, outputs, cached, written)):
        return None
    if cached + written > inputs:
        return None
    return dict(input_tokens=inputs, output_tokens=outputs,
                input_tokens_details=dict(cached_tokens=cached, cache_write_tokens=written))


class LoggedLocalTransport(httpx.AsyncBaseTransport):
    yield_target: str | None = 'reconcile'
    is_local: bool = True

    def __init__(self, journal, pause_after):
        self.journal, self.pause_after, self.new_calls = journal, pause_after, 0
        self.stop_folder = journal.folder
        self.inner = httpx.AsyncHTTPTransport(retries=0)
        self.provider: str | None = 'local'
        self.max_dollars: float | None = None

    def _receipt_path(self) -> Path:
        return self.journal.folder / 'model-receipts.jsonl'

    def inference_owner(self, role):
        return gpu.owner(f'memory agent {role}', wait=1)

    def check_stop(self):
        for folder in {self.journal.folder, self.stop_folder}:
            stop = folder / 'stop.requested'
            if stop.exists():
                self.journal.event('stop_requested', dict(reason=stop.read_text(encoding='utf-8')))
                raise RuntimeError('Requested stop before next model dispatch; completed responses retained')
        if self.is_local and not getattr(self, '_parent_holds_gpu_lease', False) and self.yield_target:
            req = gpu.active_yield_request(target=self.yield_target)
            if req is not None:
                reason = str(req.get('reason') or 'Owner requested GPU yield')
                self.journal.event('yield_requested', dict(
                    reason=reason,
                    requested_by=req.get('requested_by'),
                    target=req.get('target'),
                    request_id=req.get('request_id'),
                ))
                self.journal.event('request_not_sent', dict(reason=reason, yield_request=req))
                raise CooperativeYieldRequested(
                    f'Cooperative GPU yield requested ({reason}); completed responses retained',
                    request=req,
                )

    @staticmethod
    def _prompt_sha(body: dict) -> str | None:
        msgs = body.get('messages')
        if isinstance(msgs, list):
            for msg in msgs:
                if isinstance(msg, dict) and msg.get('role') == 'system' and isinstance(msg.get('content'), str):
                    return model_receipts.prompt_digest(msg['content'])
        return None

    def model_endpoint(self, model):
        return owner.local_llm_url(model)

    def _validate_request_origin(self, request, body: dict) -> str:
        endpoint = self.model_endpoint(body.get('model'))
        expected = urlsplit(endpoint)
        expected_scheme = (expected.scheme or 'http').lower()
        expected_host = (expected.hostname or '').strip('[]').lower()
        expected_port = expected.port or (443 if expected_scheme == 'https' else 80)
        req_scheme = (request.url.scheme or '').lower()
        req_host = (request.url.host or '').strip('[]').lower()
        req_port = request.url.port or (443 if req_scheme == 'https' else 80)
        if self.is_local:
            if req_scheme != 'http' or req_host != expected_host or req_port != expected_port:
                raise ValueError('Local inference requires the configured loopback model endpoint')
        else:
            if req_scheme != expected_scheme or req_host != expected_host or req_port != expected_port:
                raise ValueError(
                    f'Refusing request to unexpected endpoint {req_scheme}://{req_host}:{req_port}; '
                    f'expected {expected_scheme}://{expected_host}:{expected_port}'
                )
        return endpoint

    def _spent_dollars(self) -> float:
        rows = self.journal.db.execute("SELECT payload FROM events WHERE kind='model_cost'").fetchall()
        total = 0.0
        for (raw_payload,) in rows:
            try:
                data = json.loads(raw_payload)
                charge = data.get('settled_usd')
                if charge is None:
                    charge = data.get('estimated_usd')
                elif 'status' not in data and data.get('estimated_usd'):
                    # Check the saved reply in older jobs, which could book missing or partial usage as actual.
                    row = self.journal.db.execute('SELECT response FROM calls WHERE id=?', (data.get('call_id'),)).fetchone()
                    reply = json.loads(row[0]) if row and row[0] else {}
                    if _billable_usage(reply.get('usage')) is None:
                        charge = data['estimated_usd']
                total += float(charge or 0.0)
            except (TypeError, ValueError):
                continue
        return total

    def _estimate_call_usd(self, body: dict) -> float:
        if self.is_local:
            return 0.0
        prompt_chars = len(json.dumps(body.get('messages') or [], ensure_ascii=False))
        if body.get('tools'):
            prompt_chars += len(json.dumps(body['tools'], ensure_ascii=False))
        max_out = int(body.get('max_tokens') or body.get('max_completion_tokens') or self.journal.config['max_output_tokens'])
        return float(api_billing.ceiling(prompt_chars, max_out, model=body.get('model'), provider=self.provider))

    def _settle_call_usd(self, body: dict, usage: dict | None) -> float | None:
        if self.is_local:
            return 0.0
        normalized = _billable_usage(usage)
        if normalized is None:
            return None
        return float(api_billing.cost(normalized, model=body.get('model'), provider=self.provider))

    async def handle_async_request(self, request):
        raw = (await request.aread()).decode('utf-8')
        body = json.loads(raw)
        endpoint = self._validate_request_origin(request, body)
        cached = self.journal.db.execute('SELECT id,state,response FROM calls WHERE request=?',
            (json.dumps(body, ensure_ascii=False),)).fetchone()
        if cached:
            if cached[1] != 'complete':
                raise RuntimeError('Unresolved previous request: reconcile before resuming')
            self.journal.event('model_replay', dict(call_id=cached[0], role=ROLE.get()))
            return httpx.Response(200, json=json.loads(cached[2]), request=request)
        if self.pause_after is not None and self.new_calls >= self.pause_after:
            raise RuntimeError('Requested checkpoint pause before next model dispatch; resume same job')
        self.check_stop()
        estimated_usd = self._estimate_call_usd(body)
        if not self.is_local and self.max_dollars is not None:
            spent = self._spent_dollars()
            if spent + estimated_usd > self.max_dollars:
                raise api_billing.NotSentError(
                    f'Librarian spend cap reached before dispatch: spent=${spent:.4f}, '
                    f'estimated=${estimated_usd:.4f}, cap=${self.max_dollars:.4f}'
                )
        role = ROLE.get()
        try:
            if not self.is_local or getattr(self, 'cpu_only', False) or getattr(self, '_parent_holds_gpu_lease', False):
                lease_ctx = nullcontext()
            else:
                from wary.extract.shared_gateway import shared_route
                adm = owner.endpoint_admission(endpoint, model=body.get('model'))
                if shared_route(endpoint) or adm['mode'] in ('none', 'gateway'):
                    lease_ctx = nullcontext()
                elif adm['pool'] != 'default' or adm['mode'] == 'lanes':
                    lease_ctx = gpu.inference_owner(
                        endpoint,
                        getattr(self, 'lease_label', f'memory agent {role}'),
                        wait=float(owner.env('GPU_WAIT') or 'inf') if isinstance(self, QueuedLocalTransport) else 1,
                        check_wait=self.check_stop if isinstance(self, QueuedLocalTransport) else None,
                        model=body.get('model'),
                    )
                else:
                    lease_ctx = self.inference_owner(role)
            with lease_ctx:
                self.check_stop()
                return await self._dispatch(request, raw, body, role, estimated_usd=estimated_usd)
        except gpu.Busy as exc:
            self.journal.event('gpu_wait_expired', dict(role=role, reason=str(exc)))
            raise

    async def _dispatch(self, request, raw, body, role, *, estimated_usd: float = 0.0):
        # Replays return above, before GPU admission or budget reservation. When
        # scheduled ingestion supplies its shared ledger, every new Librarian
        # call (including zero-dollar local inference) consumes that allowance.
        try:
            reservation = concurrent_budget.reserve(estimated_usd, body)
        except holds.NightlyGateClosed as exc:
            self.journal.event('request_not_sent', dict(reason=str(exc), nightly_gate=exc.gate))
            raise CooperativeYieldRequested(str(exc), request=dict(reason=str(exc), nightly_gate=exc.gate)) from None
        except (SystemExit, Exception) as exc:
            self.journal.event('request_not_sent', dict(reason=str(exc), operation='budget_reservation'))
            raise api_billing.NotSentError(str(exc)) from None
        try:
            response = await self._dispatch_admitted(request, raw, body, role,
                                                     estimated_usd=estimated_usd)
        except BaseException:
            try:
                concurrent_budget.settle(reservation, 0.0 if self.is_local else None,
                                         status='uncertain', note='Librarian dispatch did not return a verified response')
            except Exception:
                # Keep the original failure; the open ceiling blocks resumption
                # until the normal concurrent-budget reconciliation procedure.
                pass
            raise
        data = json.loads(response.content)
        amount = self._settle_call_usd(body, data.get('usage'))
        concurrent_budget.settle(reservation, amount,
                                 status='uncertain' if amount is None else 'settled')
        return response

    async def _dispatch_admitted(self, request, raw, body, role, *, estimated_usd: float = 0.0):
        encoded = json.dumps(body, ensure_ascii=False, sort_keys=True)
        call_id = self.journal.reserve(role, body)
        folder = self.journal.folder / 'calls' / str(call_id)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'request.txt').write_text(raw, encoding='utf-8')
        (folder / 'request.json').write_text(encoded, encoding='utf-8')
        receipt_path = self._receipt_path()
        prompt_sha = self._prompt_sha(body)
        requested_model = body.get('model')
        intent = model_receipts.record_intent(
            receipt_path,
            stage='wary-librarian',
            role=f'librarian:{role}',
            prompt_sha256=prompt_sha,
            run_id=str(call_id),
            route=str(request.url),
            requested_model=requested_model,
            request_payload=encoded,
            estimated_usd=estimated_usd,
            local=self.is_local,
        )
        rid = intent['receipt_id']
        response_raw: bytes | None = None
        served_model: str | None = None
        mismatch = False
        try:
            response = await self.inner.handle_async_request(request)
            response_raw = await response.aread()
            (folder / 'response.txt').write_bytes(response_raw)
            data = json.loads(response_raw)
            (folder / 'response.json').write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
            served_model = model_receipts.served_model_from_response(data)
            mismatch = model_receipts.check_served_model(
                requested_model, served_model, local=self.is_local, stage=f'librarian/{role}',
            )
            if mismatch:
                self.journal.event('model_mismatch', dict(call_id=call_id, role=role,
                                                          requested_model=requested_model, served_model=served_model))
            if response.status_code != 200:
                label = 'Local' if self.is_local else 'Configured'
                raise RuntimeError(f'{label} provider HTTP {response.status_code}; see response artifact')
            usage = data.get('usage') if isinstance(data, dict) else None
            settled_usd = self._settle_call_usd(body, usage)
            cost_event = 'uncertain' if settled_usd is None else 'settled'
            if not self.is_local:
                self.journal.event('model_cost', dict(
                    call_id=call_id, provider=self.provider, model=requested_model,
                    estimated_usd=estimated_usd, settled_usd=settled_usd, status=cost_event,
                ))
            model_receipts.record_outcome(
                receipt_path,
                receipt_id=rid,
                event=cost_event,
                stage='wary-librarian',
                role=f'librarian:{role}',
                prompt_sha256=prompt_sha,
                run_id=str(call_id),
                route=str(request.url),
                requested_model=requested_model,
                served_model=served_model,
                model_mismatch=mismatch,
                response_payload=response_raw,
                usage=usage,
                estimated_usd=estimated_usd,
                settled_usd=settled_usd,
                local=self.is_local,
            )
            self.journal.complete(call_id, data)
            self.new_calls += 1
            return httpx.Response(response.status_code, content=response_raw,
                                  headers={'content-type': 'application/json'}, request=request)
        except BaseException as exc:
            error_type = type(exc).__name__
            message = str(exc) or error_type
            journal_path = f'calls/{call_id}/error.json'
            self.journal.save(journal_path, {'error': message, 'type': error_type})
            try:
                model_receipts.record_outcome(
                    receipt_path,
                    receipt_id=rid,
                    event='error',
                    stage='wary-librarian',
                    role=f'librarian:{role}',
                    prompt_sha256=prompt_sha,
                    run_id=str(call_id),
                    route=str(request.url),
                    requested_model=requested_model,
                    served_model=served_model,
                    model_mismatch=mismatch,
                    response_payload=response_raw,
                    estimated_usd=estimated_usd,
                    local=self.is_local,
                    error=message,
                )
            except Exception:
                pass
            raise

    async def aclose(self):
        await self.inner.aclose()


def queued_gpu_owner(label, *, check_wait=None):
    """Queue behind the shared machine lease, with an optional operator wait limit in seconds."""
    return gpu.owner(label, wait=float(owner.env('GPU_WAIT') or 'inf'), check_wait=check_wait)


class QueuedLocalTransport(LoggedLocalTransport):
    def __init__(self, journal, pause_after, *, lease_label, cpu_only=False):
        super().__init__(journal, pause_after)
        self.lease_label = lease_label
        self.cpu_only = cpu_only

    def inference_owner(self, role):
        if self.cpu_only:
            return nullcontext()
        return queued_gpu_owner(self.lease_label, check_wait=self.check_stop)


class LoggedChatTransport(QueuedLocalTransport):
    """Unified journaled HTTP transport for V1 reconciliation across local, cloud, and BYOM endpoints."""

    def __init__(
        self,
        journal,
        pause_after=None,
        *,
        endpoint_url: str,
        local: bool = True,
        lease_label: str = 'Live Librarian',
        cpu_only: bool = False,
        provider: str | None = None,
        max_dollars: float | None = None,
    ):
        super().__init__(journal, pause_after, lease_label=lease_label, cpu_only=cpu_only)
        self.endpoint_url = endpoint_url
        self.is_local = bool(local)
        self.provider = provider or ('local' if self.is_local else owner.active_provider())
        self.max_dollars = max_dollars

    def model_endpoint(self, model):
        return self.endpoint_url


def _field_path(loc):
    path = ''
    for part in loc:
        if isinstance(part, int):
            path += f'[{part}]'
        else:
            path += ('.' if path else '') + str(part)
    return path or '(arguments)'


def _validation_rows(exc):
    # Location, error type and Pydantic's message only: supplied values are never echoed.
    return [dict(field=_field_path(row.get('loc') or ()), type=row.get('type'), message=row.get('msg'))
            for row in exc.errors(include_url=False, include_input=False)]


def _decode_row(exc):
    return dict(field='(arguments)', type='json_invalid', message=exc.msg,
                line=exc.lineno, column=exc.colno, position=exc.pos)


def format_tool_input_error(tool_name: str, error: BaseException, *, limits: dict[str, str] | None = None) -> str:
    """Return a structured, echo-free tool-argument error for plain-OpenAI tool loops."""
    if isinstance(error, ValidationError):
        fields = _validation_rows(error)
        detail = f'Invalid arguments for {tool_name}'.rstrip()
    elif isinstance(error, json.JSONDecodeError):
        fields = [_decode_row(error)]
        detail = f'Invalid JSON input for tool {tool_name}'.rstrip()
    elif isinstance(error, ValueError):
        fields = []
        detail = str(error)
    else:
        raise error
    out: dict[str, object] = dict(status='invalid_arguments', error=detail, field_errors=fields)
    if limits:
        out['limits'] = limits
    return json.dumps(out, ensure_ascii=False)


def inline_tool_schema(schema):
    """Expose local Pydantic references to the installed model's tool template.

    Keep constraints intact. Recursive or external definitions are not supported
    by this bounded adapter and must not be silently weakened.
    """
    def visit(value, active=()):
        if isinstance(value, list):
            return [visit(item, active) for item in value]
        if not isinstance(value, dict):
            return value
        if '$ref' in value:
            ref = value['$ref']
            if not ref.startswith('#/$defs/') or ref in active:
                raise ValueError('unsupported_or_recursive_tool_schema_reference')
            definition = schema['$defs'][ref.removeprefix('#/$defs/')]
            resolved = visit(definition, active + (ref,))
            # Preserve ref siblings rather than replace their constraints.
            siblings = {key: visit(item, active) for key, item in value.items() if key != '$ref'}
            return dict(allOf=[resolved, siblings]) if siblings else resolved
        return {key: visit(item, active) for key, item in value.items() if key != '$defs'}
    return visit(schema)
