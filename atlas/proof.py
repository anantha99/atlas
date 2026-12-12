"""Primitive 3 (Execution & Proof): test-runner detection and test-to-code mapping."""

from __future__ import annotations

import json
import re
from pathlib import Path

from .store import Store, TestLink

_TEST_DIRS = {"tests", "test", "__tests__", "spec", "specs", "androidTest"}
_TEST_FILE_RE = re.compile(
    r"(^test_.*|_test\.[^.]+$|Test\.[^.]+$|Tests\.[^.]+$|Spec\.[^.]+$|\.test\.[^.]+$|\.spec\.[^.]+$)"
)
_NOISY_SYMBOLS = {
    "__init__", "__repr__", "__str__", "__eq__", "__hash__", "__len__", "__iter__",
    "get", "set", "run", "main", "open", "close", "read", "write", "load", "save",
    "start", "stop", "init", "setup", "teardown", "toString", "equals", "hashCode",
    "valueOf", "append", "format", "parse", "check", "assert", "test",
}


def is_test_file(path: str) -> bool:
    """Return True if ``path`` looks like a test file."""
    p = Path(path)
    parts = set(p.parts[:-1])
    if parts & _TEST_DIRS:
        return True
    if "src/test/" in path or "src/androidTest/" in path:
        return True
    return bool(_TEST_FILE_RE.search(p.name))


def _canonical_test_stem(path: str) -> str:
    """Strip common test prefixes/suffixes from a test filename to guess its target stem."""
    name = Path(path).name
    for suffix in (".test", ".spec"):
        if suffix in name:
            name = name.split(suffix, 1)[0]
            return name.lower()
    stem = Path(path).stem
    if stem.startswith("test_"):
        stem = stem[5:]
    elif stem.endswith("_test"):
        stem = stem[:-5]
    elif stem.endswith("Tests") and len(stem) > 5:
        stem = stem[:-5]
    elif stem.endswith("Test") and len(stem) > 4:
        stem = stem[:-4]
    elif stem.endswith("Spec") and len(stem) > 4:
        stem = stem[:-4]
    return stem.lower()


def detect_test_runner(repo: Path, config_test_command: str = "") -> tuple[str, str]:
    """Detect the repository's primary test runner and default command."""
    if config_test_command and config_test_command.strip():
        return "configured", config_test_command.strip()

    if (repo / "pytest.ini").is_file() or (repo / "conftest.py").is_file():
        return "pytest", "pytest -q"
    pyproject = repo / "pyproject.toml"
    if pyproject.is_file():
        try:
            txt = pyproject.read_text(encoding="utf-8", errors="replace")
        except OSError:
            txt = ""
        if "pytest" in txt or (repo / "tests").is_dir():
            return "pytest", "pytest -q"
    if (repo / "pom.xml").is_file():
        return "maven", "mvn -q test"
    if (repo / "gradlew").is_file():
        return "gradle", "./gradlew test"
    if (repo / "build.gradle").is_file() or (repo / "build.gradle.kts").is_file():
        return "gradle", "gradle test"
    if (repo / "Cargo.toml").is_file():
        return "cargo", "cargo test"
    if (repo / "go.mod").is_file():
        return "go", "go test ./..."
    pkg_json = repo / "package.json"
    if pkg_json.is_file():
        try:
            data = json.loads(pkg_json.read_text(encoding="utf-8", errors="replace"))
            scripts = data.get("scripts") if isinstance(data, dict) else None
            if isinstance(scripts, dict) and scripts.get("test"):
                return "npm", "npm test"
        except (OSError, json.JSONDecodeError):
            pass
    return "", ""


def _file_module_keys(path: str) -> list[str]:
    """Generate candidate dotted module keys for matching imports to ``path``."""
    p = Path(path)
    no_ext = p.with_suffix("").as_posix()
    parts = [part for part in no_ext.split("/") if part]
    if parts and parts[-1] in ("__init__", "index"):
        parts = parts[:-1]
    if not parts:
        return []
    keys: list[str] = []
    # Strip common source roots (src/, lib/, src/main/java/, etc.)
    for idx in range(len(parts)):
        sub = ".".join(parts[idx:])
        if len(parts) - idx >= 2 or (len(parts) == 1):
            keys.append(sub)
    return keys


