import {
  Chessboard,
  COLOR,
  INPUT_EVENT_TYPE,
  FEN,
} from "../vendor/cm-chessboard/src/Chessboard.js";
import { PositionAnimationsQueue, PositionsAnimation } from "../vendor/cm-chessboard/src/view/PositionAnimationsQueue.js";
import { Svg } from "../vendor/cm-chessboard/src/lib/Svg.js";
import { MARKER_TYPE, Markers } from "../vendor/cm-chessboard/src/extensions/markers/Markers.js";
import { ARROW_TYPE } from "../vendor/cm-chessboard/src/extensions/arrows/Arrows.js";
import {
  PROMOTION_DIALOG_RESULT_TYPE,
  PromotionDialog,
} from "../vendor/cm-chessboard/src/extensions/promotion-dialog/PromotionDialog.js";
import { PositionEditor } from "../vendor/cm-chessboard-position-editor/src/PositionEditor.js";
import { BOARD_STYLE_ATTR, BOARD_STYLES, resolveBoardStyleId } from "./board-styles.js";
import { SIDE, uciSquares } from "./chess-consts.js";
import { createLineShow } from "./line-show.js";
import { NumberedArrows } from "./numbered-arrows.js";

// Pinned cm-chessboard version this patch was verified against. On upgrade,
// re-verify the queue methods still match the expected shape (see
// _patchAnimationsQueue) before bumping.
const CM_CHESSBOARD_PINNED_VERSION = "8.12.7";
let _patchAssertedOnce = false;

// cm-chessboard's PositionAnimationsQueue schedules a requestAnimationFrame
// even when `animated=false`, then calls Svg.removeElement on `disappear`
// elements after one tick. If the host DOM is torn down (perspective unmount,
// WinBox hide) between the enqueue and the rAF, removeElement logs warnings
// for every parentless piece. Patch the two enqueue methods to snap
// synchronously via redrawPieces/redrawBoard when not animated -- no rAF, no
// post-teardown DOM walk.
function _patchAnimationsQueue(board) {
  const q = board.positionAnimationsQueue;
  if (!_patchAssertedOnce) {
    _patchAssertedOnce = true;
    const shapeOk =
      typeof q.enqueuePositionChange === "function" &&
      typeof q.enqueueTurnBoard === "function" &&
      typeof board.view?.redrawPieces === "function" &&
      typeof board.view?.redrawBoard === "function";
    if (!shapeOk) {
      console.warn(
        `[sturddle] cm-chessboard ${CM_CHESSBOARD_PINNED_VERSION} animation-queue patch: ` +
        `expected API shape not found. The snap-redraw monkey-patch in board.js ` +
        `may be stale -- re-verify against the current library version.`
      );
      return;
    }
  }
  q.enqueuePositionChange = function (positionFrom, positionTo, animated) {
    if (positionFrom.getFen() === positionTo.getFen()) {
      return this.enqueue(() => Promise.resolve());
    }
    if (!animated) {
      return this.enqueue(() => new Promise((resolve) => {
        if (this.chessboard.view) {
          this.chessboard.view.redrawPieces(positionTo.squares);
        }
        resolve();
      }));
    }
    // Same duration formula as the vendored PositionAnimationsQueue, but keeps
    // a reference to the running PositionsAnimation on the queue so
    // cancelAnimations can complete it in place instead of leaving an orphan
    // rAF loop to repaint a stale target later (see Queue reset, board.js
    // cancelAnimations below).
    return this.enqueue(() => new Promise((resolve) => {
      let duration = this.chessboard.props.style.animationDuration;
      if (this.queue.length > 0) {
        duration = duration / (1 + Math.pow(this.queue.length / 5, 2));
      }
      this._runningAnimation = new PositionsAnimation(this.chessboard.view,
        positionFrom, positionTo, duration,
        () => {
          this._runningAnimation = null;
          if (this.chessboard.view) {
            this.chessboard.view.redrawPieces(positionTo.squares);
          }
          resolve();
        },
      );
    }));
  };
  q.enqueueTurnBoard = function (position, color, animated) {
    if (!animated) {
      return this.enqueue(() => new Promise((resolve) => {
        if (this.chessboard.view) {
          this.chessboard.state.orientation = color;
          this.chessboard.view.redrawBoard();
          this.chessboard.view.redrawPieces(position.squares);
        }
        resolve();
      }));
    }
    return PositionAnimationsQueue.prototype.enqueueTurnBoard.call(
      this, position, color, animated,
    );
  };
}

