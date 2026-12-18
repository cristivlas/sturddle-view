// GameView: board + clocks + move list + engine info, scoped to a gameId.
// Used by the Play perspective (play and view modes).

import { mountBoard } from "./board.js";
import { copyToClipboard } from "./dialogs.js";
import {
  DOCK_DROP_ELIGIBLE_CLASS,
  DOCK_EMPTY_CLASS,
  DOCK_GRIP_CLASS,
  dockSlotCount,
  gridGapPx,
  isMobileLayout,
  updateDockBounds,
} from "./play-dock-windows.js";
import { PLAYER_NAME_DEFAULT } from "./settings-dialog.js";
import { APP_EVT } from "./app-events.js";
import { KIND } from "./game-events.js";
import { BEST_RANK, RESULT, SIDE, SIDE_LABEL, FEN_STM, fenSide, firstSanMove, stmSide, uciSquares } from "./chess-consts.js";
import {
  endOnGripLeave, fmtClock, fmtCount, fmtMoveNo, fmtScore, markSelectable, rafCoalesce, SCROLL_EDGE_FUZZ_PX,
} from "./wb-utils.js";
import { STORAGE_KEY } from "./storage-keys.js";
import { ELLIPSIS, MIDDOT_SEP } from "./text-utils.js";
import { EVAL_GAUGE_HTML, setEvalGauge, setEvalGaugeFlipped } from "./eval-gauge.js";
import { loadRaw, saveRaw } from "./storage.js";
import { attachFrostMenu } from "./frost.js";

const INITIAL_FEN = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1";
// The `analyze` tool's alias for the initial position (a preview's FEN).
const STARTPOS_ALIAS = "startpos";

// Clock-row name cap: largest value that fits beside the clock on the
// narrowest desktop board (~400px at the 800px viewport breakpoint).
const MAX_CLOCK_NAME_DESKTOP = 48;
const MAX_CLOCK_NAME_MOBILE = 24;

// 50-move-rule warning: highlight the halfmove clock at/after this many plies.
const HALFMOVE_WARN_PLIES = 40;

// Board/rail sizing. Lengths in px unless suffixed _REM (multiplied by the
// root font-size at use so they honor the user's browser font preference).
const DEFAULT_MAIN_PAD_BOTTOM_PX = 16;
const BOTTOM_MARGIN_EXTRA_PX = 24;
const DEFAULT_SIDE_PAD_PX = 32;
const DEFAULT_ROOT_FONT_PX = 16;
const MIN_BOARD_REM = 20;     // 320px @ default fs
const RAIL_MIN_REM = 11.25;   // 180px @ default fs
const RAIL_MAX_REM = 20;      // 320px @ default fs
const MIN_AVAIL_REM = 10;
const RAIL_EDGE_GAP_REM = 1; // viewport-edge breathing room beside the rail
const RAIL_WIDTH_FRACTION = 0.18;
const DEFAULT_LEFT_RAIL_EMPTY_RATIO = 0.4;
const DOCK_GLIDE_CLASS = "dock-glide";
const DOCK_SIZED_CLASS = "dock-sized";
// Panels frosted over the wallpaper (styles.css); each gets the frost menu.
const FROSTED_SEL = ".game-view-meta, .game-view-engine, .game-view-moves";
const REDUCED_MOTION_QUERY = "(prefers-reduced-motion: reduce)";
const EVENT_POINTERDOWN = "pointerdown";
const EVENT_POINTERMOVE = "pointermove";
const EVENT_POINTERUP = "pointerup";
const EVENT_POINTERCANCEL = "pointercancel";
const EVENT_CLICK = "click";
const EVENT_RESIZE = "resize";
const EVENT_SCROLL = "scroll";
const EVENT_VISIBILITYCHANGE = "visibilitychange";
const EVENT_FOCUS = "focus";
const EVENT_BLUR = "blur";

// Held pointer = drag in progress: a glide would freeze it and eat its drop.
let pointerHeld = false;
let pointerDowns = 0;
// View whose dock change waits for the drag to end (glideIfDockChanged).
let deferredGlideCtx = null;
window.addEventListener(EVENT_POINTERDOWN, () => { pointerHeld = true; pointerDowns++; }, true);
function releasePointer() {
  pointerHeld = false;
  deferredGlideCtx?.scheduleRecompute();
  deferredGlideCtx = null;
}
for (const type of [EVENT_POINTERUP, EVENT_POINTERCANCEL]) window.addEventListener(type, releasePointer, true);
// A press that loses the window may never see its pointerup. Not capture:
// element blurs would reach it then.
window.addEventListener(EVENT_BLUR, releasePointer);

// Viewport >= this caps the rail at its natural width (raw px on purpose:
// a rem-derived threshold would slide the rail as font-size grows).
const RAIL_NATURAL_CAP_VIEWPORT_PX = 1500;
// Floor for the moves list when the rail-dock grip is dragged up.
const MIN_MOVES_REM = 6;
// Room the rail band gives each stacked window: its header plus a few rows.
const RAIL_SLOT_MIN_REM = 5;
const RAIL_GRIP_SEL_CLASS = "play-rail-grip";
// Hides a section that has nothing to show (display: none in styles.css).
const IS_EMPTY_CLASS = "is-empty";

// Keeps a scroller's spot across a hide/show: Chromium drops the scroll offset
// of a display: none element, and a scroll set while hidden does nothing. On
// show it restores the last spot, or runs the scroll deferred while hidden. A
// kept spot it can't reach yet (not laid out to size) waits for a resize.
// Returns { run(scroll), top, destroy }: top is its spot (the last shown one
// while hidden; null while a deferred scroll waits), set to keep one.
function retainScroll(el) {
  const visible = () => el.getClientRects().length > 0;
  let shown = visible();
  let saved = el.scrollTop;
  let deferred = null;
  let wanted = null;
  const onScroll = () => { if (visible()) saved = el.scrollTop; };
  el.addEventListener(EVENT_SCROLL, onScroll);
  const scrollTo = (v) => {
    el.scrollTop = v;
    wanted = el.scrollTop < v - SCROLL_EDGE_FUZZ_PX ? v : null;
  };
  const ro = new ResizeObserver(() => {
    const now = visible();
    if (now && !shown) {
      if (deferred) deferred();
      else scrollTo(wanted ?? saved);
      deferred = null;
    } else if (now && wanted != null) {
      scrollTo(wanted);
    }
    shown = now;
  });
  ro.observe(el);
  return {
    run(scroll) {
      wanted = null;
      if (visible()) scroll();
      else deferred = scroll;
    },
    get top() {
      if (wanted != null) return wanted;
      if (visible()) return el.scrollTop;
      return deferred ? null : saved;
    },
    set top(v) {
      deferred = null;
      if (visible()) scrollTo(v);
      else saved = v;
    },
    destroy() {
      ro.disconnect();
      el.removeEventListener(EVENT_SCROLL, onScroll);
    },
  };
}

// What the move list last showed and its spot, kept across a remount (a trip
// to another tab): a render showing the same keeps the spot.
const lastMoveList = { key: null, top: 0 };
const moveListKey = (sanList, currentIdx) => `${currentIdx}|${sanList.join(" ")}`;

function renderMoveList(el, sanList, {
  currentIdx = null,   // highlighted ply, or null = last (play mode)
  onMoveClick = null,  // (plyIndex) => void; makes cells clickable (view goto)
  forkInfo = null,     // Map<plyIdx, {childCount, isOwnForkPly}> for fork glyphs
  onForkClick = null,  // (plyIdx) => void; glyph-only click re-shows a banner
  boardEl = null,      // mobile: scrolled into view instead of the cursor row
  scroller = null,     // retainScroll(el): defers the auto-scroll while hidden
  top = null,          // scrollTop to keep instead of the auto-scroll
} = {}) {
  el.innerHTML = "";
  const lastIdx = sanList.length - 1;
  const highlightIdx = currentIdx == null ? lastIdx : currentIdx;
  let highlightedRow = null;
  const makeCell = (san, plyIdx) => {
    const cell = document.createElement("span");
    cell.className = "move-cell";
    if (!san) return cell;
    cell.textContent = san;
    if (onMoveClick) {
      cell.classList.add("clickable");
      cell.addEventListener(EVENT_CLICK, () => onMoveClick(plyIdx));
    }
    const info = forkInfo ? forkInfo.get(plyIdx) : null;
    const childCount = info?.childCount ?? 0;
    const isOwnForkPly = !!info?.isOwnForkPly;
    if (childCount > 0 || isOwnForkPly) {
      cell.classList.add("has-fork");
      const glyph = document.createElement("wa-icon");
      glyph.setAttribute("name", "code-fork");
      glyph.className = "fork-glyph";
      // Tooltip: children-here wins when present; otherwise show the
      // child-side "forked from parent" label.
      glyph.title = childCount > 0
        ? (childCount === 1
            ? "1 variation from this position"
            : `${childCount} variations from this position`)
        : "Forked from parent here";
      if (onForkClick) {
        glyph.classList.add("clickable");
        glyph.addEventListener(EVENT_CLICK, (e) => {
          e.stopPropagation();
          onForkClick(plyIdx);
        });
      }
      cell.append(" ", glyph);
      if (childCount > 1) {
        const cnt = document.createElement("span");
        cnt.className = "fork-count";
        cnt.textContent = String(childCount);
        cell.append(cnt);
      }
    }
    return cell;
  };
  for (let i = 0; i < sanList.length; i += 2) {
    const row = document.createElement("div");
    row.className = "move-row";

    const num = document.createElement("span");
    num.className = "move-num";
    num.textContent = fmtMoveNo(i, true);
    row.append(num);

    const white = makeCell(sanList[i], i);
    if (i === highlightIdx) {
      white.classList.add("is-current");
      highlightedRow = row;
    }
    row.append(white);

    const black = makeCell(sanList[i + 1], i + 1);
    if (i + 1 === highlightIdx) {
      black.classList.add("is-current");
      highlightedRow = row;
    }
    row.append(black);

    el.append(row);
  }
  // Auto-scroll: in play mode (no explicit cursor) keep the latest move
  // visible; in view mode keep the cursor visible as the user scrubs.
  // Mobile has no inner scroller (the list flows in the page), so scrolling
  // the cursor into view would drag the board off-screen -- the board is what
  // the user is scrubbing, so keep that in view instead.
  const run = (scroll) => (scroller ? scroller.run(scroll) : scroll());
  if (top != null) {
    if (scroller) scroller.top = top;
    else el.scrollTop = top;
  } else if (currentIdx == null) {
    run(() => { el.scrollTop = el.scrollHeight; });
  } else if (isMobileLayout()) {
    boardEl?.scrollIntoView({ block: "nearest" });
  } else if (highlightedRow) {
    run(() => highlightedRow.scrollIntoView({ block: "nearest" }));
  }
}

