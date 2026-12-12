"""Tests for Milestone 1 derived primitives: SCIP wiring, Proof (tests), Evolution, Module Map."""

from __future__ import annotations

import asyncio
import sqlite3
import subprocess
from pathlib import Path

from atlas.evolution import extract_evolution
from atlas.indexer import index_repo
from atlas.proof import detect_test_runner, is_test_file
from atlas.scip import (
    ROLE_DEFINITION,
    ROLE_IMPORT,
    ROLE_READ_ACCESS,
    ScipDocument,
    ScipIndex,
    ScipOccurrence,
    ScipRelationship,
    ScipSymbolInfo,
    encode_scip_index,
    ingest_scip,
    parse_scip_bytes,
    parse_scip_symbol_name,
)
from atlas.server import Atlas, build_server
from atlas.store import Store


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _init_git_repo(repo: Path) -> None:
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")


def test_scip_protobuf_roundtrip_and_symbol_name():
    idx = ScipIndex(
        tool_name="scip-python",
        tool_version="0.6.0",
        documents=[
            ScipDocument(
                relative_path="pkg/alpha.py",
                language="python",
                occurrences=[
                    ScipOccurrence(line=2, symbol="scip-python python pkg 1.0 alpha/Alpha#process().", roles=ROLE_DEFINITION),
                    ScipOccurrence(line=5, symbol="scip-python python pkg 1.0 helper/run().", roles=ROLE_READ_ACCESS),
                ],
                symbols=[
                    ScipSymbolInfo(
                        symbol="scip-python python pkg 1.0 alpha/Alpha#process().",
                        display_name="Alpha.process",
                        relationships=[
                            ScipRelationship(
                                symbol="scip-python python pkg 1.0 base/Base#process().",
                                is_implementation=True,
                            )
                        ],
                    )
                ],
            )
        ],
    )
    raw = encode_scip_index(idx)
    decoded = parse_scip_bytes(raw)
    assert decoded.tool_name == "scip-python"
    assert decoded.tool_version == "0.6.0"
    assert len(decoded.documents) == 1
    doc = decoded.documents[0]
    assert doc.relative_path == "pkg/alpha.py"
    assert len(doc.occurrences) == 2
    assert doc.occurrences[0].line == 2
    assert doc.occurrences[0].roles == ROLE_DEFINITION
    assert doc.symbols[0].relationships[0].is_implementation is True
    assert parse_scip_symbol_name("scip-python python pkg 1.0 alpha/Alpha#process().") == "Alpha.process"
    assert parse_scip_symbol_name("local 42") == ""


def test_scip_disambiguates_same_named_methods(tmp_path: Path):
    """Tree-sitter conflates Alpha.process and Beta.process; SCIP resolves exact callers."""
    (tmp_path / "alpha.py").write_text(
        "class Alpha:\n    def process(self):\n        return 1\n",
        encoding="utf-8",
    )
    (tmp_path / "beta.py").write_text(
        "class Beta:\n    def process(self):\n        return 2\n",
        encoding="utf-8",
    )
    (tmp_path / "caller_a.py").write_text(
        "from alpha import Alpha\ndef run_a():\n    return Alpha().process()\n",
        encoding="utf-8",
    )
    (tmp_path / "caller_b.py").write_text(
        "from beta import Beta\ndef run_b():\n    return Beta().process()\n",
        encoding="utf-8",
    )

    sym_a = "scip-python python demo 1.0 alpha/Alpha#process()."
    sym_b = "scip-python python demo 1.0 beta/Beta#process()."
    scip_idx = ScipIndex(
        tool_name="scip-python",
        tool_version="0.6.0",
        documents=[
            ScipDocument("alpha.py", "python", [ScipOccurrence(2, sym_a, ROLE_DEFINITION)]),
            ScipDocument("beta.py", "python", [ScipOccurrence(2, sym_b, ROLE_DEFINITION)]),
            ScipDocument("caller_a.py", "python", [ScipOccurrence(3, sym_a, ROLE_READ_ACCESS)]),
            ScipDocument("caller_b.py", "python", [ScipOccurrence(3, sym_b, ROLE_READ_ACCESS)]),
        ],
    )
    scip_file = tmp_path / ".atlas" / "index.scip"
    scip_file.parent.mkdir(parents=True, exist_ok=True)
    scip_file.write_bytes(encode_scip_index(scip_idx))

    store = Store(tmp_path / ".atlas" / "index.db")
    res = index_repo(tmp_path, store, log=lambda *_: None)
    assert res["scip_edges"] == 2

    atlas = Atlas(tmp_path)
    ok_a, deps_a = atlas.query_dependents("Alpha.process")
    assert ok_a
    assert "(SCIP-exact)" in deps_a
    assert "caller_a.py" in deps_a
    assert "caller_b.py" not in deps_a

    ok_b, deps_b = atlas.query_dependents("Beta.process")
    assert ok_b
    assert "caller_b.py" in deps_b
    assert "caller_a.py" not in deps_b

    ok_sym, sym_txt = atlas.query_symbol("Alpha.process")
    assert ok_sym
    assert "[SCIP-exact]" in sym_txt
    assert atlas.manifest()["wiring"] == "scip"


