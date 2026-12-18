# AI Playbook - Spec

Situation-dependent strategy for the AI analysis agent's pick.
Companion to `docs/ai-analysis-spec.md` (section Future skills points here).
Shipped: classifier `play/playbook.py` + matchers `play/matchers.py`,
plan text `play/playbook_data/*.toml` (catalog `play/playbook_catalog.py`,
see docs/ai-playbook-matchers-spec.md), rendering `llm/playbook.py`,
plan line served by the narrator's `plan` tool (`_ai_kick.live_playbook`),
repetition gate in `tools_engine.make_recommend_move_tool`
(`app._ai_situation_provider`). Since docs/ai-analysis-skin-in-the-game.md
the plan is input, not the answer: the move that survives `play_out`
decides the pick, and the margin no longer depends on standing.

## Goal

The playbook drives the move the agent settles on; the narration follows
from that move. Winning big plays differently from losing big, an endgame
from an opening, a closed structure from an open one: the server
classifies the position, hands the model the plan that fits, and tunes
the engine gate so a plan-fitting move survives it. The model chooses
candidates that carry the plan out; the engine only vetoes blunders.

## Vocabulary

- **Playbook** -- the whole feature: classifier + fragment catalog.
- **Situation** -- the set of tags the classifier derives for a position.
- **Tag** -- one classified fact, e.g. `phase=endgame`, `margin=winning`.
- **Fragment** -- the short prompt text keyed on a tag (or tag combo).

## Architecture

### Classification is server-side and deterministic

- Pure function of (board, eval, our side) using python-chess. No LLM
  tool call, no engine search of its own.
- Lives in `server/sturddle_view/play/playbook.py`; returns a
  `Situation` (frozen dataclass of tags).
- Thresholds are named module constants with `SV_` env overrides (project
  rule), never literals.

### Injection: the `plan` tool

- Fragments render as one `Plan:` line (`PLAYBOOK_LEAD`). The full line
  (standing, margin and combo text, repetition note) comes only from the
  narrator's `plan` tool: no verdict is handed over before the model looks
  at the board.
- Structural themes may ride the turn's position data: when a specific tag
  matches (formation, imbalance, bishops, pawn, castling; not open /
  closed), `structural_playbook` adds a `Plan:` line of those fragments
  alone. Left to the optional tool, models skipped it (Gemini, Gemma) and
  explained structures wrong (a King's Indian center as queenside play for
  Black).
- Sacrifice notes (section Speculative sacrifices) ride that line too,
  even without a specific tag. This is the one concrete move it carries:
  models that skipped `plan` never tested the sacrifice.
- The ideas step of the narrator prompt (`_IDEAS_WORKFLOW`) takes the
  themes from that line, or calls `plan` when there is none, and makes at
  least one idea carry the plan out.
- `split_narrator_steers` strips the line from the verifier's context.
- Not the system prompt: the situation changes every ply; the cold prompt
  stays stable / cacheable.
- Narrator-only: the verifier registry has no `plan` tool.
- Wire-in point: `app._ai_plan_provider` -> `_ai_kick.live_playbook` ->
  classify -> `render_playbook` in the turn's persona.

### Gate: the repetition veto

One rule from the side to move's Situation (`app._ai_situation_provider`
-> `HumanVsEngine.situation(board.turn)`); the dominance margin is one
value regardless of standing (`RECOMMEND_MARGIN_CP`):

- Repetition veto: a side ahead that submits a move in `repeats` is
  rejected before any search (`recommendation_rejected`, reason names
  the move). Behind, a repeating move goes through the normal margin.
  Off in the out-of-rounds fallback.

The end-of-turn verifier search (`ai_recommendation`) is unchanged: it
reports the engine's view of the accepted pick, it does not re-gate it.

### Mode scoping

- **Coach** (play mode): "our side" = the human (`_human_white`).
  Fragments are second person ("you are clearly ahead: ...").
- **Commentator** (view mode): no "our side". Margin tags are taken from
  the side to move; fragments are neutral third person ("White, well
  ahead, should ..."). Resign advice never fires here.
- Matches the eval POV convention: coach = human POV, view = side to
  move.

### Eval source for the margin tag

- One accessor, `HumanVsEngine.situation(our_color)`, classifies the
  position under review; its eval is the viewed game's eval at the cursor
  (PGN / recorded eval history) when a game is under review, else the
  live game's latest recorded engine eval.
- No eval at hand -> material balance as a coarse proxy, tagged
  `margin_source=material` so the fragment can hedge ("by material").
- Raw eval numbers never enter the fragment; only the bucket. Keeps the
  narrator's raw-eval firewall intact (see ai-analysis-spec section Planner +
  verifier subagents).

