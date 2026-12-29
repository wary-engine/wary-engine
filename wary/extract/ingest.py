"""Batch runner: one resumable command from admitted sources to projected records, chaining available stages.

    wary ingest --run DIR --group wary-dev-NAME --selection SELECTION [--ref REF ...] [--dry-run]

Per source, in order; each stage's output in DIR is its checkpoint, so a rerun resumes where it stopped and
never repeats a model call (principles_extract refuses a second send per run directory):

  prepare   governing and principles requests (principles_extract --prepare: admission, holdout and scrub refusal)
  send      one logged extraction call per layer (local JSONL receipts; charged to DIR/budget.jsonl)
  review    optional DIR/<layer>/<source>/review-edits.json (already-present human reviews are preserved;
            --manual-review waits for one instead with status awaiting_review)
  accept    records.accept: validation, verbatim principles, reviewed adoptions
  standing  layer_standing.py stage: REQUIREMENT, PREFERENCE and COMMITMENT (pruned ELI5), one logged call per window,
            DIR/standing/<source>/accepted.json; combine takes it as a fifth layer with T-prefixed keys
  combine   combine_layers: one combined artifact per source, principle keys P-prefixed
  open      layer_open.py stage/merge: QUESTION by default (pruned; opt-in --variant wide for full legacy set),
            merged into the combined artifact with O-prefixed keys
  identity  resolve_pending until nothing is pending (same-claim judgments, same ledger)
  project   wary.graph.projector --records into --group, with --registry as the identity registry

Optional post-projection extension modules (when installed) also chain here, along with relation
passes over current records (--no-relations skips relation passes).

--batch is refused: Batch API runs strip interactive safeguards and bypass the concurrent budget guard.
--max-sources limits source attempts per invocation after unchanged sources are skipped. Live capture defaults
to five attempts and excludes historical backfill exports. --backfill-only selects just those exports.
--calls caps the run ledger, including in-flight reservations; Antigravity defaults to 50 because its calls are $0.

--dry-run runs only the stages that call no model (prepare) and reports the next stage per source and the dollar
ceiling. Graph writes go only to a wary-dev- group or an approved destination group (records.dev_group,
data/state/destinations.json). Status per source: DIR/status.json. A source that reached `done` gets DIR/done/<source>.json;
a rerun skips a committed source only when it is marked done here or this run never started it, so a stage that
failed after projection is resumed. Every stage after projection must therefore be safe to rerun: skip what is
done, write nothing twice.

A budget refusal stops the batch; so do repeated transport failures (TRANSPORT_FAILURES_IN_A_ROW) and repeated
stalled stages (STALLS_IN_A_ROW). Sources not started
are recorded not_attempted; sources that never reached the work list are recorded dropped, with their reason. One ingest
process per group (a file lock). Exit 2 when the batch stopped, 1 when a source (source_error included), the copies stage
or the relation stage failed, else 0.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
import secrets
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.extract import gpu
from wary.extract import prepare as prep
from wary.graph import review_queue
from wary.extract import source_complexity

from wary.extract import api_billing as sb
from wary.intake import holds, owner

ROOT = owner.ROOT
SUBPROCESS_CWD = ROOT
GRAPHITI = owner.resolve_python('WARY_GRAPHITI_PYTHON')
STAGE_PYTHON = owner.resolve_python('WARY_STAGE_PYTHON')


def _env_get(env: dict, suffix: str, default=None):
    for prefix in owner.env_prefixes():
        val = env.get(f'{prefix}{suffix}')
        if val is not None and str(val).strip():
            return val
    return default


def _env_set(env: dict, suffix: str, value: str) -> None:
    for prefix in owner.env_prefixes():
        env[f'{prefix}{suffix}'] = value


WARY_PKG = Path(__file__).resolve().parents[1]
WARY_IMPORT_ROOT = WARY_PKG.parent
def _opt_ext(filename: str) -> Path:
    found = owner.optional_extension_path(filename)
    return found if found is not None else (ROOT / '.wary-extension-absent' / filename)


EXTRACT = WARY_PKG / 'extract/principles_extract.py'
COMBINE = WARY_PKG / 'extract/combine_layers.py'
PROJECTOR = WARY_PKG / 'graph/projector.py'
STAR_INFER = _opt_ext('star_infer.py')
IDENTITY = WARY_PKG / 'graph/resolve_pending.py'
EMAILS = _opt_ext('email_pass.py')
EMAIL_PROJECTS = _opt_ext('email_project.py')
PEOPLE = _opt_ext('people.py')
CORE_LINKS = WARY_PKG / 'extract/links.py'
LINKS = owner.optional_extension_path('links.py') or CORE_LINKS
COPIES = _opt_ext('copies.py')
STANDING = WARY_PKG / 'extract/layer_standing.py'
OPEN = WARY_PKG / 'extract/layer_open.py'
LENSES = WARY_PKG / 'extract/lenses.py'
WORLD = _opt_ext('world_state.py')
PROJECT_CONTEXT = _opt_ext('project_context.py')
INCREMENT = WARY_PKG / 'extract/increment.py'
CURRENCY = WARY_PKG / 'graph/currency.py'
ENTITY_BINDING = WARY_PKG / 'extract/entity_binding.py'
# The modules a source's done marker checks. A marker missing an installed module (added after the source finished)
# does not count as done, so the next run takes the source through the new module while skipping completed ones.
MODULES = tuple(m.stem for m in (PEOPLE, EMAILS, EMAIL_PROJECTS, LINKS, WORLD, PROJECT_CONTEXT) if m.exists())


def _links_active() -> bool:
    return owner.links_enabled() and LINKS.exists()


def _link_model_for(provider: str, assignment: dict | None = None) -> str | None:
    """Resolve `LINK_MODEL` for `provider` (resolving named local providers and honoring explicit overrides)."""
    local = owner.provider_is_local(provider)
    cfg_name = owner._local_provider_name() if local and provider == 'local' else provider
    settings = owner.provider_config(cfg_name) if cfg_name else {}
    explicit = (
        owner.env('LINK_MODEL')
        or owner._unexpanded((settings.get('roles') or {}).get('links'))
        or owner._unexpanded(settings.get('links_model'))
    )
    if explicit:
        return explicit
    if LINKS == CORE_LINKS:
        return (
            assignment['model']
            if assignment
            else owner.role_model('links', 'LINK_MODEL', owner.DEFAULT_API_MODEL, provider=provider)
        )
    return None


def _active_modules() -> tuple[str, ...]:
    mods = []
    for m in (PEOPLE, EMAILS, EMAIL_PROJECTS, LINKS, WORLD, PROJECT_CONTEXT):
        if m is LINKS:
            if _links_active():
                mods.append(m.stem)
        elif m.exists():
            mods.append(m.stem)
    return tuple(mods)


def _legacy_lenses_enabled(args, env: dict) -> bool:
    raw = str(_env_get(env, 'LEGACY_LENSES') or '').strip().lower()
    return bool(getattr(args, 'legacy_lenses', False) or raw in ('1', 'true', 'yes', 'on'))


def _clean_lenses_for(args, env: dict) -> list[str]:
    if _legacy_lenses_enabled(args, env):
        return []
    from wary.extract import lenses as shared_lenses
    raw = _env_get(env, 'LENSES')
    if raw is not None:
        names = list(dict.fromkeys(p.strip().lower() for p in re.split(r'[,\s;]+', str(raw)) if p.strip()))
        registered = shared_lenses.registered_lens_specs()
        unknown = [name for name in names if name not in registered]
        if unknown:
            raise StageFailure(f'Unknown clean-room lens(es): {", ".join(unknown)}', 'refused')
        return names
    return shared_lenses.enabled_lenses()
LAYERS = ('governing', 'principles')
CHARS_PER_TOKEN = 3.0  # principles_extract's own ceiling arithmetic
LIVE_MAX_SOURCES = 5
ANTIGRAVITY_CALLS = 50
DEFAULT_OPENAI_CALLS = 500
DEFAULT_ANTIGRAVITY_PARALLEL = 4
DEFAULT_OPENAI_PARALLEL = 6
ANTIGRAVITY_DUMMY_API_KEY = 'antigravity-session-no-openai'
DYNAMIC_ROUTE_KEYS = frozenset({
    'max_calls', 'max_dollars', 'openai_dollars', 'openai_calls',
    'antigravity_calls', 'antigravity_parallel', 'openai_parallel',
    'seat_status',
})


def _check_seat_readiness(provider: str) -> dict | None:
    if provider == 'claude-seat':
        from wary.extract import claude_seat
        return claude_seat.check_seat_status()
    if provider == 'codex-seat':
        from wary.extract import codex_seat
        return codex_seat.check_seat_status()
    return None
# Repeated failures stop the batch (anomalies stop the loop rather than retrying forever). A budget refusal stops it
# at once: every later call would be refused the same way. A transport or machine failure (HTTP error, timeout, dropped
# connection, memory or native-library load failure) stops it after this many in a row across sources: it says nothing
# about the source, and the next one fails the same way. A source whose content fails validation/accept does not stop
# the batch: it is recorded and surfaced, and the next source proceeds.
TRANSPORT_FAILURES_IN_A_ROW = 3
# A failure carries its class, never found by reading its message (2026-11-03: a refusal citing message 429 matched ' 429'
# and a content-refused source halted the batch, unqueued). A stage says it itself: wary/extract/prepare.py `fail` prints a
# status line, run() reads it (StageFailure.kind). Otherwise the class comes from structure only: a stage that exits with
# no output, or with a code that is not an ordinary Python exit (a native crash: out of memory, a DLL, CUDA), or whose
# traceback names one of these exception types, failed as a machine or a transport, not on the source's content. A saved
# call's response names the exception type the call raised (error_type): present means the call itself failed.
TRANSPORT_TYPES = frozenset({'HTTPError', 'URLError', 'TimeoutError', 'timeout', 'RemoteDisconnected', 'ConnectionResetError',
                             'ConnectionAbortedError', 'ConnectionError', 'IncompleteRead', 'MemoryError', 'BatchError'})
# How long a stage waits for the GPU while another process holds it (wary/extract/gpu.py) before it fails as a machine
# failure; three in a row stop the batch (TRANSPORT_FAILURES_IN_A_ROW). Children wait as long (WARY_GPU_WAIT).
# Twenty minutes: a standalone local-model batch or a second ingest's projection finishes or the night's run gives way.
GPU_WAIT = 1200


def _gpu_wait() -> float:
    raw = owner.env('GPU_WAIT')
    return float(raw) if raw not in (None, '') else float(GPU_WAIT)


class Writer:
    """--parallel N runs sources' model stages side by side; what writes shared state (combine_layers rewrites every
    combined artifact, projection and the Scrub note write the graph and use the local embedder) takes this lock: one
    writer. It also holds the GPU, machine-wide (wary/extract/gpu.py: one GPU owner per machine), and run()
    hands that lease to the children it starts inside, so they run under it rather than wait on their own parent. The
    order is always this lock, then the GPU; a holder of the GPU alone (people.py ask) never waits for this lock.
    Not reentrant, as before."""

    def __init__(self):
        self.lock = threading.Lock()
        self.held = threading.local()
        self.local_graph = True

    def __enter__(self):
        self.lock.acquire()
        lease = contextlib.ExitStack()
        try:
            if self.local_graph and owner.local_embedding_uses_gpu():
                lease.enter_context(gpu.owner('wary-ingest writer', wait=_gpu_wait()))
        except gpu.Busy as busy:
            self.lock.release()
            raise StageFailure(f'GPU unavailable: {busy}', 'transport') from None
        self.held.lease = lease
        return self

    def __exit__(self, *exc):
        try:
            self.held.lease.close()
        finally:
            self.lock.release()


WRITER = Writer()
RETRIED, RETRY_LOCK = set(), threading.Lock()  # saved failed calls already asked again in this invocation


class StageFailure(RuntimeError):
    """A stage's failure and its class (wary/extract/prepare.py KINDS): transport, stalled, refused, scrub_flagged, not_admitted,
    budget, other."""
    def __init__(self, message: str, kind: str = 'other'):
        super().__init__(message)
        self.kind = kind


def name(ref: str) -> str:
    return re.sub(r'[^A-Za-z0-9._-]', '_', ref)[:80]


def assert_unique_names(refs) -> None:
    """name() truncates: two refs sharing 80 characters would share a run directory. Refuse before anything is written
    (2026-10-29's uniqueness check covered the frozen set only; two Codex child sessions of one parent collide)."""
    seen = {}
    for ref in refs:
        if seen.setdefault(name(ref), ref) != ref:
            raise SystemExit(f'directory name collision: {seen[name(ref)]!r} and {ref!r} both map to {name(ref)!r}')


def write_atomic(path: Path, text: str) -> None:
    """Resume state is never left torn: write beside it, then replace."""
    temp = path.with_name(path.name + '.tmp')
    temp.write_text(text, encoding='utf-8')
    temp.replace(path)


def write_status(d: Path, **parts) -> None:
    """DIR/status.json: per-source entries merge into what is there (an early halt or a later invocation never erases an
    earlier source's status); every other part is replaced."""
    path = d / 'status.json'
    try:
        old = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    except ValueError:
        old = {}
    sources = {**(old.get('sources') or {}), **(parts.pop('sources', None) or {})}
    write_atomic(path, json.dumps({**old, **parts, 'sources': sources}, indent=1, ensure_ascii=False))


def json_rows(said: str) -> list:
    """Every JSON object a stage printed, in order."""
    rows = []
    for line in said.split('\n'):
        if line.startswith('{'):
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
    return rows


def last_json(said: str, stage: str) -> dict:
    """The last JSON line a stage printed (one that prints no status); a clear error naming the stage when there is none."""
    rows = json_rows(said)
    if not rows:
        raise StageFailure(f'{stage}: printed no JSON result line')
    return rows[-1]


def result(said: str, status: str, stage: str) -> dict:
    """The last line a stage printed with this status; a clear error naming the stage when it printed none."""
    found = [row for row in json_rows(said) if row.get('status') == status]
    if not found:
        raise StageFailure(f'{stage}: no "{status}" result line in its output')
    return found[-1]


@contextmanager
def group_lock(group: str, inherited=None):
    """One ingest process at a time per group (2026-11-03). A cross-process file lock beside the group's projection log.
    wary.intake.process_lock.locked is not used: it holds a module-wide thread lock for the whole block, and this one is held
    for the run while worker threads take that lock to queue and log."""
    from wary.graph import records
    path = records.record_path(group).with_name('ingest.lock')
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as stream:
        if not stream.seek(0, os.SEEK_END):
            stream.write(b'0')
            stream.flush()
        stream.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            # A nested writer may share the running parent's lock only with its
            # current, matching token. Byte zero remains locked across both.
            stream.seek(1)
            if inherited and secrets.compare_digest(stream.read(), inherited.encode('ascii')):
                yield inherited
                return
            raise SystemExit(f'another ingest process holds group {group} ({path}); one at a time per group')
        try:
            token = secrets.token_hex(24)
            stream.seek(1)
            stream.truncate()
            stream.write(token.encode('ascii'))
            stream.flush()
            yield token
        finally:
            stream.seek(0)
            if os.name == 'nt':
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def messages_of(d: Path, n: str) -> Path:
    """This source's parsed messages: the stage-neutral file prepare writes, else (a layer prepared before it existed)
    the principles layer's copy."""
    neutral = d / 'messages' / f'{n}.json'
    return neutral if neutral.exists() else d / 'principles' / n / 'messages.json'


# One stage subprocess may not run forever: the writer lock is held across the graph-write stages, so a hung child stalls
# every worker (2026-11-03 smell check). The longest honest wait is a model stage waiting out the Flex tier: one call
# waits up to api_billing.FLEX_WAIT_HOURS (WARY_FLEX_WAIT_HOURS overrides) and each attempt can take its own 900 s
# post timeout; STAGE_TIMEOUT_MARGIN_HOURS covers that, the local model, receipts and Neo4j on top of the wait.
STAGE_TIMEOUT_MARGIN_HOURS = 2.0


def stage_timeout(env: dict) -> float:
    """Seconds one stage subprocess may run: the Flex wait limit plus STAGE_TIMEOUT_MARGIN_HOURS."""
    hours = float(_env_get(env, 'FLEX_WAIT_HOURS') or sb.FLEX_WAIT_HOURS)
    return (hours + STAGE_TIMEOUT_MARGIN_HOURS) * 3600


# The wall clock above is sized for an honest Flex wait, so alone it lets a blocked stage hold the writer lock, the group
# lock and the batch lock for hours (for example, a stalled subprocess waiting for an interactive credential prompt).
# So the runner also watches the stage's process tree: CPU time, I/O bytes (pipe output and sockets included)
# and the set of processes. A stage none of that moves for STAGE_STALL_SECONDS is killed as stalled.
# STAGE_STALL_SECONDS = 3600: the longest quiet a working stage is built to have is a Flex wait, one sleep of at most
# api_billing.FLEX_WAIT_MOST (1800 s, and it prints a line before it) followed by a POST blocked up to its 900 s timeout,
# 2700 s; the local model calls (people.py, world_state.py) block up to 1800 s. An hour clears both with 15 minutes spare.
# STAGE_WATCH_SECONDS = 60: how often the tree is sampled; the quiet is counted in samples, not wall time, so hours the
# machine spends asleep (the machine was in Modern Standby until 08:02 during the 2026-11-10 run) are never read as a stall.
# STALLS_IN_A_ROW = 2: a second stall with no finished source between them is the loop failing, not one source's bad luck,
# so the batch stops and queues a review item (anomaly rule: repeated stalls break the loop).
STAGE_STALL_SECONDS = 3600
STAGE_WATCH_SECONDS = 60
STALLS_IN_A_ROW = 2


def tree_activity(proc, seen: dict):
    """What moves when a stage is working: (CPU seconds, I/O bytes, processes) over the child and every descendant it
    has had (`seen`, pid -> create time, kept so a grandchild whose parent died still counts and is still killed). None
    when psutil cannot look, which switches the stall watch off rather than killing a stage it cannot see."""
    try:
        import psutil
    except ImportError:
        return None
    try:
        root = psutil.Process(proc.pid)
        for p in [root, *root.children(recursive=True)]:
            seen.setdefault(p.pid, p.create_time())
    except (psutil.Error, OSError):
        pass
    cpu = io = 0.0
    alive = []
    for pid, created in seen.items():
        try:
            p = psutil.Process(pid)
            if p.create_time() != created:
                continue  # the pid was reused: not ours
            times = p.cpu_times()
            cpu += times.user + times.system
            try:
                c = p.io_counters()
                io += c.read_bytes + c.write_bytes + getattr(c, 'other_bytes', 0)
            except (psutil.AccessDenied, AttributeError):
                pass
            alive.append(pid)
        except (psutil.Error, OSError):
            continue
    return (round(cpu, 3), io, tuple(sorted(alive))) if alive else None


def kill_tree(proc, seen: dict) -> None:
    """The child, its tree, and any descendant seen earlier whose parent link is gone (Git's cmd\\git.exe launcher dies
    first and orphans the real git and its credential helper, which taskkill /T can no longer reach)."""
    if os.name == 'nt':
        subprocess.run(['taskkill', '/PID', str(proc.pid), '/T', '/F'], capture_output=True, check=False)
    proc.kill()
    try:
        import psutil
    except ImportError:
        return
    for pid, created in seen.items():
        try:
            p = psutil.Process(pid)
            if p.create_time() == created:
                p.kill()
        except (psutil.Error, OSError):
            pass


def communicate(cmd: list, cwd: Path, env: dict, timeout: float, label: str) -> subprocess.CompletedProcess:
    """Run a stage to completion, or kill it and its children (a venv launcher on Windows starts the real interpreter as
    a child, so the whole tree goes): at `timeout`, a StageFailure of class transport; when its tree has shown no CPU,
    I/O or process change for STAGE_STALL_SECONDS, one of class stalled. Both name the stage."""
    proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='replace')
    deadline = time.monotonic() + timeout
    seen, last, quiet = {}, None, 0
    quiet_limit = max(1, round(STAGE_STALL_SECONDS / STAGE_WATCH_SECONDS))
    while True:
        try:
            out, err = proc.communicate(timeout=max(0.0, min(STAGE_WATCH_SECONDS, deadline - time.monotonic())))
            break
        except subprocess.TimeoutExpired:
            pass
        why, kind = None, None
        if time.monotonic() >= deadline:
            why, kind = f'{label}: no result within {timeout / 3600:.1f} hours; the stage was killed', 'transport'
        else:
            now = tree_activity(proc, seen)
            quiet = quiet + 1 if now is not None and now == last else 0
            last = now
            if quiet >= quiet_limit:
                why, kind = (f'{label}: stalled, no CPU, I/O or process change for {quiet * STAGE_WATCH_SECONDS / 60:.0f} '
                             f'minutes (STAGE_STALL_SECONDS={STAGE_STALL_SECONDS}); the stage was killed and is retried next '
                             'run'), 'stalled'
        if why:
            kill_tree(proc, seen)
            try:
                proc.communicate(timeout=30)  # drain the pipes; a straggler holding them is abandoned, not waited on
            except subprocess.TimeoutExpired:
                pass
            raise StageFailure(why, kind) from None
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def run(cmd: list, env: dict, cwd: Path = ROOT, *, ok_codes: tuple[int, ...] = (0,)) -> str:
    env = gpu.child_env(env)  # inside the writer lock the child runs under its lease; outside it, it takes its own
    effective_cwd = cwd if cwd.is_dir() else ROOT
    done = communicate([str(c) for c in cmd], effective_cwd, env, stage_timeout(env), Path(str(cmd[1])).name if len(cmd) > 1 else str(cmd[0]))
    if done.returncode not in ok_codes:  # a crash can exit with no output: name the exit code rather than fail on an empty list
        rows = json_rows(done.stdout)
        said = (done.stderr or done.stdout).strip().splitlines()
        # The stage's own class first (prepare.fail), then the loader's structured refusals; a trailing Neo4j INFO
        # message must not hide either from the operator.
        typed = [row for row in rows if row.get('status') == prep.FAILURE_STATUS]
        if typed:
            raise StageFailure(str(typed[-1].get('message'))[:400], typed[-1].get('failure') or 'other')
        failures = [row for row in rows if row.get('status') in (
            'records_error', 'load_error', 'records_refused', 'reconciliation_required')]
        if failures:
            raise StageFailure(json.dumps(failures[-1], ensure_ascii=False)[:1000], 'refused')
        if not said:
            raise StageFailure(f'exit code {done.returncode} ({done.returncode & 0xFFFFFFFF:#x}), no output: '
                               f'{Path(str(cmd[1])).name}', 'transport')
        # A traceback ends with "module.ExceptionType: message"; the type is the structure. api_billing.refusal's
        # own words ("budget: ...") are the one prefix a stage that has not adopted prepare.fail still uses.
        head = re.match(r'([A-Za-z_][\w.]*)(?::|$)', said[-1])
        exc_name = head.group(1).rsplit('.', 1)[-1] if head else ''
        kind = ('nightly_gate' if exc_name == 'NightlyGateClosed' else
                'budget' if said[-1].startswith('budget:') else
                'transport' if done.returncode not in (1, 2) or exc_name in TRANSPORT_TYPES
                else 'other')
        raise StageFailure(said[-1][:400], kind)
    return done.stdout


