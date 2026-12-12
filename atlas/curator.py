"""Knowledge factory curator: proposes note and skill updates from flags, PRs, and traces.

Reads open flags (``.atlas/flags/``), merged PRs and closed issues (GitHub API
via ``GITHUB_TOKEN`` or local ``git log`` when offline), and optional JSONL run
traces. An LLM (or deterministic ``StubCurator``) drafts edits to
``.atlas/notes/*.md`` and ``skills/*/SKILL.md`` and marks handled flags resolved.

By default, changes are pushed to a new branch and opened as a PR (never pushing
to the default branch). With ``--dry-run``, only a unified diff is emitted.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

import yaml

from . import preferences
from .config import AtlasConfig, load_config, resolve_overlay, resolve_state_dir
from .flags import FLAGS_DIR, FLAGS_FILE, Flag, load_flags, resolve_flags
from .guardrails import GUARDRAILS_DIR, Guardrail, load_guardrails
from .notes import (
    NOTES_DIR,
    Note,
    StaleNote,
    detect_stale_notes,
    format_note_markdown,
    load_notes,
)

DEFAULT_OPENROUTER_URL = "https://openrouter.ai/api/v1"
DEFAULT_OPENAI_URL = "https://api.openai.com/v1"
DEFAULT_CURATOR_MODEL = "anthropic/claude-sonnet-5.5"
DEFAULT_OPENAI_CURATOR_MODEL = "gpt-4o-mini"
MAX_TRACE_LINES = 200
PROTECTED_BRANCHES = frozenset({"main", "master"})


@dataclass
class ChangeItem:
    source_id: str  # e.g. "pr:#12", "issue:#4", "commit:abc1234"
    title: str
    summary: str
    url: str | None = None
    files: list[str] = field(default_factory=list)


@dataclass
class CurateInputs:
    repo: Path
    flags: list[Flag]
    changes: list[ChangeItem]
    traces: list[dict[str, Any]]
    notes: list[Note]
    skills: dict[str, str]  # relative path -> content
    since: str | None = None
    overlay: Path | None = None
    config: AtlasConfig = field(default_factory=AtlasConfig)
    stale_notes: list[StaleNote] = field(default_factory=list)
    head_sha: str | None = None
    state_dir: Path | None = None
    review_preferences: list[Guardrail] = field(default_factory=list)


@dataclass
class ProposedEdit:
    path: str
    content: str
    summary: str
    citations: list[str]
    conflict_warning: str | None = None


@dataclass
class DroppedItem:
    source: str
    reason: str


@dataclass
class CurateProposal:
    edits: list[ProposedEdit] = field(default_factory=list)
    resolved_flag_ids: list[str] = field(default_factory=list)
    dropped: list[DroppedItem] = field(default_factory=list)


@dataclass
class CurateResult:
    proposal: CurateProposal
    diff: str
    branch: str | None = None
    pr_url: str | None = None
    prove_summary: str | None = None


class CuratorClient(Protocol):
    def propose(self, inputs: CurateInputs) -> CurateProposal: ...


def _git(*args: str, cwd: Path) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def parse_github_repo(remote_url: str) -> str | None:
    """Extract ``owner/repo`` from a GitHub HTTPS or SSH remote URL."""
    s = remote_url.strip()
    m = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$", s)
    return m.group(1) if m else None


def _github_get_json(url: str, token: str) -> Any:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "atlas-curator",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _github_post_json(url: str, token: str, payload: dict[str, Any]) -> Any:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "atlas-curator",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _since_iso_date(repo: Path, since: str | None) -> str | None:
    """Convert a git SHA or ISO date string into an ISO-8601 timestamp for GitHub queries."""
    if not since:
        return None
    if re.match(r"^\d{4}-\d{2}-\d{2}", since):
        return since if "T" in since else f"{since}T00:00:00Z"
    try:
        return _git("show", "-s", "--format=%cI", since, cwd=repo)
    except subprocess.CalledProcessError:
        return None


def _fetch_github_changes(
    repo_slug: str,
    token: str,
    since_iso: str | None,
    limit: int = 20,
) -> list[ChangeItem]:
    items: list[ChangeItem] = []
    params = {"state": "closed", "sort": "updated", "direction": "desc", "per_page": str(limit)}
    if since_iso:
        params["since"] = since_iso
    qs = urllib.parse.urlencode(params)
    url = f"https://api.github.com/repos/{repo_slug}/issues?{qs}"
    raw = _github_get_json(url, token)
    if not isinstance(raw, list):
        return items
    for row in raw:
        if not isinstance(row, dict):
            continue
        num = row.get("number")
        title = str(row.get("title") or "").strip()
        body = str(row.get("body") or "").strip()[:400]
        html_url = row.get("html_url")
        is_pr = "pull_request" in row
        if is_pr:
            pr_meta = row.get("pull_request") or {}
            if not pr_meta.get("merged_at"):
                continue
            items.append(ChangeItem(source_id=f"pr:#{num}", title=title, summary=body, url=html_url))
        else:
            items.append(ChangeItem(source_id=f"issue:#{num}", title=title, summary=body, url=html_url))
    return items


def _review_preferences(slug: str, token: str, changes: list[ChangeItem]) -> list[Guardrail]:
    merged = {int(m[1]) for c in changes if (m := re.fullmatch(r"pr:#(\d+)", c.source_id))}
    if not merged:
        return []
    url = f"https://api.github.com/repos/{slug}/pulls/comments?sort=updated&direction=desc&per_page=100"
    try:
        rows = _github_get_json(url, token)
    except (urllib.error.URLError, OSError, json.JSONDecodeError):
        return []
    if not isinstance(rows, list):
        return []
    return [rule for row in rows if isinstance(row, dict) and (rule := preferences.from_review(row, merged))]


def _local_git_changes(repo: Path, since: str | None, limit: int = 20) -> list[ChangeItem]:
    cmd = ["log", f"-n{limit}", "--format=%H%x1f%s%x1f%b%x1e"]
    if since:
        if re.match(r"^\d{4}-\d{2}-\d{2}", since):
            cmd.append(f"--since={since}")
        else:
            cmd.append(f"{since}..HEAD")
    try:
        out = _git(*cmd, cwd=repo)
    except subprocess.CalledProcessError:
        return []
    items: list[ChangeItem] = []
    for entry in out.split("\x1e"):
        entry = entry.strip()
        if not entry:
            continue
        parts = entry.split("\x1f")
        sha = parts[0].strip()
        subject = parts[1].strip() if len(parts) > 1 else ""
        body = parts[2].strip()[:400] if len(parts) > 2 else ""
        if not sha:
            continue
        items.append(ChangeItem(source_id=f"commit:{sha[:12]}", title=subject, summary=body))
    return items


def _load_skills_from_root(root: Path) -> dict[str, str]:
    root_resolved = root.resolve()
    skills_dir = root_resolved / "skills"
    if skills_dir.is_symlink() or not skills_dir.is_dir():
        return {}
    out: dict[str, str] = {}
    for p in sorted(skills_dir.glob("*/SKILL.md")):
        try:
            if p.is_symlink() or p.parent.is_symlink():
                continue
            resolved = p.resolve()
            resolved.relative_to(skills_dir.resolve())
            out[str(resolved.relative_to(root_resolved))] = resolved.read_text("utf-8", "replace")
        except (OSError, ValueError, RuntimeError):
            continue
    return out


def load_skills(repo: Path, *, overlay: Path | str | None = None) -> dict[str, str]:
    """Load existing ``skills/*/SKILL.md`` files from ``overlay`` (if any) and ``repo``."""
    out: dict[str, str] = {}
    ov = resolve_overlay(overlay)
    if ov is not None and ov.is_dir():
        out.update(_load_skills_from_root(ov))
    out.update(_load_skills_from_root(repo))
    return out


def load_traces(traces_path: Path | None) -> list[dict[str, Any]]:
    """Read optional JSONL agent run traces (capped to MAX_TRACE_LINES)."""
    if traces_path is None or not traces_path.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        text = traces_path.read_text("utf-8", "replace")
    except OSError:
        return []
    for raw in text.split("\n"):
        s = raw.strip()
        if not s:
            continue
        try:
            rec = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            records.append(rec)
            if len(records) >= MAX_TRACE_LINES:
                break
    return records


def collect_inputs(
    repo: Path,
    *,
    since: str | None = None,
    traces_path: Path | None = None,
    offline: bool = False,
    overlay: Path | str | None = None,
    state_dir: Path | str | None = None,
    trace_loader: Callable[[Path | None], list[dict[str, Any]]] | None = None,
) -> CurateInputs:
    """Gather open flags, recent PRs/issues (or git commits), traces, notes, stale notes, and skills."""
    repo = repo.resolve()
    ov = resolve_overlay(overlay)
    flag_root = resolve_state_dir(state_dir) or repo
    config = load_config(repo, overlay=ov)
    flags = load_flags(flag_root, only_open=True)
    notes = load_notes(repo, overlay=ov)
    stale_notes = detect_stale_notes(repo, notes)
    skills = load_skills(repo, overlay=ov)
    traces = (trace_loader or load_traces)(traces_path)

    try:
        head_sha: str | None = _git("rev-parse", "HEAD", cwd=repo)
    except subprocess.CalledProcessError:
        head_sha = None

    changes: list[ChangeItem] = []
    reviews: list[Guardrail] = []
    token = None if offline else (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"))
    if token:
        try:
            remote = _git("config", "--get", "remote.origin.url", cwd=repo)
        except subprocess.CalledProcessError:
            remote = ""
        slug = parse_github_repo(remote)
        if slug:
            try:
                changes = _fetch_github_changes(slug, token, _since_iso_date(repo, since))
                reviews = _review_preferences(slug, token, changes)
            except (urllib.error.URLError, OSError, json.JSONDecodeError):
                changes = []
    if not changes:
        changes = _local_git_changes(repo, since)

    return CurateInputs(
        repo=repo,
        flags=flags,
        changes=changes,
        traces=traces,
        notes=notes,
        skills=skills,
        since=since,
        overlay=ov,
        config=config,
        stale_notes=stale_notes,
        head_sha=head_sha,
        state_dir=flag_root,
        review_preferences=reviews,
    )


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:60] or "curated-note"


def validate_edit_path(repo: Path, rel_path: str, *, candidate: bool = False) -> Path:
    """Model edits are limited to notes and skills; candidates use a separate path."""
    norm = rel_path.replace("\\", "/").strip()
    if not norm or norm.startswith("/") or ".." in Path(norm).parts:
        raise ValueError(f"Disallowed curator edit path: {rel_path!r}")

    is_note = bool(re.match(r"^\.atlas/notes/(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+\.md$", norm))
    is_skill = bool(re.match(r"^skills/[A-Za-z0-9._-]+/SKILL\.md$", norm))
    is_rule = candidate and re.fullmatch(r"\.atlas/guardrails/preference-[a-f0-9]{16}\.yaml", rel_path)
    if not (is_note or is_skill or is_rule):
        raise ValueError(
            f"Curator may only edit .atlas/notes/*.md or skills/*/SKILL.md, got: {rel_path!r}"
        )

    repo_root = repo.resolve()
    cur = repo_root
    for part in Path(norm).parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Refusing to follow symlink in curator edit path: {rel_path!r}")

    target = repo_root / norm
    allowed_root = repo_root / (GUARDRAILS_DIR if is_rule else NOTES_DIR if is_note else "skills")
    try:
        target.resolve().relative_to(allowed_root.resolve())
    except ValueError as exc:
        raise ValueError(f"Curator edit path escapes allowlist root: {rel_path!r}") from exc
    return target


