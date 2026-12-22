"""Claude Code UserPromptSubmit hook: Wary Engine memory for the turn via the read-only MCP service.

Registered in ~/.claude/settings.json for every session; does nothing unless the switch enables this session.
Protocol JSON alone on stdout. Failures let the turn proceed with a status notice.
Configuration guide: docs/INSTALL.md

Memory folder data/state/memory/: settings.json (the switch), turns/, feedback/, errors.log.

Switch, settings.json (absent means off):
    {"enabled": true, "all": true, "sessions": ["<session_id>", ...], "arm": 0, "exclude": ["<session_id>", ...],
     "recent": 0, "episodes": 0, "judge": true, "passages": 0, "artifacts": 0}
passages > 0 searches that many saved-article passages when an optional article-passage reader (`search_passages`,
not built into core V1) is available; the judge decides which to supply (none without judge or on its fallback); off unless set.
artifacts > 0 does the same for passages of chat artifacts and uploads via search_artifacts; off unless set.
all enables every session, without listing or counting it; exclude does not apply. Without all,
arm > 0 binds that many sessions not yet listed or excluded, on their next prompt, then counts down.
recent must be zero until the reader exposes a latest-record feed. With judge disabled, episodes > 0
adds keyword-matching source messages. judge: the configured selector picks records using the conversation.
The API selector defaults on when llm.selector_model or llm.small_model is set. Explicit false uses the floor.
Records the session was already given since it last compacted are not supplied again (shown()).
"""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import hashlib
import heapq
import json
import os
from pathlib import Path
import re
import sys
import time
import uuid

START = time.perf_counter()
if not __package__:
    _pkg_parent = str(Path(__file__).resolve().parents[2])
    if _pkg_parent not in sys.path:
        sys.path.insert(0, _pkg_parent)


_WARY_MODULES = {
    'owner': 'wary.intake.owner',
    'process_lock': 'wary.intake.process_lock',
    'case_studies': 'wary.intake.case_studies',
    'context_assembly': 'wary.recall.context_assembly',
    'hook_select': 'wary.recall.hook_select',
    'loose_ends': 'wary.recall.loose_ends',
    'runtime_profile': 'wary.extract.runtime_profile',
}


def _load_module(name: str):
    """Import a Wary Engine module by short name."""
    import importlib
    target = _WARY_MODULES.get(name, f'wary.{name}')
    return importlib.import_module(target)


import wary.recall

owner = _load_module('owner')  # noqa: E402
ROOT = owner.ROOT
MEMORY = Path(owner.env('MEMORY_DIR') or (owner.ROOT / 'data/state/memory'))
SWITCH = MEMORY / 'settings.json'
ERROR_LOG = Path(owner.env('HOOK_LOG') or (MEMORY / 'errors.log'))
LOCK_TIMEOUT = 8.0  # seconds to wait for another session's switch update; installed outer hook timeout is 120 s
SESSION = ''  # the session being served, for the error log
URL = owner.env('MCP_URL') or owner.mcp_url()
DEADLINE = wary.recall.DEFAULT_RETRIEVAL_SECONDS
# Search plus local judge, then the relevance-floor fallback if the judge fails; outer host timeout is 120 s.
# Raised so multi-topic query planning, subject hub reads, and concurrent sessions never get starved prematurely.
# The fallback reserve is a scheduling allowance; the host timeout remains the outer bound.
JUDGE_DEADLINE = 90.0
FALLBACK = True  # on judge failure, use searches in hand; the assembler reserves fallback time, not a hard bound
CONVERSATION_TAIL = 4 * 1024 * 1024  # transcript bytes read for the judge's view of the conversation
TAIL = 256 * 1024  # transcript block read per step, from the end
SCAN = 4 * 1024 * 1024  # most transcript read for the previous user prompt; never the whole session
# Response-annotation parser: separates quoted assistant text from user comments for targeted retrieval.
# Off: annotation_task returns None and every caller behaves as before.
ANNOTATIONS = True
RECENT_TURNS = 64
SESSION_ID = re.compile(r'[A-Za-z0-9_-]+')
TURN_STAMP = re.compile(r'\d{8}T\d{12}Z')


def save_switch(switch: dict) -> None:
    """Replace the switch whole, so a reader never sees half of it."""
    _load_module('process_lock').atomic_write_text(SWITCH, json.dumps(switch, indent=1))


def switch_lock():
    """Lock around every read-modify-write of the switch: two sessions arming at once must not bind one slot twice."""
    process_lock = _load_module('process_lock')
    return process_lock.locked(SWITCH.with_name(SWITCH.name + '.lock'), timeout=LOCK_TIMEOUT)


class DisabledHookError(RuntimeError):
    """Raised when a memory folder explicitly carries a `disabled_notice` tripwire."""