function truncName(s) {
  if (!s) return s;
  const max = isMobileLayout() ? MAX_CLOCK_NAME_MOBILE : MAX_CLOCK_NAME_DESKTOP;
  return s.length > max ? s.slice(0, max - 1) + ELLIPSIS : s;
}

// ---- FEN / opening / tablebase lines ------------------------------------

function setFen(ctx, fen) {
  ctx.currentFen = fen || "";
  if (ctx.fenText) ctx.fenText.textContent = ctx.currentFen;
}

function copyFen(ctx) {
  if (ctx.currentFen) copyToClipboard(ctx.currentFen, "FEN");
}

// The game's own opening; a line show only borrows the label (see
// playLineWithOpenings) and puts this back when it ends.
function setOpening(ctx, opening) {
  ctx.opening = opening;
  if (!ctx.lineOpenings) renderOpening(ctx, opening);
}

function renderOpening(ctx, opening) {
  if (!ctx.openingLine) return;
  if (!opening || (!opening.eco && !opening.name)) {
    ctx.openingLine.classList.add(IS_EMPTY_CLASS);
    return;
  }
  ctx.openingEco.textContent = opening.eco ?? "";
  ctx.openingName.textContent = opening.name ?? "";
  ctx.openingLine.classList.remove(IS_EMPTY_CLASS);
}

function setTablebase(ctx, tb) {
  if (!ctx.tbLine) return;
  const hm = tb && Number.isFinite(tb.halfmove_clock) ? tb.halfmove_clock : null;
  const hasTb = tb && tb.wdl !== undefined && tb.wdl !== null;
  if (!hasTb && hm === null) {
    ctx.tbLine.classList.add(IS_EMPTY_CLASS);
    return;
  }
  if (ctx.tbInfo) {
    if (hasTb) {
      const wdl = ({ 2: "Win", 1: "Cursed win", 0: "Draw", "-1": "Blessed loss", "-2": "Loss" })[tb.wdl] ?? "--";
      let s = hm !== null ? `${MIDDOT_SEP}${wdl}` : wdl;
      if (Number.isFinite(tb.dtz)) s += `${MIDDOT_SEP}DTZ ${tb.dtz}`;
      if (Number.isFinite(tb.dtm)) s += `${MIDDOT_SEP}DTM ${tb.dtm}`;
      if (tb.best) s += `${MIDDOT_SEP}${tb.best}`;
      ctx.tbInfo.textContent = s;
    } else {
      ctx.tbInfo.textContent = "";
    }
  }
  if (ctx.hmClock) {
    ctx.hmClock.textContent = hm !== null ? `50-move rule: ${hm}/100` : "";
    ctx.hmClock.classList.toggle("hm-clock-warn", hm !== null && hm >= HALFMOVE_WARN_PLIES);
  }
  ctx.tbLine.classList.remove(IS_EMPTY_CLASS);
}

// ---- Names / clocks -----------------------------------------------------

// PV row hides only in pure view mode (navigating an imported game
// with no engine running). Play mode and analysis mode both produce
// a meaningful PV.
function syncPvVisibility(ctx) {
  const hidePv = ctx.viewing && !ctx.analyzing;
  if (ctx.enginePv) ctx.enginePv.classList.toggle("hidden", hidePv);
  if (ctx.engineSection) ctx.engineSection.classList.toggle("no-pv", hidePv);
}

function setNames(ctx, { top, bottom } = {}) {
  if (top !== undefined) {
    if (ctx.clockTopName) {
      ctx.clockTopName.textContent = truncName(top);
      ctx.clockTopName.title = top || "";
    }
  }
  if (bottom !== undefined) {
    if (ctx.clockBottomName) {
      ctx.clockBottomName.textContent = truncName(bottom);
      ctx.clockBottomName.title = bottom || "";
    }
  }
}

// Orient the board and the eval gauge's White end from ctx.humanWhite.
function applyBoardSide(ctx) {
  ctx.board.setSide(ctx.humanWhite ? SIDE.WHITE : SIDE.BLACK);
  setEvalGaugeFlipped(ctx.evalGauge, !ctx.humanWhite);
}

function isWhiteToMove(ctx) {
  return fenSide(ctx.currentFen) === SIDE.WHITE;
}

function setHumanWhite(ctx, value) {
  ctx.humanWhite = !!value;
  applyBoardSide(ctx);
  // In interactive (Play) mode, bottom = human, top = engine. In view
  // mode, re-swap cached PGN names to match the new orientation.
  if (ctx.interactive && !ctx.viewing) {
    setNames(ctx, { bottom: ctx.playerName, top: ctx.engineName });
  } else if (ctx.viewing && ctx.viewWhiteName !== null) {
    if (ctx.humanWhite) setNames(ctx, { bottom: ctx.viewWhiteName, top: ctx.viewBlackName });
    else setNames(ctx, { bottom: ctx.viewBlackName, top: ctx.viewWhiteName });
  }
  // Re-apply clock colors and active state: clock_tick won't fire until
  // the next server event, so do it eagerly here for both edit and view.
  if (ctx.showClocks) {
    applyClockColors(ctx);
    if (ctx.editing) {
      applyClockActive(ctx, stmSide(ctx.editStm), true);
    } else {
      applyClockActive(ctx, ctx.lastTurn, ctx.lastClockRunning);
    }
  }
}

function bottomIsWhite(ctx) {
  // In Observe (non-interactive) the bottom row is always white. In Play
  // the bottom is the human's side.
  return ctx.interactive ? ctx.humanWhite : true;
}

function applyClockActive(ctx, turn, active) {
  const bottomWhite = bottomIsWhite(ctx);
  const bottomToMove =
    (turn === SIDE.WHITE && bottomWhite) || (turn === SIDE.BLACK && !bottomWhite);
  ctx.clockBottomRow?.classList.toggle("active", active && bottomToMove);
  ctx.clockTopRow?.classList.toggle("active", active && !bottomToMove);
}

function applyClockColors(ctx) {
  if (!ctx.showClocks) return;
  const bottomWhite = bottomIsWhite(ctx);
  if (ctx.clockBottomRow) ctx.clockBottomRow.dataset.color = bottomWhite ? SIDE.WHITE : SIDE.BLACK;
  if (ctx.clockTopRow) ctx.clockTopRow.dataset.color = bottomWhite ? SIDE.BLACK : SIDE.WHITE;
}

// `viewing` here is the event's clock flag, distinct from ctx.viewing.
function setClock(ctx, { white_time, black_time, turn, running, viewing }) {
  // Model state first: engineToMove reads these whether or not clocks show.
  ctx.lastTurn = turn || SIDE.WHITE;
  ctx.lastClockRunning = running || !!viewing;
  if (!ctx.showClocks) return;
  const bottomWhite = bottomIsWhite(ctx);
  const bottomTime = bottomWhite ? white_time : black_time;
  const topTime = bottomWhite ? black_time : white_time;
  if (ctx.clockBottomTime) ctx.clockBottomTime.textContent = fmtClock(bottomTime);
  if (ctx.clockTopTime) ctx.clockTopTime.textContent = fmtClock(topTime);
  applyClockColors(ctx);
  applyClockActive(ctx, ctx.lastTurn, ctx.lastClockRunning);
}