def _edit_target(root: Path, edit: ProposedEdit) -> Path:
    if not edit.path.startswith(GUARDRAILS_DIR + "/"):
        return validate_edit_path(root, edit.path)
    target = validate_edit_path(root, edit.path, candidate=True)
    rule = Guardrail.parse(yaml.safe_load(edit.content))
    if target.exists() or rule.status != "proposed" or list(rule.sources) != edit.citations:
        raise ValueError("Curator may only create new cited, proposed guardrails")
    return target


def _add_preferences(inputs: CurateInputs, proposal: CurateProposal) -> None:
    rules = load_guardrails(inputs.repo, overlay=inputs.overlay)
    candidates: list[tuple[Guardrail, str | None]] = []
    for flag in inputs.flags:
        if flag.kind == "preference":
            try:
                candidates.append((preferences.from_flag(flag), flag.id))
            except ValueError as exc:
                proposal.dropped.append(DroppedItem(f"flag:{flag.id}", str(exc)))
    candidates.extend((r, None) for r in inputs.review_preferences)
    candidates.extend((r, None) for r in preferences.from_code(inputs.repo))

    grouped: dict[tuple[str, ...], Guardrail] = {}
    flags: dict[tuple[str, ...], list[str]] = {}
    for rule, fid in candidates:
        key = (rule.scope, *rule.choice, rule.severity)
        if key in grouped:
            first = grouped[key]
            rule = replace(first, sources=tuple(dict.fromkeys(first.sources + rule.sources)))
        grouped[key] = rule
        if fid:
            flags.setdefault(key, []).append(fid)
    for key, rule in grouped.items():
        digest = hashlib.sha256(json.dumps(key).encode()).hexdigest()[:16]
        path = f"{GUARDRAILS_DIR}/preference-{digest}.yaml"
        if path in rules or any((r.scope, *r.choice, r.severity) == key for r in rules.values()):
            for fid in flags.get(key, []):
                proposal.dropped.append(DroppedItem(f"flag:{fid}", "Guardrail already exists; left open for review"))
            continue
        conflicts = [
            name for name, r in rules.items()
            if r.status == "active" and r.choice == rule.choice[::-1]
            and (r.applies(rule.scope, inputs.config.scopes) or rule.applies(r.scope, inputs.config.scopes))
        ]
        warning = "Reverses " + ", ".join(conflicts) if conflicts else None
        edit = ProposedEdit(path, rule.dump(), f"Review {rule.severity} preference for {rule.scope}",
                            list(rule.sources), warning)
        _edit_target(inputs.overlay or inputs.repo, edit)
        proposal.edits.append(edit)
        rules[path] = rule
        proposal.resolved_flag_ids.extend(flags.get(key, []))


