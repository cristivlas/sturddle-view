// A panel's right-click menu, for panels without a menu of their own: its
// own actions, its look's controls (panel-look.js) and any sliders.

import { noWallpaper } from "./breakpoints.js";
import {
  attachMenuNav, claimContextMenu, focusFirstItem, isContextMenuClaimed, isKeyboardContextMenu,
  makeMenuHost, MENU_CHECKED_CLASS, MENU_SEPARATOR_HTML, positionMenuAt, sliderSubmenuHtml,
  wireSliderRow,
} from "./menu-nav.js";
import { escapeHtml } from "./wb-utils.js";

// Panel-menu action labels shared across panels.
export const COPY_LABEL = "Copy";
export const RESET_LABEL = "Reset";

const PANEL_MENU_CLASS = "tmb-dropdown panel-menu";
// A panel-menu action's index in its actions.
const ACTION_ATTR = "data-action-i";

// A panel's right-click menu (a top-layer popover, so no host clips it):
// actions [{ label, run, checked?, disabled? }] on top (checked/disabled are
// read at each open), then its look's controls (a look), then sliders [{
// label, min?, max, step, unit?, disabled?, get, set, save }] (set while
// dragging, save on release; disabled read at each open), then tailActions;
// separators between. Opens only while shown(ev) holds and some item is
// enabled. A right-click a menu inside already took (a table's Columns menu)
// is left to it. hosts take focus on a click so the Menu key reaches the
// menu: the panel, or its parts when it is a shadow host (makeMenuHost).
// Returns the teardown.
export function attachPanelMenu(panel, {
  look = null, actions = [], sliders = [], tailActions = [], shown = () => true, hosts = [panel],
} = {}) {
  const menu = document.createElement("ul");
  menu.className = PANEL_MENU_CLASS;
  menu.setAttribute("popover", "auto");
  const close = () => { if (menu.matches(":popover-open")) menu.hidePopover(); };
  attachMenuNav(menu, { close });
  // Where focus returns when the menu closes with it inside (Esc).
  let returnFocus = null;
  menu.addEventListener("beforetoggle", (ev) => {
    if (ev.newState === "closed" && menu.contains(document.activeElement)) returnFocus?.focus();
  });
  menu.addEventListener("click", (ev) => {
    const btn = ev.target.closest(`button[${ACTION_ATTR}]`);
    if (!btn) return;
    close();
    [...actions, ...tailActions][btn.getAttribute(ACTION_ATTR)].run();
  });
  document.body.append(menu);

  const actionHtml = (a, i) => {
    const cls = a.checked?.() ? ` ${MENU_CHECKED_CLASS}` : "";
    const dis = a.disabled?.() ? " disabled" : "";
    return `<li><button type="button" class="tmb-dd-item${cls}" ${ACTION_ATTR}="${i}"${dis}>`
      + `${escapeHtml(a.label)}</button></li>`;
  };

  function syncActionStates() {
    const all = [...actions, ...tailActions];
    for (const btn of menu.querySelectorAll(`button[${ACTION_ATTR}]`)) {
      const a = all[btn.getAttribute(ACTION_ATTR)];
      btn.disabled = !!a.disabled?.();
      btn.classList.toggle(MENU_CHECKED_CLASS, !!a.checked?.());
    }
  }

  // Desktop only: on a phone a long-press would pop it.
  function onContextMenu(ev) {
    if (isContextMenuClaimed(ev) || noWallpaper() || !shown(ev)) return;
    // All grayed out (a lone Transparency with no wallpaper): leave the
    // right-click to the browser or an outer menu.
    if (!look?.enabled() && ![...actions, ...sliders, ...tailActions].some((item) => !item.disabled?.())) return;
    const html = [
      actions.map(actionHtml).join(""),
      (look?.menuHtml() ?? "") + sliders.map((s, i) => sliderSubmenuHtml(s, s.get(), i)).join(""),
      tailActions.map((a, i) => actionHtml(a, actions.length + i)).join(""),
    ].filter(Boolean).join(MENU_SEPARATOR_HTML);
    ev.preventDefault();
    // Taken: an outer menu (the wallpaper's, on a bare region) leaves it be.
    claimContextMenu(ev);
    menu.innerHTML = html;
    // A drag can flip an action's state (a Reset at defaults): re-read it live.
    look?.wire(menu, { onChange: syncActionStates });
    const onInput = (s) => (v) => { s.set(v); syncActionStates(); };
    sliders.forEach((s, i) => wireSliderRow(menu, {
      key: i, unit: s.unit, onInput: onInput(s), onChange: s.save,
    }));
    if (!menu.matches(":popover-open")) {
      returnFocus = document.activeElement;
      menu.showPopover();
    }
    positionMenuAt(menu, { top: ev.clientY, bottom: ev.clientY, left: ev.clientX });
    if (isKeyboardContextMenu(ev)) focusFirstItem(menu);
  }
  panel.addEventListener("contextmenu", onContextMenu);
  const unhosts = hosts.map(makeMenuHost);

  return () => {
    panel.removeEventListener("contextmenu", onContextMenu);
    unhosts.forEach((undo) => undo());
    menu.remove();
  };
}
