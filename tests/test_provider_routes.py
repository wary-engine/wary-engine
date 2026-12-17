import argparse
import asyncio
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import yaml

from wary.extract import runtime_profile as runtime
from wary.intake import owner


class ProviderRouteTests(unittest.TestCase):
    def setUp(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config_path = state / 'wary.yaml'
        self.enterContext(patch.dict(os.environ, {
            'WARY_NO_DOTENV': '1',
            'WARY_NO_KEYCHAIN': '1',
            'WARY_CONFIG': str(self.config_path),
        }, clear=True))
        self.enterContext(patch.object(owner, '_CONFIG_CACHE', None))
        self.enterContext(patch.object(runtime, 'ROOT', state))
        template = Path(__file__).resolve().parents[1] / 'config/wary.yaml.example'
        self.raw = yaml.safe_load(template.read_text(encoding='utf-8'))
        self.write_config()

    def write_config(self):
        self.config_path.write_text(yaml.safe_dump(self.raw), encoding='utf-8')
        owner._CONFIG_CACHE = None

    def test_stock_local_and_explicit_api_presets(self):
        config = runtime.GraphitiConfig()
        self.assertEqual((config.llm.provider, config.embedder.provider, config.embedder.dimensions),
                         ('local', 'local', 768))
        config = runtime.GraphitiConfig(profile='api')
        self.assertEqual((config.llm.provider, config.embedder.provider, config.embedder.dimensions),
                         ('openai', 'openai', 1536))

    def test_graph_group_uses_the_selected_profile(self):
        self.raw['graphiti']['group_id'] = 'wary-dev-yaml'
        self.write_config()
        with patch.dict(os.environ, WARY_LOCAL_GROUP='wary-dev-local', GRAPHITI_GROUP_ID='wary-dev-api'):
            self.assertEqual(runtime.GraphitiConfig(profile='api').graphiti.group_id, 'wary-dev-api')
            self.assertEqual(runtime.GraphitiConfig(profile='local').graphiti.group_id, 'wary-dev-local')
            del os.environ['GRAPHITI_GROUP_ID']
            self.assertEqual(runtime.GraphitiConfig(profile='api').graphiti.group_id, 'wary-dev-yaml')
            with patch.dict(os.environ, WARY_PROFILE='api'):
                self.assertEqual(owner.configured_group(), 'wary-dev-yaml')

    def test_ingest_children_keep_reviewed_providers_across_dotenv_loading(self):
        from wary.extract import ingest

        work = self.config_path.parent
        (work / 'data').mkdir(parents=True, exist_ok=True)
        (work / 'data/screen.txt').write_text('pattern: (?i)PROJ-[0-9]{5}\n', encoding='utf-8')
        env_file = work / 'wary.env'
        env_file.write_text('WARY_LLM_PROVIDER=openai\nWARY_INGEST_CALL_CACHE=old-cache\n'
                            'WARY_LIVE_SOURCE_PIN=old-live\nWARY_PERSONAL_SOURCE_PIN=old-personal\n', encoding='utf-8')
        llm = self.raw['llm']
        llm['providers']['local_hook'] = dict(llm['providers']['local'], api_url='http://127.0.0.1:18084/v1')
        self.write_config()
        with patch.dict(os.environ, WARY_ENV_FILE=str(env_file), WARY_NO_DOTENV='0',
                        WARY_STATE_ROOT=str(work), WARY_SCRUB_PATH=str(work / 'data/screen.txt')):
            with (
                patch.object(ingest, 'run'),
                patch.object(ingest, 'batch', return_value=0) as batch,
                patch.object(ingest.WRITER, 'local_graph'),
                redirect_stdout(io.StringIO()),
            ):
                result = ingest.main(['--dry-run', '--profile', 'local', '--provider', 'local', '--selection', 'personal',
                                      '--run', str(work / 'run'), '--group', 'wary-dev-routes'])
            self.assertEqual(result, 0)
            args, run, env, _ = batch.call_args.args
            lane = ingest.provider_env_for(env, 'local_hook', run, args, dict.fromkeys(
                ('extract_model', 'standing_model', 'open_model'), llm['providers']['local_hook']['model']))
            probe = """
import json
import sys
sys.path.insert(0, sys.argv[1])
from wary.intake import owner
from wary.extract.runtime_profile import GraphitiConfig
print(json.dumps([owner.active_provider(), GraphitiConfig().llm.provider,
                  owner.env("LIVE_SOURCE_PIN"), owner.env("PERSONAL_SOURCE_PIN"), owner.env("INGEST_CALL_CACHE")]))
"""
            for child_env, expected in ((env, 'local'), (lane, 'local_hook')):
                with self.subTest(provider=expected):
                    command = [sys.executable, '-I', '-B', '-c', probe, str(Path(__file__).resolve().parents[1])]
                    result = subprocess.run(command, env=child_env, capture_output=True, text=True, check=True, timeout=20)
                    self.assertEqual(json.loads(result.stdout), [expected, expected, None, None, None])

    def test_named_loopback_provider_keeps_its_origin_and_model(self):
        llm = self.raw['llm']
        llm['provider'] = 'local_hook'
        llm['providers']['local_hook'] = dict(llm['providers']['local'], api_url='http://127.0.0.1:18084/v1',
                                               model='fast-selector-model')
        self.write_config()
        self.assertEqual(owner.default_profile(), 'local')
        self.assertEqual(owner.active_provider('local'), 'local_hook')
        config = runtime.GraphitiConfig()
        self.assertEqual((config.llm.provider, config.llm.model), ('local_hook', 'fast-selector-model'))
        self.assertEqual(runtime.selected_endpoint(config.llm).api_url, 'http://127.0.0.1:18084/v1')
        self.assertEqual((config.embedder.provider, config.embedder.dimensions), ('local', 768))

    def test_cloud_extraction_with_local_embedding_requires_an_explicit_graph_route(self):
        self.raw['llm']['provider'] = 'openai'
        self.write_config()
        with self.assertRaisesRegex(ValueError, 'local Nomic'):
            runtime.GraphitiConfig()
        with self.assertRaisesRegex(ValueError, 'local Nomic'):
            runtime.configure('api')
        with patch.dict(os.environ, WARY_PROVIDER='openai', WARY_LLM_PROVIDER='openai'):
            config = runtime.GraphitiConfig(profile='local')
            self.assertEqual((config.llm.provider, config.embedder.provider), ('local', 'local'))
        self.raw['embedder']['provider'] = 'openai'
        self.write_config()
        self.assertEqual(runtime.GraphitiConfig(profile='api').embedder.provider, 'openai')
        with self.assertRaisesRegex(ValueError, 'local Nomic'):
            runtime.GraphitiConfig(profile='api', cli_args=argparse.Namespace(embedder_provider='local'))

    def test_unregistered_api_graph_must_be_reachable_empty_and_compatible(self):
        from neo4j import AsyncGraphDatabase
        config = runtime.GraphitiConfig(profile='api')
        # These are the count and index result shapes from the fresh-database startup probes.
        driver = MagicMock()
        checker = AsyncMock()
        driver.__aenter__.return_value = checker
        with patch.object(AsyncGraphDatabase, 'driver', return_value=driver):
            for count, indices, error in (
                (0, [], runtime.EmbeddingRegistryMissingError),
                (1, [], ValueError),
                (0, [{'state': 'ONLINE', 'type': 'VECTOR', 'options': {'indexConfig': {'vector.dimensions': 768}}}], ValueError),
            ):
                with self.subTest(count=count, indices=indices):
                    checker.execute_query.side_effect = [([{'count': count}], None, None), (indices, None, None)]
                    with self.assertRaises(error) as raised:
                        asyncio.run(runtime.check_api_embeddings(config, read_only=True))
                    self.assertIs(type(raised.exception), error)
            checker.execute_query.side_effect = ConnectionError('offline')
            with self.assertRaises(ConnectionError):
                asyncio.run(runtime.check_api_embeddings(config, read_only=True))


if __name__ == '__main__':
    unittest.main()
