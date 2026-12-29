"""Code mode: the tools that give a result shape
are callable only from a script, and a script's calls run through the
loop's per-call path like the model's own."""
from __future__ import annotations

import json

import chess
import pytest

from sturddle_view.events import EventBus
from sturddle_view.llm import ProviderChunk, ScriptedProvider, ToolRegistry, ToolSpec
from sturddle_view.llm.prompts import CODE_MODE_PROMPT_SWAPS, assemble_system_prompt
from sturddle_view.play.ai_analysis import DELEGATE_TOOL_SPEC, AIAnalysisCoordinator
from sturddle_view.play.tools_engine import (
    PLAY_OUT_TOOL_SPEC,
    REPORT_LINE_TOOL_SPEC,
    TOP_MOVES_TOOL_SPEC,
)
from sturddle_view.play.tools_script import script_api

_TURN_CONTEXT = f"Current position (FEN): {chess.STARTING_FEN}\nSide to move: white\n"
_DONE = [ProviderChunk(kind="text", text="1.e4 holds.")]


def _call(tool_use_id: str, name: str, **tool_input) -> ProviderChunk:
    return ProviderChunk(
        kind="tool_use", tool_use_id=tool_use_id, tool_name=name, tool_input=tool_input,
    )


async def _run(rounds) -> tuple[ScriptedProvider, list[str], list]:
    dispatched: list[str] = []

    def tool(name: str):
        async def fn(input_, *, cancel_token):
            dispatched.append(f"{name}:{input_.get('move')}")
            return {"move": input_.get("move")}
        return fn

    reg = ToolRegistry()
    for name in ("play_out", "top_moves"):
        spec = ToolSpec(name=name, description=name, input_schema={"type": "object"}, returns="{move}")
        reg.register(spec, tool(name))
    reg.register(
        ToolSpec(name="recommend_move", description="pick", input_schema={"type": "object"}),
        tool("recommend_move"),
    )
    provider = ScriptedProvider(rounds=rounds)
    bus = EventBus()
    queue = await bus.subscribe()
    coord = AIAnalysisCoordinator(
        bus, provider, registry=reg, board_provider=lambda: chess.Board(), code_mode=True,
    )
    await coord.run(
        game_id="g", mode="coach", position_data=_TURN_CONTEXT, max_tool_rounds=len(rounds),
    )
    events = []
    while True:
        evt = await queue.get()
        events.append(evt)
        if evt.payload.get("done"):
            return provider, dispatched, events


def _results(provider: ScriptedProvider) -> dict[str, dict]:
    return {
        b["tool_use_id"]: json.loads(b["content"])
        for b in provider.last_call["messages"][2]["content"] if b["type"] == "tool_result"
    }


async def test_script_chains_one_idea_and_nests_its_calls():
    code = (
        "r = play_out(idea='e4 idea', move='e4')\n"
        "r2 = play_out(idea='e4 idea', move='Nf3')\n"
        "result = [r['move'], r2['move']]"
    )
    provider, dispatched, events = await _run([
        # play_out is not called directly in code mode
        [_call("s", "run_script", code=code), _call("d", "play_out", idea="e4 idea", move="d4")],
        _DONE,
    ])
    # two steps of one idea in a round: a script reads each reply
    assert dispatched == ["play_out:e4", "play_out:Nf3"]
    assert [t["name"] for t in provider.last_call["tools"]] == ["recommend_move", "run_script"]
    assert "run_script functions:" in provider.last_call["system"]
    results = _results(provider)
    assert results["s"] == {"calls": 2, "result": ["e4", "Nf3"]}
    assert results["d"]["error"] == "unknown_tool"
    assert "call it from a script" in results["d"]["detail"]
    nested = {
        e.payload["tool_use_id"]: e.payload.get("parent_tool_use_id")
        for e in events if e.kind == "ai_tool_call"
    }
    assert nested == {"s": None, "s.1": "s", "s.2": "s", "d": None}


@pytest.mark.parametrize("mode", ["coach", "commentator", "verifier"])
def test_code_mode_swaps_hit_the_prompt(mode):
    # a swap whose text drifted from the prompt would silently do nothing
    prompt = assemble_system_prompt(mode)
    swaps = CODE_MODE_PROMPT_SWAPS[mode]
    for old, new in swaps:
        assert old in prompt
    swapped = assemble_system_prompt(mode, tools_api="run_script functions:")
    assert all(old not in swapped and new in swapped for old, new in swaps)


@pytest.mark.parametrize(("spec", "repeat"), [
    (TOP_MOVES_TOOL_SPEC, "Fields per entry"),
    (PLAY_OUT_TOOL_SPEC, "Returns the reply"),
    (REPORT_LINE_TOOL_SPEC, "confirmed legal in sequence"),
    (DELEGATE_TOOL_SPEC, "echoes the canonical"),
])
def test_script_guide_states_a_result_once(spec, repeat):
    # code mode states it once in the guide; direct mode keeps its text
    assert repeat not in script_api([spec], "")
    assert repeat in spec.description + (spec.card or "")


class _NoCodeProvider(ScriptedProvider):
    code_mode = False


@pytest.mark.asyncio
async def test_provider_without_code_mode_gets_direct_tools():
    # a provider that turns code mode off (local models) calls every tool
    # directly, though the coordinator runs in code mode
    reg = ToolRegistry()
    spec = ToolSpec(name="play_out", description="p", input_schema={"type": "object"}, returns="{move}")
    reg.register(spec, lambda input_, *, cancel_token: None)
    provider = _NoCodeProvider(rounds=[_DONE])
    coord = AIAnalysisCoordinator(
        EventBus(), provider, registry=reg, board_provider=lambda: chess.Board(), code_mode=True,
    )
    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT, max_tool_rounds=1)
    names = [t["name"] for t in provider.last_call["tools"]]
    assert names == ["play_out"]
    assert not coord.turn_code_mode()
