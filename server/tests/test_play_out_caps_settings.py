"""play_out caps as settings: ideas per turn, moves per idea, the step fail
margin and the step search depth come from Settings each turn, and every
text the model reads (system prompt, tool descriptions, cards) names the
caps in force, never a stale default.
"""
from __future__ import annotations

import chess
import pytest
from fastapi.testclient import TestClient

from sturddle_view.app import create_app
from sturddle_view.config import Settings
from sturddle_view.engines import EngineRegistry
from sturddle_view.events import EventBus
from sturddle_view.llm.cancel import CancelToken
from sturddle_view.llm.prompts import COACH_MODE, assemble_system_prompt, render_red_team
from sturddle_view.llm.tool_progress import reporting_progress
from sturddle_view.llm.tools import ToolRegistry, ToolSpec
from sturddle_view.play import tools_engine
from sturddle_view.play.play_out_caps import (
    MARGIN_SLOT,
    MAX_IDEAS,
    MAX_IDEAS_SLOT,
    MAX_MOVES_SLOT,
    PLAY_OUT_DEPTH,
    PLAY_OUT_MARGIN_CP,
    PLAY_OUT_MAX_MOVES,
    PlayOutCaps,
    play_out_caps,
    render_caps,
)
from sturddle_view.play.tools_engine import (
    PLAY_OUT_TOOL_SPEC,
    AimTest,
    PlayOutRecord,
    make_play_out_tool,
    make_test_aim_tool,
)

from .conftest import REGISTRY_FILE
from .scripted_search import epd_after, scripted_search

CAP_FIELDS = ("ai_max_ideas", "ai_play_out_max_moves", "ai_play_out_margin", "ai_play_out_depth")
# Start: White +30; 1.f3 ...e5 leaves White at -100, a 130cp drop.
_SCRIPT = {
    (epd_after(), None): (30, ["d2d4", "d7d5"]),
    (epd_after("e4"), None): (-25, ["e7e5", "g1f3"]),
    (epd_after("e4", "e5"), None): (28, ["d2d4"]),
    (epd_after("e4", "e5", "Nf3"), None): (-20, ["b8c6"]),
    (epd_after("f3"), None): (100, ["e7e5"]),
    (epd_after("d4"), None): (-30, ["d7d5"]),
}


def _settings(**caps) -> Settings:
    return Settings(token="t", auth_disabled=True, **caps)


def _tool(monkeypatch, settings: Settings, record: PlayOutRecord | None = None):
    monkeypatch.setattr(tools_engine, "_run_one_search", scripted_search(_SCRIPT, []))
    board = chess.Board()
    record = record or PlayOutRecord(settings_provider=lambda: settings)
    return make_play_out_tool(
        lambda: None, bus=EventBus(), board_provider=lambda: board, record=record,
        settings_provider=lambda: settings,
    )


async def _step(tool, idea: str, move: str) -> dict:
    return await tool({"idea": idea, "move": move}, cancel_token=CancelToken())


# --- caps + rendering -------------------------------------------------------

def test_caps_default_to_the_module_fallbacks():
    assert play_out_caps(None) == PlayOutCaps(
        MAX_IDEAS, PLAY_OUT_MAX_MOVES, PLAY_OUT_MARGIN_CP, PLAY_OUT_DEPTH,
    )
    assert play_out_caps(Settings(token="t")) == play_out_caps(None)


def test_caps_read_from_settings():
    s = _settings(ai_max_ideas=5, ai_play_out_max_moves=4, ai_play_out_margin=80, ai_play_out_depth=9)
    assert play_out_caps(s) == PlayOutCaps(max_ideas=5, max_moves=4, margin_cp=80, depth=9)


def test_caps_bind_to_their_env_vars(monkeypatch):
    for var, value in (
        ("SV_AI_MAX_IDEAS", "6"), ("SV_AI_PLAY_OUT_MAX_MOVES", "3"),
        ("SV_AI_PLAY_OUT_MARGIN", "70"), ("SV_AI_PLAY_OUT_DEPTH", "11"),
    ):
        monkeypatch.setenv(var, value)
    assert play_out_caps(Settings(token="t")) == PlayOutCaps(6, 3, 70, 11)


def test_render_fills_every_slot():
    text = f"{MAX_IDEAS_SLOT} ideas, {MAX_MOVES_SLOT} moves, {MARGIN_SLOT}cp; {{other}}"
    assert render_caps(text, PlayOutCaps(7, 4, 65, 12)) == "7 ideas, 4 moves, 65cp; {other}"


