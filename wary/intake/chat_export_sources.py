"""Shared native message and metadata projection for flat ChatGPT, Claude, Gemini, Muse, Grok, and Antigravity Remote exports."""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.extract import evidence_spans
import sys


from wary.intake import owner

_CORE_PREFIX: dict[str, str] = {
    'ChatGPT': 'chatgpt-native:',
    'Claude': 'claude-web:',
    'Gemini': 'gemini-web:',
    'Muse': 'muse-web:',
    'Grok': 'grok-web:',
    'Antigravity': 'antigravity-remote:',
}


def _extra_sources() -> dict[str, str]:
    try:
        ext = owner.load_optional_extension('chat_export_extra')
    except ImportError:
        return {}
    raw = getattr(ext, 'EXTRA_SOURCES', None) if ext is not None else None
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items() if k and v}
    return {}


def _source_prefixes() -> dict[str, str]:
    merged = dict(_CORE_PREFIX)
    merged.update(_extra_sources())
    return merged


SPEAKER = {'ChatGPT': 'ChatGPT', 'Claude': 'Claude', 'Gemini': 'Gemini', 'Muse': 'Muse', 'Grok': 'Grok', 'Antigravity': 'Antigravity'}
# What a generated file or artifact keeps: where it was and what it was, not its content.
GENERATED = ('kind', 'title', 'mime', 'path', 'file', 'url', 'status', 'error', 'draft_kind', 'action')


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding='utf-8'))


def ref_for(conversation: dict) -> str:
    source = conversation['source']
    prefixes = _source_prefixes()
    if source not in prefixes:
        raise ValueError(f'unsupported chat export source: {source!r}')
    return prefixes[source] + conversation['id']


def extract_messages(chat: dict, inherited: set[str] | None = None) -> list[dict]:
    """Project visible user/assistant messages and attachment markers from one parsed flat chat-export dict."""
    c = chat['conversation']
    inherited_ids = inherited or set()
    prefixes = _source_prefixes()
    if c['source'] not in prefixes:
        raise ValueError(f'unsupported chat export source: {c["source"]!r}')
    assistant = SPEAKER.get(c['source'], c['source'])
    user_speaker = owner.owner_name()
    made = {}
    for a in chat.get('artifacts') or []:
        made.setdefault(a.get('message_index'), []).append({k: a[k] for k in GENERATED if a.get(k) is not None})
    rows = []
    for i, m in enumerate(chat['messages']):
        text = (m.get('text') or '').strip()
        # Attached text the export carries goes into the dialogue, marked so an unattributed paste is never treated
        # as the owner's own claim without explicit source support.
        parts = [text] if text else []
        has_speaker_text = bool(text)
        for position, a in enumerate(m.get('attachments') or []):
            if isinstance(a.get('content'), str) and a['content'].strip():
                evidence_spans.append_attachment(parts, position, a['content'])
        text = '\n\n'.join(parts)
        if m.get('id') in inherited_ids or m.get('role') not in ('user', 'assistant') or not text:
            continue
        created_at = m.get('created_at')
        row = dict(id=m['id'], parent_message_id=m.get('parent'), role=m['role'],
                   speaker=user_speaker if m['role'] == 'user' else assistant, text=text, at=created_at,
                   native_created_at=created_at, time_basis='native message timestamp')
        row['evidence_regions'] = evidence_spans.attachment_regions(parts, has_speaker_text=has_speaker_text)
        # Keep export metadata (model, attachment names/types, generated file refs); attached text stays above.
        if m.get('model'):
            row['native_model'] = m['model']
        if m.get('attachments'):
            row['attachment_refs'] = [dict(filename=a.get('name'), type=a.get('type'),
                                           content_available='content' in a) for a in m['attachments']]
        if made.get(i):
            row['generated_refs'] = made[i]
        rows.append(row)
    return rows


def messages(path: Path, by_id: dict[str, Path]) -> list[dict]:
    """Rows for the historical snapshot writer, whose serialized bytes are already pinned."""
    chat = _load(path)
    c = chat['conversation']
    inherited = set()
    parent = by_id.get(c.get('branch_of') or '')
    if parent is not None:
        inherited = {m['id'] for m in _load(parent)['messages']}
    rows = extract_messages(chat, inherited)
    for row in rows:
        del row['evidence_regions']
    return rows


def conversation(chat: dict) -> dict:
    """The chat's own fields: url, project, custom GPT and account."""
    c = chat['conversation']
    found = {k: c[k] for k in ('url', 'project', 'project_id', 'gizmo_id', 'created_at', 'updated_at') if c.get(k)}
    if isinstance(c.get('org'), dict):
        found['org'] = {k: c['org'][k] for k in ('uuid', 'name') if c['org'].get(k)}
    return found


def dialogue(raw: str) -> list[dict]:
    return [dict(b, at=datetime.fromisoformat(b['at'].replace('Z', '+00:00'))) for b in json.loads(raw)['messages']]


def clean(raw: str) -> str:
    from wary.graph import projector as loader
    return loader.render(dialogue(raw))
