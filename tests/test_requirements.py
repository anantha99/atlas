"""Network-free tests for Phase 6 (Requirements ingestion and code linking)."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any

import pytest

from atlas.cli import main as cli_main
from atlas.indexer import index_repo
from atlas.requirements import (
    GitHubProvider,
    RawRequirement,
    RequirementProvider,
    parse_github_slug,
    register_provider,
    resolve_module_for_path,
    sync_requirements,
)
from atlas.server import DB_REL, build_server
from atlas.store import RequirementPR, open_store


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _init_fixture_repo(tmp_path: Path) -> tuple[Path, str]:
    """Create a real git repo with two commits and return (repo_path, feature_commit_sha)."""
    repo = tmp_path / "demo-repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")
    _git(repo, "remote", "add", "origin", "https://github.com/acme/demo.git")

    # Initial files
    (repo / "src" / "auth").mkdir(parents=True)
    (repo / "src" / "billing").mkdir(parents=True)
    (repo / ".atlas").mkdir(parents=True)
    (repo / ".atlas" / "config.yaml").write_text(
        "spec_version: 1\nrepo: acme/demo\nscopes:\n  - src/auth\n  - src/billing\n",
        encoding="utf-8",
    )
    (repo / "src" / "auth" / "tokens.py").write_text(
        "def verify_token(token: str) -> bool:\n"
        "    return bool(token)\n\n"
        "def untouched_helper() -> str:\n"
        "    return 'ok'\n",
        encoding="utf-8",
    )
    (repo / "src" / "billing" / "invoice.py").write_text(
        "def create_invoice(amount: int) -> dict:\n"
        "    return {'amount': amount}\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Initial commit")

    # Feature commit implementing issue #10 (changes verify_token, leaves untouched_helper alone)
    (repo / "src" / "auth" / "tokens.py").write_text(
        "def verify_token(token: str, *, allow_expired: bool = False) -> bool:\n"
        "    if not token:\n"
        "        return False\n"
        "    return allow_expired or token.startswith('valid_')\n\n"
        "def untouched_helper() -> str:\n"
        "    return 'ok'\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Support expiry check in verify_token (Closes #10)")
    feature_sha = _git(repo, "rev-parse", "HEAD")
    return repo, feature_sha


def _recorded_fetcher(routes: dict[str, tuple[int, Any]]):
    def _fetch(url: str, headers: dict[str, str]) -> tuple[int, Any]:
        for suffix, response in routes.items():
            if url.endswith(suffix):
                return response
        return 404, {"message": f"Not Found: {url}"}

    return _fetch


def _call_tool(server, name: str, kwargs: dict[str, Any]) -> str:
    res = asyncio.run(server.call_tool(name, kwargs))
    parts = [getattr(item, "text", str(item)) for item in getattr(res, "content", res)]
    return "\n".join(parts)


def test_parse_github_slug() -> None:
    assert parse_github_slug("https://github.com/pallets/flask.git") == "pallets/flask"
    assert parse_github_slug("git@github.com:pallets/flask.git") == "pallets/flask"
    assert parse_github_slug("https://user:tok@github.com/acme/demo") == "acme/demo"
    assert parse_github_slug("https://gitlab.com/acme/demo.git") is None


def test_resolve_module_for_path() -> None:
    assert resolve_module_for_path("src/auth/tokens.py", scopes=["src/auth", "src/billing"]) == "src/auth"
    assert resolve_module_for_path("src/flask/sansio/blueprints.py", scopes=["blueprints"]) == "blueprints"
    assert resolve_module_for_path("pkg/sub/mod.py", scopes=[]) == "pkg/sub"
    assert resolve_module_for_path(".github/workflows/ci.yml", scopes=[]) == ".github/workflows"


def test_repo_without_requirements_is_graceful(tmp_path: Path) -> None:
    repo, _ = _init_fixture_repo(tmp_path)
    server = build_server(repo)

    overview = _call_tool(server, "atlas_overview", {})
    assert "Requirements:" not in overview
    assert "Requirements by module:" not in overview

    sym = _call_tool(server, "atlas_symbol", {"name": "verify_token"})
    assert "Linked requirements:" not in sym

    req = _call_tool(server, "atlas_requirement", {"query": "token"})
    assert "No requirements synced" in req


def test_github_sync_links_modules_prs_files_symbols_and_statuses(tmp_path: Path) -> None:
    repo, feature_sha = _init_fixture_repo(tmp_path)
    store = open_store(repo, DB_REL)
    index_repo(repo, store, log=lambda *_: None)

    routes = {
        "/repos/acme/demo/issues?state=all&per_page=100&page=1&sort=updated&direction=desc": (
            200,
            [
                {
                    "number": 10,
                    "title": "Validate token expiry on login",
                    "body": "Tokens should reject expired credentials unless overridden.",
                    "state": "closed",
                    "labels": [{"name": "security"}],
                    "html_url": "https://github.com/acme/demo/issues/10",
                    "updated_at": "2026-12-10T10:00:00Z",
                },
                {
                    "number": 11,
                    "title": "Add PDF export to billing invoices",
                    "body": "Export invoices as PDF.",
                    "state": "open",
                    "labels": [{"name": "billing"}],
                    "html_url": "https://github.com/acme/demo/issues/11",
                    "updated_at": "2026-12-10T11:00:00Z",
                },
                {
                    "number": 12,
                    "title": "Support OAuth refresh tokens",
                    "body": "Allow refreshing expired tokens.",
                    "state": "open",
                    "labels": [{"name": "auth"}],
                    "html_url": "https://github.com/acme/demo/issues/12",
                    "updated_at": "2026-12-10T12:00:00Z",
                },
                # PR item returned by GitHub's /issues endpoint must be skipped
                {
                    "number": 20,
                    "title": "PR for token expiry",
                    "state": "closed",
                    "pull_request": {"url": "https://api.github.com/repos/acme/demo/pulls/20"},
                },
            ],
        ),
        "/repos/acme/demo/issues/10/timeline?per_page=100": (
            200,
            [
                {
                    "event": "cross-referenced",
                    "source": {
                        "issue": {
                            "number": 20,
                            "pull_request": {"url": "https://api.github.com/repos/acme/demo/pulls/20"},
                        }
                    },
                }
            ],
        ),
        "/repos/acme/demo/pulls/20": (
            200,
            {
                "number": 20,
                "title": "Support expiry check in verify_token",
                "state": "closed",
                "merged": True,
                "merge_commit_sha": feature_sha,
                "html_url": "https://github.com/acme/demo/pull/20",
            },
        ),
        "/repos/acme/demo/issues/11/timeline?per_page=100": (
            200,
            [
                {
                    "event": "cross-referenced",
                    "source": {
                        "issue": {
                            "number": 21,
                            "pull_request": {"url": "https://api.github.com/repos/acme/demo/pulls/21"},
                        }
                    },
                }
            ],
        ),
        "/repos/acme/demo/pulls/21": (
            200,
            {
                "number": 21,
                "title": "WIP: PDF export",
                "state": "open",
                "merged": False,
                "merge_commit_sha": "",
                "html_url": "https://github.com/acme/demo/pull/21",
            },
        ),
        "/repos/acme/demo/pulls/21/files?per_page=100": (
            200,
            [{"filename": "src/billing/invoice.py"}],
        ),
        "/repos/acme/demo/issues/12/timeline?per_page=100": (200, []),
    }

    provider = GitHubProvider(token="test-token", fetcher=_recorded_fetcher(routes))
    summary = sync_requirements(repo, store, provider=provider)
    assert summary["synced"] == 3
    assert summary["implemented"] == 1
    assert summary["in_progress"] == 1
    assert summary["unimplemented"] == 1
    assert summary["linked_files"] == 2
    assert summary["linked_symbols"] == 1

    server = build_server(repo)

    # 1. atlas_requirement returns implemented issue with module, PR, file, and symbol
    req10 = _call_tool(server, "atlas_requirement", {"query": "token expiry"})
    assert "[implemented] github#10: Validate token expiry on login" in req10
    assert "modules: src/auth" in req10
    assert "prs: #20 (merged)" in req10
    assert "files: src/auth/tokens.py" in req10
    assert "symbols: verify_token" in req10

    # 2. atlas_requirement also finds open/unimplemented issues and exact IDs
    req11 = _call_tool(server, "atlas_requirement", {"query": "#11"})
    assert "[in_progress] github#11" in req11
    assert "modules: src/billing" in req11
    assert "files: src/billing/invoice.py" in req11

    req12 = _call_tool(server, "atlas_requirement", {"query": "OAuth refresh"})
    assert "[unimplemented] github#12" in req12
    assert "modules: src/auth" in req12  # matched via top-layer scope hint

    # 3. atlas_symbol shows Linked requirements for verify_token, but NOT untouched_helper
    sym_linked = _call_tool(server, "atlas_symbol", {"name": "verify_token"})
    assert "Linked requirements:" in sym_linked
    assert "[implemented] github#10: Validate token expiry on login" in sym_linked

    sym_unlinked = _call_tool(server, "atlas_symbol", {"name": "untouched_helper"})
    assert "Linked requirements:" not in sym_unlinked

    # 4. atlas_overview shows top-layer rollup by module
    overview = _call_tool(server, "atlas_overview", {})
    assert "Requirements: 3 (1 implemented, 1 in_progress, 1 unimplemented)" in overview
    assert "Requirements by module:" in overview
    assert "- src/auth: 1 implemented, 0 in_progress, 1 unimplemented" in overview
    assert "- src/billing: 0 implemented, 1 in_progress, 0 unimplemented" in overview

    # 5. Re-indexing code preserves synced requirements in index.db
    index_repo(repo, store, log=lambda *_: None)
    assert store.requirement_count() == 3


def test_issues_disabled_repo_returns_zero_gracefully(tmp_path: Path) -> None:
    repo, _ = _init_fixture_repo(tmp_path)
    store = open_store(repo, DB_REL)
    index_repo(repo, store, log=lambda *_: None)

    routes = {
        "/repos/acme/demo/issues?state=all&per_page=100&page=1&sort=updated&direction=desc": (
            410,
            {"message": "Issues are disabled for this repo"},
        ),
    }
    provider = GitHubProvider(token="test-token", fetcher=_recorded_fetcher(routes))
    summary = sync_requirements(repo, store, provider=provider)
    assert summary["synced"] == 0
    assert store.requirement_count() == 0


def test_external_state_dir_and_overlay_keep_repo_clean(tmp_path: Path) -> None:
    repo, feature_sha = _init_fixture_repo(tmp_path)
    # Remove in-repo .atlas to simulate an unadopted OSS repo
    import shutil
    shutil.rmtree(repo / ".atlas")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "Remove .atlas")

    overlay = tmp_path / "overlay"
    (overlay / ".atlas").mkdir(parents=True)
    (overlay / ".atlas" / "config.yaml").write_text(
        "spec_version: 1\nrepo: acme/demo\nscopes:\n  - auth\n",
        encoding="utf-8",
    )
    state_dir = tmp_path / "external-state"

    store = open_store(state_dir, DB_REL)
    index_repo(repo, store, log=lambda *_: None)

    class _StubProvider(RequirementProvider):
        name = "stub"

        def fetch(self, repo, *, repo_slug=None, state="all", limit=100):
            return [
                RawRequirement(
                    provider="stub",
                    external_id="PROJ-1",
                    title="Token expiry requirement",
                    state="closed",
                    prs=[RequirementPR(pr_number="99", state="merged", merge_commit=feature_sha)],
                )
            ]

    register_provider("stub", _StubProvider)
    summary = sync_requirements(repo, store, provider_name="stub", overlay=overlay)
    assert summary["synced"] == 1
    assert summary["implemented"] == 1
    assert not (repo / ".atlas").exists()

    server = build_server(repo, overlay=overlay, state_dir=state_dir)
    out = _call_tool(server, "atlas_requirement", {"query": "PROJ-1"})
    assert "[implemented] stub#PROJ-1" in out
    assert "modules: auth" in out
    assert "symbols: verify_token" in out


def test_cli_requirements_list(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, _ = _init_fixture_repo(tmp_path)
    state_dir = tmp_path / "state"
    cli_main(["requirements", "list", str(repo), "--state-dir", str(state_dir)])
    out = capsys.readouterr().out
    assert "No requirements synced." in out


def test_symbol_linking_survives_later_line_shifts(tmp_path: Path) -> None:
    repo, feature_sha = _init_fixture_repo(tmp_path)
    # Later commit inserts a new function at the top of tokens.py, shifting verify_token down
    (repo / "src" / "auth" / "tokens.py").write_text(
        "def new_top_helper() -> int:\n"
        "    x = 1\n"
        "    y = 2\n"
        "    return x + y\n\n"
        "def verify_token(token: str, *, allow_expired: bool = False) -> bool:\n"
        "    if not token:\n"
        "        return False\n"
        "    return allow_expired or token.startswith('valid_')\n\n"
        "def untouched_helper() -> str:\n"
        "    return 'ok'\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Add new_top_helper at top of file")

    store = open_store(repo, DB_REL)
    index_repo(repo, store, log=lambda *_: None)

    class _ShiftProvider(RequirementProvider):
        name = "shift"

        def fetch(self, repo, *, repo_slug=None, state="all", limit=100):
            return [
                RawRequirement(
                    provider="shift",
                    external_id="10",
                    title="Token expiry",
                    state="closed",
                    prs=[RequirementPR(pr_number="20", state="merged", merge_commit=feature_sha)],
                )
            ]

    sync_requirements(repo, store, provider=_ShiftProvider())
    rows = store.search_requirements("10")
    details = store.requirement_details(rows[0]["id"])
    assert "verify_token" in details["symbols"]
    assert "new_top_helper" not in details["symbols"]


def test_abandoned_prs_do_not_inflate_status_or_link_files(tmp_path: Path) -> None:
    repo, _ = _init_fixture_repo(tmp_path)
    store = open_store(repo, DB_REL)
    index_repo(repo, store, log=lambda *_: None)

    routes = {
        "/repos/acme/demo/issues?state=all&per_page=100&page=1&sort=updated&direction=desc": (
            200,
            [
                {"number": 30, "title": "Closed wontfix issue", "state": "closed", "labels": []},
                {"number": 31, "title": "Open issue with abandoned PR", "state": "open", "labels": []},
            ],
        ),
        "/repos/acme/demo/issues/30/timeline?per_page=100": (
            200,
            [
                {
                    "event": "cross-referenced",
                    "source": {"issue": {"number": 300, "pull_request": {"url": "https://api.github.com/repos/acme/demo/pulls/300"}}},
                }
            ],
        ),
        "/repos/acme/demo/issues/31/timeline?per_page=100": (
            200,
            [
                {
                    "event": "cross-referenced",
                    "source": {"issue": {"number": 300, "pull_request": {"url": "https://api.github.com/repos/acme/demo/pulls/300"}}},
                }
            ],
        ),
        "/repos/acme/demo/pulls/300": (
            200,
            {
                "number": 300,
                "title": "Abandoned attempt",
                "state": "closed",
                "merged": False,
                "merge_commit_sha": "",
                "html_url": "https://github.com/acme/demo/pull/300",
            },
        ),
    }
    provider = GitHubProvider(token="test", fetcher=_recorded_fetcher(routes))
    summary = sync_requirements(repo, store, provider=provider)
    assert summary["implemented"] == 0
    assert summary["in_progress"] == 0
    assert summary["unimplemented"] == 2
    assert summary["linked_files"] == 0


def test_cross_repo_timeline_references_are_ignored(tmp_path: Path) -> None:
    repo, _ = _init_fixture_repo(tmp_path)
    store = open_store(repo, DB_REL)
    index_repo(repo, store, log=lambda *_: None)

    routes = {
        "/repos/acme/demo/issues?state=all&per_page=100&page=1&sort=updated&direction=desc": (
            200,
            [{"number": 40, "title": "External mention", "state": "open", "labels": []}],
        ),
        "/repos/acme/demo/issues/40/timeline?per_page=100": (
            200,
            [
                {
                    "event": "cross-referenced",
                    "source": {
                        "issue": {
                            "number": 99,
                            "repository": {"full_name": "other-org/other-repo"},
                            "pull_request": {"url": "https://api.github.com/repos/other-org/other-repo/pulls/99"},
                        }
                    },
                }
            ],
        ),
        # If cross-repo filtering failed, this unrelated PR #99 in acme/demo would be linked!
        "/repos/acme/demo/pulls/99": (
            200,
            {"number": 99, "title": "Unrelated PR", "state": "open", "merged": False},
        ),
    }
    provider = GitHubProvider(token="test", fetcher=_recorded_fetcher(routes))
    summary = sync_requirements(repo, store, provider=provider)
    assert summary["in_progress"] == 0
    assert summary["unimplemented"] == 1


def test_http_404_and_rate_limits_preserve_saved_requirements(tmp_path: Path) -> None:
    repo, feature_sha = _init_fixture_repo(tmp_path)
    store = open_store(repo, DB_REL)
    index_repo(repo, store, log=lambda *_: None)

    # Seed one saved github requirement
    good_routes = {
        "/repos/acme/demo/issues?state=all&per_page=100&page=1&sort=updated&direction=desc": (
            200,
            [{"number": 10, "title": "Saved issue", "state": "closed", "labels": []}],
        ),
        "/repos/acme/demo/issues/10/timeline?per_page=100": (200, []),
    }
    sync_requirements(repo, store, provider=GitHubProvider(token="t", fetcher=_recorded_fetcher(good_routes)))
    assert store.requirement_count() == 1

    # 404 on private/inaccessible repo must raise and preserve existing rows
    not_found_routes = {
        "/repos/acme/demo/issues?state=all&per_page=100&page=1&sort=updated&direction=desc": (
            404,
            {"message": "Not Found"},
        ),
    }
    with pytest.raises(RuntimeError, match="404"):
        sync_requirements(repo, store, provider=GitHubProvider(token="t", fetcher=_recorded_fetcher(not_found_routes)))
    assert store.requirement_count() == 1

    # 403 rate limit on timeline must raise and preserve existing rows
    rate_limit_routes = {
        "/repos/acme/demo/issues?state=all&per_page=100&page=1&sort=updated&direction=desc": (
            200,
            [{"number": 10, "title": "Saved issue", "state": "closed", "labels": []}],
        ),
        "/repos/acme/demo/issues/10/timeline?per_page=100": (
            403,
            {"message": "API rate limit exceeded"},
        ),
    }
    with pytest.raises(RuntimeError, match="403"):
        sync_requirements(repo, store, provider=GitHubProvider(token="t", fetcher=_recorded_fetcher(rate_limit_routes)))
    assert store.requirement_count() == 1


def test_renamed_repo_keeps_same_repo_pr_links(tmp_path: Path) -> None:
    repo, feature_sha = _init_fixture_repo(tmp_path)
    store = open_store(repo, DB_REL)
    index_repo(repo, store, log=lambda *_: None)

    routes = {
        "/repos/acme/demo/issues?state=all&per_page=100&page=1&sort=updated&direction=desc": (
            200,
            [
                {
                    "number": 50,
                    "title": "Renamed repo issue",
                    "state": "closed",
                    "labels": [],
                    "repository_url": "https://api.github.com/repos/acme-new/demo-renamed",
                    "html_url": "https://github.com/acme-new/demo-renamed/issues/50",
                }
            ],
        ),
        "/repos/acme-new/demo-renamed/issues/50/timeline?per_page=100": (
            200,
            [
                {
                    "event": "cross-referenced",
                    "source": {
                        "issue": {
                            "number": 51,
                            "repository": {"full_name": "acme-new/demo-renamed"},
                            "pull_request": {"url": "https://api.github.com/repos/acme-new/demo-renamed/pulls/51"},
                        }
                    },
                }
            ],
        ),
        "/repos/acme-new/demo-renamed/pulls/51": (
            200,
            {
                "number": 51,
                "title": "Renamed repo PR",
                "state": "closed",
                "merged": True,
                "merge_commit_sha": feature_sha,
            },
        ),
    }
    summary = sync_requirements(repo, store, provider=GitHubProvider(token="t", fetcher=_recorded_fetcher(routes)))
    assert summary["implemented"] == 1
    assert summary["linked_symbols"] == 1


def test_vendor_changes_do_not_link_unrelated_project_symbols(tmp_path: Path) -> None:
    repo, _ = _init_fixture_repo(tmp_path)
    (repo / "vendor").mkdir()
    (repo / "vendor" / "lib.py").write_text("def verify_token(x):\n    return True\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Touch vendored copy")
    vendor_sha = _git(repo, "rev-parse", "HEAD")

    store = open_store(repo, DB_REL)
    index_repo(repo, store, log=lambda *_: None)

    class _VendorProvider(RequirementProvider):
        name = "vendor-test"

        def fetch(self, repo, *, repo_slug=None, state="all", limit=100):
            return [
                RawRequirement(
                    provider="vendor-test",
                    external_id="99",
                    title="Update vendored lib",
                    state="closed",
                    prs=[RequirementPR(pr_number="99", state="merged", merge_commit=vendor_sha)],
                )
            ]

    sync_requirements(repo, store, provider=_VendorProvider())
    server = build_server(repo)
    sym = _call_tool(server, "atlas_symbol", {"name": "verify_token"})
    assert "Linked requirements:" not in sym


def test_open_pr_with_local_commit_keeps_symbol_precision(tmp_path: Path) -> None:
    repo, feature_sha = _init_fixture_repo(tmp_path)
    store = open_store(repo, DB_REL)
    index_repo(repo, store, log=lambda *_: None)

    class _OpenPRProvider(RequirementProvider):
        name = "open-pr"

        def fetch(self, repo, *, repo_slug=None, state="all", limit=100):
            return [
                RawRequirement(
                    provider="open-pr",
                    external_id="77",
                    title="Open PR with local checkout",
                    state="open",
                    prs=[RequirementPR(pr_number="77", state="open", merge_commit=feature_sha)],
                )
            ]

    sync_requirements(repo, store, provider=_OpenPRProvider())
    server = build_server(repo)
    assert "Linked requirements:" in _call_tool(server, "atlas_symbol", {"name": "verify_token"})
    assert "Linked requirements:" not in _call_tool(server, "atlas_symbol", {"name": "untouched_helper"})


