// Dockable AI analysis prose window. Mirrors the UCI Log / Search Lines
// windows so it shares the same managed dock (with N-slot resize) in
// the play perspective.
//
// Opens on first chunk, appends every `ai_info` delta, finishes when
// payload carries done=true (and shows a "cancelled" marker if done &&
// cancelled). Lifecycle (open/close on Analyze click, restore on
// perspective remount) is driven by play.js -- this module only owns
// the dom inside the window.

import { createDockableWindow, DOCK_ORDER, getPvLineBoard, isMobileLayout, PV_TABLE_TITLE } from "./play-dock-windows.js";
import { APP_EVT } from "./app-events.js";
import { SIDE_LABEL } from "./chess-consts.js";
import { SHOWABLE_TOOLTIP } from "./pv-table.js";
import { pvFrames } from "./pv-walk.js";
import { FEN } from "../vendor/cm-chessboard/src/model/Position.js";
import {
  AUTOSCROLL_SLACK_PROSE_PX,
  isObject,
  isPinnedToBottom,
  markSelectable,
  scrollToBottom,
} from "./wb-utils.js";
import { MIDDOT_SEP } from "./text-utils.js";
import { isRemote } from "./role.js";
import { STORAGE_KEY } from "./storage-keys.js";
import { loadRaw, saveRaw } from "./storage.js";
import { formatElapsed, MS_PER_SECOND } from "./time-format.js";
import {
  deepLink,
  openSettings,
  SETTINGS_TAB_ANALYSIS,
  settingsLink,
  errorActionsFor,
  buildToastActionButton,
} from "./dialogs.js";

const GEO_KEY       = STORAGE_KEY.AI_GEO;
const WIN_STATE_KEY = STORAGE_KEY.AI_WIN_STATE;
const DOCKED_KEY    = STORAGE_KEY.AI_DOCKED;
const FADE_KEY      = STORAGE_KEY.AI_FADE;
// Last model (and effort) shown in the panel title. Pinned at
// analyze-start; reload restores so the title reflects what last ran, not
// what is currently selected in Settings.
const TITLE_MODEL_KEY = STORAGE_KEY.AI_TITLE_MODEL;

export const AI_STATE = Object.freeze({
  IDLE: "idle", WAITING: "waiting", ENGINE: "engine", DONE: "done",
});

// Status text shown next to a spinner while a turn is in flight. The
// LLM may take seconds (model latency + engine tool calls) before any
// prose lands; without this, an empty panel reads as "stuck". Keep
// the wording short -- the panel is narrow.
const STATUS_TEXT = {
  [AI_STATE.IDLE]: "",
  [AI_STATE.WAITING]: "Analyzing...",
  [AI_STATE.ENGINE]: "Running engine search...",
  [AI_STATE.DONE]: "Analysis Done",
};

// Sticky open/closed pref for the Thinking disclosure block.
const THINKING_OPEN_KEY = STORAGE_KEY.AI_THINKING_OPEN;
const THINKING_OPEN_ON = "1";
const THINKING_OPEN_OFF = "0";

// Compact token count for the status ticker (Claude Code style):
// 982, 14.2k, 1.3M.
const TOKENS_PER_K = 1000;
const TOKENS_PER_M = 1000000;

function fmtTokensCompact(n) {
  if (n >= TOKENS_PER_M) return `${(n / TOKENS_PER_M).toFixed(1)}M`;
  if (n >= TOKENS_PER_K) return `${(n / TOKENS_PER_K).toFixed(1)}k`;
  return String(n);
}

// Per-provider billing ratios relative to the input-token price, for
// the effective-input figure -- ratios, not dollar prices, so they
// don't drift per model. Anthropic: cache reads 0.1x, writes (5-minute
// TTL) 1.25x. Gemini: implicit-cache reads ~0.25x, writes free.
// OpenAI (GPT-5.6+, default 30-minute lifetime): reads 0.1x (0.05x on
// some GPT-6 models), writes 1.25x. Grok: automatic prompt caching reads
// ~0.25x on flagship Grok 4.6/4.7 (0.1x-0.25x across models), writes free.
// Providers not listed (or unknown) show raw counts without eff-in.
const EFF_IN_WEIGHTS = {
  anthropic: { read: 0.1, write: 1.25 },
  gemini: { read: 0.25, write: 0 },
  grok: { read: 0.25, write: 0 },
  openai: { read: 0.1, write: 1.25 },
};

// Terminal breakdown line, e.g. "tokens: 12,340 in (11,020 cached) - 1,846
// out - ~2.6k eff. in". "in" is the full prompt volume (uncached + cache
// reads + cache writes); "eff. in" is that volume weighted by the
// provider's billing ratios -- what the input side actually cost in
// input-priced tokens. Cache + eff-in figures appear only when caching
// was active AND the provider's ratios are known.
function fmtUsageSummary(u, provider) {
  const cached = u.cache_read_input_tokens || 0;
  const written = u.cache_creation_input_tokens || 0;
  const fresh = u.input_tokens || 0;
  const inTotal = fresh + cached + written;
  const out = u.output_tokens || 0;
  const inPart = cached > 0
    ? `${inTotal.toLocaleString()} in (${cached.toLocaleString()} cached)`
    : `${inTotal.toLocaleString()} in`;
  let line = `tokens: ${inPart}${MIDDOT_SEP}${out.toLocaleString()} out`;
  const weights = EFF_IN_WEIGHTS[provider];
  if (weights && (cached > 0 || written > 0)) {
    const effective = Math.round(
      fresh + written * weights.write + cached * weights.read
    );
    line += `${MIDDOT_SEP}~${fmtTokensCompact(effective)} eff. in`;
  }
  return line;
}

function usageTotal(u) {
  return (u.input_tokens || 0) + (u.output_tokens || 0)
    + (u.cache_read_input_tokens || 0) + (u.cache_creation_input_tokens || 0);
}

// Label shown on the Thinking disclosure summary while a round's
// thinking stream is still arriving. Swapped to "Thought for Ns" once
// any non-thinking chunk lands (prose delta or tool call), since that's
// the signal the model finished thinking for this round.
const THINKING_LABEL_ACTIVE = "Thinking";
const THINKING_LABEL_DONE_PREFIX = "Thought for ";

// Panel DOM classes shared between builders and selectors.
const IS_ACTIVE_CLASS = "is-active";
const ERROR_CLASS = "play-ai-error";
const PROSE_CLASS = "play-ai-prose";
const REVISION_CLASS = "play-ai-revision";
const REVISION_SUMMARY_CLASS = "play-ai-revision-summary";
const REVISION_BODY_CLASS = "play-ai-revision-body";
const TOOL_CALL_CLASS = "play-ai-tool-call";
const TOOL_HEAD_CLASS = "play-ai-tool-head";
const TOOL_DOT_CLASS = "play-ai-tool-dot";
const TOOL_CHILDREN_CLASS = "play-ai-tool-children";
const TOOL_DETAILS_BODY_CLASS = "play-ai-tool-details-body";
const ROUNDCAP_CLASS = "play-ai-roundcap";
const LINE_LINK_CLASS = "play-ai-line-link";
const LINE_LINK_PLAYABLE_CLASS = "play-ai-line-link-playable";
const LINE_LINK_PLAYING_CLASS = "play-ai-line-link-playing";

// Server-side agent tool names.
const TOOL = Object.freeze({
  ANALYZE: "analyze",
  TOP_MOVES: "top_moves",
  PIECE_AT: "piece_at",
  VALIDATE_MOVE: "validate_move",
  RECOMMEND_MOVE: "recommend_move",
  MATERIAL: "material",
  TACTICS: "tactics",
  DELEGATE: "delegate",
  REPORT_LINE: "report_line",
  RELATED_OPENINGS: "related_openings",
  POSITION_JUDGE: "position_judge",
  PLAY_OUT: "play_out",
  TEST_AIM: "test_aim",
  PLAN: "plan",
  RUN_SCRIPT: "run_script",
  // Progress steps of recommend_move's check, nested under its row: which
  // search the board arrow and Search Lines are showing right now.
  ENGINE_BEST: "engine_best",
  SEARCH_MOVE: "search_move",
});

// Per-tool dot class (tool identity color; also scopes verdict/cleared badges).
function toolDotClass(name) {
  return `${TOOL_DOT_CLASS}-${name}`;
}

function toolCallStateClass(state) {
  return `${TOOL_CALL_CLASS}-${state}`;
}

// The row's own dot, not a nested child row's.
function hasOwnDot(line, dotClass) {
  return !!line.querySelector(`:scope > .${TOOL_HEAD_CLASS} > .${dotClass}`);
}

function readThinkingOpen() {
  return loadRaw(THINKING_OPEN_KEY) === THINKING_OPEN_ON;
}

