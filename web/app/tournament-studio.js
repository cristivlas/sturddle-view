// Tournament Studio: experimental UX for the Tournaments perspective.
// The classic windowed workspace ("Arena") lives in tournament-workspace.js;
// the TOURNAMENT_UX setting (Display tab) picks which one mounts.
//
// Layout: a left action ribbon + matching right gutter frame a centered
// column. The column stacks a selected-tourney header over a resizable
// split -- Boards (live boards) on top, a two-pane tabbed row below. The
// bottom row splits left (Engine Instances / Live Games) from a wider right
// (Tourneys / Standings / Event Log). Both splits are drag-resizable.

import { APP_EVT } from "./app-events.js";
import { STORAGE_KEY } from "./storage-keys.js";
import { loadJson, loadRaw, saveJson, saveRaw } from "./storage.js";
import { engineRowEntries, ICON_ENGINE_ROW, ICON_GAME_ROW, markEngineRow, progressBarHtml, progressLabelHtml, sprtBadgeHtml, statusBadgeHtml, totalGames } from "./tournament-row.js";
import { SORT_DIR, ARROW_CLASS, ARROW_ASC, ARROW_DESC, loadSortDir, nextDir, scrollSortedRowIntoView } from "./col-sort.js";
import { createTable, RENDER_REASON } from "./data-table.js";
import { ACTIVATE_KEYS } from "./keys.js";
import { knownEndTime, resolveEndTime } from "./tournament-end-time.js";
import { formatStamp, STAMP_LABEL } from "./tournament-format.js";
import { copyToClipboard, reportError, toast } from "./dialogs.js";
import { debounce, endOnGripLeave, escapeHtml, flashWindow, markSelectable, rafCoalesce, roveTabStop, setStartTab, suppressModifierClickSelect, syncRovingTabStop, WB_EDGE_RIGHT_CLASS, WB_NO_SHADOW_CLASS, wireArrowKeyNav, wireSpanButton } from "./wb-utils.js";
import { createMultiSelect, selectionTargets } from "./multi-select.js";
import { crashErrorLine, CRASH_TOAST_DURATION_MS, EVT, EVT_PREFIX, KIND, STATUS, STATUS_RANK, TOURNAMENTS_ENDPOINT } from "./tournament-events.js";
import { emptyStateNodes, fastchessMissing, removeSelected, ribbonHtml, setStartVerb, tournamentActions, watchTournamentSettings } from "./tournaments.js";
import { RESULT, SIDE, SIDE_LABEL } from "./chess-consts.js";
import { addLogEntry, applyEventKind, backfillEvent, createLiveState, seedFromDetail } from "./tournament-live-state.js";
import { closeAllLiveGames, getLiveWindows, LIVE_MIN_HEIGHT, LIVE_MIN_WIDTH, openFrozenGameWindow, openLiveGameWindow, replayTournamentGame, syncWaitingOverlays } from "./tournament-live-game.js";
import { makeStandingsBody, renderStandings } from "./tournament-standings.js";
import { makeH2HBody, renderH2H } from "./tournament-h2h.js";
import { EVENT_LOG_COPY_WHAT, eventLogText, renderEventLogList } from "./tournament-eventlog.js";
import { appendWatchControls, refreshWatchControls } from "./tournament-watch-controls.js";
import { renderInfoWall } from "./tournament-info.js";
import { mountWallpaper } from "./wallpaper.js";
import { createPanelLook } from "./panel-look.js";
import { attachPanelMenu, COPY_LABEL } from "./panel-menu.js";
import { mqMobile, mqMobileH } from "./breakpoints.js";
import { attachRibbonOverflow } from "./ribbon-overflow.js";

const SETTINGS_ENDPOINT = "/settings";
const LOAD_FAIL_MSG = "Loading tournaments failed";
const NO_ENGINES_MSG = "No active engines.";
const NO_GAMES_MSG = "No games in play.";
const REVIEW_FAIL_MSG = "Review failed";
// Coalesce bursty WS events into one list reload.
const LIST_RELOAD_DEBOUNCE_MS = 150;
// Coalesce standings re-fetches while the selected tourney is running.
const STANDINGS_REFRESH_DEBOUNCE_MS = 400;
// Grace before a selection-change fetch dims its panes: below this the fetch
// usually lands first and dimming would only flash.
const SEL_PENDING_DIM_DELAY_MS = 150;
const EVENT_RESIZE = "resize";
// Dims a selDetail-fed pane; the spinner overlay is armed on its wrapper.
const PANE_LOADING_CLASS = "studio-pane--loading";
const PANE_LOADING_HOST_ACTIVE_CLASS = "is-loading";
// Safety cap on the perspective reveal gate: reveal anyway if the list/boards
// haven't signalled ready by now (a stuck fetch must not hide the UI forever).
const READY_TIMEOUT_MS = 4000;

// Boards region grid: 4 columns (fewer boards widen to fill the row); cells
// stretch to fill the region width, clamped to the Arena minimum board width
// -- below that the row overflows and scrolls. Unlimited rows scroll
// vertically. Boards are laid out (no-move), absolutely positioned, edge to
// edge: their right/bottom borders are the seams (see the CSS).
const STUDIO_COLS = 4;
const STUDIO_BOARD_CLASS = `sturddle-wb-studio no-move no-resize ${WB_NO_SHADOW_CLASS}`;
// On the info wall while it fills only the strip under the board grid.
const WALL_STRIP_CLASS = "in-strip";
// The info wall's progress footer; styles.css hides it in a strip too short.
const IW_FOOTER_SEL = ".iw-footer";
const STUDIO_PANE_SEL = ".studio-pane";
const HIDDEN_VISIBILITY = "hidden";
const OVERFLOW_SCROLL = "scroll";
const OVERFLOW_HIDDEN = "hidden";
// Minimized boards live in the tray (display:none), so they are not cells.
const BOARD_SEL = ".winbox.sturddle-wb-studio:not(.min)";
// The board grid roves one tab stop, so the "current" board is the one Tab
// would land on. Its title controls ride along; every other board's sit at -1.
const BOARD_CURRENT_SEL = `${BOARD_SEL}[tabindex="0"]`;
// WinBox title controls, in title-bar order. wb-full is hidden (boards open
// with `no-full`), so it is deliberately absent.
const BOARD_CONTROLS = [
  [".wb-min", "Minimize board"],
  [".wb-max", "Maximize board"],
  [".wb-close", "Close board"],
];
// Minimized boards leave the grid and appear as tray chips, which rove their
// own tab stop -- one row, so Up/Down fall outside it and only Left/Right move.
const CHIP_SEL = ".studio-tray-chip";
const CHIP_CURRENT_SEL = `${CHIP_SEL}[tabindex="0"]`;
const CHIP_CLOSE_SEL = ".wb-close";
// Default active tab per bottom group (first tab) when none is remembered.
const STUDIO_TAB_DEFAULT_LEFT = "livegames";
const STUDIO_TAB_DEFAULT_RIGHT = "tourneys";
const STUDIO_TAB_STANDINGS = "standings";
// Tourney table resize floor (default widths live on TOURNEY_COLUMNS).
const STUDIO_TOURNEY_MIN_PCT = 10;
// History table resize floor (default widths live on HISTORY_COLUMNS).
const STUDIO_HISTORY_MIN_PCT = 5;

const TOURNEY_ROW_CLASS = "studio-tourney-row";
const TOURNEY_ROW_SEL = `tr.${TOURNEY_ROW_CLASS}`;
const HISTORY_ROW_CLASS = "studio-history-row";
const HISTORY_ROW_SEL = `tr.${HISTORY_ROW_CLASS}`;

export const TOURNAMENT_UX = Object.freeze({ ARENA: "arena", STUDIO: "studio" });

// Top-nav tab label per UX mode.
const UX_LABEL = Object.freeze({ [TOURNAMENT_UX.ARENA]: "Arena", [TOURNAMENT_UX.STUDIO]: "Studio" });

// Splitter drag axis: vertical drag resizes heights, horizontal resizes widths.
const AXIS = Object.freeze({ Y: "y", X: "x" });
// Fallback total flex-grow for a split whose panes have none.
const DEFAULT_SPLIT_GROW = 1;
const DRAGGING_CLASS = "dragging";
// On the row grip while snapped: styles.css draws its handle.
const SNAPPED_CLASS = "snapped";
// On the row grip and info wall while a release would snap (previewSnap).
const SNAP_PREVIEW_CLASS = "snap-preview";

// Label for the currently selected UX mode (top-nav tab text).
export function tournamentUxLabel() {
  return UX_LABEL[getTournamentUx()];
}

// Read the persisted UX mode; anything unrecognized falls back to Studio.
export function getTournamentUx() {
  const v = loadRaw(STORAGE_KEY.TOURNAMENT_UX);
  return v === TOURNAMENT_UX.ARENA ? TOURNAMENT_UX.ARENA : TOURNAMENT_UX.STUDIO;
}

// ---- Studio shell --------------------------------------------------------

const STUDIO_HTML = `
  <div class="studio-panel">
    <div class="studio-body">
      ${ribbonHtml({ className: "studio-ribbon", ariaLabel: "Studio actions", prefix: "studio", withWorkspace: false })}

      <div class="studio-main">
        <div class="studio-boards"><div class="studio-boards-title"></div><div class="studio-boards-wall" hidden></div><div class="studio-boards-canvas"></div></div>
        <div class="studio-boards-tray" hidden></div>
        <div class="studio-grip-row" role="separator" aria-orientation="horizontal"></div>
        <div class="studio-bottom">
          <div class="studio-bottom-left">
            <wa-tab-group class="studio-tabs">
              <wa-tab panel="livegames">Playing</wa-tab>
              <wa-tab panel="engines">Engines</wa-tab>
              <button class="icon-btn studio-fold" slot="nav" aria-label="Playing and Engines panel"><wa-icon></wa-icon></button>
              <wa-tab-panel name="engines"><div class="studio-pane studio-pane-engines"></div></wa-tab-panel>
              <wa-tab-panel name="livegames"><div class="studio-pane studio-pane-livegames"></div></wa-tab-panel>
            </wa-tab-group>
          </div>
          <div class="studio-grip-col" role="separator" aria-orientation="vertical"></div>
          <div class="studio-bottom-right">
            <wa-tab-group class="studio-tabs">
              <wa-tab panel="tourneys">Tourneys</wa-tab>
              <wa-tab panel="standings">Standings</wa-tab>
              <wa-tab panel="h2h">Head-to-Head</wa-tab>
              <wa-tab panel="history">Games</wa-tab>
              <wa-tab panel="log">Event Log</wa-tab>
              <wa-tab-panel name="tourneys"><div class="studio-pane studio-pane-tourneys"></div></wa-tab-panel>
              <wa-tab-panel name="standings"><div class="studio-pane-loading-host"><div class="studio-pane studio-pane-standings"></div></div></wa-tab-panel>
              <wa-tab-panel name="h2h"><div class="studio-pane-loading-host"><div class="studio-pane studio-pane-h2h"></div></div></wa-tab-panel>
              <wa-tab-panel name="history"><div class="studio-pane-loading-host"><div class="studio-pane studio-pane-history"></div></div></wa-tab-panel>
              <wa-tab-panel name="log"><div class="studio-pane studio-pane-log"></div></wa-tab-panel>
            </wa-tab-group>
          </div>
        </div>
      </div>
    </div>
  </div>`;

