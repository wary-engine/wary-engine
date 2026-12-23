"""Qualify a configured model for one Wary role against the fixed pilot fixtures."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
from importlib.resources import files
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time

from jsonschema import Draft202012Validator, ValidationError

from wary.extract.benchmark_scoring import score_extraction, score_judge, source_messages


def fixtures(role):
    raw = files("wary.extract").joinpath("benchmark_cases.json").read_bytes()
    data = json.loads(raw)
    if data.get("synthetic") is not True:
        raise ValueError("Expected the shipped synthetic model benchmark")
    kind = {"extract": "ingestion", "judge": "judge"}[role]
    cases = [c for c in data["cases"] if c["role"] == kind]
    if len(cases) != (4 if role == "extract" else 6):
        raise ValueError("Incomplete model benchmark fixture inventory")
    return cases, hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()


def body_for(case, model, effort, output_limit):
    if case["role"] == "judge":
        from wary.extract.codex_seat import judge_body
        candidates = case["candidates"]
        source = "<Context>\n" + case["context"] + "\n</Context>\nCandidate records:\n"
        source += "\n".join(row["id"] + ": " + row["text"] for row in candidates)
        body = judge_body(model, effort, case["system"], source, [row["id"] for row in candidates])
    else:
        from wary.extract.prepare import entity_request
        instructions, source, schema = entity_request(case["id"], [], case["instructions"], case["input"],
                                                      case["schema"], context=None)
        body = dict(model=model, instructions=instructions, input=source,
                    text={"format": dict(type="json_schema", name="extraction", strict=True, schema=schema)})
        if effort:
            body["reasoning"] = {"effort": effort}
    if output_limit is not None:
        body["max_output_tokens"] = output_limit
    return body


def route_for(provider, model):
    from wary.extract import api_billing as billing
    from wary.intake import owner
    if provider not in (*owner.SEAT_PROVIDERS, "openai", "local") and provider not in (owner.llm_config().get("providers") or {}):
        raise ValueError("Provider does not exist in the selected configuration")
    route = billing.check_route(model, provider=provider)
    if owner.is_seat_provider(provider):
        return provider
    if owner.provider_is_local(provider):
        if route != "local" or owner._normalize_loopback_base(owner.local_llm_api_base(model, provider=provider)) is None:
            raise ValueError("The chosen local provider requires a loopback model endpoint")
        return "local"
    if route != provider or route == "antigravity":
        raise ValueError("The resolved extraction route differs from the requested API provider")
    if not billing.provider_api_url(provider).startswith("https://"):
        raise ValueError("Hosted benchmark endpoints require HTTPS")
    return "api"


def judge_output_limit(provider, model, route):
    if route != "api":
        return None  # The local hook and native seat do not set a hard output limit.
    from wary.extract import api_billing, api_transport
    from wary.intake import owner
    configured = owner.env("SELECTOR_MAX_TOKENS")
    if configured is None:
        configured = owner.provider_config(provider).get("selector_max_tokens")
    default = api_transport.MAX_SELECTOR_TOKENS if api_billing.is_openai_reasoning_model(model) else 256
    return int(configured) if configured is not None else default


def dispatch(body, provider, timeout):
    from wary.extract import api_billing
    from wary.extract.calls import parse
    reply = api_billing.post_responses(body, provider=provider, timeout=timeout, wait_for_flex=False)
    if reply.get("status") != "completed":
        raise ValueError("Provider did not complete the model response")
    meta = reply.get("_wary") or {}
    served = (meta["chat_response"].get("model") if "chat_response" in meta else
              meta.get("served_model") or reply.get("model"))
    usage = meta.get("chat_response", reply).get("usage")
    result = dict(usage=usage or None, served_model=served, service_tier=reply.get("service_tier"))
    try:
        result["answer"] = parse(reply, None)
    except (ValueError, KeyError, TypeError):
        result["failure"] = "invalid_output_json"
    return result


def dispatch_judge(case, route, timeout):
    """Use the hook's actual format, endpoint, effort, service tier, and budget."""
    from wary.recall.hook_select import _judge_once
    context, _, latest = case["context"].rpartition("User: ")
    records = []
    for item in case["candidates"]:
        kind, _, statement = item["text"].partition(" by User: ")
        records.append(dict(record=item["id"], kind=kind, statement=statement, actor_role="user", actor_name="User"))
    outcome = _judge_once(latest, context.rstrip(), records, timeout, route=route, qualification_probe=True)
    call = outcome["call"]
    return dict(answer=json.loads(call["reply"]), served_model=call.get("served_model"), usage=call.get("usage"),
                endpoint=call["url"], service_tier="default" if call["url"].startswith("https://api.openai.com/") else None,
                prompt_sha256=hashlib.sha256((call["system"] + "\n" + call["user"]).encode()).hexdigest(),
                delivered=[item["record"] for item in outcome["kept"]])


