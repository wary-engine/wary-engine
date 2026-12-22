"""Explicit, source-pinned entity choices shared by accepted records and side-layer adapters.

The model chooses a supplied UUID or leaves identity distinct/unresolved. Code pins the inventory and native
evidence. This module never decides sameness from names, similarity, source co-occurrence or an attribute value.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import datetime
from pathlib import Path

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner

CONTRACT = owner.contract('entity-binding')
RESOLUTIONS = ('reuse', 'distinct', 'unresolved')


class BindingRefused(ValueError):
    """An explicit choice cannot be supported by its pinned source and inventory."""


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'),
                                    default=str).encode('utf-8')).hexdigest()


def _native(messages):
    by_id, by_number = {}, {}
    for n, message in enumerate(messages, 1):
        native = message.get('id') or message.get('native_id')
        if not isinstance(native, str) or not native or native in by_id:
            raise BindingRefused('Binding source requires unique native message identities')
        by_id[native] = message
        number = message.get('n', n)
        if number in by_number:
            raise BindingRefused('Binding source repeats a message number')
        by_number[number] = (native, message)
    return by_id, by_number


def source_digest(ref: str, messages: list[dict]) -> str:
    """Pin native identity, body, role and source time; process numbering/export bookkeeping is excluded."""
    _native(messages)
    def at(value):
        if value is None:
            return None
        try:
            return datetime.fromisoformat(str(value).replace('Z', '+00:00')).isoformat()
        except ValueError:
            return str(value)
    return _digest(dict(source_ref=ref, messages=[dict(native_id=m.get('id') or m.get('native_id'),
        role=m.get('role'), text=m.get('text') or '', at=at(m.get('at'))) for m in messages]))


def _candidate_rows(candidates):
    from wary.graph import person_names
    by_id = {}
    for candidate in candidates:
        c = dict(candidate)
        uid, name, labels = c.get('uuid'), c.get('name'), c.get('labels')
        if (not isinstance(uid, str) or not uid or not isinstance(name, str) or not name
                or not isinstance(labels, list) or not labels or any(not isinstance(x, str) for x in labels)
                or not isinstance(c.get('scope'), str) or not c['scope']):
            raise BindingRefused('Candidate requires exact UUID, name, labels and stored scope')
        if uid in by_id:
            raise BindingRefused(f'Ambiguous/repeated candidate UUID: {uid}')
        c['labels'] = sorted(set(labels))
        c['source_refs'] = sorted(set(c.get('source_refs') or []))
        c['native_ids'] = sorted(set(c.get('native_ids') or []))
        if 'reviewed_keys' in c:
            raw_keys = c['reviewed_keys']
            if not isinstance(raw_keys, list) or any(not isinstance(x, str) or not x for x in raw_keys):
                raise BindingRefused('Candidate reviewed_keys must be a list of nonempty UUID strings')
            cleaned = sorted(set(raw_keys))
            if cleaned:
                c['reviewed_keys'] = cleaned
            else:
                c.pop('reviewed_keys', None)
        c.setdefault('stored', True)
        if not isinstance(c['stored'], bool):
            raise BindingRefused('Candidate stored state must be explicit')
        c['eligible'] = not ('Person' in labels and not person_names.shareable(name))
        by_id[uid] = c
    return [by_id[uid] for uid in sorted(by_id)]


def make_manifest(ref: str, messages: list[dict], candidates: list[dict], *, group: str,
                  accepted_readings: list[dict] | None = None) -> dict:
    if not isinstance(group, str) or not group:
        raise BindingRefused('Entity inventory requires its destination group')
    from wary.intake import scrub as _scrub
    active_screen = _scrub.ScreenList.load()
    rows = _candidate_rows(candidates)
    readings = list(accepted_readings) if accepted_readings else []
    if active_screen.rule_count > 0:
        rows = [c for c in rows if not _scrub.object_screen_flagged(c, active_screen)]
        readings = [r for r in readings if not _scrub.object_screen_flagged(r, active_screen)]
    out = dict(contract=CONTRACT, group=group, source_ref=ref, source_digest=source_digest(ref, messages),
               source_native_ids=[m.get('id') or m.get('native_id') for m in messages],
               candidates=rows)
    if readings:
        out['accepted_readings'] = readings
    out['manifest_digest'] = _digest(out)
    return out


def validate_manifest(manifest: dict, ref: str, messages: list[dict]) -> dict:
    if manifest.get('contract') != CONTRACT or manifest.get('source_ref') != ref:
        raise BindingRefused('Entity inventory belongs to another contract/source')
    if manifest.get('source_digest') != source_digest(ref, pinned_messages(manifest, messages)):
        raise BindingRefused('Entity inventory source content/native identity changed')
    if manifest.get('manifest_digest') != _digest({k: v for k, v in manifest.items() if k != 'manifest_digest'}):
        raise BindingRefused('Entity inventory digest changed')
    rows = _candidate_rows(manifest.get('candidates') or [])
    if rows != manifest.get('candidates'):
        raise BindingRefused('Entity inventory is not the validated candidate representation')
    return {c['uuid']: c for c in rows}


def pinned_messages(manifest: dict, messages: list[dict]) -> list[dict]:
    """Recover the exact ordered native selection from a full source; no-list legacy manifests stay exact-only."""
    by_id, _ = _native(messages)
    ids = manifest.get('source_native_ids')
    if ids is None:
        return messages
    if (not isinstance(ids, list) or any(not isinstance(i, str) or not i for i in ids)
            or len(set(ids)) != len(ids) or any(i not in by_id for i in ids)):
        raise BindingRefused('Pinned entity source has missing/duplicate/unknown native identities')
    selected = [by_id[i] for i in ids]
    if manifest.get('source_digest') != source_digest(manifest['source_ref'], selected):
        raise BindingRefused('Pinned entity source content/native identity changed')
    return selected


def get_manifest(reference: dict, artifact: dict, default: dict | None = None) -> dict:
    """Each record retains the exact stage inventory it read, even after subsequent lenses extend the context."""
    digest = reference.get('manifest_digest')
    manifest = (artifact.get('entity_manifests') or {}).get(digest)
    if manifest is None:
        single = artifact.get('entity_bindings') or default
        if single and single.get('manifest_digest') == digest:
            manifest = single
    if manifest is None:
        raise BindingRefused(f'Entity choice names an unavailable stage manifest: {digest}')
    return manifest


def rebase_manifest(manifest: dict, messages: list[dict], *, ref: str | None = None,
                    group: str | None = None) -> dict:
    """Pin a side layer's exact fresh subset; carried candidates/readings remain provenance context only."""
    if (manifest.get('contract') != CONTRACT
            or manifest.get('manifest_digest') != _digest({k: v for k, v in manifest.items() if k != 'manifest_digest'})
            or (ref is not None and ref != manifest.get('source_ref'))
            or (group is not None and group != manifest.get('group'))):
        raise BindingRefused('Cannot rebase an altered inventory or another source/group')
    return make_manifest(manifest['source_ref'], messages, manifest['candidates'], group=manifest['group'],
                         accepted_readings=manifest.get('accepted_readings'))


