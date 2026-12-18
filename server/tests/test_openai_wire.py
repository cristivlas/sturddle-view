"""OpenAI provider wire-level tests (mocked HTTP, Responses API).

httpx is mocked at the module level: /models uses openai's own httpx, the
stream uses openai_compat's (shared SSE plumbing).
"""
from __future__ import annotations

import json
from typing import AsyncIterator

import pytest

from sturddle_view.llm import openai as openai_mod
from sturddle_view.llm._errors import ThinkingUnsupported
from sturddle_view.llm import openai_compat as openai_compat_mod
from sturddle_view.llm.base import PROVIDER_OUTPUT_KEY
from sturddle_view.llm.openai import OpenAIProvider, messages_anthropic_to_responses


TOOLS = [{"name": "analyze", "description": "d", "input_schema": {"type": "object"}}]


# ---------- list_models ----------------------------------------------


class _FakeResponse:
    def __init__(self, status_code: int, body: dict | str = "") -> None:
        self.status_code = status_code
        self._body = body

    def json(self) -> dict:
        assert isinstance(self._body, dict)
        return self._body

    @property
    def text(self) -> str:
        return self._body if isinstance(self._body, str) else json.dumps(self._body)


class _FakeGetClient:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response
        self.last_url: str | None = None
        self.last_headers: dict | None = None

    async def __aenter__(self) -> "_FakeGetClient":
        return self

    async def __aexit__(self, *args) -> None:
        return

    async def get(self, url: str, *, headers: dict | None = None) -> _FakeResponse:
        self.last_url = url
        self.last_headers = headers
        return self._response


def _install_get(monkeypatch, response: _FakeResponse) -> _FakeGetClient:
    client = _FakeGetClient(response)

    class _ShimHttpx:
        AsyncClient = lambda *a, **kw: client  # noqa: E731

    monkeypatch.setattr(openai_mod, "httpx", _ShimHttpx)
    return client


@pytest.mark.asyncio
async def test_list_models_keeps_chat_models(monkeypatch):
    body = {"data": [{"id": i} for i in (
        "gpt-5", "gpt-4.1-mini", "o4-mini", "chatgpt-4o-latest", "gpt-5-codex",
        "gpt-4o-audio-preview", "gpt-realtime", "gpt-image-1", "o3-deep-research",
        "text-embedding-3-small", "whisper-1", "dall-e-3",
    )]}
    client = _install_get(monkeypatch, _FakeResponse(200, body))
    p = OpenAIProvider(api_key="k-secret", model="m")
    assert await p.list_models() == [
        "chatgpt-4o-latest", "gpt-4.1-mini", "gpt-5", "gpt-5-codex", "o4-mini",
    ]
    assert client.last_url == "https://api.openai.com/v1/models"
    assert client.last_headers["Authorization"] == "Bearer k-secret"


@pytest.mark.asyncio
async def test_list_models_raises_on_http_error(monkeypatch):
    _install_get(monkeypatch, _FakeResponse(401, {"error": {"message": "bad key"}}))
    p = OpenAIProvider(api_key="k", model="m")
    with pytest.raises(RuntimeError, match="openai /models returned 401: bad key"):
        await p.list_models()


@pytest.mark.asyncio
async def test_list_models_without_key_raises():
    with pytest.raises(RuntimeError, match="API key"):
        await OpenAIProvider(api_key="", model="m").list_models()


# ---------- stream ---------------------------------------------------


class _CapturingStreamClient:
    last_body: dict | None = None
    last_url: str | None = None
    last_headers: dict | None = None

    async def __aenter__(self) -> "_CapturingStreamClient":
        return self

    async def __aexit__(self, *args) -> None:
        return

    def stream(self, method, url, *, json=None, headers=None):
        type(self).last_body = json
        type(self).last_url = url
        type(self).last_headers = headers
        return _StreamCM()


class _StreamResponse:
    status_code = 200
    lines: list[str] = []

    async def aiter_lines(self) -> AsyncIterator[str]:
        for line in type(self).lines:
            yield line


class _StreamCM:
    response_cls: type[_StreamResponse] = _StreamResponse

    async def __aenter__(self) -> _StreamResponse:
        return type(self).response_cls()

    async def __aexit__(self, *args) -> None:
        return


