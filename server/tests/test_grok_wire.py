"""Grok (xAI) provider wire-level tests (mocked HTTP, Responses API).

Fake HTTP lives in responses_wire_helpers.
"""
from __future__ import annotations

import json

import pytest

from sturddle_view.llm import grok as grok_mod
from sturddle_view.llm.grok import GrokProvider

from .responses_wire_helpers import (
    TOOLS,
    _HI,
    _FakeResponse,
    _call,
    _drain,
    _install_get,
    _install_stream,
    _item_done,
)


# ---------- list_models ----------------------------------------------


@pytest.mark.asyncio
async def test_list_models_hits_language_models_and_drops_multi_agent(monkeypatch):
    body = {
        "models": [
            {"id": "grok-4.7", "output_modalities": ["text"]},
            {"id": "grok-4.3", "output_modalities": ["text"]},
            {"id": "grok-4.3", "output_modalities": ["text"]},  # dup collapses
            {"id": "grok-4.5"},
            {"id": "grok-4.20-multi-agent-0309", "output_modalities": ["text"]},  # no function tools
            {"id": ""},
            "not-a-dict",
        ],
    }
    client = _install_get(monkeypatch, grok_mod, _FakeResponse(200, body))
    p = GrokProvider(api_key="xai-secret", model="m")
    assert await p.list_models() == ["grok-4.3", "grok-4.5", "grok-4.7"]
    assert client.last_url == "https://api.grok.com/v1/language-models"
    assert client.last_headers["Authorization"] == "Bearer xai-secret"


@pytest.mark.asyncio
async def test_list_models_raises_on_http_error(monkeypatch):
    _install_get(monkeypatch, grok_mod, _FakeResponse(401, {"error": {"message": "bad key"}}))
    with pytest.raises(RuntimeError, match="grok /language-models returned 401: bad key"):
        await GrokProvider(api_key="k", model="m").list_models()


@pytest.mark.asyncio
async def test_list_models_without_key_raises():
    with pytest.raises(RuntimeError, match="API key"):
        await GrokProvider(api_key="", model="m").list_models()


# ---------- stream ---------------------------------------------------


@pytest.mark.asyncio
async def test_stream_posts_stateless_request_with_stable_cache_key(monkeypatch):
    cls = _install_stream(monkeypatch)
    p1 = GrokProvider(api_key="k", model="grok-4.7")
    chunks = await _drain(p1)
    assert [c.text for c in chunks if c.kind == "text"] == ["hi"]
    assert cls.last_url == "https://api.grok.com/v1/responses"
    assert cls.last_headers["Authorization"] == "Bearer k"
    body1 = cls.last_body
    assert body1["model"] == "grok-4.7"
    assert body1["instructions"] == "SYS"
    assert body1["stream"] is True
    assert body1["store"] is False
    key1 = body1["prompt_cache_key"]
    assert isinstance(key1, str) and key1

    await _drain(p1)
    assert cls.last_body["prompt_cache_key"] == key1

    p2 = GrokProvider(api_key="k", model="grok-4.7")
    await _drain(p2)
    assert cls.last_body["prompt_cache_key"] != key1


@pytest.mark.asyncio
async def test_tools_sent_non_strict_and_forcing_requires_a_call(monkeypatch):
    cls = _install_stream(monkeypatch)
    p = GrokProvider(api_key="k", model="grok-4.7")
    await _drain(p, tools=TOOLS, force_tool_call=True)
    assert cls.last_body["tools"] == [{
        "type": "function", "name": "analyze", "description": "d",
        "parameters": {"type": "object"}, "strict": False,
    }]
    assert cls.last_body["tool_choice"] == "required"
    await _drain(p, tools=TOOLS)
    assert "tool_choice" not in cls.last_body


@pytest.mark.asyncio
async def test_grok_4_3_toggle_and_verifier_off(monkeypatch):
    cls = _install_stream(monkeypatch)

    p_off = GrokProvider(api_key="k", model="grok-4.3", thinking_enabled=False)
    await _drain(p_off)
    assert cls.last_body["reasoning"] == {"effort": "none"}
    assert "include" not in cls.last_body

    p_on = GrokProvider(
        api_key="k", model="grok-4.3", thinking_enabled=True, thinking_effort="medium",
    )
    await _drain(p_on)
    assert cls.last_body["include"] == ["reasoning.encrypted_content"]
    assert cls.last_body["reasoning"] == {"effort": "medium"}

    p_default = GrokProvider(api_key="k", model="grok-4.3", thinking_enabled=True)
    await _drain(p_default)
    assert cls.last_body["include"] == ["reasoning.encrypted_content"]
    assert "reasoning" not in cls.last_body

    await _drain(p_on, thinking=False)
    assert cls.last_body["reasoning"] == {"effort": "none"}
    assert "include" not in cls.last_body


