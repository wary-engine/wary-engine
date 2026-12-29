"""Recover case-study flags for review and both learning tracks. No graph/model calls.

Explicit source files only; reuses native dialogue adapters. Output is a casebook,
not accepted memory or training labels. New flags enter through the same command.
"""
from __future__ import annotations

import argparse
import codecs
import copy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys


if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.extract import evidence_spans
from wary.intake import owner
from wary.intake import personal_sources

CONTRACT = 'interaction-observation-v1'
FIELDS = {'contract', 'classifications', 'observation', 'evidence', 'reaction',
          'interpretation', 'case_study', 'suggested_handling', 'uncertainties', 'revises'}
FENCES = re.compile(r'^```([^\n]*)\n(.*?)^```\s*$', re.M | re.S)
CODE_BLOCKS = re.compile(r'<CodeBlock(?:\s+language="([^"]*)")?\s*>\n?(.*?)\n?</CodeBlock>', re.S | re.I)
FENCE_LABELS = {'', 'json', CONTRACT}
ASSISTANT_SPEAKERS = {'assistant', 'codex', 'claude', 'chatgpt', 'antigravity', 'agent', 'gemini', 'muse', 'grok'}
USER_REQUEST_RE = re.compile(r'<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>', re.S)
ANTIGRAVITY_META_MENTIONS_RE = re.compile(
    r'The user has mentioned some items in the form @\[ITEM\]\.[^\n]*\n+(.*?)\s*</ADDITIONAL_METADATA>',
    re.S,
)
ANTIGRAVITY_MENTION_HEADER_RE = re.compile(
    r'(?m)^[ \t]*(?P<label>(?:@\[[^\]]+\]|/[A-Za-z0-9_.:-]+))\s+is\s+a\s+\[(?P<kind>[A-Za-z][A-Za-z0-9 _-]{0,30})\]:[ \t]*$'
)
_ANTIGRAVITY_QUOTE_KINDS = frozenset({'text block', 'quote'})
UUID_RE = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', re.I)

ROOT = owner.ROOT
STATE_DIR = ROOT / 'data/state/casebook'
DEFAULT_CASEBOOK = STATE_DIR / 'casebook.json'
DEFAULT_TRAINING_EVENTS = STATE_DIR / 'training_events.jsonl'
TURNS_ROOT = ROOT / 'data/state/memory/turns'
TRAINING_CONTRACT = 'wary-training-event-v1'
GRAPH_CONTRACT = owner.contract('observation')
STATEMENT_LIMIT = 700
CONTRACT_BYTES = CONTRACT.encode('utf-8')
SCAN_CACHE_VERSION = 2
SKIP_RUN_DIRS = {
    'backups', 'feedback', 'live-sources', 'mlruns', 'messages', 'done',
    'principles', 'governing', 'standing', 'open', 'links', 'world_state',
    'project_assign', 'philosophy', 'node_modules', '__pycache__', '.git',
    'pairs', 'batches', 'calls', 'receipts', 'extracted', 'prepared',
    'staged', 'packets', 'worktrees', '.venv', 'venv', 'edge-review',
    'full-sweep', 'releases', 'nodes', 'artifacts', 'pass1', 'pass2',
    'variants', 'projected', 'selected', 'batch', 'refused', 'extract',
    'live-source-pins', 'source-snapshot', 'combined', 'increment', 'scrub-notes', 'turns',
    'cache', 'nightly', 'nightly-backfill', 'runs', 'rb', 'reference',
    'clusters', 'bundles', 'chunks', 'episodes', 'edges', 'identity-registry',
    'registry', 'ocr-cache', 'judge-replay', 'items', 'pull', 'proposal',
    'reaction', 'screens', 'project-assign', 'people', 'correction-kind',
    'cohorts', 'tracing', 'site-packages',
}


def _file_contains_contract(path: Path, size_limit: int) -> bool:
    """Stream-scan a file for CONTRACT with UTF-8-sig validation in bounded memory."""
    decoder = codecs.getincrementaldecoder('utf-8-sig')()
    overlap = len(CONTRACT) - 1
    tail = ''
    found = False
    size = 0
    with path.open('rb') as file, personal_sources.source_byte_stream(file, path=path) as stream:
        while True:
            chunk = stream.read(1 << 20)
            size += len(chunk)
            if size > size_limit:
                raise ValueError(f'uncompressed source exceeds discovery size limit ({size_limit} bytes)')
            text = decoder.decode(chunk, final=not chunk)
            if not found and CONTRACT in (tail + text):
                found = True
            if not chunk:
                break
            if not found:
                window = tail + text
                tail = window[-overlap:] if overlap else ''
    return found


def _iter_scandir_files(
    root: Path,
    *,
    skip_dirs: set[str] | frozenset[str] = frozenset(),
    skip_dir_prefix: str | None = None,
    suffixes: tuple[str, ...],
    skip_names: set[str] | frozenset[str] = frozenset(),
    skip_name_contains: str | None = None,
):
    """Yield (Path, mtime_ns, size) in deterministic sorted order via os.scandir (zero extra stat syscalls on Windows)."""
    stack = [str(root)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            continue
        if skip_dirs and any(e.name == 'pyvenv.cfg' for e in entries):
            continue
        subdirs = []
        for entry in entries:
            name = entry.name
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if is_dir:
                if name in skip_dirs or (skip_dir_prefix and name.startswith(skip_dir_prefix)):
                    continue
                subdirs.append(entry.path)
                continue
            if not name.endswith(suffixes) or name in skip_names:
                continue
            if skip_name_contains and skip_name_contains in name.lower():
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            yield Path(entry.path), st.st_mtime_ns, st.st_size
        stack.extend(reversed(subdirs))


def _cache_signature() -> str:
    from wary.intake import scrub
    sl = scrub.ScreenList.load()
    parts = [
        f'v={SCAN_CACHE_VERSION}',
        f'contract={CONTRACT}',
        f'names={sl.names}',
        f'patterns={[(p.pattern, p.flags) for p in scrub._patterns(sl)]}',
    ]
    try:
        st = personal_sources.MANIFEST.stat()
        parts.append(f'manifest={st.st_mtime_ns}:{st.st_size}')
    except OSError:
        parts.append('manifest=absent')
    return digest('|'.join(parts))


def _load_cache(path: Path | None, *, expected_sig: str) -> dict:
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    if isinstance(data, dict) and data.get('sig') == expected_sig and isinstance(data.get('entries'), dict):
        return data['entries']
    return {}


def _save_cache(path: Path | None, *, sig: str, entries: dict) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + '.tmp')
        tmp.write_text(json.dumps({'sig': sig, 'entries': entries}, ensure_ascii=False), encoding='utf-8')
        tmp.replace(path)
    except OSError:
        pass


def _ensure_messages(src: dict | None) -> dict | None:
    """Lazily reload messages for a cache-hydrated source only when anchor verification actually needs them."""
    if not src or src.get('messages') is not None:
        return src
    try:
        loaded = read_source(Path(src['path']))
        src['messages'] = loaded.get('messages') or []
    except Exception:
        src['messages'] = []
    return src


def digest(value: str) -> str:
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def extraction_worker_request(content: str) -> bool:
    request = re.sub(r'^(?:\s*<USER_REQUEST>\s*)+', '', content.strip())
    return request.startswith('You are a fresh, read-only Wary Engine memory extraction specialist. '
                              'Do NOT call any tools other than `finish`.')


def antigravity_worker_kind(step: dict) -> str | None:
    """Recognize a native subagent start or a machine request, before admission or hook binding."""
    if step.get('type') != 'USER_INPUT':
        if step.get('type') == 'SYSTEM_MESSAGE':
            raw_sys = str(step.get('content') or '')
            if '<wary-delivery>' in raw_sys or not raw_sys.strip():
                return None
        return 'subagent' if step.get('step_index') == 0 else None
    content = step.get('content')
    if not isinstance(content, str):
        return None
    content = content.strip().replace('\r\n', '\n')
    wrapped = USER_REQUEST_RE.match(content)
    request = wrapped.group(1).strip() if wrapped else content
    if extraction_worker_request(request):
        return 'headless'
    if personal_sources.STARTED_BY_AGENT.match(request) or personal_sources.ENVELOPE.match(request):
        return 'headless'

    # Match the request envelopes sent by antigravity_call, not mentions of their markers in human prose.
    first, _, body = request.partition('\n')
    if first.startswith('REQUEST_FILE:') and body.startswith(('Call read_file on REQUEST_FILE', 'REQUIRED_JSON_SCHEMA (')):
        return 'headless'
    if first.startswith('REQUEST_FILES (') and body.startswith('1. ') and request.endswith('After reading all parts, output ONLY the required response.'):
        return 'headless'
    if first.startswith(('SYSTEM_INSTRUCTIONS:', 'REQUIRED_JSON_SCHEMA (', 'ALLOW_WEB_SEARCH:', 'ATTACHED_FILES (', 'PLAIN_TEXT_ONLY:')):
        if '\n\nINPUT:\n' in request and ('OUTPUT_RULE: Return ONLY a single valid raw JSON object' in request or
                                         'PLAIN_TEXT_ONLY: Return ONLY the direct answer text' in request):
            return 'headless'
    if first.startswith('Your previous reply failed JSON validation (') and 'strictly conforming to REQUIRED_JSON_SCHEMA (' in request:
        return 'headless'
    return None


def extract_antigravity_quote_mentions(content: str) -> str:
    """Extract @[Quote] [Text Block]/[Quote] expansions from Antigravity <ADDITIONAL_METADATA>,
    dropping slash-command <SKILL> blocks, [Conversation] IDs, and redundant [File] path echoes."""
    if not isinstance(content, str) or 'mentioned some items' not in content:
        return ''
    mm = ANTIGRAVITY_META_MENTIONS_RE.search(content)
    if not mm:
        return ''
    body = mm.group(1)
    headers = list(ANTIGRAVITY_MENTION_HEADER_RE.finditer(body))
    if not headers:
        return ''
    kept: list[str] = []
    for idx, hdr in enumerate(headers):
        kind = hdr.group('kind').strip()
        if kind.casefold() not in _ANTIGRAVITY_QUOTE_KINDS:
            continue
        end = headers[idx + 1].start() if idx + 1 < len(headers) else len(body)
        chunk = body[hdr.end():end].strip()
        if chunk:
            kept.append(f"{hdr.group('label').strip()} is a [{kind}]:\n{chunk}")
    return '\n\n'.join(kept)


def extract_antigravity_user_text(content: str, *, include_quotes: bool = True) -> str:
    """Extract human-authored Antigravity USER_INPUT text cleanly.

    Preserves text placed before <USER_REQUEST> (such as inline `Comments on artifact URI:` reviews
    when <USER_REQUEST> is empty or carries an additional note) and optionally appends @[Quote]
    [Text Block]/[Quote] referents from <ADDITIONAL_METADATA> while dropping harness metadata.
    """
    if not isinstance(content, str) or not content.strip():
        return ''
    m = USER_REQUEST_RE.search(content)
    if m:
        before = content[:m.start()].strip()
        req = m.group(1).strip()
        base = '\n\n'.join(part for part in (before, req) if part)
    else:
        base = content.strip()
    if include_quotes:
        quotes = extract_antigravity_quote_mentions(content)
        if quotes:
            base = f'{base}\n\n{quotes}' if base else quotes
    return base


def antigravity_dialogue(raw: str) -> tuple[str | None, list[dict], bool, bool]:
    """Parse an Antigravity `transcript_full.jsonl` into native user and assistant turns.
    Returns `(title, messages, is_headless_extractor, is_subagent)`."""
    messages = []
    is_headless_extractor = False
    is_subagent = False
    owner_label = owner.owner_name()
    for line in raw.splitlines():
        if not line.strip():
            continue
        step = json.loads(line)
        stype = step.get('type')
        idx = step.get('step_index')
        worker_kind = antigravity_worker_kind(step)
        if worker_kind == 'subagent':
            is_subagent = True
        elif worker_kind == 'headless':
            is_headless_extractor = True
            continue
        step_id = f'step_{idx}' if idx is not None else None
        at = step.get('created_at')
        content = step.get('content')
        if not isinstance(content, str) or not content.strip():
            continue
        if stype == 'USER_INPUT':
            user_text = extract_antigravity_user_text(content, include_quotes=True)
            messages.append(dict(
                id=step_id, role='user', speaker=owner_label, text=user_text,
                raw_text=content, at=at, native_created_at=at,
                time_basis='native step created_at',
            ))
        elif stype == 'PLANNER_RESPONSE' and step.get('status') == 'DONE':
            messages.append(dict(
                id=step_id, role='assistant', speaker='Antigravity', text=content,
                at=at, native_created_at=at, native_model=step.get('model'),
                time_basis='native step created_at',
            ))
    return None, messages, is_headless_extractor, is_subagent


