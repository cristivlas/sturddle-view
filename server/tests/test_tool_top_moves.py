"""`top_moves` tool tests.

Deep-evaluates a model-supplied list of candidate moves (one search per
move, sequential). Tests pin:
- wire shape (move_uci/move_san + score fields per candidate)
- moves-list cap + truncation flag
- side-to-move-relative sort (white = high white-POV first; black flips)
- no-fen-input: tool reads live board via board_provider
- error envelopes (no_live_position, invalid_input)
- per-move errors for illegal/unparseable inputs (other moves still run)
- engine_info publication per candidate; engine_search_start emitted once
"""
from __future__ import annotations

from pathlib import Path

import chess
import pytest

from sturddle_view.events import EVT_ENGINE_INFO, EventBus
from sturddle_view.llm.cancel import CancelToken
from sturddle_view.play.engine_supervisor import EngineSupervisor
from sturddle_view.play import tools_engine
from sturddle_view.play.tools_engine import (
    TOP_MOVES_MAX_N,
    _strip_move_prefix,
    make_top_moves_tool,
    parse_move_canonical,
)

from .conftest import (
    _write_uci_stub,
    make_position_aware_fake_uci,
    make_searching_fake_uci,
)


def _launcher_from_path(path: str, bus: EventBus):
    def _make() -> EngineSupervisor:
        return EngineSupervisor(engine_path=path, bus=bus)
    return _make


@pytest.mark.asyncio
async def test_top_moves_returns_candidates_sorted_for_white(tmp_path: Path):
    # Fake reports STM-POV cp (White to move). Higher cp = better for White.
    engine_path = make_position_aware_fake_uci(
        tmp_path, "tm_white",
        score_by_substring={
            "searchmoves b2a1": 300,
            "searchmoves b2a2": 100,
            "searchmoves b2a3": 50,
        },
        default_score_cp=0,
    )
    bus = EventBus()
    board = chess.Board("7k/8/8/8/8/8/1K6/8 w - - 0 1")
    tool = make_top_moves_tool(
        _launcher_from_path(engine_path, bus),
        bus=bus,
        board_provider=lambda: board,
    )

    out = await tool(
        {"moves": ["Ka1", "Ka2", "Ka3"], "depth": 4}, cancel_token=CancelToken(),
    )

    assert "error" not in out, out
    assert out["side_to_move"] == "white"
    assert len(out["candidates"]) == 3
    cps = [c["score_cp"] for c in out["candidates"]]
    assert cps == sorted(cps, reverse=True)
    assert cps == [300, 100, 50]
    sans = [c["move_san"] for c in out["candidates"]]
    assert sans == ["Ka1", "Ka2", "Ka3"]


@pytest.mark.asyncio
async def test_top_moves_returns_candidates_sorted_for_black(tmp_path: Path):
    # Black to move; engine reports STM-POV (Black's). _score_to_cp
    # flips to white-POV (values negated). Best-for-Black = LOWEST.
    engine_path = make_position_aware_fake_uci(
        tmp_path, "tm_black",
        score_by_substring={
            "searchmoves a7a6": 300,
            "searchmoves a7a5": 100,
            "searchmoves b7b6": 50,
        },
        default_score_cp=0,
    )
    bus = EventBus()
    board = chess.Board()
    board.push_san("e4")
    tool = make_top_moves_tool(
        _launcher_from_path(engine_path, bus),
        bus=bus,
        board_provider=lambda: board,
    )

    out = await tool(
        {"moves": ["a6", "a5", "b6"], "depth": 4}, cancel_token=CancelToken(),
    )

    assert "error" not in out, out
    assert out["side_to_move"] == "black"
    cps = [c["score_cp"] for c in out["candidates"]]
    assert cps == sorted(cps)
    sans = [c["move_san"] for c in out["candidates"]]
    assert sans == ["a6", "a5", "b6"]


@pytest.mark.asyncio
async def test_top_moves_truncates_list_above_cap(tmp_path: Path):
    engine_path = make_searching_fake_uci(
        tmp_path, "tm_trunc", score_cp=0, depth=2, bestmove="0000", pv="",
    )
    bus = EventBus()
    board = chess.Board()
    tool = make_top_moves_tool(
        _launcher_from_path(engine_path, bus), bus=bus, board_provider=lambda: board,
    )
    too_many = ["a3", "b3", "c3", "d3", "e3", "f3", "g3", "h3"]
    assert len(too_many) > TOP_MOVES_MAX_N
    out = await tool({"moves": too_many, "depth": 2}, cancel_token=CancelToken())
    assert "error" not in out, out
    assert out.get("truncated") is True
    assert len(out["candidates"]) == TOP_MOVES_MAX_N


