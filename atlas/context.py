"""A compact, local decision bundle for one edit target."""

from __future__ import annotations

from pathlib import Path

from .config import AtlasConfig
from .guardrails import Guardrail, load_guardrails
from .notes import Note, _tag_matches_changed, detect_stale_notes
from .requirements import resolve_module_for_path
from .store import Store

MAX_CONTEXT = 4000


def _resolve(repo: Path, store: Store, target: str, scopes: list[str]):
    path, sep, name = target.partition("::")
    explicit_path = "/" in path or path == "."
    if Path(path).is_absolute() or ".." in Path(path).parts:
        raise ValueError("Use a repository-relative path.")
    path = Path(path).as_posix()
    if not sep:
        if store.db.execute("SELECT 1 FROM files WHERE path=?", (path,)).fetchone():
            return path, None, False
        if store.db.execute("SELECT 1 FROM files WHERE instr(path, ?)=1 LIMIT 1", (path + "/",)).fetchone():
            return path, None, True
        if not explicit_path and path in scopes:
            roots = set()
            for row in store.db.execute("SELECT path FROM files ORDER BY path"):
                parts = row["path"].split("/")
                for i, part in enumerate(parts):
                    if part.lower() == path.lower() or (i == len(parts) - 1 and Path(part).stem.lower() == path.lower()):
                        roots.add("/".join(parts[:i + 1]))
                        break
            if len(roots) > 1:
                raise ValueError("Multiple scope locations; choose a path: " + ", ".join(sorted(roots)[:5]))
            if roots:
                root = roots.pop()
                return root, None, not store.db.execute("SELECT 1 FROM files WHERE path=?", (root,)).fetchone()
        name = path
    if sep:
        rows = store.db.execute(
            "SELECT * FROM symbols WHERE file=? AND qualname=? ORDER BY line_start LIMIT 6",
            (path, name),
        ).fetchall()
    elif not explicit_path:
        rows = store.db.execute(
            "SELECT * FROM symbols WHERE name=? OR qualname=? ORDER BY file,line_start LIMIT 6",
            (name, name),
        ).fetchall()
    else:
        rows = []
    if not sep and not rows:
        # Unindexed paths are a fallback; ./ explicitly selects a root file.
        candidate = repo / path
        try:
            if candidate.resolve() == candidate:
                if candidate.is_file():
                    return path, None, False
                if candidate.is_dir():
                    return path, None, True
        except (OSError, RuntimeError, ValueError):
            pass
    if not rows:
        raise ValueError(f"No indexed target '{target}'. Try atlas_search or an indexed parent directory.")
    if len(rows) > 1:
        choices = list(dict.fromkeys(f"{r['file']}::{r['qualname']}" for r in rows))
        raise ValueError("Ambiguous symbol; choose file::qualname or the file for overloads: " +
                         ", ".join(choices[:5]))
    return rows[0]["file"], rows[0], False


def _policy(rules: dict[str, Guardrail], path: str, scopes: list[str]) -> list[str]:
    matches = [(name, r) for name, r in rules.items() if r.status == "active" and r.applies(path, scopes)]
    if not matches:
        return ["No active guardrails for this target."]
    matches.sort(key=lambda item: (item[1].severity != "must", -len(item[1].scope), item[0]))
    must = {r.choice for _, r in matches if r.severity == "must"}
    soft = {r.choice for _, r in matches if r.severity == "prefer"}
    lines = ["Guardrails (MUST overrides PREFER):"]
    if any(choice[::-1] in must for choice in must):
        lines.append("STOP: conflicting MUST rules. Ask a maintainer before editing.")
    elif any(c[::-1] in soft and c not in must and c[::-1] not in must for c in soft):
        lines.append("Conflicting preferences: ask before choosing between them.")
    for name, rule in matches:
        if rule.severity == "prefer" and rule.choice[::-1] in must:
            continue
        lines.append(f"[{rule.severity.upper()}] {rule.prefer} over {rule.avoid} — {rule.rationale} "
                     f"({rule.scope}; {name}; {rule.sources[0]})")
    return lines


