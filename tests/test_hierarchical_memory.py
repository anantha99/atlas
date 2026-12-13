"""Tests for thread-safe indexing, 100% file inventory, and 4-level MR-synced memory."""

from __future__ import annotations

import asyncio
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from atlas.cli import main as cli_main
from atlas.config import load_config
from atlas.context import decision_context
from atlas.indexer import extract, index_repo
from atlas.notes import load_notes
from atlas.server import DB_REL, build_server
from atlas.store import open_store
from atlas.summaries import propagate_staleness, refresh_summaries


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def _init_git_repo(repo: Path) -> None:
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")


def _commit_all(repo: Path, msg: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _tool_text(server, tool: str, kwargs: dict) -> str:
    result = asyncio.run(server.call_tool(tool, kwargs))
    items = getattr(result, "content", result)
    return "\n".join(getattr(item, "text", str(item)) for item in items)


def test_concurrent_extract_is_thread_safe():
    java_samples = [
        f"package demo;\npublic class C{i} {{\n  public int f{i}(int x) {{ return x + {i}; }}\n}}\n".encode()
        for i in range(40)
    ]
    serial_counts = [len(extract("java", src)[0]) for src in java_samples]
    assert all(c == 2 for c in serial_counts)

    def _worker(_: int) -> list[int]:
        return [len(extract("java", src)[0]) for src in java_samples]

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_worker, range(4)))
    for res in results:
        assert res == serial_counts


def test_file_inventory_and_strict_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "README.md").write_text("# Demo\n")
    (repo / "config.yaml").write_text("env: dev\n")
    (repo / "migrations").mkdir()
    (repo / "migrations" / "001_init.sql").write_text("CREATE TABLE t(id INT);\n")
    (repo / "app.py").write_text("def greet():\n    return 'hi'\n")
    (repo / "broken.py").write_text("def fail():\n    return 1\n")
    _commit_all(repo, "initial")

    store = open_store(repo, DB_REL)
    res = index_repo(repo, store, log=lambda *_: None, strict=True)
    inv = res["inventory"]
    assert inv["total"] == 5
    assert inv["indexed"] == 2
    assert inv["unindexed"] == 3
    assert inv["error"] == 0
    stats = store.inventory_stats()
    assert stats["by_category"]["code"] == 2
    assert stats["by_category"]["docs"] == 1
    assert stats["by_category"]["config"] == 1
    assert stats["by_category"]["migration"] == 1

    # Simulate an extraction failure on broken.py and verify it is recorded and caught by strict=True.
    real_extract = extract

    def _boom(lang: str, src: bytes):
        if b"def fail()" in src:
            raise RuntimeError("simulated parser failure")
        return real_extract(lang, src)

    monkeypatch.setattr("atlas.indexer.extract", _boom)
    (repo / "broken.py").write_text("def fail():\n    return 2\n")

    res2 = index_repo(repo, store, log=lambda *_: None, strict=False)
    assert res2["inventory"]["error"] == 1
    errs = store.inventory_errors()
    assert len(errs) == 1
    assert errs[0]["path"] == "broken.py"
    assert "simulated parser failure" in errs[0]["error"]

    with pytest.raises(RuntimeError, match="Indexing failed for 1 file"):
        index_repo(repo, store, log=lambda *_: None, strict=True)


