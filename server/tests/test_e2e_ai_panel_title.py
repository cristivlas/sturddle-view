"""E2E: the AI panel title names the turn's model, plus the reasoning effort
it sends where one applies -- from the turn's ai_turn_info, so a browser
that did not start the turn (another device, e.g. a phone) titles it the
same, on desktop and in the stacked mobile layout.

Driven by a test hook that starts a turn whose model never answers; each
page is a fresh browser context, so it has no title of its own saved.
Skipped if Playwright is missing.
"""
from __future__ import annotations

import httpx
import pytest

pytest.importorskip("playwright.async_api")
pytestmark = pytest.mark.e2e

from .conftest import serve_unlaunched_engine  # noqa: E402

PLAY_PERSP = "#play-perspective"
AI_REHYDRATED_EVT = "sturddle:ai-rehydrated"
MODEL = "claude-test-model"
_PGN = (
    '[Event "?"]\n[Site "?"]\n[Date "????.??.??"]\n[Round "?"]\n'
    '[White "W"]\n[Black "B"]\n[Result "*"]\n\n'
    '1. e4 e5 2. Nf3 Nc6 *\n'
)
DESKTOP = {"width": 1600, "height": 1000}
PHONE = {"width": 400, "height": 860}
# The panel's title, wherever it is placed (dock slot, inline slot, WinBox).
TITLE_SHOWN = """(want) => [...document.querySelectorAll('.dock-slot-title, .wb-title')]
  .some((el) => el.offsetParent !== null && el.textContent === want)"""


@pytest.fixture
def server(tmp_path):
    with serve_unlaunched_engine(tmp_path) as base:
        yield base


def _start_turn(base: str, effort: str) -> None:
    game_id = httpx.post(f"{base}/game/import", json={"text": _PGN, "format": "pgn"}).json()["game_id"]
    httpx.post(
        f"{base}/_test/ai/start_silent_turn",
        json={"game_id": game_id, "model": MODEL, "effort": effort},
    ).raise_for_status()


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["desktop", "phone"])
@pytest.mark.parametrize("effort, title", [
    ("high", f"Analysis ({MODEL} · high effort)"),
    ("", f"Analysis ({MODEL})"),  # none applies
], ids=["effort", "no-effort"])
@pytest.mark.asyncio
async def test_title_names_model_and_effort_on_a_device_that_did_not_start(
    server, make_page, viewport, effort, title,
):
    _start_turn(server, effort)
    _ctx, page = await make_page(viewport=viewport)
    await page.goto(server + "/")
    await page.wait_for_selector(PLAY_PERSP)
    await page.wait_for_function(TITLE_SHOWN, arg=title)


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["desktop", "phone"])
@pytest.mark.asyncio
async def test_open_page_adopting_a_turn_titles_it(server, make_page, viewport):
    # The page is up (its mount-time replay done) before the turn starts
    # elsewhere: it adopts it live.
    _ctx, page = await make_page(viewport=viewport)
    await page.add_init_script(f"""
        window.__aiRehydrated = 0;
        window.addEventListener('{AI_REHYDRATED_EVT}', () => {{ window.__aiRehydrated += 1; }});
    """)
    await page.goto(server + "/")
    await page.wait_for_selector(PLAY_PERSP)
    await page.wait_for_function("() => window.__aiRehydrated >= 1")
    _start_turn(server, "high")
    await page.wait_for_function(TITLE_SHOWN, arg=f"Analysis ({MODEL} · high effort)")
