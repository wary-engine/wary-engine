"""Assemble a bounded memory package for one user turn from accepted Wary Engine records.

Client-neutral: IDE hooks or adapters supply the prompt, an optional previous user prompt and a service URL,
and receive the text to inject plus a receipt of what was searched, kept and omitted. Queries use the user's own
words and records are rendered deterministically from their accepted fields.

    assemble(url, prompt, previous=None, deadline=10.0, judge=False, conversation='') -> dict(status, context, ...)

judge: when enabled, the configured judge reads up to JUDGE_CANDIDATES records with the conversation,
and only the records it selects are supplied.

shown: records already supplied in this session's active context are filtered before selection so slots go to unseen
records and omissions are logged as 'already shown'.

artifacts: passages of files and reports generated in chats and uploaded documents searched via search_artifacts,
offered alongside article passages only when enabled and kept by the judge. Rendered with title, kind, chat and
author (assistant or not established, never the user).

status is 'memory' (records supplied), 'no-match' (searched, nothing cleared the relevance floor or judge kept
nothing; context is empty) or 'unavailable' (service or judge down, timeout or malformed reply; nothing injected).
"""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
from datetime import datetime
import importlib
import json
import math
import os
import socket
from pathlib import Path
import re
import sys
import time
from urllib.parse import urlsplit


if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
import wary.recall
from wary.recall import hook_queries as _queries
from wary.recall.hook_queries import continuation_prompt
from wary.recall import named_scope
from wary.recall import hook_render as _render
from wary.recall import hook_retrieve as _retrieve
from wary.recall import hook_select as _selector
from wary.intake import owner
from wary.graph import person_names
from wary.extract import runtime_profile
from wary.recall import selection_representation
from wary.recall import hook_query_planner as _query_planner
from wary.recall.hook_query_planner import plan_queries
from wary.recall.hook_queries import SEARCHES, ANNOTATION_SEARCHES, QUERY_CHARACTERS, MENTION_CHARS, TASK_QUERIES, TASK_CONTEXT, PROJECT_SCOPE, WIDE_SEARCH, WIDE_TURNS, WIDE_TURN_FLOOR, WIDE_CANDIDATES, QUIET_CONFIRMATION_PREGATE, is_quiet_confirmation, _turn_pattern, TURN, LINK, WINDOWS_FOLDERS, SELECTED, PARSER_LABELS, _expand_standing_entries, _load_standing_files, _tiers, _DEFAULT_STANDING_FILES, STANDING_FILES, TIERS, _plain, standing_in, clip_query, search_text, parser_sections, own_words, mention_text, search_order, annotation_queries, pairs_previous, long_prompt, closing_query, conversation_turns, opening, closing, task_queries, project_queries, widen, queries, workspace_tokens, _content_tokens
from wary.recall.hook_render import RECORDS, CHARACTERS, EVIDENCE_GROUPS, PASSAGE_FLOOR_LOGIT, PASSAGE_FLOOR, PASSAGE_EXCERPT, PASSAGE_JUDGE_TEXT, ARTIFACT_FLOOR_LOGIT, ARTIFACT_FLOOR, _tier_headings, TIER_HEADINGS, OPEN, CLOSE, PREAMBLE, LATER, relation_phrase, assertion_leaves, assertion_candidates, sibling_note, neutral_placement_enabled, neutral_placement_note, structural_route, typed_edge_facet, judge_line, render_record, evidence_ref, group_key, member_line, join_group, hold_group, kept_log, wrap, EXCERPT, render_episode, render_passage, artifact_author, artifact_claim, artifact_chat, render_artifact, shared_evidence_refs, render, package, passage_log, artifact_log, artifacts_over, artifact_candidate, passages_over, passage_candidate, recall_candidate, source_recall_log, UNAVAILABLE
from wary.recall.hook_retrieve import CANDIDATES, GROUP_ASSERTIONS, FLOOR_LOGIT, FLOOR, matches, call, retrieval_branches, unsupported_setting, retrieve, KEPT_NODES, KEPT_NODES_SECONDS, edge_nodes, kept_nodes, NODE_HOP, NODE_HOP_KINDS, hook_incoming_members_enabled, SUBJECT_SEARCH, RANKED_SUBJECT_SEARCH, SUBJECT_NODES, SUBJECT_CLAIM_BATCH, SUBJECT_SECONDS, SUBJECT_RECALL_SECONDS, DISCOURSE_WORDS, GENERIC_MENTIONS, literal_mention_matches, subject_properties, subject_candidates, subject_snapshot, selected_subject_continuations, node_claims, node_hop, search_all, SOURCE_RECALL_WINDOWS, SOURCE_RECALL_SECONDS, SOURCE_RECALL_EXCERPT, RECALL_QUESTION, RECOMMENDATION_TARGET, RECOMMENDATION_CUE, RECALL_AT_END, recall_subject, recall_excerpt, recall_windows, format_error
from wary.recall.hook_select import JUDGE_URL, JUDGE_MODEL, BATCH_WAIT, _BATCH_OBSERVED, HOOK_JUDGE, JUDGE_CANDIDATES, JUDGE_CONTEXT, JUDGE_PROMPT, JUDGE_BROAD_FLOOR_LOGIT, JUDGE_BROAD_FLOOR, JUDGE_TWO_QUESTION, DIRECT_KINDS, CONTEXT_KINDS, PROJECT_LOCAL_KINDS, AMBIENT_EXCLUDED_KINDS, LITERAL_ONLY_KINDS, SUBJECT_POOL_CAP, SOURCE_RECALL_JUDGE, _judge_system, JUDGE_SYSTEM_TWO_QUESTION, JUDGE_SYSTEM, source_sha256, label_identity, judge_exposure, judge_records, same_uncompacted_session, ambient_pool, unshown, assistant_only_reactions, is_unrelated_project_local, _bound_judge_prompt

# Local cross-encoder relevance thresholds and judge-first scheduling allowances.
FALLBACK_LOGIT = -5.0
FALLBACK_RESERVE = 2.0  # seconds of the judge path's deadline kept for the relevance-floor fallback
JUDGE_FIRST_DEADLINE: float | None = None
JUDGE_FIRST_WINDOW = 2.5
HOOK_QUERY_PLANNER = True
MAX_PLANNED_SEARCHES = 6

# Optional read-only post-Pass-1 callback seam (off by default; zero overhead when unset).
_POST_PASS1_HOOK = None
_POST_PASS1_MIN_BUDGET_SECONDS = 1.5
_POST_PASS1_SPEC_RE = re.compile(
    r'^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*:[A-Za-z_][A-Za-z0-9_]*$'
)
_POST_PASS1_FALSEY = frozenset({'', '0', 'false', 'off', 'no', 'none'})
_POST_PASS1_MAX_KEYS = 24
_POST_PASS1_MAX_KEY_CHARS = 64
_POST_PASS1_MAX_ITEMS = 32
_POST_PASS1_MAX_STR_CHARS = 300
_POST_PASS1_MAX_DEPTH = 2
_POST_PASS1_OMIT = object()


def register_post_pass1_hook(hook):
    """Register an optional callback run after Pass 1 (and NODE_HOP). Returns the previous hook."""
    global _POST_PASS1_HOOK
    if not callable(hook):
        raise TypeError('post-pass1 hook must be callable')
    previous = _POST_PASS1_HOOK
    _POST_PASS1_HOOK = hook
    return previous


def clear_post_pass1_hook() -> None:
    """Clear any registered post-Pass-1 callback."""
    global _POST_PASS1_HOOK
    _POST_PASS1_HOOK = None


def get_post_pass1_hook():
    """Return the currently registered post-Pass-1 callback, or None when unset."""
    return _POST_PASS1_HOOK


