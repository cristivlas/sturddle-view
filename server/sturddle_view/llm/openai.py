"""OpenAI provider (Responses API over SSE, Bearer API key).

Responses rather than chat-completions: newer models reject function tools
alongside reasoning on chat-completions, and only Responses streams
reasoning summaries. Setup, request body and SSE loop come from
`responses_compat.ResponsesProvider`.

Requests are stateless (`store: false`). Each round's output items
(encrypted reasoning, assistant messages with their `phase`, function
calls) go to the coordinator as one opaque `provider_output` chunk and come
back on the round's assistant message, replayed verbatim and in order --
OpenAI's guidance for manually managed history.

API keys come from platform.openai.com and are billed separately from a
ChatGPT subscription.
"""
from __future__ import annotations

from http import HTTPStatus
from typing import AsyncIterator

import httpx

from ..config import PROVIDER_OPENAI
from ._errors import extract_error_message, is_thinking_unsupported, thinking_unsupported
from .base import (
    CONTROL_TIMEOUT_S,
    Message,
    ProviderChunk,
    THINKING_NONE,
    ToolWireSpec,
    model_entry,
    thinking_entry,
)
from .responses_compat import ResponsesProvider
from .transcript import Transcript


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


class OpenAIProvider(ResponsesProvider):
    provider_name = PROVIDER_OPENAI
    default_base_url = "https://api.openai.com/v1"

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

    def _efforts(self) -> tuple[str, ...]:
        return _efforts(self._model)

    def _thinks(self) -> bool:
        return self._thinking_enabled or _always_reasons(self._model)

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
        body = self._request_body(system, messages, tools, force_tool_call)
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

        # only a request that asked for reasoning can be refused for it;
        # one turning it off isn't
        asks_reasoning = "summary" in body.get("reasoning", {})
        return self._stream_round(
            body, transcript, round_index,
            on_http_error=self._raise_if_thinking_unsupported if asks_reasoning else None,
        )