// Sole toggle for the engine section's visibility: the rail's top edge is
// aligned differently depending on it (see positionSideRail), so every
// change has to re-run the layout or the rail keeps the stale alignment.
function setEngineSectionEmpty(ctx, empty) {
  if (!ctx.engineSection) return;
  if (ctx.engineSection.classList.contains(IS_EMPTY_CLASS) === empty) return;
  ctx.engineSection.classList.toggle(IS_EMPTY_CLASS, empty);
  recomputeBoardSize(ctx);
}

function movesListEmpty(ctx) {
  return !ctx.moveListEl?.firstElementChild;
}

// Same for the moves list: while it is empty (and the engine section hidden)
// a docked rail band extends up to the top clock row, so a flip re-lays out.
function syncMovesEmpty(ctx) {
  const empty = movesListEmpty(ctx);
  if (ctx.movesEmpty === empty) return;
  ctx.movesEmpty = empty;
  recomputeBoardSize(ctx);
}

function clearEngineInfoFields(ctx) {
  if (ctx.engineDepth) ctx.engineDepth.textContent = "";
  if (ctx.engineScore) ctx.engineScore.textContent = "";
  if (ctx.engineNodes) ctx.engineNodes.textContent = "";
  if (ctx.engineNps) ctx.engineNps.textContent = "";
  if (ctx.engineTbhits) ctx.engineTbhits.textContent = "";
  if (ctx.engineHashfull) ctx.engineHashfull.textContent = "";
  if (ctx.enginePv) { ctx.enginePv.textContent = ""; ctx.enginePv.removeAttribute("title"); }
}

// ---- Board sizing -------------------------------------------------------

function sumSiblingsBelow(node) {
  // Only count siblings that are visually below `node` (greater top).
  // Grid layouts can place siblings beside, not below.
  const gap = parseFloat(getComputedStyle(node.parentElement).rowGap) || 0;
  const nodeRect = node.getBoundingClientRect();
  const nodeBottom = nodeRect.top + nodeRect.height;
  let total = 0;
  for (const sib of node.parentElement?.children ?? []) {
    if (sib === node) continue;
    if (sib.offsetParent === null) continue;
    const r = sib.getBoundingClientRect();
    if (r.top + 1 < nodeBottom) continue; // beside, not below
    total += r.height + gap;
  }
  return total;
}

function readMainPaddingBottom() {
  const main = document.querySelector("main");
  if (!main) return DEFAULT_MAIN_PAD_BOTTOM_PX;
  const v = parseFloat(getComputedStyle(main).paddingBottom);
  return Number.isFinite(v) ? v : DEFAULT_MAIN_PAD_BOTTOM_PX;
}

function clearFixedGeom(el) {
  if (!el) return;
  for (const prop of ["left", "top", "width", "height"]) el.style.removeProperty(prop);
}

// Rail-dock lift: how far the band's top edge is dragged above the board
// bottom, stealing that height from the moves list. Shared by every GameView
// instance (only one is on a desktop play grid at a time).
let railLift = Math.max(0, Number(loadRaw(STORAGE_KEY.PLAY_RAIL_LIFT, 0)) || 0);

// Grip between the moves list and whatever is docked in the rail band. It is
// the band's fixed-positioned sibling, riding in the board-bottom gap above
// it -- inside the band it would sit within the panel's border.
function ensureRailGrip(ctx, railDock) {
  const existing = railDock.parentElement?.querySelector(`.${RAIL_GRIP_SEL_CLASS}`);
  if (existing) return existing;
  const grip = document.createElement("div");
  grip.className = `${DOCK_GRIP_CLASS} ${RAIL_GRIP_SEL_CLASS}`;
  railDock.after(grip);
  grip.addEventListener(EVENT_POINTERDOWN, (eDown) => {
    if (eDown.button !== 0) return;
    eDown.preventDefault();
    try { grip.setPointerCapture(eDown.pointerId); } catch { /* */ }
    grip.classList.add("dragging");
    const lift0 = ctx.railBandLift;
    const y0 = eDown.clientY;
    const track = (e) => {
      railLift = Math.max(ctx.railMinLift, Math.min(lift0 - (e.clientY - y0), ctx.railMaxLift));
      if (ctx.railGeom) positionSideRail(ctx, ctx.railGeom);
    };
    const onUp = () => {
      grip.classList.remove("dragging");
      grip.removeEventListener(EVENT_POINTERMOVE, onMove);
      grip.removeEventListener(EVENT_POINTERUP, onUp);
      grip.removeEventListener(EVENT_POINTERCANCEL, onUp);
      saveRaw(STORAGE_KEY.PLAY_RAIL_LIFT, String(Math.round(railLift)));
    };
    const onMove = endOnGripLeave(grip, true, track, onUp);
    grip.addEventListener(EVENT_POINTERMOVE, onMove);
    grip.addEventListener(EVENT_POINTERUP, onUp);
    grip.addEventListener(EVENT_POINTERCANCEL, onUp);
  });
  return grip;
}

// Position the side rail (moves/engine panel) flush with the board on
// desktop; clear inline geometry on mobile so the flex layout takes over.
function positionSideRail(ctx, geom) {
  // colGap doubles as the grip thickness: the grip rides in a board-bottom gap
  // of that size, costing neither the moves list nor the docked panel height.
  const { grid, gapW, colGap, railW, leftEmpty, rem, mobile } = geom;
  // Latest geometry, for re-placing without a recompute (grip drag, scroll).
  ctx.railGeom = geom;
  const sideHost = grid.querySelector(".play-side-host");
  if (!sideHost) return;
  const railDock = sideHost.querySelector(".play-rail-dock");
  if (mobile) {
    clearFixedGeom(sideHost);
    sideHost.style.removeProperty("margin-top");
    if (railDock) clearFixedGeom(railDock);
    clearFixedGeom(sideHost.querySelector(`.${RAIL_GRIP_SEL_CLASS}`));
    return;
  }
  const boardRect = ctx.boardEl.getBoundingClientRect();
  const ribbonRight = document.body.dataset.ribbonSide === "right";
  // Align the rail's top with the top clock row when the engine-stat section
  // is showing above the moves list, so its header lines up with the clock
  // area. With no engine section (or it's empty/hidden) the moves list is
  // the rail's only content, so keep it flush with the board top instead.
  const clockTopRow = ctx.clockTopRow;
  const engineShown = !!ctx.engineSection && ctx.engineSection.offsetParent !== null;
  const topRef = clockTopRow && clockTopRow.offsetParent !== null && engineShown
    ? clockTopRow.getBoundingClientRect()
    : boardRect;
  const top = Math.ceil(topRef.top);
  // Top clock row edge, rounded like the dock column on the other side.
  const clockTopY = clockTopRow && clockTopRow.offsetParent !== null
    ? Math.round(clockTopRow.getBoundingClientRect().top) : top;
  // Cap the rail at its natural width only on wide viewports with an
  // empty dock side (keeps the picture centered). A visible docker
  // lets the rail fill `avail` at any width.
  const capRail = leftEmpty && window.innerWidth >= RAIL_NATURAL_CAP_VIEWPORT_PX;
  // ribbonRight: rail sits left of the board; else it sits right.
  // Both fill `avail` (capped to railW on wide+empty), differing
  // only in which board edge the rail hangs off of.
  let left;
  let width;
  if (ribbonRight) {
    const avail = Math.max(0, Math.ceil(boardRect.left) - gapW - rem(RAIL_EDGE_GAP_REM));
    width = capRail ? Math.min(railW, avail) : avail;
    left = Math.max(rem(RAIL_EDGE_GAP_REM), Math.ceil(boardRect.left) - gapW - width);
  } else {
    left = Math.ceil(boardRect.right) + gapW;
    const avail = Math.max(0, window.innerWidth - left - rem(RAIL_EDGE_GAP_REM));
    width = capRail ? Math.min(railW, avail) : avail;
  }
  const height = Math.max(rem(MIN_AVAIL_REM), Math.floor(boardRect.bottom - topRef.top));
  ctx.railMaxLift = Math.max(0, height - rem(MIN_MOVES_REM));
  const boardBottom = Math.floor(boardRect.bottom);
  const clockRow = ctx.clockBottomRow;
  // Rounded like the dock column on the other side, so both bottoms match.
  const barBottom = clockRow && clockRow.offsetParent !== null
    ? Math.round(clockRow.getBoundingClientRect().bottom)
    : boardBottom;
  // Band starts one grip-thickness below the board, so the grip fills the
  // gap between the moves list and the docked panel exactly.
  const bareTop = boardBottom + colGap;
  const slotCount = railDock ? dockSlotCount(railDock) : 0;
  // A pending drop counts as an occupant, so the drop outline (and the hover
  // preview) shows the band at its persisted, lifted size, not the bare one.
  const occupied = slotCount > 0
    || !!railDock?.classList.contains(DOCK_DROP_ELIGIBLE_CLASS);
  // Occupied with nothing above (no engine section, no moves): the band spans
  // from the top clock row, like the dock column on the other side. An empty
  // band keeps its bare strip, so the drop zone doesn't swallow the column.
  const fromClockTop = occupied && !engineShown && movesListEmpty(ctx);
  // Stacked windows each need room for a header and a few rows: the band
  // grows past the persisted lift to fit them, and the moves list yields.
  const stackedNeed = slotCount > 1 ? slotCount * rem(RAIL_SLOT_MIN_REM) : 0;
  const stackedLift = stackedNeed > 0 ? stackedNeed - (barBottom - bareTop) : 0;
  ctx.railMinLift = Math.min(Math.max(0, stackedLift), ctx.railMaxLift);
  // Lift applies only while something is docked in the rail band; with an
  // empty band the moves list runs all the way down to the board bottom.
  const lift = occupied
    ? Math.min(Math.max(railLift, ctx.railMinLift), ctx.railMaxLift) : 0;
  ctx.railBandLift = lift;
  sideHost.style.left = `${left}px`;
  sideHost.style.top = `${top}px`;
  sideHost.style.width = `${width}px`;
  sideHost.style.height = `${height - lift}px`;
  sideHost.style.removeProperty("margin-top");
  // The rail dock is purely additive: a fixed band (same x as the rail) from
  // the board bottom -- or the top clock row, see fromClockTop -- down to the
  // clock bottom. Outside the rail's flex flow, so the moves list keeps its geometry.
  if (railDock) {
    const barTop = fromClockTop ? clockTopY : bareTop - lift;
    railDock.style.left = `${left}px`;
    railDock.style.top = `${barTop}px`;
    railDock.style.width = `${width}px`;
    railDock.style.height = `${Math.max(0, barBottom - barTop)}px`;
    const grip = ensureRailGrip(ctx, railDock);
    grip.style.display = occupied && !fromClockTop ? "" : "none";
    grip.style.left = `${left}px`;
    grip.style.top = `${barTop - colGap}px`;
    grip.style.width = `${width}px`;
    grip.style.height = `${colGap}px`;
  }
}

