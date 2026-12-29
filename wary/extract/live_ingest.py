"""Live-capture lifecycle shell: prepare focused lens packets for fresh subagents, then verify and commit.

    wary ingest-live prepare --kind codex --path SESSION.jsonl --group wary-dev-demo [--approve] [--run DIR]
    wary ingest-live prepare --ref SOURCE_REF --group wary-dev-demo [--run DIR]
    wary ingest-live commit  --run DIR [--group wary-dev-demo] [--profile local|api] [--no-project]

Zero frontier API keys required: an active harness session (Claude Code, Codex, Antigravity) invokes
`prepare`, spawns parallel fresh read-only subagents (never inline self-extraction) over the prepared
numbered-span packets using the user's existing flat-rate seat, and hands their JSON outputs to `commit`.

`commit` runs 100% deterministically: verifies source_pin integrity, resolves every span ID via
`evidence_spans.py`, validates and accepts each lens through the exact shared V1 seams
(`records.validate`, `records.verbatim`, `records.accept`, `layer_standing.expand`, `combine_layers`,
`layer_open.merge`, `increment.restrict`, `review_queue`), and projects into Neo4j via `projector.py`
(using CPU Nomic embeddings under `--profile local` for zero-API / zero-GPU capture, or the configured
API embedder under `--profile api`).

Prompts are NEVER duplicated here: lenses load directly from `wary.extract.lenses` when present,
falling back to the shared production layer definitions in `principles_extract`, `layer_standing`,
and `layer_open`.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)

from wary.intake import owner

DEFAULT_LENSES = ('governing', 'principles', 'standing')
CORE_LENSES = ('governing', 'principles', 'standing', 'open')
SUPPORTED_LENSES = ('governing', 'principles', 'standing', 'open', 'deliverable', 'world', 'project', 'state', 'resonance')
_FENCE_RE = re.compile(r'^\s*```(?:json)?\s*\r?\n?(.*?)\r?\n?\s*```\s*$', re.DOTALL | re.IGNORECASE)


def _state_root() -> Path:
    return owner.ROOT


def _safe_name(ref: str) -> str:
    """Short, collision-free folder slug (<=49 chars) to stay well below Windows MAX_PATH."""
    slug = re.sub(r'[^A-Za-z0-9._-]', '_', ref)[:40].rstrip('._-')
    return f'{slug}-{hashlib.sha256(ref.encode("utf-8")).hexdigest()[:8]}'


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _pinned_project_order(live_runs: Path, group: str, pin: dict, projects: list[str]) -> list[str]:
    """Retain a completed packet's candidate order when replaying the identical episode delta."""
    source = _safe_name(pin['ref'])[:40]
    candidates = sorted(projects)
    for output in sorted(live_runs.glob(f'*-{source}/outputs/project.json')):
        try:
            manifest = json.loads((output.parents[1] / 'live-manifest.json').read_bytes())
        except (FileNotFoundError, ValueError):
            continue
        if manifest.get('group') != group or manifest.get('source_pin') != pin:
            continue
        prior = manifest.get('packets', {}).get('project', {}).get('known_projects', [])
        if sorted(prior) == candidates:
            return prior
    return projects


def _write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    tmp.replace(path)


