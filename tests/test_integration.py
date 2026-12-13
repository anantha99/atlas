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
        "atlas_module", "atlas_requirement", "atlas_note", "atlas_flag",
        "atlas_propose", "atlas_context", "atlas_memory",
    }


def test_flags_write_list_and_overview_count(tmp_path: Path):
    import json

    from atlas.flags import load_flags, write_flag

    (tmp_path / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    repo = str(tmp_path)

    atlas("index", repo)
    assert "Open flags: 0" in atlas("query", repo, "atlas_overview")
    assert "No flags." in atlas("flags", "list", repo)
    assert "No open flags." in atlas("flags", "list", repo, "--open")

    out = atlas(
        "query", repo, "atlas_flag",
        "kind=missing", "target=app.py", "detail=no note on retry behavior",
    )
    assert "Flagged [missing] app.py" in out
    assert ".atlas/flags/flags.jsonl" in out

    # JSONL record is valid and contains expected fields
    jsonl_path = tmp_path / ".atlas" / "flags" / "flags.jsonl"
    lines = jsonl_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["kind"] == "missing"
    assert rec["target"] == "app.py"
    assert rec["detail"] == "no note on retry behavior"
    assert rec["status"] == "open"
    assert rec["created_at"]
    assert rec["id"]

    # Overview reflects 1 open flag and CLI lists it
    assert "Open flags: 1" in atlas("query", repo, "atlas_overview")
    listed = atlas("flags", "list", repo)
    assert "[open]" in listed
    assert "missing" in listed
    assert "app.py" in listed
    assert "no note on retry behavior" in listed

    # Appending a resolved update hides it from --open and drops overview count to 0
    with jsonl_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"id": rec["id"], "status": "resolved"}) + "\n")

    assert "Open flags: 0" in atlas("query", repo, "atlas_overview")
    assert "No open flags." in atlas("flags", "list", repo, "--open")
    assert "[resolved]" in atlas("flags", "list", repo)

    # Invalid kind is rejected
    try:
        write_flag(tmp_path, "invalid", "app.py", "bad kind")
        assert False, "expected ValueError"
    except ValueError as exc:
        assert "missing, wrong, stale" in str(exc)

    # External symlinks under .atlas/flags/ are ignored
    outside = tmp_path / "outside.jsonl"
    outside.write_text(
        json.dumps({
            "id": "leak1",
            "kind": "wrong",
            "target": "secret",
            "detail": "should not load",
            "created_at": "2026-01-01T00:00:00+00:00",
            "status": "open",
        }) + "\n",
        encoding="utf-8",
    )
    (tmp_path / ".atlas" / "flags" / "leak.jsonl").symlink_to(outside)
    assert all(f.id != "leak1" for f in load_flags(tmp_path))

    # Unicode line separators (U+2028) and missing trailing newline do not hide records
    _, uflag = write_flag(tmp_path, "stale", "doc.md", "line1\u2028line2")
    raw = jsonl_path.read_bytes().rstrip(b"\n")
    jsonl_path.write_bytes(raw)  # strip trailing newline before next append
    _, after_flag = write_flag(tmp_path, "wrong", "doc.md", "esc \x1b[31mred\x1b[0m")

    loaded_ids = {f.id for f in load_flags(tmp_path)}
    assert uflag.id in loaded_ids
    assert after_flag.id in loaded_ids

    # Terminal escape sequences are sanitized in CLI output
    listed_after = atlas("flags", "list", repo)
    assert "\x1b[" not in listed_after
    assert "\\x1b[31mred" in listed_after

    # Symlinked flags.jsonl is rejected for writes
    jsonl_path.unlink()
    jsonl_path.symlink_to(outside)
    try:
        write_flag(tmp_path, "missing", "app.py", "should fail")
        assert False, "expected ValueError for symlinked flags.jsonl"
    except ValueError as exc:
        assert "symlink" in str(exc)