def saved_response(saved: Path) -> dict:
    """The response a call saved (response.json, or review-call.json's response)."""
    data = json.loads(saved.read_text(encoding='utf-8'))
    return data.get('response', data) if saved.name == 'review-call.json' else data


def failure(saved: Path) -> str:
    """What a failed call returned, from its saved response: error type, HTTP status and the first words of the message,
    for the status line."""
    data = saved_response(saved)
    if saved.name == 'response.json' and data.get('status') == 'completed':
        for filename in ('evidence-refusal.json', 'entity-refusal.json'):
            refusal = saved.with_name(filename)
            if refusal.is_file():
                detail = json.loads(refusal.read_text(encoding='utf-8'))
                if detail.get('reason'):
                    return f"{detail.get('type', 'Refused')}: {detail['reason']}"[:240]
    said = ' '.join(str(data.get(k) or '') for k in ('error_type', 'status', 'status_code', 'message', 'body') if data.get(k))
    return (said or str(data.get('status') or data.get('error') or 'no error recorded'))[:240]


def transport_failed(saved: Path) -> bool:
    """The saved call itself failed (it raised: HTTP error, timeout, dropped connection), as opposed to a response that
    came back incomplete or invalid. The response names the exception type it caught (error_type)."""
    return bool(saved_response(saved).get('error_type'))


def unsaved_send(sub: Path) -> Path | None:
    """principles_extract.send writes sent.json before it posts. A layer folder holding it without response.json was posted
    and never saved: the call may have been served and paid, so the folder is neither rebuilt nor sent again until the
    operator has checked the provider and deleted sent.json."""
    inventory = prep.window_inventory(sub)
    if inventory:
        for row in inventory['windows']:
            child = sub / row['directory']
            marker = child / 'sent.json'
            if marker.exists() and not (child / 'response.json').exists():
                return marker
    marker = sub / 'sent.json'
    return marker if marker.exists() and not (sub / 'response.json').exists() else None


def needs_review(marker: Path) -> StageFailure:
    return StageFailure(f'{marker.parent.name} needs review: {marker} says a call was posted but no response was saved, so it '
                        'may have been paid; check the provider before deleting sent.json', 'refused')


def span_refused(saved: Path) -> bool:
    """Return True when a saved stage failed due to SpanRefused evidence validation."""
    if (saved.parent / 'evidence-refusal.json').is_file():
        return True
    reason = failure(saved).lower()
    return 'spanrefused' in reason or 'evidence span' in reason


def retry_transport(saved: Path, kept: Path, *also: str) -> bool:
    """A call saved by an earlier run that failed in transport (or once on SpanRefused) is set aside under a new name
    (kept in DIR/failed-calls, outside the layer folder prepare rebuilds) and asked again, bounded to one retry.
    Other content/schema failures are left untouched."""
    inventory = prep.window_inventory(saved.parent) if saved.name == 'response.json' else None
    if inventory:
        retried = False
        for row in inventory['windows']:
            retried = retry_transport(saved.parent / row['directory'] / saved.name,
                                      kept / row['directory'], *also) or retried
        return retried
    key = str(saved)
    with RETRY_LOCK:
        if key in RETRIED or not saved.exists():
            return False
        is_transport = transport_failed(saved)
        is_span = (not is_transport) and span_refused(saved) and not (kept / f'{saved.stem}.failed-1{saved.suffix}').exists()
        if not (is_transport or is_span):
            return False
        RETRIED.add(key)
    kept.mkdir(parents=True, exist_ok=True)
    n = 1
    while (kept / f'{saved.stem}.failed-{n}{saved.suffix}').exists():
        n += 1
    extra_artifacts = ('evidence-refusal.json', 'validation.json') if is_span else ()
    for each in (saved.name, *also, *extra_artifacts):
        if (saved.parent / each).exists():
            (saved.parent / each).rename(kept / f'{Path(each).stem}.failed-{n}{Path(each).suffix}')
    return True


def ceiling(request: Path, provider: str | None = None) -> float:
    inventory = prep.window_inventory(request.parent)
    if inventory:
        return sum(ceiling(request.parent / row['directory'] / 'request.json', provider)
                   for row in inventory['windows']
                   if not (request.parent / row['directory'] / 'response.json').exists())
    body = json.loads(request.read_text(encoding='utf-8'))
    return sb.ceiling(sb.input_chars(body), body['max_output_tokens'], CHARS_PER_TOKEN,
                      model=body['model'], provider=provider)


def prepare(ref: str, d: Path, env: dict, keep=(), *, strict_scrub: bool = False) -> dict:
    dirs = {layer: d / layer / name(ref) for layer in LAYERS}
    for sub in dirs.values():  # before any folder is rebuilt: one posted and unsaved call holds the whole source
        if sub not in keep and unsaved_send(sub):
            raise needs_review(unsaved_send(sub))
    for layer, sub in dirs.items():
        if (not (sub / 'response.json').exists() and sub not in keep
                and not prep.window_sent(sub)):  # preserve paid per-window outputs on resume
            # Preparing is free: an unsent request is rebuilt each time, so a prompt or cut changed since is what goes.
            if sub.exists():
                shutil.rmtree(sub)
            cmd = [GRAPHITI, EXTRACT, '--layer', layer, '--prepare', ref, '--output', sub]
            if strict_scrub:
                cmd.append('--strict-scrub')
            run(cmd, env, SUBPROCESS_CWD)
    return dirs


def entity_layers(ref: str, d: Path, args, env: dict, dirs: dict):
    """Read existing identities once, then let each core pass see the preceding accepted readings.

    Context and source are immutable per stage once a request is sent. Resumption uses those same snapshots;
    changing an earlier accepted reading requires a new run instead of silently changing a paid later request.
    """
    from wary.extract import entity_binding as binding
    from wary.graph import records
    n = name(ref)
    prepared = messages_of(d, n)
    messages = json.loads(prepared.read_text(encoding='utf-8'))
    folder = d / 'entity-context' / n
    folder.mkdir(parents=True, exist_ok=True)
    initial = folder / '00-existing.json'
    if not initial.exists():
        with WRITER:
            run([GRAPHITI, ENTITY_BINDING, 'prepare', '--ref', ref, '--messages', prepared,
                 '--group', args.group, '--output', initial], env, SUBPROCESS_CWD)
    manifest = json.loads(initial.read_text(encoding='utf-8'))
    binding.validate_manifest(manifest, ref, messages)
    if manifest['group'] != args.group:
        raise StageFailure('entity context belongs to another destination group')
    manifests, early = {}, {}
    for number, layer in enumerate(('governing', 'principles', 'standing', 'open'), 1):
        snapshot = folder / f'{number:02d}-{layer}.json'
        if snapshot.exists():
            if json.loads(snapshot.read_text(encoding='utf-8')) != manifest:
                raise StageFailure(f'{layer}: earlier accepted context changed; use a new run directory')
        else:
            write_atomic(snapshot, json.dumps(manifest, indent=1, ensure_ascii=False))
        manifests[manifest['manifest_digest']] = manifest
        stage_env = dict(env)
        _env_set(stage_env, 'ENTITY_CONTEXT', str(snapshot.resolve()))
        sub = d / layer / n
        if layer in dirs:
            if (sub / 'response.json').exists() or prep.window_sent(sub):
                pinned = sub / 'entity-context.json'
                if not pinned.exists() or json.loads(pinned.read_text(encoding='utf-8')) != manifest:
                    raise StageFailure(f'{layer}: saved response used a different entity context; use a new run directory')
                if not (sub / 'response.json').exists():
                    run([STAGE_PYTHON, EXTRACT, '--output', sub], stage_env)
            else:
                # prepare() made the baseline request to establish admitted messages and the initial cost estimate.
                # No call has been sent, so replace that request with this stage's exact accepted context.
                if sub.exists():
                    if not sub.resolve().is_relative_to(d.resolve()) or unsaved_send(sub):
                        raise StageFailure(f'{layer}: cannot replace an unowned or sent request directory')
                    shutil.rmtree(sub)
                prep_cmd = [GRAPHITI, EXTRACT, '--layer', layer, '--prepare', ref, '--output', sub]
                if getattr(args, 'strict_scrub', False):
                    prep_cmd.append('--strict-scrub')
                run(prep_cmd, stage_env, SUBPROCESS_CWD)
                run([STAGE_PYTHON, EXTRACT, '--output', sub], stage_env)
            status = json.loads((sub / 'run.json').read_text(encoding='utf-8'))['status']
            if status != 'FINISHED':
                raise StageFailure(f'{layer} call {status}: {failure(sub / "response.json")}',
                                   'transport' if transport_failed(sub / 'response.json') else 'other')
            edits = sub / 'review-edits.json'
            if not edits.exists() and not args.manual_review:
                write_atomic(edits, json.dumps(dict(
                    reviewer='none: adoptions code-checked in records.accept',
                    edits=[], unsure=[]), indent=1))
            if not edits.exists():
                return dict(next='review', awaiting_review=[layer]), None
            if records.add_back_pending(sub):
                (sub / 'accepted.json').unlink()
                (d / 'combined' / n / 'accepted.json').unlink(missing_ok=True)
            if not (sub / 'accepted.json').exists():
                run([GRAPHITI, EXTRACT, '--accept', '--output', sub], stage_env)
        else:
            script = STANDING if layer == 'standing' else OPEN
            said = run([STAGE_PYTHON, script, 'stage', ref, prepared, '--run', d], stage_env)
            completed = Future()
            completed.set_result(said)
            early[layer] = completed
        accepted = json.loads((sub / 'accepted.json').read_text(encoding='utf-8'))
        # A successful command alone cannot vouch for the context read by a saved extraction.
        if manifest['manifest_digest'] not in (accepted.get('entity_manifests') or {}):
            raise StageFailure(f'{layer}: accepted artifact lacks its exact entity-context receipt')
        if layer in dirs:
            accepted = records.refresh_graphability(sub / 'accepted.json', messages, group=args.group)
        manifest = binding.extend_manifest(manifest, accepted, messages, args.group)
    manifests[manifest['manifest_digest']] = manifest
    return None, dict(early=early, manifests=manifests, final=manifest)


