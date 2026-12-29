"""A round's tool calls all run, in order.

A second step of one idea in the same round was chosen before its reply,
so it is refused undispatched. All of a round's results go back in one
message, tool_results first.
"""
from __future__ import annotations

import json

import chess
import pytest

from sturddle_view.events import EventBus
from sturddle_view.llm import ProviderChunk, ScriptedProvider, ToolRegistry, ToolSpec
from sturddle_view.play.ai_analysis import (
    AIAnalysisCoordinator,
    _MOVE_FINAL_ERROR,
    _ONE_PICK_PER_ROUND_ERROR,
    _ONE_STEP_PER_IDEA_ERROR,
    _harness_text,
    _tool_results_message,
)
from sturddle_view.play.tools_engine import FINAL_KEY


_TURN_CONTEXT = f"Current position (FEN): {chess.STARTING_FEN}\nSide to move: white\n"
_DONE = [ProviderChunk(kind="text", text="1.e4 e5 and 1.d4 d5 both hold.")]


def _call(tool_use_id: str, name: str, **tool_input) -> ProviderChunk:
    return ProviderChunk(
        kind="tool_use", tool_use_id=tool_use_id, tool_name=name, tool_input=tool_input,
    )


def _step(tool_use_id: str, idea: str, move: str) -> ProviderChunk:
    return _call(tool_use_id, "play_out", idea=idea, move=move)


async def _run(rounds, outputs=None) -> tuple[ScriptedProvider, list[str], list]:
    """Run a turn over `rounds`; returns the provider, the tool names
    dispatched in order, and the emitted events. `outputs`: a tool's result
    by name, else {"move": ...}."""
    dispatched: list[str] = []

    def tool(name: str):
        async def fn(input_, *, cancel_token):
            dispatched.append(f"{name}:{input_.get('move')}")
            return (outputs or {}).get(name) or {"move": input_.get("move")}
        return fn

    reg = ToolRegistry()
    for name in ("play_out", "piece_at", "top_moves", "recommend_move"):
        spec = ToolSpec(name=name, description=name, input_schema={"type": "object"})
        reg.register(spec, tool(name))
    provider = ScriptedProvider(rounds=rounds)
    bus = EventBus()
    queue = await bus.subscribe()
    coord = AIAnalysisCoordinator(bus, provider, registry=reg, board_provider=lambda: chess.Board())
    await coord.run(
        game_id="g", mode="coach", position_data=_TURN_CONTEXT, max_tool_rounds=len(rounds),
    )
    events = []
    while True:
        evt = await queue.get()
        events.append(evt)
        if evt.payload.get("done"):
            return provider, dispatched, events


def _results_message(provider: ScriptedProvider) -> dict:
    return provider.last_call["messages"][2]


def _results(provider: ScriptedProvider) -> dict[str, dict]:
    return {
        b["tool_use_id"]: json.loads(b["content"])
        for b in _results_message(provider)["content"] if b["type"] == "tool_result"
    }


def _sent_ids(provider: ScriptedProvider) -> list[str]:
    assistant = provider.last_call["messages"][1]
    return [b["id"] for b in assistant["content"] if b["type"] == "tool_use"]


@pytest.mark.asyncio
async def test_steps_of_different_ideas_share_a_round():
    provider, dispatched, events = await _run([
        [_step("a", "e4 idea", "e4"), _step("b", "d4 idea", "d4")],
        _DONE,
    ])
    assert dispatched == ["play_out:e4", "play_out:d4"]
    assert provider.stream_calls == 2
    assistant = provider.last_call["messages"][1]
    assert [b["id"] for b in assistant["content"] if b["type"] == "tool_use"] == ["a", "b"]
    results = _results_message(provider)["content"]
    assert [b["tool_use_id"] for b in results if b["type"] == "tool_result"] == ["a", "b"]
    # Both rows reach the panel, each with its own complete event.
    completes = [e.payload["tool_use_id"] for e in events if e.kind == "ai_tool_call_complete"]
    assert completes == ["a", "b"]


