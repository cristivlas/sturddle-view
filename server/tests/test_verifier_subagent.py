"""Planner + verifier subagent path in AIAnalysisCoordinator.

The narrator delegates a move-verification question via the `delegate`
tool; the coordinator runs a verifier sub-run (own prompt, verifier
registry) and feeds its verdict back as the tool result. These tests
lock the contracts the live-test debugging surfaced:

- the verifier inherits the turn's position context (else it can't form
  a tool call and begs for the FEN),
- its verdict is the final round's prose only (no cross-round self-talk),
- it runs with thinking forced off while the narrator keeps the setting,
- its tool-call events forward to the UI stamped with the delegate's id
  (nesting) while its prose stays internal,
- the post-recommend nudge fires only when a move was accepted without a
  closing conclusion.

ScriptedProvider serves a single round queue; the narrator and verifier
sub-run pull from it in call order. Rounds are told apart by the system
prompt (verifier prompt differs) and the `thinking` flag recorded below.
"""
from __future__ import annotations

import asyncio

import chess
import pytest

from sturddle_view.events import EVT_AI_USAGE, EventBus
from sturddle_view.llm import (
    Message,
    ProviderChunk,
    ProviderUsage,
    TOOL_SIGNATURE_KEY,
    ToolRegistry,
    ToolSpec,
)
from sturddle_view.llm.base import PROVIDER_OUTPUT_KEY, LLMProvider, ToolWireSpec
from sturddle_view.llm.cancel import CancelToken
from sturddle_view.llm.prompts import VERIFIER_ADDENDUM
from sturddle_view.play.ai_analysis import (
    AIAnalysisCoordinator,
    DELEGATE_TOOL_SPEC,
    MOVE_SURVIVED_KEY,
    VerifierResult,
    _EMPTY_TURN_PLACEHOLDER,
    _FALSE_FACT_DETAIL,
    _IGNORED_REFUTATION_DETAIL,
    _RECOMMEND_FAILURE_NUDGE,
    _UNCONFIRMED_REFUTATION_DETAIL,
    _UNUSABLE_REPLY_DETAIL,
    _VERDICT_LEAD_RE,
    _VERIFIER_SEARCH_NUDGE,
    _assistant_message,
    _harness_text,
    _without_line_moves,
    make_delegate_tool,
)
from sturddle_view.llm.position_check import has_position_flags
from sturddle_view.play.tools_engine import REFUTATION_KEY, PlayOutRecord


# A distinctive phrase from VERIFIER_ADDENDUM, present only in the
# verifier's assembled system prompt -- lets tests tell verifier rounds
# from narrator rounds by content, not just position.
_VERIFIER_PROMPT_MARKER = VERIFIER_ADDENDUM.split(".")[0]


_START_FEN = chess.STARTING_FEN
_TURN_CONTEXT = f"Current position (FEN): {_START_FEN}\nSide to move: white"


class _RecordingScriptedProvider(LLMProvider):
    """Like ScriptedProvider but records each stream() call's system
    prompt, messages snapshot, and `thinking` flag so tests can tell
    narrator rounds from verifier rounds and assert thinking-off."""

    def __init__(self, rounds):
        self._rounds = [tuple(r) for r in rounds]
        self._i = 0
        self.calls: list[dict] = []

    async def stream(
        self,
        system: str,
        messages: list[Message],
        tools: list[ToolWireSpec] | None = None,
        *,
        transcript=None,
        round_index: int = 0,
        thinking: bool | None = None,
        force_tool_call: bool = False,
    ):
        self.calls.append({
            "system": system,
            "messages": [dict(m) for m in messages],
            "thinking": thinking,
            "force_tool_call": force_tool_call,
        })
        if self._i >= len(self._rounds):
            raise RuntimeError("provider exhausted: more stream() calls than rounds")
        chunks = self._rounds[self._i]
        self._i += 1
        for chunk in chunks:
            yield chunk


async def _noop_tool(_input, *, cancel_token):
    return {"ok": True}


async def _echo_top_moves(input_, *, cancel_token):
    # Ranks each candidate as searched on the start position (the
    # coordinator's default board); order and scores don't matter here.
    board = chess.Board()
    return {"candidates": [
        {"move_uci": board.parse_san(m).uci()} for m in input_["moves"]
    ]}


# A sound reply's line that leaves the aim standing, and one that refutes it.
_HOLDING_LINE = "1.e4 e5 2.Nf3"
_REFUTING_LINE = "1.e4 d5 2.exd5 Qxd5"


async def _stub_test_aim(input_, *, cancel_token):
    # ...a6 is unsound; ...h6's line ends too soon (untested); ...d5 refutes
    # the aim; any other reply leaves it standing.
    if input_["reply"] == "a6":
        return {"reply": "a6", "sound": False, "reason": "unsound reply"}
    if input_["reply"] == "h6":
        return {
            "reply": "h6", "sound": True, "refuted": False, "untested": True,
            "line": "1.e4 h6",
        }
    refuted = input_["reply"] == "d5"
    return {
        "reply": input_["reply"], "sound": True, "refuted": refuted,
        "line": _REFUTING_LINE if refuted else _HOLDING_LINE,
    }


def _verifier_registry() -> ToolRegistry:
    """A verifier registry with stand-in tools the sub-run can call: a
    non-search inspector, a top_moves ranking, and test_aim. Real engine
    tools aren't needed to exercise the loop wiring."""
    reg = ToolRegistry()
    reg.register(
        ToolSpec(name="piece_at", description="piece_at", input_schema={"type": "object"}),
        _noop_tool,
    )
    reg.register(
        ToolSpec(name="top_moves", description="top_moves", input_schema={"type": "object"}),
        _echo_top_moves,
    )
    reg.register(
        ToolSpec(name="test_aim", description="test_aim", input_schema={"type": "object"}),
        _stub_test_aim,
    )
    return reg


def _search_chunk(tool_use_id: str, reply: str = "e5") -> ProviderChunk:
    """A verifier test_aim call; the default reply leaves the aim standing."""
    return ProviderChunk(
        kind="tool_use", tool_use_id=tool_use_id,
        tool_name="test_aim", tool_input={"reply": reply},
    )


def _coordinator(bus, provider, *, board=None):
    # delegate now parses its `move` against the live board, so default to
    # the start position when a test doesn't supply one.
    if board is None:
        board = chess.Board()
    reg = ToolRegistry()
    coord = AIAnalysisCoordinator(
        bus, provider, registry=reg,
        board_provider=(lambda: board),
        verifier_registry=_verifier_registry(),
    )
    reg.register(
        DELEGATE_TOOL_SPEC,
        make_delegate_tool(coord.delegate_runner(), board_provider=(lambda: board)),
    )
    return coord


async def _drain_until_done(queue: asyncio.Queue) -> list:
    events = []
    while True:
        evt = await queue.get()
        events.append(evt)
        if evt.payload.get("done"):
            return events


def _delegate_chunk(
    tool_use_id: str, question: str, move: str = "e4", aim: str = "d4",
) -> ProviderChunk:
    return ProviderChunk(
        kind="tool_use",
        tool_use_id=tool_use_id,
        tool_name="delegate",
        tool_input={"move": move, "aim": aim, "question": question},
    )


@pytest.mark.asyncio
async def test_delegate_reports_illegal_vs_invalid_with_fen():
    # A bad `move` must surface the real kind (illegal_move vs invalid_move)
    # and the FEN it validated against, not a flat "could not parse" -- so a
    # wrong-side-to-move pick (e.g. '...d5' on white's turn) is legible. The
    # parse fails before the verifier runs, so the runner is never called.
    async def never(_question, _move, _aim):
        raise AssertionError("runner must not run when the move is rejected")

    board = chess.Board()  # white to move
    delegate = make_delegate_tool(never, board_provider=(lambda: board))

    illegal = await delegate(
        {"move": "...d5", "aim": "d4", "question": "best?"}, cancel_token=CancelToken(),
    )
    assert illegal["error"] == "illegal_move"
    assert illegal["fen"] == board.fen()

    invalid = await delegate(
        {"move": "zz9", "aim": "d4", "question": "best?"}, cancel_token=CancelToken(),
    )
    assert invalid["error"] == "invalid_move"
    assert invalid["fen"] == board.fen()


@pytest.mark.parametrize("aim", [None, "", "the d4 break", 7])
@pytest.mark.asyncio
async def test_delegate_rejects_an_aim_that_is_not_one_move(aim):
    async def never(_question, _move, _aim):
        raise AssertionError("runner must not run without a usable aim")

    delegate = make_delegate_tool(never, board_provider=(lambda: chess.Board()))
    out = await delegate(
        {"move": "e4", "aim": aim, "question": "sound?"}, cancel_token=CancelToken(),
    )
    assert out["error"] == "invalid_input"