// Announce the active ribbon for the global float manager.
function announceRibbon(el) {
  window.dispatchEvent(new CustomEvent(APP_EVT.RIBBON_ACTIVE, { detail: { el } }));
}

// Persist a split's two flex-grow values; restore applies them back.
function persistSplit(key, a, b) {
  saveJson(key, [parseFloat(a.style.flexGrow), parseFloat(b.style.flexGrow)]);
}
function restoreSplit(key, a, b) {
  const g = loadJson(key);
  if (!Array.isArray(g) || g.length !== 2) return;
  a.style.flexGrow = String(g[0]);
  b.style.flexGrow = String(g[1]);
}

// Setter of pane a's size (px) for the split as laid out now: trades
// flex-grow with sibling b, their total grow and total px unchanged. The grow
// shares only the free px: a zero-basis pane keeps its borders and padding.
function splitSetter(a, b, axis) {
  const vert = axis === AXIS.Y;
  const sides = vert ? ["Top", "Bottom"] : ["Left", "Right"];
  const measure = (el) => {
    const cs = getComputedStyle(el);
    const r = el.getBoundingClientRect();
    const fixed = sides.reduce(
      (sum, s) => sum + parseFloat(cs[`border${s}Width`]) + parseFloat(cs[`padding${s}`]), 0);
    return { px: vert ? r.height : r.width, fixed, grow: parseFloat(cs.flexGrow) };
  };
  const ma = measure(a), mb = measure(b);
  const free = ma.px + mb.px - ma.fixed - mb.fixed;
  const sumG = ma.grow + mb.grow || DEFAULT_SPLIT_GROW;
  return (px) => {
    // Not laid out (hidden): nothing to share.
    if (free <= 0) return;
    const aFree = Math.max(0, Math.min(px - ma.fixed, free));
    a.style.flexGrow = String((aFree / free) * sumG);
    b.style.flexGrow = String(((free - aFree) / free) * sumG);
  };
}

// Generic two-pane splitter: dragging the grip trades flex-grow between
// sibling panes a and b. Total grow maps linearly to total pixels, so the
// drag tracks the pointer 1:1. Mirrors the play-dock grip math. snap(aPx):
// where a release settles a (px), or null to leave it.
function attachSplitter(grip, a, b, axis, persistKey, snap = null) {
  grip.addEventListener("pointerdown", (eDown) => {
    if (eDown.button !== 0) return;
    eDown.preventDefault();
    try { grip.setPointerCapture(eDown.pointerId); } catch { /* */ }
    grip.classList.add(DRAGGING_CLASS);

    const vert = axis === AXIS.Y;
    const aRect = a.getBoundingClientRect();
    const p0 = vert ? eDown.clientY : eDown.clientX;
    const a0 = vert ? aRect.height : aRect.width;
    const setA = splitSetter(a, b, axis);
    const track = (e) => setA(a0 + (vert ? e.clientY : e.clientX) - p0);
    const onUp = () => {
      grip.classList.remove(DRAGGING_CLASS);
      grip.removeEventListener("pointermove", onMove);
      grip.removeEventListener("pointerup", onUp);
      grip.removeEventListener("pointercancel", onUp);
      const r = a.getBoundingClientRect();
      const snapped = snap?.(vert ? r.height : r.width);
      if (snapped != null) setA(snapped);
      persistSplit(persistKey, a, b);
    };
    const onMove = endOnGripLeave(grip, vert, track, onUp);
    grip.addEventListener("pointermove", onMove);
    grip.addEventListener("pointerup", onUp);
    grip.addEventListener("pointercancel", onUp);
  });
}

// ---- Tourneys list -------------------------------------------------------

// Selection invariant: a non-empty list always has exactly one selected
// row. When the persisted selection is gone, fall back to the first row.
function ensureSelection(ctx) {
  if (ctx.tournaments.some((t) => t.id === ctx.selectedId)) return;
  setSelected(ctx, ctx.tournaments[0]?.id ?? null);
}

// Persisted so the last selection survives reloads; null clears the key.
function setSelected(ctx, id) {
  ctx.selectedId = id;
  saveRaw(STORAGE_KEY.STUDIO_SELECTED_ID, id);
}

// Click handler: repaint selection in place (preserves scroll), then rebind
// the live store, standings/log panes, and ribbon to the selection.
function studioSelect(ctx, id) {
  if (ctx.selectedId === id) return;
  setSelected(ctx, id);
  // Re-render (not a class toggle) so rowNav's current-row mark follows too;
  // rebuilding the tbody keeps the scroll position.
  ctx.tourneyTable?.render(ctx.tournaments);
  syncLive(ctx);
  syncRibbon(ctx);
  paintWall(ctx);
}

// Bind the table to a single row: collapse any multi-selection onto it, then
// rebind the panes. Re-syncs the ribbon when the row was already selected --
// studioSelect skips that, but the collapse still changed the verbs.
function studioSelectRow(ctx, id) {
  const same = ctx.selectedId === id;
  ctx.ms.collapseTo(id);
  studioSelect(ctx, id);
  if (same) syncRibbon(ctx);
}

function selectedTournament(ctx) {
  return ctx.tournaments.find((t) => t.id === ctx.selectedId) || null;
}

// Tournaments the ribbon acts on: the whole marked set, or just the selected
// row when there is no multi-selection.
function selectedTournaments(ctx) {
  return selectionTargets(ctx.ms, ctx.tournaments, selectedTournament(ctx));
}

// Activate the bottom-right Standings tab; the wa-tab-show listener persists it.
function showStandingsTab(ctx) {
  ctx.rightTabsEl?.setAttribute("active", STUDIO_TAB_STANDINGS);
}

// Games cell: while running, Arena's progress bar (label then bar); otherwise
// "played / total".
function gamesCell(t) {
  const total = totalGames(t);
  const played = t.standings?.games ?? 0;
  if (t.status === STATUS.RUNNING && total) {
    return `<div class="studio-progress">${progressLabelHtml(played, total)}${progressBarHtml(played, total)}</div>`;
  }
  return total ? `${played} / ${total}` : (played ? String(played) : "");
}

// Rows are the tournament objects themselves; the created column is the
// deterministic tiebreak.
const TOURNEY_COLUMNS = [
  { key: "status", label: "Status", width: 17, firstDir: SORT_DIR.ASC, rank: STATUS_RANK, neverClip: true,
    tdClass: "studio-tourney-status", cell: (t) => statusBadgeHtml(t.status) + sprtBadgeHtml(t) },
  { key: "created", label: STAMP_LABEL.CREATED, width: 20, firstDir: SORT_DIR.DESC, field: "created_at", tiebreak: true,
    tdClass: "studio-tourney-created", cell: (t) => escapeHtml(formatStamp(t.created_at)) },
  { key: "started", label: STAMP_LABEL.STARTED, width: 20, firstDir: SORT_DIR.DESC, field: "started_at",
    tdClass: "studio-tourney-started", cell: (t) => escapeHtml(formatStamp(t.started_at)) },
  { key: "ended", label: STAMP_LABEL.ENDED, width: 20, firstDir: SORT_DIR.DESC, field: "ended_at", defaultHidden: true,
    tdClass: "studio-tourney-ended", cell: (t) => escapeHtml(formatStamp(t.ended_at)) },
  { key: "name", label: "Name", width: 14, alwaysOn: true, firstDir: SORT_DIR.ASC,
    tdClass: "studio-tourney-name", tdTitle: (t) => t.name, cell: (t) => escapeHtml(t.name) },
  { key: "games", label: "Completed", width: 29, sortable: false,
    tdClass: "studio-tourney-games", cell: gamesCell },
];

// Build the tourney table once (data-table.js); renderTourneys fills it.
// Row clicks are delegated: rows are rebuilt on every render.
function buildTourneyTable(ctx) {
  const pane = ctx.tourneysPaneEl;
  if (!pane) return;
  const tt = createTable({
    cls: "studio-tourney",
    tableClass: "wb-table studio-tourney-tbl",
    columns: TOURNEY_COLUMNS,
    layoutKey: STORAGE_KEY.STUDIO_TOURNEY_LAYOUT,
    minPct: STUDIO_TOURNEY_MIN_PCT,
    traits: {
      sort: {
        sortKey: STORAGE_KEY.STUDIO_TOURNEY_SORT,
        stackKey: STORAGE_KEY.STUDIO_TOURNEY_STACK,
      },
      resize: true, reorder: true, hide: true, fit: true, look: ctx.rightLook,
      // Arrows move the selection; Shift extends the multi-selection from its
      // lead row.
      rowNav: {
        isSelected: (t) => t.id === ctx.selectedId,
        onSelect: (row) => studioSelectRow(ctx, row.dataset.id),
        onExtend: (row) => ctx.ms.extendTo(row.dataset.id),
        lead: () => tt.tbody.querySelector(`${TOURNEY_ROW_SEL}[data-id="${ctx.ms.lead()}"]`),
      },
    },
    rowAttrs: (t) => ({
      class: TOURNEY_ROW_CLASS + (t.id === ctx.selectedId ? " selected" : ""),
      "data-id": t.id,
    }),
    // Every rebuild drops the multi-select marks: prune repaints them.
    onRender: (reason) => {
      ctx.ms.prune();
      if (reason === RENDER_REASON.SORT) scrollSortedRowIntoView(tt.tbody, "tr.selected");
    },
  });
  pane.replaceChildren(tt.wrap);
  const table = tt.bodyTable;
  // Clicking a row focuses the table so the arrows continue from there.
  table.addEventListener("click", (ev) => {
    const id = ev.target.closest(TOURNEY_ROW_SEL)?.dataset.id;
    if (id) ctx.ms.handleClick(ev, id);
    table.focus({ preventScroll: true });
  });
  table.addEventListener("dblclick", (ev) => {
    const t = ctx.tournaments.find((x) => x.id === ev.target.closest(TOURNEY_ROW_SEL)?.dataset.id);
    if (!t) return;
    studioSelectRow(ctx, t.id);
    ctx.actions?.info(t);
  });
  suppressModifierClickSelect(table);
  ctx.tourneyTable = tt;
}

function renderTourneys(ctx) {
  if (!ctx.tourneyTable) return;
  ensureSelection(ctx);
  // An empty list's empty state lives on the Boards wall (paintWall). The
  // table's onRender prunes the multi-selection before the ribbon syncs.
  ctx.tourneyTable.render(ctx.tournaments);
  syncRibbon(ctx);
  paintWall(ctx);
}

// ---- Ribbon actions ------------------------------------------------------
// Reuse Arena's tournament verbs via the shared adapter; target the selected
// tourney. New follows fastchess like Arena; the rest follow status.
function wireRibbonActions(ctx) {
  const q = (sel) => ctx.ribbonEl.querySelector(sel);
  ctx.ribbonBtns = {
    create: q(".studio-new"), start: q(".studio-start"), stop: q(".studio-stop"),
    info: q(".studio-info"), edit: q(".studio-edit"),
    duplicate: q(".studio-duplicate"), remove: q(".studio-remove"),
  };
  ctx.actions = tournamentActions({
    api: ctx.api, log: ctx.log,
    getSettings: () => ctx.tournSettings,
    reload: () => studioLoadList(ctx),
    // Info dialog's Status link: select the tourney and reveal Standings.
    onStatusClick: (t) => { studioSelectRow(ctx, t.id); showStandingsTab(ctx); },
  });
  const onSel = (fn) => () => { const t = selectedTournament(ctx); if (t) fn(t); };
  ctx.ribbonBtns.create.addEventListener("click", () => ctx.actions.create());
  ctx.ribbonBtns.start.addEventListener("click", onSel(ctx.actions.start));
  ctx.ribbonBtns.stop.addEventListener("click", onSel(ctx.actions.stop));
  ctx.ribbonBtns.info.addEventListener("click", onSel(ctx.actions.info));
  ctx.ribbonBtns.edit.addEventListener("click", onSel(ctx.actions.edit));
  ctx.ribbonBtns.duplicate.addEventListener("click", onSel(ctx.actions.duplicate));
  ctx.ribbonBtns.remove.addEventListener("click", () => {
    removeSelected(ctx.actions, selectedTournaments(ctx));
  });
}