function recomputeNow(ctx) {
  const { boardCol, boardEl, board } = ctx;
  if (!boardCol) return;
  boardEl.style.width = "0";
  const colRect = boardCol.getBoundingClientRect();
  const colGap = parseFloat(getComputedStyle(boardCol).rowGap);

  let siblingsInCol = 0;
  for (const child of boardCol.children) {
    if (child === ctx.boardFrame) continue;
    if (child.offsetParent === null) continue;
    siblingsInCol += child.getBoundingClientRect().height + colGap;
  }

  let belowGameView = 0;
  let node = boardCol;
  while (node?.parentElement && node !== document.body) {
    belowGameView += sumSiblingsBelow(node);
    const parent = node.parentElement;
    if (parent.id === "play-perspective" || parent.tagName === "MAIN") break;
    node = parent;
  }

  const bottomMargin = readMainPaddingBottom() + BOTTOM_MARGIN_EXTRA_PX;
  // Page (unscrolled) top: a recompute while the document is scrolled must
  // not grow the board by the scroll offset.
  const availH = Math.max(
    0,
    window.innerHeight - (colRect.top + window.scrollY) - siblingsInCol - belowGameView - bottomMargin
  );

  // Layout (wide viewports): [left-filler][board][rail], where the rail
  // and the left filler are the same width, so the board sits dead-center
  // horizontally. Rail width is viewport-driven (not board-driven) to
  // avoid a feedback loop with the board sizing below.
  // Rail/board minimums are derived from root font-size so they honor
  // the user's browser font-size preference. Mobile branch is gated by
  // isMobileLayout() so a short-but-wide viewport (height breakpoint)
  // also clears the desktop rail positioning instead of stranding the
  // side rail at fixed coordinates.
  const rootFs = parseFloat(getComputedStyle(document.documentElement).fontSize) || DEFAULT_ROOT_FONT_PX;
  const rem = (n) => Math.round(n * rootFs);
  const MIN_BOARD = rem(MIN_BOARD_REM);
  const RAIL_MIN = rem(RAIL_MIN_REM);
  const RAIL_MAX = rem(RAIL_MAX_REM);
  const grid = boardCol.closest(".play-grid");
  const gapW = grid && gridGapPx(grid);
  const main = document.querySelector("main");
  const mainStyle = main ? getComputedStyle(main) : null;
  const sidePad = mainStyle
    ? parseFloat(mainStyle.paddingLeft) + parseFloat(mainStyle.paddingRight)
    : DEFAULT_SIDE_PAD_PX;

  let railW;
  // leftRailW / --left-rail-w name the dock-side column, not a screen side:
  // when ribbon_side="right", the mirror swaps grid columns so this width
  // applies to the right rail. Shrink-when-empty still tracks the dock.
  let leftRailW;
  let availW;
  // Whether the dock side has no docker visible. Defaults true (mobile
  // branch never reads it for sizing); set in the desktop branch below.
  let leftEmpty = true;
  // When the left dock is empty on desktop, shrink the left rail so the
  // board + right rail shift left as one block instead of being framed
  // by a wide empty band. Proportional to railW so it scales with width.
  const LEFT_RAIL_EMPTY_RATIO = window.__leftRailEmptyRatio ?? DEFAULT_LEFT_RAIL_EMPTY_RATIO;
  if (isMobileLayout() || !grid) {
    railW = 0;
    leftRailW = 0;
    availW = Math.max(rem(MIN_AVAIL_REM), Math.floor(colRect.width));
  } else {
    const usable = window.innerWidth - sidePad;
    railW = Math.max(RAIL_MIN, Math.min(RAIL_MAX, Math.floor(usable * RAIL_WIDTH_FRACTION)));
    leftEmpty = dockSideEmpty();
    leftRailW = leftEmpty ? Math.floor(railW * LEFT_RAIL_EMPTY_RATIO) : railW;
    availW = Math.max(rem(MIN_AVAIL_REM), Math.floor(usable - railW - leftRailW - 2 * gapW));
  }

  const max = isMobileLayout()
    ? availW
    // Honor the CSS minmax(320px, ...) floor so the board doesn't go
    // below MIN_BOARD on awkward width-bound viewports (~800-900px).
    : Math.max(MIN_BOARD, Math.floor(Math.min(availW, availH)));

  boardEl.style.width = `${max}px`;
  const inner = boardEl.firstElementChild;
  if (inner) {
    inner.style.width = `${max}px`;
    inner.style.height = `${max}px`;
  }
  // Publish the computed board width so siblings (clocks, opening line,
  // controls bar) can clamp to the same width -- and so the grid's
  // board column shrinks to that width, gluing the side rail next to it.
  boardCol.style.setProperty("--board-max-px", `${max}px`);
  if (grid) {
    grid.style.setProperty("--board-max-px", `${max}px`);
    // Only drive the column width on desktop; in mobile layout
    // (narrow width OR short height -- see media query in styles.css)
    // the grid collapses to a vertical flex layout.
    const mobile = isMobileLayout();
    if (!mobile) {
      grid.style.setProperty("--board-col-px", `${max}px`);
      grid.style.setProperty("--left-rail-w", `${leftRailW}px`);
    } else {
      grid.style.removeProperty("--board-col-px");
      grid.style.removeProperty("--left-rail-w");
    }
    // Align the side rail's top with the board's top (the grid would
    // otherwise place it next to the top clock row), and set its height
    // to the board's so the moves panel fills down to the board bottom.
    positionSideRail(ctx, { grid, gapW, colGap, railW, leftEmpty, mobile, rem });
    updateDockBounds();
    document.querySelector(".play-dock-left")?.classList.toggle(DOCK_SIZED_CLASS, !leftEmpty);
  }
  board.forceResize();
}

function dockSideEmpty() {
  return document.querySelector(".play-dock-left")?.classList.contains(DOCK_EMPTY_CLASS) !== false;
}

// A dock emptying or filling resizes its rail, which moves the board: glide
// there. Starts from rAF so the old snapshot has the old rail, whatever the
// dock's own DOM already did; dock lifecycle stays synchronous.
function glideIfDockChanged(ctx, update) {
  const empty = dockSideEmpty();
  const changed = ctx.dockEmpty !== null && empty !== ctx.dockEmpty;
  // A remount restores docks async (/game/sync, AI replay), after first layout:
  // only a click since mount tells a real change from that restore.
  const restoring = pointerDowns === ctx.mountPointerDowns;
  if (!changed || restoring || !document.startViewTransition || isMobileLayout()
      || window.matchMedia(REDUCED_MOTION_QUERY).matches) {
    ctx.dockEmpty = empty;
    update();
    return true;
  }
  // Mid-drag (undock, piece), hold the old layout: the board would move under
  // the pointer and a glide would freeze the drag. The release glides.
  if (pointerHeld) {
    deferredGlideCtx = ctx;
    return false;
  }
  ctx.dockEmpty = empty;
  const root = document.documentElement;
  // A newer glide skips this one, whose finish must not strip the shared class.
  const clear = () => { if (ctx.glide === glide) root.classList.remove(DOCK_GLIDE_CLASS); };
  root.classList.add(DOCK_GLIDE_CLASS);
  const glide = ctx.glide = document.startViewTransition(update);
  glide.finished.finally(clear);
  return true;
}

