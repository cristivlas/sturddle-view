"""Out-of-rounds fallback in the narrator loop (skin-in-the-game item 3b).

FALLBACK_ROUNDS_LEFT rounds before the cap, a narrator with no accepted
pick but a played-out move is told to submit now; from then on the real
recommend_move (wired to the coordinator's turn_fallback) takes the best
played-out move unconditionally and the red-team hold is skipped. Nothing
played out: no nudge, the turn ends without a recommendation. A rejected
submit at the idea cap grants one more idea; once it is played out,
submits fall back too, with no red-team hold.
"""
from __future__ import annotations

import asyncio

import chess
import pytest

from sturddle_view.events import EventBus
from sturddle_view.llm import ProviderChunk, ScriptedProvider, ToolRegistry, ToolSpec
from sturddle_view.play import tools_engine
from sturddle_view.play.ai_analysis import (
    FALLBACK_ROUNDS_LEFT,
    MAX_SAME_CALLS,
    AIAnalysisCoordinator,
    _FALLBACK_NUDGE,
    _STALLED_NUDGE,
    _harness_text,
)
from sturddle_view.play.tools_engine import (
    MAX_IDEAS,
    RECOMMEND_MOVE_TOOL_SPEC,
    PlayOutRecord,
    make_recommend_move_tool,
)

from .scripted_search import epd_after, scripted_search


_TURN_CONTEXT = f"Current position (FEN): {chess.STARTING_FEN}\nSide to move: white\n"
# e4 is played out and dominated (the engine's d4 is 60cp better, short
# of a blunder): only the fallback accepts it.
_SCRIPT = {
    (epd_after(), None): (80, ["d2d4"]),
    (epd_after(), "e2e4"): (20, ["e2e4"]),
}


class _RecordingProvider(ScriptedProvider):
    """ScriptedProvider that records each round's messages and forcing."""

    def __init__(self, rounds):
        super().__init__(rounds)
        self.calls: list[dict] = []

    async def stream(self, system, messages, tools=None, *, force_tool_call=False, **kw):
        self.calls.append({"messages": [dict(m) for m in messages], "force": force_tool_call})
        async for chunk in super().stream(system, messages, tools, **kw):
            yield chunk


def _call(tool_use_id: str, name: str, **tool_input) -> list[ProviderChunk]:
    return [ProviderChunk(
        kind="tool_use", tool_use_id=tool_use_id, tool_name=name, tool_input=tool_input,
    )]


async def _no_tool(_input, *, cancel_token):
    return {"ok": True}


def _coordinator(monkeypatch, provider, record: PlayOutRecord, *, played: list[str]):
    """Narrator registry: the real recommend_move (scripted searches), a
    play_out stub noting `played` first moves in `record`, and a delegate
    stub so the red-team hold is armed."""
    monkeypatch.setattr(tools_engine, "_run_one_search", scripted_search(_SCRIPT, []))
    board = chess.Board()
    reg = ToolRegistry()
    bus = EventBus()
    coord = AIAnalysisCoordinator(
        bus, provider, registry=reg, board_provider=lambda: board, play_out_record=record,
    )
    reg.register(RECOMMEND_MOVE_TOOL_SPEC, make_recommend_move_tool(
        lambda: None, bus=bus, board_provider=lambda: board,
        play_out_record=record, fallback_provider=coord.turn_fallback,
    ))

    async def play_out(input_, *, cancel_token):
        move = board.parse_san(input_["move"])
        record.note_first_move(move, 20)
        record.note_survivor(move)
        record.admit(input_["idea"])
        played.append(input_["move"])
        return {"idea": input_["idea"], "move": input_["move"], "reply": "e5"}

    for name, fn in (("play_out", play_out), ("delegate", _no_tool)):
        reg.register(ToolSpec(name=name, description=name, input_schema={"type": "object"}), fn)
    return coord, bus


