"""Read-only projection of native Claude Code project session JSONL.

This adapter does not decide source admission and never calls Scrub, a model, or
Graphiti.  The caller supplies its all-raw holdout predicate before an item can
be offered to the existing loader.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
import json
from pathlib import Path, PureWindowsPath
import sys
from typing import Callable, Iterator


if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner


DEFAULT_PROJECTS_ROOT = Path.home() / ".claude" / "projects"
KIND = "Claude Code session"
TORN_LINE = "<torn_nul_line>"   # marker record for a line that is only NUL bytes (an interrupted write)


class ClaudeCodeFormatError(ValueError):
    """The transcript did not match a recognized native Claude Code shape."""


def _parse_native_time(value: object) -> datetime | None:
    """Parse a message's own ISO timestamp without inventing a missing time."""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ClaudeCodeFormatError("native_timestamp_type_invalid")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ClaudeCodeFormatError("native_timestamp_invalid") from error
    if result.tzinfo is None:
        raise ClaudeCodeFormatError("native_timestamp_timezone_missing")
    return result


TextParts = list[tuple[str, str | None]]  # None denotes the native speaker's text.


def _render_parts(parts: TextParts) -> tuple[str, list[dict]]:
    """Locate non-speaker regions while joining the original fragments, including repeated text."""
    regions = []
    offset = 0
    for part, origin in parts:
        end = offset + len(part)
        if origin is not None and end > offset:
            regions.append(dict(start=offset, end=end, origin=origin))
        offset = end
    return "".join(part for part, _ in parts), regions


def _message_content(record: dict) -> tuple[TextParts, list[str], int]:
    """Return visible fragments, unsupported block types, and intentional tool count."""
    message = record.get("message")
    if not isinstance(message, dict):
        raise ClaudeCodeFormatError("native_message_object_missing")
    expected_role = record.get("type")
    if expected_role not in ("user", "assistant") or message.get("role") != expected_role:
        raise ClaudeCodeFormatError("native_sender_mismatch")
    content = message.get("content")
    if isinstance(content, str):
        return [(content, None)], [], 0
    if not isinstance(content, list):
        raise ClaudeCodeFormatError("native_content_shape_unknown")

    text_parts: TextParts = []
    unsupported: list[str] = []
    tool_blocks = 0
    for block in content:
        if not isinstance(block, dict) or not isinstance(block.get("type"), str):
            unsupported.append("untyped_block")
            continue
        block_type = block["type"]
        if block_type == "text":
            text = block.get("text")
            if not isinstance(text, str):
                raise ClaudeCodeFormatError("native_text_block_invalid")
            text_parts.append((text, None))
        elif block_type in ("tool_use", "tool_result"):
            tool_blocks += 1
        elif block_type == "thinking":
            # Deliberately exclude internal reasoning from the user-visible transcript.
            continue
        else:
            unsupported.append(block_type)

    for block_type in unsupported:
        text_parts.append((
            f"[Unsupported native content block omitted from dialogue projection: {block_type}; "
            "source payload remains in raw session]", "placeholder"
        ))
    return text_parts, unsupported, tool_blocks


def _display_filename(value: object) -> str:
    if not isinstance(value, str) or not value:
        return "unnamed file"
    # File references are descriptive only. Never resolve or open them here.
    return PureWindowsPath(value.replace("/", "\\")).name or "unnamed file"


def _attached_text(record: dict) -> tuple[str | None, str, bool, str | None]:
    """Extract native user file text or identify a reference without its content."""
    attachment = record.get("attachment")
    if not isinstance(attachment, dict):
        return None, "", False, None
    attachment_type = attachment.get("type")
    if attachment_type not in ("file", "compact_file_reference"):
        return None, "", False, None
    if attachment_type == "compact_file_reference":
        filename = _display_filename(attachment.get("displayPath") or attachment.get("filename"))
        return filename, "", True, attachment_type
    content = attachment.get("content")
    file_data = content.get("file") if isinstance(content, dict) else None
    filename = _display_filename(file_data.get("filePath") if isinstance(file_data, dict) else None)
    if isinstance(file_data, dict) and isinstance(file_data.get("content"), str):
        return filename, file_data["content"], False, attachment_type
    return filename, "", True, attachment_type


def _queued_prompt(record: dict) -> str | None:
    """Text the user typed while the agent was working, delivered as a queued_command attachment.

    Only a human origin, or the older shape with no origin whose prompt is not an
    envelope; peer messages, task notifications and meta reminders are not user prompts.
    """
    attachment = record.get("attachment")
    if record.get("type") != "attachment" or not isinstance(attachment, dict) or attachment.get("type") != "queued_command":
        return None
    if record.get("isSidechain") is True or record.get("isMeta") is True or attachment.get("isMeta") is True:
        return None
    prompt = attachment.get("prompt")
    origin = attachment.get("origin")
    kind = origin.get("kind") if isinstance(origin, dict) else None
    if not isinstance(prompt, str) or not prompt.strip() or kind not in (None, "human"):
        return None
    if kind is None and prompt.lstrip().startswith("<"):
        return None
    return prompt