class _AdmissionWithdrawn(ValueError):
    pass


def _withdrawn_key(entry):
    ref = entry['ref']
    suffix = ref.partition(':')[2]
    native = entry.get('native_session_id') or entry.get('conversation_id') or suffix
    if ref.startswith('codex:') and not entry.get('native_session_id'):
        found = UUID_RE.search(Path(suffix).name)
        native = found.group() if found else suffix
    return personal_sources.native_key(ref, native)


def _entries_for_path(path, inventory):
    resolved = path.resolve()
    entries = inventory.get(resolved, [])
    withdrawn = [e for rows in inventory.values() for e in rows if e.get('withdrawn_at')]
    if not withdrawn:
        return entries
    if not entries:
        # Path.resolve handles symlinks. Also recognize a hard-linked native file.
        for native, rows in inventory.items():
            if any(e.get('withdrawn_at') for e in rows):
                try:
                    if native.samefile(resolved):
                        entries = rows
                        break
                except OSError:
                    continue
    blocked = {_withdrawn_key(e) for e in withdrawn}
    allowed = [e for e in entries if not e.get('withdrawn_at') and _withdrawn_key(e) not in blocked]
    if entries and not allowed:
        raise _AdmissionWithdrawn('admission withdrawn')
    if not entries and any(sid in resolved.name for _, sid in blocked):
        raise _AdmissionWithdrawn('admission withdrawn')
    return allowed


def read_source(path: Path, admission: dict | None = None) -> dict:
    # Lazy imports keep discovery itself free of runtime initialization.
    from wary.intake import chat_export_sources
    from wary.intake import claude_code
    from wary.intake import scrub
    # Callers can preload the load package while this module is imported as
    # a script sibling. Resolve the loader, not that package's __init__.
    native = personal_sources._sibling('load')
    inventory = _manifest_by_path()
    entries = _entries_for_path(path, inventory)
    if admission is not None:
        if admission not in entries:
            raise _AdmissionWithdrawn('admission is no longer active')
    elif len(entries) > 1:
        raise ValueError('archive has multiple admitted selections; collect the file to read each one')
    elif entries:
        admission = entries[0]
    if path.name == 'transcript.jsonl' and admission is None:
        sibling = path.with_name('transcript_full.jsonl')
        if sibling.exists():
            return read_source(sibling)
    source_bytes = path.read_bytes()
    file_sha = hashlib.sha256(source_bytes).hexdigest()
    if admission and admission['sha256'] != file_sha:
        raise ValueError('approved source hash mismatch; explicit re-admission required')
    raw = personal_sources.decode_source_bytes(source_bytes, path=path)
    native_path = personal_sources.native_path(path)
    subagent = False
    headless_extractor = False
    held_out = False
    scrub_flagged = False
    withdrawn = [e for rows in inventory.values() for e in rows if e.get('withdrawn_at')]
    blocked = {_withdrawn_key(e) for e in withdrawn}
    if not admission and any(e['sha256'] == file_sha for e in withdrawn):
        raise _AdmissionWithdrawn('admission withdrawn')
    def verify_identity(provider, session):
        ref = source_ref_for(str(path), provider, session)
        if ref and personal_sources.native_key(ref, session) in blocked:
            raise _AdmissionWithdrawn('admission withdrawn')
    def chat_export_provider(source_name: object) -> str:
        low = str(source_name or '').strip().lower()
        return 'antigravity-remote' if low == 'antigravity' else low

    if admission:
        kind = admission['kind']
        session = personal_sources._session(raw, admission, path)
        if admission.get('native_session_id', session) != session:
            raise ValueError('admitted native identity differs from the source')
        if kind in ('ChatGPT data export', 'Claude data export') and raw.lstrip().startswith('['):
            _, conv = personal_sources._select_export_conversation(raw, kind=kind, conversation_id=session)
            raw = json.dumps(conv, ensure_ascii=False)
        provider = (chat_export_provider(json.loads(raw)['conversation']['source']) if kind == 'Chat export' else
                    {'Codex session': 'codex', 'Claude Code session': 'claude-code',
                     'Antigravity session': 'antigravity', 'Gemini CLI session': 'gemini-cli',
                     'ChatGPT data export': 'chatgpt-export', 'Claude data export': 'claude-export'}[kind])
        messages = personal_sources._dialogue(raw, kind=kind, session=session)
        if not any(m['role'] == 'user' for m in messages):
            raise ValueError('personal source has no human dialogue')
    elif native_path.suffix.lower() == '.jsonl':
        first_line = next((line for line in raw.splitlines() if line.strip()), '')
        first = json.loads(first_line) if first_line else {}
        if first.get('type') == 'session_meta':
            provider = 'codex'
            payload = first.get('payload') or {}
            session = payload.get('id')
            src = payload.get('source')
            subagent = isinstance(src, dict) and 'subagent' in src
            verify_identity(provider, session)
            messages = native.codex_dialogue(raw)
        elif 'step_index' in first and ('created_at' in first or 'source' in first):
            provider = 'antigravity'
            # Path layout: <appDataDir>/brain/<conversation-id>/.system_generated/logs/transcript_full.jsonl
            uuid_match = UUID_RE.search(str(path))
            session = uuid_match.group(0).lower() if uuid_match else native_path.stem
            verify_identity(provider, session)
            _, messages, headless_extractor, subagent = antigravity_dialogue(raw)
        else:
            provider, session = 'claude-code', native_path.stem
            verify_identity(provider, session)
            if blocked:
                for line in raw.splitlines():
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict):
                        verify_identity(provider, row.get('sessionId'))
            messages = claude_code.claude_code_dialogue(raw)
    else:
        chat = json.loads(raw)
        if isinstance(chat, dict) and isinstance(chat.get('conversation'), dict):
            provider = chat_export_provider(chat['conversation']['source'])
            session = chat['conversation']['id']
            verify_identity(provider, session)
            messages = chat_export_sources.extract_messages(chat)
        else:
            if isinstance(chat, dict) and 'sessionId' in chat and isinstance(chat.get('messages'), list):
                provider = 'gemini-cli'
                session = str(chat['sessionId']).strip()
                verify_identity(provider, session)
                messages = personal_sources._dialogue(raw, kind='Gemini CLI session', session=session)
            elif isinstance(chat, dict) and 'mapping' in chat and 'current_node' in chat:
                provider = 'chatgpt-export'
                session, _ = personal_sources._select_export_conversation(raw, kind='ChatGPT data export')
                verify_identity(provider, session)
                messages = personal_sources._dialogue(raw, kind='ChatGPT data export', session=session)
            elif isinstance(chat, dict) and isinstance(chat.get('chat_messages'), list) and chat.get('uuid'):
                provider = 'claude-export'
                session, _ = personal_sources._select_export_conversation(raw, kind='Claude data export')
                verify_identity(provider, session)
                messages = personal_sources._dialogue(raw, kind='Claude data export', session=session)
            elif isinstance(chat, list):
                raise ValueError(
                    f'multi-conversation archive {path.name} requires single-conversation admission '
                    '(use wary admit --conversation-id <id> first)'
                )
            else:
                raise ValueError(f'unrecognized source JSON shape: {path.name}')
    for m in messages:
        for k, v in list(m.items()):
            if isinstance(v, datetime):
                m[k] = v.isoformat()
    projected_text = '\n\n'.join(m.get('text') or '' for m in messages)
    held_out = any(q in projected_text for q in native.HELD_OUT_QUOTES)
    title = personal_sources._title(raw, kind=kind, session=session, default=path.stem) if admission else ''
    review_item = dict(ref=admission['ref'], kind=kind, raw=raw, source_sha256=file_sha,
                       source_admission=dict(selection=personal_sources.SELECTION, source_sha256=file_sha,
                                             native_session_id=session)) if admission else None
    review_context = personal_sources.screen_review_context(review_item) if review_item else None
    review = {'review_context': review_context} if review_context is not None else {}
    scrub_flagged = scrub.screen_capture(
        raw if admission else projected_text, scrub.ScreenList.load(),
        metadata=(str(path.resolve()), title), cleaned=projected_text if admission else '',
        **review,
    ).flagged
    out = dict(path=str(path.resolve()), sha256=file_sha, provider=provider,
               session_id=session, messages=messages)
    if admission:
        out['source_ref'] = admission['ref']
    if subagent:
        out['subagent'] = True
    if headless_extractor:
        out['headless_extractor'] = True
    if held_out:
        out['held_out'] = True
    if scrub_flagged:
        out['scrub_flagged'] = True
    return out


def iter_observation_blocks(text: str):
    """Yield `(label, body, span_start, span_end)` from Markdown fences and ChatGPT `<CodeBlock>` wrappers."""
    seen_spans = set()
    for pattern in (FENCES, CODE_BLOCKS):
        for block in pattern.finditer(text):
            label = (block.group(1) or '').strip().lower()
            body = block.group(2)
            span = (block.start(), block.end())
            if span in seen_spans:
                continue
            if CONTRACT not in body and label != CONTRACT:
                continue
            # Ignore non-JSON markdown/code fences (e.g. ```markdown or ```python quoting the contract name).
            if label not in FENCE_LABELS and not body.lstrip().startswith('{'):
                continue
            seen_spans.add(span)
            yield label, body, block.start(), block.end()


def validate(value: dict) -> list[str]:
    issues = [f'missing:{k}' for k in sorted(FIELDS - value.keys())]
    if value.get('contract') != CONTRACT:
        issues.append('wrong_contract')
    for k in ('classifications', 'evidence', 'uncertainties'):
        if not isinstance(value.get(k), list):
            issues.append(f'not_list:{k}')
        elif k != 'evidence' and not all(isinstance(item, str) for item in value[k]):
            issues.append(f'not_text_list:{k}')
    if value.get('revises') is not None and not isinstance(value['revises'], str):
        issues.append('invalid_revision_reference')
    for k in ('observation', 'interpretation', 'suggested_handling'):
        if not isinstance(value.get(k), str):
            issues.append(f'not_text:{k}')
    if not isinstance(value.get('case_study'), dict):
        issues.append('invalid_case_study')
    else:
        cs = value['case_study']
        if (type(cs.get('candidate')) is not bool or not {'reason', 'outcome'} <= cs.keys()
                or any(cs.get(k) is not None and not isinstance(cs[k], str) for k in ('reason', 'outcome'))):
            issues.append('invalid_case_study_fields')
    for e in value.get('evidence', []) if isinstance(value.get('evidence'), list) else []:
        if not isinstance(e, dict) or not {'speaker', 'quote', 'source_ref', 'message_id', 'locator'} <= e.keys():
            issues.append('invalid_evidence_fields')
        elif not isinstance(e['quote'], str) or not e['quote']:
            issues.append('empty_evidence_quote')
        if isinstance(e, dict):
            for field in ('speaker', 'source_ref', 'message_id', 'locator'):
                if e.get(field) is not None and not isinstance(e[field], str):
                    issues.append(f'invalid_evidence_type:{field}')
    reaction = value.get('reaction')
    if reaction is not None and (not isinstance(reaction, dict) or
            not {'expression', 'target', 'meaning', 'meaning_basis'} <= reaction.keys() or
            not isinstance(reaction.get('expression'), str) or
            any(reaction.get(k) is not None and not isinstance(reaction[k], str) for k in ('target', 'meaning')) or
            reaction.get('meaning_basis') not in ('user_stated', 'inferred', 'unknown')):
        issues.append('invalid_reaction')
    return issues


