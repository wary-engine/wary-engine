"""Run Wary's offline handoff formatter on the fictional Lantern Seed Library records."""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import sys


def verify_example(sample: dict, receipt: dict) -> None:
    """Confirm the fictional Lantern example records cite the exact source messages."""
    if receipt.get("synthetic") is not True:
        raise ValueError("The bundled example receipt must be marked synthetic.")
    by_id = {source["record_id"]: source for source in receipt["sources"]}
    for record in sample["records"]:
        source = by_id.get(record["record_id"])
        if source is None:
            raise ValueError(f"Example record {record['record_id']} has no matching receipt source.")
        if record["actor"] != source["speaker"] or record["actor_role"] != source["role"]:
            raise ValueError(f"Example record {record['record_id']} attribution differs from receipt.")
        spans = record.get("evidence") or []
        matching = [
            span for span in spans
            if span.get("source_ref") == source["source_ref"]
            and span.get("message_id") == source["message_id"]
            and span.get("quote") == source["text"]
            and span.get("verbatim") is True
        ]
        if not matching:
            raise ValueError(f"Example record {record['record_id']} quote or source_ref differs from receipt text.")
        if source.get("sha256") and sha256(source["text"].encode("utf-8")).hexdigest() != source["sha256"]:
            raise ValueError(f"Example receipt digest mismatch for {record['record_id']}.")


def _find_example_dir(explicit: Path | None = None) -> Path:
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(explicit)
    here = Path(__file__).resolve()
    # Wheel-bundled durable kit (`wary/_kit/example`) wins over an arbitrary cwd so an installed wheel
    # is never hijacked by an older extracted ZIP folder (`--example-dir` still overrides).
    candidates.append(here.parents[1] / "_kit/example")
    cwd = Path.cwd()
    candidates.append(cwd / "example")
    for parent in here.parents[:4]:
        candidates.append(parent / "example")
    try:
        from wary.setup.platform import default_state_root
        candidates.append(default_state_root() / "kit/example")
    except Exception:
        pass
    for cand in candidates:
        if (cand / "lantern-example.json").is_file() and (cand / "Lantern-source-receipt.json").is_file():
            return cand
    try:
        from importlib.resources import files
        res = Path(str(files("wary").joinpath("_kit", "example")))
        if (res / "lantern-example.json").is_file() and (res / "Lantern-source-receipt.json").is_file():
            return res
    except Exception:
        pass
    raise FileNotFoundError(
        "Could not locate bundled example/lantern-example.json and example/Lantern-source-receipt.json. "
        "Run from the extracted Wary folder or pass --example-dir."
    )


def main(argv: list[str] | None = None) -> int:
    cli = argparse.ArgumentParser(
        prog="wary example",
        description="Read the fictional Lantern Seed Library handoff offline (Windows, macOS, Linux).",
    )
    cli.add_argument("--all", action="store_true", help="Include the separate seed-swap calendar decision")
    cli.add_argument("--receipt", action="store_true", help="List the verified source messages for both records")
    cli.add_argument("--example-dir", type=Path, default=None, help="Directory holding lantern-example.json and receipt")
    args = cli.parse_args(argv)

    example_dir = _find_example_dir(args.example_dir)
    sample = json.loads((example_dir / "lantern-example.json").read_bytes())
    receipt = json.loads((example_dir / "Lantern-source-receipt.json").read_bytes())
    verify_example(sample, receipt)

    print("Lantern Seed Library · fictional example")
    if args.receipt:
        for source in receipt["sources"]:
            print(f'\n{source["record_id"]} -> {source["source_ref"]} / {source["message_id"]}')
            print(f'{source["speaker"]} ({source["role"]}): "{source["text"]}"')
        return 0

    prev = {k: os.environ.get(k) for k in (
        "WARY_NO_DOTENV", "WARY_STATE_ROOT", "WARY_SCHEMA_PREFIX",
        "WARY_OWNER_NAME", "WARY_OWNER_ROLE", "WARY_OWNER_SLUG",
        "WARY_OWNER_ALIASES", "WARY_OWNER_LEGACY_ROLES",
    )}
    try:
        os.environ.update(
            WARY_NO_DOTENV="1",
            WARY_STATE_ROOT=str(example_dir),
            WARY_SCHEMA_PREFIX="wary",
            WARY_OWNER_NAME="Mira",
            WARY_OWNER_ROLE="user",
            WARY_OWNER_SLUG="mira",
            WARY_OWNER_ALIASES="mira",
            WARY_OWNER_LEGACY_ROLES="user",
        )
        from wary.recall.brief_handoff import handoff

        result = handoff(sample["records"], source_client=None if args.all else "Claude")
    finally:
        for k, v in prev.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    if not result["items"]:
        raise ValueError("The handoff formatter returned no items for the fictional example.")
    print("Both conversations" if args.all else sample["prompt"])
    for item in result["items"]:
        print(f'\n{item["kind"].capitalize()} ({item["state"]})')
        print(item["statement"])
        for span in item["evidence"]:
            print(f'  {item["actor"]}: "{span["quote"]}"')
            print(f'  Source: {span["source_ref"]}')
    print(f'\nVerified citations against {len(receipt["sources"])} fictional source messages.')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
