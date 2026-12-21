"""One-way read-only Markdown and Open Knowledge Format (OKF) export for Wary Engine.

Projects accepted, span-verified V1 memory records into a human-readable, Git-diffable
directory tree while keeping Neo4j and SHA-256 byte-pinned transcripts canonical.
Edits to exported Markdown files are never written back into the graph.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
from importlib import metadata as importlib_metadata
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any
import unicodedata

import yaml

if not __package__:
    _pkg_parent = str(Path(__file__).resolve().parents[2])
    if _pkg_parent not in sys.path:
        sys.path.insert(0, _pkg_parent)

from wary.graph import records
from wary.intake import owner, scrub
from wary.recall import brief_data

OKF_VERSION = "0.3"
MANIFEST_NAME = ".wary-export-manifest.json"
MANIFEST_SCHEMA = "wary-okf-export-v1"
FORMATS: tuple[str, ...] = ("okf", "markdown")
DEFAULT_MAX_RECORDS = 2000
MAX_PAGE_SIZE = brief_data.MAX_LIMIT

STANDING_KINDS: frozenset[str] = frozenset({
    "DECISION",
    "CORRECTION",
    "REQUIREMENT",
    "PRINCIPLE",
    "PREFERENCE",
    "COMMITMENT",
})

OPEN_KINDS: frozenset[str] = frozenset({
    "PROPOSAL",
    "QUESTION",
    "OPTION",
    "HYPOTHESIS",
    "STATUS",
    "RESONANCE",
    "REFERENCE",
    "INTERPRETATION",
})

NON_STANDING_STANCES: frozenset[str] = frozenset({
    "proposed",
    "open",
    "deferred",
})

_NON_SLUG_RE = re.compile(r"[^a-z0-9]+")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_YAML_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_WINDOWS_RESERVED_STEM_RE = re.compile(r"^(?:con|prn|aux|nul|clock\$|com[0-9]|lpt[0-9])$", re.IGNORECASE)
_LOCAL_PATH_REF_RE = re.compile(
    r"(?:\\|(?:^|(?<=[^A-Za-z0-9_-]))[A-Za-z]:[/\\]|^(?:[A-Za-z][A-Za-z0-9_.-]*:)?(?:/|~[/\\]|\.\.?[/\\])|/\.\.(?:/|$))"
)
_URI_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_ISO_DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
_MAX_RELPATH_LEN = 140
_FORBIDDEN_STATE_SUBDIRS = ("config", "data/state", "data/sources", "data/backups", "neo4j")
_EXPORT_GITIGNORE = (
    "# Generated read-only Wary Engine export.\n"
    "# Remove '*' only if you intentionally want to commit this folder to Git.\n"
    "*\n"
)


def _tool_version() -> str:
    for dist_name in ("wary-engine", "wary"):
        try:
            return importlib_metadata.version(dist_name)
        except importlib_metadata.PackageNotFoundError:
            continue
    try:
        import wary

        return str(getattr(wary, "__version__", "1.0.0"))
    except Exception:
        return "1.0.0"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8"))


def _slug(text: str, *, max_len: int = 48) -> str:
    norm = unicodedata.normalize("NFKC", str(text or "")).encode("ascii", "ignore").decode("ascii")
    cleaned = _NON_SLUG_RE.sub("-", norm.strip().lower()).strip("-")
    if not cleaned:
        return "unnamed"
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip("-") or "unnamed"
    if _WINDOWS_RESERVED_STEM_RE.match(cleaned):
        cleaned = f"n-{cleaned}"[:max_len].rstrip("-") or "unnamed"
    return cleaned


def _obsidian_tag(raw: str) -> str | None:
    """Return an Obsidian- and OKF-compatible tag (lowercase ASCII, no leading '#', >=1 letter)."""
    norm = unicodedata.normalize("NFKC", str(raw or "")).encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^a-z0-9_/-]+", "-", norm.strip().lstrip("#").lower())
    cleaned = re.sub(r"-*/-*", "/", cleaned)
    cleaned = re.sub(r"/{2,}", "/", cleaned)
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-/")
    if not cleaned:
        return None
    cleaned = cleaned[:64].rstrip("-/")
    if not cleaned:
        return None
    if not any("a" <= ch <= "z" for ch in cleaned):
        cleaned = f"t-{cleaned}"[:64].rstrip("-/")
    return cleaned or None


def _is_local_path_ref(cleaned: str) -> bool:
    lowered = cleaned.lower()
    if lowered.startswith("file:"):
        return True
    if _URI_SCHEME_RE.match(cleaned):
        return False
    return bool(_LOCAL_PATH_REF_RE.search(cleaned))


def _safe_source_ref(ref: Any, *, include_local_paths: bool = False) -> tuple[str, str] | None:
    """Return `(display_id, canonical_wary_resource_uri)` while withholding raw local paths by default."""
    cleaned = _single_line(ref)
    if not cleaned:
        return None
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:12]
    resource = f"wary://source/{digest}"
    if not include_local_paths and _is_local_path_ref(cleaned):
        return f"source-{digest}", resource
    return cleaned, resource


def _stable_relpath(prefix: str, label: str, identity: str) -> str:
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:8]
    rel = f"{prefix}/{_slug(label)}-{digest}.md"
    if len(rel) > _MAX_RELPATH_LEN:
        raise ValueError(f"Export relative path exceeds {_MAX_RELPATH_LEN} characters: {rel!r}")
    return rel


def _strip_yaml_ctrl(value: Any) -> Any:
    if isinstance(value, str):
        return _YAML_CTRL_RE.sub("", value)
    if isinstance(value, list):
        return [_strip_yaml_ctrl(item) for item in value]
    if isinstance(value, dict):
        return {_strip_yaml_ctrl(k): _strip_yaml_ctrl(v) for k, v in value.items()}
    return value


def _yaml_frontmatter(data: dict[str, Any]) -> str:
    cleaned = _strip_yaml_ctrl(data)
    dumped = yaml.safe_dump(
        cleaned,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
        width=120,
    ).rstrip("\n")
    parsed = yaml.safe_load(dumped)
    if not isinstance(parsed, dict):
        raise ValueError("Rendered YAML frontmatter failed safe_load round-trip validation.")
    return f"---\n{dumped}\n---\n\n"


def _format_watermark(value: Any) -> str | None:
    if value is None:
        return None
    for attr in ("iso_format", "isoformat"):
        fn = getattr(value, attr, None)
        if callable(fn):
            formatted = fn()
            return str(formatted).strip() or None if formatted is not None else None
    text = str(value).strip()
    return text or None


def _is_observation(row: dict[str, Any]) -> bool:
    attrs = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
    contract = row.get("contract") or attrs.get(owner.prop("contract"))
    return contract == owner.contract("observation")


def _is_current(row: dict[str, Any]) -> bool:
    attrs = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
    if row.get("current") is False or attrs.get(owner.prop("current")) is False:
        return False
    if row.get("committed") is False or attrs.get(owner.prop("committed")) is False:
        return False
    if row.get("invalid_at") is not None or attrs.get("invalid_at") is not None:
        return False
    if row.get("expired_at") is not None or attrs.get("expired_at") is not None:
        return False
    if row.get("ended") is True or attrs.get(owner.prop("ended")) is True:
        return False
    for rel in row.get("relations") or []:
        if isinstance(rel, dict) and str(rel.get("how") or "").strip().lower() in ("suspended_by", "replaced_by"):
            return False
    return True


def _verified_evidence_list(spans: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for ev in spans or []:
        if isinstance(ev, dict) and ev.get("verbatim") is True and isinstance(ev.get("quote"), str) and ev["quote"].strip():
            out.append(ev)
    return out


def _owner_words(span: dict[str, Any]) -> bool:
    role = span.get("actor_role") or span.get("role")
    return (
        bool(span.get("quote"))
        and owner.is_owner_role(role)
        and not span.get("quoted")
        and span.get("verbatim") is True
    )


def _has_reviewed_owner_adoption(row: dict[str, Any], kind: str) -> bool:
    allowed_acts = ("adopted", "rejected") if kind == "DECISION" else ("adopted",)
    for entry in row.get("adoption") or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("reviewed") is not True:
            continue
        is_owner = entry.get("owner_act") is True or owner.is_owner_role(entry.get("by") or entry.get("actor"))
        act = str(entry.get("act") or entry.get("stance") or "").strip().lower()
        if not (is_owner and act in allowed_acts):
            continue
        ad_evidence = _verified_evidence_list(entry.get("evidence"))
        if any(_owner_words(span) for span in ad_evidence):
            return True
    return False


def _is_standing(row: dict[str, Any]) -> bool:
    """Only current, non-observation, non-proposed, owner-backed standing kinds belong under Current Standing."""
    if not _is_current(row) or _is_observation(row):
        return False
    kind = str(row.get("kind") or "").strip().upper()
    if kind not in STANDING_KINDS:
        return False
    stance = str(row.get("stance") or "").strip().lower()
    if stance in NON_STANDING_STANCES:
        return False
    actor_role = row.get("actor_role")
    authored_by = str(row.get("authored_by") or "").strip().lower()
    if owner.is_owner_role(actor_role) and authored_by not in ("assistant", "model", "imported"):
        return True
    return _has_reviewed_owner_adoption(row, kind)


def _verified_evidence(row: dict[str, Any]) -> list[dict[str, Any]]:
    return _verified_evidence_list(row.get("evidence"))


def _all_verified_evidence(row: dict[str, Any]) -> list[dict[str, Any]]:
    spans = list(_verified_evidence(row))
    for entry in row.get("adoption") or []:
        if isinstance(entry, dict):
            spans.extend(_verified_evidence_list(entry.get("evidence")))
    return spans


def _single_line(text: Any) -> str:
    return " ".join(str(text or "").split())


def _md_cell(text: Any) -> str:
    return _single_line(text).replace("\\", "\\\\").replace("|", "\\|")


def _md_link_label(text: Any, *, in_table: bool = False) -> str:
    escaped = _single_line(text).replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
    if in_table:
        escaped = escaped.replace("|", "\\|")
    return escaped


def _md_code(text: Any) -> str:
    cleaned = _single_line(text)
    max_run = max((len(m.group(0)) for m in re.finditer(r"`+", cleaned)), default=0)
    fence = "`" * (max_run + 1)
    if cleaned.startswith("`") or cleaned.endswith("`") or cleaned.startswith(" ") or cleaned.endswith(" "):
        return f"{fence} {cleaned} {fence}"
    return f"{fence}{cleaned}{fence}"


def _md_quote(quote: str) -> list[str]:
    lines = quote.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    out: list[str] = []
    for line in lines:
        safe = re.sub(r"`{3,}", lambda m: "\\`" * len(m.group(0)), line)
        safe = re.sub(r"~{3,}", lambda m: "\\~" * len(m.group(0)), safe)
        safe = safe.replace("[[", "\\[\\[").replace("]]", "\\]\\]")
        out.append(f"> {safe}" if safe else ">")
    return out


def _render_evidence_blocks(
    spans: list[dict[str, Any]],
    *,
    include_local_paths: bool = False,
    redact_quotes: bool = False,
) -> list[str]:
    lines: list[str] = []
    for ev in spans:
        ev_meta: list[str] = []
        if ev.get("speaker"):
            ev_meta.append(_single_line(ev["speaker"]))
        role = _single_line(ev.get("actor_role") or ev.get("role") or "")
        if role:
            ev_meta.append(f"role={role}")
        if ev.get("quoted"):
            ev_meta.append("quoted=true")
        container_role = _single_line(ev.get("container_role") or "")
        if container_role and container_role != role:
            ev_meta.append(f"container_role={container_role}")
        safe_ref = _safe_source_ref(ev.get("source_ref"), include_local_paths=include_local_paths)
        if safe_ref:
            ev_meta.append(f"source={_md_code(safe_ref[0])}")
        if ev.get("message") is not None:
            ev_meta.append(f"msg {ev['message']}")
        if ev.get("episode"):
            ev_meta.append(f"episode {_md_code(ev['episode'])}")
        lines.append("")
        if redact_quotes:
            lines.append("> _[Verbatim quote redacted by --redact-quotes]_")
        else:
            lines.extend(_md_quote(ev["quote"]))
        if ev_meta:
            lines.append(f"  - *Source ({', '.join(ev_meta)})*")
    return lines


def _format_relation(rel: Any) -> str:
    if isinstance(rel, dict):
        how = _single_line(rel.get("how") or rel.get("kind") or "relates_to")
        target = _single_line(rel.get("target") or rel.get("record") or rel.get("logical") or "")
        note = _single_line(rel.get("why") or rel.get("reason") or rel.get("note") or "")
        base = f"{_md_code(how)} -> {_md_code(target)}" if target else _md_code(how)
        return f"{base} ({note})" if note else base
    return _single_line(rel)


def _format_adoption(entry: Any) -> str:
    if not isinstance(entry, dict):
        return _single_line(entry)
    act = _single_line(entry.get("act") or entry.get("stance") or "unknown")
    by = _single_line(entry.get("by") or entry.get("actor") or "unknown")
    at = _single_line(entry.get("at") or "")
    reviewed = "reviewed" if entry.get("reviewed") is True else "unreviewed"
    origin = _single_line(entry.get("origin") or "")
    label = f"{act} by {by} ({reviewed})"
    if origin:
        label += f" via {origin}"
    if at:
        label += f" at {at}"
    if entry.get("owner_act") is True or owner.is_owner_role(entry.get("by") or entry.get("actor")):
        label += " [owner]"
    return label


def _render_record_md(
    row: dict[str, Any],
    *,
    include_local_paths: bool = False,
    redact_quotes: bool = False,
) -> list[str]:
    rec_id = _single_line(row.get("record") or row.get("uuid") or "record")
    kind = _single_line(row.get("kind") or "RECORD")
    statement = _single_line(row.get("statement") or "")
    lines = [f"### {_md_code(f'[{rec_id}]')} {kind}: {statement}", ""]

    if _is_observation(row):
        lines.append("- **Contract:** model-nominated observation (unadopted context, not standing owner authority)")

    actor = _single_line(row.get("actor") or "unknown")
    actor_role = _single_line(row.get("actor_role") or "unknown")
    authored_by = _single_line(row.get("authored_by") or "unknown")
    stance = _single_line(row.get("stance") or "unknown")
    extraction = row.get("extraction") if isinstance(row.get("extraction"), dict) else {}
    review_state = _single_line(extraction.get("review") or "unreviewed")

    attr_parts = [
        f"actor={actor} ({actor_role})",
        f"authored_by={authored_by}",
        f"stance={stance}",
        f"review={review_state}",
    ]
    decided_by = _single_line(row.get("decided_by") or "")
    decided_at = _single_line(row.get("decided_at") or "")
    if decided_by:
        decided = f"{decided_by} ({decided_at})" if decided_at else decided_by
        attr_parts.append(f"decided_by={decided}")
    lines.append(f"- **Attribution:** {'; '.join(attr_parts)}")

    valid_at = _single_line(row.get("valid_at") or "unknown")
    invalid_at = _single_line(row.get("invalid_at") or "")
    time_line = f"valid_at={valid_at}"
    if invalid_at:
        time_line += f"; invalid_at={invalid_at}"
    if row.get("current") is False:
        time_line += "; current=false"
    if row.get("ended") is True:
        time_line += "; ended=true"
    lines.append(f"- **Time:** {time_line}")

    logical = _single_line(row.get("logical") or "")
    safe_source = _safe_source_ref(row.get("source_ref"), include_local_paths=include_local_paths)
    if logical or safe_source:
        parts = []
        if logical:
            parts.append(f"logical={_md_code(logical)}")
        if safe_source:
            parts.append(f"source={_md_code(safe_source[0])}")
        lines.append(f"- **Provenance:** {'; '.join(parts)}")

    projects = [_single_line(p) for p in (row.get("project_names") or []) if _single_line(p)]
    if projects:
        lines.append(f"- **Projects:** {', '.join(projects)}")

    for label, key in (("Conditions", "conditions"), ("Reason", "reason"), ("Uncertainty", "uncertainty")):
        val = _single_line(row.get(key) or "")
        if val:
            lines.append(f"- **{label}:** {val}")

    adoption_entries = [a for a in (row.get("adoption") or []) if a]
    if adoption_entries:
        adoptions = [_format_adoption(a) for a in adoption_entries]
        lines.append(f"- **Adoption:** {'; '.join(adoptions)}")
        ad_spans: list[dict[str, Any]] = []
        for entry in adoption_entries:
            if isinstance(entry, dict):
                ad_spans.extend(_verified_evidence_list(entry.get("evidence")))
        if ad_spans:
            lines.append("- **Verified Adoption Evidence:**")
            lines.extend(_render_evidence_blocks(ad_spans, include_local_paths=include_local_paths, redact_quotes=redact_quotes))

    relations = [_format_relation(r) for r in (row.get("relations") or []) if r]
    if relations:
        lines.append(f"- **Supersession / Relations:** {'; '.join(relations)}")

    changes = [_format_relation(c) for c in (row.get("changes") or []) if c]
    if changes:
        lines.append(f"- **Recorded Changes:** {'; '.join(changes)}")

    evidence = _verified_evidence(row)
    if evidence:
        lines.append("- **Verified Verbatim Evidence:**")
        lines.extend(_render_evidence_blocks(evidence, include_local_paths=include_local_paths, redact_quotes=redact_quotes))
    else:
        lines.append("- **Verified Verbatim Evidence:** _None attached in this projection; inspect source episode directly before relying._")

    lines.append("")
    return lines


def _row_sort_key(row: dict[str, Any]) -> tuple[str, str, str]:
    # Deterministic newest-first by valid_at, then record id / uuid.
    return (
        str(row.get("valid_at") or ""),
        str(row.get("record") or ""),
        str(row.get("uuid") or ""),
    )


def _unique_sources(rows: list[dict[str, Any]], *, include_local_paths: bool = False) -> list[dict[str, str]]:
    seen: set[str] = set()
    out: list[dict[str, str]] = []
    for row in rows:
        refs = []
        if row.get("source_ref"):
            refs.append(row["source_ref"])
        for ev in _all_verified_evidence(row):
            if ev.get("source_ref"):
                refs.append(ev["source_ref"])
        for raw_ref in refs:
            safe_ref = _safe_source_ref(raw_ref, include_local_paths=include_local_paths)
            if safe_ref and safe_ref[1] not in seen:
                seen.add(safe_ref[1])
                out.append({"id": safe_ref[0], "resource": safe_ref[1]})
    return out


def _emit_rel_link(
    emitted_links: list[tuple[str, str]],
    source_rel: str,
    label: Any,
    href: str,
    *,
    in_table: bool = False,
) -> str:
    emitted_links.append((source_rel, href))
    return f"[{_md_link_label(label, in_table=in_table)}]({href})"


def _verify_bundle_links(files: dict[str, str], emitted_links: list[tuple[str, str]]) -> None:
    """Assert every emitted relative Markdown link is portable and resolves to an existing file in the bundle."""
    for rel, href in emitted_links:
        if not href or href.startswith("/") or "\\" in href or any(ch.isspace() for ch in href):
            raise ValueError(f"Non-portable relative Markdown link in {rel}: {href!r}")
        base_parts = rel.split("/")[:-1]
        resolved_parts = list(base_parts)
        for seg in href.split("/"):
            if seg in ("", "."):
                continue
            if seg == "..":
                if not resolved_parts:
                    raise ValueError(f"Broken relative link escaping bundle root in {rel}: {href}")
                resolved_parts.pop()
            else:
                resolved_parts.append(seg)
        target = "/".join(resolved_parts)
        if target not in files:
            raise ValueError(f"Broken relative Markdown link in {rel}: {href} -> {target}")


def build_bundle_files(
    rows: list[dict[str, Any]],
    *,
    group: str,
    fmt: str = "okf",
    project: str = "",
    include_history: bool = False,
    graph_watermark: str | None = None,
    generated_at: str | None = None,
    omitted_spans: int = 0,
    truncated: bool = False,
    tool_version: str | None = None,
    include_local_paths: bool = False,
    redact_quotes: bool = False,
    qmd_metadata: bool = False,
) -> tuple[dict[str, str], dict[str, Any]]:
    """Render deterministic relative-path Markdown/OKF files and export statistics from verified V1 claim rows."""
    if fmt not in FORMATS:
        raise ValueError(f"Unsupported export format {fmt!r}; expected one of {', '.join(FORMATS)}.")
    if not isinstance(group, str) or not group.strip():
        raise ValueError("A nonempty group name is required.")

    use_okf = fmt == "okf"
    now_iso = generated_at or datetime.now(timezone.utc).isoformat()
    date_prefix = _ISO_DATE_PREFIX_RE.match(now_iso)
    now_date = date_prefix.group(1) if date_prefix else datetime.now(timezone.utc).strftime("%Y-%m-%d")
    version = tool_version or _tool_version()
    generator_label = f"wary-engine/{version}"
    group_slug = _slug(group)

    sorted_rows = sorted(rows, key=_row_sort_key, reverse=True)
    by_subject_rows: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_subject_name: dict[str, str] = {}
    for row in sorted_rows:
        target_name = _single_line(row.get("target_name") or row.get("subject") or "Unknown Subject") or "Unknown Subject"
        target_uuid = str(row.get("target_node_uuid") or "").strip()
        subj_id = target_uuid or f"name:{target_name.lower()}"
        by_subject_rows[subj_id].append(row)
        by_subject_name.setdefault(subj_id, target_name)

    subject_entries: list[dict[str, Any]] = []
    project_buckets: dict[str, dict[str, Any]] = {}
    exported_timeline: list[tuple[dict[str, Any], str]] = []
    files: dict[str, str] = {}
    emitted_links: list[tuple[str, str]] = []

    total_standing = 0
    total_open = 0
    total_hist_exported = 0
    total_hist_omitted = 0
    computed_verified_spans = 0

    for subj_id in sorted(by_subject_rows, key=lambda sid: (by_subject_name[sid].lower(), sid)):
        subj_name = by_subject_name[subj_id]
        subj_rows = by_subject_rows[subj_id]
        standing = [r for r in subj_rows if _is_standing(r)]
        open_items = [r for r in subj_rows if _is_current(r) and not _is_standing(r)]
        historical = [r for r in subj_rows if not _is_current(r)]

        exported_rows = [*standing, *open_items, *(historical if include_history else [])]
        if not exported_rows:
            total_hist_omitted += len(historical)
            continue

        total_standing += len(standing)
        total_open += len(open_items)
        if include_history:
            total_hist_exported += len(historical)
        else:
            total_hist_omitted += len(historical)

        rel_path = _stable_relpath("subjects", subj_name, subj_id)
        if rel_path in files:
            raise ValueError(f"Duplicate subject export path collision for {subj_id!r}: {rel_path}")
        subj_verified_spans = 0
        for r in exported_rows:
            subj_verified_spans += len(_all_verified_evidence(r))
            exported_timeline.append((r, rel_path))
        computed_verified_spans += subj_verified_spans

        subj_projects_by_key: dict[str, str] = {}
        for r in exported_rows:
            for raw_p in r.get("project_names") or []:
                cleaned_p = _single_line(raw_p)
                if cleaned_p:
                    subj_projects_by_key.setdefault(cleaned_p.lower(), cleaned_p)
        subj_projects = sorted(subj_projects_by_key.values(), key=str.lower)
        subj_kinds = sorted({str(r.get("kind") or "") for r in exported_rows if r.get("kind")})
        review_states = sorted({
            str((r.get("extraction") or {}).get("review") or "unreviewed")
            for r in exported_rows
        })
        sources = _unique_sources(exported_rows, include_local_paths=include_local_paths)
        subj_tags = sorted({
            t for t in (*(_obsidian_tag(k) for k in subj_kinds), *(_obsidian_tag(p) for p in subj_projects))
            if t
        })
        subj_status = "stable" if standing else ("draft" if open_items else "deprecated")
        subj_digest = hashlib.sha256(subj_id.encode("utf-8")).hexdigest()[:8]
        subj_resource = f"wary://group/{group_slug}/subject/{_slug(subj_id, max_len=48)}-{subj_digest}"

        body: list[str] = []
        if use_okf:
            fm: dict[str, Any] = {
                "type": "Subject",
                "title": subj_name,
                "description": (
                    f"Read-only Wary Engine projection for {subj_name}: "
                    f"{len(standing)} standing, {len(open_items)} open/proposal"
                    + (f", {len(historical)} historical." if include_history and historical else ".")
                ),
                "tags": subj_tags,
                "resource": subj_resource,
                "status": subj_status,
                "sources": sources,
                "generated": {"by": generator_label, "at": now_iso},
                "x-wary-export": True,
                "x-wary-read-only": True,
                "x-wary-group": group,
                "x-wary-subject-id": subj_id,
                "x-wary-review-states": review_states,
            }
            if subj_verified_spans > 0:
                fm["verified"] = [{"by": "process:wary-span-verifier", "at": now_iso}]
                fm["x-wary-verified-spans"] = subj_verified_spans
            if graph_watermark:
                fm["x-wary-graph-watermark"] = graph_watermark
            if qmd_metadata:
                fm["qmd"] = {"metadata": {"group": group, "type": "Subject", "status": subj_status, "subject": subj_name}}
            body.append(_yaml_frontmatter(fm))
        else:
            md_fm: dict[str, Any] = {
                "title": subj_name,
                "type": "Subject",
                "date": now_date,
                "status": subj_status,
                "tags": subj_tags,
                "x-wary-export": True,
                "wary_export": True,
                "wary_read_only": True,
                "wary_group": group,
                "wary_subject_id": subj_id,
                "wary_verified_spans": subj_verified_spans,
            }
            if graph_watermark:
                md_fm["wary_graph_watermark"] = graph_watermark
            if qmd_metadata:
                md_fm["qmd"] = {"metadata": {"group": group, "type": "Subject", "status": subj_status, "subject": subj_name}}
            body.append(_yaml_frontmatter(md_fm))

        body.extend([
            f"# {subj_name}",
            "",
            "> **Read-only projection:** Canonical state lives in Wary Engine (Neo4j + SHA-256 byte-pinned transcripts). "
            "Edits to this Markdown file are not written back into memory.",
            "",
        ])
        if subj_projects:
            proj_links = []
            for p_name in subj_projects:
                p_rel = _stable_relpath("projects", p_name, f"project:{p_name.lower()}")
                proj_links.append(_emit_rel_link(emitted_links, rel_path, p_name, f"../{p_rel}"))
            body.append(f"**Projects:** {', '.join(proj_links)}")
            body.append("")

        body.append("## Current Standing")
        body.append("")
        if standing:
            for r in standing:
                body.extend(_render_record_md(r, include_local_paths=include_local_paths, redact_quotes=redact_quotes))
        else:
            body.append("_No current governing decisions, requirements, corrections, or principles for this subject._")
            body.append("")

        body.append("## Proposals, Questions & Open Context")
        body.append("")
        if open_items:
            body.append("_Unadopted proposals, options, hypotheses, and context below are not binding owner decisions unless separately adopted._")
            body.append("")
            for r in open_items:
                body.extend(_render_record_md(r, include_local_paths=include_local_paths, redact_quotes=redact_quotes))
        else:
            body.append("_None recorded in this export._")
            body.append("")

        if include_history:
            body.append("## Superseded & Historical")
            body.append("")
            if historical:
                for r in historical:
                    body.extend(_render_record_md(r, include_local_paths=include_local_paths, redact_quotes=redact_quotes))
            else:
                body.append("_No superseded or historical records in this export._")
                body.append("")
        elif historical:
            body.append(f"_Note: {len(historical)} superseded/historical record(s) omitted; re-run with `--include-history` to include them._")
            body.append("")

        files[rel_path] = "\n".join(body).rstrip("\n") + "\n"
        entry = {
            "subject": subj_name,
            "subject_id": subj_id,
            "path": rel_path,
            "standing": len(standing),
            "open": len(open_items),
            "historical": len(historical) if include_history else 0,
            "projects": subj_projects,
        }
        subject_entries.append(entry)

        for p_name in subj_projects:
            p_key = p_name.lower()
            bucket = project_buckets.setdefault(
                p_key,
                {
                    "name": p_name,
                    "path": _stable_relpath("projects", p_name, f"project:{p_key}"),
                    "subjects": [],
                    "standing_rows": [],
                    "open_rows": [],
                    "historical_rows": [],
                },
            )
            bucket["subjects"].append(entry)
            for r in standing:
                row_pkeys = {_single_line(p).lower() for p in (r.get("project_names") or []) if _single_line(p)}
                if p_key in row_pkeys:
                    bucket["standing_rows"].append((r, rel_path))
            for r in open_items:
                row_pkeys = {_single_line(p).lower() for p in (r.get("project_names") or []) if _single_line(p)}
                if p_key in row_pkeys:
                    bucket["open_rows"].append((r, rel_path))
            if include_history:
                for r in historical:
                    row_pkeys = {_single_line(p).lower() for p in (r.get("project_names") or []) if _single_line(p)}
                    if p_key in row_pkeys:
                        bucket["historical_rows"].append((r, rel_path))

    # Sub-index: subjects/index.md (OKF v0.3 forbids frontmatter on subdirectory index.md files)
    subj_idx: list[str] = [
        "# Subjects",
        "",
        "| Subject | Standing | Open / Proposals | Historical | File |",
        "| :--- | ---: | ---: | ---: | :--- |",
    ]
    if subject_entries:
        for entry in subject_entries:
            fname = Path(entry["path"]).name
            subj_link = _emit_rel_link(emitted_links, "subjects/index.md", entry["subject"], fname, in_table=True)
            subj_idx.append(
                f"| {subj_link} | {entry['standing']} | {entry['open']} | {entry['historical']} | {_md_code(fname)} |"
            )
    else:
        subj_idx.append("| _None exported_ | 0 | 0 | 0 | - |")
    subj_idx.append("")
    files["subjects/index.md"] = "\n".join(subj_idx)

    # Project concept pages + projects/index.md
    project_entries: list[dict[str, Any]] = []
    for p_key in sorted(project_buckets, key=lambda k: project_buckets[k]["name"].lower()):
        bucket = project_buckets[p_key]
        p_name = bucket["name"]
        p_rel = bucket["path"]
        p_rows = [r for r, _ in (*bucket["standing_rows"], *bucket["open_rows"], *bucket["historical_rows"])]
        p_tags = sorted({t for t in ("project", _obsidian_tag(p_name)) if t})
        p_status = "stable" if bucket["standing_rows"] else ("draft" if bucket["open_rows"] else "deprecated")
        p_digest = hashlib.sha256(f"project:{p_key}".encode("utf-8")).hexdigest()[:8]
        p_resource = f"wary://group/{group_slug}/project/{_slug(p_name, max_len=48)}-{p_digest}"
        p_verified_spans = sum(len(_all_verified_evidence(r)) for r in p_rows)
        p_lines: list[str] = []
        if use_okf:
            p_fm: dict[str, Any] = {
                "type": "Project",
                "title": p_name,
                "description": (
                    f"Read-only Wary Engine project rollup for {p_name}: "
                    f"{len(bucket['standing_rows'])} standing, {len(bucket['open_rows'])} open/proposal records "
                    f"across {len(bucket['subjects'])} subject(s)."
                ),
                "tags": p_tags,
                "resource": p_resource,
                "status": p_status,
                "sources": _unique_sources(p_rows, include_local_paths=include_local_paths),
                "generated": {"by": generator_label, "at": now_iso},
                "x-wary-export": True,
                "x-wary-read-only": True,
                "x-wary-group": group,
            }
            if p_verified_spans > 0:
                p_fm["verified"] = [{"by": "process:wary-span-verifier", "at": now_iso}]
                p_fm["x-wary-verified-spans"] = p_verified_spans
            if graph_watermark:
                p_fm["x-wary-graph-watermark"] = graph_watermark
            if qmd_metadata:
                p_fm["qmd"] = {"metadata": {"group": group, "type": "Project", "status": p_status, "project": p_name}}
            p_lines.append(_yaml_frontmatter(p_fm))
        else:
            p_md_fm: dict[str, Any] = {
                "title": p_name,
                "type": "Project",
                "date": now_date,
                "status": p_status,
                "tags": p_tags,
                "x-wary-export": True,
                "wary_export": True,
                "wary_read_only": True,
                "wary_group": group,
                "wary_project": p_name,
            }
            if graph_watermark:
                p_md_fm["wary_graph_watermark"] = graph_watermark
            if qmd_metadata:
                p_md_fm["qmd"] = {"metadata": {"group": group, "type": "Project", "status": p_status, "project": p_name}}
            p_lines.append(_yaml_frontmatter(p_md_fm))

        p_lines.extend([
            f"# Project: {_single_line(p_name)}",
            "",
            "> **Read-only projection:** Canonical state lives in Wary Engine (Neo4j + SHA-256 byte-pinned transcripts).",
            "",
            "## Linked Subjects",
            "",
        ])
        for s_entry in sorted(bucket["subjects"], key=lambda e: e["subject"].lower()):
            s_link = _emit_rel_link(emitted_links, p_rel, s_entry["subject"], f"../{s_entry['path']}")
            p_lines.append(
                f"- {s_link} ({s_entry['standing']} standing, {s_entry['open']} open)"
            )
        p_lines.extend(["", "## Current Standing Highlights", ""])
        if bucket["standing_rows"]:
            for r, s_rel in bucket["standing_rows"][:50]:
                rec_id = _single_line(r.get("record") or r.get("uuid") or "record")
                kind = _single_line(r.get("kind") or "RECORD")
                stmt = _single_line(r.get("statement") or "")
                subj_link = _emit_rel_link(emitted_links, p_rel, r.get("target_name") or r.get("subject") or "", f"../{s_rel}")
                p_lines.append(f"- {_md_code(f'[{rec_id}]')} **{kind}** ({subj_link}): {stmt}")
        else:
            p_lines.append("_No current standing records tagged with this project._")
        p_lines.append("")
        files[p_rel] = "\n".join(p_lines)
        project_entries.append({
            "project": p_name,
            "path": p_rel,
            "subjects": len(bucket["subjects"]),
            "standing": len(bucket["standing_rows"]),
            "open": len(bucket["open_rows"]),
        })

    if project_entries:
        # OKF v0.3 forbids YAML frontmatter on subdirectory index.md files.
        proj_idx: list[str] = [
            "# Projects",
            "",
            "| Project | Subjects | Standing | Open / Proposals | File |",
            "| :--- | ---: | ---: | ---: | :--- |",
        ]
        for p_entry in project_entries:
            fname = Path(p_entry["path"]).name
            proj_link = _emit_rel_link(emitted_links, "projects/index.md", p_entry["project"], fname, in_table=True)
            proj_idx.append(
                f"| {proj_link} | {p_entry['subjects']} | {p_entry['standing']} | {p_entry['open']} | {_md_code(fname)} |"
            )
        proj_idx.append("")
        files["projects/index.md"] = "\n".join(proj_idx)

    # Reverse-chronological log.md (OKF v0.3: no frontmatter, ## YYYY-MM-DD headings)
    log_lines: list[str] = [
        "# Chronological Record Log",
        "",
    ]
    exported_timeline.sort(key=lambda pair: _row_sort_key(pair[0]), reverse=True)
    if exported_timeline:
        by_day: dict[str, list[tuple[dict[str, Any], str]]] = defaultdict(list)
        for pair in exported_timeline:
            raw_valid = _single_line(pair[0].get("valid_at") or "")
            m = _ISO_DATE_PREFIX_RE.match(raw_valid)
            day = m.group(1) if m else "Undated"
            by_day[day].append(pair)
        dated_days = sorted((d for d in by_day if d != "Undated"), reverse=True)
        ordered_days = [*dated_days, *(["Undated"] if "Undated" in by_day else [])]
        for day in ordered_days:
            log_lines.append(f"## {day}")
            log_lines.append("")
            for r, s_rel in by_day[day]:
                kind = _single_line(r.get("kind") or "RECORD")
                subj_link = _emit_rel_link(emitted_links, "log.md", r.get("target_name") or r.get("subject") or "Unknown", s_rel)
                actor = _single_line(r.get("actor") or "unknown")
                stance = _single_line(r.get("stance") or "unknown")
                rec_id = _single_line(r.get("record") or r.get("uuid") or "record")
                raw_stmt = _single_line(r.get("statement") or "")
                if len(raw_stmt) > 160:
                    raw_stmt = raw_stmt[:157] + "..."
                log_lines.append(
                    f"- {_md_code(f'[{rec_id}]')} **{kind}** ({subj_link}) | {actor} ({stance}): {raw_stmt}"
                )
            log_lines.append("")
    else:
        log_lines.extend(["_No records exported._", ""])
    files["log.md"] = "\n".join(log_lines)

    # Root index.md (OKF v0.3: sole file carrying okf_version, MUST NOT carry `type:`)
    records_exported = total_standing + total_open + total_hist_exported
    final_verified_spans = computed_verified_spans
    root_lines: list[str] = []
    if use_okf:
        root_fm: dict[str, Any] = {
            "okf_version": OKF_VERSION,
            "title": f"Wary Engine Memory Export ({group})",
            "description": (
                "One-way read-only Open Knowledge Format projection of span-verified Wary Engine memory records."
            ),
            "x-wary-export": True,
            "x-wary-read-only": True,
            "x-wary-group": group,
            "x-wary-export-schema": MANIFEST_SCHEMA,
            "x-wary-include-history": bool(include_history),
            "x-wary-generated-by": generator_label,
            "x-wary-generated-at": now_iso,
            "x-wary-counts": {
                "records_exported": records_exported,
                "current_standing": total_standing,
                "open_context": total_open,
                "historical_exported": total_hist_exported,
                "historical_omitted": total_hist_omitted,
                "subject_files": len(subject_entries),
                "project_files": len(project_entries),
                "verified_spans": final_verified_spans,
                "scanned_omitted_spans": omitted_spans,
            },
        }
        if project:
            root_fm["x-wary-project-scope"] = project
        if graph_watermark:
            root_fm["x-wary-graph-watermark"] = graph_watermark
        root_lines.append(_yaml_frontmatter(root_fm))
    else:
        root_md_fm: dict[str, Any] = {
            "title": f"Wary Engine Memory Export ({group})",
            "type": "index",
            "date": now_date,
            "status": "stable",
            "x-wary-export": True,
            "wary_export": True,
            "wary_read_only": True,
            "wary_group": group,
            "wary_export_schema": MANIFEST_SCHEMA,
            "wary_records_exported": records_exported,
        }
        if project:
            root_md_fm["wary_project_scope"] = project
        if graph_watermark:
            root_md_fm["wary_graph_watermark"] = graph_watermark
        root_lines.append(_yaml_frontmatter(root_md_fm))

    root_lines.extend([
        f"# Wary Engine Memory Export: `{group}`",
        "",
        "> **One-way read-only projection:** Neo4j and your SHA-256 byte-pinned transcripts remain the sole source of truth. "
        "Inspect, search, or `git diff` these files freely; manual edits here are never synced back into Wary Engine. "
        "A fail-safe `.gitignore` (`*`) is written alongside this export to prevent accidental Git pushes."
        + (
            " Obsidian Reading/Source mode and Graph View preserve OKF `v0.3` metadata intact; "
            "use `--format markdown` if you prefer flat Obsidian Properties/Bases frontmatter."
            if use_okf
            else ""
        ),
        "",
        "## Export Summary",
        "",
        f"- **Format:** `{fmt}`" + (f" (OKF `{OKF_VERSION}`)" if use_okf else " (flat Obsidian frontmatter)"),
        f"- **Group:** `{group}`",
    ])
    if project:
        root_lines.append(f"- **Project scope:** `{project}`")
    if graph_watermark:
        root_lines.append(f"- **Graph watermark:** `{graph_watermark}`")
    root_lines.extend([
        f"- **Generated:** `{now_iso}` by `{generator_label}`",
        f"- **Records exported:** `{records_exported}` "
        f"(`{total_standing}` current standing, `{total_open}` open/proposals, `{total_hist_exported}` historical exported, `{total_hist_omitted}` historical omitted)",
        f"- **Span verification:** `{final_verified_spans}` code-checked verbatim span(s) attached; `{omitted_spans}` span(s) omitted on re-verification",
    ])
    if truncated:
        root_lines.append("- **Coverage warning:** Export hit `--max-records` limit and is partial; re-run with a higher `--max-records` or `--all`.")
    root_lines.extend([
        "",
        "## Navigation",
        "",
        f"- {_emit_rel_link(emitted_links, 'index.md', f'Subjects ({len(subject_entries)})', 'subjects/index.md')}",
    ])
    if project_entries:
        root_lines.append(
            f"- {_emit_rel_link(emitted_links, 'index.md', f'Projects ({len(project_entries)})', 'projects/index.md')}"
        )
    root_lines.extend([
        f"- {_emit_rel_link(emitted_links, 'index.md', f'Chronological Log ({records_exported})', 'log.md')}",
        "",
    ])
    files["index.md"] = "\n".join(root_lines)
    files[".gitignore"] = _EXPORT_GITIGNORE

    _verify_bundle_links(files, emitted_links)

    markdown_file_count = sum(1 for k in files if k.endswith(".md"))
    stats = {
        "format": fmt,
        "okf_version": OKF_VERSION if use_okf else None,
        "group": group,
        "project": project or None,
        "graph_watermark": graph_watermark,
        "generated_at": now_iso,
        "include_history": bool(include_history),
        "records_examined": len(rows),
        "records_exported": records_exported,
        "current_standing": total_standing,
        "open_context": total_open,
        "historical_exported": total_hist_exported,
        "historical_omitted": total_hist_omitted,
        "subject_files": len(subject_entries),
        "project_files": len(project_entries),
        "total_markdown_files": markdown_file_count,
        "verified_spans": final_verified_spans,
        "omitted_spans": omitted_spans,
        "truncated": bool(truncated),
    }
    return files, stats


def screen_bundle_files(files: dict[str, str], *, screen_path: Path | None = None) -> list[dict[str, Any]]:
    """Run fail-closed Scrub rules across rendered bundle text without echoing confidential rule terms."""
    explicit_path: Path | None = None
    if screen_path is not None:
        explicit_path = Path(screen_path).expanduser()
        if not explicit_path.is_file():
            raise scrub.ScreenConfigurationError(
                "Configured --screen-path does not exist or is not a readable file."
            )
    loaded = scrub.ScreenList.load(explicit_path)
    if loaded.rule_count == 0 and not loaded.allow_empty_policy:
        if not loaded.file_found:
            raise scrub.ScreenConfigurationError(
                "No screening rules file found (data/screen.txt). Configure local rules or confirm "
                "`policy: no-confidential-rules` before running `wary export --screen`."
            )
        raise scrub.ScreenConfigurationError(
            "Screening rules file has zero active rules. Add confidential names/patterns or "
            "`policy: no-confidential-rules` before running `wary export --screen`."
        )
    flagged: list[dict[str, Any]] = []
    for rel, content in sorted(files.items()):
        result = scrub.screen(f"{rel}\n{content}", loaded)
        if result.flagged:
            flagged.append({
                "path": rel,
                "hit_count": len(result.codes) + len(result.names) + len(result.patterns),
            })
    return flagged


def _is_symlink_or_junction(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junc = getattr(path, "is_junction", None)
    if callable(is_junc):
        try:
            if is_junc():
                return True
        except OSError:
            pass
    if os.name == "nt":
        try:
            st = os.lstat(path)
            tag = getattr(st, "st_reparse_tag", 0)
            if tag in (
                getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C),
                getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003),
            ):
                return True
        except OSError:
            return False
    return False


def _validate_path_segment(segment: str, *, context: str) -> None:
    if not segment or segment in (".", ".."):
        raise ValueError(f"Unsafe path segment {segment!r} in {context}")
    if _CTRL_CHARS_RE.search(segment) or "\\" in segment or "/" in segment or ":" in segment:
        raise ValueError(f"Disallowed characters in path segment {segment!r} ({context})")
    if segment.endswith(".") or segment.endswith(" "):
        raise ValueError(f"Trailing dot or space disallowed in path segment {segment!r} ({context})")
    stem = segment.split(".", 1)[0]
    if _WINDOWS_RESERVED_STEM_RE.match(stem):
        raise ValueError(f"Windows reserved device name disallowed in path segment {segment!r} ({context})")


def _validate_rel_path(rel: Any, *, context: str) -> Path:
    if not isinstance(rel, str) or not rel or "\\" in rel or _CTRL_CHARS_RE.search(rel):
        raise ValueError(f"Unsafe relative path in {context}: {rel!r}")
    if len(rel) > _MAX_RELPATH_LEN:
        raise ValueError(f"Relative path exceeds {_MAX_RELPATH_LEN} characters in {context}: {rel!r}")
    if rel.startswith("/") or rel.endswith("/"):
        raise ValueError(f"Relative path must not start or end with '/' in {context}: {rel!r}")
    parts = rel.split("/")
    for part in parts:
        _validate_path_segment(part, context=context)
        if part.lower() == ".git":
            raise ValueError(f"Refusing to target .git path in {context}: {rel!r}")
    if parts[-1] in (MANIFEST_NAME, f"{MANIFEST_NAME}.tmp") or parts[-1].startswith(".wary-tmp-"):
        raise ValueError(f"Refusing to target export manifest or staging path in {context}: {rel!r}")
    rel_path = Path(*parts)
    if rel_path.is_absolute() or rel_path.drive:
        raise ValueError(f"Absolute or drive-qualified path disallowed in {context}: {rel!r}")
    return rel_path


def _assert_no_symlink_components(dest: Path, rel_path: Path) -> Path:
    walk = dest
    for part in rel_path.parts:
        walk = walk / part
        if _is_symlink_or_junction(walk):
            raise ValueError(f"Refusing to traverse or modify symlink/junction inside export directory: {walk}")
    resolved = walk.resolve()
    if not resolved.is_relative_to(dest):
        raise ValueError(f"Export path escapes output directory: {rel_path}")
    return walk


def _assert_safe_output_dir(out_dir: Path) -> Path:
    raw = Path(out_dir).expanduser()
    if _CTRL_CHARS_RE.search(str(raw)):
        raise ValueError("Export output directory contains disallowed control characters.")
    if _is_symlink_or_junction(raw):
        raise ValueError(f"Refusing to export into a symlink or junction directory: {raw}")
    anchor_parts = Path(raw.anchor).parts if raw.anchor else ()
    for part in raw.parts[len(anchor_parts):]:
        if part in ("", ".", ".."):
            continue
        _validate_path_segment(part, context="export output directory")
    resolved = raw.resolve()
    try:
        state_root = owner.ROOT.resolve()
    except Exception:
        state_root = None
    if state_root is not None:
        if resolved == state_root or resolved == (state_root / "data").resolve():
            raise ValueError(
                f"Refusing to export directly into Wary state root ({resolved}); choose a separate output folder."
            )
        for sub in _FORBIDDEN_STATE_SUBDIRS:
            protected = (state_root / sub).resolve()
            if resolved == protected or resolved.is_relative_to(protected):
                raise ValueError(
                    f"Refusing to export into protected Wary state directory ({protected}); choose a separate output folder."
                )
    return resolved


def write_bundle(
    files: dict[str, str],
    out_dir: Path,
    *,
    group: str,
    fmt: str,
    generated_at: str,
    graph_watermark: str | None = None,
    overwrite: bool = False,
    overwrite_modified: bool = False,
    stats: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Write rendered bundle files safely to `out_dir`, tracking owned paths in `.wary-export-manifest.json`."""
    dest = _assert_safe_output_dir(out_dir)
    manifest_path = dest / MANIFEST_NAME
    manifest_tmp = dest / f"{MANIFEST_NAME}.tmp"
    prior_owned: list[tuple[str, Path, str | None]] = []

    if dest.exists():
        if not dest.is_dir():
            raise ValueError(f"Export destination exists and is not a directory: {dest}")
        if _is_symlink_or_junction(manifest_path) or _is_symlink_or_junction(manifest_tmp):
            raise ValueError(f"Refusing to read or overwrite symlinked manifest inside export directory: {dest}")
        existing_entries = [p for p in dest.iterdir() if p.name != ".git"]
        if existing_entries:
            if not manifest_path.is_file():
                raise FileExistsError(
                    f"Destination directory is not empty and lacks {MANIFEST_NAME}: {dest}. "
                    "Choose an empty folder so unrelated files are never overwritten."
                )
            if not overwrite and not overwrite_modified:
                raise FileExistsError(
                    f"Destination already contains a Wary export ({manifest_path}); pass --overwrite to refresh it."
                )
            prior_doc = json.loads(manifest_path.read_text(encoding="utf-8"))
            if not isinstance(prior_doc, dict) or prior_doc.get("schema") != MANIFEST_SCHEMA or not isinstance(prior_doc.get("files"), dict):
                raise ValueError(f"Existing {MANIFEST_NAME} is not a recognized {MANIFEST_SCHEMA} receipt.")
            seen_prior_lower: set[str] = set()
            for rel, prior_hash in prior_doc["files"].items():
                rel_path = _validate_rel_path(rel, context=MANIFEST_NAME)
                lowered = rel.lower()
                if lowered in seen_prior_lower:
                    raise ValueError(f"Case-colliding path in existing {MANIFEST_NAME}: {rel!r}")
                seen_prior_lower.add(lowered)
                prior_owned.append((rel, rel_path, prior_hash if isinstance(prior_hash, str) else None))

    # Validate every target path and every prior owned path BEFORE mutating anything on disk.
    prior_hashes_by_lower: dict[str, str | None] = {
        old_rel.lower(): expected_hash for old_rel, _, expected_hash in prior_owned
    }
    validated_targets: dict[str, Path] = {}
    seen_target_lower: set[str] = set()
    human_modified: set[str] = set()
    for rel in sorted(files):
        rel_path = _validate_rel_path(rel, context="export bundle")
        lowered = rel.lower()
        if lowered in seen_target_lower:
            raise ValueError(f"Case-colliding relative export path: {rel!r}")
        seen_target_lower.add(lowered)
        target = _assert_no_symlink_components(dest, rel_path)
        tmp_target = target.parent / f".wary-tmp-{target.name}"
        if _is_symlink_or_junction(tmp_target):
            raise ValueError(f"Refusing to write symlinked staging file inside export directory: {tmp_target}")
        if target.exists():
            if target.is_dir():
                raise ValueError(f"Export target path collides with existing directory: {target}")
            if lowered not in prior_hashes_by_lower:
                human_modified.add(rel)
        validated_targets[rel] = target

    validated_stale: list[Path] = []
    for old_rel, old_rel_path, expected_hash in prior_owned:
        old_target = _assert_no_symlink_components(dest, old_rel_path)
        if old_target.exists() and old_target.is_file() and not _is_symlink_or_junction(old_target):
            if not expected_hash:
                human_modified.add(old_rel)
            else:
                actual_hash = _sha256_bytes(old_target.read_bytes())
                if actual_hash != expected_hash:
                    human_modified.add(old_rel)
        if old_rel.lower() not in seen_target_lower:
            validated_stale.append(old_target)

    if human_modified and not overwrite_modified:
        raise FileExistsError(
            f"Refusing to overwrite {len(human_modified)} locally modified or untracked file(s) inside {dest}; "
            "back up your manual edits or pass --overwrite-modified."
        )

    if not dest.exists():
        dest.mkdir(parents=True, exist_ok=True)
    if _is_symlink_or_junction(manifest_path) or _is_symlink_or_junction(manifest_tmp):
        raise ValueError(f"Refusing to write symlinked manifest inside export directory: {dest}")

    from wary.intake.process_lock import atomic_write_bytes, atomic_write_text

    # Stage/write every new or updated target file atomically BEFORE pruning stale files.
    file_hashes: dict[str, str] = {}
    for rel, target in validated_targets.items():
        target.parent.mkdir(parents=True, exist_ok=True)
        if _is_symlink_or_junction(target):
            raise ValueError(f"Refusing to overwrite symlink inside export directory: {target}")
        raw_bytes = files[rel].replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")
        atomic_write_bytes(target, raw_bytes)
        file_hashes[rel] = _sha256_bytes(raw_bytes)

    # Remove stale files that were owned by the prior Wary export only after all new files succeeded.
    removed_stale = 0
    for old_target in validated_stale:
        if old_target.exists() and old_target.is_file() and not _is_symlink_or_junction(old_target):
            old_target.unlink()
            removed_stale += 1

    manifest_doc = {
        "schema": MANIFEST_SCHEMA,
        "read_only_projection": True,
        "x_wary_export": True,
        "format": fmt,
        "okf_version": OKF_VERSION if fmt == "okf" else None,
        "group": group,
        "graph_watermark": graph_watermark,
        "generated_at": generated_at,
        "file_count": len(file_hashes),
        "files": file_hashes,
    }
    atomic_write_text(manifest_path, json.dumps(manifest_doc, indent=2, ensure_ascii=False) + "\n")

    receipt = dict(stats or {})
    receipt.update({
        "out_dir": str(dest),
        "manifest_path": str(manifest_path),
        "written_files": len(file_hashes),
        "removed_stale_files": removed_stale,
        "read_only_projection": True,
    })
    return receipt


