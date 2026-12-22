"""No-model corpus preflight using the loader's approved-source adapters and projection.

Stdout contains only counts, opaque hashes and categorical outcomes. Optional local
details with source identities must be written under ignored data/.
Exit zero means the selected enumeration/screen/projection scope is usable,
including explicitly accepted attachment gaps; it never means capture completeness
or readiness of model extraction, ingestion, persistence or search.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import importlib
import importlib.util
import json
import os
from pathlib import Path
import sys

if not __package__:
    _pkg_parent = str(Path(__file__).resolve().parents[2])
    if _pkg_parent not in sys.path:
        sys.path.insert(0, _pkg_parent)

from wary.graph import projector as loader

LIMITATIONS = [
    "This checks production source adapters, deterministic screening and dialogue projection only; no model or graph calls.",
    "Eligible means unflagged nonempty projected dialogue, not approved extraction quality or verified graph completeness.",
    "Flagged sources require the existing Scrub model review before any retained note can be loaded.",
    "Held-out source contents are not projected or screened by this report.",
    "Physical Codex files include excluded subagents; their markers are counted without projecting their contents.",
    "Source failures are explicit; an adapter enumeration failure marks remaining coverage incomplete.",
    "The selected profile chooses its approved adapters from configuration and configured source admissions.",
    "Accepted missing attachment contents remain missing. Scope usability is distinct from capture, native-evidence and attachment-content completeness.",
    "Attachment coverage is unknown for legacy items without a native capture report; successful projection does not establish attachment completeness.",
    "A complete native capture contract can preserve attachment references whose bytes remain unverified. Unverified referenced content is unknown, not complete or proven missing; these labels do not change admission.",
    "Unverified-reference counts reflect explicit attachment_bytes_verified=false reports; known missing content is reported separately in coverage-gap counts.",
    "Live capture files may change during enumeration; hashes identify the versions read, not an atomic filesystem snapshot.",
    "Source absence, parse success and retained message counts do not establish semantic completeness or correct attribution.",
]


def capture_summary(item):
    """Describe adapter evidence without exposing native message/attachment IDs.

    Only an exact gap set repeated in the capture report, admitted item and source
    decision can be reported as accepted. Other defects are still blocking.
    """
    legacy_issues = list(item.get('capture_issues') or [])
    report = item.get('capture_report')
    if report is None:
        return dict(capture_complete=not legacy_issues, native_evidence_complete=not legacy_issues,
                    attachment_content_complete=None, attachment_reference_count=None,
                    attachment_bytes_verified=None, unverified_attachment_reference_count=0,
                    capture_report_checked=False,
                    capture_scope_usable=not legacy_issues,
                    accepted_coverage_gap_counts={}, unaccepted_coverage_gap_counts={})
    if not isinstance(report, dict):
        raise ValueError('capture_report_invalid')
    issues = report.get('issues') or []
    attachment_issues = [issue for issue in issues
                         if issue.get('category') == 'referenced_attachment_content_missing']
    other_issues = [issue for issue in issues if issue not in attachment_issues]
    missing_count = sum(issue.get('count', 1) for issue in attachment_issues)
    attachment_report = report.get('attachments') or {}
    missing_count = max(missing_count, attachment_report.get('without_content', 0))
    # ChatGPT reports reference totals and byte verification separately; it has no
    # Claude-style attachments.without_content field. A missing field is no proof
    # that referenced content exists or has been verified.
    reference_count = report.get('attachment_references', attachment_report.get('references'))
    bytes_verified = report.get('attachment_bytes_verified')
    if missing_count:
        attachment_complete = False
    elif reference_count == 0:
        attachment_complete = True
    elif reference_count is not None and reference_count > 0:
        attachment_complete = (True if bytes_verified is True
                               or attachment_report.get('with_text', 0) >= reference_count else None)
    else:
        attachment_complete = None
    accepted = item.get('accepted_coverage_gaps') or []
    declared = report.get('accepted_coverage_gaps') or []
    decision = item.get('source_admission') or {}

    def identities(gaps):
        values = [(gap['message_id'], gap['field'], gap['index'], gap['category']) for gap in gaps]
        if len(values) != len(set(values)):
            raise ValueError('duplicate_accepted_gap')
        return set(values)

    accepted_exact = bool(accepted) and (
        identities(accepted) == identities(declared) == identities(decision.get('accepted_coverage_gaps') or [])
        and len(accepted) == missing_count
        and all(gap['category'] == 'referenced_attachment_content_missing' for gap in accepted))
    incomplete = report.get('capture_contract_complete') is not True
    unexplained_incomplete = (incomplete and not missing_count and not other_issues
                              or report.get('structurally_valid') is False)
    native_complete = not legacy_issues and not other_issues and not unexplained_incomplete
    accepted_counts = {'referenced_attachment_content_missing': missing_count} if accepted_exact else {}
    unaccepted_counts = {}
    if missing_count and not accepted_exact:
        unaccepted_counts['referenced_attachment_content_missing'] = missing_count
    if other_issues:
        unaccepted_counts['native_capture_issue'] = len(other_issues)
    if unexplained_incomplete:
        unaccepted_counts['capture_report_incomplete'] = 1
    if (accepted or declared or decision.get('accepted_coverage_gaps')) and not accepted_exact:
        unaccepted_counts['accepted_gap_set_mismatch'] = 1
    return dict(capture_complete=not incomplete and not legacy_issues and not missing_count and not other_issues,
                native_evidence_complete=native_complete,
                attachment_content_complete=attachment_complete,
                attachment_reference_count=reference_count,
                attachment_bytes_verified=bytes_verified,
                unverified_attachment_reference_count=(reference_count or 0) if bytes_verified is False else 0,
                capture_report_checked=True,
                capture_scope_usable=native_complete and not unaccepted_counts,
                accepted_coverage_gap_counts=accepted_counts,
                unaccepted_coverage_gap_counts=unaccepted_counts)


def inspect_item(item, screen_list):
    """Follow the loader's dry-run order; count its retained dialogue, not raw traffic."""
    if item.get("source_excluded"):
        return dict(source_id=loader.digest(item["ref"]), status="excluded_" + item["source_excluded"],
                    parsed=False, screen="not_run")
    if item.get("source_error"):
        return dict(source_id=loader.digest(item["ref"]), status="failure", parsed=False,
                    failure_stage="source_parse", category=item.get("source_error_category", "source_parse_failed"))
    result = dict(source_id=loader.digest(item["ref"]),
                  source_hash=loader.digest(item["raw"] + "\n" + item["context"]),
                  status="held_out", parsed=True, screen="not_run", messages={}, timing={})
    if item.get("held_out") is True:
        return result
    if loader.source_review_pending(item):
        result['status'] = 'source_review_required'
        return result
    result.update(capture_summary(item))
    blocks = item["dialogue"](item["raw"])
    text = item["cleaner"](item["raw"])
    matches = loader.scrub.screen_source(item, screen_list, cleaned=text)
    result["screen"] = "flagged" if matches.flagged else "clean"
    if loader.render(blocks) != text:
        raise ValueError("projection_mismatch")
    result["messages"] = dict(Counter(
        "user" if (block.get("role") == "user" or loader.owner.is_owner_name(block.get("speaker"))) else "assistant"
        for block in blocks
    ))
    result['messages_without_native_id'] = sum(not block.get('id') for block in blocks)
    timing = Counter()
    for block in blocks:
        at = block.get("at")
        basis = block.get("time_basis", "") or ""
        if at is None:
            timing["message_time_absent"] += 1
            timing["fallback_reference_available" if item.get("when") else "reference_time_absent"] += 1
        elif basis and basis != "message time" and not (basis.lower().startswith('native') and 'unknown' not in basis.lower()):
            timing["inferred_message_time"] += 1
        else:
            timing["native_message_time"] += 1
            if at.tzinfo is None:
                timing["timezone_absent"] += 1
    result["timing"] = dict(timing)
    result["reference_time_basis"] = item.get("untimed", "unknown")
    # Flagged dialogue is counted only as projected evidence, not promised clean-episode retention.
    result["status"] = "empty" if not text.strip() else "flagged" if result["screen"] == "flagged" else "eligible"
    result["scrub_eligible"] = bool(text.strip() and result["screen"] == "flagged" and result.get("capture_scope_usable"))
    result["projected_characters"] = len(text)
    result["planned_clean_episodes"] = len(loader.episode_parts(blocks)) if result["status"] == "eligible" else 0
    if not result['capture_scope_usable']:
        result['status'] = 'capture_incomplete'
        if item.get('capture_issues'):
            result['capture_issues'] = list(item['capture_issues'])
        result['planned_clean_episodes'] = 0
    return result


