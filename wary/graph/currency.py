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
# Kinds an agent follows; the question means nothing for a status report, a question or an unanswered proposal.
FOLLOWED = ('DECISION', 'CORRECTION', 'REQUIREMENT', 'PREFERENCE', 'PRINCIPLE', 'COMMITMENT')
FAILURES_IN_A_ROW = 3


def sha(value) -> str:
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.tmp')
    temp.write_text(json.dumps(value, indent=1, ensure_ascii=False, default=str), encoding='utf-8')
    temp.replace(path)


def read_json(path: Path, default=None):
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else default


def coverage_path(group: str) -> Path:
    from wary.graph import records
    return records.record_path(group).with_name('currency.json')


# --- selection (pure) ---------------------------------------------------------------------------------------------

def content_hash(r: dict) -> str:
    """What the judge's card is built from; a saved answer is reused only while this is unchanged."""
    return sha(dict(kind=r['kind'], fact=r['fact'], valid_at=r.get('valid_at'), actor_role=r.get('actor_role'),
                    evidence=r.get('evidence'), adoption=r.get('adoption')))


def pair_id(a: dict, b: dict) -> str:
    return sha('\x1f'.join(sorted((a['logical'], b['logical']))))[:16]


def select(rows: list[dict], covered: set[str], embedding_k: int = 0, group_k: int = 0,
           fallback_ungrouped_only: bool = False) -> dict:
    """Pairs among current records. rows: one per current committed record edge: logical, uuid, record, source, revision,
    kind, fact, valid_at (ISO or None), subject (target node uuid), subject_name, subject_label, projects (Project node
    uuids its subject is PART_OF, or itself when it is a Project), actor_role, evidence, adoption, embedding (or None).
    New records are those not in `covered`. Returns pairs (earlier/later by evidence time), unresolved pairs (equal or
    missing times), the embedding fallback's candidates with their scores, and counts."""
    eligible = [r for r in rows if r['kind'] in FOLLOWED]
    new = [r for r in eligible if r['logical'] not in covered]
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

    by_subject, by_project = {}, {}
    for r in eligible:
        by_subject.setdefault(r['subject'], []).append(r)
        for p in r.get('projects') or []:
            by_project.setdefault(p, []).append(r)

    sim_table, sim_is_np = [], False
    new_pos: dict[int, int] = {}
    elig_pos: dict[int, int] = {}
    if group_k or embedding_k > 0:
        new_emb = [r for r in new if r.get('embedding')]
        elig_emb = [r for r in eligible if r.get('embedding')]
        if new_emb and elig_emb:
            new_pos = {id(r): i for i, r in enumerate(new_emb)}
            elig_pos = {id(r): j for j, r in enumerate(elig_emb)}
            sim_table, sim_is_np = cosine_matrix(
                [r['embedding'] for r in new_emb],
                [r['embedding'] for r in elig_emb],
            )

    def pair_cosine(n: dict, o: dict) -> float:
        i = new_pos.get(id(n))
        j = elig_pos.get(id(o))
        if i is not None and j is not None:
            return float(sim_table[i, j]) if sim_is_np else sim_table[i][j]
        return cosine(n['embedding'], o['embedding'])

    def gated(n, mates, route):
        """Pair n with the group the graph gives it: every mate, or with group_k the nearest group_k by stored
        embedding, every omitted mate listed with its rank and score (step E: one undertaking held 38 x 37 pairs, one
        grown chat 11 x 82)."""
        if not (group_k and n.get('embedding')):
            for o in mates:
                add(n, o, route)
            return
        scored_mates = [(pair_cosine(n, o) if o.get('embedding') else None, o) for o in mates]
        scored_mates.sort(key=lambda item: -item[0] if item[0] is not None else 1)
        for rank, (score, o) in enumerate(scored_mates):
            if rank < group_k:
                add(n, o, route)
            else:
                project_omitted.append(dict(pair=pair_id(n, o), new=n['logical'], other=o['logical'], route=route,
                                            rank=rank + 1, cosine=round(score, 4) if score is not None else None))

    for n in new:
        # a grown conversation: new records against its prior ones
        gated(n, [o for o in eligible if o['source'] == n['source'] and o['revision'] != n['revision']], 'increment')
        for o in by_subject.get(n['subject'], []):
            if o['source'] != n['source']:
                add(n, o, 'shared_subject')
        gated(n, list({o['logical']: o for p in n.get('projects') or [] for o in by_project.get(p, [])
                       if o['source'] != n['source']}.values()), 'project')
    project_omitted = [x for x in project_omitted if x['pair'] not in found]
    scored = []
    if embedding_k > 0:
        # The stored-embedding fallback: each new record's nearest records from other conversations not already paired,
        # top k by cosine. The limit is explicit and every candidate it adds is listed with its score.
        # Step E: only for a record the graph cannot group (no project above its subject); a grouped record's
        # candidates come from its group (group_k ranks inside it).
        for n in new:
            if not n.get('embedding') or (fallback_ungrouped_only and n.get('projects')):
                continue
            near = sorted(((pair_cosine(n, o), o) for o in eligible
                           if o['source'] != n['source'] and o.get('embedding') and pair_id(n, o) not in found),
                          key=lambda x: -x[0])
            for score, o in near[:embedding_k]:
                add(n, o, 'embedding')
                scored.append(dict(pair=pair_id(n, o), new=n['logical'], other=o['logical'], cosine=round(score, 4)))
            scored += [dict(pair=pair_id(n, o), new=n['logical'], other=o['logical'], cosine=round(s, 4), omitted=True)
                       for s, o in near[embedding_k:]]
    pairs, unresolved = [], []
    for entry in found.values():
        a, b = entry['a'], entry['b']
        if not a.get('valid_at') or not b.get('valid_at') or when(a) == when(b):
            unresolved.append(dict(id=entry['id'], routes=entry['routes'], records=[side(a), side(b)],
                                   why='equal or missing evidence times: no order is invented'))
            continue
        earlier, later = (a, b) if when(a) < when(b) else (b, a)
        pairs.append(dict(id=entry['id'], routes=sorted(entry['routes']), earlier=side(earlier), later=side(later)))
    pairs.sort(key=lambda p: (when(p['later']), when(p['earlier']), p['id']))
    routes = {}
    for p in pairs + unresolved:
        for route in p['routes']:
            routes[route] = routes.get(route, 0) + 1
    return dict(new=[r['logical'] for r in new], eligible=len(eligible), pairs=pairs, unresolved=unresolved,
                embedding=scored, embedding_k=embedding_k, group_k=group_k, project_omitted=project_omitted,
                fallback_ungrouped_only=fallback_ungrouped_only,
                routes=routes)