class _DatabaseBoundReadDriver:
    """Thin read-only Neo4j AsyncDriver adapter that pins `database_` and forces `routing_='r'` on every query."""

    def __init__(self, driver: Any, database: str):
        self._driver = driver
        self._database = database

    async def execute_query(self, query: str, **kwargs: Any):
        params = {k: v for k, v in kwargs.items() if k not in ("routing_", "database_")}
        return await self._driver.execute_query(query, database_=self._database, routing_="r", **params)


async def load_export_records(
    driver: Any,
    group: str,
    *,
    project: str = "",
    kinds: list[str] | None = None,
    max_records: int | None = DEFAULT_MAX_RECORDS,
    page_size: int = MAX_PAGE_SIZE,
) -> dict[str, Any]:
    """Read paginated, span-verified V1 records plus group watermark strictly via read-only Cypher."""
    if not isinstance(group, str) or not group.strip() or group != group.strip() or "\x00" in group:
        raise ValueError("A nonempty pinned graph group is required.")
    if max_records is not None and max_records < 1:
        raise ValueError("max_records must be >= 1 or None for unlimited export.")
    step = max(1, min(int(page_size), MAX_PAGE_SIZE))

    wm_rows, _, _ = await driver.execute_query(
        "MATCH (n {group_id:$group}) RETURN count(n) AS n, max(n.created_at) AS latest_created_at",
        group=group,
        routing_="r",
    )
    wm_row = wm_rows[0] if wm_rows else None
    wm_get = wm_row.get if (wm_row is not None and hasattr(wm_row, "get")) else (lambda k, d=None: d)
    graph_watermark = _format_watermark(wm_get("latest_created_at"))
    group_nodes = int(wm_get("n") or 0)

    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    verified_spans = 0
    omitted_spans = 0
    project_scope_summary = None
    offset = 0
    truncated = False

    while True:
        remaining = step if max_records is None else min(step, max_records - len(rows))
        if remaining <= 0:
            break
        page = await brief_data.load_brief_records(
            driver,
            group,
            project=project,
            kinds=kinds,
            limit=remaining,
            offset=offset,
        )
        batch = page["rows"]
        cov = page["coverage"]
        for row in batch:
            row_key = str(row.get("uuid") or row.get("record") or "").strip()
            if row_key and row_key in seen_ids:
                continue
            if row_key:
                seen_ids.add(row_key)
            rows.append(row)
        verified_spans += int(cov.get("verified_spans") or 0)
        omitted_spans += int(cov.get("omitted_spans") or 0)
        if project_scope_summary is None and cov.get("project_scope") is not None:
            project_scope_summary = cov["project_scope"]
        offset += len(batch)
        if not page["truncated"] or not batch:
            truncated = False
            break
        if max_records is not None and len(rows) >= max_records:
            truncated = True
            break

    return {
        "group": group,
        "group_nodes": group_nodes,
        "graph_watermark": graph_watermark,
        "project_scope": project_scope_summary,
        "rows": rows,
        "verified_spans": verified_spans,
        "omitted_spans": omitted_spans,
        "truncated": truncated,
    }


