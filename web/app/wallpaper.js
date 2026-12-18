// Wallpaper: one global image (server-stored), shared by every view that
// mounts it, painted behind a view's region on desktop. Picked from the
// user's machine or a bundled theme's, through a ribbon button's Appearance
// menu (Theme / None, Custom image, Background: Fit / Fade, Board), also
// opened by right-clicking the region's bare background. Content above it
// simply covers it.

import { APP_EVT } from "./app-events.js";
import { boardFadePct, paintBoardFade, saveBoardFade } from "./board-fade.js";
import { mqTouch, NO_WALLPAPER_QUERIES, noWallpaper } from "./breakpoints.js";
import { reportError } from "./dialogs.js";
import { isRemote } from "./role.js";
import {
  attachMenuNav, focusFirstItem, isContextMenuClaimed, isKeyboardContextMenu, makeMenuHost, MENU_CHECKED_CLASS,
  MENU_SEPARATOR_HTML, positionMenu, positionMenuAt, setFlyoutSide, sliderRowHtml, submenuHtml, wireMenuToggle,
  wireSliderRow,
} from "./menu-nav.js";
import { FADE_MAX_PCT, FADE_STEP_PCT } from "./panel-fade.js";
import { ribbonAnchor } from "./ribbon-overflow.js";
import { applyThemePreset, clearPanelInks, clearThemePreset, isThemeModified } from "./theme.js";
import { activeThemePreset, rememberThemePreset, syncThemePreset } from "./theme-preset.js";
import { escapeHtml, PCT_SUFFIX, WALLPAPER_CLASS } from "./wb-utils.js";

const WALLPAPER_PATH = "/wallpaper";
const INFO_PATH = `${WALLPAPER_PATH}/info`;
const STYLE_PATH = `${WALLPAPER_PATH}/style`;
const THEME_PATH = `${WALLPAPER_PATH}/theme`;
const ACCEPT_TYPES = "image/png,image/jpeg,image/webp";
const URL_VAR = "--wallpaper";
const FADE_VAR = "--wallpaper-fade";
const FIT_ATTR = "data-wallpaper-fit";
const BTN_LABEL = "Appearance";
const ICON = "image";
const ITEM = Object.freeze({ CHOOSE: "choose", REMOVE: "remove" });
const ITEM_LABEL = Object.freeze({ [ITEM.CHOOSE]: "Custom image...", [ITEM.REMOVE]: "None" });
const BACKGROUND_LABEL = "Background";
const FIT_LABEL = "Fit";
const FADE_LABEL = "Fade";
const THEMES_LABEL = "Theme";
const BOARD_LABEL = "Board";
// The menu's two sliders, told apart.
const SLIDER_KEY = Object.freeze({ FADE: "fade", BOARD: "board" });
const SET_FAIL_MSG = "Set wallpaper failed";
const THEME_FAIL_MSG = "Set theme failed";
const REMOVE_FAIL_MSG = "Remove wallpaper failed";
const LOAD_FAIL_MSG = "Load wallpaper failed";
const STYLE_FAIL_MSG = "Save wallpaper style failed";
const SETTINGS_FAIL_MSG = "Load settings failed";
const MODIFIED_CLASS = "theme-modified";
const MODIFIED_TIP = "Modified -- click to reset";

// Last info any mount loaded: a view switch paints at once, then refreshes.
let cachedInfo = null;

const capitalize = (s) => s.charAt(0).toUpperCase() + s.slice(1);

// Raw-body PUT (the shared api() helper sends JSON only); throws the same
// error shape so reportError renders it alike.
async function uploadImage(file) {
  const r = await fetch(WALLPAPER_PATH, {
    method: "PUT", headers: { "Content-Type": file.type }, body: file,
  });
  if (!r.ok) throw new Error(`PUT ${WALLPAPER_PATH} -> ${r.status} ${await r.text()}`);
  return r.json();
}

const hasImage = (info) => info.version != null;