def schema() -> dict:
    """Two-field JSON-schema fragment to merge into an existing per-record object schema."""
    return dict(type='object', properties=dict(entity_resolution=dict(type='string', enum=list(RESOLUTIONS)),
        entity_reference=dict(type='string')), required=['entity_resolution', 'entity_reference'], additionalProperties=False)


def instruction() -> str:
    return ('For each subject choose entity_resolution: reuse only when the source supports the same thing as an '
            'eligible supplied candidate; set entity_reference to that exact UUID. Use distinct when this is a '
            'different thing, or unresolved when identity cannot be settled; entity_reference is empty for both. '
            'Descriptions/properties and similar names alone do not establish identity. Never collapse a plural '
            'person reference onto one individual. Keep the subject type compatible with the candidate labels. '
            'Retain the original subject wording and evidence; do not invent a globally canonical name.')


def _prompt_candidate(candidate: dict) -> dict:
    row = dict(uuid=candidate['uuid'], name=candidate['name'], labels=candidate['labels'])
    if candidate.get('aliases'):
        row['aliases'] = candidate['aliases']
    if candidate.get('evidence'):
        row['evidence'] = candidate['evidence']
    return row


def context_text(manifest: dict, allowed_labels=None) -> str:
    """A source-qualified inventory; no model-generated names or inferred correspondences are added."""
    allowed = set(allowed_labels) if allowed_labels is not None else None
    candidates = [
        _prompt_candidate(c)
        for c in manifest['candidates']
        if c.get('eligible') and (allowed is None or bool(set(c.get('labels') or ()) & allowed))
    ]
    return 'ENTITY CANDIDATES (UUID references; source provenance is context, not proof of identity):\n' + json.dumps(
        candidates, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str) + (
        '\nALREADY ACCEPTED READINGS (claims remain separate from entity identity):\n' +
        json.dumps(manifest.get('accepted_readings', []), ensure_ascii=False, sort_keys=True,
                   separators=(',', ':'), default=str))


