"""R9 / P11 -- unit tests for _board_event payload extraction.

Targets the helpers (_view_payload, _view_moves_san, _opening_payload) plus
the post-transition guarantee that play_from_here scrubs view payload from
the subsequent board_update.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import chess
import pytest

from sturddle_view.events import EventBus
from sturddle_view.play.human_vs_engine import HumanVsEngine, TimeControl, ViewModeParams

TC = TimeControl(300.0, 0.0)
SEED_MOVES = ["e2e4", "e7e5"]
VIEW_MOVES = ["e2e4", "e7e5", "g1f3", "b8c6"]


class _StubEngine:
    def send_line(self, _line: str) -> None:
        pass

    async def quit(self) -> None:
        return None


@pytest.fixture
def hve():
    h = HumanVsEngine(engine_path="/nonexistent", bus=EventBus())

    async def fake_ensure_engine():
        h._engine = _StubEngine()
        return h._engine

    h._ensure_engine = fake_ensure_engine
    h._engine_to_move = AsyncMock()
    return h


async def _enter_view(hve, moves=VIEW_MOVES, **kwargs):
    await hve.enter_view_mode(ViewModeParams(
        start_fen=kwargs.pop("start_fen", None),
        moves_uci=[chess.Move.from_uci(u).uci() for u in moves],
        clock_history=kwargs.pop("clock_history", None),
        **kwargs,
    ))


async def test_play_payload_omits_view_field(hve):
    await hve.new_game(human_white=True, tc=TC, start_moves_uci=SEED_MOVES)
    event = hve._board_event()
    assert event.payload["view"] is None
    assert event.payload["human_white"] is True


async def test_view_payload_includes_cursor_and_total_plies(hve):
    await _enter_view(hve)
    await hve.view_goto(2)
    view = hve._view_payload()
    assert view["cursor"] == 2
    assert view["total_plies"] == len(VIEW_MOVES)


async def test_view_payload_eval_at_cursor(hve):
    """eval_history[cursor-1] surfaces at the cursor; cursor==0 has no eval."""
    await _enter_view(hve, eval_history=[{"cp": 30}, {"cp": -10}, {"mate": 5}, None])
    await hve.view_goto(0)
    assert hve._view_payload()["eval"] is None
    await hve.view_goto(1)
    assert hve._view_payload()["eval"] == {"cp": 30}
    await hve.view_goto(3)
    assert hve._view_payload()["eval"] == {"mate": 5}
    assert hve._view_payload()["has_eval"] is True


async def test_view_board_event_ships_whole_eval_history(hve):
    """The eval strip plots every ply's eval, whatever the cursor."""
    evals = [{"cp": 30}, {"cp": -10}, None, {"mate": 5}]
    await _enter_view(hve, eval_history=evals)
    await hve.view_goto(1)
    assert hve._board_event().payload["eval_history"] == evals


async def test_view_board_event_eval_history_none_without_evals(hve):
    await _enter_view(hve)
    assert hve._board_event().payload["eval_history"] is None


async def test_view_payload_comment_at_cursor(hve):
    """Comments[cursor-1] surfaces at cursor>=1; cursor==0 surfaces root comment."""
    await _enter_view(
        hve,
        root_comment="game start",
        comments=["after 1.e4", None, "after 2.Nf3", None],
    )
    await hve.view_goto(0)
    assert hve._view_payload()["comment"] == "game start"
    await hve.view_goto(1)
    assert hve._view_payload()["comment"] == "after 1.e4"
    await hve.view_goto(3)
    assert hve._view_payload()["comment"] == "after 2.Nf3"
    assert hve._view_payload()["has_comment"] is True


async def test_view_payload_game_over_on_pgn_result(hve):
    """When PGN carries a non-* result and cursor is at the last ply,
    game_over=True even without a board-derived outcome."""
    await _enter_view(hve, pgn_result="1-0", pgn_termination="normal")
    await hve.view_goto(len(VIEW_MOVES))  # cursor at last ply
    view = hve._view_payload()
    assert view["game_over"] is True
    assert view["result"] == "1-0"


async def test_view_payload_threefold_termination_from_can_claim(hve):
    """PGN termination='normal' + can_claim_threefold_repetition() ->
    surfaces 'threefold_repetition' as the termination string."""
    repeat_moves = ["g1f3", "g8f6", "f3g1", "f6g8"] * 3
    await _enter_view(hve, moves=repeat_moves, pgn_result="1/2-1/2", pgn_termination="normal")
    await hve.view_goto(len(repeat_moves))
    view = hve._view_payload()
    assert view["termination"] == "threefold_repetition"


