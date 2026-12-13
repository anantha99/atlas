# Atlas Codebase Memory Specification (v1)

**Format:** `atlas.codebase.memory`
**Version:** `1`
**Status:** Draft v1 open specification

This document defines the portable, Git-native file formats and curation
contract used by Atlas so that coding agents (Claude Code, Cursor, Codex,
Copilot, LangChain Deep Agents, Devin) and knowledge hubs can share live,
verifiable codebase memory across any repository without vendor lock-in.

---

## 1. Design Principles

1. **Two-layer architecture (Universal Core + Repo-Personalized Layer):**
   - **Layer 1 (Universal Core)** is small and identical across every codebase:
     Markdown notes with YAML frontmatter, `agentskills.io`-compliant
     `SKILL.md` files, and append-only JSONL knowledge-gap signals.
   - **Layer 2 (Repo-Personalized Manifest)** lives in `.atlas/config.yaml` and
     lets each codebase define its own note categories, architectural scopes,
     curator policy, and test/prove command without breaking universal parsers.
2. **Canonical knowledge vs. derived/runtime state:**
   - Curated notes (`.atlas/notes/*.md`), skills (`skills/*/SKILL.md`), and
     `.atlas/guardrails/*.yaml` and `.atlas/config.yaml` are canonical, human-reviewable Git artifacts.
   - The tree-sitter index (`.atlas/index.db`), embeddings, and runtime agent
     traces are derived/ephemeral state and are never committed.
3. **Two-tier storage (External Overlay + In-Repo):**
   - **Overlay mode (`--overlay <dir>` or `ATLAS_OVERLAY`):** Curated memory
     lives in a separate Git repository (like DefinitelyTyped `@types/*`),
     enabling day-1 support for open-source repos without modifying upstream.
   - **In-repo mode:** Maintainers commit the exact same `.atlas/` and
     `skills/` layout inside their repository.
   - **Precedence:** When both exist, in-repo files override overlay files on
     a per-path basis (`.atlas/config.yaml`, `.atlas/notes/<path>`,
     `skills/<name>/SKILL.md`).
4. **Deterministic staleness detection:**
   - Every note may declare `verified_commit` (git SHA) and path/glob targets
     in `about`. Any tool can check `git diff <verified_commit>..HEAD` against
     `about` to detect silent code drift automatically.

---

## 2. Directory Layout

```text
<repo-or-overlay-root>/
├── .atlas/
│   ├── config.yaml           # Optional Layer 2 repo manifest
│   ├── guardrails/
│   │   └── <slug>.yaml       # One team decision per file
│   ├── notes/
│   │   └── <slug>.md         # Curated domain notes (v1 YAML frontmatter)
│   ├── flags/
│   │   └── flags.jsonl       # Runtime/local knowledge-gap signals (optional in Git)
│   └── index.db              # Derived SQLite+FTS5 code map (gitignored)
└── skills/
    └── <skill-name>/
        └── SKILL.md          # Agent Skills (agentskills.io) workflow playbook
```

---

## 3. Layer 1 — Universal Core

### 3.1 Domain Notes (`.atlas/notes/*.md`)

Schema: [`schemas/note-frontmatter.schema.json`](schemas/note-frontmatter.schema.json)

Each note is a UTF-8 Markdown file with a YAML frontmatter block fenced by
`---`:

```markdown
---
schema_version: 1
kind: invariant
about:
  - src/flask/sansio/blueprints.py
  - Blueprint.register
sources:
  - pr:#4821
  - commit:a1b2c3d
verified_commit: a1b2c3d
status: active
updated_at: 2026-12-10T10:00:00Z
meta:
  owner: maintainers
---

# Blueprint URL prefix handling

Never mutate `Blueprint.url_prefix` during registration; combine prefixes
inside `BlueprintSetupState` so the same blueprint can be registered multiple
times.
```

| Field | Required | Type | Description |
|---|---|---|---|
| `schema_version` | Yes | integer (`1`) | Spec version for this note. |
| `kind` | No (default `"note"`) | string | Bounded category: defaults to `architecture`, `decision`, `invariant`, `gotcha`, `deprecation` (extensible via `.atlas/config.yaml`). |
| `about` | Yes | list of strings | Symbols, repo-relative file/directory paths, or globs this note applies to. |
| `sources` | No (required for curator edits) | list of strings | Provenance citations (`pr:#N`, `issue:#N`, `commit:<sha>`, `flag:<id>`, `stale:<path>`, `trace:<id>`). |
| `verified_commit` | No | string (7–40 hex) | Git commit SHA when this note was last verified against the codebase. |
| `status` | No (default `"active"`) | enum | `active`, `stale`, or `superseded`. Superseded notes are hidden from active serving by default. |
| `supersedes` | No | string | Optional path of an earlier note replaced by this note. |
| `updated_at` | No | string (ISO 8601) | Last update timestamp in UTC. |
| `meta` | No | object | Free-form repo-specific metadata (`owner`, `adr`, `severity`, etc.), preserved verbatim by parsers. |

