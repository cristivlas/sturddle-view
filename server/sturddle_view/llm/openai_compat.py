"""Shared OpenAI-compatible chat-completions wire layer.

Canonical message/tool shape across the codebase is Anthropic's (spec
Providers). Any provider speaking OpenAI's `/v1/chat/completions` API --
Ollama's compat surface, Google Gemini's compat surface -- translates
to/from that shape here so the translation lives in exactly one place.

This module owns:
- the pure translation helpers (Anthropic <-> OpenAI for tools,
  messages, and streamed tool_calls),
- the SSE streaming loop (`stream_openai_compat`) that POSTs a request
  body and re-emits OpenAI deltas as Anthropic-style `ProviderChunk`s.

It does NOT own auth headers, base URLs, or the request-body assembly
that differs per provider -- callers build the body and pass headers in.
Harmony-marker scrubbing is applied to visible + reasoning text so local
models that leak channel tokens are handled uniformly; it is inert for
well-behaved cloud models.
"""
from __future__ import annotations

import json
from contextlib import aclosing
from http import HTTPStatus
from typing import Any, AsyncIterator, Callable

import httpx

from ._errors import ContextFull, extract_error_message
from .base import (
    LLMProvider,
    Message,
    ProviderChunk,
    ProviderUsage,
    TOOL_RESULT_BLOCK,
    ToolWireSpec,
)
from .harmony_strip import flush_harmony_carry, strip_harmony_text
from .transcript import Transcript


# Neutral key under which an opaque tool-call signature rides on the
# canonical (Anthropic-shaped) tool_use block. The wire mapping to/from
# Gemini's `extra_content.google.thought_signature` lives in this module;
# the canonical shape stays provider-agnostic.
TOOL_SIGNATURE_KEY = "tool_signature"
# Gemini's OpenAI-compat location for the same value.
_GEMINI_SIG_PATH = ("extra_content", "google", "thought_signature")
# OpenAI-compat request field selecting reasoning depth (or "none").
REASONING_EFFORT_KEY = "reasoning_effort"
# Stop reason of a reply cut at its token limit (OpenAI finish_reason and
# Ollama's native done_reason alike).
FINISH_LENGTH = "length"


def _read_gemini_signature(tool_call: dict) -> str:
    node: object = tool_call
    for key in _GEMINI_SIG_PATH:
        if not isinstance(node, dict):
            return ""
        node = node.get(key)
    return node if isinstance(node, str) else ""


def _gemini_signature_block(signature: str) -> dict:
    extra, google, leaf = _GEMINI_SIG_PATH
    return {extra: {google: {leaf: signature}}}


# ----- Translation helpers (pure functions; covered by unit tests) -----


def tools_anthropic_to_openai(tools: list[ToolWireSpec]) -> list[dict]:
    """Anthropic {name, description, input_schema} ->
    OpenAI {type, function: {name, description, parameters}}."""
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("input_schema", {}),
            },
        }
        for t in tools
    ]


def messages_anthropic_to_openai(messages: list[Message]) -> list[dict]:
    """Re-shape Anthropic-style messages into OpenAI's chat shape.

    - user/assistant strings pass through.
    - assistant content lists collapse text blocks into the `content`
      string and tool_use blocks into `tool_calls`.
    - user content lists carrying tool_results split into one
      `role: tool` message per result (OpenAI requires that).
    """
    out: list[dict] = []
    for m in messages:
        role = m.get("role")
        content = m.get("content")
        if role == "assistant" and isinstance(content, list):
            text_parts: list[str] = []
            tool_calls: list[dict] = []
            for block in content:
                btype = block.get("type")
                if btype == "text":
                    text_parts.append(block.get("text", ""))
                elif btype == "tool_use":
                    tc: dict = {
                        "id": block.get("id", ""),
                        "type": "function",
                        "function": {
                            "name": block.get("name", ""),
                            # ensure_ascii=False: keep accented text
                            # verbatim so the model can't parrot escapes.
                            "arguments": json.dumps(
                                block.get("input", {}), ensure_ascii=False
                            ),
                        },
                    }
                    # Echo back an opaque tool signature (Gemini requires
                    # its thought_signature on the first tool_call of each
                    # step or the follow-up request 400s).
                    sig = block.get(TOOL_SIGNATURE_KEY)
                    if sig:
                        tc.update(_gemini_signature_block(sig))
                    tool_calls.append(tc)
            new_msg: dict = {
                "role": "assistant",
                "content": "".join(text_parts),
            }
            if tool_calls:
                new_msg["tool_calls"] = tool_calls
            out.append(new_msg)
            continue
        if role == "user" and isinstance(content, list):
            # Collect tool_results into separate `tool` messages; mix
            # of tool_result + free text is unusual but we leave any
            # non-tool_result blocks in a residual user message.
            residual_text: list[str] = []
            for block in content:
                btype = block.get("type")
                if btype == TOOL_RESULT_BLOCK:
                    out.append({
                        "role": "tool",
                        "tool_call_id": block.get("tool_use_id", ""),
                        "content": block.get("content", ""),
                    })
                elif btype == "text":
                    residual_text.append(block.get("text", ""))
            if residual_text:
                out.append({"role": "user", "content": "".join(residual_text)})
            continue
        # Plain string content (or anything we don't transform) passes through.
        out.append({"role": role, "content": content})
    return out


