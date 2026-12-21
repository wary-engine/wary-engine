"""Release pre-push hook. Inspects outgoing committed objects for local data and secrets."""
import json
import os
from pathlib import Path
import re

if __package__:
    from .push_objects import run_guard, scan
else:
    from push_objects import run_guard, scan


DEFAULT_REPO = Path(__file__).resolve().parent.parent
FORBIDDEN_TOKENS = re.compile(
    r'(?i)(?:[a-z]:[/\\]users[/\\]|/(?:Users|home)/[A-Za-z0-9._-]+/|\bsk-[A-Za-z0-9_-]{20,}|\bxai-[A-Za-z0-9]{20,}|\bgh[pousr]_[A-Za-z0-9]{20,}|'
    r'\bgithub_pat_[A-Za-z0-9_]{20,}|\bAIza[0-9A-Za-z_-]{30,}|\bAKIA[0-9A-Z]{16}\b'
    r'|-----BEGIN (?:RSA |EC |OPENSSH |ENCRYPTED |DSA |PGP )?PRIVATE KEY(?: BLOCK)?-----)'
)


def file_problem(path):
    parts = path.casefold().split('/')
    name = parts[-1]
    if name in ('.env', 'wary.env') or (name.startswith('.env.') and name != '.env.example'):
        return 'forbidden local secret file'
    if (name == 'wary.yaml' or parts[-2:] == ['wary', 'config.yaml']
            or re.search(r'\.(?:db|sqlite3?)(?:-(?:wal|shm|journal))?$', name)):
        return 'forbidden local configuration or database'
    if parts[0] in ('data', 'sources', 'runtime', 'mlruns', 'exports'):
        return 'forbidden local state'
    if re.search(r'-bundle-part[^/]*\.jsonl$', path):
        return 'forbidden raw export bundle'


def verify_repo(repo, updates=None):
    patterns = [FORBIDDEN_TOKENS]
    raw = (os.environ.get('WARY_SCRUB_PATTERNS') or '').strip()
    if raw:
        items = json.loads(raw) if raw.startswith('[') else raw.split(';')
        patterns.extend(re.compile(p.strip(), re.IGNORECASE) for p in items if p.strip())

    def text_problem(line, path):
        return any(p.search(line) for p in patterns)

    return scan(repo, updates, file_problem, text_problem, lambda text: text_problem(text, ''))


if __name__ == '__main__':
    raise SystemExit(run_guard(DEFAULT_REPO, verify_repo))
