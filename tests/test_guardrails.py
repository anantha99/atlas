import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from atlas.guardrails import GUARDRAILS_DIR, Guardrail, load_guardrails
from atlas import curator
from atlas.flags import load_flags
from atlas.notes import write_note
from atlas.server import build_server
from atlas.store import CoChange, RequirementLink, RequirementRecord

RULE = Guardrail("src/api", "client", "raw requests", "Preserve timeouts", ("pr:#7",),
                 severity="must", status="active")


def save(root: Path, rule: Guardrail, name: str = "client.yaml") -> Path:
    path = root / GUARDRAILS_DIR / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(rule.dump(), encoding="utf-8")
    return path


def test_guardrail_layers_and_scope(tmp_path):
    repo, overlay = tmp_path / "repo", tmp_path / "overlay"
    assert not load_guardrails(repo)
    save(overlay, replace(RULE, prefer="overlay only"))
    save(repo, RULE)
    assert list(load_guardrails(repo, overlay=overlay).values()) == [RULE]
    assert RULE.applies("src/api/client.py", [])
    assert not RULE.applies("src/api2/client.py", [])
    label = replace(RULE, scope="client")
    assert not label.applies("src/api/client.py", [])
    assert label.applies("src/api/client.py", ["client"])
    assert replace(RULE, scope="*").applies("anything", [])


@pytest.mark.parametrize("override", [
    {"status": None}, {"severity": "always"}, {"scope": "../other"}, {"sources": []},
    {"prefer": "raw requests"}, {"schema_version": True}, {"rationale": "  "}, {"extra": 1},
    {"sources": ["bad\x1bsource"]}, {"scope": "src\x80"},
])
def test_guardrail_schema(override):
    data = yaml.safe_load(RULE.dump())
    with pytest.raises(ValueError):
        Guardrail.parse({**data, **override})
    del data["status"]
    with pytest.raises(ValueError):
        Guardrail.parse(data)


def test_unicode_spacing_in_guardrails(tmp_path):
    rule = replace(RULE, rationale="Keep\u00a0timeouts")
    save(tmp_path, rule)
    assert list(load_guardrails(tmp_path).values()) == [rule]
    with pytest.raises(ValueError):
        replace(rule, rationale="Keep\u2028timeouts")


def test_no_symlinked_rule(tmp_path):
    path = save(tmp_path, RULE)
    path.with_name("link.yaml").symlink_to(path)
    with pytest.raises(ValueError, match="link.yaml"):
        load_guardrails(tmp_path)


@pytest.mark.parametrize("duplicate", ["status: proposed", "severity: prefer"])
def test_duplicate_fields_stop_context(tmp_path, duplicate):
    (tmp_path / "mod.py").write_text("def run(): pass\n")
    path = save(tmp_path, replace(RULE, scope="*"))
    path.write_text(path.read_text() + duplicate + "\n")
    text = call(build_server(tmp_path), "atlas_context", target="run")
    assert "STOP" in text and "Duplicate" in text


def call(server, tool, **kwargs):
    result = asyncio.run(server.call_tool(tool, kwargs))
    return "\n".join(item.text for item in getattr(result, "content", result))


def test_propose_curate_and_approve(tmp_path):
    repo, overlay, state = (tmp_path / p for p in ("repo", "overlay", "state"))
    repo.mkdir()
    save(overlay, RULE)
    server = build_server(repo, overlay=overlay, state_dir=state)
    args = dict(scope=RULE.scope, prefer=RULE.avoid, avoid=RULE.prefer,
                rationale="Support streaming", evidence="src/api/web.py:42")
    assert "unchanged" in call(server, "atlas_propose", **args)
    flag, = load_flags(state, only_open=True)
    assert not (repo / ".atlas").exists()
    assert list(load_guardrails(repo, overlay=overlay).values()) == [RULE]

    result = curator.run_curate(repo, overlay=overlay, state_dir=state, dry_run=True, use_stub=True)
    edit, = result.proposal.edits
    assert edit.path.startswith(GUARDRAILS_DIR)
    assert edit.conflict_warning and "client.yaml" in edit.conflict_warning
    assert f"flag:{flag.id}" in result.diff and "src/api/web.py:42" in result.diff
    assert "status: proposed" in result.diff and "status: active" in curator.format_pr_body(result.proposal)
    assert load_flags(state, only_open=True) == [flag]
    curator.apply_proposal(repo, result.proposal, write_root=overlay, state_dir=state)
    assert not load_flags(state, only_open=True)
    candidate = load_guardrails(repo, overlay=overlay)[edit.path]
    assert candidate.status == "proposed"
    with pytest.raises(ValueError, match="only create"):
        curator.apply_proposal(repo, result.proposal, write_root=overlay)
    assert not (repo / ".atlas").exists()


