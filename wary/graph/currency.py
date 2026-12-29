"""Currency review pipeline: select pairs in code, ask one question, apply deliberately.

    python wary/graph/currency.py select   --group G --run DIR [--embedding-k K] [--group-k K]  (Graphiti venv; reads the graph)
    python -m wary.graph.currency judge    --run DIR --dollars X --calls N         (one judgment call per pair)
    python wary/graph/currency.py review   --run DIR                                (no call; review.md and review.json)
    python wary/graph/currency.py apply    --group G --run DIR                      (Graphiti venv; DIR/reviewed.json only)
    python wary/graph/currency.py undo     --group G --run DIR --pair ID            (Graphiti venv; reverses one applied pair)
    python wary/graph/currency.py baseline --group G --run DIR                      (marks what is current now as covered)

Within one conversation there is only extraction; a grown conversation's new records are compared with its prior
ones; across conversations, records the graph already groups (a shared subject node, or a subject PART_OF the same
project) go to one question. Pair selection is code. The judge evaluates one predicate (`no_longer_followed`) over a
card of two dated statements and source quotes. A judgment is not a graph write: `judge` and `review` produce a file
the owner reviews; `apply` writes only reviewed whole replacements (`replaces`), pauses (`suspends`), and partial
changes (`refines`) through wary.graph.projector:apply_relations, the existing stable-id writer with its group fence. Every
relation carries the reviewer's account of what changed (`changed`), and a refines also carries what still applies
(`remains`): that account, not a probability, is what the consumer reads. Anything disputed or uncertain is a hold: the
earlier record stays standing and the case stays listed.

For `refines`, both records stay current and each carries the other's statement and the account, so the consumer never
reads a partly changed record as wholly current.

Coverage (data/state/record-projection/<group>/currency.json) holds logical ids whose pairs were all judged and whose
reviewed application finished, or that `baseline` marked. Only uncovered records are new.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.extract import model_receipts
from wary.intake import owner

ROOT = owner.ROOT
SUBPROCESS_CWD = ROOT
GRAPHITI = owner.resolve_python('WARY_GRAPHITI_PYTHON')

MODEL = owner.role_model('currency', 'CURRENCY_MODEL', owner.DEFAULT_API_MODEL)
PREDICATE = 'no_longer_followed'
VERDICTS = ('compatible_or_unrelated', 'refines', 'replaces_or_suspends')
VERDICT_PROBABILITY = {
    'compatible_or_unrelated': 0.0,
    'refines': 0.75,
    'replaces_or_suspends': 1.0,
}
VERDICT_PROPOSED = {
    'compatible_or_unrelated': 'none',
    'refines': 'refines',
    'replaces_or_suspends': 'replaces',
}
QUESTION = (
    'Compare two dated memory records from {owner} and classify how the LATER record affects the EARLIER record.\n\n'
    'Return strict JSON matching the schema with one `verdict` and one short `reason`:\n'
    '- `compatible_or_unrelated`: An agent can still follow BOTH records in full — the later record is about a '
    'different item/town/sub-topic, restates a subset without lifting the earlier rule, or the earlier record was '
    'merely a spent one-off lookup/task request ("compare prices", "look around") rather than a standing rule or '
    'open choice.\n'
    '- `refines`: The later record narrows, updates, adds an exception to, or removes ONE item from the earlier '
    "record's scope/shortlist while the rest of the earlier record still holds.\n"
    '- `replaces_or_suspends`: The later record reverses, withdraws, pauses, or completely supersedes the earlier '
    'record so it should no longer be followed.\n\n'
    'Be conservative: only choose `refines` or `replaces_or_suspends` when the LATER record genuinely modifies or '
    'conflicts with what the EARLIER record actually states. Narrowing one specific purchase without lifting a '
    'general exclusion is `compatible_or_unrelated` if both rules still hold together.'
)
# The judge is named by its text: model, predicate and question. A saved answer is keyed by the whole request body
# (card and question included), so an edit to either asks again without a hand-bumped number.
JUDGE = hashlib.sha256('\x1f'.join((MODEL, PREDICATE, QUESTION)).encode('utf-8')).hexdigest()[:12]


def set_model(model: str) -> None:
    global MODEL, JUDGE
    MODEL = model.strip()
    JUDGE = hashlib.sha256('\x1f'.join((MODEL, PREDICATE, QUESTION)).encode('utf-8')).hexdigest()[:12]
CHARS_PER_TOKEN = 3.0
STRUCTURED_OUTPUT_TOKENS = 512
LOCAL_STRUCTURED_OUTPUT_TOKENS = 2048
VALID_REASONING_EFFORTS = ('none', 'low', 'medium', 'high')
MAX_TOKENS: int | None = None
REASONING_EFFORT: str | None = None
# Kinds an agent follows; the question means nothing for a status report, a question or an unanswered proposal.
FOLLOWED = ('DECISION', 'CORRECTION', 'REQUIREMENT', 'PREFERENCE', 'PRINCIPLE', 'COMMITMENT')
FAILURES_IN_A_ROW = 3
MEGA_PROJECT_SIZE = 50
MEGA_PROJECT_MIN_COSINE = 0.55
MEGA_PROJECT_HIGH_COSINE = 0.72
MEGA_PROJECT_MIN_TOKENS = 2
PROJECT_OMITTED_CAP = 500
CONVERSATION_TITLE_CHARS = 140
BUSY_BACKOFF: tuple[float, ...] = (2.0, 4.0, 8.0)

_MEGA_STOPWORDS = frozenset({
    'the', 'and', 'for', 'that', 'this', 'with', 'from', 'have', 'has', 'had', 'was', 'were', 'are',
    'not', 'but', 'use', 'using', 'used', 'keep', 'make', 'made', 'should', 'must', 'will', 'can',
    'could', 'would', 'into', 'about', 'only', 'all', 'any', 'also', 'more', 'most', 'when', 'where',
    'what', 'which', 'who', 'how', 'why', 'than', 'then', 'them', 'they', 'their', 'there', 'here',
    'been', 'being', 'does', 'did', 'its', 'our', 'your', 'you', 'out', 'over', 'under', 'after',
    'before', 'between', 'through', 'during', 'without', 'within', 'per', 'via', 'each', 'every',
    'some', 'such', 'same', 'other', 'new', 'old', 'now', 'still', 'just', 'very', 'much', 'like',
    'user', 'owner', 'agent', 'assistant', 'standing', 'rule', 'rules', 'decision', 'decisions',
    'preference', 'requirement', 'principle', 'commitment', 'project', 'projects', 'record', 'records',
    'system', 'default', 'always', 'never', 'prefer', 'prefers', 'decided', 'wants', 'want', 'needs',
    'need', 'instead', 'rather', 'number',
})


def set_max_tokens(value: int | None) -> None:
    global MAX_TOKENS
    if value is None:
        MAX_TOKENS = None
        return
    parsed = int(value)
    if parsed < 1:
        raise ValueError(f'--max-tokens must be a positive integer, got {value!r}')
    MAX_TOKENS = parsed


def set_reasoning_effort(value: str | None) -> None:
    global REASONING_EFFORT
    if value is None or not str(value).strip():
        REASONING_EFFORT = None
        return
    norm = str(value).strip().lower()
    if norm not in VALID_REASONING_EFFORTS:
        raise ValueError(f'--reasoning-effort must be one of {", ".join(VALID_REASONING_EFFORTS)}, got {value!r}')
    REASONING_EFFORT = norm


def effective_max_tokens(active_model: str | None = None, *, route: str | None = None,
                         max_tokens: int | None = None) -> int:
    """Resolve output token budget: explicit override > env > 2048 on local route > 512 on cloud."""
    chosen = max_tokens if max_tokens is not None else MAX_TOKENS
    if chosen is None:
        env_raw = (owner.env('CURRENCY_MAX_TOKENS') or '').strip()
        if env_raw:
            chosen = int(env_raw)
    if chosen is not None:
        parsed = int(chosen)
        if parsed < 1:
            raise ValueError(f'max_tokens must be a positive integer, got {chosen!r}')
        return parsed
    from wary.extract import api_billing
    model = active_model or MODEL
    resolved_route = route
    if resolved_route is None:
        try:
            resolved_route = api_billing.check_route(model)
        except Exception:
            resolved_route = 'local' if api_billing.local_enabled(model) else None
    if resolved_route == 'local':
        return LOCAL_STRUCTURED_OUTPUT_TOKENS
    return STRUCTURED_OUTPUT_TOKENS


def effective_reasoning_effort(reasoning_effort: str | None = None) -> str | None:
    """Resolve optional reasoning_effort override (`none`, `low`, `medium`, `high`)."""
    raw = reasoning_effort if reasoning_effort is not None else (
        REASONING_EFFORT if REASONING_EFFORT is not None else owner.env('CURRENCY_REASONING_EFFORT')
    )
    if raw is None or not str(raw).strip():
        return None
    norm = str(raw).strip().lower()
    if norm not in VALID_REASONING_EFFORTS:
        raise ValueError(f'reasoning_effort must be one of {", ".join(VALID_REASONING_EFFORTS)}, got {raw!r}')
    return norm


def sha(value) -> str:
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def write_json(path: Path, value) -> None:
    from wary.intake.process_lock import atomic_write_text
    atomic_write_text(path, json.dumps(value, indent=1, ensure_ascii=False, default=str))


def read_json(path: Path, default=None):
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else default


def coverage_path(group: str) -> Path:
    from wary.graph import records
    return records.record_path(group).with_name('currency.json')


def latest_review_path(group: str) -> Path:
    return coverage_path(group).with_name('currency-latest.json')


def publish_review_pointer(
    run: Path,
    group: str,
    summary: dict,
    *,
    target_id: str | None = None,
    enqueue: bool = True,
) -> dict:
    """Persist the group's latest read-only currency review summary and enqueue positive hits for owner review."""
    from datetime import datetime, timezone
    run_resolved = Path(run).resolve()
    pointer = dict(
        group=group,
        target_id=target_id or owner.neo4j_target_id(),
        updated_at=datetime.now(timezone.utc).isoformat(),
        run_dir=str(run_resolved),
        review_json=str(run_resolved / 'review.json'),
        review_md=str(run_resolved / 'review.md'),
        yes=int(summary.get('yes', 0)),
        no=int(summary.get('no', 0)),
        held=int(summary.get('held', 0)),
        unanswered=int(summary.get('unanswered', 0)),
        missing_families=int(summary.get('missing_families', 0)),
    )
    write_json(latest_review_path(group), pointer)
    if enqueue and pointer['yes'] > 0:
        from wary.graph import review_queue
        review_queue.add(
            'currency',
            f'currency:{group}',
            f"{pointer['yes']} currency relation candidate(s) ready for owner review",
            layer='currency',
            key=sha(str(run_resolved))[:12],
            item=dict(
                yes=pointer['yes'],
                held=pointer['held'],
                missing_families=pointer['missing_families'],
                review_md=pointer['review_md'],
                review_json=pointer['review_json'],
            ),
            where=review_queue.relative(run_resolved),
            group=group,
        )
    return pointer


# --- selection (pure) ---------------------------------------------------------------------------------------------

def _clean_project_names(raw) -> list[str]:
    if not raw or isinstance(raw, (str, bytes)):
        return []
    normalized = sorted(
        (name for item in raw if (name := ' '.join(str(item or '').split()))),
        key=lambda n: (n.casefold(), n),
    )
    out: list[str] = []
    seen: set[str] = set()
    for name in normalized:
        key = name.casefold()
        if key not in seen:
            seen.add(key)
            out.append(name)
    return out


def _clean_conversation_title(raw, *, limit: int = CONVERSATION_TITLE_CHARS) -> str:
    if not isinstance(raw, str):
        return ''
    cleaned = ' '.join(raw.split())
    if not cleaned:
        return ''
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit - 1].rstrip() + '…'


def _distinctive_tokens(r: dict, *, owner_tokens: frozenset[str] = frozenset()) -> frozenset[str]:
    text = f"{r.get('subject_name') or ''} {r.get('fact') or ''}"
    return frozenset(
        tok for tok in re.findall(r'[a-z0-9]{3,}', text.casefold())
        if tok not in _MEGA_STOPWORDS and tok not in owner_tokens
    )


def edge_content_hash(r: dict) -> str:
    """Hash of the stored RELATES_TO edge fields (without hydrated referent context)."""
    return sha(dict(kind=r['kind'], fact=r['fact'], valid_at=r.get('valid_at'), actor_role=r.get('actor_role'),
                    evidence=r.get('evidence'), adoption=r.get('adoption')))


def content_hash(r: dict) -> str:
    """What the judge's card is built from; a saved answer is reused only while this is unchanged."""
    payload = dict(kind=r['kind'], fact=r['fact'], valid_at=r.get('valid_at'), actor_role=r.get('actor_role'),
                   evidence=r.get('evidence'), adoption=r.get('adoption'))
    project_names = _clean_project_names(r.get('project_names'))
    if project_names:
        payload['project_names'] = project_names
    conv_title = _clean_conversation_title(r.get('conversation_title'))
    if conv_title:
        payload['conversation_title'] = conv_title
    return sha(payload)


def pair_id(a: dict, b: dict) -> str:
    return sha('\x1f'.join(sorted((a['logical'], b['logical']))))[:16]