// cm-chessboard's PositionsAnimation captures `disappear` element refs at
// animation start, then calls Svg.removeElement on them when the animation
// completes. A concurrent redraw (resize-driven redrawPieces, sprite swap,
// orientation flip) wipes the pieces layer mid-animation, leaving those
// refs detached. The vanilla removeElement warns "without parentNode" for
// every parentless ref. Silently skip -- the visual outcome is identical.
(function _silenceParentlessRemove() {
  const orig = Svg.removeElement;
  Svg.removeElement = function (element) {
    if (element && element.parentNode) orig.call(Svg, element);
  };
})();

const ASSETS_URL = "./vendor/cm-chessboard/assets/";
// Numbered MultiPV line arrows in the best-line color: one stable type per
// rank, since removeArrows and line-show key on type identity.
const rankArrowTypes = new Map();
function rankArrowType(rank) {
  let type = rankArrowTypes.get(rank);
  if (!type) {
    type = { class: ARROW_TYPE.default.class, label: rank };
    rankArrowTypes.set(rank, type);
  }
  return type;
}

// cm-chessboard (assetsCache=true) caches the first-mounted board's piece
// sprite into this fixed-id body div and never refreshes it on style change,
// leaving stale duplicate ids (#wp/#bk/..) that shadow our per-board defs.
const SPRITE_CACHE_DIV_ID = "cm-chessboard-sprite";

// Pre-create the div empty so the library's one-shot cache stays inert and
// the per-board local defs are the only piece-id source in the document.
(function _neutralizeGlobalSpriteCache() {
  if (document.getElementById(SPRITE_CACHE_DIV_ID)) return;
  const div = document.createElement("div");
  div.id = SPRITE_CACHE_DIV_ID;
  div.style.display = "none";
  div.setAttribute("aria-hidden", "true");
  document.body.appendChild(div);
})();

// Why: cm-chessboard's <use href="file.svg#wp"> path triggers a Chromium bug
// where the parsed-symbol shadow tree is reused across sprite files that share
// fragment IDs (every set defines wp/bk/..). Switching standard <-> staunty
// leaves stale glyphs until a hard reload. We inject each board's sprite as
// local <defs> on its own SVG and rewrite <use> to local-ref `#piece`.
const _spriteCache = new Map(); // piecesFile -> Promise<string defs HTML>

function _loadSpriteDefs(piecesFile) {
  let p = _spriteCache.get(piecesFile);
  if (!p) {
    p = fetch(ASSETS_URL + piecesFile)
      .then((r) => r.text())
      .then((text) => {
        const doc = new DOMParser().parseFromString(text, "image/svg+xml");
        // Sprite SVGs use top-level <g id="wp">, not <symbol>. Grab any
        // direct child of <svg> that has an id attribute.
        const root = doc.documentElement;
        const defs = Array.from(root.children).filter((el) => el.id);
        return defs.map((el) => el.outerHTML).join("");
      });
    _spriteCache.set(piecesFile, p);
  }
  return p;
}

async function _installLocalSprite(board, piecesFile) {
  const defsHtml = await _loadSpriteDefs(piecesFile);
  // Detached svg is fine (WinBox mounts attach later); only bail if the
  // board was destroyed while the sprite fetch was in flight.
  const svg = board.view?.svg;
  if (!svg) return;
  const defs = document.createElementNS("http://www.w3.org/2000/svg", "defs");
  defs.innerHTML = defsHtml;
  svg.insertBefore(defs, svg.firstChild);
  // The library already emits local "#piece" refs under assetsCache=true,
  // but if a future upgrade changes that, normalize stragglers here.
  for (const u of svg.querySelectorAll('use[href*=".svg#"]')) {
    const href = u.getAttribute("href");
    const hash = href.lastIndexOf("#");
    if (hash >= 0) u.setAttribute("href", href.slice(hash));
  }
  // Future drawPiece calls (animations, edit-mode adds) keep using local refs.
  board.view.getSpriteUrl = () => "";
  // The constructor's initial draw bound <use> nodes before these defs
  // existed; rebuild them so they resolve against the local sprite.
  board.view.redrawPieces();
}

