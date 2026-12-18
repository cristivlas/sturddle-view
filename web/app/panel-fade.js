// Panel transparency: fades a panel's solid backgrounds -- the panel element
// and its ancestors up to the view root (the window, dock slot or tab group
// holding it) -- plus its tables' header cells and lines, so what lies behind
// (the wallpaper) shows through. Each panel owns one fader; a table only adds
// its share to its panel's. Plus the Transparency submenu that sets it.

import { APP_EVT } from "./app-events.js";
import { NO_WALLPAPER_QUERIES, noWallpaper } from "./breakpoints.js";
import { sliderSubmenuHtml, wireSliderRow } from "./menu-nav.js";
import { loadJson, saveJson } from "./storage.js";
import { themePanelFade } from "./theme-preset.js";
import { PCT_SUFFIX, WALLPAPER_CLASS } from "./wb-utils.js";

const FADE_LABEL = "Transparency";
const FADE_MIN_PCT = 0;
export const FADE_MAX_PCT = 100;
export const FADE_DEFAULT_PCT = 0;
export const FADE_STEP_PCT = 1;
// A faded element and its faded background; a table with faded cell lines and
// their colors per side (styles.css).
const FADE_ATTR = "data-fade";
const FADE_BG_VAR = "--fade-bg";
const FADE_LINES_ATTR = "data-fade-lines";
// Tells the Transparency slider from a menu's other sliders.
const FADE_SLIDER_KEY = "fade";
const FADE_LINE_VAR = Object.freeze({
  top: "--fade-line-t", right: "--fade-line-r", bottom: "--fade-line-b", left: "--fade-line-l",
});
// getComputedStyle's backgroundColor for no fill, border style for no line.
const NO_BG = "rgba(0, 0, 0, 0)";
const NO_LINE = "none";
// Outermost host a fade reaches (the view; a wallpaper region inside it
// paints over its own ancestors, so they needn't stop the walk).
const VIEW_ROOT_SEL = "#perspective-root";

// The page shows one view at a time, so any wallpaper is the current view's.
const wallpaperShown = () => document.querySelector(`.${WALLPAPER_CLASS}`) !== null;

// Transparency's slider: its label and range; grayed out with no wallpaper to
// show through, like the wallpaper menu's Fit, Fade and Board.
const FADE_SLIDER = Object.freeze({
  label: FADE_LABEL, max: FADE_MAX_PCT, step: FADE_STEP_PCT, disabled: () => !wallpaperShown(),
});

// Live faders by storage key, so a theme's preset repaints them.
const liveFaders = new Map();

export const isFadePct = (v) => Number.isInteger(v) && v >= FADE_MIN_PCT && v <= FADE_MAX_PCT;

// Set and save the pct under each storage key (a theme's preset), repainting
// its live faders; a pct out of range is skipped.
export function setPanelFades(pctByKey) {
  for (const [key, pct] of Object.entries(pctByKey)) {
    if (!isFadePct(pct)) continue;
    saveJson(key, pct);
    liveFaders.get(key)?.forEach((f) => f.set(pct));
  }
}

const sameEls = (a, b) => a.length === b.length && a.every((el, i) => el === b[i]);

// An element's own background; a hovered header cell's is read off an
// unhovered copy.
function idleBg(el) {
  if (el.tagName !== "TH" || !el.matches(":hover")) return getComputedStyle(el).backgroundColor;
  const copy = el.cloneNode(false);
  el.after(copy);
  const bg = getComputedStyle(copy).backgroundColor;
  copy.remove();
  return bg;
}

// The table's first row without a full-width cell (a note row draws no
// column lines).
const lineRow = (table) => Array.from(table.rows).find((r) => !r.querySelector("[colspan]"));

// Each side's line color in `row`, off the first cell that draws that side.
function lineColors(row) {
  const styles = Array.from(row.cells, (c) => getComputedStyle(c));
  return Object.entries(FADE_LINE_VAR).map(([side, v]) => {
    const cs = styles.find((s) => s.getPropertyValue(`border-${side}-style`) !== NO_LINE) ?? styles[0];
    return [v, cs.getPropertyValue(`border-${side}-color`)];
  });
}

