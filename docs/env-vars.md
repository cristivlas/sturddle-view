# Environment variables

Runtime configuration knobs and debug toggles. All recognized
variables use the `SV_` prefix (test-only knobs use `SVTEST_`; see
[Test-only](#test-only)). Defaults are sized for typical tournaments;
override only when telemetry justifies it.

## Core

Override CLI defaults or pin values for desktop-mode subprocesses.
Any field on `Settings` is also implicitly readable as
`SV_<UPPER_FIELD_NAME>` -- the table lists only those set explicitly
by the CLI or by `desktop.py`.

| Var | Source | Effect |
|---|---|---|
| `SV_HOST` | `--host` | Bind address. Default `127.0.0.1`. |
| `SV_PORT` | `--port` | Bind port. Default `8765`. |
| `SV_TOKEN` | random / `desktop.py` | Host auth token: full access. |
| `SV_REMOTE_TOKEN` | random / `desktop.py` | Remote auth token carried by the Connect-from-mobile QR: play and watch only (see [spec.md](spec.md#token-scopes)). |
| `SV_TLS_CERT` | `--cert` | TLS certificate path. Requires `SV_TLS_KEY`. |
| `SV_TLS_KEY` | `--key` | TLS private key path. Requires `SV_TLS_CERT`. |
| `SV_ENGINE_PATH` | `--engine` | Fallback engine when registry has no selection. |
| `SV_INSTANCE` | `--instance` | Instance suffix isolating config/data dirs (`SV_INSTANCE=2` -> `sturddle-view-2`). Empty = default. |

## Network and auth

| Var | Default | Effect | Where |
|---|---|---|---|
| `SV_ALLOWED_HOSTS` | empty | Comma-separated host names accepted in the `Host` header besides `localhost`, the `--host` value and the address a request arrived on (DNS-rebinding guard), e.g. a TLS certificate's name, a Tailscale MagicDNS name or a reverse proxy's name. | `server/sturddle_view/netinfo.py` |
| `SV_PREFER_TAILSCALE` | `1` | The QR carries the Tailscale address when its interface is up (matched by name; macOS `utunN` is missed); `0` keeps the default-route LAN address. | `server/sturddle_view/config.py` |
| `SV_AUTH_COOKIE_MAX_AGE_S` | `604800` | Lifetime (seconds) of the auth cookie set by the `/auth` handshake; one week. | `server/sturddle_view/app.py` |

## Paths and storage

Override the default config/data file locations (chiefly for tests and
isolated instances). Each falls back to the platform default when unset.

| Var | Default | Effect |
|---|---|---|
| `SV_SETTINGS_FILE` | platform config dir | Path to the persisted user settings JSON. |
| `SV_ENGINE_REGISTRY_PATH` | platform config dir | Path to the persisted engine registry JSON. |
| `SV_GAME_STATE_PATH` | platform config dir | Path to the live game-state snapshot. |
| `SV_IMPORTS_DIR` | platform data dir | Directory for the imported PGN/FEN history store. |
| `SV_INSTANCE_LOCK_PATH` | platform config dir | Override the single-instance lock-file location (chiefly tests and isolated instances). |
| `SV_ENGINE_TMP_ROOT` | platform data dir | Root for per-spawn engine temp dirs (TMP/TEMP/TMPDIR injection; see [engine-temp-cleanup-spec.md](engine-temp-cleanup-spec.md)). |
| `SV_ENGINE_PROBE_TIMEOUT_SEC` | `10.0` | Timeout for the engine UCI handshake probe; values below `0.05` fall back to the default. |
| `SV_MAX_IMPORT_BYTES` | `2097152` | Cap on `/game/import` payload size (2 MiB). |
| `SV_MAX_ANNOTATION_LENGTH` | `10000` | Cap on individual move-annotation text length. |
| `SV_BOOK_INDEX_MAX_PLIES` | `40` | Plies tokenized per line when indexing an HVE opening book; also the hard cap on book depth (the plies setting is clamped to it). |

## Debug flags

Boolean, default off; `1`/`true`/`yes`/`on` enable. Output is gated on
`--debug` (i.e. the `sturddle_view` logger at DEBUG level) -- enabling
these without `--debug` does nothing.

| Var | Default | Effect | Where |
|---|---|---|---|
| `SV_DEBUG_RECONCILE` | `0` | Per-record / per-match reconciliation traces. | [pgn-reconciliation.md](pgn-reconciliation.md) |
| `SV_DEBUG_PAIRING` | `0` | Pairing-state invariant assertions and traces. | [tournament-spec.md](tournament-spec.md) |

## Runtime knobs

Numeric. Override when telemetry shows the default no longer fits
the workload.

| Var | Default | Effect | Where |
|---|---|---|---|
| `SV_RECONCILE_TIMEOUT_S` | `60.0` | Max wait for a pending pair to match a PGN record before drop. | [pgn-reconciliation.md](pgn-reconciliation.md) |
| `SV_RECONCILE_LATE_WARNING_S` | `5.0` | Above this match latency, emit `reconcile late` INFO log. | [pgn-reconciliation.md](pgn-reconciliation.md) |
| `SV_RECONCILE_QUEUE_MAX` | `256` | Per-side ring-buffer cap (pending dissolutions, parsed PGN records). | [pgn-reconciliation.md](pgn-reconciliation.md) |
| `SV_EVENT_HISTORY_MAX` | `200` | Per-tournament event ring depth used by workspace `/events` backfill. | [pgn-reconciliation.md](pgn-reconciliation.md) |
| `SV_PGN_TAIL_POLL_S` | `1.0` | PGN file poll interval. Lower for faster matching at higher syscall cost. | [pgn-reconciliation.md](pgn-reconciliation.md) |
| `SV_PGN_TAIL_STOP_TIMEOUT_S` | `5.0` | How long stopping the PGN tailer waits for its task before cancelling it. | `server/sturddle_view/tournament/pgn_tail.py` |
| `SV_PGN_TAIL_MAX_DELTA_BYTES` | `262144` | Bytes parsed per poll; a larger backlog drains across polls. | `server/sturddle_view/tournament/pgn_tail.py` |
| `SV_SUBSCRIBER_QUEUE_MAX` | `512` | Per-subscriber bound on the live-view (proxy/game) WebSocket queue. | `server/sturddle_view/tournament/orchestrator.py` |
| `SV_INFO_COALESCE_MS` | `100` | Window over which a proxy's `info` lines coalesce (latest wins) for live-view subscribers. | `server/sturddle_view/tournament/orchestrator.py` |
| `SV_OPENING_PLIES` | `24` | Plies replayed per game to name its opening in the tournament games list. | `server/sturddle_view/tournament/pgn_stats.py` |
| `SV_SPRT_CONCLUDE_TOL` | `0.05` | LLR distance from a bound within which a stopped SPRT's verdict snaps to that bound. | `server/sturddle_view/api/tournaments.py` |
| `SV_RESCHECK_ENGINE_OVERHEAD_MB` | `256` | Per-engine memory assumed beyond Hash when checking a tournament's RAM budget. | `server/sturddle_view/tournament/rescheck.py` |
| `SV_RESCHECK_RAM_HEADROOM` | `0.75` | Share of total RAM a tournament's engines may use. | `server/sturddle_view/tournament/rescheck.py` |
| `SV_ALLOW_OVERSUBSCRIBE` | `0` | Boolean: lets tournaments exceed host CPU/RAM (rescheck blockers become warnings; fastchess gets `-force-concurrency`). The affinity check still blocks. Don't use for SPRT. | `server/sturddle_view/api/tournaments.py` |
| `SV_FASTCHESS_STOP_GRACE_S` | `2.0` | POSIX: SIGINT -> SIGKILL grace when stopping fastchess. | `server/sturddle_view/tournament/fastchess.py` |
| `SV_FASTCHESS_DRAIN_TIMEOUT_S` | `2.0` | Wait for each fastchess output drain after it exits. | `server/sturddle_view/tournament/fastchess.py` |
| `SV_FASTCHESS_LOG_LEVEL` | `info` | fastchess log level for `logs/fastchess.log`: `trace`, `info`, `warn`, `err` or `fatal`. | `server/sturddle_view/tournament/fastchess.py` |
| `SV_ANALYSIS_STOP_GRACE_S` | `2.0` | How long a stopped engine analysis may wind down before its task is cancelled. | `server/sturddle_view/play/human_vs_engine.py` |
| `SV_DESKTOP_STARTUP_TIMEOUT_S` | `5.0` | Desktop mode: wait for the local server to come up before showing an error. | `server/sturddle_view/desktop.py` |
| `SV_DESKTOP_SHUTDOWN_TIMEOUT_S` | `5.0` | Desktop mode: wait for the local server thread to stop. | `server/sturddle_view/desktop.py` |

Algorithm constants (e.g. `_MAX_CAPTURED_OVERRUN_PLIES`,
`MIN_PLIES_FOR_MATCH`) are not env-overridable; they encode
properties of the fastchess + UCI protocol, not operator tunables.

Invalid overrides (non-numeric, below a knob's minimum, or not one of
its allowed values) log a warning and fall back to the default.

## HvE difficulty

Blinding tunables for difficulty levels 1-9. See
[hve-difficulty-spec.md](hve-difficulty-spec.md). `hve_difficulty`
itself is a UI-managed persisted setting, not listed here; pool
admission auto-ranges off the position's own score spread (no cp
constants).

| Var | Default | Effect | Where |
|---|---|---|---|
| `SV_HVE_SWEEP_MOVETIME_SECONDS` | `0.07` | Floor on per-candidate sweep movetime (off-clock); actual = `max(floor, budget / legal moves)`. | `server/sturddle_view/config.py` |
| `SV_HVE_SWEEP_BUDGET_SECONDS` | `1.0` | Sweep time budget spread over the legal moves. | `server/sturddle_view/config.py` |
| `SV_HVE_SWEEP_MULTIPV` | `true` | Engines declaring MultiPV sweep in one MultiPV search (lines x the per-move movetime); unscored moves fall back per move. `false` forces the per-move sweep. | `server/sturddle_view/config.py` |
| `SV_HVE_SWEEP_CLOCK_HOLD_S` | `0.05` | How often the MultiPV sweep re-zeroes the engine's turn stopwatch (so the off-clock search neither counts down nor flags) and re-stops a stale search whose stop was lost before `go`. | `server/sturddle_view/play/human_vs_engine.py` |
| `SV_HVE_REMOVAL_STEP` | `0.10` | Peak blinding probability per level below max: `qmax = step * (10 - level)`. | `server/sturddle_view/config.py` |
| `SV_HVE_SCORE_CLAMP_CP` | `1000.0` | Mates fold to ~+/-clamp and cp scores clip to the same range before auto-ranging. | `server/sturddle_view/config.py` |
| `SV_HVE_WINPROB_SCALE_CP` | `180.0` | Logistic scale mapping sweep cp to win probability for pool admission. | `server/sturddle_view/config.py` |
| `SV_HVE_WINPROB_DROP_CAP` | `0.15` | Max win-prob drop vs the best move a pool candidate may have (all levels). | `server/sturddle_view/config.py` |
| `SV_HVE_DEFICIT_RELIEF_GAIN` | `2.0` | Blinding relief per unit of win-prob shortfall (below 0.5) when the engine is behind; see `deficit_relief`. | `server/sturddle_view/config.py` |
| `SV_HVE_DEFICIT_RELIEF_CAP` | `0.6` | Max fraction of the way toward full strength that deficit relief may move the effective level. | `server/sturddle_view/config.py` |

## Tournament engine proxy

Set on the proxy subprocess environment, not via the CLI.

| Var | Default | Effect | Where |
|---|---|---|---|
| `SV_PROXY_SECRET` | per-run random | Per-tournament secret for the engine-proxy stdio broadcast; passed via env (never argv) and popped on read. | [tournament-spec.md](tournament-spec.md) |
| `SV_BROADCAST_INFO` | `1` | Kill-switch: `0` (or `false`/`no`/`off`) suppresses UCI `info` lines from the broadcast tap. | [tournament-spec.md](tournament-spec.md) |
| `SV_PROXY_BATCH_INTERVAL_S` | `0.05` | Max time a proxy buffers engine lines before posting them. | `server/sturddle_view/tournament/proxy.py` |
| `SV_PROXY_BATCH_MAX_LINES` | `32` | Lines that trigger an immediate post. | `server/sturddle_view/tournament/proxy.py` |
| `SV_PROXY_POST_TIMEOUT_S` | `2.0` | Per-post HTTP timeout to the server. | `server/sturddle_view/tournament/proxy.py` |
| `SV_PROXY_END_DRAIN_S` | `2.0` | On engine exit, how long queued posts may drain. | `server/sturddle_view/tournament/proxy.py` |
| `SV_PROXY_ENGINE_EXIT_GRACE_S` | `2.0` | After stdin EOF (fastchess gone), how long the engine may exit on its own before the proxy kills it. | `server/sturddle_view/tournament/proxy.py` |

## AI agent

Tunables and toggles for the AI analysis coordinator. See
[ai-analysis-spec.md](ai-analysis-spec.md) for the full design. UI
exposure for tunables is pending; until then these are ops-only knobs.
Numeric defaults are defined as named module constants in the listed
source; check the file when a precise value matters.

| Var | Default | Effect | Where |
|---|---|---|---|
| `SV_AI_API_KEY` | unset | Headless fallback for the active provider's API key; OS keyring takes precedence. | `server/sturddle_view/key_store.py` |
| `SV_AI_MAX_TOOL_ROUNDS` | `32` | Hard cap on agent loop rounds per turn. Hit emits `done.round_cap=true`. | `server/sturddle_view/play/ai_analysis.py` |
| `SV_AI_VERIFIER_MAX_ROUNDS` | `8` | Round cap for a verifier sub-run (one move, a tool call or two, a verdict). | `server/sturddle_view/play/ai_analysis.py` |
| `SV_AI_SEMANTIC_CHECK` | `1` | LLM judge over regex position-check flags: a flag the prose placed in an earlier or later position is not struck, and the narrator is asked once (on a round that follows anyway) to name such positions. Never adds flags; off reverts to regex-only. Accepts `1`/`true`/`yes`/`on`. | `server/sturddle_view/play/ai_analysis.py` |
| `SV_AI_THINKING_BUDGET_TOKENS` | `4096` | Default Anthropic extended-thinking budget; a model's own budget set in the UI persists in settings. | `server/sturddle_view/config.py` |
| `SV_AI_MAX_TOKENS` | `4096` | Anthropic visible-output cap per round (`max_tokens`); an extended-thinking budget is added on top. | `server/sturddle_view/llm/anthropic.py` |
| `SV_AI_THINKING_MAX_TOKENS` | `32000` | Anthropic `max_tokens` for a model that thinks adaptively (the cap covers thinking and the answer together). A round cut at the cap with no tool call is nudged to act; a second in a row falls back to the best played-out move. | `server/sturddle_view/llm/anthropic.py` |
| `SV_OLLAMA_THINK_PROBE_MAX_TOKENS` | `512` | Token cap for the one-time per-model Ollama probe that checks whether thinking-off (`reasoning_effort: "none"`) leaks reasoning into visible text; hitting the cap reads as clean. | `server/sturddle_view/llm/ollama.py` |
| `SV_AI_CONTROL_TIMEOUT_S` | `10.0` | Per-request timeout for providers' control-plane calls (model listing, Ollama housekeeping). Streaming chat has no timeout. | `server/sturddle_view/llm/base.py` |
| `SV_AI_MAX_RECOMMEND_FAILURES` | `2` | Consecutive failed `recommend_move` calls before the loop nudges the model to play out a new idea. | `server/sturddle_view/play/ai_analysis.py` |
| `SV_AI_MAX_SAME_CALLS` | `3` | Times in a row one tool call may be made for no progress (failing again, or coming back the same) before a narrator with a played-out move is told to recommend now, as out of rounds; with nothing to fall back on the turn ends. `recommend_move` never counts. | `server/sturddle_view/play/ai_analysis.py` |
| `SV_AI_FALLBACK_ROUNDS_LEFT` | `2` | Rounds left when a narrator with no accepted pick but a played-out move is told to submit now; `recommend_move` then takes the best played-out move unconditionally (flagged `weaker_than_best` when dominated). | `server/sturddle_view/play/ai_analysis.py` |
| `SV_AI_ANALYZE_MAX_DEPTH` | `32` | `analyze`/`top_moves` per-call depth cap; caller's `depth` clamped down. Searches are depth-only (no time limit) for determinism. Also the depth of a live `recommend_move` check on a quiet move, a sacrifice, or one given no depth. | `server/sturddle_view/play/tools_engine.py` |
| `SV_AI_SEARCH_DEPTH` | `20` | Default depth of `analyze`/`top_moves`/`recommend_move` searches when the model gives none. In a live game also the most `analyze`/`top_moves` search. | `server/sturddle_view/play/tools_engine.py` |
| `SV_AI_PLAY_OUT_DEPTH` | `14` | Depth of every `play_out` and `test_aim` search (many per turn; `play_out` adds `SV_AI_QUIET_EXTRA_DEPTH` after a quiet move, a sacrifice, and every step of an idea that opens with one); `recommend_move` keeps its own floor. | `server/sturddle_view/play/tools_engine.py` |
| `SV_AI_QUIET_EXTRA_DEPTH` | `6` | Extra plies for a `play_out` search after a quiet move or a sacrifice. | `server/sturddle_view/play/tools_engine.py` |
| `SV_AI_LINE_CHECKS` | `2` | Full moves the blunder check re-searches down a line. Not used live: the live check searches deep instead. | `server/sturddle_view/play/tools_engine.py` |
| `SV_AI_BLUNDER_DROP` | `0.3` | Winning chances (-1..1) a move may lose against the best other move before it counts as a blunder. | `server/sturddle_view/play/tools_engine.py` |
| `SV_AI_SETTLE_DEPTH_MARGIN` | `7` | Live game: a search of every move from the live position may stop early ("settle") from this many plies short of its depth (never below `SV_AI_VERIFICATION_DEPTH`): the max depth, or the depth of a deeper search of the recommended move alone it is compared with. The full-depth check's search of a move alone stops from here too, once the move trails the best other move by more than `SV_AI_RECOMMEND_MARGIN`. | `server/sturddle_view/play/tools_engine.py` |
| `SV_AI_SETTLE_STABLE` | `2` | Live early stop: depths in a row the same move must lead (by `SV_AI_SETTLE_GAP`), or a move alone must trail (by more than `SV_AI_RECOMMEND_MARGIN`), before the search stops. | `server/sturddle_view/play/tools_engine.py` |
| `SV_AI_SETTLE_GAP` | `0.2` | Live early stop: winning chances (-1..1) the best line must lead the second by. Also the gap at which two same-depth searches of one move disagree (see `SV_AI_UNSTABLE_EXTRA_DEPTH`). | `server/sturddle_view/play/tools_engine.py` |
| `SV_AI_UNSTABLE_EXTRA_DEPTH` | `4` | Two same-depth searches of one move that disagree by `SV_AI_SETTLE_GAP`: the next request for it searches this many plies deeper (clamped to the max depth). | `server/sturddle_view/play/tools_engine.py` |
| `SV_AI_MAX_IDEAS` | `3` | Ideas `play_out` takes per turn; a new idea past it is refused until a rejected submit opens one more. A new idea opening with a first move already played out takes no slot. | `server/sturddle_view/play/play_out_caps.py` |
| `SV_AI_PLAY_OUT_MAX_MOVES` | `2` | The model's own moves per `play_out` idea. | `server/sturddle_view/play/play_out_caps.py` |
| `SV_AI_CODE` | `1` | Code mode: the narrator calls its board and engine tools from a script (`run_script`) instead of one by one; `0` goes back to direct tool calls. Ollama always uses direct calls. See [ai-analysis-spec.md](ai-analysis-spec.md#code-mode). | `server/sturddle_view/play/tools_script.py` |
| `SV_AI_CODE_MAX_CALLS` | `16` | Code mode: tool calls per script. | `server/sturddle_view/play/tools_script.py` |
| `SV_AI_CODE_MAX_STEPS` | `200` | Code mode: loop steps per script; also the longest `range`. | `server/sturddle_view/play/tools_script.py` |
| `SV_AI_CODE_MAX_SIZE` | `50000` | Code mode: largest value a script may build (items plus string characters); ten times that in items over the whole script. | `server/sturddle_view/play/tools_script.py` |
| `SV_AI_MIN_DEPTH` | `10` | `analyze`/`top_moves` per-call depth floor; caller's `depth` clamped up (then capped at `SV_AI_ANALYZE_MAX_DEPTH` if lower). Shallow searches rank candidates poorly. | `server/sturddle_view/play/tools_engine.py` |
| `SV_AI_RECOMMEND_MARGIN` | `20` | Dominance margin (cp): the engine's best must beat a `recommend_move` pick by more than this to reject it, whatever the standing. Live, a check at max depth swaps in any stronger move instead (margin 0). | `server/sturddle_view/play/tools_engine.py` |
| `SV_AI_PLAY_OUT_MARGIN` | `50` | `play_out`: a step fails when the mover's eval drops by more than this (cp), except a sacrifice and the forcing moves after it, kept with a note; `test_aim`: a reply more than this below the opponent's best is unsound, and an aim whose best attempt trails the line by more is `weaker_aim` (the line's own moves are stronger), not refuted. Wider than the dominance margin, which sits inside depth-to-depth noise. | `server/sturddle_view/play/tools_engine.py` |
| `SV_AI_AIM_HORIZON` | `3` | `test_aim`: moves of the tested side read off the free line, the aim forced at each where it is legal. | `server/sturddle_view/play/tools_engine.py` |
| `SV_AI_VERIFIER_MAX_REPLIES` | `2` | `test_aim`: opponent replies one `delegate` may test. | `server/sturddle_view/play/tools_engine.py` |
| `SV_MARGIN_SLIGHT_CP` | `30` | Margin band (playbook and analysis verdict): `slightly_better`/`slightly_worse` at this many cp (our POV). | `server/sturddle_view/chess/margins.py` |
| `SV_MARGIN_CLEAR_CP` | `70` | Margin band: `better`/`worse`. | `server/sturddle_view/chess/margins.py` |
| `SV_MARGIN_WINNING_CP` | `150` | Margin band: `winning`/`losing` (much better / much worse). | `server/sturddle_view/chess/margins.py` |
| `SV_MARGIN_DECISIVE_CP` | `300` | Margin band: `decisive`/`hopeless` (winning / losing). | `server/sturddle_view/chess/margins.py` |
| `SV_MARGIN_RESIGN_CP` | `900` | Margin band: `crushing`/`lost`, the playbook's convert / resign notes; mate scores map here. | `server/sturddle_view/chess/margins.py` |
| `SV_AI_PLAYBOOK_OPENING_MIN_PAWNS` | `13` | Playbook phase: pawns on board at or above this -> `opening`. | `server/sturddle_view/play/playbook.py` |
| `SV_AI_PLAYBOOK_MIDDLEGAME_MIN_PAWNS` | `9` | Playbook phase: lower pawn bound of `middlegame`. | `server/sturddle_view/play/playbook.py` |
| `SV_AI_PLAYBOOK_LATE_MIN_PAWNS` | `5` | Playbook phase: lower pawn bound of `late`; fewer -> `endgame`. | `server/sturddle_view/play/playbook.py` |
| `SV_AI_PLAYBOOK_CLOSED_MIN_LOCKED` | `3` | Playbook structure: locked pawn pairs needed for `closed`. | `server/sturddle_view/play/matchers.py` |
| `SV_AI_PLAYBOOK_CLOSED_MAX_OPEN_FILES` | `1` | Playbook structure: most open files a `closed` position may have. | `server/sturddle_view/play/matchers.py` |
| `SV_AI_PLAYBOOK_OPEN_MIN_FILES` | `4` | Playbook structure: open + half-open files needed for `open`. | `server/sturddle_view/play/matchers.py` |
| `SV_AI_PLAYBOOK_MAX_FRAGMENTS` | `3` | Cap on plan fragments per turn (the repetition note rides outside it). | `server/sturddle_view/llm/playbook.py` |
| `SV_AI_PLAYBOOK_DIR` | platform config dir `/playbook` | User playbook files (`*.toml`): override shipped plan text by entry id or add entries; bad entries are logged and skipped. | `server/sturddle_view/play/playbook_catalog.py` |
| `SV_AI_VERIFICATION_DEPTH` | `15` | Floor depth for the end-of-turn recommendation check; searches at least this deep (deeper if the model asked for more). | `server/sturddle_view/play/tools_engine.py` |
| `SV_AI_TOP_MOVES_MAX_N` | `5` | Hard cap on `top_moves` candidate count; over-large `n` clamped. | `server/sturddle_view/play/tools_engine.py` |
| `SV_AI_REPORT_LINE_MAX_PLIES` | `40` | Hard cap on `report_line` continuation length; bounds payload size (no engine search). | `server/sturddle_view/play/tools_engine.py` |
| `SV_AI_RELATED_OPENINGS_MAX_N` | `8` | Cap on sibling variations returned per `related_openings` call; a broad family would otherwise flood context. | `server/sturddle_view/play/tools_openings.py` |
| `SV_AI_OPENING_SHORT_FORM_MIN_WORDS` | `2` | Fewest words in a shortened opening name ("Bellon Gambit") for the AI prose to link it; a one-word tail ("Closed") is ordinary prose. | `server/sturddle_view/openings.py` |
| `SV_AI_OPENING_PHASE_SLACK_PLIES` | `12` | Plies of slack past the book line before the commentary opening-theory directive (mandating a `related_openings` call) switches off. | `server/sturddle_view/api/_ai_kick.py` |
| `SV_AI_OPENING_THEORY_MIN_SHARE` | `0.04` | An ECO move counts as theory only when its named lines reach this share of the top continuation's (tricks sit below `0.01`). | `server/sturddle_view/play/opening_reply.py` |
| `SV_AI_OPENING_ALTERNATIVES_MAX` | `3` | Sibling theory moves carried alongside a book reply for the prose to name. | `server/sturddle_view/play/opening_reply.py` |
| `SV_AI_ANNOTATION_PER_COMMENT_MAX` | `200` | Max characters per PGN annotation before truncation. | `server/sturddle_view/api/_ai_kick.py` |
| `SV_AI_ANNOTATION_TOTAL_MAX` | `1500` | Max total characters across annotations before trailing entries are dropped. | `server/sturddle_view/api/_ai_kick.py` |
| `SV_AI_INLINE_TOOL_ID_LEN` | module const | Synthetic `tool_use_id` length for inline-tool-call recovery. | `server/sturddle_view/llm/inline_tool_calls.py` |

### AI debug flags

| Var | Default | Effect | Where |
|---|---|---|---|
| `SV_AI_TRANSCRIPT` | unset | Opt-in: write per-turn transcripts to disk. | `server/sturddle_view/llm/transcript.py` |
| `SV_AI_FORCE_INLINE_CALLS` | `0` | Force the model to emit tool calls as inline text (exercises the inline-call recovery path). Accepts `1`/`true`/`yes`/`on`. | `server/sturddle_view/llm/prompts.py` |

## Test-only

Set or read only by the test suite; the app reads just `SV_READY_PORT`
and `SV_AUTH_DISABLED`.

| Var | Default | Effect | Where |
|---|---|---|---|
| `SV_AUTH_DISABLED` | `0` | Treat every request as the host token (no CLI flag). The e2e harness sets it; a test turns auth back on with `SV_AUTH_DISABLED=0`. | `server/sturddle_view/auth.py` |
| `SV_READY_PORT` | unset | Harness-owned loopback port the server connects to once it is listening, a deterministic ready signal. | `server/sturddle_view/_uvicorn_signal.py` |
| `SVTEST_SYZYGY_PATH` | unset | Syzygy tablebase directory; tablebase tests skip without it (or `--syzygy-path`). | `server/tests/test_tablebase.py` |
| `SVTEST_WS_STRESS` | unset | Opt in to the WebSocket shutdown stress repro. | `server/tests/test_ws_shutdown_repro.py` |
| `SVTEST_WS_STRESS_ITERS` | `20` | Stress iterations. | `server/tests/test_ws_shutdown_repro.py` |
| `SVTEST_WS_STRESS_CLIENTS` | `12` | WebSocket clients per iteration. | `server/tests/test_ws_shutdown_repro.py` |
| `SVTEST_WS_STRESS_BYPASS_GUARD` | unset | Remove the app's shutdown guard to confirm the repro still fires. | `server/tests/test_ws_shutdown_repro.py` |