def test_hierarchical_memory_mr_staleness_and_incremental_refresh(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)

    (repo / ".atlas").mkdir()
    (repo / ".atlas" / "config.yaml").write_text(
        "spec_version: 1\nscopes:\n  - auth\n  - billing\ntest_command: pytest -q\n"
    )
    (repo / "auth").mkdir()
    (repo / "auth" / "login.py").write_text(
        'def authenticate(user: str) -> bool:\n'
        '    """Verify user credentials."""\n'
        '    return bool(user)\n\n'
        'def logout(user: str) -> None:\n'
        '    """Clear active session."""\n'
        '    pass\n'
    )
    (repo / "billing").mkdir()
    (repo / "billing" / "charge.py").write_text(
        'def charge_card(amount: int) -> bool:\n'
        '    """Charge card once using idempotency key."""\n'
        '    return amount > 0\n'
    )
    (repo / "tests").mkdir()
    (repo / "tests" / "test_auth.py").write_text(
        "from auth.login import authenticate\n\ndef test_auth():\n    assert authenticate('a')\n"
    )
    sha1 = _commit_all(repo, "initial commit")

    cfg = load_config(repo)
    store = open_store(repo, DB_REL)
    index_repo(repo, store, log=lambda *_: None, config_test_command=cfg.test_command, strict=True)
    first = refresh_summaries(repo, store, cfg)
    assert first["stale_remaining"] == 0
    assert first["by_level"]["symbol"]["refreshed"] == 3
    assert first["by_level"]["file"]["refreshed"] == 2
    assert first["by_level"]["feature"]["refreshed"] == 2
    assert first["by_level"]["repo"]["refreshed"] == 1

    # Verify FTS5 search finds the billing method by concept.
    hits = store.search_summaries("idempotency")
    assert any(h["target"] == "billing/charge.py::charge_card" for h in hits)

    # Simulate a merged MR that edits ONLY authenticate() in auth/login.py.
    (repo / "auth" / "login.py").write_text(
        'def authenticate(user: str) -> bool:\n'
        '    """Verify user credentials with strict length check."""\n'
        '    return len(user) > 2\n\n'
        'def logout(user: str) -> None:\n'
        '    """Clear active session."""\n'
        '    pass\n'
    )
    sha2 = _commit_all(repo, "MR: tighten authenticate length check")

    idx_res = index_repo(repo, store, log=lambda *_: None, config_test_command=cfg.test_command, strict=True)
    assert idx_res["stale_summaries"] == 4  # authenticate, auth/login.py, feature:auth, repo

    # Changed symbol + its ancestors are stale; sibling method and unrelated feature stay current.
    assert store.get_summary("symbol", "auth/login.py::authenticate")["status"] == "stale"
    assert store.get_summary("symbol", "auth/login.py::logout")["status"] == "current"
    assert store.get_summary("file", "auth/login.py")["status"] == "stale"
    assert store.get_summary("feature", "feature:auth")["status"] == "stale"
    assert store.get_summary("repo", "repo")["status"] == "stale"
    assert store.get_summary("file", "billing/charge.py")["status"] == "current"
    assert store.get_summary("feature", "feature:billing")["status"] == "current"

    # atlas_context and atlas_memory must visibly mark stale summaries (never present stale as current).
    ctx = decision_context(repo, store, cfg, load_notes(repo), None, "auth/login.py::authenticate")
    assert "STALE" in ctx
    assert sha1[:12] in ctx

    server = build_server(repo)
    mem_text = _tool_text(server, "atlas_memory", {"target": "auth/login.py::authenticate"})
    assert "STALE" in mem_text
    assert sha1[:12] in mem_text
    overview = _tool_text(server, "atlas_overview", {})
    assert "Inventory:" in overview
    assert "4 stale" in overview

    # Incremental bottom-up refresh updates only the 4 stale nodes.
    second = refresh_summaries(repo, store, cfg, change_note="MR sync")
    assert second["stale_remaining"] == 0
    assert second["refreshed"] == 4
    assert second["unchanged"] == 4
    assert second["by_level"]["symbol"]["refreshed"] == 1
    assert second["by_level"]["symbol"]["unchanged"] == 2
    assert second["by_level"]["feature"]["refreshed"] == 1
    assert second["by_level"]["feature"]["unchanged"] == 1

    # History recorded the evolution of authenticate().
    hist = store.summary_history("symbol", "auth/login.py::authenticate")
    assert len(hist) == 2
    assert hist[0]["commit_sha"] == sha2
    assert hist[1]["commit_sha"] == sha1

    # Re-checking context and atlas_memory now shows current verified memory.
    ctx_now = decision_context(repo, store, cfg, load_notes(repo), None, "auth/login.py::authenticate")
    assert "STALE" not in ctx_now
    assert "strict length check" in ctx_now


def test_cli_memory_refresh_and_status(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "pkg.py").write_text('def run():\n    """Run main workflow."""\n    return 1\n')
    _commit_all(repo, "init")

    cli_main(["index", "--strict", str(repo)])
    out1 = capsys.readouterr().out
    assert "inventory:" in out1

    cli_main(["memory", "refresh", "--strict", str(repo)])
    out2 = capsys.readouterr().out
    assert "Refreshed" in out2

    cli_main(["memory", "status", "--strict", str(repo)])
    out3 = capsys.readouterr().out
    assert "0 stale" in out3


