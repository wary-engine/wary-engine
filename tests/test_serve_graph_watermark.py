"""Focused unit tests for graph_watermark in read-only MCP get_status()."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from wary.intake import owner
from wary.recall import serve


EXPECTED_QUERY = (
    "MATCH (n {group_id:$group}) RETURN count(n) AS n, max(n.created_at) AS latest_created_at"
)


class _Neo4jTemporal:
    """Minimal Neo4j temporal stub exposing .iso_format()."""

    def __init__(self, iso_value: str) -> None:
        self._iso_value = iso_value

    def iso_format(self) -> str:
        return self._iso_value


class _RecordRow(tuple):
    """Minimal neo4j.Record-like tuple subclass where ``in`` checks values, not keys."""

    def __new__(cls, mapping: dict):
        obj = super().__new__(cls, mapping.values())
        obj._keys = tuple(mapping.keys())
        obj._index = {key: idx for idx, key in enumerate(obj._keys)}
        return obj

    def keys(self):
        return self._keys

    def __getitem__(self, key):
        if isinstance(key, str):
            return super().__getitem__(self._index[key])
        return super().__getitem__(key)

    def get(self, key, default=None):
        idx = self._index.get(key)
        if idx is None:
            return default
        return super().__getitem__(idx)


def _register_get_status(monkeypatch, rows, *, group: str = "wary-dev-test"):
    registered = {}
    calls = []

    class FakeMCP:
        def tool(self, **kwargs):
            def deco(fn):
                registered[fn.__name__] = fn
                return fn

            return deco

    class FakeDriver:
        _database = "localdb"

        async def execute_query(self, query, *args, **kwargs):
            calls.append(dict(query=query, args=args, kwargs=kwargs))
            return (rows, None, None)

    class FakeSvc:
        config = SimpleNamespace(
            database=SimpleNamespace(
                provider="neo4j",
                providers=SimpleNamespace(
                    neo4j=SimpleNamespace(uri="bolt://127.0.0.1:7687", database="neo4j")
                ),
            )
        )
        resolved_neo4j_target = dict(uri="bolt://127.0.0.1:17687", database="localdb")

        async def get_client(self):
            return SimpleNamespace(driver=FakeDriver())

    server = SimpleNamespace(
        mcp=FakeMCP(),
        graphiti_service=FakeSvc(),
        group_id=group,
        config=None,
    )
    monkeypatch.setattr(serve, "_pinned_group", lambda srv: (group, None))
    serve.register_read_tools(server, tool_profile="core")
    return registered["get_status"], calls


def test_format_graph_watermark_variants():
    dt = datetime(2026, 12, 19, 13, 1, 18, tzinfo=timezone.utc)
    assert serve._format_graph_watermark(dt) == "2026-12-19T13:01:18+00:00"
    assert serve._format_graph_watermark(_Neo4jTemporal("2026-12-19T13:01:18.123456+00:00")) == (
        "2026-12-19T13:01:18.123456+00:00"
    )
    assert serve._format_graph_watermark("  2026-12-19T13:01:18Z  ") == "2026-12-19T13:01:18Z"
    assert serve._format_graph_watermark(None) is None
    assert serve._format_graph_watermark("") is None
    assert serve._format_graph_watermark("   \t\n  ") is None
    assert "group_nodes" in (serve._format_graph_watermark.__doc__ or "")


def test_get_status_formats_python_datetime_and_runs_single_read_query(monkeypatch):
    ts = datetime(2026, 12, 19, 13, 1, 18, tzinfo=timezone.utc)
    get_status, calls = _register_get_status(
        monkeypatch,
        [dict(n=42, latest_created_at=ts)],
    )

    status = asyncio.run(get_status())

    assert status == dict(
        status="ok",
        group="wary-dev-test",
        database="localdb",
        group_nodes=42,
        graph_watermark="2026-12-19T13:01:18+00:00",
        target_id=owner.neo4j_target_id(dict(uri="bolt://127.0.0.1:17687", database="localdb")),
        message="Wary Engine Read-Only MCP server is connected to neo4j",
    )
    assert len(calls) == 1
    assert calls[0]["query"] == EXPECTED_QUERY
    assert calls[0]["kwargs"] == dict(group="wary-dev-test", routing_="r")


def test_get_status_formats_neo4j_temporal_iso_format(monkeypatch):
    ts = _Neo4jTemporal("2026-12-19T13:05:00.500000+00:00")
    get_status, calls = _register_get_status(
        monkeypatch,
        [dict(n=15, latest_created_at=ts)],
    )

    status = asyncio.run(get_status())

    assert status["status"] == "ok"
    assert status["group_nodes"] == 15
    assert status["graph_watermark"] == "2026-12-19T13:05:00.500000+00:00"
    assert len(calls) == 1
    assert calls[0]["kwargs"]["routing_"] == "r"


def test_get_status_empty_group_none_and_blank_watermark(monkeypatch):
    get_status_empty, calls_empty = _register_get_status(
        monkeypatch,
        [dict(n=0, latest_created_at=None)],
    )
    status_empty = asyncio.run(get_status_empty())
    assert status_empty["status"] == "ok"
    assert status_empty["group_nodes"] == 0
    assert status_empty["graph_watermark"] is None
    assert len(calls_empty) == 1
    assert calls_empty[0]["kwargs"]["routing_"] == "r"

    get_status_blank, calls_blank = _register_get_status(
        monkeypatch,
        [dict(n=3, latest_created_at="   ")],
    )
    status_blank = asyncio.run(get_status_blank())
    assert status_blank["status"] == "ok"
    assert status_blank["group_nodes"] == 3
    assert status_blank["graph_watermark"] is None
    assert len(calls_blank) == 1
    assert calls_blank[0]["kwargs"]["routing_"] == "r"


def test_get_status_supports_tuple_record_row_and_legacy_dict_without_watermark(monkeypatch):
    record = _RecordRow(
        dict(n=19, latest_created_at=_Neo4jTemporal("2026-12-19T14:00:00+00:00"))
    )
    assert isinstance(record, tuple)
    assert "latest_created_at" not in record
    assert record.keys() == ("n", "latest_created_at")

    get_status_record, calls_record = _register_get_status(monkeypatch, [record])
    status_record = asyncio.run(get_status_record())
    assert status_record["status"] == "ok"
    assert status_record["group_nodes"] == 19
    assert status_record["graph_watermark"] == "2026-12-19T14:00:00+00:00"
    assert len(calls_record) == 1
    assert calls_record[0]["query"] == EXPECTED_QUERY
    assert calls_record[0]["kwargs"]["routing_"] == "r"

    get_status_legacy, calls_legacy = _register_get_status(monkeypatch, [{"n": 7}])
    status_legacy = asyncio.run(get_status_legacy())
    assert status_legacy["status"] == "ok"
    assert status_legacy["group_nodes"] == 7
    assert status_legacy["graph_watermark"] is None
    assert set(status_legacy) == {
        "status",
        "group",
        "database",
        "group_nodes",
        "graph_watermark",
        "target_id",
        "message",
    }
    assert len(calls_legacy) == 1
    assert calls_legacy[0]["kwargs"]["routing_"] == "r"
