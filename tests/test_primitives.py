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


def test_scip_docstrings_typed_ranges_fields_same_file_and_staleness(tmp_path: Path):
    """Regression tests for SCIP docstrings, typed_range, field attribution, same-file methods, and staleness."""
    import os
    from atlas.scip import _encode_field_bytes, _encode_field_str, _encode_field_varint

    # 1. Two classes in ONE file sharing method name `process` + a class field `count`
    (tmp_path / "models.py").write_text(
        "class Alpha:\n"
        "    count = 0\n"
        "    def process(self):\n"
        "        return 1\n"
        "class Beta:\n"
        "    def process(self):\n"
        "        return 2\n",
        encoding="utf-8",
    )
    (tmp_path / "use_alpha.py").write_text(
        "from models import Alpha\n"
        "def run_a():\n"
        "    _ = Alpha.count\n"
        "    return Alpha().process()\n",
        encoding="utf-8",
    )
    (tmp_path / "use_beta.py").write_text(
        "from models import Beta\n"
        "def run_b():\n"
        "    return Beta().process()\n",
        encoding="utf-8",
    )

    sym_alpha_cls = "scip-python python m 1.0 models/Alpha#"
    sym_alpha_cnt = "scip-python python m 1.0 models/Alpha#count."
    sym_alpha_proc = "scip-python python m 1.0 models/Alpha#process()."
    sym_beta_proc = "scip-python python m 1.0 models/Beta#process()."

    def _occ_typed(line_1based: int, sym: str, roles: int, multi: bool = False) -> bytes:
        # Field 8 = SingleLineRange(line=1), Field 9 = MultiLineRange(start_line=1)
        rbuf = _encode_field_varint(1, line_1based - 1) if line_1based > 1 else b""
        out = _encode_field_bytes(9 if multi else 8, rbuf) + _encode_field_str(2, sym)
        if roles:
            out += _encode_field_varint(3, roles)
        return out

    # SymbolInformation with field 3 = documentation string (must NOT crash) and field 4 = relationship
    rel_buf = _encode_field_str(1, sym_alpha_cls) + _encode_field_varint(3, 1)
    si_buf = (
        _encode_field_str(1, sym_beta_proc)
        + _encode_field_str(3, "Process beta items.\nMore docs.")
        + _encode_field_bytes(4, rel_buf)
        + _encode_field_str(6, "Beta.process")
    )

    doc_models = (
        _encode_field_str(1, "models.py")
        + _encode_field_bytes(2, _occ_typed(1, sym_alpha_cls, ROLE_DEFINITION))
        + _encode_field_bytes(2, _occ_typed(2, sym_alpha_cnt, ROLE_DEFINITION))
        + _encode_field_bytes(2, _occ_typed(3, sym_alpha_proc, ROLE_DEFINITION, multi=True))
        + _encode_field_bytes(2, _occ_typed(6, sym_beta_proc, ROLE_DEFINITION))
        + _encode_field_bytes(3, si_buf)
    )
    doc_use_a = (
        _encode_field_str(1, "use_alpha.py")
        + _encode_field_bytes(2, _occ_typed(3, sym_alpha_cnt, ROLE_READ_ACCESS))
        + _encode_field_bytes(2, _occ_typed(4, sym_alpha_proc, ROLE_READ_ACCESS))
    )
    doc_use_b = (
        _encode_field_str(1, "use_beta.py")
        + _encode_field_bytes(2, _occ_typed(3, sym_beta_proc, ROLE_READ_ACCESS, multi=True))
    )
    raw_scip = (
        _encode_field_bytes(2, doc_models)
        + _encode_field_bytes(2, doc_use_a)
        + _encode_field_bytes(2, doc_use_b)
    )

    scip_file = tmp_path / ".atlas" / "index.scip"
    scip_file.parent.mkdir(parents=True, exist_ok=True)
    scip_file.write_bytes(raw_scip)

    store = Store(tmp_path / ".atlas" / "index.db")
    res = index_repo(tmp_path, store, log=lambda *_: None)
    assert res["scip_edges"] >= 3

    atlas = Atlas(tmp_path)
    # Same-file qualified lookup must NOT bleed Beta.process into Alpha.process
    ok_a, deps_a = atlas.query_dependents("Alpha.process")
    assert ok_a and "(SCIP-exact)" in deps_a
    assert "use_alpha.py" in deps_a
    assert "use_beta.py" not in deps_a

    # Field reference `Alpha.count` must NOT be attributed to class `Alpha` as SCIP-exact
    _, deps_cls = atlas.query_dependents("Alpha")
    assert "(SCIP-exact)" not in deps_cls or "use_alpha.py:3" not in deps_cls

    # Newer mtime alone (e.g. git checkout + cached SCIP artifact) must NOT invalidate SCIP
    future = scip_file.stat().st_mtime + 10.0
    os.utime(tmp_path / "models.py", (future, future))
    res_touch = index_repo(tmp_path, store, log=lambda *_: None)
    assert res_touch["scip_edges"] >= 3

    # Editing models.py content after index.scip must invalidate stale SCIP edges for models.py
    (tmp_path / "models.py").write_text(
        (tmp_path / "models.py").read_text(encoding="utf-8") + "\n# edited\n",
        encoding="utf-8",
    )
    res2 = index_repo(tmp_path, store, log=lambda *_: None)
    assert res2["scip_edges"] == 0

    # Removing index.scip clears stored SCIP edges cleanly
    scip_file.unlink()
    res3 = index_repo(tmp_path, store, log=lambda *_: None)
    assert res3["scip_edges"] == 0
    assert store.edge_sources().get("scip", 0) == 0