def _resolve_post_pass1_hook():
    """Resolve the active post-Pass-1 callback from registry, env var, or recall config.

    Returns `(callable_or_none, error_summary_or_none)` and fails open on config/import errors.
    """
    if _POST_PASS1_HOOK is not None:
        return _POST_PASS1_HOOK, None
    raw_env = owner.env('POST_PASS1_HOOK')
    if raw_env is not None:
        spec = raw_env.strip()
    else:
        try:
            cfg = owner.load_config() or {}
        except BaseException as exc:  # noqa: BLE001 - config read failure must fail open
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            return None, {'status': 'error', 'error': format_error(exc)[:_POST_PASS1_MAX_STR_CHARS]}
        recall_cfg = cfg.get('recall') if isinstance(cfg, dict) else None
        raw_cfg = recall_cfg.get('post_pass1_hook') if isinstance(recall_cfg, dict) else None
        if raw_cfg is None or raw_cfg is False:
            return None, None
        if not isinstance(raw_cfg, str):
            return None, {
                'status': 'error',
                'error': f'invalid recall.post_pass1_hook type: {type(raw_cfg).__name__}'[:_POST_PASS1_MAX_STR_CHARS],
            }
        spec = raw_cfg.strip()
    if spec.lower() in _POST_PASS1_FALSEY:
        return None, None
    if not _POST_PASS1_SPEC_RE.fullmatch(spec):
        return None, {
            'status': 'error',
            'error': f'invalid post-pass1 hook spec {spec!r}: expected module.path:attr'[:_POST_PASS1_MAX_STR_CHARS],
        }
    module_name, attr_name = spec.split(':', 1)
    try:
        mod = importlib.import_module(module_name)
        fn = getattr(mod, attr_name)
    except BaseException as exc:  # noqa: BLE001 - import/lookup failure must never disrupt Pass 1
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        return None, {'status': 'error', 'error': format_error(exc)[:_POST_PASS1_MAX_STR_CHARS]}
    if not callable(fn):
        return None, {
            'status': 'error',
            'error': f'post-pass1 hook {spec!r} is not callable'[:_POST_PASS1_MAX_STR_CHARS],
        }
    return fn, None


def _is_valid_record_id(value) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def _is_valid_optional_score(value) -> bool:
    return value is None or (isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)))


def _extract_candidate_record_ids(item: dict) -> set[str]:
    """Collect every record ID attached to one candidate (record, assertion leaves, duplicates, members)."""
    ids: set[str] = set()
    if not isinstance(item, dict):
        return ids
    rec = item.get('record')
    if isinstance(rec, str) and rec.strip():
        ids.add(rec)
        ids.add(rec.strip())
    assertion = item.get('assertion')
    if isinstance(assertion, dict):
        siblings = assertion.get('siblings')
        if isinstance(siblings, (list, tuple)):
            for leaf in siblings:
                if isinstance(leaf, dict):
                    lrec = leaf.get('record')
                    if isinstance(lrec, str) and lrec.strip():
                        ids.add(lrec)
                        ids.add(lrec.strip())
    for key in ('duplicates', 'members'):
        rows = item.get(key)
        if isinstance(rows, (list, tuple)):
            for row in rows:
                if isinstance(row, dict):
                    rrec = row.get('record')
                    if isinstance(rrec, str) and rrec.strip():
                        ids.add(rrec)
                        ids.add(rrec.strip())
                    row_assertion = row.get('assertion')
                    if isinstance(row_assertion, dict):
                        row_sibs = row_assertion.get('siblings')
                        if isinstance(row_sibs, (list, tuple)):
                            for leaf in row_sibs:
                                if isinstance(leaf, dict):
                                    lrec = leaf.get('record')
                                    if isinstance(lrec, str) and lrec.strip():
                                        ids.add(lrec)
                                        ids.add(lrec.strip())
    return ids


def _collect_excluded_records(shown, candidates, kept, hop, offered=()) -> frozenset[str]:
    """Collect record IDs already shown, offered, kept, or hopped, including leaves and duplicates."""
    ids: set[str] = set()
    for rec in shown or ():
        if isinstance(rec, str) and rec.strip():
            ids.add(rec)
            ids.add(rec.strip())
    for pool in (offered or (), candidates or (), kept or ()):
        for item in pool:
            ids.update(_extract_candidate_record_ids(item))
    if isinstance(hop, dict):
        for key in ('pass2_offered', 'pass2_kept'):
            for rec in hop.get(key) or ():
                if isinstance(rec, str) and rec.strip():
                    ids.add(rec)
                    ids.add(rec.strip())
    return frozenset(ids)


def _validate_nested_record_dict(row, *, allow_assertion: bool = True) -> bool:
    if not isinstance(row, dict):
        return False
    if not _is_valid_record_id(row.get('record')):
        return False
    if 'rerank_score' in row and not _is_valid_optional_score(row['rerank_score']):
        return False
    if 'uuid' in row and row['uuid'] is not None and not isinstance(row['uuid'], str):
        return False
    if 'evidence' in row and row['evidence'] is not None:
        if not isinstance(row['evidence'], (list, tuple)) or not all(isinstance(e, dict) for e in row['evidence']):
            return False
    if allow_assertion and 'assertion' in row and row['assertion'] is not None:
        assertion = row['assertion']
        if not isinstance(assertion, dict):
            return False
        if 'siblings' in assertion and assertion['siblings'] is not None:
            sibs = assertion['siblings']
            if not isinstance(sibs, (list, tuple)):
                return False
            for sib in sibs:
                if not _validate_nested_record_dict(sib, allow_assertion=False):
                    return False
        if 'members' in assertion and assertion['members'] is not None:
            amembers = assertion['members']
            if not isinstance(amembers, (list, tuple)):
                return False
            for mem in amembers:
                if not _validate_nested_record_dict(mem, allow_assertion=False):
                    return False
    return True


def _validate_post_pass1_candidate(entry) -> dict | None:
    """Validate structural invariants of one callback candidate before downstream dry-run."""
    if not isinstance(entry, dict):
        return None
    if any(k in entry for k in ('passage', 'artifact', 'source_window')):
        return None
    if not _validate_nested_record_dict(entry, allow_assertion=True):
        return None
    kind = entry.get('kind')
    statement = entry.get('statement')
    if not isinstance(kind, str) or not kind.strip() or not isinstance(statement, str):
        return None
    if 'duplicates' in entry:
        dups = entry['duplicates']
        if not isinstance(dups, (list, tuple)):
            return None
        for dup in dups:
            if not _validate_nested_record_dict(dup, allow_assertion=True):
                return None
    if 'members' in entry:
        mems = entry['members']
        if not isinstance(mems, (list, tuple)):
            return None
        for mem in mems:
            if not _validate_nested_record_dict(mem, allow_assertion=True):
                return None
            if 'duplicates' in mem:
                mdups = mem['duplicates']
                if not isinstance(mdups, (list, tuple)):
                    return None
                for mdup in mdups:
                    if not _validate_nested_record_dict(mdup, allow_assertion=True):
                        return None
    if 'extraction' in entry and entry['extraction'] is not None and not isinstance(entry['extraction'], dict):
        return None
    if 'subject_discovery' in entry and entry['subject_discovery'] is not None and not isinstance(entry['subject_discovery'], dict):
        return None
    if 'subject_discoveries' in entry and entry['subject_discoveries'] is not None:
        if not isinstance(entry['subject_discoveries'], (list, tuple)):
            return None
    if 'preceding_question' in entry and entry['preceding_question'] is not None and not isinstance(entry['preceding_question'], dict):
        return None
    for list_key in ('relations', 'changes', 'adoption'):
        if list_key in entry and entry[list_key] is not None:
            if not isinstance(entry[list_key], (list, tuple)) or not all(isinstance(x, dict) for x in entry[list_key]):
                return None
    return dict(entry)