async def _drain(queue: asyncio.Queue) -> list:
    events = []
    while True:
        evt = await queue.get()
        events.append(evt)
        if evt.payload.get("done"):
            return events


@pytest.mark.asyncio
async def test_fallback_takes_the_played_out_move_without_a_hold(monkeypatch):
    rounds = 5
    nudge_round = rounds - FALLBACK_ROUNDS_LEFT
    # No submit before the nudge: a rejection would spend the grant first.
    provider = _RecordingProvider(rounds=[
        _call("p0", "play_out", idea="e4, aim d4", move="e4"),
        _call("p1", "play_out", idea="e4, aim d4", move="d4"),
        _call("p2", "play_out", idea="e4, aim d4", move="Nf3"),
        _call("r2", "recommend_move", move="Nc3"),          # fallback: replaced by e4
        [ProviderChunk(kind="text", text="1.e4 e5 holds the center; e4.")],
    ])
    record = PlayOutRecord()
    coord, bus = _coordinator(monkeypatch, provider, record, played=[])
    queue = await bus.subscribe()

    await coord.run(
        game_id="g", mode="coach", position_data=_TURN_CONTEXT, max_tool_rounds=rounds,
    )
    events = await _drain(queue)

    nudged = provider.calls[nudge_round]
    assert nudged["messages"][-1]["content"] == _harness_text(_FALLBACK_NUDGE)
    assert nudged["force"] is True
    assert all(_FALLBACK_NUDGE not in str(c["messages"]) for c in provider.calls[:nudge_round])
    outputs = {
        e.payload["tool_use_id"]: e.payload["output"]
        for e in events if e.kind == "ai_tool_call_complete"
    }
    accepted = outputs["r2"]
    assert accepted["ok"] is True and accepted["uci"] == "e2e4"
    assert accepted["weaker_than_best"] is True
    assert "Nc3 has no play-out that held" in accepted["note"]
    # No red-team hold in fallback, though delegate is registered.
    assert not [e for e in events if e.payload.get("error") == "red_team_first"]
    done = events[-1].payload
    assert not done.get("no_recommendation") and not done.get("round_cap")
    assert coord.turn_fallback() is False


@pytest.mark.asyncio
async def test_submit_after_the_granted_idea_takes_the_played_out_move(monkeypatch):
    firsts = ("e4", "d4", "Nf3", "c4", "Nc3")
    capped = [
        _call(f"p{i}", "play_out", idea=f"idea {i}", move=move)
        for i, move in enumerate(firsts[:MAX_IDEAS])
    ]
    provider = _RecordingProvider(rounds=capped + [
        _call("r0", "recommend_move", move="e4"),           # dominated -> rejected
        _call("r1", "recommend_move", move="a3"),           # no new idea -> rejected
        _call("px", "play_out", idea="granted", move=firsts[MAX_IDEAS]),
        _call("r2", "recommend_move", move="e4"),           # grant spent: accepted
        [ProviderChunk(kind="text", text="1.e4 e5 holds the center; e4.")],
    ])
    coord, bus = _coordinator(monkeypatch, provider, PlayOutRecord(), played=[])
    queue = await bus.subscribe()

    await coord.run(
        game_id="g", mode="coach", position_data=_TURN_CONTEXT, max_tool_rounds=MAX_IDEAS + 8,
    )
    events = await _drain(queue)

    outputs = {
        e.payload["tool_use_id"]: e.payload["output"]
        for e in events if e.kind == "ai_tool_call_complete"
    }
    assert outputs["r0"]["error"] == "recommendation_rejected"
    assert outputs["r1"]["error"] == "recommendation_rejected"
    assert outputs["r2"]["ok"] is True and outputs["r2"]["weaker_than_best"] is True
    # No red-team hold once the grant is spent, though nothing was delegated.
    assert not [e for e in events if e.payload.get("error") == "red_team_first"]
    assert all(_FALLBACK_NUDGE not in str(c["messages"]) for c in provider.calls)