async def test_tablebase_field_only_present_when_prober_set(hve):
    """halfmove_clock is always present; probe-derived fields only when
    a tablebase prober is installed (none in this test)."""
    await hve.new_game(human_white=True, tc=TC, start_moves_uci=SEED_MOVES)
    event = hve._board_event()
    tb = event.payload["tablebase"]
    assert "halfmove_clock" in tb
    # Without a prober, no wdl/dtz/best_move_uci.
    assert "wdl" not in tb
    assert "dtz" not in tb


async def test_opening_field_null_for_imported_games(hve):
    """A non-startpos imported game can't be classified by the opening book."""
    from sturddle_view.openings import OpeningBook

    hve._openings = OpeningBook.load()
    sicilian = "rnbqkbnr/pp1ppppp/8/2p5/4P3/5N2/PPPP1PPP/RNBQKBNR b KQkq - 1 2"
    await hve.new_game(human_white=True, tc=TC, start_fen=sicilian)
    assert hve._opening_payload() is None
    assert hve._board_event().payload["opening"] is None


async def test_view_payload_eval_at_last_ply_uses_final_history_entry(hve):
    """cursor==len(eval_history) → eval is the LAST recorded eval, not None.
    Pins the `cursor <= len(history)` upper bound (mutating to `<` would
    drop the eval at the final cursor)."""
    evals = [{"cp": 30}, {"cp": -10}, {"mate": 5}, {"cp": 0}]
    await _enter_view(hve, eval_history=evals)
    await hve.view_goto(len(VIEW_MOVES))  # cursor == 4 == len(evals)
    assert hve._view_payload()["eval"] == {"cp": 0}


async def test_view_payload_has_eval_false_when_all_none(hve):
    """eval_history full of Nones → has_eval=False. Kills `is not None`
    → `is None` mutation on the `any(e is not None ...)` predicate
    (which would flip the result and report has_eval=True for an all-None
    history)."""
    await _enter_view(hve, eval_history=[None, None, None, None])
    assert hve._view_payload()["has_eval"] is False


async def test_view_payload_has_eval_false_when_no_history(hve):
    """eval_history not supplied → has_eval=False. Pins the
    `_view_eval_history is not None` guard."""
    await _enter_view(hve)  # no eval_history kwarg
    assert hve._view_payload()["has_eval"] is False


async def test_view_payload_comment_at_last_ply_uses_final_entry(hve):
    """cursor==len(comments) → comment is the LAST recorded comment.
    Pins the upper-bound on comment indexing (same shape as eval)."""
    comments = ["c1", "c2", "c3", "c4"]
    await _enter_view(hve, comments=comments)
    await hve.view_goto(len(VIEW_MOVES))
    assert hve._view_payload()["comment"] == "c4"


async def test_view_payload_has_comment_false_when_comments_all_none(hve):
    """All comment entries None and no root_comment → has_comment=False.
    Kills `is not None` → `is None` mutation on the
    `any(c is not None for c in self._view_comments)` predicate."""
    await _enter_view(hve, comments=[None, None, None, None])
    assert hve._view_payload()["has_comment"] is False


async def test_view_payload_has_comment_true_from_root_alone(hve):
    """has_comment must be True when only the root_comment is set (no
    per-ply comments). Pins the `or` half of the has_any_comment
    combinator (mutating `or` → `and` would require BOTH)."""
    await _enter_view(hve, root_comment="game start")
    assert hve._view_payload()["has_comment"] is True


async def test_view_payload_has_comment_true_from_per_ply_alone(hve):
    """has_comment must be True from per-ply comments alone (root None).
    Pins the other half of the `or` combinator."""
    await _enter_view(hve, comments=["a", None, None, None])
    assert hve._view_payload()["has_comment"] is True


async def test_view_payload_game_over_false_when_cursor_before_last_ply(hve):
    """PGN result is non-`*` but cursor is mid-game → game_over=False.
    Kills `==` → `>=`/`Is` mutations on the
    `self._view_cursor == len(self._view_full_moves)` final-ply check."""
    await _enter_view(hve, pgn_result="1-0", pgn_termination="normal")
    await hve.view_goto(2)  # mid-game, not the final ply
    view = hve._view_payload()
    assert view["game_over"] is False


async def test_play_game_summary_none_without_moves(hve):
    """No live game and no moves -> None. Guards against view/start
    labeling an empty position."""
    assert hve.play_game_summary() is None
    await hve.new_game(human_white=True, tc=TC)
    assert hve.play_game_summary() is None


async def test_play_game_summary_uses_engine_label(hve):
    """With moves on the board, summary carries Human + engine label and
    matches the shape stashed for recents on game-end."""
    hve.set_engine_name("MyEngine")
    await hve.new_game(human_white=True, tc=TC, start_moves_uci=SEED_MOVES)
    s = hve.play_game_summary()
    assert s == {
        "white": "Human",
        "black": "MyEngine",
        "result": None,
        "side_to_move": "white",  # after 1.e4 e5 it's white's turn
        "source": "play",
    }


