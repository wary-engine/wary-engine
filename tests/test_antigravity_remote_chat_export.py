"""Offline verification for Antigravity Remote (cloud) chat-export adapter and Wary intake parity."""
from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL_DIR = (
    ROOT / "distribution" / "tools" / "chat-export"
    if (ROOT / "distribution" / "tools" / "chat-export").is_dir()
    else ROOT / "tools" / "chat-export"
)


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestAntigravityRemoteChatExport(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wary-ag-remote-export-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def test_extension_manifest_parity_and_cli_url_parsing(self) -> None:
        install_bridge = _load_module("ag_install_bridge", TOOL_DIR / "install_bridge.py")
        cli = _load_module("ag_cli", TOOL_DIR / "cli.py")

        self.assertEqual(install_bridge.default_extension_id(), "bdaginmdpkmhpbeidkhcjkdonhnemlhk")
        self.assertIn("antigravity.js", install_bridge.EXPORTER_FILES)
        parity = install_bridge.check_exporter_parity()
        self.assertTrue(all(parity.values()), f"exporter parity drift: {parity}")

        manifest = json.loads((TOOL_DIR / "extension" / "manifest.json").read_text(encoding="utf-8"))
        self.assertIn("https://antigravity.google.com/*", manifest["host_permissions"])
        popup_html = (TOOL_DIR / "extension" / "popup.html").read_text(encoding="utf-8")
        self.assertIn("antigravity.google.com", popup_html)

        uid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        self.assertEqual(cli.parse_chat_url(f"https://antigravity.google.com/remote/{uid}"), ("antigravity", uid))
        self.assertEqual(cli.parse_chat_url(f"https://antigravity.google.com/remote/c/{uid.upper()}?project=proj-1"), ("antigravity", uid))
        self.assertEqual(cli.parse_chat_url(f"https://antigravity.google.com/u/1/remote/{uid}"), ("antigravity", uid))
        with self.assertRaises(ValueError):
            cli.parse_chat_url("https://antigravity.google.com/remote/c/rc~local-machine-thread")
        self.assertIn("antigravity", cli.ALL_SITES)
        self.assertNotIn("antigravity", cli.BACKGROUND_SITES)
        self.assertIn("antigravity", cli.DEFAULT_PACE)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required to exercise antigravity.js and bulk.js")
    def test_antigravity_js_jspb_parser_and_end_to_end_validate_finalize(self) -> None:
        out_dir = self.tmp / "export_root"
        incoming = out_dir / "_incoming"
        incoming.mkdir(parents=True)
        inventory = self.tmp / "inventory.json"

        script = r"""
            const assert = require('node:assert/strict');
            const crypto = require('node:crypto');
            const fs = require('node:fs');
            const path = require('node:path');
            const vm = require('node:vm');

            const agSrc = fs.readFileSync(process.argv[1], 'utf8');
            const bulkSrc = fs.readFileSync(process.argv[2], 'utf8');
            const incomingDir = process.argv[3];

            const CLOUD_ID = '11111111-2222-3333-4444-555555555555';
            const CLOUD_RESOURCE_ID = `v1/default/jetski_remote_agents_3p_devbox/${CLOUD_ID}`;
            const RC_ID = 'v1/default/local/rc~local-workstation-0001';
            const SUBAGENT_ID = '99999999-8888-7777-6666-555555555555';
            const TEST_API_KEY = 'AIza' + 'SyTestKeyValueForOfflineCheck123456';

            // Construct realistic jspb positional arrays (including sparse trailing overflow objects for fields 94 and 154).
            const makeSparseStep = (type, meta, denseFields, overflow) => {
                const arr = new Array(20).fill(null);
                arr[0] = type;
                arr[3] = 3; // DONE
                arr[4] = meta;
                for (const [fieldNum, val] of Object.entries(denseFields || {})) {
                    arr[Number(fieldNum) - 1] = val;
                }
                if (overflow) arr.push(overflow);
                return arr;
            };

            const userInputPayload = new Array(19).fill(null);
            userInputPayload[2] = [['Check the deployment config.']]; // items (field 3)
            userInputPayload[6] = [['Keep staging isolated.', 'deadbeef0123456789abcdef', '/home/dev/secret.py', 'src/app/main.py']]; // artifact_comments (field 7)
            userInputPayload[8] = [['image/png', null, null, 'diagram', '/home/antigravity/upload/photo-1.png', null, null, 'm-1', 'photo-1.png']]; // media (field 9)
            userInputPayload[18] = 'client-msg-1'; // client_message_id (field 19)

            const plannerPayload = new Array(20).fill(null);
            plannerPayload[0] = 'Raw draft response.'; // response (field 1)
            plannerPayload[2] = 'SECRET INTERNAL CHAIN OF THOUGHT SHOULD NOT EXPORT'; // thinking (field 3)
            plannerPayload[5] = 'planner-msg-1'; // message_id (field 6)
            plannerPayload[7] = 'Staging is isolated and verified.'; // modified_response (field 8)

            const plannerToolOnly = new Array(20).fill(null);
            plannerToolOnly[2] = 'Thinking before tool call only';

            const notifyPayload = [null, 'Final summary ready for review.', 1]; // field 2 = notification_content
            const askQPayload = [[
                ['Target tier?', [['opt-a', 'Staging'], ['opt-b', 'Prod']], 0, ['opt-a'], 'plus canary check', 0],
            ]];

            const steps = [
                makeSparseStep(14, [[1798243201, 0], null, 4], { 19: userInputPayload }),
                makeSparseStep(15, [[1798243202, 0], null, 2], { 20: plannerToolOnly }),
                makeSparseStep(33, [[1798243203, 0], null, 2], {}), // SEARCH_WEB (tool step excluded)
                makeSparseStep(15, [[1798243204, 0], null, 2, null, null, null, [1798243205, 500000000]], { 20: plannerPayload }),
                makeSparseStep(138, [[1798243210, 0], null, 4, null, null, null, null, [1798243212, 0]], {}, { '154': askQPayload }),
                makeSparseStep(82, [[1798243220, 0], null, 2, null, null, null, null, [1798243221, 0]], {}, { '94': notifyPayload }),
                makeSparseStep(14, [[1798243225, 0], null, 5], { 19: ['System injection must be skipped'] }), // source=5 SYSTEM
            ];

            const convRespPage1 = [
                CLOUD_ID,
                [
                    CLOUD_ID, CLOUD_ID, 3, null, null, null,
                    [
                        [[0, 1, 2, 3, 4, 5, 6], steps, 7], // steps_update
                        null, null, null,
                        [null, [1798243200, 0], null, null, null, null, null, null, null, null, null, null, null, null, null, null, null, 'proj-alpha'], // metadata
                    ],
                    null, null,
                    [[0], [['deploy-plan.md', '# Plan\n1. Verify', '/brain/deploy-plan.md', [1798243220, 0]]], 1], // artifact_snapshots_update
                    { '27': [null, 1, null, [[0, 0, [1798243200, 0]]]] }, // turns_update (field 27 overflow)
                ],
                '', '', 0, 'Gemini 4 Neon',
            ];

            const subagentResp = [
                SUBAGENT_ID,
                [
                    SUBAGENT_ID, SUBAGENT_ID, 3, null, null, null,
                    [
                        [[0], [makeSparseStep(14, [[1798243201, 0], null, 4], { 19: userInputPayload })], 1],
                        null, null, null,
                        [null, [1798243200, 0], null, CLOUD_ID, CLOUD_ID], // parent_conversation_id at field 4
                    ],
                ],
            ];

            const summaryCloud = new Array(27).fill(null);
            summaryCloud[0] = 'Fallback summary';
            summaryCloud[2] = [1798243221, 0]; // last_modified_time
            summaryCloud[3] = CLOUD_RESOURCE_ID;
            summaryCloud[6] = [1798243200, 0]; // created_time
            summaryCloud[14] = ['Deploy Check', null, ['ops'], 0, null, null, null, null, null, null, null, 0, null, null, null, null, null, null, null, null, null, null, 'proj-alpha'];
            summaryCloud[26] = 1; // cloud = true

            const summaryRc = new Array(27).fill(null);
            summaryRc[0] = 'Local workstation session';
            summaryRc[2] = [1798243222, 0];
            summaryRc[3] = RC_ID;
            summaryRc[26] = 0;

            const rpcCalls = [];
            const sandbox = {
                console,
                URL,
                Blob,
                TextEncoder,
                setTimeout,
                clearTimeout,
                crypto: {
                    subtle: {
                        async digest(alg, data) {
                            const h = crypto.createHash('sha1').update(Buffer.from(data)).digest();
                            return h.buffer.slice(h.byteOffset, h.byteOffset + h.byteLength);
                        },
                    },
                },
                location: { origin: 'https://antigravity.google.com', hostname: 'antigravity.google.com', pathname: '/remote' },
                document: {
                    cookie: 'SAPISID=test-sapisid-val; __Secure-3PAPISID=test-3p-val',
                    scripts: [{ src: '', textContent: `const API_KEY="${TEST_API_KEY}";` }],
                    querySelector(sel) {
                        if (sel === 'ga-root') {
                            return { getAttribute: (k) => (k === 'data-user-id' ? '123456789012' : null) };
                        }
                        if (sel === 'meta[name="og-profile-acct"]') {
                            return { getAttribute: () => 'owner@example.test' };
                        }
                        return null;
                    },
                },
                fetch: async (url, opts) => {
                    const method = String(url).split('/').pop();
                    const headers = opts?.headers || {};
                    rpcCalls.push({ method, headers, body: JSON.parse(opts.body) });
                    assert.equal(headers['X-Goog-Api-Key'], TEST_API_KEY);
                    assert.match(headers['Authorization'], /SAPISIDHASH \d+_[0-9a-f]{40}(?:_e)?/);
                    assert.match(headers['Authorization'], /SAPISID3PHASH \d+_[0-9a-f]{40}(?:_e)?/);
                    if (method === 'GetUserProfile') {
                        assert.deepEqual(JSON.parse(opts.body), []);
                        return { ok: true, status: 200, headers: { get: () => null }, json: async () => ['owner@example.test', ['pro', 'Pro']] };
                    }
                    if (method === 'ListProjects') return { ok: true, status: 200, headers: { get: () => null }, json: async () => [[['proj-alpha', 'Alpha Platform']]] };
                    if (method === 'ListConversations') return { ok: true, status: 200, headers: { get: () => null }, json: async () => [[summaryCloud, summaryRc], ''] };
                    if (method === 'GetConversation') {
                        const cid = JSON.parse(opts.body)[0];
                        if (cid === SUBAGENT_ID) return { ok: true, status: 200, headers: { get: () => null }, json: async () => subagentResp };
                        return { ok: true, status: 200, headers: { get: () => null }, json: async () => convRespPage1 };
                    }
                    throw new Error(`unexpected RPC ${method}`);
                },
            };
            sandbox.window = sandbox;
            vm.runInNewContext(agSrc, sandbox, { filename: 'antigravity.js' });
            vm.runInNewContext(bulkSrc, sandbox, { filename: 'bulk.js' });

            (async () => {
                // 1. Auth check returns numeric ID only, never email.
                const auth = await sandbox.antigravityAuth();
                assert.deepEqual(JSON.parse(JSON.stringify(auth)), { signed_in: true, status: 200, user_id: '123456789012' });
                assert.ok(!JSON.stringify(auth).includes('owner@example.test'));

                // 2. bulkList enumerates cloud run and filters out rc~ Remote Control.
                const listed = await sandbox.bulkList();
                assert.equal(listed.site, 'antigravity');
                assert.equal(listed.complete, true);
                assert.equal(listed.found, 1);
                assert.equal(listed.to_export, 1);
                assert.equal(sandbox.__bulk.items[0].id, CLOUD_ID);
                assert.equal(sandbox.__bulk.items[0].name, 'antigravity-deploy-check-11111111');

                // 3. Stream bulk export directly to incomingDir.
                sandbox.__pace = { gap: 0, floor: 0, jitter: 0, streak: 0, waits: 0 };
                sandbox.__exportSink = async (blob, filename) => {
                    const buf = Buffer.from(await blob.arrayBuffer());
                    fs.writeFileSync(path.join(incomingDir, filename), buf);
                };
                sandbox.bulkStart({ flushEvery: 0 });
                await sandbox.__bulkPromise;
                const st = sandbox.bulkStatus();
                assert.equal(st.done, true);
                assert.equal(st.written, 1);
                assert.equal(st.errors, 0);

                // 4. Verify exported JSON contents and privacy invariants.
                const exportedPath = path.join(incomingDir, 'antigravity-deploy-check-11111111.json');
                const doc = JSON.parse(fs.readFileSync(exportedPath, 'utf8'));
                assert.equal(doc.conversation.source, 'Antigravity');
                assert.equal(doc.conversation.id, CLOUD_ID);
                assert.equal(doc.conversation.resource_name, CLOUD_RESOURCE_ID);
                assert.equal(doc.conversation.url, `https://antigravity.google.com/remote/${CLOUD_ID}`);
                assert.equal(doc.conversation.project, 'Alpha Platform');
                assert.equal(doc.conversation.project_id, 'proj-alpha');
                assert.equal(doc.conversation.user.id, '123456789012');
                assert.equal(doc.conversation.message_count, 4);
                assert.equal(doc.conversation.artifact_count, 1);
                assert.ok(!JSON.stringify(doc).includes('owner@example.test'));
                assert.ok(!JSON.stringify(doc).includes('SECRET INTERNAL CHAIN OF THOUGHT'));
                assert.deepEqual(doc.messages.map(m => m.role), ['user', 'assistant', 'user', 'assistant']);
                assert.match(doc.messages[0].text, /Check the deployment config\./);
                assert.match(doc.messages[0].text, /Keep staging isolated\./);
                assert.ok(!doc.messages[0].text.includes('deadbeef0123456789abcdef'));
                assert.ok(!doc.messages[0].text.includes('/home/dev/secret.py'));
                assert.ok(!doc.messages[0].text.includes('src/app/main.py'));
                assert.equal(doc.messages[0].attachments[0].name, 'photo-1.png');
                assert.equal(doc.messages[1].text, 'Staging is isolated and verified.');
                assert.equal(doc.messages[1].model, 'Gemini 4 Neon');
                assert.match(doc.messages[2].text, /Target tier\?: Staging; plus canary check/);
                assert.equal(doc.messages[3].text, 'Final summary ready for review.');
                assert.equal(doc.artifacts[0].title, 'deploy-plan.md');

                // 5. Subagent and rc~ threads are refused cleanly.
                const [subRow] = await sandbox.exportAntigravity([{ id: SUBAGENT_ID, name: 'sub', relation: null }], { dryRun: true });
                assert.match(subRow.error, /subagent/);
                const [rcRow] = await sandbox.exportAntigravity([{ id: RC_ID, name: 'rc', relation: null }], { dryRun: true });
                assert.match(rcRow.error, /Remote Control/);
            })().catch(err => { console.error(err); process.exitCode = 1; });
        """

        proc = subprocess.run(
            ["node", "-e", script, str(TOOL_DIR / "antigravity.js"), str(TOOL_DIR / "bulk.js"), str(incoming)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

        # Validate & finalize the real exported files via validate.py and finalize.py
        val = subprocess.run(
            [sys.executable, "-I", "-B", str(TOOL_DIR / "validate.py"), str(incoming)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(val.returncode, 0, val.stdout + val.stderr)
        self.assertIn("OK", val.stdout)

        fin = subprocess.run(
            [sys.executable, "-I", "-B", str(TOOL_DIR / "finalize.py"), str(out_dir), str(inventory), str(TOOL_DIR / "validate.py")],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(fin.returncode, 0, fin.stdout + fin.stderr)
        inv = json.loads(inventory.read_text(encoding="utf-8"))
        self.assertEqual(inv["counts"]["by_site"], {"antigravity": 1})
        self.assertEqual(inv["chats"][0]["validator"]["status"], "OK")
        sorted_file = out_dir / inv["chats"][0]["file"]
        self.assertTrue(sorted_file.is_file())
        self.assertIn("antigravity/alpha-platform/", inv["chats"][0]["file"])

    def test_wary_intake_records_complexity_case_studies_and_recurring_parity(self) -> None:
        from wary.extract import floor_spans, source_complexity
        from wary.graph import records
        from wary.intake import case_studies, chat_export_sources, owner, recurring

        cid = "11111111-2222-3333-4444-555555555555"
        self.assertEqual(
            chat_export_sources.ref_for({"source": "Antigravity", "id": cid}),
            f"antigravity-remote:{cid}",
        )

        chat = {
            "conversation": {
                "source": "Antigravity",
                "id": cid,
                "title": "Cloud Sync Check",
                "url": f"https://antigravity.google.com/remote/{cid}",
                "project": "Alpha Platform",
                "created_at": "2026-12-26T18:00:00Z",
                "updated_at": "2026-12-26T18:05:00Z",
                "message_count": 2,
                "artifact_count": 0,
            },
            "messages": [
                {"id": "u1", "parent": None, "role": "user", "created_at": "2026-12-26T18:00:01Z", "text": "Run the checks."},
                {"id": "a1", "parent": "u1", "role": "assistant", "created_at": "2026-12-26T18:00:05Z", "text": "All green.", "model": "Gemini 4 Neon"},
            ],
            "artifacts": [],
        }
        rows = chat_export_sources.extract_messages(chat)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["speaker"], "Antigravity")
        self.assertEqual(rows[1]["native_model"], "Gemini 4 Neon")

        self.assertEqual(records.ASSISTANT_BY_SOURCE["antigravity-remote"], "Antigravity")
        self.assertEqual(records.source_tag(f"antigravity-remote:{cid}"), "antigravity-remote:11111111")
        self.assertIn("antigravity-remote", source_complexity.WEB_CHAT_FAMILIES)
        self.assertIn("antigravity-remote", source_complexity.SOURCE_FAMILIES)
        self.assertEqual(source_complexity.infer_source_family(ref=f"antigravity-remote:{cid}"), "antigravity-remote")
        self.assertEqual(source_complexity.infer_source_family(kind="Antigravity chat"), "antigravity-remote")
        self.assertEqual(source_complexity.infer_source_family(kind="Antigravity session"), "antigravity")
        self.assertEqual(source_complexity.analyze_source(chat).source_family, "antigravity-remote")

        self.assertEqual(case_studies.source_ref_for(None, "antigravity-remote", cid), f"antigravity-remote:{cid}")
        self.assertEqual(case_studies.source_ref_for(None, "antigravity", cid), f"antigravity:{cid}")
        self.assertTrue(case_studies.admission_status("antigravity-remote")["admitted"])
        self.assertEqual(case_studies.admission_status("antigravity-remote")["category"], "chat-export")
        self.assertIn("antigravity", floor_spans._ASSISTANT_LABELS)

        # Verify case_studies.read_source normalizes source='Antigravity' -> provider='antigravity-remote'
        sample_json = self.tmp / "antigravity-cloud-sync-11111111.json"
        sample_json.write_text(json.dumps(chat), encoding="utf-8")
        read_doc = case_studies.read_source(sample_json)
        self.assertEqual(read_doc["provider"], "antigravity-remote")
        self.assertEqual(read_doc["session_id"], cid)
        self.assertEqual(
            case_studies.source_ref_for(str(sample_json), read_doc["provider"], read_doc["session_id"]),
            f"antigravity-remote:{cid}",
        )

        # recurring._validate accepts 'antigravity' as a browser_site
        exporter_stub = self.tmp / "cli.py"
        exporter_stub.write_text("# stub\n", encoding="utf-8")
        scope_dir = self.tmp / "exports"
        scope_dir.mkdir()
        cfg = {
            "version": 2,
            "sources": [{"kind": "chat-export", "path": str(scope_dir)}],
            "browser_sites": ["antigravity"],
            "private_browser_sites": [],
            "exporter": str(exporter_stub),
            "profile": "local",
            "provider": None,
            "route": recurring._route("local", None),
            "group": "wary-dev-test",
            "neo4j_uri": "bolt://127.0.0.1:7687",
            "neo4j_database": "neo4j",
            "registry": str(self.tmp / "reg"),
            "dollars": 0.0,
            "calls": 10,
            "approved_by": owner.owner_name(),
            "approved_at": "2026-12-26T18:00:00Z",
        }
        recurring._validate(cfg)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required to test antigravity.js edge cases")
    def test_antigravity_js_review_regression_guards(self) -> None:
        script = r"""
            const assert = require('node:assert/strict');
            const crypto = require('node:crypto');
            const fs = require('node:fs');
            const vm = require('node:vm');

            const agSrc = fs.readFileSync(process.argv[1], 'utf8');
            const TEST_API_KEY = 'AIza' + 'SyRegressionGuardKeyCheck1234567890';

            function makeSandbox({ userIdAttr = '123456789012', emailMeta = '', fetchImpl }) {
                const sandbox = {
                    console, URL, Blob, TextEncoder, setTimeout, clearTimeout,
                    crypto: {
                        subtle: {
                            async digest(alg, data) {
                                const h = crypto.createHash('sha1').update(Buffer.from(data)).digest();
                                return h.buffer.slice(h.byteOffset, h.byteOffset + h.byteLength);
                            },
                        },
                    },
                    location: { origin: 'https://antigravity.google.com', hostname: 'antigravity.google.com', pathname: '/remote' },
                    document: {
                        cookie: 'SAPISID=test-sapisid-val',
                        scripts: [{ src: '', textContent: `const API_KEY="${TEST_API_KEY}";` }],
                        querySelector(sel) {
                            if (sel === 'ga-root') return { getAttribute: (k) => (k === 'data-user-id' ? userIdAttr : null) };
                            if (sel === 'meta[name="og-profile-acct"]' && emailMeta) return { getAttribute: () => emailMeta };
                            return null;
                        },
                    },
                    fetch: fetchImpl,
                };
                sandbox.window = sandbox;
                vm.runInNewContext(agSrc, sandbox, { filename: 'antigravity.js' });
                return sandbox;
            }

            const makeStep = (type, ts, fieldNum, payload) => {
                const arr = new Array(20).fill(null);
                arr[0] = type; arr[3] = 3; arr[4] = [[ts, 0], null, type === 14 ? 4 : 2];
                arr[fieldNum - 1] = payload;
                return arr;
            };

            (async () => {
                // 1. Email-shaped data-user-id is rejected; unbound auth does not double-send 401 when email is empty.
                let authCalls = 0;
                const sb1 = makeSandbox({
                    userIdAttr: 'person@example.test',
                    emailMeta: '',
                    fetchImpl: async () => { authCalls++; return { ok: false, status: 401, headers: { get: () => null } }; },
                });
                const auth1 = await sb1.antigravityAuth();
                assert.equal(auth1.signed_in, false);
                assert.equal(auth1.user_id, null);
                assert.equal(authCalls, 1);

                // 2. ListProjects HTTP 500 + malformed ListConversations payload fail completeness.
                const sb2 = makeSandbox({
                    fetchImpl: async (url) => {
                        const m = String(url).split('/').pop();
                        if (m === 'ListProjects') return { ok: false, status: 500, headers: { get: () => null } };
                        if (m === 'ListConversations') return { ok: true, status: 200, headers: { get: () => null }, json: async () => ({ unexpected: true }) };
                        throw new Error(m);
                    },
                });
                const list2 = await sb2.antigravityList();
                assert.equal(list2.complete, false);
                assert.ok(list2.issues.some(i => i.source === 'projects' && i.status === 500));
                assert.ok(list2.issues.some(i => i.source === 'cloud' && /invalid/.test(i.reason)));

                // 3. Multi-page GetConversation persists HTTP 400 compact fallback across pages & preserves implicit indices.
                const sentBodies = [];
                const u1 = new Array(19).fill(null); u1[2] = [['Page 1 prompt']];
                const a1 = new Array(20).fill(null); a1[0] = 'Page 2 reply';
                const sb3 = makeSandbox({
                    fetchImpl: async (url, opts) => {
                        const m = String(url).split('/').pop();
                        const body = JSON.parse(opts.body);
                        if (m === 'ListProjects') return { ok: true, status: 200, headers: { get: () => null }, json: async () => [[]] };
                        if (m === 'ListConversations') return { ok: true, status: 200, headers: { get: () => null }, json: async () => [[], ''] };
                        if (m === 'GetConversation') {
                            sentBodies.push(body);
                            if (body.length === 5) return { ok: false, status: 400, headers: { get: () => null } };
                            if (body.length === 1) {
                                return {
                                    ok: true, status: 200, headers: { get: () => null },
                                    json: async () => ['cid-mp', ['cid-mp', 'cid-mp', 3, null, null, null, [[null, [makeStep(14, 1798243201, 19, u1)]]]], 'tok2'],
                                };
                            }
                            if (body[1] === 'tok2') {
                                return {
                                    ok: true, status: 200, headers: { get: () => null },
                                    json: async () => ['cid-mp', ['cid-mp', 'cid-mp', 3, null, null, null, [[null, [makeStep(15, 1798243202, 20, a1)]]]], ''],
                                };
                            }
                        }
                        throw new Error(m);
                    },
                });
                sb3.__pace = { gap: 0, floor: 0, jitter: 0, streak: 0, waits: 0 };
                let savedJson = null;
                sb3.__exportSink = async (blob) => { savedJson = JSON.parse(await blob.text()); };
                const [row3] = await sb3.exportAntigravity([{ id: 'cid-mp', name: 'mp', relation: null }]);
                assert.equal(row3.error, undefined);
                assert.deepEqual(sentBodies, [['cid-mp', null, 500, null, 3], ['cid-mp'], ['cid-mp', 'tok2']]);
                assert.deepEqual(savedJson.messages.map(m => m.text), ['Page 1 prompt', 'Page 2 reply']);

                // 4. Repeated GetConversation cursor fails closed instead of silently truncating.
                const sb4 = makeSandbox({
                    fetchImpl: async (url) => {
                        const m = String(url).split('/').pop();
                        if (m === 'ListProjects') return { ok: true, status: 200, headers: { get: () => null }, json: async () => [[]] };
                        if (m === 'ListConversations') return { ok: true, status: 200, headers: { get: () => null }, json: async () => [[], ''] };
                        return {
                            ok: true, status: 200, headers: { get: () => null },
                            json: async () => ['cid-loop', ['cid-loop', 'cid-loop', 3, null, null, null, [[[0], [makeStep(14, 1798243201, 19, u1)]]]], 'stuck-tok'],
                        };
                    },
                });
                sb4.__pace = { gap: 0, floor: 0, jitter: 0, streak: 0, waits: 0 };
                const [row4] = await sb4.exportAntigravity([{ id: 'cid-loop', name: 'loop', relation: null }], { dryRun: true });
                assert.match(row4.error, /repeated GetConversation pagination cursor/);
            })().catch(err => { console.error(err); process.exitCode = 1; });
        """
        proc = subprocess.run(
            ["node", "-e", script, str(TOOL_DIR / "antigravity.js")],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
