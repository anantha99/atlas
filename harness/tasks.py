"""Task definitions and YAML loader for the replay harness."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml


@dataclass(frozen=True)
class Task:
    id: str
    repo: str
    base_commit: str
    issue_text: str
    gold_files: list[str]
    test_command: str
    issue_number: int | None = None
    pr_number: int | None = None
    test_commit: str | None = None
    test_files: list[str] | None = None


def load_tasks(path: Path) -> list[Task]:
    """Load a YAML task suite into validated Task objects."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("tasks"), list):
        raise ValueError(f"Invalid task file {path}: expected mapping with 'tasks' list")

    default_repo = raw.get("repo")
    tasks: list[Task] = []
    for i, item in enumerate(raw["tasks"]):
        if not isinstance(item, dict):
            raise ValueError(f"Task #{i} in {path} is not a mapping")
        repo = item.get("repo", default_repo)
        if not repo:
            raise ValueError(f"Task #{i} in {path} missing 'repo'")
        for field in ("id", "base_commit", "issue_text", "gold_files", "test_command"):
            if field not in item or item[field] in (None, ""):
                raise ValueError(f"Task {item.get('id', i)} in {path} missing '{field}'")
        gold = [str(p).replace("\\", "/") for p in item["gold_files"]]
        tfiles = item.get("test_files")
        tasks.append(
            Task(
                id=str(item["id"]),
                repo=str(repo),
                base_commit=str(item["base_commit"]),
                issue_text=str(item["issue_text"]).strip(),
                gold_files=gold,
                test_command=str(item["test_command"]),
                issue_number=item.get("issue_number"),
                pr_number=item.get("pr_number"),
                test_commit=str(item["test_commit"]) if item.get("test_commit") else None,
                test_files=[str(p).replace("\\", "/") for p in tfiles] if tfiles else None,
            )
        )
    return tasks