function writeThinkingOpen(open) {
  saveRaw(THINKING_OPEN_KEY, open ? THINKING_OPEN_ON : THINKING_OPEN_OFF);
}

function trimTrailingWhitespace(el) {
  // Strip trailing whitespace from the element's last text node, then
  // drop trailing text nodes that became empty. Lets CSS :empty kick
  // in for ws-only content.
  if (!el) return;
  while (el.lastChild && el.lastChild.nodeType === Node.TEXT_NODE) {
    const trimmed = el.lastChild.nodeValue.replace(/\s+$/, "");
    if (trimmed) {
      el.lastChild.nodeValue = trimmed;
      return;
    }
    el.removeChild(el.lastChild);
  }
}

function buildBody() {
  const root = document.createElement("div");
  root.className = "play-ai-body";

  // Status line: spinner + text, hidden until a turn starts. Lives
  // above the rounds so they can stream in below without jumping.
  const status = document.createElement("div");
  status.className = "play-ai-status";
  status.hidden = true;
  const spinner = document.createElement("wa-spinner");
  spinner.className = "spinner-accent";
  root._spinner = spinner;
  const statusText = document.createElement("span");
  statusText.className = "play-ai-status-text";
  // Token ticker: cumulative turn usage, updated per provider round
  // (Claude Code style). Empty until the provider reports usage.
  const statusTokens = document.createElement("span");
  statusTokens.className = "play-ai-status-tokens";
  // Elapsed timer: ticks while the turn runs, frozen at the total on done.
  const statusTime = document.createElement("span");
  statusTime.className = "play-ai-status-time";
  const statusMeta = document.createElement("span");
  statusMeta.className = "play-ai-status-meta";
  statusMeta.append(statusTime, statusTokens);
  status.append(spinner, statusText, statusMeta);

  // Scroll wrapper. Holds rounds + terminal; the status header above
  // it stays put because only this wrapper scrolls.
  const scroll = document.createElement("div");
  scroll.className = "play-ai-scroll";

  const rounds = document.createElement("div");
  rounds.className = "play-ai-rounds";

  const terminal = document.createElement("div");
  terminal.className = "play-ai-terminal";

  scroll.append(rounds, terminal);
  root.append(status, scroll);

  root._hoveredTarget = null;
  scroll.addEventListener("mouseover", ev => {
    root._hoveredTarget = ev.target;
  });
  scroll.addEventListener("mouseleave", () => {
    root._hoveredTarget = null;
  });
  wireLineLinks(scroll);

  // Select the hovered block (tool detail / error / prose), falling
  // back to the current round's prose paragraph.
  markSelectable(root, { target: () => {
    const hovered = root._hoveredTarget;
    const detailPre = hovered?.closest(`.${TOOL_DETAILS_BODY_CLASS}`);
    const errorBlock = hovered?.closest(`.${ERROR_CLASS}`);
    const prosePara = hovered?.closest(`.${PROSE_CLASS}`);
    return (detailPre && !detailPre.hidden)
      ? detailPre
      : errorBlock
      ?? prosePara
      ?? root._roundPanels.get(root._currentRound)?.para;
  } });

  root._status = status;
  root._statusText = statusText;
  root._statusTokens = statusTokens;
  root._statusTime = statusTime;
  root._scroll = scroll;
  root._rounds = rounds;
  root._terminal = terminal;
  // Map roundIndex -> {panel, thinking:{details,body}, tools, para,
  //   revision, hasProse}. Built lazily on first event per round.
  root._roundPanels = new Map();
  root._currentRound = null;
  // tool_use_id -> tool-call line DOM node, so a failure event can
  // mark the exact row by id (not by tool name or position).
  root._toolCallNodes = new Map();
  // Dispatched rows with no result yet, in dispatch order: the last one
  // owns the search the board shows (see showAiSearchMove).
  root._runningRows = [];
  return root;
}

function buildRoundPanel() {
  const panel = document.createElement("section");
  panel.className = "play-ai-round";
  // Timeline: Thinking + tool calls share one container so a single
  // CSS left rule connects them visually. Prose is outside the
  // timeline so it isn't crossed by the rule.
  const timeline = document.createElement("div");
  timeline.className = "play-ai-timeline";
  const details = document.createElement("details");
  details.className = "play-ai-thinking";
  const summary = document.createElement("summary");
  summary.textContent = THINKING_LABEL_ACTIVE;
  const thinkBody = document.createElement("div");
  thinkBody.className = "play-ai-thinking-body";
  details.append(summary, thinkBody);
  details.hidden = true;
  const tools = document.createElement("div");
  tools.className = "play-ai-tools";
  timeline.append(details, tools);
  const para = document.createElement("p");
  para.className = PROSE_CLASS;
  // Revision: a collapsible that folds away prose the AI corrected. The
  // summary carries a self-correction line; the body holds the struck-through
  // flawed prose.
  const revision = document.createElement("details");
  revision.className = REVISION_CLASS;
  revision.hidden = true;
  const revisionSummary = document.createElement("summary");
  revisionSummary.className = REVISION_SUMMARY_CLASS;
  const revisionBody = document.createElement("div");
  revisionBody.className = REVISION_BODY_CLASS;
  revision.append(revisionSummary, revisionBody);
  panel.append(timeline, para, revision);
  return {
    panel,
    thinking: { details, summary, body: thinkBody },
    tools, para,
    revision: { details: revision, summary: revisionSummary, body: revisionBody },
    hasProse: false,
    hasThinking: false,
    thinkingStartedAt: 0,
    thinkingDurationMs: 0,
  };
}

function freezeThinkingLabel(entry, serverMs = null) {
  // Snap "Thinking" -> "Thought for Ns" on the first non-thinking chunk.
  // Idempotent. Prefer serverMs (rides the event, correct on replay);
  // fall back to the local Date.now() delta when absent.
  if (!entry || !entry.hasThinking || entry.thinkingDurationMs > 0) return;
  const elapsedMs = Number.isFinite(serverMs)
    ? serverMs
    : entry.thinkingStartedAt
    ? Date.now() - entry.thinkingStartedAt
    : 0;
  entry.thinkingDurationMs = Math.max(1, elapsedMs);
  entry.thinking.summary.textContent =
    `${THINKING_LABEL_DONE_PREFIX}${formatThinkingDuration(entry.thinkingDurationMs)}`;
  entry.thinking.summary.classList.remove(IS_ACTIVE_CLASS);
}

// formatElapsed, but rounded and at least 1s, so sub-second flashes don't
// read as "0s".
function formatThinkingDuration(ms) {
  return formatElapsed(Math.max(1, Math.round(ms / MS_PER_SECOND)) * MS_PER_SECOND);
}

function ensureRoundPanel(root, roundIndex) {
  let entry = root._roundPanels.get(roundIndex);
  if (entry) return entry;
  // Collapse the previously-current round's thinking; the new round
  // takes the sticky-pref slot. Also freeze its summary label: the
  // model has demonstrably moved on, so "Thinking ..." would just
  // sit there spinning forever on rounds that had no prose/tool
  // chunk to trigger the freeze.
  if (root._currentRound !== null) {
    const prev = root._roundPanels.get(root._currentRound);
    if (prev) {
      prev.thinking.details.open = false;
      freezeThinkingLabel(prev);
    }
  }
  entry = buildRoundPanel();
  // New round is the "current" one -- its thinking honors the sticky
  // pref. (Older rounds always default closed.)
  entry.thinking.details.open = readThinkingOpen();
  entry.thinking.details.addEventListener("toggle", () => {
    // Only persist the pref when toggling the round that's still
    // current; old-round toggles are explicit user inspection and
    // shouldn't change the default for new turns.
    if (root._currentRound === roundIndex) {
      writeThinkingOpen(entry.thinking.details.open);
    }
  });
  root._rounds.append(entry.panel);
  root._roundPanels.set(roundIndex, entry);
  root._currentRound = roundIndex;
  return entry;
}

function formatToolArgs(input) {
  // Compact one-line summary of the args. The full payload lives in
  // the transcript; the panel just needs a glanceable label.
  if (!input || typeof input !== "object") return "";
  const pairs = Object.entries(input).map(([k, v]) => {
    const s = typeof v === "string" ? v : JSON.stringify(v);
    return `${k}=${s}`;
  });
  return pairs.join(", ");
}

