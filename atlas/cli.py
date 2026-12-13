"""atlas CLI: index a repo, serve it over MCP, or query it from the shell."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from . import __version__
from .config import load_config, resolve_state_dir
from .curator import format_pr_body, run_curate
from .flags import load_flags
from .indexer import index_repo
from .notes import detect_stale_notes, load_notes
from .onboard import onboard_repo
from .requirements import sync_requirements
from .server import DB_REL, build_server, main as serve_main
from .store import Store, open_store
from .summaries import make_llm_summarizer, refresh_summaries
from .vectors import make_api_embedder


def cmd_index(args: argparse.Namespace) -> None:
    repo = Path(args.repo).resolve()
    state_root = resolve_state_dir(args.state_dir) or repo
    cfg = load_config(repo, overlay=args.overlay)
    store = open_store(state_root, DB_REL)
    t = time.time()
    res = index_repo(
        repo,
        store,
        scip_path=args.scip,
        config_test_command=cfg.test_command,
        strict=args.strict,
    )
    s = store.stats()
    print(f"{res['indexed']} indexed, {res['unchanged']} unchanged, {res['removed']} removed "
          f"in {time.time() - t:.1f}s")
    extra = []
    if res["scip_edges"]:
        extra.append(f"{res['scip_edges']:,} scip")
    if res["test_links"]:
        extra.append(f"{res['test_links']:,} test links")
    if res["cochange_pairs"]:
        extra.append(f"{res['cochange_pairs']:,} co-change pairs")
    inv = res.get("inventory") or {}
    if inv.get("total"):
        extra.append(
            f"inventory: {inv['total']} tracked ({inv['indexed']} indexed, "
            f"{inv['unindexed']} non-code, {inv['error']} errors)"
        )
    if res.get("stale_summaries"):
        extra.append(f"{res['stale_summaries']} stale summaries")
    suffix = f" ({', '.join(extra)})" if extra else ""
    print(f"{s['files']} files, {s['loc']:,} loc, {s['symbols']:,} symbols, {s['edges']:,} edges{suffix}")
    print(f"index: {store.path}")


def cmd_serve(args: argparse.Namespace) -> None:
    serve_main(
        args.repo,
        args.transport,
        http=args.http,
        track=args.track,
        branch=args.branch,
        interval=args.interval,
        workdir=args.workdir,
        overlay=args.overlay,
        state_dir=args.state_dir,
        repos_config=args.repos,
    )


def _query_http(url: str, tool: str, kwargs: dict) -> list[str]:
    import asyncio
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    endpoint = url.rstrip("/")
    if not endpoint.endswith("/mcp"):
        endpoint = endpoint + "/mcp"

    async def _run() -> list[str]:
        async with streamable_http_client(endpoint) as streams:
            read_stream, write_stream = streams[0], streams[1]
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                result = await session.call_tool(tool, kwargs)
                return [getattr(item, "text", str(item)) for item in getattr(result, "content", result)]

    return asyncio.run(_run())


def cmd_query(args: argparse.Namespace) -> None:
    """Call a tool from the shell — handy for debugging without an MCP client."""
    import asyncio

    kwargs = {}
    for kv in args.args:
        k, _, v = kv.partition("=")
        kwargs[k] = v
    if "limit" in kwargs:
        kwargs["limit"] = int(kwargs["limit"])
    if "about" in kwargs:
        kwargs["about"] = kwargs["about"].split(",")

    if args.repo.startswith(("http://", "https://")):
        for text in _query_http(args.repo, args.tool, kwargs):
            print(text)
        return

    server = build_server(Path(args.repo), overlay=args.overlay, state_dir=args.state_dir)
    result = asyncio.run(server.call_tool(args.tool, kwargs))
    for item in getattr(result, "content", result):
        print(getattr(item, "text", item))


def _sanitize_terminal(text: str) -> str:
    """Replace C0/C1 control characters so flag text cannot inject terminal escapes."""
    out = []
    for ch in text:
        code = ord(ch)
        if code < 0x20 or 0x7F <= code <= 0x9F:
            out.append(" " if ch in ("\t", "\r", "\n") else f"\\x{code:02x}")
        else:
            out.append(ch)
    return "".join(out)


def cmd_flags_list(args: argparse.Namespace) -> None:
    repo = Path(args.repo).resolve()
    flag_root = resolve_state_dir(args.state_dir) or repo
    flags = load_flags(flag_root, only_open=args.open)
    if not flags:
        print("No open flags." if args.open else "No flags.")
        return
    for f in flags:
        meta = [_sanitize_terminal(f.created_at)]
        if f.commit:
            meta.append(f"commit={_sanitize_terminal(f.commit[:12])}")
        if f.agent:
            meta.append(f"agent={_sanitize_terminal(f.agent)}")
        print(
            f"[{_sanitize_terminal(f.status)}] {_sanitize_terminal(f.kind):<7} "
            f"{_sanitize_terminal(f.target)}  — {_sanitize_terminal(f.detail)} "
            f"({', '.join(meta)}) [id={_sanitize_terminal(f.id)}]"
        )


def cmd_notes_list(args: argparse.Namespace) -> None:
    repo = Path(args.repo).resolve()
    notes = load_notes(repo, overlay=args.overlay, include_superseded=args.all)
    if not notes:
        print("No notes.")
        return
    stale_paths = {st.note.path for st in detect_stale_notes(repo, notes)}
    for n in notes:
        status = "stale" if n.path in stale_paths else n.status
        commit = f", commit={_sanitize_terminal(n.verified_commit[:12])}" if n.verified_commit else ""
        layer = f", layer={n.layer}" if args.overlay else ""
        print(
            f"[{_sanitize_terminal(status)}] {_sanitize_terminal(n.kind):<12} "
            f"{_sanitize_terminal(n.title)} ({_sanitize_terminal(n.path)}{commit}{layer})"
        )


def cmd_notes_check(args: argparse.Namespace) -> None:
    repo = Path(args.repo).resolve()
    notes = load_notes(repo, overlay=args.overlay)
    stale = detect_stale_notes(repo, notes)
    if not stale:
        print(f"All {len(notes)} note(s) up to date.")
        return
    for st in stale:
        files = f" [{', '.join(_sanitize_terminal(f) for f in st.changed_files)}]" if st.changed_files else ""
        print(
            f"[stale] {_sanitize_terminal(st.note.path)} — "
            f"{_sanitize_terminal(st.reason)}{files}"
        )
    if args.strict:
        raise SystemExit(1)


def cmd_curate(args: argparse.Namespace) -> None:
    import os

    repo = Path(args.repo).resolve()
    traces = Path(args.traces).resolve() if args.traces else None
    has_key = bool(
        os.environ.get("ATLAS_CURATOR_API_KEY")
        or os.environ.get("OPENROUTER_API_KEY")
        or os.environ.get("OPENAI_API_KEY")
    )
    use_stub = bool(args.stub or (args.dry_run and not has_key))
    res = run_curate(
        repo,
        since=args.since,
        traces_path=traces,
        dry_run=args.dry_run,
        use_stub=use_stub,
        model=args.model,
        base_branch=args.base,
        offline=args.offline,
        overlay=args.overlay,
        state_dir=args.state_dir,
    )
    if args.output and res.diff:
        Path(args.output).write_text(res.diff, encoding="utf-8")
    if args.dry_run:
        if not res.diff:
            print("No curator updates proposed.")
            return
        print(format_pr_body(res.proposal, prove_summary=res.prove_summary))
        print(res.diff, end="" if res.diff.endswith("\n") else "\n")
        return
    if not res.proposal.edits:
        print("No curator updates proposed.")
        return
    if res.pr_url:
        print(f"Opened curator PR: {res.pr_url} (branch: {res.branch})")
    else:
        print(f"Pushed curator branch: {res.branch} ({len(res.proposal.edits)} update(s))")


def cmd_requirements_sync(args: argparse.Namespace) -> None:
    repo = Path(args.repo).resolve()
    state_root = resolve_state_dir(args.state_dir) or repo
    store = open_store(state_root, DB_REL)
    if store.stats()["files"] == 0:
        index_repo(repo, store, log=lambda *_: None)
    t = time.time()
    res = sync_requirements(
        repo,
        store,
        provider_name=args.provider,
        repo_slug=args.repo_slug,
        state=args.state,
        limit=args.limit,
        overlay=args.overlay,
    )
    print(
        f"Synced {res['synced']} requirement(s) from {res['provider']} "
        f"({res['implemented']} implemented, {res['in_progress']} in_progress, "
        f"{res['unimplemented']} unimplemented; "
        f"{res['linked_files']} file(s), {res['linked_symbols']} symbol(s) linked) "
        f"in {time.time() - t:.1f}s"
    )
    print(f"index: {store.path}")


def cmd_requirements_list(args: argparse.Namespace) -> None:
    repo = Path(args.repo).resolve()
    state_root = resolve_state_dir(args.state_dir) or repo
    store = open_store(state_root, DB_REL)
    rows = store.list_requirements(status=args.status, limit=args.limit)
    if not rows:
        print("No requirements synced." if not args.status else f"No requirements with status '{args.status}'.")
        return
    for r in rows:
        details = store.requirement_details(r["id"])
        mods = f" [{', '.join(_sanitize_terminal(m) for m in details['modules'][:4])}]" if details["modules"] else ""
        print(
            f"[{_sanitize_terminal(r['status']):<13}] "
            f"{_sanitize_terminal(r['provider'])}#{_sanitize_terminal(r['external_id'])} "
            f"{_sanitize_terminal(r['title'])} ({_sanitize_terminal(r['state'])}){mods}"
        )


def cmd_memory_refresh(args: argparse.Namespace) -> None:
    repo = Path(args.repo).resolve()
    state_root = resolve_state_dir(args.state_dir) or repo
    cfg = load_config(repo, overlay=args.overlay)
    store = open_store(state_root, DB_REL)
    if store.stats()["files"] == 0 or not args.no_index:
        index_repo(
            repo,
            store,
            log=lambda *_: None,
            config_test_command=cfg.test_command,
            strict=args.strict,
        )
    summarizer = make_llm_summarizer(model=args.model) if args.llm else None
    embedder = make_api_embedder(model=args.embed_model) if args.embed_api else None
    notes = load_notes(repo, overlay=args.overlay)
    t = time.time()
    res = refresh_summaries(
        repo,
        store,
        cfg,
        summarizer=summarizer,
        embedder=embedder,
        index_vectors=not args.no_vectors,
        notes=notes,
        force=args.force,
        include_tests=args.include_tests,
    )
    parts = [
        f"{lvl}={res['by_level'][lvl]['refreshed']}/{res['by_level'][lvl]['refreshed'] + res['by_level'][lvl]['unchanged']}"
        for lvl in ("symbol", "file", "feature", "repo")
    ]
    vec = res.get("vectors") or {}
    vec_str = f"; vectors={vec.get('embedded', 0)} embedded ({vec.get('model', '')})" if vec else ""
    print(
        f"Refreshed {res['refreshed']} summary/summaries ({res['unchanged']} unchanged, "
        f"{res['removed']} removed; {', '.join(parts)}{vec_str}) in {time.time() - t:.1f}s"
    )
    print(f"index: {store.path}")


def cmd_memory_onboard(args: argparse.Namespace) -> None:
    repo = Path(args.repo).resolve()
    state_root = resolve_state_dir(args.state_dir) or repo
    cfg = load_config(repo, overlay=args.overlay)
    store = open_store(state_root, DB_REL)
    summarizer = make_llm_summarizer(model=args.model) if args.llm else None
    embedder = make_api_embedder(model=args.embed_model) if args.embed_api else None
    t = time.time()
    res = onboard_repo(
        repo,
        store,
        cfg,
        summarizer=summarizer,
        embedder=embedder,
        overlay=args.overlay,
        strict=args.strict,
        include_tests=args.include_tests,
        write_proposals=args.write_proposals,
        proposal_root=state_root if args.state_dir else repo,
    )
    inv = res["index"].get("inventory") or {}
    mem = res["memory"]
    print(
        f"Onboarded {repo.name} in {time.time() - t:.1f}s: "
        f"{inv.get('total', 0)} tracked files ({inv.get('indexed', 0)} indexed, {inv.get('error', 0)} errors), "
        f"{mem['refreshed']} summaries refreshed, {len(res['discovered_guardrails'])} proposed guardrail(s) discovered."
    )
    if res["hot_files"]:
        top = ", ".join(h["path"] for h in res["hot_files"][:5])
        print(f"Hot files: {top}")
    if res["written_proposals"]:
        print("Written proposals (status: proposed): " + ", ".join(res["written_proposals"]))
    print(f"index: {store.path}")


def cmd_memory_status(args: argparse.Namespace) -> None:
    repo = Path(args.repo).resolve()
    state_root = resolve_state_dir(args.state_dir) or repo
    store = open_store(state_root, DB_REL)
    stats = store.summary_stats()
    inv = store.inventory_stats()
    vstats = store.vector_stats()
    print(
        f"Summaries: {stats['total']} total ({stats['current']} current, {stats['stale']} stale)"
    )
    if vstats["total"]:
        models = ", ".join(f"{m} ({c})" for m, c in sorted(vstats["by_model"].items()))
        print(f"Vectors: {vstats['total']} ({models})")
    if inv["total"]:
        print(
            f"Inventory: {inv['total']} tracked ({inv['indexed']} indexed, "
            f"{inv['unindexed']} non-code, {inv['error']} errors)"
        )
    rows = store.list_summaries(
        level=args.level or "",
        status="stale" if args.stale else "",
        limit=args.limit,
    )
    for r in rows:
        vsha = _sanitize_terminal((r["verified_commit"] or "?")[:12])
        reason = f" — {_sanitize_terminal(r['stale_reason'])}" if r["status"] == "stale" and r["stale_reason"] else ""
        print(
            f"[{_sanitize_terminal(r['status']):<7}] {_sanitize_terminal(r['level']):<7} "
            f"{_sanitize_terminal(r['target'])} (verified {vsha}{reason})"
        )
    if args.strict and (stats["stale"] > 0 or inv["error"] > 0):
        raise SystemExit(1)


def _run_bench(bench_args: list[str]) -> None:
    try:
        from harness.runner import bench_main
    except ImportError as exc:
        raise SystemExit(
            "Benchmark dependencies not installed. Run: pip install -e '.[bench]'"
        ) from exc
    bench_main(bench_args)


def main(argv: list[str] | None = None) -> None:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] == "bench":
        _run_bench(raw[1:])
        return

    p = argparse.ArgumentParser(prog="atlas", description="A map of your codebase, over MCP.")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("index", help="build or refresh the index")
    a.add_argument("repo", nargs="?", default=".")
    a.add_argument("--scip", default=None, help="optional .scip protobuf index for compiler-exact wiring")
    a.add_argument("--overlay", default=None, help="optional external knowledge overlay repo/directory")
    a.add_argument("--state-dir", default=None, help="store index.db outside the repo (keeps unadopted repos clean)")
    a.add_argument("--strict", action="store_true", help="fail non-zero if any tracked file fails extraction")
    a.set_defaults(fn=cmd_index)

    b = sub.add_parser("serve", help="run the MCP server (stdio by default, or --http :PORT)")
    b.add_argument("repo", nargs="?", default=".")
    b.add_argument("--transport", default="stdio", choices=["stdio", "sse", "streamable-http"])
    b.add_argument("--http", default=None, metavar="[HOST]:PORT", help="serve streamable HTTP MCP, /healthz, /manifest, and /webhook")
    b.add_argument("--track", default=None, metavar="GIT_URL", help="clone and track a remote git repo")
    b.add_argument("--branch", default="main", help="branch to track with --track (default: main)")
    b.add_argument("--interval", type=float, default=60.0, help="poll interval in seconds with --track (0 to disable)")
    b.add_argument("--workdir", default=None, help="local checkout directory for --track")
    b.add_argument("--overlay", default=None, help="optional external knowledge overlay repo/directory")
    b.add_argument("--state-dir", default=None, help="store index.db and runtime flags outside the repo")
    b.add_argument("--repos", default=None, metavar="HUB_YAML", help="serve multiple repos from one HTTP hub manifest")
    b.set_defaults(fn=cmd_serve)

    c = sub.add_parser("query", help="call a tool directly: atlas query . atlas_search query='session cookie'")
    c.add_argument("repo")
    c.add_argument("tool")
    c.add_argument("args", nargs="*")
    c.add_argument("--overlay", default=None, help="optional external knowledge overlay repo/directory")
    c.add_argument("--state-dir", default=None, help="external state directory for index.db and flags")
    c.set_defaults(fn=cmd_query)

    n = sub.add_parser("notes", help="inspect curated notes and check for staleness")
    n_sub = n.add_subparsers(dest="notes_cmd", required=True)
    nl = n_sub.add_parser("list", help="list notes")
    nl.add_argument("repo", nargs="?", default=".")
    nl.add_argument("--overlay", default=None, help="optional external knowledge overlay repo/directory")
    nl.add_argument("--all", action="store_true", help="include superseded notes")
    nl.set_defaults(fn=cmd_notes_list)
    nc = n_sub.add_parser("check", help="check notes for staleness against verified_commit")
    nc.add_argument("repo", nargs="?", default=".")
    nc.add_argument("--overlay", default=None, help="optional external knowledge overlay repo/directory")
    nc.add_argument("--strict", action="store_true", help="exit non-zero if any stale notes are found")
    nc.set_defaults(fn=cmd_notes_check)

    d = sub.add_parser("flags", help="inspect knowledge-gap flags recorded by agents")
    d_sub = d.add_subparsers(dest="flags_cmd", required=True)
    dl = d_sub.add_parser("list", help="list recorded flags")
    dl.add_argument("repo", nargs="?", default=".")
    dl.add_argument("--open", action="store_true", help="show only open flags")
    dl.add_argument("--state-dir", default=None, help="external state directory where runtime flags are stored")
    dl.set_defaults(fn=cmd_flags_list)

    e = sub.add_parser("curate", help="draft notes, skills and proposed guardrails from repo evidence")
    e.add_argument("repo", nargs="?", default=".")
    e.add_argument("--since", default=None, help="git SHA or ISO date (YYYY-MM-DD) to scope changes")
    e.add_argument("--traces", default=None, help="optional path to agent run traces JSONL")
    e.add_argument("--dry-run", action="store_true", help="print proposed diff without mutating git")
    e.add_argument("--stub", action="store_true", help="use deterministic offline stub curator")
    e.add_argument("--model", default=None, help="override curator LLM model name")
    e.add_argument("--base", default="main", help="base branch for the curator PR (default: main)")
    e.add_argument("--output", default=None, help="optional path to write the unified diff patch")
    e.add_argument("--offline", action="store_true", help="skip GitHub API and use local git log")
    e.add_argument("--overlay", default=None, help="optional external knowledge overlay repo/directory")
    e.add_argument("--state-dir", default=None, help="external state directory where runtime flags are stored")
    e.set_defaults(fn=cmd_curate)

    r = sub.add_parser("requirements", help="sync and inspect requirements linked to code")
    r_sub = r.add_subparsers(dest="req_cmd", required=True)
    rs = r_sub.add_parser("sync", help="sync issues/requirements from a tracker into index.db")
    rs.add_argument("repo", nargs="?", default=".")
    rs.add_argument("--provider", default="github", help="requirements provider (default: github)")
    rs.add_argument("--repo-slug", default=None, help="override tracker repo identifier (e.g. owner/repo)")
    rs.add_argument("--state", default="all", choices=["all", "open", "closed"], help="issue state filter (default: all)")
    rs.add_argument("--limit", type=int, default=100, help="max requirements to fetch (default: 100)")
    rs.add_argument("--overlay", default=None, help="optional external knowledge overlay repo/directory")
    rs.add_argument("--state-dir", default=None, help="external state directory for index.db")
    rs.set_defaults(fn=cmd_requirements_sync)
    rl = r_sub.add_parser("list", help="list synced requirements")
    rl.add_argument("repo", nargs="?", default=".")
    rl.add_argument("--status", default=None, choices=["implemented", "in_progress", "unimplemented"])
    rl.add_argument("--limit", type=int, default=50)
    rl.add_argument("--state-dir", default=None, help="external state directory for index.db")
    rl.set_defaults(fn=cmd_requirements_list)

    m = sub.add_parser("memory", help="build and inspect 4-level hierarchical codebase memory")
    m_sub = m.add_subparsers(dest="memory_cmd", required=True)
    mr = m_sub.add_parser("refresh", help="incrementally refresh stale or missing summaries bottom-up")
    mr.add_argument("repo", nargs="?", default=".")
    mr.add_argument("--llm", action="store_true", help="use an OpenAI-compatible model for plain-language summaries")
    mr.add_argument("--model", default=None, help="override model name when --llm is set")
    mr.add_argument("--embed-api", action="store_true", help="use an OpenAI-compatible embeddings API instead of local vectors")
    mr.add_argument("--embed-model", default=None, help="override embedding model name when --embed-api is set")
    mr.add_argument("--no-vectors", action="store_true", help="skip indexing vector recall embeddings")
    mr.add_argument("--force", action="store_true", help="rebuild all summaries even if hashes match")
    mr.add_argument("--include-tests", action="store_true", help="also summarize test files and test symbols")
    mr.add_argument("--no-index", action="store_true", help="skip refreshing the code index before summarizing")
    mr.add_argument("--strict", action="store_true", help="fail non-zero if indexing hits any extraction error")
    mr.add_argument("--overlay", default=None, help="optional external knowledge overlay repo/directory")
    mr.add_argument("--state-dir", default=None, help="external state directory for index.db")
    mr.set_defaults(fn=cmd_memory_refresh)
    mo = m_sub.add_parser("onboard", help="brownfield onboarding: scan, rank hot spots, build memory + vectors, and discover proposed guardrails")
    mo.add_argument("repo", nargs="?", default=".")
    mo.add_argument("--llm", action="store_true", help="use an OpenAI-compatible model for plain-language summaries")
    mo.add_argument("--model", default=None, help="override model name when --llm is set")
    mo.add_argument("--embed-api", action="store_true", help="use an OpenAI-compatible embeddings API instead of local vectors")
    mo.add_argument("--embed-model", default=None, help="override embedding model name when --embed-api is set")
    mo.add_argument("--include-tests", action="store_true", help="also summarize test files and test symbols")
    mo.add_argument("--write-proposals", action="store_true", help="write discovered config rules to .atlas/guardrails/ as status: proposed")
    mo.add_argument("--strict", action="store_true", help="fail non-zero if indexing hits any extraction error")
    mo.add_argument("--overlay", default=None, help="optional external knowledge overlay repo/directory")
    mo.add_argument("--state-dir", default=None, help="external state directory for index.db")
    mo.set_defaults(fn=cmd_memory_onboard)
    ms = m_sub.add_parser("status", help="show hierarchical summary coverage and staleness")
    ms.add_argument("repo", nargs="?", default=".")
    ms.add_argument("--stale", action="store_true", help="list only stale summaries")
    ms.add_argument("--level", default=None, choices=["symbol", "file", "feature", "repo"])
    ms.add_argument("--limit", type=int, default=50)
    ms.add_argument("--strict", action="store_true", help="exit non-zero if any summaries are stale or inventory has errors")
    ms.add_argument("--state-dir", default=None, help="external state directory for index.db")
    ms.set_defaults(fn=cmd_memory_status)

    sub.add_parser("bench", help="run the 4-arm issue replay benchmark")

    ns = p.parse_args(raw)
    ns.fn(ns)


if __name__ == "__main__":
    main(sys.argv[1:])
