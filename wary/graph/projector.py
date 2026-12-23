"""Load the approved sources into Graphiti.

Sources: admitted ChatGPT exports and Codex sessions (plus configured selections).
Subagent threads are not the owner's conversations and are skipped. Fixture raw material
is held out via WARY_HELD_OUT_FILE. Every session goes through wary/intake/scrub.py: a clean
session loads as transcript episodes, a client session loads as the one note
Scrub approved, and a session Scrub could not finish is attempted again next run.

data/state/loaded.jsonl is the record: one line per source that is finished (loaded,
held out, or empty). Anything not finished is work for the next run.

Episodes follow the native messages: one message per episode (or multiple parts for
an oversized message), stamped with that message's native time where available, and
extracted under memory_model's policy. data/state/invalidations.jsonl lists facts Graphiti
invalidated while processing an episode: an association with that episode, not a
record of which new fact superseded them.

    python -m wary.graph.projector --native --dry-run     # walk, clean, screen; no model or graph calls
    python -m wary.graph.projector --native --allow-load --ref SOURCE_REF --limit 1  # reviewed batch (Graphiti's own extraction; the pipeline uses --records)
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import importlib
import json
import os
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import scrub
from wary.extract import memory_model
from wary.intake import owner, personal_sources
from wary.extract import runtime_profile
from wary.extract import gpu

REPO = owner.ROOT

RECORD = owner.ROOT / "data/state/loaded.jsonl"
INVALIDATIONS = owner.ROOT / "data/state/invalidations.jsonl"
GROUP = owner.default_group()  # active graph group
EPISODE_CHARS = 8000
PROJECTION = 5  # all final dialogue + deterministic provenance; deliberate reconciliation
CONTEXT_EPISODES = 2  # earlier episodes of the same conversation given as extraction context


def _load_held_out() -> tuple[frozenset[int], tuple[str, ...]]:
    """Load optional external holdouts JSON (`{"export_chats": [...], "quotes": [...]}`) from WARY_HELD_OUT_FILE."""
    raw_path = owner.env("HELD_OUT_FILE") or ""
    if not raw_path:
        return frozenset(), ()
    path = Path(raw_path)
    if not path.is_file():
        raise FileNotFoundError(f"HELD_OUT_FILE not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    chats = frozenset(int(x) for x in (data.get("export_chats") or ()))
    quotes = tuple(str(x) for x in (data.get("quotes") or ()) if str(x))
    return chats, quotes


# Optional external holdouts JSON path supplied via WARY_HELD_OUT_FILE.
HELD_OUT_EXPORT_CHATS, HELD_OUT_QUOTES = _load_held_out()


def _active_holdouts() -> tuple[frozenset[int], tuple[str, ...]]:
    if owner.env("HELD_OUT_FILE"):
        return _load_held_out()
    return frozenset(HELD_OUT_EXPORT_CHATS), tuple(HELD_OUT_QUOTES)


# --- Codex sessions ----------------------------------------------------------

REQUEST_MARKER = re.compile(r"^## My request(?: for Codex)?:\s*$", re.M)


def _text(content) -> str:
    return "".join(c.get("text", "") for c in content
                   if isinstance(c, dict) and c.get("type") in ("text", "Text", "input_text", "output_text"))


def owner_said(text: str) -> str:
    """Strip the wrapper the Codex app puts around a message: browser context, file lists."""
    stripped = text.strip()
    wrappers = ("# Files mentioned by the user:", "# Response annotations:",
                "# AGENTS.md instructions for ", "<environment_context>",
                "<permissions instructions>", "<app-context>", "<INSTRUCTIONS>",
                '<in-app-browser-context source="ambient-ui-state">')
    if not stripped.startswith(wrappers):
        return stripped
    parts = REQUEST_MARKER.split(text)
    request = parts[-1].strip() if len(parts) > 1 else ""
    annotations = re.search(r"<response-annotations>(.*?)</response-annotations>", text, re.S)
    if annotations:
        # Preserve the user comments and selected context with their original attribution.
        return annotations.group(0) + ("\n\n" + request if request else "")
    return request



def codex_meta(raw: str) -> dict:
    first = json.loads(raw.split("\n", 1)[0])
    return first["payload"] if first.get("type") == "session_meta" else {}


def _time(value) -> datetime | None:
    """Native event time: epoch milliseconds or an ISO string. None when absent."""
    if type(value) in (int, float):
        return datetime.fromtimestamp(value / 1000, timezone.utc)
    if isinstance(value, str) and value:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError('native_timestamp_timezone_missing')
        return parsed
    if value is not None and value != '':
        raise ValueError('native_timestamp_type_invalid')
    return None


# What Codex says to the owner: its final answers and its mid-turn commentary.
SAID = ("final_answer", "commentary")


def codex_messages(raw: str) -> list[dict]:
    """Native messages with their log identity and event time. No tool traffic or reasoning. Codex's mid-turn
    commentary is kept beside its final answers, marked by phase: the user often answers it, and a short "yes"
    loses its referent without it, as Claude Code's mid-turn text is kept."""
    records = [json.loads(line) for line in raw.split("\n") if line.strip()]
    # New desktop logs and older CLI logs can carry the same message twice.
    # Select a single canonical representation for the session.
    completed = [r["payload"] for r in records
                 if r.get("type") == "event_msg"
                 and r.get("payload", {}).get("type") == "item_completed"]
    desktop = any(p.get("item", {}).get("type") == "UserMessage" for p in completed)
    messages = []
    if desktop:
        for p in completed:
            item = p.get("item", {})
            if item.get("type") == "UserMessage" or (
                    item.get("type") == "AgentMessage" and item.get("phase") in SAID):
                messages.append(dict(role="user" if item["type"] == "UserMessage" else "assistant",
                                     text=_text(item.get("content", [])), id=item.get("id"),
                                     at=_time(p.get("completed_at_ms")),
                                     **({"native_phase": item["phase"]} if item.get("phase") else {})))
    else:
        for r in records:
            item = r.get("payload", {})
            if r.get("type") == "response_item" and item.get("type") == "message":
                role = item.get("role")
                if role == "user" or (role == "assistant" and item.get("phase") in (None, "final", *SAID) and item.get("channel") != "analysis"):
                    messages.append(dict(role=role, text=_text(item.get("content", [])),
                                         id=item.get("id"), at=_time(r.get("timestamp")),
                                         **({"native_phase": item["phase"]} if item.get("phase") else {})))
    return messages


def dialogue(messages: list[dict], assistant: str) -> list[dict]:
    """All user messages and what the assistant said to the user, without implying user endorsement."""
    blocks = []
    for m in messages:
        if m["role"] == "user":
            said = owner_said(m["text"])
            if said:
                blocks.append(dict(m, speaker=owner.owner_name(), text=said))
        elif m["role"] == "assistant":
            text = m["text"].strip()
            if text:
                blocks.append(dict(m, speaker=assistant, text=text))
    return blocks


def render(blocks: list[dict]) -> str:
    return "\n\n".join(f"{b['speaker']}: {b['text']}" for b in blocks)


def codex_dialogue(raw: str) -> list[dict]:
    return dialogue(codex_messages(raw), "Codex")


def clean_codex(raw: str) -> str:
    return render(codex_dialogue(raw))



# --- ChatGPT export ----------------------------------------------------------

def export_dialogue(raw: str) -> list[dict]:
    chat = json.loads(raw)
    owner_label = owner.owner_name()
    return [dict(role=m['role'], speaker=owner_label if m["role"] == "user" else "ChatGPT", text=m["text"].strip(),
                 id=None, export_position=m.get('index', i), at=None)
            for i, m in enumerate(chat["messages"])
            if m.get('role') in ('user', 'assistant') and m.get("text", "").strip()]


def clean_export(raw: str) -> str:
    return render(export_dialogue(raw))


def source_failure(ref, kind, category):
    """A failed member is retriable evidence, never a finished/admitted source."""
    return dict(ref=ref, kind=kind, source_error=category)


LIVE_BACKFILL_ROOTS: tuple[Path, ...] = ()


def _live_backfill_roots() -> tuple[Path, ...]:
    raw = (owner.env("LIVE_BACKFILL_ROOTS") or "").strip()
    if raw:
        sep = re.escape(os.pathsep)
        roots = []
        for part in re.split(rf"[,;\n]+|{sep}", raw):
            part = part.strip()
            if part:
                p = Path(part)
                roots.append(p if p.is_absolute() else (REPO / p))
        return tuple(roots)
    if LIVE_BACKFILL_ROOTS:
        return LIVE_BACKFILL_ROOTS
    try:
        private = owner.load_optional_extension("private_source_selections")
    except ImportError:
        return ()
    return tuple(getattr(private, "LIVE_BACKFILL_ROOTS", ()))


def live_source_path(native_path: str | Path) -> Path:
    """Canonical source provenance, with relative paths anchored in the repository."""
    if not isinstance(native_path, (str, Path)) or not str(native_path).strip() or "\0" in str(native_path):
        raise ValueError("live source requires a native path")
    path = Path(native_path)
    if os.name == "nt":
        text = str(path)
        if text.startswith("\\\\?\\"):
            if text[4:8].lower() == "unc\\":
                path = Path("\\\\" + text[8:])
            elif re.match(r"^[A-Za-z]:\\", text[4:]):
                path = Path(text[4:])
            else:
                raise ValueError("unsupported Windows native path namespace")
        elif text.startswith("\\\\.\\"):
            raise ValueError("unsupported Windows native path namespace")
    if path.anchor and not path.is_absolute():
        raise ValueError("ambiguous native path")
    return Path(os.path.normcase(str((REPO / path).resolve())))


def live_source_is_backfill(path: str | Path) -> bool:
    canonical = live_source_path(path)
    return any(canonical.is_relative_to(live_source_path(root)) for root in _live_backfill_roots())


def _live_item_path(item: dict) -> Path:
    admission = item.get("source_admission")
    return live_source_path(admission.get("native_path") if isinstance(admission, dict) else None)


def live_source_pin(item: dict) -> dict:
    """Identify the selected file and its exact projected source contents."""
    return dict(path=str(_live_item_path(item)), hash=digest(item["raw"] + "\n" + item["context"]))


def personal_source_pin(item):
    from wary.extract import prepare
    admission = item['source_admission']
    return dict(ref=item['ref'], source_sha256=admission['source_sha256'],
                native_session_id=admission['native_session_id'],
                dialogue_sha256=prepare.dialogue_sha256(item['dialogue'](item['raw'])))


