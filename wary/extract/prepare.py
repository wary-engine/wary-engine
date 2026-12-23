"""Pre-model stages every extraction layer shares (2026-11-03; moved out of wary/extract/principles_extract.py,
a production path): the admission and Scrub gate, and the per-layer prepare that builds a request from one source.

The parsed messages are `item['dialogue'](item['raw'])` numbered: the same deterministic parse the episodes are built from
(tool traffic dropped, Codex wrapper stripped, no model). Prepare writes them once per source to a stage-neutral path,
`<run>/messages/<source>.json`, beside the layer folders (the run is the layer folder's parent's parent), because a layer's
own folder is rebuilt whenever its request is unsent and no later stage should read its input from there.

A stage reports why it refused a source as a status line, not as words a caller must find in an error message:
`fail(kind, message)` prints {"status": "stage_failure", "failure": kind, ...} and exits non-zero; wary ingest reads it.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys


if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner


ENTITY_READING = ('Name the subject as the thing the claim is about, not a new identity for its property or aspect. '
                  'Reuse an already named referent only when supported. Distinct claims about one thing stay distinct; '
                  'a shared quotation alone does not establish that two claims mean the same thing.')
WINDOW = 300_000


def windows(messages: list[dict], limit: int = WINDOW) -> list[list[dict]]:
    """Consecutive message runs of about `limit` characters; a single longer message is its own window."""
    out, current, size = [], [], 0
    for m in messages:
        if current and size + len(m['text']) > limit:
            out.append(current)
            current, size = [], 0
        current.append(m)
        size += len(m['text'])
    return out + ([current] if current else [])


def core_windows(messages: list[dict], limit: int) -> list[list[dict]]:
    """Whole native-message partitions; this character bound is not a token-fit claim."""
    if limit < 1:
        raise ValueError('Core window character bound must be positive')
    # The character target partitions work, not provider capacity. Keep a long
    # native turn intact; the actual transport token preflight decides whether
    # its complete request fits. Never truncate or infer token fit from chars.
    return windows(messages, limit)


def window_inventory(output: Path) -> dict | None:
    path = output / 'window-inventory.json'
    if not path.exists():
        return None
    document = json.loads(path.read_text(encoding='utf-8'))
    messages = json.loads((output / 'messages.json').read_text(encoding='utf-8'))
    meta = json.loads((output / 'meta.json').read_text(encoding='utf-8'))
    if (document['messages_sha256'] != dialogue_sha256(messages)
            or document['source_pin'] != meta.get('source_pin')
            or document['source_pin']['coverage'] != [m['n'] for m in messages]
            or document['source_pin']['coverage_sha256'] != dialogue_sha256(messages)):
        raise ValueError('Core window source differs from its pinned inventory')
    selected = []
    by_number = {message['n']: message for message in messages}
    for row in document['windows']:
        child = output / row['directory']
        if not child.resolve().is_relative_to(output.resolve()):
            raise ValueError('Core window directory escapes its source run')
        request = (child / 'request.json').read_bytes()
        part = json.loads((child / 'messages.json').read_text(encoding='utf-8'))
        child_meta = json.loads((child / 'meta.json').read_text(encoding='utf-8'))
        if (hashlib.sha256(request).hexdigest() != row['request_sha256']
                or dialogue_sha256(part) != row['messages_sha256']
                or [m['n'] for m in part] != row['selected_numbers']
                or part != [by_number[number] for number in row['selected_numbers']]
                or child_meta['source_pin']['coverage'] != row['selected_numbers']
                or child_meta['source_pin']['coverage_sha256'] != row['messages_sha256']
                or any(child_meta['source_pin'][key] != document['source_pin'][key]
                       for key in ('ref', 'source_sha256', 'dialogue_sha256', 'native_session_id'))):
            raise ValueError('Core window request or source differs from its pinned inventory')
        selected.extend(row['selected_numbers'])
    if selected != [m['n'] for m in messages]:
        raise ValueError('Core window inventory does not cover every selected native message exactly once')
    return document


def window_sent(output: Path) -> bool:
    document = window_inventory(output)
    return bool(document and any((output / row['directory'] / marker).exists()
                                 for row in document['windows'] for marker in ('sent.json', 'response.json')))


def validate_window_completion(output: Path) -> dict | None:
    """Acceptance must still have every exact child behind a local aggregate."""
    inventory = window_inventory(output)
    if inventory is None:
        return None
    receipt = json.loads((output / 'response.json').read_text(encoding='utf-8'))
    run = json.loads((output / 'run.json').read_text(encoding='utf-8'))
    if (receipt.get('contract') != 'wary-core-window-aggregate-1'
            or receipt.get('status') != 'completed' or run.get('status') != 'FINISHED'
            or receipt.get('source_pin') != inventory['source_pin']
            or receipt.get('windows') != [row['directory'] for row in inventory['windows']]
            or receipt.get('records_sha256') != hashlib.sha256((output / 'records.json').read_bytes()).hexdigest()):
        raise ValueError('Core aggregate differs from its completion receipt')
    expected = []
    for row in inventory['windows']:
        child = output / row['directory']
        run = json.loads((child / 'run.json').read_text(encoding='utf-8'))
        if run.get('status') != 'FINISHED':
            raise ValueError('Core aggregate includes an incomplete child')
        validate_window_child(child, write_report=False)
        expected.append(dict(directory=row['directory'], **{
            name: hashlib.sha256((child / name).read_bytes()).hexdigest()
            for name in ('response.json', 'records.json', 'run.json')}))
    if receipt.get('child_outputs') != expected:
        raise ValueError('Core aggregate child output changed after completion')
    return receipt


_UNKNOWN_MESSAGE_PREFIXES = (
    'evidence: unknown message ',
    'ended_evidence: unknown message ',
    'adoption: unknown message ',
)


def _window_scope_problems(parsed: dict, messages: list[dict], checked: dict) -> list[dict]:
    """Identify child problems that could be masked or altered by whole-source merge/rekeying.

    Any evidence/adoption citation outside this child's native messages (including any
    `later_clarification` entry carrying a `message` field), duplicate keys within the
    child, or dangling `changes` references must fail closed at the child boundary.
    Ordinary in-window per-record contract issues (where every cited message belongs to this
    child) cannot become valid after whole-source merge and are left for `records.accept()`
    to reject individually into `accepted.json['rejected']` and `review_queue`, matching
    single-window ingestion.
    """
    allowed = {m['n'] for m in messages}
    blocking: list[dict] = []
    for rec in parsed.get('records') or []:
        if not isinstance(rec, dict):
            blocking.append(dict(key='<non-object>', problems=['record is not an object']))
            continue
        found: list[str] = []
        for label, items in (
            ('evidence', rec.get('evidence') or []),
            ('ended_evidence', rec.get('ended_evidence') or []),
        ):
            for entry in items:
                if isinstance(entry, dict) and 'message' in entry:
                    msg_n = entry['message']
                    if type(msg_n) is not int or msg_n not in allowed:
                        found.append(f'{label}: unknown message {msg_n}')
        for adoption in rec.get('adoption') or []:
            if not isinstance(adoption, dict):
                continue
            for entry in adoption.get('evidence') or []:
                if isinstance(entry, dict) and 'message' in entry:
                    msg_n = entry['message']
                    if type(msg_n) is not int or msg_n not in allowed:
                        found.append(f'adoption: unknown message {msg_n}')
        if found:
            blocking.append(dict(key=rec.get('key', ''), problems=found))
    for item in checked.get('problems') or []:
        structural = [
            msg for msg in (item.get('problems') or [])
            if msg == 'duplicate key'
            or msg.startswith(_UNKNOWN_MESSAGE_PREFIXES)
            or (msg.startswith('changes ') and 'not an earlier record' in msg)
        ]
        if structural:
            blocking.append(dict(key=item.get('key', ''), problems=structural))
    return blocking


def validate_window_child(output: Path, *, write_report: bool = True) -> dict:
    """A record invalid in its read window cannot borrow another window's source."""
    from wary.graph import records
    messages = json.loads((output / 'messages.json').read_text(encoding='utf-8'))
    parsed = json.loads((output / 'records.json').read_text(encoding='utf-8'))
    checked = records.validate(parsed, messages)
    checked['problems'] += records.verbatim(parsed, messages)
    blocking = _window_scope_problems(parsed, messages, checked)
    if write_report and (checked['problems'] or blocking):
        report = dict(checked)
        if blocking and not report['problems']:
            report['problems'] = blocking
        temp = output / 'aggregation-validation.json.tmp'
        temp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        temp.replace(output / 'aggregation-validation.json')
    if blocking:
        raise ValueError('Core window records fail validation against their own native messages; source remains incomplete')
    return checked


