"""`play_out` tool: the narrator plays an idea out one move at a time.

Pins the contract the skin-in-the-game design rests on
(docs/ai-analysis-skin-in-the-game.md, item 2-3):

- each step answers with the engine's best reply and the step's eval drop,
  never the engine's best for the model's own side,
- one line per idea, continued by the same label; a new idea starts from the
  live position,
- a step that drops the mover's eval past PLAY_OUT_MARGIN_CP fails and is not
  kept; its first move is tried, not played out,
- a mating move ends the line; the record ranks first moves by eval after,
- a search of the live position (the board shows its arrow) is reported as
  a progress step first, so the panel names the move the arrow shows.

Searches come from a scripted _run_one_search (side-to-move POV), so the
real SearchCache and step logic run without an engine. The drop is measured
from the position's own search here; the yardstick from the engine's two
best moves has its own tests (test_play_out_yardstick.py).
"""
from __future__ import annotations

import chess
import pytest

from sturddle_view.events import EVT_ENGINE_SEARCH_START, EventBus
from sturddle_view.llm.cancel import CancelToken
from sturddle_view.llm.tool_progress import reporting_progress
from sturddle_view.play import tools_engine
from sturddle_view.play.tools_engine import (
    MAX_IDEAS,
    PLAY_OUT_MARGIN_CP,
    PLAY_OUT_MAX_MOVES,
    SACRIFICE_HOLDS_NOTE,
    PlayOutRecord,
    make_play_out_tool,
)
from sturddle_view.play.playbook import Situation
from sturddle_view.play.playbook_tags import (
    MARGIN_BETTER,
    MARGIN_EVEN,
    PHASE_MIDDLEGAME,
    SOURCE_EVAL,
)
from sturddle_view.play.sacrifices import PATTERN_GREEK_GIFT

from .scripted_search import epd_after, scripted_search

pytestmark = pytest.mark.usefixtures("root_yardstick")


# Start: White +30. After 1.e4 the engine answers ...e5 (White +25: a 5cp
# drop); after 1.f3 it answers ...e5 too, but White is at -100 (a 130cp
# drop). The start search's own best (d4) must never reach the model.
_SCRIPT = {
    (epd_after(), None): (30, ["d2d4", "d7d5"]),
    (epd_after("e4"), None): (-25, ["e7e5", "g1f3"]),
    (epd_after("e4", "e5"), None): (28, ["d2d4"]),
    (epd_after("e4", "e5", "Nf3"), None): (-20, ["b8c6"]),
    (epd_after("f3"), None): (100, ["e7e5"]),
    (epd_after("d4"), None): (-30, ["d7d5"]),
}


def _tool(
    monkeypatch, board: chess.Board, record: PlayOutRecord, script=_SCRIPT, calls=None,
    **kw,
):
    calls = [] if calls is None else calls
    monkeypatch.setattr(tools_engine, "_run_one_search", scripted_search(script, calls))
    bus = EventBus()
    tool = make_play_out_tool(
        lambda: None, bus=bus, board_provider=lambda: board, record=record, **kw,
    )
    return tool, bus


async def _step(tool, idea: str, move: str) -> dict:
    return await tool({"idea": idea, "move": move}, cancel_token=CancelToken())


@pytest.mark.asyncio
async def test_first_step_returns_the_reply_and_the_drop(monkeypatch):
    record = PlayOutRecord()
    tool, _bus = _tool(monkeypatch, chess.Board(), record)
    out = await _step(tool, "e4, aim d4", "e4")
    after = chess.Board()
    for san in ("e4", "e5"):
        after.push_san(san)
    assert out == {
        "idea": "e4, aim d4", "move": "e4", "reply": "e5", "line": "1.e4 e5",
        "eval_before": {"score_cp": 30, "score_pawns": 0.3, "score_text": "+0.30"},
        "eval_after": {"score_cp": 25, "score_pawns": 0.25, "score_text": "+0.25"},
        "engine_best": "d4", "drop_cp": 5, "fen": after.fen(),
    }
    assert record.played_out(chess.Move.from_uci("e2e4"))


