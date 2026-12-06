// Eval-over-moves barchart for live tournament games: one horizontal bar
// per ply, running top to bottom from the first observed ply, mover-POV
// (STM) centipawns against a vertical zero midline -- a bar extends
// right when the side that moved judged itself ahead, left when behind,
// log-scaled to the panel's width. Fill marks the mover: light = white,
// dark outlined = black. Bars have fixed thickness; when the game
// outgrows the panel the chart scrolls, sticking to the newest ply
// unless the user scrolled away. Samples accumulate while hidden (cheap
// array writes) so the chart has history on reveal; drawing only
// happens while visible, rAF-coalesced.

import {
  AUTOSCROLL_SLACK_ROW_PX,
  fmtMoveNo,
  fmtScore,
  isPinnedToBottom,
  isPinnedToRight,
  rafCoalesce,
  scrollToBottom,
  scrollToRight,
} from "./wb-utils.js";

const BAR_THICKNESS_PX = 23;
const BAR_GAP_PX = 1;
// Play strip only: floor on bar length so near-zero evals still show a nub.
const BAR_MIN_LEN_PX = 3;
const COLOR_WHITE_BAR = "#e8e8e8";
const COLOR_BLACK_BAR = "#111";
const COLOR_BLACK_BAR_EDGE = "#777"; // outline so black bars read on dark bg
const COLOR_MIDLINE = "#555";
// Play strip with both sides' evals: narrower bars.
const BOTH_SIDES_BAR_PX = 12;
// Play strip background tint: top half (engine's color, since positive =
// engine ahead) / bottom half (opponent's color).
const COLOR_HALF_WHITE = "rgba(255, 255, 255, 0.08)";
const COLOR_HALF_BLACK = "rgba(0, 0, 0, 0.15)";
// Numeric label: on the bar (contrast color) when it fits, else just
// past the bar's tip in muted gray.
const COLOR_LABEL = "#e8e8e8";
const COLOR_LABEL_ON_WHITE = "#111";
const COLOR_LABEL_ON_BLACK = "#e8e8e8";
const LABEL_FONT_PX = 14;
const LABEL_PAD_PX = 4;

// Monospace label font + the off-bar label color, read from CSS vars.
function readLabelStyle() {
  const rootStyle = getComputedStyle(document.documentElement);
  const labelFont = `${LABEL_FONT_PX}px ${
    rootStyle.getPropertyValue("--wa-font-family-code") || "monospace"}`;
  const offBarLabelColor = rootStyle.getPropertyValue("--muted-bright").trim() || COLOR_LABEL;
  return { labelFont, offBarLabelColor };
}

// Bar scale, both graphs: log, so big leads stay apart (+9 vs +40) instead
// of saturating; full length at FULL_SCALE_CP, where mates pin.
const FULL_SCALE_CP = 5000;
const CP_PER_PAWN = 100;

// {cp|mate} (any POV) -> signed bar fraction in [-1, 1], or null when the
// score carries nothing plottable.
function evalFrac(score) {
  if (score?.mate != null) return score.mate >= 0 ? 1 : -1;
  if (score?.cp == null) return null;
  const f = Math.log1p(Math.abs(score.cp) / CP_PER_PAWN) / Math.log1p(FULL_SCALE_CP / CP_PER_PAWN);
  return Math.sign(score.cp) * Math.min(1, f);
}

// Size the canvas backing store to CSS-pixels * devicePixelRatio and map
// the 2D context back to CSS units, so drawing code works in CSS pixels.
function resizeCanvasForDpr(canvas, ctx, w, h) {
  const dpr = window.devicePixelRatio || 1;
  const pw = Math.round(w * dpr);
  const ph = Math.round(h * dpr);
  if (canvas.width !== pw || canvas.height !== ph) {
    canvas.width = pw;
    canvas.height = ph;
  }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
}