def _picker_answers(record: dict) -> TextParts | None:
    """User answers in the question picker (AskUserQuestion), which arrive as a tool result.

    The questions are the assistant's text; each is quoted with the user's answer beneath it.
    """
    result = record.get("toolUseResult")
    if not isinstance(result, dict) or not isinstance(result.get("answers"), dict) or not result["answers"]:
        return None
    who = owner.owner_name()
    parts = [(f"{who} answered the assistant's questions:", "placeholder")]
    for question, answer in result["answers"].items():
        parts.append((f"\n\nQuestion (the assistant's): {question}\n{who}'s answer: ", "placeholder"))
        parts.append((str(answer), None if isinstance(answer, str) else "placeholder"))
    return parts


def claude_code_dialogue(raw: str) -> list[dict]:
    """Project user/assistant messages, preserving native identity and time.

    Tool results and assistant thinking are not dialogue, except the user's answers in
    the question picker. Queued commands typed while the agent worked are included at
    their own time and id. Native text file snapshots directly attached to a user message
    are included as shared source text with their document authorship left unknown.
    """
    records, attachments_by_parent = _parse_records(raw)
    who = owner.owner_name()
    blocks: list[dict] = []
    sequence = 0
    for record in records:
        queued = _queued_prompt(record)
        if queued is not None:
            sequence += 1
            timestamp = record.get("timestamp")
            at = _parse_native_time(timestamp)
            blocks.append(dict(
                role="user", speaker=who, native_sender="user", native_channel="queued_command",
                text=queued, evidence_regions=[], id=record["uuid"], native_node_id=record["uuid"],
                parent_message_id=record.get("parentUuid"), session_id=record.get("sessionId"),
                native_created_at=timestamp if isinstance(timestamp, str) and timestamp else None, at=at,
                sequence=sequence, is_sidechain=False, unsupported_content_types=[], omitted_tool_block_count=0,
                attachment_refs=[],
                time_basis=("native message timestamp" if at is not None else "native message timestamp unknown"),
            ))
            continue
        if record.get("type") not in ("user", "assistant"):
            continue
        sequence += 1
        if record.get("isSidechain") is True or record.get("isMeta") is True or record.get("isCompactSummary") is True:
            continue

        role = record["type"]
        parts, unsupported, tool_count = _message_content(record)
        answers = _picker_answers(record) if role == "user" else None
        if answers is not None:
            if any(part.strip() for part, _ in parts):
                parts.append(("\n\n", "placeholder"))
            else:
                parts.clear()
            parts.extend(answers)
        attachments = attachments_by_parent.get(record["uuid"], []) if role == "user" else []
        attachment_refs = []
        for attachment_record in attachments:
            filename, attached_text, unavailable, reference_kind = _attached_text(attachment_record)
            if filename is None:
                continue
            attachment_refs.append(dict(
                filename=filename,
                ref_id=attachment_record.get("uuid"),
                parent_message_id=attachment_record.get("parentUuid"),
                reference_kind=reference_kind,
                content_available=not unavailable,
            ))
            if unavailable:
                parts.append((
                    f"\n\nFile reference {filename!r} was surfaced in {who}'s message; its "
                    "contents are not embedded in this session record.", "placeholder"
                ))
            else:
                parts.append((
                    f"\n\n{who} shared attached file {filename!r} "
                    "(document author not identified):\n", "placeholder"
                ))
                parts.append((attached_text, "attachment"))

        text, regions = _render_parts(parts)
        if not text.strip():
            continue
        timestamp = record.get("timestamp")
        at = _parse_native_time(timestamp)
        blocks.append(dict(
            role=role,
            speaker=who if role == "user" else "Claude",
            native_sender=role,
            **(dict(native_channel="question_picker") if answers is not None else {}),
            text=text,
            evidence_regions=regions,
            id=record["uuid"],
            native_node_id=record["uuid"],
            parent_message_id=record["parentUuid"],
            session_id=record["sessionId"],
            native_created_at=timestamp if isinstance(timestamp, str) and timestamp else None,
            at=at,
            sequence=sequence,
            is_sidechain=False,
            unsupported_content_types=unsupported,
            omitted_tool_block_count=tool_count,
            attachment_refs=attachment_refs,
            time_basis=("native message timestamp" if at is not None else "native message timestamp unknown"),
        ))
    return blocks


