import { enforceOneOpen, sectionDisclosure } from "./accordion.js";
import { AI_THINKING_MODE_CLASS, apiErrorDetail, SETTINGS_PATH, SETTINGS_PUT_DEBOUNCE_MS, SETTINGS_TAB_ANALYSIS, shakeField, toast } from "./dialogs.js";

// AI/analysis wire field-name constants + provider list. Mirror of the
// server contract in server/sturddle_view/api/settings.py.
const AI_ENABLED_KEY = "ai_enabled";
const AI_PROVIDER_KEY = "ai_provider";
const AI_MODEL_KEY = "ai_model";
const AI_BASE_URL_KEY = "ai_base_url";
const AI_API_KEY_KEY = "ai_api_key";
const AI_API_KEY_SET_KEY = "ai_api_key_set";
const AI_THINKING_ENABLED_KEY = "ai_thinking_enabled";
const AI_THINKING_BUDGET_TOKENS_KEY = "ai_thinking_budget_tokens";
const AI_THINKING_EFFORT_KEY = "ai_thinking_effort";
const AI_THINKING_BUDGET_MIN = 1024;
// Per-model thinking controls, server-resolved (see /settings/ai/models):
// { mode, always_on, efforts }. A model the server didn't describe gets a
// plain on/off toggle.
const THINKING_MODE_ADAPTIVE = "adaptive";
const THINKING_MODE_EXTENDED = "extended";
const THINKING_MODE_NONE = "none";
const THINKING_CAPS_UNKNOWN = { mode: "toggle", always_on: false, efforts: [] };
// "" = the model's own default level.
const THINKING_EFFORT_LABELS = {
  "": "Default", minimal: "Minimal", low: "Low", medium: "Medium", high: "High", xhigh: "Extra high", max: "Max",
};
const AI_MAX_TOOL_ROUNDS_KEY = "ai_max_tool_rounds";
const AI_VERIFIER_MAX_ROUNDS_KEY = "ai_verifier_max_rounds";
const AI_ANALYZE_MAX_DEPTH_KEY = "ai_analyze_max_depth";
const AI_VERIFICATION_DEPTH_KEY = "ai_verification_depth";
const AI_MAX_IDEAS_KEY = "ai_max_ideas";
const AI_PLAY_OUT_MAX_MOVES_KEY = "ai_play_out_max_moves";
const AI_PLAY_OUT_MARGIN_KEY = "ai_play_out_margin";
const AI_PLAY_OUT_DEPTH_KEY = "ai_play_out_depth";
const AI_ROUNDS_MIN = 1;
const AI_DEPTH_MIN = 1;
const AI_IDEAS_MIN = 1;
const AI_PLAY_OUT_MARGIN_MIN = 0;
const ANALYSIS_ENGINE_KEY = "analysis_engine_id";
const ANALYSIS_MULTIPV_KEY = "analysis_multipv";
const ANALYSIS_LINES_MIN = 1;
// An engine supports MultiPV when its max exceeds a single line.
const MULTIPV_SINGLE_LINE = 1;
const ANALYSIS_LINES_MAX = 256;
const ANALYSIS_LINES_TOOLTIP = "Analysis lines (MultiPV)";

// Sentinel provider value: not a real LLM. Selecting it means
// ai_enabled=false (plain engine analysis); the other entries are real LLM
// providers and set ai_enabled=true. When this is active the model dropdown
// is repurposed to pick the analysis engine.
const ENGINE_ONLY = "engine-only";
const AI_PROVIDER_OPTIONS = [
  [ENGINE_ONLY, "Engine"],
  ["anthropic", "Anthropic"],
  ["gemini", "Gemini"],
  ["grok", "Grok"],
  ["ollama", "Ollama"],
  ["openai", "OpenAI"],
];
const KEY_BASED_PROVIDERS = new Set(["anthropic", "gemini", "grok", "openai"]);
// Server's no-key suffix (server/sturddle_view/llm/*.py). When list_models
// fails with this, surface it as the key-input placeholder, not the hint.
const NO_KEY_DETAIL_SUFFIX = "API key not configured";

