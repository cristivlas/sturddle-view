"""Shared OpenAI-style Responses API wire layer (`/v1/responses` over SSE).

OpenAI and xAI (Grok) both speak the stateless Responses API (`store: false`),
where each round's output items (encrypted reasoning, assistant messages,
function calls) are stored under `provider_output` and replayed verbatim and
in order on subsequent rounds.

This module owns the pure translation helpers and `ResponsesProvider`, the
base both build on: setup, auth, the common request body, the SSE loop.
HTTP goes through `openai_compat.iter_sse_json` so streaming tests mock a
single `httpx` boundary.
"""
from __future__ import annotations

import json
from abc import abstractmethod
from contextlib import aclosing
from typing import Any, AsyncIterator, Callable

from ._errors import extract_error_message
from .base import (
    JSON_HEADERS,
    PROVIDER_OUTPUT_KEY,
    TOOL_RESULT_BLOCK,
    LLMProvider,
    Message,
    ProviderChunk,
    ToolWireSpec,
)
from .openai_compat import (
    iter_sse_json,
    tool_use_chunk,
    usage_with_cached,
)
from .transcript import Transcript


_ITEM_FUNCTION_CALL = "function_call"
_EVT_TEXT_DELTA = "response.output_text.delta"
# A refusal streams in place of output text; shown as the reply so it
# doesn't read as an empty response.
_EVT_REFUSAL_DELTA = "response.refusal.delta"
# OpenAI streams summary deltas; xAI may emit either summary or raw reasoning text deltas.
_EVT_REASONING_DELTAS = (
    "response.reasoning_summary_text.delta",
    "response.reasoning_text.delta",
)
_EVT_ITEM_DONE = "response.output_item.done"
_EVT_COMPLETED = "response.completed"
_EVT_INCOMPLETE = "response.incomplete"
_EVT_FAILED = ("response.failed", "error")


def tools_anthropic_to_responses(tools: list[ToolWireSpec]) -> list[dict]:
    # strict off: omitted, Responses tries to normalize the schema into
    # strict mode (closed, every property required) -- not our schemas.
    return [
        {
            "type": "function",
            "name": t["name"],
            "description": t.get("description", ""),
            "parameters": t.get("input_schema", {}),
            "strict": False,
        }
        for t in tools
    ]


def _output_items(message: Message) -> list[dict] | None:
    """The round's stored Responses output items; None when there are none
    (or another provider stored its own shape)."""
    raw = message.get(PROVIDER_OUTPUT_KEY)
    try:
        items = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return None
    return items if isinstance(items, list) else None


def messages_anthropic_to_responses(messages: list[Message]) -> list[dict]:
    """Anthropic-style messages -> Responses input items. An assistant
    message carrying the round's provider output replays it; otherwise text
    blocks become role messages, tool_use a function_call, tool_result a
    function_call_output."""
    out: list[dict] = []
    for m in messages:
        role, content = m.get("role"), m.get("content")
        items = _output_items(m)
        if items is not None:
            out.extend(items)
            continue
        if not isinstance(content, list):
            out.append({"role": role, "content": content})
            continue
        for block in content:
            btype = block.get("type")
            if btype == "text":
                out.append({"role": role, "content": block.get("text", "")})
            elif btype == "tool_use":
                out.append({
                    "type": _ITEM_FUNCTION_CALL,
                    "call_id": block.get("id", ""),
                    "name": block.get("name", ""),
                    "arguments": json.dumps(block.get("input", {}), ensure_ascii=False),
                })
            elif btype == TOOL_RESULT_BLOCK:
                out.append({
                    "type": "function_call_output",
                    "call_id": block.get("tool_use_id", ""),
                    "output": block.get("content", ""),
                })
    return out


def _stream_error(evt: dict) -> str:
    # response.failed nests the error under `response`; the bare `error`
    # event carries it at top level.
    err = (evt.get("response") or {}).get("error") or evt.get("error") or evt
    return extract_error_message(json.dumps({"error": err}))


def _with_reasoning_output(usage: dict | None) -> dict | None:
    """xAI leaves reasoning tokens out of output_tokens but in total_tokens;
    OpenAI counts them in both. total - input is the full output for either;
    a total too small to be one leaves the reported output alone."""
    if not usage:
        return usage
    total, total_in, out = (
        v if isinstance(v := usage.get(k), int) else 0
        for k in ("total_tokens", "input_tokens", "output_tokens")
    )
    return {**usage, "output_tokens": max(total - total_in, out)}


