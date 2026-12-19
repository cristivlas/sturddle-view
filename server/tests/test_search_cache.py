"""SearchCache: cross-tool engine-search reuse within a turn.

The cache lets the engine-backed tools (analyze, top_moves, recommend_move,
the recommend-verifier) skip a search when one this turn already reached at
least the requested depth on the same position+restriction. These tests
monkeypatch the underlying `_run_one_search` with an in-process fake -- no
real engine, no subprocess -- so a reuse is observable as "the search fn was
not called", and the suite stays in milliseconds.

Pinned behaviors:
- same (fen, root_moves) at <= the reached depth reuses (no second call),
- a deeper request than what was reached re-runs,
- free vs candidate-restricted (root_moves) are distinct keys,
- a different position is a distinct key,
- clear() drops everything (the per-turn boundary),
- a cancelled search is never cached.
"""
from __future__ import annotations

import chess
import pytest

from sturddle_view.events import EVT_ENGINE_INFO, EventBus
from sturddle_view.llm.cancel import CancelToken
from sturddle_view.play import tools_engine
from sturddle_view.play.tools_engine import SearchCache


class _FakeSearch:
    """Stand-in for `_run_one_search`: returns a canned InfoDict at a fixed
    reached depth, counts invocations, and honors the cancel token (a
    cancelled call returns an empty info with cancelled=True, mirroring the
    real pump's early-out)."""

    def __init__(self, reached_depth: int = 6) -> None:
        self.calls = 0
        self.reached_depth = reached_depth

    async def __call__(
        self, engine_launcher, board, limit, *,
        bus, game_id, cancel_token, root_moves=None, settings_provider=None, watch=None,
    ):
        self.calls += 1
        if cancel_token.cancelled:
            return {}, True
        return {"depth": self.reached_depth, "score": None, "pv": []}, False


@pytest.fixture
def _patched(monkeypatch):
    fake = _FakeSearch()
    monkeypatch.setattr(tools_engine, "_run_one_search", fake)
    return fake


def _limit(depth: int) -> chess.engine.Limit:
    return chess.engine.Limit(depth=depth)


async def _search(cache, board, depth, *, root_moves=None, token=None):
    return await cache.get_or_search(
        engine_launcher=lambda: None,
        board=board,
        limit=_limit(depth),
        bus=EventBus(),
        game_id="g",
        cancel_token=token or CancelToken(),
        root_moves=root_moves,
    )