// Shared rig for a DPR-aware canvas widget that only paints while visible:
// owns the element/canvas/context, the visibility flag, and the
// ResizeObserver -> redraw wiring. Callers supply the draw fn via setDraw
// and an optional onReveal hook (fired just before the reveal repaint).
function createCanvasWidget(className, { onReveal } = {}) {
  const el = document.createElement("div");
  el.className = className;
  const canvas = document.createElement("canvas");
  el.appendChild(canvas);
  const ctx = canvas.getContext("2d");
  let visible = false;
  let draw = () => {};
  const ro = new ResizeObserver(() => { if (visible) draw(); });
  ro.observe(el);
  return {
    el,
    canvas,
    ctx,
    isVisible: () => visible,
    setDraw: (fn) => { draw = fn; },
    setVisible(v) {
      visible = !!v;
      if (visible) {
        onReveal?.();
        draw();
      }
    },
    dispose() {
      draw.cancel?.();
      ro.disconnect();
    },
  };
}

export function createEvalGraph() {
  let samples = []; // index = ply, value = {frac (mover POV, see evalFrac), w: moverIsWhite, label} (sparse)
  let firstPly = null;
  let stickToBottom = false; // force-scroll to newest on next draw (reveal)
  const rig = createCanvasWidget("lg-eval-graph", { onReveal: () => { stickToBottom = true; } });
  const { el, canvas, ctx } = rig;
  const { labelFont, offBarLabelColor } = readLabelStyle();

  const draw = rafCoalesce(() => {
    const w = el.clientWidth;
    if (!w) return;
    const count = firstPly == null ? 0 : samples.length - firstPly;
    const h = Math.max(el.clientHeight, count * BAR_THICKNESS_PX);
    const pinned = isPinnedToBottom(el, AUTOSCROLL_SLACK_ROW_PX);
    resizeCanvasForDpr(canvas, ctx, w, h);
    canvas.style.height = `${h}px`;
    ctx.clearRect(0, 0, w, h);
    const mid = w / 2;
    ctx.fillStyle = COLOR_MIDLINE;
    ctx.fillRect(Math.round(mid) - 0.5, 0, 1, h);
    const bh = BAR_THICKNESS_PX - BAR_GAP_PX;
    ctx.font = labelFont;
    ctx.textBaseline = "middle";
    for (let ply = firstPly ?? 0; ply < samples.length; ply++) {
      const s = samples[ply];
      if (s == null) continue;
      const { frac } = s;
      const bw = Math.max(1, Math.abs(frac) * (mid - 1));
      const x = frac >= 0 ? mid : mid - bw;
      const y = (ply - firstPly) * BAR_THICKNESS_PX;
      ctx.fillStyle = s.w ? COLOR_WHITE_BAR : COLOR_BLACK_BAR;
      ctx.fillRect(x, y, bw, bh);
      if (!s.w) {
        ctx.strokeStyle = COLOR_BLACK_BAR_EDGE;
        ctx.lineWidth = 1;
        ctx.strokeRect(x + 0.5, y + 0.5, Math.max(1, bw - 1), Math.max(1, bh - 1));
      }
      // Label on the bar when it fits, else just past its tip.
      const tw = ctx.measureText(s.label).width;
      const onBar = bw >= tw + LABEL_PAD_PX * 2;
      ctx.textAlign = frac >= 0 ? "left" : "right";
      if (onBar) {
        ctx.fillStyle = s.w ? COLOR_LABEL_ON_WHITE : COLOR_LABEL_ON_BLACK;
        ctx.fillText(s.label, frac >= 0 ? mid + LABEL_PAD_PX : mid - LABEL_PAD_PX, y + bh / 2);
      } else {
        ctx.fillStyle = offBarLabelColor;
        ctx.fillText(s.label, frac >= 0 ? mid + bw + LABEL_PAD_PX : mid - bw - LABEL_PAD_PX, y + bh / 2);
      }
    }
    if (pinned || stickToBottom) {
      stickToBottom = false;
      scrollToBottom(el);
    }
  });
  rig.setDraw(draw);

  // `score` is the unified {cp|mate} shape, mover (STM) POV. Returns
  // false when it carries nothing plottable.
  function add(ply, score, moverIsWhite) {
    const frac = evalFrac(score);
    if (frac == null) return false;
    if (firstPly == null || ply < firstPly) firstPly = ply;
    samples[ply] = { frac, w: !!moverIsWhite, label: fmtScore(score, { signed: true }) };
    if (rig.isVisible()) draw();
    return true;
  }

  function clear() {
    samples = [];
    firstPly = null;
    if (rig.isVisible()) draw();
  }

  return { el, add, clear, setVisible: rig.setVisible, dispose: rig.dispose };
}