def native_messages(messages):
    """Normalize only temporal serialization; source identity, role and text remain untouched."""
    return [dict(m, at=m['at'].isoformat() if hasattr(m.get('at'), 'isoformat') else m.get('at')) for m in messages]


def dialogue_sha256(messages, *, legacy=False):
    """Identity of the selected dialogue, independent of its enclosing file and of derived offsets."""
    dialogue = [dict(id=m['id'], role=m['role'], speaker=m.get('speaker'), at=m.get('at'),
                     parent=m.get('parent_message_id', m.get('parent')), time_basis=m.get('time_basis'),
                     attachment_refs=m.get('attachment_refs'), text=m['text'],
                     **({'evidence_regions': m['evidence_regions']} if not legacy and 'evidence_regions' in m else {}))
                for m in native_messages(messages)]
    return hashlib.sha256(json.dumps(dialogue, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
                          .encode('utf-8')).hexdigest()


def block_fingerprint(block: dict) -> str:
    """Opaque deterministic fingerprint of one native block (zero raw text stored)."""
    at = block['at'].isoformat() if hasattr(block.get('at'), 'isoformat') else str(block.get('at') or '')
    text_hash = hashlib.sha256((block.get('text') or '').encode('utf-8')).hexdigest()
    payload = json.dumps(
        dict(
            id=block.get('id'),
            at=at,
            role=block.get('role'),
            parent=block.get('parent_message_id', block.get('parent')),
            attachment_refs=block.get('attachment_refs'),
            text_sha256=text_hash,
        ),
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
    )
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def source_pin(item, messages, selected, *, full_raw_messages=None, scrub_state=None):
    raw_full = full_raw_messages if full_raw_messages is not None else messages
    pin = dict(
        ref=item['ref'],
        source_sha256=item['source_sha256'],
        native_session_id=(item.get('source_admission') or {}).get('native_session_id')
        or item.get('native_conversation_id') or item['ref'],
        dialogue_sha256=dialogue_sha256(raw_full),
        coverage=[m['n'] for m in selected],
        coverage_sha256=dialogue_sha256(selected),
    )
    if scrub_state:
        pin['scrubbed'] = True
        pin['scrub_dialogue_sha256'] = dialogue_sha256(messages)
        pin['scrub_rules'] = list(scrub_state.get('rules_matched') or [])
        pin['scrub_replacements'] = int(scrub_state.get('total_replacements') or 0)
        pin['block_fingerprints'] = [block_fingerprint(b) for b in raw_full]
    return pin


def prepared_pin(path, ref, messages):
    """Standing/open read the same immutable stage receipt as governing and principles."""
    path = Path(path)
    pin = json.loads(path.with_suffix('.source-pin.json').read_text(encoding='utf-8'))
    if pin['ref'] != ref or dialogue_sha256(messages) != pin['coverage_sha256']:
        raise ValueError('prepared dialogue differs from its source receipt; start a new run directory')
    return pin


def entity_context(ref, full_messages):
    """Load once per source/stage. An absent env preserves the legacy direct invocation."""
    path = owner.env('ENTITY_CONTEXT')
    if not path:
        return None
    from wary.extract import entity_binding
    manifest = json.loads(Path(path).read_text(encoding='utf-8'))
    messages = native_messages(full_messages)
    entity_binding.validate_manifest(manifest, ref, messages)
    return dict(manifest=manifest, messages=messages)


def entity_request(ref, messages, instruction, text, schema, context):
    """An exact request extension, with explicit native-content checks for window subsets."""
    from wary.extract.evidence_spans import record_schema, SELECTOR_INSTRUCTION
    schema = record_schema(schema)
    instruction += ('\n\nEvidence fields take span IDs, including evidence for adoption. '
                    'When a rule asks you to quote or cite evidence, select its span. '
                    + SELECTOR_INSTRUCTION)
    if context is None:
        return instruction, text, schema
    from wary.extract import entity_binding
    full = {m['id']: m for m in entity_binding.pinned_messages(context['manifest'], context['messages'])}
    for m in native_messages(messages):
        original = full.get(m.get('id'))
        if original is None or any(m.get(k) != original.get(k) for k in ('n', 'role', 'text', 'at')):
            raise entity_binding.BindingRefused('Entity request window differs from its pinned native source')
    entity_binding.validate_manifest(context['manifest'], ref, context['messages'])
    shape = json.loads(json.dumps(schema))
    fragment = entity_binding.schema()
    item = shape['properties']['records']['items']
    item['properties'].update(fragment['properties'])
    item['required'] += [k for k in fragment['required'] if k not in item['required']]
    allowed = item['properties'].get('subject_type', {}).get('enum')
    inventory = entity_binding.context_text(context['manifest'], allowed_labels=allowed)
    from wary.intake import scrub as _scrub
    active_screen = _scrub.ScreenList.load()
    if active_screen.rule_count > 0:
        _scrub.assert_object_screen_clean(context['manifest'], active_screen, label='entity inventory manifest')
        _scrub.assert_screen_clean(inventory, active_screen, label='entity inventory')
    return instruction + '\n\n' + ENTITY_READING + '\n' + entity_binding.instruction(), text + '\n\n' + inventory, shape


def pin_entity_context(output, context):
    if context is not None:
        from wary.intake import scrub as _scrub
        active_screen = _scrub.ScreenList.load()
        manifest_text = json.dumps(context['manifest'], ensure_ascii=False, indent=2)
        if active_screen.rule_count > 0:
            _scrub.assert_object_screen_clean(context['manifest'], active_screen, label='entity-context.json')
            _scrub.assert_screen_clean(manifest_text, active_screen, label='entity-context.json')
        (output / 'entity-context.json').write_text(manifest_text, encoding='utf-8')
        (output / 'entity-source-messages.json').write_text(json.dumps(context['messages'], ensure_ascii=False, indent=2), encoding='utf-8')


def decorate_entity_output(parsed, context):
    """Code supplies native evidence and manifest receipts, never the model."""
    if context is None:
        return parsed
    from wary.extract import entity_binding
    manifest = context['manifest']
    return dict(parsed, records=[entity_binding.decorate_record(r, manifest, context['messages']) for r in parsed['records']],
                entity_bindings=manifest, entity_manifests={manifest['manifest_digest']: manifest})


def saved_entity_output(parsed, output):
    """Acceptance is pinned to the sent request, independent of the caller's later env."""
    from wary.extract.evidence_spans import record_output
    source = output / 'messages.json'
    parsed = record_output(parsed, json.loads(source.read_text(encoding='utf-8')) if source.is_file() else [])
    if not (output / 'entity-context.json').exists():
        return parsed
    context = dict(manifest=json.loads((output / 'entity-context.json').read_text(encoding='utf-8')),
                   messages=json.loads((output / 'entity-source-messages.json').read_text(encoding='utf-8')))
    return decorate_entity_output(parsed, context)


def merge_entity_receipts(*artifacts):
    """Carry every stage's exact inventory across a combined artifact; never silently replace a digest."""
    manifests = {}
    for artifact in artifacts:
        sources = dict(artifact.get('entity_manifests') or {})
        if artifact.get('entity_bindings'):
            single = artifact['entity_bindings']
            if single['manifest_digest'] in sources and sources[single['manifest_digest']] != single:
                raise ValueError('Single and stage entity manifests disagree for one digest')
            sources[single['manifest_digest']] = single
        for digest, manifest in sources.items():
            if digest in manifests and manifests[digest] != manifest:
                raise ValueError('Conflicting entity manifests carry one digest')
            manifests[digest] = manifest
    return dict(entity_manifests=manifests) if manifests else {}


def check_entity_artifact(artifact, context):
    """A completed stage is reusable only under the exact context that produced it."""
    expected = context['manifest'] if context is not None else None
    if artifact.get('entity_bindings') != expected:
        raise ValueError('Saved extraction entity context differs from the requested stage snapshot; use a new stage/run')

FAILURE_STATUS = 'stage_failure'
KINDS = ('transport', 'stalled', 'refused', 'scrub_flagged', 'not_admitted', 'budget', 'other')  # a stage's failure classes


class NotAdmitted(Exception):
    """The source is held out, awaiting review, or failed to enumerate: never sent for model input."""


class ScrubFlagged(Exception):
    """The source trips the Scrub screen: only its Scrub note may be stored, never sent for extraction."""


def fail(kind: str, message: str):
    """End a stage run with its failure class as a status line the batch runner reads."""
    assert kind in KINDS, kind
    print(json.dumps(dict(status=FAILURE_STATUS, failure=kind, message=str(message)[:400]), ensure_ascii=False), flush=True)
    raise SystemExit(str(message))


def gate(loader, item: dict, *, screen_list=None) -> None:
    """Raise unless this source may be sent to a model: admitted, not held out, and not Scrub-flagged."""
    if loader.source_review_pending(item) or item.get('held_out') or 'source_error' in item:
        raise NotAdmitted(f"{item['ref']} is not admitted for model input")
    active_screen = screen_list if screen_list is not None else loader.scrub.ScreenList.load()
    if screen_list is None:
        active_screen.require_active_rules()
    matches = loader.scrub.screen_source(
        item, active_screen, cleaned=item['cleaner'](item['raw']))
    if matches.flagged:
        raise ScrubFlagged(f"{item['ref']} is Scrub-flagged: only its Scrub note may be stored, never sent for extraction")


def parse(item: dict) -> list[dict]:
    """The source's numbered messages, as every extraction layer and every later stage sees them. pos is the message's
    offset in the whole rendered dialogue (projector.episode_parts), so a stage handed only some messages (a grown source's new
    ones, wary/extract/increment.py) still names their episodes as the main load does (side_episode.episodes_of)."""
    out, pos = [], 0
    for n, b in enumerate(item['dialogue'](item['raw']), 1):
        out.append(dict(n=n, id=b['id'], role=b['role'], speaker=b['speaker'], parent=b.get('parent_message_id'),
                        at=b['at'], time_basis=b.get('time_basis'), attachment_refs=b.get('attachment_refs'),
                        text=b['text'], pos=pos,
                        **({'evidence_regions': b['evidence_regions']} if 'evidence_regions' in b else {})))
        pos += len(f"{b['speaker']}: {b['text']}") + 2
    return out


def prepare_source(loader, item: dict, *, screen_list=None, allow_scrubbed: bool = True) -> dict:
    """Screen `item` and return raw/masked dialogue ready for extraction.

    Raises `NotAdmitted` if the source is held out / unreviewed, or `ScrubFlagged` when
    flagged and `allow_scrubbed=False`. When flagged and `allow_scrubbed=True`, Stage-2
    deterministic redaction masks all ScreenList matches in dialogue, title, and context,
    preserving raw messages only in memory for Stage-4 verbatim vs impacted accounting.
    """
    if loader.source_review_pending(item) or item.get('held_out') or 'source_error' in item:
        raise NotAdmitted(f"{item['ref']} is not admitted for model input")
    active_screen = screen_list if screen_list is not None else loader.scrub.ScreenList.load()
    if screen_list is None:
        active_screen.require_active_rules()
    matches = loader.scrub.screen_source(item, active_screen, cleaned=item['cleaner'](item['raw']))
    raw_messages = parse(item)
    if not matches.flagged:
        return dict(
            scrubbed=False,
            matches=matches,
            screen_list=active_screen,
            raw_messages=raw_messages,
            messages=raw_messages,
            mask_report=None,
            safe_title=item.get('title'),
            safe_context=item.get('context', ''),
        )
    if not allow_scrubbed:
        raise ScrubFlagged(f"{item['ref']} is Scrub-flagged: only its Scrub note may be stored, never sent for extraction")
    masked = loader.scrub.redact_messages(
        raw_messages, active_screen,
        title=item.get('title'),
        context=item.get('context', ''),
    )
    masked_messages = []
    pos = 0
    for msg in masked['messages']:
        updated = dict(msg, pos=pos)
        pos += len(f"{updated['speaker']}: {updated['text']}") + 2
        masked_messages.append(updated)
    report = {k: v for k, v in masked.items() if k not in ('messages',)}
    return dict(
        scrubbed=True,
        matches=matches,
        screen_list=active_screen,
        raw_messages=raw_messages,
        messages=masked_messages,
        mask_report=report,
        safe_title=masked['title'],
        safe_context=masked['context'],
    )


def messages_path(output: Path) -> Path:
    """`<run>/messages/<source>.json` for a layer folder `<run>/<layer>/<source>`."""
    return output.resolve().parents[1] / 'messages' / f'{output.name}.json'


def new_messages_path(output: Path) -> Path:
    """`<run>/messages/<source>.new.json`: a grown source's new messages only, for the modules (wary/extract/increment.py)."""
    return output.resolve().parents[1] / 'messages' / f'{output.name}.new.json'


def incremental(plan: dict, messages: list[dict], *, screen_list=None) -> tuple[list[dict], list[dict], str]:
    """A grown source (wary/extract/increment.py, design 2026-11-03): (what the layer sees, earlier context then the new messages;
    the new messages alone; the note that goes before the source). Message numbers stay the source's own."""
    from wary.intake import scrub
    by_n = {m['n']: m for m in messages}
    first, last = plan['new'][0], plan['covered'][-1]
    shown = (f"messages [{plan['context'][0]}] to [{last}] are shown as earlier context only" if plan['context']
             else 'no earlier message is shown')
    record_lines = []
    for r in plan['records']:
        stmt = r['statement']
        if screen_list is not None and screen_list.rule_count > 0:
            stmt = scrub.redact_context_text(stmt, screen_list)
        record_lines.append(f"- {r['kind']} ({r['stance']}): {stmt}")
    note = (f"INCREMENTAL\nThis conversation was processed before, through message [{last}]; {shown}. Record only what "
            f"messages [{first}] onward say: every record cites at least one of them, and an earlier message may be cited "
            f"only beside one (a proposal {owner.owner_name()} adopts in a new message). Claims already recorded from this conversation are "
            f"listed below: do not record one again. A new message that changes, reverses, narrows or settles one is a new "
            f"record citing the new message.\n\nALREADY RECORDED\n"
            + ('\n'.join(record_lines) or '- none'))
    return [by_n[n] for n in plan['context'] + plan['new']], [by_n[n] for n in plan['new']], note


def write_messages(output: Path, messages: list[dict], path: Path | None = None) -> Path:
    """The parsed messages, unchanged, at the stage-neutral path (temp then replace; the file is shared by both layers)."""
    path = path or messages_path(output)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps([dict(m, at=m['at'].isoformat()) for m in messages], ensure_ascii=False, indent=2),
                    encoding='utf-8')
    temp.replace(path)
    return path