function syncRibbon(ctx) {
  const b = ctx.ribbonBtns;
  if (!b) return;
  b.create.disabled = fastchessMissing(ctx.tournSettings);
  const t = selectedTournament(ctx);
  if (!t) {
    for (const k of ["start", "stop", "info", "edit", "duplicate", "remove"]) b[k].disabled = true;
    return;
  }
  // Multi-selection: Remove is the only verb with a sensible bulk meaning,
  // and the server refuses to delete a running tournament.
  if (ctx.ms.multi()) {
    for (const k of ["start", "stop", "info", "edit", "duplicate"]) b[k].disabled = true;
    b.remove.disabled = ctx.ms.ids().includes(ctx.activeId);
    return;
  }
  const isActive = t.id === ctx.activeId;
  const anotherRunning = ctx.activeId !== null && !isActive;
  const status = t.status;
  const isRestart = status === STATUS.STOPPED || status === STATUS.FAILED;
  b.start.disabled = isActive || anotherRunning || status === STATUS.RUNNING || status === STATUS.DONE;
  b.stop.disabled = !isActive;
  b.remove.disabled = isActive;
  b.info.disabled = false;
  b.edit.disabled = isActive || status === STATUS.DONE;
  b.duplicate.disabled = false;
  setStartVerb(b.start, isRestart);
}

// Each row's ended_at (the Ended column): its end time as known now; a row
// the server died under shows the server's late stamp until its last game's
// end is fetched (tournament-end-time.js). Resolves once all are in.
function applyEndTimes(ctx) {
  const fetches = [];
  for (const t of ctx.tournaments) {
    const known = knownEndTime(t);
    t.ended_at = known ?? t.stopped_at;
    if (known === undefined) fetches.push(resolveEndTime(ctx.api, t, { log: ctx.log }));
  }
  if (!fetches.length) return Promise.resolve();
  return Promise.all(fetches).then(() => { applyEndTimes(ctx); ctx.scheduleRenderTourneys?.(); });
}

// Fetch the tournament list; a generation guard drops out-of-order
// responses so a slow reload can't clobber a newer one. Settles once the
// latest load has landed (see loadList).
function studioLoadList(ctx, opts) {
  ctx.listLoad = loadList(ctx, opts);
  return ctx.listLoad;
}

async function loadList(ctx, { deferRender = false } = {}) {
  const gen = ++ctx.listGen;
  let body;
  try {
    body = await ctx.api("GET", TOURNAMENTS_ENDPOINT);
  } catch (e) {
    reportError({ log: ctx.log }, LOAD_FAIL_MSG, e);
    return;
  }
  // Superseded: settle with the newer load, so a caller (the reveal gate)
  // waits for the list, live view and boards that land, not none.
  if (gen !== ctx.listGen) return ctx.listLoad;
  if (!ctx.tourneysPaneEl) return;
  ctx.tournaments = body.tournaments || [];
  ctx.activeId = body.active_id ?? null;
  ctx.endTimesReady = applyEndTimes(ctx);
  if (deferRender) {
    // In the frame: a running row's pulse animation, started by a style
    // update in a hidden window, is never run or freed.
    ensureSelection(ctx);
    ctx.scheduleRenderTourneys();
  } else {
    renderTourneys(ctx);
  }
  syncLive(ctx);
}

// ---- Selection binding ---------------------------------------------------
// Engines/Games/Boards show the *running* tourney's live state (empty unless
// it's selected). Standings/Event Log bind to the selected tourney (any):
// the running one is kept fresh by the live store; others load a snapshot.

function syncLive(ctx) {
  const runningSelected = ctx.selectedId && ctx.selectedId === ctx.activeId;
  if (runningSelected) {
    if (ctx.liveTid !== ctx.selectedId) startLive(ctx, ctx.selectedId);
  } else {
    stopLive(ctx);
    loadSelected(ctx);
  }
}

// Snapshot standings + event log for a non-running selected tourney. Guarded
// so repeated list reloads don't re-fetch the same selection.
function loadSelected(ctx, force = false) {
  if (!force && ctx.selLoadedId === ctx.selectedId) return;
  ctx.selLoadedId = ctx.selectedId;
  const tid = ctx.selectedId;
  const gen = ++ctx.selGen;
  if (!tid) {
    setSelPending(ctx, false);
    ctx.selDetail = null; ctx.selEvents = [];
    renderStandingsPane(ctx); renderLogPane(ctx);
    return;
  }
  setSelPending(ctx, true);
  ctx.api("GET", `${TOURNAMENTS_ENDPOINT}/${tid}`)
    .then((d) => { if (gen === ctx.selGen) { ctx.selDetail = d; setSelPending(ctx, false); renderStandingsPane(ctx); paintWall(ctx); } })
    .catch(() => { if (gen === ctx.selGen) { setSelPending(ctx, false); renderStandingsPane(ctx); } });
  ctx.api("GET", `${TOURNAMENTS_ENDPOINT}/${tid}/events`)
    .then((r) => { if (gen === ctx.selGen) { ctx.selEvents = buildLog(r.events); renderLogPane(ctx); } })
    .catch(() => {});
}

// Replay raw /events through the log pipeline so entries match live shape.
function buildLog(events) {
  const s = createLiveState();
  for (const e of (events || [])) if (e.kind?.startsWith(EVT_PREFIX)) addLogEntry(s, e);
  return s.eventLog;
}

function startLive(ctx, tid) {
  stopLive(ctx);
  ctx.live = createLiveState();
  ctx.liveTid = tid;
  ctx.liveUnsub = ctx.events.on((evt) => livePushEvent(ctx, evt));
  const gen = ++ctx.liveGen;
  ctx.selGen++; // supersede any pending snapshot load
  // Selecting the running tourney is a selection change too: its panes hold
  // the previously-selected tourney's rows until the detail GET lands.
  setSelPending(ctx, true);
  // Resolves once this start's boards are restored and fully drawn; the
  // initial perspective reveal (ready) awaits it so no empty slots flash.
  ctx.boardsRestored = Promise.all([
    ctx.api("GET", `${TOURNAMENTS_ENDPOINT}/${tid}`),
    ctx.api("GET", `${TOURNAMENTS_ENDPOINT}/${tid}/events`),
  ]).then(async ([detail, ev]) => {
    if (gen !== ctx.liveGen || !ctx.live) return;
    seedFromDetail(ctx.live, detail);
    for (const e of (ev.events || [])) if (e.kind?.startsWith(EVT_PREFIX)) backfillEvent(ctx.live, e, tid);
    ctx.selDetail = detail;
    setSelPending(ctx, false);
    renderLivePanes(ctx);
    renderStandingsPane(ctx);
    renderLogPane(ctx);
    paintWall(ctx);
    // Wait for the board style so restored boards aren't styled with the
    // default; re-check liveness after the await.
    await ctx.boardStyleReady;
    if (gen === ctx.liveGen && ctx.live) await restoreBoards(ctx);
  }).catch((e) => {
    // Undim on failure regardless of generation: a superseded start already
    // had its pending re-armed by the newer one (setSelPending is idempotent).
    if (gen === ctx.liveGen) { setSelPending(ctx, false); renderStandingsPane(ctx); }
    reportError({ log: ctx.log }, LOAD_FAIL_MSG, e);
  });
}

function stopLive(ctx) {
  ctx.liveUnsub?.();
  ctx.liveUnsub = null;
  ctx.live = null;
  ctx.liveTid = null;
  ctx.liveGen++;
  // Force the next loadSelected to re-fetch (e.g. a finished tourney that was
  // running+selected needs its final REST snapshot).
  ctx.selLoadedId = null;
  closeAllLiveGames();
  renderLivePanes(ctx);
}

// Always-on (selection-independent) crash surfacing: a tournament can fail
// while the user is inspecting a different one, so this fires from the list
// subscriber, not the per-live-session handler.
function toastRunnerCrash(ctx, evt) {
  if (evt.payload?.kind !== KIND.RUNNER_CRASH) return;
  const tid = evt.payload?.tournament_id;
  const t = ctx.tournaments.find((x) => x.id === tid);
  const name = t ? t.name : "Tournament";
  toast(`${name} failed: ${crashErrorLine(evt.payload)}`, {
    variant: "danger", duration: CRASH_TOAST_DURATION_MS,
  });
}

// Maintain the live maps from the WS stream; coalesce pane repaints and keep
// standings fresh (re-fetch on game/status changes).
function livePushEvent(ctx, evt) {
  if (!evt?.kind?.startsWith(EVT_PREFIX) || !ctx.live) return;
  const tid = evt.payload?.tournament_id;
  if (tid && tid !== ctx.liveTid) return;
  const inner = evt.payload?.kind;
  addLogEntry(ctx.live, evt);
  applyEventKind(ctx.live, evt, inner, ctx.liveTid);
  // A reconcile resolves a watched game -> persist so reload can rehydrate
  // it as a frozen board.
  if (inner === KIND.GAME_RECONCILED) saveBoards(ctx);
  if (evt.kind === EVT.STATUS || inner === KIND.GAME_FINISHED || inner === KIND.DONE || inner === KIND.STOPPED) {
    ctx.refreshStandings();
  }
  if (ctx._panesPending) return;
  ctx._panesPending = true;
  requestAnimationFrame(() => { ctx._panesPending = false; renderLivePanes(ctx); renderLogPane(ctx); });
}

// Panes fed by selDetail: dimmed together while a selection-change fetch is
// in flight, so switching tourneys never presents another one's numbers as
// current on whichever tab the user opens next.
function selDetailPanes(ctx) {
  return [ctx.standingsPaneEl, ctx.h2hPaneEl, ctx.historyPaneEl];
}

// Arm/disarm the loading dim. The delay is a display cadence we own (avoids a
// flash on the common fast fetch), not a wait on anyone else's state.
function setSelPending(ctx, pending) {
  clearTimeout(ctx.selPendingTimer);
  ctx.selPendingTimer = null;
  ctx.selPending = pending;
  if (!pending) {
    applySelPendingClass(ctx, false);
    return;
  }
  ctx.selPendingTimer = setTimeout(() => {
    ctx.selPendingTimer = null;
    if (ctx.selPending) applySelPendingClass(ctx, true);
  }, SEL_PENDING_DIM_DELAY_MS);
}

// Dim goes on the scrolling pane, the spinner on its non-scrolling wrapper
// (see the .studio-pane-loading-host rules for why the overlay can't live
// inside the scroller).
function applySelPendingClass(ctx, on) {
  for (const el of selDetailPanes(ctx)) {
    el?.classList.toggle(PANE_LOADING_CLASS, on);
    el?.parentElement?.classList.toggle(PANE_LOADING_HOST_ACTIVE_CLASS, on);
  }
}