async def export_from_driver(
    driver: Any,
    group: str,
    out_dir: Path,
    *,
    fmt: str = "okf",
    project: str = "",
    kinds: list[str] | None = None,
    include_history: bool = False,
    max_records: int | None = DEFAULT_MAX_RECORDS,
    overwrite: bool = False,
    overwrite_modified: bool = False,
    apply_screen: bool = False,
    screen_path: Path | None = None,
    include_local_paths: bool = False,
    redact_quotes: bool = False,
    qmd_metadata: bool = False,
) -> dict[str, Any]:
    loaded = await load_export_records(
        driver,
        group,
        project=project,
        kinds=kinds,
        max_records=max_records,
    )
    files, stats = build_bundle_files(
        loaded["rows"],
        group=group,
        fmt=fmt,
        project=project,
        include_history=include_history,
        graph_watermark=loaded["graph_watermark"],
        omitted_spans=loaded["omitted_spans"],
        truncated=loaded["truncated"],
        include_local_paths=include_local_paths,
        redact_quotes=redact_quotes,
        qmd_metadata=qmd_metadata,
    )
    if apply_screen or screen_path is not None:
        flagged = screen_bundle_files(files, screen_path=screen_path)
        if flagged:
            total_hits = sum(int(item.get("hit_count") or 0) for item in flagged)
            raise ValueError(
                f"Export halted by confidential screening ({len(flagged)} file(s), {total_hits} rule match(es)). "
                "Narrow --project or review data/screen.txt before exporting."
            )
    return write_bundle(
        files,
        out_dir,
        group=group,
        fmt=fmt,
        generated_at=stats["generated_at"],
        graph_watermark=loaded["graph_watermark"],
        overwrite=overwrite,
        overwrite_modified=overwrite_modified,
        stats=stats,
    )


