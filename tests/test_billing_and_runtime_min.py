import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from wary.extract import api_billing, model_receipts  # noqa: E402
from wary.intake import owner  # noqa: E402
from wary.recall import prepared_view  # noqa: E402

HAS_LIBRARIAN = bool(importlib.util.find_spec('openai') and importlib.util.find_spec('httpx'))
HAS_MCP = bool(importlib.util.find_spec('mcp'))


class BillingAndPreparedViewTests(unittest.TestCase):
    def setUp(self):
        # Isolate offline contract tests from any host-level %APPDATA%\wary\config.yaml or user env.
        clean = {k: v for k, v in os.environ.items() if not k.startswith('WARY_')}
        clean['WARY_NO_DOTENV'] = '1'
        clean['WARY_CONFIG'] = str(ROOT / 'config' / 'wary.yaml.example')
        self._env_patch = patch.dict(os.environ, clean, clear=True)
        self._env_patch.start()
        owner._CONFIG_CACHE = None

    def tearDown(self):
        self._env_patch.stop()
        owner._CONFIG_CACHE = None

    def test_unavailable_extraction_provider_refused_at_preflight(self):
        with patch.dict(os.environ, WARY_PROVIDER='openai', WARY_API_URL='https://api.openai.com/v1'):
            self.assertEqual(api_billing.check_route('gemini-test'), 'openai')
            self.assertFalse(api_billing.antigravity_enabled('gemini-test'))
        with patch.dict(os.environ, WARY_PROVIDER='antigravity'):
            with self.assertRaisesRegex(api_billing.NotSentError, 'Antigravity inference is unavailable'):
                api_billing.ceiling(10, 10, model='gpt-4.1')
            self.assertEqual(api_billing.ceiling(10, 10, model='local-model'), 0.0)

    def test_local_vs_cloud_billing_math_and_caps(self):
        # Shipped config/wary.yaml.example defaults to local inference ($0.00 ceiling).
        self.assertTrue(api_billing.local_enabled())
        self.assertTrue(api_billing.local_enabled('local-model'))
        self.assertEqual(api_billing.ceiling(5000, 500, model='local-model'), 0.0)

        with patch.dict(os.environ, {'WARY_PROVIDER': 'openai'}, clear=False):
            self.assertFalse(api_billing.local_enabled('gpt-4.1'))
            self.assertGreater(api_billing.ceiling(5000, 500, model='gpt-4.1'), 0.0)
            # Shipped OpenAI sample declares service_tier: standard so gpt-4.1 works without HTTP 400.
            self.assertEqual(api_billing.tier_wanted('openai'), 'standard')
            # Explicitly requesting flex on non-Flex gpt-4.1 is refused before dispatch.
            with patch.dict(os.environ, {'WARY_SERVICE_TIER': 'flex', 'OPENAI_API_KEY': 'test-key'}, clear=False):
                with self.assertRaisesRegex(api_billing.NotSentError, 'does not support OpenAI Flex tier'):
                    api_billing.post_responses({'model': 'gpt-4.1', 'input': 'hi', 'max_output_tokens': 32}, key='test-key')

        usage = {'input_tokens': 1_000_000, 'output_tokens': 100_000}
        standard_cost = api_billing.cost(usage, tier='standard', model='gpt-4.1', provider='openai')
        flex_cost = api_billing.cost(usage, tier='flex', model='gpt-4.1', provider='openai')
        self.assertAlmostEqual(flex_cost, standard_cost * 0.5)
        self.assertEqual(api_billing.cost(usage, tier='flex', model='local-model'), 0.0)

        self.assertIsNotNone(api_billing.refusal([{'dollars': 1.0}], 1.5, {'calls': 10, 'dollars': 2.0}))
        self.assertIsNotNone(api_billing.refusal([{'dollars': 0.1}] * 5, 0.1, {'calls': 5, 'dollars': 10.0}))

        # Without service_tier: standard in config, Flex remains enforced by default.
        with patch.object(api_billing, '_configured_service_tier', return_value=None), \
             patch.dict(os.environ, {
                 'WARY_SERVICE_TIER': '',
                 'WARY_ALLOW_STANDARD_TIER': '',
             }, clear=False):
            self.assertEqual(api_billing.tier_wanted('openai'), 'flex')

    def test_currency_default_openai_uses_structured_responses_not_decisions(self):
        import json
        import urllib.request
        from wary.graph import currency

        called = []

        def fake_post_responses(body, key=''):
            called.append(body)
            return {
                'id': 'resp-currency-test',
                'model': body['model'],
                'status': 'completed',
                'output': [{
                    'type': 'message',
                    'content': [{
                        'text': json.dumps({'verdict': 'replaces_or_suspends', 'reason': 'SQLite WAL replaces JSON'}),
                    }],
                }],
                'usage': {'input_tokens': 120, 'output_tokens': 24},
            }

        body = currency.request('EARLIER\nUse JSON\n\nLATER\nUse SQLite WAL')
        body['model'] = 'gpt-4.1'
        with patch.dict(os.environ, {
            'WARY_PROVIDER': 'openai',
            'WARY_PROFILE': 'api',
            'WARY_API_URL': 'https://api.openai.com/v1',
            'WARY_CURRENCY_NATIVE_DECISIONS': '',
        }, clear=False),              patch.object(urllib.request, 'urlopen', side_effect=AssertionError('must not hit /v1/decisions')),              patch.object(api_billing, 'post_responses', side_effect=fake_post_responses):
            out = currency.post(body, 'test-key')
            ceil_val = currency.ceiling(body)
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0]['model'], 'gpt-4.1')
        self.assertEqual(out['answers'], [{
            'name': 'no_longer_followed',
            'answer': True,
            'probability': 1.0,
            'verdict': 'replaces_or_suspends',
            'reason': 'SQLite WAL replaces JSON',
        }])
        self.assertGreater(ceil_val, 0.0)

    def test_model_receipts_and_served_model_mismatch_guard(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'model-receipts.jsonl'
            req_text = json.dumps({'model': 'local-model', 'messages': [{'role': 'user', 'content': 'ping'}]})
            resp_text = json.dumps({'model': 'other-loaded-model', 'choices': []})
            intent = model_receipts.record_intent(
                path,
                stage='smoke-extract',
                role='extractor',
                prompt_sha256=model_receipts.prompt_digest('Extract records.'),
                requested_model='local-model',
                request_payload=req_text,
                local=True,
                attempt_id='att-1',
            )
            self.assertEqual(intent['role'], 'extractor')
            self.assertEqual(len(intent['prompt_sha256']), 64)
            outcome = model_receipts.record_outcome(
                path,
                receipt_id='att-1',
                event='settled',
                stage='smoke-extract',
                role='extractor',
                requested_model='local-model',
                response_payload=resp_text,
                local=True,
            )
            self.assertTrue(outcome['model_mismatch'])
            self.assertEqual(outcome['served_model'], 'other-loaded-model')
            fb = model_receipts.record_feedback(
                path, receipt_id='att-1', outcome='accepted', basis='unit-test', stage='smoke-extract',
            )
            self.assertEqual(fb['event'], 'feedback')
            verified = model_receipts.verify_attempt(path, 'att-1', expected_request_payload=req_text)
            self.assertEqual(verified['served_model'], 'other-loaded-model')
            self.assertTrue(verified['model_mismatch'])
            self.assertEqual(len(verified['feedback']), 1)
            self.assertNotIn('mlflow', sys.modules)

    def test_prepared_view_dynamic_topic_spec(self):
        spec = prepared_view.topic_spec('Example Project')
        self.assertEqual(spec['id_prefix'], 'example-project-view')
        self.assertTrue(spec['policy']['current_only'])
        with self.assertRaises(ValueError):
            prepared_view.topic_spec('   ')

    @unittest.skipUnless(HAS_LIBRARIAN, 'requires openai + httpx base dependencies')
    def test_runtime_min_inline_tool_schema(self):
        from wary.librarian import live_librarian, reconcile_pipeline, runtime_min

        self.assertTrue(reconcile_pipeline.LIVE_LIBRARIAN.is_file())
        self.assertEqual(reconcile_pipeline.LIVE_LIBRARIAN.name, 'live_librarian.py')
        self.assertTrue(callable(live_librarian._run_tool_loop))

        schema = {
            '$defs': {'Item': {'type': 'object', 'properties': {'name': {'type': 'string'}}}},
            'type': 'object',
            'properties': {'item': {'$ref': '#/$defs/Item'}},
        }
        inlined = runtime_min.inline_tool_schema(schema)
        self.assertNotIn('$defs', inlined)
        self.assertEqual(inlined['properties']['item']['type'], 'object')

        recursive = {'$defs': {'Node': {'type': 'object', 'properties': {'next': {'$ref': '#/$defs/Node'}}}},
                     '$ref': '#/$defs/Node'}
        with self.assertRaises(ValueError):
            runtime_min.inline_tool_schema(recursive)

    @unittest.skipUnless(HAS_LIBRARIAN, 'requires openai and httpx')
    def test_librarian_transport_round_trip_through_installed_sdk(self):
        import asyncio
        import httpx
        from wary.librarian import live_librarian as librarian

        async def dispatch(folder):
            journal = librarian.Journal(folder, dict(max_calls=1, token_budget=1000, max_output_tokens=8))
            url = 'http://127.0.0.1:18082/v1'
            def respond(request):
                self.assertEqual(str(request.url), url + '/chat/completions')
                return httpx.Response(200, json={
                    'model': 'local-model', 'choices': [{'index': 0, 'finish_reason': 'stop',
                    'message': {'role': 'assistant', 'content': 'ok'}}],
                })
            try:
                with patch.object(httpx, 'AsyncHTTPTransport', return_value=httpx.MockTransport(respond)):
                    transport = librarian.LoggedChatTransport(journal, endpoint_url=url, cpu_only=True)
                transport.yield_target = None
                client = librarian.DefaultAsyncHttpxClient(transport=transport, trust_env=False)
                async with librarian.AsyncOpenAI(base_url=url, api_key='local', http_client=client, max_retries=0) as sdk:
                    result = await sdk.chat.completions.create(model='local-model',
                        messages=[{'role': 'user', 'content': 'Check the transport.'}])
                self.assertEqual(result.choices[0].message.content, 'ok')
                self.assertEqual(journal.db.execute('SELECT state FROM calls').fetchone(), ('complete',))
            finally:
                journal.db.close()

        with tempfile.TemporaryDirectory() as tmp:
            asyncio.run(dispatch(Path(tmp)))

    @unittest.skipUnless(HAS_MCP, 'requires mcp client dependency')
    def test_edge_nodes_unwraps_top_level_serve_payload(self):
        import asyncio
        import json
        from contextlib import asynccontextmanager
        from types import SimpleNamespace
        from unittest.mock import patch
        from wary.recall import context_assembly

        class FakeSession:
            def __init__(self, *_args, **_kwargs):
                pass
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return False
            async def initialize(self):
                return None
            async def call_tool(self, name, args):
                assert name == 'get_entity_edge'
                if args['uuid'] == 'edge-err':
                    return SimpleNamespace(
                        structured_content={'error': 'not found in group'},
                        content=[SimpleNamespace(text=json.dumps({'error': 'not found in group'}))],
                    )
                return SimpleNamespace(
                    structured_content={
                        'uuid': args['uuid'],
                        'source_node_uuid': 'src-1',
                        'target_node_uuid': 'tgt-1',
                        'name': 'DECISION',
                    },
                    content=[SimpleNamespace(text=json.dumps({'uuid': args['uuid']}))],
                )

        @asynccontextmanager
        async def fake_transport(_url):
            yield None, None

        import mcp
        import mcp.client.streamable_http as sh
        with patch.object(mcp, 'ClientSession', FakeSession), \
             patch.object(sh, 'streamable_http_client', fake_transport, create=True):
            got = asyncio.run(context_assembly.edge_nodes('http://127.0.0.1:18090/mcp/', ['edge-1', 'edge-err']))
        self.assertEqual(got['edge-1'], {'source_node_uuid': 'src-1', 'target_node_uuid': 'tgt-1', 'edge_name': 'DECISION'})
        self.assertIn('not found in group', got['edge-err']['error'])


if __name__ == '__main__':
    unittest.main()