def build_test_links(store: Store) -> int:
    """Map indexed test files to the non-test source files and symbols they exercise."""
    all_files = list(store.file_hashes().keys())
    test_files = [f for f in all_files if is_test_file(f)]
    src_files = [f for f in all_files if not is_test_file(f)]
    if not test_files or not src_files:
        return store.replace_test_links([])

    src_set = set(src_files)

    # Index source files by lowercase stem and by dotted module suffix
    by_stem: dict[str, list[str]] = {}
    by_mod: dict[str, list[str]] = {}
    for sf in src_files:
        stem = Path(sf).stem.lower()
        if stem and stem not in ("__init__", "index", "main", "utils", "helpers", "common", "types"):
            by_stem.setdefault(stem, []).append(sf)
        for mk in _file_module_keys(sf):
            by_mod.setdefault(mk, []).append(sf)

    # Index non-test symbols by short name (skip noisy / overly ambiguous names)
    sym_defs: dict[str, list[tuple[str, str]]] = {}
    for r in store.db.execute("SELECT file, name, qualname FROM symbols"):
        if r["file"] not in src_set:
            continue
        name = r["name"]
        if not name or len(name) < 3 or name in _NOISY_SYMBOLS:
            continue
        sym_defs.setdefault(name, []).append((r["file"], r["qualname"]))
    # Keep only reasonably specific symbol names (<= 3 definitions)
    specific_syms = {k: v for k, v in sym_defs.items() if len(v) <= 3}

    best_links: dict[tuple[str, str, str], TestLink] = {}

    def record(tf: str, target_file: str, target_sym: str, reason: str, score: float) -> None:
        key = (tf, target_file, target_sym)
        prev = best_links.get(key)
        if prev is None or score > prev.score:
            best_links[key] = TestLink(tf, target_file, target_sym, reason, score)

    for tf in test_files:
        # 1. Filename convention match
        tstem = _canonical_test_stem(tf)
        if tstem and tstem in by_stem and len(by_stem[tstem]) <= 3:
            for sf in by_stem[tstem]:
                record(tf, sf, "", "name", 2.5)

        # 2. Edges from this test file
        edges = store.db.execute(
            "SELECT dst, kind, source, dst_file, dst_symbol FROM edges WHERE src_file=?",
            (tf,),
        ).fetchall()
        for e in edges:
            # 2a. Compiler-exact SCIP edge
            if e["source"] == "scip" and e["dst_file"] in src_set:
                record(tf, e["dst_file"], e["dst_symbol"], "scip", 3.0)
                continue

            # 2b. Import edge matching source file module path
            if e["kind"] == "import":
                imp = (e["dst"] or "").strip()
                # Check exact module path or parent module (e.g. `atlas.store.Store` -> `atlas.store`)
                parts = [p for p in re.split(r"[./:]+", imp) if p]
                matched_mod = False
                for end in range(len(parts), 0, -1):
                    cand = ".".join(parts[:end])
                    if cand in by_mod and len(by_mod[cand]) <= 2:
                        for sf in by_mod[cand]:
                            record(tf, sf, "", "import", 2.0)
                        matched_mod = True
                        break
                if not matched_mod and parts:
                    last = parts[-1]
                    if last in specific_syms:
                        for sf, qual in specific_syms[last]:
                            record(tf, sf, qual, "import", 1.8)
            elif e["kind"] in ("call", "extends"):
                dst = (e["dst"] or "").split(".")[-1]
                if dst in specific_syms:
                    for sf, qual in specific_syms[dst]:
                        record(tf, sf, qual, "call", 1.5)

    return store.replace_test_links(best_links.values())
