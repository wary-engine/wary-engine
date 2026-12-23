"""Operator review queue: every record the pipeline refuses or holds, and every batch that stopped, in one
place the operator inspects. Nothing here is injected or written to the graph.

    data/state/review-queue/queue.jsonl   one JSON row per item, append-only; a row already there is not added again

Row kinds:
  held      an edit a review proposed that the code refused
  rejected  a record a review rejected
  refused   a source the pipeline could not accept (validation at accept, projection)
  stopped   a batch that stopped sending (budget cap, repeated transport failures)
  dropped   a source the batch could not start: it failed to enumerate (source_error), awaits admission review, or a
            --ref named no source; it is counted in the run's status.json and stays out until the cause is fixed
  unplaced  a project placement the code refused (optional project_assign extension when installed); the subject loads without it
  resolved  a later act that settled an earlier row (`settles` names it); reports leave settled rows out. One that
            settles a rejected row with item.act "add back" (add_back) restores the record: records.accept keeps it,
            and wary ingest re-runs its source from the rejection's own run directory

Each row is a decision structured with question, proposal (default outcome and yes/no effects), size (big or little),
blocks (what waits on it), and evidence: ref, layer, key, message, source_words (the source message text), why
(refusal/rejection/error reason), item (only fields the row does not already carry), where (run directory), and
receipt_id. id is stable, so the same item from a rerun maps to the same row. Empty fields are left out.

    python -I wary/graph/review_queue.py --from-run DIR                    adds what a run held or rejected
    python -I wary/graph/review_queue.py                                   prints a count by kind
    python -I wary/graph/review_queue.py --add-back ROW_ID WHY [SAID]      records an "add it back" approval for a row
Stdlib only: imported from the application venv and `python -I` alike.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import threading

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner
from wary.intake.process_lock import locked

ROOT = owner.ROOT
QUEUE = ROOT / 'data/state/review-queue/queue.jsonl'


def queue_path() -> Path:
    from wary.graph import records
    records.refuse_legacy_copy_settings()
    env_queue = owner.env('REVIEW_QUEUE')
    if env_queue:
        override = Path(env_queue)
        return override if override.is_absolute() else ROOT / override
    return QUEUE


KINDS = ('held', 'rejected', 'refused', 'stopped', 'resolved', 'ambiguous', 'unplaced', 'dropped', 'currency')
HELD = re.compile(r'held, not applied \((.*?)\): \S+', re.S)
WORDS = 800  # characters of the source message shown in a row; the run directory has the whole message
_LOCK = threading.Lock()


def row_id(kind: str, ref: str, layer: str, key: str, why: str) -> str:
    return hashlib.sha256('\x1f'.join((kind, ref or '', layer or '', key or '', why or '')).encode()).hexdigest()[:16]


def decision(kind: str, why: str, item, group: str | None = None) -> dict:
    """The question, the default proposal, its size and what waits on it, for one kind of item."""
    record = (item or {}).get('record') or {}
    if not isinstance(record, dict):
        record = {}
    if kind == 'rejected' and (item or {}).get('principle_kept'):
        return dict(question='Keep this record rejected? The principle in it was kept.',
                    proposal=f"Keep it rejected: the principles layer kept what it stands for, as "
                             f"\"{item['principle_kept']}\". Yes: nothing changes. No: the record is added back too.",
                    size='little', blocks='nothing')
    if kind == 'rejected':
        return dict(question='Keep this record rejected?',
                    proposal='Keep it rejected for the reviewer\'s reason. Yes: nothing changes. No: it is added back and '
                             'loads on the next run of its source.',
                    size='little', blocks='nothing')
    if kind == 'held' and record.get('kind') == 'PRINCIPLE' and ('DECISION with that stance' in why or 'another author' in why):
        return dict(question='Load this principle you adopted, under its real author?',
                    proposal='Review the principle under its original author and record the adoption separately. '
                             'Re-accept and re-project the source after review, then verify the committed records.',
                    size='little', blocks='nothing')
    if kind == 'held' and 'conflicting acts' in why:
        return dict(question='Should the approval and withdrawal be recorded separately?',
                    proposal='Check the cited messages and committed records in this group. A refusal for conflicting '
                             'acts leaves the correction unverified. Keep the combined record held and review each '
                             'act against its own evidence before projecting it.',
                    size='little', blocks='nothing')
    if kind == 'held':
        return dict(question='Apply this review edit?',
                    proposal='Leave it out until the edit is fixed: the code refused it for the reason given. Yes to '
                             'apply: the edit is corrected by hand and the source re-accepted.',
                    size='little', blocks='nothing')
    if kind == 'ambiguous':
        # Ambiguous entity mappings go to the review queue instead of merging silently.
        candidates = ', '.join((item or {}).get('candidates') or [])
        if (item or {}).get('merged'):
            return dict(question=f"Is \"{item.get('name')}\" in {item.get('source')} {candidates}?",
                        proposal=f'Merged with {candidates} by the first-name rule; the conversation does not settle it. '
                                 'Yes: nothing changes. No: that source keeps its own person on its next run.',
                        size='little', blocks='nothing')
        return dict(question=f"Who is \"{(item or {}).get('name')}\"? It could be {candidates}.",
                    proposal='Kept as its own node until you say. Name the person and the two nodes merge on the next '
                             'run of the source; say "different" and it stays apart.',
                    size='little', blocks='nothing')
    if kind == 'unplaced':
        # The code refused the model's placement. The row says what was proposed, on what evidence, and why it was refused.
        item = item or {}
        project, cited = item.get('project'), item.get('record') or item.get('quote')
        proposed = (f"The model proposed placing \"{item.get('subject')}\" under \"{project}\"" if project else
                    f"The model named \"{item.get('subject')}\" for a project")
        evidence = (f", citing record {cited}" if item.get('record') else f", quoting \"{cited}\"" if cited else '')
        return dict(question=f"{proposed}{evidence}; the code refused it ({why}). Is the placement right?",
                    proposal='Leave the placement unresolved while reviewing the cited subject and project evidence. '
                             'If confirmed, record the intended placement for a reviewed apply step.',
                    size='little', blocks='nothing')
    if kind == 'dropped':
        # wary ingest: before this a source dropped ahead of the work list was never counted or queued.
        return dict(question='This source never started. Fix the cause?',
                    proposal=f'Look at the reason first ({why}): the source stays out of the group, and every run drops it '
                             'the same way until it is fixed. Yes: fix the source or its admission and rerun. No: leave '
                             'it out.',
                    size='big' if (item or {}).get('disposition') in ('source_error', 'not_found') else 'little', blocks='this source')
    if kind == 'refused' and (item or {}).get('statement'):
        # One record a layer's code refused (from_refused): the source loads without it.
        return dict(question='Load this record the code refused?',
                    proposal='It stays out for the reason given; the rest of its source loads. Yes: the refusal is a test '
                             'case for the check or the prompt, and the record loads when the fix reruns its source. No: '
                             'nothing changes.',
                    size='little', blocks='nothing')
    if kind == 'refused':
        # A wary-dev- group is a one-off test run, not the nightly (records.DEV_PREFIX).
        dev = (group or '').startswith(owner.DEV_PREFIX)
        return dict(question='How should this source load?',
                    proposal='Inspect the recorded refusal and run artifacts. After fixing the cause, explicitly retry '
                             'the affected source with wary ingest --ref and verify the result in this group.',
                    size='little' if dev else 'big', blocks='this source')
    if kind == 'currency':
        yes_count = (item or {}).get('yes')
        review_md = (item or {}).get('review_md') or ''
        return dict(
            question=f'Review {yes_count} staged currency relation candidate(s) for this group?' if yes_count else 'Review staged currency relation candidates?',
            proposal=(
                f'Read {review_md or "currency/review.md"}, copy review.json to reviewed.json with explicit decisions '
                '(replaces, refines, suspends, hold, or none) and reviewed_by, then run `wary currency apply --group GROUP --run RUN`. '
                'No graph relation is written automatically.'
            ),
            size='little',
            blocks='nothing',
        )
    if kind == 'stopped':
        budget = 'budget' in why
        return dict(question='Retry the remaining sources with an approved budget?' if budget else 'Retry the stopped batch?',
                    proposal=('Review the recorded budget and remaining sources. Approve the budget before retrying '
                              'the remaining refs with wary ingest --ref.') if budget else
                             ('Inspect and correct the recorded stop condition. Retry the remaining refs with '
                              'wary ingest --ref and verify the run outcome.'),
                    size='little' if budget else 'big', blocks='the sources not attempted')
    return {}


def source_words(where, message):
    """The text of the source message an item rests on: the run's stage-neutral copy (`<run>/messages/<source>.json`,
    wary/extract/prepare.py), else the layer folder's own (messages.json) for a layer prepared before it existed."""
    layer = ROOT / str(where)
    neutral = layer.parents[1] / 'messages' / f'{layer.name}.json' if len(layer.parents) > 1 and where else None
    path = neutral if neutral and neutral.exists() else layer / 'messages.json'
    if message is None or not path.exists():
        return None
    for m in json.loads(path.read_text(encoding='utf-8')):
        if m['n'] == message:
            text = m['text'].strip()
            return f"{m.get('speaker') or m.get('role')}: " + (text if len(text) <= WORDS else text[:WORDS] + ' ...')
    return None