def when(r: dict):
    from datetime import datetime
    return datetime.fromisoformat(str(r['valid_at']).replace('Z', '+00:00'))


def side(r: dict) -> dict:
    return dict(logical=r['logical'], uuid=r['uuid'], record=r.get('record'), source=r['source'], revision=r['revision'],
                kind=r['kind'], fact=r['fact'], valid_at=r.get('valid_at'), subject=r.get('subject_name'),
                actor_role=r.get('actor_role'), evidence=r.get('evidence') or [], adoption=r.get('adoption') or [],
                content=content_hash(r))


def cosine(a, b) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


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


def request(text: str) -> dict:
    return dict(model=MODEL, input=text,
                questions=[dict(type='predicate', name=PREDICATE, instructions=_rendered_question())])


# --- judge --------------------------------------------------------------------------------------------------------

def structured_request(body: dict) -> dict:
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
    return dict(
        model=active_model,
        instructions=instructions,
        input=body['input'],
        max_output_tokens=STRUCTURED_OUTPUT_TOKENS,
        store=False,
        text={'format': {'type': 'json_schema', 'name': 'currency_verdict', 'schema': schema, 'strict': True}},
    )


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
    import urllib.request
    url = api_billing.provider_api_url(route).rstrip('/') + '/decisions'
    credential = api_billing.inference_credential(key, provider=route, url=url)
    req = urllib.request.Request(url, data=json.dumps(body).encode('utf-8'),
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
    return api_billing.ceiling(api_billing.input_chars(shaped), STRUCTURED_OUTPUT_TOKENS,
                               CHARS_PER_TOKEN, model=active_model)


def judge(run: Path, cap_dollars: float, cap_calls: int, dispatch=None, client=None) -> dict:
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
    answers, held, failures, stopped = [], [], 0, None
    for pair in selected['pairs']:
        text, why = card(pair)
        if why:
            held.append(dict(id=pair['id'], why=why))
            continue
        body = request(text)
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
        (calls / f'{digest[:24]}.sent').write_text(json.dumps(dict(pair=pair['id'], receipt_id=rid, at=time.time())), encoding='utf-8')
        start, status = time.perf_counter(), 'FINISHED'
        try:
            data = dispatch(body)
        except Exception as e:  # noqa: BLE001 - kept with the call and reported
            data, status = dict(error=f'{type(e).__name__}: {e}'[:1000]), 'FAILED'
            body_text = getattr(e, 'read', None)
            if callable(body_text):
                data['body'] = body_text().decode('utf-8', 'replace')[:2000]
        seconds = time.perf_counter() - start
        served_model = model_receipts.served_model_from_response(data) if isinstance(data, dict) else None
        mismatch = model_receipts.check_served_model(MODEL, served_model, local=is_local, stage='currency_judge')
        paid = dollars(data.get('usage')) if data.get('usage') else (0.0 if 'HTTP Error' in data.get('error', '') else cost)
        entry = dict(pair=pair['id'], version=JUDGE, request=body, response=data, seconds=round(seconds, 2),
                     dollars=paid, receipt_id=rid, served_model=served_model, model_mismatch=mismatch, status=status,
                     inputs=dict(earlier=pair['earlier']['content'], later=pair['later']['content']))
        write_json(saved, entry)  # response first
        with ledger.open('a', encoding='utf-8') as f:
            f.write(json.dumps(dict(at=time.time(), pair=pair['id'], model=MODEL, served_model=served_model,
                                    model_mismatch=mismatch, dollars=paid, usage=data.get('usage'),
                                    receipt_id=rid, status=status)) + '\n')
        spent, made = spent + paid, made + 1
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
            metadata=dict(version=JUDGE, pair=pair['id'], seconds=round(seconds, 2)),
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

def review(run: Path, threshold: float = 0.5) -> dict:
    """Cards grouped by answer, with verdict/probability and proposed effect, for owner review. Every pair appears:
    answered yes, answered no, held (no card), unanswered, and unresolved order. Categorical verdicts propose `refines`
    or `replaces` as a starting point; a pause (`suspends`), hold, or final decision always stays the reviewer's call."""
    selected = read_json(run / 'pairs.json')
    judged = {a['id']: a for a in (read_json(run / 'judged.json') or {}).get('answered', [])}
    if selected.get('target_id') and selected['target_id'] != owner.neo4j_target_id():
        raise SystemExit('selection belongs to a different Neo4j target')
    held = {h['id']: h['why'] for h in (read_json(run / 'judged.json') or {}).get('held', [])}
    sides = {side['uuid']: side for pair in selected['pairs'] for side in (pair['earlier'], pair['later'])}
    pins = {}
    if sides and selected.get('group') and selected.get('subjects'):
        from wary.graph.belief_prereview import selected_families
        pins = asyncio.run(selected_families(selected['group'], sides, selected['subjects']))
    items = []
    for p in selected['pairs']:
        a = judged.get(p['id'])
        prob = a and a.get('probability')
        verdict = a and a.get('verdict')
        reason = a and a.get('reason')
        if p['id'] in held:
            group = 'held'
        elif a is None or (verdict is None and prob is None):
            group = 'unanswered'
        elif verdict in VERDICTS:
            group = 'yes' if verdict != 'compatible_or_unrelated' else 'no'
        else:
            group = 'yes' if prob >= threshold else 'no'
        families, missing = {}, {}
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
        if group == 'yes':
            proposed = VERDICT_PROPOSED.get(verdict, 'replaces') if verdict in VERDICTS else 'replaces'
        elif group == 'no':
            proposed = 'none'
        else:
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
             'later record changed); refines also needs `remains` (what in the earlier record still applies).', '']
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


