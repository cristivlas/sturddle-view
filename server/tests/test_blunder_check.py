"""Blunder check (tools_engine.find_blunder / played_blunder): the move played
in a viewed game is judged from the PGN's evals, any other move by a mate in
one or by search -- never by material it hangs alone."""
from __future__ import annotations

import chess
import chess.engine
import pytest

from sturddle_view.events import EventBus
from sturddle_view.llm.cancel import CancelToken
from sturddle_view.play import tools_engine
from sturddle_view.play.tools_engine import PlayedGame, SearchCache, find_blunder, played_blunder

from .scripted_search import scripted_search

_LIMIT = chess.engine.Limit(depth=20)


def _board(*sans: str) -> chess.Board:
    board = chess.Board()
    for san in sans:
        board.push_san(san)
    return board


def _game(board: chess.Board, move: str, reply: str, before: dict | None, after: dict | None):
    """The move played and the reply, with the PGN's evals before the move
    and after the reply."""
    scratch = board.copy()
    played = scratch.parse_san(move)
    scratch.push(played)
    return PlayedGame(played, scratch.parse_san(reply), (before, None, after))


async def _find(board: chess.Board, move: chess.Move, game: PlayedGame | None = None):
    return await find_blunder(
        SearchCache(), lambda: None, board, move, game, _LIMIT,
        bus=EventBus(), game_id="t", cancel_token=CancelToken(), settings_provider=None,
    )


@pytest.mark.asyncio
async def test_sacrifice_the_search_backs_is_not_a_blunder(monkeypatch):
    # 2.Qg4 leaves the queen to ...Bxg4; the search says it holds, so the
    # material alone must not condemn it.
    board = _board("e4", "d5")
    sac = board.parse_san("Qg4")
    script = {
        (board.epd(), sac.uci()): (0, [sac.uci()]),
        (board.epd(), None): (10, ["e4d5"]),
    }
    monkeypatch.setattr(tools_engine, "_run_one_search", scripted_search(script, []))
    blunder, cancelled = await _find(board, sac)
    assert not cancelled
    assert blunder is None


@pytest.mark.asyncio
async def test_allowing_mate_in_one_is_a_blunder_without_search(monkeypatch):
    calls: list = []
    monkeypatch.setattr(tools_engine, "_run_one_search", scripted_search({}, calls))
    board = _board("f3", "e5")
    blunder, _ = await _find(board, board.parse_san("g4"))
    assert blunder is not None
    assert [m.uci() for m in blunder["pv"]] == ["g2g4", "d8h4"]
    assert calls == []


def test_two_engines_disagreeing_is_not_a_drop():
    # cutechess-style: each eval is the mover's own engine. Black's engine
    # says +1.20 before White's move and after Black's reply; White's +2.50
    # in between is never compared with it.
    board = _board("e4", "e5", "Nf3", "Nc6")
    game = _game(board, "Bc4", "Nf6", {"cp": 120}, {"cp": 120})
    assert played_blunder(board, game) is None


def test_eval_drop_after_the_reply_is_a_blunder():
    board = _board("e4", "e5", "Nf3", "Nc6")
    game = _game(board, "Bc4", "Nd4", {"cp": 30}, {"cp": -250})
    blunder = played_blunder(board, game)
    assert blunder is not None
    assert [m.uci() for m in blunder["pv"]] == ["f1c4", "c6d4"]


def test_rising_eval_in_a_lost_position_is_not_a_blunder():
    # the winner's engine goes from +8.50 to announcing mate: the loser's
    # move changed nothing that matters
    board = _board("e4", "e5", "Nf3", "Nc6")
    game = _game(board, "Bc4", "Nf6", {"cp": -850}, {"mate": -9})
    assert played_blunder(board, game) is None


def test_winner_converting_is_not_a_blunder():
    board = _board("e4", "e5", "Nf3", "Nc6")
    game = _game(board, "Bc4", "Nf6", {"cp": -340}, {"cp": -520})
    assert played_blunder(board, game) is None


@pytest.mark.asyncio
async def test_played_move_without_evals_is_searched(monkeypatch):
    board = _board("e4", "d5")
    game = _game(board, "Qg4", "Bxg4", None, None)
    script = {
        (board.epd(), "d1g4"): (-800, ["d1g4", "c8g4"]),
        (board.epd(), None): (20, ["e4d5"]),
    }
    monkeypatch.setattr(tools_engine, "_run_one_search", scripted_search(script, []))
    blunder, _ = await _find(board, game.move, game)
    assert blunder is not None


@pytest.mark.parametrize(("before", "after", "blunder"), [
    ({"mate": 5}, {"cp": 450}, True),      # a forced mate given up
    ({"cp": -450}, {"mate": -6}, True),    # a forced mate walked into
    ({"mate": 5}, {"cp": 1500}, False),    # mate gone, still crushing
    ({"cp": -900}, {"mate": -6}, False),   # already lost
])
def test_mate_is_judged_apart_from_the_curve(before, after, blunder):
    board = _board("e4", "e5", "Nf3", "Nc6")
    game = _game(board, "Bc4", "Nf6", before, after)
    assert (played_blunder(board, game) is not None) is blunder


def test_mate_on_the_board_counts_as_a_forced_mate():
    # a line check that walks to the checkmate scores it MateGiven
    mated = chess.engine.PovScore(chess.engine.MateGiven, chess.WHITE)
    kept = chess.engine.PovScore(chess.engine.Cp(500), chess.WHITE)
    assert tools_engine._is_blunder_drop(mated, kept, chess.WHITE)
