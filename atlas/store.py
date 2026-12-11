"""SQLite store for the codebase map.

Language-neutral schema: files, symbols, edges, notes. Anything a language
doesn't have simply leaves a column empty.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY,
    lang TEXT,
    hash TEXT NOT NULL,
    loc INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS symbols (
    id INTEGER PRIMARY KEY,
    file TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
    name TEXT NOT NULL,
    qualname TEXT NOT NULL,
    kind TEXT NOT NULL,
    line_start INTEGER NOT NULL,
    line_end INTEGER NOT NULL,
    signature TEXT,
    doc TEXT
);
CREATE INDEX IF NOT EXISTS symbols_name ON symbols(name);
CREATE INDEX IF NOT EXISTS symbols_file ON symbols(file);
CREATE TABLE IF NOT EXISTS edges (
    src_file TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
    src_symbol TEXT,
    dst TEXT NOT NULL,
    kind TEXT NOT NULL,
    line INTEGER
);
CREATE INDEX IF NOT EXISTS edges_dst ON edges(dst);
CREATE INDEX IF NOT EXISTS edges_src ON edges(src_file);
CREATE VIRTUAL TABLE IF NOT EXISTS symbols_fts USING fts5(
    name, qualname, signature, doc, file UNINDEXED, kind UNINDEXED,
    content='symbols', content_rowid='id', tokenize='unicode61'
);
CREATE TRIGGER IF NOT EXISTS symbols_ai AFTER INSERT ON symbols BEGIN
    INSERT INTO symbols_fts(rowid, name, qualname, signature, doc, file, kind)
    VALUES (new.id, new.name, new.qualname, new.signature, new.doc, new.file, new.kind);
END;
CREATE TRIGGER IF NOT EXISTS symbols_ad AFTER DELETE ON symbols BEGIN
    INSERT INTO symbols_fts(symbols_fts, rowid, name, qualname, signature, doc, file, kind)
    VALUES ('delete', old.id, old.name, old.qualname, old.signature, old.doc, old.file, old.kind);
END;
CREATE TABLE IF NOT EXISTS requirements (
    id INTEGER PRIMARY KEY,
    key TEXT NOT NULL UNIQUE,
    provider TEXT NOT NULL,
    external_id TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL,
    status TEXT NOT NULL,
    labels TEXT NOT NULL DEFAULT '[]',
    url TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS requirements_provider ON requirements(provider);
CREATE INDEX IF NOT EXISTS requirements_status ON requirements(status);
CREATE INDEX IF NOT EXISTS requirements_external_id ON requirements(external_id);
CREATE TABLE IF NOT EXISTS requirement_prs (
    requirement_id INTEGER NOT NULL REFERENCES requirements(id) ON DELETE CASCADE,
    pr_number TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT '',
    merge_commit TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (requirement_id, pr_number)
);
CREATE TABLE IF NOT EXISTS requirement_links (
    requirement_id INTEGER NOT NULL REFERENCES requirements(id) ON DELETE CASCADE,
    module TEXT NOT NULL DEFAULT '',
    file_path TEXT NOT NULL DEFAULT '',
    symbol_qualname TEXT NOT NULL DEFAULT '',
    pr_number TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS requirement_links_req ON requirement_links(requirement_id);
CREATE INDEX IF NOT EXISTS requirement_links_module ON requirement_links(module);
CREATE INDEX IF NOT EXISTS requirement_links_file ON requirement_links(file_path);
CREATE INDEX IF NOT EXISTS requirement_links_symbol ON requirement_links(symbol_qualname);
CREATE VIRTUAL TABLE IF NOT EXISTS requirements_fts USING fts5(
    external_id, title, body, labels,
    content='requirements', content_rowid='id', tokenize='unicode61'
);
CREATE TRIGGER IF NOT EXISTS requirements_ai AFTER INSERT ON requirements BEGIN
    INSERT INTO requirements_fts(rowid, external_id, title, body, labels)
    VALUES (new.id, new.external_id, new.title, new.body, new.labels);
END;
CREATE TRIGGER IF NOT EXISTS requirements_ad AFTER DELETE ON requirements BEGIN
    INSERT INTO requirements_fts(requirements_fts, rowid, external_id, title, body, labels)
    VALUES ('delete', old.id, old.external_id, old.title, old.body, old.labels);
END;
CREATE TRIGGER IF NOT EXISTS requirements_au AFTER UPDATE ON requirements BEGIN
    INSERT INTO requirements_fts(requirements_fts, rowid, external_id, title, body, labels)
    VALUES ('delete', old.id, old.external_id, old.title, old.body, old.labels);
    INSERT INTO requirements_fts(rowid, external_id, title, body, labels)
    VALUES (new.id, new.external_id, new.title, new.body, new.labels);
END;
"""