@pytest.mark.asyncio
async def test_second_step_of_one_idea_in_a_round_is_refused():
    provider, dispatched, events = await _run([
        [_step("a", "e4 idea", "e4"), _step("b", "E4  idea", "Nf3")],
        _DONE,
    ])
    assert dispatched == ["play_out:e4"]
    results = {
        b["tool_use_id"]: json.loads(b["content"])
        for b in _results_message(provider)["content"] if b["type"] == "tool_result"
    }
    assert results["b"]["error"] == _ONE_STEP_PER_IDEA_ERROR
    failed = [e.payload["tool_use_id"] for e in events if e.kind == "ai_tool_call_failed"]
    assert failed == ["b"]


@pytest.mark.asyncio
async def test_every_call_of_a_round_runs_in_order():
    provider, dispatched, _events = await _run([
        [
            _call("t", "top_moves"), _step("a", "e4 idea", "e4"),
            _call("p", "piece_at", square="e2"), _call("r", "recommend_move", move="e4"),
        ],
        _DONE,
    ])
    assert dispatched == ["top_moves:None", "play_out:e4", "piece_at:None", "recommend_move:e4"]
    assert _sent_ids(provider) == ["t", "a", "p", "r"]
    assert list(_results(provider)) == ["t", "a", "p", "r"]


@pytest.mark.asyncio
async def test_prose_after_a_call_is_skipped_thinking_kept():
    # an inline call's made-up continuation: dropped; the calls around it run
    provider, dispatched, _events = await _run([
        [
            _call("t", "top_moves"),
            ProviderChunk(kind="thinking", text="weighing d4"),
            ProviderChunk(kind="text", text="After 1.e4 e5 White is better."),
            _step("b", "d4 idea", "d4"),
        ],
        _DONE,
    ])
    assert dispatched == ["top_moves:None", "play_out:d4"]
    assistant = provider.last_call["messages"][1]
    assert "text" not in [b["type"] for b in assistant["content"]]
    assert [b["id"] for b in assistant["content"] if b["type"] == "tool_use"] == ["t", "b"]


@pytest.mark.asyncio
async def test_second_recommend_in_a_round_is_refused_and_not_cached():
    provider, dispatched, _events = await _run([
        [_call("r", "recommend_move", move="e4"), _call("s", "recommend_move", move="e4")],
        [_call("u", "recommend_move", move="e4")],
        _DONE,
    ])
    assert dispatched == ["recommend_move:e4"]
    assert _results(provider)["s"]["error"] == _ONE_PICK_PER_ROUND_ERROR
    # next round the same call is the first's dedup hit, never the refusal
    later = json.loads(provider.last_call["messages"][4]["content"][0]["content"])
    assert later == {"move": "e4"}


@pytest.mark.asyncio
async def test_recommend_after_a_play_out_runs_again():
    # the model looped on a stale "not played out" rejection
    rejected = {"error": "not_played_out"}
    _provider, dispatched, _events = await _run([
        [_call("r", "recommend_move", move="e4")],
        [_step("a", "e4 idea", "e4")],
        [_call("s", "recommend_move", move="e4")],
        _DONE,
    ], outputs={"recommend_move": rejected})
    assert dispatched == ["recommend_move:e4", "play_out:e4", "recommend_move:e4"]


@pytest.mark.asyncio
async def test_call_after_a_final_pick_in_its_round_is_refused():
    final = {"ok": True, "uci": "e2e4", "san": "e4", FINAL_KEY: True}
    provider, dispatched, events = await _run([
        [_call("r", "recommend_move", move="e4"), _call("p", "piece_at", square="e2")],
        _DONE,
        _DONE,
    ], outputs={"recommend_move": final})
    assert dispatched == ["recommend_move:e4"]
    outputs = {
        e.payload["tool_use_id"]: e.payload["output"]
        for e in events if e.kind == "ai_tool_call_complete"
    }
    assert outputs["p"]["error"] == _MOVE_FINAL_ERROR
    # chosen before the pick turned final: no refusal round, the turn goes on
    assert provider.stream_calls == 2