// A panel's fader: fades the panel, its ancestors up to the view root (the
// window, dock slot or tab group holding it) and its parts' elements, at the
// pct saved under storageKey. A part ({ ownEls(), lineTables }) is a table's
// share: its extra elements and the tables whose lines fade. It re-reads the
// backgrounds on rescan() (a part rebuilt its elements), when the panel moved
// (dock <-> window), a table's first row came or a wallpaper came or went
// (fills with it), else repaints on a new pct only. Off on mobile and while
// hidden. A panel built after its fader (a window's body, which builds its
// parts) is bound with attach(). Faders never share a filled ancestor (one per
// window or tab group, none nested), so marks need no owner.
export function createPanelFade(panel, { storageKey }) {
  let pct = loadJson(storageKey, FADE_DEFAULT_PCT);
  const parts = new Set();
  let hosts = [];
  let marks = []; // { el, attr, colors: [[var, el's own color]] }
  let linesPending = []; // tables scanned before their first row came
  let painted = null;
  const lineTables = () => [...parts].flatMap((p) => p.lineTables ?? []);
  const hostChain = () => {
    const stop = panel.closest(VIEW_ROOT_SEL);
    const els = [];
    for (let el = panel; el && el !== stop && el !== document.body; el = el.parentElement) els.push(el);
    return els;
  };
  function release() {
    for (const { el, attr, colors } of marks) {
      el.removeAttribute(attr);
      for (const [v] of colors) el.style.removeProperty(v);
    }
    marks = [];
    hosts = [];
    painted = null;
  }
  function scan(chain) {
    const own = [...parts].flatMap((p) => p.ownEls?.() ?? []);
    for (const el of new Set([...own, ...chain])) {
      const bg = idleBg(el);
      if (bg !== NO_BG) marks.push({ el, attr: FADE_ATTR, colors: [[FADE_BG_VAR, bg]] });
    }
    linesPending = [];
    for (const table of lineTables()) {
      const row = lineRow(table);
      if (row) marks.push({ el: table, attr: FADE_LINES_ATTR, colors: lineColors(row) });
      else linesPending.push(table);
    }
  }
  function apply(force = false) {
    if (!panel || !pct || noWallpaper() || !panel.getClientRects().length) {
      release();
      return;
    }
    const chain = hostChain();
    if (force || !marks.length || !sameEls(chain, hosts) || linesPending.some(lineRow)) {
      release();
      hosts = chain;
      scan(chain);
    } else if (pct === painted) {
      return;
    }
    painted = pct;
    for (const { el, attr, colors } of marks) {
      for (const [v, c] of colors) el.style.setProperty(v, `color-mix(in srgb, ${c}, transparent ${pct}${PCT_SUFFIX})`);
      el.setAttribute(attr, "");
    }
  }
  // A move between hosts resizes the panel, and a table's body resizes as its
  // first rows come.
  const refresh = () => apply();
  const observer = new ResizeObserver(refresh);
  const watchBodies = (tables, on) => {
    for (const body of tables.flatMap((t) => [...t.tBodies])) {
      if (on) observer.observe(body);
      else observer.unobserve(body);
    }
  };
  NO_WALLPAPER_QUERIES.forEach((mq) => mq.addEventListener("change", refresh));
  const rescan = () => apply(true);
  window.addEventListener(APP_EVT.WALLPAPER_TOGGLED, rescan);
  function attach(el) {
    panel = el;
    observer.observe(panel);
    apply(true);
  }
  if (panel) attach(panel);
  const fader = {
    get pct() { return pct; },
    attach,
    // Live (a slider drag); save() keeps it.
    set(next) {
      pct = next;
      apply();
    },
    save() { saveJson(storageKey, pct); },
    // Grayed out with no wallpaper to show through.
    disabled: FADE_SLIDER.disabled,
    // The Transparency submenu; "" where fading is off (mobile).
    menuHtml() {
      return noWallpaper() ? "" : sliderSubmenuHtml(FADE_SLIDER, pct, FADE_SLIDER_KEY);
    },
    // Wires the slider menuHtml() put in `menu`; onChange while dragging.
    wire(menu, { onChange } = {}) {
      wireSliderRow(menu, {
        key: FADE_SLIDER_KEY,
        onInput: (v) => { fader.set(v); onChange?.(); },
        onChange: () => fader.save(),
      });
    },
    // To the active theme's fade, else the default.
    reset() {
      const theme = themePanelFade(storageKey);
      this.set(isFadePct(theme) ? theme : FADE_DEFAULT_PCT);
      this.save();
    },
    rescan,
    // Returns the part's removal.
    addPart(part) {
      parts.add(part);
      watchBodies(part.lineTables ?? [], true);
      apply(true);
      return () => {
        parts.delete(part);
        watchBodies(part.lineTables ?? [], false);
        apply(true);
      };
    },
    destroy() {
      observer.disconnect();
      NO_WALLPAPER_QUERIES.forEach((mq) => mq.removeEventListener("change", refresh));
      window.removeEventListener(APP_EVT.WALLPAPER_TOGGLED, rescan);
      liveFaders.get(storageKey).delete(fader);
      release();
    },
  };
  if (!liveFaders.has(storageKey)) liveFaders.set(storageKey, new Set());
  liveFaders.get(storageKey).add(fader);
  return fader;
}