def test_registry_renders_every_text_the_model_reads():
    spec = ToolSpec(
        name="t", description=f"at most {MAX_IDEAS_SLOT}", input_schema={"type": "object"},
        card=f"margin {MARGIN_SLOT}",
    )
    registry = ToolRegistry(render=lambda text: render_caps(text, PlayOutCaps(7, 4, 65, 12)))
    registry.register(spec, lambda *a, **k: None)
    assert registry.spec("t").description == "at most 7"
    assert registry.spec("t").card == "margin 65"
    assert registry.specs()[0].description == "at most 7"
    assert registry.schemas()[0]["description"] == "at most 7"
    assert registry.render(f"{MAX_MOVES_SLOT} moves") == "4 moves"
    # the stored spec keeps its slots: a later read renders the caps then
    assert spec.description == f"at most {MAX_IDEAS_SLOT}"


def test_registry_without_render_leaves_texts_alone():
    registry = ToolRegistry()
    registry.register(PLAY_OUT_TOOL_SPEC, lambda *a, **k: None)
    assert registry.spec("play_out") is PLAY_OUT_TOOL_SPEC
    assert registry.render("x") == "x"


def test_system_prompt_names_the_caps_in_force():
    raw = assemble_system_prompt(COACH_MODE, tools=[PLAY_OUT_TOOL_SPEC])
    assert MAX_IDEAS_SLOT in raw
    # the app's render also fills the red-team slots
    shown = render_red_team(render_caps(raw, PlayOutCaps(5, 3, 40, 10)), live=False)
    assert "pick up to 5 concrete ideas" in shown
    assert "At most 5 ideas per turn, 3 of your moves each" in shown
    assert "more than 40cp" in shown
    assert "{" not in shown.replace("{}", "")


# --- the app wires the settings into the model's texts ----------------------

def _app(tmp_path, settings: Settings):
    return create_app(settings=settings, engine_registry=EngineRegistry(path=tmp_path / REGISTRY_FILE))


def test_app_registries_follow_the_settings(tmp_path):
    settings = _settings(ai_max_ideas=4, ai_play_out_max_moves=3, ai_play_out_margin=60)
    app = _app(tmp_path, settings)
    play_out = app.state.ai_tool_registry.spec("play_out").description
    assert "At most 4 ideas per turn, 3 of your moves each" in play_out
    assert "more than 60cp" in play_out
    assert "60cp below the opponent's best" in app.state.ai_verifier_registry.spec("test_aim").card
    # a change applies on the next read, no restart
    app.state.settings.ai_max_ideas = 2
    assert "At most 2 ideas" in app.state.ai_tool_registry.spec("play_out").description


# --- settings API + persistence ---------------------------------------------

@pytest.fixture
def client(tmp_path):
    with TestClient(_app(tmp_path, _settings())) as c:
        yield c


def test_settings_snapshot_carries_the_caps(client):
    body = client.get("/settings").json()
    assert {f: body[f] for f in CAP_FIELDS} == {
        "ai_max_ideas": MAX_IDEAS, "ai_play_out_max_moves": PLAY_OUT_MAX_MOVES,
        "ai_play_out_margin": PLAY_OUT_MARGIN_CP, "ai_play_out_depth": PLAY_OUT_DEPTH,
    }


@pytest.mark.parametrize("field, value", [
    ("ai_max_ideas", 1), ("ai_play_out_max_moves", 1),
    ("ai_play_out_margin", 0), ("ai_play_out_depth", 1),
    ("ai_max_ideas", 9), ("ai_play_out_margin", 250),
])
def test_cap_round_trips(client, field, value):
    assert client.put("/settings", json={field: value}).status_code == 200
    assert client.get("/settings").json()[field] == value


@pytest.mark.parametrize("field, value", [
    ("ai_max_ideas", 0), ("ai_play_out_max_moves", 0),
    ("ai_play_out_margin", -1), ("ai_play_out_depth", 0),
    ("ai_max_ideas", "many"),
])
def test_cap_below_floor_or_not_int_rejected(client, field, value):
    r = client.put("/settings", json={field: value})
    assert r.status_code == 400
    assert field in r.json()["detail"]


