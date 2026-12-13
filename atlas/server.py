"""MCP server exposing the map (stdio and streamable HTTP with /healthz & /webhook).

Output is compact plain text for coding agents.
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

from .config import AtlasConfig, SPEC_VERSION, load_config, resolve_overlay, resolve_state_dir
from .context import decision_context
from .federation import (
    ALLOWED_PEER_TOOLS,
    DEFAULT_PEER_TIMEOUT,
    PeerResult,
    format_peer_results,
    query_peers,
    sanitize_peer_url,
)
from .flags import load_flags, write_flag
from .guardrails import Guardrail
from .indexer import index_repo
from .notes import detect_stale_notes, load_notes, notes_about, write_note
from .proof import is_test_file
from .store import Store, open_store
from .summaries import refresh_summaries
from .tracker import RepoTracker
from .vectors import hybrid_search_summaries

DB_REL = ".atlas/index.db"
MAX_WEBHOOK_BYTES = 1_048_576  # 1 MiB cap for webhook payloads
MAX_PEER_QUERY_BYTES = 65_536  # 64 KiB cap for peer query payloads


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
        state_dir: Path | str | None = None,
        endpoint_prefix: str = "",
        peer_timeout: float = DEFAULT_PEER_TIMEOUT,
        local_peer_resolver=None,
        auto_refresh_memory: bool | None = None,
    ):
        self.repo = repo.resolve()
        self.overlay = resolve_overlay(overlay)
        self.state_dir = resolve_state_dir(state_dir) or self.repo
        self.endpoint_prefix = endpoint_prefix.rstrip("/")
        self.peer_timeout = peer_timeout
        self.local_peer_resolver = local_peer_resolver
        self.store = open_store(self.state_dir, DB_REL)
        self.lock = threading.Lock()
        self.tracker = tracker
        self.last_indexed_at: str | None = None
        if auto_refresh_memory is None:
            self.auto_refresh_memory = (
                os.environ.get("ATLAS_AUTO_REFRESH_MEMORY", "").strip().lower() in ("1", "true", "yes")
            )
        else:
            self.auto_refresh_memory = auto_refresh_memory

    def refresh(self) -> dict:
        with self.lock:
            res = index_repo(self.repo, self.store, log=lambda *_: None)
            self.last_indexed_at = datetime.now(timezone.utc).isoformat()
            if self.auto_refresh_memory and (
                res.get("stale_summaries", 0) > 0 or res["indexed"] > 0 or res["removed"] > 0
            ):
                include_tests = any(
                    is_test_file(r["target"])
                    for r in self.store.list_summaries(level="file", limit=50000)
                )
                mem = refresh_summaries(
                    self.repo,
                    self.store,
                    self.config,
                    notes=self.notes,
                    include_tests=include_tests,
                    change_note="MR auto-sync",
                )
                res["memory_refreshed"] = mem["refreshed"]
                res["stale_summaries"] = mem["stale_remaining"]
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
        trust_repo_peers = (self.tracker is None) or (
            os.environ.get("ATLAS_ALLOW_REPO_PEERS", "").strip().lower() in ("1", "true", "yes")
        )
        return load_config(self.repo, overlay=self.overlay, trust_repo_peers=trust_repo_peers)

    @property
    def notes(self):
        return load_notes(self.repo, overlay=self.overlay)

    @property
    def stale_notes(self):
        return detect_stale_notes(self.repo, self.notes)

    @property
    def open_flags(self):
        return load_flags(self.state_dir, only_open=True)

    @property
    def repo_id(self) -> str:
        cfg = self.config
        if cfg.repo:
            return cfg.repo
        with self.lock:
            remote = self.store.get_meta("git_remote")
        if remote:
            return _sanitize_repo_url(remote)
        return self.repo.name

    def manifest(self, *, base_url: str | None = None) -> dict[str, Any]:
        with self.lock:
            sha = self.store.get_meta("git_sha")
            remote = self.store.get_meta("git_remote")
            mods = [m["module"] for m in self.store.modules()[:50]]
            req_count = self.store.requirement_count()
            edge_src = self.store.edge_sources()
            test_cmd = self.store.get_meta("test_command") or ""
        cfg = self.config
        notes = self.notes
        stale = detect_stale_notes(self.repo, notes)
        prefix = self.endpoint_prefix
        mcp_path = f"{prefix}/mcp" if prefix else "/mcp"
        peer_path = f"{prefix}/peer/query" if prefix else "/peer/query"
        if base_url:
            base = base_url.rstrip("/")
            endpoint = f"{base}{mcp_path}"
            peer_endpoint = f"{base}{peer_path}"
        else:
            endpoint = mcp_path
            peer_endpoint = peer_path
        return {
            "spec_version": SPEC_VERSION,
            "repo": self.repo_id,
            "repo_url": _sanitize_repo_url(remote) if remote else str(self.repo),
            "indexed_sha": sha,
            "modules": mods,
            "scopes": cfg.scopes,
            "note_count": len(notes),
            "stale_count": len(stale),
            "requirement_count": req_count,
            "wiring": "scip" if edge_src.get("scip", 0) > 0 else "treesitter",
            "test_command": cfg.test_command or test_cmd,
            "overlay": self.overlay is not None,
            "peers": [sanitize_peer_url(p) for p in cfg.peers],
            "endpoint": endpoint,
            "peer_query_endpoint": peer_endpoint,
        }

    def query_search(
        self,
        query: str,
        limit: int = 15,
        *,
        visited: set[str] | None = None,
        hops: int = 0,
        unavailable_out: list[str] | None = None,
    ) -> tuple[bool, str]:
        with self.lock:
            rows = self.store.search(query, limit)
        notes = notes_about(self.notes, *query.split())
        if rows or notes:
            out = [f"{len(rows)} symbol hits for '{query}':"]
            for r in rows:
                doc = f" — {r['doc'][:100]}" if r["doc"] else ""
                out.append(f"- {r['kind']} {r['qualname']}  {r['file']}:{r['line_start']}{doc}")
            out.append(_fmt_notes(notes))
            return True, "\n".join(out)

        outcome = query_peers(
            self.config.peers,
            "atlas_search",
            {"query": query, "limit": limit},
            self_id=self.repo_id,
            visited=visited,
            hops=hops,
            timeout=self.peer_timeout,
            local_resolver=self.local_peer_resolver,
        )
        if unavailable_out is not None and outcome.unavailable:
            unavailable_out.extend(outcome.unavailable)
        if outcome.hits or outcome.unavailable:
            peer_text = format_peer_results(outcome)
            return bool(outcome.hits), f"0 local symbol hits for '{query}'.\n\n{peer_text}"
        return False, f"0 symbol hits for '{query}':\n"

    def query_symbol(
        self,
        name: str,
        *,
        visited: set[str] | None = None,
        hops: int = 0,
        unavailable_out: list[str] | None = None,
    ) -> tuple[bool, str]:
        with self.lock:
            rows = self.store.symbol(name)
            if rows:
                out = []
                for r in rows:
                    out.append(f"{r['kind']} {r['qualname']}  {r['file']}:{r['line_start']}-{r['line_end']}")
                    out.append(f"  {r['signature']}")
                    if r["doc"]:
                        out.append(f"  doc: {r['doc'][:300]}")
                    ext = self.store.db.execute(
                        "SELECT dst FROM edges WHERE src_symbol=? AND kind='extends'", (r["qualname"],)
                    ).fetchall()
                    if ext:
                        out.append("  extends: " + ", ".join(e["dst"] for e in ext))
                    calls = self.store.db.execute(
                        "SELECT dst, COUNT(*) n FROM edges WHERE (src_symbol=? OR src_symbol LIKE ?)"
                        " AND kind='call' GROUP BY dst ORDER BY n DESC LIMIT 15",
                        (r["qualname"], r["qualname"] + ".%"),
                    ).fetchall()
                    if calls:
                        out.append("  calls: " + ", ".join(c["dst"] for c in calls))
                t_files = [r["file"] for r in rows]
                t_quals = [r["qualname"] for r in rows]
                deps = self.store.dependents(
                    name, 200, target_files=t_files, target_qualnames=t_quals
                )
                is_scip = bool(deps) and deps[0]["source"] == "scip"
                tag = " [SCIP-exact]" if is_scip else ""
                out.append(f"Dependents: {len(deps)} sites{tag} (use atlas_dependents for the list)")

                tests = self.store.tests_for_symbol(qualnames=t_quals, files=t_files, limit=6)
                if tests:
                    test_cmd = self.config.test_command or (self.store.get_meta("test_command") or "")
                    t_list = ", ".join(t["test_file"] for t in tests)
                    cmd_hint = f"  ({test_cmd})" if test_cmd else ""
                    out.append(f"Tests: {t_list}{cmd_hint}")

                cochange_seen: dict[str, int] = {}
                for fp in dict.fromkeys(t_files):
                    for cc in self.store.cochange_for_file(fp, limit=5):
                        partner = cc["partner"]
                        if partner not in t_files:
                            cochange_seen[partner] = max(cochange_seen.get(partner, 0), cc["shared_commits"])
                if cochange_seen:
                    top_cc = sorted(cochange_seen.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
                    out.append(
                        "Co-change: " + ", ".join(f"{p} ({n})" for p, n in top_cc)
                    )

                linked_reqs = self.store.requirements_for_symbol(
                    name,
                    qualnames=t_quals,
                    files=t_files,
                )
                if linked_reqs:
                    out.append(_fmt_linked_requirements(linked_reqs))
                out.append(_fmt_notes(notes_about(self.notes, name.split(".")[-1])))
                return True, "\n".join(out)

        outcome = query_peers(
            self.config.peers,
            "atlas_symbol",
            {"name": name},
            self_id=self.repo_id,
            visited=visited,
            hops=hops,
            timeout=self.peer_timeout,
            local_resolver=self.local_peer_resolver,
        )
        if unavailable_out is not None and outcome.unavailable:
            unavailable_out.extend(outcome.unavailable)
        if outcome.hits or outcome.unavailable:
            peer_text = format_peer_results(outcome)
            return bool(outcome.hits), peer_text
        return False, f"No definition named '{name}'. Try atlas_search."

    def query_dependents(
        self,
        name: str,
        limit: int = 30,
        *,
        visited: set[str] | None = None,
        hops: int = 0,
        unavailable_out: list[str] | None = None,
    ) -> tuple[bool, str]:
        with self.lock:
            sym_rows = self.store.symbol(name)
            rows = self.store.dependents(
                name,
                limit,
                target_files=[r["file"] for r in sym_rows],
                target_qualnames=[r["qualname"] for r in sym_rows],
            )
        if rows:
            is_scip = rows[0]["source"] == "scip"
            tag = " (SCIP-exact)" if is_scip else ""
            out = [f"{len(rows)} dependents of '{name}'{tag}:"]
            for r in rows:
                where = r["src_symbol"] or "(module level)"
                out.append(f"- {r['kind']} from {where}  {r['src_file']}:{r['line']}")
            return True, "\n".join(out)

        outcome = query_peers(
            self.config.peers,
            "atlas_dependents",
            {"name": name, "limit": limit},
            self_id=self.repo_id,
            visited=visited,
            hops=hops,
            timeout=self.peer_timeout,
            local_resolver=self.local_peer_resolver,
        )
        if unavailable_out is not None and outcome.unavailable:
            unavailable_out.extend(outcome.unavailable)
        if outcome.hits or outcome.unavailable:
            peer_text = format_peer_results(outcome)
            return bool(outcome.hits), peer_text
        return False, f"Nothing in the index references '{name}'."

    def query_requirement(self, query: str, limit: int = 10) -> tuple[bool, str]:
        with self.lock:
            total = self.store.requirement_count()
            if total == 0:
                return (
                    False,
                    "No requirements synced for this repository. "
                    "Run 'atlas requirements sync' to link issues to code.",
                )
            rows = self.store.search_requirements(query, limit=limit)
            if not rows:
                return False, f"No requirements matching '{query}'."
            details = [self.store.requirement_details(r["id"]) for r in rows]

        header = (
            f"{len(details)} requirement(s) matching '{query}':"
            if query.strip()
            else f"{len(details)} requirement(s):"
        )
        out = [header]
        for d in details:
            req = d["requirement"]
            labels = []
            try:
                labels = json.loads(req["labels"] or "[]")
            except json.JSONDecodeError:
                labels = []
            label_str = f" [{', '.join(labels)}]" if labels else ""
            out.append(
                f"- [{req['status']}] {req['provider']}#{req['external_id']}: "
                f"{req['title']} ({req['state']}){label_str}"
            )
            if req["url"]:
                out.append(f"  url: {req['url']}")
            if d["modules"]:
                out.append("  modules: " + ", ".join(d["modules"][:10]))
            if d["prs"]:
                pr_str = ", ".join(
                    f"#{p['pr_number']} ({p['state'] or 'linked'})" for p in d["prs"][:8]
                )
                out.append(f"  prs: {pr_str}")
            if d["files"]:
                out.append("  files: " + ", ".join(d["files"][:15]))
            if d["symbols"]:
                out.append("  symbols: " + ", ".join(d["symbols"][:15]))
            body = " ".join((req["body"] or "").split())
            if body:
                out.append(f"  summary: {body[:240]}")
        return True, "\n".join(out)

    def handle_peer_query(
        self,
        tool: str,
        args: dict[str, Any],
        *,
        visited: set[str] | None = None,
        hops: int = 1,
    ) -> PeerResult:
        unavail: list[str] = []
        if tool == "atlas_symbol":
            name = str(args.get("name") or "").strip()
            if not name:
                return PeerResult(repo=self.repo_id, peer_url="", found=False, text="")
            found, text = self.query_symbol(name, visited=visited, hops=hops, unavailable_out=unavail)
            return PeerResult(repo=self.repo_id, peer_url="", found=found, text=text if found else "", unavailable=unavail)
        if tool == "atlas_search":
            query = str(args.get("query") or "").strip()
            limit = int(args.get("limit") or 15)
            if not query:
                return PeerResult(repo=self.repo_id, peer_url="", found=False, text="")
            found, text = self.query_search(query, limit=limit, visited=visited, hops=hops, unavailable_out=unavail)
            return PeerResult(repo=self.repo_id, peer_url="", found=found, text=text if found else "", unavailable=unavail)
        if tool == "atlas_dependents":
            name = str(args.get("name") or "").strip()
            limit = int(args.get("limit") or 30)
            if not name:
                return PeerResult(repo=self.repo_id, peer_url="", found=False, text="")
            found, text = self.query_dependents(name, limit=limit, visited=visited, hops=hops, unavailable_out=unavail)
            return PeerResult(repo=self.repo_id, peer_url="", found=found, text=text if found else "", unavailable=unavail)
        return PeerResult(repo=self.repo_id, peer_url="", found=False, error=f"Unsupported peer tool: {tool}")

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


def _fmt_linked_requirements(reqs) -> str:
    if not reqs:
        return ""
    out = ["", "Linked requirements:"]
    for r in reqs:
        out.append(f"- [{r['status']}] {r['provider']}#{r['external_id']}: {r['title']} ({r['state']})")
    return "\n".join(out)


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
    state_dir: Path | str | None = None,
    endpoint_prefix: str = "",
    peer_timeout: float = DEFAULT_PEER_TIMEOUT,
    local_peer_resolver=None,
) -> MCPServer:
    atlas = Atlas(
        repo,
        tracker=tracker,
        overlay=overlay,
        state_dir=state_dir,
        endpoint_prefix=endpoint_prefix,
        peer_timeout=peer_timeout,
        local_peer_resolver=local_peer_resolver,
    )
    atlas.refresh()
    mcp = MCPServer("atlas", instructions=(
        "Atlas is a map of this codebase. Call atlas_overview first to learn the "
        "modules. Use atlas_context before editing; follow MUST rules, apply PREFER "
        "when compatible and propose improvements via atlas_propose. Atlas is a map, not the "
        "territory: it names files and lines, you read them."
    ))
    mcp._atlas = atlas  # type: ignore[attr-defined]

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(_request: Request) -> JSONResponse:
        return JSONResponse(atlas.health())

    @mcp.custom_route("/manifest", methods=["GET"])
    async def manifest(request: Request) -> JSONResponse:
        base = str(request.base_url).rstrip("/")
        if atlas.endpoint_prefix and base.endswith(atlas.endpoint_prefix):
            base = base[: -len(atlas.endpoint_prefix)].rstrip("/")
        return JSONResponse(atlas.manifest(base_url=base))

    @mcp.custom_route("/peer/query", methods=["POST"])
    async def peer_query(request: Request) -> JSONResponse:
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > MAX_PEER_QUERY_BYTES:
                    return JSONResponse({"error": "Peer query payload too large"}, status_code=413)
            except ValueError:
                return JSONResponse({"error": "Invalid Content-Length"}, status_code=400)

        chunks: list[bytes] = []
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > MAX_PEER_QUERY_BYTES:
                return JSONResponse({"error": "Peer query payload too large"}, status_code=413)
            chunks.append(chunk)
        try:
            payload = json.loads(b"".join(chunks).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return JSONResponse({"error": "Invalid JSON payload"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"error": "Peer query must be a JSON object"}, status_code=400)

        tool = str(payload.get("tool") or "").strip()
        if tool not in ALLOWED_PEER_TOOLS:
            return JSONResponse({"error": f"Unsupported peer tool: {tool!r}"}, status_code=400)
        args = payload.get("args")
        if not isinstance(args, dict):
            return JSONResponse({"error": "args must be a JSON object"}, status_code=400)
        raw_visited = payload.get("visited") or []
        visited = {str(v) for v in raw_visited if isinstance(v, str)} if isinstance(raw_visited, list) else set()
        try:
            hops = max(1, int(payload.get("hops") or 1))
        except (TypeError, ValueError):
            hops = 1

        res = await anyio.to_thread.run_sync(
            lambda: atlas.handle_peer_query(tool, args, visited=visited, hops=hops)
        )
        return JSONResponse(
            {
                "repo": res.repo,
                "found": res.found,
                "text": res.text,
                "unavailable": res.unavailable,
            }
        )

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
            req_stats = atlas.store.requirement_stats()
            edge_src = atlas.store.edge_sources()
            test_cmd = atlas.store.get_meta("test_command") or ""
            hot = atlas.store.hot_files(limit=5)
            inv = atlas.store.inventory_stats()
            sum_stats = atlas.store.summary_stats()
            repo_sum = atlas.store.get_summary("repo", "repo")
        notes = atlas.notes
        stale = detect_stale_notes(atlas.repo, notes)
        stale_paths = {st.note.path for st in stale}
        cfg = atlas.config
        scip_n = edge_src.get("scip", 0)
        ts_n = edge_src.get("treesitter", 0)
        wiring_str = f"SCIP ({scip_n:,}) + tree-sitter ({ts_n:,})" if scip_n > 0 else "tree-sitter"
        out = [
            f"Repo: {remote}",
            f"Commit: {sha}",
            f"{s['files']} files, {s['loc']:,} lines, {s['symbols']:,} symbols, {s['edges']:,} edges",
            "Languages: " + ", ".join(f"{k} ({v})" for k, v in s["languages"].items()),
            f"Wiring: {wiring_str}",
            f"Open flags: {len(atlas.open_flags)}",
        ]
        if inv["total"] > 0:
            out.append(
                f"Inventory: {inv['total']} tracked ({inv['indexed']} indexed, "
                f"{inv['unindexed']} non-code, {inv['error']} errors)"
            )
        if sum_stats["total"] > 0:
            out.append(
                f"Memory summaries: {sum_stats['total']} "
                f"({sum_stats['current']} current, {sum_stats['stale']} stale)"
            )
        if repo_sum is not None:
            vsha = (repo_sum["verified_commit"] or "?")[:12]
            badge = f"[STALE; verified {vsha}] " if repo_sum["status"] == "stale" else ""
            out.append(f"Summary: {badge}{repo_sum['summary']}")
        effective_test_cmd = cfg.test_command or test_cmd
        if effective_test_cmd:
            out.append(f"Test command: {effective_test_cmd}")
        if stale:
            out.append(f"Stale notes: {len(stale)}")
        if cfg.scopes:
            out.append("Scopes: " + ", ".join(cfg.scopes))
        if cfg.peers:
            out.append(f"Peers: {len(cfg.peers)}")
        if req_stats["total"] > 0:
            out.append(
                f"Requirements: {req_stats['total']} "
                f"({req_stats['implemented']} implemented, "
                f"{req_stats['in_progress']} in_progress, "
                f"{req_stats['unimplemented']} unimplemented)"
            )
        out.extend(["", "Modules (by size):"])
        for m in mods:
            out.append(f"- {m['module']}: {m['files']} files, {m['loc']:,} loc, {m['symbols']} symbols")
        if hot:
            out.extend(["", "Hot files (recent churn):"])
            for h in hot:
                out.append(f"- {h['path']} ({h['commits']} commits, last {h['last_date'] or h['last_commit']})")
        if req_stats["total"] > 0 and req_stats["by_module"]:
            out.extend(["", "Requirements by module:"])
            for m in req_stats["by_module"][:10]:
                out.append(
                    f"- {m['module']}: {m['implemented']} implemented, "
                    f"{m['in_progress']} in_progress, {m['unimplemented']} unimplemented"
                )
        out.append(_fmt_notes(notes, stale_paths))
        return "\n".join(out)

    @mcp.tool()
    def atlas_context(target: str) -> str:
        """Before editing: scoped rules, wiring, tests, history, notes and requirements.
        Use a symbol, file::qualname, file, directory or configured scope."""
        with atlas.lock:
            return decision_context(atlas.repo, atlas.store, atlas.config, atlas.notes, atlas.overlay, target)

    @mcp.tool()
    def atlas_memory(
        level: str = "",
        target: str = "",
        query: str = "",
        limit: int = 10,
    ) -> str:
        """Navigate or search the 4-level codebase memory (repo -> feature -> file -> symbol).
        Always reports staleness and last verified commit rather than presenting stale memory as current."""
        with atlas.lock:
            if query.strip():
                rows = hybrid_search_summaries(
                    atlas.store,
                    query.strip(),
                    level=level.strip(),
                    limit=limit,
                )
                if not rows:
                    return f"No memory summaries matching '{query.strip()}'."
                lines = [f"Memory matches for '{query.strip()}':"]
                for r in rows:
                    vsha = (r["verified_commit"] or "?")[:12]
                    tag = f"STALE (verified {vsha})" if r["status"] == "stale" else f"current ({vsha})"
                    via = "+".join(r.get("match_sources") or ["fts"])
                    lines.append(f"- [{r['level']}] {r['target']} [{tag}; {via}]: {r['summary'][:220]}")
                return "\n".join(lines)

            if target.strip():
                tgt = target.strip()
                lvl = level.strip()
                row = None
                if lvl:
                    row = atlas.store.get_summary(lvl, tgt)
                else:
                    for cand_lvl, cand_tgt in (
                        ("repo", tgt),
                        ("feature", tgt if tgt.startswith("feature:") else f"feature:{tgt}"),
                        ("file", tgt),
                        ("symbol", tgt),
                    ):
                        row = atlas.store.get_summary(cand_lvl, cand_tgt)
                        if row is not None:
                            break
                if row is None:
                    return f"No memory summary found for '{tgt}'. Run `atlas memory refresh` to populate."
                vsha = (row["verified_commit"] or "?")[:12]
                status_line = (
                    f"STALE (verified {vsha}; {row['stale_reason']})"
                    if row["status"] == "stale"
                    else f"current (verified {vsha})"
                )
                lines = [
                    f"[{row['level']}] {row['target']} — {row['title']}",
                    f"Status: {status_line}",
                    f"Summary: {row['summary']}",
                ]
                if row["unknowns"]:
                    lines.append(f"Unknowns: {row['unknowns']}")
                parents = atlas.store.summary_parents(row["level"], row["target"])
                if parents:
                    lines.append(
                        "Parents: " + ", ".join(f"{p['parent_level']}:{p['parent_target']}" for p in parents[:8])
                    )
                children = atlas.store.summary_children(row["level"], row["target"])
                if children:
                    lines.append(
                        "Children: " + ", ".join(f"{c['child_level']}:{c['child_target']}" for c in children[:12])
                    )
                hist = atlas.store.summary_history(row["level"], row["target"], limit=4)
                if hist:
                    lines.append("History:")
                    for h in hist:
                        csha = (h["commit_sha"] or "?")[:12]
                        note = f" ({h['change_note']})" if h["change_note"] else ""
                        lines.append(f"- {h['recorded_at']} @ {csha}{note}: {h['summary'][:140]}")
                return "\n".join(lines)

            if level.strip():
                rows = atlas.store.list_summaries(level=level.strip(), limit=limit)
                if not rows:
                    return f"No '{level.strip()}' summaries stored. Run `atlas memory refresh`."
                lines = [f"Memory summaries ({level.strip()}):"]
                for r in rows:
                    vsha = (r["verified_commit"] or "?")[:12]
                    tag = f"STALE@{vsha}" if r["status"] == "stale" else f"current@{vsha}"
                    lines.append(f"- {r['target']} [{tag}]: {r['summary'][:200]}")
                return "\n".join(lines)

            # Default top-down view: repo + features.
            stats = atlas.store.summary_stats()
            if stats["total"] == 0:
                return "No hierarchical memory summaries yet. Run `atlas memory refresh` to build them."
            lines = [
                f"Hierarchical memory: {stats['total']} summaries "
                f"({stats['current']} current, {stats['stale']} stale)"
            ]
            repo_row = atlas.store.get_summary("repo", "repo")
            if repo_row is not None:
                vsha = (repo_row["verified_commit"] or "?")[:12]
                badge = f"[STALE@{vsha}] " if repo_row["status"] == "stale" else ""
                lines.append(f"Repo: {badge}{repo_row['summary']}")
            feats = atlas.store.list_summaries(level="feature", limit=limit)
            if feats:
                lines.append("Features:")
                for f in feats:
                    vsha = (f["verified_commit"] or "?")[:12]
                    badge = f"[STALE@{vsha}] " if f["status"] == "stale" else ""
                    lines.append(f"- {f['target']}: {badge}{f['summary'][:180]}")
            return "\n".join(lines)

    @mcp.tool()
    def atlas_search(query: str, limit: int = 15) -> str:
        """Search symbols (names, signatures, docstrings) and team notes.
        Use words from the issue or feature, e.g. 'session cookie expiry'."""
        _, text = atlas.query_search(query, limit=limit)
        return text

    @mcp.tool()
    def atlas_symbol(name: str) -> str:
        """Where a symbol is defined, what it extends, what it calls, and how
        many places depend on it. Accepts short or dotted names."""
        _, text = atlas.query_symbol(name)
        return text

    @mcp.tool()
    def atlas_dependents(name: str, limit: int = 30) -> str:
        """Who calls, imports, or extends a symbol. Use before changing it."""
        _, text = atlas.query_dependents(name, limit=limit)
        return text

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
            mod_reqs = atlas.store.requirements_for_module(path)
            mod_tests = atlas.store.tests_for_module(path, limit=8)
            mod_hot = atlas.store.hot_files(path, limit=5)
            mod_cc = atlas.store.cochange_neighbors_for_module(path, limit=5)
            test_cmd = atlas.store.get_meta("test_command") or ""
        if imports:
            top_imp = sorted(imports.items(), key=lambda kv: -kv[1])[:15]
            out.append("Imports: " + ", ".join(k for k, _ in top_imp))
        if mod_tests:
            effective_test_cmd = atlas.config.test_command or test_cmd
            cmd_hint = f"  ({effective_test_cmd})" if effective_test_cmd else ""
            out.append("Tests: " + ", ".join(t["test_file"] for t in mod_tests) + cmd_hint)
        if mod_hot:
            out.append("Hot files: " + ", ".join(f"{h['path']} ({h['commits']})" for h in mod_hot))
        if mod_cc:
            out.append(
                "Co-change neighbors: "
                + ", ".join(f"{c['partner']} ({c['shared_commits']})" for c in mod_cc)
            )
        if mod_reqs:
            out.append(_fmt_linked_requirements(mod_reqs))
        out.append(_fmt_notes(notes_about(atlas.notes, path)))
        return "\n".join(out)

    @mcp.tool()
    def atlas_requirement(query: str = "", limit: int = 10) -> str:
        """Look up synced requirements/issues by ID, keywords, or module/file/symbol
        to see implementation status, owning modules, linked PRs, files, and symbols."""
        _, text = atlas.query_requirement(query, limit=limit)
        return text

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
    def atlas_propose(
        scope: str, prefer: str, avoid: str, rationale: str, evidence: str,
        severity: str = "prefer", ctx: Context | None = None,
    ) -> str:
        """Propose a better option with a source (file:line or PR). Never changes active rules."""
        rule = Guardrail(scope, prefer, avoid, rationale, (evidence,), severity)
        _, flag = write_flag(
            atlas.state_dir, "preference", rule.scope,
            json.dumps({"prefer": prefer, "avoid": avoid, "rationale": rationale,
                        "severity": severity, "evidence": evidence}, ensure_ascii=False),
            commit=atlas.indexed_sha, agent=_client_name(ctx),
        )
        return f"Proposed {flag.id} for maintainer review. Active guardrails are unchanged."

    @mcp.tool()
    def atlas_flag(kind: str, target: str, detail: str, ctx: Context | None = None) -> str:
        """Flag missing, wrong, or stale knowledge in the map, notes, or skills
        for a curator to fix. `kind` must be 'missing', 'wrong', or 'stale';
        `target` is a symbol, path, note, or skill; `detail` describes the gap."""
        if kind.strip().lower() == "preference":
            raise ValueError("Use atlas_propose for preferences.")
        rel, flag = write_flag(
            atlas.state_dir,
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
    state_dir: Path | str | None = None,
    endpoint_prefix: str = "",
    peer_timeout: float = DEFAULT_PEER_TIMEOUT,
    local_peer_resolver=None,
) -> tuple[Any, Atlas]:
    """Build the Starlette ASGI app exposing streamable HTTP MCP, /healthz, /manifest, /peer/query, and /webhook."""
    mcp = build_server(
        repo,
        tracker=tracker,
        webhook_secret=webhook_secret,
        overlay=overlay,
        state_dir=state_dir,
        endpoint_prefix=endpoint_prefix,
        peer_timeout=peer_timeout,
        local_peer_resolver=local_peer_resolver,
    )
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
    state_dir: Path | str | None = None,
    repos_config: Path | str | None = None,
) -> None:
    import uvicorn

    host, port = parse_listen_addr(listen)
    if repos_config is not None:
        from .hub import build_hub_app, load_hub_config

        specs = load_hub_config(Path(repos_config))
        app, mounted = build_hub_app(
            specs,
            host=host,
            webhook_secret=webhook_secret,
            state_root=Path(state_dir) if state_dir else None,
        )
        stop_events = [
            m.tracker.start_polling(m.atlas, interval)
            for m in mounted.values()
            if m.tracker is not None
        ]
        try:
            uvicorn.run(app, host=host, port=port)
        finally:
            for ev in stop_events:
                ev.set()
        return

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
        state_dir=state_dir,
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
    state_dir: Path | str | None = None,
    repos_config: Path | str | None = None,
) -> None:
    if http or repos_config is not None:
        serve_http(
            repo,
            listen=http or ":8080",
            track=track,
            branch=branch,
            interval=interval,
            workdir=workdir,
            overlay=overlay,
            state_dir=state_dir,
            repos_config=repos_config,
        )
        return

    if track:
        tracker = RepoTracker(track, branch=branch, workdir=Path(workdir) if workdir else None)
        path = tracker.ensure_cloned()
        mcp = build_server(path, tracker=tracker, overlay=overlay, state_dir=state_dir)
        stop_event = tracker.start_polling(mcp._atlas, interval)  # type: ignore[attr-defined]
        try:
            mcp.run(transport=transport)
        finally:
            stop_event.set()
        return

    path = Path(repo or os.environ.get("ATLAS_REPO") or ".")
    build_server(path, overlay=overlay, state_dir=state_dir).run(transport=transport)