function renderStandingsPane(ctx) {
  if (ctx.standingsBodyEl) renderStandings(ctx.standingsBodyEl, ctx.selDetail, true);
  // H2H and History share standings' data (selDetail) + cadence; repaint
  // them from the same sites.
  if (ctx.h2hBodyEl) renderH2H(ctx.h2hBodyEl, ctx.selDetail);
  renderHistory(ctx);
}

// History game-record field keys: the single source for column keys, row
// properties, and the comparator `field`. white/black reuse SIDE; num is the
// synthetic 1-based game order.
const HK = Object.freeze({ NUM: "num", RESULT: "result", OPENING: "opening" });

// Result sorts by meaning, not text: White win -> draw -> Black win, with
// unfinished/unknown last (ascending); num breaks ties.
const RESULT_RANK = Object.freeze({
  [RESULT.WHITE_WIN]: 0,
  [RESULT.DRAW]: 1,
  [RESULT.BLACK_WIN]: 2,
});

// History table columns: num is the numeric game order, the stable tiebreak,
// and always shown (it names the game); white/black/opening sort as text,
// result by RESULT_RANK.
const HISTORY_COLUMNS = [
  { key: HK.NUM, label: "#", width: 12, alwaysOn: true, firstDir: SORT_DIR.ASC, numeric: true, tiebreak: true,
    tdClass: "studio-history-num", cell: (r) => r[HK.NUM] },
  { key: SIDE.WHITE, label: SIDE_LABEL[SIDE.WHITE], width: 20, firstDir: SORT_DIR.ASC,
    tdTitle: (r) => r[SIDE.WHITE], cell: (r) => escapeHtml(r[SIDE.WHITE]) },
  { key: SIDE.BLACK, label: SIDE_LABEL[SIDE.BLACK], width: 20, firstDir: SORT_DIR.ASC,
    tdTitle: (r) => r[SIDE.BLACK], cell: (r) => escapeHtml(r[SIDE.BLACK]) },
  { key: HK.RESULT, label: "Result", width: 13, firstDir: SORT_DIR.ASC, rank: RESULT_RANK,
    tdClass: "studio-history-result", cell: (r) => escapeHtml(r[HK.RESULT]) },
  { key: HK.OPENING, label: "Opening", width: 35, firstDir: SORT_DIR.ASC,
    tdTitle: (r) => r[HK.OPENING], cell: (r) => escapeHtml(r[HK.OPENING]) },
];

// Replay the game in `row` (its data-id is the 1-based game number).
function openHistoryRow(ctx, row) {
  const tid = ctx.selDetail?.id;
  if (!tid) return;
  replayTournamentGame({ tournamentId: tid, gameN: Number(row.dataset.id) })
    .catch((e) => reportError({ log: ctx.log }, REVIEW_FAIL_MSG, e));
}

// Build the History table once (data-table.js); renderHistory fills it.
// The body is one Tab stop and the arrows walk a row cursor (rowNav, no
// selection); click opens a row, Enter/Space the cursor row.
function buildHistoryTable(ctx) {
  const pane = ctx.historyPaneEl;
  if (!pane) return;
  const ht = createTable({
    cls: "studio-history",
    tableClass: "wb-table studio-history-tbl",
    columns: HISTORY_COLUMNS,
    layoutKey: STORAGE_KEY.STUDIO_HISTORY_LAYOUT,
    minPct: STUDIO_HISTORY_MIN_PCT,
    traits: {
      sort: { sortKey: STORAGE_KEY.STUDIO_HISTORY_SORT, stackKey: STORAGE_KEY.STUDIO_HISTORY_STACK },
      resize: true, reorder: true, hide: true, fit: true, look: ctx.rightLook, rowNav: {},
    },
    rowAttrs: (r) => ({
      class: HISTORY_ROW_CLASS,
      "data-id": r[HK.NUM],
      title: `Review game ${r[HK.NUM]}`,
    }),
  });
  pane.replaceChildren(ht.wrap);
  const table = ht.bodyTable;
  table.addEventListener("click", (ev) => {
    const row = ev.target.closest(HISTORY_ROW_SEL);
    if (row) openHistoryRow(ctx, row);
  });
  table.addEventListener("keydown", (ev) => {
    const row = ht.currentRow();
    if (!row || !ACTIVATE_KEYS.has(ev.key)) return;
    ev.preventDefault();
    openHistoryRow(ctx, row);
  });
  ctx.historyTable = ht;
}

// Completed games for the selected tourney. The 1-based row number is the
// game number the replay endpoint expects (same DECISIVE_RESULTS filter, no
// dedup), so a click resolves to the same PGN slice regardless of sort.
function renderHistory(ctx) {
  if (!ctx.historyTable) return;
  const games = ctx.selDetail?.id ? (ctx.selDetail.games || []) : [];
  ctx.historyTable.render(games.map((g, i) => ({
    [HK.NUM]: i + 1, [SIDE.WHITE]: g.white, [SIDE.BLACK]: g.black,
    [HK.RESULT]: g.result, [HK.OPENING]: g.opening || "",
  })));
}

// The selected tournament's event log: live while it runs, else as loaded.
function logEvents(ctx) {
  const running = ctx.selectedId && ctx.selectedId === ctx.activeId;
  return (running && ctx.live) ? ctx.live.eventLog : (ctx.selEvents || []);
}

function renderLogPane(ctx) {
  if (!ctx.logListEl) return;
  renderEventLogList(ctx.logListEl, logEvents(ctx), ctx.logPaneEl);
}

function renderLivePanes(ctx) {
  renderEnginesPane(ctx);
  renderGamesPane(ctx);
  if (ctx.live) syncWaitingOverlays(ctx.live);
}

function liveRow(iconHtml, label) {
  const li = document.createElement("li");
  li.className = "wb-sched-live";
  li.innerHTML = `<span class="wb-sched-icon" aria-hidden="true">${iconHtml}</span>` +
    `<span class="wb-sched-game" title="${escapeHtml(label)}">${escapeHtml(label)}</span>`;
  return li;
}

function addWatchControls(ctx, li, attachKey, openOpts, watchOpts) {
  appendWatchControls(li, attachKey, () => studioWatch(ctx, openOpts), watchOpts);
}

function renderEnginesPane(ctx) {
  const pane = ctx.enginesPaneEl;
  if (!pane) return;
  const proxies = ctx.live?.activeProxies;
  if (!proxies || proxies.size === 0) {
    pane.innerHTML = `<div class="wb-empty">${NO_ENGINES_MSG}</div>`;
    return;
  }
  const ul = document.createElement("ul");
  ul.className = "wb-sched-list";
  for (const [pid, label] of engineRowEntries(proxies, ctx.enginesSort)) {
    const li = liveRow(ICON_ENGINE_ROW, label);
    markEngineRow(li, ctx.live.livePairings.has(pid));
    addWatchControls(ctx, li, pid, { proxyId: pid, label, engineName: label },
      { watchingIcon: "gear" });
    ul.appendChild(li);
  }
  pane.replaceChildren(ul);
}

function renderGamesPane(ctx) {
  const pane = ctx.gamesPaneEl;
  if (!pane) return;
  const pairings = ctx.live?.livePairings;
  if (!pairings || pairings.size === 0) {
    pane.innerHTML = `<div class="wb-empty">${NO_GAMES_MSG}</div>`;
    return;
  }
  // Both proxies map to the same info object; dedupe per pair.
  const ul = document.createElement("ul");
  ul.className = "wb-sched-list";
  const shown = new Set();
  for (const [, info] of pairings) {
    const key = [info.proxyA, info.proxyB].sort().join(":");
    if (shown.has(key)) continue;
    shown.add(key);
    const wLabel = info.sideA === SIDE.WHITE ? info.engineA : info.engineB;
    const bLabel = info.sideA === SIDE.WHITE ? info.engineB : info.engineA;
    const li = liveRow(ICON_GAME_ROW, `${wLabel} - ${bLabel}`);
    const attachKey = info.pairId || key;
    addWatchControls(ctx, li, attachKey, {
      proxyId: info.proxyA, gameId: info.pairId || null,
      label: `${wLabel} vs ${bLabel}`, engineName: wLabel,
    });
    ul.appendChild(li);
  }
  pane.replaceChildren(ul);
}

// ---- Boards (live game watch) --------------------------------------------
// Boards are WinBoxes rooted in the scrollable region, laid out by index in
// a 4-column grid (see boardCell for sizing). No free drag; re-gridded on
// open/close/resize.

// Boards taking grid slots (minimized/maximized boards don't).
const laidOutCount = () => getLiveWindows().filter((wb) => !wb.min && !wb.max).length;
const minimizedCount = () => getLiveWindows().filter((wb) => wb.min).length;

// The grid's rows with its minimized boards back in: what a snap keeps, so
// minimizing a board suspends it (the grip stays) and restoring resumes it.
const snapGridRows = (ctx) => boardCell(ctx, minimizedCount()).rows;

// 4 columns; 1 when narrow and tall (phone portrait). Short = phone landscape.
function studioCols() {
  return mqMobile.matches && !mqMobileH.matches ? 1 : STUDIO_COLS;
}

// Cell size: width fills the region across the columns (>= the Arena board
// minimum), height keeps the board square (width + the fixed window chrome).
// Fewer boards than columns widen, at the full grid's height.
// Height is whole device px off the narrowest column (snapped widths vary by
// 1px), so no board's own square cap (width + chrome) trims it shorter.
// x0/dpr: the region's page x and the device pixel ratio, for slotRect.
// y0: desktop centers a grid shorter than the region (whole device px);
// gridH: the grid's height; gridBottom: where it ends (the info wall's strip).
// rows: the grid's row count.
// pending: boards not yet open but about to take slots. width: the region's
// content width to fit (default: as laid out now).
function boardCell(ctx, pending = 0, width = ctx.boardsEl ? regionSize(ctx.boardsEl).innerW : 0) {
  const gridCols = studioCols();
  const el = ctx.boardsEl;
  const dpr = window.devicePixelRatio;
  const laidOut = laidOutCount() + pending;
  const cols = Math.max(1, Math.min(gridCols, laidOut));
  const fit = width / cols;
  const cw = Math.max(LIVE_MIN_WIDTH, fit);
  const gridCw = Math.max(LIVE_MIN_WIDTH, width / gridCols);
  const chDev = Math.floor(gridCw * dpr) + Math.floor((LIVE_MIN_HEIGHT() - LIVE_MIN_WIDTH) * dpr);
  const ch = chDev / dpr;
  const rows = Math.ceil(laidOut / cols);
  const gridH = rows * ch;
  const centered = !mqMobile.matches && !ctx._maxWb;
  const spare = centered ? Math.max(0, (el?.clientHeight ?? 0) - gridH) : 0;
  const y0 = Math.floor((spare / 2) * dpr) / dpr;
  return {
    cw, ch, cols, overflowX: cw > fit, x0: el?.getBoundingClientRect().left ?? 0, dpr,
    y0, gridH, gridBottom: y0 + gridH, rows,
  };
}

