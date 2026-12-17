"""Inspect committed snapshots selected by the Git pre-push protocol."""
import argparse
import re
import subprocess
import sys
from pathlib import Path


def _git(repo, *args):
    return subprocess.check_output(['git', '--no-replace-objects', *args], cwd=repo,
                                   stderr=subprocess.DEVNULL)


def _ranges(repo, updates):
    if updates is None:
        # A standalone audit covers every local ref, including a detached HEAD.
        heads = _git(repo, 'for-each-ref', '--format=%(objectname)').decode().splitlines()
        head = _git(repo, 'rev-parse', '--verify', 'HEAD').decode().strip()
        return [(oid, None) for oid in set([head, *heads])]
    ranges = []
    for line in updates:
        _, local, _, remote = line.split()
        if not all(re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', oid) for oid in (local, remote)):
            raise ValueError('invalid pre-push object identifier')
        if set(local) != {'0'}:  # Ref deletions send no local content.
            ranges.append((local, remote if set(remote) != {'0'} else None))
    return ranges


def scan(repo, updates, file_problem, text_problem, metadata_problem):
    """Policies return a reason only. Never include a matched line, author or message."""
    with subprocess.Popen(['git', '--no-replace-objects', 'cat-file', '--batch'], cwd=repo,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as batch:
        def object_data(oid):
            batch.stdin.write(oid.encode('ascii') + b'\n')
            batch.stdin.flush()
            obj, kind, length = batch.stdout.readline().split()
            data = batch.stdout.read(int(length))
            if obj.decode() != oid or batch.stdout.read(1) != b'\n':
                raise ValueError('incomplete Git object')
            return kind, data.decode('utf-8', 'replace')

        try:
            return _inspect(repo, updates, object_data, file_problem, text_problem, metadata_problem)
        finally:
            batch.stdin.close()


def _inspect(repo, updates, object_data, file_problem, text_problem, metadata_problem):
    seen_trees, seen_blobs, seen_commits = set(), set(), set()
    problems = []
    for head, base in _ranges(repo, updates):
        # Annotated tags carry their own message and may point through other tags.
        kind, data = object_data(head)
        while kind == b'tag':
            if metadata_problem(data):
                problems.append(f'tag {head}: forbidden metadata')
            head = data.splitlines()[0].removeprefix('object ')
            kind, data = object_data(head)
        if kind != b'commit':
            raise ValueError('only refs pointing to commits can be audited')
        revisions = [head]
        if base:
            # A forced update may name an old remote commit absent locally.
            try:
                previous = _git(repo, 'rev-parse', '--verify', base + '^{commit}').decode().strip()
            except subprocess.CalledProcessError:
                pass  # Scan all reachable history.
            else:
                revisions.append('^' + previous)
        for entry in _git(repo, 'log', '--format=%H %T', *revisions, '--').decode().splitlines():
            commit, tree = entry.split()
            if commit in seen_commits:
                continue
            seen_commits.add(commit)
            _, metadata = object_data(commit)
            if metadata_problem(metadata):
                problems.append(f'commit {commit}: forbidden metadata')
            if tree in seen_trees:
                continue
            seen_trees.add(tree)
            for row in _git(repo, 'ls-tree', '-r', '-z', tree).split(b'\0'):
                if not row:
                    continue
                header, raw_path = row.split(b'\t', 1)
                _, obj_type, oid = header.decode().split()
                path = raw_path.decode('utf-8', 'replace')
                if text_problem(path, ''):
                    problems.append(f'commit {commit}, object {oid}: forbidden token in path')
                    continue
                if reason := file_problem(path):
                    problems.append(f'{path!r} in {commit}: {reason}')
                    continue
                if obj_type != 'blob' or (path, oid) in seen_blobs:
                    continue
                seen_blobs.add((path, oid))
                _, data = object_data(oid)
                for n, line in enumerate(data.splitlines(), 1):
                    if text_problem(line, path):
                        problems.append(f'{path!r}:{n} in {commit}: forbidden token')
                        break
    return problems


def run_guard(default_repo, verify, argv=None, private_workspace=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--target', type=Path)
    ap.add_argument('remote_name', nargs='?')
    ap.add_argument('remote_url', nargs='?')
    args = ap.parse_args(argv)
    repo = (args.target or default_repo).resolve()
    if private_workspace and private_workspace(repo):
        print('PUSH REFUSED: This is a private development workspace where remote pushes are disabled.', file=sys.stderr)
        return 1
    try:
        problems = verify(repo, sys.stdin if args.remote_name is not None else None)
    except (ValueError, OSError, subprocess.CalledProcessError):
        print('PUSH REFUSED: Unable to inspect committed objects or pre-push refs.', file=sys.stderr)
        return 1
    if problems:
        print('PUSH REFUSED: Committed objects failed the release scrub check.', file=sys.stderr)
        for problem in problems[:25]:
            print(f'  - {problem}', file=sys.stderr)
        return 1
    return 0