def _detect_conflict(
    edit: ProposedEdit,
    existing_notes: list[Note],
    flags: list[Flag],
) -> str | None:
    """Flag potential contradictions against existing notes if not already acknowledged."""
    if edit.conflict_warning:
        return edit.conflict_warning
    if "conflict" in edit.content.lower():
        return None
    if not edit.path.startswith(f"{NOTES_DIR}/"):
        return None

    # Check if a wrong/stale flag cited by this edit targets an existing note
    cited_ids = {c.split(":", 1)[1] for c in edit.citations if c.startswith("flag:")}
    flag_by_id = {f.id: f for f in flags}
    for fid in cited_ids:
        flg = flag_by_id.get(fid)
        if not flg or flg.kind not in ("wrong", "stale"):
            continue
        for note in existing_notes:
            if note.path == edit.path:
                continue
            if (
                flg.target == note.path
                or flg.target.lower() in [t.lower() for t in note.tags]
                or flg.target.lower() in note.title.lower()
            ):
                return (
                    f"Flag {flg.id} ({flg.kind}) may contradict existing note "
                    f"{note.path} ('{note.title}'); review both before merging."
                )

    # Check if a newly created note shares tags with an existing note at a different path
    about_match = re.search(r"^about:\s*(.+)$", edit.content, re.MULTILINE | re.IGNORECASE)
    if about_match:
        new_tags = {t.strip().lower() for t in about_match.group(1).split(",") if t.strip()}
        for note in existing_notes:
            if note.path == edit.path:
                continue
            overlap = new_tags & {t.lower() for t in note.tags}
            if overlap and any(f.kind in ("wrong", "stale") for f in flags if f.id in cited_ids):
                return (
                    f"Overlaps existing note {note.path} on {', '.join(sorted(overlap))}; "
                    f"verify no contradiction."
                )
    return None