function recomputeBoardSize(ctx) {
  ctx.scheduleRecompute ??= rafCoalesce(() => {
    if (!glideIfDockChanged(ctx, () => recomputeNow(ctx))) return;
    // Run again after the next paint so secondary measurements reflect
    // the new layout (e.g. controls/clocks settled into final positions).
    requestAnimationFrame(() => recomputeNow(ctx));
  });
  ctx.scheduleRecompute();
}

// ---- Event handlers -----------------------------------------------------

function applyBoardUpdate(ctx, evt) {
  const { board } = ctx;
  ctx.viewing = !!evt.payload.view;
  if (typeof evt.payload.editing === "boolean") {
    const wasEditing = ctx.editing;
    ctx.editing = evt.payload.editing;
    if (ctx.editing && !wasEditing) clearArrows(ctx);
  }
  if (typeof evt.payload.analyzing === "boolean") {
    ctx.analyzing = evt.payload.analyzing;
  }
  syncPvVisibility(ctx);
  if (evt.payload.engine_name) {
    ctx.engineName = evt.payload.engine_name;
    if (ctx.interactive) setNames(ctx, { top: ctx.engineName });
  }
  if (evt.payload.player_name) {
    ctx.playerName = evt.payload.player_name;
    if (ctx.interactive && !ctx.viewing) setNames(ctx, { bottom: ctx.playerName });
  }
  if (typeof evt.payload.human_white === "boolean") {
    ctx.humanWhite = evt.payload.human_white;
    applyBoardSide(ctx);
    if (ctx.interactive) setNames(ctx, { bottom: ctx.playerName, top: ctx.engineName });
  }
  // View mode: surface the PGN's player names instead of Human/engine.
  if (ctx.interactive && evt.payload.view) {
    const w = evt.payload.view.white_name || SIDE_LABEL[SIDE.WHITE];
    const b = evt.payload.view.black_name || SIDE_LABEL[SIDE.BLACK];
    ctx.viewWhiteName = w;
    ctx.viewBlackName = b;
    // Bottom is white when not flipped (humanWhite acts as the orient
    // toggle even in view mode).
    if (ctx.humanWhite) setNames(ctx, { bottom: w, top: b });
    else setNames(ctx, { bottom: b, top: w });
  }
  // Skip setPosition during edit so the user's in-progress board edits
  // aren't clobbered by server state. Exception: cold mount mid-edit
  // (firstBoardUpdate) -- there are no in-progress edits yet, and the
  // board is at the cm-chessboard default startpos; we must seed it from
  // the server's authoritative FEN.
  if (!ctx.editing || ctx.firstBoardUpdate) {
    // Live update overrides any AI preview; drop the preview flag so
    // input lock and stale restore-target don't linger.
    if (ctx.previewActive) {
      ctx.previewActive = false;
      ctx.previewFen = null;
      board.enableInput(ctx.previewInputWasEnabled);
      // the followed search's fields belong to another position
      clearEngineInfoFields(ctx);
    }
    // Suppress animation when the incoming FEN matches the current one.
    // cm-chessboard otherwise re-runs its 200ms animation queue on a
    // no-op move (visible flicker), e.g. when x-game nav opens the parent
    // at the same fork ply.
    const sameFen = !ctx.firstBoardUpdate && ctx.currentFen === evt.payload.fen;
    const animate = !ctx.firstBoardUpdate && !sameFen;
    if (ctx.boardHold) {
      // Held (optimistic move in flight over a stop/resume-analysis
      // round trip): don't touch the pieces -- a stale pre-move echo
      // would snap the dropped piece back. releaseBoard() reconciles.
      ctx.holdPending = { fen: evt.payload.fen, lastMove: evt.payload.last_move };
    } else {
      board.setPosition(evt.payload.fen, evt.payload.last_move, animate);
    }
  }
  if (ctx.firstBoardUpdate) {
    ctx.firstBoardUpdate = false;
    ctx.resolveReady();
  }
  setFen(ctx, evt.payload.fen);
  if (!ctx.editing) clearArrows(ctx);
  if (ctx.showMoves && ctx.moveListEl) {
    // View mode highlights the cursor's ply (cursor-1 = last played move;
    // cursor=0 means initial position -> no highlight) and lets the user
    // jump by clicking a move in the list.
    let currentIdx = null;
    let clickHandler = null;
    if (evt.payload.view) {
      // The cursor ply stays highlighted through edit mode; only the
      // click affordances drop out.
      currentIdx = (evt.payload.view.cursor ?? 0) - 1;
      // No ply-jump (and no clickable cursor) while analyzing or editing.
      if (!ctx.analyzing && !ctx.editing) clickHandler = ctx.onMoveJump;
    } else if (!ctx.editing && !ctx.analyzing && ctx.onPlayMoveClick) {
      // Play mode: clicking a past move flips into server view mode at
      // that ply (the handler ignores clicks on the live last move).
      clickHandler = ctx.onPlayMoveClick;
    }
    // Fork glyphs only in view mode; snapshot at render time.
    const forkInfo = (evt.payload.view && !ctx.editing && ctx.forkInfoFn)
      ? ctx.forkInfoFn()
      : null;
    const sanList = evt.payload.moves_san || [];
    const key = moveListKey(sanList, currentIdx);
    const moved = key !== lastMoveList.key;
    lastMoveList.key = key;
    // Nothing it shows moved: keep the spot (a re-render would reset it); a
    // fresh list (remount) takes it from before.
    const top = moved ? null : ctx.movesShown ? ctx.moveScroll?.top : lastMoveList.top;
    ctx.movesShown = true;
    renderMoveList(ctx.moveListEl, sanList, {
      currentIdx,
      onMoveClick: clickHandler,
      forkInfo,
      onForkClick: ctx.onForkClick,
      boardEl: ctx.boardEl,
      scroller: ctx.moveScroll,
      top,
    });
    syncMovesEmpty(ctx);
  }
  setOpening(ctx, evt.payload.opening);
  setTablebase(ctx, evt.payload.tablebase);
  if (ctx.showEngineInfo && evt.payload.view) applyViewEval(ctx, evt);
  // Every path applying a board update (the bus, a direct re-apply) agrees:
  // a view is read-only, play takes moves.
  if (ctx.interactive && !ctx.editing) board.enableInput(!ctx.viewing);
  announcePlayLineGate(ctx);
}

// White-POV gauge scores for a finished game's result: full to the winner,
// a draw at 50%.
const RESULT_SCORE = Object.freeze({
  [RESULT.WHITE_WIN]: Object.freeze({ mate: 1 }),
  [RESULT.BLACK_WIN]: Object.freeze({ mate: -1 }),
  [RESULT.DRAW]: Object.freeze({ cp: 0 }),
});

// View mode: surface PGN-derived eval (white POV) in the engine info
// panel so scrubbing through the game shows per-ply scores.
function applyViewEval(ctx, evt) {
  const ev = evt.payload.view.eval;
  const hasAnyEval = !!evt.payload.view.has_eval;
  if (ev) {
    setEngineSectionEmpty(ctx, false);
    clearEngineInfoFields(ctx);
    if (ctx.engineScore) ctx.engineScore.textContent = fmtScore(ev, { signed: true });
    if (ctx.engineDepth) ctx.engineDepth.textContent = ev.depth ?? "";
  } else if (!hasAnyEval) {
    // PGN has no eval anywhere -- hide the panel so subsequent imports of
    // bare PGNs don't inherit visibility from a prior import that had evals.
    if (ctx.engineScore) ctx.engineScore.textContent = "";
    if (ctx.engineDepth) ctx.engineDepth.textContent = "";
    setEngineSectionEmpty(ctx, true);
  } else {
    // PGN has evals elsewhere but this specific ply doesn't (e.g. last
    // move of a fastchess game tends to lack an eval). Keep the panel
    // visible so it doesn't disappear when scrubbing across plies, but
    // blank the per-ply fields so stale values don't leak through.
    setEngineSectionEmpty(ctx, false);
    clearEngineInfoFields(ctx);
  }
  // A finished game's final position: the result sets the gauge.
  const { game_over: over, result } = evt.payload.view;
  const final = over ? RESULT_SCORE[result] : null;
  setEvalGauge(ctx.evalGauge, final ?? ev, { whiteToMove: isWhiteToMove(ctx) });
}

function resetArrowNumbering(ctx) {
  ctx.numberedArrows = false;
  ctx.bestSquares = null;
}

// Clears every arrow, and the MultiPV numbering state with them.
function clearArrows(ctx) {
  ctx.board.clearArrows();
  resetArrowNumbering(ctx);
}

// Placement and side to move: what an engine_info must match to paint the
// board. Castling and en-passant are left out: the analyze preview shows the
// model's own FEN, whose rights fields python-chess may normalize away in
// the search's FEN (an "e3" with no capture possible).
const FEN_SHOWN_FIELDS = 2;
function fenShown(fen) {
  return fen.split(" ").slice(0, FEN_SHOWN_FIELDS).join(" ");
}