## Tags

### `margin` -- from our side's point of view

| Tag | Condition (cp, our POV) | Plan text of |
|-----|-------------------------|--------------|
| `lost`           | <= -RESIGN_CP or mated-against | `losing` |
| `hopeless`       | <= -DECISIVE_CP | `losing` |
| `losing`         | <= -WINNING_CP | |
| `worse`          | <= -CLEAR_CP | |
| `slightly_worse` | <= -SLIGHT_CP | `even` |
| `even`           | otherwise | |
| `slightly_better`| >= SLIGHT_CP | `even` |
| `better`         | >= CLEAR_CP | |
| `winning`        | >= WINNING_CP | |
| `decisive`       | >= DECISIVE_CP | `winning` |
| `crushing`       | >= RESIGN_CP or mate-for | `winning` |

The bands live in `chess/margins.py`, shared with the analysis panel's
one-line verdict. Starting values (constants, tune live): SLIGHT_CP 30,
CLEAR_CP 70, WINNING_CP 150, DECISIVE_CP 300, RESIGN_CP 900 (the convert /
resign notes).

### `phase` -- pawn-count buckets of 4 (as in the engine)

| Tag | Pawns on board |
|-----|----------------|
| `opening`    | 13-16 |
| `middlegame` | 9-12 |
| `late`       | 5-8 |
| `endgame`    | 0-4 |

The existing `in_opening` (ECO ply + slack) stays the trigger for the
opening-theory steer; `phase=opening` is the strategic bucket. Both can
hold at once.

### `structure` -- open vs closed

- Locked pawn pairs: pawns facing each other on a file, blocked.
- Open files: no pawns; half-open: one side's pawns only.
- `closed`: locked pairs >= CLOSED_MIN_LOCKED and open files <=
  CLOSED_MAX_OPEN_FILES.
- `open`: open + half-open files >= OPEN_MIN_FILES.
- Neither -> no structure tag (no fragment).
- Never tagged in `phase=endgame`: few pawns make every file open and
  structure advice is middlegame talk.

### `repeats` -- repetition available

