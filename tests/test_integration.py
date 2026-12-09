import asyncio
import subprocess
import sys
from pathlib import Path

from atlas.server import build_server


def atlas(*args: str) -> str:
    result = subprocess.run(
        [sys.executable, "-m", "atlas.cli", *args],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_index_and_query(tmp_path: Path):
    (tmp_path / "example.py").write_text(
        "def greet():\n    return 'hello'\n\ndef welcome():\n    return greet()\n",
        encoding="utf-8",
    )
    repo = str(tmp_path)

    assert "1 indexed, 0 unchanged" in atlas("index", repo)
    assert "0 indexed, 1 unchanged" in atlas("index", repo)
    assert "function greet  example.py:1" in atlas(
        "query", repo, "atlas_search", "query=greet",
    )
    assert "call from welcome  example.py:5" in atlas(
        "query", repo, "atlas_dependents", "name=greet",
    )


def test_notes_survive_reindex(tmp_path: Path):
    repo = str(tmp_path)
    assert "Saved .atlas/notes/greeting-convention.md" in atlas(
        "query", repo, "atlas_note", "title=Greeting convention",
        "body=Use the shared greeting.", "about=greet,example.py",
    )
    (tmp_path / ".atlas" / "index.db").unlink()
    atlas("index", repo)

    assert "Use the shared greeting." in atlas(
        "query", repo, "atlas_search", "query=greet",
    )


def test_mcp_tool_list(tmp_path: Path):
    server = build_server(tmp_path)
    tools = asyncio.run(server.list_tools())
    assert {tool.name for tool in tools} == {
        "atlas_overview", "atlas_search", "atlas_symbol", "atlas_dependents",
        "atlas_module", "atlas_note",
    }
