"""Incremental ingestion: determine which of a source's messages are new by reconciling the current parse with
the episodes this group has committed for it. No cut or watermark is stored: the graph is the record of what
was done.

    python wary/extract/increment.py known REF --run DIR   # Graphiti venv: writes DIR/increment/<source>.json, prints one line

Episodes are one per message (split at paragraphs when long), named wary2:<digest(ref)>:<rendered offset>:<digest(body)>
(projector.episode_parts, records.plan). A message is covered when every episode tonight's parse plans for it is already a
committed episode of the group. An episode counts as committed when records.commit marked it (wary_committed), or, for
one written before that flag existed, when the source's latest projection row is committed: projection saves episodes
before it commits, so a run that failed in between leaves episodes no revision vouches for.

Modes: new (nothing committed: full run), grown (the committed messages are tonight's first messages, unchanged, and
more follow: only those are new), unchanged, changed (a committed message was edited, deleted or moved: full run, and
identity carries what is the same claim).
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import re
import sys

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner


CONTEXT_MESSAGES, CONTEXT_CHARS = 8, 40000  # earlier messages the extraction layers see, marked processed (design 2)


def committed_names(stored: list[dict], latest_committed: bool) -> set[str]:
    """The episode names a committed revision vouches for. stored: the group's episodes for the ref (name, wary_committed)."""
    return {row['name'] for row in stored
            if row.get(owner.prop('committed')) is True or (row.get(owner.prop('committed')) is None and latest_committed)}


def reconcile(parts: list[dict], stored: list[dict], latest_committed: bool) -> dict:
    """parts: tonight's planned episodes for the whole source (projector.episode_parts, each with name and messages=[native id]),
    in message order. Returns mode, reason, messages, covered (message numbers) and new (message numbers)."""
    order, planned = [], {}
    for part in parts:
        native = part['messages'][0] if part['messages'] else None
        if native not in planned:
            order.append(native)
            planned[native] = []
        planned[native].append(part['name'])
    done = committed_names(stored, latest_committed)
    covered = [n for n, native in enumerate(order, 1) if all(name in done for name in planned[native])]
    out = dict(messages=len(order), covered=covered)
    if not done:
        return dict(out, mode='new', reason='no committed episodes for this source in the group', new=list(range(1, len(order) + 1)))
    expected = {name for names in planned.values() for name in names}
    gone = sorted(done - expected)
    if gone:
        return dict(out, mode='changed', new=list(range(1, len(order) + 1)),
                    reason=f'{len(gone)} committed episode(s) not in tonight\'s parse (a message edited, deleted or moved)')
    if covered != list(range(1, len(covered) + 1)):
        return dict(out, mode='changed', new=list(range(1, len(order) + 1)),
                    reason='committed messages are not the first messages of the source')
    if len(covered) == len(order):
        return dict(out, mode='unchanged', reason='every message is already committed', new=[])
    return dict(out, mode='grown', reason=f'{len(order) - len(covered)} new message(s) after {len(covered)} committed',
                new=list(range(len(covered) + 1, len(order) + 1)))


def context_of(messages: list[dict], new: list[int], count: int = CONTEXT_MESSAGES, chars: int = CONTEXT_CHARS) -> list[int]:
    """The earlier messages shown before the new ones: up to `count` immediately before the first new message, nearest
    first, while their text fits in `chars` (the nearest one always goes)."""
    if not new:
        return []
    by_n = {m['n']: m for m in messages}
    picked, used = [], 0
    for n in range(new[0] - 1, 0, -1):
        if len(picked) == count:
            break
        size = len(by_n[n]['text'])
        if picked and used + size > chars:
            break
        picked.append(n)
        used += size
    return sorted(picked)


def cited(record: dict) -> set[int]:
    """Every source message a record cites, in its evidence, adoption, and ended_evidence."""
    return ({int(e['message']) for e in record['evidence']}
            | {int(e['message']) for a in record.get('adoption') or [] for e in a['evidence'] if 'message' in e}
            | {int(e['message']) for e in record.get('ended_evidence') or [] if 'message' in e})