def _merge_post_pass1_records(
    hook_reply: dict,
    *,
    candidates: list[dict],
    verdict: dict,
    excluded_records: frozenset[str],
    named: str,
    repeats: list[dict],
    subject: dict,
    before: str | None,
) -> list[str]:
    """Sandbox-validate, scope-filter, cap, and merge hook kept_records without harming Pass 1."""
    raw_kept = hook_reply.get('kept_records')
    if not isinstance(raw_kept, (list, tuple)) or not raw_kept:
        return []
    max_added = max(0, int(RECORDS))
    if max_added <= 0:
        return []

    excluded_or_seen: set[str] = set(excluded_records)
    offered_now = {
        c['record'] for c in candidates
        if isinstance(c, dict) and isinstance(c.get('record'), str) and c['record']
    }
    chosen_now = {
        c['record'] for c in verdict.get('kept') or ()
        if isinstance(c, dict) and isinstance(c.get('record'), str) and c['record']
    }
    excluded_or_seen.update(offered_now)
    excluded_or_seen.update(chosen_now)

    hook_tiers = hook_reply.get('tier') if isinstance(hook_reply.get('tier'), dict) else {}
    added: list[str] = []

    for entry in raw_kept:
        if len(added) >= max_added:
            break
        try:
            cand = _validate_post_pass1_candidate(entry)
            if cand is None:
                continue
            rec = cand['record']
            cand_ids = _extract_candidate_record_ids(cand)
            if not cand_ids or rec in offered_now or rec in chosen_now or (cand_ids & excluded_or_seen):
                continue

            raw_tier = cand.get('tier')
            if raw_tier not in ('direct', 'similar'):
                raw_tier = hook_tiers.get(rec)
            eff_tier = raw_tier if raw_tier in ('direct', 'similar') else 'similar'
            cand.pop('tier', None)

            # Dry-run every downstream render, grouping, dedup, receipt, and continuation reader on a copy.
            probe = dict(cand, tier=eff_tier)
            leaves = assertion_leaves(probe)
            if not leaves or not all(isinstance(leaf, dict) and _is_valid_record_id(leaf.get('record')) for leaf in leaves):
                continue
            _render._fact_identity(probe)
            _render.same_fact(probe, probe)
            key = group_key(probe)
            if key is not None:
                member_line(probe, key)
            rendered_text = render_record(probe)
            _render.cited_episodes(probe)
            _render.deduplicate_facts([probe])
            rendered_probe = dict(probe, rendered=rendered_text)
            shared_evidence_refs([rendered_probe])
            kept_log([rendered_probe])
            selected_subject_continuations([probe], subject, before)

            if named:
                entry_omissions: list[dict] = []
                scoped_kept = named_scope.filter_claims(named, [cand], entry_omissions)
                if not scoped_kept:
                    repeats.extend(entry_omissions)
                    continue
                cand = scoped_kept[0]
        except Exception:  # noqa: BLE001 - isolate bad hook entries so valid siblings and Pass 1 survive
            continue

        verdict_tiers = verdict.get('tier')
        if not isinstance(verdict_tiers, dict):
            verdict_tiers = {}
            verdict['tier'] = verdict_tiers

        candidates.append(cand)
        offered_now.add(rec)
        verdict['kept'].append(cand)
        chosen_now.add(rec)
        excluded_or_seen.update(cand_ids)
        added.append(rec)
        if rec not in verdict_tiers:
            verdict_tiers[rec] = eff_tier
    return added


def _sanitize_post_pass1_value(value, *, depth: int, seen: set[int]):
    """Sanitize a callback telemetry value into bounded JSON-safe primitives."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else _POST_PASS1_OMIT
    if isinstance(value, str):
        return value[:_POST_PASS1_MAX_STR_CHARS]
    if depth >= _POST_PASS1_MAX_DEPTH:
        return _POST_PASS1_OMIT
    obj_id = id(value)
    if obj_id in seen:
        return _POST_PASS1_OMIT
    if isinstance(value, (list, tuple)):
        seen.add(obj_id)
        try:
            items = []
            for item in value:
                if len(items) >= _POST_PASS1_MAX_ITEMS:
                    break
                clean = _sanitize_post_pass1_value(item, depth=depth + 1, seen=seen)
                if clean is not _POST_PASS1_OMIT:
                    items.append(clean)
            return items
        finally:
            seen.discard(obj_id)
    if isinstance(value, dict):
        seen.add(obj_id)
        try:
            out = {}
            for k, v in value.items():
                if len(out) >= _POST_PASS1_MAX_KEYS:
                    break
                if not isinstance(k, str) or not k:
                    continue
                clean = _sanitize_post_pass1_value(v, depth=depth + 1, seen=seen)
                if clean is not _POST_PASS1_OMIT:
                    out[k[:_POST_PASS1_MAX_KEY_CHARS]] = clean
            return out
        finally:
            seen.discard(obj_id)
    return _POST_PASS1_OMIT


def _sanitize_post_pass1_summary(hook_reply: dict, added_records: list[str]) -> dict:
    """Build a bounded, JSON-safe receipt summary from a post-Pass-1 callback dict."""
    raw_status = hook_reply.get('status')
    status = (
        raw_status.strip()[:_POST_PASS1_MAX_KEY_CHARS]
        if isinstance(raw_status, str) and raw_status.strip()
        else 'ok'
    )
    summary: dict = {'status': status}
    seen: set[int] = {id(hook_reply)}
    # Reserve one slot for authoritative added_records so total keys stay <= _POST_PASS1_MAX_KEYS.
    max_extra_keys = _POST_PASS1_MAX_KEYS - 1
    for raw_key, raw_val in hook_reply.items():
        if len(summary) >= max_extra_keys:
            break
        if not isinstance(raw_key, str) or not raw_key:
            continue
        key = raw_key[:_POST_PASS1_MAX_KEY_CHARS]
        if key in ('kept_records', 'status', 'added_records') or key in summary:
            continue
        clean = _sanitize_post_pass1_value(raw_val, depth=0, seen=seen)
        if clean is not _POST_PASS1_OMIT:
            summary[key] = clean
    summary['added_records'] = [
        r[:_POST_PASS1_MAX_STR_CHARS]
        for r in (added_records or ())
        if isinstance(r, str) and r
    ][:_POST_PASS1_MAX_ITEMS]
    return summary


def __getattr__(name):
    # Keep private state live on legacy reads without copying its initial value.
    if name in ('_standing', '_standing_key'):
        return getattr(_queries, name)
    if name == '_SOURCE_SHA256':
        return _selector._SOURCE_SHA256
    if name == 'NODE_HOP_SIMILAR_MIN_P_KEEP':
        return _retrieve.NODE_HOP_SIMILAR_MIN_P_KEEP
    raise AttributeError(name)


def select(results: list[list[dict]], recent: list[dict] = ()) -> tuple[list[dict], list[dict]]:
    """Pack the floor selection using the reader's existing relevance floor."""
    return _render.select(results, recent, floor=FLOOR)