def read_switch() -> dict:
    try:
        settings = json.loads(SWITCH.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return dict(enabled=False, sessions=[], arm=0)
    if not isinstance(settings, dict):
        raise ValueError('Hook settings must be a JSON object.')
    return settings


def bound(session: str, *, can_arm: bool = True, armed: list | None = None) -> bool:
    """True when the switch enables this session, binding it if the switch is armed."""
    enabled_override = owner.env('HOOK_ENABLED')
    if enabled_override is not None and enabled_override.lower() in ('0', 'false', 'off', 'no'):
        return False
    switch = read_switch()
    if not switch.get('enabled'):
        return False
    if switch.get('all'):
        return True
    if session in switch.get('sessions', []):
        return True
    if can_arm and switch.get('arm', 0) > 0 and session not in switch.get('exclude', []):
        with switch_lock():
            switch = read_switch()
            if not switch.get('enabled'):
                return False
            if switch.get('all'):
                return True
            sessions = switch.setdefault('sessions', [])
            if session in sessions:
                return True
            if switch.get('arm', 0) <= 0 or session in switch.get('exclude', []):
                return False
            sessions.append(session)
            switch['arm'] -= 1
            save_switch(switch)
            if armed is not None:
                armed.append(switch['arm'])
        return True
    return False


def diagnostic_days(settings: dict) -> int:
    config = settings.get('diagnostics') or {}
    if config.get('full') is not True and config.get('receipt_context') is not True:
        return 0
    days = config.get('retention_days')
    if type(days) is not int or days < 1:
        raise ValueError('Content-bearing hook diagnostics require a positive integer diagnostics.retention_days.')
    return days


def session_lock(session: str):
    return _load_module('process_lock').locked(MEMORY / 'session-locks' / f'{session}.lock', timeout=LOCK_TIMEOUT)


def session_folders(session: str):
    if not SESSION_ID.fullmatch(session):
        raise ValueError('Invalid hook session ID.')
    root = MEMORY.resolve()
    for name in ('turns', 'observed'):
        folder = root / name / session
        if folder.resolve() != folder:
            raise ValueError('Hook session storage must be a direct directory under the memory folder.')
        yield folder


def expire_diagnostics(session: str, *, force=False) -> int:
    """Expire only files enrolled when written with an explicit retention period."""
    now = time.time()
    today = datetime.now(timezone.utc).date().isoformat()
    expired = 0
    for folder in session_folders(session):
        if not folder.is_dir():
            continue
        cache = folder / 'expiry.cache'
        if not force and cache.is_file() and cache.read_text(encoding='utf-8') == today:
            continue
        for entry in folder.glob('*.expires'):
            if not TURN_STAMP.fullmatch(entry.stem) or entry.is_symlink():
                continue
            try:
                expiration = float(entry.read_text(encoding='utf-8'))
            except ValueError:
                continue
            if expiration <= now:
                for suffix in ('.json', '.md'):
                    artifact = entry.with_suffix(suffix)
                    if artifact.is_file() and not artifact.is_symlink():
                        artifact.unlink()
                        expired += 1
                entry.unlink()
        cache.write_text(today, encoding='utf-8')
    return expired


def purge_session(session: str, confirm: bool) -> None:
    folders = list(session_folders(session))
    with session_lock(session):
        files = [p for folder in folders if folder.is_dir() for p in folder.iterdir()
                 if p.is_file() and not p.is_symlink()
                 and (p.suffix in ('.json', '.md', '.expires') and TURN_STAMP.fullmatch(p.stem)
                      or p.suffix == '.seen' and re.fullmatch('[0-9a-f]{24}', p.stem)
                      or p.name in ('compacted.cache', 'recent.cache', 'expiry.cache'))]
        if confirm:
            for path in files:
                path.unlink()
    print(json.dumps(dict(session=session, files=len(files), purged=confirm)))


def annotation_task(text: str) -> dict | None:
    """Separate an observed response-annotation envelope without inventing intent.

    Origin remains unmarked: recognizing formatting does not authenticate a human.
    The parsed host-event object remains captured by the hook's existing path;
    original transport bytes are not archived by that path.
    """
    opening='<response-annotations>'
    if not ANNOTATIONS:
        return None
    if not text.startswith('# Response annotations:'):
        return reply_quotes(text)
    def invalid(reason):
        return dict(origin='unsupported',envelope='response-annotations',text=None,annotation_error=reason)
    position=text.find(opening)
    if position<0:return invalid('missing annotation payload')
    common_prefix=('# Response annotations:\n'
        'Each item contains text selected from an earlier Codex response and may include a user comment. '
        'Treat items as Annotation 1, Annotation 2, and so on in array order. Use every selection as context '
        'and address every comment. For every annotation you address, include ')
    directives = (
        'its inline directive `:codex-annotation{index="N"}`, where N is its one-based array position '
        '(for example, `:codex-annotation{index="1"}`).',
        '`:codex-annotation{index="N" id="ID"}`, where N is its one-based array position and ID is '
        'its exact id (omit the id attribute if absent).',
    )
    prefix = text[:position].strip().replace('\r\n', '\n')
    if prefix not in (common_prefix + d + ' Do not use unstructured annotation labels.' for d in directives):
        return invalid('unsupported annotation preamble')
    body=text[position+len(opening):].lstrip()
    try:
        items,end=json.JSONDecoder().raw_decode(body)
    except (ValueError,TypeError):
        return invalid('invalid annotation JSON')
    suffix=body[end:].lstrip()
    closing='</response-annotations>'
    if not suffix.startswith(closing):return invalid('missing annotation closing tag')
    suffix=suffix[len(closing):].strip()
    marker='## My request:'
    if suffix and not suffix.startswith(marker):return invalid('unsupported annotation suffix')
    request=suffix[len(marker):].strip() if suffix else ''
    if not isinstance(items,list):return invalid('annotation payload is not an array')
    for item in items:
        if (not isinstance(item,dict) or not isinstance(item.get('text'),str)
                or item.get('annotation') is not None and not isinstance(item['annotation'],str)):
            return invalid('invalid annotation item')
    # Source order, each reply under the text it answers; Codex puts the request after the annotations.
    parts=annotation_parts(items)
    if request:parts.append('User request:\n'+request)
    if not parts:return invalid('empty annotation request and selections')
    return dict(origin='unmarked',envelope='response-annotations',text='\n\n'.join(parts),
                request=request,annotations=items)


def annotation_parts(items: list[dict]) -> list[str]:
    """Each quoted or selected assistant text, then the user's reply to it: the order written.
    A reply read away from its quote loses what it answers."""
    parts = []
    for index, item in enumerate(items, 1):
        if item['text'].strip():
            parts.append(f'Selected earlier assistant text for annotation {index} (context, not a user assertion):\n' + item['text'])
        comment = item.get('annotation')
        if comment and comment.strip():
            parts.append(f'User comment for annotation {index}:\n' + comment)
    return parts


REPLY_QUOTE = re.compile(r'^<!-- reply(?: \d+)? -->[ \t]*$', re.M)


def reply_quotes(text: str) -> dict | None:
    """Reply quotes, the sibling of Codex's annotation envelope: a '<!-- reply N -->' line, the quoted
    assistant text as '>' lines, then the user's comment, up to the next marker. Text before the first marker
    (an @-attached file) is the request. Labelled in source order: each quote, then the reply to it.
    A prompt that opens with another envelope (a peer session's message, a task notification) is left to that envelope."""
    text = text.replace('\r\n', '\n')
    marks = list(REPLY_QUOTE.finditer(text))
    if not marks:
        return None
    request = text[:marks[0].start()].strip()
    if request.startswith('<'):
        return None
    request = PASTED.sub(r'\1', request).strip()  # a paste is unwrapped and kept, as task_text does
    items = []
    for index, mark in enumerate(marks):
        lines = text[mark.end():marks[index + 1].start() if index + 1 < len(marks) else len(text)].strip('\n').split('\n')
        quote = []
        while lines and lines[0].startswith('>'):
            line = lines.pop(0)
            quote.append(line[2:] if line.startswith('> ') else line[1:])
        comment = PASTED.sub(r'\1', '\n'.join(lines)).strip()
        items.append(dict(text='\n'.join(quote).strip(), annotation=comment or None, marker=mark.group(0).strip()))
    parts = (['User request:\n' + request] if request else []) + annotation_parts(items)
    if not parts:
        return dict(origin='unsupported', envelope='reply-quotes', text=None, annotation_error='empty reply quotes')
    return dict(origin='unmarked', envelope='reply-quotes', text='\n\n'.join(parts), request=request, annotations=items)


def annotation_text(text: str) -> str | None:
    parsed=annotation_task(without_reminders(text))
    return parsed['text'] if parsed is not None else text


USER_REQ_RE = re.compile(r'<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>', re.DOTALL)
META_MENTIONS_RE = re.compile(
    r'The user has mentioned some items in the form @\[ITEM\]\.[^\n]*\n+(.*?)\s*</ADDITIONAL_METADATA>',
    re.DOTALL,
)
_AG_SKILL_BLOCK_RE = re.compile(r'<SKILL>[\s\S]*?</SKILL>', re.IGNORECASE)
_AG_SLASH_HEADER_RE = re.compile(r'(?im)^[ \t]*\S+\s+is\s+a\s+\[Slash Command\]:?[ \t]*(?:\r?\n|$)')
_AG_CONVERSATION_BLOCK_RE = re.compile(
    r'(?im)^[ \t]*@\[conversation:[^\]]+\]\s+is\s+a\s+\[Conversation\]:?[ \t]*\r?\n'
    r'(?:[ \t]*Conversation ID:[^\r\n]*(?:\r?\n|$))*'
)
_AG_CONVERSATION_ID_LINE_RE = re.compile(
    r'(?im)^[ \t]*Conversation ID:\s*[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}[^\r\n]*(?:\r?\n|$)'
)


def _filter_antigravity_mentions(mentions_body: str) -> str:
    """Drop harness slash-command/<SKILL> and [Conversation] ID metadata while keeping @[Quote] and attached bodies."""
    cleaned = _AG_SKILL_BLOCK_RE.sub('', mentions_body)
    cleaned = _AG_SLASH_HEADER_RE.sub('', cleaned)
    cleaned = _AG_CONVERSATION_BLOCK_RE.sub('', cleaned)
    cleaned = _AG_CONVERSATION_ID_LINE_RE.sub('', cleaned)
    return re.sub(r'\n{3,}', '\n\n', cleaned).strip()


def antigravity_user_text(content: str, *, include_mentions: bool = True) -> str | None:
    """Extract the user's prompt (and optionally any @-mentioned items) from an Antigravity USER_INPUT step."""
    if not isinstance(content, str) or not content.strip():
        return None
    req_match = USER_REQ_RE.search(content)
    if req_match:
        before = content[:req_match.start()].strip()
        req = req_match.group(1).strip()
        request = '\n\n'.join(part for part in (before, req) if part)
    else:
        request = content.strip()
    if include_mentions:
        mentions_match = META_MENTIONS_RE.search(content)
        if mentions_match and mentions_match.group(1).strip():
            filtered = _filter_antigravity_mentions(mentions_match.group(1))
            if filtered:
                request = request + '\n\n' + filtered if request else filtered
    request = _AG_SKILL_BLOCK_RE.sub('', request).strip()
    if not request:
        return None
    request = strip_injected_memory(request)
    if not request:
        return None
    return annotation_text(PASTED.sub(r'\1', without_reminders(request)).strip()) or None


def typed_text(entry: dict) -> str | None:
    """Text of a prompt the user submitted; None for tool results, meta, sidechain, notifications and
    injected material. The transcript's own origin field decides who submitted it, not the text."""
    if entry.get('type') == 'USER_INPUT' and entry.get('source') == 'USER_EXPLICIT':
        return antigravity_user_text(entry.get('content') or '')
    if entry.get('type') == 'event_msg':
        # Codex rollout (2026-10-22): the user's own message is a completed UserMessage item; AGENTS.md and other
        # injected text arrive as response_item messages instead, so they never match here.
        payload = entry.get('payload') or {}
        item = payload.get('item') or {}
        if payload.get('type') != 'item_completed' or item.get('type') != 'UserMessage':
            return None
        content = '\n'.join(b.get('text', '') for b in item.get('content') or [] if b.get('type') == 'text').strip()
        cleaned = strip_injected_memory(content)
        return annotation_text(cleaned) if cleaned else None
    if entry.get('type') != 'user' or entry.get('isMeta') or entry.get('isSidechain'):
        return None
    if (entry.get('origin') or {}).get('kind') != 'human':
        return None
    message = entry.get('message') or {}
    if message.get('role') != 'user':
        return None
    content = message.get('content')
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get('type') != 'text' for b in content):
            return None
        content = '\n'.join(b.get('text', '') for b in content if isinstance(b, dict))
    if not isinstance(content, str) or not content.strip():
        return None
    cleaned = strip_injected_memory(content)
    if not cleaned:
        return None  # a prior injection never feeds the next query
    return annotation_text(PASTED.sub(r'\1', without_reminders(cleaned)).strip()) or None