async def test_play_game_summary_flips_when_human_is_black(hve):
    hve.set_engine_name("MyEngine")
    await hve.new_game(human_white=False, tc=TC, start_moves_uci=SEED_MOVES)
    s = hve.play_game_summary()
    assert s["white"] == "MyEngine"
    assert s["black"] == "Human"


async def test_view_payload_scrubbed_after_play_from_here(hve):
    """play_from_here transitions view -> play. The very next board_update
    must have view=None even though view-mode helpers were just live."""
    await _enter_view(hve)
    await hve.view_goto(2)
    # Confirm we WERE in view mode.
    assert hve._board_event().payload["view"] is not None
    await hve.play_from_here(tc=TC)
    event = hve._board_event()
    assert event.payload["view"] is None
    assert event.payload["human_white"] is not None  # play-mode field returns


# -- comment nav embedded in view payload ----------------------------------
# Drives the fix for: stale commentNavPrev/Next after a game switch
# (import while viewing) caused the client to post a previous-game ply to
# view/goto -- skipped comments or "ply out of range". Truth source: the
# view payload of every board_update.

async def test_view_payload_includes_comment_nav_at_start(hve):
    """At cursor 0 of a game with comments: prev_comment=None,
    next_comment=first commented ply."""
    await _enter_view(hve, comments=["c1", None, "c3", None])
    view = hve._view_payload()
    assert view["prev_comment"] is None
    assert view["next_comment"] == 1


async def test_view_payload_comment_nav_reflects_cursor(hve):
    """Walking the cursor forward updates prev/next in the payload."""
    await _enter_view(hve, comments=["c1", None, "c3", None])
    await hve.view_goto(2)
    view = hve._view_payload()
    assert view["prev_comment"] == 1
    assert view["next_comment"] == 3


async def test_view_payload_comment_nav_none_when_no_comments(hve):
    """No comments anywhere -> both fields None (still present in payload)."""
    await _enter_view(hve)
    view = hve._view_payload()
    assert view["prev_comment"] is None
    assert view["next_comment"] is None


async def test_view_payload_comment_nav_after_game_switch(hve):
    """Reproducer for the import-stale-nav bug:
    Game A has comments at plies 1 and 3. Game B has no comments.
    After importing B (game switch), the payload at cursor 0 must show
    prev=None, next=None for the NEW game, not the OLD game's plies."""
    await _enter_view(hve, comments=["c1", None, "c3", None])
    # Game switch -- second enter_view_mode replaces all view state.
    await _enter_view(hve, moves=["d2d4", "d7d5"], comments=None)
    view = hve._view_payload()
    assert view["prev_comment"] is None
    assert view["next_comment"] is None


async def test_view_payload_comment_nav_after_game_switch_new_comments(hve):
    """Game switch to a game with DIFFERENT comments must surface the new
    game's commented plies, not the old game's."""
    await _enter_view(hve, comments=["old", "old", "old", "old"])
    # Smaller game with one comment at ply 2.
    await _enter_view(hve, moves=["d2d4", "d7d5"], comments=[None, "new"])
    view = hve._view_payload()
    assert view["prev_comment"] is None
    assert view["next_comment"] == 2


async def test_board_update_view_payload_carries_comment_nav(hve):
    """The full board_update event (not just the helper) carries
    comment-nav fields under payload['view']. This is what the client
    actually consumes."""
    await _enter_view(hve, comments=["c1", None, "c3", None])
    await hve.view_goto(2)
    event = hve._board_event()
    view = event.payload["view"]
    assert view["prev_comment"] == 1
    assert view["next_comment"] == 3


# -- in_progress rides every board update -----------------------------------

async def test_in_progress_in_play_payload(hve):
    await hve.new_game(human_white=True, tc=TC)
    assert hve._board_event().payload["in_progress"] is False
    await hve.submit_move("e2e4")
    assert hve._board_event().payload["in_progress"] is True


async def test_in_progress_false_in_view_and_edit_payloads(hve):
    await _enter_view(hve)
    assert hve._board_event().payload["in_progress"] is False
    await hve.enter_edit_mode()
    assert hve._board_event().payload["in_progress"] is False


async def test_live_clone_payload_carries_in_progress_and_player_color(hve):
    await hve.new_game(human_white=False, tc=TC, start_moves_uci=SEED_MOVES)
    await hve.enter_live_clone(1)
    payload = hve._board_event().payload
    assert payload["in_progress"] is True
    assert payload["view"]["resume_human_white"] is False
    assert "resumable" not in payload["view"]