def _evidence(record: dict, messages: list[dict]) -> list[dict]:
    from wary.graph import records
    by_id, by_number = _native(messages)
    out = []
    for e in record.get('evidence') or []:
        if e.get('native_id'):
            native, message = e['native_id'], by_id.get(e['native_id'])
        else:
            native, message = by_number.get(e.get('message'), (None, None))
        quote = e.get('quote')
        if message is None or not isinstance(quote, str) or records.match(quote, message.get('text') or '') != 'exact':
            raise BindingRefused('Entity choice lacks exact evidence in the current native source')
        span = dict(native_id=native, quote=quote, role=message.get('role'))
        if span not in out:
            out.append(span)
    if not out:
        raise BindingRefused('Entity choice requires native source evidence')
    return out


def _check_reference(reference, manifest, ref, messages, label, name):
    from wary.graph import person_names
    candidates = validate_manifest(manifest, ref, messages)
    if (reference.get('manifest_digest') != manifest['manifest_digest'] or reference.get('source_ref') != ref
            or reference.get('source_digest') != manifest['source_digest']
            or reference.get('mention') != name or reference.get('label') != label):
        raise BindingRefused('Entity choice does not match its source, manifest or accepted subject')
    resolution = reference.get('resolution')
    if resolution not in RESOLUTIONS:
        raise BindingRefused(f'Unknown entity resolution: {resolution}')
    # Recheck code-derived evidence even when reading a previously saved accepted artifact.
    actual = _evidence(dict(evidence=reference.get('evidence')), pinned_messages(manifest, messages))
    if actual != reference.get('evidence'):
        raise BindingRefused('Entity binding native evidence changed')
    uid = reference.get('candidate_uuid') or ''
    if resolution != 'reuse':
        if uid:
            raise BindingRefused('Non-reuse entity choice must not name a target')
        return None
    candidate = candidates.get(uid)
    if candidate is None:
        raise BindingRefused(f'Unknown entity candidate: {uid}')
    if (not candidate['eligible'] or label not in candidate['labels']
            or reference.get('candidate_name') != candidate['name'] or reference.get('candidate_label') != label):
        raise BindingRefused('Entity target is composite, type-incompatible or not the exact supplied candidate')
    if label == 'Person' and person_names.is_list(name):
        raise BindingRefused('A plural person mention cannot reuse one individual')
    return candidate


def decorate_record(record: dict, manifest: dict, messages: list[dict]) -> dict:
    """Return a decorated copy only after validation. The original model/accepted payload is never changed on refusal."""
    out = dict(record)
    if 'entity_resolution' not in record and 'entity_reference' not in record:
        return out  # A legacy accepted artifact is explicitly left on its existing path.
    ref = manifest['source_ref']
    candidates = validate_manifest(manifest, ref, messages)
    resolution, uid = record.get('entity_resolution'), record.get('entity_reference')
    if not isinstance(uid, str):
        raise BindingRefused('entity_reference must be a UUID string or empty')
    reference = dict(manifest_digest=manifest['manifest_digest'], source_ref=ref,
        source_digest=manifest['source_digest'], resolution=resolution, mention=record['subject'],
        label=record['subject_type'], candidate_uuid=uid,
        evidence=_evidence(record, pinned_messages(manifest, messages)))
    if resolution == 'reuse' and uid in candidates:
        reference.update(candidate_name=candidates[uid]['name'], candidate_label=record['subject_type'])
    _check_reference(reference, manifest, ref, messages, record['subject_type'], record['subject'])
    if record.get('subject_reference') not in (None, reference):
        raise BindingRefused('Record already carries a different entity choice')
    out.pop('entity_resolution', None)
    out.pop('entity_reference', None)
    out['subject_reference'] = reference
    if resolution == 'unresolved':
        note = 'Entity identity unresolved; the source-scoped mention remains provisional.'
        out['uncertainty'] = '; '.join(x for x in (out.get('uncertainty'), note) if x)
    return out


