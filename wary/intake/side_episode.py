"""The source episode a side writer cites (philosophy, world state, project context; links.py matches this).

The main projection (projector.py, records.py) gives every part of a conversation one Episodic node whose uuid is
`records.ident(group, 'episode', 'wary2:' + digest(ref) + ':' + position + ':' + digest(body))`, the parts being
`projector.episode_parts` over the source's dialogue blocks. The pipeline's prepared messages are those same blocks, numbered,
so a side writer computes the uuid from them and never has to ask the graph which episode "is" the message. A lookup that
missed wrote an edge citing nothing, and every rerun skipped it because its id existed (schema audit, 2026-11-02).

`locate` returns the episode uuid, how the chunk was chosen and whether it had to be written. An episode the main load
has not written is written here, with the metadata the prepared messages can give, but only once the projection ledger
holds an entry for the source: before that records.project refuses a source whose objects exist with no record entry,
so the episode is not written, `episode` is None and the edge is written without one (`episode_status`); the rerun that
finds the source recorded attaches it. The main load's own write of an absent episode is the same node under the same uuid.
"""
from __future__ import annotations

from datetime import datetime, timezone

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner

QUOTE = 'quote'
FALLBACK = 'first chunk, quote in no chunk'
NOT_LOADED = 'source episode not loaded in this group'


def blocks_of(messages: list[dict]) -> list[dict]:
    """The prepared messages as the dialogue blocks episode_parts reads (speaker, text, id, role, time)."""
    out = []
    for m in messages:
        at = m.get('at')
        try:
            when = datetime.fromisoformat(str(at)) if at and str(at) != 'None' else None
        except ValueError:
            when = None
        if when and not when.tzinfo:
            when = when.replace(tzinfo=timezone.utc)
        out.append(dict(speaker=m['speaker'], text=m['text'], id=m['id'], role=m['role'], at=when,
                        time_basis=m.get('time_basis')))
    return out


def episodes_of(group: str, ref: str, messages: list[dict]) -> list[dict]:
    """Every episode the main load gives this source: part dicts with name and uuid, the main load's own naming."""
    from wary.intake import personal_sources
    from wary.graph import records
    loader = personal_sources._sibling('load')
    if messages and all('pos' in m for m in messages):
        # Each message at its own offset in the whole dialogue (prepare.parse): right for a grown source's new messages
        # alone (wary/extract/increment.py), where parts over the list would restart at 0 and name episodes the load never wrote.
        parts = []
        for m, block in zip(messages, blocks_of(messages)):
            for part in loader.episode_parts([block], 0):
                parts.append(dict(part, position=part['position'] + m['pos']))
    else:
        parts = loader.episode_parts(blocks_of(messages), 0)
    for part in parts:
        part['name'] = owner.EP_PREFIX + records.digest(ref) + ':' + str(part['position']) + ':' + records.digest(part['body'])
        part['uuid'] = records.ident(group, 'episode', part['name'])
    return parts


def chosen(parts: list[dict], native_id, quote: str) -> tuple[dict, str]:
    """The episode of that message holding the quote, else the message's first one, and how."""
    from wary.graph import records
    mine = sorted((p for p in parts if native_id in p['messages']), key=lambda p: p['position'])
    if not mine:
        raise LookupError(f'message {native_id!r} is in no episode of the prepared messages')
    hit = next((p for p in mine if quote and quote in p['body']), None)
    if hit is None:
        hit = next((p for p in mine if records.match(quote, p['body']) != 'none'), None)
    return (hit, QUOTE) if hit else (mine[0], FALLBACK)


async def write(driver, group: str, ref: str, part: dict) -> None:
    """The episode as the main load writes it (records.project): an Episodic node, then the wary_* metadata."""
    from wary.intake import owner
    from wary.intake import personal_sources
    loader = personal_sources._sibling('load')
    from graphiti_core.nodes import EpisodeType, EpisodicNode
    if part['at'] is None:
        raise LookupError(f"message {part['messages']} has no time of its own; its episode takes the source's time, "
                          'which only the main load knows')
    item = dict(ref=ref, kind='conversation (written by a side stage)', title='', project_hint='')
    loader.finish_parts(
        item,
        [part],
        f"{item['kind']}: dialogue between {owner.owner_name()} and the assistant, verbatim after cleanup",
        True,
    )
    await EpisodicNode(uuid=part['uuid'], name=part['name'], group_id=group, labels=[],
                       created_at=datetime.now(timezone.utc), source=EpisodeType.message,
                       source_description=part['description'], content=part['body'], valid_at=part['at'],
                       entity_edges=[]).save(driver)
    await driver.execute_query('MATCH (e:Episodic {group_id: $group, uuid: $uuid}) SET e += $metadata',
                               group=group, uuid=part['uuid'], metadata=part['metadata'])


async def locate(driver, group: str, ref: str, messages: list[dict], native_id, quote: str, *,
                 require_exact: bool = False) -> dict:
    """{episode, how, written}: the uuid the main load gives the episode holding `quote` in message `native_id`, written
    when absent and the source is in the projection ledger. `how` is QUOTE, or FALLBACK when no chunk of the message holds
    the quote. A source the ledger does not hold yet and whose episode is absent gives episode None, status NOT_LOADED."""
    from wary.graph import records
    part, how = chosen(episodes_of(group, ref, messages), native_id, quote)
    if require_exact and (not quote or quote not in part['body']):
        raise LookupError('no single native episode contains the exact quote')
    present = await records.existing(driver, group, [part['uuid']])
    if part['uuid'] not in present:
        if not any(row['ref'] == ref for row in records.ledger(group)):
            return dict(episode=None, how=how, written=False, status=NOT_LOADED)
        await write(driver, group, ref, part)
    if require_exact:
        rows, _, _ = await driver.execute_query(
            'MATCH (e:Episodic {group_id: $group, uuid: $uuid}) RETURN e.content AS content',
            group=group, uuid=part['uuid'])
        if len(rows) != 1 or rows[0]['content'] != part['body']:
            raise LookupError('stored episode differs from the verified native episode')
    return dict(episode=part['uuid'], how=how, written=part['uuid'] not in present)


def cite(evidence: dict, found: dict) -> dict:
    """The evidence naming its episode; a fallback chunk says so on the evidence itself, and an episode not yet
    written says why (`episode_status`), for the rerun to attach."""
    if found['how'] == FALLBACK and evidence.get('match') == 'exact':
        evidence = dict(evidence, match='none')
    if found['episode'] is None:
        return dict(evidence, episode_status=found['status'])
    return dict(evidence, episode=found['episode'], **({} if found['how'] == QUOTE else dict(episode_how=found['how'])))


def ids(evidence: list[dict]) -> list[str]:
    """The episodes the evidence names, for an edge's `episodes`: none for evidence still waiting on its episode."""
    return [e['episode'] for e in evidence if e.get('episode')]