def _sse(*events: dict) -> list[str]:
    lines: list[str] = []
    for e in events:
        lines += [f"event: {e['type']}", f"data: {json.dumps(e)}", ""]
    return lines


_HI = {"type": "response.output_text.delta", "delta": "hi"}
_COMPLETED = {"type": "response.completed", "response": {}}


def _install_stream(monkeypatch, *events: dict, terminal: dict | None = _COMPLETED) -> type[_CapturingStreamClient]:
    body = events or (_HI,)
    _StreamResponse.lines = _sse(*body, *([terminal] if terminal else []))

    class _ShimHttpx:
        AsyncClient = lambda *a, **kw: _CapturingStreamClient()  # noqa: E731

    monkeypatch.setattr(openai_compat_mod, "httpx", _ShimHttpx)
    return _CapturingStreamClient


async def _drain(provider, **kw) -> list:
    return [c async for c in provider.stream(system="SYS", messages=[], **kw)]


async def _drain_calls(provider) -> list:
    return [c for c in await _drain(provider) if c.kind == "tool_use"]


def _item_done(item: dict, output_index: int | None = None) -> dict:
    evt = {"type": "response.output_item.done", "item": item}
    if output_index is not None:
        evt["output_index"] = output_index
    return evt


def _call(call_id: str, args: str = "{}") -> dict:
    return {"type": "function_call", "call_id": call_id, "name": "analyze", "arguments": args}


@pytest.mark.asyncio
async def test_stream_posts_stateless_request_to_responses(monkeypatch):
    cls = _install_stream(monkeypatch)
    chunks = await _drain(OpenAIProvider(api_key="k", model="gpt-x"))
    assert [c.text for c in chunks if c.kind == "text"] == ["hi"]
    assert cls.last_url == "https://api.openai.com/v1/responses"
    assert cls.last_headers["Authorization"] == "Bearer k"
    body = cls.last_body
    assert body["model"] == "gpt-x"
    assert body["instructions"] == "SYS"
    assert body["stream"] is True
    assert body["store"] is False


@pytest.mark.asyncio
async def test_tools_sent_non_strict_and_forcing_requires_a_call(monkeypatch):
    cls = _install_stream(monkeypatch)
    p = OpenAIProvider(api_key="k", model="m")
    await _drain(p, tools=TOOLS, force_tool_call=True)
    assert cls.last_body["tools"] == [{
        "type": "function", "name": "analyze", "description": "d",
        "parameters": {"type": "object"}, "strict": False,
    }]
    assert cls.last_body["tool_choice"] == "required"
    await _drain(p, tools=TOOLS)
    assert "tool_choice" not in cls.last_body


@pytest.mark.asyncio
async def test_thinking_off_sends_no_reasoning(monkeypatch):
    # Off means the model's default: some models can't turn reasoning off.
    cls = _install_stream(monkeypatch)
    await _drain(OpenAIProvider(api_key="k", model="m"))
    assert "reasoning" not in cls.last_body


@pytest.mark.asyncio
async def test_thinking_on_requests_summary(monkeypatch):
    cls = _install_stream(monkeypatch)
    p = OpenAIProvider(api_key="k", model="m", thinking_enabled=True)
    await _drain(p, tools=TOOLS, force_tool_call=True)
    assert cls.last_body["reasoning"] == {"summary": "auto"}
    await _drain(p, thinking=False)
    assert "reasoning" not in cls.last_body


@pytest.mark.parametrize("effort, sent", [
    ("high", {"effort": "high"}),
    ("", {}),      # nothing saved: the model's default
    ("max", {}),   # not a level this model takes
])
@pytest.mark.asyncio
async def test_thinking_effort_setting_reaches_the_wire(monkeypatch, effort, sent):
    cls = _install_stream(monkeypatch)
    p = OpenAIProvider(api_key="k", model="gpt-5.5", thinking_enabled=True, thinking_effort=effort)
    await _drain(p)
    assert cls.last_body["reasoning"] == {**sent, "summary": "auto"}