// Marks a strip with nothing plotted (pre-eval play / a view without
// evals). The play dock hides slots holding an empty strip and counts them
// out of dock-empty accounting; CSS hides the slot itself.
export const EVAL_EMPTY_CLASS = "eval-empty";

// Horizontal eval strip for the Play perspective: one vertical bar per
// ply that has an eval, running left to right, mover-POV centipawns
// against a horizontal zero midline -- a bar grows up when the side that
// moved judged itself ahead, down when behind, log-scaled to the strip's
// current height (so it tracks layout reflow). One side only (a live
// game: the engine's plies): accent fill, background tinted top/bottom
// for that side/the other. Both sides (e.g. an engine-vs-engine PGN):
// narrower bars, fill marks the mover (light = white, dark outlined =
// black). Bars have fixed width; when the game outgrows the strip it
// scrolls, sticking to the newest ply unless scrolled away -- in view
// mode, following the cursor's bar instead.
export function createEvalBar({ onBarClick = null, isBarNavigable = null } = {}) {
  let samples = []; // [{frac (mover POV, see evalFrac), w: moverIsWhite, label, ply}]
  let bothSides = false;
  // View mode: 0-based ply of the cursor's move (-1 at the start
  // position); null in play mode.
  let cursorPly = null;
  // Force-scroll on next draw: to the cursor's bar in view mode, else to
  // the newest.
  let snapScroll = false;
  const rig = createCanvasWidget("game-view-eval-bar", { onReveal: () => { snapScroll = true; } });
  const { el, canvas, ctx } = rig;
  el.classList.add(EVAL_EMPTY_CLASS);
  // One-sided fill: the side is constant (and shown on the board), so
  // color is spent on contrast, not on side.
  const barFill = getComputedStyle(document.documentElement)
    .getPropertyValue("--accent-line").trim() || COLOR_WHITE_BAR;

  const pitch = () => (bothSides ? BOTH_SIDES_BAR_PX : BAR_THICKNESS_PX);
  const barAt = (offsetX) => samples[Math.floor(offsetX / pitch())];

  // Hovered bar's score as a native tooltip. offsetX is in canvas CSS
  // pixels (= draw space), so it's scroll-independent.
  canvas.addEventListener("mousemove", (e) => {
    const s = barAt(e.offsetX);
    canvas.title = s ? `${fmtMoveNo(s.ply, s.w)} ${s.label}` : "";
    if (onBarClick) canvas.style.cursor = (s && (!isBarNavigable || isBarNavigable(s.ply))) ? "pointer" : "";
  });

  // Click a bar -> navigate to that ply (same as clicking the move). The
  // stored ply is the move's 0-based index (plies without an eval have no
  // bar).
  if (onBarClick) {
    canvas.addEventListener("click", (e) => {
      const s = barAt(e.offsetX);
      if (s) onBarClick(s.ply);
    });
  }

  const draw = rafCoalesce(() => {
    const h = el.clientHeight;
    if (!h) return;
    const p = pitch();
    const w = Math.max(el.clientWidth, samples.length * p);
    const pinned = isPinnedToRight(el, AUTOSCROLL_SLACK_ROW_PX);
    resizeCanvasForDpr(canvas, ctx, w, h);
    canvas.style.width = `${w}px`;
    ctx.clearRect(0, 0, w, h);
    const mid = h / 2;
    if (samples.length && !bothSides) {
      const sideIsWhite = samples[0].w;
      ctx.fillStyle = sideIsWhite ? COLOR_HALF_WHITE : COLOR_HALF_BLACK;
      ctx.fillRect(0, 0, w, mid);
      ctx.fillStyle = sideIsWhite ? COLOR_HALF_BLACK : COLOR_HALF_WHITE;
      ctx.fillRect(0, mid, w, h - mid);
    }
    ctx.fillStyle = COLOR_MIDLINE;
    ctx.fillRect(0, Math.round(mid) - 0.5, w, 1);
    const bw = p - BAR_GAP_PX;
    for (let i = 0; i < samples.length; i++) {
      const s = samples[i];
      const bl = Math.max(BAR_MIN_LEN_PX, Math.abs(s.frac) * (mid - 1));
      const x = i * p;
      const y = s.frac >= 0 ? mid - bl : mid; // grow up when mover is ahead
      if (!bothSides) {
        ctx.fillStyle = barFill;
        ctx.fillRect(x, y, bw, bl);
        continue;
      }
      ctx.fillStyle = s.w ? COLOR_WHITE_BAR : COLOR_BLACK_BAR;
      ctx.fillRect(x, y, bw, bl);
      if (!s.w) {
        ctx.strokeStyle = COLOR_BLACK_BAR_EDGE;
        ctx.lineWidth = 1;
        ctx.strokeRect(x + 0.5, y + 0.5, Math.max(1, bw - 1), Math.max(1, bl - 1));
      }
    }
    if (cursorPly != null) {
      if (snapScroll) scrollCursorIntoView();
    } else if (pinned || snapScroll) {
      scrollToRight(el);
    }
    snapScroll = false;
  });
  rig.setDraw(draw);

  // Bring the cursor's bar (the last one at or before the cursor) into
  // view; the strip's start when none precedes it.
  function scrollCursorIntoView() {
    let i = -1;
    while (i + 1 < samples.length && samples[i + 1].ply <= cursorPly) i++;
    if (i < 0) {
      el.scrollLeft = 0;
      return;
    }
    const p = pitch();
    const x = i * p;
    if (x < el.scrollLeft) el.scrollLeft = x;
    else if (x + p > el.scrollLeft + el.clientWidth) {
      el.scrollLeft = x + p - el.clientWidth;
    }
  }

  // `items` is the plies with an eval, in order: {score (unified {cp|mate},
  // mover POV), ply (0-based move index), moverWhite}. Entries that carry
  // nothing plottable are dropped. `cursor`: the view cursor's ply (see
  // cursorPly), null in play mode.
  function setSamples(items, cursor = null) {
    const next = [];
    for (const { score, ply, moverWhite } of items) {
      const frac = evalFrac(score);
      if (frac == null) continue;
      next.push({ frac, w: !!moverWhite, label: fmtScore(score, { signed: true }), ply });
    }
    const nextBothSides = next.some((s) => s.w) && next.some((s) => !s.w);
    // a bothSides flip changes the bar pitch: old scroll offsets are stale
    if (next.length > samples.length || cursor !== cursorPly || nextBothSides !== bothSides) {
      snapScroll = true;
    }
    samples = next;
    cursorPly = cursor;
    bothSides = nextBothSides;
    el.classList.toggle(EVAL_EMPTY_CLASS, samples.length === 0);
    if (rig.isVisible()) draw();
  }

  function clear() {
    samples = [];
    bothSides = false;
    cursorPly = null;
    el.classList.add(EVAL_EMPTY_CLASS);
    if (rig.isVisible()) draw();
  }

  return { el, setSamples, clear, setVisible: rig.setVisible, dispose: rig.dispose };
}
