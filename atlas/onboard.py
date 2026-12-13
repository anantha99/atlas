"""Brownfield onboarding: deterministic scan, risk-weighted summary population, and proposed-only policy mining."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .config import AtlasConfig, load_config
from .guardrails import GUARDRAILS_DIR, Guardrail
from .indexer import index_repo
from .notes import load_notes
from .proof import is_test_file
from .store import Store
from .summaries import SummarizerFn, refresh_summaries
from .vectors import Embedder


def rank_hot_files(store: Store, *, limit: int = 20) -> list[dict[str, Any]]:
    """Rank production files by risk (churn + unique incoming dependent files + co-change coupling)."""
    churn_map = {
        r["path"]: int(r["commits"])
        for r in store.db.execute("SELECT path, commits FROM file_churn").fetchall()
    }
    prod_files = {p for p in store.file_hashes() if not is_test_file(p)}

    # Build module -> file and symbol -> file lookups so tree-sitter edges (which lack dst_file)
    # resolve explicit imports and unambiguous calls without false positives from shared names.
    mod_to_files: dict[str, set[str]] = {}
    for f in prod_files:
        stem = f.rsplit(".", 1)[0]
        if stem.endswith("/__init__"):
            stem = stem[:-9]
        parts = [p for p in stem.split("/") if p]
        for i in range(len(parts)):
            mod_to_files.setdefault(".".join(parts[i:]), set()).add(f)

    sym_to_files: dict[str, set[str]] = {}
    for r in store.db.execute("SELECT file, name, qualname FROM symbols").fetchall():
        f = r["file"]
        if f in prod_files:
            sym_to_files.setdefault(r["name"], set()).add(f)
            sym_to_files.setdefault(r["qualname"], set()).add(f)

    dependents_by_file: dict[str, set[str]] = {}
    for r in store.db.execute(
        "SELECT DISTINCT src_file, dst_file, dst FROM edges"
    ).fetchall():
        src = r["src_file"]
        dst_file = r["dst_file"]
        if dst_file:
            if dst_file != src and dst_file in prod_files:
                dependents_by_file.setdefault(dst_file, set()).add(src)
            continue
        dst = r["dst"]
        # 1. Try explicit module/package prefix resolution first (e.g. "billing.process" -> "billing.py").
        clean = dst.lstrip("./").replace("/", ".")
        segs = [s for s in clean.split(".") if s]
        matched_mod = False
        for end in range(len(segs), 0, -1):
            mtargets = mod_to_files.get(".".join(segs[:end]))
            if mtargets:
                matched_mod = True
                if src not in mtargets and len(mtargets) == 1:
                    dependents_by_file.setdefault(next(iter(mtargets)), set()).add(src)
                break
        if matched_mod:
            continue
        # 2. Fall back to unambiguous symbol resolution.
        targets = sym_to_files.get(dst) or sym_to_files.get(dst.rsplit(".", 1)[-1])
        if targets and src not in targets and len(targets) == 1:
            dependents_by_file.setdefault(next(iter(targets)), set()).add(src)

    cochange_deg: dict[str, int] = {}
    for r in store.db.execute("SELECT file_a, file_b FROM cochange").fetchall():
        cochange_deg[r["file_a"]] = cochange_deg.get(r["file_a"], 0) + 1
        cochange_deg[r["file_b"]] = cochange_deg.get(r["file_b"], 0) + 1

    ranked: list[dict[str, Any]] = []
    for path in prod_files:
        commits = churn_map.get(path, 0)
        dependents = len(dependents_by_file.get(path, ()))
        coupled = cochange_deg.get(path, 0)
        score = commits * 2 + dependents + coupled
        ranked.append({
            "path": path,
            "score": score,
            "commits": commits,
            "dependents": dependents,
            "cochange_partners": coupled,
        })
    ranked.sort(key=lambda x: (-x["score"], x["path"]))
    return ranked[:limit]


def discover_config_guardrails(repo: Path) -> list[tuple[str, Guardrail]]:
    """Mine mechanical rules from repo CI/linter configs as *proposed* guardrails (never active)."""
    repo = repo.resolve()
    found: list[tuple[str, Guardrail]] = []

    pyproject = repo / "pyproject.toml"
    py_text = pyproject.read_text(encoding="utf-8", errors="ignore") if pyproject.is_file() else ""
    precommit = repo / ".pre-commit-config.yaml"
    pc_text = precommit.read_text(encoding="utf-8", errors="ignore") if precommit.is_file() else ""

    # 1. Ruff formatting/linting configured
    if "[tool.ruff" in py_text or "ruff-pre-commit" in pc_text:
        src = "pyproject.toml" if "[tool.ruff" in py_text else ".pre-commit-config.yaml"
        found.append((
            "proposed-ruff-linter.yaml",
            Guardrail(
                scope="*",
                prefer="Use Ruff for linting and formatting",
                avoid="Introducing unformatted code or conflicting formatters",
                rationale="Ruff is configured in repository tooling.",
                sources=(src,),
                severity="must",
                status="proposed",
            ),
        ))

    # 2. Single-line imports (isort force-single-line)
    if re.search(r"force[-_]single[-_]line\s*=\s*true", py_text, re.IGNORECASE):
        found.append((
            "proposed-single-line-imports.yaml",
            Guardrail(
                scope="*",
                prefer="Use single-line imports (force-single-line = true)",
                avoid="Comma-separated multi-symbol imports on one line",
                rationale="Configured in pyproject.toml isort/ruff rules.",
                sources=("pyproject.toml",),
                severity="must",
                status="proposed",
            ),
        ))

    # 3. Strict mypy
    if re.search(r"\[tool\.mypy\][\s\S]{0,400}strict\s*=\s*true", py_text, re.IGNORECASE):
        found.append((
            "proposed-mypy-strict.yaml",
            Guardrail(
                scope="*",
                prefer="Annotate functions and types to satisfy strict mypy",
                avoid="Untyped public signatures or unchecked Any leaks",
                rationale="Strict mypy checking is enabled in pyproject.toml.",
                sources=("pyproject.toml",),
                severity="must",
                status="proposed",
            ),
        ))

    # 4. Doc vs CI formatter conflict (e.g. CONTRIBUTING mentions Black while pre-commit runs Ruff)
    for contrib_name in ("CONTRIBUTING.md", "CONTRIBUTING.rst", "docs/contributing.rst"):
        cpath = repo / contrib_name
        if cpath.is_file():
            ctext = cpath.read_text(encoding="utf-8", errors="ignore")
            if re.search(r"\bblack\b", ctext, re.IGNORECASE) and "ruff-pre-commit" in pc_text:
                found.append((
                    "proposed-formatter-conflict.yaml",
                    Guardrail(
                        scope="*",
                        prefer="Follow pre-commit Ruff formatting and reconcile contributor docs",
                        avoid="Running Black when pre-commit enforces Ruff",
                        rationale=f"{contrib_name} references Black while .pre-commit-config.yaml runs Ruff.",
                        sources=(contrib_name, ".pre-commit-config.yaml"),
                        severity="prefer",
                        status="proposed",
                    ),
                ))
                break

    return found


def onboard_repo(
    repo: Path,
    store: Store,
    config: AtlasConfig | None = None,
    *,
    summarizer: SummarizerFn | None = None,
    embedder: Embedder | None = None,
    overlay: Path | str | None = None,
    strict: bool = False,
    include_tests: bool = False,
    write_proposals: bool = False,
    proposal_root: Path | None = None,
) -> dict[str, Any]:
    """Run 4-stage brownfield onboarding: scan -> rank hot spots -> 4-level memory + vectors -> proposed rules."""
    repo = repo.resolve()
    cfg = config or load_config(repo, overlay=overlay)

    idx_res = index_repo(
        repo,
        store,
        log=lambda *_: None,
        config_test_command=cfg.test_command,
        strict=strict,
    )
    hot_files = rank_hot_files(store, limit=15)
    notes = load_notes(repo, overlay=overlay)
    mem_res = refresh_summaries(
        repo,
        store,
        cfg,
        summarizer=summarizer,
        embedder=embedder,
        notes=notes,
        include_tests=include_tests,
        change_note="brownfield onboard",
    )

    discovered = discover_config_guardrails(repo)
    written_proposals: list[str] = []
    if write_proposals and discovered:
        target_root = (proposal_root or repo).resolve()
        atlas_dir = target_root / ".atlas"
        gdir = target_root / GUARDRAILS_DIR
        for check in (atlas_dir, gdir):
            if check.is_symlink():
                raise ValueError(f"Refusing to write proposals through symlinked path: {check}")
        gdir.mkdir(parents=True, exist_ok=True)
        resolved_gdir = gdir.resolve()
        if not resolved_gdir.is_relative_to(target_root):
            raise ValueError(f"Guardrails directory escapes output root: {resolved_gdir}")
        for fname, rule in discovered:
            dest = resolved_gdir / fname
            if dest.is_symlink():
                raise ValueError(f"Refusing to overwrite symlinked proposal: {dest}")
            if not dest.exists():
                dest.write_text(rule.dump(), encoding="utf-8")
                written_proposals.append(f"{GUARDRAILS_DIR}/{fname}")

    return {
        "index": idx_res,
        "hot_files": hot_files,
        "memory": mem_res,
        "discovered_guardrails": [fname for fname, _ in discovered],
        "written_proposals": written_proposals,
    }
