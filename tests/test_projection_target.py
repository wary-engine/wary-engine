import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from wary.graph import projection_target, records
from wary.intake import owner


class ProjectionTargetTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.group = 'wary-dev-checkpoint'
        self.directory = self.state / 'data/state/record-projection' / self.group
        self.directory.mkdir(parents=True)
        (self.state / 'data/screen.txt').write_text('pattern: (?i)PROJ-[0-9]{5}\n', encoding='utf-8')
        self.ledger = self.directory / 'projected.jsonl'
        self.first = dict(uri='bolt://127.0.0.1:17778', database='neo4j')
        self.second = dict(self.first, uri='bolt://127.0.0.1:17779')

    def test_ingest_dry_run_refuses_other_target_before_reusing_checkpoint(self):
        projection_target.check(self.directory, self.first)
        self.assertFalse((self.directory / projection_target.PIN).exists())
        projection_target.check(self.directory, self.first, write=True)
        self.ledger.write_text(json.dumps(dict(status='committed', ref='claude-web:ce-1234',
                                                source_hash='hash', revision='revision')), encoding='utf-8')
        repo = Path(__file__).resolve().parents[1]
        env = dict(os.environ, WARY_STATE_ROOT=str(self.state), WARY_NO_DOTENV='1', WARY_NO_KEYCHAIN='1',
                   WARY_CONFIG=str(repo / 'config/wary.yaml.example'), WARY_PROFILE='local',
                   WARY_LOCAL_NEO4J_URI=self.first['uri'], WARY_LOCAL_NEO4J_DATABASE='neo4j')
        run = self.state / 'new-run'
        result = subprocess.run([sys.executable, '-m', 'wary', 'ingest', '--dry-run', '--group', self.group,
                                 '--run', str(run), '--selection', 'personal', '--profile', 'local',
                                 '--provider', 'local', '--neo4j-uri', self.second['uri'], '--dollars', '0'],
                                cwd=repo, env=env, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('another Neo4j target', result.stderr)
        self.assertFalse((run / 'status.json').exists())
        projection_target.check(self.directory, dict(self.first, uri='neo4j://localhost:17778'))
        with self.assertRaisesRegex(ValueError, 'another Neo4j target'):
            projection_target.check(self.directory, dict(self.first, database='other'))

    def test_legacy_must_match_committed_revision_and_preserves_ledger_bytes(self):
        ref, revision = 'claude-web:ce-1234', 'revision'
        entry = dict(source_hash='hash', ref=ref, revision=revision)
        raw = '\n'.join(json.dumps(dict(entry, status=status)) for status in ('planned', 'committed'))
        self.ledger.write_bytes(raw.encode())
        with patch.object(projection_target, '_graph_revisions', return_value={(ref, revision, False)}):
            with self.assertRaisesRegex(ValueError, 'Cannot verify the legacy'):
                projection_target.check(self.directory, self.first, write=True)
        self.assertFalse((self.directory / projection_target.PIN).exists())
        with patch.object(projection_target, '_graph_revisions', return_value={(ref, revision, True)}) as graph:
            projection_target.check(self.directory, self.first, write=True)
            projection_target.check(self.directory, self.first)
            graph.assert_called_once()
        self.assertEqual(self.ledger.read_bytes(), raw.encode())

    def test_legacy_recordless_revision_needs_its_matching_completed_run(self):
        from wary.extract.ingest import name
        ref = 'claude-web:ce-1234'
        run = self.state / 'original-run'
        artifact = dict(ref=ref, records=[])
        revision = records.digest(json.dumps(artifact, sort_keys=True))
        receipt = dict(ref=ref, source_hash='hash')
        self.ledger.write_text(json.dumps(dict(receipt, revision=revision, status='committed')), encoding='utf-8')
        combined = run / 'combined' / name(ref)
        combined.mkdir(parents=True)
        (combined / 'accepted.json').write_text(json.dumps(artifact), encoding='utf-8')
        (run / 'done').mkdir()
        (run / 'done' / (name(ref) + '.json')).write_text(json.dumps(receipt), encoding='utf-8')
        (run / 'status.json').write_text(json.dumps(dict(group=self.group, target_id=owner.neo4j_target_id(self.first))),
                                         encoding='utf-8')
        with patch.object(projection_target, '_graph_revisions', return_value=set()) as graph:
            with self.assertRaisesRegex(ValueError, 'Cannot verify the legacy'):
                projection_target.check(self.directory, self.second, run=run, write=True)
            projection_target.check(self.directory, self.first, run=run, write=True)
            graph.assert_called_once_with(self.group, self.second)
