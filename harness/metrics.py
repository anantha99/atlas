"""Metrics, JSONL persistence, and Markdown summary rendering."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass
class RunResult:
    task_id: str
    arm: str
    model: str
    use_atlas: bool
    dry_run: bool
    tests_passed: bool
    test_exit_code: int
    gold_files: list[str]
    touched_files: list[str]
    file_overlap_precision: float
    file_overlap_recall: float
    file_overlap_f1: float
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    tokens_to_first_gold_file: int | None
    turns: int
    wall_time_s: float
    error: str | None = None


def compute_file_overlap(gold_files: list[str], touched_files: list[str]) -> tuple[float, float, float]:
    """Return (precision, recall, f1) between gold PR files and agent-edited files."""
    gold = {p.strip("/") for p in gold_files if p}
    touched = {p.strip("/") for p in touched_files if p}
    if not gold and not touched:
        return 1.0, 1.0, 1.0
    if not gold or not touched:
        return 0.0, 0.0, 0.0
    hits = len(gold & touched)
    precision = hits / len(touched)
    recall = hits / len(gold)
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
    return round(precision, 4), round(recall, 4), round(f1, 4)


def write_jsonl(path: Path, results: list[RunResult]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for r in results:
            fh.write(json.dumps(asdict(r), sort_keys=True) + "\n")


def load_jsonl(path: Path) -> list[RunResult]:
    out: list[RunResult] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            out.append(RunResult(**json.loads(line)))
    return out


def _fmt_opt_int(values: list[int | None]) -> str:
    present = [v for v in values if v is not None]
    if not present:
        return "—"
    return f"{round(sum(present) / len(present)):,}"


def render_summary_markdown(results: list[RunResult], title: str = "Atlas Benchmark Summary") -> str:
    """Render an aggregated arm comparison table plus per-task breakdown."""
    if not results:
        return f"# {title}\n\nNo benchmark results recorded.\n"

    arms_order = ["cheap", "cheap+atlas", "frontier", "frontier+atlas"]
    seen_arms = [a for a in arms_order if any(r.arm == a for r in results)]
    for r in results:
        if r.arm not in seen_arms:
            seen_arms.append(r.arm)

    lines = [
        f"# {title}",
        "",
        "| Arm | Model | Pass | File F1 | Avg tokens | Tokens to 1st gold file | Avg wall (s) |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for arm in seen_arms:
        group = [r for r in results if r.arm == arm]
        n = len(group)
        passed = sum(1 for r in group if r.tests_passed)
        mean_f1 = sum(r.file_overlap_f1 for r in group) / n
        mean_tok = round(sum(r.total_tokens for r in group) / n)
        first_gold = _fmt_opt_int([r.tokens_to_first_gold_file for r in group])
        mean_wall = sum(r.wall_time_s for r in group) / n
        model = group[0].model
        lines.append(
            f"| `{arm}` | `{model}` | {passed}/{n} | {mean_f1:.2f} | {mean_tok:,} | {first_gold} | {mean_wall:.1f} |"
        )

    lines.extend([
        "",
        "## Per-task results",
        "",
        "| Task | Arm | Tests | File F1 | Total tokens | 1st gold file tokens | Wall (s) |",
        "|---|---|---|---:|---:|---:|---:|",
    ])
    for r in results:
        status = "PASS" if r.tests_passed else ("ERR" if r.error else "FAIL")
        fg = f"{r.tokens_to_first_gold_file:,}" if r.tokens_to_first_gold_file is not None else "—"
        lines.append(
            f"| `{r.task_id}` | `{r.arm}` | {status} | {r.file_overlap_f1:.2f} | "
            f"{r.total_tokens:,} | {fg} | {r.wall_time_s:.1f} |"
        )

    return "\n".join(lines) + "\n"