def safe_error(exc):
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
        return "deadline"
    # Provider error strings and subprocess stderr can contain credentials or source.
    return type(exc).__name__


def run_worker():
    payload = json.load(sys.stdin)
    try:
        if payload.get("judge"):
            result = dispatch_judge(payload["judge"], payload["assignment"], payload["timeout"])
        else:
            result = dispatch(payload["body"], payload["provider"], payload["timeout"])
    except (Exception, SystemExit) as exc:
        print(json.dumps({"failure": safe_error(exc)}))
        return 1
    print(json.dumps(result))
    return 0


def call_case(body, provider, route, timeout, case, out):
    judge = case["role"] == "judge"
    assignment = dict(provider=provider, model=body["model"], effort=body.get("reasoning", {}).get("effort"))
    if route in ("codex-seat", "claude-seat"):
        # The native transport owns cancellation of its entire CLI process tree.
        if judge:
            key = "WARY_HOOK_RECEIPTS"
            previous = os.environ.get(key)
            os.environ[key] = str((out / "judge-receipts.jsonl").resolve())
            try:
                return dispatch_judge(case, assignment, timeout)
            finally:
                if previous is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = previous
        return dispatch(body, provider, timeout)
    # Bound local queue and token preflight as well as HTTP dispatch. The worker
    # receives only the fixed fixture and exits with no shared interpreter state.
    command = [sys.executable, *(["-I"] if sys.flags.isolated else []), "-B", "-m", __spec__.name, "--worker"]
    payload = dict(body=body, provider=provider, timeout=timeout, judge=case if judge else None, assignment=assignment)
    proc = subprocess.run(command, input=json.dumps(payload),
                          capture_output=True, encoding="utf-8", timeout=timeout,
                          env=dict(os.environ, WARY_LLM_PROVIDER=provider,
                                   WARY_HOOK_RECEIPTS=str((out / "judge-receipts.jsonl").resolve())))
    rows = proc.stdout.splitlines()
    if not rows:
        raise RuntimeError("Benchmark worker returned no result")
    item = json.loads(rows[-1])
    if proc.returncode:
        return {"failure": item.get("failure", "transport")}
    return item


def rate_card(path):
    if path is None:
        return None
    card = json.loads(path.read_bytes())
    if card.get("unit") not in ("USD", "credits"):
        raise ValueError("Rate card requires a unit of USD or credits")
    for key in ("input", "cached_input", "output"):
        value = card.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise ValueError("Rate card requires finite nonnegative per-million input, cached_input and output rates")
    if not isinstance(card.get("source"), str) or not card["source"].strip():
        raise ValueError("Rate card requires its source or date")
    return {key: card[key] for key in ("unit", "source", "input", "cached_input", "output")}