// Edges land on whole device pixels (columns in page coordinates), so the
// seam two boards share always rounds to the same pixel at any DPR. The last
// column's right edge is left to CSS (WB_EDGE_RIGHT_CLASS).
function slotRect(i, { cw, ch, cols, x0, dpr, y0 }) {
  const col = i % cols, row = Math.floor(i / cols);
  const colEdge = (c) => Math.round((x0 + c * cw) * dpr) / dpr - x0;
  const x = colEdge(col);
  return { x, y: y0 + row * ch, w: colEdge(col + 1) - x, h: ch };
}

// Reposition every open board into its slot; size the scroll canvas to the
// grid extent. A maximized board is refit to the (expanded) region;
// minimized windows keep their dock geometry.
function regridBoards(ctx) {
  if (!ctx.boardsEl) return;
  syncScrollbar(ctx);
  const cell = boardCell(ctx);
  // Only laid-out boards take slots; minimized (trayed) and maximized boards
  // are skipped so visible boards pack with no gaps.
  let slot = 0;
  for (const wb of getLiveWindows()) {
    if (wb.min) continue;
    const lastCol = wb.max || (!cell.overflowX && slot % cell.cols === cell.cols - 1);
    wb.g?.classList.toggle(WB_EDGE_RIGHT_CLASS, lastCol);
    if (wb.max) { fillRegion(ctx, wb); continue; }
    const r = slotRect(slot++, cell);
    // Same size (a height-only region change): skip the board's resize work.
    if (wb.width !== r.w || wb.height !== r.h) wb.resize(r.w, r.h);
    wb.move(r.x, r.y);
  }
  sizeCanvas(ctx, slot, cell);
  fitWallToStrip(ctx, slot, cell);
  previewSnap(ctx);
  syncRovingTabStop(ctx.boardsEl, BOARD_SEL, BOARD_CONTROL_SELS);
  // Single source of truth for board presence (laid-out or maximized).
  const hasBoards = anyBoardsShown();
  if (!hasBoards) ctx._fromNoBoards = true;
  // The info wall fills the region when no boards are shown; boards hide it
  // (paintWall also toggles the .no-boards scroll-clip class).
  paintWall(ctx, hasBoards);
  // Mobile: pin the board area to one board; collapse to nothing when there
  // are no boards rather than reserve a blank strip. Desktop lets the flex
  // split govern the height.
  ctx.boardsEl.style.height = mqMobile.matches ? (hasBoards ? `${slotRect(0, cell).h}px` : "0") : "";
  // A snapped grip's grid changed rows: the snap is off, and the split it
  // kept adjusting is the one a reload restores.
  if (ctx._snapRows !== null && !mqMobile.matches && !ctx._maxWb && snapGridRows(ctx) !== ctx._snapRows) {
    setSnapRows(ctx, null);
    persistSplit(STORAGE_KEY.STUDIO_SPLIT_ROW, ctx.boardsEl, ctx.bottomEl);
  }
}

// The row grip is snapped to the grid's bottom while the grid keeps `rows`
// rows (null: not snapped). Persisted: a reload restores the snap.
function setSnapRows(ctx, rows) {
  ctx._snapRows = rows;
  saveJson(STORAGE_KEY.STUDIO_SNAP_ROWS, rows);
  showSnap(ctx);
}

function showSnap(ctx) {
  ctx.gripRowEl?.classList.toggle(SNAPPED_CLASS, ctx._snapRows !== null);
}

// Row grip release (region px tall): snap it (snapToGrid), and note whether
// it now sits at the grid's bottom (within a device px), snapped or dragged.
function releaseRowGrip(ctx, px) {
  ctx._fromNoBoards = false;
  const snapped = snapToGrid(ctx, px);
  setSnapRows(ctx, bottomRows(ctx, snapped ?? px));
  return snapped;
}

// Boards opened from none: a split already at the grid's bottom snaps.
function adoptSnap(ctx) {
  if (!ctx._fromNoBoards || ctx._snapRows !== null) return;
  const rows = bottomRows(ctx, regionSize(ctx.boardsEl).outerH);
  if (rows !== null) setSnapRows(ctx, rows);
}

// The grid's row count when a region px tall ends at its bottom (within a
// device px), else null.
function bottomRows(ctx, px) {
  if (!snapEligible(ctx)) return null;
  // Full width, as keepSnapped measures it.
  const { gridH, rows, dpr } = boardCell(ctx, 0, regionSize(ctx.boardsEl).w);
  // Minimized boards that take rows away: a snap here couldn't be kept.
  if (rows !== snapGridRows(ctx)) return null;
  return Math.abs(px - gridH) < 1 / dpr ? rows : null;
}

// While the row grip drags: mark whether releasing here snaps it, the grip
// with dimmed dots and the info wall's strip with a guide on its top edge
// (the grid's bottom, which the grip closes up to).
function previewSnap(ctx) {
  const dragging = ctx.gripRowEl?.classList.contains(DRAGGING_CLASS);
  let on = false;
  if (dragging && snapEligible(ctx)) {
    const px = regionSize(ctx.boardsEl).outerH;
    on = bottomRows(ctx, gridSnap(ctx, px) ?? px) !== null;
  }
  ctx.gripRowEl?.classList.toggle(SNAP_PREVIEW_CLASS, on);
  ctx.boardsWallEl?.classList.toggle(SNAP_PREVIEW_CLASS, on);
}

// A region resize not from the grip (the window's) keeps a snapped grip at
// the grid's bottom: the grid's height follows the region's width.
function keepSnapped(ctx) {
  if (ctx._snapRows === null || mqMobile.matches || ctx._maxWb) return;
  if (ctx.gripRowEl.classList.contains(DRAGGING_CLASS)) return;
  // Full width: a too-short region's own scrollbar must not narrow the grid.
  const { w, outerH } = regionSize(ctx.boardsEl);
  const { gridH, rows, dpr } = boardCell(ctx, 0, w);
  // Rows changed: regridBoards turns the snap off, or minimized boards
  // suspend it (snapGridRows), the grip staying put.
  if (rows !== ctx._snapRows || Math.abs(outerH - gridH) < 1 / dpr) return;
  splitSetter(ctx.boardsEl, ctx.bottomEl, AXIS.Y)(gridH);
}

// After the boards are restored: re-apply a saved snap (its rows permitting).
function restoreSnap(ctx) {
  if (!ctx.boardsEl) return;
  ctx._snapRows = loadJson(STORAGE_KEY.STUDIO_SNAP_ROWS);
  showSnap(ctx);
  ctx.onBoardResize();
}

// The region's exact (fractional) content size, scrollbars included, its
// border-box height, and innerW: w less a shown vertical scrollbar (the
// width boards lay out in). offset/client sizes round to whole px, so only
// a shown scrollbar (syncScrollbar's) is measured with them.
function regionSize(el) {
  const cs = getComputedStyle(el);
  const r = el.getBoundingClientRect();
  const borderX = parseFloat(cs.borderLeftWidth) + parseFloat(cs.borderRightWidth);
  const w = r.width - borderX;
  const scrollbarW = cs.overflowY === OVERFLOW_SCROLL ? el.offsetWidth - el.clientWidth - borderX : 0;
  return {
    w,
    innerW: w - scrollbarW,
    h: r.height - parseFloat(cs.borderTopWidth) - parseFloat(cs.borderBottomWidth),
    outerH: r.height,
  };
}

// The region's scrollbars, decided from the grid at the region's full size,
// never from their own presence: one that shrank the region enough for the
// grid to fit would hide, regrow it past fitting and show again, every frame.
// (Near both thresholds at once a board may clip by a scrollbar's width.)
function syncScrollbar(ctx) {
  const el = ctx.boardsEl;
  if (!anyBoardsShown()) {
    el.style.overflowX = el.style.overflowY = "";
    return;
  }
  const { w, h } = regionSize(el);
  const full = boardCell(ctx, 0, w);
  // Under a device px over (a snapped grip's rounding) clips unseen.
  const over = full.gridH - h;
  el.style.overflowX = full.overflowX ? OVERFLOW_SCROLL : OVERFLOW_HIDDEN;
  el.style.overflowY = over >= 1 / full.dpr ? OVERFLOW_SCROLL : OVERFLOW_HIDDEN;
}

// Any board occupying the region (laid-out or maximized; minimized don't count).
function anyBoardsShown() {
  return getLiveWindows().some((wb) => !wb.min);
}

// Repaint the info wall from the selected tourney (prefer REST detail for the
// fuller template/started_at, fall back to the list row). The wall is a
// constant low-opacity backdrop on desktop -- behind boards when present.
// Mobile collapses the region when no boards, so hide it there to avoid a
// stray strip.
function paintWall(ctx, hasBoards = anyBoardsShown()) {
  if (!ctx.boardsWallEl) return;
  ctx.boardsWallEl.hidden = hasBoards && mqMobile.matches;
  // No boards -> region is pure (clipped) art: no scrollbar. Toggled here too
  // (not only in regridBoards) so the idle first paint, which never re-grids,
  // still clips.
  ctx.boardsEl?.classList.toggle("no-boards", !hasBoards);
  // No tourneys at all, or no fastchess to run them: the wall hosts the
  // empty-state CTA, not the footer.
  const empty = ctx.tournaments.length === 0 || fastchessMissing(ctx.tournSettings);
  ctx.boardsWallEl.classList.toggle("is-empty", empty);
  if (empty) {
    ctx.boardsTitleEl.textContent = "";
    renderEmptyWall(ctx);
    return;
  }
  const t = ctx.selDetail && ctx.selDetail.id === ctx.selectedId
    ? ctx.selDetail : selectedTournament(ctx);
  ctx.boardsTitleEl.textContent = t?.name ?? "";
  renderInfoWall(ctx.boardsWallEl, t);
}

// Empty-state CTA on the Boards wall: Arena's shared prose, its "+" fired
// through the ribbon's create verb.
function renderEmptyWall(ctx) {
  const msg = document.createElement("p");
  msg.className = "studio-empty empty-pill";
  msg.append(...emptyStateNodes(ctx.tournSettings, () => ctx.actions?.create()));
  ctx.boardsWallEl.replaceChildren(msg);
}

// Canvas defines the scrollable extent (both axes) of the board grid. Zero
// when there are no laid-out boards so the region reserves nothing (no stray
// scrollbar / blank strip).
function sizeCanvas(ctx, count, cell) {
  if (!ctx.boardsCanvasEl) return;
  if (count <= 0) {
    ctx.boardsCanvasEl.style.width = "0";
    ctx.boardsCanvasEl.style.height = "0";
    return;
  }
  // Width only when the minimum board width overflows the region: otherwise
  // the last column already ends at the region edge, and a rounded canvas
  // could poke past it into a horizontal scrollbar.
  const right = slotRect(Math.min(cell.cols, count) - 1, cell);
  const bottom = slotRect(count - 1, cell);
  ctx.boardsCanvasEl.style.width = cell.overflowX ? `${right.x + right.w}px` : "0";
  ctx.boardsCanvasEl.style.height = `${bottom.y + bottom.h}px`;
}

// A grip release (region px tall) that leaves the strip under the centered
// grid too short for the progress bar (styles.css hides it) snaps the region
// to the grid's height.
function snapToGrid(ctx, px) {
  if (!snapEligible(ctx)) return null;
  // The last move's regrid waits for the next frame: place the strip now.
  regridBoards(ctx);
  return gridSnap(ctx, px);
}

// Desktop with boards and none maximized: the row grip can snap.
function snapEligible(ctx) {
  return !mqMobile.matches && !ctx._maxWb && anyBoardsShown();
}

