"""Primitive 4 (Evolution): git co-change pairs and file churn hot spots."""

from __future__ import annotations

import subprocess
from collections import Counter
from itertools import combinations
from pathlib import Path

from .store import CoChange, FileChurn, Store


def extract_evolution(
    repo: Path,
    store: Store,
    *,
    max_commits: int = 500,
    max_files_per_commit: int = 30,
    min_cochange: int = 2,
    max_pairs_per_file: int = 15,
) -> tuple[int, int]:
    """Derive file churn and co-change pairs from recent git history.

    Skips merge commits and bulk commits touching more than ``max_files_per_commit``
    indexed files so formatting/rename sweeps do not pollute co-change signals.
    Returns ``(churn_count, cochange_pair_count)``.
    """
    indexed = set(store.file_hashes().keys())
    if not indexed:
        return store.replace_evolution([], [])

    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "core.quotepath=false",
                "log",
                f"-n{max_commits}",
                "--no-merges",
                "--name-only",
                "--format=COMMIT:%H:%cs",
            ],
            capture_output=True,
            text=True,
            errors="replace",
            check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return store.replace_evolution([], [])

    churn_counts: Counter[str] = Counter()
    last_info: dict[str, tuple[str, str]] = {}
    pair_counts: Counter[tuple[str, str]] = Counter()

    cur_sha = ""
    cur_date = ""
    cur_files: list[str] = []

    def flush_commit() -> None:
        if not cur_files:
            return
        unique = sorted(set(cur_files))
        for f in unique:
            churn_counts[f] += 1
            if f not in last_info:
                last_info[f] = (cur_sha[:12], cur_date)
        if 2 <= len(unique) <= max_files_per_commit:
            for a, b in combinations(unique, 2):
                pair_counts[(a, b)] += 1

    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("COMMIT:"):
            flush_commit()
            cur_files = []
            parts = line.split(":", 2)
            cur_sha = parts[1] if len(parts) > 1 else ""
            cur_date = parts[2] if len(parts) > 2 else ""
        elif line in indexed:
            cur_files.append(line)
    flush_commit()

    churn_records = [
        FileChurn(
            path=path,
            commits=cnt,
            last_commit=last_info.get(path, ("", ""))[0],
            last_date=last_info.get(path, ("", ""))[1],
        )
        for path, cnt in churn_counts.items()
    ]

    # Keep pairs meeting min_cochange, bounded per file to avoid bloat
    kept_pairs: list[CoChange] = []
    per_file: Counter[str] = Counter()
    for (a, b), shared in pair_counts.most_common():
        if shared < min_cochange:
            break
        if per_file[a] >= max_pairs_per_file and per_file[b] >= max_pairs_per_file:
            continue
        denom = min(churn_counts[a], churn_counts[b]) or 1
        conf = round(shared / denom, 3)
        kept_pairs.append(CoChange(a, b, shared, conf))
        per_file[a] += 1
        per_file[b] += 1

    return store.replace_evolution(churn_records, kept_pairs)