class _RefusingResponse(_StreamResponse):
    status_code = 400
    body = b'{"error":{"message":"Unsupported parameter: \'reasoning.effort\' is not supported with this model."}}'

    async def aread(self) -> bytes:
        return self.body


@pytest.mark.parametrize("thinking, error", [
    (True, ThinkingUnsupported),
    # Without a reasoning request the same body is just a provider error.
    (False, RuntimeError),
])
@pytest.mark.asyncio
async def test_reasoning_refusal_maps_to_thinking_unsupported(monkeypatch, thinking, error):
    _install_stream(monkeypatch)
    monkeypatch.setattr(_StreamCM, "response_cls", _RefusingResponse)
    p = OpenAIProvider(api_key="k", model="chat-latest", thinking_enabled=thinking)
    with pytest.raises(error) as excinfo:
        await _drain(p)
    assert (type(excinfo.value) is ThinkingUnsupported) == thinking
    if thinking:
        assert str(excinfo.value) == '"chat-latest" does not support extended thinking'


@pytest.mark.asyncio
async def test_round_streams_text_thinking_then_usage_output_and_calls(monkeypatch):
    reasoning = {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "enc"}
    message = {"type": "message", "id": "msg_1", "role": "assistant", "phase": "commentary",
               "content": [{"type": "output_text", "text": "hi"}]}
    items = [reasoning, message, _call("c1", '{"depth": 20}'), _call("c2")]
    _install_stream(
        monkeypatch,
        {"type": "response.reasoning_summary_text.delta", "delta": "hmm"},
        _item_done(reasoning),
        _HI,
        _item_done(message),
        _item_done(items[2]),
        _item_done(items[3]),
        # OpenAI prompt-caching guide's example: 12000 - 4000 - 7000.
        terminal={"type": "response.completed", "response": {"usage": {
            "input_tokens": 12000, "output_tokens": 80,
            "input_tokens_details": {"cached_tokens": 4000, "cache_write_tokens": 7000},
        }}},
    )
    chunks = await _drain(OpenAIProvider(api_key="k", model="m"))
    assert [c.kind for c in chunks] == [
        "thinking", "text", "usage", "provider_output", "tool_use", "tool_use",
    ]
    usage = chunks[2].usage
    assert (
        usage.input_tokens, usage.cache_read_input_tokens,
        usage.cache_creation_input_tokens, usage.output_tokens,
    ) == (1000, 4000, 7000, 80)
    # The whole round, in stream order, ahead of the calls (the coordinator
    # stops reading at a call).
    assert json.loads(chunks[3].provider_output) == items
    assert [(c.tool_use_id, c.tool_input) for c in chunks[4:]] == [("c1", {"depth": 20}), ("c2", {})]


@pytest.mark.asyncio
async def test_output_kept_in_response_order_when_items_finish_out_of_order(monkeypatch):
    first, second = _call("c1"), _call("c2")
    _install_stream(monkeypatch, _item_done(second, 1), _item_done(first, 0))
    chunks = await _drain(OpenAIProvider(api_key="k", model="m"))
    assert json.loads(chunks[0].provider_output) == [first, second]
    assert [c.tool_use_id for c in chunks[1:]] == ["c1", "c2"]


@pytest.mark.asyncio
async def test_bad_call_arguments_flow_as_tool_input_error(monkeypatch):
    _install_stream(monkeypatch, _item_done(_call("c1", "{bad")))
    (chunk,) = await _drain_calls(OpenAIProvider(api_key="k", model="m"))
    assert chunk.tool_input == {}
    assert "not valid JSON" in chunk.tool_input_error


@pytest.mark.parametrize("args", ["[]", "null", '"x"'])
@pytest.mark.asyncio
async def test_non_object_call_arguments_flow_as_tool_input_error(monkeypatch, args):
    _install_stream(monkeypatch, _item_done(_call("c1", args)))
    (chunk,) = await _drain_calls(OpenAIProvider(api_key="k", model="m"))
    assert chunk.tool_input == {}
    assert "expected a JSON object" in chunk.tool_input_error


