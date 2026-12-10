"""Curated codebase notes (Atlas Codebase Memory Spec v1).

Machine-derived facts live in the index (``.atlas/index.db``). Durable domain
knowledge ("this module is deprecated, use X") lives as Markdown under
``.atlas/notes/`` — either in-repo or in an external overlay repository — so it
is versioned by git, reviewed in PRs, portable across agents, and survives a
reindex.

v1 notes use YAML frontmatter (``schema_version``, ``kind``, ``about``,
``sources``, ``verified_commit``, ``status``, ``supersedes``, ``updated_at``,
``meta``) while remaining 100% backward-compatible with legacy ``# Title`` +
``about:`` Markdown files.
"""

from __future__ import annotations

import fnmatch
import re
import subprocess
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from .config import SPEC_VERSION, resolve_overlay

NOTES_DIR = ".atlas/notes"
VALID_STATUSES = ("active", "stale", "superseded")
_SAFE_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


@dataclass
class Note:
    path: str                                   # relative path (.atlas/notes/...)
    title: str
    body: str
    tags: list[str]                             # file/module/symbol/glob targets (`about`)
    schema_version: int = SPEC_VERSION
    kind: str = "note"
    sources: list[str] = field(default_factory=list)
    verified_commit: str | None = None
    status: str = "active"
    supersedes: str | None = None
    updated_at: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    layer: str = "repo"                         # "repo" or "overlay"


@dataclass
class StaleNote:
    note: Note
    reason: str
    changed_files: list[str] = field(default_factory=list)


def _normalize_str_list(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, str):
        return [s.strip() for s in val.split(",") if s.strip()]
    if isinstance(val, list):
        return [str(x).strip() for x in val if x is not None and str(x).strip()]
    return []


