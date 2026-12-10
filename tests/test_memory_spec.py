"""Tests for Atlas Codebase Memory Spec v1 (config, YAML frontmatter, staleness, overlay)."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from atlas.config import load_config
from atlas.curator import run_curate
from atlas.flags import write_flag
from atlas.notes import detect_stale_notes, load_notes, write_note
from atlas.server import build_server


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    (repo / "src" / "other.py").write_text("def helper():\n    return 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo


def test_config_overlay_and_in_repo_precedence(tmp_path: Path):
    repo = _init_repo(tmp_path)
    overlay = tmp_path / "overlay"
    (overlay / ".atlas").mkdir(parents=True)
    (overlay / ".atlas" / "config.yaml").write_text(
        "spec_version: 1\nrepo: pallets/flask\nnote_kinds: [routing, deprecation]\n"
        "scopes: [routing, blueprints]\ntest_command: pytest\n",
        encoding="utf-8",
    )

    cfg = load_config(repo, overlay=overlay)
    assert cfg.repo == "pallets/flask"
    assert "routing" in cfg.allowed_note_kinds()
    assert cfg.scopes == ["routing", "blueprints"]
    assert cfg.test_command == "pytest"

    # In-repo config overrides overlay values
    (repo / ".atlas").mkdir(parents=True, exist_ok=True)
    (repo / ".atlas" / "config.yaml").write_text(
        "spec_version: 1\nscopes: [core]\ntest_command: pytest -q\n",
        encoding="utf-8",
    )
    merged = load_config(repo, overlay=overlay)
    assert merged.repo == "pallets/flask"
    assert merged.scopes == ["core"]
    assert merged.test_command == "pytest -q"

    # Unsupported spec_version raises ValueError
    (repo / ".atlas" / "config.yaml").write_text("spec_version: 99\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Unsupported spec_version"):
        load_config(repo)


def test_frontmatter_legacy_compat_and_superseded(tmp_path: Path):
    repo = _init_repo(tmp_path)
    notes_dir = repo / ".atlas" / "notes"
    notes_dir.mkdir(parents=True)

    # Legacy note
    (notes_dir / "legacy.md").write_text(
        "# Legacy Auth\nabout: auth, src/app.py\n\nKeep session tokens short-lived.\n",
        encoding="utf-8",
    )

    # v1 YAML frontmatter note
    (notes_dir / "v1.md").write_text(
        "---\n"
        "schema_version: 1\n"
        "kind: invariant\n"
        "about:\n"
        "  - src/app.py\n"
        "  - run\n"
        "sources:\n"
        "  - pr:#12\n"
        "verified_commit: abc1234\n"
        "status: active\n"
        "meta:\n"
        "  owner: core\n"
        "---\n\n"
        "# App Invariant\n\n"
        "Never block the event loop in run().\n",
        encoding="utf-8",
    )

    # Superseded note (hidden by default)
    (notes_dir / "old.md").write_text(
        "---\nschema_version: 1\nkind: decision\nabout: [src/app.py]\nstatus: superseded\n---\n\n"
        "# Old Decision\n\nReplaced.\n",
        encoding="utf-8",
    )

    active = load_notes(repo)
    assert [n.title for n in active] == ["Legacy Auth", "App Invariant"]
    v1 = [n for n in active if n.title == "App Invariant"][0]
    assert v1.kind == "invariant"
    assert v1.tags == ["src/app.py", "run"]
    assert v1.sources == ["pr:#12"]
    assert v1.verified_commit == "abc1234"
    assert v1.meta == {"owner": "core"}

    all_notes = load_notes(repo, include_superseded=True)
    assert len(all_notes) == 3


def test_staleness_detection_via_verified_commit_and_cli(tmp_path: Path):
    repo = _init_repo(tmp_path)
    v1_sha = _git(repo, "rev-parse", "HEAD")

    write_note(
        repo,
        "App Contract",
        "run() always returns an int.",
        ["src/app.py"],
        kind="invariant",
        sources=["commit:" + v1_sha[:7]],
        verified_commit=v1_sha,
    )
    write_note(
        repo,
        "Other Contract",
        "helper() is pure.",
        ["src/other.py"],
        kind="invariant",
        verified_commit=v1_sha,
    )

    # Initially nothing is stale
    assert detect_stale_notes(repo, load_notes(repo)) == []

    # Modify src/app.py and commit -> only App Contract becomes stale
    (repo / "src" / "app.py").write_text("def run():\n    return 42\n", encoding="utf-8")
    _git(repo, "add", "src/app.py")
    _git(repo, "commit", "-m", "change run")

    stale = detect_stale_notes(repo, load_notes(repo))
    assert len(stale) == 1
    assert stale[0].note.title == "App Contract"
    assert stale[0].changed_files == ["src/app.py"]

    # CLI `atlas notes check --strict` exits 1 when stale notes exist
    proc = subprocess.run(
        [sys.executable, "-m", "atlas.cli", "notes", "check", str(repo), "--strict"],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 1
    assert "app-contract.md" in proc.stdout
    assert "src/app.py" in proc.stdout


def test_overlay_precedence_in_server_and_curator(tmp_path: Path):
    repo = _init_repo(tmp_path)
    head_sha = _git(repo, "rev-parse", "HEAD")
    overlay = tmp_path / "overlay"
    overlay.mkdir()

    # Put a note in the overlay
    write_note(
        repo,
        "Overlay Rule",
        "Always validate inputs before calling run().",
        ["src/app.py"],
        kind="gotcha",
        verified_commit=head_sha,
        target_root=overlay,
    )
    # Upstream repo stays clean (no .atlas/notes/ created there)
    assert not (repo / ".atlas" / "notes").exists()

    # Server serves overlay note and writes new atlas_note calls into the overlay
    mcp = build_server(repo, overlay=overlay)
    overview = asyncio.run(mcp.call_tool("atlas_overview", {}))
    text = "\n".join(getattr(c, "text", str(c)) for c in getattr(overview, "content", overview))
    assert "Overlay Rule" in text

    asyncio.run(
        mcp.call_tool(
            "atlas_note",
            {"title": "From Agent", "body": "Saved to overlay.", "about": ["src/other.py"], "kind": "gotcha"},
        )
    )
    assert not (repo / ".atlas" / "notes").exists()
    assert (overlay / ".atlas" / "notes" / "from-agent.md").is_file()

    # Curator in overlay mode reads flags from repo and emits v1 YAML frontmatter diff against overlay
    write_flag(repo, "missing", "src/app.py", "Document return value of run()")
    res = run_curate(repo, overlay=overlay, dry_run=True, use_stub=True)
    assert len(res.proposal.edits) == 1
    assert "schema_version: 1" in res.proposal.edits[0].content
    assert "verified_commit:" in res.proposal.edits[0].content
    # Flags file should NOT appear in the overlay PR diff
    assert "flags.jsonl" not in res.diff


def test_json_schemas_are_valid_json():
    schemas_dir = Path(__file__).resolve().parent.parent / "schemas"
    expected = {"config.schema.json", "note-frontmatter.schema.json", "flag.schema.json"}
    found = {p.name for p in schemas_dir.glob("*.json")}
    assert expected.issubset(found)
    for name in expected:
        data = json.loads((schemas_dir / name).read_text("utf-8"))
        assert "$schema" in data
        assert "title" in data


def test_staleness_handles_root_dirs_dotfiles_renames_and_unicode(tmp_path: Path):
    repo = _init_repo(tmp_path)
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text("name: CI\n", encoding="utf-8")
    (repo / "src" / "café.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add workflow and unicode file")
    base_sha = _git(repo, "rev-parse", "HEAD")

    write_note(repo, "Root Dir", "Covers src.", ["src"], verified_commit=base_sha)
    write_note(repo, "Dot Dir", "Covers workflows.", [".github/workflows"], verified_commit=base_sha)
    write_note(repo, "Rename Target", "Covers app.py.", ["src/app.py"], verified_commit=base_sha)
    write_note(repo, "Unicode Target", "Covers café.", ["src/café.py"], verified_commit=base_sha)

    assert detect_stale_notes(repo, load_notes(repo)) == []

    # Rename src/app.py -> src/app_v2.py, edit .github/workflows/ci.yml and src/café.py
    _git(repo, "mv", "src/app.py", "src/app_v2.py")
    (repo / ".github" / "workflows" / "ci.yml").write_text("name: CI v2\n", encoding="utf-8")
    (repo / "src" / "café.py").write_text("x = 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "rename and update")

    stale = detect_stale_notes(repo, load_notes(repo))
    stale_titles = {st.note.title for st in stale}
    assert stale_titles == {"Root Dir", "Dot Dir", "Rename Target", "Unicode Target"}


def test_repeat_flag_preserves_superseded_note(tmp_path: Path):
    repo = _init_repo(tmp_path)
    notes_dir = repo / ".atlas" / "notes"
    notes_dir.mkdir(parents=True)
    superseded_path = notes_dir / "missing-src-app-py.md"
    superseded_path.write_text(
        "---\nschema_version: 1\nkind: architecture\nabout: [src/app.py]\nstatus: superseded\n---\n\n"
        "# Superseded\n\nOld body.\n",
        encoding="utf-8",
    )

    write_flag(repo, "missing", "src/app.py", "First detail for app.py")
    write_flag(repo, "missing", "src/app.py", "Second detail for app.py")
    res = run_curate(repo, dry_run=True, use_stub=True)
    assert len(res.proposal.edits) == 1
    assert res.proposal.edits[0].path != ".atlas/notes/missing-src-app-py.md"
    assert "supersedes: .atlas/notes/missing-src-app-py.md" in res.proposal.edits[0].content
    assert "First detail for app.py" in res.proposal.edits[0].content
    assert "Second detail for app.py" in res.proposal.edits[0].content


def test_overlay_shadowing_and_enclosing_repo_guards(tmp_path: Path):
    from atlas.curator import CurateProposal, ProposedEdit, _open_branch_and_pr, collect_inputs, validate_proposal

    repo = _init_repo(tmp_path)
    overlay = tmp_path / "overlay"
    overlay.mkdir()

    # In-repo note exists at .atlas/notes/shared.md
    write_note(repo, "Shared", "In-repo version.", ["src/app.py"])
    assert (repo / ".atlas" / "notes" / "shared.md").is_file()

    # write_note to overlay picks non-shadowed filename (shared-2.md)
    overlay_rel = write_note(repo, "Shared", "Overlay version.", ["src/app.py"], target_root=overlay)
    assert overlay_rel == ".atlas/notes/shared-2.md"

    # validate_proposal refuses overlay edit shadowed by an in-repo file
    inputs = collect_inputs(repo, offline=True, overlay=overlay)
    bad = CurateProposal(
        edits=[
            ProposedEdit(
                path=".atlas/notes/shared.md",
                content="shadowed",
                summary="edit",
                citations=["commit:abc1234"],
            )
        ]
    )
    with pytest.raises(ValueError, match="shadowed by an in-repo file"):
        validate_proposal(inputs, bad)

    # _open_branch_and_pr refuses a plain overlay subdirectory inside the source repo
    nested_overlay = repo / "nested-overlay"
    nested_overlay.mkdir()
    good = CurateProposal(
        edits=[
            ProposedEdit(
                path=".atlas/notes/new-note.md",
                content="ok",
                summary="add",
                citations=["commit:abc1234"],
            )
        ]
    )
    with pytest.raises(RuntimeError, match="resolves to the source repository"):
        _open_branch_and_pr(repo, good, write_root=nested_overlay)

    # Overlay fallback recent-changes summary succeeds even if source repo already has recent-changes.md
    (repo / ".atlas" / "notes" / "recent-changes.md").write_text("# Recent\nabout: repo\n\nOld.\n", encoding="utf-8")
    res = run_curate(repo, overlay=overlay, dry_run=True, use_stub=True)
    assert len(res.proposal.edits) == 1
    assert res.proposal.edits[0].path == ".atlas/notes/recent-changes-overlay.md"