def malformed_tool_args_detail(
    tool_name: str, raw_arguments: str, parse_error: str,
) -> str:
    """Format the reason a tool_call.arguments string is not valid JSON,
    embedding the raw bytes so the model (and the transcript) can see what
    it actually produced. Carried on the chunk's `tool_input_error` and fed
    back as a tool_result -- the model re-emits one clean call."""
    return (
        f"openai-compat: tool {tool_name!r} arguments are not valid JSON "
        f"({parse_error}); raw={raw_arguments!r}"
    )


def openai_tool_call_to_provider_chunk(tool_call: dict) -> ProviderChunk:
    """Accumulated OpenAI tool_call (from streamed deltas) -> Anthropic
    tool_use ProviderChunk.

    Bad JSON does not raise (that aborts the whole turn). Instead the
    chunk flows with empty `tool_input` and the failure on
    `tool_input_error`; the coordinator turns that into a structured
    error tool_result the model recovers from -- the same path an illegal
    move takes. We do NOT repair/merge at the parser: a model emitting two
    concatenated JSON objects is the only thing that knows which call it
    meant, so it re-emits one clean call. The transcript already captured
    the raw byte trail; the error string carries it too.
    """
    fn = tool_call.get("function", {}) or {}
    return tool_use_chunk(
        call_id=tool_call.get("id", "") or "",
        tool_name=fn.get("name", "") or "",
        args_raw=fn.get("arguments", ""),
        signature=_read_gemini_signature(tool_call),
    )


def tool_use_chunk(
    *, call_id: str, tool_name: str, args_raw: str, signature: str = "",
) -> ProviderChunk:
    """A tool call's JSON-string arguments -> tool_use ProviderChunk, with
    bad JSON -- or valid JSON that isn't an object (`[]`, `null`), which
    tools can't take -- carried on `tool_input_error` (see above)."""
    args: dict = {}
    tool_input_error: str | None = None
    if args_raw:
        try:
            parsed = json.loads(args_raw)
            parse_error = None if isinstance(parsed, dict) else "expected a JSON object"
        except json.JSONDecodeError as exc:
            parsed, parse_error = None, str(exc)
        if parse_error is None:
            args = parsed
        else:
            tool_input_error = malformed_tool_args_detail(
                tool_name=tool_name, raw_arguments=args_raw,
                parse_error=parse_error,
            )
    return ProviderChunk(
        kind="tool_use",
        tool_use_id=call_id,
        tool_name=tool_name,
        tool_input=args,
        tool_signature=signature,
        tool_input_error=tool_input_error,
    )


# ----- Streaming loop -----


async def iter_sse_json(
    provider: LLMProvider,
    *,
    url: str,
    body: dict[str, Any],
    headers: dict[str, str],
    error_label: str,
    transcript: Transcript | None,
    round_index: int,
    on_http_error: Callable[[int, str], None] | None = None,
) -> AsyncIterator[dict]:
    """POST `body` and yield each SSE `data:` payload as parsed JSON.

    Captures the request and every raw line to the transcript (before
    parsing, so a crash downstream still leaves the byte trail). A non-200
    raises RuntimeError prefixed with `error_label` so toasts name the
    failing provider; `on_http_error(status, body)` runs first and may
    raise a more specific error. `event:` lines and the terminal `[DONE]`
    are skipped.
    """
    await provider._tx_request(transcript, round_index, body)
    async with httpx.AsyncClient(timeout=None) as client:
        async with client.stream("POST", url, json=body, headers=headers) as resp:
            if resp.status_code != HTTPStatus.OK:
                raw = (await resp.aread()).decode("utf-8", errors="replace")
                await provider._tx_wire(
                    transcript, round_index, f"HTTP {resp.status_code}: {raw}"
                )
                if on_http_error is not None:
                    on_http_error(resp.status_code, raw)
                raise RuntimeError(
                    f"{error_label} API error {resp.status_code}: "
                    f"{extract_error_message(raw)}"
                )
            async for line in resp.aiter_lines():
                if not line:
                    continue
                await provider._tx_wire(transcript, round_index, line)
                if not line.startswith("data:"):
                    continue
                payload = line[len("data:"):].strip()
                if not payload or payload == "[DONE]":
                    continue
                try:
                    yield json.loads(payload)
                except json.JSONDecodeError as exc:
                    raise RuntimeError(
                        f"{error_label}: malformed SSE payload: {payload!r} ({exc})"
                    ) from exc