def validate_proposal(inputs: CurateInputs, proposal: CurateProposal) -> CurateProposal:
    """Enforce curator guardrails: path allowlist, mandatory citations, conflict warnings."""
    repo_root = inputs.repo.resolve()
    write_root = (inputs.overlay or inputs.repo).resolve()
    using_overlay = write_root != repo_root
    open_ids = {f.id for f in inputs.flags}
    clean_edits: list[ProposedEdit] = []
    for edit in proposal.edits:
        validate_edit_path(write_root, edit.path)
        if using_overlay and ((repo_root / edit.path).exists() or (repo_root / edit.path).is_symlink()):
            raise ValueError(
                f"Curator overlay edit for {edit.path} would be shadowed by an in-repo file; "
                f"edit the source repository or use a distinct overlay path."
            )
        citations = [c.strip() for c in edit.citations if isinstance(c, str) and c.strip()]
        if not citations:
            raise ValueError(f"Curator edit for {edit.path} is missing required source citations.")
        edit.citations = citations
        warning = _detect_conflict(edit, inputs.notes, inputs.flags)
        if warning:
            edit.conflict_warning = warning
            if "Conflict:" not in edit.content:
                edit.content = edit.content.rstrip() + f"\n\n> **Conflict:** {warning}\n"
        clean_edits.append(edit)

    resolved_ids = [fid for fid in proposal.resolved_flag_ids if fid in open_ids]
    return CurateProposal(
        edits=clean_edits,
        resolved_flag_ids=resolved_ids,
        dropped=list(proposal.dropped),
    )