def run(*, adapters=None, screen_list=None, no_screen_rules: bool = False):
    adapters = adapters if adapters is not None else [("approved", loader.sources)]
    rows, details, failures, families = [], [], [], []
    if screen_list is None:
        try:
            screen_list = loader.scrub.ScreenList.load()
            screen_list.require_active_rules(allow_empty=no_screen_rules)
        except Exception as error:
            return dict(projection=loader.PROJECTION, policy=loader.memory_model.POLICY_VERSION,
                        complete=False, counts={"failures": 1}, sources=[], families=[],
                        failures=[dict(stage="screen_configuration", category=type(error).__name__)],
                        limitations=LIMITATIONS), []
    for family, adapter in adapters:
        family_result = dict(family=family, yielded=0, enumeration_complete=True)
        try:
            iterator = iter(adapter())
            while True:
                try:
                    item = next(iterator)
                except StopIteration:
                    break
                family_result["yielded"] += 1
                try:
                    row = inspect_item(item, screen_list)
                    row["family"] = family
                    if row["status"] == "failure":
                        failures.append({key: row[key] for key in ("family", "source_id", "failure_stage", "category")})
                except Exception as error:
                    row = dict(family=family, source_id=loader.digest(item.get("ref", "unknown")),
                               status="failure", failure_stage="projection_or_screen", category=type(error).__name__)
                    failures.append({key: row[key] for key in ("family", "source_id", "failure_stage", "category")})
                kind = str(item.get("kind") or "")
                row["source_family"] = "codex" if kind == "Codex session" else "export" if kind.startswith("ChatGPT") else family
                row["physical_codex_file"] = row["source_family"] == "codex" and item.get("ref") != "codex:container"
                rows.append(row)
                details.append(dict(row, ref=item.get("ref")))
        except Exception as error:
            family_result["enumeration_complete"] = False
            failures.append(dict(family=family, stage="source_enumeration", category=type(error).__name__))
        families.append(family_result)
    counts = Counter(row["status"] for row in rows)
    counts["yielded_sources"] = len(rows)
    counts["in_scope_sources"] = sum(not row["status"].startswith("excluded_") for row in rows)
    counts["physical_codex_files"] = sum(row.get("physical_codex_file", False) for row in rows)
    counts["parsed_sources"] = sum(row.get("parsed", False) for row in rows)
    counts["screen_passed"] = sum(row.get("screen") == "clean" for row in rows)
    counts["screen_flagged"] = sum(row.get("screen") == "flagged" for row in rows)
    counts["screen_active_rules"] = screen_list.rule_count
    counts["failures"] = len(failures)
    messages, timing = Counter(), Counter()
    eligible_messages = Counter()
    for row in rows:
        messages.update(row.get("messages", {}))
        timing.update(row.get("timing", {}))
        if row["status"] == "eligible":
            eligible_messages.update(row.get("messages", {}))
    accepted_gaps, unaccepted_gaps = Counter(), Counter()
    for row in rows:
        accepted_gaps.update(row.get('accepted_coverage_gap_counts', {}))
        unaccepted_gaps.update(row.get('unaccepted_coverage_gap_counts', {}))
    relevant = [row for row in rows if not row['status'].startswith('excluded_') and row['status'] != 'held_out']
    def evidence_complete(field):
        values = [row.get(field) for row in relevant]
        return False if failures or False in values else None if not values or None in values else True
    selected_scope_usable = (bool(counts['eligible']) and not failures and not counts['capture_incomplete']
                             and not counts['source_review_required'])
    counts['sources_with_accepted_coverage_gaps'] = sum(bool(row.get('accepted_coverage_gap_counts')) for row in rows)
    counts['unverified_attachment_references'] = sum(row.get('unverified_attachment_reference_count', 0) for row in rows)
    result = dict(generated_at=datetime.now(timezone.utc).isoformat(),
                  completion_scope="source_enumeration_screen_and_projection_only",
                  projection=loader.PROJECTION, policy=loader.memory_model.POLICY_VERSION,
                  **screen_list.report(allow_empty=no_screen_rules),
                  complete=not failures, capture_complete=evidence_complete('capture_complete'),
                  capture_completeness_scope='declared_adapter_capture_contract',
                  native_evidence_complete=evidence_complete('native_evidence_complete'),
                  attachment_content_complete=evidence_complete('attachment_content_complete'),
                  accepted_coverage_gap_counts=dict(accepted_gaps), unaccepted_coverage_gap_counts=dict(unaccepted_gaps),
                  selected_scope_usable=selected_scope_usable,
                  exit_zero_scope='selected_source_enumeration_screen_projection_only',
                  admission_complete=not counts['source_review_required'], counts=dict(counts),
                  projected_messages=dict(messages), eligible_messages=dict(eligible_messages), timing=dict(timing),
                  families=families, failures=failures, sources=rows, limitations=LIMITATIONS)
    return result, details