def _pinned_live_sources(items, refs, encoded_pin):
    try:
        pin = json.loads(encoded_pin)
    except ValueError:
        raise ValueError("invalid live source pin") from None
    if not isinstance(pin, dict) or set(pin) != {"ref", "path", "hash"} or not all(
            isinstance(value, str) and value for value in pin.values()):
        raise ValueError("invalid live source pin")
    ref = pin["ref"]
    if refs is not None and refs != {ref}:
        raise ValueError("pinned live source lookup requested a different ref")
    backfill = live_source_is_backfill(pin["path"])
    selected = None
    for item in items:
        if item["ref"] == ref:
            if selected is not None:
                raise ValueError(f"pinned live source {ref}: duplicate ref")
            if "source_error" in item:
                raise ValueError(f"pinned live source {ref}: selection failed after enumeration")
            try:
                actual = live_source_pin(item)
            except (OSError, RuntimeError, TypeError, ValueError, KeyError):
                raise ValueError(f"pinned live source {ref}: provenance unavailable") from None
            if (actual["path"], actual["hash"]) != (pin["path"], pin["hash"]):
                raise ValueError(f"pinned live source {ref}: native path or contents changed after enumeration")
            selected = item
        elif refs is None:
            # Indirect lookups, such as one's own linked chats, use the same cohort.
            if "source_error" in item:
                yield item
                continue
            try:
                same_cohort = live_source_is_backfill(_live_item_path(item)) == backfill
            except (OSError, RuntimeError, ValueError):
                continue
            if same_cohort:
                yield item
    if selected is None:
        raise ValueError(f"pinned live source {ref}: missing after enumeration")
    yield selected


def sources(refs=None):
    """Enumerate admitted sources and verify the selected live source when pinned."""
    refs = None if refs is None else set(refs)
    pin = owner.env("LIVE_SOURCE_PIN")
    if pin is not None and owner.env("LOCAL_SOURCES") != "live":
        raise ValueError("pinned live source requires the live selection")
    items = _source_items(refs)
    personal = owner.env('PERSONAL_SOURCE_PIN')
    if personal is not None:
        expected = json.loads(personal)
        if owner.env('LOCAL_SOURCES') != 'personal' or (refs and refs != {expected['ref']}):
            raise ValueError('Pinned personal lookup requires its selected conversation')
        for item in items:
            if item['ref'] == expected['ref']:
                if item.get('source_error') or personal_source_pin(item) != expected:
                    raise ValueError('Personal source changed after enumeration; start a new run directory')
                yield item
                return
        raise ValueError('Pinned personal source missing after enumeration')
    elif pin is None:
        yield from items
    else:
        yield from _pinned_live_sources(items, refs, pin)


def _source_items(refs):
    """Enumerate exact byte-pinned admissions in either runtime profile."""
    selection = owner.env('LOCAL_SOURCES', 'personal')
    if selection == 'personal':
        from wary.intake import personal_sources
        yield from personal_sources.sources(refs)
        return
    # Optional source-selection extensions may supply additional inventory scopes.
    try:
        private = owner.load_optional_extension('private_source_selections')
    except ImportError:
        raise ValueError(f'unknown source selection {selection!r}; this installation supports personal admissions') from None
    yield from private.sources(selection, refs)


def source(ref):
    """The one source with this exact ref, or None; the failure item if its member failed."""
    return next(sources([ref]), None)


def source_review_pending(item):
    return (item.get('source_admission_required') or item.get('holdout_review_required')
            or type(item.get('held_out')) is not bool
            or item.get('provider_contract_verified') is False)


# --- record ------------------------------------------------------------------

FINISHED = ("loaded", "held_out", "empty")


def finished() -> dict[str, dict]:
    done = {}
    if RECORD.exists():
        for line in RECORD.read_text(encoding="utf-8").split('\n'):
            if not line.strip():
                continue
            r = json.loads(line)
            if r["status"] in (*FINISHED, "planned"):
                done[r["ref"]] = r
    return done


def record(**entry) -> None:
    RECORD.parent.mkdir(parents=True, exist_ok=True)
    with RECORD.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                            **entry}) + "\n")


# --- Graphiti ----------------------------------------------------------------

def episode_parts(blocks: list[dict], offset: int = 0, size: int = EPISODE_CHARS) -> list[dict]:
    """One message per episode, preserving its time. Context is passed separately.

    Oversized messages split at paragraphs, repeating the speaker and message time.
    Positions refer to the unchanged rendered dialogue, so appends remain resumable.
    A single paragraph may exceed the target size rather than losing its text.
    """
    parts, pos = [], 0
    for block in blocks:
        line = f"{block['speaker']}: {block['text']}"
        start = pos
        pos += len(line) + 2
        if start < offset:
            continue
        pieces = []
        current, at = None, start
        for paragraph in line.split("\n\n"):
            if current and len(current[1]) + 2 + len(paragraph) > size:
                pieces.append(current)
                current = None
            if current is None:
                current = [at, paragraph if at == start else
                           f"{block['speaker']} (continued): {paragraph}"]
            else:
                current[1] += "\n\n" + paragraph
            at += len(paragraph) + 2
        if current:
            pieces.append(current)
        for position, body in pieces:
            parts.append(dict(position=position, body=body, at=block.get("at"),
                              speaker=block['speaker'], role=block.get('role'),
                              time_basis=block.get('time_basis'),
                              messages=[block.get("id")],
                              native_metadata={key: block[key] for key in (
                                  'id', 'parent_message_id', 'parent_node_id', 'native_node_id',
                                  'native_created_at', 'native_updated_at', 'native_sender',
                                  'attachment_refs', 'native_model', 'generated_refs', 'native_phase') if key in block}
                              if isinstance(block.get('id'), str) and block['id'].strip() else {}))
    return parts


async def graphiti(*, read_only: bool = False, require_reranker: bool = True):
    """The MCP server's own Graphiti: same config, models and embedder it searches with."""
    if not owner.env("CONFIG") and not os.environ.get("CONFIG_PATH"):
        default_cfg = owner.config_path()
        if default_cfg is not None:
            os.environ["CONFIG_PATH"] = str(default_cfg)
    service = runtime_profile.GraphitiService(runtime_profile.GraphitiConfig(), runtime_profile.SEMAPHORE_LIMIT)
    if runtime_profile.local():
        if read_only:
            await runtime_profile.initialize_local(service, read_only=True, require_reranker=require_reranker)
        else:
            await runtime_profile.initialize_local(service, require_reranker=require_reranker)
    else:
        runtime_profile.assert_api_target_compatible(service)
        if read_only:
            await service.initialize(read_only=True)
        else:
            await service.initialize()
    memory_model.apply(service)
    from wary.extract import extraction_prompts
    extraction_prompts.install()
    return service


class _ServiceReadOnlyDriver:
    """Adapter exposing execute_query/close over a read-only Graphiti service for API profiles."""

    def __init__(self, service):
        self._service = service

    async def execute_query(self, query, **params):
        return await self._service.client.driver.execute_query(query, **params)

    async def close(self):
        await self._service.client.close()


async def readonly_driver():
    """Verified read-only Neo4j driver for pure Cypher queries (skips LLM/embedder init on local profile)."""
    if not owner.env("CONFIG") and not os.environ.get("CONFIG_PATH"):
        default_cfg = owner.config_path()
        if default_cfg is not None:
            os.environ["CONFIG_PATH"] = str(default_cfg)
    if runtime_profile.local():
        return await runtime_profile.open_local_readonly_driver()
    service = await graphiti(read_only=True, require_reranker=False)
    return _ServiceReadOnlyDriver(service)


def acts_to_keep_valid(result) -> list:
    """Act facts Graphiti marked invalid or expired while processing this episode.

    Acts are events in time ("Codex proposed X" stays true after the owner rejects X), and
    supersession is kept explicit rather than a side effect of recency. Only world-state
    types and free predicates may age out; Graphiti's verdict on an act is kept as evidence.
    """
    return [e for e in getattr(result, "edges", None) or []
            if getattr(e, "name", None) in memory_model.NEVER_INVALIDATED
            and (getattr(e, "invalid_at", None) or getattr(e, "expired_at", None))]


async def keep_acts_valid(service, result) -> list:
    """Clear Graphiti's recency invalidation on act facts; a targeted update, no re-save."""
    edges = acts_to_keep_valid(result)
    for edge in edges:
        await service.client.driver.execute_query(
            "MATCH ()-[r:RELATES_TO {uuid: $uuid}]->() SET r.invalid_at = null, r.expired_at = null",
            uuid=edge.uuid)
    return [edge.uuid for edge in edges]


def note_invalidations(result, kept_valid=()) -> None:
    """Facts invalidated while this episode was processed. Graphiti returns them alongside
    the episode's own facts without saying which new fact contradicted which, so this
    records the association with the episode only. Act facts whose invalidation was
    reverted are recorded too, marked kept_valid, as evidence of Graphiti's verdict."""
    episode = result.episode.uuid
    kept = set(kept_valid)
    rows = [dict(relation="invalidated_while_processing_episode", episode=episode, edge=e.uuid,
                 invalid_at=e.invalid_at.isoformat() if e.invalid_at else None,
                 **({"kept_valid": True, "fact_type": e.name} if e.uuid in kept else {}))
            for e in getattr(result, "edges", None) or []
            if (getattr(e, "expired_at", None) or e.uuid in kept) and (episode not in (e.episodes or []) or e.uuid in kept)]
    if rows:
        INVALIDATIONS.parent.mkdir(parents=True, exist_ok=True)
        with INVALIDATIONS.open("a", encoding="utf-8") as f:
            for row in rows:
                f.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                    **row}) + "\n")


async def add(service, name, part, source, saga, previous) -> str:
    result = await service.client.add_episode(
        name=name, episode_body=part["body"], source_description=part["description"],
        source=source, group_id=GROUP, reference_time=part["at"],
        entity_types=service.entity_types, edge_types=service.edge_types,
        edge_type_map=service.edge_type_map,
        custom_extraction_instructions=memory_model.EXTRACTION_POLICY,
        # Context is the same conversation's preceding episodes, never Graphiti's
        # default of whatever was recently loaded from other sessions.
        previous_episode_uuids=previous, saga=saga,
        saga_previous_episode_uuid=previous[-1] if previous else None)
    kept_valid = await keep_acts_valid(service, result)
    note_invalidations(result, kept_valid)
    await persist_episode_metadata(service, result.episode.uuid, part['body'], part['metadata'])
    return result.episode.uuid