def _candidate_key_sets(candidates: list[dict]) -> tuple[set[str], set[str]]:
    """Return (live_uuids, retired_reviewed_keys) across all manifest candidates."""
    live: set[str] = set()
    retired: set[str] = set()
    for c in candidates:
        uid = c['uuid']
        live.add(uid)
        for rk in c.get('reviewed_keys') or ():
            if rk != uid:
                retired.add(rk)
    return live, retired


def _retired_reviewed_keys(uid: str, correspondence, group: str, *, context: str) -> set[str]:
    """Extract retired/folded subject UUIDs from a live node's sealed correspondence history; fail closed if corrupt."""
    if correspondence is None:
        return set()
    from wary.graph import concept_correspondence as cc
    try:
        keys = cc.reviewed_keys(
            owner.schema_dict(uuid=uid, wary_concept_correspondence=correspondence),
            group,
        )
    except cc.CorrespondenceRefused as exc:
        raise BindingRefused(f'{context}: {exc}') from exc
    return {k for k in keys if k != uid}


def _resolve_non_reuse(group: str, ref: str, label: str, name: str, resolution: str,
                       live: set[str], retired: set[str]) -> tuple[str, str, str]:
    """Resolve (uid, scope, raw_shown) for a distinct or unresolved explicit choice without resurrecting folded keys."""
    from wary.graph import person_names, records
    claimed = live | retired
    raw_shown = records.canonical_name(label, name)
    non_shareable_person = label == 'Person' and not person_names.shareable(raw_shown)
    key = ((ref, label, raw_shown.lower()) if (resolution == 'unresolved' or non_shareable_person)
           else records.entity_key(ref, label, raw_shown))
    uid = records.ident(group, 'entity', *key)
    if resolution == 'distinct' and key[0] == 'shared' and uid in claimed:
        key = (ref, label, raw_shown.lower())
        uid = records.ident(group, 'entity', *key)
    scope = ref if key[0] == ref else 'shared'
    if resolution == 'distinct' and uid in claimed:
        raise BindingRefused('Distinct choice collides with an existing key; identity needs an explicit disambiguator')
    if resolution == 'unresolved' and uid in retired:
        raise BindingRefused('Unresolved entity key belongs to a reviewed folded identity; reprepare identity context before writing')
    return uid, scope, raw_shown


def bind(reference: dict, manifest: dict, ref: str, messages: list[dict], label: str, name: str, group: str) -> dict:
    """Resolve an explicit validated choice into an existing/precomputed identity, never a heuristic match."""
    from wary.graph import records
    if manifest.get('group') != group:
        raise BindingRefused('Entity inventory belongs to another destination group')
    candidate = _check_reference(reference, manifest, ref, messages, label, name)
    resolution = reference['resolution']
    if candidate:
        uid, shown, scope = candidate['uuid'], candidate['name'], candidate['scope']
        if label == 'Artifact' and scope == ref:
            shown = records.scoped_artifact_name(ref, shown)
        raw_shown = shown
    else:
        live, retired = _candidate_key_sets(manifest['candidates'])
        uid, scope, raw_shown = _resolve_non_reuse(group, ref, label, name, resolution, live, retired)
        shown = records.scoped_artifact_name(ref, raw_shown) if label == 'Artifact' and scope == ref else raw_shown
    decision = dict(reference, resolved_uuid=uid, resolved_name=shown, resolved_label=label, resolved_scope=scope,
                    target_stored=candidate['stored'] if candidate else False)
    attributes = {owner.prop('entity_bindings'): json.dumps([decision], ensure_ascii=False, sort_keys=True)}
    if shown != raw_shown:
        aliases = records.clean_aliases(shown, [raw_shown])
        if aliases:
            attributes[owner.prop('aliases')] = aliases
    if resolution == 'unresolved':
        attributes[owner.prop('entity_pending')] = True
    return dict(uuid=uid, name=shown, label=label, scope=scope, attributes=attributes, decision=decision)