def _hook_receipt_summary():
    """Read local hook switch and operator-status metadata without exposing session IDs or text."""
    memory_dir = Path(loader.owner.env('MEMORY_DIR') or (loader.REPO / 'data/state/memory'))
    switch_path = memory_dir / 'settings.json'
    summary = dict(enabled=False, effective_enabled=False, all_sessions=False,
                   arm_remaining=0, bound_sessions=0, judge=False)
    if switch_path.is_file():
        try:
            switch = json.loads(switch_path.read_text(encoding='utf-8'))
            if not isinstance(switch, dict):
                raise ValueError('Hook settings must be a JSON object.')
        except (OSError, ValueError) as exc:
            summary['configuration_error'] = type(exc).__name__
            return summary
        override = loader.owner.env('HOOK_ENABLED')
        enabled = bool(switch.get('enabled'))
        summary.update(
            enabled=enabled,
            effective_enabled=enabled and (override or '').lower() not in ('0', 'false', 'off', 'no'),
            all_sessions=bool(switch.get('all')),
            arm_remaining=int(switch.get('arm') or 0),
            bound_sessions=len(switch.get('sessions') or []),
            judge=bool(switch.get('judge')),
        )
    status_path = memory_dir / 'operator-status.json'
    if status_path.is_file():
        try:
            op = json.loads(status_path.read_text(encoding='utf-8'))
            if isinstance(op, dict):
                summary.update(
                    last_status=op.get('status'),
                    last_selection=op.get('selection'),
                    last_at=op.get('at'),
                    last_records=int(op.get('records') or 0),
                    last_source_conversations=int(op.get('source_conversations') or 0),
                )
                prepared = op.get('last_context_prepared')
                if isinstance(prepared, dict):
                    summary['last_context_prepared_at'] = prepared.get('at')
                failed = op.get('last_failure')
                if isinstance(failed, dict):
                    summary['last_failure_at'] = failed.get('at')
                    summary['last_failure_selection'] = failed.get('selection')
        except (OSError, ValueError, TypeError) as exc:
            summary['operator_status_error'] = type(exc).__name__
    return summary