async def stream_openai_compat(
    provider: LLMProvider,
    *,
    url: str,
    body: dict[str, Any],
    headers: dict[str, str],
    error_label: str,
    transcript: Transcript | None,
    round_index: int,
    context_full_error: str | None = None,
) -> AsyncIterator[ProviderChunk]:
    """Run one OpenAI-compatible chat-completions SSE round.

    The caller assembles `body` (model, messages, tools, stream=True, plus
    any provider-specific fields) and `headers` (auth). This loop captures
    the request to the transcript, streams the SSE response, scrubs
    harmony markers from visible + reasoning text, and emits accumulated
    tool_calls after the text -- matching the "text first, tool_use last"
    ordering the coordinator's round reassembly expects.

    `error_label` prefixes the RuntimeError on a non-200 (e.g. "ollama",
    "gemini") so toasts name the failing provider. `provider` is only used
    for its transcript helpers (`_tx_request` / `_tx_wire`).
    `context_full_error`: ContextFull's message when the round stops on its
    token limit (finish_reason "length"); None lets such a round end normally.
    """
    # Per-line accumulator for tool_call deltas: id+name arrive once near
    # the start, arguments stream as a concatenated string. Keyed by the
    # delta's `index` (OpenAI protocol); Gemini sends each call whole with
    # an id and no index, so a new id opens a new call there, and an
    # index-less delta without one continues the last call. Insertion order
    # is the calls' order.
    tool_call_buf: dict[object, dict] = {}
    last_key: object = 0
    # Usage off the final chunk (servers send it when the request opts in
    # via stream_options.include_usage; some send it regardless). Last
    # non-empty payload wins.
    usage_raw: dict | None = None
    # Set on a round cut at its token limit: raised after the usage chunk,
    # so the round that filled the context still counts.
    context_full = False
    # Harmony marker carry-buffers. See harmony_strip.py -- some models
    # leak `<|...|>` tokens into both visible content AND the reasoning
    # channel; each needs its own carry because deltas interleave.
    text_carry: list[str] = []
    reason_carry: list[str] = []

    events = iter_sse_json(
        provider, url=url, body=body, headers=headers, error_label=error_label,
        transcript=transcript, round_index=round_index,
    )
    async with aclosing(events):
        async for evt in events:
            # Read usage BEFORE the choices guard: the usage-bearing
            # final chunk has an empty choices array.
            if isinstance(evt.get("usage"), dict):
                usage_raw = evt["usage"]
            choices = evt.get("choices") or []
            if not choices:
                continue
            if context_full_error and choices[0].get("finish_reason") == FINISH_LENGTH:
                context_full = True
            delta = choices[0].get("delta") or {}
            content = delta.get("content")
            if content:
                scrubbed = strip_harmony_text(content, text_carry)
                if scrubbed:
                    yield ProviderChunk(kind="text", text=scrubbed)
            # Some models stream chain-of-thought into `reasoning` and
            # never fill `content`. Surface as thinking so it lands in
            # the transcript labeled; the coordinator drops these for
            # the UI but counts the round.
            reasoning = delta.get("reasoning")
            if reasoning:
                scrubbed = strip_harmony_text(reasoning, reason_carry)
                if scrubbed:
                    yield ProviderChunk(kind="thinking", text=scrubbed)
            tc_deltas = delta.get("tool_calls") or []
            for tcd in tc_deltas:
                idx, call_id = tcd.get("index"), tcd.get("id")
                if idx is None:
                    idx = last_key
                    if call_id and (tool_call_buf.get(idx) or {}).get("id") not in (None, "", call_id):
                        idx = call_id
                last_key = idx
                slot = tool_call_buf.setdefault(idx, {
                    "id": "",
                    "type": "function",
                    "function": {"name": "", "arguments": ""},
                })
                if tcd.get("id"):
                    slot["id"] = tcd["id"]
                fn = tcd.get("function") or {}
                if fn.get("name"):
                    slot["function"]["name"] = fn["name"]
                if fn.get("arguments"):
                    slot["function"]["arguments"] += fn["arguments"]
                # Gemini rides the thought_signature on the tool_call's
                # extra_content; keep the first non-empty one we see for
                # this call (it arrives once, near the start).
                sig = _read_gemini_signature(tcd)
                if sig and not _read_gemini_signature(slot):
                    slot.update(_gemini_signature_block(sig))

    # Surface any held-back partial that never completed into a marker, so
    # user text containing literal `<` is not silently dropped at stream
    # end.
    tail = flush_harmony_carry(text_carry)
    if tail:
        yield ProviderChunk(kind="text", text=tail)
    reason_tail = flush_harmony_carry(reason_carry)
    if reason_tail:
        yield ProviderChunk(kind="thinking", text=reason_tail)

    # Usage before tool_use -- same ordering contract as the Anthropic
    # provider: a round's tool calls come last.
    usage = usage_with_cached(
        usage_raw, input_key="prompt_tokens", output_key="completion_tokens",
    )
    if usage is not None:
        yield ProviderChunk(kind="usage", usage=usage)
    if context_full:
        raise ContextFull(context_full_error)

    # Emit accumulated tool_calls (if any) AFTER text streaming completes
    # -- matches Anthropic's "text first, tool_use last" ordering that the
    # coordinator's round_chunks reassembly expects.
    for call in tool_call_buf.values():
        yield openai_tool_call_to_provider_chunk(call)