def test_citation_validation_and_deleted_file_cleanup(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "a.py").write_text("def keep():\n    return 1\n")
    (repo / "b.py").write_text("def gone():\n    return 2\n")
    _commit_all(repo, "init")

    cfg = load_config(repo)
    store = open_store(repo, DB_REL)
    index_repo(repo, store, log=lambda *_: None, strict=True)

    def _noisy_summarizer(level: str, target: str, evidence: dict):
        return {
            "title": target,
            "summary": f"Summary for {target}",
            "citations": [target if level in ("symbol", "file") else "a.py", "does/not/exist.py::ghost"],
            "unknowns": "",
        }

    refresh_summaries(repo, store, cfg, summarizer=_noisy_summarizer)
    sym = store.get_summary("symbol", "a.py::keep")
    assert "does/not/exist.py::ghost" not in sym["citations"]
    assert "a.py::keep" in sym["citations"]

    # Delete b.py and re-index: its summaries and parent repo/feature should flip to stale.
    (repo / "b.py").unlink()
    _commit_all(repo, "delete b.py")
    idx_res = index_repo(repo, store, log=lambda *_: None, strict=True)
    assert idx_res["stale_summaries"] >= 3
    assert store.get_summary("file", "b.py")["status"] == "stale"
    assert store.get_summary("symbol", "b.py::gone")["status"] == "stale"
    assert store.get_summary("repo", "repo")["status"] == "stale"

    # Refreshing cleans up deleted summaries and leaves 0 stale.
    ref = refresh_summaries(repo, store, cfg)
    assert ref["stale_remaining"] == 0
    assert ref["removed"] >= 2
    assert store.get_summary("file", "b.py") is None
    assert store.get_summary("symbol", "b.py::gone") is None


def test_llm_summarizer_does_not_route_summary_key_to_openrouter(monkeypatch: pytest.MonkeyPatch):
    import sys
    import types

    from atlas.summaries import make_llm_summarizer

    captured: dict[str, object] = {}

    class _FakeOpenAI:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    fake_openai = types.SimpleNamespace(OpenAI=_FakeOpenAI)
    monkeypatch.setitem(sys.modules, "openai", fake_openai)
    monkeypatch.setenv("ATLAS_SUMMARY_API_KEY", "summary-only-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-key")
    monkeypatch.delenv("ATLAS_SUMMARY_BASE_URL", raising=False)

    make_llm_summarizer()
    assert captured["api_key"] == "summary-only-key"
    assert "base_url" not in captured

    captured.clear()
    monkeypatch.delenv("ATLAS_SUMMARY_API_KEY", raising=False)
    make_llm_summarizer()
    assert captured["api_key"] == "openrouter-key"
    assert captured["base_url"] == "https://openrouter.ai/api/v1"


def test_preceding_doc_comment_edit_invalidates_symbol_summary(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "Greeter.java").write_text(
        "public class Greeter {\n"
        "  // Old doc comment\n"
        "  public int greet() { return 1; }\n"
        "}\n"
    )
    _commit_all(repo, "init")
    cfg = load_config(repo)
    store = open_store(repo, DB_REL)
    index_repo(repo, store, log=lambda *_: None, strict=True)
    refresh_summaries(repo, store, cfg)
    assert "Old doc comment" in store.get_summary("symbol", "Greeter.java::Greeter.greet")["summary"]

    (repo / "Greeter.java").write_text(
        "public class Greeter {\n"
        "  // Updated doc comment\n"
        "  public int greet() { return 1; }\n"
        "}\n"
    )
    _commit_all(repo, "edit doc comment")
    index_repo(repo, store, log=lambda *_: None, strict=True)
    assert store.get_summary("symbol", "Greeter.java::Greeter.greet")["status"] == "stale"

    refresh_summaries(repo, store, cfg)
    assert "Updated doc comment" in store.get_summary("symbol", "Greeter.java::Greeter.greet")["summary"]


def test_no_index_refresh_does_not_pin_old_summary_to_new_code(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "svc.py").write_text('def work():\n    """Old behavior."""\n    return 1\n')
    _commit_all(repo, "init")

    cfg = load_config(repo)
    store = open_store(repo, DB_REL)
    index_repo(repo, store, log=lambda *_: None, strict=True)
    refresh_summaries(repo, store, cfg)
    assert "Old behavior" in store.get_summary("symbol", "svc.py::work")["summary"]

    # Edit file on disk WITHOUT re-indexing, then run refresh_summaries (simulates --no-index).
    (repo / "svc.py").write_text('def work():\n    """New behavior."""\n    return 2\n')
    res_no_idx = refresh_summaries(repo, store, cfg)
    assert res_no_idx["stale_remaining"] >= 3
    assert store.get_summary("symbol", "svc.py::work")["status"] == "stale"
    assert store.get_summary("file", "svc.py")["status"] == "stale"
    assert store.get_summary("repo", "repo")["status"] == "stale"

    # A subsequent full index + refresh must pick up the new behavior and become current.
    index_repo(repo, store, log=lambda *_: None, strict=True)
    res_full = refresh_summaries(repo, store, cfg)
    assert res_full["stale_remaining"] == 0
    assert "New behavior" in store.get_summary("symbol", "svc.py::work")["summary"]


