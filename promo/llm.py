"""
Thin LLM wrapper. Candidate should NOT need to edit this. Mock returns a fixed text block.

    from triage.llm import chat
    resp = chat(system=..., messages=[...], tools=TOOL_SCHEMAS)
    resp.text        -> concatenated text blocks
    resp.tool_calls  -> [ {"id":..., "name":..., "input": {...}} ]
    resp.stop_reason -> "end_turn" | "tool_use" | ...
    resp.raw_content -> the raw content blocks (pass back as the assistant turn when continuing a tool loop)

Set ANTHROPIC_API_KEY to use the real model. Without it, a deterministic MockLLM is used
so the harness and tests run offline. The mock is intentionally mediocre.
"""
from __future__ import annotations
import os
import re
from dataclasses import dataclass, field

MODEL = os.environ.get("TRIAGE_MODEL", "claude-sonnet-5-5")


@dataclass
class LLMResponse:
    text: str
    tool_calls: list[dict]
    stop_reason: str
    raw_content: list = field(default_factory=list)


def _real_chat(system: str, messages: list, tools: list | None, max_tokens: int) -> LLMResponse:
    import anthropic
    client = anthropic.Anthropic()
    kwargs = dict(model=MODEL, max_tokens=max_tokens, system=system, messages=messages)
    if tools:
        kwargs["tools"] = tools
    r = client.messages.create(**kwargs)
    text = "".join(b.text for b in r.content if b.type == "text")
    calls = [{"id": b.id, "name": b.name, "input": b.input} for b in r.content if b.type == "tool_use"]
    return LLMResponse(text=text, tool_calls=calls, stop_reason=r.stop_reason, raw_content=r.content)


class MockLLM:
    """Offline stand-in. Returns one fixed, deliberately useless answer so the plumbing can be exercised."""

    def chat(self, system, messages, tools, max_tokens) -> LLMResponse:
        txt = '{"recommendations": [], "flags": [{"item_id": "", "kind": "mock", "detail": "no API key set"}]}'
        return LLMResponse(text=txt, tool_calls=[], stop_reason="end_turn", raw_content=[{"type": "text", "text": txt}])


_mock = MockLLM()


def chat(system: str, messages: list, tools: list | None = None, max_tokens: int = 1024) -> LLMResponse:
    if os.environ.get("ANTHROPIC_API_KEY"):
        return _real_chat(system, messages, tools, max_tokens)
    return _mock.chat(system, messages, tools, max_tokens)


def is_mock() -> bool:
    return not bool(os.environ.get("ANTHROPIC_API_KEY"))