// snapToGrid's target for a region px tall, off the strip as laid out now.
function gridSnap(ctx, px) {
  const footer = ctx.boardsWallEl?.querySelector(IW_FOOTER_SEL);
  if (!footer || getComputedStyle(footer).visibility !== HIDDEN_VISIBILITY) return null;
  const { gridH } = boardCell(ctx);
  return px > gridH ? gridH : null;
}

// Desktop with laid-out boards: the wall is only the strip below the
// (centered) grid, its footer centered there (hidden when too short); the
// title, in the gap above the grid, hides when that gap would cut it.
function fitWallToStrip(ctx, count, cell) {
  const wall = ctx.boardsWallEl, title = ctx.boardsTitleEl;
  if (!wall) return;
  const inStrip = count > 0 && !mqMobile.matches && !ctx._maxWb;
  wall.style.top = inStrip ? `${cell.gridBottom}px` : "";
  wall.classList.toggle(WALL_STRIP_CLASS, inStrip);
  const cut = inStrip && cell.y0 < title.offsetTop + title.offsetHeight;
  title.style.visibility = cut ? HIDDEN_VISIBILITY : "";
}

// Size a board to fill the visible region, pinned to its top-left. CSS
// stretches it to the exact edges; this keeps WinBox's own size close.
function fillRegion(ctx, wb) {
  wb.resize(ctx.boardsEl.clientWidth, ctx.boardsEl.clientHeight).move(0, 0);
}

// Scroll the region so a (grid-placed) board is in view. Already fully visible
// -> no scroll. Otherwise always anchor the board's TOP to the view top: a
// consistent anchor avoids the top/bottom flip-flop (which made repeated Watch
// clicks jump the region up and down, especially for boards taller than the
// viewport).
function scrollBoardIntoView(ctx, wb) {
  const region = ctx.boardsEl;
  if (!region || wb.min) return;
  const viewTop = region.scrollTop;
  const viewBottom = viewTop + region.clientHeight;
  const fullyVisible = wb.y >= viewTop && wb.y + wb.height <= viewBottom;
  if (fullyVisible) return;
  region.scrollTo({ top: wb.y, behavior: "smooth" });
}

// A maximized board fills the whole region, so any other board that becomes
// visible would open underneath it. Drop the maximized one back to the grid.
function unmaximizeOthers(wb) {
  for (const other of getLiveWindows()) {
    if (other !== wb && other.max) other.restore();
  }
}

// Maximize (option b): grow the Boards split to the full main column, lock
// region scroll, and fill it with this board. The bottom tab row collapses.
function maximizeBoard(ctx, wb) {
  // Before the split is captured: restoring the other reverts it first.
  unmaximizeOthers(wb);
  ctx._maxWb = wb;
  if (!ctx._savedSplit) {
    ctx._savedSplit = { boards: ctx.boardsEl.style.flexGrow, bottom: ctx.bottomEl.style.flexGrow };
  }
  ctx.boardsEl.style.flexGrow = "1";
  ctx.bottomEl.style.flexGrow = "0";
  ctx.boardsEl.style.overflow = "hidden";
  ctx.boardsEl.scrollTop = 0;
  // Split grows on the next layout; fill once the region has its new size.
  requestAnimationFrame(() => { if (ctx.boardsEl && wb.max) fillRegion(ctx, wb); });
}

// revertSplit=false leaves boards 1 / bottom 0 in place so a grip-initiated
// restore keeps the grip under the cursor; the in-flight drag owns the split.
function restoreBoard(ctx, revertSplit = true) {
  ctx._maxWb = null;
  if (ctx._savedSplit) {
    if (revertSplit) {
      ctx.boardsEl.style.flexGrow = ctx._savedSplit.boards;
      ctx.bottomEl.style.flexGrow = ctx._savedSplit.bottom;
    }
    ctx._savedSplit = null;
  }
  ctx.boardsEl.style.overflow = "";
  requestAnimationFrame(() => regridBoards(ctx));
}

// Rebuild the minimize tray from the currently minimized boards. Native
// minimize is hidden via CSS; each minimized board gets a restore chip.
function renderTray(ctx) {
  const tray = ctx.boardsTrayEl;
  if (!tray) return;
  const mins = getLiveWindows().filter((wb) => wb.min);
  tray.replaceChildren();
  for (const wb of mins) {
    // Mini winbox title bar: title restores, the native X closes. Mirror the
    // board's own header color so the chip reads as that minimized window.
    const chip = document.createElement("div");
    chip.className = "studio-tray-chip";
    const header = wb.g?.querySelector(".wb-header");
    if (header) chip.style.setProperty("--chip-bg", getComputedStyle(header).backgroundColor);
    chip.innerHTML = `<span class="studio-tray-chip-title"></span><span class="wb-close"></span>`;
    const [title, closeEl] = chip.children;
    const label = wb._watchOpts?.label || "board";
    title.textContent = title.title = label;
    title.onclick = () => wb.restore();
    closeEl.onclick = () => wb.close();
    // The chip itself is the tab stop and restores on Enter; its X rides along.
    chip.onclick = (ev) => { if (ev.target === chip) wb.restore(); };
    wireSpanButton(chip, `Restore ${label}`);
    wireSpanButton(closeEl, `Close ${label}`);
    tray.appendChild(chip);
  }
  tray.hidden = mins.length === 0;
  syncRovingTabStop(tray, CHIP_SEL, [CHIP_CLOSE_SEL]);
}

// pending: boards about to be laid out, counted in the grid's centering.
function studioSlotRect(ctx, i, pending = 0) {
  return slotRect(i, boardCell(ctx, pending));
}

// Sync every watch control's state to the open boards. Called when a board
// closes (X) so the spawning row stops showing as live.
function refreshWatchButtons(ctx) {
  refreshWatchControls(ctx.enginesPaneEl, ctx.gamesPaneEl);
}

// Min/restore both reflow the grid (reverting the split if this was the
// maximized board), repaint the tray, and persist the open-board set.
// WinBox renders its title controls as bare spans -- no role, no tab stop, no
// Enter/Space. Promote them so the focused board's buttons are reachable once
// Tab steps into it.
function wireBoardControls(wb) {
  for (const [sel, label] of BOARD_CONTROLS) {
    wireSpanButton(wb.g?.querySelector(sel), label);
  }
}

const BOARD_CONTROL_SELS = BOARD_CONTROLS.map(([sel]) => sel);

const setCurrentBoard = (ctx, board) =>
  roveTabStop(ctx.boardsEl, BOARD_SEL, board, BOARD_CONTROL_SELS);

function wireBoardHooks(ctx, wb) {
  wireBoardControls(wb);
  // No tray change on maximize, so persist without the renderTray repaint.
  wb.onmaximize = () => { maximizeBoard(ctx, wb); saveBoards(ctx); };
  const repaint = () => { renderTray(ctx); saveBoards(ctx); };
  // Minimizing a maximized board stashes the intent (WinBox clears wb.max) and
  // reverts the split; the chip then restores it straight back to maximized.
  wb.onminimize = () => {
    if (wb === ctx._maxWb) { wb._wasMax = true; restoreBoard(ctx); } else regridBoards(ctx);
    repaint();
  };
  wb.onrestore = () => {
    if (wb._wasMax) { wb._wasMax = false; remaximize(wb); }
    else if (wb === ctx._maxWb) restoreBoard(ctx, !ctx._restoreViaGrip);
    else {
      unmaximizeOthers(wb);
      regridBoards(ctx);
      // A snap minimizing suspended resumes here: the window may have
      // resized meanwhile, and a restore doesn't resize the region.
      keepSnapped(ctx);
    }
    repaint();
  };
}

// Maximize a board out of band: from onrestore, a synchronous maximize() is
// undone by WinBox restore()'s own re-check of this.max; on reload, later board
// opens would steal focus. The microtask (pre-paint, so no grid flash) sidesteps
// both. focus() raises it to the foreground.
function remaximize(wb) {
  queueMicrotask(() => { if (wb.g) wb.maximize().focus(); });
}

// Next laid-out slot.
function nextSlotRect(ctx) {
  return studioSlotRect(ctx, laidOutCount(), 1);
}

// Shared post-open: wire hooks, re-grid, repaint tray, persist.
function placeBoard(ctx, res) {
  if (res?.wb && !res.alreadyOpen) wireBoardHooks(ctx, res.wb);
  if (res?.wb && !res.wb.min) unmaximizeOthers(res.wb);
  regridBoards(ctx);
  adoptSnap(ctx);
  renderTray(ctx);
  // Overlay state for a freshly opened idle board -- next event is too late.
  if (ctx.live) syncWaitingOverlays(ctx.live);
  saveBoards(ctx);
  return res;
}

// Open a live board into the next slot. initialRect avoids a flash at
// WinBox's default size. flash=true is the amber attention flash, wanted only
// for a genuine Watch click -- restore passes false (silent reopen).
function openBoard(ctx, openOpts, min, flash = true) {
  return placeBoard(ctx, openLiveGameWindow({
    ...openOpts, tournamentId: ctx.liveTid,
    root: ctx.boardsEl, variantClass: STUDIO_BOARD_CLASS,
    boardStyle: ctx.boardStyleCached, top: 0, left: 0, right: 0, min, flash,
    initialRect: nextSlotRect(ctx),
  }));
}

// Reopen a finished game as a frozen board (rehydrated from PGN), like Arena.
// Re-seed resolvedGames so a later snapshot keeps `resolved` (otherwise the
// freshly-rebuilt live store loses it and the next reload drops the board).
function openFrozenBoard(ctx, b, flash = true) {
  if (b.gameId && ctx.live) ctx.live.resolvedGames.set(b.gameId, b.resolved);
  return placeBoard(ctx, openFrozenGameWindow({
    proxyId: b.proxyId, gameId: b.gameId, label: b.label, engineName: b.engineName,
    tournamentId: ctx.liveTid,
    gameN: b.resolved.gameN, result: b.resolved.result, termination: b.resolved.termination,
    root: ctx.boardsEl, variantClass: STUDIO_BOARD_CLASS,
    boardStyle: ctx.boardStyleCached, top: 0, left: 0, right: 0, min: !!b.min, flash,
    initialRect: nextSlotRect(ctx),
  }));
}

function studioWatch(ctx, openOpts) {
  const res = openBoard(ctx, openOpts, false);
  if (res?.wb) scrollBoardIntoView(ctx, res.wb);
  refreshWatchButtons(ctx);
}

// ---- Board persistence ---------------------------------------------------
// Persist the open boards per running tourney so a reload restores them
// (like Arena). Geometry isn't saved -- boards are grid-placed by order.

// A board's snapshot carries `resolved` (gameN/result/termination) once its
// game has reconciled, so a reload can rehydrate it as a frozen board.
function snapshotBoards(ctx) {
  return getLiveWindows().filter((wb) => wb._watchOpts).map((wb) => {
    const gameId = wb._watchOpts.gameId ?? null;
    const resolved = gameId ? ctx.live?.resolvedGames.get(gameId) : null;
    return {
      proxyId: wb._watchOpts.proxyId, gameId,
      label: wb._watchOpts.label, engineName: wb._watchOpts.engineName,
      min: !!wb.min, max: !!(wb.max || wb._wasMax),
      ...(resolved ? { resolved } : {}),
    };
  });
}