// AI-pick arrow edges, one filter each (styles.css refers to them as
// url(#sb-arrow-edge-<key>)). ring outside the shape only, so a translucent
// line keeps its color. lineOpacity must match the board's .arrow-secondary
// line opacity in styles.css.
const ARROW_EDGES = {
  bw:      { color: "#0b2433", lineOpacity: 0.55 },
  staunty: { color: "#00302b", lineOpacity: 0.85 },
  wine:    { color: "#4a0a20", lineOpacity: 0.85 },
};
const ARROW_EDGES_ID = "sb-arrow-edges";

function ensureArrowEdgeFilters() {
  if (document.getElementById(ARROW_EDGES_ID)) return;
  const svg = Svg.addElement(document.body, "svg", {
    id: ARROW_EDGES_ID, width: 0, height: 0, "aria-hidden": "true", style: "position:absolute",
  });
  for (const [key, { color, lineOpacity }] of Object.entries(ARROW_EDGES)) {
    // whole board as the region: a rank/file arrow's bbox has zero width or height
    const f = Svg.addElement(svg, "filter", {
      id: `sb-arrow-edge-${key}`, filterUnits: "userSpaceOnUse", x: 0, y: 0, width: "100%", height: "100%",
    });
    // opaque-ize alpha (antialiased edges stay soft; a hair over 1/opacity so
    // 8-bit rounding still clamps the inside), grow it by blur + boost
    const shape = Svg.addElement(f, "feComponentTransfer", { in: "SourceAlpha", result: "shape" });
    Svg.addElement(shape, "feFuncA", { type: "linear", slope: 1.05 / lineOpacity });
    Svg.addElement(f, "feGaussianBlur", { in: "shape", stdDeviation: "1.8" });
    const grown = Svg.addElement(f, "feComponentTransfer", { result: "grown" });
    Svg.addElement(grown, "feFuncA", { type: "linear", slope: "3" });
    Svg.addElement(f, "feComposite", { in: "grown", in2: "shape", operator: "out", result: "ring" });
    Svg.addElement(f, "feFlood", { "flood-color": color });
    Svg.addElement(f, "feComposite", { in2: "ring", operator: "in", result: "edge" });
    const merge = Svg.addElement(f, "feMerge");
    Svg.addElement(merge, "feMergeNode", { in: "edge" });
    Svg.addElement(merge, "feMergeNode", { in: "SourceGraphic" });
  }
}

