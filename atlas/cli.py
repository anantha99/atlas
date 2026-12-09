"""atlas CLI: index a repo, serve it over MCP, or query it from the shell."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from . import __version__
from .indexer import index_repo
from .server import DB_REL, build_server, main as serve_main
from .store import Store, open_store


def cmd_index(args: argparse.Namespace) -> None:
    repo = Path(args.repo).resolve()
    store = open_store(repo, DB_REL)
    t = time.time()
    res = index_repo(repo, store)
    s = store.stats()
    print(f"{res['indexed']} indexed, {res['unchanged']} unchanged, {res['removed']} removed "
          f"in {time.time() - t:.1f}s")
    print(f"{s['files']} files, {s['loc']:,} loc, {s['symbols']:,} symbols, {s['edges']:,} edges")
    print(f"index: {store.path}")


def cmd_serve(args: argparse.Namespace) -> None:
    serve_main(args.repo, args.transport)


def cmd_query(args: argparse.Namespace) -> None:
    """Call a tool from the shell — handy for debugging without an MCP client."""
    import asyncio
    server = build_server(Path(args.repo))
    kwargs = {}
    for kv in args.args:
        k, _, v = kv.partition("=")
        kwargs[k] = v
    if "limit" in kwargs:
        kwargs["limit"] = int(kwargs["limit"])
    if "about" in kwargs:
        kwargs["about"] = kwargs["about"].split(",")
    result = asyncio.run(server.call_tool(args.tool, kwargs))
    for item in getattr(result, "content", result):
        print(getattr(item, "text", item))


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
    a.set_defaults(fn=cmd_index)

    b = sub.add_parser("serve", help="run the MCP server (stdio by default)")
    b.add_argument("repo", nargs="?", default=".")
    b.add_argument("--transport", default="stdio", choices=["stdio", "sse", "streamable-http"])
    b.set_defaults(fn=cmd_serve)

    c = sub.add_parser("query", help="call a tool directly: atlas query . atlas_search query='session cookie'")
    c.add_argument("repo")
    c.add_argument("tool")
    c.add_argument("args", nargs="*")
    c.set_defaults(fn=cmd_query)

    sub.add_parser("bench", help="run the 4-arm issue replay benchmark")

    ns = p.parse_args(raw)
    ns.fn(ns)


if __name__ == "__main__":
    main(sys.argv[1:])