def extend_manifest(manifest: dict, accepted_artifact: dict, messages: list[dict], group: str) -> dict:
    """Add already accepted subjects, using the exact key/binding projection uses. No semantic inference or call."""
    from wary.graph import records
    from wary.graph import person_names
    ref = manifest['source_ref']
    by_id = validate_manifest(manifest, ref, messages)
    selected = pinned_messages(manifest, messages)
    if manifest.get('group') != group or accepted_artifact.get('ref', ref) != ref:
        raise BindingRefused('Accepted continuity belongs to another group/source')
    by_id = {uid: dict(c) for uid, c in by_id.items()}
    readings = list(manifest.get('accepted_readings') or [])
    for record in accepted_artifact.get('records') or []:
        label, name = record['subject_type'], record['subject']
        reference = record.get('subject_reference')
        used = get_manifest(reference, accepted_artifact, manifest) if reference else None
        # A later lens may read a narrower native subset than the stage that
        # accepted this record. Keep the full available source for its own
        # manifest checks; the returned stage selection stays exact below.
        record_messages = pinned_messages(used, messages) if used else selected
        native = _evidence(record, record_messages)
        reading = {k: record[k] for k in ('kind', 'statement', 'subject', 'subject_type', 'stance', 'conditions',
                   'reason', 'uncertainty', 'actor_role', 'actor_name', 'subject_reference') if k in record}
        reading.update(source_ref=ref, evidence=native)
        if reading not in readings:
            readings.append(reading)
        if label == 'Person' and not person_names.shareable(name):
            continue  # Collective/descriptor readings remain in accepted context, never individual merge targets.
        if reference:
            bound = bind(reference, used, ref, messages, label, name, group)
            uid, name, label, scope = (bound[k] for k in ('uuid', 'name', 'label', 'scope'))
        else:
            name, label = records.thing_for(label, name, records.chat_assistant(ref, selected) or 'assistant', False)
            name = records.canonical_name(label, name)
            if label == 'Person':
                name, separate, _ = records.person_for(ref, group, name)
            else:
                separate = False
            key = (ref, label, name.lower()) if separate else records.entity_key(ref, label, name)
            uid, scope = records.ident(group, 'entity', *key), (ref if key[0] == ref else 'shared')
            raw_name = name
            if label == 'Artifact' and scope == ref:
                name = records.scoped_artifact_name(ref, raw_name)
        candidate = by_id.get(uid)
        if candidate is None:
            reviewed_owners = [c for c in by_id.values() if uid in (c.get('reviewed_keys') or ())]
            if reviewed_owners:
                if reference:
                    raise BindingRefused('Accepted subject collides with a reviewed folded identity')
                if len(reviewed_owners) > 1:
                    raise BindingRefused('Accepted subject matches multiple reviewed identities')
                owner_c = reviewed_owners[0]
                if label not in owner_c['labels']:
                    raise BindingRefused('Accepted subject has a type-incompatible existing identity')
                if owner_c['scope'] != scope:
                    raise BindingRefused('Accepted subject collides with a reviewed folded identity')
                candidate = owner_c
                uid = owner_c['uuid']
        if candidate is not None and label not in candidate['labels']:
            raise BindingRefused('Accepted subject has a type-incompatible existing identity')
        if candidate is None:
            aliases = records.clean_aliases(name, [*(bound['attributes'].get(owner.prop('aliases')) or [] if reference else [raw_name])])
            candidate = dict(uuid=uid, name=name, labels=[label], scope=scope, source_refs=[], native_ids=[],
                             evidence=[], stored=False, accepted_not_yet_stored=True,
                             **({'aliases': aliases} if aliases else {}))
        candidate = dict(candidate)
        candidate['source_refs'] = sorted(set(candidate.get('source_refs', [])) | {ref})
        candidate['native_ids'] = sorted(set(candidate.get('native_ids', [])) | {e['native_id'] for e in native})
        candidate['evidence'] = list(candidate.get('evidence') or [])
        for e in native:
            span = dict(e, source_ref=ref)
            if span not in candidate['evidence']:
                candidate['evidence'].append(span)
        by_id[uid] = candidate
    return make_manifest(ref, selected, list(by_id.values()), group=group, accepted_readings=readings)


