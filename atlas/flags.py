"""Knowledge-gap flags reported by coding agents.

Working agents only flag knowledge that is missing, wrong, or stale. Flags live
under ``.atlas/flags/`` as append-only JSONL so they are git-friendly, easy to
merge across branches, and ready for a curator to review.
"""

from __future__ import annotations

import json
import threading
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

FLAGS_DIR = ".atlas/flags"
FLAGS_FILE = "flags.jsonl"
VALID_KINDS = ("missing", "wrong", "stale", "preference")

_WRITE_LOCK = threading.Lock()


@dataclass
class Flag:
    id: str
    kind: str
    target: str
    detail: str
    created_at: str
    status: str = "open"
    commit: str | None = None
    agent: str | None = None


def write_flag(
    repo: Path,
    kind: str,
    target: str,
    detail: str,
    *,
    commit: str | None = None,
    agent: str | None = None,
) -> tuple[str, Flag]:
    """Validate and append a flag record to ``.atlas/flags/flags.jsonl``."""
    norm_kind = kind.strip().lower()
    if norm_kind not in VALID_KINDS:
        allowed = ", ".join(VALID_KINDS)
        raise ValueError(f"Invalid flag kind {kind!r}. Must be one of: {allowed}.")

    clean_target = target.strip()
    if not clean_target:
        raise ValueError("Flag target must not be empty.")

    clean_detail = detail.strip()
    if not clean_detail:
        raise ValueError("Flag detail must not be empty.")

    flag = Flag(
        id=uuid.uuid4().hex[:12],
        kind=norm_kind,
        target=clean_target,
        detail=clean_detail,
        created_at=datetime.now(timezone.utc).isoformat(),
        status="open",
        commit=commit or None,
        agent=(agent.strip() if agent and agent.strip() else None),
    )

    repo_root = repo.resolve()
    d = repo / FLAGS_DIR
    d.mkdir(parents=True, exist_ok=True)
    resolved_dir = d.resolve()
    try:
        resolved_dir.relative_to(repo_root)
    except ValueError as exc:
        raise ValueError("Flags directory resolves outside the repository.") from exc

    path = resolved_dir / FLAGS_FILE
    if path.is_symlink():
        raise ValueError("Refusing to write flags through a symlink.")
    line = (json.dumps(asdict(flag), ensure_ascii=False) + "\n").encode("utf-8")
    with _WRITE_LOCK:
        needs_newline = False
        if path.exists() and path.stat().st_size > 0:
            with path.open("rb") as rf:
                rf.seek(-1, 2)
                needs_newline = rf.read(1) != b"\n"
        with path.open("ab") as fh:
            if needs_newline:
                fh.write(b"\n")
            fh.write(line)
    return str(path.relative_to(repo_root)), flag


def resolve_flags(repo: Path, flag_ids: list[str]) -> str | None:
    """Append resolution records for ``flag_ids`` safely under ``_WRITE_LOCK``."""
    if not flag_ids:
        return None
    repo_root = repo.resolve()
    cur = repo_root
    for part in Path(FLAGS_DIR).parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError("Refusing to write flag resolutions through a symlink.")
    d = repo_root / FLAGS_DIR
    d.mkdir(parents=True, exist_ok=True)
    resolved_dir = d.resolve()
    try:
        resolved_dir.relative_to(repo_root)
    except ValueError as exc:
        raise ValueError("Flags directory resolves outside the repository.") from exc

    path = resolved_dir / FLAGS_FILE
    if path.is_symlink():
        raise ValueError("Refusing to write flag resolutions through a symlink.")

    now = datetime.now(timezone.utc).isoformat()
    payload = "".join(
        json.dumps({"id": fid, "status": "resolved", "resolved_at": now}, ensure_ascii=False) + "\n"
        for fid in flag_ids
    ).encode("utf-8")

    with _WRITE_LOCK:
        needs_newline = False
        if path.exists() and path.stat().st_size > 0:
            with path.open("rb") as rf:
                rf.seek(-1, 2)
                needs_newline = rf.read(1) != b"\n"
        with path.open("ab") as fh:
            if needs_newline:
                fh.write(b"\n")
            fh.write(payload)
    return str(path.relative_to(repo_root))


def load_flags(repo: Path, *, only_open: bool = False) -> list[Flag]:
    """Load flags from all ``*.jsonl`` files under ``.atlas/flags/``."""
    try:
        repo_root = repo.resolve()
        d = (repo / FLAGS_DIR).resolve()
        d.relative_to(repo_root)
    except (OSError, ValueError, RuntimeError):
        return []
    if not d.is_dir():
        return []

    by_id: dict[str, Flag] = {}
    order: list[str] = []

    for p in sorted(d.rglob("*.jsonl")):
        try:
            resolved = p.resolve()
            resolved.relative_to(d)
            text = resolved.read_text("utf-8", "replace")
        except (OSError, ValueError, RuntimeError):
            continue

        for raw_line in text.split("\n"):
            s = raw_line.strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue

            fid = rec.get("id")
            if not isinstance(fid, str) or not fid:
                continue

            if fid in by_id:
                existing = by_id[fid]
                status = rec.get("status")
                if isinstance(status, str) and status:
                    existing.status = status
                continue

            kind = rec.get("kind")
            target = rec.get("target")
            detail = rec.get("detail")
            created_at = rec.get("created_at")
            if not all(isinstance(v, str) and v for v in (kind, target, detail, created_at)):
                continue

            status = rec.get("status") if isinstance(rec.get("status"), str) and rec.get("status") else "open"
            commit = rec.get("commit") if isinstance(rec.get("commit"), str) and rec.get("commit") else None
            agent = rec.get("agent") if isinstance(rec.get("agent"), str) and rec.get("agent") else None
            by_id[fid] = Flag(
                id=fid,
                kind=kind,
                target=target,
                detail=detail,
                created_at=created_at,
                status=status,
                commit=commit,
                agent=agent,
            )
            order.append(fid)

    flags = [by_id[fid] for fid in order]
    if only_open:
        return [f for f in flags if f.status == "open"]
    return flags