def assemble(url: str, prompt: str, previous: str | None = None, deadline: float = wary.recall.DEFAULT_RETRIEVAL_SECONDS, recent: int = 0,
             episodes: int = 0, judge: bool = False, conversation: str = '', before: str | None = None,
             shown: frozenset = frozenset(), fallback: bool = False, passages: int = 0, artifacts: int = 0,
             project: str | None = None, session_id: str | None = None, compacted_since: str = '',
             visible_since: str = '', cwd: str | None = None) -> dict:
    """project: the session's project, used only with PROJECT_SCOPE on and the judge. recent is reserved.
    With judge disabled, episodes adds keyword-matching source messages. Both default off.
    passages: also search the N best saved-article passages; those over PASSAGE_FLOOR go to the judge, which alone
    supplies them (none on the floor path or the fallback). artifacts: the same for the N best chat-artifact passages.
    judge: the configured selector reads the candidates; conversation is the
    text before the prompt it reads. before: evaluation only, memory as it stood then. shown: record ids the session
    already holds (see the module note). fallback: on a judge failure, the relevance-floor selection over the searches
    in hand (off by default: the judge's own failure, nothing supplied)."""
    if type(judge) is not bool:
        return unsupported_setting('judge must be the JSON boolean true or false.')
    if recent:
        return unsupported_setting('recent must be 0. The reader does not expose a latest-record feed.')
    if judge and episodes:
        return unsupported_setting('episodes must be 0 with judge enabled. Use judge=false for keyword episode search.')
    if judge:
        return assemble_judged(url, prompt, previous, deadline, recent, conversation, before, shown, fallback,
                               passages, artifacts, project, session_id=session_id, compacted_since=compacted_since,
                               visible_since=visible_since, cwd=cwd)
    start = time.perf_counter()
    recall_requested = bool(RECALL_QUESTION.search(own_words(prompt)[:JUDGE_CONTEXT]))
    if not recall_requested and is_quiet_confirmation(prompt):
        result = dict(url=url, query_basis='prompt', queries=[], previous_used=False,
                      selection='floor', quiet_pregate=True, floor_logit=FLOOR_LOGIT,
                      limits=dict(searches=SEARCHES, records=RECORDS, characters=CHARACTERS),
                      recent_limit=recent, episode_limit=episodes, passage_limit=passages,
                      passage_floor_logit=PASSAGE_FLOOR_LOGIT,
                      **(dict(artifact_limit=artifacts, artifact_floor_logit=ARTIFACT_FLOOR_LOGIT) if artifacts else {}))
        if selection_representation.mode() == 'qualified':
            result['selection_representation'] = 'qualified-1'
        return dict(result, status='no-match', context='', searches=[], recent=[], episodes=[],
                    kept=[], omitted=[], branch_coverage=[], seconds=time.perf_counter() - start)
    contextual = _queries.continuation_query(prompt, conversation, previous)
    texts = [contextual] if contextual else queries(prompt, previous)
    result = dict(url=url, query_basis='conversation' if contextual else 'prompt', queries=texts,
                  previous_used=len(texts) > 1 and pairs_previous(prompt), floor_logit=FLOOR_LOGIT,
                  limits=dict(searches=max(SEARCHES, len(texts)), records=RECORDS, characters=CHARACTERS),
                  recent_limit=recent, episode_limit=episodes, passage_limit=passages,
                  passage_floor_logit=PASSAGE_FLOOR_LOGIT,
                  **(dict(artifact_limit=artifacts, artifact_floor_logit=ARTIFACT_FLOOR_LOGIT) if artifacts else {}))
    if selection_representation.mode()=='qualified':
        result['selection_representation']='qualified-1'
    if not texts:
        return dict(result, status='no-match', context='', searches=[], kept=[], omitted=[],
                    seconds=time.perf_counter() - start)
    found = dict(searches=[], recent=[], episodes=[], passages=[],
                 branch_coverage=retrieval_branches(texts, episodes, passages, artifacts))
    try:
        # A stopped service refuses at once; without this the MCP client waits out the whole deadline.
        address = urlsplit(url)
        socket.create_connection((address.hostname, address.port), timeout=0.5).close()
        found = asyncio.run(asyncio.wait_for(retrieve(url, texts, gate=True, recent=recent, episodes=episodes,
                                                      before=before, passages=passages, artifacts=artifacts,
                                                      exclude_kinds=sorted(AMBIENT_EXCLUDED_KINDS), progress=found), deadline))
    except BaseException as exc:  # noqa: BLE001 - every failure must leave the user's turn running
        if isinstance(exc, KeyboardInterrupt):
            raise
        result.update(retrieval_error=format_error(exc),
                      retrieval_stage=found.get('retrieval_stage'), retrieval_seconds=time.perf_counter() - start,
                      branch_coverage=found.get('branch_coverage', []))
        if not found['searches']:
            return dict(result, status='unavailable', error=result['retrieval_error'], context=UNAVAILABLE,
                        searches=[], kept=[], omitted=[], seconds=time.perf_counter() - start)
        result['selection'] = 'retrieval-error-partial'
    result['branch_coverage'] = found.get('branch_coverage', [])
    if found.get('configuration_error'):
        return dict(result, **unsupported_setting(found['configuration_error']))
    repeats = unshown(found, shown)
    named = named_scope.requested(own_words(prompt))
    if named:
        result['named_scope'] = named
        named_scope.filter_search(named, found, repeats)
    searches = found['searches']
    floors = sorted({c.get('rerank_floor', FLOOR) for s in searches for c in s['claims']})
    if floors and floors != [FLOOR]:
        result.pop('floor_logit')
        result['rerank_floors'] = floors
    # The previous prompt only widens a turn that already matches on its own: on a topic switch it would
    # otherwise carry the old topic's records into an unrelated turn (found 2026-10-20 on real prompts).
    alone = bool(searches) and matches(searches[0]['claims'])
    result['previous_gated'] = len(texts) > 1 and not alone
    if not alone:
        # Keyword search always returns something; searched memory keeps "no hits, no injection" (2026-10-21:
        # unrelated prompts were otherwise getting raw messages). Recent records are the per-turn log, kept.
        found['episodes'] = []
    kept, omitted = select([s['claims'] for s in (searches if alone else searches[:1])], found['recent'])
    omitted = repeats + omitted
    supplied = []  # passages are supplied only by the judge (PASSAGE_FLOOR_LOGIT); here they are searched and logged
    context = package(kept, omitted, found['episodes'], supplied)  # under CHARACTERS: the client diverts longer context
    return dict(result, status='memory' if kept or found['episodes'] or supplied else 'no-match', context=context,
                searches=searches, recent=[c['record'] for c in found['recent']],
                episodes=[e['uuid'] for e in found['episodes']], **passage_log(found, supplied),
                **artifact_log(found, []),
                kept=kept_log(kept), omitted=omitted,
                seconds=time.perf_counter() - start)


def scoring_passage(c: dict) -> str:
    """records.rerank_passage, from a served record instead of the stored edge: the text the service scores."""
    if selection_representation.mode()=='qualified':
        return selection_representation.text(c)
    role = c.get('actor_role')
    adoptions = c.get('adoption') or []
    decider = owner.display_name_for_role(c.get('decided_by') or role)
    if c.get('kind') == 'DECISION':
        head = f'DECISION by {decider}' + ('' if owner.is_owner_role(role) else f', proposed by {role}')
    else:
        head = f"{c.get('kind')} by {role}"
    head += f", {c.get('stance')}"
    for entry in adoptions:
        adopter = owner.display_name_for_role(entry.get('by'))
        head += f", {entry['stance']} by {adopter}" + ('' if entry.get('reviewed') else ' (unreviewed)') + (
            ' (later clarification)' if entry.get('origin') == 'later_clarification' else '')
    from wary.recall import supersession
    return f"{head}: {c.get('statement')}" + supersession.rerank_suffix(c.get('relations'))


def scorer(into: dict) -> None:
    """Load the service's MiniLM in this process, into into['model'] (or the failure into into['error']). Loaded only
    on a fallback: preloaded on a thread beside the judge, it slowed the turn's own searches past the deadline."""
    try:
        import sys
        packages = owner.env('LOCAL_PYTHON_EXTRA')
        if packages and os.path.isdir(packages) and packages not in sys.path:
            sys.path.append(packages)
        profile = into.setdefault('profile', {})
        before = time.perf_counter()
        from wary.extract.local_profile import LocalProfile, MiniLMReranker
        profile['local_profile_import_seconds'] = time.perf_counter()-before
        before = time.perf_counter()
        into['model'] = MiniLMReranker(LocalProfile())
        profile['model_construction_seconds'] = time.perf_counter()-before
    except Exception as exc:  # noqa: BLE001 - reported by the fallback that needed it
        into['error'] = f'{type(exc).__name__}: {exc}'


def missing_score_passages(claims: list[dict]) -> list[str]:
    return list(dict.fromkeys(scoring_passage(c) for c in claims if c.get('rerank_score') is None))


def floor_fallback(found: dict, result: dict, model=None) -> dict:
    """Reuse the scores from each query's reader response and score only additional unranked candidates."""
    calls = []
    reused = 0
    for s in found['searches']:
        inputs = missing_score_passages(s['claims'])
        ranked = asyncio.run(model.rank(s['query'], inputs)) if inputs and model is not None else []
        scores = dict(ranked)
        if ranked:
            calls.append(dict(model='local MiniLM cross-encoder', query=s['query'], passages=inputs, response=ranked))
        rows = []
        for c in s['claims']:
            score = c.get('rerank_score')
            if score is None:
                score = scores.get(scoring_passage(c))
            else:
                reused += 1
            if score is not None:
                rows.append(dict(c, rerank_score=score))
        s['claims'] = sorted(rows, key=lambda c: c['rerank_score'], reverse=True)
    searches = found['searches']
    alone = bool(searches) and matches(searches[0]['claims'])
    kept, omitted = select([s['claims'] for s in (searches if alone else searches[:1])], found['recent'])
    strict = 1 / (1 + math.exp(-FALLBACK_LOGIT))
    omitted += [dict(record=c['record'], score=c['rerank_score'], reason='fallback cut-off')
                for c in kept if c['rerank_score'] < strict]
    kept = [c for c in kept if c['rerank_score'] >= strict]
    return dict(result, floor_logit=FALLBACK_LOGIT, floor_calls=calls, reader_scores_reused=reused, previous_gated=len(searches) > 1 and not alone,
                status='memory' if kept else 'no-match', context=package(kept, omitted),
                kept=kept_log(kept), omitted=omitted)


