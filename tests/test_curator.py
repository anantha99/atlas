from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from atlas.curator import (
    CurateProposal,
    ProposedEdit,
    apply_proposal,
    format_pr_body,
    parse_github_repo,
    run_curate,
    validate_edit_path,
    validate_proposal,
    collect_inputs,
)
from atlas.flags import load_flags, write_flag
from atlas.notes import write_note


def _git(*args: str, cwd: Path) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", "-b", "main", cwd=repo)
    _git("config", "user.email", "test@example.com", cwd=repo)
    _git("config", "user.name", "Test User", cwd=repo)
    (repo / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    skill_dir = repo / "skills" / "fix-issue"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: fix-issue\ndescription: Fix issues.\n---\n\n# Fix\n1. Use atlas.\n",
        encoding="utf-8",
    )
    _git("add", ".", cwd=repo)
    _git("commit", "-m", "Initial commit", cwd=repo)
    return repo


def test_curate_dry_run_stub_citations_conflicts_and_flag_resolution(tmp_path: Path):
    repo = _init_repo(tmp_path)
    write_note(repo, "Storage WAL", "SQLite always uses WAL mode.", ["atlas/store.py"])
    _, flg_missing = write_flag(repo, "missing", "app.py", "Document retry backoff", commit="abc123")
    _, flg_wrong = write_flag(
        repo,
        "wrong",
        "atlas/store.py",
        "WAL falls back to rollback journal on read-only FS",
        commit="abc123",
    )
    _, flg_skill = write_flag(
        repo,
        "stale",
        "skills/fix-issue/SKILL.md",
        "Mention running pytest -q before opening a PR",
        commit="abc123",
    )

    traces = tmp_path / "traces.jsonl"
    traces.write_text(
        json.dumps({"task_id": "t1", "passed": False, "error": "timeout"}) + "\n",
        encoding="utf-8",
    )

    res = run_curate(
        repo,
        traces_path=traces,
        dry_run=True,
        use_stub=True,
        prove_fn=lambda _r, _p: "| arm | pass |\n|---|---|\n| stub | 1/1 |",
    )

    # Dry-run must not mutate working tree or resolve flags on disk
    assert len(load_flags(repo, only_open=True)) == 3
    assert len(res.proposal.edits) == 3
    assert set(res.proposal.resolved_flag_ids) == {flg_missing.id, flg_wrong.id, flg_skill.id}
    assert res.prove_summary and "| stub | 1/1 |" in res.prove_summary

    # Every edit cites its source flag
    for edit in res.proposal.edits:
        assert edit.citations
        assert any(c.startswith("flag:") for c in edit.citations)

    # Contradictory wrong flag triggers an explicit conflict warning
    wrong_edits = [e for e in res.proposal.edits if f"flag:{flg_wrong.id}" in e.citations]
    assert len(wrong_edits) == 1
    assert wrong_edits[0].conflict_warning
    assert "> **Conflict:**" in wrong_edits[0].content

    # Skill flag updates skills/fix-issue/SKILL.md
    skill_edits = [e for e in res.proposal.edits if e.path == "skills/fix-issue/SKILL.md"]
    assert len(skill_edits) == 1
    assert f"flag:{flg_skill.id}" in skill_edits[0].content

    # Diff includes note creation, skill update, and append-only flag resolutions
    assert "b/.atlas/notes/" in res.diff
    assert "b/skills/fix-issue/SKILL.md" in res.diff
    assert "b/.atlas/flags/flags.jsonl" in res.diff
    assert '"status": "resolved"' in res.diff

    # PR body cites sources, conflict warning, dropped trace, and replay proof
    pr_body = format_pr_body(res.proposal, prove_summary=res.prove_summary)
    assert f"`flag:{flg_missing.id}`" in pr_body
    assert "Conflict warning:" in pr_body
    assert "trace:t1" in pr_body
    assert "### Replay proof" in pr_body

    # Applying the proposal writes notes/skills and marks all 3 flags resolved
    apply_proposal(repo, res.proposal)
    assert load_flags(repo, only_open=True) == []
    assert len(load_flags(repo, only_open=False)) == 3


