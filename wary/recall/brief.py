"""Read source-backed reports from the currently configured Wary group."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from importlib import import_module


# (human description, module, record kinds). Restrict the scan before paging.
REPORTS = {
    "handoff": ("Pick up settled and open work across clients", "brief_handoff",
                ("DECISION", "REQUIREMENT", "COMMITMENT", "QUESTION", "STATUS", "CORRECTION", "PROPOSAL",
                 "OPTION", "HYPOTHESIS")),
    "corrections": ("Compare owner corrections across conversations", "brief_patterns", ("CORRECTION",)),
    "changes": ("Trace recorded decisions and reviewed transitions", "brief_decisions",
                ("DECISION", "CORRECTION", "REQUIREMENT", "PRINCIPLE", "PROPOSAL")),
    "proposals": ("See who suggested a proposal and how the owner responded", "brief_decisions",
                  ("PROPOSAL", "DECISION", "PRINCIPLE")),
    "wins": ("Revisit work that received explicit owner praise", "brief_patterns", ("RESONANCE",)),
}
BRIEF_VIEWS = tuple("brief_" + name for name in REPORTS)
PAGE_SIZE = 500
MAX_PAGES = 4


async def graph_report(driver, group, name, project, limit, offset, source_client=None):
    from wary.recall.brief_data import load_brief_records

    _, module, kinds = REPORTS[name]
    report = getattr(import_module(f"wary.recall.{module}"), name)
    rows = []
    pages = []
    cursor = offset
    for _ in range(MAX_PAGES):
        page = await load_brief_records(driver, group, project=project, kinds=list(kinds),
                                        limit=PAGE_SIZE, offset=cursor)
        if "error" in page:
            return page
        rows.extend(page["rows"])
        pages.append(page["coverage"])
        if not page["truncated"]:
            break
        cursor += len(page["rows"])
    if name == "handoff":
        result = report(rows, limit=limit, source_client=source_client)
    else:
        result = report(rows, limit=limit)
    more = page["truncated"]
    result.update(view="brief_" + name, group=group, project=project, coverage={
        "records_examined": len(rows), "offset": offset, "next_offset": cursor if more else None,
        "truncated": more, "pages": pages, "result_limit": limit,
    })
    total = result.get("total")
    if isinstance(total, int) and total > len(result["items"]):
        result["markdown"] += f"\n\nShowing {len(result['items'])} of {total} entries in this scan."
    omitted = sum(page.get("omitted_spans", 0) for page in pages)
    if omitted:
        result["markdown"] += f"\n\nSource verification omitted {omitted} evidence span(s)."
    if offset or more:
        result["markdown"] += "\n\nPartial record window. Comparisons and counts cover only the records examined."
    if more:
        result["markdown"] += f" Continue at record offset {cursor}."
    return result


def _bounded_int(value):
    count = int(value)
    if not 1 <= count <= 500:
        raise argparse.ArgumentTypeError("choose a limit from 1 to 500")
    return count


async def _read(args):
    from wary.intake import owner
    from wary.librarian.graph_evidence import GraphEvidence

    group = owner.default_group()
    async with GraphEvidence(owner.mcp_url(), group) as reader:
        query = dict(view="brief_" + args.report, focus=args.project, limit=args.limit, offset=args.offset)
        if getattr(args, "source_client", None):
            query["source_client"] = args.source_client
        reply = await reader.call("inspect_graph", query)
    if reply.get("group") != group or not isinstance(reply.get("markdown"), str):
        raise ValueError("Unexpected reader reply. Check the configured group and the installed reader version.")
    return reply


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["footprint"]:
        from wary.intake.source_footprint import main as footprint
        return footprint(argv[1:])
    parser = argparse.ArgumentParser(prog="wary brief", description=__doc__)
    subs = parser.add_subparsers(dest="report", required=True)
    for name, (text, _, _) in REPORTS.items():
        sub = subs.add_parser(name, help=text, description=text)
        sub.add_argument("--project", default="", help="recorded project name, UUID or alias")
        sub.add_argument("--limit", type=_bounded_int, default=20, help="maximum entries to display (default 20)")
        sub.add_argument("--offset", type=int, default=0, help="record scan offset from a partial report")
        sub.add_argument("--json", action="store_true", help="include structured results and coverage")
        if name == "handoff":
            sub.add_argument("--from-client", dest="source_client", help="limit to a recorded client, e.g. Claude Code")
    subs.add_parser("footprint", help="Locate an admitted source in selected local storage")
    args = parser.parse_args(argv)
    if args.offset < 0:
        parser.error("--offset must be nonnegative")
    try:
        reply = asyncio.run(_read(args))
    except (ValueError, OSError, RuntimeError, ExceptionGroup) as exc:
        from wary.recall.hook_retrieve import format_error
        print(f"Could not read the brief. {format_error(exc)}", file=sys.stderr)
        return 1
    print(json.dumps(reply, ensure_ascii=False, indent=2) if args.json else reply["markdown"])
    return 0