# --- restart-safe, content-checked publication -------------------------------

class ReconciliationRequired(Exception):
    """Existing records need a deliberate reconciliation; never overwrite them."""


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def episode_metadata(item, part, clean):
    """Source-derived facets, not model classifications. Flagged notes get no raw hints."""
    if clean and part.get('role') not in ('user', 'assistant'):
        raise ReconciliationRequired('native_actor_role_missing')
    actor = part.get('speaker', 'Scrub model') if clean else 'Scrub model'
    metadata = owner.schema_dict(wary_actor=actor,
                wary_actor_role=part['role'] if clean else 'derived_note',
                wary_event_type='message' if clean else 'sanitized_note',
                wary_conversation_id=owner.schema_text('wary-conversation:') + digest(item['ref'])[:16],
                wary_source_ref=digest(item['ref']), wary_source_kind=item['kind'],
                wary_message_ids=[digest(str(value)) for value in part['messages'] if value is not None],
                wary_time_basis=part['time_basis'], wary_policy=memory_model.POLICY_VERSION,
                wary_projection=PROJECTION, wary_body_sha256=digest(part['body']),
                wary_title=part['body'].splitlines()[0][:140], wary_title_basis='retained_text_excerpt',
                wary_conversation_title=item.get('title', '') if clean else '',
                wary_project_hint=item.get('project_hint', '') if clean else '',
                wary_screen_status='screen_passed' if clean else 'sanitized_note')
    if part.get('scrubbed'):
        metadata[owner.prop('scrubbed')] = True
    if part.get('covered_block_fingerprints'):
        metadata[owner.prop('covered_blocks')] = list(part['covered_block_fingerprints'])
    if clean and part.get('native_metadata'):
        # Neo4j properties cannot contain maps. Preserve native values verbatim
        # in JSON, separately from the normalized time used by Graphiti.
        metadata[owner.prop('native_metadata')] = json.dumps(part['native_metadata'], sort_keys=True,
                                                   separators=(',', ':'), ensure_ascii=False,
                                                   default=encode_native_number)
    if clean and item.get('native_conversation_id'):
        native = dict(part.get('native_metadata') or {})
        native['native_conversation_id'] = item['native_conversation_id']
        if item.get('native_conversation'):
            # url, project, custom GPT, account: fields that hold for every message of the chat. The export's changing
            # fields (records.MUTABLE_CONVERSATION_FIELDS: updated_at) are kept per projection in the projection
            # ledger instead, so a grown re-export does not change what an earlier message's episode stores.
            from wary.graph import records
            native['native_conversation'] = records.stable_conversation(item['native_conversation'])
        metadata[owner.prop('native_metadata')] = json.dumps(native, sort_keys=True,
                                                   separators=(',', ':'), ensure_ascii=False,
                                                   default=encode_native_number)
    if item.get('observed_capture_sha256'):
        metadata[owner.prop('source_capture_sha256')] = item['observed_capture_sha256']
    if item.get('accepted_coverage_gaps'):
        coverage = dict(complete=False, missing_attachment_count=len(item['accepted_coverage_gaps']))
        if clean:
            coverage['accepted_gaps'] = item['accepted_coverage_gaps']
        metadata[owner.prop('source_coverage')] = json.dumps(coverage, sort_keys=True, separators=(',', ':'))
    return metadata


def encode_native_number(value):
    """Keep exact numeric telemetry without a lossy Decimal-to-float round trip."""
    from decimal import Decimal
    if isinstance(value, Decimal) and value.is_finite():
        return {'native_json_number': str(value)}
    raise TypeError('unsupported_native_metadata_value')


async def persist_episode_metadata(service, uuid, body, metadata):
    """Native add_episode lacks metadata. Complete the owned projection after its write.

    A planned checkpoint permits exact recovery of this second step after interruption.
    Never overwrite different existing metadata or touch another group's node.
    """
    rows, _, _ = await service.client.driver.execute_query(
        'MATCH (e:Episodic {group_id: $group, uuid: $uuid}) '
        'WHERE e.content = $body AND all(k IN keys($metadata) WHERE e[k] IS NULL OR e[k] = $metadata[k]) '
        'SET e += $metadata RETURN e.uuid AS uuid',
        group=GROUP, uuid=uuid, body=body, metadata=metadata)
    if len(rows) != 1:
        raise ReconciliationRequired('episode_metadata_write_conflict')


async def episode_rows(service, refs):
    names = [owner.EP_PREFIX + digest(ref) + ":" for ref in refs]
    rows, _, _ = await service.client.driver.execute_query(
        "MATCH (e:Episodic {group_id: $group}) "
        "WHERE any(ref IN $refs WHERE e.name STARTS WITH ref + '#' "
        "OR e.name = ref + ' (client work, note)') "
        "OR any(prefix IN $prefixes WHERE e.name STARTS WITH prefix) "
        "RETURN e.uuid AS uuid, e.name AS name, e.content AS content, "
        "e.valid_at AS valid_at, e.source_description AS source_description, "
        "e.source AS source, properties(e) AS properties",
        group=GROUP, refs=refs, prefixes=names)
    return [dict(row) for row in rows]


def stored_metadata_matches(row, entry, *, core_only=False):
    """Check persisted evidence metadata, including Neo4j's native datetime values."""
    at = row.get("valid_at")
    if hasattr(at, "to_native"):
        at = at.to_native()
    if isinstance(at, str):
        at = _time(at)
    core = (at is not None and at == _time(entry["at"])
            and row.get("source_description") == entry["description"]
            and row.get('source') == entry.get('source'))
    return core and (core_only or all(row.get('properties', {}).get(k) == v
                                     for k, v in entry.get('metadata', {}).items()))


def finish_parts(item, parts, description, clean):
    """Time basis, source description and wary_* metadata for each episode part."""
    for part in parts:
        basis = (part.get('time_basis') or "message time") if part["at"] else item["untimed"]
        part['time_basis'] = basis
        part["at"] = part["at"] or item["when"]
        part["description"] = f"{description}. Time basis: {basis}. Policy {memory_model.POLICY_VERSION}."
        if item.get('accepted_coverage_gaps'):
            part['description'] += ' Source capture has declared missing attachment contents; their contents are unknown.'
        part['metadata'] = episode_metadata(item, part, clean)


def prepare_expected_pairs(
    item: dict,
    artifact: dict,
    blocks: list[dict],
    *,
    identity_context: str = "legacy",
    identity_model: str | None = None,
    source_manifest=None,
    registry: list[dict] | None = None,
    settings: dict | None = None,
    accepted_sha256: str | None = None,
) -> dict | None:
    """Validate source/manifest/artifact pins outside records.plan and build immutable expected_pairs."""
    from wary.extract import prepare as _prepare
    from wary.graph import identity, judge_identity, records, resolve_pending

    mode = judge_identity.validate_context_mode(identity_context)
    if mode == judge_identity.LEGACY_CONTEXT:
        return None
    ref = item["ref"]
    try:
        pin = records.verify_source_pin(item, artifact, blocks)
        if source_manifest is not None:
            manifests = resolve_pending.load_source_manifests(source_manifest)
            if manifests and ref not in manifests:
                raise records.ProjectionRefused(f"{ref}: missing from supplied --source-manifest descriptor")
            resolve_pending.verify_owning_manifest(ref, artifact, pin, manifests.get(ref))
        reg = identity.rows(ref) if registry is None else registry
        revision = records.digest(json.dumps(artifact, sort_keys=True))
        done = next((row for row in identity.assignments(reg) if row["revision"] == revision), None)
        if done is not None:
            return {}
        if accepted_sha256 is None:
            art_path = getattr(artifact, "path", None)
            if art_path is None or not Path(art_path).is_file():
                raise records.ProjectionRefused(
                    "complete-conversation projection requires loaded accepted artifact file bytes"
                )
            accepted_sha256 = hashlib.sha256(Path(art_path).read_bytes()).hexdigest()
        full_messages = _prepare.parse(item)
        if not full_messages or [m["n"] for m in full_messages] != list(range(1, len(full_messages) + 1)):
            raise records.ProjectionRefused(f"{ref}: complete-conversation parse failed ordinal verification")
        full_dialogue_sha = _prepare.dialogue_sha256(full_messages)
        if pin.get("dialogue_sha256") and full_dialogue_sha != pin["dialogue_sha256"]:
            raise records.ProjectionRefused(f"{ref}: complete-conversation dialogue digest differs from source_pin")
        native_session_id = (
            (item.get("source_admission") or {}).get("native_session_id")
            or item.get("native_conversation_id")
            or pin.get("native_session_id")
            or ref
        )
        source_context = judge_identity.build_source_context(
            ref,
            native_session_id=native_session_id,
            source_sha256=item["source_sha256"],
            dialogue_sha256=full_dialogue_sha,
            messages=full_messages,
        )
        model = identity_model or resolve_pending.selected_model()
        frozen = settings if settings is not None else judge_identity.freeze_request_settings(model)
        messages_by_n = {n: dict(b, n=n) for n, b in enumerate(blocks, 1)}
        new_facts = identity.facts(artifact, messages_by_n)
        return resolve_pending.build_expected_pairs(
            ref,
            new_facts,
            reg,
            accepted_sha256=accepted_sha256,
            source_context=source_context,
            model=model,
            settings=frozen,
        )
    except records.ProjectionRefused:
        raise
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        raise records.ProjectionRefused(str(exc)) from exc