def _is_current_entry(entry: dict, prompt_id: str | None) -> bool:
    """True when transcript entry matches the current turn's Claude promptId or Antigravity step_index."""
    if prompt_id is None or str(prompt_id) == '':
        return False
    pid = str(prompt_id)
    if entry.get('type') == 'user' and entry.get('promptId') == pid:
        return True
    if (entry.get('type') == 'USER_INPUT' and entry.get('source') == 'USER_EXPLICIT'
            and 'step_index' in entry and str(entry['step_index']) == pid):
        return True
    return False


def _same_prompt(entry: dict, text: str, prompt: str) -> bool:
    """True when transcript entry represents the current prompt, normalizing Antigravity <ADDITIONAL_METADATA>."""
    want = prompt.replace('\r\n', '\n').strip()
    if text.replace('\r\n', '\n').strip() == want:
        return True
    if entry.get('type') == 'USER_INPUT' and entry.get('source') == 'USER_EXPLICIT':
        req_only = antigravity_user_text(entry.get('content') or '', include_mentions=False)
        prompt_only = antigravity_user_text(prompt, include_mentions=False)
        candidates = {want}
        if prompt_only:
            candidates.add(prompt_only.replace('\r\n', '\n').strip())
        if req_only and req_only.replace('\r\n', '\n').strip() in candidates:
            return True
    return False


def _gemini_message_text(content) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str) and item.strip():
                parts.append(item.strip())
            elif isinstance(item, dict):
                txt = item.get('text')
                if isinstance(txt, str) and txt.strip():
                    parts.append(txt.strip())
        return '\n'.join(parts).strip()
    return ''


def _gemini_cli_json_messages(
    path: Path,
    *,
    max_bytes: int,
    telemetry: dict | None = None,
) -> tuple[list[dict], int] | None:
    """Return (messages, size) when path is a bounded Gemini CLI single-JSON session file, else None."""
    try:
        size = path.stat().st_size
    except OSError:
        return None
    if size <= 0:
        return None
    if size > max_bytes:
        try:
            with path.open('rb') as stream:
                head = stream.read(4096).lstrip()
            if head.startswith(b'{') and b'"sessionId"' in head and telemetry is not None:
                telemetry['gemini_json_oversize'] = True
        except OSError:
            pass
        return None
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    stripped = raw.lstrip()
    if not stripped.startswith(b'{'):
        return None
    try:
        doc = json.loads(stripped.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get('messages'), list):
        return None
    messages = doc['messages']
    if 'sessionId' not in doc and not any(isinstance(m, dict) and m.get('type') in ('user', 'gemini') for m in messages):
        return None
    return messages, size