// True when `fen` (an engine_info's searched position) is the one the board
// shows: the live position, or an AI `analyze` preview. AI tools search
// other positions too (play_out lines, test_aim); those infos must not paint
// their move and eval on this board. No fen (tournament feed): trusted.
function showsPosition(ctx, fen) {
  if (!fen) return true;
  const shown = ctx.previewActive ? ctx.previewFen : ctx.currentFen;
  return !!shown && fenShown(fen) === fenShown(shown);
}

// Shows `fen` in place of the live position; input stays off until endPreview.
function startPreview(ctx, fen, animate) {
  if (!ctx.previewActive) ctx.previewInputWasEnabled = ctx.board.isInputEnabled();
  ctx.previewActive = true;
  ctx.previewFen = fen;
  ctx.board.enableInput(false);
  ctx.board.setPosition(fen, null, animate);
}

// Back to the live position, without the preview's search on it.
function endPreview(ctx, animate) {
  if (!ctx.previewActive) return;
  ctx.previewActive = false;
  ctx.previewFen = null;
  ctx.board.setPosition(ctx.currentFen, null, animate);
  ctx.board.enableInput(ctx.previewInputWasEnabled);
  ctx.board.clearAnalysisArrows();
  resetArrowNumbering(ctx);
  clearEngineInfoFields(ctx);
}

// An AI search of another position: the board moves there to show it, and
// back once a search of the live position comes in.
function followSearch(ctx, fen) {
  if (ctx.editing || ctx.boardHold || !ctx.followSearches?.()) return;
  if (fenShown(fen) === fenShown(ctx.currentFen)) {
    endPreview(ctx, false);
    return;
  }
  startPreview(ctx, fen, false);
  ctx.board.clearAnalysisArrows();
  resetArrowNumbering(ctx);
  clearEngineInfoFields(ctx);
}

function applyEngineInfo(ctx, evt) {
  if (evt.payload.fen && !showsPosition(ctx, evt.payload.fen)) followSearch(ctx, evt.payload.fen);
  if (!showsPosition(ctx, evt.payload.fen)) return;
  const squares = ctx.editing ? null : uciSquares(evt.payload.pv_uci?.[0]);
  const rank = evt.payload.multipv ?? BEST_RANK;
  // First line below the best: renumber the plain best arrow as line 1.
  if (rank !== BEST_RANK && !ctx.numberedArrows) {
    ctx.numberedArrows = true;
    ctx.board.setArrow(null, null);
    if (ctx.bestSquares) ctx.board.setRankArrow(BEST_RANK, ...ctx.bestSquares);
  }
  if (squares) {
    if (ctx.numberedArrows) ctx.board.setRankArrow(rank, ...squares);
    else ctx.board.setArrow(...squares);
  }
  // The summary fields track the best line only.
  if (rank !== BEST_RANK) return;
  if (squares) {
    ctx.bestSquares = squares;
    ctx.onBestMove?.(firstSanMove(evt.payload.pv?.[0]));
  }
  setEngineSectionEmpty(ctx, false);
  if (ctx.engineDepth && evt.payload.depth != null) {
    ctx.engineDepth.textContent = evt.payload.depth;
  }
  if (ctx.engineScore && evt.payload.score) {
    ctx.engineScore.textContent = fmtScore(evt.payload.score, { signed: true });
  }
  if (evt.payload.score) {
    setEvalGauge(ctx.evalGauge, evt.payload.score,
      { pov: evt.payload.pov, whiteToMove: isWhiteToMove(ctx) });
    ctx.onVerdict?.(evt.payload.verdict);
  }
  if (ctx.engineNodes && evt.payload.nodes != null) {
    ctx.engineNodes.textContent = fmtCount(evt.payload.nodes);
  }
  if (ctx.engineNps && evt.payload.nps != null) {
    ctx.engineNps.textContent = fmtCount(evt.payload.nps);
  }
  if (ctx.engineTbhits) {
    ctx.engineTbhits.textContent = evt.payload.tbhits ? fmtCount(evt.payload.tbhits) : "";
  }
  if (ctx.engineHashfull && evt.payload.hashfull != null) {
    ctx.engineHashfull.textContent = `${(evt.payload.hashfull / 10).toFixed(0)}%`;
  }
  if (ctx.enginePv && evt.payload.pv && evt.payload.pv.length > 0) {
    const full = evt.payload.pv.join(" ");
    ctx.enginePv.textContent = full;
    ctx.enginePv.setAttribute("title", full);
  }
  syncPvVisibility(ctx);
}

function applyEvent(ctx, evt) {
  if (!evt) return;
  if (ctx.gameId !== null && evt.game_id && evt.game_id !== ctx.gameId) return;
  switch (evt.kind) {
    case KIND.BOARD_UPDATE:
      applyBoardUpdate(ctx, evt);
      break;
    case KIND.CLOCK_TICK:
      setClock(ctx, evt.payload);
      announcePlayLineGate(ctx);
      break;
    case KIND.ENGINE_SEARCH_START:
      if (ctx.showEngineInfo) {
        clearEngineInfoFields(ctx);
        ctx.onVerdict?.(null);
        // A new search on the same position (AI tool calls) must not keep
        // the previous search's lines on the board.
        ctx.board.clearAnalysisArrows();
        resetArrowNumbering(ctx);
      }
      break;
    case KIND.ENGINE_INFO:
      if (ctx.showEngineInfo) applyEngineInfo(ctx, evt);
      break;
    case KIND.AI_RECOMMENDATION: {
      const squares = ctx.editing ? null : uciSquares(evt.payload.uci);
      if (squares) {
        ctx.board.setRecommendArrow(...squares);
        ctx.board.setAlternativeArrows(evt.payload.alternatives);
      }
      break;
    }
    case KIND.GAME_RESULT:
      if (ctx.interactive && !ctx.editing) ctx.board.enableInput(false);
      if (!ctx.editing) ctx.board.cancelAnimations();
      break;
  }
}

// FEN reflecting the in-flight edit: live piece placement + the
// user-chosen STM + castling rights. ep/halfmove/fullmove reset because
// edits forget move history.
function computeEditFen(ctx) {
  const pieces = ctx.board.getPiecePlacement();
  const rights = ctx.board.getCastlingRights();
  const castling = [
    rights.wK ? "K" : "",
    rights.wQ ? "Q" : "",
    rights.bK ? "k" : "",
    rights.bQ ? "q" : "",
  ].join("") || "-";
  return `${pieces} ${ctx.editStm} ${castling} - 0 1`;
}

// ---- Markup -------------------------------------------------------------

const CLOCK_PLACEHOLDER = "—";

function boardHTML(showClocks) {
  return `
    <div class="game-view-board">
      ${showClocks ? `
      <div class="clock-row clock-top">
        <span class="clock-name" data-side="top">${CLOCK_PLACEHOLDER}</span>
        <span class="clock-time" data-time="top">${CLOCK_PLACEHOLDER}</span>
      </div>` : ""}

      <div class="board-frame">
        <div class="board" aria-label="chess board"></div>
        ${EVAL_GAUGE_HTML}
      </div>

      <div class="game-view-meta">
        <div class="fen-line">
          <button type="button" class="fen-copy" aria-label="Copy FEN">
            <wa-icon name="copy"></wa-icon>
          </button>
          <span class="fen-text" title="Click to copy"></span>
        </div>
        <div class="opening-line is-empty">
          <span class="opening-eco"></span>
          <span class="opening-name"></span>
        </div>
        <div class="tablebase-line is-empty">
          <span class="tb-indent"></span>
          <span class="hm-clock"></span>
          <span class="tb-info"></span>
        </div>
      </div>

      ${showClocks ? `
      <div class="clock-row clock-bottom">
        <span class="clock-name" data-side="bottom">${CLOCK_PLACEHOLDER}</span>
        <span class="clock-time" data-time="bottom">${CLOCK_PLACEHOLDER}</span>
      </div>` : ""}
    </div>
  `;
}

function sideHTML(showEngineInfo, showMoves) {
  return `
    <aside class="game-view-side">
      ${showEngineInfo ? `
      <section class="game-view-engine is-empty">
        <div class="engine-summary">
          <div class="engine-stat" data-label="Score"><span class="engine-score"></span></div>
          <div class="engine-stat" data-label="Depth"><span class="engine-depth"></span></div>
          <div class="engine-stat" data-label="Nodes"><span class="engine-nodes"></span></div>
          <div class="engine-stat" data-label="Nps"><span class="engine-nps"></span></div>
          <div class="engine-stat" data-label="Hash"><span class="engine-hashfull"></span></div>
          <div class="engine-stat" data-label="TB"><span class="engine-tbhits"></span></div>
        </div>
        <div class="engine-pv" title=""></div>
      </section>` : ""}

      ${showMoves ? `
      <section class="game-view-moves">
        <div class="move-list"></div>
      </section>` : ""}
    </aside>
  `;
}

