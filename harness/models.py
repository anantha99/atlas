"""LLM clients (OpenAI-compatible / OpenRouter) and deterministic --dry-run stub."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Protocol


DEFAULT_CHEAP_MODEL = "deepseek/deepseek-v4.1-flash"
DEFAULT_FRONTIER_MODEL = "anthropic/claude-sonnet-5.5"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class ModelResponse:
    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0


class ModelClient(Protocol):
    model: str

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> ModelResponse:
        ...


class OpenAICompatClient:
    """OpenAI-compatible chat completions client (OpenRouter by default)."""

    def __init__(self, model: str, api_key: str | None = None, base_url: str | None = None):
        from openai import OpenAI

        self.model = model
        resolved_base = base_url or os.environ.get("ATLAS_BENCH_BASE_URL") or os.environ.get("OPENAI_BASE_URL")
        if api_key:
            resolved_key = api_key
            used_env = "explicit"
        elif os.environ.get("ATLAS_BENCH_API_KEY"):
            resolved_key = os.environ["ATLAS_BENCH_API_KEY"]
            used_env = "ATLAS_BENCH_API_KEY"
        elif os.environ.get("OPENROUTER_API_KEY"):
            resolved_key = os.environ["OPENROUTER_API_KEY"]
            used_env = "OPENROUTER_API_KEY"
        elif os.environ.get("OPENAI_API_KEY"):
            resolved_key = os.environ["OPENAI_API_KEY"]
            used_env = "OPENAI_API_KEY"
        else:
            raise RuntimeError(
                "No model API key found. Export OPENROUTER_API_KEY (or OPENAI_API_KEY / "
                "ATLAS_BENCH_API_KEY), or pass --dry-run."
            )

        if not resolved_base:
            if used_env == "OPENROUTER_API_KEY" or (used_env in ("ATLAS_BENCH_API_KEY", "explicit") and "/" in model):
                resolved_base = OPENROUTER_BASE_URL
            elif used_env == "OPENAI_API_KEY" and "/" in model:
                raise RuntimeError(
                    f"Model '{model}' looks like an OpenRouter model ID, but only OPENAI_API_KEY "
                    "is set. Set OPENROUTER_API_KEY, ATLAS_BENCH_BASE_URL, or an OpenAI model via "
                    "ATLAS_BENCH_CHEAP_MODEL / ATLAS_BENCH_FRONTIER_MODEL."
                )

        self._client = OpenAI(api_key=resolved_key, base_url=resolved_base)

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> ModelResponse:
        resp = self._client.chat.completions.create(
            model=self.model,
            messages=messages,
            tools=tools or None,
            temperature=0.0,
        )
        msg = resp.choices[0].message
        calls: list[ToolCall] = []
        for tc in msg.tool_calls or []:
            raw_args = tc.function.arguments or "{}"
            try:
                parsed = json.loads(raw_args)
                if not isinstance(parsed, dict):
                    parsed = {}
            except json.JSONDecodeError:
                parsed = {}
            calls.append(ToolCall(id=tc.id, name=tc.function.name, arguments=parsed))

        usage = resp.usage
        prompt_tok = int(getattr(usage, "prompt_tokens", 0) or 0)
        comp_tok = int(getattr(usage, "completion_tokens", 0) or 0)
        return ModelResponse(
            content=msg.content or "",
            tool_calls=calls,
            prompt_tokens=prompt_tok,
            completion_tokens=comp_tok,
        )


class StubModelClient:
    """Deterministic zero-key model for --dry-run and CI tests."""

    def __init__(self, model: str = "stub-model"):
        self.model = model
        self._step = 0

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> ModelResponse:
        tool_names = {t["function"]["name"] for t in tools}
        has_atlas = "atlas_overview" in tool_names
        step = self._step
        self._step += 1

        if step == 0:
            if has_atlas:
                return ModelResponse(
                    content="",
                    tool_calls=[
                        ToolCall(id="stub_1", name="atlas_overview", arguments={}),
                    ],
                    prompt_tokens=120,
                    completion_tokens=20,
                )
            return ModelResponse(
                content="",
                tool_calls=[
                    ToolCall(id="stub_1", name="list_files", arguments={"path": "."}),
                ],
                prompt_tokens=150,
                completion_tokens=20,
            )

        if step == 1:
            # Pick a real file from the previous tool output if available
            candidate = self._extract_first_file(messages)
            if candidate:
                return ModelResponse(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="stub_2",
                            name="read_file",
                            arguments={"path": candidate, "start_line": 1, "end_line": 40},
                        )
                    ],
                    prompt_tokens=200 if has_atlas else 320,
                    completion_tokens=25,
                )

        return ModelResponse(
            content="Dry-run stub complete.",
            tool_calls=[],
            prompt_tokens=100,
            completion_tokens=15,
        )

    @staticmethod
    def _extract_first_file(messages: list[dict[str, Any]]) -> str | None:
        for msg in reversed(messages):
            if msg.get("role") != "tool":
                continue
            for line in (msg.get("content") or "").splitlines():
                s = line.strip()
                if s and not s.startswith(("-", "Repo:", "Commit:", "Languages:", "Modules")) and "." in s and " " not in s:
                    return s
        return None
