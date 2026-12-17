"""Append-only local JSONL model-call receipts (stdlib-only, zero MLflow dependency).

Preserves exact request/response bytes, SHA-256 digests, route metadata (without
secrets), usage, and cost/settlement status across extraction, identity, currency,
hook, and Librarian callers. Optional private MLflow mirrors can consume the same
recorded bytes without making MLflow a runtime requirement for public V1 installs.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
from urllib.parse import urlsplit, urlunsplit
import uuid

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner
from wary.intake import process_lock


SCHEMA_VERSION = 'wary-model-receipt-v1'
VALID_EVENTS = frozenset({'intent', 'settled', 'refused_before_send', 'uncertain', 'error', 'feedback'})
VALID_CONTENT_MODES = frozenset({'exact', 'metadata_only'})
VALID_COST_STATUSES = frozenset({'local_zero', 'settled', 'estimated', 'unknown'})

_SECRET_HEADER_RE = re.compile(
    r'(?i)^(?:authorization|proxy-authorization|x-api-key|x-goog-api-key|api-key|openai-api-key|cookie|set-cookie)$'
)
_BEARER_TOKEN_RE = re.compile(r'(?i)\b(?:bearer\s+[A-Za-z0-9._~+/=-]{8,}|sk-[A-Za-z0-9_-]{12,})')


class ReceiptError(RuntimeError):
    """Base error for durable model-receipt operations."""


class ReceiptWriteError(ReceiptError):
    """Raised when a pre-send intent or outcome cannot be durably written."""


class ReceiptIntegrityError(ReceiptError):
    """Raised when stored receipt bytes fail SHA-256 or contract verification."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')


def _to_bytes(payload: bytes | str | None) -> bytes | None:
    if payload is None:
        return None
    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, str):
        return payload.encode('utf-8')
    raise TypeError(f'Payload must be bytes, str, or None; got {type(payload).__name__}')


def _sha256_hex(raw: bytes | None) -> str | None:
    if raw is None:
        return None
    return hashlib.sha256(raw).hexdigest()


def prompt_digest(text: bytes | str | None) -> str | None:
    """Return SHA-256 hex digest of a prompt/instruction template for receipt tracking."""
    return _sha256_hex(_to_bytes(text))


def receipt_path_for(run_dir: Path | str | None, name: str = 'model-receipts.jsonl') -> Path:
    """Return the canonical JSONL receipt path for a run directory or repo state."""
    if run_dir is None:
        return owner.ROOT / 'data/state' / name
    return Path(run_dir) / name


def served_model_from_response(payload: Any) -> str | None:
    """Extract the HTTP response's actual `"model"` field from a dict or JSON payload."""
    data = payload
    if isinstance(payload, (bytes, str)):
        try:
            data = json.loads(payload.decode('utf-8') if isinstance(payload, bytes) else payload)
        except (UnicodeDecodeError, ValueError):
            return None
    if isinstance(data, dict):
        model = data.get('model')
        if isinstance(model, str) and model.strip():
            return model.strip()
    return None


def check_served_model(
    requested_model: str | None,
    served_model: str | None,
    *,
    local: bool,
    stage: str = '',
    warn: bool = True,
) -> bool:
    """Return True when a local endpoint answered with a different model ID than requested."""
    req = (requested_model or '').strip()
    srv = (served_model or '').strip()
    mismatch = bool(local and req and srv and req != srv)
    if mismatch and warn:
        label = f' [{stage}]' if stage else ''
        print(
            f'WARNING{label}: local model mismatch — requested {req!r}, endpoint served {srv!r}',
            file=sys.stderr,
        )
    return mismatch


def _encode_payload(raw: bytes | None, content_mode: str) -> tuple[str | None, str | None, str | None]:
    """Return (sha256_hex, utf8_text_or_none, b64_or_none) losslessly."""
    if raw is None:
        return None, None, None
    digest = _sha256_hex(raw)
    if content_mode == 'metadata_only':
        return digest, None, None
    try:
        return digest, raw.decode('utf-8'), None
    except UnicodeDecodeError:
        return digest, None, base64.b64encode(raw).decode('ascii')