class StubCurator:
    """Deterministic offline curator for ``--dry-run --stub`` and CI tests."""

    def propose(self, inputs: CurateInputs) -> CurateProposal:
        proposal = CurateProposal()
        existing_by_path = {n.path: n for n in inputs.notes}
        pending_by_path: dict[str, ProposedEdit] = {}
        remapped_paths: dict[str, str] = {}

        repo_root = inputs.repo.resolve()
        read_root = (inputs.overlay or inputs.repo).resolve()
        using_overlay = read_root != repo_root

        for flg in inputs.flags:
            cite = f"flag:{flg.id}"
            target_lower = flg.target.lower()

            # Route skill flags to existing SKILL.md if present (and not shadowed by in-repo when using overlay)
            if (
                target_lower.startswith("skills/")
                and flg.target in inputs.skills
                and not (using_overlay and (repo_root / flg.target).exists())
            ):
                addition = (
                    f"\n\n<!-- Curated from {cite} -->\n"
                    f"- Note ({flg.kind}): {flg.detail} (source: `{cite}`)\n"
                )
                if flg.target in pending_by_path:
                    edit = pending_by_path[flg.target]
                    edit.content = edit.content.rstrip() + addition
                    edit.citations.append(cite)
                    edit.summary = f"Update {flg.target} from {', '.join(edit.citations)}"
                else:
                    existing_skill = inputs.skills[flg.target].rstrip()
                    edit = ProposedEdit(
                        path=flg.target,
                        content=existing_skill + addition,
                        summary=f"Update {flg.target} from {cite}",
                        citations=[cite],
                    )
                    pending_by_path[flg.target] = edit
                    proposal.edits.append(edit)
                proposal.resolved_flag_ids.append(flg.id)
                continue

            # Check if a wrong/stale flag targets an existing note
            conflict_note: Note | None = None
            if flg.kind in ("wrong", "stale"):
                for note in inputs.notes:
                    if (
                        flg.target == note.path
                        or target_lower in [t.lower() for t in note.tags]
                        or target_lower in note.title.lower()
                    ):
                        conflict_note = note
                        break

            slug = _slugify(f"{flg.kind}-{flg.target}")
            base_path = f"{NOTES_DIR}/{slug}.md"
            note_path = remapped_paths.get(base_path, base_path)
            supersedes_path: str | None = None
            shadowed_by_repo = using_overlay and (
                (repo_root / note_path).exists() or (repo_root / note_path).is_symlink()
            )
            hidden_on_disk = (
                note_path not in existing_by_path
                and note_path not in pending_by_path
                and (read_root / note_path).exists()
            )
            if note_path == base_path and (shadowed_by_repo or hidden_on_disk):
                # Avoid overwriting a hidden/superseded note or creating a shadowed overlay note
                if hidden_on_disk:
                    supersedes_path = base_path
                counter = 2
                candidate = f"{NOTES_DIR}/{slug}-{counter}.md"
                while (
                    candidate in pending_by_path
                    or (read_root / candidate).exists()
                    or (using_overlay and ((repo_root / candidate).exists() or (repo_root / candidate).is_symlink()))
                ):
                    counter += 1
                    candidate = f"{NOTES_DIR}/{slug}-{counter}.md"
                remapped_paths[base_path] = candidate
                note_path = candidate

            conflict_msg: str | None = None
            if conflict_note is not None:
                conflict_msg = (
                    f"Flag {flg.id} ({flg.kind}) contradicts existing note "
                    f"{conflict_note.path} ('{conflict_note.title}'); review both before merging."
                )

            if note_path in pending_by_path:
                edit = pending_by_path[note_path]
                extra = f"\n\n- Update ({cite}): {flg.detail}\n"
                if conflict_msg and conflict_msg not in edit.content:
                    extra += f"\n> **Conflict:** {conflict_msg}\n"
                edit.content = edit.content.rstrip() + extra
                edit.citations.append(cite)
                edit.summary = f"Document {flg.target} from {', '.join(edit.citations)}"
                if conflict_msg and not edit.conflict_warning:
                    edit.conflict_warning = conflict_msg
            else:
                title = f"{flg.target} ({flg.kind})"
                body_lines = [flg.detail, "", f"Sources: {cite}"]
                if conflict_msg is not None:
                    body_lines.extend(["", f"> **Conflict:** {conflict_msg}"])

                content = format_note_markdown(
                    title,
                    "\n".join(body_lines),
                    [flg.target],
                    kind="gotcha" if flg.kind in ("wrong", "stale") else "architecture",
                    sources=[cite],
                    verified_commit=inputs.head_sha,
                    status="active",
                    supersedes=supersedes_path,
                )
                if note_path in existing_by_path and (read_root / note_path).is_file():
                    prev = (read_root / note_path).read_text("utf-8", "replace").rstrip()
                    content = prev + f"\n\n- Update ({cite}): {flg.detail}\n"

                edit = ProposedEdit(
                    path=note_path,
                    content=content,
                    summary=f"Document {flg.target} from {cite}",
                    citations=[cite],
                    conflict_warning=conflict_msg,
                )
                pending_by_path[note_path] = edit
                proposal.edits.append(edit)
            proposal.resolved_flag_ids.append(flg.id)

        # Surface stale notes whose referenced files changed since verified_commit
        for st in inputs.stale_notes:
            if st.note.path in pending_by_path:
                continue
            if using_overlay and st.note.layer == "repo":
                continue
            cite = f"stale:{st.note.path}"
            changed_desc = ", ".join(st.changed_files) if st.changed_files else st.reason
            body = (
                st.note.body.rstrip()
                + f"\n\n> **Stale check ({cite}):** {st.reason}"
                + (f" ({changed_desc})" if st.changed_files else "")
                + ".\n"
            )
            sources = list(st.note.sources)
            if cite not in sources:
                sources.append(cite)
            content = format_note_markdown(
                st.note.title,
                body,
                st.note.tags or [st.note.title],
                kind=st.note.kind,
                sources=sources,
                verified_commit=inputs.head_sha or st.note.verified_commit,
                status="stale",
                supersedes=st.note.supersedes,
                meta=st.note.meta or None,
            )
            edit = ProposedEdit(
                path=st.note.path,
                content=content,
                summary=f"Flag stale note {st.note.path} ({st.reason})",
                citations=[cite],
            )
            pending_by_path[st.note.path] = edit
            proposal.edits.append(edit)

        # If there were no open flags or stale notes, summarize notable recent PRs/commits into one note
        if not proposal.edits and inputs.changes:
            top = inputs.changes[:5]
            cites = [c.source_id for c in top]
            bullets = [f"- {c.source_id}: {c.title}" for c in top]
            content = format_note_markdown(
                "Recent repository changes",
                "\n".join([*bullets, "", f"Sources: {', '.join(cites)}"]),
                ["repo"],
                kind="architecture",
                sources=cites,
                verified_commit=inputs.head_sha,
                status="active",
            )
            summary_path = f"{NOTES_DIR}/recent-changes.md"
            if using_overlay and ((repo_root / summary_path).exists() or (repo_root / summary_path).is_symlink()):
                summary_path = f"{NOTES_DIR}/recent-changes-overlay.md"
                counter = 2
                while (repo_root / summary_path).exists() or (repo_root / summary_path).is_symlink():
                    summary_path = f"{NOTES_DIR}/recent-changes-overlay-{counter}.md"
                    counter += 1
            proposal.edits.append(
                ProposedEdit(
                    path=summary_path,
                    content=content,
                    summary=f"Summarize {len(top)} recent change(s)",
                    citations=cites,
                )
            )

        # Record failed traces as dropped or cited context
        for idx, tr in enumerate(inputs.traces):
            if tr.get("passed") is False:
                proposal.dropped.append(
                    DroppedItem(
                        source=f"trace:{tr.get('task_id', idx)}",
                        reason="Recorded trace failure for maintainer review",
                    )
                )

        return proposal


