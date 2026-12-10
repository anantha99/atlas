"""Single-server multi-repo Atlas hub.

Mounts multiple repositories (each with its own optional overlay, git tracker,
and external state directory) behind one Starlette ASGI app:

- ``GET /healthz`` — hub-level health check
- ``GET /repos`` — catalog of all mounted repo manifests
- ``/repos/<slug>/mcp`` — streamable HTTP MCP endpoint for ``<slug>``
- ``/repos/<slug>/manifest`` — v1 manifest for ``<slug>``
- ``/repos/<slug>/healthz`` — repo health check
- ``/repos/<slug>/peer/query`` — peer query endpoint
- ``/repos/<slug>/webhook`` — GitHub push webhook
"""

from __future__ import annotations

import contextlib
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from .config import resolve_state_dir
from .federation import DEFAULT_PEER_TIMEOUT, PeerResult
from .server import Atlas, build_http_app
from .tracker import RepoTracker, default_workdir_for

_VALID_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")
_RESERVED_EXACT_SUFFIXES: tuple[tuple[str, ...], ...] = (
    ("mcp",),
    ("manifest",),
    ("healthz",),
    ("webhook",),
    ("peer",),
    ("peer", "query"),
)


def _check_slug_conflicts(slugs: list[str]) -> None:
    """Reject nested slugs whose mount path would intercept a parent slug's reserved endpoints."""
    slug_set = set(slugs)
    for slug in slugs:
        parts = tuple(slug.split("/"))
        for idx in range(1, len(parts)):
            parent = "/".join(parts[:idx])
            if parent not in slug_set:
                continue
            remainder = parts[idx:]
            if remainder in _RESERVED_EXACT_SUFFIXES:
                sub = "/".join(remainder)
                raise ValueError(
                    f"Hub repo slug {slug!r} conflicts with reserved endpoint "
                    f"'/repos/{parent}/{sub}' of parent slug {parent!r}."
                )


def _slug_state_dir(root: Path, slug: str) -> Path:
    """Derive a collision-free per-slug subdirectory under ``root``."""
    digest = hashlib.sha256(slug.encode("utf-8")).hexdigest()[:12]
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", slug).strip("-")[:40] or "repo"
    return root.resolve() / f"{safe}-{digest}"


@dataclass
class HubRepoSpec:
    slug: str
    path: Path | None = None
    track: str | None = None
    branch: str = "main"
    overlay: Path | None = None
    state_dir: Path | None = None
    webhook_secret: str | None = None


@dataclass
class MountedRepo:
    spec: HubRepoSpec
    atlas: Atlas
    app: Any
    tracker: RepoTracker | None = None


_RESERVED_TERMINAL_SEGMENTS = frozenset({"mcp", "manifest"})


def _validate_slug(slug: str) -> str:
    clean = slug.strip().strip("/")
    parts = clean.split("/") if clean else []
    if not clean or ".." in parts or not _VALID_SLUG_RE.match(clean):
        raise ValueError(f"Invalid hub repo slug: {slug!r}")
    if parts[-1] in _RESERVED_TERMINAL_SEGMENTS:
        raise ValueError(
            f"Invalid hub repo slug {slug!r}: cannot end with reserved segment {parts[-1]!r}"
        )
    return clean


def _resolve_maybe_relative(raw: str | None, base_dir: Path) -> Path | None:
    if not raw or not str(raw).strip():
        return None
    p = Path(str(raw).strip()).expanduser()
    if not p.is_absolute():
        p = base_dir / p
    return p.resolve()