def load_relations(path: Path, group: str) -> dict:
    profile = owner.default_profile()
    cfg = owner.neo4j_settings()
    env = dict(
        os.environ,
        WARY_PROFILE=profile, WARY_GROUP_ID=group,
        WARY_LOCAL_NEO4J_URI=cfg['uri'], WARY_LOCAL_NEO4J_DATABASE=cfg['database'],
        WARY_LOCAL_GROUP=group,
        PYTHONIOENCODING='utf-8',
    )
    done = subprocess.run([str(GRAPHITI), str(Path(__file__).resolve().with_name('projector.py')), '--profile', profile, '--allow-load',
                           '--relations', str(path)], cwd=SUBPROCESS_CWD, env=env, capture_output=True, text=True,
                          encoding='utf-8', errors='replace')
    for line in reversed(done.stdout.splitlines()):
        if line.startswith('{'):
            result = json.loads(line)
            if isinstance(result.get('rows'), list) and (done.returncode == 0 or
                    (done.returncode == 2 and any(r.get('status') == 'HOLD' for r in result['rows']))):
                return result
    raise SystemExit(f'wary.graph.projector --relations failed or returned no effect receipt: {done.stderr[-2000:]}')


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


def apply(run: Path, group: str) -> dict:
    """Write the reviewed whole replacements and pauses; repeat is a no-op (applied.json and apply_relations' own
    check). Graph application is checkpointed apart from the paid judgments, so a failed write repeats no call."""
    from wary.graph import records
    records.dev_group(group)  # the fence: a disposable group, or a durable one approved by name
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
    state['target_id'] = owner.neo4j_target_id()
    covered = set(read_json(coverage_path(group), []))
    # Invalidate this selection's coverage before the first effect. A crash or
    # malformed response cannot leave its pending pairs falsely covered.
    write_json(coverage_path(group), sorted(covered - set(selected['new'])))
    # One effect per call: durable graph receipts permit safe replay if the local
    # checkpoint is interrupted. Never mark the rest of a partial batch applied.
    already = 0
    for index, row in enumerate(rows):
        path = run / f'apply-{sha(row)[:12]}.json'
        write_json(path, [row])
        result = load_relations(path, group)
        outcome = _one_result(result, row, ('APPLIED', 'ALREADY'))
        saved = state.get('rows', {}).get(row['pair'])
        if saved and outcome['status'] != 'HOLD' and (outcome['status'] != 'ALREADY' or
                outcome['receipt'] != saved['receipt']):
            outcome = dict(status='HOLD', reason='saved_effect_receipt_changed')
        outcomes.append(dict(pair=row['pair'], **outcome))
        if outcome['status'] == 'HOLD':
            holds.append(dict(pair=row['pair'], reason=outcome['reason']))
            holds.extend(dict(pair=r['pair'], reason='not_attempted_after_hold') for r in rows[index + 1:])
            break
        already += outcome['status'] == 'ALREADY'
        if saved:
            continue
        state['applied'].append(row['pair'])
        state.setdefault('rows', {})[row['pair']] = dict(digest=row_digest(row), row=row, file=path.name,
                                                        effect_id=outcome['effect_id'], receipt=outcome['receipt'])
        state.setdefault('loads', []).append(dict(file=path.name, result=result, at=time.time()))
        write_json(run / 'applied.json', state)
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