def resolve_evidence(observation: dict, prior: list[dict], session: str | None) -> list[dict]:
    results = []
    for e in observation.get('evidence', []) if isinstance(observation.get('evidence'), list) else []:
        if not isinstance(e, dict):
            results.append(dict(status='invalid'))
            continue
        ref, quote = e.get('source_ref'), e.get('quote')
        if any(e.get(k) is not None and not isinstance(e[k], str)
               for k in ('speaker', 'source_ref', 'message_id', 'locator', 'quote')):
            results.append(dict(status='invalid_evidence_types'))
            continue
        is_self_ref = isinstance(ref, str) and ref.strip().lower() in ('current conversation', 'this conversation', 'this chat', 'current chat')
        if ref and not is_self_ref and (not session or session not in ref):
            results.append(dict(status='external_source_unresolved', source_ref=ref))
            continue
        matches = []
        norm_quote = quote.replace(r'\*', '*') if isinstance(quote, str) else ''
        for m in prior:
            haystack = m.get('text') or ''
            raw_haystack = m.get('raw_text') or haystack
            norm_haystack = haystack.replace(r'\*', '*')
            if not isinstance(quote, str) or not quote or (
                quote not in haystack and quote not in raw_haystack and norm_quote not in norm_haystack
            ):
                continue
            if e.get('message_id') and e['message_id'] != m.get('id'):
                continue
            speaker = str(e.get('speaker', '')).strip()
            speaker_lc = speaker.lower()
            if (owner.is_owner_role(speaker) or owner.is_owner_name(speaker) or speaker_lc == 'human') and m['role'] != 'user':
                continue
            if speaker_lc in ASSISTANT_SPEAKERS and m['role'] != 'assistant':
                continue
            origin = evidence_spans.quote_origin(m, quote)
            matches.append(dict(message_id=m.get('id'), at=m.get('at'), role=m['role'] if origin == 'speaker' else None,
                                origin=origin))
        # Multiple native matches remain ambiguous; copied mentions aren't a resolved anchor.
        status = 'ambiguous' if matches else 'unresolved'
        if len(matches) == 1 and matches[0]['message_id']:
            origin = matches[0]['origin']
            status = 'matched' if origin == 'speaker' else f'located_{origin}'
        results.append(dict(status=status, matches=matches))
    return results


def admission_status(provider: str, subagent: bool = False, headless_extractor: bool = False,
                     held_out: bool = False, scrub_flagged: bool = False) -> dict:
    """Evaluate admission rules before any graph projection."""
    if headless_extractor:
        return dict(admitted=False, category='antigravity-headless-extractor',
                    reason='Synthetic headless extractor session (wary-extractor)')
    if subagent:
        return dict(admitted=False, category=f'{provider}-subagent',
                    reason=f'{provider} subagent thread; excluded from conversation graph ingestion')
    if held_out:
        return dict(admitted=False, category=f'{provider}-held-out',
                    reason='Source matches HELD_OUT_QUOTES fixture holdout rule')
    if scrub_flagged:
        return dict(admitted=False, category=f'{provider}-scrub-flagged',
                    reason='Source dialogue flagged by Scrub screen list')
    if provider == 'codex':
        return dict(admitted=True, category='codex-session',
                    rule='Configured local Codex session source')
    if provider == 'claude-code':
        return dict(admitted=True, category='claude-code-session',
                    rule='Configured local Claude Code session source')
    if provider in ('chatgpt', 'claude', 'gemini', 'muse', 'grok', 'antigravity-remote'):
        return dict(admitted=True, category='chat-export',
                    rule='Exported chat archive')
    if provider == 'gemini-cli':
        return dict(admitted=True, category='gemini-cli-session',
                    rule='Configured local Gemini CLI session source')
    if provider == 'chatgpt-export':
        return dict(admitted=True, category='chatgpt-data-export',
                    rule='Exported ChatGPT conversation archive')
    if provider == 'claude-export':
        return dict(admitted=True, category='claude-data-export',
                    rule='Exported Claude conversation archive')
    if provider == 'antigravity':
        return dict(admitted=True, category='antigravity-interactive',
                    rule='Interactive Antigravity brain transcript (excluding subagents and headless extractors)')
    return dict(admitted=False, category=provider,
                reason='Standalone artifact or unapproved source category')


def collect_standalone(paths: list[Path]) -> tuple[list[dict], list[dict]]:
    """Collect standalone `interaction-observation-v1` JSON or Markdown artifacts from `data/runs/`."""
    cases, issues = [], []
    by_key = {}
    for path in paths:
        try:
            raw = path.read_text(encoding='utf-8')
        except Exception as exc:
            issues.append(dict(source_path=str(path), status='standalone_unreadable', error=str(exc)))
            continue
        file_sha = digest(raw)
        extracted = []
        if path.suffix.lower() == '.md':
            for _, body, start, end in iter_observation_blocks(raw):
                extracted.append((body, start, end))
        else:
            try:
                parsed = json.loads(raw)
            except ValueError as exc:
                issues.append(dict(source_path=str(path.resolve()), status='invalid_json', error=str(exc)))
                continue
            if isinstance(parsed, dict) and parsed.get('contract') == CONTRACT:
                extracted.append((json.dumps(parsed, ensure_ascii=False, sort_keys=True), 0, len(raw)))
            elif isinstance(parsed, dict) and isinstance(parsed.get('observations'), list):
                for item in parsed['observations']:
                    if isinstance(item, dict):
                        extracted.append((json.dumps(item, ensure_ascii=False, sort_keys=True), 0, len(raw)))
            elif isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, dict) and item.get('contract') == CONTRACT:
                        extracted.append((json.dumps(item, ensure_ascii=False, sort_keys=True), 0, len(raw)))
        for body, start, end in extracted:
            try:
                obs = json.loads(body)
                if not isinstance(obs, dict):
                    raise ValueError('observation_not_object')
            except ValueError as exc:
                issues.append(dict(source_path=str(path.resolve()), status='invalid_json', error=str(exc), raw=body))
                continue
            defects = validate(obs)
            payload_hash = digest(json.dumps(obs, ensure_ascii=False, sort_keys=True))
            key = f'standalone:{payload_hash}'
            occurrence = dict(source_path=str(path.resolve()), source_sha256=file_sha,
                              session_id=None, message_id=None, at=None,
                              span_start=start, span_end=end)
            if key in by_key:
                by_key[key]['occurrences'].append(occurrence)
                continue
            by_key[key] = dict(
                case_ref=key, observation=obs, validation_issues=defects,
                evidence_checks=resolve_evidence(obs, [], None),
                occurrences=[occurrence], review_status='unreviewed',
                learning_targets=dict(memory_usefulness=None, agent_behavior=None),
                training_eligible=False,
            )
    cases = list(by_key.values())
    return cases, issues


def link_revisions(cases: list[dict]) -> list[dict]:
    """Build deterministic revision links across collected observations using native `message_id` or `case_ref`."""
    by_msg = {}
    by_ref = {}
    by_path = {}
    for c in cases:
        by_ref[c['case_ref']] = c['case_ref']
        for occ in c.get('occurrences') or []:
            if occ.get('message_id'):
                by_msg.setdefault(occ['message_id'], []).append(c['case_ref'])
            if occ.get('source_path'):
                norm = Path(occ['source_path']).as_posix().lower()
                by_path.setdefault(norm, []).append(c['case_ref'])
    links = []
    for c in cases:
        rev = (c.get('observation') or {}).get('revises')
        if not isinstance(rev, str) or not rev.strip():
            continue
        target_refs = []
        if rev in by_ref:
            target_refs = [rev]
        elif rev in by_msg:
            target_refs = by_msg[rev]
        else:
            norm_rev = rev.replace('\\', '/').lower()
            for p, crefs in by_path.items():
                if p.endswith(norm_rev):
                    target_refs.extend(crefs)
        links.append(dict(
            case_ref=c['case_ref'],
            revises_raw=rev,
            resolved_targets=sorted(set(target_refs)),
        ))
    return links


def _manifest_by_path() -> dict[Path, list[dict]]:
    entries = personal_sources._entries(personal_sources.MANIFEST, owner.owner_name())
    by_path = {}
    for entry in entries:
        path = (personal_sources.ROOT / entry['path']).resolve()
        by_path.setdefault(path, []).append(entry)
    return by_path


def _collect(paths: list[Path], legacy: list[Path] = (), standalone: list[Path] = (),
             *, parse_cache_path: Path | None = None) -> dict:
    sources, cases, issues = [], {}, []
    admissions = _manifest_by_path()
    cache_sig = _cache_signature() if parse_cache_path is not None else ''
    cached_parse = _load_cache(parse_cache_path, expected_sig=cache_sig)
    cached_tx = cached_parse.get('transcripts', {}) if isinstance(cached_parse.get('transcripts'), dict) else {}
    cached_sa = cached_parse.get('standalone', {}) if isinstance(cached_parse.get('standalone'), dict) else {}
    next_tx: dict = {}
    next_sa: dict = {}
    parse_dirty = False
    requests = []
    for path in paths:
        try:
            requests.extend((path, entry) for entry in (_entries_for_path(path, admissions) or [None]))
        except _AdmissionWithdrawn:
            issues.append(dict(status='admission_withdrawn'))
    for path, entry in requests:
        cache_key = None
        stat_key = None
        if parse_cache_path is not None and entry is None:
            try:
                st = path.stat()
                cache_key = os.path.normcase(str(path.resolve()))
                stat_key = [st.st_mtime_ns, st.st_size]
            except OSError:
                cache_key = None
        hit = cached_tx.get(cache_key) if cache_key else None
        if (
            isinstance(hit, dict)
            and hit.get('stat') == stat_key
            and isinstance(hit.get('source'), dict)
            and isinstance(hit.get('cases'), list)
            and isinstance(hit.get('issues'), list)
        ):
            next_tx[cache_key] = hit
            sources.append(dict(hit['source']))
            issues.extend(dict(item) for item in hit['issues'])
            for item in hit['cases']:
                key = item['case_ref']
                if key in cases:
                    cases[key]['occurrences'].extend(dict(o) for o in item['occurrences'])
                else:
                    cases[key] = copy.deepcopy(item)
            continue
        try:
            source = read_source(path, entry) if entry else read_source(path)
        except _AdmissionWithdrawn:
            issues.append(dict(status='admission_withdrawn'))
            continue
        except Exception as exc:
            issues.append(dict(source_path=str(path), status='source_unreadable', error=str(exc),
                               error_type=type(exc).__name__))
            continue
        sources.append(source)
        file_issues: list[dict] = []
        file_cases: dict[str, dict] = {}
        if source.get('scrub_flagged') or source.get('held_out'):
            file_issues.append(dict(source_path=source['path'], status='source_withheld'))
        else:
            for i, m in enumerate(source['messages']):
                if m['role'] != 'assistant':
                    continue
                for label, body, start, end in iter_observation_blocks(m['text']):
                    occurrence = dict(source_path=source['path'], source_sha256=source['sha256'],
                                      session_id=m.get('session_id') or source['session_id'],
                                      message_id=m.get('id'), at=m.get('at'),
                                      span_start=start, span_end=end)
                    if evidence_spans.range_origin(m, start, end) != 'speaker':
                        file_issues.append(dict(**occurrence, status='observation_outside_assistant_text'))
                        continue
                    try:
                        observation = json.loads(body)
                        if not isinstance(observation, dict):
                            raise ValueError('observation_not_object')
                    except ValueError as exc:
                        file_issues.append(dict(**occurrence, status='invalid_json', error=str(exc), raw=body))
                        continue
                    defects = validate(observation)
                    if not m.get('id'):
                        file_issues.append(dict(**occurrence, status='native_message_id_missing', observation=observation))
                        continue
                    # Native message identity plus the exact payload: never extraction numbering.
                    key = ':'.join((source['provider'], m['id'], digest(body)))
                    if key in file_cases:
                        file_cases[key]['occurrences'].append(occurrence)
                        continue
                    file_cases[key] = dict(case_ref=key, observation=observation, validation_issues=defects,
                        evidence_checks=resolve_evidence(observation, source['messages'][:i], occurrence['session_id']),
                        occurrences=[occurrence], review_status='unreviewed',
                        learning_targets=dict(memory_usefulness=None, agent_behavior=None),
                        review_questions=dict(memory_usefulness=[
                            'Which actual task, candidate memory and delivered context does this concern?',
                            'What native feedback supports helps, neutral or misleads for that candidate?'],
                            agent_behavior=[
                            'What did the agent do, what did the owner correct or endorse, and what outcome followed?',
                            'Which action or interpretation should change, under which conditions?',
                            'Does this support transfer to another situation, or only the original case?']),
                        training_eligible=False)
        issues.extend(file_issues)
        for key, item in file_cases.items():
            if key in cases:
                cases[key]['occurrences'].extend(dict(o) for o in item['occurrences'])
            else:
                cases[key] = copy.deepcopy(item)
        if cache_key and stat_key is not None:
            src_summary = {k: v for k, v in source.items() if k != 'messages'}
            src_summary['message_count'] = len(source.get('messages') or [])
            next_tx[cache_key] = {
                'stat': stat_key,
                'source': src_summary,
                'cases': list(file_cases.values()),
                'issues': file_issues,
            }
            parse_dirty = True
    def artifact_paths(requested):
        for path in requested:
            try:
                if _entries_for_path(path, admissions):
                    issues.append(dict(status='use_named_native_source'))
                    continue
            except _AdmissionWithdrawn:
                issues.append(dict(status='admission_withdrawn'))
                continue
            yield path

    if standalone:
        sa_paths = list(artifact_paths(standalone))
        if parse_cache_path is not None:
            sa_by_key: dict[str, dict] = {}
            standalone_issues: list[dict] = []
            for sp in sa_paths:
                skey = None
                sstat = None
                try:
                    sst = sp.stat()
                    skey = os.path.normcase(str(sp.resolve()))
                    sstat = [sst.st_mtime_ns, sst.st_size]
                except OSError:
                    skey = None
                shit = cached_sa.get(skey) if skey else None
                if (
                    isinstance(shit, dict)
                    and shit.get('stat') == sstat
                    and isinstance(shit.get('cases'), list)
                    and isinstance(shit.get('issues'), list)
                ):
                    next_sa[skey] = shit
                    one_cases = copy.deepcopy(shit['cases'])
                    one_issues = [dict(x) for x in shit['issues']]
                else:
                    one_cases, one_issues = collect_standalone([sp])
                    if skey and sstat is not None:
                        next_sa[skey] = {'stat': sstat, 'cases': copy.deepcopy(one_cases),
                                         'issues': [dict(x) for x in one_issues]}
                        parse_dirty = True
                standalone_issues.extend(one_issues)
                for sc in one_cases:
                    ckey = sc['case_ref']
                    if ckey in sa_by_key:
                        sa_by_key[ckey]['occurrences'].extend(dict(o) for o in sc['occurrences'])
                    else:
                        sa_by_key[ckey] = sc
            standalone_cases = list(sa_by_key.values())
        else:
            standalone_cases, standalone_issues = collect_standalone(sa_paths)
        issues.extend(standalone_issues)
        # Deduplicate standalone files whose exact observation payload already exists in a transcript emission.
        transcript_payload_hashes = {
            digest(json.dumps(c['observation'], ensure_ascii=False, sort_keys=True)): c
            for c in cases.values()
        }
        for sc in standalone_cases:
            p_hash = digest(json.dumps(sc['observation'], ensure_ascii=False, sort_keys=True))
            if p_hash in transcript_payload_hashes:
                transcript_payload_hashes[p_hash]['occurrences'].extend(sc['occurrences'])
            else:
                cases[sc['case_ref']] = sc
    if parse_cache_path is not None and (parse_dirty or set(next_tx) != set(cached_tx) or set(next_sa) != set(cached_sa)):
        _save_cache(parse_cache_path, sig=cache_sig, entries={'transcripts': next_tx, 'standalone': next_sa})
    previous = []
    for path in artifact_paths(legacy):
        try:
            raw = path.read_text(encoding='utf-8')
            previous.append(dict(source_path=str(path.resolve()), sha256=digest(raw), text=raw,
                                 review_status='existing_case_reference', training_eligible=False))
        except Exception as exc:
            issues.append(dict(source_path=str(path), status='legacy_unreadable', error=str(exc)))
    out = dict(contract='wary-casebook-v1', cases=list(cases.values()), sources=sources,
               legacy_cases=previous, issues=issues,
               coverage=dict(requested_sources=len(paths), read_sources=len(sources),
                             observations=len(cases), legacy_references=len(previous)),
               authority='review input; no automatic gold labels, training admission or graph writes')
    if standalone:
        out['coverage']['standalone_files'] = len(standalone)
        out['revision_links'] = link_revisions(out['cases'])
    return out