// Each tool maps to a few interchangeable phrasings so the panel doesn't
// repeat the same label on every call; pickVariant() rotates through them.
const TOOL_FRIENDLY_LABELS = {
  [TOOL.ANALYZE]:        ["Analyzing position", "Studying the position", "Weighing the position", "Assessing", "Grasping the situation", "Navel-gazing", "Dubito ergo cogito"],
  [TOOL.TOP_MOVES]:      [
    "Finding copacetic moves", "Triangulating", "Scoping out top moves", "Brainstorming",
    "Smelling own ideas", "Scheming", "Conjuring power moves", "Crop-circling",
    "Deploying analytical probes",
  ],
  [TOOL.PIECE_AT]:       ["Checking", "Eyeing", "Zooming in on", "Targeting"],
  [TOOL.VALIDATE_MOVE]:  ["Validating move", "Double-checking the move", "Confirming the move"],
  [TOOL.RECOMMEND_MOVE]: ["Picking move", "Choosing a move", "Selecting a move", "Sussing out"],
  [TOOL.MATERIAL]:       ["Counting material", "Tallying material", "Weighing material"],
  [TOOL.TACTICS]:        ["Spotting pins and forks", "Eyeing pins and forks", "Sniffing out tactics"],
  [TOOL.DELEGATE]:       ["Verifying line", "Double-checking the play", "Reviewing the plan", "Simulating", "Fathoming", "Choreographing"],
  [TOOL.REPORT_LINE]:    ["Checking line", "Reviewing the line", "Going over the idea", "Ascertaining"],
  [TOOL.RELATED_OPENINGS]: ["Comparing openings", "Cross-checking openings", "Matching openings"],
  [TOOL.POSITION_JUDGE]: ["Checking position claims", "Fact-checking the position", "Verifying the claims"],
  [TOOL.PLAY_OUT]:       ["Playing out an idea", "Trying an idea", "Testing an idea"],
  [TOOL.TEST_AIM]:       ["Can they stop it?", "Looking for a defense", "Challenging the plan", "Does it hold up?", "Seeking a refutation", "Anticipating the reply"],
  [TOOL.PLAN]:           ["Consulting the plan", "Recalling the strategy", "Reviewing the plan"],
  [TOOL.RUN_SCRIPT]:     ["Running a script", "Chaining ideas", "Working through a script"],
};

// Tools whose label shows the actual move under consideration ("Considering
// Nd3"). Maps the tool to its verb variants; the move SAN from input.move is
// appended.
const MOVE_TOOL_VERBS = {
  [TOOL.RECOMMEND_MOVE]: ["Considering", "Weighing", "Contemplating", "Ratiocinating over", "Projecting", "Ruminating on", "Deliberating over", "Cogitating on"],
  [TOOL.VALIDATE_MOVE]:  ["Validating", "Probing", "Confirming", "Vetting", "Scrutinizing", "Examining", "Appraising"],
  [TOOL.DELEGATE]:       ["Verifying", "Double-checking", "Reviewing", "War-gaming", "Gaming out", "Crystal-balling"],
  [TOOL.PLAY_OUT]:       ["Playing out", "Trying", "Testing", "Following", "Tracing", "Unfolding", "Extending"],
};

// Tools whose label lists the candidates from input.moves ("Comparing Bb5,
// d4"): their searches put those moves on the board.
const MOVES_TOOL_VERBS = {
  [TOOL.TOP_MOVES]: ["Scoping out", "Sizing up", "Comparing", "Weighing up", "Lining up"],
};
const MOVES_SEPARATOR = ", ";

function inputMoves(input) {
  const moves = Array.isArray(input?.moves) ? input.moves : [];
  return moves
    .filter((m) => typeof m === "string" && m.trim())
    .map((m) => m.trim())
    .join(MOVES_SEPARATOR);
}

// The dominance check's two steps share one metaphor: the baseline search
// (the engine's own best) sets the standard, the candidate is measured
// against it. Each pair is [baseline, candidate]; "{}" is the move slot. One
// pick per check, keyed on the parent row, so the two rows always match.
const CHECK_STEP_PAIRS = [
  ["Setting the bar",        "Seeing if {} clears the bar"],
  ["Consulting the oracle",  "Putting {} to the oracle"],
  ["Finding the main line",  "Testing {} against the main line"],
];
const CHECK_STEP_SLOT = "{}";
const CHECK_STEP_INDEX = { [TOOL.ENGINE_BEST]: 0, [TOOL.SEARCH_MOVE]: 1 };
// parent row (the recommend_move line) -> its pair; the baseline step picks,
// the candidate step reuses. Cleared with the tool-call node index.
const checkStepPairs = new Map();

// True for a tool's progress step (a nested row the server reports), not a
// tool call of its own.
export function isAiProgressStep(name) {
  return name in CHECK_STEP_INDEX;
}

function checkStepLabel(name, input, parent) {
  const slot = CHECK_STEP_INDEX[name];
  if (slot === undefined) return null;
  let pair = parent ? checkStepPairs.get(parent) : null;
  if (!pair) {
    pair = pickVariant(CHECK_STEP_PAIRS);
    if (parent) checkStepPairs.set(parent, pair);
  }
  const move = input && typeof input.move === "string" ? input.move.trim() : "";
  return pair[slot].replace(CHECK_STEP_SLOT, move);
}

// Last variant index handed out per variants array (keyed by array identity,
// so TOOL_FRIENDLY_LABELS and MOVE_TOOL_VERBS entries for the same tool name
// cycle independently). Cleared in resetAi() so a new analysis run doesn't
// carry bias from the previous one.
const toolLabelLastIndex = new Map();

// Random pick that excludes the immediately-previous variant, so the same
// label never shows twice in a row without falling into a predictable cycle.
function pickVariant(variants) {
  if (variants.length === 1) return variants[0];
  const last = toolLabelLastIndex.get(variants);
  let idx;
  do {
    idx = Math.floor(Math.random() * variants.length);
  } while (idx === last);
  toolLabelLastIndex.set(variants, idx);
  return variants[idx];
}

const ANALYSIS_WINDOW_TITLE = "Analysis";

// Default floating geometry (px).
const DEFAULT_WIN_W = 380;
const DEFAULT_WIN_H = 300;
const DEFAULT_WIN_Y = 100;

// Expanded tool-call detail rows: the call under IN, the result under OUT.
const IO_TAG_IN = "IN";
const IO_TAG_OUT = "OUT";

function buildIoRow(tag, text) {
  const row = document.createElement("div");
  row.className = "play-ai-tool-io";
  const tagEl = document.createElement("span");
  tagEl.className = "play-ai-tool-io-tag";
  tagEl.textContent = tag;
  const pre = document.createElement("pre");
  pre.className = "play-ai-tool-io-text";
  pre.textContent = text;
  row.append(tagEl, pre);
  return { row, pre };
}

function formatToolOutput(output) {
  return typeof output === "string" ? output : JSON.stringify(output);
}

function friendlyToolLabel(name, input, parent = null) {
  const step = checkStepLabel(name, input, parent);
  if (step !== null) return step;
  const move = input && typeof input.move === "string" ? input.move.trim() : "";
  const verbs = MOVE_TOOL_VERBS[name];
  if (verbs && move) return `${pickVariant(verbs)} ${move}`;
  const listVerbs = MOVES_TOOL_VERBS[name];
  const moves = listVerbs ? inputMoves(input) : "";
  if (moves) return `${pickVariant(listVerbs)} ${moves}`;
  const labels = TOOL_FRIENDLY_LABELS[name];
  if (name === TOOL.PIECE_AT) {
    const square = input && typeof input.square === "string" ? input.square.trim() : "";
    if (square) return `${pickVariant(labels)} ${square}`;
  }
  return labels ? pickVariant(labels) : name;
}

let userCloseHandler = null;
let reanalyzeHandler = null;

// Title-bar custom actions. className must be unique so the factory's
// post-mount lookup in floating mode does not collide with body content.
const TITLE_ACTIONS = [
  {
    className: "play-ai-reanalyze-ctrl",
    title: "Re-analyze",
    onClick: () => { if (reanalyzeHandler) reanalyzeHandler(); },
  },
];

// Mobile inline host (set by play.js on mount). On phones the dock column is
// hidden and floating chrome is unusable, so the panel mounts here, stacked
// below the board. See createDockableWindow's inline placement.
let inlineEl = null;

const inst = createDockableWindow({
  title: ANALYSIS_WINDOW_TITLE,
  className: "sturddle-wb-ai",
  geoKey: GEO_KEY,
  winStateKey: WIN_STATE_KEY,
  dockedKey: DOCKED_KEY,
  fadeKey: FADE_KEY,
  inkKey: STORAGE_KEY.AI_INK,
  defaultW: () => DEFAULT_WIN_W,
  defaultH: DEFAULT_WIN_H,
  defaultY: () => DEFAULT_WIN_Y,
  build(_events, { setActions }) {
    setActions(isRemote() ? [] : [{ label: SETTINGS_MENU_LABEL, run: openAiSettings }]);
    return buildBody();
  },
  dockOrder: DOCK_ORDER.AI_ANALYSIS,
  railDockable: true,
  // play.js opens it (analysis start, replay, engine-only stand-in);
  // restoreDebugWindows reopening it on load would leave it blank.
  selfManaged: true,
  getInlineEl: () => inlineEl,
  closable: true,
  onUserClose: () => {
    if (userCloseHandler) userCloseHandler();
  },
  titleActions: TITLE_ACTIONS,
});