// Commit on blur/Enter/close only: per-keystroke saves spam /models with
// partial values. Invalid values never save -- Enter/blur shake + refocus;
// close or blur onto an `isExitTarget` reverts to the last saved value.
function bindDeferredCommit(input, dialog, onCommit, { isValid = () => true, isExitTarget = () => false } = {}) {
  let dirty = false;
  let saved = input.value;
  const revert = () => { input.value = saved; dirty = false; };
  const reject = () => { shakeField(input); requestAnimationFrame(() => input.focus()); };
  const commit = async (onInvalid) => {
    if (!dirty) return;
    if (!isValid(input.value)) { onInvalid(); return; }
    dirty = false;
    saved = input.value;
    await onCommit();
  };
  input.addEventListener("input", () => { dirty = true; });
  input.addEventListener("blur", (ev) => commit(isExitTarget(ev.relatedTarget) ? revert : reject));
  input.addEventListener("keydown", (e) => { if (e.key === "Enter") commit(reject); });
  // Nested wa-select menus bubble their own wa-hide; only the dialog's counts.
  dialog.addEventListener("wa-hide", (ev) => { if (ev.target === dialog) commit(revert); });
}

// Client-side shape check only: blank (server default) or an http(s) URL.
// Reachability is the models fetch's job.
const BASE_URL_SCHEMES = new Set(["http:", "https:"]);
function isValidBaseUrl(value) {
  const trimmed = value.trim();
  if (!trimmed) return true;
  try {
    return BASE_URL_SCHEMES.has(new URL(trimmed).protocol);
  } catch {
    return false;
  }
}

// Provider select: drives the whole tab. Displayed value reflects
// enabled-state (Engine only when AI is off) not just the stored LLM
// provider. .value is set AFTER options append -- wa-select drops a
// value with no matching option.
function buildAiProviderRow(initial) {
  const row = document.createElement("div");
  row.className = "settings-row";
  const label = document.createElement("label");
  label.textContent = "Provider";
  const select = document.createElement("wa-select");
  select.size = "small";
  select.setAttribute("distance", "4");
  for (const [val, text] of AI_PROVIDER_OPTIONS) {
    const opt = document.createElement("wa-option");
    opt.value = val;
    opt.textContent = text;
    select.append(opt);
  }
  const storedLlmProvider = initial[AI_PROVIDER_KEY] || "anthropic";
  select.value = initial[AI_ENABLED_KEY] ? storedLlmProvider : ENGINE_ONLY;
  row.append(label, select);
  const isAiOn = () => select.value !== ENGINE_ONLY;
  return { row, select, isAiOn };
}

// Integer setting input (label above). Persists, debounced, only whole
// values within [min, max]; anything else waits for a valid edit.
function makeIntInput({ initial, debounce, putSettings }, key, label, { min, max = null }) {
  const input = document.createElement("wa-input");
  input.type = "number";
  input.size = "small";
  input.setAttribute("label", label);
  input.setAttribute("autocomplete", "off");
  input.min = String(min);
  if (max != null) input.max = String(max);
  input.step = "1";
  input.value = String(initial[key] || min);
  const persist = debounce(() => {
    const n = Number(input.value);
    if (!Number.isInteger(n) || n < min || (max != null && n > max)) return;
    putSettings({ [key]: n });
  }, SETTINGS_PUT_DEBOUNCE_MS);
  input.addEventListener("input", persist);
  return input;
}

// The model select's options: the provider's list, plus the saved model if
// the list lacks it; the saved model is selected (else the first), and
// returned.
function setModelOptions(select, models, current) {
  const list = current && !models.includes(current) ? [current, ...models] : models;
  select.replaceChildren(...list.map((m) => {
    const opt = document.createElement("wa-option");
    opt.value = m;
    opt.textContent = m;
    return opt;
  }));
  const value = current || list[0] || "";
  select.value = value;
  return value;
}

