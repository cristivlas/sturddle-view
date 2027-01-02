# AI Analysis & Commentary - Spec

Design spec for AI-driven analysis commentary that augments engine-based
analysis. Decisions captured from brainstorm.

## Goal

Add an AI agent that produces prose commentary alongside existing engine
output. Agent consumes engine eval/PV/depth and authors human-readable
analysis. Engine numbers remain the source of truth; AI is the narration.

## Stability

The agent loop and the engine checks are tuned against live tests across
providers (hosted and local) and are fairly stable. The balance is
delicate: time, tokens, pick quality, past-position depth and help for
weak local models all trade against each other. Changes to the round
loop (`ai_analysis.py`), the final check, depth caps and early stops
(`tools_engine.py`) or the shared prompt need the maintainer's approval,
a clear understanding of how those parts interact, and a live test.
Nothing that works today may regress.

## Scope

Three trigger paths:

1. Live during `play` mode (interactive game vs engine)
2. Live during `view` mode (PGN replay; on-demand)
3. Post-game batch analysis of a finished PGN

Tournament mode is out of scope.

## Architecture

### File placement

- **Server coordinator:** `server/sturddle_view/play/ai_analysis.py`
  holds `AIAnalysisCoordinator`. Composed by the play perspective
  alongside `HumanVsEngine` (not methods on it). Mirrors
  `TablebaseProber` / `OpeningBook` siblings.
- **Server providers:** `server/sturddle_view/llm/` package --
  `base.py`, `anthropic.py`, `ollama.py`, `openai.py`, `grok.py`,
  `gemini.py` (OpenAI and Grok share `responses_compat.py`'s Responses API
  translation and SSE loop; Ollama and Gemini share `openai_compat.py`'s
  chat-completions translation and SSE loop, and `responses_compat.py`
  reuses its SSE/usage plumbing), plus shared `tools.py`,
  `prompts.py`, `transcript.py`, `inline_tool_calls.py`,
  `harmony_strip.py`, `markdown_strip.py`.
- **Engine tools:** `server/sturddle_view/play/tools_engine.py`
  (`analyze`, `top_moves`, `recommend_move`, `validate_move`,
  `piece_at`); the narrator additionally has `delegate` (spawns a
  verifier sub-run) -- see §Planner + verifier subagents.
- **Scripts:** `server/sturddle_view/play/tools_script.py` (`run_script`
  and its sandbox) -- see §Code mode.
- **Events:** `ai_info` (prose stream), `ai_thinking`, `ai_tool_call`,
  `ai_tool_call_failed`, `ai_recommendation` on `events.py` `EventKind`.
- **Client panel:** `web/app/play-ai-window.js`; mirrors
  `play-commentary-window.js` (same `createDockableWindow` factory).
  `play.js` wires open/close + event subscription.

### Agent

- Tool-using LLM agent
- Multi-PV is optional capability, not assumed (engine support varies)
- Agent consumes engine output via tools, emits prose + structured
  annotations

### Agent loop

Implementation: `AIAnalysisCoordinator.run()` in
`server/sturddle_view/play/ai_analysis.py`.

One "turn" = one Analyze click. A turn runs N rounds, capped at the
"Max rounds" setting (`ai_max_tool_rounds`; env `SV_AI_MAX_TOOL_ROUNDS`,
default in `ai_analysis.MAX_TOOL_ROUNDS`).
Each round = one `provider.stream()` call. The coordinator owns
multi-turn assembly; the provider knows nothing about tool execution.