def source(ref: str, d: Path, args, env: dict, projected: dict | None = None, grown: bool = False,
           initial_complexity: dict | None = None) -> dict:
    """One source through every stage. projected: this source's committed projection row when this revision is already
    in the group, so a resume enters at the modules: re-projecting is refused once a module has added to the records
    (project_names, correction kinds), and the stages before it only feed projection. grown: an earlier revision of the
    source is committed and its hash has changed since, so its new messages may be all that is processed."""
    from wary.extract import increment
    n, out = name(ref), dict(ref=ref)
    if initial_complexity is not None:
        out['complexity'] = initial_complexity
    # A grown source (wary/extract/increment.py): reconciled once per run directory with
    # the group's committed episodes, before anything is prepared; the plan then holds for every stage and any resume.
    # --whole asks the whole source again (a prompt change).
    if grown and not args.whole and not increment.path(d, ref).exists():
        run([GRAPHITI, INCREMENT, 'known', ref, '--run', d], env, SUBPROCESS_CWD)
    plan = increment.read(d, ref)
    made = None
    if increment.path(d, ref).exists():
        made = json.loads(increment.path(d, ref).read_text(encoding='utf-8'))
        out['increment'] = dict(mode=made['mode'], covered=len(made['covered']), new=len(made['new']),
                                context=len(made.get('context') or []))
        if grown and not args.whole and made['mode'] == 'unchanged' and not made['new']:
            personal_pin = json.loads(_env_get(env, 'PERSONAL_SOURCE_PIN') or '{}')
            if (made.get('ref') != ref or made.get('group') != args.group or not made.get('dialogue_sha256')
                    or (personal_pin and personal_pin['dialogue_sha256'] != made['dialogue_sha256'])):
                raise StageFailure('unchanged increment lacks matching dialogue/target evidence; start a new run', 'refused')
            return dict(out, next='unchanged')
    dirs = prepare(ref, d, env, strict_scrub=bool(getattr(args, 'strict_scrub', False)))
    if plan and made is not None:
        prepared_path = messages_of(d, n)
        if prepared_path.exists():
            prepared_msgs = json.loads(prepared_path.read_text(encoding='utf-8'))
            eff = source_complexity.analyze_messages(
                prepared_msgs,
                ref=ref,
                source_family=(initial_complexity or {}).get('source_family'),
                new_indices=plan['new'],
                context_indices=plan.get('context'),
                full_total_messages=(initial_complexity or {}).get('total_messages') or made.get('messages'),
                full_user_messages=(initial_complexity or {}).get('user_messages'),
                full_raw_chars=(initial_complexity or {}).get('raw_chars'),
            )
            out['complexity'] = eff.to_dict()
    unsent = [sub / 'request.json' for sub in dirs.values() if not (sub / 'response.json').exists()]
    route_provider = (_env_get(env, 'PROVIDER') or '').strip().lower() or None
    out['ceiling'] = round(sum(ceiling(request, route_provider) for request in unsent), 4)
    if args.dry_run:
        return dict(out, next='send' if unsent else 'review')
    # The standing and open layers read only the prepared messages, so they run beside the governing and principles
    # calls instead of after them; combine and the open merge wait for their results below.
    # Each stage still skips a call whose output is saved.
    # First, as before any call: a saved failure is set aside for its one retry, and one posted but unsaved call holds
    # the whole source, so nothing is sent beside it.
    for layer, sub in dirs.items():
        retry_transport(sub / 'response.json', d / 'failed-calls' / layer / n, 'run.json', 'output.txt', 'sent.json')
        if unsaved_send(sub):
            raise needs_review(unsaved_send(sub))
    if _env_get(env, 'ENTITY_BINDING') == '1':
        waiting, context = entity_layers(ref, d, args, env, dirs)
        if waiting:
            return dict(out, **waiting)
        return _extract_and_project(ref, d, args, env, projected, n, out, plan, dirs, context['early'], context)
    with ThreadPoolExecutor(max_workers=2) as beside:
        early = dict(standing=beside.submit(run, [STAGE_PYTHON, STANDING, 'stage', ref, messages_of(d, n), '--run', d], env),
                     open=beside.submit(run, [STAGE_PYTHON, OPEN, 'stage', ref, messages_of(d, n), '--run', d], env))
        return _extract_and_project(ref, d, args, env, projected, n, out, plan, dirs, early)