// Model row, dual-purpose by provider:
//  - LLM provider: a dropdown from the provider's list_models API; the
//    free-text input takes over on fetch failure.
//  - "Engine only": relabeled "Engine", populated from registered engines;
//    selection persists as analysis_engine_id; the Lines input beside it
//    (analysis_multipv) shows only in this mode, for a MultiPV engine.
// The hint row below it carries fetch-failure text.
function buildAiModelRow({ initial, putSettings, debounce, isAiOn, saveModel }) {
  const row = document.createElement("div");
  row.className = "settings-row ai-row ai-model-row";
  const field = document.createElement("div");
  field.className = "ai-model-field";
  const label = document.createElement("label");
  label.textContent = "Model";
  const select = document.createElement("wa-select");
  select.size = "small";
  select.setAttribute("distance", "4");
  const input = document.createElement("wa-input");
  input.size = "small";
  input.setAttribute("autocomplete", "off");
  input.value = initial[AI_MODEL_KEY] || "";
  // Until the provider's list arrives, the select alone shows the saved
  // model, so a successful fetch only adds options (no widget swap).
  input.style.display = "none";
  setModelOptions(select, [], input.value);
  const saveModelDebounced = debounce(saveModel, SETTINGS_PUT_DEBOUNCE_MS);
  input.addEventListener("input", () => {
    initial[AI_MODEL_KEY] = input.value;
    saveModelDebounced(input.value);
  });
  select.addEventListener("change", () => {
    if (!select.value) return;
    // Engine-only mode holds engine ids (analysis-engine pin); otherwise
    // LLM model ids.
    if (isAiOn()) {
      // kept current so a models refresh re-selects it
      initial[AI_MODEL_KEY] = select.value;
      saveModel(select.value);
    } else {
      // kept current so an engine-list refresh re-selects it
      initial[ANALYSIS_ENGINE_KEY] = select.value;
      putSettings({ [ANALYSIS_ENGINE_KEY]: select.value });
    }
  });
  field.append(label, select, input);

  const lines = makeIntInput(
    { initial, debounce, putSettings }, ANALYSIS_MULTIPV_KEY, "Lines",
    { min: ANALYSIS_LINES_MIN, max: ANALYSIS_LINES_MAX },
  );
  lines.className = "ai-analysis-lines";
  lines.title = ANALYSIS_LINES_TOOLTIP;
  row.append(field, lines);

  const hint = document.createElement("div");
  hint.className = "settings-row settings-row-hint";
  const hintText = document.createElement("small");
  hint.append(hintText);
  return { row, label, select, input, lines, hint, hintText };
}

// API-key row with a masking eye-toggle + deferred commit. Self-contained:
// touches only its own elements + injected deps. `onKeyCommitted` is the
// controller's post-commit hook (re-fetch models). Returns the row, the
// input, and the two sync helpers the controller drives.
function buildAiKeyRow({ initial, dialog, putSettings, onKeyCommitted }) {
  const row = document.createElement("div");
  row.className = "settings-row ai-row";
  const label = document.createElement("label");
  label.textContent = "API key";
  const input = document.createElement("wa-input");
  input.size = "small";
  // type="text" + CSS mask instead of type="password": browsers don't
  // offer to save a non-password field. Visual security is identical.
  input.type = "text";
  input.classList.add("ai-key-masked");
  input.setAttribute("autocomplete", "off");
  input.setAttribute("data-lpignore", "true");
  input.setAttribute("data-form-type", "other");
  input.setAttribute("spellcheck", "false");
  const toggleIcon = document.createElement("wa-icon");
  toggleIcon.setAttribute("name", "eye");
  toggleIcon.setAttribute("slot", "end");
  toggleIcon.classList.add("ai-key-toggle");
  toggleIcon.setAttribute("role", "button");
  toggleIcon.setAttribute("tabindex", "0");
  toggleIcon.setAttribute("aria-label", "Show/hide API key");
  let revealed = false;
  const syncMask = () => {
    // No mask/toggle when empty: the disc font would swap the
    // placeholder font and an eye on an empty field is meaningless.
    const hasInput = (input.value || "").trim().length > 0;
    toggleIcon.style.display = hasInput ? "" : "none";
    const shouldMask = hasInput && !revealed;
    input.classList.toggle("ai-key-masked", shouldMask);
    toggleIcon.setAttribute("name", shouldMask ? "eye" : "eye-slash");
  };
  toggleIcon.addEventListener("click", () => { revealed = !revealed; syncMask(); });
  // Controller sets this when list_models fails for lack of a key, so the
  // prompt rides the input's placeholder instead of the model hint.
  let noKeyPrompt = "";
  const setKeyPlaceholder = () => {
    // Set on host AND shadow input: wa-input mirrors the host attr on
    // connect, but timing varies -- doing both covers every order.
    const text = initial[AI_API_KEY_SET_KEY]
      ? "Saved -- enter new to replace"
      : noKeyPrompt;
    if (text) input.setAttribute("placeholder", text);
    else input.removeAttribute("placeholder");
    const inner = input.shadowRoot?.querySelector("input");
    if (inner) {
      if (text) inner.setAttribute("placeholder", text);
      else inner.removeAttribute("placeholder");
    }
  };
  setKeyPlaceholder();
  if (customElements.whenDefined) {
    customElements.whenDefined("wa-input").then(() => {
      requestAnimationFrame(() => { setKeyPlaceholder(); syncMask(); });
    });
  }
  bindDeferredCommit(input, dialog, async () => {
    const trimmed = (input.value || "").trim();
    await putSettings({ [AI_API_KEY_KEY]: trimmed });
    initial[AI_API_KEY_SET_KEY] = !!trimmed;
    setKeyPlaceholder();
    onKeyCommitted();
  });
  input.addEventListener("input", syncMask);
  const setNoKeyPrompt = (text) => { noKeyPrompt = text || ""; setKeyPlaceholder(); };
  syncMask();
  input.append(toggleIcon);
  row.append(label, input);
  return { row, input, setKeyPlaceholder, setNoKeyPrompt, syncMask };
}

