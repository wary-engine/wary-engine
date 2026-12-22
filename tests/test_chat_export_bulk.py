import importlib.util
import io
import json
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch


TOOLS = Path(__file__).resolve().parents[1] / "tools/chat-export"
spec = importlib.util.spec_from_file_location("chat_export_cli", TOOLS / "cli.py")
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)


class ChatExportBulkTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)

    def test_only_complete_listings_from_the_same_site_can_report_missing_ids(self):
        previous = self.directory / "previous.json"
        current = self.directory / "current.json"
        old = {"site": "chatgpt", "complete": True, "issues": [], "chats": [{"id": "previous-chat"}]}
        new = {**old, "chats": []}
        previous.write_text(json.dumps(old), encoding="utf-8")
        current.write_text(json.dumps(new), encoding="utf-8")
        self.assertEqual([c["id"] for c in cli.diff_listings(previous, current)["vanished"]], ["previous-chat"])
        for path, original in ((previous, old), (current, new)):
            for changed in ({k: v for k, v in original.items() if k != "complete"},
                            {**original, "complete": False}, {**original, "issues": ["incomplete page"]},
                            {**original, "site": "claude"}, {**original, "chats": [{}]}):
                with self.subTest(path=path, listing=changed):
                    path.write_text(json.dumps(changed), encoding="utf-8")
                    diff = cli.diff_listings(previous, current)
                    self.assertFalse(diff["comparable"])
                    self.assertEqual(diff["vanished"], [])
            path.write_text(json.dumps(original), encoding="utf-8")

    def test_negative_canary_is_refused_before_bridge_or_destination_access(self):
        dest = self.directory / "exports"
        with patch.object(cli, "pick_bridge") as pick, redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as error:
                cli.main(["bulk", "--site", "chatgpt", "--dest", str(dest), "--max-chats", "-1"])
        self.assertEqual(error.exception.code, 2)
        pick.assert_not_called()
        self.assertFalse(dest.exists())

    def test_cli_main_preserves_utf8_stdout_error_handler(self):
        for initial_encoding in ("utf-8", "cp1252"):
            with self.subTest(initial_encoding=initial_encoding):
                fake_stdout = io.TextIOWrapper(io.BytesIO(), encoding=initial_encoding, errors="replace")
                with patch.object(cli.sys, "stdout", fake_stdout), patch.object(cli, "pick_bridge"), redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as error:
                        cli.main(["bulk", "--site", "chatgpt", "--dest", str(self.directory / "exports"), "--max-chats", "-1"])
                self.assertEqual(error.exception.code, 2)
                self.assertEqual(fake_stdout.encoding.lower().replace("_", "-"), "utf-8")
                self.assertEqual(fake_stdout.errors, "replace")

    def test_invalid_cutoffs_are_refused_before_listing_or_creating_exports(self):
        dest = self.directory / "exports"
        state = self.directory / "state.json"
        state.write_text(json.dumps({"sites": {"chatgpt": {"user_id": "user-123", "next_updated_since": False}}}), encoding="utf-8")
        for command in (
            ["list", "--site", "chatgpt", "--updated-since", "invalid"],
            ["list", "--site", "chatgpt", "--state-file", str(state)],
            ["bulk", "--site", "all", "--dest", str(dest), "--updated-since", ""],
            ["bulk", "--site", "all", "--dest", str(dest), "--incremental", "--state-file", str(state)],
        ):
            with self.subTest(command=command), patch.object(cli, "pick_bridge") as pick:
                with redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(cli.main(command), 2)
                self.assertIn("cutoff", errors.getvalue())
                pick.assert_not_called()
                self.assertFalse(dest.exists())

    @unittest.skipUnless(shutil.which("node"), "Node.js is required to exercise the extension runner")
    def test_extension_refuses_bad_limits_before_listing_and_honors_valid_limits(self):
        script = """
            const assert = require('node:assert/strict');
            let listings = 0;
            global.window = {
                async bulkList() {
                    listings++;
                    window.__bulk = {items: [0, 1, 2, 3]};
                    return {};
                },
                bulkStart() {}, bulkStatus() {}, addEventListener() {}, removeEventListener() {}
            };
            require(process.argv[1]);
            (async () => {
                for (const maxChats of [-1, 1.5, '2']) {
                    const response = await window.__waryRunner.startBulk({maxChats});
                    assert.match(response.error, /nonnegative/);
                }
                assert.equal(listings, 0);
                for (const [maxChats, count] of [[0, 0], [2, 2], [null, 4]]) {
                    await window.__waryRunner.startBulk({maxChats});
                    assert.equal(window.__bulk.items.length, count);
                }
            })().catch(error => { console.error(error); process.exitCode = 1; });
        """
        subprocess.run(["node", "-e", script, str(TOOLS / "extension/main_runner.js")], check=True)

    def run_bulk(self, status, *extra):
        dest = self.directory / "exports"
        state = self.directory / "state.json"
        args = ["bulk", "--dest", str(dest), "--incremental", "--state-file", str(state),
                "--update-state", "--json", "--no-finalize", *extra]
        bridge = Mock()
        bridge.rpc.side_effect = [{"result": {"signed_in": True, "user_id": "user-123"}},
                                  {"result": {"list_result": {"listed_at": "2026-11-24T12:00:00Z"}}}]
        bridge.job.return_value = {"done": True, "done_payload": {"status": status}}
        output = io.StringIO()
        with patch.object(cli, "pick_bridge", return_value=bridge), redirect_stdout(output), redirect_stderr(io.StringIO()):
            code = cli.main(args)
        start = bridge.rpc.call_args_list[1].args
        self.assertEqual(start[0], "bulk_start")
        return code, json.loads(output.getvalue()), start[1]

    def test_stopping_preserves_cutoff_then_resume_skips_only_the_saved_chat(self):
        state = self.directory / "state.json"
        cutoff = "2026-11-23T09:00:00Z"
        initial = json.dumps({"sites": {"chatgpt": {"user_id": "user-123", "next_updated_since": cutoff}}})
        state.write_text(initial, encoding="utf-8")
        finished = {"done": True, "listing_complete": True, "next": 2, "total": 2}
        code, result, request = self.run_bulk({**finished, "done": False, "next": 1}, "--site", "all")
        self.assertNotEqual(code, 0)
        self.assertFalse(result["ok"])
        self.assertFalse(result["state_updated"])
        self.assertEqual([r["site"] for r in result["sites"]], ["chatgpt"])
        self.assertEqual(request["updated_since"], cutoff)
        self.assertEqual(json.loads(state.read_text(encoding="utf-8"))["sites"]["chatgpt"]["next_updated_since"], cutoff)
        self.assertEqual(json.loads(state.read_text(encoding="utf-8"))["sites"]["chatgpt"]["user_id"], "user-123")

        saved = self.directory / "exports/_incoming/saved.json"
        saved.write_text(json.dumps({"conversation": {"source": "ChatGPT", "id": "aaaabbbb-first"}}), encoding="utf-8")
        code, result, request = self.run_bulk({**finished, "next": 1, "total": 1}, "--site", "chatgpt")
        self.assertEqual(code, 0)
        self.assertEqual(request["updated_since"], cutoff)
        self.assertEqual(request["skip"], ["aaaabbbb"])
        self.assertTrue(result["state_updated"])
        self.assertEqual(json.loads(state.read_text(encoding="utf-8"))["sites"]["chatgpt"]["next_updated_since"],
                         "2026-11-24T11:55:00Z")

    def test_completed_canaries_and_unknown_coverage_do_not_advance_state(self):
        for cap in (0, 3):
            code, result, request = self.run_bulk({"done": True, "listing_complete": True},
                                                   "--site", "chatgpt", "--max-chats", str(cap))
            self.assertEqual(code, 0)
            self.assertTrue(result["partial_canary"])
            self.assertEqual(request["max_chats"], cap)
            self.assertFalse(result["state_updated"])
        for status in ({"done": True}, {"listing_complete": True}):
            code, result, _ = self.run_bulk(status, "--site", "chatgpt")
            self.assertNotEqual(code, 0)
            self.assertFalse(result["state_updated"])
        bound = json.loads((self.directory / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(bound["sites"]["chatgpt"], {"user_id": "user-123"})
