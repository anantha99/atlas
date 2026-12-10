from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from atlas.server import build_http_app, parse_listen_addr
from atlas.tracker import RepoTracker


def _git(*args: str, cwd: Path) -> str:
    res = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return res.stdout.strip()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _make_bare_and_dev_clone(tmp_path: Path) -> tuple[Path, Path, str]:
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git("init", "--bare", "--initial-branch=main", cwd=bare)

    dev = tmp_path / "dev"
    _git("clone", str(bare), str(dev), cwd=tmp_path)
    _git("config", "user.email", "dev@example.com", cwd=dev)
    _git("config", "user.name", "Dev", cwd=dev)
    _git("checkout", "-B", "main", cwd=dev)

    (dev / "app.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
    _git("add", "app.py", cwd=dev)
    _git("commit", "-m", "initial", cwd=dev)
    _git("push", "-u", "origin", "main", cwd=dev)
    sha = _git("rev-parse", "HEAD", cwd=dev)
    return bare, dev, sha


def _http_json(url: str, *, method: str = "GET", body: bytes | None = None, headers: dict | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class _RunningServer:
    def __init__(self, app, port: int):
        self.port = port
        self.config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
        self.server = uvicorn.Server(self.config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> "_RunningServer":
        self.thread.start()
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                status, _ = _http_json(f"http://127.0.0.1:{self.port}/healthz")
                if status == 200:
                    return self
            except Exception:
                time.sleep(0.05)
        raise RuntimeError("HTTP server failed to start")

    def __exit__(self, *_exc) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5)


async def _mcp_call(port: int, tool: str, args: dict) -> str:
    url = f"http://127.0.0.1:{port}/mcp"
    async with streamable_http_client(url) as streams:
        read_stream, write_stream = streams[0], streams[1]
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            res = await session.call_tool(tool, args)
            return "\n".join(getattr(c, "text", str(c)) for c in res.content)


def test_parse_listen_addr():
    assert parse_listen_addr(":8080") == ("0.0.0.0", 8080)
    assert parse_listen_addr("127.0.0.1:9000") == ("127.0.0.1", 9000)
    assert parse_listen_addr("8080") == ("0.0.0.0", 8080)


def test_http_mcp_and_polling_reindex(tmp_path: Path):
    bare, dev, sha1 = _make_bare_and_dev_clone(tmp_path)
    tracker = RepoTracker(str(bare), branch="main", workdir=tmp_path / "server-workdir")
    repo_path = tracker.ensure_cloned()
    app, atlas = build_http_app(repo_path, tracker=tracker, host="127.0.0.1")

    port = _free_port()
    stop_event = tracker.start_polling(atlas, interval=0.25)
    try:
        with _RunningServer(app, port):
            status, health = _http_json(f"http://127.0.0.1:{port}/healthz")
            assert status == 200
            assert health["commit"] == sha1
            assert health["last_indexed_at"] is not None

            overview = asyncio.run(_mcp_call(port, "atlas_overview", {}))
            assert sha1[:12] in overview

            hits = asyncio.run(_mcp_call(port, "atlas_search", {"query": "alpha"}))
            assert "function alpha" in hits

            # Push a new symbol to the bare repo
            (dev / "app.py").write_text(
                "def alpha():\n    return 1\n\ndef beta_new_symbol():\n    return 2\n",
                encoding="utf-8",
            )
            _git("add", "app.py", cwd=dev)
            _git("commit", "-m", "add beta", cwd=dev)
            _git("push", "origin", "main", cwd=dev)
            sha2 = _git("rev-parse", "HEAD", cwd=dev)

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                _, health = _http_json(f"http://127.0.0.1:{port}/healthz")
                if health["commit"] == sha2:
                    break
                time.sleep(0.1)
            assert health["commit"] == sha2

            hits2 = asyncio.run(_mcp_call(port, "atlas_search", {"query": "beta_new_symbol"}))
            assert "function beta_new_symbol" in hits2
    finally:
        stop_event.set()


def test_webhook_hmac_verification_and_reindex(tmp_path: Path):
    bare, dev, sha1 = _make_bare_and_dev_clone(tmp_path)
    tracker = RepoTracker(str(bare), branch="main", workdir=tmp_path / "server-workdir")
    repo_path = tracker.ensure_cloned()
    secret = "test-webhook-secret"
    app, _atlas = build_http_app(repo_path, tracker=tracker, webhook_secret=secret, host="127.0.0.1")

    port = _free_port()
    with _RunningServer(app, port):
        # Missing/bad signature rejected
        code, _ = _http_json(
            f"http://127.0.0.1:{port}/webhook",
            method="POST",
            body=b'{"ref":"refs/heads/main"}',
            headers={"Content-Type": "application/json"},
        )
        assert code == 401

        # Push a new commit to the bare repo
        (dev / "extra.py").write_text("def gamma_webhook_symbol():\n    return 3\n", encoding="utf-8")
        _git("add", "extra.py", cwd=dev)
        _git("commit", "-m", "add gamma", cwd=dev)
        _git("push", "origin", "main", cwd=dev)
        sha2 = _git("rev-parse", "HEAD", cwd=dev)

        def sign(payload: bytes) -> str:
            return "sha256=" + hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()

        # Different branch ignored
        other_body = b'{"ref":"refs/heads/feature"}'
        code, resp = _http_json(
            f"http://127.0.0.1:{port}/webhook",
            method="POST",
            body=other_body,
            headers={"Content-Type": "application/json", "X-Hub-Signature-256": sign(other_body)},
        )
        assert code == 200
        assert resp.get("ignored") is True
        _, health = _http_json(f"http://127.0.0.1:{port}/healthz")
        assert health["commit"] == sha1

        # Main branch triggers immediate reindex
        main_body = b'{"ref":"refs/heads/main"}'
        code, resp = _http_json(
            f"http://127.0.0.1:{port}/webhook",
            method="POST",
            body=main_body,
            headers={"Content-Type": "application/json", "X-Hub-Signature-256": sign(main_body)},
        )
        assert code == 200
        assert resp["updated"] is True
        assert resp["commit"] == sha2

        _, health = _http_json(f"http://127.0.0.1:{port}/healthz")
        assert health["commit"] == sha2

        hits = asyncio.run(_mcp_call(port, "atlas_search", {"query": "gamma_webhook_symbol"}))
        assert "function gamma_webhook_symbol" in hits


def test_webhook_returns_503_when_secret_unset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("ATLAS_WEBHOOK_SECRET", raising=False)
    bare, _dev, _sha1 = _make_bare_and_dev_clone(tmp_path)
    tracker = RepoTracker(str(bare), branch="main", workdir=tmp_path / "server-workdir")
    repo_path = tracker.ensure_cloned()
    app, _atlas = build_http_app(repo_path, tracker=tracker, host="127.0.0.1")

    port = _free_port()
    with _RunningServer(app, port):
        code, resp = _http_json(
            f"http://127.0.0.1:{port}/webhook",
            method="POST",
            body=b"{}",
            headers={"Content-Type": "application/json"},
        )
        assert code == 503
        assert "ATLAS_WEBHOOK_SECRET" in resp["error"]


def test_health_sanitizes_credentials_and_notes_ignore_external_symlinks(tmp_path: Path):
    from atlas.notes import load_notes
    from atlas.server import _sanitize_repo_url

    assert (
        _sanitize_repo_url("https://x-access-token:ghs_secret123@github.com/org/repo.git")
        == "https://github.com/org/repo.git"
    )
    assert _sanitize_repo_url("https://github.com/org/repo.git") == "https://github.com/org/repo.git"
    assert _sanitize_repo_url("/local/path/repo") == "/local/path/repo"

    secret_file = tmp_path / "outside.md"
    secret_file.write_text("# Secret\nshould not leak\n", encoding="utf-8")
    repo = tmp_path / "repo"
    notes_dir = repo / ".atlas" / "notes"
    notes_dir.mkdir(parents=True)
    (notes_dir / "valid.md").write_text("# Valid\nabout: app\n\ninside repo\n", encoding="utf-8")
    (notes_dir / "leak.md").symlink_to(secret_file)

    notes = load_notes(repo)
    assert [n.title for n in notes] == ["Valid"]


def test_webhook_form_urlencoded_and_size_limit(tmp_path: Path):
    from urllib.parse import urlencode

    from atlas.server import MAX_WEBHOOK_BYTES

    bare, dev, _sha1 = _make_bare_and_dev_clone(tmp_path)
    tracker = RepoTracker(str(bare), branch="main", workdir=tmp_path / "server-workdir")
    repo_path = tracker.ensure_cloned()
    secret = "form-secret-key"
    app, _atlas = build_http_app(repo_path, tracker=tracker, webhook_secret=secret, host="127.0.0.1")

    port = _free_port()
    with _RunningServer(app, port):
        # Oversized body should be rejected with 413 before signature check
        import http.client

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.putrequest("POST", "/webhook")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(MAX_WEBHOOK_BYTES + 1))
            conn.endheaders()
            resp_413 = conn.getresponse()
            assert resp_413.status == 413
            resp_413.read()
        finally:
            conn.close()

        # GitHub default form-urlencoded push delivery should trigger reindex
        (dev / "form_pushed.py").write_text("def from_form_webhook():\n    return 42\n", encoding="utf-8")
        _git("add", "form_pushed.py", cwd=dev)
        _git("commit", "-m", "Add form_pushed.py", cwd=dev)
        _git("push", "origin", "main", cwd=dev)
        sha2 = _git("rev-parse", "HEAD", cwd=dev)

        form_body = urlencode({"payload": json.dumps({"ref": "refs/heads/main"})}).encode("utf-8")
        sig = "sha256=" + hmac.new(secret.encode("utf-8"), form_body, hashlib.sha256).hexdigest()
        code, resp = _http_json(
            f"http://127.0.0.1:{port}/webhook",
            method="POST",
            body=form_body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "X-Hub-Signature-256": sig,
            },
        )
        assert code == 200
        assert resp["updated"] is True
        assert resp["commit"] == sha2