def test_scip_custom_path_preserved_and_java_constructor(tmp_path: Path):
    """Custom --scip path survives Atlas.refresh() and Java <init> resolves to Class.Class."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "Widget.java").write_text(
        "public class Widget {\n"
        "    public Widget() {}\n"
        "}\n",
        encoding="utf-8",
    )
    (repo / "Main.java").write_text(
        "public class Main {\n"
        "    Widget make() {\n"
        "        return new Widget();\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )

    sym_ctor = "scip-java maven pkg 1.0 Widget#`<init>`()."
    scip_bytes = encode_scip_index(
        ScipIndex(
            tool_name="scip-java",
            tool_version="0.9",
            documents=[
                ScipDocument(
                    relative_path="Widget.java",
                    language="java",
                    occurrences=[ScipOccurrence(line=2, symbol=sym_ctor, roles=ROLE_DEFINITION)],
                ),
                ScipDocument(
                    relative_path="Main.java",
                    language="java",
                    occurrences=[ScipOccurrence(line=3, symbol=sym_ctor, roles=ROLE_READ_ACCESS)],
                ),
            ],
        )
    )
    custom_scip = tmp_path / "outside" / "build.scip"
    custom_scip.parent.mkdir(parents=True, exist_ok=True)
    custom_scip.write_bytes(scip_bytes)

    store = Store(repo / ".atlas" / "index.db")
    res = index_repo(repo, store, log=lambda *_: None, scip_path=custom_scip)
    assert res["scip_edges"] == 1

    # Server startup / refresh() with no scip_path must preserve custom_scip edges
    atlas = Atlas(repo)
    atlas.refresh()
    ok, deps = atlas.query_dependents("Widget.Widget")
    assert ok and "(SCIP-exact)" in deps
    assert "Main.java" in deps

    # Unstaged deletion of a caller file must drop its SCIP edges even if git still tracks it
    (repo / "Main.java").unlink()
    atlas.refresh()
    _, deps_after_del = atlas.query_dependents("Widget.Widget")
    assert "(SCIP-exact)" not in deps_after_del or "Main.java" not in deps_after_del