def select(rows: list[dict], covered: set[str], embedding_k: int = 0, group_k: int = 0,
           fallback_ungrouped_only: bool = False, *, since: str | None = None,
           subject: str | None = None, max_pairs: int | None = None,
           debug_scored: bool = False, kinds: tuple[str, ...] | list[str] | None = None,
           mega_project_size: int = MEGA_PROJECT_SIZE,
           mega_project_min_cosine: float = MEGA_PROJECT_MIN_COSINE) -> dict:
    """Pairs among current records. rows: one per current committed record edge: logical, uuid, record, source, revision,
    kind, fact, valid_at (ISO or None), subject (target node uuid), subject_name, subject_label, projects (Project node
    uuids its subject is PART_OF, or itself when it is a Project), actor_role, evidence, adoption, embedding (or None).
    New records are those not in `covered`. Returns pairs (earlier/later by evidence time), unresolved pairs (equal or
    missing times), the embedding fallback's candidates with their scores, and counts."""
    if max_pairs is not None and (type(max_pairs) is not int or max_pairs < 1):
        raise ValueError(f'max_pairs must be a positive integer, got {max_pairs!r}')
    if mega_project_size < 0:
        raise ValueError(f'mega_project_size must be non-negative, got {mega_project_size!r}')
    since_norm = None
    since_dt = None
    if since is not None and str(since).strip():
        from wary.recall.node_reads import normalize_before
        since_norm = normalize_before(str(since).strip())
        since_dt = when({'valid_at': since_norm})
    subj_norm = str(subject).strip() if subject is not None and str(subject).strip() else None

    active_kinds = tuple(kinds) if kinds is not None else FOLLOWED
    eligible = [r for r in rows if r['kind'] in active_kinds]
    if subj_norm is not None:
        subj_low = subj_norm.casefold()
        eligible = [
            r for r in eligible
            if r.get('subject') == subj_norm
            or str(r.get('subject_name') or '').strip().casefold() == subj_low
        ]
    new = [r for r in eligible if r['logical'] not in covered]
    if since_dt is not None:
        new = [r for r in new if r.get('valid_at') and when(r) >= since_dt]
    found: dict[str, dict] = {}
    project_omitted: list[dict] = []

    def add(a, b, route):
        if a['logical'] == b['logical']:
            return
        if a['source'] == b['source'] and a['revision'] == b['revision']:
            return  # one extraction of one conversation: there is only extraction
        key = pair_id(a, b)
        entry = found.setdefault(key, dict(id=key, a=a, b=b, routes=[]))
        if route not in entry['routes']:
            entry['routes'].append(route)

    from wary.graph import records
    all_proj_keys = {p for r in eligible for p in (r.get('projects') or ())}
    alias_to_canonical: dict[str, str] = {}
    for r in sorted(eligible, key=lambda row: str(row.get('subject') or '')):
        subj = r.get('subject')
        sname = str(r.get('subject_name') or '').strip()
        if subj and sname and (subj in all_proj_keys or 'Project' in (r.get('labels') or ())):
            nk = f"project_name:{records.name_key('Project', sname)}"
            alias_to_canonical.setdefault(nk, subj)

    def _canon_project_key(key: str) -> str:
        if isinstance(key, str) and key.startswith('project_name:'):
            norm = f"project_name:{records.name_key('Project', key[len('project_name:'):])}"
            return alias_to_canonical.get(norm, norm)
        return alias_to_canonical.get(key, key)

    row_projects: dict[int, list[str]] = {}
    by_subject, by_project, by_source = {}, {}, {}
    for r in eligible:
        by_subject.setdefault(r['subject'], []).append(r)
        by_source.setdefault(r['source'], []).append(r)
        canon_projs = list(dict.fromkeys(_canon_project_key(p) for p in (r.get('projects') or ()) if p))
        row_projects[id(r)] = canon_projs
        for p in canon_projs:
            by_project.setdefault(p, []).append(r)

    mega_projects = {
        p for p, members in by_project.items()
        if mega_project_size > 0 and len(members) >= mega_project_size
    }
    proj_sets = {id(r): set(row_projects[id(r)]) for r in eligible} if mega_projects else {}
    owner_tokens = (
        frozenset(re.findall(r'[a-z0-9]{3,}', owner.owner_name().casefold()))
        if mega_projects else frozenset()
    )
    tokens_by_id = (
        {id(r): _distinctive_tokens(r, owner_tokens=owner_tokens) for r in eligible}
        if mega_projects else {}
    )
    mega_filtered_pairs: set[str] = set()

    u_new = None
    u_elig = None
    new_emb: list[dict] = []
    elig_emb: list[dict] = []
    new_pos: dict[int, int] = {}
    elig_pos: dict[int, int] = {}
    if group_k or embedding_k > 0 or mega_projects:
        new_emb = [r for r in new if r.get('embedding')]
        elig_emb = [r for r in eligible if r.get('embedding')]
        if new_emb and elig_emb:
            new_pos = {id(r): i for i, r in enumerate(new_emb)}
            elig_pos = {id(r): j for j, r in enumerate(elig_emb)}
            u_new, u_elig = _unit_vector_pair(
                [r['embedding'] for r in new_emb],
                [r['embedding'] for r in elig_emb],
            )

    def pair_cosine(n: dict, o: dict) -> float:
        i = new_pos.get(id(n))
        j = elig_pos.get(id(o))
        if u_new is not None and i is not None and j is not None:
            return float(u_new[i] @ u_elig[j])
        return cosine(n['embedding'], o['embedding'])

    def _safe_when(r: dict):
        if not r.get('valid_at'):
            return None
        try:
            return when(r)
        except (TypeError, ValueError):
            return None

    def gated(n, mates, route):
        """Pair n with the group the graph gives it: every mate, or with group_k the nearest group_k by stored
        embedding (or newest mates when embeddings are absent), every omitted mate listed with rank and score.
        For shared_subject with embeddings and group_k >= 2, also guarantee the immediate chronological predecessor
        so lexical-shift reversals on the same subject are not dropped."""
        mates = [o for o in mates if o['logical'] != n['logical']]
        if not group_k:
            for o in mates:
                add(n, o, route)
            return
        if n.get('embedding'):
            scored_mates = [(pair_cosine(n, o) if o.get('embedding') else None, o) for o in mates]
            scored_mates.sort(key=lambda item: (item[0] is None, -(item[0] or 0.0), str(item[1].get('logical') or '')))
            if route == 'shared_subject' and group_k >= 2 and len(scored_mates) > group_k:
                n_at = _safe_when(n)
                if n_at is not None:
                    n_aware = n_at.utcoffset() is not None
                    pred_idx = None
                    pred_key = None
                    for idx_m, (_, cand) in enumerate(scored_mates):
                        c_at = _safe_when(cand)
                        if c_at is not None and (c_at.utcoffset() is not None) == n_aware and c_at < n_at:
                            ckey = (c_at, str(cand.get('logical') or ''))
                            if pred_key is None or ckey > pred_key:
                                pred_key = ckey
                                pred_idx = idx_m
                    if pred_idx is not None and pred_idx >= group_k:
                        scored_mates.insert(group_k - 1, scored_mates.pop(pred_idx))
        else:
            scored_mates = [
                (None, o)
                for o in sorted(mates, key=lambda o: (str(o.get('valid_at') or ''), str(o.get('logical') or '')), reverse=True)
            ]
        for rank, (score, o) in enumerate(scored_mates):
            if rank < group_k:
                add(n, o, route)
            else:
                project_omitted.append(dict(pair=pair_id(n, o), new=n['logical'], other=o['logical'], route=route,
                                            rank=rank + 1, cosine=round(score, 4) if score is not None else None))

    for n in new:
        # a grown conversation: new records against its prior ones
        gated(n, [o for o in by_source.get(n['source'], []) if o['revision'] != n['revision']], 'increment')
        gated(n, [o for o in by_subject.get(n['subject'], []) if o['source'] != n['source']], 'shared_subject')
        raw_proj_mates = list({
            o['logical']: o
            for p in row_projects[id(n)]
            for o in by_project.get(p, [])
            if o['source'] != n['source'] and o['logical'] != n['logical']
        }.values())
        if mega_projects:
            n_projs = proj_sets[id(n)]
            n_has_emb = bool(n.get('embedding'))
            n_tokens = tokens_by_id[id(n)]
            proj_mates = []
            for o in raw_proj_mates:
                if o['subject'] == n['subject']:
                    proj_mates.append(o)
                    continue
                shared_projs = n_projs & proj_sets[id(o)]
                if any(p not in mega_projects for p in shared_projs):
                    proj_mates.append(o)
                    continue
                shared_tok_count = len(n_tokens & tokens_by_id[id(o)])
                if n_has_emb and o.get('embedding'):
                    cos = pair_cosine(n, o)
                    ok = (cos >= MEGA_PROJECT_HIGH_COSINE) or (
                        cos >= mega_project_min_cosine and shared_tok_count >= 1
                    )
                else:
                    ok = shared_tok_count >= MEGA_PROJECT_MIN_TOKENS
                if ok:
                    proj_mates.append(o)
                else:
                    mega_filtered_pairs.add(pair_id(n, o))
        else:
            proj_mates = raw_proj_mates
        gated(n, proj_mates, 'project')
    project_omitted = [x for x in project_omitted if x['pair'] not in found]
    project_omitted.sort(
        key=lambda item: (
            item['rank'],
            -(item['cosine'] if item['cosine'] is not None else -2.0),
            item['route'],
            item['new'],
            item['other'],
        )
    )
    project_omitted_total = len(project_omitted)
    if not debug_scored and project_omitted_total > PROJECT_OMITTED_CAP:
        project_omitted = project_omitted[:PROJECT_OMITTED_CAP]
    scored = []
    if embedding_k > 0:
        # The stored-embedding fallback: each new record's nearest records from other conversations not already paired,
        # top k by cosine. Process in 512-row tiles so large graphs never materialize an N x M dense matrix in RAM.
        candidates_new = [
            n for n in new
            if n.get('embedding') and not (fallback_ungrouped_only and n.get('projects'))
        ]
        tile_size = 512
        for start in range(0, len(candidates_new), tile_size):
            batch = candidates_new[start:start + tile_size]
            if u_new is not None and elig_emb:
                row_idx = [new_pos[id(n)] for n in batch]
                tile_scores = u_new[row_idx] @ u_elig.T
                for b_i, n in enumerate(batch):
                    row_vec = tile_scores[b_i]
                    near = sorted(
                        ((float(row_vec[j]), o) for j, o in enumerate(elig_emb)
                         if o['source'] != n['source'] and pair_id(n, o) not in found),
                        key=lambda x: -x[0],
                    )
                    for score, o in near[:embedding_k]:
                        add(n, o, 'embedding')
                        scored.append(dict(pair=pair_id(n, o), new=n['logical'], other=o['logical'], cosine=round(score, 4)))
                    if debug_scored:
                        scored += [dict(pair=pair_id(n, o), new=n['logical'], other=o['logical'], cosine=round(s, 4), omitted=True)
                                   for s, o in near[embedding_k:]]
            else:
                for n in batch:
                    near = sorted(((pair_cosine(n, o), o) for o in elig_emb
                                   if o['source'] != n['source'] and pair_id(n, o) not in found),
                                  key=lambda x: -x[0])
                    for score, o in near[:embedding_k]:
                        add(n, o, 'embedding')
                        scored.append(dict(pair=pair_id(n, o), new=n['logical'], other=o['logical'], cosine=round(score, 4)))
                    if debug_scored:
                        scored += [dict(pair=pair_id(n, o), new=n['logical'], other=o['logical'], cosine=round(s, 4), omitted=True)
                                   for s, o in near[embedding_k:]]
    pairs, unresolved = [], []
    pair_subject_bucket: dict[str, str] = {}
    for entry in found.values():
        a, b = entry['a'], entry['b']
        if not a.get('valid_at') or not b.get('valid_at') or when(a) == when(b):
            unresolved.append(dict(id=entry['id'], routes=entry['routes'], records=[side(a), side(b)],
                                   why='equal or missing evidence times: no order is invented'))
            continue
        earlier, later = (a, b) if when(a) < when(b) else (b, a)
        pairs.append(dict(id=entry['id'], routes=sorted(entry['routes']), earlier=side(earlier), later=side(later)))
        pair_subject_bucket[entry['id']] = str(
            later.get('subject') or earlier.get('subject') or later.get('subject_name') or ''
        )
    pairs.sort(key=lambda p: (when(p['later']), when(p['earlier']), p['id']))
    truncated_pairs = 0
    # A single-subject selection never evaluates cross-subject/project/embedding mates,
    # so it must leave `new=[]` (matching `stage_reviewed_pairs`) to prevent global coverage corruption.
    new_logicals = [] if subj_norm is not None else [r['logical'] for r in new]
    if max_pairs is not None and len(pairs) > max_pairs:
        def _route_tier(pair_routes: list[str]) -> int:
            rset = set(pair_routes)
            if 'increment' in rset or 'shared_subject' in rset:
                return 0
            if 'project' in rset:
                return 1
            return 2

        selected_pairs: list[dict] = []
        selected_ids: set[str] = set()

        # Phase 1: Atomic whole-record admission (global runs only) so recurring/nightly runs with
        # max_pairs monotonically drain `covered` instead of livelocking with `new == []`.
        if subj_norm is None and new_logicals:
            new_set = set(new_logicals)
            row_by_lid = {r['logical']: r for r in new}
            pairs_for_lid: dict[str, list[dict]] = {}
            for p in pairs:
                for end in ('earlier', 'later'):
                    lid = p[end]['logical']
                    if lid in new_set:
                        pairs_for_lid.setdefault(lid, []).append(p)
            lids_by_tier: dict[int, dict[str, list[tuple[tuple, str]]]] = {0: {}, 1: {}, 2: {}}
            for lid, plist in pairs_for_lid.items():
                tier = min(_route_tier(p['routes']) for p in plist)
                row = row_by_lid.get(lid) or {}
                bkey = str(row.get('subject') or row.get('subject_name') or lid)
                recency = max((when(p['later']), when(p['earlier']), p['id']) for p in plist)
                lids_by_tier[tier].setdefault(bkey, []).append((recency, lid))
            ordered_lids: list[str] = []
            for tier in (0, 1, 2):
                buckets = lids_by_tier[tier]
                if not buckets:
                    continue
                for items in buckets.values():
                    items.sort(key=lambda item: (item[0], item[1]), reverse=True)
                ordered_bkeys = sorted(
                    buckets,
                    key=lambda bk: (buckets[bk][0][0], buckets[bk][0][1], bk),
                    reverse=True,
                )
                offsets = {bk: 0 for bk in ordered_bkeys}
                while True:
                    progressed = False
                    for bk in ordered_bkeys:
                        idx_b = offsets[bk]
                        items = buckets[bk]
                        if idx_b < len(items):
                            ordered_lids.append(items[idx_b][1])
                            offsets[bk] = idx_b + 1
                            progressed = True
                    if not progressed:
                        break
            for lid in ordered_lids:
                if len(selected_pairs) >= max_pairs:
                    break
                delta = [p for p in pairs_for_lid[lid] if p['id'] not in selected_ids]
                if len(selected_pairs) + len(delta) <= max_pairs:
                    selected_pairs.extend(delta)
                    selected_ids.update(p['id'] for p in delta)

        # Phase 2: Fill remaining slots (or handle single-subject / oversized records) by route tier
        # (increment/shared_subject -> project -> embedding) and per-subject round-robin.
        if len(selected_pairs) < max_pairs:
            by_tier: dict[int, dict[str, list[dict]]] = {0: {}, 1: {}, 2: {}}
            for p in pairs:
                if p['id'] in selected_ids:
                    continue
                tier = _route_tier(p['routes'])
                bkey = pair_subject_bucket.get(p['id'], '')
                by_tier[tier].setdefault(bkey, []).append(p)
            for tier in (0, 1, 2):
                if len(selected_pairs) >= max_pairs:
                    break
                buckets = by_tier[tier]
                if not buckets:
                    continue
                for plist in buckets.values():
                    plist.sort(key=lambda p: (when(p['later']), when(p['earlier']), p['id']), reverse=True)
                ordered_keys = sorted(
                    buckets,
                    key=lambda bk: (when(buckets[bk][0]['later']), when(buckets[bk][0]['earlier']), buckets[bk][0]['id'], bk),
                    reverse=True,
                )
                offsets = {bk: 0 for bk in ordered_keys}
                while len(selected_pairs) < max_pairs:
                    progressed = False
                    for bk in ordered_keys:
                        idx_b = offsets[bk]
                        plist = buckets[bk]
                        if idx_b < len(plist):
                            pair_item = plist[idx_b]
                            selected_pairs.append(pair_item)
                            selected_ids.add(pair_item['id'])
                            offsets[bk] = idx_b + 1
                            progressed = True
                            if len(selected_pairs) >= max_pairs:
                                break
                    if not progressed:
                        break
        dropped_pairs = [p for p in pairs if p['id'] not in selected_ids]
        selected_pairs.sort(key=lambda p: (when(p['later']), when(p['earlier']), p['id']))
        pairs = selected_pairs
        truncated_pairs = len(dropped_pairs)
        truncated_logicals = {
            p[end]['logical'] for p in dropped_pairs for end in ('earlier', 'later')
        }
        new_logicals = [lid for lid in new_logicals if lid not in truncated_logicals]
    routes = {}
    for p in pairs + unresolved:
        for route in p['routes']:
            routes[route] = routes.get(route, 0) + 1
    out = dict(new=new_logicals, eligible=len(eligible), pairs=pairs, unresolved=unresolved,
               embedding=scored, embedding_k=embedding_k, group_k=group_k,
               project_omitted=project_omitted, project_omitted_total=project_omitted_total,
               mega_project_filtered=len(mega_filtered_pairs),
               fallback_ungrouped_only=fallback_ungrouped_only,
               routes=routes)
    if since_norm is not None:
        out['since'] = since_norm
    if subj_norm is not None:
        out['subject'] = subj_norm
    if max_pairs is not None:
        out['max_pairs'] = max_pairs
        out['truncated_pairs'] = truncated_pairs
    return out


