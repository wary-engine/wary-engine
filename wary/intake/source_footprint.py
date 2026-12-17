"""Locate local Wary artifacts associated with one exact admitted source."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat


MANIFEST = Path('data/state/personal-sources.json')
CASEBOOK = Path('data/state/casebook/casebook.json')
JSON_LIMIT = 64 * 1024 * 1024
LIMITS = (
    'Checks known files in the state root and direct children of run and backup roots. '
    'Name nested or custom run and backup directories explicitly. Linked paths are excluded.',
    'Admission identifies one capture. An older digest or a reference alone identifies '
    'a linked artifact, without establishing that it carries the currently admitted bytes.',
    'Prepared payloads are located by adjacent receipts. Their individual contents are unverified. '
    'Unindexed run files and backup payloads are outside this check.',
    'Structured documents over 64 MiB are left unchecked.',
    'Live graph, client copies, provider retention, arbitrary archives and moved copies are unknown. '
    'Findings are local observations and cannot establish erasure.',
)


def _sha256(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value) is not None


def _physical(path: Path) -> Path:
    """Keep automatic lookups on ordinary local files, without link traversal."""
    path = Path(os.path.abspath(path))
    if str(path).startswith(('\\\\', '//')):
        raise ValueError('nonlocal_path')
    if os.name == 'nt':
        from ctypes import windll

        reserved = getattr(os.path, 'isreserved', lambda name: Path(name).is_reserved())
        if windll.kernel32.GetDriveTypeW(path.anchor) == 4:  # DRIVE_REMOTE
            raise ValueError('nonlocal_path')
        if any(':' in part or reserved(part) for part in path.parts[1:]):
            raise ValueError('nonfile_path')
    for part in (*reversed(path.parents), path):
        attrs = part.lstat()
        if stat.S_ISLNK(attrs.st_mode) or (
            getattr(attrs, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError('linked_path')
    return path


def _object(raw):
    value = json.loads(raw.decode('utf-8'))
    if not isinstance(value, dict):
        raise ValueError('expected_object')
    return value


class Footprint:
    def __init__(self, ref: str):
        self.ref = ref
        self.ref_digest = hashlib.sha256(ref.encode('utf-8')).hexdigest()
        self.capture = None
        self.findings = []
        self.unchecked = []

    def finding(self, root, rel, kind, proof, digest=None):
        capture = 'unrecorded'
        if _sha256(digest):
            capture = 'matches_admission' if digest == self.capture else 'different_from_admission'
        self.findings.append(dict(scope=root, path=rel.as_posix(), kind=kind, proof=proof, capture=capture))

    def unknown(self, root, rel, reason):
        self.unchecked.append(dict(scope=root, path=rel.as_posix(), reason=reason))

    def file(self, root, base, rel, *, required=False, display=None):
        display = rel if display is None else display
        try:
            path = _physical(base / rel)
            if not stat.S_ISREG(path.lstat().st_mode):
                self.unknown(root, display, 'not_a_regular_file')
                return None
            return path
        except FileNotFoundError:
            if required:
                self.unknown(root, display, 'missing')
        except ValueError:
            self.unknown(root, display, 'linked_or_nonlocal_path')
        except OSError:
            self.unknown(root, display, 'unreadable')
        return None

    def data(self, root, base, rel, *, required=False, display=None):
        display = rel if display is None else display
        path = self.file(root, base, rel, required=required, display=display)
        if path is None:
            return None
        try:
            with path.open('rb') as stream:
                raw = stream.read(JSON_LIMIT + 1)
            if len(raw) > JSON_LIMIT:
                self.unknown(root, display, 'json_size_limit')
                return None
            return raw
        except OSError:
            self.unknown(root, display, 'unreadable')
            return None

    def document(self, root, base, rel, *, required=False, display=None):
        display = rel if display is None else display
        raw = self.data(root, base, rel, required=required, display=display)
        if raw is not None:
            try:
                return _object(raw)
            except (ValueError, RecursionError):
                self.unknown(root, display, 'invalid_json_object')
        return None

    def directory(self, scope, base, rel, *, required=False):
        try:
            folder = _physical(base / rel)
            if stat.S_ISDIR(folder.lstat().st_mode):
                return folder
            self.unknown(scope, rel, 'not_a_directory')
        except FileNotFoundError:
            if required:
                self.unknown(scope, rel, 'missing')
        except ValueError:
            self.unknown(scope, rel, 'linked_or_nonlocal_path')
        except OSError:
            self.unknown(scope, rel, 'unreadable')
        return None

    def children(self, scope, base, rel, *, required=False):
        folder = self.directory(scope, base, rel, required=required)
        if folder is None:
            return []
        try:
            with os.scandir(folder) as entries:
                return sorted(rel / entry.name for entry in entries if entry.is_dir(follow_symlinks=False))
        except OSError:
            self.unknown(scope, rel, 'unreadable')
        return []

    def admission(self, state):
        document = self.document('state', state, MANIFEST, required=True)
        if document is None:
            return 'admission_unavailable'
        try:
            from wary.intake import owner, personal_sources

            entries = personal_sources._validate_entries(document, owner.owner_name(root=state))
        except (OSError, ValueError, TypeError, RecursionError):
            self.unknown('state', MANIFEST, 'invalid_admission_manifest_or_owner_config')
            return 'admission_unavailable'
        entry = next((row for row in entries if row['ref'] == self.ref), None)
        if entry is None:
            return 'source_not_found'
        self.capture = entry['sha256']
        self.finding('state', MANIFEST, 'admission_record', 'exact_ref_and_capture_pin', self.capture)
        # Hash just the recorded file. Its name can contain a transcript title.
        locator = Path('source path recorded in admission')
        recurring = entry.get('recurring_admission')
        kind = 'captured_snapshot' if isinstance(recurring, dict) else 'original_file'
        digest = self.check_capture('admission', state / entry['path'], locator, kind)
        if digest is not None and digest != self.capture:
            self.unknown('admission', locator, 'capture_digest_mismatch')
        if isinstance(recurring, dict) and recurring.get('native_path'):
            self.check_capture('native_source', Path(recurring['native_path']),
                               Path('native source path recorded in recurring admission'), 'original_file')
        return 'withdrawn' if entry.get('withdrawn_at') else 'admitted'

    def check_capture(self, scope, path, locator, kind):
        target = self.file(scope, path.parent, Path(path.name), required=True, display=locator)
        if target is None:
            return None
        try:
            with target.open('rb') as stream:
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        except OSError:
            self.unknown(scope, locator, 'unreadable')
            return None
        if digest == self.capture:
            self.finding(scope, locator, kind, 'file_bytes_match_capture_pin', digest)
        return digest

    def run(self, scope, base, rel):
        status_path = rel / 'status.json'
        status = self.document(scope, base, status_path)
        if status is not None and isinstance(status.get('sources'), dict) and self.ref in status['sources']:
            self.finding(scope, status_path, 'run_status', 'exact_ref')
        live = rel / 'live-source-pins' / f'{self.ref_digest[:24]}.json'
        self.prepared(scope, base, live, 'run_source_pin')

        # ingest.name(ref): the filename is a locator only. A matching receipt
        # is required because punctuation replacement and truncation can collide.
        name = re.sub(r'[^A-Za-z0-9._-]', '_', self.ref)[:80]
        if name in ('', '.', '..'):
            return
        for filename in (f'{name}.json', f'{name}.new.json'):
            messages = rel / 'messages' / filename
            self.prepared(scope, base, messages.with_suffix('.source-pin.json'), 'preparation_pin', messages)
        for layer in ('governing', 'principles'):
            folder = rel / layer / name
            self.prepared(scope, base, folder / 'meta.json', 'preparation_metadata',
                          folder / 'messages.json', folder / 'request.json')

    def prepared(self, scope, base, receipt, kind, *payloads):
        doc = self.document(scope, base, receipt)
        if doc is None or doc.get('ref') != self.ref:
            return
        digest = doc.get('source_sha256')
        if not _sha256(digest):
            self.unknown(scope, receipt, 'missing_capture_pin')
            return
        if kind == 'preparation_metadata':
            pin = doc.get('source_pin')
            if not isinstance(pin, dict) or pin.get('ref') != self.ref or pin.get('source_sha256') != digest:
                self.unknown(scope, receipt, 'inconsistent_capture_pin')
                return
        self.finding(scope, receipt, kind, 'exact_ref_and_capture_pin', digest)
        for payload in payloads:
            if self.file(scope, base, payload) is not None:
                self.finding(scope, payload, 'prepared_payload', 'adjacent_preparation_receipt', digest)

    def backup(self, scope, base, rel, *, required=False):
        receipt = rel / 'manifest.json'
        doc = self.document(scope, base, receipt, required=required)
        if doc is None:
            return
        format_name = doc.get('format')
        prefix = re.fullmatch(r'([a-z][a-z0-9]{1,15})-backup(?:-1)?', format_name) if isinstance(format_name, str) else None
        files = doc.get('files')
        if prefix is None or not isinstance(files, dict):
            self.unknown(scope, receipt, 'unsupported_backup_manifest')
            return
        if isinstance(doc.get('sources'), list) and self.ref in doc['sources']:
            self.finding(scope, receipt, 'backup_index', 'exact_ref')

        ledger = 'projection/projected.jsonl'
        if ledger in files:
            path = rel / ledger
            raw = self.backup_payload(scope, base, path, files[ledger])
            if raw is not None:
                self.backup_projection(scope, path, raw)

        graph_path = rel / 'graph.json'
        raw = self.backup_payload(scope, base, graph_path, files.get('graph.json'))
        if raw is None:
            return
        try:
            graph = _object(raw)
            if graph['group'] != doc['group'] or not all(isinstance(graph[k], list) for k in ('nodes', 'relationships')):
                raise ValueError('invalid_graph_shape')
            key = prefix[1] + '_source_ref'
            matches = any(
                row['props'].get(key) in (self.ref, self.ref_digest)
                for kind in ('nodes', 'relationships') for row in graph[kind]
            )
        except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
            self.unknown(scope, graph_path, 'invalid_backup_graph')
            return
        if matches:
            self.finding(scope, graph_path, 'backup_graph', 'checksummed_graph_source_ref')

    def backup_payload(self, scope, base, path, stamp):
        if not isinstance(stamp, dict) or not _sha256(stamp.get('sha256')):
            self.unknown(scope, path, 'missing_backup_checksum')
            return None
        raw = self.data(scope, base, path, required=True)
        if raw is None:
            return None
        if stamp.get('bytes') != len(raw) or stamp['sha256'] != hashlib.sha256(raw).hexdigest():
            self.unknown(scope, path, 'backup_checksum_mismatch')
            return None
        return raw

    def backup_projection(self, scope, path, raw):
        try:
            rows = (_object(line) for line in raw.splitlines() if line.strip())
            matches = [row.get('source_sha256') for row in rows if row.get('ref') == self.ref]
        except (ValueError, RecursionError):
            self.unknown(scope, path, 'invalid_backup_projection')
            return
        if matches:
            # One ledger can retain several revisions of the same source.
            digest = next((digest for digest in matches if digest == self.capture), None)
            digest = digest or next((digest for digest in matches if _sha256(digest)), None)
            self.finding(scope, path, 'backup_projection_receipt', 'checksummed_projection_source_ref', digest)

    def casebook(self, scope, base, rel, *, required=False, display=None):
        display = rel if display is None else display
        doc = self.document(scope, base, rel, required=required, display=display)
        if doc is None:
            return
        if doc.get('contract') != 'wary-casebook-v1' or not isinstance(doc.get('sources'), list):
            self.unknown(scope, display, 'unsupported_export_format')
            return
        for row in doc['sources']:
            if isinstance(row, dict) and row.get('source_ref') == self.ref:
                self.finding(scope, display, 'casebook_export', 'exact_ref_in_sources', row.get('sha256'))
                return


def _render(report):
    print(f"Source footprint · {report['admission']}")
    for row in report['findings']:
        kind, scope, capture, proof = (row[key].replace('_', ' ') for key in ('kind', 'scope', 'capture', 'proof'))
        print(f"  {kind} · {scope} / {json.dumps(row['path'])} · {capture} ({proof})")
    for row in report['unchecked']:
        scope, reason = (row[key].replace('_', ' ') for key in ('scope', 'reason'))
        print(f"  Unchecked · {scope} / {json.dumps(row['path'])} · {reason}")
    for limit in report['limits']:
        print(f'  {limit}')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ref', required=True, help='exact reference in the admission manifest')
    parser.add_argument('--state-root', type=Path, help='Wary state root (defaults to the configured state root)')
    parser.add_argument('--runs-root', type=Path, help='parent of run directories (defaults to data/runs)')
    parser.add_argument('--run', type=Path, action='append', default=[], help='inspect an additional exact run directory')
    parser.add_argument('--backups-root', type=Path, help='parent of backups (defaults to data/backups)')
    parser.add_argument('--backup', type=Path, action='append', default=[], help='inspect an additional exact backup directory')
    parser.add_argument('--snapshot', type=Path, action='append', default=[], help='check one named snapshot against the capture pin')
    parser.add_argument('--export', type=Path, action='append', default=[], help='check one named raw export or Wary casebook JSON')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--json', action='store_true', help='emit one JSON object')
    mode.add_argument('--human', action='store_true', help='emit a human-readable report (default)')
    args = parser.parse_args(argv)

    if args.state_root is None:
        from wary.intake.owner import ROOT
        args.state_root = ROOT
    state = args.state_root
    scan = Footprint(args.ref)
    admission = scan.admission(state)
    known = admission in ('admitted', 'withdrawn')
    if known:
        runs = args.runs_root or state
        for rel in scan.children('runs', runs, Path('.') if args.runs_root else Path('data/runs'),
                                 required=args.runs_root is not None):
            scan.run('runs', runs, rel)
        for index, run in enumerate(args.run, 1):
            scope = f'run_{index}'
            if scan.directory(scope, run, Path('.'), required=True) is not None:
                scan.run(scope, run, Path('.'))
        backups = args.backups_root or state
        for rel in scan.children('backups', backups, Path('.') if args.backups_root else Path('data/backups'),
                                 required=args.backups_root is not None):
            scan.backup('backups', backups, rel)
        for index, backup in enumerate(args.backup, 1):
            scan.backup(f'backup_{index}', backup, Path('.'), required=True)
        scan.casebook('state', state, CASEBOOK)
        for index, path in enumerate(args.snapshot, 1):
            scope, locator = f'snapshot_{index}', Path('named file')
            digest = scan.check_capture(scope, path, locator, 'source_snapshot')
            if digest is not None and digest != scan.capture:
                scan.unknown(scope, locator, 'capture_digest_mismatch')
        for index, path in enumerate(args.export, 1):
            scope, locator = f'export_{index}', Path('named file')
            digest = scan.check_capture(scope, path, locator, 'source_export')
            if digest is not None and digest != scan.capture:
                if path.suffix.lower() == '.json':
                    scan.casebook(scope, path.parent, Path(path.name), required=True, display=locator)
                else:
                    scan.unknown(scope, locator, 'capture_digest_mismatch')

    report = dict(ref=args.ref, admission=admission, status=('partial' if scan.unchecked else 'ok') if known else 'refused',
                  findings=scan.findings, unchecked=scan.unchecked, limits=LIMITS)
    if args.json:
        print(json.dumps(report))
    else:
        _render(report)
    return 0 if known else 1


if __name__ == '__main__':
    raise SystemExit(main())