def test_curate_guardrails_path_allowlist_and_citations(tmp_path: Path):
    repo = _init_repo(tmp_path)

    # Valid paths pass
    validate_edit_path(repo, ".atlas/notes/wal.md")
    validate_edit_path(repo, "skills/fix-issue/SKILL.md")

    # Arbitrary code files, traversal, and symlinks are rejected
    for bad in [
        "atlas/server.py",
        "README.md",
        "../outside.md",
        ".atlas/notes/../index.db",
        "skills/fix-issue/evil.py",
    ]:
        with pytest.raises(ValueError):
            validate_edit_path(repo, bad)

    # Missing citations rejected
    inputs = collect_inputs(repo, offline=True)
    bad_proposal = CurateProposal(
        edits=[ProposedEdit(path=".atlas/notes/nocite.md", content="# X\n", summary="s", citations=[])]
    )
    with pytest.raises(ValueError, match="missing required source citations"):
        validate_proposal(inputs, bad_proposal)


def test_curate_cli_dry_run_and_parse_github_repo(tmp_path: Path):
    assert parse_github_repo("https://github.com/anantha99/atlas.git") == "anantha99/atlas"
    assert parse_github_repo("git@github.com:anantha99/atlas.git") == "anantha99/atlas"
    assert (
        parse_github_repo("https://git-manager.devin.ai/proxy/github.com/anantha99/atlas.git")
        == "anantha99/atlas"
    )
    assert parse_github_repo("/local/path/repo") is None

    repo = _init_repo(tmp_path)
    write_flag(repo, "missing", "app.py", "Explain entry point")
    patch_file = tmp_path / "curate.patch"

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "atlas.cli",
            "curate",
            str(repo),
            "--dry-run",
            "--stub",
            "--output",
            str(patch_file),
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert "## Atlas Curator Proposal" in proc.stdout
    assert "Explain entry point" in proc.stdout
    assert patch_file.is_file()
    assert "b/.atlas/notes/" in patch_file.read_text(encoding="utf-8")


def test_curate_merges_shared_skill_flags_and_blocks_symlinked_dirs(tmp_path: Path, monkeypatch):
    from atlas.curator import DEFAULT_OPENAI_CURATOR_MODEL, _resolve_llm_config

    repo = _init_repo(tmp_path)
    _, f1 = write_flag(repo, "stale", "skills/fix-issue/SKILL.md", "First skill update")
    _, f2 = write_flag(repo, "missing", "skills/fix-issue/SKILL.md", "Second skill update")

    res = run_curate(repo, dry_run=True, use_stub=True)
    skill_edits = [e for e in res.proposal.edits if e.path == "skills/fix-issue/SKILL.md"]
    assert len(skill_edits) == 1
    assert "First skill update" in skill_edits[0].content
    assert "Second skill update" in skill_edits[0].content
    assert set(skill_edits[0].citations) == {f"flag:{f1.id}", f"flag:{f2.id}"}

    # Symlinked parent directory under .atlas/notes/ is rejected
    notes_dir = repo / ".atlas" / "notes"
    notes_dir.mkdir(parents=True, exist_ok=True)
    (notes_dir / "linked").symlink_to(repo)
    with pytest.raises(ValueError, match="symlink"):
        validate_edit_path(repo, ".atlas/notes/linked/README.md")

    # OpenAI-only configuration defaults to an OpenAI model
    for k in (
        "ATLAS_CURATOR_API_KEY",
        "OPENROUTER_API_KEY",
        "ATLAS_CURATOR_MODEL",
        "ATLAS_BENCH_FRONTIER_MODEL",
        "ATLAS_CURATOR_BASE_URL",
        "OPENAI_BASE_URL",
    ):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    model, _key, base_url = _resolve_llm_config()
    assert model == DEFAULT_OPENAI_CURATOR_MODEL
    assert "api.openai.com" in base_url