@pytest.mark.asyncio
async def test_same_idea_continues_its_line(monkeypatch):
    record = PlayOutRecord()
    tool, _bus = _tool(monkeypatch, chess.Board(), record)
    await _step(tool, "e4, aim d4", "e4")
    # The label matches case- and space-insensitively.
    out = await _step(tool, "E4,  aim d4", "Nf3")
    assert out["line"] == "1.e4 e5 2.Nf3 Nc6"
    assert out["reply"] == "Nc6"
    assert out["drop_cp"] == 28 - 20
    # Only first moves count as played out.
    assert not record.played_out(chess.Move.from_uci("g1f3"))


@pytest.mark.asyncio
async def test_new_idea_starts_from_the_live_position(monkeypatch):
    record = PlayOutRecord()
    tool, _bus = _tool(monkeypatch, chess.Board(), record)
    await _step(tool, "e4, aim d4", "e4")
    out = await _step(tool, "d4 first", "d4")
    assert out["line"] == "1.d4 d5"
    assert record.played_out(chess.Move.from_uci("d2d4"))


@pytest.mark.asyncio
async def test_failed_step_is_not_kept_and_only_tried(monkeypatch):
    record = PlayOutRecord()
    board = chess.Board()
    tool, _bus = _tool(monkeypatch, board, record)
    out = await _step(tool, "f3 idea", "f3")
    assert out["failed"] is True
    assert out["drop_cp"] == 130 > PLAY_OUT_MARGIN_CP
    assert "Replace f3" in out["reason"]
    # The refutation shows, but the line stays at the live position.
    assert out["line"] == "1.f3 e5"
    assert out["fen"] == board.fen()
    assert record.tried(chess.Move.from_uci("f2f3"))
    assert not record.played_out(chess.Move.from_uci("f2f3"))
    # The next move of that idea is again a first move from the start.
    retry = await _step(tool, "f3 idea", "e4")
    assert retry["line"] == "1.e4 e5"


@pytest.mark.asyncio
async def test_result_never_carries_the_engines_move_for_the_mover(monkeypatch):
    # The start search's pv (d4 d5) is the engine's own choice for the
    # mover: neither its moves nor a bestmove/pv field reach the model.
    tool, _bus = _tool(monkeypatch, chess.Board(), PlayOutRecord())
    out = await _step(tool, "e4, aim d4", "e4")
    assert not {"pv", "bestmove"} & set(out)
    assert "d4" not in out["line"] and "d5" not in out["line"]


@pytest.mark.asyncio
async def test_each_step_starts_a_fresh_search_panel(monkeypatch):
    tool, bus = _tool(monkeypatch, chess.Board(), PlayOutRecord())
    queue = await bus.subscribe()
    await _step(tool, "e4, aim d4", "e4")
    kinds = []
    while not queue.empty():
        kinds.append(queue.get_nowait().kind)
    assert kinds.count(EVT_ENGINE_SEARCH_START) == 1


@pytest.mark.asyncio
async def test_live_position_search_is_reported_before_it_runs(monkeypatch):
    # The live-position search paints the engine's best (d4) on the board
    # under a "Playing out e4" row: a step row must name it first. A later
    # step searches off the board's position, which paints nothing.
    log: list = []
    tool, _bus = _tool(monkeypatch, chess.Board(), PlayOutRecord(), calls=log)

    async def progress(name, input_):
        log.append((name, input_))

        async def finish(output):
            log.append(("done", name, output))

        return finish

    with reporting_progress(progress):
        await _step(tool, "e4, aim d4", "e4")
        first = len(log)
        await _step(tool, "e4, aim d4", "Nf3")

    best = tools_engine.PROGRESS_ENGINE_BEST
    # e4 is quiet: searched past the play-out depth
    depth = min(
        tools_engine.PLAY_OUT_DEPTH + tools_engine.QUIET_EXTRA_DEPTH, tools_engine.MAX_DEPTH,
    )
    assert log[:first] == [
        (best, {"depth": depth}),
        (epd_after(), None),
        ("done", best, {"san": "d4", "score_text": "+0.30", "depth": depth}),
        (epd_after("e4"), None),
    ]
    assert best not in [entry[0] for entry in log[first:]]