@pytest.mark.asyncio
async def test_verifier_inherits_turn_position_context():
    # Narrator delegates -> verifier sub-run -> verifier concludes.
    # Verifier must search the move before concluding (addendum + nudge),
    # so its first round ranks it, then concludes.
    provider = _RecordingScriptedProvider(rounds=[
        [_delegate_chunk("d1", "Is e4 sound?")],            # narrator round 0
        [_search_chunk("v1")],                              # verifier round 0: search
        [ProviderChunk(kind="text", text="Holds: e4 is sound.")],  # verifier round 1: verdict
        [ProviderChunk(kind="text", text="Done.")],         # narrator round 1
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = _coordinator(bus, provider)

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    await _drain_until_done(queue)

    # The verifier round is the one whose first user message carries the
    # delegated question; its system prompt carries the turn's FEN context.
    verifier_call = next(
        c for c in provider.calls
        if "Is e4 sound?" in c["messages"][0]["content"]
    )
    user0 = verifier_call["messages"][0]["content"]
    assert _START_FEN in verifier_call["system"], "verifier lost the position context"
    assert _START_FEN not in user0
    assert "Is e4 sound?" in user0
    # The canonical SAN and the aim are prefixed so the verifier knows what
    # is under attack even when the narrator's question doesn't name it.
    assert "Move under test: e4. Aim: d4." in user0


@pytest.mark.asyncio
async def test_verifier_first_round_forces_tool_call_narrator_never():
    # The verifier's round 0 must carry force_tool_call so a tool-free
    # verdict is structurally impossible where tool_choice is honored.
    # Later verifier rounds go back to auto (the model must be able to
    # conclude), and un-nudged narrator rounds never force.
    provider = _RecordingScriptedProvider(rounds=[
        [_delegate_chunk("d1", "Is e4 sound?")],            # narrator round 0
        [_search_chunk("v1")],                              # verifier round 0: search
        [ProviderChunk(kind="text", text="Holds: e4 is sound.")],  # verifier round 1: verdict
        [ProviderChunk(kind="text", text="Done.")],         # narrator round 1
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = _coordinator(bus, provider)

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    await _drain_until_done(queue)

    # Calls in order: narrator r0, verifier r0, verifier r1, narrator r1.
    # Verifier rounds are the ones with thinking forced off.
    flags = [(c["thinking"], c["force_tool_call"]) for c in provider.calls]
    assert flags == [
        (None, False),   # narrator round 0
        (False, True),   # verifier round 0: forced
        (False, False),  # verifier round 1: back to auto
        (None, False),   # narrator round 1
    ]


@pytest.mark.asyncio
async def test_verifier_usage_rolls_into_narrator_turn_totals():
    # Delegate fan-out is real cost: usage reported during verifier
    # sub-run rounds must accumulate into the same turn totals as the
    # narrator's own rounds -- published as cumulative ai_usage events
    # (not filtered by the verifier's silent emit sink) and carried on
    # the terminal done payload.
    provider = _RecordingScriptedProvider(rounds=[
        [                                                   # narrator round 0
            ProviderChunk(kind="usage", usage=ProviderUsage(
                input_tokens=100, output_tokens=10,
            )),
            _delegate_chunk("d1", "Is e4 sound?"),
        ],
        [                                                   # verifier round 0: search
            ProviderChunk(kind="usage", usage=ProviderUsage(
                input_tokens=50, output_tokens=5,
            )),
            _search_chunk("v1"),
        ],
        [                                                   # verifier round 1: verdict
            ProviderChunk(kind="text", text="Holds: e4 is sound."),
            ProviderChunk(kind="usage", usage=ProviderUsage(
                input_tokens=25, output_tokens=2,
            )),
        ],
        [                                                   # narrator round 1
            ProviderChunk(kind="text", text="Done."),
            ProviderChunk(kind="usage", usage=ProviderUsage(
                input_tokens=200, output_tokens=20,
            )),
        ],
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = _coordinator(bus, provider)

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    events = await _drain_until_done(queue)

    usage_events = [e for e in events if e.kind == EVT_AI_USAGE]
    assert len(usage_events) == 4
    # Cumulative across narrator AND verifier rounds, in emission order.
    assert [e.payload["input_tokens"] for e in usage_events] == [100, 150, 175, 375]
    assert [e.payload["output_tokens"] for e in usage_events] == [10, 15, 17, 37]
    done = events[-1]
    assert done.payload["usage"] == {
        "input_tokens": 375,
        "output_tokens": 37,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    }


@pytest.mark.asyncio
async def test_verifier_round_cap_surfaces_on_done_payload():
    # A delegate whose verifier never concludes (only ever calls tools)
    # caps out; the narrator turn flags verifier_round_cap so the UI can
    # show the gear note pointing at the verifier-rounds setting.
    provider = _RecordingScriptedProvider(rounds=[
        [_delegate_chunk("d1", "Is e4 sound?")],            # narrator round 0
        [ProviderChunk(                                     # verifier: tool, never concludes
            kind="tool_use", tool_use_id="v1",
            tool_name="piece_at", tool_input={"square": "e2"},
        )],
        [ProviderChunk(                                     # verifier: still a tool -> cap=1 hit
            kind="tool_use", tool_use_id="v2",
            tool_name="piece_at", tool_input={"square": "e4"},
        )],
        [ProviderChunk(kind="text", text="Done.")],         # narrator round 1
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = _coordinator(bus, provider)

    await coord.run(
        game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n",
        verifier_max_rounds=1,
    )
    events = await _drain_until_done(queue)

    done = events[-1]
    assert done.payload.get("verifier_round_cap") is True
    # The narrator itself finished cleanly -- this is advisory, not a failure.
    assert not done.payload.get("round_cap")
    # Only a capped sub-run reports no_verdict (the client's gear points at
    # the rounds setting).
    assert _delegate_output(events)["error"] == "no_verdict"


@pytest.mark.asyncio
async def test_verifier_thinking_forced_off_narrator_inherits():
    provider = _RecordingScriptedProvider(rounds=[
        [_delegate_chunk("d1", "check e4")],                # narrator
        [_search_chunk("v1")],                              # verifier: search
        [ProviderChunk(kind="text", text="Holds.")],        # verifier: verdict
        [ProviderChunk(kind="text", text="done.")],         # narrator
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = _coordinator(bus, provider)

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    await _drain_until_done(queue)

    # Correlate the thinking flag with WHICH prompt ran, not just counts:
    # every verifier-prompt round must be thinking=False, every other
    # (narrator) round thinking=None. A swapped override fails here.
    for c in provider.calls:
        is_verifier = _VERIFIER_PROMPT_MARKER in c["system"]
        if is_verifier:
            assert c["thinking"] is False, "verifier round should force thinking off"
        else:
            assert c["thinking"] is None, "narrator round should inherit thinking"
    assert sum(_VERIFIER_PROMPT_MARKER in c["system"] for c in provider.calls) == 2


@pytest.mark.asyncio
async def test_verifier_verdict_is_final_round_prose_only():
    # Verifier emits self-talk, calls a tool, THEN concludes. The verdict
    # fed back must be the final round's prose, not the pre-tool chatter.
    provider = _RecordingScriptedProvider(rounds=[
        [_delegate_chunk("d1", "check e4")],                      # narrator
        [                                                         # verifier r0
            ProviderChunk(kind="text", text="Let me check first. "),
            _search_chunk("v1"),
        ],
        [ProviderChunk(kind="text", text="Holds: e4 is sound.")],  # verifier r1
        [ProviderChunk(kind="text", text="Conclusion.")],        # narrator
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = _coordinator(bus, provider)

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    await _drain_until_done(queue)

    # The narrator's final round sees the delegate tool_result; its content
    # is the verdict. Must be the final-round prose, not the self-talk.
    narrator_final = provider.calls[-1]
    tool_result = next(
        b
        for m in narrator_final["messages"] if m["role"] == "user"
        and isinstance(m["content"], list)
        for b in m["content"] if isinstance(b, dict) and b.get("type") == "tool_result"
    )
    assert "e4 is sound." in tool_result["content"]
    assert "Let me check first." not in tool_result["content"]


@pytest.mark.asyncio
async def test_verifier_tool_events_carry_parent_id_and_prose_suppressed():
    provider = _RecordingScriptedProvider(rounds=[
        [_delegate_chunk("d1", "check e4")],
        [                                                     # verifier round
            ProviderChunk(kind="text", text="internal verdict text"),
            _search_chunk("v1"),
        ],
        [ProviderChunk(kind="text", text="Holds: e4 sound.")],  # verifier concludes
        [ProviderChunk(kind="text", text="done.")],           # narrator
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = _coordinator(bus, provider)

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    events = await _drain_until_done(queue)

    # Verifier tool-call events forward, stamped with the delegate's id.
    verifier_tool_calls = [
        e for e in events
        if e.kind == "ai_tool_call" and e.payload.get("name") == "test_aim"
    ]
    assert verifier_tool_calls, "verifier tool call did not surface"
    assert all(
        e.payload.get("parent_tool_use_id") == "d1" for e in verifier_tool_calls
    )

    # The verifier's verdict reaches the narrator (as the delegate
    # tool_result) but is NOT streamed to the UI -- only the narrator's
    # own prose appears as ai_info deltas. Asserting both sides proves the
    # prose was routed internally, not merely absent.
    # Find the delegate's tool_result (the one carrying the verdict),
    # not the verifier's internal top_moves result.
    delegate_results = [
        b
        for c in provider.calls
        for m in c["messages"] if m["role"] == "user" and isinstance(m["content"], list)
        for b in m["content"]
        if isinstance(b, dict) and b.get("type") == "tool_result"
        and "verdict" in b["content"]
    ]
    assert delegate_results, "delegate verdict tool_result not found"
    assert "e4 sound." in delegate_results[0]["content"], "verdict didn't reach narrator"
    deltas = [e.payload["delta"] for e in events if "delta" in e.payload]
    assert "internal verdict text" not in deltas
    assert "e4 sound." not in deltas
    assert "done." in deltas, "narrator prose should stream"


@pytest.mark.asyncio
async def test_post_recommend_nudge_fires_when_no_conclusion():
    # Move accepted, then the model exits with no prose: the nudge runs
    # one more round to extract the conclusion.
    async def recommend(_input, *, cancel_token):
        return {"ok": True, "uci": "e2e4"}

    reg = ToolRegistry()
    reg.register(
        ToolSpec(name="recommend_move", description="rec", input_schema={"type": "object"}),
        recommend,
    )
    provider = _RecordingScriptedProvider(rounds=[
        [ProviderChunk(                                       # round 0: accept e4, no prose
            kind="tool_use", tool_use_id="r0",
            tool_name="recommend_move", tool_input={"move": "e4"},
        )],
        [],                                                   # round 1: still no prose -> nudge
        [ProviderChunk(kind="text", text="The plan is to control e5.")],  # round 2: conclusion
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = AIAnalysisCoordinator(
        bus, provider, registry=reg, board_provider=(lambda: None),
    )

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    await _drain_until_done(queue)

    # Round 0 accepts the move; round 1 exits with no conclusion -> the
    # nudge injects a prompt and runs round 2. The nudge's user message
    # (last user message before round 2's stream) asks for the analysis.
    assert len(provider.calls) == 3
    nudge_round = provider.calls[2]
    last_user = next(
        m for m in reversed(nudge_round["messages"]) if m["role"] == "user"
    )
    assert "explain it now" in last_user["content"].lower()


@pytest.mark.asyncio
async def test_no_post_recommend_nudge_when_conclusion_same_round():
    # Conclusion prose + recommend_move in the SAME round: no extra round.
    async def recommend(_input, *, cancel_token):
        return {"ok": True, "uci": "e2e4"}

    reg = ToolRegistry()
    reg.register(
        ToolSpec(name="recommend_move", description="rec", input_schema={"type": "object"}),
        recommend,
    )
    provider = _RecordingScriptedProvider(rounds=[
        [                                                     # round 0: conclusion + move
            ProviderChunk(kind="text", text="e4 grabs the center."),
            ProviderChunk(
                kind="tool_use", tool_use_id="r0",
                tool_name="recommend_move", tool_input={"move": "e4"},
            ),
        ],
        [],                                                   # round 1: model stops, no prose
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = AIAnalysisCoordinator(
        bus, provider, registry=reg, board_provider=(lambda: None),
    )

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    await _drain_until_done(queue)

    # A round always follows the accepting call (the call ends round 0).
    # The same-round conclusion sets prose_after_recommend, so round 1's
    # empty exit does NOT trigger the nudge: exactly 2 rounds, no 3rd.
    assert len(provider.calls) == 2


@pytest.mark.asyncio
async def test_rejected_recommend_is_renudged_until_accepted():
    # First attempt rejected as not-the-strongest; the completeness nudge
    # re-fires (not one-shot) and the second, accepted attempt resolves it.
    calls = {"n": 0}

    async def recommend(_input, *, cancel_token):
        calls["n"] += 1
        board = chess.Board()
        uci = board.parse_san(_input["move"]).uci()
        # r0's move is rejected (a stronger move named); r1's is accepted.
        if calls["n"] == 1:
            return {"error": "recommendation_rejected", "reason": "A stronger move is available: Nf3."}
        return {"ok": True, "uci": uci}

    reg = ToolRegistry()
    reg.register(
        ToolSpec(name="recommend_move", description="rec", input_schema={"type": "object"}),
        recommend,
    )
    provider = _RecordingScriptedProvider(rounds=[
        [ProviderChunk(                                    # r0: attempt e4 -> rejected
            kind="tool_use", tool_use_id="r0",
            tool_name="recommend_move", tool_input={"move": "e4"},
        )],
        [ProviderChunk(                                    # r1 (nudged): submit the named move
            kind="tool_use", tool_use_id="r1",
            tool_name="recommend_move", tool_input={"move": "Nf3"},
        )],
        [ProviderChunk(kind="text", text="Developing toward the center.")],  # r2: conclusion
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = AIAnalysisCoordinator(
        bus, provider, registry=reg, board_provider=(lambda: None),
    )

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    events = await _drain_until_done(queue)

    # r0 rejected and re-nudged; r1 accepted, so the turn ends cleanly.
    assert calls["n"] == 2
    done = events[-1]
    assert not done.payload.get("no_recommendation")
    assert not done.payload.get("round_cap")


@pytest.mark.asyncio
async def test_stalled_recommend_stops_nudging_and_flags_no_recommendation():
    # Attempt rejected, then the model stalls (prose, no new attempt). The
    # nudge does not loop forever: one re-nudge, then it gives up and the
    # turn ends flagged no_recommendation (distinct from round_cap).
    async def recommend(_input, *, cancel_token):
        return {"error": "recommendation_rejected", "reason": "Engine prefers Nf3."}

    reg = ToolRegistry()
    reg.register(
        ToolSpec(name="recommend_move", description="rec", input_schema={"type": "object"}),
        recommend,
    )
    provider = _RecordingScriptedProvider(rounds=[
        [ProviderChunk(                                    # r0: attempt -> rejected
            kind="tool_use", tool_use_id="r1",
            tool_name="recommend_move", tool_input={"move": "e4"},
        )],
        [ProviderChunk(kind="text", text="I will not commit.")],  # r1: clean exit -> nudge #1
        [ProviderChunk(kind="text", text="Still nothing.")],      # r2: clean exit, no new attempt
        [ProviderChunk(kind="text", text="Should never run.")],   # r3: guard vs over-looping
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = AIAnalysisCoordinator(
        bus, provider, registry=reg, board_provider=(lambda: None),
    )

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    events = await _drain_until_done(queue)

    # r0 attempt (rejected) -> r1 clean exit draws nudge #1 -> r2 clean exit
    # with no new attempt trips the stall guard -> stop. Exactly 3 rounds;
    # the 4th scripted round is never pulled (no infinite re-nudge).
    assert len(provider.calls) == 3
    done = events[-1]
    assert done.payload.get("no_recommendation") is True
    assert done.payload.get("rounds") == 3
    assert not done.payload.get("round_cap")


async def _echo_verifier(move, depth, cancel_token):
    # Stand-in end-of-turn verifier: echoes the move so an ai_recommendation
    # event (the on-board arrow) fires for the accepted move.
    return {"uci": move.uci(), "san": move.uci()}


def _recording_verifier():
    """(verifier, calls): like _echo_verifier, recording each move it was
    asked to search -- a book pick must never reach it."""
    calls: list[str] = []

    async def verify(move, depth, cancel_token):
        calls.append(move.uci())
        return await _echo_verifier(move, depth, cancel_token)

    return verify, calls


async def _stub_recommend(_input, *, cancel_token):
    return {"ok": True, "uci": chess.Board().parse_san(_input["move"]).uci()}


async def _stub_top_moves(_input, *, cancel_token):
    return {"candidates": [{"move_uci": "e2e4", "move_san": "e4", "score_cp": 20}]}


async def _stub_delegate(_input, *, cancel_token):
    return {"move_uci": "e2e4", "verdict": "holds."}


def _narrator_registry(*extra_tools: str) -> ToolRegistry:
    """Stub narrator registry: recommend_move always, plus any of
    'top_moves' / 'delegate' by name. Stubs skip the verifier sub-run --
    the red-team gate keys on the tool name and result shape only."""
    fns = {
        "recommend_move": _stub_recommend,
        "top_moves": _stub_top_moves,
        "delegate": _stub_delegate,
    }
    reg = ToolRegistry()
    for name in ("recommend_move", *extra_tools):
        reg.register(
            ToolSpec(name=name, description=name, input_schema={"type": "object"}),
            fns[name],
        )
    return reg


def _red_team_holds(events) -> list:
    return [
        e for e in events if e.kind == "ai_tool_call_failed"
        and e.payload.get("error") == "red_team_first"
    ]


@pytest.mark.asyncio
async def test_accept_without_red_team_is_held_once():
    # A pick must survive an adversarial check: the first accept with no
    # prior delegate verdict is held with a red_team_first error, one-shot.
    # After a delegate verdict the resubmit goes through.
    provider = _RecordingScriptedProvider(rounds=[
        [ProviderChunk(kind="tool_use", tool_use_id="r0",     # accept w/o red-team -> held
                       tool_name="recommend_move", tool_input={"move": "e4"})],
        [ProviderChunk(kind="tool_use", tool_use_id="d0",     # comply: red-team
                       tool_name="delegate",
                       tool_input={"move": "e4", "question": "does it hold?"})],
        [ProviderChunk(kind="tool_use", tool_use_id="r1",     # resubmit -> accepted
                       tool_name="recommend_move", tool_input={"move": "e4"})],
        [ProviderChunk(kind="text", text="e4 is best on review.")],  # conclusion
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = AIAnalysisCoordinator(
        bus, provider, registry=_narrator_registry("delegate"),
        board_provider=(lambda: chess.Board()),
        recommend_verifier=_echo_verifier,
    )

    await coord.run(game_id="g", mode="commentator", position_data=_TURN_CONTEXT + "\n")
    events = await _drain_until_done(queue)

    assert len(_red_team_holds(events)) == 1, (
        "first un-red-teamed accept should be held once"
    )
    recs = [e for e in events if e.kind == "ai_recommendation"]
    assert recs and recs[-1].payload.get("uci") == "e2e4"


@pytest.mark.parametrize("survived, holds", [(True, 0), (False, 1)])
@pytest.mark.asyncio
async def test_overruled_refutation_counts_as_red_teamed(survived, holds):
    # The verifier said "refuted" but no test_aim backed it: the aim
    # survived the adversarial check, so the pick ships without a hold. Any
    # other withheld verdict (no usable reply, false fact) proves nothing.
    envelope = {"error": "verdict_withheld", "detail": _UNCONFIRMED_REFUTATION_DETAIL}
    if survived:
        envelope[MOVE_SURVIVED_KEY] = True

    async def delegate(_input, *, cancel_token):
        return envelope

    reg = ToolRegistry()
    reg.register(
        ToolSpec(name="recommend_move", description="r", input_schema={"type": "object"}),
        _stub_recommend,
    )
    reg.register(
        ToolSpec(name="delegate", description="d", input_schema={"type": "object"}),
        delegate,
    )
    provider = _RecordingScriptedProvider(rounds=[
        [_delegate_chunk("d0", "does it hold?")],             # red-team: overruled
        [ProviderChunk(kind="tool_use", tool_use_id="r0",     # accept
                       tool_name="recommend_move", tool_input={"move": "e4"})],
        [ProviderChunk(kind="tool_use", tool_use_id="r1",     # resubmit if held
                       tool_name="recommend_move", tool_input={"move": "e4"})],
        [ProviderChunk(kind="text", text="e4 is best on review.")],
        [ProviderChunk(kind="text", text="e4 it is.")],
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = AIAnalysisCoordinator(
        bus, provider, registry=reg,
        board_provider=(lambda: chess.Board()),
        recommend_verifier=_echo_verifier,
    )

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    events = await _drain_until_done(queue)

    assert len(_red_team_holds(events)) == holds
    # The survived envelope isn't a failure: no failed event (the panel would
    # strike the row red although the move passed).
    delegate_failed = [
        e for e in events
        if e.kind == "ai_tool_call_failed" and e.payload.get("tool_use_id") == "d0"
    ]
    assert bool(delegate_failed) is not survived


@pytest.mark.asyncio
async def test_red_team_hold_rewrites_complete_event_output():
    # The UI's OUT block renders the complete event: a held accept must
    # carry the hold (error + reason), not the engine's raw ok:true --
    # else the panel strikes a row whose OUT reads as a success.
    provider = _RecordingScriptedProvider(rounds=[
        [ProviderChunk(kind="tool_use", tool_use_id="r0",     # held
                       tool_name="recommend_move", tool_input={"move": "e4"})],
        [ProviderChunk(kind="tool_use", tool_use_id="d0",     # comply: red-team
                       tool_name="delegate",
                       tool_input={"move": "e4", "question": "does it hold?"})],
        [ProviderChunk(kind="tool_use", tool_use_id="r1",     # resubmit -> accepted
                       tool_name="recommend_move", tool_input={"move": "e4"})],
        [ProviderChunk(kind="text", text="e4 is best on review.")],
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = AIAnalysisCoordinator(
        bus, provider, registry=_narrator_registry("delegate"),
        board_provider=(lambda: chess.Board()),
        recommend_verifier=_echo_verifier,
    )

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    events = await _drain_until_done(queue)

    completes = {
        e.payload.get("tool_use_id"): e.payload.get("output")
        for e in events if e.kind == "ai_tool_call_complete"
    }
    held = completes["r0"]
    assert held.get("error") == "red_team_first"
    assert held.get("reason"), "the hold must explain itself in OUT"
    assert "ok" not in held, "a held accept must not read as a success"
    # r1 is a dedup cache hit (delegate has no normalizer, so it didn't
    # evict r0's slot): no events, but the raw cached accept ships.
    assert "r1" not in completes
    recs = [e for e in events if e.kind == "ai_recommendation"]
    assert recs and recs[-1].payload.get("uci") == "e2e4"


@pytest.mark.asyncio
async def test_immediate_resubmit_after_hold_uses_raw_cached_accept():
    # The hold is per-call policy, not a tool result: the dedup cache must
    # keep the engine's raw accept. A model that resubmits the same move
    # right away gets its pick via cache hit (the hold is one-shot).
    provider = _RecordingScriptedProvider(rounds=[
        [ProviderChunk(kind="tool_use", tool_use_id="r0",     # held
                       tool_name="recommend_move", tool_input={"move": "e4"})],
        [ProviderChunk(kind="tool_use", tool_use_id="r1",     # identical -> cache hit
                       tool_name="recommend_move", tool_input={"move": "e4"})],
        [ProviderChunk(kind="text", text="e4 stands.")],
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = AIAnalysisCoordinator(
        bus, provider, registry=_narrator_registry("delegate"),
        board_provider=(lambda: chess.Board()),
        recommend_verifier=_echo_verifier,
    )

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    events = await _drain_until_done(queue)

    assert len(_red_team_holds(events)) == 1
    recs = [e for e in events if e.kind == "ai_recommendation"]
    assert recs and recs[-1].payload.get("uci") == "e2e4"


@pytest.mark.asyncio
async def test_accept_after_delegate_not_held():
    # A delegate verdict before the accept satisfies the red-team check in
    # both modes: coach's recommend goes straight through, no hold.
    provider = _RecordingScriptedProvider(rounds=[
        [ProviderChunk(kind="tool_use", tool_use_id="d0",     # red-team first
                       tool_name="delegate",
                       tool_input={"move": "e4", "question": "does it hold?"})],
        [ProviderChunk(kind="tool_use", tool_use_id="r0",     # accept -> not held
                       tool_name="recommend_move", tool_input={"move": "e4"})],
        [ProviderChunk(kind="text", text="e4 grabs the center.")],  # conclusion
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = AIAnalysisCoordinator(
        bus, provider, registry=_narrator_registry("delegate"),
        board_provider=(lambda: chess.Board()),
        recommend_verifier=_echo_verifier,
    )

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    events = await _drain_until_done(queue)

    assert not _red_team_holds(events), (
        "a prior delegate verdict should satisfy the red-team hold"
    )
    recs = [e for e in events if e.kind == "ai_recommendation"]
    assert recs and recs[-1].payload.get("uci") == "e2e4"
    # The position the pick belongs to rides the payload: the client's
    # arrow re-apply guard keys on it (view fen is unsynced mid-replay).
    assert recs[-1].payload.get("fen") == chess.Board().fen()


@pytest.mark.asyncio
async def test_book_move_accepted_without_red_team():
    # A recommend_move naming the turn's book move ships on the first
    # accept -- theory vetted it -- with no red_team_first hold and no
    # delegate round: two provider rounds, accept + conclusion. The
    # sibling theory moves ride the recommendation for the board, and the
    # end-of-turn verifier search is skipped -- theory needs no engine check.
    provider = _RecordingScriptedProvider(rounds=[
        [ProviderChunk(kind="tool_use", tool_use_id="r0",
                       tool_name="recommend_move", tool_input={"move": "e4"})],
        [ProviderChunk(kind="text", text="e4 is the book move.")],
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    verifier, searched = _recording_verifier()
    coord = AIAnalysisCoordinator(
        bus, provider, registry=_narrator_registry("delegate"),
        board_provider=(lambda: chess.Board()),
        recommend_verifier=verifier,
    )

    await coord.run(
        game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n",
        book_move_uci="e2e4", book_alternatives=("d2d4", "c2c4"),
    )
    events = await _drain_until_done(queue)

    assert not _red_team_holds(events), "the book move must not be held"
    assert len(provider.calls) == 2
    recs = [e for e in events if e.kind == "ai_recommendation"]
    assert recs and recs[-1].payload.get("uci") == "e2e4"
    assert recs[-1].payload.get("san") == "e4"
    assert recs[-1].payload.get("alternatives") == ["d2d4", "c2c4"]
    assert recs[-1].payload.get("fen") == chess.Board().fen()
    assert searched == [], "the book move must not be engine-verified"


@pytest.mark.asyncio
async def test_departing_move_still_held_on_book_turn():
    # The exemption is for the book move only: a different pick on a
    # book turn gets the usual one-shot hold and delegate round.
    provider = _RecordingScriptedProvider(rounds=[
        [ProviderChunk(kind="tool_use", tool_use_id="r0",     # departs -> held
                       tool_name="recommend_move", tool_input={"move": "d4"})],
        [ProviderChunk(kind="tool_use", tool_use_id="d0",     # comply: red-team
                       tool_name="delegate",
                       tool_input={"move": "d4", "question": "does it hold?"})],
        [ProviderChunk(kind="tool_use", tool_use_id="r1",     # resubmit -> accepted
                       tool_name="recommend_move", tool_input={"move": "d4"})],
        [ProviderChunk(kind="text", text="d4 on review.")],
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    verifier, searched = _recording_verifier()
    coord = AIAnalysisCoordinator(
        bus, provider, registry=_narrator_registry("delegate"),
        board_provider=(lambda: chess.Board()),
        recommend_verifier=verifier,
    )

    await coord.run(
        game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n",
        book_move_uci="e2e4", book_alternatives=("c2c4",),
    )
    events = await _drain_until_done(queue)

    assert len(_red_team_holds(events)) == 1
    recs = [e for e in events if e.kind == "ai_recommendation"]
    assert recs and recs[-1].payload.get("uci") == "d2d4"
    assert "alternatives" not in recs[-1].payload
    assert searched == ["d2d4"], "a departing pick still gets the verifier search"


@pytest.mark.asyncio
async def test_top_moves_does_not_satisfy_red_team():
    # Ranking candidates is not an adversarial check: an accept after only
    # top_moves is still held until a delegate verdict runs.
    provider = _RecordingScriptedProvider(rounds=[
        [ProviderChunk(kind="tool_use", tool_use_id="t0",     # rank candidates
                       tool_name="top_moves", tool_input={"moves": ["e4", "d4"]})],
        [ProviderChunk(kind="tool_use", tool_use_id="r0",     # accept -> held
                       tool_name="recommend_move", tool_input={"move": "e4"})],
        [ProviderChunk(kind="tool_use", tool_use_id="d0",     # comply: red-team
                       tool_name="delegate",
                       tool_input={"move": "e4", "question": "does it hold?"})],
        [ProviderChunk(kind="tool_use", tool_use_id="r1",     # resubmit -> accepted
                       tool_name="recommend_move", tool_input={"move": "e4"})],
        [ProviderChunk(kind="text", text="e4 holds up.")],    # conclusion
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = AIAnalysisCoordinator(
        bus, provider, registry=_narrator_registry("top_moves", "delegate"),
        board_provider=(lambda: chess.Board()),
        recommend_verifier=_echo_verifier,
    )

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    events = await _drain_until_done(queue)

    assert len(_red_team_holds(events)) == 1, (
        "top_moves alone should not satisfy the red-team hold"
    )
    recs = [e for e in events if e.kind == "ai_recommendation"]
    assert recs and recs[-1].payload.get("uci") == "e2e4"


@pytest.mark.asyncio
async def test_accept_without_delegate_registered_not_held():
    # No `delegate` in the registry (verifier-less config): the hold is off
    # and the first accept ships -- the pre-subagent behavior.
    provider = _RecordingScriptedProvider(rounds=[
        [ProviderChunk(kind="tool_use", tool_use_id="r0",
                       tool_name="recommend_move", tool_input={"move": "e4"})],
        [ProviderChunk(kind="text", text="e4 grabs the center.")],
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = AIAnalysisCoordinator(
        bus, provider, registry=_narrator_registry(),
        board_provider=(lambda: chess.Board()),
        recommend_verifier=_echo_verifier,
    )

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    events = await _drain_until_done(queue)

    assert not _red_team_holds(events)
    recs = [e for e in events if e.kind == "ai_recommendation"]
    assert recs and recs[-1].payload.get("uci") == "e2e4"


@pytest.mark.asyncio
async def test_accepted_recommend_drives_the_arrow():
    # The accepted recommend_move move is the one the arrow (ai_recommendation)
    # shows -- a single call, no second attempt needed.
    async def recommend(_input, *, cancel_token):
        board = chess.Board()
        return {"ok": True, "uci": board.parse_san(_input["move"]).uci()}

    reg = ToolRegistry()
    reg.register(
        ToolSpec(name="recommend_move", description="rec", input_schema={"type": "object"}),
        recommend,
    )
    bus = EventBus()
    queue = await bus.subscribe()
    coord = AIAnalysisCoordinator(
        bus, _RecordingScriptedProvider(rounds=[
            [ProviderChunk(
                kind="tool_use", tool_use_id="r0",
                tool_name="recommend_move", tool_input={"move": "Nf3"},
            )],
            [ProviderChunk(kind="text", text="Nf3 develops with tempo.")],
        ]),
        registry=reg, board_provider=(lambda: chess.Board()),
        recommend_verifier=_echo_verifier,
    )

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    events = await _drain_until_done(queue)

    recs = [e for e in events if e.kind == "ai_recommendation"]
    assert recs and recs[-1].payload.get("uci") == "g1f3"


@pytest.mark.asyncio
async def test_rejected_recommend_resolves_in_one_resubmit():
    # A rejected move names the stronger move; submitting THAT resolves the
    # turn in a single resubmit -- no open-ended probing of other moves.
    async def recommend(_input, *, cancel_token):
        board = chess.Board()
        uci = board.parse_san(_input["move"]).uci()
        if uci == "e2e4":
            return {"error": "recommendation_rejected",
                    "reason": "A stronger move is available: Nf3."}
        return {"ok": True, "uci": uci}

    reg = ToolRegistry()
    reg.register(
        ToolSpec(name="recommend_move", description="rec", input_schema={"type": "object"}),
        recommend,
    )
    bus = EventBus()
    queue = await bus.subscribe()
    coord = AIAnalysisCoordinator(
        bus, _RecordingScriptedProvider(rounds=[
            [ProviderChunk(                                    # r0: e4 -> rejected, names Nf3
                kind="tool_use", tool_use_id="r0",
                tool_name="recommend_move", tool_input={"move": "e4"},
            )],
            [ProviderChunk(                                    # r1 (nudged): submit Nf3 -> ok
                kind="tool_use", tool_use_id="r1",
                tool_name="recommend_move", tool_input={"move": "Nf3"},
            )],
            [ProviderChunk(kind="text", text="Nf3 it is.")],   # r2: conclusion
        ]),
        registry=reg, board_provider=(lambda: chess.Board()),
        recommend_verifier=_echo_verifier,
    )

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    events = await _drain_until_done(queue)

    recs = [e for e in events if e.kind == "ai_recommendation"]
    assert recs and recs[-1].payload.get("uci") == "g1f3"
    assert not events[-1].payload.get("no_recommendation")


@pytest.mark.asyncio
async def test_repeated_recommend_failures_force_new_idea_nudge():
    # Screenshot regression: the model guesses illegal moves one at a time
    # via recommend_move. After MAX_RECOMMEND_FAILURES (2) failures, the loop
    # injects a user nudge telling it to play out a new idea instead.

    async def recommend(_input, *, cancel_token):
        # First two attempts fail; the third (after the nudge) is accepted so
        # the turn ends cleanly.
        if _input["move"] in ("Nd7", "Ne7"):
            return {"error": "illegal_move", "detail": "illegal", "legal_moves": ["Nf3"]}
        return {"ok": True, "uci": chess.Board().parse_san(_input["move"]).uci()}

    reg = ToolRegistry()
    reg.register(
        ToolSpec(name="recommend_move", description="rec", input_schema={"type": "object"}),
        recommend,
    )
    provider = _RecordingScriptedProvider(rounds=[
        [ProviderChunk(kind="tool_use", tool_use_id="r0",     # failure 1
                       tool_name="recommend_move", tool_input={"move": "Nd7"})],
        [ProviderChunk(kind="tool_use", tool_use_id="r1",     # failure 2 -> nudge after
                       tool_name="recommend_move", tool_input={"move": "Ne7"})],
        [ProviderChunk(kind="tool_use", tool_use_id="r2",     # r2: nudged -> accepts Nf3
                       tool_name="recommend_move", tool_input={"move": "Nf3"})],
        [ProviderChunk(kind="text", text="Develops the knight.")],  # r3: conclusion, clean exit
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = AIAnalysisCoordinator(
        bus, provider, registry=reg, board_provider=(lambda: chess.Board()),
    )

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    await _drain_until_done(queue)

    # The nudge user message is in the history the r2 round was sent.
    r2_msgs = provider.calls[2]["messages"]
    assert any(
        m["role"] == "user" and m["content"] == _harness_text(_RECOMMEND_FAILURE_NUDGE)
        for m in r2_msgs
    ), "new-idea nudge should fire after 2 failed recommend_move calls"


@pytest.mark.asyncio
async def test_play_out_call_rearms_the_failure_nudge():
    # A single failure does NOT trip the nudge (cap is 2). The nudge stays
    # un-fired so long as the model never accumulates 2 failures in a row.

    async def recommend(_input, *, cancel_token):
        if _input["move"] in ("Nd7", "Ne7"):
            return {"error": "illegal_move", "detail": "illegal", "legal_moves": ["Nf3"]}
        return {"ok": True, "uci": chess.Board().parse_san(_input["move"]).uci()}

    async def play_out(_input, *, cancel_token):
        return {"idea": "Nf3", "move": "Nf3", "reply": "e5", "line": "1.Nf3 e5"}

    reg = ToolRegistry()
    reg.register(
        ToolSpec(name="recommend_move", description="rec", input_schema={"type": "object"}),
        recommend,
    )
    reg.register(
        ToolSpec(name="play_out", description="play", input_schema={"type": "object"}),
        play_out,
    )
    provider = _RecordingScriptedProvider(rounds=[
        [ProviderChunk(kind="tool_use", tool_use_id="r0",     # failure 1
                       tool_name="recommend_move", tool_input={"move": "Nd7"})],
        [ProviderChunk(kind="tool_use", tool_use_id="t0",     # play_out -> resets streak
                       tool_name="play_out", tool_input={"idea": "Nf3", "move": "Nf3"})],
        [ProviderChunk(kind="tool_use", tool_use_id="r1",     # failure 1 again (streak reset)
                       tool_name="recommend_move", tool_input={"move": "Ne7"})],
        [ProviderChunk(kind="tool_use", tool_use_id="r2",     # r3: accept, end the turn
                       tool_name="recommend_move", tool_input={"move": "Nf3"})],
        [ProviderChunk(kind="text", text="Develops the knight.")],  # r4: conclusion, clean exit
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = AIAnalysisCoordinator(
        bus, provider, registry=reg, board_provider=(lambda: chess.Board()),
    )

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    await _drain_until_done(queue)

    # play_out reset the streak, so the lone failure on each side of it
    # never reaches the cap -- the nudge never fired.
    all_user_content = [
        m.get("content")
        for c in provider.calls for m in c["messages"]
        if m.get("role") == "user"
    ]
    assert _harness_text(_RECOMMEND_FAILURE_NUDGE) not in all_user_content


@pytest.mark.asyncio
async def test_errored_play_out_does_not_rearm_the_failure_nudge():
    # Regression: an errored (malformed) play_out call must NOT reset the
    # recommend-failure streak -- else two real failures never trip the
    # nudge. The success tool below would reset if the short-circuit ran it.

    async def recommend(_input, *, cancel_token):
        if _input["move"] in ("Nd7", "Ne7"):
            return {"error": "illegal_move", "detail": "illegal", "legal_moves": ["Nf3"]}
        return {"ok": True, "uci": chess.Board().parse_san(_input["move"]).uci()}

    async def play_out(_input, *, cancel_token):
        return {"idea": "Nf3", "move": "Nf3", "reply": "e5", "line": "1.Nf3 e5"}

    reg = ToolRegistry()
    reg.register(
        ToolSpec(name="recommend_move", description="rec", input_schema={"type": "object"}),
        recommend,
    )
    reg.register(
        ToolSpec(name="play_out", description="play", input_schema={"type": "object"}),
        play_out,
    )
    provider = _RecordingScriptedProvider(rounds=[
        [ProviderChunk(kind="tool_use", tool_use_id="r0",     # failure 1
                       tool_name="recommend_move", tool_input={"move": "Nd7"})],
        [ProviderChunk(kind="tool_use", tool_use_id="t0",     # malformed play_out -> errored
                       tool_name="play_out", tool_input={},
                       tool_input_error="could not parse; raw='{}{...}'")],
        [ProviderChunk(kind="tool_use", tool_use_id="r1",     # failure 2 -> cap reached, nudge
                       tool_name="recommend_move", tool_input={"move": "Ne7"})],
        [ProviderChunk(kind="tool_use", tool_use_id="r2",     # accept after nudge, end turn
                       tool_name="recommend_move", tool_input={"move": "Nf3"})],
        [ProviderChunk(kind="text", text="Develops the knight.")],  # conclusion, clean exit
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = AIAnalysisCoordinator(
        bus, provider, registry=reg, board_provider=(lambda: chess.Board()),
    )

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    await _drain_until_done(queue)

    # The errored play_out didn't reset the streak, so failures 1 + 2 reach
    # the cap and the nudge fires.
    all_user_content = [
        m.get("content")
        for c in provider.calls for m in c["messages"]
        if m.get("role") == "user"
    ]
    assert _harness_text(_RECOMMEND_FAILURE_NUDGE) in all_user_content


def _last_user_content(call: dict):
    return next(
        m for m in reversed(call["messages"]) if m["role"] == "user"
    )["content"]


@pytest.mark.asyncio
async def test_verifier_concluding_without_search_gets_one_nudge():
    # The verifier must search the move before concluding. A verdict from
    # intuition draws exactly one search nudge, then it complies.
    provider = _RecordingScriptedProvider(rounds=[
        [_delegate_chunk("d1", "check e4")],                # narrator
        [ProviderChunk(kind="text", text="e4 looks fine.")],  # verifier: no search -> nudged
        [_search_chunk("v1")],                              # verifier: now searches
        [ProviderChunk(kind="text", text="Holds: e4 is sound.")],  # verifier: verdict
        [ProviderChunk(kind="text", text="done.")],         # narrator
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = _coordinator(bus, provider)

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    events = await _drain_until_done(queue)

    # The verifier's first round drew a nudge: the next verifier round's
    # last user message is the search nudge (not the delegated question).
    verifier_rounds = [
        c for c in provider.calls if _VERIFIER_PROMPT_MARKER in c["system"]
    ]
    assert _last_user_content(verifier_rounds[1]) == _harness_text(_VERIFIER_SEARCH_NUDGE)
    assert _delegate_output(events)["verdict"] == "Holds: e4 is sound."


@pytest.mark.asyncio
async def test_verifier_verdict_without_searching_the_move_is_dropped():
    # Live repro: the verifier checked squares but never searched the move
    # under test, then refuted it. One search nudge; a repeat unsearched
    # verdict is dropped, never passed on.
    refutation = "Refuted: e4 drops the pawn."
    provider = _RecordingScriptedProvider(rounds=[
        [_delegate_chunk("d1", "check e4")],                # narrator
        [ProviderChunk(                                     # verifier: non-search tool
            kind="tool_use", tool_use_id="v1",
            tool_name="piece_at", tool_input={"square": "e4"},
        )],
        [ProviderChunk(kind="text", text=refutation)],      # verifier: unsearched -> nudged
        [ProviderChunk(kind="text", text=refutation)],      # verifier: still unsearched -> dropped
        [ProviderChunk(kind="text", text="done.")],         # narrator
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = _coordinator(bus, provider)

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    events = await _drain_until_done(queue)

    assert _last_user_content(provider.calls[3]) == _harness_text(_VERIFIER_SEARCH_NUDGE)
    assert _delegate_output(events) == {
        "error": "verdict_withheld", "detail": _UNUSABLE_REPLY_DETAIL,
    }
    assert refutation not in str(provider.calls[-1]["messages"])
    assert len(provider.calls) == 5


@pytest.mark.asyncio
async def test_verifier_ranking_alone_does_not_count():
    # A top_moves ranking tests no reply against the aim: nudged once, and a
    # test_aim result clears the gate.
    provider = _RecordingScriptedProvider(rounds=[
        [_delegate_chunk("d1", "check e4")],                # narrator
        [ProviderChunk(                                     # verifier: ranking only
            kind="tool_use", tool_use_id="v1",
            tool_name="top_moves", tool_input={"moves": ["e4", "d4"]},
        )],
        [ProviderChunk(kind="text", text="Refuted: d4 is better.")],  # nudged
        [_search_chunk("v2")],                              # verifier: tests a reply
        [ProviderChunk(kind="text", text="Holds: e5 does not stop d4.")],
        [ProviderChunk(kind="text", text="done.")],         # narrator
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = _coordinator(bus, provider)

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    events = await _drain_until_done(queue)

    assert _last_user_content(provider.calls[3]) == _harness_text(_VERIFIER_SEARCH_NUDGE)
    assert _delegate_output(events)["verdict"] == "Holds: e5 does not stop d4."


@pytest.mark.asyncio
async def test_verifier_refutation_backed_by_test_aim_reaches_the_narrator():
    # End to end: the sub-run's refuting test_aim backs the verdict, and the
    # delegate result carries the refuting line for the narrator to narrate.
    provider = _verifier_rounds_then_narrator(
        "Refuted: 1...d5 2.exd5 Qxd5 and d4 never comes.", reply="d5",
    )
    bus = EventBus()
    queue = await bus.subscribe()
    coord = _coordinator(bus, provider)

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    events = await _drain_until_done(queue)

    assert _delegate_output(events) == {
        "move_uci": "e2e4",
        "verdict": "Refuted: 1...d5 2.exd5 Qxd5 and d4 never comes.",
        "refutation": _REFUTING_LINE,
    }
    assert coord.active_aim() is None


@pytest.mark.asyncio
async def test_verifier_refutation_without_a_refuting_test_aim_is_withheld():
    # The sub-run's only test_aim left the aim standing: a "refuted" verdict
    # has nothing under it.
    provider = _verifier_rounds_then_narrator("Refuted: e4 drops the pawn.")
    bus = EventBus()
    queue = await bus.subscribe()
    coord = _coordinator(bus, provider)

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    events = await _drain_until_done(queue)

    assert _delegate_output(events) == {
        "error": "verdict_withheld", "detail": _UNCONFIRMED_REFUTATION_DETAIL,
        MOVE_SURVIVED_KEY: True,
    }


@pytest.mark.asyncio
async def test_verifier_test_aim_reads_the_delegated_move_and_aim():
    # test_aim learns what it attacks from the coordinator, only while the
    # delegate's sub-run is in flight.
    seen = []

    async def test_aim(input_, *, cancel_token):
        aim = coord.active_aim()
        seen.append((aim.move.uci(), aim.aim))
        return {"reply": input_["reply"], "sound": True, "refuted": False, "line": _HOLDING_LINE}

    provider = _verifier_rounds_then_narrator("Holds: e5 does not stop d4.")
    bus = EventBus()
    queue = await bus.subscribe()
    coord = _coordinator(bus, provider)
    coord._verifier_registry = ToolRegistry()
    coord._verifier_registry.register(
        ToolSpec(name="test_aim", description="test_aim", input_schema={"type": "object"}),
        test_aim,
    )

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    await _drain_until_done(queue)

    assert seen == [("e2e4", "d4")]
    assert coord.active_aim() is None


def _verdict_runner(
    verdict: str, *, lines: tuple[str, ...] = (), refutations: tuple[str, ...] = (),
):
    async def runner(_question, _move, _aim):
        return VerifierResult(verdict, lines=lines, refutations=refutations)
    return runner


async def _delegate_e4(runner) -> dict:
    board = chess.Board()
    delegate = make_delegate_tool(runner, board_provider=(lambda: board))
    return await delegate(
        {"move": "e4", "aim": "d4", "question": "sound?"}, cancel_token=CancelToken(),
    )


@pytest.mark.asyncio
async def test_delegate_withholds_verdict_that_calls_the_move_illegal():
    # Live repro: "Refuted -- the move is illegal (target square e6 is
    # occupied)" about a legal move. The narrator must never see it.
    out = await _delegate_e4(_verdict_runner("Refuted: the move is illegal."))
    assert out == {"error": "verdict_withheld", "detail": _FALSE_FACT_DETAIL}


@pytest.mark.asyncio
async def test_delegate_withholds_refutation_no_test_aim_backs():
    out = await _delegate_e4(_verdict_runner(
        "Refuted: e4 drops the pawn.", lines=(_HOLDING_LINE,),
    ))
    assert out == {
        "error": "verdict_withheld", "detail": _UNCONFIRMED_REFUTATION_DETAIL,
        MOVE_SURVIVED_KEY: True,
    }


@pytest.mark.asyncio
async def test_delegate_passes_a_backed_refutation_with_its_line():
    out = await _delegate_e4(_verdict_runner(
        "Refuted: e4 drops the pawn.",
        lines=(_REFUTING_LINE,), refutations=(_REFUTING_LINE,),
    ))
    assert out == {
        "move_uci": "e2e4", "verdict": "Refuted: e4 drops the pawn.",
        "refutation": _REFUTING_LINE,
    }


@pytest.mark.asyncio
async def test_delegate_holds_verdict_needs_no_refutation():
    out = await _delegate_e4(_verdict_runner("Holds: nothing cracks e4."))
    assert out == {"move_uci": "e2e4", "verdict": "Holds: nothing cracks e4."}


@pytest.mark.asyncio
async def test_delegate_board_check_exempts_moves_of_replayed_lines():
    # Qxd5 is illegal on both boards around the move, so a verdict naming it
    # bare is a misstatement -- unless a test_aim line replayed it.
    verdict = "Refuted: d5 then exd5 and Qxd5 hits the knight."
    withheld = await _delegate_e4(_verdict_runner(verdict, refutations=(_REFUTING_LINE,)))
    assert withheld == {"error": "verdict_withheld", "detail": _FALSE_FACT_DETAIL}
    passed = await _delegate_e4(_verdict_runner(
        verdict, lines=(_REFUTING_LINE,), refutations=(_REFUTING_LINE,),
    ))
    assert passed["verdict"] == verdict


def _verifier_rounds_then_narrator(
    *verifier_texts: str, reply: str = "e5",
) -> _RecordingScriptedProvider:
    """Narrator delegates, verifier tests `reply` then replies with each
    of `verifier_texts` in turn, narrator concludes."""
    return _RecordingScriptedProvider(rounds=[
        [_delegate_chunk("d1", "check e4")],                # narrator
        [_search_chunk("v1", reply)],                       # verifier: test_aim
        *[[ProviderChunk(kind="text", text=t)] for t in verifier_texts],
        [ProviderChunk(kind="text", text="done.")],         # narrator
    ])


def _delegate_output(events) -> dict:
    return next(
        e.payload["output"] for e in events
        if e.kind == "ai_tool_call_complete" and e.payload.get("tool_use_id") == "d1"
    )


@pytest.mark.asyncio
async def test_verifier_non_verdict_nudged_once_then_complies():
    # A question instead of a verdict draws one verdict nudge; the compliant
    # reply is the verdict the narrator gets.
    provider = _verifier_rounds_then_narrator(
        "Would you like me to check d5 as well?",
        "Refuted: d5 wins a pawn.",
        reply="d5",
    )
    bus = EventBus()
    queue = await bus.subscribe()
    coord = _coordinator(bus, provider)

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    events = await _drain_until_done(queue)

    assert _delegate_output(events)["verdict"] == "Refuted: d5 wins a pawn."
    assert len(provider.calls) == 5


@pytest.mark.parametrize("wrapped", [
    "*Refuted*: d5 wins a pawn.",
    "_Holds_ -- nothing cracks it.",
    "# Refuted: d5 wins a pawn.",
    "> Holds: nothing cracks it.",
    '"Refuted": d5 wins a pawn.',
])
def test_verdict_lead_accepts_markdown_wrappers(wrapped):
    # Wrappers the stream's markdown strip leaves must not drop a real verdict.
    assert _VERDICT_LEAD_RE.match(wrapped)


def test_verdict_lead_rejects_non_verdicts():
    assert not _VERDICT_LEAD_RE.match("Should I also look at d5?")
    assert not _VERDICT_LEAD_RE.match("It holds.")


@pytest.mark.asyncio
async def test_verifier_repeated_non_verdict_is_dropped():
    # A second non-verdict is never passed on: the narrator gets verdict_withheld,
    # and the question text reaches neither the narrator nor the UI.
    question = "Should I also look at d5?"
    provider = _verifier_rounds_then_narrator(question, question)
    bus = EventBus()
    queue = await bus.subscribe()
    coord = _coordinator(bus, provider)

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    events = await _drain_until_done(queue)

    assert _delegate_output(events)["error"] == "verdict_withheld"
    assert question not in str(provider.calls[-1]["messages"])
    assert len(provider.calls) == 5


@pytest.mark.asyncio
async def test_delegate_blank_question_returns_error_without_subrun():
    # A blank question is rejected by the delegate tool before any verifier
    # sub-run; the narrator gets a structured error tool_result.
    provider = _RecordingScriptedProvider(rounds=[
        [_delegate_chunk("d1", "   ")],                     # narrator: blank question
        [ProviderChunk(kind="text", text="never mind.")],  # narrator: recovers
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = _coordinator(bus, provider)

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    await _drain_until_done(queue)

    # No verifier sub-run happened (only the two narrator rounds).
    assert all(_VERIFIER_PROMPT_MARKER not in c["system"] for c in provider.calls)
    # The delegate tool_result carries the structured error.
    tool_result = next(
        b
        for c in provider.calls
        for m in c["messages"] if m["role"] == "user" and isinstance(m["content"], list)
        for b in m["content"] if isinstance(b, dict) and b.get("type") == "tool_result"
    )
    assert "invalid_input" in tool_result["content"]


@pytest.mark.asyncio
async def test_two_delegates_each_get_their_own_parent_id():
    # _active_delegate_id is mutable coordinator state; a second delegate
    # must stamp its verifier's events with its OWN id, no stale leakage.
    provider = _RecordingScriptedProvider(rounds=[
        [_delegate_chunk("dA", "check e4")],               # narrator: delegate A
        [_search_chunk("vA")],                             # verifier A: search
        [ProviderChunk(kind="text", text="Holds: e4 sound.")],  # verifier A: verdict
        [_delegate_chunk("dB", "check d4", move="d4", aim="e4")],    # narrator: delegate B
        [_search_chunk("vB")],                             # verifier B: search
        [ProviderChunk(kind="text", text="Holds: d4 sound.")],  # verifier B: verdict
        [ProviderChunk(kind="text", text="done.")],        # narrator
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = _coordinator(bus, provider)

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    events = await _drain_until_done(queue)

    parents = {
        e.payload.get("tool_use_id"): e.payload.get("parent_tool_use_id")
        for e in events
        if e.kind == "ai_tool_call" and e.payload.get("name") == "test_aim"
    }
    assert parents == {"vA": "dA", "vB": "dB"}


@pytest.mark.asyncio
async def test_silent_round_after_prose_ends_turn_without_renudging():
    # Completeness nudge ends the turn on a silent round rather than
    # re-nudging it (nudging an empty round would build an invalid
    # empty-assistant message, and a silent model won't comply). The model
    # produced prose first (so it's no_recommendation, not no_response),
    # then went silent without ever attempting recommend_move.
    reg = ToolRegistry()
    reg.register(
        ToolSpec(name="recommend_move", description="rec", input_schema={"type": "object"}),
        _noop_tool,
    )
    provider = _RecordingScriptedProvider(rounds=[
        [ProviderChunk(kind="text", text="The center is contested.")],  # r0: prose -> nudge #1
        [],                                                # r1: silent -> end turn
        [ProviderChunk(kind="text", text="should never run.")],  # guard vs looping
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = AIAnalysisCoordinator(
        bus, provider, registry=reg, board_provider=(lambda: None),
    )

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    events = await _drain_until_done(queue)

    # r0 prose -> nudge #1 -> r1 silent: the empty round ends the turn (no
    # re-nudge, no loop). Exactly 2 rounds; flagged no_recommendation. The
    # silent round still counts: the client sees no event for it.
    assert len(provider.calls) == 2
    done = events[-1]
    assert done.payload.get("no_recommendation") is True
    assert done.payload.get("rounds") == 2


@pytest.mark.asyncio
async def test_round_after_completeness_nudge_forces_tool_call():
    # A prose-only exit without recommend_move draws the completeness nudge;
    # the next round must call a tool (so it can't answer in prose again),
    # keeping the narrator's thinking setting (providers own any thinking
    # constraint). The round after that is back to auto.
    reg = ToolRegistry()
    reg.register(
        ToolSpec(name="recommend_move", description="rec", input_schema={"type": "object"}),
        _noop_tool,
    )
    provider = _RecordingScriptedProvider(rounds=[
        [ProviderChunk(kind="text", text="The center is contested.")],  # r0: prose -> nudge
        [ProviderChunk(                                                 # r1: forced
            kind="tool_use", tool_use_id="r1",
            tool_name="recommend_move", tool_input={"move": "e4"},
        )],
        [ProviderChunk(kind="text", text="e4 claims the center.")],     # r2: auto
        [],
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = AIAnalysisCoordinator(
        bus, provider, registry=reg, board_provider=(lambda: None),
    )

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    await _drain_until_done(queue)

    flags = [(c["thinking"], c["force_tool_call"]) for c in provider.calls]
    assert flags[:3] == [
        (None, False),   # r0: auto
        (None, True),    # r1: forced after the nudge, thinking unchanged
        (None, False),   # r2: back to auto
    ]


@pytest.mark.asyncio
async def test_silent_round_after_rejected_attempt_draws_one_forced_renudge():
    # The live miss (qwen3.5:9b): nudged, the model attempted recommend_move
    # (rejected), then went silent -- which ended the turn with no move. A
    # silent round after a fresh attempt gets one more forced nudge; a second
    # silent round still ends the turn (no loop).
    async def recommend(_input, *, cancel_token):
        return {"error": "recommendation_rejected", "reason": "Engine prefers Nf3."}

    reg = ToolRegistry()
    reg.register(
        ToolSpec(name="recommend_move", description="rec", input_schema={"type": "object"}),
        recommend,
    )
    provider = _RecordingScriptedProvider(rounds=[
        [ProviderChunk(kind="text", text="The center is contested.")],  # r0: prose -> nudge
        [ProviderChunk(                                                 # r1: forced attempt
            kind="tool_use", tool_use_id="a1",
            tool_name="recommend_move", tool_input={"move": "e4"},
        )],
        [],                                                             # r2: silent -> re-nudge
        [ProviderChunk(                                                 # r3: forced attempt
            kind="tool_use", tool_use_id="a2",
            tool_name="recommend_move", tool_input={"move": "d4"},
        )],
        [],                                                             # r4: silent -> end
        [ProviderChunk(kind="text", text="Should never run.")],
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = AIAnalysisCoordinator(
        bus, provider, registry=reg, board_provider=(lambda: None),
    )

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    events = await _drain_until_done(queue)

    assert len(provider.calls) == 5
    assert provider.calls[3]["force_tool_call"] is True
    assert events[-1].payload.get("no_recommendation") is True


@pytest.mark.asyncio
async def test_whitespace_only_turn_flags_no_response_not_no_recommendation():
    # A turn whose only text is whitespace produced no real answer: it must
    # read as no_response, not no_recommendation (text_published gates on a
    # non-whitespace char, matching _round_produced_output's strip).
    reg = ToolRegistry()
    reg.register(
        ToolSpec(name="recommend_move", description="rec", input_schema={"type": "object"}),
        _noop_tool,
    )
    provider = _RecordingScriptedProvider(rounds=[
        [ProviderChunk(kind="text", text="   \n  ")],  # whitespace only -> silent
        [ProviderChunk(kind="text", text="should never run.")],  # guard vs loop
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = AIAnalysisCoordinator(
        bus, provider, registry=reg, board_provider=(lambda: None),
    )

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    events = await _drain_until_done(queue)

    assert len(provider.calls) == 1
    done = events[-1]
    assert done.payload.get("no_response") is True
    assert not done.payload.get("no_recommendation")


def test_empty_round_assistant_message_uses_placeholder():
    # An otherwise-empty assistant turn (e.g. the post-recommend nudge
    # firing on a silent round) must carry a non-empty content block so the
    # wire stays valid -- Anthropic rejects empty assistant content.
    msg = _assistant_message([ProviderChunk(kind="text", text="   ")])
    assert msg["role"] == "assistant"
    assert msg["content"] == [{"type": "text", "text": _EMPTY_TURN_PLACEHOLDER}]
    # A real text chunk is preserved verbatim (no placeholder).
    msg2 = _assistant_message([ProviderChunk(kind="text", text="real prose")])
    assert msg2["content"] == [{"type": "text", "text": "real prose"}]


def test_thinking_is_not_fed_back_into_assistant_message():
    # Thinking must NOT round-trip: we lack the signature Anthropic needs
    # on a returned thinking block, and reasoning-as-text is wrong shape.
    # Thinking alongside real text: only the text survives.
    msg = _assistant_message([
        ProviderChunk(kind="thinking", text="let me reason about this"),
        ProviderChunk(kind="text", text="the conclusion"),
    ])
    assert msg["content"] == [{"type": "text", "text": "the conclusion"}]
    # Thinking-only round has no fed-back content -> placeholder.
    msg2 = _assistant_message([ProviderChunk(kind="thinking", text="thinking only")])
    assert msg2["content"] == [{"type": "text", "text": _EMPTY_TURN_PLACEHOLDER}]
    # Thinking before a tool_use: thinking dropped, tool_use survives.
    msg3 = _assistant_message([
        ProviderChunk(kind="thinking", text="hmm"),
        ProviderChunk(kind="tool_use", tool_use_id="t1", tool_name="analyze",
                      tool_input={"fen": "startpos"}),
    ])
    assert msg3["content"] == [
        {"type": "tool_use", "id": "t1", "name": "analyze", "input": {"fen": "startpos"}},
    ]


def test_provider_output_rides_on_assistant_message_uninterpreted():
    msg = _assistant_message([
        ProviderChunk(kind="text", text="prose"),
        ProviderChunk(kind="provider_output", provider_output="opaque"),
    ])
    assert msg == {
        "role": "assistant",
        "content": [{"type": "text", "text": "prose"}],
        PROVIDER_OUTPUT_KEY: "opaque",
    }
    # Absent unless the provider emitted one.
    assert PROVIDER_OUTPUT_KEY not in _assistant_message([ProviderChunk(kind="text", text="x")])


def test_tool_signature_copied_onto_tool_use_block():
    # A tool_use chunk carrying a provider signature (Gemini's
    # thought_signature) must land on the assistant block so the provider
    # can echo it back next round; absence leaves the block untouched.
    msg = _assistant_message([
        ProviderChunk(kind="tool_use", tool_use_id="t1", tool_name="analyze",
                      tool_input={"fen": "startpos"}, tool_signature="SIG_xyz"),
    ])
    assert msg["content"] == [{
        "type": "tool_use", "id": "t1", "name": "analyze",
        "input": {"fen": "startpos"}, TOOL_SIGNATURE_KEY: "SIG_xyz",
    }]
    # No signature -> no key (Anthropic/Ollama tool calls stay clean).
    msg2 = _assistant_message([
        ProviderChunk(kind="tool_use", tool_use_id="t2", tool_name="analyze",
                      tool_input={}),
    ])
    assert TOOL_SIGNATURE_KEY not in msg2["content"][0]


@pytest.mark.asyncio
async def test_verifier_unsound_reply_does_not_count_as_tested():
    # An unsound reply tests nothing: a "holds" after it alone is nudged once,
    # then dropped -- never a verdict on an untested aim.
    provider = _verifier_rounds_then_narrator(
        "Holds: a6 does not stop d4.", "Holds: a6 does not stop d4.", reply="a6",
    )
    bus = EventBus()
    queue = await bus.subscribe()
    coord = _coordinator(bus, provider)

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    events = await _drain_until_done(queue)

    assert _last_user_content(provider.calls[3]) == _harness_text(_VERIFIER_SEARCH_NUDGE)
    assert _delegate_output(events) == {
        "error": "verdict_withheld", "detail": _UNUSABLE_REPLY_DETAIL,
    }


@pytest.mark.asyncio
async def test_delegate_keeps_checking_an_unnumbered_square_named_in_a_line():
    # "d4" in a replayed line is a pawn push; unnumbered in the verdict it
    # may be a square claim, and a false one is still withheld.
    lines = ("1.e4 d5 2.exd5 Qxd5 3.d4",)
    false_claim = await _delegate_e4(_verdict_runner(
        "Refuted: the knight on d4 is lost.", lines=lines, refutations=lines,
    ))
    assert false_claim == {"error": "verdict_withheld", "detail": _FALSE_FACT_DETAIL}
    numbered = await _delegate_e4(_verdict_runner(
        "Refuted: after 3.d4 the queen recentralizes.", lines=lines, refutations=lines,
    ))
    assert numbered["verdict"].startswith("Refuted")


@pytest.mark.asyncio
async def test_delegate_withholds_holds_past_a_refuting_test_aim():
    # One refutation settles the verdict: "holds" after it is false, but the
    # refuting line still reaches the narrator.
    out = await _delegate_e4(_verdict_runner(
        "Holds: e4 is fine.", lines=(_REFUTING_LINE,), refutations=(_REFUTING_LINE,),
    ))
    assert out == {
        "error": "verdict_withheld", "detail": _IGNORED_REFUTATION_DETAIL,
        "refutation": _REFUTING_LINE,
    }


@pytest.mark.asyncio
async def test_verifier_untested_reply_does_not_count_as_tested():
    # A line that ended before the aim could be judged tests nothing either.
    provider = _verifier_rounds_then_narrator(
        "Holds: h6 does not stop d4.", "Holds: h6 does not stop d4.", reply="h6",
    )
    bus = EventBus()
    queue = await bus.subscribe()
    coord = _coordinator(bus, provider)

    await coord.run(game_id="g", mode="coach", position_data=_TURN_CONTEXT + "\n")
    events = await _drain_until_done(queue)

    assert _last_user_content(provider.calls[3]) == _harness_text(_VERIFIER_SEARCH_NUDGE)
    assert _delegate_output(events) == {
        "error": "verdict_withheld", "detail": _UNUSABLE_REPLY_DETAIL,
    }


def test_verdict_naming_the_aim_is_not_a_board_claim():
    # the aim is a later move in a line: calling it unplayable is no claim
    # about the live board, while another false move still is
    board = chess.Board("r4rk1/pp3p1p/4p1p1/2P3P1/1q2BP2/4Q3/2P5/2KR3R w - - 0 24")
    after = board.copy()
    after.push_san("Rxh7")
    verdict = "refuted. 24.Rxh7 Kxh7 25.Rh1+ Kg7 26.Bxg6 f6 leaves the aim Qh6+ unplayable."
    assert not has_position_flags(_without_line_moves(verdict, [], "Qh6+"), board, after)
    assert has_position_flags(_without_line_moves("holds: Qd8 wins.", [], "Qh6+"), board, after)


@pytest.mark.parametrize("aim, error", [
    ("e4", "aim_is_move"), ("1.e4", "aim_is_move"), ("e2e4", "aim_is_move"),
    ("Nf3+", "aim_failed"), ("g1f3", "aim_failed"), ("Nf6", "aim_is_reply"),
])
@pytest.mark.asyncio
async def test_delegate_rejects_an_aim_that_tests_nothing(aim, error):
    # the move itself, an opponent's move, or a step play_out saw fail in
    # the move's line; the error names the aims its line kept
    async def never(_question, _move, _aim):
        raise AssertionError("runner must not run on a useless aim")

    board = chess.Board()
    record = PlayOutRecord()
    e4 = board.parse_san("e4")
    record.note_step(e4, "Nf3", "g1f3", held=False)
    record.note_step(e4, "Bc4", "f1c4", held=True)
    delegate = make_delegate_tool(never, board_provider=(lambda: board), play_out_record=record)
    out = await delegate(
        {"move": "e4", "aim": aim, "question": "sound?"}, cancel_token=CancelToken(),
    )
    assert out["error"] == error
    assert "Bc4" in out["detail"] and "Nf3" not in out["detail"].split(";")[-1]


@pytest.mark.parametrize("refuted", [True, False])
@pytest.mark.asyncio
async def test_recommend_beside_an_unread_refutation_is_held(refuted):
    # a pick sent in the same round as its red-team has not read the
    # verdict: fine when the aim held, held once when it was refuted
    async def delegate(_input, *, cancel_token):
        out = {"move_uci": "e2e4", "verdict": "refuted." if refuted else "holds."}
        return {**out, REFUTATION_KEY: "1.e4 e5"} if refuted else out

    reg = ToolRegistry()
    for name, fn in (("recommend_move", _stub_recommend), ("delegate", delegate)):
        reg.register(ToolSpec(name=name, description=name, input_schema={"type": "object"}), fn)

    def pick(tool_use_id):
        return ProviderChunk(kind="tool_use", tool_use_id=tool_use_id,
                             tool_name="recommend_move", tool_input={"move": "e4"})

    provider = _RecordingScriptedProvider(rounds=[
        [_delegate_chunk("d0", "does it hold?"), pick("r0")],
        [pick("r1")] if refuted else [ProviderChunk(kind="text", text="e4 it is.")],
        [ProviderChunk(kind="text", text="e4 it is.")],
    ])
    bus = EventBus()
    queue = await bus.subscribe()
    coord = AIAnalysisCoordinator(
        bus, provider, registry=reg, board_provider=(lambda: chess.Board()),
        recommend_verifier=_echo_verifier,
    )

    await coord.run(game_id="g", mode="commentator", position_data=_TURN_CONTEXT + "\n")
    events = await _drain_until_done(queue)

    held = [
        e.payload["tool_use_id"] for e in events
        if e.kind == "ai_tool_call_failed" and e.payload.get("error") == "verdict_unread"
    ]
    assert held == (["r0"] if refuted else [])
    recs = [e for e in events if e.kind == "ai_recommendation"]
    assert recs and recs[-1].payload.get("uci") == "e2e4"


@pytest.mark.asyncio
async def test_delegate_waits_for_the_engines_move_to_be_played_out():
    # the engine prefers d4: red-teaming e4 first is wasted, since its pick
    # would be rejected for d4 anyway
    ran = []

    async def runner(_question, move, _aim):
        ran.append(move.uci())
        return VerifierResult(verdict="holds.")

    board = chess.Board()
    record = PlayOutRecord()
    record.engine_best = board.parse_san("d4")
    delegate = make_delegate_tool(runner, board_provider=(lambda: board), play_out_record=record)

    def ask(move):
        return delegate({"move": move, "aim": "Nf3", "question": "q"}, cancel_token=CancelToken())

    out = await ask("e4")
    assert out["error"] == "stronger_untried" and "d4" in out["detail"]
    assert not ran
    await ask("d4")
    record.note_survivor(board.parse_san("d4"))
    await ask("e4")
    assert ran == ["d2d4", "e2e4"]


@pytest.mark.asyncio
async def test_delegate_repeat_returns_the_first_answer():
    # a red-team is an AI run of its own: the same move and aim asked
    # again, however worded, gets the answer it already got
    ran = []

    async def runner(_question, move, aim):
        ran.append((move.uci(), aim))
        return VerifierResult(verdict="")

    board = chess.Board()
    delegate = make_delegate_tool(
        runner, board_provider=(lambda: board), play_out_record=PlayOutRecord(),
    )
    first = await delegate({"move": "e4", "aim": "d4", "question": "a?"}, cancel_token=CancelToken())
    again = await delegate({"move": "e2e4", "aim": "2.d4", "question": "b?"}, cancel_token=CancelToken())
    assert again == first and ran == [("e2e4", "d4")]


@pytest.mark.parametrize("aim", ["f3", "Nf3", "g1f3"])
@pytest.mark.asyncio
async def test_delegate_aim_on_the_moves_own_square_is_the_move(aim):
    # 'f3' for Nf3 names where the move lands: it tests nothing
    async def never(_question, _move, _aim):
        raise AssertionError("runner must not run on the move itself")

    delegate = make_delegate_tool(never, board_provider=(lambda: chess.Board()))
    out = await delegate({"move": "Nf3", "aim": aim, "question": "q"}, cancel_token=CancelToken())
    assert out["error"] == "aim_is_move"