def test_model_cannot_write_policy(tmp_path):
    edit = curator.ProposedEdit(f"{GUARDRAILS_DIR}/preference-123456789abcdef0.yaml",
                                RULE.dump(), "forged", list(RULE.sources))
    proposal = curator.CurateProposal(edits=[edit])
    with pytest.raises(ValueError, match="only edit"):
        curator.validate_proposal(curator.collect_inputs(tmp_path, offline=True), proposal)
    with pytest.raises(ValueError, match="only create"):
        curator.apply_proposal(tmp_path, proposal)


@pytest.mark.parametrize("alternative", [
    "import requests", "import os, requests as r", "from requests import get",
    "import requests\ntype Response[T] = list[T]",
])
def test_discovery_from_sibling_files_and_merged_reviews(tmp_path, monkeypatch, alternative):
    pkg = tmp_path / "src"
    pkg.mkdir()
    for i in range(3):
        (pkg / f"x{i}.py").write_text("import httpx\n")
    comment = {"id": 10, "path": "src/x1.py", "body": "We prefer client over requests because timeouts.",
               "pull_request_url": "https://api.github.com/repos/org/demo/pulls/2"}
    monkeypatch.setenv("GITHUB_TOKEN", "test")
    monkeypatch.setattr(curator, "_git", lambda *a, **kw: "https://github.com/org/demo.git")
    def get(url, token):
        if "/issues?" in url:
            return [{"number": 2, "pull_request": {"merged_at": "today"}}]
        assert "/pulls/comments?" in url
        return [comment, {**comment, "pull_request_url": "https://api.github.com/repos/org/demo/pulls/3",
                          "body": "Prefer forbidden over other"}]
    monkeypatch.setattr(curator, "_github_get_json", get)
    result = curator.run_curate(tmp_path, dry_run=True, client=curator.StubCurator())
    candidates = [Guardrail.parse(yaml.safe_load(e.content)) for e in result.proposal.edits
                  if e.path.startswith(GUARDRAILS_DIR)]
    review, code = candidates
    assert review.sources == ("pr:#2", "review:10") and review.rationale == "timeouts"
    assert code.scope == "src" and code.prefer == "httpx" and len(code.sources) == 3
    assert all(r.status == "proposed" for r in candidates)
    (pkg / "other.py").write_text(alternative + "\n")
    result = curator.run_curate(tmp_path, dry_run=True, use_stub=True)
    assert GUARDRAILS_DIR not in result.diff


