"""Exercise an authorized selector through the Codex hook and an isolated read-only fixture reader."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time

import yaml

from wary.intake import owner

POSITIVE = "Which archive did we choose for Brookglass station?"
UNKNOWN = "Did we settle on an archive in Northquill station?"
EXPECTED = "fixture-brookglass-archive"
DECISION = "Brookglass station selected the blue ledger archive for its route records."
GROUP = "wary-dev-selector-acceptance"


def corpus():
    """A finite, fictional station archive with competing choices and unrelated standing context."""
    rows = [
        ("fixture-route-map", "REQUIREMENT", "Route map corrections need both cartographers' initials."),
        ("fixture-gloves", "PREFERENCE", "I prefer canvas gloves for folding the long station maps."),
        ("fixture-survey", "QUESTION", "Should the hill route survey have a second meeting point?"),
        ("fixture-originals", "PRINCIPLE", "Keep signed timetable originals until the autumn review closes."),
        ("fixture-weather", "DECISION", "The weather board now uses round tags for flooded routes."),
        ("fixture-copies", "REQUIREMENT", "Retain a carbon copy for any route crossing two districts."),
        ("fixture-dusk", "CORRECTION", "The second survey starts at dusk, two hours after the ferry."),
        ("fixture-ink", "PREFERENCE", "I use violet ink for an unscheduled dispatch entry."),
    ]
    for station, archive, detail in [
        ("Bellmarsh", "glass index", "so dispatchers can look up timetables by their station stamp"),
        ("Cloudford", "silver folio", "because shift officers must record which route sheet they signed"),
        ("Driftwick", "amber register", "to keep retired route numbers alongside their replacements"),
        ("Elderwharf", "red ledger", "so the week ending audit can reopen the original route entry"),
        ("Foxcairn", "slate index", "because local route records must survive an interrupted handoff"),
        ("Hearthmere", "paper folio", "so its two service counters can keep independent route files"),
        ("Ivyrill", "stone catalogue", "to separate footpath routes from the regular coach routes"),
        ("Larchfell", "umber book", "so the bridge closures share an index with past route diversions"),
        ("Thornkeel", "green table", "because its harbor pilots file dispatch slips by crossing time"),
        ("Reedvault", "linen journal", "so the route slips can travel with the survey crew"),
        ("Pinehollow", "bronze ledger", "for route summaries that the dispatch office keeps each quarter"),
        ("Kitebrook", "white folio", "so the two route inspectors can sign off on different days"),
        ("Snowglen", "map cabinet", "because large route charts need horizontal storage at the platform"),
        ("Mossquay", "brass register", "for the timetable desk while the route survey is underway"),
    ]:
        rows.append((f"fixture-{station.lower()}-archive", "DECISION",
                     f"{station} station chose the {archive} archive for its route records, {detail}."))
    rows.append((EXPECTED, "DECISION", DECISION))
    return [dict(record=rid, kind=kind, statement=statement, stance="stated", actor="User", actor_role="user",
                 source_ref="public:selector-fixtures", current=True, rerank_score=1.0)
            for rid, kind, statement in rows]


@contextmanager
def fixture_reader():
    """Serve the normal MCP search contract on an ephemeral loopback socket. No database or model credentials."""
    import uvicorn
    from mcp.server.mcpserver import MCPServer
    reader = MCPServer("Wary qualification fixture", log_level="ERROR")
    app = reader.streamable_http_app(stateless_http=True, json_response=True)
    records = corpus()
    searched = []

    @reader.tool()
    def search_claims(query: str, limit: int, group_assertions: bool = False, rerank: bool = True,
                      before: str | None = None, exclude_kinds: list[str] | None = None) -> dict:
        # Rank the finite fixture pool by term overlap. Keep the top window noisy even for unknown projects.
        # Neighboring station decisions share terms with both prompts.
        def terms(text):
            return set(re.findall(r"[a-z0-9]+", text.casefold())) - {"a", "the", "for", "of", "as", "to", "i", "did"}
        tokens = terms(query)
        ranked = sorted((r for r in records if r["kind"] not in (exclude_kinds or ())),
                        key=lambda r: -len(tokens & terms(r["statement"])))
        rows = ranked[:limit]
        searched.append(len(rows))
        if group_assertions:
            return {"group": GROUP, "assertions": [{"source_families": [{"revisions": [r]}]} for r in rows]}
        return {"group": GROUP, "claims": rows}

    @reader.tool()
    def resolve_mentions(texts: list[str]) -> dict:
        return {"group": GROUP, "matches": []}

    @reader.tool()
    def search_episodes(query: str, limit: int, before: str | None = None) -> dict:
        return {"group": GROUP, "episodes": []}

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 8
            while not server.started:
                if not thread.is_alive() or time.monotonic() >= deadline:
                    raise RuntimeError("Fixture reader failed to start")
                time.sleep(.02)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}/mcp/", searched
        finally:
            server.should_exit = True
            thread.join(timeout=8)


def hook_environment(plan, temp, url, served_model):
    provider, model = plan["provider"], plan["model"]
    settings = owner.provider_config(provider)
    # The private config may reference a credential. Keep its value in the child environment only.
    safe_settings = {k: settings[k] for k in ("api_url", "local", "admission", "model", "context_window",
                     "selector_max_tokens", "rates", "protocol", "threshold") if k in settings}
    role = dict(provider=provider, model=model, authorized=True, qualified=True, effort=plan["effort"])
    if served_model:
        role["served_model"] = served_model
    env = os.environ.copy()
    if plan["route"] == "local":
        from wary.extract import gpu
        env["WARY_GPU_LOCK"] = str(gpu.LOCK.resolve())
        env["WARY_LOCAL_LLM_API_KEY"] = owner.local_llm_api_key(model, provider=provider)
        admission = owner.endpoint_admission(owner.local_llm_api_base(model, provider=provider), provider=provider, model=model)
        safe_settings["admission"] = {k: v for k, v in admission.items() if k not in ("explicit", "provider") and v is not None}
    elif plan["route"] == "api":
        from wary.extract import api_billing
        env["WARY_API_KEY"] = api_billing.inference_credential(provider=provider, url=api_billing.provider_api_url(provider))
    cfg = {"llm": {"provider": provider, "providers": {provider: safe_settings},
                   "role_routes": {"selector": [role]}}, "graphiti": {"group_id": GROUP}}
    cfg["hook"] = {"contention": owner.hook_contention_config()}
    config = temp / "wary.yaml"
    config.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    memory = temp / "memory"
    memory.mkdir()
    (memory / "settings.json").write_text(json.dumps({"enabled": True, "all": True, "judge": True}), encoding="utf-8")
    env.update(WARY_CONFIG=str(config), WARY_STATE_ROOT=str(temp), WARY_MEMORY_DIR=str(memory),
               WARY_MCP_URL=url, WARY_GROUP_ID=GROUP, GRAPHITI_GROUP_ID=GROUP,
               WARY_OWNER_NAME="User", WARY_OWNER_ROLE="user", WARY_OWNER_SLUG="user",
               WARY_LLM_PROVIDER=provider, WARY_PROFILE=owner.default_profile(), WARY_HOOK_ENABLED="1",
               WARY_HOOK_RECEIPTS=str(temp / "model-receipts.jsonl"), WARY_HOOK_LOG=str(temp / "errors.log"),
               WARY_HOOK_DIAGNOSTICS="metadata_only")
    return env


def hook_control(name, prompt, env, temp, searched, limit, plan, served_model):
    from wary.extract.codex_seat import _run
    from wary.recall.hook_select import JUDGE_CANDIDATES
    # Supply recent, unrelated work in the same native chat format used on site. These turns are invented.
    history = temp / "fixture-chat.jsonl"
    messages = [
        ("user", "I am assembling the weekend station packet. Start with the roster and the map index."),
        ("assistant", "The roster lists the shifts in order. The packet also has separate columns for the route, "
                      "the handoff time, and the name of the person who checked the map."),
        ("user", "The roster work is ready. I also need to trace a few old route choices for the appendix."),
        ("assistant", "The appendix can include a separate entry for each station, the chosen archive, "
                      "and the reason the dispatchers recorded when they picked it."),
        ("user", "Leave room for a second route survey. I am reviewing past choices now; the survey comes later."),
    ]
    history.write_text("\n".join(json.dumps(
        {"type": "event_msg", "payload": {"type": "user_message", "message": text}}
        if role == "user" else {"type": "response_item", "payload": {"type": "message", "role": role,
                                   "content": [{"type": "output_text", "text": text}]}}
    ) for role, text in messages), encoding="utf-8")
    event = dict(session_id="judge-acceptance-" + name, turn_id=name, transcript_path=str(history),
                 hook_event_name="UserPromptSubmit", prompt=prompt)
    # Use the user's actual hook entry point. Cold process startup and receipt rendering count toward elapsed time.
    command = [sys.executable, *(["-I"] if sys.flags.isolated else []), "-B", "-m", "wary", "hook", "codex"]
    baseline = len(searched)
    started = time.monotonic()
    row = dict(case=name, passed=False, called=None, usage=None, served_model=None, service_tier=None)
    try:
        p = _run(command, folder=Path.cwd(), env=env, deadline=started + limit, payload=json.dumps(event).encode())
        if p.returncode:
            raise RuntimeError("Hook process failed")
        envelope = json.loads(p.stdout or b"{}")
        directory = temp / "memory" / "turns" / event["session_id"]
        path, = [p for p in directory.glob("*.json") if p.stem != "recent"]
        receipt = json.loads(path.read_bytes())
        kept = [r["record"] for r in receipt["kept"]]
        attempts = receipt.get("judge_attempts") or []
        attempt = attempts[0] if len(attempts) == 1 else {}
        row.update(called=attempt.get("sent", attempt.get("status") == "settled") if attempt else False,
                   usage=attempt.get("usage"), served_model=attempt.get("served_model"), attempt=attempt,
                   selection=receipt.get("selection"), hook_status=receipt.get("status"), kept=kept,
                   candidates=receipt.get("candidates", 0), returned_window=max(searched[baseline:], default=0))
        row["service_tier"] = attempt.get("service_tier")
        route_ok = (attempt.get("provider"), attempt.get("requested_model"), attempt.get("effort")) == (
            plan["provider"], plan["model"], plan["effort"])
        if served_model:
            route_ok = route_ok and attempt.get("served_model") == served_model
        context = (envelope.get("hookSpecificOutput") or {}).get("additionalContext", "")
        delivery_ok = (receipt["status"] == "memory" and kept == [EXPECTED] and DECISION in context
                       if name == "known-project" else receipt["status"] == "no-match" and not kept and not context)
        row["passed"] = bool(delivery_ok and route_ok and row["selection"] == "judge" and attempt.get("status") == "settled"
                             and row["returned_window"] >= JUDGE_CANDIDATES and row["candidates"] >= JUDGE_CANDIDATES)
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.TimeoutExpired) as error:
        row["error"] = type(error).__name__
    row["seconds"] = round(time.monotonic() - started, 4)
    if row["seconds"] > limit:
        row.update(passed=False, error="deadline")
    return row


def run(plan, out, served_model=None):
    """Return a full-hook acceptance receipt for an explicitly requested route."""
    from wary.hooks.wary_prompt import JUDGE_DEADLINE
    limit = min(float(plan["timeout_seconds"]), JUDGE_DEADLINE)
    result = dict(passed=False, status="failed", reader="isolated-mcp-fixture", corpus_size=len(corpus()), deadline_seconds=limit, cases=[])
    try:
        with tempfile.TemporaryDirectory(prefix="wary-hook-acceptance-") as folder, fixture_reader() as (url, searched):
            temp = Path(folder)
            env = hook_environment(plan, temp, url, served_model)
            for name, prompt in (("known-project", POSITIVE), ("unknown-project", UNKNOWN)):
                row = hook_control(name, prompt, env, temp, searched, limit, plan, served_model)
                result["cases"].append(row)
                if row.get("error") or row.get("called") is False:
                    break
        if len(result["cases"]) == 2 and all(row["passed"] for row in result["cases"]):
            result.update(passed=True, status="qualified")
    except (OSError, RuntimeError, ValueError, ImportError) as exc:
        result["error"] = type(exc).__name__
    (out / "full-hook.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result