def restrict(artifact: dict, new: list[int]) -> tuple[dict, list[dict]]:
    """A grown source's combined artifact keeps only records that cite a new message; one citing only earlier messages
    re-extracts what the source already holds (design 2). A kept record's `changes` naming a dropped key is dropped with
    it (the key is not in this revision). Returns (artifact, the records dropped)."""
    fresh = set(new)
    kept = [r for r in artifact['records'] if cited(r) & fresh]
    dropped = [r for r in artifact['records'] if not cited(r) & fresh]
    keys = {r['key'] for r in kept}
    kept = [dict(r, changes=[c for c in r.get('changes') or [] if c['key'] in keys]) for r in kept]
    return dict(artifact, records=kept), dropped


def render_records(records: list[dict]) -> str:
    """The source's current records, for the extraction layers: kind, stance and statement, one per line."""
    return '\n'.join(f"- {r['kind']} ({r['stance']}): {r['statement']}" for r in records)


def path(run_dir: Path, ref: str) -> Path:
    """DIR/increment/<source>.json, the source named as wary.extract.ingest names its folders (ingest.name; not imported,
    so a module reading the plan does not load the runner)."""
    return Path(run_dir) / 'increment' / f"{re.sub(r'[^A-Za-z0-9._-]', '_', ref)[:80]}.json"


def read(run_dir: Path, ref: str) -> dict | None:
    """This run's reconciliation for the source, when one was made and it is incremental (grown); else None."""
    p = path(run_dir, ref)
    if not p.exists():
        return None
    plan = json.loads(p.read_text(encoding='utf-8'))
    return plan if plan['mode'] == 'grown' else None


def _sanitized_covered_map(rows) -> dict[str, set[str]]:
    """Map hashed native block id -> committed `block_fingerprint` set across published `sanitized_note` rows."""
    from wary.intake import owner
    covered: dict[str, set[str]] = {}
    for raw_row in rows:
        row = raw_row if isinstance(raw_row, dict) else dict(raw_row)
        props = row.get('props') if 'props' in row else row
        status = row.get('screen_status') if 'screen_status' in row else (props or {}).get(owner.prop('screen_status'))
        if status != 'sanitized_note':
            continue
        committed = (props or {}).get(owner.prop('committed'))
        if committed is False:
            continue
        ids = row.get('ids') if 'ids' in row else (props or {}).get(owner.prop('message_ids'))
        fps = row.get('covered_blocks') if 'covered_blocks' in row else (props or {}).get(owner.prop('covered_blocks'))
        if not isinstance(ids, list) or not isinstance(fps, list) or len(ids) != len(fps):
            continue
        for ident, fp in zip(ids, fps):
            if isinstance(ident, str) and isinstance(fp, str):
                covered.setdefault(ident, set()).add(fp)
    return covered


def episode_delta_from_rows(
    ref,
    parts,
    blocks,
    rows,
    *,
    replay=False,
    raw_block_fingerprints: list[str] | None = None,
):
    """Compare native messages to published episode bodies given pre-fetched published episode rows.

    Supports both verbatim `screen_passed` episodes and `sanitized_note` episodes anchored via
    `wary_message_ids` + `wary_covered_blocks` hashes. When `raw_block_fingerprints` is supplied
    (for masked scrubbed blocks), sanitized coverage matches strictly against those pinned raw
    fingerprints rather than fingerprinting masked text.
    """
    from collections import Counter, defaultdict
    from wary.extract import prepare
    from wary.graph import records
    row_dicts = [row if isinstance(row, dict) else dict(row) for row in rows]
    stored = defaultdict(Counter)
    legacy = Counter()
    sanitized = _sanitized_covered_map(row_dicts)
    use_digest = any('body_sha256' in row for row in row_dicts)
    for row in row_dicts:
        if row.get('screen_status') == 'sanitized_note':
            continue
        if 'body_sha256' in row:
            body_key = row['body_sha256']
        else:
            raw_body = row['body']
            body_key = records.digest(raw_body) if (use_digest and isinstance(raw_body, str)) else raw_body
        if not row.get('ids'):
            at = row.get('at')
            legacy[(body_key, at.to_native() if hasattr(at, 'to_native') else at)] += 1
        for ident in row.get('ids') or []:
            stored[ident][body_key] += 1
    current = defaultdict(Counter)
    for part in parts:
        body_key = records.digest(part['body']) if use_digest else part['body']
        current[part['messages'][0]][body_key] += 1
    fresh = []
    for n, block in enumerate(blocks, 1):
        id_digest = records.digest(str(block['id']))
        bodies = current[block['id']]
        prior = stored[id_digest]
        remaining = bodies - prior
        for body_key in list(remaining):
            remaining[body_key] -= min(remaining[body_key], legacy[(body_key, block.get('at'))])
        remaining = +remaining
        if not remaining:
            continue
        if sanitized and id_digest in sanitized:
            if raw_block_fingerprints is not None:
                block_fp = raw_block_fingerprints[n - 1] if n - 1 < len(raw_block_fingerprints) else None
            else:
                block_fp = prepare.block_fingerprint(block)
            if block_fp and block_fp in sanitized[id_digest]:
                continue
        if remaining != bodies and not replay:
            raise ValueError(f'{ref}: message {n} contains both published and new episode parts')
        fresh.append(n)
    return fresh


