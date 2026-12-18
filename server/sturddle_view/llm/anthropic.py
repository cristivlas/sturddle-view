"""Anthropic provider.

Canonical wire shape (Anthropic native): tools/messages pass through
unmodified. The provider POSTs `/v1/messages` with `stream=true` and
re-emits each SSE delta as a ProviderChunk.

SSE shape we care about:
- `content_block_start` -- opens a block. For `tool_use` blocks the id
  and name arrive here; for `text` and `thinking` blocks, just the type.
- `content_block_delta` -- delta payload:
    * `text_delta` for text/thinking,
    * `input_json_delta.partial_json` for tool_use args (streamed JSON).
- `content_block_stop` -- closes the block. Tool_use chunks are built
  now (after we have the full input JSON) but held until `message_stop`.
- `message_start` / `message_delta` -- carry the `usage` accounting
  (input + cache fields up front, final output_tokens in the delta).
- `message_stop` -- terminal; we yield one `usage` chunk, then any held
  tool_use chunks: a round's tool calls come last.

Errors mid-stream arrive as `event: error` with a JSON envelope. HTTP
errors before the stream opens come back as a non-200 status.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any, AsyncIterator

import httpx

from ..config import PROVIDER_ANTHROPIC
from ..env_utils import env_int
from ._errors import extract_error_message
from .base import (
    THINKING_ADAPTIVE,
    THINKING_EXTENDED,
    THINKING_NONE,
    CONTROL_TIMEOUT_S,
    JSON_HEADERS,
    PROVIDER_OUTPUT_KEY,
    LLMProvider,
    Message,
    ProviderChunk,
    ProviderUsage,
    ToolWireSpec,
    thinking_entry,
)
from .transcript import Transcript


log = logging.getLogger(__name__)


_ANTHROPIC_BASE = "https://api.anthropic.com"
_ANTHROPIC_VERSION = "2023-06-01"
_MODELS_PATH = "/v1/models"
_MESSAGES_PATH = "/v1/messages"
_SSE_DATA_PREFIX = "data:"
_BUDGET_TOKENS_KEY = "budget_tokens"
# Spec doesn't constrain max_tokens; pick a generous cap so the model
# rarely truncates a coaching prose response. Env override for ops.
_DEFAULT_MAX_TOKENS = 4096
_MAX_TOKENS = env_int("SV_AI_MAX_TOKENS", _DEFAULT_MAX_TOKENS, min_value=1)
# Adaptive thinking: max_tokens caps thinking and the answer together, and
# at high effort the thinking alone outruns _MAX_TOKENS.
_DEFAULT_THINKING_MAX_TOKENS = 32000
_THINKING_MAX_TOKENS = env_int(
    "SV_AI_THINKING_MAX_TOKENS", _DEFAULT_THINKING_MAX_TOKENS, min_value=1,
)
_STOP_MAX_TOKENS = "max_tokens"
# Thinking blocks go back verbatim on tool rounds, so the model keeps its
# reasoning instead of re-deriving the board each round. Newer models bind
# a block to the history before it; a block whose history changed is
# dropped, not a 400 (needs the beta header).
_BLOCK_BINDING_BETA = "thinking-binding-controls-2026-08-01"
_BLOCK_BINDING = {"prefix_mismatch_behavior": "drop_block"}
# provider_output: the response's content layout, thinking blocks verbatim
_LAYOUT_KEY = "anthropic_layout"
_THINKING_BLOCKS = ("thinking", "redacted_thinking")
# Name fallback: Opus from this version on is adaptive-thinking only.
_ADAPTIVE_THINKING_MIN_MAJOR = 4
_ADAPTIVE_THINKING_MIN_MINOR = 6

# Thinking wire shapes, resolved from the Models API capability tree
# (capabilities.thinking.types.{adaptive,enabled}.supported):
#   THINKING_ADAPTIVE  {"type": "adaptive"}
#   THINKING_EXTENDED  {"type": "enabled", "budget_tokens": N}
#   THINKING_NONE      model takes no thinking config -- omit
# Off sends no thinking field -- the model's default.
# output_config.effort levels, as capabilities.effort names them.
_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
# models that think with the thinking field left out, from anthropic's
# docs. turning it off risks tool calls written as text, so off gets low
# effort instead, as the docs advise
_THINKS_BY_DEFAULT = frozenset({"claude-opus-5", "claude-sonnet-5", "claude-haiku-5-5"})
_OFF_EFFORT = "low"


@dataclass(frozen=True, slots=True)
class _ThinkingCaps:
    mode: str
    # capabilities.thinking.types.disabled.supported: False = thinking
    # can't be turned off; None = not reported.
    can_disable: bool | None = None
    efforts: tuple[str, ...] = ()


# model id -> caps; capabilities are static per id so process-lifetime
# caching is safe. Seeded by list_models(), extended by stream();
# fallback guesses are never cached.
_thinking_caps_cache: dict[str, _ThinkingCaps] = {}

# Usage fields copied off the wire; names match ProviderUsage fields.
_USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)


def _merge_usage(dst: dict[str, int], src: Any) -> None:
    """Fold a wire `usage` dict into `dst`, keeping only known int
    fields. message_start carries input + cache counts; message_delta
    re-states output_tokens cumulatively, so later merges win."""
    if not isinstance(src, dict):
        return
    for key in _USAGE_KEYS:
        val = src.get(key)
        if isinstance(val, int):
            dst[key] = val


def _thinking_mode_from_capabilities(model_obj: dict) -> str | None:
    """Resolve a model's thinking mode from a /v1/models item.

    Returns None when the payload carries no capability tree (older
    API surface) so callers can fall back.
    """
    caps = model_obj.get("capabilities")
    if not isinstance(caps, dict):
        return None
    types = (caps.get("thinking") or {}).get("types") or {}
    if (types.get("adaptive") or {}).get("supported"):
        return THINKING_ADAPTIVE
    if (types.get("enabled") or {}).get("supported"):
        return THINKING_EXTENDED
    return THINKING_NONE


def _thinking_caps_from_capabilities(model_obj: dict) -> _ThinkingCaps | None:
    """A /v1/models item's thinking caps; None without a capability tree."""
    mode = _thinking_mode_from_capabilities(model_obj)
    if mode is None:
        return None
    caps = model_obj["capabilities"]
    types = (caps.get("thinking") or {}).get("types") or {}
    effort = caps.get("effort") or {}
    return _ThinkingCaps(
        mode=mode,
        can_disable=(types.get("disabled") or {}).get("supported"),
        efforts=tuple(
            level for level in _EFFORT_LEVELS
            if (effort.get(level) or {}).get("supported")
        ),
    )