function queryRefs(ctx, container, sideHost) {
  ctx.boardEl = container.querySelector(".board");
  ctx.boardFrame = container.querySelector(".board-frame");
  ctx.evalGauge = container.querySelector(".eval-gauge");
  ctx.clockTopName = container.querySelector('[data-side="top"]');
  ctx.clockTopTime = container.querySelector('[data-time="top"]');
  ctx.clockBottomName = container.querySelector('[data-side="bottom"]');
  ctx.clockBottomTime = container.querySelector('[data-time="bottom"]');
  ctx.clockTopRow = container.querySelector(".clock-top");
  ctx.clockBottomRow = container.querySelector(".clock-bottom");
  ctx.moveListEl = sideHost.querySelector(".move-list");
  ctx.moveScroll = ctx.moveListEl ? retainScroll(ctx.moveListEl) : null;
  ctx.engineDepth = sideHost.querySelector(".engine-depth");
  ctx.engineScore = sideHost.querySelector(".engine-score");
  ctx.engineNodes = sideHost.querySelector(".engine-nodes");
  ctx.engineNps = sideHost.querySelector(".engine-nps");
  ctx.engineTbhits = sideHost.querySelector(".engine-tbhits");
  ctx.engineHashfull = sideHost.querySelector(".engine-hashfull");
  ctx.engineSection = sideHost.querySelector(".game-view-engine");
  ctx.enginePv = sideHost.querySelector(".engine-pv");
  ctx.openingLine = container.querySelector(".opening-line");
  ctx.openingEco = container.querySelector(".opening-eco");
  ctx.openingName = container.querySelector(".opening-name");
  ctx.tbLine = container.querySelector(".tablebase-line");
  ctx.tbInfo = container.querySelector(".tb-info");
  ctx.hmClock = container.querySelector(".hm-clock");
  ctx.fenText = container.querySelector(".fen-text");
  ctx.fenCopyBtn = container.querySelector(".fen-copy");
}

// The play engine is searching for its move: mirrors the server's own kick
// gate (`_clock_running && turn == engine_color`), where clock-running means
// live PLAY mode with a game on, timed or not. Pause is human-turn-only, so
// it never hides a live search. Not view mode: setClock reports running
// there for the clock styling, and the cursor's side to move is nobody's.
function engineToMove(ctx) {
  const humanSide = ctx.humanWhite ? SIDE.WHITE : SIDE.BLACK;
  return !ctx.viewing && ctx.lastClockRunning && ctx.lastTurn !== humanSide;
}

// No PV show while a search is in flight on either side -- the play engine's
// move search or analysis (engine-only, or the AI and its tool searches):
// the Search Lines table is mutating under the row, and a show would fight
// the search for the board (frames landing mid-search, arrows/markers racing
// applyEngineInfo's own). A finished AI turn leaves the server in ANALYZING
// with nothing searching (analysisIdle, set by play.js), so that state is
// not a refusal. Edit mode owns the board outright. Shared by canPlayLine
// and playLine so the refusal condition can't drift.
function canPlayLineNow(ctx) {
  const searching = ctx.analyzing && !ctx.analysisIdle;
  return !searching && !ctx.editing && !engineToMove(ctx);
}

// Placement, side, castling, en passant: the position, minus move counters.
const FEN_POSITION_FIELDS = 4;
function fenPosition(fen) {
  return fen.split(" ").slice(0, FEN_POSITION_FIELDS).join(" ");
}

// The opening label follows a played line: each ply shows the last book
// opening reached so far (as the game's own lookup does), starting from the
// game's opening when the line starts at the game's position, else blank.
// opts.startFen is the line's start (default: the game's position).
function playLineWithOpenings(ctx, frames, { startFen = ctx.currentFen, ...opts }) {
  const show = { base: null, hits: null, ply: -1 };
  if (fenPosition(startFen) === fenPosition(ctx.currentFen)) show.base = ctx.opening;
  const started = ctx.board.playLine(frames, {
    ...opts,
    onStep(ply) {
      show.ply = ply;
      renderLineOpening(ctx, show);
      opts.onStep?.(ply);
    },
    onEnd() {
      endLineOpenings(ctx, show);
      opts.onEnd?.();
    },
  });
  if (!started) return false;
  // After playLine: a retarget ends the previous show inside it.
  ctx.lineOpenings = show;
  renderLineOpening(ctx, show);
  ctx.fetchLineOpenings?.(startFen, opts.pvUci ?? [])
    .then((hits) => {
      show.hits = hits;
      renderLineOpening(ctx, show);
    })
    // Best-effort: on failure the label just stays where it is.
    .catch(() => {});
  return true;
}

function renderLineOpening(ctx, show) {
  if (ctx.lineOpenings !== show) return;
  let opening = show.base;
  for (let i = 0; i <= show.ply && i < (show.hits?.length ?? 0); i++) {
    opening = show.hits[i] ?? opening;
  }
  renderOpening(ctx, opening);
}

function endLineOpenings(ctx, show) {
  if (ctx.lineOpenings !== show) return;
  ctx.lineOpenings = null;
  renderOpening(ctx, ctx.opening);
}

// Announced as a window event, not left to bus subscribers: the Search Lines
// body (and its bus subscription) outlives a perspective nav, so after a
// round trip it sits BEFORE this view's handler in the bus and would read the
// previous event's gate. Runs at the end of applyBoardUpdate and after each
// clock_tick (turn flips arrive there). playLineGate starts null so the first
// event after a (re)mount always re-gates rows left over from the last one.
// Interactive only: observe views host no Search Lines play.
function announcePlayLineGate(ctx) {
  const gate = canPlayLineNow(ctx);
  if (!ctx.interactive || ctx.playLineGate === gate) return;
  ctx.playLineGate = gate;
  window.dispatchEvent(new CustomEvent(APP_EVT.PLAY_LINE_GATE_CHANGED));
}

function buildViewApi(ctx) {
  return {
    ready: ctx.ready,
    setGameId(id) { ctx.gameId = id; },
    setHumanWhite: (v) => setHumanWhite(ctx, v),
    setNames: (n) => setNames(ctx, n),
    applyEvent: (evt) => applyEvent(ctx, evt),
    previewPosition(rawFen, { animate = true } = {}) {
      const fen = rawFen?.trim() === STARTPOS_ALIAS ? INITIAL_FEN : rawFen;
      if (!fen || fen === ctx.currentFen) return;
      startPreview(ctx, fen, animate);
    },
    restorePosition({ animate = true } = {}) { endPreview(ctx, animate); },
    // `when()` true: AI searches of other positions show on the board.
    setFollowSearches(when) { ctx.followSearches = when; },
    // Hold piece rendering across a stop-analysis/resume/move round trip:
    // board_updates still apply (FEN text, move list, ...) but pieces
    // don't, so the stale pre-move echo from stop_analysis can't snap an
    // optimistically-dropped piece back mid-move.
    holdBoard() {
      if (ctx.boardHold) return;
      ctx.boardHold = true;
      ctx.holdPending = null;
      ctx.holdBaseFen = ctx.currentFen;
    },
    // `snap: true` (move rejected) discards the hold and forces the
    // pieces back to the server position immediately.
    releaseBoard({ snap = false } = {}) {
      const pending = ctx.holdPending;
      const baseFen = ctx.holdBaseFen;
      ctx.boardHold = false;
      ctx.holdPending = null;
      ctx.holdBaseFen = null;
      if (snap) {
        ctx.board.setPosition(ctx.currentFen, null, false);
      } else if (pending && pending.fen !== baseFen) {
        // A real position change landed while held (the move's own
        // update raced the release); apply it. Stale same-FEN echoes
        // are dropped -- that's the whole point of the hold.
        ctx.board.setPosition(pending.fen, pending.lastMove, true);
      }
    },
    clearArrows() { clearArrows(ctx); },
    // Both handed out as bare function references (setPvLineBoard), so they
    // close over ctx via canPlayLineNow rather than using `this`.
    canPlayLine() { return canPlayLineNow(ctx); },
    playLine(frames, opts = {}) { return canPlayLineNow(ctx) && playLineWithOpenings(ctx, frames, opts); },
    // The AI-turn-finished latch lives in play.js; it flips without a
    // board_update, so the gate is re-announced here.
    setAnalysisIdle(idle) {
      ctx.analysisIdle = !!idle;
      announcePlayLineGate(ctx);
    },
    cancelLine() { ctx.board.cancelLine(); },
    currentPlacement() { return ctx.board.currentPlacement(); },
    clearEngineInfo() {
      clearEngineInfoFields(ctx);
      setEvalGauge(ctx.evalGauge, null);
      setEngineSectionEmpty(ctx, true);
    },
    setEnabled(enabled) { ctx.board.enableInput(ctx.interactive && enabled); },
    reset() {
      // Reset visible game state for a fresh game; the next board_update
      // from the server will set the new starting position. Snap (no
      // animation): an instant engine first move (opening book) can land
      // its board_update before this runs, and an animated reset would
      // then slide the board *backward* off that move ("withdrawing" it).
      ctx.board.setPosition(INITIAL_FEN, null, false);
      if (ctx.moveListEl) ctx.moveListEl.innerHTML = "";
      syncMovesEmpty(ctx);
      clearEngineInfoFields(ctx);
      setEvalGauge(ctx.evalGauge, null);
      setEngineSectionEmpty(ctx, true);
      setOpening(ctx, null);
      setTablebase(ctx, null);
      setFen(ctx, INITIAL_FEN);
    },
    enterEditMode(onPositionChange, seed) {
      ctx.board.enterEditMode(onPositionChange, seed);
      this.setEditSide(seed?.stm);
    },
    setEditSide(stm) {
      // Authoritative setter for the in-edit STM. Updates clock-active
      // styling immediately since the server isn't ticking during edit.
      ctx.editStm = stm === FEN_STM.BLACK ? FEN_STM.BLACK : FEN_STM.WHITE;
      if (ctx.showClocks) {
        applyClockActive(ctx, stmSide(ctx.editStm), true);
      }
    },
    getEditSide() { return ctx.editStm; },
    exitEditMode() {
      ctx.board.exitEditMode();
      // Clear .active so the stale STM highlight doesn't persist past the
      // edit; the next clock_tick from a real board_update re-applies it.
      if (ctx.showClocks) applyClockActive(ctx, SIDE.WHITE, false);
    },
    toggleCastlingRight(right) { ctx.board.toggleCastlingRight(right); },
    getCastlingRights() { return ctx.board.getCastlingRights(); },
    getFen() {
      // Full server-emitted FEN (with STM/castling/ep/clocks). The canonical
      // "what does the server think the position is" accessor.
      return ctx.currentFen;
    },
    getEditFen() { return computeEditFen(ctx); },
    unmount() {
      ctx.editing = false;
      ctx.board.destroy();
      ctx.off?.();
      try { ctx.ro.disconnect(); } catch {}
      if (ctx.moveScroll) lastMoveList.top = ctx.moveScroll.top;
      ctx.moveScroll?.destroy();
      window.removeEventListener(EVENT_RESIZE, ctx.onRecompute);
      window.removeEventListener(APP_EVT.LAYOUT_CHANGED, ctx.onRecompute);
      window.removeEventListener(EVENT_SCROLL, ctx.onScroll);
      document.removeEventListener(EVENT_VISIBILITYCHANGE, ctx.onVisibilityChange);
      window.removeEventListener(EVENT_FOCUS, ctx.onWindowFocus);
      ctx.scheduleRecompute?.cancel();
      ctx.frostMenuOffs.forEach((off) => off());
      if (deferredGlideCtx === ctx) deferredGlideCtx = null;
    },
  };
}

