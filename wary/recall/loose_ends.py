"""Local loose-ends review. Refresh evidence off-turn and read it on the prompt hook."""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner
from wary.intake.process_lock import locked

ROOT = owner.ROOT
OUT = ROOT / 'data/state/loose-ends'
_EXPLICIT_SOURCES = owner.env('LOOSE_ENDS_SOURCES')
SOURCES = (
    Path(_EXPLICIT_SOURCES).expanduser()
    if _EXPLICIT_SOURCES
    else next(
        (p for p in (ROOT / 'config/loose-ends-sources.json', Path(__file__).with_name('loose-ends-sources.json')) if p.is_file()),
        Path(__file__).with_name('loose-ends-sources.json'),
    )
)
CATALOG = 'review-sources.json'
MAX_AGE = timedelta(hours=27)  # one daily task interval plus a three-hour catch-up window
NATIVE_ID = re.compile(r'[a-zA-Z0-9_-]+')


def state_dir() -> Path:
    explicit = owner.env('LOOSE_ENDS_STATE')
    if explicit:
        return Path(explicit).expanduser().resolve()
    use_out = SOURCES.is_file() or bool(owner.env('STATE_ROOT')) or OUT.is_dir()
    default = OUT if use_out else Path.home() / '.wary' / 'loose-ends'
    return default.resolve()


def codex_home() -> Path:
    return Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')


def read(path: Path, *, missing=None):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return missing


