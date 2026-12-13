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
    line INTEGER,
    source TEXT NOT NULL DEFAULT 'treesitter',
    dst_file TEXT NOT NULL DEFAULT '',
    dst_symbol TEXT NOT NULL DEFAULT ''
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
CREATE TABLE IF NOT EXISTS test_links (
    test_file TEXT NOT NULL,
    target_file TEXT NOT NULL,
    target_symbol TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    score REAL NOT NULL DEFAULT 1.0,
    PRIMARY KEY (test_file, target_file, target_symbol)
);
CREATE INDEX IF NOT EXISTS test_links_target ON test_links(target_file);
CREATE INDEX IF NOT EXISTS test_links_symbol ON test_links(target_symbol);
CREATE TABLE IF NOT EXISTS file_churn (
    path TEXT PRIMARY KEY,
    commits INTEGER NOT NULL DEFAULT 0,
    last_commit TEXT NOT NULL DEFAULT '',
    last_date TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS cochange (
    file_a TEXT NOT NULL,
    file_b TEXT NOT NULL,
    shared_commits INTEGER NOT NULL,
    confidence REAL NOT NULL,
    PRIMARY KEY (file_a, file_b)
);
CREATE INDEX IF NOT EXISTS cochange_a ON cochange(file_a);
CREATE INDEX IF NOT EXISTS cochange_b ON cochange(file_b);
CREATE TABLE IF NOT EXISTS file_inventory (
    path TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    status TEXT NOT NULL,
    hash TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS file_inventory_status ON file_inventory(status);
CREATE TABLE IF NOT EXISTS summaries (
    id INTEGER PRIMARY KEY,
    level TEXT NOT NULL,
    target TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    verified_commit TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'current',
    stale_reason TEXT NOT NULL DEFAULT '',
    citations TEXT NOT NULL DEFAULT '[]',
    unknowns TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    UNIQUE(level, target)
);
CREATE INDEX IF NOT EXISTS summaries_level_status ON summaries(level, status);
CREATE TABLE IF NOT EXISTS summary_links (
    parent_level TEXT NOT NULL,
    parent_target TEXT NOT NULL,
    child_level TEXT NOT NULL,
    child_target TEXT NOT NULL,
    PRIMARY KEY (parent_level, parent_target, child_level, child_target)
);
CREATE INDEX IF NOT EXISTS summary_links_child ON summary_links(child_level, child_target);
CREATE TABLE IF NOT EXISTS summary_history (
    id INTEGER PRIMARY KEY,
    level TEXT NOT NULL,
    target TEXT NOT NULL,
    summary TEXT NOT NULL,
    commit_sha TEXT NOT NULL DEFAULT '',
    change_note TEXT NOT NULL DEFAULT '',
    recorded_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS summary_history_target ON summary_history(level, target, id);
CREATE VIRTUAL TABLE IF NOT EXISTS summaries_fts USING fts5(
    title, summary, target, unknowns, level UNINDEXED,
    content='summaries', content_rowid='id', tokenize='unicode61'
);
CREATE TRIGGER IF NOT EXISTS summaries_ai AFTER INSERT ON summaries BEGIN
    INSERT INTO summaries_fts(rowid, title, summary, target, unknowns, level)
    VALUES (new.id, new.title, new.summary, new.target, new.unknowns, new.level);
END;
CREATE TRIGGER IF NOT EXISTS summaries_ad AFTER DELETE ON summaries BEGIN
    INSERT INTO summaries_fts(summaries_fts, rowid, title, summary, target, unknowns, level)
    VALUES ('delete', old.id, old.title, old.summary, old.target, old.unknowns, old.level);
END;
CREATE TRIGGER IF NOT EXISTS summaries_au AFTER UPDATE ON summaries BEGIN
    INSERT INTO summaries_fts(summaries_fts, rowid, title, summary, target, unknowns, level)
    VALUES ('delete', old.id, old.title, old.summary, old.target, old.unknowns, old.level);
    INSERT INTO summaries_fts(rowid, title, summary, target, unknowns, level)
    VALUES (new.id, new.title, new.summary, new.target, new.unknowns, new.level);
END;

CREATE TABLE IF NOT EXISTS summary_vectors (
    kind TEXT NOT NULL,
    level TEXT NOT NULL,
    target TEXT NOT NULL,
    text_hash TEXT NOT NULL,
    model TEXT NOT NULL,
    dims INTEGER NOT NULL,
    vector BLOB NOT NULL,
    PRIMARY KEY (kind, level, target)
);
CREATE INDEX IF NOT EXISTS idx_summary_vectors_model ON summary_vectors(model, kind, level);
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
    kind: str  # "import" | "call" | "extends" | "ref"
    line: int
    source: str = "treesitter"  # "treesitter" | "scip"
    dst_file: str = ""
    dst_symbol: str = ""


@dataclass
class TestLink:
    test_file: str
    target_file: str
    target_symbol: str = ""
    reason: str = ""
    score: float = 1.0


@dataclass
class FileChurn:
    path: str
    commits: int
    last_commit: str = ""
    last_date: str = ""


@dataclass
class CoChange:
    file_a: str
    file_b: str
    shared_commits: int
    confidence: float


@dataclass
class InventoryRecord:
    path: str
    category: str  # "code" | "config" | "docs" | "migration" | "asset" | "other"
    status: str  # "indexed" | "unindexed" | "error"
    hash: str = ""
    error: str = ""


@dataclass
class SummaryRecord:
    level: str  # "symbol" | "file" | "feature" | "repo"
    target: str
    title: str
    summary: str
    content_hash: str
    verified_commit: str = ""
    status: str = "current"  # "current" | "stale"
    stale_reason: str = ""
    citations: list[str] = field(default_factory=list)
    unknowns: str = ""
    updated_at: str = ""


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
        self._migrate()

    def _migrate(self) -> None:
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(edges)")}
        if "source" not in cols:
            self.db.execute("ALTER TABLE edges ADD COLUMN source TEXT NOT NULL DEFAULT 'treesitter'")
        if "dst_file" not in cols:
            self.db.execute("ALTER TABLE edges ADD COLUMN dst_file TEXT NOT NULL DEFAULT ''")
        if "dst_symbol" not in cols:
            self.db.execute("ALTER TABLE edges ADD COLUMN dst_symbol TEXT NOT NULL DEFAULT ''")
        self.db.execute("CREATE INDEX IF NOT EXISTS edges_dst_exact ON edges(dst_file, dst_symbol)")
        self.db.execute("CREATE INDEX IF NOT EXISTS edges_source ON edges(source)")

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
            "INSERT INTO edges(src_file, src_symbol, dst, kind, line, source, dst_file, dst_symbol)"
            " VALUES (?,?,?,?,?,?,?,?)",
            [
                (rec.path, e.src_symbol, e.dst, e.kind, e.line, e.source, e.dst_file, e.dst_symbol)
                for e in rec.edges
            ],
        )

    def replace_scip_edges(self, edges_by_file: dict[str, list[Edge]]) -> int:
        """Replace compiler-exact SCIP edges without deleting tree-sitter fallback edges."""
        self.db.execute("DELETE FROM edges WHERE source='scip'")
        total = 0
        for src_file, edges in edges_by_file.items():
            if not edges:
                continue
            self.db.executemany(
                "INSERT INTO edges(src_file, src_symbol, dst, kind, line, source, dst_file, dst_symbol)"
                " VALUES (?,?,?,?,?,?,?,?)",
                [
                    (src_file, e.src_symbol, e.dst, e.kind, e.line, "scip", e.dst_file, e.dst_symbol)
                    for e in edges
                ],
            )
            total += len(edges)
        return total

    def edge_sources(self) -> dict[str, int]:
        return {
            r["source"]: r["c"]
            for r in self.db.execute("SELECT source, COUNT(*) c FROM edges GROUP BY source")
        }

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

    def dependents(
        self,
        name: str,
        limit: int = 50,
        *,
        target_files: Iterable[str] = (),
        target_qualnames: Iterable[str] = (),
    ) -> list[sqlite3.Row]:
        short = name.split(".")[-1]
        t_files = [f for f in target_files if f]
        t_quals = [q for q in target_qualnames if q]

        # Prefer compiler-exact SCIP edges when present for this symbol.
        scip_params: list[object] = []
        if t_quals:
            ph = ",".join("?" for _ in t_quals)
            scip_clauses = [f"dst_symbol IN ({ph})"]
            scip_params.extend(t_quals)
        else:
            scip_clauses = ["dst_symbol = ?", "dst_symbol LIKE ?"]
            scip_params.extend([name, f"%.{name}"])
        scip_where = f"source='scip' AND ({' OR '.join(scip_clauses)})"
        if t_files:
            fph = ",".join("?" for _ in t_files)
            scip_where += f" AND dst_file IN ({fph})"
            scip_params.extend(t_files)
        scip_params.append(limit)
        scip_rows = self.db.execute(
            f"SELECT src_file, src_symbol, kind, line, source, COUNT(*) n FROM edges"
            f" WHERE {scip_where} GROUP BY src_file, src_symbol, kind"
            f" ORDER BY n DESC LIMIT ?",
            scip_params,
        ).fetchall()
        if scip_rows:
            return scip_rows

        return self.db.execute(
            "SELECT src_file, src_symbol, kind, line, source, COUNT(*) n FROM edges"
            " WHERE source='treesitter' AND (dst=? OR dst LIKE ?)"
            " GROUP BY src_file, src_symbol, kind"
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

    # --- execution & proof (test links) -----------------------------------
    def replace_test_links(self, links: Iterable[TestLink]) -> int:
        self.db.execute("DELETE FROM test_links")
        rows = [
            (lk.test_file, lk.target_file, lk.target_symbol, lk.reason, lk.score)
            for lk in links
        ]
        if rows:
            self.db.executemany(
                "INSERT OR REPLACE INTO test_links"
                " (test_file, target_file, target_symbol, reason, score)"
                " VALUES (?,?,?,?,?)",
                rows,
            )
        return len(rows)

    def tests_for_file(self, path: str, limit: int = 8) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT test_file, MAX(score) score, GROUP_CONCAT(DISTINCT reason) reasons"
            " FROM test_links WHERE target_file=?"
            " GROUP BY test_file ORDER BY score DESC, test_file LIMIT ?",
            (path, limit),
        ).fetchall()

    def tests_for_symbol(
        self,
        qualnames: Iterable[str] = (),
        files: Iterable[str] = (),
        limit: int = 8,
    ) -> list[sqlite3.Row]:
        q_list = [q for q in qualnames if q]
        f_list = [f for f in files if f]
        if not q_list and not f_list:
            return []
        clauses: list[str] = []
        params: list[object] = []
        if q_list:
            qph = ",".join("?" for _ in q_list)
            clauses.append(f"target_symbol IN ({qph})")
            params.extend(q_list)
        if f_list:
            fph = ",".join("?" for _ in f_list)
            clauses.append(f"target_file IN ({fph})")
            params.extend(f_list)
        params.append(limit)
        return self.db.execute(
            f"SELECT test_file, MAX(score) score, GROUP_CONCAT(DISTINCT reason) reasons"
            f" FROM test_links WHERE {' OR '.join(clauses)}"
            f" GROUP BY test_file ORDER BY score DESC, test_file LIMIT ?",
            params,
        ).fetchall()

    def tests_for_module(self, prefix: str, limit: int = 8) -> list[sqlite3.Row]:
        p = prefix.rstrip("/")
        return self.db.execute(
            "SELECT test_file, MAX(score) score, COUNT(DISTINCT target_file) covered"
            " FROM test_links WHERE ?='.' OR target_file=? OR instr(target_file, ?)=1"
            " GROUP BY test_file ORDER BY covered DESC, score DESC, test_file LIMIT ?",
            (p, p, f"{p}/", limit),
        ).fetchall()

    # --- evolution (churn & co-change) ------------------------------------
    def replace_evolution(
        self,
        churn: Iterable[FileChurn],
        pairs: Iterable[CoChange],
    ) -> tuple[int, int]:
        self.db.execute("DELETE FROM file_churn")
        self.db.execute("DELETE FROM cochange")
        churn_rows = [(c.path, c.commits, c.last_commit, c.last_date) for c in churn]
        pair_rows = [(p.file_a, p.file_b, p.shared_commits, p.confidence) for p in pairs]
        if churn_rows:
            self.db.executemany(
                "INSERT OR REPLACE INTO file_churn(path, commits, last_commit, last_date)"
                " VALUES (?,?,?,?)",
                churn_rows,
            )
        if pair_rows:
            self.db.executemany(
                "INSERT OR REPLACE INTO cochange(file_a, file_b, shared_commits, confidence)"
                " VALUES (?,?,?,?)",
                pair_rows,
            )
        return len(churn_rows), len(pair_rows)

    def churn_for_file(self, path: str) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT path, commits, last_commit, last_date FROM file_churn WHERE path=?",
            (path,),
        ).fetchone()

    def hot_files(self, prefix: str = "", limit: int = 8) -> list[sqlite3.Row]:
        p = prefix.strip().rstrip("/")
        if p:
            return self.db.execute(
                "SELECT path, commits, last_commit, last_date FROM file_churn"
                " WHERE path=? OR path LIKE ? ORDER BY commits DESC, path LIMIT ?",
                (p, f"{p}/%", limit),
            ).fetchall()
        return self.db.execute(
            "SELECT path, commits, last_commit, last_date FROM file_churn"
            " ORDER BY commits DESC, path LIMIT ?",
            (limit,),
        ).fetchall()

    def cochange_for_file(self, path: str, limit: int = 6) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT CASE WHEN file_a=? THEN file_b ELSE file_a END AS partner,"
            " shared_commits, confidence"
            " FROM cochange WHERE file_a=? OR file_b=?"
            " ORDER BY shared_commits DESC, confidence DESC, partner LIMIT ?",
            (path, path, path, limit),
        ).fetchall()

    def cochange_neighbors_for_module(self, prefix: str, limit: int = 6) -> list[sqlite3.Row]:
        p = prefix.rstrip("/")
        prefix = f"{p}/"
        return self.db.execute(
            "SELECT partner, SUM(shared_commits) shared_commits, MAX(confidence) confidence"
            " FROM ("
            "   SELECT file_b AS partner, shared_commits, confidence FROM cochange"
            "     WHERE (file_a=? OR instr(file_a,?)=1) AND NOT (file_b=? OR instr(file_b,?)=1)"
            "   UNION ALL"
            "   SELECT file_a AS partner, shared_commits, confidence FROM cochange"
            "     WHERE (file_b=? OR instr(file_b,?)=1) AND NOT (file_a=? OR instr(file_a,?)=1)"
            " )"
            " GROUP BY partner ORDER BY shared_commits DESC, confidence DESC, partner LIMIT ?",
            (p, prefix, p, prefix, p, prefix, p, prefix, limit),
        ).fetchall()

    # --- file inventory (100% tracked-file accounting) --------------------
    def replace_inventory(self, records: Iterable[InventoryRecord]) -> dict[str, int]:
        self.db.execute("DELETE FROM file_inventory")
        rows = [(r.path, r.category, r.status, r.hash, r.error) for r in records]
        if rows:
            self.db.executemany(
                "INSERT OR REPLACE INTO file_inventory(path, category, status, hash, error)"
                " VALUES (?,?,?,?,?)",
                rows,
            )
        counts: dict[str, int] = {"total": len(rows), "indexed": 0, "unindexed": 0, "error": 0}
        for _, _, status, _, _ in rows:
            counts[status] = counts.get(status, 0) + 1
        return counts

    def inventory_stats(self) -> dict:
        by_status = {
            r["status"]: r["c"]
            for r in self.db.execute(
                "SELECT status, COUNT(*) c FROM file_inventory GROUP BY status"
            )
        }
        by_category = {
            r["category"]: r["c"]
            for r in self.db.execute(
                "SELECT category, COUNT(*) c FROM file_inventory GROUP BY category ORDER BY c DESC"
            )
        }
        total = sum(by_status.values())
        return {
            "total": total,
            "indexed": by_status.get("indexed", 0),
            "unindexed": by_status.get("unindexed", 0),
            "error": by_status.get("error", 0),
            "by_category": by_category,
        }

    def inventory_errors(self, limit: int = 50) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT path, category, error FROM file_inventory"
            " WHERE status='error' ORDER BY path LIMIT ?",
            (limit,),
        ).fetchall()

    # --- hierarchical summaries & MR staleness ----------------------------
    def upsert_summary(
        self,
        rec: SummaryRecord,
        *,
        record_history: bool = True,
        change_note: str = "",
    ) -> int:
        existing = self.db.execute(
            "SELECT id, summary FROM summaries WHERE level=? AND target=?",
            (rec.level, rec.target),
        ).fetchone()
        citations_json = json.dumps(list(rec.citations), ensure_ascii=False)
        if existing is not None:
            row_id = int(existing["id"])
            changed = existing["summary"] != rec.summary
            self.db.execute(
                "UPDATE summaries SET title=?, summary=?, content_hash=?, verified_commit=?,"
                " status=?, stale_reason=?, citations=?, unknowns=?, updated_at=?"
                " WHERE id=?",
                (
                    rec.title,
                    rec.summary,
                    rec.content_hash,
                    rec.verified_commit,
                    rec.status,
                    rec.stale_reason,
                    citations_json,
                    rec.unknowns,
                    rec.updated_at,
                    row_id,
                ),
            )
        else:
            changed = True
            cur = self.db.execute(
                "INSERT INTO summaries"
                " (level, target, title, summary, content_hash, verified_commit,"
                "  status, stale_reason, citations, unknowns, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    rec.level,
                    rec.target,
                    rec.title,
                    rec.summary,
                    rec.content_hash,
                    rec.verified_commit,
                    rec.status,
                    rec.stale_reason,
                    citations_json,
                    rec.unknowns,
                    rec.updated_at,
                ),
            )
            row_id = int(cur.lastrowid)
        if record_history and changed:
            self.db.execute(
                "INSERT INTO summary_history"
                " (level, target, summary, commit_sha, change_note, recorded_at)"
                " VALUES (?,?,?,?,?,?)",
                (
                    rec.level,
                    rec.target,
                    rec.summary,
                    rec.verified_commit,
                    change_note,
                    rec.updated_at,
                ),
            )
        return row_id

    def get_summary(self, level: str, target: str) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM summaries WHERE level=? AND target=?",
            (level, target),
        ).fetchone()

    def list_summaries(
        self,
        *,
        level: str = "",
        status: str = "",
        limit: int = 100,
    ) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[object] = []
        if level:
            clauses.append("level=?")
            params.append(level)
        if status:
            clauses.append("status=?")
            params.append(status)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        return self.db.execute(
            f"SELECT * FROM summaries{where} ORDER BY level, target LIMIT ?",
            params,
        ).fetchall()

    def mark_summary_stale(self, level: str, target: str, reason: str) -> bool:
        cur = self.db.execute(
            "UPDATE summaries SET status='stale', stale_reason=?"
            " WHERE level=? AND target=? AND (status!='stale' OR stale_reason='')",
            (reason, level, target),
        )
        return cur.rowcount > 0

    def delete_summary(self, level: str, target: str) -> None:
        self.db.execute("DELETE FROM summaries WHERE level=? AND target=?", (level, target))
        self.db.execute(
            "DELETE FROM summary_links WHERE (parent_level=? AND parent_target=?)"
            " OR (child_level=? AND child_target=?)",
            (level, target, level, target),
        )

    def replace_summary_links(
        self,
        parent_level: str,
        parent_target: str,
        children: Iterable[tuple[str, str]],
    ) -> None:
        self.db.execute(
            "DELETE FROM summary_links WHERE parent_level=? AND parent_target=?",
            (parent_level, parent_target),
        )
        unique = list(dict.fromkeys((parent_level, parent_target, cl, ct) for cl, ct in children))
        if unique:
            self.db.executemany(
                "INSERT OR IGNORE INTO summary_links"
                " (parent_level, parent_target, child_level, child_target)"
                " VALUES (?,?,?,?)",
                unique,
            )

    def summary_parents(self, child_level: str, child_target: str) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT parent_level, parent_target FROM summary_links"
            " WHERE child_level=? AND child_target=? ORDER BY parent_level, parent_target",
            (child_level, child_target),
        ).fetchall()

    def summary_children(self, parent_level: str, parent_target: str) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT child_level, child_target FROM summary_links"
            " WHERE parent_level=? AND parent_target=? ORDER BY child_level, child_target",
            (parent_level, parent_target),
        ).fetchall()

    def summary_history(self, level: str, target: str, limit: int = 10) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM summary_history WHERE level=? AND target=?"
            " ORDER BY id DESC LIMIT ?",
            (level, target, limit),
        ).fetchall()

    def search_summaries(self, query: str, *, level: str = "", limit: int = 15) -> list[sqlite3.Row]:
        terms = [t for t in query.replace('"', " ").split() if t]
        if not terms:
            return []
        fts = " ".join(f'"{t}"*' for t in terms)
        if level:
            return self.db.execute(
                "SELECT s.* FROM summaries_fts f JOIN summaries s ON s.id=f.rowid"
                " WHERE summaries_fts MATCH ? AND s.level=?"
                " ORDER BY bm25(summaries_fts) LIMIT ?",
                (fts, level, limit),
            ).fetchall()
        return self.db.execute(
            "SELECT s.* FROM summaries_fts f JOIN summaries s ON s.id=f.rowid"
            " WHERE summaries_fts MATCH ?"
            " ORDER BY bm25(summaries_fts) LIMIT ?",
            (fts, limit),
        ).fetchall()

    def summary_stats(self) -> dict:
        rows = self.db.execute(
            "SELECT level, status, COUNT(*) c FROM summaries GROUP BY level, status"
        ).fetchall()
        by_level: dict[str, dict[str, int]] = {}
        current = 0
        stale = 0
        for r in rows:
            lvl = by_level.setdefault(r["level"], {"current": 0, "stale": 0})
            lvl[r["status"]] = lvl.get(r["status"], 0) + r["c"]
            if r["status"] == "stale":
                stale += r["c"]
            else:
                current += r["c"]
        return {
            "total": current + stale,
            "current": current,
            "stale": stale,
            "by_level": by_level,
        }

    # --- optional local vector recall (secondary retrieval over summaries & notes) ---
    def upsert_vector(
        self,
        kind: str,
        level: str,
        target: str,
        text_hash: str,
        model: str,
        dims: int,
        vector: bytes,
    ) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO summary_vectors"
            " (kind, level, target, text_hash, model, dims, vector)"
            " VALUES (?,?,?,?,?,?,?)",
            (kind, level, target, text_hash, model, dims, vector),
        )

    def get_vector_meta(self, kind: str, level: str, target: str) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT text_hash, model, dims FROM summary_vectors WHERE kind=? AND level=? AND target=?",
            (kind, level, target),
        ).fetchone()

    def list_vectors(
        self,
        *,
        kind: str = "",
        level: str = "",
        model: str = "",
    ) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[object] = []
        if kind:
            clauses.append("kind=?")
            params.append(kind)
        if level:
            clauses.append("level=?")
            params.append(level)
        if model:
            clauses.append("model=?")
            params.append(model)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        return self.db.execute(
            f"SELECT kind, level, target, text_hash, model, dims, vector FROM summary_vectors{where}",
            params,
        ).fetchall()

    def delete_orphaned_vectors(self, live_keys: set[tuple[str, str, str]]) -> int:
        rows = self.db.execute("SELECT kind, level, target FROM summary_vectors").fetchall()
        removed = 0
        for r in rows:
            key = (r["kind"], r["level"], r["target"])
            if key not in live_keys:
                self.db.execute(
                    "DELETE FROM summary_vectors WHERE kind=? AND level=? AND target=?",
                    key,
                )
                removed += 1
        return removed

    def vector_stats(self) -> dict:
        rows = self.db.execute(
            "SELECT model, kind, COUNT(*) c FROM summary_vectors GROUP BY model, kind"
        ).fetchall()
        by_model: dict[str, int] = {}
        by_kind: dict[str, int] = {}
        total = 0
        for r in rows:
            by_model[r["model"]] = by_model.get(r["model"], 0) + r["c"]
            by_kind[r["kind"]] = by_kind.get(r["kind"], 0) + r["c"]
            total += r["c"]
        return {"total": total, "by_model": by_model, "by_kind": by_kind}