def discover_candidate_paths(
    codex_root: Path | None = None,
    claude_root: Path | None = None,
    antigravity_root: Path | None = None,
    sources_root: Path | None = None,
    runs_root: Path | None = None,
    *,
    cache_path: Path | None = None,
) -> dict:
    """Fast substring scan for files containing `interaction-observation-v1` across all configured stores."""
    home = Path.home()
    codex_root = codex_root if codex_root is not None else home / '.codex/sessions'
    claude_root = claude_root if claude_root is not None else home / '.claude/projects'
    antigravity_root = antigravity_root if antigravity_root is not None else home / '.gemini/antigravity/brain'
    sources_root = sources_root if sources_root is not None else ROOT / 'sources'
    runs_root = runs_root if runs_root is not None else ROOT / 'data/runs'

    transcripts: list[Path] = []
    standalone: list[Path] = []
    issues = []
    size_limit = 80_000_000  # Avoid loading an unbounded transcript merely to discover flags.

    inventory = _manifest_by_path()
    withdrawn_entries = [e for rows in inventory.values() for e in rows if e.get('withdrawn_at')]
    withdrawals = bool(withdrawn_entries)
    try:
        mst = personal_sources.MANIFEST.stat()
        manifest_sig = f'{mst.st_mtime_ns}:{mst.st_size}'
    except OSError:
        manifest_sig = 'absent'
    skip_sig = digest(','.join(sorted(SKIP_RUN_DIRS)))[:12]
    scan_sig = f'v={SCAN_CACHE_VERSION}|contract={CONTRACT}|limit={size_limit}|manifest={manifest_sig}|skip={skip_sig}'
    cached_files = _load_cache(cache_path, expected_sig=scan_sig)
    next_cache: dict = {}
    cache_dirty = False

    def _has_contract(p: Path, *, native=True, mtime_ns: int | None = None, size: int | None = None) -> bool:
        nonlocal cache_dirty
        try:
            entries = _entries_for_path(p, inventory) if inventory else []
            if mtime_ns is None or size is None:
                st = p.stat()
                mtime_ns, size = st.st_mtime_ns, st.st_size
            ckey = os.path.normcase(str(p)) if cache_path is not None else None
            needs_native_check = bool(native and (entries or withdrawals))
            if ckey is not None:
                hit = cached_files.get(ckey)
                if isinstance(hit, list) and len(hit) == 4 and hit[0] == mtime_ns and hit[1] == size:
                    if not (hit[2] and needs_native_check):
                        next_cache[ckey] = hit
                        if hit[3] is not None:
                            issues.append(dict(hit[3]))
                        return bool(hit[2])
            if size > size_limit:
                issue = dict(source_path=str(p), status='discovery_size_limit', size=size, limit=size_limit)
                issues.append(issue)
                if ckey is not None:
                    next_cache[ckey] = [mtime_ns, size, False, issue]
                    cache_dirty = True
                return False
            has_bytes = _file_contains_contract(p, size_limit)
            if not has_bytes:
                if ckey is not None:
                    next_cache[ckey] = [mtime_ns, size, False, None]
                    cache_dirty = True
                return False
            if needs_native_check:
                # Inspect only the selected native dialogue after verifying identity.
                return any(CONTRACT in m.get('text', '') for entry in (entries or [None])
                           for m in read_source(p, entry)['messages'])
            if ckey is not None:
                next_cache[ckey] = [mtime_ns, size, True, None]
                cache_dirty = True
            return True
        except _AdmissionWithdrawn:
            issues.append(dict(status='discovery_withheld'))
            return False
        except (OSError, ValueError, TypeError, KeyError) as exc:
            issues.append(dict(source_path=str(p), status='discovery_unreadable', error=str(exc)))
            return False

    for root in (codex_root, claude_root):
        if root and root.is_dir():
            for p, mtime_ns, size in _iter_scandir_files(root, skip_dirs={'subagents'}, suffixes=('.jsonl',)):
                if _has_contract(p, mtime_ns=mtime_ns, size=size):
                    transcripts.append(p)

    if antigravity_root and antigravity_root.is_dir():
        try:
            with os.scandir(antigravity_root) as it:
                conv_dirs = sorted((e for e in it if e.is_dir(follow_symlinks=False)), key=lambda e: e.name)
        except OSError:
            conv_dirs = []
        for entry in conv_dirs:
            p = Path(entry.path) / '.system_generated' / 'logs' / 'transcript_full.jsonl'
            try:
                st = p.stat()
            except OSError:
                continue
            if _has_contract(p, mtime_ns=st.st_mtime_ns, size=st.st_size):
                transcripts.append(p)

    if sources_root and sources_root.is_dir():
        for p, mtime_ns, size in _iter_scandir_files(
            sources_root,
            skip_dirs={'articles', '_incoming', '.git'},
            suffixes=('.json', '.jsonl'),
            skip_names={'manifest.json'},
        ):
            if _has_contract(p, mtime_ns=mtime_ns, size=size):
                transcripts.append(p)

    if runs_root and runs_root.is_dir():
        for p, mtime_ns, size in _iter_scandir_files(
            runs_root,
            skip_dirs=SKIP_RUN_DIRS,
            skip_dir_prefix='applied-',
            suffixes=('.json', '.md'),
            skip_name_contains='casebook',
        ):
            if _has_contract(p, native=False, mtime_ns=mtime_ns, size=size):
                standalone.append(p)

    seen = {p.resolve() for p in transcripts}
    seen.update(Path(item['source_path']).resolve() for item in issues if item.get('source_path'))
    for path in inventory:
        if path not in seen and _has_contract(path):
            transcripts.append(path)
    if cache_path is not None and (cache_dirty or set(next_cache) != set(cached_files)):
        _save_cache(cache_path, sig=scan_sig, entries=next_cache)
    return dict(transcripts=transcripts, standalone=standalone, issues=issues)


def source_ref_for(path_str: str | None, provider: str, session_id: str | None) -> str | None:
    """Resolve the canonical Wary Engine `ref` (`codex:...`, `claude-code:...`, `antigravity:...`,
    `antigravity-remote:...`, `chatgpt-native:...`, `claude-web:...`, `gemini-web:...`, `muse-web:...`,
    `grok-web:...`, `chatgpt-export:...`, `claude-export:...`, `gemini-cli:...`) for a source path and session ID."""
    if not session_id:
        return None
    if provider == 'claude-code':
        return f'claude-code:{session_id}'
    if provider == 'chatgpt':
        return f'chatgpt-native:{session_id}'
    if provider == 'claude':
        return f'claude-web:{session_id}'
    if provider == 'gemini':
        return f'gemini-web:{session_id}'
    if provider == 'muse':
        return f'muse-web:{session_id}'
    if provider == 'grok':
        return f'grok-web:{session_id}'
    if provider == 'antigravity':
        return f'antigravity:{session_id}'
    if provider == 'antigravity-remote':
        return f'antigravity-remote:{session_id}'
    if provider == 'codex' and path_str:
        p = Path(path_str)
        parts = p.parts
        if 'sessions' in parts:
            idx = len(parts) - 1 - parts[::-1].index('sessions')
            rel = Path(*parts[idx + 1:]).as_posix()
            if rel:
                return f'codex:{rel}'
        return f'codex:{p.name}'
    return f'{provider}:{session_id}'


def _turns_roots(turns_root: Path = TURNS_ROOT) -> tuple[Path, ...]:
    """Return ordered, deduplicated turn-receipt roots to scan (primary first, plus configured archives)."""
    primary = Path(turns_root)
    roots: list[Path] = [primary]
    # Explicit caller overrides (e.g. isolated unit tests) stay scoped strictly to their given root.
    if primary == TURNS_ROOT:
        raw_env = (owner.env('EXTRA_TURNS_ROOTS') or '').strip()
        if raw_env:
            for part in re.split(rf'[\r\n]+|{re.escape(os.pathsep)}', raw_env):
                part = part.strip()
                if part:
                    roots.append(Path(part).expanduser())
        cfg_cs = owner.load_config().get('case_studies')
        if isinstance(cfg_cs, dict):
            extra_cfg = cfg_cs.get('extra_turns_roots')
            if isinstance(extra_cfg, (list, tuple)):
                for item in extra_cfg:
                    if isinstance(item, str) and item.strip():
                        roots.append(Path(item.strip()).expanduser())
    out: list[Path] = []
    seen: set[str] = set()
    for candidate in roots:
        try:
            key = os.path.normcase(str(candidate.resolve()))
        except OSError:
            key = os.path.normcase(str(candidate))
        if key not in seen:
            seen.add(key)
            out.append(candidate)
    return tuple(out)