def _normalize_iso(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.isoformat()
    if isinstance(val, date):
        return val.isoformat()
    text = str(val).strip()
    return text or None


def _split_frontmatter(text: str) -> tuple[dict[str, Any] | None, str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None, text
    end_idx: int | None = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        return None, text
    raw_yaml = "\n".join(lines[1:end_idx])
    rest = "\n".join(lines[end_idx + 1 :])
    try:
        parsed = yaml.safe_load(raw_yaml)
    except yaml.YAMLError:
        return None, text
    if not isinstance(parsed, dict):
        return None, text
    return parsed, rest


def _parse_legacy(rel: str, text: str, *, layer: str = "repo") -> Note:
    lines = text.strip().splitlines()
    title = Path(rel).stem
    tags: list[str] = []
    body_lines: list[str] = []
    for ln in lines:
        s = ln.strip()
        if s.startswith("# ") and not body_lines and title == Path(rel).stem:
            title = s[2:].strip()
        elif s.lower().startswith("about:"):
            tags = [t.strip() for t in s[6:].split(",") if t.strip()]
        else:
            body_lines.append(ln)
    return Note(rel, title, "\n".join(body_lines).strip(), tags, layer=layer)


def _parse(rel: str, text: str, *, layer: str = "repo") -> Note:
    fm, rest = _split_frontmatter(text)
    if fm is None:
        return _parse_legacy(rel, text, layer=layer)

    title = str(fm.get("title") or "").strip()
    tags = _normalize_str_list(fm.get("about") if "about" in fm else fm.get("tags"))
    sources = _normalize_str_list(fm.get("sources"))
    kind = str(fm.get("kind") or "note").strip().lower() or "note"
    status = str(fm.get("status") or "active").strip().lower()
    if status not in VALID_STATUSES:
        status = "active"
    verified_commit = str(fm.get("verified_commit") or "").strip() or None
    supersedes = str(fm.get("supersedes") or "").strip() or None
    updated_at = _normalize_iso(fm.get("updated_at"))
    meta = fm.get("meta") if isinstance(fm.get("meta"), dict) else {}
    try:
        schema_version = int(fm.get("schema_version", SPEC_VERSION))
    except (TypeError, ValueError):
        schema_version = SPEC_VERSION

    body_lines: list[str] = []
    for ln in rest.strip().splitlines():
        s = ln.strip()
        if not title and s.startswith("# ") and not body_lines:
            title = s[2:].strip()
        else:
            body_lines.append(ln)
    if not title:
        title = Path(rel).stem

    return Note(
        path=rel,
        title=title,
        body="\n".join(body_lines).strip(),
        tags=tags,
        schema_version=schema_version,
        kind=kind,
        sources=sources,
        verified_commit=verified_commit,
        status=status,
        supersedes=supersedes,
        updated_at=updated_at,
        meta=dict(meta),
        layer=layer,
    )


def _load_notes_from_root(root: Path, *, layer: str) -> list[Note]:
    root_resolved = root.resolve()
    cur = root_resolved
    for part in Path(NOTES_DIR).parts:
        cur = cur / part
        if cur.is_symlink():
            return []
    try:
        d = (root_resolved / NOTES_DIR).resolve()
        d.relative_to(root_resolved)
    except (OSError, ValueError, RuntimeError):
        return []
    if not d.is_dir():
        return []
    notes: list[Note] = []
    for p in sorted(d.rglob("*.md")):
        try:
            if p.is_symlink():
                continue
            resolved = p.resolve()
            resolved.relative_to(d)
            rel = str(resolved.relative_to(root_resolved))
            notes.append(_parse(rel, resolved.read_text("utf-8", "replace"), layer=layer))
        except (OSError, ValueError, RuntimeError):
            pass
    return notes


def load_notes(
    repo: Path,
    *,
    overlay: Path | str | None = None,
    include_superseded: bool = False,
) -> list[Note]:
    """Load notes from ``overlay`` (if any) and ``repo``.

    When both layers define the same relative path (e.g.
    ``.atlas/notes/auth.md``), the in-repo note overrides the overlay note.
    """
    by_path: dict[str, Note] = {}
    ov = resolve_overlay(overlay)
    if ov is not None and ov.is_dir():
        for n in _load_notes_from_root(ov, layer="overlay"):
            by_path[n.path] = n
    for n in _load_notes_from_root(repo, layer="repo"):
        by_path[n.path] = n

    result = [by_path[k] for k in sorted(by_path)]
    if not include_superseded:
        result = [n for n in result if n.status != "superseded"]
    return result


def notes_about(notes: list[Note], *needles: str) -> list[Note]:
    """Notes whose tags or text mention any needle (case-insensitive)."""
    hits = []
    for n in notes:
        if n.status == "superseded":
            continue
        hay = (" ".join(n.tags) + " " + n.title + " " + n.body).lower()
        if any(x and x.lower() in hay for x in needles):
            hits.append(n)
    return hits


def _changed_files_since(repo: Path, commit: str) -> list[str] | None:
    if not _SAFE_COMMIT_RE.match(commit):
        return None
    try:
        proc = subprocess.run(
            ["git", "-c", "core.quotePath=false", "diff", "--name-status", "-z", f"{commit}..HEAD"],
            cwd=str(repo),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    tokens = proc.stdout.split("\0")
    changed: list[str] = []
    seen: set[str] = set()
    i = 0
    while i < len(tokens):
        status = tokens[i]
        if not status:
            i += 1
            continue
        code = status[0]
        if code in ("R", "C") and i + 2 < len(tokens):
            paths = (tokens[i + 1], tokens[i + 2])
            i += 3
        elif i + 1 < len(tokens):
            paths = (tokens[i + 1],)
            i += 2
        else:
            break
        for p in paths:
            if p and p not in seen:
                seen.add(p)
                changed.append(p)
    return changed


def _tag_matches_changed(tag: str, changed_files: list[str]) -> list[str]:
    clean = tag.strip().replace("\\", "/")
    while clean.startswith("./"):
        clean = clean[2:]
    clean = clean.lstrip("/")
    if not clean:
        return []
    matches: list[str] = []
    has_glob = any(ch in clean for ch in ("*", "?", "["))
    prefix = clean.rstrip("/")
    for f in changed_files:
        if has_glob and fnmatch.fnmatch(f, clean):
            matches.append(f)
        elif f == prefix or f.startswith(prefix + "/"):
            matches.append(f)
    return matches


def detect_stale_notes(repo: Path, notes: list[Note]) -> list[StaleNote]:
    """Detect notes that are explicitly marked stale or whose referenced paths changed since ``verified_commit``."""
    repo_root = repo.resolve()
    diff_cache: dict[str, list[str] | None] = {}
    stale: list[StaleNote] = []

    for n in notes:
        if n.status == "superseded":
            continue
        if n.status == "stale":
            stale.append(StaleNote(note=n, reason="status=stale in frontmatter"))
            continue
        if not n.verified_commit:
            continue
        commit = n.verified_commit.strip()
        if commit not in diff_cache:
            diff_cache[commit] = _changed_files_since(repo_root, commit)
        changed = diff_cache[commit]
        if not changed:
            continue
        matched: list[str] = []
        for tag in n.tags:
            for f in _tag_matches_changed(tag, changed):
                if f not in matched:
                    matched.append(f)
        if matched:
            stale.append(
                StaleNote(
                    note=n,
                    reason=f"referenced files changed since {commit[:12]}",
                    changed_files=matched,
                )
            )
    return stale


def format_note_markdown(
    title: str,
    body: str,
    about: list[str],
    *,
    kind: str = "note",
    sources: list[str] | None = None,
    verified_commit: str | None = None,
    status: str = "active",
    supersedes: str | None = None,
    updated_at: str | None = None,
    meta: dict[str, Any] | None = None,
) -> str:
    """Serialize a v1 note with YAML frontmatter and Markdown body."""
    fm: dict[str, Any] = {
        "schema_version": SPEC_VERSION,
        "kind": (kind or "note").strip().lower(),
        "about": [a.strip() for a in about if a and a.strip()],
    }
    if sources:
        fm["sources"] = [s.strip() for s in sources if s and s.strip()]
    if verified_commit:
        fm["verified_commit"] = verified_commit.strip()
    fm["status"] = status if status in VALID_STATUSES else "active"
    if supersedes:
        fm["supersedes"] = supersedes.strip()
    if updated_at:
        fm["updated_at"] = updated_at
    if meta:
        fm["meta"] = dict(meta)

    header = yaml.safe_dump(fm, sort_keys=False, allow_unicode=True).strip()
    return f"---\n{header}\n---\n\n# {title.strip()}\n\n{body.strip()}\n"


def write_note(
    repo: Path,
    title: str,
    body: str,
    about: list[str],
    *,
    kind: str = "note",
    sources: list[str] | None = None,
    verified_commit: str | None = None,
    status: str = "active",
    supersedes: str | None = None,
    meta: dict[str, Any] | None = None,
    target_root: Path | None = None,
) -> str:
    base = (target_root if target_root is not None else repo).resolve()
    cur = base
    for part in Path(NOTES_DIR).parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError("Refusing to write notes through a symlink.")
    d = base / NOTES_DIR
    d.mkdir(parents=True, exist_ok=True)
    resolved_dir = d.resolve()
    try:
        resolved_dir.relative_to(base)
    except ValueError as exc:
        raise ValueError("Notes directory resolves outside repository root.") from exc

    repo_root = repo.resolve()
    repo_notes_dir = repo_root / NOTES_DIR if base != repo_root else None
    slug = "".join(c if c.isalnum() else "-" for c in title.lower()).strip("-")[:60] or "note"
    p = resolved_dir / f"{slug}.md"
    n = 2
    while (
        p.exists()
        or p.is_symlink()
        or (repo_notes_dir is not None and ((repo_notes_dir / p.name).exists() or (repo_notes_dir / p.name).is_symlink()))
    ):
        p = resolved_dir / f"{slug}-{n}.md"
        n += 1

    content = format_note_markdown(
        title,
        body,
        about,
        kind=kind,
        sources=sources,
        verified_commit=verified_commit,
        status=status,
        supersedes=supersedes,
        updated_at=datetime.now(timezone.utc).isoformat(),
        meta=meta,
    )
    p.write_text(content, "utf-8")
    return str(p.relative_to(base))