async def publish_records(
    service,
    item,
    result,
    artifact,
    source_type,
    *,
    screen_list=None,
    identity_context: str = "legacy",
    identity_model: str | None = None,
    source_manifest=None,
    expected_pairs: dict | None = None,
):
    """Records mode: write verified episodes (or one sanitized_note on scrubbed sources) + accepted records."""
    from wary.graph import judge_identity, records
    from wary.extract import prepare as _prepare
    mode = judge_identity.validate_context_mode(identity_context)
    if result.status == "summarized":
        active_expected = expected_pairs if expected_pairs is not None else (
            {} if mode == judge_identity.COMPLETE_CONVERSATION_CONTEXT else None
        )
        if artifact.get("scrubbed"):
            active_screen = screen_list if screen_list is not None else scrub.ScreenList.load()
            active_screen.require_active_rules()
            note_text = (artifact.get("session_note") or result.text or "").strip()
            if not note_text or len(note_text.split()) >= 120 or scrub.has_redaction_placeholder(note_text):
                raise ReconciliationRequired("scrub_note_invalid")
            if scrub.screen(note_text, active_screen).flagged:
                raise ReconciliationRequired("scrub_residual_screen_match")
            for rec in artifact.get("records") or []:
                if scrub.screen_record_fields(rec, active_screen).flagged:
                    raise ReconciliationRequired("scrub_residual_screen_match")
            pin = artifact.get("source_pin") or {}
            raw_blocks = None
            if item.get("scrubbed_masked_blocks") is not None:
                blocks = [
                    dict(m, at=_parse_iso_dt(m.get("at")))
                    for m in item["scrubbed_masked_blocks"]
                ]
                raw_fps = list(item.get("raw_block_fingerprints") or [])
                if item.get("raw_blocks") is not None:
                    raw_blocks = list(item["raw_blocks"])
            else:
                raw_blocks = item["dialogue"](item["raw"])
                masked = scrub.redact_messages(raw_blocks, active_screen)
                blocks = masked["messages"]
                raw_fps = [_prepare.block_fingerprint(b) for b in raw_blocks]
                if len(raw_fps) != len(blocks):
                    raise ReconciliationRequired("scrub_block_count_mismatch")
                item = dict(item, raw_dialogue_sha256=_prepare.dialogue_sha256(raw_blocks))
            if pin.get("block_fingerprints") is not None and list(pin["block_fingerprints"]) != raw_fps:
                raise records.ProjectionRefused("accepted artifact block fingerprints differ from source")
            new_nums = pin.get("new_messages") or list(range(1, len(blocks) + 1))
            covered_ids = [blocks[n - 1]["id"] for n in new_nums]
            covered_fps = [raw_fps[n - 1] for n in new_nums]
            covered_times = [blocks[n - 1].get("at") for n in new_nums if blocks[n - 1].get("at")]
            parts = [dict(
                position=(new_nums[0] - 1) if new_nums else 0,
                body=note_text,
                at=max(covered_times) if covered_times else None,
                messages=covered_ids,
                covered_block_fingerprints=covered_fps,
                sanitized_note=True,
                scrubbed=True,
            )]
            finish_parts(
                item, parts,
                f"Scrub-approved note about a {item['kind']}, written by a model; "
                f"not a transcript and not {owner.owner_name()}'s words",
                False,
            )
            source_hash = item.get("source_hash") or digest(item["raw"] + "\n" + item["context"])
            proj_kw = {"expected_pairs": active_expected} if active_expected is not None else {}
            if raw_blocks is not None:
                proj_kw["raw_blocks"] = raw_blocks
            return await records.project(service, GROUP, item, artifact, parts, blocks, episode_metadata,
                                         persist_episode_metadata, source_type, source_hash, **proj_kw)
        # Note-only legacy/strict Scrub fallback: carries zero records.
        if artifact["records"]:
            raise ReconciliationRequired("scrub_note_cannot_carry_records")
        blocks = []
        parts = [dict(position=0, body=result.text, at=None, messages=[])]
        finish_parts(item, parts, f"Scrub-approved note about a {item['kind']}, written by a model; "
                                  f"not a transcript and not {owner.owner_name()}'s words", False)
        proj_kw = {"expected_pairs": active_expected} if active_expected is not None else {}
        return await records.project(service, GROUP, item, artifact, parts, blocks, episode_metadata,
                                     persist_episode_metadata, source_type,
                                     digest(item["raw"] + "\n" + item["context"]), **proj_kw)
    if result.status != "clean":
        raise ReconciliationRequired("records_need_clean_source")
    blocks = item["dialogue"](item["raw"])
    if render(blocks) != result.text:
        raise ReconciliationRequired("projection_mismatch")
    active_expected = expected_pairs if expected_pairs is not None else prepare_expected_pairs(
        item,
        artifact,
        blocks,
        identity_context=mode,
        identity_model=identity_model,
        source_manifest=source_manifest,
    )
    parts = episode_parts(blocks, 0)
    finish_parts(item, parts, f"{item['kind']}: dialogue between {owner.owner_name()} and the assistant, verbatim after cleanup", True)
    proj_kw = {"expected_pairs": active_expected} if active_expected is not None else {}
    return await records.project(service, GROUP, item, artifact, parts, blocks, episode_metadata,
                                 persist_episode_metadata, source_type,
                                 digest(item["raw"] + "\n" + item["context"]), **proj_kw)


def _parse_iso_dt(value):
    if value is None or isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _verified_scrubbed_self_capture_item(ref: str, artifact: dict, scrubbed_path: Path) -> dict | None:
    """Reconstruct a pinned scrubbed item for an active self-capture whose native file grew post-admission.

    Never reads an unverified copy and proves native prefix byte-for-byte integrity from disk.
    """
    from wary.extract import prepare as _prepare
    if not artifact.get("scrubbed") or not scrubbed_path or not scrubbed_path.is_file():
        return None
    doc = json.loads(scrubbed_path.read_text(encoding="utf-8"))
    if doc.get("ref") != ref:
        return None
    pin = artifact.get("source_pin") or {}
    if doc.get("source_sha256") != pin.get("source_sha256") or doc.get("raw_dialogue_sha256") != pin.get("dialogue_sha256"):
        return None
    entries = personal_sources._entries(personal_sources.MANIFEST, owner.owner_name())
    entry = next((e for e in entries if e.get("ref") == ref and not e.get("withdrawn_at")), None)
    if entry is None or entry.get("sha256") != pin.get("source_sha256"):
        return None
    native_path = Path(entry["path"])
    if not native_path.is_absolute():
        native_path = personal_sources.ROOT / native_path
    if not native_path.is_file():
        return None
    raw = personal_sources.decode_source_bytes(native_path.read_bytes(), path=native_path)
    session = personal_sources._session(raw, entry, native_path)
    if session != entry.get("native_session_id"):
        return None
    raw_messages = personal_sources._dialogue(raw, kind=entry["kind"], session=session)
    masked_blocks = doc.get("masked_blocks") or []
    prefix = raw_messages[:len(masked_blocks)]
    if len(prefix) != len(masked_blocks) or _prepare.dialogue_sha256(prefix) != pin.get("dialogue_sha256"):
        return None
    fps = [_prepare.block_fingerprint(b) for b in prefix]
    if fps != doc.get("raw_block_fingerprints"):
        return None
    times = [b.get("at") for b in prefix if b.get("at")]
    return dict(
        ref=ref,
        kind=entry["kind"],
        title="",
        raw="",
        context="",
        when=max(times) if times else None,
        untimed=doc.get("untimed") or "untimed scrubbed self-capture",
        source_sha256=entry["sha256"],
        native_conversation_id=entry.get("native_session_id"),
        held_out=False,
        source_admission_required=False,
        holdout_review_required=False,
        provider_contract_verified=True,
        accepted_coverage_gaps=[],
        source_admission=dict(selection=personal_sources.SELECTION, source_sha256=entry["sha256"],
                              native_session_id=entry.get("native_session_id")),
        scrubbed_masked_blocks=masked_blocks,
        raw_blocks=prefix,
        raw_dialogue_sha256=doc["raw_dialogue_sha256"],
        raw_block_fingerprints=fps,
        source_hash=doc.get("source_hash"),
        cleaner=lambda _raw: "",
        dialogue=lambda _raw: [dict(m, at=_parse_iso_dt(m.get("at"))) for m in masked_blocks],
    )