def match_turn_receipts(target_session_id: str | None, message_id: str | None, quote: str,
                        turns_root: Path = TURNS_ROOT) -> list[dict]:
    """Join a verified user message anchor against saved hook turn receipts in `data/state/memory/turns/<session_id>/`."""
    if not isinstance(target_session_id, str) or not re.fullmatch(r'[\w.-]+', target_session_id):
        return []
    matched = []
    seen_files: set[str] = set()
    norm_quote = quote.replace(r'\*', '*') if isinstance(quote, str) else ''
    compact_quote = ' '.join(norm_quote.split()) if norm_quote else ''
    for root in _turns_roots(turns_root):
        if not root.is_dir():
            continue
        tdir = root / target_session_id
        if tdir.resolve().parent != root.resolve() or not tdir.is_dir():
            continue
        for tf in sorted(tdir.glob('*.json')):
            if tf.name in seen_files:
                continue
            try:
                td = json.loads(tf.read_text(encoding='utf-8'))
            except Exception:
                continue
            if td.get('status') == 'duplicate':
                continue
            hi = td.get('hook_input') or {}
            inp = (td.get('input') or {}).get('text') or hi.get('prompt') or td.get('prompt') or ''
            raw_prompt = hi.get('prompt') or td.get('prompt') or ''
            hit = False
            match_basis = None
            if message_id and (hi.get('turn_id') == message_id or hi.get('prompt_id') == message_id):
                hit = True
                match_basis = 'native_turn_id'
            elif isinstance(quote, str) and len(quote) >= 4:
                haystacks = (inp, raw_prompt)
                if any(
                    quote in hay
                    or (norm_quote and norm_quote in hay.replace(r'\*', '*'))
                    or (compact_quote and compact_quote in ' '.join(hay.replace(r'\*', '*').split()))
                    for hay in haystacks if isinstance(hay, str) and hay
                ):
                    hit = True
                    match_basis = 'exact_quote_in_prompt'
            if hit:
                seen_files.add(tf.name)
                kept_raw = td.get('kept')
                kept_records = [
                    k.get('record') if isinstance(k, dict) else k
                    for k in (kept_raw if isinstance(kept_raw, list) else [])
                ]
                omitted_raw = td.get('omitted')
                omitted_count = omitted_raw if isinstance(omitted_raw, int) else len(omitted_raw or [])
                cand_raw = td.get('candidates')
                cand_count = cand_raw if isinstance(cand_raw, int) else len(cand_raw or [])
                queries_raw = td.get('queries')
                matched.append(dict(
                    receipt_path=str(tf.relative_to(ROOT).as_posix() if tf.is_relative_to(ROOT) else tf.resolve()),
                    match_basis=match_basis,
                    turn_id=hi.get('turn_id') or hi.get('prompt_id'),
                    status=td.get('status'),
                    kept_records=kept_records,
                    omitted_count=omitted_count,
                    candidate_count=cand_count,
                    query_count=len(queries_raw) if isinstance(queries_raw, list) else 0,
                ))
    return matched


_POSITIVE_RESONANCE_PHRASES: tuple[str, ...] = (
    'i like that',
    'high value',
    'great insight',
    'music to my ears',
    'glad i called',
    'you did good',
    'good looks',
    'good man',
    'heads up change',
    'heads up play',
    'nailed it',
    'spot on',
    'let it be so',
    'love that',
    'well aligned',
    'nice one',
    'clean improvement',
    'beauty',
    'ideal',
)
_POSITIVE_RESONANCE_RE = re.compile(
    r'\b(?:' + '|'.join(re.escape(p).replace(r'\ ', r'\s+') for p in _POSITIVE_RESONANCE_PHRASES) + r')\b',
    re.IGNORECASE,
)
_POSITIVE_RESONANCE_EMOJIS: tuple[str, ...] = (
    '🤜🤛', '🤙', '🍻', '🥂', '🔥', '🎯', '👏', '🙌', '💯', '🎉', '❤️', '😂', '🤣',
)
_NEGATIVE_REACTION_EMOJIS: tuple[str, ...] = (
    '😅', '😓', '😳', '😪', '😬', '👎', '😒', '🙄',
)
_CLAUSE_NEGATION_RE = re.compile(
    r"\b(?:not|never|hardly|scarcely|far\s+from|isn'?t|wasn'?t|aren'?t|don'?t|doesn'?t|didn'?t|"
    r"wouldn'?t|shouldn'?t|couldn'?t)\b"
    r"(?:\s+(?:really|quite|very|so|at\s+all|an?|the|think(?:\s+(?:it|that|you))?|feel(?:\s+like)?)){0,4}\s*$",
    re.IGNORECASE,
)
_USER_STATED_NEGATIVE_MEANING_RE = re.compile(
    r'\b(?:negative|sarcas\w*|ironic\w*|criti\w*|reject\w*|not\s+(?:a\s+)?(?:positive|praise|resonance|compliment)|'
    r'no\s+(?:praise|resonance|compliment)|non[- ]?positive)\b',
    re.IGNORECASE,
)


def _has_unnegated_positive_cue(text: str) -> bool:
    """True when any word-bounded positive resonance cue appears without local clause negation."""
    for match in _POSITIVE_RESONANCE_RE.finditer(text):
        window_start = max(0, match.start() - 56)
        prefix = text[window_start:match.start()]
        # Restrict negation lookback to the current clause.
        clause_prefix = re.split(r'[.!?;:\n,]', prefix)[-1]
        if not _CLAUSE_NEGATION_RE.search(clause_prefix):
            return True
    return False


def classify_observation_act(observation: dict) -> tuple[str, str | None]:
    """Deterministically map an observation's classifications and reaction to a Layer 1 user-authored edge kind
    (`CORRECTION`, `RESONANCE`, `REACTION`, `REQUIREMENT`, or `PREFERENCE`) and optional reaction valence."""
    cls_tokens = ' | '.join(str(x).lower() for x in (observation.get('classifications') or []))
    rx = observation.get('reaction') if isinstance(observation.get('reaction'), dict) else None
    rx_expr = str((rx or {}).get('expression') or '').lower()
    rx_meaning = str((rx or {}).get('meaning') or '').lower()
    rx_user_stated_positive = (
        str((rx or {}).get('meaning_basis') or '').lower() == 'user_stated'
        and any(w in rx_meaning for w in ('resonance', 'praise', 'compliment', 'positive'))
        and not bool(_USER_STATED_NEGATIVE_MEANING_RE.search(rx_meaning))
    )

    is_correction = any(
        w in cls_tokens
        for w in ('correction', 'mission drift', 'mission-drift', 'priority inversion', 'unsupported interpretation')
    )
    has_neg_emoji = any(e in rx_expr for e in _NEGATIVE_REACTION_EMOJIS)
    has_pos_emoji = any(e in rx_expr for e in _POSITIVE_RESONANCE_EMOJIS) and not has_neg_emoji
    expr_is_resonance = (
        (not has_neg_emoji and _has_unnegated_positive_cue(rx_expr))
        or has_pos_emoji
    )
    has_positive_class = 'success' in cls_tokens or 'resonance' in cls_tokens
    is_positive_endorsement = has_positive_class or expr_is_resonance or rx_user_stated_positive
    if is_correction and not (has_positive_class and not any(w in cls_tokens for w in ('correction', 'failure'))):
        return 'CORRECTION', 'negative' if rx else None
    if is_positive_endorsement:
        return 'RESONANCE', 'positive'
    if 'requirement' in cls_tokens:
        return 'REQUIREMENT', None
    if 'preference' in cls_tokens:
        return 'PREFERENCE', None
    if rx is not None or 'reaction' in cls_tokens or 'concern' in cls_tokens or 'loss of confidence' in cls_tokens:
        valence = 'negative' if any(w in cls_tokens for w in ('failure', 'concern', 'loss of confidence', 'gap')) else 'unclear'
        return 'REACTION', valence
    return 'REFERENCE', None


def anchor_act(observation: dict, anchor: dict, user_anchors: list[dict]) -> tuple[str, str | None]:
    """Apply the proposed act only to the cited reaction or a sole user anchor."""
    reaction = observation.get('reaction') or {}
    expression = reaction.get('expression')
    if expression:
        if expression not in anchor['quote']:
            return 'REFERENCE', None
    elif len(user_anchors) != 1:
        return 'REFERENCE', None
    return classify_observation_act(observation)


def user_authored_statement(kind: str, quote: str, reaction: dict | None) -> str:
    """Build the Layer 1 `authored_by='user'` edge fact strictly from the owner's verified words (never model commentary)."""
    clean_quote = ' '.join(quote.split())
    who = owner.owner_name()
    text = f'{who} ({kind.lower()}): "{clean_quote}"'
    return text[:STATEMENT_LIMIT]


_POSIX_ROOT_DIRS = (
    'Users|home|etc|var|tmp|opt|root|usr|bin|sbin|dev|proc|sys|mnt|srv|lib|lib64|'
    'private|Volumes|Applications|Library'
)
LOCAL_PATH = re.compile(
    r'(?i)(?:'
    r'file:/|'
    r'(?<!\w)~[\\/]|'
    r'(?<![\w])[a-z]:[\\/]|'
    r'\\\\[^\\\s]+\\|'
    # Match real POSIX paths (/a/b, /etc, /tmp, /.env, /config.yaml) without
    # redacting single-segment slash commands like /wary-capture or /plan or version tokens like /v1.0.
    r'(?:^|[\s(\[{<,:;="\x27\x60])/(?!/)[^\s/]+/[^\s]*|'
    rf'(?:^|[\s(\[{{<,:;="\x27\x60])/(?:{_POSIX_ROOT_DIRS})(?=$|[\s/:,;.)\]}}"\x27\x60])|'
    r'(?:^|[\s(\[{<,:;="\x27\x60])/(?:\.[^\s/]+|[^\s/.]+\.[a-z][a-z0-9]{0,7})(?=$|[\s:,;.)\]}"\x27\x60])|'
    r'(?<![:\w/])/{2,}[^/\s]+/'
    r')'
)


def _path_id(path: str | Path) -> str:
    return digest(os.path.normcase(str(Path(path).resolve())))


def _pin_matches(row: dict, path: Path) -> bool:
    if row.get('source_path_id'):
        return row['source_path_id'] == _path_id(path)
    return bool(row.get('source_path') and _path_id(row['source_path']) == _path_id(path))


def _safe_fields(value, screen=None):
    """Convert operational path pointers to opaque locators and suppress embedded absolute paths."""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if key in ('path', 'source_path', 'receipt_path'):
                if item:
                    out[key + '_id'] = _path_id(item)
            elif not LOCAL_PATH.search(key) and not (screen and screen(key)):
                out[key] = _safe_fields(item, screen)
        return out
    if isinstance(value, list):
        return [_safe_fields(item, screen) for item in value]
    if screen and isinstance(value, str) and screen(value):
        return '[screened]'
    if isinstance(value, str) and LOCAL_PATH.search(value):
        return '[local path withheld]'
    return value


def _screen_list():
    from wary.intake import scrub
    screen_list = scrub.ScreenList.load()
    return lambda text: scrub.screen(text, screen_list).flagged


def _flagged(value, screen):
    if isinstance(value, str):
        return screen(value)
    if isinstance(value, dict):
        return any(screen(k) or _flagged(v, screen) for k, v in value.items())
    return isinstance(value, list) and any(_flagged(item, screen) for item in value)


def _observation_fields(value):
    obs = {k: v for k, v in value.items() if k in FIELDS | {'reaction', 'revises'}}
    obs['evidence'] = [{k: e[k] for k in ('speaker', 'quote', 'source_ref', 'message_id', 'locator') if k in e}
                       for e in obs['evidence']]
    obs['case_study'] = {k: obs['case_study'][k] for k in ('candidate', 'reason', 'outcome') if k in obs['case_study']}
    if isinstance(obs.get('reaction'), dict):
        obs['reaction'] = {k: obs['reaction'][k] for k in ('expression', 'target', 'meaning', 'meaning_basis')
                           if k in obs['reaction']}
    return obs