// Base-URL row (Ollama). Deferred, validated commit (see bindDeferredCommit),
// then re-fetches models via the injected hook. Leaving for an
// `isExitTarget` element (provider switch) reverts instead of trapping.
function buildAiUrlRow({ initial, dialog, putSettings, onUrlCommitted, isExitTarget }) {
  const row = document.createElement("div");
  row.className = "settings-row ai-row";
  const label = document.createElement("label");
  label.textContent = "Base URL";
  const input = document.createElement("wa-input");
  input.size = "small";
  input.setAttribute("autocomplete", "off");
  input.placeholder = "http://localhost:11434";
  input.value = initial[AI_BASE_URL_KEY] || "";
  bindDeferredCommit(input, dialog, async () => {
    await putSettings({ [AI_BASE_URL_KEY]: input.value });
    onUrlCommitted();
  }, { isValid: isValidBaseUrl, isExitTarget });
  row.append(label, input);
  return { row, input };
}

// Extended-thinking row: mode select (Off/On) + budget input + effort
// select. Which of them show depends on the selected model's thinking
// controls, so `getCaps` is injected (the model-row interplay lives in the
// controller). The values are the selected model's own: `load` takes them
// from a settings snapshot, on every model change.
function buildAiThinkingRow({ initial, putSettings, getCaps, getModel }) {
  const divider = document.createElement("hr");
  divider.className = "settings-divider";
  const row = document.createElement("div");
  row.className = "settings-row ai-row ai-thinking-row";
  const mode = document.createElement("wa-select");
  mode.size = "small";
  mode.setAttribute("label", "Extended thinking");
  mode.className = AI_THINKING_MODE_CLASS;
  const budget = document.createElement("wa-input");
  budget.type = "number";
  budget.size = "small";
  budget.setAttribute("label", "Budget (tokens)");
  budget.min = String(AI_THINKING_BUDGET_MIN);
  budget.step = "1024";
  budget.className = "ai-thinking-budget";
  const effort = document.createElement("wa-select");
  effort.size = "small";
  effort.setAttribute("label", "Effort");
  effort.className = "ai-thinking-effort";
  // Static options -- never replaced, so wa-select never loses its value.
  const [offOpt, onOpt] = [["off", "Off"], ["on", "On"]].map(([v, label]) => {
    const opt = document.createElement("wa-option");
    opt.value = v;
    opt.textContent = label;
    return opt;
  });
  mode.append(offOpt, onOpt);
  row.append(mode, budget, effort);
  // The selected model's saved values, and the model they belong to.
  let enabled = false;
  let savedEffort = "";
  let loadedModel = "";
  // Efforts the effort select currently lists (joined), to rebuild it
  // only when they change.
  let listedEfforts = null;
  const syncEffortOptions = (efforts) => {
    const key = efforts.join("|");
    if (key !== listedEfforts) {
      listedEfforts = key;
      effort.replaceChildren(...efforts.map((level) => {
        const opt = document.createElement("wa-option");
        opt.value = level;
        opt.textContent = THINKING_EFFORT_LABELS[level] ?? level;
        return opt;
      }));
    }
    // a level this model doesn't take reads as its default (the first)
    effort.value = efforts.includes(savedEffort) ? savedEffort : (efforts[0] ?? "");
  };
  // saved values the model can't take are overwritten, so they never
  // reach the UI; only once the values and the caps are the same model's
  const dropIncompatible = (caps) => {
    if (caps === THINKING_CAPS_UNKNOWN || getModel() !== loadedModel) return;
    const fix = {};
    if (enabled && caps.mode === THINKING_MODE_NONE) {
      enabled = false;
      fix[AI_THINKING_ENABLED_KEY] = false;
    }
    if (savedEffort && !caps.efforts.includes(savedEffort)) {
      savedEffort = "";
      fix[AI_THINKING_EFFORT_KEY] = "";
    }
    if (Object.keys(fix).length) putThinking(fix);
  };
  const sync = () => {
    const caps = getCaps();
    dropIncompatible(caps);
    row.style.display = caps.mode === THINKING_MODE_NONE ? "none" : "";
    const on = enabled || caps.always_on;
    offOpt.disabled = caps.always_on;
    onOpt.textContent = caps.always_on ? "Always on"
      : caps.mode === THINKING_MODE_ADAPTIVE ? "On (adaptive)" : "On";
    mode.value = on ? "on" : "off";
    const showBudget = on && caps.mode === THINKING_MODE_EXTENDED;
    budget.style.display = showBudget ? "" : "none";
    budget.disabled = !showBudget;
    syncEffortOptions(caps.efforts);
    effort.style.display = on && caps.efforts.length ? "" : "none";
  };
  const load = (settings) => {
    loadedModel = settings[AI_MODEL_KEY] || "";
    enabled = !!settings[AI_THINKING_ENABLED_KEY];
    savedEffort = settings[AI_THINKING_EFFORT_KEY] || "";
    budget.value = String(settings[AI_THINKING_BUDGET_TOKENS_KEY] || AI_THINKING_BUDGET_MIN);
    sync();
  };
  // Each carries the model shown, so it lands on that model's entry even
  // while a typed model id is still waiting to be saved.
  const putThinking = (fields) => putSettings({ [AI_MODEL_KEY]: initial[AI_MODEL_KEY], ...fields });
  mode.addEventListener("change", () => {
    enabled = mode.value !== "off";
    putThinking({ [AI_THINKING_ENABLED_KEY]: enabled });
    sync();
  });
  effort.addEventListener("change", () => {
    savedEffort = effort.value;
    putThinking({ [AI_THINKING_EFFORT_KEY]: savedEffort });
  });
  // On commit, not per keystroke: a delayed save could land after a model switch.
  budget.addEventListener("change", () => {
    const n = Number(budget.value);
    if (!Number.isFinite(n) || n < AI_THINKING_BUDGET_MIN) return;
    putThinking({ [AI_THINKING_BUDGET_TOKENS_KEY]: n });
  });
  load(initial);
  return { divider, row, mode, budget, effort, sync, load };
}