def undo(run: Path, group: str, pair: str) -> dict:
    from wary.graph import records
    records.dev_group(group)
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

def graph_rows(group: str) -> list[dict]:
    """Current committed record-contract edges with their subject and project grouping. Read only."""
    from neo4j import GraphDatabase
    cfg = owner.neo4j_settings()
    driver = GraphDatabase.driver(cfg['uri'], auth=(cfg['user'], cfg['password']))
    try:
        got = driver.execute_query(
            owner.schema_text('MATCH (s)-[e:RELATES_TO {group_id: $g, wary_committed: true}]->(t) WHERE e.wary_current = true '
            "AND e.wary_logical_id IS NOT NULL AND coalesce(e.wary_contract, '') STARTS WITH 'wary-record' "
            "AND e.invalid_at IS NULL "
            # Every project above the subject: a subject's project, and the projects that one is part of
            # (project_assign.py write-projects), so subprojects of one undertaking meet. Each link current
            # (audit.CURRENT_PART_OF).
            'OPTIONAL MATCH (t)-[ps:RELATES_TO*1..8]->(proj:Entity) WHERE all(p IN ps WHERE p.name = "PART_OF" '
            'AND p.group_id = $g AND coalesce(p.wary_current, true) = true AND p.invalid_at IS NULL) '
            'RETURN e.uuid AS uuid, e.wary_logical_id AS logical, e.wary_record_id AS record, e.wary_source_ref AS source, '
            'e.wary_revision AS revision, e.name AS kind, e.fact AS fact, e.valid_at AS valid_at, t.uuid AS subject, '
            't.name AS subject_name, labels(t) AS labels, e.wary_actor_role AS actor_role, e.wary_evidence AS evidence, '
            'e.wary_adoption AS adoption, e.fact_embedding AS embedding, e.project_names AS project_names, '
            'collect(DISTINCT proj.uuid) AS projects'),
            g=group, database_=cfg['database'], routing_='r').records
    finally:
        driver.close()
    from wary.graph import records
    rows = []
    for r in got:
        valid = r['valid_at']
        proj_keys = list(r['projects']) + ([r['subject']] if 'Project' in (r['labels'] or []) else [])
        for pname in (r['project_names'] or []):
            if pname and str(pname).strip():
                proj_keys.append(f"project_name:{records.name_key('Project', str(pname))}")
        rows.append(dict(uuid=r['uuid'], logical=r['logical'], record=r['record'], source=r['source'],
                         revision=r['revision'], kind=r['kind'], fact=r['fact'],
                         valid_at=valid.iso_format() if hasattr(valid, 'iso_format') else (str(valid) if valid else None),
                         subject=r['subject'], subject_name=r['subject_name'], actor_role=r['actor_role'],
                         evidence=json.loads(r['evidence'] or '[]'), adoption=json.loads(r['adoption'] or '[]'),
                         embedding=list(r['embedding']) if r['embedding'] else None,
                         projects=list(dict.fromkeys(proj_keys))))
    assert all(r['source'] for r in rows), owner.schema_text('a record edge without wary_source_ref')
    return rows


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('step', choices=['select', 'judge', 'review', 'apply', 'undo', 'baseline'])
    ap.add_argument('--group')
    ap.add_argument('--run', type=Path, required=True)
    ap.add_argument('--embedding-k', type=int, default=0)
    ap.add_argument('--group-k', type=int, default=0, help='within a project group, the nearest K per new record (0: all)')
    ap.add_argument('--fallback-ungrouped-only', action='store_true', help='embedding fallback only for records with no project')
    ap.add_argument('--dollars', type=float)
    ap.add_argument('--calls', type=int)
    ap.add_argument('--model', default=MODEL, help='predicate judge model (configured cloud or local model ID)')
    ap.add_argument('--threshold', type=float, default=0.5)
    ap.add_argument('--pair')
    a = ap.parse_args(argv)
    if a.model:
        set_model(a.model)
    run = a.run.resolve()
    run.mkdir(parents=True, exist_ok=True)
    if a.step in ('select', 'apply', 'undo', 'baseline') and not a.group:
        ap.error('--group is required')
    if a.step == 'select':
        rows = graph_rows(a.group)
        out = select(rows, set(read_json(coverage_path(a.group), [])), a.embedding_k, a.group_k, a.fallback_ungrouped_only)
        out = dict(out, group=a.group, target_id=owner.neo4j_target_id(), judge_version=JUDGE, records=len(rows), selected_at=time.time())
        endpoints = {p[s]['uuid'] for p in out['pairs'] for s in ('earlier', 'later')}
        out['subjects'] = {r['uuid']: r['subject'] for r in rows if r['uuid'] in endpoints}
        write_json(run / 'pairs.json', out)
        print(json.dumps(dict(currency='selected', new=len(out['new']), eligible=out['eligible'], pairs=len(out['pairs']),
                              unresolved=len(out['unresolved']), routes=out['routes'])))
    elif a.step == 'judge':
        if a.dollars is None or a.calls is None:
            ap.error('judge needs an explicit --dollars and --calls cap')
        print(json.dumps(dict(currency='judged', **judge(run, a.dollars, a.calls))))
    elif a.step == 'review':
        result = review(run, a.threshold)
        print(json.dumps(dict(currency='review', **result)))
        return 2 if result['missing_families'] else 0
    elif a.step == 'apply':
        result = apply(run, a.group)
        print(json.dumps(dict(currency='apply', **result)))
        return 2 if result['status'] == 'held' else 0
    elif a.step == 'undo':
        result = undo(run, a.group, a.pair)
        print(json.dumps(dict(currency='undo', **result)))
        return 2 if result['status'] == 'HOLD' else 0
    elif a.step == 'baseline':
        rows = graph_rows(a.group)
        covered = sorted(set(read_json(coverage_path(a.group), [])) | {r['logical'] for r in rows})
        write_json(coverage_path(a.group), covered)
        write_json(run / 'baseline.json', dict(group=a.group, covered=len(covered), at=time.time(),
                                               note='marked covered without judging: the prior state of this group'))
        print(json.dumps(dict(currency='baseline', covered=len(covered))))
    return 0


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    raise SystemExit(main())