@pytest.mark.asyncio
async def test_refusal_streams_as_text(monkeypatch):
    _install_stream(monkeypatch, {"type": "response.refusal.delta", "delta": "I can't help."})
    chunks = await _drain(OpenAIProvider(api_key="k", model="m"))
    assert [(c.kind, c.text) for c in chunks] == [("text", "I can't help.")]


@pytest.mark.asyncio
async def test_failed_response_raises_with_message(monkeypatch):
    _install_stream(monkeypatch, {
        "type": "response.failed",
        "response": {"error": {"code": "server_error", "message": "boom"}},
    })
    with pytest.raises(RuntimeError, match="openai API error: boom"):
        await _drain(OpenAIProvider(api_key="k", model="m"))


@pytest.mark.asyncio
async def test_incomplete_response_raises_after_usage(monkeypatch):
    _install_stream(monkeypatch, _HI, terminal={"type": "response.incomplete", "response": {
        "incomplete_details": {"reason": "max_output_tokens"},
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }})
    seen: list = []
    with pytest.raises(RuntimeError, match=r"response incomplete \(max_output_tokens\)"):
        async for c in OpenAIProvider(api_key="k", model="m").stream(system="S", messages=[]):
            seen.append(c.kind)
    assert seen == ["text", "usage"]


@pytest.mark.asyncio
async def test_stream_cut_before_terminal_event_raises(monkeypatch):
    _install_stream(monkeypatch, _HI, terminal=None)
    with pytest.raises(RuntimeError, match="stream ended before the response completed"):
        await _drain(OpenAIProvider(api_key="k", model="m"))


@pytest.mark.asyncio
async def test_stream_without_key_raises():
    with pytest.raises(RuntimeError, match="API key"):
        await _drain(OpenAIProvider(api_key="", model="m"))


# ---------- message translation ---------------------------------------


def test_messages_without_provider_output_translate_block_by_block():
    messages = [
        {"role": "user", "content": "analyze"},
        {"role": "assistant", "content": [
            {"type": "text", "text": "looking"},
            {"type": "tool_use", "id": "c1", "name": "analyze", "input": {"move": "é4"}},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "c1", "content": "+0.3"},
            {"type": "text", "text": "card"},
        ]},
    ]
    assert messages_anthropic_to_responses(messages) == [
        {"role": "user", "content": "analyze"},
        {"role": "assistant", "content": "looking"},
        {"type": "function_call", "call_id": "c1", "name": "analyze",
         "arguments": '{"move": "é4"}'},
        {"type": "function_call_output", "call_id": "c1", "output": "+0.3"},
        {"role": "user", "content": "card"},
    ]


def test_provider_output_replays_round_whole():
    # Every call of the round runs and is answered, so the output
    # goes back as it came, reasoning items in place.
    output = [
        {"type": "reasoning", "id": "rs_1", "encrypted_content": "enc"},
        {"type": "message", "id": "msg_1", "role": "assistant", "phase": "commentary",
         "content": [{"type": "output_text", "text": "**looking**"}]},
        _call("c1"),
        {"type": "reasoning", "id": "rs_2", "encrypted_content": "enc2"},
        _call("c2"),
    ]
    assistant = {
        "role": "assistant",
        "content": [
            {"type": "text", "text": "looking"},
            {"type": "tool_use", "id": "c1", "name": "analyze", "input": {}},
            {"type": "tool_use", "id": "c2", "name": "analyze", "input": {}},
        ],
        PROVIDER_OUTPUT_KEY: json.dumps(output),
    }
    assert messages_anthropic_to_responses([assistant]) == output


@pytest.mark.parametrize("enabled, effort, shown, sent", [
    (True, "high", "high", "high"),
    (False, "high", "", "none"),  # off has to be asked for
    (True, "", "", ""),
])
@pytest.mark.asyncio
async def test_effort_in_force_matches_what_a_round_sends(
    monkeypatch, enabled, effort, shown, sent,
):
    cls = _install_stream(monkeypatch)
    p = OpenAIProvider(
        api_key="k", model="gpt-5.5", thinking_enabled=enabled, thinking_effort=effort,
    )
    assert p.model == "gpt-5.5"
    assert await p.effort_in_force() == shown
    await _drain(p)
    assert (cls.last_body.get("reasoning") or {}).get("effort", "") == sent