def _compact_casebook(result):
    # Source dialogue is private working input. The output holds the emitted
    # observation and citations only, including for empty and refused inputs.
    screen = _screen_list()
    sources = [{k: s[k] for k in ('path', 'sha256', 'provider', 'session_id', 'source_ref', 'scrub_flagged',
                                   'held_out', 'headless_extractor', 'subagent') if k in s}
               | {'message_count': s.get('message_count', len(s.get('messages') or []))} for s in result['sources']]
    legacy = [{k: item[k] for k in ('source_path', 'sha256', 'review_status', 'training_eligible') if k in item}
              for item in result['legacy_cases']]
    issues = []
    for issue in result['issues']:
        public = {k: issue[k] for k in ('source_path', 'status', 'size', 'limit', 'message_id', 'error_type') if k in issue}
        if 'error' in issue:
            public['error'] = 'approved source hash mismatch' if 'hash mismatch' in issue['error'] else public['status']
        issues.append(public)
    cases = []
    held_refs = set()
    held_sources = set()
    for c in result['cases']:
        if _flagged(c['observation'], screen) or c.get('validation_issues'):
            held_refs.add(c['case_ref'])
            held_sources.update((o.get('source_path'), o.get('session_id')) for o in c['occurrences'])
            issues.append(dict(case_ref=c['case_ref'], status='observation_withheld'))
            continue
        obs = _observation_fields(c['observation'])
        cases.append(dict(c, observation=obs))
    source_counts = {}
    for c in cases:
        for key in {(o.get('source_path'), o.get('session_id')) for o in c['occurrences']}:
            source_counts[key] = source_counts.get(key, 0) + 1
    for source in sources:
        if source.get('scrub_flagged') or source.get('held_out'):
            source['status'] = 'withheld'
        else:
            key = (source['path'], source.get('session_id'))
            count = source_counts.get(key, 0)
            source.update(case_count=count, status=('observations_withheld' if key in held_sources else
                                                   'observations_collected' if count else 'no_observations'))
    # Revision input can itself be a pasted path or a withheld observation.
    links = [r for r in result.get('revision_links', []) if r['case_ref'] not in held_refs and not _flagged(r, screen)]
    coverage = dict(result['coverage'], observations=len(cases),
                    admitted_observations=sum(bool(c.get('source_admission', {}).get('admitted')) for c in cases),
                    graph_projection_eligible=sum(bool(c.get('graph_projection_eligible')) for c in cases))
    return _safe_fields(dict(result, cases=cases, sources=sources, legacy_cases=legacy, issues=issues,
                             coverage=coverage, revision_links=links), screen)


def _admitted_inputs(refs):
    from wary.intake import scrub
    screen_list = scrub.ScreenList.load()
    admitted, failures = {}, {}
    if refs:
        try:
            inventory = _manifest_by_path()
        except (OSError, ValueError, TypeError, KeyError):
            return admitted, {'personal:manifest': 'admission_verification_failed'}
        blocked = {_withdrawn_key(e) for rows in inventory.values() for e in rows if e.get('withdrawn_at')}
        refused = {e['ref'] for rows in inventory.values() for e in rows if _withdrawn_key(e) in blocked}
        failures.update((ref, 'admission_withdrawn') for ref in refs & refused)
        for item in personal_sources.sources(refs - refused):
            ref = item['ref']
            if item.get('source_error'):
                failures[ref] = ('approved source hash mismatch' if 'hash mismatch' in item['source_error']
                                 else 'admission_verification_failed')
                continue
            if scrub.screen_source(item, screen_list, cleaned=item['cleaner'](item['raw'])).flagged:
                failures[ref] = 'scrub_flagged_source'
                continue
            rows = item['dialogue'](item['raw'])
            admitted[ref] = dict(path=item['source_admission']['native_path'], sha256=item['source_sha256'],
                                 session_id=item['source_admission']['native_session_id'],
                                 messages=[dict(m, n=i) for i, m in enumerate(rows, 1)])
    return admitted, failures


def _cited_by(case, anchor, src, role):
    src = _ensure_messages(src)
    if not src:
        return False
    session = src['session_id']
    local = (anchor.get('source_ref') or case.get('source_ref')) == case.get('source_ref')
    rows = src['messages']
    if local:
        emitters = {o['message_id'] for o in case.get('occurrences') or []
                    if o.get('message_id') and _pin_matches(o, Path(src['path']))}
        stop = next((i for i, m in enumerate(rows) if m.get('id') in emitters), 0)
        rows = rows[:stop]
    for e in (case.get('observation') or {}).get('evidence') or []:
        if not isinstance(e, dict) or e.get('quote') != anchor.get('quote'):
            continue
        if e.get('message_id') and e['message_id'] != anchor.get('message_id'):
            continue
        label = str(e.get('speaker') or '').strip()
        if not local and (not session or session not in str(e.get('source_ref') or '')):
            continue
        same_role = (label.lower() in ASSISTANT_SPEAKERS if role == 'assistant' else
                     owner.is_owner_name(label) or owner.is_owner_role(label) or label.lower() == 'human')
        if not same_role:
            continue
        check, = resolve_evidence(dict(evidence=[e]), rows, session)
        if check.get('status') == 'matched' and check['matches'][0]['message_id'] == anchor.get('message_id'):
            return True
    return False


def _speaker_message(anchor, src, role):
    src = _ensure_messages(src)
    if not src or not _pin_matches(anchor, Path(src['path'])):
        return None
    quote = anchor.get('quote')
    if not quote or quote == '[local path withheld]':
        return None
    return next((m for m in src['messages'] if m.get('id') == anchor.get('message_id') and m.get('role') == role
                 and quote in m.get('text', '') and evidence_spans.quote_origin(m, quote) == 'speaker'), None)


def _emitted_case(case, src):
    """A historically 'matched' flag may itself have been inside an attached document."""
    src = _ensure_messages(src)
    if not src:
        return False
    occurrences = {o.get('message_id') for o in case.get('occurrences') or []
                   if o.get('source_sha256') == src['sha256'] and _pin_matches(o, Path(src['path']))}
    for m in src['messages']:
        if m.get('id') not in occurrences or m.get('role') != 'assistant':
            continue
        for _, body, start, end in iter_observation_blocks(m['text']):
            if case['case_ref'].endswith(':' + digest(body)) and evidence_spans.range_origin(m, start, end) == 'speaker':
                original = json.loads(body)
                return (isinstance(original, dict) and not validate(original) and
                        case.get('observation') in (original, _safe_fields(_observation_fields(original))))
    return False


def build_training_events(cases: list[dict], turns_root: Path = TURNS_ROOT) -> list[dict]:
    """Recheck persisted anchors against admitted bytes before assigning either speaker an act."""
    refs = {a.get('source_ref') or c.get('source_ref') for c in cases
            for k in ('verified_user_anchors', 'verified_assistant_anchors') for a in c.get(k) or []}
    refs.update(c.get('source_ref') for c in cases)
    sources, _ = _admitted_inputs(refs)
    return _training_events(cases, turns_root, sources)


def _training_events(cases, turns_root, sources):
    """Build deterministic `wary-training-event-v1` ledger rows from collected cases."""
    events = []
    screen = _screen_list()
    for c in cases:
        if _flagged(c.get('observation') or {}, screen):
            continue
        occ = (c.get('occurrences') or [{}])[0]
        verified_emitter = not validate(c.get('observation') or {}) and _emitted_case(c, sources.get(c.get('source_ref')))
        obs = _observation_fields(c['observation']) if verified_emitter else {}

        def anchors(field, role):
            return [{k: a[k] for k in ('message_id', 'at', 'quote', 'source_ref', 'source_path', 'source_path_id',
                                        'cross_source_session') if k in a} | dict(origin='speaker', role=role)
                    for a in c.get(field) or [] if verified_emitter and
                    _cited_by(c, a, sources.get(a.get('source_ref') or c.get('source_ref')), role) and not _flagged(a.get('quote'), screen) and
                    _speaker_message(a, sources.get(a.get('source_ref') or c.get('source_ref')), role)]
        user_anchors = anchors('verified_user_anchors', 'user')
        assistant_anchors = anchors('verified_assistant_anchors', 'assistant')
        eligible = bool(c.get('graph_projection_eligible') and user_anchors)
        receipts = []
        seen_receipts = set()
        for a in user_anchors:
            target_sid = a.get('cross_source_session') or occ.get('session_id')
            for r in match_turn_receipts(target_sid, a.get('message_id'), a.get('quote', ''), turns_root=turns_root):
                if r['receipt_path'] not in seen_receipts:
                    seen_receipts.add(r['receipt_path'])
                    receipts.append(r)
        acts = {anchor_act(obs, anchor, user_anchors) for anchor in user_anchors}
        specific_acts = acts - {('REFERENCE', None)}
        kind, valence = next(iter(specific_acts)) if len(specific_acts) == 1 else ('REFERENCE', None)
        events.append(dict(
            contract=TRAINING_CONTRACT,
            event_id=c['case_ref'],
            session_id=occ.get('session_id'),
            source_ref=c.get('source_ref'),
            emitting_message_id=occ.get('message_id'),
            emitted_at=occ.get('at'),
            source_admission=c.get('source_admission'),
            graph_projection_eligible=eligible,
            projected_user_act_kind=kind if eligible else None,
            projected_user_valence=valence if eligible else None,
            verified_user_anchors=user_anchors,
            verified_assistant_anchors=assistant_anchors,
            hook_turn_receipts=receipts,
            model_nomination=dict(
                authored_by='model',
                feedback_state='proposed',
                classifications=obs.get('classifications') or [],
                observation=obs.get('observation') or '',
                interpretation=obs.get('interpretation') or '',
                case_study=obs.get('case_study') or {},
                suggested_handling=obs.get('suggested_handling') or '',
                uncertainties=obs.get('uncertainties') or [],
                reaction=obs.get('reaction'),
                revises=obs.get('revises'),
            ),
            learning_targets=c.get('learning_targets') or dict(memory_usefulness=None, agent_behavior=None),
            review_status=c.get('review_status', 'unreviewed'),
            training_eligible=bool(eligible and c.get('training_eligible', False)),
        ))
    return _safe_fields(events, screen)


