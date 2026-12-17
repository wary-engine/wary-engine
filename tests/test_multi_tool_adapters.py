import base64
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from wary.intake import admit, case_studies, owner, personal_sources  # noqa: E402


class MultiToolAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)
        self.manifest = self.dir / 'personal-sources.json'
        self.cfg = self.dir / 'wary.yaml'
        self.cfg.write_text('owner:\n  name: Alice\n', encoding='utf-8')
        self.screen = self.dir / 'screen.txt'
        self.screen.write_text('pattern: (?i)PROJ-[0-9]{5}\n', encoding='utf-8')
        owner._CONFIG_CACHE = None
        self.env_patch = patch.dict(os.environ, {
            'WARY_CONFIG': str(self.cfg),
            'WARY_SCRUB_PATH': str(self.screen),
            'WARY_OWNER_NAME': 'Alice',
            'WARY_OWNER_ROLE': 'user',
            'WARY_OWNER_SLUG': 'alice',
        }, clear=False)
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def tearDown(self):
        owner._CONFIG_CACHE = None

    def _admit(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(personal_sources, 'MANIFEST', self.manifest), \
             redirect_stdout(out), redirect_stderr(err):
            rc = admit.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def test_antigravity_adapter_and_guards(self):
        uid = '11111111-2222-3333-4444-555555555555'
        log_path = self.dir / uid / '.system_generated/logs/transcript_full.jsonl'
        log_path.parent.mkdir(parents=True, exist_ok=True)
        raw = '\n'.join([
            json.dumps({
                'step_index': 0,
                'type': 'USER_INPUT',
                'created_at': '2026-11-18T12:00:00Z',
                'content': '<USER_REQUEST>Audit this path.</USER_REQUEST>',
            }),
            json.dumps({
                'step_index': 1,
                'type': 'PLANNER_RESPONSE',
                'status': 'DONE',
                'created_at': '2026-11-18T12:00:05Z',
                'content': 'Path inspected.',
            }),
        ])
        log_path.write_text(raw, encoding='utf-8')
        _, direct_msgs, headless, subagent = case_studies.antigravity_dialogue(raw)
        self.assertFalse(headless)
        self.assertFalse(subagent)
        self.assertEqual([m['text'] for m in direct_msgs], ['Audit this path.', 'Path inspected.'])

        rc, out, err = self._admit('--kind', 'antigravity', '--path', str(log_path), '--approve')
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)['ref'], f'antigravity:{uid}')

        loaded = list(personal_sources.sources(manifest=self.manifest))
        self.assertEqual(len(loaded), 1)
        self.assertNotIn('source_error', loaded[0])
        dialogue = loaded[0]['dialogue'](loaded[0]['raw'])
        self.assertEqual([d['speaker'] for d in dialogue], ['Alice', 'Antigravity'])
        self.assertEqual([d['id'] for d in dialogue], ['step_0', 'step_1'])
        self.assertIsInstance(dialogue[0]['at'], datetime)
        self.assertIsNotNone(dialogue[0]['at'].tzinfo)

        sub_path = self.dir / 'sub.jsonl'
        sub_path.write_text(json.dumps({
            'step_index': 0, 'type': 'SYSTEM_MESSAGE',
            'created_at': '2026-11-18T12:00:00Z', 'content': 'Subagent brief',
        }), encoding='utf-8')
        rc_sub, _, err_sub = self._admit('--kind', 'antigravity', '--path', str(sub_path), '--ref', f'antigravity:{uid}')
        self.assertEqual(rc_sub, 1)
        self.assertIn('subagent', json.loads(err_sub)['error'])

        ext_path = self.dir / 'extractor.jsonl'
        ext_path.write_text(json.dumps({
            'step_index': 0, 'type': 'USER_INPUT',
            'created_at': '2026-11-18T12:00:00Z', 'content': 'REQUEST_FILE: x.json\nREQUIRED_JSON_SCHEMA (y): {}',
        }), encoding='utf-8')
        rc_ext, _, _ = self._admit('--kind', 'antigravity', '--path', str(ext_path), '--ref', f'antigravity:{uid}')
        self.assertEqual(rc_ext, 1)

    def test_chat_export_adapter_and_hash_fail_closed(self):
        export_path = self.dir / 'claude-design.json'
        payload = {
            'conversation': {
                'id': 'ce-1234',
                'source': 'Claude',
                'title': 'Design Chat',
                'message_count': 2,
                'artifact_count': 0,
            },
            'messages': [
                {
                    'id': 'msg-1', 'parent': None, 'role': 'user',
                    'created_at': '2026-11-01T10:00:00Z', 'text': 'Review note.',
                    'attachments': [{'name': 'notes.txt', 'type': 'text/plain', 'content': 'External excerpt'}],
                },
                {
                    'id': 'msg-2', 'parent': 'msg-1', 'role': 'assistant',
                    'created_at': '2026-11-01T10:00:05Z', 'text': 'Reviewed.',
                },
            ],
            'artifacts': [],
        }
        export_path.write_text(json.dumps(payload), encoding='utf-8')
        rc, out, err = self._admit('--kind', 'chat-export', '--path', str(export_path), '--approve')
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)['ref'], 'claude-web:ce-1234')

        loaded = list(personal_sources.sources(manifest=self.manifest))
        self.assertEqual(loaded[0]['title'], 'Design Chat')
        msgs = loaded[0]['dialogue'](loaded[0]['raw'])
        self.assertEqual([m['speaker'] for m in msgs], ['Alice', 'Claude'])
        self.assertIn('[BEGIN ATTACHED MATERIAL: attachments[0]]', msgs[0]['text'])

        export_path.write_text(json.dumps(payload) + ' ', encoding='utf-8')
        tampered = list(personal_sources.sources(manifest=self.manifest))
        self.assertIn('hash mismatch', tampered[0]['source_error'])
        self.assertEqual(tampered[0]['source_error_category'], 'SourceHashMismatch')

    def test_compressed_admission_is_screened_and_discovered(self):
        import hashlib
        import zstandard
        from wary.intake import preflight, scrub

        source = self.dir / 'chat.json.zst'
        conversation = {
            'conversation': {'source': 'Claude', 'id': 'ce-archive', 'message_count': 1},
            'messages': [{'id': 'm1', 'role': 'user', 'created_at': '2026-11-01T10:00:00Z',
                          'text': f'Review {case_studies.CONTRACT}.'}],
        }
        compressed = zstandard.ZstdCompressor().compress(json.dumps(conversation).encode())
        source.write_bytes(compressed)
        rules = self.dir / 'screen.txt'
        rules.write_text('pattern: interaction-observation-v[0-9]+\n', encoding='utf-8')
        with patch.dict(os.environ, WARY_SCRUB_PATH=str(rules), WARY_SCRUB_PATTERNS=''):
            checked = io.StringIO()
            with redirect_stdout(checked):
                self.assertEqual(scrub.main(['check', str(source)]), 1)
            result = json.loads(checked.getvalue())
            self.assertEqual(result['status'], 'flagged')
            self.assertEqual(result['rule_counts'], {'pattern_1': 1})
            codes = io.StringIO()
            with redirect_stdout(codes):
                self.assertEqual(scrub.main(['codes', str(source)]), 0)
            self.assertIn(case_studies.CONTRACT.upper(), codes.getvalue())

            report, _ = preflight.run(adapters=[])
            self.assertTrue(report['screen_file_found'])
            self.assertEqual(report['loaded_rules'], {'names': 0, 'patterns': 1})
            with patch.object(personal_sources, 'MANIFEST', self.manifest), \
                 patch.object(preflight.loader, 'REPO', self.dir):
                status, ok = preflight.receipt_status()
            self.assertTrue(ok)
            self.assertEqual(status['loaded_rules'], report['loaded_rules'])

        rc, admission, err = self._admit('--kind', 'chat-export', '--path', str(source), '--approve')
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(admission)['sha256'], hashlib.sha256(compressed).hexdigest())
        with patch.object(personal_sources, 'MANIFEST', self.manifest):
            absent = self.dir / 'absent'
            discovered = case_studies.discover_candidate_paths(absent, absent, absent, absent, absent)
            self.assertEqual(discovered['issues'], [])
            self.assertEqual(discovered['transcripts'], [source.resolve()])
            self.assertEqual(case_studies.read_source(source)['session_id'], 'ce-archive')

    def test_chatgpt_data_export_multi_chat_and_branch_walk(self):
        archive = [
            {
                'id': 'cid-other',
                'title': 'Other Chat',
                'current_node': 'n1',
                'mapping': {
                    'n1': {
                        'id': 'n1', 'parent': None,
                        'message': {'id': 'n1', 'author': {'role': 'user'}, 'create_time': 1762000000.0,
                                    'content': {'content_type': 'text', 'parts': ['Wrong chat']}},
                    }
                },
            },
            {
                'id': 'cid-2',
                'title': 'Target OpenAI Chat',
                'current_node': 'a_active',
                'mapping': {
                    'root': {'id': 'root', 'parent': None, 'message': None},
                    'u1': {
                        'id': 'u1', 'parent': 'root',
                        'message': {
                            'id': 'u1', 'author': {'role': 'user'}, 'create_time': 1762000000.5,
                            'content': {'content_type': 'text', 'parts': ['Active question']},
                        },
                    },
                    't1': {
                        'id': 't1', 'parent': 'u1',
                        'message': {
                            'id': 't1', 'author': {'role': 'assistant'}, 'create_time': 1762000005.0,
                            'content': {'content_type': 'thoughts', 'parts': ['Hidden reasoning']},
                        },
                    },
                    'a_alt': {
                        'id': 'a_alt', 'parent': 't1',
                        'message': {
                            'id': 'a_alt', 'author': {'role': 'assistant'}, 'create_time': 1762000008.0,
                            'content': {'content_type': 'text', 'parts': ['Off-branch reply']},
                        },
                    },
                    'a_active': {
                        'id': 'a_active', 'parent': 't1',
                        'message': {
                            'id': 'a_active', 'author': {'role': 'assistant'}, 'create_time': 1762000010.0,
                            'content': {'content_type': 'text', 'parts': ['Active answer']},
                            'metadata': {'model_slug': 'gpt-test'},
                        },
                    },
                },
            },
        ]
        path = self.dir / 'chatgpt-conversations.json'
        path.write_text(json.dumps(archive), encoding='utf-8')

        rc_missing_id, _, err_missing = self._admit('--kind', 'chatgpt-export', '--path', str(path))
        self.assertEqual(rc_missing_id, 1)
        self.assertIn('--conversation-id', json.loads(err_missing)['error'])

        rc, out, err = self._admit('--kind', 'chatgpt-export', '--path', str(path), '--conversation-id', 'cid-2', '--approve')
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)['ref'], 'chatgpt-export:cid-2')

        loaded = list(personal_sources.sources(manifest=self.manifest))
        self.assertEqual(loaded[0]['title'], 'Target OpenAI Chat')
        self.assertNotIn('Wrong chat', loaded[0]['raw'])
        with patch.object(personal_sources, 'MANIFEST', self.manifest):
            self.assertEqual([s['session_id'] for s in case_studies.collect([path])['sources']], ['cid-2'])
        msgs = loaded[0]['dialogue'](loaded[0]['raw'])
        self.assertEqual([m['id'] for m in msgs], ['u1', 'a_active'])
        self.assertEqual([m['speaker'] for m in msgs], ['Alice', 'ChatGPT'])
        self.assertEqual(msgs[0]['at'], datetime.fromtimestamp(1762000000.5, tz=timezone.utc))
        self.assertEqual(msgs[1]['native_model'], 'gpt-test')

    def test_claude_data_export_multi_chat_and_content_blocks(self):
        archive = [
            {
                'uuid': 'claude-exp-other',
                'name': 'Ignored',
                'chat_messages': [
                    {'uuid': 'x1', 'sender': 'human', 'created_at': '2026-11-01T00:00:00Z', 'text': 'Skip me'},
                ],
            },
            {
                'uuid': 'claude-exp-1',
                'name': 'Target Anthropic Chat',
                'chat_messages': [
                    {
                        'uuid': 'h1', 'sender': 'human', 'created_at': '2026-11-01T12:00:00Z',
                        'content': [{'type': 'text', 'text': 'Check excerpt'}],
                        'attachments': [{'file_name': 'doc.txt', 'file_type': 'text/plain', 'extracted_content': 'Pasted note'}],
                    },
                    {
                        'uuid': 'a1', 'parent_message_uuid': 'h1', 'sender': 'assistant',
                        'created_at': '2026-11-01T12:00:04Z',
                        'content': [
                            {'type': 'thinking', 'thinking': 'Private reasoning'},
                            {'type': 'tool_use', 'name': 'bash'},
                            {'type': 'text', 'text': 'Final answer'},
                        ],
                    },
                ],
            },
        ]
        path = self.dir / 'claude-conversations.json'
        path.write_text(json.dumps(archive), encoding='utf-8')
        rc, out, err = self._admit('--kind', 'claude-export', '--path', str(path), '--conversation-id', 'claude-exp-1', '--approve')
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)['ref'], 'claude-export:claude-exp-1')

        loaded = list(personal_sources.sources(manifest=self.manifest))
        self.assertEqual(loaded[0]['title'], 'Target Anthropic Chat')
        msgs = loaded[0]['dialogue'](loaded[0]['raw'])
        self.assertEqual([m['id'] for m in msgs], ['h1', 'a1'])
        self.assertEqual([m['speaker'] for m in msgs], ['Alice', 'Claude'])
        self.assertIn('[BEGIN ATTACHED MATERIAL: attachments[0]]', msgs[0]['text'])
        self.assertEqual(msgs[1]['text'], 'Final answer')

    def test_gemini_cli_adapter(self):
        session_path = self.dir / 'session-2026-11-18T12-00-gem1.json'
        payload = {
            'sessionId': 'gem-sess-99',
            'messages': [
                {'id': 'i0', 'timestamp': '2026-11-18T12:00:00Z', 'type': 'info', 'content': 'Session started'},
                {'id': 'u1', 'timestamp': '2026-11-18T12:00:01Z', 'type': 'user', 'content': 'Summarize log.'},
                {'id': 'g-tool', 'timestamp': '2026-11-18T12:00:02Z', 'type': 'gemini', 'content': '', 'toolCalls': [{'name': 'read'}]},
                {
                    'id': 'g1', 'timestamp': '2026-11-18T12:00:05Z', 'type': 'gemini',
                    'content': [{'text': 'Summary ready.'}], 'model': 'gemini-2.5-pro',
                },
            ],
        }
        session_path.write_text(json.dumps(payload), encoding='utf-8')
        rc_bad, _, _ = self._admit('--kind', 'gemini-cli', '--path', str(session_path), '--conversation-id', 'gem-sess-99')
        self.assertEqual(rc_bad, 1)

        rc, out, err = self._admit('--kind', 'gemini-cli', '--path', str(session_path), '--approve')
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)['ref'], 'gemini-cli:gem-sess-99')

        loaded = list(personal_sources.sources(manifest=self.manifest))
        msgs = loaded[0]['dialogue'](loaded[0]['raw'])
        self.assertEqual([m['id'] for m in msgs], ['u1', 'g1'])
        self.assertEqual([m['speaker'] for m in msgs], ['Alice', 'Gemini'])
        self.assertEqual(msgs[1]['native_model'], 'gemini-2.5-pro')

    def test_case_studies_cli_help_and_unbundle_u2028_and_path_safety(self):
        with io.StringIO() as buf, redirect_stdout(buf):
            with self.assertRaises(SystemExit) as exited:
                case_studies.main(['--help'])
            self.assertEqual(exited.exception.code, 0)
            self.assertIn('--sync', buf.getvalue())

        bundle = self.dir / 'part1.jsonl'
        dest = self.dir / 'unbundled'
        u2028_text = 'line1' + chr(0x2028) + 'line2'
        raw_bytes = b'\x00\x01\xfe\xff'
        bundle.write_text('\n'.join([
            json.dumps({'filename': 'chat-u2028.json', 'text': u2028_text}, ensure_ascii=False),
            json.dumps({'filename': 'nested/dir/side.bin', 'b64': base64.b64encode(raw_bytes).decode('ascii')}),
        ]), encoding='utf-8')
        proc = subprocess.run(
            [sys.executable, '-I', str(ROOT / 'tools/chat-export/unbundle.py'), str(bundle), str(dest)],
            capture_output=True, text=True, encoding='utf-8',
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual((dest / 'chat-u2028.json').read_text(encoding='utf-8'), u2028_text)
        self.assertEqual((dest / 'side.bin').read_bytes(), raw_bytes)

        bad_bundle = self.dir / 'bad.jsonl'
        bad_bundle.write_text(json.dumps({'filename': '.', 'text': 'nope'}) + '\n', encoding='utf-8')
        bad_proc = subprocess.run(
            [sys.executable, '-I', str(ROOT / 'tools/chat-export/unbundle.py'), str(bad_bundle), str(dest)],
            capture_output=True, text=True, encoding='utf-8',
        )
        self.assertNotEqual(bad_proc.returncode, 0)


if __name__ == '__main__':
    unittest.main()