@pytest.mark.asyncio
async def test_grok_4_7_always_on_and_verifier_suppresses_thinking_only(monkeypatch):
    reasoning = {"type": "reasoning", "id": "rs_1", "encrypted_content": "enc"}
    cls = _install_stream(
        monkeypatch,
        {"type": "response.reasoning_summary_text.delta", "delta": "secret"},
        _item_done(reasoning),
        _HI,
    )
    p = GrokProvider(
        api_key="k", model="grok-4.7", thinking_enabled=False, thinking_effort="xhigh",
    )
    chunks_on = await _drain(p)
    assert cls.last_body["include"] == ["reasoning.encrypted_content"]
    assert cls.last_body["reasoning"] == {"effort": "xhigh"}
    assert [c.kind for c in chunks_on] == ["thinking", "text", "provider_output"]

    chunks_ver = await _drain(p, thinking=False)
    assert cls.last_body["include"] == ["reasoning.encrypted_content"]
    assert cls.last_body["reasoning"] == {"effort": "xhigh"}
    assert [c.kind for c in chunks_ver] == ["text", "provider_output"]
    assert json.loads(chunks_ver[1].provider_output) == [reasoning]


@pytest.mark.parametrize("effort, expected", [
    ("max", {"effort": "max"}),
    ("xhigh", None),  # unsupported on grok-5
])
@pytest.mark.asyncio
async def test_grok_5_beta_effort_filtering(monkeypatch, effort, expected):
    cls = _install_stream(monkeypatch)
    p = GrokProvider(
        api_key="k", model="grok-5-beta", thinking_enabled=True, thinking_effort=effort,
    )
    await _drain(p)
    assert cls.last_body["include"] == ["reasoning.encrypted_content"]
    assert cls.last_body.get("reasoning") == expected


@pytest.mark.parametrize("model", ["grok-4.20-0309-non-reasoning", "grok-3"])
@pytest.mark.asyncio
async def test_non_reasoning_models_omit_reasoning_and_include(monkeypatch, model):
    cls = _install_stream(monkeypatch)
    p = GrokProvider(api_key="k", model=model, thinking_enabled=True, thinking_effort="high")
    await _drain(p)
    assert "reasoning" not in cls.last_body
    assert "include" not in cls.last_body


@pytest.mark.parametrize("model", ["grok-4.20-0309-reasoning", "grok-4-0709"])
@pytest.mark.asyncio
async def test_always_on_without_effort_sends_include_only(monkeypatch, model):
    cls = _install_stream(monkeypatch)
    p = GrokProvider(api_key="k", model=model, thinking_enabled=False, thinking_effort="high")
    await _drain(p)
    assert cls.last_body["include"] == ["reasoning.encrypted_content"]
    assert "reasoning" not in cls.last_body


@pytest.mark.asyncio
async def test_calls_recovered_from_final_response_without_item_events(monkeypatch):
    call = _call("c1", '{"depth": 18}')
    _install_stream(
        monkeypatch, terminal={"type": "response.completed", "response": {"output": [call]}},
    )
    chunks = await _drain(GrokProvider(api_key="k", model="grok-4.7"))
    assert [c.kind for c in chunks] == ["text", "provider_output", "tool_use"]
    assert json.loads(chunks[1].provider_output) == [call]