async def apply_relations(service, path: Path, *, driver=None, batch_effects=None) -> dict:
    """Apply each reviewed effect against its exact pins, with a graph-resident receipt.

    Family evidence must have been captured before review. A hold stops the batch and
    identifies every unattempted row. Each committed effect is recoverable from its
    edge even if the process dies before the local journal is appended.

    When `batch_effects` is supplied (effect IDs already applied earlier in the same
    reviewed batch), those IDs are verified inside the Neo4j transaction as non-undone
    APPLIED receipts for this group before allowing sequential pairs that share an
    active endpoint (or replaying earlier rows of the same batch). Undo never relaxes
    exact after-image / after-family verification.
    """
    from graphiti_core.driver.neo4j_driver import Neo4jDriver
    from wary.graph.belief_family_guard import verify_reviewed_side, capture_side_state, FamilyHold

    rows = json.loads(path.read_text(encoding='utf-8'))
    known_batch_effects = {e.strip() for e in (batch_effects or ()) if isinstance(e, str) and e.strip()}
    driver = driver or (await service.get_client()).driver
    if not isinstance(driver, Neo4jDriver):
        raise ReconciliationRequired('real_neo4j_transaction_required')
    if not isinstance(rows, list):
        raise ReconciliationRequired('relations_must_be_a_list')
    source_digest = digest(path.read_text(encoding='utf-8'))
    cfg = owner.neo4j_settings()
    log = runtime_profile.record_directory(cfg['uri'], cfg['database']) / 'relations.jsonl'
    results = []

    def journal(result):
        # Every completed or held row is persisted independently. Graph receipts are
        # the recovery source if the process dies between commit and this fsync.
        from wary.intake.process_lock import relation_log_lock
        with relation_log_lock(log), log.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(dict(group=GROUP, source=str(path), digest=source_digest,
                                         at=datetime.now(timezone.utc).isoformat(), **result),
                                    ensure_ascii=False, sort_keys=True) + '\n')
            stream.flush()
            os.fsync(stream.fileno())

    def canon(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))

    def instant(value):
        # Preserve nanoseconds and compare absolute instants, not ISO text offsets.
        m = re.fullmatch(r'(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:\d\d)', value or '')
        if not m:
            raise ReconciliationRequired('invalid_or_naive_evidence_time')
        fraction = (m.group(2) or '').ljust(9, '0')
        try:
            second = datetime.fromisoformat(m.group(1) + m.group(3).replace('Z', '+00:00')).astimezone(timezone.utc)
        except ValueError as exc:
            raise ReconciliationRequired('invalid_or_naive_evidence_time') from exc
        return second, int(fraction)

    async def query(tx, cypher, **params):
        return await (await tx.run(cypher, **params)).data()

    async def state(tx, uuid):
        found = await query(tx, owner.schema_text('MATCH ()-[e:RELATES_TO {uuid:$uuid, group_id:$group}]->() '
            'RETURN e.uuid AS uuid, e.wary_relations AS links, toString(e.invalid_at) AS invalid_at, '
            'toString(e.expired_at) AS expired_at, e.wary_retracted AS retracted, '
            'e.wary_belief_receipts AS receipts, e.wary_committed AS committed, e.wary_current AS current'),
            uuid=uuid, group=GROUP)
        if len(found) != 1:
            raise ReconciliationRequired('pinned_edge_not_unique')
        result = dict(found[0])
        result['links'] = json.loads(result['links'] or '[]')
        result['receipts'] = json.loads(result['receipts'] or '[]')
        return result

    def image(s):
        return json.loads(canon({k: s[k] for k in ('uuid', 'links', 'invalid_at', 'expired_at', 'retracted', 'committed', 'current')}))

    # Seed deterministic effect IDs for non-undo rows in a multi-row file so crash-recovery
    # replay can verify already-committed peer rows directly against live Neo4j receipts.
    for candidate_row in rows:
        if isinstance(candidate_row, dict) and not candidate_row.get('undo') and candidate_row.get('reviewed') and candidate_row.get('why'):
            known_batch_effects.add(digest(canon(candidate_row)))

    async def verified_batch_receipts(tx, states, candidate_ids):
        """Return {effect_id: applied_receipt} for candidate_ids backed by non-undone APPLIED receipts in this group."""
        if not candidate_ids:
            return {}
        applied_by_id = {}
        undone_ids = set()

        def harvest(receipts_list):
            for rec in receipts_list or ():
                if not isinstance(rec, dict):
                    continue
                if rec.get('status') == 'APPLIED' and rec.get('effect_id') in candidate_ids:
                    applied_by_id[rec['effect_id']] = rec
                elif rec.get('status') == 'UNDONE' and rec.get('undoes') in candidate_ids:
                    undone_ids.add(rec['undoes'])

        for s in states:
            harvest(s.get('receipts'))
        found = await query(
            tx,
            owner.schema_text(
                'MATCH ()-[e:RELATES_TO]->() '
                'WHERE e.group_id = $group AND e.wary_committed = true '
                'AND e.wary_belief_receipts IS NOT NULL '
                'AND any(eid IN $candidate_ids WHERE e.wary_belief_receipts CONTAINS eid) '
                'RETURN e.wary_belief_receipts AS receipts'
            ),
            group=GROUP,
            candidate_ids=sorted(candidate_ids),
        )
        for row_rec in found:
            harvest(json.loads(row_rec.get('receipts') or '[]'))
        return {eid: rec for eid, rec in applied_by_id.items() if eid not in undone_ids}

    def _receipt_edge_deltas(receipts_map, *, include_invalidating: bool):
        """Extract exact per-edge-UUID appended links and (if requested) invalidation timestamps from verified receipts."""
        links_by_uuid = {}
        invalidations_by_uuid = {}
        for eid, rec in receipts_map.items():
            before_imgs = rec.get('before')
            after_imgs = rec.get('after')
            reviewed_row = rec.get('reviewed_row') if isinstance(rec.get('reviewed_row'), dict) else {}
            if (not isinstance(before_imgs, list) or not isinstance(after_imgs, list)
                    or len(before_imgs) != len(after_imgs)):
                continue
            for b_img, a_img in zip(before_imgs, after_imgs):
                if not isinstance(b_img, dict) or not isinstance(a_img, dict):
                    continue
                uid = a_img.get('uuid')
                if not uid or b_img.get('uuid') != uid:
                    continue
                b_links = b_img.get('links')
                a_links = a_img.get('links')
                if (not isinstance(b_links, list) or not isinstance(a_links, list)
                        or len(a_links) < len(b_links) or a_links[:len(b_links)] != b_links):
                    continue
                for link in a_links[len(b_links):]:
                    if not isinstance(link, dict) or link.get('effect_id') != eid:
                        continue
                    if not include_invalidating and link.get('how') in ('replaced_by', 'suspended_by'):
                        continue
                    links_by_uuid.setdefault(uid, []).append(link)
                if (include_invalidating
                        and (reviewed_row.get('relation') == 'replaces' or reviewed_row.get('retract') is True)
                        and b_img.get('invalid_at') is None
                        and a_img.get('invalid_at') is not None
                        and a_img.get('expired_at') is not None):
                    invalidations_by_uuid.setdefault(uid, []).append((
                        eid,
                        reviewed_row.get('retract') is True,
                        a_img['invalid_at'],
                        a_img['expired_at'],
                    ))
        return links_by_uuid, invalidations_by_uuid

    def _instant_eq(left, right):
        if left == right:
            return True
        if not left or not right:
            return False
        try:
            return instant(left) == instant(right)
        except ReconciliationRequired:
            return False

    def _links_extended_only_by_exact(ref_links, live_links, allowed_links):
        """Return matched extra link dicts if live_links extends ref_links using only exact multiset-bounded allowed_links, else None."""
        if not isinstance(ref_links, list) or not isinstance(live_links, list):
            return None
        if len(live_links) < len(ref_links) or live_links[:len(ref_links)] != ref_links:
            return None
        extras = live_links[len(ref_links):]
        if not extras:
            return []
        pool = list(allowed_links or ())
        matched = []
        for extra in extras:
            matched_idx = None
            for idx, candidate in enumerate(pool):
                if extra == candidate:
                    matched_idx = idx
                    break
            if matched_idx is None:
                return None
            matched.append(pool.pop(matched_idx))
        return matched

    def _invalid_change_justified_by_receipt(
        ref_invalid,
        ref_expired,
        live_invalid,
        live_expired,
        matched_extras,
        allowed_invals,
        *,
        check_expired: bool = True,
    ):
        """Couple replaced_by extra links bidirectionally with (invalid_at, expired_at) transitions."""
        replaced_eids = {
            lnk.get('effect_id')
            for lnk in (matched_extras or ())
            if isinstance(lnk, dict) and lnk.get('how') == 'replaced_by'
        }
        invals = list(allowed_invals or ())
        if replaced_eids:
            if ref_invalid is not None or live_invalid is None:
                return False
            if check_expired and live_expired is None:
                return False
            for eid in replaced_eids:
                if not any(
                    rec_eid == eid
                    and not is_retract
                    and _instant_eq(live_invalid, rec_inv)
                    and (not check_expired or _instant_eq(live_expired, rec_exp))
                    for rec_eid, is_retract, rec_inv, rec_exp in invals
                ):
                    return False
            return True
        if _instant_eq(ref_invalid, live_invalid) and (not check_expired or _instant_eq(ref_expired, live_expired)):
            return True
        if ref_invalid is not None or live_invalid is None or (check_expired and live_expired is None):
            return False
        # Without a matched replaced_by link, only a verified retract receipt can justify invalidation.
        return any(
            is_retract
            and _instant_eq(live_invalid, rec_inv)
            and (not check_expired or _instant_eq(live_expired, rec_exp))
            for _, is_retract, rec_inv, rec_exp in invals
        )

    def replay_matches_with_batch_effects(states, ref_images, snapshots, ref_families, subsequent_receipts):
        if not subsequent_receipts:
            return False
        if not (len(states) == len(ref_images) == len(snapshots) == len(ref_families)):
            return False
        replay_links_by_uuid, replay_invals_by_uuid = _receipt_edge_deltas(
            subsequent_receipts, include_invalidating=True,
        )
        for s, ref_img, live_snap, ref_snap in zip(states, ref_images, snapshots, ref_families):
            uid = s['uuid']
            live_img = image(s)
            if any(live_img.get(k) != ref_img.get(k) for k in ('uuid', 'committed', 'current', 'retracted')):
                return False
            img_extras = _links_extended_only_by_exact(ref_img.get('links'), live_img.get('links'), replay_links_by_uuid.get(uid))
            if img_extras is None:
                return False
            if not _invalid_change_justified_by_receipt(
                ref_img.get('invalid_at'), ref_img.get('expired_at'),
                live_img.get('invalid_at'), live_img.get('expired_at'),
                img_extras, replay_invals_by_uuid.get(uid),
            ):
                return False
            if (live_snap.get('registry_digest') != ref_snap.get('registry_digest')
                    or live_snap.get('metadata') != ref_snap.get('metadata')):
                return False
            live_ep = live_snap.get('endpoint') or {}
            ref_ep = ref_snap.get('endpoint') or {}
            if any(live_ep.get(k) != ref_ep.get(k) for k in (
                'uuid', 'logical', 'record', 'source', 'revision', 'content', 'current', 'retracted'
            )):
                return False
            try:
                ref_ep_links = json.loads(ref_ep.get('relations') or '[]')
                live_ep_links = json.loads(live_ep.get('relations') or '[]')
            except (TypeError, json.JSONDecodeError):
                return False
            ep_extras = _links_extended_only_by_exact(ref_ep_links, live_ep_links, replay_links_by_uuid.get(uid))
            if ep_extras is None:
                return False
            if not _invalid_change_justified_by_receipt(
                ref_ep.get('invalid_at'), ref_ep.get('expired_at'),
                live_ep.get('invalid_at'), live_ep.get('expired_at'),
                ep_extras, replay_invals_by_uuid.get(uid),
            ):
                return False
            live_fams = live_snap.get('family')
            ref_fams = ref_snap.get('family')
            if not isinstance(live_fams, list) or not isinstance(ref_fams, list) or len(live_fams) != len(ref_fams):
                return False
            norm_live = []
            for unit_live, unit_ref in zip(live_fams, ref_fams):
                if not isinstance(unit_live, dict) or not isinstance(unit_ref, dict):
                    return False
                ref_leaf_map = {}
                for sf in unit_ref.get('source_families') or ():
                    for leaf in sf.get('revisions') or ():
                        if isinstance(leaf, dict) and leaf.get('uuid'):
                            ref_leaf_map[leaf['uuid']] = leaf
                cleaned_sfs = []
                for sf in unit_live.get('source_families') or ():
                    cleaned_revs = []
                    for leaf in sf.get('revisions') or ():
                        leaf_copy = dict(leaf)
                        luid = leaf_copy.get('uuid')
                        ref_leaf = ref_leaf_map.get(luid)
                        if ref_leaf is not None:
                            leaf_extras = _links_extended_only_by_exact(
                                ref_leaf.get('relations') or [],
                                leaf_copy.get('relations') or [],
                                replay_links_by_uuid.get(luid),
                            )
                            if leaf_extras is None:
                                return False
                            if not _invalid_change_justified_by_receipt(
                                ref_leaf.get('invalid_at'), None,
                                leaf_copy.get('invalid_at'), None,
                                leaf_extras, replay_invals_by_uuid.get(luid),
                                check_expired=False,
                            ):
                                return False
                            leaf_copy['relations'] = list(ref_leaf.get('relations') or [])
                            leaf_copy['invalid_at'] = ref_leaf.get('invalid_at')
                        cleaned_revs.append(leaf_copy)
                    cleaned_sfs.append({**sf, 'revisions': cleaned_revs})
                norm_live.append({**unit_live, 'source_families': cleaned_sfs})
            if norm_live != ref_fams:
                return False
        return True

    async def write(tx, s):
        got = await query(tx, owner.schema_text('MATCH ()-[e:RELATES_TO {uuid:$uuid, group_id:$group}]->() '
            'SET e.wary_relations=$links, e.invalid_at=CASE WHEN $invalid IS NULL THEN null ELSE datetime($invalid) END, '
            'e.expired_at=CASE WHEN $expired IS NULL THEN null ELSE datetime($expired) END, '
            'e.wary_retracted=$retracted, e.wary_belief_receipts=$receipts RETURN count(e) AS n'),
            uuid=s['uuid'], group=GROUP, links=canon(s['links']) if s['links'] else None,
            invalid=s['invalid_at'], expired=s['expired_at'], retracted=s['retracted'],
            receipts=canon(s['receipts']) if s['receipts'] else None)
        if len(got) != 1 or got[0]['n'] != 1:
            raise ReconciliationRequired('pinned_edge_write_failed')

    from wary.extract.ingest import group_lock
    with group_lock(GROUP, inherited=os.environ.get('WARY_INGEST_LOCK_TOKEN')):
        # Durable initial holds make all not-yet-attempted rows visible even if
        # the process terminates between independently committed effects.
        for index in range(len(rows)):
            journal(dict(index=index, status='HOLD', reason='not_attempted'))
        for index, row in enumerate(rows):
            committed = False
            try:
                if not isinstance(row, dict) or not row.get('reviewed') or not row.get('why'):
                    raise ReconciliationRequired('review_and_reason_required')
                retract = row.get('retract') is True
                if not retract and row.get('relation') not in ('replaces', 'refines', 'suspends'):
                    raise ReconciliationRequired('relations_must_be_reviewed')
                names = ('target',) if retract else ('earlier', 'newer')
                pins = [row.get(name + '_reviewed') for name in names]
                families = [row.get(name + '_family') for name in names]
                if any(not isinstance(p, dict) or not p.get('uuid') for p in pins) or any(not isinstance(f, dict) for f in families):
                    raise ReconciliationRequired('reviewed_pins_and_family_required')
                if len({p['uuid'] for p in pins}) != len(pins):
                    raise ReconciliationRequired('same_pinned_endpoint')
                if not retract and any(row.get(name + '_logical') != pin.get('logical') for name, pin in zip(names, pins)):
                    raise ReconciliationRequired('reviewed_logical_mismatch')
                # Stable semantic effect includes original provenance and captured review.
                requested_receipt = row.get('applied_receipt') if row.get('undo') else None
                if row.get('undo') and not isinstance(requested_receipt, dict):
                    raise ReconciliationRequired('exact_applied_receipt_required')
                if row.get('undo') and not row.get('undo_reason'):
                    raise ReconciliationRequired('undo_reason_required')
                effect_id = (requested_receipt.get('effect_id') if row.get('undo') else digest(canon(row)))
                if not effect_id:
                    raise ReconciliationRequired('exact_applied_receipt_required')
                async with driver.transaction() as tx:
                    # A write with a direct dependency on the stored property takes
                    # Neo4j's exclusive relationship lock before reading it. Keep
                    # all endpoint locks until commit/rollback, including the
                    # family checks, effect, readback and receipt. Global order
                    # prevents two effects from taking overlapping pins in reverse.
                    for uuid in sorted(pin['uuid'] for pin in pins):
                        locked = await query(tx, 'MATCH ()-[e:RELATES_TO {uuid:$uuid, group_id:$group}]->() '
                                             'SET e.uuid = e.uuid RETURN e.uuid AS uuid', uuid=uuid, group=GROUP)
                        if len(locked) != 1 or locked[0]['uuid'] != uuid:
                            raise ReconciliationRequired('pinned_edge_not_unique')
                    states = [await state(tx, p['uuid']) for p in pins]
                    anchor = states[0]
                    matches = [x for x in anchor['receipts'] if x.get('effect_id') == effect_id and x.get('status') == 'APPLIED']
                    undos = [x for x in anchor['receipts'] if x.get('undoes') == effect_id and x.get('status') == 'UNDONE']
                    if row.get('undo'):
                        if len(matches) != 1:
                            raise ReconciliationRequired('exact_applied_receipt_required')
                        original = {k: v for k, v in row.items() if k not in ('undo', 'undo_reason', 'applied_receipt')}
                        if matches[0] != requested_receipt or matches[0]['pins'] != pins or original != matches[0].get('reviewed_row'):
                            raise ReconciliationRequired('undo_receipt_pins_mismatch')
                        if len(undos) > 1:
                            raise ReconciliationRequired('duplicate_undo_receipt')
                    peer_batch_effects = known_batch_effects - {effect_id}
                    replay_batch_verified = False
                    if matches:
                        reference = undos[0] if row.get('undo') and undos else matches[0]
                        if len(matches) != 1 or not reference.get('after_family'):
                            raise ReconciliationRequired('exact_after_family_receipt_required')
                        snapshots = [await capture_side_state(tx, driver, GROUP, pin, family.get('unit'),
                                     family.get('eligibility'), family.get('registry_digest'))
                                     for pin, family in zip(pins, families)]
                        if snapshots != reference['after_family']:
                            subsequent_receipts = (
                                await verified_batch_receipts(tx, states, peer_batch_effects)
                                if (not row.get('undo')
                                    and peer_batch_effects
                                    and not any(x.get('undoes') == effect_id for x in anchor['receipts']))
                                else {}
                            )
                            if (subsequent_receipts
                                    and replay_matches_with_batch_effects(
                                        states, matches[0]['after'], snapshots, reference['after_family'], subsequent_receipts,
                                    )):
                                replay_batch_verified = True
                            else:
                                raise ReconciliationRequired('after_family_changed')
                    else:
                        if any(s.get('committed') is not True or s.get('current') is not True or
                               s['invalid_at'] is not None for s in states):
                            raise ReconciliationRequired('endpoint_not_current_committed_and_valid')
                        allowed_links_by_uuid = None
                        if peer_batch_effects:
                            verified_receipts = await verified_batch_receipts(tx, states, peer_batch_effects)
                            allowed_links_by_uuid, _ = _receipt_edge_deltas(verified_receipts, include_invalidating=False)
                        for pin, family in zip(pins, families):
                            await verify_reviewed_side(tx, driver, GROUP, pin, family.get('unit'),
                                                       family.get('eligibility'), family.get('registry_digest'),
                                                       allowed_links_by_uuid=allowed_links_by_uuid)
                    if row.get('undo'):
                        requested = effect_id
                        receipt = matches[0]
                        if undos:
                            undo_receipt = undos[0]
                            if (undo_receipt.get('pins') != pins or undo_receipt.get('reviewed_row') != original or
                                [image(s) for s in states] != undo_receipt.get('after')):
                                raise ReconciliationRequired('undone_after_image_changed')
                            outcome = 'ALREADY_UNDONE'
                        else:
                            if [image(s) for s in states] != receipt['after']:
                                raise ReconciliationRequired('undo_after_image_changed')
                            for s, before in zip(states, receipt['before']):
                                s.update(before)
                            for s in states:
                                await write(tx, s)
                            undo_receipt = dict(status='UNDONE', undoes=requested, effect_id=effect_id, pins=pins,
                                reviewed_row=original, before=receipt['after'],
                                after=[image(await state(tx, s['uuid'])) for s in states],
                                after_family=[await capture_side_state(tx, driver, GROUP, pin, family.get('unit'),
                                    family.get('eligibility'), family.get('registry_digest'))
                                    for pin, family in zip(pins, families)],
                                provenance=row.get('provenance'), why=row['undo_reason'])
                            anchor['receipts'].append(undo_receipt)
                            outcome = 'UNDONE'
                    else:
                        if matches:
                            if len(matches) != 1 or any(x.get('undoes') == effect_id for x in anchor['receipts']):
                                raise ReconciliationRequired('replay_after_image_changed')
                            if not replay_batch_verified and [image(s) for s in states] != matches[0]['after']:
                                raise ReconciliationRequired('replay_after_image_changed')
                            outcome = 'ALREADY'
                        else:
                            before = [image(s) for s in states]
                            now = datetime.now(timezone.utc).isoformat()
                            if retract:
                                if anchor['invalid_at'] is not None or anchor['retracted'] is not None:
                                    raise ReconciliationRequired('retraction_target_already_invalid')
                                anchor['invalid_at'], anchor['expired_at'], anchor['retracted'] = pins[0]['valid_at'], now, row['why']
                            else:
                                older, newer = states
                                oldpin, newpin = pins
                                if instant(oldpin.get('valid_at')) >= instant(newpin.get('valid_at')):
                                    raise ReconciliationRequired('relation_time_order_invalid')
                                back = {'replaces':'replaced_by', 'refines':'refined_by', 'suspends':'suspended_by'}[row['relation']]
                                if any(x.get('logical') == newpin['logical'] and x.get('how') == back for x in older['links']):
                                    raise ReconciliationRequired('existing_unreceipted_relation')
                                older['links'].append(dict(record=newpin['record'], logical=newpin['logical'], how=back,
                                                           statement=newpin['fact'], at=newpin['valid_at'], why=row['why'], effect_id=effect_id))
                                newer['links'].append(dict(record=oldpin['record'], logical=oldpin['logical'], how=row['relation'],
                                                           statement=oldpin['fact'], why=row['why'], effect_id=effect_id))
                                if row['relation'] == 'replaces':
                                    if older['invalid_at'] is not None:
                                        raise ReconciliationRequired('replacement_target_already_invalid')
                                    older['invalid_at'], older['expired_at'] = newpin['valid_at'], now
                            receipt = dict(status='APPLIED', effect_id=effect_id, pins=pins, before=before,
                                           after=[image(s) for s in states], reviewed_row=row,
                                           provenance=row.get('provenance'), why=row['why'])
                            # Write in this same transaction, then capture the family that
                            # actually exists after this effect, including any ineligibility.
                            for s in states:
                                await write(tx, s)
                            # Read Neo4j's actual temporal/JSON representation back;
                            # e.g. an input +00:00 may be returned as Z.
                            receipt['after'] = [image(await state(tx, s['uuid'])) for s in states]
                            receipt['after_family'] = [await capture_side_state(tx, driver, GROUP, pin,
                                family.get('unit'), family.get('eligibility'), family.get('registry_digest'))
                                for pin, family in zip(pins, families)]
                            anchor['receipts'].append(receipt)
                            outcome = 'APPLIED'
                    if outcome not in ('ALREADY', 'ALREADY_UNDONE'):
                        for s in states:
                            await write(tx, s)
                committed = True
                if outcome in ('APPLIED', 'ALREADY'):
                    known_batch_effects.add(effect_id)
                result = dict(index=index, status=outcome, effect_id=effect_id,
                              receipt=(receipt if outcome in ('APPLIED', 'UNDONE', 'ALREADY_UNDONE') else matches[0]))
                if outcome in ('UNDONE', 'ALREADY_UNDONE'):
                    result['undo_receipt'] = undo_receipt
                journal(result)
                results.append(result)
            except Exception as exc:
                if committed:
                    raise  # Graph receipt remains authoritative if the journal failed.
                reason = getattr(exc, 'reason', str(exc))
                for i in range(index, len(rows)):
                    result = dict(index=i, status='HOLD', reason=reason if i == index else 'not_attempted_after_hold')
                    journal(result)
                    results.append(result)
                break
    return {'rows': results}