export function setAiInlineHost(el) {
  inlineEl = el || null;
}

export function setOnUserCloseAi(fn) {
  userCloseHandler = fn;
}

export function setOnReanalyzeAi(fn) {
  reanalyzeHandler = fn;
}

// "Answer now" on a live recommend_move row: the handler asks the server to
// stop the final check and ship its best line so far; resolves true when it
// did (or already had), false when there is nothing to stop yet, null when
// the request failed (already toasted). The button stays on false / null.
const ANSWER_NOW_CLASS = "play-ai-answer-now";
const ANSWER_NOW_LABEL = "Answer now";
const ANSWER_NOW_NOT_YET = "Answer now (not yet)";
const ANSWER_NOW_STOPPING = "Stopping...";
let answerNowHandler = null;

export function setOnAnswerNow(fn) {
  answerNowHandler = fn;
}

function addAnswerNow(line) {
  // compact, like the rows' other inline actions (buildToastActionButton)
  const btn = buildToastActionButton({
    label: ANSWER_NOW_LABEL,
    onClick: async () => {
      if (!answerNowHandler) return;
      btn.disabled = true;
      const stopped = await answerNowHandler();
      if (stopped) {
        btn.textContent = ANSWER_NOW_STOPPING;
        return;
      }
      btn.disabled = false;
      if (stopped === false) btn.textContent = ANSWER_NOW_NOT_YET;
    },
  });
  btn.classList.add(ANSWER_NOW_CLASS);
  line._head.append(btn);
  line._answerNow = btn;
}

function removeAnswerNow(line) {
  line._answerNow?.remove();
  line._answerNow = null;
}

const titleFor = (label) => (label ? `${ANALYSIS_WINDOW_TITLE} (${label})` : ANALYSIS_WINDOW_TITLE);

// `effort`: the reasoning effort in force, "" where none applies.
export function setAiTitle(modelName, effort = "") {
  const label = modelName ? [modelName, effort && `${effort} effort`].filter(Boolean).join(" \u00b7 ") : "";
  inst.setTitle(titleFor(label));
  saveRaw(TITLE_MODEL_KEY, label || null);
}

// Restore the last-run title on module load so a page reload does not
// reset the panel to the bare "Analysis" label.
const saved = loadRaw(TITLE_MODEL_KEY);
if (saved) inst.setTitle(titleFor(saved));

export function openAi() {
  if (inst.mounted) return;
  inst.toggle(null);
}

export function closeAi() {
  inst.close();
}

export function isAiOpen() {
  return inst.mounted;
}

const ENGINE_ONLY_LEAD = "See ";
const ENGINE_ONLY_TAIL = " for details.";
const ENGINE_ONLY_AI_HINT = " For AI analysis and commentary, choose a provider in ";
// The window's right-click entry: it opens a dialog.
const SETTINGS_MENU_LABEL = "Settings...";
const ENGINE_ONLY_CLASS = "play-ai-engine-only";
const VERDICT_SEP = "\n\n";

function openAiSettings() {
  openSettings(SETTINGS_TAB_ANALYSIS);
}

// The stand-in's verdict span; non-null also marks the panel engine-only.
let verdictEl = null;
// What it says: the best line's standing, then its first move.
let engineVerdict = null;
let engineBestMove = null;

// Engine-only stand-in body, spinner on until Stop; resetAi() clears it.
// Phones skip it (inline below the board, it costs scarce height), but
// still drop a prior AI run's panel. showLines opens or reveals Search Lines.
export function openAiEngineOnly(showLines, elapsedMs) {
  if (isMobileLayout()) {
    if (inst.mounted) inst.close();
    return;
  }
  setAiTitle("");
  openAi();
  resetAi(elapsedMs);
  setAiStatus(AI_STATE.ENGINE);
  const note = document.createElement("p");
  note.className = ENGINE_ONLY_CLASS;
  verdictEl = document.createElement("span");
  setEngineVerdict(null);
  note.append(verdictEl, ENGINE_ONLY_LEAD, deepLink(PV_TABLE_TITLE, showLines), ENGINE_ONLY_TAIL);
  // Remote clients can't open Settings.
  if (!isRemote()) note.append(ENGINE_ONLY_AI_HINT, settingsLink(SETTINGS_TAB_ANALYSIS), ".");
  inst.body?._rounds.append(note);
}

export function isAiEngineOnly() {
  return inst.mounted && !!verdictEl;
}

function renderEngineVerdict() {
  const text = [engineVerdict, engineBestMove].filter(Boolean).join(" ");
  verdictEl.textContent = text ? text + VERDICT_SEP : "";
}

// Engine-only stand-in verdict, the server's line for the best score; null
// (a new search) clears the best move too.
export function setEngineVerdict(text) {
  if (!isAiEngineOnly()) return;
  engineVerdict = text;
  if (text === null) engineBestMove = null;
  renderEngineVerdict();
}

// Engine-only stand-in best move, next to the verdict.
export function setEngineBestMove(san, side) {
  if (!isAiEngineOnly() || !san) return;
  engineBestMove = `The best move for ${SIDE_LABEL[side]} is ${san}.`;
  renderEngineVerdict();
}

// The actual scroller is the inner .play-ai-scroll wrapper; the
// host bodies (wb.body / .dock-slot-body) are overflow:hidden so the
// status header above the wrapper stays put.
function withStickyBottom(fn) {
  if (!inst.body) return;
  const scroller = inst.body._scroll;
  const pinned = isPinnedToBottom(scroller, AUTOSCROLL_SLACK_PROSE_PX);
  fn();
  if (pinned) scrollToBottom(scroller);
}

// Status-line elapsed timer. performance.now() anchor of elapsed 0;
// the interval re-renders once a second and stops itself once the
// window is gone.
const ELAPSED_TICK_MS = 1000;
let elapsedAnchor = 0;
let elapsedTimer = null;

function renderElapsed(ms) {
  if (inst.body) inst.body._statusTime.textContent = formatElapsed(ms);
}

function stopElapsedTimer() {
  clearInterval(elapsedTimer);
  elapsedTimer = null;
}

function tickElapsed() {
  if (!inst.mounted) { stopElapsedTimer(); return; }
  renderElapsed(performance.now() - elapsedAnchor);
}

// (Re)start the timer at `elapsedMs` -- 0 for a fresh run, the server's
// figure when rehydrating one already in flight.
function startAiElapsed(elapsedMs) {
  stopElapsedTimer();
  elapsedAnchor = performance.now() - elapsedMs;
  tickElapsed();
  elapsedTimer = setInterval(tickElapsed, ELAPSED_TICK_MS);
}

// Freeze at the server's total when given, else wherever it stands.
function freezeAiElapsed(totalMs) {
  const live = elapsedTimer !== null;
  stopElapsedTimer();
  if (Number.isFinite(totalMs)) renderElapsed(totalMs);
  else if (live) renderElapsed(performance.now() - elapsedAnchor);
}

export function resetAi(elapsedMs = 0) {
  takeThinking();
  if (!inst.body) return;
  inst.body._rounds.textContent = "";
  inst.body._terminal.textContent = "";
  inst.body._statusTokens.textContent = "";
  startAiElapsed(elapsedMs);
  inst.body._roundPanels.clear();
  inst.body._toolCallNodes.clear();
  inst.body._runningRows.length = 0;
  checkStepPairs.clear();
  inst.body._currentRound = null;
  toolLabelLastIndex.clear();
  verdictEl = null;
  setAiStatus(AI_STATE.WAITING);
}

// Cumulative turn usage from ai_usage events. Idempotent (overwrites
// with the latest totals), which is exactly what replay re-dispatch
// needs. The ticker counts output tokens only -- Claude Code semantics
// (tokens the model generated, not the re-sent prefix); the full
// input/cache accounting lands in the terminal slot on done.
export function setAiUsage(usage) {
  if (!inst.body || !usage) return;
  const out = usage.output_tokens || 0;
  inst.body._statusTokens.textContent =
    out > 0 ? `${fmtTokensCompact(out)} token${out === 1 ? "" : "s"}` : "";
}

// Delta-less thinking event carrying only a server duration, for a round
// whose thinking no prose/tool event surfaced (see _ThinkTimer.flush_ms).
export function freezeAiThinking(roundIndex = 0, thinkingMs = null) {
  flushThinking();
  if (!inst.body) return;
  const entry = inst.body._roundPanels.get(roundIndex);
  if (entry) freezeThinkingLabel(entry, thinkingMs);
}