// A style submenu. Disabled without an image, since its settings would show
// nothing (styles.css keeps it shut).
const styleSubmenuHtml = (label, inner, info) => submenuHtml(label, inner, !hasImage(info));

function itemHtml(item, disabled) {
  return `<li><button type="button" class="tmb-dd-item" data-item="${item}"${disabled ? " disabled" : ""}>`
    + `${ITEM_LABEL[item]}</button></li>`;
}

// Theme submenu: one item per theme by name, then None (no image, theme's or
// custom); disabled when it has nothing to offer.
function themesHtml(info) {
  const none = !hasImage(info);
  const byName = [...info.themes].sort((a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: "base" }));
  const items = byName.map(({ id, name }) => {
    const cls = id === info.theme ? ` ${MENU_CHECKED_CLASS}` : "";
    return `<li><button type="button" class="tmb-dd-item${cls}" `
      + `data-theme="${escapeHtml(id)}">${escapeHtml(name)}</button></li>`;
  }).join("");
  return submenuHtml(THEMES_LABEL, items + (items ? MENU_SEPARATOR_HTML : "") + itemHtml(ITEM.REMOVE, none),
    !items && none);
}

// Fit submenu, the current fit checked.
function fitHtml(info) {
  const opts = info.fits.map((f) => {
    const cls = f === info.fit ? ` ${MENU_CHECKED_CLASS}` : "";
    return `<li><button type="button" class="tmb-dd-item${cls}" data-fit="${escapeHtml(f)}">`
      + `${escapeHtml(capitalize(f))}</button></li>`;
  }).join("");
  return styleSubmenuHtml(FIT_LABEL, opts, info);
}

// Fade flyout: the slider and its live value.
function fadeHtml(info) {
  return styleSubmenuHtml(FADE_LABEL,
    sliderRowHtml({ max: info.fade_max, step: FADE_STEP_PCT, value: info.fade, key: SLIDER_KEY.FADE }), info);
}

// Background flyout: choosing a custom image, then its Fit and Fade.
const backgroundHtml = (info) => submenuHtml(BACKGROUND_LABEL,
  itemHtml(ITEM.CHOOSE, false) + MENU_SEPARATOR_HTML + fitHtml(info) + fadeHtml(info));

// The Board slider shows opacity; board-fade.js keeps transparency.
const flipPct = (pct) => FADE_MAX_PCT - pct;

// Board flyout: the squares' opacity.
function boardHtml(info) {
  return styleSubmenuHtml(BOARD_LABEL,
    sliderRowHtml({ max: FADE_MAX_PCT, step: FADE_STEP_PCT, value: flipPct(boardFadePct()), key: SLIDER_KEY.BOARD }), info);
}

function ribbonButton(ribbonEl) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "ribbon-btn wallpaper-btn";
  btn.setAttribute("aria-label", BTN_LABEL);
  btn.title = BTN_LABEL;
  btn.setAttribute("aria-haspopup", "menu");
  btn.innerHTML = `<wa-icon name="${ICON}"></wa-icon>`;
  btn.disabled = true;
  const sep = document.createElement("span");
  sep.className = "ribbon-sep";
  sep.setAttribute("aria-hidden", "true");
  // Never shown to a remote client (paint() keeps it so): no flash on mount.
  btn.hidden = sep.hidden = isRemote();
  ribbonEl.append(sep, btn);
  return { btn, sep };
}

