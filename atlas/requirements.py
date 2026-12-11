"""Pluggable requirement ingestion and code linking (Phase 6).

Links external requirements (GitHub Issues first; Jira/Linear via pluggable
providers) to the codebase source of truth at the top layer of abstraction
(modules/scopes) with drill-down to implementing PRs, files, and symbols.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .config import AtlasConfig, load_config
from .indexer import EXTENSIONS, IGNORE_DIRS, extract, git
from .store import RequirementLink, RequirementPR, RequirementRecord, Store

GITHUB_API_BASE = "https://api.github.com"

# Matches closing keywords like "Closes #12", "Fixes owner/repo#12", "Resolves #12"
_CLOSING_RE = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#(\d+)\b",
    re.IGNORECASE,
)
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")

Fetcher = Callable[[str, dict[str, str]], tuple[int, Any]]


@dataclass
class RawRequirement:
    provider: str
    external_id: str
    title: str
    body: str = ""
    state: str = "open"
    labels: list[str] = field(default_factory=list)
    url: str = ""
    updated_at: str = ""
    prs: list[RequirementPR] = field(default_factory=list)
    pr_files: dict[str, list[str]] = field(default_factory=dict)
    commits: list[str] = field(default_factory=list)


class RequirementProvider(ABC):
    """Pluggable requirement tracker adapter (GitHub, Jira, Linear, etc.)."""

    name: str = "custom"

    @abstractmethod
    def fetch(
        self,
        repo: Path,
        *,
        repo_slug: str | None = None,
        state: str = "all",
        limit: int = 100,
    ) -> list[RawRequirement]:
        """Fetch requirements and any linked PRs from the tracker."""


def parse_github_slug(remote_url: str) -> str | None:
    """Extract ``owner/repo`` from an HTTPS or SSH GitHub remote URL."""
    raw = remote_url.strip()
    if not raw:
        return None
    # Strip credentials if any
    if "://" in raw:
        parts = urllib.parse.urlsplit(raw)
        host = (parts.hostname or "").lower()
        if host not in ("github.com", "www.github.com"):
            return None
        path = parts.path.strip("/")
    elif raw.startswith("git@github.com:"):
        path = raw[len("git@github.com:"):].strip("/")
    else:
        return None
    if path.endswith(".git"):
        path = path[:-4]
    segs = [s for s in path.split("/") if s]
    if len(segs) >= 2:
        return f"{segs[0]}/{segs[1]}"
    return None


def _extract_slug_from_issue(issue: dict[str, Any], fallback: str) -> str:
    """Resolve the canonical ``owner/repo`` from a GitHub issue payload (handles renames)."""
    repo_url = issue.get("repository_url")
    if isinstance(repo_url, str) and "/repos/" in repo_url:
        _, _, tail = repo_url.partition("/repos/")
        parts = [p for p in tail.strip("/").split("/") if p]
        if len(parts) >= 2:
            return f"{parts[0]}/{parts[1]}"
    html_url = issue.get("html_url")
    if isinstance(html_url, str):
        parsed = parse_github_slug(html_url)
        if parsed:
            return parsed
    return fallback


def _source_matches_slug(src: dict[str, Any], slug: str) -> bool:
    """Return False if a GitHub timeline source explicitly belongs to another repository."""
    target = slug.strip().lower()
    repo_obj = src.get("repository")
    if isinstance(repo_obj, dict) and repo_obj.get("full_name"):
        return str(repo_obj["full_name"]).strip().lower() == target
    repo_url = src.get("repository_url")
    if isinstance(repo_url, str) and "/repos/" in repo_url:
        _, _, tail = repo_url.partition("/repos/")
        parts = [p for p in tail.strip("/").split("/") if p]
        if len(parts) >= 2:
            return f"{parts[0]}/{parts[1]}".lower() == target
    pr_obj = src.get("pull_request")
    if isinstance(pr_obj, dict):
        pr_url = pr_obj.get("url") or pr_obj.get("html_url")
        if isinstance(pr_url, str):
            if "/repos/" in pr_url:
                _, _, tail = pr_url.partition("/repos/")
                parts = [p for p in tail.strip("/").split("/") if p]
                if len(parts) >= 2:
                    return f"{parts[0]}/{parts[1]}".lower() == target
            parsed = parse_github_slug(pr_url)
            if parsed:
                return parsed.lower() == target
    html_url = src.get("html_url")
    if isinstance(html_url, str):
        parsed = parse_github_slug(html_url)
        if parsed:
            return parsed.lower() == target
    return True


def _default_fetcher(url: str, headers: dict[str, str]) -> tuple[int, Any]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=20.0) as resp:
            status = getattr(resp, "status", 200)
            body = resp.read().decode("utf-8", "replace")
            return status, json.loads(body) if body.strip() else None
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:
            pass
        try:
            payload = json.loads(body) if body.strip() else None
        except json.JSONDecodeError:
            payload = body
        return exc.code, payload


class GitHubProvider(RequirementProvider):
    """GitHub Issues + linked PRs ingestion adapter."""

    name = "github"

    def __init__(
        self,
        *,
        token: str | None = None,
        api_base: str = GITHUB_API_BASE,
        fetcher: Fetcher | None = None,
    ):
        self.token = token if token is not None else (
            os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
        )
        self.api_base = api_base.rstrip("/")
        self.fetcher = fetcher or _default_fetcher

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "atlas-requirements",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _get(self, path: str) -> tuple[int, Any]:
        url = path if path.startswith(("http://", "https://")) else f"{self.api_base}{path}"
        return self.fetcher(url, self._headers())

    def _resolve_slug(self, repo: Path, repo_slug: str | None) -> str:
        if repo_slug and "/" in repo_slug:
            return repo_slug.strip().strip("/")
        remote = git(repo, "remote", "get-url", "origin") or ""
        parsed = parse_github_slug(remote)
        if parsed:
            return parsed
        raise ValueError(
            "Could not determine GitHub owner/repo from git remote 'origin'. "
            "Pass --repo-slug owner/repo or set 'repo: owner/repo' in .atlas/config.yaml."
        )

    def fetch(
        self,
        repo: Path,
        *,
        repo_slug: str | None = None,
        state: str = "all",
        limit: int = 100,
    ) -> list[RawRequirement]:
        slug = self._resolve_slug(repo, repo_slug)
        issues: list[dict[str, Any]] = []
        page = 1
        per_page = min(max(limit, 1), 100)

        while len(issues) < limit:
            status, data = self._get(
                f"/repos/{slug}/issues?state={urllib.parse.quote(state)}"
                f"&per_page={per_page}&page={page}&sort=updated&direction=desc"
            )
            if status == 410:
                # Repo explicitly has GitHub Issues disabled
                return []
            if status >= 400:
                msg = data.get("message", str(data)) if isinstance(data, dict) else str(data)
                raise RuntimeError(f"GitHub API error ({status}) fetching issues for {slug}: {msg}")
            if not isinstance(data, list) or not data:
                break
            for item in data:
                if not isinstance(item, dict):
                    continue
                # GitHub's /issues endpoint includes PRs; skip them here.
                if "pull_request" in item:
                    continue
                issues.append(item)
                if len(issues) >= limit:
                    break
            if len(data) < per_page:
                break
            page += 1

        results: list[RawRequirement] = []
        pr_cache: dict[str, tuple[RequirementPR | None, list[str]]] = {}

        for issue in issues:
            num = str(issue.get("number", ""))
            if not num:
                continue
            labels = [
                str(lb["name"])
                for lb in (issue.get("labels") or [])
                if isinstance(lb, dict) and lb.get("name")
            ]
            issue_slug = _extract_slug_from_issue(issue, slug)
            prs, pr_files, commits = self._linked_prs_for_issue(repo, issue_slug, num, pr_cache)
            results.append(
                RawRequirement(
                    provider=self.name,
                    external_id=num,
                    title=str(issue.get("title") or "").strip(),
                    body=str(issue.get("body") or ""),
                    state=str(issue.get("state") or "open").lower(),
                    labels=labels,
                    url=str(issue.get("html_url") or ""),
                    updated_at=str(issue.get("updated_at") or ""),
                    prs=prs,
                    pr_files=pr_files,
                    commits=commits,
                )
            )
        return results

    def _linked_prs_for_issue(
        self,
        repo: Path,
        slug: str,
        issue_number: str,
        pr_cache: dict[str, tuple[RequirementPR | None, list[str]]],
    ) -> tuple[list[RequirementPR], dict[str, list[str]], list[str]]:
        status, events = self._get(f"/repos/{slug}/issues/{issue_number}/timeline?per_page=100")
        if status in (401, 403, 429) or status >= 500:
            msg = events.get("message", str(events)) if isinstance(events, dict) else str(events)
            raise RuntimeError(
                f"GitHub API error ({status}) fetching timeline for {slug}#{issue_number}: {msg}"
            )
        pr_numbers: list[str] = []
        commits: list[str] = []

        if status == 200 and isinstance(events, list):
            for ev in events:
                if not isinstance(ev, dict):
                    continue
                ev_type = ev.get("event")
                if ev_type == "closed" and ev.get("commit_id"):
                    sha = str(ev["commit_id"]).strip()
                    if sha and sha not in commits:
                        commits.append(sha)
                elif ev_type == "cross-referenced":
                    src = (ev.get("source") or {}).get("issue") or {}
                    if (
                        isinstance(src, dict)
                        and src.get("pull_request")
                        and src.get("number")
                        and _source_matches_slug(src, slug)
                    ):
                        pr_num = str(src["number"])
                        if pr_num not in pr_numbers:
                            pr_numbers.append(pr_num)
                elif ev_type == "connected":
                    src = ev.get("source") or ev.get("subject") or {}
                    if isinstance(src, dict) and src.get("number") and _source_matches_slug(src, slug):
                        pr_num = str(src["number"])
                        if pr_num not in pr_numbers:
                            pr_numbers.append(pr_num)

        prs: list[RequirementPR] = []
        pr_files: dict[str, list[str]] = {}
        for pr_num in pr_numbers[:5]:
            if pr_num not in pr_cache:
                pr_cache[pr_num] = self._fetch_pr(repo, slug, pr_num)
            pr_obj, files = pr_cache[pr_num]
            if pr_obj is not None:
                prs.append(pr_obj)
                if files:
                    pr_files[pr_num] = files
        return prs, pr_files, commits

    def _fetch_pr(self, repo: Path, slug: str, pr_number: str) -> tuple[RequirementPR | None, list[str]]:
        status, data = self._get(f"/repos/{slug}/pulls/{pr_number}")
        if status in (401, 403, 429) or status >= 500:
            msg = data.get("message", str(data)) if isinstance(data, dict) else str(data)
            raise RuntimeError(f"GitHub API error ({status}) fetching PR {slug}#{pr_number}: {msg}")
        if status != 200 or not isinstance(data, dict):
            return None, []
        merged = bool(data.get("merged") or data.get("merged_at"))
        raw_state = str(data.get("state") or "").lower()
        state = "merged" if merged else raw_state
        merge_sha = str(data.get("merge_commit_sha") or "").strip()
        pr = RequirementPR(
            pr_number=str(data.get("number") or pr_number),
            title=str(data.get("title") or "").strip(),
            state=state,
            merge_commit=merge_sha,
            url=str(data.get("html_url") or ""),
        )
        files: list[str] = []
        if state != "closed" and not _commit_has_local_diff(repo, merge_sha):
            f_status, f_data = self._get(f"/repos/{slug}/pulls/{pr_number}/files?per_page=100")
            if f_status in (401, 403, 429) or f_status >= 500:
                msg = f_data.get("message", str(f_data)) if isinstance(f_data, dict) else str(f_data)
                raise RuntimeError(
                    f"GitHub API error ({f_status}) fetching files for PR {slug}#{pr_number}: {msg}"
                )
            if f_status == 200 and isinstance(f_data, list):
                for item in f_data:
                    if isinstance(item, dict) and item.get("filename"):
                        files.append(str(item["filename"]))
        return pr, files


PROVIDERS: dict[str, type[RequirementProvider]] = {
    "github": GitHubProvider,
}


def register_provider(name: str, cls: type[RequirementProvider]) -> None:
    """Register a custom requirement provider (e.g., Jira or Linear)."""
    PROVIDERS[name.strip().lower()] = cls


def get_provider(name: str, **kwargs: Any) -> RequirementProvider:
    key = name.strip().lower()
    if key not in PROVIDERS:
        avail = ", ".join(sorted(PROVIDERS))
        raise ValueError(f"Unknown requirements provider {name!r} (available: {avail})")
    return PROVIDERS[key](**kwargs)


# --- git history & top-layer abstraction linking ------------------------------

def _commit_exists(repo: Path, sha: str) -> bool:
    if not sha:
        return False
    out = git(repo, "cat-file", "-t", sha)
    return out == "commit"


def _commit_has_local_diff(repo: Path, sha: str) -> bool:
    """Return True if ``sha`` exists locally and is not a shallow-graft boundary commit."""
    if not _commit_exists(repo, sha):
        return False
    if git(repo, "rev-parse", "--verify", f"{sha}^") is not None:
        return True
    # No parent locally: safe only when this is a genuine root commit (not a shallow repo)
    return git(repo, "rev-parse", "--is-shallow-repository") != "true"


def commit_changed_lines(repo: Path, sha: str) -> dict[str, list[tuple[int, int]]]:
    """Return ``{file_path: [(line_start, line_end), ...]}`` changed by ``sha``."""
    if not _commit_has_local_diff(repo, sha):
        return {}
    result: dict[str, list[tuple[int, int]]] = {}

    # First collect all changed file paths (including deletions/renames)
    try:
        names = subprocess.run(
            [
                "git", "-C", str(repo), "-c", "core.quotepath=false",
                "diff-tree", "--no-commit-id", "--name-only", "-r", "-m", "--first-parent", sha,
            ],
            capture_output=True,
            text=True,
            errors="replace",
            check=True,
        ).stdout.splitlines()
        for p in names:
            p = p.strip()
            if p:
                result.setdefault(p, [])
    except (subprocess.CalledProcessError, FileNotFoundError):
        return {}

    # Then parse zero-context unified diff hunks for exact line ranges
    try:
        diff_text = subprocess.run(
            [
                "git", "-C", str(repo), "-c", "core.quotepath=false",
                "show", "--unified=0", "--no-color", "-m", "--first-parent", "--format=", sha,
            ],
            capture_output=True,
            text=True,
            errors="replace",
            check=True,
        ).stdout
    except (subprocess.CalledProcessError, FileNotFoundError):
        return result

    current_file: str | None = None
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:].strip()
            result.setdefault(current_file, [])
        elif line.startswith("+++ /dev/null"):
            current_file = None
        elif current_file and line.startswith("@@ "):
            m = _HUNK_RE.match(line)
            if m:
                start = int(m.group(1))
                count = int(m.group(2)) if m.group(2) is not None else 1
                end = start + max(count - 1, 0)
                result[current_file].append((start, end))
    return result


def find_commits_for_issue(repo: Path, issue_number: str) -> list[str]:
    """Fallback: scan local git log for commits mentioning ``#<issue_number>``."""
    if not issue_number.isdigit():
        return []
    try:
        out = subprocess.run(
            [
                "git", "-C", str(repo), "log",
                f"--grep=#{issue_number}",
                "--fixed-strings",
                "--format=%H%x1f%B%x1e",
                "-n", "20",
            ],
            capture_output=True,
            text=True,
            errors="replace",
            check=True,
        ).stdout
    except (subprocess.CalledProcessError, FileNotFoundError):
        return []

    exact_re = re.compile(rf"(?:^|[^0-9])#{re.escape(issue_number)}(?:[^0-9]|$)")
    shas: list[str] = []
    for entry in out.split("\x1e"):
        if "\x1f" not in entry:
            continue
        sha, body = entry.split("\x1f", 1)
        sha = sha.strip()
        if not sha:
            continue
        # Prefer explicit closing keywords or exact #N token
        if _CLOSING_RE.search(body) and any(m == issue_number for m in _CLOSING_RE.findall(body)):
            if sha not in shas:
                shas.append(sha)
        elif exact_re.search(body):
            if sha not in shas:
                shas.append(sha)
    return shas


