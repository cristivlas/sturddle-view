"""Gemini provider wire-level tests (mocked HTTP).

GeminiProvider reuses openai_compat for translation + the SSE loop, so
those paths are covered by the ollama/openai_compat tests. Here we pin
the Gemini-specific surface: Bearer auth, the Google base URL + endpoint
paths, model-list `models/` prefix stripping, and the reasoning_effort
body field gated on thinking.

httpx is mocked at the module level. The control-plane (/models) call
uses gemini's own httpx; the streaming call uses openai_compat's -- each
is patched where the test exercises it, mirroring the ollama tests.
"""
from __future__ import annotations

from typing import AsyncIterator

import pytest

from sturddle_view.llm import gemini as gemini_mod
from sturddle_view.llm import openai_compat as openai_compat_mod
from sturddle_view.llm.gemini import DEFAULT_BASE_URL, GeminiProvider


# ---------- Fakes ----------------------------------------------------


class _FakeResponse:
    def __init__(self, status_code: int, body: dict | str = "") -> None:
        self.status_code = status_code
        self._body = body

    def json(self) -> dict:
        if isinstance(self._body, dict):
            return self._body
        raise ValueError("non-json body requested as json")

    @property
    def text(self) -> str:
        return str(self._body)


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

    monkeypatch.setattr(gemini_mod, "httpx", _ShimHttpx)
    return client


# ---------- list_models ----------------------------------------------


# Native /v1beta/models URL the provider should hit (DEFAULT_BASE_URL
# minus the /openai compat suffix).
_NATIVE_MODELS_URL = DEFAULT_BASE_URL[: -len("/openai")] + "/models"


def _native_model(name: str, *, chat: bool = True, description: str = "") -> dict:
    methods = ["generateContent", "streamGenerateContent"] if chat else ["predict"]
    return {"name": name, "supportedGenerationMethods": methods, "description": description}


@pytest.mark.asyncio
async def test_list_models_uses_native_endpoint_and_strips_prefix(monkeypatch):
    body = {
        "models": [
            _native_model("models/gemini-2.5-flash"),
            _native_model("models/gemini-2.5-pro"),
            _native_model("models/gemini-2.5-flash"),  # dup, must collapse
        ],
    }
    client = _install_get(monkeypatch, _FakeResponse(200, body))

    p = GeminiProvider(api_key="k-secret", model="m")
    models = await p.list_models()
    assert models == ["gemini-2.5-flash", "gemini-2.5-pro"]
    # Listing hits the NATIVE endpoint (compat /openai/models omits the
    # capability metadata needed to filter).
    assert client.last_url == _NATIVE_MODELS_URL
    # Native endpoint takes x-goog-api-key, not Bearer (Bearer 401s here).
    assert client.last_headers["x-goog-api-key"] == "k-secret"
    assert "Authorization" not in client.last_headers


@pytest.mark.asyncio
async def test_list_models_filters_non_generate_content(monkeypatch):
    # Image/audio/live SKUs don't advertise generateContent and would 400
    # on the chat surface -- they must be dropped from the dropdown.
    body = {
        "models": [
            _native_model("models/gemini-2.5-flash", chat=True),
            _native_model("models/imagen-4.0", chat=False),       # predict-only
            _native_model("models/gemini-live-2.5", chat=False),  # live-only
        ],
    }
    _install_get(monkeypatch, _FakeResponse(200, body))
    p = GeminiProvider(api_key="k", model="m")
    assert await p.list_models() == ["gemini-2.5-flash"]


@pytest.mark.asyncio
async def test_list_models_hides_non_chat_families(monkeypatch):
    # a description word hides the model and its family; whole words and
    # phrases only, and a chat family sharing a prefix word stays
    body = {
        "models": [
            _native_model("models/lyria-4", description="Music Generation model"),
            _native_model("models/lyria-3-pro-preview", description="Lyria 3 Pro Preview"),
            _native_model("models/gemini-3.5-transcribe", description="Gemini 3.5 Transcribe"),
            _native_model("models/gemini-transcribe-1", description="Gemini Transcribe 1"),
            _native_model("models/gemini-2.5-computer-use", description="Computer Use Preview"),
            _native_model("models/gemini-2.5-flash", description="Agentic coding, computer science"),
            _native_model("models/gemini-3-pro", description="Musical-ish multimodal model"),
        ],
    }
    _install_get(monkeypatch, _FakeResponse(200, body))
    p = GeminiProvider(api_key="k", model="m")
    assert await p.list_models() == ["gemini-2.5-flash", "gemini-3-pro"]


