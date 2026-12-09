"""Four-arm replay benchmark runner (cheap/frontier x plain/Atlas MCP)."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from atlas.indexer import index_repo
from atlas.server import DB_REL
from atlas.store import open_store

from .metrics import RunResult, compute_file_overlap, render_summary_markdown, write_jsonl
from .models import (
    DEFAULT_CHEAP_MODEL,
    DEFAULT_FRONTIER_MODEL,
    ModelClient,
    OpenAICompatClient,
    StubModelClient,
)
from .tasks import Task, load_tasks
from .tools import WorkspaceTools, build_cmd_env

ALL_ARMS = ("cheap", "cheap+atlas", "frontier", "frontier+atlas")
SKILL_PATH = Path(__file__).resolve().parent.parent / "skills" / "fix-issue" / "SKILL.md"
_FALLBACK_ATLAS_SKILL = (
    "# Fix an issue with Atlas\n"
    "1. Call atlas_overview first to learn the modules.\n"
    "2. Call atlas_search with 2-4 words from the issue and read any team notes.\n"
    "3. Call atlas_symbol on the top 1-3 candidates, then read only those files/lines.\n"
    "4. Before editing a symbol, call atlas_dependents to check callers.\n"
    "5. Apply the minimal fix and run tests."
)


def resolve_arms(raw: str) -> list[str]:
    if raw.strip().lower() == "all":
        return list(ALL_ARMS)
    arms = [a.strip() for a in raw.split(",") if a.strip()]
    invalid = [a for a in arms if a not in ALL_ARMS]
    if invalid:
        raise ValueError(f"Unknown arm(s): {invalid}. Choose from {ALL_ARMS} or 'all'.")
    return arms


def resolve_model_for_arm(arm: str, dry_run: bool) -> str:
    if dry_run:
        return f"stub-{arm.split('+')[0]}"
    if arm.startswith("cheap"):
        return os.environ.get("ATLAS_BENCH_CHEAP_MODEL", DEFAULT_CHEAP_MODEL)
    return os.environ.get("ATLAS_BENCH_FRONTIER_MODEL", DEFAULT_FRONTIER_MODEL)


def _git(*args: str, cwd: Path | None = None) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def prepare_checkout(
    repo: str,
    base_commit: str,
    cache_dir: Path,
    workdir: Path,
    extra_commits: tuple[str, ...] = (),
) -> str:
    """Clone (cached), check out `base_commit` into `workdir`, and return resolved HEAD SHA."""
    local_candidate = Path(repo)
    if local_candidate.exists():
        src = str(local_candidate.resolve())
        _git("clone", "--quiet", src, str(workdir))
    else:
        cache_dir.mkdir(parents=True, exist_ok=True)
        slug = hashlib.sha256(repo.encode("utf-8")).hexdigest()[:12]
        mirror = cache_dir / f"{slug}.git"
        if not mirror.exists():
            _git("clone", "--mirror", "--quiet", repo, str(mirror))
        else:
            needed = [c for c in (base_commit, *extra_commits) if c]
            missing = any(
                subprocess.run(
                    ["git", "cat-file", "-e", f"{sha}^{{commit}}"],
                    cwd=mirror,
                    capture_output=True,
                ).returncode
                != 0
                for sha in needed
            )
            if missing:
                _git("fetch", "--all", "--quiet", cwd=mirror)
        _git("clone", "--quiet", str(mirror), str(workdir))

    _git("checkout", "--quiet", base_commit, cwd=workdir)
    return _git("rev-parse", "HEAD", cwd=workdir)


def git_modified_files(workdir: Path, base_commit: str) -> list[str]:
    changed = _git("diff", "--name-only", base_commit, cwd=workdir)
    untracked = _git("ls-files", "--others", "--exclude-standard", cwd=workdir)
    files = {
        line.strip()
        for line in (changed.splitlines() + untracked.splitlines())
        if line.strip() and not line.strip().startswith(".atlas/")
    }
    return sorted(files)


def run_verification_tests(
    workdir: Path,
    test_command: str,
    test_commit: str | None = None,
    test_files: list[str] | None = None,
) -> tuple[bool, int]:
    if test_commit and test_files:
        _git("checkout", test_commit, "--", *test_files, cwd=workdir)
    proc = subprocess.run(
        test_command,
        shell=True,
        cwd=workdir,
        env=build_cmd_env(workdir),
        capture_output=True,
        text=True,
        timeout=180,
    )
    return proc.returncode == 0, proc.returncode


def _system_prompt(use_atlas: bool) -> str:
    base = (
        "You are a software engineer fixing an issue in a git repository. "
        "Use the provided tools to locate the bug, edit the minimal necessary source files, "
        "and verify your fix with tests. Stop once the fix is applied and verified."
    )
    if use_atlas:
        skill_text = SKILL_PATH.read_text(encoding="utf-8") if SKILL_PATH.is_file() else _FALLBACK_ATLAS_SKILL
        return base + "\n\n" + skill_text
    return base


def _mcp_tool_to_openai(tool: Any) -> dict[str, Any]:
    schema = (
        getattr(tool, "input_schema", None)
        or getattr(tool, "inputSchema", None)
        or {"type": "object", "properties": {}}
    )
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description or "",
            "parameters": schema,
        },
    }


def _mcp_result_text(result: Any) -> str:
    parts: list[str] = []
    for item in getattr(result, "content", []) or []:
        text = getattr(item, "text", None)
        parts.append(text if text is not None else str(item))
    return "\n".join(parts)


async def _run_agent_loop(
    task: Task,
    workdir: Path,
    client: ModelClient,
    use_atlas: bool,
    max_turns: int,
) -> tuple[WorkspaceTools, int, int, int]:
    ws = WorkspaceTools(workdir, task.gold_files)
    ws_defs = ws.definitions()
    ws_names = {d["function"]["name"] for d in ws_defs}

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _system_prompt(use_atlas)},
        {
            "role": "user",
            "content": (
                f"Resolve the following issue:\n\n{task.issue_text}\n\n"
                f"Test command to verify your fix: `{task.test_command}`"
            ),
        },
    ]

    prompt_tokens = 0
    completion_tokens = 0
    turns = 0

    async def loop_with_mcp(session: ClientSession | None) -> None:
        nonlocal prompt_tokens, completion_tokens, turns
        tools = list(ws_defs)
        mcp_names: set[str] = set()
        if session is not None:
            listed = await session.list_tools()
            for t in listed.tools:
                tools.append(_mcp_tool_to_openai(t))
                mcp_names.add(t.name)

        for _ in range(max_turns):
            turns += 1
            resp = client.chat(messages, tools)
            prompt_tokens += resp.prompt_tokens
            completion_tokens += resp.completion_tokens
            total_so_far = prompt_tokens + completion_tokens

            assistant_msg: dict[str, Any] = {"role": "assistant", "content": resp.content or ""}
            if resp.tool_calls:
                assistant_msg["tool_calls"] = [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)},
                    }
                    for tc in resp.tool_calls
                ]
            messages.append(assistant_msg)

            if not resp.tool_calls:
                break

            for tc in resp.tool_calls:
                if tc.name in ws_names:
                    out = ws.call(tc.name, tc.arguments, total_so_far)
                elif session is not None and tc.name in mcp_names:
                    mcp_res = await session.call_tool(tc.name, tc.arguments)
                    out = _mcp_result_text(mcp_res)
                else:
                    out = f"Unknown tool: {tc.name}"
                messages.append({"role": "tool", "tool_call_id": tc.id, "content": out})

    if use_atlas:
        store = open_store(workdir, DB_REL)
        index_repo(workdir, store, log=lambda *_: None)
        store.db.close()

        server_params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "atlas.cli", "serve", str(workdir)],
        )
        async with stdio_client(server_params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                await loop_with_mcp(session)
    else:
        await loop_with_mcp(None)

    return ws, prompt_tokens, completion_tokens, turns


def run_single(
    task: Task,
    arm: str,
    *,
    dry_run: bool = False,
    max_turns: int = 20,
    cache_dir: Path = Path(".atlas-bench-cache"),
    skip_tests: bool = False,
    client_override: ModelClient | None = None,
) -> RunResult:
    use_atlas = arm.endswith("+atlas")
    model_name = resolve_model_for_arm(arm, dry_run)
    client: ModelClient = (
        client_override
        if client_override is not None
        else (StubModelClient(model_name) if dry_run else OpenAICompatClient(model_name))
    )

    started = time.monotonic()
    tmp_root = Path(tempfile.mkdtemp(prefix=f"atlas-bench-{task.id}-"))
    workdir = tmp_root / "repo"
    error: str | None = None
    tests_passed = False
    test_exit_code = -1
    touched: list[str] = []
    prompt_tok = comp_tok = turns = 0
    tokens_to_first_gold: int | None = None

    try:
        extra = (task.test_commit,) if task.test_commit else ()
        base_sha = prepare_checkout(task.repo, task.base_commit, cache_dir, workdir, extra_commits=extra)
        ws, prompt_tok, comp_tok, turns = asyncio.run(
            _run_agent_loop(task, workdir, client, use_atlas=use_atlas, max_turns=max_turns)
        )
        tokens_to_first_gold = ws.tokens_to_first_gold_file
        touched = git_modified_files(workdir, base_sha)
        if skip_tests:
            tests_passed, test_exit_code = False, 0
        else:
            tests_passed, test_exit_code = run_verification_tests(
                workdir,
                task.test_command,
                test_commit=task.test_commit,
                test_files=task.test_files,
            )
    except Exception as exc:
        error = str(exc)
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)

    wall = round(time.monotonic() - started, 2)
    prec, rec, f1 = compute_file_overlap(task.gold_files, touched)
    return RunResult(
        task_id=task.id,
        arm=arm,
        model=client.model,
        use_atlas=use_atlas,
        dry_run=dry_run,
        tests_passed=tests_passed,
        test_exit_code=test_exit_code,
        gold_files=list(task.gold_files),
        touched_files=touched,
        file_overlap_precision=prec,
        file_overlap_recall=rec,
        file_overlap_f1=f1,
        prompt_tokens=prompt_tok,
        completion_tokens=comp_tok,
        total_tokens=prompt_tok + comp_tok,
        tokens_to_first_gold_file=tokens_to_first_gold,
        turns=turns,
        wall_time_s=wall,
        error=error,
    )


def run_benchmark(
    tasks_path: Path,
    arms: list[str],
    *,
    limit: int | None = None,
    dry_run: bool = False,
    max_turns: int = 20,
    out_path: Path | None = None,
    summary_path: Path | None = None,
    cache_dir: Path = Path(".atlas-bench-cache"),
    skip_tests: bool = False,
) -> list[RunResult]:
    tasks = load_tasks(tasks_path)
    if limit is not None:
        tasks = tasks[:limit]

    results: list[RunResult] = []
    for task in tasks:
        for arm in arms:
            print(f"[bench] {task.id} | {arm} ...", flush=True)
            res = run_single(
                task,
                arm,
                dry_run=dry_run,
                max_turns=max_turns,
                cache_dir=cache_dir,
                skip_tests=skip_tests,
            )
            results.append(res)
            status = "PASS" if res.tests_passed else ("ERR" if res.error else "FAIL")
            print(
                f"  -> {status} | f1={res.file_overlap_f1:.2f} | "
                f"tokens={res.total_tokens:,} | 1st_gold={res.tokens_to_first_gold_file} | "
                f"{res.wall_time_s:.1f}s"
                + (f" | err={res.error}" if res.error else ""),
                flush=True,
            )

    stem = tasks_path.stem
    suffix = ".dry-run" if dry_run else ""
    jsonl_out = out_path or Path("bench/results") / f"{stem}{suffix}.jsonl"
    md_out = summary_path or Path("bench/results") / f"{stem}{suffix}.md"
    write_jsonl(jsonl_out, results)
    md_out.parent.mkdir(parents=True, exist_ok=True)
    md_out.write_text(
        render_summary_markdown(results, title=f"Atlas Benchmark — {stem}"),
        encoding="utf-8",
    )
    print(f"\nWrote {jsonl_out} and {md_out}")
    return results


def build_arg_parser(prog: str = "atlas bench") -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog=prog, description="Replay solved issues across 4 arms.")
    p.add_argument("--tasks", required=True, type=Path, help="YAML task file (e.g. bench/tasks/flask.yaml)")
    p.add_argument(
        "--arms",
        default="all",
        help="Comma-separated arms (cheap,cheap+atlas,frontier,frontier+atlas) or 'all'",
    )
    p.add_argument("--limit", type=int, default=None, help="Run only the first N tasks")
    p.add_argument("--dry-run", action="store_true", help="Use deterministic stub model (no API keys)")
    p.add_argument("--max-turns", type=int, default=20, help="Max agent turns per run (default 20)")
    p.add_argument("--out", type=Path, default=None, help="Output JSONL path")
    p.add_argument("--summary", type=Path, default=None, help="Output Markdown summary path")
    p.add_argument("--cache-dir", type=Path, default=Path(".atlas-bench-cache"), help="Git mirror cache dir")
    p.add_argument("--skip-tests", action="store_true", help="Skip running task test_command after edits")
    return p


def bench_main(argv: list[str] | None = None) -> None:
    ns = build_arg_parser().parse_args(argv)
    arms = resolve_arms(ns.arms)
    run_benchmark(
        tasks_path=ns.tasks,
        arms=arms,
        limit=ns.limit,
        dry_run=ns.dry_run,
        max_turns=ns.max_turns,
        out_path=ns.out,
        summary_path=ns.summary,
        cache_dir=ns.cache_dir,
        skip_tests=ns.skip_tests,
    )
