"""Judge the same-claim pairs a projection is waiting on, and record the verdicts in the identity registry.

    python -I wary/graph/resolve_pending.py ACCEPTED.json [ACCEPTED.json ...]

For each artifact: read its source's prepared messages (falling back to D/messages/ if older), assign identity
against the source's registry, judge every pending pair (judge_identity.py: wary-same-claim-1), and append one
'judgment' row per pair. Re-run until nothing is pending; then projector --records can project. Reuses
request-verified, receipt-backed partial results before recomputing pending pairs. Writes the configured identity
registry, the judgment run directory and a small unfinished-batch pointer beside the accepted artifact; no
graph/model effects occur while importing those saved decisions.
"""
import json, subprocess, sys
from argparse import ArgumentParser, Namespace
from pathlib import Path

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


def pending(paths):
    pairs = []
    for p in paths:
        art = json.loads(Path(p).read_text(encoding='utf-8'))
        ref = art['ref']
        reg = identity.rows(ref)
        new = identity.facts(art, messages(ref, art))
        out = identity.assign(ref, new, reg)
        prior = identity.known(reg)
        for key, old in out['pending']:
            pairs.append(dict(ref=ref, run=str(p), key=key, new=new[key], old=old, old_claim=prior[old]))
        print(ref, 'pending pairs', len(out['pending']))
    return pairs


def apply_saved(name, paths, model='cloud'):
    """Apply request-verified, receipt-backed verdicts and surface any retained provider schema refusal."""
    pairs = [json.loads(l) for l in (D / f'{name}.jsonl').read_text(encoding='utf-8').splitlines() if l.strip()]
    artifacts = {}
    prior_claims = {}
    for path in paths:
        art = json.loads(Path(path).read_text(encoding='utf-8'))
        artifacts[art['ref']] = identity.facts(art, messages(art['ref'], art))
        prior_claims[art['ref']] = identity.known(identity.rows(art['ref']))
    for pair in pairs:
        if artifacts.get(pair['ref'], {}).get(pair['key']) != pair['new']:
            raise RuntimeError('Saved pending identity pairs no longer match the accepted artifact')
        if prior_claims[pair['ref']].get(pair['old']) != pair['old_claim']:
            raise RuntimeError('Saved pending identity pairs no longer match the prior claim')
    run_dir = D / 'judgments' / name
    results = judge.saved_results(run_dir, pairs, model)
    if not results:
        return
    judge.reconcile_ledger(name, run_dir, results)
    try:
        run_id = judge.logged_run(run_dir, results)
    except judge.MissingReceipt:
        # Reuse the existing no-inference stopped-run importer after a kill before finish(). A broken store
        # or mismatched artifact still raises; only the absence of a matching receipt takes this path.
        judge.log_stopped(run_dir, Namespace(model=model, out=name, pairs=str(D / f'{name}.jsonl')), pairs,
                          'Recovered exact saved calls after interrupted identity logging; no model call')
        run_id = judge.logged_run(run_dir, results)
    known = {ref: identity.judgments(identity.rows(ref)) for ref in artifacts}
    for r in results:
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
        model_id = (response.get('_wary') or {}).get('resolved_model') or response.get('model') or call['request']['model']
        identity.append(r['ref'], type='judgment', old=r['old'], new_signature=signature,
                        new_key=r['key'], new_statement=r['new']['statement'], verdict=r['verdict'], why=r['why'],
                        model=model_id, prompt=judge.PROMPT_VERSION, receipt_id=run_id)
        known[r['ref']][key] = r
    for r in results:
        if not r['verdict']:
            artifact = run_dir / 'calls' / f"{r['i']:04d}.json"
            return f"Identity pair {r['i']}: {r['error']}. Review {artifact}"


def checkpoint(path, value):
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(value, indent=2) + '\n', encoding='utf-8')
    temp.replace(path)


def main(paths, model=None):
    paths = [str(Path(p).resolve()) for p in paths]
    # A crash halfway through appending cached decisions changes the next pair-set digest. Keep the exact
    # unfinished batch beside the accepted artifact so the rest of its paid responses remain reachable.
    state_path = Path(paths[0]).with_name('identity-pending.json')
    artifacts = {p: identity.digest(Path(p).read_text(encoding='utf-8')) for p in paths}
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding='utf-8'))
        if not state.get('complete'):
            if state['artifacts'] != artifacts:
                raise RuntimeError('Unfinished identity batch belongs to different accepted artifact bytes')
            pair_file = D / f"{state['name']}.jsonl"
            if identity.digest(pair_file.read_text(encoding='utf-8')) != state['pairs_digest']:
                raise RuntimeError('Unfinished identity pair file changed')
            if refusal := apply_saved(state['name'], paths, state.get('model', 'cloud')):
                raise RuntimeError(refusal)
    pairs = pending(paths)
    # Legacy stopped runs have no pointer yet: derive their original batch and pin it BEFORE applying any
    # partial decisions. New and legacy runs therefore use the same idempotent recovery path.
    while pairs:
        model = model or selected_model()
        prefix = 'pending-local-' if judge.is_local(model) else 'pending-'
        name = prefix + identity.digest(json.dumps(pairs, sort_keys=True))[:10]
        f = D / f'{name}.jsonl'
        if f.exists():
            saved = [json.loads(l) for l in f.read_text(encoding='utf-8').splitlines() if l.strip()]
            if saved != pairs:
                raise RuntimeError('Saved pending identity pair set changed')
        else:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text('\n'.join(json.dumps(x, ensure_ascii=False) for x in pairs) + '\n', encoding='utf-8')
        state = dict(name=name, model=model, artifacts=artifacts, pairs_digest=identity.digest(f.read_text(encoding='utf-8')),
                     complete=False)
        checkpoint(state_path, state)
        if refusal := apply_saved(name, paths, model):
            raise RuntimeError(refusal)
        remaining = pending(paths)
        if remaining == pairs:
            break
        pairs = remaining
    if not pairs:
        if state_path.exists():
            state['complete'] = True
            checkpoint(state_path, state)
        return
    done = subprocess.run([sys.executable, '-I', '-B', str(Path(__file__).resolve().with_name('judge_identity.py')), str(f),
                           '--model', model, '--out', name], capture_output=True, text=True)
    # A capped child still logs every completed response. Preserve/apply those decisions before surfacing its
    # terminal failure; the next normal invocation recomputes only genuinely pending comparisons.
    refusal = apply_saved(name, paths, model)
    if done.returncode:  # the judge's own error, not just its exit code (2026-11-02: a crash's cause was lost here)
        errors = done.stderr.strip().splitlines()
        if errors and errors[-1].startswith('budget:'):
            raise SystemExit(errors[-1])
        raise RuntimeError(f'judge_identity {name} exited {done.returncode}: '
                           + ' | '.join(errors[-3:])[-600:])
    if refusal:
        raise RuntimeError(refusal)
    summary = json.loads(done.stdout.strip().splitlines()[-1])
    print(json.dumps(summary))


if __name__ == '__main__':
    parser = ArgumentParser(description='Resolve the pending identity judgments for accepted source artifacts.')
    parser.add_argument('--check-startup', action='store_true', help='check isolated imports without processing sources')
    parser.add_argument('--model', help='local, cloud, or a configured model ID')
    parser.add_argument('paths', nargs='*', metavar='ACCEPTED.json')
    args = parser.parse_args()
    if not args.check_startup:
        if not args.paths:
            parser.error('at least one accepted source artifact is required')
        main(args.paths, args.model)