def _parse_records(raw: str) -> tuple[list[dict], dict[str, list[dict]]]:
    if not isinstance(raw, str):
        raise ClaudeCodeFormatError("session_text_invalid")
    records: list[dict] = []
    by_uuid: dict[str, dict] = {}
    # JSON Lines records are delimited by LF. ``str.splitlines()`` also splits
    # Unicode line/paragraph separators that may legally occur inside JSON text.
    for number, line in enumerate(raw.split("\n"), 1):
        if not line.strip():
            continue
        if not line.strip("\x00").strip():
            # A torn write: a run of NUL bytes where a record was being written; kept as a marker record
            # so coverage reports it rather than silently dropping forked branches.
            records.append({"type": TORN_LINE, "line": number, "nul_bytes": len(line)})
            continue
        try:
            record = json.loads(line)
        except (json.JSONDecodeError, TypeError) as error:
            raise ClaudeCodeFormatError("jsonl_record_invalid") from error
        if not isinstance(record, dict) or not isinstance(record.get("type"), str):
            raise ClaudeCodeFormatError("native_record_shape_unknown")
        record_type = record["type"]
        if record_type in ("user", "assistant"):
            if not isinstance(record.get("uuid"), str) or not record["uuid"]:
                raise ClaudeCodeFormatError("native_message_uuid_missing")
            if "parentUuid" not in record:
                raise ClaudeCodeFormatError("native_parent_uuid_field_missing")
            if record["parentUuid"] is not None and not isinstance(record["parentUuid"], str):
                raise ClaudeCodeFormatError("native_parent_uuid_invalid")
            if type(record.get("isSidechain")) is not bool:
                raise ClaudeCodeFormatError("native_sidechain_status_unknown")
            if not isinstance(record.get("sessionId"), str) or not record["sessionId"]:
                raise ClaudeCodeFormatError("native_session_id_missing")
            # Validate sender shape and any present timestamp even on excluded turns.
            _message_content(record)
            _parse_native_time(record.get("timestamp"))
        uuid = record.get("uuid")
        if isinstance(uuid, str) and uuid:
            if uuid in by_uuid:
                raise ClaudeCodeFormatError("native_uuid_duplicate")
            by_uuid[uuid] = record
        records.append(record)

    if not records:
        raise ClaudeCodeFormatError("session_empty")
    attachments_by_parent: dict[str, list[dict]] = defaultdict(list)
    for record in records:
        attachment = record.get("attachment")
        if record.get("type") != "attachment" or not isinstance(attachment, dict) or attachment.get("type") not in ("file", "compact_file_reference"):
            continue
        parent = by_uuid.get(record.get("parentUuid"))
        if parent and parent.get("type") == "user" and parent.get("isSidechain") is False:
            attachments_by_parent[parent["uuid"]].append(record)
    return records, attachments_by_parent


def render_dialogue(blocks: list[dict]) -> str:
    return "\n\n".join(f"{block['speaker']}: {block['text']}" for block in blocks)


def clean_claude_code(raw: str) -> str:
    return render_dialogue(claude_code_dialogue(raw))


def _coverage(records: list[dict], blocks: list[dict], excluded_sidecars: int) -> dict:
    unsupported = Counter()
    missing_refs = 0
    attached_texts = 0
    omitted_tool_blocks = 0
    meta_excluded = 0
    compact_excluded = 0
    sidechain_excluded = excluded_sidecars
    non_dialogue = Counter()
    attachment_types = Counter()
    by_uuid = {r.get("uuid"): r for r in records if isinstance(r.get("uuid"), str)}
    dialogue_ids = {b["id"] for b in blocks}
    parent_targets = Counter()
    missing_parents = []
    for record in records:
        kind = record.get("type", "<missing>")
        if kind in ("user", "assistant"):
            if record.get("isSidechain") is True:
                sidechain_excluded += 1
            if record.get("isMeta") is True:
                meta_excluded += 1
            if record.get("isCompactSummary") is True:
                compact_excluded += 1
            _, _, tool_count = _message_content(record)
            omitted_tool_blocks += tool_count
        else:
            non_dialogue[kind] += 1
        attachment = record.get("attachment")
        if kind == "attachment" and isinstance(attachment, dict):
            attachment_types[attachment.get("type", "<missing>")] += 1
    for block in blocks:
        for attachment in block.get("attachment_refs", []):
            if attachment["content_available"]:
                attached_texts += 1
            else:
                missing_refs += 1
    for block in blocks:
        unsupported.update(block.get("unsupported_content_types", []))
        parent = block.get("parent_message_id")
        if parent is None:
            parent_targets["root_or_unknown_parent"] += 1
        elif parent not in by_uuid:
            parent_targets["parent_uuid_absent_from_source"] += 1
            missing_parents.append(parent)
        elif parent in dialogue_ids:
            parent_targets["projected_dialogue_parent"] += 1
        else:
            target = by_uuid[parent]
            target_type = target.get("type", "<missing>")
            reason = "sidechain_or_meta" if (
                target.get("isSidechain") is True
                or target.get("isMeta") is True
                or target.get("isCompactSummary") is True
            ) else "non_projected_record"
            parent_targets[f"{reason}:{target_type}"] += 1
    issues = []
    if any(block.get("at") is None for block in blocks):
        issues.append("native_message_timestamp_missing")
    if unsupported:
        issues.append("unsupported_content_blocks_omitted_from_projection")
    if missing_refs:
        issues.append("attached_file_reference_content_unavailable")
    if missing_parents:
        issues.append("native_parent_uuid_target_missing_from_source")
    if non_dialogue.get(TORN_LINE):
        issues.append("torn_nul_line_skipped")
    return dict(
        native_records=len(records),
        dialogue_blocks=len(blocks),
        sidechain_records_excluded=sidechain_excluded,
        meta_records_excluded=meta_excluded,
        compact_summary_records_excluded=compact_excluded,
        non_dialogue_records=dict(non_dialogue),
        attachment_records_by_type=dict(attachment_types),
        native_parent_targets=dict(parent_targets),
        missing_parent_uuids=missing_parents,
        tool_blocks_excluded=omitted_tool_blocks,
        unsupported_content_block_types=dict(unsupported),
        attached_file_texts_included=attached_texts,
        unavailable_attached_file_refs=missing_refs,
        capture_issues=issues,
    )