def assemble_judged(url: str, prompt: str, previous: str | None, deadline: float, recent: int, conversation: str,
                    before: str | None, shown: frozenset = frozenset(), fallback: bool = False, passages: int = 0,
                    artifacts: int = 0, project: str | None = None, session_id: str | None = None,
                    compacted_since: str = '', visible_since: str = '', cwd: str | None = None) -> dict:
    """Optional process mode bounds local fallback work."""
    mode = owner.env('DELIVERY_BUDGET', 'legacy')
    if mode not in ('legacy', 'process'):
        return unsupported_setting('WARY_DELIVERY_BUDGET must be legacy or process.')
    arguments = dict(url=url, prompt=prompt, previous=previous, deadline=deadline, recent=recent,
                     conversation=conversation, before=before, shown=shown, fallback=fallback,
                     passages=passages, artifacts=artifacts, project=project, session_id=session_id,
                     compacted_since=compacted_since, visible_since=visible_since, cwd=cwd)
    if mode != 'process' or not fallback or not prompt.strip() or is_quiet_confirmation(prompt) or not runtime_profile.local():
        return _assemble_judged(**arguments)
    started = time.perf_counter()
    try:
        from fallback_process import FallbackProcess
    except ImportError:
        try:
            FallbackProcess = owner.load_optional_extension('fallback_process').FallbackProcess
        except (ImportError, AttributeError):
            return unsupported_setting(
                'Process fallback requires fallback_process (optional worker not installed). Use WARY_DELIVERY_BUDGET=legacy.'
            )
    worker = FallbackProcess()
    result = None
    try:
        result = _assemble_judged(**arguments, fallback_worker=worker, started=started)
        return result
    finally:
        trace = worker.close()
        if result is not None:
            result.update(delivery_budget='fallback-process-1', fallback_worker=trace,
                          seconds=time.perf_counter()-started)


