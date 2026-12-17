"""Synthetic regression cases for dependent follow-ups and topic changes."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

from wary.hooks import wary_prompt
from wary.recall import context_assembly as assembly, hook_queries

PROMPT = 'Anything else worth checking before the exhibit opens?'
USER_TASK = 'Please inspect the fictional Lantern exhibit and finish the visitor guide.'
REPLY = 'We are checking exhibit labels and the route through the galleries.'
CONVERSATION = f'User: {USER_TASK}\n\nAssistant: {REPLY}'


class FollowupContextTests(unittest.TestCase):
    def test_task_precedes_dependent_prompt(self):
        query = hook_queries.continuation_query(PROMPT, CONVERSATION)
        self.assertTrue(query.startswith(USER_TASK))
        self.assertTrue(query.endswith(PROMPT))

    def test_missing_context_preserves_ordinary_retrieval(self):
        self.assertIsNone(hook_queries.continuation_query(PROMPT, ''))

    def test_assistant_alone_cannot_establish_task(self):
        self.assertIsNone(hook_queries.continuation_query(PROMPT, f'Assistant: {REPLY}'))

    def test_explicit_topics_and_standalone_prompts(self):
        for prompt in ('What is 17 multiplied by 23?', 'Which database did I choose for ZephyrUnicorn773?',
                       'What else about the orchard exhibit?', 'Anything else regarding a different project?',
                       'What storage foundation did I choose for Cedar, and what concerns motivated it?'):
            with self.subTest(prompt=prompt):
                self.assertIsNone(hook_queries.continuation_query(prompt, CONVERSATION))

    def test_truncated_owner_turn_uses_previous(self):
        query = hook_queries.continuation_query('what next?', f'Assistant: {REPLY}', USER_TASK)
        self.assertIn(USER_TASK, query)

    def test_short_paraphrases_retain_the_current_task(self):
        for prompt in ("What's next?", "Please continue.", "Any other loose ends?",
                       "¿Algo más?", "Quoi d’autre ?"):
            with self.subTest(prompt=prompt):
                query = hook_queries.continuation_query(prompt, CONVERSATION)
                self.assertIsNotNone(query)
                self.assertTrue(query.startswith(USER_TASK))
                self.assertTrue(query.endswith(prompt))

    def test_new_work_or_unsupported_language_uses_ordinary_search(self):
        for prompt in ("Go ahead and compare the train schedules.", "Please continue the garden survey.",
                       "What next for Cedar?", "Anything else on the reading list?",
                       "¿Algo más para el viaje?", "Quoi d’autre pour le jardin ?"):
            with self.subTest(prompt=prompt):
                self.assertIsNone(hook_queries.continuation_query(prompt, CONVERSATION))
                self.assertEqual(hook_queries.queries(prompt, USER_TASK), [prompt])
        self.assertFalse(hook_queries.continuation_prompt("新しい質問です。"))

    def test_short_topic_switch_does_not_reopen_an_older_unfinished_task(self):
        dialogue = f"User: {USER_TASK}\n\nAssistant: The gallery survey remains unfinished.\n\nUser: Switch to Cedar."
        self.assertIsNone(hook_queries.continuation_query("What's next?", dialogue, "Switch to Cedar."))

    def test_clipped_unlabelled_history_requires_a_substantive_previous_user(self):
        clipped = REPLY[15:]
        self.assertIsNone(hook_queries.continuation_query(PROMPT, clipped))
        query = hook_queries.continuation_query(PROMPT, clipped, USER_TASK)
        self.assertTrue(query.startswith(USER_TASK))
        self.assertTrue(query.endswith(PROMPT))

    def test_a_substantive_new_task_excludes_unrelated_unfinished_work(self):
        dialogue = (f"User: {USER_TASK}\n\nAssistant: The gallery survey remains unfinished.\n\n"
                    "User: Review the Cedar database migration and its supporting evidence.")
        query = hook_queries.continuation_query("what next?", dialogue)
        self.assertIn("Cedar database migration", query)
        self.assertNotIn("gallery survey", query)
        self.assertNotIn("Lantern exhibit", query)

    def test_context_switch_is_respected(self):
        with patch.object(assembly, 'TASK_CONTEXT', False):
            self.assertFalse(assembly.continuation_prompt(PROMPT))
            self.assertIsNone(hook_queries.continuation_query(PROMPT, CONVERSATION))

    def test_long_context_preserves_question_and_query_budget(self):
        dialogue = 'User: ' + 'Lantern exhibit visitor guide ' * 100 + '\n\nAssistant: ' + 'Status review ' * 100
        query = hook_queries.continuation_query(PROMPT, dialogue)
        self.assertLessEqual(len(query), hook_queries.QUERY_CHARACTERS)
        self.assertTrue(query.endswith(PROMPT))

    def test_empty_contextual_result_does_not_retry_ambiguous_prompt(self):
        empty = dict(searches=[dict(query='context', claims=[])], recent=[], episodes=[], passages=[])
        retrieve = AsyncMock(return_value=empty)
        with patch.object(assembly, 'retrieve', retrieve), patch.object(assembly.socket, 'create_connection'):
            result = assembly.assemble('http://localhost:1/mcp', PROMPT, conversation=CONVERSATION)
        self.assertEqual(result['status'], 'no-match')
        self.assertEqual(result['query_basis'], 'conversation')
        self.assertEqual(result['queries'], [hook_queries.continuation_query(PROMPT, CONVERSATION)])
        retrieve.assert_awaited_once()

    def test_new_user_task_excludes_earlier_assistant_topic(self):
        dialogue = f'Assistant: A finished notes-pipeline task.\n\nUser: {USER_TASK}'
        self.assertEqual(hook_queries.continuation_query(PROMPT, dialogue), f'{USER_TASK} {PROMPT}')

    def test_codex_transcript_keeps_the_current_prompt_out_of_history(self):
        def user_entry(text):
            return {'type': 'event_msg', 'payload': {'type': 'item_completed', 'item': {
                'type': 'UserMessage', 'content': [{'type': 'text', 'text': text}]}}}

        assistant = {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant',
                     'content': [{'type': 'output_text', 'text': REPLY}]}}
        with TemporaryDirectory() as tmp:
            transcript = Path(tmp) / 'rollout.jsonl'
            transcript.write_text('\n'.join(json.dumps(row) for row in (user_entry(USER_TASK), assistant,
                                                                        user_entry(PROMPT))), encoding='utf-8')
            switch = Path(tmp) / 'settings.json'
            switch.write_text(json.dumps({'enabled': True, 'sessions': ['test-followup'], 'judge': False}))
            event = dict(session_id='test-followup', hook_event_name='UserPromptSubmit',
                         prompt=PROMPT, transcript_path=str(transcript))
            retrieve = AsyncMock(return_value=dict(searches=[], recent=[], episodes=[], passages=[]))
            receipts = []
            with (patch.object(wary_prompt, 'MEMORY', Path(tmp)), patch.object(wary_prompt, 'SWITCH', switch),
                  patch.object(wary_prompt, 'SESSION', ''), patch.object(assembly.socket, 'create_connection'),
                  patch.object(assembly, 'retrieve', retrieve)):
                wary_prompt.hook_main(reporter=lambda record, log: receipts.append((record, log)), event=event)
            record, log = receipts[0]
            self.assertEqual(record['query_basis'], 'conversation')
            self.assertNotIn(USER_TASK, log.read_text(encoding='utf-8'))
        query, = record['queries']
        self.assertTrue(query.startswith(USER_TASK))
        self.assertEqual(query.count(PROMPT), 1)