def _thinking_mode_fallback(model: str) -> str:
    """Heuristic used only when the Models API is unreachable.

    Opus >= 4.6 and the Fable/Mythos families are adaptive-only;
    everything else takes the extended (budget_tokens) shape.
    """
    if re.match(r"claude-(fable|mythos)-", model or ""):
        return THINKING_ADAPTIVE
    m = re.match(r"claude-opus-(\d+)-(\d+)", model or "")
    if m and (int(m.group(1)), int(m.group(2))) >= (
        _ADAPTIVE_THINKING_MIN_MAJOR, _ADAPTIVE_THINKING_MIN_MINOR
    ):
        return THINKING_ADAPTIVE
    return THINKING_EXTENDED


class _ToolUseAccumulator:
    """Builds one tool_use ProviderChunk from streamed input_json_delta
    fragments. Anthropic streams the args as a JSON string in pieces; we
    concatenate, then parse at content_block_stop. Bad JSON raises so the
    coordinator surfaces it -- silently coercing to {} would hide the
    real problem."""

    def __init__(self, tool_use_id: str, tool_name: str) -> None:
        self.tool_use_id = tool_use_id
        self.tool_name = tool_name
        self._partial: list[str] = []

    def append_partial_json(self, frag: str) -> None:
        self._partial.append(frag)

    def to_chunk(self) -> ProviderChunk:
        raw = "".join(self._partial)
        if raw:
            try:
                args = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise RuntimeError(
                    f"{PROVIDER_ANTHROPIC}: tool {self.tool_name!r} arguments not valid "
                    f"JSON ({exc}); raw={raw!r}"
                ) from exc
        else:
            args = {}
        return ProviderChunk(
            kind="tool_use",
            tool_use_id=self.tool_use_id,
            tool_name=self.tool_name,
            tool_input=args,
        )


