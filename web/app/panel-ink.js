// Panel text color: overrides the app's text color (--fg) on one panel, so
// text stays readable over whatever wallpaper shows through it. Semantic
// colors (warnings, evals) keep their own. Plus its Text color submenu: a
// swatch row, Default and Custom (the browser's color chooser).

import { NO_WALLPAPER_QUERIES, noWallpaper } from "./breakpoints.js";
import { MENU_CHECKED_CLASS, submenuHtml } from "./menu-nav.js";
import { loadJson, saveJson } from "./storage.js";
import { themePanelInk } from "./theme-preset.js";
import { escapeHtml } from "./wb-utils.js";

const INK_LABEL = "Text color";
const DEFAULT_LABEL = "Default";
const CUSTOM_LABEL = "Custom…";
// The panel's override of the app text color; the attribute makes the panel
// itself repaint with it (styles.css), its text inherits from there.
const INK_VAR = "--fg";
const INK_ATTR = "data-ink";
const SWATCH_ATTR = "data-ink-swatch";
const DEFAULT_ATTR = "data-ink-default";
const CUSTOM_ATTR = "data-ink-custom";
const SWATCH_ROW_CLASS = "ink-swatches";
const SWATCH_CLASS = "ink-swatch";
const SWATCH_ON_CLASS = "is-on";
const HIDDEN_CLASS = "wa-visually-hidden-force";
// Light ones, for the dark panels. Two even rows (styles.css).
const SWATCHES = Object.freeze([
  ["White", "#ffffff"],
  ["Cream", "#f3e9d2"],
  ["Amber", "#ffd27a"],
  ["Green", "#a8e6a3"],
  ["Cyan", "#9fdcf0"],
  ["Lavender", "#cdb8ff"],
  ["Pink", "#ffb3c7"],
  ["Silver", "#b8bec9"],
]);
const SWATCH_COLORS = new Set(SWATCHES.map(([, c]) => c));
// <input type=color> takes #rrggbb only.
const HEX_RE = /^#[0-9a-f]{6}$/i;

export const isInk = (v) => typeof v === "string" && HEX_RE.test(v);
const normalize = (v) => (isInk(v) ? v.toLowerCase() : null);

// Live inks by storage key, so a theme repaints them.
const liveInks = new Map();

// Set and save the color (null: none) under each storage key (a theme's),
// repainting its live inks.
export function setPanelInks(colorByKey) {
  for (const [key, color] of Object.entries(colorByKey)) {
    saveJson(key, normalize(color));
    liveInks.get(key)?.forEach((ink) => ink.set(color));
  }
}

// A panel's ink: the color saved under storageKey, or none (the app's). A
// panel built after its ink (a window's body) is bound with attach().
export function createPanelInk(panel, { storageKey }) {
  let color = normalize(loadJson(storageKey));
  const clear = () => {
    panel?.style.removeProperty(INK_VAR);
    panel?.removeAttribute(INK_ATTR);
  };
  // Off where the look menus are (mobile), as Transparency is.
  function apply() {
    if (!panel || !color || noWallpaper()) {
      clear();
      return;
    }
    panel.style.setProperty(INK_VAR, color);
    panel.setAttribute(INK_ATTR, "");
  }
  const ink = {
    attach(el) {
      panel = el;
      apply();
    },
    // Live (a chooser drag); save() keeps it.
    set(next) {
      color = normalize(next);
      apply();
    },
    save() { saveJson(storageKey, color); },
    // To the active theme's color, else none.
    reset() {
      ink.set(themePanelInk(storageKey));
      ink.save();
    },
    // The Text color submenu; "" where the look menus are off (mobile).
    menuHtml() {
      if (noWallpaper()) return "";
      const swatches = SWATCHES.map(([name, c]) => `<button type="button" class="${SWATCH_CLASS}"`
        + ` ${SWATCH_ATTR}="${c}" style="background:${c}" aria-label="${escapeHtml(name)}"`
        + ` title="${escapeHtml(name)}"></button>`).join("");
      return submenuHtml(INK_LABEL, `<li class="${SWATCH_ROW_CLASS}">${swatches}</li>`
        + `<li><button type="button" class="tmb-dd-item" ${DEFAULT_ATTR}>${DEFAULT_LABEL}</button></li>`
        + `<li><button type="button" class="tmb-dd-item" ${CUSTOM_ATTR}>${CUSTOM_LABEL}</button>`
        + `<input type="color" class="${HIDDEN_CLASS}" tabindex="-1" aria-hidden="true"></li>`);
    },
    // Wires the submenu menuHtml() put in `menu`; onChange after any change.
    wire(menu, { onChange } = {}) {
      const sub = menu.querySelector(`.${SWATCH_ROW_CLASS}`)?.parentElement;
      if (!sub) return;
      const input = sub.querySelector("input[type=color]");
      // Marks the current pick: its swatch, Default, or Custom.
      const show = () => {
        sub.querySelectorAll(`[${SWATCH_ATTR}]`).forEach((b) => {
          const on = b.getAttribute(SWATCH_ATTR) === color;
          b.classList.toggle(SWATCH_ON_CLASS, on);
          b.setAttribute("aria-pressed", String(on));
        });
        sub.querySelector(`[${DEFAULT_ATTR}]`).classList.toggle(MENU_CHECKED_CLASS, !color);
        sub.querySelector(`[${CUSTOM_ATTR}]`).classList.toggle(MENU_CHECKED_CLASS,
          !!color && !SWATCH_COLORS.has(color));
      };
      const live = (c) => {
        ink.set(c);
        show();
        onChange?.();
      };
      const pick = (c) => {
        live(c);
        ink.save();
      };
      sub.addEventListener("click", (ev) => {
        const btn = ev.target.closest("button");
        if (!btn) return;
        if (btn.hasAttribute(SWATCH_ATTR)) pick(btn.getAttribute(SWATCH_ATTR));
        else if (btn.hasAttribute(DEFAULT_ATTR)) pick(null);
        else if (btn.hasAttribute(CUSTOM_ATTR)) {
          input.value = color ?? SWATCHES[0][1];
          input.click();
        }
      });
      input.addEventListener("input", () => live(input.value));
      // Also fires on a dismiss without a pick (Chromium): keep what input set.
      input.addEventListener("change", () => ink.save());
      show();
    },
    destroy() {
      NO_WALLPAPER_QUERIES.forEach((mq) => mq.removeEventListener("change", apply));
      liveInks.get(storageKey).delete(ink);
      clear();
    },
  };
  NO_WALLPAPER_QUERIES.forEach((mq) => mq.addEventListener("change", apply));
  apply();
  if (!liveInks.has(storageKey)) liveInks.set(storageKey, new Set());
  liveInks.get(storageKey).add(ink);
  return ink;
}
