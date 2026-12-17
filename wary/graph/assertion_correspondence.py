"""Sealed, source-checked correspondence over unchanged source revision families.

This module has no graph/runtime imports. Only explicit reviewed witnesses receive
the optional relationship properties; an assertion group never replaces an ID.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner

from wary.graph import claim_consolidation as claims

FORMAT = owner.contract('assertion-correspondence-1')
PROPERTIES = (owner.prop('assertion_group_id'), owner.prop('assertion_correspondence'))
FIELDS = {'format', 'assertion_group_id', 'representative_logical_id',
          'source_logical_ids', 'witnesses', 'review', 'review_plan_revision', 'entry_digest'}


def _hex(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value) is not None


def dumps(entry):
    return json.dumps(entry, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate correspondence JSON key')
        result[key] = value
    return result


def validate_entry(text, *, group_id=None):
    """Check exact schema, deterministic membership and seal; no source/DB access."""
    try:
        entry = json.loads(text, object_pairs_hook=_pairs) if isinstance(text, str) else deepcopy(text)
        if not isinstance(entry, dict) or set(entry) != FIELDS or entry['format'] != FORMAT:
            raise ValueError('Unknown correspondence envelope')
        if not _hex(entry['entry_digest']) or claims.digest({k: v for k, v in entry.items() if k != 'entry_digest'}) != entry['entry_digest']:
            raise ValueError('Correspondence entry seal changed')
        gid = entry['assertion_group_id']
        if gid != 'assertion-group:' + claims.digest(['reviewed assertion group', entry['representative_logical_id']]):
            raise ValueError('Correspondence group identity changed')
        if group_id is not None and group_id != gid:
            raise ValueError('Relationship group and correspondence disagree')
        logicals = entry['source_logical_ids']
        if (not isinstance(logicals, list) or len(logicals) < 2 or any(not isinstance(x, str) or not x for x in logicals)
                or logicals != sorted(set(logicals)) or entry['representative_logical_id'] not in logicals
                or not _hex(entry['review_plan_revision'])):
            raise ValueError('Invalid correspondence source family membership')
        review = entry['review']
        if (set(review) != {'reviewer', 'reason', 'source_context', 'rulings'} or
                any(not isinstance(review[k], str) or not review[k].strip() for k in ('reviewer', 'reason'))
                or not isinstance(review['source_context'], list) or not review['source_context']):
            raise ValueError('Correspondence needs explicit source review')
        contexts = review['source_context']
        if contexts != sorted(contexts, key=dumps) or len({dumps(x) for x in contexts}) != len(contexts):
            raise ValueError('Source context must be deterministic and unique')
        for context in contexts:
            if (set(context) != {'path', 'sha256'} or not isinstance(context['path'], str)
                    or not context['path'] or not _hex(context['sha256'])):
                raise ValueError('Source context needs exact file/hash pins')
        witnesses = entry['witnesses']
        if not isinstance(witnesses, list) or not witnesses or witnesses != sorted(witnesses, key=lambda w: w['edge_uuid']):
            raise ValueError('Witnesses must be sorted')
        if len({w['edge_uuid'] for w in witnesses}) != len(witnesses):
            raise ValueError('Duplicate witness relationship')
        if {w['source_logical_id'] for w in witnesses} != set(logicals):
            raise ValueError('Unwitnessed source family')
        witness_map = {w['edge_uuid']: w for w in witnesses}
        rulings = review['rulings']
        if not isinstance(rulings, list) or not rulings or rulings != sorted(rulings, key=dumps) or len({dumps(r) for r in rulings}) != len(rulings):
            raise ValueError('Reviewed rulings must be deterministic and unique')
        joined = {entry['representative_logical_id']}
        for ruling in rulings:
            if (set(ruling) != {'members', 'representative_logical_id', 'reason', 'reviewer', 'source_context'}
                    or not isinstance(ruling['members'], list)
                    or any(not isinstance(u, str) or not u for u in ruling['members'])
                    or ruling['members'] != sorted(set(ruling['members'])) or len(ruling['members']) < 2
                    or set(ruling['members']) - set(witness_map)
                    or ruling['representative_logical_id'] != entry['representative_logical_id']
                    or ruling['reviewer'] != review['reviewer']
                    or not isinstance(ruling['reason'], str) or not ruling['reason'].strip()
                    or not isinstance(ruling['source_context'], list) or not ruling['source_context']
                    or ruling['source_context'] != sorted(ruling['source_context'], key=dumps)
                    or len({dumps(c) for c in ruling['source_context']}) != len(ruling['source_context'])
                    or any(c not in contexts for c in ruling['source_context'])):
                raise ValueError('Invalid source-reviewed member ruling')
        # Each same ruling must connect the representative's component; never
        # invent a family membership from an unrelated witness in the envelope.
        pending = list(rulings)
        while pending:
            connected = [r for r in pending if joined.intersection(witness_map[u]['source_logical_id'] for u in r['members'])]
            if not connected:
                raise ValueError('Disconnected reviewed assertion membership')
            for ruling in connected:
                joined.update(witness_map[u]['source_logical_id'] for u in ruling['members'])
                pending.remove(ruling)
        if joined != set(logicals) or {u for r in rulings for u in r['members']} != set(witness_map):
            raise ValueError('Unreviewed witness membership')
        for w in witnesses:
            if set(w) != {'edge_uuid', 'record_id', 'source_logical_id', 'source_ref', 'native_evidence'}:
                raise ValueError('Invalid witness schema')
            if any(not isinstance(w[k], str) or not w[k] for k in ('edge_uuid', 'record_id', 'source_logical_id', 'source_ref')):
                raise ValueError('Witness identities required')
            anchors = w['native_evidence']
            if not isinstance(anchors, list) or not anchors or anchors != sorted(anchors, key=dumps) or len({dumps(a) for a in anchors}) != len(anchors):
                raise ValueError('Native evidence must be deterministic and unique')
            for a in anchors:
                if (set(a) != {'source_ref', 'native_id', 'start', 'end', 'quote', 'role', 'path', 'source_sha256'}
                        or a['source_ref'] != w['source_ref'] or not isinstance(a['native_id'], str) or not a['native_id']
                        or type(a['start']) is not int or type(a['end']) is not int
                        or a['start'] < 0 or not isinstance(a['quote'], str) or not a['quote']
                        or a['end'] != a['start'] + len(a['quote']) or a['role'] != 'user'
                        or dict(path=a['path'], sha256=a['source_sha256']) not in contexts):
                    raise ValueError('Invalid native evidence anchor')
        for ruling in rulings:
            member_logicals = {witness_map[u]['source_logical_id'] for u in ruling['members']}
            if ruling['representative_logical_id'] not in member_logicals:
                raise ValueError('Reviewed representative is not among ruling witnesses')
            for uid in ruling['members']:
                if any(dict(path=a['path'], sha256=a['source_sha256']) not in ruling['source_context']
                       for a in witness_map[uid]['native_evidence']):
                    raise ValueError('Reviewed ruling lacks its member native-source pins')
        return entry
    except (KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError('Malformed correspondence metadata') from exc


def _source(root, context):
    root = Path(root).resolve()
    path = (root / context['path']).resolve()
    if not path.is_relative_to(root):
        raise ValueError('Native source pin escapes repository')
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != context['sha256']:
        raise ValueError('Pinned native source hash changed')
    messages = json.loads(data.decode('utf-8'))
    if not isinstance(messages, list) or len({m['id'] for m in messages}) != len(messages):
        raise ValueError('Native source needs unique fixed message IDs')
    return {m['id']: m for m in messages}


def validate_sources(entry, root):
    """Re-read pinned native bytes and exact native spans; metadata is not proof."""
    entry = validate_entry(entry)
    sources = {c['path']: _source(root, c) for c in entry['review']['source_context']}
    for witness in entry['witnesses']:
        for a in witness['native_evidence']:
            message = sources[a['path']].get(a['native_id'])
            if (Path(a['path']).name != a['source_ref'].replace(':', '_') + '.json' or not message
                    or message.get('role') != a['role']
                    or message.get('text', '')[a['start']:a['end']] != a['quote']):
                raise ValueError('Native source identity/role/span changed')
    return entry


def exact_excerpt_spans(record, evidence, message):
    """Place existing PHILOSOPHY omission excerpts without normalizing source text.

    This is only the no-offset, nonliteral branch. Literal quotes and supplied
    offsets retain their existing path, including refusal of invalid offsets.
    """
    from wary.graph import records
    from wary.intake import owner as _owner
    try:
        philosophy = _owner.load_optional_extension('philosophy')
    except ImportError:
        philosophy = None

    quote, text = evidence.get('quote'), message.get('text', '')
    if (evidence.get('start') is not None or not isinstance(quote, str)
            or not quote or text.find(quote) >= 0):
        raise ValueError('Fallback only supports nonliteral quotes without offsets')
    if record.get(owner.prop('contract')) != owner.contract('philosophy') or record.get('name') != 'PHILOSOPHY':
        raise ValueError('Excerpt fallback is bounded to existing PHILOSOPHY evidence')
    parts = records.exact_parts(quote)
    if len(parts) < 2 or quote != ' ... '.join(parts):
        raise ValueError('Expected exact existing philosophy excerpt delimiter')
    # Search one character after the first occurrence so overlapping matches
    # remain ambiguous too; str.count() would miss them.
    for part in parts:
        first = text.find(part)
        if first < 0 or text.find(part, first + 1) >= 0:
            raise ValueError('Each native excerpt must be unique or carry exact offsets')
    spans = records.ordered_spans(parts, text)
    if spans is None:
        raise ValueError('Native excerpts must be ordered and non-overlapping')
    if philosophy is None:
        raise ValueError('philosophy module unavailable for legacy excerpt fallback')
    placed, why = philosophy.place(quote, message)
    if why or [(e['start'], e['end']) for e in placed] != spans:
        raise ValueError('Excerpt ownership or placement differs from native source')
    if [e['text'] for e in placed] != parts or any(e['respaced'] for e in placed):
        raise ValueError('Native excerpts must retain exact characters')
    return [(start, end, text[start:end]) for start, end in spans]


def prepare_entry(plan, assertion_group_id, *, root):
    """Compact one source-reviewed multi-family group; never copy full claim rows."""
    rows = [r for g in plan['groups'] for r in g['attestations']]
    claims.preflight(plan, rows)
    groups = [g for g in plan['groups'] if g['assertion_group_id'] == assertion_group_id]
    if len(groups) != 1 or len(groups[0]['source_logical_ids']) < 2:
        raise ValueError('One reviewed multi-family group required')
    group = groups[0]
    by_uuid = claims.inventory(group['attestations'])
    decisions = [d for d in plan['decisions'] if d['verdict'] == 'same' and set(d['members']) <= set(by_uuid)]
    if not decisions or len({d['reviewer'] for d in decisions}) != 1:
        raise ValueError('Explicit consistent source reviewer required')
    contexts = sorted({dumps(dict(path=c['path'], sha256=c['sha256'])): dict(path=c['path'], sha256=c['sha256'])
                       for d in decisions for c in d['source_context']}.values(), key=dumps)
    sources = {c['path']: _source(root, c) for c in contexts}
    witnesses = []
    for uid in sorted({u for d in decisions for u in d['members']}):
        record = by_uuid[uid]['record']
        anchors = []
        for e in claims._evidence(record):
            candidates = [(c, sources[c['path']].get(e['native_id'])) for c in contexts
                          if Path(c['path']).name == record[owner.prop('source_ref')].replace(':', '_') + '.json']
            if len(candidates) != 1 or not candidates[0][1]:
                raise ValueError('Witness lacks exact native source')
            context, message = candidates[0]
            if e.get('role') != message.get('role'):
                raise ValueError('Stored evidence attribution differs from native role')
            text, quote = message.get('text', ''), e.get('quote')
            start = e.get('start')
            if start is None and quote and text.count(quote) == 0:
                spans = exact_excerpt_spans(record, e, message)
            else:
                if start is None:
                    if not quote or text.count(quote) != 1:
                        raise ValueError('Native quote must be unique or carry exact offset')
                    start = text.index(quote)
                spans = [(start, start + len(quote), quote)]
            for start, end, piece in spans:
                anchors.append(dict(source_ref=record[owner.prop('source_ref')], native_id=e['native_id'], start=start,
                                    end=end, quote=piece, role=message['role'],
                                    path=context['path'], source_sha256=context['sha256']))
        witnesses.append(dict(edge_uuid=uid, record_id=record[owner.prop('record_id')], source_logical_id=record[owner.prop('logical_id')],
                              source_ref=record[owner.prop('source_ref')], native_evidence=sorted(anchors, key=dumps)))
    rulings = sorted([dict(members=sorted(d['members']), representative_logical_id=group['representative_logical_id'],
                          reviewer=d['reviewer'], reason=d['reason'],
                          source_context=sorted([dict(path=c['path'], sha256=c['sha256']) for c in d['source_context']], key=dumps))
                      for d in decisions], key=dumps)
    body = dict(format=FORMAT, assertion_group_id=assertion_group_id,
                representative_logical_id=group['representative_logical_id'], source_logical_ids=group['source_logical_ids'],
                witnesses=witnesses, review=dict(reviewer=decisions[0]['reviewer'],
                    reason='\n'.join(sorted({d['reason'] for d in decisions})), source_context=contexts, rulings=rulings),
                review_plan_revision=plan['revision'])
    return validate_sources(dict(body, entry_digest=claims.digest(body)), root)


def property_values(entry):
    entry = validate_entry(entry)
    return owner.schema_dict(wary_assertion_group_id=entry['assertion_group_id'], wary_assertion_correspondence=dumps(entry))
