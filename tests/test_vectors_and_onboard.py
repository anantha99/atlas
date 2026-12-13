"""Tests for Phase 2: optional local vector recall, brownfield onboarding, and MR auto-refresh."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import types
from pathlib import Path

import pytest

from atlas.cli import main as cli_main
from atlas.config import load_config
from atlas.guardrails import load_guardrails
from atlas.indexer import index_repo
from atlas.onboard import discover_config_guardrails, onboard_repo
from atlas.server import Atlas, DB_REL, build_server
from atlas.store import open_store
from atlas.summaries import refresh_summaries
from atlas.vectors import hybrid_search_summaries, index_memory_vectors, make_api_embedder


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


def test_local_vector_recall_and_rrf_fusion(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "billing.py").write_text(
        'def acquire_idempotency_lock(key: str) -> bool:\n'
        '    """Prevent duplicate card charges on payment retries."""\n'
        '    return bool(key)\n'
    )
    (repo / "auth.py").write_text(
        'def verify_password(pwd: str) -> bool:\n'
        '    """Check hashed user password."""\n'
        '    return len(pwd) >= 8\n'
    )
    _commit_all(repo, "init")

    cfg = load_config(repo)
    store = open_store(repo, DB_REL)
    index_repo(repo, store, log=lambda *_: None, strict=True)
    res = refresh_summaries(repo, store, cfg)
    assert res["vectors"]["embedded"] > 0

    # Morphological/conceptual query ("idempotent charging") doesn't match FTS5 exact prefix,
    # so vector recall surfaces acquire_idempotency_lock.
    assert store.search_summaries("idempotent charging") == []
    hits = hybrid_search_summaries(store, "idempotent charging", limit=5)
    assert hits
    assert hits[0]["target"] == "billing.py::acquire_idempotency_lock"
    assert "vector" in hits[0]["match_sources"]

    # Second vector indexing pass is incremental (0 re-embedded).
    v2 = index_memory_vectors(store)
    assert v2["embedded"] == 0
    assert v2["unchanged"] > 0

    # Stale summaries still report stale status through hybrid search and atlas_memory.
    (repo / "billing.py").write_text(
        'def acquire_idempotency_lock(key: str) -> bool:\n'
        '    """Prevent duplicate card charges on payment retries with TTL."""\n'
        '    return len(key) > 3\n'
    )
    _commit_all(repo, "edit billing")
    index_repo(repo, store, log=lambda *_: None, strict=True)
    server = build_server(repo)
    out = _tool_text(server, "atlas_memory", {"query": "idempotent charging"})
    assert "STALE" in out
    assert "billing.py::acquire_idempotency_lock" in out


def test_api_embedder_provider_routing(monkeypatch: pytest.MonkeyPatch):
    captured: dict[str, object] = {}

    class _FakeOpenAI:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setitem(sys.modules, "openai", types.SimpleNamespace(OpenAI=_FakeOpenAI))
    monkeypatch.setenv("ATLAS_EMBED_API_KEY", "embed-only-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")
    monkeypatch.delenv("ATLAS_EMBED_BASE_URL", raising=False)

    make_api_embedder()
    assert captured["api_key"] == "embed-only-key"
    assert "base_url" not in captured

    captured.clear()
    monkeypatch.delenv("ATLAS_EMBED_API_KEY", raising=False)
    monkeypatch.delenv("ATLAS_SUMMARY_API_KEY", raising=False)
    make_api_embedder()
    assert captured["api_key"] == "or-key"
    assert captured["base_url"] == "https://openrouter.ai/api/v1"


def test_brownfield_onboard_and_proposed_only_guardrails(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "pyproject.toml").write_text(
        "[tool.ruff.lint.isort]\nforce-single-line = true\n\n[tool.mypy]\nstrict = true\n"
    )
    (repo / ".pre-commit-config.yaml").write_text("repos:\n  - repo: https://github.com/astral-sh/ruff-pre-commit\n")
    (repo / "CONTRIBUTING.md").write_text("Please format your code with Black before opening a PR.\n")
    (repo / "core.py").write_text('def handle():\n    """Main handler."""\n    return 1\n')
    _commit_all(repo, "init")

    discovered = dict(discover_config_guardrails(repo))
    assert "proposed-ruff-linter.yaml" in discovered
    assert "proposed-single-line-imports.yaml" in discovered
    assert "proposed-mypy-strict.yaml" in discovered
    assert "proposed-formatter-conflict.yaml" in discovered
    assert all(r.status == "proposed" for r in discovered.values())

    cli_main(["memory", "onboard", "--strict", "--write-proposals", str(repo)])
    out = capsys.readouterr().out
    assert "Onboarded" in out
    assert "proposed guardrail(s) discovered" in out

    # Verify every written guardrail is strictly proposed, never silently active.
    loaded = load_guardrails(repo)
    assert len(loaded) == 4
    assert all(rule.status == "proposed" for rule in loaded.values())


def test_mr_auto_refresh_memory_on_atlas_refresh(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "app.py").write_text('def greet():\n    """Say hi."""\n    return "hi"\n')
    _commit_all(repo, "init")

    atlas = Atlas(repo, auto_refresh_memory=True)
    res1 = atlas.refresh()
    assert res1["stale_summaries"] == 0
    assert res1.get("memory_refreshed", 0) >= 3
    assert "Say hi" in atlas.store.get_summary("symbol", "app.py::greet")["summary"]

    # Simulate merged MR changing greet(): refresh() must auto-sync summaries back to 0 stale.
    (repo / "app.py").write_text('def greet():\n    """Say hello world."""\n    return "hello"\n')
    _commit_all(repo, "MR: update greet")
    res2 = atlas.refresh()
    assert res2["stale_summaries"] == 0
    assert res2.get("memory_refreshed", 0) >= 3
    assert "Say hello world" in atlas.store.get_summary("symbol", "app.py::greet")["summary"]


def test_onboard_refuses_symlinked_guardrails_dir(tmp_path: Path):
    outside = tmp_path / "outside"
    outside.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "pyproject.toml").write_text("[tool.ruff]\nline-length = 100\n")
    (repo / "app.py").write_text("def x():\n    return 1\n")
    (repo / ".atlas").mkdir()
    (repo / ".atlas" / "guardrails").symlink_to(outside)
    _commit_all(repo, "init")

    store = open_store(tmp_path / "state", DB_REL)
    with pytest.raises(ValueError, match="symlink"):
        onboard_repo(repo, store, write_proposals=True)
    assert list(outside.iterdir()) == []


def test_hybrid_search_auto_selects_stored_api_embedding_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from atlas.vectors import Embedder

    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "billing.py").write_text(
        'def acquire_lock():\n    """Guard payment idempotency."""\n    return True\n'
    )
    _commit_all(repo, "init")

    cfg = load_config(repo)
    store = open_store(repo, DB_REL)
    index_repo(repo, store, log=lambda *_: None, strict=True)
    api_emb = Embedder(
        model="custom-embed-v1",
        dims=4,
        embed_batch=lambda texts: [[1.0, 0.0, 0.0, 0.0] for _ in texts],
    )
    refresh_summaries(repo, store, cfg, embedder=api_emb)

    called_models: list[str] = []

    def _fake_make_api(*, model=None, base_url=None, api_key=None):
        called_models.append(model)
        return api_emb

    monkeypatch.setattr("atlas.vectors.make_api_embedder", _fake_make_api)
    hits = hybrid_search_summaries(store, "unrelated conceptual phrase", limit=5)
    assert called_models == ["custom-embed-v1"]
    assert hits and "vector" in hits[0]["match_sources"]


def test_mr_auto_refresh_preserves_existing_test_summaries(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "app.py").write_text('def greet():\n    """Hi."""\n    return 1\n')
    (repo / "tests").mkdir()
    (repo / "tests" / "test_app.py").write_text('def test_greet():\n    """Verify greet."""\n    assert True\n')
    _commit_all(repo, "init")

    atlas = Atlas(repo, auto_refresh_memory=True)
    index_repo(repo, atlas.store, log=lambda *_: None, strict=True)
    refresh_summaries(repo, atlas.store, atlas.config, include_tests=True)
    assert atlas.store.get_summary("file", "tests/test_app.py") is not None

    # After a code merge, auto-refresh must keep existing test summaries intact.
    (repo / "app.py").write_text('def greet():\n    """Hello."""\n    return 2\n')
    _commit_all(repo, "edit app")
    atlas.refresh()
    assert atlas.store.get_summary("file", "tests/test_app.py") is not None
    assert atlas.store.get_summary("symbol", "tests/test_app.py::test_greet") is not None


def test_stale_vectors_after_no_vectors_refresh_are_ignored(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "svc.py").write_text(
        'def handle():\n    """Handle cryptocurrency settlement."""\n    return 1\n'
    )
    _commit_all(repo, "init")

    cfg = load_config(repo)
    store = open_store(repo, DB_REL)
    index_repo(repo, store, log=lambda *_: None, strict=True)
    refresh_summaries(repo, store, cfg, index_vectors=True)
    assert any(h["target"] == "svc.py::handle" for h in hybrid_search_summaries(store, "cryptocurrency"))

    # Update summary with index_vectors=False (--no-vectors): old embedding must NOT match anymore.
    (repo / "svc.py").write_text(
        'def handle():\n    """Render plain HTML templates."""\n    return 2\n'
    )
    _commit_all(repo, "change svc")
    index_repo(repo, store, log=lambda *_: None, strict=True)
    refresh_summaries(repo, store, cfg, index_vectors=False)
    hits = hybrid_search_summaries(store, "cryptocurrency")
    assert all(h["target"] != "svc.py::handle" for h in hits)


def test_rank_hot_files_counts_unique_dependents_without_scip(tmp_path: Path):
    from atlas.onboard import rank_hot_files

    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "hub.py").write_text("def core_helper():\n    return 1\n")
    (repo / "a.py").write_text(
        "from hub import core_helper\ndef f1():\n    return core_helper() + core_helper()\n"
    )
    (repo / "b.py").write_text(
        "from hub import core_helper\ndef f2():\n    return core_helper()\n"
    )
    (repo / "leaf.py").write_text("def unused():\n    return 0\n")
    _commit_all(repo, "init")

    store = open_store(repo, DB_REL)
    index_repo(repo, store, log=lambda *_: None, strict=True)
    ranked = {r["path"]: r for r in rank_hot_files(store, limit=10)}
    # hub.py has 2 unique dependent files (a.py and b.py), even though a.py calls core_helper twice.
    assert ranked["hub.py"]["dependents"] == 2
    assert ranked["leaf.py"]["dependents"] == 0


def test_hybrid_search_falls_back_to_fts_on_embed_error(tmp_path: Path):
    from atlas.vectors import Embedder

    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "svc.py").write_text(
        'def settle():\n    """Settle ledger invoices cleanly."""\n    return 1\n'
    )
    _commit_all(repo, "init")

    cfg = load_config(repo)
    store = open_store(repo, DB_REL)
    index_repo(repo, store, log=lambda *_: None, strict=True)
    refresh_summaries(repo, store, cfg, index_vectors=True)

    def _boom(_texts: list[str]) -> list[list[float]]:
        raise RuntimeError("provider 429 rate limit")

    broken = Embedder(model="local-ngram-256", dims=256, embed_batch=_boom)
    hits = hybrid_search_summaries(store, "invoices", embedder=broken)
    assert any(h["target"] == "svc.py::settle" and h["match_sources"] == ["fts"] for h in hits)


def test_rank_hot_files_ignores_self_calls_with_same_name(tmp_path: Path):
    from atlas.onboard import rank_hot_files

    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "alpha.py").write_text("def helper():\n    return 1\n\ndef run():\n    return helper()\n")
    (repo / "beta.py").write_text("def helper():\n    return 2\n")
    _commit_all(repo, "init")

    store = open_store(repo, DB_REL)
    index_repo(repo, store, log=lambda *_: None, strict=True)
    ranked = {r["path"]: r for r in rank_hot_files(store, limit=10)}
    # alpha.py calling its own helper() must NOT credit beta.py as having a dependent.
    assert ranked["beta.py"]["dependents"] == 0
    assert ranked["alpha.py"]["dependents"] == 0


def test_rank_hot_files_resolves_explicit_module_import_with_shared_symbol_name(tmp_path: Path):
    from atlas.onboard import rank_hot_files

    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "billing.py").write_text("def process():\n    return 'bill'\n")
    (repo / "other.py").write_text("def process():\n    return 'other'\n")
    (repo / "api.py").write_text("from billing import process\n\ndef handle():\n    return process()\n")
    _commit_all(repo, "init")

    store = open_store(repo, DB_REL)
    index_repo(repo, store, log=lambda *_: None, strict=True)
    ranked = {r["path"]: r for r in rank_hot_files(store, limit=10)}
    assert ranked["billing.py"]["dependents"] == 1
    assert ranked["other.py"]["dependents"] == 0


def test_rank_hot_files_handles_local_calls_relative_nested_and_package_init(tmp_path: Path):
    from atlas.onboard import rank_hot_files

    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    # 1. Local call helper() must NOT credit unrelated helper.py
    (repo / "helper.py").write_text("def unrelated():\n    return 0\n")
    (repo / "caller.py").write_text("def helper():\n    return 1\n\ndef run():\n    return helper()\n")
    # 2. Relative import from .billing in pkg/ must credit pkg/billing.py, not root billing.py
    (repo / "billing.py").write_text("def charge():\n    return 'root'\n")
    (repo / "tools").mkdir()
    (repo / "tools" / "billing.py").write_text("def charge():\n    return 'tools'\n")
    (repo / "pkg").mkdir()
    (repo / "pkg" / "__init__.py").write_text("")
    (repo / "pkg" / "billing.py").write_text("def charge():\n    return 'pkg'\n")
    (repo / "pkg" / "svc.py").write_text("from .billing import charge\n\ndef go():\n    return charge()\n")
    # 3. Absolute import from billing must credit root billing.py even when tools/billing.py exists
    (repo / "root_user.py").write_text("from billing import charge\n\ndef go():\n    return charge()\n")
    # 4. Package __init__.py export must be credited over same-named submodule
    (repo / "pay").mkdir()
    (repo / "pay" / "__init__.py").write_text("def process():\n    return 'init'\n")
    (repo / "pay" / "process.py").write_text("def internal():\n    return 'sub'\n")
    (repo / "consumer.py").write_text("from pay import process\n\ndef go():\n    return process()\n")
    _commit_all(repo, "init")

    store = open_store(repo, DB_REL)
    index_repo(repo, store, log=lambda *_: None, strict=True)
    ranked = {r["path"]: r for r in rank_hot_files(store, limit=20)}
    assert ranked["helper.py"]["dependents"] == 0
    assert ranked["pkg/billing.py"]["dependents"] == 1
    assert ranked["billing.py"]["dependents"] == 1
    assert ranked["tools/billing.py"]["dependents"] == 0
    assert ranked["pay/__init__.py"]["dependents"] == 1
    assert ranked["pay/process.py"]["dependents"] == 0


def test_index_memory_vectors_indexes_real_notes(tmp_path: Path):
    from atlas.notes import load_notes

    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "app.py").write_text("def run():\n    return 1\n")
    notes_dir = repo / ".atlas" / "notes"
    notes_dir.mkdir(parents=True)
    (notes_dir / "sessions.md").write_text(
        "---\ntitle: Session Cookie Architecture\nabout:\n  - app.py\n---\n"
        "Sessions are signed client-side cookies.\n"
    )
    _commit_all(repo, "init")

    cfg = load_config(repo)
    store = open_store(repo, DB_REL)
    res = onboard_repo(repo, store, cfg, strict=True, write_proposals=False)
    assert len(load_notes(repo)) == 1
    stats = store.vector_stats()
    assert stats["by_kind"].get("note", 0) == 1
    assert res["memory"]["vectors"]["embedded"] >= 1





