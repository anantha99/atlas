from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from harness.metrics import compute_file_overlap, load_jsonl, render_summary_markdown
from harness.runner import _mcp_tool_to_openai
from harness.tasks import load_tasks
from harness.tools import WorkspaceTools

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_task_suites_load_and_have_ten_plus_tasks():
    flask_tasks = load_tasks(REPO_ROOT / "bench" / "tasks" / "flask.yaml")
    gson_tasks = load_tasks(REPO_ROOT / "bench" / "tasks" / "gson.yaml")

    assert len(flask_tasks) >= 10
    assert len(gson_tasks) >= 10
    assert all(t.gold_files and t.base_commit and t.test_command for t in flask_tasks)
    assert all(t.gold_files and t.base_commit and t.test_command for t in gson_tasks)


def test_compute_file_overlap():
    assert compute_file_overlap(["a.py", "b.py"], ["a.py", "b.py"]) == (1.0, 1.0, 1.0)
    assert compute_file_overlap(["a.py", "b.py"], ["a.py", "c.py"]) == (0.5, 0.5, 0.5)
    assert compute_file_overlap(["a.py"], []) == (0.0, 0.0, 0.0)
    assert compute_file_overlap([], []) == (1.0, 1.0, 1.0)


def test_workspace_tools_blocks_path_escape(tmp_path: Path):
    ws = WorkspaceTools(tmp_path, ["app.py"])
    out = ws.call("read_file", {"path": "../secret.txt"}, cumulative_tokens=100)
    assert "escapes workspace" in out


def test_mcp_tool_to_openai_preserves_input_schema(tmp_path: Path):
    import asyncio
    from atlas.server import build_server

    server = build_server(tmp_path)
    tools = asyncio.run(server.list_tools())
    by_name = {t.name: _mcp_tool_to_openai(t) for t in tools}
    search_params = by_name["atlas_search"]["function"]["parameters"]
    assert "query" in search_params.get("properties", {})


def _make_fixture_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "fixture_repo"
    repo.mkdir()
    (repo / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (repo / "test_calc.py").write_text(
        "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    git = lambda *args: subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    )
    git("init")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    git("add", ".")
    git("commit", "-m", "initial")
    sha = git("rev-parse", "HEAD").stdout.strip()
    return repo, sha


def test_dry_run_all_four_arms_cli(tmp_path: Path):
    repo, sha = _make_fixture_repo(tmp_path)
    tasks_yaml = tmp_path / "tasks.yaml"
    tasks_yaml.write_text(
        f"repo: {repo}\n"
        "tasks:\n"
        "  - id: fixture-1\n"
        f"    base_commit: {sha}\n"
        f'    test_command: "{sys.executable} -m pytest -q test_calc.py"\n'
        "    gold_files:\n"
        "      - calc.py\n"
        "    issue_text: |\n"
        "      Verify add works.\n",
        encoding="utf-8",
    )
    out_jsonl = tmp_path / "results.jsonl"
    out_md = tmp_path / "summary.md"

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "atlas.cli",
            "bench",
            "--tasks",
            str(tasks_yaml),
            "--arms",
            "all",
            "--dry-run",
            "--out",
            str(out_jsonl),
            "--summary",
            str(out_md),
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout

    rows = load_jsonl(out_jsonl)
    assert len(rows) == 4
    assert {r.arm for r in rows} == {"cheap", "cheap+atlas", "frontier", "frontier+atlas"}
    assert all(r.dry_run for r in rows)
    assert all(r.error is None for r in rows)
    assert all(r.tests_passed for r in rows)
    assert all(r.total_tokens > 0 for r in rows)

    plain_rows = [r for r in rows if not r.use_atlas]
    assert all(r.tokens_to_first_gold_file is not None for r in plain_rows)

    summary = out_md.read_text(encoding="utf-8")
    for arm in ("cheap", "cheap+atlas", "frontier", "frontier+atlas"):
        assert f"`{arm}`" in summary
    assert render_summary_markdown(rows).startswith("# Atlas Benchmark Summary")
