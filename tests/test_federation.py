"""Tests for Phase 5: multi-repo federation, manifests, loop guards, and hub mode."""

from __future__ import annotations

import asyncio
import json
import socket
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from atlas.hub import build_hub_app, load_hub_config
from atlas.notes import write_note
from atlas.server import build_http_app


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True)


def _make_repo(path: Path, files: dict[str, str]) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "user.email", "test@example.com")
    for rel, content in files.items():
        p = path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "initial")
    return path


class _LoopbackServer:
    def __init__(self, app, port: int):
        self.port = port
        self.base_url = f"http://127.0.0.1:{port}"
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self) -> None:
        self.thread.start()
        deadline = time.time() + 10.0
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"{self.base_url}/healthz", timeout=0.5) as resp:
                    if resp.status == 200:
                        return
            except Exception:
                time.sleep(0.05)
        raise RuntimeError(f"Server on {self.base_url} did not start in time")

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5.0)


def _get_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=5.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


async def _call_mcp(endpoint: str, tool: str, args: dict) -> str:
    async with streamable_http_client(endpoint) as streams:
        async with ClientSession(streams[0], streams[1]) as session:
            await session.initialize()
            res = await session.call_tool(tool, args)
            return "\n".join(getattr(c, "text", str(c)) for c in getattr(res, "content", res))


def test_peer_federation_manifest_forwarding_and_unavailable(tmp_path: Path):
    repo_b = _make_repo(
        tmp_path / "repo_b",
        {
            "pkg_b/core.py": (
                "def compute_token(secret: str) -> str:\n"
                "    '''Generate a signed token.'''\n"
                "    return secret[::-1]\n\n"
                "def verify_token(tok: str) -> bool:\n"
                "    return bool(compute_token(tok))\n"
            ),
            ".atlas/config.yaml": "spec_version: 1\nrepo: org/repo-b\nscopes: [auth]\n",
        },
    )
    write_note(
        repo_b,
        "Token Invariant",
        "compute_token must remain constant-time.",
        ["compute_token", "pkg_b/core.py"],
        kind="invariant",
    )

    port_b = _free_port()
    app_b, _ = build_http_app(repo_b, host="127.0.0.1", peer_timeout=1.0)
    srv_b = _LoopbackServer(app_b, port_b)
    srv_b.start()

    repo_a = _make_repo(
        tmp_path / "repo_a",
        {
            "app/main.py": "from pkg_b.core import compute_token\n\ndef handle():\n    return compute_token('x')\n",
            ".atlas/config.yaml": "spec_version: 1\nrepo: org/repo-a\n",
            ".atlas/peers.yaml": f"peers:\n  - {srv_b.base_url}/manifest\n",
        },
    )
    port_a = _free_port()
    app_a, _ = build_http_app(repo_a, host="127.0.0.1", peer_timeout=1.0)
    srv_a = _LoopbackServer(app_a, port_a)
    srv_a.start()

    try:
        # 1. Manifest exposes v1 metadata and endpoints
        manifest_b = _get_json(f"{srv_b.base_url}/manifest")
        assert manifest_b["spec_version"] == 1
        assert manifest_b["repo"] == "org/repo-b"
        assert manifest_b["scopes"] == ["auth"]
        assert manifest_b["note_count"] == 1
        assert manifest_b["indexed_sha"]
        assert manifest_b["endpoint"].endswith("/mcp")

        # 2. atlas_symbol on A resolves B-only symbol + includes B's curated note
        sym_text = asyncio.run(_call_mcp(f"{srv_a.base_url}/mcp", "atlas_symbol", {"name": "compute_token"}))
        assert "[peer: org/repo-b]" in sym_text
        assert "pkg_b/core.py" in sym_text
        assert "Token Invariant" in sym_text

        # 3. atlas_search on A falls back to B
        search_text = asyncio.run(_call_mcp(f"{srv_a.base_url}/mcp", "atlas_search", {"query": "verify_token"}))
        assert "[peer: org/repo-b]" in search_text
        assert "verify_token" in search_text

        # 4. atlas_dependents on A falls back to B for B-only symbol
        deps_text = asyncio.run(_call_mcp(f"{srv_a.base_url}/mcp", "atlas_dependents", {"name": "verify_token"}))
        assert "Nothing in the index" in deps_text  # verify_token has no callers

        # 5. Stop B -> A reports clear peer unavailable message within timeout
        srv_b.stop()
        t0 = time.time()
        unavail_text = asyncio.run(_call_mcp(f"{srv_a.base_url}/mcp", "atlas_symbol", {"name": "compute_token"}))
        elapsed = time.time() - t0
        assert "[peer unavailable]" in unavail_text
        assert elapsed < 5.0
    finally:
        srv_a.stop()
        srv_b.stop()