@pytest.mark.asyncio
async def test_reuse_at_or_below_reached_depth(_patched, caplog):
    cache = SearchCache()
    board = chess.Board()
    await _search(cache, board, 6)
    with caplog.at_level("INFO", logger="sturddle_view.play.tools_engine"):
        info, cancelled = await _search(cache, board, 5)  # <= reached -> reuse
    assert _patched.calls == 1
    assert cancelled is False
    assert info.get("depth") == 6
    assert any("search cache hit" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_deeper_request_reruns(_patched):
    cache = SearchCache()
    board = chess.Board()
    await _search(cache, board, 6)
    await _search(cache, board, 20)  # reached 6 < 20 -> re-run
    assert _patched.calls == 2


@pytest.mark.asyncio
async def test_free_vs_restricted_are_distinct_keys(_patched):
    cache = SearchCache()
    board = chess.Board()
    move = chess.Move.from_uci("e2e4")
    await _search(cache, board, 6)
    await _search(cache, board, 6, root_moves=[move])
    assert _patched.calls == 2  # different root_moves -> different searches
    # ...each reuses on a repeat at its own key.
    await _search(cache, board, 6)
    await _search(cache, board, 6, root_moves=[move])
    assert _patched.calls == 2


@pytest.mark.asyncio
async def test_different_position_is_distinct_key(_patched):
    cache = SearchCache()
    start = chess.Board()
    after_e4 = chess.Board()
    after_e4.push_uci("e2e4")
    await _search(cache, start, 6)
    await _search(cache, after_e4, 6)
    assert _patched.calls == 2


@pytest.mark.asyncio
async def test_clocks_dont_split_key(_patched):
    # Same board, different halfmove/fullmove counters -> one key (epd()).
    cache = SearchCache()
    fen = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"
    a = chess.Board(fen)
    b = chess.Board(fen.replace("0 1", "9 42"))
    await _search(cache, a, 6)
    await _search(cache, b, 6)  # clocks differ, position same -> reuse
    assert _patched.calls == 1


@pytest.mark.asyncio
async def test_clear_drops_entries(_patched):
    cache = SearchCache()
    board = chess.Board()
    await _search(cache, board, 6)
    cache.clear()
    await _search(cache, board, 6)  # new turn -> must re-run
    assert _patched.calls == 2


@pytest.mark.asyncio
async def test_cache_hit_publishes_engine_info(_patched):
    # A live tool search publishes engine_info, which drives the board arrow
    # and the Search Lines window. A reuse must too, or both keep showing the
    # previous search while the panel names the move now under consideration.
    cache = SearchCache()
    board = chess.Board()
    move = chess.Move.from_uci("e2e4")
    await _search(cache, board, 6, root_moves=[move])
    bus = EventBus()
    queue = await bus.subscribe()

    await cache.get_or_search(
        engine_launcher=lambda: None, board=board, limit=_limit(6),
        bus=bus, game_id="g", cancel_token=CancelToken(), root_moves=[move],
    )

    assert _patched.calls == 1  # served from the cache
    kinds = []
    while not queue.empty():
        kinds.append(queue.get_nowait().kind)
    assert EVT_ENGINE_INFO in kinds


@pytest.mark.asyncio
async def test_cancelled_search_not_cached(_patched):
    cache = SearchCache()
    board = chess.Board()
    cancelled_token = CancelToken()
    cancelled_token.cancel()
    _info, cancelled = await _search(cache, board, 6, token=cancelled_token)
    assert cancelled is True
    # A fresh request for the same key must run the search (not cached).
    await _search(cache, board, 6)
    assert _patched.calls == 2



def _info(board, san, cp, depth, rank):
    return {
        "pv": [board.parse_san(san)], "depth": depth, "multipv": rank,
        "score": chess.engine.PovScore(chess.engine.Cp(cp), chess.WHITE),
    }

def _feed_trail(watch, board, san, cps, first_depth):
    """Feed `san`'s solo search one exact info per depth; the depth it
    stopped at, or None."""
    for depth, cp in enumerate(cps, start=first_depth):
        if watch(_info(board, san, cp, depth, 1)):
            return depth
    return None


def test_trail_watch_stops_once_the_move_trails_by_the_margin():
    board = chess.Board()
    best = _info(board, "d4", 0, 30, 1)
    margin = tools_engine.RECOMMEND_MARGIN_CP
    watch = tools_engine._TrailWatch(board, best, 28)
    # trailing from depth 26 on; no stop before the floor, then two depths in a row
    stopped = _feed_trail(watch, board, "e4", [-(margin + 30)] * 6, 26)
    assert stopped == 28
    assert watch.info["depth"] == 28


def test_trail_watch_runs_on_while_the_move_is_within_the_margin():
    board = chess.Board()
    best = _info(board, "d4", 0, 30, 1)
    margin = tools_engine.RECOMMEND_MARGIN_CP
    watch = tools_engine._TrailWatch(board, best, 28)
    assert _feed_trail(watch, board, "e4", [-(margin - 5)] * 8, 26) is None
    assert watch.info is None


def _feed_settle(watch, board, rows, first_depth=10):
    """Feed the whole search two lines per depth, rows of (best, cp, second,
    cp) from White's side; the depth it stopped at, or None."""
    for depth, (san1, cp1, san2, cp2) in enumerate(rows, start=first_depth):
        watch(_info(board, san1, cp1, depth, 1))
        if watch(_info(board, san2, cp2, depth, 2)):
            return depth
    return None


def _calm_watch(board, calm_from=20, calm_below=34):
    return tools_engine._SettleWatch(board, 27, calm_from=calm_from, calm_below=calm_below)


@pytest.mark.parametrize("calm_from,calm_below,stopped", [
    (20, 34, 20),
    (33, 34, 33),
    # never at the limit: that is the full check
    (34, 34, None),
])
def test_settle_watch_stops_calm_from_its_depth_short_of_the_limit(calm_from, calm_below, stopped):
    board = chess.Board()
    watch = _calm_watch(board, calm_from, calm_below)
    assert _feed_settle(watch, board, [("e4", 20, "d4", 10)] * 25) == stopped
    assert watch.calm is (stopped is not None)
    assert watch.tricky is None
    if stopped is not None:
        assert watch.calm_since == stopped - tools_engine.CALM_DEPTHS + 1


@pytest.mark.parametrize("early,late", [
    # the best line's eval falls
    (("e4", 80, "d4", 0), ("e4", 20, "d4", 0)),
    # the second line closes in on a flat best (the Re7 trap)
    (("e4", 80, "d4", 0), ("e4", 80, "d4", 55)),
    # the best move flips, both leads small
    (("e4", 25, "d4", 0), ("d4", 25, "e4", 0)),
])
def test_settle_watch_small_swing_rules_out_a_calm_stop(early, late):
    board = chess.Board()
    watch = _calm_watch(board)
    assert _feed_settle(watch, board, [early] * 5 + [late] * 20) is None
    assert watch.tricky is not None
    assert not watch.calm


def test_settle_watch_clear_lead_settles_a_tricky_position():
    board = chess.Board()
    watch = _calm_watch(board)
    rows = [("e4", 25, "d4", 0)] * 3 + [("d4", 25, "e4", 0)] * 2 + [("e4", 300, "d4", 0)] * 20
    assert _feed_settle(watch, board, rows) == 27
    assert watch.tricky is not None
    assert not watch.calm


def test_settle_watch_sacrifice_never_stops_calm():
    board = chess.Board()
    for san in ("e4", "e5", "Nf3", "Nc6"):
        board.push_san(san)
    watch = _calm_watch(board)
    assert _feed_settle(watch, board, [("Nd4", 20, "Bc4", 10)] * 25) is None
    assert not watch.calm