@pytest.mark.asyncio
async def test_illegal_move_names_the_lines_position(monkeypatch):
    record = PlayOutRecord()
    board = chess.Board()
    tool, _bus = _tool(monkeypatch, board, record)
    await _step(tool, "e4, aim d4", "e4")
    out = await _step(tool, "e4, aim d4", "e5")  # Black's pawn blocks e5
    assert out["error"] == "illegal_move"
    after = chess.Board()
    for san in ("e4", "e5"):
        after.push_san(san)
    assert out["fen"] == after.fen()


@pytest.mark.parametrize("args", [{"move": "e4"}, {"idea": " ", "move": "e4"}, {"idea": "x"}])
@pytest.mark.asyncio
async def test_missing_idea_or_move_is_invalid_input(monkeypatch, args):
    calls: list = []
    tool, _bus = _tool(monkeypatch, chess.Board(), PlayOutRecord(), calls=calls)
    out = await tool(args, cancel_token=CancelToken())
    assert out["error"] == "invalid_input"
    assert calls == []


@pytest.mark.asyncio
async def test_mating_move_ends_the_line(monkeypatch):
    # 1.f3 e5 2.g4: ...Qh4 mates. The mated position needs no search.
    board = chess.Board()
    for san in ("f3", "e5", "g4"):
        board.push_san(san)
    calls: list = []
    script = {(board.epd(), None): (500, ["d8h4"])}
    tool, _bus = _tool(monkeypatch, board, PlayOutRecord(), script=script, calls=calls)
    out = await _step(tool, "Qh4 mate", "Qh4")
    assert out["reply"] is None
    assert out["line"] == "2...Qh4#"
    assert out["eval_after"] == {"score_text": "checkmate"}
    assert "failed" not in out
    assert calls == [(board.epd(), None)]
    over = await _step(tool, "Qh4 mate", "Kd8")
    assert over["error"] == "line_over"


def test_record_ranks_first_moves_by_eval_after():
    record = PlayOutRecord()
    e4, d4, nf3 = (chess.Move.from_uci(u) for u in ("e2e4", "d2d4", "g1f3"))
    assert record.best_first_move() is None
    record.note_first_move(e4, 10)
    record.note_first_move(nf3, None)
    record.note_first_move(d4, 40)
    record.note_first_move(d4, 5)  # a worse retry keeps the best eval
    assert record.best_first_move() == d4
    record.clear()
    assert not record.any_tried()


@pytest.mark.asyncio
async def test_new_idea_past_the_cap_is_refused(monkeypatch):
    calls: list = []
    script = {**_SCRIPT, (epd_after("c4"), None): (-30, ["e7e5"])}
    tool, _bus = _tool(monkeypatch, chess.Board(), PlayOutRecord(), script=script, calls=calls)
    for idea, move in list(zip(("a", "b", "c", "d"), ("e4", "d4", "f3", "c4")))[:MAX_IDEAS]:
        assert "error" not in await _step(tool, idea, move)
    searched = len(calls)
    out = await _step(tool, "one too many", "c4")
    assert out["error"] == "idea_limit"
    assert len(calls) == searched


@pytest.mark.asyncio
async def test_errored_call_uses_no_idea_slot(monkeypatch):
    script = {**_SCRIPT, (epd_after("c4"), None): (-30, ["e7e5"])}
    tool, _bus = _tool(monkeypatch, chess.Board(), PlayOutRecord(), script=script)
    assert (await _step(tool, "bad", "e5"))["error"] == "illegal_move"
    for idea, move in list(zip(("a", "b", "c", "d"), ("e4", "d4", "f3", "c4")))[:MAX_IDEAS]:
        assert "error" not in await _step(tool, idea, move)


def test_grant_idea_opens_one_more_slot_without_stacking():
    record = PlayOutRecord()
    for n in range(MAX_IDEAS):
        record.admit(f"idea {n}")
    assert not record.has_room("new")
    record.grant_idea()
    record.grant_idea()
    assert record.has_room("new")
    record.admit("new")
    assert not record.has_room("another")