async def collect_candidates(driver, group: str, ref: str, named_candidates=(), messages=None) -> list[dict]:
    """Read this source's stored subjects/world facts plus explicitly named shared nodes/aliases. No fuzzy lookup."""
    from wary.intake import owner
    from wary.graph import person_names
    from wary.graph import records
    names = sorted(set(named_candidates))
    if any(not isinstance(n, str) or not n for n in names):
        raise BindingRefused('Named candidates must be explicit nonempty names')
    text = '\n'.join(m.get('text') or '' for m in messages or [])
    words = sorted({w.casefold() for w in re.findall(r'\b[^\W\d_]+\b', text)})
    owner_names = list(owner.owner_aliases())
    assistant_set = {
        m['speaker'].strip().casefold()
        for m in (messages or ())
        if m.get('role') == 'assistant' and isinstance(m.get('speaker'), str) and m['speaker'].strip()
    }
    chat_asst = records.chat_assistant(ref, list(messages) if messages else None)
    if chat_asst:
        assistant_set.add(chat_asst.casefold())
        fam = records.assistant_family(chat_asst)
        if fam:
            assistant_set.add(fam.casefold())
    assistant_names = sorted(assistant_set)
    rows, _, _ = await driver.execute_query(
        owner.schema_text('MATCH (n:Entity {group_id: $group}) WHERE '
        'EXISTS { MATCH ()-[r:RELATES_TO {group_id: $group, wary_source_ref: $ref}]->(n) } '
        'OR (n.wary_scope = "shared" AND ((n:Person AND toLower(n.name) IN $owner_names) '
        'OR (n:Assistant AND toLower(n.name) IN $assistant_names) OR n.name IN $names '
        'OR any(a IN coalesce(n.wary_aliases, []) WHERE a IN $names) '
        'OR ($text <> "" AND (toLower($text) CONTAINS toLower(n.name) '
        'OR any(a IN coalesce(n.wary_aliases, []) WHERE toLower($text) CONTAINS toLower(a)) '
        'OR (n:Person AND toLower(split(n.name, " ")[0]) IN $words))))) '
        'OPTIONAL MATCH ()-[r:RELATES_TO {group_id: $group}]->(n) '
        'RETURN n.uuid AS uuid, n.name AS name, labels(n) AS labels, n.wary_scope AS scope, n.wary_aliases AS aliases, '
        'n.wary_concept_correspondence AS correspondence, '
        'collect(DISTINCT r.wary_source_ref) AS source_refs, '
        'collect(DISTINCT CASE WHEN r.wary_source_ref = $ref THEN r.wary_evidence ELSE null END) AS evidence'),
        group=group, ref=ref, names=names, owner_names=owner_names, assistant_names=assistant_names, text=text, words=words)
    pool = [dict(uuid=r['uuid'], name=r['name'], planned=False) for r in rows if 'Person' in r['labels']
            and person_names.shareable(r['name'])]
    retrieved_people = set()
    # Existing person matcher is candidate retrieval only: all competing first-name matches remain choices.
    for first in {p['name'].split()[0] for p in pool if p['name'].split()[0].casefold() in words}:
        found = records.person_match(first, pool)
        if found:
            matched = [found[1]['name']] if found[0] == 'merge' else found[1]
            retrieved_people.update(matched)
    candidates = []
    for row in rows:
        c = dict(row)
        if 'Person' in c['labels'] and not person_names.shareable(c['name']):
            continue
        aliases = c.get('aliases') or []
        mentioned = any(v in names or (text and re.search(r'(?<!\w)' + re.escape(v) + r'(?!\w)', text,
                                                         re.IGNORECASE)) for v in [c['name'], *aliases] if v)
        is_owner = 'Person' in c['labels'] and c.get('scope') == 'shared' and owner.is_owner_name(c['name'])
        is_assistant = 'Assistant' in c['labels'] and c.get('scope') == 'shared' and c['name'].casefold() in assistant_set
        if ref not in c['source_refs'] and not mentioned and c['name'] not in retrieved_people and not is_owner and not is_assistant:
            continue
        retired = sorted(_retired_reviewed_keys(
            c['uuid'], c.pop('correspondence', None), group,
            context=f'Candidate {c["uuid"]} has invalid correspondence history',
        ))
        if retired:
            c['reviewed_keys'] = retired
        evidence = []
        for evidence_json in c.pop('evidence', []):
            try:
                spans = json.loads(evidence_json)
            except (TypeError, ValueError):
                raise BindingRefused(f'Candidate {c["uuid"]} has unreadable source provenance') from None
            if not isinstance(spans, list):
                raise BindingRefused(f'Candidate {c["uuid"]} has non-list source provenance')
            for span in spans:
                if span not in evidence:
                    evidence.append(span)
        c['evidence'] = evidence
        c['native_ids'] = sorted({e['native_id'] for e in evidence if e.get('native_id')})
        candidates.append(c)
    return _candidate_rows(candidates)