@pytest.mark.asyncio
async def test_no_fallback_nudge_when_nothing_was_played_out(monkeypatch):
    rounds = 3
    provider = _RecordingProvider(rounds=[
        _call("r0", "recommend_move", move="e4"),           # not played out
        _call("r1", "recommend_move", move="e4"),
        _call("r2", "recommend_move", move="e4"),
    ])
    coord, bus = _coordinator(monkeypatch, provider, PlayOutRecord(), played=[])
    queue = await bus.subscribe()

    await coord.run(
        game_id="g", mode="coach", position_data=_TURN_CONTEXT, max_tool_rounds=rounds,
    )
    events = await _drain(queue)

    assert all(_FALLBACK_NUDGE not in str(c["messages"]) for c in provider.calls)
    assert events[-1].payload.get("round_cap") is True
    assert not [e for e in events if e.kind == "ai_recommendation"]


@pytest.mark.asyncio
async def test_play_out_record_is_cleared_at_turn_start(monkeypatch):
    record = PlayOutRecord()
    record.note_first_move(chess.Move.from_uci("e2e4"), 20)
    provider = _RecordingProvider(rounds=[[ProviderChunk(kind="text", text="Quiet.")]] * 2)
    coord, bus = _coordinator(monkeypatch, provider, record, played=[])
    queue = await bus.subscribe()

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT, max_tool_rounds=2)
    await _drain(queue)

    assert not record.any_tried()


@pytest.mark.asyncio
async def test_fallback_fires_on_a_later_round_once_something_is_played_out(monkeypatch):
    # Nothing is played out when FALLBACK_ROUNDS_LEFT rounds remain; the
    # first later round with a played-out move still falls back.
    rounds = FALLBACK_ROUNDS_LEFT + 3
    late = rounds - FALLBACK_ROUNDS_LEFT + 1
    # Alternating unplayed moves (no dedup hit) until the play-out round.
    unplayed = [
        _call(f"r{i}", "recommend_move", move=("Nf3", "d4")[i % 2]) for i in range(late - 1)
    ]
    script = unplayed + [
        _call("p0", "play_out", idea="e4, aim d4", move="e4"),
        _call("rf", "recommend_move", move="Nf3"),          # fallback: e4
    ]
    provider = _RecordingProvider(rounds=script)
    coord, bus = _coordinator(monkeypatch, provider, PlayOutRecord(), played=[])
    queue = await bus.subscribe()

    await coord.run(
        game_id="g", mode="coach", position_data=_TURN_CONTEXT, max_tool_rounds=rounds,
    )
    events = await _drain(queue)

    assert provider.calls[late]["messages"][-1]["content"] == _harness_text(_FALLBACK_NUDGE)
    assert all(_FALLBACK_NUDGE not in str(c["messages"]) for c in provider.calls[:late])
    accepted = next(
        e.payload["output"] for e in events
        if e.kind == "ai_tool_call_complete" and e.payload["tool_use_id"] == "rf"
    )
    assert accepted["ok"] is True and accepted["uci"] == "e2e4"