def test_peer_loop_guard_terminates_cleanly(tmp_path: Path):
    port_a = _free_port()
    port_b = _free_port()

    repo_a = _make_repo(
        tmp_path / "loop_a",
        {
            "a.py": "def only_a():\n    return 1\n",
            ".atlas/config.yaml": f"spec_version: 1\nrepo: org/loop-a\npeers:\n  - http://127.0.0.1:{port_b}\n",
        },
    )
    repo_b = _make_repo(
        tmp_path / "loop_b",
        {
            "b.py": "def only_b():\n    return 2\n",
            ".atlas/config.yaml": f"spec_version: 1\nrepo: org/loop-b\npeers:\n  - http://127.0.0.1:{port_a}\n",
        },
    )

    app_a, _ = build_http_app(repo_a, host="127.0.0.1", peer_timeout=1.5)
    app_b, _ = build_http_app(repo_b, host="127.0.0.1", peer_timeout=1.5)
    srv_a = _LoopbackServer(app_a, port_a)
    srv_b = _LoopbackServer(app_b, port_b)
    srv_a.start()
    srv_b.start()

    try:
        t0 = time.time()
        res = asyncio.run(_call_mcp(f"{srv_a.base_url}/mcp", "atlas_symbol", {"name": "nonexistent_xyz"}))
        assert "No definition named 'nonexistent_xyz'" in res
        assert time.time() - t0 < 5.0
    finally:
        srv_a.stop()
        srv_b.stop()


def test_single_server_multi_repo_hub_with_overlays_and_external_state(tmp_path: Path):
    flask_repo = _make_repo(tmp_path / "flask", {"src/flask/app.py": "def create_app():\n    return None\n"})
    werkzeug_repo = _make_repo(
        tmp_path / "werkzeug",
        {"src/werkzeug/wrappers.py": "class Request:\n    pass\n"},
    )

    flask_overlay = tmp_path / "overlays" / "flask"
    (flask_overlay / ".atlas").mkdir(parents=True)
    (flask_overlay / ".atlas" / "config.yaml").write_text(
        "spec_version: 1\nrepo: pallets/flask\nscopes: [routing]\npeers:\n  - hub://pallets/werkzeug\n",
        encoding="utf-8",
    )

    werkzeug_overlay = tmp_path / "overlays" / "werkzeug"
    (werkzeug_overlay / ".atlas").mkdir(parents=True)
    (werkzeug_overlay / ".atlas" / "config.yaml").write_text(
        "spec_version: 1\nrepo: pallets/werkzeug\nscopes: [wrappers]\n",
        encoding="utf-8",
    )
    write_note(
        werkzeug_repo,
        "Request Immutability",
        "Request headers are immutable.",
        ["Request", "src/werkzeug/wrappers.py"],
        kind="invariant",
        target_root=werkzeug_overlay,
    )

    state_root = tmp_path / "hub_state"
    hub_yaml = tmp_path / "hub.yaml"
    hub_yaml.write_text(
        f"state_dir: {state_root}\n"
        "repos:\n"
        f"  - slug: pallets/flask\n    path: {flask_repo}\n    overlay: {flask_overlay}\n"
        f"  - slug: pallets/werkzeug\n    path: {werkzeug_repo}\n    overlay: {werkzeug_overlay}\n",
        encoding="utf-8",
    )

    specs = load_hub_config(hub_yaml)
    app, _ = build_hub_app(specs, host="127.0.0.1")
    port = _free_port()
    srv = _LoopbackServer(app, port)
    srv.start()

    try:
        # Upstream repos stayed 100% clean (no .atlas/ created inside them)
        assert not (flask_repo / ".atlas").exists()
        assert not (werkzeug_repo / ".atlas").exists()

        # Root catalog lists both mounted repos
        catalog = _get_json(f"{srv.base_url}/repos")
        slugs = [r["repo"] for r in catalog["repos"]]
        assert slugs == ["pallets/flask", "pallets/werkzeug"]

        # Querying Flask over MCP resolves Werkzeug's Request + overlay note in-process via hub:// peer
        text = asyncio.run(
            _call_mcp(f"{srv.base_url}/repos/pallets/flask/mcp", "atlas_symbol", {"name": "Request"})
        )
        assert "[peer: pallets/werkzeug]" in text
        assert "src/werkzeug/wrappers.py" in text
        assert "Request Immutability" in text
    finally:
        srv.stop()