def add(kind: str, ref: str, why: str, layer: str = '', key: str = '', item=None, where='', receipt_id=None,
        message=None, settles=None, group=None, *, mlflow_run=None) -> bool:
    """Append one row unless the same item is already queued. Returns whether it was added. Fields of `item` that the
    row already carries (its ref, why, key, layer, message) are dropped from it, so nothing is said twice."""
    rid = row_id(kind, ref, layer, key, why if kind != 'resolved' else f'{settles}:{why}')
    group = group or owner.env('LOCAL_GROUP') or owner.default_group()  # the run's group
    asked = decision(kind, why, item, group) if kind != 'resolved' else {}  # from the whole item, before repeats are dropped
    where = str(where).replace('\\', '/')
    if isinstance(item, dict):
        said = [ref, why, key, layer, message]
        item = {k: v for k, v in item.items() if k not in ('ref', 'error', 'key', 'message') and not any(
            v == s for s in said if s not in (None, ''))} or None
    path = queue_path()
    with _LOCK, locked(path.with_suffix('.lock')):
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and any(json.loads(line)['id'] == rid for line in path.read_text(encoding='utf-8').split('\n') if line.strip()):
            return False
        row = dict(id=rid, at=datetime.now(timezone.utc).isoformat(timespec='seconds'), kind=kind,
                   **asked, settles=settles,
                   group=group,
                   ref=ref, layer=layer, key=key, message=message, source_words=source_words(where, message),
                   why=why, item=item, where=where, receipt_id=receipt_id or mlflow_run)
        row = {k: v for k, v in row.items() if v not in (None, '', {}, [])}
        with path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(row, ensure_ascii=False) + '\n')
    return True