def _held_chunks(
    usage_fields: dict[str, int], pending_tools: list[ProviderChunk],
    truncated: bool = False, layout: list[dict] | None = None,
    cut_id: str | None = None,
) -> list[ProviderChunk]:
    """End-of-stream flush: usage first, then a truncated marker and the
    thinking layout, then the held tool_use chunks, less `cut_id` (a call
    the cap cut off)."""
    pending_tools = [c for c in pending_tools if not cut_id or c.tool_use_id != cut_id]
    held: list[ProviderChunk] = []
    if usage_fields:
        held.append(ProviderChunk(kind="usage", usage=ProviderUsage(**usage_fields)))
    if truncated:
        held.append(ProviderChunk(kind="truncated"))
    # a thinking block cut off at the cap has no signature: never sent back
    layout = [
        b for b in layout or ()
        if b.get("type") != "thinking" or b["block"].get("signature")
    ]
    if any(b.get("type") in _THINKING_BLOCKS for b in layout):
        held.append(ProviderChunk(
            kind="provider_output", provider_output=json.dumps({_LAYOUT_KEY: layout}),
        ))
    return [*held, *pending_tools]


def _cut_id(truncated: bool, layout: list[dict]) -> str | None:
    """The call the cap cut off: the response's last block, when a call."""
    if truncated and layout and layout[-1].get("type") == "tool_use":
        return layout[-1].get("id")
    return None


def _wire_messages(messages: list[Message], passback: bool) -> list[Message]:
    """`messages` as sent: an assistant turn's thinking blocks put back where
    they were (when `passback`), the stored layout itself never sent."""
    out: list[Message] = []
    for m in messages:
        if PROVIDER_OUTPUT_KEY not in m:
            out.append(m)
            continue
        layout = _stored_layout(m[PROVIDER_OUTPUT_KEY]) if passback else None
        m = {k: v for k, v in m.items() if k != PROVIDER_OUTPUT_KEY}
        if layout:
            m["content"] = _with_thinking(m.get("content"), layout)
        out.append(m)
    return out


def _stored_layout(raw: Any) -> list[dict] | None:
    """The layout a provider_output holds; None for another provider's."""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    layout = data.get(_LAYOUT_KEY) if isinstance(data, dict) else None
    return layout if isinstance(layout, list) else None


def _with_thinking(content: Any, layout: list[dict]) -> list[dict]:
    """The response as it came, thinking blocks verbatim: a thinking block
    binds the text before it, so the raw text goes back, not the
    coordinator's cleaned copy. Only calls the coordinator kept go back
    (not one the output cap cut off), and no thinking after the last of
    them (a turn can't end in one)."""
    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else list(content or [])
    calls = {b.get("id"): b for b in blocks if b.get("type") == "tool_use"}
    out: list[dict] = []
    for item in layout:
        kind = item.get("type")
        if kind in _THINKING_BLOCKS:
            out.append(item["block"])
        elif kind == "text":
            # the API rejects a blank text block
            if (item.get("text") or "").strip():
                out.append({"type": "text", "text": item["text"]})
        elif kind == "tool_use" and item.get("id") in calls:
            out.append(calls.pop(item["id"]))
    while out and out[-1].get("type") in _THINKING_BLOCKS:
        out.pop()
    out.extend(calls.values())
    if not any(b.get("type") not in _THINKING_BLOCKS for b in out):
        return blocks
    return out


