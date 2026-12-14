"""Thinking blocks go back verbatim, each before the call that followed it."""
from __future__ import annotations

import json

from sturddle_view.llm import anthropic as anthropic_mod
from sturddle_view.llm.base import PROVIDER_OUTPUT_KEY

_T1 = {"type": "thinking", "thinking": "plan", "signature": "s1"}
_T2 = {"type": "thinking", "thinking": "", "signature": "s2"}
_CALL = {"type": "tool_use", "id": "t1", "name": "play_out", "input": {}}
_TEXT = {"type": "text", "text": "Rxh7 first."}


def _message(layout: list[dict]) -> dict:
    return {
        "role": "assistant", "content": [_TEXT, _CALL],
        PROVIDER_OUTPUT_KEY: json.dumps({anthropic_mod._LAYOUT_KEY: layout}),
    }


def test_thinking_goes_back_in_place():
    raw = {"type": "text", "text": "**Rxh7** first."}
    layout = [
        {"type": "thinking", "block": _T1}, raw,
        {"type": "thinking", "block": _T2}, {"type": "tool_use", "id": "t1"},
    ]
    [sent] = anthropic_mod._wire_messages([_message(layout)], passback=True)
    # the raw text goes back: the thinking after it binds it
    assert sent["content"] == [_T1, raw, _T2, _CALL]
    assert PROVIDER_OUTPUT_KEY not in sent


def test_no_thinking_after_the_last_kept_call():
    layout = [
        {"type": "thinking", "block": _T1}, {"type": "tool_use", "id": "t1"},
        {"type": "thinking", "block": _T2}, {"type": "tool_use", "id": "dropped"},
    ]
    [sent] = anthropic_mod._wire_messages([_message(layout)], passback=True)
    assert sent["content"] == [_T1, _CALL]


def test_no_passback_strips_the_layout_only():
    [sent] = anthropic_mod._wire_messages(
        [_message([{"type": "thinking", "block": _T1}])], passback=False,
    )
    assert sent == {"role": "assistant", "content": [_TEXT, _CALL]}


def test_another_providers_output_is_ignored():
    msg = {"role": "assistant", "content": [_TEXT], PROVIDER_OUTPUT_KEY: json.dumps([{"x": 1}])}
    assert anthropic_mod._wire_messages([msg], passback=True) == [
        {"role": "assistant", "content": [_TEXT]},
    ]


def test_unsigned_thinking_is_not_kept():
    cut = {"type": "thinking", "thinking": "half", "signature": ""}
    chunks = anthropic_mod._held_chunks({}, [], True, [
        {"type": "thinking", "block": _T1}, {"type": "thinking", "block": cut},
    ])
    [truncated, output] = chunks
    assert truncated.kind == "truncated"
    layout = json.loads(output.provider_output)[anthropic_mod._LAYOUT_KEY]
    assert [b["block"] for b in layout] == [_T1]


def test_a_call_cut_by_the_cap_is_not_dispatched():
    call = anthropic_mod.ProviderChunk(kind="tool_use", tool_use_id="cut", tool_name="play_out")
    layout = [{"type": "thinking", "block": _T1}, {"type": "tool_use", "id": "cut"}]
    chunks = anthropic_mod._held_chunks(
        {}, [call], True, layout, anthropic_mod._cut_id(True, layout),
    )
    assert [c.kind for c in chunks] == ["truncated", "provider_output"]