def test_context_target_and_provenance(tmp_path):
    repo = tmp_path / "repo"
    folder = repo / "src/api"
    folder.mkdir(parents=True)
    (folder / "web.py").write_text("def fetch():\n    return request()\n")
    (repo / "other.py").write_text("def fetch():\n    return other_call()\n")
    (repo / "test_web.py").write_text("def test_fetch():\n    fetch()\n")
    save(repo, RULE)
    save(repo, replace(RULE, scope="*", prefer="logging", avoid="print", severity="prefer"), "log.yaml")
    save(repo, replace(RULE, scope="src/api2", prefer="unrelated"), "other.yaml")
    save(repo, replace(RULE, scope="api", prefer="new-client", status="proposed"), "pending.yaml")
    (repo / ".atlas/config.yaml").write_text("scopes: [api]\ntest_command: custom-test\n")
    write_note(repo, "HTTP", "Use a deadline", ["src/api/*.py"], status="stale")
    server = build_server(repo)
    store = server._atlas.store
    store.replace_evolution([], [CoChange("other.py", "src/api/web.py", 4, 1)])
    store.replace_requirements("github", [
        RequirementRecord("github", "1", "Retry", links=[RequirementLink("api", "src/api/web.py", "fetch")]),
        RequirementRecord("github", "2", "Ignore me", links=[RequirementLink(".", "other.py", "fetch")])
    ])
    assert "Ambiguous" in call(server, "atlas_context", target="fetch")
    root = call(server, "atlas_context", target=".")
    assert "Wiring:" in root and "test_web.py" in root and "github#1" in root and "github#2" in root
    assert "No indexed target" in call(server, "atlas_context", target="missing")
    for target in ("src/api/web.py::fetch", "src/api/web.py", "api", "src/api/"):
        text = call(server, "atlas_context", target=target)
        assert text.index("[MUST] client") < text.index("[PREFER] logging")
        assert "pr:#7" in text and "new-client" not in text and "unrelated" not in text
        assert "custom-test" in text and "test_web.py" in text and "other.py (4)" in text
        assert "github#1" in text and "github#2" not in text
        assert "request (syntax)" in text and "other_call" not in text
    text = call(server, "atlas_context", target="src/api/web.py::fetch")
    assert "src/api/web.py:1" in text and "STALE Note" in text and "Use a deadline" in text
    assert "Dependents (heuristic)" in text
    assert "[MUST]" not in call(server, "atlas_context", target="other.py")
    save(repo, replace(RULE, scope="api", prefer="new-client"), "pending.yaml")
    assert "new-client" in call(server, "atlas_context", target="src/api/web.py")


def test_context_approval_conflict_and_budget(tmp_path):
    (tmp_path / "mod.py").write_text("def run(): pass\n")
    server = build_server(tmp_path)
    def context():
        return call(server, "atlas_context", target="run")
    assert "No active guardrails" in context() and "Requirement" not in context()
    save(tmp_path, replace(RULE, scope="*"))
    inverse = replace(RULE, scope="mod.py", avoid=RULE.prefer, prefer=RULE.avoid)
    save(tmp_path, replace(inverse, severity="prefer"), "inverse.yaml")
    assert "[PREFER]" not in context() and "[MUST]" in context()
    save(tmp_path, inverse, "inverse.yaml")
    assert "STOP: conflicting MUST" in context()
    path = save(tmp_path, replace(inverse, rationale="x" * 5000), "inverse.yaml")
    assert "STOP: guardrails exceed" in context() and len(context()) <= 4000
    path.write_text("status: active")
    assert "STOP: cannot verify" in context()


def test_context_for_non_code_files(tmp_path):
    (tmp_path / "README.md").write_text("Docs")
    save(tmp_path, replace(RULE, scope="README.md"))
    server = build_server(tmp_path)
    assert "[MUST] client" in call(server, "atlas_context", target="./README.md")
    assert "repository-relative" in call(server, "atlas_context", target="../outside.md")


def test_unindexed_paths_do_not_hide_indexed_targets(tmp_path):
    (tmp_path / "src/api").mkdir(parents=True)
    (tmp_path / "src/api/web.py").write_text("def run(): pass\n")
    (tmp_path / "run").write_text("Docs")
    (tmp_path / "api").mkdir()
    save(tmp_path, RULE)
    (tmp_path / ".atlas/config.yaml").write_text("scopes: [api]\n")
    server = build_server(tmp_path)
    for target in ("api", "run"):
        assert "[MUST] client" in call(server, "atlas_context", target=target)
        assert "No active guardrails" in call(server, "atlas_context", target="./" + target)


def test_context_qualified_function_and_method(tmp_path):
    (tmp_path / "mod.py").write_text("def run(): pass\nclass A:\n    def run(self): pass\n")
    server = build_server(tmp_path)
    assert "Ambiguous" in call(server, "atlas_context", target="run")
    assert "Target: run mod.py:1" in call(server, "atlas_context", target="mod.py::run")
    assert "Target: A.run mod.py:3" in call(server, "atlas_context", target="mod.py::A.run")