def _review_queue_summary():
    """Count open review-queue items by kind without exposing record text or source refs."""
    try:
        from wary.graph import review_queue
        path = review_queue.queue_path()
        if not path.is_file():
            return dict(open=0, open_by_kind={})
        queued = review_queue.rows()
        settled = {r['settles'] for r in queued if r.get('kind') == 'resolved' and r.get('settles')}
        open_rows = [r for r in queued if r.get('kind') != 'resolved' and r.get('id') not in settled]
        by_kind = dict(Counter(r.get('kind') or 'unknown' for r in open_rows))
        return dict(open=len(open_rows), open_by_kind=by_kind)
    except (ImportError, OSError, ValueError, KeyError, TypeError) as exc:
        return dict(open=None, error=type(exc).__name__)


def receipt_status(run_dir=None):
    """Read local operator receipts without opening transcripts or contacting any service."""
    from wary.intake import personal_sources
    from wary.graph import projection_target, records

    try:
        loaded_screen = loader.scrub.ScreenList.load()
        screen_report = loaded_screen.report()
    except Exception as error:
        return dict(scope='local_receipts', error='screen_configuration', category=type(error).__name__), False

    group = loader.owner.default_group()
    target = dict(group=group, database=loader.owner.neo4j_settings()['database'],
                  target_id=loader.owner.neo4j_target_id(),
                  profile=loader.owner.default_profile(),
                  mcp_url=loader.owner.mcp_url())
    admissions = personal_sources._entries(personal_sources.MANIFEST, loader.owner.owner_name())
    projection_dir = records.group_directory(loader.REPO / 'data/state/record-projection', group)
    try:
        target_pinned = projection_target.matches(projection_dir, target['target_id'])
    except ValueError as error:
        return dict(scope='local_receipts', configured_target=target, error=str(error)), False
    ledger = projection_dir / 'projected.jsonl'
    latest = None
    if ledger.exists():
        with ledger.open(encoding='utf-8') as stream:
            for line in stream:
                if line.strip():
                    row = json.loads(line)
                    if row['status'] == 'committed':
                        latest = {key: row.get(key) for key in ('at', 'revision', 'written')}
    active_admissions = sum(not entry.get('withdrawn_at') for entry in admissions)
    hook = _hook_receipt_summary()
    queue = _review_queue_summary()
    hook_active = bool(hook.get('effective_enabled') and (
        hook.get('all_sessions') or hook.get('arm_remaining', 0) > 0 or hook.get('bound_sessions', 0) > 0))
    has_screen_rules = loaded_screen.rule_count > 0
    screen_policy = loaded_screen.effective_policy()
    screen_configured = loaded_screen.is_configured
    has_admissions = active_admissions > 0
    has_projection = latest is not None and target_pinned
    queue_open = queue.get('open')
    queue_clear = queue_open == 0
    if not screen_configured:
        next_step = (
            'Configure confidential screening rules locally in data/screen.txt '
            '(or run `wary setup --screen` in your own terminal to add rules or explicitly confirm no confidential rules) '
            'before admitting sources.'
        )
    elif not has_admissions:
        next_step = 'Run wary admit to preview and approve one source.'
    elif latest is not None and not target_pinned:
        next_step = 'Verify the legacy checkpoint on its original database using wary ingest --dry-run.'
    elif not has_projection:
        next_step = 'Run a dry-run and authorized ingest to project records into this group.'
    elif not hook_active:
        next_step = 'Run wary hook arm 1 (or wary hook on) before testing recall in a fresh session.'
    elif queue_open:
        next_step = 'Inspect open review-queue items before treating the graph as complete.'
    else:
        next_step = 'Local receipts look ready; verify live Neo4j connectivity via MCP get_status and test recall in a fresh session.'
    readiness = dict(
        has_screen_rules=has_screen_rules,
        screen_configured=screen_configured,
        screen_policy=screen_policy,
        has_admissions=has_admissions,
        has_projection=has_projection,
        hook_active=hook_active,
        review_queue_clear=queue_clear,
        next_step=next_step,
    )
    report = dict(scope='local_receipts', configured_target=target, **screen_report,
                  personal_admissions=active_admissions,
                  withdrawn=sum(bool(entry.get('withdrawn_at')) for entry in admissions),
                  group_ledger_last_commit=latest, projection_target_pinned=target_pinned,
                  projection_scope=('local ledger for this group and target' if target_pinned else
                                    'local ledger for this group name'),
                  hook=hook, review_queue=queue, local_readiness=readiness,
                  graph_check='Call get_status on the registered Wary MCP service.',
                  hook_check='Run wary hook status to see the last attempt and last_context_prepared.')
    if run_dir is None:
        return report, True
    path = run_dir / 'status.json'
    if not path.is_file():
        report['run'] = {'status': 'missing_status_receipt'}
        return report, False
    state = json.loads(path.read_text(encoding='utf-8'))
    target_keys = ('group', 'database', 'target_id')
    recorded = {key: state.get(key) for key in target_keys}
    expected_target = {key: target[key] for key in target_keys}
    conflict = any(value is not None and value != expected_target[key] for key, value in recorded.items())
    if conflict:
        report['run'] = {'target_match': 'mismatch'}
        return report, False
    sources = state['sources']
    run = dict(target_match='matched' if recorded == expected_target else 'unrecorded',
               sources=len(sources),
               next_steps=dict(Counter(s.get('next') or 'unspecified' for s in sources.values())),
               errors=dict(Counter(s['error_class'] for s in sources.values() if s.get('error_class'))),
               halt=(state.get('halt') or {}).get('kind'))
    budget = run_dir / 'budget.jsonl'
    if budget.is_file():
        with budget.open(encoding='utf-8') as stream:
            costs = [float(json.loads(line)['dollars']) for line in stream if line.strip()]
        run.update(recorded_calls=len(costs), recorded_dollars=round(sum(costs), 9))
    reservations = budget.with_suffix('.jsonl.reservations.json')
    if reservations.is_file():
        saved = json.loads(reservations.read_text(encoding='utf-8'))
        run['reservation_states'] = dict(Counter(row['status'] for row in saved['reservations'].values()))
    report['run'] = run
    return report, True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('api', 'local'), default=loader.owner.default_profile())
    parser.add_argument("--details", help="optional private JSON output under ignored data/; contains source identities")
    parser.add_argument('--status', action='store_true', help='read local admission and projection receipts')
    parser.add_argument('--run', type=Path, help='include status and budget receipts for this ingestion run')
    parser.add_argument('--no-screen-rules', action='store_true',
                        help='explicitly confirm preflight with zero active screening rules')
    args = parser.parse_args(argv)
    if args.run and not args.status:
        parser.error('--run requires --status')
    if args.status:
        if args.details:
            parser.error('--details applies only to source preflight')
        run_arg = args.run
        if run_arg is not None and not run_arg.expanduser().is_absolute():
            cwd_cand = (Path.cwd() / run_arg).resolve()
            run_arg = cwd_cand if cwd_cand.is_dir() else (loader.REPO / run_arg).resolve()
        try:
            result, ok = receipt_status(run_arg)
        except (ValueError, KeyError, TypeError, OSError, RuntimeError, AttributeError) as error:
            result, ok = dict(scope='local_receipts', error='unreadable_configuration_or_receipt',
                              category=type(error).__name__), False
        print(json.dumps(result, indent=2))
        return int(not ok)
    # No vendor clients are imported/constructed by this module. Configure local
    # environment before source enumeration can import any profile-specific code.
    loader.runtime_profile.configure(args.profile)
    details_path = None
    if args.details:
        raw_details = Path(args.details)
        details_path = (raw_details if raw_details.is_absolute() else (loader.REPO / raw_details)).resolve()
        data_root = (loader.REPO / "data").resolve()
        if not details_path.is_relative_to(data_root) or details_path == data_root or details_path.suffix != ".json":
            parser.error("--details must be a .json file inside this repository's ignored data/ directory")
    result, details = run(no_screen_rules=args.no_screen_rules)
    if args.profile == 'local':
        from wary.extract import local_profile
        require_nomic = loader.runtime_profile.local_embedding_backend() == 'onnx'
        smoke = local_profile.smoke_check_local_onnx(require_nomic=require_nomic)
        if smoke['checked'] or not smoke['ok']:
            result['local_onnx_smoke'] = smoke
        if not smoke['ok']:
            result['selected_scope_usable'] = False
            result['complete'] = False
            result.setdefault('failures', []).append(
                dict(stage='local_onnx_smoke', category='LocalOnnxSmokeError', errors=smoke['errors'])
            )
            result.setdefault('counts', {})['failures'] = len(result['failures'])
    if details_path:
        details_path.parent.mkdir(parents=True, exist_ok=True)
        details_path.write_text(json.dumps(dict(report=result, details=details), indent=2), encoding="utf-8")
    print(json.dumps(result, indent=2))
    return int(not result.get('selected_scope_usable', False))


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure") and (getattr(sys.stdout, "encoding", "") or "").lower().replace("_", "").replace("-", "") != "utf8":
        sys.stdout.reconfigure(encoding="utf-8", errors=getattr(sys.stdout, "errors", None))
    raise SystemExit(main())