def resolve_module_for_path(file_path: str, scopes: list[str] | None = None, depth: int = 2) -> str:
    """Map a file path to the top layer of abstraction: configured scope or top module."""
    clean = file_path.strip()
    while clean.startswith("./"):
        clean = clean[2:]
    clean = clean.lstrip("/")
    if not clean:
        return ""
    parts = clean.split("/")
    stem = Path(clean).stem.lower()
    lower_parts = [p.lower() for p in parts]

    if scopes:
        # 1. Exact path prefix match against configured scopes (longest prefix wins)
        best_scope = ""
        for sc in scopes:
            sc_clean = sc.strip().strip("/")
            if not sc_clean:
                continue
            if clean == sc_clean or clean.startswith(sc_clean + "/"):
                if len(sc_clean) > len(best_scope):
                    best_scope = sc_clean
        if best_scope:
            return best_scope
        # 2. Segment or file-stem match (e.g. scope "blueprints" -> "src/flask/sansio/blueprints.py")
        for sc in scopes:
            sc_low = sc.strip().lower()
            if sc_low and (sc_low in lower_parts or sc_low == stem):
                return sc.strip()

    return "/".join(parts[:depth]) if len(parts) > depth else "/".join(parts[:-1]) or "."


def _scope_hints_from_issue(raw: RawRequirement, scopes: list[str]) -> list[str]:
    """Match an unlinked requirement's labels/title against declared repo scopes."""
    if not scopes:
        return []
    label_set = {lb.strip().lower() for lb in raw.labels}
    title_tokens = set(re.findall(r"[a-z0-9_-]+", raw.title.lower()))
    matched: list[str] = []
    for sc in scopes:
        sc_low = sc.strip().lower()
        if not sc_low:
            continue
        sc_leaf = sc_low.split("/")[-1]
        if sc_low in label_set or sc_leaf in label_set or sc_low in title_tokens or sc_leaf in title_tokens:
            if sc not in matched:
                matched.append(sc)
    return matched