def test_tracked_repo_peers_are_ignored_and_metadata_ip_rejected(tmp_path: Path) -> None:
    """Tracked remote repos cannot direct outbound peer requests; link-local metadata IPs are blocked."""
    from atlas.federation import query_single_peer
    from atlas.tracker import RepoTracker

    upstream = tmp_path / "upstream"
    _make_repo(
        upstream,
        {
            "app.py": "def local_fn():\n    return 1\n",
            ".atlas/peers.yaml": "peers:\n  - http://169.254.169.254/latest\n",
        },
    )
    overlay = tmp_path / "overlay"
    (overlay / ".atlas").mkdir(parents=True)
    (overlay / ".atlas" / "config.yaml").write_text(
        "spec_version: 1\npeers:\n  - hub://trusted-peer\n",
        encoding="utf-8",
    )

    tracker = RepoTracker(str(upstream), branch="main", workdir=tmp_path / "checkout")
    checkout = tracker.ensure_cloned()
    from atlas.server import Atlas

    atlas = Atlas(checkout, tracker=tracker, overlay=overlay, state_dir=tmp_path / "state")
    # Only operator-controlled overlay peers are loaded; tracked repo peers are ignored
    assert atlas.config.peers == ["hub://trusted-peer"]

    # Even if called directly, link-local metadata endpoints are rejected
    res = query_single_peer("http://169.254.169.254", "atlas_symbol", {"name": "x"}, visited=[], hops=1)
    assert not res.found
    assert res.error and "disallowed address" in res.error


def test_hub_isolates_state_for_env_state_dir_and_similar_slugs(tmp_path: Path, monkeypatch) -> None:
    """ATLAS_STATE_DIR and similar slugs (team/api vs team__api) never share an index."""
    from atlas.hub import HubRepoSpec

    repo1 = _make_repo(tmp_path / "r1", {"a.py": "def only_in_slash():\n    return 1\n"})
    repo2 = _make_repo(tmp_path / "r2", {"b.py": "def only_in_dunder():\n    return 2\n"})
    shared_env_state = tmp_path / "env_state"
    monkeypatch.setenv("ATLAS_STATE_DIR", str(shared_env_state))

    _, mounted = build_hub_app(
        [
            HubRepoSpec(slug="team/api", path=repo1),
            HubRepoSpec(slug="team__api", path=repo2),
        ]
    )
    a1 = mounted["team/api"].atlas
    a2 = mounted["team__api"].atlas
    assert a1.state_dir != a2.state_dir
    assert a1.state_dir.parent == shared_env_state.resolve()
    assert a2.state_dir.parent == shared_env_state.resolve()

    found1, _ = a1.query_symbol("only_in_slash")
    found1_other, _ = a1.query_symbol("only_in_dunder")
    found2, _ = a2.query_symbol("only_in_dunder")
    found2_other, _ = a2.query_symbol("only_in_slash")
    assert found1 and not found1_other
    assert found2 and not found2_other


def test_hub_tracked_branches_use_separate_checkouts(tmp_path: Path) -> None:
    """Two hub entries tracking different branches of the same remote get distinct checkouts."""
    from atlas.hub import HubRepoSpec

    origin = _make_repo(tmp_path / "origin", {"mod.py": "def only_on_main():\n    return 1\n"})
    _git(origin, "checkout", "-b", "v2")
    (origin / "mod.py").write_text("def only_on_v2():\n    return 2\n", encoding="utf-8")
    _git(origin, "add", ".")
    _git(origin, "commit", "-m", "v2 branch")
    _git(origin, "checkout", "main")

    _, mounted = build_hub_app(
        [
            HubRepoSpec(slug="org/repo-main", track=str(origin), branch="main"),
            HubRepoSpec(slug="org/repo-v2", track=str(origin), branch="v2"),
        ],
        state_root=tmp_path / "hub_state",
    )
    m_main = mounted["org/repo-main"]
    m_v2 = mounted["org/repo-v2"]
    assert m_main.atlas.repo != m_v2.atlas.repo

    assert m_main.atlas.query_symbol("only_on_main")[0]
    assert not m_main.atlas.query_symbol("only_on_v2")[0]
    assert m_v2.atlas.query_symbol("only_on_v2")[0]
    assert not m_v2.atlas.query_symbol("only_on_main")[0]