// No-op while liveTid is null (teardown) so closing boards on stop/switch
// doesn't wipe the saved set.
function saveBoards(ctx) {
  if (!ctx.liveTid) return;
  saveJson(STORAGE_KEY.STUDIO_BOARDS_PREFIX + ctx.liveTid, snapshotBoards(ctx));
}

// Reopen saved boards: resolved ones as frozen (from PGN), the rest live
// (runs only while the tourney is running); drop exited engines. Resolves once
// every reopened board is fully drawn, so the caller can gate a reveal.
function restoreBoards(ctx) {
  const saved = loadJson(STORAGE_KEY.STUDIO_BOARDS_PREFIX + ctx.liveTid);
  if (!Array.isArray(saved)) return Promise.resolve();
  const opened = [];
  for (const b of saved) {
    let res;
    // Resolved before the save, or (per the backfill) while away.
    const resolved = b.resolved ?? (b.gameId ? ctx.live.resolvedGames.get(b.gameId) : null);
    if (resolved) {
      res = openFrozenBoard(ctx, { ...b, resolved }, false);
    } else {
      // Game boards always reattach: the server replays a game that ended
      // while away (final board + result). An exited engine has nothing.
      const reattach = b.gameId || ctx.live.activeProxies.has(b.proxyId);
      if (reattach) res = openBoard(ctx, { proxyId: b.proxyId, gameId: b.gameId, label: b.label, engineName: b.engineName }, !!b.min, false);
    }
    if (res?.wb && b.max) {
      // Trayed-while-maximized: chip restores to max. Visible: maximize now.
      if (b.min) res.wb._wasMax = true; else remaximize(res.wb);
    }
    if (res?.wb?._ready) opened.push(res.wb._ready);
  }
  refreshWatchButtons(ctx);
  return Promise.all(opened);
}

// Restore each bottom group's active tab and persist changes.
function wireTabPersistence(ctx) {
  const groups = [
    [ctx.leftTabsEl, STORAGE_KEY.STUDIO_TAB_LEFT, STUDIO_TAB_DEFAULT_LEFT],
    [ctx.rightTabsEl, STORAGE_KEY.STUDIO_TAB_RIGHT, STUDIO_TAB_DEFAULT_RIGHT],
  ];
  for (const [el, key, def] of groups) {
    if (!el) continue;
    setStartTab(el, loadRaw(key) || def);
    el.addEventListener("wa-tab-show", (ev) => {
      if (ev.detail?.name) saveRaw(key, ev.detail.name);
    });
  }
}

const FOLDED_CLASS = "folded";
const FOLDED_ICON = "plus";
const UNFOLDED_ICON = "minus";

// Phone landscape: the +/- button folds the Playing | Engines panel down to
// its tabs (CSS shows the button and applies the fold only there).
function wireLeftTabsFold(ctx) {
  const group = ctx.leftTabsEl;
  const btn = group?.querySelector(".studio-fold");
  if (!btn) return;
  const apply = (folded) => {
    group.classList.toggle(FOLDED_CLASS, folded);
    btn.setAttribute("aria-expanded", String(!folded));
    btn.querySelector("wa-icon").setAttribute("name", folded ? FOLDED_ICON : UNFOLDED_ICON);
  };
  apply(loadJson(STORAGE_KEY.STUDIO_LEFT_FOLDED) === true);
  btn.addEventListener("click", () => {
    const folded = !group.classList.contains(FOLDED_CLASS);
    saveJson(STORAGE_KEY.STUDIO_LEFT_FOLDED, folded);
    apply(folded);
  });
}

const ENGINES_SORT_TITLE = {
  [SORT_DIR.NONE]: "Engines (double-click to sort A-Z)",
  [SORT_DIR.ASC]: "Engines, sorted A-Z (double-click to sort Z-A)",
  [SORT_DIR.DESC]: "Engines, sorted Z-A (double-click to clear sort)",
};

// Double-click the Engines tab to cycle name sort: none -> A-Z -> Z-A -> none.
// State is shown via a small caret icon next to the tab label (and its tooltip).
function wireEnginesSort(ctx) {
  const tab = ctx.container.querySelector('wa-tab[panel="engines"]');
  if (!tab) return;
  const apply = () => {
    tab.title = ENGINES_SORT_TITLE[ctx.enginesSort];
    tab.setAttribute("aria-sort",
      ctx.enginesSort === SORT_DIR.ASC ? "ascending" : ctx.enginesSort === SORT_DIR.DESC ? "descending" : "none");
    tab.querySelector(`.${ARROW_CLASS}`)?.remove();
    if (ctx.enginesSort === SORT_DIR.NONE) return;
    const arrow = document.createElement("wa-icon");
    arrow.className = ARROW_CLASS;
    arrow.setAttribute("name", ctx.enginesSort === SORT_DIR.ASC ? ARROW_ASC : ARROW_DESC);
    tab.append(arrow);
  };
  apply();
  tab.addEventListener("dblclick", () => {
    ctx.enginesSort = nextDir(ctx.enginesSort, SORT_DIR.ASC);
    saveRaw(STORAGE_KEY.STUDIO_ENGINES_SORT, ctx.enginesSort);
    apply();
    renderEnginesPane(ctx);
  });
}

// Ctrl/Cmd+A inside a bottom tab-group selects just the active tab's
// contents (the visible panel); Ctrl+C then copies it with each row on one
// line (flex rows otherwise split across lines).
function wireTabClipboard(ctx) {
  for (const group of ctx.container.querySelectorAll(".studio-tabs")) {
    markSelectable(group, { rows: "li", target: () => group.querySelector("wa-tab-panel[active]") });
  }
}

// Landing on a board mirrors a Watch click: scroll it into the region, flash
// it. Both the arrow and the focus path call this -- re-adding the flash class
// mid-animation is a no-op, and the scroll self-skips when already visible.
function landOnBoard(ctx, board) {
  const wb = getLiveWindows().find((w) => w.g === board);
  if (!wb) return;
  scrollBoardIntoView(ctx, wb);
  flashWindow(wb);
}

// Arrows walk the board grid -- Left/Right by a cell, Up/Down by a row. The
// boards carry no focus ring, so every landing is announced by the flash.
function wireBoardKeyboard(ctx) {
  if (!ctx.boardsEl) return;
  // Tab lands straight on whichever board holds the roving stop, never going
  // through select(), so the landing feedback hangs off focus as well.
  // :focus-visible keeps a mouse click on a board silent.
  ctx.boardsEl.addEventListener("focusin", (ev) => {
    const board = ev.target.closest?.(BOARD_SEL);
    if (!board) return;
    // Focus reaching a title button counts as visiting that board, so the
    // stop follows; only landing on the board itself is worth announcing.
    setCurrentBoard(ctx, board);
    if (ev.target === board && board.matches(":focus-visible")) landOnBoard(ctx, board);
  });
  wireArrowKeyNav(ctx.boardsEl, {
    rows: BOARD_SEL,
    selected: BOARD_CURRENT_SEL,
    cols: () => boardCell(ctx).cols,
    // Boards are absolutely placed; landOnBoard scrolls the region by the
    // WinBox geometry instead, so the generic row scroller would double up.
    scroll: () => {},
    select: (board) => {
      setCurrentBoard(ctx, board);
      board.focus({ preventScroll: true });
      landOnBoard(ctx, board);
    },
    // No wrap at the grid edge -- re-flash the current board so a blocked
    // move still reads as "still here" rather than as a dead key.
    onEdge: (board) => landOnBoard(ctx, board),
  });
  wireTrayKeyboard(ctx);
}

// The tray is a single row of chips: cols = chip count, so Up/Down land
// outside the row and only Left/Right step.
function wireTrayKeyboard(ctx) {
  const tray = ctx.boardsTrayEl;
  if (!tray) return;
  wireArrowKeyNav(tray, {
    rows: CHIP_SEL,
    selected: CHIP_CURRENT_SEL,
    cols: () => tray.querySelectorAll(CHIP_SEL).length,
    // The tray scrolls horizontally, an axis the default row scroller does not
    // look at -- and focus() here is preventScroll, so nothing else would bring
    // an off-screen chip in.
    scroll: (chip) => chip.scrollIntoView({ block: "nearest", inline: "nearest" }),
    select: (chip) => {
      roveTabStop(tray, CHIP_SEL, chip, [CHIP_CLOSE_SEL]);
      chip.focus({ preventScroll: true });
    },
  });
}

function wireSplitters(ctx) {
  restoreSplit(STORAGE_KEY.STUDIO_SPLIT_ROW, ctx.boardsEl, ctx.bottomEl);
  restoreSplit(STORAGE_KEY.STUDIO_SPLIT_COL, ctx.bottomLeftEl, ctx.bottomRightEl);
  // Grabbing the grip while a board is maximized un-maximizes it, but keeps
  // boards 1 / bottom 0 so the grip stays under the cursor; the drag then
  // owns the new split. Capture phase: run before the splitter's own handler.
  ctx.gripRowEl.addEventListener("pointerdown", () => {
    const maxed = getLiveWindows().find((wb) => wb.max);
    if (!maxed) return;
    ctx._restoreViaGrip = true;
    maxed.restore();
    ctx._restoreViaGrip = false;
  }, true);
  attachSplitter(ctx.gripRowEl, ctx.boardsEl, ctx.bottomEl, AXIS.Y, STORAGE_KEY.STUDIO_SPLIT_ROW,
    (px) => releaseRowGrip(ctx, px));
  // After the splitter's handler (now dragging): preview before the first move.
  ctx.gripRowEl.addEventListener("pointerdown", () => previewSnap(ctx));
  attachSplitter(ctx.gripColEl, ctx.bottomLeftEl, ctx.bottomRightEl, AXIS.X, STORAGE_KEY.STUDIO_SPLIT_COL);
}