@pytest.mark.asyncio
async def test_one_failing_call_resent_falls_back_with_rounds_to_spare(monkeypatch):
    # a model stuck resending one failing call is told to recommend now;
    # a different failing call in between starts the count again
    stuck = [_call(f"x{i}", "nope", code="r.get()") for i in range(MAX_SAME_CALLS)]
    provider = _RecordingProvider(rounds=[
        _call("p0", "play_out", idea="e4, aim d4", move="e4"),
        stuck[0],
        _call("y0", "nope", code="other"),
        *stuck,
        _call("r0", "recommend_move", move="e4"),           # fallback: no hold
        [ProviderChunk(kind="text", text="1.e4 e5 holds the center; e4.")],
    ])
    coord, bus = _coordinator(monkeypatch, provider, PlayOutRecord(), played=[])
    queue = await bus.subscribe()

    await coord.run(
        game_id="g", mode="coach", position_data=_TURN_CONTEXT, max_tool_rounds=30,
    )
    events = await _drain(queue)

    nudge_round = 3 + MAX_SAME_CALLS
    nudged = provider.calls[nudge_round]
    assert nudged["messages"][-1]["content"] == _harness_text(_STALLED_NUDGE)
    assert nudged["force"] is True
    assert all(_STALLED_NUDGE not in str(c["messages"]) for c in provider.calls[:nudge_round])
    outputs = {
        e.payload["tool_use_id"]: e.payload["output"]
        for e in events if e.kind == "ai_tool_call_complete"
    }
    assert outputs["r0"]["ok"] is True and outputs["r0"]["uci"] == "e2e4"


@pytest.mark.parametrize("played", [False, True])
@pytest.mark.asyncio
async def test_one_failing_call_resent_with_no_way_out_ends_the_turn(monkeypatch, played):
    # nothing played out, or the fallback nudge ignored: the turn ends
    # instead of looping to the round cap, and is not reported as the cap
    # (raising it would not help)
    opening = [_call("p0", "play_out", idea="e4, aim d4", move="e4")] if played else []
    provider = _RecordingProvider(rounds=opening + [
        _call(f"x{i}", "nope", code="r.get()") for i in range(20)
    ])
    coord, bus = _coordinator(monkeypatch, provider, PlayOutRecord(), played=[])
    queue = await bus.subscribe()

    await coord.run(
        game_id="g", mode="coach", position_data=_TURN_CONTEXT, max_tool_rounds=20,
    )
    events = await _drain(queue)

    # with a move played out, one more round: the nudged one
    assert len(provider.calls) == len(opening) + MAX_SAME_CALLS + played
    done = events[-1].payload
    assert not done.get("round_cap") and done.get("no_response") is True


async def _same(_input, *, cancel_token):
    return {"verdict": None}


@pytest.mark.asyncio
async def test_one_call_resent_for_the_same_empty_answer_is_stuck(monkeypatch):
    # no error, but nothing new either: the same call keeps coming back
    # the same, as a script reading a failed call through get() does
    provider = _RecordingProvider(rounds=[
        _call("p0", "play_out", idea="e4, aim d4", move="e4"),
        *[_call(f"x{i}", "same", code="r = 1") for i in range(MAX_SAME_CALLS)],
        _call("r0", "recommend_move", move="e4"),
        [ProviderChunk(kind="text", text="1.e4 e5 holds the center; e4.")],
    ])
    coord, bus = _coordinator(monkeypatch, provider, PlayOutRecord(), played=[])
    coord._registry.register(
        ToolSpec(name="same", description="same", input_schema={"type": "object"}), _same,
    )
    queue = await bus.subscribe()

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT, max_tool_rounds=30)
    await _drain(queue)

    nudged = provider.calls[1 + MAX_SAME_CALLS]
    assert nudged["messages"][-1]["content"] == _harness_text(_STALLED_NUDGE)


@pytest.mark.asyncio
async def test_a_rejected_pick_resent_is_not_stuck(monkeypatch):
    # recommend_move rejections have their own nudge; resending one must
    # not fall back early to a weaker played-out move
    provider = _RecordingProvider(rounds=[
        _call("p0", "play_out", idea="e4, aim d4", move="e4"),
        *[_call(f"r{i}", "recommend_move", move="Nc3") for i in range(MAX_SAME_CALLS + 1)],
        *[[ProviderChunk(kind="text", text="Done.")]] * 30,
    ])
    coord, bus = _coordinator(monkeypatch, provider, PlayOutRecord(), played=[])
    queue = await bus.subscribe()

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT, max_tool_rounds=30)
    await _drain(queue)

    assert all(_STALLED_NUDGE not in str(c["messages"]) for c in provider.calls)