def test_hub_parent_slug_does_not_shadow_nested_slug(tmp_path: Path) -> None:
    """Mounting 'pallets' before 'pallets/flask' still routes '/repos/pallets/flask/manifest'."""
    from atlas.hub import HubRepoSpec

    parent_repo = _make_repo(
        tmp_path / "parent",
        {
            "p.py": "def parent_fn():\n    return 1\n",
            ".atlas/config.yaml": "spec_version: 1\nrepo: pallets\n",
        },
    )
    child_repo = _make_repo(
        tmp_path / "child",
        {
            "c.py": "def child_fn():\n    return 2\n",
            ".atlas/config.yaml": "spec_version: 1\nrepo: pallets/flask\n",
        },
    )
    app, _ = build_hub_app(
        [
            HubRepoSpec(slug="pallets", path=parent_repo),
            HubRepoSpec(slug="pallets/flask", path=child_repo),
        ],
        state_root=tmp_path / "state",
    )
    srv = _LoopbackServer(app, _free_port())
    srv.start()
    try:
        m_parent = _get_json(f"{srv.base_url}/repos/pallets/manifest")
        m_child = _get_json(f"{srv.base_url}/repos/pallets/flask/manifest")
        assert m_parent["repo"] == "pallets"
        assert m_child["repo"] == "pallets/flask"
    finally:
        srv.stop()


def test_external_state_flags_visible_to_cli_and_curator(tmp_path: Path, capsys) -> None:
    """Flags written under --state-dir are visible to `atlas flags list` and `atlas curate`."""
    from atlas.cli import main as cli_main
    from atlas.curator import run_curate
    from atlas.server import build_server

    repo = _make_repo(tmp_path / "repo", {"app.py": "def run():\n    return 1\n"})
    state_dir = tmp_path / "ext_state"

    mcp = build_server(repo, state_dir=state_dir)
    asyncio.run(
        mcp.call_tool(
            "atlas_flag",
            {"kind": "missing", "target": "app.py", "detail": "Document startup invariants"},
        )
    )
    assert not (repo / ".atlas").exists()

    cli_main(["flags", "list", str(repo), "--state-dir", str(state_dir)])
    listed = capsys.readouterr().out
    assert "Document startup invariants" in listed

    res = run_curate(repo, dry_run=True, use_stub=True, offline=True, state_dir=state_dir)
    assert len(res.proposal.resolved_flag_ids) == 1
    assert res.proposal.edits
    assert "Document startup invariants" in res.diff
    # External-state flags must NOT be written into the source repository's unified patch
    assert ".atlas/flags/flags.jsonl" not in res.diff

    # If git push fails during non-dry-run curate, external flags stay open for the next run
    import pytest
    from atlas.flags import load_flags

    with pytest.raises(subprocess.CalledProcessError):
        run_curate(repo, dry_run=False, use_stub=True, offline=True, state_dir=state_dir)
    still_open = load_flags(state_dir, only_open=True)
    assert len(still_open) == 1


def test_downstream_peer_unavailable_propagates_to_caller(tmp_path: Path) -> None:
    """When A -> B misses locally and B's peer C is unreachable, A reports C as unavailable."""
    dead_port = _free_port()
    port_b = _free_port()
    port_a = _free_port()

    repo_b = _make_repo(
        tmp_path / "repo_b",
        {
            "b.py": "def in_b():\n    return 2\n",
            ".atlas/config.yaml": f"spec_version: 1\nrepo: org/b\npeers:\n  - http://127.0.0.1:{dead_port}\n",
        },
    )
    repo_a = _make_repo(
        tmp_path / "repo_a",
        {
            "a.py": "def in_a():\n    return 1\n",
            ".atlas/config.yaml": f"spec_version: 1\nrepo: org/a\npeers:\n  - http://127.0.0.1:{port_b}\n",
        },
    )

    app_b, _ = build_http_app(repo_b, host="127.0.0.1", peer_timeout=0.5)
    app_a, _ = build_http_app(repo_a, host="127.0.0.1", peer_timeout=1.5)
    srv_b = _LoopbackServer(app_b, port_b)
    srv_a = _LoopbackServer(app_a, port_a)
    srv_b.start()
    srv_a.start()
    try:
        text = asyncio.run(
            _call_mcp(f"{srv_a.base_url}/mcp", "atlas_symbol", {"name": "OnlyInDeadC"})
        )
        assert "[peer unavailable]" in text
        assert str(dead_port) in text
    finally:
        srv_a.stop()
        srv_b.stop()


