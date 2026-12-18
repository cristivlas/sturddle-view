"""E2E: the Play move list shows the current move after a trip to another tab
(Playwright/Chromium).

Leaving Play unmounts its view; the remounted list must bring the current move
back into view, wherever the user had scrolled.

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
CURRENT = f"{MOVE_LIST} .move-cell.is-current"
SETTLED = (
    "(id) => !!document.querySelector(id)"
    " && !document.querySelector('#perspective-root')?.classList.contains('is-pending')"
)
IN_VIEW = (
    "([list, cell]) => { const l = document.querySelector(list).getBoundingClientRect();"
    " const c = document.querySelector(cell)?.getBoundingClientRect();"
    " return !!c && c.top >= l.top && c.bottom <= l.bottom; }"
)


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
async def test_move_list_shows_current_after_tabs(server, make_page):
    httpx.post(f"{server}/_test/hve/install", json={"moves_uci": _long_game()}).raise_for_status()
    _ctx, page = await make_page(viewport=VIEWPORT)
    errors = watch_page_errors(page)
    await page.goto(server + "/")
    await wait_perspective_ready(page)
    httpx.post(f"{server}/game/sync", json={}).raise_for_status()
    await page.wait_for_selector(MOVE_ROW)

    await page.wait_for_function(IN_VIEW, arg=[MOVE_LIST, CURRENT])
    await page.evaluate("(sel) => { document.querySelector(sel).scrollTop = 0; }", MOVE_LIST)
    assert not await page.evaluate(IN_VIEW, [MOVE_LIST, CURRENT]), "precondition: scrolled away"

    await page.click(OTHER_TAB)
    await page.wait_for_function(SETTLED, arg="#engines-perspective")
    await page.click(PLAY_TAB)
    await wait_perspective_ready(page)
    await page.wait_for_selector(MOVE_ROW)

    await page.wait_for_function(IN_VIEW, arg=[MOVE_LIST, CURRENT])
    assert_no_page_errors(errors)
