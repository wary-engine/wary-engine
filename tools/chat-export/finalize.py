"""Validate, sort and inventory a chat export.

Usage: python -I finalize.py <export_root> <inventory.json> <validate.py>

Takes every JSON in <export_root>/_incoming, runs validate.py on it, moves it
(with its <stem>__* companions) to <export_root>/<site>/<project-slug|no-project>/,
replacing any earlier file for the same conversation id, then writes the inventory.
Failed files stay in _incoming so nothing unvalidated is sorted.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path


def io_path(path):
    """Use the bridge's Windows extended-path convention for filesystem I/O."""
    value = os.path.abspath(path)
    if sys.platform == "win32" and not value.startswith("\\\\?\\"):
        value = "\\\\?\\UNC\\" + value[2:] if value.startswith("\\\\") else "\\\\?\\" + value
    return Path(value)


if hasattr(sys.stdout, "reconfigure") and (getattr(sys.stdout, "encoding", "") or "").lower().replace("_", "").replace("-", "") != "utf8":
    sys.stdout.reconfigure(encoding="utf-8", errors=getattr(sys.stdout, "errors", None))
if len(sys.argv) < 4 or any(a in ("-h", "--help") for a in sys.argv[1:]):
    print(__doc__.strip())
    sys.exit(0 if any(a in ("-h", "--help") for a in sys.argv[1:]) else 2)
root_arg, validator = Path(sys.argv[1]).absolute(), sys.argv[3]
root = root_arg.resolve()
SITES = {"chatgpt", "claude", "gemini", "muse", "antigravity"}


def checked(path):
    """Every read, publish and cleanup path belongs to this export, without aliases."""
    resolved = path.resolve()
    if resolved == root or not resolved.is_relative_to(root) or path.absolute() != resolved:
        raise ValueError("export path is outside the root or traverses a link")
    return resolved


inventory_arg = Path(sys.argv[2])
if inventory_arg.is_symlink():
    raise ValueError("inventory path must not be a symlink")
inventory_path = inventory_arg.resolve()
if inventory_path.exists() and inventory_path.is_dir():
    raise ValueError("inventory path must be a file, not a directory")
incoming = checked(root / "_incoming")


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")[:60]


def move(src, dst, tries=10):
    # Antivirus, indexers or a reader elsewhere can hold a file briefly (WinError 32); wait it out.
    for i in range(tries):
        try:
            return io_path(src).replace(io_path(dst))
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(2)


def validate(p):
    out = subprocess.run([sys.executable, "-I", "-B", validator, str(p)], capture_output=True, text=True, encoding="utf-8")
    lines = out.stdout.strip().splitlines()
    status = "OK" if out.returncode == 0 else "FAIL"
    warns = [l.strip()[5:] for l in lines if l.strip().startswith("WARN")]
    return {"status": status, "warns": warns, "detail": lines[0] if lines else out.stderr.strip()}


# Chats are <stem>.json; <stem>__* are companions, and _listing-*.json is a bulk manifest, never a chat.
def chat_files(folder):
    return sorted(checked(p) for p in folder.glob("*.json") if "__" not in p.name and not p.name.startswith("_listing-"))


def companions(chat):
    # Match the literal export stem, including any square brackets in its name.
    return sorted(checked(f) for f in chat.parent.iterdir() if f.name.startswith(chat.stem + "__"))


def key(chat):
    site = chat["source"].lower()
    if site not in SITES:
        raise ValueError("unsupported export site")
    cid = chat["id"]
    if not isinstance(cid, str) or not cid:
        raise ValueError("missing conversation id")
    return site, cid


def publish(chat, dest, old):
    target = checked(dest / chat.name)
    sources = [*companions(chat), chat]
    targets = {checked(dest / f.name) for f in sources}
    old_files = ([old, *companions(old)] if old else [])
    for dst in targets:
        if io_path(dst).exists() and dst not in old_files:
            raise ValueError(f"destination already belongs to another export: {dst.name}")
    io_path(dest).mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=io_path(dest)) as tmp:
        stage = Path(tmp)
        backup = stage / "previous"
        backup.mkdir()
        for src in sources:
            shutil.copyfile(io_path(src), io_path(stage / src.name))
            if io_path(dest / src.name).exists():
                shutil.copyfile(io_path(dest / src.name), io_path(backup / src.name))
        result = validate(stage / chat.name)
        if result["status"] != "OK":
            raise ValueError(f"staged export failed validation: {result['detail']}")
        # The manifest is the last atomic rename. Retain the originals until it is published.
        installed = []
        try:
            for src in sources:
                dst = dest / src.name
                move(stage / src.name, dst)
                installed.append(dst)
        except OSError:
            for dst in reversed(installed):
                before = backup / dst.name
                if io_path(before).exists():
                    move(before, dst)
                else:
                    io_path(dst).unlink()
            raise
    for f in old_files:
        if f not in targets:
            io_path(f).unlink()
    for src in sources:
        io_path(src).unlink()
    return target