Round body, in order:
1. Stream chunks from the provider (`text`, `thinking`, `tool_use`).
2. Publish `text` deltas as `ai_info` events, `thinking` as
   `ai_thinking`. Every `tool_use` of the response runs, in order, its
   result in one message. Chosen before an earlier call's result, a
   second step of one idea (`one_step_per_idea`) or a second
   `recommend_move` (`one_pick_per_round`) in a round is refused; so is
   any call after a final pick, but one in the round the pick turned
   final doesn't count as a refusal round. A final pick restarts the
   chat: one message with the turn's findings asks for the explanation,
   with a system prompt that names no tools and none listed, so no
   provider or model has one to call. Providers send calls last, so
   text after a call (an inline call's made-up continuation) is skipped;
   thinking is kept.
3. Decide exit / continuation:
   - Clean round (no tool_use) -> break. Natural end of turn, unless the
     completeness nudge fires: with no accepted `recommend_move` yet, the
     narrator is re-nudged on every clean exit until one lands, stopping
     when a nudge drew no new attempt (stall). The nudged round forces a
     tool call where the provider honors `tool_choice` (Ollama and Gemini
     drop thinking for it), so the model can't exit in prose again
     without attempting a move. A silent round ends the turn, except
     once: silent right after a fresh rejected attempt draws one more
     forced nudge.
   - Tool_use pending -> append the assistant message; continue.
4. If a tool_use is pending: dispatch via the registry, append the
   `tool_result` user message (matching `tool_use_id`). Failures
   surface as `ai_tool_call_failed` events but do not break the loop
   -- the model can read the structured error and recover. Exception:
   a full context window (`ContextFull`, e.g. in a verifier sub-run)
   ends the turn with that error.
5. A round cut at its output-token cap (`truncated`, Anthropic) with no
   tool call and no prose correction is nudged to act ("think less, act
   now"), or after a final pick to explain it; a second such round in a
   row falls back to the best played-out move, as when rounds run out
   (when a pick is pending and something was played out); otherwise the
   round exits as usual.

The loop terminates on: clean exit (no tool_use),
`MAX_TOOL_ROUNDS` reached (`done.round_cap=true`), provider error,
or user cancel. Every exit emits a terminal `ai_info` event with a
`done` payload so the UI never hangs.

### Code mode

On by default; `SV_AI_CODE=0` turns it off. A provider can turn it off
for its models (`code_mode = False` on the provider class): Ollama does,
since small local models write scripts that don't run. Each turn follows
the provider running it. Implementation:
`server/sturddle_view/play/tools_script.py`.

The narrator calls `recommend_move` and `run_script` directly. Every
other tool, `delegate` included, is a function it can call only from the
Python script it passes to `run_script`: one script can rank candidates,
play the best ones out, red-team the survivor and branch on the replies,
and only the fields it assigns to `result` go back. That saves rounds,
and input tokens on every later round. The verifier scripts its tools
the same way.

- **Which tools:** a narrator tool whose `ToolSpec` sets `returns` (its
  result shape). `recommend_move` stays direct so the red-team hold, the
  final check and "Answer now" work as before.
- **What the model sees:** the functions' args, result shapes and notes,
  with an example, follow the `Tools:` block in the system prompt
  (`script_api`). `CODE_MODE_PROMPT_SWAPS` rewrites the rules worded for
  one call per round. A script-only tool called directly gets
  `unknown_tool` and a hint.
- **Inner calls** run through the same per-call path as direct ones, so
  idea and move caps, the played-out gate, UI events and the transcript
  still apply. Their ids are `<script id>.<n>`, and their rows nest under
  the script's. A script may play several steps of one idea, since it
  reads each reply first, and calls `delegate` at most once.
- **What always comes back:** `flagged` carries every error, failed
  step, cut-short result and note, even when the script drops it. A
  script that fails returns the error, its line and `outputs`, every
  call made before it.
- **Sandbox:** the source must pass an AST whitelist (no attributes,
  imports, `def`, `while` or item assignment) and runs in-process without
  builtins. Limits are counts, never wall clock: `SV_AI_CODE_MAX_CALLS`,
  `SV_AI_CODE_MAX_STEPS`, `SV_AI_CODE_MAX_SIZE`. It guards against model
  mistakes; it is not a boundary against hostile code.

### Planner + verifier subagents

The narration loop conflates two jobs -- narration (judgment, short prose
budget, voice rules) and verification (deep search, many tool calls, raw
eval). Splitting them keeps raw eval out of the narrator's context (a
structural fix for engine over-trust). Applies to both personas; only the
base system prompt differs.

**Split.** The narrator's registry holds `recommend_move`, `play_out`
(play an idea against the engine's replies, one move per call),
`top_moves` (rank its own candidate moves in one call), `report_line`,
`delegate`, `plan` (the playbook line on request), and the board-read
grounding tools `piece_at` / `validate_move` (no engine, no eval -- the
split keeps raw eval out, not board facts). The verifier registry holds
the search/inspection tools (`analyze`, `top_moves`, `test_aim`,
`piece_at`, `validate_move`); both registries
share one `search_cache`, so a position searched once isn't searched
again across them. It is kept across turns while the position and the
analysis engine (binary, args, options) stay the same; refutations are
cleared each turn. A cache hit republishes the stored result as
`engine_info`, so the board arrow and Search Lines follow the move now
under consideration exactly as a live search would.

**Flow per turn** (docs/ai-analysis-skin-in-the-game.md): the narrator
names a few ideas (a first move plus its aim), plays each out with
`play_out`, then red-teams the strongest survivor's aim with
`delegate(move, aim, question)`; each call spawns a verifier sub-run
(`AIAnalysisCoordinator._run_verifier`, verifier prompt + registry, no
`delegate` -- one level deep). The verifier is an adversary on the aim:
it must call a tool on its first round (structurally forced via
OpenAI-compat `tool_choice: required`; Anthropic is never forced -- newer
models reject it and no capability flag detects it -- so the nudge
covers it), must test a reply with `test_aim` before concluding (an
untested verdict draws one nudge, then is dropped as
`verdict_withheld`), and returns a one/two sentence holds/refuted
conclusion that lands as the delegate tool_result. The canonical SAN and
the aim are prefixed to the delegated question ("Move under test: ...
Aim: ...") so the verifier knows what is under attack regardless of the
narrator's phrasing; `test_aim` reads them from the coordinator
(`active_aim`). The narrator narrates and calls `recommend_move`.

**Verdict gate.** The verifier never talks to the user: its prompt drops
the reader-facing rules (voice, length, audience) for an output rule (the
reply is parsed by a program; no questions or conversation). The server
enforces it: a reply not opening with "holds"/"refuted" draws one nudge,
then is dropped (the narrator gets `verdict_withheld`), never shown or
passed on. `no_verdict` is reserved for a sub-run the round cap cut short
(the client's gear deep-links to "Max subagent rounds"; more rounds won't
fix a withheld verdict). `delegate` then withholds (as `verdict_withheld`)
a verdict whose reason
misstates the board -- a board-check flag, or any illegality claim (the
move under test is legal by construction); moves of the lines the
sub-run's `test_aim` calls replayed are exempt -- and a "refuted" no
`test_aim` result in that sub-run backs. A backed refutation carries its
line (`refutation`) for the narrator to narrate.

**Aims that test nothing.** `delegate` refuses, before any sub-run, an
aim that is the move itself (or its own square), an opponent's move, or a step `play_out`
saw fail in that line (the error names the steps it kept), and a move
while the engine's own move at the root has not been played out (its
pick would be rejected for it). The same move and aim asked again get
the first answer.

**Red-team hold.** The first accepted `recommend_move` of a turn whose
move was never red-teamed is held once (`error=red_team_first`) and the
model is asked to red-team the move first; a stalled model still gets
its pick on the next attempt. A pick sent in the same round as a
red-team that refuted its aim is held once too (`verdict_unread`). Not held: a move `recommend_move`
switched in itself (`replaced`) or settled as final (`final`), the book
move, and a re-accept of the turn's recommended move. A refutation no `test_aim` backed counts
as a verdict (the withheld envelope carries `move_survived`): the aim
survived the adversarial check. Enforced in the loop, both personas, only
when `delegate` is registered. This supersedes the earlier
commentator-only compare-first hold (a `top_moves` ranking does not
satisfy it -- ranking is not an adversarial check).

**Verifier sub-run is silent except tool calls.** Its tool-call
events forward to the UI (nested under the originating "Verifying line" row
via `parent_tool_use_id`); its prose/thinking are suppressed. Thinking is
forced off for the verifier (the engine does the reasoning; thinking only
adds latency x fan-out and risks Ollama `<think>` leaking into the verdict).
A model that can't turn thinking off (Anthropic's always-on models, Gemini
2.5 Pro and 3+, OpenAI and Grok models without effort "none") still thinks
there, at the saved effort. Off is asked for explicitly where the model thinks by
default: `reasoning_effort: "none"` on Gemini 2.5 non-Pro, effort `none`
on OpenAI and Grok models that take it, and low effort on Claude Opus 5, Sonnet 5
and Haiku 5.5 (Anthropic advises against disabling thinking there).

**Anti-hallucination.** Grounding is prompt-driven plus the tools the
model can consult: `piece_at` settles a square, `report_line` replays a
line's legality, `top_moves`/`recommend_move` score moves, `tactics`
lists the pins and forks actually on the board. Wrong tactical
judgment is caught by requiring a tested reply before a verdict (the
verifier must call `test_aim` before concluding).

A light post-hoc prose check (`llm/position_check.py`) runs over the
single current board only: piece-on-square, file, bishop-color,
file-openness, square-occupancy, "<move> is illegal" and line claims,
plus pin/fork claims (see §Tactical grounding). A flag becomes a
clarifying question to the model ("do you mean a past or hypothetical
position?"), never a rewrite demand. Each flagged item draws that question
once per turn: a re-flag (the model's acknowledgment repeats the wrong
phrase) is struck in the UI but skips the judge and the corrective, so the
turn ends instead of looping to the round cap. The earlier multi-board
legality validator was removed (branch history).

**Position judge.** Before the flags act, an LLM judge
(`llm/position_judge.py`, `SV_AI_SEMANTIC_CHECK`) is handed each flagged
label with the board fact that makes it false and asked whether the prose
places the item in another position (earlier, or later in a line under
analysis). It can only tag a flag, never add one; a parse failure or
provider error tags nothing. A tagged flag is not struck; instead the
narrator is asked once per item to name that position from then on (moves
with numbers, or the earlier move it came before). That ask never forces a
round of its own -- it rides along a corrective or a pending tool call --
since the unstruck prose would otherwise be repeated verbatim. Fact-class
flags (bishop color etc.) skip the judge: the regex verdict is final.

**Tool-name leaks.** Board-independent: a tool name or result key written
into prose (`recommend_move`, "Recommend Move:", "Verdict:") is a rule
violation, not a board error. A new leak hides the whole round's prose
from the reader (`ai_position_note.hide_prose`) and the corrective cites
the rule and asks for the analysis again; a repeat draws no retry, so it is
struck instead of hidden (hiding would leave the reader nothing). The
narrator prompt says leaking prose is withheld and must be rewritten.

**Tactical grounding (pins and forks).** Models write "the knight is
pinned" or "forks king and rook" from pattern memory, not the board.
One shared core, `play/tactics.py`, pure functions over a board:

- `pins(board, color)` -- one ray walk per enemy slider: the first piece
  met is `color`'s, the next is that side's king or queen. King and
  queen shields only; no rook/minor relative pins (simplicity).
- `forks(board, color)` -- one piece attacks two or more targets; a
  target is the king, queen, a rook, or any undefended piece. A king
  attacker counts undefended targets only.
- Each hit carries attacker square, pinned/forked squares and the shield.
- Skewers: out of scope (rare in model prose).

Consumers:

- `tactics` tool (board-read, no engine; both registries like `piece_at`).
  FEN in, both colors' pins + forks out. Prompt rule: call it before
  writing "pin", "pinned", "fork", "forks" about the current position.
- `iter_false_tactic_claims(text, board)` in `position_check.py`:
  pin/fork verb near a piece word or square; flagged when that piece or
  square is not in the tactics result. A bare "pin" with no target is
  ungroundable and is not flagged. Rides the existing judge flow.

Rejected: structured JSON verdicts (small Ollama models emit malformed
JSON -> json-repair dependency). Prose avoids it.

**Accepted limitation.** With the registry split, the narrator's only engine
gate on its pick is `recommend_move`'s A/B dominance check; it does not
separately validate the line behind the move. The dominance check rejects a
move the engine's best beats by margin -- the guard that matters; deeper
line-validation is the model's job via `play_out` and `delegate`. One
margin regardless of standing (`SV_AI_RECOMMEND_MARGIN`); a side ahead
cannot recommend a repetition (docs/ai-playbook-spec.md §Gate).

**Settling on a move.** Only a move the narrator played out (a first
step of `play_out` ran with it, failed or not) is taken; among those the
best-scoring survivor wins. When the engine's best beats the recommended
move by more than the margin, `recommend_move` rejects it with "a stronger
move exists" and names it in `engine_best` (`top_moves`' entries still
carry no engine line): the model gets what the search found and still
decides -- it plays the move out before it can recommend it. A move within the margin is accepted even if the engine's pick was
never played out. The last accepted `recommend_move` is the turn's pick
and drives the on-board arrow (via the end-of-turn `ai_recommendation`
verifier search).

**Live games.** A position with no recorded next move (a game in play,
or a viewed game at its last ply) is live: what follows is unknown.
There `recommend_move` searches at `SV_AI_ANALYZE_MAX_DEPTH` when the
model gives no depth or the move is quiet (no capture, check or
promotion) or a sacrifice (it gives material up on its square: what it
is for shows late); a lower depth stands only for a forcing move. The
blunder check and the dominance check share one 2-line MultiPV search
(the move searched alone only when it isn't in the lines). At max depth
a pick outside the lines is swapped at once, with no search of its own,
unless a search of it alone at least as deep rates it above them; a
stronger move beats the pick at any margin and becomes the
recommendation (`replaced`, unless it repeats while ahead), its line
returned for the model to cite as if played out. Final picks (`final`)
end the turn's tool use: further calls are refused and the model
explains.

*Early stop.* A search of every move from the live position stops once
one move is clearly best: ahead of the second line by `SV_AI_SETTLE_GAP`
in winning chances, for `SV_AI_SETTLE_STABLE` depths in a row, from
`SV_AI_SETTLE_DEPTH_MARGIN` plies short of the max depth. The position
is then settled: `recommend_move` takes the settled move as final, the
model's or in its place, with no gate or further search, and `analyze`
says so. When the recommended move already has a deeper, stable search
of its own, the 2-line check stops once every other move trails it by
the gap (its depth measured from the check's). At max depth the search
of a move alone stops once it trails the best other move by more than
`SV_AI_RECOMMEND_MARGIN` for the same number of depths -- it is swapped
or rejected either way (not for a sacrifice, nor a move whose searches
disagreed). Two same-depth searches of one move that disagree
by the gap mark it unstable: its next search goes
`SV_AI_UNSTABLE_EXTRA_DEPTH` plies deeper, and it can't settle a pick.

**Out of rounds.** `SV_AI_FALLBACK_ROUNDS_LEFT` rounds before the cap, a
narrator with no pick but a played-out move is told to recommend now; from
then on `recommend_move` takes the best played-out move unconditionally
(a move not played out is replaced by the one with the best eval after
its first step; a dominated one is flagged `weaker_than_best`), with no
red-team hold. Nothing played out, or the nudge ignored: the turn ends
without a recommendation. A model stuck making one call for no progress
(failing again, or coming back the same) `SV_AI_MAX_SAME_CALLS` times in
a row gets the same nudge with rounds to spare; with nothing to fall
back on, the turn ends there instead of at the round cap.

The dominance check runs two searches -- the engine's free best as the
baseline, then the candidate restricted -- and reports each as a progress
step (`llm/tool_progress.py`: a context-scoped reporter the coordinator
installs around every dispatch). Each step lands in the panel as a sub-row
nested under the `recommend_move` row (`engine_best`, `search_move`),
filled with its result (move, eval, depth) when the search finishes, so the
row names the search the arrow and Search Lines are showing. When the
candidate IS the engine's best, the restricted search is skipped: the
baseline already searched that line and the check never rejects the
engine's own pick.

### Tools (v1)

- `analyze(fen, depth=None, lines=None)` - engine search; spawns throwaway engine
  via existing `_spawn_engine()` pattern. Depth-only (no time limit):
  a timer firing before the depth completes makes the bestmove
  non-deterministic on near-equal candidates. `lines`: ranked MultiPV
  lines, capped by Lines and the engine's MultiPV max; offered only when
  the cap >= 2. In a live game a request is capped at
  `SV_AI_SEARCH_DEPTH` (the pick's final check searches deep), and
  `limits_used.note` says so; past positions keep the max. SHIPPED.
- `validate_move(move)` - legality check for UCI or SAN move strings
  against the live position. Tool card asks the model to pre-check
  before naming a move as playable. SHIPPED.
- `piece_at(square)` - report the piece occupying a square in the
  live position (or null when empty). Tool card asks the model to
  pre-check before naming a piece on a specific square. SHIPPED.
- `top_moves(moves, depth=None)` - rank the model's 2..`SV_AI_TOP_MOVES_MAX_N`
  candidate moves in the live position. Operates on the live board via
  `board_provider` (no FEN input). Uses UCI `searchmoves` (python-chess
  `root_moves` kwarg). MultiPV engine: one search for all candidates
  (ignores Lines); otherwise one search each. Capped at
  `SV_AI_SEARCH_DEPTH` in a live game, as `analyze` is. Past the live
  game the engine's own move joins the list, flagged `engine_pick`.
  SHIPPED.
- `report_line(moves)` - pure legality replay of a SAN/UCI continuation
  (no engine); grounds any line the narrator names before naming it.
  Capped at `SV_AI_REPORT_LINE_MAX_PLIES`. SHIPPED.
- `play_out(idea, move)` - one step of an idea against the engine's best
  reply; one line per idea label; a step dropping the mover's eval past
  `SV_AI_PLAY_OUT_MARGIN` fails and is not kept, except a sacrifice and
  the forcing moves after it (searched deeper, kept with a note; never a
  step into mate). Each step returns `engine_best`, the engine's best
  where the model just moved. A move that fails to parse in an idea with
  moves comes back with the idea's `line` and a note that the label
  continues it (an illegal one also with `legal_moves` for that piece).
  Steps of different ideas
  may go out together; a second step of one idea in a round is refused
  (`one_step_per_idea`), except inside a script. A new idea that opens
  with a first move already played out takes no idea slot.
  Narrator-only. SHIPPED.
- `test_aim(reply)` - the verifier's attack on the delegated aim: reply
  soundness, then the aim forced along the free line for
  `SV_AI_AIM_HORIZON` moves; a line that ends early with the aim never
  legal is `untested`, not refuted. Up to `SV_AI_VERIFIER_MAX_REPLIES`
  replies per delegate; a reply tested again returns its first result
  without using one. Verifier-only. SHIPPED.
- `plan()` - the playbook's plan line for the live position; input for
  the narrator's ideas, not the answer. Narrator-only. SHIPPED.
- `related_openings(family=None)` - pure lookup over the vendored opening
  dataset: returns a family's sibling variations with canonical SAN lines,
  grounding variation contrast in real lines instead of model memory.
  Narrator-only, capped at `SV_AI_RELATED_OPENINGS_MAX_N`. SHIPPED.
  (Supersedes the originally planned `opening_lookup()`.)
- `material(fen)` - per-color piece counts, no values assigned; grounds
  material claims. SHIPPED.
- `tactics(fen)` - pins (to king or queen) and forks for both colors;
  pure board read, no engine. Grounds tactical vocabulary and feeds the
  prose check. See §Tactical grounding. SHIPPED.
- `tablebase_probe()` - wraps existing `TablebaseProber` (Syzygy WDL/DTZ);
  pending. Register conditionally on `engine_default_syzygy_path` being
  set so the tool never appears for users without tablebases.
- `compare_moves(fen, [moves])` - same `searchmoves` blocker as
  `top_moves`; pending until engine supports it.
- `get_position(ply)` / `get_pgn_range(from_ply, to_ply)` - low
  priority; full PGN is already in the turn's position data.

#### Tool-registry-as-source-of-truth

The system prompt's `Tools:` block is rendered by iterating
`ToolRegistry.specs()` -- each tool's `description` field flows into
both the wire schema sent to providers and the prose listed in the
prompt. Adding a tool requires no manual edit to the prompt; removing
one cannot drift.

Per-tool usage guidance (how to interpret results, edge cases) lives
in **tool cards** -- see §Skills layer below. In code mode a script-only
tool's card (or its `script_note`) is part of the functions list instead.

### Skills layer

A "skill" is any chunk of procedural guidance the agent reads on
demand. The umbrella keeps the cold system prompt small as the toolkit
grows; the current prompt already carries multi-paragraph usage rules
per tool, and adding more tools the same way dilutes every rule's
attention weight (the documented failure mode behind the chess
hallucinations the tools and prompt grounding aim to prevent).

Not to be confused with Anthropic Agent Skills (the product feature).
Same underlying principle (lazy-load on demand), different unit,
trigger, and loader.

#### Tool cards (v1)

A tool card is a multi-line string of post-call usage guidance attached
to a `ToolSpec`, distinct from the `description` field (which the
model sees every turn to decide whether to invoke).

| Lives in `description` (cold prompt, every turn) | Lives in card (lazy, on first call this turn) |
|---|---|
| One-sentence purpose | Output interpretation rules |
| Gating rule -- when to call, when not | Edge cases, common mistakes |
| Anything needed to decide whether to invoke | Worked examples, mode-specific nuance |

Descriptions may absorb gating rules from `SYSTEM_PROMPT_RULES`;
gating must stay in the cold prompt because the card never loads
until after a call.

**Storage.** Inline string on the `ToolSpec` (no separate files).
Tools are registered statically; one place reads the tool's full
contract.

**Injection.** On the first call to a tool in a given turn, the
coordinator appends the card as a separate `{type:"text"}` content
block *inside* the `tool_result` user message:

```
assistant: [tool_use validate_move ...]
user:      [
             {type:"tool_result", content: <data>},
             {type:"text", text: <card>},   # first use only
           ]
```

Subsequent calls to the same tool in the same turn do not re-inject.
A per-turn `cards_injected: set[str]` tracks this in the `run()`
scope (no cross-turn state). Rationale for the separate content block
(vs string-prefix on `tool_result`, vs a separate user message):
keeps `tool_result.content` as pure tool output (clean for
transcripts/replay), stays within one user message per assistant turn
(Anthropic alternation), composes cleanly when parallel tool use is
enabled later (N tool_results + N cards in one message), and Ollama
translation already splits mixed-content user messages correctly.

**Caching interaction.** Prompt caching is not wired up today (the
system block is sent with no `cache_control` markers). The card
placement is forward-compatible if it is added later: cards land deep
in the message list (after tool calls), so they would not invalidate a
cached system + initial-message prefix.

#### Future skills (not v1)

- **Position-type playbooks** -- promoted to its own spec, see
  `docs/ai-playbook-spec.md`. Named position types (IQP,
  Lucena/Philidor) stay future work on top of it.
- **Opening-repertoire hints** -- once a known opening is identified
  (we already pass `opening_name`/`opening_eco`), inject
  opening-specific motifs. Same authoring-cost caveat.
- **Mode-specific procedures** -- post-game commentator mode could
  load a card on critical-moment selection that coach mode does not.

These share the lazy-load principle but trigger on signals other than
tool invocation. The harness needs a more general "skill manager"
once the second axis lands; until then a `set[str]` inside `run()` is
enough.

### Initial context vs. tool-driven discovery

- Full PGN + per-ply eval array injected into the turn's position data,
  in the system prompt; the user message is only the mode's request
  (chess games are small: ~80 plies SAN < 2k tokens typically)
- The side to move is stated explicitly (never re-derived from FEN). In
  coach mode the position data also names who plays which color ("Sides: the
  player plays black; the engine plays white.") and tags the mover
  ("Side to move: black (the player)"), so a weak model doesn't take the
  engine's side or mistake the side to move for the player's.
- `get_position` / `get_pgn_range` remain available as tools but are
  expected to be rarely needed in path 3; primary value is live mode
  (game grows turn by turn) and heavily-annotated re-runs

### Engine lifecycle for `analyze` tool

- One throwaway engine per `analyze` call (pool later if perf demands)
- Same binary as active gameplay engine
- Stop sequence (matches existing `cancel_analysis` pattern):
  1. UCI `stop`
  2. Grace timeout (env-var configurable)
  3. Transport close / process kill
- Tool implementation enforces caller's limit - no runaway engines

### Providers

Five supported providers, all pluggable behind a common abstraction:

- Anthropic (native tool use)
- Ollama (OpenAI-compatible tool format; translation layer)
- Gemini (OpenAI-compatible SSE against Google's endpoint; Bearer key)
- Grok (Responses API SSE, stateless `store: false` with
  `include: ["reasoning.encrypted_content"]` and per-turn
  `prompt_cache_key`; `/v1/language-models` listing; Bearer key from
  console.x.ai)
- OpenAI (Responses API SSE, stateless; each round's output replayed via
  `provider_output`, below; Bearer key from platform.openai.com -- billed
  separately from a ChatGPT subscription)

Anthropic's adaptive thinking shares `max_tokens` with the answer, so a
model that thinks adaptively gets `SV_AI_THINKING_MAX_TOKENS`. Its
signed thinking blocks go back verbatim on tool rounds (kept with the
round's raw text and calls in `provider_output`), with
`block_binding.prefix_mismatch_behavior: "drop_block"` under the
`thinking-binding-controls-2026-08-01` beta, so a block whose history
changed is dropped instead of failing the request.

Common interface modeled on a `generate_thinking_stream_with_tools()`
shape: streaming response, tool-use loop, tool_result blocks fed back as
user messages. Anthropic format is canonical; Ollama provider translates
to OpenAI function-call format on the wire.

**Canonical wire shape = Anthropic.** `ToolRegistry.schemas()` exports
`{name, description, input_schema}` (the Anthropic shape) and that is
what providers receive in `tools=[...]`. Ollama translates to OpenAI's
function-call shape on the wire (same translation applies to `tool_use`
chunks and `tool_result` blocks). Alternative considered and rejected:
a neutral internal shape each provider serializes -- extra code with
no payoff while Anthropic is the lead provider and we want zero
translation cost on the happy path.

**Loop ownership: coordinator, not provider.** Provider surface is
`stream(system, messages, tools=None) -> AsyncIterator[ProviderChunk]`
-- one HTTP round per call, no awareness of tool execution or
multi-turn assembly. The coordinator owns tool registry + dispatch,
message accumulation across rounds, cancellation, and budget
enforcement. Alternatives considered: *provider owns the loop*
(cluesmith-style) hides too much in the provider and every new provider
re-implements it; *bidirectional single-HTTP stream* saves connection
setup and unlocks parallel tool use naturally but bigger provider
surface, harder cancellation, and Ollama needs a translation shim.
Accepted cost: one HTTP/TLS connection per round (pool later if
warranted).

**Opaque round replay: `provider_output`.** A provider that must send a
round back as it produced it (OpenAI and Grok: reasoning items and
assistant messages, with OpenAI's `phase`, in order) emits one `provider_output` chunk per round, before any
`tool_use`. The coordinator stores it on that round's assistant message
under `provider_output` without interpreting it; the provider replays it,
leaving out calls the coordinator didn't keep. Other providers never emit
it, so their messages never carry the key.

**Ollama thinking off = explicit `reasoning_effort: "none"`.**
Thinking-capable models (e.g. granite4.2) reason by default when the
request is silent, so off requests say "none". Some thinking-only models (e.g.
qwen3:4b) ignore it and write their reasoning into visible text ending
in a bare `</think>`. A lazy one-time probe per (base URL, model) --
tiny prompt, stopped at the tag -- detects them; they get no "none", so
their reasoning stays on the dropped `reasoning` channel. A real reply
carrying the tag stops "none" for the rest of that turn only (the provider
lives one turn): a flagged model reasons with no cap, so a process-wide
flag let one stray tag cost every later turn (one live round ran 9
minutes). Failed probes are not cached.

### Configuration

- All major settings editable from UI (no server-only requirement)
- API key handling:
  - **Storage backend (cross-platform):** Python `keyring` library
    (macOS Keychain, Windows Credential Manager, Linux Secret Service
    via libsecret/kwallet).
  - **Per-provider keys:** service name `sturddle-view`, account name
    `ai_api_key_<provider>` (e.g. `ai_api_key_anthropic`). Lets multiple
    providers coexist without a single shared slot.
  - **Read order:** keyring → `SV_AI_API_KEY` env var → empty.
  - **Headless / no backend:** Linux containers may lack a secret
    service daemon; fall back to env var (server mode). Surface the
    backend used in logs.
  - **UI:** never receives the full key; GET returns masked string
    when set, blank when unset. PUT writes through to keyring.
  - **Manual clear (when the user revokes a key out-of-band):**
    - **macOS:**
      `security delete-generic-password -s sturddle-view -a ai_api_key_anthropic`
    - **Windows:** Credential Manager UI (Control Panel ->
      Credential Manager -> Windows Credentials -> remove the
      `sturddle-view` / `ai_api_key_anthropic` entry) or
      `cmdkey /delete:sturddle-view`
    - **Linux:**
      `secret-tool clear service sturddle-view account ai_api_key_anthropic`
- UI never receives full API key back; masked status only
- **Per-provider model memory:** server stores `ai_models: dict[str, str]`
  keyed by provider name; the active `ai_model` is a computed property
  reading `ai_models[ai_provider]`. Flipping providers in the Settings
  dialog restores the previously-selected model for the new provider
  (or empty when never set). Adding a new provider does not bump the
  persistence schema -- the dict gains a key at runtime.
- **Per-model thinking memory:** server stores `ai_thinking`, provider ->
  model id -> `{enabled, budget_tokens, effort}`; the `ai_thinking_*` wire
  fields read and write the current provider + model's entry. A model with
  nothing saved starts with thinking off and the global
  `ai_thinking_budget_tokens`. `/settings/ai/models` reports each model's
  thinking controls (`mode`, `always_on`, `efforts`) and the Settings
  dialog offers only those. Effort "" (Default) sends no level: the
  model's own default. Anthropic's levels come from the Models API;
  Gemini's, Grok's and OpenAI's from per-model tables copied from the
  vendors' docs. A model missing from a table gets
  on/off only. A saved value the model can't take (thinking on for a
  model without thinking, a level it doesn't offer) is overwritten when
  the dialog shows the model, and ignored by the provider until then.
- **Gemini thinking:** sent as `extra_body.google.thinking_config` with
  `include_thoughts` (it can't ride with `reasoning_effort`): a
  `thinking_level` on 3+ and `-latest` aliases, a `thinking_budget` on
  2.x. A `-latest` alias offers the levels every listed model of its kind
  (flash, flash-lite, pro) takes; the API doesn't say what it points to. Thoughts stream inline as `<thought>...</thought>` and are split
  into thinking. Off sends `reasoning_effort: "none"` on 2.5 non-Pro;
  2.5 Pro and 3+ can't turn thinking off. 3.x thinks but returns no
  thought text over the compat surface.
- **OpenAI thinking:** Responses API `reasoning` with a summary. Models
  the table lists as non-reasoning (gpt-4.1, gpt-4o) get no thinking
  control and no `reasoning` field. Effort `none` is never offered as a
  level: off sends it, on models that take it; models without it are
  always on.
- **Grok thinking:** Responses API with `include: ["reasoning.encrypted_content"]`
  (no `summary` request field). Only `grok-4.3` accepts effort `none` to
  disable reasoning; `grok-5`, `grok-4.7`, `grok-4.6`, `grok-4.5`,
  `grok-4`, `grok-build`, `grok-code-fast`, `grok-3-mini` and
  `*-reasoning` models are always on (`effort` levels per
  model table). Non-reasoning variants (`*-non-reasoning`, `grok-3`,
  `grok-2`) get no thinking control and omit `reasoning` and `include`.
  Multi-agent models are left out of the model list: they take no
  function tools.
- All numeric tunables: named module constants, env-var override (SV_
  prefix), optional UI exposure

## Triggers & Modes

| Mode | Game state | Button action | Path |
|------|-----------|---------------|------|
| play | in progress | live coach commentary (one-shot per click) | 1 |
| play | finished   | post-game analysis | 3 |
| view | navigating | live commentator on current position | 2 |
| view | analyze-all | post-game analysis over full PGN | 3 |

- Same ribbon Analyze button across modes; semantics shift by state
- Manual trigger only (no auto-on-game-end in v1)
- Re-run allowed (overwrite); confirm prompt if prior AI annotation exists
- Cancel aborts both engine and LLM as a single user-facing task
- Cancel is hard-stop: kill current tool + LLM stream, drop agent loop;
  no cooperative wrap-up turn (UI shows partial prose as-is)
- Tool use is sequential, except parallel `play_out` steps of different
  ideas (dispatched in call order)
- Forward-looking: parallel tool use is desirable later (latency + token
  savings). Design the tool dispatcher and cancellation to tolerate
  concurrent tool execution from day one even though v1 runs one at a
  time — i.e., per-call cancellation tokens, no shared mutable scratch
  between tools, results keyed by tool_use_id. Flip is then a config
  change, not a refactor.

### Live session model (paths 1, 2)

**Indefinitely postponed.** Each Analyze click is a fresh one-shot
turn (cold system prompt with the position data + the mode's request,
no carry-over). The
rolling-session design below is recorded for posterity; client/server
code MUST NOT assume any of it.

- Rolling agent session for the lifetime of the game (not per-click)
- System prompt + accumulated turns persist across Analyze invocations
- Prompt caching (Anthropic native) covers system + early turns
- Session reset on: new game, takeback past an annotated ply, mode swap
- On Analyze click: agent decides what to discuss given session history
  (coach judges relevance — recent move, position, strategic arc — no
  forced focus from the UI)

## Output Format

### Prose

- Streamed live to UI (token-by-token)
- Coach persona in live `play` mode
- Commentator/analyst persona in `view` and post-game

### Structured annotations

- Per-move records (ply, severity, theme, text)
- Persisted to PGN only for path 3 (post-game)
- Live commentary (paths 1, 2) is ephemeral - not persisted
- PGN format: standard `{}` comments; portable
- Metadata: provider/model captured in `[Annotator "..."]` PGN tag

### PGN write path

- Single helper (e.g., `apply_comment(node, prose, *, machine_token=None)`)
  owns the "user prose first, machine token appended" composition rule;
  AI write path calls the same helper
- Re-run on path 3: if any target ply already has prose, prompt user —
  Overwrite / Cancel / Save backup (.bak sibling file, exact format TBD
  at impl)
- AI prose lands in the same per-ply comment slot as human prose
  (concatenated). Round-trip caveat: re-imported AI prose is
  indistinguishable from human prose to the sanitizer — accepted
  trade-off, mirrors the eval/time-token convention

### Citations

- Cite engine eval numbers explicitly in prose
- Engine named once per game:
  - Live: brief inline mention
  - View/post: PGN `[Annotator]` tag

### Opening links

Opening names in the prose become links that play the opening's line on
the board.

- **Scope.** Only the openings the turn put in front of the narrator:
  the opening the game is in (named in the position data) and every row a
  `related_openings` call returned this turn. The coordinator keeps those
  `Opening` records (moves included) for the turn and drops them at its
  end. A name the model recalls on its own gets no link. Narrator prose
  only.
- **Matching (server).** One scan of the round's prose for those
  openings' names, longest match at each word; matches never overlap.
  Prose and names are tokenized the same way: punctuation dropped,
  whitespace collapsed ("Sicilian Defense: Grand Prix Attack, Schofman
  Variation" == "Sicilian Defense Grand Prix Attack Schofman Variation").
  Sentence punctuation (`.!?;`) between words is kept as a token, so a
  match never spans a sentence break the name lacks ("St. George Defense"
  matches; "the Sicilian. Defense" does not).
  - *Full name:* case-insensitive.
  - *Short form:* the name with leading parts dropped at a `:` or `,`
    ("Bellon Gambit" for "English Opening: King's English Variation,
    Bellon Gambit"). At least two words
    (`SV_AI_OPENING_SHORT_FORM_MIN_WORDS`), opening with a capital, and
    capitalized as in the book, so "the closed center", "the main line"
    and "answers with d5" (tail of "Polish Opening, with d5") stay plain.
    A short form that fits two of the turn's openings links neither.
  - *Other openings:* the full name of any book opening outside the
    turn's set is taken whole and left plain (word trie over every book
    name), so a short form inside it is not linked: "Exchange Variation"
    in "French Defense Exchange Variation" is not the turn's Caro-Kann
    Exchange. Likewise a short form right after capitalized words that
    are all words of one other book opening going by the same short form,
    one of them not in its own opening's name ("French Exchange
    Variation", "Winawer Advance Variation", "King's Exchange Variation",
    "Najdorf English Attack" when the turn's English Attack is the
    Taimanov's; possessives too: "Queen's Gambit's Exchange Variation"):
    the whole phrase, including any name already found in it, is left
    plain. Words no such opening has do not block it ("The Advance
    Variation", "Black's Advance Variation" link), nor do its own name's
    words ("Caro-Kann Exchange Variation" links). A short form equal to
    another opening's full name ("St. George Defense") is left plain.
  - *Misses:* reworded names ("Closed Sicilian") do not match -- no link.
  - *Accepted gap:* another opening named after the short form ("the
    Exchange Variation of the French") is not detected, so that short form
    can link to the wrong opening.
- **When.** Only for a round whose prose passed the position check. A
  flagged round's prose is struck and folded into its revision, so it
  carries no links.
- **Wire.** `ai_opening_links` event: `{round, items: [{surface, uci}]}`.
  `surface` is the exact prose span (original case and punctuation);
  `uci` is the opening's move list from the start position. A null `uci`
  marks a span to leave plain: a name not linked (another opening's, or
  an ambiguous short form) that contains a linked surface. Sent only
  when the round has at least one link.
- **Client.** Wraps each surface in a link span, whole words only, exact
  case (the surface is the prose's own span), longest surface first; a
  null-`uci` surface is matched whole and left as text. Only
  the paragraph's own text nodes are wrapped -- text already inside a
  link is left alone -- so other links survive and a replayed event adds
  nothing. Striking flattens the paragraph first: struck prose carries no
  links.
- **Play.** Double-click plays the line through the existing PV line-show
  (`pvFrames` from the start placement + `uci`), then snaps back to the
  live position. Gated by `canPlayLineNow` and re-gated on
  `PLAY_LINE_GATE_CHANGED`, same as Search Lines rows; inert when
  refused. Tooltip: "Double-click to play line".
- **Look.** Dotted underline at rest; when playable, pointer cursor and
  the PV row hover/playing background. Gated off: underline only.
  Desktop only: on touch (`pointer: coarse`) links render as plain prose.

### Recommended-move link

Mentions of the recommended move in the prose become the same kind of
link, playing the verified line. Client-only.

- **Source.** The `ai_recommendation` payload: `san`, `fen`, and
  `pv_uci` (the end-of-turn verifier's searchmoves-restricted line, so it
  starts with the move). No `pv_uci` (the unsearched book move) -> no
  link.
- **Where.** Every visible prose paragraph of the turn; prose folded into
  a revision or hidden is skipped.
- **Matching.** The SAN, case-sensitive, check/mate suffix optional,
  whole token (`O-O` never matches inside `O-O-O`). A move-number prefix
  must be the current move (`11.` White, `11...` Black, from the `fen`);
  "15.Qe1" stays plain. A pawn push (SAN is a bare square, `e4`) links
  only with that prefix, so "the pawn on e4" stays plain. Only the move is
  underlined, not its number.
- **Play.** Same as opening links: `pvFrames(fen, pv_uci)`, same gate,
  tooltip, and look. No staleness guard: any move or view change closes
  or resets the panel.

## UI

### Layout

- Engine info pinned (existing PV panel)
- AI prose scrolls in adjacent/below section (revisit at impl)

### Ribbon buttons

- **No new buttons.** Existing `#analyze` (play mode) and
  `#view-analyze` (view mode) in `web/app/perspectives/play.js` are
  reused as-is.
- **One Settings toggle** ("Use AI analysis") selects engine-only vs.
  engine+AI behavior. Off = today's behavior unchanged. On = engine +
  AI (engine remains source of truth). Its value when analysis starts
  fixes that session's kind (board_update `ai_analysis`); flipping it
  mid-session applies to the next session.
- **Mode/state still picks the path** (1 = play in-progress, 2 = view
  navigating, 3 = post-game / analyze-all). Same button, different
  downstream pipeline per (mode, game_state).

### Settings tab "Analysis"

Flat layout (the master toggle is described in §Ribbon buttons above):
- Provider (Anthropic / Ollama / Gemini / Grok / OpenAI)
- Model (free-form or dropdown TBD per provider)
- Provider-specific credentials:
  - Anthropic: API key
  - Gemini: API key (Bearer; base URL fixed to Google's endpoint)
  - Grok: API key (Bearer; base URL fixed to api.grok.com)
  - OpenAI: API key (Bearer; base URL fixed to api.openai.com)
  - Ollama: base URL (no key)
- Tunables surfaced as they prove necessary (tool call cap, analyze
  max depth, temperature, etc.). No collapsible / Advanced grouping;
  each lives flat in the panel.
- Lines (`analysis_multipv`): engine mode, MultiPV engines only; also
  caps `analyze`'s `lines`.

## Guardrails

- Per-move token cap (env + UI)
- Per-game token cap (env + UI)
- Live (paths 1, 2): per-move cap per invocation; per-game cap also
  applies (rolling session accumulates cost across clicks)
- View/post-game (path 3): min(per_move, per_game / remaining_plies)
- Tool call cap per agent turn (env)
- `analyze` per-call hard cap on depth (env)
- Concurrency: 1 analysis at a time
- User cancel always available
- Wall-clock timeout deferred past v1 (testing complexity)

## Prompt Design

- Shared system prompt + mode-specific addendum
- Mode addendum sets persona (coach vs commentator-analyst)
- Tool guidance: explicit rules + budget-aware + mode-dependent hints
- Length target: chess-magazine style; experiment and tune
- Structure: experiment; no rigid template in v1
- Actual prompt text drafted at impl time (premature now)

## Streaming Protocol

- Two event kinds on existing websocket bus:
  - `ai_info` - prose tokens during streaming (live + post-game)
  - `ai_annotation` - completed per-ply structured record (post-game)
- Not multiplexed onto `engine_info` (clean schema separation)
- Client renders prose in dedicated DOM area; annotations attach to
  their ply for PGN persistence

## Error Handling

- Non-negotiable: no silent failures
- Server: structured logs, full detail
- Client: toast per category:
  - Auth (bad/missing key) - actionable
  - Rate limit - actionable
  - Network/timeout - retry
  - Provider error (refusal, content filter) - surface message
  - Budget exhausted - informational, not error

## Testing Principles

Top-level principles:

- Mock the LLM provider at the abstraction boundary (not HTTP), so
  Anthropic and Ollama paths share tests
- Reuse existing engine integration test infrastructure for `analyze` tool
- Deterministic agent tests: canned LLM responses + canned engine output
- Cancellation must be tested: tool implementation guarantees no runaway
- No sleeps/timeouts for synchronization (project rule)

## Out of Scope (v1)

- Tournament mode integration
- Auto-trigger on game end
- `compare_moves` -- same per-candidate `searchmoves` shape as
  `top_moves`; not built. `top_moves` is shipped.
- Engine pool for `analyze` calls
- Wall-clock timeout backstop
- Caching of post-game annotations (re-runs require explicit user
  Overwrite confirmation per the PGN write path)

## Open Items (decided at impl)

- Length target (try chess-magazine standard, iterate)
- Output structure (experiment, iterate)
- Cache key strategy if/when caching is added
- Backup format on re-run overwrite (.bak sibling file vs.
  `[OriginalComments]` PGN header vs. other)
- ~~AI panel exact placement / dimensions~~ -- docked alongside
  Search Lines / UCI Log via `createDockableWindow`.
- ~~Model dropdown vs free-form input per provider~~ -- dropdown via
  `/settings/ai/models`; free-text fallback on endpoint error.
- ~~Settings tab visuals~~ -- flat layout shipped; conditional reveal
  of API key vs Base URL by provider.
- ~~Exact prompt text~~ -- shipped (Tools block rendered from registry;
  STM hint, white-POV anchor, "use own knowledge", "plain text only").
  Iteration continues as evidence comes in.