async def episode_delta(
    driver,
    group,
    ref,
    parts,
    blocks,
    *,
    replay=False,
    raw_block_fingerprints: list[str] | None = None,
):
    """Compare native messages to published episode bodies across all revisions of this source."""
    from wary.graph import records
    from wary.recall.node_reads import published_episode
    rows, _, _ = await driver.execute_query(
        'MATCH (ep:Episodic {group_id:$group}) WHERE ep.name STARTS WITH $prefix AND '
        + published_episode('ep') + owner.schema_text(
            ' RETURN ep.wary_message_ids AS ids, ep.content AS body, ep.valid_at AS at, '
            'ep.wary_screen_status AS screen_status, ep.wary_covered_blocks AS covered_blocks'),
        group=group, prefix=owner.EP_PREFIX + records.digest(ref) + ':', routing_='r')
    return episode_delta_from_rows(
        ref,
        parts,
        blocks,
        rows,
        replay=replay,
        raw_block_fingerprints=raw_block_fingerprints,
    )


async def fetch_published_episode_index(driver, group: str) -> dict[str, list[dict]]:
    """Fetch all published dialogue episodes for `group` in one read-only Cypher query, indexed by ref digest.

    Hashes the live `ep.content` string returned by Neo4j in Python (never trusting stored `wary_body_sha256`) so
    batch verification has exact verbatim parity with single-ref `episode_delta` in ~10 MB RAM.
    """
    from collections import defaultdict
    from wary.graph import records
    from wary.recall.node_reads import published_episode
    ep_prefix = owner.EP_PREFIX
    rows, _, _ = await driver.execute_query(
        'MATCH (ep:Episodic {group_id:$group}) WHERE ep.name STARTS WITH $ep_prefix AND '
        + published_episode('ep') + owner.schema_text(
            ' RETURN ep.name AS name, ep.wary_message_ids AS ids, ep.content AS body, ep.valid_at AS at, '
            'ep.wary_screen_status AS screen_status, ep.wary_covered_blocks AS covered_blocks'),
        group=group, ep_prefix=ep_prefix, routing_='r')
    index: dict[str, list[dict]] = defaultdict(list)
    plen = len(ep_prefix)
    for row in rows:
        name = row.get('name') or ''
        if not name.startswith(ep_prefix):
            continue
        ref_digest, sep, _ = name[plen:].partition(':')
        if not sep or not ref_digest:
            continue
        at = row.get('at')
        raw_body = row.get('body')
        index[ref_digest].append({
            'ids': row.get('ids'),
            'body_sha256': records.digest(raw_body) if isinstance(raw_body, str) else None,
            'at': at.to_native() if hasattr(at, 'to_native') else at,
            'screen_status': row.get('screen_status'),
            'covered_blocks': row.get('covered_blocks'),
        })
    return dict(index)


