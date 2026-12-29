"""Tests for compact/normalized default MCP payloads on search_claims and get_node_claims."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from wary.intake import owner
from wary.recall import serve


def _sample_verbose_claim(idx: int, *, quote_len: int = 80, contract: str | None = None,
                          actor: str = "Owner", actor_role: str = "owner",
                          with_relations: bool = False, with_adoption: bool = False) -> dict:
    quote = ("Exact verbatim evidence span " * ((quote_len // 28) + 2))[:quote_len]
    return {
        "record": f"37a0496b27401483:785ce9926d39:R{idx}",
        "logical": f"37a0496b27401483:log{idx:06d}",
        "contract": contract or owner.contract("record"),
        "kind": "DECISION" if idx % 2 == 0 else "REQUIREMENT",
        "statement": f"Settled rule number {idx} for the evaluation pipeline.",
        "project_names": ["Wary"] if idx == 0 else [],
        "start_turn": 1,
        "end_turn": 14,
        "decided_by": "Owner" if idx == 0 else None,
        "decided_at": "2026-12-24T14:11:58+00:00" if idx == 0 else None,
        "actor": actor,
        "actor_role": actor_role,
        "authored_by": "user",
        "stance": "stated",
        "valence": None,
        "conditions": "",
        "reason": "Clear latency win" if idx == 0 else "",
        "uncertainty": "",
        "evidence": [{
            "message": idx + 1,
            "native_id": f"step_{idx}",
            "episode": f"9760e2f9-9d8e-50c3-8404-8ce32cd2f1{idx:02d}",
            "quote": quote,
            "sentence": f"Lead-in context before {quote} and trailing context.",
            "speaker": actor,
            "role": "user",
            "match": "exact",
            "verbatim": True,
        }],
        "adoption": ([{
            "by": owner.owner_role(),
            "stance": "adopted",
            "reviewed": True,
            "evidence": [{
                "message": idx + 2,
                "episode": f"11111111-9d8e-50c3-8404-8ce32cd2f1{idx:02d}",
                "quote": "Approved, go ahead.",
                "sentence": "Approved, go ahead.",
                "match": "exact",
                "verbatim": True,
            }],
        }] if with_adoption else []),
        "changes": [],
        "valid_at": "2026-12-24T14:11:58+00:00",
        "source_ref": f"antigravity:sess-{idx}",
        "relations": ([{
            "how": "replaces",
            "logical": "37a0496b27401483:old001",
            "statement": "Older rule",
            "valid_at": "2026-12-20T10:00:00+00:00",
            "reason": "",
        }] if with_relations else []),
        "identity": "minted",
        "lineage": None,
        "invalid_at": None,
        "current": True,
        "extraction": {
            "model": "local-30b",
            "run": "+".join(f"live-layer{i}-abcdef012345" for i in range(8)),
            "review": "code-checked, not reviewed",
            "revision": "a" * 64,
        },
        "uuid": f"dbce34fd-202a-5d33-b699-2094412fe9{idx:02d}",
        "source_node_uuid": "ebe36dc1-b0bf-58d6-9e7e-d46445e6d784",
        "target_node_uuid": f"243269f3-1dca-5020-a95f-a49081c6f9{idx:02d}",
        "rerank_score": 0.9991363883018494,
    }


def _sample_verbose_trace() -> dict:
    return {
        "strategy": "canonical-broad-1",
        "requested": "canonical",
        "selection_representation": "legacy",
        "temporal_legacy": False,
        "before": None,
        "pool": 30,
        "channel_limit": 60,
        "eligibility": "published served-contract records in group/kind",
        "channels": {
            "lexical": {"seconds": 0.5, "count": 60, "ids": [f"00000000-0000-5000-8000-{i:012d}" for i in range(60)]},
            "semantic": {"seconds": 0.4, "count": 60, "ids": [f"11111111-0000-5000-8000-{i:012d}" for i in range(60)]},
        },
        "snapshot": "separate canonical read queries, not an atomic snapshot",
        "fusion": [{"uuid": f"00000000-0000-5000-8000-{i:012d}", "score": 1.0 / (i + 1), "retained": i < 30} for i in range(100)],
        "superseded_follow": {"mode": "indexed_subset", "scanned": 4, "resolved_count": 2, "injected_uuids": ["a", "b"]},
        "reranker": {"window_tokens": 512, "truncated": False},
        "project_scope": {"status": "resolved", "name": "Wary"},
    }


def test_compact_claim_payload_shrinks_dramatically_and_preserves_provenance():
    raw = {
        "group": "wary-test",
        "claims": [
            _sample_verbose_claim(0, with_relations=True, with_adoption=True),
            _sample_verbose_claim(1, quote_len=600, contract=owner.contract("observation"),
                                  actor="Assistant", actor_role="conversation_assistant"),
            *[_sample_verbose_claim(i) for i in range(2, 10)],
        ],
        "retrieval": _sample_verbose_trace(),
    }
    compact = serve.compact_claim_payload(raw)

    raw_bytes = len(json.dumps(raw, indent=2, ensure_ascii=False))
    compact_bytes = len(json.dumps(compact, indent=2, ensure_ascii=False))
    assert raw_bytes / compact_bytes >= 4.0, f"Expected >=4x shrink, got {raw_bytes} -> {compact_bytes}"

    # Retrieval drops channels/fusion UUID dumps while preserving strategy, returned, project_scope, superseded_followed.
    ret = compact["retrieval"]
    assert "channels" not in ret and "fusion" not in ret
    assert ret["strategy"] == "canonical-broad-1"
    assert ret["returned"] == 10
    assert ret["project_scope"] == {"status": "resolved", "name": "Wary"}
    assert ret["superseded_followed"] == 2

    # Claim 0: default contract omitted, extraction/nulls dropped, provenance/relations/adoption intact.
    c0 = compact["claims"][0]
    assert "extraction" not in c0
    assert "contract" not in c0
    assert "actor_role" not in c0  # matches actor.lower()
    assert "current" not in c0
    assert "valence" not in c0 and "conditions" not in c0 and "changes" not in c0
    assert c0["uuid"] == raw["claims"][0]["uuid"]
    assert c0["record"] == raw["claims"][0]["record"]
    assert c0["logical"] == raw["claims"][0]["logical"]
    assert c0["valid_at"] == "2026-12-24T14:11:58Z"
    assert c0["rerank_score"] == 0.9991
    assert c0["relations"][0]["how"] == "replaces"
    assert "reason" not in c0["relations"][0]  # empty string dropped
    assert c0["adoption"][0]["stance"] == "adopted"
    ev0 = c0["evidence"][0]
    assert ev0["episode"] == raw["claims"][0]["evidence"][0]["episode"]
    assert ev0["verbatim"] is True
    assert "sentence" not in ev0 and "match" not in ev0 and "native_id" not in ev0

    # Claim 1: non-default contract kept, non-matching actor_role kept, long quote bounded & flagged.
    c1 = compact["claims"][1]
    assert c1["contract"] == owner.contract("observation")
    assert c1["actor_role"] == "conversation_assistant"
    ev1 = c1["evidence"][0]
    assert ev1["quote_truncated"] is True
    assert ev1["quote"].endswith("…")
    assert len(ev1["quote"]) <= serve.COMPACT_QUOTE_MAX_CHARS + 1


def test_claim_search_and_node_read_verbose_toggle_and_validation():
    fake_server = SimpleNamespace(
        config=SimpleNamespace(graphiti=SimpleNamespace(group_id="wary-test")),
        graphiti_service=SimpleNamespace(get_client=AsyncMock(return_value=SimpleNamespace(driver=object()))),
    )

    # Non-boolean verbose fails closed on both endpoints.
    err_sc = asyncio.run(serve.claim_search(fake_server, "test", verbose="yes"))
    assert "error" in err_sc and "verbose" in err_sc["error"]
    err_nc = asyncio.run(serve.node_read(fake_server, "get_node_claims", ["243269f3-1dca-5020-a95f-a49081c6f900"], verbose="yes"))
    assert "error" in err_nc and "verbose" in err_nc["error"]

    # search_claims default compact vs verbose=True.
    sample_claims = [_sample_verbose_claim(0)]
    async def _fake_read_claims(client, group, query, **kw):
        kw["trace"].update(_sample_verbose_trace())
        return sample_claims

    with patch("wary.graph.records.read_claims", side_effect=_fake_read_claims):
        res_compact = asyncio.run(serve.claim_search(fake_server, "pipeline"))
        res_verbose = asyncio.run(serve.claim_search(fake_server, "pipeline", verbose=True))
    assert "extraction" not in res_compact["claims"][0]
    assert "channels" not in res_compact["retrieval"]
    assert "extraction" in res_verbose["claims"][0]
    assert "channels" in res_verbose["retrieval"]

    # get_node_claims default compact vs verbose=True.
    raw_node_result = {
        "group": "wary-test",
        "results": [{
            "node_uuid": "243269f3-1dca-5020-a95f-a49081c6f900",
            "available": True,
            "node": {"uuid": "243269f3-1dca-5020-a95f-a49081c6f900", "name": "Wary", "labels": ["Entity", "Project"], "aliases": [], "scope": None},
            "claims": [_sample_verbose_claim(0)],
            "eligible_leaf_count": 1,
            "returned_unit_count": 1,
            "eligible_leaf_count_basis": "candidate query before hydration",
            "count_unit": "leaves",
            "truncated": False,
        }],
        "kinds": ["DECISION", "CORRECTION", "REQUIREMENT"],
        "limit_per_node": 10,
        "history": False,
        "before": None,
        "group_assertions": False,
        "ordering": "source valid_at DESC",
        "batch_limit": 50,
        "requested_count": 1,
        "unique_request_count": 1,
        "limitations": ["separate read queries"],
    }
    with patch("wary.recall.node_reads.get_node_claims", new=AsyncMock(return_value=raw_node_result)):
        nc_compact = asyncio.run(serve.node_read(fake_server, "get_node_claims", ["243269f3-1dca-5020-a95f-a49081c6f900"]))
        nc_verbose = asyncio.run(serve.node_read(fake_server, "get_node_claims", ["243269f3-1dca-5020-a95f-a49081c6f900"], verbose=True))

    assert "limitations" not in nc_compact
    assert "extraction" not in nc_compact["results"][0]["claims"][0]
    assert "aliases" not in nc_compact["results"][0]["node"]
    assert "limitations" in nc_verbose
    assert "extraction" in nc_verbose["results"][0]["claims"][0]


def test_core_mcp_schema_has_verbose_param_and_stays_read_only():
    isolated = SimpleNamespace(
        mcp=serve.MCPServer("Wary Test Server", instructions=serve.MCP_INSTRUCTIONS),
        GraphitiService=type("DummyService", (), {"initialize": staticmethod(lambda self, **kw: None)}),
        config=SimpleNamespace(
            graphiti=SimpleNamespace(group_id="wary-test"),
            database=SimpleNamespace(providers=SimpleNamespace(neo4j=SimpleNamespace(database="neo4j"))),
        ),
        graphiti_service=None,
    )
    serve.register_read_tools(isolated)
    serve.restrict(isolated)
    tools = {t.name: t for t in isolated.mcp._tool_manager.list_tools()}
    for name in ("search_claims", "get_node_claims"):
        props = tools[name].parameters.get("properties", {})
        assert "verbose" in props
        assert props["verbose"].get("default") is False
    wire_bytes = sum(len(json.dumps({"name": t.name, "description": t.description, "parameters": t.parameters})) for t in tools.values())
    assert wire_bytes < 16000, f"Core MCP Turn-1 schema wire size unexpectedly bloated: {wire_bytes} bytes"


def test_internal_claim_callers_pass_verbose_true():
    """Every internal recall/librarian/inquiry caller of search_claims or get_node_claims must request verbose=True."""
    import ast
    from pathlib import Path

    wary_pkg = Path(serve.__file__).resolve().parents[1]
    targets = [
        p
        for sub in ("recall", "librarian", "intake")
        if (wary_pkg / sub).is_dir()
        for p in sorted((wary_pkg / sub).glob("*.py"))
        if p.name != "serve.py"
    ]
    checked = 0
    for path in targets:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            # Inspect function body excluding nested defs so each helper is checked independently.
            own_calls = []
            stack = list(node.body)
            while stack:
                cur = stack.pop()
                if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                if isinstance(cur, ast.Call):
                    callee = cur.func.attr if isinstance(cur.func, ast.Attribute) else (cur.func.id if isinstance(cur.func, ast.Name) else "")
                    if callee in {"call", "call_tool", "guarded_read", "_reader_call", "branch", "fetch"}:
                        for arg in cur.args:
                            if isinstance(arg, ast.Constant) and arg.value in ("search_claims", "get_node_claims"):
                                own_calls.append((cur, arg.value))
                stack.extend(ast.iter_child_nodes(cur))
            if not own_calls:
                continue
            checked += len(own_calls)
            fn_src = ast.get_source_segment(source, node) or ""
            has_verbose = ("verbose=True" in fn_src) or ("'verbose': True" in fn_src) or ('"verbose": True' in fn_src)
            assert has_verbose, (
                f"{path.name}:{node.lineno} ({node.name}) calls {[t for _, t in own_calls]} without verbose=True"
            )
    assert checked >= 8, f"Expected >= 8 internal claim call sites, found {checked}"


def test_hook_retrieve_node_hop_callers_pass_verbose_and_preserve_verbatim():
    """Pass-2 node_claims / _node_hop_fetch must pass verbose=True so hook_render keeps exact untruncated quotes."""
    from contextlib import asynccontextmanager
    from wary.recall import hook_render, hook_retrieve

    captured_calls: list[tuple[str, dict]] = []
    long_claim = _sample_verbose_claim(0, quote_len=480)
    node_uuid = "243269f3-1dca-5020-a95f-a49081c6f900"

    class _FakeSession:
        def __init__(self, read, write):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def initialize(self):
            return None

        async def call_tool(self, name: str, args: dict):
            captured_calls.append((name, dict(args)))
            if name == "get_node_links":
                payload = {"links": [], "incoming_members": [], "incoming_member_counts": {}}
            elif name == "get_node_claims":
                raw = {
                    "group": "wary-test",
                    "results": [{
                        "node_uuid": node_uuid,
                        "available": True,
                        "node": {"uuid": node_uuid, "name": "Wary", "labels": ["Entity", "Project"]},
                        "claims": [long_claim],
                    }],
                }
                payload = raw if args.get("verbose") is True else serve.compact_node_claims_payload(raw)
            else:
                raise AssertionError(f"Unexpected tool {name}")
            return SimpleNamespace(isError=False, structuredContent=payload, content=[])

    @asynccontextmanager
    async def _fake_transport(url):
        yield (None, None)

    with patch("mcp.ClientSession", _FakeSession), \
         patch("mcp.client.streamable_http.streamable_http_client", _fake_transport):
        res1 = asyncio.run(hook_retrieve.node_claims("http://127.0.0.1:18090/mcp", [node_uuid]))
        res2 = asyncio.run(hook_retrieve._node_hop_fetch("http://127.0.0.1:18090/mcp", [node_uuid], include_neighbors=False))

    nc_calls = [args for name, args in captured_calls if name == "get_node_claims"]
    assert len(nc_calls) == 2
    assert all(call_args.get("verbose") is True for call_args in nc_calls), f"Missing verbose=True: {nc_calls}"

    # Verify full-field verbose claims keep exact match grouping and untruncated verbatim quote in hook_render.
    returned_claim = res1[0]["claims"][0]
    assert res2["results"][0]["claims"][0]["evidence"][0]["match"] == "exact"
    assert hook_render.group_key(returned_claim) is not None
    rendered_ev = hook_render.evidence_ref(returned_claim["evidence"][0])
    assert "verbatim:" in rendered_ev and "…" not in rendered_ev


def test_librarian_witnesses_and_graph_citation_work_on_verbose_node_claims(tmp_path):
    """Verify reconcile witness extraction and graph_evidence citation validation succeed on verbose get_node_claims."""
    import hashlib
    import sqlite3
    from wary.librarian import graph_evidence, reconcile_pipeline

    node_uuid = "243269f3-1dca-5020-a95f-a49081c6f900"
    claim = _sample_verbose_claim(0, quote_len=80)
    ev = claim["evidence"][0]
    ep_uuid = ev["episode"]
    quote = ev["quote"]
    body = f"Lead-in context before {quote} and trailing context."
    msg_hash = hashlib.sha256(ev["native_id"].encode("utf-8")).hexdigest()
    body_sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
    grp = graph_evidence.GROUP
    episode = {
        "uuid": ep_uuid,
        "group_id": grp,
        "content": body,
        "metadata": {
            owner.prop("source_ref"): claim["source_ref"],
            owner.prop("source_kind"): "codex",
            owner.prop("actor_role"): "user",
            owner.prop("native_metadata"): json.dumps({"id": ev["native_id"], "role": "user"}),
            owner.prop("message_ids"): [msg_hash],
            owner.prop("body_sha256"): body_sha,
            owner.prop("source_capture_sha256"): "b" * 64,
        },
    }
    raw_node_result = {
        "group": grp,
        "results": [{
            "node_uuid": node_uuid,
            "available": True,
            "node": {"uuid": node_uuid, "name": "Wary", "labels": ["Entity", "Project"]},
            "claims": [claim],
        }],
    }
    fake_server = SimpleNamespace(
        config=SimpleNamespace(graphiti=SimpleNamespace(group_id=grp)),
        graphiti_service=SimpleNamespace(get_client=AsyncMock(return_value=SimpleNamespace(driver=object()))),
    )
    with patch("wary.recall.node_reads.get_node_claims", new=AsyncMock(return_value=raw_node_result)):
        verbose_reply = asyncio.run(serve.node_read(fake_server, "get_node_claims", [node_uuid], verbose=True))
        compact_reply = asyncio.run(serve.node_read(fake_server, "get_node_claims", [node_uuid], verbose=False))

    # 1. Confirm current=True is present in verbose (required by open_article_reference) and omitted in compact.
    assert verbose_reply["results"][0]["claims"][0].get("current") is True
    assert compact_reply["results"][0]["claims"][0].get("current") is None

    # 2. Confirm reconcile_pipeline._extract_journal_witnesses recovers the witness on verbose receipts.
    jdb = tmp_path / "journal.sqlite"
    with sqlite3.connect(jdb) as db:
        db.execute("CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, payload TEXT)")
        db.execute(
            "INSERT INTO events (kind, payload) VALUES (?, ?)",
            ("graph_read", json.dumps({"request": {"tool": "get_node_claims", "group": grp}, "result": verbose_reply})),
        )
        db.execute(
            "INSERT INTO events (kind, payload) VALUES (?, ?)",
            ("graph_read", json.dumps({"request": {"tool": "get_source_episodes", "group": grp}, "result": {"group": grp, "episodes": [episode]}})),
        )
        db.commit()
    with patch.object(reconcile_pipeline, "GROUP", grp):
        sources, witnesses = reconcile_pipeline._extract_journal_witnesses(jdb)
    assert len(sources) == 1 and ep_uuid in witnesses

    # 3. Confirm graph_evidence.make_graph_citation succeeds on verbose receipts and fails on compact receipts.
    events_verbose = [
        {"agent": "Archivist", "tool": "get_node_claims", "result": verbose_reply},
        {"agent": "Archivist", "tool": "get_source_episodes", "result": {"group": grp, "episodes": [episode]}},
    ]
    choice = {"record_uuid": claim["uuid"], "episode_uuid": ep_uuid, "anchor_index": 0}
    citation = graph_evidence.make_graph_citation(choice, events_verbose, node_uuid)
    assert citation["extraction_revision"] == "a" * 64
    assert citation["native_message_id"] == ev["native_id"]

    events_compact = [
        {"agent": "Archivist", "tool": "get_node_claims", "result": compact_reply},
        events_verbose[1],
    ]
    try:
        graph_evidence.make_graph_citation(choice, events_compact, node_uuid)
        raise AssertionError("Expected compact get_node_claims receipt to fail graph_evidence citation validation")
    except ValueError as exc:
        assert "graph_quote_requires_matching_native_record_anchor" in str(exc)