def test_tracker_reclones_on_url_change_and_switches_branches(tmp_path: Path):
    r1 = tmp_path / "repo1"
    r1.mkdir()
    bare1, dev1, _ = _make_bare_and_dev_clone(r1)
    # Create a second branch on bare1
    _git("checkout", "-b", "release", cwd=dev1)
    (dev1 / "release_only.py").write_text("def release_fn():\n    return True\n", encoding="utf-8")
    _git("add", "release_only.py", cwd=dev1)
    _git("commit", "-m", "Add release_only.py", cwd=dev1)
    _git("push", "origin", "release", cwd=dev1)

    workdir = tmp_path / "shared-workdir"
    tracker_main = RepoTracker(str(bare1), branch="main", workdir=workdir)
    tracker_main.ensure_cloned()
    assert not (workdir / "release_only.py").exists()

    # Switching branch on the same single-branch checkout must succeed
    tracker_release = RepoTracker(str(bare1), branch="release", workdir=workdir)
    tracker_release.ensure_cloned()
    assert (workdir / "release_only.py").exists()

    # Reconfiguring to a different repo URL on the same workdir must reclone
    r2 = tmp_path / "repo2"
    r2.mkdir()
    bare2, dev2, _ = _make_bare_and_dev_clone(r2)
    (dev2 / "repo2_only.py").write_text("def repo2_fn():\n    return 2\n", encoding="utf-8")
    _git("add", "repo2_only.py", cwd=dev2)
    _git("commit", "-m", "Add repo2_only.py", cwd=dev2)
    _git("push", "origin", "main", cwd=dev2)

    tracker_other = RepoTracker(str(bare2), branch="main", workdir=workdir)
    tracker_other.ensure_cloned()
    assert (workdir / "repo2_only.py").exists()
    assert not (workdir / "release_only.py").exists()
