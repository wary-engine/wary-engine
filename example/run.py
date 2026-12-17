"""Run the fictional Lantern Seed Library example offline before or after installing Wary."""
from __future__ import annotations

from pathlib import Path
import sys


def _bootstrap_wary(root: Path) -> None:
    for cand in (root, root.parent):
        if (cand / "wary/__init__.py").is_file():
            sys.path.insert(0, str(cand))
            return
    dist = root / "dist"
    if dist.is_dir():
        wheels = sorted(dist.glob("wary_engine-*.whl")) or sorted(dist.glob("wary-*.whl"))
        if wheels:
            sys.path.insert(0, str(wheels[-1]))


def main(argv: list[str] | None = None) -> int:
    here = Path(__file__).resolve().parent
    _bootstrap_wary(here.parent)
    from wary.setup.example import main as example_main

    args = list(sys.argv[1:] if argv is None else argv)
    if "--example-dir" not in args:
        args = ["--example-dir", str(here), *args]
    return example_main(args)


if __name__ == "__main__":
    raise SystemExit(main())
