"""MCP server exposing the map (stdio and streamable HTTP with /healthz & /webhook).

Five read tools and two write tools. Output is compact plain text, because
the target consumers are cheap models that read prose better than JSON.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit, urlunsplit

import anyio
from mcp.server.mcpserver import Context, MCPServer
from starlette.requests import Request
from starlette.responses import JSONResponse

from .config import AtlasConfig, load_config, resolve_overlay
from .flags import load_flags, write_flag
from .indexer import index_repo
from .notes import detect_stale_notes, load_notes, notes_about, write_note
from .store import Store, open_store
from .tracker import RepoTracker

DB_REL = ".atlas/index.db"
MAX_WEBHOOK_BYTES = 1_048_576  # 1 MiB cap for webhook payloads


def _sanitize_repo_url(raw: str) -> str:
    """Strip embedded userinfo/credentials from HTTP(S)/SSH URLs before exposing them."""
    if "://" not in raw:
        return raw
    try:
        parts = urlsplit(raw)
        if "@" not in parts.netloc:
            return raw
        _, _, hostport = parts.netloc.rpartition("@")
        return urlunsplit((parts.scheme, hostport, parts.path, parts.query, parts.fragment))
    except ValueError:
        scheme, _, rest = raw.partition("://")
        authority, sep, path = rest.partition("/")
        if "@" in authority:
            _, _, authority = authority.rpartition("@")
        return f"{scheme}://{authority}{sep}{path}"


class Atlas:
    def __init__(
        self,
        repo: Path,
        tracker: RepoTracker | None = None,
        overlay: Path | str | None = None,
    ):
        self.repo = repo.resolve()
        self.overlay = resolve_overlay(overlay)
        self.store = open_store(self.repo, DB_REL)
        self.lock = threading.Lock()
        self.tracker = tracker
        self.last_indexed_at: str | None = None

    def refresh(self) -> dict:
        with self.lock:
            res = index_repo(self.repo, self.store, log=lambda *_: None)
            self.last_indexed_at = datetime.now(timezone.utc).isoformat()
            return res

    def sync(self) -> dict:
        if self.tracker is not None:
            return self.tracker.sync(self)
        res = self.refresh()
        return {
            "updated": res["indexed"] > 0 or res["removed"] > 0,
            "commit": self.indexed_sha,
            "last_indexed_at": self.last_indexed_at,
            "indexed": res["indexed"],
        }

    @property
    def indexed_sha(self) -> str | None:
        with self.lock:
            return self.store.get_meta("git_sha")

    @property
    def config(self) -> AtlasConfig:
        return load_config(self.repo, overlay=self.overlay)

    @property
    def notes(self):
        return load_notes(self.repo, overlay=self.overlay)

    @property
    def stale_notes(self):
        return detect_stale_notes(self.repo, self.notes)

    @property
    def open_flags(self):
        return load_flags(self.repo, only_open=True)

    def health(self) -> dict[str, Any]:
        with self.lock:
            stats = self.store.stats()
            sha = self.store.get_meta("git_sha")
            remote = self.store.get_meta("git_remote")
        data: dict[str, Any] = {
            "status": "ok",
            "repo": _sanitize_repo_url(remote) if remote else str(self.repo),
            "commit": sha,
            "last_indexed_at": self.last_indexed_at,
            "files": stats["files"],
            "symbols": stats["symbols"],
        }
        if self.tracker is not None:
            data["branch"] = self.tracker.branch
        return data


def _client_name(ctx: Context | None) -> str | None:
    if ctx is not None:
        try:
            client_params = getattr(ctx.session, "client_params", None)
            client_info = getattr(client_params, "clientInfo", None)
            name = getattr(client_info, "name", None)
            if isinstance(name, str) and name.strip():
                return name.strip()
        except Exception:
            pass
    env_agent = os.environ.get("ATLAS_AGENT")
    return env_agent.strip() if env_agent and env_agent.strip() else None


def _fmt_notes(notes, stale_paths: set[str] | None = None) -> str:
    if not notes:
        return ""
    stale = stale_paths or set()
    out = ["", "Team notes:"]
    for n in notes:
        tags: list[str] = []
        if n.kind and n.kind != "note":
            tags.append(n.kind)
        if n.path in stale or n.status == "stale":
            tags.append("STALE")
        prefix = f"[{', '.join(tags)}] " if tags else ""
        out.append(f"- {prefix}[{n.title}] ({n.path}) {n.body[:300]}")
    return "\n".join(out)


def verify_github_signature(payload: bytes, signature_header: str | None, secret: str) -> bool:
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def parse_listen_addr(addr: str) -> tuple[str, int]:
    """Parse ':8080', '127.0.0.1:8080', or '8080' into (host, port)."""
    raw = addr.strip()
    if ":" not in raw:
        return "0.0.0.0", int(raw)
    host, _, port_str = raw.rpartition(":")
    return (host or "0.0.0.0"), int(port_str)


def build_server(
    repo: Path,
    *,
    tracker: RepoTracker | None = None,
    webhook_secret: str | None = None,
    overlay: Path | str | None = None,
) -> MCPServer:
    atlas = Atlas(repo, tracker=tracker, overlay=overlay)
    atlas.refresh()
    mcp = MCPServer("atlas", instructions=(
        "Atlas is a map of this codebase. Call atlas_overview first to learn the "
        "modules, then atlas_search / atlas_symbol / atlas_dependents / atlas_module "
        "to find where things live before reading files. Atlas is a map, not the "
        "territory: it names files and lines, you read them."
    ))
    mcp._atlas = atlas  # type: ignore[attr-defined]

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(_request: Request) -> JSONResponse:
        return JSONResponse(atlas.health())

    @mcp.custom_route("/webhook", methods=["POST"])
    async def webhook(request: Request) -> JSONResponse:
        secret = webhook_secret if webhook_secret is not None else os.environ.get("ATLAS_WEBHOOK_SECRET")
        if not secret:
            return JSONResponse(
                {"error": "ATLAS_WEBHOOK_SECRET is not configured"},
                status_code=503,
            )
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > MAX_WEBHOOK_BYTES:
                    return JSONResponse({"error": "Webhook payload too large"}, status_code=413)
            except ValueError:
                return JSONResponse({"error": "Invalid Content-Length"}, status_code=400)

        chunks: list[bytes] = []
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > MAX_WEBHOOK_BYTES:
                return JSONResponse({"error": "Webhook payload too large"}, status_code=413)
            chunks.append(chunk)
        body = b"".join(chunks)
        sig = request.headers.get("X-Hub-Signature-256")
        if not verify_github_signature(body, sig, secret):
            return JSONResponse({"error": "Invalid webhook signature"}, status_code=401)

        try:
            content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
            if content_type == "application/x-www-form-urlencoded":
                form = parse_qs(body.decode("utf-8"), keep_blank_values=True)
                raw_payload = (form.get("payload") or [""])[0]
                payload = json.loads(raw_payload) if raw_payload else {}
            else:
                payload = json.loads(body.decode("utf-8")) if body else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            return JSONResponse({"error": "Invalid JSON payload"}, status_code=400)

        ref = payload.get("ref") if isinstance(payload, dict) else None
        if atlas.tracker is not None and isinstance(ref, str) and ref.startswith("refs/heads/"):
            pushed_branch = ref[len("refs/heads/"):]
            if pushed_branch != atlas.tracker.branch:
                return JSONResponse(
                    {"ok": True, "ignored": True, "reason": f"branch {pushed_branch} != {atlas.tracker.branch}"}
                )

        result = await anyio.to_thread.run_sync(atlas.sync)
        return JSONResponse({"ok": True, **result})

    @mcp.tool()
    def atlas_overview() -> str:
        """Repository overview: languages, size, top modules, and team notes.
        Call this first."""
        if atlas.tracker is None:
            atlas.refresh()
        with atlas.lock:
            s = atlas.store.stats()
            remote = atlas.store.get_meta("git_remote") or atlas.repo
            sha = (atlas.store.get_meta("git_sha") or "?")[:12]
            mods = atlas.store.modules()[:25]
        notes = atlas.notes
        stale = detect_stale_notes(atlas.repo, notes)
        stale_paths = {st.note.path for st in stale}
        cfg = atlas.config
        out = [
            f"Repo: {remote}",
            f"Commit: {sha}",
            f"{s['files']} files, {s['loc']:,} lines, {s['symbols']:,} symbols, {s['edges']:,} edges",
            "Languages: " + ", ".join(f"{k} ({v})" for k, v in s["languages"].items()),
            f"Open flags: {len(atlas.open_flags)}",
        ]
        if stale:
            out.append(f"Stale notes: {len(stale)}")
        if cfg.scopes:
            out.append("Scopes: " + ", ".join(cfg.scopes))
        out.extend(["", "Modules (by size):"])
        for m in mods:
            out.append(f"- {m['module']}: {m['files']} files, {m['loc']:,} loc, {m['symbols']} symbols")
        out.append(_fmt_notes(notes, stale_paths))
        return "\n".join(out)

    @mcp.tool()
    def atlas_search(query: str, limit: int = 15) -> str:
        """Search symbols (names, signatures, docstrings) and team notes.
        Use words from the issue or feature, e.g. 'session cookie expiry'."""
        with atlas.lock:
            rows = atlas.store.search(query, limit)
        out = [f"{len(rows)} symbol hits for '{query}':"]
        for r in rows:
            doc = f" — {r['doc'][:100]}" if r["doc"] else ""
            out.append(f"- {r['kind']} {r['qualname']}  {r['file']}:{r['line_start']}{doc}")
        out.append(_fmt_notes(notes_about(atlas.notes, *query.split())))
        return "\n".join(out)

    @mcp.tool()
    def atlas_symbol(name: str) -> str:
        """Where a symbol is defined, what it extends, what it calls, and how
        many places depend on it. Accepts short or dotted names."""
        with atlas.lock:
            rows = atlas.store.symbol(name)
            if not rows:
                return f"No definition named '{name}'. Try atlas_search."
            out = []
            for r in rows:
                out.append(f"{r['kind']} {r['qualname']}  {r['file']}:{r['line_start']}-{r['line_end']}")
                out.append(f"  {r['signature']}")
                if r["doc"]:
                    out.append(f"  doc: {r['doc'][:300]}")
                ext = atlas.store.db.execute(
                    "SELECT dst FROM edges WHERE src_symbol=? AND kind='extends'", (r["qualname"],)
                ).fetchall()
                if ext:
                    out.append("  extends: " + ", ".join(e["dst"] for e in ext))
                calls = atlas.store.db.execute(
                    "SELECT dst, COUNT(*) n FROM edges WHERE (src_symbol=? OR src_symbol LIKE ?)"
                    " AND kind='call' GROUP BY dst ORDER BY n DESC LIMIT 15",
                    (r["qualname"], r["qualname"] + ".%")
                ).fetchall()
                if calls:
                    out.append("  calls: " + ", ".join(c["dst"] for c in calls))
            deps = atlas.store.dependents(name, 200)
        out.append(f"Dependents: {len(deps)} sites (use atlas_dependents for the list)")
        out.append(_fmt_notes(notes_about(atlas.notes, name.split('.')[-1])))
        return "\n".join(out)

    @mcp.tool()
    def atlas_dependents(name: str, limit: int = 30) -> str:
        """Who calls, imports, or extends a symbol. Use before changing it."""
        with atlas.lock:
            rows = atlas.store.dependents(name, limit)
        if not rows:
            return f"Nothing in the index references '{name}'."
        out = [f"{len(rows)} dependents of '{name}':"]
        for r in rows:
            where = r["src_symbol"] or "(module level)"
            out.append(f"- {r['kind']} from {where}  {r['src_file']}:{r['line']}")
        return "\n".join(out)

    @mcp.tool()
    def atlas_module(path: str) -> str:
        """Files, main symbols, and imports under a directory or file path.
        Use a module name from atlas_overview."""
        with atlas.lock:
            files = atlas.store.files_under(path)
            if not files:
                return f"No indexed files under '{path}'."
            out = [f"{len(files)} files under {path}:"]
            for f in files[:60]:
                syms = atlas.store.file_symbols(f["path"])
                top = [s["name"] for s in syms if s["kind"] in ("class", "struct", "interface", "enum", "object")][:6]
                top += [s["name"] for s in syms if s["kind"] in ("function", "method")][:6 - len(top)]
                out.append(f"- {f['path']} ({f['loc']} loc, {f['syms']} syms) {', '.join(top)}")
            imports: dict[str, int] = {}
            for f in files:
                for i in atlas.store.file_imports(f["path"]):
                    imports[i] = imports.get(i, 0) + 1
        if imports:
            top_imp = sorted(imports.items(), key=lambda kv: -kv[1])[:15]
            out.append("Imports: " + ", ".join(k for k, _ in top_imp))
        out.append(_fmt_notes(notes_about(atlas.notes, path)))
        return "\n".join(out)

    @mcp.tool()
    def atlas_note(
        title: str,
        body: str,
        about: list[str],
        kind: str = "note",
        sources: list[str] | None = None,
    ) -> str:
        """Record a fact the code doesn't say (a convention, a gotcha, a
        deprecation). Saved to .atlas/notes/ (or the configured overlay) so
        the whole team sees it. `about` lists the files, modules or symbols
        it concerns."""
        rel = write_note(
            atlas.repo,
            title,
            body,
            about,
            kind=kind,
            sources=sources,
            verified_commit=atlas.indexed_sha,
            target_root=atlas.overlay,
        )
        return f"Saved {rel}. Commit it so others get it."

    @mcp.tool()
    def atlas_flag(kind: str, target: str, detail: str, ctx: Context | None = None) -> str:
        """Flag missing, wrong, or stale knowledge in the map, notes, or skills
        for a curator to fix. `kind` must be 'missing', 'wrong', or 'stale';
        `target` is a symbol, path, note, or skill; `detail` describes the gap."""
        rel, flag = write_flag(
            atlas.repo,
            kind,
            target,
            detail,
            commit=atlas.indexed_sha,
            agent=_client_name(ctx),
        )
        return f"Flagged [{flag.kind}] {flag.target} (id={flag.id}) in {rel}."

    return mcp


def build_http_app(
    repo: Path,
    *,
    tracker: RepoTracker | None = None,
    webhook_secret: str | None = None,
    host: str = "127.0.0.1",
    overlay: Path | str | None = None,
) -> tuple[Any, Atlas]:
    """Build the Starlette ASGI app exposing streamable HTTP MCP, /healthz, and /webhook."""
    mcp = build_server(repo, tracker=tracker, webhook_secret=webhook_secret, overlay=overlay)
    atlas: Atlas = mcp._atlas  # type: ignore[attr-defined]
    app = mcp.streamable_http_app(host=host)
    return app, atlas


def serve_http(
    repo: str | None = None,
    listen: str = ":8080",
    *,
    track: str | None = None,
    branch: str = "main",
    interval: float = 60.0,
    workdir: str | None = None,
    webhook_secret: str | None = None,
    overlay: Path | str | None = None,
) -> None:
    import uvicorn

    host, port = parse_listen_addr(listen)
    tracker: RepoTracker | None = None
    if track:
        wd = Path(workdir) if workdir else None
        tracker = RepoTracker(track, branch=branch, workdir=wd)
        repo_path = tracker.ensure_cloned()
    else:
        repo_path = Path(repo or os.environ.get("ATLAS_REPO") or ".")

    app, atlas = build_http_app(
        repo_path,
        tracker=tracker,
        webhook_secret=webhook_secret,
        host=host,
        overlay=overlay,
    )
    stop_event = tracker.start_polling(atlas, interval) if tracker is not None else None
    try:
        uvicorn.run(app, host=host, port=port)
    finally:
        if stop_event is not None:
            stop_event.set()


def main(
    repo: str | None = None,
    transport: str = "stdio",
    *,
    http: str | None = None,
    track: str | None = None,
    branch: str = "main",
    interval: float = 60.0,
    workdir: str | None = None,
    overlay: Path | str | None = None,
) -> None:
    if http:
        serve_http(
            repo,
            listen=http,
            track=track,
            branch=branch,
            interval=interval,
            workdir=workdir,
            overlay=overlay,
        )
        return

    if track:
        tracker = RepoTracker(track, branch=branch, workdir=Path(workdir) if workdir else None)
        path = tracker.ensure_cloned()
        mcp = build_server(path, tracker=tracker, overlay=overlay)
        stop_event = tracker.start_polling(mcp._atlas, interval)  # type: ignore[attr-defined]
        try:
            mcp.run(transport=transport)
        finally:
            stop_event.set()
        return

    path = Path(repo or os.environ.get("ATLAS_REPO") or ".")
    build_server(path, overlay=overlay).run(transport=transport)