class _PagedGetClient(_FakeGetClient):
    def __init__(self, bodies: list[dict]) -> None:
        super().__init__(_FakeResponse(200, {}))
        self._bodies = bodies
        self.urls: list[str] = []

    async def get(self, url: str, *, headers: dict | None = None) -> _FakeResponse:
        self.urls.append(url)
        return _FakeResponse(200, self._bodies[min(len(self.urls), len(self._bodies)) - 1])


@pytest.mark.asyncio
async def test_list_models_reads_every_page_before_filtering(monkeypatch):
    # the flagged model is on page 2, its derivative on page 1; a repeated
    # token ends the loop
    client = _PagedGetClient([
        {"models": [_native_model("models/lyria-3-pro-preview"),
                    _native_model("models/gemini-2.5-flash")], "nextPageToken": "t/1"},
        {"models": [_native_model("models/lyria-4", description="Music Generation model")],
         "nextPageToken": "t/1"},
    ])

    class _ShimHttpx:
        AsyncClient = lambda *a, **kw: client  # noqa: E731

    monkeypatch.setattr(gemini_mod, "httpx", _ShimHttpx)
    p = GeminiProvider(api_key="k", model="m")
    assert await p.list_models() == ["gemini-2.5-flash"]
    assert client.urls == [_NATIVE_MODELS_URL, _NATIVE_MODELS_URL + "?pageToken=t/1"]


@pytest.mark.asyncio
async def test_list_models_without_key_raises(monkeypatch):
    p = GeminiProvider(api_key="", model="m")
    with pytest.raises(RuntimeError, match="API key"):
        await p.list_models()


@pytest.mark.asyncio
async def test_list_models_raises_on_http_error(monkeypatch):
    _install_get(monkeypatch, _FakeResponse(401, "bad key"))
    p = GeminiProvider(api_key="k", model="m")
    with pytest.raises(RuntimeError, match="401"):
        await p.list_models()


@pytest.mark.asyncio
async def test_list_models_handles_missing_models_field(monkeypatch):
    _install_get(monkeypatch, _FakeResponse(200, {}))
    p = GeminiProvider(api_key="k", model="m")
    assert await p.list_models() == []


# ---------- stream: request body shape -------------------------------


class _CapturingStreamClient:
    """Records the request body, then streams a single text chunk and a
    [DONE]. Class attributes capture across the instance the provider
    builds internally."""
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
    # Default script; tests override via _install_stream(lines=...).
    lines: list[str] = [
        'data: {"choices":[{"delta":{"content":"hi"}}]}',
        "data: [DONE]",
    ]

    async def aiter_lines(self) -> AsyncIterator[str]:
        for line in type(self).lines:
            yield line


class _StreamCM:
    async def __aenter__(self) -> _StreamResponse:
        return _StreamResponse()

    async def __aexit__(self, *args) -> None:
        return


def _install_stream(monkeypatch, lines: list[str] | None = None) -> type[_CapturingStreamClient]:
    _CapturingStreamClient.last_body = None
    _CapturingStreamClient.last_url = None
    _CapturingStreamClient.last_headers = None
    _StreamResponse.lines = lines if lines is not None else [
        'data: {"choices":[{"delta":{"content":"hi"}}]}',
        "data: [DONE]",
    ]

    class _ShimHttpx:
        AsyncClient = lambda *a, **kw: _CapturingStreamClient()  # noqa: E731

    monkeypatch.setattr(openai_compat_mod, "httpx", _ShimHttpx)
    return _CapturingStreamClient


async def _drain(provider, **kw) -> list:
    return [c async for c in provider.stream(system="SYS", messages=[], **kw)]


@pytest.mark.asyncio
async def test_stream_posts_to_compat_endpoint_with_bearer(monkeypatch):
    cls = _install_stream(monkeypatch)
    p = GeminiProvider(api_key="k", model="gemini-2.5-flash")
    chunks = await _drain(p)
    assert [c.text for c in chunks if c.kind == "text"] == ["hi"]
    assert cls.last_url == f"{DEFAULT_BASE_URL}/chat/completions"
    assert cls.last_headers["Authorization"] == "Bearer k"
    assert cls.last_body["model"] == "gemini-2.5-flash"
    assert cls.last_body["stream"] is True
    # System prompt is folded into a leading system message.
    assert cls.last_body["messages"][0] == {"role": "system", "content": "SYS"}


@pytest.mark.asyncio
async def test_stream_opts_into_usage_reporting(monkeypatch):
    cls = _install_stream(monkeypatch)
    p = GeminiProvider(api_key="k", model="m")
    await _drain(p)
    assert cls.last_body["stream_options"] == {"include_usage": True}