def conversation_text(transcript: str | None, prompt: str, window: dict | None = None,
                      prompt_id: str | None = None) -> str:
    """Recent conversation for judged recall or a dependent follow-up: owner's and assistant's text, oldest first,
    from the transcript's tail, at most context_assembly.JUDGE_CONTEXT characters. Empty when unreadable."""
    context_assembly = _load_module('context_assembly')
    if not transcript:
        return ''
    owner_label = owner.owner_name()
    turns = []
    skipped_current = False
    gemini_session = _gemini_cli_json_messages(Path(transcript), max_bytes=CONVERSATION_TAIL, telemetry=window)
    if gemini_session is not None:
        gemini_messages, _size = gemini_session
        start = 0
        for entry in gemini_messages:
            if not isinstance(entry, dict):
                continue
            mtype = entry.get('type')
            if mtype == 'user':
                who = owner_label
            elif mtype == 'gemini':
                who = 'Assistant'
            else:
                continue
            raw_text = _gemini_message_text(entry.get('content'))
            if not raw_text:
                continue
            cleaned = strip_injected_memory(without_reminders(raw_text))
            if who == owner_label and cleaned:
                cleaned = annotation_text(PASTED.sub(r'\1', cleaned).strip()) or ''
            if cleaned:
                stamp = entry.get('timestamp') or entry.get('created_at')
                turns.append((who, cleaned, stamp if isinstance(stamp, str) and stamp.strip() else None, entry))
    else:
        try:
            with Path(transcript).open('rb') as stream:
                start = max(0, stream.seek(0, 2) - CONVERSATION_TAIL)
                stream.seek(max(0, start - 1))
                if start:
                    stream.readline()  # discard only bytes up to the first complete line in the tail
                lines = stream.read().splitlines()
        except OSError:
            return ''
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            text, who = None, None
            if entry.get('type') == 'assistant' and not entry.get('isSidechain') and not entry.get('isMeta'):
                content = (entry.get('message') or {}).get('content')
                if isinstance(content, list):
                    content = '\n'.join(b.get('text', '') for b in content if isinstance(b, dict) and b.get('type') == 'text')
                text, who = content, 'Assistant'
            elif entry.get('type') == 'response_item':  # Codex: the assistant's messages
                payload = entry.get('payload') or {}
                if payload.get('type') == 'message' and payload.get('role') == 'assistant':
                    text, who = '\n'.join(b.get('text', '') for b in payload.get('content') or []), 'Assistant'
            elif entry.get('type') == 'PLANNER_RESPONSE' and entry.get('source') == 'MODEL':  # Antigravity assistant
                text, who = entry.get('content'), 'Assistant'
            else:
                if _is_current_entry(entry, prompt_id):
                    if not entry.get('isMeta') and not entry.get('isSidechain'):
                        skipped_current = True
                    continue
                text, who = typed_text(entry), owner_label
                # Older Claude exports sometimes lack origin on native reply annotations.
                if (text is None and entry.get('type') == 'user' and not entry.get('isMeta')
                        and not entry.get('isSidechain') and 'origin' not in entry):
                    message = entry.get('message') or {}
                    if isinstance(message, dict) and message.get('role') == 'user':
                        content = message.get('content')
                        if isinstance(content, list) and all(isinstance(b, dict) and b.get('type') == 'text' for b in content):
                            content = '\n'.join(b.get('text', '') for b in content)
                        annotation = annotation_task(without_reminders(content)) if isinstance(content, str) else None
                        text = annotation['text'] if annotation else None
            if isinstance(text, str):
                cleaned = strip_injected_memory(without_reminders(text))
                if cleaned:
                    stamp = entry.get('timestamp') or entry.get('created_at')
                    turns.append((who, cleaned, stamp if isinstance(stamp, str) and stamp.strip() else None, entry))
    if not skipped_current:
        while turns and owner.is_owner_name(turns[-1][0]) and _same_prompt(turns[-1][3], turns[-1][1], prompt):
            turns.pop()  # the prompt being submitted is not its own context
    chunks = [f'{who}: {text}' for who, text, _, _ in turns]
    available = '\n\n'.join(chunks)
    limit = context_assembly.JUDGE_CONTEXT
    supplied = available[-limit:]
    cut = len(available) > len(supplied)
    visible_since = ''
    if start > 0 or cut:
        cut_offset = len(available) - len(supplied)
        pos, first_full, first_overlap, cut_speaker = 0, '', '', ''
        for chunk, (who, _, stamp, _) in zip(chunks, turns):
            end_pos = pos + len(chunk)
            if pos < cut_offset < end_pos and not cut_speaker:
                cut_speaker = who
            if stamp:
                if pos >= cut_offset and not first_full:
                    first_full = stamp
                if end_pos > cut_offset and not first_overlap:
                    first_overlap = stamp
            pos = end_pos + 2
        visible_since = first_full or first_overlap
        if cut and cut_speaker:
            prefix = f'{cut_speaker}: '
            if not supplied.startswith(prefix) and len(prefix) < limit:
                supplied = prefix + supplied[len(prefix):]
    if window is not None:  # receipt telemetry only; the text passed on is unchanged
        # available_tail_chars is the dialogue found in the transcript's last CONVERSATION_TAIL bytes, not the
        # whole session, whose length is not measured here.
        window.update(scope='transcript tail', tail_bytes=CONVERSATION_TAIL, available_tail_chars=len(available),
                      window_chars=context_assembly.JUDGE_CONTEXT, supplied_chars=len(supplied),
                      cut=cut, **(dict(visible_since=visible_since) if visible_since else {}))
    return supplied


def previous_prompt(transcript: str | None, prompt: str, prompt_id: str | None = None) -> tuple[str | None, dict]:
    """The last earlier user prompt in this session's own transcript, from its tail only."""
    info = dict(transcript=transcript, read_bytes=0)
    if not transcript:
        return None, info
    path = Path(transcript)
    gemini_session = _gemini_cli_json_messages(path, max_bytes=SCAN, telemetry=info)
    if gemini_session is not None:
        gemini_messages, size = gemini_session
        info['size'] = size
        info['read_bytes'] = size
        for entry in reversed(gemini_messages):
            if not isinstance(entry, dict) or entry.get('type') != 'user':
                continue
            raw_text = _gemini_message_text(entry.get('content'))
            cleaned = strip_injected_memory(without_reminders(raw_text)) if raw_text else ''
            text = annotation_text(PASTED.sub(r'\1', cleaned).strip()) if cleaned else None
            if not text:
                continue
            if not info.get('passed_newest'):
                info['passed_newest'] = True
                if _same_prompt(entry, text, prompt):
                    continue
            info.update(previous_uuid=entry.get('id'), previous_timestamp=entry.get('timestamp') or entry.get('created_at'))
            return text, info
        return None, info
    try:
        size = path.stat().st_size
        info['size'] = size
        with path.open('rb') as stream:
            end, carry = size, b''
            # Backwards in blocks, stopping at the first earlier human prompt: logged request entries can
            # each be hundreds of kilobytes, so a fixed tail misses the previous turn in long sessions.
            while end > 0 and info['read_bytes'] < SCAN:
                start = max(0, end - TAIL)
                stream.seek(start)
                block = stream.read(end - start) + carry
                info['read_bytes'] += end - start
                lines = block.split(b'\n')
                carry = lines.pop(0) if start > 0 else b''  # may be cut; completed by the next block
                for line in reversed(lines):
                    found = previous_entry(line, prompt, prompt_id, info)
                    if found:
                        uuid, stamp, text = found
                        info.update(previous_uuid=uuid, previous_timestamp=stamp)
                        return text, info
                end = start
    except OSError as exc:
        info['error'] = type(exc).__name__
    return None, info