def _symbols_for_hunks(
    repo: Path,
    sha: str,
    store: Store,
    file_path: str,
    hunks: list[tuple[int, int]],
) -> list[str]:
    if not hunks or any(part in IGNORE_DIRS for part in Path(file_path).parts):
        return []
    # Extract symbols from the file at commit `sha` so later line shifts in HEAD
    # cannot cause commit hunk line ranges to match unrelated symbols.
    lang = EXTENSIONS.get(Path(file_path).suffix)
    sym_ranges: list[tuple[str, int, int]] = []
    if lang and _commit_exists(repo, sha):
        try:
            blob = subprocess.run(
                ["git", "-C", str(repo), "show", f"{sha}:{file_path}"],
                capture_output=True,
                check=True,
            ).stdout
            extracted, _ = extract(lang, blob)
            sym_ranges = [(s.qualname, s.line_start, s.line_end) for s in extracted]
        except Exception:
            sym_ranges = []
    if not sym_ranges:
        sym_ranges = [
            (str(s["qualname"]), int(s["line_start"]), int(s["line_end"]))
            for s in store.file_symbols(file_path)
        ]
    if not sym_ranges:
        return []

    matched: list[str] = []
    for qualname, s_start, s_end in sym_ranges:
        for h_start, h_end in hunks:
            if h_start <= s_end and h_end >= s_start:
                if qualname not in matched:
                    matched.append(qualname)
                break
    return matched


