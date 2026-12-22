"""Configure and run recurring, screened ingestion of owner-approved source folders."""
from __future__ import annotations

import argparse
from contextlib import nullcontext
from datetime import datetime, time, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from wary.intake import holds, owner
from wary.intake.process_lock import locked


CURRENCY_MODES = ('off', 'select', 'judge')
CURRENCY_FOLLOW_ON_GROUP_K = 15
CURRENCY_FOLLOW_ON_MAX_PAIRS = 40


def state_dir() -> Path:
    return owner.ROOT / 'data/state'


def config_path() -> Path:
    return state_dir() / 'recurring.json'


def _write(path: Path, document: dict | list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix=path.name + '.', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(handle, 'w', encoding='utf-8', newline='\n') as stream:
            json.dump(document, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _read(path: Path) -> dict:
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise ValueError(f'Expected a JSON object: {path}')
    return value


def _digest(document: dict) -> str:
    return hashlib.sha256(json.dumps(document, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _scopes(values: list[str]) -> list[dict]:
    from wary.intake.admit import KIND_CHOICES
    scopes = []
    for value in values:
        kind, separator, location = value.partition('=')
        if not separator or kind not in KIND_CHOICES or not location:
            raise ValueError('Each --source must be KIND=ABSOLUTE_FOLDER; kinds: ' + ', '.join(KIND_CHOICES))
        path = Path(location).expanduser()
        if not path.is_absolute() or not path.is_dir():
            raise ValueError('Source scope must name an existing absolute folder')
        scope = dict(kind=kind, path=str(path.resolve()))
        if scope not in scopes:
            scopes.append(scope)
    return scopes


def _route(profile: str, provider: str | None) -> dict:
    routes = owner.role_routes('extraction')
    if provider:
        from wary.extract.source_complexity import validate_provider
        validate_provider(provider)
        matches = [row for row in routes if row['provider'] == provider]
        if routes and not matches:
            raise ValueError('The requested provider has no authorized, qualified extraction route')
        route = matches[0] if matches else dict(provider=provider)
    elif routes:
        route = next((row for row in routes if profile == 'local' or
                      (not owner.is_seat_provider(row['provider']) and not owner.provider_is_local(row['provider']))), None)
        if route is None:
            raise ValueError('No qualified extraction route supports this graph profile')
    else:
        route = dict(provider=owner.env('LLM_PROVIDER') or owner.env('PROVIDER') or
                     ('local' if profile == 'local' else 'openai'))
    if profile == 'api' and (owner.is_seat_provider(route['provider']) or owner.provider_is_local(route['provider'])):
        raise ValueError('This extraction route requires the local graph profile')
    return route


def _validate(config: dict) -> None:
    if config.get('version') not in (1, 2) or config.get('approved_by') != owner.owner_name():
        raise ValueError('Recurring ingestion needs configuration approved by this owner')
    if not config.get('approved_at'):
        raise ValueError('Recurring ingestion has no standing source approval')
    dollars, calls = config.get('dollars'), config.get('calls')
    if (isinstance(dollars, bool) or not isinstance(dollars, (int, float)) or
            not math.isfinite(dollars) or dollars < 0 or isinstance(calls, bool) or
            not isinstance(calls, int) or calls <= 0):
        raise ValueError('A finite nonnegative dollar cap and positive call cap are required')
    if config.get('profile') not in ('local', 'api') or not config.get('group'):
        raise ValueError('A graph profile and group are required')
    if not config.get('sources'):
        raise ValueError('At least one approved source folder is required')
    for scope in config['sources']:
        _scopes([scope['kind'] + '=' + scope['path']])
    if config.get('route') != _route(config['profile'], config.get('provider')):
        raise ValueError('Extraction assignment changed; review and approve schedule configuration again')
    sites = config.get('browser_sites', []) + config.get('private_browser_sites', [])
    if any(site not in ('chatgpt', 'claude', 'gemini') for site in sites):
        raise ValueError('Unknown browser export site')
    if sites and not Path(config.get('exporter', '')).is_file():
        raise ValueError('The configured bundled chat-export CLI is unavailable')
    max_sources = config.get('max_sources')
    if max_sources is not None and (isinstance(max_sources, bool) or not isinstance(max_sources, int) or max_sources < 0):
        raise ValueError('max_sources must be a nonnegative integer')
    since_val = config.get('since')
    if since_val is not None:
        from wary.intake import recurring_sources
        recurring_sources._parse_since_cutoff(since_val)
    currency_mode = config.get('currency')
    if currency_mode is not None and currency_mode not in CURRENCY_MODES:
        raise ValueError('currency must be one of: ' + ', '.join(CURRENCY_MODES))


def _resolve_configure_window(args) -> tuple[str | None, int | None]:
    """Return `(fixed_since_iso, rolling_lookback_days)` for recurring capture configuration."""
    if getattr(args, 'all_history', False):
        if getattr(args, 'since', None):
            raise ValueError('Pass either --since or --all-history, not both')
        return None, None
    explicit_since = getattr(args, 'since', None)
    if explicit_since:
        from wary.intake import recurring_sources
        dt = recurring_sources._parse_since_cutoff(explicit_since)
        assert dt is not None
        return dt.date().isoformat(), None
    lookback = getattr(args, 'lookback_days', None)
    if lookback is None:
        return None, None
    if lookback < 1:
        raise ValueError('--lookback-days must be a positive integer (or pass --all-history)')
    return (datetime.now(timezone.utc).date() - timedelta(days=lookback)).isoformat(), int(lookback)


def _effective_run_since(config: dict) -> str | None:
    """Resolve the active cutoff for a run: rolling `lookback_days` if configured, else fixed `since`."""
    lookback = config.get('lookback_days')
    if isinstance(lookback, int) and not isinstance(lookback, bool) and lookback >= 1:
        return (datetime.now(timezone.utc).date() - timedelta(days=lookback)).isoformat()
    return config.get('since')


def configure(args) -> dict:
    sources = _scopes(args.source or [])
    browser_sites = list(dict.fromkeys(args.browser_site or []))
    private_sites = list(dict.fromkeys(args.private_browser_site or []))
    has_browser = bool(browser_sites or private_sites)
    export_root = owner.ROOT / 'data/sources/chat-exports'
    if has_browser:
        # Creating this private destination does not enumerate browser accounts.
        if args.approve:
            export_root.mkdir(parents=True, exist_ok=True)
        browser_scope = dict(kind='chat-export', path=str(export_root.resolve()))
        if browser_scope not in sources:
            sources.append(browser_scope)
    neo4j = owner.neo4j_settings()
    profile = args.profile or owner.default_profile(provider=args.provider)
    since_date, lookback_days = _resolve_configure_window(args)
    max_sources = getattr(args, 'max_sources', None)
    currency_mode = getattr(args, 'currency', None)
    if currency_mode is None:
        currency_mode = 'judge'
    screen_policy = _require_schedule_screening(allow_zero_policy=True) if args.approve else _preview_screen_policy()
    def _state_path(path: Path) -> Path:
        expanded = path.expanduser()
        return expanded.resolve() if expanded.is_absolute() else (owner.ROOT / expanded).resolve()

    registry_path = _state_path(args.registry) if args.registry else (state_dir() / 'recurring-identity').resolve()
    document = dict(version=2, sources=sources, browser_sites=browser_sites, private_browser_sites=private_sites,
                    exporter=str(Path(args.exporter).expanduser().resolve()) if args.exporter else None,
                    profile=profile, provider=args.provider, route=_route(profile, args.provider),
                    group=args.group or owner.configured_group() or 'wary-memory',
                    neo4j_uri=args.neo4j_uri or neo4j['uri'],
                    neo4j_database=args.neo4j_database or neo4j['database'],
                    registry=str(registry_path),
                    dollars=args.dollars, calls=args.calls,
                    currency=currency_mode,
                    screen_policy=screen_policy,
                    **({'since': since_date} if since_date is not None else {}),
                    **({'lookback_days': lookback_days} if lookback_days is not None else {}),
                    **({'max_sources': max_sources} if max_sources is not None else {}),
                    approved_by=owner.owner_name(), approved_at=datetime.now(timezone.utc).isoformat(),
                    follow_on_authorization='fresh-backup-and-eight-guarded-reconciliation-packets',
                    authorization='Standing approval of all owner conversations and future versions within the listed folders; '
                                  'screen before admission, create a fresh backup and delegate up to eight source-verified '
                                  'guarded reconciliation packets, including apply; use the configured route and shared daily limits')
    # Preview should not create even the browser destination folder.
    if not sources:
        raise ValueError('Choose --source KIND=FOLDER or --browser-site')
    if has_browser and not args.exporter:
        raise ValueError('--browser-site requires --exporter pointing to the bundled tools/chat-export/cli.py')
    if has_browser and not args.approve:
        validation = dict(document, sources=[row for row in sources if row != browser_scope])
        # All other fields use the same validation; the not-yet-created output is checked on approval.
        export_root_exists = export_root.is_dir()
        if not validation['sources'] and not export_root_exists:
            validation['sources'] = [dict(kind='chat-export', path=str(owner.ROOT.resolve()))]
        elif export_root_exists:
            validation['sources'] = sources
        _validate(validation)
    else:
        _validate(document)
    if args.approve:
        from wary.graph import records
        records.dev_group(document['group'])
    with locked(state_dir() / 'recurring.lock') if args.approve else nullcontext():
        if args.approve:
            pending_path = state_dir() / 'recurring-pending.json'
            if pending_path.exists() and config_path().exists():
                previous = _read(config_path())
                approval_fields = {'version', 'approved_at', 'authorization', 'follow_on_authorization'}
                scope = lambda value: {k: v for k, v in value.items() if k not in approval_fields}
                pending = _read(pending_path)
                if (scope(previous) == scope(document)
                        and pending.get('configuration_sha256') == _digest(previous)):
                    directory = Path(pending['run_dir'])
                    history_path = directory / 'configuration-approvals.json'
                    history = _read(history_path) if history_path.exists() else dict(approvals=[previous])
                    history['approvals'].append(document)
                    _write(history_path, history)
            _write(config_path(), document)
    return dict(status='configured' if args.approve else 'preview', configuration=document,
                next='Enable the OS schedule or run wary schedule run' if args.approve else
                     'Review source folders, future-version authorization, extraction route and limits; repeat with --approve')


def _require_schedule_screening(*, allow_zero_policy: bool) -> str:
    """Enforce screening policy before schedule approval, browser export, or scheduled capture."""
    from wary.intake import scrub

    loaded = scrub.ScreenList.load()
    policy = loaded.effective_policy(allow_empty=False)
    if policy == 'rules_active':
        return policy
    if policy == 'owner_confirmed_empty':
        if allow_zero_policy:
            return policy
        raise scrub.ScreenConfigurationError(
            'This schedule was not approved for zero-rule capture. Restore active screening rules in '
            'data/screen.txt or re-approve via `wary schedule configure --approve`.'
        )
    raise scrub.ScreenConfigurationError(
        'Configure nonempty screening rules in data/screen.txt (or run `wary setup --screen` in your local '
        'terminal to add rules or explicitly confirm no confidential rules) before scheduled capture.'
    )


def _preview_screen_policy() -> str:
    from wary.intake import scrub
    try:
        return scrub.ScreenList.load().effective_policy(allow_empty=False)
    except Exception:
        return 'error'


def _ingest_command(config: dict, directory: Path, refs: list[str], *, dry: bool) -> list[str]:
    command = [sys.executable, '-B', '-m', 'wary', 'ingest', '--selection', 'personal',
               '--run', str(directory / 'ingest'), '--profile', config['profile'],
               '--group', config['group'], '--neo4j-uri', config['neo4j_uri'],
               '--neo4j-database', config['neo4j_database'], '--registry', config['registry'],
               '--dollars', str(config['dollars']), '--calls', str(config['calls']),
               '--authorization', config['authorization'], '--no-casebook', '--no-copies', '--no-relations']
    # Let the ingestion engine use the qualified model/effort assignment, not only its provider default.
    if config.get('provider'):
        command += ['--provider', config['provider']]
    if config.get('max_sources'):
        command += ['--max-sources', str(config['max_sources'])]
    command += ['--refs-file', str(directory / 'refs.json')]
    if dry:
        command.append('--dry-run')
    return command


def _site_has_watermark(state_file: Path, site: str) -> bool:
    if not state_file.is_file():
        return False
    try:
        doc = json.loads(state_file.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    if not isinstance(doc, dict):
        return False
    site_entry = (doc.get('sites') or {}).get(site) if isinstance(doc.get('sites'), dict) else None
    if isinstance(site_entry, dict) and str(site_entry.get('next_updated_since') or '').strip():
        return True
    return bool(str(doc.get('next_updated_since') or '').strip())


def _export(config: dict, directory: Path) -> list[dict]:
    outcomes = []
    for private, sites in ((False, config.get('browser_sites', [])), (True, config.get('private_browser_sites', []))):
        for site in sites:
            lane = ('private-' if private else 'normal-') + site
            destination = owner.ROOT / 'data/sources/chat-exports' / lane / directory.name
            state_file = state_dir() / f'chat-export-{lane}.json'
            command = [sys.executable, '-B', config['exporter'], *(['--incognito'] if private else []),
                       'bulk', '--site', site, '--dest', str(destination),
                       '--inventory', str(directory / f'export-{lane}.json'),
                       '--incremental', '--state-file', str(state_file),
                       '--prev-runs-dir', str(destination.parent), '--update-state']
            if config.get('since') and not _site_has_watermark(state_file, site):
                command += ['--updated-since', f"{config['since']}T00:00:00Z"]
            if config.get('max_sources'):
                command += ['--max-chats', str(config['max_sources'])]
            log_path = directory / f'export-{lane}.log'
            with log_path.open('ab') as log:
                gate = holds.check_gate('nightly', state_dir=state_dir())
                if not gate['allowed']:
                    outcomes.append(dict(site=site, private=private, exit_code=3, gate=gate))
                    return outcomes
                result = subprocess.run(command, cwd=owner.ROOT, stdout=log, stderr=subprocess.STDOUT,
                                        env=holds.nightly_env(state_dir()))
            outcome = dict(site=site, private=private, exit_code=result.returncode, log=str(log_path))
            if result.returncode in (3, 4):
                outcome['action_required'] = ('Open a private browser window, allow the extension there and sign in; '
                                              'run wary schedule browser-pull. You can close it after the pull completes.'
                                              if private else 'Open the browser with the extension enabled and sign in; run wary schedule browser-pull.')
            elif result.returncode == 5:
                outcome['action_required'] = 'The site rate-limited capture. Allow the cooldown before a later pull; no automatic retry was attempted.'
            outcomes.append(outcome)
            # Rate limits and missing browser access stop that export; never turn this into an automatic retry loop.
    return outcomes


def _usage(ledger: Path) -> tuple[float, int]:
    reservations = ledger.with_suffix(ledger.suffix + '.reservations.json')
    if reservations.exists():
        state = _read(reservations)
        return (state['baseline']['dollars'] + sum(row['dollars'] for row in state['reservations'].values()),
                state['baseline']['calls'] + sum(row['counts_call'] for row in state['reservations'].values()))
    rows = [json.loads(line) for line in ledger.read_text(encoding='utf-8').splitlines() if line.strip()] if ledger.exists() else []
    return sum(row['dollars'] for row in rows), len(rows)


def _daily_limits(config: dict, directory: Path, *, now: datetime | None = None) -> dict | None:
    """Share each local day's allowance across inventories, keeping old outputs and uncertain charges."""
    from wary.extract import concurrent_budget
    day = (now or datetime.now().astimezone()).date().isoformat()
    path = state_dir() / 'recurring-allowances' / (day + '.json')
    day_state = _read(path) if path.exists() else dict(date=day, ledgers={})
    ledger = (directory / 'ingest/budget.jsonl').resolve()
    key = str(ledger)
    reservations = ledger.with_suffix(ledger.suffix + '.reservations.json')
    if reservations.exists() and any(row['status'] == 'reserved' for row in _read(reservations)['reservations'].values()):
        # A live/unknown request can settle below its ceiling. Never freeze that
        # temporary ceiling as a later day's baseline or discard its reservation.
        raise ValueError('Unsettled request reservations require the existing concurrent_budget reconcile procedure before resumption')
    spent, calls = _usage(ledger)
    if key not in day_state['ledgers']:
        # A resumed run's earlier-day costs remain counted in its cumulative ledger,
        # but do not consume the newly authorized day's allowance.
        day_state['ledgers'][key] = dict(baseline_dollars=spent, baseline_calls=calls)
        _write(path, day_state)
    day_dollars, day_calls = 0., 0
    for location, baseline in day_state['ledgers'].items():
        used_dollars, used_calls = _usage(Path(location))
        if used_dollars < baseline['baseline_dollars'] or used_calls < baseline['baseline_calls']:
            raise ValueError('A scheduled budget ledger was removed or rewound; reconcile its recorded charges')
        day_dollars += used_dollars - baseline['baseline_dollars']
        day_calls += used_calls - baseline['baseline_calls']
    remaining_dollars = max(0., config['dollars'] - day_dollars)
    remaining_calls = max(0, config['calls'] - day_calls)
    if remaining_calls == 0:
        return None
    limits = dict(dollars=round(spent + remaining_dollars, 8), calls=calls + remaining_calls)
    if reservations.exists():
        old = _read(reservations)['limits']
        if limits['dollars'] + 0.000001 < old['dollars'] or limits['calls'] < old['calls']:
            raise ValueError('Recorded recurring allowance conflicts with the existing request reservations')
        limits['dollars'] = max(limits['dollars'], old['dollars'])
        if limits != old:
            try:
                concurrent_budget.raise_limits(ledger, **limits, by=config['approved_by'],
                    why=f'Standing scheduled-ingestion allowance for {day}; prior artifacts and charges preserved')
            except SystemExit as exc:
                raise ValueError(str(exc)) from None
    return limits


def _currency_follow_on_mode(config: dict) -> str:
    raw = config.get('currency')
    return raw if raw in ('select', 'judge') else 'off'


def _currency_follow_on_model(config: dict) -> str | None:
    explicit_env = owner.env('CURRENCY_MODEL')
    if explicit_env:
        return explicit_env
    provider = (config.get('route') or {}).get('provider') or config.get('provider')
    if provider:
        selected = owner._local_provider_name() if (provider == 'local' and owner.provider_is_local(provider)) else provider
        settings = owner.provider_config(selected)
        configured = (
            owner._unexpanded((settings.get('roles') or {}).get('currency'))
            or owner._unexpanded(settings.get('currency_model'))
        )
        if configured:
            return configured
    route_model = (config.get('route') or {}).get('model')
    return str(route_model).strip() if route_model else None


def _run_currency_follow_on(
    config: dict,
    directory: Path,
    env: dict,
    limits: dict,
    mode: str,
    state: dict,
    path: Path,
) -> bool:
    """Run bounded read-only currency review staging (select -> [judge] -> review). Never calls apply."""
    gate = holds.check_gate('nightly', state_dir=state_dir())
    if not gate['allowed']:
        state.update(status='pending', reason='nightly_gate', gate=gate)
        _write(path, state)
        return False
    currency_dir = directory / 'currency'
    log_path = directory / 'currency.log'
    prior = state['stages'].get('currency', {})
    attempts = list(prior.get('attempts', []))
    entry = dict(status='running', mode=mode, attempts=attempts, path=str(currency_dir))
    state['stages']['currency'] = entry
    state.update(status='pending', active_stage='currency')
    _write(path, state)

    cur_env = dict(env)
    provider = (config.get('route') or {}).get('provider') or config.get('provider')
    if provider:
        cur_env['WARY_PROVIDER'] = str(provider)
        cur_env['WARY_LLM_PROVIDER'] = str(provider)
    judge_model = _currency_follow_on_model(config)
    if judge_model:
        cur_env['WARY_CURRENCY_MODEL'] = judge_model

    pairs_path = currency_dir / 'pairs.json'
    select_rc = 0
    reused_pairs = False
    if pairs_path.is_file():
        try:
            existing_pairs = _read(pairs_path)
            reused_pairs = existing_pairs.get('group') == config['group']
        except (OSError, ValueError):
            reused_pairs = False
    if not reused_pairs:
        select_cmd = [
            sys.executable, '-B', '-m', 'wary.graph.currency', 'select',
            '--group', config['group'], '--run', str(currency_dir),
            '--group-k', str(CURRENCY_FOLLOW_ON_GROUP_K),
            '--max-pairs', str(CURRENCY_FOLLOW_ON_MAX_PAIRS),
        ]
        with log_path.open('ab') as log:
            select_proc = subprocess.run(select_cmd, cwd=owner.ROOT, env=cur_env, stdout=log, stderr=subprocess.STDOUT)
        select_rc = select_proc.returncode
    select_ok = select_rc == 0 and pairs_path.is_file()
    pair_count = 0
    if select_ok:
        try:
            pairs_doc = _read(pairs_path)
            pair_count = len(pairs_doc.get('pairs') or [])
            select_ok = pairs_doc.get('group') == config['group']
        except (OSError, ValueError):
            select_ok = False
    if not select_ok:
        outcome = dict(
            step='select', exit_code=select_rc, at=datetime.now(timezone.utc).isoformat(),
            log=str(log_path), status='incomplete',
        )
        attempts.append(outcome)
        entry.update(status='incomplete', attempts=attempts)
        state['status'] = 'pending'
        _write(path, state)
        return False

    judge_rc: int | None = None
    judge_stopped: str | None = None
    judge_ok = True
    if mode == 'judge' and pair_count > 0:
        gate = holds.check_gate('nightly', state_dir=state_dir())
        if not gate['allowed']:
            state.update(status='pending', reason='nightly_gate', gate=gate)
            _write(path, state)
            return False
        spent, used_calls = _usage(directory / 'ingest/budget.jsonl')
        rem_dollars = max(0.0, round(float(limits['dollars']) - spent, 6))
        rem_calls = max(0, int(limits['calls']) - used_calls)
        if rem_calls <= 0:
            outcome = dict(
                step='judge', exit_code=None, at=datetime.now(timezone.utc).isoformat(),
                pairs=pair_count, reason='daily_allowance_exhausted', log=str(log_path), status='incomplete',
            )
            attempts.append(outcome)
            entry.update(status='incomplete', attempts=attempts)
            state.update(status='pending', reason='daily_allowance_exhausted')
            _write(path, state)
            return False
        # currency.judge() enforces --dollars/--calls against its own cumulative currency/budget.jsonl,
        # so add prior cumulative currency usage when resuming across days while concurrent_budget on
        # ingest/budget.jsonl still enforces the shared daily allowance.
        cur_spent, cur_calls = _usage(currency_dir / 'budget.jsonl')
        call_cap = min(rem_calls, CURRENCY_FOLLOW_ON_MAX_PAIRS)
        judge_cmd = [
            sys.executable, '-B', '-m', 'wary.graph.currency', 'judge',
            '--run', str(currency_dir),
            '--dollars', str(round(cur_spent + rem_dollars, 8)),
            '--calls', str(cur_calls + call_cap),
        ]
        if judge_model:
            judge_cmd += ['--model', judge_model]
        with log_path.open('ab') as log:
            judge_proc = subprocess.run(judge_cmd, cwd=owner.ROOT, env=cur_env, stdout=log, stderr=subprocess.STDOUT)
        judge_rc = judge_proc.returncode
        judged_path = currency_dir / 'judged.json'
        if judged_path.is_file():
            try:
                judge_stopped = _read(judged_path).get('stopped')
            except (OSError, ValueError):
                judge_stopped = 'unreadable_judged_json'
        judge_ok = judge_rc == 0 and judged_path.is_file()
        if not judge_ok or judge_stopped:
            outcome = dict(
                step='judge',
                mode=mode,
                pairs=pair_count,
                select_exit_code=select_rc,
                judge_exit_code=judge_rc,
                judge_stopped=judge_stopped,
                applied_to_production=False,
                at=datetime.now(timezone.utc).isoformat(),
                log=str(log_path),
                status='incomplete',
            )
            attempts.append(outcome)
            entry.update(status='incomplete', attempts=attempts)
            state['status'] = 'pending'
            _write(path, state)
            return False

    review_cmd = [
        sys.executable, '-B', '-m', 'wary.graph.currency', 'review',
        '--group', config['group'], '--run', str(currency_dir),
    ]
    with log_path.open('ab') as log:
        review_proc = subprocess.run(review_cmd, cwd=owner.ROOT, env=cur_env, stdout=log, stderr=subprocess.STDOUT)
    review_json = currency_dir / 'review.json'
    review_md = currency_dir / 'review.md'
    review_ok = review_proc.returncode in (0, 2) and review_json.is_file()
    complete = select_ok and judge_ok and not judge_stopped and review_ok
    outcome = dict(
        mode=mode,
        pairs=pair_count,
        select_exit_code=select_rc,
        judge_exit_code=judge_rc,
        judge_stopped=judge_stopped,
        review_exit_code=review_proc.returncode,
        review_json=str(review_json) if review_json.is_file() else None,
        review_md=str(review_md) if review_md.is_file() else None,
        applied_to_production=False,
        at=datetime.now(timezone.utc).isoformat(),
        log=str(log_path),
        status='complete' if complete else 'incomplete',
    )
    attempts.append(outcome)
    entry.update(status=outcome['status'], attempts=attempts)
    state['status'] = 'pending'
    _write(path, state)
    return complete


def _follow_on(config: dict, directory: Path) -> dict:
    """Resume the required backup/guarded reconciliation (and optional read-only currency review) without repeating ingestion."""
    path = directory / 'follow-on.json'
    state = _read(path) if path.exists() else dict(status='pending', stages={})
    if config.get('follow_on_authorization') != 'fresh-backup-and-eight-guarded-reconciliation-packets':
        state.update(status='pending', reason='follow_on_approval_required',
                     next='Review schedule configure preview and repeat with --approve to authorize guarded follow-on apply')
        _write(path, state)
        return state
    state.pop('reason', None)
    state.pop('next', None)
    currency_mode = _currency_follow_on_mode(config)
    required_stages = ('backup', 'reconciliation', 'currency') if currency_mode != 'off' else ('backup', 'reconciliation')
    if state['status'] == 'complete' and all(
            state['stages'].get(stage, {}).get('status') == 'complete'
            for stage in required_stages):
        return state
    try:
        env = holds.nightly_env(state_dir())
    except holds.NightlyGateClosed as exc:
        state.update(status='pending', reason='nightly_gate', gate=exc.gate)
        _write(path, state)
        return state
    gate = holds.check_gate('nightly', state_dir=state_dir())
    if not gate['allowed']:
        state.update(status='pending', reason='nightly_gate', gate=gate)
        _write(path, state)
        return state
    state.pop('gate', None)
    prior_backup = state['stages'].get('backup', {})
    if prior_backup.get('status') == 'complete' and state['stages'].get('reconciliation', {}).get('status') != 'complete':
        from wary.graph.repair_common import BACKUP_MAX_AGE_HOURS
        backup_path = prior_backup.get('path')
        manifest_path = Path(backup_path) / 'manifest.json' if backup_path else None
        try:
            if manifest_path is None or not manifest_path.is_file():
                raise FileNotFoundError('Prior backup manifest missing')
            manifest = _read(manifest_path)
            created = manifest.get('created_at')
            if created and (datetime.now(timezone.utc) - datetime.fromisoformat(created)).total_seconds() >= BACKUP_MAX_AGE_HOURS * 3600:
                prior_backup['status'] = 'expired'
        except (OSError, ValueError):
            prior_backup['status'] = 'missing'
    limits = _daily_limits(config, directory)
    if limits is None:
        state.update(status='pending', reason='daily_allowance_exhausted')
        _write(path, state)
        return state
    tomorrow = datetime.combine(datetime.now().astimezone().date() + timedelta(days=1), time.min).astimezone()
    bindings = dict(PROFILE=config['profile'], GROUP_ID=config['group'], LOCAL_GROUP=config['group'],
                    LOCAL_NEO4J_URI=config['neo4j_uri'], LOCAL_NEO4J_DATABASE=config['neo4j_database'],
                    IDENTITY_REGISTRY=config['registry'], LEDGER=str(directory / 'ingest/budget.jsonl'),
                    CONCURRENT_BUDGET='1', BUDGET_DOLLARS=str(limits['dollars']),
                    BUDGET_CALLS=str(limits['calls']), BUDGET_UNTIL=tomorrow.isoformat(),
                    AGENT_PYTHON=sys.executable)
    bindings['RECONCILE_TARGET_ID'] = owner.neo4j_target_id(
        dict(uri=config['neo4j_uri'], database=config['neo4j_database']))
    # Always bind effort, including an empty value, so an unrelated provider or
    # inherited environment default cannot replace the qualified assignment.
    env['WARY_RECURRING_EFFORT'] = str(config['route'].get('effort') or '')
    for field, key in (('model', 'RECURRING_MODEL'),):
        if config['route'].get(field):
            bindings[key] = config['route'][field]
    for key, value in bindings.items():
        env['WARY_' + key] = str(value)
    env.update(NEO4J_URI=config['neo4j_uri'], NEO4J_DATABASE=config['neo4j_database'])
    backup = directory / 'backup'
    workspace = directory / 'reconcile'
    result_path = directory / 'reconcile-result.json'
    backup_command = [sys.executable, '-B', '-m', 'wary.graph.backup', 'backup', config['group'],
                      str(backup), '--registry', config['registry']]
    if (directory / 'ingest').is_dir():
        backup_command += ['--run', str(directory / 'ingest')]
    commands = [
        ('backup', backup_command),
        ('reconciliation', [sys.executable, '-B', '-m', 'wary.librarian.reconcile_pipeline', 'sweep',
                            '--workspace', str(workspace), '--backup', str(backup), '--limit', '8',
                            '--profile', config['profile'], '--auto-apply', '--retry-errors',
                            '--result', str(result_path)]),
    ]
    commands[-1][1].extend(['--provider', config['route']['provider']])
    for stage, command in commands:
        if state['stages'].get(stage, {}).get('status') == 'complete':
            continue
        gate = holds.check_gate('nightly', state_dir=state_dir())
        if not gate['allowed']:
            state.update(status='pending', reason='nightly_gate', gate=gate)
            _write(path, state)
            return state
        # Backup writes refuse an existing partial directory. Retain it for review,
        # use a new attempt destination, and pin that destination in the receipt.
        if stage == 'backup':
            attempt = len(state['stages'].get(stage, {}).get('attempts', [])) + 1
            backup = directory / f'backup-{attempt}'
            command[command.index('backup') + 2] = str(backup)
        else:
            backup = Path(state['stages']['backup']['path'])
            command[command.index('--backup') + 1] = str(backup)
            result_path.unlink(missing_ok=True)  # only this transient invocation summary; journals stay intact
        prior = state['stages'].get(stage, {})
        attempts = list(prior.get('attempts', []))
        entry = dict(status='running', attempts=attempts, path=str(backup if stage == 'backup' else workspace))
        state['stages'][stage] = entry
        state.update(status='pending', active_stage=stage)
        _write(path, state)
        log_path = directory / (stage + '.log')
        with log_path.open('ab') as log:
            process = subprocess.run(command, cwd=owner.ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
        receipt = _read(result_path) if stage == 'reconciliation' and result_path.exists() else None
        complete = process.returncode == 0
        if stage == 'backup':
            complete = complete and (backup / 'manifest.json').is_file()
            if complete:
                manifest = _read(backup / 'manifest.json')
                complete = (manifest.get('group') == config['group']
                            and manifest.get('neo4j', {}).get('uri') == config['neo4j_uri']
                            and manifest.get('neo4j', {}).get('database') == config['neo4j_database']
                            and Path(manifest.get('registry', '')).resolve() == Path(config['registry']).resolve())
        else:
            complete = (complete and receipt is not None and receipt.get('status') == 'complete'
                        and receipt.get('group') == config['group']
                        and receipt.get('database') == config['neo4j_database']
                        and receipt.get('target_id') == owner.neo4j_target_id(
                            dict(uri=config['neo4j_uri'], database=config['neo4j_database']))
                        and not receipt.get('counts', {}).get('transient_gpu_busy_deferred', 0)
                        and (not receipt.get('counts', {}).get('staged_operations', 0)
                             or receipt.get('applied_to_production') is True))
            if complete and receipt.get('counts', {}).get('staged_operations', 0):
                try:
                    from wary.graph.fold import dig
                    rollback_path = Path(receipt['receipt_path'])
                    if not rollback_path.is_absolute():
                        rollback_path = owner.ROOT / rollback_path
                    rollback = _read(rollback_path)
                    committed = _read(rollback_path.with_name('committed.json'))
                    complete = (committed.get('state') == 'committed'
                                and committed.get('plan_digest') == receipt.get('plan_digest')
                                and committed.get('receipt_digest') == rollback.get('receipt_digest')
                                and rollback.get('receipt_digest') == dig({k: v for k, v in rollback.items() if k != 'receipt_digest'}))
                except (KeyError, OSError, ValueError):
                    complete = False
        outcome = dict(exit_code=process.returncode, at=datetime.now(timezone.utc).isoformat(),
                       receipt=receipt, log=str(log_path), status='complete' if complete else 'incomplete')
        attempts.append(outcome)
        entry.update(status=outcome['status'], attempts=attempts)
        state['status'] = 'pending'
        _write(path, state)
        if not complete:
            return state
    if currency_mode != 'off' and state['stages'].get('currency', {}).get('status') != 'complete':
        if not _run_currency_follow_on(config, directory, env, limits, currency_mode, state, path):
            return state
    state.pop('active_stage', None)
    state['status'] = 'complete'
    _write(path, state)
    return state


def run(*, dry: bool = False) -> tuple[dict, int]:
    from wary.intake import holds, recurring_sources
    gate = holds.check_gate('nightly', state_dir=state_dir())
    if not gate['allowed']:
        return dict(status='held', gate=gate), 3
    try:
        child_env = holds.nightly_env(state_dir())
    except holds.NightlyGateClosed as exc:
        return dict(status='held', gate=exc.gate), 3
    config = _read(config_path())
    _validate(config)
    allow_zero_screen = config.get('screen_policy') == 'owner_confirmed_empty'
    effective_screen_policy = _require_schedule_screening(allow_zero_policy=allow_zero_screen)
    if dry:
        return dict(status='preview', screen_policy=effective_screen_policy, configuration=config,
                    pending=_read(state_dir() / 'recurring-pending.json')
                    if (state_dir() / 'recurring-pending.json').exists() else None,
                    note='No browser accounts or source folders enumerated, no admissions, model calls or graph writes'), 0
    with locked(state_dir() / 'recurring.lock', timeout=1):
        # Re-read approval and screening policy under the same lock as configure, before any export or resume.
        config = _read(config_path())
        _validate(config)
        allow_zero_screen = config.get('screen_policy') == 'owner_confirmed_empty'
        _require_schedule_screening(allow_zero_policy=allow_zero_screen)
        pending_path = state_dir() / 'recurring-pending.json'
        if pending_path.exists():
            pending = _read(pending_path)
            if pending['configuration_sha256'] != _digest(config):
                frozen_path = Path(pending['run_dir']) / 'configuration.json'
                frozen = _read(frozen_path) if frozen_path.exists() else {}
                approval_fields = {'version', 'approved_at', 'authorization', 'follow_on_authorization'}
                scope = lambda value: {k: v for k, v in value.items() if k not in approval_fields}
                if (not frozen or _digest(frozen) != pending['configuration_sha256']
                        or scope(frozen) != scope(config)):
                    raise ValueError('An unfinished run uses the previous configuration. Resume with that approved configuration '
                                     'or archive its checkpoint with wary schedule abandon --approve')
            directory = Path(pending['run_dir'])
            inventory = _read(directory / 'inventory.json')
        else:
            directory = owner.ROOT / 'data/runs/recurring' / datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
            directory.mkdir(parents=True)
            # Private browser accounts are captured interactively via browser-pull / browser-ready
            # so closed private windows overnight do not block scheduled ingestion or follow-on.
            scheduled_export_config = (dict(config, private_browser_sites=[])
                                       if config.get('private_browser_sites') else config)
            exports = _export(scheduled_export_config, directory)
            inventory = recurring_sources.capture_sources(
                config['sources'],
                directory,
                approved_by=config['approved_by'],
                approved_at=config['approved_at'],
                since=_effective_run_since(config),
                max_sources=config.get('max_sources'),
                allow_empty_screen=allow_zero_screen,
            )
            inventory['exports'] = exports
            if config.get('private_browser_sites'):
                inventory['private_browser_note'] = (
                    'Private browser accounts are captured via schedule browser-pull / browser-ready; '
                    'saved exports under data/sources/chat-exports were scanned.'
                )
            _write(directory / 'inventory.json', inventory)
            _write(directory / 'refs.json', inventory['refs'])
            _write(directory / 'configuration.json', config)
            pending = dict(configuration_sha256=_digest(config), run_dir=str(directory))
            _write(pending_path, pending)
        refs = inventory['refs']
        code = 0
        source_result = directory / 'source-result.json'
        sources_complete = source_result.exists() and _read(source_result).get('status') == 'complete'
        if refs and not sources_complete:
            gate = holds.check_gate('nightly', state_dir=state_dir())
            if not gate['allowed']:
                return dict(status='held', gate=gate, run_dir=str(directory)), 3
            budget_now = datetime.now().astimezone()
            limits = _daily_limits(config, directory, now=budget_now)
            if limits is None:
                result = dict(status='daily_allowance_exhausted', run_dir=str(directory),
                              next='The next local day resumes this frozen inventory with its new daily allowance')
                _write(state_dir() / 'recurring-latest.json', result)
                return result, 2
            invocation = dict(config, **limits)
            from wary.intake import personal_sources
            # Manual re-admission must not redirect an unfinished inventory to newer/different bytes.
            # Match the one-source team intake's manifest lock across the entire ingest child.
            with locked(personal_sources.MANIFEST.with_name(personal_sources.MANIFEST.name + '.lock')):
                admitted = {row['ref']: row for row in personal_sources._entries(personal_sources.MANIFEST, config['approved_by'])}
                for source in inventory['sources']:
                    entry = admitted.get(source['ref'], {})
                    if (entry.get('withdrawn_at') or entry.get('sha256') != source['sha256'] or
                            Path(entry.get('path', '')).resolve() != Path(source['snapshot_path']).resolve() or
                            hashlib.sha256(Path(source['snapshot_path']).read_bytes()).hexdigest() != source['sha256']):
                        raise ValueError('Frozen inventory admission changed; restore its approved source pins before resuming')
                with (directory / 'ingest.log').open('ab') as log:
                    tomorrow = datetime.combine(budget_now.date() + timedelta(days=1), time.min).astimezone()
                    process = subprocess.run(_ingest_command(invocation, directory, refs, dry=False),
                                             cwd=owner.ROOT, stdout=log, stderr=subprocess.STDOUT,
                                             env=dict(child_env, WARY_BUDGET_UNTIL=tomorrow.isoformat()))
            code = process.returncode
        _write(source_result, dict(status='complete' if code == 0 else 'incomplete', exit_code=code))
        capture_errors = bool(inventory.get('errors'))
        export_errors = any(row['exit_code'] for row in inventory.get('exports', []))
        run_follow_on = code == 0 and (bool(refs) or (not capture_errors and not export_errors))
        follow_on = (_follow_on(config, directory) if run_follow_on
                     else dict(status='pending', reason='source_capture_or_ingestion_incomplete'))
        complete = code == 0 and not capture_errors and not export_errors and follow_on['status'] == 'complete'
        result = dict(status='complete' if complete else 'incomplete', follow_on=follow_on,
                      run_dir=str(directory), sources=len(refs), capture_errors=inventory.get('errors', []),
                      exports=inventory.get('exports', []), ingest_exit=code,
                      completed_at=datetime.now(timezone.utc).isoformat(),
                      ingest_status=str(directory / 'ingest/status.json'), log=str(directory / 'ingest.log'))
        if inventory.get('private_browser_note'):
            result['private_browser_note'] = inventory['private_browser_note']
        _write(directory / 'result.json', result)
        _write(state_dir() / 'recurring-latest.json', result)
        if complete or (code == 0 and (capture_errors or export_errors) and (not refs or follow_on['status'] == 'complete')):
            # Discovery/export errors are re-examined on the next fresh inventory, while completed extraction is retained.
            pending_path.unlink(missing_ok=True)
        else:
            result['next'] = 'Rerun to resume the frozen inventory; inspect ingest.log and ingest/status.json. '
            result['next'] += 'The next local day renews the daily allowance without repeating completed stages. '
            result['next'] += 'Unsettled request reservations require the existing budget reconciliation procedure.'
        return result, code or (0 if complete else 2)


def configure_schedule_autostart(
    state_root: Path | None = None,
    *,
    at_time: str = '02:00',
    disable: bool = False,
) -> dict:
    """Register or remove an OS daily scheduled task running `wary schedule run`."""
    from wary.setup.platform import (
        assert_not_dev_runtime,
        default_state_root,
        install_cli_shim,
        register_darwin_launch_agent,
        register_windows_user_task,
        unregister_darwin_launch_agent,
        unregister_windows_user_task,
    )

    match = re.fullmatch(r'([01]\d|2[0-3]):([0-5]\d)', (at_time or '').strip())
    if not match:
        raise ValueError('Schedule --time must use 24-hour HH:MM format (e.g. 02:00)')
    hour, minute = int(match.group(1)), int(match.group(2))
    hhmm = f'{hour:02d}:{minute:02d}'

    resolved_state = (state_root or default_state_root()).expanduser().resolve()
    assert_not_dev_runtime(resolved_state)
    shim = install_cli_shim(resolved_state)

    from xml.sax.saxutils import escape as xml_escape

    if os.name == 'nt':
        from wary.setup.platform import _windows_wary_target_cmd

        task_name = 'Wary Nightly Capture'
        launcher = resolved_state / 'bin/run-schedule.cmd'
        if disable:
            return unregister_windows_user_task(task_name=task_name, launcher=launcher, runner=subprocess.run)
        esc_state = str(resolved_state).replace('%', '%%')
        target_cmd = _windows_wary_target_cmd()
        launcher.write_text(
            '@echo off\r\n'
            'chcp 65001 >nul\r\n'
            'REM Wary Engine: Nightly scheduled conversation capture and graph sync\r\n'
            'setlocal\r\n'
            f'set "WARY_STATE_ROOT={esc_state}"\r\n'
            f'{target_cmd} schedule run\r\n',
            encoding='utf-8',
            newline='',
        )
        res = register_windows_user_task(
            task_name=task_name,
            launcher=launcher,
            description='Wary Engine: nightly scheduled conversation capture and graph sync.',
            trigger_kind='daily',
            at_time=hhmm,
            start_when_available=True,
            runner=subprocess.run,
        )
        res['time'] = hhmm
        return res

    if sys.platform == 'darwin':
        label = 'dev.wary.nightly'
        plist_path = Path.home() / f'Library/LaunchAgents/{label}.plist'
        if disable:
            return unregister_darwin_launch_agent(plist_path=plist_path, label=label, runner=subprocess.run)
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        import shlex
        launcher = resolved_state / 'bin/run-schedule.sh'
        launcher.write_text(
            f'#!/bin/sh\n# Wary Engine: Nightly scheduled conversation capture and graph sync\n'
            f'export WARY_STATE_ROOT={shlex.quote(str(resolved_state))}\n'
            f'exec {shlex.quote(str(shim))} schedule run\n',
            encoding='utf-8',
        )
        launcher.chmod(0o755)
        plist_path.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0"><dict>\n'
            f'  <key>Label</key><string>{label}</string>\n'
            f'  <key>ProgramArguments</key><array><string>{xml_escape(str(launcher))}</string></array>\n'
            '  <key>StartCalendarInterval</key><dict>\n'
            f'    <key>Hour</key><integer>{hour}</integer>\n'
            f'    <key>Minute</key><integer>{minute}</integer>\n'
            '  </dict>\n'
            '</dict></plist>\n',
            encoding='utf-8',
        )
        res = register_darwin_launch_agent(plist_path=plist_path, label=label, runner=subprocess.run)
        res['time'] = hhmm
        res['launcher'] = str(launcher)
        return res

    unit_dir = Path.home() / '.config/systemd/user'
    service_path = unit_dir / 'wary-nightly.service'
    timer_path = unit_dir / 'wary-nightly.timer'
    systemctl = shutil.which('systemctl')
    if disable:
        existed = timer_path.exists() or service_path.exists()
        if existed:
            if not systemctl:
                raise RuntimeError(
                    f'Could not disable wary-nightly.timer: `systemctl` not found on PATH; preserved {timer_path}. '
                    'Disable and stop wary-nightly.timer manually before removing the systemd units.'
                )
            dis = subprocess.run([systemctl, '--user', 'disable', '--now', 'wary-nightly.timer'], capture_output=True, text=True)
            detail = (dis.stderr or dis.stdout or '').strip()
            low = detail.lower()
            bus_error = 'connect to bus' in low or 'dbus' in low or 'failed to get d-bus' in low
            benign = (not bus_error) and any(
                tok in low
                for tok in (
                    'unit wary-nightly.timer not loaded',
                    'unit wary-nightly.timer does not exist',
                    'wary-nightly.timer does not exist',
                    'wary-nightly.timer not-found',
                )
            )
            if dis.returncode != 0 and not benign:
                raise RuntimeError(
                    f'Could not disable wary-nightly.timer via systemctl ({detail[:200]}); preserved {timer_path}. '
                    'Run `systemctl --user disable --now wary-nightly.timer` in a user systemd session.'
                )
        timer_path.unlink(missing_ok=True)
        service_path.unlink(missing_ok=True)
        if systemctl:
            subprocess.run([systemctl, '--user', 'daemon-reload'], capture_output=True, text=True)
        return dict(platform='linux', service=str(service_path), timer=str(timer_path), enabled=False, removed=existed)
    unit_dir.mkdir(parents=True, exist_ok=True)
    def _escape_systemd(val: str) -> str:
        return val.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%')

    service_path.write_text(
        '[Unit]\nDescription=Wary Engine Nightly Scheduled Capture\n\n'
        f'[Service]\nType=oneshot\nEnvironment="WARY_STATE_ROOT={_escape_systemd(str(resolved_state))}"\n'
        f'ExecStart="{_escape_systemd(str(shim))}" schedule run\n',
        encoding='utf-8',
    )
    timer_path.write_text(
        '[Unit]\nDescription=Run Wary Engine Nightly Capture Daily\n\n'
        f'[Timer]\nOnCalendar=*-*-* {hhmm}:00\nPersistent=true\n\n'
        '[Install]\nWantedBy=timers.target\n',
        encoding='utf-8',
    )
    activated = False
    action_required = None
    if systemctl:
        rl = subprocess.run([systemctl, '--user', 'daemon-reload'], capture_output=True, text=True)
        en = subprocess.run([systemctl, '--user', 'enable', '--now', 'wary-nightly.timer'], capture_output=True, text=True) if rl.returncode == 0 else rl
        activated = rl.returncode == 0 and en.returncode == 0
        if not activated:
            action_required = (
                'Wrote systemd user units, but `systemctl --user daemon-reload && systemctl --user enable --now wary-nightly.timer` failed '
                f'({(en.stderr or en.stdout).strip()[:200]}). Run it from a user session with systemd --user active.'
            )
    else:
        action_required = 'Wrote systemd user units, but `systemctl` was not found on PATH; enable wary-nightly.timer manually.'
    out = dict(platform='linux', service=str(service_path), timer=str(timer_path), enabled=activated, units_written=True, time=hhmm)
    if action_required:
        out['action_required'] = action_required
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    configure_parser = actions.add_parser('configure', help='Preview or approve recurring source folders and per-run limits')
    configure_parser.add_argument('--source', action='append', help='KIND=ABSOLUTE_FOLDER; repeat for each source')
    configure_parser.add_argument('--browser-site', action='append', choices=('chatgpt', 'claude', 'gemini'))
    configure_parser.add_argument('--private-browser-site', action='append', choices=('chatgpt', 'claude', 'gemini'))
    configure_parser.add_argument('--exporter', help='Installed tools/chat-export/cli.py')
    configure_parser.add_argument('--profile', choices=('local', 'api'))
    configure_parser.add_argument('--provider')
    configure_parser.add_argument('--group')
    configure_parser.add_argument('--neo4j-uri')
    configure_parser.add_argument('--neo4j-database')
    configure_parser.add_argument('--registry', type=Path)
    configure_parser.add_argument('--dollars', type=float, required=True, help='Maximum API USD per local day, shared across scheduled retries and inventories')
    configure_parser.add_argument('--calls', type=int, required=True, help='Maximum provider calls per local day')
    configure_parser.add_argument('--lookback-days', type=int, default=30,
                                  help='Default monthly lookback window in days on fresh schedules (default: 30; pass --all-history to scan all)')
    configure_parser.add_argument('--since', help='Explicit ISO date floor YYYY-MM-DD (overrides --lookback-days)')
    configure_parser.add_argument('--all-history', action='store_true',
                                  help='Explicitly opt into scanning all historical conversations instead of the default lookback window')
    configure_parser.add_argument('--max-sources', type=int, default=20,
                                  help='Maximum newest sources admitted/exported per scheduled run (default: 20; 0 = unlimited)')
    configure_parser.add_argument('--currency', choices=CURRENCY_MODES, default='judge',
                                  help='Bounded read-only currency follow-on mode (default: judge; never runs apply automatically)')
    configure_parser.add_argument('--approve', action='store_true', help='Authorize all current and future owner conversations within these folders')
    actions.add_parser('run', help='Export, discover and ingest, resuming an unfinished inventory').add_argument('--dry-run', action='store_true')
    actions.add_parser('status', help='Show approval, pending work and last run result')
    audit_parser = actions.add_parser('audit', help='Reconcile saved native chats with ingestion and optional graph/canonical evidence')
    audit_parser.add_argument('--source', action='append', help='Read-only scope KIND=ABSOLUTE_FOLDER; does not approve ingestion')
    audit_parser.add_argument('--device')
    audit_parser.add_argument('--group')
    audit_parser.add_argument('--verify-graph', action='store_true', help='Read configured Neo4j; no inference or graph writes')
    audit_parser.add_argument('--canonical-report', type=Path)
    audit_parser.add_argument('--json', action='store_true')
    audit_parser.add_argument('--output', type=Path, help='Write a metadata-only JSON report to a new file')
    actions.add_parser('browser-pull', help='Capture configured browser accounts now; retain exports for this or the next ingestion inventory')
    autostart_parser = actions.add_parser('autostart', help='Register or remove the OS daily scheduled task for `wary schedule run`')
    autostart_parser.add_argument('--time', default='02:00', help='Local 24-hour run time HH:MM (default: 02:00)')
    autostart_parser.add_argument('--disable', action='store_true', help='Remove the OS nightly scheduled capture task')
    autostart_parser.add_argument('--state-root', type=Path, default=None, help='Override private Wary state root')
    actions.add_parser('abandon', help='Archive the pending run checkpoint without deleting its evidence').add_argument('--approve', action='store_true')
    args = parser.parse_args(argv)
    try:
        owner.load_env_defaults()
        if args.action == 'audit':
            from wary.intake import coverage
            scopes = None
            if args.source:
                scopes = []
                from wary.intake.admit import KIND_CHOICES
                for value in args.source:
                    kind, separator, path = value.partition('=')
                    if not separator or kind not in KIND_CHOICES or not Path(path).expanduser().is_absolute():
                        raise ValueError('Each audit --source must be KIND=ABSOLUTE_FOLDER')
                    scopes.append(dict(kind=kind, path=str(Path(path).expanduser())))
            result = coverage.audit(scopes=scopes, device=args.device, group=args.group,
                                    verify_graph=args.verify_graph, canonical_report=args.canonical_report)
            if args.output:
                # Exclusive create: an audit must not overwrite source evidence or configuration.
                with args.output.open('x', encoding='utf-8') as stream:
                    json.dump(result, stream, ensure_ascii=False, indent=2, allow_nan=False)
                    stream.write('\n')
            print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else coverage.render(result))
            return 2 if result['status'] == 'attention_required' else 0
        elif args.action == 'configure':
            result, code = configure(args), 0
        elif args.action == 'run':
            result, code = run(dry=args.dry_run)
        elif args.action == 'status':
            result = {name: _read(path) if path.exists() else None for name, path in
                      (('configuration', config_path()), ('pending', state_dir() / 'recurring-pending.json'),
                       ('latest', state_dir() / 'recurring-latest.json'))}
            code = 0
        elif args.action == 'browser-pull':
            with locked(state_dir() / 'recurring.lock', timeout=1):
                config = _read(config_path())
                _validate(config)
                _require_schedule_screening(allow_zero_policy=(config.get('screen_policy') == 'owner_confirmed_empty'))
                directory = owner.ROOT / 'data/runs/browser-capture' / datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
                directory.mkdir(parents=True)
                exports = _export(config, directory)
                code = 2 if any(row['exit_code'] for row in exports) else 0
                result = dict(status='complete' if not code else 'action_required', exports=exports,
                              next='Exports will be picked up by scheduled ingestion; private windows can close after successful pulls')
                _write(directory / 'result.json', result)
        elif args.action == 'autostart':
            result = configure_schedule_autostart(args.state_root, at_time=args.time, disable=args.disable)
            code = 1 if (not args.disable and result.get('enabled') is False) else 0
        else:
            if not args.approve:
                raise ValueError('Archiving an unfinished checkpoint requires --approve; its frozen evidence is retained')
            with locked(state_dir() / 'recurring.lock', timeout=1):
                path = state_dir() / 'recurring-pending.json'
                result = dict(status='no_pending_run')
                if path.exists():
                    pending = _read(path)
                    _write(Path(pending['run_dir']) / 'checkpoint-archived.json',
                           dict(pending, archived_at=datetime.now(timezone.utc).isoformat(), archived_by=owner.owner_name()))
                    path.unlink()
                    result = dict(status='checkpoint_archived', run_dir=pending['run_dir'])
            code = 0
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return code
    except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
        print(json.dumps(dict(status='stopped', error=str(exc)), ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