def _extract_and_project(ref, d, args, env, projected, n, out, plan, dirs, early, entity_context=None) -> dict:
    """source() after preparation; split out 2026-11-06 so the early layer calls are always waited for, whichever
    return is taken. Unchanged except that standing and open take their already-started results."""
    from wary.extract import increment
    for layer, sub in dirs.items():
        kept = d / 'failed-calls' / layer / n
        # A failure saved by an earlier run: set aside with its sent.json (the saved failure is the record of that call, which
        # the ledger charged), so the one retry may post. Without a saved response, sent.json alone is an unsaved call.
        retry_transport(sub / 'response.json', kept, 'run.json', 'output.txt', 'sent.json')
        if unsaved_send(sub):
            raise needs_review(unsaved_send(sub))
        if not (sub / 'response.json').exists():
            run([STAGE_PYTHON, EXTRACT, '--output', sub], env)
        status = json.loads((sub / 'run.json').read_text(encoding='utf-8'))['status']
        if status != 'FINISHED':
            is_tx = transport_failed(sub / 'response.json')
            can_retry = is_tx or (span_refused(sub / 'response.json') and not (kept / 'response.failed-1.json').exists())
            hint = (
                'rerun to retry once (a failed response is kept in failed-calls/)'
                if can_retry
                else f'saved content/validation refusal in {sub}; inspect before clearing response.json/run.json/sent.json to re-ask'
            )
            return dict(out, next='send', error_class='transport' if is_tx else 'other',
                        error=f'{layer} call {status}: {failure(sub / "response.json")}; {hint}')
    for layer, sub in dirs.items():
        # Automated review is skipped by default; an empty edit set stands in while records.accept's code check
        # confirms owner adoptions. A human review-edits.json is never replaced, and --manual-review still waits for one.
        if not (sub / 'review-edits.json').exists() and not args.manual_review:
            (sub / 'review-edits.json').write_text(json.dumps(dict(
                reviewer='none: adoptions code-checked in records.accept',
                edits=[], unsure=[]), indent=1), encoding='utf-8')
    for layer, sub in dirs.items():  # a failed review call leaves review-call.json and no edits: an error, not a wait
        if not (sub / 'review-edits.json').exists() and (sub / 'review-call.json').exists():
            is_tx = transport_failed(sub / 'review-call.json')
            hint = (
                'rerun to retry once (a failed response is kept in failed-calls/)'
                if is_tx
                else f'saved review refusal in {sub}; inspect review-call.json before retrying'
            )
            return dict(out, next='review', error_class='transport' if is_tx else 'other',
                        error=f'{layer} review call FAILED: {failure(sub / "review-call.json")}; {hint}')
    waiting = [layer for layer, sub in dirs.items() if not (sub / 'review-edits.json').exists()]
    if waiting:
        return dict(out, next='review', awaiting_review=waiting)
    from wary.graph import records
    for sub in dirs.values():
        if records.add_back_pending(sub):  # Owner approved adding a rejected record back: accept and combine again
            (sub / 'accepted.json').unlink()
            (d / 'combined' / n / 'accepted.json').unlink(missing_ok=True)
        if not (sub / 'accepted.json').exists():
            run([GRAPHITI, EXTRACT, '--accept', '--output', sub], env)
        elif not entity_context:
            full_messages = sub / 'entity-source-messages.json'
            checkpoint_messages = full_messages if full_messages.is_file() else sub / 'messages.json'
            records.refresh_graphability(sub / 'accepted.json', json.loads(checkpoint_messages.read_bytes()),
                                         group=args.group)
    prepared = messages_of(d, n)
    # The modules read a grown source's new messages only; the layers above and below read them after earlier context.
    fresh = d / 'messages' / f'{n}.new.json' if plan else prepared
    # The standing layer (REQUIREMENT, PREFERENCE, COMMITMENT; layer_standing.py): one logged call per window, outside the
    # lock, skipped once its accepted.json exists; combine takes it as the fifth layer.
    said = early['standing'].result()  # started beside the governing and principles calls
    stood = result(said, 'standing_extracted', 'standing')
    early['open'].result()
    combined = d / 'combined' / n / 'accepted.json'
    held = []
    for layer, prefix in (('governing', ''), ('principles', 'P'), ('standing', 'T'), ('open', 'O')):
        stage = json.loads((d / layer / n / 'accepted.json').read_text(encoding='utf-8'))
        for row in stage.get('refused', []):
            if row.get('refusal_code') in records.GRAPHABILITY_REFUSALS:
                key = row['key']
                merged_key = prefix + key.removeprefix('K') if prefix else key
                held.append(dict(layer=layer, key=key, combined_key=merged_key, reason=row['refusal_code']))
    if held:
        out['held_for_review'] = held
    # An earlier checkout could have merged an ungraphable row and then failed preflight. A resume
    # rebuilds that derived artifact from the pinned layer receipts, without asking for new extraction.
    rebuild = not combined.exists()
    if held and not rebuild:
        prior = json.loads(combined.read_text(encoding='utf-8'))
        held_keys = {row['combined_key'] for row in held}
        rebuild = (prior.get('graphability_group') != args.group
                   or any(row['key'] in held_keys for row in prior['records']))
    if rebuild:
        with WRITER:
            run([GRAPHITI, COMBINE, d / 'combined', d / 'principles', d / 'governing', n, d / 'standing'], env)
    # The open layer (QUESTION by default; layer_open.py): one logged call
    # per window outside the lock, skipped once its accepted.json exists; merge adds its records to the combined
    # artifact once, before projection, so the source keeps one revision.
    with WRITER:
        run([GRAPHITI, OPEN, 'merge', combined, d / 'open' / n / 'accepted.json', prepared], env, SUBPROCESS_CWD)
    side_context_args = []
    if entity_context:
        art = json.loads(combined.read_text(encoding='utf-8'))
        art['entity_manifests'] = {**(art.get('entity_manifests') or {}), **entity_context['manifests']}
        art.setdefault('entity_context_current', entity_context['final'])
        write_atomic(combined, json.dumps(art, indent=1, ensure_ascii=False))
    layered = json.loads(combined.read_text(encoding='utf-8')).get('layers', {})
    missing = [layer for layer in ('standing', 'open') if layer not in layered]
    if missing:  # a combined artifact from before these layers: re-merge it (no model call), and re-project if projected
        return dict(out, next='combine', error=f'combined artifact lacks the {", ".join(missing)} layer(s); remove '
                                               f'combined/{n}/accepted.json to re-merge')
    if plan:  # a grown source's revision holds only records citing a new message: the rest re-extract what it has
        with WRITER:
            art = json.loads(combined.read_text(encoding='utf-8'))
            if 'increment' not in art:
                kept, dropped = increment.restrict(art, plan['new'])
                kept['increment'] = dict(covered=len(plan['covered']), new=plan['new'], context=plan['context'],
                                         dropped=[r['key'] for r in dropped])
                write_atomic(d / 'increment' / f'{n}.dropped.json', json.dumps(dropped, indent=1, ensure_ascii=False))
                write_atomic(combined, json.dumps(kept, indent=1, ensure_ascii=False))
        out['increment']['dropped'] = len(json.loads(combined.read_text(encoding='utf-8'))['increment']['dropped'])
    clean_lenses = _clean_lenses_for(args, env)
    use_legacy_lenses = _legacy_lenses_enabled(args, env)
    skip_legacy_project_context = ('project' in clean_lenses) and not use_legacy_lenses
    skip_legacy_world = ('world' in clean_lenses) and not use_legacy_lenses
    clean_lens_info = {}
    if clean_lenses:
        lens_artifacts = []
        for lens in clean_lenses:
            stage_cmd = [STAGE_PYTHON, LENSES, 'stage', lens, ref, fresh, '--run', d, '--group', args.group]
            if lens == 'project':
                with WRITER:
                    run([GRAPHITI, LENSES, 'known', ref, '--run', d, '--group', args.group], env, SUBPROCESS_CWD)
                stage_cmd += ['--known-file', d / 'project' / n / 'known.json']
            said = run(stage_cmd, env)
            clean_lens_info[lens] = result(said, f'{lens}_extracted', lens)
            lpath = d / lens / n / 'accepted.json'
            lens_artifacts.append(lpath)
            lstage = json.loads(lpath.read_text(encoding='utf-8'))
            for row in lstage.get('refused', []):
                if row.get('refusal_code') in records.GRAPHABILITY_REFUSALS:
                    held.append(dict(layer=lens, key=row.get('key', ''), combined_key=row.get('key', ''),
                                     reason=row['refusal_code']))
        if held:
            out['held_for_review'] = held
        with WRITER:
            run([GRAPHITI, LENSES, 'merge', combined, prepared, *lens_artifacts], env, SUBPROCESS_CWD)
            if entity_context:
                from wary.extract import entity_binding as binding
                art = json.loads(combined.read_text(encoding='utf-8'))
                manifest = art.get('entity_context_current')
                if manifest:
                    side = binding.rebase_manifest(manifest, json.loads(fresh.read_text(encoding='utf-8')), ref=ref)
                    current = binding.extend_manifest(side, art, json.loads(prepared.read_text(encoding='utf-8')), side['group'])
                    if current != manifest:
                        art['entity_context_current'] = current
                        art.setdefault('entity_manifests', {})[current['manifest_digest']] = current
                        write_atomic(combined, json.dumps(art, indent=1, ensure_ascii=False))
        out['clean_lenses'] = clean_lens_info
    if clean_lenses:
        # A merge makes a new revision of a source this group may already hold (same source hash): it is projected
        # again rather than taken as done. The revision is records.plan's own digest of the artifact.
        from wary.graph import records
        merged_revision = records.digest(json.dumps(json.loads(combined.read_text(encoding='utf-8')), sort_keys=True))
        if projected and projected.get('revision') != merged_revision:
            projected = None
    if entity_context:
        from wary.extract import entity_binding as binding
        art = json.loads(combined.read_text(encoding='utf-8'))
        side = binding.rebase_manifest(art['entity_context_current'], json.loads(fresh.read_text(encoding='utf-8')))
        side_path = d / 'entity-context' / n / '07-side-layers.json'
        if side_path.exists() and json.loads(side_path.read_text(encoding='utf-8')) != side:
            raise StageFailure('side-layer context changed; use a new run directory')
        write_atomic(side_path, json.dumps(side, indent=1, ensure_ascii=False))
        side_context_args = ['--entity-context', side_path]
    # Optional reaction inference (star_infer.py when present): one logged call per press, skipped once answered.
    if STAR_INFER.exists():
        run([STAGE_PYTHON, STAR_INFER, combined, prepared], env)
    combined_art = json.loads(combined.read_text(encoding='utf-8'))
    if (combined_art.get('source_pin') or {}).get('scrubbed') and not combined_art.get('scrubbed'):
        post_cmd = [
            STAGE_PYTHON, '-B', '-m', 'wary.intake.scrub', 'post-check',
            '--combined', combined, '--messages', prepared, '--ref', ref,
            '--allow-extraction-route',
        ]
        if getattr(args, 'deterministic_scrub_only', False):
            post_cmd.append('--deterministic-only')
        if getattr(args, 'send_cloud', False):
            post_cmd.append('--send-cloud')
        if getattr(args, 'no_screen_rules', False):
            post_cmd.append('--no-screen-rules')
        run(post_cmd, env)
    identity_context = getattr(args, 'identity_context', 'legacy') or 'legacy'
    source_manifest_path = None
    if identity_context != 'legacy':
        source_manifest_path = d / 'messages' / f'{n}.identity-source-manifest.json'
        pin_doc = combined_art.get('source_pin')
        if not isinstance(pin_doc, dict):
            pin_path = prepared.with_suffix('.source-pin.json')
            pin_doc = json.loads(pin_path.read_text(encoding='utf-8')) if pin_path.is_file() else {}
        manifest_doc = dict(
            ref=ref,
            source_sha256=pin_doc.get('source_sha256'),
            source_pin=pin_doc,
            source_selection=_env_get(env, 'LOCAL_SOURCES') or getattr(args, 'selection', None),
        )
        env_snap = (_env_get(env, 'SOURCE_SNAPSHOT') or '').strip()
        if env_snap and Path(env_snap).is_file():
            manifest_doc['source_snapshot_path'] = str(Path(env_snap).resolve())
        source_manifest_path.parent.mkdir(parents=True, exist_ok=True)
        temp_manifest = source_manifest_path.with_name(source_manifest_path.name + '.tmp')
        with temp_manifest.open('w', encoding='utf-8', newline='\n') as stream:
            stream.write(json.dumps(manifest_doc, indent=2, ensure_ascii=False) + '\n')
        temp_manifest.replace(source_manifest_path)
    identity_context_args = (
        ['--identity-context', identity_context, '--source-manifest', source_manifest_path]
        if identity_context != 'legacy' else []
    )
    for _ in range(4):  # resolve_pending judges what is pending now; a judged pair can open the next candidate
        said = run([sys.executable, '-I', '-B', IDENTITY, combined, *identity_context_args], env)
        if 'pending pairs 0' in said:
            break
    else:
        return dict(out, next='identity', error='identity judgments still pending after 4 rounds')
    # Who an ambiguous first name means (wary-person, people.py): local model reads the conversation, code checks
    # its quote, and projection writes the record under the decided person; undecided names go to the morning report.
    messages = prepared
    if projected:
        last = dict(projected['written'], revision=projected['revision'], status='records_committed')
    else:
        if PEOPLE.exists():
            with WRITER:
                said = run([GRAPHITI, PEOPLE, 'known', ref, combined, '--run', d], env, SUBPROCESS_CWD)
            if result(said, 'people_known', 'people')['ambiguous']:
                run([STAGE_PYTHON, PEOPLE, 'ask', ref, messages, '--run', d], env)  # takes the GPU itself (gpu.py)
                run([STAGE_PYTHON, PEOPLE, 'decide', ref, messages, '--run', d], env)
        with WRITER:
            said = run([GRAPHITI, PROJECTOR, '--profile', _env_get(env, 'PROFILE', 'local'), '--allow-load', '--ref', ref, '--records',
                        combined, *identity_context_args], env, SUBPROCESS_CWD)
        rows = json_rows(said)
        if len(rows) < 2:
            raise StageFailure('project: projector printed no result rows')
        last = rows[-2]
        if last.get('status') != 'records_committed':
            return dict(out, next='project', error=str(last)[:400])
    # Deterministic PROJECT-segment propagation in wary/graph/records.py replaces the retired project assignment pass.
    placed = None
    # Optional email pass (wary-email, email_pass.py when installed): code only, from prepared messages,
    # so admission, the cut and Scrub already apply. Idempotent: a rerun writes nothing twice.
    mail, served = None, None
    if EMAILS.exists():
        with WRITER:
            said = run([GRAPHITI, EMAILS, 'write', ref, fresh], env, SUBPROCESS_CWD)
        mail = result(said, 'emails_committed', 'emails')
        # Which project each pasted thread serves (wary-email-project, email_project.py when installed): one logged
        # call per thread not yet linked, the model half outside the lock. Only for a source that carried emails.
        if mail['found'] and EMAIL_PROJECTS.exists():
            messages = fresh
            with WRITER:
                run([GRAPHITI, EMAIL_PROJECTS, 'known', '--run', d], env, SUBPROCESS_CWD)
            run([STAGE_PYTHON, EMAIL_PROJECTS, 'ask', ref, messages, '--run', d], env)
            with WRITER:
                said = run([GRAPHITI, EMAIL_PROJECTS, 'write', ref, messages, '--run', d], env, SUBPROCESS_CWD)
            served = result(said, 'email_projects_committed', 'email')
            # A thread missing from the group is a pipeline fault (the email stage did not write it): the source stops. A
            # quote the code could not find is queued for operator review like a refused placement and not a stop, so
            # the source's later stages still run.
            missing = [r for r in served['refused'] if r.get('reason', '').startswith('thread not in the group')]
            if missing:
                return dict(out, next='email_projects', error=f"email project links refused: {missing}"[:400])
            for r in served['refused']:
                subject = (f"email thread: {r['topic']}" if r.get('project') else
                           f"the purpose {owner.owner_name()} had for email thread: {r['topic']}")
                review_queue.add('unplaced', ref, r['reason'], key=f"{r['topic']}:{r.get('project') or 'purpose'}",
                                 item=dict(r, subject=subject), where=review_queue.relative(d),
                                 receipt_id=r.get('receipt_id') or r.get('mlflow_run'),
                                 group=args.group)
    # Saved links, fetched page summaries, encounter labels and article passages (wary-link; disable via links.enabled: false):
    # model half outside the writer lock from the same prepared messages and charged to this run's ledger; writes under it.
    staged, linked = None, None
    if _links_active():
        said = run([STAGE_PYTHON, LINKS, 'stage', ref, fresh, '--run', d / 'links', *side_context_args], env)
        staged = result(said, 'links_extracted', 'links')
        if staged.get('saves', 0) > 0:
            with WRITER:
                said = run([GRAPHITI, LINKS, 'write', ref, '--run', d / 'links'], env, SUBPROCESS_CWD)
            linked = result(said, 'links_committed', 'links')
        else:
            linked = dict(references=0, reactions=0, passages=0, refused=[], near_misses=[])
        if linked.get('held'):
            return dict(out, next='links', error=f"link records refused: {linked['refused']}"[:400])
        for r in linked['refused']:
            review_queue.add('unplaced', ref, r.get('reason', 'reaction refused'),
                             key=f"reaction:{r.get('target') or r.get('native_id') or r.get('message') or ''}",
                             item=dict(r, subject=r.get('target') or 'reaction'),
                             where=review_queue.relative(d), group=args.group)

    def _run_world():
        if skip_legacy_world or not WORLD.exists():
            return None, None
        said = run([STAGE_PYTHON, WORLD, 'stage', ref, fresh, '--run', d / 'world', *side_context_args], env)
        now = result(said, 'world_extracted', 'world')
        with WRITER:
            said = run([GRAPHITI, WORLD, 'write', ref, '--run', d / 'world'], env, SUBPROCESS_CWD)
        committed = result(said, 'world_committed', 'world')
        return now, committed

    def _summary(owned_now, owned, *, philosophy_info, project_context_info):
        return dict(
            out, next='done', revision=last['revision'], written={k: last[k] for k in ('episodes', 'edges')},
            standing=dict(records=stood['records'], refused=stood.get('refused')),
            projects=dict({k: placed[k] for k in ('placed', 'part_of')}, refused=placed['refused']) if placed is not None else None,
            emails={k: mail[k] for k in ('emails', 'episodes', 'edges', 'threads')} if mail is not None else None,
            email_projects={k: served[k] for k in ('links', 'unlinked')} if served else None,
            links=(dict(saves=staged['saves'], unread=staged['unread'],
                        **{k: linked[k] for k in ('references', 'reactions', 'passages')},
                        near_misses=len(linked['near_misses'])) if linked is not None else None),
            world_state=(dict(facts=owned_now.get('facts'), refused_in_extraction=owned_now.get('refused', 0),
                              edges=owned['edges'], existing=owned['existing'], closed=owned['closed'],
                              near_misses=len(owned['near_misses'])) if owned is not None else None),
            philosophy=philosophy_info,
            project_context=project_context_info,
        )

    # Optional world-state pass (wary-world, optional world_state extension when installed): skipped when clean-room world lens ran.
    owned_now, owned = _run_world()
    if owned is not None and owned['changed']:
        return dict(out, next='world_state', error=f"world-state edges changed: {owned['changed']}"[:400])
    # Optional project-context pass (wary-project-context, optional project_context extension): skipped when clean-room project lens ran.
    context_read, context = None, None
    if not skip_legacy_project_context and PROJECT_CONTEXT.exists():
        pc = d / 'project-context'
        messages = fresh
        with WRITER:
            run([GRAPHITI, PROJECT_CONTEXT, 'known', '--run', pc, '--ref', ref], env, SUBPROCESS_CWD)
        said = run([STAGE_PYTHON, PROJECT_CONTEXT, 'stage', ref, messages, '--run', pc, '--use-known'], env)
        context_read = result(said, 'project_context_extracted', 'project')
        with WRITER:
            said = run([GRAPHITI, PROJECT_CONTEXT, 'project', '--run', pc, '--ref', ref, '--pipeline'], env, SUBPROCESS_CWD)
        context = result(said, 'project_context_committed', 'project')
        if context['refused']:
            return dict(out, next='project_context', error=f"project context refused: {context['refused']}"[:400])
    return _summary(
        owned_now, owned,
        philosophy_info=(dict(clean_lens=True) if 'philosophy' in clean_lenses else None),
        project_context_info=(
            dict(clean_lens=True) if skip_legacy_project_context else (
                dict(facets=context['facets'], existing=context['existing'],
                     superseded=context['superseded'],
                     refused_in_extraction=context_read['refused']) if context is not None else None
            )
        ),
    )


def scrubbed(ref: str, d: Path, env: dict) -> dict:
    """A Scrub-flagged source is never extracted: it gets a note-only artifact, and the projector stores just the
    Scrub-approved activity note, written and reviewed by the local model (scrub.py; runtime_profile.scrub_source)."""
    from wary.graph import records
    note = d / 'scrub-notes' / name(ref) / 'accepted.json'
    if not note.exists():
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text(json.dumps(dict(
            contract=records.CONTRACT, upgraded_from=None, flags=[], ref=ref, extractor='none: Scrub-flagged source, note only',
            extraction_run=None, raw_sha256=None, edits_sha256=None, rejected=[], records=[],
            coverage_gaps='Scrub-flagged source: only the Scrub-approved activity note is stored; no records.'),
            indent=1), encoding='utf-8')
    with WRITER:
        said = run([GRAPHITI, PROJECTOR, '--profile', _env_get(env, 'PROFILE', 'local'), '--allow-load', '--ref', ref, '--records', note],
                   env, SUBPROCESS_CWD)
    last = [json.loads(line) for line in said.split('\n') if line.startswith('{')]
    if any(x.get('status') == 'records_committed' for x in last):
        return dict(ref=ref, next='done', disposition='scrubbed', note_only=True)
    return dict(ref=ref, next='scrub', disposition='scrub_flagged', error=str(last[-1:])[:300])


def related_path(group: str) -> Path:
    """Logical ids a completed relation stage has covered in this group, beside its projection log. A record is
    covered once relation_pass judged it (or found nothing earlier to judge it against) and the stage that judged it
    finished applying; anything committed and not covered is related by the next stage, whichever run loaded it.
    Logical, not record, ids: a record id names its source's revision, so re-projecting a grown source would make
    every claim it carried look new (AGENTS.md: anchor on the identity that survives re-extraction)."""
    from wary.graph import records
    return records.record_path(group).with_name('related.json')


def active_relation_path(group: str) -> Path:
    """Group-wide owner of an unfinished relation stage; run-local state alone cannot prevent another run bypassing it."""
    return related_path(group).with_name('relations-active.json')


def relations(d: Path, args, env: dict) -> dict | None:
    """The legacy writer is retired. Its pinned review must be reconciled before new writes."""
    markers = [p for p in (d / 'relations/active.json', active_relation_path(args.group)) if p.exists()]
    if markers:
        return dict(status='retired_stage_pending', markers=[str(path) for path in markers],
                    reason='An unfinished legacy relation review pins this graph snapshot. '
                           'Reconcile the saved review and archive its markers before resuming ingestion.')
    return None

def currency(d: Path, args, env: dict) -> dict:
    """The currency stage in the mode asked: select reads the graph (pairs only); judge selects again and asks one
    Decisions question per pair under its own cap, then writes the review file; apply writes only the reviewed file's
    replaces and suspends, under the writer lock. Nothing here calls the legacy relation stages."""
    out = Path(args.currency_run).resolve() if getattr(args, 'currency_run', None) else d / 'currency'
    said = {}
    if args.currency in ('select', 'judge') or not (out / 'pairs.json').exists():
        select_cmd = [GRAPHITI, CURRENCY, 'select', '--group', args.group, '--run', out,
                      '--embedding-k', args.currency_embedding_k,
                      '--group-k', getattr(args, 'currency_group_k', 0)]
        if getattr(args, 'currency_max_pairs', None) is not None:
            select_cmd += ['--max-pairs', args.currency_max_pairs]
        if getattr(args, 'currency_since', None):
            select_cmd += ['--since', args.currency_since]
        if getattr(args, 'currency_include_project_state', False):
            select_cmd.append('--include-project-state')
        if getattr(args, 'currency_include_state_events', False):
            select_cmd.append('--include-state-events')
        said['select'] = last_json(run(select_cmd, env, SUBPROCESS_CWD), 'currency select')
    if args.currency == 'judge':
        judge_cmd = [STAGE_PYTHON, CURRENCY, 'judge', '--run', out, '--dollars', args.currency_dollars,
                     '--calls', args.currency_calls]
        if getattr(args, 'currency_max_tokens', None) is not None:
            judge_cmd += ['--max-tokens', args.currency_max_tokens]
        if getattr(args, 'currency_reasoning_effort', None):
            judge_cmd += ['--reasoning-effort', args.currency_reasoning_effort]
        judged = run(judge_cmd, env)
        said['judge'] = last_json(judged, 'currency judge')
        # Exit 2 on `currency review` means review.json/review.md were written with missing_families held (not a crash).
        review_cmd = [GRAPHITI, CURRENCY, 'review', '--group', args.group, '--run', out]
        try:
            review_out = run(review_cmd, env, SUBPROCESS_CWD, ok_codes=(0, 2))
        except TypeError as exc:
            if 'ok_codes' not in str(exc):
                raise
            review_out = run(review_cmd, env, SUBPROCESS_CWD)
        said['review'] = last_json(review_out, 'currency review')
        said['review_md'] = str(out / 'review.md')
        said['review_json'] = str(out / 'review.json')
        if said['judge'].get('stopped'):
            said['status'] = 'judge_stopped'
    if args.currency == 'apply':
        with WRITER:
            said['apply'] = last_json(run([GRAPHITI, CURRENCY, 'apply', '--group', args.group, '--run', out], env, SUBPROCESS_CWD),
                                      'currency apply')
    return said


