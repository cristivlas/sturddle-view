"""E2E: Settings > Analysis keeps the agent-loop caps in an accordion of two
sections (Search limits, Ideas): exactly one open at all times, switching
never changes the area's or the dialog's height, and an edited cap is
saved. Skipped if Playwright is missing.
"""
from __future__ import annotations

import json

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

OPEN_ANALYSIS_TAB = (
    "window.dispatchEvent(new CustomEvent('sturddle:open-settings', { detail: { tab: 'analysis' } }))"
)
SECTIONS = ".ai-caps wa-details"
OPEN_STATES = f"() => [...document.querySelectorAll('{SECTIONS}')].map((d) => d.open)"
# Layout heights (offsetHeight: blind to the dialog's scale-in transform)
# once no section is mid-animation: the area and the dialog panel.
HEIGHTS = """() => {
  const dialog = document.querySelector('wa-dialog[open]');
  const panel = dialog.shadowRoot.querySelector('[part~="dialog"]');
  return [document.querySelector('.ai-caps').offsetHeight, panel.offsetHeight];
}"""
# The open section fits the reserve: nothing clipped.
FITS = "() => { const a = document.querySelector('.ai-caps'); return a.scrollHeight <= a.clientHeight; }"
SETTLED = f"""() => [...document.querySelectorAll('{SECTIONS}')].every((d) =>
  d.shadowRoot.querySelector('[part~="content"]').getAnimations().length === 0)"""
IDEAS_PER_TURN = 4  # index among the cap inputs: Search limits' four come first


def _env(tmp_path) -> dict:
    # AI on, so the cap inputs are live; the Ollama URL refuses at once.
    return {
        **e2e_env(tmp_path),
        "SV_AI_ENABLED": "1", "SV_AI_PROVIDER": "ollama", "SV_AI_BASE_URL": "http://127.0.0.1:9",
    }


async def _open(page, base):
    await page.goto(base + "/")
    await page.wait_for_selector("#play-perspective")
    await wait_perspective_ready(page)
    await page.evaluate(OPEN_ANALYSIS_TAB)
    await page.wait_for_function(f"() => document.querySelectorAll('{SECTIONS}').length === 2")
    await page.wait_for_function(SETTLED)


async def _toggle(page, index: int, expected: list[bool]):
    await page.locator(SECTIONS).nth(index).locator("summary, [part~=header]").first.click()
    want = json.dumps(json.dumps(expected, separators=(",", ":")))
    await page.wait_for_function(f"() => JSON.stringify(({OPEN_STATES})()) === {want}")
    await page.wait_for_function(SETTLED)


@pytest.mark.asyncio
async def test_one_section_open_and_height_fixed(tmp_path, make_page):
    with run_uvicorn_subprocess(env_overrides=_env(tmp_path)) as base:
        _ctx, page = await make_page()
        errors = watch_page_errors(page)
        await _open(page, base)
        assert await page.evaluate(OPEN_STATES) == [True, False]
        assert await page.evaluate(FITS)
        before = await page.evaluate(HEIGHTS)
        # opening Ideas closes Search limits
        await _toggle(page, 1, [False, True])
        assert await page.evaluate(HEIGHTS) == before
        assert await page.evaluate(FITS)
        # collapsing the open one rolls to the next: never all closed
        await _toggle(page, 1, [True, False])
        assert await page.evaluate(HEIGHTS) == before
        assert_no_page_errors(errors)


@pytest.mark.asyncio
async def test_edited_cap_is_saved(tmp_path, make_page):
    with run_uvicorn_subprocess(env_overrides=_env(tmp_path)) as base:
        _ctx, page = await make_page()
        await _open(page, base)
        await _toggle(page, 1, [False, True])
        field = page.locator(".ai-cap-input").nth(IDEAS_PER_TURN).locator("input")
        async with page.expect_response(
            lambda r: r.url.endswith("/settings") and r.request.method == "PUT"
        ) as resp:
            await field.fill("5")
        assert (await resp.value).ok
        saved = json.loads((tmp_path / "settings.json").read_text())
        assert saved["ai_max_ideas"] == 5
