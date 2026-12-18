"""E2E: the Play move list keeps its scroll spot across a trip to another tab
(Playwright/Chromium).

Leaving Play unmounts its view; the remounted list must return to where the
user scrolled, not jump to the latest move.

Skipped if Playwright/Chromium isn't installed.
"""
from __future__ import annotations

import chess
import httpx
import pytest

pytest.importorskip("playwright.async_api")
pytestmark = pytest.mark.e2e

from .conftest import (  # noqa: E402
    assert_no_page_errors,
    e2e_env,
    run_uvicorn_subprocess,
    wait_perspective_ready,
    watch_page_errors,
)

VIEWPORT = {"width": 1400, "height": 900}
PLIES = 80
MOVE_LIST = ".move-list"
MOVE_ROW = f"{MOVE_LIST} .move-row"
PLAY_TAB = 'button[data-perspective="play"]'
OTHER_TAB = 'button[data-perspective="engines"]'
# Room either way of the spot (fractional scrollTop under display scaling).
SPOT_SLACK_PX = 2
SETTLED = (
    "(id) => !!document.querySelector(id)"
    " && !document.querySelector('#perspective-root')?.classList.contains('is-pending')"
)
SCROLL = "(sel) => { const el = document.querySelector(sel);" \
    " return { top: el.scrollTop, max: el.scrollHeight - el.clientHeight }; }"


@pytest.fixture
def server(tmp_path):
    with run_uvicorn_subprocess(env_overrides=e2e_env(tmp_path)) as base:
        yield base


def _long_game() -> list[str]:
    """PLIES legal moves, the same every run, never ending the game."""
    board = chess.Board()
    moves = []
    for i in range(PLIES):
        legal = sorted((m for m in board.legal_moves), key=lambda m: m.uci())
        for k in range(len(legal)):
            m = legal[(i * 7 + k) % len(legal)]
            board.push(m)
            if not board.is_game_over(claim_draw=True):
                break
            board.pop()
        moves.append(m.uci())
    return moves


@pytest.mark.asyncio
@pytest.mark.parametrize("install", [
    pytest.param({"view_mode": True, "view_moves_uci": _long_game()}, id="view"),
    pytest.param({"moves_uci": _long_game()}, id="play"),
])
async def test_move_list_keeps_spot_across_tabs(server, make_page, install):
    httpx.post(f"{server}/_test/hve/install", json=install).raise_for_status()
    _ctx, page = await make_page(viewport=VIEWPORT)
    errors = watch_page_errors(page)
    await page.goto(server + "/")
    await wait_perspective_ready(page)
    httpx.post(f"{server}/game/sync", json={}).raise_for_status()
    await page.wait_for_selector(MOVE_ROW)

    state = await page.evaluate(SCROLL, MOVE_LIST)
    assert state["max"] > 0, "precondition: the move list overflows"
    spot = state["max"] // 2
    await page.evaluate("([sel, top]) => { document.querySelector(sel).scrollTop = top; }", [MOVE_LIST, spot])

    await page.click(OTHER_TAB)
    await page.wait_for_function(SETTLED, arg="#engines-perspective")
    await page.click(PLAY_TAB)
    await wait_perspective_ready(page)
    await page.wait_for_selector(MOVE_ROW)

    await page.wait_for_function(
        "([sel, spot, slack]) => Math.abs(document.querySelector(sel).scrollTop - spot) <= slack",
        arg=[MOVE_LIST, spot, SPOT_SLACK_PX],
    )
    assert_no_page_errors(errors)