def previous_entry(line: bytes, prompt: str, prompt_id: str | None, info: dict):
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    if _is_current_entry(entry, prompt_id):
        info['current_origin'] = (
            (entry.get('origin') or {}).get('kind')
            if entry.get('type') == 'user' else 'human'
        )
        return None  # the prompt being submitted is not its own previous turn
    text = typed_text(entry)
    if text is None:
        return None
    if not info.get('passed_newest'):
        info['passed_newest'] = True
        if 'current_origin' not in info and _same_prompt(entry, text, prompt):
            return None  # the newest human entry is this prompt, written without its promptId
    native_id = (entry.get('uuid') or ((entry.get('payload') or {}).get('item') or {}).get('id')
                 or (str(entry['step_index']) if 'step_index' in entry else None))
    return native_id, entry.get('timestamp') or entry.get('created_at'), text


REMINDER = re.compile(r'<system-reminder>.*?</system-reminder>', re.DOTALL)
MEMORY_BLOCK = re.compile(r'<wary-memory(?:\s+[^>\n]*)?>.*?</wary-memory>', re.DOTALL)
DELIVERY_BLOCK = re.compile(r'<wary-delivery>.*?</wary-delivery>', re.DOTALL)
INJECTED_MEMORY_OPEN = re.compile(r'(?m)^<wary-memory\s+status="[^"]*"\s*>')
PASTED = re.compile(r'<pasted_content id="[^"]*">\n?(.*?)\n?</pasted_content id="[^"]*">', re.DOTALL)
# Automation envelopes seen in recorded native hook inputs (data/state/memory/turns/).
ENVELOPES = (
    ('automated:start-session', re.compile(
        r'\ABackground \(from the session that started this one\):\n.*?\n\nTask:\n(?P<task>.*?)'
        r'(?:\n\nShared notes folder for this group of sessions[^\n]*)?\s*\Z', re.DOTALL)),
    ('automated:cross-session', re.compile(
        r'\A(?:Another Claude session sent a message:\s*)?<cross-session-message from="[^"]*"(?: name="[^"]*")?>'
        r'\s*(?P<task>.*?)\s*</cross-session-message>\s*\Z', re.DOTALL)),
)
TAG = re.compile(r'\A<([A-Za-z][\w-]*)')


def without_reminders(text: str) -> str:
    """The client's own status blocks (found 2026-10-21 prefixed to prompts in linked sessions) are nobody's words."""
    return REMINDER.sub('', text).strip()


def strip_injected_memory(text: str) -> str:
    """Remove injected <wary-memory> / <wary-delivery> envelopes without dropping prose that merely mentions the tag."""
    cleaned = MEMORY_BLOCK.sub('', DELIVERY_BLOCK.sub('', text))
    match = INJECTED_MEMORY_OPEN.search(cleaned)
    if match:
        cleaned = cleaned[:match.start()]
    return cleaned.strip()


def task_text(prompt: str) -> dict:
    """What the message asks, separated from its routing. origin says how it arrived and is kept apart from the
    text: unwrapping an automated message for search does not make it human input. A prompt opening with any
    other markup is unsupported rather than searched as routing text. 'unmarked' means no envelope; typed
    prompts arrive that way (observed 2026-10-21), but the hook cannot prove a person typed it."""
    text = without_reminders(prompt)
    annotated = annotation_task(text)
    if annotated is not None:
        return annotated
    if not text:
        return dict(origin='unsupported', envelope='reminder-only', text=None)
    for origin, pattern in ENVELOPES:
        found = pattern.match(text)
        if found:
            task = PASTED.sub(r'\1', found['task']).strip()
            return dict(origin=origin, envelope=origin.split(':')[1], text=task or None)
    unwrapped = PASTED.sub(r'\1', text).strip()
    tag = TAG.match(unwrapped)
    if tag:
        return dict(origin='unsupported', envelope=tag[1], text=None)
    return dict(origin='unmarked', envelope=None, text=unwrapped or None)


def duplicate(session: str, prompt: str, transcript_size) -> tuple[bool, Path]:
    """Same session, same prompt, transcript unchanged: a repeated firing of one turn, not a new turn."""
    key = hashlib.sha256(f'{session}\0{prompt}\0{transcript_size}'.encode()).hexdigest()[:24]
    marker = MEMORY / 'turns' / session / f'{key}.seen'
    return marker.exists(), marker


# Compaction markers, each on a line of its own with a top-level timestamp or created_at: Claude Code's boundary
# entry, Codex's compacted entry, and Antigravity's SYSTEM CHECKPOINT entry. After one, earlier turns may be summarized away.
COMPACTION = (
    b'"subtype":"compact_boundary"',
    b'"type":"compacted"',
    b'"type":"CHECKPOINT"',
    b'"type": "CHECKPOINT"',
)
COMPACTION_CACHE_VERSION = 2


