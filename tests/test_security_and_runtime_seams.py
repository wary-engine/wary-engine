from contextlib import redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

HAS_SERVE = all(importlib.util.find_spec(mod) for mod in ('mcp', 'pydantic', 'graphiti_core'))


class SecurityAndRuntimeSeamsTests(unittest.TestCase):
    def test_push_guard_recognizes_private_config_at_any_depth(self):
        from scripts.check_no_push import file_problem

        for path in ('.env', 'nested/.env', 'nested/.ENV.Local', '.env.example.bak',
                     'wary.env', 'user/WARY.ENV', 'wary/config.yaml', '.config/Wary/CONFIG.YAML',
                     'config/wary.yaml', 'nested/archive.SQLite', 'state.db', 'cache/index.sqlite3',
                     'state.db-wal', 'temp/cache.sqlite3-shm', 'book.sqlite-journal', 'DATA/private.json'):
            with self.subTest(path=path):
                self.assertIsNotNone(file_problem(path))

        for path in ('.env.example', 'templates/.ENV.EXAMPLE', 'config/wary.yaml.example',
                     'config.yaml', 'service/config.yaml', 'unwary/config.yaml', 'wary/other.yaml'):
            with self.subTest(path=path):
                self.assertIsNone(file_problem(path))

    def test_selector_wire_budget_and_private_receipts(self):
        import httpx
        from wary.extract import api_billing
        from wary.recall import hook_select

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = dict(WARY_MEMORY_DIR=tmp, WARY_PROVIDER='openai',
                       WARY_CONFIG=str(ROOT / 'config/wary.yaml.example'),
                       WARY_HOOK_RECEIPTS=str(root / 'hook-receipts.jsonl'),
                       WARY_API_URL='https://api.openai.com/v1',
                       WARY_LEDGER=str(root / 'budget.jsonl'), WARY_CONCURRENT_BUDGET='1',
                       WARY_BUDGET_DOLLARS='1', WARY_BUDGET_CALLS='3',
                       WARY_MODEL_RATES_JSON=json.dumps({m: {'input': 1, 'output': 2}
                                                         for m in ('gpt-5-mini', 'o3-mini', 'gpt-4.1-mini')}),
                       WARY_HOOK_DIAGNOSTICS='', WARY_SELECTOR_MAX_TOKENS='')
            requests = []

            async def dispatch(client, request, **options):
                payload = json.loads(request.content)
                requests.append(payload)
                return httpx.Response(200, request=request, json={
                    'model': payload['model'], 'usage': {'prompt_tokens': 80, 'completion_tokens': 20},
                    'choices': [{'message': {'content': '{"direct":[],"similar":[],"pass":[]}'}}],
                })

            with patch.dict(os.environ, env), patch.object(httpx.AsyncClient, 'send', dispatch), \
                 patch.object(api_billing, 'inference_credential', return_value='test-key'):
                for model, settings, limit in (
                        ('gpt-5-mini', {}, 2048), ('o3-mini', {'selector_max_tokens': 800}, 800),
                        ('gpt-4.1-mini', {}, 256)):
                    with patch.object(hook_select, 'resolve_selector_route', return_value=(model, False, settings)):
                        hook_select.judge_records('selector privacy probe', '', [], 10)
                    body = requests[-1]
                    if model == 'gpt-4.1-mini':
                        self.assertEqual(body['max_tokens'], limit)
                        self.assertIn('temperature', body)
                    else:
                        self.assertEqual(body['max_completion_tokens'], limit)
                        self.assertNotIn('max_tokens', body)
                        self.assertNotIn('temperature', body)
                with patch.object(hook_select, 'resolve_selector_route', return_value=('o3-mini', False, {})):
                    with self.assertRaisesRegex(RuntimeError, 'call cap'):
                        hook_select.judge_records('selector privacy probe', '', [], 10)

            receipts = (root / 'hook-receipts.jsonl').read_text(encoding='utf-8')
            self.assertNotIn('selector privacy probe', receipts)
            self.assertEqual([json.loads(line)['event'] for line in receipts.splitlines()],
                             ['intent', 'settled'] * 3 + ['intent', 'error'])
            self.assertFalse((root / 'model-calls').exists())
            reservations = json.loads((root / 'budget.jsonl.reservations.json').read_text(encoding='utf-8'))
            rows = list(reservations['reservations'].values())
            self.assertEqual(len(rows), 3)
            self.assertTrue(all(row['status'] == 'settled' for row in rows))
            for request in requests:
                tokens = request.get('max_completion_tokens', request.get('max_tokens'))
                expected_ceiling = (len(json.dumps(request).encode()) + 2 * tokens) / 1e6
                row = next(r for r in rows if r['model'] == request['model'])
                self.assertAlmostEqual(row['ceiling'], expected_ceiling)

    @unittest.skipUnless(HAS_SERVE, 'requires mcp + pydantic + graphiti_core dependencies')
    def test_serve_restrict_enforces_read_only_tools_and_rejects_non_loopback(self):
        from wary.recall import serve

        isolated = types.SimpleNamespace(
            mcp=serve.MCPServer('Wary Security Test', instructions=serve._build_mcp_instructions()),
            GraphitiService=type('DummyService', (), {'initialize': staticmethod(lambda self, **kw: None)}),
            config=None,
            graphiti_service=None,
        )
        serve.register_read_tools(isolated)

        @isolated.mcp.tool()
        async def rogue_delete_graph() -> dict:
            return {'deleted': True}

        self.assertIn('rogue_delete_graph', {t.name for t in isolated.mcp._tool_manager.list_tools()})
        serve.restrict(isolated)

        tools = isolated.mcp._tool_manager.list_tools()
        names = {t.name for t in tools}
        self.assertNotIn('rogue_delete_graph', names)
        for required in ('get_status', 'search_claims', 'get_source_episodes', 'get_source_windows', 'resolve_nodes'):
            self.assertIn(required, names)
        for legacy in serve.LEGACY_READ_TOOLS:
            self.assertNotIn(legacy, names)
        self.assertNotIn('traverse_graph', names)
        # Explicit full profile exposes traverse_graph and legacy Graphiti read tools cleanly alongside Wary tools.
        isolated_full = types.SimpleNamespace(
            mcp=serve.MCPServer('Wary Security Test Full', instructions=serve._build_mcp_instructions(tool_profile='full')),
            GraphitiService=type('DummyService', (), {'initialize': staticmethod(lambda self, **kw: None)}),
            config=None,
            graphiti_service=None,
        )
        serve.register_read_tools(isolated_full, tool_profile='full')
        serve.restrict(isolated_full, tool_profile='full')
        full_names = {t.name for t in isolated_full.mcp._tool_manager.list_tools()}
        for legacy in serve.LEGACY_READ_TOOLS:
            self.assertIn(legacy, full_names)
        self.assertIn('traverse_graph', full_names)
        for tool in tools:
            ann = getattr(tool, 'annotations', None)
            self.assertIsNotNone(ann, f'{tool.name} missing annotations')
            ro = getattr(ann, 'read_only_hint', None)
            if ro is None:
                ro = getattr(ann, 'readOnlyHint', None)
            destr = getattr(ann, 'destructive_hint', None)
            if destr is None:
                destr = getattr(ann, 'destructiveHint', None)
            self.assertIs(ro, True, f'{tool.name} not read-only')
            self.assertIs(destr, False, f'{tool.name} marked destructive')

        import asyncio
        from contextlib import redirect_stderr
        import io
        from wary.intake import owner

        env = {k: v for k, v in os.environ.items() if not k.startswith(('WARY_', 'GRAPHITI_'))}
        env['WARY_NO_DOTENV'] = '1'
        env['WARY_NO_KEYCHAIN'] = '1'
        stderr_buf = io.StringIO()
        argv = [
            'wary',
            '--config', str(ROOT / 'config/wary.yaml.example'),
            '--transport', 'http',
            '--host', '0.0.0.0',
        ]
        prev_cache = owner._CONFIG_CACHE
        try:
            with patch.dict(os.environ, env, clear=True), patch.object(sys, 'argv', argv), redirect_stderr(stderr_buf):
                with self.assertRaises(SystemExit) as exited:
                    asyncio.run(serve._run_server())
        finally:
            owner._CONFIG_CACHE = prev_cache
        self.assertNotEqual(exited.exception.code, 0)
        self.assertIn('loopback', stderr_buf.getvalue().lower())

    def test_scrub_missing_default_and_explicit_nonexistent_path_fails_closed(self):
        from wary.intake import owner, scrub

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sample = root / 'sample.txt'
            sample.write_text('Routine engineering note.\n', encoding='utf-8')
            missing_default = root / 'data' / 'screen.txt'

            clean_env = {
                'WARY_SCRUB_PATH': '',
                'WARY_SCRUB_PATTERNS': '',
                'WARY_NO_DOTENV': '1',
            }
            buf = io.StringIO()
            with patch.dict(os.environ, clean_env, clear=False), \
                 patch.object(owner, 'ROOT', root), \
                 patch.object(scrub, 'SCREEN_PATH', missing_default), \
                 redirect_stdout(buf):
                rc = scrub.main(['check', str(sample)])
            self.assertEqual(rc, 1, buf.getvalue())
            row = json.loads(buf.getvalue().strip().splitlines()[0])
            self.assertEqual(row['status'], 'error')
            self.assertEqual(row['category'], 'screen_configuration')
            self.assertIs(row['screen_file_found'], False)
            self.assertEqual(row['loaded_rules'], {'names': 0, 'patterns': 0})

            buf_override = io.StringIO()
            with patch.dict(os.environ, clean_env, clear=False), \
                 patch.object(owner, 'ROOT', root), \
                 patch.object(scrub, 'SCREEN_PATH', missing_default), \
                 redirect_stdout(buf_override):
                rc_ov = scrub.main(['check', '--no-screen-rules', str(sample)])
            self.assertEqual(rc_ov, 0, buf_override.getvalue())
            ov_row = json.loads(buf_override.getvalue().strip().splitlines()[0])
            self.assertEqual(ov_row['status'], 'clean')
            self.assertEqual(ov_row['screen_override'], 'no_screen_rules')

            missing_explicit = root / 'explicit-missing-screen.txt'
            buf_err = io.StringIO()
            with patch.dict(os.environ, {'WARY_SCRUB_PATH': str(missing_explicit), 'WARY_SCRUB_PATTERNS': ''}, clear=False), \
                 redirect_stdout(buf_err):
                rc_err = scrub.main(['check', str(sample)])
            self.assertEqual(rc_err, 1, buf_err.getvalue())
            err_row = json.loads(buf_err.getvalue().strip().splitlines()[0])
            self.assertEqual(err_row['status'], 'error')
            self.assertEqual(err_row['category'], 'screen_configuration')

    def test_chat_export_bridge_host_filename_and_brave_detection(self):
        bridge_path = ROOT / 'tools/chat-export/bridge_host.py'
        spec = importlib.util.spec_from_file_location('wary_v1_bridge_host_test', bridge_path)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        self.assertEqual(mod.sanitize_leaf_filename('chat-sample.json'), 'chat-sample.json')
        for bad in ('../escape.json', 'sub/file.json', 'sub\\file.json', '.env', '.hidden', '.', '..', ''):
            with self.assertRaises(ValueError, msg=f'expected rejection for {bad!r}'):
                mod.sanitize_leaf_filename(bad)

        chrome_ua = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0 Safari/537.36'
        self.assertEqual(mod.detect_browser_name(chrome_ua, ancestor_browser='brave'), 'brave')

    def test_split_state_root_config_and_manifest_resolution(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp).resolve()
            cfg_dir = state_root / 'config'
            cfg_dir.mkdir(parents=True)
            cfg_file = cfg_dir / 'wary.yaml'
            cfg_file.write_text('owner:\n  name: SplitStateOwner\n', encoding='utf-8')

            env = {k: v for k, v in os.environ.items() if not k.startswith(('WARY_', 'GRAPHITI_'))}
            env['WARY_NO_DOTENV'] = '1'
            env['WARY_NO_KEYCHAIN'] = '1'
            env['WARY_STATE_ROOT'] = str(state_root)
            env['PYTHONPATH'] = str(ROOT)
            script = (
                "from pathlib import Path\n"
                "from wary.intake import owner, personal_sources\n"
                f"state = Path({str(state_root)!r}).resolve()\n"
                f"code = Path({str(ROOT)!r}).resolve()\n"
                "assert owner.ROOT == state, (owner.ROOT, state)\n"
                "assert owner.CODE_ROOT == code, (owner.CODE_ROOT, code)\n"
                "assert owner.ROOT != owner.CODE_ROOT\n"
                "assert owner.config_path() == (state / 'config/wary.yaml').resolve(), owner.config_path()\n"
                "assert owner.owner_name() == 'SplitStateOwner', owner.owner_name()\n"
                "assert personal_sources.MANIFEST == (state / 'data/state/personal-sources.json').resolve(), personal_sources.MANIFEST\n"
            )
            proc = subprocess.run([sys.executable, '-B', '-c', script], cwd=ROOT, env=env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_graphiti_telemetry_disabled_by_default_and_under_api_profile(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith(('WARY_', 'GRAPHITI_'))}
        env['WARY_NO_DOTENV'] = '1'
        env['WARY_NO_KEYCHAIN'] = '1'
        env['PYTHONPATH'] = str(ROOT)
        script = (
            "import os\n"
            "import wary\n"
            "assert os.environ.get('GRAPHITI_TELEMETRY_ENABLED') == 'false', os.environ.get('GRAPHITI_TELEMETRY_ENABLED')\n"
            "os.environ.pop('GRAPHITI_TELEMETRY_ENABLED', None)\n"
            "from wary.extract import runtime_profile\n"
            "runtime_profile.configure('api')\n"
            "assert os.environ.get('GRAPHITI_TELEMETRY_ENABLED') == 'false', os.environ.get('GRAPHITI_TELEMETRY_ENABLED')\n"
        )
        proc = subprocess.run([sys.executable, '-B', '-c', script], cwd=ROOT, env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_repo_scoped_extensibility_skills_and_global_skill_separation(self):
        expected = {'wary-util-add-lens', 'wary-util-add-ide', 'wary-util-add-mcp-tool'}
        repo_skills = {p.parent.name for p in (ROOT / '.agents/skills').glob('*/SKILL.md')}
        self.assertEqual(repo_skills, expected)
        global_skills = {p.parent.name for p in (ROOT / 'skills').glob('*/SKILL.md')}
        self.assertTrue(expected.isdisjoint(global_skills), f'Extensibility skills leaked into global skills/: {expected & global_skills}')
        for name in sorted(expected):
            text = (ROOT / '.agents/skills' / name / 'SKILL.md').read_text(encoding='utf-8')
            self.assertIn(f'name: {name}', text)
            self.assertIn('description:', text)


if __name__ == '__main__':
    unittest.main()
