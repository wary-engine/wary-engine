"""Check exported chat JSON files parse and report message and artifact counts.

Usage: python validate.py <file-or-folder> [...]

Fails a file when messages are missing, counts disagree, an artifact has no
content/file/url, or an artifact's companion file is missing beside the JSON or
does not match the size/sha256 the JSON records for it.
Artifacts the site could no longer serve are reported as WARN, not failures, as
are file artifacts whose embedded content holds U+FFFD (a binary file decoded as
text by exporters before 2026-11-06; its bytes are lost, re-export the chat).
"""
import hashlib
import json
import os
import sys
from pathlib import Path, PureWindowsPath


def io_path(path):
    """Use the bridge's Windows extended-path convention for filesystem I/O."""
    value = os.path.abspath(path)
    if sys.platform == "win32" and not value.startswith("\\\\?\\"):
        value = "\\\\?\\UNC\\" + value[2:] if value.startswith("\\\\") else "\\\\?\\" + value
    return Path(value)


if hasattr(sys.stdout, "reconfigure") and (getattr(sys.stdout, "encoding", "") or "").lower().replace("_", "").replace("-", "") != "utf8":
    sys.stdout.reconfigure(encoding="utf-8", errors=getattr(sys.stdout, "errors", None))
if any(a in ("-h", "--help") for a in sys.argv[1:]):
    print(__doc__.strip())
    sys.exit(0)
if len(sys.argv) < 2:
    print(__doc__.strip())
    sys.exit(2)

paths = []
for arg in sys.argv[1:]:
    p = Path(arg)
    paths += sorted(f for f in p.glob("*.json") if "__" not in f.name) if p.is_dir() else [p]

if not paths:
    print("FAIL no JSON files found")
    sys.exit(1)


def check_companion(p, rec):
    """A side file must exist and, when the JSON records size/sha256, match them."""
    name = rec["file"]
    if not isinstance(name, str) or PureWindowsPath(name).name != name or name in (".", "..") or ":" in name:
        raise ValueError("companion must be a filename beside the export")
    f = p.parent / name
    if f.resolve().parent != p.parent.resolve() or io_path(f).is_symlink():
        raise ValueError("companion resolves outside the export or is a link")
    if not io_path(f).is_file():
        raise ValueError(f"companion file missing: {rec['file']}")
    data = io_path(f).read_bytes()
    if rec.get("size") is not None and rec["size"] != len(data):
        raise ValueError(f"companion size {len(data)} != recorded {rec['size']}: {rec['file']}")
    if rec.get("sha256") and rec["sha256"] != hashlib.sha256(data).hexdigest():
        raise ValueError(f"companion sha256 mismatch: {rec['file']}")


bad = 0
for p in paths:
    try:
        if io_path(p).is_symlink() or p.resolve().parent != p.parent.resolve():
            raise ValueError("chat JSON must be a regular file inside the export directory")
        d = json.loads(io_path(p).read_text(encoding="utf-8"))
        if p.name.startswith("_listing-"):
            if d.get("site") not in {"chatgpt", "claude", "gemini", "muse", "antigravity"} or not d.get("listed_at") or not isinstance(d.get("chats"), list):
                raise ValueError("invalid bulk listing")
            if "complete" in d and (d["complete"] is not True or d.get("issues") != []):
                raise ValueError(f"incomplete bulk listing: {d.get('issues')}")
            print(f"OK   {p.name}: {len(d['chats'])} listed chats")
            if "complete" not in d:
                print("WARN   historical listing has no completeness metadata")
            continue
        conv, msgs = d["conversation"], d["messages"]
        if str(conv.get("source", "")).lower() not in {"chatgpt", "claude", "gemini", "muse", "antigravity"}:
            raise ValueError("unsupported export site")
        if not isinstance(msgs, list) or not msgs:
            raise ValueError("messages is empty or invalid")
        if conv.get("message_count") != len(msgs):
            raise ValueError("message_count does not match messages")
        missing = sum(1 for m in msgs if not m.get("id") or not m.get("created_at"))
        if missing:  # native id and time on every message; a loader must never infer them
            raise ValueError(f"{missing} messages lack a native id or created_at")
        arts = d.get("artifacts", [])
        if "artifact_count" in conv and conv["artifact_count"] != len(arts):
            raise ValueError("artifact_count does not match artifacts")
        warns = []
        for a in arts:
            label = a.get("title") or a.get("path") or a.get("url") or a.get("id")
            if a.get("file"):
                check_companion(p, a)
            if a.get("error"):
                warns.append(f"{label}: {a['error']}")
            # "" is a file that was fetched and is genuinely empty; only a missing content key is a gap.
            elif not a.get("file") and a.get("content") is None and not a.get("url"):
                raise ValueError(f"artifact has no content, file or url: {label}")
            elif a.get("kind") == "file" and isinstance(a.get("content"), str) and "\ufffd" in a["content"]:
                n = a["content"].count("\ufffd")
                warns.append(f"{label}: content holds {n} U+FFFD of {len(a['content'])} chars; "
                             "binary decoded as text, bytes lost, re-export")
        # Uploads: a fetched one must have its companion on disk; one the site no longer serves is a WARN.
        for a in (a for m in msgs for a in m.get("attachments", [])):
            if a.get("file"):
                check_companion(p, a)
            if a.get("error"):
                warns.append(f"upload {a.get('name')}: {a['error']}")
        lines = msgs[-1]["text"].strip().splitlines()
        last = lines[-1][:60] if lines else "(no text)"
        print(f"OK   {p.name}: {conv.get('source')} | {conv.get('title')} | {len(msgs)} msgs | "
              f"{len(arts)} artifacts | ends: {last!r}")
        for w in warns:
            print(f"WARN   {w}")
    except Exception as e:
        bad += 1
        print(f"FAIL {p.name}: {e}")
sys.exit(1 if bad else 0)