- SAN of every legal move after which the position has already occurred
  in the game (`repeating_moves`, python-chess `is_repetition(2)` on the
  board's move stack). Empty for a bare FEN.
- Feeds both the plan line (repetition note) and the gate (veto ahead).

### Specific tags -- `imbalance`, `bishops`, `pawn`, `castling`

Cheap board predicates (fixed chess geometry, no thresholds). Plan line
only; the gate never reads them. Directional values (`_ours` /
`_theirs`) take our side's point of view, like `margin`.

| Tag | Values | Condition | Fires in |
|-----|--------|-----------|----------|
| `imbalance` | `iqp_ours` / `iqp_theirs` | one side: exactly one d-pawn, not passed, no c- or e-pawns; the other side: no d-pawn | not endgame |
| `imbalance` | `minority_ours` / `minority_theirs` | Carlsbad: one side a+b pawns (none on c) vs a+b+c, d4 locked against d5 (not a d5 / d6 Benoni lock), equal pawn totals | not endgame |
| `bishops` | `opposite_queens` / `opposite` | one bishop each, opposite-colored squares, no knights; `opposite_queens` while both sides have a queen | every phase |
| `pawn` | `passed_outside_ours` / `passed_outside_theirs` | exactly one side has a passed pawn on the a-, b-, g- or h-file | every phase |
| `castling` | `opposite` | kings on opposite wings (files a-c vs g-h), each on its own first two ranks; both queens on | not endgame |

- IQP is checked before minority; they cannot co-occur (IQP needs an
  empty enemy d-file).
- `castling` reads king squares, not move history: an artificially
  castled king plays the same race, and a bare FEN works.

### `formation` -- named pawn formations

Data-defined patterns (Maroczy, KID center, French chain, ...) in
playbook files; see docs/ai-playbook-matchers-spec.md, Stage 2. Renders
after `imbalance`, like the other specific tags.

### Tags deferred

- `king_safety` (castled / open lines near king / pawn shield)
- `material` (exchange up/down, minor vs pawns, queen vs pieces)
- Named endgame patterns (Lucena, Philidor, Vancura) -- need a pattern
  library; if ever added, a tool call rather than a `Plan:` fragment.

## Fragment catalog (first draft)

One or two sentences each. Named string constants. Voice is adjusted per
mode by a coach/commentator variant, not by string surgery.

### Margin

- `crushing` / `winning`: convert cleanly -- simplify, trade pieces not
  pawns, keep the king safe, avoid needless complications. Creativity is
  affordable but not required.
- `better`: keep pieces on, improve the worst-placed piece, no rush;
  do not cash in the edge for a simplified but drawn position.
- `worse`: solidify first; trade off the opponent's most active piece;
  trade queens if under attack.
- `losing`: seek counterplay and practical chances; prolong the game --
  no simplifying trades, keep pieces and tension on, make the opponent
  prove the win. (Complicating is the `losing` + `open` combo; in a
  closed position the same margin keeps it closed.)
- `lost` (coach only, phase != opening): the position is objectively
  lost; name the resignation option once, without insisting, and still
  give the most stubborn try.

### Repetition note

Appended after the capped fragments whenever `repeats` is non-empty and
the margin is not `even`, naming the moves:

- behind: a repetition is available; repeating is the drawing try --
  take it unless a move clearly improves.
- ahead: do not repeat the position; make progress.

### Phase

- `opening`: development, center, king safety before premature
  attacks; no early queen sorties.
- `middlegame`: pawn breaks, piece activity, weak squares, plan before
  tactics.
- `late`: trade toward a favorable ending when ahead; keep tension when
  behind; watch for the transition.
- `endgame`: king activity, create and push passed pawns, promotion is
  the goal; opposition and zugzwang in pawn endings.

### Structure

- `closed`: maneuver, prepare pawn breaks, knights over bishops, play on
  the wing where you have space.
- `open`: bishops over knights, files and diagonals, initiative and
  tactics; tempo matters.

### Specific tags

Imperative, "enemy" marks the other side, no pronouns, so one text
reads under both leads.

About 15 words each, so the plan line stays near v1's worst case.

- `iqp_ours`: control the stop square, play actively now, avoid endings
  where the pawn is a target.
- `iqp_theirs`: blockade the pawn with a knight, trade minor pieces, aim
  for an ending.
- `minority_ours`: advance the a- and b-pawns, trade one to leave a weak
  pawn, target it.
- `minority_theirs`: counter in the center or on the kingside; guard the
  weakened queenside pawn.
- `opposite_queens`: the attacker keeps queens on and attacks on its
  bishop's color.
- `opposite` (bishops): mass trades tend to draw; the side ahead needs a
  second front or outside passer.
- `passed_outside_ours`: push and support it; it ties enemy pieces down.
- `passed_outside_theirs`: blockade it with a minor piece; keep the
  other pieces free.
- `opposite` (castling): pawn-storm the enemy king's wing without
  loosening the king's shelter; tempo counts.

### Combination rules

- One tag per axis (margin, phase, structure, and each specific tag);
  axes are independent.
- Default: additive, one fragment per axis, at most 3.
- Within an axis the stronger tag wins: `lost` over `losing`, `crushing`
  over `winning`.
- Ordering: phase fragment first in `endgame`, margin first otherwise,
  structure last. Specific tags follow the combo / margin in the order
  `imbalance`, `bishops`, `pawn`, `castling`; the cap drops from the
  tail.
- Outside the endgame the phase fragment is the generic fallback: any
  specific tag replaces it (kept, it would starve them and sometimes
  contradict them). In the endgame phase still leads and the specific
  tags follow the margin. With no specific tag the output is v1's.

### Combo overrides

Some pairs contradict when added ("complicate" + "maneuver quietly").
A combo table keyed on a tag pair supplies one fragment that replaces
both axes' fragments; the third axis still adds. Lookup order: combo
first, then per-axis fallback. First draft:

| Combo | Fragment gist |
|-------|---------------|
| `losing` + `closed`   | keep it closed, avoid opening lines for the stronger side; wait for a mistake, prepare one break |
| `losing` + `open`     | complicate now: activity and initiative over material; open lines toward the enemy king |
| `winning` + `closed`  | do not force it; prepare the pawn break on the side you have space, then open at the right moment |
| `winning` + `open`    | trade pieces, keep pawns, hold the open files; simplification is the win |
| `winning` + `endgame` | king to the center, create the passed pawn, promote; trade pieces not pawns |
| `losing` + `endgame`  | king activity and counterplay; seek the drawing fortress or opposite-color bishops before it is too late |
| `worse` + `opening`   | finish development first; no pawn grabs; castle and consolidate |
| `better` + `opening`  | keep developing; do not cash in early; punish the lag later |
| `winning` + `bishops=opposite` | keep the rooks on and pawns on both wings, create a second passed pawn; avoid pawn trades (the bare bishop ending draws) |
| `losing` + `bishops=opposite`  | trade pawns, blockade on the bishop's color, head for the drawn ending |

`lost` and `crushing` take the `losing` / `winning` combo rows plus their
own margin fragment (resign note / convert note) appended.

The bishops combos outrank the phase and structure ones: with
opposite-colored bishops "trade pieces, not pawns" (`winning` +
`endgame`) draws. A bishops combo replaces the margin, bishops and
phase fragments (like a phase combo; "push passed pawns" would
contradict the drawing plan behind) and drops structure, whose
knights-vs-bishops clause the tag (no knights) makes moot; the other
specific tags still follow. No row for `opposite_queens`: with queens on,
the bishops fragment's attack advice holds. Pair still to watch live:
`worse` + `opening` vs `castling=opposite`.

## Speculative sacrifices (detection and note shipped; gate pending)

Problem: when a sacrifice is sound but its compensation lies past a
shallow search's horizon, the search scores it below the quiet best
move. `play_out` (a step that drops more than PLAY_OUT_MARGIN_CP) and
`recommend_move` (dominance, RECOMMEND_MARGIN_CP) then reject it before
the compensation shows.

Flow:

1. **Detect.** Detection follows `repeats` exactly. `classify` calls a
   pure function of the board (`sacrifice_moves`, beside
   `repeating_moves`), and the result goes on a `sacrifices` tuple of
   (pattern name, SAN) pairs on the `Situation`. It is not a matcher:
   `Match` carries only an axis and a tag, and growing it a move payload
   would be a protocol change, which the matchers spec puts out of
   scope. This shape leaves the matcher protocol and the catalog
   coverage checks untouched. The list is the side to move's, so
   `classify` fills it only when that side is `our_color`. Otherwise
   (coach mode with the engine on move) the margin would be the other
   side's. Each pattern has pure-predicate
   preconditions, and its move must be legal and lose material by
   static exchange. The first stage keeps only forcing sacrifices, whose
   compensation is a concrete line that a deeper search can show: the
   Greek gift (Bxh7+ / ...Bxh2+ with a knight that reaches g5 and a
   queen that reaches the h-file) and Bxf7+ against an uncastled king.
   A generic king-zone trigger adds `king_zone`: any capture onto a
   square next to the enemy king that loses material by static exchange,
   checking or quiet. It is kept only when every legal recapture leaves
   a follow-up, one ply of pure predicates: a check by a rook or queen,
   or one landing next to the king, that does not lose the checking
   piece; or a lift, where a bishop, rook or queen now attacks a square
   next to the king that it did not attack before. A line onto the
   sacrifice square itself only hits the recapturing piece, so it does
   not count. At most KING_ZONE_MAX (`SV_AI_SAC_KING_ZONE_MAX`, 2) are
   listed per turn, worst exchange first. A capture with a named
   pattern's shape (a bishop onto h7 against a king on g8, or onto f7
   against a king on e8) is left to that pattern, even when the pattern
   rejects it: a bare queen check would otherwise re-list a Greek gift
   with no knight for g5.