def relative(path) -> str:
    try:
        return Path(path).resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def record_details(row: dict) -> dict:
    """The refused record, including for old rows that only saved a statement or message head.

    Read only this row's saved run artifacts. Window-qualified keys are resolved in that window,
    never against a different window that reused the model's K1, K2, ... numbering.
    """
    item = row.get('item') or {}
    nested = item.get('record')
    embedded = nested if isinstance(nested, dict) else item
    details = {k: embedded[k] for k in ('statement', 'evidence', 'adoption') if embedded.get(k)}
    if details.get('statement') and details.get('evidence'):
        return details
    if not row.get('where') or not row.get('key'):
        return details
    folder = ROOT / row['where']
    key = row['key']
    window = re.fullmatch(r'(.+)-w(\d+)', key)
    folders = [folder]
    if window:
        key, number = window.groups()
        folders = [folder / f'w{number}'] + sorted(folder.glob(f'*/w{number}'))
    for directory in folders:
        for name in ('records.raw.json', 'records.json'):
            try:
                artifact = json.loads((directory / name).read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            record = next((r for r in artifact.get('records', []) if r.get('key') == key), None)
            if record:
                return {**{k: record[k] for k in ('statement', 'evidence', 'adoption') if record.get(k)}, **details}
    return details


def display_evidence(row: dict) -> list[str]:
    """Report the record and cited quotes, not the unrelated start of a long source message."""
    record = record_details(row)
    lines = [f"Record: {record['statement']}"] if record.get('statement') else []
    evidence = list(record.get('evidence') or [])
    evidence += [e for a in record.get('adoption') or [] for e in a.get('evidence') or []]
    seen = set()
    for e in evidence:
        quote = e.get('quote')
        identity = (e.get('message'), quote)
        if quote and identity not in seen:
            seen.add(identity)
            lines.append(f"Quote [{e.get('message', '?')}]: {quote}")
    if not evidence and row.get('source_words'):
        lines.append(f"Words: {row['source_words']}")
    return lines


def from_review(run_dir: Path, edits: dict) -> int:
    """The held and rejected items of one layer's review edits (review-edits.json)."""
    meta = json.loads((run_dir / 'meta.json').read_text(encoding='utf-8'))
    ref, layer, added = meta.get('ref', run_dir.name), meta.get('layer', run_dir.parent.name), 0
    for u in edits.get('unsure') or []:
        if str(u.get('note', '')).startswith('held'):
            item = {k: v for k, v in (u.get('edit') or {}).items()}
            item['reviewer_reason'] = item.pop('reason', '')
            refused = HELD.match(u['note'])
            added += add('held', ref, refused.group(1) if refused else u['note'], layer, u.get('key', ''), item,
                         relative(run_dir), edits.get('receipt_id') or edits.get('mlflow_run'), u.get('message'))
    for e in edits.get('edits') or []:
        if e.get('action') == 'reject':
            kept = principle_from(run_dir, e.get('message')) if layer == 'governing' else None
            record = record_details(dict(where=relative(run_dir), key=e.get('key', '')))
            if kept:
                record['principle_kept'] = kept
            added += add('rejected', ref, e.get('reason', ''), layer, e.get('key', ''),
                         record or None, relative(run_dir), edits.get('receipt_id') or edits.get('mlflow_run'), e.get('message'))
    return added


def from_refused(artifact_path: Path) -> int:
    """The records a layer's code refused, listed in its accepted artifact's `refused` (the standing and open layers,
    2026-11-03: kept in the artifact, never queued). One row each; the reason is the code's own problems."""
    artifact = json.loads(Path(artifact_path).read_text(encoding='utf-8'))
    ref, layer, added = artifact['ref'], artifact.get('layer', Path(artifact_path).parent.parent.name), 0
    for r in artifact.get('refused') or []:
        why = '; '.join(str(p) for p in r.get('problems') or []) or 'refused'
        record = {k: v for k, v in r.items() if k not in ('problems', 'layer', 'window', 'key')}
        key = f"{r.get('key', '')}-w{r['window']}" if r.get('window') else r.get('key', '')  # the model's key, per window
        message = next((e.get('message') for e in r.get('evidence') or []), None)
        added += add('refused', ref, why, layer, key, record, relative(Path(artifact_path).parent),
                     artifact.get('extraction_run'), message)
    return added


def principle_from(run_dir: Path, message) -> str | None:
    """A principle the same source's principles layer accepted from the same message, if any."""
    accepted = run_dir.parent.parent / 'principles' / run_dir.name / 'accepted.json'
    if message is None or not accepted.exists():
        return None
    for r in json.loads(accepted.read_text(encoding='utf-8')).get('records') or []:
        if any(x.get('message') == message for x in r.get('evidence') or []):
            return r['statement']
    return None


def from_run(run: Path) -> int:
    """What an earlier batch run held, rejected or refused: every review-edits.json under it (an original, where a later
    edit replaced it, is the one read: review-edits.orig.json), and refused records from each accepted layer."""
    added = 0
    for edits in sorted(run.glob('*/*/review-edits.json')):
        original = edits.with_name('review-edits.orig.json')
        added += from_review(edits.parent, json.loads((original if original.exists() else edits).read_text(encoding='utf-8')))
    for layer in ('governing', 'principles', 'standing', 'open'):
        for artifact in sorted(run.glob(f'{layer}/*/accepted.json')):
            added += from_refused(artifact)
    return added


ADD_BACK = 'add back'


def add_back(rejected: str, why: str, said: str | None = None) -> bool:
    """Operator override ("No" to a rejected row): appends a resolved row that settles the rejection and marks it
    to be added back, carrying the record's statement so a later extraction of the same source that rejects the
    same statement again is restored too (records.add_backs). said: optional rationale."""
    row = next((r for r in rows() if r['id'] == rejected), None)
    if row is None or row['kind'] != 'rejected':
        raise ValueError(f'{rejected} is not a rejected row in the queue')
    raw = ROOT / row['where'] / 'records.json'
    statement = next((r['statement'] for r in json.loads(raw.read_text(encoding='utf-8'))['records']
                      if r['key'] == row['key']), None) if raw.exists() else None
    return add('resolved', row['ref'], why, row.get('layer', ''), row.get('key', ''),
               dict(act=ADD_BACK, statement=statement, said=said), row.get('where', ''), settles=rejected,
               group=row.get('group'))


def added_back(ref: str, layer: str) -> list[dict]:
    """The add-back rows for one source's layer."""
    return [r for r in rows() if r['kind'] == 'resolved' and (r.get('item') or {}).get('act') == ADD_BACK
            and r['ref'] == ref and r.get('layer', '') == layer]


def rows() -> list[dict]:
    path = queue_path()
    with locked(path.with_suffix('.lock')):
        queued = [json.loads(line) for line in path.read_text(encoding='utf-8').split('\n') if line.strip()] if path.exists() else []
    for row in queued:
        proposal = row.get('proposal', '')
        if any(old in proposal for old in ('already loaded', 'governing DECISION', 'project_assign.py',
                                           'every night', 'next night', 'relation stage waits for the next run')):
            row.update(decision(row['kind'], row.get('why', ''), row.get('item'), row.get('group')))
    return queued


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure') and (getattr(sys.stdout, 'encoding', '') or '').lower().replace('_', '').replace('-', '') != 'utf8':
        sys.stdout.reconfigure(encoding='utf-8', errors=getattr(sys.stdout, 'errors', None))
    if len(sys.argv) == 3 and sys.argv[1] == '--from-run':
        print(json.dumps(dict(added=from_run(Path(sys.argv[2])))))
    if len(sys.argv) in (4, 5) and sys.argv[1] == '--add-back':
        print(json.dumps(dict(added_back=add_back(*sys.argv[2:]))))
    queued = rows()
    settled = {r['settles'] for r in queued if r['kind'] == 'resolved'}
    print(json.dumps({k: sum(r['kind'] == k for r in queued) for k in KINDS} | dict(open=sum(
        r['kind'] != 'resolved' and r['id'] not in settled for r in queued))))