def _ledger_receipt(ledger: Path) -> dict:
    """Distinguish settled costs from outstanding or possibly billed calls for one ledger."""
    reservations = ledger.with_suffix(ledger.suffix + '.reservations.json')
    if reservations.exists():
        state = json.loads(reservations.read_text(encoding='utf-8'))
        receipt = dict(settled=state['baseline']['dollars'], uncertain=0., reserved=0., uncharged=0.)
        for row in state['reservations'].values():
            receipt[row['status']] += row['dollars']
        return receipt
    settled = sum(json.loads(line)['dollars'] for line in ledger.read_text(encoding='utf-8').splitlines()
                  if line.strip()) if ledger.exists() else 0.
    return dict(settled=settled, uncertain=0., reserved=0., uncharged=0.)


def costs_by_provider(d: Path) -> dict[str, dict]:
    """Split ledger receipts. @paid combines named hosted providers sharing one cap."""
    found, seen = {}, set()
    for path in sorted(d.glob('budget-*.jsonl')):
        provider = path.stem.removeprefix('budget-')
        seen.add(path.name)
        found[provider] = _ledger_receipt(path)
    for path in sorted(d.glob('budget-*.jsonl.reservations.json')):
        base_name = path.name.removesuffix('.reservations.json')
        if base_name in seen:
            continue
        provider = base_name.removesuffix('.jsonl').removeprefix('budget-')
        found[provider] = _ledger_receipt(d / base_name)
    return found


def cost_receipt(d: Path) -> dict:
    """Distinguish settled costs from outstanding or possibly billed calls across single or per-provider ledgers."""
    total = _ledger_receipt(d / 'budget.jsonl')
    for receipt in costs_by_provider(d).values():
        for key in ('settled', 'uncertain', 'reserved', 'uncharged'):
            total[key] += receipt[key]
    return total


def tier_routes_for(args) -> dict[str, str]:
    """Effective tier -> provider mapping when --split-routing is enabled."""
    return {
        tier: (getattr(args, f'{tier}_provider', None) or
               source_complexity.default_split_provider(tier, getattr(args, 'provider', None))).strip().lower()
        for tier in source_complexity.TIERS
    }


def route_pin_path(d: Path, ref: str) -> Path:
    return d / 'route-pins' / f'{source_pin_key(ref)}.json'


def read_route_pin(d: Path, ref: str) -> dict | None:
    """Read an existing per-source provider pin, verifying it belongs to `ref`."""
    marker = route_pin_path(d, ref)
    if not marker.exists():
        return None
    saved = json.loads(marker.read_text(encoding='utf-8'))
    if saved.get('ref') != ref or not isinstance(saved.get('provider'), str):
        raise StageFailure(f'invalid route pin for {ref}: {marker}', 'refused')
    try:
        source_complexity.validate_provider(saved['provider'])
    except (ValueError, sb.NotSentError) as exc:
        raise StageFailure(f'invalid route pin for {ref}: {marker}: {exc}', 'refused') from exc
    return saved


def pin_source_route(d: Path, ref: str, route: dict) -> dict:
    """Persist the chosen provider/model lane for `ref` so resumes never switch providers mid-checkpoint."""
    saved = read_route_pin(d, ref)
    if saved is not None:
        return saved
    marker = route_pin_path(d, ref)
    pin = dict(
        ref=ref,
        provider=route['provider'],
        tier=route['tier'],
        extract_model=route['extract_model'],
        standing_model=route['standing_model'],
        open_model=route['open_model'],
        split_routing=bool(route.get('split_routing', True)),
        reason=route.get('reason') or f"pinned tier={route['tier']} -> {route['provider']}",
    )
    marker.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(marker, json.dumps(pin, indent=1, ensure_ascii=False))
    return pin


def provider_env_for(base_env: dict, provider: str, d: Path, args, route: dict) -> dict:
    """Build an isolated per-source environment for one provider lane in --split-routing mode."""
    out = dict(base_env)
    if provider == 'antigravity':
        ledger = d / 'budget-antigravity.jsonl'
        dollars = 0.0
        calls = getattr(args, 'antigravity_calls', None) or ANTIGRAVITY_CALLS
        out['OPENAI_API_KEY'] = ANTIGRAVITY_DUMMY_API_KEY
    elif sb.local_enabled(provider=provider):
        ledger = d / f'budget-{provider}.jsonl'
        dollars = 0.0
        calls = getattr(args, 'calls', None) or DEFAULT_OPENAI_CALLS
    else:
        paid = {name for name in tier_routes_for(args).values()
                if name != 'antigravity' and not sb.local_enabled(provider=name)}
        ledger = d / (f'budget-{provider}.jsonl' if len(paid) <= 1 else 'budget-@paid.jsonl')
        openai_dollars = getattr(args, 'openai_dollars', None)
        dollars = args.dollars if openai_dollars is None else openai_dollars
        calls = getattr(args, 'openai_calls', None) or DEFAULT_OPENAI_CALLS
    updates = dict(
        PROVIDER=provider,
        LLM_PROVIDER=provider,
        LEDGER=str(ledger),
        BUDGET_DOLLARS=str(dollars),
        BUDGET_CALLS=str(calls),
        EXTRACT_MODEL=route['extract_model'],
        STANDING_MODEL=route['standing_model'],
        OPEN_MODEL=route['open_model'],
    )
    if _links_active():
        routed_link_model = _link_model_for(provider)
        updates['LINK_MODEL'] = routed_link_model or ''
    for key, value in updates.items():
        _env_set(out, key, value)
    return out


def source_latest_at(item: dict) -> str:
    """Return a normalized UTC ISO-8601 activity timestamp for newest-first nightly prioritization."""
    from datetime import datetime, timezone

    candidates = (
        (item.get('source_admission') or {}).get('cut_before') if isinstance(item.get('source_admission'), dict) else None,
        item.get('cut_before'),
        (item.get('native_conversation') or {}).get('updated_at') if isinstance(item.get('native_conversation'), dict) else None,
        item.get('when'),
    )
    for raw in candidates:
        if raw is None or raw == '':
            continue
        if isinstance(raw, datetime):
            dt = raw.astimezone(timezone.utc) if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
            return dt.isoformat().replace('+00:00', 'Z')
        if isinstance(raw, str):
            text = raw.strip()
            if not text:
                continue
            try:
                dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
            except ValueError:
                continue
            dt = dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
            return dt.isoformat().replace('+00:00', 'Z')
    return ''


# Every source the selection lists, sorted into the ones the batch can start (ref -> projection hash, projector.py: digest(raw +
# context)) and the ones it cannot, each with its reason; run in the Graphiti venv, printed as one JSON line.
ENUMERATE = f"import json, sys\nsys.path.insert(0, {str(WARY_IMPORT_ROOT)!r})\n" + """from wary.extract import runtime_profile, source_complexity
from wary.extract.ingest import source_latest_at
runtime_profile.configure()
from wary.graph import projector as load
selection = load.owner.env('LOCAL_SOURCES')
scope = sys.argv[1] if selection == 'live' else None
ok, pins, dropped, complexity, latest_at, total, excluded = {}, {}, {}, {}, {}, 0, 0
for i in load.sources():
    total += 1
    pin = None
    if scope:
        try:
            if 'source_error' in i:
                admission = i.get('source_admission')
                path = load.live_source_path(admission.get('native_path') if isinstance(admission, dict) else None)
            else:
                pin = load.live_source_pin(i)
                path = pin['path']
        except (ValueError, OSError, RuntimeError, TypeError, KeyError):
            # Pathless adapter failures stay visible in the daily report. Successful
            # rows without verified provenance never reach a source worker.
            path = None
            if 'source_error' not in i:
                i = dict(i, source_error='live source has no verifiable native provenance')
        historical = path is not None and load.live_source_is_backfill(path)
        if historical != (scope == 'backfill'):
            excluded += 1
            continue
    if 'source_error' in i:
        dropped[i['ref']] = dict(why='source_error', detail=str(i['source_error'])[:300])
    elif i.get('held_out'):
        dropped[i['ref']] = dict(why='held_out')
    elif load.source_review_pending(i):
        dropped[i['ref']] = dict(why='review_pending')
    else:
        ok[i['ref']] = pin['hash'] if pin else load.digest(i['raw'] + '\\n' + i['context'])
        if selection == 'personal':
            pin = load.personal_source_pin(i)
        if pin:
            pins[i['ref']] = pin
        ts = source_latest_at(i)
        if ts:
            latest_at[i['ref']] = ts
        try:
            complexity[i['ref']] = source_complexity.analyze_item(i).to_dict()
        except Exception:
            pass
expected = None
print(json.dumps(dict(hashes=ok, pins=pins, dropped=dropped, complexity=complexity, latest_at=latest_at, total=total,
                      expected=expected, scope=scope, excluded_by_scope=excluded)))
"""


def dropped_entry(ref: str, found: dict | None) -> dict:
    """The status a source gets when it never reached the work list. source_error and a --ref that names no source carry
    an error (exit 1); a held-out source or one awaiting admission review is counted with its reason."""
    if found is None:
        return dict(ref=ref, next='dropped', disposition='not_found', error_class='refused',
                    error='--ref names no source in this selection')
    if found['why'] == 'source_error':
        return dict(ref=ref, next='dropped', disposition='source_error', error_class='refused',
                    error=f"source_error: {found.get('detail')}")
    reason = ('held out of processing by its holdout rule' if found['why'] == 'held_out'
              else 'awaits source admission or holdout review')
    return dict(ref=ref, next='dropped', disposition=found['why'], reason=reason)


def pin_live_source(d: Path, ref: str, provenance: dict) -> str:
    """Bind every source checkpoint in this run to the enumerated live variant."""
    n = name(ref)
    marker = d / 'live-source-pins' / f'{source_pin_key(ref)}.json'
    pin = dict(provenance, ref=ref)
    if marker.exists():
        if json.loads(marker.read_text(encoding='utf-8')) != pin:
            raise StageFailure('source changed since its checkpoints were pinned; start a new run directory', 'refused')
    else:
        layers = [d / layer / n for layer in (*LAYERS, 'standing', 'open', 'combined', 'scrub-notes')]
        if (any(layer.exists() and any(layer.iterdir()) for layer in layers)
                or (d / 'messages' / f'{n}.json').exists() or (d / 'increment' / f'{n}.json').exists()):
            raise StageFailure('existing checkpoints lack a verified source pin; start a new run directory',
                               'refused')
        marker.parent.mkdir(exist_ok=True)
        write_atomic(marker, json.dumps(pin))
    return json.dumps(pin)


def source_pin_key(ref: str) -> str:
    # Checkpoint paths also contain request digests. Keep long native refs in
    # the receipt and use a short stable key to stay below Windows path limits.
    return hashlib.sha256(ref.encode('utf-8')).hexdigest()[:24]


