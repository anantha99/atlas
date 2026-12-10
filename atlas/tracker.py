"""Remote git repository tracker for long-lived Atlas servers."""

from __future__ import annotations

import hashlib
import logging
import shutil
import subprocess
import threading
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .server import Atlas

logger = logging.getLogger(__name__)


def _git(*args: str, cwd: Path | None = None) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def default_workdir_for(
    url: str,
    base_dir: Path | None = None,
    *,
    branch: str | None = None,
    slug: str | None = None,
) -> Path:
    key = url
    if slug is not None or (branch is not None and branch != "main"):
        key = f"{url}\0{branch or ''}\0{slug or ''}"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
    root = base_dir or (Path.cwd() / ".atlas-workdirs")
    return (root / digest).resolve()


class RepoTracker:
    """Clones a git repo into a local workdir and tracks a branch for updates."""

    def __init__(self, url: str, branch: str = "main", workdir: Path | None = None):
        self.url = url
        self.branch = branch
        self.workdir = (
            workdir.resolve()
            if workdir is not None
            else default_workdir_for(url, branch=branch)
        )
        self._sync_lock = threading.Lock()

    def ensure_cloned(self) -> Path:
        with self._sync_lock:
            git_dir = self.workdir / ".git"
            if git_dir.exists():
                try:
                    current_url = _git("config", "--get", "remote.origin.url", cwd=self.workdir)
                except subprocess.CalledProcessError:
                    current_url = ""
                if current_url != self.url:
                    shutil.rmtree(self.workdir)
            if not git_dir.exists():
                self.workdir.parent.mkdir(parents=True, exist_ok=True)
                _git(
                    "clone",
                    "--branch",
                    self.branch,
                    "--single-branch",
                    self.url,
                    str(self.workdir),
                )
            else:
                refspec = f"+refs/heads/{self.branch}:refs/remotes/origin/{self.branch}"
                _git("fetch", "origin", refspec, cwd=self.workdir)
                _git("checkout", "-B", self.branch, f"origin/{self.branch}", cwd=self.workdir)
            return self.workdir

    def sync(self, atlas: Atlas) -> dict:
        """Fetch remote branch, advance checkout if new commits exist, and reindex."""
        with self._sync_lock:
            old_sha = _git("rev-parse", "HEAD", cwd=self.workdir)
            refspec = f"+refs/heads/{self.branch}:refs/remotes/origin/{self.branch}"
            _git("fetch", "origin", refspec, cwd=self.workdir)
            new_sha = _git("rev-parse", f"origin/{self.branch}", cwd=self.workdir)
            updated = new_sha != old_sha
            if updated:
                _git("reset", "--hard", f"origin/{self.branch}", cwd=self.workdir)
            res = atlas.refresh()
            return {
                "updated": updated,
                "previous_commit": old_sha,
                "commit": atlas.indexed_sha or new_sha,
                "last_indexed_at": atlas.last_indexed_at,
                "indexed": res["indexed"],
            }

    def start_polling(self, atlas: Atlas, interval: float) -> threading.Event:
        """Start a daemon thread polling every `interval` seconds. Returns stop_event."""
        stop_event = threading.Event()
        if interval <= 0:
            return stop_event

        def _loop() -> None:
            while not stop_event.wait(interval):
                try:
                    self.sync(atlas)
                except Exception:
                    logger.exception("Atlas tracker sync failed for %s (%s)", self.url, self.branch)

        thread = threading.Thread(target=_loop, name="atlas-tracker-poll", daemon=True)
        thread.start()
        return stop_event
