"""Judge the same-claim pairs a projection is waiting on, and record the verdicts in the identity registry.

    python -I wary/graph/resolve_pending.py ACCEPTED.json [ACCEPTED.json ...]

For each artifact: read its source's prepared messages (falling back to D/messages/ if older), assign identity
against the source's registry, judge every pending pair (judge_identity.py: wary-same-claim-1), and append one
'judgment' row per pair. Re-run until nothing is pending; then projector --records can project. Reuses
request-verified, receipt-backed partial results before recomputing pending pairs. Writes the configured identity
registry, the judgment run directory and a small unfinished-batch pointer beside the accepted artifact; no
graph/model effects occur while importing those saved decisions.

Opt-in `--identity-context complete-conversation` (default: `legacy`) binds each candidate comparison to the
complete admitted conversation via canonical UTF-8 capsules without altering legacy wire, signatures, or rows.
"""
from argparse import ArgumentParser, Namespace
import contextlib
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner

ROOT = owner.ROOT
from wary.graph import identity
from wary.graph import judge_identity as judge

D = judge.RUNS


def _write_utf8(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', encoding='utf-8', newline='\n') as stream:
        stream.write(text)


def selected_model():
    selection = judge.owner.env('IDENTITY_MODEL')
    if selection:
        return selection
    return 'local' if judge.api_billing.local_enabled() else 'cloud'


def messages(ref, art=None):
    # A combined artifact names its layer runs, whose messages.json is the cut exactly as extraction and projection
    # number it (2026-10-23, batch runner); older artifacts fall back to the night-of-2026-10-22 export.
    for layer in ((art or {}).get('layers') or {}).values():
        # The run's stage-neutral copy (<run>/messages/<source>.json, wary/extract/prepare.py) first; a layer prepared before it
        # existed has only its own messages.json.
        run_layer = ROOT / Path(layer).parent
        found = run_layer.parents[1] / 'messages' / f'{run_layer.name}.json'
        if not found.exists():
            found = run_layer / 'messages.json'
        if found.exists():
            return {int(m['n']): m for m in json.loads(found.read_text(encoding='utf-8'))}
    name = ref.replace(':', '_').replace('/', '_')
    rows = json.loads((D / 'messages' / f'{name}.json').read_text(encoding='utf-8'))['messages']
    return {int(m['n']): m for m in rows}


def _try_prepared_messages(ref: str, art: dict) -> dict[int, dict] | None:
    try:
        return messages(ref, art)
    except OSError:
        return None


def _manifest_ref(entry: dict) -> str | None:
    raw = entry.get('ref') if 'ref' in entry else entry.get('source_ref')
    return raw if isinstance(raw, str) and raw.strip() else None


def load_source_manifests(source_manifest) -> dict[str, dict]:
    """Load one or more owning source-manifest / descriptor files (or dicts) keyed by source ref."""
    if source_manifest is None:
        return {}
    if isinstance(source_manifest, dict):
        direct_ref = _manifest_ref(source_manifest)
        if direct_ref is not None:
            return {direct_ref: dict(source_manifest, ref=direct_ref)}
        if 'sources' in source_manifest and isinstance(source_manifest['sources'], dict):
            return {k: dict(v, ref=k) for k, v in source_manifest['sources'].items()}
        return {k: dict(v, ref=k) for k, v in source_manifest.items()}
    items = [source_manifest] if isinstance(source_manifest, (str, Path)) else list(source_manifest)
    out: dict[str, dict] = {}
    for entry_path in items:
        path = Path(entry_path)
        doc = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(doc, dict):
            raise ValueError(f'Source manifest must be a JSON object: {path}')
        if isinstance(doc.get('sources'), dict):
            for ref, entry in doc['sources'].items():
                if not isinstance(entry, dict):
                    raise ValueError(f'Source manifest entry for {ref!r} must be an object: {path}')
                entry_ref = _manifest_ref(entry)
                if entry_ref is not None and entry_ref != ref:
                    raise ValueError(f'Source manifest ref mismatch for {ref!r}: {path}')
                normalized = dict(entry, ref=ref)
                if ref in out and out[ref] != normalized:
                    raise ValueError(f'Conflicting source manifest entries for {ref!r}')
                out[ref] = normalized
        else:
            ref = _manifest_ref(doc)
            if ref is None:
                raise ValueError(f'Source manifest lacks ref or sources map: {path}')
            normalized = dict(doc, ref=ref)
            if ref in out and out[ref] != normalized:
                raise ValueError(f'Conflicting source manifest entries for {ref!r}')
            out[ref] = normalized
    return out


def verify_owning_manifest(ref: str, art: dict, pin: dict, manifest_entry: dict | None) -> tuple[Path | None, str | None]:
    """Validate owning manifest metadata and return (verified_snapshot_path, source_selection)."""
    if manifest_entry is None:
        return None, None
    if manifest_entry.get('ref') != ref:
        raise RuntimeError(f"Owning source manifest ref {manifest_entry.get('ref')!r} disagrees with {ref!r}")
    if manifest_entry.get('source_sha256') and manifest_entry['source_sha256'] != pin.get('source_sha256'):
        raise RuntimeError(f'{ref}: owning source manifest source_sha256 disagrees with accepted source_pin')
    manifest_pin = manifest_entry.get('source_pin')
    if isinstance(manifest_pin, dict):
        for field in ('ref', 'source_sha256', 'native_session_id', 'dialogue_sha256', 'coverage', 'coverage_sha256'):
            if field in manifest_pin and field in pin and manifest_pin[field] != pin[field]:
                raise RuntimeError(f'{ref}: owning source manifest source_pin.{field} disagrees with accepted artifact')
    snapshot_path = None
    raw_snap = manifest_entry.get('source_snapshot_path')
    if raw_snap:
        snap = Path(raw_snap)
        if not snap.is_file():
            raise RuntimeError(f'{ref}: owning source snapshot is missing: {snap}')
        snap_sha = hashlib.sha256(snap.read_bytes()).hexdigest()
        if snap_sha != pin.get('source_sha256'):
            raise RuntimeError(f'{ref}: owning source snapshot bytes differ from pinned source_sha256')
        snapshot_path = snap
    selection = manifest_entry.get('source_selection')
    if selection is not None and (not isinstance(selection, str) or not selection.strip()):
        raise RuntimeError(f'{ref}: invalid source_selection in owning source manifest')
    return snapshot_path, selection


@contextlib.contextmanager
def _scoped_source_env(*, snapshot_path: Path | None, source_selection: str | None):
    """Temporarily bind only the verified owning snapshot/selection while reopening admitted sources."""
    prior_snap = os.environ.get('WARY_SOURCE_SNAPSHOT')
    prior_sel = os.environ.get('WARY_LOCAL_SOURCES')
    try:
        if snapshot_path is not None:
            os.environ['WARY_SOURCE_SNAPSHOT'] = str(snapshot_path)
        else:
            os.environ.pop('WARY_SOURCE_SNAPSHOT', None)
        if source_selection:
            os.environ['WARY_LOCAL_SOURCES'] = source_selection
        yield
    finally:
        if prior_snap is None:
            os.environ.pop('WARY_SOURCE_SNAPSHOT', None)
        else:
            os.environ['WARY_SOURCE_SNAPSHOT'] = prior_snap
        if prior_sel is None:
            os.environ.pop('WARY_LOCAL_SOURCES', None)
        else:
            os.environ['WARY_LOCAL_SOURCES'] = prior_sel


def load_complete_source_context(
    art: dict,
    *,
    art_path: Path | None = None,
    source_manifest=None,
    screen_list=None,
    item: dict | None = None,
) -> tuple[dict, list[dict]]:
    """Load and verify the complete admitted conversation for one accepted artifact.

    Reuses personal_sources/projector admission, prepare.gate/parse, and records.verify_source_pin.
    Explicitly rejects partial prepared suffixes as full conversation and never treats a snapshot as
    continuing permission without current admission verification.
    """
    from wary.extract import prepare
    from wary.graph import projector, records

    ref = art['ref']
    pin = art.get('source_pin')
    if not isinstance(pin, dict):
        if art_path is not None:
            loaded = records.LoadedArtifact(art)
            loaded.path = Path(art_path).resolve()
            pin = records._legacy_receipt(loaded)
        else:
            raise RuntimeError(f'{ref}: complete-conversation mode requires a verified source_pin on the accepted artifact')

    manifests = load_source_manifests(source_manifest)
    if manifests and ref not in manifests:
        raise RuntimeError(f'{ref}: missing from supplied --source-manifest descriptor')
    manifest_entry = manifests.get(ref)
    snapshot_path, source_selection = verify_owning_manifest(ref, art, pin, manifest_entry)

    if item is None:
        with _scoped_source_env(snapshot_path=snapshot_path, source_selection=source_selection):
            item = projector.source(ref)
    if item is None:
        raise RuntimeError(f'{ref} is not in the currently admitted source selection')
    if item.get('source_error'):
        raise RuntimeError(f"{ref}: source unavailable or withdrawn ({item['source_error']})")
    if item.get('source_excluded'):
        raise RuntimeError(f"{ref}: source excluded ({item['source_excluded']})")
    if item.get('capture_issues'):
        raise RuntimeError(f'{ref}: source capture incomplete')
    if item.get('held_out') or projector.source_review_pending(item):
        raise RuntimeError(f'{ref}: source is held out or pending admission review')
    if item.get('source_sha256') != pin.get('source_sha256'):
        raise RuntimeError(f'{ref}: currently admitted source_sha256 differs from accepted source_pin')

    prepare.gate(projector, item, screen_list=screen_list)
    blocks = item['dialogue'](item['raw'])
    verified_pin = records.verify_source_pin(item, art, blocks)
    full_messages = prepare.parse(item)
    if not full_messages or [m['n'] for m in full_messages] != list(range(1, len(full_messages) + 1)):
        raise RuntimeError(f'{ref}: complete-conversation parse did not yield contiguous 1..N ordinals')
    full_dialogue_sha = prepare.dialogue_sha256(full_messages)
    if verified_pin.get('dialogue_sha256') and full_dialogue_sha != verified_pin['dialogue_sha256']:
        raise RuntimeError(f'{ref}: complete-conversation dialogue digest differs from verified source_pin')

    # If a prepared messages.json exists (including an incremental suffix like 51..74), confirm it is an exact
    # subset of full_messages while NEVER substituting that suffix for the full conversation.
    prepared = _try_prepared_messages(ref, art)
    if prepared is not None:
        by_n = {m['n']: m for m in full_messages}
        for n, pm in prepared.items():
            full_msg = by_n.get(n)
            if full_msg is None or full_msg.get('id') != pm.get('id') or full_msg.get('role') != pm.get('role') or full_msg.get('text') != pm.get('text'):
                raise RuntimeError(f'{ref}: prepared messages disagree with complete admitted conversation at ordinal {n}')

    native_session_id = (
        (item.get('source_admission') or {}).get('native_session_id')
        or item.get('native_conversation_id')
        or verified_pin.get('native_session_id')
        or ref
    )
    source_context = judge.build_source_context(
        ref,
        native_session_id=native_session_id,
        source_sha256=item['source_sha256'],
        dialogue_sha256=full_dialogue_sha,
        messages=full_messages,
    )
    return source_context, full_messages


def build_expected_pairs(
    ref: str,
    new_facts: dict,
    registry: list[dict],
    *,
    accepted_sha256: str,
    source_context: dict,
    model: str,
    settings: dict,
) -> dict[tuple[str, str], dict]:
    """Build pair-specific expected contextual capsules for every candidate of this artifact."""
    prior = identity.known(registry)
    expected: dict[tuple[str, str], dict] = {}
    for key, new_fact in new_facts.items():
        mine = set(new_fact['natives'])
        words = set(identity.plain(new_fact['statement']).split())
        fam = identity.family(new_fact['kind'])
        for old_logical, old_claim in prior.items():
            if identity.family(old_claim['kind']) != fam:
                continue
            if not ((mine & set(old_claim['natives'])) or identity.overlap(words, old_claim['statement']) > 0):
                continue
            pair_core = dict(ref=ref, key=key, old=old_logical, old_claim=old_claim, new=new_fact)
            req_body = judge.request(
                pair_core,
                model,
                context_mode=judge.COMPLETE_CONVERSATION_CONTEXT,
                source_context=source_context,
                settings=settings,
            )
            capsule = judge.build_capsule(
                pair_core,
                req_body,
                context_mode=judge.COMPLETE_CONVERSATION_CONTEXT,
                source_ref=ref,
                accepted_sha256=accepted_sha256,
                source_sha256=source_context['source_sha256'],
                source_context=source_context,
                route=settings['route'],
            )
            expected[(key, old_logical)] = {
                'capsule': capsule,
                'pair': pair_core,
                'pair_identity_sha256': capsule['pair_identity_sha256'],
                'input_fingerprint': capsule['input_fingerprint'],
                'new_signature': identity.signature(new_fact),
            }
    return expected


def _messages_from_source_context(source_context: dict) -> dict[int, dict]:
    return {
        int(m['source_ordinal']): dict(
            n=int(m['source_ordinal']),
            id=m['native_message_id'],
            role=m['role'],
            speaker=m['speaker'],
            at=m['at'],
            text=m['text'],
        )
        for m in source_context['messages']
    }


def pending(
    paths,
    *,
    context_mode: str = judge.LEGACY_CONTEXT,
    model: str | None = None,
    source_manifest=None,
    settings: dict | None = None,
    source_contexts: dict[str, dict] | None = None,
    accepted_digests: dict[str, str] | None = None,
):
    mode = judge.validate_context_mode(context_mode)
    pairs = []
    frozen = settings
    active_model = model
    for p in paths:
        path_obj = Path(p)
        raw_bytes = path_obj.read_bytes()
        art = json.loads(raw_bytes.decode('utf-8'))
        ref = art['ref']
        reg = identity.rows(ref)
        revision = identity.digest(json.dumps(art, sort_keys=True))
        done = next((row for row in identity.assignments(reg) if row['revision'] == revision), None)
        if mode == judge.COMPLETE_CONVERSATION_CONTEXT:
            # Source permission/pin gates still apply even when an already-assigned revision is reused.
            if source_contexts is not None and ref in source_contexts:
                src_ctx = source_contexts[ref]
                judge.validate_source_context(src_ctx, expected_ref=ref)
                msg_map = _messages_from_source_context(src_ctx)
            else:
                src_ctx, full_msgs = load_complete_source_context(
                    art, art_path=path_obj, source_manifest=source_manifest
                )
                msg_map = {int(m['n']): m for m in full_msgs}
            if done is not None:
                print(ref, 'pending pairs', 0)
                continue
            new = identity.facts(art, msg_map)
            if active_model is None:
                active_model = selected_model()
            if frozen is None:
                frozen = judge.freeze_request_settings(active_model)
            acc_sha = (accepted_digests or {}).get(ref) or hashlib.sha256(raw_bytes).hexdigest()
            expected_pairs = build_expected_pairs(
                ref,
                new,
                reg,
                accepted_sha256=acc_sha,
                source_context=src_ctx,
                model=active_model,
                settings=frozen,
            )
            out = identity.assign(ref, new, reg, expected_pairs=expected_pairs)
        else:
            if done is not None:
                print(ref, 'pending pairs', 0)
                continue
            new = identity.facts(art, messages(ref, art))
            out = identity.assign(ref, new, reg)
        prior = identity.known(reg)
        for key, old in out['pending']:
            pairs.append(dict(ref=ref, run=str(p), key=key, new=new[key], old=old, old_claim=prior[old]))
        print(ref, 'pending pairs', len(out['pending']))
    return pairs


def _batch_capsules(
    pairs: list[dict],
    *,
    context_mode: str,
    model: str,
    settings: dict,
    source_contexts: dict[str, dict] | None,
    accepted_by_ref: dict[str, str],
    source_sha_by_ref: dict[str, str | None],
) -> tuple[list[dict], str]:
    mode = judge.validate_context_mode(context_mode)
    capsules = []
    for pair in pairs:
        ref = pair['ref']
        src_ctx = source_contexts[ref] if mode == judge.COMPLETE_CONVERSATION_CONTEXT else None
        src_sha = src_ctx['source_sha256'] if src_ctx is not None else source_sha_by_ref.get(ref)
        req_body = judge.request(pair, model, context_mode=mode, source_context=src_ctx, settings=settings)
        capsule = judge.build_capsule(
            pair,
            req_body,
            context_mode=mode,
            source_ref=ref,
            accepted_sha256=accepted_by_ref[ref],
            source_sha256=src_sha,
            source_context=src_ctx,
            route=settings['route'],
        )
        capsules.append(capsule)
    return capsules, judge.canonical_sha256(capsules)


def _batch_lookup_map(mode: str, pairs: list[dict], capsules: list[dict]) -> dict[str, dict]:
    by_ref: dict[str, dict] = {}
    for pair, cap in zip(pairs, capsules):
        ref = pair['ref']
        sig = identity.signature(pair['new'])
        spec = {
            'key': pair['key'],
            'old': pair['old'],
            'new_signature': sig,
            'statement': pair['new']['statement'],
            'capsule': cap,
        }
        if mode == judge.COMPLETE_CONVERSATION_CONTEXT:
            k = (pair['key'], pair['old'], cap['pair_identity_sha256'], cap['input_fingerprint'])
        else:
            k = (pair['old'], sig)
        by_ref.setdefault(ref, {})[k] = spec
    return by_ref


def _is_batch_judgment_row(row: dict, *, mode: str, batch_keys_by_ref: dict[str, dict]) -> bool:
    if row.get('type') != 'judgment':
        return False
    ref_map = batch_keys_by_ref.get(row.get('ref'))
    if not ref_map:
        return False
    if mode == judge.COMPLETE_CONVERSATION_CONTEXT:
        if 'judge_input' not in row:
            return False
        ji = identity.validate_judge_input(row['judge_input'], row_ref=row.get('ref'))
        if ji['mode'] != judge.COMPLETE_CONVERSATION_CONTEXT:
            return False
        k = (row.get('new_key'), row.get('old'), ji['pair_identity_sha256'], ji['input_fingerprint'])
        spec = ref_map.get(k)
        return bool(
            spec is not None
            and ji == spec['capsule']
            and row.get('new_signature') == spec['new_signature']
            and row.get('new_statement') == spec['statement']
        )
    if 'judge_input' in row:
        identity.validate_judge_input(row['judge_input'], row_ref=row.get('ref'))
        return False
    k = (row.get('old'), row.get('new_signature'))
    spec = ref_map.get(k)
    return bool(
        spec is not None
        and row.get('new_key') == spec['key']
        and row.get('new_statement') == spec['statement']
    )


def _compute_prior_digests(refs: set[str], *, mode: str, pairs: list[dict], capsules: list[dict]) -> tuple[dict[str, str], dict[str, str]]:
    batch_keys_by_ref = _batch_lookup_map(mode, pairs, capsules)
    prior_assignments: dict[str, str] = {}
    prior_prefix: dict[str, str] = {}
    for ref in sorted(refs):
        reg = identity.rows(ref)
        prior_assignments[ref] = judge.canonical_sha256(identity.assignments(reg))
        baseline = [r for r in reg if not _is_batch_judgment_row(r, mode=mode, batch_keys_by_ref=batch_keys_by_ref)]
        prior_prefix[ref] = judge.canonical_sha256(baseline)
    return prior_assignments, prior_prefix


def _verify_unfinished_state(
    state: dict,
    paths_resolved: list[str],
    *,
    context_mode: str,
    model: str,
    pairs: list[dict],
    artifacts_text: dict[str, str],
    raw_artifact_digests: dict[str, str],
    accepted_by_ref: dict[str, str],
    source_sha_by_ref: dict[str, str | None],
    source_contexts: dict[str, dict] | None,
    settings: dict | None = None,
    expected_name: str | None = None,
) -> tuple[list[dict] | None, str | None]:
    """Verify unfinished pointer invariants before any import; holds on mode/source/request/registry drift."""
    state_mode = judge.validate_context_mode(state.get('mode', judge.LEGACY_CONTEXT))
    if state_mode != context_mode:
        raise RuntimeError(
            f'Unfinished identity batch mode ({state_mode}) differs from requested mode ({context_mode}); '
            'retain unfinished pointer for explicit disposition'
        )
    if expected_name is not None and state.get('name') != expected_name:
        raise RuntimeError(
            f"Unfinished identity batch ({state.get('name')}) differs from requested batch ({expected_name}); "
            'retain unfinished pointer for explicit disposition'
        )
    if state.get('artifacts') != artifacts_text:
        raise RuntimeError('Unfinished identity batch belongs to different accepted artifact bytes')
    if 'accepted_sha256' in state and state['accepted_sha256'] != raw_artifact_digests:
        raise RuntimeError('Unfinished identity batch accepted_sha256 differs from current artifact bytes')
    pair_file = D / f"{state['name']}.jsonl"
    if not pair_file.is_file() or identity.digest(pair_file.read_text(encoding='utf-8')) != state.get('pairs_digest'):
        raise RuntimeError('Unfinished identity pair file changed')
    capsules: list[dict] | None = None
    capsules_sha: str | None = None
    if context_mode == judge.COMPLETE_CONVERSATION_CONTEXT or 'capsules' in state:
        active_settings = settings if settings is not None else judge.freeze_request_settings(model)
        capsules, capsules_sha = _batch_capsules(
            pairs,
            context_mode=context_mode,
            model=model,
            settings=active_settings,
            source_contexts=source_contexts,
            accepted_by_ref=accepted_by_ref,
            source_sha_by_ref=source_sha_by_ref,
        )
        if 'capsules' in state:
            if state['capsules'] != capsules or state.get('capsules_sha256') != capsules_sha:
                raise RuntimeError(
                    'Unfinished identity batch request/source/route capsules differ from current rebuilt capsules; '
                    'retain unfinished pointer for explicit disposition'
                )
    if 'prior_assignments_sha256' in state or 'prior_registry_prefix_sha256' in state:
        refs = set(accepted_by_ref)
        cur_assign, cur_prefix = _compute_prior_digests(refs, mode=context_mode, pairs=pairs, capsules=capsules or [])
        if state.get('prior_assignments_sha256') != cur_assign:
            raise RuntimeError('Identity registry assignments changed while unfinished batch was open; retain for review')
        if state.get('prior_registry_prefix_sha256') != cur_prefix:
            raise RuntimeError('Identity registry changed outside this unfinished batch; retain for review')
    return capsules, capsules_sha


def _load_artifacts_and_sources(
    paths_resolved: list[str],
    *,
    context_mode: str,
    source_manifest=None,
    source_contexts: dict[str, dict] | None = None,
    accepted_digests: dict[str, str] | None = None,
):
    artifacts_text: dict[str, str] = {}
    raw_artifact_digests: dict[str, str] = {}
    accepted_by_ref: dict[str, str] = {}
    source_sha_by_ref: dict[str, str | None] = {}
    artifacts_facts: dict[str, dict] = {}
    resolved_contexts: dict[str, dict] | None = {} if context_mode == judge.COMPLETE_CONVERSATION_CONTEXT else None
    for p in paths_resolved:
        path_obj = Path(p)
        raw_bytes = path_obj.read_bytes()
        text_content = path_obj.read_text(encoding='utf-8')
        art = json.loads(raw_bytes.decode('utf-8'))
        ref = art['ref']
        artifacts_text[p] = identity.digest(text_content)
        raw_sha = hashlib.sha256(raw_bytes).hexdigest()
        raw_artifact_digests[p] = raw_sha
        accepted_by_ref[ref] = (accepted_digests or {}).get(ref) or raw_sha
        source_sha_by_ref[ref] = (art.get('source_pin') or {}).get('source_sha256')
        if context_mode == judge.COMPLETE_CONVERSATION_CONTEXT:
            if source_contexts is not None and ref in source_contexts:
                src_ctx = source_contexts[ref]
                judge.validate_source_context(src_ctx, expected_ref=ref)
                msg_map = _messages_from_source_context(src_ctx)
            else:
                src_ctx, full_msgs = load_complete_source_context(
                    art, art_path=path_obj, source_manifest=source_manifest
                )
                msg_map = {int(m['n']): m for m in full_msgs}
            resolved_contexts[ref] = src_ctx
            source_sha_by_ref[ref] = src_ctx['source_sha256']
            artifacts_facts[ref] = identity.facts(art, msg_map)
        else:
            artifacts_facts[ref] = identity.facts(art, messages(ref, art))
    return artifacts_text, raw_artifact_digests, accepted_by_ref, source_sha_by_ref, artifacts_facts, resolved_contexts


def _contextual_known_index(refs: set[str]) -> dict[str, dict[tuple[str, str, str, str], dict]]:
    """Build mode-aware contextual dedupe index keyed by (new_key, old, pair_identity_sha256, input_fingerprint)."""
    known_ctx: dict[str, dict[tuple[str, str, str, str], dict]] = {}
    for ref in refs:
        by_key: dict[tuple[str, str, str, str], dict] = {}
        for row in identity.rows(ref):
            if row.get('type') != 'judgment':
                continue
            if 'judge_input' not in row:
                continue
            ji = identity.validate_judge_input(row['judge_input'], row_ref=row.get('ref'))
            if ji['mode'] != judge.COMPLETE_CONVERSATION_CONTEXT:
                continue
            dedupe_key = (row.get('new_key'), row.get('old'), ji['pair_identity_sha256'], ji['input_fingerprint'])
            existing = by_key.get(dedupe_key)
            if existing is not None and existing['verdict'] != row['verdict']:
                raise identity.IdentityJudgmentConflict(
                    f'Conflicting contextual identity verdicts in registry for {dedupe_key[:2]}'
                )
            by_key[dedupe_key] = row
        known_ctx[ref] = by_key
    return known_ctx


def apply_saved(
    name,
    paths,
    model='cloud',
    *,
    context_mode: str = judge.LEGACY_CONTEXT,
    source_manifest=None,
    settings: dict | None = None,
    source_contexts: dict[str, dict] | None = None,
    accepted_digests: dict[str, str] | None = None,
    state: dict | None = None,
):
    """Apply request-verified, receipt-backed verdicts and surface any retained provider or before-send refusal."""
    mode = judge.validate_context_mode(context_mode)
    paths_resolved = [str(Path(p).resolve()) for p in paths]
    # Check unfinished pointer mode immediately so standalone apply_saved cannot bypass mode-switch holds.
    active_state = state
    if active_state is None and paths_resolved:
        state_path = Path(paths_resolved[0]).with_name('identity-pending.json')
        if state_path.exists():
            candidate = json.loads(state_path.read_text(encoding='utf-8'))
            if not candidate.get('complete'):
                active_state = candidate
    if active_state is not None and not active_state.get('complete'):
        early_mode = judge.validate_context_mode(active_state.get('mode', judge.LEGACY_CONTEXT))
        if early_mode != mode:
            raise RuntimeError(
                f'Unfinished identity batch mode ({early_mode}) differs from requested mode ({mode}); '
                'retain unfinished pointer for explicit disposition'
            )
    pairs = [json.loads(l) for l in (D / f'{name}.jsonl').read_text(encoding='utf-8').splitlines() if l.strip()]
    artifacts_text, raw_artifact_digests, accepted_by_ref, source_sha_by_ref, artifacts_facts, resolved_contexts = (
        _load_artifacts_and_sources(
            paths_resolved,
            context_mode=mode,
            source_manifest=source_manifest,
            source_contexts=source_contexts,
            accepted_digests=accepted_digests,
        )
    )
    frozen_settings = (
        settings if settings is not None else judge.freeze_request_settings(model)
    ) if mode == judge.COMPLETE_CONVERSATION_CONTEXT else settings

    if active_state is not None and not active_state.get('complete'):
        _verify_unfinished_state(
            active_state,
            paths_resolved,
            context_mode=mode,
            model=model,
            pairs=pairs,
            artifacts_text=artifacts_text,
            raw_artifact_digests=raw_artifact_digests,
            accepted_by_ref=accepted_by_ref,
            source_sha_by_ref=source_sha_by_ref,
            source_contexts=resolved_contexts,
            settings=frozen_settings,
            expected_name=name,
        )

    prior_claims = {ref: identity.known(identity.rows(ref)) for ref in artifacts_facts}
    for pair in pairs:
        if artifacts_facts.get(pair['ref'], {}).get(pair['key']) != pair['new']:
            raise RuntimeError('Saved pending identity pairs no longer match the accepted artifact')
        if prior_claims[pair['ref']].get(pair['old']) != pair['old_claim']:
            raise RuntimeError('Saved pending identity pairs no longer match the prior claim')

    expected_capsules = None
    capsules_sha256 = None
    if mode == judge.COMPLETE_CONVERSATION_CONTEXT:
        expected_capsules, capsules_sha256 = _batch_capsules(
            pairs,
            context_mode=mode,
            model=model,
            settings=frozen_settings,
            source_contexts=resolved_contexts,
            accepted_by_ref=accepted_by_ref,
            source_sha_by_ref=source_sha_by_ref,
        )
        for pair, expected_cap in zip(pairs, expected_capsules):
            if '_judge_input' in pair and pair['_judge_input'] != expected_cap:
                raise RuntimeError('Saved pending identity pair _judge_input disagrees with rebuilt capsule')

    run_dir = D / 'judgments' / name
    if mode == judge.LEGACY_CONTEXT:
        results = judge.saved_results(run_dir, pairs, model)
    else:
        results = judge.saved_results(
            run_dir,
            pairs,
            model,
            context_mode=mode,
            source_contexts=resolved_contexts,
            accepted_digests=accepted_by_ref,
            settings=frozen_settings,
            include_not_sent=True,
        )
    if not results:
        return None

    sent_results = [r for r in results if r.get('dispatch_state') != 'not-sent']
    not_sent_results = [r for r in results if r.get('dispatch_state') == 'not-sent']
    if sent_results:
        judge.reconcile_ledger(name, run_dir, sent_results)
        try:
            run_id = (
                judge.logged_run(run_dir, sent_results)
                if mode == judge.LEGACY_CONTEXT else
                judge.logged_run(run_dir, sent_results, context_mode=mode, capsules_sha256=capsules_sha256)
            )
        except judge.MissingReceipt:
            # Reuse the existing no-inference stopped-run importer after a kill before finish(). A broken store
            # or mismatched artifact still raises; only the absence of a matching receipt takes this path.
            if mode == judge.LEGACY_CONTEXT:
                judge.log_stopped(
                    run_dir,
                    Namespace(model=model, out=name, pairs=str(D / f'{name}.jsonl')),
                    pairs,
                    'Recovered exact saved calls after interrupted identity logging; no model call',
                )
                run_id = judge.logged_run(run_dir, sent_results)
            else:
                judge.log_stopped(
                    run_dir,
                    Namespace(model=model, out=name, pairs=str(D / f'{name}.jsonl')),
                    pairs,
                    'Recovered exact saved calls after interrupted identity logging; no model call',
                    context_mode=mode,
                    source_contexts=resolved_contexts,
                    accepted_digests=accepted_by_ref,
                    settings=frozen_settings,
                    capsules_sha256=capsules_sha256,
                )
                run_id = judge.logged_run(
                    run_dir, sent_results, context_mode=mode, capsules_sha256=capsules_sha256
                )
    else:
        run_id = (
            judge.logged_run(run_dir, results)
            if mode == judge.LEGACY_CONTEXT else
            judge.logged_run(run_dir, results, context_mode=mode, capsules_sha256=capsules_sha256)
        )

    if mode == judge.COMPLETE_CONVERSATION_CONTEXT:
        known_ctx = _contextual_known_index(set(artifacts_facts))
        for r in sent_results:
            if not r['verdict']:
                continue
            call_path = run_dir / 'calls' / f"{r['i']:04d}.json"
            call_bytes = call_path.read_bytes()
            call_sha = hashlib.sha256(call_bytes).hexdigest()
            call = json.loads(call_bytes.decode('utf-8'))
            src_ctx = resolved_contexts[r['ref']]
            # Derive persisted judge_input strictly from verified call.request + canonical pair/source bytes.
            verified_capsule = judge.build_capsule(
                pairs[r['i']],
                call['request'],
                context_mode=mode,
                source_ref=r['ref'],
                accepted_sha256=accepted_by_ref[r['ref']],
                source_sha256=src_ctx['source_sha256'],
                source_context=src_ctx,
                route=frozen_settings['route'],
            )
            if verified_capsule != expected_capsules[r['i']]:
                raise RuntimeError(f'Verified call capsule disagrees with expected capsule: {call_path}')
            dedupe_key = (
                r['key'],
                r['old'],
                verified_capsule['pair_identity_sha256'],
                verified_capsule['input_fingerprint'],
            )
            prior = known_ctx[r['ref']].get(dedupe_key)
            if prior:
                if prior['verdict'] != r['verdict']:
                    raise RuntimeError('Saved identity verdict conflicts with the registry; retain for review')
                continue
            response = call['response']
            resolved_model = (response.get('_wary') or {}).get('resolved_model') or response.get('model') or call['request']['model']
            signature = identity.signature(r['new'])
            identity.append(
                r['ref'],
                type='judgment',
                old=r['old'],
                new_signature=signature,
                new_key=r['key'],
                new_statement=r['new']['statement'],
                verdict=r['verdict'],
                why=r['why'],
                model=resolved_model,
                prompt=judge.PROMPT_VERSION,
                receipt_id=run_id,
                call_file_sha256=call_sha,
                judge_input=verified_capsule,
            )
            known_ctx[r['ref']][dedupe_key] = r
    else:
        known = {ref: identity.judgments(identity.rows(ref)) for ref in artifacts_facts}
        for r in sent_results:
            if not r['verdict']:
                continue
            signature = identity.signature(r['new'])
            key = (r['old'], signature)
            prior = known[r['ref']].get(key)
            if prior:
                if prior['verdict'] != r['verdict']:
                    raise RuntimeError('Saved identity verdict conflicts with the registry; retain for review')
                continue
            call = json.loads((run_dir / 'calls' / f"{r['i']:04d}.json").read_text(encoding='utf-8'))
            response = call['response']
            resolved_model = (response.get('_wary') or {}).get('resolved_model') or response.get('model') or call['request']['model']
            identity.append(
                r['ref'],
                type='judgment',
                old=r['old'],
                new_signature=signature,
                new_key=r['key'],
                new_statement=r['new']['statement'],
                verdict=r['verdict'],
                why=r['why'],
                model=resolved_model,
                prompt=judge.PROMPT_VERSION,
                receipt_id=run_id,
            )
            known[r['ref']][key] = r

    for r in sent_results:
        if not r['verdict']:
            artifact = run_dir / 'calls' / f"{r['i']:04d}.json"
            return f"Identity pair {r['i']}: {r['error']}. Review {artifact}"
    for r in not_sent_results:
        return (
            f"Identity pair {r['i']} not sent ({r['action']}): {r['error']}. "
            f"Inspect capacity/source/route and {run_dir / 'results.jsonl'}"
        )
    return None


def checkpoint(path, value):
    temp = path.with_suffix('.tmp')
    _write_utf8(temp, json.dumps(value, indent=2, ensure_ascii=False) + '\n')
    temp.replace(path)


def recheck_before_send(
    ref: str,
    *,
    accepted_path: str | Path,
    expected_accepted_sha256: str,
    expected_source_context: dict,
    source_manifest=None,
) -> None:
    """Recheck accepted bytes, current source permission, screening, and source pin right before send."""
    path = Path(accepted_path)
    if not path.is_file():
        raise judge.api_billing.NotSentError(f'{ref}: accepted artifact missing before send: {path}')
    raw_bytes = path.read_bytes()
    if hashlib.sha256(raw_bytes).hexdigest() != expected_accepted_sha256:
        raise judge.api_billing.NotSentError(f'{ref}: accepted artifact bytes changed before send')
    art = json.loads(raw_bytes.decode('utf-8'))
    try:
        fresh_ctx, _ = load_complete_source_context(art, art_path=path, source_manifest=source_manifest)
    except Exception as exc:  # noqa: BLE001
        raise judge.api_billing.NotSentError(f'{ref}: source/permission gate failed before send: {exc}') from exc
    if fresh_ctx != expected_source_context:
        raise judge.api_billing.NotSentError(f'{ref}: complete-conversation source context changed before send')


def main(
    paths,
    model=None,
    *,
    context_mode: str = judge.LEGACY_CONTEXT,
    source_manifest=None,
):
    mode = judge.validate_context_mode(context_mode)
    paths = [str(Path(p).resolve()) for p in paths]
    # A crash halfway through appending cached decisions changes the next pair-set digest. Keep the exact
    # unfinished batch beside the accepted artifact so the rest of its paid responses remain reachable.
    state_path = Path(paths[0]).with_name('identity-pending.json')
    if state_path.exists():
        early_state = json.loads(state_path.read_text(encoding='utf-8'))
        if not early_state.get('complete'):
            early_mode = judge.validate_context_mode(early_state.get('mode', judge.LEGACY_CONTEXT))
            if early_mode != mode:
                raise RuntimeError(
                    f'Unfinished identity batch mode ({early_mode}) differs from requested mode ({mode}); '
                    f'retain {state_path} for explicit disposition'
                )
    artifacts_text, raw_artifact_digests, accepted_by_ref, source_sha_by_ref, _, source_contexts = (
        _load_artifacts_and_sources(
            paths,
            context_mode=mode,
            source_manifest=source_manifest,
        )
    )
    path_by_ref = {json.loads(Path(p).read_bytes().decode('utf-8'))['ref']: p for p in paths}
    manifests_by_ref = load_source_manifests(source_manifest) if source_manifest is not None else {}
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding='utf-8'))
        if not state.get('complete'):
            state_mode = judge.validate_context_mode(state.get('mode', judge.LEGACY_CONTEXT))
            if state_mode != mode:
                raise RuntimeError(
                    f'Unfinished identity batch mode ({state_mode}) differs from requested mode ({mode}); '
                    f'retain {state_path} for explicit disposition'
                )
            if state['artifacts'] != artifacts_text:
                raise RuntimeError('Unfinished identity batch belongs to different accepted artifact bytes')
            pair_file = D / f"{state['name']}.jsonl"
            if not pair_file.is_file() or identity.digest(pair_file.read_text(encoding='utf-8')) != state['pairs_digest']:
                raise RuntimeError('Unfinished identity pair file changed')
            resume_model = model or state.get('model') or selected_model()
            resume_settings = (
                judge.freeze_request_settings(resume_model)
                if (mode == judge.COMPLETE_CONVERSATION_CONTEXT or 'capsules' in state) else None
            )
            saved_pairs = [json.loads(l) for l in pair_file.read_text(encoding='utf-8').splitlines() if l.strip()]
            _verify_unfinished_state(
                state,
                paths,
                context_mode=mode,
                model=resume_model,
                pairs=saved_pairs,
                artifacts_text=artifacts_text,
                raw_artifact_digests=raw_artifact_digests,
                accepted_by_ref=accepted_by_ref,
                source_sha_by_ref=source_sha_by_ref,
                source_contexts=source_contexts,
                settings=resume_settings,
            )
            if refusal := apply_saved(
                state['name'],
                paths,
                resume_model,
                context_mode=mode,
                source_manifest=source_manifest,
                settings=resume_settings,
                source_contexts=source_contexts,
                accepted_digests=accepted_by_ref,
                state=state,
            ):
                raise RuntimeError(refusal)

    def _compute_pending(active_model, active_settings):
        if mode == judge.LEGACY_CONTEXT and source_manifest is None:
            return pending(paths)
        return pending(
            paths,
            context_mode=mode,
            model=active_model,
            source_manifest=source_manifest,
            settings=active_settings,
            source_contexts=source_contexts,
            accepted_digests=accepted_by_ref,
        )

    if mode == judge.COMPLETE_CONVERSATION_CONTEXT:
        effective_model = model or selected_model()
        frozen_settings = judge.freeze_request_settings(effective_model)
    else:
        effective_model = model
        frozen_settings = None
    pairs = _compute_pending(effective_model, frozen_settings)
    # Legacy stopped runs have no pointer yet: derive their original batch and pin it BEFORE applying any
    # partial decisions. New and legacy runs therefore use the same idempotent recovery path.
    context_file = None
    state = None
    while pairs:
        if mode == judge.COMPLETE_CONVERSATION_CONTEXT:
            batch_capsules, capsules_sha256 = _batch_capsules(
                pairs,
                context_mode=mode,
                model=effective_model,
                settings=frozen_settings,
                source_contexts=source_contexts,
                accepted_by_ref=accepted_by_ref,
                source_sha_by_ref=source_sha_by_ref,
            )
            batch_pairs = [dict(p, _judge_input=cap) for p, cap in zip(pairs, batch_capsules)]
            prefix = 'pending-local-' if frozen_settings['local'] else 'pending-'
            name = prefix + judge.canonical_sha256({
                'mode': mode,
                'pairs': [judge.pair_core(p) for p in pairs],
                'capsules_sha256': capsules_sha256,
            })[:10]
        else:
            effective_model = effective_model or selected_model()
            batch_capsules = None
            capsules_sha256 = None
            batch_pairs = pairs
            prefix = 'pending-local-' if judge.is_local(effective_model) else 'pending-'
            name = prefix + identity.digest(json.dumps(pairs, sort_keys=True))[:10]
        f = D / f'{name}.jsonl'
        if f.exists():
            saved = [json.loads(l) for l in f.read_text(encoding='utf-8').splitlines() if l.strip()]
            if saved != batch_pairs:
                raise RuntimeError('Saved pending identity pair set changed')
        else:
            _write_utf8(f, '\n'.join(json.dumps(x, ensure_ascii=False) for x in batch_pairs) + '\n')
        if mode == judge.COMPLETE_CONVERSATION_CONTEXT:
            context_file = D / f'{name}.context.json'
            bundle = {
                'mode': mode,
                'sources': {
                    ref: {'accepted_sha256': accepted_by_ref[ref], 'source_context': source_contexts[ref]}
                    for ref in sorted({p['ref'] for p in pairs})
                },
                'recheck': {
                    ref: {
                        'accepted_path': path_by_ref[ref],
                        'source_manifest': manifests_by_ref.get(ref),
                    }
                    for ref in sorted({p['ref'] for p in pairs})
                    if ref in path_by_ref
                },
                'settings': frozen_settings,
            }
            _write_utf8(context_file, json.dumps(bundle, indent=2, ensure_ascii=False) + '\n')
            prior_assignments_sha, prior_prefix_sha = _compute_prior_digests(
                set(accepted_by_ref), mode=mode, pairs=batch_pairs, capsules=batch_capsules
            )
            state = dict(
                name=name,
                mode=mode,
                model=effective_model,
                route=frozen_settings['route'],
                artifacts=artifacts_text,
                accepted_sha256=raw_artifact_digests,
                pairs_digest=identity.digest(f.read_text(encoding='utf-8')),
                capsules=batch_capsules,
                capsules_sha256=capsules_sha256,
                prior_assignments_sha256=prior_assignments_sha,
                prior_registry_prefix_sha256=prior_prefix_sha,
                complete=False,
            )
        else:
            state = dict(
                name=name,
                mode=mode,
                model=effective_model,
                artifacts=artifacts_text,
                pairs_digest=identity.digest(f.read_text(encoding='utf-8')),
                complete=False,
            )
        checkpoint(state_path, state)
        if refusal := apply_saved(
            name,
            paths,
            effective_model,
            context_mode=mode,
            source_manifest=source_manifest,
            settings=frozen_settings,
            source_contexts=source_contexts,
            accepted_digests=accepted_by_ref,
            state=state,
        ):
            raise RuntimeError(refusal)
        remaining = _compute_pending(effective_model, frozen_settings)
        if remaining == pairs:
            break
        pairs = remaining
    if not pairs:
        if state_path.exists():
            current_state = state if state is not None else json.loads(state_path.read_text(encoding='utf-8'))
            if not current_state.get('complete'):
                current_state['complete'] = True
                checkpoint(state_path, current_state)
        return
    cmd = [
        sys.executable, '-I', '-B',
        str(Path(__file__).resolve().with_name('judge_identity.py')),
        str(f),
        '--model', effective_model,
        '--out', name,
    ]
    if mode == judge.COMPLETE_CONVERSATION_CONTEXT:
        cmd += ['--identity-context', mode, '--context-file', str(context_file)]
    done = subprocess.run(cmd, capture_output=True, text=True)
    # A capped child still logs every completed response. Recheck fresh source gates (source_contexts=None)
    # before importing those decisions and surfacing any terminal failure.
    refusal = apply_saved(
        name,
        paths,
        effective_model,
        context_mode=mode,
        source_manifest=source_manifest,
        settings=frozen_settings,
        source_contexts=None,
        accepted_digests=None,
        state=state,
    )
    if done.returncode:  # the judge's own error, not just its exit code (2026-11-02: a crash's cause was lost here)
        errors = done.stderr.strip().splitlines()
        if errors and errors[-1].startswith('budget:'):
            raise SystemExit(errors[-1])
        raise RuntimeError(f'judge_identity {name} exited {done.returncode}: '
                           + ' | '.join(errors[-3:])[-600:])
    if refusal:
        raise RuntimeError(refusal)
    remaining_after = (
        pending(paths)
        if (mode == judge.LEGACY_CONTEXT and source_manifest is None) else
        pending(
            paths,
            context_mode=mode,
            model=effective_model,
            source_manifest=source_manifest,
            settings=frozen_settings,
        )
    )
    if not remaining_after and state is not None:
        state['complete'] = True
        checkpoint(state_path, state)
    summary = json.loads(done.stdout.strip().splitlines()[-1])
    print(json.dumps(summary))


if __name__ == '__main__':
    parser = ArgumentParser(description='Resolve the pending identity judgments for accepted source artifacts.')
    parser.add_argument('--check-startup', action='store_true', help='check isolated imports without processing sources')
    parser.add_argument('--model', help='local, cloud, or a configured model ID')
    parser.add_argument('--identity-context', choices=judge.CONTEXT_MODES, default=judge.LEGACY_CONTEXT,
                        help='identity judgment context mode (default: legacy)')
    parser.add_argument('--source-manifest', action='append', default=None,
                        help='owning source manifest/descriptor JSON path(s) for complete-conversation verification')
    parser.add_argument('paths', nargs='*', metavar='ACCEPTED.json')
    args = parser.parse_args()
    if not args.check_startup:
        if not args.paths:
            parser.error('at least one accepted source artifact is required')
        main(args.paths, args.model, context_mode=args.identity_context, source_manifest=args.source_manifest)