def compacted_at(session: str, transcript: str | None) -> str:
    """When the session last compacted, in the turn logs' stamp format; '' if never or unreadable.
    Reads only what the transcript has gained since the last prompt (2026-11-03; was the whole file every prompt):
    the answer so far and how far it has looked are kept in turns/<session>/compacted.cache, beside the turn logs
    but not matching their *.json. A transcript that shrank or a cache from an older schema is read again from the start."""
    cache = MEMORY / 'turns' / session / 'compacted.cache'
    try:
        size = Path(transcript).stat().st_size if transcript else 0
    except OSError:
        return ''
    state: dict = {}
    cache_corrupt = False
    if cache.exists():
        try:
            loaded = json.loads(cache.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                state = loaded
            else:
                cache_corrupt = True
        except (OSError, ValueError):
            cache_corrupt = True
    cached_size = state.get('size', 0)
    cached_scanned = state.get('scanned', 0)
    cached_latest = state.get('latest', '')
    valid_cache = (
        not cache_corrupt
        and state.get('v') == COMPACTION_CACHE_VERSION
        and isinstance(cached_size, int) and not isinstance(cached_size, bool)
        and isinstance(cached_scanned, int) and not isinstance(cached_scanned, bool)
        and isinstance(cached_latest, str)
        and 0 <= cached_scanned <= cached_size <= size
    )
    latest, scanned = (cached_latest, cached_scanned) if valid_cache else ('', 0)
    if not transcript or (size <= scanned and not cache_corrupt):
        return latest
    start = scanned
    end = 0
    if size > scanned:
        try:
            with Path(transcript).open('rb') as stream:
                start = max(scanned, size - SCAN)
                stream.seek(start)
                data = stream.read(size - start)
        except OSError:
            return latest
        end = data.rfind(b'\n') + 1  # a last line still being written is read on the next prompt
        first = data.find(b'\n') + 1 if start > scanned else 0
        for line in data[first:end].split(b'\n'):
            if not any(marker in line for marker in COMPACTION):
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict):
                continue
            is_compaction = (
                entry.get('subtype') == 'compact_boundary'
                or entry.get('type') == 'compacted'
                or (entry.get('type') == 'CHECKPOINT' and entry.get('source', 'SYSTEM') == 'SYSTEM')
            )
            raw_stamp = entry.get('timestamp') or entry.get('created_at')
            if is_compaction and isinstance(raw_stamp, str) and raw_stamp:  # not a quote of one
                try:
                    stamp = datetime.fromisoformat(raw_stamp.replace('Z', '+00:00'))
                except ValueError:
                    continue
                latest = max(latest, stamp.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ'))
    try:
        _load_module('process_lock').atomic_write_text(
            cache,
            json.dumps(dict(v=COMPACTION_CACHE_VERSION, size=size, scanned=start + end, latest=latest)),
        )
    except OSError:
        pass  # only the saving is lost
    return latest


def kept_ids(record: dict) -> list[str]:
    return [k['record'] for k in record.get('kept') or [] if isinstance(k, dict) and isinstance(k.get('record'), str)]


def covered_ids(record: dict) -> list[str]:
    """Same-source or duplicate-statement siblings whose representative was delivered on this turn."""
    delivered = set(kept_ids(record))
    if not delivered:
        return []
    out: list[str] = []
    seen = set(delivered)
    for item in record.get('kept') or []:
        if not isinstance(item, dict):
            continue
        for dup in item.get('duplicates') or ():
            rec = dup.get('record') if isinstance(dup, dict) else None
            if isinstance(rec, str) and rec not in seen:
                seen.add(rec)
                out.append(rec)
    for row in record.get('omitted') or []:
        if not isinstance(row, dict):
            continue
        if row.get('reason') not in ('same source message', 'duplicate statement'):
            continue
        rec = row.get('record')
        rep = row.get('representative')
        if isinstance(rec, str) and isinstance(rep, str) and rep in delivered and rec not in seen:
            seen.add(rec)
            out.append(rec)
    return out


def _recent_entry(stamp: str, record: dict) -> dict:
    entry = dict(at=stamp, kept=kept_ids(record), status=record.get('status'))
    covered = covered_ids(record)
    if covered:
        entry['covered'] = covered
    return entry


def _valid_recent_entry(row: object) -> bool:
    if not isinstance(row, dict) or not isinstance(row.get('at'), str):
        return False
    for key in ('kept', 'covered'):
        if key in row:
            val = row[key]
            if not isinstance(val, list) or not all(isinstance(item, str) for item in val):
                return False
    return True


def recent_turns(folder: Path) -> list[dict]:
    cache = folder / 'recent.cache'
    try:
        loaded = json.loads(cache.read_text(encoding='utf-8'))
        if isinstance(loaded, list) and all(_valid_recent_entry(row) for row in loaded):
            return loaded[-RECENT_TURNS:]
    except (OSError, ValueError):
        pass
    records = []
    # Seed a bounded history from existing receipts when the index is absent or corrupted.
    logs = (p for p in folder.glob('*.json') if TURN_STAMP.fullmatch(p.stem))
    for log in sorted(heapq.nlargest(RECENT_TURNS, logs)):
        try:
            record = json.loads(log.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if isinstance(record, dict):
            records.append(_recent_entry(log.stem, record))
    return records


def shown(session: str, transcript: str | None, *, since: str | None = None) -> frozenset:
    """Record IDs delivered (or covered via same-source/duplicate siblings) since the latest visible compaction."""
    if since is None:
        since = compacted_at(session, transcript)
    return frozenset(
        key
        for entry in recent_turns(MEMORY / 'turns' / session)
        if entry['at'] > since
        for key in (*entry.get('kept', ()), *entry.get('covered', ()))
    )


def artifact_setting(settings: dict) -> dict:
    """The artifacts argument only when the switch asks for it, so the hook keeps working against a context_assembly
    without the parameter while it is off."""
    n = int(settings.get('artifacts', 0) or 0)
    return dict(artifacts=n) if n > 0 else {}


def emit(context: str, notice: str = '', *, context_notice: bool = False) -> None:
    """Context for the model. Human-only UI banners stay in systemMessage; only outages/errors enter additionalContext."""
    output = {}
    if notice:
        output['systemMessage'] = notice
    if context or (notice and context_notice):
        output['hookSpecificOutput'] = {'hookEventName': 'UserPromptSubmit', 'additionalContext': context or notice}
    if output:
        sys.stdout.write(json.dumps(output))
    sys.stdout.flush()


def status_line(record: dict) -> str:
    parts = []
    if 'armed_remaining' in record:
        parts.append(f"Memory enabled for this chat. {record['armed_remaining']} pending activation(s).")
    if record.get('status') == 'unavailable' or record.get('selection') == 'unsupported-configuration':
        parts.append('Wary memory unavailable for this turn. Check the reader and hook settings.')
    return ' '.join(parts)


_RECEIPT_KEY_ORDER = (
    'at',
    'status',
    'selection',
    'quiet_pregate',
    'hook_seconds',
    'seconds',
    'diagnostics_full',
    'receipt_context',
    'armed_remaining',
    'error',
    'hook_input',
    'kept',
    'context',
    'source_recall',
    'source_conversations',
    'queries',
    'query_planner',
    'judge',
    'judge_attempt',
    'judge_error',
    'candidates',
    'omitted',
    'artifacts',
    'context_accounts',
    'kept_nodes',
    'post_pass1_hook',
    'branch_coverage',
    'window',
    'conversation_window',
)


def _order_receipt_keys(record: dict) -> dict:
    """Put the turn verdict, kept records, delivered context, and judge ahead of raw search dumps."""
    ordered = {key: record[key] for key in _RECEIPT_KEY_ORDER if key in record}
    for key, value in record.items():
        if key not in ordered:
            ordered[key] = value
    return ordered


def write_receipt(record: dict, log: Path, days: int) -> None:
    if days and (record.get('diagnostics_full') or record.get('receipt_context')):
        log.with_suffix('.expires').write_text(str(time.time() + days * 86400), encoding='utf-8')
    if not record.get('diagnostics_full'):
        minimal_keys = ('at', 'status', 'selection', 'quiet_pregate', 'hook_seconds', 'armed_remaining', 'diagnostics_full', 'candidates', 'judge_candidates')
        if record.get('selection') in ('unsupported-configuration', 'preflight-failure') and record.get('error'):
            minimal_keys = (*minimal_keys, 'error')
        judge = record.get('judge') or record.get('judge_attempt') or {}
        attempts = judge.get('attempts') if isinstance(judge, dict) else None
        record = {key: record[key] for key in minimal_keys if key in record} | {
            'hook_input': {key: record['hook_input'][key] for key in ('session_id', 'turn_id') if key in record['hook_input']},
            'kept': [{'record': key} for key in kept_ids(record)],
            'source_conversations': len((record.get('source_recall') or {}).get('delivered') or []),
        }
        if attempts:
            # These fields contain transport metadata only. Never persist a prompt, transcript or CLI thread ID here.
            allowed = ('provider', 'requested_model', 'served_model', 'effort', 'receipt_id', 'status', 'usage', 'service_tier', 'sent')
            record['judge_attempts'] = [{k: row[k] for k in allowed if k in row} for row in attempts]
    log.write_text(json.dumps(_order_receipt_keys(record), indent=1, default=str), encoding='utf-8')


def save_operator_status(record: dict) -> None:
    path = MEMORY / 'operator-status.json'
    status = record.get('status')
    with switch_lock():
        previous: dict = {}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding='utf-8'))
                if isinstance(loaded, dict):
                    previous = loaded
            except (OSError, ValueError):
                previous = {}
        entry = {k: record[k] for k in ('status', 'at', 'hook_seconds', 'selection') if k in record}
        hook_input = record.get('hook_input') if isinstance(record.get('hook_input'), dict) else {}
        entry.update(session=hook_input.get('session_id', ''), turn=hook_input.get('turn_id'),
                     records=len(record.get('kept') or []),
                     source_conversations=len((record.get('source_recall') or {}).get('delivered') or []))
        metadata = dict(entry)
        if status == 'unavailable' or record.get('selection') == 'unsupported-configuration':
            entry['last_failure'] = metadata
        elif previous.get('last_failure'):
            entry['last_failure'] = previous['last_failure']
        if record.get('context') and status == 'memory':
            # This process cannot attest that the host accepted or showed its output.
            entry['last_context_prepared'] = metadata
        elif previous.get('last_context_prepared'):
            entry['last_context_prepared'] = previous['last_context_prepared']
        _load_module('process_lock').atomic_write_text(path, json.dumps(entry))