def _resolve_llm_config(model: str | None = None) -> tuple[str, str, str]:
    """Return ``(model, api_key, base_url)`` with safe OpenRouter/OpenAI routing."""
    curator_key = os.environ.get("ATLAS_CURATOR_API_KEY")
    openrouter_key = os.environ.get("OPENROUTER_API_KEY")
    openai_key = os.environ.get("OPENAI_API_KEY")
    api_key = curator_key or openrouter_key or openai_key
    if not api_key:
        raise RuntimeError(
            "No curator model API key found. Set ATLAS_CURATOR_API_KEY, "
            "OPENROUTER_API_KEY, or OPENAI_API_KEY (or pass --stub)."
        )

    explicit_model = (
        model
        or os.environ.get("ATLAS_CURATOR_MODEL")
        or os.environ.get("ATLAS_BENCH_FRONTIER_MODEL")
    )
    explicit_url = os.environ.get("ATLAS_CURATOR_BASE_URL") or os.environ.get("OPENAI_BASE_URL")

    if explicit_url:
        base_url = explicit_url.rstrip("/")
        chosen_model = explicit_model or DEFAULT_CURATOR_MODEL
    elif curator_key:
        chosen_model = explicit_model or DEFAULT_CURATOR_MODEL
        base_url = DEFAULT_OPENROUTER_URL if "/" in chosen_model else DEFAULT_OPENAI_URL
    elif openrouter_key:
        base_url = DEFAULT_OPENROUTER_URL
        chosen_model = explicit_model or DEFAULT_CURATOR_MODEL
    else:
        base_url = DEFAULT_OPENAI_URL
        chosen_model = explicit_model or DEFAULT_OPENAI_CURATOR_MODEL

    return chosen_model, api_key, base_url