def when(r: dict):
    from datetime import datetime
    return datetime.fromisoformat(str(r['valid_at']).replace('Z', '+00:00'))


def side(r: dict) -> dict:
    out = dict(logical=r['logical'], uuid=r['uuid'], record=r.get('record'), source=r['source'], revision=r['revision'],
               kind=r['kind'], fact=r['fact'], valid_at=r.get('valid_at'), subject=r.get('subject_name'),
               actor_role=r.get('actor_role'), evidence=r.get('evidence') or [], adoption=r.get('adoption') or [],
               content=content_hash(r))
    project_names = _clean_project_names(r.get('project_names'))
    if project_names:
        out['project_names'] = project_names
    conv_title = _clean_conversation_title(r.get('conversation_title'))
    if conv_title:
        out['conversation_title'] = conv_title
    return out


def cosine(a, b) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _unit_vector_pair(left: list, right: list):
    """Return unit-normalized numpy arrays (u_left, u_right) when numpy is available and dimensions match."""
    if not left or not right:
        return None, None
    dims = {len(v) for v in left} | {len(v) for v in right}
    if len(dims) != 1 or next(iter(dims)) <= 0:
        return None, None
    try:
        import numpy as np
    except ImportError:
        return None, None

    def _unit(vecs):
        mat = np.asarray(vecs, dtype=np.float64)
        norms = np.linalg.norm(mat, axis=1, keepdims=True)
        safe = np.where(norms > 0, norms, 1.0)
        return np.where(norms > 0, mat / safe, 0.0)

    return _unit(left), _unit(right)


def cosine_matrix(left: list, right: list | None = None):
    """Pairwise cosine similarity matrix between left and right (or left x left when right is None).

    Returns (matrix, is_numpy) with float64 scores in [-1.0, 1.0] (0.0 for zero-norm rows). Uses numpy when
    available and all rows share one positive dimension; falls back to pure-Python cosine() otherwise.
    """
    same = right is None
    right_vecs = left if same else right
    if not left or not right_vecs:
        return [], False
    dims = {len(v) for v in left} | ({len(v) for v in right_vecs} if not same else set())
    if len(dims) == 1 and next(iter(dims)) > 0:
        try:
            import numpy as np

            def _unit(vecs):
                mat = np.asarray(vecs, dtype=np.float64)
                norms = np.linalg.norm(mat, axis=1, keepdims=True)
                safe = np.where(norms > 0, norms, 1.0)
                return np.where(norms > 0, mat / safe, 0.0)

            u_left = _unit(left)
            u_right = u_left if same else _unit(right_vecs)
            return u_left @ u_right.T, True
        except ImportError:
            pass
    if same:
        n = len(left)
        out = [[0.0] * n for _ in range(n)]
        for i in range(n):
            out[i][i] = 1.0 if any(left[i]) else 0.0
            for j in range(i + 1, n):
                s = cosine(left[i], left[j])
                out[i][j] = s
                out[j][i] = s
        return out, False
    return [[cosine(a, b) for b in right_vecs] for a in left], False


# --- the card (pure) ----------------------------------------------------------------------------------------------

def owner_words(r: dict) -> tuple[list[str], str | None]:
    """Supporting words that belong to the owner: own record quotes from user messages, or, for another author's
    proposal, the words of the owner's act (adoption). Never another speaker's quote relabelled."""
    from wary.intake import owner
    is_owner = owner.is_owner_role(r.get('actor_role'))
    if is_owner:
        words = [e['quote'] for e in r['evidence'] if e.get('quote') and e.get('role') in ('user', None)]
    else:
        words = [e['quote'] for a in r.get('adoption') or [] if owner.is_owner_role(a.get('by'))
                 for e in a.get('evidence') or [] if e.get('quote')]
    if not words:
        name = owner.owner_name()
        return [], (f'no words of {name} support this record' if is_owner
                    else f"another author's record with no act of {name}'s (adoption, rejection or deferral) in their words")
    return words, None


def card(pair: dict) -> tuple[str | None, str | None]:
    """The judge's whole input, or (None, why) when the card cannot faithfully support the question."""
    from wary.intake import owner
    parts = []
    for label, r in (('EARLIER', pair['earlier']), ('LATER', pair['later'])):
        words, why = owner_words(r)
        if why:
            return None, f'{label.lower()} record: {why}'
        who = owner.owner_name()
        meta_bits = []
        if r.get('kind'):
            meta_bits.append(f"Kind: {r['kind']}")
        subj = r.get('subject_name') or r.get('subject')
        if subj:
            meta_bits.append(f'Subject: {subj}')
        project_names = _clean_project_names(r.get('project_names'))
        if project_names:
            meta_bits.append(f"Project: {', '.join(project_names[:3])}")
        conv_title = _clean_conversation_title(r.get('conversation_title'))
        if conv_title:
            meta_bits.append(f'Conversation: {conv_title}')
        adoption_stances = sorted({str(a.get('stance') or '').strip() for a in (r.get('adoption') or []) if a.get('stance')})
        if adoption_stances:
            meta_bits.append(f"Adoption: {', '.join(adoption_stances)}")
        lines = [
            f"{label} — {r['valid_at'][:10]}",
            str(r['fact']),
        ]
        if meta_bits:
            lines.append(' | '.join(meta_bits))
        lines.append(f"{who}'s words: " + ' … '.join(words))
        parts.append('\n'.join(lines))
    return '\n\n'.join(parts), None


def _rendered_question(template: str | None = None) -> str:
    raw = QUESTION if template is None else template
    return raw.replace('{owner}', owner.owner_name())


def request(text: str, *, max_tokens: int | None = None, reasoning_effort: str | None = None) -> dict:
    body = dict(model=MODEL, input=text,
                questions=[dict(type='predicate', name=PREDICATE, instructions=_rendered_question())])
    explicit_tokens = max_tokens if max_tokens is not None else MAX_TOKENS
    if explicit_tokens is None:
        env_raw = (owner.env('CURRENCY_MAX_TOKENS') or '').strip()
        if env_raw:
            explicit_tokens = int(env_raw)
    if explicit_tokens is not None:
        parsed = int(explicit_tokens)
        if parsed < 1:
            raise ValueError(f'max_tokens must be a positive integer, got {explicit_tokens!r}')
        body['max_tokens'] = parsed
    effort = effective_reasoning_effort(reasoning_effort)
    if effort is not None:
        body['reasoning_effort'] = effort
    return body


# --- judge --------------------------------------------------------------------------------------------------------

def structured_request(body: dict, *, max_tokens: int | None = None,
                       reasoning_effort: str | None = None) -> dict:
    active_model = body.get('model') or MODEL
    questions = body.get('questions') or [dict(type='predicate', name=PREDICATE, instructions=_rendered_question())]
    schema = {
        'type': 'object',
        'additionalProperties': False,
        'required': ['verdict', 'reason'],
        'properties': {
            'verdict': {'type': 'string', 'enum': list(VERDICTS)},
            'reason': {'type': 'string'},
        },
    }
    instructions = _rendered_question(questions[0].get('instructions')) if questions else _rendered_question()
    resolved_tokens = effective_max_tokens(
        active_model,
        max_tokens=max_tokens if max_tokens is not None else body.get('max_tokens'),
    )
    resolved_effort = effective_reasoning_effort(
        reasoning_effort if reasoning_effort is not None else body.get('reasoning_effort')
    )
    shaped = dict(
        model=active_model,
        instructions=instructions,
        input=body['input'],
        max_output_tokens=resolved_tokens,
        store=False,
        text={'format': {'type': 'json_schema', 'name': 'currency_verdict', 'schema': schema, 'strict': True}},
    )
    if resolved_effort is not None:
        shaped['reasoning'] = {'effort': resolved_effort}
    return shaped


def post_structured_predicate(body: dict, key: str) -> dict:
    from wary.extract import api_billing
    resp = api_billing.post_responses(structured_request(body), key)
    if failure := api_billing.schema_failure(resp):
        raise RuntimeError(f'Predicate response failed: {failure}')
    if resp.get('status') != 'completed':
        raise RuntimeError(f"Predicate response status={resp.get('status')!r}")
    text = ''.join(c.get('text', '') for o in resp.get('output', []) if o.get('type') == 'message'
                   for c in o.get('content', []))
    parsed = json.loads(text)
    verdict = str(parsed.get('verdict') or '').strip()
    if verdict not in VERDICTS:
        raise RuntimeError(f'Predicate response returned invalid verdict: {verdict!r}')
    reason = str(parsed.get('reason') or '').strip()
    prob = VERDICT_PROBABILITY[verdict]
    answers = [
        dict(
            name=q['name'],
            answer=(verdict != 'compatible_or_unrelated'),
            probability=prob,
            verdict=verdict,
            reason=reason,
        )
        for q in (body.get('questions') or [dict(name=PREDICATE)])
    ]
    return dict(
        id=resp.get('id') or 'currency-verdict',
        model=resp.get('model') or body.get('model') or MODEL,
        answers=answers,
        usage=resp.get('usage'),
        _wary=resp.get('_wary'),
    )