def _annotate(result: dict) -> None:
    """Resolve anchors and eligibility identically for a named input and a discovery run."""
    source_meta = {
        (s['path'], s.get('session_id')): admission_status(
            s['provider'],
            subagent=bool(s.get('subagent')),
            headless_extractor=bool(s.get('headless_extractor')),
            held_out=bool(s.get('held_out')),
            scrub_flagged=bool(s.get('scrub_flagged')),
        )
        for s in result['sources']
    }
    source_by_key = {(s['path'], s.get('session_id')): s for s in result['sources']}
    for key, source in source_by_key.items():
        if source_meta[key]['admitted'] and not source.get('source_ref'):
            source_meta[key] = dict(admitted=False, category='unadmitted', reason='No current manifest admission')
    by_session = {}
    for s in result['sources']:
        sid = s.get('session_id')
        if sid:
            # Prefer main transcript over continuation or smaller snippet when indexing by session_id
            s_len = s.get('message_count', len(s.get('messages') or []))
            prev_len = by_session[sid].get('message_count', len(by_session[sid].get('messages') or [])) if sid in by_session else -1
            if s_len > prev_len:
                by_session[sid] = s
    admitted_count = 0
    verified_user_signal_count = 0
    for c in result['cases']:
        occ = (c.get('occurrences') or [{}])[0]
        source_key = (occ.get('source_path'), occ.get('session_id'))
        src_obj = source_by_key.get(source_key)
        adm = source_meta.get(source_key, admission_status('standalone'))
        c['source_admission'] = adm
        c['source_ref'] = (
            src_obj.get('source_ref') or source_ref_for(src_obj['path'], src_obj['provider'], src_obj.get('session_id'))
            if src_obj else None
        )
        if adm.get('admitted'):
            admitted_count += 1
        obs = c.get('observation') or {}
        evs = obs.get('evidence') if isinstance(obs.get('evidence'), list) else []
        checks = c.get('evidence_checks') or []
        cross_matches = []
        for idx, e in enumerate(evs):
            if idx >= len(checks) or checks[idx].get('status') != 'external_source_unresolved' or not isinstance(e, dict):
                continue
            ref = e.get('source_ref')
            if not isinstance(ref, str) or not ref:
                continue
            target_source = _ensure_messages(next((s for sid, s in by_session.items() if sid in ref), None))
            if target_source is not None:
                resolved = resolve_evidence(dict(evidence=[e]), target_source['messages'], target_source['session_id'])
                if resolved and resolved[0].get('status') == 'matched':
                    t_ref = target_source.get('source_ref') or source_ref_for(target_source['path'], target_source['provider'], target_source.get('session_id'))
                    m0 = dict(
                        resolved[0]['matches'][0],
                        quote=e.get('quote', ''),
                        locator=e.get('locator'),
                        source_ref=t_ref,
                        source_path=target_source['path'],
                        cross_source_session=target_source['session_id'],
                    )
                    cross_matches.append((idx, e, m0))
        if cross_matches:
            c['cross_source_evidence_matches'] = [dict(evidence_index=idx, **m0) for idx, _, m0 in cross_matches]

        user_matched = []
        assistant_matched = []
        seen_user = set()
        seen_asst = set()
        for idx, e in enumerate(evs):
            if idx >= len(checks) or not isinstance(e, dict) or checks[idx].get('status') != 'matched':
                continue
            m0 = dict(
                checks[idx]['matches'][0],
                quote=e.get('quote', ''),
                locator=e.get('locator'),
                source_ref=c['source_ref'],
                source_path=occ.get('source_path'),
            )
            speaker = str(e.get('speaker', '')).strip()
            speaker_lc = speaker.lower()
            dedup_key = (m0.get('source_ref'), m0.get('message_id'), m0.get('quote'))
            if owner.is_owner_role(speaker) or owner.is_owner_name(speaker) or speaker_lc == 'human':
                if dedup_key not in seen_user:
                    seen_user.add(dedup_key)
                    user_matched.append(m0)
            elif speaker_lc in ASSISTANT_SPEAKERS:
                if dedup_key not in seen_asst:
                    seen_asst.add(dedup_key)
                    assistant_matched.append(m0)

        for _, e, m0 in cross_matches:
            speaker = str(e.get('speaker', '')).strip()
            speaker_lc = speaker.lower()
            target_admitted = source_meta.get((m0['source_path'], m0['cross_source_session']), {}).get('admitted')
            dedup_key = (m0.get('source_ref'), m0.get('message_id'), m0.get('quote'))
            if (owner.is_owner_role(speaker) or owner.is_owner_name(speaker) or speaker_lc == 'human') and target_admitted:
                if dedup_key not in seen_user:
                    seen_user.add(dedup_key)
                    user_matched.append(m0)
            elif speaker_lc in ASSISTANT_SPEAKERS and target_admitted:
                if dedup_key not in seen_asst:
                    seen_asst.add(dedup_key)
                    assistant_matched.append(m0)

        c['verified_user_anchors'] = user_matched
        c['verified_assistant_anchors'] = assistant_matched
        c['graph_projection_eligible'] = bool(
            src_obj and src_obj.get('source_ref') and
            adm.get('admitted')
            and user_matched
            and not c.get('validation_issues')
        )
        if c['graph_projection_eligible']:
            verified_user_signal_count += 1

    result['revision_links'] = link_revisions(result['cases'])
    result['coverage']['admitted_observations'] = admitted_count
    result['coverage']['graph_projection_eligible'] = verified_user_signal_count


def collect(paths: list[Path], legacy: list[Path] = (), standalone: list[Path] = ()) -> dict:
    """Return only the observation payloads and bounded references needed for review."""
    result = _collect(paths, legacy, standalone)
    _annotate(result)
    return _compact_casebook(result)