async def publish(service, item, result, previous, source_type):
    """One writer only. Compare graph contents on every run, including completed runs.

    Checkpoints store hashes, lengths and episode identities, never transcript bodies.
    Changed summaries and non-prefix revisions require explicit reconciliation.
    """
    ref, text = item["ref"], result.text
    source_hash = digest(item["raw"] + "\n" + item["context"])
    refs = [ref] + ([item["legacy_ref"]] if item.get("legacy_ref") else [])
    rows = await episode_rows(service, refs)
    by_name = {}
    for row in rows:
        if row["name"] in by_name:
            raise ReconciliationRequired("duplicate_episode_names")
        by_name[row["name"]] = row
    previous = previous or {}
    if previous and previous.get("schema_version") != 2:
        raise ReconciliationRequired("legacy_source_requires_review")
    if previous and previous.get("projection") != PROJECTION:
        raise ReconciliationRequired("projection_changed")
    if previous and previous.get("policy_sha256") != memory_model.POLICY_SHA256:
        raise ReconciliationRequired("policy_changed")
    manifest = previous.get("manifest", [])
    for entry in manifest:
        row = by_name.get(entry["name"])
        if (row and previous.get('status') == 'planned' and entry.get('metadata')
                and digest(row['content'] or '') == entry['hash']
                and (not entry.get('uuid') or row['uuid'] == entry['uuid'])
                and stored_metadata_matches(row, entry, core_only=True)
                and not stored_metadata_matches(row, entry)):
            # Only fill absent expected fields on an interrupted, unchanged plan.
            # persist_episode_metadata refuses contradictory existing fields.
            await persist_episode_metadata(service, row['uuid'], row['content'], entry['metadata'])
            row.setdefault('properties', {}).update(entry['metadata'])
        if row and (digest(row["content"] or "") != entry["hash"] or
                    (entry.get("uuid") and row["uuid"] != entry["uuid"]) or
                    not stored_metadata_matches(row, entry)):
            raise ReconciliationRequired("graph_content_mismatch")
        if not row and previous.get("status") == "loaded":
            raise ReconciliationRequired("completed_episode_missing")
    if any(row["name"] not in {e["name"] for e in manifest} for row in rows):
        raise ReconciliationRequired("unrecorded_existing_episode")
    if previous.get("status") == "planned":
        if source_hash != previous["source_hash"] or digest(text) != previous["text_hash"]:
            raise ReconciliationRequired("unfinished_source_changed")
        offset = previous["base_length"]
        old_manifest = manifest[:previous["base_count"]]
    else:
        offset = previous.get("text_length", 0)
        old_manifest = manifest
        if previous:
            if result.status != "clean" or previous.get("scrub") != "clean":
                if source_hash == previous.get("source_hash") and digest(text) == previous["text_hash"]:
                    return [e["uuid"] for e in manifest]
                raise ReconciliationRequired("changed_summary_requires_review")
            if digest(text[:offset]) != previous["text_hash"] or len(text) < offset:
                raise ReconciliationRequired("revised_source_requires_review")
    evidence = []
    if result.status == "clean":
        blocks = item["dialogue"](item["raw"])
        if render(blocks) != text:
            raise ReconciliationRequired("projection_mismatch")
        evidence = [digest(json.dumps(dict(b, at=b['at'].isoformat() if b.get('at') else None),
                                      sort_keys=True, default=encode_native_number))
                    for b in blocks]
        prior_evidence = previous.get("message_evidence", [])
        if previous and (not prior_evidence or
                         evidence[:len(prior_evidence)] != prior_evidence):
            raise ReconciliationRequired("message_evidence_changed")
        parts = episode_parts(blocks, offset)
        description = f"{item['kind']}: dialogue between {owner.owner_name()} and the assistant, verbatim after cleanup"
    else:
        # A Scrub note carries only safe metadata: the session time and opaque identities.
        parts = [dict(position=offset, body=text, at=None, messages=[])]
        description = (f"Scrub-approved note about a {item['kind']}, written by a model; "
                       f"not a transcript and not {owner.owner_name()}'s words")
    finish_parts(item, parts, description, result.status == 'clean')
    # Offset and body digest distinguish appended/revised versions from old ref#n names.
    planned = list(old_manifest)
    by_part = {}
    for part in parts:
        name = owner.EP_PREFIX + digest(ref) + ":" + str(part["position"]) + ":" + digest(part["body"])
        planned.append(dict(name=name, hash=digest(part["body"]), at=part["at"].isoformat(),
                            messages=part["messages"], description=part["description"],
                            source=getattr(source_type, 'value', source_type), metadata=part['metadata']))
        by_part[name] = part
    if previous.get("status") == "planned" and [e["name"] for e in planned] != [e["name"] for e in manifest]:
        raise ReconciliationRequired("plan_mismatch")
    state = dict(schema_version=2, ref=ref, source_hash=source_hash, projection=PROJECTION,
                 policy=memory_model.POLICY_VERSION, policy_sha256=memory_model.POLICY_SHA256, message_evidence=evidence,
                 text_hash=digest(text), text_length=len(text), scrub=result.status,
                 base_length=offset, base_count=len(old_manifest), manifest=planned)
    record(status="planned", **state)
    saga = owner.schema_text("wary-conversation:") + digest(ref)[:16]  # opaque: no source path in the graph
    for i, entry in enumerate(planned):
        existing = by_name.get(entry["name"])
        if existing:
            entry["uuid"] = existing["uuid"]
            continue
        context = [e["uuid"] for e in planned[:i] if e.get("uuid")][-CONTEXT_EPISODES:]
        entry["uuid"] = await add(service, entry["name"], by_part[entry["name"]],
                                  source_type, saga, context)
    # Confirm actual persisted content, not merely a successful add call or local log.
    verified = {r["name"]: r for r in await episode_rows(service, refs)}
    for entry in planned:
        row = verified.get(entry["name"])
        if not row or row["uuid"] != entry["uuid"] or digest(row["content"] or "") != entry["hash"] or not stored_metadata_matches(row, entry):
            raise ReconciliationRequired("write_verification_failed")
    record(status="loaded", episodes=[e["uuid"] for e in planned], **state)
    return [e["uuid"] for e in planned]