def batch(args, d: Path, env: dict, records) -> int:
    # An unfinished stage is pinned to the group's current graph snapshot. Resume it before any source work can
    # change that snapshot; --no-relations is an explicit opt-out for this invocation.
    active_relations = d / 'relations' / 'active.json'
    group_owner_path = active_relation_path(args.group)

    def halted_on_relations(pending: dict, why: str) -> int:
        write_status(d, relations=pending, halt=dict(kind='relations', why=why))
        print(json.dumps(dict(relations=pending, halt=why)))
        return 1

    relation_owner = None
    if group_owner_path.exists():
        try:
            relation_owner = json.loads(group_owner_path.read_text(encoding='utf-8'))
        except Exception as error:  # noqa: BLE001 - a corrupt ownership marker must not allow graph writes
            pending = dict(error=f'cannot read active relation owner {group_owner_path}: {error}'[:500])
            return halted_on_relations(pending, pending['error'])
    if relation_owner and (not isinstance(relation_owner, dict) or relation_owner.get('group') != args.group
                           or not relation_owner.get('run')):
        why = f'active relation owner marker {group_owner_path} is malformed or names another group'
        return halted_on_relations(dict(error=why), why)
    if relation_owner and relation_owner.get('run') != str(d.resolve()):
        why = f"active relation stage for {args.group} belongs to run {relation_owner.get('run')}; resume that run first"
        return halted_on_relations(dict(status='owned_by_other_run', owner=relation_owner.get('run'), reason=why), why)
    has_active_stage = bool(relation_owner or active_relations.exists())
    if has_active_stage and args.no_relations and not args.dry_run:
        pending = dict(status='pending_skipped', reason='--no-relations left the active relation stage untouched; '
                       'source writes are paused to preserve its graph snapshot')
        return halted_on_relations(pending, pending['reason'])
    if has_active_stage and not args.no_relations and not args.dry_run:
        try:
            pending = relations(d, args, env)
        except Exception as error:  # noqa: BLE001 - keep new projection work behind the pinned stage
            pending = dict(error=f'{type(error).__name__}: {error}'[:500])
        if pending and (pending.get('error') or pending.get('status')):
            return halted_on_relations(pending, pending.get('error') or f"relation stage remains {pending['status']}")
    # Each admitted source with the hash projection records; one already committed to this group with the same hash is
    # unchanged and skipped, so a nightly run pays only for what grew. A source that cannot start (it failed to enumerate,
    # is held out, awaits admission review, or a --ref names none) is counted in status.json with its reason, queued
    # for operator review, and a source_error or an unknown --ref makes the run exit 1.
    try:
        scope = 'backfill' if getattr(args, 'backfill_only', False) else 'daily'
        listing = last_json(run([GRAPHITI, '-c', ENUMERATE, scope], env), 'enumerate')
    except StageFailure as error:
        raise SystemExit(f'cannot enumerate source selection {args.selection!r}: {error}')
    hashes, found, pins = listing['hashes'], listing['dropped'], listing.get('pins', {})
    complexity_map = listing.get('complexity') or {}
    latest_at_map = listing.get('latest_at') or {}
    if listing['expected'] is not None and listing['total'] != listing['expected']:
        why = f"{args.selection} enumerated {listing['total']} sources; its manifest lists {listing['expected']}"
        return halted_on_relations(dict(status='enumeration_mismatch', reason=why), why)
    refs = [r for r in args.ref if r in hashes] if args.ref else list(hashes)
    dropped = {ref: dropped_entry(ref, found.get(ref)) for ref in (args.ref or found) if ref not in hashes}
    status_file = d / 'status.json'
    interrupted = set()
    if status_file.exists():
        previous = json.loads(status_file.read_text(encoding='utf-8'))
        interrupted.update((previous.get('pacing') or {}).get('pending_budget_refs') or ())
        interrupted.update(ref for ref, state in previous.get('sources', {}).items()
                           if state.get('error_class') == 'budget')
    if interrupted:
        # Previously charged work gets the first attempt slots on an explicit
        # resume, even if today's inventory places other sources ahead of it.
        refs.sort(key=lambda ref: ref not in interrupted)
        missing = interrupted.difference(refs, dropped)
        for ref in missing.intersection(args.ref) if args.ref else missing:
            dropped[ref] = dropped_entry(ref, dict(why='source_error',
                                                   detail='budget-interrupted source no longer in this selection'))
    raw_complexity = getattr(args, 'complexity', None)
    complexity_filter = source_complexity.parse_tier_filter(raw_complexity) if raw_complexity else None
    excluded_by_complexity = 0
    if complexity_filter is not None:
        allowed_tiers = set(complexity_filter)
        kept_refs = []
        for ref in refs:
            tier = (complexity_map.get(ref) or {}).get('tier', 'standard')
            if tier in allowed_tiers:
                kept_refs.append(ref)
            else:
                excluded_by_complexity += 1
        refs = kept_refs
    assert_unique_names(refs)
    split_routing = bool(getattr(args, 'split_routing', False))
    default_provider = (getattr(args, 'provider', None) or _env_get(env, 'PROVIDER')
                        or owner.active_provider() or 'openai').strip().lower()
    tier_routes = tier_routes_for(args) if split_routing else None
    route_by_ref = {}
    for ref in refs:
        pinned = read_route_pin(d, ref) if split_routing else None
        if pinned is not None:
            route_by_ref[ref] = pinned
        else:
            tier = (complexity_map.get(ref) or {}).get('tier', 'standard')
            route_by_ref[ref] = source_complexity.recommended_route(
                tier,
                split_routing=split_routing,
                default_provider=default_provider,
                tier_routes=tier_routes,
            ).to_dict()
    if not args.dry_run:
        for ref, entry in dropped.items():
            if entry['disposition'] != 'held_out':  # a deliberate holdout needs no decision
                review_queue.add('dropped', ref, entry.get('error') or entry['reason'], item=entry,
                                 where=review_queue.relative(d), group=args.group)
    committed, projected_rows = {}, {}  # ref -> source hash; ref -> its latest committed projection row
    for row in records.ledger(args.group):  # torn lines skipped there, not a crash here
        if row.get('status') == 'committed':
            committed[row['ref']] = row.get('source_hash')
            projected_rows[row['ref']] = row
    statuses = {}
    halt = {}  # why the batch stopped sending, set once; sources not yet started are recorded as not attempted
    lane_halts = {}  # provider -> dict(kind=..., why=...) when --split-routing halts one provider independently
    streak = []  # transport failures in a row, newest last; a source that succeeds clears it
    stalls = []  # stalled stages in a row (communicate, STALLS_IN_A_ROW), newest last; a source that succeeds clears it
    tally = threading.Lock()
    max_sources = getattr(args, 'max_sources', None)
    attempted = 0
    reg_val = _env_get(env, 'IDENTITY_REGISTRY')
    registry = Path(reg_val) if reg_val else None

    def completion_receipt(ref):
        """The completion and review disposition for the current source hash and module set."""
        marker = d / 'done' / f'{name(ref)}.json'
        if not marker.exists():
            return None
        done = json.loads(marker.read_text(encoding='utf-8'))
        if done.get('source_hash') == hashes[ref] and set(_active_modules()) <= set(done.get('modules', [])):
            return done
        return None

    if split_routing and not args.dry_run:
        checked_providers = set()
        for ref in refs:
            provider = route_by_ref[ref]['provider']
            if provider in checked_providers or provider == 'antigravity' or sb.local_enabled(provider=provider):
                continue
            started = (d / 'combined' / name(ref) / 'accepted.json').exists()
            back = records.add_back_run(ref, args.group)
            same_source = back is None and committed.get(ref) == hashes[ref]
            receipt = completion_receipt(ref) if same_source else None
            if same_source and (receipt is not None or not started):
                continue
            if sb.official_responses(provider):
                settings = owner.provider_config(provider)
                key = (_env_get(env, 'API_KEY')
                       or env.get(settings.get('api_key_env', ''))
                       or settings.get('api_key') or env.get('OPENAI_API_KEY') or '').strip()
                if not key or key == ANTIGRAVITY_DUMMY_API_KEY:
                    raise SystemExit('split routing requires a real OPENAI_API_KEY for openai-routed sources '
                                     '(missing or placeholder)')
            else:
                sb.inference_credential(provider=provider)
            checked_providers.add(provider)

    active_providers = {route_by_ref[ref]['provider'] for ref in refs} if split_routing else {default_provider}

    def attach_telemetry(ref: str, entry: dict) -> dict:
        if 'complexity' not in entry and ref in complexity_map:
            entry['complexity'] = complexity_map[ref]
        if 'latest_at' not in entry and ref in latest_at_map and latest_at_map[ref]:
            entry['latest_at'] = latest_at_map[ref]
        if (ref in complexity_map or split_routing) and 'recommended_route' not in entry and ref in route_by_ref:
            entry['recommended_route'] = route_by_ref[ref]
        return entry

    def attempt(ref):
        nonlocal attempted
        provider = route_by_ref[ref]['provider']
        # Committed records alone don't make a source unchanged: a module after projection (projects, emails, links,
        # philosophy...) can fail, and a rerun must resume it (2026-10-30: the first philosophy module run failed after
        # projection and the rerun skipped the source as unchanged). A source this run directory took as far as the
        # combined artifact resumes until it is marked done; one it never started keeps the cheap nightly skip.
        started = (d / 'combined' / name(ref) / 'accepted.json').exists()
        # Add-backs reuse the extraction/review checkpoints from their original run.
        back = None if args.dry_run else records.add_back_run(ref, args.group)
        committed_row = projected_rows.get(ref) if not args.dry_run and back is None else None
        same_source = back is None and committed.get(ref) == hashes[ref]
        receipt = completion_receipt(ref) if same_source else None
        unchanged = same_source and (receipt is not None or not started)
        unchanged_status = attach_telemetry(ref, dict(ref=ref, next='unchanged'))
        if receipt and receipt.get('held_for_review'):
            unchanged_status['held_for_review'] = receipt['held_for_review']
        if unchanged:
            # Most unchanged sources cost no attempts. Recovery of a committed
            # identity can write, so charge a slot when the read-only check finds work.
            try:
                if not committed_row or not records.complete_identity(committed_row, registry=registry, check_only=True):
                    statuses[ref] = unchanged_status
                    return
            except Exception as error:
                statuses[ref] = attach_telemetry(ref, dict(
                    ref=ref, error=f'identity check: {type(error).__name__}: {error}'[:500], error_class='refused'))
                review_queue.add('refused', ref, statuses[ref]['error'], item=statuses[ref],
                                 where=review_queue.relative(d), group=args.group)
                return
        with tally:
            if not halt:
                gate = holds.caller_nightly_gate()
                if gate is not None and not gate['allowed']:
                    halt.setdefault('kind', 'nightly_gate')
                    halt.setdefault('why', str(gate.get('reason') or 'Nightly gate closed')[:300])
            if halt:
                statuses[ref] = attach_telemetry(ref, dict(ref=ref, next='not_attempted',
                                                           reason=f"batch stopped: {halt['why']}"))
                print(json.dumps(statuses[ref], ensure_ascii=False), flush=True)
                return
            if max_sources is not None and attempted >= max_sources:
                statuses[ref] = attach_telemetry(ref, dict(ref=ref, next='deferred_source_limit',
                                                           reason=f'--max-sources {max_sources} reached'))
                return
            if split_routing and provider in lane_halts:
                statuses[ref] = attach_telemetry(ref, dict(
                    ref=ref, next='not_attempted', provider=provider,
                    lane_halt_kind=lane_halts[provider]['kind'],
                    reason=f"{provider} lane stopped: {lane_halts[provider]['why']}"))
                print(json.dumps(statuses[ref], ensure_ascii=False), flush=True)
                return
            attempted += 1
        source_env = env
        try:
            target = back or d
            if split_routing:
                active_route = route_by_ref[ref] if args.dry_run else pin_source_route(target, ref, route_by_ref[ref])
                route_by_ref[ref] = active_route
                provider = active_route['provider']
                source_env = provider_env_for(env, provider, target, args, active_route)
            if args.selection == 'live':
                if back and back.resolve() != d.resolve() and (
                        d.parent.name not in ('nightly', 'nightly-backfill') or back.resolve().parent != d.parent):
                    raise StageFailure('live add-back checkpoints belong to another lane or run root', 'refused')
                source_env = dict(source_env)
                _env_set(source_env, 'LIVE_SOURCE_PIN', pin_live_source(target, ref, pins[ref]))
                _env_set(source_env, 'INGEST_CALL_CACHE', str(target / 'call-checkpoints' / source_pin_key(ref)))
            elif args.selection == 'personal':
                source_env = dict(source_env)
                _env_set(source_env, 'PERSONAL_SOURCE_PIN', pin_live_source(target, ref, pins[ref]))
                _env_set(source_env, 'INGEST_CALL_CACHE', str(target / 'call-checkpoints' / source_pin_key(ref)))
            if committed_row:
                records.complete_identity(committed_row, registry=registry)
            if unchanged:
                statuses[ref] = unchanged_status
                return
            extra_kw = {'initial_complexity': complexity_map[ref]} if ref in complexity_map else {}
            statuses[ref] = attach_telemetry(ref, source(
                ref, target, args, source_env,
                projected_rows.get(ref) if committed.get(ref) == hashes[ref] and not back else None,
                grown=back is None and ref in committed and committed[ref] != hashes[ref],
                **extra_kw))
        except Exception as error:  # noqa: BLE001 - one source's failure is recorded; the batch continues
            kind = getattr(error, 'kind', 'other')  # StageFailure carries its class; anything else is 'other'
            if kind == 'scrub_flagged' and not args.dry_run:
                statuses[ref] = attach_telemetry(ref, scrubbed(ref, d, source_env))
            elif kind in ('scrub_flagged', 'not_admitted'):
                statuses[ref] = attach_telemetry(ref, dict(ref=ref, next='skipped', disposition=kind,
                                                           reason=str(error)[:300]))
            else:
                statuses[ref] = attach_telemetry(ref, dict(ref=ref, error=f'{type(error).__name__}: {error}'[:500],
                                                           error_class=kind))
        error, kind = statuses[ref].get('error') or '', statuses[ref].get('error_class', 'other')
        announce_lane = None
        announce_halt = None
        with tally:
            if error and kind == 'nightly_gate':
                halt.setdefault('why', error[:300])
                halt.setdefault('kind', 'nightly_gate')
            elif error and kind == 'budget':
                if split_routing:
                    lane = lane_halts.setdefault(provider, dict(kind='budget', why=error[:300]))
                    if lane.get('printed') is None:
                        lane['printed'] = True
                        announce_lane = (provider, lane['why'])
                    if active_providers and active_providers <= set(lane_halts):
                        halt.setdefault('kind', 'budget')
                        halt.setdefault('why', '; '.join(
                            f"{p}: {lane_halts[p]['why']}" for p in sorted(lane_halts))[:300])
                else:
                    halt.setdefault('why', error[:300])
                    halt.setdefault('kind', 'budget')
            elif error and kind == 'stalled':  # queued for review, and STALLS_IN_A_ROW of them stop the batch
                if not args.dry_run:
                    review_queue.add('refused', ref, error, item=statuses[ref], where=review_queue.relative(d), group=args.group)
                stalls.append(ref)
                if len(stalls) >= STALLS_IN_A_ROW:
                    halt.setdefault('why', f'{len(stalls)} stalled stages in a row ({", ".join(stalls[-STALLS_IN_A_ROW:])}), '
                                           f'last: {error[:240]}')
                    halt.setdefault('kind', 'stalled')
            elif error and kind != 'transport':  # the pipeline refused this source's content: queued before transport check
                if not args.dry_run:
                    review_queue.add('refused', ref, error, item=statuses[ref], where=review_queue.relative(d), group=args.group)
            elif error:
                streak.append(ref)
                if len(streak) >= TRANSPORT_FAILURES_IN_A_ROW:
                    halt.setdefault('why', f'{len(streak)} transport failures in a row, last: {error[:240]}')
                    halt.setdefault('kind', 'transport')
            elif statuses[ref].get('next') == 'done':
                streak.clear()
                stalls.clear()
                (d / 'done').mkdir(exist_ok=True)
                receipt = dict(ref=ref, source_hash=hashes[ref], modules=_active_modules())
                if held := statuses[ref].get('held_for_review'):
                    receipt['held_for_review'] = held
                write_atomic(d / 'done' / f'{name(ref)}.json', json.dumps(receipt))
            if halt and halt.get('printed') is None:
                halt['printed'] = True
                announce_halt = (halt['kind'], halt['why'])
        print(json.dumps(statuses[ref], ensure_ascii=False), flush=True)
        if announce_lane is not None:
            lane_provider, lane_why = announce_lane
            if not args.dry_run:
                review_queue.add('stopped', '', f'{lane_provider} lane: {lane_why}',
                                 item=dict(kind='budget', provider=lane_provider),
                                 where=review_queue.relative(d), group=args.group)
            print(json.dumps(dict(lane_halt=lane_provider, why=lane_why)), flush=True)
        if announce_halt is not None:
            halt_kind, halt_why = announce_halt
            if not args.dry_run:
                review_queue.add('stopped', '', halt_why, item=dict(kind=halt_kind), where=review_queue.relative(d), group=args.group)
            print(json.dumps(dict(halt=halt_why)), flush=True)

    def one(ref):
        try:
            attempt(ref)
        except Exception as error:  # noqa: BLE001 - queueing, a marker or the tally failing is this source's error; the batch goes on
            # Where it failed, and the source's own status before it (2026-11-06: two chats failed here with the same
            # JSONDecodeError at char 1939 and nothing said which file; their pipeline status was lost).
            import traceback
            statuses[ref] = dict(ref=ref, error=f'{type(error).__name__}: {error}'[:500], error_class='other',
                                 stage='bookkeeping', before=statuses.get(ref),
                                 where=traceback.format_exc(limit=-4)[-1200:])
            print(json.dumps(statuses[ref], ensure_ascii=False), flush=True)
        if statuses[ref].get('next') not in ('unchanged', 'deferred_source_limit', 'not_attempted'):
            try:  # save completed work as it happens; unchanged and deferred entries only at the end
                with tally:
                    current_halt = {k: v for k, v in halt.items() if k != 'printed'}
                    current_lanes = {p: {k: v for k, v in info.items() if k != 'printed'}
                                     for p, info in lane_halts.items()}
                    write_status(d, sources={ref: statuses[ref]},
                                 **({'halt': current_halt} if current_halt else {}),
                                 **({'lane_halts': current_lanes} if current_lanes else {}))
            except OSError as error:  # the end-of-run write retries it; a full disk is not this source's failure
                print(json.dumps(dict(status_write_failed=str(error)[:200])), flush=True)

    if split_routing and refs:
        provider_order = sorted(active_providers, key=lambda p: (sb.local_enabled(provider=p), p))
        lane_limits = {}
        for provider in provider_order:
            if provider == 'antigravity':
                lane_limits[provider] = max(1, getattr(args, 'antigravity_parallel', None) or
                                            DEFAULT_ANTIGRAVITY_PARALLEL)
            elif sb.local_enabled(provider=provider):
                lane_limits[provider] = 1
            else:
                lane_limits[provider] = max(1, getattr(args, 'openai_parallel', None) or DEFAULT_OPENAI_PARALLEL)
        semaphores = {p: threading.Semaphore(lane_limits[p]) for p in provider_order}
        total_workers = max(1, sum(lane_limits[p] for p in provider_order))

        def _dispatch_split(pool: ThreadPoolExecutor, group_refs: list[str]) -> None:
            if not group_refs:
                return
            queues = {p: deque() for p in provider_order}
            for r in group_refs:
                queues[route_by_ref[r]['provider']].append(r)
            wake = threading.Event()
            fatal = threading.Event()
            futures: list[Future] = []

            def _done(fut: Future, prov: str) -> None:
                if not fut.cancelled() and fut.exception() is not None:
                    fatal.set()
                semaphores[prov].release()
                wake.set()

            while not fatal.is_set():
                wake.clear()
                progressed = False
                for prov in provider_order:
                    if fatal.is_set():
                        break
                    if queues[prov] and semaphores[prov].acquire(blocking=False):
                        ref = queues[prov].popleft()
                        try:
                            fut = pool.submit(one, ref)
                        except BaseException:
                            semaphores[prov].release()
                            raise
                        futures.append(fut)
                        fut.add_done_callback(lambda f, p=prov: _done(f, p))
                        progressed = True
                if not any(queues.values()):
                    break
                if not progressed:
                    wake.wait(timeout=0.1)
            for fut in futures:
                fut.result()

        with ThreadPoolExecutor(total_workers) as pool:
            if interrupted:
                _dispatch_split(pool, [r for r in refs if r in interrupted])
                _dispatch_split(pool, [r for r in refs if r not in interrupted])
            else:
                _dispatch_split(pool, refs)
    else:
        with ThreadPoolExecutor(max(1, args.parallel)) as pool:
            list(pool.map(one, refs))
    statuses = {ref: statuses[ref] for ref in refs}  # manifest order, whatever order they finished in
    statuses.update(dropped)
    pending_budget = (
        interrupted
        | {ref for ref, state in statuses.items()
           if state.get('error_class') == 'budget'
           or (split_routing and state.get('next') == 'not_attempted' and state.get('lane_halt_kind') == 'budget')}
    ) - {ref for ref, state in statuses.items() if state.get('next') in ('done', 'unchanged')}
    if pending_budget and not halt:
        halt.update(kind='budget_resume', why=f'{len(pending_budget)} budget-interrupted source(s) still need this run')
    # Conversations opened with text carried from an earlier one (wary-copies, optional copies extension): code only, over the
    # whole group's episodes, so copies span runs. Scanned outside the lock, links replaced whole under it.
    copied = None
    if not args.dry_run and not halt and not getattr(args, 'no_copies', False) and COPIES.exists():
        try:
            run([GRAPHITI, COPIES, 'scan', '--run', d], env, SUBPROCESS_CWD)
            with WRITER:
                said = run([GRAPHITI, COPIES, 'write', '--run', d], env, SUBPROCESS_CWD)
            copied = result(said, 'copies_committed', 'copies')
            run([GRAPHITI, COPIES, 'table', '--run', d], env, SUBPROCESS_CWD)
        except Exception as error:  # noqa: BLE001 - recorded in status.json and the exit code; sources and relations are unaffected
            copied = dict(error=f'{type(error).__name__}: {error}'[:500])
        print(json.dumps(dict(copies=copied)))
    related = None
    # Whole-group follow-ons wait for a batch which has not halted.
    if not args.dry_run and not halt and not args.no_relations:
        try:
            related = relations(d, args, env)
        except Exception as error:  # noqa: BLE001 - records stay projected and uncovered; the next stage covers them
            related = dict(error=f'{type(error).__name__}: {error}'[:500])
        print(json.dumps(dict(relations=related)))
    if not args.dry_run and not halt and getattr(args, 'currency', 'off') != 'off':
        try:
            related = currency(d, args, env)
        except Exception as error:  # noqa: BLE001 - recorded like the relation stage; nothing is applied on a failure
            related = dict(error=f'{type(error).__name__}: {error}'[:500])
        print(json.dumps(dict(currency=related)))
    casebook = None
    dev_prefixes = tuple({p for p in (getattr(records, 'DEV_PREFIX', None), 'wary-dev-') if p})
    if (
        not args.dry_run
        and not getattr(args, 'no_casebook', False)
        and args.selection == 'live'
        and not str(args.group).startswith(dev_prefixes)
    ):
        try:
            from wary.intake import case_studies as _case_studies
            synced = _case_studies.sync_casebook()
            casebook = synced.get('coverage') or {}
        except Exception as error:  # noqa: BLE001 - recorded in status.json; source projections are unaffected
            casebook = dict(error=f'{type(error).__name__}: {error}'[:500])
        print(json.dumps(dict(casebook=casebook)))
    halted = {k: v for k, v in halt.items() if k != 'printed'} or None
    halted_lanes = {p: {k: v for k, v in info.items() if k != 'printed'} for p, info in lane_halts.items()} or None
    pacing = dict(scope=listing.get('scope'), excluded_by_scope=listing.get('excluded_by_scope', 0),
                  excluded_by_complexity=excluded_by_complexity,
                  max_sources=max_sources, attempted=attempted, call_cap=args.calls,
                  pending_budget_refs=sorted(pending_budget))
    if complexity_filter is not None:
        pacing['complexity_filter'] = list(complexity_filter)
    if split_routing:
        pacing['routing_mode'] = 'split'
        pacing['tier_routes'] = tier_routes
    complexity_reports = []
    actual_providers = {}
    for ref in refs:
        comp = statuses[ref].get('complexity') or complexity_map.get(ref)
        if comp:
            complexity_reports.append(source_complexity.report_from_dict(comp))
            prov = route_by_ref[ref]['provider']
            actual_providers[prov] = actual_providers.get(prov, 0) + 1
    complexity_summary = None
    if complexity_reports:
        complexity_summary = source_complexity.summarize_reports(
            complexity_reports,
            split_routing=split_routing,
            default_provider=default_provider,
            tier_routes=tier_routes,
        )
        complexity_summary['by_provider'] = dict(sorted(actual_providers.items()))
    costs = cost_receipt(d)
    provider_costs = costs_by_provider(d)
    status_extra = {}
    if complexity_summary is not None:
        status_extra['complexity_summary'] = complexity_summary
    if provider_costs:
        status_extra['costs_by_provider'] = provider_costs
    if halted_lanes:
        status_extra['lane_halts'] = halted_lanes
    if casebook is not None:
        status_extra['casebook'] = casebook
    write_status(d, sources=statuses, copies=copied, relations=related, halt=halted, pacing=pacing, costs=costs,
                 **status_extra)
    errors = sum(1 for s in statuses.values() if s.get('error'))
    relations_error = bool(related and (related.get('error') or related.get('status')))
    copies_error = bool(copied and copied.get('error'))
    print(json.dumps(dict(sources=len(refs), next={k: sum(1 for s in statuses.values() if s.get('next') == k)
                                                   for k in ('send', 'review', 'identity', 'project', 'done', 'skipped',
                                                             'unchanged', 'not_attempted', 'deferred_source_limit', 'dropped')},
                          errors=errors, halt=halted, relations_error=relations_error, copies_error=copies_error,
                          spent=round(costs['settled'], 4), costs=costs,
                          ceiling=round(sum(s.get('ceiling', 0) for s in statuses.values()), 4),
                          pacing=pacing, **status_extra)))
    # Not 0 when anything needs looking at, so a scheduled run that failed doesn't read as success: 2 the batch stopped,
    # 1 a source (including one dropped as source_error), the copies stage or the relation stage failed.
    return (holds.HOLD_EXIT_CODE if halted and halted.get('kind') == 'nightly_gate'
            else 2 if halted else 1 if errors or relations_error or copies_error else 0)