def replace(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        stream.write(text)
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def save(path: Path, value) -> None:
    replace(path, json.dumps(value, ensure_ascii=False, indent=2) + '\n')


def transcript(path: Path) -> tuple[str, list[dict]]:
    from wary.graph.projector import codex_messages, codex_meta

    path = path.expanduser()
    if not path.is_absolute():
        active = codex_home() / 'sessions' / path
        archived = codex_home() / 'archived_sessions' / path.name
        path = next((p for p in (active, active.with_suffix('.jsonl.zst'), archived,
                                 archived.with_suffix('.jsonl.zst')) if p.is_file()), active)
    if path.suffix == '.zst':
        import zstandard

        try:
            with zstandard.open(path, 'rt', encoding='utf-8') as stream:
                raw = stream.read()
        except zstandard.ZstdError as error:
            raise ValueError('The compressed transcript could not be decoded.') from error
    else:
        raw = path.read_text(encoding='utf-8')
    session = codex_meta(raw).get('id')
    if not isinstance(session, str) or not NATIVE_ID.fullmatch(session):
        raise ValueError('The transcript has no native session identifier.')
    return session, codex_messages(raw)


def digest(text: str) -> str:
    return sha256(text.encode('utf-8')).hexdigest()


def evidence(source: dict, through: dict | None = None, *, native: tuple[str, list[dict]] | None = None) -> dict:
    """Resolve an existing message ID. New user input requires a fresh reading of the commitment."""
    if source.get('kind') == 'note_attention':
        try:
            from wary.intake import note_attention
        except ImportError:
            return dict(status='unavailable', reason='Personal note review is unavailable in this installation.')
        path = Path(source['packet'])
        if not path.is_file() or sha256(path.read_bytes()).hexdigest() != source['packet_sha256']:
            return dict(status='recheck', reason='Note assessment changed or is unavailable; reopen it.')
        packet = read(path)
        try:
            note_attention.validate(packet)
        except (OSError, ValueError):
            return dict(status='recheck', reason='Admitted note evidence changed or is unavailable.')
        assessed = sum(bool(e.get('agent_review')) for e in packet['events'])
        return dict(status='open', reason=f'Project or reminder candidate; status unverified. {assessed} reviewer proposals; no execution authorized.')
    if source.get('kind') == 'note_inquiry':
        path = Path(source['packet'])
        if not path.is_file() or sha256(path.read_bytes()).hexdigest() != source['packet_sha256']:
            return dict(status='recheck', reason='Note inquiry changed or is unavailable; reopen it.')
        packet = read(path)
        try:
            from wary.intake.phone_notes import read_capture
        except ImportError:
            return dict(status='unavailable', reason='Personal note review is unavailable in this installation.')
        for side in ('earlier', 'later'):
            capture = Path(packet[side])
            if not capture.is_file() or sha256(capture.read_bytes()).hexdigest() != packet[side + '_sha256']:
                return dict(status='recheck', reason='Note capture evidence changed or is unavailable.')
            read_capture(capture)
        pending = sum(e['status'] != 'evidence_collected' for e in packet['events'])
        assessed = sum(bool(e.get('assessment') or e.get('agent_review')) for e in packet['events'])
        return dict(status='open', reason=f'{len(packet["events"])} observed changes; {pending} need graph inquiry; {assessed} reviewer proposals. No graph standing changed.')
    thread, messages = native or transcript(Path(source['rollout']))
    pin = next((i for i, item in enumerate(messages) if item['id'] == source['message']), None)
    if thread != source['thread'] or pin is None:
        return dict(status='unavailable', reason='The cited native message could not be verified.')
    text = messages[pin]['text']
    if (source.get('message_sha256') and digest(text) != source['message_sha256']
            or source.get('quote') and source['quote'] not in text):
        return dict(status='recheck', reason='The cited message changed since review.')
    followup = [item for item in messages[pin + 1:] if item['role'] == 'user']
    resolution = source.get('resolution')
    if resolution and any(item['id'] == resolution['message'] and resolution['quote'] in item['text'] for item in followup):
        return dict(status='settled', reason=resolution['summary'])
    if followup:
        latest = followup[-1]
        if through != dict(message=latest['id'], sha256=digest(latest['text'])):
            return dict(status='recheck', reason='The source chat has a newer user message.', newer_user=latest['id'])
    files = dict(source.get('watch', {}))
    if source.get('evidence'):
        files[source['evidence']] = source['evidence_sha256']
    for file, expected in files.items():
        path = ROOT / file
        if not path.is_file():
            return dict(status='unavailable', reason=f'Could not open {path.name}.')
        if sha256(path.read_bytes().replace(b'\r\n', b'\n')).hexdigest() != expected:
            return dict(status='recheck', reason=f'{path.name} changed since review.')
    return dict(status='open')


def track(state: Path, rollout: Path, message: str, title: str, owner: str, next_action: str,
          workspace: Path, supporting_file: Path | None = None) -> None:
    if not NATIVE_ID.fullmatch(message) or not all(value.strip() for value in (title, owner, next_action)):
        raise ValueError('Supply a native message ID, title, owner, and next action.')
    rollout = rollout.expanduser().resolve(strict=True)
    thread, messages = transcript(rollout)
    anchor = next((item for item in messages if item['id'] == message and item['text'].strip()), None)
    if anchor is None:
        raise ValueError('The message ID does not identify text in this transcript.')
    sessions = (codex_home() / 'sessions').resolve()
    ref = rollout.relative_to(sessions).as_posix().removesuffix('.zst') if rollout.is_relative_to(sessions) else str(rollout)
    source = dict(rollout=ref, thread=thread, message=message, message_sha256=digest(anchor['text']),
                  title=title.strip(), owner=owner.strip(), next=next_action.strip(), workspace=str(workspace.resolve()))
    if supporting_file:
        path = supporting_file.expanduser().resolve(strict=True)
        source.update(evidence=str(path), evidence_line=1,
                      evidence_sha256=sha256(path.read_bytes().replace(b'\r\n', b'\n')).hexdigest())
    catalog = state / CATALOG
    with locked(state / 'review.lock'):
        sources = {item['message']: item for item in read(catalog, missing=[])}
        sources[message] = source
        save(catalog, list(sources.values()))
    refresh(state)


def refresh(state: Path) -> dict:
    with locked(state / 'review.lock'):
        return build_snapshot(state)


def _has_external_latest(state: Path) -> bool:
    """Return True when latest.json belongs to an external writer rather than loose_ends."""
    latest_path = state / 'latest.json'
    if not latest_path.is_file():
        return False
    try:
        existing = read(latest_path)
    except (OSError, ValueError):
        return False
    if not isinstance(existing, dict):
        return False
    if existing.get('failed'):
        return True
    if {'worth', 'filed', 'backups', 'scoped', 'casebook'} & existing.keys():
        return True
    if 'big' not in existing or 'little' not in existing:
        return True
    report = existing.get('report')
    if isinstance(report, str) and report and Path(report).name != 'review.md':
        return True
    return False


def build_snapshot(state: Path) -> dict:
    items = []
    sources = {item['message']: item for item in read(SOURCES, missing=[]) + read(state / CATALOG, missing=[])}
    for source in sources.values():
        try:
            checked = evidence(source, action_for(state, source).get('through'))
        except (ImportError, OSError, ValueError) as error:
            checked = dict(status='unavailable', reason=f'Could not read the cited transcript ({type(error).__name__}).')
        items.append(dict(source, **checked))
    now = datetime.now(timezone.utc)
    today = now.astimezone().date()
    with_actions = [dict(item, review=action_for(state, item)) for item in items]
    open_count = sum(1 for item in with_actions if actionable(item, item['review'], today))
    closed_count = sum(
        1 for item in with_actions
        if item['status'] == 'settled' or item['review'].get('action') in ('settle', 'dismiss')
    )
    if not _has_external_latest(state):
        save(
            state / 'latest.json',
            dict(
                at=now.isoformat(),
                date=today.isoformat(),
                failed=None,
                big=open_count,
                little=0,
                closed=closed_count,
                report=str(state / 'review.md'),
                judge_unchecked=0,
                scan_issues=0,
            ),
        )
    health, _ = freshness(state, now)
    candidates = (discovered(state, {item['thread'] for item in items}, now)
                  if health in ('ready', 'partial') else [])
    snapshot = dict(at=now.isoformat(), items=items, candidates=candidates)
    save(state / 'review.json', snapshot)
    replace(state / 'review.md', render(view(state)))
    return snapshot


def action_for(state: Path, item: dict) -> dict:
    return read(state / 'review-actions' / f'{item["message"]}.json', missing={})


def actionable(item: dict, action: dict, today: date) -> bool:
    decision = action.get('action')
    if decision in ('settle', 'dismiss'):
        return False
    if decision == 'defer' and date.fromisoformat(action['until']) > today:
        return False
    return item['status'] == 'open'


def discovered(state: Path, watched: set[str], now: datetime) -> list[dict]:
    """Read current worthwhile Codex and Antigravity threads from the existing review snapshot."""
    try:
        snapshot = read(state / 'items.json') or {}
        if now - datetime.fromisoformat(snapshot['at']) > MAX_AGE:
            return []
        found = {}
        for item in snapshot['open']:
            thread = item.get('session')
            if (item['kind'] == 'continue' and item.get('tool') in ('codex', 'antigravity') and item.get('summary')
                    and thread not in watched and item.get('cwd') and Path(item['cwd']).resolve() == ROOT):
                found[thread] = item
        return list(found.values())
    except (OSError, ValueError, TypeError, KeyError):
        return []


def freshness(state: Path, now: datetime) -> tuple[str, str]:
    from wary.intake.nightly_status import pending_inventory, pending_recurring
    live_folder = owner.ROOT / 'data/runs/nightly-codex'
    live_follow_ons = pending_inventory(live_folder) if live_folder.is_dir() else None
    recurring_follow_ons = pending_recurring(owner.ROOT / 'data/state')
    try:
        latest = read(state / 'latest.json') or {}
        written = datetime.fromisoformat(latest['at'])
        if now - written > MAX_AGE:
            return 'stale', f'Morning review is stale. Last run {latest.get("date", "unknown")}.'
        if latest.get('failed'):
            return 'failed', f'Morning review failed on {latest.get("date", "the last run")}.'
        skipped = latest.get('judge_unchecked', 0)
        unreadable = latest.get('scan_issues', 0)
        if skipped or unreadable:
            return 'partial', f'Morning review coverage is partial. {skipped} sessions unjudged and {unreadable} scan issues.'
        capture = latest.get('capture') or {}
        if capture.get('status') in ('action_required', 'failed', 'pending'):
            lanes = ', '.join(capture.get('blocked') or []) or 'capture launcher'
            return 'partial', f'Browser capture needs attention: {lanes}. Open the morning report for lane receipts and the browser-ready helper.'
        follow_ons = ((latest.get('nightly_follow_ons') or []) if live_follow_ons is None else live_follow_ons) + recurring_follow_ons
        if follow_ons:
            stages = ', '.join(sorted({row.get('stage', 'unknown') for row in follow_ons}))
            if live_follow_ons:
                return 'partial', f'Nightly remains incomplete: {stages}. Open the morning report for stage receipts.'
            return 'partial', f'Scheduled ingestion remains incomplete: {stages}. Run wary schedule status for receipts.'
    except (OSError, ValueError, TypeError, KeyError):
        if recurring_follow_ons:
            stages = ', '.join(sorted({row.get('stage', 'unknown') for row in recurring_follow_ons}))
            return 'partial', f'Scheduled ingestion remains incomplete: {stages}. Run wary schedule status for receipts.'
        if not (state / 'latest.json').exists() and not SOURCES.is_file():
            return 'unconfigured', ''
        return 'missing', 'Morning review status is missing or unreadable.'
    return 'ready', ''


def view(state: Path, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    health, coverage = freshness(state, now)
    try:
        snapshot = read(state / 'review.json') or {}
        if now - datetime.fromisoformat(snapshot['at']) > MAX_AGE:
            raise ValueError('review snapshot expired')
        items = [dict(item, review=action_for(state, item)) for item in snapshot['items']]
        today = now.astimezone().date()
        opened = [item for item in items if actionable(item, item['review'], today)]
    except (OSError, ValueError, TypeError, KeyError):
        return dict(health=health, coverage=coverage, review_coverage='Workstream review is stale or unavailable.',
                    open=[], items=[], state=state)
    gaps = [item for item in items if item['status'] in ('recheck', 'unavailable')
            and item['review'].get('action') not in ('settle', 'dismiss')
            and (item['review'].get('action') != 'defer' or date.fromisoformat(item['review']['until']) <= today)]
    candidates = snapshot.get('candidates', []) if health in ('ready', 'partial') else []
    return dict(health=health, coverage=coverage, open=opened, items=items, gaps=gaps,
                candidates=candidates, state=state,
                review_coverage=f'{len(gaps)} workstream item(s) need an evidence recheck.' if gaps else '')


def links(item: dict) -> str:
    if item.get('kind') == 'note_attention':
        return f'[Note assessment evidence](<{Path(item["packet"]).as_posix()}>)'
    if item.get('kind') == 'note_inquiry':
        return f'[Note change evidence](<{Path(item["packet"]).as_posix()}>)'
    chat = f'[Source chat](thread://{item["thread"]}?hostId=local)'
    if item.get('evidence'):
        return chat + f' · [Supporting evidence](<{(ROOT / item["evidence"]).as_posix()}:{item["evidence_line"]}>)'
    return chat


def candidate_link(item: dict) -> str:
    if item.get('tool') == 'antigravity':
        return f'[Source chat](conversation://{item["session"]})'
    return f'[Source chat](thread://{item["session"]}?hostId=local)'


def render(report: dict) -> str:
    lines = ['# Wary loose ends', '', '## Workstream follow-ups', '']
    for item in report['open']:
        lines += [f'- **{item["title"]}** {item["owner"]} can {item["next"]} {links(item)}']
        if item.get('kind') in ('note_inquiry', 'note_attention'):
            if item.get('kind') == 'note_attention':
                lines += ['  Candidate for assessment; assignment and status are unverified.']
            packet = read(Path(item['packet']))
            for event in packet['events']:
                agent = event.get('agent_review') or {}
                if agent:
                    verdict = agent['verdict']
                    lines += ['', f'  **Agent interpretation ({verdict["status"]}; proposal):**', '',
                              *['  ' + line for line in str(verdict['answer']).splitlines()], '']
    if not report['open']:
        lines.append('No verified follow-up is due in the selected workstream sources.')
    for item in report.get('gaps', []):
        lines.append(f'- **Recheck {item["title"]}** {item["reason"]} {links(item)}')
        if item.get('newer_user'):
            lines.append(f'  If it remains open after review, record it with `wary loose-ends decide '
                         f'{item["message"]} keep-open --through {item["newer_user"]} --note <reason>`.')
    if report.get('candidates'):
        lines += ['', '## Worth a closer look', '']
        for item in report['candidates']:
            status = ' Earlier finding still needs a recheck.' if item.get('coverage') else ''
            lines.append(f'- {item["summary"]}{status} {candidate_link(item)}')
    reviewed = [item for item in report['items'] if item['review'] or item['status'] == 'settled']
    if reviewed:
        lines += ['', '## Recorded review', '']
        for item in reviewed:
            action = item['review']
            if item['status'] == 'settled':
                lines.append(f'- {item["title"]} · {item["reason"]} {links(item)}')
            else:
                until = ' until ' + action['until'] if action.get('until') else ''
                lines.append(f'- {item["title"]} · {action["action"]}{until} · {action["note"]}')
    if report['health'] != 'unconfigured':
        lines += ['', '## Operator summary', '', report['coverage'] or 'The daily report is current.']
    latest = report['state'] / 'latest.md'
    if latest.is_file():
        lines.append(f'[Full operator report](<{latest.as_posix()}>)')
    if report['review_coverage']:
        lines += ['', report['review_coverage']]
    return '\n'.join(lines) + '\n'


def notice(event: dict, state: Path | None = None) -> str:
    if (owner.env('HOOK_ENABLED') or '').strip().lower() in ('0', 'false', 'off', 'no'):
        return ''
    if (owner.env('LOOSE_ENDS_HOOK') or '').strip().lower() in ('0', 'false', 'off', 'no'):
        return ''
    state = state or state_dir()
    if not (SOURCES.is_file() or (state / CATALOG).is_file() or (state / 'latest.json').is_file()):
        return ''
    report = view(state)
    opened = report['open']
    candidates = [item for item in report.get('candidates', []) if not item.get('coverage')]
    cwd = Path(event['cwd']).resolve() if event.get('cwd') else None
    local = [item for item in opened if cwd == Path(item.get('workspace', ROOT)).resolve()]
    project = bool(local) or cwd == ROOT
    coverage = ' '.join(filter(None, (report['coverage'], report['review_coverage'])))
    if not opened and not candidates and not coverage:
        return ''

    # A hook emission is an offer. It has no authority to settle or acknowledge an item.
    day = date.today().isoformat()
    markers = state / 'review-offers'
    markers.mkdir(parents=True, exist_ok=True)
    signature = '|'.join([day, str(project), coverage, *(item['message'] for item in local),
                          *(item['message'] for item in opened),
                          *(item['session'] for item in candidates)])
    marker = markers / f'{day}-{sha256(signature.encode()).hexdigest()[:16]}.json'
    try:
        with marker.open('x', encoding='utf-8') as stream:
            json.dump(dict(at=datetime.now(timezone.utc).isoformat(), session=event['session_id'],
                           turn=event.get('turn_id'), items=[item['message'] for item in opened]), stream)
    except FileExistsError:
        return ''

    report_path = state / 'review.md'
    if not report_path.is_file():
        report_path = state / 'latest.md'
    headline = 'Wary loose ends'
    if report_path.is_file():
        headline += f' · [Open review](<{report_path.as_posix()}>)'
    if local:
        item = local[0]
        headline += f' · **{item["title"]}** {item["owner"]} can {item["next"]} {links(item)}'
        if len(opened) > 1:
            headline += f' · {len(opened) - 1} more in the review'
    elif opened:
        headline += f' · {len(opened)} open workstream follow-up(s)'
    if candidates:
        tools = {item.get('tool') for item in candidates}
        label = 'Codex thread(s)' if tools == {'codex'} else 'Antigravity thread(s)' if tools == {'antigravity'} else 'session(s)'
        headline += f' · {len(candidates)} {label} to check'
    if coverage:
        headline += ' · ' + (coverage if project else 'Review coverage needs attention.')
    instructions = ''
    if local:
        instructions = (
            '\nRecord a disposition only at the user’s explicit request. A disposition has no authority over '
            'other operations. Use the loose-ends CLI (wary loose-ends, or python -m wary.recall.loose_ends '
            'from the Wary checkout), with decide "' + local[0]['message'] +
            '" {settle|dismiss|defer} --note "<user’s words>" [--until YYYY-MM-DD for defer].'
        )
    return ('<wary-loose-ends>\nShow this review line once in your first user-facing response, then continue '
            'with the current request.\n' + headline + instructions + '\n</wary-loose-ends>')


def decide(state: Path, item_id: str, disposition: str, note: str, until: date | None,
           through: str | None = None) -> None:
    if not note.strip() or (disposition == 'defer') != bool(until) or (until and until <= date.today()):
        raise ValueError('Supply a nonempty note and, for defer only, an --until date after today.')
    if (disposition == 'keep-open') != bool(through):
        raise ValueError('Supply --through with the latest native user message ID for keep-open only.')
    with locked(state / 'review.lock'):
        record_disposition(state, item_id, disposition, note, until, through)


def record_disposition(state: Path, item_id: str, disposition: str, note: str, until: date | None,
                       through: str | None) -> None:
    snapshot = read(state / 'review.json') or {}
    item = next((item for item in snapshot.get('items', []) if item['message'] == item_id), None)
    if item is None:
        raise ValueError('Unknown review item. Run refresh and use the message ID in review.json.')
    prior = action_for(state, item)
    checked = prior.get('through')
    if through:
        if item.get('kind') in ('note_inquiry', 'note_attention'):
            raise ValueError('Note reviews do not have native chat messages; --through cannot reopen them.')
        # Re-read while recording the disposition. A new reply between review and decision requires a fresh review.
        native = transcript(Path(item['rollout']))
        current = evidence(item, checked, native=native)
        if current.get('newer_user') != through:
            raise ValueError('The latest unchecked user message does not match --through. Refresh and review the source.')
        thread, messages = native
        latest = next((row for row in reversed(messages) if row['role'] == 'user'), {})
        if thread != item['thread'] or latest.get('id') != through:
            raise ValueError('The source changed during review. Refresh and review the source.')
        checked = dict(message=through, sha256=digest(latest['text']))
        verified = evidence(item, checked, native=native)
        if verified['status'] != 'open':
            raise ValueError(verified.get('reason') or 'The original source could not be checked.')
    history = prior.get('history', [])
    if prior:
        history.append({key: value for key, value in prior.items() if key != 'history'})
    save(state / 'review-actions' / f'{item_id}.json', dict(
         action=disposition, note=note, until=until.isoformat() if until else None,
         at=datetime.now(timezone.utc).isoformat(), history=history, **({'through': checked} if checked else {})))
    if through:
        build_snapshot(state)
    else:
        replace(state / 'review.md', render(view(state)))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, default=state_dir(), help='local state directory')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('refresh', help='verify sources and write the Markdown review')
    commands.add_parser('show', help='read the current review and dispositions')
    add = commands.add_parser('track', help='track a follow-up pinned to a native Codex message')
    add.add_argument('rollout', type=Path)
    add.add_argument('message')
    add.add_argument('--title', required=True)
    add.add_argument('--owner', required=True)
    add.add_argument('--next', dest='next_action', required=True)
    add.add_argument('--workspace', type=Path, default=Path.cwd())
    add.add_argument('--evidence', type=Path)
    action = commands.add_parser('decide', help='record an explicit review disposition')
    action.add_argument('item')
    action.add_argument('action', choices=('settle', 'dismiss', 'defer', 'keep-open'))
    action.add_argument('--note', required=True)
    action.add_argument('--until', type=date.fromisoformat)
    action.add_argument('--through', help='latest reviewed native user message ID for keep-open')
    args = parser.parse_args(argv)
    args.state = args.state.resolve()
    try:
        if args.command == 'refresh':
            refresh(args.state)
            print(f'Wary loose-ends review refreshed: {args.state / "review.md"}')
        elif args.command == 'show':
            print(render(view(args.state)))
        elif args.command == 'track':
            track(args.state, args.rollout, args.message, args.title, args.owner, args.next_action,
                  args.workspace, args.evidence)
            print(f'Follow-up tracked: {args.message}')
        else:
            decide(args.state, args.item, args.action, args.note, args.until, args.through)
            print(f'Review disposition recorded: {args.action}')
    except (OSError, ValueError) as error:
        parser.error(str(error))
    return 0


if __name__ == '__main__':
    sys.exit(main())