class AnthropicProvider(LLMProvider):
    provider_name = PROVIDER_ANTHROPIC

    def __init__(
        self,
        api_key: str,
        model: str,
        *,
        thinking_enabled: bool = False,
        thinking_budget_tokens: int = 0,
        thinking_effort: str = "",
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._thinking_enabled = thinking_enabled
        self._thinking_budget_tokens = thinking_budget_tokens
        # "" = the model's default
        self._thinking_effort = thinking_effort

    def _headers(self) -> dict[str, str]:
        return {
            "x-api-key": self._api_key,
            "anthropic-version": _ANTHROPIC_VERSION,
            **JSON_HEADERS,
        }

    async def _get_json(self, path: str) -> Any:
        """GET a control-plane endpoint; RuntimeError on non-200."""
        async with httpx.AsyncClient(timeout=CONTROL_TIMEOUT_S) as client:
            resp = await client.get(f"{_ANTHROPIC_BASE}{path}", headers=self._headers())
        if resp.status_code != HTTPStatus.OK:
            raise RuntimeError(
                f"{PROVIDER_ANTHROPIC} {path} returned {resp.status_code}: "
                f"{extract_error_message(resp.text)}"
            )
        return resp.json()

    async def _resolve_thinking_caps(self) -> _ThinkingCaps:
        """Thinking caps for the configured model, capability-driven.

        Cache hit (seeded by list_models() or a prior call) is free;
        a miss fetches GET /v1/models/{id}. Fetch failure falls back to
        the name heuristic without caching it.
        """
        cached = _thinking_caps_cache.get(self._model)
        if cached is not None:
            return cached
        fallback = _ThinkingCaps(_thinking_mode_fallback(self._model))
        try:
            caps = _thinking_caps_from_capabilities(
                await self._get_json(f"{_MODELS_PATH}/{self._model}")
            )
        except Exception as e:
            log.warning(
                "%s: capability lookup failed for %s; using name heuristic: %s",
                PROVIDER_ANTHROPIC, self._model, e,
            )
            return fallback
        if caps is None:
            return fallback
        _thinking_caps_cache[self._model] = caps
        return caps

    def _thinks(self, caps: _ThinkingCaps, thinking: bool | None) -> bool:
        """Whether the model thinks this call: a model that can't turn
        thinking off does whatever the setting (verifier included)."""
        return caps.can_disable is False or (thinking is not False and self._thinking_enabled)

    def _off_effort(self) -> str:
        return _OFF_EFFORT if self._model in _THINKS_BY_DEFAULT else ""

    def _effort(self, caps: _ThinkingCaps, thinking: bool | None) -> str:
        """The effort a call sends; "" for none."""
        if not self._thinks(caps, thinking):
            return self._off_effort()
        return self._thinking_effort if self._thinking_effort in caps.efforts else ""

    async def effort_in_force(self) -> str:
        # no key: the round fails before sending anything
        if not self._api_key:
            return ""
        # off with no effort saved: nothing to look up
        if not (self._thinking_enabled or self._thinking_effort):
            return self._off_effort()
        return self._effort(await self._resolve_thinking_caps(), None)

    def _thinking_param(self, mode: str) -> dict | None:
        if mode == THINKING_ADAPTIVE:
            # newer models default display to "omitted": empty thinking text
            return {"type": "adaptive", "display": "summarized"}
        if mode == THINKING_EXTENDED:
            return {"type": "enabled", _BUDGET_TOKENS_KEY: self._thinking_budget_tokens}
        return None

    async def list_models(self) -> list[str]:
        """List available Anthropic models via GET /v1/models.

        Requires the user's API key. Raises RuntimeError on
        auth / network failure so the API layer can surface a useful
        error to the UI. Side effect: seeds the thinking-caps cache
        from each item's capability tree for thinking_caps().
        """
        self._require_api_key(self._api_key)
        body = await self._get_json(_MODELS_PATH)
        data = body.get("data") or []
        ids = []
        for m in data:
            if not (isinstance(m, dict) and m.get("id")):
                continue
            ids.append(m["id"])
            caps = _thinking_caps_from_capabilities(m)
            if caps is not None:
                _thinking_caps_cache[m["id"]] = caps
        return sorted(set(ids))

    def thinking_caps(self, models: list[str]) -> dict[str, dict]:
        """Per-model thinking controls for the Settings UI.

        Cache entries come from list_models(); ids the capability tree
        didn't cover resolve via the name heuristic.
        """
        out = {}
        for m in models:
            caps = _thinking_caps_cache.get(m) or _ThinkingCaps(_thinking_mode_fallback(m))
            out[m] = thinking_entry(
                caps.mode,
                always_on=caps.can_disable is False,
                efforts=caps.efforts,
            )
        return out

    async def stream(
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
            "max_tokens": _MAX_TOKENS,
            "stream": True,
            # Top-level auto-caching: places one cache breakpoint on the
            # last cacheable block, so each agent round reads the prior
            # round's full prefix (tools + system + history) at ~0.1x
            # instead of re-billing it. Prefixes below the model's
            # cacheable minimum silently don't cache -- no error.
            "cache_control": {"type": "ephemeral"},
        }
        if system:
            body["system"] = system
        if tools:
            # `force_tool_call` is ignored: newer models 400 on forced
            # tool_choice and the Models API exposes no flag to detect it.
            # The coordinator's nudge covers a tool-free reply.
            body["tools"] = tools
        # `thinking=False` forces it off for this call (verifier sub-runs).
        # Off sends no thinking field; a model that thinks by default gets
        # low effort (_THINKS_BY_DEFAULT).
        # max_tokens caps thinking and the answer together; a model that can
        # think adaptively may do so with the setting off (always-on,
        # default-on), so the lift doesn't wait on the setting. Off: no
        # lookup -- the cached caps, else the name heuristic, which takes
        # some default-on models for budget ones (no lift until cached).
        thinks_on = (thinking is not False and self._thinking_enabled) or self._thinking_effort
        if thinks_on:
            caps = await self._resolve_thinking_caps()
        else:
            caps = _thinking_caps_cache.get(self._model) or _ThinkingCaps(
                _thinking_mode_fallback(self._model),
            )
        if caps.mode == THINKING_ADAPTIVE:
            body["max_tokens"] = max(_MAX_TOKENS, _THINKING_MAX_TOKENS)
        if thinks_on:
            # A model that can't turn thinking off thinks whatever the
            # setting, so its effort applies either way, verifier included.
            wanted = self._thinks(caps, thinking)
            param = self._thinking_param(caps.mode) if wanted and thinking is not False else None
            if param is not None:
                body["thinking"] = param
                # Anthropic requires max_tokens > budget_tokens; lift the
                # cap so visible output isn't squeezed by reasoning.
                if _BUDGET_TOKENS_KEY in param:
                    body["max_tokens"] = _MAX_TOKENS + self._thinking_budget_tokens
        if effort := self._effort(caps, thinking):
            body["output_config"] = {"effort": effort}
        passback = (body.get("thinking") or {}).get("type") == "adaptive"
        headers = self._headers()
        if passback:
            body["thinking"] = {**body["thinking"], "block_binding": _BLOCK_BINDING}
            headers["anthropic-beta"] = _BLOCK_BINDING_BETA
        body["messages"] = _wire_messages(messages, passback)

        log.info(
            "%s stream: model=%s thinking=%s",
            PROVIDER_ANTHROPIC,
            self._model,
            body.get("thinking"),
        )
        await self._tx_request(transcript, round_index, body)

        # Index -> open block state. For text/thinking we just remember
        # the kind so deltas route correctly; for tool_use we keep a full
        # accumulator, build the chunk at content_block_stop, and hold it
        # in `pending_tools` until message_stop -- the usage chunk goes
        # first, the round's tool calls last.
        open_text_kinds: dict[int, str] = {}
        open_tools: dict[int, _ToolUseAccumulator] = {}
        pending_tools: list[ProviderChunk] = []
        usage_fields: dict[str, int] = {}
        truncated = False
        flushed = False
        # The response's blocks in order, thinking ones verbatim (passback).
        layout: list[dict] = []
        open_thinking: dict[int, dict] = {}
        open_layout_text: dict[int, dict] = {}
        # a call whose arguments the cap cut off: raised unless it was
        cut_call: RuntimeError | None = None

        async with httpx.AsyncClient(timeout=None) as client:
            async with client.stream(
                "POST", f"{_ANTHROPIC_BASE}{_MESSAGES_PATH}", json=body, headers=headers,
            ) as resp:
                if resp.status_code != HTTPStatus.OK:
                    raw = (await resp.aread()).decode("utf-8", errors="replace")
                    await self._tx_wire(transcript, round_index, f"HTTP {resp.status_code}: {raw}")
                    raise RuntimeError(
                        f"{PROVIDER_ANTHROPIC} API error {resp.status_code}: "
                        f"{extract_error_message(raw)}"
                    )
                async for line in resp.aiter_lines():
                    if not line:
                        continue
                    await self._tx_wire(transcript, round_index, line)
                    # Anthropic SSE: alternating `event: <name>` and
                    # `data: <json>`. We only act on data lines; the event
                    # type is also carried inside the JSON payload as
                    # `type`, so we route off that and ignore the event:
                    # marker.
                    if not line.startswith(_SSE_DATA_PREFIX):
                        continue
                    payload = line[len(_SSE_DATA_PREFIX):].strip()
                    if not payload:
                        continue
                    try:
                        evt = json.loads(payload)
                    except json.JSONDecodeError as exc:
                        raise RuntimeError(
                            f"{PROVIDER_ANTHROPIC}: malformed SSE payload: {payload!r} ({exc})"
                        ) from exc
                    etype = evt.get("type")
                    if etype == "content_block_start":
                        idx = evt.get("index", 0)
                        block = evt.get("content_block") or {}
                        btype = block.get("type")
                        if btype == "tool_use":
                            open_tools[idx] = _ToolUseAccumulator(
                                tool_use_id=block.get("id", "") or "",
                                tool_name=block.get("name", "") or "",
                            )
                            layout.append({"type": btype, "id": block.get("id", "")})
                        elif btype in ("text", "thinking"):
                            open_text_kinds[idx] = btype
                            if btype == "thinking":
                                open_thinking[idx] = {
                                    "type": "thinking",
                                    "thinking": block.get("thinking") or "",
                                    "signature": block.get("signature") or "",
                                }
                                layout.append({"type": btype, "block": open_thinking[idx]})
                            else:
                                open_layout_text[idx] = {"type": btype, "text": block.get("text") or ""}
                                layout.append(open_layout_text[idx])
                        elif btype == "redacted_thinking":
                            layout.append({"type": btype, "block": dict(block)})
                    elif etype == "content_block_delta":
                        idx = evt.get("index", 0)
                        delta = evt.get("delta") or {}
                        dtype = delta.get("type")
                        if dtype == "text_delta":
                            kind = open_text_kinds.get(idx, "text")
                            text = delta.get("text") or ""
                            if idx in open_layout_text:
                                open_layout_text[idx]["text"] += text
                            if text:
                                yield ProviderChunk(kind=kind, text=text)
                        elif dtype == "thinking_delta":
                            # Anthropic's extended thinking surfaces here
                            # (separate from text_delta on thinking blocks).
                            text = delta.get("thinking") or ""
                            if idx in open_thinking:
                                open_thinking[idx]["thinking"] += text
                            if text:
                                yield ProviderChunk(kind="thinking", text=text)
                        elif dtype == "signature_delta":
                            if idx in open_thinking:
                                open_thinking[idx]["signature"] += delta.get("signature") or ""
                        elif dtype == "input_json_delta":
                            acc = open_tools.get(idx)
                            if acc is not None:
                                acc.append_partial_json(delta.get("partial_json", "") or "")
                    elif etype == "content_block_stop":
                        idx = evt.get("index", 0)
                        acc = open_tools.pop(idx, None)
                        if acc is not None:
                            try:
                                pending_tools.append(acc.to_chunk())
                            except RuntimeError as exc:
                                cut_call = exc
                        open_text_kinds.pop(idx, None)
                    elif etype == "message_start":
                        message = evt.get("message") or {}
                        _merge_usage(usage_fields, message.get("usage"))
                        if message.get("input_transformations"):
                            log.info(
                                "%s input_transformations: %s",
                                PROVIDER_ANTHROPIC, message["input_transformations"],
                            )
                    elif etype == "message_delta":
                        _merge_usage(usage_fields, evt.get("usage"))
                        stop = (evt.get("delta") or {}).get("stop_reason")
                        truncated = truncated or stop == _STOP_MAX_TOKENS
                    elif etype == "message_stop":
                        if cut_call is not None and not truncated:
                            raise cut_call
                        for chunk in _held_chunks(
                            usage_fields, pending_tools, truncated, layout if passback else None,
                            _cut_id(truncated, layout),
                        ):
                            yield chunk
                        flushed = True
                    elif etype == "error":
                        err = evt.get("error") or {}
                        msg = err.get("message") or json.dumps(err)
                        raise RuntimeError(f"{PROVIDER_ANTHROPIC} stream error: {msg}")
                    # ping carries no chunk-relevant data for us.
                # Defensive: a stream that closed without message_stop still
                # surfaces whatever was held back.
                if not flushed:
                    if cut_call is not None and not truncated:
                        raise cut_call
                    for chunk in _held_chunks(
                        usage_fields, pending_tools, truncated, layout if passback else None,
                        _cut_id(truncated, layout),
                    ):
                        yield chunk