2. **Propose.** The renderer turns `sacrifices` into a note beside the
   repetition note, naming the move and the pattern ("Bxh7+, a Greek
   gift: test it"). This is an exception to the rule that fragments name
   plans: like the repetition note, it names a concrete move, and it
   rides outside the fragment cap. The model still decides, and it must
   `play_out` the sacrifice like any other idea. The note shows at
   every margin (see Rules). Unlike the repetition note, it also rides the opening
   message's `Plan:` line (`structural_playbook`). Models seldom call
   `plan` without that line, and a sacrifice they never see is one they
   never test. SHIPPED (notes `note.sacrifice_*` in `notes.toml`).
3. **Verify.** When the move is listed in `sacrifices`, both searches of
   the comparison run at SAC_DEPTH (`SV_AI_SAC_DEPTH`, deeper than the
   verification floor). Comparing a deep restricted search with a
   shallow free one would measure the depth as much as the move, and a
   deeper search favors the forcing move almost by construction.
   `recommend_move` picks the depth before `_dominance_searches`. In
   `play_out`, the before and after searches of a listed step both
   run at SAC_DEPTH, because the drop is also a comparison of two
   searches. A `play_out` step qualifies only when its line is still
   empty (`line.moves`). The list describes the live position, so a
   SAN match deeper in a line is a coincidence: in "Ng5, then Bxh7+",
   the second step's Bxh7+ was never checked by the list.
4. **Accept.** With both searches at the same depth, the sacrifice
   passes within SAC_MARGIN_CP (`SV_AI_SAC_MARGIN`) of the engine's
   best. For the forcing patterns, the margin only has to cover
   compensation that is genuinely unclear, so it stays modest, somewhat
   wider than RECOMMEND_MARGIN_CP and PLAY_OUT_MARGIN_CP. The
   acceptance follows the fallback path's shape, where a dominated move
   comes back flagged `weaker_than_best` with a `note` (`_WEAKER_NOTE`).
   Here the flag is `speculative` and the note says how to present the
   move ("a sacrifice for compensation, not a win; say so"). The note is
   what steers the narration; a bare flag tells the model nothing. The
   end-of-turn verifier reports the deep score as usual.

Rules:

- Only a listed move gets the wider margin. Any other move, including
  the same move when it is not listed, keeps the normal margins.
- There is no widening in `AHEAD_MARGINS` (`better`, `winning`,
  `crushing`): the side ahead converts and does not gamble, the same set
  `_repeat_note` uses. The note still shows there: a sound sacrifice is
  often why the eval is ahead, and the note only asks for a play-out, which
  the gate judges at the normal margins. `sacrifices` stays pure and
  reads the board only, in `classify`. The deep search depends on the
  move being listed,
  not on the margin: ahead, a listed move still gets the SAC_DEPTH
  comparison and passes at the normal margins when its compensation is
  real.
- Cost: `SearchCache` serves any later request at or below a cached
  depth, so the deep free search replaces the normal-depth one for the
  rest of the turn instead of adding to it. The extra cost is the gap
  between the normal depth and SAC_DEPTH on one free search, plus the
  one restricted search. If a normal-depth free search already ran
  earlier in the turn, the deep one is a re-search, and the engine's
  hash keeps most of that work.
- The verifier never sees the note; the prose check keeps its usual
  claims.

Testing: `sacrifice_moves` FEN tables per pattern, including
near-misses; the gate accepts a listed sacrifice within SAC_MARGIN_CP,
flagged `speculative` with its note, and rejects the same move
unlisted; both searches of a listed move's comparison (in
`recommend_move` and in a `play_out` step) run at SAC_DEPTH; a later
`play_out` step with the same SAN keeps the normal margin; ahead the
note shows but there is no widening, and a listed move still gets the
SAC_DEPTH comparison.

