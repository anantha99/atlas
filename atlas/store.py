"""SQLite store for the codebase map.

Language-neutral schema: files, symbols, edges, notes. Anything a language
doesn't have simply leaves a column empty.
"""

from __future__ import annotations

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