def layer(ref: str, output: Path, layer_name: str, spec: dict, schema, model: str, ce, sb, extractor: Path,
          *, allow_scrubbed: bool = True) -> None:
    """Build one layer's request for the source with exactly this ref into the new folder `output`: gate, request,
    messages.json, meta.json, and the stage-neutral messages file. ce is contract_extract, sb is api_billing (callers hold
    their paths); spec and schema are the caller's layer table entry and schema function."""
    import os
    if not owner.env('LOCAL_SOURCES'):
        os.environ['WARY_LOCAL_SOURCES'] = 'personal'  # a runner names its selection
    from wary.extract import runtime_profile
    runtime_profile.configure()
    from wary.graph import projector as loader
    item = loader.source(ref)  # exact ref (opens only that source); a bad file comes back as its source_error item
    if item is None:
        raise NotAdmitted(f'{ref} is not in the source selection (a full ref is required, not a prefix)')
    prepared = prepare_source(loader, item, allow_scrubbed=allow_scrubbed)
    active_screen = prepared['screen_list']
    full_raw_messages = prepared['raw_messages']
    messages = full_messages = prepared['messages']
    scrub_state = prepared['mask_report']
    # A grown source (wary/extract/increment.py wrote this run's plan): the layer sees its new messages, not the whole source.
    from wary.extract import increment
    plan, note, fresh = increment.read(output.resolve().parents[1], item['ref']), '', None
    if plan:
        if plan['source_hash'] != loader.digest(item['raw'] + '\n' + item['context']):
            fail('refused', f"{item['ref']} changed since this run reconciled it; start a new run directory")
        messages, fresh, note = incremental(plan, messages, screen_list=active_screen)
        note += '\n\n'
    context = entity_context(item['ref'], messages)
    instruction, source_text, response_schema = entity_request(
        item['ref'], messages, spec['instruction'], '\n\n' + note + ce.render(messages, [], numbered=True),
        schema(spec['kinds']), context)
    if active_screen.rule_count > 0:
        if context is not None:
            source_text = loader.scrub.redact_context_text(source_text, active_screen)
        loader.scrub.assert_screen_clean(source_text, active_screen, label=f'stage-3 {layer_name} request')
    body = dict(model=model, max_output_tokens=16000,
                store=False, text={'format': {'type': 'json_schema', 'name': 'records', 'schema': response_schema,
                                              'strict': True}})
    if effort := owner.extraction_effort(model):
        body['reasoning'] = {'effort': effort}
    # The instruction is the cached prefix (identical for every session of the layer); the source is billed plain.
    sb.with_cache(body, instruction, source_text)
    output.mkdir(parents=True, exist_ok=False)
    pin_entity_context(output, context)
    ce.save(output / 'request.json', body)
    ce.save(output / 'messages.json', [dict(m, at=m['at'].isoformat()) for m in messages])
    shared = write_messages(output, messages)
    pin = source_pin(item, full_messages, messages, full_raw_messages=full_raw_messages, scrub_state=scrub_state)
    if plan:
        pin['new_messages'] = plan['new']
    ce.save(shared.with_suffix('.source-pin.json'), pin)
    if fresh is not None:
        fresh_shared = write_messages(output, fresh, new_messages_path(output))
        fresh_pin = source_pin(item, full_messages, fresh, full_raw_messages=full_raw_messages, scrub_state=scrub_state)
        if plan:
            fresh_pin['new_messages'] = plan['new']
        ce.save(fresh_shared.with_suffix('.source-pin.json'), fresh_pin)
    ce.save(output / 'meta.json', dict(
        ref=item['ref'], source_sha256=item['source_sha256'], source_pin=pin, contract=ce.CONTRACT_VERSION,
        contract_doc_sha256=ce.sha(ce.CONTRACT_DOC.read_text(encoding='utf-8')), model=model, layer=layer_name,
        instruction_sha256=ce.sha(instruction), schema_sha256=ce.sha(json.dumps(response_schema, sort_keys=True)),
        extractor_sha256=ce.sha(extractor.read_text(encoding='utf-8')), declared_gaps=[], messages=len(messages),
        input_chars=sb.input_chars(body), estimated_input_tokens=round(sb.input_chars(body) / ce.CHARS_PER_TOKEN),
        cache_prefix_chars=len(instruction),
        scrubbed=bool(scrub_state),
        sees='every adapter message of the cut development session, whole, in order; index prepended' if not plan else
        'a grown source: its new messages whole, after earlier context and its current records (wary/extract/increment.py)',
        increment=dict(covered=len(plan['covered']), new=plan['new'], context=plan['context'], records=len(plan['records']),
                       source_hash=plan['source_hash']) if plan else None,
        target=f"{layer_name}: {', '.join(spec['kinds'])} only"))
    limit = owner.local_window_chars(36_000) if sb.local_enabled(model) else WINDOW
    parts = core_windows(messages, limit)
    if len(parts) > 1:
        inventory = dict(contract='wary-core-windows-1', source_pin=pin,
                         messages_sha256=dialogue_sha256(messages), character_limit=limit,
                         semantic_continuity='cross-window adoption and correction qualification remains required',
                         windows=[])
        meta = json.loads((output / 'meta.json').read_text(encoding='utf-8'))
        for number, part in enumerate(parts, 1):
            directory = f'windows/w{number:04d}'
            child = output / directory
            child.mkdir(parents=True)
            win_instruction, win_text, win_schema = entity_request(
                item['ref'], part, spec['instruction'], '\n\n' + note + ce.render(part, [], numbered=True),
                schema(spec['kinds']), context)
            if active_screen.rule_count > 0:
                if context is not None:
                    win_text = loader.scrub.redact_context_text(win_text, active_screen)
                loader.scrub.assert_screen_clean(win_text, active_screen, label=f'stage-3 {layer_name} window {number}')
            request = dict(body, text={'format': {'type': 'json_schema', 'name': 'records',
                                                'schema': win_schema, 'strict': True}})
            sb.with_cache(request, win_instruction, win_text)
            ce.save(child / 'request.json', request)
            ce.save(child / 'messages.json', native_messages(part))
            child_pin = source_pin(item, full_messages, part, full_raw_messages=full_raw_messages, scrub_state=scrub_state)
            ce.save(child / 'meta.json', dict(meta, source_pin=child_pin, messages=len(part),
                                            window=number, windows=len(parts), input_chars=sb.input_chars(request)))
            pin_entity_context(child, context)
            inventory['windows'].append(dict(directory=directory, selected_numbers=[m['n'] for m in part],
                request_sha256=hashlib.sha256((child / 'request.json').read_bytes()).hexdigest(),
                messages_sha256=dialogue_sha256(part)))
        ce.save(output / 'window-inventory.json', inventory)
    print(item['ref'], len(messages), 'messages', sb.input_chars(body), 'characters prepared')