// thinking streams per token and each append forces layout twice (sticky
// read + scroll write), starving input handlers. queue deltas, apply once
// per frame; other round mutators flush first to keep event order.
let pendingThinking = [];
let thinkingFrame = 0;

function takeThinking() {
  cancelAnimationFrame(thinkingFrame);
  thinkingFrame = 0;
  const batch = pendingThinking;
  pendingThinking = [];
  return batch;
}

function flushThinking() {
  const batch = takeThinking();
  if (!batch.length) return;
  withStickyBottom(() => {
    for (const { round, text } of batch) applyThinking(text, round);
  });
}

export function appendAiThinking(text, roundIndex = 0) {
  if (!inst.body || !text) return;
  const last = pendingThinking.at(-1);
  if (last?.round === roundIndex) last.text += text;
  else pendingThinking.push({ round: roundIndex, text });
  thinkingFrame ||= requestAnimationFrame(flushThinking);
}

function applyThinking(text, roundIndex) {
  const entry = ensureRoundPanel(inst.body, roundIndex);
  // Drop leading whitespace until the first non-ws char arrives, so a
  // model that opens with " \n" doesn't show an empty Thinking pane;
  // trailing whitespace waits for more text, so the pane never ends blank.
  const raw = entry.hasThinking ? (entry.thinkingWs ?? "") + text : text.replace(/^\s+/, "");
  const out = raw.replace(/\s+$/, "");
  entry.thinkingWs = raw.slice(out.length);
  if (!out) return;
  if (!entry.hasThinking) {
    entry.thinkingStartedAt = Date.now();
    entry.thinking.summary.classList.add(IS_ACTIVE_CLASS);
  }
  entry.hasThinking = true;
  entry.thinking.details.hidden = false;
  entry.thinking.body.append(document.createTextNode(out));
}

export function appendAiToolCall({
  round = 0, name, input, toolUseId, parentToolUseId = null, thinkingMs = null,
  stoppable = false,
}) {
  flushThinking();
  if (!inst.body || !name) return;
  withStickyBottom(() => {
    const line = document.createElement("div");
    line.className = TOOL_CALL_CLASS;
    // Verifier-origin calls nest under their "Verifying line" (delegate)
    // row so the user sees them as that check's work, not the narrator's.
    // Fall back to the round panel if the parent row isn't found.
    let container = null;
    let parent = null;
    if (parentToolUseId) {
      parent = inst.body._toolCallNodes.get(parentToolUseId) ?? null;
      if (parent) {
        let children = parent.querySelector(`.${TOOL_CHILDREN_CLASS}`);
        if (!children) {
          children = document.createElement("div");
          children.className = TOOL_CHILDREN_CLASS;
          parent.append(children);
        }
        container = children;
      }
    }
    if (!container) {
      const entry = ensureRoundPanel(inst.body, round);
      freezeThinkingLabel(entry, thinkingMs);
      container = entry.tools;
    }
    // Dot/label/arrow live in a one-line head; a long label truncates with an
    // ellipsis (full text in the tooltip), so the arrow never wraps.
    const head = document.createElement("div");
    head.className = TOOL_HEAD_CLASS;
    line.append(head);
    line._head = head;
    const dot = document.createElement("span");
    dot.className = `${TOOL_DOT_CLASS} ${toolDotClass(name)}`;
    head.append(dot);
    const label = document.createElement("span");
    label.className = "play-ai-tool-label";
    label.textContent = label.title = friendlyToolLabel(name, input, parent);
    head.append(label);
    line._label = label;
    line._baseLabel = label.textContent;
    // a script reads best as itself
    const code = name === TOOL.RUN_SCRIPT ? input?.code : null;
    const args = formatToolArgs(input);
    const raw = typeof code === "string" ? code : args ? `${name}(${args})` : `${name}()`;
    const toggle = document.createElement("span");
    toggle.className = "play-ai-tool-toggle";
    // CSS-drawn triangle, rotated when open (see .play-ai-tool-toggle).
    head.append(toggle);
    const details = document.createElement("div");
    details.className = TOOL_DETAILS_BODY_CLASS;
    details.hidden = true;
    details.append(buildIoRow(IO_TAG_IN, raw).row);
    const out = buildIoRow(IO_TAG_OUT, "");
    out.row.hidden = true; // shown when the result (or an error) lands
    details.append(out.row);
    // Direct refs (not querySelector): nested verifier rows land inside
    // this line element, so a selector could match a child's blocks.
    line._outRow = out.row;
    line._outPre = out.pre;
    line.append(details);
    toggle.addEventListener("click", () => {
      const open = details.hidden;
      details.hidden = !open;
      toggle.classList.toggle("is-open", open);
    });
    if (stoppable) addAnswerNow(line);
    container.append(line);
    inst.body._runningRows.push(line);
    if (toolUseId) {
      // Index by tool_use_id so a subsequent ai_tool_call_failed event
      // can mark this exact row (multiple calls of the same tool in a
      // round would otherwise collide).
      inst.body._toolCallNodes.set(toolUseId, line);
    }
  });
}

// A delegate verdict opens with "holds" or "refuted" (enforced by the
// verifier prompt). Classify off that first word so the row can flag the
// outcome at a glance; null when the output isn't a verdict.
const VERDICT_REFUTED = "refuted";
const VERDICT_HOLDS = "holds";

// Set on a withheld refutation the engine overruled: the move held.
const MOVE_SURVIVED_KEY = "move_survived";

function verdictKind(output) {
  if (isObject(output) && output[MOVE_SURVIVED_KEY]) return VERDICT_HOLDS;
  const verdict = isObject(output) ? output.verdict : null;
  if (typeof verdict !== "string") return null;
  const head = verdict.trimStart().toLowerCase();
  if (head.startsWith(VERDICT_REFUTED)) return VERDICT_REFUTED;
  if (head.startsWith(VERDICT_HOLDS)) return VERDICT_HOLDS;
  return null;
}

// The delegate row's dot carries this class; only that row bears a
// verdict, so nested sub-operations are never badged even if a future
// tool happens to return a `verdict` key.
const DELEGATE_DOT_CLASS = toolDotClass(TOOL.DELEGATE);

// Strip the leading holds/refuted token plus its trailing punctuation and
// space, so the prose reads as analysis once the word moves to the summary:
// "Refuted. After 11...O-O" -> "After 11...O-O".
const VERDICT_LEAD_RE = new RegExp(`^\\s*(?:${VERDICT_REFUTED}|${VERDICT_HOLDS})\\b[.,:;\\s-]*`, "i");
function stripVerdictLead(verdict) {
  return verdict.replace(VERDICT_LEAD_RE, "").trim();
}

// Verdict prose block: the verifier's reply shown with the same visuals as a
// self-correction (revision) -- accent border-left, accent summary caret,
// warm draft panel -- under its "Verifying line" row instead of buried as
// raw JSON in OUT. Foldable, collapsed by default. Idempotent: replay
// re-dispatches the same output. Summary is the verdict word (Holds/
// Refuted); the folded body is the prose with that word stripped.
const VERDICT_PROSE_CLASS = "play-ai-verdict";

function attachVerdictProse(line, output) {
  // Delegate rows only -- same scope as the verdict badge, so a future tool
  // that happens to return a `verdict` key never grows a prose panel.
  if (!hasOwnDot(line, DELEGATE_DOT_CLASS)) return;
  const verdict = isObject(output) ? output.verdict : null;
  if (typeof verdict !== "string" || !verdict.trim()) return;
  if (line.querySelector(`:scope > .${VERDICT_PROSE_CLASS}`)) return;
  const kind = verdictKind(output);
  // Drop the leading verdict word (now the summary) so the prose isn't
  // redundant: "Refuted. After 11...O-O" -> "After 11...O-O". A bare verdict
  // ("holds") leaves nothing to fold: the row badge says it all.
  const prose = kind ? stripVerdictLead(verdict) : verdict.trim();
  if (!prose) return;
  const details = document.createElement("details");
  details.className = `${REVISION_CLASS} ${VERDICT_PROSE_CLASS}`;
  const summary = document.createElement("summary");
  summary.className = REVISION_SUMMARY_CLASS;
  summary.textContent = kind ? capLead(kind) : "Verdict";
  const body = document.createElement("div");
  body.className = REVISION_BODY_CLASS;
  const para = document.createElement("p");
  para.className = PROSE_CLASS;
  para.textContent = prose;
  body.append(para);
  details.append(summary, body);
  line.append(details);
}