class ResponsesProvider(LLMProvider):
    """Base for Responses API providers. Subclasses own model listing, the
    thinking rules and what `stream()` adds to the shared request body."""

    default_base_url: str

    def __init__(
        self,
        api_key: str,
        model: str,
        *,
        base_url: str = "",
        thinking_enabled: bool = False,
        thinking_effort: str = "",
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._base_url = (base_url or self.default_base_url).rstrip("/")
        self._thinking_enabled = thinking_enabled
        self._thinking_effort = thinking_effort

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._api_key}", **JSON_HEADERS}

    @abstractmethod
    def _thinks(self) -> bool:
        """a narrator round reasons (turned on, or can't be turned off)."""

    @abstractmethod
    def _efforts(self) -> tuple[str, ...]:
        """levels the model takes; off is the toggle's job."""

    def _effort(self) -> str:
        """the saved effort if the model takes it; else "" (its default)."""
        return self._thinking_effort if self._thinking_effort in self._efforts() else ""

    async def effort_in_force(self) -> str:
        return self._effort() if self._thinks() else ""

    def _request_body(
        self,
        system: str,
        messages: list[Message],
        tools: list[ToolWireSpec] | None,
        force_tool_call: bool,
    ) -> dict[str, Any]:
        self._require_api_key(self._api_key)
        body: dict[str, Any] = {
            "model": self._model,
            "input": messages_anthropic_to_responses(messages),
            "stream": True,
            # Stateless: reasoning items come back with encrypted_content.
            "store": False,
        }
        if system:
            body["instructions"] = system
        if tools:
            body["tools"] = tools_anthropic_to_responses(tools)
            if force_tool_call:
                # "must call a tool this round" (verifier first rounds,
                # nudged narrator round). See LLMProvider.stream().
                body["tool_choice"] = "required"
        return body

    async def _stream_round(
        self,
        body: dict[str, Any],
        transcript: Transcript | None,
        round_index: int,
        *,
        on_http_error: Callable[[int, str], None] | None = None,
        emit_thinking: bool = True,
    ) -> AsyncIterator[ProviderChunk]:
        """POST a streaming Responses API round and yield `ProviderChunk`s.

        `emit_thinking=False` drops `thinking` chunks (a model that reasons
        though thinking is off) but still collects every output item, so
        encrypted reasoning replays intact.
        """
        # Every finished output item by its position in the response:
        # items may finish out of order, replay needs the original order.
        output: dict[int, dict] = {}
        usage_raw: dict | None = None
        # Terminal event seen; None after the loop means the stream was cut.
        terminal: str | None = None
        incomplete_reason = ""
        events = iter_sse_json(
            self,
            url=f"{self._base_url}/responses",
            body=body,
            headers=self._auth_headers(),
            error_label=self.provider_name,
            transcript=transcript,
            round_index=round_index,
            on_http_error=on_http_error,
        )
        async with aclosing(events):
            async for evt in events:
                etype = evt.get("type")
                if etype in (_EVT_TEXT_DELTA, _EVT_REFUSAL_DELTA) and evt.get("delta"):
                    yield ProviderChunk(kind="text", text=evt["delta"])
                elif etype in _EVT_REASONING_DELTAS and evt.get("delta"):
                    if emit_thinking:
                        yield ProviderChunk(kind="thinking", text=evt["delta"])
                elif etype == _EVT_ITEM_DONE and evt.get("item"):
                    output[evt.get("output_index", len(output))] = evt["item"]
                elif etype in (_EVT_COMPLETED, _EVT_INCOMPLETE):
                    terminal = etype
                    response = evt.get("response") or {}
                    usage_raw = response.get("usage")
                    incomplete_reason = (response.get("incomplete_details") or {}).get("reason", "")
                    if not output:
                        output = dict(enumerate(response.get("output") or []))
                elif etype in _EVT_FAILED:
                    raise RuntimeError(f"{self.provider_name} API error: {_stream_error(evt)}")

        if terminal is None:
            raise RuntimeError(f"{self.provider_name}: stream ended before the response completed")
        # Usage before tool_use: a round's tool calls come last (same
        # contract as the other providers).
        usage = usage_with_cached(
            _with_reasoning_output(usage_raw), input_key="input_tokens", output_key="output_tokens",
        )
        if usage is not None:
            yield ProviderChunk(kind="usage", usage=usage)
        # Raised after usage so the truncated round's tokens still count.
        if terminal == _EVT_INCOMPLETE:
            raise RuntimeError(
                f"{self.provider_name}: response incomplete ({incomplete_reason or 'unknown'})"
            )
        items = [output[i] for i in sorted(output)]
        # Before tool_use, like usage.
        if items:
            yield ProviderChunk(kind="provider_output", provider_output=json.dumps(items))
        for item in items:
            if item.get("type") == _ITEM_FUNCTION_CALL:
                yield tool_use_chunk(
                    call_id=item.get("call_id", ""),
                    tool_name=item.get("name", ""),
                    args_raw=item.get("arguments", ""),
                )