def test_failed_extraction_file_does_not_regain_current_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "flaky.py").write_text('def run():\n    """Initial."""\n    return 1\n')
    _commit_all(repo, "init")

    cfg = load_config(repo)
    store = open_store(repo, DB_REL)
    index_repo(repo, store, log=lambda *_: None, strict=True)
    refresh_summaries(repo, store, cfg)
    assert store.get_summary("symbol", "flaky.py::run")["status"] == "current"

    # Modify flaky.py and simulate extraction failure on re-index (non-strict).
    (repo / "flaky.py").write_text('def run():\n    """Broken."""\n    return 2\n')
    real_extract = extract

    def _boom(lang: str, src: bytes):
        if b"Broken" in src:
            raise RuntimeError("parser crash")
        return real_extract(lang, src)

    monkeypatch.setattr("atlas.indexer.extract", _boom)
    index_repo(repo, store, log=lambda *_: None, strict=False)
    res = refresh_summaries(repo, store, cfg)
    assert res["stale_remaining"] >= 3
    assert store.get_summary("symbol", "flaky.py::run")["status"] == "stale"
    assert store.get_summary("file", "flaky.py")["status"] == "stale"
    assert store.get_summary("repo", "repo")["status"] == "stale"


def test_new_file_in_existing_feature_marks_feature_stale(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "auth").mkdir()
    (repo / "auth" / "login.py").write_text("def login():\n    return True\n")
    (repo / "billing").mkdir()
    (repo / "billing" / "pay.py").write_text("def pay():\n    return True\n")
    _commit_all(repo, "init")

    cfg = load_config(repo)
    store = open_store(repo, DB_REL)
    index_repo(repo, store, log=lambda *_: None, strict=True)
    refresh_summaries(repo, store, cfg)
    assert store.get_summary("feature", "feature:auth")["status"] == "current"
    assert store.get_summary("feature", "feature:billing")["status"] == "current"

    # Merge adds a new file under auth/ — feature:auth and repo must flip to stale, billing stays current.
    (repo / "auth" / "tokens.py").write_text("def issue_token():\n    return 'tok'\n")
    _commit_all(repo, "add auth/tokens.py")
    index_repo(repo, store, log=lambda *_: None, strict=True)
    assert store.get_summary("feature", "feature:auth")["status"] == "stale"
    assert store.get_summary("repo", "repo")["status"] == "stale"
    assert store.get_summary("feature", "feature:billing")["status"] == "current"


def test_broken_citation_invalidates_symbol_and_file_summaries(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "caller.py").write_text("def call_it():\n    return 1\n")
    (repo / "helper.py").write_text("def help_it():\n    return 2\n")
    _commit_all(repo, "init")

    cfg = load_config(repo)
    store = open_store(repo, DB_REL)
    index_repo(repo, store, log=lambda *_: None, strict=True)

    def _cross_citing(level: str, target: str, evidence: dict):
        cites = [target] if level in ("symbol", "file") else ["caller.py"]
        if target in ("caller.py::call_it", "caller.py"):
            cites.append("helper.py::help_it")
        return {"title": target, "summary": f"Summary {target}", "citations": cites, "unknowns": ""}

    refresh_summaries(repo, store, cfg, summarizer=_cross_citing)
    assert "helper.py::help_it" in store.get_summary("symbol", "caller.py::call_it")["citations"]

    # Delete helper.py without touching caller.py: caller's symbol & file summaries must flip to stale.
    (repo / "helper.py").unlink()
    _commit_all(repo, "remove helper.py")
    index_repo(repo, store, log=lambda *_: None, strict=True)
    assert store.get_summary("symbol", "caller.py::call_it")["status"] == "stale"
    assert store.get_summary("file", "caller.py")["status"] == "stale"

    # Refresh drops the broken citation and restores current status.
    refresh_summaries(repo, store, cfg)
    assert store.get_summary("symbol", "caller.py::call_it")["status"] == "current"
    assert "helper.py::help_it" not in store.get_summary("symbol", "caller.py::call_it")["citations"]


def test_docs_only_merge_invalidates_and_refreshes_repo_inventory(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "app.py").write_text("def run():\n    return 1\n")
    _commit_all(repo, "init")

    cfg = load_config(repo)
    store = open_store(repo, DB_REL)
    index_repo(repo, store, log=lambda *_: None, strict=True)
    refresh_summaries(repo, store, cfg)
    assert "1 tracked file(s)" in store.get_summary("repo", "repo")["summary"]

    # Docs-only merge adds README.md without touching any code or features.
    (repo / "README.md").write_text("# Docs\n")
    _commit_all(repo, "add docs")
    index_repo(repo, store, log=lambda *_: None, strict=True)
    assert store.get_summary("repo", "repo")["status"] == "stale"
    assert store.get_summary("file", "app.py")["status"] == "current"

    ref = refresh_summaries(repo, store, cfg)
    assert ref["by_level"]["repo"]["refreshed"] == 1
    assert ref["by_level"]["file"]["refreshed"] == 0
    assert "2 tracked file(s)" in store.get_summary("repo", "repo")["summary"]