def _compute_status(
    state: str,
    prs: list[RequirementPR],
    links: list[RequirementLink],
    commits: list[str] | None = None,
) -> str:
    has_merged_pr = any(pr.state == "merged" for pr in prs)
    has_open_pr = any(pr.state == "open" for pr in prs)
    has_code_links = any(bool(lk.file_path) for lk in links)
    has_closing_commit = bool(commits)
    if state == "closed":
        return "implemented" if (has_merged_pr or has_code_links or has_closing_commit) else "unimplemented"
    if has_open_pr or has_merged_pr or has_code_links:
        return "in_progress"
    return "unimplemented"


def link_requirement(
    repo: Path,
    store: Store,
    raw: RawRequirement,
    cfg: AtlasConfig,
) -> RequirementRecord:
    """Resolve a raw requirement into top-level modules, files, symbols, and status."""
    links: list[RequirementLink] = []
    seen_commits: set[str] = set()

    def _add_commit(sha: str, pr_number: str) -> bool:
        if not sha or sha in seen_commits:
            return False
        changed = commit_changed_lines(repo, sha)
        if not changed:
            return False
        seen_commits.add(sha)
        for fpath, hunks in changed.items():
            mod = resolve_module_for_path(fpath, scopes=cfg.scopes)
            sym_names = _symbols_for_hunks(repo, sha, store, fpath, hunks)
            if sym_names:
                for q in sym_names:
                    links.append(RequirementLink(module=mod, file_path=fpath, symbol_qualname=q, pr_number=pr_number))
            else:
                links.append(RequirementLink(module=mod, file_path=fpath, symbol_qualname="", pr_number=pr_number))
        return True

    # 1. Resolve each active/merged PR via its local merge commit, falling back to API PR file list.
    # Closed-unmerged (abandoned) PRs are skipped so they don't inflate status or link unmerged files.
    for pr in raw.prs:
        if pr.state == "closed":
            continue
        resolved_git = _add_commit(pr.merge_commit, pr.pr_number)
        if not resolved_git:
            for fpath in raw.pr_files.get(pr.pr_number, []):
                mod = resolve_module_for_path(fpath, scopes=cfg.scopes)
                links.append(RequirementLink(module=mod, file_path=fpath, symbol_qualname="", pr_number=pr.pr_number))

    # 2. Direct closing commits from timeline
    for sha in raw.commits:
        _add_commit(sha, "")

    # 3. Local git log fallback if no commits/files were linked yet
    if not any(lk.file_path for lk in links):
        for sha in find_commits_for_issue(repo, raw.external_id):
            _add_commit(sha, "")

    # 4. Top-layer scope hints for unimplemented requirements without code links yet
    if not links:
        for sc in _scope_hints_from_issue(raw, cfg.scopes):
            links.append(RequirementLink(module=sc))

    status = _compute_status(raw.state, raw.prs, links, raw.commits)
    return RequirementRecord(
        provider=raw.provider,
        external_id=raw.external_id,
        title=raw.title,
        body=raw.body,
        state=raw.state,
        status=status,
        labels=raw.labels,
        url=raw.url,
        updated_at=raw.updated_at,
        prs=raw.prs,
        links=links,
    )