def _uses_native_decisions(active_model: str, route: str | None = None) -> bool:
    """Use OpenAI's dedicated /v1/decisions endpoint only when explicitly opted in.

    Standard Responses models (e.g. gpt-4.1) do not accept POST /v1/decisions and must route
    through post_structured_predicate() -> api_billing.post_responses(), which also enforces
    concurrent budget caps, retries, and unified model receipts.
    """
    from wary.extract import api_billing
    resolved_route = route or api_billing.check_route(active_model)
    if resolved_route in ('local', 'antigravity') or not api_billing.official_responses(resolved_route):
        return False
    env_flag = (owner.env('CURRENCY_NATIVE_DECISIONS') or '').strip().lower()
    if env_flag in ('1', 'true', 'yes', 'on'):
        return True
    if env_flag in ('0', 'false', 'no', 'off'):
        return False
    provider_cfg = owner.provider_config(resolved_route)
    return bool(provider_cfg.get('decisions_endpoint'))


def post(body: dict, key: str = '') -> dict:
    from wary.extract import api_billing
    active_model = body.get('model') or MODEL
    route = api_billing.check_route(active_model)
    if not _uses_native_decisions(active_model, route):
        return post_structured_predicate(body, key)
    if (owner.env('CONCURRENT_BUDGET') or '').strip().lower() in ('1', 'true', 'yes', 'on') or owner.env('LEDGER'):
        raise api_billing.NotSentError(
            'Native /v1/decisions endpoint is not supported under concurrent budget/ledger enforcement; '
            'unset WARY_CURRENCY_NATIVE_DECISIONS / decisions_endpoint to use the metered Responses route.'
        )
    import urllib.request
    url = api_billing.provider_api_url(route).rstrip('/') + '/decisions'
    credential = api_billing.inference_credential(key, provider=route, url=url)
    wire_body = {k: body[k] for k in ('model', 'input', 'questions') if k in body}
    req = urllib.request.Request(url, data=json.dumps(wire_body).encode('utf-8'),
                                 headers={'Content-Type': 'application/json'})
    req.add_unredirected_header('Authorization', 'Bearer ' + credential)
    timeout = float(owner.env('API_TIMEOUT') or owner.provider_config(route).get('timeout') or 120)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def dollars(usage: dict | None, model: str | None = None) -> float:
    from wary.extract import api_billing
    active_model = model or MODEL
    if not usage:
        return 0.0
    return api_billing.cost(usage, model=active_model)


def ceiling(body: dict) -> float:
    from wary.extract import api_billing
    active_model = body.get('model') or MODEL
    if api_billing.local_enabled(active_model) or api_billing.antigravity_enabled(active_model):
        return 0.0
    route = api_billing.check_route(active_model)
    if _uses_native_decisions(active_model, route):
        # Native Decisions bills input only. Allow twice the estimated input.
        input_rate = api_billing._rates_for(active_model)['input']
        return 2 * len(body['input'] + QUESTION) / CHARS_PER_TOKEN * input_rate / 1e6
    shaped = structured_request(body)
    return api_billing.ceiling(api_billing.input_chars(shaped), shaped['max_output_tokens'],
                               CHARS_PER_TOKEN, model=active_model)


def _is_busy_error(exc: Exception) -> bool:
    if type(exc).__name__ == 'Busy':
        return True
    return 'gpu admission busy' in str(exc).lower()


def preview_inputs(run: Path, *, limit: int = 10) -> dict:
    """Render the judge question and first `limit` pair cards without model calls or state writes."""
    if type(limit) is not int or limit < 1:
        raise ValueError(f'limit must be a positive integer, got {limit!r}')
    selected = read_json(run / 'pairs.json')
    if selected is None:
        raise SystemExit(f'{run / "pairs.json"} is missing: run select first')
    all_pairs = selected.get('pairs') or []
    items = []
    for pair in all_pairs[:limit]:
        text, why = card(pair)
        items.append(dict(id=pair['id'], routes=pair.get('routes') or [], card=text, held=why))
    return dict(
        currency='preview_inputs',
        version=JUDGE,
        model=MODEL,
        question=_rendered_question(),
        total_pairs=len(all_pairs),
        shown=len(items),
        limit=limit,
        pairs=items,
    )


def judge(run: Path, cap_dollars: float, cap_calls: int, dispatch=None, client=None, *,
          max_tokens: int | None = None, reasoning_effort: str | None = None,
          busy_backoff: tuple[float, ...] = BUSY_BACKOFF, sleep_fn=time.sleep) -> dict:
    """One call per selected pair not answered yet. Each call's file is named by the hash of its exact request, so a
    saved answer is reused only for the same card and question; the response is saved before anything else. A
    `sent` marker without a response is a call that may have been billed and was never saved: the run stops there."""
    selected = read_json(run / 'pairs.json')
    calls = run / 'calls'
    calls.mkdir(parents=True, exist_ok=True)
    ledger = run / 'budget.jsonl'
    rows = [json.loads(x) for x in ledger.read_text(encoding='utf-8').split('\n') if x.strip()] if ledger.exists() else []
    spent, made = sum(r['dollars'] for r in rows), len(rows)
    for marker in calls.glob('*.sent'):
        if not marker.with_suffix('.json').exists():
            raise SystemExit(f'{marker}: posted and never saved; stop for review (not resent)')
    dispatch = dispatch or post
    receipt_path = Path(owner.env('MODEL_RECEIPTS') or (run / 'model-receipts.jsonl'))
    experiment = owner.env('EXPERIMENT') or 'wary-currency'
    prompt_sha = model_receipts.prompt_digest(QUESTION)
    from wary.extract import api_billing
    is_local = api_billing.local_enabled(MODEL)
    route = api_billing.model_destination(MODEL)
    delays_list: list[float] = []
    for raw_delay in (busy_backoff or ()):
        if (isinstance(raw_delay, bool) or not isinstance(raw_delay, (int, float))
                or not math.isfinite(raw_delay) or raw_delay < 0):
            raise ValueError(f'busy_backoff delays must be finite non-negative numbers, got {raw_delay!r}')
        delays_list.append(float(raw_delay))
    delays = tuple(delays_list)
    answers, held, failures, stopped = [], [], 0, None
    for pair in selected['pairs']:
        text, why = card(pair)
        if why:
            held.append(dict(id=pair['id'], why=why))
            continue
        body = request(text, max_tokens=max_tokens, reasoning_effort=reasoning_effort)
        digest = sha(dict(body=body))
        saved = calls / f'{digest[:24]}.json'
        if saved.exists():
            prior = read_json(saved)
            if prior.get('status') == 'FINISHED':
                answers.append(dict(prior, id=pair['id']))
                continue
            # A failed call is kept as the record of that attempt (its ledger row stays) and the pair is asked again.
            kept = calls / 'failed' / f"{saved.stem}-{int(time.time() * 1000)}.json"
            kept.parent.mkdir(parents=True, exist_ok=True)
            saved.replace(kept)
            saved.with_suffix('.sent').unlink(missing_ok=True)
        if stopped:
            continue  # past a stop: only saved answers are collected
        cost = ceiling(body)
        if spent + cost > cap_dollars or made + 1 > cap_calls:
            stopped = f'cap: ${spent:.4f} of ${cap_dollars}, {made} of {cap_calls} calls'
            continue
        intent = model_receipts.record_intent(
            receipt_path,
            stage=experiment,
            role='currency_judge',
            prompt_sha256=prompt_sha,
            source_ref=pair['id'],
            route=route,
            requested_model=MODEL,
            request_payload=json.dumps(body, ensure_ascii=False, sort_keys=True),
            estimated_usd=cost,
            local=is_local,
            metadata=dict(version=JUDGE, pair=pair['id'], earlier=pair['earlier']['logical'],
                          later=pair['later']['logical'], routes=','.join(pair['routes'])),
        )
        rid = intent['receipt_id']
        sent_marker = calls / f'{digest[:24]}.sent'
        sent_payload = json.dumps(dict(pair=pair['id'], receipt_id=rid, at=time.time()))
        start, status = time.perf_counter(), 'FINISHED'
        busy_retries = 0
        while True:
            sent_marker.write_text(sent_payload, encoding='utf-8')
            try:
                data = dispatch(body)
                break
            except api_billing.NOT_SENT as e:
                sent_marker.unlink(missing_ok=True)
                model_receipts.record_outcome(
                    receipt_path,
                    receipt_id=rid,
                    event='refused_before_send',
                    stage=experiment,
                    role='currency_judge',
                    prompt_sha256=prompt_sha,
                    source_ref=pair['id'],
                    route=route,
                    requested_model=MODEL,
                    estimated_usd=cost,
                    settled_usd=0.0,
                    local=is_local,
                    error=f'{type(e).__name__}: {e}'[:1000],
                    metadata=dict(version=JUDGE, pair=pair['id'], seconds=round(time.perf_counter() - start, 2)),
                )
                raise
            except Exception as e:  # noqa: BLE001 - kept with the call and reported
                if is_local and _is_busy_error(e) and busy_retries < len(delays):
                    delay = delays[busy_retries]
                    busy_retries += 1
                    sent_marker.unlink(missing_ok=True)
                    sleep_fn(delay)
                    continue
                data, status = dict(error=f'{type(e).__name__}: {e}'[:1000]), 'FAILED'
                body_text = getattr(e, 'read', None)
                if callable(body_text):
                    data['body'] = body_text().decode('utf-8', 'replace')[:2000]
                break
        seconds = time.perf_counter() - start
        served_model = model_receipts.served_model_from_response(data) if isinstance(data, dict) else None
        mismatch = model_receipts.check_served_model(MODEL, served_model, local=is_local, stage='currency_judge')
        paid = dollars(data.get('usage')) if data.get('usage') else (0.0 if 'HTTP Error' in data.get('error', '') else cost)
        entry = dict(pair=pair['id'], version=JUDGE, request=body, response=data, seconds=round(seconds, 2),
                     dollars=paid, receipt_id=rid, served_model=served_model, model_mismatch=mismatch, status=status,
                     inputs=dict(earlier=pair['earlier']['content'], later=pair['later']['content']))
        if busy_retries:
            entry['busy_retries'] = busy_retries
        write_json(saved, entry)  # response first
        with ledger.open('a', encoding='utf-8') as f:
            f.write(json.dumps(dict(at=time.time(), pair=pair['id'], model=MODEL, served_model=served_model,
                                    model_mismatch=mismatch, dollars=paid, usage=data.get('usage'),
                                    receipt_id=rid, status=status)) + '\n')
        spent, made = spent + paid, made + 1
        outcome_meta = dict(version=JUDGE, pair=pair['id'], seconds=round(seconds, 2))
        if busy_retries:
            outcome_meta['busy_retries'] = busy_retries
        model_receipts.record_outcome(
            receipt_path,
            receipt_id=rid,
            event='settled' if status == 'FINISHED' else 'error',
            stage=experiment,
            role='currency_judge',
            prompt_sha256=prompt_sha,
            source_ref=pair['id'],
            route=route,
            requested_model=MODEL,
            served_model=served_model,
            model_mismatch=mismatch,
            response_payload=json.dumps(data, ensure_ascii=False, sort_keys=True),
            usage=data.get('usage'),
            estimated_usd=cost,
            settled_usd=paid,
            local=is_local,
            error=data.get('error') if status != 'FINISHED' else None,
            metadata=outcome_meta,
        )
        if status != 'FINISHED':
            failures += 1
            if failures >= FAILURES_IN_A_ROW:
                stopped = f'{failures} failed calls in a row: {data}'[:500]
            continue
        failures = 0
        answers.append(dict(entry, id=pair['id']))
    return finish_judge(run, answers, held, stopped=stopped)


def _answer_row(entry: dict) -> dict | None:
    for a in (entry.get('response') or {}).get('answers') or []:
        if a.get('name') == PREDICATE:
            return a
    return None


def probability(entry: dict) -> float | None:
    row = _answer_row(entry)
    return row.get('probability') if row else None


def verdict_of(entry: dict) -> str | None:
    row = _answer_row(entry)
    return row.get('verdict') if row else None


def reason_of(entry: dict) -> str | None:
    row = _answer_row(entry)
    return row.get('reason') if row else None


def finish_judge(run: Path, answers: list, held: list, stopped: str | None) -> dict:
    out = dict(version=JUDGE, answered=[dict(
        id=a['id'],
        probability=probability(a),
        status=a['status'],
        dollars=a['dollars'],
        receipt_id=model_receipts.artifact_tracking_ref(a)[1],
        **({'verdict': v} if (v := verdict_of(a)) else {}),
        **({'reason': r} if (r := reason_of(a)) else {}),
    ) for a in answers], held=held, stopped=stopped)
    write_json(run / 'judged.json', out)
    return dict(answered=len(answers), held=len(held), stopped=stopped)


# --- review -------------------------------------------------------------------------------------------------------

