"""Conservative, cited preference candidates, never active policy."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Iterator

from .flags import Flag
from .guardrails import Guardrail
from .indexer import EXTENSIONS, extract, list_files, parser_for


def from_flag(flag: Flag) -> Guardrail:
    data = json.loads(flag.detail)
    if not isinstance(data, dict) or data.keys() != {"prefer", "avoid", "rationale", "severity", "evidence"}:
        raise ValueError("Invalid preference payload")
    sources = [f"flag:{flag.id}", data["evidence"]]
    if flag.commit:
        sources.append(f"commit:{flag.commit}")
    return Guardrail(flag.target, data["prefer"], data["avoid"], data["rationale"],
                     tuple(sources), data["severity"])


def from_review(comment: dict, merged: set[int]) -> Guardrail | None:
    pr = re.search(r"/pulls/(\d+)$", str(comment.get("pull_request_url")))
    if not pr or int(pr[1]) not in merged or not isinstance(comment.get("id"), int):
        return None
    path = comment.get("path")
    if not isinstance(path, str) or not path or path == "*":
        return None
    body = str(comment.get("body")).strip()
    if len(body) > 1000:
        return None
    match = re.fullmatch(
        r"(?i)(?:we |please )?prefer (.+?) (?:over|instead of) (.+?)(?: because (.+?))?[.!]?",
        body,
    )
    if not match:
        return None
    try:
        return Guardrail(path, match[1], match[2], match[3] or "Suggested during code review",
                         (f"pr:#{pr[1]}", f"review:{comment['id']}"))
    except ValueError:
        return None


IMPORT_PAIRS = {
    ".py": (("httpx", "requests"), ("pytest", "unittest")),
    ".java": (("org.junit.jupiter.api.Test", "org.junit.Test"),),
}


def _import_targets(path: Path) -> Iterator[str]:
    source = path.read_bytes()
    if path.suffix != ".py":
        _, edges = extract(EXTENSIONS[path.suffix], source)
        yield from (edge.dst for edge in edges if edge.kind == "import")
        return
    # Keep imports independent of the host interpreter's Python version.
    stack = [parser_for("python").parse(source).root_node]
    while stack:
        node = stack.pop()
        if node.type == "import_statement":
            for item in node.children_by_field_name("name"):
                module = item.child_by_field_name("name") or item
                yield module.text.decode("utf-8", "replace")
        elif node.type == "import_from_statement":
            module = node.child_by_field_name("module_name")
            if module and module.type == "dotted_name":
                yield module.text.decode("utf-8", "replace")
        else:
            stack.extend(node.named_children)


def from_code(repo: Path) -> Iterator[Guardrail]:
    """Only suggest a convention seen in at least three distinct sibling files."""
    imports = defaultdict(set)
    paths = sorted(p for p in list_files(repo) if Path(p).suffix in IMPORT_PAIRS)
    for rel in paths[:500]:
        path = repo / rel
        try:
            if not path.is_file() or path.resolve() != path or path.stat().st_size > 256_000:
                continue
            targets = set(_import_targets(path))
        except Exception:  # a missing language grammar should not block other proposals
            continue
        for target in targets:
            for pair in IMPORT_PAIRS[path.suffix]:
                for option in pair:
                    if target == option or target.startswith(option + "."):
                        imports[(str(Path(rel).parent), pair, option)].add(rel)
    for (directory, pair, option), files in sorted(imports.items()):
        other = pair[1] if option == pair[0] else pair[0]
        if len(files) < 3 or imports.get((directory, pair, other)):
            continue
        try:
            yield Guardrail(directory if directory != "." else "*", option, other,
                            f"{len(files)} sampled files in {directory} import {option}; verify before adopting",
                            tuple(f"code:{p}" for p in sorted(files)[:3]))
        except ValueError:
            continue
