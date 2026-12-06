"""E2E: the Settings dialog's Analysis tab engine picker (engine-only mode)
lists an engine added while the dialog is open, on the tab's next showing.

Skipped if Playwright is missing.
"""
from __future__ import annotations

import httpx
import pytest

pytest.importorskip("playwright.async_api")
pytestmark = pytest.mark.e2e

from .conftest import make_searching_fake_uci, serve_fake_engine, wait_perspective_ready  # noqa: E402

SETTINGS_BTN = "#settings-btn"
ANALYSIS_TAB = "wa-dialog wa-tab[panel='analysis']"
DISPLAY_TAB = "wa-dialog wa-tab[panel='display']"
ENGINE_OPTION = "wa-dialog .ai-model-field wa-option[value='{}']"
ADDED_ENGINE = "AddedEngine"


@pytest.fixture
def server(tmp_path):
    with serve_fake_engine(tmp_path) as base:
        yield base


async def test_engine_added_mid_dialog_shows_on_analysis_tab(server, make_page, tmp_path):
    base = server
    _ctx, page = await make_page()
    await page.goto(base + "/")
    await wait_perspective_ready(page)
    await page.click(SETTINGS_BTN)
    await page.click(ANALYSIS_TAB)
    selected = httpx.get(f"{base}/engines").json()["selected_id"]
    await page.locator(ENGINE_OPTION.format(selected)).wait_for(state="attached")

    r = httpx.post(f"{base}/engines", json={
        "name": ADDED_ENGINE, "path": make_searching_fake_uci(tmp_path, ADDED_ENGINE),
    })
    assert r.status_code == 201, r.text
    await page.click(DISPLAY_TAB)
    await page.click(ANALYSIS_TAB)
    await page.locator(ENGINE_OPTION.format(r.json()["id"])).wait_for(state="attached")