def configured_rates(provider, model):
    """Copy the operator's configured prices and record exactly which setting supplied them."""
    from wary.intake import owner
    from wary.extract import api_billing
    settings = owner.provider_config(provider)
    per_model = settings.get("models") or {}
    named = (per_model.get(model) or {}) if isinstance(per_model, dict) else {}
    if model in json.loads(owner.env("MODEL_RATES_JSON") or "{}"):
        source = "WARY_MODEL_RATES_JSON"
    elif model in (settings.get("rates") or {}):
        providers = owner.llm_config().get("providers") or {}
        source = (f"llm.providers.{provider}.rates.{model}" if model in (providers.get(provider, {}).get("rates") or {})
                  else f"llm.rates.{model}")
    elif isinstance(named, dict) and "rates" in named:
        source = f"llm.providers.{provider}.models.{model}.rates"
    elif owner.env("DEFAULT_INPUT_RATE") is not None or owner.env("DEFAULT_OUTPUT_RATE") is not None:
        source = "WARY_DEFAULT_INPUT_RATE / WARY_DEFAULT_OUTPUT_RATE"
    else:
        return None
    values = api_billing._rates_for(model, provider)
    return dict(unit="USD", source=source, provider=provider, model=model, basis="configured_api_rates",
                read_at=datetime.now(timezone.utc).isoformat(), input=values["input"],
                cached_input=values["cached"], cache_write=values["write"], output=values["output"])


def projected_cost(usage, card, service_tier=None):
    if not card or not usage:
        return None
    total = usage.get("input_tokens", usage.get("prompt_tokens"))
    output = usage.get("output_tokens", usage.get("completion_tokens"))
    details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details") or {}
    cached = details.get("cached_tokens", usage.get("cached_input_tokens"))
    written = details.get("cache_write_tokens", usage.get("cache_write_input_tokens", 0))
    if cached is None and card["input"] == card["cached_input"]:
        cached = 0
    if any(type(v) is not int or v < 0 for v in (total, output, cached, written)) or cached + written > total:
        return None
    if card.get("basis") == "configured_api_rates":
        from wary.extract import api_billing
        # Use the same served-tier and long-context adjustments as production.
        normalized = dict(input_tokens=total, output_tokens=output,
                          input_tokens_details=dict(cached_tokens=cached, cache_write_tokens=written))
        return api_billing.cost(normalized, service_tier, card["model"], provider=card["provider"])
    return ((total - cached - written) * card["input"] + cached * card["cached_input"]
            + written * card.get("cache_write", card["input"]) + output * card["output"]) / 1e6


def save(path, data):
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    pending.replace(path)


