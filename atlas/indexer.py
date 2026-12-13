"""Language-neutral tree-sitter indexer.

One extractor for every grammar in tree-sitter-language-pack. We match node
*types* by pattern (``class_declaration``, ``function_definition``,
``method_invocation`` …) rather than writing a walker per language, so a new
language costs a line in EXTENSIONS, not a module.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import threading
from pathlib import Path
from typing import Iterator

from tree_sitter import Node, Parser
from tree_sitter_language_pack import get_language

from .store import Edge, FileRecord, InventoryRecord, Store, Symbol

EXTENSIONS: dict[str, str] = {
    ".py": "python", ".pyi": "python",
    ".java": "java", ".kt": "kotlin", ".kts": "kotlin", ".scala": "scala",
    ".c": "c", ".h": "c", ".cc": "cpp", ".cpp": "cpp", ".cxx": "cpp", ".hpp": "cpp", ".hh": "cpp",
    ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript", ".jsx": "javascript",
    ".ts": "typescript", ".tsx": "tsx",
    ".go": "go", ".rs": "rust", ".rb": "ruby", ".php": "php", ".cs": "csharp",
    ".swift": "swift", ".lua": "lua", ".sh": "bash", ".bash": "bash",
    ".aidl": "java",  # AAOS: AIDL parses well enough as Java for symbol extraction
}

IGNORE_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "build", "dist", "target", "out",
    ".gradle", ".idea", ".vscode", "venv", ".venv", "__pycache__", "vendor",
    "third_party", "third-party", ".atlas", ".tox", ".mypy_cache", ".pytest_cache",
}

DEF_RE = re.compile(
    r"^(class|function|method|struct|interface|enum|object|trait|impl|type|constructor|"
    r"protocol|module|namespace|union|record|annotation_type)"
    r"(_type)?_(definition|declaration|specifier|item|signature)$"
)
CALL_RE = re.compile(r"^(call|call_expression|method_invocation|new_expression|macro_invocation|"
                     r"object_creation_expression|constructor_invocation)$")
IMPORT_RE = re.compile(r"^(import_statement|import_from_statement|import_declaration|import_header|"
                       r"preproc_include|use_declaration|using_directive|require_call)$")
NAME_TYPES = {"identifier", "type_identifier", "simple_identifier", "field_identifier",
              "property_identifier", "name", "constant", "scoped_identifier", "dotted_name"}
COMMENT_RE = re.compile(r"comment")
INHERIT_TYPES = {"superclass", "super_interfaces", "argument_list", "delegation_specifier",
                 "base_class_clause", "class_heritage", "extends_clause", "implements_clause",
                 "superclass_specifier", "delegation_specifiers"}

_thread_local = threading.local()


def parser_for(lang: str) -> Parser:
    parsers: dict[str, Parser] | None = getattr(_thread_local, "parsers", None)
    if parsers is None:
        parsers = {}
        _thread_local.parsers = parsers
    if lang not in parsers:
        parsers[lang] = Parser(get_language(lang))
    return parsers[lang]


def _text(n: Node, src: bytes) -> str:
    return src[n.start_byte:n.end_byte].decode("utf-8", "replace")


def _first_name(n: Node, src: bytes) -> str | None:
    """Name of a definition: the `name` field, else the first name-like child,
    else (C-style declarators) the first identifier nested in a declarator."""
    f = n.child_by_field_name("name")
    if f is not None:
        return _text(f, src)
    for c in n.named_children:
        if c.type in NAME_TYPES:
            return _text(c, src)
    decl = n.child_by_field_name("declarator")
    while decl is not None:
        if decl.type == "identifier":
            return _text(decl, src)
        nxt = decl.child_by_field_name("declarator")
        if nxt is None:
            for c in decl.named_children:
                if c.type == "identifier":
                    return _text(c, src)
            break
        decl = nxt
    return None


def _callee(n: Node, src: bytes) -> str | None:
    """Short name of what a call targets: for a.b.c(x) → c."""
    f = n.child_by_field_name("function") or n.child_by_field_name("name")
    target = f if f is not None else (n.named_children[0] if n.named_children else None)
    if target is None:
        return None
    if target.type in NAME_TYPES:
        return _text(target, src).split(".")[-1]
    # a.b.c  /  this.h  /  obj->f : take the last name-like descendant
    last = None
    stack = [target]
    while stack:
        cur = stack.pop()
        if cur.type in NAME_TYPES and cur.type not in ("scoped_identifier", "dotted_name"):
            if last is None or cur.start_byte > last.start_byte:
                last = cur
        stack.extend(cur.named_children)
    return _text(last, src) if last is not None else None


def _import_target(n: Node, src: bytes) -> str:
    txt = _text(n, src).strip().rstrip(";")
    txt = re.sub(r"^(import|from|use|using|#include|require)\s+", "", txt)
    txt = re.sub(r"\s+import\s+", ".", txt)  # python: from x import y → x.y
    return txt.strip("<>\"' ")[:200]


def _doc_for(n: Node, src: bytes) -> str:
    # Walk back over preceding comments; prefer a doc comment (/** … */, ///, #:).
    prev = n.prev_named_sibling
    best = ""
    while prev is not None and COMMENT_RE.search(prev.type):
        t = _text(prev, src).strip()
        if len(t) > 4:
            best = t
            if t.startswith(("/**", "///", "/*!")):
                break
        prev = prev.prev_named_sibling
    if best:
        return _clean_comment(best)[:400]
    body = n.child_by_field_name("body")
    if body is not None and body.named_children:
        first = body.named_children[0]
        inner = first.named_children[0] if first.type == "expression_statement" and first.named_children else first
        if inner.type in ("string", "docstring"):
            return _text(inner, src).strip("\"' \n")[:400]
    return ""


def _clean_comment(t: str) -> str:
    lines = []
    for ln in t.splitlines():
        ln = ln.strip().lstrip("/*#!").rstrip("*/").strip()
        if ln and not ln.startswith("@"):
            lines.append(ln)
    return " ".join(lines)


ANNOTATION_RE = re.compile(r"^\s*(@\w[\w.]*(\([^)]*\))?|#\[[^\]]*\])\s*")


def _signature(n: Node, src: bytes) -> str:
    text = _text(n, src)
    while True:  # drop leading annotations / attributes, even on the same line
        stripped = ANNOTATION_RE.sub("", text, count=1)
        if stripped == text:
            break
        text = stripped
    for ln in text.splitlines():
        ln = ln.strip()
        if ln and not ln.startswith(("//", "/*", "*")):
            return ln.split("{", 1)[0].rstrip() [:200] or ln[:200]
    return ""


def extract(lang: str, src: bytes) -> tuple[list[Symbol], list[Edge]]:
    tree = parser_for(lang).parse(src)
    symbols: list[Symbol] = []
    edges: list[Edge] = []

    def walk(n: Node, scope: list[str], current: str | None) -> None:
        if IMPORT_RE.match(n.type):
            edges.append(Edge(current, _import_target(n, src), "import", n.start_point[0] + 1))
            return
        if DEF_RE.match(n.type):
            name = _first_name(n, src)
            if name:
                qual = ".".join(scope + [name])
                kind = n.type.split("_")[0]
                symbols.append(Symbol(name, qual, kind, n.start_point[0] + 1, n.end_point[0] + 1,
                                      _signature(n, src), _doc_for(n, src)))
                for c in n.named_children:
                    if c.type in INHERIT_TYPES:
                        for sub in _names_in(c, src):
                            edges.append(Edge(qual, sub, "extends", c.start_point[0] + 1))
                for c in n.named_children:
                    walk(c, scope + [name], qual)
                return
        if CALL_RE.match(n.type):
            callee = _callee(n, src)
            if callee:
                edges.append(Edge(current, callee, "call", n.start_point[0] + 1))
        for c in n.named_children:
            walk(c, scope, current)

    walk(tree.root_node, [], None)
    return symbols, edges


def _names_in(n: Node, src: bytes) -> Iterator[str]:
    stack = [n]
    while stack:
        cur = stack.pop()
        if cur.type in ("type_identifier", "identifier", "simple_identifier"):
            yield _text(cur, src)
        else:
            stack.extend(cur.named_children)


# --- repository walking -------------------------------------------------------

def git(repo: Path, *args: str) -> str | None:
    try:
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                              text=True, check=True).stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None


DOCS_EXTS = {".md", ".rst", ".txt", ".adoc"}
CONFIG_EXTS = {
    ".yaml", ".yml", ".toml", ".json", ".ini", ".cfg", ".xml", ".properties",
    ".gradle", ".lock", ".env", ".conf",
}
CONFIG_NAMES = {
    "Dockerfile", "Makefile", "Procfile", "Jenkinsfile", "Gemfile", "Rakefile",
    ".gitignore", ".gitattributes", ".editorconfig", ".dockerignore",
}
ASSET_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".webp",
    ".woff", ".woff2", ".ttf", ".eot", ".pdf", ".zip", ".gz", ".tar",
}


def classify_file(path: str) -> str:
    p = Path(path)
    parts_lower = {part.lower() for part in p.parts}
    suffix = p.suffix.lower()
    if suffix in EXTENSIONS:
        return "code"
    if suffix == ".sql" or ("migrations" in parts_lower and suffix in {".sql", ".json", ".yaml", ".yml"}):
        return "migration"
    if suffix in DOCS_EXTS or p.name.upper().startswith(("README", "CHANGELOG", "CHANGES", "LICENSE", "CONTRIBUTING")):
        return "docs"
    if suffix in CONFIG_EXTS or p.name in CONFIG_NAMES:
        return "config"
    if suffix in ASSET_EXTS:
        return "asset"
    return "other"


def list_all_files(repo: Path) -> list[str]:
    out = git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    if out is not None:
        paths = [p for p in out.split("\0") if p]
    else:
        paths = []
        for root, dirs, files in os.walk(repo):
            dirs[:] = [d for d in dirs if d not in IGNORE_DIRS]
            for f in files:
                paths.append(os.path.relpath(os.path.join(root, f), repo))
    return [
        p for p in paths
        if not any(part in IGNORE_DIRS for part in Path(p).parts)
    ]


def list_files(repo: Path) -> list[str]:
    return [p for p in list_all_files(repo) if Path(p).suffix in EXTENSIONS]


def index_repo(
    repo: Path,
    store: Store,
    log=print,
    *,
    scip_path: Path | str | None = None,
    config_test_command: str = "",
    strict: bool = False,
) -> dict:
    from .evolution import extract_evolution
    from .proof import build_test_links, detect_test_runner
    from .scip import find_scip_file, ingest_scip
    from .summaries import propagate_staleness

    repo = repo.resolve()
    known = store.file_hashes()
    all_files = sorted(set(list_all_files(repo)))
    present = {p for p in all_files if Path(p).suffix in EXTENSIONS}
    stale = [p for p in known if p not in present]
    store.remove_files(stale)

    changed = 0
    errors: list[dict[str, str]] = []
    inventory: list[InventoryRecord] = []

    for rel in all_files:
        full = repo / rel
        if rel not in present:
            category = classify_file(rel)
            try:
                if full.is_symlink() and not full.exists():
                    raise OSError("broken symlink")
                h = hashlib.sha1(full.read_bytes()).hexdigest() if full.is_file() else ""
            except OSError as e:
                errors.append({"path": rel, "error": str(e)})
                inventory.append(InventoryRecord(rel, category, "error", error=str(e)))
                continue
            inventory.append(InventoryRecord(rel, category, "unindexed", hash=h))
            continue

        try:
            src = full.read_bytes()
        except OSError as e:
            log(f"skip {rel}: {e}")
            errors.append({"path": rel, "error": str(e)})
            inventory.append(InventoryRecord(rel, "code", "error", error=str(e)))
            continue
        h = hashlib.sha1(src).hexdigest()
        if known.get(rel) == h:
            inventory.append(InventoryRecord(rel, "code", "indexed", hash=h))
            continue
        lang = EXTENSIONS[Path(rel).suffix]
        try:
            symbols, edges = extract(lang, src)
        except Exception as e:  # record every failure explicitly; never drop silently
            log(f"skip {rel}: {e}")
            errors.append({"path": rel, "error": str(e)})
            inventory.append(InventoryRecord(rel, "code", "error", hash=h, error=str(e)))
            continue
        store.upsert_file(FileRecord(rel, lang, h, src.count(b"\n") + 1, symbols, edges))
        inventory.append(InventoryRecord(rel, "code", "indexed", hash=h))
        changed += 1
        if changed % 200 == 0:
            store.commit()
            log(f"  {changed} files…")

    inv_counts = store.replace_inventory(inventory)

    resolved_scip: Path | None = Path(scip_path) if scip_path else find_scip_file(repo)
    if resolved_scip is None and not scip_path:
        saved_scip = store.get_meta("scip_path") or ""
        if saved_scip:
            cand = Path(saved_scip)
            if cand.is_file():
                resolved_scip = cand
    scip_edges = 0
    if resolved_scip is not None and resolved_scip.is_file():
        scip_res = ingest_scip(repo, store, resolved_scip)
        scip_edges = int(scip_res["edges"])
    else:
        store.replace_scip_edges({})
        store.set_meta("scip_path", "")
        store.set_meta("scip_tool", "")
        store.set_meta("scip_hash", "")
        store.set_meta("scip_file_hashes", "")

    runner, test_cmd = detect_test_runner(repo, config_test_command)
    store.set_meta("test_runner", runner)
    store.set_meta("test_command", test_cmd)
    test_link_count = build_test_links(store)
    churn_count, cochange_count = extract_evolution(repo, store)

    store.set_meta("repo", str(repo))
    store.set_meta("git_sha", git(repo, "rev-parse", "HEAD") or "")
    store.set_meta("git_remote", git(repo, "remote", "get-url", "origin") or "")
    stale_summary_count = propagate_staleness(repo, store)
    store.commit()

    if strict and errors:
        sample = ", ".join(f"{e['path']}: {e['error']}" for e in errors[:5])
        raise RuntimeError(f"Indexing failed for {len(errors)} file(s): {sample}")

    return {
        "indexed": changed,
        "removed": len(stale),
        "unchanged": len(present) - changed - sum(1 for e in errors if e["path"] in present),
        "scip_edges": scip_edges,
        "test_links": test_link_count,
        "test_command": test_cmd,
        "churn_files": churn_count,
        "cochange_pairs": cochange_count,
        "inventory": inv_counts,
        "errors": errors,
        "stale_summaries": stale_summary_count,
    }
