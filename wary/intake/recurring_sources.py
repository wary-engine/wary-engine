"""Capture sources covered by an owner's explicit recurring folder approval.

Discovery does not confer authority. The caller supplies approved scopes and the
approval receipt; this module freezes source bytes, screens them, and uses the
same native adapters and personal-admission contract as an individual import.
It makes no model requests and never writes to the graph.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path

from wary.intake import admit, personal_sources as personal, scrub


def _candidates(root: Path, kind: str):
    if kind == 'codex':
        yield from root.rglob('rollout-*.jsonl')
        yield from root.rglob('rollout-*.jsonl.zst')
    elif kind == 'claude-code':
        # Native main sessions sit directly in their project directory.
        for pattern in ('*.jsonl', '*/*.jsonl', '*.jsonl.zst', '*/*.jsonl.zst'):
            for path in root.glob(pattern):
                if personal.UUID_RE.fullmatch(personal.native_path(path).stem):
                    yield path
    elif kind == 'antigravity':
        yield from root.rglob('transcript_full.jsonl')
    elif kind == 'gemini-cli':
        yield from root.rglob('session-*.json')
    else:
        for path in root.rglob('*.json'):
            if (path.name.startswith('_') or path.name in {'inventory.json', 'state.json'}
                    or any(p.endswith(('_files', '.files', '_artifacts', '.artifacts')) for p in path.relative_to(root).parts[:-1])):
                continue
            yield path


def _raw_bytes(path: Path) -> tuple[bytes, str]:
    content = path.read_bytes()
    raw = personal.decode_source_bytes(content, path=path)
    # A half-written final line is deferred in full, rather than silently
    # accepting an older prefix as if capture were complete.
    if personal.native_path(path).suffix.lower() == '.jsonl':
        for line in raw.splitlines():
            if line.strip():
                json.loads(line)
    else:
        json.loads(raw)
    return content, raw


def _export_ids(raw: str, kind: str) -> list[str | None]:
    if kind not in {'ChatGPT data export', 'Claude data export'}:
        return [None]
    parsed = json.loads(raw)
    rows = parsed if isinstance(parsed, list) else [parsed]
    return [personal._export_conv_id(row, kind=kind) for row in rows]


def _native_ref(kind: str, path: Path, raw: str, root: Path, conversation_id):
    if kind == 'Codex session':
        try:
            return personal.default_ref(kind, path, raw=raw)
        except ValueError:
            # A configured native sessions root may live outside the default
            # home; retain its native date/log path, never the snapshot path.
            return 'codex:' + path.relative_to(root).as_posix()
    return personal.default_ref(kind, path, raw=raw, conversation_id=conversation_id)


def _excluded_source(raw: str, kind: str, entry: dict, path: Path) -> str | None:
    if kind == 'Codex session':
        meta = personal._sibling('load').codex_meta(raw)
        if meta.get('parent_thread_id'):
            return 'spawned agent conversation'
        if meta.get('thread_source') in {'guardian_review', 'onboarding_checklist'}:
            return 'guardian or onboarding conversation'
    if kind == 'Claude Code session':
        for line in raw.splitlines():
            if line.strip():
                row = json.loads(line)
                if row.get('isSidechain') and row.get('sessionId') == entry['ref'].partition(':')[2]:
                    return 'spawned agent conversation'
    if kind == 'Antigravity session':
        _, _, headless, subagent = personal._sibling('case_studies').antigravity_dialogue(raw)
        if headless or subagent:
            return 'spawned agent or headless conversation'
    return None


def _latest(raw: str, kind: str, messages: list[dict]) -> datetime:
    value = None
    if kind == 'Chat export':
        value = json.loads(raw)['conversation'].get('updated_at')
    if value is not None:
        return personal._parse_native_time(value)
    return max(row['at'] for row in messages)


def _snapshot(path: Path, content: bytes, run_dir: Path, previous: dict | None = None) -> Path:
    digest = hashlib.sha256(content).hexdigest()
    if (previous is not None and previous.get('sha256') == digest
            and isinstance(previous.get('recurring_admission'), dict)):
        saved = Path(previous['path'])
        # Reuse only this module's exact immutable capture, never the original
        # mutable native file or an arbitrary individual admission's path.
        is_managed_snapshot = (
            (saved.parent.name == digest and saved.parent.parent.name == 'source-snapshots')
            or (saved.parent.name in (digest[:16], digest[:32], digest) and saved.parent.parent.name == 'snaps')
        )
        if is_managed_snapshot and saved.name == path.name and saved.resolve() != path.resolve():
            if saved.read_bytes() != content:
                raise ValueError('prior source snapshot failed its byte pin')
            return saved
    # Keep the original basename: native Codex/Claude identity checks require it.
    # Use compact `snaps/<digest[:16]>/` to stay comfortably below Windows MAX_PATH (260 chars)
    # even for long user profile names; fall back to longer prefixes only on an impossible collision.
    for prefix in (digest[:16], digest[:32], digest):
        snapshot = run_dir / 'snaps' / prefix / path.name
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        try:
            with snapshot.open('xb') as stream:
                stream.write(content)
            return snapshot
        except FileExistsError:
            if snapshot.read_bytes() == content:
                return snapshot
    raise ValueError('existing source snapshot failed its byte pin')


def _is_withdrawn_admission(admitted_entries: list[dict], ref: str, session: str) -> bool:
    """Return True when ref or its native conversation identity is already marked withdrawn."""
    target_key = personal.native_key(ref, '')
    for old in admitted_entries:
        if not old.get('withdrawn_at'):
            continue
        if old.get('ref') == ref:
            return True
        if personal.native_key(old.get('ref', ''), '') == target_key:
            try:
                if admit._old_identity(old, personal) == session:
                    return True
            except (OSError, ValueError, KeyError):
                pass
    return False


def _admit_one(candidate: dict, approved_by: str, approved_at: str, run_dir: Path) -> dict | str:
    manifest = personal.MANIFEST
    original = manifest.read_bytes() if manifest.exists() else None
    entries = personal._entries(manifest, approved_by)
    ref, kind, session = candidate['ref'], candidate['kind'], candidate['session']
    previous = next((row for row in entries if row['ref'] == ref), None)
    for old in entries:
        if personal.native_key(old['ref'], '') != personal.native_key(ref, ''):
            continue
        if admit._old_identity(old, personal) == session and (old.get('withdrawn_at') or old['ref'] != ref):
            if old.get('withdrawn_at'):
                return 'withdrawn by owner'
            raise ValueError('native conversation already has a different admitted reference')
    if previous is not None and (previous['kind'] != kind or admit._old_identity(previous, personal) != session):
        raise ValueError('existing reference belongs to another native conversation')
    path = candidate['path']
    # Write/reuse snapshot ONLY after fresh manifest withdrawal verification (prevents TOCTOU snapshot leaks).
    snapshot = candidate.get('snapshot') or _snapshot(path, candidate['content'], run_dir, previous)
    content, raw = _raw_bytes(snapshot)
    if hashlib.sha256(content).hexdigest() != candidate['sha256']:
        raise ValueError('source snapshot failed its byte pin')
    messages = personal._dialogue(raw, kind=kind, session=session)
    if previous is not None and previous['sha256'] != candidate['sha256']:
        previous_path = Path(previous['path'])
        previous_raw = personal.decode_source_bytes(
            personal._read_admitted_bytes(previous_path, previous['sha256']), path=previous_path)
        previous_messages = personal._dialogue(previous_raw, kind=kind, session=session)
        previous_latest = _latest(previous_raw, kind, previous_messages)
        if candidate['latest'] < previous_latest:
            return 'older than the currently admitted native version'
        if (candidate['latest'] == previous_latest and personal._sibling('prepare').dialogue_sha256(messages)
                != personal._sibling('prepare').dialogue_sha256(previous_messages)):
            raise ValueError('different dialogue has the same native update time as the current admission')
    entry = dict(path=str(snapshot), kind=kind, ref=ref,
                 sha256=candidate['sha256'], native_session_id=session,
                 dialogue_sha256=personal._sibling('prepare').dialogue_sha256(messages),
                 approved_by=approved_by, approved_at=approved_at,
                 recurring_admission=dict(native_path=str(path), scope=str(candidate['root']),
                                          captured_at=datetime.now().astimezone().isoformat(),
                                          native_updated_at=candidate['latest'].isoformat(),
                                          approval_basis='explicit recurring folder approval'))
    if candidate['conversation_id'] is not None:
        entry['conversation_id'] = candidate['conversation_id']
    # Run the public adapter's full identity check against the frozen pathname.
    if personal._session(raw, entry, snapshot) != session:
        raise ValueError('snapshot native identity changed')
    updated = [entry if row['ref'] == ref else row for row in entries]
    if previous is None:
        updated.append(entry)
    personal._validate_entries(dict(version=1, sources=updated), approved_by)
    admit._publish(manifest, original, dict(version=1, sources=updated))
    return dict(ref=ref, kind=kind, native_session_id=session, source_path=str(path),
                snapshot_path=str(snapshot), sha256=candidate['sha256'],
                messages=len(messages))


def _parse_since_cutoff(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if len(text) == 10 and text[4] == '-' and text[7] == '-':
        dt = datetime.fromisoformat(text + 'T00:00:00+00:00')
    else:
        dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def capture_sources(
    scopes: list[dict],
    run_dir: Path,
    *,
    approved_by: str,
    approved_at: str,
    since: str | None = None,
    max_sources: int | None = None,
    allow_empty_screen: bool = False,
) -> dict:
    """Freeze and admit native conversations in the approved folder scopes (newest-first, optionally bounded).

    Returns metadata only: ``refs``, ``sources``, ``errors`` and ``excluded``.
    Malformed/partially written files are errors and remain available for a
    subsequent run. Withdrawn sources and nonhuman sessions are exclusions.
    No model or graph operation is performed. A caller resuming a run should
    reuse its saved capture receipt rather than rediscovering different bytes.
    """
    result = dict(refs=[], sources=[], errors=[], excluded=[])
    if not isinstance(approved_by, str) or not approved_by.strip():
        raise ValueError('recurring capture requires the approving owner')
    if datetime.fromisoformat(approved_at.replace('Z', '+00:00')).tzinfo is None:
        raise ValueError('recurring approval requires a timezone')
    since_dt = _parse_since_cutoff(since)
    if max_sources is not None and (isinstance(max_sources, bool) or not isinstance(max_sources, int) or max_sources < 0):
        raise ValueError('max_sources must be a nonnegative integer')
    cap = None if (max_sources is None or max_sources == 0) else max_sources
    loaded = scrub.ScreenList.load()
    rules = scrub._check_rules(loaded)
    screen_policy = loaded.effective_policy(allow_empty=False)
    if not rules and not (allow_empty_screen and screen_policy == 'owner_confirmed_empty'):
        raise scrub.ScreenConfigurationError(
            'configure nonempty screening rules (or explicitly approve `policy: no-confidential-rules`) before recurring capture'
        )
    result['screen_policy'] = screen_policy
    run_dir = Path(run_dir).resolve()
    admitted_entries = personal._entries(personal.MANIFEST, approved_by)
    admitted = {entry['ref']: entry for entry in admitted_entries}
    selected, conflicting, seen_paths = {}, set(), set()
    for scope in scopes:
        try:
            cli_kind = scope['kind']
            if cli_kind not in admit.KIND_CHOICES:
                raise ValueError('unsupported recurring source kind')
            root = Path(scope['path']).expanduser()
            if not root.is_absolute() or not root.is_dir():
                raise ValueError('recurring source path must be an existing absolute folder')
            root = root.resolve()
            paths = sorted(_candidates(root, cli_kind))
        except (OSError, ValueError, TypeError, KeyError) as error:
            result['errors'].append(dict(scope=scope, category='scope', error=str(error)))
            continue
        for supplied_path in paths:
            path = supplied_path.resolve()
            if (cli_kind, path) in seen_paths:
                continue
            seen_paths.add((cli_kind, path))
            try:
                if not path.is_relative_to(root):
                    raise ValueError('source resolves outside the approved folder')
                content, raw = _raw_bytes(path)
                kind = personal.KIND_BY_CLI[cli_kind]
                if kind == 'Chat export':
                    doc = json.loads(raw)
                    if not isinstance(doc, dict) or 'conversation' not in doc:
                        result['excluded'].append(dict(path=str(path), reason='not a conversation export'))
                        continue
                # Screen source bytes, their original path, and decoded JSON
                # strings. Escaped matches cannot bypass the standing gate.
                suffix = personal.native_path(path).suffix.lower()
                if (scrub._check_counts(raw + '\n' + str(path), rules)
                        or scrub._decoded_check_counts(raw, suffix, rules)):
                    result['excluded'].append(dict(path=str(path), reason='screened'))
                    continue
                export_ids = _export_ids(raw, kind)
                # For multi-conversation export archives, if ANY conversation in the file is withdrawn,
                # skip the entire file before snapshotting so withdrawn conversation bytes never land on disk.
                file_rows: list[tuple[str | None, str, dict, str]] = []
                archive_has_withdrawn = False
                for conversation_id in export_ids:
                    ref = _native_ref(kind, path, raw, root, conversation_id)
                    entry = dict(kind=kind, ref=ref, conversation_id=conversation_id)
                    reason = _excluded_source(raw, kind, entry, path)
                    if reason:
                        result['excluded'].append(dict(path=str(path), ref=ref, reason=reason))
                        continue
                    session = personal._session(raw, entry, path)
                    if _is_withdrawn_admission(admitted_entries, ref, session):
                        result['excluded'].append(dict(path=str(path), ref=ref, reason='withdrawn by owner'))
                        if len(export_ids) > 1:
                            archive_has_withdrawn = True
                        continue
                    file_rows.append((conversation_id, ref, entry, session))
                if archive_has_withdrawn:
                    for _, sibling_ref, _, _ in file_rows:
                        result['excluded'].append(dict(
                            path=str(path), ref=sibling_ref,
                            reason='archive contains a withdrawn conversation',
                        ))
                    continue
                for conversation_id, ref, entry, session in file_rows:
                    messages = personal._dialogue(raw, kind=kind, session=session)
                    if not any(row['role'] == 'user' for row in messages):
                        result['excluded'].append(dict(path=str(path), ref=ref, reason='no native human dialogue'))
                        continue
                    latest = _latest(raw, kind, messages)
                    latest_aware = latest if latest.tzinfo is not None else latest.replace(tzinfo=timezone.utc)
                    if since_dt is not None and latest_aware < since_dt:
                        result['excluded'].append(dict(path=str(path), ref=ref, reason='before_since_cutoff'))
                        continue
                    digest = hashlib.sha256(content).hexdigest()
                    prev_entry = admitted.get(ref)
                    unchanged = (
                        prev_entry is not None
                        and not prev_entry.get('withdrawn_at')
                        and prev_entry.get('sha256') == digest
                        and isinstance(prev_entry.get('recurring_admission'), dict)
                    )
                    candidate = dict(path=path, root=root, content=content, ref=ref, kind=kind,
                                     conversation_id=conversation_id, session=session,
                                     sha256=digest, latest=latest, unchanged=unchanged)
                    old = selected.get(ref)
                    if old is None or candidate['latest'] > old['latest']:
                        selected[ref] = candidate
                        conflicting.discard(ref)
                    elif candidate['latest'] == old['latest'] and candidate['sha256'] != old['sha256']:
                        conflicting.add(ref)
            except (OSError, UnicodeError, ValueError, RuntimeError, KeyError, TypeError) as error:
                result['errors'].append(dict(path=str(path), category='source', error=str(error)[:300]))
    ordered = sorted(
        selected.items(),
        key=lambda kv: kv[1]['latest'] if kv[1]['latest'].tzinfo is not None else kv[1]['latest'].replace(tzinfo=timezone.utc),
        reverse=True,
    )
    deferred_by_cap = 0
    new_or_changed_admitted = 0
    for ref, candidate in ordered:
        if ref in conflicting:
            result['errors'].append(dict(ref=ref, category='conflicting_versions',
                                         error='different source bytes have the same native update time'))
            continue
        is_new_or_changed = not candidate.get('unchanged')
        if is_new_or_changed and cap is not None and new_or_changed_admitted >= cap:
            deferred_by_cap += 1
            result['excluded'].append(dict(ref=ref, reason='deferred_by_max_sources'))
            continue
        try:
            metadata = _admit_one(candidate, approved_by, approved_at, run_dir)
            if isinstance(metadata, str):
                result['excluded'].append(dict(ref=ref, reason=metadata))
            else:
                result['refs'].append(ref)
                result['sources'].append(metadata)
                if is_new_or_changed:
                    new_or_changed_admitted += 1
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
            result['errors'].append(dict(ref=ref, category='admission', error=str(error)[:300]))
    if deferred_by_cap:
        result['deferred_by_max_sources'] = deferred_by_cap
    return result
