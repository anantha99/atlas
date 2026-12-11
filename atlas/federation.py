"""Multi-repo federation: manifest publishing and peer query forwarding.

Implements Phase 5 (Issue #6):
- ``GET /manifest`` exposes repo metadata, indexed SHA, modules, scopes, and endpoints.
- ``POST /peer/query`` answers forwarded ``atlas_symbol``, ``atlas_search``, and
  ``atlas_dependents`` lookups (including matching peer notes) with hop-count and
  visited-set loop guards.
- Client helpers query configured peers (from ``.atlas/config.yaml`` or
  ``.atlas/peers.yaml``) with strict timeouts and clear "peer unavailable" messages.
"""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable

DEFAULT_PEER_TIMEOUT = 2.5
MAX_PEER_HOPS = 3
ALLOWED_PEER_TOOLS = ("atlas_symbol", "atlas_search", "atlas_dependents")


@dataclass
class PeerResult:
    repo: str
    peer_url: str
    found: bool
    text: str = ""
    error: str | None = None
    unavailable: list[str] = field(default_factory=list)


@dataclass
class PeerQueryOutcome:
    hits: list[PeerResult] = field(default_factory=list)
    unavailable: list[str] = field(default_factory=list)


def normalize_peer_base(url: str) -> str:
    """Normalize a peer manifest or server URL to its base URL (no trailing slash)."""
    clean = url.strip().rstrip("/")
    if clean.endswith("/manifest"):
        clean = clean[: -len("/manifest")].rstrip("/")
    elif clean.endswith("/mcp"):
        clean = clean[: -len("/mcp")].rstrip("/")
    return clean


_URL_CRED_RE = re.compile(r"(https?://)[^/\s@]+@", re.IGNORECASE)


def sanitize_peer_url(url: str) -> str:
    """Strip any embedded userinfo (``user:pass@``) from an HTTP(S) peer URL without raising."""
    clean = url.strip()
    try:
        parsed = urllib.parse.urlparse(clean)
        if parsed.scheme in ("http", "https") and (parsed.username is not None or parsed.password is not None):
            host = parsed.hostname or ""
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            netloc = f"{host}:{parsed.port}" if parsed.port is not None else host
            return urllib.parse.urlunparse(parsed._replace(netloc=netloc))
    except ValueError:
        return _URL_CRED_RE.sub(r"\1", clean)
    return clean


def _sanitize_peer_notice(text: str) -> str:
    return _URL_CRED_RE.sub(r"\1", text.strip())


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so a peer cannot bounce Atlas to internal endpoints."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(req.full_url, code, f"Redirect refused ({msg})", headers, fp)


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _check_ip_allowed(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, url: str) -> None:
    if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        raise ValueError(f"Peer URL resolves to disallowed address {ip}: {sanitize_peer_url(url)!r}")