def sync_requirements(
    repo: Path,
    store: Store,
    *,
    provider_name: str = "github",
    provider: RequirementProvider | None = None,
    repo_slug: str | None = None,
    state: str = "all",
    limit: int = 100,
    overlay: Path | str | None = None,
) -> dict[str, Any]:
    """Fetch requirements from ``provider`` and store linked records in ``store``."""
    repo = repo.resolve()
    cfg = load_config(repo, overlay=overlay)
    effective_slug = repo_slug or (cfg.repo if cfg.repo and "/" in cfg.repo else None)
    prov = provider or get_provider(provider_name)

    raw_items = prov.fetch(repo, repo_slug=effective_slug, state=state, limit=limit)
    records = [link_requirement(repo, store, item, cfg) for item in raw_items]
    count = store.replace_requirements(prov.name, records)
    store.set_meta("requirements_synced_at", datetime.now(timezone.utc).isoformat())
    store.commit()

    stats = store.requirement_stats()
    linked_files = len({lk.file_path for rec in records for lk in rec.links if lk.file_path})
    linked_symbols = len({lk.symbol_qualname for rec in records for lk in rec.links if lk.symbol_qualname})
    return {
        "provider": prov.name,
        "synced": count,
        "implemented": stats["implemented"],
        "in_progress": stats["in_progress"],
        "unimplemented": stats["unimplemented"],
        "linked_files": linked_files,
        "linked_symbols": linked_symbols,
    }