def test_store_migrates_legacy_edges_table(tmp_path: Path):
    """Opening an existing v1 index.db without source/dst_file/dst_symbol migrates cleanly."""
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE files (path TEXT PRIMARY KEY, lang TEXT, hash TEXT NOT NULL, loc INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE edges (src_file TEXT NOT NULL, src_symbol TEXT, dst TEXT NOT NULL, kind TEXT NOT NULL, line INTEGER);
        INSERT INTO files VALUES ('a.py', 'python', 'abc', 10);
        INSERT INTO edges VALUES ('a.py', 'foo', 'bar', 'call', 3);
        """
    )
    conn.commit()
    conn.close()

    store = Store(db_path)
    cols = {r["name"] for r in store.db.execute("PRAGMA table_info(edges)")}
    assert {"source", "dst_file", "dst_symbol"} <= cols
    assert store.edge_sources() == {"treesitter": 1}
    rows = store.dependents("bar")
    assert len(rows) == 1
    assert rows[0]["source"] == "treesitter"


def test_proof_runner_detection_and_test_links(tmp_path: Path):
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
    assert detect_test_runner(tmp_path) == ("pytest", "pytest -q")
    assert detect_test_runner(tmp_path, "pytest -x tests/unit") == ("configured", "pytest -x tests/unit")

    assert is_test_file("tests/test_billing.py")
    assert is_test_file("src/test/java/com/acme/OrderTest.java")
    assert is_test_file("pkg/server_test.go")
    assert not is_test_file("src/billing.py")

    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "billing.py").write_text(
        "def compute_invoice_total(items):\n    return sum(items)\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_billing.py").write_text(
        "from src.billing import compute_invoice_total\n"
        "def test_total():\n    assert compute_invoice_total([1, 2]) == 3\n",
        encoding="utf-8",
    )

    store = Store(tmp_path / ".atlas" / "index.db")
    res = index_repo(tmp_path, store, log=lambda *_: None)
    assert res["test_links"] >= 1
    assert res["test_command"] == "pytest -q"

    atlas = Atlas(tmp_path)
    ok, sym_text = atlas.query_symbol("compute_invoice_total")
    assert ok
    assert "Tests: tests/test_billing.py" in sym_text
    assert "pytest -q" in sym_text


def test_evolution_churn_cochange_and_module_map(tmp_path: Path):
    _init_git_repo(tmp_path)
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()

    # 3 commits where src/app.py and src/testing.py always change together
    for i in range(1, 4):
        (tmp_path / "src" / "app.py").write_text(
            f"def run_server():\n    return {i}\n", encoding="utf-8"
        )
        (tmp_path / "src" / "testing.py").write_text(
            f"def make_client():\n    return {i}\n", encoding="utf-8"
        )
        _git(tmp_path, "add", ".")
        _git(tmp_path, "commit", "-q", "-m", f"change {i}")

    # 1 commit touching only src/unrelated.py
    (tmp_path / "src" / "unrelated.py").write_text("def noop():\n    pass\n", encoding="utf-8")
    (tmp_path / "tests" / "test_app.py").write_text(
        "from src.app import run_server\ndef test_run():\n    assert run_server() > 0\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "add unrelated and test")

    store = Store(tmp_path / ".atlas" / "index.db")
    res = index_repo(tmp_path, store, log=lambda *_: None)
    assert res["churn_files"] >= 3
    assert res["cochange_pairs"] >= 1

    atlas = Atlas(tmp_path)
    ok, sym_text = atlas.query_symbol("run_server")
    assert ok
    assert "Co-change: src/testing.py (3)" in sym_text
    assert "src/unrelated.py" not in sym_text

    mcp = build_server(tmp_path)
    ov_res = asyncio.run(mcp.call_tool("atlas_overview", {}))
    ov_txt = "\n".join(getattr(x, "text", str(x)) for x in getattr(ov_res, "content", ov_res))
    assert "Wiring: tree-sitter" in ov_txt
    assert "Hot files (recent churn):" in ov_txt
    assert "src/app.py (3 commits" in ov_txt

    mod_res = asyncio.run(mcp.call_tool("atlas_module", {"path": "src"}))
    mod_txt = "\n".join(getattr(x, "text", str(x)) for x in getattr(mod_res, "content", mod_res))
    assert "Tests: tests/test_app.py" in mod_txt
    assert "Hot files:" in mod_txt


def test_evolution_skips_bulk_commits(tmp_path: Path):
    _init_git_repo(tmp_path)
    for i in range(6):
        (tmp_path / f"f{i}.py").write_text(f"def fn_{i}():\n    return {i}\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "bulk 1")
    for i in range(6):
        (tmp_path / f"f{i}.py").write_text(f"def fn_{i}():\n    return {i + 1}\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "bulk 2")

    store = Store(tmp_path / ".atlas" / "index.db")
    index_repo(tmp_path, store, log=lambda *_: None)
    # Re-run extract_evolution with max_files_per_commit=3 -> bulk 6-file commits must yield 0 co-change pairs
    churn_n, pairs_n = extract_evolution(tmp_path, store, max_files_per_commit=3, min_cochange=2)
    assert churn_n == 6
    assert pairs_n == 0