// Numeric agent-loop caps, two per row, in an accordion of same-height
// sections (one always open), so switching never moves the dialog: search
// limits (rounds, depths) and the play_out caps (ideas, moves per idea,
// fail margin, depth). Returns the area and its inputs (for the lockout set).
const AI_CAPS_GROUP = "ai-caps";
const AI_CAP_SECTIONS = [
  ["Search limits", [
    [[AI_MAX_TOOL_ROUNDS_KEY, "Max rounds", AI_ROUNDS_MIN],
     [AI_VERIFIER_MAX_ROUNDS_KEY, "Max subagent rounds", AI_ROUNDS_MIN]],
    [[AI_ANALYZE_MAX_DEPTH_KEY, "Max search depth", AI_DEPTH_MIN],
     [AI_VERIFICATION_DEPTH_KEY, "Min verify depth", AI_DEPTH_MIN]],
  ]],
  ["Ideas", [
    [[AI_MAX_IDEAS_KEY, "Ideas per turn", AI_IDEAS_MIN],
     [AI_PLAY_OUT_MAX_MOVES_KEY, "Moves per idea", AI_IDEAS_MIN]],
    [[AI_PLAY_OUT_MARGIN_KEY, "Fail margin (cp)", AI_PLAY_OUT_MARGIN_MIN],
     [AI_PLAY_OUT_DEPTH_KEY, "Search depth", AI_DEPTH_MIN]],
  ]],
];