@pytest.mark.asyncio
async def test_top_moves_no_live_position_when_provider_returns_none():
    def _no_launcher() -> EngineSupervisor:
        raise AssertionError("engine should never spawn when no board")

    tool = make_top_moves_tool(
        _no_launcher, bus=EventBus(), board_provider=lambda: None,
    )
    out = await tool({"moves": ["e4"]}, cancel_token=CancelToken())
    assert out.get("error") == "no_live_position"


@pytest.mark.asyncio
async def test_top_moves_missing_moves_returns_invalid_input():
    def _no_launcher() -> EngineSupervisor:
        raise AssertionError("engine should never spawn without moves")

    board = chess.Board()
    tool = make_top_moves_tool(
        _no_launcher, bus=EventBus(), board_provider=lambda: board,
    )
    out = await tool({}, cancel_token=CancelToken())
    assert out.get("error") == "invalid_input"


@pytest.mark.asyncio
async def test_top_moves_empty_list_returns_invalid_input():
    def _no_launcher() -> EngineSupervisor:
        raise AssertionError("engine should never spawn for empty list")

    board = chess.Board()
    tool = make_top_moves_tool(
        _no_launcher, bus=EventBus(), board_provider=lambda: board,
    )
    out = await tool({"moves": []}, cancel_token=CancelToken())
    assert out.get("error") == "invalid_input"


@pytest.mark.asyncio
async def test_top_moves_per_move_errors_dont_block_legal_ones(tmp_path: Path):
    engine_path = make_searching_fake_uci(
        tmp_path, "tm_mixed", score_cp=10, depth=2, bestmove="0000", pv="",
    )
    bus = EventBus()
    board = chess.Board()
    tool = make_top_moves_tool(
        _launcher_from_path(engine_path, bus), bus=bus, board_provider=lambda: board,
    )
    # e4 legal, z9 invalid, e5 illegal (black's move, white to move).
    out = await tool(
        {"moves": ["e4", "z9", "e5"], "depth": 2}, cancel_token=CancelToken(),
    )
    assert "error" not in out, out
    assert len(out["candidates"]) == 1
    assert out["candidates"][0]["move_san"] == "e4"
    assert "errors" in out
    error_inputs = [e["move_input"] for e in out["errors"]]
    assert "z9" in error_inputs
    assert "e5" in error_inputs


@pytest.mark.asyncio
async def test_top_moves_publishes_engine_search_start_once(tmp_path: Path):
    engine_path = make_searching_fake_uci(
        tmp_path, "tm_evts", score_cp=0, depth=2, bestmove="0000", pv="",
    )
    bus = EventBus()
    queue = await bus.subscribe()
    board = chess.Board()
    tool = make_top_moves_tool(
        _launcher_from_path(engine_path, bus), bus=bus, board_provider=lambda: board,
        game_id_provider=lambda: "g-live",
    )
    out = await tool({"moves": ["e4", "d4"], "depth": 2}, cancel_token=CancelToken())
    assert "error" not in out, out

    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    starts = [e for e in events if e.kind == "engine_search_start"]
    assert len(starts) == 1, f"expected 1 engine_search_start, got {len(starts)}"
    infos = [e for e in events if e.kind == "engine_info"]
    assert infos, "tool published no engine_info events"
    for e in starts + infos:
        assert e.game_id == "g-live"


@pytest.mark.asyncio
async def test_top_moves_cancel_returns_cancelled_marker(tmp_path: Path):
    engine_path = make_searching_fake_uci(
        tmp_path, "tm_cancel", score_cp=10, depth=3, bestmove="0000", pv="",
    )
    bus = EventBus()
    board = chess.Board()
    tool = make_top_moves_tool(
        _launcher_from_path(engine_path, bus), bus=bus, board_provider=lambda: board,
    )
    token = CancelToken()
    token.cancel()
    out = await tool({"moves": ["e4", "d4", "Nf3"], "depth": 3}, cancel_token=token)
    assert out.get("cancelled") is True
    assert "candidates" in out


@pytest.mark.asyncio
async def test_top_moves_returns_san_and_uci(tmp_path: Path):
    engine_path = make_searching_fake_uci(
        tmp_path, "tm_shape", score_cp=20, depth=4, bestmove="0000", pv="",
    )
    bus = EventBus()
    board = chess.Board()
    tool = make_top_moves_tool(
        _launcher_from_path(engine_path, bus), bus=bus, board_provider=lambda: board,
    )
    out = await tool({"moves": ["e4"], "depth": 4}, cancel_token=CancelToken())
    assert "error" not in out, out
    c = out["candidates"][0]
    assert "move_uci" in c
    assert "move_san" in c
    assert c["move_san"] != c["move_uci"]


