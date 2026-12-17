"""Convert a Muse "Export Your Information" (EYI) package into chat-export JSON.

Muse (muse.ai, Meta) ships a first-party export: a zip holding manifest.json (structured turns with native
turn_id, role, created_at, channels and resources), a plain-text transcript, and the bundled workspace files.
This reads the zip directly (nothing is extracted to disk except bundled binaries, copied beside the JSON),
writes one chat-export JSON per channel, and runs validate.py on the output.

    python muse_eyi.py <EYI Package_*.zip> --dest <export_root>

Output: <export_root>/muse/no-project/muse-<channel>.json plus <stem>__<filename> companions.
All values are native. What the source does not carry is left null, never inferred:
  - parent: the manifest has no parent link, so every message's parent is null.
  - conversation id: the manifest has no session id; the channel name ("main") is the native identity.
  - artifacts: workspace files are not linked to a turn, so message_index is null.
  - user: the manifest names no account id.
The .txt transcript is not used: it duplicates the manifest's turns and some of its bytes are not UTF-8.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import re
import subprocess
import sys
import zipfile
from pathlib import Path, PurePosixPath

TEXT_EXT = {'.md', '.txt', '.json', '.csv', '.tsv', '.html', '.htm', '.xml', '.yaml', '.yml', '.py', '.js', '.ts'}
HERE = Path(__file__).resolve().parent


def safe_name(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', name).strip(' .') or 'file'


def read_member(z: zipfile.ZipFile, path: str) -> bytes:
    # Bundled paths can contain ':' (proactive_messages); zip names keep them verbatim.
    return z.read(path)


def store(z: zipfile.ZipFile, path: str, stem: str, out_dir: Path, used_names: set[str]) -> dict:
    """Return content for a UTF-8 text file, else copy the bytes beside the JSON and return file metadata."""
    data = read_member(z, path)
    ext = PurePosixPath(path).suffix.lower()
    mime = mimetypes.guess_type(path)[0]
    if ext in TEXT_EXT:
        try:
            return {'content': data.decode('utf-8'), 'mime': mime, 'size': len(data)}
        except UnicodeDecodeError:
            pass
    base = safe_name(PurePosixPath(path).name)
    fname = f'{stem}__{base}'
    if fname in used_names:
        digest = hashlib.sha256(path.encode('utf-8')).hexdigest()[:8]
        p = PurePosixPath(base)
        fname = f'{stem}__{p.stem}-{digest}{p.suffix}'
    used_names.add(fname)
    (out_dir / fname).write_bytes(data)
    return {'file': fname, 'mime': mime, 'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}


def convert(zip_path: Path, dest: Path) -> list[Path]:
    zip_sha256 = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    with zipfile.ZipFile(zip_path) as z:
        manifest = json.loads(z.read('manifest.json').decode('utf-8'))
        turns = manifest.get('turns') or []
        if not turns:
            raise SystemExit('manifest.json has no turns')
        out_dir = dest / 'muse' / 'no-project'
        out_dir.mkdir(parents=True, exist_ok=True)

        channels: dict[str, list[dict]] = {}
        for t in turns:
            for ch in t.get('channels') or ['(none)']:
                channels.setdefault(ch, []).append(t)

        written = []
        for channel, chan_turns in channels.items():
            chan_turns.sort(key=lambda t: t['created_at'])
            chan_id = re.sub(r'\s+', '-', safe_name(channel)) or 'main'
            stem = f'muse-{chan_id}'
            used_names: set[str] = set()
            transcript = chan_turns[0].get('transcript_file') or ''
            title = re.sub(r'_\d\d-\d\d-\d{4}_\d+\.txt$', '', transcript) or f'Muse {channel}'
            messages = []
            for t in chan_turns:
                msg = {'id': t['turn_id'], 'parent': None, 'role': t['role'], 'created_at': t['created_at'],
                       'text': t.get('content') or '', 'source': t.get('source'), 'channels': t.get('channels')}
                attachments, resources = [], []
                for r in t.get('resources') or []:
                    if r.get('kind') == 'file' and r.get('bundled_file_path'):
                        att = {'kind': 'file', 'name': PurePosixPath(r['bundled_file_path']).name,
                               'uri': r.get('uri'), 'label': r.get('label')}
                        att.update(store(z, r['bundled_file_path'], stem, out_dir, used_names))
                        attachments.append(att)
                    else:
                        resources.append(r)
                if attachments:
                    msg['attachments'] = attachments
                if resources:
                    msg['resources'] = resources
                messages.append(msg)

            artifacts = []
            if channel == 'main' or len(channels) == 1:  # workspace files belong to the account, not a channel
                for w in manifest.get('workspace_files') or []:
                    art = {'kind': 'file', 'title': PurePosixPath(w['workspace_path']).name,
                           'message_index': None, 'path': w['workspace_path'], 'workspace_source': w.get('source')}
                    if w.get('bundled_file_path'):
                        art.update(store(z, w['bundled_file_path'], stem, out_dir, used_names))
                    else:
                        art['error'] = w.get('unresolved_reason') or 'not bundled'
                    artifacts.append(art)

            conv = {
                'title': title, 'id': chan_id, 'url': 'https://muse.ai/', 'source': 'Muse',
                'project': None, 'project_id': None, 'relation': None,
                'created_at': chan_turns[0]['created_at'], 'updated_at': chan_turns[-1]['created_at'],
                'message_count': len(messages), 'artifact_count': len(artifacts), 'user': None,
                'channel': channel,
                'export': {'kind': 'muse_eyi', 'file_name': manifest.get('file_name') or zip_path.name,
                           'exported_at': manifest.get('exported_at'),
                           'zip_sha256': zip_sha256,
                           'voice_audio': len(manifest.get('voice_audio') or []), 'mail': manifest.get('mail'),
                           'blobs': manifest.get('blobs')},
            }
            out = out_dir / f'{stem}.json'
            out.write_text(json.dumps({'conversation': conv, 'messages': messages, 'artifacts': artifacts},
                                      ensure_ascii=False, indent=1), encoding='utf-8')
            written.append(out)
    return written


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('zip', type=Path)
    ap.add_argument('--dest', type=Path, required=True, help='Export root (writes <dest>/muse/no-project/)')
    ap.add_argument('--no-validate', action='store_true')
    a = ap.parse_args(argv)
    written = convert(a.zip.resolve(), a.dest.resolve())
    for p in written:
        print(f'wrote {p}')
    if a.no_validate:
        return 0
    return subprocess.call([sys.executable, '-I', '-B', str(HERE / 'validate.py'), *[str(p) for p in written]])


if __name__ == '__main__':
    sys.exit(main())
