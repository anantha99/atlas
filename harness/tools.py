"""Workspace tools and Atlas MCP bridge for the replay harness."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

SKIP_DIRS = {".git", ".atlas", "__pycache__", ".venv", "venv", "node_modules", "target", ".tox"}
MAX_TOOL_OUTPUT = 12_000
_SENSITIVE_ENV_TOKENS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "AUTH")


def _truncate(text: str, limit: int = MAX_TOOL_OUTPUT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... (truncated {len(text) - limit} chars)"


def build_cmd_env(workdir: Path) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not any(tok in k.upper() for tok in _SENSITIVE_ENV_TOKENS)
    }
    src_dir = workdir / "src"
    if src_dir.is_dir():
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing}" if existing else str(src_dir)
    return env


class WorkspaceTools:
    """Minimal coding-agent tools scoped to a single repository checkout."""

    def __init__(self, workdir: Path, gold_files: list[str]):
        self.workdir = workdir.resolve()
        self.gold_files = {p.strip("/") for p in gold_files if p}
        self.tokens_to_first_gold_file: int | None = None
        self.files_read: set[str] = set()
        self.files_edited: set[str] = set()

    def _resolve(self, rel: str) -> tuple[Path, str]:
        target = (self.workdir / rel).resolve()
        try:
            norm = target.relative_to(self.workdir).as_posix()
        except ValueError as exc:
            raise ValueError(f"Path escapes workspace: {rel}") from exc
        return target, norm

    def _record_touch(self, norm_path: str, cumulative_tokens: int) -> None:
        if self.tokens_to_first_gold_file is None and norm_path in self.gold_files:
            self.tokens_to_first_gold_file = cumulative_tokens

    def definitions(self) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": "list_files",
                    "description": "List files under a relative directory path in the repository.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Relative directory (default '.')"},
                            "max_results": {"type": "integer", "description": "Max files to return (default 150)"},
                        },
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "grep",
                    "description": "Search for a regex or literal pattern across files in the repository.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "pattern": {"type": "string", "description": "Regular expression pattern"},
                            "path": {"type": "string", "description": "Relative directory or file (default '.')"},
                            "max_results": {"type": "integer", "description": "Max matching lines (default 50)"},
                        },
                        "required": ["pattern"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "Read lines from a file in the repository with line numbers.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Relative file path"},
                            "start_line": {"type": "integer", "description": "1-based start line (default 1)"},
                            "end_line": {"type": "integer", "description": "1-based inclusive end line (default 200)"},
                        },
                        "required": ["path"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "edit_file",
                    "description": "Replace an exact unique string in a file with new text.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Relative file path"},
                            "old_text": {"type": "string", "description": "Exact existing text to replace"},
                            "new_text": {"type": "string", "description": "Replacement text"},
                        },
                        "required": ["path", "old_text", "new_text"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "run_command",
                    "description": "Run a shell command inside the repository (e.g. pytest or mvn test).",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "command": {"type": "string", "description": "Shell command to execute"},
                        },
                        "required": ["command"],
                    },
                },
            },
        ]

    def call(self, name: str, args: dict[str, Any], cumulative_tokens: int) -> str:
        try:
            if name == "list_files":
                return self._list_files(args.get("path", "."), int(args.get("max_results", 150)))
            if name == "grep":
                return self._grep(args["pattern"], args.get("path", "."), int(args.get("max_results", 50)))
            if name == "read_file":
                return self._read_file(
                    args["path"],
                    int(args.get("start_line", 1)),
                    int(args.get("end_line", 200)),
                    cumulative_tokens,
                )
            if name == "edit_file":
                return self._edit_file(args["path"], args["old_text"], args["new_text"], cumulative_tokens)
            if name == "run_command":
                return self._run_command(args["command"], cumulative_tokens)
            return f"Unknown tool: {name}"
        except Exception as exc:
            return f"Tool error ({name}): {exc}"

    def _list_files(self, rel: str, max_results: int) -> str:
        base, _ = self._resolve(rel)
        if not base.exists():
            return f"Path not found: {rel}"
        out: list[str] = []
        for root, dirs, files in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
            for fn in sorted(files):
                p = Path(root) / fn
                out.append(p.relative_to(self.workdir).as_posix())
                if len(out) >= max_results:
                    out.append(f"... (limit {max_results} reached)")
                    return "\n".join(out)
        return "\n".join(out) if out else "(empty)"

    def _grep(self, pattern: str, rel: str, max_results: int) -> str:
        base, _ = self._resolve(rel)
        if not base.exists():
            return f"Path not found: {rel}"
        try:
            rx = re.compile(pattern)
        except re.error as exc:
            return f"Invalid regex: {exc}"

        hits: list[str] = []
        targets = [base] if base.is_file() else []
        if base.is_dir():
            for root, dirs, files in os.walk(base):
                dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
                for fn in sorted(files):
                    targets.append(Path(root) / fn)

        for fp in targets:
            try:
                text = fp.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            rel_path = fp.relative_to(self.workdir).as_posix()
            for lineno, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    hits.append(f"{rel_path}:{lineno}: {line[:200]}")
                    if len(hits) >= max_results:
                        return _truncate("\n".join(hits) + f"\n... (limit {max_results} reached)")
        return "\n".join(hits) if hits else f"No matches for '{pattern}'."

    def _read_file(self, rel: str, start_line: int, end_line: int, cumulative_tokens: int) -> str:
        fp, norm = self._resolve(rel)
        if not fp.is_file():
            return f"File not found: {rel}"
        self.files_read.add(norm)
        self._record_touch(norm, cumulative_tokens)
        lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
        lo = max(1, start_line)
        hi = min(len(lines), max(lo, end_line))
        body = "\n".join(f"{i:4d}| {lines[i - 1]}" for i in range(lo, hi + 1))
        header = f"# {norm} (lines {lo}-{hi} of {len(lines)})\n"
        return _truncate(header + body)

    def _edit_file(self, rel: str, old_text: str, new_text: str, cumulative_tokens: int) -> str:
        fp, norm = self._resolve(rel)
        if not fp.is_file():
            return f"File not found: {rel}"
        content = fp.read_text(encoding="utf-8")
        count = content.count(old_text)
        if count == 0:
            return f"old_text not found in {norm}."
        if count > 1:
            return f"old_text matched {count} times in {norm}; provide more surrounding context."
        fp.write_text(content.replace(old_text, new_text, 1), encoding="utf-8")
        self.files_edited.add(norm)
        self._record_touch(norm, cumulative_tokens)
        return f"Updated {norm}."

    def _run_command(self, command: str, cumulative_tokens: int) -> str:
        if self.tokens_to_first_gold_file is None:
            for gf in self.gold_files:
                if gf in command:
                    self._record_touch(gf, cumulative_tokens)
                    break
        proc = subprocess.run(
            command,
            shell=True,
            cwd=self.workdir,
            env=build_cmd_env(self.workdir),
            capture_output=True,
            text=True,
            timeout=90,
        )
        if self.tokens_to_first_gold_file is None:
            st = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=self.workdir,
                capture_output=True,
                text=True,
            )
            if st.returncode == 0:
                for line in st.stdout.splitlines():
                    rel = line[3:].strip().split(" -> ")[-1].strip("/")
                    if rel in self.gold_files:
                        self._record_touch(rel, cumulative_tokens)
                        break
        combined = f"exit_code={proc.returncode}\n"
        if proc.stdout:
            combined += proc.stdout
        if proc.stderr:
            combined += "\n--- stderr ---\n" + proc.stderr
        return _truncate(combined)