def test_strip_move_prefix_removes_pgn_continuation():
    # Bare moves untouched.
    assert _strip_move_prefix("Nf3") == "Nf3"
    assert _strip_move_prefix("e4") == "e4"
    assert _strip_move_prefix("g1f3") == "g1f3"
    # Whitespace stripped.
    assert _strip_move_prefix("  Nf3  ") == "Nf3"
    # PGN continuation prefixes stripped.
    assert _strip_move_prefix("...d6") == "d6"
    assert _strip_move_prefix("...Nf6") == "Nf6"
    assert _strip_move_prefix("23...Nf6") == "Nf6"
    assert _strip_move_prefix("  23...  Nf6") == "Nf6"
    # Single dot (move-number separator) not a continuation -- left alone.
    assert _strip_move_prefix("1.e4") == "1.e4"


def test_parse_move_canonical_agrees_across_prefix_and_notation():
    # The shared parser must map every spelling of one move to the same
    # canonical UCI, so all callers (engine tools + the ai_analysis gate)
    # agree. SAN, PGN-continuation-prefixed SAN, and UCI all collapse to g1f3.
    board = chess.Board()
    for raw in ("Nf3", "...Nf3", "1...Nf3", "g1f3"):
        move = parse_move_canonical(board, raw)
        assert move is not None and move.uci() == "g1f3", raw
    # Illegal / unparseable yields None, not a guess.
    assert parse_move_canonical(board, "Nf6") is None      # black move, not legal for white
    assert parse_move_canonical(board, "zz9") is None


def _make_one_scoreless_fake(root: Path, name: str, scoreless_uci: str) -> str:
    """Fake UCI that returns a normal scored info line for every `go`
    EXCEPT when the command restricts to `searchmoves <scoreless_uci>`,
    where it emits only `bestmove` (no info/score). That candidate's
    last_info has no score -- the exact trigger for the scoreless-sort
    path (top_moves must rank it LAST, not float it to black's top)."""
    extra = (
        "    elif line.startswith('go') or line == 'stop':\n"
        f"        if 'searchmoves {scoreless_uci}' in line:\n"
        "            sys.stdout.write('bestmove 0000\\n')\n"
        "        else:\n"
        "            sys.stdout.write('info depth 6 score cp 50 nodes 100 time 10\\n')\n"
        "            sys.stdout.write('bestmove 0000\\n')\n"
        "        sys.stdout.flush()\n"
    )
    return _write_uci_stub(root, name, extra)


@pytest.mark.asyncio
async def test_top_moves_scoreless_candidate_sorts_last_for_black(tmp_path: Path):
    # Regression: a scoreless candidate must rank LAST, not float to
    # black's top -- it's partitioned out of the STM-POV sort, where a
    # numeric sentinel would otherwise misplace it.
    board = chess.Board()
    board.push_san("e4")  # black to move
    # a7a5 comes back scoreless; a7a6 and b7b6 score normally.
    engine_path = _make_one_scoreless_fake(tmp_path, "tm_noscore", "a7a5")
    bus = EventBus()
    tool = make_top_moves_tool(
        _launcher_from_path(engine_path, bus), bus=bus, board_provider=lambda: board,
    )
    out = await tool(
        {"moves": ["a6", "a5", "b6"], "depth": 4}, cancel_token=CancelToken(),
    )
    assert "error" not in out, out
    cands = out["candidates"]
    assert len(cands) == 3
    # The scoreless candidate (a5) is last; the scored ones precede it and
    # carry score_cp.
    assert cands[-1]["move_san"] == "a5"
    assert "score_cp" not in cands[-1]
    assert all("score_cp" in c for c in cands[:-1])


@pytest.mark.asyncio
async def test_top_moves_accepts_pgn_continuation_prefix(tmp_path: Path):
    # Model emits "...e4"; server strips the prefix so parse succeeds.
    engine_path = make_searching_fake_uci(
        tmp_path, "tm_pgn", score_cp=20, depth=4, bestmove="0000", pv="",
    )
    bus = EventBus()
    board = chess.Board()
    tool = make_top_moves_tool(
        _launcher_from_path(engine_path, bus), bus=bus, board_provider=lambda: board,
    )
    out = await tool({"moves": ["...e4"], "depth": 4}, cancel_token=CancelToken())
    assert "error" not in out, out
    sans = {c["move_san"] for c in out.get("candidates", [])}
    assert "e4" in sans