@dataclass
class Symbol:
    name: str
    qualname: str
    kind: str
    line_start: int
    line_end: int
    signature: str = ""
    doc: str = ""


@dataclass
class Edge:
    src_symbol: str | None
    dst: str
    kind: str  # "import" | "call" | "extends"
    line: int


@dataclass
class FileRecord:
    path: str
    lang: str
    hash: str
    loc: int
    symbols: list[Symbol] = field(default_factory=list)
    edges: list[Edge] = field(default_factory=list)


@dataclass
class RequirementPR:
    pr_number: str
    title: str = ""
    state: str = ""
    merge_commit: str = ""
    url: str = ""


@dataclass
class RequirementLink:
    module: str = ""
    file_path: str = ""
    symbol_qualname: str = ""
    pr_number: str = ""


@dataclass
class RequirementRecord:
    provider: str
    external_id: str
    title: str
    body: str = ""
    state: str = "open"
    status: str = "unimplemented"
    labels: list[str] = field(default_factory=list)
    url: str = ""
    updated_at: str = ""
    prs: list[RequirementPR] = field(default_factory=list)
    links: list[RequirementLink] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.provider}:{self.external_id}"


def open_store(repo: Path, db_rel: str = ".atlas/index.db") -> "Store":
    """Open the repo's index. If the repo's filesystem can't host SQLite (a
    read-only checkout, a network drive, a mounted Windows folder), keep the
    index in ~/.cache/atlas/ keyed by the repo path instead."""
    import hashlib
    try:
        return Store(repo / db_rel)
    except (sqlite3.OperationalError, OSError):
        key = hashlib.sha1(str(repo.resolve()).encode()).hexdigest()[:16]
        return Store(Path.home() / ".cache" / "atlas" / f"{key}.db")


