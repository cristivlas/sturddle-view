"""Engine-only analysis requests MultiPV lines (SV_ANALYSIS_MULTIPV, capped
by the engine's MultiPV max; single-line when the engine has no MultiPV),
and the /game/sync replay cache keeps one merged payload per (depth, rank)
row of the live search, in last-update order."""
from __future__ import annotations

import chess
import chess.engine
import pytest

from sturddle_view.config import _DEFAULT_ANALYSIS_MULTIPV, Settings
from sturddle_view.engines import UCI_OPT_MULTIPV
from sturddle_view.events import EVT_BOARD_UPDATE, EVT_ENGINE_INFO, Event, EventBus
from sturddle_view.play.human_vs_engine import HumanVsEngine
from sturddle_view.play.mode import Mode

ENGINE_MAX_LINES = 2
# Well above any configured line count.
ENGINE_ROOMY_MAX_LINES = 500
GAME_ID = "g1"


def _multipv_option(max_lines: int) -> chess.engine.Option:
    return chess.engine.Option(UCI_OPT_MULTIPV, "spin", 1, 1, max_lines, [])


def _info(rank: int, depth: int, move: str) -> chess.engine.InfoDict:
    return {
        "multipv": rank, "depth": depth,
        "score": chess.engine.PovScore(chess.engine.Cp(rank), chess.WHITE),
        "pv": [chess.Move.from_uci(move)],
    }


def _replayed(published) -> list[tuple]:
    return [(ev.payload["depth"], ev.payload["multipv"], ev.payload["pv_uci"][0],
             ev.payload.get("nodes"))
            for ev in published if ev.kind == EVT_ENGINE_INFO]


class _FakeAnalysis:
    """Async-iterable analysis that yields canned infos, then ends."""

    def __init__(self, infos):
        self._infos = list(infos)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._infos:
            raise StopAsyncIteration
        return self._infos.pop(0)

    async def wait(self):
        return chess.engine.BestMove(None, None)

    def stop(self):
        pass


class _FakeEngine:
    def __init__(self, options, infos=()):
        self.options = options
        self.infos = infos
        self.multipv = "unset"

    async def analysis(self, board, multipv=None, **_kw):
        self.multipv = multipv
        return _FakeAnalysis(self.infos)


def _hve(monkeypatch, engine, *, analysis_multipv=None) -> tuple[HumanVsEngine, list]:
    settings = Settings()
    if analysis_multipv is not None:
        settings.analysis_multipv = analysis_multipv
    h = HumanVsEngine(engine_path="/p/engine", bus=EventBus(), settings=settings)
    h._board = chess.Board()
    h._game_id = GAME_ID
    h._mode = Mode.ANALYZING
    published: list = []

    publish = h._bus.publish

    async def _cap(ev):
        published.append(ev)
        await publish(ev)
    h._bus.publish = _cap

    async def _cleanup():
        pass

    async def _fake_spawn(_sup, _settings):
        return engine, _cleanup
    monkeypatch.setattr("sturddle_view.play.human_vs_engine.make_analysis_supervisor",
                        lambda *_a: None)
    monkeypatch.setattr("sturddle_view.play.human_vs_engine.spawn_analysis_engine", _fake_spawn)
    return h, published


@pytest.mark.parametrize(("options", "setting", "want"), [
    ({UCI_OPT_MULTIPV: _multipv_option(ENGINE_ROOMY_MAX_LINES)}, None, _DEFAULT_ANALYSIS_MULTIPV),
    ({UCI_OPT_MULTIPV: _multipv_option(ENGINE_MAX_LINES)}, None, ENGINE_MAX_LINES),
    ({}, None, None),  # no MultiPV option: plain single-line search
    ({UCI_OPT_MULTIPV: _multipv_option(ENGINE_ROOMY_MAX_LINES)}, 1, None),  # setting disables
])
async def test_run_analysis_requests_capped_multipv(monkeypatch, options, setting, want):
    engine = _FakeEngine(options)
    h, _ = _hve(monkeypatch, engine, analysis_multipv=setting)
    await h._run_analysis(GAME_ID, chess.Board())
    assert engine.multipv == want


async def test_replay_cache_keeps_merged_rows_in_update_order(monkeypatch):
    # Rank 2 trails a depth; a pv-less update keeps the row's pv and moves
    # it last, so the replay ends on each rank's latest info (the arrow's).
    infos = [_info(1, 1, "e2e4"), _info(1, 2, "d2d4"), _info(2, 1, "g1f3"),
             {"multipv": 1, "depth": 2, "nodes": 500}]
    engine = _FakeEngine({UCI_OPT_MULTIPV: _multipv_option(ENGINE_MAX_LINES)}, infos)
    h, published = _hve(monkeypatch, engine)
    await h._run_analysis(GAME_ID, chess.Board())

    published.clear()
    await h.republish_search_info(full=True)
    assert _replayed(published) == [
        (1, 1, "e2e4", None), (1, 2, "g1f3", None), (2, 1, "d2d4", 500),
    ]


async def test_rows_outlive_the_search_until_the_next_one(monkeypatch):
    # A think's rows, and an AI tool's published straight to the bus, stay
    # (as the client's table does) until a new depth-1 best line; other
    # games' don't.
    h, published = _hve(monkeypatch, None)
    engine = _FakeEngine({}, [_info(1, 1, "e2e4")])
    await h._search_round(engine, chess.Board(), chess.engine.Limit(depth=1), GAME_ID, options={})
    await h._bus.publish(Event(kind=EVT_ENGINE_INFO, game_id=GAME_ID, payload={
        "depth": 2, "multipv": 1, "pv_uci": ["d2d4"]}))

    async def _replay():
        published.clear()
        await h.republish_search_info(full=True)
        return _replayed(published)
    assert await _replay() == [(1, 1, "e2e4", None), (2, 1, "d2d4", None)]
    await h._bus.publish(Event(kind=EVT_BOARD_UPDATE, game_id="g2", payload={}))
    assert await _replay() == []
    await h._bus.publish(Event(kind=EVT_ENGINE_INFO, game_id=GAME_ID, payload={
        "depth": 1, "multipv": 1, "pv_uci": ["c2c4"]}))
    assert await _replay() == [(1, 1, "c2c4", None)]
