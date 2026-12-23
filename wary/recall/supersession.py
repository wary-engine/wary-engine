"""Read-path supersession helpers for reviewed `replaces`, `refines`, and `suspends` links.

Pure deterministic helpers used across canonical search, exact-subject node reads,
hook candidate selection, and rerank passage shaping. No database or model I/O.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import re
from typing import Any

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner


INVERSE_SUPERSEDING = frozenset({'replaced_by', 'suspended_by'})
FORWARD_SUPERSEDING = frozenset({'replaces', 'refines'})
_DATE_ONLY_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_FRAC_OVER_6_RE = re.compile(r'(\.\d{6})\d+')


def parse_relations(raw: Any) -> list[dict]:
    """Safely parse a stored `wary_relations` JSON string or list of relation dicts."""
    if raw is None:
        return []
    parsed = raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            return []
    if not isinstance(parsed, (list, tuple)):
        return []
    return [dict(item) for item in parsed if isinstance(item, dict)]


def parse_instant(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp, YYYY-MM-DD date, datetime, or Neo4j temporal into UTC."""
    if value is None:
        return None
    if hasattr(value, 'to_native'):
        try:
            value = value.to_native()
        except Exception:
            value = value.iso_format() if hasattr(value, 'iso_format') else str(value)
    elif hasattr(value, 'iso_format') and not isinstance(value, (str, datetime)):
        value = value.iso_format()
    if isinstance(value, datetime):
        dt = value
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if _DATE_ONLY_RE.fullmatch(raw):
        try:
            return datetime.fromisoformat(f'{raw}T00:00:00+00:00').astimezone(timezone.utc)
        except ValueError:
            return None
    normalized = _FRAC_OVER_6_RE.sub(r'\1', raw.replace('Z', '+00:00'))
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_before_cutoff(before: Any) -> datetime | None:
    if before is None:
        return None
    if isinstance(before, str) and not before.strip():
        return None
    dt = parse_instant(before)
    if dt is None:
        raise ValueError(f'Invalid historical before cutoff: {before!r}')
    return dt


def relations_as_of(relations: Any, *, before: Any = None) -> list[dict]:
    """Return relation entries effective as of `before` (all entries when `before` is None).

    Matches `active_inverse_links` cutoff semantics: any link carrying a parseable `at` timestamp
    is retained only when `at < before`, preventing post-cutoff reversals or refinements from leaking
    into historical replays.
    """
    before_dt = _parse_before_cutoff(before)
    parsed = parse_relations(relations)
    if before_dt is None:
        return parsed
    active: list[dict] = []
    for link in parsed:
        raw_at = link.get('at')
        if raw_at is not None and str(raw_at).strip():
            at_dt = parse_instant(raw_at)
            if at_dt is not None and not (at_dt < before_dt):
                continue
        active.append(link)
    return active


def active_inverse_links(relations: Any, *, before: Any = None) -> list[dict]:
    """Return `replaced_by` / `suspended_by` links active as of `before` (or now when `before` is None).

    When `before` is provided, a link whose `at` timestamp is present is active only when
    `at < before`, preserving historical replay before the supersession took effect.
    """
    before_dt = _parse_before_cutoff(before)
    active: list[dict] = []
    for link in parse_relations(relations):
        if link.get('how') not in INVERSE_SUPERSEDING:
            continue
        if before_dt is not None:
            raw_at = link.get('at')
            if raw_at is not None and str(raw_at).strip():
                at_dt = parse_instant(raw_at)
                if at_dt is not None and not (at_dt < before_dt):
                    continue
        active.append(link)
    return active


def is_actively_superseded(relations: Any, *, before: Any = None, include_suspended: bool = True) -> bool:
    """Return True when `relations` carries an active `replaced_by` (or `suspended_by`) link at `before`."""
    links = active_inverse_links(relations, before=before)
    if include_suspended:
        return bool(links)
    return any(link.get('how') == 'replaced_by' for link in links)


def replacement_logicals(relations: Any, *, before: Any = None) -> list[str]:
    """Return ordered, deduplicated `logical` IDs from active `replaced_by` links."""
    seen: set[str] = set()
    out: list[str] = []
    for link in active_inverse_links(relations, before=before):
        if link.get('how') != 'replaced_by':
            continue
        logical = link.get('logical')
        if isinstance(logical, str):
            lid = logical.strip()
            if lid and lid not in seen:
                seen.add(lid)
                out.append(lid)
    return out


def rerank_suffix(relations: Any, *, max_items: int = 2, max_chars: int = 200) -> str:
    """Compact rerank-only suffix for edges carrying `replaces` / `refines` links.

    Returns an empty string whenever no forward `replaces`/`refines` statement is present,
    guaranteeing byte-identical rerank passages on unlinked records.
    """
    statements: list[str] = []
    seen: set[str] = set()
    for link in parse_relations(relations):
        if link.get('how') not in FORWARD_SUPERSEDING:
            continue
        raw_stmt = link.get('statement')
        if not isinstance(raw_stmt, str):
            continue
        stmt = ' '.join(raw_stmt.split())
        if not stmt:
            continue
        if len(stmt) > max_chars:
            stmt = stmt[:max_chars].rstrip() + '...'
        key = stmt.casefold()
        if key not in seen:
            seen.add(key)
            statements.append(stmt)
            if len(statements) >= max_items:
                break
    if not statements:
        return ''
    return ' | replaces: ' + '; '.join(statements)


def suspended_by_exclusion_cypher(alias: str = 'e') -> str:
    """Cypher predicate excluding compact and spaced JSON `suspended_by` relation markers."""
    return owner.schema_text(
        f"NOT (coalesce({alias}.wary_relations, '') CONTAINS '\"how\": \"suspended_by\"' "
        f"OR coalesce({alias}.wary_relations, '') CONTAINS '\"how\":\"suspended_by\"')"
    )