@pytest.mark.asyncio
async def test_streams_both_reasoning_delta_events_usage_output_and_calls(monkeypatch):
    reasoning = {"type": "reasoning", "id": "rs_1", "encrypted_content": "enc"}
    call = _call("c1", '{"depth": 18}')
    _install_stream(
        monkeypatch,
        {"type": "response.reasoning_summary_text.delta", "delta": "sum "},
        {"type": "response.reasoning_text.delta", "delta": "raw"},
        _item_done(reasoning),
        _HI,
        _item_done(call),
        terminal={"type": "response.completed", "response": {"usage": {
            "input_tokens": 1000, "output_tokens": 50,
            "input_tokens_details": {"cached_tokens": 750},
            # xAI: reasoning is in the total only
            "output_tokens_details": {"reasoning_tokens": 200}, "total_tokens": 1250,
        }}},
    )
    chunks = await _drain(GrokProvider(api_key="k", model="grok-4.7", thinking_enabled=True))
    assert [c.kind for c in chunks] == [
        "thinking", "thinking", "text", "usage", "provider_output", "tool_use",
    ]
    assert [c.text for c in chunks[:2]] == ["sum ", "raw"]
    usage = chunks[3].usage
    assert (
        usage.input_tokens, usage.cache_read_input_tokens,
        usage.cache_creation_input_tokens, usage.output_tokens,
    ) == (250, 750, 0, 250)
    assert json.loads(chunks[4].provider_output) == [reasoning, call]
    assert (chunks[5].tool_use_id, chunks[5].tool_input) == ("c1", {"depth": 18})


@pytest.mark.parametrize("total", [
    1050,  # OpenAI: reasoning already in output
    0,     # bogus total, below the input
    None,
])
@pytest.mark.asyncio
async def test_total_never_lowers_reported_output(monkeypatch, total):
    _install_stream(monkeypatch, terminal={"type": "response.completed", "response": {
        "usage": {"input_tokens": 1000, "output_tokens": 50, "total_tokens": total},
    }})
    chunks = await _drain(GrokProvider(api_key="k", model="grok-4.7"))
    assert [c.usage.output_tokens for c in chunks if c.kind == "usage"] == [50]


def test_thinking_caps_by_family():
    caps = GrokProvider(api_key="k", model="m").thinking_caps([
        "grok-5-beta",
        "grok-4.7",
        "grok-4.5",
        "grok-4.3",
        "grok-4.20-0309-reasoning",
        "grok-4.20-0309-non-reasoning",
        "grok-3-mini",
        "grok-3",
        "grok-unlisted",
    ])
    assert caps["grok-5-beta"] == {
        "mode": "toggle", "always_on": True, "efforts": ["", "low", "medium", "high", "max"],
    }
    assert caps["grok-4.7"] == {
        "mode": "toggle", "always_on": True, "efforts": ["", "low", "medium", "high", "xhigh"],
    }
    assert caps["grok-4.5"] == {
        "mode": "toggle", "always_on": True, "efforts": ["", "low", "medium", "high"],
    }
    assert caps["grok-4.3"] == {
        "mode": "toggle", "always_on": False, "efforts": ["", "low", "medium"],
    }
    assert caps["grok-4.20-0309-reasoning"] == {
        "mode": "toggle", "always_on": True, "efforts": [],
    }
    assert caps["grok-4.20-0309-non-reasoning"] == {
        "mode": "none", "always_on": False, "efforts": [],
    }
    assert caps["grok-3-mini"] == {
        "mode": "toggle", "always_on": True, "efforts": ["", "low", "high"],
    }
    assert caps["grok-3"] == {
        "mode": "none", "always_on": False, "efforts": [],
    }
    assert caps["grok-unlisted"] == {
        "mode": "toggle", "always_on": False, "efforts": [],
    }


@pytest.mark.parametrize("model, enabled, effort, shown, sent", [
    ("grok-4.3", True, "medium", "medium", "medium"),
    ("grok-4.3", True, "high", "", ""),
    ("grok-4.3", False, "medium", "", "none"),
    ("grok-4.3", True, "", "", ""),
    ("grok-4.7", False, "xhigh", "xhigh", "xhigh"),
    ("grok-4.7", True, "", "", ""),
    ("grok-5-beta", True, "max", "max", "max"),
    ("grok-5-beta", True, "xhigh", "", ""),
    ("grok-4.20-0309-non-reasoning", True, "high", "", ""),
    ("grok-unlisted", True, "high", "", ""),
])
@pytest.mark.asyncio
async def test_effort_in_force_matches_what_a_round_sends(
    monkeypatch, model, enabled, effort, shown, sent,
):
    cls = _install_stream(monkeypatch)
    p = GrokProvider(
        api_key="k", model=model, thinking_enabled=enabled, thinking_effort=effort,
    )
    assert await p.effort_in_force() == shown
    await _drain(p)
    assert (cls.last_body.get("reasoning") or {}).get("effort", "") == sent