// Mark the "Verifying line" row with its verdict (refuted / holds) via a
// class the CSS badges. Idempotent -- replay re-dispatches the same
// output, so a second call must not stack badges.
function markVerdict(line, kind) {
  if (!kind) return;
  // Scoped to this row's own head (matching the CSS) so a nested child
  // delegate dot can't make a non-delegate parent row get badged.
  if (!hasOwnDot(line, DELEGATE_DOT_CLASS)) return;
  const cls = toolCallStateClass(kind);
  if (line.classList.contains(cls)) return;
  line.classList.add(cls);
}

// position_judge's OUT is "cleared N/M: ..." (see _judge_summary server-
// side). Its dot is orange by default (tool identity color), which reads as
// a failure next to the actual danger-red used for failed/refuted calls.
// Badge it green once something was actually cleared, matching the
// verdict-badge pattern above.
const POSITION_JUDGE_DOT_CLASS = toolDotClass(TOOL.POSITION_JUDGE);
const CLEARED_PREFIX_RE = /^cleared (\d+)\/\d+/;

function markCleared(line, output) {
  if (typeof output !== "string") return;
  if (!hasOwnDot(line, POSITION_JUDGE_DOT_CLASS)) return;
  const match = CLEARED_PREFIX_RE.exec(output);
  if (!match || match[1] === "0") return;
  line.classList.add(toolCallStateClass("cleared"));
}

// A pick from a check the user stopped early: badged with the depth it
// reached (CSS reads data-depth).
function markUnfinished(line, output) {
  if (!isObject(output) || !output.unfinished) return;
  if (output.depth != null) line._head.dataset.depth = output.depth;
  line.classList.add(toolCallStateClass("unfinished"));
}

// A finished row's nested rows are done too, even one whose step never
// reported its end (a failed search).
function finishRow(line) {
  const rows = inst.body._runningRows;
  for (let i = rows.length - 1; i >= 0; i--) {
    if (line.contains(rows[i])) rows.splice(i, 1);
  }
}