@pytest.mark.asyncio
async def test_usage_chunk_from_final_chunk_maps_cached_tokens(monkeypatch):
    # The usage-bearing final chunk has an empty choices array; OpenAI's
    # prompt_tokens is the TOTAL prompt, so the cached share is subtracted
    # into ProviderUsage.input_tokens (uncached remainder). Ordered before
    # the held tool_use, same contract as the Anthropic provider.
    _install_stream(monkeypatch, lines=[
        'data: {"choices":[{"delta":{"content":"hi"}}]}',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"tc1",'
        '"function":{"name":"analyze","arguments":"{}"}}]}}]}',
        'data: {"choices":[],"usage":{"prompt_tokens":1200,"completion_tokens":80,'
        '"prompt_tokens_details":{"cached_tokens":900}}}',
        "data: [DONE]",
    ])
    p = GeminiProvider(api_key="k", model="m")
    chunks = await _drain(p)
    kinds = [c.kind for c in chunks]
    assert kinds == ["text", "usage", "tool_use"]
    usage = chunks[1].usage
    assert usage.input_tokens == 300           # 1200 total - 900 cached
    assert usage.cache_read_input_tokens == 900
    assert usage.cache_creation_input_tokens == 0
    assert usage.output_tokens == 80


def _call_delta(fields: str) -> str:
    return 'data: {"choices":[{"delta":{"tool_calls":[{' + fields + '}]}}]}'


@pytest.mark.asyncio
async def test_parallel_calls_without_index_stay_apart(monkeypatch):
    # Gemini sends each call whole, with an id and no index: a new id is a
    # new call, not more arguments for the last one.
    _install_stream(monkeypatch, lines=[
        _call_delta('"id":"a","function":{"name":"piece_at","arguments":"{\\"square\\":\\"e2\\"}"}'),
        _call_delta('"id":"b","function":{"name":"piece_at","arguments":"{\\"square\\":\\"d2\\"}"}'),
        "data: [DONE]",
    ])
    chunks = await _drain(GeminiProvider(api_key="k", model="m"))
    calls = [c for c in chunks if c.kind == "tool_use"]
    assert [(c.tool_use_id, c.tool_input) for c in calls] == [
        ("a", {"square": "e2"}), ("b", {"square": "d2"}),
    ]


@pytest.mark.asyncio
async def test_index_less_delta_without_id_continues_the_last_call(monkeypatch):
    _install_stream(monkeypatch, lines=[
        _call_delta('"id":"a","function":{"name":"piece_at","arguments":"{\\"square\\":"}'),
        _call_delta('"function":{"arguments":"\\"e2\\"}"}'),
        "data: [DONE]",
    ])
    chunks = await _drain(GeminiProvider(api_key="k", model="m"))
    [call] = [c for c in chunks if c.kind == "tool_use"]
    assert (call.tool_use_id, call.tool_input) == ("a", {"square": "e2"})


@pytest.mark.asyncio
async def test_indexed_deltas_merge_by_index(monkeypatch):
    # OpenAI protocol: the id comes once, later deltas carry only the index.
    _install_stream(monkeypatch, lines=[
        _call_delta('"index":0,"id":"a","function":{"name":"piece_at","arguments":""}'),
        _call_delta('"index":1,"id":"b","function":{"name":"material","arguments":"{}"}'),
        _call_delta('"index":0,"function":{"arguments":"{\\"square\\":\\"e2\\"}"}'),
        "data: [DONE]",
    ])
    chunks = await _drain(GeminiProvider(api_key="k", model="m"))
    calls = [c for c in chunks if c.kind == "tool_use"]
    assert [(c.tool_use_id, c.tool_input) for c in calls] == [
        ("a", {"square": "e2"}), ("b", {}),
    ]


@pytest.mark.asyncio
async def test_no_usage_in_stream_emits_no_usage_chunk(monkeypatch):
    _install_stream(monkeypatch)
    p = GeminiProvider(api_key="k", model="m")
    chunks = await _drain(p)
    assert [c.kind for c in chunks] == ["text"]


@pytest.mark.asyncio
async def test_force_tool_call_sets_tool_choice_required(monkeypatch):
    cls = _install_stream(monkeypatch)
    p = GeminiProvider(api_key="k", model="m")
    tools = [{"name": "t", "description": "d", "input_schema": {"type": "object"}}]
    await _drain(p, tools=tools, force_tool_call=True)
    assert cls.last_body["tool_choice"] == "required"
    # And absent when not forcing (default remains the provider's auto).
    await _drain(p, tools=tools)
    assert "tool_choice" not in cls.last_body