# --- run ---------------------------------------------------------------------

LEASE = contextlib.ExitStack()  # the GPU, held from configure to exit for a local run

async def main(argv: list[str]) -> int:
    global GROUP, RECORD, INVALIDATIONS
    ap = argparse.ArgumentParser()
    ap.add_argument('--profile', choices=('api', 'local'), default=owner.default_profile())
    ap.add_argument("--group", help="Target graph group (defaults to the configured group)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--allow-load", action="store_true", help="explicitly permit graph writes after retention/admission review")
    ap.add_argument("--send-cloud", action="store_true", help="authorize cloud Scrub for flagged sources in the API profile")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--ref", action="append", help="exact approved source identity; repeat for a fixed batch")
    ap.add_argument("--records", action="append", type=Path,
                    help=owner.schema_text("accepted records artifact (contract wary-record); writes them instead of native extraction"))
    ap.add_argument("--identity-context", choices=("legacy", "complete-conversation"), default="legacy",
                    help="identity judgment context mode for --records projection (default: legacy)")
    ap.add_argument("--identity-model", default=None,
                    help="explicit identity model used to verify complete-conversation judgment bindings during --records projection")
    ap.add_argument("--source-manifest", action="append", type=Path, default=None,
                    help="owning source manifest/descriptor JSON path(s) for complete-conversation --records projection")
    ap.add_argument("--scrubbed-source", action="append", type=Path,
                    help="sanitized masked block metadata for scrubbed self-capture projection (carries zero raw confidential text)")
    ap.add_argument('--ledger', type=Path, help='durable reservation ledger for a standalone API record projection')
    ap.add_argument('--dollars', type=float, help='maximum embedding spend for the projection ledger')
    ap.add_argument('--calls', type=int, help='maximum provider requests for the projection ledger')
    ap.add_argument("--relations", type=Path,
                    help="reviewed relations between accepted records (relation pass); writes them and stops")
    ap.add_argument("--batch-effects-file", type=Path,
                    help="JSON array of prior verified effect_ids from the same reviewed currency batch (with --relations)")
    ap.add_argument("--native", action="store_true",
                    help="Graphiti's own extraction (add_episode): a second model reading of the source. Never used by "
                         "the pipeline; only on purpose")
    args = ap.parse_args(argv)
    # Publishing an accepted record must not trigger another model reading; omitting --records never falls through to add_episode.
    if args.relations and args.dry_run:
        ap.error("--dry-run cannot be combined with --relations: no read-only relation executor exists")
    if not (args.records or args.relations or args.native):
        ap.error("say what to write: --records (accepted records), --relations (reviewed relations), or --native "
                 "(Graphiti's own extraction, only on purpose)")
    if (args.identity_context != "legacy" or args.source_manifest or args.identity_model) and not args.records:
        ap.error("--identity-context, --identity-model, and --source-manifest require --records")
    if not args.dry_run and not args.allow_load:
        ap.error("real ingestion requires --allow-load after retention/admission review")
    runtime_profile.configure(args.profile)
    configured_group = args.group or owner.configured_group()
    GROUP = configured_group or owner.DEFAULT_GROUP
    if runtime_profile.local():
        RECORD = runtime_profile.record_directory() / 'loaded.jsonl'
        INVALIDATIONS = runtime_profile.record_directory() / 'invalidations.jsonl'
    if args.records or args.relations:
        from wary.graph import records
        if not configured_group:
            ap.error('structured writes require --group or an explicitly configured graph group')
        records.dev_group(GROUP)
        cfg = owner.neo4j_settings()
        uri, database = runtime_profile.canonical_target(cfg['uri'], cfg['database'])
        from wary.graph import projection_target
        projection_target.check(records.record_path(GROUP).parent, cfg)
        if not GROUP.startswith(records.DEV_PREFIX) and not owner.env('IDENTITY_REGISTRY'):
            ap.error('durable structured writes require an explicit WARY_IDENTITY_REGISTRY')
    if args.batch_effects_file and not args.relations:
        ap.error("--batch-effects-file requires --relations")
    if args.relations:
        from graphiti_core.driver.neo4j_driver import Neo4jDriver
        batch_effects = None
        if args.batch_effects_file:
            raw_effects = json.loads(args.batch_effects_file.read_text(encoding='utf-8'))
            if not isinstance(raw_effects, list) or any(not isinstance(e, str) or not e.strip() for e in raw_effects):
                ap.error("--batch-effects-file must be a JSON array of nonempty effect_id strings")
            batch_effects = raw_effects
        # Reviewed effects change no embeddings and require no inference clients or index DDL.
        driver = runtime_profile._read_only_neo4j_driver(Neo4jDriver)(uri, cfg['user'], cfg['password'], database=database)
        try:
            result = await apply_relations(None, args.relations, driver=driver, batch_effects=batch_effects)
            print(json.dumps({"status": "relations_applied", **result}))
            return 2 if any(row['status'] == 'HOLD' for row in result['rows']) else 0
        finally:
            await driver.close()
    artifacts = {}
    if args.records:
        from wary.graph import records
        caps = (args.ledger, args.dollars, args.calls)
        if any(x is not None for x in caps):
            import math
            if not all(x is not None for x in caps) or not math.isfinite(args.dollars) or args.dollars < 0 or args.calls < 1:
                ap.error('supply --ledger, nonnegative --dollars and positive --calls together')
            os.environ.update(WARY_LEDGER=str(args.ledger.resolve()), WARY_BUDGET_DOLLARS=str(args.dollars),
                              WARY_BUDGET_CALLS=str(args.calls), WARY_CONCURRENT_BUDGET='1')
        if not args.dry_run and not runtime_profile.local() and owner.env('CONCURRENT_BUDGET') != '1':
            ap.error('API record projection requires --ledger, --dollars and --calls or the ingest run budget')
        for path in args.records:
            artifact = records.load_artifact(path)
            artifacts[artifact["ref"]] = artifact
        if not args.ref or set(args.ref) != set(artifacts):
            ap.error("records mode needs --ref for exactly the artifacts' sources")
    from graphiti_core.nodes import EpisodeType
    # Records mode keeps its own group-scoped record; the native database-wide record never drives it.
    done = {} if artifacts else finished()
    screen_list = scrub.ScreenList.load()
    screen_list.require_active_rules()
    scrubbed_sources = {}
    for spath in (args.scrubbed_source or ()):
        sdoc = json.loads(Path(spath).read_text(encoding="utf-8"))
        if sdoc.get("ref"):
            scrubbed_sources[sdoc["ref"]] = Path(spath)
    source_manifests = {}
    if args.source_manifest:
        from wary.graph import resolve_pending as _resolve_pending
        source_manifests = _resolve_pending.load_source_manifests(args.source_manifest)
    counts = Counter()
    service = None
    attempted = 0
    seen_refs = set()

    def _iter_items():
        if artifacts and source_manifests:
            from wary.graph import resolve_pending as _resolve_pending
            for ref in args.ref:
                entry = source_manifests.get(ref)
                if entry is None:
                    yield dict(ref=ref, kind="source manifest", source_error=f"{ref} missing from supplied --source-manifest")
                    continue
                pin = artifacts[ref].get("source_pin") or {}
                try:
                    snap_path, sel = _resolve_pending.verify_owning_manifest(ref, artifacts[ref], pin, entry)
                except RuntimeError as exc:
                    yield dict(ref=ref, kind="source manifest", source_error=str(exc))
                    continue
                with _resolve_pending._scoped_source_env(snapshot_path=snap_path, source_selection=sel):
                    ref_items = list(sources([ref]))
                yield from ref_items
        else:
            yield from sources(args.ref or None)

    try:
        for item in _iter_items():
            if args.ref and item["ref"] not in args.ref:
                continue
            if item.get('source_excluded'):
                seen_refs.add(item['ref'])
                counts['excluded_' + item['source_excluded']] += 1
                continue
            if args.limit is not None and attempted >= args.limit:
                break
            attempted += 1
            seen_refs.add(item["ref"])
            if item.get('source_error'):
                recovered = None
                if artifacts and item["ref"] in artifacts and item["ref"] in scrubbed_sources:
                    recovered = _verified_scrubbed_self_capture_item(
                        item["ref"], artifacts[item["ref"]], scrubbed_sources[item["ref"]]
                    )
                if recovered is not None:
                    item = recovered
                else:
                    counts['source_error'] += 1
                    print(json.dumps({'status': 'source_error', 'category': item['source_error']}))
                    continue
            if item.get("held_out") is True:
                counts["held_out"] += 1
                continue
            if source_review_pending(item):
                counts['source_review_required'] += 1
                continue
            if item.get('capture_issues'):
                # Source capture must supply telemetry. A known scrape/reference
                # time cannot substitute for native message occurrence metadata.
                counts['capture_incomplete'] += 1
                continue
            if args.dry_run:
                cleaned = item["cleaner"](item["raw"])
                flagged = scrub.screen_source(item, screen_list, cleaned=cleaned).flagged
                counts["flagged" if flagged else "clean"] += 1
                counts["empty"] += not bool(cleaned.strip())
                continue
            previous = done.get(item["ref"]) or done.get(item.get("legacy_ref"))
            result = None
            # A previously approved note for identical input needs graph verification,
            # not another stochastic rewrite. Recover it from the graph, never a local copy.
            if (previous and previous.get("schema_version") == 2
                    and previous.get("scrub") == "summarized"
                    and previous.get("source_hash") == digest(item["raw"] + "\n" + item["context"])):
                service = service or await graphiti(require_reranker=not bool(artifacts))
                rows = await episode_rows(service, [item["ref"]])
                manifest = previous.get("manifest", [])
                if len(rows) == len(manifest) == 1 and rows[0]["name"] == manifest[0]["name"] and digest(rows[0]["content"] or "") == manifest[0]["hash"]:
                    from types import SimpleNamespace
                    result = SimpleNamespace(status="summarized", text=rows[0]["content"])
                elif not rows and previous.get("status") == "planned":
                    # Nothing published, so a fresh approved note can replace this plan.
                    previous = None
                else:
                    counts["reconciliation_required"] += 1
                    continue
            if result is None:
                if artifacts and item["ref"] in artifacts and artifacts[item["ref"]].get("scrubbed"):
                    note_text = (artifacts[item["ref"]].get("session_note") or "").strip()
                    if not note_text:
                        counts["reconciliation_required"] += 1
                        print(json.dumps({"status": "reconciliation_required", "category": "scrub_note_missing"}))
                        continue
                    from types import SimpleNamespace
                    result = SimpleNamespace(status="summarized", text=note_text)
                else:
                    review_context = personal_sources.screen_review_context(item)
                    review = {'review_context': review_context} if review_context is not None else {}
                    result = runtime_profile.scrub_source(scrub, item["raw"], screen_list,
                                                          context=item["context"], cleaner=item["cleaner"], send_cloud=args.send_cloud,
                                                          screen_metadata=scrub.source_screen_metadata(item), **review)
                    scrub.log_result(item["ref"], result)
            if result.status == "retry_required":
                counts["retry"] += 1
                continue
            if not result.text or not result.text.strip():
                counts["empty"] += 1
                continue
            service = service or await graphiti(require_reranker=not bool(artifacts))
            try:
                from wary.extract.ingest import group_lock
                gpu_ctx = (
                    gpu.owner('wary.graph.projector')
                    if (runtime_profile.local() and owner.local_embedding_uses_gpu())
                    else contextlib.nullcontext()
                )
                # Lock order matches fold.py strictly: group ingest.lock BEFORE gpu.owner().
                with group_lock(GROUP, inherited=os.environ.get('WARY_INGEST_LOCK_TOKEN')), gpu_ctx:
                    if artifacts:
                        if args.identity_context == "legacy" and not args.identity_model and not source_manifests:
                            written = await publish_records(
                                service, item, result, artifacts[item["ref"]], EpisodeType.message
                            )
                        else:
                            written = await publish_records(
                                service,
                                item,
                                result,
                                artifacts[item["ref"]],
                                EpisodeType.message,
                                screen_list=screen_list,
                                identity_context=args.identity_context,
                                identity_model=args.identity_model,
                                source_manifest=source_manifests.get(item["ref"]),
                            )
                        print(json.dumps({"status": "records_committed", **written}))
                    else:
                        await publish(service, item, result, previous,
                                      EpisodeType.text if result.status == "summarized" else EpisodeType.message)
                counts["loaded"] += 1
            except ReconciliationRequired as exc:
                counts["reconciliation_required"] += 1
                print(json.dumps({"status": "reconciliation_required", "category": str(exc)}))
            except Exception as exc:
                if type(exc).__name__ == "ProjectionRefused":
                    counts["reconciliation_required"] += 1
                    print(json.dumps({"status": "records_refused", "category": str(exc)}))
                    continue
                print(json.dumps({'status': 'records_error' if artifacts else 'load_error',
                                  'error_type': type(exc).__name__, 'message': str(exc)}))
                counts["error"] += 1
                break
    finally:
        if service is not None:
            await service.client.close()
        LEASE.close()
    if args.ref and set(args.ref) - seen_refs:
        counts["unprocessed_requested_refs"] = len(set(args.ref) - seen_refs)
    print(json.dumps(counts))
    return int(bool(counts["unprocessed_requested_refs"] or counts["source_review_required"] or counts["capture_incomplete"] or counts["source_error"] or counts["error"] or counts["retry"] or counts["reconciliation_required"]))


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure") and (getattr(sys.stdout, "encoding", "") or "").lower().replace("_", "").replace("-", "") != "utf8":
        sys.stdout.reconfigure(encoding="utf-8", errors=getattr(sys.stdout, "errors", None))
    with LEASE:
        code = asyncio.run(main(sys.argv[1:]))
    sys.exit(code)