def test_caps_persist(tmp_path):
    p = tmp_path / "settings.json"
    s = Settings()
    s.ai_max_ideas, s.ai_play_out_max_moves, s.ai_play_out_margin, s.ai_play_out_depth = 5, 3, 70, 11
    s.save_persisted(p)
    fresh = Settings()
    fresh.apply_persisted(p)
    assert play_out_caps(fresh) == PlayOutCaps(5, 3, 70, 11)
    fresh.reset_persisted()
    assert play_out_caps(fresh) == play_out_caps(None)


# --- the tools enforce the caps in force -------------------------------------

def test_record_takes_the_idea_cap_at_turn_start():
    settings = _settings(ai_max_ideas=1)
    record = PlayOutRecord(settings_provider=lambda: settings)
    record.admit("one")
    assert not record.has_room("two")
    # mid-turn change: the turn keeps its cap
    settings.ai_max_ideas = 3
    assert not record.has_room("two")
    record.clear()
    record.admit("one")
    assert record.has_room("two")


def test_grant_is_spent_past_the_settings_cap():
    record = PlayOutRecord(settings_provider=lambda: _settings(ai_max_ideas=1))
    record.admit("one")
    assert not record.grant_spent
    record.grant_idea()
    record.admit("granted")
    assert record.grant_spent


@pytest.mark.asyncio
@pytest.mark.usefixtures("root_yardstick")
async def test_play_out_refuses_an_idea_past_the_settings_cap(monkeypatch):
    tool = _tool(monkeypatch, _settings(ai_max_ideas=1))
    assert "error" not in await _step(tool, "a", "e4")
    assert (await _step(tool, "b", "d4"))["error"] == "idea_limit"


@pytest.mark.asyncio
@pytest.mark.usefixtures("root_yardstick")
async def test_play_out_stops_an_idea_at_the_settings_move_cap(monkeypatch):
    tool = _tool(monkeypatch, _settings(ai_play_out_max_moves=1))
    assert "error" not in await _step(tool, "e4 idea", "e4")
    out = await _step(tool, "e4 idea", "Nf3")
    assert out["error"] == "idea_done"
    assert "its 1 moves" in out["detail"]


@pytest.mark.parametrize("margin, failed", [(129, True), (130, False), (200, False)])
@pytest.mark.asyncio
@pytest.mark.usefixtures("root_yardstick")
async def test_play_out_fails_a_step_past_the_settings_margin(monkeypatch, margin, failed):
    # 1.f3 drops 130cp
    out = await _step(_tool(monkeypatch, _settings(ai_play_out_margin=margin)), "f3", "f3")
    assert out["drop_cp"] == 130
    assert out.get("failed", False) is failed


@pytest.mark.asyncio
@pytest.mark.usefixtures("root_yardstick")
async def test_play_out_searches_at_the_settings_depth(monkeypatch):
    tool = _tool(monkeypatch, _settings(ai_play_out_depth=6))
    log: list = []

    async def progress(name, input_):
        log.append(input_)

        async def finish(_output):
            pass

        return finish

    with reporting_progress(progress):
        await _step(tool, "e4", "e4")
    # e4 is quiet: searched past the play-out depth
    assert log == [{"depth": 6 + tools_engine.QUIET_EXTRA_DEPTH}]


@pytest.mark.parametrize("margin, sound", [(59, False), (60, True)])
@pytest.mark.asyncio
async def test_test_aim_judges_replies_by_the_settings_margin(monkeypatch, margin, sound):
    # After 1.e4 the best reply ...e5 is level; ...a6 scores 60cp worse.
    script = {
        (epd_after("e4"), None): (0, ["e7e5", "g1f3", "b8c6", "d2d4", "e5d4"]),
        (epd_after("e4"), "a7a6"): (-60, ["a7a6", "d2d4"]),
        (epd_after("e4", "a6"), "d2d4"): (60, ["d2d4"]),
    }
    monkeypatch.setattr(tools_engine, "_run_one_search", scripted_search(script, []))
    board = chess.Board()
    settings = _settings(ai_play_out_margin=margin)
    tool = make_test_aim_tool(
        lambda: None, bus=EventBus(), board_provider=lambda: board,
        aim_provider=lambda: AimTest(chess.Move.from_uci("e2e4"), "d4"),
        settings_provider=lambda: settings,
    )
    out = await tool({"reply": "a6"}, cancel_token=CancelToken())
    assert out["sound"] is sound