class OpenAICompatCurator:
    """Calls an OpenAI-compatible chat endpoint (OpenRouter or OpenAI) to draft curator edits."""

    def __init__(self, model: str | None = None):
        self.model, self.api_key, self.base_url = _resolve_llm_config(model)

    def _build_prompt(self, inputs: CurateInputs) -> tuple[str, str]:
        system = (
            "You are the Atlas Knowledge Factory curator. Given open flags, stale notes, recent PRs/issues/commits, "
            "optional run traces, repository config (.atlas/config.yaml), and existing notes/skills, propose minimal, "
            "accurate updates to .atlas/notes/*.md and skills/*/SKILL.md.\n"
            "Rules:\n"
            "1. Only edit paths matching '.atlas/notes/<slug>.md' or 'skills/<name>/SKILL.md'.\n"
            "2. Format .atlas/notes/*.md with v1 YAML frontmatter (schema_version: 1, kind, about, sources, "
            "verified_commit, status: active) followed by a Markdown heading and concise body.\n"
            "3. Every edit MUST cite at least one source ID (e.g. 'flag:<id>', 'stale:<path>', 'pr:#<n>', "
            "'issue:#<n>', 'commit:<sha>') both in 'citations' and inside the note.\n"
            "4. Never silently contradict an existing note: if a flag or change conflicts with an existing note, "
            "set 'conflict_warning' and include a '> **Conflict:** ...' callout.\n"
            "5. Put one-off noise in 'dropped' instead of bloating notes.\n"
            "6. Respond with ONLY valid JSON matching:\n"
            '{"edits": [{"path": "...", "content": "...", "summary": "...", "citations": ["..."], '
            '"conflict_warning": null}], "resolved_flag_ids": ["..."], '
            '"dropped": [{"source": "...", "reason": "..."}]}'
        )
        payload = {
            "head_sha": inputs.head_sha,
            "config": {
                "repo": inputs.config.repo,
                "note_kinds": list(inputs.config.allowed_note_kinds()),
                "scopes": inputs.config.scopes,
                "curator": inputs.config.curator,
            },
            "open_flags": [
                {"id": f.id, "kind": f.kind, "target": f.target, "detail": f.detail, "commit": f.commit}
                for f in inputs.flags
            ],
            "stale_notes": [
                {
                    "path": st.note.path,
                    "title": st.note.title,
                    "reason": st.reason,
                    "changed_files": st.changed_files,
                }
                for st in inputs.stale_notes
            ],
            "recent_changes": [
                {"source_id": c.source_id, "title": c.title, "summary": c.summary}
                for c in inputs.changes[:20]
            ],
            "traces_sample": inputs.traces[:20],
            "existing_notes": [
                {
                    "path": n.path,
                    "title": n.title,
                    "kind": n.kind,
                    "tags": n.tags,
                    "verified_commit": n.verified_commit,
                    "status": n.status,
                    "body": n.body[:400],
                }
                for n in inputs.notes
            ],
            "existing_skills": {k: v[:800] for k, v in inputs.skills.items()},
        }
        return system, json.dumps(payload, indent=2)

    def propose(self, inputs: CurateInputs) -> CurateProposal:
        system, user = self._build_prompt(inputs)
        body = json.dumps({
            "model": self.model,
            "temperature": 0.1,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=90) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        raw_text = data["choices"][0]["message"]["content"].strip()
        if raw_text.startswith("```"):
            raw_text = re.sub(r"^```[a-zA-Z0-9_-]*\n", "", raw_text)
            raw_text = re.sub(r"\n```$", "", raw_text).strip()
        parsed = json.loads(raw_text)

        proposal = CurateProposal()
        for item in parsed.get("edits") or []:
            if not isinstance(item, dict):
                continue
            proposal.edits.append(
                ProposedEdit(
                    path=str(item.get("path") or ""),
                    content=str(item.get("content") or ""),
                    summary=str(item.get("summary") or "Curated update"),
                    citations=[str(c) for c in (item.get("citations") or [])],
                    conflict_warning=(
                        str(item["conflict_warning"]) if item.get("conflict_warning") else None
                    ),
                )
            )
        proposal.resolved_flag_ids = [str(fid) for fid in (parsed.get("resolved_flag_ids") or [])]
        for d in parsed.get("dropped") or []:
            if isinstance(d, dict):
                proposal.dropped.append(
                    DroppedItem(source=str(d.get("source") or ""), reason=str(d.get("reason") or ""))
                )
        return proposal


def _build_flag_resolution_content(repo: Path, resolved_ids: list[str]) -> tuple[str, str, str] | None:
    """Return ``(rel_path, before_text, after_text)`` for append-only flag resolution lines."""
    if not resolved_ids:
        return None
    rel = f"{FLAGS_DIR}/{FLAGS_FILE}"
    path = repo / rel
    before = path.read_text("utf-8", "replace") if path.is_file() else ""
    now = datetime.now(timezone.utc).isoformat()
    prefix = "" if (not before or before.endswith("\n")) else "\n"
    appended = "".join(
        json.dumps({"id": fid, "status": "resolved", "resolved_at": now}, ensure_ascii=False) + "\n"
        for fid in resolved_ids
    )
    return rel, before, before + prefix + appended


def build_unified_diff(
    repo: Path,
    proposal: CurateProposal,
    *,
    write_root: Path | None = None,
    state_dir: Path | None = None,
) -> str:
    """Compute a unified diff for all proposed edits and in-repo flag resolutions without mutating disk."""
    repo_root = repo.resolve()
    target_root = (write_root or repo_root).resolve()
    flag_root = (state_dir or repo_root).resolve()
    chunks: list[str] = []

    for edit in proposal.edits:
        target = _edit_target(target_root, edit)
        before = target.read_text("utf-8", "replace") if target.is_file() else ""
        from_label = f"a/{edit.path}" if before else "/dev/null"
        diff = difflib.unified_diff(
            before.splitlines(keepends=True),
            edit.content.splitlines(keepends=True),
            fromfile=from_label,
            tofile=f"b/{edit.path}",
        )
        text = "".join(diff)
        if text:
            chunks.append(text)

    if flag_root == target_root:
        flag_update = _build_flag_resolution_content(target_root, proposal.resolved_flag_ids)
        if flag_update is not None:
            rel, before, after = flag_update
            diff = difflib.unified_diff(
                before.splitlines(keepends=True),
                after.splitlines(keepends=True),
                fromfile=f"a/{rel}" if before else "/dev/null",
                tofile=f"b/{rel}",
            )
            text = "".join(diff)
            if text:
                chunks.append(text)

    return "".join(chunks)


def apply_proposal(
    repo: Path,
    proposal: CurateProposal,
    *,
    write_root: Path | None = None,
    state_dir: Path | None = None,
    resolve_external_flags: bool = True,
) -> list[str]:
    """Write validated edits to ``write_root`` (default ``repo``) and resolve flags in ``state_dir`` (default ``repo``)."""
    repo_root = repo.resolve()
    target_root = (write_root or repo_root).resolve()
    flag_root = (state_dir or repo_root).resolve()
    touched: list[str] = []

    for edit in proposal.edits:
        target = _edit_target(target_root, edit)
        target.parent.mkdir(parents=True, exist_ok=True)
        mode = "x" if edit.path.startswith(GUARDRAILS_DIR + "/") else "w"
        with target.open(mode, encoding="utf-8") as out:
            out.write(edit.content)
        touched.append(edit.path)

    if flag_root == target_root:
        rel = resolve_flags(flag_root, proposal.resolved_flag_ids)
        if rel is not None:
            touched.append(rel)
    elif resolve_external_flags:
        resolve_flags(flag_root, proposal.resolved_flag_ids)

    return touched


def format_pr_body(proposal: CurateProposal, prove_summary: str | None = None) -> str:
    lines = ["## Atlas Curator Proposal", ""]
    if proposal.edits:
        lines.append("### Proposed knowledge updates")
        if any(e.path.startswith(GUARDRAILS_DIR + "/") for e in proposal.edits):
            lines.append("Guardrails are inactive. To approve a rule, review its scope and sources "
                         "and change `status: proposed` to `status: active` before merging.")
        for e in proposal.edits:
            cites = ", ".join(f"`{c}`" for c in e.citations)
            lines.append(f"- `{e.path}` — {e.summary} (sources: {cites})")
            if e.conflict_warning:
                lines.append(f"  - **Conflict warning:** {e.conflict_warning}")
        lines.append("")
    if proposal.resolved_flag_ids:
        lines.append(
            "### Resolved flags\n"
            + ", ".join(f"`{fid}`" for fid in proposal.resolved_flag_ids)
            + "\n"
        )
    if proposal.dropped:
        lines.append("### Dropped / skipped")
        for d in proposal.dropped:
            lines.append(f"- `{d.source}`: {d.reason}")
        lines.append("")
    if prove_summary:
        lines.extend(["### Replay proof", "", prove_summary, ""])
    return "\n".join(lines).strip() + "\n"


def _open_branch_and_pr(
    repo: Path,
    proposal: CurateProposal,
    *,
    base_branch: str = "main",
    prove_summary: str | None = None,
    write_root: Path | None = None,
    state_dir: Path | None = None,
) -> tuple[str, str | None]:
    repo_root = repo.resolve()
    git_root = (write_root or repo).resolve()
    if git_root != repo_root:
        try:
            overlay_top = Path(_git("rev-parse", "--show-toplevel", cwd=git_root)).resolve()
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(
                f"Overlay directory {git_root} is not inside a git repository; cannot open a curator PR."
            ) from exc
        try:
            repo_top = Path(_git("rev-parse", "--show-toplevel", cwd=repo_root)).resolve()
        except subprocess.CalledProcessError:
            repo_top = repo_root
        if overlay_top == repo_top:
            raise RuntimeError(
                f"Overlay directory {git_root} resolves to the source repository ({repo_top}); "
                f"refusing to create a curator branch in the source repo."
            )

    branch = f"atlas/curate-{int(time.time())}"
    if branch in PROTECTED_BRANCHES:
        raise RuntimeError(f"Refusing to push to protected branch: {branch}")

    start_point = None
    for candidate in (f"origin/{base_branch}", base_branch):
        try:
            _git("rev-parse", "--verify", candidate, cwd=git_root)
            start_point = candidate
            break
        except subprocess.CalledProcessError:
            continue

    if start_point:
        _git("checkout", "-b", branch, start_point, cwd=git_root)
    else:
        _git("checkout", "-b", branch, cwd=git_root)
    touched = apply_proposal(
        repo,
        proposal,
        write_root=git_root,
        state_dir=state_dir,
        resolve_external_flags=False,
    )
    if not touched:
        return branch, None

    _git("add", "--", *touched, cwd=git_root)
    _git(
        "commit",
        "--only",
        "-m",
        f"atlas curate: update {len(proposal.edits)} knowledge file(s)",
        "--",
        *touched,
        cwd=git_root,
    )
    _git("push", "-u", "origin", branch, cwd=git_root)

    flag_root = (state_dir or repo_root).resolve()
    if flag_root != git_root:
        resolve_flags(flag_root, proposal.resolved_flag_ids)

    title = f"Atlas curator: {len(proposal.edits)} knowledge update(s)"
    body = format_pr_body(proposal, prove_summary=prove_summary)

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    try:
        remote = _git("config", "--get", "remote.origin.url", cwd=git_root)
    except subprocess.CalledProcessError:
        remote = ""
    slug = parse_github_repo(remote)
    if token and slug:
        pr = _github_post_json(
            f"https://api.github.com/repos/{slug}/pulls",
            token,
            {"title": title, "body": body, "head": branch, "base": base_branch},
        )
        return branch, pr.get("html_url")

    # Fallback to gh CLI if authenticated
    proc = subprocess.run(
        ["gh", "pr", "create", "--base", base_branch, "--head", branch, "--title", title, "--body", body],
        cwd=str(git_root),
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0:
        return branch, proc.stdout.strip().splitlines()[-1]
    return branch, None


def run_curate(
    repo: Path,
    *,
    since: str | None = None,
    traces_path: Path | None = None,
    dry_run: bool = False,
    use_stub: bool = False,
    model: str | None = None,
    base_branch: str = "main",
    offline: bool = False,
    overlay: Path | str | None = None,
    state_dir: Path | str | None = None,
    client: CuratorClient | None = None,
    trace_loader: Callable[[Path | None], list[dict[str, Any]]] | None = None,
    prove_fn: Callable[[Path, CurateProposal], str | None] | None = None,
) -> CurateResult:
    """Run the curator pipeline and either return a dry-run diff or open a PR."""
    inputs = collect_inputs(
        repo,
        since=since,
        traces_path=traces_path,
        offline=offline or use_stub,
        overlay=overlay,
        state_dir=state_dir,
        trace_loader=trace_loader,
    )
    write_root = inputs.overlay or inputs.repo
    curator: CuratorClient = client or (StubCurator() if use_stub else OpenAICompatCurator(model=model))
    note_inputs = replace(inputs, flags=[f for f in inputs.flags if f.kind != "preference"],
                          review_preferences=[])
    raw_proposal = curator.propose(note_inputs)
    proposal = validate_proposal(note_inputs, raw_proposal)
    _add_preferences(inputs, proposal)
    diff = build_unified_diff(
        inputs.repo,
        proposal,
        write_root=write_root,
        state_dir=inputs.state_dir,
    )
    prove_summary = prove_fn(inputs.repo, proposal) if (prove_fn and proposal.edits) else None

    if dry_run or not proposal.edits:
        return CurateResult(proposal=proposal, diff=diff, prove_summary=prove_summary)

    branch, pr_url = _open_branch_and_pr(
        inputs.repo,
        proposal,
        base_branch=base_branch,
        prove_summary=prove_summary,
        write_root=write_root,
        state_dir=inputs.state_dir,
    )
    return CurateResult(
        proposal=proposal,
        diff=diff,
        branch=branch,
        pr_url=pr_url,
        prove_summary=prove_summary,
    )
