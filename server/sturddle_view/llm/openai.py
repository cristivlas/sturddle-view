"""OpenAI provider (Responses API over SSE, Bearer API key).

Responses rather than chat-completions: newer models reject function tools
alongside reasoning on chat-completions, and only Responses streams
reasoning summaries. Shares the SSE plumbing, tool-call parsing and usage
mapping with `openai_compat`; the wire shape is its own.

Requests are stateless (`store: false`). Each round's output items
(encrypted reasoning, assistant messages with their `phase`, function
calls) go to the coordinator as one opaque `provider_output` chunk and come
back on the round's assistant message, replayed verbatim and in order --
OpenAI's guidance for manually managed history.

API keys come from platform.openai.com and are billed separately from a
ChatGPT subscription.
"""
from __future__ import annotations

import json
from contextlib import aclosing
from http import HTTPStatus
from typing import Any, AsyncIterator

import httpx

from ..config import PROVIDER_OPENAI
from ._errors import extract_error_message, is_thinking_unsupported, thinking_unsupported
from .base import (
    CONTROL_TIMEOUT_S,
    JSON_HEADERS,
    PROVIDER_OUTPUT_KEY,
    TOOL_RESULT_BLOCK,
    LLMProvider,
    Message,
    ProviderChunk,
    THINKING_NONE,
    ToolWireSpec,
    model_entry,
    thinking_entry,
)
from .openai_compat import (
    iter_sse_json,
    tool_use_chunk,
    usage_with_cached,
)
from .transcript import Transcript


DEFAULT_BASE_URL = "https://api.openai.com/v1"

# /models lists every SKU with no capability metadata, so chat models are
# picked by name: chat families in, then non-chat variants out.
_CHAT_MODEL_PREFIXES = ("gpt-", "chatgpt-", "o1", "o3", "o4")
_NON_CHAT_MARKERS = (
    "audio", "realtime", "tts", "transcribe", "image", "search",
    "embedding", "instruct", "deep-research",
)

# effort levels per model, from each model's page on developers.openai.com
# (/models says nothing about them). () = no reasoning; unlisted models get
# on/off only. a model with none turns reasoning off with it; one without
# always reasons.
_LMH = ("low", "medium", "high")
_TO_XHIGH = (*_LMH, "xhigh")
_TO_MAX = (*_TO_XHIGH, "max")
_PRO = ("medium", "high", "xhigh")
_OFF = "none"
_REASONING_LEVELS = {
    "gpt-6.3-astra": _TO_MAX,
    "gpt-6.2-sol": _TO_MAX,
    "gpt-6.1-terra": (_OFF, *_TO_MAX),
    "gpt-6.1-sol": _TO_MAX,
    "gpt-6-sol": (_OFF, *_TO_MAX),
    "gpt-6-luna": (_OFF, *_TO_MAX),
    "gpt-6-astra": _TO_MAX,
    "gpt-5.6-sol": (_OFF, *_TO_MAX),
    "gpt-5.6-terra": (_OFF, *_TO_MAX),
    "gpt-5.6-luna": (_OFF, *_TO_MAX),
    "gpt-5.5": (_OFF, *_TO_XHIGH),
    "gpt-5.5-pro": _PRO,
    "gpt-5.4": (_OFF, *_TO_XHIGH),
    "gpt-5.4-pro": _PRO,
    "gpt-5.4-mini": (_OFF, *_TO_XHIGH),
    "gpt-5.4-nano": (_OFF, *_TO_XHIGH),
    "gpt-5.3-codex": _TO_XHIGH,
    "gpt-5.2": (_OFF, *_TO_XHIGH),
    "gpt-5.2-pro": _PRO,
    "gpt-5.1": (_OFF, *_LMH),
    "gpt-oss-120b": _LMH,
    "gpt-oss-20b": _LMH,
    "gpt-4.1": (),
    "gpt-4.1-mini": (),
    "gpt-4o": (),
    "gpt-4o-mini": (),
}
# summaries feed the Thinking block
_REASONING_SUMMARY = "auto"

_ITEM_FUNCTION_CALL = "function_call"
_EVT_TEXT_DELTA = "response.output_text.delta"
# A refusal streams in place of output text; shown as the reply so it
# doesn't read as an empty response.
_EVT_REFUSAL_DELTA = "response.refusal.delta"
_EVT_REASONING_DELTA = "response.reasoning_summary_text.delta"
_EVT_ITEM_DONE = "response.output_item.done"
_EVT_COMPLETED = "response.completed"
_EVT_INCOMPLETE = "response.incomplete"
_EVT_FAILED = ("response.failed", "error")


def _levels(model: str) -> tuple[str, ...] | None:
    return model_entry(_REASONING_LEVELS, model)


def _always_reasons(model: str) -> bool:
    levels = _levels(model)
    return bool(levels) and _OFF not in levels


def _efforts(model: str) -> tuple[str, ...]:
    """levels on offer; off is the toggle's job."""
    return tuple(lvl for lvl in _levels(model) or () if lvl != _OFF)


def _is_chat_model(model_id: str) -> bool:
    return model_id.startswith(_CHAT_MODEL_PREFIXES) and not any(
        m in model_id for m in _NON_CHAT_MARKERS
    )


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