// Words of a row label, to tell whether it already names a move.
const LABEL_WORD_RE = /[\s,]+/;
// SAN annotation suffixes the model may drop or add ("Qxf7" vs "Qxf7+").
const SAN_SUFFIX_RE = /[+#!?]+$/;
const SEARCH_MOVE_SEP = ": ";
const bareSan = (san) => san.replace(SAN_SUFFIX_RE, "");

// The engine's own best has no name until found: the running row that owns
// the board's search shows it, unless its label already names it. A
// finished row keeps the last one.
export function showAiSearchMove(san) {
  const line = inst.body?._runningRows.at(-1);
  if (!line || !san) return;
  const base = line._baseLabel;
  const named = base.split(LABEL_WORD_RE).map(bareSan).includes(bareSan(san));
  line._label.textContent = line._label.title = named ? base : `${base}${SEARCH_MOVE_SEP}${san}`;
}

// Fill the OUT row with the tool result from ai_tool_call_complete.
// Idempotent (replay-on-reconnect re-dispatches with the same output).
export function setAiToolCallResult({ toolUseId, output }) {
  if (!inst.body || !toolUseId || output === undefined) return;
  const line = inst.body._toolCallNodes.get(toolUseId);
  if (!line || !line._outPre) return;
  finishRow(line);
  removeAnswerNow(line);
  withStickyBottom(() => {
    line._outPre.textContent = formatToolOutput(output);
    line._outRow.hidden = false;
    markVerdict(line, verdictKind(output));
    attachVerdictProse(line, output);
    markCleared(line, output);
    markUnfinished(line, output);
  });
}

// Errors that mean "the tool ran, the loop is steering the model" rather
// than "the tool failed" -- struck through, but not marked red. Keyed by
// error code so the rule is the same for every tool that returns one.
const SUPERSEDED_ERRORS = new Set(["recommendation_rejected", "red_team_first"]);

export function markAiToolCallFailed({ toolUseId, error, detail }) {
  if (!inst.body || !toolUseId) return;
  const line = inst.body._toolCallNodes.get(toolUseId);
  if (!line) return;
  finishRow(line);
  removeAnswerNow(line);
  const cls = toolCallStateClass(SUPERSEDED_ERRORS.has(error) ? "superseded" : "failed");
  // Idempotent: replay-on-reconnect can re-dispatch this event for the same
  // row; appending the suffix/gear twice would stack them.
  if (line.classList.contains(cls)) return;
  line.classList.add(cls);
  if (!line._outPre) return;
  // The complete event precedes failed and already fills OUT with the
  // error dict; only set the text when it is still empty (old events).
  if (!line._outPre.textContent) {
    line._outPre.textContent = detail ? `${error}: ${detail}` : error;
  }
  // Same inline action (gear -> Settings) the toast path uses.
  for (const a of errorActionsFor(error)) {
    line._outPre.append(" ", buildToastActionButton(a));
  }
  line._outRow.hidden = false;
}

// Cap for the joined item list in a multi-item fallback (keeps the collapsed
// summary to one line). Items past it drop whole, never cut mid-quote.
const REVISION_ITEMS_MAX = 48;
const ITEMS_SEP = ", ";
const ELLIPSIS = "...";
const QUOTE = "\"";

// Self-correction phrasings, picked from so the revision summary doesn't read
// robotically. Each row is [no-items, one, many]; "{}" is the item slot, and
// every opener is distinct. The original wording is the first row. Pick is
// deterministic on the round (stable across panel rehydration -- never random).
const REVISION_PHRASES = [
  ["Actually, let me reconsider.", "Actually, {} isn't right.",  "Wait, {} may be wrong."],
  ["Scratch that.",               "Scratch that -- {} is wrong.", "Hold on -- {} are off."],
  ["Let me correct myself.",      "Correcting myself: {} is off.", "My mistake -- {} are wrong."],
  ["One moment.",                 "I had {} wrong.",              "{} -- incorrect."],
  ["Let me back up.",             "{} is nonsense.",              "{} are suspect."],
  ["Rethinking this.",           "Strike {}; it's wrong.",       "Strike {}; they're wrong."],
];

// A SAN move ("Nab1", "Qd1", "O-O") whose leading capital is the piece letter
// and must be kept. Castling and a piece letter + SAN body char.
const SAN_LEAD_RE = /^(?:O-O|[KQRBN][a-h1-8x])/;

// A lowercase chess move whose case is meaningful and must be kept -- a pawn
// push or capture ("e4", "exd5", "fxg1=Q"). Distinct from SAN_LEAD_RE (which
// is piece moves); a pawn move starts with a file letter.
const PAWN_MOVE_RE = /^[a-h](?:[1-8]|x[a-h][1-8])/;

// Capitalize a prose item at a sentence start ("white bishop" -> "White
// bishop"); leave chess moves untouched so "e4"/"Nf3" keep their case.
function capLead(s) {
  if (SAN_LEAD_RE.test(s) || PAWN_MOVE_RE.test(s)) return s;
  return s.charAt(0).toUpperCase() + s.slice(1);
}

// Deterministic pick from `pool` by `seed` (the round), stable across panel
// rehydration on reconnect -- never random.
function pickBySeed(pool, seed) {
  const n = pool.length;
  return pool[((seed % n) + n) % n];
}

// Items are verbatim quotes, so they drop in as-is at any position.
function fill(template, joined) {
  return template.replace("{}", joined);
}

// Join whole items up to `max` chars; the first always fits, the rest that
// don't collapse to a trailing ellipsis.
function joinCapped(items, max) {
  let joined = items[0];
  for (const item of items.slice(1)) {
    const next = joined + ITEMS_SEP + item;
    if (next.length > max) return joined + ITEMS_SEP + ELLIPSIS;
    joined = next;
  }
  return joined;
}

// The flagged spans as quotes: prose case (surfaces may arrive lowercased),
// prose order, deduped. A surface the prose never matched is quoted as sent.
function quoteItems(struck, surfaces) {
  const byKey = new Map();
  for (const s of [...struck, ...surfaces]) {
    const key = s.toLowerCase();
    if (!byKey.has(key)) byKey.set(key, s);
  }
  return [...byKey.values()].map((s) => QUOTE + s + QUOTE);
}

// Fallback summary when the next round has no usable opening line: the AI
// catching its own slip, quoting what it got wrong.
function revisionFallbackText(items, seed = 0) {
  const [none, one, many] = pickBySeed(REVISION_PHRASES, seed);
  if (!items.length) return none;
  if (items.length === 1) return fill(one, items[0]);
  return fill(many, joinCapped(items, REVISION_ITEMS_MAX));
}

// Weak models leak a standalone acknowledgment ("Understood.", "You're
// right,") as the opening prose despite the prompt forbidding it. Replace that
// lead with a board-oriented opener so the prose reads as analysis, not
// compliance. Matches the phrase then its terminator -- period, exclamation,
// comma, or em/en dash -- or an "..., I'll ..." continuation; never a bare run
// of text that could be real analysis. The terminator is captured and
// re-appended so the original punctuation (and sentence flow) is preserved:
// "Understood, x" keeps its comma. The apostrophe class covers straight and
// curly quotes (U+2018/U+2019) since models emit both for "you're".
// Straight or curly apostrophe -- models emit both in contractions.
const APOS = "['\\u2018\\u2019]";
// Sentence terminator the ack lead ends on, including em/en dash (models
// write "You're correct--I misread" with a dash, no period).
const ACK_TERM = "[.!,\\u2013\\u2014]";
// "you're right" / "you are correct" etc.: full or contracted "are", and
// either affirmation word.
const YOU_ARE = `you(?:${APOS}re| are)`;
const ACK_PHRASE = `understood|i understand|got it|${YOU_ARE} (?:right|correct)`;
const ACK_LEAD_RE = new RegExp(
  `^(?:${ACK_PHRASE})(?:,?\\s+i(?:${APOS}ll| will)[^.!?]*)?(${ACK_TERM}) *`, "i",
);
// Bare clauses -- no trailing punctuation; the captured terminator is appended.
const ACK_OPENERS = [
  "Now I see the board",
  "Looking at the position",
  "Reading the position",
  "Here is the position",
  "Assessing the position",
];

// Replace a leaked acknowledgment opener on the accumulated prose. Operates on
// the whole paragraph text (deltas may split the ack), idempotent -- once the
// ack is gone the regex no longer matches. `seed` (round) varies the opener.
// A dash binds tight to the next word ("position--I"), so no trailing space
// after it; comma/period keep theirs.
const ACK_DASH_RE = new RegExp("[\\u2013\\u2014]");
function scrubAckLead(para, seed) {
  const text = para.textContent;
  if (!ACK_LEAD_RE.test(text)) return;
  para.textContent = text.replace(ACK_LEAD_RE, (_m, term) => {
    const tail = ACK_DASH_RE.test(term) ? "" : " ";
    return pickBySeed(ACK_OPENERS, seed) + term + tail;
  });
}

function escapeRegExp(s) {
  return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

// Not inside a longer word.
const NOT_AFTER_WORD = "(?<![\\p{L}\\p{N}])";
const NOT_BEFORE_WORD = "(?![\\p{L}\\p{N}])";

// Alternation of `items`, longest first so a line isn't half-matched.
// Case-insensitive unless `exactCase`: flagged claims may differ in case from
// the prose (the server lowercases them; "Knight on b1" opens a sentence).
function itemsRegExp(items, { wholeWords = false, exactCase = false } = {}) {
  const alt = [...items].sort((a, b) => b.length - a.length).map(escapeRegExp).join("|");
  const flags = exactCase ? "g" : "gi";
  return wholeWords
    ? new RegExp(`${NOT_AFTER_WORD}(?:${alt})${NOT_BEFORE_WORD}`, `${flags}u`)
    : new RegExp(alt, flags);
}

// Replace each match of `re` in the paragraph's own text nodes with makeEl(m)
// (a node, or a string to leave it plain). Text already inside a wrap (an
// earlier link) is left alone, so other links survive and a re-run adds nothing.
function wrapTextMatches(para, re, makeEl) {
  // Streamed deltas land as separate text nodes; merge them so a match can
  // span a delta boundary.
  para.normalize();
  for (const node of [...para.childNodes]) {
    if (node.nodeType !== Node.TEXT_NODE) continue;
    const text = node.nodeValue;
    const frag = document.createDocumentFragment();
    let last = 0;
    for (const m of text.matchAll(re)) {
      if (m.index > last) frag.append(text.slice(last, m.index));
      frag.append(makeEl(m));
      last = m.index + m[0].length;
    }
    if (last === 0) continue;
    if (last < text.length) frag.append(text.slice(last));
    node.replaceWith(frag);
  }
}

// Cross out each flagged token in the round's prose, so the reader sees the
// self-correction land on the actual text. Flattens first: struck prose
// carries no links. Returns the struck spans as written, in prose order.
function strikeProseItems(para, items) {
  if (!para.textContent || !items.length) return [];
  para.textContent = para.textContent;
  const struck = [];
  wrapTextMatches(para, itemsRegExp(items), (m) => {
    const del = document.createElement("del");
    del.className = "play-ai-prose-struck";
    del.textContent = m[0];
    struck.push(m[0]);
    return del;
  });
  return struck;
}

// Line link -> {fen, uci}: the line it plays and where it starts.
const linkLines = new WeakMap();

function applyLineLinkGate(link) {
  const playable = !!getPvLineBoard()?.canPlayLine();
  link.classList.toggle(LINE_LINK_PLAYABLE_CLASS, playable);
  if (playable) link.title = SHOWABLE_TOOLTIP;
  else link.removeAttribute("title");
}

function buildLineLink(text, fen, uci) {
  const link = document.createElement("span");
  link.className = LINE_LINK_CLASS;
  link.textContent = text;
  linkLines.set(link, { fen, uci });
  applyLineLinkGate(link);
  return link;
}

// Same gate as the Search Lines rows, re-applied on game-view's announcement.
window.addEventListener(APP_EVT.PLAY_LINE_GATE_CHANGED, () => {
  if (!inst.body) return;
  for (const link of inst.body.querySelectorAll(`.${LINE_LINK_CLASS}`)) {
    applyLineLinkGate(link);
  }
});

function playLineLink(link) {
  const board = getPvLineBoard();
  const line = linkLines.get(link);
  if (!board || !line?.uci) return;
  const started = board.playLine(pvFrames(line.fen, line.uci), {
    pvUci: line.uci,
    startFen: line.fen,
    onEnd: () => link.classList.remove(LINE_LINK_PLAYING_CLASS),
  });
  // After playLine: a retarget onto this same link fires the old show's
  // onEnd inside it, which would otherwise clear the new mark.
  if (started) link.classList.add(LINE_LINK_PLAYING_CLASS);
}

// Double-click a playable link to play it. The mousedown guard keeps the
// multi-click from selecting the word first.
function wireLineLinks(scroll) {
  const playableLink = (ev) => ev.target.closest?.(`.${LINE_LINK_PLAYABLE_CLASS}`);
  scroll.addEventListener("mousedown", (ev) => {
    if (ev.detail > 1 && playableLink(ev)) ev.preventDefault();
  });
  scroll.addEventListener("dblclick", (ev) => {
    const link = playableLink(ev);
    if (link) playLineLink(link);
  });
}

// ai_opening_links: link each opening name in a clean round's prose to its
// book line. Exact case: a surface is the prose's own span, and a short name
// ("Main Line") must not link its lowercase everyday twin.
export function linkAiOpenings({ round, items }) {
  if (!inst.body || !items.length) return;
  const entry = inst.body._roundPanels.get(round);
  if (!entry) return;
  const uciBySurface = new Map(items.map((it) => [it.surface, it.uci]));
  const re = itemsRegExp([...uciBySurface.keys()], { wholeWords: true, exactCase: true });
  wrapTextMatches(entry.para, re, (m) => {
    const uci = uciBySurface.get(m[0]);
    // No line: a longer name the server marked plain, matched whole so the
    // linked surface inside it stays plain too.
    return uci ? buildLineLink(m[0], FEN.start, uci) : m[0];
  });
}

const FEN_SIDE_FIELD = 1;
const FEN_FULLMOVE_FIELD = 5;
const FEN_WHITE = "w";
const SAN_CHECK_SUFFIX_RE = /[+#]$/;
// A pawn push's SAN is a bare square ("e4"): prose names squares all the
// time, so it links only after the current move number.
const PAWN_PUSH_SAN_RE = /^[a-h][1-8]$/;
// Not inside a move token, nor after any move number: '-' keeps O-O out of
// O-O-O, and a number other than the current one ("15.Qe1", "15. Qe1")
// leaves the move plain.
const NOT_AFTER_MOVE = "(?<![\\p{L}\\p{N}.\\-])(?<!\\p{N}\\.+\\s)";
const NOT_BEFORE_MOVE = "(?![\\p{L}\\p{N}\\-])";

// Mentions of `san` as the move to play in `fen`: case-sensitive, check
// suffix optional, either after the current move number ("11." White,
// "11..." Black) or -- unless a pawn push -- standing alone. Only the move
// itself is matched, not its number.
function recommendedMoveRegExp(san, fen) {
  const fields = fen.split(" ");
  const dots = fields[FEN_SIDE_FIELD] === FEN_WHITE ? "\\." : "\\.\\.\\.";
  const afterNumber = `(?<=(?<!\\p{N})${fields[FEN_FULLMOVE_FIELD]}${dots}\\s?)`;
  const base = san.replace(SAN_CHECK_SUFFIX_RE, "");
  const lead = PAWN_PUSH_SAN_RE.test(base) ? afterNumber : `(?:${afterNumber}|${NOT_AFTER_MOVE})`;
  return new RegExp(`${lead}${escapeRegExp(base)}[+#]?${NOT_BEFORE_MOVE}`, "gu");
}

// Prose the reader sees: not withheld (hideProse), not folded into the
// round's revision.
function isProseVisible(entry) {
  return !entry.para.hidden && !entry.revision.body.contains(entry.para);
}

// Latest round's visible, non-empty prose as plain text; null when none.
export function latestVisibleAiProse() {
  if (!inst.body) return null;
  const entries = [...inst.body._roundPanels.values()];
  for (let i = entries.length - 1; i >= 0; i--) {
    const text = entries[i].para.textContent.trim();
    if (text && isProseVisible(entries[i])) return text;
  }
  return null;
}

// ai_recommendation: link the recommended move in the turn's visible prose
// to its verified line. No line (the unsearched book move), no link.
export function linkAiRecommendation({ san, fen, pv_uci: pvUci }) {
  if (!inst.body || !san || !fen || !pvUci?.length) return;
  const re = recommendedMoveRegExp(san, fen);
  for (const entry of inst.body._roundPanels.values()) {
    if (!isProseVisible(entry)) continue;
    wrapTextMatches(entry.para, re, (m) => buildLineLink(m[0], fen, pvUci));
  }
}

export function noteAiPosition({ round, surfaces, hideProse = false }) {
  if (!inst.body) return;
  const entry = inst.body._roundPanels.get(round);
  if (!entry) return;
  // Tool-name leak: process talk, not a chess slip -- withhold the prose
  // outright, no self-correction. The next round restates it cleanly.
  if (hideProse) {
    entry.para.hidden = true;
    return;
  }
  if (!surfaces || !surfaces.length) return;
  // Strike the flagged spans (exact prose), then tuck the flawed prose into
  // the revision body so the clean (next-round) prose reads on its own.
  // The summary is a canned self-correction line quoting those spans.
  const struck = strikeProseItems(entry.para, surfaces);
  entry.revision.summary.textContent = revisionFallbackText(quoteItems(struck, surfaces), round);
  entry.revision.body.append(entry.para);
  entry.revision.details.hidden = false;
}

export function setAiStatus(state) {
  // `state` in: idle | waiting | engine | done.
  // Spinner shows on waiting/engine; hidden on idle/done. First text
  // delta no longer hides the status (the header stays as a label).
  if (!inst.body) return;
  const text = STATUS_TEXT[state] ?? "";
  if (state === AI_STATE.IDLE || !text) {
    stopElapsedTimer();
    inst.body._status.hidden = true;
    inst.body._statusText.textContent = "";
    return;
  }
  inst.body._status.hidden = false;
  inst.body._statusText.textContent = text;
  inst.body._spinner.style.display = (state === AI_STATE.DONE) ? "none" : "";
}

export function appendAiDelta(text, roundIndex = 0, thinkingMs = null) {
  flushThinking();
  if (!inst.body || !text) return;
  withStickyBottom(() => {
    const entry = ensureRoundPanel(inst.body, roundIndex);
    // Freeze before stripping: thinking_ms rides the first prose delta,
    // which may be whitespace-only. Dropping it with the whitespace loses
    // the server duration, collapsing the label to "1s" on replay.
    if (!entry.hasProse) freezeThinkingLabel(entry, thinkingMs);
    // Drop leading whitespace until the first non-ws char arrives;
    // prevents an empty-looking bordered box on rounds whose prose
    // starts with stray newlines from the model.
    const out = entry.hasProse ? text : text.replace(/^\s+/, "");
    if (!out) return;
    entry.hasProse = true;
    entry.para.append(document.createTextNode(out));
    // Strip a leaked "Understood."-style ack opener once enough text has
    // landed to recognize it (the ack may span deltas).
    scrubAckLead(entry.para, roundIndex);
  });
}

function _terminalNote(...parts) {
  const note = document.createElement("div");
  note.className = ROUNDCAP_CLASS;
  note.append(...parts);
  return note;
}

// A terminal note linking Settings -> Analysis between `lead` and `tail`.
function _settingsNote(lead, tail) {
  return _terminalNote(lead, settingsLink(SETTINGS_TAB_ANALYSIS), tail);
}

// `rounds` is the server's count (silent rounds leave no panel to count).
function noRecommendationText(rounds) {
  const after = rounds === null ? "" : ` after ${rounds} ${rounds === 1 ? "round" : "rounds"}`;
  return `No move chosen -- the analysis finished${after} without committing to one.`;
}

// No prose this turn; a move may still have been recommended.
function noResponseText(san) {
  return san
    ? `The model recommended ${san} but didn't explain why.`
    : "The model finished without giving an answer.";
}

export function markAiDone({
  cancelled = false,
  error = null,
  errorDetail = null,
  roundCap = false,
  verifierRoundCap = false,
  noResponse = false,
  recommendedSan = null,
  noRecommendation = false,
  rounds = null,
  usage = null,
  provider = null,
  elapsedMs = null,
} = {}) {
  // Terminal: switch the header text + drop the spinner. Markers (error >
  // roundCap > noResponse > noRecommendation > cancelled if any apply)
  // land in the dedicated terminal slot below the last round panel.
  const naturalCompletion =
    !error && !roundCap && !noResponse && !noRecommendation && !cancelled;
  flushThinking();
  freezeAiElapsed(elapsedMs);
  setAiStatus(naturalCompletion ? AI_STATE.DONE : AI_STATE.IDLE);
  if (!inst.body) return;
  // Refresh the ticker from the done totals: a replay that delivers only
  // the terminal event (no ai_usage stream) still restores the count.
  if (usage) setAiUsage(usage);
  // A cancelled turn leaves rows unfinished; no later search is theirs.
  for (const line of inst.body._runningRows) removeAnswerNow(line);
  inst.body._runningRows.length = 0;
  const slot = inst.body._terminal;
  withStickyBottom(() => {
    // Trim trailing whitespace on every round's prose and thinking so a
    // model that closes with a newline doesn't leave an empty-looking
    // last line under the final border.
    for (const entry of inst.body._roundPanels.values()) {
      trimTrailingWhitespace(entry.para);
      trimTrailingWhitespace(entry.thinking.body);
      freezeThinkingLabel(entry);
    }
    // Natural completion on a multi-round turn gets a subtle divider
    // below the final prose, so the user has a clear "AI is done"
    // signal. Skipped on cancel/error/round-cap/no-response (their
    // own markers fill that role) and on single-round turns (nothing
    // to separate from).
    const multiRound = inst.body._roundPanels.size > 1;
    if (multiRound && naturalCompletion) {
      const last = inst.body._roundPanels.get(inst.body._currentRound);
      // Skip hidden or folded prose -- the border would land on text tucked
      // inside the collapsed disclosure.
      if (last && isProseVisible(last)) last.para.classList.add("play-ai-prose-final");
    }
    // Token breakdown first (before the marker blocks' early returns) so
    // it renders on every terminal path that keeps the panel alive.
    if (usage && usageTotal(usage) > 0) {
      const line = document.createElement("div");
      line.className = "play-ai-usage";
      line.textContent = fmtUsageSummary(usage, provider);
      slot.append(line);
    }
    if (error) {
      const block = document.createElement("div");
      block.className = ERROR_CLASS;
      const head = document.createElement("strong");
      head.textContent = "AI analysis failed";
      block.append(head);
      if (errorDetail) {
        const body = document.createElement("div");
        body.className = "play-ai-error-detail";
        body.textContent = errorDetail;
        block.append(body);
      }
      slot.append(block);
      return;
    }
    // Advisory: a verification step capped out. The main analysis may have
    // completed fine, so render the note without returning -- it sits above
    // any other terminal marker below.
    if (verifierRoundCap) {
      slot.append(_settingsNote(
        "A verification step stopped early at its round cap. Raise \"Max subagent rounds\" in ",
        " for fuller checks.",
      ));
    }
    if (roundCap) {
      slot.append(_settingsNote(
        "Stopped early at the tool-call cap. Raise \"Max rounds\" in ",
        " to allow more rounds.",
      ));
      return;
    }
    if (noResponse) {
      slot.append(_settingsNote(
        `${noResponseText(recommendedSan)} Try again, or pick a different model in `,
        ".",
      ));
      return;
    }
    if (noRecommendation) {
      slot.append(_terminalNote(noRecommendationText(rounds)));
      return;
    }
    if (cancelled) {
      const marker = document.createElement("span");
      marker.className = "play-ai-cancelled";
      marker.textContent = "[cancelled]";
      slot.append(marker);
    }
  });
}