export function mountGameView(container, opts = {}) {
  const {
    events,
    onMove,
    onMoveJump = null, // view-mode click on a move; (plyIndex) => void
    onPlayMoveClick = null, // play-mode click on a past move; (plyIndex) => void
    forkInfoFn = null, // () => Map<plyIdx, {childCount, isOwnForkPly}>
    onForkClick = null, // (plyIdx) => void when glyph itself is clicked
    show = {},
    interactive = false,
    sideContainer = null, // optional: separate host for the side rail
    boardStyle = null,    // preset id from settings; null = library default
    // (fen, uciMoves) => Promise<(opening|null)[]>: the book opening at each
    // position a played line reaches; see playLineWithOpenings.
    fetchLineOpenings = null,
    // (san) => void: the best line's first move, each time its arrow is drawn.
    onBestMove = null,
    // (verdict) => void: the server's one-line standing for the best line,
    // each time the gauge updates; null when a new search starts.
    onVerdict = null,
  } = opts;
  const showClocks = show.clocks !== false;
  const showMoves = show.moves !== false;
  const showEngineInfo = show.engineInfo !== false;

  // The board area always lives in `container`. The side rail goes into
  // `sideContainer` if provided, else inline below the board.
  container.innerHTML = boardHTML(showClocks);
  const sideHost = sideContainer ?? container;
  if (sideContainer) {
    sideContainer.innerHTML = sideHTML(showEngineInfo, showMoves);
  } else {
    container.insertAdjacentHTML("beforeend", sideHTML(showEngineInfo, showMoves));
  }

  let resolveReady;
  const ready = new Promise((r) => { resolveReady = r; });

  const ctx = {
    onMoveJump, onPlayMoveClick, forkInfoFn, onForkClick, fetchLineOpenings, onBestMove, onVerdict,
    interactive, showClocks, showMoves, showEngineInfo,
    ready, resolveReady,

    currentFen: INITIAL_FEN,
    humanWhite: true,
    gameId: null,
    engineName: "Engine",
    playerName: PLAYER_NAME_DEFAULT,
    lastTurn: SIDE.WHITE,
    lastClockRunning: false,
    viewing: false,
    editing: false,
    // First board_update after (re)mount: snap pieces to position instead
    // of animating from startpos, and resolve `ready` so the router can
    // reveal the perspective without a render-order flicker.
    firstBoardUpdate: true,
    // Edit-mode side-to-move ("w"|"b"). Authoritative while editing.
    editStm: FEN_STM.WHITE,
    // Analysis mode: streams PV from a dedicated engine even while viewing.
    analyzing: false,
    // Analysis session on but its AI turn finished: no search in flight.
    analysisIdle: false,
    // MultiPV arrows numbered (a line below the best showed up since the
    // last clear), and the best line's [from, to] to renumber it then.
    numberedArrows: false,
    bestSquares: null,
    // Last announced canPlayLineNow() value; see announcePlayLineGate.
    playLineGate: null,
    // The game's opening, and the line show borrowing its label (if any).
    opening: null,
    lineOpenings: null,
    // Cached PGN names so flipping the board in view mode can re-swap
    // top/bottom without waiting for a fresh board_update.
    viewWhiteName: null,
    viewBlackName: null,
    // Preview overlay: while previewActive the board shows a hypothetical
    // FEN (typically an AI `analyze` arg) and input is suppressed.
    previewActive: false,
    previewFen: null,
    previewInputWasEnabled: false,
    followSearches: null,
    // Piece-rendering hold during an optimistic move's stop/resume window;
    // see holdBoard/releaseBoard.
    boardHold: false,
    holdPending: null,
    holdBaseFen: null,
    scheduleRecompute: null,
    dockEmpty: null,
    glide: null,
    mountPointerDowns: pointerDowns,
    off: null,
  };

  queryRefs(ctx, container, sideHost);
  // The side rail may live outside the container (or be it): each panel once.
  const frosted = [...container.querySelectorAll(FROSTED_SEL), ...sideHost.querySelectorAll(FROSTED_SEL)];
  ctx.frostMenuOffs = [...new Set(frosted)].map((el) => attachFrostMenu(el));
  if (ctx.moveListEl) {
    markSelectable(ctx.moveListEl, { rows: ".move-row" });
  }
  if (ctx.fenText) ctx.fenText.textContent = INITIAL_FEN;
  ctx.fenCopyBtn?.addEventListener(EVENT_CLICK, () => copyFen(ctx));
  ctx.fenText?.addEventListener(EVENT_CLICK, () => copyFen(ctx));

  ctx.board = mountBoard({
    element: ctx.boardEl,
    styleId: boardStyle,
    onMove: (uci) => { if (interactive) onMove?.(uci); },
  });

  // cm-chessboard sizes its SVG off boardEl.clientWidth (squared), ignoring
  // height. We compute a square that fits the column width AND the viewport
  // height, then drive cm-chessboard's measurement.
  ctx.boardCol = container.querySelector(".game-view-board") || container;

  setHumanWhite(ctx, ctx.humanWhite);

  ctx.onRecompute = () => recomputeBoardSize(ctx);
  ctx.ro = new ResizeObserver(ctx.onRecompute);
  ctx.ro.observe(ctx.boardCol);
  ctx.ro.observe(document.body);
  window.addEventListener(EVENT_RESIZE, ctx.onRecompute);
  window.addEventListener(APP_EVT.LAYOUT_CHANGED, ctx.onRecompute);
  // The side rail is viewport-fixed: follow the board as the document scrolls.
  // Synchronous, not rAF-deferred, so it moves in the same frame as the board.
  ctx.onScroll = () => { if (ctx.railGeom && !ctx.railGeom.mobile) positionSideRail(ctx, ctx.railGeom); };
  window.addEventListener(EVENT_SCROLL, ctx.onScroll, { passive: true });
  requestAnimationFrame(ctx.onRecompute);

  ctx.onVisibilityChange = () => { if (!document.hidden) ctx.board.cancelAnimations(); };
  ctx.onWindowFocus = () => ctx.board.cancelAnimations();
  document.addEventListener(EVENT_VISIBILITYCHANGE, ctx.onVisibilityChange);
  window.addEventListener(EVENT_FOCUS, ctx.onWindowFocus);

  if (events) ctx.off = events.on((evt) => applyEvent(ctx, evt));

  return buildViewApi(ctx);
}