async def known(
    group: str,
    ref: str,
    run_dir: Path | None,
    *,
    new_only=False,
    item: dict | None = None,
    driver=None,
    episode_index: dict[str, list[dict]] | None = None,
    check_target: bool = True,
    allow_scrubbed: bool = True,
) -> dict:
    """Graphiti venv: reconcile tonight's parse with the group's committed episodes and write DIR/increment/<source>.json."""
    from wary.graph import projector as loader
    from wary.graph import projection_target, records
    from wary.extract import prepare
    if check_target:
        projection_target.check(records.record_path(group).parent, owner.neo4j_settings(), run=run_dir)
    if item is None:
        item = loader.source(ref)
        if item is None:
            raise SystemExit(f'{ref}: not in the source selection')
        if 'source_error' in item:
            raise SystemExit(f'{ref}: cannot reconcile an unavailable source')
        try:
            prepare.prepare_source(loader, item, allow_scrubbed=allow_scrubbed)
        except prepare.NotAdmitted as why:
            prepare.fail('not_admitted', why)
        except prepare.ScrubFlagged as why:
            prepare.fail('scrub_flagged', why)
    blocks = item['dialogue'](item['raw'])
    parts = loader.episode_parts(blocks, 0)
    loader.finish_parts(item, parts, f"{item['kind']}: dialogue between {records.owner.owner_name()} and the assistant, verbatim after cleanup", True)
    for part in parts:
        part['name'] = owner.EP_PREFIX + records.digest(ref) + ':' + str(part['position']) + ':' + records.digest(part['body'])
    if new_only:
        if episode_index is not None:
            fresh = episode_delta_from_rows(ref, parts, blocks, episode_index.get(records.digest(ref), ()))
        elif driver is not None:
            fresh = await episode_delta(driver, group, ref, parts, blocks)
        else:
            drv = await loader.readonly_driver()
            try:
                fresh = await episode_delta(drv, group, ref, parts, blocks)
            finally:
                await drv.close()
        fresh_set = set(fresh)
        covered = [n for n in range(1, len(blocks) + 1) if n not in fresh_set]
        plan = dict(
            messages=len(blocks),
            covered=covered,
            mode='unchanged' if not fresh else 'grown' if covered else 'new',
            reason='verified against published native episodes',
            new=fresh,
        )
        current = []
    else:
        rows = [row for row in records.ledger(group) if row.get('ref') == ref and row.get('status') in ('planned', 'committed')]
        latest_committed = bool(rows) and rows[-1]['status'] == 'committed'
        owned_driver = driver is None
        drv = await loader.readonly_driver() if owned_driver else driver
        try:
            stored, _, _ = await drv.execute_query(
                owner.schema_text('MATCH (e:Episodic {group_id: $group}) WHERE e.name STARTS WITH $prefix '
                'RETURN e.name AS name, e.wary_committed AS wary_committed, e.content AS content, properties(e) AS props, '
                'e.valid_at AS valid_at'),
                group=group, prefix=owner.EP_PREFIX + records.digest(ref) + ':')
            current, _, _ = await drv.execute_query(
                owner.schema_text('MATCH ()-[e:RELATES_TO {group_id: $group, wary_source_ref: $ref}]->() '
                "WHERE e.wary_current = true AND coalesce(e.wary_contract, '') STARTS WITH 'wary-record' "
                'RETURN e.name AS kind, e.wary_stance AS stance, e.fact AS statement, e.wary_logical_id AS logical '
                'ORDER BY e.valid_at, e.wary_logical_id'), group=group, ref=ref)
        finally:
            if owned_driver:
                await drv.close()
        stored_rows = [dict(r) for r in stored]
        sanitized_map = _sanitized_covered_map(stored_rows)
        if sanitized_map:
            raw_stored = [
                r for r in stored_rows
                if (r.get('props') or {}).get(owner.prop('screen_status')) != 'sanitized_note'
            ]
            done_raw = committed_names(raw_stored, latest_committed)
            expected_raw = {part['name'] for part in parts}
            gone_raw = sorted(done_raw - expected_raw)
            if gone_raw:
                plan = dict(messages=len(blocks), covered=[], mode='changed',
                            reason=f"{len(gone_raw)} committed episode(s) not in tonight's parse (a message edited, deleted or moved)",
                            new=list(range(1, len(blocks) + 1)))
            else:
                by_name = {r['name']: r for r in raw_stored}
                planned_by_msg: dict = {}
                for part in parts:
                    if part['messages']:
                        planned_by_msg.setdefault(part['messages'][0], []).append(part)
                covered_nums = []
                matched_ids: set[str] = set()
                provenance_mismatch = False
                for n, b in enumerate(blocks, 1):
                    id_digest = records.digest(str(b['id']))
                    raw_parts = planned_by_msg.get(b['id'], [])
                    raw_ok = bool(raw_parts) and all(p['name'] in done_raw for p in raw_parts)
                    if raw_ok:
                        for p in raw_parts:
                            row = by_name[p['name']]
                            at = row['valid_at']
                            if hasattr(at, 'to_native'):
                                at = at.to_native()
                            if at != p['at'] or not records.episode_as_planned(row, p):
                                provenance_mismatch = True
                                raw_ok = False
                                break
                    if provenance_mismatch:
                        break
                    fp_set = sanitized_map.get(id_digest, set())
                    san_ok = prepare.block_fingerprint(b) in fp_set
                    if raw_ok or san_ok:
                        covered_nums.append(n)
                        matched_ids.add(id_digest)
                gone_sanitized = [ident for ident in sanitized_map if ident not in matched_ids]
                if provenance_mismatch:
                    plan = dict(messages=len(blocks), covered=[], mode='changed',
                                reason='native dialogue identity or provenance changed',
                                new=list(range(1, len(blocks) + 1)))
                elif gone_sanitized:
                    plan = dict(messages=len(blocks), covered=[], mode='changed',
                                reason=f"{len(gone_sanitized)} committed sanitized message(s) edited or deleted",
                                new=list(range(1, len(blocks) + 1)))
                elif not covered_nums:
                    plan = dict(messages=len(blocks), covered=[], mode='changed',
                                reason='committed sanitized episodes no longer match current messages',
                                new=list(range(1, len(blocks) + 1)))
                elif covered_nums != list(range(1, len(covered_nums) + 1)):
                    plan = dict(messages=len(blocks), covered=covered_nums, mode='changed',
                                reason='committed sanitized messages are not the first messages of the source',
                                new=list(range(1, len(blocks) + 1)))
                elif len(covered_nums) == len(blocks):
                    plan = dict(messages=len(blocks), covered=covered_nums, mode='unchanged',
                                reason='every message is covered by committed episode(s)', new=[])
                else:
                    plan = dict(messages=len(blocks), covered=covered_nums, mode='grown',
                                reason=f'{len(blocks) - len(covered_nums)} new message(s) after {len(covered_nums)} committed',
                                new=list(range(len(covered_nums) + 1, len(blocks) + 1)))
        else:
            plan = reconcile(parts, stored_rows, latest_committed)
            if plan['mode'] in ('unchanged', 'grown'):
                # Body-derived episode names cannot detect changed native IDs, timestamps, role or attachments.
                # Reconcile the exact source metadata of each covered episode with what the group published.
                by_name = {r['name']: r for r in stored_rows}
                covered = {blocks[i-1]['id'] for i in plan['covered']}
                for part in parts:
                    if part['messages'][0] not in covered:
                        continue
                    row = by_name[part['name']]
                    at = row['valid_at']
                    if hasattr(at, 'to_native'):
                        at = at.to_native()
                    if at != part['at'] or not records.episode_as_planned(row, part):
                        plan.update(mode='changed', reason='native dialogue identity or provenance changed',
                                    new=list(range(1, len(blocks) + 1)), covered=[])
                        break
    numbered = [dict(n=n, text=b.get('text') or '') for n, b in enumerate(blocks, 1)]
    active_screen = loader.scrub.ScreenList.load()
    plan_records = []
    if plan['mode'] == 'grown' and not new_only:
        for r in current:
            row = dict(r)
            if active_screen.rule_count > 0 and isinstance(row.get('statement'), str):
                row['statement'] = loader.scrub.redact_context_text(row['statement'], active_screen)
            plan_records.append(row)
        if active_screen.rule_count > 0 and plan_records:
            loader.scrub.assert_screen_clean(
                json.dumps(plan_records, ensure_ascii=False), active_screen, label='incremental plan records',
            )
    plan = dict(ref=ref, group=group, source_hash=loader.digest(item['raw'] + '\n' + item['context']),
                dialogue_sha256=prepare.dialogue_sha256(blocks), **plan,
                context=context_of(numbered, plan['new']) if plan['mode'] == 'grown' and not new_only else [],
                records=plan_records)
    if run_dir is not None:
        p = path(run_dir, ref)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(plan, indent=1, ensure_ascii=False), encoding='utf-8')
    return {k: plan[k] for k in ('mode', 'reason', 'messages')} | dict(covered=len(plan['covered']), new=len(plan['new']),
                                                                       context=len(plan['context']), records=len(plan['records']),
                                                                       _plan=plan) if run_dir is None else (
        {k: plan[k] for k in ('mode', 'reason', 'messages')} | dict(covered=len(plan['covered']), new=len(plan['new']),
                                                                    context=len(plan['context']), records=len(plan['records']))
    )


def main(argv: list[str]) -> int:
    if len(argv) != 4 or argv[0] != 'known' or argv[2] != '--run':
        print(__doc__)
        return 2
    from wary.extract import runtime_profile
    runtime_profile.configure()
    print(json.dumps(dict(status='increment_known', **asyncio.run(known(runtime_profile.group(), argv[1], Path(argv[3]))))))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
