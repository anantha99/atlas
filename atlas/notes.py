"""Human-contributed notes.

Machine-derived facts live in the index. Facts people add ("this module is
deprecated, use X") live in the repo as Markdown under ``.atlas/notes/`` so
they are versioned by git, reviewed in PRs, shared with everyone, and survive
a reindex.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

NOTES_DIR = ".atlas/notes"


@dataclass
class Note:
    path: str        # relative path of the note file
    title: str
    body: str
    tags: list[str]  # file/module/symbol names this note is about


def _parse(rel: str, text: str) -> Note:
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
    return Note(rel, title, "\n".join(body_lines).strip(), tags)


def load_notes(repo: Path) -> list[Note]:
    try:
        d = (repo / NOTES_DIR).resolve()
    except (OSError, RuntimeError):
        return []
    if not d.is_dir():
        return []
    repo_root = repo.resolve()
    notes = []
    for p in sorted(d.rglob("*.md")):
        try:
            resolved = p.resolve()
            resolved.relative_to(d)
            notes.append(_parse(str(resolved.relative_to(repo_root)), resolved.read_text("utf-8", "replace")))
        except (OSError, ValueError, RuntimeError):
            pass
    return notes


def notes_about(notes: list[Note], *needles: str) -> list[Note]:
    """Notes whose tags or text mention any needle (case-insensitive)."""
    hits = []
    for n in notes:
        hay = (" ".join(n.tags) + " " + n.title + " " + n.body).lower()
        if any(x and x.lower() in hay for x in needles):
            hits.append(n)
    return hits


def write_note(repo: Path, title: str, body: str, about: list[str]) -> str:
    d = repo / NOTES_DIR
    d.mkdir(parents=True, exist_ok=True)
    slug = "".join(c if c.isalnum() else "-" for c in title.lower()).strip("-")[:60] or "note"
    p = d / f"{slug}.md"
    n = 2
    while p.exists():
        p = d / f"{slug}-{n}.md"
        n += 1
    p.write_text(f"# {title}\nabout: {', '.join(about)}\n\n{body.strip()}\n", "utf-8")
    return str(p.relative_to(repo))