// Mount a button (last on each of ribbonEls, after a separator) sharing one
// menu, and paint the stored wallpaper on regionEl. A right-click on regionEl
// opens the menu where isBare(target) holds. A touch device or a mobile-width
// view gets neither. Returns { unmount }.
export function mountWallpaper({ ribbonEls, regionEl, isBare, api, log }) {
  const errCtx = { log };
  let info = cachedInfo;
  // A request settling after unmount must not repaint the (shared) region.
  let mounted = true;
  // Where focus returns when the menu closes.
  let returnFocus = null;

  const buttons = ribbonEls.map(ribbonButton);
  const menu = document.createElement("ul");
  menu.className = "tmb-dropdown wallpaper-menu";
  menu.setAttribute("popover", "auto");
  const input = document.createElement("input");
  input.type = "file";
  input.accept = ACCEPT_TYPES;
  input.hidden = true;
  regionEl.append(menu, input);

  const closeMenu = () => { if (menu.matches(":popover-open")) menu.hidePopover(); };
  const setFade = (pct) => regionEl.style.setProperty(FADE_VAR, `${pct}${PCT_SUFFIX}`);
  const clearPaint = () => {
    regionEl.classList.remove(WALLPAPER_CLASS);
    regionEl.style.removeProperty(URL_VAR);
    regionEl.style.removeProperty(FADE_VAR);
    regionEl.removeAttribute(FIT_ATTR);
  };

  // Desktop only: touch devices and mobile-width views get neither the image
  // nor the buttons.
  const paint = () => {
    if (!mounted) return;
    const off = noWallpaper();
    const had = regionEl.classList.contains(WALLPAPER_CLASS);
    if (info?.version != null && !off) {
      regionEl.classList.add(WALLPAPER_CLASS);
      regionEl.style.setProperty(URL_VAR, `url("${WALLPAPER_PATH}?v=${info.version}")`);
      regionEl.setAttribute(FIT_ATTR, info.fit);
      setFade(info.fade);
    } else {
      clearPaint();
    }
    // Fills under it come and go with it (Studio's tab groups): faders re-read.
    if (regionEl.classList.contains(WALLPAPER_CLASS) !== had) {
      window.dispatchEvent(new CustomEvent(APP_EVT.WALLPAPER_TOGGLED));
    }
    // Disabled (not hidden) until info loads: showing it later wouldn't
    // resize the ribbon, so its overflow wouldn't re-fit. A remote client
    // sees the wallpaper but can't change it (host-only routes).
    for (const { btn, sep } of buttons) {
      btn.disabled = !info;
      btn.hidden = sep.hidden = off || isRemote();
    }
    if (off) closeMenu();
  };
  const apply = (next) => {
    info = cachedInfo = next;
    syncThemePreset(next.theme);
    paint();
  };
  // Leaving a theme (None, a custom image) puts its look back to defaults.
  const applyNoTheme = (next) => {
    if (info?.theme) clearThemePreset(api);
    apply(next);
  };
  // A failed save repaints the stored style and closes the menu, so a reopen
  // renders the slider from it too.
  const putStyle = (patch) => api("PUT", STYLE_PATH, patch).then(apply, (e) => {
    paint();
    closeMenu();
    reportError(errCtx, STYLE_FAIL_MSG, e);
  });

  // Dots the checked theme once its look differs from the preset's; the
  // board style is a server setting, so the dot lands after the menu shows.
  // The latest check wins: a reopen or newer change supersedes one in flight.
  let modifiedSeq = 0;
  const markModified = () => {
    const seq = ++modifiedSeq;
    const preset = activeThemePreset();
    if (!preset || !info?.theme) return;
    isThemeModified(preset, info, api).then((modified) => {
      const item = menu.querySelector(`[data-theme].${MENU_CHECKED_CLASS}`);
      if (seq !== modifiedSeq || !item) return;
      item.classList.toggle(MODIFIED_CLASS, modified);
      item.title = modified ? MODIFIED_TIP : "";
    }, (e) => reportError(errCtx, SETTINGS_FAIL_MSG, e));
  };

  // Render and show the menu; place(menu) positions it once laid out.
  const openMenu = (place, keyboard) => {
    menu.innerHTML = themesHtml(info) + MENU_SEPARATOR_HTML + backgroundHtml(info) + boardHtml(info);
    markModified();
    wireSliderRow(menu, {
      key: SLIDER_KEY.FADE, onInput: setFade, onChange: (fade) => putStyle({ fade }).then(markModified),
    });
    wireSliderRow(menu, {
      key: SLIDER_KEY.BOARD, onInput: (opacity) => paintBoardFade(flipPct(opacity)),
      onChange: () => { saveBoardFade(); markModified(); },
    });
    menu.showPopover();
    place(menu);
    setFlyoutSide(menu);
    if (keyboard) focusFirstItem(menu);
  };
  for (const { btn } of buttons) {
    wireMenuToggle(btn, menu, (ev) => {
      returnFocus = ribbonAnchor(btn);
      openMenu((m) => positionMenu(m, returnFocus), ev.detail === 0);
    });
  }
  // The app already suppresses the native context menu everywhere.
  const onContextMenu = (ev) => {
    // The region itself: the Menu key with focus on it (a bare-spot click).
    const bare = (isKeyboardContextMenu(ev) && ev.target === regionEl) || isBare(ev.target);
    if (!info || noWallpaper() || isRemote() || menu.contains(ev.target) || !bare || isContextMenuClaimed(ev)) return;
    closeMenu();
    returnFocus = document.activeElement;
    openMenu((m) => positionMenuAt(m, { top: ev.clientY, bottom: ev.clientY, left: ev.clientX }),
      isKeyboardContextMenu(ev));
  };
  regionEl.addEventListener("contextmenu", onContextMenu);
  const unhost = makeMenuHost(regionEl);
  menu.addEventListener("click", (ev) => {
    const item = ev.target.closest("button[data-item], button[data-fit], button[data-theme]");
    if (!item || item.disabled) return;
    closeMenu();
    if (item.dataset.fit) {
      putStyle({ fit: item.dataset.fit });
    } else if (item.dataset.theme) {
      // A reload paints the new wallpaper itself; painting first would show twice.
      api("PUT", `${THEME_PATH}/${encodeURIComponent(item.dataset.theme)}`).then(async ({ preset, ...next }) => {
        rememberThemePreset(next.theme, preset);
        if (!await applyThemePreset(preset, api)) apply(next);
      }).catch((e) => reportError(errCtx, THEME_FAIL_MSG, e));
    } else if (item.dataset.item === ITEM.CHOOSE) {
      input.click();
    } else {
      // None also drops every panel's text color, theme or not.
      api("DELETE", WALLPAPER_PATH).then((next) => {
        clearPanelInks();
        applyNoTheme(next);
      }, (e) => reportError(errCtx, REMOVE_FAIL_MSG, e));
    }
  });
  attachMenuNav(menu, { close: closeMenu });
  menu.addEventListener("beforetoggle", (ev) => {
    if (ev.newState === "closed" && menu.contains(document.activeElement)) returnFocus?.focus();
  });
  input.addEventListener("change", () => {
    const file = input.files?.[0];
    input.value = "";
    if (!file) return;
    uploadImage(file).then(applyNoTheme, (e) => reportError(errCtx, SET_FAIL_MSG, e));
  });
  // Info loads once, off touch devices: a phone never asks for it. A narrow
  // desktop view loads it too, keeping the theme preset in sync.
  let requested = false;
  const load = () => {
    if (requested || mqTouch.matches) return;
    requested = true;
    api("GET", INFO_PATH).then(apply, (e) => reportError(errCtx, LOAD_FAIL_MSG, e));
  };
  const onMediaChange = () => {
    load();
    paint();
  };
  NO_WALLPAPER_QUERIES.forEach((mq) => mq.addEventListener("change", onMediaChange));

  paint();
  load();

  return {
    unmount() {
      mounted = false;
      NO_WALLPAPER_QUERIES.forEach((mq) => mq.removeEventListener("change", onMediaChange));
      regionEl.removeEventListener("contextmenu", onContextMenu);
      unhost();
      closeMenu();
      clearPaint();
      for (const { btn, sep } of buttons) { btn.remove(); sep.remove(); }
      menu.remove(); input.remove();
    },
  };
}