def decode_payload(record: dict[str, Any], prefix: str) -> bytes | None:
    """Reconstruct exact request or response bytes from a receipt record."""
    text = record.get(f'{prefix}_text')
    b64 = record.get(f'{prefix}_b64')
    if text is not None and b64 is not None:
        raise ReceiptIntegrityError(f'Receipt contains both {prefix}_text and {prefix}_b64')
    if text is not None:
        if not isinstance(text, str):
            raise ReceiptIntegrityError(f'Receipt {prefix}_text must be str')
        return text.encode('utf-8')
    if b64 is not None:
        if not isinstance(b64, str):
            raise ReceiptIntegrityError(f'Receipt {prefix}_b64 must be base64 str')
        try:
            return base64.b64decode(b64.encode('ascii'), validate=True)
        except ValueError as exc:
            raise ReceiptIntegrityError(f'Invalid base64 in {prefix}_b64') from exc
    return None


def scrub_route(route: str | None) -> str | None:
    """Strip credentials, query strings, and fragments from a destination URL/route."""
    if route is None:
        return None
    text = str(route).strip()
    if not text:
        return None
    if '://' in text:
        parts = urlsplit(text)
        host = parts.hostname or ''
        if ':' in host and not host.startswith('['):
            host = f'[{host}]'
        netloc = f'{host}:{parts.port}' if parts.port is not None else host
        cleaned = urlunsplit((parts.scheme, netloc, parts.path, '', ''))
        return _BEARER_TOKEN_RE.sub('[REDACTED]', cleaned)
    return _BEARER_TOKEN_RE.sub('[REDACTED]', text)


def scrub_headers(headers: dict[str, Any] | None) -> dict[str, str]:
    """Drop secret HTTP headers before persisting optional diagnostic metadata."""
    if not headers:
        return {}
    clean: dict[str, str] = {}
    for key, val in headers.items():
        k = str(key)
        if _SECRET_HEADER_RE.match(k):
            continue
        clean[k] = _BEARER_TOKEN_RE.sub('[REDACTED]', str(val))
    return clean


def _normalize_cost(
    *,
    estimated_usd: float | None = None,
    settled_usd: float | None = None,
    cost_status: str | None = None,
    local: bool = False,
) -> dict[str, Any]:
    if local:
        return {'estimated_usd': 0.0, 'settled_usd': 0.0, 'status': 'local_zero'}
    if cost_status is None:
        if settled_usd is not None:
            cost_status = 'settled'
        elif estimated_usd is not None:
            cost_status = 'estimated'
        else:
            cost_status = 'unknown'
    if cost_status not in VALID_COST_STATUSES:
        raise ValueError(f'Unsupported cost_status: {cost_status!r}')
    return {
        'estimated_usd': float(estimated_usd) if estimated_usd is not None else None,
        'settled_usd': float(settled_usd) if settled_usd is not None else None,
        'status': cost_status,
    }


def _lock_path_for(receipt_path: Path) -> Path:
    return receipt_path.parent / f'{receipt_path.name}.lock'


def _append_durable_jsonl(receipt_path: Path, record: dict[str, Any], timeout: float = 60.0) -> None:
    """Append one compact JSONL line under cross-process lock and fsync to disk."""
    receipt_path = Path(receipt_path)
    line = (json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(',', ':')) + '\n').encode('utf-8')
    try:
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        with process_lock.locked(_lock_path_for(receipt_path), timeout=timeout):
            with receipt_path.open('ab') as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())
    except OSError as exc:
        raise ReceiptWriteError(f'Failed to durably write model receipt {receipt_path}: {exc}') from exc


def record_intent(
    receipt_path: Path | str,
    *,
    stage: str,
    role: str | None = None,
    prompt_sha256: str | None = None,
    run_id: str | None = None,
    source_ref: str | None = None,
    route: str | None = None,
    requested_model: str | None = None,
    service_tier: str | None = None,
    request_payload: bytes | str | None = None,
    content_mode: str = 'exact',
    estimated_usd: float | None = None,
    local: bool = False,
    attempt_id: str | None = None,
    metadata: dict[str, Any] | None = None,
    lock_timeout: float = 60.0,
) -> dict[str, Any]:
    """Durably persist dispatch intent BEFORE sending a model request.

    Callers MUST NOT dispatch a paid request if this raises ReceiptWriteError.
    """
    if content_mode not in VALID_CONTENT_MODES:
        raise ValueError(f'Unsupported content_mode: {content_mode!r}')
    rid = attempt_id or f'rcpt-{uuid.uuid4().hex}'
    req_bytes = _to_bytes(request_payload)
    req_sha, req_text, req_b64 = _encode_payload(req_bytes, content_mode)
    record: dict[str, Any] = {
        'schema': SCHEMA_VERSION,
        'receipt_id': rid,
        'event': 'intent',
        'utc': _utc_now(),
        'run_id': run_id,
        'stage': stage,
        'role': role,
        'prompt_sha256': prompt_sha256,
        'source_ref': source_ref,
        'route': scrub_route(route),
        'requested_model': requested_model,
        'reported_model': None,
        'served_model': None,
        'model_mismatch': False,
        'service_tier': service_tier,
        'content_mode': content_mode,
        'request_sha256': req_sha,
        'request_text': req_text,
        'request_b64': req_b64,
        'response_sha256': None,
        'response_text': None,
        'response_b64': None,
        'usage': None,
        'cost': _normalize_cost(estimated_usd=estimated_usd, local=local),
        'error': None,
    }
    if metadata:
        safe_meta = dict(metadata)
        if isinstance(safe_meta.get('headers'), dict):
            safe_meta['headers'] = scrub_headers(safe_meta['headers'])
        record['metadata'] = safe_meta
    _append_durable_jsonl(Path(receipt_path), record, timeout=lock_timeout)
    return record


