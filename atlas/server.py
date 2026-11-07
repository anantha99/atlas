"""MCP server exposing the map.

Five read tools and one write tool. Output is compact plain text, because
the target consumers are cheap models that read prose better than JSON.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from .indexer import index_repo
from .notes import load_notes, notes_about, write_note
from .store import Store, open_store

DB_REL = ".atlas/index.db"


class Atlas:
    def __init__(self, repo: Path):
        self.repo = repo.resolve()
        self.store = open_store(self.repo, DB_REL)
        self.lock = threading.Lock()

    def refresh(self) -> dict:
        with self.lock:
            return index_repo(self.repo, self.store, log=lambda *_: None)

    @property
    def notes(self):
        return load_notes(self.repo)


def _fmt_notes(notes) -> str:
    if not notes:
        return ""
    out = ["", "Team notes:"]
    for n in notes:
        out.append(f"- [{n.title}] ({n.path}) {n.body[:300]}")
    return "\n".join(out)


def build_server(repo: Path) -> MCPServer:
    atlas = Atlas(repo)
    atlas.refresh()
    mcp = MCPServer("atlas", instructions=(
        "Atlas is a map of this codebase. Call atlas_overview first to learn the "
        "modules, then atlas_search / atlas_symbol / atlas_dependents / atlas_module "
        "to find where things live before reading files. Atlas is a map, not the "
        "territory: it names files and lines, you read them."
    ))

    @mcp.tool()
    def atlas_overview() -> str:
        """Repository overview: languages, size, top modules, and team notes.
        Call this first."""
        atlas.refresh()
        s = atlas.store.stats()
        out = [
            f"Repo: {atlas.store.get_meta('git_remote') or atlas.repo}",
            f"Commit: {(atlas.store.get_meta('git_sha') or '?')[:12]}",
            f"{s['files']} files, {s['loc']:,} lines, {s['symbols']:,} symbols, {s['edges']:,} edges",
            "Languages: " + ", ".join(f"{k} ({v})" for k, v in s["languages"].items()),
            "",
            "Modules (by size):",
        ]
        for m in atlas.store.modules()[:25]:
            out.append(f"- {m['module']}: {m['files']} files, {m['loc']:,} loc, {m['symbols']} symbols")
        out.append(_fmt_notes(atlas.notes))
        return "\n".join(out)

    @mcp.tool()
    def atlas_search(query: str, limit: int = 15) -> str:
        """Search symbols (names, signatures, docstrings) and team notes.
        Use words from the issue or feature, e.g. 'session cookie expiry'."""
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
    def atlas_note(title: str, body: str, about: list[str]) -> str:
        """Record a fact the code doesn't say (a convention, a gotcha, a
        deprecation). Saved to .atlas/notes/ in the repo so the whole team
        sees it. `about` lists the files, modules or symbols it concerns."""
        rel = write_note(atlas.repo, title, body, about)
        return f"Saved {rel}. Commit it so others get it."

    return mcp


def main(repo: str | None = None, transport: str = "stdio") -> None:
    path = Path(repo or os.environ.get("ATLAS_REPO") or ".")
    build_server(path).run(transport=transport)