**Backward compatibility:** Legacy notes without YAML frontmatter (`# Title` +
`about: a, b`) remain valid and are parsed with `schema_version: 1`,
`kind: "note"`, and `status: "active"`.

### 3.2 Skills (`skills/<name>/SKILL.md`)

Skills follow the open **Agent Skills (`agentskills.io`)** specification:

- Directory name `<name>` is kebab-case (`^[a-z0-9][a-z0-9-]*$`).
- `SKILL.md` starts with YAML frontmatter carrying `name` and `description`,
  plus optional `version` (semver) and `updated_at` (ISO 8601), followed by
  the workflow instructions in Markdown.
- Optional sibling directories (`scripts/`, `references/`, `assets/`) are
  preserved untouched.

### 3.3 Knowledge-Gap Flags (`.atlas/flags/flags.jsonl`)

Schema: [`schemas/flag.schema.json`](schemas/flag.schema.json)

Append-only UTF-8 JSON Lines (LF-delimited). Each line is either a flag event
or a status-update record sharing the same `id`:

```json
{"id":"f_01abc","kind":"stale","target":"Blueprint.register","detail":"Prefix merge moved to BlueprintSetupState","created_at":"2026-12-10T10:00:00+00:00","status":"open","commit":"a1b2c3d","agent":"claude-code"}
{"id":"f_01abc","status":"resolved","resolved_at":"2026-12-10T12:00:00+00:00"}
```

When serving in overlay mode or on a shared hub, flags may stay in the local or
server runtime store instead of being committed to upstream Git history.

### 3.4 Team guardrails

Schema: [`schemas/guardrail.schema.json`](schemas/guardrail.schema.json).
This is an additive extension; no manifest upgrade or separate database is required.
Example `.atlas/guardrails/http-client.yaml`:

```yaml
schema_version: 1
scope: src/api
severity: must
prefer: shared client
avoid: raw requests
rationale: Preserve the project's timeout policy
sources: ["pr:#42", "code:src/api/client.py"]
status: active
```

- All fields are required. Use distinct, single-line options. `scope` is `'*'`
  (global), an exact repository-relative file, a directory prefix on a path
  boundary, or a configured scope label matching a path segment or file stem.
  Rules load from the overlay then repo, with repo filenames winning.
- `atlas_context(target)` accepts a symbol, `file::qualname`, file, directory
  or configured scope. For unindexed files and directories sharing a name
  with a symbol or scope, use `./name` to select the path. Check each
  file separately for narrower rules. Active `must` rules take precedence over
  `prefer` defaults. Directly reversed options are compared ignoring case;
  conflicting mandatory rules, invalid policy or oversized policy require a
  human check. Natural-language equivalence is not inferred. The coding agent
  applies the rules; Atlas does not enforce them against diffs.
- The bundle distinguishes syntax and SCIP references. Linked tests and
  co-changes are leads, not coverage or proof. Notes marked stale require
  verification. Requirements appear only when linked. The 4,000-character
  limit prioritizes policy over supporting evidence.
- `atlas_propose(scope, prefer, avoid, rationale, evidence, severity="prefer")`
  records a `preference` flag under the runtime state root. Its target is
  the scope and its detail is JSON with the other fields. A flag is not policy.
- `atlas curate` groups matching options, cites their sources and creates
  **proposed** rules only. The model cannot write guardrails. A human must
  review and set `status: active` in Git. Merging a proposed file without
  changing the status leaves it inactive. Re-querying reads current files.
- Discovery is deliberately limited: sample the first 500 sorted Python/Java
  files (at most 256 KB each) for sibling import patterns (`httpx` vs
  `requests`, `pytest` vs `unittest`, JUnit Jupiter vs JUnit 4 `Test`).
  Three or more matching files with no sampled alternative suggest a candidate.
  Online GitHub curation also checks up to 100 recent inline comments on
  recently merged PRs in the change sample for explicit statements such as
  “We prefer X over Y because Z.” These are suggestions, not votes or proof
  of consensus. `--stub` and `--offline` skip GitHub.

---

## 4. Layer 2 — Repo-Personalized Manifest (`.atlas/config.yaml`)

Schema: [`schemas/config.schema.json`](schemas/config.schema.json)

```yaml
spec_version: 1
repo: pallets/flask
note_kinds:
  - architecture
  - decision
  - invariant
  - gotcha
  - deprecation
scopes:
  - routing
  - blueprints
  - cli
test_command: pytest
curator:
  drop_one_off_noise: true
  require_citations: true
meta:
  maintainer_guide: CONTRIBUTING.md
```

