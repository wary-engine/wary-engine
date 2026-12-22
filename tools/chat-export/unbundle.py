"""Split an exporter bundle (.jsonl of {filename, text|b64}) into individual files.

Usage: python -I unbundle.py <bundle.jsonl> <dest_dir>
"""
import base64
import json
import os
import sys
from pathlib import Path


def io_path(path):
    """Use the bridge's Windows extended-path convention for filesystem I/O."""
    value = os.path.abspath(path)
    if sys.platform == "win32" and not value.startswith("\\\\?\\"):
        value = "\\\\?\\UNC\\" + value[2:] if value.startswith("\\\\") else "\\\\?\\" + value
    return Path(value)


if hasattr(sys.stdout, "reconfigure") and (getattr(sys.stdout, "encoding", "") or "").lower().replace("_", "").replace("-", "") != "utf8":
    sys.stdout.reconfigure(encoding="utf-8", errors=getattr(sys.stdout, "errors", None))
if len(sys.argv) < 3 or any(a in ("-h", "--help") for a in sys.argv[1:]):
    print(__doc__.strip())
    sys.exit(0 if any(a in ("-h", "--help") for a in sys.argv[1:]) else 2)
bundle, dest = Path(sys.argv[1]), Path(sys.argv[2])
io_path(dest).mkdir(parents=True, exist_ok=True)
n = 0
for line in io_path(bundle).read_text(encoding="utf-8").split("\n"):  # not splitlines(): U+2028 etc. live inside records
    if not line.strip():
        continue
    rec = json.loads(line)
    name = Path(rec["filename"]).name  # names come from page data; never let one escape dest
    if not name or name in (".", ".."):
        raise ValueError(f"bad filename: {rec['filename']!r}")
    out = dest / name
    if "b64" in rec:
        io_path(out).write_bytes(base64.b64decode(rec["b64"]))
    else:
        io_path(out).write_text(rec["text"], encoding="utf-8", newline="")
    n += 1
print(f"wrote {n} files to {dest}")