def load_hub_config(config_path: Path) -> list[HubRepoSpec]:
    """Load a multi-repo hub YAML manifest."""
    cfg_path = config_path.expanduser().resolve()
    raw = yaml.safe_load(cfg_path.read_text("utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Hub config must be a YAML mapping: {cfg_path}")

    base_dir = cfg_path.parent
    default_state = _resolve_maybe_relative(raw.get("state_dir"), base_dir)
    entries = raw.get("repos")
    if not isinstance(entries, list) or not entries:
        raise ValueError(f"Hub config must define a non-empty 'repos' list: {cfg_path}")

    specs: list[HubRepoSpec] = []
    seen_slugs: set[str] = set()
    for item in entries:
        if not isinstance(item, dict):
            raise ValueError("Each entry in 'repos' must be a YAML mapping.")
        slug = _validate_slug(str(item.get("slug") or ""))
        if slug in seen_slugs:
            raise ValueError(f"Duplicate repo slug in hub config: {slug!r}")
        seen_slugs.add(slug)

        repo_path = _resolve_maybe_relative(item.get("path"), base_dir)
        track_url = str(item["track"]).strip() if isinstance(item.get("track"), str) and item["track"].strip() else None
        if repo_path is None and track_url is None:
            raise ValueError(f"Hub repo {slug!r} must specify 'path' or 'track'.")

        overlay_path = _resolve_maybe_relative(item.get("overlay"), base_dir)
        state_path = _resolve_maybe_relative(item.get("state_dir"), base_dir)
        if state_path is None and default_state is not None:
            state_path = _slug_state_dir(default_state, slug)

        branch = str(item.get("branch") or "main").strip() or "main"
        secret = str(item["webhook_secret"]) if isinstance(item.get("webhook_secret"), str) else None
        specs.append(
            HubRepoSpec(
                slug=slug,
                path=repo_path,
                track=track_url,
                branch=branch,
                overlay=overlay_path,
                state_dir=state_path,
                webhook_secret=secret,
            )
        )
    _check_slug_conflicts([s.slug for s in specs])
    return specs


def build_hub_app(
    specs: list[HubRepoSpec],
    *,
    host: str = "127.0.0.1",
    webhook_secret: str | None = None,
    state_root: Path | None = None,
    peer_timeout: float = DEFAULT_PEER_TIMEOUT,
) -> tuple[Starlette, dict[str, MountedRepo]]:
    """Build a single Starlette ASGI app serving multiple Atlas repos."""
    mounted: dict[str, MountedRepo] = {}

    def _local_peer_resolver(
        peer_url: str,
        tool: str,
        args: dict[str, Any],
        visited: set[str],
        hops: int,
    ) -> PeerResult | None:
        if not peer_url.startswith("hub://"):
            return None
        target_slug = peer_url[len("hub://"):].strip().strip("/")
        target = mounted.get(target_slug)
        if target is None:
            return PeerResult(
                repo=target_slug,
                peer_url=peer_url,
                found=False,
                error=f"hub repo {target_slug!r} not found",
            )
        res = target.atlas.handle_peer_query(tool, args, visited=visited, hops=hops)
        res.peer_url = peer_url
        return res

    normalized_slugs = [_validate_slug(s.slug) for s in specs]
    if len(set(normalized_slugs)) != len(normalized_slugs):
        raise ValueError("Duplicate repo slug in hub specs.")
    _check_slug_conflicts(normalized_slugs)

    effective_state_root = state_root.resolve() if state_root is not None else resolve_state_dir(None)
    mount_entries: list[tuple[str, Mount]] = []
    for spec in specs:
        slug = _validate_slug(spec.slug)
        tracker: RepoTracker | None = None
        if spec.track:
            checkout_dir = spec.path
            if checkout_dir is None:
                checkout_base = (effective_state_root / "_checkouts") if effective_state_root is not None else None
                checkout_dir = default_workdir_for(
                    spec.track,
                    base_dir=checkout_base,
                    branch=spec.branch,
                    slug=slug,
                )
            tracker = RepoTracker(spec.track, branch=spec.branch, workdir=checkout_dir)
            repo_path = tracker.ensure_cloned()
        elif spec.path is not None:
            repo_path = spec.path
        else:
            raise ValueError(f"Hub repo {slug!r} missing path and track.")

        state_dir = spec.state_dir
        if state_dir is None and effective_state_root is not None:
            state_dir = _slug_state_dir(effective_state_root, slug)

        prefix = f"/repos/{slug}"
        sub_app, atlas = build_http_app(
            repo_path,
            tracker=tracker,
            webhook_secret=spec.webhook_secret if spec.webhook_secret is not None else webhook_secret,
            host=host,
            overlay=spec.overlay,
            state_dir=state_dir,
            endpoint_prefix=prefix,
            peer_timeout=peer_timeout,
            local_peer_resolver=_local_peer_resolver,
        )
        mounted[slug] = MountedRepo(spec=spec, atlas=atlas, app=sub_app, tracker=tracker)
        mount_entries.append((slug, Mount(prefix, app=sub_app)))

    # Match deeper/more-specific slugs first so parent slugs (e.g. 'pallets')
    # do not shadow nested slugs (e.g. 'pallets/flask').
    mount_entries.sort(key=lambda item: (-len(item[0].split("/")), -len(item[0])))
    routes: list[Any] = [mount for _, mount in mount_entries]

    async def hub_healthz(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "repos": len(mounted), "slugs": sorted(mounted)})

    async def hub_repos(request: Request) -> JSONResponse:
        base = str(request.base_url).rstrip("/")
        return JSONResponse(
            {"repos": [mounted[s].atlas.manifest(base_url=base) for s in sorted(mounted)]}
        )

    routes.insert(0, Route("/repos", hub_repos, methods=["GET"]))
    routes.insert(0, Route("/healthz", hub_healthz, methods=["GET"]))

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette):
        async with contextlib.AsyncExitStack() as stack:
            for item in mounted.values():
                sub_lifespan = getattr(item.app.router, "lifespan_context", None)
                if sub_lifespan is not None:
                    await stack.enter_async_context(sub_lifespan(item.app))
            yield

    return Starlette(routes=routes, lifespan=lifespan), mounted