class Store:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.path = db_path
        self.db = sqlite3.connect(db_path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        # WAL needs shared memory the filesystem may not support (network
        # drives, mounted Windows folders). Try it, fall back to DELETE.
        try:
            self.db.execute("PRAGMA journal_mode = WAL")
            self.db.execute("CREATE TABLE IF NOT EXISTS _probe (x)")
            self.db.execute("DROP TABLE _probe")
        except sqlite3.OperationalError:
            self.db.close()
            self.db = sqlite3.connect(db_path, check_same_thread=False)
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA foreign_keys = ON")
            self.db.execute("PRAGMA journal_mode = DELETE")
        self.db.executescript(SCHEMA)

    # --- meta -------------------------------------------------------------
    def get_meta(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, value))

    # --- files ------------------------------------------------------------
    def file_hashes(self) -> dict[str, str]:
        return {r["path"]: r["hash"] for r in self.db.execute("SELECT path, hash FROM files")}

    def remove_files(self, paths: Iterable[str]) -> None:
        self.db.executemany("DELETE FROM files WHERE path=?", [(p,) for p in paths])

    def upsert_file(self, rec: FileRecord) -> None:
        self.db.execute("DELETE FROM files WHERE path=?", (rec.path,))
        self.db.execute(
            "INSERT INTO files(path, lang, hash, loc) VALUES (?,?,?,?)",
            (rec.path, rec.lang, rec.hash, rec.loc),
        )
        self.db.executemany(
            "INSERT INTO symbols(file, name, qualname, kind, line_start, line_end, signature, doc)"
            " VALUES (?,?,?,?,?,?,?,?)",
            [
                (rec.path, s.name, s.qualname, s.kind, s.line_start, s.line_end, s.signature, s.doc)
                for s in rec.symbols
            ],
        )
        self.db.executemany(
            "INSERT INTO edges(src_file, src_symbol, dst, kind, line) VALUES (?,?,?,?,?)",
            [(rec.path, e.src_symbol, e.dst, e.kind, e.line) for e in rec.edges],
        )

    def commit(self) -> None:
        self.db.commit()

    # --- queries ----------------------------------------------------------
    def stats(self) -> dict:
        q = self.db.execute
        return {
            "files": q("SELECT COUNT(*) c FROM files").fetchone()["c"],
            "loc": q("SELECT COALESCE(SUM(loc),0) c FROM files").fetchone()["c"],
            "symbols": q("SELECT COUNT(*) c FROM symbols").fetchone()["c"],
            "edges": q("SELECT COUNT(*) c FROM edges").fetchone()["c"],
            "languages": {
                r["lang"]: r["c"]
                for r in q("SELECT lang, COUNT(*) c FROM files GROUP BY lang ORDER BY c DESC")
            },
        }

    def modules(self, depth: int = 2) -> list[dict]:
        """Group files by their leading path segments."""
        rows = self.db.execute(
            "SELECT f.path, f.loc, COUNT(s.id) syms FROM files f"
            " LEFT JOIN symbols s ON s.file=f.path GROUP BY f.path"
        ).fetchall()
        agg: dict[str, dict] = {}
        for r in rows:
            parts = r["path"].split("/")
            key = "/".join(parts[:depth]) if len(parts) > depth else "/".join(parts[:-1]) or "."
            m = agg.setdefault(key, {"module": key, "files": 0, "loc": 0, "symbols": 0})
            m["files"] += 1
            m["loc"] += r["loc"]
            m["symbols"] += r["syms"]
        return sorted(agg.values(), key=lambda m: -m["loc"])

    def search(self, query: str, limit: int = 20) -> list[sqlite3.Row]:
        # FTS5 prefix-friendly: quote each term and add * for prefix match.
        terms = [t for t in query.replace('"', " ").split() if t]
        if not terms:
            return []
        fts = " ".join(f'"{t}"*' for t in terms)
        return self.db.execute(
            "SELECT s.* FROM symbols_fts f JOIN symbols s ON s.id=f.rowid"
            " WHERE symbols_fts MATCH ?"
            " ORDER BY (s.file LIKE 'test%' OR s.file LIKE '%/test%' OR s.name LIKE 'test%'),"
            " bm25(symbols_fts) LIMIT ?",
            (fts, limit),
        ).fetchall()

    def symbol(self, name: str, limit: int = 10) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM symbols WHERE name=? OR qualname=? OR qualname LIKE ?"
            " ORDER BY (name=?) DESC, line_start LIMIT ?",
            (name, name, f"%.{name}", name, limit),
        ).fetchall()

    def dependents(self, name: str, limit: int = 50) -> list[sqlite3.Row]:
        short = name.split(".")[-1]
        return self.db.execute(
            "SELECT src_file, src_symbol, kind, line, COUNT(*) n FROM edges"
            " WHERE dst=? OR dst LIKE ? GROUP BY src_file, src_symbol, kind"
            " ORDER BY n DESC LIMIT ?",
            (short, f"%.{short}", limit),
        ).fetchall()

    def file_symbols(self, path: str) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM symbols WHERE file=? ORDER BY line_start", (path,)
        ).fetchall()

    def file_imports(self, path: str) -> list[str]:
        return [
            r["dst"]
            for r in self.db.execute(
                "SELECT DISTINCT dst FROM edges WHERE src_file=? AND kind='import'", (path,)
            )
        ]

    def files_under(self, prefix: str) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT f.path, f.lang, f.loc, COUNT(s.id) syms FROM files f"
            " LEFT JOIN symbols s ON s.file=f.path WHERE f.path LIKE ?"
            " GROUP BY f.path ORDER BY f.path",
            (f"{prefix}%",),
        ).fetchall()

    # --- requirements -----------------------------------------------------
    def replace_requirements(self, provider: str, records: Iterable[RequirementRecord]) -> int:
        """Replace all synced requirements for ``provider`` without touching code tables."""
        self.db.execute("DELETE FROM requirements WHERE provider=?", (provider,))
        count = 0
        for rec in records:
            cur = self.db.execute(
                "INSERT INTO requirements"
                " (key, provider, external_id, title, body, state, status, labels, url, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    rec.key,
                    rec.provider,
                    rec.external_id,
                    rec.title,
                    rec.body,
                    rec.state,
                    rec.status,
                    json.dumps(rec.labels),
                    rec.url,
                    rec.updated_at,
                ),
            )
            req_id = cur.lastrowid
            if rec.prs:
                self.db.executemany(
                    "INSERT OR REPLACE INTO requirement_prs"
                    " (requirement_id, pr_number, title, state, merge_commit, url)"
                    " VALUES (?,?,?,?,?,?)",
                    [
                        (req_id, pr.pr_number, pr.title, pr.state, pr.merge_commit, pr.url)
                        for pr in rec.prs
                    ],
                )
            if rec.links:
                seen_links: set[tuple[str, str, str, str]] = set()
                rows = []
                for lk in rec.links:
                    tup = (lk.module, lk.file_path, lk.symbol_qualname, lk.pr_number)
                    if tup not in seen_links:
                        seen_links.add(tup)
                        rows.append((req_id, *tup))
                self.db.executemany(
                    "INSERT INTO requirement_links"
                    " (requirement_id, module, file_path, symbol_qualname, pr_number)"
                    " VALUES (?,?,?,?,?)",
                    rows,
                )
            count += 1
        self.db.commit()
        return count

    def requirement_count(self) -> int:
        return int(self.db.execute("SELECT COUNT(*) c FROM requirements").fetchone()["c"])

    def requirement_stats(self) -> dict:
        counts = {"implemented": 0, "in_progress": 0, "unimplemented": 0}
        total = 0
        for r in self.db.execute("SELECT status, COUNT(*) c FROM requirements GROUP BY status"):
            total += r["c"]
            if r["status"] in counts:
                counts[r["status"]] = r["c"]
        mod_rows = self.db.execute(
            "SELECT l.module, r.status, COUNT(DISTINCT r.id) c"
            " FROM requirement_links l"
            " JOIN requirements r ON r.id = l.requirement_id"
            " WHERE l.module != ''"
            " GROUP BY l.module, r.status"
        ).fetchall()
        by_mod: dict[str, dict] = {}
        for r in mod_rows:
            entry = by_mod.setdefault(
                r["module"],
                {"module": r["module"], "total": 0, "implemented": 0, "in_progress": 0, "unimplemented": 0},
            )
            entry["total"] += r["c"]
            if r["status"] in entry:
                entry[r["status"]] += r["c"]
        return {
            "total": total,
            **counts,
            "by_module": sorted(by_mod.values(), key=lambda m: (-m["total"], m["module"])),
        }

    def list_requirements(self, status: str | None = None, limit: int = 50) -> list[sqlite3.Row]:
        if status:
            return self.db.execute(
                "SELECT * FROM requirements WHERE status=? ORDER BY updated_at DESC, id DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        return self.db.execute(
            "SELECT * FROM requirements ORDER BY updated_at DESC, id DESC LIMIT ?",
            (limit,),
        ).fetchall()

    def search_requirements(self, query: str, limit: int = 10) -> list[sqlite3.Row]:
        raw = query.strip()
        if not raw:
            return self.list_requirements(limit=limit)

        results: list[sqlite3.Row] = []
        seen_ids: set[int] = set()

        # 1. Exact ID match (#123, 123, github:123, PROJ-42)
        stripped = raw.lstrip("#")
        for r in self.db.execute(
            "SELECT * FROM requirements WHERE external_id=? OR key=? LIMIT ?",
            (stripped, raw, limit),
        ).fetchall():
            if r["id"] not in seen_ids:
                seen_ids.add(r["id"])
                results.append(r)

        if len(results) >= limit:
            return results[:limit]

        # 2. FTS5 search
        terms = [t.strip("#") for t in raw.replace('"', " ").split() if t.strip("#")]
        if terms:
            fts = " ".join(f'"{t}"*' for t in terms)
            try:
                fts_rows = self.db.execute(
                    "SELECT r.* FROM requirements_fts f JOIN requirements r ON r.id=f.rowid"
                    " WHERE requirements_fts MATCH ? ORDER BY bm25(requirements_fts) LIMIT ?",
                    (fts, limit),
                ).fetchall()
            except sqlite3.OperationalError:
                fts_rows = []
            for r in fts_rows:
                if r["id"] not in seen_ids:
                    seen_ids.add(r["id"])
                    results.append(r)

        # 3. Module / file / symbol link match if still under limit
        if len(results) < limit:
            like = f"%{raw}%"
            link_rows = self.db.execute(
                "SELECT DISTINCT r.* FROM requirements r"
                " JOIN requirement_links l ON l.requirement_id = r.id"
                " WHERE l.module LIKE ? OR l.file_path LIKE ? OR l.symbol_qualname LIKE ?"
                " ORDER BY r.updated_at DESC LIMIT ?",
                (like, like, like, limit),
            ).fetchall()
            for r in link_rows:
                if r["id"] not in seen_ids:
                    seen_ids.add(r["id"])
                    results.append(r)

        return results[:limit]

    def requirement_details(self, req_id: int) -> dict:
        req = self.db.execute("SELECT * FROM requirements WHERE id=?", (req_id,)).fetchone()
        prs = self.db.execute(
            "SELECT * FROM requirement_prs WHERE requirement_id=? ORDER BY pr_number",
            (req_id,),
        ).fetchall()
        links = self.db.execute(
            "SELECT module, file_path, symbol_qualname, pr_number FROM requirement_links"
            " WHERE requirement_id=? ORDER BY module, file_path, symbol_qualname",
            (req_id,),
        ).fetchall()
        modules: list[str] = []
        files: list[str] = []
        symbols: list[str] = []
        for lk in links:
            if lk["module"] and lk["module"] not in modules:
                modules.append(lk["module"])
            if lk["file_path"] and lk["file_path"] not in files:
                files.append(lk["file_path"])
            if lk["symbol_qualname"] and lk["symbol_qualname"] not in symbols:
                symbols.append(lk["symbol_qualname"])
        return {
            "requirement": req,
            "prs": prs,
            "modules": modules,
            "files": files,
            "symbols": symbols,
        }

    def requirements_for_symbol(
        self,
        name: str,
        qualnames: Iterable[str] = (),
        files: Iterable[str] = (),
        limit: int = 10,
    ) -> list[sqlite3.Row]:
        short = name.split(".")[-1]
        q_list = [q for q in qualnames if q]
        f_list = [f for f in files if f]

        sym_clauses = ["l.symbol_qualname = ?", "l.symbol_qualname LIKE ?"]
        params: list[object] = [name, f"%.{short}"]
        if q_list:
            placeholders = ",".join("?" for _ in q_list)
            sym_clauses.append(f"l.symbol_qualname IN ({placeholders})")
            params.extend(q_list)

        sym_where = " OR ".join(sym_clauses)
        if f_list:
            f_placeholders = ",".join("?" for _ in f_list)
            where = f"l.file_path IN ({f_placeholders}) AND (({sym_where}) OR l.symbol_qualname = '')"
            params = [*f_list, *params]
        else:
            where = sym_where

        params.append(limit)
        return self.db.execute(
            f"SELECT DISTINCT r.* FROM requirements r"
            f" JOIN requirement_links l ON l.requirement_id = r.id"
            f" WHERE {where}"
            f" ORDER BY (r.status='implemented') DESC, r.updated_at DESC LIMIT ?",
            params,
        ).fetchall()

    def requirements_for_module(self, module_prefix: str, limit: int = 10) -> list[sqlite3.Row]:
        prefix = module_prefix.rstrip("/")
        return self.db.execute(
            "SELECT DISTINCT r.* FROM requirements r"
            " JOIN requirement_links l ON l.requirement_id = r.id"
            " WHERE l.module = ? OR l.module LIKE ? OR l.file_path LIKE ?"
            " ORDER BY (r.status='implemented') DESC, r.updated_at DESC LIMIT ?",
            (prefix, f"{prefix}/%", f"{prefix}%", limit),
        ).fetchall()