def record_outcome(
    receipt_path: Path | str,
    *,
    receipt_id: str,
    event: str,
    stage: str,
    role: str | None = None,
    prompt_sha256: str | None = None,
    run_id: str | None = None,
    source_ref: str | None = None,
    route: str | None = None,
    requested_model: str | None = None,
    reported_model: str | None = None,
    served_model: str | None = None,
    model_mismatch: bool | None = None,
    service_tier: str | None = None,
    response_payload: bytes | str | None = None,
    content_mode: str = 'exact',
    usage: dict[str, Any] | None = None,
    estimated_usd: float | None = None,
    settled_usd: float | None = None,
    cost_status: str | None = None,
    local: bool = False,
    error: str | None = None,
    metadata: dict[str, Any] | None = None,
    lock_timeout: float = 60.0,
) -> dict[str, Any]:
    """Durably persist the reply or failure status BEFORE acceptance relies on it."""
    if event not in VALID_EVENTS or event in ('intent', 'feedback'):
        raise ValueError(f'Outcome event must be one of settled/refused_before_send/uncertain/error; got {event!r}')
    if content_mode not in VALID_CONTENT_MODES:
        raise ValueError(f'Unsupported content_mode: {content_mode!r}')
    resp_bytes = _to_bytes(response_payload)
    resp_sha, resp_text, resp_b64 = _encode_payload(resp_bytes, content_mode)
    resolved_served = served_model or reported_model or served_model_from_response(resp_bytes)
    resolved_reported = reported_model or resolved_served
    if model_mismatch is None:
        mismatch = check_served_model(requested_model, resolved_served, local=local, stage=stage, warn=False)
    else:
        mismatch = bool(model_mismatch)
    record: dict[str, Any] = {
        'schema': SCHEMA_VERSION,
        'receipt_id': receipt_id,
        'event': event,
        'utc': _utc_now(),
        'run_id': run_id,
        'stage': stage,
        'role': role,
        'prompt_sha256': prompt_sha256,
        'source_ref': source_ref,
        'route': scrub_route(route),
        'requested_model': requested_model,
        'reported_model': resolved_reported,
        'served_model': resolved_served,
        'model_mismatch': mismatch,
        'service_tier': service_tier,
        'content_mode': content_mode,
        'request_sha256': None,
        'request_text': None,
        'request_b64': None,
        'response_sha256': resp_sha,
        'response_text': resp_text,
        'response_b64': resp_b64,
        'usage': usage,
        'cost': _normalize_cost(
            estimated_usd=estimated_usd,
            settled_usd=settled_usd,
            cost_status=cost_status,
            local=local,
        ),
        'error': error,
    }
    if metadata:
        safe_meta = dict(metadata)
        if isinstance(safe_meta.get('headers'), dict):
            safe_meta['headers'] = scrub_headers(safe_meta['headers'])
        record['metadata'] = safe_meta
    _append_durable_jsonl(Path(receipt_path), record, timeout=lock_timeout)
    return record


