# Atlas

**A map of any codebase, served over MCP, shared by everyone who works on it.**

Atlas indexes a repository with tree-sitter into a small SQLite map — files,
symbols, call/import/extends edges, and human notes — and exposes it to coding
agents (Claude Code, Copilot, Cursor, anything that speaks MCP) through six
tools. The agent asks Atlas *where* things are, then reads the files itself.

Atlas is a map, not the territory. It does not run workflows, analyse logs, or
write code. Those are agent skills; Atlas is what the skills consult.

## Why

A coding agent on an unfamiliar repo spends most of its tokens grepping and
reading the wrong files. A map removes that. The bet: a cheap model with Atlas
resolves issues about as well as a frontier model without it, at a fraction of
the cost. The benchmark in the roadmap below is how we check.

## Install

```bash
pip install -e .
atlas index  path/to/repo      # builds .atlas/index.db (incremental after the first run)
atlas serve  path/to/repo      # MCP over stdio
```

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

## Tools

| Tool | Answers |
|---|---|
| `atlas_overview` | What is this repo? Languages, size, modules, team notes. Call first. |
| `atlas_search` | Where is anything about *X*? FTS over symbol names, signatures, docstrings, notes. |
| `atlas_symbol` | Where is *X* defined, what does it extend and call, how many places use it? |
| `atlas_dependents` | Who calls / imports / extends *X*? Check before changing it. |
| `atlas_module` | What is in this directory? Files, main symbols, imports. |
| `atlas_note` | Record something the code doesn't say. Saved to `.atlas/notes/` in the repo. |

Output is compact plain text, chosen for small models.

## How it works

- **Any language.** One extractor over tree-sitter node *types*
  (`class_declaration`, `function_definition`, `method_invocation`…), not a
  walker per language. Adding a language is one line in `EXTENSIONS`.
- **Incremental.** Every file is hashed; a reindex re-parses only what changed.
  The index records the git SHA it was built from.
- **Two layers of facts.** Machine-derived facts live in `.atlas/index.db`
  (gitignored, rebuilt anywhere). Human facts live as Markdown in
  `.atlas/notes/` — versioned, reviewed in PRs, shared with the whole team,
  surviving any reindex. That is what makes the memory multiplayer: git is the
  coordination layer.
- **Small tool surface.** Six tools, each answering one question, so a weak
  model can't get lost in them.

## Skills

Atlas ships with short skills that assume the map exists and do nothing else
(`skills/`). Drop them in `.claude/skills/` or your agent's equivalent.

## Roadmap

1. **Map** — this. Tree-sitter indexer, SQLite + FTS5, MCP server, notes. *(done)*
2. **Harness** — replay solved issues: check out the commit before the fix, give
   an agent the issue + Atlas, compare to the merged PR. Four arms: cheap model,
   cheap + Atlas, frontier, frontier + Atlas. Also measure tokens until the
   first correct file is touched. Dev set: `pallets/flask`, `google/gson`.
3. **Server** — one Atlas per repo, tracking the remote, reindexing on push;
   every agent on the team connects to the same endpoint.
4. **Peers** — each Atlas publishes a manifest (repo, exposed modules, endpoint);
   an Atlas forwards queries for symbols it doesn't own to its peers, so a
   multi-repo system reads as one map.
5. **Requirements** — ingest requirement trackers and map them to code.

## Status

Phase 1 verified on flask (84 files, 0.4 s) and gson (266 files, 0.6 s).

## License

Apache-2.0
