"""Native signed-in Codex transport for the existing Librarian tool loop.

The CLI receives text and a response schema only. Python retains the existing
tool grants and validation; no native CLI tool is enabled by this adapter.
"""
from __future__ import annotations

from hashlib import sha256
import json
from types import SimpleNamespace

from jsonschema import Draft202012Validator

from wary.extract import api_billing, model_receipts
from wary.intake import holds
from wary.librarian.runtime_min import CooperativeYieldRequested, ROLE


def native_body(request: dict, *, effort: str | None = None) -> dict:
    messages, tools = request.get('messages'), request.get('tools')
    if (not isinstance(messages, list) or len(messages) < 2
            or messages[0].get('role') != 'system' or not isinstance(messages[0].get('content'), str)
            or any(message.get('role') == 'system' for message in messages[1:])):
        raise api_billing.NotSentError('Native Librarian requires its original system instruction and conversation')
    if not isinstance(tools, list) or not tools:
        raise api_billing.NotSentError('Native Librarian requires its existing function specifications')
    names = [tool.get('function', {}).get('name') for tool in tools if tool.get('type') == 'function']
    if (len(names) != len(tools) or len(set(names)) != len(names)
            or any(not isinstance(name, str) or not name for name in names)):
        raise api_billing.NotSentError('Native Librarian requires distinct existing function names')
    schema = dict(type='object', additionalProperties=False, required=['content', 'tool_calls'], properties={
        'content': dict(type=['string', 'null']),
        'tool_calls': dict(type='array', maxItems=1, items=dict(type='object', additionalProperties=False,
            required=['type', 'function'], properties={
                'type': dict(type='string', enum=['function']),
                'function': dict(type='object', additionalProperties=False, required=['name', 'arguments'],
                    properties=dict(name=dict(type='string', enum=names), arguments=dict(type='string'))),
            })),
    })
    body = dict(model=request['model'], instructions=messages[0]['content'],
                input=json.dumps(dict(messages=messages[1:], tools=tools, parallel_tool_calls=False),
                                 ensure_ascii=False, sort_keys=True),
                text=dict(format=dict(type='json_schema', name='librarian_assistant', strict=True, schema=schema)))
    if effort:
        body['reasoning'] = dict(effort=effort)
    return body


def _completion(reply: dict, body: dict, call_id: int):
    if reply.get('status') != 'completed':
        raise RuntimeError('Native Librarian returned an incomplete response')
    try:
        text = reply['output'][-1]['content'][-1]['text']
        message = json.loads(text)
        valid = Draft202012Validator(body['text']['format']['schema']).is_valid(message)
    except (KeyError, IndexError, TypeError, ValueError):
        valid = False
    if not valid:
        raise RuntimeError('Native Librarian response does not match the assistant-message contract')
    calls = [SimpleNamespace(id=f'codex-{call_id}-{index}', type='function',
                             function=SimpleNamespace(**call['function']))
             for index, call in enumerate(message['tool_calls'])]
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
        content=message['content'], tool_calls=calls))])


class CodexSeatClient:
    """The Chat Completions client interface, backed by one native CLI step."""

    def __init__(self, journal, *, effort=None, timeout=None, provider='codex-seat'):
        self.journal, self.effort = journal, effort
        self.provider = provider
        self.timeout = timeout or 900  # Existing seat transport default, not a new inference cap.
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def create(self, **request):
        body = native_body(request, effort=self.effort)
        if body['model'] != self.journal.config['model']:
            raise api_billing.NotSentError('Native Librarian model differs from the pinned job assignment')
        encoded = json.dumps(body, ensure_ascii=False)
        cached = self.journal.db.execute('SELECT id,state,response FROM calls WHERE request=? ORDER BY id DESC LIMIT 1',
                                         (encoded,)).fetchone()
        if cached and cached[1] == 'complete':
            self.journal.event('model_replay', dict(call_id=cached[0], role=ROLE.get()))
            return _completion(json.loads(cached[2]), body, cached[0])
        if cached and cached[1] != 'refused_before_send':
            raise RuntimeError('Unresolved previous native request: reconcile before resuming')
        if (self.journal.folder / 'stop.requested').exists():
            raise RuntimeError('Requested stop before native Librarian dispatch')
        gate = holds.caller_nightly_gate()
        if gate is not None and not gate['allowed']:
            self.journal.event('request_not_sent', dict(reason=gate['reason'], nightly_gate=gate))
            raise CooperativeYieldRequested(gate['reason'], request=dict(reason=gate['reason'], nightly_gate=gate))
        call_id = self.journal.reserve(ROLE.get(), body)
        folder = self.journal.folder / 'calls' / str(call_id)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'request.json').write_text(encoded, encoding='utf-8')
        receipt_path = self.journal.folder / 'model-receipts.jsonl'
        prompt_sha = sha256(body['instructions'].encode()).hexdigest()
        route = 'claude -p' if self.provider == 'claude-seat' else 'codex exec'
        intent = model_receipts.record_intent(receipt_path, stage='wary-librarian', role=ROLE.get(),
            run_id=str(call_id), route=route, requested_model=body['model'], service_tier=self.provider,
            prompt_sha256=prompt_sha, request_payload=encoded, estimated_usd=0.0, local=False,
            metadata=dict(provider=self.provider, transport=route))
        try:
            # Keep execution on the owning worker thread: cancellation/KeyboardInterrupt
            # reaches seat transport's subprocess-tree cleanup.
            # post_responses performs exactly one zero-dollar shared reservation.
            reply = api_billing.post_responses(body, provider=self.provider, timeout=self.timeout)
            response = json.dumps(reply, ensure_ascii=False)
            (folder / 'response.json').write_text(response, encoding='utf-8')
            completion = _completion(reply, body, call_id)
            model_receipts.record_outcome(receipt_path, receipt_id=intent['receipt_id'], event='settled',
                stage='wary-librarian', role=ROLE.get(), run_id=str(call_id), route=route,
                prompt_sha256=prompt_sha, requested_model=body['model'], service_tier=self.provider,
                response_payload=response, usage=reply.get('usage'), estimated_usd=0.0, settled_usd=0.0,
                local=False, metadata=reply.get('_wary'))
            self.journal.complete(call_id, reply)
            return completion
        except BaseException as exc:
            nightly_closed = isinstance(exc, holds.NightlyGateClosed)
            refused = nightly_closed or isinstance(exc, api_billing.NotSent)
            if refused:
                self.journal.db.execute('UPDATE calls SET state=? WHERE id=?', ('refused_before_send', call_id))
            self.journal.save(f'calls/{call_id}/error.json', dict(error_type=type(exc).__name__, error=str(exc)))
            model_receipts.record_outcome(receipt_path, receipt_id=intent['receipt_id'],
                event='refused_before_send' if refused else 'error', stage='wary-librarian', role=ROLE.get(),
                run_id=str(call_id), route=route, prompt_sha256=prompt_sha,
                requested_model=body['model'], service_tier=self.provider, estimated_usd=0.0,
                local=False, error=str(exc))
            if nightly_closed:
                self.journal.event('request_not_sent', dict(reason=str(exc), nightly_gate=exc.gate))
                raise CooperativeYieldRequested(str(exc), request=dict(reason=str(exc), nightly_gate=exc.gate)) from None
            raise