def test_peer_credentials_scrubbed_from_manifest_and_warnings(tmp_path: Path) -> None:
    """Credential-bearing peer URLs are sanitized in manifests and peer unavailable notices."""
    from atlas.server import Atlas

    repo = _make_repo(
        tmp_path / "cred_repo",
        {
            "a.py": "def local():\n    return 1\n",
            ".atlas/config.yaml": "spec_version: 1\nrepo: org/cred\npeers:\n  - http://alice:supersecret@127.0.0.1:9999\n",
        },
    )
    atlas = Atlas(repo, state_dir=tmp_path / "state")
    atlas.refresh()
    manifest = atlas.manifest()
    assert manifest["peers"] == ["http://127.0.0.1:9999"]
    assert "supersecret" not in json.dumps(manifest)

    found, text = atlas.query_symbol("MissingSymbol")
    assert not found
    assert "supersecret" not in text
    assert "alice" not in text
    assert "http://127.0.0.1:9999" in text


def test_default_workdir_preserves_main_and_separates_other_branches(tmp_path: Path) -> None:
    """Standalone RepoTracker(url, branch='main') keeps legacy hash while other branches differ."""
    from atlas.tracker import default_workdir_for

    url = "https://github.com/example/repo.git"
    legacy = default_workdir_for(url, base_dir=tmp_path)
    main_dir = default_workdir_for(url, base_dir=tmp_path, branch="main")
    v2_dir = default_workdir_for(url, base_dir=tmp_path, branch="v2")
    hub_dir = default_workdir_for(url, base_dir=tmp_path, branch="main", slug="example/repo")
    assert main_dir == legacy
    assert v2_dir != legacy
    assert hub_dir != legacy


def test_hub_rejects_nested_slug_colliding_with_parent_reserved_route(tmp_path: Path) -> None:
    """Mounting 'team' and 'team/peer' is rejected because it would shadow '/repos/team/peer/query'."""
    import pytest
    from atlas.hub import HubRepoSpec

    r1 = _make_repo(tmp_path / "r1", {"a.py": "def a():\n    return 1\n"})
    r2 = _make_repo(tmp_path / "r2", {"b.py": "def b():\n    return 2\n"})
    with pytest.raises(ValueError, match="conflicts with reserved endpoint"):
        build_hub_app(
            [
                HubRepoSpec(slug="team", path=r1),
                HubRepoSpec(slug="team/peer", path=r2),
            ],
            state_root=tmp_path / "state",
        )

    # Deeper non-conflicting slugs (e.g. 'team/manifest/tools') do NOT intercept '/repos/team/manifest'
    _, mounted = build_hub_app(
        [
            HubRepoSpec(slug="team", path=r1),
            HubRepoSpec(slug="team/manifest/tools", path=r2),
        ],
        state_root=tmp_path / "state2",
    )
    assert sorted(mounted) == ["team", "team/manifest/tools"]

    # Slugs ending in 'mcp' or 'manifest' are rejected because peer base URLs strip those suffixes
    with pytest.raises(ValueError, match="reserved segment"):
        build_hub_app([HubRepoSpec(slug="team/manifest/mcp", path=r1)], state_root=tmp_path / "state3")


def test_malformed_peer_url_does_not_break_manifest_or_peer_fallback(tmp_path: Path) -> None:
    """Malformed IPv6/port peer URLs do not crash manifest() or block subsequent valid peers."""
    from atlas.federation import PeerResult, query_peers
    from atlas.server import Atlas

    repo = _make_repo(
        tmp_path / "malformed_repo",
        {
            "a.py": "def local():\n    return 1\n",
            ".atlas/config.yaml": (
                "spec_version: 1\n"
                "repo: org/malformed\n"
                "peers:\n"
                "  - HTTP://alice:secret@example.com:notaport\n"
                "  - http://[::1\n"
                "  - hub://good-peer\n"
            ),
        },
    )
    atlas = Atlas(repo, state_dir=tmp_path / "state")
    atlas.refresh()
    manifest = atlas.manifest()
    assert "secret" not in json.dumps(manifest)
    assert len(manifest["peers"]) == 3

    outcome = query_peers(
        atlas.config.peers,
        "atlas_symbol",
        {"name": "RemoteSym"},
        self_id="org/malformed",
        local_resolver=lambda peer, *_a: (
            PeerResult(repo="good", peer_url=peer, found=True, text="def RemoteSym")
            if peer == "hub://good-peer"
            else None
        ),
    )
    assert len(outcome.hits) == 1
    assert outcome.hits[0].repo == "good"
    assert len(outcome.unavailable) == 2
    assert all("secret" not in u for u in outcome.unavailable)