def sync_casebook(output: Path = DEFAULT_CASEBOOK, training_output: Path | None = DEFAULT_TRAINING_EVENTS,
                  turns_root: Path = TURNS_ROOT, **discover_kwargs) -> dict:
    scan_cache_path = discover_kwargs.pop('cache_path', output.parent / 'scan_cache.json')
    parse_cache_path = None if scan_cache_path is None else output.parent / 'parse_cache.json'
    discovered = discover_candidate_paths(cache_path=scan_cache_path, **discover_kwargs)
    legacy = sorted((ROOT / 'fixtures').glob('*.yaml')) if (ROOT / 'fixtures').is_dir() else []
    result = _collect(discovered['transcripts'], legacy=legacy, standalone=discovered['standalone'],
                      parse_cache_path=parse_cache_path)
    result['issues'].extend(discovered['issues'])
    unreadable = [i for i in result['issues'] if i['status'] == 'source_unreadable']
    if unreadable and not result['sources']:
        error_types = ', '.join(sorted({i['error_type'] for i in unreadable}))
        raise RuntimeError(f'Casebook refresh read no transcripts ({len(unreadable)} failed: {error_types}). '
                           'Previous casebook and learning events were retained.')
    _annotate(result)
    sources = {s['source_ref']: s for s in result['sources']
               if s.get('source_ref') and not (s.get('scrub_flagged') or s.get('held_out'))}
    persisted = _compact_casebook(result)
    events = _training_events(persisted['cases'], turns_root, sources)
    if training_output is not None:
        training_output.parent.mkdir(parents=True, exist_ok=True)
        training_output.write_text(''.join(json.dumps(e, ensure_ascii=False) + '\n' for e in events), encoding='utf-8')
    persisted['coverage'].update(training_events_written=len(events),
                                 cases_with_turn_receipts=sum(bool(e['hook_turn_receipts']) for e in events),
                                 turn_receipts_linked=sum(len(e['hook_turn_receipts']) for e in events))
    persisted['synced_at'] = datetime.now(timezone.utc).isoformat(timespec='seconds')
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(persisted, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return persisted


def _validate_group(group: str) -> str:
    """Validate that `group` is a `wary-dev-*` group or an owner-approved durable destination in `data/state/destinations.json`."""
    from wary.graph import records
    return records.dev_group(group)


def _committed_refs(group: str) -> set[str]:
    """Read committed `source_ref` entries from `data/state/record-projection/<group>/projected.jsonl`."""
    ledger_path = ROOT / 'data/state/record-projection' / _validate_group(group) / 'projected.jsonl'
    if not ledger_path.exists():
        return set()
    refs = set()
    for line in ledger_path.read_text(encoding='utf-8').splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            if row.get('status') == 'committed' and row.get('ref'):
                refs.add(row['ref'])
        except ValueError:
            continue
    return refs


def plan_observation_projections(cases: list[dict], committed_refs: set[str] | None = None,
                                 refs_filter: set[str] | None = None, *,
                                 verified_dialogue: dict | None = None) -> tuple[list[dict], list[dict]]:
    """Deterministically plan Layer 1 (`authored_by='user'`) graph records from eligible `interaction-observation-v1`
    cases while keeping Layer 2 (`authored_by='model'`, `feedback_state='proposed'`) strictly in attributed metadata."""
    screen = _screen_list()
    planned = []
    skipped = []

    for c in cases:
        if not c.get('graph_projection_eligible'):
            skipped.append(dict(case_ref=c['case_ref'], reason='not_graph_projection_eligible'))
            continue
        obs = c.get('observation') or {}
        if not isinstance(obs, dict) or validate(obs):
            skipped.append(dict(case_ref=c['case_ref'], reason='invalid_observation'))
            continue
        if _flagged(obs, screen):
            skipped.append(dict(case_ref=c['case_ref'], reason='scrub_flagged_observation'))
            continue
        obs = _safe_fields(_observation_fields(obs))
        rx = obs.get('reaction') if isinstance(obs.get('reaction'), dict) else None
        target_topic = ' '.join(str((rx or {}).get('target') or '').split()).strip()
        if not target_topic:
            cls_list = [str(x).strip() for x in (obs.get('classifications') or []) if str(x).strip()]
            target_topic = cls_list[0] if cls_list else 'interaction observation'
        target_topic = target_topic[:160]

        user_anchors = c.get('verified_user_anchors') or []
        for anchor in user_anchors:
            ref = anchor.get('source_ref') or c.get('source_ref')
            msg_id = anchor.get('message_id')
            quote = anchor.get('quote') or ''
            at_str = anchor.get('at')
            path_id = anchor.get('source_path_id')
            if not path_id and anchor.get('source_path'):
                path_id = _path_id(anchor['source_path'])
            if refs_filter is not None and ref not in refs_filter:
                continue
            if not ref or not msg_id or not quote or not at_str:
                skipped.append(dict(case_ref=c['case_ref'], source_ref=ref, message_id=msg_id,
                                    reason='incomplete_user_anchor'))
                continue
            if committed_refs is not None and ref not in committed_refs:
                skipped.append(dict(case_ref=c['case_ref'], source_ref=ref, message_id=msg_id,
                                    reason='source_not_yet_in_projection_ledger'))
                continue
            if screen(quote) or LOCAL_PATH.search(quote):
                skipped.append(dict(case_ref=c['case_ref'], source_ref=ref, message_id=msg_id,
                                    reason='scrub_flagged_quote'))
                continue
            try:
                valid_at = datetime.fromisoformat(str(at_str).replace('Z', '+00:00'))
            except ValueError:
                skipped.append(dict(case_ref=c['case_ref'], source_ref=ref, message_id=msg_id,
                                    reason='invalid_anchor_timestamp'))
                continue
            if valid_at.tzinfo is None:
                valid_at = valid_at.replace(tzinfo=timezone.utc)

            kind, valence = anchor_act(obs, anchor, user_anchors)
            rec_hash = digest(f'{ref}\x1f{msg_id}\x1f{quote}\x1f{kind}')[:16]
            record_id = f'observation:{rec_hash}'
            fact = user_authored_statement(kind, quote, rx)
            planned.append(dict(
                record_id=record_id,
                case_ref=c['case_ref'],
                source_ref=ref,
                source_path_id=path_id,
                message_id=msg_id,
                quote=quote,
                valid_at=valid_at.isoformat(),
                kind=kind,
                valence=valence,
                target_topic=target_topic,
                fact=fact,
                authored_by='user',
                model_nomination=dict(
                    authored_by='model',
                    feedback_state='proposed',
                    classifications=obs.get('classifications') or [],
                    observation=obs.get('observation') or '',
                    interpretation=obs.get('interpretation') or '',
                    case_study=obs.get('case_study') or {},
                    suggested_handling=obs.get('suggested_handling') or '',
                ),
            ))
    # The casebook is a review index. Only the byte-pinned manifest authorizes
    # a native source; never open the paths supplied by the casebook for writing.
    cases_by_ref = {c['case_ref']: c for c in cases}
    refs = {p['source_ref'] for p in planned}
    refs.update(cases_by_ref[p['case_ref']].get('source_ref') for p in planned)
    admitted, failures = _admitted_inputs(refs)

    verified = {}
    for p in planned:
        ref = p['source_ref']
        c = cases_by_ref[p['case_ref']]
        origin = c.get('source_ref')
        reason = None
        if ref not in admitted or origin not in admitted:
            missing = ref if ref not in admitted else origin
            reason = failures.get(missing) or failures.get('personal:manifest') or 'source_not_in_admission_manifest'
        else:
            src = admitted[ref]
            emitter = admitted[origin]
            if not _emitted_case(c, emitter):
                reason = 'casebook_occurrence_differs_from_admission'
            else:
                m = _speaker_message(p, src, 'user')
                if m is None or not _cited_by(c, p, src, 'user'):
                    reason = 'anchor_missing_from_admitted_speaker_text'
                else:
                    p['valid_at'] = m['at'].isoformat()
                    if verified_dialogue is not None:
                        verified_dialogue[ref] = src['messages']
        if reason:
            skipped.append(dict(case_ref=c['case_ref'], source_ref=ref, message_id=p['message_id'], reason=reason))
        else:
            record = verified.setdefault(p['record_id'], dict(p, case_refs=[]))
            if p['case_ref'] not in record['case_refs']:
                record['case_refs'].append(p['case_ref'])
    return list(verified.values()), skipped


async def project_observations(group: str, casebook_path: Path = DEFAULT_CASEBOOK,
                               refs: list[str] | None = None, dry_run: bool = False) -> dict:
    """Project verified user spans from `casebook.json` into `group` under contract `wary-observation`.
    Requires the target source to be committed in `records.ledger(group)` and locates its native `Episodic` node
    via `side_episode.locate` so `inspect_graph(view='provenance')` has zero `no_supporting_episode` findings."""
    _validate_group(group)
    if not casebook_path.is_file():
        raise FileNotFoundError('Casebook input missing; collect the named source or explicitly request --sync.')
    cb = json.loads(casebook_path.read_text(encoding='utf-8'))
    # Earlier named-source casebooks contain occurrence pins but no eligibility.
    # Rebuild those exact identities from current admissions; never read a path
    # named only by an old casebook or widen into all-store discovery.
    legacy = {c['case_ref']: c for c in cb.get('cases') or [] if 'graph_projection_eligible' not in c}
    if legacy:
        by_path = _manifest_by_path()
        pins = {(o.get('source_path_id') or (_path_id(o['source_path']) if o.get('source_path') else None),
                 o.get('source_sha256')) for c in legacy.values() for o in c.get('occurrences') or []}
        paths = [path for path, entries in by_path.items()
                 if any((_path_id(path), e['sha256']) in pins for e in entries)]
        rebuilt = {c['case_ref']: c for c in collect(paths)['cases'] if c['case_ref'] in legacy} if paths else {}
        cb['cases'] = [rebuilt.get(c['case_ref'], c) for c in cb['cases']]
    committed_refs = _committed_refs(group)
    wanted = set(refs) if refs else None
    messages_by_ref = {}
    planned, skipped = plan_observation_projections(cb.get('cases') or [], committed_refs=committed_refs,
                                                   refs_filter=wanted, verified_dialogue=messages_by_ref)

    counts = dict(
        group=group,
        dry_run=dry_run,
        planned=len(planned),
        cases_planned=len({ref for item in planned for ref in item['case_refs']}),
        skipped=len(skipped),
        entities=0,
        records=0,
        existing=0,
        attached=0,
        case_links_added=0,
        episodes_written=0,
        fallback_chunks=0,
    )
    skip_reasons = {}
    for s in skipped:
        skip_reasons[s['reason']] = skip_reasons.get(s['reason'], 0) + 1
    counts['skip_reasons'] = skip_reasons
    if dry_run:
        by_kind = {}
        for p in planned:
            by_kind[p['kind']] = by_kind.get(p['kind'], 0) + 1
        return dict(counts, by_kind=by_kind, planned_records=planned)
    if not planned:
        return dict(counts, refused=[])

    if __package__:
        from wary.graph import graph_write
        from wary.graph import records
        from wary.intake import side_episode
    else:
        from wary.graph import graph_write
        from wary.graph import records
        from wary.intake import side_episode
    loader = personal_sources._sibling('load')
    records.dev_group(group)
    service = await loader.graphiti(require_reranker=False)
    client = service.client
    driver, embedder = client.driver, client.embedder
    ident = lambda *parts: records.ident(group, *parts)  # noqa: E731
    now = datetime.now(timezone.utc)
    refused = []
    try:
        actor_name = owner.owner_name()
        actor_role = owner.owner_role()
        actor_slug = owner.owner_slug()
        owner_node = await graph_write.node(
            driver, embedder, group,
            name=actor_name, label='Person', contract=GRAPH_CONTRACT,
            scope='shared', key=(actor_slug,), resolve=False, now=now,
        )
        counts['entities'] += owner_node['created']
        owner_uuid = owner_node['uuid']

        for item in planned:
            ref = item['source_ref']
            msgs = messages_by_ref[ref]
            msg_num = next(m['n'] for m in msgs if m['id'] == item['message_id'])
            try:
                found = await side_episode.locate(driver, group, ref, msgs, item['message_id'], item['quote'], require_exact=True)
            except LookupError as exc:
                refused.append(dict(record=item['record_id'], reason=str(exc)))
                continue
            counts['episodes_written'] += int(bool(found.get('written')))
            counts['fallback_chunks'] += int(found.get('how') != side_episode.QUOTE and found.get('episode') is not None)
            evidence = [side_episode.cite(dict(
                message=msg_num,
                native_id=item['message_id'],
                quote=item['quote'],
                match='exact',
                role='user',
                speaker=actor_name,
            ), found)]
            ep_ids = side_episode.ids(evidence)
            if not ep_ids:
                refused.append(dict(record=item['record_id'], reason='no_supporting_episode_located'))
                continue

            topic = item['target_topic']
            t_node = await graph_write.node(
                driver, embedder, group,
                name=topic, label='Topic', contract=GRAPH_CONTRACT,
                scope=ref, key=records.entity_key(ref, 'Topic', topic),
                resolve=False, now=now,
            )
            counts['entities'] += t_node['created']
            target_uuid = t_node['uuid']

            uid = ident('record', item['record_id'])
            rows, _, _ = await driver.execute_query(
                owner.schema_text('MATCH ()-[e:RELATES_TO {uuid: $uuid, group_id: $group}]->() '
                'RETURN e.fact AS fact, e.episodes AS episodes, '
                'coalesce(e.wary_case_refs, [e.wary_case_ref]) AS case_refs'),
                uuid=uid, group=group,
            )
            if rows and rows[0]['episodes']:
                if rows[0]['fact'] != item['fact']:
                    refused.append(dict(record=item['record_id'], reason='exists with a different fact'))
                elif missing := set(item['case_refs']) - set(rows[0]['case_refs'] or []):
                    await driver.execute_query(
                        owner.schema_text('MATCH ()-[e:RELATES_TO {uuid: $uuid, group_id: $group}]->() '
                        'SET e.wary_case_refs = reduce(refs = coalesce(e.wary_case_refs, [e.wary_case_ref]), '
                        'ref IN $case_refs | CASE WHEN ref IN refs THEN refs ELSE refs + ref END)'),
                        uuid=uid, group=group, case_refs=item['case_refs'],
                    )
                    counts['case_links_added'] += len(missing)
                counts['existing'] += 1
                continue
            if rows:
                if rows[0]['fact'] != item['fact']:
                    refused.append(dict(record=item['record_id'], reason='exists with a different fact'))
                else:
                    await driver.execute_query(
                        owner.schema_text('MATCH ()-[e:RELATES_TO {uuid: $uuid, group_id: $group}]->() '
                        'SET e.episodes = $episodes, e.wary_evidence = $evidence, '
                        'e.wary_case_refs = reduce(refs = coalesce(e.wary_case_refs, [e.wary_case_ref]), '
                        'ref IN $case_refs | CASE WHEN ref IN refs THEN refs ELSE refs + ref END)'),
                        uuid=uid, group=group, episodes=ep_ids,
                        evidence=json.dumps(evidence, ensure_ascii=False), case_refs=item['case_refs'],
                    )
                    counts['attached'] += 1
                    counts['case_links_added'] += len(set(item['case_refs']) - set(rows[0]['case_refs'] or []))
                counts['existing'] += 1
                continue

            nom = item['model_nomination']
            attributes = owner.schema_dict(
                wary_record_id=item['record_id'],
                wary_logical_id=item['record_id'],
                wary_source_ref=ref,
                wary_contract=GRAPH_CONTRACT,
                wary_revision=GRAPH_CONTRACT,
                wary_committed=True,
                wary_current=True,
                wary_stance='stated',
                wary_actor=actor_name,
                wary_actor_role=actor_role,
                authored_by='user',
                wary_conditions='',
                wary_reason='',
                wary_uncertainty=(
                    "classifications, observation summary and interpretation are the assistant's reading "
                    "(authored_by=model, feedback_state=proposed); the quoted words are the user's, verified by code "
                    "against their native message"
                ),
                wary_evidence=json.dumps(evidence, ensure_ascii=False),
                wary_adoption='[]',
                wary_changes='[]',
                wary_extractor='code',
                wary_extraction_run=item['case_ref'],
                wary_review='code-checked native user quote from interaction-observation-v1',
                project_names=[],
                wary_case_ref=item['case_ref'],
                wary_case_refs=item['case_refs'],
                wary_model_authored_by='model',
                wary_model_feedback_state='proposed',
                wary_model_classifications=json.dumps(nom['classifications'], ensure_ascii=False),
                wary_model_observation=nom['observation'],
                wary_model_interpretation=nom['interpretation'],
                wary_model_case_study=json.dumps(nom['case_study'], ensure_ascii=False),
                wary_model_suggested_handling=nom['suggested_handling'],
            )
            if item['valence']:
                attributes['valence'] = item['valence']
            valid_dt = datetime.fromisoformat(item['valid_at'])
            await graph_write.edge(
                driver, embedder, group,
                uuid=uid, source=owner_uuid, target=target_uuid,
                name=item['kind'], fact=item['fact'],
                episodes=ep_ids, now=now,
                valid_at=valid_dt, reference_time=valid_dt,
                attributes=attributes,
            )
            counts['records'] += 1
    finally:
        await client.close()
    return dict(counts, refused=refused)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, action='append', default=[])
    parser.add_argument('--legacy-case', type=Path, action='append', default=[])
    parser.add_argument('--standalone', type=Path, action='append', default=[])
    parser.add_argument('--sync', action='store_true', help='Discover all live harnesses and sync durable casebook ledger')
    parser.add_argument('--project', action='store_true', help='Project verified user anchors from casebook into Neo4j group')
    parser.add_argument('--group', help='Target Neo4j group_id for --project')
    parser.add_argument('--profile', choices=('api', 'local'), default=None,
                        help='Inference/embedding profile for --project (defaults to WARY_PROFILE or the active config default)')
    parser.add_argument('--ref', action='append', default=[], help='Optional source_ref filter for --project')
    parser.add_argument('--dry-run', action='store_true', help='Plan --project without writing to Neo4j')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args(argv)
    if args.sync:
        if args.source or args.standalone or args.legacy_case or args.project:
            parser.error('--sync cannot be combined with a named input or --project')
        out_path = args.output or DEFAULT_CASEBOOK
        result = sync_casebook(out_path)
        print(json.dumps(dict(status='casebook_synced', **result['coverage'], issues=len(result['issues']))))
        return 0
    if args.project:
        if args.source or args.standalone or args.legacy_case:
            parser.error('--project reads a named casebook, not a source transcript')
        if not args.group:
            parser.error('--group is required when --project is set')
        import asyncio
        if not args.dry_run:
            from wary.extract import runtime_profile
            active_profile = args.profile or owner.default_profile()
            if active_profile == 'local':
                os.environ['WARY_LOCAL_GROUP'] = args.group
            else:
                os.environ['WARY_GROUP_ID'] = args.group
            runtime_profile.configure(active_profile)
        cb_path = args.output or DEFAULT_CASEBOOK
        if not cb_path.is_file():
            parser.error('Casebook input missing; collect the named source or explicitly request --sync.')
        out = asyncio.run(project_observations(
            args.group,
            casebook_path=cb_path,
            refs=args.ref or None,
            dry_run=args.dry_run,
        ))
        summary = {k: v for k, v in out.items() if k != 'planned_records'}
        if args.dry_run and 'planned_records' in out:
            summary['planned_record_ids'] = [p['record_id'] for p in out['planned_records']]
        if not out['planned']:
            status = 'no_eligible_observations'
        elif args.dry_run:
            status = 'observations_planned'
        elif out['refused']:
            status = 'observations_refused'
        elif out['records'] or out['attached'] or out['case_links_added']:
            status = 'observations_projected'
        else:
            status = 'observations_already_present'
        print(json.dumps(_safe_fields(dict(status=status, **summary), _screen_list()), default=str))
        return int(status in ('no_eligible_observations', 'observations_refused'))
    if not args.output:
        parser.error('--output is required unless --sync or --project is set')
    if not args.source and not args.legacy_case and not args.standalone:
        parser.error('Supply actual source, standalone or legacy-case paths')
    # Every invocation is a fresh frozen casebook; prior evidence is never overwritten.
    if args.output.exists():
        parser.error('Output already exists; choose a new frozen casebook path')
    result = collect(args.source, args.legacy_case, args.standalone)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
        stream.write('\n')
    print(json.dumps(dict(status='casebook_collected', **result['coverage'], issues=len(result['issues']))))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