def qualify(plan, cases, out, invoke=call_case):
    report = dict(plan, qualified=False, qualification_status="in_progress", calls_completed=0, results=[])
    save(out / "summary.json", report)
    for case in cases:
        row = dict(case=case["id"], status="failed", quality=None, usage=None)
        start = time.monotonic()
        try:
            body = body_for(case, plan["model"], plan["effort"], plan["max_output_tokens"])
            response = invoke(body, plan["provider"], plan["route"], plan["timeout_seconds"], case, out)
            row.update(usage=response.get("usage"), served_model=response.get("served_model"),
                       service_tier=response.get("service_tier"), endpoint=response.get("endpoint"),
                       prompt_sha256=response.get("prompt_sha256") or hashlib.sha256(
                           (body["instructions"] + "\n" + body["input"]).encode()).hexdigest())
            if "failure" in response:
                row["error"] = response["failure"]
            else:
                answer = response["answer"]
                save(out / (case["id"] + ".json"), answer)
                if (case["role"] == "judge" and isinstance(answer, dict) and answer
                        and set(answer).issubset({"direct", "similar"})):
                    # Match hook_select._validate_route_selection: allow omitting an empty tier while
                    # still failing schema validation on `{}`, unknown keys, bad types, or invented labels.
                    answer = {"direct": answer.get("direct", []), "similar": answer.get("similar", [])}
                Draft202012Validator(body["text"]["format"]["schema"]).validate(answer)
                if case["role"] == "judge":
                    quality = score_judge(case, answer)
                else:
                    from wary.extract.evidence_spans import record_output
                    messages = [{"n": n, "text": " ".join(sentences)} for n, sentences in source_messages(case).items()]
                    answer = record_output(answer, messages)
                    Draft202012Validator(case["schema"]).validate(answer)
                    save(out / (case["id"] + "-materialized.json"), answer)
                    quality = score_extraction(case, answer)
                row.update(quality=quality, status="completed")
                if "delivered" in response:
                    delivered = set(response["delivered"])
                    row["quality"]["delivered"] = sorted(delivered)
                    if not set(case["required"]) <= delivered or delivered.intersection(case["forbidden"]):
                        row["quality"]["checks_passed"] = False
                row["quality"]["schema_valid"] = True
                served = row["served_model"]
                if served and served != plan["model"]:
                    row["identity_review"] = "served model differs from request"
                report["calls_completed"] += 1
        except ValidationError:
            row.update(error="invalid_output_schema", quality={"schema_valid": False, "checks_passed": False})
        except (Exception, SystemExit) as exc:
            row["error"] = safe_error(exc)
        row["seconds"] = round(time.monotonic() - start, 4)
        if row["seconds"] > plan["timeout_seconds"]:
            row.update(status="failed", error="deadline")
        row["projected_cost"] = projected_cost(row["usage"], plan["rate_card"], row.get("service_tier"))
        report["results"].append(row)
        save(out / "summary.json", report)
        if row["status"] == "failed":
            break
    rows = report["results"]
    report["rubric_passed"] = len(rows) == len(cases) and all(
        row["status"] == "completed" and row["quality"]["checks_passed"] for row in rows)
    extraction = plan.get("role") == "extract"
    report["quality_basis"] = "grounded_extraction" if extraction else "fixtures_and_full_hook"
    criteria = "pilot_passed" if extraction else "checks_passed"
    report["quality_passed"] = len(rows) == len(cases) and all(
        row["status"] == "completed" and row["quality"][criteria] for row in rows)
    observed = {row.get("served_model") for row in rows}
    report["served_model"] = next(iter(observed)) if len(observed) == 1 else None
    report["attestation"] = "unavailable" if observed == {None} else "consistent" if len(observed) == 1 else "inconsistent"
    identity_ok = report["attestation"] != "inconsistent" and not any(row.get("identity_review") for row in rows)
    report["qualified"] = report["quality_passed"] and identity_ok
    report["qualification_status"] = "qualified" if report["qualified"] else "failed"
    if extraction and identity_ok and len(rows) == len(cases) and all(row["status"] == "completed" for row in rows):
        outcomes = {row["quality"].get("outcome") for row in rows}
        if "review" in outcomes and outcomes <= {"pass", "review"}:
            report["qualification_status"] = "review_needed"
    report["median_seconds"] = statistics.median(row["seconds"] for row in rows)
    costs = [row["projected_cost"] for row in rows]
    if plan.get("role") == "judge" and report["qualified"]:
        from wary.extract import judge_acceptance
        try:
            hook = judge_acceptance.run(plan, out, served_model=report["served_model"])
        except (Exception, SystemExit) as exc:
            hook = dict(passed=False, status=safe_error(exc), cases=[])
        report["full_hook"] = hook
        report["qualified"] = report["quality_passed"] = hook["passed"]
        report["qualification_status"] = "qualified" if hook["passed"] else "failed"
        for probe in hook["cases"]:
            if probe.get("called"):
                costs.append(projected_cost(probe.get("usage"), plan["rate_card"], probe.get("service_tier")))
                if probe.get("attempt", {}).get("status") == "settled":
                    report["calls_completed"] += 1
            elif probe.get("called") is None:
                costs.append(None)
        if not hook["passed"] and not hook["cases"]:
            costs.append(None)
    report["projected_total"] = sum(costs) if len(rows) == len(cases) and all(c is not None for c in costs) else None
    save(out / "summary.json", report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", required=True, help="Configured provider name, including local, codex-seat, or claude-seat")
    parser.add_argument("--model", required=True)
    parser.add_argument("--role", choices=("extract", "judge"), required=True)
    parser.add_argument("--out", type=Path, required=True, help="New private directory used with --run")
    parser.add_argument("--effort", choices=("minimal", "low", "medium", "high", "xhigh"))
    parser.add_argument("--timeout", type=float, help="Per-call deadline in seconds (25 for judge, 150 for extract)")
    parser.add_argument("--max-calls", type=int, default=8)
    parser.add_argument("--max-output-tokens", type=int, help="Requested output limit; Codex seat has no hard output cap")
    parser.add_argument("--rate-card", type=Path, help="Optional JSON unit, source, input/cached_input/output per million")
    parser.add_argument("--run", action="store_true", help="Dispatch the displayed fixed-fixture plan")
    args = parser.parse_args(argv)
    timeout = args.timeout if args.timeout is not None else (25 if args.role == "judge" else 150)
    output = args.max_output_tokens if args.max_output_tokens is not None else (256 if args.role == "judge" else 2048)
    if not math.isfinite(timeout) or timeout <= 0 or output < 1 or not args.model.strip():
        parser.error("Supply a model and positive finite limits")
    if args.model != args.model.strip() or args.model in ("codex-default", "claude-default"):
        parser.error("Qualification requires an explicit model ID")
    try:
        cases, fingerprint = fixtures(args.role)
        card = rate_card(args.rate_card)
        calls_planned = len(cases) + (2 if args.role == "judge" else 0)
        if calls_planned > args.max_calls:
            raise ValueError("Call cap cannot cover the selected role's complete fixture set")
        route = route_for(args.provider, args.model)
        if args.role == "judge":
            output = judge_output_limit(args.provider, args.model, route)
            if args.max_output_tokens is not None and args.max_output_tokens != output:
                raise ValueError("Judge qualification uses the installed hook's output limit. "
                                 "Change selector_max_tokens for an API judge or omit --max-output-tokens.")
        if card is None and route == "api":
            card = configured_rates(args.provider, args.model)
        if card and ((route in ("codex-seat", "claude-seat") and card["unit"] != "credits") or (route == "api" and card["unit"] != "USD")):
            raise ValueError("Rate card unit differs from the selected transport's accounting")
        import wary
        transport = "claude_seat.py" if route == "claude-seat" else "codex_seat.py" if route == "codex-seat" else "api_billing.py"
        units = {"codex-seat": "ChatGPT allowance", "claude-seat": "Claude allowance", "api": "USD", "local": "local compute"}
        def digest(name):
            return hashlib.sha256(files("wary.extract").joinpath(name).read_bytes().replace(b"\r\n", b"\n")).hexdigest()
        plan = dict(version=1, at=datetime.now(timezone.utc).isoformat(),
                    runtime_version=wary.__version__, transport_sha256=digest(transport),
                    scoring_sha256=digest("benchmark_scoring.py"), runner_sha256=digest("model_benchmark.py"),
                    billing_unit=card["unit"] if card else units[route],
                    provider=args.provider, model=args.model, effort=args.effort, role=args.role, route=route,
                    cases=[case["id"] for case in cases], fixture_sha256=fingerprint, calls_planned=calls_planned,
                    timeout_seconds=timeout, max_output_tokens=output,
                    output_limit_enforced=output is not None and route not in ("codex-seat", "claude-seat"), rate_card=card)
        if args.role == "judge":
            plan["full_hook_controls"] = ["known-project", "unknown-project"]
            hook = files("wary.recall").joinpath("hook_select.py").read_bytes().replace(b"\r\n", b"\n")
            plan["judge_sha256"] = hashlib.sha256(hook).hexdigest()
        print(json.dumps(plan, indent=2), flush=True)
        if not args.run:
            return 0
        args.out.mkdir(parents=True, exist_ok=False)
        save(args.out / "plan.json", plan)
        return 0 if qualify(plan, cases, args.out)["qualified"] else 1
    except (ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        raise SystemExit(run_worker())
    raise SystemExit(main())