@pytest.mark.asyncio
async def test_stream_without_key_raises(monkeypatch):
    p = GeminiProvider(api_key="", model="m")
    with pytest.raises(RuntimeError, match="API key"):
        await _drain(p)


def _thinking_config(body):
    return body.get("extra_body", {}).get("google", {}).get("thinking_config")


@pytest.mark.parametrize("model, sent", [
    ("gemini-2.5-flash", "none"),  # thinks by default: off is asked for
    ("m", None),
])
@pytest.mark.asyncio
async def test_thinking_off(monkeypatch, model, sent):
    cls = _install_stream(monkeypatch)
    await _drain(GeminiProvider(api_key="k", model=model, thinking_enabled=False))
    assert cls.last_body.get("reasoning_effort") == sent
    assert _thinking_config(cls.last_body) is None


@pytest.mark.parametrize("model, effort, config", [
    ("gemini-2.5-flash", "", {"thinking_budget": 1024}),  # may default to off: on needs a level
    ("gemini-2.5-pro", "", {}),  # nothing saved: the model's default
    ("gemini-2.5-flash", "medium", {"thinking_budget": 8192}),
    ("gemini-2.5-flash", "minimal", {"thinking_budget": 1024}),  # a level it doesn't take: still on
    ("gemini-3-flash-preview", "high", {"thinking_level": "high"}),
    ("gemini-3-flash-preview", "xhigh", {}),  # not offered: the model's default
    ("gemini-flash-lite-latest", "high", {"thinking_level": "high"}),  # alias: levels its kind shares
    ("gemma-3", "high", {}),  # unknown family: the model's default
])
@pytest.mark.asyncio
async def test_thinking_on_asks_for_thoughts(monkeypatch, model, effort, config):
    cls = _install_stream(monkeypatch)
    p = GeminiProvider(api_key="k", model=model, thinking_enabled=True, thinking_effort=effort)
    await _drain(p)
    assert _thinking_config(cls.last_body) == {**config, "include_thoughts": True}
    assert "reasoning_effort" not in cls.last_body


@pytest.mark.parametrize("kwargs", [{"thinking": False}, {"force_tool_call": True}])
@pytest.mark.asyncio
async def test_thinking_suppressed(monkeypatch, kwargs):
    # verifier sub-runs / forced tool calls: off where the model allows,
    # else just the effort, without the thoughts
    cls = _install_stream(monkeypatch)
    tools = [{"name": "t", "description": "d", "input_schema": {"type": "object"}}]
    p = GeminiProvider(api_key="k", model="gemini-2.5-flash", thinking_enabled=True)
    await _drain(p, tools=tools, **kwargs)
    assert cls.last_body["reasoning_effort"] == "none"
    p = GeminiProvider(api_key="k", model="gemini-3-pro-preview", thinking_enabled=True,
                       thinking_effort="low")
    await _drain(p, tools=tools, **kwargs)
    assert _thinking_config(cls.last_body) == {"thinking_level": "low"}


@pytest.mark.asyncio
async def test_custom_base_url_trailing_slash_trimmed(monkeypatch):
    cls = _install_stream(monkeypatch)
    p = GeminiProvider(api_key="k", model="m", base_url="http://proxy/v1beta/openai/")
    await _drain(p)
    assert cls.last_url == "http://proxy/v1beta/openai/chat/completions"


@pytest.mark.parametrize("model, enabled, effort, shown", [
    ("gemini-3-flash-preview", True, "high", "high"),
    ("gemini-3-flash-preview", False, "medium", "medium"),  # always thinks
    ("gemini-2.5-flash", False, "high", ""),                 # off
    ("gemini-2.5-flash", True, "", "low"),                   # on needs a level
    ("gemini-2.5-pro", True, "", ""),                        # the model's default
    ("gemma-3", True, "high", ""),                           # unknown family
])
@pytest.mark.asyncio
async def test_effort_in_force_matches_what_a_round_sends(monkeypatch, model, enabled, effort, shown):
    cls = _install_stream(monkeypatch)
    p = GeminiProvider(api_key="k", model=model, thinking_enabled=enabled, thinking_effort=effort)
    assert await p.effort_in_force() == shown
    await _drain(p)
    config = _thinking_config(cls.last_body) or {}
    sent = config.get("thinking_level") or {1024: "low", 8192: "medium", 24576: "high"}.get(
        config.get("thinking_budget"), "")
    assert sent == shown