def test_grant_is_spent_only_past_the_cap():
    record = PlayOutRecord()
    record.admit("first")
    record.grant_idea()
    record.admit("second")
    assert not record.grant_spent
    for n in range(MAX_IDEAS - 2):
        record.admit(f"idea {n}")
    record.grant_idea()
    record.admit("granted")
    assert record.grant_spent


@pytest.mark.asyncio
async def test_idea_past_its_move_cap_is_refused(monkeypatch):
    script = {
        **_SCRIPT,
        (epd_after("e4", "e5", "Nf3", "Nc6"), None): (25, ["f1c4"]),
        (epd_after("e4", "e5", "Nf3", "Nc6", "Bc4"), None): (-20, ["g8f6"]),
    }
    tool, _bus = _tool(monkeypatch, chess.Board(), PlayOutRecord(), script=script)
    moves = ("e4", "Nf3", "Bc4")
    for move in moves[:PLAY_OUT_MAX_MOVES]:
        assert "error" not in await _step(tool, "e4 idea", move)
    out = await _step(tool, "e4 idea", moves[PLAY_OUT_MAX_MOVES])
    assert out["error"] == "idea_done"


# Greek gift: Bxh7+ Kxh7 Ng5+ Kg6 keeps the eval level (side-to-move POV).
_GIFT_FEN = "r1b2rk1/ppqn1ppp/2n1p3/2bpP3/8/2PB1N2/PP1N1PPP/R1BQ1RK1 w - - 0 1"
_GIFT = chess.Board(_GIFT_FEN)


def _gift_script(after_ng5: int) -> dict:
    return {
        (epd_after(start=_GIFT), None): (20, ["d2b3"]),
        (epd_after("Bxh7+", start=_GIFT), None): (1, ["g8h7"]),
        (epd_after("Bxh7+", "Kxh7", start=_GIFT), None): (0, ["f3g5"]),
        (epd_after("Bxh7+", "Kxh7", "Ng5+", start=_GIFT), None): (after_ng5, ["h7g6"]),
        (epd_after("Nb3", start=_GIFT), None): (13, ["c6e5"]),
    }


def _gift_tool(monkeypatch, situation, after_ng5: int = 1):
    monkeypatch.setattr(tools_engine, "_run_one_search", scripted_search(_gift_script(after_ng5), []))
    return make_play_out_tool(
        lambda: None, bus=EventBus(), board_provider=lambda: _GIFT.copy(),
        record=PlayOutRecord(), situation_provider=lambda: situation,
    )


def _gift_situation(margin=MARGIN_EVEN, sacrifices=((PATTERN_GREEK_GIFT, "Bxh7+"),)):
    return Situation(margin=margin, margin_source=SOURCE_EVAL, phase=PHASE_MIDDLEGAME, sacrifices=sacrifices)


@pytest.mark.asyncio
async def test_listed_sacrifice_that_holds_says_so(monkeypatch):
    tool = _gift_tool(monkeypatch, _gift_situation())
    first = await _step(tool, "Greek gift", "Bxh7+")
    assert first["note"] == SACRIFICE_HOLDS_NOTE
    second = await _step(tool, "Greek gift", "Ng5+")
    assert second["note"] == SACRIFICE_HOLDS_NOTE


@pytest.mark.asyncio
async def test_listed_sacrifice_ahead_says_so_too(monkeypatch):
    tool = _gift_tool(monkeypatch, _gift_situation(margin=MARGIN_BETTER))
    out = await _step(tool, "Greek gift", "Bxh7+")
    assert out["note"] == SACRIFICE_HOLDS_NOTE


@pytest.mark.asyncio
async def test_sacrifice_that_sinks_past_the_margin_gets_no_note(monkeypatch):
    # Each step stays within the margin, the line does not: 20 -> -45.
    tool = _gift_tool(monkeypatch, _gift_situation(), after_ng5=45)
    await _step(tool, "Greek gift", "Bxh7+")
    out = await _step(tool, "Greek gift", "Ng5+")
    assert "failed" not in out
    assert "note" not in out


@pytest.mark.asyncio
@pytest.mark.parametrize("situation", [
    _gift_situation(sacrifices=()),
    None,
])
async def test_unlisted_sacrifice_gets_no_note(monkeypatch, situation):
    tool = _gift_tool(monkeypatch, situation)
    out = await _step(tool, "Greek gift", "Bxh7+")
    assert "note" not in out