# Index what is already sorted, so a rerun overwrites by conversation id instead of duplicating.
existing = {}
moved, failed = 0, []
for site in sorted(SITES):
    site_dir = checked(root / site)
    for project in sorted(site_dir.glob("*")):
        if not checked(project).is_dir():
            continue
        for p in chat_files(project):
            try:
                identity = key(json.loads(io_path(p).read_text(encoding="utf-8"))["conversation"])
                if identity[0] != site or identity in existing:
                    raise ValueError("site mismatch or duplicate conversation")
                existing[identity] = p
            except (OSError, ValueError, KeyError, TypeError) as e:
                failed.append(f"{p.name}: {e}")

for p in chat_files(incoming):
    try:
        v = validate(p)
        if v["status"] != "OK":
            raise ValueError(v["detail"])
        conv = json.loads(io_path(p).read_text(encoding="utf-8"))["conversation"]
        identity = key(conv)
        folder = slug(conv.get("project")) or slug(conv.get("project_id")) or "no-project"
        dest = checked(root / identity[0] / folder)
        existing[identity] = publish(p, dest, existing.get(identity))
        moved += 1
    except (OSError, ValueError, KeyError, TypeError) as e:
        failed.append(f"{p.name}: {e}")

# Inventory covers everything sorted so far, reruns included.
chats = []
for (site, cid), p in sorted(existing.items(), key=lambda kv: str(kv[1])):
    d = json.loads(io_path(p).read_text(encoding="utf-8"))
    c = d["conversation"]
    v = validate(p)
    if v["status"] != "OK":
        failed.append(f"{p.name}: {v['detail']}")
    chats.append({
        "site": site, "id": cid, "title": c.get("title"),
        "project": c.get("project"), "project_id": c.get("project_id"),
        "created_at": c.get("created_at"), "updated_at": c.get("updated_at"),
        "message_count": c.get("message_count"), "artifact_count": c.get("artifact_count"),
        "file": p.relative_to(root).as_posix(),
        "companions": [f.name for f in companions(p)],
        "sha256": hashlib.sha256(io_path(p).read_bytes()).hexdigest(),
        "validator": {"status": v["status"], "warns": v["warns"]},
    })

listings = []
for path in sorted(incoming.glob("_listing-*.json")):
    path = checked(path)
    v = validate(path)
    row = {"file": path.relative_to(root).as_posix(), "validator": v}
    try:
        listing = json.loads(path.read_text(encoding="utf-8"))
        row.update(site=listing.get("site"), listed_at=listing.get("listed_at"),
                   complete=listing.get("complete"), issues=listing.get("issues"),
                   sources=listing.get("sources"), chats=len(listing["chats"]))
    except (ValueError, AttributeError, KeyError, TypeError):
        pass  # Validator status and detail retain the error in the inventory.
    if v["status"] != "OK":
        failed.append(f"{path.name}: {v['detail']}")
    listings.append(row)

inventory = {
    "export_root": str(root),
    "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    "counts": {
        "by_site": dict(Counter(c["site"] for c in chats)),
        "by_project": dict(Counter(f"{c['site']}/{c['project'] or c['project_id'] or 'no-project'}" for c in chats)),
        "validator": dict(Counter(c["validator"]["status"] for c in chats)),
        "with_warnings": sum(1 for c in chats if c["validator"]["warns"]),
    },
    "chats": chats,
    "listings": listings,
}
inventory_path.parent.mkdir(parents=True, exist_ok=True)
with tempfile.TemporaryDirectory(dir=inventory_path.parent) as tmp:
    staged = Path(tmp) / "inventory.json"
    staged.write_text(json.dumps(inventory, indent=2, ensure_ascii=False), encoding="utf-8")
    move(staged, inventory_path)

left = [f.name for f in incoming.iterdir()] if incoming.exists() else []
print(f"moved {moved}, failed {len(failed)}, inventory {len(chats)} chats, _incoming left {len(left)}")
for f in failed:
    print("FAIL", f)
for f in [x for x in left if not x.endswith(".json")][:20]:
    print("STRAY", f)
sys.exit(1 if failed else 0)
