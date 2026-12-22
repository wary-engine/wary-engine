"""Merge each session's accepted governing records and accepted principle records into one artifact.

    python wary/extract/combine_layers.py OUT_DIR [PRINCIPLES_DIR [GOVERNING_DIR]]

The writer keeps one current revision per source (records.commit), so two layers of one session must load as one
artifact. Governing keys stay as they are; principle keys get a P prefix (K3 becomes P3, R1 becomes PR1) with their
change links renamed alike. Standing records (layer_standing.py: REQUIREMENT, PREFERENCE, STATUS), when a fifth argument
names their directory, follow as T1, T2, ... Optional star records follow as S1, S2, ... Validation runs again on the
merged records. The artifact's extraction_run names both runs, governing first.
"""
import json
import os
from pathlib import Path
import sys

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner
from wary.graph import records
ROOT = owner.ROOT
try:
    star = owner.load_optional_extension('star')
except ImportError:
    star = None

LAYERS = Path(owner.env('LAYERS_DIR') or (ROOT / 'data/state/layers'))


def accepted(paths):
    found = {}
    for path in paths:
        artifact = json.loads(path.read_text(encoding='utf-8'))
        found[artifact['ref']] = (path, artifact)
    return found


def governing():
    return accepted(sorted((LAYERS / 'governing').glob('*/accepted.json')))


def layer_path(path):
    path = path.resolve()
    return str(path.relative_to(ROOT) if path.is_relative_to(ROOT) else path)


def main(out, principles_dir=LAYERS / 'principles', governing_dir=None, source_name=None, standing_dir=None):
    # A later batch names its own governing runs (step 2, 2026-10-22); otherwise the earlier sources above.
    pattern = f'{source_name}/accepted.json' if source_name else '*/accepted.json'
    gov = accepted(sorted(governing_dir.glob(pattern))) if governing_dir else governing()
    principles = accepted(sorted(principles_dir.glob(pattern)))
    # The standing layer (REQUIREMENT, PREFERENCE, STATUS; layer_standing.py, 2026-10-30), keys renamed T so they never
    # collide with the K, P, R or S keys. Optional: a run that has no standing directory combines as before.
    standing = {}
    if standing_dir is not None:
        from wary.extract import layer_standing
        standing = accepted(sorted(standing_dir.glob(pattern)))
    if source_name and (len(gov) != 1 or len(principles) != 1):
        raise SystemExit(f'missing source layers for {source_name}')
    # A standing directory named for one source must hold that source's artifact: ingest runs the standing stage first,
    # so its absence means the stage wrote somewhere else. Refuse before writing, rather than store a combined artifact
    # without the layer (nightly test run, 2026-11-03: 20 Codex sources combined without standing, folder 120 vs 80).
    if source_name and standing_dir is not None and len(standing) != 1:
        raise SystemExit(f'missing standing layer for {source_name}: no {standing_dir / source_name / "accepted.json"}')
    out.mkdir(parents=True, exist_ok=True)
    for ref, (ppath, part) in sorted(principles.items()):
        if ref not in gov:
            raise SystemExit(f'no governing artifact for {ref}')
        gpath, base = gov[ref]
        inputs = [part] + ([standing[ref][1]] if ref in standing else [])
        if not base.get('source_pin') or any(a.get('source_pin') != base['source_pin'] for a in inputs):
            raise ValueError(f'{ref}: layer source receipts differ or are missing; revalidate original stage inputs')
        rename = {r['key']: 'P' + r['key'][1:] if r['key'].startswith('K') else 'P' + r['key'] for r in part['records']}
        extra = [dict(r, key=rename[r['key']], changes=[dict(c, key=rename[c['key']]) for c in r['changes']])
                 for r in part['records']]
        # The pipeline's prepared messages (<run>/messages/<source>.json, wary/extract/prepare.py), the same parse the principles
        # folder keeps a copy of; a run from before that file existed has only the copy.
        shared = ppath.parent.parent.parent / 'messages' / f'{ppath.parent.name}.json'
        messages = json.loads((shared if shared.exists() else ppath.parent / 'messages.json').read_text(encoding='utf-8'))
        # Star*: owner quoted span plus a star line, caught by an optional star module.
        # A ☆ press is in no message: star reads the session's press files too (claude-code refs only).
        starred = star.stars(messages, session=ref.split(':', 1)[1] if ref.startswith('claude-code:') else None) if star is not None else []
        layers = dict(governing=layer_path(gpath), principles=layer_path(ppath))
        mine, run_ids = [], f"{base['extraction_run']}+{part['extraction_run']}"
        if ref in standing:
            spath, stand = standing[ref]
            mine = layer_standing.keyed(stand)
            layers['standing'] = layer_path(spath)
            run_ids += f"+{stand.get('extraction_run', 'standing')}"
        from wary.extract import prepare as prep
        merged = dict(base, records=base['records'] + extra + mine + starred, extraction_run=run_ids, layers=layers,
                      coverage_gaps=records.merge_coverage_gaps(
                          *(a.get('coverage_gaps', '') for a in (base, *inputs))))
        merged.update(prep.merge_entity_receipts(base, *inputs))
        merged.update(records.graphability_scope(base, *inputs))
        checked = records.validate(dict(records=merged['records'], coverage_gaps=''), messages)
        if checked['problems']:
            raise SystemExit(f"{ref}: {checked['problems']}")
        target = out / ppath.parent.name
        target.mkdir(exist_ok=True)
        temporary = target / 'accepted.tmp'
        temporary.write_text(json.dumps(merged, indent=1, ensure_ascii=False), encoding='utf-8')
        temporary.replace(target / 'accepted.json')
        print(ppath.parent.name, len(base['records']), '+', len(extra), '+', len(mine), 'standing +', len(starred), 'starred')


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure') and (getattr(sys.stdout, 'encoding', '') or '').lower().replace('_', '').replace('-', '') != 'utf8':
        sys.stdout.reconfigure(encoding='utf-8', errors=getattr(sys.stdout, 'errors', None))
    main(*(Path(a).resolve() for a in sys.argv[1:4]),
         **({'source_name': sys.argv[4]} if len(sys.argv) > 4 else {}),
         **({'standing_dir': Path(sys.argv[5]).resolve()} if len(sys.argv) > 5 else {}))