@pytest.mark.asyncio
async def test_other_ideas_get_no_note(monkeypatch):
    tool = _gift_tool(monkeypatch, _gift_situation())
    out = await _step(tool, "Nb3 develop", "Nb3")
    assert "note" not in out


@pytest.mark.asyncio
async def test_failed_later_step_is_no_aim(monkeypatch):
    # a failed later step can't be the red-team's aim; a kept one can, an
    # unproven sacrifice included (it takes the idea's slot: no other aim)
    script = {
        **_SCRIPT,
        (epd_after("e4", "e5", "f3"), None): (100, ["d7d5"]),
        (epd_after("e4", "e5", "Ba6"), None): (300, ["b7a6"]),
    }
    record = PlayOutRecord()
    tool, _bus = _tool(monkeypatch, chess.Board(), record, script=script)
    first = chess.Move.from_uci("e2e4")
    await _step(tool, "e4 idea", "e4")
    assert (await _step(tool, "e4 idea", "f3"))["failed"] is True
    assert record.dropped(first, "f3")
    gift = await _step(tool, "e4 idea", "Ba6")
    assert "failed" not in gift and "gives material up" in gift["note"]
    assert not record.dropped(first, "Ba6")
    await _step(tool, "e4 two", "e4")
    await _step(tool, "e4 two", "Nf3")
    assert not record.dropped(first, "Nf3")


@pytest.mark.parametrize("code_mode", [True, False])
@pytest.mark.asyncio
async def test_losing_check_sacrifice_fails_in_code_mode(monkeypatch, code_mode):
    # engines see checks well: a check that gives material up and still
    # loses at the deeper search is a blunder, not an unproven sacrifice
    script = {**_gift_script(1), (epd_after("Bxh7+", start=_GIFT), None): (300, ["g8h7"])}
    monkeypatch.setattr(tools_engine, "_run_one_search", scripted_search(script, []))
    tool = make_play_out_tool(
        lambda: None, bus=EventBus(), board_provider=lambda: _GIFT.copy(),
        record=PlayOutRecord(), code_mode=lambda: code_mode,
    )
    out = await _step(tool, "Greek gift", "Bxh7+")
    if code_mode:
        assert out["failed"] is True
    else:
        assert "failed" not in out and "gives material up" in out["note"]


@pytest.mark.asyncio
async def test_quiet_first_move_sacrifice_is_still_kept_in_code_mode(monkeypatch):
    # what the engine may not see yet: a sacrifice without check that opens
    # the idea keeps its unproven note
    start = chess.Board()
    for san in ("e4", "e5"):
        start.push_san(san)
    script = {
        (epd_after(start=start), None): (28, ["d2d4"]),
        (epd_after("Ba6", start=start), None): (300, ["b7a6"]),
    }
    monkeypatch.setattr(tools_engine, "_run_one_search", scripted_search(script, []))
    tool = make_play_out_tool(
        lambda: None, bus=EventBus(), board_provider=lambda: start.copy(),
        record=PlayOutRecord(), code_mode=lambda: True,
    )
    out = await _step(tool, "Ba6 gift", "Ba6")
    assert "failed" not in out and "gives material up" in out["note"]


@pytest.mark.parametrize("code_mode", [True, False])
@pytest.mark.asyncio
async def test_sacrifice_inside_a_quiet_idea_fails_in_code_mode(monkeypatch, code_mode):
    # only an idea's first move may be a sacrifice: one later in a quiet
    # idea that loses past the margin is a blunder
    script = {**_SCRIPT, (epd_after("e4", "e5", "Ba6"), None): (300, ["b7a6"])}
    record = PlayOutRecord()
    tool, _bus = _tool(monkeypatch, chess.Board(), record, script=script, code_mode=lambda: code_mode)
    await _step(tool, "e4 idea", "e4")
    out = await _step(tool, "e4 idea", "Ba6")
    if code_mode:
        assert out["failed"] is True
        assert record.dropped(chess.Move.from_uci("e2e4"), "Ba6")
    else:
        assert "failed" not in out and "gives material up" in out["note"]


