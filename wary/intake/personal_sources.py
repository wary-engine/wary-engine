"""Explicitly admitted personal sessions and exports; an absent manifest is an empty slate.

data/state/personal-sources.json has version 1 and a sources list. Each entry
names path, kind, ref, sha256, approved_by and approved_at (timezone-aware ISO).
Supported kinds cover native Codex, Claude Code, Antigravity, Gemini CLI logs,
tools/chat-export flat JSON files, and official ChatGPT/Claude conversations.json
exports (single conversation or selected via conversation_id).

Only the exact approved bytes are read. A growing session needs explicit
re-admission with a new hash; no standing discovery/admission rule is inherited.
This adapter never scans homes, calls a model, or writes to the graph.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from functools import partial
import base64
import hashlib
import importlib
import io
import json
import math
from pathlib import Path, PurePosixPath
import re
import sys
from uuid import UUID


if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner
from wary.intake.owner import owner_name, relabel_dialogue

ROOT = owner.ROOT
MANIFEST = ROOT / 'data/state/personal-sources.json'


def __getattr__(name: str):
    if name == 'OWNER_NAME':
        return owner.owner_name()
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
SELECTION = 'personal'
KIND_BY_CLI = {
    'codex': 'Codex session',
    'claude-code': 'Claude Code session',
    'antigravity': 'Antigravity session',
    'chat-export': 'Chat export',
    'chatgpt-export': 'ChatGPT data export',
    'claude-export': 'Claude data export',
    'gemini-cli': 'Gemini CLI session',
}
KINDS = tuple(KIND_BY_CLI.values())
UUID_RE = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', re.I)
ENVELOPE = re.compile(r'\A\s*<(task-notification|agent-message|side-sessions-event|system-reminder|command-name|'
                      r'command-message|local-command-stdout|local-command-stderr|cross-session-message|'
                      r'ci-monitor-event|user-prompt-submit-hook)\b')
# A session started by another agent opens with that agent's brief in the user role, without an origin field.
STARTED_BY_AGENT = re.compile(r'\A\s*(<system-reminder>.*?</system-reminder>\s*)?Background \(from the session that '
                              r'started this one\):', re.DOTALL)


_SIBLING_MAP = {
    'load': 'wary.graph.projector',
    'projector': 'wary.graph.projector',
    'case_studies': 'wary.intake.case_studies',
    'chat_export_sources': 'wary.intake.chat_export_sources',
    'claude_code': 'wary.intake.claude_code',
    'evidence_spans': 'wary.extract.evidence_spans',
    'prepare': 'wary.extract.prepare',
}


ZSTD_MAGIC = b'\x28\xb5\x2f\xfd'


@contextmanager
def source_byte_stream(stream, *, path: Path | None = None):
    """Read the uncompressed bytes of a native source from a seekable binary stream."""
    prefix = stream.read(len(ZSTD_MAGIC))
    stream.seek(0)
    if prefix != ZSTD_MAGIC and (path is None or path.suffix.lower() != '.zst'):
        yield stream
        return
    try:
        import zstandard
    except ImportError as exc:
        raise ValueError('zstandard package is required to read .zst compressed sources') from exc
    try:
        with zstandard.ZstdDecompressor().stream_reader(stream, closefd=False) as reader:
            yield reader
    except zstandard.ZstdError as exc:
        raise ValueError(f'failed to decompress .zst source: {exc}') from exc


def decode_source_bytes(content: bytes, *, path: Path | None = None) -> str:
    """Decode UTF-8 source bytes, transparently decompressing Zstandard (.zst) archives."""
    with source_byte_stream(io.BytesIO(content), path=path) as reader:
        return reader.read().decode('utf-8-sig')


def native_path(path: Path) -> Path:
    """Return the source filename underneath an optional compression suffix."""
    return path.with_suffix('') if path.suffix.lower() == '.zst' else path


def _sibling(name: str):
    return importlib.import_module(_SIBLING_MAP[name])


def _parse_native_time(value: object) -> datetime | None:
    """Parse timezone-aware ISO timestamps or finite epoch seconds; never invent missing times."""
    if value is None or value == '':
        return None
    if isinstance(value, bool):
        raise ValueError('personal source timestamp cannot be boolean')
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise ValueError('personal source timestamp is not finite')
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError) as error:
            raise ValueError('personal source epoch timestamp is out of range') from error
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError as error:
            raise ValueError('personal source timestamp is invalid') from error
        if parsed.tzinfo is None:
            raise ValueError('personal source timestamp requires a timezone')
        return parsed
    raise ValueError('personal source timestamp type is invalid')


def _require_id(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or any(ch.isspace() for ch in value.strip()):
        raise ValueError(f'{label} must be a non-empty identifier without whitespace')
    return value.strip()


def _origins(raw: str) -> dict:
    found = {}
    for line in raw.split('\n'):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get('type') == 'user' and 'uuid' in entry and 'origin' in entry:
            found[entry['uuid']] = (entry.get('origin') or {}).get('kind')
    return found


def _entries(manifest: Path, owner: str) -> list[dict]:
    if not manifest.exists():
        return []
    return _validate_entries(json.loads(manifest.read_text(encoding='utf-8')), owner)


def _validate_entries(document: object, owner: str) -> list[dict]:
    """Validate a captured manifest document without reopening it or any source."""
    if not isinstance(document, dict) or document.get('version') != 1 or not isinstance(document.get('sources'), list):
        raise ValueError('personal manifest requires version 1 and a sources list')
    entries = document['sources']
    seen = set()
    native = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError('personal source entry must be an object')
        if any(not isinstance(entry.get(k), str) or not entry[k].strip()
               for k in ('path', 'kind', 'ref', 'sha256', 'approved_by', 'approved_at')):
            raise ValueError('personal source entry is missing a required string field')
        if entry['kind'] not in KINDS or not re.fullmatch('[0-9a-f]{64}', entry['sha256']):
            raise ValueError('personal source kind or approved SHA-256 is invalid')
        if entry['approved_by'] != owner:
            raise ValueError('personal source approval must name this installation owner')
        if 'screen_review' in entry:
            _require_id(entry.get('native_session_id'), 'reviewed native session id')
            validate_screen_review(entry['screen_review'], entry)
        if 'conversation_id' in entry and entry['conversation_id'] is not None:
            _require_id(entry['conversation_id'], 'personal source conversation_id')
        stamp = datetime.fromisoformat(entry['approved_at'].replace('Z', '+00:00'))
        if stamp.tzinfo is None:
            raise ValueError('personal source approval needs a timezone')
        if entry['ref'] in seen:
            raise ValueError('duplicate personal source reference')
        seen.add(entry['ref'])
        if entry.get('native_session_id'):
            key = native_key(entry['ref'], entry['native_session_id'])
            if key in native:
                raise ValueError('overlapping native conversation admissions; review the alternate references')
            native.add(key)
    return entries


def native_key(ref, session):
    prefix = ref.partition(':')[0]
    family = {'chatgpt-export': 'chatgpt-native', 'claude-export': 'claude-web'}.get(prefix, prefix)
    return family, session


def _export_conv_id(conv: object, *, kind: str, require_shape: bool = True) -> str:
    if not isinstance(conv, dict):
        raise ValueError(f'{kind} entry must be an object')
    if kind == 'ChatGPT data export':
        if require_shape:
            mapping = conv.get('mapping')
            current_node = conv.get('current_node')
            if not isinstance(mapping, dict) or not isinstance(current_node, str) or current_node not in mapping:
                raise ValueError('ChatGPT data export requires mapping dict and valid current_node')
        raw_id = conv.get('id') or conv.get('conversation_id')
        return _require_id(raw_id, 'ChatGPT data export conversation id')
    if kind == 'Claude data export':
        if require_shape and not isinstance(conv.get('chat_messages'), list):
            raise ValueError('Claude data export requires chat_messages list')
        return _require_id(conv.get('uuid'), 'Claude data export conversation uuid')
    raise ValueError(f'unsupported export kind: {kind}')


def _select_export_conversation(raw: str, *, kind: str, conversation_id: str | None = None) -> tuple[str, dict]:
    parsed = json.loads(raw)
    if isinstance(parsed, dict):
        cid = _export_conv_id(parsed, kind=kind, require_shape=True)
        if conversation_id is not None and cid != conversation_id:
            raise ValueError(f'conversation {conversation_id!r} not found in export')
        return cid, parsed
    if isinstance(parsed, list):
        if not parsed:
            raise ValueError('export contains no conversations')
        if conversation_id is None:
            if len(parsed) != 1:
                raise ValueError('multi-conversation export requires --conversation-id')
            return _export_conv_id(parsed[0], kind=kind, require_shape=True), parsed[0]
        matches = []
        for item in parsed:
            if not isinstance(item, dict):
                continue
            cand = (item.get('id') or item.get('conversation_id')) if kind == 'ChatGPT data export' else item.get('uuid')
            if isinstance(cand, str) and cand.strip() == conversation_id:
                matches.append(item)
        if not matches:
            raise ValueError(f'conversation {conversation_id!r} not found in export')
        if len(matches) > 1:
            raise ValueError(f'duplicate conversation {conversation_id!r} in export')
        return _export_conv_id(matches[0], kind=kind, require_shape=True), matches[0]
    raise ValueError('export JSON root must be a conversation object or list')


def _antigravity_dialogue(raw: str) -> list[dict]:
    found_step = False
    for line in raw.splitlines():
        if not line.strip():
            continue
        step = json.loads(line)
        if isinstance(step, dict) and 'step_index' in step:
            found_step = True
            break
    if not found_step:
        raise ValueError('Antigravity session requires transcript_full.jsonl step records')
    _, ag_rows, is_headless, is_subagent = _sibling('case_studies').antigravity_dialogue(raw)
    if is_headless or is_subagent:
        raise ValueError('personal Antigravity source is a subagent or headless extractor session')
    return [dict(r, at=_parse_native_time(r.get('at'))) for r in ag_rows]


def _chat_export_dialogue(raw: str) -> list[dict]:
    chat = json.loads(raw)
    if (not isinstance(chat, dict) or not isinstance(chat.get('conversation'), dict)
            or not isinstance(chat.get('messages'), list)):
        raise ValueError('Chat export must be a JSON object with conversation and messages')
    rows = _sibling('chat_export_sources').extract_messages(chat)
    return [dict(r, at=_parse_native_time(r.get('at'))) for r in rows]


def _chatgpt_export_dialogue(raw: str, *, session: str) -> list[dict]:
    _, conv = _select_export_conversation(raw, kind='ChatGPT data export', conversation_id=session)
    mapping, cur = conv['mapping'], conv['current_node']
    chain = []
    visited = set()
    while cur is not None:
        if cur in visited:
            raise ValueError('ChatGPT data export mapping contains a parent cycle')
        visited.add(cur)
        node = mapping.get(cur)
        if node is None:
            break
        if not isinstance(node, dict):
            raise ValueError('ChatGPT data export mapping node must be an object')
        chain.append(node)
        cur = node.get('parent')
    chain.reverse()

    rows = []
    for node in chain:
        msg = node.get('message')
        if not isinstance(msg, dict):
            continue
        meta = msg.get('metadata') if isinstance(msg.get('metadata'), dict) else {}
        if meta.get('is_visually_hidden_from_conversation'):
            continue
        sdk = meta.get('chatgpt_sdk')
        if isinstance(sdk, str):
            try:
                sdk = json.loads(sdk)
            except ValueError:
                sdk = None
        if isinstance(sdk, dict) and sdk.get('is_custom_agent'):
            continue
        author = msg.get('author') if isinstance(msg.get('author'), dict) else {}
        role = author.get('role')
        if role not in ('user', 'assistant'):
            continue
        content = msg.get('content') if isinstance(msg.get('content'), dict) else {}
        ctype = content.get('content_type')
        if ctype is not None and ctype not in ('text', 'multimodal_text'):
            continue
        if isinstance(content.get('parts'), list):
            text = '\n\n'.join(p for p in content['parts'] if isinstance(p, str))
        elif isinstance(content.get('text'), str):
            text = content['text']
        else:
            text = ''
        atts = [a for a in (meta.get('attachments') or []) if isinstance(a, dict)]
        attachment_refs = [
            dict(filename=a.get('name'), type=a.get('mime_type') or a.get('mimeType'),
                 id=a.get('id'), content_available=False)
            for a in atts
        ]
        cleaned_text = text.strip()
        if not cleaned_text:
            if attachment_refs:
                names = ', '.join(a.get('filename') or 'unnamed' for a in attachment_refs)
                cleaned_text = f'[Attached file reference: {names}; contents not embedded]'
            else:
                continue
        nid = node.get('id') or msg.get('id')
        ctime = msg.get('create_time')
        row = dict(
            id=nid,
            native_node_id=nid,
            parent_message_id=node.get('parent'),
            role=role,
            text=cleaned_text,
            evidence_regions=[] if text.strip() else [dict(start=0, end=len(cleaned_text), origin='placeholder')],
            at=_parse_native_time(ctime),
            native_created_at=ctime,
            time_basis='native create_time',
        )
        if role == 'assistant':
            row['speaker'] = 'ChatGPT'
        if meta.get('model_slug'):
            row['native_model'] = meta['model_slug']
        if attachment_refs:
            row['attachment_refs'] = attachment_refs
        rows.append(row)
    return rows


def _claude_export_dialogue(raw: str, *, session: str) -> list[dict]:
    spans = _sibling('evidence_spans')
    _, conv = _select_export_conversation(raw, kind='Claude data export', conversation_id=session)
    rows = []
    for m in conv['chat_messages']:
        if not isinstance(m, dict):
            raise ValueError('Claude data export message must be an object')
        sender = m.get('sender')
        if sender == 'human':
            role = 'user'
        elif sender == 'assistant':
            role = 'assistant'
        else:
            continue
        content = m.get('content')
        if isinstance(content, list):
            text_parts = [
                b['text'] for b in content
                if isinstance(b, dict) and b.get('type') == 'text' and isinstance(b.get('text'), str)
            ]
            base_text = '\n\n'.join(p for p in text_parts if p)
            if not base_text.strip() and isinstance(m.get('text'), str):
                base_text = m['text']
        elif isinstance(content, str):
            base_text = content
        else:
            base_text = m.get('text') if isinstance(m.get('text'), str) else ''

        parts = [base_text.strip()] if base_text.strip() else []
        attachment_refs = []
        for position, att in enumerate(m.get('attachments') or []):
            if not isinstance(att, dict):
                continue
            extracted = att.get('extracted_content')
            has_text = isinstance(extracted, str) and bool(extracted.strip())
            attachment_refs.append(dict(
                filename=att.get('file_name') or att.get('name'),
                type=att.get('file_type') or att.get('type'),
                content_available=has_text,
            ))
            if has_text:
                spans.append_attachment(parts, position, extracted)
        for file_ref in m.get('files') or []:
            if isinstance(file_ref, dict):
                attachment_refs.append(dict(
                    filename=file_ref.get('file_name') or file_ref.get('name'),
                    type=file_ref.get('file_kind') or file_ref.get('type'),
                    id=file_ref.get('file_uuid') or file_ref.get('id'),
                    content_available=False,
                ))
        text = '\n\n'.join(parts)
        regions = spans.attachment_regions(parts, has_speaker_text=bool(base_text.strip()))
        if not text.strip():
            if attachment_refs:
                names = ', '.join(a.get('filename') or 'unnamed' for a in attachment_refs)
                text = f'[Attached file reference: {names}; contents not embedded]'
                regions = [dict(start=0, end=len(text), origin='placeholder')]
            else:
                continue
        ctime = m.get('created_at')
        row = dict(
            id=m.get('uuid'),
            native_node_id=m.get('uuid'),
            parent_message_id=m.get('parent_message_uuid'),
            role=role,
            text=text,
            at=_parse_native_time(ctime),
            native_created_at=ctime,
            native_sender=sender,
            evidence_regions=regions,
            time_basis='native message timestamp',
        )
        if role == 'assistant':
            row['speaker'] = 'Claude'
        if attachment_refs:
            row['attachment_refs'] = attachment_refs
        rows.append(row)
    return rows


def _gemini_cli_dialogue(raw: str) -> list[dict]:
    doc = json.loads(raw)
    if not isinstance(doc, dict) or not isinstance(doc.get('messages'), list):
        raise ValueError('Gemini CLI session must be a JSON object with a messages list')
    rows = []
    for m in doc['messages']:
        if not isinstance(m, dict):
            raise ValueError('Gemini CLI message must be an object')
        mtype = m.get('type')
        if mtype == 'user':
            role = 'user'
        elif mtype == 'gemini':
            role = 'assistant'
        else:
            continue
        content = m.get('content')
        if isinstance(content, str):
            text = content.strip()
        elif isinstance(content, list):
            parts = []
            for part in content:
                if isinstance(part, str) and part.strip():
                    parts.append(part.strip())
                elif isinstance(part, dict) and isinstance(part.get('text'), str) and part['text'].strip():
                    parts.append(part['text'].strip())
            text = '\n\n'.join(parts)
        else:
            text = ''
        if not text:
            continue
        ts = m.get('timestamp')
        row = dict(
            id=m.get('id'),
            role=role,
            text=text,
            at=_parse_native_time(ts),
            native_created_at=ts,
            time_basis='native message timestamp',
        )
        if role == 'assistant':
            row['speaker'] = 'Gemini'
        if m.get('model'):
            row['native_model'] = m['model']
        rows.append(row)
    return rows


def _dialogue(raw: str, *, kind: str, session: str) -> list[dict]:
    # Reuse the same native projections and non-human envelope filters as live
    # ingestion, without reading any historical source selection or another file.
    origins = {}
    if kind == 'Codex session':
        rows = _sibling('load').codex_dialogue(raw)
    elif kind == 'Claude Code session':
        rows = [row for row in _sibling('claude_code').claude_code_dialogue(raw) if row.get('session_id') == session]
        origins = _origins(raw)
    elif kind == 'Antigravity session':
        rows = _antigravity_dialogue(raw)
    elif kind == 'Chat export':
        rows = _chat_export_dialogue(raw)
    elif kind == 'ChatGPT data export':
        rows = _chatgpt_export_dialogue(raw, session=session)
    elif kind == 'Claude data export':
        rows = _claude_export_dialogue(raw, session=session)
    elif kind == 'Gemini CLI session':
        rows = _gemini_cli_dialogue(raw)
    else:
        raise ValueError(f'unsupported personal source kind: {kind!r}')

    kept = []
    for row in rows:
        if row['role'] == 'user':
            origin = origins.get(row.get('id'))
            if (origin is not None and origin != 'human') or (origin is None and (
                    ENVELOPE.match(row['text']) or STARTED_BY_AGENT.match(row['text']))):
                continue
        if row.get('at') is None or not isinstance(row.get('id'), str) or not row['id'].strip():
            raise ValueError('personal source requires native message identity and time')
        kept.append(row)
    return relabel_dialogue(kept)


def _clean(raw: str, *, kind: str, session: str) -> str:
    return '\n\n'.join(f"{row['speaker']}: {row['text']}" for row in _dialogue(raw, kind=kind, session=session))


def default_ref(kind: str, path: Path, *, raw: str | None = None, conversation_id: str | None = None) -> str:
    """Derive the canonical native reference when --ref is omitted."""
    if kind == 'Codex session':
        try:
            relative = path.relative_to((Path.home() / '.codex/sessions').resolve())
        except ValueError:
            raise ValueError('a copied Codex session needs --ref codex:<original-relative-log-path>') from None
        return 'codex:' + relative.as_posix()
    if kind == 'Claude Code session':
        return 'claude-code:' + native_path(path).stem
    if kind == 'Antigravity session':
        path = native_path(path)
        parts = path.parts
        if (len(parts) >= 4 and parts[-3:-1] == ('.system_generated', 'logs')
                and path.name.lower().startswith('transcript') and path.suffix.lower() == '.jsonl'
                and UUID_RE.fullmatch(parts[-4])):
            return 'antigravity:' + parts[-4].lower()
        if len(parts) >= 3 and parts[-3] == 'brain' and UUID_RE.fullmatch(parts[-2]):
            return 'antigravity:' + parts[-2].lower()
        if path.suffix.lower() in ('.jsonl', '.json') and UUID_RE.fullmatch(path.stem):
            return 'antigravity:' + path.stem.lower()
        raise ValueError('a copied Antigravity session without a native session UUID in its layout '
                         'needs --ref antigravity:<uuid>')
    if kind == 'Chat export':
        chat = json.loads(raw or '')
        if not isinstance(chat, dict) or not isinstance(chat.get('conversation'), dict):
            raise ValueError('Chat export JSON requires a conversation object')
        return _sibling('chat_export_sources').ref_for(chat['conversation'])
    if kind in ('ChatGPT data export', 'Claude data export'):
        cid, _ = _select_export_conversation(raw or '', kind=kind, conversation_id=conversation_id)
        prefix = 'chatgpt-export' if kind == 'ChatGPT data export' else 'claude-export'
        return f'{prefix}:{cid}'
    if kind == 'Gemini CLI session':
        doc = json.loads(raw or '')
        if not isinstance(doc, dict):
            raise ValueError('Gemini CLI session must be a JSON object')
        sid = _require_id(doc.get('sessionId'), 'Gemini CLI sessionId')
        return f'gemini-cli:{sid}'
    raise ValueError(f'unsupported personal source kind: {kind!r}')


def codex_non_human_reason(meta: dict) -> str | None:
    """Return the exclusion reason if Codex session_meta indicates a non-human thread."""
    if not isinstance(meta, dict):
        return None
    if meta.get('parent_thread_id'):
        return 'spawned agent conversation'
    if meta.get('thread_source') in {'guardian_review', 'onboarding_checklist'}:
        return 'guardian or onboarding conversation'
    if meta.get('originator') == 'codex_exec' or meta.get('source') == 'exec':
        return 'headless codex exec conversation'
    return None


def _session(raw: str, entry: dict, path: Path) -> str:
    kind = entry['kind']
    if kind == 'Codex session':
        meta = _sibling('load').codex_meta(raw)
        session = str(UUID(meta['id']))
        reason = codex_non_human_reason(meta)
        if reason:
            raise ValueError(f'personal source is a non-human or subagent session ({reason})')
        prefix, _, relative = entry['ref'].partition(':')
        relative_path = PurePosixPath(relative)
        if (prefix != 'codex' or not relative or relative_path.is_absolute() or '..' in relative_path.parts
                or relative_path.name != path.name or session not in relative_path.name):
            raise ValueError('personal Codex reference must retain its native relative log path')
        return session
    if kind == 'Claude Code session':
        prefix, _, session = entry['ref'].partition(':')
        session = str(UUID(session))
        if prefix != 'claude-code' or session != native_path(path).stem:
            raise ValueError('personal Claude reference must match its native session UUID')
        return session
    if kind == 'Antigravity session':
        prefix, _, session = entry['ref'].partition(':')
        session = str(UUID(session))
        if prefix != 'antigravity':
            raise ValueError('personal Antigravity reference must be antigravity:<uuid>')
        _antigravity_dialogue(raw)
        return session
    if kind == 'Chat export':
        chat = json.loads(raw)
        if (not isinstance(chat, dict) or not isinstance(chat.get('conversation'), dict)
                or not isinstance(chat.get('messages'), list)):
            raise ValueError('Chat export must be a JSON object with conversation and messages')
        conv = chat['conversation']
        cid = _require_id(conv.get('id'), 'Chat export conversation id')
        expected_ref = _sibling('chat_export_sources').ref_for(conv)
        if entry['ref'] != expected_ref:
            raise ValueError('personal Chat export reference must match conversation source and id')
        return cid
    if kind in ('ChatGPT data export', 'Claude data export'):
        expected_prefix = 'chatgpt-export' if kind == 'ChatGPT data export' else 'claude-export'
        prefix, _, ref_id = entry['ref'].partition(':')
        if prefix != expected_prefix or not ref_id:
            raise ValueError(f'personal {kind} reference must be {expected_prefix}:<id>')
        wanted = entry.get('conversation_id') or ref_id
        if wanted != ref_id:
            raise ValueError(f'personal {kind} reference must match conversation_id')
        cid, _ = _select_export_conversation(raw, kind=kind, conversation_id=wanted)
        return cid
    if kind == 'Gemini CLI session':
        doc = json.loads(raw)
        if not isinstance(doc, dict) or not isinstance(doc.get('messages'), list):
            raise ValueError('Gemini CLI session must be a JSON object with a messages list')
        sid = _require_id(doc.get('sessionId'), 'Gemini CLI sessionId')
        if entry['ref'] != f'gemini-cli:{sid}':
            raise ValueError('personal Gemini CLI reference must match native sessionId')
        return sid
    raise ValueError(f'unsupported personal source kind: {kind!r}')


def _title(raw: str, *, kind: str, session: str, default: str) -> str:
    if kind == 'Antigravity session':
        return session
    try:
        if kind == 'Chat export':
            conv = json.loads(raw).get('conversation') or {}
            return str(conv.get('title') or '').strip() or default
        if kind == 'ChatGPT data export':
            _, conv = _select_export_conversation(raw, kind=kind, conversation_id=session)
            return str(conv.get('title') or '').strip() or default
        if kind == 'Claude data export':
            _, conv = _select_export_conversation(raw, kind=kind, conversation_id=session)
            return str(conv.get('name') or conv.get('title') or '').strip() or default
    except (ValueError, KeyError, TypeError):
        pass
    return default


class SourceHashMismatch(ValueError):
    """The available source bytes no longer match the approved version."""


def validate_screen_review(receipt: object, entry: dict) -> tuple[bytes, dict]:
    """Validate operator-owned review storage, never a source-supplied grant.

    Exact occurrence/ruleset checks belong to scrub's shared evaluator. Keeping
    the proposal bytes inside the admission makes review revocation participate
    in the existing manifest update and cache-invalidation boundary.
    """
    if not isinstance(receipt, dict) or set(receipt) != {
            'contract', 'proposal_base64', 'proposal_sha256', 'approval'}:
        raise ValueError('invalid source screen review receipt')
    if receipt['contract'] != 'source-screen-review-receipt-v1':
        raise ValueError('unknown source screen review receipt')
    if not isinstance(receipt['proposal_base64'], str):
        raise ValueError('source screen review proposal encoding is invalid')
    try:
        proposal_bytes = base64.b64decode(receipt['proposal_base64'], validate=True)
        proposal = json.loads(proposal_bytes)
    except (ValueError, TypeError, UnicodeError) as error:
        raise ValueError('source screen review proposal is invalid') from error
    pin = receipt['proposal_sha256']
    if (not isinstance(pin, str) or not re.fullmatch('[0-9a-f]{64}', pin)
            or hashlib.sha256(proposal_bytes).hexdigest() != pin):
        raise ValueError('source screen review proposal hash mismatch')
    if not isinstance(proposal, dict) or any(proposal.get(key) != entry.get(other) for key, other in (
            ('source_ref', 'ref'), ('source_kind', 'kind'),
            ('source_sha256', 'sha256'), ('native_session_id', 'native_session_id'))):
        raise ValueError('source screen review identity differs from admission')
    approval = receipt['approval']
    if (not isinstance(approval, dict) or approval.get('approved_by') != entry['approved_by']
            or approval.get('proposal_sha256') != pin
            or not isinstance(approval.get('native_reference'), str)
            or not approval['native_reference'].strip()):
        raise ValueError('source screen review lacks owner approval')
    stamp = _parse_native_time(approval.get('approved_at'))
    if stamp is None:
        raise ValueError('source screen review approval time is missing')
    return proposal_bytes, proposal


def screen_review_context(item: dict, *, manifest: Path | None = None):
    """Resolve a review from this installation's admissions, not item metadata.

    Peers and derived artifacts may copy arbitrary fields. Neither those fields
    nor an incoming screen_passed label can install a local exception.
    """
    admission = item.get('source_admission')
    if not isinstance(admission, dict) or admission.get('selection') != SELECTION:
        return None
    entry = next((e for e in _entries(MANIFEST if manifest is None else manifest, owner_name())
                  if e['ref'] == item.get('ref') and not e.get('withdrawn_at')), None)
    if entry is None or 'screen_review' not in entry:
        return None
    if (entry['sha256'] != item.get('source_sha256')
            or entry['sha256'] != admission.get('source_sha256')
            or entry['kind'] != item.get('kind')
            or entry.get('native_session_id') != admission.get('native_session_id')):
        raise ValueError('source screen review item differs from local admission')
    proposal_bytes, _ = validate_screen_review(entry['screen_review'], entry)
    path = Path(entry['path'])
    if not path.is_absolute():
        path = ROOT / path
    content = _read_admitted_bytes(path, entry['sha256'])
    raw = decode_source_bytes(content, path=path)
    if _session(raw, entry, path) != entry['native_session_id']:
        raise ValueError('source screen review native identity differs')
    from wary.intake.scrub import ReviewedCaptureContext
    return ReviewedCaptureContext(
        proposal_bytes=proposal_bytes, proposal_sha256=entry['screen_review']['proposal_sha256'],
        source_bytes=content, source_ref=entry['ref'], source_kind=entry['kind'],
        native_session_id=entry['native_session_id'], approval=entry['screen_review']['approval'])


def _read_admitted_bytes(path: Path, expected_sha256: str) -> bytes:
    """Read exact SHA-256-pinned bytes for an admitted source.

    Checks the native path first. If an active session grew after admission (for
    example, self-capture appending tool calls between prepare and commit), an
    explicit per-run WARY_SOURCE_SNAPSHOT file may supply the frozen bytes only
    when its SHA-256 matches the admitted manifest hash bit-for-bit.
    """
    primary_err: OSError | None = None
    try:
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() == expected_sha256:
            return content
    except OSError as exc:
        primary_err = exc
    snap_raw = (owner.env('SOURCE_SNAPSHOT') or '').strip()
    if snap_raw:
        snap_path = Path(snap_raw)
        try:
            if snap_path.is_file():
                snap_bytes = snap_path.read_bytes()
                if hashlib.sha256(snap_bytes).hexdigest() == expected_sha256:
                    return snap_bytes
        except OSError:
            pass
    if primary_err is not None:
        raise primary_err
    raise SourceHashMismatch('approved source hash mismatch; explicit re-admission required')


def sources(refs=None, *, manifest: Path | None = None, owner: str | None = None):
    """Yield only explicit admissions, or surfaced refusals; never discover sources."""
    try:
        entries = _entries(MANIFEST if manifest is None else Path(manifest), owner_name() if owner is None else owner)
    except (OSError, ValueError, TypeError, KeyError) as error:
        yield dict(ref='personal:manifest', kind='personal source manifest',
                   source_error=str(error)[:300], source_error_category=type(error).__name__)
        return
    wanted = None if refs is None else set(refs)
    for entry in entries:
        if wanted is not None and entry['ref'] not in wanted:
            continue
        if entry.get('withdrawn_at'):
            if wanted:
                yield dict(ref=entry['ref'], kind=entry['kind'], source_error='admission withdrawn by owner',
                           source_error_category='admission_withdrawn')
            continue
        try:
            path = Path(entry['path'])
            if not path.is_absolute():
                path = ROOT / path
            content = _read_admitted_bytes(path, entry['sha256'])
            raw = decode_source_bytes(content, path=path)
            session = _session(raw, entry, path)
            if entry.get('native_session_id', session) != session:
                raise ValueError('admitted native identity differs from the source')
            if entry['kind'] in ('ChatGPT data export', 'Claude data export') and raw.lstrip().startswith('['):
                # The admission covers the original file. Only this native conversation
                # may reach screening, extraction or projection.
                _, conversation = _select_export_conversation(raw, kind=entry['kind'], conversation_id=session)
                raw = json.dumps(conversation, ensure_ascii=False)
            rows = _dialogue(raw, kind=entry['kind'], session=session)
            if not rows or not any(row['role'] == 'user' for row in rows):
                raise ValueError('personal source has no human dialogue with native identity and time')
            recurring = entry.get('recurring_admission')
            admission = dict(actor=entry['approved_by'], date=entry['approved_at'], selection=SELECTION,
                             basis='explicit approval of exact source bytes', native_path=str(path),
                             source_sha256=entry['sha256'], native_session_id=session)
            admission_description = 'explicit personal source admission'
            if isinstance(recurring, dict):
                origin = recurring.get('native_path')
                if not isinstance(origin, str) or not Path(origin).is_absolute():
                    raise ValueError('recurring source admission requires an absolute native origin')
                admission.update(native_path=origin, snapshot_path=str(path),
                                 basis='explicit recurring folder approval; exact captured bytes pinned',
                                 scope=recurring.get('scope'), captured_at=recurring.get('captured_at'))
                admission_description = 'explicit recurring folder admission; exact captured bytes pinned'
            if 'screen_review' in entry:
                _, proposal = validate_screen_review(entry['screen_review'], entry)
                origin = proposal.get('native_path')
                if not isinstance(origin, str) or not Path(origin).is_absolute():
                    raise ValueError('reviewed source requires its absolute native origin')
                admission.update(native_path=origin, snapshot_path=str(path),
                                 screen_review=dict(entry['screen_review']['approval']))
                admission_description += '; exact raw-tool occurrences reviewed separately'
            yield dict(ref=entry['ref'], raw=raw, kind=entry['kind'],
                       title=_title(raw, kind=entry['kind'], session=session, default=path.stem),
                       when=rows[0]['at'], untimed='native message time required',
                       cleaner=partial(_clean, kind=entry['kind'], session=session),
                       dialogue=partial(_dialogue, kind=entry['kind'], session=session),
                       context=f"source: {entry['kind']} {path.name}\n{admission_description}; SHA-256 {entry['sha256']}",
                       held_out=False, source_admission_required=False, holdout_review_required=False,
                       provider_contract_verified=True, source_sha256=entry['sha256'], accepted_coverage_gaps=[],
                       source_admission=admission)
        except (OSError, UnicodeError, ValueError, TypeError, KeyError) as error:
            yield dict(ref=entry['ref'], kind=entry['kind'], source_error=str(error)[:300],
                       source_error_category=type(error).__name__)