def _assemble_judged(url: str, prompt: str, previous: str | None, deadline: float, recent: int, conversation: str,
                    before: str | None, shown: frozenset = frozenset(), fallback: bool = False, passages: int = 0,
                    artifacts: int = 0, fallback_worker=None, started=None, project: str | None = None,
                    session_id: str | None = None, compacted_since: str = '', visible_since: str = '',
                    cwd: str | None = None) -> dict:
    """Give the judge a bounded pool. The API route uses one broad embedding and one batched verdict."""
    start = time.perf_counter() if started is None else started
    selector_model, _local_selector, _ = _selector.resolve_selector_route()
    qualified = owner.role_routes('selector')
    local_route = next((r for r in qualified if owner.provider_is_local(r['provider'])), None) if qualified else None
    has_local_selector = bool(local_route) if qualified else bool(_local_selector)
    local_selector_model = (
        local_route['model'] if local_route
        else (selector_model if _local_selector else owner.role_model('selector', 'SELECTOR_MODEL', provider='local'))
    )
    if qualified:
        # Alternative inference routes must also be explicitly qualified; do not implicitly downgrade to a floor.
        fallback = False
    # A role assignment changes the judge, not the reader's embedding and ranking budget.
    api_selector = not runtime_profile.local() if qualified else not _local_selector
    if api_selector:
        fallback = False
        if passages or artifacts:
            return unsupported_setting('API judge requires passages and artifacts to be 0 to bound inference calls.')
    # Measured worst isolated inference was 2.50 s. This is a scheduling allowance,
    # not the bound: the parent kills unfinished process work at the real deadline.
    reserve = 3.0 if fallback_worker is not None else FALLBACK_RESERVE
    judge_first = JUDGE_FIRST_DEADLINE is not None and fallback and fallback_worker is None
    if judge_first:  # one deadline for retrieval and the judge; the fallback, if needed, runs after it
        deadline, reserve = JUDGE_FIRST_DEADLINE, 0.0
    current_words = own_words(prompt)
    recall_turn = current_words[:JUDGE_CONTEXT]
    recall_requested = bool(RECALL_QUESTION.search(recall_turn))
    if not recall_requested and is_quiet_confirmation(prompt):
        result = dict(url=url, queries=[], previous_used=False, selection='judge',
                      query_basis='prompt', quiet_pregate=True,
                      limits=dict(searches=SEARCHES, candidates=JUDGE_CANDIDATES, records=RECORDS,
                                  characters=CHARACTERS),
                      recent_limit=recent, episode_limit=0, passage_limit=passages,
                      passage_floor_logit=PASSAGE_FLOOR_LOGIT,
                      **(dict(artifact_limit=artifacts, artifact_floor_logit=ARTIFACT_FLOOR_LOGIT) if artifacts else {}))
        if selection_representation.mode() == 'qualified':
            result['selection_representation'] = 'qualified-1'
        if selection_representation.order_mode() == 'verdict':
            result['selection_order'] = 'verdict'
        if judge_first:
            result.update(judge_first_deadline=deadline, judge_first_window=JUDGE_FIRST_WINDOW)
        return dict(result, status='no-match', context='', searches=[], recent=[], episodes=[],
                    kept=[], omitted=[], branch_coverage=[], seconds=time.perf_counter() - start)
    texts = queries(prompt, previous, conversation, recall_requested=recall_requested)
    from_task = texts != queries(prompt, previous, recall_requested=recall_requested)  # built from conversation (TASK_CONTEXT)
    # Preserve the literal primary turn query for artifact/passage search before query planning splits/reorders texts.
    attachment_query = texts[0] if texts else None
    query_planner_receipt = None
    if texts and not api_selector and not recall_requested and HOOK_QUERY_PLANNER:
        planner_budget = max(2.0, min(12.0, deadline * 0.2))
        query_planner_receipt = plan_queries(
            prompt,
            conversation,
            timeout=planner_budget,
            max_queries=_query_planner.MAX_PLANNED_QUERIES,
            local_selector=has_local_selector,
            model=local_selector_model if has_local_selector else None,
        )
        planned_list = [q for q in (query_planner_receipt.get('queries') or []) if isinstance(q, str) and q.strip()]
        if planned_list:
            merged_texts: list[str] = []
            seen_q: set[str] = set()
            for q in planned_list:
                key = q.casefold()
                if key not in seen_q:
                    seen_q.add(key)
                    merged_texts.append(q)
            # Keep a short literal prompt query alongside planned queries; drop bloated multi-topic soup blobs.
            for q in texts:
                if len(merged_texts) >= MAX_PLANNED_SEARCHES:
                    break
                key = q.casefold()
                if key not in seen_q and len(q) <= 140:
                    seen_q.add(key)
                    merged_texts.append(q)
            texts = merged_texts[:MAX_PLANNED_SEARCHES]
    # A quote-and-reply message (annotation sections) is widened too; widen() searches the user's own words, not quotes.
    wide = not api_selector and WIDE_SEARCH and bool(conversation) and bool(texts)
    if wide:
        texts = widen(prompt, texts, conversation)
    pool = WIDE_CANDIDATES if wide else JUDGE_CANDIDATES
    scoped = project_queries(prompt, texts) if PROJECT_SCOPE and project else None
    projects = None
    if scoped:
        texts, projects = scoped[0], [project if inside else None for inside in scoped[1]]
    if api_selector:
        texts = texts[:1]
        projects = projects[:1] if projects else None
    result = dict(url=url, queries=texts, previous_used=not from_task and len(texts) > 1 and pairs_previous(prompt), selection='judge',
                  query_basis='conversation' if from_task else 'prompt',
                  **(dict(query_planner=query_planner_receipt) if query_planner_receipt is not None else {}),
                  **(dict(project=project, query_projects=projects) if projects else {}),
                  limits=dict(searches=len(texts) if (wide or query_planner_receipt and query_planner_receipt.get('queries')) else max(SEARCHES, len(texts)), candidates=pool, records=RECORDS,
                              characters=CHARACTERS),
                  **(dict(wide_search=True) if wide else {}),
                  recent_limit=recent, episode_limit=0, passage_limit=passages,
                  passage_floor_logit=PASSAGE_FLOOR_LOGIT,
                  **(dict(artifact_limit=artifacts, artifact_floor_logit=ARTIFACT_FLOOR_LOGIT) if artifacts else {}))
    if selection_representation.mode()=='qualified':
        result['selection_representation']='qualified-1'
    if selection_representation.order_mode()=='verdict':
        result['selection_order']='verdict'
    if judge_first:
        result.update(judge_first_deadline=deadline, judge_first_window=JUDGE_FIRST_WINDOW)
    if not texts:
        return dict(result, status='no-match', context='', searches=[], kept=[], omitted=[],
                    seconds=time.perf_counter() - start)
    found = dict(searches=[], recent=[], episodes=[], passages=[],
                 branch_coverage=retrieval_branches(texts, 0, passages, artifacts, attachment_query=attachment_query))
    retrieval_failure = None
    subject = dict(status='not run')
    subject_found = []
    subject_routes = ('literal', 'ranked') if RANKED_SUBJECT_SEARCH and not api_selector else ('literal',)
    subject_progress = {route: {} for route in subject_routes}
    cleaned_mentions = mention_text(prompt, strip_commands=not recall_requested)
    mention_texts = [cleaned_mentions] if cleaned_mentions.strip() else []
    result['mention_input_basis'] = ['turn'] if mention_texts else []
    result['mention_turn_truncated'] = len(cleaned_mentions) < len(current_words.strip())
    active_context_tokens = frozenset(
        workspace_tokens(cwd)
        | (_content_tokens(project) if project else set())
        | _content_tokens(search_text(current_words, strip_uris=not recall_requested))
        | _content_tokens(search_text(conversation[-JUDGE_CONTEXT:]))
    )
    batch_observed = None
    try:
        if has_local_selector:
            from wary.extract import gpu
            from wary.extract.shared_gateway import shared_route
            active_prov = local_route['provider'] if local_route else owner.active_provider()
            local_prov = active_prov if active_prov and owner.provider_is_local(active_prov) else None
            obs_model = local_selector_model or owner.role_model('selector', 'SELECTOR_MODEL', provider=local_prov or 'local')
            hook_url = owner.local_llm_api_base(obs_model, provider=local_prov)
            adm = owner.endpoint_admission(hook_url, model=obs_model)
            if not (shared_route(hook_url) or adm['mode'] in ('none', 'gateway')):
                eff_pool = adm['pool'] if adm['pool'] != 'default' else None
                eff_lane = adm['lane'] or 'hook'
                held = gpu.blocking_holder(eff_lane, pool=eff_pool, allow_lanes=adm['mode'] == 'lanes')
                if held and not held.startswith(HOOK_JUDGE):
                    batch_observed = (held, time.monotonic())
        address = urlsplit(url)
        socket.create_connection((address.hostname, address.port), timeout=0.5).close()
        # A slow later search must leave time to score the results already returned.
        elapsed_setup = time.perf_counter() - start
        retrieval_budget = max(0.0, deadline - elapsed_setup - (reserve if fallback else 0))
        if judge_first:  # setup already spent comes off, so retrieval stops JUDGE_FIRST_WINDOW before the deadline
            retrieval_budget = max(0.0, deadline - JUDGE_FIRST_WINDOW - elapsed_setup)
        subject_cap = SUBJECT_RECALL_SECONDS if recall_requested else SUBJECT_SECONDS
        subject_budget = min(subject_cap,
                             deadline - (time.perf_counter() - start) - (reserve if fallback else 0) - JUDGE_FIRST_WINDOW)
        async def both():
            broad_call = asyncio.wait_for(retrieve(url, texts, recent=recent, limit=JUDGE_CANDIDATES, before=before,
                                                   rerank=not api_selector, passages=passages, artifacts=artifacts,
                                                   progress=found, projects=projects, concurrent=wide,
                                                   exclude_kinds=sorted(AMBIENT_EXCLUDED_KINDS), retry_claims=not api_selector,
                                                   attachment_query=attachment_query),
                                          retrieval_budget)
            if SUBJECT_SEARCH and subject_budget > 0.1:
                async def routes():
                    return await asyncio.gather(*(subject_candidates(url, texts, before,
                        progress=subject_progress[route], mention_texts=mention_texts, route=route,
                        context_tokens=active_context_tokens,
                        **(dict(source_recall=True) if route == 'literal' and recall_requested else {}))
                        for route in subject_routes), return_exceptions=True)
                return await asyncio.gather(broad_call, asyncio.wait_for(routes(), subject_budget), return_exceptions=True)
            return [await broad_call, None]
        broad_result, subject_result = asyncio.run(both())
        if isinstance(broad_result, BaseException):
            raise broad_result
        found = broad_result
        if found.get('configuration_error'):
            return dict(result, **unsupported_setting(found['configuration_error']))
    except BaseException as exc:  # noqa: BLE001 - every failure must leave the user's turn running
        if isinstance(exc, KeyboardInterrupt):
            raise
        retrieval_failure = exc
        result.update(retrieval_error=format_error(exc),
                      retrieval_stage=found.get('retrieval_stage'), retrieval_seconds=time.perf_counter() - start,
                      branch_coverage=found.get('branch_coverage', []))
    else:
        result.update(retrieval_stage=found.get('retrieval_stage'), retrieval_seconds=found.get('retrieval_seconds'),
                      branch_coverage=found.get('branch_coverage', []))
    if 'subject_result' in locals() and isinstance(subject_result, (list, BaseException)):
        routes = []
        for i, name in enumerate(subject_routes):
            value = subject_result[i] if isinstance(subject_result, list) else subject_result
            part = value if isinstance(value, dict) else subject_snapshot(subject_progress[name], before)
            subject_found.extend(part.pop('claims'))
            if isinstance(value, BaseException):
                part.update(status='partial' if subject_progress[name] else 'failed',
                            error=format_error(value))
            else:
                part['status'] = ('partial' if part.get('read_errors') or part.get('link_error') or
                                  part.get('link_anomalies') or part.get('mention_error') or
                                  part.get('mention_capacity') else 'complete')
            routes.append(part)
        subject = dict(status='complete' if all(p['status'] == 'complete' for p in routes) else 'partial', routes=routes)
    elif SUBJECT_SEARCH:
        subject = dict(status='no time left')
    result['subject_search'] = subject
    sources = subject_progress['literal'].get('source_windows', [])
    named = named_scope.requested(current_words)
    scope_omissions = []
    if named:
        result['named_scope'] = named
        named_scope.filter_search(named, found, scope_omissions)
        subject_found = named_scope.filter_claims(named, subject_found, scope_omissions)
        sources = [w for w in sources if named_scope.mentioned(named, [e['text'] for e in w['episodes']])]
    if recall_requested:
        recall = subject_progress['literal'].get('source_recall', {})
        result['source_recall'] = dict(recall or {'status': 'not reached'}, offered=[], delivered=[])
        if recall.get('status') == 'reading':
            result['source_recall']['status'] = 'interrupted'
        result['source_recall']['offered'] = [recall_candidate(w)['record'] for w in sources]
    if retrieval_failure is not None and subject_found:
        # The independent subject route has usable evidence even if the broad route failed.
        result['broad_search_partial'] = True
        retrieval_failure = None
    elif retrieval_failure is not None and (not fallback or not found['searches']):
        return dict(result, status='unavailable', error=result['retrieval_error'], context=UNAVAILABLE,
                    searches=found['searches'], kept=[], omitted=[], seconds=time.perf_counter() - start)
    repeats = scope_omissions + unshown(found, shown)  # before the cut, so places go to eligible unseen records
    # Keep the reader's query results available for diagnostics; the candidate pool also scopes fallback input.
    searched = dict(searches=[dict(s) for s in found['searches']], recent=[c['record'] for c in found['recent']], episodes=[])
    offered = [passage_candidate(p) for p in passages_over(found, shown)]
    offered += [artifact_candidate(p) for p in artifacts_over(found)]
    offered += [recall_candidate(w) for w in sources]
    claim_rows = [c for s in found['searches'] for c in s['claims']] + found['recent'] + subject_found
    candidates, withheld, pool_info = ambient_pool(
        found, subject_found, shown, session_id, compacted_since, pool, offered,
        visible_since=visible_since, recall_requested=recall_requested,
        context_tokens=active_context_tokens, before=before)
    # The pool keeps one search-channel row per ID and may withhold overlapping source messages.
    # Reattach their witnesses only when the candidate states exactly the same fact.
    retained = {c['record']: c for c in candidates}
    same_message = {row['record']: row['representative'] for row in withheld if row['reason'] == 'same source message'}
    witnesses = {}
    for row in claim_rows:
        record = row['record']
        representative = same_message.get(record, record)
        target = retained.get(representative)
        if (target is not None and target.get('assertion') == row.get('assertion')
                and target != row and _render.same_fact(target, row)):
            witnesses.setdefault(representative, []).append(row)
    candidates = _render.deduplicate_facts([row for c in candidates
                                           for row in (c, *witnesses.get(c['record'], []))])
    merged = {row['record'] for c in candidates for row in c.get('duplicates', [])} | {
        c['record'] for c in candidates}
    repeats += [row for row in withheld if row['reason'] != 'same source message' or row['record'] not in merged]
    result['subject_search']['candidate_pool'] = pool_info
    hook_fn, hook_resolve_error = (None, None) if api_selector else _resolve_post_pass1_hook()
    if not candidates and retrieval_failure is None and hook_fn is None:
        return dict(result, **searched, **passage_log(found, []), **artifact_log(found, []),
                    **(dict(post_pass1_hook=hook_resolve_error) if hook_resolve_error is not None else {}),
                    status='no-match', context='', kept=[],
                    omitted=repeats, seconds=time.perf_counter() - start)
    if not candidates and retrieval_failure is None:
        verdict = {'kept': [], 'tier': {}, 'call': {'status': 'skipped-no-candidates'}}
        hop = dict(status='disabled') if not NODE_HOP else dict(status='no direct record')
    else:
        # The fallback's time comes out of the judge's: loading and scoring took 1.8 s idle, 3.6-4.3 s with four
        # sessions at once (2026-10-27); the installed outer hook timeout is now 30 s.
        remaining = deadline - (time.perf_counter() - start) - (reserve if fallback else 0)
        try:
            if retrieval_failure is not None:
                raise retrieval_failure
            if remaining < 0.5:
                raise TimeoutError('no time left for the judge')
            token = _BATCH_OBSERVED.set(batch_observed)
            try:
                verdict = judge_records(prompt, conversation, candidates, remaining)
            finally:
                _BATCH_OBSERVED.reset(token)
        except BaseException as exc:  # noqa: BLE001
            if isinstance(exc, KeyboardInterrupt):
                raise
            if getattr(exc, 'wary_judge_attempt', None):
                result['judge_attempt'] = exc.wary_judge_attempt
            phase = 'retrieval' if retrieval_failure is not None else 'judge'
            error = f'{phase} {format_error(exc)}'[:300]
            if (api_selector or qualified) and phase == 'judge':
                from wary.extract.api_transport import BudgetRefusal
                selection = 'judge-budget-quiet' if isinstance(exc, BudgetRefusal) else 'judge-error-quiet'
                return dict(result, **searched, **passage_log(found, []), **artifact_log(found, []), status='unavailable',
                            selection=selection, judge_error=error, context='', kept=[], omitted=repeats,
                            judge_candidates=len(candidates), seconds=time.perf_counter() - start)
            anchored = [w for w in sources if w['cited']][:1]
            if not api_selector and phase == 'judge' and isinstance(exc, gpu.Busy) and not (fallback and anchored):
                return dict(result, **searched, **passage_log(found, []), **artifact_log(found, []), status='unavailable',
                            selection='judge-busy-quiet', judge_error=error, context='', kept=[], omitted=repeats,
                            judge_candidates=len(candidates), seconds=time.perf_counter() - start)
            if fallback and not anchored:
                judged = time.perf_counter() - start
                kind = 'timeout' if isinstance(exc, TimeoutError) else 'error'
                try:
                    floor_found = dict(found, searches=[dict(s, claims=list(s['claims'])) for s in found['searches']])
                    if not floor_found['searches']:
                        floor_found['searches'] = [dict(query=texts[0], claims=[])]
                    known = {c['record'] for s in floor_found['searches'] for c in s['claims']}
                    # A subject-only relationship has no score against the first broad query.
                    floor_found['searches'][0]['claims'].extend(dict(c, rerank_score=None) for c in candidates
                        if c.get('subject_discovery') and c.get('kind') != 'NODE PROPERTY'
                        and c['record'] not in shown and c['record'] not in known)
                    requests = [dict(query=s['query'], passages=missing) for s in floor_found['searches']
                                if (missing := missing_score_passages(s['claims']))]
                    model = None
                    if requests and fallback_worker is None:
                        loaded = {}
                        scorer(loaded)
                        result['fallback_setup_profile'] = loaded.get('profile')
                        model = loaded.get('model')
                        if model is None:
                            result['fallback_scoring_error'] = loaded.get('error', 'scorer unavailable')
                    elif requests:
                        result['fallback_worker'] = fallback_worker.trace
                        try:
                            model, completed = fallback_worker.score(requests, start+deadline)
                        except RuntimeError as scoring_error:
                            result['fallback_scoring_error'] = str(scoring_error)
                            completed = 0
                        # Already-ranked rows survive an incomplete supplemental score request.
                        unfinished = {request['query'] for request in requests[completed:]}
                        for search in floor_found['searches']:
                            if search['query'] in unfinished:
                                search['claims'] = [c for c in search['claims'] if c.get('rerank_score') is not None]
                    if result.get('fallback_scoring_error') and not any(
                            c.get('rerank_score') is not None for s in floor_found['searches'] for c in s['claims']):
                        raise RuntimeError(result['fallback_scoring_error'])
                    floor = floor_fallback(floor_found, result, model)
                    floor['omitted'] = repeats + floor['omitted']
                    return dict(floor, **searched, **passage_log(found, []), **artifact_log(found, []),
                                selection=f'{phase}-{kind}-fallback', **{f'{phase}_error': error},
                                judge_candidates=len(candidates), before_fallback_seconds=judged,
                                **(dict(judge_seconds=judged) if phase == 'judge' else {}),
                                floor_seconds=time.perf_counter() - start - judged, seconds=time.perf_counter() - start)
                except Exception as again:  # noqa: BLE001
                    error += f'; floor fallback {format_error(again)}'[:300]
            if fallback and anchored:
                context = package([], [], anchored)
                result['source_recall']['delivered'] = source_recall_log(anchored, context)
                return dict(result, **searched, **passage_log(found, []), **artifact_log(found, []), status='memory',
                            selection=f'{phase}-{"timeout" if isinstance(exc, TimeoutError) else "error"}-source-fallback',
                            **{f'{phase}_error': error}, context=context, kept=[],
                            omitted=repeats, seconds=time.perf_counter() - start)
            return dict(result, **searched, **passage_log(found, []), **artifact_log(found, []), status='unavailable',
                        error=error,
                        context=UNAVAILABLE, kept=[], omitted=repeats, seconds=time.perf_counter() - start)
        hop = dict(status='disabled') if not NODE_HOP else dict(status='no direct record')
        if NODE_HOP and verdict.get('tier'):
            # Pass-2 re-judged NODE_HOP: runs when Pass 1 produced a direct hit or a high-confidence
            # calibrated similar hit. Every hopped candidate is bounded, mega-hub-guarded, and
            # re-judged via judge_records so unjudged hub dumps can never enter context; failures
            # fail open and preserve Pass 1.
            hop = node_hop(
                url, prompt, conversation, verdict, candidates, shown,
                deadline - (time.perf_counter() - start),
                before=before,
                context_tokens=active_context_tokens,
                session_id=session_id,
                compacted_since=compacted_since,
                visible_since=visible_since,
                recall_requested=recall_requested,
            )
            hop_candidates = hop.pop('candidates', None) or []
            if hop_candidates and named:
                hop_candidates = named_scope.filter_claims(named, hop_candidates, repeats)
            if hop_candidates:
                hop_remaining = deadline - (time.perf_counter() - start)
                if hop_remaining < 1.0:
                    hop['status'] = 'budget exhausted'
                    hop['pass2_offered'] = [c['record'] for c in hop_candidates]
                    hop['pass2_kept'] = []
                else:
                    pass2_start = time.perf_counter()
                    token = _BATCH_OBSERVED.set(batch_observed)
                    try:
                        pass2 = judge_records(prompt, conversation, hop_candidates, hop_remaining)
                    except BaseException as exc:  # noqa: BLE001 - Pass-2 failure must never cost Pass-1 its memory
                        if isinstance(exc, KeyboardInterrupt):
                            raise
                        hop['status'] = 'failed'
                        hop['error'] = f'pass2 judge {format_error(exc)}'[:300]
                        hop['pass2_offered'] = [c['record'] for c in hop_candidates]
                        hop['pass2_kept'] = []
                        hop['pass2_judge_seconds'] = round(time.perf_counter() - pass2_start, 3)
                    else:
                        hop_kept = list(pass2.get('kept') or [])
                        hop_tiers = dict(pass2.get('tier') or {})
                        offered_now = {c['record'] for c in candidates}
                        chosen_now = {c['record'] for c in verdict['kept']}
                        added = []
                        for c in hop_kept:
                            rec = c.get('record')
                            if not rec or rec in chosen_now:
                                continue
                            if rec not in offered_now:
                                candidates.append(c)
                                offered_now.add(rec)
                            verdict['kept'].append(c)
                            chosen_now.add(rec)
                            added.append(rec)
                            judged_tier = hop_tiers.get(rec)
                            verdict['tier'][rec] = judged_tier if judged_tier in ('direct', 'similar') else 'similar'
                        pass2_elapsed = time.perf_counter() - pass2_start
                        hop['pass2_offered'] = [c['record'] for c in hop_candidates]
                        hop['pass2_kept'] = added
                        hop['pass2_judge_seconds'] = round(pass2_elapsed, 3)
                        hop['status'] = 'added' if added else 'judge skipped all'
                        hop['seconds'] = round(float(hop.get('seconds') or 0.0) + pass2_elapsed, 3)
                    finally:
                        _BATCH_OBSERVED.reset(token)
            elif hop.get('status') == 'candidates_ready':
                hop['status'] = 'nothing new on those nodes'
    post_pass1_summary = hook_resolve_error
    if hook_fn is not None and not api_selector:
        hook_remaining = deadline - (time.perf_counter() - start)
        if hook_remaining < _POST_PASS1_MIN_BUDGET_SECONDS:
            post_pass1_summary = {'status': 'budget_exhausted'}
        else:
            try:
                pass1_kept_lines = [judge_line(f'R{i:02d}', c) for i, c in enumerate(verdict['kept'], 1)]
                excluded_records = _collect_excluded_records(shown, candidates, verdict['kept'], hop, offered=offered)
                hook_reply = hook_fn(
                    url=url,
                    prompt=prompt,
                    conversation=conversation,
                    pass1_kept_lines=pass1_kept_lines,
                    excluded_records=excluded_records,
                    remaining_seconds=hook_remaining,
                    before=before,
                    context_tokens=active_context_tokens,
                    session_id=session_id,
                    compacted_since=compacted_since,
                    visible_since=visible_since,
                    cwd=cwd,
                    owner_name=owner.owner_name(),
                )
            except BaseException as exc:  # noqa: BLE001 - hook failure must never disrupt Pass-1 memory
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise
                post_pass1_summary = {'status': 'error', 'error': format_error(exc)[:300]}
            else:
                if hook_reply is None:
                    post_pass1_summary = {'status': 'skipped', 'added_records': []}
                elif not isinstance(hook_reply, dict):
                    post_pass1_summary = {
                        'status': 'error',
                        'error': f'post-pass1 hook returned {type(hook_reply).__name__}, expected dict'[:300],
                    }
                else:
                    try:
                        added_records = _merge_post_pass1_records(
                            hook_reply,
                            candidates=candidates,
                            verdict=verdict,
                            excluded_records=excluded_records,
                            named=named,
                            repeats=repeats,
                            subject=subject,
                            before=before,
                        )
                        post_pass1_summary = _sanitize_post_pass1_summary(hook_reply, added_records)
                    except BaseException as exc:  # noqa: BLE001 - hook reply error must never disrupt Pass-1 memory
                        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                            raise
                        post_pass1_summary = {'status': 'error', 'error': format_error(exc)[:300]}
    chosen = {c['record'] for c in verdict['kept']}
    sources = [w for w in sources if recall_candidate(w)['record'] in chosen]
    supplied = [c['passage'] for c in offered if c['record'] in chosen and 'passage' in c]
    made = [c['artifact'] for c in offered if c['record'] in chosen and 'artifact' in c]
    candidates = [c for c in candidates if not any(k in c for k in ('passage', 'artifact', 'source_window'))]
    kept, omitted = [], repeats + [dict(record=c['record'], score=c.get('rerank_score'), reason='judge')
                                   for c in candidates if c['record'] not in chosen]
    if (from_task and not wide and not scoped and not recall_requested
            and assistant_only_reactions(verdict, found['searches'])):
        omitted.extend(dict(record=c['record'], score=c.get('rerank_score'), reason='reaction only in assistant-expanded search')
                       for c in verdict['kept'])
        chosen.clear()
    used, groups = len(wrap('', 'x' * 40)) + 400, {}
    tier = verdict.get('tier') or {}
    if sources:
        sources = [dict(w, direct=tier.get(recall_candidate(w)['record']) == 'direct') for w in sources]
        sources.sort(key=lambda w: not w['direct'])
    ordered = selection_representation.verdict_order(candidates,verdict['kept'])
    if tier:  # stable: within a tier the existing order stands
        places = dict(direct=0, node=1)
        ordered = sorted(ordered, key=lambda c: places.get(tier.get(c['record']), 2))
    selected = [dict(c, tier=tier[c['record']]) if c['record'] in tier else c
                for c in ordered if c['record'] in chosen]
    for c in _render.deduplicate_facts(selected):
        joined = join_group(kept, groups, c, used)
        if joined is not None:
            used = joined
            continue
        text = render_record(c)
        reason = ('record limit' if len(kept) >= RECORDS else
                  'character limit' if used + len(text) + 2 > CHARACTERS else None)
        if reason:
            omitted.append(dict(record=c['record'], score=c.get('rerank_score'), reason=reason,
                                episodes=_render.cited_episodes(c)))
        else:
            kept.append(dict(c, rendered=text))
            used += len(text) + 2
            hold_group(kept, groups)
    continuations = selected_subject_continuations(kept, subject, before)
    context = package(kept, omitted, sources, supplied, made, continuations)
    if sources:
        result['source_recall']['delivered'] = source_recall_log(sources, context)
        delivered_anchors = {w['anchor'] for w in result['source_recall']['delivered']}
        result['source_recall']['budget_omissions'] = [w['anchor_uuid'] for w in sources
                                                        if w['anchor_uuid'] not in delivered_anchors]
    if verdict['call'].get('degraded'):
        result['selection'] = 'judge-qualified-fallback'
    touched = dict(kept_nodes=kept_nodes(url, kept)) if KEPT_NODES and kept else {}
    if hop:
        touched['node_hop'] = hop
    if post_pass1_summary is not None:
        touched['post_pass1_hook'] = post_pass1_summary
    return dict(result, **searched, **passage_log(found, supplied), **artifact_log(found, made), **touched,
                status='memory' if context else 'no-match',
                context=context,
                kept=kept_log(kept), omitted=omitted,
                 selected_subject_continuations=continuations,
                judge=verdict['call'], candidates=len(candidates), seconds=time.perf_counter() - start)