Open: positional sacrifices such as the exchange sacrifice on c3 / c6.
After Rxc3 bxc3 the engine has the sacrificer about a pawn down for
many moves at any depth. The payoff is a shattered king cover and play
on the dark squares, not a sequence. A margin modest enough to be safe
rejects such a sacrifice every time, and a margin wide enough to admit
it also admits a bad Greek gift. Adding positional sacrifices needs a
margin per pattern, carried in each pattern's definition. Also open:
the SAC_DEPTH and SAC_MARGIN_CP values; patterns as data in TOML (name,
piece, target square relative to the king, follow-up kind), like the
formations, once more patterns need it.

## Grounding

- Fragments name plans, never concrete tactics on the board; the model
  must ground any "pin" / "fork" it writes with the `tactics` tool
  (ai-analysis-spec section Tactical grounding). Same shared core
  (`play/tactics.py`) is available to future tags such as `king_safety`.

## Guardrails

- Fragment count cap: PLAYBOOK_MAX_FRAGMENTS (3); the repetition note
  rides outside it (concrete moves the gate also acts on). The resign /
  convert note counts against the cap but wins its slot: axis fragments
  are cut first, so the advice never drops.
- Fragments steer the pick, never instruct the model to skip tools or the
  red-team hold (unlike `BOOK_REPLY_GUIDANCE`).
- Verifier never sees them; the gate's margin never widens with
  standing, and mate scores ignore it. The exception is a listed
  sacrifice (section Speculative sacrifices).
- Total plan length stays small (target < 80 words) so it does not
  crowd out the position itself.

## Testing

- Classifier: table-driven FEN -> tags tests (pure function); `repeats`
  from a move stack.
- Prompt assembly: fragment presence per tag; the verifier's position
  data never carries the plan line; `live_playbook` speaks in the turn's persona.
- Gate: one margin whatever the standing, the repetition veto ahead.
- No byte-stable prompt tests (project rule); assert on tag -> fragment
  identity, not exact text.

## Open items

- Phase refinement beyond pawn count (queens off, piece count) if pawn
  buckets misclassify live.
- Structure thresholds need live tuning; start conservative (fewer
  fragments beats wrong ones).
- Whether weaker local models need longer fragments than Claude.
- UI: none in v1. Possibly a settings toggle later if it proves noisy.
