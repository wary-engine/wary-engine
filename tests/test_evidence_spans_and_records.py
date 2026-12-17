from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from wary.extract import evidence_spans, memory_model  # noqa: E402
from wary.graph import person_names, records  # noqa: E402


class EvidenceSpansAndRecordsTests(unittest.TestCase):
    def test_retired_copy_targets_cannot_fall_through_to_configured_graph(self):
        from wary.graph import fold
        for setting in ('SCRATCH_COPY', 'SCRATCH_STATE', 'SCRATCH_MANIFEST'):
            with self.subTest(setting=setting), patch.dict('os.environ', {'WARY_' + setting: '1'}):
                with self.assertRaisesRegex(records.ProjectionRefused, 'legacy scratch-copy'):
                    records.record_path('wary-dev-walkthrough')
        with self.assertRaisesRegex(fold.rc.Refused, 'legacy scratch plan'):
            fold._apply(None, None, {'source': {'kind': 'database', 'scratch': True}}, authorization='human_confirmed')

    def test_span_render_and_materialize_preserves_verbatim_source(self):
        messages = [
            {'n': 1, 'at': '2026-01-10T12:00:00Z', 'speaker': 'User', 'role': 'user',
             'text': 'Keep tests fast. Always verify exact span offsets!'},
            {'n': 2, 'at': '2026-01-10T12:01:00Z', 'speaker': 'Assistant', 'role': 'assistant',
             'text': 'Confirmed.'},
        ]
        rendered = evidence_spans.render(messages)
        self.assertIn('[1.1] Keep tests fast.', rendered)
        self.assertIn('[1.2] Always verify exact span offsets!', rendered)

        single = evidence_spans.materialize({'span': '1.2'}, messages)
        self.assertEqual(single, {'message': 1, 'quote': 'Always verify exact span offsets!'})

        ranged = evidence_spans.materialize({'span': '1.1-2'}, messages)
        self.assertEqual(ranged, {'message': 1, 'quote': 'Keep tests fast. Always verify exact span offsets!'})

        schema = evidence_spans.record_schema({
            'type': 'object',
            'properties': {'message': {'type': 'integer'}, 'quote': {'type': 'string'}},
        })
        self.assertEqual(schema['required'], ['span'])
        restored = evidence_spans.record_output([{'span': '2.1'}], messages)
        self.assertEqual(restored, [{'message': 2, 'quote': 'Confirmed.'}])

        with self.assertRaises(evidence_spans.SpanRefused):
            evidence_spans.materialize({'span': '1.1-2.1'}, messages)
        with self.assertRaises(evidence_spans.SpanRefused):
            evidence_spans.materialize({'span': '99.1'}, messages)

    def test_all_thirteen_record_kinds_schema_prefix_and_dev_group_guard(self):
        expected_kinds = {
            'PROPOSAL', 'DECISION', 'REQUIREMENT', 'PREFERENCE', 'QUESTION', 'OPTION',
            'HYPOTHESIS', 'CORRECTION', 'STATUS', 'PRINCIPLE', 'RESONANCE',
            'INTERPRETATION', 'COMMITMENT',
        }
        self.assertEqual(set(records.KINDS), expected_kinds)
        self.assertEqual(len(records.KINDS), 13)
        self.assertEqual(memory_model.SCHEMA_PREFIX, 'wary')
        self.assertEqual(memory_model.contract('record'), 'wary-record')
        self.assertEqual(memory_model.POLICY_HEADER, 'WARY EXTRACTION POLICY wary-mem')
        self.assertEqual(records.dev_group('wary-dev-smoke'), 'wary-dev-smoke')
        with self.assertRaises(records.ProjectionRefused):
            records.dev_group('unapproved-prod-group')

    def test_person_name_classification_synthetic(self):
        self.assertEqual(person_names.kind('Alice Morgan'), 'name')
        self.assertEqual(person_names.kind('Alice Morgan, Bob Chen and Carol Diaz'), 'list')
        self.assertEqual(person_names.people('Alice Morgan, Bob Chen and Carol Diaz'),
                         ['Alice Morgan', 'Bob Chen', 'Carol Diaz'])
        self.assertEqual(person_names.relation("User's wife"), ('wife', True))
        self.assertFalse(person_names.shareable('Platform Migration candidate'))

    def test_scrub_env_patterns(self):
        import os
        from unittest.mock import patch
        from wary.intake import scrub

        with patch.dict(os.environ, {'WARY_SCRUB_PATTERNS': ''}, clear=False):
            sl = scrub.ScreenList.load(ROOT / 'missing-screen.txt')
            self.assertFalse(scrub.screen('Reference code XX12345 in prose.', sl).flagged)

        with patch.dict(os.environ, {'WARY_SCRUB_PATTERNS': r'\bPROJ-\d{4}\b'}, clear=False):
            sl = scrub.ScreenList.load(ROOT / 'missing-screen.txt')
            matched = scrub.screen('Discussed PROJ-4821 deployment.', sl)
            self.assertTrue(matched.flagged)
            self.assertEqual(matched.patterns, ['PROJ-4821'])

        with patch.dict(os.environ, {'WARY_SCRUB_PATTERNS': r'\bITEM-\d{3}\b'}, clear=False):
            sl = scrub.ScreenList.load(ROOT / 'missing-screen.txt')
            self.assertTrue(scrub.screen('Checking ITEM-123.', sl).flagged)
            self.assertFalse(scrub.screen('Discussed PROJ-4821.', sl).flagged)

    def test_loader_dialogue_uses_configured_owner_name(self):
        import os
        from unittest.mock import patch
        from wary.graph import projector as loader

        with patch.dict(os.environ, {
            'WARY_CONFIG': str(ROOT / 'config/wary.yaml.example'),
            'WARY_OWNER_NAME': 'Alice',
        }, clear=False):
            rows = loader.dialogue([
                {'role': 'user', 'text': 'Keep tests fast.'},
                {'role': 'assistant', 'text': 'Done.'},
            ], 'Codex')
            self.assertEqual([r['speaker'] for r in rows], ['Alice', 'Codex'])
            exported = loader.export_dialogue('{"messages": [{"role": "user", "text": "Hi"}, {"role": "assistant", "text": "Ok"}]}')
            self.assertEqual([r['speaker'] for r in exported], ['Alice', 'ChatGPT'])


if __name__ == '__main__':
    unittest.main()