def record_feedback(
    receipt_path: Path | str,
    *,
    receipt_id: str,
    outcome: str,
    basis: str,
    stage: str | None = None,
    role: str | None = None,
    source_ref: str | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append a downstream feedback event bound to an existing receipt_id for fine-tuning tuples."""
    if not receipt_id or not isinstance(receipt_id, str):
        raise ValueError('receipt_id is required for feedback events')
    record: dict[str, Any] = {
        'schema': SCHEMA_VERSION,
        'receipt_id': receipt_id,
        'event': 'feedback',
        'utc': _utc_now(),
        'stage': stage,
        'role': role,
        'source_ref': source_ref,
        'outcome': outcome,
        'basis': basis,
        'details': dict(details) if details else None,
    }
    _append_durable_jsonl(Path(receipt_path), record)
    return record


@dataclass(frozen=True)
class AttemptSummary:
    receipt_id: str
    status: str  # 'in_flight_possibly_sent' | 'settled' | 'refused_before_send' | 'uncertain' | 'error'
    stage: str | None
    source_ref: str | None
    intent: dict[str, Any] | None
    outcome: dict[str, Any] | None
    feedback: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class ReceiptScan:
    attempts: dict[str, AttemptSummary]
    torn_lines: list[dict[str, Any]]
    total_lines: int

    @property
    def unresolved_ids(self) -> list[str]:
        """Attempts that may have been sent without a verified settled/refused outcome."""
        return sorted(
            rid
            for rid, item in self.attempts.items()
            if item.status in {'in_flight_possibly_sent', 'uncertain'}
        )

    @property
    def has_torn_tail(self) -> bool:
        return bool(self.torn_lines)


def scan_receipts(receipt_path: Path | str) -> ReceiptScan:
    """Scan a JSONL receipt file, surfacing torn lines and unresolved in-flight attempts."""
    path = Path(receipt_path)
    if not path.exists():
        return ReceiptScan(attempts={}, torn_lines=[], total_lines=0)
    raw_lines = path.read_bytes().splitlines(keepends=True)
    intents: dict[str, dict[str, Any]] = {}
    outcomes: dict[str, dict[str, Any]] = {}
    feedbacks: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    torn: list[dict[str, Any]] = []

    for lineno, raw in enumerate(raw_lines, start=1):
        if not raw.strip():
            continue
        is_last = lineno == len(raw_lines)
        missing_newline = not raw.endswith(b'\n')
        try:
            text = raw.decode('utf-8')
            obj = json.loads(text)
            if not isinstance(obj, dict) or obj.get('schema') != SCHEMA_VERSION:
                raise ValueError('unexpected receipt schema')
            rid = obj.get('receipt_id')
            event = obj.get('event')
            if not isinstance(rid, str) or not rid or event not in VALID_EVENTS:
                raise ValueError('missing receipt_id or invalid event')
        except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
            torn.append({
                'line': lineno,
                'is_tail': is_last,
                'missing_newline': missing_newline,
                'byte_len': len(raw),
                'reason': str(exc),
            })
            continue
        if rid not in order:
            order.append(rid)
        if event == 'intent':
            intents[rid] = obj
        elif event == 'feedback':
            feedbacks.setdefault(rid, []).append(obj)
        else:
            outcomes[rid] = obj

    attempts: dict[str, AttemptSummary] = {}
    for rid in order:
        intent = intents.get(rid)
        outcome = outcomes.get(rid)
        if outcome is None:
            status = 'in_flight_possibly_sent'
        else:
            status = str(outcome['event'])
        stage = (outcome or intent or {}).get('stage')
        source_ref = (outcome or intent or {}).get('source_ref')
        attempts[rid] = AttemptSummary(
            receipt_id=rid,
            status=status,
            stage=stage,
            source_ref=source_ref,
            intent=intent,
            outcome=outcome,
            feedback=tuple(feedbacks.get(rid, ())),
        )
    return ReceiptScan(attempts=attempts, torn_lines=torn, total_lines=len(raw_lines))


def verify_attempt(
    receipt_path: Path | str,
    receipt_id: str,
    *,
    expected_request_payload: bytes | str | None = None,
    require_settled: bool = True,
) -> dict[str, Any]:
    """Verify stored request/response digests and return exact verified bytes for offline recovery."""
    scan = scan_receipts(receipt_path)
    if scan.torn_lines:
        raise ReceiptIntegrityError(f'Receipt log has {len(scan.torn_lines)} torn/corrupt line(s): {scan.torn_lines}')
    summary = scan.attempts.get(receipt_id)
    if summary is None:
        raise ReceiptIntegrityError(f'Receipt {receipt_id!r} not found in {receipt_path}')
    if summary.intent is None:
        raise ReceiptIntegrityError(f'Receipt {receipt_id!r} is missing its pre-send intent record')
    if require_settled and summary.status != 'settled':
        raise ReceiptIntegrityError(f'Receipt {receipt_id!r} status is {summary.status!r}, expected settled')

    req_bytes = decode_payload(summary.intent, 'request')
    recorded_req_sha = summary.intent.get('request_sha256')
    if req_bytes is not None:
        actual_req_sha = _sha256_hex(req_bytes)
        if actual_req_sha != recorded_req_sha:
            raise ReceiptIntegrityError(
                f'Request digest mismatch for {receipt_id!r}: {actual_req_sha} != {recorded_req_sha}'
            )
    if expected_request_payload is not None:
        exp_bytes = _to_bytes(expected_request_payload)
        exp_sha = _sha256_hex(exp_bytes)
        if recorded_req_sha != exp_sha:
            raise ReceiptIntegrityError(
                f'Request payload does not match recorded intent for {receipt_id!r}: {exp_sha} != {recorded_req_sha}'
            )
        if req_bytes is not None and req_bytes != exp_bytes:
            raise ReceiptIntegrityError(f'Request bytes differ from expected payload for {receipt_id!r}')

    resp_bytes = None
    recorded_resp_sha = None
    if summary.outcome is not None:
        resp_bytes = decode_payload(summary.outcome, 'response')
        recorded_resp_sha = summary.outcome.get('response_sha256')
        if resp_bytes is not None:
            actual_resp_sha = _sha256_hex(resp_bytes)
            if actual_resp_sha != recorded_resp_sha:
                raise ReceiptIntegrityError(
                    f'Response digest mismatch for {receipt_id!r}: {actual_resp_sha} != {recorded_resp_sha}'
                )
    return {
        'receipt_id': receipt_id,
        'status': summary.status,
        'stage': summary.stage,
        'source_ref': summary.source_ref,
        'request_sha256': recorded_req_sha,
        'request_bytes': req_bytes,
        'response_sha256': recorded_resp_sha,
        'response_bytes': resp_bytes,
        'cost': (summary.outcome or summary.intent).get('cost'),
        'usage': summary.outcome.get('usage') if summary.outcome else None,
        'served_model': summary.outcome.get('served_model') if summary.outcome else None,
        'model_mismatch': summary.outcome.get('model_mismatch') if summary.outcome else False,
        'feedback': list(summary.feedback),
        'intent': summary.intent,
        'outcome': summary.outcome,
    }


def artifact_tracking_ref(artifact: dict[str, Any] | None) -> tuple[str | None, str | None]:
    """Dual-read new receipt_id and pre-migration mlflow_run handles cleanly."""
    if not isinstance(artifact, dict):
        return None, None
    rid = artifact.get('receipt_id')
    if isinstance(rid, str) and rid.strip():
        return 'receipt', rid.strip()
    mrun = artifact.get('mlflow_run') or artifact.get('mlflow_run_id')
    if isinstance(mrun, str) and mrun.strip():
        return 'mlflow', mrun.strip()
    return None, None


def mlflow_available() -> bool:
    """Return True only when optional mlflow is importable in the active interpreter."""
    return importlib.util.find_spec('mlflow') is not None


def maybe_mirror_mlflow(
    *,
    experiment: str,
    run_name: str,
    params: dict[str, Any] | None = None,
    metrics: dict[str, float] | None = None,
    tags: dict[str, Any] | None = None,
    artifacts: dict[str, bytes | str] | None = None,
) -> str | None:
    """Strictly opt-in private MLflow mirror (`WARY_MLFLOW_MIRROR=1` + mlflow installed).

    Default V1 never imports mlflow and returns None immediately.
    """
    if owner.env('MLFLOW_MIRROR') != '1' or not mlflow_available():
        return None
    try:
        from mlflow.tracking import MlflowClient
        import tempfile
        uri = f"sqlite:///{(owner.ROOT / 'data/mlflow/tracking.db').as_posix()}"
        client = MlflowClient(tracking_uri=uri)
        exp = client.get_experiment_by_name(experiment)
        exp_id = exp.experiment_id if exp else client.create_experiment(experiment)
        run = client.create_run(exp_id, run_name=run_name, tags={k: str(v) for k, v in (tags or {}).items()})
        run_id = run.info.run_id
        for k, v in (params or {}).items():
            client.log_param(run_id, str(k), str(v)[:500])
        for k, v in (metrics or {}).items():
            if v is not None:
                client.log_metric(run_id, str(k), float(v))
        if artifacts:
            with tempfile.TemporaryDirectory() as tmp:
                for rel, content in artifacts.items():
                    dst = Path(tmp) / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if isinstance(content, bytes):
                        dst.write_bytes(content)
                    else:
                        dst.write_text(str(content), encoding='utf-8')
                    client.log_artifact(run_id, str(dst))
        client.set_terminated(run_id, 'FINISHED')
        return run_id
    except Exception:
        return None