def test_results_message_puts_every_tool_result_before_cards():
    msg = _tool_results_message([
        ("a", {"x": 1}, "card A"), ("b", "raw", None), ("c", {}, "card C"),
    ])
    assert msg["role"] == "user"
    assert [b["type"] for b in msg["content"]] == [
        "tool_result", "tool_result", "tool_result", "text", "text",
    ]
    assert msg["content"][1]["content"] == "raw"
    assert [b["text"] for b in msg["content"][3:]] == [
        _harness_text("card A"), _harness_text("card C"),
    ]


def test_narrator_prose_check_exempts_moves_of_played_out_lines():
    # Bc4 is illegal on the live board, but the prose narrates a line the
    # server replayed: its moves pass the board check (the prompt promises
    # that), while a move outside every replayed line is still flagged.
    coord = AIAnalysisCoordinator(
        EventBus(), ScriptedProvider([]), board_provider=lambda: chess.Board(),
    )
    prose = [ProviderChunk(
        kind="text", text="After 1.e4 e5 the knight comes to f3 and Bc4 hits f7.",
    )]
    line = ["1.e4 e5 2.Nf3 Nc6 3.Bc4"]
    assert coord._position_check(prose).hit
    assert not coord._position_check(prose, line).hit
    stray = [ProviderChunk(kind="text", text="Bb5 pins the knight.")]
    assert coord._position_check(stray, line).hit


def test_exemption_keeps_the_cut_at_a_future_line():
    # Prose past "2." is about the line's position, not the live board:
    # blanking the line's moves must not lift that cut ("the bishop on c4"
    # is false on the live board, true after 3.Bc4).
    coord = AIAnalysisCoordinator(
        EventBus(), ScriptedProvider([]), board_provider=lambda: chess.Board(),
    )
    prose = [ProviderChunk(
        kind="text", text="1.e4 e5 2.Nf3 Nc6 3.Bc4, and the bishop on c4 eyes f7.",
    )]
    assert not coord._position_check(prose, ["1.e4 e5 2.Nf3 Nc6 3.Bc4"]).hit


def test_exemption_keeps_a_lines_first_move_checked():
    # A line's first move is played from the live board, so a claim bound
    # to it stays checked: Be8 can only be the d7 bishop, a light-squared one.
    board = chess.Board("2kr4/1p1bb1q1/pnp1p2r/3p2p1/P2PP3/1PN2BRP/2P1N3/1KQR4 b - - 0 22")
    coord = AIAnalysisCoordinator(
        EventBus(), ScriptedProvider([]), board_provider=lambda: board,
    )
    prose = [ProviderChunk(
        kind="text", text="22...Be8 relocates the dark-squared bishop to safety.",
    )]
    pc = coord._position_check(prose, ["22...Be8 23.Bg4"])
    assert pc.surfaces == ["the dark-squared bishop"]


def test_exemption_holds_for_a_later_move_that_opens_another_line():
    # White's 1.Rd1 opens one line; Black's ...Rd1+ (blocked by d4 now) is a
    # later move of another, so it stays exempt.
    board = chess.Board("3rk3/8/8/8/3N4/8/8/R3K3 w - - 0 1")
    coord = AIAnalysisCoordinator(
        EventBus(), ScriptedProvider([]), board_provider=lambda: board,
    )
    prose = [ProviderChunk(kind="text", text="After 1.Nf5 the reply ...Rd1+ hits the king.")]
    assert coord._position_check(prose).hit
    assert not coord._position_check(prose, ["1.Rd1", "1.Nf5 Rd1+"]).hit