def review(run: Path, threshold: float = 0.5, *, pin_all: bool = False) -> dict:
    """Cards grouped by answer, with verdict/probability and proposed effect, for owner review. Every pair appears:
    answered yes, answered no, held (no card), unanswered, and unresolved order. Categorical verdicts propose `refines`
    or `replaces` as a starting point; a pause (`suspends`), hold, or final decision always stays the reviewer's call.
    By default (`pin_all=False`), belief family prereview runs only on positive-verdict pairs; pass `pin_all=True`
    if reviewing/overriding negative pairs directly without re-staging via `stage-pairs`."""
    selected = read_json(run / 'pairs.json')
    judged = {a['id']: a for a in (read_json(run / 'judged.json') or {}).get('answered', [])}
    if selected.get('target_id') and selected['target_id'] != owner.neo4j_target_id():
        raise SystemExit('selection belongs to a different Neo4j target')
    held = {h['id']: h['why'] for h in (read_json(run / 'judged.json') or {}).get('held', [])}
    classified = []
    for p in selected['pairs']:
        a = judged.get(p['id'])
        prob = a and a.get('probability')
        verdict = a and a.get('verdict')
        reason = a and a.get('reason')
        if p['id'] in held:
            group = 'held'
            proposed = 'hold'
        elif a is None or (verdict is None and prob is None):
            group = 'unanswered'
            proposed = 'hold'
        elif verdict in VERDICTS:
            group = 'yes' if verdict != 'compatible_or_unrelated' else 'no'
            proposed = VERDICT_PROPOSED[verdict]
        elif verdict in RELATIONS:
            group = 'yes'
            proposed = verdict
        else:
            group = 'yes' if prob >= threshold else 'no'
            proposed = 'replaces' if group == 'yes' else 'none'
        classified.append((p, dict(group=group, proposed=proposed, prob=prob, verdict=verdict, reason=reason)))

    sides_to_pin = {
        s['uuid']: s
        for p, cls in classified
        if pin_all or cls['proposed'] in RELATIONS
        for s in (p['earlier'], p['later'])
    }
    pins = {}
    if sides_to_pin and selected.get('group') and selected.get('subjects'):
        from wary.graph.belief_prereview import selected_families
        pins = asyncio.run(selected_families(selected['group'], sides_to_pin, selected['subjects']))

    items = []
    for p, cls in classified:
        group = cls['group']
        proposed = cls['proposed']
        prob = cls['prob']
        verdict = cls['verdict']
        reason = cls['reason']
        families, missing = {}, {}
        if pin_all or proposed in RELATIONS:
            for name in ('earlier', 'later'):
                pin = pins.get(p[name]['uuid'], {})
                if 'family' in pin:
                    families[name + '_family'] = pin['family']
                elif not pins and p.get(name + '_family'):
                    families[name + '_family'] = p[name + '_family']
                else:
                    missing[name] = pin.get('hold', 'selection predates subject pins; rerun select and review')
            if missing:
                group = 'held'
                proposed = 'hold'
        items.append(dict(id=p['id'], group=group, probability=prob, routes=p['routes'], held=held.get(p['id']),
                          card=card(p)[0], earlier=p['earlier'], later=p['later'],
                          proposed=proposed,
                          decision=None, reviewed_by=None, note='',
                          family_holds=missing,
                          **({'verdict': verdict} if verdict else {}),
                          **({'reason': reason} if reason else {}),
                          **families))
    out = dict(version=JUDGE, group=selected.get('group'), target_id=selected.get('target_id'),
               threshold=threshold, items=items, unresolved=selected['unresolved'],
               embedding=selected.get('embedding'), routes=selected.get('routes'))
    write_json(run / 'review.json', out)
    lines = [f'# Currency review ({JUDGE})', '',
             f'Question: "{_rendered_question()}" Threshold {threshold} (categorical verdict preferred). To apply, copy review.json to reviewed.json and set '
             'each decision to replaces, refines, suspends, hold or none, with reviewed_by. A relation needs `changed` (what the '
             'later record changed); refines also needs `remains` (what in the earlier record still applies). '
             'Only positive-verdict pairs carry pre-pinned belief families by default; if overriding a `no` pair to replaces/refines/suspends, '
             're-stage it via `currency.py stage-pairs` (or rerun `review --pin-all`).', '']
    for group in ('yes', 'no', 'held', 'unanswered'):
        rows = [i for i in items if i['group'] == group]
        lines += [f'## {group} ({len(rows)})', '']
        for i in rows:
            verdict_tag = f" · verdict={i['verdict']}" if i.get('verdict') else ''
            lines += [f"### {i['id']}{verdict_tag} · p={i['probability']} · {', '.join(i['routes'])} · proposed {i['proposed']}", '']
            if i.get('reason'):
                lines += [f"> Judge reason: {i['reason']}", '']
            lines += ['```text', i['card'] or f"(no card: {i['held']})\nEARLIER: {i['earlier']['fact']}\nLATER: {i['later']['fact']}",
                      '```', '']
            if i['family_holds']:
                lines += ['Family review held: ' + json.dumps(i['family_holds'], ensure_ascii=False), '']
    lines += [f"## unresolved order ({len(out['unresolved'])})", '']
    lines += [f"- {u['id']}: {u['why']}; " + ' / '.join(r['fact'] for r in u['records']) for u in out['unresolved']]
    (run / 'review.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    counts = {g: sum(1 for i in items if i['group'] == g) for g in ('yes', 'no', 'held', 'unanswered')}
    return dict(counts, missing_families=sum(bool(i['family_holds']) for i in items))


# --- apply --------------------------------------------------------------------------------------------------------

RELATIONS = ('replaces', 'refines', 'suspends')


def relation_row(i: dict) -> dict | None:
    """The apply_relations row a reviewed item asks for, or None. `why` is the reviewer's account of the change, which the
    consumer shows as "what changed"; the judge's probability and the review provenance stay in the row's own record
    (provenance), never in the link."""
    decision = i.get('decision')
    if decision not in RELATIONS or not i.get('reviewed_by'):
        return None
    changed, remains = (i.get('changed') or '').strip(), (i.get('remains') or '').strip()
    if not changed or (decision == 'refines' and not remains):
        raise SystemExit(f"{i['id']}: a reviewed {decision} needs `changed`" + (" and `remains`" if decision == 'refines' else '')
                         + ': the account of what changed is what the consumer reads')
    return dict(newer_logical=i['later']['logical'], earlier_logical=i['earlier']['logical'],
                newer_reviewed=i['later'], earlier_reviewed=i['earlier'],
                newer_family=i.get('later_family'), earlier_family=i.get('earlier_family'), relation=decision,
                reviewed=True, pair=i['id'], why=changed + (f' Still applies: {remains}' if remains else ''),
                provenance=dict(judge=JUDGE, probability=i.get('probability'), reviewed_by=i['reviewed_by'],
                                note=i.get('note') or ''))


def row_digest(row: dict) -> str:
    """What the graph holds for a pair: the relation, its two ends and the account. A changed account is a changed write."""
    return sha({k: row[k] for k in ('relation', 'earlier_logical', 'newer_logical', 'why', 'provenance',
                                     'earlier_reviewed', 'newer_reviewed', 'earlier_family', 'newer_family')})


def relation_rows(reviewed: dict, applied) -> tuple[list[dict], list[dict]]:
    """apply_relations rows for reviewed relations not applied yet; everything else is listed as kept. applied: the
    pairs already written (applied.json)."""
    rows, kept = [], []
    for i in reviewed['items']:
        row = relation_row(i)
        if row:
            if i['id'] in applied:
                continue
            rows.append(row)
        else:
            kept.append(dict(id=i['id'], decision=i.get('decision'), reviewed_by=i.get('reviewed_by')))
    return rows, kept


def edited_after_apply(reviewed: dict, state: dict) -> list[str]:
    """Applied pairs whose reviewed decision or account no longer matches what was written. Replay must not skip them
    silently: the graph would keep the old link while the review says otherwise. Undo removes what was written; apply
    then writes the edit."""
    items = {i['id']: i for i in reviewed['items']}
    written = state.get('rows') or {}
    stale = []
    for pair in state.get('applied') or []:
        row = relation_row(items[pair]) if pair in items else None
        was = written.get(pair)
        if _saved_receipt(was) and (row is None or was.get('digest') != row_digest(row)):
            stale.append(pair)
    return stale


def load_relations(path: Path, group: str, *, batch_effects: list[str] | tuple[str, ...] | None = None) -> dict:
    import uuid
    from wary.graph import identity
    profile = owner.default_profile()
    cfg = owner.neo4j_settings()
    env = dict(
        os.environ,
        WARY_PROFILE=profile, WARY_GROUP_ID=group,
        WARY_LOCAL_NEO4J_URI=cfg['uri'], WARY_LOCAL_NEO4J_DATABASE=cfg['database'],
        WARY_LOCAL_GROUP=group,
        PYTHONIOENCODING='utf-8',
    )
    if not env.get('WARY_IDENTITY_REGISTRY') and identity.REGISTRY.is_dir():
        env['WARY_IDENTITY_REGISTRY'] = str(identity.REGISTRY.resolve())
    kwargs = dict(cwd=SUBPROCESS_CWD, env=env, capture_output=True, text=True,
                  encoding='utf-8', errors='replace')
    if os.name == 'nt':
        kwargs['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    resolved_path = Path(path).resolve()
    cmd = [str(GRAPHITI), str(Path(__file__).resolve().with_name('projector.py')), '--profile', profile, '--allow-load',
           '--relations', str(resolved_path)]
    effects_path = None
    clean_effects = list(dict.fromkeys(e.strip() for e in (batch_effects or ()) if isinstance(e, str) and e.strip()))
    if clean_effects:
        effects_path = resolved_path.with_name(f'.batch-effects-{os.getpid()}-{uuid.uuid4().hex[:8]}.json')
        write_json(effects_path, clean_effects)
        cmd.extend(['--batch-effects-file', str(effects_path)])
    try:
        done = subprocess.run(cmd, **kwargs)
    finally:
        if effects_path is not None:
            try:
                effects_path.unlink(missing_ok=True)
            except OSError:
                pass
    for line in reversed(done.stdout.splitlines()):
        if line.startswith('{'):
            result = json.loads(line)
            if isinstance(result.get('rows'), list) and (done.returncode == 0 or
                    (done.returncode == 2 and any(r.get('status') == 'HOLD' for r in result['rows']))):
                return result
    raise SystemExit(f'wary.graph.projector --relations failed or returned no effect receipt: {done.stderr[-2000:]}')


def _call_load_relations(path: Path, group: str, batch_effects: list[str]) -> dict:
    import inspect
    if batch_effects:
        target = getattr(load_relations, 'side_effect', None)
        inspect_fn = target if callable(target) else load_relations
        try:
            params = inspect.signature(inspect_fn).parameters
        except (TypeError, ValueError):
            params = {}
        if 'batch_effects' in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return load_relations(path, group, batch_effects=batch_effects)
    return load_relations(path, group)


def _effect_id_for_row(row: dict) -> str:
    """Deterministic effect_id matching projector.apply_relations' digest(canon(row))."""
    return hashlib.sha256(
        json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    ).hexdigest()


# Fail-closed: only explicit per-pair freshness/eligibility holds continue to unrelated pairs.
# Any infrastructure, Neo4j write/connection, registry-availability, or consumer-protocol error aborts the batch.
_PER_PAIR_HOLD_REASONS = frozenset({
    'endpoint_not_current_committed_and_valid',
    'replacement_target_already_invalid',
    'retraction_target_already_invalid',
    'existing_unreceipted_relation',
    'relation_time_order_invalid',
    'same_pinned_endpoint',
    'reviewed_logical_mismatch',
    'pinned_edge_not_unique',
    'endpoint_not_unique_or_missing',
    'endpoint_identity_changed',
    'endpoint_content_changed',
    'endpoint_not_in_reviewed_family',
    'family_membership_or_content_changed',
    'family_correspondence_invalid',
    'family_correspondence_witness_missing',
    'family_changed_during_snapshot',
    'registry_changed_or_alias_retargeted',
    'after_family_changed',
    'replay_after_image_changed',
})


def _apply_time_key(side_obj: dict | None) -> tuple[int, str]:
    from datetime import datetime, timezone
    raw = (side_obj or {}).get('valid_at')
    if not raw:
        return (1, '')
    try:
        dt = datetime.fromisoformat(str(raw).replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return (0, dt.isoformat())
    except ValueError:
        return (1, str(raw))


def _apply_sort_key(row: dict, applied_order: dict[str, int]) -> tuple:
    pair = row['pair']
    if pair in applied_order:
        return (0, applied_order[pair], (0, ''), 0, (0, ''), pair)
    return (
        1,
        0,
        _apply_time_key(row.get('newer_reviewed')),
        0 if row.get('relation') == 'refines' else 1,
        _apply_time_key(row.get('earlier_reviewed')),
        pair,
    )


def _one_result(result: dict, row: dict, statuses: tuple[str, ...]) -> dict:
    """Validate the consumer's one-effect response before recording success."""
    entries = result.get('rows') if isinstance(result, dict) else None
    if not isinstance(entries, list) or len(entries) != 1 or not isinstance(entries[0], dict):
        return dict(status='HOLD', reason='unexpected_consumer_result')
    entry = entries[0]
    if entry.get('index') != 0:
        return dict(status='HOLD', reason='unexpected_consumer_result')
    if entry.get('status') == 'HOLD':
        return dict(status='HOLD', reason=entry.get('reason') or 'consumer_hold')
    receipt = entry.get('receipt')
    if (entry.get('status') not in statuses or not isinstance(receipt, dict)
            or not isinstance(entry.get('effect_id'), str) or not entry['effect_id']
            or receipt.get('status') != 'APPLIED' or receipt.get('effect_id') != entry['effect_id']
            or receipt.get('reviewed_row') != row or not receipt.get('after_family')):
        return dict(status='HOLD', reason='unexpected_consumer_receipt')
    if entry['status'] in ('UNDONE', 'ALREADY_UNDONE'):
        undo_receipt = entry.get('undo_receipt')
        if (not isinstance(undo_receipt, dict) or undo_receipt.get('status') != 'UNDONE'
                or undo_receipt.get('undoes') != entry['effect_id']
                or undo_receipt.get('pins') != receipt.get('pins')
                or undo_receipt.get('before') != receipt.get('after')
                or undo_receipt.get('after') != receipt.get('before')):
            return dict(status='HOLD', reason='unexpected_undo_receipt')
    return entry


def _saved_receipt(was: dict | None) -> bool:
    if not isinstance(was, dict) or not isinstance(was.get('row'), dict):
        return False
    try:
        if was.get('digest') != row_digest(was['row']):
            return False
        return _one_result(dict(rows=[dict(index=0, status='ALREADY', effect_id=was.get('effect_id'),
                                           receipt=was.get('receipt'))]), was['row'], ('ALREADY',))['status'] == 'ALREADY'
    except (KeyError, TypeError):
        return False


def apply(run: Path, group: str, *, dry_run: bool = False) -> dict:
    """Write the reviewed whole replacements and pauses; repeat is a no-op (applied.json and apply_relations' own
    check). Graph application is checkpointed apart from the paid judgments, so a failed write repeats no call.
    When `dry_run=True`, writes zero state to `currency.json`, `applied.json`, or Neo4j."""
    from contextlib import nullcontext
    from wary.graph import records
    from wary.intake.process_lock import locked
    records.dev_group(group)  # the fence: a disposable group, or a durable one approved by name
    lock_ctx = nullcontext() if dry_run else locked(coverage_path(group).with_suffix('.lock'), timeout=30)
    with lock_ctx:
        return _apply_locked(run, group, dry_run=dry_run)


def _apply_locked(run: Path, group: str, *, dry_run: bool = False) -> dict:
    reviewed = read_json(run / 'reviewed.json')
    if reviewed is None:
        raise SystemExit(f'{run / "reviewed.json"} is missing: nothing is applied without a review')
    state = read_json(run / 'applied.json', dict(group=group, applied=[], loads=[]))
    if state['group'] != group:
        raise SystemExit(f"applied.json is for {state['group']}, not {group}")
    stale = edited_after_apply(reviewed, state)
    legacy = [p for p in state.get('applied', []) if not _saved_receipt((state.get('rows') or {}).get(p))]
    rows, kept = relation_rows(reviewed, set(legacy) | set(stale))
    holds = [dict(pair=p, reason='legacy_applied_receipt_missing_re_review_required') for p in legacy]
    holds += [dict(pair=p, reason='review_changed_after_apply') for p in stale]
    outcomes, completed = [], 0
    selected = read_json(run / 'pairs.json')
    if any(p.get('group') not in (None, group) for p in (selected, reviewed)):
        raise SystemExit('selection or review belongs to another group')
    if any(p.get('target_id') not in (None, owner.neo4j_target_id()) for p in (selected, reviewed, state)):
        raise SystemExit('selection, review or applied receipt belongs to another Neo4j target')
    ready_rows = []
    for row in rows:
        if not isinstance(row.get('earlier_family'), dict) or not isinstance(row.get('newer_family'), dict):
            holds.append(dict(
                pair=row['pair'],
                reason='missing_family_pins_restage_via_stage_pairs',
            ))
        else:
            ready_rows.append(row)
    applied_order = {p: idx for idx, p in enumerate(state.get('applied') or [])}
    rows = sorted(ready_rows, key=lambda r: _apply_sort_key(r, applied_order))
    if dry_run:
        dry_holds = list(holds)
        dry_holds.extend(dict(pair=item['id'], reason='review_held_or_incomplete') for item in kept
                         if item.get('decision') not in ('none', 'undone') or not item.get('reviewed_by'))
        saved_applied = set(state.get('applied') or ()) - set(legacy) - set(stale)
        dry_already = [r for r in rows if r['pair'] in saved_applied]
        dry_new = [r for r in rows if r['pair'] not in saved_applied]
        would_valid = saved_applied | {r['pair'] for r in dry_new}
        would_cover = covered_after(selected, reviewed, would_valid, {h['pair'] for h in dry_holds})
        return dict(status='dry_run', dry_run=True, applied=0, already_applied=len(dry_already),
                    would_apply=len(dry_new), would_cover=len(would_cover),
                    outcomes=[], holds=dry_holds, kept=len(kept), covered=0)
    state['target_id'] = owner.neo4j_target_id()
    covered = set(read_json(coverage_path(group), []))
    # Invalidate this selection's coverage before the first effect. A crash or
    # malformed response cannot leave its pending pairs falsely covered.
    write_json(coverage_path(group), sorted(covered - set(selected['new'])))
    # One effect per call: durable graph receipts permit safe replay if the local
    # checkpoint is interrupted. Seed candidate effect IDs from both saved receipts
    # and deterministic hashes of every row in this reviewed batch (each candidate is
    # strictly verified against live non-undone APPLIED Neo4j receipts inside projector)
    # so crash-recovery replay and shared-endpoint fan-in work cleanly without masking
    # systemic errors.
    already = 0
    excluded_saved = set(legacy) | set(stale)
    batch_effect_ids = []
    for pair_id in state.get('applied') or []:
        if pair_id in excluded_saved:
            continue
        entry = (state.get('rows') or {}).get(pair_id)
        if _saved_receipt(entry) and entry.get('effect_id') and entry['effect_id'] not in batch_effect_ids:
            batch_effect_ids.append(entry['effect_id'])
    for r in rows:
        eid = _effect_id_for_row(r)
        if eid not in batch_effect_ids:
            batch_effect_ids.append(eid)
    for index, row in enumerate(rows):
        path = run / f'apply-{sha(row)[:12]}.json'
        write_json(path, [row])
        row_eid = _effect_id_for_row(row)
        peer_batch_effects = [eid for eid in batch_effect_ids if eid != row_eid]
        result = _call_load_relations(path, group, peer_batch_effects)
        outcome = _one_result(result, row, ('APPLIED', 'ALREADY'))
        saved = state.get('rows', {}).get(row['pair'])
        if saved and outcome['status'] != 'HOLD' and (outcome['status'] != 'ALREADY' or
                outcome['receipt'] != saved['receipt']):
            outcome = dict(status='HOLD', reason='saved_effect_receipt_changed')
        outcomes.append(dict(pair=row['pair'], **outcome))
        if outcome['status'] == 'HOLD':
            holds.append(dict(pair=row['pair'], reason=outcome['reason']))
            if outcome['reason'] not in _PER_PAIR_HOLD_REASONS:
                holds.extend(dict(pair=r['pair'], reason='not_attempted_after_hold') for r in rows[index + 1:])
                break
            continue
        already += outcome['status'] == 'ALREADY'
        if saved:
            continue
        state['applied'].append(row['pair'])
        state.setdefault('rows', {})[row['pair']] = dict(digest=row_digest(row), row=row, file=path.name,
                                                        effect_id=outcome['effect_id'], receipt=outcome['receipt'])
        state.setdefault('loads', []).append(dict(file=path.name, result=result, at=time.time()))
        write_json(run / 'applied.json', state)
        if outcome['effect_id'] not in batch_effect_ids:
            batch_effect_ids.append(outcome['effect_id'])
        completed += outcome['status'] == 'APPLIED'
    valid = set(state['applied']) - set(legacy) - set(stale)
    holds.extend(dict(pair=item['id'], reason='review_held_or_incomplete') for item in kept
                 if item.get('decision') not in ('none', 'undone') or not item.get('reviewed_by'))
    newly = covered_after(selected, reviewed, valid, {h['pair'] for h in holds})
    write_json(coverage_path(group), sorted((covered - set(selected['new'])) | newly))
    status = 'held' if holds else 'applied' if completed else 'already_applied' if already else 'no_effect_requested'
    return dict(status=status, applied=completed, already_applied=already, outcomes=outcomes, holds=holds,
                kept=len(kept), covered=len(newly))


def covered_after(selected: dict, reviewed: dict, applied: set[str], held: set[str] | None = None) -> set[str]:
    """New records whose every pair has a reviewed decision other than hold. A held, unanswered or unordered pair
    leaves both of its records uncovered, so the case comes back at the next selection (its saved answer is reused)."""
    held = held or set()
    resolved = {i['id'] for i in reviewed['items'] if i['id'] not in held and i.get('reviewed_by') and
                (i.get('decision') == 'none' or (i.get('decision') in RELATIONS and i['id'] in applied))}
    pending = {}
    for p in selected['pairs'] + selected['unresolved']:
        ends = [p['earlier']['logical'], p['later']['logical']] if 'earlier' in p else [r['logical'] for r in p['records']]
        for logical in ends:
            pending.setdefault(logical, set()).add(p['id'])
    return {n for n in selected['new'] if pending.get(n, set()) <= resolved}


def undo(run: Path, group: str, pair: str, *, dry_run: bool = False) -> dict:
    from contextlib import nullcontext
    from wary.graph import records
    from wary.intake.process_lock import locked
    records.dev_group(group)
    lock_ctx = nullcontext() if dry_run else locked(coverage_path(group).with_suffix('.lock'), timeout=30)
    with lock_ctx:
        return _undo_locked(run, group, pair, dry_run=dry_run)


def _undo_locked(run: Path, group: str, pair: str, *, dry_run: bool = False) -> dict:
    reviewed = read_json(run / 'reviewed.json', dict(items=[]))
    item = next((i for i in reviewed['items'] if i['id'] == pair), None)
    state = read_json(run / 'applied.json')
    if not state or state.get('group') != group or state.get('target_id') not in (None, owner.neo4j_target_id()):
        return dict(status='HOLD', pair=pair, reason='applied_state_missing_or_for_different_target')
    replay = pair not in set(state['applied'])
    was = (state.get('undone' if replay else 'rows') or {}).get(pair)
    if replay and was is None:
        return dict(status='HOLD', pair=pair, reason='no_exact_applied_receipt_to_undo')
    if not _saved_receipt(was):
        return dict(status='HOLD', pair=pair, reason='legacy_applied_receipt_missing_re_review_required')
    original, receipt = was['row'], was['receipt']
    if receipt.get('reviewed_row') != original or receipt.get('effect_id') != was.get('effect_id'):
        return dict(status='HOLD', pair=pair, reason='saved_receipt_mismatch')
    if dry_run:
        return dict(status='dry_run', dry_run=True, pair=pair, relation=original['relation'], replay=replay)
    relation = original['relation']
    row = dict(original, undo=True, undo_reason=f'undo of currency pair {pair}', applied_receipt=receipt)
    path = run / f'undo-{pair}.json'
    write_json(path, [row])
    selected = read_json(run / 'pairs.json')
    covered = set(read_json(coverage_path(group), []))
    write_json(coverage_path(group), sorted(covered - set(selected['new'])))
    result = load_relations(path, group)
    outcome = _one_result(result, original, ('UNDONE', 'ALREADY_UNDONE'))
    if replay and outcome['status'] == 'ALREADY_UNDONE' and outcome['undo_receipt'] == was.get('undo_receipt'):
        write_json(coverage_path(group), sorted(covered))
        return dict(status=outcome['status'], result=result)
    if replay and outcome['status'] != 'HOLD':
        outcome = dict(status='HOLD', reason='saved_undo_receipt_changed')
    if outcome['status'] == 'HOLD':
        write_json(coverage_path(group), sorted(covered))
        return dict(pair=pair, **outcome)
    current = relation_row(item) if item and item.get('decision') in RELATIONS else None
    if current and row_digest(current) == was['digest']:
        # Undone as reviewed: it is not applied again. An edited review is left as edited, for apply to write.
        item.update(decision='undone', undone_from=relation, note=(item.get('note') or '') + ' [undone]')
        write_json(run / 'reviewed.json', reviewed)
    state['applied'] = [p for p in state['applied'] if p != pair]
    state.setdefault('undone', {})[pair] = dict(was, undo_receipt=outcome['undo_receipt'])
    state.get('rows', {}).pop(pair, None)
    state['loads'].append(dict(file=path.name, result=result, undo=pair, at=time.time()))
    write_json(run / 'applied.json', state)
    legacy = {p for p in state['applied'] if not _saved_receipt((state.get('rows') or {}).get(p))}
    stale = set(edited_after_apply(reviewed, state))
    valid = set(state['applied']) - legacy - stale
    write_json(coverage_path(group), sorted((covered - set(selected['new'])) |
                                           covered_after(selected, reviewed, valid, legacy | stale)))
    return dict(status=outcome['status'], result=result)


# --- graph read (Graphiti venv) -----------------------------------------------------------------------------------

def _part_of_ancestors(part_of_rows: list[dict], *, max_depth: int = 8) -> dict[str, list[str]]:
    """Expand current PART_OF parent links up to `max_depth` hops with cycle protection."""
    parents: dict[str, list[str]] = {}
    for row in part_of_rows:
        child, parent = row.get('child'), row.get('parent')
        if child and parent and child != parent:
            parents.setdefault(child, []).append(parent)
    cache: dict[str, list[str]] = {}

    def ancestors(node_uuid: str) -> list[str]:
        if node_uuid in cache:
            return cache[node_uuid]
        seen: list[str] = []
        visited = {node_uuid}
        frontier = list(parents.get(node_uuid, ()))
        for _ in range(max_depth):
            if not frontier:
                break
            nxt: list[str] = []
            for p in frontier:
                if p not in visited:
                    visited.add(p)
                    seen.append(p)
                    nxt.extend(parents.get(p, ()))
            frontier = nxt
        cache[node_uuid] = seen
        return seen

    return {child: ancestors(child) for child in parents}


def _fetch_episode_titles(driver, group: str, database: str, records: list) -> tuple[dict[str, str], dict[str, str]]:
    """Fetch non-empty conversation titles for referenced sources/episodes in one read-only Cypher query."""
    source_keys: set[str] = set()
    ep_uuids: set[str] = set()
    for r in records:
        src = r['source']
        if src:
            src_str = str(src)
            source_keys.add(sha(src_str))
            source_keys.add(src_str)
        raw_ev = r['evidence']
        if raw_ev:
            try:
                ev_list = json.loads(raw_ev) if isinstance(raw_ev, str) else raw_ev
            except (ValueError, TypeError):
                ev_list = []
            if isinstance(ev_list, list):
                for ev in ev_list:
                    if isinstance(ev, dict):
                        ep_id = ev.get('episode') or ev.get('episode_uuid')
                        if isinstance(ep_id, str) and ep_id.strip():
                            ep_uuids.add(ep_id.strip())
    if not source_keys and not ep_uuids:
        return {}, {}
    from wary.recall.node_reads import published_episode
    ep_rows = driver.execute_query(
        owner.schema_text(
            'MATCH (ep:Episodic {group_id: $g}) '
            'WHERE (ep.wary_source_ref IN $source_digests OR ep.uuid IN $episode_uuids) AND '
        )
        + published_episode('ep', '$g')
        + owner.schema_text(
            " AND ep.wary_screen_status = 'screen_passed' "
            'AND ep.wary_conversation_title IS NOT NULL '
            "AND trim(ep.wary_conversation_title) <> '' "
            'RETURN ep.uuid AS uuid, ep.wary_source_ref AS source_ref, '
            'ep.wary_conversation_title AS title '
            'ORDER BY CASE WHEN ep.valid_at IS NULL THEN 1 ELSE 0 END ASC, ep.valid_at DESC, ep.uuid ASC'
        ),
        g=group,
        source_digests=sorted(source_keys),
        episode_uuids=sorted(ep_uuids),
        database_=database,
        routing_='r',
    ).records
    title_by_episode: dict[str, str] = {}
    title_by_source: dict[str, str] = {}
    for row in ep_rows:
        title = _clean_conversation_title(row['title'])
        if not title:
            continue
        ep_uuid = row['uuid']
        if ep_uuid and ep_uuid not in title_by_episode:
            title_by_episode[ep_uuid] = title
        sref = row['source_ref']
        if sref and sref not in title_by_source:
            title_by_source[sref] = title
    return title_by_episode, title_by_source


def _resolve_conversation_title(
    source: str | None,
    evidence: list,
    title_by_episode: dict[str, str] | None,
    title_by_source: dict[str, str] | None,
) -> str:
    if title_by_episode:
        for ev in evidence or ():
            if isinstance(ev, dict):
                ep_id = ev.get('episode') or ev.get('episode_uuid')
                if ep_id and ep_id in title_by_episode:
                    return title_by_episode[ep_id]
    if title_by_source and source:
        src_str = str(source)
        found = title_by_source.get(sha(src_str)) or title_by_source.get(src_str)
        if found:
            return found
    return ''


def _row_from_record(
    r,
    project_map: dict[str, list[str]] | None = None,
    project_name_map: dict[str, str] | None = None,
    title_by_episode: dict[str, str] | None = None,
    title_by_source: dict[str, str] | None = None,
    name_key_to_uuid: dict[str, str] | None = None,
) -> dict:
    from wary.graph import records
    valid = r['valid_at']
    subj = r['subject']
    labels = r['labels'] or []
    projects = list(project_map.get(subj, ())) if project_map is not None else list(r.get('projects') or ())
    proj_keys = projects + ([subj] if 'Project' in labels else [])
    raw_project_names: list[str] = []
    for pname in (r['project_names'] or []):
        if pname and str(pname).strip():
            raw_project_names.append(str(pname))
            nk = records.name_key('Project', str(pname))
            if name_key_to_uuid and nk in name_key_to_uuid:
                proj_keys.append(name_key_to_uuid[nk])
            else:
                proj_keys.append(f'project_name:{nk}')
    if 'Project' in labels and r['subject_name']:
        raw_project_names.append(str(r['subject_name']))
    if project_name_map:
        for pid in projects:
            if pid in project_name_map:
                raw_project_names.append(project_name_map[pid])
    for pname in (r.get('part_of_project_names') or ()):
        if pname and str(pname).strip():
            raw_project_names.append(str(pname))
    evidence = json.loads(r['evidence'] or '[]')
    conv_title = _clean_conversation_title(r.get('conversation_title')) or _resolve_conversation_title(
        r['source'], evidence, title_by_episode, title_by_source,
    )
    return dict(
        uuid=r['uuid'], logical=r['logical'], record=r['record'], source=r['source'],
        revision=r['revision'], kind=r['kind'], fact=r['fact'],
        valid_at=valid.iso_format() if hasattr(valid, 'iso_format') else (str(valid) if valid else None),
        subject=subj, subject_name=r['subject_name'], actor_role=r['actor_role'],
        evidence=evidence, adoption=json.loads(r['adoption'] or '[]'),
        embedding=list(r['embedding']) if r['embedding'] else None,
        projects=list(dict.fromkeys(proj_keys)),
        project_names=_clean_project_names(raw_project_names),
        conversation_title=conv_title,
    )


def graph_rows(group: str, *, include_embeddings: bool = True, kinds: list[str] | tuple[str, ...] | None = None) -> list[dict]:
    """Current committed record-contract edges with their subject and project grouping. Read only."""
    from neo4j import GraphDatabase
    from wary.graph import records
    from wary.recall.supersession import suspended_by_exclusion_cypher
    cfg = owner.neo4j_settings()
    emb_expr = 'e.fact_embedding AS embedding' if include_embeddings else 'null AS embedding'
    kind_filter = 'AND e.name IN $kinds ' if kinds else ''
    suspended_filter = suspended_by_exclusion_cypher('e')
    driver = GraphDatabase.driver(cfg['uri'], auth=(cfg['user'], cfg['password']))
    try:
        got = driver.execute_query(
            owner.schema_text(
                'MATCH (s)-[e:RELATES_TO {group_id: $g, wary_committed: true}]->(t) WHERE e.wary_current = true '
                "AND e.wary_logical_id IS NOT NULL AND coalesce(e.wary_contract, '') STARTS WITH 'wary-record' "
                f'AND e.invalid_at IS NULL AND {suspended_filter} {kind_filter}'
                'RETURN e.uuid AS uuid, e.wary_logical_id AS logical, e.wary_record_id AS record, e.wary_source_ref AS source, '
                'e.wary_revision AS revision, e.name AS kind, e.fact AS fact, e.valid_at AS valid_at, t.uuid AS subject, '
                't.name AS subject_name, labels(t) AS labels, e.wary_actor_role AS actor_role, e.wary_evidence AS evidence, '
                f'e.wary_adoption AS adoption, {emb_expr}, e.project_names AS project_names '
                'ORDER BY e.uuid ASC'
            ),
            g=group, kinds=list(kinds) if kinds else None, database_=cfg['database'], routing_='r',
        ).records
        part_of_rows = driver.execute_query(
            owner.schema_text(
                'MATCH (a:Entity {group_id: $g})-[p:RELATES_TO {group_id: $g}]->(b:Entity {group_id: $g}) '
                'WHERE p.name = "PART_OF" AND coalesce(p.wary_current, true) = true AND p.invalid_at IS NULL '
                'RETURN a.uuid AS child, b.uuid AS parent, b.name AS parent_name, labels(b) AS parent_labels '
                'ORDER BY a.uuid ASC, b.uuid ASC'
            ),
            g=group, database_=cfg['database'], routing_='r',
        ).records
        title_by_episode, title_by_source = _fetch_episode_titles(driver, group, cfg['database'], got) if got else ({}, {})
    finally:
        driver.close()
    part_of_dicts = [dict(r) for r in part_of_rows]
    project_map = _part_of_ancestors(part_of_dicts)
    project_name_map: dict[str, str] = {}
    for row in part_of_dicts:
        if row.get('parent') and row.get('parent_name') and 'Project' in (row.get('parent_labels') or []):
            project_name_map.setdefault(row['parent'], str(row['parent_name']).strip())
    for r in got:
        if r['subject'] and r['subject_name'] and 'Project' in (r['labels'] or []):
            project_name_map.setdefault(r['subject'], str(r['subject_name']).strip())
    name_key_to_uuid: dict[str, str] = {}
    for pid, pname in sorted(project_name_map.items()):
        if pname:
            name_key_to_uuid.setdefault(records.name_key('Project', pname), pid)
    rows = [
        _row_from_record(
            r,
            project_map,
            project_name_map=project_name_map,
            title_by_episode=title_by_episode,
            title_by_source=title_by_source,
            name_key_to_uuid=name_key_to_uuid,
        )
        for r in got
    ]
    assert all(r['source'] for r in rows), owner.schema_text('a record edge without wary_source_ref')
    return rows


def graph_rows_by_ids(group: str, *, uuids: list[str] | None = None, record_ids: list[str] | None = None) -> list[dict]:
    """Indexed point lookup of current committed record edges by edge UUID and/or record ID. Read only."""
    wanted_uuids = sorted({str(u).strip() for u in (uuids or ()) if u and str(u).strip()})
    wanted_records = sorted({str(r).strip() for r in (record_ids or ()) if r and str(r).strip()})
    if not wanted_uuids and not wanted_records:
        return []
    from neo4j import GraphDatabase
    cfg = owner.neo4j_settings()
    clauses = []
    if wanted_uuids:
        clauses.append('e.uuid IN $uuids')
    if wanted_records:
        clauses.append('e.wary_record_id IN $record_ids')
    match_where = ' OR '.join(clauses)
    driver = GraphDatabase.driver(cfg['uri'], auth=(cfg['user'], cfg['password']))
    try:
        got = driver.execute_query(
            owner.schema_text(
                f'MATCH (s)-[e:RELATES_TO {{group_id: $g, wary_committed: true}}]->(t) WHERE ({match_where}) '
                "AND e.wary_current = true AND e.wary_logical_id IS NOT NULL "
                "AND coalesce(e.wary_contract, '') STARTS WITH 'wary-record' AND e.invalid_at IS NULL "
                'RETURN e.uuid AS uuid, e.wary_logical_id AS logical, e.wary_record_id AS record, e.wary_source_ref AS source, '
                'e.wary_revision AS revision, e.name AS kind, e.fact AS fact, e.valid_at AS valid_at, t.uuid AS subject, '
                't.name AS subject_name, labels(t) AS labels, e.wary_actor_role AS actor_role, e.wary_evidence AS evidence, '
                'e.wary_adoption AS adoption, null AS embedding, e.project_names AS project_names, '
                '[(t)-[p:RELATES_TO {group_id: $g}]->(proj:Project {group_id: $g}) '
                'WHERE p.name = "PART_OF" AND coalesce(p.wary_current, true) = true AND p.invalid_at IS NULL | proj.name] '
                'AS part_of_project_names '
                'ORDER BY e.uuid ASC'
            ),
            g=group, uuids=wanted_uuids, record_ids=wanted_records, database_=cfg['database'], routing_='r',
        ).records
        title_by_episode, title_by_source = _fetch_episode_titles(driver, group, cfg['database'], got) if got else ({}, {})
    finally:
        driver.close()
    rows = [
        _row_from_record(
            r,
            {},
            title_by_episode=title_by_episode,
            title_by_source=title_by_source,
        )
        for r in got
    ]
    assert all(r['source'] for r in rows), owner.schema_text('a record edge without wary_source_ref')
    return rows


def stage_reviewed_pairs(group: str, specs: list[dict], run: Path, *, reviewed_by: str) -> dict:
    """Pin explicit reviewed `(earlier, later)` pairs against live Neo4j + belief_prereview for guarded apply.

    Writes canonical `pairs.json` (with `new=[]` so targeted pairs never claim whole-graph coverage) and
    `reviewed.json` into `run`. Any missing endpoint, time-order defect, or belief_prereview hold is reported
    explicitly rather than bypassed.
    """
    from wary.graph.belief_prereview import selected_families

    if not isinstance(reviewed_by, str) or not reviewed_by.strip():
        raise ValueError('reviewed_by is required to stage reviewed currency relations')
    if not isinstance(specs, list) or not specs:
        raise ValueError('At least one reviewed relation spec is required')

    req_uuids, req_records = [], []
    for spec in specs:
        for side_key in ('earlier', 'later'):
            if u := spec.get(f'{side_key}_uuid'):
                req_uuids.append(str(u))
            if rec := spec.get(f'{side_key}_record'):
                req_records.append(str(rec))

    rows = graph_rows_by_ids(group, uuids=req_uuids, record_ids=req_records)
    by_uuid = {r['uuid']: r for r in rows}
    by_record = {r['record']: r for r in rows if r.get('record')}

    def resolve_side(spec: dict, side_key: str) -> dict | None:
        uid = spec.get(f'{side_key}_uuid')
        if uid and uid in by_uuid:
            return by_uuid[uid]
        rec = spec.get(f'{side_key}_record')
        if rec and rec in by_record:
            return by_record[rec]
        return None

    staged_pairs, holds = [], []
    sides_to_pin, subjects_to_pin = {}, {}
    seen_ids: set[str] = set()

    for idx, spec in enumerate(specs):
        decision = str(spec.get('relation') or spec.get('decision') or '').strip()
        if decision not in RELATIONS:
            holds.append(dict(index=idx, reason=f'unsupported_relation:{decision}'))
            continue
        changed = str(spec.get('changed') or '').strip()
        remains = str(spec.get('remains') or '').strip()
        if not changed or (decision == 'refines' and not remains):
            holds.append(dict(index=idx, reason='missing_changed_or_remains_account'))
            continue
        earlier = resolve_side(spec, 'earlier')
        later = resolve_side(spec, 'later')
        if earlier is None or later is None:
            holds.append(dict(index=idx, reason='endpoint_missing_or_already_invalidated',
                              earlier_found=earlier is not None, later_found=later is not None))
            continue
        if earlier['uuid'] == later['uuid'] or earlier['logical'] == later['logical']:
            holds.append(dict(index=idx, reason='same_endpoint_or_logical'))
            continue
        if not earlier.get('valid_at') or not later.get('valid_at') or when(earlier) >= when(later):
            holds.append(dict(index=idx, reason='invalid_or_reversed_evidence_time',
                              earlier_valid_at=earlier.get('valid_at'), later_valid_at=later.get('valid_at')))
            continue
        pid = pair_id(earlier, later)
        if pid in seen_ids:
            holds.append(dict(index=idx, pair=pid, reason='duplicate_pair_in_batch'))
            continue
        seen_ids.add(pid)
        e_side, l_side = side(earlier), side(later)
        sides_to_pin[earlier['uuid']] = e_side
        sides_to_pin[later['uuid']] = l_side
        subjects_to_pin[earlier['uuid']] = earlier['subject']
        subjects_to_pin[later['uuid']] = later['subject']
        routes = list(spec.get('routes') or (['shared_subject'] if earlier['subject'] == later['subject'] else ['reviewed_explicit']))
        staged_pairs.append(dict(
            id=pid, routes=routes, earlier=e_side, later=l_side,
            decision=decision, changed=changed, remains=remains,
            note=str(spec.get('note') or '').strip(),
        ))

    pins = asyncio.run(selected_families(group, sides_to_pin, subjects_to_pin)) if sides_to_pin else {}
    pairs_out, items_out = [], []
    for entry in staged_pairs:
        e_pin = pins.get(entry['earlier']['uuid'], {})
        l_pin = pins.get(entry['later']['uuid'], {})
        missing = {}
        if 'family' not in e_pin:
            missing['earlier'] = e_pin.get('hold', 'earlier_family_missing')
        if 'family' not in l_pin:
            missing['later'] = l_pin.get('hold', 'later_family_missing')
        pair_row = dict(id=entry['id'], routes=entry['routes'], earlier=entry['earlier'], later=entry['later'])
        pairs_out.append(pair_row)
        if missing:
            holds.append(dict(pair=entry['id'], reason='belief_prereview_hold', family_holds=missing))
            items_out.append(dict(
                id=entry['id'], group='held', probability=None, routes=entry['routes'],
                earlier=entry['earlier'], later=entry['later'], proposed='hold',
                decision='hold', reviewed_by=reviewed_by.strip(), note=entry['note'],
                family_holds=missing,
            ))
            continue
        items_out.append(dict(
            id=entry['id'], group='yes', probability=1.0, routes=entry['routes'],
            earlier=entry['earlier'], later=entry['later'], proposed=entry['decision'],
            decision=entry['decision'], reviewed_by=reviewed_by.strip(),
            changed=entry['changed'], remains=entry['remains'], note=entry['note'],
            family_holds={}, earlier_family=e_pin['family'], later_family=l_pin['family'],
        ))

    run = Path(run).resolve()
    run.mkdir(parents=True, exist_ok=True)
    target_id = owner.neo4j_target_id()
    write_json(run / 'pairs.json', dict(
        group=group, target_id=target_id, judge_version=JUDGE,
        new=[], eligible=len(rows), pairs=pairs_out, unresolved=[],
        subjects=subjects_to_pin, routes={}, selected_at=time.time(),
    ))
    write_json(run / 'reviewed.json', dict(
        version=JUDGE, group=group, target_id=target_id,
        threshold=0.5, items=items_out, unresolved=[],
    ))
    ready_ids = [i['id'] for i in items_out if i.get('decision') in RELATIONS]
    return dict(
        status='held' if holds else 'ready',
        run=str(run),
        ready=len(ready_ids),
        held=len(holds),
        pairs=ready_ids,
        holds=holds,
    )


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('step', choices=['select', 'judge', 'review', 'stage-pairs', 'apply', 'undo', 'baseline'])
    ap.add_argument('--group')
    ap.add_argument('--run', type=Path, required=True)
    ap.add_argument('--embedding-k', type=int, default=0)
    ap.add_argument('--group-k', type=int, default=0, help='within each subject/project/increment group, the nearest K per new record (0: all)')
    ap.add_argument('--fallback-ungrouped-only', action='store_true', help='embedding fallback only for records with no project')
    ap.add_argument('--since', help='only treat uncovered records at or after this ISO date/timestamp as new seeds')
    ap.add_argument('--subject', help='limit selection to one subject UUID or case-insensitive subject name')
    ap.add_argument('--max-pairs', type=int, help='cap selected pairs to N with route-priority and per-subject fairness (never marks truncated records covered)')
    ap.add_argument('--dry-run', action='store_true', help='preview without mutating currency.json, run state, or Neo4j')
    ap.add_argument('--debug-scored', action='store_true', help='retain unkept embedding fallback tail near[embedding_k:] in pairs.json')
    ap.add_argument('--include-project-state', action='store_true', help='opt in to include PROJECT_STATE alongside default FOLLOWED kinds')
    ap.add_argument('--include-state-events', action='store_true', help='opt in to include STATE_EVENT records alongside default FOLLOWED kinds')
    ap.add_argument('--dollars', type=float)
    ap.add_argument('--calls', type=int)
    ap.add_argument('--show-inputs', action='store_true',
                    help='preview rendered judge question and first --limit pair cards without model calls or state writes')
    ap.add_argument('--limit', type=int, default=10,
                    help='maximum pair cards printed by `judge --show-inputs` (default: 10)')
    ap.add_argument('--model', default=MODEL, help='predicate judge model (configured cloud or local model ID)')
    ap.add_argument('--max-tokens', type=int, help='override structured output token cap (defaults to 2048 local / 512 cloud)')
    ap.add_argument('--reasoning-effort', choices=list(VALID_REASONING_EFFORTS),
                    help='optional reasoning effort passed to structured/local chat endpoints')
    ap.add_argument('--threshold', type=float, default=0.5)
    ap.add_argument('--pin-all', action='store_true', help='pin belief families for all pairs during review (not just positive verdicts)')
    ap.add_argument('--pair')
    ap.add_argument('--spec', type=Path, help='JSON list of reviewed pair specs for stage-pairs')
    ap.add_argument('--reviewed-by', help='reviewer identity for stage-pairs')
    a = ap.parse_args(argv)
    if a.dry_run and a.step not in ('select', 'apply', 'undo', 'baseline'):
        ap.error('--dry-run is supported only for select, apply, undo, and baseline')
    if a.show_inputs and a.step != 'judge':
        ap.error('--show-inputs is supported only for judge')
    if a.limit is not None and a.limit < 1:
        ap.error('--limit must be a positive integer')
    if a.model:
        set_model(a.model)
    if a.max_tokens is not None and a.max_tokens < 1:
        ap.error('--max-tokens must be a positive integer')
    if a.max_pairs is not None and a.max_pairs < 1:
        ap.error('--max-pairs must be a positive integer')
    run = a.run.resolve()
    if not a.dry_run and not a.show_inputs:
        run.mkdir(parents=True, exist_ok=True)
    if a.step in ('select', 'stage-pairs', 'apply', 'undo', 'baseline') and not a.group:
        ap.error('--group is required')
    extra_kinds: list[str] = []
    if a.include_project_state:
        extra_kinds.append('PROJECT_STATE')
    if a.include_state_events:
        extra_kinds.append('STATE_EVENT')
    selected_kinds = (*FOLLOWED, *extra_kinds) if extra_kinds else FOLLOWED
    if a.step == 'select':
        rows = graph_rows(
            a.group,
            include_embeddings=bool(a.embedding_k or a.group_k or MEGA_PROJECT_SIZE > 0),
            kinds=list(selected_kinds),
        )
        out = select(
            rows,
            set(read_json(coverage_path(a.group), [])),
            a.embedding_k,
            a.group_k,
            a.fallback_ungrouped_only,
            since=a.since,
            subject=a.subject,
            max_pairs=a.max_pairs,
            debug_scored=a.debug_scored,
            kinds=selected_kinds,
        )
        out = dict(out, group=a.group, target_id=owner.neo4j_target_id(), judge_version=JUDGE, records=len(rows), selected_at=time.time())
        endpoints = {p[s]['uuid'] for p in out['pairs'] for s in ('earlier', 'later')}
        out['subjects'] = {r['uuid']: r['subject'] for r in rows if r['uuid'] in endpoints}
        if not a.dry_run:
            write_json(run / 'pairs.json', out)
        summary = dict(currency='selected', new=len(out['new']), eligible=out['eligible'], pairs=len(out['pairs']),
                       unresolved=len(out['unresolved']), routes=out['routes'],
                       project_omitted_total=out['project_omitted_total'],
                       mega_project_filtered=out['mega_project_filtered'])
        if a.dry_run:
            summary['dry_run'] = True
        if 'truncated_pairs' in out:
            summary['truncated_pairs'] = out['truncated_pairs']
        print(json.dumps(summary))
    elif a.step == 'stage-pairs':
        if not a.spec or not a.reviewed_by:
            ap.error('stage-pairs requires --spec and --reviewed-by')
        specs = json.loads(a.spec.read_text(encoding='utf-8'))
        result = stage_reviewed_pairs(a.group, specs, run, reviewed_by=a.reviewed_by)
        print(json.dumps(dict(currency='staged', **result)))
        return 2 if result['status'] == 'held' else 0
    elif a.step == 'judge':
        if a.show_inputs:
            print(json.dumps(preview_inputs(run, limit=a.limit), indent=2, ensure_ascii=True))
            return 0
        if a.dollars is None or a.calls is None:
            ap.error('judge needs an explicit --dollars and --calls cap')
        print(json.dumps(dict(currency='judged', **judge(
            run, a.dollars, a.calls, max_tokens=a.max_tokens, reasoning_effort=a.reasoning_effort,
        ))))
    elif a.step == 'review':
        selected = read_json(run / 'pairs.json') or {}
        if a.group and selected.get('group') and a.group != selected['group']:
            raise SystemExit(f"selection belongs to group {selected['group']}, not {a.group}")
        result = review(run, a.threshold, pin_all=a.pin_all)
        review_group = a.group or selected.get('group')
        if review_group:
            publish_review_pointer(run, review_group, result, target_id=selected.get('target_id'))
        print(json.dumps(dict(currency='review', **result)))
        return 2 if result['missing_families'] else 0
    elif a.step == 'apply':
        result = apply(run, a.group, dry_run=a.dry_run)
        print(json.dumps(dict(currency='apply', **result)))
        return 2 if result['status'] == 'held' else 0
    elif a.step == 'undo':
        result = undo(run, a.group, a.pair, dry_run=a.dry_run)
        print(json.dumps(dict(currency='undo', **result)))
        return 2 if result['status'] == 'HOLD' else 0
    elif a.step == 'baseline':
        rows = graph_rows(a.group, include_embeddings=False, kinds=list(selected_kinds))
        covered = sorted(set(read_json(coverage_path(a.group), [])) | {r['logical'] for r in rows})
        if not a.dry_run:
            write_json(coverage_path(a.group), covered)
            write_json(run / 'baseline.json', dict(group=a.group, covered=len(covered), at=time.time(),
                                                   note='marked covered without judging: the prior state of this group'))
        summary = dict(currency='baseline', covered=len(covered))
        if a.dry_run:
            summary['dry_run'] = True
        print(json.dumps(summary))
    return 0


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure') and (getattr(sys.stdout, 'encoding', '') or '').lower().replace('_', '').replace('-', '') != 'utf8':
        sys.stdout.reconfigure(encoding='utf-8', errors=getattr(sys.stdout, 'errors', None))
    raise SystemExit(main())
