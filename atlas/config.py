"""Repository-personalized Atlas configuration (`.atlas/config.yaml`) and overlay resolution.

Implements Layer 2 of the Atlas Codebase Memory Spec (v1): a small, portable
manifest that lets each codebase declare its own note taxonomy, scopes,
curator policy, and verification command while keeping the Layer 1 file formats
identical across every repository.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

SPEC_VERSION = 1
CONFIG_REL = ".atlas/config.yaml"
PEERS_REL = ".atlas/peers.yaml"
DEFAULT_NOTE_KINDS: tuple[str, ...] = (
    "architecture",
    "decision",
    "invariant",
    "gotcha",
    "deprecation",
)


@dataclass
class AtlasConfig:
    spec_version: int = SPEC_VERSION
    repo: str | None = None
    note_kinds: tuple[str, ...] = DEFAULT_NOTE_KINDS
    scopes: list[str] = field(default_factory=list)
    peers: list[str] = field(default_factory=list)
    test_command: str | None = None
    curator: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)
    source_path: str | None = None

    def allowed_note_kinds(self) -> tuple[str, ...]:
        seen: list[str] = []
        for k in (*DEFAULT_NOTE_KINDS, *self.note_kinds):
            clean = str(k).strip().lower()
            if clean and clean not in seen:
                seen.append(clean)
        return tuple(seen)


def resolve_overlay(overlay: Path | str | None = None) -> Path | None:
    """Resolve an explicit overlay path or fall back to ``ATLAS_OVERLAY``."""
    raw = overlay if overlay is not None else os.environ.get("ATLAS_OVERLAY")
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    return Path(text).expanduser().resolve()


def resolve_state_dir(state_dir: Path | str | None = None) -> Path | None:
    """Resolve an external state/cache dir for ``index.db`` and runtime flags."""
    raw = state_dir if state_dir is not None else os.environ.get("ATLAS_STATE_DIR")
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    return Path(text).expanduser().resolve()


def _parse_peer_entries(raw: Any) -> list[str]:
    entries = raw.get("peers") if isinstance(raw, dict) else raw
    if not isinstance(entries, list):
        return []
    out: list[str] = []
    for item in entries:
        url: str | None = None
        if isinstance(item, str):
            url = item.strip()
        elif isinstance(item, dict) and isinstance(item.get("url"), str):
            url = item["url"].strip()
        if url and url not in out:
            out.append(url)
    return out


def _load_yaml_any_under(root: Path, rel: str) -> Any:
    root_resolved = root.resolve()
    cur = root_resolved
    for part in Path(rel).parts:
        cur = cur / part
        if cur.is_symlink():
            return None
    if not cur.is_file():
        return None
    try:
        resolved = cur.resolve()
        resolved.relative_to(root_resolved)
    except (OSError, ValueError, RuntimeError):
        return None
    try:
        return yaml.safe_load(resolved.read_text("utf-8", "replace"))
    except (OSError, yaml.YAMLError):
        return None


def _load_yaml_under(root: Path, rel: str) -> dict[str, Any] | None:
    data = _load_yaml_any_under(root, rel)
    return data if isinstance(data, dict) else None


def _apply_raw(
    cfg: AtlasConfig,
    raw: dict[str, Any],
    source: str,
    *,
    include_peers: bool = True,
) -> None:
    sv = raw.get("spec_version")
    if sv is not None:
        try:
            sv_int = int(sv)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid spec_version in {source}: {sv!r}") from exc
        if sv_int != SPEC_VERSION:
            raise ValueError(f"Unsupported spec_version {sv_int} in {source} (expected {SPEC_VERSION})")
        cfg.spec_version = sv_int

    if isinstance(raw.get("repo"), str) and raw["repo"].strip():
        cfg.repo = raw["repo"].strip()

    raw_kinds = raw.get("note_kinds")
    if isinstance(raw_kinds, list):
        kinds = tuple(
            str(k).strip().lower()
            for k in raw_kinds
            if isinstance(k, str) and str(k).strip()
        )
        if kinds:
            cfg.note_kinds = kinds

    raw_scopes = raw.get("scopes")
    if isinstance(raw_scopes, list):
        cfg.scopes = [str(s).strip() for s in raw_scopes if isinstance(s, str) and str(s).strip()]

    if include_peers:
        raw_peers = _parse_peer_entries(raw.get("peers"))
        if raw_peers:
            for p in raw_peers:
                if p not in cfg.peers:
                    cfg.peers.append(p)

    if isinstance(raw.get("test_command"), str) and raw["test_command"].strip():
        cfg.test_command = raw["test_command"].strip()

    if isinstance(raw.get("curator"), dict):
        merged = dict(cfg.curator)
        merged.update(raw["curator"])
        cfg.curator = merged

    if isinstance(raw.get("meta"), dict):
        merged_meta = dict(cfg.meta)
        merged_meta.update(raw["meta"])
        cfg.meta = merged_meta

    cfg.source_path = source


def load_config(
    repo: Path,
    *,
    overlay: Path | str | None = None,
    trust_repo_peers: bool = True,
) -> AtlasConfig:
    """Load ``.atlas/config.yaml`` from ``overlay`` (if any) and ``repo``.

    In-repo settings override overlay settings so upstream maintainers always
    take precedence once they adopt Atlas in-repo. When ``trust_repo_peers`` is
    ``False`` (default for remotely tracked repos), outbound ``peers`` are only
    loaded from the operator-controlled ``overlay`` so tracked repositories
    cannot direct Atlas's outbound HTTP requests.
    """
    cfg = AtlasConfig()
    ov = resolve_overlay(overlay)
    if ov is not None and ov.is_dir():
        raw_ov = _load_yaml_under(ov, CONFIG_REL)
        if raw_ov is not None:
            _apply_raw(cfg, raw_ov, str(ov / CONFIG_REL), include_peers=True)
        ov_peers = _parse_peer_entries(_load_yaml_any_under(ov, PEERS_REL))
        for p in ov_peers:
            if p not in cfg.peers:
                cfg.peers.append(p)

    raw_repo = _load_yaml_under(repo, CONFIG_REL)
    if raw_repo is not None:
        _apply_raw(cfg, raw_repo, CONFIG_REL, include_peers=trust_repo_peers)
    if trust_repo_peers:
        repo_peers = _parse_peer_entries(_load_yaml_any_under(repo, PEERS_REL))
        for p in repo_peers:
            if p not in cfg.peers:
                cfg.peers.append(p)

    return cfg