@pytest.mark.asyncio
async def test_top_moves_hides_the_pv_from_the_model(tmp_path: Path):
    # The model would copy the engine's continuation instead of playing its
    # own ideas; the PV still reaches the UI through engine_info.
    engine_path = make_searching_fake_uci(
        tmp_path, "tm_pv", score_cp=20, depth=4, bestmove="e2e4", pv="e2e4 e7e5",
    )
    bus = EventBus()
    queue = await bus.subscribe()
    board = chess.Board()
    tool = make_top_moves_tool(
        _launcher_from_path(engine_path, bus), bus=bus, board_provider=lambda: board,
    )
    out = await tool({"moves": ["e4"], "depth": 4}, cancel_token=CancelToken())
    assert "pv" not in out["candidates"][0], out
    published = []
    while not queue.empty():
        published.append(queue.get_nowait())
    assert any(
        e.kind == EVT_ENGINE_INFO and e.payload.get("pv_uci") == ["e2e4", "e7e5"]
        for e in published
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [True, False])
async def test_top_moves_depth_capped_at_the_default_in_a_live_game(monkeypatch, live):
    # live: the pick's final check searches deep, so the ranking doesn't
    board = chess.Board()
    depths: list = []

    async def one_search(engine_launcher, board, limit, *, root_moves=None, **kw):
        depths.append(limit.depth)
        return {"depth": limit.depth, "score": None, "pv": list(root_moves or [])[:1]}, False

    monkeypatch.setattr(tools_engine, "_run_one_search", one_search)
    cache = tools_engine.SearchCache(live_root_provider=lambda: board if live else None)
    tool = make_top_moves_tool(
        lambda: None, bus=EventBus(), board_provider=lambda: board,
        search_cache=cache, multipv_max_provider=lambda: 1,
    )
    deep = tools_engine._DEFAULT_TOP_MOVES_DEPTH + 6
    out = await tool({"moves": ["e4", "d4"], "depth": deep}, cancel_token=CancelToken())
    want = tools_engine._DEFAULT_TOP_MOVES_DEPTH if live else deep
    assert out["limits_used"]["depth"] == want
    assert set(depths) == {want}
    assert ("note" in out["limits_used"]) == live


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [True, False])
async def test_analyze_depth_capped_at_the_default_in_a_live_game(monkeypatch, live):
    # past positions keep their depth; live, the final check searches deep
    board = chess.Board()
    depths: list = []

    async def one_search(engine_launcher, board, limit, *, root_moves=None, **kw):
        depths.append(limit.depth)
        return {"depth": limit.depth, "score": None, "pv": []}, False

    monkeypatch.setattr(tools_engine, "_run_one_search", one_search)
    cache = tools_engine.SearchCache(live_root_provider=lambda: board if live else None)
    tool = tools_engine.make_analyze_tool(lambda: None, bus=EventBus(), search_cache=cache)
    deep = tools_engine.SEARCH_DEPTH + 6
    out = await tool({"fen": board.fen(), "depth": deep}, cancel_token=CancelToken())
    want = tools_engine.SEARCH_DEPTH if live else deep
    assert out["limits_used"]["depth"] == want
    assert depths == [want]
    assert ("note" in out["limits_used"]) == live


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.asyncio
async def test_top_moves_adds_the_engines_move_past_the_live_game(monkeypatch, live):
    # a list without the engine's move sends the model down weaker lines;
    # a live game keeps its one search
    from sturddle_view.play.tools_engine import SearchCache
    from .scripted_search import epd_after, scripted_search

    script = {
        (epd_after(), None): (30, ["d2d4"]),
        (epd_after(), "e2e4"): (20, ["e2e4"]),
        (epd_after(), "g1f3"): (10, ["g1f3"]),
        (epd_after(), "d2d4"): (30, ["d2d4"]),
    }
    monkeypatch.setattr(tools_engine, "_run_one_search", scripted_search(script, []))
    board = chess.Board()
    tool = make_top_moves_tool(
        lambda: None, bus=EventBus(), board_provider=lambda: board,
        search_cache=SearchCache(live_root_provider=lambda: board if live else None),
        multipv_max_provider=lambda: 1, add_engine_best=True,
    )
    out = await tool({"moves": ["e4", "Nf3"]}, cancel_token=CancelToken())
    picks = [(c["move_san"], c.get("engine_pick")) for c in out["candidates"]]
    if live:
        assert picks == [("e4", None), ("Nf3", None)]
    else:
        assert picks == [("d4", True), ("e4", None), ("Nf3", None)]


@pytest.mark.parametrize("code_mode", [True, False])
@pytest.mark.asyncio
async def test_top_moves_names_the_moves_an_ambiguous_one_fits(tmp_path: Path, code_mode):
    engine_path = make_searching_fake_uci(
        tmp_path, "tm_ambiguous", score_cp=10, depth=2, bestmove="0000", pv="",
    )
    bus = EventBus()
    board = chess.Board()
    for san in ("d4", "d5", "Nd2", "Nc6"):
        board.push_san(san)
    tool = make_top_moves_tool(
        _launcher_from_path(engine_path, bus), bus=bus, board_provider=lambda: board,
        code_mode=lambda: code_mode,
    )
    out = await tool({"moves": ["e4", "Nf3"], "depth": 2}, cancel_token=CancelToken())
    [err] = out["errors"]
    assert ("Ndf3, Ngf3" in err["detail"]) is code_mode