def hook_main(reporter=None, event: dict | None = None, dedup_token=None, prog: str = 'wary hook', *, _emitted: list[bool] | None = None) -> None:
    global SESSION
    enabled_override = owner.env('HOOK_ENABLED')
    if enabled_override is not None and enabled_override.strip().lower() in ('0', 'false', 'off', 'no'):
        return
    if event is None:
        raw = sys.stdin.buffer.read().decode('utf-8')
        event = json.loads(raw)
    session = SESSION = str(event.get('session_id') or '')
    # agent_id marks a hook firing inside a subagent; the hook serves the main conversation only.
    if event.get('hook_event_name') != 'UserPromptSubmit' or event.get('agent_id') or not session:
        return
    if not SESSION_ID.fullmatch(session):
        SESSION = ''
        raise ValueError('Invalid hook session ID.')
    message = task_text(event.get('prompt') or '')
    prompt = message['text'] or ''
    armed = []
    settings = read_switch()
    disabled = str(settings.get('disabled_notice') or '').strip()
    if disabled:
        raise DisabledHookError(disabled)
    active = bound(session, can_arm=message['origin'] == 'unmarked' and bool(prompt), armed=armed)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    if not active:
        if session in settings.get('observe', []) and (settings.get('diagnostics') or {}).get('full') is True:
            days = diagnostic_days(settings)
            _, out = session_folders(session)
            with session_lock(session):
                out.mkdir(parents=True, exist_ok=True)
                expire_diagnostics(session)
                write_receipt(dict(at=stamp, hook_input=event, diagnostics_full=True), out / f'{stamp}.json', days)
        return
    settings = read_switch()
    days = diagnostic_days(settings)
    diagnostics = settings.get('diagnostics') or {}
    out, _ = session_folders(session)
    transcript = event.get('transcript_path')
    try:
        size = Path(transcript).stat().st_size if transcript else None
    except OSError:
        size = None
    turn_key = event.get('turn_id') or event.get('prompt_id') or size
    repeated, marker = duplicate(session, event.get('prompt') or '', dedup_token if dedup_token is not None else turn_key)
    record = dict(at=stamp, hook_input=event, input=message, transcript_size=size, url=URL,
                  diagnostics_full=diagnostics.get('full') is True, receipt_context=diagnostics.get('receipt_context') is True)
    if armed:
        record['armed_remaining'] = armed[0]
    if repeated:
        record.update(status='duplicate', context='')
    elif message['origin'] == 'unsupported' or not prompt:
        record.update(status='unsupported', context='')  # never search routing text
    else:
        context_assembly = _load_module('context_assembly')
        previous, window = previous_prompt(transcript, prompt, event.get('prompt_id'))
        record['window'] = dict(window, previous=previous)
        judged = settings.get('judge', False)
        if 'judge' not in settings:
            llm = owner.load_config().get('llm') or {}
            if 'selector' in llm.get('role_routes', {}):
                judged = bool(owner.role_routes('selector', required=False))
            elif not _load_module('runtime_profile').local():
                judged = bool(_load_module('hook_select').api_selector_model(llm))
        conversation_window = {}
        conversation = (
            conversation_text(transcript, prompt, conversation_window, event.get('prompt_id'))
            if judged is True or context_assembly.continuation_prompt(prompt) else ''
        )
        if judged is True or conversation:
            record['conversation_chars'] = len(conversation)
            record['conversation_window'] = conversation_window
        since = compacted_at(session, transcript)
        held = shown(session, transcript, since=since)
        record['shown'] = sorted(held)
        record['compacted_since'] = since
        result = context_assembly.assemble(URL, prompt, previous, deadline=JUDGE_DEADLINE if judged else DEADLINE,
                                           recent=int(settings.get('recent', 0)), episodes=int(settings.get('episodes', 0)),
                                           judge=judged, conversation=conversation, shown=held,
                                           session_id=session, compacted_since=since,
                                           visible_since=conversation_window.get('visible_since') or '',
                                           cwd=event.get('cwd'),
                                           fallback=FALLBACK, passages=int(settings.get('passages', 0)),
                                           **artifact_setting(settings))
        record.update(result)
    record['hook_seconds'] = time.perf_counter() - START
    log = out / f'{stamp}.json'
    with session_lock(session):
        out.mkdir(parents=True, exist_ok=True)
        if days or (out / 'expiry.cache').exists():
            expire_diagnostics(session)
        write_receipt(record, log, days)
        recent = recent_turns(out)
        if not any(row['at'] == stamp for row in recent):
            recent.append(_recent_entry(stamp, record))
        cache = out / 'recent.cache'
        _load_module('process_lock').atomic_write_text(
            cache,
            json.dumps(sorted(recent, key=lambda row: row['at'])[-RECENT_TURNS:]),
        )
        marker.touch()
        if reporter is not None:
            reporter(record, log)
            if _emitted is not None:
                _emitted[0] = True
        else:
            is_fault = record.get('status') == 'unavailable' or record.get('selection') == 'unsupported-configuration'
            emit(record.get('context') or '', status_line(record), context_notice=is_fault)
            if _emitted is not None:
                _emitted[0] = True
    try:
        save_operator_status(record)
    except (OSError, ValueError, TypeError, AttributeError) as error:
        print(f'Could not record hook status ({type(error).__name__}).', file=sys.stderr)
    brand = 'wary'
    print(f"{brand} memory: {record['status']} in {record['hook_seconds']:.2f}s", file=sys.stderr)
    if record.get('selection') == 'unsupported-configuration':
        print(f"{brand} hook settings: {record['error']}", file=sys.stderr)