function buildAiCapRows({ initial, debounce, putSettings }) {
  const deps = { initial, debounce, putSettings };
  const inputs = [];
  const area = document.createElement("div");
  area.className = "settings-row ai-row ai-caps";
  const sections = AI_CAP_SECTIONS.map(([summary, rows]) => {
    const body = document.createElement("div");
    body.className = "ai-caps-body";
    for (const pair of rows) {
      const row = document.createElement("div");
      row.className = "ai-caps-row";
      for (const [key, label, min] of pair) {
        const input = makeIntInput(deps, key, label, { min });
        input.className = "ai-cap-input";
        inputs.push(input);
        row.append(input);
      }
      body.append(row);
    }
    return sectionDisclosure(AI_CAPS_GROUP, summary, body);
  });
  area.append(...sections);
  enforceOneOpen(sections);
  return { area, inputs };
}

// Builds the Analysis settings tab. Returns { tab, panel } for insertion
// into the settings dialog's tab list. All server I/O flows through the
// passed-in helpers so this module stays UI-only.
//
// Rows are built by per-section factories above; this function owns the
// reactive controller -- provider selection drives derived
// visibility/lockout/model-routing across rows (applyAiProviderVisibility,
// applyAiEnabledLockout, refreshModelRow, syncThinkingOptions).
export function buildAnalysisTab({ api, initial, dialog, engineList, activeEngineId, putSettings, debounce }) {
  // setEngines() swaps these when the Engines tab adds or removes one.
  let engines = engineList;
  let activeId = activeEngineId;
  // Flat layout per spec: master toggle + provider + model + key/url, then
  // thinking + tunables (round/depth caps) as flat fields.
  const tab = document.createElement("wa-tab");
  tab.panel = SETTINGS_TAB_ANALYSIS;
  tab.textContent = "Analysis";
  const panel = document.createElement("wa-tab-panel");
  panel.name = SETTINGS_TAB_ANALYSIS;

  const { row: aiProviderRow, select: aiProvider, isAiOn } = buildAiProviderRow(initial);
  // Thinking settings are per model: the PUT's answer carries the new
  // model's, unless a later change already replaced it.
  const saveModel = async (model) => {
    const saved = await putSettings({ [AI_MODEL_KEY]: model });
    if (saved && saved[AI_MODEL_KEY] === initial[AI_MODEL_KEY]) aiThinking.load(saved);
  };
  const {
    row: aiModelRow, label: aiModelLabel, select: aiModelSelect, input: aiModelInput,
    lines: aiLinesInput, hint: aiModelHint, hintText: aiModelHintText,
  } = buildAiModelRow({ initial, putSettings, debounce, isAiOn, saveModel });

  // model id -> its thinking controls (/settings/ai/models), for the
  // current provider's list. The server re-resolves authoritatively at
  // stream time; here they pick the controls and drop saved values the
  // model can't take.
  let aiModelThinking = {};

  const liveModel = () => {
    const live = aiModelSelect.style.display === "none"
      ? aiModelInput.value
      : aiModelSelect.value;
    return live || initial[AI_MODEL_KEY] || "";
  };
  const thinkingCaps = () => (isAiOn() && aiModelThinking[liveModel()]) || THINKING_CAPS_UNKNOWN;

  // Forward-ref bridges: section builders wire these at construction, but
  // the controller fns are defined below. Thunks defer resolution.
  const aiKey = buildAiKeyRow({
    initial, dialog, putSettings,
    onKeyCommitted: () => refreshAiModels(),
  });
  const aiUrl = buildAiUrlRow({
    initial, dialog, putSettings,
    onUrlCommitted: () => refreshAiModels(),
    isExitTarget: (el) => !!el && aiProviderRow.contains(el),
  });
  const aiThinking = buildAiThinkingRow({
    initial, putSettings, getCaps: thinkingCaps, getModel: liveModel,
  });
  // Called on model/provider change to show the model's own controls.
  const syncThinkingOptions = () => aiThinking.sync();
  aiModelSelect.addEventListener("change", syncThinkingOptions);
  aiModelInput.addEventListener("input", syncThinkingOptions);

  const aiCaps = buildAiCapRows({ initial, debounce, putSettings });

  // Credential shape per provider: key-based shows the API key row;
  // URL-based (Ollama) shows the base URL row. "Engine only" hides both.
  function applyAiProviderVisibility() {
    const engineOnly = !isAiOn();
    const usesKey = KEY_BASED_PROVIDERS.has(aiProvider.value);
    aiKey.row.style.display = !engineOnly && usesKey ? "" : "none";
    aiUrl.row.style.display = !engineOnly && !usesKey ? "" : "none";
    // The thinking row's own visibility is syncThinkingOptions' (it
    // follows the model).
    syncThinkingOptions();
  }

  // Lines: engine mode only, and only for an engine whose probe found
  // MultiPV (multipv_max from the engines listing). Takes the engine id:
  // a wa-select reads back null while the dialog is still detached.
  function syncLinesVisibility(engineId = null) {
    const engine = !isAiOn() && engines.find((e) => e.id === engineId);
    aiLinesInput.style.display = engine?.multipv_max > MULTIPV_SINGLE_LINE ? "" : "none";
  }
  aiModelSelect.addEventListener("change", () => syncLinesVisibility(aiModelSelect.value));

  function showModelInput(reason) {
    // Fall back to free-text input when the provider can't be queried or
    // returns nothing. Hint slot is always reserved (CSS min-height); we
    // toggle text only -- no reflow on an appearing/disappearing error.
    aiModelLabel.textContent = "Model";
    aiModelSelect.style.display = "none";
    aiModelInput.style.display = "";
    syncLinesVisibility();
    aiModelHintText.textContent = reason || "";
    syncThinkingOptions();
  }

  function showModelSelect(models) {
    aiModelLabel.textContent = "Model";
    const shown = setModelOptions(aiModelSelect, models, initial[AI_MODEL_KEY] || "");
    // nothing saved: save the model the select shows -- setting its value
    // fires no change event
    if (!initial[AI_MODEL_KEY] && shown) {
      initial[AI_MODEL_KEY] = shown;
      saveModel(shown);
    }
    aiModelSelect.style.display = "";
    aiModelInput.style.display = "none";
    syncLinesVisibility();
    aiModelHintText.textContent = "";
    syncThinkingOptions();
  }

  // Engine-only mode: the model row becomes the analysis-engine picker.
  // Pre-selects the pinned engine (analysis_engine_id) or the active HvE
  // engine. No free-text fallback (engines are a closed set).
  function showEngineSelect() {
    aiModelLabel.textContent = "Engine";
    aiModelSelect.replaceChildren();
    for (const e of engines) {
      const opt = document.createElement("wa-option");
      opt.value = e.id;
      opt.textContent = e.name;
      aiModelSelect.append(opt);
    }
    // Pinned id may name a deleted engine; ignore it unless it still
    // exists or wa-select drops the value and renders blank.
    const has = (id) => engines.some((e) => e.id === id);
    const pinnedId = initial[ANALYSIS_ENGINE_KEY] || "";
    const engineId = (has(pinnedId) && pinnedId)
      || (has(activeId) && activeId)
      || (engines[0]?.id || "");
    aiModelSelect.value = engineId;
    aiModelSelect.style.display = "";
    aiModelInput.style.display = "none";
    syncLinesVisibility(engineId);
    aiModelHintText.textContent = "";
  }

  // Lazy fetch: on dialog open + provider/key/url changes. Failures
  // collapse to the free-text input with the server's error in the hint.
  let _modelsFetchSeq = 0;
  async function refreshAiModels() {
    const mySeq = ++_modelsFetchSeq;
    try {
      const r = await api("GET", "/settings/ai/models");
      if (mySeq !== _modelsFetchSeq) return;  // raced
      const models = (r && r.models) || [];
      aiModelThinking = (r && r.thinking) || {};
      aiKey.setNoKeyPrompt("");
      if (!models.length) {
        showModelInput("Provider returned no models -- enter one manually.");
      } else {
        showModelSelect(models);
      }
    } catch (e) {
      if (mySeq !== _modelsFetchSeq) return;
      aiModelThinking = {};
      const detail = apiErrorDetail(e) || "Provider unavailable";
      // No-key failures surface on the key input's placeholder; the model
      // hint stays blank so the same info isn't shown twice.
      if (detail.endsWith(NO_KEY_DETAIL_SUFFIX)) {
        aiKey.setNoKeyPrompt(NO_KEY_DETAIL_SUFFIX);
        showModelInput("");
      } else {
        // Genuine fetch failure: surface as a toast, not inline under the
        // Model field. Fall back to free-text entry with a blank hint.
        aiKey.setNoKeyPrompt("");
        showModelInput("");
        toast(detail, { variant: "danger" });
      }
    }
  }

  // Routes the model row by mode: engine picker when "Engine only", else
  // the provider's LLM model list. Single entry point so every caller
  // stays mode-correct.
  function refreshModelRow() {
    if (isAiOn()) refreshAiModels();
    else showEngineSelect();
  }

  aiProvider.addEventListener("change", async () => {
    // a list still in flight is the old provider's
    _modelsFetchSeq++;
    // Provider maps to two server fields: ai_enabled (off iff "Engine
    // only") and -- for a real provider -- ai_provider. "Engine only"
    // never overwrites the remembered LLM provider. After persisting,
    // re-read settings so model/key fields reflect THIS provider.
    if (isAiOn()) {
      await putSettings({ [AI_ENABLED_KEY]: true, [AI_PROVIDER_KEY]: aiProvider.value });
    } else {
      await putSettings({ [AI_ENABLED_KEY]: false });
    }
    // the old provider's map says nothing about this one's models
    aiModelThinking = {};
    try {
      const live = await api("GET", SETTINGS_PATH);
      initial[AI_MODEL_KEY] = live[AI_MODEL_KEY] || "";
      initial[AI_API_KEY_SET_KEY] = !!live[AI_API_KEY_SET_KEY];
      initial[ANALYSIS_ENGINE_KEY] = live[ANALYSIS_ENGINE_KEY] || "";
      aiModelInput.value = initial[AI_MODEL_KEY];
      aiThinking.load(live);
    } catch { /* refreshModelRow still runs */ }
    applyAiProviderVisibility();
    applyAiEnabledLockout();
    aiKey.setKeyPlaceholder();
    refreshModelRow();
  });
  applyAiProviderVisibility();

  // One Map drives BOTH the visual order (insertion order = render order)
  // and the lockout target set, so adding a row can't drift between the
  // two. Pair each row with the input(s) needing disabled when AI is off.
  // The provider select is the master and is never in this set. The model
  // row is the ONLY row that stays live when off (it becomes the engine
  // picker) so it carries no lockout inputs.
  const AI_ROWS = new Map([
    ["provider",         { row: aiProviderRow,         inputs: [] }],
    ["model",            { row: aiModelRow,            inputs: [] }],
    ["model-hint",       { row: aiModelHint,           inputs: [] }],
    ["api-key",          { row: aiKey.row,             inputs: [aiKey.input] }],
    ["base-url",         { row: aiUrl.row,             inputs: [aiUrl.input] }],
    ["thinking",         { row: aiThinking.row,        inputs: [aiThinking.mode, aiThinking.budget, aiThinking.effort] }],
    ["thinking-divider", { row: aiThinking.divider,    inputs: [] }],
    ["caps",             { row: aiCaps.area,           inputs: aiCaps.inputs }],
  ]);

  // LLM-only rows greyed out when provider is "Engine only". The model row
  // is excluded (engine picker in that mode). Values are retained
  // server-side; flipping back restores them.
  function applyAiEnabledLockout() {
    const off = !isAiOn();
    // Pull focus off the control before re-enabling so the user doesn't
    // see a focus-ring flash on an unrelated control.
    if (document.activeElement && typeof document.activeElement.blur === "function") {
      document.activeElement.blur();
    }
    for (const { inputs } of AI_ROWS.values()) {
      for (const el of inputs) {
        if (off) el.setAttribute("disabled", "");
        else el.removeAttribute("disabled");
      }
    }
  }

  for (const { row } of AI_ROWS.values()) panel.append(row);

  // Initial state: the select alone (buildAiModelRow), so a successful fetch
  // swaps nothing. The model row and its /models fetch wait for mount() on
  // first tab activation: Settings opened on another tab calls no provider.
  syncLinesVisibility();
  syncThinkingOptions();
  applyAiEnabledLockout();

  function setEngines(list, selectedId) {
    engines = list;
    activeId = selectedId;
    if (!isAiOn()) showEngineSelect();
  }

  return { tab, panel, mount: refreshModelRow, setEngines };
}
