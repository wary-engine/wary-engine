"""Review and explicitly admit one native session or export to this Wary Engine installation (`wary admit`).

Without --approve this prints metadata only and writes nothing. A changed source
must be re-admitted; approval covers the exact bytes inspected, not future turns.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner as _owner

ROOT = _owner.ROOT
KIND_CHOICES = (
    'codex',
    'claude-code',
    'antigravity',
    'chat-export',
    'chatgpt-export',
    'claude-export',
    'gemini-cli',
)


def _source_path(value: str) -> Path:
    path = Path(value).expanduser()
    if path.is_absolute():
        return path.resolve(strict=True)
    cwd_candidate = Path.cwd() / path
    if cwd_candidate.exists():
        return cwd_candidate.resolve(strict=True)
    return (ROOT / path).resolve(strict=True)


def _old_identity(entry: dict, personal) -> str:
    identity = entry.get('native_session_id')
    if identity:
        return identity
    path = _source_path(entry['path'])
    return personal._session(personal.decode_source_bytes(path.read_bytes(), path=path), entry, path)


def _publish(manifest: Path, original: bytes | None, document: dict) -> None:
    manifest.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=manifest.name + '.', suffix='.tmp', dir=manifest.parent)
    temporary = Path(temporary)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8', newline='\n') as stream:
            json.dump(document, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        from wary.intake.process_lock import locked
        with locked(manifest.with_name(manifest.name + '.lock')):
            observed = manifest.read_bytes() if manifest.exists() else None
            if observed != original:
                raise ValueError('personal manifest changed during review; rerun admission')
            os.replace(temporary, manifest)
    finally:
        temporary.unlink(missing_ok=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--kind', choices=KIND_CHOICES)
    parser.add_argument('--path', help='one native session or export file; never a directory')
    parser.add_argument('--ref', help='existing native source reference; required for a copied Codex or uuid-less Antigravity session')
    parser.add_argument('--conversation-id', help='conversation ID/UUID within a ChatGPT or Claude conversations.json export')
    parser.add_argument('--approve', action='store_true', help='save explicit admission of these exact bytes')
    parser.add_argument('--no-screen-rules', action='store_true',
                        help='explicitly confirm admission with zero active screening rules (recorded in receipt)')
    parser.add_argument('--screen-review', type=Path,
                        help='operator-approved exact-occurrence receipt; never read from the source')
    parser.add_argument('--screen-review-sha256', help='expected SHA-256 of the operator receipt file')
    parser.add_argument('--clear-screen-review', action='store_true',
                        help='revoke only the local source-screen exception for --ref (requires --approve to write)')
    parser.add_argument('--withdraw', action='store_true', help='quarantine an admitted native ref before a group rebuild')
    args = parser.parse_args(argv)

    # Adapter imports happen only after --help and do not start services, infer,
    # discover sources or touch the graph.
    from wary.intake import personal_sources as personal
    try:
        manifest = personal.MANIFEST
        owner = personal.owner_name()
        if args.withdraw or args.clear_screen_review:
            if (not args.ref or args.kind or args.path or args.conversation_id
                    or args.screen_review or args.screen_review_sha256
                    or (args.withdraw and args.clear_screen_review)):
                raise ValueError('withdrawal or review clearing requires only --ref and optionally --approve')
            original = manifest.read_bytes() if manifest.exists() else None
            entries = personal._entries(manifest, owner)
            old = next((row for row in entries if row['ref'] == args.ref), None)
            if old is None:
                raise ValueError('unknown source reference')
            if args.clear_screen_review:
                if args.approve and 'screen_review' in old:
                    old.pop('screen_review')
                    _publish(manifest, original, dict(version=1, sources=entries))
                print(json.dumps(dict(ref=args.ref, status='cleared' if args.approve else 'review_only',
                                      action='clear_screen_review')))
                return 0
            if args.approve and not old.get('withdrawn_at'):
                old['native_session_id'] = _old_identity(old, personal)
                old.update(withdrawn_at=datetime.now(timezone.utc).isoformat(), withdrawn_by=owner)
                _publish(manifest, original, dict(version=1, sources=entries))
            print(json.dumps(dict(ref=args.ref, status='withdrawn' if args.approve else 'review_only',
                                  action='withdraw', group_rebuild_required=True)))
            return 0
        if not args.kind or not args.path:
            raise ValueError('admission requires --kind and --path')
        if args.conversation_id and args.kind not in ('chatgpt-export', 'claude-export'):
            raise ValueError('--conversation-id is only valid for chatgpt-export and claude-export')
        kind = personal.KIND_BY_CLI[args.kind]
        path = _source_path(args.path)
        if not path.is_file():
            raise ValueError('--path must name one native session or export file')
        content = path.read_bytes()
        raw = personal.decode_source_bytes(content, path=path)
        ref = args.ref or personal.default_ref(kind, path, raw=raw, conversation_id=args.conversation_id)
        entry = dict(path=str(path), kind=kind, ref=ref,
                     sha256=hashlib.sha256(content).hexdigest(), approved_by=owner,
                     approved_at=datetime.now(timezone.utc).isoformat())
        if args.kind in ('chatgpt-export', 'claude-export'):
            conv_id = args.conversation_id or ref.partition(':')[2]
            if conv_id:
                entry['conversation_id'] = conv_id
        session = personal._session(raw, entry, path)
        messages = personal._dialogue(raw, kind=kind, session=session)
        if not messages or not any(row['role'] == 'user' for row in messages):
            raise ValueError('session has no human dialogue with native identity and time')
        entry['native_session_id'] = session
        entry['dialogue_sha256'] = personal._sibling('prepare').dialogue_sha256(messages)

        review_bytes = None
        if bool(args.screen_review) != bool(args.screen_review_sha256):
            raise ValueError('screen review requires both receipt file and expected SHA-256')
        if args.screen_review:
            review_bytes = args.screen_review.read_bytes()
            if hashlib.sha256(review_bytes).hexdigest() != args.screen_review_sha256:
                raise ValueError('operator screen review receipt hash mismatch')
            entry['screen_review'] = json.loads(review_bytes)
            proposal_bytes, proposal = personal.validate_screen_review(entry['screen_review'], entry)
            from wary.intake import scrub
            review_context = scrub.ReviewedCaptureContext(
                proposal_bytes=proposal_bytes, proposal_sha256=entry['screen_review']['proposal_sha256'],
                source_bytes=content, source_ref=ref, source_kind=kind,
                native_session_id=session, approval=entry['screen_review']['approval'])
            decision = scrub.evaluate_reviewed_capture(
                raw, scrub.ScreenList.load(), review_context=review_context,
                context=f'source: {kind} {path.name}',
                metadata=(str(path), str(proposal.get('native_path') or ''),
                          personal._title(raw, kind=kind, session=session, default=path.stem)),
                cleaned=personal._clean(raw, kind=kind, session=session))
            if decision.audit.get('status') != 'applied' or decision.matches.flagged:
                raise ValueError('source screen review refused: ' + decision.audit.get('reason', 'review_invalid'))

        original = manifest.read_bytes() if manifest.exists() else None
        entries = personal._entries(manifest, owner)
        # Bind validation to the same manifest bytes that will be replaced.
        if (manifest.read_bytes() if manifest.exists() else None) != original:
            raise ValueError('personal manifest changed during review; rerun admission')
        previous = next((old for old in entries if old['ref'] == entry['ref']), None)
        for old in entries:
            if personal.native_key(old['ref'], '') != personal.native_key(ref, ''):
                continue
            if _old_identity(old, personal) == session and (old.get('withdrawn_at') or old['ref'] != ref):
                raise ValueError(f'native conversation already registered as {old["ref"]}; review its admission or withdrawal')
        if previous is not None and (previous['kind'] != kind or _old_identity(previous, personal) != session):
            raise ValueError('existing reference belongs to a different native session; refusing replacement')
        # An unchanged replay/import keeps its existing LOCAL grant. Different
        # bytes never inherit it, and peer metadata cannot provide a new grant.
        if (previous and not previous.get('withdrawn_at') and not args.screen_review
                and previous['sha256'] == entry['sha256'] and 'screen_review' in previous):
            personal.validate_screen_review(previous['screen_review'], entry)
            entry['screen_review'] = previous['screen_review']
        if previous is None:
            entries.append(entry)
        else:
            entries = [entry if old['ref'] == entry['ref'] else old for old in entries]

        # No source text, message titles or extracted memory is printed.
        receipt = dict(status='review_only', action='re-admit' if previous else 'admit',
                       kind=kind, ref=entry['ref'], native_session_id=session, source_path=str(path),
                       sha256=entry['sha256'], bytes=len(content), messages=len(messages),
                       owner=owner, manifest=str(manifest))
        if args.screen_review:
            receipt['screen_review'] = dict(proposal_sha256=entry['screen_review']['proposal_sha256'],
                                           receipt_sha256=args.screen_review_sha256,
                                           reviewed_occurrences=decision.audit['reviewed_occurrences'])
        if args.approve:
            from wary.intake import scrub
            loaded_screen = scrub.ScreenList.load()
            effective_policy = loaded_screen.require_active_rules(allow_empty=args.no_screen_rules)
            entry['screen_policy'] = effective_policy
            receipt['screen_policy'] = effective_policy
            if effective_policy in ('override_cli', 'override_env'):
                entry['screen_override'] = 'no_screen_rules'
                receipt['screen_override'] = 'no_screen_rules'
            # Re-check the source too: approval cannot quietly cover bytes that
            # appeared while the parser/manifest was being inspected.
            if path.read_bytes() != content:
                raise ValueError('source changed during review; rerun admission')
            if review_bytes is not None and args.screen_review.read_bytes() != review_bytes:
                raise ValueError('operator screen review receipt changed during admission')
            _publish(manifest, original, dict(version=1, sources=entries))
            receipt['status'] = 'admitted'
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
        return 0
    except (OSError, UnicodeError, ValueError, TypeError, KeyError) as error:
        print(json.dumps(dict(status='refused', error=str(error)[:300]), ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