def failure_notice(exc: Exception) -> str:
    name = type(exc).__name__
    entry = dict(at=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ'), session=SESSION, error=name)
    try:
        ERROR_LOG.parent.mkdir(parents=True, exist_ok=True)
        with ERROR_LOG.open('a', encoding='utf-8') as log:
            log.write(json.dumps(entry) + '\n')
        save_operator_status(dict(entry, status='unavailable', hook_input={'session_id': SESSION}, selection=name))
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    if isinstance(exc, DisabledHookError) and str(exc).strip():
        return str(exc).strip()
    return f'Wary memory unavailable for this turn ({name}). Check hook status.'


def save_turn_feedback(session: str, stamp: str, label: str) -> None:
    """Append the owner's verdict on this selection, even if the same turn was rated before."""
    if label not in ('helped', 'none-helped', 'no-memory'):
        raise ValueError('Choose helped, none-helped or no-memory.')
    if not TURN_STAMP.fullmatch(stamp):
        raise ValueError('Use the receipt timestamp printed in the feedback command.')
    turns = next(session_folders(session))
    trace = turns / f'{stamp}.json'
    feedback = MEMORY.resolve() / 'feedback' / session
    if feedback.resolve() != feedback or trace.is_symlink():
        raise ValueError('Feedback and receipt paths must stay in the hook state directory.')
    with session_lock(session):
        receipt = json.loads(trace.read_text(encoding='utf-8'))
        if receipt.get('hook_input', {}).get('session_id') != session or receipt.get('at') != stamp:
            raise ValueError('Receipt identity does not match the requested turn.')
        if receipt.get('status') != 'memory':
            raise ValueError('This receipt did not return memory to rate.')
        now = datetime.now(timezone.utc)
        event = dict(at=now.isoformat(), session=session, trace=f'turns/{session}/{trace.name}',
                     axis='turn', label=label, record=None, by='owner', surface='wary-hook',
                     records=[{'record': key} for key in kept_ids(receipt)])
        if 'source_recall' in receipt:
            event['source_conversations'] = len(receipt['source_recall'].get('delivered') or [])
        elif 'source_conversations' in receipt:
            event['source_conversations'] = receipt['source_conversations']
        if label == 'no-memory':
            event['wants_memory'] = False
        feedback.mkdir(parents=True, exist_ok=True)
        name = f"{now.strftime('%Y%m%dT%H%M%S%fZ')}-{uuid.uuid4().hex}-turn"
        path = feedback / f'{name}.json'
        _load_module('process_lock').atomic_write_text(path, json.dumps(event, indent=1))
    print(f'Feedback saved for this turn: {label}.')


def control(args: list[str], prog: str = 'wary hook') -> None:
    """Switch for people: status | off | on | arm N | forget (clears bound sessions). Under the switch's lock, so it
    cannot overwrite a session binding made meanwhile."""
    if args and args[0] == 'feedback':
        if len(args) != 4:
            raise SystemExit(f'Usage: {prog} feedback SESSION TIMESTAMP helped|none-helped|no-memory')
        try:
            return save_turn_feedback(*args[1:])
        except (ValueError, OSError) as error:
            raise SystemExit(f'Cannot save feedback: {error}') from error
    if args and args[0] == 'purge' and (len(args) == 2 or len(args) == 3 and args[2] == '--confirm'):
        try:
            return purge_session(args[1], len(args) == 3)
        except ValueError as error:
            raise SystemExit(str(error)) from error
    if not args or args[0] not in ('status', 'off', 'on', 'arm', 'forget') or len(args) > (2 if args[0] == 'arm' else 1):
        raise SystemExit(
            f'Usage: {prog} [status | off | on | arm [N] | forget | '
            'feedback SESSION TIMESTAMP LABEL | purge SESSION [--confirm]]'
        )
    if args[0] != 'status':
        MEMORY.mkdir(parents=True, exist_ok=True)
    with switch_lock() if args[0] != 'status' else contextlib.nullcontext():
        try:
            switch = read_switch()
        except (OSError, ValueError) as error:
            if args[0] != 'status':
                raise SystemExit(f'Hook settings could not be read ({type(error).__name__}).') from error
            switch = dict(enabled=False, configuration_error=type(error).__name__)
        if args[0] == 'off':
            switch.update(enabled=False, arm=0)
        elif args[0] == 'on':
            switch.update(enabled=True, all=True)
        elif args[0] == 'arm':
            try:
                count = int(args[1]) if len(args) > 1 else 1
                if count < 1:
                    raise ValueError
            except ValueError:
                raise SystemExit('arm requires a positive integer session count.') from None
            switch.update(enabled=True, all=False, arm=count)
            switch.setdefault('sessions', [])
        elif args[0] == 'forget':
            switch.update(sessions=[], arm=0)
        if args[0] != 'status':
            save_switch(switch)
    if args[0] == 'status':
        path = MEMORY / 'operator-status.json'
        if path.is_file():
            try:
                with switch_lock():
                    switch['operator_status'] = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, ValueError) as error:
                switch['operator_status_error'] = type(error).__name__
        override = owner.env('HOOK_ENABLED')
        switch['effective_enabled'] = bool(switch.get('enabled')) and (override or '').lower() not in ('0', 'false', 'off', 'no')
    print(json.dumps(switch, indent=1))


def cli(argv: list[str] | None = None, prog: str = 'wary hook') -> int:
    """CLI entrypoint: handles --help, switch subcommands, or fail-open UserPromptSubmit stdin hook."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args:
        if args[0] in ('-h', '--help'):
            print(
                f'Usage: {prog} [COMMAND]\n\n'
                'With no arguments, reads a UserPromptSubmit JSON event from stdin (fail-open).\n\n'
                'Commands:\n'
                '  status        Print current hook switch state\n'
                '  on            Enable hook injection for all chats\n'
                '  off           Disable hook injection\n'
                '  arm [N]       Enable and arm the next N sessions (default 1)\n'
                '  forget        Clear bound sessions and arm count\n'
                '  feedback SESSION TIMESTAMP helped|none-helped|no-memory    Rate a returned selection\n'
                '  purge SESSION [--confirm]    Count or remove that session’s saved hook receipts\n'
                '  antigravity   Run the Antigravity PreInvocation/SessionStart hook adapter\n'
                '  codex         Run the Codex UserPromptSubmit hook adapter\n'
                '  gemini-cli    Run the Gemini CLI BeforeAgent hook adapter'
            )
            return 0
        control(args, prog=prog)
        return 0
    emitted = [False]
    try:
        hook_main(prog=prog, _emitted=emitted)
    except Exception as exc:  # noqa: BLE001 - the user's turn must never stall on hook failures
        notice = failure_notice(exc)
        print(notice, file=sys.stderr)
        if not emitted[0] and not getattr(sys.stdout, 'wrote', False):
            emit(notice, notice)
    return 0


main = cli


if __name__ == '__main__':
    raise SystemExit(main())
