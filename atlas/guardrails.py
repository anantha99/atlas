"""Git-native team decisions. Only maintainers activate a proposed rule."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, fields
from pathlib import Path

import yaml

from .config import resolve_overlay

GUARDRAILS_DIR = ".atlas/guardrails"
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]")


class _GuardrailLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise ValueError("Duplicate guardrail field")
        return mapping


@dataclass(frozen=True)
class Guardrail:
    scope: str
    prefer: str
    avoid: str
    rationale: str
    sources: tuple[str, ...]
    severity: str = "prefer"
    status: str = "proposed"
    schema_version: int = 1

    def __post_init__(self):
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise ValueError("Expected schema_version: 1")
        if self.severity not in ("must", "prefer") or self.status not in ("active", "proposed"):
            raise ValueError("Expected must/prefer severity and active/proposed status")
        if not isinstance(self.sources, (list, tuple)) or not self.sources:
            raise ValueError("At least one source is required")
        for text in (self.scope, self.prefer, self.avoid, self.rationale, *self.sources):
            if not isinstance(text, str) or not text.strip() or _CONTROL.search(text):
                raise ValueError("Expected nonempty single-line strings without control characters")
        object.__setattr__(self, "sources", tuple(self.sources))
        if self.prefer.strip().casefold() == self.avoid.strip().casefold():
            raise ValueError("Prefer and avoid must be different options")
        if self.scope != "*" and (
            self.scope != self.scope.strip() or "\\" in self.scope or "*" in self.scope
            or any(part in ("", ".", "..") for part in self.scope.split("/"))
        ):
            raise ValueError("Expected '*', a configured scope or a repository-relative path")

    @classmethod
    def parse(cls, data: dict) -> Guardrail:
        if not isinstance(data, dict) or data.keys() != {f.name for f in fields(cls)}:
            raise ValueError("Expected exactly the guardrail schema fields")
        return cls(**data)

    @classmethod
    def from_yaml(cls, text: str) -> Guardrail:
        try:
            return cls.parse(yaml.load(text, Loader=_GuardrailLoader))
        except (yaml.YAMLError, RecursionError) as exc:
            raise ValueError("Malformed guardrail YAML") from exc

    def dump(self) -> str:
        return yaml.safe_dump(asdict(self), sort_keys=False, allow_unicode=True)

    @property
    def choice(self) -> tuple[str, str]:
        return self.prefer.strip().casefold(), self.avoid.strip().casefold()

    def applies(self, path: str, scopes: list[str]) -> bool:
        if self.scope == "*" or path == self.scope or path.startswith(self.scope + "/"):
            return True
        if self.scope not in scopes or "/" in self.scope:
            return False
        return self.scope.casefold() in [s.casefold() for s in (*path.split("/"), Path(path).stem)]


def load_guardrails(repo: Path, *, overlay: Path | str | None = None) -> dict[str, Guardrail]:
    """Load one rule per filename, validating the winning layer before use."""
    paths: dict[str, Path] = {}
    for root in (resolve_overlay(overlay), repo):
        if not root:
            continue
        directory = root / GUARDRAILS_DIR
        if directory.parent.is_symlink() or directory.is_symlink():
            raise ValueError(f"Refusing symlinked {GUARDRAILS_DIR}")
        for file in sorted(directory.glob("*.yaml")):
            paths[file.relative_to(root).as_posix()] = root
    rules = {}
    for path, root in paths.items():
        try:
            file = root / path
            if file.is_symlink() or not file.is_file() or file.resolve() != root.resolve() / path:
                raise ValueError("Expected a regular guardrail file")
            rules[path] = Guardrail.from_yaml(file.read_text(encoding="utf-8"))
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValueError(f"Invalid guardrail {path}: {exc}") from exc
    return rules