def claude_code_sessions(
    projects_root: Path | str | None = None,
    *,
    held_out: Callable[[str], bool],
) -> Iterator[dict]:
    """Yield loader-shaped session records, including explicit failures/exclusions.

    Only main session JSONL files directly under each Claude project directory are
    transcript sources. Native ``subagents`` JSONL files are surfaced as excluded
    records; ``tool-results`` payloads are support data, never separate chats.
    """
    if not callable(held_out):
        raise TypeError("held_out_predicate_required")
    root = Path(projects_root) if projects_root is not None else DEFAULT_PROJECTS_ROOT
    if not root.is_dir():
        yield dict(ref="claude_code:container", kind=KIND, source_error="source_unavailable")
        return
    try:
        files = sorted(root.rglob("*.jsonl"))
    except OSError as error:
        yield dict(ref="claude_code:container", kind=KIND, source_error=type(error).__name__)
        return
    for path in files:
        relative = path.relative_to(root)
        ref = "claude_code:" + relative.as_posix()
        if "tool-results" in relative.parts:
            continue
        if "subagents" in relative.parts:
            yield dict(ref=ref, kind=KIND, source_excluded="subagent")
            continue
        if len(relative.parts) != 2:
            yield dict(ref=ref, kind=KIND, source_error="unexpected_nested_transcript")
            continue
        try:
            with path.open("r", encoding="utf-8", newline="") as file:
                raw = file.read()
            records, _ = _parse_records(raw)
            messages = [r for r in records if r.get("type") in ("user", "assistant")]
            if not messages:
                raise ClaudeCodeFormatError("session_has_no_native_dialogue")
            session_ids = {r["sessionId"] for r in messages}
            if len(session_ids) != 1:
                raise ClaudeCodeFormatError("session_id_inconsistent")
            blocks = claude_code_dialogue(raw)
            if not blocks:
                raise ClaudeCodeFormatError("session_has_no_projectable_dialogue")
            first_time = next((block["at"] for block in blocks if block.get("at") is not None), None)
            if first_time is None:
                raise ClaudeCodeFormatError("native_session_reference_time_missing")
            report = _coverage(records, blocks, 0)
            context = (
                f"date: {first_time:%Y-%m-%d}\n"
                f"source: Claude Code session\n"
                f"project: {relative.parts[0]}\n"
                f"projection coverage: {json.dumps(report, sort_keys=True)}"
            )
            yield dict(
                ref=ref,
                raw=raw,
                context=context,
                cleaner=clean_claude_code,
                dialogue=claude_code_dialogue,
                when=first_time,
                kind=KIND,
                untimed="native message timestamp unknown; loader reference is the first timestamped dialogue record",
                held_out=bool(held_out(raw)),
                source_admission_required=True,
                source_coverage=report,
                capture_issues=report["capture_issues"],
            )
        except Exception as error:
            category = error.args[0] if isinstance(error, ClaudeCodeFormatError) and error.args else type(error).__name__
            yield dict(ref=ref, kind=KIND, source_error=str(category))


__all__ = [
    "ClaudeCodeFormatError",
    "claude_code_dialogue",
    "claude_code_sessions",
    "clean_claude_code",
    "render_dialogue",
]
