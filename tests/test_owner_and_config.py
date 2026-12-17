import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from wary.intake import owner  # noqa: E402


class OwnerConfigTests(unittest.TestCase):
    def setUp(self):
        owner._CONFIG_CACHE = None

    def tearDown(self):
        owner._CONFIG_CACHE = None

    def test_invalid_yaml_fails_without_caching_neutral_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'wary.yaml'
            with patch.dict(os.environ, WARY_CONFIG=str(path)):
                for invalid in ('owner: {name: Example', 'owner:\n  name: Example\n    group: wrong'):
                    path.write_text(invalid, encoding='utf-8')
                    with self.assertRaisesRegex(ValueError, 'YAML'):
                        owner.load_config()
                    with patch.dict(sys.modules, yaml=None), self.assertRaisesRegex(ValueError, 'YAML'):
                        owner.load_config()
                    self.assertIsNone(owner._CONFIG_CACHE)
                path.write_text('owner:\n  name: User {team}', encoding='utf-8')
                self.assertEqual(owner.load_config()['owner']['name'], 'User {team}')

    def test_neutral_defaults_and_opt_in_legacy_role(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing_cfg = Path(tmp) / 'missing.yaml'
            with patch.dict(os.environ, WARY_CONFIG=str(missing_cfg)):
                with self.assertRaisesRegex(FileNotFoundError, 'Explicit Wary configuration'):
                    owner.load_config()

            cfg = Path(tmp) / 'wary.yaml'
            cfg.write_text('{}', encoding='utf-8')
            env = {
                'WARY_CONFIG': str(cfg),
                'WARY_OWNER_NAME': '',
                'WARY_OWNER_ROLE': '',
                'WARY_OWNER_SLUG': '',
                'WARY_OWNER_ALIASES': '',
                'WARY_OWNER_LEGACY_ROLES': '',
                'WARY_GROUP_ID': '',
                'WARY_LOCAL_GROUP': '',
                'GRAPHITI_GROUP_ID': '',
                'WARY_LOCAL_LLM_URL': '',
                'WARY_LOCAL_LLM_MODEL': '',
                'WARY_LOCAL_LLM_API_KEY': '',
            }
            with patch.dict(os.environ, env, clear=False):
                self.assertEqual(owner.owner_name(), 'User')
                self.assertEqual(owner.owner_role(), 'user')
                self.assertEqual(owner.owner_slug(), 'user')
                self.assertIsNone(owner.configured_group())
                self.assertEqual(owner.default_group(), 'wary-memory')
                self.assertEqual(owner.local_llm_url(), 'http://127.0.0.1:18082')
                self.assertEqual(owner.local_llm_model(), 'local-model')
                self.assertEqual(owner.local_llm_api_key(), 'local-loopback')
                self.assertTrue(owner.is_owner_role('user'))
                self.assertFalse(owner.is_owner_role('custom-legacy'))
                self.assertFalse(owner.is_owner_role('assistant'))
                self.assertTrue(owner.is_owner_prefix('User: hello'))
                self.assertFalse(owner.is_owner_prefix('Assistant: hello'))

            with patch.dict(os.environ, dict(env, WARY_OWNER_LEGACY_ROLES='custom-legacy'), clear=False):
                self.assertTrue(owner.is_owner_role('custom-legacy'))

    def test_projector_prefers_explicit_group_and_refuses_unconfigured_structured_writes(self):
        import asyncio
        from contextlib import redirect_stderr
        from io import StringIO
        from wary.extract import runtime_profile
        from wary.graph import projector, records

        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / 'wary.yaml'
            env = {'WARY_CONFIG': str(config), 'WARY_NO_DOTENV': '1', 'WARY_NO_KEYCHAIN': '1',
                   'WARY_GROUP_ID': '', 'WARY_LOCAL_GROUP': '', 'GRAPHITI_GROUP_ID': ''}
            config.write_text('graphiti:\n  group_id: wary-dev-configured\n', encoding='utf-8')
            args = ['--profile', 'api', '--records', 'unused.json', '--dry-run']
            with patch.dict(os.environ, env), patch.object(projector, 'GROUP', ''):
                self.assertEqual(runtime_profile.group(), 'wary-dev-configured')
                with patch.object(records, 'dev_group', side_effect=records.ProjectionRefused) as guard:
                    for extra, expected in (([], 'wary-dev-configured'), (['--group', 'wary-dev-cli'], 'wary-dev-cli')):
                        with self.assertRaises(records.ProjectionRefused):
                            asyncio.run(projector.main(args + extra))
                        guard.assert_called_with(expected)
                config.write_text('{}', encoding='utf-8')
                owner._CONFIG_CACHE = None
                message = StringIO()
                with redirect_stderr(message), self.assertRaises(SystemExit):
                    asyncio.run(projector.main(args))
                self.assertIn('explicitly configured graph group', message.getvalue())

    def test_wary_config_and_env_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_root = Path(tmp)
            cfg_dir = fake_root / 'config'
            cfg_dir.mkdir(parents=True)
            wary_cfg = cfg_dir / 'wary.yaml'
            wary_cfg.write_text('owner:\n  name: WaryCfg\n', encoding='utf-8')
            with patch.object(owner, 'ROOT', fake_root), \
                 patch.object(owner, '_user_config_paths', return_value=()), \
                 patch.dict(os.environ, {
                     'WARY_CONFIG': '',
                     'WARY_OWNER_NAME': '',
                 }, clear=False):
                owner._CONFIG_CACHE = None
                self.assertEqual(owner.env_prefixes(), ('WARY_',))
                self.assertEqual(owner.config_path(), wary_cfg)
                self.assertEqual(owner.owner_name(), 'WaryCfg')

        with patch.dict(os.environ, {
            'WARY_CONFIG': str(ROOT / 'config/wary.yaml.example'),
            'WARY_OWNER_NAME': 'PrimaryName',
            'WARY_GROUP_ID': 'wary-team',
        }, clear=False):
            self.assertEqual(owner.owner_name(), 'PrimaryName')
            self.assertEqual(owner.default_group(), 'wary-team')

    def test_yaml_and_env_precedence_and_unexpanded_template_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / 'wary.yaml'
            cfg.write_text(
                "owner:\n"
                "  name: Alice\n"
                "  role: lead\n"
                "  aliases: [ali]\n"
                "graphiti:\n"
                "  group_id: ${GRAPHITI_GROUP_ID}\n"
                "llm:\n"
                "  providers:\n"
                "    openai:\n"
                "      api_url: http://127.0.0.1:19000/v1\n",
                encoding='utf-8',
            )
            with patch.dict(os.environ, {
                'WARY_CONFIG': str(cfg),
                'WARY_OWNER_NAME': '',
                'WARY_OWNER_ROLE': '',
                'WARY_OWNER_ALIASES': '',
                'WARY_GROUP_ID': '',
                'WARY_LOCAL_GROUP': '',
                'GRAPHITI_GROUP_ID': '',
                'WARY_LOCAL_LLM_URL': '',
            }, clear=False):
                self.assertEqual(owner.owner_name(), 'Alice')
                self.assertEqual(owner.owner_role(), 'lead')
                self.assertIn('ali', owner.owner_aliases())
                self.assertEqual(owner.default_group(), 'wary-memory')
                self.assertEqual(owner.local_llm_url(), 'http://127.0.0.1:19000')
                labelled = owner.relabel_dialogue([
                    {'role': 'user', 'text': 'hi'},
                    {'role': 'assistant', 'text': 'hello'},
                ])
                self.assertEqual(labelled[0]['speaker'], 'Alice')
                self.assertNotIn('speaker', labelled[1])

            with patch.dict(os.environ, {
                'WARY_CONFIG': str(cfg),
                'WARY_OWNER_NAME': 'Bob',
            }, clear=False):
                self.assertEqual(owner.owner_name(), 'Bob')

    def test_slug_sanitization_and_regex_safe_owner_pattern(self):
        import re
        from wary.graph import identity, records

        with patch.dict(os.environ, {
            'WARY_CONFIG': str(ROOT / 'config/wary.yaml.example'),
            'WARY_OWNER_NAME': 'A+B (Dev)!',
            'WARY_OWNER_SLUG': 'Jane Doe!! ',
            'WARY_OWNER_ALIASES': 'janey; J.D.',
            'WARY_ASSISTANT_ALIASES': '{"helper": ["AlphaBot", "LocalLLM"]}',
        }, clear=False):
            self.assertEqual(owner.owner_slug(), 'jane-doe')
            pat = owner.owner_names_pattern()
            self.assertIn(re.escape('A+B (Dev)!'), pat)
            self.assertIn('helper', owner.assistant_aliases())
            self.assertEqual(records.assistant_family('helper'), 'LocalLLM')
            self.assertIn('janey', identity._stop_words())
            self.assertIn('j.d.', identity._stop_words())

        with patch.dict(os.environ, {
            'WARY_OWNER_SLUG': '!!!',
            'WARY_CONFIG': str(ROOT / 'config/wary.yaml.example'),
        }, clear=False):
            self.assertEqual(owner.owner_slug(), 'user')

    def test_recursive_yaml_expansion_mcp_url_and_runtime_profile_env_precedence(self):
        import io
        from contextlib import redirect_stdout
        import wary.hooks.wary_prompt as hook_mod
        from wary.extract import runtime_profile

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / 'wary.yaml'
            cfg.write_text(
                "server:\n"
                "  host: 127.0.0.1\n"
                "  port: 18123\n"
                "llm:\n"
                "  model: yaml-model\n"
                "  providers:\n"
                "    openai:\n"
                "      api_url: ${OPENAI_API_URL:http://127.0.0.1:18111/v1}\n"
                "embedder:\n"
                "  providers:\n"
                "    openai:\n"
                "      api_url: http://127.0.0.1:18112/v1\n"
                "database:\n"
                "  providers:\n"
                "    neo4j:\n"
                "      uri: bolt://127.0.0.1:7699\n"
                "graphiti:\n"
                "  group_id: ${GRAPHITI_GROUP_ID:yaml-team}\n",
                encoding='utf-8',
            )
            with patch.dict(os.environ, {
                'WARY_CONFIG': str(cfg),
                'GRAPHITI_GROUP_ID': '',
                'WARY_GROUP_ID': '',
                'WARY_LOCAL_GROUP': '',
                'OPENAI_API_URL': '',
                'WARY_MCP_URL': '',
                'WARY_LOCAL_LLM_URL': '',
                'WARY_LOCAL_EMBEDDING_URL': '',
                'WARY_LOCAL_LLM_MODEL': '',
                'WARY_LOCAL_LLM_API_KEY': '',
                'WARY_LOCAL_EMBEDDING_API_KEY': '',
                'MODEL_NAME': '',
                'NEO4J_URI': '',
                'WARY_LOCAL_NEO4J_URI': '',
            }, clear=False):
                os.environ.pop('GRAPHITI_GROUP_ID', None)
                os.environ.pop('OPENAI_API_URL', None)
                loaded = owner.load_config()
                self.assertEqual(loaded['graphiti']['group_id'], 'yaml-team')
                self.assertEqual(loaded['llm']['providers']['openai']['api_url'], 'http://127.0.0.1:18111/v1')
                self.assertEqual(owner.mcp_url(), 'http://127.0.0.1:18123/mcp/')

            with patch.dict(os.environ, {
                'WARY_CONFIG': str(cfg),
                'WARY_GROUP_ID': 'env-team',
                'WARY_LOCAL_LLM_URL': 'http://127.0.0.1:19222',
                'WARY_LOCAL_EMBEDDING_URL': 'http://127.0.0.1:19333',
                'WARY_LOCAL_LLM_MODEL': '',
                'WARY_LOCAL_LLM_API_KEY': '',
                'WARY_LOCAL_EMBEDDING_API_KEY': '',
                'OPENAI_API_KEY': 'unit-test-key',
                'MODEL_NAME': 'env-model',
                'NEO4J_URI': 'bolt://127.0.0.1:7701',
            }, clear=False):
                os.environ.pop('OPENAI_API_URL', None)
                gc = runtime_profile.GraphitiConfig(cfg, profile='local')
                self.assertEqual(gc.graphiti.group_id, 'env-team')
                self.assertEqual(gc.llm.model, 'env-model')
                self.assertEqual(gc.llm.providers.openai.api_url, 'http://127.0.0.1:19222/v1')
                self.assertEqual(gc.embedder.providers.openai.api_url, 'http://127.0.0.1:19333/v1')
                self.assertEqual(gc.llm.providers.openai.api_key, 'local-loopback')
                self.assertEqual(gc.embedder.providers.openai.api_key, 'local-loopback')
                self.assertEqual(gc.database.providers.neo4j.uri, 'bolt://127.0.0.1:7701')
                api = runtime_profile.GraphitiConfig(cfg, profile='api')
                self.assertEqual(api.llm.providers.openai.api_url, 'http://127.0.0.1:18111/v1')
                self.assertEqual(api.embedder.providers.openai.api_url, 'http://127.0.0.1:18112/v1')

        called = []
        class FakeDriver:
            async def build_indices_and_constraints(self, *args, **kwargs):
                called.append(True)
        import asyncio
        ro = runtime_profile._read_only_neo4j_driver(FakeDriver)()
        asyncio.run(ro.build_indices_and_constraints())
        self.assertEqual(called, [])

        with io.StringIO() as buf, redirect_stdout(buf):
            rc = hook_mod.main(['--help'])
            self.assertEqual(rc, 0)
            self.assertIn('wary hook', buf.getvalue())

    def test_resolve_python_fallback(self):
        self.assertEqual(owner.resolve_python('WARY_UNUSED_TEST_PY', None), Path(sys.executable))

    def test_schema_text_rewrites_url_encoded_contract_literals(self):
        sample = "WHERE r.wary_committed = true AND r.wary_contract IN [%27wary-record%27, %27wary-observation%27]"
        with patch.object(owner, 'SCHEMA_PREFIX', 'alt'):
            rewritten = owner.schema_text(sample)
        self.assertIn('r.alt_committed', rewritten)
        self.assertIn('%27alt-record%27', rewritten)
        self.assertIn('%27alt-observation%27', rewritten)
        self.assertNotIn('%27wary-record%27', rewritten)
        self.assertNotIn('%27wary-observation%27', rewritten)

    def test_no_dotenv_guard_armed_at_wary_package_import(self):
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '.env').write_text('WARY_TEST_AMBIENT_DOTENV=leaked\n', encoding='utf-8')
            sub = root / 'nested'
            sub.mkdir()
            env = dict(os.environ, WARY_NO_DOTENV='1', PYTHONPATH=str(ROOT))
            env.pop('WARY_TEST_AMBIENT_DOTENV', None)
            script = (
                "import os, wary\n"
                "import dotenv\n"
                "dotenv.load_dotenv()\n"
                "assert 'WARY_TEST_AMBIENT_DOTENV' not in os.environ\n"
            )
            proc = subprocess.run([sys.executable, '-c', script], cwd=sub, env=env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == '__main__':
    unittest.main()
