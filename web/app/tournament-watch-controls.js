// Watch controls for a live-board row: an eye-slash that closes the board and
// an eye that opens it. Shared by the Arena workspace and Studio, which differ
// only in how they open a board (passed in as onWatch).

import { closeLiveWindow, isLiveWindowOpen } from "./tournament-live-game.js";

const WATCH_CLASS = "wb-sched-attach-btn";
const UNWATCH_CLASS = "wb-sched-unwatch-btn";
const WATCH_ICON = "eye";
const UNWATCH_ICON = "eye-slash";
const WATCH_LABEL = "Watch";
const UNWATCH_LABEL = "Stop watching";
const WATCHING_CLASS = "is-watching";
const SPIN_PERIOD_MS = 2400;
// Each carries its key, so a refresh can resync a whole pane by query.
const CONTROL_SEL = `.${UNWATCH_CLASS}, .${WATCH_CLASS}`;

function makeBtn(className, icon, label, attachKey) {
  const btn = document.createElement("button");
  btn.className = className;
  btn.innerHTML = `<wa-icon name="${icon}"></wa-icon>`;
  btn.title = label;
  btn.setAttribute("aria-label", label);
  btn.dataset.attachKey = attachKey;
  return btn;
}

// Append [eye-slash][eye] to `parent`. onWatch(btn) opens the board.
// watchingIcon, if given, replaces the eye while the board is open.
export function appendWatchControls(parent, attachKey, onWatch, { watchingIcon } = {}) {
  const stop = makeBtn(UNWATCH_CLASS, UNWATCH_ICON, UNWATCH_LABEL, attachKey);
  stop.addEventListener("click", () => closeLiveWindow(attachKey));
  const watch = makeBtn(WATCH_CLASS, WATCH_ICON, WATCH_LABEL, attachKey);
  watch.addEventListener("click", () => onWatch(watch));
  if (watchingIcon) watch.dataset.watchingIcon = watchingIcon;
  parent.append(stop, watch);
  syncControl(stop);
  syncControl(watch);
  return watch;
}

function syncControl(btn) {
  const open = isLiveWindowOpen(btn.dataset.attachKey);
  if (btn.classList.contains(UNWATCH_CLASS)) {
    btn.disabled = !open;
    return;
  }
  const watchingIcon = btn.dataset.watchingIcon;
  if (!watchingIcon) return;
  const icon = btn.querySelector("wa-icon");
  // a running spin keeps its phase; re-locking it mid-turn would jump
  if (open && !btn.classList.contains(WATCHING_CLASS)) phaseLockSpin(icon);
  btn.classList.toggle(WATCHING_CLASS, open);
  icon.setAttribute("name", open ? watchingIcon : WATCH_ICON);
}

// panes rebuild on every live update; a fresh icon would restart at 0deg and
// jerk, so offset it to where a spin started at page load would be now.
function phaseLockSpin(icon) {
  icon.style.setProperty("--spin-period", `${SPIN_PERIOD_MS}ms`);
  icon.style.setProperty("--spin-delay", `-${Math.round(performance.now() % SPIN_PERIOD_MS)}ms`);
}

// Resync every control under the given roots to the set of open boards.
export function refreshWatchControls(...roots) {
  for (const root of roots) {
    if (!root) continue;
    for (const btn of root.querySelectorAll(CONTROL_SEL)) syncControl(btn);
  }
}
