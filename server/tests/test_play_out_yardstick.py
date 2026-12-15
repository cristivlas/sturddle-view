"""A play_out step that would fail against the position's own (shallower)
search is measured again from the best known one ply on: the first moves
already tried there and the engine's two best moves, searched like the step.
That rescues the true best and still fails the trap; a passing step costs
no extra search."""
from __future__ import annotations

import chess
import pytest

from sturddle_view.events import EventBus
from sturddle_view.llm.cancel import CancelToken
from sturddle_view.play import tools_engine
from sturddle_view.play.tools_engine import PlayOutRecord, make_play_out_tool

from .scripted_search import epd_after, scripted_search

# The start search rates d4 best at +2.00, too rosy: one ply on, d4 is
# -1.20 and e4 (the best of the others) +0.25.
_FIRST_OTHER = next(m for m in chess.Board().legal_moves if m.uci() != "d2d4").uci()
_SCRIPT = {
    (epd_after(), None): (200, ["d2d4", "d7d5"]),
    (epd_after(), _FIRST_OTHER): (190, ["e2e4", "e7e5"]),
    (epd_after("d4"), None): (120, ["d7d5"]),
    (epd_after("e4"), None): (-25, ["e7e5"]),
}


def _tool(monkeypatch, record: PlayOutRecord, calls: list | None = None):
    calls = [] if calls is None else calls
    monkeypatch.setattr(tools_engine, "_run_one_search", scripted_search(_SCRIPT, calls))
    return make_play_out_tool(
        lambda: None, bus=EventBus(), board_provider=lambda: chess.Board(), record=record,
    )


async def _step(tool, idea: str, move: str) -> dict:
    return await tool({"idea": idea, "move": move}, cancel_token=CancelToken())


@pytest.mark.asyncio
async def test_the_best_move_one_ply_on_survives_a_rosy_root(monkeypatch):
    record = PlayOutRecord()
    out = await _step(_tool(monkeypatch, record), "e4", "e4")
    assert out["drop_cp"] == 0 and "failed" not in out
    assert record.played_out(chess.Move.from_uci("e2e4"))


@pytest.mark.asyncio
async def test_the_roots_pick_fails_when_its_rival_holds_better(monkeypatch):
    record = PlayOutRecord()
    out = await _step(_tool(monkeypatch, record), "d4", "d4")
    assert out["failed"] is True and out["drop_cp"] == 145
    assert record.tried(chess.Move.from_uci("d2d4"))
    assert not record.played_out(chess.Move.from_uci("d2d4"))


@pytest.mark.asyncio
async def test_a_tried_first_move_fails_the_trap_without_rival_searches(monkeypatch):
    calls: list = []
    record = PlayOutRecord()
    tool = _tool(monkeypatch, record, calls)
    await _step(tool, "e4", "e4")
    calls.clear()
    out = await _step(tool, "d4", "d4")
    assert out["failed"] is True and out["drop_cp"] == 145
    # e4's eval after it settles d4's fail: no search of the other moves
    assert (epd_after(), _FIRST_OTHER) not in calls


@pytest.mark.asyncio
async def test_refuted_moves_are_no_yardstick(monkeypatch):
    # every move but e4 refuted: e4 has no rival left (a refuted rival
    # would be searched, and this script has no line for it)
    board = chess.Board()
    cache = tools_engine.SearchCache()
    for m in board.legal_moves:
        if m.uci() != "e2e4":
            cache.refute(board, m, {"pv": [m]})
    calls: list = []
    script = {**_SCRIPT, (epd_after(), "e2e4"): (190, ["e2e4", "e7e5"])}
    monkeypatch.setattr(tools_engine, "_run_one_search", scripted_search(script, calls))
    tool = make_play_out_tool(
        lambda: None, bus=EventBus(), board_provider=lambda: board, record=PlayOutRecord(),
        search_cache=cache,
    )
    out = await _step(tool, "e4", "e4")
    assert "failed" not in out and out["drop_cp"] == 0, out
    assert (epd_after("d4"), None) not in calls


@pytest.mark.asyncio
async def test_a_refuted_sibling_is_no_yardstick(monkeypatch):
    # d4 was tried at +1.20 one ply on, then refuted: e4 is measured without it
    board = chess.Board()
    cache = tools_engine.SearchCache()
    record = PlayOutRecord()
    record.note_first_move(chess.Move.from_uci("d2d4"), 120)
    cache.refute(board, chess.Move.from_uci("d2d4"), {"pv": [chess.Move.from_uci("d2d4")]})
    script = {**_SCRIPT, (epd_after(), "e2e4"): (190, ["e2e4", "e7e5"])}
    monkeypatch.setattr(tools_engine, "_run_one_search", scripted_search(script, []))
    tool = make_play_out_tool(
        lambda: None, bus=EventBus(), board_provider=lambda: board, record=record,
        search_cache=cache,
    )
    out = await _step(tool, "e4", "e4")
    assert "failed" not in out and out["drop_cp"] == 0, out


@pytest.mark.asyncio
async def test_a_rival_is_searched_as_deep_as_its_own_step(monkeypatch):
    # Qe5+ (a check) steps at the base depth; the quiet rival Qa6 has a rosy
    # search kept just past it, short of a quiet step's depth: searched again
    board = chess.Board("7k/8/8/8/8/8/4Q3/4K3 w - - 0 1")
    qa6 = chess.Move.from_uci("e2a6")
    others = [m for m in board.legal_moves if m != qa6]
    base = tools_engine.PLAY_OUT_DEPTH
    script = {
        (board.epd(), None): (200, ["e2a6", "h8g8"]),
        (board.epd(), "e2a6"): (200, ["e2a6", "h8g8"]),
        (board.epd(), others[0].uci()): (100, ["e2e5", "h8g8"]),
        (epd_after("Qe5+", start=board), None): (0, ["h8g8"]),
        (epd_after("Qa6", start=board), None): (30, ["h8g8"]),
    }
    depths: dict = {}
    fake = scripted_search(script, [])

    async def search(engine_launcher, b, limit, **kw):
        depths[b.epd()] = limit.depth
        return await fake(engine_launcher, b, limit, **kw)

    monkeypatch.setattr(tools_engine, "_run_one_search", search)
    cache = tools_engine.SearchCache()
    await cache.get_or_search(
        None, board, chess.engine.Limit(depth=base + 1), root_moves=[qa6],
        bus=EventBus(), game_id="g", cancel_token=CancelToken(),
    )
    tool = make_play_out_tool(
        lambda: None, bus=EventBus(), board_provider=lambda: board, record=PlayOutRecord(),
        search_cache=cache,
    )
    out = await _step(tool, "check", "Qe5+")
    assert "failed" not in out and out["drop_cp"] == 0, out
    quiet = min(base + tools_engine.QUIET_EXTRA_DEPTH, tools_engine._max_depth(None))
    assert depths[epd_after("Qa6", start=board)] == quiet