def main(argv=None) -> int:
    neo4j_defaults = owner.neo4j_settings()
    ap = argparse.ArgumentParser()
    ap.add_argument('--profile', choices=['local', 'api'], help='graph embedding and read profile')
    ap.add_argument('--provider',
                    help='explicit extraction provider; required to mix local graph embeddings with external extraction')
    ap.add_argument('--run', type=Path, required=True)
    ap.add_argument('--group', required=True)
    ap.add_argument('--neo4j-uri', default=neo4j_defaults['uri'],
                    help=owner.schema_text('Neo4j Bolt URI (default from owner/env config); non-default URIs require a wary-dev-* group'))
    ap.add_argument('--neo4j-database', default=neo4j_defaults['database'],
                    help='Neo4j database name (default from owner/env config)')
    ap.add_argument('--selection', required=True, help='named source selection (WARY_LOCAL_SOURCES)')
    ap.add_argument('--ref', action='append', help='only these sources; default every admitted one in the selection')
    ap.add_argument('--refs-file', type=Path, help='JSON array of native source refs, avoiding OS command-line length limits')
    ap.add_argument('--registry', type=Path, help=owner.schema_text('identity registry; required unless the group is wary-dev-* (omitted, '
                                                  'the default is the development registry, data/state/record-identity)'))
    ap.add_argument('--identity-context', choices=['legacy', 'complete-conversation'], default='legacy',
                    help='identity judgment context mode forwarded to resolve_pending and projector (default: legacy)')
    ap.add_argument('--dollars', type=float, default=20.0, help="cap for this run's ledger in USD")
    ap.add_argument('--calls', type=int, help='positive call cap for this run ledger (default: 500)')
    ap.add_argument('--max-sources', type=int, help='positive cap on source attempts per invocation after unchanged skips '
                    '(default: 5 for live, unlimited for other selections)')
    ap.add_argument('--backfill-only', action='store_true', help='with --selection live, process only historical export '
                    'folders ordinarily excluded from daily capture')
    ap.add_argument('--complexity', help='comma-separated complexity tiers to process (subset of light,standard,heavy); '
                    'excludes non-matching sources without consuming --max-sources')
    ap.add_argument('--split-routing', action='store_true',
                    help='route sources concurrently across providers by complexity tier (requires --profile local)')
    ap.add_argument('--light-provider', help='configured provider for light sources in --split-routing mode')
    ap.add_argument('--standard-provider', help='configured provider for standard sources in --split-routing mode')
    ap.add_argument('--heavy-provider', help='configured provider for heavy sources in --split-routing mode')
    ap.add_argument('--openai-dollars', type=float,
                    help='shared USD cap for paid providers in --split-routing mode (default: --dollars)')
    ap.add_argument('--openai-calls', type=int,
                    help='shared call cap for paid providers in --split-routing mode (default: 500)')
    ap.add_argument('--antigravity-calls', type=int, help=argparse.SUPPRESS)
    ap.add_argument('--antigravity-parallel', type=int, help=argparse.SUPPRESS)
    ap.add_argument('--openai-parallel', type=int,
                    help='concurrent paid-provider sources in --split-routing mode (default: 6)')
    ap.add_argument('--authorization', default='operator CLI authorization')
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--no-relations', action='store_true')
    ap.add_argument('--no-copies', action='store_true', help='skip the whole-group copy-link rebuild for this run')
    ap.add_argument('--no-casebook', action='store_true', help='skip incremental case-study flag intake (sync_casebook) for this run')
    ap.add_argument('--legacy-lenses', action='store_true', help=argparse.SUPPRESS)
    # The currency stage (wary/graph/currency.py): one mode per invocation, and the
    # legacy relation stages are off whenever it is on. off (default) leaves the live path as it was.
    ap.add_argument('--currency', choices=['off', 'select', 'judge', 'apply'], default='off',
                    help='select: pairs only; judge: pairs, one Decisions call each and the review file; apply: the '
                         'reviewed file in DIR/currency/reviewed.json')
    ap.add_argument('--currency-dollars', type=float, help='cap for the judge, required with --currency judge')
    ap.add_argument('--currency-calls', type=int, help='call cap for the judge, required with --currency judge')
    ap.add_argument('--currency-embedding-k', type=int, default=0, help='stored-embedding fallback per new record; 0 off')
    ap.add_argument('--currency-group-k', type=int, default=0,
                    help='inside a project or increment group, the nearest K per new record by stored embedding; 0 all')
    ap.add_argument('--currency-max-pairs', type=int, help='cap selected currency pairs to the most recent N')
    ap.add_argument('--currency-since', help='only treat uncovered records at or after this ISO date/timestamp as currency seeds')
    ap.add_argument('--currency-max-tokens', type=int, help='override structured output token cap for currency judge')
    ap.add_argument('--currency-reasoning-effort', choices=['none', 'low', 'medium', 'high'],
                    help='optional reasoning effort passed to currency judge')
    ap.add_argument('--currency-include-project-state', action='store_true',
                    help='opt in to include PROJECT_STATE records in currency pair selection')
    ap.add_argument('--currency-include-state-events', action='store_true',
                    help='opt in to include STATE_EVENT records in currency pair selection')
    ap.add_argument('--currency-run', type=Path, help='the currency folder (default DIR/currency), e.g. an earlier '
                                                       'select/judge whose reviewed.json is to be applied')
    ap.add_argument('--whole', action='store_true', help='a grown source is processed whole, not for its new messages only '
                    '(wary/extract/increment.py): a deliberate re-ask, such as after a prompt change')
    ap.add_argument('--parallel', type=int, default=1, help='sources whose model stages run side by side')
    ap.add_argument('--manual-review', action='store_true', help='wait for review-edits.json instead of the automated review')
    ap.add_argument('--no-screen-rules', action='store_true',
                    help='explicitly confirm ingestion with zero active screening rules (recorded in status.json)')
    ap.add_argument('--send-cloud', action='store_true', help='authorize cloud Scrub for flagged sources in Stage-4 review')
    ap.add_argument('--strict-scrub', action='store_true', help='fallback to empty note-only Scrub output instead of anonymized extraction')
    ap.add_argument('--deterministic-scrub-only', action='store_true', help='run deterministic Stage-4 post-check without model inference')
    ap.add_argument('--batch', action='store_true', help='refused: Batch API bypasses budget enforcement')
    ap.add_argument('--batch-wait', type=float, help='with --batch (refused)')
    args = ap.parse_args(argv)
    if args.refs_file is not None:
        if args.ref:
            ap.error('choose --ref or --refs-file, not both')
        try:
            refs = json.loads(args.refs_file.read_text(encoding='utf-8'))
            if not isinstance(refs, list) or not refs or any(not isinstance(ref, str) or not ref.strip() for ref in refs):
                raise ValueError('expected a nonempty JSON array of native source refs')
            args.ref = list(dict.fromkeys(refs))
        except (OSError, ValueError) as exc:
            ap.error(f'invalid --refs-file: {exc}')
    args.selection = args.selection.strip()
    if args.complexity is not None:
        try:
            source_complexity.parse_tier_filter(args.complexity)
        except ValueError as exc:
            ap.error(str(exc))
    split_only_flags = (
        args.light_provider, args.standard_provider, args.heavy_provider,
        args.openai_dollars, args.openai_calls, args.antigravity_calls,
        args.antigravity_parallel, args.openai_parallel,
    )
    if any(value is not None for value in split_only_flags) and not args.split_routing:
        ap.error('split-routing provider and cap options require --split-routing')
    explicit_profile = args.profile
    role_routes = owner.role_routes('extraction', required=not bool(args.provider)) if not args.split_routing else []
    if args.provider:
        role_routes = [route for route in role_routes if route['provider'] == args.provider]
    assignment = None
    if role_routes:
        # Keep the graph's embedding space; role selection changes only model extraction.
        embedding = owner.env('EMBEDDER_PROVIDER') or (owner.load_config().get('embedder') or {}).get('provider')
        args.profile = args.profile or ('local' if embedding == 'local' else 'api')
        assignment = next((route for route in role_routes if args.profile == 'local' or
                           (not owner.is_seat_provider(route['provider']) and not owner.provider_is_local(route['provider']))), None)
        if assignment is None:
            ap.error('No qualified extraction route supports the selected graph profile')
        args.provider = assignment['provider']
    args.profile = args.profile or (owner.default_profile(provider=args.provider) if args.selection == 'personal' and not args.split_routing else 'local')
    if args.split_routing and args.profile != 'local':
        ap.error('--split-routing requires --profile local')
    configured_provider = (owner.env('LLM_PROVIDER') or owner.env('PROVIDER') or '').lower()
    if (explicit_profile == 'local' and not args.provider and not args.split_routing
            and configured_provider and not owner.provider_is_local(configured_provider)):
        ap.error('local profile has an external provider in its environment; name --provider explicitly for a mixed run')
    profile_provider = owner.profile_llm_provider(args.profile, owner.load_config())
    provider = (args.provider or configured_provider or profile_provider or 'openai').strip().lower()
    args.provider = provider
    if owner.is_seat_provider(provider) and args.profile != 'local':
        ap.error(f'{provider} extraction requires --profile local for graph embeddings')
    try:
        source_complexity.validate_provider(provider)
        if args.split_routing:
            for name in set(tier_routes_for(args).values()):
                source_complexity.validate_provider(name)
    except (ValueError, sb.NotSentError) as exc:
        ap.error(str(exc))
    from wary.extract import runtime_profile
    runtime_profile.canonical_target(args.neo4j_uri, args.neo4j_database)
    if args.calls is not None and args.calls < 1:
        ap.error('--calls must be positive')
    if args.max_sources is not None and args.max_sources < 1:
        ap.error('--max-sources must be positive')
    if args.split_routing:
        if args.openai_dollars is not None and args.openai_dollars < 0:
            ap.error('--openai-dollars must be nonnegative')
        for flag_name, value in (
            ('--openai-calls', args.openai_calls),
            ('--antigravity-calls', args.antigravity_calls),
            ('--antigravity-parallel', args.antigravity_parallel),
            ('--openai-parallel', args.openai_parallel),
        ):
            if value is not None and value < 1:
                ap.error(f'{flag_name} must be positive')
        if args.openai_dollars is None:
            args.openai_dollars = args.dollars
        if args.openai_calls is None:
            args.openai_calls = DEFAULT_OPENAI_CALLS
        if args.antigravity_calls is None:
            args.antigravity_calls = ANTIGRAVITY_CALLS
        if args.antigravity_parallel is None:
            args.antigravity_parallel = DEFAULT_ANTIGRAVITY_PARALLEL
        if args.openai_parallel is None:
            args.openai_parallel = DEFAULT_OPENAI_PARALLEL
    if args.backfill_only and args.selection != 'live':
        ap.error('--backfill-only requires --selection live')
    if args.backfill_only:
        if args.currency != 'off':
            ap.error('--backfill-only cannot run whole-group currency stages')
        args.no_relations = args.no_copies = True
    antigravity = provider == 'antigravity'
    if args.calls is None:
        args.calls = ANTIGRAVITY_CALLS if antigravity else DEFAULT_OPENAI_CALLS
    if args.max_sources is None and args.selection == 'live':
        args.max_sources = LIVE_MAX_SOURCES
    if args.currency != 'off':
        args.no_relations = True  # never the three legacy relation stages beside the currency stage
        if args.currency == 'judge' and (args.currency_dollars is None or args.currency_calls is None):
            raise SystemExit('--currency judge needs --currency-dollars and --currency-calls')
    if args.batch:  # Batch API bypasses Flex tiering and the concurrent budget guard
        raise SystemExit('--batch is refused: Batch API bypasses tiering and the concurrent budget guard')
    from wary.intake import scrub as _scrub
    try:
        effective_screen_policy = _scrub.ScreenList.load().require_active_rules(allow_empty=args.no_screen_rules)
    except _scrub.ScreenConfigurationError as exc:
        raise SystemExit(str(exc)) from None
    from wary.graph import records
    try:
        records.dev_group(args.group)  # a wary-dev- group, or an approved destination group
    except records.ProjectionRefused as refused:
        raise SystemExit(str(refused))
    if not args.group.startswith(records.DEV_PREFIX) and not args.registry:
        raise SystemExit(owner.schema_text(f'--registry is required for group {args.group}: only a wary-dev- group may use the default '
                         'development registry (data/state/record-identity)'))
    if args.neo4j_uri != neo4j_defaults['uri'] and not args.group.startswith(records.DEV_PREFIX):
        raise SystemExit(owner.schema_text('--neo4j-uri override requires a wary-dev- destination group'))
    def _state_path(path: Path) -> Path:
        expanded = path.expanduser()
        return expanded.resolve() if expanded.is_absolute() else (owner.ROOT / expanded).resolve()

    d = _state_path(args.run)
    pins = dict(group=args.group, database=args.neo4j_database,
                target_id=owner.neo4j_target_id(dict(uri=args.neo4j_uri, database=args.neo4j_database)))
    child_cfg = dict(
        PROFILE=args.profile,
        PROVIDER=provider,
        LLM_PROVIDER=provider,
        GROUP_ID=args.group,
        LOCAL_GROUP=args.group,
        LOCAL_NEO4J_URI=args.neo4j_uri,
        LOCAL_NEO4J_DATABASE=args.neo4j_database,
        LOCAL_SOURCES=args.selection,
        LEDGER=str(d / 'budget.jsonl'),
        BUDGET_DOLLARS=str(args.dollars),
        BUDGET_CALLS=str(args.calls),
        EXPERIMENT='wary-ingest',
        RUN_AUTHORIZATION=args.authorization,
        # The parent already runs up to --parallel sources. One identity worker per source avoids
        # multiplying that bound by a second nested pool (including --parallel1 qualification).
        IDENTITY_WORKERS='1',
        # --parallel and a second process both read the ledger and then send: the reservation guard is what makes
        # the caps hold, so every stage runs with it whatever launched this (2026-11-03).
        CONCURRENT_BUDGET='1',
        # a stage that uses the GPU outside the writer lock waits its turn, as the writer does
        GPU_WAIT=str(int(_gpu_wait()) if _gpu_wait().is_integer() else _gpu_wait()),
    )
    env = dict(os.environ, PYTHONIOENCODING='utf-8')
    config_path = owner.config_path()
    if config_path:
        child_cfg['CONFIG'] = str(config_path.resolve())
    # An empty process value keeps a child from reloading a previous source's pin or cache from .env.
    for key in ('LIVE_SOURCE_PIN', 'PERSONAL_SOURCE_PIN', 'INGEST_CALL_CACHE'):
        _env_set(env, key, '')
    if args.selection == 'live':
        _env_set(env, 'INGEST_SINGLE_TURN', '1')
    if args.profile == 'api':
        env.update(NEO4J_URI=args.neo4j_uri, NEO4J_DATABASE=args.neo4j_database)
    WRITER.local_graph = args.profile == 'local'
    defaults = dict(EXTRACT_MODEL=owner.DEFAULT_API_MODEL, STANDING_MODEL=owner.DEFAULT_API_MODEL, OPEN_MODEL=owner.DEFAULT_API_MODEL)
    if args.currency == 'judge':
        defaults['CURRENCY_MODEL'] = owner.DEFAULT_API_MODEL
    if assignment:
        child_cfg['QUALIFIED_EXTRACTION_PROVIDER'] = provider
        child_cfg['QUALIFIED_EXTRACTION_MODEL'] = assignment['model']
        child_cfg['QUALIFIED_EXTRACTION_EFFORT'] = assignment['effort'] or ''
    else:
        for key in ('QUALIFIED_EXTRACTION_PROVIDER', 'QUALIFIED_EXTRACTION_MODEL', 'QUALIFIED_EXTRACTION_EFFORT'):
            _env_set(env, key, '')
    for key, default in defaults.items():
        if assignment and key != 'CURRENCY_MODEL':
            child_cfg[key] = assignment['model']
            continue
        if key == 'CURRENCY_MODEL':
            selected_provider = owner._local_provider_name() if (provider == 'local' and owner.provider_is_local(provider)) else provider
            provider_settings = owner.provider_config(selected_provider)
            explicit_currency = (
                owner.env('CURRENCY_MODEL')
                or owner._unexpanded((provider_settings.get('roles') or {}).get('currency'))
                or owner._unexpanded(provider_settings.get('currency_model'))
            )
            if not explicit_currency and assignment:
                child_cfg[key] = assignment['model']
                continue
        child_cfg[key] = owner.role_model(key.removesuffix('_MODEL').lower(), key, default, provider=provider)
    if _links_active():
        resolved_link_model = _link_model_for(provider, assignment)
        if resolved_link_model:
            child_cfg['LINK_MODEL'] = resolved_link_model
    for key in ('OPEN_REVIEW', 'STANDING_REVIEWER'):
        model = owner.env(key)
        if model and model.lower() not in ('0', 'none', 'off', 'false'):
            child_cfg[key] = model
    graph_provider = provider if args.profile == 'api' or owner.provider_is_local(provider) else None
    cfg = runtime_profile.GraphitiConfig(profile=args.profile, cli_args=argparse.Namespace(llm_provider=graph_provider))

    def extraction_destination(name):
        if name == 'codex-seat':
            return 'Codex CLI (ChatGPT sign-in)'
        if name == 'claude-seat':
            return 'Claude Code CLI (Claude sign-in)'
        if sb.local_enabled(provider=name):
            model = assignment['model'] if assignment else owner.role_model('extract', 'EXTRACT_MODEL', provider=name)
            return owner.local_llm_url(model, provider=name)
        if name == 'antigravity':
            return 'Antigravity session'
        url = sb.provider_api_url(name).rstrip('/')
        protocol = owner.provider_config(name).get('protocol')
        return url + ('/responses' if protocol == 'responses' or sb.official_responses(name)
                      else '/chat/completions')

    routes = dict(profile=args.profile, extraction_provider=provider,
                  models={k: v for k, v in child_cfg.items() if k in defaults or k in ('OPEN_REVIEW', 'STANDING_REVIEWER', 'LINK_MODEL')},
                  identity=owner.role_model('identity', 'IDENTITY_MODEL', owner.DEFAULT_API_MODEL, provider=provider),
                  extraction_destination=extraction_destination(provider),
                  embedding=(
                      f"onnx (in-process, {owner.env('EMBEDDER_DIR') or (owner.ROOT / 'models/nomic-embed-text-v1.5')})"
                      if args.profile == 'local' and runtime_profile.local_embedding_backend() == 'onnx'
                      else owner.local_embedding_url() if args.profile == 'local'
                      else runtime_profile.selected_endpoint(cfg.embedder).api_url
                  ),
                  ranking=('local MiniLM' if args.profile == 'local' else dict(
                      url=runtime_profile.selected_endpoint(cfg.llm).api_url,
                      max_candidates=cfg.llm.rerank_max_passages)),
                  scrub='loopback' if args.profile == 'local' else 'screen only; flagged input held',
                  screen_policy=effective_screen_policy,
                  **({'screen_override': 'no_screen_rules'} if effective_screen_policy in ('override_cli', 'override_env') else {}),
                  max_calls=args.calls, max_dollars=args.dollars)
    if assignment:
        routes['qualified_extraction'] = assignment
        pins['qualified_extraction'] = assignment
    if args.identity_context != 'legacy':
        routes['identity_context'] = args.identity_context
    if args.split_routing:
        split_map = tier_routes_for(args)
        if any(owner.is_seat_provider(p) for p in split_map.values()):
            ap.error('Use --provider codex-seat or --provider claude-seat for seat extraction. Split routing uses separate provider budgets.')
        routes.update(
            routing_mode='split',
            tier_routes=split_map,
            extraction_provider='split',
            extraction_destination={
                p: extraction_destination(p)
                for p in sorted(set(split_map.values()))
            },
            identity={p: owner.role_model('identity', 'IDENTITY_MODEL', owner.DEFAULT_API_MODEL, provider=p)
                      for p in sorted(set(split_map.values()))},
            openai_dollars=args.openai_dollars,
            openai_calls=args.openai_calls,
            antigravity_calls=args.antigravity_calls,
            antigravity_parallel=args.antigravity_parallel,
            openai_parallel=args.openai_parallel,
        )
    seat_status = _check_seat_readiness(provider) if (not args.split_routing and owner.is_seat_provider(provider)) else None
    if seat_status is not None:
        routes['seat_status'] = seat_status
    print(json.dumps(dict(inference_routes=routes)), flush=True)
    for k, v in child_cfg.items():
        _env_set(env, k, v)
    if args.legacy_lenses:
        _env_set(env, 'LEGACY_LENSES', '1')
    if args.no_screen_rules:
        _env_set(env, 'ALLOW_NO_SCREEN_RULES', '1')
    if antigravity and not args.split_routing:
        # Never inherit an ambient external OPENAI_API_KEY in single-provider antigravity subprocesses.
        env['OPENAI_API_KEY'] = ANTIGRAVITY_DUMMY_API_KEY
    if args.registry:
        reg = str(_state_path(args.registry))
        _env_set(env, 'IDENTITY_REGISTRY', reg)
    # Check the same isolated launcher used for identity before any source can incur cost.
    try:
        run([sys.executable, '-I', '-B', IDENTITY, '--check-startup'], env)
    except StageFailure as error:
        raise SystemExit(f'identity startup failed: {error}') from None
    if seat_status is not None and not seat_status.get('ok'):
        raise SystemExit(seat_status.get('error') or f'{provider} CLI is not signed in.')
    if args.profile == 'local' and not args.dry_run:
        # Pure pre-network check: run before d.mkdir/projection_target/write_status so a
        # rejected local target or embedding mismatch never poisons a fresh --run directory.
        preflight = ("import sys; sys.path.insert(0, " + repr(str(WARY_IMPORT_ROOT)) + "); "
                     "from wary.extract import runtime_profile as r; r.configure('local'); "
                     "r.validate_local_target_preflight(r.GraphitiConfig())")
        try:
            run([GRAPHITI, '-B', '-c', preflight], env)
        except StageFailure as error:
            raise SystemExit(str(error)) from None
    d.mkdir(parents=True, exist_ok=True)
    from wary.intake.process_lock import locked
    from wary.graph import projection_target
    with group_lock(args.group) if not args.dry_run else contextlib.nullcontext() as token:
        if token:
            env['WARY_INGEST_LOCK_TOKEN'] = token
        with locked(d / '.target.lock'):
            marker = d / 'status.json'
            if marker.exists():
                prior = json.loads(marker.read_text(encoding='utf-8'))
                if any(prior.get(k) != v for k, v in pins.items()):
                    raise SystemExit('Run directory lacks matching group, database and target pins; use a new run directory')
                prior_routes = prior.get('inference_routes') or {}
                prior_mode = prior_routes.get('routing_mode', 'single')
                current_mode = routes.get('routing_mode', 'single')
                if (prior_mode != current_mode
                        or prior_routes.get('identity_context', 'legacy') != routes.get('identity_context', 'legacy')
                        or any(prior_routes.get(k) != v for k, v in routes.items() if k not in DYNAMIC_ROUTE_KEYS)):
                    raise SystemExit('Run directory has different inference routes; use a new run directory')
            destination = dict(neo4j_defaults, uri=args.neo4j_uri, database=args.neo4j_database)
            checkpoint = records.record_path(args.group)
            try:
                projection_target.check(checkpoint.parent, destination, run=d, write=checkpoint.is_file() and not args.dry_run)
            except (OSError, ValueError) as error:
                raise SystemExit(str(error)) from None
            write_status(d, **pins, inference_routes=routes)
        if args.profile == 'api' and not args.dry_run:
            preflight = ("import asyncio, sys; sys.path.insert(0, " + repr(str(WARY_IMPORT_ROOT)) + "); "
                         "from wary.extract import runtime_profile as r; r.configure('api'); c=r.GraphitiConfig(); "
                         "r.validate_api_config(c); asyncio.run(r.check_api_embeddings(c,read_only=False))")
            run([GRAPHITI, '-c', preflight], env)
        return batch(args, d, env, records)


if __name__ == '__main__':
    sys.exit(main())
