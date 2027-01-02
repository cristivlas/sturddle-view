"""xAI Grok provider (Responses API over SSE, Bearer API key).

Speaks xAI's stateless `/v1/responses` endpoint via the shared
`responses_compat` wire layer. Requests set `store: false`, include
`reasoning.encrypted_content` when reasoning is active so encrypted reasoning
items come back and replay intact across rounds, and attach a per-turn
`prompt_cache_key` so multi-round narrator and verifier calls hit the same
xAI prompt-cache server.

Model listing uses `GET /v1/language-models` (chat/language models only,
excluding image/video/TTS generators). API keys come from console.x.ai.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any, AsyncIterator

import httpx

from ..config import PROVIDER_GROK
from ._errors import extract_error_message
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


_ENCRYPTED_REASONING_INCLUDE = "reasoning.encrypted_content"
_OFF = "none"
# these take no function tools, which analysis needs
_NO_TOOLS_MARKER = "multi-agent"


@dataclass(frozen=True, slots=True)
class _ReasoningSpec:
    efforts: tuple[str, ...] = ()
    can_disable: bool = False
    supported: bool = True


_NONE = _ReasoningSpec(supported=False)
_ALWAYS = _ReasoningSpec()
_LH = _ReasoningSpec(efforts=("low", "high"))
_LMH = _ReasoningSpec(efforts=("low", "medium", "high"))
_TO_XHIGH = _ReasoningSpec(efforts=("low", "medium", "high", "xhigh"))
_TO_MAX = _ReasoningSpec(efforts=("low", "medium", "high", "max"))
_TOGGLE_LM = _ReasoningSpec(efforts=("low", "medium"), can_disable=True)

# Per-model reasoning capabilities from docs.grok.com / docs.x.ai.
# Only grok-4.3 accepts reasoning.effort="none"; other reasoning models 400 on it.
_REASONING_SPECS = {
    "grok-5": _TO_MAX,
    "grok-4.7": _TO_XHIGH,
    "grok-4.6": _TO_XHIGH,
    "grok-4.5": _LMH,
    "grok-4.3": _TOGGLE_LM,
    "grok-4": _ALWAYS,
    "grok-build": _TO_XHIGH,
    "grok-code-fast": _ALWAYS,
    "grok-3-mini": _LH,
    "grok-3": _NONE,
    "grok-2": _NONE,
}


def _spec(model: str) -> _ReasoningSpec | None:
    if "-non-reasoning" in model:
        return _NONE
    entry = model_entry(_REASONING_SPECS, model)
    if entry is not None:
        return entry
    if "-reasoning" in model:
        return _ALWAYS
    return None


class GrokProvider(ResponsesProvider):
    provider_name = PROVIDER_GROK
    default_base_url = "https://api.grok.com/v1"

    def __init__(self, api_key: str, model: str, **kw: Any) -> None:
        super().__init__(api_key, model, **kw)
        self._spec = _spec(model)
        # Stable per provider instance (one analysis turn) for xAI prompt-cache routing.
        self._cache_key = str(uuid.uuid4())

    async def list_models(self) -> list[str]:
        """/language-models, kept to models that take our tools.
        Raises on auth or network failure so the UI falls back to free-text
        entry."""
        self._require_api_key(self._api_key)
        async with httpx.AsyncClient(timeout=CONTROL_TIMEOUT_S) as client:
            resp = await client.get(
                f"{self._base_url}/language-models", headers=self._auth_headers(),
            )
            if resp.status_code != HTTPStatus.OK:
                raise RuntimeError(
                    f"{PROVIDER_GROK} /language-models returned {resp.status_code}: "
                    f"{extract_error_message(resp.text)}"
                )
            body = resp.json()
        ids = (m.get("id") for m in body.get("models") or [] if isinstance(m, dict))
        return sorted({
            i for i in ids if isinstance(i, str) and i and _NO_TOOLS_MARKER not in i
        })

    def _always_reasons(self) -> bool:
        spec = self._spec
        return spec is not None and spec.supported and not spec.can_disable

    def _thinks(self) -> bool:
        return (self._spec is None or self._spec.supported) and (
            self._thinking_enabled or self._always_reasons()
        )

    def _efforts(self) -> tuple[str, ...]:
        return self._spec.efforts if self._spec else ()

    def thinking_caps(self, models: list[str]) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for m in models:
            spec = _spec(m)
            if spec is None:
                out[m] = thinking_entry()
            elif not spec.supported:
                out[m] = thinking_entry(THINKING_NONE)
            else:
                out[m] = thinking_entry(always_on=not spec.can_disable, efforts=spec.efforts)
        return out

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
        body["prompt_cache_key"] = self._cache_key
        shows_thinking = thinking is not False and self._thinks()
        if shows_thinking or self._always_reasons():
            # always-on models still reason on verifier sub-runs; keep
            # encrypted_content so follow-up rounds replay intact
            body["include"] = [_ENCRYPTED_REASONING_INCLUDE]
            if effort := self._effort():
                body["reasoning"] = {"effort": effort}
        elif self._spec is not None and self._spec.can_disable:
            body["reasoning"] = {"effort": _OFF}

        return self._stream_round(
            body, transcript, round_index,
            emit_thinking=shows_thinking,
        )