@pytest.mark.parametrize("code_mode", [True, False])
@pytest.mark.asyncio
async def test_reply_sent_as_own_move_is_named_in_code_mode(monkeypatch, code_mode):
    # small models pass the reply they just got as their next move
    tool, _bus = _tool(monkeypatch, chess.Board(), PlayOutRecord(), code_mode=lambda: code_mode)
    await _step(tool, "e4 idea", "e4")
    out = await _step(tool, "e4 idea", "e5")
    assert out["error"] == "illegal_move" and out["line"] == "1.e4 e5"
    reply_named = "e5 is the opponent's reply" in out["note"]
    assert reply_named is code_mode


@pytest.mark.asyncio
async def test_new_idea_from_a_played_out_move_uses_no_slot(monkeypatch):
    # a fresh label on a first move already played out is a branch of that
    # idea: it plays on at the cap, without spending the grant
    script = {
        **_SCRIPT,
        (epd_after("c4"), None): (-30, ["e7e5"]),
        (epd_after("e4", "e5", "d4"), None): (-20, ["e5d4"]),
    }
    record = PlayOutRecord()
    tool, _bus = _tool(monkeypatch, chess.Board(), record, script=script)
    for idea, move in list(zip(("a", "b", "c", "d"), ("e4", "d4", "f3", "c4")))[:MAX_IDEAS]:
        assert "error" not in await _step(tool, idea, move)
    assert "error" not in await _step(tool, "e4, aim d4", "e4")
    assert "error" not in await _step(tool, "e4, aim d4", "d4")
    assert not record.grant_spent
    # a first move that failed is no branch
    assert (await _step(tool, "f3 again", "f3"))["error"] == "idea_limit"


@pytest.mark.parametrize("code_mode", [True, False])
@pytest.mark.asyncio
async def test_engines_move_plays_out_at_the_cap_in_code_mode(monkeypatch, code_mode):
    # the move checks demand the engine's own move be played out: in code
    # mode it takes no slot, so a full cap never traps it
    script = {**_SCRIPT, (epd_after("c4"), None): (-30, ["e7e5"])}
    record = PlayOutRecord()
    tool, _bus = _tool(
        monkeypatch, chess.Board(), record, script=script,
        code_mode=lambda: code_mode,
    )
    for idea, move in list(zip(("a", "b", "c"), ("e4", "f3", "c4")))[:MAX_IDEAS]:
        await _step(tool, idea, move)
    assert record.engine_best == chess.Move.from_uci("d2d4")
    out = await _step(tool, "d4, aim c4", "d4")
    if not code_mode:
        assert out["error"] == "idea_limit"
        return
    assert "error" not in out and not record.grant_spent
    assert (await _step(tool, "Nf3 too", "Nf3"))["error"] == "idea_limit"


@pytest.mark.asyncio
async def test_first_step_notes_the_engines_move_at_the_root(monkeypatch):
    # the red-team waits for it to be played out; later steps don't change it
    record = PlayOutRecord()
    tool, _bus = _tool(monkeypatch, chess.Board(), record)
    await _step(tool, "e4, aim d4", "e4")
    await _step(tool, "e4, aim d4", "Nf3")
    assert record.engine_best == chess.Move.from_uci("d2d4")


@pytest.mark.parametrize("code_mode", [True, False])
@pytest.mark.asyncio
async def test_idea_first_move_again_returns_its_first_step(monkeypatch, code_mode):
    # code mode: a script run again from the top replays the idea's first
    # move; it gets that step back, unsearched, and the line goes on as
    # before. Out of code mode the move is played after the line, as ever.
    calls: list = []
    record = PlayOutRecord()
    tool, _bus = _tool(
        monkeypatch, chess.Board(), record, calls=calls,
        replay_first_step=lambda: code_mode,
    )
    first = await _step(tool, "e4, aim d4", "e4")
    searched = len(calls)
    again = await _step(tool, "e4, aim d4", "e4")
    if not code_mode:
        assert again["error"] == "illegal_move"
        return
    assert again == first
    assert len(calls) == searched
    assert (await _step(tool, "e4, aim d4", "Nf3"))["line"] == "1.e4 e5 2.Nf3 Nc6"