def _evidence(store: Store, path: str, symbol, module: str, directory: bool) -> list[str]:
    qual = symbol["qualname"] if symbol else ""
    lines = []
    sum_row = (
        store.get_summary("symbol", f"{path}::{qual}")
        if symbol
        else (None if directory else store.get_summary("file", path))
    )
    if sum_row is not None:
        vsha = (sum_row["verified_commit"] or "?")[:12]
        if sum_row["status"] == "stale":
            reason = f" — {sum_row['stale_reason']}" if sum_row["stale_reason"] else ""
            lines.append(f"Summary [STALE; verified {vsha}{reason}]: {sum_row['summary'][:260]}")
        else:
            lines.append(f"Summary: {sum_row['summary'][:260]}")
        if sum_row["unknowns"]:
            lines.append(f"Unknowns: {sum_row['unknowns'][:180]}")
    if not directory:
        feat_parents = [
            p["parent_target"]
            for p in store.summary_parents("file", path)
            if p["parent_level"] == "feature"
        ]
        if feat_parents:
            labels = []
            for ft in feat_parents[:4]:
                frow = store.get_summary("feature", ft)
                name = (frow["title"] if frow else ft.removeprefix("feature:"))
                if frow and frow["status"] == "stale":
                    name += " [STALE]"
                labels.append(name)
            lines.append("Features: " + ", ".join(labels))
    if symbol:
        deps = store.dependents(qual, 4, target_files=[path], target_qualnames=[qual])
        if deps:
            source = "SCIP" if deps[0]["source"] == "scip" else "heuristic"
            lines.append(f"Dependents ({source}): " + ", ".join(
                f"{r['src_file']}:{r['line']}" for r in deps))
    edges = store.db.execute(
        "SELECT DISTINCT source,kind,dst,dst_file,dst_symbol FROM edges"
        " WHERE (:path='.' OR src_file=:path OR instr(src_file,:path||'/')=1)"
        " AND (:qual='' OR src_symbol=:qual OR instr(src_symbol,:qual||'.')=1)"
        " ORDER BY source,kind,dst,dst_file,dst_symbol LIMIT 6", {"path": path, "qual": qual})
    wiring = [f"{e['kind']} {e['dst_file']}::{e['dst_symbol']} (SCIP)" if e["source"] == "scip"
              else f"{e['kind']} {e['dst']} (syntax)" for e in edges]
    if wiring:
        lines.append("Wiring: " + ", ".join(wiring))
    if directory:
        tests = store.tests_for_module(path, limit=4)
        partners = [] if path == "." else store.cochange_neighbors_for_module(path, limit=4)
    else:
        tests = store.tests_for_file(path, limit=4)
        partners = store.cochange_for_file(path, limit=4)
    if tests:
        lines.append("Candidate tests: " + ", ".join(t["test_file"] for t in tests))
    if partners:
        lines.append("Co-change: " + ", ".join(
            f"{r['partner']} ({r['shared_commits']})" for r in partners))
    requirements = store.db.execute(
        "SELECT DISTINCT r.id, r.provider, r.external_id, r.title, r.status FROM requirements r"
        " JOIN requirement_links l ON r.id=l.requirement_id"
        " WHERE :path='.' OR (l.file_path=:path AND (:qual='' OR l.symbol_qualname IN ('',:qual)))"
        " OR instr(l.file_path,:path||'/')=1"
        " OR (l.file_path='' AND l.module IN (:module,:path))"
        " ORDER BY r.id DESC LIMIT 3", {"path": path, "qual": qual, "module": module})
    for row in requirements:
        lines.append(f"Requirement [{row['status']}] {row['provider']}#{row['external_id']}: {row['title'][:140]}")
    return lines


def decision_context(repo: Path, store: Store, config: AtlasConfig, notes: list[Note],
                     overlay: Path | None, target: str) -> str:
    target = target.strip()
    if not target:
        return "Provide a symbol, file, directory or configured scope."
    try:
        path, symbol, directory = _resolve(repo, store, target, config.scopes)
    except ValueError as exc:
        return str(exc)[:MAX_CONTEXT]
    try:
        rules = load_guardrails(repo, overlay=overlay)
    except ValueError as exc:
        return f"STOP: cannot verify team policy. {exc}"[:MAX_CONTEXT]
    module = resolve_module_for_path(path, config.scopes)
    if directory and module not in config.scopes:
        module = path
    label = f"{symbol['qualname']} {path}:{symbol['line_start']}-{symbol['line_end']}" if symbol else path
    sha = (store.get_meta("git_sha") or "local")[:12]
    lines = [f"Target: {label} [scope: {module}; index: {sha}]"]
    if directory:
        lines.append("Check each file for additional rules before editing.")
    lines.extend(_policy(rules, path, config.scopes))
    policy = "\n".join(lines)
    if len(policy) > MAX_CONTEXT:
        return "STOP: guardrails exceed the context budget. Read all applicable .atlas/guardrails/ before editing."
    lines = []
    command = config.test_command or store.get_meta("test_command")
    if command:
        lines.append(f"Test command: {command}")
    lines.extend(_evidence(store, path, symbol, module, directory))
    tags = {path, module}
    if symbol:
        tags.update((symbol["qualname"], symbol["name"]))
    relevant = [n for n in notes if any(t in tags or _tag_matches_changed(t, [path]) for t in n.tags)][:3]
    stale = {s.note.path for s in detect_stale_notes(repo, relevant)}
    for note in relevant:
        badge = "STALE " if note.path in stale else ""
        lines.append(f"{badge}Note ({note.path}): {note.title} — {note.body[:200]}")
    suffix = "\n[Evidence omitted; inspect the target directly.]"
    output = policy
    for i, line in enumerate(lines):
        reserve = len(suffix) if i + 1 < len(lines) else 0
        if len(output) + len(line) + 1 + reserve > MAX_CONTEXT:
            return output + suffix if len(output) + len(suffix) <= MAX_CONTEXT else output
        output += "\n" + line
    return output