export function mountBoard({ element, onMove, styleId }) {
  ensureArrowEdgeFilters();
  const styleKey = resolveBoardStyleId(styleId);
  const s = BOARD_STYLES[styleKey];
  element.setAttribute(BOARD_STYLE_ATTR, styleKey);
  const board = new Chessboard(element, {
    position: FEN.start,
    assetsUrl: ASSETS_URL,
    style: { cssClass: s.cssClass, showCoordinates: true, pieces: { file: s.piecesFile } },
    extensions: [{ class: Markers }, { class: NumberedArrows }, { class: PromotionDialog }],
  });
  const spriteReady = _installLocalSprite(board, s.piecesFile);
  _patchAnimationsQueue(board);

  let myColor = COLOR.white;
  let inputEnabled = false;
  let lastMoveUci = null;

  // Move input off, flag and handler together: a handler disabled behind
  // a flag still reading "on" makes the next enableInput(true) a no-op.
  function disarmInput() {
    inputEnabled = false;
    board.disableMoveInput();
  }

  function setSide(side) {
    const next = side === SIDE.BLACK ? COLOR.black : COLOR.white;
    if (next === myColor) return;
    myColor = next;
    board.setOrientation(myColor);
    if (inputEnabled) {
      disarmInput();
      enableInput(true);
    }
  }

  // `ready` resolves once the board is fully drawn (first position snapped +
  // sprite in). Callers gate a reveal on it so nothing shows half-built.
  let settled = false;
  let resolveReady;
  const ready = new Promise((r) => { resolveReady = r; });
  function reveal() { if (!settled) { settled = true; resolveReady(); } }
  function setPosition(fen, moveUci, animate = true) {
    const wasFirst = !settled;
    // A position set from outside owns the board's visuals from here on: the
    // line show cancels (before it applies) so there is exactly one flight
    // to the new position. Notify with the incoming placement (the FEN's
    // first field) before applying -- getPiecePlacement() still reads the
    // old position at this point.
    lineShow.onOutsidePosition(fen.split(" ")[0], moveUci);
    lastMoveUci = moveUci;
    const done = board.setPosition(fen, animate && !wasFirst);
    lineShow.onOutsideFlight(done);
    if (wasFirst) {
      settled = true;
      Promise.all([Promise.resolve(done), spriteReady]).catch(() => {}).then(() => resolveReady());
    }
    markMove(moveUci);
  }

  // Internal: moves the board without touching markers or the line-show
  // record, and returns the animation promise the public setPosition
  // swallows above. Used by the line show itself to step through PV frames
  // and to return to the recorded position.
  function setPlacement(placement, animate) {
    return board.setPosition(placement, animate);
  }

  function markMove(uci) {
    board.removeMarkers();
    for (const square of uciSquares(uci) ?? []) board.addMarker(MARKER_TYPE.frame, square);
  }

  function enableInput(yes) {
    if (lineShow.isRecordLive()) { lineShow.onOutsideInput(yes); return; }
    rawEnableInput(yes);
  }

  function rawEnableInput(yes) {
    if (yes === inputEnabled) return;
    inputEnabled = yes;
    if (yes) {
      // Disarm any handler the PositionEditor may have left active so the
      // library's internal guard doesn't throw "moveInput already enabled".
      board.disableMoveInput();
      board.enableMoveInput((event) => {
        if (event.type === INPUT_EVENT_TYPE.validateMoveInput) {
          const piece = event.piece || "";
          const toRank = event.squareTo.charAt(1);
          const isPromotion =
            piece.charAt(1) === "p" &&
            ((piece.charAt(0) === "w" && toRank === "8") ||
             (piece.charAt(0) === "b" && toRank === "1"));
          if (isPromotion) {
            // cm-chessboard's PromotionDialog uses a "*" event delegate that
            // fires the callback once per ancestor of the click target, so
            // guard against duplicate sends.
            let resolved = false;
            board.showPromotionDialog(event.squareTo, piece.charAt(0), (result) => {
              if (resolved) return;
              resolved = true;
              if (result && result.type === PROMOTION_DIALOG_RESULT_TYPE.pieceSelected) {
                const promo = result.piece.charAt(1);
                onMove(event.squareFrom + event.squareTo + promo);
              }
            });
            // Don't optimistically accept -- server broadcasts the final position.
            // Returning true would leave the pawn on the last rank under the dialog,
            // and the trailing mousedown re-hit-tests onto it, re-arming move input.
            return false;
          }
          const uci = event.squareFrom + event.squareTo;
          // Optimistic acceptance -- server validates and rebroadcasts position.
          onMove(uci);
          return true;
        }
        return true;
      }, myColor);
    } else {
      board.disableMoveInput();
    }
  }

  // Replaces the single arrow of `type`; a missing square just removes it.
  function setTypedArrow(type, fromUci, toUci) {
    if (lineShow.shouldRedirectArrows()) {
      lineShow.onOutsideArrows(type, fromUci && toUci ? [{ from: fromUci, to: toUci }] : []);
      return;
    }
    if (typeof board.removeArrows === "function") {
      board.removeArrows(type);
    }
    if (!fromUci || !toUci) return;
    addArrow(type, fromUci, toUci);
  }

  const isAiType = (type) => type === ARROW_TYPE.secondary || type === ARROW_TYPE.info;
  const isEngineType = (type) => type === ARROW_TYPE.default || [...rankArrowTypes.values()].includes(type);

  // an engine arrow under an AI arrow (pick or alternative) of the same move
  // would stack two translucent lines into an opaque one: the AI one wins
  function addArrow(type, from, to) {
    if (typeof board.addArrow !== "function") return;
    for (const other of board.getArrows(undefined, from, to)) {
      if (isEngineType(type) && isAiType(other.type)) return;
      if (isAiType(type) && isEngineType(other.type)) board.removeArrows(other.type, from, to);
    }
    board.addArrow(type, from, to);
  }

  // Two arrow types share one visual style (default) but differ by class
  // tag so each can be replaced independently -- own thinker vs opponent
  // (paired). Same color: arrows already differ by origin square; a
  // distinct color (esp. danger/red) would falsely read as an error.
  const setArrow = (fromUci, toUci) => setTypedArrow(ARROW_TYPE.default, fromUci, toUci);
  const setOpponentArrow = (fromUci, toUci) => setTypedArrow(ARROW_TYPE.success, fromUci, toUci);

  // AI agent's declared move; ARROW_TYPE.secondary, colored per board
  // style in styles.css (--sb-arrow-secondary) apart from the PV arrow.
  const setRecommendArrow = (fromUci, toUci) => setTypedArrow(ARROW_TYPE.secondary, fromUci, toUci);

  const setRankArrow = (rank, fromUci, toUci) => setTypedArrow(rankArrowType(rank), fromUci, toUci);

  // Engine-line arrows only (best line + numbered lines); the AI's
  // recommendation, alternatives and the opponent arrow stay.
  function clearAnalysisArrows() {
    setArrow(null, null);
    for (const type of rankArrowTypes.values()) setTypedArrow(type, null, null);
  }

  // Equally standard book alternatives beside the AI's pick;
  // ARROW_TYPE.info, colored per board style (--sb-arrow-alt).
  function setAlternativeArrows(ucis) {
    if (lineShow.shouldRedirectArrows()) {
      const pairs = (ucis || [])
        .map(uciSquares)
        .filter(Boolean)
        .map(([from, to]) => ({ from, to }));
      lineShow.onOutsideArrows(ARROW_TYPE.info, pairs);
      return;
    }
    if (typeof board.removeArrows === "function") {
      board.removeArrows(ARROW_TYPE.info);
    }
    for (const u of ucis || []) {
      const squares = uciSquares(u);
      if (squares) addArrow(ARROW_TYPE.info, ...squares);
    }
  }

  function clearArrows() {
    if (lineShow.shouldRedirectArrows()) { lineShow.onOutsideArrowsClear(); return; }
    if (typeof board.removeArrows === "function") board.removeArrows();
  }

  // Castling-corner squares (rook start squares) for highlight markers.
  const CASTLING_SQUARES = { wK: "h1", wQ: "a1", bK: "h8", bQ: "a8" };

  let editMode = false;
  let castlingRights = { wK: false, wQ: false, bK: false, bQ: false };
  let editPositionChangeCb = null;
  let positionEditorLoaded = false;

  function _applyCastlingMarkers() {
    board.removeMarkers(MARKER_TYPE.dot);
    for (const [right, square] of Object.entries(CASTLING_SQUARES)) {
      if (castlingRights[right]) {
        board.addMarker(MARKER_TYPE.dot, square);
      }
    }
  }

  function enterEditMode(onPositionChange, seed) {
    if (editMode) return;
    reveal();
    editMode = true;
    editPositionChangeCb = onPositionChange ?? null;
    if (seed && seed.castling) {
      castlingRights = { ...seed.castling };
    }
    // The editor's handler replaces play input: record it off, or a later
    // enableInput(false) (edit from play) would disable the editor.
    disarmInput();
    board.removeMarkers();
    if (!positionEditorLoaded) {
      positionEditorLoaded = true;
      // addExtension calls PositionEditor constructor which calls enableMoveInput.
      board.addExtension(PositionEditor, {
        autoSpecialMoves: false,
        onPositionChange: () => {
          if (!editMode) return;
          _applyCastlingMarkers();
          editPositionChangeCb?.();
        },
      });
    } else {
      const ext = board.getExtension(PositionEditor);
      ext.props.enabled = true;
      board.enableMoveInput(ext.moveInputHandler);
    }
    _applyCastlingMarkers();
  }

  function exitEditMode() {
    if (!editMode) return;
    editMode = false;
    editPositionChangeCb = null;
    castlingRights = { wK: false, wQ: false, bK: false, bQ: false };
    board.removeMarkers(MARKER_TYPE.dot);
    // A play input enabled earlier in the same update (exit to live) must
    // read as off once disabled here.
    disarmInput();
    if (positionEditorLoaded) {
      board.getExtension(PositionEditor).props.enabled = false;
    }
  }

  function toggleCastlingRight(right) {
    if (!editMode) return;
    castlingRights[right] = !castlingRights[right];
    _applyCastlingMarkers();
  }

  function getCastlingRights() {
    return { ...castlingRights };
  }

  // cm-chessboard's getPosition() returns ONLY the piece-placement field
  // ("rnbqkbnr/..."). The full 6-field FEN (with STM, castling, etc.) lives
  // in the server payload upstream.
  function getPiecePlacement() {
    return board.getPosition();
  }

  function cancelAnimations() {
    // Complete any running animation in place (the library's own end path --
    // target pieces drawn, positionsAnimationTask resolved, entry resolved)
    // before tearing down its queue, so no orphan rAF loop survives to
    // repaint a stale target over the fresh queue's first paint.
    const running = board.positionAnimationsQueue._runningAnimation;
    if (running) running.animationStep(Infinity);
    board.positionAnimationsQueue.destroy();
    board.positionAnimationsQueue = new PositionAnimationsQueue(board);
    _patchAnimationsQueue(board);
    board.setPosition(board.getPosition(), false);
    lineShow.onOutsideQueueReset();
  }

  function destroy() {
    // A board destroyed before its first position (e.g. an auto-closed
    // watch window) must not leave a reveal gate waiting on `ready`.
    reveal();
    lineShow.destroy();
    board.positionAnimationsQueue.destroy();
    board.destroy();
  }

  function forceResize() {
    // cm-chessboard has no public resize API; fall back to its private view.
    // Defensive: tolerate any future structural changes in the library.
    try {
      const v = board.view;
      if (v && typeof v.handleResize === "function") v.handleResize();
    } catch {
      // ignore -- worst case the board stays at the previous size until the
      // next genuine container resize.
    }
  }

  // While the line-show record is live, reads report the recorded state, not
  // the lock -- the AI preview snapshots this to restore after the tool
  // completes, and must not snapshot the show's artificial lock.
  function isInputEnabled() {
    const recorded = lineShow.getRecordedInput();
    return recorded !== null ? recorded : inputEnabled;
  }

  const lineShow = createLineShow({
    setPositionAnimated: setPlacement,
    markMove,
    getArrows: () => (typeof board.getArrows === "function" ? board.getArrows() : []),
    addArrow,
    clearArrows: () => { if (typeof board.removeArrows === "function") board.removeArrows(); },
    enableInputRaw: rawEnableInput,
    isInputEnabledRaw: () => inputEnabled,
    currentPlacement: getPiecePlacement,
    lastMoveUci: () => lastMoveUci,
    isEditing: () => editMode,
  });

  function playLine(frames, opts) { return lineShow.playLine(frames, opts); }
  function cancelLine() { lineShow.cancelLine(); }

  return {
    ready,
    setSide, setPosition, enableInput, isInputEnabled, forceResize, cancelAnimations, destroy,
    setArrow, setOpponentArrow, setRecommendArrow, setRankArrow, setAlternativeArrows, clearArrows,
    clearAnalysisArrows,
    enterEditMode, exitEditMode, toggleCastlingRight, getCastlingRights, getPiecePlacement,
    currentPlacement: getPiecePlacement, playLine, cancelLine,
  };
}