class OpenAIProvider(LLMProvider):
    provider_name = PROVIDER_OPENAI

    def __init__(
        self,
        api_key: str,
        model: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        thinking_enabled: bool = False,
        thinking_effort: str = "",
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._base_url = base_url.rstrip("/")
        self._thinking_enabled = thinking_enabled
        self._thinking_effort = thinking_effort

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._api_key}", **JSON_HEADERS}

    def _raise_if_thinking_unsupported(self, status_code: int, body: str) -> None:
        if is_thinking_unsupported(status_code, body):
            raise thinking_unsupported(self._model)

    async def list_models(self) -> list[str]:
        """/models, kept to chat models. Raises on auth or network failure
        so the UI falls back to free-text entry."""
        self._require_api_key(self._api_key)
        async with httpx.AsyncClient(timeout=CONTROL_TIMEOUT_S) as client:
            resp = await client.get(f"{self._base_url}/models", headers=self._auth_headers())
            if resp.status_code != HTTPStatus.OK:
                raise RuntimeError(
                    f"{PROVIDER_OPENAI} /models returned {resp.status_code}: "
                    f"{extract_error_message(resp.text)}"
                )
            body = resp.json()
        ids = (m.get("id") for m in body.get("data") or [] if isinstance(m, dict))
        return sorted({i for i in ids if isinstance(i, str) and _is_chat_model(i)})

    def _effort(self) -> str:
        """the saved effort if the model takes it; else "" (its default)."""
        return self._thinking_effort if self._thinking_effort in _efforts(self._model) else ""

    def _thinks(self) -> bool:
        return self._thinking_enabled or _always_reasons(self._model)

    async def effort_in_force(self) -> str:
        return self._effort() if self._thinks() else ""

    def thinking_caps(self, models: list[str]) -> dict[str, dict]:
        # an unlisted model gets the toggle, and refuses the request if it
        # can't reason (ThinkingUnsupported)
        return {
            m: thinking_entry(THINKING_NONE) if _levels(m) == ()
            else thinking_entry(always_on=_always_reasons(m), efforts=_efforts(m))
            for m in models
        }

    def stream(
        self,
        system: str,
        messages: list[Message],
        tools: list[ToolWireSpec] | None = None,
        *,
        transcript: Transcript | None = None,
        round_index: int = 0,
        thinking: bool | None = None,
        force_tool_call: bool = False,
    ) -> AsyncIterator[ProviderChunk]:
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
        # `thinking=False` forces it off for this call (verifier sub-runs);
        # off has to be asked for, else the model reasons at its default
        levels = _levels(self._model)
        if levels != () and thinking is not False and self._thinks():
            body["reasoning"] = {"summary": _REASONING_SUMMARY}
            if effort := self._effort():
                body["reasoning"]["effort"] = effort
        elif levels and _OFF in levels:
            body["reasoning"] = {"effort": _OFF}
        elif effort := self._effort():
            # always on: the verifier keeps the saved effort
            body["reasoning"] = {"effort": effort}

        return self._stream_round(body, transcript, round_index)

    async def _stream_round(
        self, body: dict[str, Any], transcript: Transcript | None, round_index: int,
    ) -> AsyncIterator[ProviderChunk]:
        # Every finished output item by its position in the response:
        # items may finish out of order, replay needs the original order.
        output: dict[int, dict] = {}
        usage_raw: dict | None = None
        # Terminal event seen; None after the loop means the stream was cut.
        terminal: str | None = None
        incomplete_reason = ""
        # only a request that asked for reasoning can be refused for it;
        # one turning it off isn't
        asks_reasoning = "summary" in body.get("reasoning", {})
        events = iter_sse_json(
            self,
            url=f"{self._base_url}/responses",
            body=body,
            headers=self._auth_headers(),
            error_label=PROVIDER_OPENAI,
            transcript=transcript,
            round_index=round_index,
            on_http_error=self._raise_if_thinking_unsupported if asks_reasoning else None,
        )
        async with aclosing(events):
            async for evt in events:
                etype = evt.get("type")
                if etype in (_EVT_TEXT_DELTA, _EVT_REFUSAL_DELTA) and evt.get("delta"):
                    yield ProviderChunk(kind="text", text=evt["delta"])
                elif etype == _EVT_REASONING_DELTA and evt.get("delta"):
                    yield ProviderChunk(kind="thinking", text=evt["delta"])
                elif etype == _EVT_ITEM_DONE and evt.get("item"):
                    output[evt.get("output_index", len(output))] = evt["item"]
                elif etype in (_EVT_COMPLETED, _EVT_INCOMPLETE):
                    terminal = etype
                    response = evt.get("response") or {}
                    usage_raw = response.get("usage")
                    incomplete_reason = (response.get("incomplete_details") or {}).get("reason", "")
                elif etype in _EVT_FAILED:
                    raise RuntimeError(f"{PROVIDER_OPENAI} API error: {_stream_error(evt)}")

        if terminal is None:
            raise RuntimeError(f"{PROVIDER_OPENAI}: stream ended before the response completed")
        # Usage before tool_use: a round's tool calls come last (same
        # contract as the other providers).
        usage = usage_with_cached(usage_raw, input_key="input_tokens", output_key="output_tokens")
        if usage is not None:
            yield ProviderChunk(kind="usage", usage=usage)
        # Raised after usage so the truncated round's tokens still count.
        if terminal == _EVT_INCOMPLETE:
            raise RuntimeError(
                f"{PROVIDER_OPENAI}: response incomplete ({incomplete_reason or 'unknown'})"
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