def _validate_http_url(url: str) -> str:
    safe_url = sanitize_peer_url(url)
    try:
        parsed = urllib.parse.urlparse(url)
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid peer URL: {safe_url!r}") from exc
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise ValueError(f"Peer URL must use http(s): {safe_url!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"Peer URL must not embed credentials: {safe_url!r}")
    host = parsed.hostname
    try:
        _check_ip_allowed(ipaddress.ip_address(host), url)
    except ValueError as exc:
        if "disallowed address" in str(exc):
            raise
        try:
            infos = socket.getaddrinfo(host, port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
        except OSError:
            infos = []
        for info in infos:
            addr = info[4][0]
            try:
                _check_ip_allowed(ipaddress.ip_address(addr), url)
            except ValueError as ip_exc:
                if "disallowed address" in str(ip_exc):
                    raise
    return url


def fetch_peer_manifest(peer_url: str, *, timeout: float = DEFAULT_PEER_TIMEOUT) -> dict[str, Any]:
    """Fetch ``GET /manifest`` from a peer Atlas HTTP server."""
    base = _validate_http_url(normalize_peer_base(peer_url))
    req = urllib.request.Request(
        f"{base}/manifest",
        headers={"Accept": "application/json", "User-Agent": "atlas-federation/1"},
        method="GET",
    )
    with _NO_REDIRECT_OPENER.open(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    if not isinstance(data, dict):
        raise ValueError("Peer manifest did not return a JSON object.")
    return data


def query_single_peer(
    peer_url: str,
    tool: str,
    args: dict[str, Any],
    *,
    visited: list[str],
    hops: int,
    timeout: float = DEFAULT_PEER_TIMEOUT,
) -> PeerResult:
    """Forward a single tool query to a peer's ``POST /peer/query`` endpoint."""
    if tool not in ALLOWED_PEER_TOOLS:
        safe = sanitize_peer_url(peer_url)
        return PeerResult(repo=safe, peer_url=safe, found=False, error=f"Unsupported peer tool: {tool}")

    base = normalize_peer_base(peer_url)
    safe_base = sanitize_peer_url(base)
    try:
        _validate_http_url(base)
    except ValueError as exc:
        return PeerResult(repo=safe_base, peer_url=safe_base, found=False, error=str(exc))

    payload = json.dumps(
        {"tool": tool, "args": args, "visited": visited, "hops": hops}
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{base}/peer/query",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "atlas-federation/1",
        },
        method="POST",
    )
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        reason = getattr(exc, "reason", None) or str(exc)
        return PeerResult(repo=base, peer_url=base, found=False, error=f"peer unavailable ({reason})")

    if not isinstance(data, dict):
        return PeerResult(repo=base, peer_url=base, found=False, error="invalid peer response")

    repo_label = str(data.get("repo") or base)
    found = bool(data.get("found"))
    text = str(data.get("text") or "").strip()
    raw_unavail = data.get("unavailable")
    unavailable = (
        [_sanitize_peer_notice(u) for u in raw_unavail if isinstance(u, str) and u.strip()]
        if isinstance(raw_unavail, list)
        else []
    )
    return PeerResult(repo=repo_label, peer_url=base, found=found, text=text, unavailable=unavailable)


def query_peers(
    peers: list[str],
    tool: str,
    args: dict[str, Any],
    *,
    self_id: str,
    visited: set[str] | None = None,
    hops: int = 0,
    max_hops: int = MAX_PEER_HOPS,
    timeout: float = DEFAULT_PEER_TIMEOUT,
    local_resolver: Callable[[str, str, dict[str, Any], set[str], int], PeerResult | None] | None = None,
) -> PeerQueryOutcome:
    """Query configured peers with loop protection (hop count + visited set)."""
    outcome = PeerQueryOutcome()
    if not peers or hops >= max_hops:
        return outcome

    seen = set(visited or set())
    if self_id:
        seen.add(self_id)

    next_hops = hops + 1
    for raw_peer in peers:
        peer = raw_peer.strip()
        if not peer:
            continue
        norm = normalize_peer_base(peer)
        if peer in seen or norm in seen:
            continue

        next_visited = sorted(seen | {peer, norm})
        if local_resolver is not None:
            local_res = local_resolver(peer, tool, args, set(next_visited), next_hops)
            if local_res is not None:
                if local_res.error:
                    outcome.unavailable.append(f"{peer}: {local_res.error}")
                elif local_res.found and local_res.text:
                    outcome.hits.append(local_res)
                for u in local_res.unavailable:
                    if u not in outcome.unavailable:
                        outcome.unavailable.append(u)
                continue

        res = query_single_peer(
            peer,
            tool,
            args,
            visited=next_visited,
            hops=next_hops,
            timeout=timeout,
        )
        if res.error:
            outcome.unavailable.append(f"{sanitize_peer_url(res.peer_url)}: {res.error}")
        elif res.found and res.text:
            outcome.hits.append(res)
        for u in res.unavailable:
            if u not in outcome.unavailable:
                outcome.unavailable.append(u)

    return outcome


def format_peer_results(outcome: PeerQueryOutcome) -> str:
    """Render peer query hits and any unavailable-peer notices."""
    parts: list[str] = []
    for hit in outcome.hits:
        parts.append(f"[peer: {hit.repo}]\n{hit.text}")
    for warn in outcome.unavailable:
        parts.append(f"[peer unavailable] {warn}")
    return "\n\n".join(parts)