async def check_targets(driver, group: str, manifest: dict, references: list[dict]) -> None:
    """Refuse candidate identity drift before a writer creates anything; callers retain the inventory on refusal."""
    if manifest.get('group') != group:
        raise BindingRefused('Entity inventory belongs to another destination group')
    from wary.graph import records
    candidates = {c['uuid']: c for c in manifest['candidates']}
    live_candidates, retired_candidates = _candidate_key_sets(manifest['candidates'])
    selected = {r['candidate_uuid'] for r in references if r['resolution'] == 'reuse'}
    if selected - set(candidates):
        raise BindingRefused('Entity binding names an unknown target at write preflight')
    distinct = {}
    distinct_scopes = {}
    unresolved = {}
    unresolved_scopes = {}
    for r in references:
        res = r['resolution']
        if res == 'distinct':
            uid, scope, _ = _resolve_non_reuse(
                group, manifest['source_ref'], r['label'], r['mention'], 'distinct',
                live_candidates, retired_candidates,
            )
            distinct.setdefault(uid, []).append(r)
            distinct_scopes[uid] = scope
        elif res == 'unresolved':
            uid, scope, _ = _resolve_non_reuse(
                group, manifest['source_ref'], r['label'], r['mention'], 'unresolved',
                live_candidates, retired_candidates,
            )
            unresolved.setdefault(uid, []).append(r)
            unresolved_scopes[uid] = scope
    if not selected and not distinct and not unresolved:
        return
    expected = {c['uuid']: c for c in manifest['candidates'] if c['uuid'] in selected}
    unstored_selected = {uid for uid, c in expected.items() if not c['stored']}
    uuids = sorted(selected | set(distinct))
    if distinct or unresolved or unstored_selected:
        corr_labels = sorted(
            {r['label'] for refs in distinct.values() for r in refs}
            | {r['label'] for refs in unresolved.values() for r in refs}
            | {lbl for uid in unstored_selected for lbl in set(expected[uid]['labels']) - {'Entity'}}
        )
        corr_scopes = sorted(
            set(distinct_scopes.values())
            | set(unresolved_scopes.values())
            | {expected[uid]['scope'] for uid in unstored_selected}
            | {'shared'}
        )
        rows, _, _ = await driver.execute_query(
            owner.schema_text(
                'MATCH (n:Entity {group_id: $group}) WHERE n.uuid IN $uuids '
                'OR (n.wary_concept_correspondence IS NOT NULL AND n.wary_scope IN $scopes '
                'AND any(l IN labels(n) WHERE l IN $labels)) '
                'RETURN n.uuid AS uuid, n.name AS name, labels(n) AS labels, n.wary_scope AS scope, '
                'n.wary_entity_bindings AS bindings, n.wary_concept_correspondence AS correspondence'
            ),
            group=group, uuids=uuids, scopes=corr_scopes, labels=corr_labels,
        )
    else:
        rows, _, _ = await driver.execute_query(
            owner.schema_text(
                'MATCH (n:Entity {group_id: $group}) WHERE n.uuid IN $uuids '
                'RETURN n.uuid AS uuid, n.name AS name, labels(n) AS labels, n.wary_scope AS scope, '
                'n.wary_entity_bindings AS bindings, n.wary_concept_correspondence AS correspondence'
            ),
            group=group, uuids=uuids,
        )
    rows = list(rows)
    seen = set()
    folded_keys = set()
    for row in rows:
        uid = row['uuid']
        if uid in seen:
            raise BindingRefused('Entity binding target is ambiguous at write preflight')
        seen.add(uid)
        folded_keys.update(_retired_reviewed_keys(
            uid, row.get('correspondence'), group,
            context='Stored correspondence history requires repair before writing',
        ))
    if any(uid in folded_keys for uid in distinct):
        raise BindingRefused('Distinct entity key belongs to a reviewed folded identity; reprepare identity context before writing')
    if any(uid in folded_keys for uid in unresolved):
        raise BindingRefused('Unresolved entity key belongs to a reviewed folded identity; reprepare identity context before writing')
    if any(uid in folded_keys for uid in unstored_selected):
        raise BindingRefused('Entity binding target belongs to a reviewed folded identity; reprepare identity context before writing')
    for row in rows:
        uid = row['uuid']
        if uid in distinct:
            try:
                receipts = json.loads(row.get('bindings') or '[]')
            except (TypeError, ValueError):
                raise BindingRefused('Occupied distinct identity has unreadable binding provenance') from None
            if not isinstance(receipts, list) or any(not any(isinstance(old, dict) and
                    all(old.get(k) == v for k, v in ref.items()) for old in receipts)
                    for ref in distinct[uid]):
                raise BindingRefused('Distinct entity key became occupied; reprepare identity context before writing')
            continue  # Exact original decision receipts permit unchanged replay; no name-based reuse occurred.
        if uid not in selected:
            continue  # Correspondence-only row inspected above; not a selected reuse target.
        c = expected.get(uid)
        valid_names = {c['name']} if c is not None else set()
        if c is not None and 'Artifact' in row['labels'] and c['scope'] != 'shared':
            valid_names.add(records.scoped_artifact_name(c['scope'], c['name']))
        if (c is None or row['scope'] != c['scope'] or row['name'] not in valid_names
                or set(row['labels']) - {'Entity'} != set(c['labels']) - {'Entity'}):
            raise BindingRefused(f'Entity binding target changed since preparation: {uid}')
    if any(c['stored'] and uid not in seen for uid, c in expected.items()):
        raise BindingRefused('Entity binding target is missing at write preflight')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('prepare')
    for flag in ('ref', 'messages', 'group', 'output'):
        p.add_argument('--' + flag, required=True)
    p.add_argument('--name', action='append', default=[], help='Exact named shared candidate; repeat as needed')
    args = parser.parse_args()
    import asyncio
    # Set embedding dimensions for the selected profile before Graphiti is imported.
    from wary.extract import runtime_profile
    runtime_profile.configure()
    from wary.graph import projector as loader
    from wary.graph import records
    messages = json.loads(Path(args.messages).read_text(encoding='utf-8'))
    records.dev_group(args.group)

    async def prepare():
        service = await loader.graphiti(read_only=True, require_reranker=False)
        try:
            candidates = await collect_candidates(service.client.driver, args.group, args.ref, args.name, messages)
            return make_manifest(args.ref, messages, candidates, group=args.group)
        finally:
            await service.client.close()
    manifest = asyncio.run(prepare())
    path = Path(args.output)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(dict(status='entity inventory prepared', path=str(path), manifest_digest=manifest['manifest_digest'],
                          candidates=len(manifest['candidates']))))


if __name__ == '__main__':
    main()
