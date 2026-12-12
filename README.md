# Atlas

[![CI](https://github.com/anantha99/atlas/actions/workflows/ci.yml/badge.svg)](https://github.com/anantha99/atlas/actions/workflows/ci.yml)

**A map of any codebase, served over MCP, shared by everyone who works on it.**

Atlas indexes a repository with tree-sitter and optional SCIP references.
Before editing, a coding agent can ask for the team's rules alongside the
relevant code, tests, history, notes and optional requirements.

Atlas is a map, not the territory. It does not run workflows, analyse logs, or
write code. Those are agent skills; Atlas is what the skills consult.

## Vision

The goal is a self-updating knowledge factory that any open-source project can
use to help coding agents build features and fix bugs. In
[LangChain's knowledge factory model](https://www.langchain.com/blog/knowledge-factory),
Atlas already has three starting pieces:

- **Data-access guidance:** the code map tells agents where to look in the source.
- **Domain knowledge:** `.atlas/notes/` holds project conventions, decisions, and gotchas.
- **Skills:** `skills/` shows agents how to use the map to do the work.

Agents can suggest better options without changing active team policy.
The curator turns evidence into reviewable proposals.

## Why

Several implementations may pass the tests, but only one may respect a
project's compatibility guarantees or conventions. The goal is to measure
whether frontier coding agents make better choices with that context.

## Install

Requires Python 3.10+. The language pack may download grammars on first use.

```bash
pip install -e .
atlas index  path/to/repo      # builds .atlas/index.db (add --scip index.scip for compiler-exact wiring)
atlas serve  path/to/repo      # MCP over stdio (add --overlay DIR for external knowledge repo)
atlas serve  --http :8080 --track https://github.com/org/repo.git --branch main
atlas notes  check path/to/repo  # detect notes stale since verified_commit
atlas flags  list --open       # inspect open knowledge-gap flags
atlas curate path/to/repo --dry-run  # preview curator diff from flags/PRs/traces/stale notes
atlas requirements sync path/to/repo # optional: link GitHub Issues -> modules, PRs, files, symbols
```

See [`SPEC.md`](SPEC.md) for the v1 Codebase Memory Specification (2-layer
universal core + `.atlas/config.yaml` repo manifest + overlay/in-repo storage).

When serving over HTTP:
- MCP streamable HTTP endpoint: `http://host:8080/mcp`
- Health check (indexed commit SHA + timestamp): `GET /healthz`
- Federation manifest (repo URL, SHA, modules, scopes, note/stale counts): `GET /manifest`
- GitHub push webhook (HMAC-SHA256 via `ATLAS_WEBHOOK_SECRET`): `POST /webhook`
- Query a running HTTP server from the shell: `atlas query http://localhost:8080/mcp atlas_search query="session cookie"`
- Multi-repo hub mode (one server for many repos + overlays): `atlas serve --http :8080 --repos hub.yaml` (serves `GET /repos` and `/repos/<slug>/{mcp,manifest,healthz,webhook}`)
- Keep unadopted repos clean with external state storage: `--state-dir /var/lib/atlas/state` (or `ATLAS_STATE_DIR`)
- Container deployment: `ATLAS_TRACK_URL=https://github.com/org/repo.git docker compose up --build`

Claude Code:

```bash
claude mcp add atlas -- atlas serve /path/to/repo
```

VS Code / Copilot (`.vscode/mcp.json`):

```json
{ "servers": { "atlas": { "command": "atlas", "args": ["serve", "${workspaceFolder}"] } } }
```

Try a tool from the shell:

```bash
atlas query path/to/repo atlas_search query="session cookie"
```

## Demo: map Atlas itself

From a fresh clone of this repository:

```console
$ python -m pip install .
$ atlas index .
8 indexed, 0 unchanged, 0 removed in 0.0s
8 files, 910 loc, 63 symbols, 400 edges
index: /home/ubuntu/repos/atlas/.atlas/index.db

$ atlas query . atlas_search query=index_repo
1 symbol hits for 'index_repo':
- function index_repo  atlas/indexer.py:236

$ atlas query . atlas_dependents name=index_repo
4 dependents of 'index_repo':
- import from (module level)  atlas/cli.py:11
- call from cmd_index  atlas/cli.py:20
- import from (module level)  atlas/server.py:15
- call from Atlas.refresh  atlas/server.py:30

$ atlas index .
0 indexed, 8 unchanged, 0 removed in 0.0s
8 files, 910 loc, 63 symbols, 400 edges
index: /home/ubuntu/repos/atlas/.atlas/index.db
```

Search finds the definition; dependents points to the CLI and server callers.
The second index skips every unchanged file. Paths, counts, and timings are
from one local run and will vary with the checkout and machine.

## Tools

| Tool | Answers |
|---|---|
| `atlas_overview` | What is this repo? Languages, size, modules, team notes. Call first. |
| `atlas_search` | Where is anything about *X*? FTS over symbol names, signatures, docstrings, notes. |
| `atlas_symbol` | Where is *X* defined, what does it extend and call, how many places use it? |
| `atlas_dependents` | Who calls / imports / extends *X*? Check before changing it. |
| `atlas_module` | What is in this directory? Files, main symbols, imports. |
| `atlas_context` | Which rules apply here? What depends on this target, and what should I test? |
| `atlas_propose` | Submit a cited preference for review, without activating it. |
| `atlas_requirement` | Which modules, PRs and symbols are linked to an issue? |
| `atlas_note` | Record something the code doesn't say. Saved to `.atlas/notes/` in the repo. |
| `atlas_flag` | Flag `missing`, `wrong`, or `stale` knowledge in `.atlas/flags/` for a curator. |

## A decision before an edit

```bash
atlas query . atlas_context target=Atlas.refresh
atlas query . atlas_propose scope=atlas prefer="index_repo" avoid="a second indexing pipeline" \
  rationale="Keep CLI and server refresh behavior consistent" evidence="atlas/server.py:Atlas.refresh"
atlas curate . --stub --dry-run
```

The first call returns up to 4,000 characters. Use `file::qualname` for
ambiguous names. The second records a runtime flag. The third previews a
candidate in `.atlas/guardrails/` alongside any other curator edits. To
approve, review its sources, scope and tradeoffs, change `status: proposed`
to `status: active` in a PR and merge it. A proposal alone never authorizes
an exception. See the [guardrail contract](SPEC.md#34-team-guardrails).

## How it works

```mermaid
flowchart LR
    Source["Repository source"] --> Indexer["Tree-sitter indexer"]
    Indexer --> DB["SQLite + FTS5"]
    DB --> Tools["Atlas tools"]
    Notes["Git-tracked Markdown notes"] <--> Tools
    Tools <--> MCP["MCP server"] <--> Agent["Coding agent"]
    Tools <--> CLI["atlas query"]
    Agent -.->|reads matching files| Source
```

- **One extractor, many languages.** One extractor over tree-sitter node *types*
  (`class_declaration`, `function_definition`, `method_invocation`…), not a
  walker per language. Adding a language is one line in `EXTENSIONS`.
- **Incremental.** Every file is hashed; a reindex re-parses only what changed.
  The index records the git SHA it was built from.
- **Two layers of facts.** Machine-derived facts live in `.atlas/index.db`
  (gitignored, rebuilt anywhere). Human knowledge lives in
  `.atlas/notes/` and `.atlas/guardrails/` — versioned, reviewed in PRs, shared with the whole team,
  surviving any reindex. That is what makes the memory multiplayer: git is the
  coordination layer.

## Skills

Atlas ships with short skills that assume the map exists and do nothing else
(`skills/`). Drop them in `.claude/skills/` or your agent's equivalent.

## Roadmap

1. **Map** — this. Tree-sitter indexer, SQLite + FTS5, MCP server, notes. *(done)*
2. **Harness** — replay solved issues: check out the commit before the fix, give
   an agent the issue + Atlas, compare to the merged PR. Four arms: cheap model,
   cheap + Atlas, frontier, frontier + Atlas. Also measure tokens until the
   first correct file is touched. Dev set: `pallets/flask`, `google/gson`. *(done)*
3. **Server** — one Atlas per repo, tracking the remote, reindexing on push;
   every agent on the team connects to the same endpoint. *(done)*
4. **Knowledge factory** — working agents flag missing or wrong knowledge instead
   of rewriting it (`atlas_flag`, `atlas flags list`). A scheduled curator
   (`atlas curate`, `.github/workflows/curate.yml`) reviews flags, merged PRs,
   issues, and agent run traces, then proposes updates to notes and skills in a
   PR for maintainers to approve before merging. *(done)*
5. **Peers** — each Atlas publishes a manifest (repo, exposed modules, endpoint);
   an Atlas forwards queries for symbols it doesn't own to its peers, so a
   multi-repo system reads as one map.
6. **Requirements** — ingest requirement trackers and map them to code.

## Measured results

**Indexing.** Initial Phase 1 runs reported Flask (84 files, 0.4 s) and Gson
(266 files, 0.6 s). The self-index demo above is reproducible.

**Four-arm issue replay (Flask 2-task pilot).** Run via
`atlas bench --tasks bench/tasks/flask.yaml --arms all --limit 2 --max-turns 16`
using OpenRouter (`deepseek/deepseek-v4.1-flash` and `anthropic/claude-sonnet-5.5`).
Full JSONL and per-task breakdown: [bench/results/flask.md](bench/results/flask.md).

| Arm | Model | Pass | File F1 | Avg tokens | Tokens to 1st gold file | Avg wall (s) |
|---|---|---:|---:|---:|---:|---:|
| `cheap` | `deepseek/deepseek-v4.1-flash` | 0/2 | 0.00 | 132,581 | 6,823 | 31.2 |
| `cheap+atlas` | `deepseek/deepseek-v4.1-flash` | 0/2 | 0.00 | 129,450 | 9,966 | 82.5 |
| `frontier` | `anthropic/claude-sonnet-5.5` | 2/2 | 0.83 | 31,972 | 3,603 | 21.4 |
| `frontier+atlas` | `anthropic/claude-sonnet-5.5` | 2/2 | 0.83 | 35,384 | 6,352 | 22.2 |

To reproduce or run the full suites (`bench/tasks/flask.yaml`, `bench/tasks/gson.yaml`):

```bash
pip install -e '.[bench]'
export OPENROUTER_API_KEY=...
atlas bench --tasks bench/tasks/flask.yaml --arms all --limit 2
# Or without API keys (stub model, also covered in CI):
atlas bench --tasks bench/tasks/flask.yaml --arms all --limit 1 --dry-run
```

## License

[Apache-2.0](LICENSE)