def _file_sha(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _prepare_packet_windows(run_dir, manifest, messages, window_chars, *, note='', known_projects=None, screen_list=None):
    """Opt-in private native-message partitions; original lens instructions stay intact."""
    from wary.extract import prepare as prep
    parts = prep.core_windows(messages, window_chars)
    plan = dict(contract='wary-live-packet-windows-1', source_pin=manifest['source_pin'],
                messages_sha256=_file_sha(manifest['messages_path']),
                coverage=[message['n'] for message in messages], window_chars=window_chars, lenses={},
                semantic_continuity='Whole-message coverage only; cross-window interpretation needs qualification')
    for lens in manifest['lenses']:
        root = manifest['packets'][lens]
        row = dict(prompt_sha256=_file_sha(root['prompt_path']), schema_sha256=_file_sha(root['schema_path']),
                   windows=[])
        for number, part in enumerate(parts, 1):
            packet = _resolve_lens_packet(lens, part, note=note, known_projects=known_projects, screen_list=screen_list)
            if screen_list is not None and screen_list.rule_count > 0:
                from wary.intake import scrub as _scrub
                _scrub.assert_screen_clean(packet['source_text'], screen_list, label=f'stage-3 live {lens} window {number}')
            if packet['instruction_sha256'] != root['instruction_sha256'] or packet['schema_sha256'] != root['schema_sha256']:
                raise ValueError('Window construction changed its parent lens instructions or schema')
            folder = run_dir / 'packets' / lens / 'windows' / str(number)
            folder.mkdir(parents=True, exist_ok=True)
            prompt, schema, selected = folder / 'prompt.txt', folder / 'schema.json', folder / 'messages.json'
            prompt.write_text(packet['prompt_text'], encoding='utf-8')
            _write_json(schema, packet['schema'])
            _write_json(selected, prep.native_messages(part))
            row['windows'].append(dict(lens=lens, window=number,
                coverage=[message['n'] for message in part], dialogue_sha256=prep.dialogue_sha256(part),
                messages_path=str(selected), messages_sha256=_file_sha(selected),
                prompt_path=str(prompt), prompt_sha256=_file_sha(prompt),
                schema_path=str(schema), schema_file_sha256=_file_sha(schema),
                instruction_sha256=packet['instruction_sha256'], schema_sha256=packet['schema_sha256'],
                dialogue_chars=packet.get('dialogue_chars', 0), list_key=root.get('list_key', 'records'),
                **({'empty_owner_floor': True} if root.get('empty_owner_floor') else {}),
                output_path=str(folder / 'output.json')))
        plan['lenses'][lens] = row
    path = run_dir / 'packet-windows.json'
    _write_json(path, plan)
    manifest['packet_windows'] = dict(path=str(path), sha256=_file_sha(path))
    return plan


def packet_window_plan(manifest):
    """Verify the immutable source/packet inventory before generation or commit."""
    from wary.extract import prepare as prep
    binding = manifest['packet_windows']
    if _file_sha(binding['path']) != binding['sha256']:
        raise ValueError('Private packet window plan changed')
    plan = json.loads(Path(binding['path']).read_text(encoding='utf-8'))
    messages = json.loads(Path(manifest['messages_path']).read_text(encoding='utf-8'))
    if (plan['source_pin'] != manifest['source_pin']
            or plan['messages_sha256'] != _file_sha(manifest['messages_path'])
            or prep.prepared_pin(manifest['messages_path'], manifest['ref'], messages) != plan['source_pin']
            or plan['coverage'] != [message['n'] for message in messages]
            or set(plan['lenses']) != set(manifest['lenses'])):
        raise ValueError('Private packet window source or lens inventory changed')
    if len(set(plan['coverage'])) != len(plan['coverage']):
        raise ValueError('Private packet window coverage repeats a native message')
    source_by_number = {message['n']: message for message in messages}
    for lens, row in plan['lenses'].items():
        root = manifest['packets'][lens]
        if row['prompt_sha256'] != _file_sha(root['prompt_path']) or row['schema_sha256'] != _file_sha(root['schema_path']):
            raise ValueError('Private packet parent prompt or schema changed')
        covered = []
        for number, child in enumerate(row['windows'], 1):
            selected = json.loads(Path(child['messages_path']).read_text(encoding='utf-8'))
            if (child['window'] != number or child['lens'] != lens
                    or child['messages_sha256'] != _file_sha(child['messages_path'])
                    or child['prompt_sha256'] != _file_sha(child['prompt_path'])
                    or child['schema_file_sha256'] != _file_sha(child['schema_path'])
                    or child['instruction_sha256'] != root['instruction_sha256']
                    or child['schema_sha256'] != root['schema_sha256']
                    or child['coverage'] != [message['n'] for message in selected]
                    or child['dialogue_sha256'] != prep.dialogue_sha256(selected)
                    or child['dialogue_sha256'] != prep.dialogue_sha256(
                        [source_by_number[number] for number in child['coverage']])):
                raise ValueError('Private packet window bytes, instructions or coverage changed')
            covered.extend(child['coverage'])
        if covered != plan['coverage']:
            raise ValueError('Private packet windows do not cover selected native messages exactly once')
    return plan


def _checked_packet_output(path, schema_path, list_key):
    from jsonschema import Draft202012Validator
    parsed = _load_json_output(Path(path), list_key=list_key)
    schema = json.loads(Path(schema_path).read_text(encoding='utf-8'))
    if not Draft202012Validator(schema).is_valid(parsed):
        raise ValueError('Private window output does not match its original lens schema')
    return parsed


def _check_packet_wire_messages(packet, payload):
    """Bind supported unchanged Chat layouts to the actual pinned native prompt."""
    raw = Path(packet['prompt_path']).read_bytes().decode('utf-8')
    text = raw.replace('\r\n', '\n')
    supported = [[dict(role='user', content=raw)], [dict(role='user', content=text)]]
    marker = ('\n\nOUTPUT CONTRACT: Return ONLY a single valid JSON object matching schema.json '
              '(no prose before or after JSON). Write it to your assigned output path.\n\n')
    instruction, separator, source = text.partition(marker)
    if separator and _sha256_text(instruction) == packet['instruction_sha256']:
        supported.append([dict(role='system', content=instruction), dict(role='user', content=source)])
    size = packet.get('dialogue_chars', 0)
    if isinstance(size, int) and 0 < size < len(text):
        supported.append([dict(role='user', content=text[-size:]),
                          dict(role='user', content=text[:-size].rstrip())])
    if payload.get('messages') not in supported:
        raise ValueError('Private child request messages differ from its pinned prompt')


def _check_child_evidence(parsed, messages):
    """Validate every selector against this child, before whole-source aggregation."""
    from wary.extract.lenses import materialize_multi_span
    if isinstance(parsed, list):
        for item in parsed:
            _check_child_evidence(item, messages)
    elif isinstance(parsed, dict):
        for key, value in parsed.items():
            if key == 'span' or key.endswith('_span'):
                # Nullable/empty optional confirmation and ended spans are part
                # of the original schemas; their absence claims no coverage.
                if value is not None and value != '':
                    materialize_multi_span(value, messages)
            else:
                _check_child_evidence(value, messages)


def _refusal_statement(item) -> str:
    """Short human-readable summary for a quarantined window record in review_queue."""
    if not isinstance(item, dict):
        return ''
    for field in ('statement', 'summary', 'title', 'ref', 'project', 'engages'):
        value = item.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    relation = str(item.get('relation') or item.get('kind') or '').strip()
    target = str(item.get('item_name') or item.get('item') or item.get('target') or item.get('name') or '').strip()
    if relation or target:
        return f'{relation} {target}'.strip()
    return ''


def _partition_child_items(parsed: dict, messages: list[dict], *, list_key: str, window: int) -> tuple[list, list[dict], set[str]]:
    """Validate every selector against this child; quarantine only SpanRefused list items."""
    from wary.extract.evidence_spans import SpanRefused

    for key, value in parsed.items():
        if key != list_key:
            _check_child_evidence(value, messages)

    valid_items = []
    refused_items: list[dict] = []
    quarantined_keys: set[str] = set()
    for idx, item in enumerate(parsed[list_key], 1):
        try:
            _check_child_evidence(item, messages)
            valid_items.append(item)
        except SpanRefused as exc:
            item_key = item.get('key') if isinstance(item, dict) else None
            if isinstance(item_key, str) and item_key:
                quarantined_keys.add(item_key)
            refused_items.append({
                'key': item_key or f'K{idx}',
                'window': window,
                'statement': _refusal_statement(item),
                'kind': (item.get('kind') if isinstance(item, dict) else None) or '',
                'problems': [f'SpanRefused: {exc}'],
                'raw': item,
            })
    return valid_items, refused_items, quarantined_keys


def checked_window_output(manifest, child):
    """Require an exact source/request/cache or approved deterministic-gate receipt."""
    receipt_path = Path(child['output_path']).with_name('completion.json')
    receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
    expected = dict(source_pin=manifest['source_pin'], lens=child['lens'], window=child['window'],
                    coverage=child['coverage'], prompt_sha256=child['prompt_sha256'],
                    schema_sha256=child['schema_file_sha256'], output_sha256=_file_sha(child['output_path']))
    if receipt.get('status') != 'complete' or any(receipt.get(key) != value for key, value in expected.items()):
        raise ValueError('Private child completion differs from its immutable source/output pins')
    if receipt.get('mode') == 'model':
        wire_path, cache_path = Path(receipt['request_path']), Path(receipt['cache_path'])
        if receipt['request_sha256'] != _file_sha(wire_path) or receipt['cache_sha256'] != _file_sha(cache_path):
            raise ValueError('Private child request or cache changed')
        payload = json.loads(wire_path.read_text(encoding='utf-8'))
        _check_packet_wire_messages(child, payload)
        schema = json.loads(Path(child['schema_path']).read_text(encoding='utf-8'))
        identity = dict(source_pin=manifest['source_pin'], coverage=child['coverage'],
                        dialogue_sha256=child['dialogue_sha256'], payload=payload)
        cache_key = hashlib.sha256(json.dumps(identity, ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()
        valid_names = {f'{prefix}-window-{cache_key}.json' for prefix in _local_cache_prefixes()}
        if (cache_path.name not in valid_names
                or receipt['cache_sha256'] != expected['output_sha256']
                or payload.get('model') != receipt.get('model')
                or payload.get('response_format', {}).get('json_schema', {}).get('schema') != schema):
            raise ValueError('Private child cache is not bound to this exact source/request/schema')
    elif receipt.get('mode') == 'rule':
        messages = json.loads(Path(manifest['messages_path']).read_text(encoding='utf-8'))
        rule = receipt.get('rule')
        if rule == 'no-owner-evidence':
            if (not manifest['packets'][child['lens']].get('empty_owner_floor')
                    or any(message.get('role') == 'user' and message.get('text', '').strip() for message in messages)):
                raise ValueError('Private no-owner gate disagrees with the source')
        elif rule == f"{child['lens']}-prefilter" and child['lens'] in ('philosophy', 'resonance'):
            from wary.extract.lenses import registered_lens_specs
            spec = registered_lens_specs()[child['lens']]
            if spec.prefilter is None or spec.prefilter(messages):
                raise ValueError(f"Private {child['lens']} gate disagrees with the source")
        else:
            raise ValueError('Unknown private deterministic window gate')
        if any(_load_json_output(Path(child['output_path']), list_key=child['list_key']).values()):
            raise ValueError('A skipped private child contains model claims')
    else:
        raise ValueError('Private child completion mode is unknown')
    parsed = _checked_packet_output(child['output_path'], child['schema_path'], child['list_key'])
    selected = json.loads(Path(child['messages_path']).read_text(encoding='utf-8'))
    _, refused_items, _ = _partition_child_items(parsed, selected, list_key=child['list_key'], window=child['window'])
    proof = dict(window=child['window'], output_path=child['output_path'],
                 output_sha256=expected['output_sha256'], completion_sha256=_file_sha(receipt_path))
    if refused_items:
        proof['span_refused_count'] = len(refused_items)
    return proof


def _local_cache_prefixes() -> tuple[str, ...]:
    try:
        ext = owner.load_optional_extension('live_ingest_compat')
    except ImportError:
        ext = None
    extra = tuple(getattr(ext, 'CACHE_PREFIXES', ()) or ()) if ext is not None else ()
    return ('local', *extra)


def _checked_whole_cache(manifest, lens, cache, identity):
    root = manifest['packets'][lens]
    prompt, schema = Path(root['prompt_path']).read_bytes(), Path(root['schema_path']).read_bytes()
    kind, model = identity.get('kind'), identity.get('model')
    prefixes = _local_cache_prefixes()
    prompt_kinds = {f'{p}-prompt-schema': p for p in prefixes}
    msg_kinds = {f'{p}-messages-schema': p for p in prefixes}
    if kind == 'native-prompt-schema-sha-pair' and model == 'codex-chatgpt':
        expected = hashlib.sha256(prompt).hexdigest().upper() + hashlib.sha256(schema).hexdigest().upper()
    elif kind in prompt_kinds and isinstance(model, str) and model:
        prefix = prompt_kinds[kind]
        expected = f'{prefix}-' + hashlib.sha256(model.encode() + b'\0' + prompt + b'\0' + schema).hexdigest() + '.json'
    elif kind in msg_kinds and isinstance(model, str) and model:
        prefix = msg_kinds[kind]
        messages = identity.get('messages')
        text = prompt.decode('utf-8').replace('\r\n', '\n')
        if not isinstance(messages, list) or len(messages) != 2:
            raise ValueError('Whole-packet cache has no matching original message layout')
        first, second = messages
        if first.get('role') == 'system':
            remainder = text[len(first['content']):].split('\n\n', 2)
            valid = (second.get('role') == 'user' and text.startswith(first['content'])
                     and len(remainder) == 3 and remainder[0] == '' and remainder[2] == second['content']
                     and _sha256_text(first['content']) == root['instruction_sha256'])
        else:
            valid = (first.get('role') == second.get('role') == 'user' and bool(first.get('content')) and text.endswith(first['content'])
                     and second['content'] == text[:-len(first['content'])].rstrip())
        if not valid:
            raise ValueError('Whole-packet cache messages differ from the pinned full prompt')
        wire = json.dumps(messages, ensure_ascii=False).encode('utf-8')
        expected = f'{prefix}-' + hashlib.sha256(model.encode() + b'\0messages\0' + wire + b'\0' + schema).hexdigest() + '.json'
    else:
        raise ValueError('Whole-packet cache identity is unknown')
    if Path(cache).name != expected:
        raise ValueError('Whole-packet cache filename does not bind the original prompt/schema/model')
    return _checked_packet_output(cache, root['schema_path'], root.get('list_key', 'records'))


def _aggregate_window_children(manifest, lens, plan):
    """Deterministically combine child-verified items while quarantining per-item SpanRefused rows."""
    from wary.graph import records
    root = manifest['packets'][lens]
    list_key = root.get('list_key', 'records')
    aggregate = {list_key: []}
    gaps, overlaps, children, window_refused = [], [], [], []
    for child in plan['lenses'][lens]['windows']:
        proof = checked_window_output(manifest, child)
        parsed = _checked_packet_output(child['output_path'], child['schema_path'], list_key)
        selected = json.loads(Path(child['messages_path']).read_text(encoding='utf-8'))
        valid_items, refused_items, quarantined_keys = _partition_child_items(
            parsed, selected, list_key=list_key, window=child['window'])
        mapping = {record['key']: f'K{len(aggregate[list_key]) + index}'
                   for index, record in enumerate(valid_items, 1) if isinstance(record, dict) and 'key' in record}
        aggregate[list_key].extend(
            dict(record, key=mapping[record['key']]) if isinstance(record, dict) and 'key' in record else record
            for record in valid_items)
        if 'coverage_gaps' in parsed:
            gaps.append(parsed['coverage_gaps'])
        overlaps.extend(
            dict(item, stated_key=mapping.get(item.get('stated_key'), item.get('stated_key')))
            for item in parsed.get('overlaps', [])
            if item.get('stated_key') not in quarantined_keys)
        window_refused.extend(refused_items)
        children.append(proof)
    properties = json.loads(Path(root['schema_path']).read_text(encoding='utf-8')).get('properties', {})
    if 'coverage_gaps' in properties:
        aggregate['coverage_gaps'] = records.merge_coverage_gaps(*gaps)
    if 'overlaps' in properties:
        aggregate['overlaps'] = overlaps
    return aggregate, children, window_refused


def publish_window_aggregate(manifest, lens, *, whole_cache=None, cache_identity=None, rule=None):
    """Publish the original lens JSON shape only after every planned child completes."""
    plan = packet_window_plan(manifest)
    root = manifest['packets'][lens]
    list_key = root.get('list_key', 'records')
    refusals_path = Path(root['prompt_path']).with_name('window-span-refusals.json')
    if whole_cache is not None:
        aggregate = _checked_whole_cache(manifest, lens, whole_cache, cache_identity or {})
        refusals_path.unlink(missing_ok=True)
        origin = dict(mode='whole-packet-cache', cache_path=str(whole_cache), cache_sha256=_file_sha(whole_cache),
                      cache_identity=cache_identity)
    else:
        aggregate, children, window_refused = _aggregate_window_children(manifest, lens, plan)
        refusal_fields = {}
        if window_refused:
            _write_json(refusals_path, window_refused)
            refusal_fields = dict(span_refusals_path=str(refusals_path),
                                  span_refusals_sha256=_file_sha(refusals_path),
                                  span_refused_count=len(window_refused))
        else:
            refusals_path.unlink(missing_ok=True)
        origin = dict(mode='windows', children=children, **refusal_fields, **({'rule': rule} if rule else {}))
    if whole_cache is not None:
        output = Path(root['output_path'])
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary = output.with_name(output.name + '.tmp')
        temporary.write_bytes(Path(whole_cache).read_bytes())
        temporary.replace(output)
    else:
        _write_json(Path(root['output_path']), aggregate)
    _checked_packet_output(root['output_path'], root['schema_path'], list_key)
    completion = dict(contract='wary-live-packet-window-completion-1', status='complete', lens=lens,
        plan_sha256=manifest['packet_windows']['sha256'], source_pin=plan['source_pin'],
        coverage=plan['coverage'], aggregate_sha256=_file_sha(root['output_path']), **origin)
    _write_json(Path(root['prompt_path']).with_name('window-completion.json'), completion)
    return completion


def verify_window_completion(manifest, outputs_dir):
    plan = packet_window_plan(manifest)
    refused_by_lens: dict[str, list[dict]] = {}
    for lens in manifest['lenses']:
        root = manifest['packets'][lens]
        list_key = root.get('list_key', 'records')
        completion = json.loads(Path(root['prompt_path']).with_name('window-completion.json').read_text(encoding='utf-8'))
        output_file = Path(outputs_dir) / f'{lens}.json'
        if (completion.get('status') != 'complete' or completion.get('lens') != lens
                or completion.get('plan_sha256') != manifest['packet_windows']['sha256']
                or completion.get('source_pin') != plan['source_pin']
                or completion.get('coverage') != plan['coverage']
                or completion.get('aggregate_sha256') != _file_sha(output_file)):
            raise ValueError('Private packet aggregate lacks matching immutable coverage proof')
        if completion.get('mode') == 'whole-packet-cache':
            if completion.get('cache_sha256') != _file_sha(completion['cache_path']):
                raise ValueError('Whole-packet cache changed after reuse')
            _checked_whole_cache(manifest, lens, completion['cache_path'], completion.get('cache_identity') or {})
            if completion['cache_sha256'] != completion['aggregate_sha256']:
                raise ValueError('Whole-packet aggregate differs from its retained exact cache')
            refused_by_lens[lens] = []
        elif completion.get('mode') == 'windows':
            expected_aggregate, expected_children, expected_refused = _aggregate_window_children(manifest, lens, plan)
            if completion.get('children') != expected_children:
                raise ValueError('Private packet child output changed or is incomplete')
            actual_aggregate = _checked_packet_output(output_file, root['schema_path'], list_key)
            if actual_aggregate != expected_aggregate:
                raise ValueError('Private packet aggregate differs from verified child outputs')
            expected_refusals_path = Path(root['prompt_path']).with_name('window-span-refusals.json')
            if expected_refused:
                if (completion.get('span_refusals_path') != str(expected_refusals_path)
                        or not expected_refusals_path.is_file()
                        or completion.get('span_refusals_sha256') != _file_sha(expected_refusals_path)
                        or completion.get('span_refused_count') != len(expected_refused)
                        or json.loads(expected_refusals_path.read_text(encoding='utf-8')) != expected_refused):
                    raise ValueError('Private packet window span refusals changed or are missing')
            elif (completion.get('span_refusals_sha256') is not None
                    or completion.get('span_refused_count')
                    or completion.get('span_refusals_path') is not None):
                raise ValueError('Private packet window span refusals disagree with child outputs')
            refused_by_lens[lens] = expected_refused
        else:
            raise ValueError('Private packet completion mode is unknown')
    return refused_by_lens


@contextlib.contextmanager
def _graph_env(
    profile: str,
    group: str,
    *,
    snapshot_path: Path | None = None,
    source_selection: str | None = None,
    resolve_target: bool = True,
):
    """Use one group and one resolved database for planning or projection, including child processes."""
    keys = (
        'WARY_SOURCE_SNAPSHOT',
        'WARY_LOCAL_SOURCES',
        'WARY_PROFILE',
        'WARY_GROUP_ID',
        'NEO4J_URI',
        'NEO4J_DATABASE',
        'WARY_LOCAL_NEO4J_URI',
        'WARY_LOCAL_NEO4J_DATABASE',
        'WARY_LOCAL_GROUP',
    )
    prior = {k: os.environ.get(k) for k in keys}
    try:
        os.environ['WARY_PROFILE'] = profile
        os.environ['WARY_GROUP_ID'] = group
        if profile == 'local':
            os.environ['WARY_LOCAL_GROUP'] = group
            if not os.environ.get('WARY_LOCAL_NEO4J_URI') and os.environ.get('NEO4J_URI'):
                os.environ['WARY_LOCAL_NEO4J_URI'] = os.environ['NEO4J_URI']
            if not os.environ.get('WARY_LOCAL_NEO4J_DATABASE') and os.environ.get('NEO4J_DATABASE'):
                os.environ['WARY_LOCAL_NEO4J_DATABASE'] = os.environ['NEO4J_DATABASE']
        else:
            os.environ.pop('WARY_LOCAL_NEO4J_URI', None)
            os.environ.pop('WARY_LOCAL_NEO4J_DATABASE', None)
            os.environ.pop('WARY_LOCAL_GROUP', None)
        if snapshot_path is not None:
            os.environ['WARY_SOURCE_SNAPSHOT'] = str(snapshot_path)
        if source_selection == 'personal':
            os.environ['WARY_LOCAL_SOURCES'] = 'personal'
        target_id = None
        if resolve_target:
            from wary.extract import runtime_profile
            if profile == 'local':
                uri, database = runtime_profile.target()
                prefix = 'WARY_LOCAL_NEO4J_'
            else:
                settings = owner.neo4j_settings()
                uri, database = settings['uri'], settings['database']
                prefix = 'NEO4J_'
            uri, database = runtime_profile.canonical_target(uri, database)
            os.environ[prefix + 'URI'] = uri
            os.environ[prefix + 'DATABASE'] = database
            target_id = owner.neo4j_target_id(dict(uri=uri, database=database))
        yield target_id
    finally:
        for env_key, prior_val in prior.items():
            if prior_val is None:
                os.environ.pop(env_key, None)
            else:
                os.environ[env_key] = prior_val


def _load_json_output(path: Path, *, list_key: str = 'records') -> dict:
    """Parse raw JSON or a single fenced JSON block written by a fresh subagent."""
    raw = path.read_text(encoding='utf-8-sig').strip()
    m = _FENCE_RE.match(raw)
    if m:
        raw = m.group(1).strip()
    parsed = json.loads(raw)
    if not isinstance(parsed, dict) or not isinstance(parsed.get(list_key), list):
        raise ValueError(f'{path.name} must be a JSON object with a "{list_key}" list')
    return parsed


def _parse_lenses(raw: str | None) -> list[str]:
    if not raw:
        return list(DEFAULT_LENSES)
    lenses = [part.strip().lower() for part in raw.split(',') if part.strip()]
    if not lenses:
        raise ValueError('At least one lens is required')
    from wary.extract.lenses import registered_lens_specs
    available = tuple(dict.fromkeys((*SUPPORTED_LENSES, *registered_lens_specs())))
    unknown = [x for x in lenses if x not in available]
    if unknown:
        raise ValueError(f'Unsupported lens(es): {", ".join(unknown)}. Allowed: {", ".join(available)}')
    if 'governing' not in lenses or 'principles' not in lenses:
        raise ValueError('Live capture requires both governing and principles lenses for combine_layers parity')
    return list(dict.fromkeys(lenses))


def _resolve_lens_packet(
    lens: str,
    messages: list[dict],
    note: str = '',
    known_projects: list[str] | tuple[str, ...] | None = None,
    screen_list=None,
) -> dict:
    """Build (instruction, source_text, schema) from shared production lenses — zero duplicated prompts."""
    from wary.extract import contract_extract as ce
    from wary.extract import evidence_spans
    from wary.extract import layer_open
    from wary.extract import layer_standing
    from wary.extract import principles_extract as pe

    # Future plug-in seam: when wary.extract.lenses lands, delegate matching lenses cleanly.
    try:
        from wary.extract import lenses as shared_lenses  # type: ignore[attr-defined]
    except ImportError:
        shared_lenses = None
    if shared_lenses is not None and hasattr(shared_lenses, 'build_live_packet'):
        custom = shared_lenses.build_live_packet(
            lens, messages, note=note, known_projects=known_projects, screen_list=screen_list,
        )
        if custom is not None:
            return custom

    span_suffix = (
        '\n\nEvidence fields take span IDs, including evidence for adoption. '
        'When a rule asks you to quote or cite evidence, select its span. '
        + evidence_spans.SELECTOR_INSTRUCTION
    )
    safe_note = note
    if screen_list is not None and screen_list.rule_count > 0 and note:
        from wary.intake import scrub as _scrub
        safe_note = _scrub.redact_context_text(note, screen_list)
    prefix = (safe_note.rstrip() + '\n\n') if safe_note.strip() else ''

    owner_only = False
    if lens in ('governing', 'principles'):
        spec = pe.LAYERS[lens]
        instruction = spec['instruction'] + span_suffix
        schema = evidence_spans.record_schema(pe.schema(spec['kinds']))
        source_text = prefix + ce.render(messages, [], numbered=True)
        kinds = list(spec['kinds'])
    elif lens == 'standing':
        kinds = list(layer_standing.KINDS)
        instruction = layer_standing.instruction(kinds) + span_suffix
        schema = evidence_spans.record_schema(layer_standing.schema(kinds))
        source_text = prefix + layer_standing.render(messages)
        owner_only = True
    elif lens == 'open':
        open_layer = layer_open.VARIANTS.get(layer_open.STAGE_VARIANT, ['question'])[0]
        kinds = list(layer_open.kinds_of(open_layer))
        instruction = layer_open.instruction(open_layer) + span_suffix
        schema = evidence_spans.record_schema(layer_open.schema(kinds))
        source_text = prefix + layer_open.render(messages, open_layer)
    else:
        raise ValueError(f'Unknown lens: {lens!r}')

    prompt_text = (
        f'{instruction}\n\n'
        f'OUTPUT CONTRACT: Return ONLY a single valid JSON object matching schema.json '
        f'(no prose before or after JSON). Write it to your assigned output path.\n\n'
        f'{source_text}'
    )
    packet = {
        'lens': lens,
        'kinds': kinds,
        'instruction': instruction,
        'source_text': source_text,
        'dialogue_chars': len(source_text) - len(prefix),
        'prompt_text': prompt_text,
        'schema': schema,
        'instruction_sha256': _sha256_text(instruction),
        'schema_sha256': _sha256_text(json.dumps(schema, sort_keys=True)),
    }
    if owner_only:
        packet['owner_only'] = True
    return packet


def _ensure_admitted(args) -> tuple[str | None, dict | None]:
    """Verify explicit byte-pinned admission via wary.intake.admit / personal_sources. Fail closed without --approve."""
    if args.ref and not args.path:
        return args.ref, None
    if not args.kind or not args.path:
        raise ValueError('prepare requires either --ref REF or both --kind KIND and --path FILE')

    from wary.intake import admit
    from wary.intake import personal_sources as personal

    path = admit._source_path(args.path)
    if not path.is_file():
        raise ValueError(f'--path must name an existing file: {path}')
    content = path.read_bytes()
    sha = hashlib.sha256(content).hexdigest()
    raw = personal.decode_source_bytes(content, path=path)
    kind_label = personal.KIND_BY_CLI[args.kind]
    ref = args.ref or personal.default_ref(kind_label, path, raw=raw, conversation_id=args.conversation_id)

    manifest_path = _state_root() / 'data/state/personal-sources.json'
    entries = personal._entries(manifest_path, owner.owner_name())
    existing = next((row for row in entries if row.get('ref') == ref and not row.get('withdrawn_at')), None)
    if existing is not None and existing.get('sha256') == sha:
        return ref, {'status': 'already_admitted', 'ref': ref, 'sha256': sha}

    if not args.approve:
        cmd_hint = f'wary admit --kind {args.kind} --path "{path}" --approve'
        if args.ref:
            cmd_hint += f' --ref "{args.ref}"'
        if args.conversation_id:
            cmd_hint += f' --conversation-id "{args.conversation_id}"'
        return None, {
            'status': 'admission_required',
            'ref': ref,
            'path': str(path),
            'sha256': sha,
            'reason': 'Source bytes are not yet admitted (or changed since admission). Pass --approve or run wary admit first.',
            'command': cmd_hint,
        }

    # Freeze the exact approved bytes into an immutable snapshot before admitting so a live
    # session transcript growing later cannot invalidate personal-sources.json's SHA-256 pin.
    # Use a compact sha[:16] directory to stay under Windows MAX_PATH (matching recurring_sources._snapshot).
    snapshot_path = None
    for prefix in (sha[:16], sha[:32], sha):
        candidate = _state_root() / 'data/state/source-snapshots' / prefix / path.name
        candidate.parent.mkdir(parents=True, exist_ok=True)
        try:
            with candidate.open('xb') as stream:
                stream.write(content)
            snapshot_path = candidate
            break
        except FileExistsError:
            if candidate.read_bytes() == content:
                snapshot_path = candidate
                break
    if snapshot_path is None:
        raise ValueError(f'existing admission snapshot failed its byte pin: {sha[:16]}')

    admit_argv = ['--kind', args.kind, '--path', str(snapshot_path), '--ref', ref, '--approve']
    if getattr(args, 'no_screen_rules', False):
        admit_argv.append('--no-screen-rules')
    if args.conversation_id:
        admit_argv += ['--conversation-id', args.conversation_id]
    # Run admit.main() in-process with stdout captured so our CLI stdout stays clean single-JSON.
    import io
    import contextlib
    buf = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
        code = admit.main(admit_argv)
    if code != 0:
        raise RuntimeError(f'wary admit failed: {err.getvalue().strip() or buf.getvalue().strip()}')
    return ref, json.loads(buf.getvalue())


def _materialize_records(raw_records: list[dict], messages: list[dict]) -> tuple[list[dict], list[dict]]:
    """Resolve span selectors per record; any SpanRefused record stays visible in refused, never dropped."""
    from wary.extract import evidence_spans

    resolved, refused = [], []
    for idx, rec in enumerate(raw_records, 1):
        try:
            mat = evidence_spans.record_output(rec, messages)
            resolved.append(mat)
        except evidence_spans.SpanRefused as exc:
            refused.append({
                'key': rec.get('key') or f'K{idx}',
                'statement': rec.get('statement') or '',
                'kind': rec.get('kind') or '',
                'problems': [f'SpanRefused: {exc}'],
                'raw': rec,
            })
    return resolved, refused


def _refuse_prepared_run(run_dir: Path) -> None:
    if (run_dir / 'live-manifest.json').exists():
        raise ValueError(f'{run_dir} already contains a pinned live-manifest.json; '
                         'resume its saved outputs with commit, or choose a new --run directory. '
                         'Prepare never overwrites an existing capture.')
    if run_dir.exists() and any(run_dir.iterdir()):
        raise ValueError(f'{run_dir} already contains capture artifacts or an active prepare claim; '
                         'retain that partial capture and choose a new --run directory.')


def _claim_prepare_run(run_dir: Path) -> tuple[Path, bool]:
    _refuse_prepared_run(run_dir)
    created = False
    try:
        run_dir.mkdir(parents=True)
        created = True
    except FileExistsError:
        pass
    claim = run_dir / '.prepare-claim.json'
    try:
        with claim.open('x', encoding='utf-8') as stream:
            json.dump(dict(pid=os.getpid(), invocation=uuid.uuid4().hex,
                           started_at=datetime.now(timezone.utc).isoformat()), stream)
    except FileExistsError:
        raise ValueError(f'{run_dir} already has an active or retained prepare claim; choose a new --run directory.') from None
    if any(path != claim for path in run_dir.iterdir()):
        claim.unlink()
        raise ValueError(f'{run_dir} contains a partial capture; choose a new --run directory.')
    return claim, created


def _resolve_run_dir(raw_run: str) -> Path:
    expanded = Path(raw_run).expanduser()
    return expanded.resolve() if expanded.is_absolute() else (_state_root() / expanded).resolve()


def cmd_prepare(args) -> int:
    # Prepare captures immutable source/prompt pins. Resume through commit and
    # the saved manifest; never combine old outputs with a replacement capture.
    claims = []
    try:
        if args.run:
            claims.append(_claim_prepare_run(_resolve_run_dir(args.run)))
        return _cmd_prepare(args, claims)
    finally:
        for claim, created in claims:
            # Admission refusal/exclusion made no capture. Release only an
            # otherwise empty claim; interrupted capture bytes stay immutable.
            if claim.exists() and list(claim.parent.iterdir()) == [claim]:
                claim.unlink()
                if created:
                    try:
                        claim.parent.rmdir()
                    except OSError:
                        pass


def _capture_snapshot_bytes(item: dict) -> tuple[bytes | None, str]:
    """Capture the exact admitted raw bytes matching `item['source_sha256']` before async graph checks."""
    snapshot_bytes: bytes | None = None
    snapshot_suffix = '.bin'
    expected_sha = item['source_sha256']
    admission = item.get('source_admission') or {}
    native_path_raw = admission.get('snapshot_path') or admission.get('native_path')
    if native_path_raw:
        native_path = Path(native_path_raw)
        snapshot_suffix = native_path.suffix or '.bin'
        if native_path.is_file():
            raw_bytes = native_path.read_bytes()
            if hashlib.sha256(raw_bytes).hexdigest() == expected_sha:
                snapshot_bytes = raw_bytes
    if snapshot_bytes is None:
        env_snap = (owner.env('SOURCE_SNAPSHOT') or '').strip()
        if env_snap:
            snap_in = Path(env_snap)
            if snap_in.is_file():
                raw_bytes = snap_in.read_bytes()
                if hashlib.sha256(raw_bytes).hexdigest() == expected_sha:
                    snapshot_bytes = raw_bytes
                    snapshot_suffix = snap_in.suffix or snapshot_suffix
    if snapshot_bytes is None and isinstance(item.get('raw'), str):
        raw_text = item['raw']
        for candidate in (
            raw_text.encode('utf-8'),
            b'\xef\xbb\xbf' + raw_text.encode('utf-8'),
            raw_text.replace('\n', '\r\n').encode('utf-8'),
            b'\xef\xbb\xbf' + raw_text.replace('\n', '\r\n').encode('utf-8'),
        ):
            if hashlib.sha256(candidate).hexdigest() == expected_sha:
                snapshot_bytes = candidate
                break
    return snapshot_bytes, snapshot_suffix


def _write_verified_snapshot(run_dir: Path, source_name: str, snapshot_bytes: bytes | None,
                             snapshot_suffix: str, expected_sha: str) -> Path | None:
    if snapshot_bytes is None:
        return None
    snap_target = run_dir / 'source-snapshot' / f'{source_name}{snapshot_suffix}'
    snap_target.parent.mkdir(parents=True, exist_ok=True)
    snap_target.write_bytes(snapshot_bytes)
    if hashlib.sha256(snap_target.read_bytes()).hexdigest() != expected_sha:
        raise RuntimeError('Source snapshot integrity check failed after write')
    return snap_target


def _write_scrubbed_source(
    run_dir: Path,
    item: dict,
    full_raw_messages: list[dict],
    full_masked_messages: list[dict],
    prep,
) -> Path:
    """Persist masked blocks + opaque raw fingerprints only (zero raw confidential text)."""
    path = run_dir / 'scrubbed-source.json'
    raw_hash = hashlib.sha256((item['raw'] + '\n' + item['context']).encode('utf-8')).hexdigest()
    doc = {
        'contract': 'wary-scrubbed-source-v1',
        'ref': item['ref'],
        'source_sha256': item['source_sha256'],
        'source_hash': raw_hash,
        'untimed': item.get('untimed', 'untimed'),
        'raw_dialogue_sha256': prep.dialogue_sha256(full_raw_messages),
        'scrub_dialogue_sha256': prep.dialogue_sha256(full_masked_messages),
        'raw_block_fingerprints': [prep.block_fingerprint(b) for b in full_raw_messages],
        'masked_blocks': prep.native_messages(full_masked_messages),
    }
    _write_json(path, doc)
    return path


def _load_orig_messages_for_post_check(loader, manifest: dict, prep, count: int) -> list[dict] | None:
    """Reload raw dialogue in memory for Stage-4 untouched-sentence verification; never writes raw bytes."""
    ref = manifest['ref']
    pin = manifest.get('source_pin') or {}
    item = loader.source(ref)
    if item is not None and 'source_error' not in item:
        raw_msgs = prep.parse(item)[:count]
        if len(raw_msgs) == count and prep.dialogue_sha256(raw_msgs) == pin.get('dialogue_sha256'):
            return raw_msgs
    from wary.intake import personal_sources
    try:
        entries = personal_sources._entries(personal_sources.MANIFEST, owner.owner_name())
        entry = next((e for e in entries if e.get('ref') == ref and not e.get('withdrawn_at')), None)
        if entry is None:
            return None
        path = Path(entry['path'])
        if not path.is_absolute():
            path = personal_sources.ROOT / path
        if not path.is_file():
            return None
        raw = personal_sources.decode_source_bytes(path.read_bytes(), path=path)
        session = personal_sources._session(raw, entry, path)
        if session != entry.get('native_session_id'):
            return None
        blocks = personal_sources._dialogue(raw, kind=entry['kind'], session=session)[:count]
        if len(blocks) == count:
            raw_msgs = [
                dict(b, n=n) for n, b in enumerate(blocks, 1)
            ]
            if prep.dialogue_sha256(raw_msgs) == pin.get('dialogue_sha256'):
                return raw_msgs
    except Exception:
        return None
    return None


def _cmd_prepare(args, claims) -> int:
    owner.load_env_defaults()
    lenses = _parse_lenses(args.lenses)
    ref, admit_receipt = _ensure_admitted(args)
    if ref is None:
        print(json.dumps(admit_receipt, ensure_ascii=False, indent=2))
        return 2

    if getattr(args, 'path', None) or getattr(args, 'approve', False) or not owner.env('LOCAL_SOURCES'):
        os.environ['WARY_LOCAL_SOURCES'] = 'personal'
    from wary.extract import runtime_profile
    runtime_profile.configure(args.profile)

    from wary.extract import increment
    from wary.extract import prepare as prep
    from wary.graph import projector as loader

    item = loader.source(ref)
    if item is None:
        raise RuntimeError(f'{ref} is not in the admitted source selection')
    no_screen_rules = bool(getattr(args, 'no_screen_rules', False))
    screen_list = loader.scrub.ScreenList.load()
    screen_list.require_active_rules(allow_empty=no_screen_rules)
    allow_scrubbed = not bool(getattr(args, 'strict_scrub', False))
    prepared = prep.prepare_source(loader, item, screen_list=screen_list, allow_scrubbed=allow_scrubbed)
    is_scrubbed = prepared['scrubbed']
    full_raw_messages = prepared['raw_messages']
    full_messages = prepared['messages']
    scrub_state = prepared['mask_report']

    # Capture exact admitted bytes before any async graph checks or self-capture growth,
    # EXCEPT when Scrub-flagged: never copy unmasked confidential files to run_dir/source-snapshot/.
    expected_sha = item['source_sha256']
    source_selection = (item.get('source_admission') or {}).get('selection')
    snapshot_bytes, snapshot_suffix = (None, '.bin') if is_scrubbed else _capture_snapshot_bytes(item)

    if ref.startswith('antigravity:'):
        from wary.intake.case_studies import extraction_worker_request
        first_user = next((m['text'] for m in full_raw_messages if m['role'] == 'user'), '')
        if extraction_worker_request(first_user):
            print(json.dumps(dict(status='excluded', ref=ref, reason='extraction worker')))
            return 0
    source_name = _safe_name(ref)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    run_dir = _resolve_run_dir(args.run) if args.run else (_state_root() / 'data/runs/live' / f'{stamp}-{source_name[:40]}')
    if not args.run:
        claims.append(_claim_prepare_run(run_dir))
    window_chars = getattr(args, 'window_chars', None)
    if window_chars is not None and window_chars < 1:
        raise ValueError('--window-chars must be positive')

    snapshot_path = (
        None if is_scrubbed
        else _write_verified_snapshot(run_dir, source_name, snapshot_bytes, snapshot_suffix, expected_sha)
    )
    scrubbed_source_path = (
        _write_scrubbed_source(run_dir, item, full_raw_messages, full_messages, prep)
        if is_scrubbed else None
    )

    group = args.group or owner.default_group()
    plan = None
    mode = 'new'
    messages = full_messages
    note = ''
    new_only = getattr(args, 'new_only', False)
    if new_only and args.no_graph:
        raise ValueError('--new-only requires graph verification')
    with (
        _graph_env(args.profile, group, snapshot_path=snapshot_path, source_selection=source_selection)
        if not args.no_graph
        else contextlib.nullcontext()
    ) as target_id:
        if not args.no_graph:
            plan_doc = None
            try:
                asyncio.run(increment.known(group, ref, run_dir, new_only=new_only, item=item, allow_scrubbed=allow_scrubbed))
                plan_doc = json.loads(increment.path(run_dir, ref).read_text(encoding='utf-8'))
            except runtime_profile.EmbeddingRegistryMissingError:
                if new_only:
                    raise
                plan_doc = {'mode': 'new', 'reason': 'uninitialized_empty_database'}
            mode = plan_doc['mode']
            if new_only and mode not in ('new', 'grown', 'unchanged'):
                raise ValueError(f'{ref}: cannot prove an unprocessed suffix ({mode})')
            if mode == 'changed' and plan_doc.get('reason') == 'native dialogue identity or provenance changed':
                raise ValueError(
                    f"{ref}: existing episodes match content but differ in native identity or provenance; "
                    "aborting before extraction (projector verify would refuse)"
                )
            if mode == 'unchanged':
                manifest = {
                    'contract': 'wary-live-ingest-v1',
                    'status': 'unchanged',
                    'ref': ref,
                    'source_name': source_name,
                    'group': group,
                    'target_id': target_id,
                    'profile': args.profile,
                    'run_dir': str(run_dir),
                    'mode': 'unchanged',
                    'reason': plan_doc.get('reason'),
                    'messages_total': len(full_messages),
                    'new_messages': [],
                    'lenses': [],
                    'packets': {},
                    'screen_policy': screen_list.effective_policy(allow_empty=no_screen_rules),
                    **({'scrub': {'flagged': True, 'scrubbed_source_path': str(scrubbed_source_path)}} if is_scrubbed else {}),
                }
                _write_json(run_dir / 'live-manifest.json', manifest)
                print(json.dumps(manifest, ensure_ascii=False, indent=2))
                return 0
            if mode == 'grown':
                plan = plan_doc
                if new_only:
                    fresh = set(plan['new'])
                    messages = [message for message in full_messages if message['n'] in fresh]
                else:
                    messages, _fresh, note = prep.incremental(plan, full_messages, screen_list=screen_list)

        shared_messages = run_dir / 'messages' / f'{source_name}.json'
        prep.write_messages(run_dir / 'governing' / source_name, messages, path=shared_messages)
        pin = prep.source_pin(item, full_messages, messages, full_raw_messages=full_raw_messages, scrub_state=scrub_state)
        if plan is not None:
            pin['new_messages'] = list(plan['new'])
        if new_only:
            pin['new_messages'] = [m['n'] for m in messages]
            pin['episode_delta'] = True
        _write_json(shared_messages.with_suffix('.source-pin.json'), pin)

        packets_meta = {}
        empty_owner_floor = new_only and not any(m['role'] == 'user' and (m.get('text') or '').strip() for m in messages)
        outputs_dir = run_dir / 'outputs'
        outputs_dir.mkdir(parents=True, exist_ok=True)
        known_projects = getattr(args, 'known_projects', None)
        if new_only and 'project' in lenses and known_projects is None:
            from wary.extract.lenses import query_known_projects
            try:
                known_projects = asyncio.run(query_known_projects(group, ref))
            except runtime_profile.EmbeddingRegistryMissingError:
                if mode != 'new':
                    raise
                known_projects = []
            known_projects = _pinned_project_order(_state_root() / 'data/runs/live', group, pin, known_projects)
        if known_projects and screen_list.rule_count > 0:
            known_projects = [
                proj for proj in known_projects
                if not loader.scrub.screen(str(proj), screen_list).flagged
            ]
    for lens in lenses:
        pkt = _resolve_lens_packet(lens, messages, note=note, known_projects=known_projects, screen_list=screen_list)
        if screen_list.rule_count > 0:
            loader.scrub.assert_screen_clean(pkt['source_text'], screen_list, label=f'stage-3 live {lens} packet')
        pdir = run_dir / 'packets' / lens
        pdir.mkdir(parents=True, exist_ok=True)
        prompt_path = pdir / 'prompt.txt'
        schema_path = pdir / 'schema.json'
        output_path = outputs_dir / f'{lens}.json'
        prompt_path.write_text(pkt['prompt_text'], encoding='utf-8')
        _write_json(schema_path, pkt['schema'])
        _write_json(pdir / 'meta.json', {
            'lens': lens,
            'ref': ref,
            'source_name': source_name,
            'kinds': pkt['kinds'],
            'instruction_sha256': pkt['instruction_sha256'],
            'schema_sha256': pkt['schema_sha256'],
            'messages': len(messages),
            'prompt_chars': len(pkt['prompt_text']),
            'expected_output': str(output_path),
        })
        entry_meta = {
            'lens': lens,
            'kinds': pkt['kinds'],
            'list_key': pkt.get('list_key', 'records'),
            'prompt_path': str(prompt_path),
            'schema_path': str(schema_path),
            'output_path': str(output_path),
            'prompt_chars': len(pkt['prompt_text']),
            'instruction_sha256': pkt['instruction_sha256'],
            'schema_sha256': pkt['schema_sha256'],
        }
        if 'wording_reviewed' in pkt:
            entry_meta['wording_reviewed'] = pkt['wording_reviewed']
        if pkt.get('dialogue_chars'):
            entry_meta['dialogue_chars'] = pkt['dialogue_chars']
        # Core owner-gated lenses cannot emit a valid record when new_only=True selects zero non-empty user turns:
        # - standing: owner_only=True floor rendering + layer_standing.expand rejects non-user evidence (layer_standing.py:116,207)
        # - governing (DECISION, CORRECTION): owner records require user evidence (records.py:423-424), non-owner DECISION
        #   requires user adoption evidence (records.py:442-443,457-458,559-567), and CORRECTION is owner-only (principles_extract.py:90)
        # - principles (PRINCIPLE): owner records require user evidence (records.py:423-424) + user-only verbatim for stated
        #   (records.py:307,313), and non-owner PRINCIPLE is valid only when owner-adopted with user adoption evidence (records.py:435-458)
        # - open (QUESTION): owner_only=True floor rendering (layer_open.py:260)
        # deliverable remains un-gated (owner_only=False) because assistant-only turns can produce DELIVERABLE records.
        owner_gated_core = (
            lens == 'standing'
            or (lens == 'governing' and set(pkt['kinds']) <= {'DECISION', 'CORRECTION'})
            or (lens == 'principles' and pkt['kinds'] == ['PRINCIPLE'])
            or (lens == 'open' and pkt['kinds'] == ['QUESTION'])
        )
        if empty_owner_floor and (pkt.get('owner_only') or owner_gated_core):
            entry_meta['empty_owner_floor'] = True
        if pkt.get('known_projects'):
            entry_meta['known_projects'] = pkt['known_projects']
        if pkt.get('critic_instruction') and pkt.get('critic_schema'):
            critic_prompt_path = pdir / 'critic_prompt.txt'
            critic_schema_path = pdir / 'critic_schema.json'
            critic_prompt_path.write_text(pkt['critic_instruction'], encoding='utf-8')
            _write_json(critic_schema_path, pkt['critic_schema'])
            entry_meta['critic_prompt_path'] = str(critic_prompt_path)
            entry_meta['critic_schema_path'] = str(critic_schema_path)
            entry_meta['critic_output_path'] = str(outputs_dir / f'{lens}_critic.json')
        packets_meta[lens] = entry_meta

    manifest = {
        'contract': 'wary-live-ingest-v1',
        'status': 'prepared',
        'prepared_at': datetime.now(timezone.utc).isoformat(),
        'ref': ref,
        'source_sha256': item['source_sha256'],
        'source_name': source_name,
        'source_pin': pin,
        'group': group,
        'profile': args.profile,
        'run_dir': str(run_dir),
        'messages_path': str(shared_messages),
        **({'source_snapshot_path': str(snapshot_path)} if snapshot_path is not None else {}),
        **({'source_selection': source_selection} if source_selection else {}),
        'mode': mode,
        **({'target_id': target_id} if target_id else {}),
        'new_messages': list(plan['new']) if plan is not None else [m['n'] for m in messages],
        'messages_total': len(full_messages),
        'messages_selected': len(messages),
        'lenses': lenses,
        'packets': packets_meta,
        'admission': admit_receipt,
        **({
            'scrub': {
                'flagged': True,
                'redacted_message_numbers': scrub_state['redacted_message_numbers'],
                'placeholder_count': scrub_state['placeholder_count'],
                'total_replacements': scrub_state['total_replacements'],
                'rules_matched': scrub_state['rules_matched'],
                'require_post_check': True,
                'scrubbed_source_path': str(scrubbed_source_path),
            }
        } if is_scrubbed else {}),
        'screen_policy': screen_list.effective_policy(allow_empty=no_screen_rules),
        **({'screen_override': 'no_screen_rules'}
           if screen_list.effective_policy(allow_empty=no_screen_rules) in ('override_cli', 'override_env') else {}),
        'commit_command': f'wary ingest-live commit --run "{run_dir}" --group "{group}" --profile {args.profile}',
    }
    if window_chars is not None:
        _prepare_packet_windows(run_dir, manifest, messages, window_chars,
                                note=note, known_projects=known_projects, screen_list=screen_list)
    _write_json(run_dir / 'live-manifest.json', manifest)
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


def _accept_contract_layer(
    layer: str,
    run_dir: Path,
    manifest: dict,
    messages: list[dict],
    raw_parsed: dict,
    subagent_model: str,
    *,
    extra_span_refused: list[dict] | None = None,
) -> dict:
    """Validate and accept `governing` or `principles` through the exact records.accept seam."""
    from wary.graph import records
    from wary.graph import review_queue

    source_name = manifest['source_name']
    ref = manifest['ref']
    pin = manifest['source_pin']
    pkt_meta = manifest['packets'][layer]
    layer_dir = run_dir / layer / source_name
    layer_dir.mkdir(parents=True, exist_ok=True)

    raw_list = raw_parsed.get('records') or []
    resolved, span_refused = _materialize_records(raw_list, messages)
    all_span_refused = list(extra_span_refused or []) + span_refused
    resolved_doc = {
        'records': resolved,
        'coverage_gaps': raw_parsed.get('coverage_gaps') or '',
    }
    if layer == 'principles' and 'overlaps' in raw_parsed:
        resolved_doc['overlaps'] = raw_parsed['overlaps']

    run_id = f'live-{layer}-{uuid.uuid4().hex[:12]}'
    _write_json(layer_dir / 'messages.json', messages)
    _write_json(layer_dir / 'records.model.json', raw_parsed)
    _write_json(layer_dir / 'records.json', resolved_doc)
    _write_json(layer_dir / 'span-refusals.json', all_span_refused)
    _write_json(layer_dir / 'meta.json', {
        'ref': ref,
        'source_sha256': manifest['source_sha256'],
        'source_pin': pin,
        'contract': records.CONTRACT,
        'model': subagent_model,
        'layer': layer,
        'instruction_sha256': pkt_meta['instruction_sha256'],
        'schema_sha256': pkt_meta['schema_sha256'],
    })
    _write_json(layer_dir / 'run.json', {
        'receipt_id': run_id,
        'status': 'FINISHED',
        'mode': 'live-subagent',
    })
    _write_json(layer_dir / 'review-edits.json', {
        'reviewer': 'none: wary ingest-live code check',
        'edits': [],
        'unsure': [],
    })

    accepted = records.accept(layer_dir)
    accepted['records'] = [dict(r, review='code-checked, not reviewed') for r in accepted['records']]
    if all_span_refused:
        accepted['refused'] = list(accepted.get('refused') or []) + all_span_refused
    _write_json(layer_dir / 'accepted.json', accepted)
    if all_span_refused:
        review_queue.from_refused(layer_dir / 'accepted.json')

    return {
        'layer': layer,
        'raw': len(raw_list) + len(extra_span_refused or []),
        'accepted': len(accepted['records']),
        'span_refused': len(all_span_refused),
        'rejected': len(accepted.get('rejected') or []),
        'path': str(layer_dir / 'accepted.json'),
    }


def _accept_standing_layer(
    run_dir: Path,
    manifest: dict,
    messages: list[dict],
    raw_parsed: dict,
    subagent_model: str,
    *,
    extra_span_refused: list[dict] | None = None,
) -> dict:
    """Validate and accept `standing` through layer_standing.expand + merge_duplicates + records.validate."""
    from wary.extract import layer_standing
    from wary.graph import records
    from wary.graph import review_queue

    source_name = manifest['source_name']
    ref = manifest['ref']
    pin = manifest['source_pin']
    layer_dir = run_dir / 'standing' / source_name
    layer_dir.mkdir(parents=True, exist_ok=True)

    raw_list = raw_parsed.get('records') or []
    resolved, span_refused = _materialize_records(raw_list, messages)
    all_span_refused = list(extra_span_refused or []) + span_refused
    kept, val_refused = layer_standing.expand(resolved, messages)
    kept = layer_standing.merge_duplicates(kept)
    for i, r in enumerate(kept, 1):
        r['key'] = f'K{i}'
        r['review'] = 'code-checked, not reviewed'
    all_refused = all_span_refused + val_refused
    flags = records.validate({'records': kept, 'coverage_gaps': ''}, messages)['flags']
    run_id = f'live-standing-{uuid.uuid4().hex[:12]}'
    artifact = {
        'contract': records.CONTRACT,
        'upgraded_from': None,
        'flags': flags,
        'ref': ref,
        'source_pin': pin,
        'extractor': subagent_model,
        'extraction_run': run_id,
        'raw_sha256': _sha256_text(json.dumps(raw_list, sort_keys=True)),
        'edits_sha256': None,
        'coverage_gaps': '',
        'rejected': [],
        'refused': all_refused,
        'records': kept,
        'layer': 'standing',
    }
    artifact = records.apply_graphability(artifact, messages)
    checked = records.validate({'records': artifact['records'], 'coverage_gaps': ''}, messages)
    if checked['problems']:
        raise ValueError(f'{ref}: standing records failed final validation: {checked["problems"]}')

    _write_json(layer_dir / 'messages.json', messages)
    _write_json(layer_dir / 'records.model.json', raw_parsed)
    _write_json(layer_dir / 'accepted.json', artifact)
    if all_refused:
        review_queue.from_refused(layer_dir / 'accepted.json')

    return {
        'layer': 'standing',
        'raw': len(raw_list) + len(extra_span_refused or []),
        'accepted': len(artifact['records']),
        'span_refused': len(all_span_refused),
        'rejected': len(val_refused),
        'path': str(layer_dir / 'accepted.json'),
    }


def _accept_open_layer(
    run_dir: Path,
    manifest: dict,
    messages: list[dict],
    raw_parsed: dict,
    subagent_model: str,
    *,
    extra_span_refused: list[dict] | None = None,
) -> dict:
    """Validate and accept `open` through records.validate + records.accept (layer_open.merge compatible)."""
    from wary.extract import layer_open
    from wary.graph import records
    from wary.graph import review_queue

    source_name = manifest['source_name']
    ref = manifest['ref']
    pin = manifest['source_pin']
    pkt_meta = manifest['packets']['open']
    layer_dir = run_dir / 'open' / source_name
    layer_dir.mkdir(parents=True, exist_ok=True)

    raw_list = raw_parsed.get('records') or []
    resolved, span_refused = _materialize_records(raw_list, messages)
    all_span_refused = list(extra_span_refused or []) + span_refused
    kept, val_refused = [], []
    text_by_message = {m['n']: m['text'] for m in messages}
    for original in resolved:
        r = json.loads(json.dumps(original))
        r['changes'] = []
        records.repair_record_quotes(r, messages)
        found = records.validate({'records': [r], 'coverage_gaps': ''}, messages)['problems']
        if found:
            val_refused.append(dict(r, problems=found[0]['problems']))
        else:
            for evidence in r['evidence'] + [e for a in r.get('adoption', []) for e in a['evidence'] if 'message' in e]:
                evidence['match'] = records.match(evidence['quote'], text_by_message[evidence['message']])
            kept.append(r)

    for i, r in enumerate(kept, 1):
        r['key'] = f'K{i}'
        r['review'] = 'code-checked, not reviewed'
    all_refused = all_span_refused + val_refused
    checked = records.validate({'records': kept, 'coverage_gaps': ''}, messages)
    if checked['problems']:
        raise ValueError(f'{ref}: open records failed final validation: {checked["problems"]}')

    run_id = f'live-open-{uuid.uuid4().hex[:12]}'
    artifact = {
        'contract': records.CONTRACT,
        'ref': ref,
        'source_pin': pin,
        'extractor': subagent_model,
        'layer': 'open',
        'variant': layer_open.STAGE_VARIANT,
        'prompt_version': layer_open.PROMPT_VERSION,
        'extraction_run': run_id,
        'instruction_sha256': pkt_meta['instruction_sha256'],
        'flags': checked['flags'],
        'coverage_gaps': raw_parsed.get('coverage_gaps') or '',
        'refused': all_refused,
        'review': None,
        'records': kept,
    }
    artifact = records.apply_graphability(artifact, messages)
    _write_json(layer_dir / 'messages.json', messages)
    _write_json(layer_dir / 'records.model.json', raw_parsed)
    _write_json(layer_dir / 'accepted.json', artifact)
    if all_refused:
        review_queue.from_refused(layer_dir / 'accepted.json')

    return {
        'layer': 'open',
        'raw': len(raw_list) + len(extra_span_refused or []),
        'accepted': len(artifact['records']),
        'span_refused': len(all_span_refused),
        'rejected': len(val_refused),
        'path': str(layer_dir / 'accepted.json'),
    }


def _project_combined(
    combined_path: Path,
    ref: str,
    group: str,
    profile: str,
    run_dir: Path,
    *,
    snapshot_path: Path | None = None,
    scrubbed_source_path: Path | None = None,
    source_selection: str | None = None,
    identity_context: str = 'legacy',
    source_manifest_path: Path | None = None,
) -> dict:
    """Invoke wary.graph.projector --records cleanly (CPU Nomic under local profile; API under api profile)."""
    from wary.graph import judge_identity, records

    mode = judge_identity.validate_context_mode(identity_context)
    records.dev_group(group)
    env = dict(os.environ)  # inherit the destination already checked by cmd_commit
    env['WARY_STATE_ROOT'] = str(_state_root())
    if snapshot_path is not None and snapshot_path.is_file():
        env['WARY_SOURCE_SNAPSHOT'] = str(snapshot_path)
    if source_selection == 'personal' or not env.get('WARY_LOCAL_SOURCES'):
        env['WARY_LOCAL_SOURCES'] = 'personal'
    registry = owner.env('IDENTITY_REGISTRY')
    if registry:
        env['WARY_IDENTITY_REGISTRY'] = registry
    elif not group.startswith(records.DEV_PREFIX):
        raise ValueError('durable structured writes require an explicit WARY_IDENTITY_REGISTRY')
    code_root = str(owner.CODE_ROOT)
    existing_pp = env.get('PYTHONPATH', '')
    if code_root not in existing_pp.split(os.pathsep):
        env['PYTHONPATH'] = f'{code_root}{os.pathsep}{existing_pp}' if existing_pp else code_root

    py = owner.resolve_python('WARY_GRAPHITI_PYTHON')
    cmd = [
        py, '-m', 'wary.graph.projector',
        '--profile', profile,
        '--group', group,
        '--allow-load',
        '--ref', ref,
        '--records', str(combined_path),
    ]
    if mode != judge_identity.LEGACY_CONTEXT:
        cmd += ['--identity-context', mode]
        if source_manifest_path is not None and Path(source_manifest_path).is_file():
            cmd += ['--source-manifest', str(source_manifest_path)]
    if scrubbed_source_path is not None and scrubbed_source_path.is_file():
        cmd += ['--scrubbed-source', str(scrubbed_source_path)]
    if profile != 'local' and env.get('WARY_CONCURRENT_BUDGET') != '1':
        cmd += ['--ledger', str(run_dir / 'embed-budget.jsonl'), '--dollars', '0.10', '--calls', '50']

    proc = subprocess.run(cmd, cwd=code_root, env=env, capture_output=True, text=True, encoding='utf-8', errors='replace')
    parsed_lines = []
    for line in proc.stdout.splitlines():
        s = line.strip()
        if s.startswith('{') and s.endswith('}'):
            try:
                parsed_lines.append(json.loads(s))
            except json.JSONDecodeError:
                pass
    committed = next((row for row in parsed_lines if row.get('status') == 'records_committed'), None)
    if proc.returncode != 0 or committed is None:
        detail = (proc.stderr or proc.stdout).strip()[-800:]
        hint = ''
        if profile == 'local' and 'separate database/index' in detail:
            hint = (
                ' Hint: for the first write to a fresh empty local Neo4j database sharing NEO4J_URI, '
                'set WARY_LOCAL_ALLOW_EMPTY_REBUILD=1.'
            )
        raise RuntimeError(f'projector failed (exit {proc.returncode}): {detail}{hint}')
    return committed


def cmd_commit(args) -> int:
    owner.load_env_defaults()
    run_dir = _resolve_run_dir(args.run)
    manifest_path = run_dir / 'live-manifest.json'
    if not manifest_path.is_file():
        raise FileNotFoundError(f'Missing live-manifest.json in {run_dir}; run wary ingest-live prepare first')
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    group = args.group or manifest['group']
    profile = args.profile or manifest.get('profile') or 'local'
    unchanged = manifest.get('status') == 'unchanged'
    scoped = unchanged or manifest.get('mode') == 'grown'
    if scoped and group != manifest['group']:
        raise ValueError('Incremental capture belongs to a different graph group; rerun prepare for this destination')
    # An unchanged receipt claims coverage. A validation-only grown capture just verifies its saved packet.
    needs_target = unchanged or not args.no_project
    if scoped and needs_target and not manifest.get('target_id'):
        raise ValueError('Incremental capture lacks a Neo4j target pin; rerun prepare for this destination')
    with _graph_env(profile, group, resolve_target=needs_target) as target_id:
        if scoped and needs_target and target_id != manifest['target_id']:
            raise ValueError('Incremental capture belongs to a different Neo4j target; rerun prepare for this destination')
        return _commit_prepared(args, run_dir, manifest, group, profile, target_id)


def _commit_prepared(args, run_dir, manifest, group, profile, target_id) -> int:
    if manifest.get('status') == 'unchanged':
        print(json.dumps({'status': 'unchanged', 'ref': manifest['ref'], 'group': group,
                          'target_id': target_id, 'projected': False}, ensure_ascii=False, indent=2))
        return 0

    from wary.extract import combine_layers
    from wary.extract import increment
    from wary.extract import layer_open
    from wary.extract import prepare as prep
    from wary.graph import records

    ref = manifest['ref']
    source_name = manifest['source_name']
    messages_path = Path(manifest['messages_path'])
    messages = json.loads(messages_path.read_text(encoding='utf-8'))
    pin = prep.prepared_pin(messages_path, ref, messages)
    if pin != manifest['source_pin']:
        raise ValueError('Prepared messages pin disagrees with live-manifest.json; rerun prepare')

    outputs_dir = Path(args.outputs).resolve() if args.outputs else (run_dir / 'outputs')
    window_refused_by_lens = verify_window_completion(manifest, outputs_dir) if manifest.get('packet_windows') else {}
    lenses = list(manifest['lenses'])
    missing = [lens for lens in lenses if not (outputs_dir / f'{lens}.json').is_file()]
    if missing:
        raise FileNotFoundError(f'Missing subagent output file(s) in {outputs_dir}: {", ".join(missing)}')

    lens_models = dict(pair.split('=', 1) for pair in getattr(args, 'lens_model', []))
    if set(lens_models) - set(lenses):
        raise ValueError('model override names an unprepared lens')
    layer_summaries = {}
    for lens in lenses:
        subagent_model = lens_models.get(lens) or args.model or 'live-subagent'
        if (manifest['packets'][lens].get('empty_owner_floor')
                and (run_dir / 'packets' / lens / 'nightly-empty-owner-floor').exists()):
            subagent_model = 'rule:no-owner-evidence'
        pkt_meta = manifest['packets'].get(lens) or {}
        list_key = pkt_meta.get('list_key', 'records')
        raw_parsed = _load_json_output(outputs_dir / f'{lens}.json', list_key=list_key)
        extra_refused = window_refused_by_lens.get(lens) or []
        if lens in ('governing', 'principles'):
            layer_summaries[lens] = _accept_contract_layer(
                lens, run_dir, manifest, messages, raw_parsed, subagent_model,
                extra_span_refused=extra_refused)
        elif lens == 'standing':
            layer_summaries[lens] = _accept_standing_layer(
                run_dir, manifest, messages, raw_parsed, subagent_model,
                extra_span_refused=extra_refused)
        elif lens == 'open':
            layer_summaries[lens] = _accept_open_layer(
                run_dir, manifest, messages, raw_parsed, subagent_model,
                extra_span_refused=extra_refused)
        else:
            from wary.extract import lenses as shared_lenses
            from wary.graph import review_queue
            spec = shared_lenses.registered_lens_specs().get(lens)
            if spec is None:
                raise ValueError(f'Unsupported lens at commit: {lens}')
            accepted, refused = shared_lenses.materialize_lens_output(lens, raw_parsed, messages)
            accepted = shared_lenses._dedupe_lens_records(lens, accepted)
            all_refused = list(extra_refused) + refused
            lens_dir = run_dir / lens / source_name
            lens_dir.mkdir(parents=True, exist_ok=True)
            artifact = {
                'contract': records.CONTRACT,
                'ref': ref,
                'source_pin': pin,
                'extractor': subagent_model,
                'layer': lens,
                'prompt_version': spec.prompt_version,
                'wording_reviewed': spec.wording_reviewed,
                'extraction_run': f'live-{lens}-{uuid.uuid4().hex[:12]}',
                'instruction_sha256': pkt_meta.get('instruction_sha256', ''),
                'refused': all_refused,
                'records': accepted,
            }
            artifact = records.apply_graphability(artifact, messages, group=group)
            checked_lens = records.validate({'records': artifact['records'], 'coverage_gaps': ''}, messages)
            if checked_lens['problems']:
                raise ValueError(f'{ref}: {lens} lens records failed validation: {checked_lens["problems"]}')
            if lens == 'project':
                artifact['project_segments'] = shared_lenses.segment_conversation_projects(artifact['records'])
            _write_json(lens_dir / 'messages.json', messages)
            _write_json(lens_dir / 'records.model.json', raw_parsed)
            _write_json(lens_dir / 'accepted.json', artifact)
            if artifact.get('refused'):
                review_queue.from_refused(lens_dir / 'accepted.json')
            summary = {
                'layer': lens,
                'raw': len(raw_parsed.get(spec.list_key) or []) + len(extra_refused),
                'accepted': len(artifact['records']),
                'refused': len(artifact.get('refused') or []),
                'path': str(lens_dir / 'accepted.json'),
            }
            if lens == 'project':
                summary['project_segment_count'] = len(artifact['project_segments'])
                summary['project_segments'] = artifact['project_segments']
            layer_summaries[lens] = summary

    combined_dir = run_dir / 'combined'
    standing_dir = (run_dir / 'standing') if 'standing' in lenses else None
    import io
    import contextlib
    with contextlib.redirect_stdout(io.StringIO()):
        combine_layers.main(
            combined_dir,
            run_dir / 'principles',
            run_dir / 'governing',
            source_name=source_name,
            standing_dir=standing_dir,
        )
    combined_path = combined_dir / source_name / 'accepted.json'

    if 'open' in lenses:
        with contextlib.redirect_stdout(io.StringIO()):
            layer_open.merge(combined_path, run_dir / 'open' / source_name / 'accepted.json', messages_path)

    # Merge any opted-in clean-room lenses (`deliverable`, `world`, `project`, `state`) into the combined artifact so they
    # validate and project through the exact same `records.validate` / `identity.py` / `projector.py` seam,
    # keeping `combined['layers']` as a dict[str, str] for resolve_pending.py compatibility.
    extra_lenses = [lens for lens in lenses if lens not in CORE_LENSES]
    if extra_lenses:
        from wary.extract import lenses as shared_lenses
        lens_paths = {lens: run_dir / lens / source_name / 'accepted.json' for lens in extra_lenses}
        shared_lenses.merge_into_combined(combined_path, lens_paths, messages_path=messages_path)

    dropped_prior = 0
    if manifest.get('mode') == 'grown' and manifest.get('new_messages'):
        combined_doc = json.loads(combined_path.read_text(encoding='utf-8'))
        restricted, dropped = increment.restrict(combined_doc, manifest['new_messages'])
        dropped_prior = len(dropped)
        if dropped:
            _write_json(combined_path.with_name('incremental-dropped.json'), dropped)
        _write_json(combined_path, restricted)

    final_doc = json.loads(combined_path.read_text(encoding='utf-8'))
    checked = records.validate({'records': final_doc['records'], 'coverage_gaps': ''}, messages)
    if checked['problems']:
        raise ValueError(f'{ref}: combined artifact failed final validation: {checked["problems"]}')

    scrub_meta = manifest.get('scrub') or {}
    scrubbed_source_path = (
        Path(scrub_meta['scrubbed_source_path']) if scrub_meta.get('scrubbed_source_path') else None
    )
    if scrub_meta.get('flagged'):
        from wary.graph import projector as loader
        from wary.intake import scrub
        screen_list = scrub.ScreenList.load()
        screen_list.require_active_rules(allow_empty=manifest.get('screen_override') == 'no_screen_rules')
        source_meta = {
            'ref': ref,
            'kind': (manifest.get('admission') or {}).get('kind', ''),
            'messages_total': manifest.get('messages_total'),
        }
        review_path = outputs_dir / 'scrub_review.json'
        orig_messages = _load_orig_messages_for_post_check(loader, manifest, prep, manifest.get('messages_total') or len(messages))
        if review_path.is_file():
            review_doc = json.loads(review_path.read_text(encoding='utf-8'))
            final_doc = scrub.apply_post_check(
                final_doc, review_doc, messages, screen_list, orig_messages=orig_messages,
            )
        elif getattr(args, 'deterministic_scrub_only', False):
            review_doc = scrub.deterministic_post_check(
                final_doc, messages, screen_list, orig_messages=orig_messages, source_meta=source_meta,
            )
            review_doc = scrub.sanitize_review_doc(review_doc, screen_list)
            _write_json(review_path, review_doc)
            final_doc = scrub.apply_post_check(
                final_doc, review_doc, messages, screen_list, orig_messages=orig_messages,
            )
        elif getattr(args, 'auto_scrub_review', False):
            final_doc, review_doc = scrub.review_extracted_records(
                final_doc, messages, screen_list,
                orig_messages=orig_messages,
                send_cloud=bool(getattr(args, 'send_cloud', False)),
                source_meta=source_meta, scrub_meta=scrub_meta,
            )
            review_doc = scrub.sanitize_review_doc(review_doc, screen_list)
            _write_json(review_path, review_doc)
        else:
            prompt_text, post_schema = scrub.build_post_check_packet(
                final_doc, messages, source_meta=source_meta, scrub_meta=scrub_meta, screen_list=screen_list,
            )
            sr_dir = run_dir / 'packets' / 'scrub_review'
            sr_dir.mkdir(parents=True, exist_ok=True)
            (sr_dir / 'prompt.txt').write_text(prompt_text, encoding='utf-8')
            _write_json(sr_dir / 'schema.json', post_schema)
            _write_json(outputs_dir / 'scrub-candidate.json', final_doc)
            pending_out = {
                'contract': 'wary-live-ingest-v1',
                'status': 'scrub_review_required',
                'ref': ref,
                'group': group,
                'run_dir': str(run_dir),
                'scrub_review_packet': {
                    'prompt_path': str(sr_dir / 'prompt.txt'),
                    'schema_path': str(sr_dir / 'schema.json'),
                    'output_path': str(review_path),
                    'candidate_records': len(final_doc['records']),
                },
                'retry_commit_command': (
                    f'wary ingest-live commit --run "{run_dir}" --group "{group}" --profile {profile}'
                    + (
                        f' --identity-context {args.identity_context}'
                        if getattr(args, 'identity_context', 'legacy') != 'legacy'
                        else ''
                    )
                ),
            }
            print(json.dumps(pending_out, ensure_ascii=False, indent=2))
            return 2

        _write_json(combined_path, final_doc)
        rechecked = records.validate(
            {'records': final_doc['records'], 'coverage_gaps': '', 'scrubbed': True}, messages,
        )
        if rechecked['problems']:
            raise ValueError(f'{ref}: Stage-4 scrubbed artifact failed validation: {rechecked["problems"]}')

    raw_snap = manifest.get('source_snapshot_path')
    snapshot_path = Path(raw_snap) if raw_snap else None
    projection = None
    if not args.no_project:
        projection = _project_combined(
            combined_path,
            ref,
            group,
            profile,
            run_dir,
            snapshot_path=snapshot_path,
            scrubbed_source_path=scrubbed_source_path,
            source_selection=manifest.get('source_selection'),
            identity_context=getattr(args, 'identity_context', 'legacy'),
            source_manifest_path=run_dir / 'live-manifest.json',
        )

    result = {
        'contract': 'wary-live-ingest-v1',
        'status': 'committed' if projection is not None else 'validated_only',
        'committed_at': datetime.now(timezone.utc).isoformat(),
        'ref': ref,
        'group': group,
        'profile': profile,
        'target_id': target_id if target_id is not None else manifest.get('target_id'),
        'mode': manifest.get('mode'),
        'combined_path': str(combined_path),
        'combined_records': len(final_doc['records']),
        'incremental_dropped_prior': dropped_prior,
        'layers': layer_summaries,
        **({
            'scrub_report': final_doc.get('scrub_report'),
            'session_note': final_doc.get('session_note'),
        } if final_doc.get('scrubbed') else {}),
        'projection': projection,
    }
    _write_json(run_dir / 'live-commit.json', result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _unique_proof_dir(run_root: Path, source_name: str) -> Path:
    candidate = run_root / source_name
    if not candidate.exists():
        return candidate
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    return run_root / f'{source_name}-{stamp}-{uuid.uuid4().hex[:6]}'


def _nightly_admission_pending_payload() -> dict | None:
    from wary.intake import holds
    gate = holds.caller_nightly_gate()
    if gate is not None and not gate.get('allowed'):
        return {
            'contract': 'wary-nightly-admission-pending-v1',
            'status': 'pending',
            'not_sent': True,
            'error_type': 'NightlyGateClosed',
            'nightly_gate': gate,
            'nonce': os.environ.get('WARY_NIGHTLY_ADMISSION_NONCE'),
            'script': 'wary.extract.live_ingest:verify-unchanged',
        }
    return None


def cmd_verify_unchanged(args) -> int:
    """Verify a batch of candidate unchanged refs in one process with a single Neo4j episode fetch."""
    owner.load_env_defaults()
    refs_path = Path(args.refs_file).resolve()
    refs = list(dict.fromkeys(
        line.strip() for line in refs_path.read_text(encoding='utf-8-sig').splitlines() if line.strip()
    ))
    if not refs:
        return 0
    if args.check_nightly_admission:
        pending = _nightly_admission_pending_payload()
        if pending is not None:
            print(json.dumps(pending), flush=True)
            return 75
    if not owner.env('LOCAL_SOURCES'):
        os.environ['WARY_LOCAL_SOURCES'] = 'personal'
    from wary.extract import increment, runtime_profile
    from wary.extract import prepare as prep
    from wary.graph import projection_target, projector as loader, records
    from wary.intake.case_studies import extraction_worker_request

    runtime_profile.configure(args.profile)
    group = args.group or owner.default_group()
    run_root = Path(args.run_root).resolve()
    run_root.mkdir(parents=True, exist_ok=True)
    cut = owner.env('CUT')

    with _graph_env(args.profile, group) as target_id:
        projection_target.check(records.record_path(group).parent, owner.neo4j_settings())

        async def _run_batch() -> int:
            drv = await loader.readonly_driver()
            try:
                episode_index = await increment.fetch_published_episode_index(drv, group)
            finally:
                await drv.close()

            screen_list = loader.scrub.ScreenList.load()
            screen_list.require_active_rules()
            wanted_refs = set(refs)
            seen_refs: set[str] = set()

            # Stream sources one at a time in a single walk so multi-MB raw payloads never accumulate in RAM
            # and nightly admission closure stops work immediately without waiting for a full corpus buffer.
            for item in loader.sources(refs=wanted_refs):
                ref = item.get('ref')
                if not ref or ref not in wanted_refs or ref in seen_refs:
                    continue
                if args.check_nightly_admission:
                    pending = _nightly_admission_pending_payload()
                    if pending is not None:
                        print(json.dumps(pending), flush=True)
                        return 75
                seen_refs.add(ref)
                try:
                    if 'source_error' in item:
                        raise RuntimeError(f'{ref}: unavailable source ({item["source_error"]})')
                    gate_fn = prep.gate
                    gate_is_default = (
                        getattr(gate_fn, '__module__', '') == 'wary.extract.prepare'
                        and getattr(gate_fn, '__qualname__', '') == 'gate'
                    )
                    is_scrubbed = False
                    prepared_doc = None
                    try:
                        if gate_is_default:
                            prepared_doc = prep.prepare_source(
                                loader, item, screen_list=screen_list,
                                allow_scrubbed=not bool(getattr(args, 'strict_scrub', False)),
                            )
                            is_scrubbed = prepared_doc['scrubbed']
                        else:
                            gate_fn(loader, item, screen_list=screen_list)
                    except prep.ScrubFlagged as exc:
                        receipt = {
                            'status': 'excluded',
                            'ref': ref,
                            'reason': 'scrub_flagged',
                            'error_type': 'ScrubFlagged',
                            'cut': cut,
                            'message': str(exc),
                        }
                        print(json.dumps({'status': 'excluded', 'ref': ref, 'prepare_receipt': receipt}), flush=True)
                        continue

                    full_messages = prepared_doc['raw_messages'] if prepared_doc is not None else prep.parse(item)
                    if ref.startswith('antigravity:'):
                        first_user = next((m['text'] for m in full_messages if m['role'] == 'user'), '')
                        if extraction_worker_request(first_user):
                            receipt = {'status': 'excluded', 'ref': ref, 'reason': 'extraction worker'}
                            print(json.dumps({'status': 'excluded', 'ref': ref, 'prepare_receipt': receipt}), flush=True)
                            continue

                    result = await increment.known(
                        group, ref, None, new_only=True, item=item,
                        episode_index=episode_index, check_target=False,
                    )
                    plan_doc = result['_plan']
                    mode = plan_doc['mode']
                    if mode not in ('new', 'grown', 'unchanged'):
                        raise ValueError(f'{ref}: cannot prove an unprocessed suffix ({mode})')
                    if mode != 'unchanged':
                        print(json.dumps({
                            'status': 'needs_prepare',
                            'ref': ref,
                            'mode': mode,
                            'new_messages': len(plan_doc.get('new') or []),
                        }), flush=True)
                        continue

                    source_name = _safe_name(ref)
                    run_dir = _unique_proof_dir(run_root, source_name)
                    claim, created = _claim_prepare_run(run_dir)
                    try:
                        if is_scrubbed and prepared_doc is not None:
                            _write_scrubbed_source(
                                run_dir, item, prepared_doc['raw_messages'], prepared_doc['messages'], prep,
                            )
                        else:
                            snapshot_bytes, snapshot_suffix = _capture_snapshot_bytes(item)
                            _write_verified_snapshot(run_dir, source_name, snapshot_bytes, snapshot_suffix, item['source_sha256'])
                        plan_path = increment.path(run_dir, ref)
                        plan_path.parent.mkdir(parents=True, exist_ok=True)
                        plan_path.write_text(json.dumps(plan_doc, indent=1, ensure_ascii=False), encoding='utf-8')
                        manifest = {
                            'contract': 'wary-live-ingest-v1',
                            'status': 'unchanged',
                            'ref': ref,
                            'source_name': source_name,
                            'group': group,
                            'target_id': target_id,
                            'profile': args.profile,
                            'run_dir': str(run_dir),
                            'mode': 'unchanged',
                            'reason': plan_doc.get('reason'),
                            'messages_total': len(full_messages),
                            'new_messages': [],
                            'lenses': [],
                            'packets': {},
                            'screen_policy': screen_list.effective_policy(),
                        }
                        _write_json(run_dir / 'live-manifest.json', manifest)
                    finally:
                        if claim.exists() and list(claim.parent.iterdir()) == [claim]:
                            claim.unlink()
                            if created:
                                try:
                                    claim.parent.rmdir()
                                except OSError:
                                    pass
                    print(json.dumps({
                        'status': 'unchanged',
                        'ref': ref,
                        'run': str(run_dir),
                        'prepare_receipt': manifest,
                    }), flush=True)
                except Exception as exc:  # noqa: BLE001
                    print(json.dumps({
                        'status': 'error',
                        'ref': ref,
                        'error_type': type(exc).__name__,
                        'message': str(exc),
                    }), flush=True)

            for ref in refs:
                if ref not in seen_refs:
                    print(json.dumps({
                        'status': 'error',
                        'ref': ref,
                        'error_type': 'RuntimeError',
                        'message': f'{ref} is not in the admitted source selection',
                    }), flush=True)
            return 0

        return asyncio.run(_run_batch())


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog='wary ingest-live', description=__doc__)
    sub = p.add_subparsers(dest='cmd', required=True)

    prep_p = sub.add_parser('prepare', help='Admit/screen source, check increment, and build fresh-subagent lens packets')
    prep_p.add_argument('--ref', help='Already-admitted source ref (or explicit ref when using --kind/--path)')
    prep_p.add_argument('--kind', choices=('codex', 'claude-code', 'antigravity', 'chat-export', 'chatgpt-export', 'claude-export', 'gemini-cli'))
    prep_p.add_argument('--path', help='Path to native session or export file')
    prep_p.add_argument('--conversation-id', help='Conversation ID within a ChatGPT/Claude conversations.json export')
    prep_p.add_argument('--approve', action='store_true', help='Explicitly admit exact bytes if not yet admitted')
    prep_p.add_argument('--no-screen-rules', action='store_true',
                        help='Explicitly confirm capture with zero active screening rules (recorded in manifest)')
    prep_p.add_argument('--group', help='Target graph group for incremental check and commit')
    prep_p.add_argument('--profile', choices=('local', 'api'), default=owner.default_profile())
    prep_p.add_argument('--lenses', help=f'Comma-separated lenses (default: {",".join(DEFAULT_LENSES)})')
    prep_p.add_argument('--known-project', action='append', dest='known_projects', help='Optional canonical project name shown to the project lens (repeatable)')
    prep_p.add_argument('--run', help='New capture directory; existing prepared runs are retained (default under owner.ROOT/data/runs/live/)')
    prep_p.add_argument('--no-graph', action='store_true', help='Skip Neo4j incremental check (treat as new)')
    prep_p.add_argument('--new-only', action='store_true', help='Require graph verification and omit earlier messages and records from extraction packets')
    prep_p.add_argument('--window-chars', type=int, help='Opt into pinned private whole-message lens windows; not a token-fit claim')
    prep_p.add_argument('--strict-scrub', action='store_true', help='Refuse Scrub-flagged sources with ScrubFlagged instead of anonymized extraction')

    com_p = sub.add_parser('commit', help='Validate subagent lens outputs, combine, and project to Neo4j')
    com_p.add_argument('--run', required=True, help='Run directory created by prepare')
    com_p.add_argument('--outputs', help='Directory holding <lens>.json files (default: <run>/outputs)')
    com_p.add_argument('--group', help='Target graph group (default: group recorded by prepare)')
    com_p.add_argument('--profile', choices=('local', 'api'), help='Projection profile (default: profile recorded by prepare)')
    com_p.add_argument('--model', default='live-subagent', help='Provenance label for the subagent model that extracted the outputs')
    com_p.add_argument('--lens-model', action='append', default=[], metavar='LENS=MODEL', help='Per-lens extraction provenance')
    com_p.add_argument('--no-project', action='store_true', help='Validate, accept, and combine only; skip Neo4j projection')
    com_p.add_argument('--auto-scrub-review', action='store_true', help='Run Stage-4 post-check automatically using configured Scrub model endpoint')
    com_p.add_argument('--deterministic-scrub-only', action='store_true', help='Run deterministic Stage-4 post-check and generic note synthesis with no LLM call')
    com_p.add_argument('--send-cloud', action='store_true', help='Authorize configured cloud Scrub model for Stage-4 review under API profile')
    com_p.add_argument('--identity-context', choices=('legacy', 'complete-conversation'), default='legacy',
                       help='Identity judgment context mode forwarded to projector --records (default: legacy)')

    batch_p = sub.add_parser('verify-unchanged', help='Verify a batch of unchanged candidate refs in one process against Neo4j')
    batch_p.add_argument('--refs-file', required=True, help='UTF-8 file containing one source ref per line')
    batch_p.add_argument('--group', help='Target graph group for incremental verification')
    batch_p.add_argument('--profile', choices=('local', 'api'), default=owner.default_profile())
    batch_p.add_argument('--run-root', required=True, help='Directory where per-ref unchanged proof directories are written')
    batch_p.add_argument('--check-nightly-admission', action='store_true', help='Check caller nightly gate before starting and per ref')
    batch_p.add_argument('--strict-scrub', action='store_true', help='Exclude Scrub-flagged sources instead of verifying anonymized coverage')
    return p


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, 'reconfigure') and (getattr(sys.stdout, 'encoding', '') or '').lower().replace('_', '').replace('-', '') != 'utf8':
        sys.stdout.reconfigure(encoding='utf-8', errors=getattr(sys.stdout, 'errors', None))
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == 'prepare':
            return cmd_prepare(args)
        if args.cmd == 'commit':
            return cmd_commit(args)
        return cmd_verify_unchanged(args)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({'status': 'error', 'error_type': type(exc).__name__, 'message': str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