| Field | Required | Type | Description |
|---|---|---|---|
| `spec_version` | Yes | integer (`1`) | Must be `1`. |
| `repo` | No | string | Canonical `owner/repo` identifier. |
| `note_kinds` | No | list of strings | Custom note categories allowed in addition to the core defaults. |
| `scopes` | No | list of strings | Domain/subsystem labels surfaced in `atlas_overview` and curator prompts. |
| `peers` | No | list of strings or `{url}` | Peer Atlas server/manifest URLs (or `hub://<slug>` inside a multi-repo hub) queried on local misses. Also loaded from `.atlas/peers.yaml` as fallback. |
| `test_command` | No | string | Verification command for replay/prove workflows. |
| `curator` | No | object | Repo-specific curator guidance and policy hints. |
| `meta` | No | object | Free-form repo metadata. |

---

## 5. Staleness Detection & Curation Contract

1. **Staleness detection (`atlas notes check`):**
   - A note is stale if its frontmatter sets `status: stale`, **or** if it sets
     `verified_commit` and `git diff --name-only <verified_commit>..HEAD`
     touches any file, directory, or glob listed in `about`.
2. **Curator guardrails (`atlas curate`):**
   - Model edits are limited to `.atlas/notes/*.md` and `skills/*/SKILL.md`.
     Deterministic discovery may additionally create new, inactive
     `.atlas/guardrails/preference-<digest>.yaml` files (with symlink
     confinement inside the write root).
   - Every proposed edit must cite at least one source (`flag:`, `stale:`,
     `pr:`, `issue:`, `commit:`, `review:`, `code:` or `trace:`).
   - Potential contradictions with existing notes must carry an explicit
     conflict warning rather than silently overwriting truth.
   - Never pushes to protected branches (`main`/`master`); changes are proposed
     on a new branch as a reviewable PR (against the overlay repo when
     `--overlay` is set, or the target repo otherwise).
   - Optional pluggable `trace_loader` and `prove_fn` hooks allow external
     backends (such as LangSmith Tracing/Experiments or `atlas bench`) without
     requiring any hosted service in the core spec.

---

## 6. Hierarchical Codebase Memory & MR-Synced Evolution

Atlas organizes codebase understanding into **four abstraction levels**
(`repo` → `feature` → `file` → `symbol`) where each level summarizes the layer
below it and links back to its children (many-to-many, so a shared file can
belong to multiple features without duplicating its explanation):

1. **Deterministic file accounting (100% coverage):**
   - `atlas index` accounts for every non-ignored tracked file in
     `file_inventory` as `indexed` (supported code), `unindexed` (explicitly
     classified as `config`, `docs`, `migration`, `asset`, or `other`), or
     `error` (with the exact failure reason). Silent skips are forbidden;
     `atlas index --strict` exits non-zero if any code file fails extraction.
   - Language parsers are isolated per thread (`threading.local`) so concurrent
     indexing never shares a mutable tree-sitter parser instance.
2. **Hash-pinned bottom-up summaries (`summaries`, `summary_links`, `summary_history`):**
   - Each summary stores its `content_hash` (the SHA-1 of the underlying symbol
     source slice, file contents, or child summary hashes), `verified_commit`,
     verified `citations`, explicit `unknowns` (e.g. `reason unknown` rather
     than guessing), and `status` (`current` | `stale`).
   - Material updates append to `summary_history` with the commit SHA and change
     note so contributors can see how a feature or contract evolved.
3. **Dirty-bit staleness propagation on every merged MR:**
   - Every `atlas index` (including branch sync / push webhooks in `atlas serve`)
     recomputes symbol and file hashes and checks cited targets.
   - Any modified or deleted symbol/file flips to `status: stale`, and staleness
     propagates upward through `summary_links` (`symbol` → `file` → `feature` →
     `repo`). Untouched siblings remain `current`.
   - Atlas never presents a stale summary as current: `atlas_context` and
     `atlas_memory` always surface `[STALE]` plus the last `verified_commit`.
4. **Incremental bottom-up refresh (`atlas memory refresh`):**
   - Refreshes only missing or `stale` nodes strictly bottom-up
     (`symbol` → `file` → `feature` → `repo`), validating citations before
     marking nodes `current`.
   - Supports a zero-dependency deterministic baseline synthesizer and an
     optional LLM summarizer for richer plain-language explanations.
5. **Evolution & optional hybrid recall:**
   - Replaced guardrails and decisions should be marked `superseded` rather than
     silently erased, so agents distinguish current policy from legacy patterns.
   - Summary text is indexed in `summaries_fts` (FTS5) for plain-language
     lookup; an optional local embedding index over summaries may be layered on
     top for conceptual vector recall without changing the source-of-truth
     tables.