def _parse_kinds(raw: str | None) -> list[str] | None:
    if not raw or not raw.strip():
        return None
    allowed = set(records.LIBRARIAN_KINDS) | STANDING_KINDS | OPEN_KINDS
    chosen: list[str] = []
    for token in raw.split(","):
        kind = token.strip().upper()
        if not kind:
            continue
        if kind not in allowed:
            raise ValueError(f"Unknown record kind {kind!r}; expected values such as DECISION, CORRECTION, REQUIREMENT, PROPOSAL.")
        if kind not in chosen:
            chosen.append(kind)
    return chosen or None


async def _run_live_export(args: argparse.Namespace) -> dict[str, Any]:
    from neo4j import AsyncGraphDatabase

    cfg = owner.neo4j_settings()
    if not cfg.get("password"):
        raise ValueError("Neo4j password is not configured; run `wary setup --secrets --window --key NEO4J_PASSWORD`.")
    group = (args.group or owner.default_group() or "").strip()
    if not group:
        raise ValueError("No graph group configured; pass --group or configure graphiti.group_id in config/wary.yaml.")
    kinds = _parse_kinds(args.kinds)
    max_records = None if args.all else args.max_records

    driver = AsyncGraphDatabase.driver(
        cfg["uri"],
        auth=(cfg["user"], cfg["password"]),
        notifications_min_severity="OFF",
    )
    try:
        bound = _DatabaseBoundReadDriver(driver, cfg["database"])
        return await export_from_driver(
            bound,
            group,
            args.out,
            fmt=args.format,
            project=args.project,
            kinds=kinds,
            include_history=args.include_history,
            max_records=max_records,
            overwrite=args.overwrite,
            overwrite_modified=args.overwrite_modified,
            apply_screen=args.screen,
            screen_path=args.screen_path,
            include_local_paths=args.include_local_paths,
            redact_quotes=args.redact_quotes,
            qmd_metadata=args.qmd_metadata,
        )
    finally:
        await driver.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="wary export",
        description="Export a one-way read-only Open Knowledge Format (OKF) or Markdown directory from Wary Engine.",
    )
    parser.add_argument("--out", type=Path, required=True, help="Target directory for the read-only export bundle")
    parser.add_argument("--format", choices=FORMATS, default="okf", help="Output format: okf (YAML frontmatter + progressive index, default) or markdown")
    parser.add_argument("--group", default="", help="Graph group to export (defaults to configured group_id)")
    parser.add_argument("--project", default="", help="Optional project name, alias, or UUID to scope the export")
    parser.add_argument("--kinds", default="", help="Optional comma-separated record kinds (e.g. DECISION,CORRECTION,REQUIREMENT)")
    parser.add_argument("--include-history", action="store_true", help="Include superseded/historical records alongside current standing")
    parser.add_argument("--max-records", type=int, default=DEFAULT_MAX_RECORDS, help=f"Maximum records to scan (default {DEFAULT_MAX_RECORDS}; pass --all for unlimited)")
    parser.add_argument("--all", action="store_true", help="Export all matching records without the --max-records cap")
    parser.add_argument("--overwrite", action="store_true", help="Refresh an existing Wary export directory safely (refuses clobbering human-modified files unless --overwrite-modified)")
    parser.add_argument("--overwrite-modified", action="store_true", help="Allow refreshing files whose on-disk SHA-256 differs from the prior export manifest (implies --overwrite)")
    parser.add_argument("--include-local-paths", action="store_true", help="Include raw local filesystem paths in source_ref metadata (anonymized to wary://source/<sha12> by default)")
    parser.add_argument("--redact-quotes", action="store_true", help="Omit verbatim quote text while preserving record statements and provenance handles")
    parser.add_argument("--qmd-metadata", action="store_true", help="Include flat qmd.metadata frontmatter block for tobi/qmd AST filtering")
    parser.add_argument("--screen", action="store_true", help="Re-check rendered output against local confidential screening rules (fail-closed on any hit)")
    parser.add_argument("--screen-path", type=Path, default=None, help="Explicit screening rules file (implies --screen)")
    parser.add_argument("--json", action="store_true", help="Print structured JSON export receipt")
    args = parser.parse_args(argv)

    if not args.all and args.max_records < 1:
        parser.error("--max-records must be at least 1 (or pass --all).")

    try:
        receipt = asyncio.run(_run_live_export(args))
    except (ValueError, FileExistsError, scrub.ScreenConfigurationError) as exc:
        print(f"Export stopped: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(
            f"Read-only export failed ({type(exc).__name__}); verify local Neo4j status and configuration.",
            file=sys.stderr,
        )
        return 1

    if args.json:
        print(json.dumps(receipt, indent=2, ensure_ascii=False))
    else:
        print(
            f"Exported {receipt['records_exported']} record(s) to {receipt['out_dir']} "
            f"(format={receipt['format']}, group={receipt['group']}, "
            f"standing={receipt['current_standing']}, open={receipt['open_context']}, "
            f"subjects={receipt['subject_files']}, projects={receipt['project_files']}, "
            f"verified_spans={receipt['verified_spans']})"
        )
        if receipt.get("truncated"):
            print("Note: export reached --max-records cap; re-run with --all for complete coverage.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
