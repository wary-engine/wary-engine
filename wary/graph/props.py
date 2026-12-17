"""Typed read-only wrappers for Wary Engine schema-prefixed graph properties and metadata.

Consolidates scattered raw-dict lookups (`props.get(...)` and duplicated `_meta` helpers)
behind small, cohesive value classes that resolve canonical `owner.prop(...)` and
`owner.contract(...)` keys directly.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
import json
from typing import Any

from wary.intake import owner


class SchemaProps:
    """Read-only wrapper over a raw Neo4j or MCP property/metadata mapping."""

    __slots__ = ('_raw',)

    def __init__(self, raw: Mapping[str, Any] | None = None):
        self._raw: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}

    @property
    def raw(self) -> Mapping[str, Any]:
        return self._raw

    def raw_key(self, suffix: str) -> str | None:
        """Return the canonical schema-prefixed key name if present in raw."""
        active = owner.prop(suffix)
        return active if active in self._raw else None

    def get(self, suffix: str, default: Any = None) -> Any:
        """Read a schema-prefixed property by its unprefixed suffix."""
        key = self.raw_key(suffix)
        if key is not None:
            return self._raw[key]
        return default

    def plain(self, key: str, default: Any = None) -> Any:
        """Read an unprefixed graph property (`name`, `fact`, `uuid`, `valid_at`, etc.)."""
        return self._raw.get(key, default)

    def __bool__(self) -> bool:
        return bool(self._raw)


class EpisodeMeta(SchemaProps):
    """Typed read-only view over an episode's metadata or property dictionary."""

    __slots__ = ()

    @classmethod
    def from_episode(cls, episode: Mapping[str, Any] | None) -> 'EpisodeMeta':
        if not isinstance(episode, Mapping):
            return cls({})
        meta = episode.get('metadata')
        if isinstance(meta, Mapping):
            return cls(meta)
        props = episode.get('props')
        if isinstance(props, Mapping):
            return cls(props)
        return cls(episode)

    @property
    def native_metadata(self) -> dict[str, Any]:
        value = self.get('native_metadata')
        if isinstance(value, str):
            value = json.loads(value) if value.strip() else {}
        return value if isinstance(value, dict) else {}

    @property
    def native_id(self) -> str | None:
        direct = self.get('native_id')
        if direct is not None:
            return direct
        val = self.native_metadata.get('id')
        return val if isinstance(val, str) else None

    @property
    def actor(self) -> str | None:
        return self.get('actor')

    @property
    def actor_role(self) -> str | None:
        return self.get('actor_role')

    @property
    def conversation_title(self) -> str | None:
        return self.get('conversation_title')

    @property
    def conversation_id(self) -> str | None:
        return self.get('conversation_id')

    @property
    def source_kind(self) -> str | None:
        return self.get('source_kind')

    @property
    def source_ref(self) -> str | None:
        return self.get('source_ref')

    @property
    def body_sha256(self) -> str | None:
        return self.get('body_sha256')

    @property
    def source_capture_sha256(self) -> str | None:
        return self.get('source_capture_sha256')

    @property
    def screen_status(self) -> str | None:
        return self.get('screen_status')

    def compact(
        self,
        suffixes: Iterable[str] = ('conversation_title', 'actor', 'actor_role', 'source_kind'),
    ) -> dict[str, Any]:
        """Return a small display/receipt metadata subset preserving stored key names."""
        out: dict[str, Any] = {}
        for suffix in suffixes:
            key = self.raw_key(suffix)
            if key is not None:
                out[key] = self._raw[key]
        return out


class NodeProps(SchemaProps):
    """Typed read-only view over an Entity node's property dictionary."""

    __slots__ = ()

    @classmethod
    def from_node(cls, node: Mapping[str, Any] | None) -> 'NodeProps':
        if not isinstance(node, Mapping):
            return cls({})
        for field in ('props', 'properties'):
            nested = node.get(field)
            if isinstance(nested, Mapping):
                return cls(nested)
        return cls(node)

    @property
    def name(self) -> str | None:
        return self.plain('name')

    @property
    def aliases(self) -> list[str]:
        raw = self.get('aliases')
        if raw is None:
            raw = self.plain('aliases')
        return list(raw) if isinstance(raw, (list, tuple)) else []

    @property
    def scope(self) -> str | None:
        return self.get('scope')

    @property
    def url(self) -> str | None:
        val = self.get('url')
        return val if isinstance(val, str) and val else None

    @property
    def contract(self) -> str | None:
        return self.get('contract')


class EdgeProps(SchemaProps):
    """Typed read-only view over a graph relationship's property dictionary."""

    __slots__ = ()

    @classmethod
    def from_edge(cls, edge: Mapping[str, Any] | None) -> 'EdgeProps':
        if not isinstance(edge, Mapping):
            return cls({})
        for field in ('props', 'properties'):
            nested = edge.get(field)
            if isinstance(nested, Mapping):
                return cls(nested)
        return cls(edge)

    @property
    def uuid(self) -> str | None:
        return self.plain('uuid')

    @property
    def name(self) -> str | None:
        return self.plain('name')

    @property
    def fact(self) -> str | None:
        return self.plain('fact')

    @property
    def detail(self) -> str | None:
        return self.get('detail')

    @property
    def contract(self) -> str | None:
        return self.get('contract')

    @property
    def committed(self) -> bool | None:
        return self.get('committed')

    @property
    def current(self) -> bool | None:
        return self.get('current')

    @property
    def group_id(self) -> str | None:
        return self.plain('group_id')

    @property
    def source_ref(self) -> str | None:
        return self.get('source_ref') or self.get('world_source')

    @property
    def episodes(self) -> list[str]:
        raw = self.plain('episodes')
        return list(raw) if isinstance(raw, (list, tuple)) else []

    @property
    def evidence(self) -> list[dict[str, Any]]:
        raw = self.get('evidence')
        if raw is None or raw == '':
            return []
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(parsed, list):
            raise ValueError('invalid_edge_evidence')
        return parsed

    def is_served_record(
        self,
        served_contracts: Iterable[str],
        *,
        group: str | None = None,
        edge_type: str | None = None,
    ) -> bool:
        """Check committed served-record eligibility against canonical active contracts."""
        if edge_type is not None and edge_type != 'RELATES_TO':
            return False
        if self.committed is not True:
            return False
        if group is not None and self.group_id != group:
            return False
        contract = self.contract
        if not isinstance(contract, str) or not contract:
            return False
        return contract in served_contracts