def usage_with_cached(
    usage_raw: dict | None, *, input_key: str, output_key: str,
) -> ProviderUsage | None:
    """OpenAI-family usage payload -> ProviderUsage, or None when absent.

    The input count is the TOTAL prompt, with cache reads and writes as
    disjoint shares under `<input_key>_details` (`cached_tokens`,
    `cache_write_tokens`; OpenAI's prompt-caching guide: ordinary input =
    input - cached - writes). Both are subtracted out because
    ProviderUsage.input_tokens is the uncached remainder. Chat completions
    names the keys prompt/completion_tokens, the Responses API
    input/output_tokens. Providers that don't report writes (Gemini) leave
    creation at 0."""
    if not usage_raw:
        return None
    def _int(v: Any) -> int:
        return v if isinstance(v, int) else 0
    total_in = _int(usage_raw.get(input_key))
    details = usage_raw.get(f"{input_key}_details")
    if not isinstance(details, dict):
        details = {}
    cached = _int(details.get("cached_tokens"))
    written = _int(details.get("cache_write_tokens"))
    return ProviderUsage(
        input_tokens=max(total_in - cached - written, 0),
        output_tokens=_int(usage_raw.get(output_key)),
        cache_read_input_tokens=cached,
        cache_creation_input_tokens=written,
    )


def ordered_param_names(input_schema: dict) -> list[str]:
    """Extract param names from a JSON Schema `input_schema`, ordered by
    `required` first (in declared order) then any remaining `properties`
    keys (dict insertion order). Drives positional-arg recovery in
    inline-recovery's BareJsonFlavor."""
    props = input_schema.get("properties") or {}
    if not isinstance(props, dict):
        return []
    required = input_schema.get("required") or []
    if not isinstance(required, list):
        required = []
    ordered: list[str] = []
    seen: set[str] = set()
    for name in required:
        if isinstance(name, str) and name in props and name not in seen:
            ordered.append(name)
            seen.add(name)
    for name in props:
        if name not in seen:
            ordered.append(name)
            seen.add(name)
    return ordered


def inline_recovery_args(
    tools: list[ToolWireSpec] | None,
) -> tuple[set[str], dict[str, list[str]]]:
    """Build the (tool_names, tool_schemas) pair that
    `recover_inline_tool_calls` needs from a wire tool list.

    Some models stream tool calls as prose; the recovery wrapper needs
    the tool-name set (call-syntax shape) and ordered param names per
    tool (positional bare-JSON shape).
    """
    tool_names: set[str] = set()
    tool_schemas: dict[str, list[str]] = {}
    for t in tools or []:
        n = t.get("name")
        if not n:
            continue
        tool_names.add(n)
        params = ordered_param_names(t.get("input_schema") or {})
        if params:
            tool_schemas[n] = params
    return tool_names, tool_schemas