// Thin shell: render the static frame, collect refs into ctx, wire the
// resizers, announce the ribbon. Region behavior lands in later steps.
export function mountTournamentStudio({ container, api, events, log }) {
  container.innerHTML = STUDIO_HTML;
  const q = (sel) => container.querySelector(sel);
  const ctx = {
    api, events, log, container,
    panel: q(".studio-panel"),
    ribbonEl: q(".studio-ribbon"),
    mainEl: q(".studio-main"),
    boardsEl: q(".studio-boards"),
    boardsCanvasEl: q(".studio-boards-canvas"),
    boardsWallEl: q(".studio-boards-wall"),
    boardsTitleEl: q(".studio-boards-title"),
    boardsTrayEl: q(".studio-boards-tray"),
    bottomEl: q(".studio-bottom"),
    bottomLeftEl: q(".studio-bottom-left"),
    leftTabsEl: q(".studio-bottom-left .studio-tabs"),
    rightTabsEl: q(".studio-bottom-right .studio-tabs"),
    bottomRightEl: q(".studio-bottom-right"),
    gripRowEl: q(".studio-grip-row"),
    gripColEl: q(".studio-grip-col"),
    tourneysPaneEl: q(".studio-pane-tourneys"),
    enginesPaneEl: q(".studio-pane-engines"),
    gamesPaneEl: q(".studio-pane-livegames"),
    standingsPaneEl: q(".studio-pane-standings"),
    h2hPaneEl: q(".studio-pane-h2h"),
    historyPaneEl: q(".studio-pane-history"),
    logPaneEl: q(".studio-pane-log"),
    // Tourneys data + selection (selection restored from last session).
    tournaments: [], activeId: null, listGen: 0, listLoad: null,
    selectedId: loadRaw(STORAGE_KEY.STUDIO_SELECTED_ID),
    enginesSort: loadSortDir(STORAGE_KEY.STUDIO_ENGINES_SORT),
    // data-table.js instances set by build{Tourney,History}Table.
    tourneyTable: null, historyTable: null,
    // Live runner store for the running tourney (null unless it's selected).
    live: null, liveTid: null, liveUnsub: null, liveGen: 0, _panesPending: false,
    // Resolves when a running tourney's boards finish restoring (gates reveal).
    boardsRestored: null,
    // Resolves when the listed rows' end times are in (applyEndTimes; gates reveal).
    endTimesReady: null,
    // Row count of the grid the row grip is snapped to (setSnapRows).
    _snapRows: null,
    // Boards opened since there were none, the row grip not released since.
    _fromNoBoards: true,
    // Standings/Event Log bound to the selected tourney (any).
    selDetail: null, selEvents: [], selGen: 0, selLoadedId: null,
    // Selection-change fetch in flight: dims the selDetail-fed panes after a
    // short delay. Background refreshes of a live tourney never set this --
    // valid rows are on screen and blinking them every few seconds is worse
    // than a stale number for 400ms.
    selPending: false, selPendingTimer: null,
    // Board style for live boards (fetched once, like the workspace).
    boardStyleCached: null, boardStyleReady: null,
    // Ribbon verbs (shared with Arena) + tournament settings for New/Edit.
    tournSettings: null, ribbonBtns: null, actions: null,
  };
  // Each tab group owns one look, shared by its tabs' menus (the fill and
  // text color are on the group).
  ctx.leftLook = createPanelLook(ctx.leftTabsEl, {
    fadeKey: STORAGE_KEY.STUDIO_LEFT_FADE, inkKey: STORAGE_KEY.STUDIO_LEFT_INK,
  });
  ctx.rightLook = createPanelLook(ctx.rightTabsEl, {
    fadeKey: STORAGE_KEY.STUDIO_RIGHT_FADE, inkKey: STORAGE_KEY.STUDIO_RIGHT_INK,
  });
  // Standings pane reuses the shared resizable-column table; log pane is a
  // plain list the shared renderer fills.
  ctx.standingsBodyEl = makeStandingsBody({ look: ctx.rightLook });
  ctx.standingsPaneEl?.appendChild(ctx.standingsBodyEl);
  // H2H body (build once, resizable columns wired); fill shares standings' cadence.
  ctx.h2hBodyEl = makeH2HBody({ look: ctx.rightLook });
  ctx.h2hPaneEl?.appendChild(ctx.h2hBodyEl);
  ctx.logListEl = document.createElement("ul");
  ctx.logListEl.className = "wb-eventlog-list";
  ctx.logPaneEl?.appendChild(ctx.logListEl);
  // Its own region: the tab group (a custom element) never takes focus, so a
  // click on a log line leaves Ctrl+A with no enclosing focused region.
  markSelectable(ctx.logListEl, { rows: "li" });
  ctx.ms = createMultiSelect({
    getRows: () => (ctx.tourneyTable ? ctx.tourneyTable.tbody.querySelectorAll(TOURNEY_ROW_SEL) : []),
    getAnchorId: () => ctx.selectedId,
    selectOne: (id) => studioSelectRow(ctx, id),
    onChange: () => syncRibbon(ctx),
  });
  ctx.refreshStandings = debounce(() => {
    if (!ctx.liveTid) return;
    ctx.api("GET", `${TOURNAMENTS_ENDPOINT}/${ctx.liveTid}`)
      .then((d) => { if (ctx.liveTid) { ctx.selDetail = d; renderStandingsPane(ctx); paintWall(ctx); } })
      .catch(() => {});
  }, STANDINGS_REFRESH_DEBOUNCE_MS);
  buildTourneyTable(ctx);
  buildHistoryTable(ctx);
  wireSplitters(ctx);
  wireBoardKeyboard(ctx);
  wireTabPersistence(ctx);
  wireTabClipboard(ctx);
  wireEnginesSort(ctx);
  wireLeftTabsFold(ctx);
  wireRibbonActions(ctx);
  // Before overflow attaches, so its first fit check counts the wallpaper button.
  // Spans boards and bottom panes; the boards area (background and board
  // windows) opens the menu, the panes' right-clicks are theirs.
  ctx.wallpaper = mountWallpaper({
    ribbonEls: [ctx.ribbonEl], regionEl: ctx.mainEl,
    isBare: (t) => ctx.boardsEl.contains(t), api: ctx.api, log: ctx.log,
  });
  // Right-click look controls for the tabs without a Columns menu.
  // The group is a shadow host, so its panes take the Menu key's focus.
  ctx.leftMenuOff = attachPanelMenu(ctx.leftTabsEl, {
    look: ctx.leftLook, hosts: [...ctx.leftTabsEl.querySelectorAll(STUDIO_PANE_SEL)],
  });
  ctx.logMenuOff = attachPanelMenu(ctx.logPaneEl, {
    look: ctx.rightLook,
    actions: [{ label: COPY_LABEL, run: () => copyToClipboard(eventLogText(logEvents(ctx)), EVENT_LOG_COPY_WHAT) }],
  });
  ctx.ribbonOverflow = attachRibbonOverflow(ctx.ribbonEl);
  announceRibbon(ctx.ribbonEl);

  ctx.boardStyleReady = ctx.api("GET", SETTINGS_ENDPOINT)
    .then((s) => { ctx.boardStyleCached = s?.board_style || null; })
    .catch(() => {});
  // Repaint only when fastchess turns missing or present: a repaint before the
  // first list load would flash the no-tournaments CTA.
  ctx.offSettings = watchTournamentSettings(ctx, (s) => {
    const flipped = fastchessMissing(s) !== fastchessMissing(ctx.tournSettings);
    ctx.tournSettings = s;
    if (flipped) { paintWall(ctx); syncRibbon(ctx); }
  });

  // Re-grid boards when one closes or the viewport changes; closing also
  // resets the spawning watch button. If the closed board was the maximized
  // one, revert the split (onclose doesn't fire onrestore).
  ctx.onBoardClosed = () => {
    if (ctx._savedSplit && !getLiveWindows().some((wb) => wb.max)) restoreBoard(ctx);
    else regridBoards(ctx);
    renderTray(ctx);
    refreshWatchButtons(ctx);
    saveBoards(ctx);
  };
  // Once per frame, so a grip drag recenters the grid live.
  ctx.onBoardResize = rafCoalesce(() => { keepSnapped(ctx); regridBoards(ctx); });
  // Re-pin/re-grid immediately when the mobile breakpoint flips (cols and
  // board-area height change between desktop and mobile).
  ctx.onMqMobile = () => regridBoards(ctx);
  window.addEventListener(APP_EVT.LIVEGAME_CLOSED, ctx.onBoardClosed);
  ctx.onBoardResolved = (e) => {
    if (!ctx.live) return;
    ctx.live.resolvedGames.set(e.detail.pairId, e.detail.resolved);
    saveBoards(ctx);
  };
  window.addEventListener(APP_EVT.LIVEGAME_RESOLVED, ctx.onBoardResolved);
  // The region, not the window: a grip drag resizes it too (the grid recenters).
  ctx.boardsResizeObs = new ResizeObserver(ctx.onBoardResize);
  ctx.boardsResizeObs.observe(ctx.boardsEl);
  // The window's resize event precedes the frame's rAF (the observer follows
  // it), so a snapped grip tracks the window with no frame of lag.
  window.addEventListener(EVENT_RESIZE, ctx.onBoardResize);
  mqMobile.addEventListener("change", ctx.onMqMobile);

  // Reload the list on any tournament event (coalesced); initial load now.
  ctx.scheduleRenderTourneys = rafCoalesce(() => renderTourneys(ctx));
  ctx.reload = debounce(() => studioLoadList(ctx, { deferRender: true }), LIST_RELOAD_DEBOUNCE_MS);
  ctx.offEvents = ctx.events.on((evt) => { toastRunnerCrash(ctx, evt); ctx.reload(); });
  window.addEventListener(APP_EVT.TOURNAMENTS_ROOT_CHANGED, ctx.reload);

  // `ready` gates the router's reveal until built: first list load and its
  // end times, then restored boards drawn (boardsRestored), then a flushed
  // frame. Raced against a timeout so a stuck fetch can't hide the UI forever.
  const built = studioLoadList(ctx)
    .then(() => ctx.endTimesReady)
    .then(() => ctx.boardsRestored)
    .catch(() => {})
    .then(() => restoreSnap(ctx))
    .then(() => new Promise((r) => requestAnimationFrame(() => r())));
  const ready = Promise.race([
    built,
    new Promise((r) => setTimeout(r, READY_TIMEOUT_MS)),
  ]);

  return { ready, unmount: () => unmountStudio(ctx) };
}

function unmountStudio(ctx) {
  ctx.offEvents?.();
  ctx.scheduleRenderTourneys?.cancel();
  window.removeEventListener(APP_EVT.TOURNAMENTS_ROOT_CHANGED, ctx.reload);
  ctx.offSettings?.();
  // Kill the pending-dim timer before the panes go away, so a late fire
  // can't touch detached nodes.
  setSelPending(ctx, false);
  // Remove the board-closed listener before stopLive's closeAllLiveGames so
  // teardown doesn't re-save (and wipe) the board set.
  window.removeEventListener(APP_EVT.LIVEGAME_CLOSED, ctx.onBoardClosed);
  window.removeEventListener(APP_EVT.LIVEGAME_RESOLVED, ctx.onBoardResolved);
  ctx.boardsResizeObs?.disconnect();
  window.removeEventListener(EVENT_RESIZE, ctx.onBoardResize);
  ctx.onBoardResize?.cancel();
  mqMobile.removeEventListener("change", ctx.onMqMobile);
  ctx.wallpaper?.unmount();
  ctx.leftMenuOff?.();
  ctx.logMenuOff?.();
  ctx.leftLook?.destroy();
  ctx.rightLook?.destroy();
  ctx.leftMenuOff = ctx.logMenuOff = ctx.leftLook = ctx.rightLook = null;
  // stopLive unsubscribes, nulls liveTid (so a pending standings refresh
  // no-ops), and closes the boards.
  stopLive(ctx);
  announceRibbon(null);
  ctx.ribbonOverflow?.detach();
  ctx.panel.remove();
  ctx.panel = ctx.ribbonEl = null;
  ctx.mainEl = ctx.boardsEl = ctx.boardsCanvasEl = ctx.boardsWallEl = ctx.boardsTitleEl = ctx.boardsTrayEl = ctx.bottomEl = ctx.bottomLeftEl = ctx.leftTabsEl = ctx.bottomRightEl = ctx.rightTabsEl = null;
  ctx.gripRowEl = ctx.gripColEl = ctx.tourneysPaneEl = ctx.tourneyTable = ctx.boardsResizeObs = null;
  ctx.enginesPaneEl = ctx.gamesPaneEl = null;
  ctx.standingsPaneEl = ctx.standingsBodyEl = ctx.h2hPaneEl = ctx.h2hBodyEl = ctx.historyPaneEl = ctx.historyTable = ctx.logPaneEl = ctx.logListEl = null;
  ctx.ribbonBtns = ctx.actions = null;
}
