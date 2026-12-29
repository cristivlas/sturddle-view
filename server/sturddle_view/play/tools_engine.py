"""Engine-backed tools for the AI analysis agent.

`analyze` is the first real tool: spawns a throwaway UCI engine,
configures a depth-only search limit, drains info events until the
engine signals bestmove (or the cancel token flips), and returns a
structured eval record. Searches are depth-only by design -- a time
limit makes the bestmove non-deterministic on near-equal candidates.

Per spec sec. Architecture: one throwaway engine per analyze call (pool
later if perf demands). Hard caps live as named consts + SV_ env vars
(no magic numbers); out-of-range requests are clamped, not rejected,
so the agent never stalls on a guardrail.

Tuned and live-tested: see "Stability" in docs/ai-analysis-spec.md before
changing the round loop or the final check.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field, replace
from typing import Any, Awaitable, Callable

import chess
import chess.engine

from ..chess.board import PLIES_PER_MOVE
from ..chess.engine_info import serialize_info
from ..chess.results import SIDE_BLACK, SIDE_WHITE
from ..chess.score import SCORE_CP, SCORE_MATE
from ..config import (
    AI_ANALYZE_MAX_DEPTH_KEY,
    AI_VERIFICATION_DEPTH_KEY,
    ANALYSIS_MULTIPV_KEY,
    _DEFAULT_AI_ANALYZE_MAX_DEPTH,
    _DEFAULT_AI_VERIFICATION_DEPTH,
    _DEFAULT_ANALYSIS_MULTIPV,
)
from ..engines import multipv_cap
from ..env_utils import env_float, env_int
from ..error_detail import ERROR_KEY, REASON_KEY
from ..events import EVT_ENGINE_SEARCH_START, Event, EventBus
from ..llm import ToolSpec
from ..llm.cancel import CancelToken
from ..llm.tool_progress import report_progress, skip_progress
from ..llm.tools import (
    DETAIL_KEY,
    INVALID_INPUT_ERROR,
    NO_LIVE_POSITION_ERROR,
    integer_prop,
    object_schema,
    string_list_prop,
    string_prop,
    tool_error,
)
from .engine_analysis import (
    log_spawn_failure,
    resolve_eval_pov_white_or_stm,
    spawn_analysis_engine,
)
from .engine_info_pump import is_interesting_info, publish_engine_info, pump_engine_info
from . import difficulty
from .engine_supervisor import EngineSupervisor
from .play_out_caps import (
    MARGIN_SLOT,
    MAX_IDEAS_SLOT,
    MAX_MOVES_SLOT,
    PlayOutCaps,
    play_out_caps,
)
# the caps' fallbacks, for callers that knew them here
from .play_out_caps import MAX_IDEAS, PLAY_OUT_DEPTH, PLAY_OUT_MARGIN_CP, PLAY_OUT_MAX_MOVES  # noqa: F401
from .playbook import Situation
from .playbook_tags import AHEAD_MARGINS
from .sacrifices import static_exchange
from .tactics import all_forks, all_pins, piece_label


log = logging.getLogger(__name__)


# TODO: dynamic cap -- allow deeper searches when few pieces remain
# (endgames resolve deep cheaply and benefit from it).
# Hard cap -- the agent can request any depth, but we clamp to this.
# Settings (ai_analyze_max_depth) override per call; the env default is the
# fallback when no settings are wired (ops/tests). Searches are depth-only
# (no time limit): a timer firing before the depth completes makes the
# bestmove non-deterministic.
MAX_DEPTH = env_int("SV_AI_ANALYZE_MAX_DEPTH", _DEFAULT_AI_ANALYZE_MAX_DEPTH)

# Floor for the end-of-turn recommendation check: it searches at least
# this deep regardless of the (often shallow) depth the model picked, so
# the authoritative verdict isn't a shallow rubber-stamp. Settings
# (ai_verification_depth) override per call; env is the fallback.
VERIFICATION_DEPTH = env_int("SV_AI_VERIFICATION_DEPTH", _DEFAULT_AI_VERIFICATION_DEPTH)

# Dominance margin: the engine's best must beat a move by strictly more
# than this many cp (STM POV) to reject it -- recommend_move's pick, and
# test_aim's reply soundness. Mate scores ignore it.
_DEFAULT_RECOMMEND_MARGIN_CP = 20
RECOMMEND_MARGIN_CP = env_int("SV_AI_RECOMMEND_MARGIN", _DEFAULT_RECOMMEND_MARGIN_CP)

# test_aim: moves of the tested side read off the free line for the aim.
_DEFAULT_AIM_HORIZON = 3
AIM_HORIZON = env_int("SV_AI_AIM_HORIZON", _DEFAULT_AIM_HORIZON, min_value=1)

# test_aim: replies one delegate may test.
_DEFAULT_VERIFIER_MAX_REPLIES = 2
VERIFIER_MAX_REPLIES = env_int(
    "SV_AI_VERIFIER_MAX_REPLIES", _DEFAULT_VERIFIER_MAX_REPLIES, min_value=1,
)

# Extra plies for a search after a quiet move (no capture, check or
# promotion): what punishes it is a quiet threat the search finds late,
# not a recapture quiescence resolves. Still clamped to the max depth.
_DEFAULT_QUIET_EXTRA_DEPTH = 6
QUIET_EXTRA_DEPTH = env_int("SV_AI_QUIET_EXTRA_DEPTH", _DEFAULT_QUIET_EXTRA_DEPTH, min_value=0)

# The blunder check follows a searched line this many full moves further,
# searching again each time: a refutation past the first search's horizon
# shows up there.
_DEFAULT_LINE_CHECKS = 2
LINE_CHECKS = env_int("SV_AI_LINE_CHECKS", _DEFAULT_LINE_CHECKS, min_value=0)

# A move that costs more than this in winning chances (-1..1, Lichess's
# blunder line) is a blunder: left out of every search from the position
# and never recommended. Chances, not cp: a decided position's eval swings
# without anything being lost.
_DEFAULT_BLUNDER_DROP = 0.3
BLUNDER_DROP = env_float("SV_AI_BLUNDER_DROP", _DEFAULT_BLUNDER_DROP, min_value=0.0)
# lichess's mistake tier (its blunder tier is BLUNDER_DROP's default): a
# PGN slide this deep sends the move played to the engine (_pgn_slides)
_DEFAULT_MISTAKE_DROP = 0.2
MISTAKE_DROP = env_float("SV_AI_MISTAKE_DROP", _DEFAULT_MISTAKE_DROP, min_value=0.0)
# Lichess's winning-chances curve: its slope, and the cp it saturates at.
_CHANCES_SLOPE = 0.00368208
_CHANCES_CAP_CP = 1000
# Lichess's mate rule, which the curve can't see: a forced mate given up
# for less than this, or walked into from better than minus this, blunders.
_MATE_BLUNDER_CP = 700

# Live root searches of several lines stop once one move is clearly best: at
# most this many plies short of the max depth, best for the last
# SETTLE_STABLE depths, and ahead of the second line by SETTLE_GAP in
# winning chances. The move is then settled: recommend_move takes it.
_DEFAULT_SETTLE_DEPTH_MARGIN = 7
SETTLE_DEPTH_MARGIN = env_int("SV_AI_SETTLE_DEPTH_MARGIN", _DEFAULT_SETTLE_DEPTH_MARGIN, min_value=0)
_DEFAULT_SETTLE_STABLE = 2
SETTLE_STABLE = env_int("SV_AI_SETTLE_STABLE", _DEFAULT_SETTLE_STABLE, min_value=1)
_DEFAULT_SETTLE_GAP = 0.2
SETTLE_GAP = env_float("SV_AI_SETTLE_GAP", _DEFAULT_SETTLE_GAP, min_value=0.0)

# The live final check also stops once calm: past the model's depth (never
# short of SEARCH_DEPTH), one move best for the last CALM_DEPTHS depths, its
# lead under CALM_LEAD at each (a growing lead is an only move's). A
# position turns tricky (no calm stop; a clear lead still settles) once, from
# MIN_DEPTH on, the best line's lead over the second or its own winning
# chances fall CALM_SWING below their high, a new best line's lead plus the
# old one's reaches it, or the best line gets mated. CALM_DEPTHS above the
# max depth turns calm stops off.
_DEFAULT_CALM_DEPTHS = 6
CALM_DEPTHS = env_int("SV_AI_CALM_DEPTHS", _DEFAULT_CALM_DEPTHS, min_value=1)
_DEFAULT_CALM_SWING = 0.08
CALM_SWING = env_float("SV_AI_CALM_SWING", _DEFAULT_CALM_SWING, min_value=0.01)
_DEFAULT_CALM_LEAD = 0.15
CALM_LEAD = env_float("SV_AI_CALM_LEAD", _DEFAULT_CALM_LEAD, min_value=0.0)

# Two searches of one move at the same depth that differ by SETTLE_GAP in
# winning chances: the depth is too shallow to judge it; the next request
# searches this many plies deeper (clamped to the max depth).
_DEFAULT_UNSTABLE_EXTRA_DEPTH = 4
UNSTABLE_EXTRA_DEPTH = env_int(
    "SV_AI_UNSTABLE_EXTRA_DEPTH", _DEFAULT_UNSTABLE_EXTRA_DEPTH, min_value=1,
)

# Centipawn stand-in for a mate score in eval-drop arithmetic.
_MATE_SCORE_CP = 100_000

# recommend_move rejection reason when the side ahead offers a repetition.
_REPEAT_AHEAD_REASON = (
    "{san} repeats the position; ahead, a repetition only offers the "
    "draw. Recommend a move that makes progress."
)

# Default search depth when the caller omits one. 20 plies
# gives reliable tactical resolution; lower values surface noisy bestmoves.
# Model-supplied depth is floored at MIN_DEPTH below.
_DEFAULT_SEARCH_DEPTH = 20
SEARCH_DEPTH = env_int("SV_AI_SEARCH_DEPTH", _DEFAULT_SEARCH_DEPTH, min_value=1)

# Floor on model-supplied depth -- shallower searches rank candidates poorly.
_DEFAULT_MIN_DEPTH = 10
MIN_DEPTH = env_int("SV_AI_MIN_DEPTH", _DEFAULT_MIN_DEPTH)

# top_moves: hard cap on the model-supplied candidate list length.
# Each candidate runs one sequential search; cost scales linearly.
_DEFAULT_TOP_MOVES_MAX_N = 5
TOP_MOVES_MAX_N = env_int("SV_AI_TOP_MOVES_MAX_N", _DEFAULT_TOP_MOVES_MAX_N)

# Per-candidate default depth -- match analyze's default; with the
# model-supplied list capped at TOP_MOVES_MAX_N, worst-case cost is
# bounded and shallower defaults were producing weak candidate ranking.
_DEFAULT_TOP_MOVES_DEPTH = SEARCH_DEPTH

# A live search request cut to the default depth.
_LIVE_DEPTH_NOTE = (
    "live game: searched at the default depth; the final check of the "
    "recommended move searches deeper"
)

# MultiPV: analyze's optional `lines` arg and top_moves' one-search batch
# only make sense from two lines up; fewer is a plain best-line search.
_MIN_LINES = 2

# report_line: hard cap on the reported continuation length. A line is
# replayed move-by-move (no engine); the cap just bounds payload size.
_DEFAULT_REPORT_LINE_MAX_PLIES = 40
REPORT_LINE_MAX_PLIES = env_int("SV_AI_REPORT_LINE_MAX_PLIES", _DEFAULT_REPORT_LINE_MAX_PLIES)


EngineLauncher = Callable[[], EngineSupervisor]
GameIdProvider = Callable[[], str | None]
BoardProvider = Callable[[], chess.Board | None]
# Provider that returns the live app settings object (or None). Lets
# the throwaway analysis engine inherit Threads/Hash/Syzygy/etc. from
# the same source HVE's analysis path uses.
SettingsProvider = Callable[[], Any]
# The analysis engine's probed MultiPV max (Engine.multipv_max semantics).
MultipvMaxProvider = Callable[[], int | None]
# The current AI turn's book move (UCI), or None when the turn has none.
BookMoveProvider = Callable[[], str | None]
# Live-position Situation (play/playbook.py) for the repetition veto.
SituationProvider = Callable[[], Situation | None]
# True once the turn is out of rounds: recommend_move then takes the best
# played-out move unconditionally.
FallbackProvider = Callable[[], bool]
AnalyzeTool = Callable[..., Awaitable[dict[str, Any]]]


# How far ahead the PGN's evals are read, in full moves: the reply, then as
# far as a line check follows a line. PlayedGame carries PGN_EVALS of them,
# both engines' for each full move.
PGN_LOOKAHEAD_MOVES = 1 + LINE_CHECKS
PGN_EVALS = 2 * PGN_LOOKAHEAD_MOVES + 2


@dataclass(slots=True, frozen=True)
class PlayedGame:
    """A viewed game at the live position: the move played, the reply (None
    at the game's end), and the PGN's white-POV evals of the positions 0..
    PGN_EVALS - 1 plies on (0: before the move; None where not recorded).
    When each side's engine scores its own moves, even plies are the
    opponent's engine's, odd plies the mover's own."""
    move: chess.Move
    reply: chess.Move | None
    evals: tuple[dict | None, ...] = ()

    def series(self, start: int) -> list[chess.engine.PovScore | None]:
        """Every other eval from ply `start`: one engine's."""
        return [_pgn_score(e) for e in self.evals[start::PLIES_PER_MOVE]]

    @property
    def before(self) -> chess.engine.PovScore | None:
        return (self.series(0) or [None])[0]

    @property
    def after(self) -> chess.engine.PovScore | None:
        """After the reply."""
        scores = self.series(0)
        return scores[1] if len(scores) > 1 else None


# None outside a viewed game, or at its end.
GameProvider = Callable[[], PlayedGame | None]
# True when the position has no recorded next move: its future is unknown.
LiveProvider = Callable[[], bool]


def _is_quiet(board: chess.Board, move: chess.Move) -> bool:
    return not (board.is_capture(move) or move.promotion or board.gives_check(move))


def _is_sacrifice(board: chess.Board, move: chess.Move) -> bool:
    """`move` gives material up on its square: what it is for shows deep,
    like a quiet move's punishment."""
    return static_exchange(board, move) < 0


def _quiet_depth(board: chess.Board, move: chess.Move, depth: int, max_depth: int) -> int:
    """`depth`, plus QUIET_EXTRA_DEPTH (clamped to `max_depth`) when `move`
    is quiet."""
    if not _is_quiet(board, move):
        return depth
    return min(depth + QUIET_EXTRA_DEPTH, max_depth)


def _settings(settings_provider: SettingsProvider | None):
    return settings_provider() if settings_provider else None


def _search_pov(settings_provider: SettingsProvider | None, board: chess.Board) -> chess.Color:
    """Eval POV a tool search's engine_info is serialized in (live or reused)."""
    return resolve_eval_pov_white_or_stm(_settings(settings_provider), board.turn)


def _settings_int(
    settings_provider: SettingsProvider | None, attr: str, fallback: int,
) -> int:
    """Read an int setting via the provider, falling back to the module
    const when no provider/setting is wired. One source for the
    settings-or-default depth-cap lookup the tools share."""
    settings = _settings(settings_provider)
    value = getattr(settings, attr, None) if settings is not None else None
    return int(value) if isinstance(value, int) else fallback


def _caps(settings_provider: SettingsProvider | None) -> PlayOutCaps:
    """play_out caps in force (see play_out_caps): a step fails when the
    mover's eval drops by more than margin_cp across its move, and test_aim
    fails an aim whose best attempt trails the line by more -- wider than
    the dominance margin, since 20cp sits inside depth-to-depth eval noise.
    depth: play_out / test_aim searches, shallower than the final
    recommend_move check, which stays the referee."""
    return play_out_caps(_settings(settings_provider))


def _max_depth(settings_provider: SettingsProvider | None) -> int:
    return _settings_int(settings_provider, AI_ANALYZE_MAX_DEPTH_KEY, MAX_DEPTH)


def _verification_depth(settings_provider: SettingsProvider | None) -> int:
    return _settings_int(settings_provider, AI_VERIFICATION_DEPTH_KEY, VERIFICATION_DEPTH)


def _multipv_max(multipv_max_provider: MultipvMaxProvider | None) -> int:
    return (multipv_max_provider() if multipv_max_provider else None) or 0


def analyze_lines_cap(
    settings_provider: SettingsProvider | None,
    multipv_max_provider: MultipvMaxProvider | None,
) -> int:
    """Most lines `analyze` may return: the Lines setting capped by the
    analysis engine's MultiPV max. Below _MIN_LINES the arg isn't offered."""
    lines = _settings_int(settings_provider, ANALYSIS_MULTIPV_KEY, _DEFAULT_ANALYSIS_MULTIPV)
    return min(lines, _multipv_max(multipv_max_provider))

# Default fallback game_id when the tool runs outside a live HVE
# session (e.g. unit tests, future post-game path). engine_info events
# still need *some* game_id so the client's per-session muxing works.
_ANALYZE_GAME_ID_FALLBACK = "ai-analyze"

# Move-notation constraint reused in every tool description that takes
# a move string. PGN-style continuation marks ('...d6', '23...Nf6') are
# not SAN; the server strips them defensively (see _strip_move_prefix)
# but the prompt steers models away to keep tool inputs clean.
MOVE_NOTATION_CONSTRAINT = (
    " Use bare UCI or SAN -- no PGN continuation prefix "
    "('...d6' should be 'd6')."
)
_MOVE_ARG_DESCRIPTION = (
    "Move in UCI (e.g. 'g1f3', 'e7e8q') or SAN (e.g. "
    "'Nf3', 'O-O', 'exd5')."
    + MOVE_NOTATION_CONSTRAINT
)

# Tool names -- single source of truth (the ToolSpecs below use them, and
# the coordinator imports them rather than hardcoding string literals).
ANALYZE_TOOL_NAME = "analyze"
MATERIAL_TOOL_NAME = "material"
TACTICS_TOOL_NAME = "tactics"
TOP_MOVES_TOOL_NAME = "top_moves"
PIECE_AT_TOOL_NAME = "piece_at"
VALIDATE_MOVE_TOOL_NAME = "validate_move"
RECOMMEND_MOVE_TOOL_NAME = "recommend_move"
REPORT_LINE_TOOL_NAME = "report_line"
PLAY_OUT_TOOL_NAME = "play_out"
TEST_AIM_TOOL_NAME = "test_aim"

# Progress steps of the dominance check (see tool_progress): the baseline
# search of the engine's own best, then the candidate's. Panel labels key on
# these names.
PROGRESS_ENGINE_BEST = "engine_best"
PROGRESS_SEARCH_MOVE = "search_move"

# Shared description for the `fen` arg across every FEN-taking tool spec
# (analyze, material). One source so the startpos affordance stays in sync.
_FEN_ARG_DESCRIPTION = "FEN string, or 'startpos' for the initial position."

# A move number with its dots ('5.', '5...') or a bare continuation ('...').
# Public: the delegate's verdict check reads cited lines with it too.
MOVE_NUMBER_PATTERN = r"(?:\d+\.(?:\.\.)?|\.\.\.)"

# Tool argument and result keys. depth / pv / nodes / score double as
# python-chess InfoDict keys; the results mirror the engine's names.
# fen / move / aim are public: `delegate` (ai_analysis) shares them.
FEN_KEY = "fen"
_FROM_FEN_KEY = "from_fen"
MOVE_KEY = "move"
AIM_KEY = "aim"
_MOVES_KEY = "moves"
_SQUARE_KEY = "square"
_DEPTH_KEY = "depth"
_PV_KEY = "pv"
_LINES_KEY = "lines"
_NODES_KEY = "nodes"
_BESTMOVE_KEY = "bestmove"
_SCORE_KEY = "score"
_UCI_KEY = "uci"
_SAN_KEY = "san"
_OK_KEY = "ok"
_POST_MOVE_FEN_KEY = "post_move_fen"
_CANCELLED_KEY = "cancelled"
_TRUNCATED_KEY = "truncated"
_LIMITS_USED_KEY = "limits_used"
_MOVE_INPUT_KEY = "move_input"
_PIECE_KEY = "piece"
_PLY_KEY = "ply"
_BY_KEY = "by"
_SCORE_TEXT_KEY = "score_text"
_NOTE_KEY = "note"
# Public: the loop keys play_out's one-step-per-idea round rule on it.
PLAY_OUT_IDEA_KEY = "idea"
_REPLY_KEY = "reply"
_MULTIPV_KEY = "multipv"
_FAILED_KEY = "failed"
_EVAL_BEFORE_KEY = "eval_before"
_EVAL_AFTER_KEY = "eval_after"
_DROP_KEY = "drop_cp"
# play_out / recommend_move: the engine's best move in the position searched
_ENGINE_BEST_KEY = "engine_best"
# top_moves ranks on this, then pops it before returning.
_SORT_KEY = "_sort_key"
_CANDIDATES_KEY = "candidates"
_ERRORS_KEY = "errors"
_MOVE_SAN_KEY = "move_san"
# Public: delegate echoes move_uci and names the refuting line; the verifier
# gate reads test_aim's line and refuted flag.
MOVE_UCI_KEY = "move_uci"
LINE_KEY = "line"
REFUTED_KEY = "refuted"
REFUTATION_KEY = "refutation"
SOUND_KEY = "sound"
UNTESTED_KEY = "untested"
_TRICKY_KEY = "tricky"
_SETTLED_KEY = "settled"
_WEAKER_AIM_KEY = "weaker_aim"
_AIM_AT_KEY = "aim_at"

# Error codes and details repeated across the tools. The move-parse codes
# and the empty-move detail are public: `delegate` (ai_analysis) shares them.
_INVALID_SQUARE = "invalid_square"
_ILLEGAL_MOVE = "illegal_move"
INVALID_MOVE_ERROR = "invalid_move"
_RECOMMENDATION_REJECTED = "recommendation_rejected"
_MOVE_NOT_STRING = "move must be a string"
MOVE_EMPTY_DETAIL = "move must be a non-empty string"
_MOVES_EMPTY = "moves must be a non-empty list of strings"


# Wire-shape ToolSpec describing this tool to the model. Lives next to
# the implementation so prompt text + schema + behavior move together;
# app.py only wires (spec, callable) into the registry.
# a mate has no score_cp / score_pawns; score_text is always there
_EVAL_FIELDS_SHAPE = f"{_SCORE_TEXT_KEY}, score_cp?, score_pawns?, mate?"


_ENGINE_PICK_KEY = "engine_pick"

_TOP_MOVES_RANKS = (
    "Rank YOUR candidate moves in the live position. You supply "
    "2-5 moves; each is searched and returned sorted "
    f"best-first for the side to move (capped at {TOP_MOVES_MAX_N}). "
)
_TOP_MOVES_ERRORS = "Illegal candidates come back as per-entry errors."

TOP_MOVES_TOOL_SPEC = ToolSpec(
    name=TOP_MOVES_TOOL_NAME,
    description=(
        _TOP_MOVES_RANKS
        + "Fields per entry: move_uci, move_san, score_cp, score_text, "
        "score_pawns, mate, depth (eval fields are white-POV). "
        + _TOP_MOVES_ERRORS
    ),
    script_description=_TOP_MOVES_RANKS + _TOP_MOVES_ERRORS,
    input_schema=object_schema(
        {
            _MOVES_KEY: string_list_prop(
                "Candidate moves in UCI or SAN. Capped at "
                f"{TOP_MOVES_MAX_N}; extras dropped."
                + MOVE_NOTATION_CONSTRAINT
            ),
            _DEPTH_KEY: integer_prop(
                "Per-candidate depth. Go deeper when candidates score "
                "close -- shallow ranking is unreliable."
            ),
        },
        required=[_MOVES_KEY],
    ),
    returns=(
        f"{{side_to_move, {FEN_KEY}, {_LIMITS_USED_KEY}: {{{_DEPTH_KEY}, {_NOTE_KEY}?}}, "
        f"{_CANDIDATES_KEY}: [{{{_MOVE_SAN_KEY}, {MOVE_UCI_KEY}, "
        f"{_EVAL_FIELDS_SHAPE}, {_DEPTH_KEY}?, {_ENGINE_PICK_KEY}?: True (the engine's own "
        "move, added when you left it out)}] best-first for the side to move, "
        f"scores white-POV; {_ERRORS_KEY}?: [{{{_MOVE_INPUT_KEY}, {ERROR_KEY}, {DETAIL_KEY}}}], "
        f"{_TRUNCATED_KEY}?: True, {_CANCELLED_KEY}?: True}}"
    ),
)


_PIECE_AT_CARD = (
    "Any piece-on-square claim is worth confirming first -- explicit "
    "(\"knight on f3\") or implied (centralize, push, capture, defend, "
    "pin, fork, etc). Result: piece symbol (upper=white, lower=black) or "
    "null. Defaults to the live position; pass `fen` to read a square in "
    "any position you are reasoning about."
)


PIECE_AT_TOOL_SPEC = ToolSpec(
    name=PIECE_AT_TOOL_NAME,
    description=(
        "Piece on a square, or null. Reads the live position by default; "
        "pass `fen` to read any position. Call before naming any "
        "piece-on-square in prose."
    ),
    input_schema=object_schema(
        {
            _SQUARE_KEY: string_prop(
                "Algebraic square name, e.g. 'e4', 'a1', 'h8'. "
                "Case-insensitive."
            ),
            FEN_KEY: string_prop(
                "Position to read, or 'startpos'. Omit to use the live "
                "position."
            ),
        },
        required=[_SQUARE_KEY],
    ),
    card=_PIECE_AT_CARD,
    script_note="",
    returns=f"{{{_SQUARE_KEY}, {_PIECE_KEY}: {{type, color, symbol}} | None}}",
)


_VALIDATE_MOVE_CARD = (
    "For a move of your own in the live position -- not one a tool "
    "returned, nor one inside a line a tool calculated. Result: legal "
    "(bool), uci, san. A legal=false move is not playable here."
)


VALIDATE_MOVE_TOOL_SPEC = ToolSpec(
    name=VALIDATE_MOVE_TOOL_NAME,
    description=(
        "Check if a move (UCI or SAN) is legal in the live position. Only "
        "for a move no tool returned as a candidate or a line's first move."
    ),
    input_schema=object_schema(
        {MOVE_KEY: string_prop(_MOVE_ARG_DESCRIPTION)},
        required=[MOVE_KEY],
    ),
    card=_VALIDATE_MOVE_CARD,
    script_note="",
    returns=f"{{legal: True, {_UCI_KEY}, {_SAN_KEY}}}",
)


ANALYZE_TOOL_SPEC = ToolSpec(
    name=ANALYZE_TOOL_NAME,
    description=(
        "Deep search of a position. Returns white-POV eval: score_cp, "
        "score_text, mate (signed plies when forced), depth, pv, bestmove. "
        "Use the numbers internally; eval discipline still applies."
    ),
    input_schema=object_schema(
        {
            FEN_KEY: string_prop(_FEN_ARG_DESCRIPTION),
            _DEPTH_KEY: integer_prop(
                "Search depth. Go deeper on sharp or close positions -- "
                "a shallow search misjudges tactics."
            ),
        },
        required=[FEN_KEY],
    ),
    returns=(
        f"{{{_EVAL_FIELDS_SHAPE}, {_DEPTH_KEY}?, {_PV_KEY}?: [uci], {_BESTMOVE_KEY}?: uci, "
        f"{_NODES_KEY}?, {_LIMITS_USED_KEY}: {{{_DEPTH_KEY}, {_NOTE_KEY}?}}, "
        f"{_CANCELLED_KEY}?: True}}, white-POV; asked for `{_LINES_KEY}`, also "
        f"{_LINES_KEY}: [those eval fields per line], {_SETTLED_KEY}?: str, {_TRICKY_KEY}?: str"
    ),
)


def analyze_tool_spec(
    settings_provider: SettingsProvider | None,
    multipv_max_provider: MultipvMaxProvider | None,
) -> ToolSpec:
    """ANALYZE_TOOL_SPEC plus the `lines` arg, offered only while the Lines
    setting and the analysis engine's MultiPV allow two or more."""
    def extra() -> dict[str, Any]:
        cap = analyze_lines_cap(settings_provider, multipv_max_provider)
        if cap < _MIN_LINES:
            return {}
        return {_LINES_KEY: integer_prop(
            f"Return the best {_MIN_LINES}-{cap} lines, ranked, under `lines`. "
            "Ask when comparing alternatives or at a critical moment (only "
            "move vs several good options); omit for just the best line."
        )}
    return replace(ANALYZE_TOOL_SPEC, extra_properties=extra)


# material and tactics take just a FEN.
_FEN_ONLY_SCHEMA = object_schema(
    {FEN_KEY: string_prop(_FEN_ARG_DESCRIPTION)}, required=[FEN_KEY],
)


# Piece types reported by `material`. Kings are omitted -- always one per
# side, so they carry no material signal.
_MATERIAL_PIECE_TYPES = (
    chess.PAWN, chess.KNIGHT, chess.BISHOP, chess.ROOK, chess.QUEEN,
)


MATERIAL_TOOL_SPEC = ToolSpec(
    name=MATERIAL_TOOL_NAME,
    description=(
        "Ground a material claim with exact piece counts before stating "
        "it. Returns per-color counts keyed by piece name (pawn, knight, "
        "bishop, rook, queen); kings are omitted. Pass a FEN. Raw counts "
        "only -- no values assigned: you judge the balance yourself."
    ),
    input_schema=_FEN_ONLY_SCHEMA,
    returns=f"{{{SIDE_WHITE}: {{piece name: count}}, {SIDE_BLACK}: {{piece name: count}}}}",
)


TACTICS_TOOL_SPEC = ToolSpec(
    name=TACTICS_TOOL_NAME,
    description=(
        "Pins and forks actually on the board, both colors. Pins are to "
        "the king or queen only. Call before writing 'pin', 'pinned', "
        "'fork' or 'forks' about a position; an empty list means there is "
        "none to name. Pass a FEN."
    ),
    input_schema=_FEN_ONLY_SCHEMA,
    returns=f"{{pins: [{{pinned, {_BY_KEY}, to}}], forks: [{{{_BY_KEY}, targets: [str]}}]}}",
)


def _parse_fen(raw: str) -> chess.Board:
    """`startpos` is a convenience alias for the standard initial position
    that mirrors the UCI/PGN convention; anything else must be a real
    FEN string the python-chess parser accepts."""
    if raw == "startpos":
        return chess.Board()
    return chess.Board(fen=raw)


def _parse_fen_arg(input_: dict) -> tuple[chess.Board | None, dict | None]:
    """Read+parse the `fen` arg for FEN-taking tools (analyze, material).
    Returns (board, None) on success or (None, error_envelope). Strips
    surrounding whitespace first so '  startpos  ' parses like 'startpos'."""
    fen = input_.get(FEN_KEY)
    if not isinstance(fen, str) or not fen.strip():
        return None, tool_error("missing_fen")
    try:
        return _parse_fen(fen.strip()), None
    except ValueError as exc:
        return None, tool_error("invalid_fen", str(exc))


def _depth_limit(
    input_: dict, default_depth: int, max_depth: int, *, live: bool = False,
) -> tuple[chess.engine.Limit, dict]:
    """Build a depth-only chess.engine.Limit from the agent's requested
    depth (clamped to `max_depth`), falling back to `default_depth`. Returns
    the Limit and a dict echoing the effective depth (tool output + test
    assertions). `live`: a live game, where the pick's final check searches
    deep -- clamped to `default_depth` too, and the echo says so when that
    cut a request. Time limits are intentionally not supported: a timer that
    fires before the depth is reached makes the bestmove non-deterministic,
    which flips the pick on near-equal candidates."""
    if live:
        max_depth = min(default_depth, max_depth)
    raw_depth = input_.get(_DEPTH_KEY)
    asked = None
    if raw_depth is not None:
        try:
            asked = int(raw_depth)
            depth = max(min(MIN_DEPTH, max_depth), min(asked, max_depth))
        except (TypeError, ValueError):
            depth = default_depth
    else:
        depth = default_depth
    used = {_DEPTH_KEY: depth}
    if live and asked is not None and asked > depth:
        used[_NOTE_KEY] = _LIVE_DEPTH_NOTE
    return chess.engine.Limit(depth=depth), used


def _score_to_cp(score: chess.engine.PovScore | None) -> dict:
    """Normalize a python-chess PovScore into wire fields.

    Surfaced fields:
    - `score_cp`: raw centipawns, integer, white POV (positive = white
      better). Authoritative numeric value.
    - `score_pawns`: same value in pawn units, float to 2 decimals.
      Belt-and-suspenders for LLM consumers that have been observed to
      treat `score_cp` as pawns (a 100x interpretation error). Exposing
      both removes the ambiguity at the wire.
    - `score_text`: presentation-ready string, e.g. "+0.02", "-1.45",
      or "mate in 3". Drop-in for prose so the model does not have to
      do arithmetic.
    - `mate`: signed plies-to-mate when present (overrides cp meaning).

    POV: white-relative regardless of side to move. Matches the view-mode
    convention; user-relative flipping is a play-side concern.
    """
    if score is None:
        return {}
    s = score.white()
    out: dict = {}
    cp = s.score(mate_score=None)
    if cp is not None:
        out["score_cp"] = cp
        out["score_pawns"] = round(cp / 100.0, 2)
        out[_SCORE_TEXT_KEY] = f"{cp / 100.0:+.2f}"
    mate = s.mate()
    if mate is not None:
        out[SCORE_MATE] = mate
        # Mate beats cp for the human-readable string. python-chess uses
        # signed plies, but coaching prose works better in moves: "mate
        # in 3" reads cleaner than "mate in 6 plies".
        sign = "+" if mate > 0 else "-"
        moves = (abs(mate) + 1) // 2
        out[_SCORE_TEXT_KEY] = f"{sign}M{moves}"
    return out


def _requested_lines(input_: dict, cap: int) -> int:
    """analyze's `lines` arg clamped to [_MIN_LINES, cap]; 0 = best line
    only (absent, unusable, or lines unavailable)."""
    raw = input_.get(_LINES_KEY)
    if raw is None or cap < _MIN_LINES:
        return 0
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return 0
    return min(n, cap) if n >= _MIN_LINES else 0


def _eval_fields(board: chess.Board, info: chess.engine.InfoDict) -> dict:
    """A searched line's eval, depth and pv (shared by analyze and top_moves)."""
    out = _score_to_cp(info.get(_SCORE_KEY))
    if info.get(_DEPTH_KEY) is not None:
        out[_DEPTH_KEY] = info[_DEPTH_KEY]
    pv = _pv_to_uci(board, info.get(_PV_KEY))
    if pv:
        out[_PV_KEY] = pv
    return out


def _line_fields(board: chess.Board, info: chess.engine.InfoDict) -> dict:
    """analyze's per-line result: _eval_fields plus nodes and the pv's first move."""
    out = _eval_fields(board, info)
    if info.get(_NODES_KEY) is not None:
        out[_NODES_KEY] = info[_NODES_KEY]
    if _PV_KEY in out:
        out[_BESTMOVE_KEY] = out[_PV_KEY][0]
    return out


def _pv_to_uci(board: chess.Board, pv: list[chess.Move] | None) -> list[str]:
    if not pv:
        return []
    return [m.uci() for m in pv]


# Sort key for STM-POV PovScore: mate-for-stm > +cp > -cp > mate-against.
# Used to rank top_moves candidates without re-scoring each comparison.
_MATE_RANK = 10**9


def _stm_pov_sort_key(
    score: chess.engine.PovScore | None, stm: chess.Color,
) -> int | None:
    """STM-POV ranking value (higher = better for the side to move), or
    None for a scoreless candidate (caller sorts those to the bottom).
    STM POV means the caller sorts descending for either side."""
    if score is None:
        return None
    s = score.pov(stm)
    mate = s.mate()
    if mate is not None:
        return (_MATE_RANK - abs(mate)) if mate > 0 else (-_MATE_RANK + abs(mate))
    cp = s.score(mate_score=None)
    return cp if cp is not None else 0


class _SearchError(RuntimeError):
    """Internal error from _run_one_search carrying a structured kind
    (engine_spawn_failed or engine_terminated). Callers catch, convert
    to the tool's error envelope. Local-only (not exported)."""
    def __init__(self, kind: str, detail: str) -> None:
        super().__init__(detail)
        self.kind = kind
        self.detail = detail


# Key into SearchCache: the position (EPD) plus the root-move restriction. A
# free search and a candidate-restricted one on the same position are
# different searches (different `searchmoves`), so root_moves is part of it.
_SearchKey = tuple[str, frozenset]


class SearchCache:
    """Cache of completed engine searches, shared across the engine-backed
    tools. A position+restriction searched once is reused if the cached
    depth >= the request; the coordinator keeps it across turns on the same
    position and engine, and clears it otherwise. Refutations are per turn.

    A cache hit spawns no engine; it republishes the result's final info.
    Cancelled searches are never cached: a partial result must not satisfy
    a later request."""

    def __init__(self, live_root_provider: BoardProvider | None = None) -> None:
        # The live game's position, None otherwise: its searches of every
        # move may settle the pick (see _SettleWatch).
        self._live_root = live_root_provider
        self._entries: dict[_SearchKey, tuple[int, chess.engine.InfoDict]] = {}
        # MultiPV searches: the search key plus the line count -> ranked lines.
        self._lines: dict[tuple[_SearchKey, int], tuple[int, list[chess.engine.InfoDict]]] = {}
        # epd -> uci -> the refuted move's search (see refute).
        self._refuted: dict[str, dict[str, chess.engine.InfoDict]] = {}
        # (epd, uci) -> the depth a search refuted the move at (none: the PGN)
        self._refuted_at: dict[tuple[str, str], int] = {}
        # epd -> the lines of the search that settled the pick there.
        self._settled: dict[str, list[chess.engine.InfoDict]] = {}
        # One-line search keys two same-depth searches disagreed on.
        self._unstable: set[_SearchKey] = set()
        # the running final check's watch, which answer_now settles (tool
        # calls run one at a time); epds settled that way
        self._forceable: _SettleWatch | None = None
        self._forced: set[str] = set()
        # epd -> why a search there found the position tricky; epds a calm
        # stop settled (cleared at turn start, like forced ones)
        self._tricky: dict[str, str] = {}
        self._calm: set[str] = set()
        # how the last final check ended early or ran full (see take_check)
        self._check: str | None = None

    def clear(self) -> None:
        self._entries = {}
        self._lines = {}
        self.clear_refuted()
        self._settled = {}
        self._tricky = {}
        self._calm = set()
        self._unstable = set()
        self._forced = set()

    def answer_now(self) -> bool:
        """Settles the running final check on its best lines so far: False
        when none runs or it is not deep enough yet (see _SettleWatch.force)."""
        watch = self._forceable
        return watch is not None and (watch.forced or watch.force())

    def forced(self, board: chess.Board) -> bool:
        """`board`'s settle came from answer_now, not the engine."""
        return board.epd() in self._forced and self.is_live_root(board)

    def clear_forced(self) -> None:
        """Turn start: a user-stopped or calm check is not the answer for a
        new turn."""
        for epd in self._forced | self._calm:
            self._settled.pop(epd, None)
        self._forced = set()
        self._calm = set()

    def calm(self, board: chess.Board) -> bool:
        """`board`'s settle came from a calm stop (see CALM_DEPTHS)."""
        return board.epd() in self._calm and self.is_live_root(board)

    def drop_calm(self, board: chess.Board) -> None:
        """Forgets `board`'s calm settle."""
        if board.epd() in self._calm:
            self._calm.discard(board.epd())
            self._settled.pop(board.epd(), None)

    def settled(self, board: chess.Board) -> chess.engine.InfoDict | None:
        """The settled pick's line at `board`, if a search settled one."""
        lines = self.settled_lines(board)
        return lines[0] if lines else None

    def settled_lines(self, board: chess.Board) -> list[chess.engine.InfoDict] | None:
        return self._settled.get(board.epd()) if self.is_live_root(board) else None

    def tricky(self, board: chess.Board) -> str | None:
        """Why a search at `board` found it tricky, if one did."""
        return self._tricky.get(board.epd()) if self.is_live_root(board) else None

    def take_check(self) -> str | None:
        """Why the final check since the last call stopped where it did."""
        check, self._check = self._check, None
        return check

    def live(self) -> bool:
        """A live game's position is under analysis."""
        return self._live_root is not None and self._live_root() is not None

    def is_live_root(self, board: chess.Board) -> bool:
        root = self._live_root() if self._live_root is not None else None
        return root is not None and root.epd() == board.epd()

    def _settle_watch(
        self, board: chess.Board, multipv: int, depth: int,
        settings_provider: SettingsProvider | None,
        known: chess.engine.InfoDict | None, calm_from: int | None = None,
    ) -> _SettleWatch | None:
        """A watch for a search of every move from the live position; with
        `known`, one against that move's own deeper search (see _SettleWatch)."""
        if multipv < _MIN_LINES or not self.is_live_root(board):
            return None
        if known is not None:
            return _SettleWatch(board, _settle_floor(depth, settings_provider), known)
        return _SettleWatch(
            board, _settle_floor(_max_depth(settings_provider), settings_provider),
            calm_from=calm_from, tricky=self._tricky.get(board.epd()), calm_below=depth,
        )

    def known(
        self, board: chess.Board, move: chess.Move, depth: int, *, stable: bool = True,
    ) -> chess.engine.InfoDict | None:
        """A search of `move` alone at least `depth` deep, if one ran; with
        `stable`, not one a same-depth search disagreed with."""
        key = self._key(board, [move])
        cached = self._entries.get(key)
        if cached is None or cached[0] < depth or (stable and key in self._unstable):
            return None
        return cached[1]

    def unstable(self, board: chess.Board, move: chess.Move) -> bool:
        return self._key(board, [move]) in self._unstable

    def _store_entry(
        self, board: chess.Board, key: _SearchKey, depth: int, info: chess.engine.InfoDict,
    ) -> None:
        """Keep `info` when deeper than the cached search; at the same depth,
        a clearly different score marks the key unstable (see
        UNSTABLE_EXTRA_DEPTH)."""
        cached = self._entries.get(key)
        if cached is None or depth > cached[0]:
            self._entries[key] = (depth, info)
            self._unstable.discard(key)
        elif depth == cached[0] and _disagree(cached[1], info, board.turn):
            log.info("unstable search: two at depth %d disagree, key=%s", depth, key)
            self._unstable.add(key)

    def refute(
        self, board: chess.Board, move: chess.Move, info: chess.engine.InfoDict,
        depth: int | None = None,
    ) -> None:
        """Searches from `board` leave `move` out from now on; one of `move`
        alone returns `info`. `depth`: the check's, which a deeper one
        re-checks (see recheck); None holds at any depth."""
        self._refuted.setdefault(board.epd(), {})[move.uci()] = info
        if depth:
            self._refuted_at[(board.epd(), move.uci())] = depth
        else:
            self._refuted_at.pop((board.epd(), move.uci()), None)

    def refuted_depth(self, board: chess.Board, move: chess.Move) -> int | None:
        """The depth a search refuted `move` at; None: not refuted, or by
        the PGN."""
        return self._refuted_at.get((board.epd(), move.uci()))

    def refuted(self, board: chess.Board, move: chess.Move) -> chess.engine.InfoDict | None:
        return self._refuted.get(board.epd(), {}).get(move.uci())

    def recheck(self, board: chess.Board, move: chess.Move, depth: int) -> None:
        """Drops `move`'s refutation when a search shallower than `depth`
        found it: a deeper check judges it again."""
        at = self._refuted_at.get((board.epd(), move.uci()))
        if at is None or depth <= at:
            return
        log.info("refutation of %s at depth %d: re-checked at %d", board.san(move), at, depth)
        self._refuted.get(board.epd(), {}).pop(move.uci(), None)
        self._refuted_at.pop((board.epd(), move.uci()), None)

    def _split_refuted(
        self, board: chess.Board, root_moves: list[chess.Move] | None,
    ) -> tuple[list[chess.Move] | None, list[chess.engine.InfoDict]]:
        """(root_moves less the refuted ones, the refuted searches asked for
        by name). No root_moves means every legal move."""
        refuted = self._refuted.get(board.epd())
        if not refuted:
            return root_moves, []
        kept = [m for m in root_moves or board.legal_moves if m.uci() not in refuted]
        named = [refuted[m.uci()] for m in root_moves or () if m.uci() in refuted]
        return kept, named

    def _unrefuted_lines(self, board: chess.Board, multipv: int, requested: int) -> bool:
        """A cached search of every move, as deep, holds no move refuted
        since: the same answer as one leaving those moves out."""
        cached = self._lines.get((self._key(board, None), multipv))
        if cached is None or cached[0] < requested:
            return False
        refuted = self._refuted.get(board.epd(), {})
        return not any(i.get(_PV_KEY) and i[_PV_KEY][0].uci() in refuted for i in cached[1])

    def clear_refuted(self) -> None:
        self._refuted = {}
        self._refuted_at = {}

    def _keep_lines(
        self, board: chess.Board, root_moves: list[chess.Move] | None,
        lines: list[chess.engine.InfoDict],
    ) -> None:
        """A MultiPV search's lines, also kept as the one-line searches they
        answer: its best line for the same search, each line for its move alone."""
        best = next((i for i in lines if i.get(_PV_KEY)), None)
        if best is None:
            return
        keyed = [(self._key(board, root_moves), best)]
        keyed += [
            (self._key(board, [i[_PV_KEY][0]]), {k: v for k, v in i.items() if k != _MULTIPV_KEY})
            for i in lines if i.get(_PV_KEY)
        ]
        for key, info in keyed:
            self._store_entry(board, key, info.get(_DEPTH_KEY) or 0, info)

    @staticmethod
    def _key(board: chess.Board, root_moves: list[chess.Move] | None) -> _SearchKey:
        # epd(), not fen(): drops the halfmove/fullmove counters so the same
        # board with different clocks shares a key. Matches the dedup
        # normalizer (_canonical_fen) -- these searches are position- not
        # history-dependent.
        roots = frozenset(m.uci() for m in root_moves) if root_moves else frozenset()
        return (board.epd(), roots)

    async def get_or_search(
        self,
        engine_launcher: EngineLauncher,
        board: chess.Board,
        limit: chess.engine.Limit,
        *,
        bus: EventBus,
        game_id: str,
        cancel_token: CancelToken,
        root_moves: list[chess.Move] | None = None,
        settings_provider: SettingsProvider | None = None,
        watch: _TrailWatch | None = None,
    ) -> tuple[chess.engine.InfoDict, bool]:
        """Reuse a cached result when one this turn reached at least the
        requested depth; otherwise run the search and cache it if deeper than
        what's stored. Same return shape as _run_one_search. A reuse hit
        reports (info, cancelled=False). A search `watch` stopped answers
        the requested depth: cached as that deep (its info keeps the depth
        it reached)."""
        root_moves, named = self._split_refuted(board, root_moves)
        if named and not root_moves:
            return named[0], False
        key = self._key(board, root_moves)
        cached = self._entries.get(key)
        if key in self._unstable and cached is not None and cached[0] >= (limit.depth or 0):
            # disagreeing searches at this depth: settle it deeper
            deeper = min(cached[0] + UNSTABLE_EXTRA_DEPTH, _max_depth(settings_provider))
            if deeper > cached[0]:
                log.info("unstable search: depth %d -> %d, key=%s", cached[0], deeper, key)
                limit = chess.engine.Limit(depth=deeper)
        info, cancelled = await self._get_or_run(
            self._entries, key, limit,
            lambda lim: _run_one_search(
                engine_launcher, board, lim,
                bus=bus, game_id=game_id, cancel_token=cancel_token,
                root_moves=root_moves, settings_provider=settings_provider,
                watch=watch,
            ),
            lambda info: [info],
            board=board, bus=bus, game_id=game_id, settings_provider=settings_provider,
            store_entry=self._store_entry,
        )
        if not cancelled and watch is not None and watch.info is not None:
            self._store_entry(board, key, limit.depth or 0, info)
        return info, cancelled

    async def get_or_search_lines(
        self,
        engine_launcher: EngineLauncher,
        board: chess.Board,
        limit: chess.engine.Limit,
        multipv: int,
        *,
        bus: EventBus,
        game_id: str,
        cancel_token: CancelToken,
        root_moves: list[chess.Move] | None = None,
        settings_provider: SettingsProvider | None = None,
        known: chess.engine.InfoDict | None = None,
        forceable: bool = False,
        calm_from: int | None = None,
    ) -> tuple[list[chess.engine.InfoDict], bool]:
        """get_or_search for a `multipv`-line search; returns the ranked
        lines, best first (see _run_lines_search). Refuted moves asked for
        by name come last. `known`: a deeper search of one move alone; the
        search stops once that move is clearly ahead of every other.
        `forceable`: the final check, which answer_now may settle.
        `calm_from`: the depth from which it may stop calm (see CALM_DEPTHS)."""
        whole = root_moves is None
        calm_depth = (self.settled(board) or {}).get(_DEPTH_KEY) or 0
        if self.calm(board) and (limit.depth or 0) > calm_depth:
            # asked deeper than the calm stop went
            self.drop_calm(board)
        settled = self.settled_lines(board) if whole else None
        if settled is not None:
            await _replay(settled, board=board, bus=bus, game_id=game_id,
                          settings_provider=settings_provider)
            return settled, False
        root_moves, named = self._split_refuted(board, root_moves)
        if named and not root_moves:
            return named, False
        if whole and self._unrefuted_lines(board, multipv, limit.depth or 0):
            root_moves = None
        key = (self._key(board, root_moves), multipv)
        if calm_from is not None:
            # a calm stop goes past every search from here, and short of the limit
            calm_from = max(calm_from, self.deepest(board) + 1)
            if calm_from >= (limit.depth or 0):
                calm_from = None
        watch = (
            self._settle_watch(
                board, multipv, limit.depth or 0, settings_provider, known, calm_from,
            )
            if whole else None
        )
        if forceable and watch is not None and known is None:
            floor = _verification_floor(limit.depth or 0, settings_provider)
            watch.arm(floor, self._shippable(key))
            self._forceable = watch
        try:
            lines, cancelled = await self._get_or_run(
                self._lines, key, limit,
                lambda lim: _run_lines_search(
                    engine_launcher, board, lim, multipv,
                    bus=bus, game_id=game_id, cancel_token=cancel_token,
                    root_moves=root_moves, settings_provider=settings_provider,
                    watch=watch,
                ),
                lambda lines: lines,
                board=board, bus=bus, game_id=game_id, settings_provider=settings_provider,
            )
        finally:
            if self._forceable is watch:
                self._forceable = None
            if watch is not None and watch.tricky is not None:
                self._tricky[board.epd()] = watch.tricky
        if forceable and watch is not None and not cancelled:
            self._check = _check_text(board, watch)
        if not cancelled:
            self._keep_lines(board, root_moves, lines)
            if watch is not None and watch.lines is not None:
                log.info(
                    "%s %s",
                    "stopped on" if watch.forced else "calm on" if watch.calm else "settled",
                    board.san(_best_move(watch.lines[0])),
                )
                self._settled[board.epd()] = watch.lines
                if watch.forced:
                    self._forced.add(board.epd())
                elif watch.calm:
                    self._calm.add(board.epd())
        return lines + named, cancelled

    def deepest(self, board: chess.Board) -> int:
        """The depth of the deepest search from `board`, any lines or moves."""
        epd = board.epd()
        depths = [d for (k, _), (d, _) in self._lines.items() if k[0] == epd]
        depths += [d for k, (d, _) in self._entries.items() if k[0] == epd]
        return max(depths, default=0)

    def _shippable(self, key) -> tuple[int, list[chess.engine.InfoDict]] | None:
        """`key`'s cached lines as (depth, lines with a pv), if any."""
        cached = self._lines.get(key)
        lines = [i for i in cached[1] if i.get(_PV_KEY)] if cached else []
        return (cached[0], lines) if lines else None

    @staticmethod
    async def _get_or_run(
        store: dict, key, limit: chess.engine.Limit,
        run: Callable[[chess.engine.Limit], Awaitable[tuple[Any, bool]]],
        infos: Callable[[Any], list[chess.engine.InfoDict]],
        *, board: chess.Board, bus: EventBus, game_id: str,
        settings_provider: SettingsProvider | None,
        store_entry: Callable[[chess.Board, Any, int, Any], None] | None = None,
    ) -> tuple[Any, bool]:
        """Shared hit/miss: `run(limit)` searches; `infos(result)` lists its
        InfoDicts, best line first, whose depth is the result's.
        `store_entry` keeps the result instead of the deeper-wins rule."""
        requested = limit.depth or 0
        cached = store.get(key)
        if cached is not None and cached[0] >= requested:
            log.info("search cache hit: depth %d >= %d, key=%s", cached[0], requested, key)
            await _replay(infos(cached[1]), board=board, bus=bus, game_id=game_id,
                          settings_provider=settings_provider)
            return cached[1], False
        result, cancelled = await run(limit)
        if not cancelled:
            reached = infos(result)[0].get(_DEPTH_KEY) or 0
            if store_entry is not None:
                store_entry(board, key, reached, result)
            elif cached is None or reached > cached[0]:
                store[key] = (reached, result)
        return result, cancelled


async def _replay(
    infos: list[chess.engine.InfoDict], *, board: chess.Board, bus: EventBus,
    game_id: str, settings_provider: SettingsProvider | None,
) -> None:
    """Show a reused result like a live search's final chunk, so the arrow
    and Search Lines follow the move now under consideration."""
    pov = _search_pov(settings_provider, board)
    for info in infos:
        if is_interesting_info(info):
            payload = serialize_info(info, board=board, pov=pov)
            await publish_engine_info(payload, bus=bus, game_id=game_id)


def _verification_floor(depth: int, settings_provider: SettingsProvider | None) -> int:
    """The verification depth, capped at `depth`."""
    return min(_verification_depth(settings_provider), depth)


def _settle_floor(depth: int, settings_provider: SettingsProvider | None) -> int:
    """The shallowest depth a search toward `depth` may settle at: never
    below the verification depth, so a low depth must not settle early."""
    return max(depth - SETTLE_DEPTH_MARGIN, _verification_floor(depth, settings_provider))


def _asked_depth(raw) -> int:
    """A model-supplied depth as an int, 0 when absent or not a number."""
    try:
        return int(raw) if raw is not None else 0
    except (TypeError, ValueError):
        return 0


def _check_text(board: chess.Board, watch: _SettleWatch) -> str | None:
    if watch.calm and watch.lines:
        return _CALM_CHECK.format(
            san=board.san(_best_move(watch.lines[0])), since=watch.calm_since,
            depth=watch.lines[0].get(_DEPTH_KEY),
        )
    if watch.tricky is not None and not watch.forced:
        return _TRICKY_CHECK.format(why=watch.tricky)
    return None


class _SettleWatch:
    """Asked after each info of a search of every move: True once one move
    is clearly best (see SETTLE_GAP), which stops the search. `lines` then
    holds the lines as they stood. With `known` (a deeper search of one move
    alone), True once the best other line trails it by SETTLE_GAP; `lines`
    are then that move's line and the best other. With `calm_from`, also
    True once calm there, short of `calm_below` (see CALM_DEPTHS); `tricky`:
    why the position is already known tricky, which rules out a calm
    stop."""

    def __init__(
        self, board: chess.Board, min_depth: int,
        known: chess.engine.InfoDict | None = None,
        calm_from: int | None = None, tricky: str | None = None, calm_below: int = 0,
    ) -> None:
        self._board = board
        self._min_depth = min_depth
        self._known = known
        self._calm_from = calm_from
        self._calm_below = calm_below
        self.tricky = tricky
        self.calm = False
        self.calm_since = 0
        self._depth = 0
        self._bests: list[chess.Move | None] = []
        # (depth, best move, its lead) at every depth, ahead or not; the highs
        # of the lead and of the best line's chances from MIN_DEPTH on
        self._leads: list[tuple[int, chess.Move, float]] = []
        self._highs: tuple[float, float] | None = None
        # the biggest change of best line: the old lead plus the new
        self._flip = 0.0
        # rank -> its last exact line (bounds and pv-less infos skipped)
        self._ranks: dict[int, chess.engine.InfoDict] = {}
        self.lines: list[chess.engine.InfoDict] | None = None
        # answer_now (see arm / force): (depth, lines) at the last depth every
        # line reached exactly, the search's stop() while it runs
        self._force_floor: int | None = None
        self._cached: tuple[int, list[chess.engine.InfoDict]] | None = None
        self._complete: tuple[int, list[chess.engine.InfoDict]] | None = None
        self.halt: Callable[[], None] | None = None
        self.forced = False

    def arm(self, floor: int, cached: tuple[int, list[chess.engine.InfoDict]] | None) -> None:
        """Lets force settle this search once `floor` deep; `cached`: the
        lines the cache holds for it, (depth, lines)."""
        self._force_floor, self._cached = floor, cached

    def force(self) -> bool:
        """Settles on the deeper of the last complete depth and the cached
        lines -- never shallower than known lines. False when not armed,
        not running, already settled, or not `floor` deep yet."""
        pick = max((c for c in (self._complete, self._cached) if c),
                   key=lambda c: c[0], default=None)
        if (self._force_floor is None or self.halt is None or self.lines is not None
                or pick is None or pick[0] < self._force_floor):
            return False
        try:
            self.halt()
        except chess.engine.EngineError:
            return False
        self.lines, self.forced = pick[1], True
        log.info("settle watch: stopped by the user at depth %d", pick[0])
        return True

    def _watch_swing(
        self, depth: int, best: chess.Move, gap: float, lead: chess.engine.InfoDict,
    ) -> None:
        """Marks the position tricky, for good (see CALM_SWING)."""
        last = self._leads[-1] if self._leads else None
        self._leads.append((depth, best, gap))
        if self.tricky is not None:
            return
        turn = self._board.turn
        if _mate_sign(lead[_SCORE_KEY], turn) < 0:
            self.tricky = f"the best line gets mated at depth {depth}"
        elif depth >= MIN_DEPTH:
            chances = _winning_chances(lead[_SCORE_KEY], turn)
            high_gap, high_chances = self._highs or (gap, chances)
            self._highs = high_gap, high_chances = max(high_gap, gap), max(high_chances, chances)
            if last is not None and last[0] >= MIN_DEPTH and last[1] != best:
                self._flip = max(self._flip, last[2] + gap)
            if high_chances - chances >= CALM_SWING:
                self.tricky = (
                    f"the best line's eval fell by {high_chances - chances:.2f} at depth {depth}"
                )
            elif gap < SETTLE_GAP:
                # a clear lead that drifts is no swing (the clear settle's)
                swing = max(high_gap - gap, self._flip)
                if swing >= CALM_SWING:
                    self.tricky = f"the lead swung by {swing:.2f} at depth {depth}"
        if self.tricky is not None:
            log.info("settle watch: tricky, %s", self.tricky)

    def _calm(self, depth: int, best: chess.Move) -> bool:
        """`best` led the last CALM_DEPTHS depths, `calm_from` deep and short
        of the limit, its lead under CALM_LEAD throughout, and the position
        is not tricky; a sacrifice never stops calm."""
        recent = self._leads[-CALM_DEPTHS:]
        if (self._calm_from is None or self.tricky is not None or depth < self._calm_from
                or depth >= self._calm_below or any(g >= CALM_LEAD for _, _, g in recent)
                or _is_sacrifice(self._board, best)
                or len(recent) < CALM_DEPTHS or any(m != best for _, m, _ in recent)):
            return False
        log.info(
            "settle watch: calm stop at depth %d, %s best for %d depths",
            depth, self._board.san(best), len(recent),
        )
        self.calm = True
        self.calm_since = recent[0][0]
        return True

    def __call__(self, info: chess.engine.InfoDict) -> bool:
        if self.lines is not None:
            # settled (forced between infos): stop
            return True
        if (not info.get(_PV_KEY) or not info.get(_SCORE_KEY) or not info.get(_DEPTH_KEY)
                or info.get("lowerbound") or info.get("upperbound")):
            return False
        self._ranks[info.get(_MULTIPV_KEY, 1)] = dict(info)
        lines = [self._ranks[k] for k in sorted(self._ranks)]
        if len(lines) < _MIN_LINES:
            return False
        # a depth counts once every line has reached it
        depth = lines[0].get(_DEPTH_KEY) or 0
        if depth <= self._depth or any(i.get(_DEPTH_KEY) != depth for i in lines):
            return False
        self._depth = depth
        turn = self._board.turn
        if self._known is None:
            self._complete = (depth, lines)
            lead, rival = lines[0], lines[1]
        else:
            moved = _best_move(self._known)
            lead = self._known
            rival = next((i for i in lines if i[_PV_KEY][0] != moved), None)
            if rival is None:
                return False
            own = next((i for i in lines if i[_PV_KEY][0] == moved), None)
            if own is not None and _disagree(own, self._known, turn):
                # this search's own line for the move doubts the known score
                lead = own
        best = lead[_PV_KEY][0]
        gap = _winning_chances(lead[_SCORE_KEY], turn) - _winning_chances(rival[_SCORE_KEY], turn)
        log.info(
            "settle watch: depth %d %s %.2f ahead of %s (%s %s)", depth, self._board.san(best),
            gap, self._board.san(rival[_PV_KEY][0]), _mover_cp(lead[_SCORE_KEY], turn),
            _mover_cp(rival[_SCORE_KEY], turn),
        )
        if self._known is None:
            self._watch_swing(depth, best, gap, lead)
            if self._calm(depth, best):
                self.lines = lines
                return True
        # the lead counts at a depth only while it is clearly ahead there
        self._bests.append(best if gap >= SETTLE_GAP else None)
        recent = self._bests[-SETTLE_STABLE:]
        if (depth < self._min_depth or len(recent) < SETTLE_STABLE
                or any(m != best for m in recent)):
            return False
        log.info(
            "settle watch: stop at depth %d, %s best for %d depths, %.2f ahead",
            depth, self._board.san(best), len(recent), gap,
        )
        self.lines = lines if self._known is None else [
            {**lead, _MULTIPV_KEY: 1}, {**rival, _MULTIPV_KEY: 2},
        ]
        return True


class _TrailWatch:
    """Asked after each info of a search of one move alone: True once the
    move has trailed `best` (the best other line, from another search) by
    more than RECOMMEND_MARGIN_CP (_is_dominated: it is swapped or rejected
    either way) at its last SETTLE_STABLE depths from `min_depth`, which
    stops the search; `info` then holds the move's line. A depth's latest
    exact info stands for it."""

    def __init__(self, board: chess.Board, best: chess.engine.InfoDict, min_depth: int) -> None:
        self._board = board
        self._best = best
        self._min_depth = min_depth
        self._depths: list[int] = []
        self._trailing: list[bool] = []
        self.info: chess.engine.InfoDict | None = None

    def __call__(self, info: chess.engine.InfoDict) -> bool:
        if (not info.get(_PV_KEY) or not info.get(_SCORE_KEY) or not info.get(_DEPTH_KEY)
                or info.get("lowerbound") or info.get("upperbound")):
            return False
        depth = info[_DEPTH_KEY]
        turn = self._board.turn
        trailing = _is_dominated(info[_PV_KEY][0], self._best, info, turn, RECOMMEND_MARGIN_CP)
        if self._depths and depth == self._depths[-1]:
            self._trailing[-1] = trailing
        elif not self._depths or depth > self._depths[-1]:
            self._depths.append(depth)
            self._trailing.append(trailing)
        else:
            return False
        last = dict(info)
        recent = self._trailing[-SETTLE_STABLE:]
        if depth < self._min_depth or len(recent) < SETTLE_STABLE or not all(recent):
            return False
        log.info(
            "trail watch: stop at depth %d, %s %s trails %s %s",
            depth, self._board.san(last[_PV_KEY][0]), _pov_text(last, turn),
            self._board.san(self._best[_PV_KEY][0]), _pov_text(self._best, turn),
        )
        self.info = last
        return True


def _trail_watch(
    cache: SearchCache, board: chess.Board, move: chess.Move, best: dict,
    limit: chess.engine.Limit, settings_provider: SettingsProvider | None,
) -> _TrailWatch | None:
    """A watch for the full-depth check's search of `move` alone in the live
    game; none for a sacrifice (its point shows late) or a move whose
    searches disagreed (too shallow to judge)."""
    depth = limit.depth or 0
    if (
        depth < _max_depth(settings_provider) or not cache.is_live_root(board)
        or _is_sacrifice(board, move) or cache.unstable(board, move)
    ):
        return None
    alone = cache.known(board, move, 0, stable=False)
    floor = _settle_floor(depth, settings_provider)
    if alone is not None:
        # never shallower than the search that vouched for the move
        floor = max(floor, (alone.get(_DEPTH_KEY) or 0) + 1)
    return _TrailWatch(board, best, floor)


async def _run_one_search(
    engine_launcher: EngineLauncher,
    board: chess.Board,
    limit: chess.engine.Limit,
    *,
    bus: EventBus,
    game_id: str,
    cancel_token: CancelToken,
    root_moves: list[chess.Move] | None = None,
    settings_provider: SettingsProvider | None = None,
    watch: _TrailWatch | None = None,
) -> tuple[chess.engine.InfoDict, bool]:
    """One best-line search: (last_info, cancelled). See _run_search; a
    firing `watch` stops it and its line is returned."""
    last_info, _lines, cancelled = await _run_search(
        engine_launcher, board, limit,
        bus=bus, game_id=game_id, cancel_token=cancel_token,
        root_moves=root_moves, settings_provider=settings_provider,
        watch=watch,
    )
    if watch is not None and watch.info is not None:
        last_info = watch.info
    return last_info, cancelled


async def _run_lines_search(
    engine_launcher: EngineLauncher,
    board: chess.Board,
    limit: chess.engine.Limit,
    multipv: int,
    *,
    bus: EventBus,
    game_id: str,
    cancel_token: CancelToken,
    root_moves: list[chess.Move] | None = None,
    settings_provider: SettingsProvider | None = None,
    watch: Callable[[chess.engine.InfoDict], bool] | None = None,
) -> tuple[list[chess.engine.InfoDict], bool]:
    """One `multipv`-line search: (ranked lines, cancelled). Each line is
    python-chess's per-rank aggregate, best first; a firing `watch` stops
    the search and its lines are returned. See _run_search."""
    _last_info, lines, cancelled = await _run_search(
        engine_launcher, board, limit,
        bus=bus, game_id=game_id, cancel_token=cancel_token,
        root_moves=root_moves, multipv=multipv, settings_provider=settings_provider,
        watch=watch,
    )
    if watch is not None and watch.lines is not None:
        lines = watch.lines
    if not cancelled:
        log.info("lines search: %s", "; ".join(
            _line_text(board, i, rank) for rank, i in enumerate(lines, 1)
        ))
    return lines, cancelled


def _line_text(board: chess.Board, info: dict, rank: int) -> str:
    """One line for the log: rank, depth, mover-POV score, first moves."""
    pv = (info.get(_PV_KEY) or [])[:PLIES_PER_MOVE * 2]
    return (
        f"{rank}. depth {info.get(_DEPTH_KEY)} "
        f"{_pov_text(info, board.turn)} {_numbered_san(board, pv) if pv else '-'}"
    )


async def _run_search(
    engine_launcher: EngineLauncher,
    board: chess.Board,
    limit: chess.engine.Limit,
    *,
    bus: EventBus,
    game_id: str,
    cancel_token: CancelToken,
    root_moves: list[chess.Move] | None = None,
    multipv: int | None = None,
    settings_provider: SettingsProvider | None = None,
    watch: Callable[[chess.engine.InfoDict], bool] | None = None,
) -> tuple[chess.engine.InfoDict, list[chess.engine.InfoDict], bool]:
    """Spawn a throwaway engine, run one search, return (last_info, lines,
    cancelled). Raises _SearchError on spawn/mid-search engine death ->
    error envelope.

    `root_moves`: restricts the engine to these moves at the root (UCI
    `searchmoves`); top_moves uses it to score one candidate without push/pop.
    `multipv`: lines to search; `lines` holds them ranked (one when None).
    `settings_provider`: live settings so the engine inherits Threads/Hash/
    SyzygyPath; None falls back to no overrides (test doubles).

    Emits engine_info but NOT engine_search_start -- the caller clears the
    panel (analyze once; top_moves once for the whole batch)."""
    settings = _settings(settings_provider)
    try:
        # Build inside the try: the launcher (make_analysis_supervisor) can
        # raise NoAnalysisEngine before spawn -- it must come out as a clean
        # _SearchError envelope, not escape the tool uncaught.
        sup = engine_launcher()
        engine, cleanup = await spawn_analysis_engine(sup, settings)
    except Exception as exc:
        log_spawn_failure(exc, "search")
        raise _SearchError("engine_spawn_failed", str(exc)) from exc
    try:
        analysis_kwargs: dict = {"limit": limit}
        if root_moves:
            analysis_kwargs["root_moves"] = root_moves
        # The registry's MultiPV support can be stale (binary swapped since
        # the probe): without the option, search the best line only.
        lines_cap = multipv_cap(engine, multipv) if multipv else 0
        if lines_cap:
            analysis_kwargs["multipv"] = lines_cap
        with await engine.analysis(board, **analysis_kwargs) as analysis:
            # a watch with `halt` (answer_now) may stop the search while it runs
            settle = watch if hasattr(watch, "halt") else None
            if settle is not None:
                settle.halt = analysis.stop
            try:
                last_info, cancelled = await pump_engine_info(
                    analysis,
                    bus=bus,
                    game_id=game_id,
                    board=board,
                    pov=_search_pov(settings_provider, board),
                    cancel_token=cancel_token,
                    stop_when=watch,
                )
            finally:
                if settle is not None:
                    settle.halt = None
            lines = [dict(info) for info in analysis.multipv]
        return last_info, lines, cancelled
    except chess.engine.EngineTerminatedError as exc:
        log.error("search: engine terminated mid-search")
        raise _SearchError("engine_terminated", str(exc)) from exc
    finally:
        # cleanup() is exception-safe by contract; no wrapping needed.
        await cleanup()


def make_analyze_tool(
    engine_launcher: EngineLauncher,
    bus: EventBus,
    game_id_provider: GameIdProvider | None = None,
    settings_provider: SettingsProvider | None = None,
    search_cache: SearchCache | None = None,
    multipv_max_provider: MultipvMaxProvider | None = None,
) -> AnalyzeTool:
    """Build the `analyze` async tool.

    `search_cache`: cross-tool search cache; defaults to a fresh always-miss
    one. `engine_launcher()`: fresh EngineSupervisor per call (resolution
    lives in app.py). `bus`: HVE's engine_info bus -- publishing there lights
    up the PV window and board arrow during a tool-call search.
    `game_id_provider()`: live game id (fallback id when None, so events still
    mux). `settings_provider()`: settings for Threads/Hash/SyzygyPath; None ok
    (tests). `multipv_max_provider()`: with the Lines setting, caps the
    optional `lines` arg (see analyze_tool_spec)."""
    cache = search_cache or SearchCache()

    async def analyze(input_: dict, *, cancel_token: CancelToken) -> dict:
        board, err = _parse_fen_arg(input_)
        if err is not None:
            return err

        limit, limits_used = _depth_limit(
            input_, SEARCH_DEPTH, _max_depth(settings_provider), live=cache.live(),
        )

        game_id = (game_id_provider() if game_id_provider else None) or _ANALYZE_GAME_ID_FALLBACK
        await _publish_search_start(bus, game_id)

        lines_wanted = _requested_lines(
            input_, analyze_lines_cap(settings_provider, multipv_max_provider),
        )
        search_kw = dict(
            bus=bus, game_id=game_id, cancel_token=cancel_token,
            settings_provider=settings_provider,
        )
        lines: list[chess.engine.InfoDict] = []
        try:
            if lines_wanted:
                lines, cancelled = await cache.get_or_search_lines(
                    engine_launcher, board, limit, lines_wanted, **search_kw,
                )
                best_info = lines[0]
            else:
                best_info, cancelled = await cache.get_or_search(
                    engine_launcher, board, limit, **search_kw,
                )
        except _SearchError as err:
            return tool_error(err.kind, err.detail)

        out: dict = {_LIMITS_USED_KEY: limits_used}
        if cancelled:
            out[_CANCELLED_KEY] = True
        out.update(_line_fields(board, best_info))
        if lines:
            out[_LINES_KEY] = [_line_fields(board, info) for info in lines]
        settled = cache.settled(board) if lines else None
        if settled is not None:
            text = _CALM_FIELD if cache.calm(board) else _SETTLED_FIELD
            out[_SETTLED_KEY] = text.format(
                depth=settled.get(_DEPTH_KEY), san=board.san(_best_move(settled)),
            )
        elif lines and (why := cache.tricky(board)) is not None:
            out[_TRICKY_KEY] = _TRICKY_FIELD.format(why=why)
        return out

    return analyze


_PGN_CONTINUATION_RE = re.compile(r"^\s*(?:\d+\s*)?\.{2,3}\s*")


def _strip_move_prefix(raw: str) -> str:
    """Strip whitespace and any PGN-style continuation prefix
    ('...', '23...') so 'Nf6'/'...Nf6'/'23...Nf6' all parse the same.
    The prompt also asks for bare notation; this is defense-in-depth."""
    stripped = raw.strip()
    return _PGN_CONTINUATION_RE.sub("", stripped)


def _parse_move_or_error(
    board: chess.Board, candidate: str, *, name_ambiguous: bool = False,
) -> tuple[chess.Move | None, str | None, str | None]:
    """Core UCI-then-SAN parse of an already prefix-stripped move string.
    Returns (move, None, None) on success, or (None, error_kind, detail).
    Single source of truth for the parse + exception->envelope mapping
    shared by top_moves / validate_move / recommend_move (each wraps the
    kind/detail in its own result shape). `name_ambiguous` (code mode): a
    move that fits more than one piece names the moves it may mean."""
    if not candidate:
        return None, INVALID_INPUT_ERROR, "empty move string"
    for parse in (board.parse_uci, board.parse_san):
        try:
            return parse(candidate), None, None
        except chess.IllegalMoveError as exc:
            return None, _ILLEGAL_MOVE, str(exc)
        except chess.AmbiguousMoveError:
            if name_ambiguous:
                return None, INVALID_MOVE_ERROR, _ambiguous_detail(board, candidate)
        except chess.InvalidMoveError:
            continue
    return None, INVALID_MOVE_ERROR, f"could not parse {candidate!r} as UCI or SAN"


def _ambiguous_detail(board: chess.Board, san: str) -> str:
    """Names the moves an ambiguous SAN may mean ('Nf3': Ndf3, Ngf3)."""
    piece, file, rank, to = chess.SAN_REGEX.match(san).group(1, 2, 3, 4)
    fits = [
        board.san(m) for m in board.legal_moves
        if m.to_square == chess.parse_square(to)
        and board.piece_at(m.from_square).symbol().upper() == (piece or "P")
        and file in (None, chess.FILE_NAMES[chess.square_file(m.from_square)])
        and rank in (None, chess.RANK_NAMES[chess.square_rank(m.from_square)])
    ]
    return f"{san!r} fits more than one piece: pass one of {', '.join(fits)}"


# SAN leading-letter -> piece type, for naming the piece an illegal move
# meant. A bare-square/file token (no letter) means a pawn.
_SAN_PIECE_LETTERS = {
    "N": chess.KNIGHT, "B": chess.BISHOP, "R": chess.ROOK,
    "Q": chess.QUEEN, "K": chess.KING,
}


def _intended_piece_type(board: chess.Board, raw: str) -> int | None:
    """The piece type an illegal move string meant to move, or None when
    it can't be inferred. SAN names it by leading letter (default pawn);
    UCI names it by the piece standing on the from-square."""
    raw = raw.strip()
    if not raw:
        return None
    head = raw[0]
    if head in _SAN_PIECE_LETTERS:
        return _SAN_PIECE_LETTERS[head]
    if head in "abcdefgh":  # SAN pawn move ('d7', 'exd7')
        return chess.PAWN
    try:  # UCI: read the piece on the from-square
        from_sq = chess.parse_square(raw[:2].lower())
    except ValueError:
        return None
    piece = board.piece_at(from_sq)
    return piece.piece_type if piece is not None else None


def _legal_moves_for_piece(board: chess.Board, piece_type: int) -> list[str]:
    """SANs of every legal move by `piece_type` for the side to move, in
    python-chess move order. Empty when that piece has no legal move."""
    return [
        board.san(m) for m in board.legal_moves
        if (p := board.piece_at(m.from_square)) is not None
        and p.piece_type == piece_type
    ]


_LEGAL_MOVES_KEY = "legal_moves"


def _move_error(board: chess.Board, raw: str, kind: str, detail: str) -> dict:
    """A move parse failure; an illegal move also hands back the legal moves
    for the piece the model meant, so it picks a real one instead of guessing."""
    err = tool_error(kind, detail)
    if kind == _ILLEGAL_MOVE:
        piece_type = _intended_piece_type(board, _strip_move_prefix(raw))
        if piece_type is not None:
            err[_LEGAL_MOVES_KEY] = _legal_moves_for_piece(board, piece_type)
    return err


def _parse_candidate_move(
    board: chess.Board, raw: str, *, name_ambiguous: bool = False,
) -> tuple[chess.Move | None, dict | None]:
    """Try UCI then SAN. Returns (move, None) on success, (None, error_entry)
    on failure. Error entry carries `move_input` so the model can match
    it back to the input list."""
    move, kind, detail = _parse_move_or_error(
        board, _strip_move_prefix(raw), name_ambiguous=name_ambiguous,
    )
    if move is not None:
        return move, None
    return None, {_MOVE_INPUT_KEY: raw, **tool_error(kind, detail)}


def parse_move_canonical(board: chess.Board, raw: str) -> chess.Move | None:
    """Canonical Move for a UCI/SAN string, or None on failure. Shares the
    same prefix-strip + UCI-then-SAN parse as the move-taking tools, so
    every caller (tools + the ai_analysis gate/dedup) agrees on the UCI a
    given string maps to."""
    move, _kind, _detail = _parse_move_or_error(board, _strip_move_prefix(raw))
    return move


def parse_move_reporting(
    board: chess.Board, raw: str, *, name_ambiguous: bool = False,
) -> tuple[chess.Move | None, str | None, str | None]:
    """Like parse_move_canonical but surfaces (kind, detail) on failure, so a
    caller can distinguish illegal_move (wrong side to move, blocked) from
    invalid_move (unparseable). Same prefix-strip + parse as every move tool."""
    return _parse_move_or_error(board, _strip_move_prefix(raw), name_ambiguous=name_ambiguous)


async def _publish_search_start(bus: EventBus, game_id: str) -> None:
    """Fresh search: the client clears the engine panel and its arrows."""
    await bus.publish(Event(kind=EVT_ENGINE_SEARCH_START, game_id=game_id, payload={}))


def _candidate_entry(board: chess.Board, move: chess.Move, info: chess.engine.InfoDict) -> dict:
    """top_moves' result for one candidate, plus the private sort key. No
    pv: the model would copy the engine's continuation instead of playing
    its own (engine_info still carries it to the UI)."""
    fields = _eval_fields(board, info)
    fields.pop(_PV_KEY, None)
    return {
        MOVE_UCI_KEY: move.uci(), _MOVE_SAN_KEY: board.san(move),
        **fields,
        _SORT_KEY: _stm_pov_sort_key(info.get(_SCORE_KEY), board.turn),
    }


def make_top_moves_tool(
    engine_launcher: EngineLauncher,
    bus: EventBus,
    board_provider: BoardProvider,
    game_id_provider: GameIdProvider | None = None,
    settings_provider: SettingsProvider | None = None,
    search_cache: SearchCache | None = None,
    multipv_max_provider: MultipvMaxProvider | None = None,
    add_engine_best: bool = False,
    code_mode: Callable[[], bool] | None = None,
) -> AnalyzeTool:
    """Deep-evaluate a model-supplied list of candidate moves. A MultiPV
    engine scores them in one root-restricted search; any candidate it
    leaves out (or every one, without MultiPV) gets its own. Illegal or
    unparseable moves come back as per-entry errors. Publishes one
    `engine_search_start` for the batch, then engine_info events.
    `add_engine_best`: past the live game, the engine's own move joins the
    list, flagged `engine_pick` (a list without it sends the model down
    weaker lines). `search_cache`: see make_analyze_tool. `code_mode` (True
    in a code-mode turn): an ambiguous move names the moves it may mean."""
    cache = search_cache or SearchCache()

    async def top_moves(input_: dict, *, cancel_token: CancelToken) -> dict:
        board = board_provider()
        if board is None:
            return tool_error(NO_LIVE_POSITION_ERROR)
        board = board.copy(stack=False)

        raw_moves = input_.get(_MOVES_KEY)
        if not isinstance(raw_moves, list) or not raw_moves:
            return tool_error(INVALID_INPUT_ERROR, _MOVES_EMPTY)
        truncated = len(raw_moves) > TOP_MOVES_MAX_N
        raw_moves = raw_moves[:TOP_MOVES_MAX_N]

        in_code_mode = code_mode is not None and code_mode()
        parsed: list[chess.Move] = []
        errors: list[dict] = []
        for raw in raw_moves:
            if not isinstance(raw, str):
                errors.append({
                    _MOVE_INPUT_KEY: raw, **tool_error(INVALID_INPUT_ERROR, _MOVE_NOT_STRING),
                })
                continue
            move, err = _parse_candidate_move(board, raw, name_ambiguous=in_code_mode)
            if err is not None:
                errors.append(err)
            else:
                parsed.append(move)

        limit, limits_used = _depth_limit(
            input_, _DEFAULT_TOP_MOVES_DEPTH, _max_depth(settings_provider),
            live=cache.is_live_root(board),
        )
        game_id = (game_id_provider() if game_id_provider else None) or _ANALYZE_GAME_ID_FALLBACK
        await _publish_search_start(bus, game_id)

        stm_is_white = board.turn == chess.WHITE
        search_kw = dict(
            bus=bus, game_id=game_id, cancel_token=cancel_token,
            settings_provider=settings_provider,
        )
        cancelled_any = False
        engine_pick = None
        if add_engine_best and parsed and not cache.is_live_root(board):
            try:
                root_info, cancelled_any = await cache.get_or_search(
                    engine_launcher, board, limit, **search_kw,
                )
            except _SearchError as err:
                return tool_error(err.kind, err.detail)
            engine_pick = _best_move(root_info)
            if engine_pick not in board.legal_moves:
                engine_pick = None
            elif engine_pick not in parsed:
                parsed.append(engine_pick)
        batched: dict[chess.Move, chess.engine.InfoDict] = {}
        n_lines = min(len(parsed), _multipv_max(multipv_max_provider))
        if n_lines >= _MIN_LINES:
            try:
                lines, cancelled_any = await cache.get_or_search_lines(
                    engine_launcher, board, limit, n_lines, root_moves=parsed, **search_kw,
                )
            except _SearchError as err:
                return tool_error(err.kind, err.detail)
            batched = {info[_PV_KEY][0]: info for info in lines if info.get(_PV_KEY)}
        # Kept even when the batch was cancelled, like per-move results.
        entries = [_candidate_entry(board, m, batched[m]) for m in parsed if m in batched]
        fresh_panel = bool(batched)
        for move in [m for m in parsed if m not in batched]:
            if cancelled_any or cancel_token.cancelled:
                cancelled_any = True
                break
            if fresh_panel:
                # Per-move searches after a batch start a fresh panel, so a
                # candidate it left out never shows as its numbered line 1.
                await _publish_search_start(bus, game_id)
                fresh_panel = False
            try:
                info, cancelled = await cache.get_or_search(
                    engine_launcher, board, limit, root_moves=[move], **search_kw,
                )
            except _SearchError as err:
                return tool_error(err.kind, err.detail)
            entries.append(_candidate_entry(board, move, info))
            if cancelled:
                cancelled_any = True
                break

        # Scoreless candidates (no engine score) sort to the bottom in
        # both directions; only the scored ones go through the POV sort.
        scored = [c for c in entries if c[_SORT_KEY] is not None]
        scoreless = [c for c in entries if c[_SORT_KEY] is None]
        scored.sort(key=lambda c: c[_SORT_KEY], reverse=True)
        entries = scored + scoreless
        for c in entries:
            c.pop(_SORT_KEY, None)
            if engine_pick is not None and c[MOVE_UCI_KEY] == engine_pick.uci():
                c[_ENGINE_PICK_KEY] = True

        out: dict = {
            "side_to_move": SIDE_WHITE if stm_is_white else SIDE_BLACK,
            FEN_KEY: board.fen(),
            _LIMITS_USED_KEY: limits_used,
            _CANDIDATES_KEY: entries,
        }
        if errors:
            out[_ERRORS_KEY] = errors
        if truncated:
            out[_TRUNCATED_KEY] = True
        if cancelled_any:
            out[_CANCELLED_KEY] = True
        return out

    return top_moves


def make_piece_at_tool(board_provider: BoardProvider) -> AnalyzeTool:
    """Build the `piece_at` async tool. Reports what occupies a square --
    the model's self-check against hallucinated piece placements. Reads the
    live board (via board_provider) by default, or a supplied `fen` so the
    model can ground a square in any position it is reasoning about."""
    async def piece_at(input_: dict, *, cancel_token: CancelToken) -> dict:
        fen = input_.get(FEN_KEY)
        if fen is not None:
            board, err = _parse_fen_arg(input_)
            if err is not None:
                return err
        else:
            board = board_provider()
            if board is None:
                return tool_error(NO_LIVE_POSITION_ERROR)
        raw = input_.get(_SQUARE_KEY)
        if not isinstance(raw, str) or not raw:
            return tool_error(_INVALID_SQUARE, "square must be a non-empty string")
        try:
            sq = chess.parse_square(raw.lower())
        except ValueError as exc:
            return tool_error(_INVALID_SQUARE, str(exc))
        piece = board.piece_at(sq)
        out: dict = {_SQUARE_KEY: chess.square_name(sq)}
        if piece is None:
            out[_PIECE_KEY] = None
        else:
            out[_PIECE_KEY] = {
                "type": chess.PIECE_NAMES[piece.piece_type],
                "color": SIDE_WHITE if piece.color == chess.WHITE else SIDE_BLACK,
                "symbol": piece.symbol(),
            }
        return out

    return piece_at


def make_material_tool() -> AnalyzeTool:
    """Build the `material` async tool. Pure function of the supplied FEN
    (no live-board fallback, no engine): parses the position and reports
    per-color piece counts keyed by name. Kings are omitted."""
    async def material(input_: dict, *, cancel_token: CancelToken) -> dict:
        board, err = _parse_fen_arg(input_)
        if err is not None:
            return err

        def counts(color: chess.Color) -> dict:
            return {
                chess.PIECE_NAMES[pt]: len(board.pieces(pt, color))
                for pt in _MATERIAL_PIECE_TYPES
            }

        return {SIDE_WHITE: counts(chess.WHITE), SIDE_BLACK: counts(chess.BLACK)}

    return material


def make_tactics_tool() -> AnalyzeTool:
    """Build the `tactics` async tool. Pure function of the supplied FEN
    (no engine): lists every pin (king/queen shield) and fork on the
    board, each entry naming its pieces by color and square."""
    async def tactics(input_: dict, *, cancel_token: CancelToken) -> dict:
        board, err = _parse_fen_arg(input_)
        if err is not None:
            return err
        return {
            "pins": [
                {
                    "pinned": piece_label(board, pin.pinned),
                    _BY_KEY: piece_label(board, pin.attacker),
                    "to": piece_label(board, pin.shield),
                }
                for pin in all_pins(board)
            ],
            "forks": [
                {
                    _BY_KEY: piece_label(board, fork.attacker),
                    "targets": [piece_label(board, sq) for sq in fork.targets],
                }
                for fork in all_forks(board)
            ],
        }

    return tactics


def make_validate_move_tool(board_provider: BoardProvider) -> AnalyzeTool:
    """Build the `validate_move` async tool. Tries UCI first, falls back
    to SAN. Illegal or malformed input returns a structured error so the
    model knows not to use the move it asked about."""
    async def validate_move(input_: dict, *, cancel_token: CancelToken) -> dict:
        board = board_provider()
        if board is None:
            return tool_error(NO_LIVE_POSITION_ERROR)
        raw = input_.get(MOVE_KEY)
        if not isinstance(raw, str) or not raw.strip():
            return tool_error(INVALID_INPUT_ERROR, MOVE_EMPTY_DETAIL)
        move, kind, detail = _parse_move_or_error(board, _strip_move_prefix(raw))
        if move is None:
            return tool_error(kind, detail)
        return {"legal": True, _UCI_KEY: move.uci(), _SAN_KEY: board.san(move)}

    return validate_move


_REPORT_LINE_NAMED = "you may name its moves and the pieces they touch freely."
_REPORT_LINE_CARD = (
    "Report a continuation here before you narrate it in prose -- the "
    "moves go through this tool, not invented in text. The line is "
    "replayed and confirmed legal in sequence; once accepted "
    + _REPORT_LINE_NAMED
    + " Starts from the live position unless you pass `from_fen`."
)


REPORT_LINE_TOOL_SPEC = ToolSpec(
    name=REPORT_LINE_TOOL_NAME,
    description=(
        "Confirm a continuation (sequence of moves) is legal in order, so "
        "you can discuss it in prose. Replays the moves from the live "
        "position (or `from_fen`) and returns the rendered SAN and "
        "resulting FEN, or the ply where it breaks. Report a line before "
        "naming its moves in prose."
    ),
    input_schema=object_schema(
        {
            _MOVES_KEY: string_list_prop(
                "The line's moves in UCI or SAN, in order. Capped at "
                f"{REPORT_LINE_MAX_PLIES} plies."
                + MOVE_NOTATION_CONSTRAINT
            ),
            _FROM_FEN_KEY: string_prop(
                "Position the line starts from, or 'startpos'. Omit to "
                "start from the live position."
            ),
        },
        required=[_MOVES_KEY],
    ),
    card=_REPORT_LINE_CARD,
    script_note="Once accepted, " + _REPORT_LINE_NAMED,
    returns=f"{{{_OK_KEY}: True, {_SAN_KEY}, fens: [str], end_fen, {_TRUNCATED_KEY}?: True}}",
)


def make_report_line_tool(
    board_provider: BoardProvider, code_mode: Callable[[], bool] | None = None,
) -> AnalyzeTool:
    """Build the `report_line` async tool. Pure legality replay (no engine)
    of a model-supplied move sequence from the live board (or `from_fen`),
    validating each move in order. Returns the rendered SAN, per-ply FENs
    (`fens`, including the start), and the final FEN. `code_mode` (True in
    a code-mode turn): a move may carry its move number ('2.Nf3'), and an
    ambiguous one names the moves it may mean."""
    async def report_line(input_: dict, *, cancel_token: CancelToken) -> dict:
        from_fen = input_.get(_FROM_FEN_KEY)
        if from_fen is not None:
            board, err = _parse_fen_arg({FEN_KEY: from_fen})
            if err is not None:
                return err
        else:
            board = board_provider()
            if board is None:
                return tool_error(NO_LIVE_POSITION_ERROR)
        board = board.copy(stack=False)

        raw_moves = input_.get(_MOVES_KEY)
        if not isinstance(raw_moves, list) or not raw_moves:
            return tool_error(INVALID_INPUT_ERROR, _MOVES_EMPTY)
        truncated = len(raw_moves) > REPORT_LINE_MAX_PLIES
        raw_moves = raw_moves[:REPORT_LINE_MAX_PLIES]

        in_code_mode = code_mode is not None and code_mode()
        san_line: list[str] = []
        fens: list[str] = [board.fen()]
        for ply, raw in enumerate(raw_moves):
            if not isinstance(raw, str):
                return {**tool_error(INVALID_INPUT_ERROR, _MOVE_NOT_STRING), _PLY_KEY: ply}
            bare = _strip_move_prefix(_MOVE_NUMBER_PREFIX_RE.sub("", raw) if in_code_mode else raw)
            move, kind, detail = _parse_move_or_error(board, bare, name_ambiguous=in_code_mode)
            if move is None:
                return {**tool_error(kind, detail), _PLY_KEY: ply, _MOVE_INPUT_KEY: raw}
            san_line.append(board.san(move))
            board.push(move)
            fens.append(board.fen())

        out: dict = {
            _OK_KEY: True,
            _SAN_KEY: " ".join(san_line),
            "fens": fens,
            "end_fen": board.fen(),
        }
        if truncated:
            out[_TRUNCATED_KEY] = True
        return out

    return report_line


# Declarative (see _DELEGATE_TOOL_CARD): the move goes via the tool, not
# prose, and the analysis follows the accepted call.
_RECOMMEND_MOVE_CARD = (
    "The move goes through this tool, not in prose, and only a move you "
    "played out with `play_out` is taken (a book reply excepted). It is "
    "checked against the strongest move at the requested depth; when a "
    "meaningfully stronger move exists the result names it in "
    "`engine_best` -- play it out before recommending it. An illegal move comes back with "
    "`legal_moves` for that piece -- pick one of those, never guess "
    "another. Once the call is accepted, the explanation follows it: why "
    "that move is best and the plan it serves."
)


RECOMMEND_MOVE_TOOL_SPEC = ToolSpec(
    name=RECOMMEND_MOVE_TOOL_NAME,
    description=(
        "Recommend your final move at end-of-turn: one you played out. "
        "Validates legality and checks it against the strongest move at "
        "the requested depth. Returns post-move FEN on acceptance, or "
        "error=recommendation_rejected with a `reason` when the move was "
        "not played out or a meaningfully stronger move exists (named in "
        "`engine_best`)."
    ),
    input_schema=object_schema(
        {
            MOVE_KEY: string_prop(_MOVE_ARG_DESCRIPTION),
            _DEPTH_KEY: integer_prop(
                "Dominance-check depth. Go deeper when the position is "
                "sharp or the move was close, so the check doesn't "
                "confirm a shallow mistake. In a live game the check of "
                "a quiet move, or with no depth, searches toward the max "
                "and may stop from this depth on once the position is calm "
                "(`check` says where and why); a sacrifice's never stops calm."
            ),
        },
        required=[MOVE_KEY],
    ),
    card=_RECOMMEND_MOVE_CARD,
)


# recommend_move rejections name the rule, never the engine's move: the
# model keeps hunting with its own ideas.
_NOT_PLAYED_OUT_REASON = (
    "Only a move you played out can be recommended: play it out with "
    "`play_out` first."
)
_BLUNDER_REASON = (
    "{line} refutes it: a blunder. Play out another idea, then recommend "
    "that move."
)
_FAILED_PLAY_OUT_REASON = (
    "{san} failed its play-out: only a move that survived it can be "
    "recommended -- play out another idea."
)
_REFUTED_AGAIN_REASON = (
    "Already refuted this turn by {line}, and it stays refuted: recommend a "
    "different move, after playing out a new idea."
)
_STRONGER_EXISTS_REASON = (
    "A stronger move exists: {san}. Play it out, then recommend the move "
    "you conclude is best."
)
# names the stronger move when the search has no best move to name
_UNNAMED_STRONGER_MOVE = "one the search found"
# Fallback notes on an accept (the turn is out of rounds).
_REPLACED_NOTE = (
    "{orig} has no play-out that held; {san}, the best move you played out, "
    "is the recommended move."
)
# An accepted book move, when the search prefers another by no clear margin.
_BOOK_PEER_NOTE = (
    "{best} is about as good as the book move {san}: present both on their "
    "merits, {san} as the recommended move. The line in `line` is {best}'s, "
    "yours to cite."
)
_WEAKER_NOTE = "A stronger move exists; present {san} as the practical choice."
_BLUNDER_NOTE = "{orig} is a blunder; {san} is the recommended move."
_FINAL_NOTE = " Checked at full depth and final."
_LINE_NOTE = " Its line, in `line`, is yours to cite."
_STRONGER_NOTE = (
    "{orig} falls short of {san}; {san} is the recommended move." + _FINAL_NOTE + _LINE_NOTE
)
_CHECK_KEY = "check"
_CALM_CHECK = (
    "Calm position: {san} was the best move at every depth from {since} to "
    "{depth}, so the check stopped at depth {depth}."
)
_TRICKY_CHECK = "Tricky position: {why}, so the check did not stop calm."
_TRICKY_FIELD = "Tricky position: {why}; the final check does not stop calm."
_CALM_FIELD = (
    "The search stopped calm at depth {depth}: {san} was the best move at "
    "its last depths, settled as the pick."
)
_CALM_NOTE = (
    "{orig} falls short of {san}; {san} is the recommended move, from a check "
    "that stopped calm at depth {depth}, and final." + _LINE_NOTE
)
_SETTLED_FIELD = (
    "The search stopped at depth {depth}: {san} is clearly the best move, "
    "settled as the pick."
)
_SETTLED_NOTE = (
    "{orig} falls short of {san}; {san} is the recommended move. "
    "Settled by the engine and final." + _LINE_NOTE
)
# a check stopped by answer_now: the pick stands, its depth said plainly
_STOPPED_OWN_NOTE = "From a check stopped at depth {depth}, short of the full one."
_STOPPED_NOTE = (
    "{orig} falls short of {san}; {san} is the recommended move, from a check "
    "stopped at depth {depth}, short of the full one." + _LINE_NOTE
)

# Public: an accepted recommend_move whose move isn't the one submitted --
# the coordinator's red-team hold skips it.
REPLACED_KEY = "replaced"
# Public: the server put its own move in place at full depth; nothing is left
# to check -- the coordinator refuses further tool calls this turn.
FINAL_KEY = "final"
# Public: a final pick from a check the user stopped early (answer_now).
UNFINISHED_KEY = "unfinished"
_WEAKER_THAN_BEST_KEY = "weaker_than_best"


def _better_for_stm(
    candidate: chess.engine.PovScore | None,
    rival: chess.engine.PovScore | None,
    turn: chess.Color,
    margin_cp: int,
) -> bool:
    """True iff `rival` is strictly better than `candidate` from `turn`'s
    perspective by more than `margin_cp`. Mate always trumps cp (margin
    doesn't apply); None falls back to conservative behavior."""
    if rival is None:
        return False
    if candidate is None:
        return True
    rival_score = rival.pov(turn)
    cand_score = candidate.pov(turn)
    # Mate trumps cp (and vice versa) regardless of margin.
    if rival_score.is_mate() or cand_score.is_mate():
        return rival_score > cand_score
    rival_cp = rival_score.score()
    cand_cp = cand_score.score()
    if rival_cp is None or cand_cp is None:
        return rival_score > cand_score
    return (rival_cp - cand_cp) > margin_cp


async def _dominance_searches(
    cache: SearchCache,
    engine_launcher: EngineLauncher,
    board: chess.Board,
    move: chess.Move,
    limit: chess.engine.Limit,
    *,
    bus: EventBus,
    game_id: str,
    cancel_token: CancelToken,
    settings_provider: SettingsProvider | None,
    progress: bool = True,
) -> tuple[dict, dict] | None:
    """(best_info, cand_info): the engine's free best on `board`, then the
    search restricted to `move` (skipped when `move` IS the free best -- the
    baseline then stands in for it). None when cancelled before both finish.
    Raises _SearchError. With `progress`, each search is reported as a
    progress step first, so the panel names the search the board is showing,
    and finished with its result once it lands."""
    report = report_progress if progress else skip_progress
    finish = await report(PROGRESS_ENGINE_BEST, {_DEPTH_KEY: limit.depth})
    best_info, _ = await cache.get_or_search(
        engine_launcher, board.copy(stack=False), limit,
        bus=bus, game_id=game_id, cancel_token=cancel_token,
        settings_provider=settings_provider,
    )
    if cancel_token.cancelled:
        return None
    await finish(_step_result(board, best_info))
    # The engine's own pick: the baseline already searched this line, and
    # _is_dominated never rejects it -- a restricted repeat adds nothing.
    if _best_move(best_info) == move:
        return best_info, best_info
    finish = await report(
        PROGRESS_SEARCH_MOVE, {MOVE_KEY: board.san(move), _DEPTH_KEY: limit.depth},
    )
    cand_info, _ = await cache.get_or_search(
        engine_launcher, board.copy(stack=False), limit,
        bus=bus, game_id=game_id, cancel_token=cancel_token,
        root_moves=[move],
        settings_provider=settings_provider,
    )
    if cancel_token.cancelled:
        return None
    await finish(_step_result(board, cand_info))
    return best_info, cand_info


async def _line_checked(
    cache: SearchCache,
    engine_launcher: EngineLauncher,
    board: chess.Board,
    info: dict,
    limit: chess.engine.Limit,
    **search_kw,
) -> tuple[dict, bool]:
    """(info, cancelled): `info`, a search from `board`, rescored deeper down
    its own line. LINE_CHECKS times the line advances a full move and is
    searched again; the deepest search sets the score and the line."""
    pv = info.get(_PV_KEY) or []
    # a finished game's node scores without a search: the line keeps its depth
    depth = info.get(_DEPTH_KEY)
    line, ahead = pv[:1], pv[1:]
    node = board.copy(stack=False)
    for move in line:
        node.push(move)
    for _ in range(LINE_CHECKS if line else 0):
        if len(ahead) < PLIES_PER_MOVE:
            break
        for move in ahead[:PLIES_PER_MOVE]:
            node.push(move)
            line.append(move)
        info, cancelled = await _position_search(cache, engine_launcher, node, limit, **search_kw)
        if cancelled:
            return info, True
        ahead = info.get(_PV_KEY) or []
    return {_DEPTH_KEY: depth, **info, _PV_KEY: [*line, *ahead]}, False


def _pgn_score(entry: dict | None) -> chess.engine.PovScore | None:
    """A recorded white-POV eval ({cp} or {mate}) as a PovScore; None for
    a mate in 0, whose side a white-POV entry can't tell."""
    if entry is None or entry.get(SCORE_MATE) == 0:
        return None
    if SCORE_MATE in entry:
        return chess.engine.PovScore(chess.engine.Mate(entry[SCORE_MATE]), chess.WHITE)
    return chess.engine.PovScore(chess.engine.Cp(entry[SCORE_CP]), chess.WHITE)


def _disagree(a: dict, b: dict, mover: chess.Color) -> bool:
    """Two searches' scores differ by SETTLE_GAP in `mover`'s winning chances."""
    sa, sb = a.get(_SCORE_KEY), b.get(_SCORE_KEY)
    if sa is None or sb is None:
        return False
    return abs(_winning_chances(sa, mover) - _winning_chances(sb, mover)) >= SETTLE_GAP


def _winning_chances(score: chess.engine.PovScore, mover: chess.Color) -> float:
    cp = difficulty.mover_cp(score.white(), mover, _CHANCES_CAP_CP)
    return 2 * difficulty.win_prob(cp, 1 / _CHANCES_SLOPE) - 1


def _mate_sign(score: chess.engine.PovScore, mover: chess.Color) -> int:
    """1 when `mover` mates or forces mate, -1 when it gets mated, else 0.
    By comparison, not mate(): a delivered mate (MateGiven) reads 0 there."""
    pov = score.pov(mover)
    if not pov.is_mate():
        return 0
    return 1 if pov > chess.engine.Cp(0) else -1


def _is_blunder_drop(
    before: chess.engine.PovScore | None,
    after: chess.engine.PovScore | None,
    mover: chess.Color,
) -> bool:
    """`mover`'s winning chances fall by more than BLUNDER_DROP from
    `before` to `after`, or a forced mate is given up or walked into (see
    _MATE_BLUNDER_CP); False when either is unknown."""
    if before is None or after is None:
        return False
    had, has = _mate_sign(before, mover), _mate_sign(after, mover)
    if had > 0 and has <= 0:
        return _mover_cp(after, mover) < _MATE_BLUNDER_CP
    if has < 0 and had >= 0:
        return _mover_cp(before, mover) > -_MATE_BLUNDER_CP
    return _winning_chances(before, mover) - _winning_chances(after, mover) > BLUNDER_DROP


def _recorded_verdict(board: chess.Board, game: PlayedGame) -> tuple[bool, dict | None]:
    """(judged, refutation): the PGN's evals on the move played, from the
    position before it to the one after the reply. Both come from the
    opponent's engine when each move carries its own engine's eval. Not
    judged when the PGN lacks either, or when the game slides against the
    mover short of a blunder (_pgn_slides): the engine judges then."""
    before, after = game.before, game.after
    if game.reply is None or before is None or after is None:
        return False, None
    if board.legal_moves.count() < 2:
        return True, None
    if not _is_blunder_drop(before, after, board.turn):
        return not _pgn_slides(game, board.turn), None
    return True, {_SCORE_KEY: after, _PV_KEY: [game.move, game.reply]}


def _pgn_slides(game: PlayedGame, mover: chess.Color) -> bool:
    """The PGN's evals turn against `mover` within the look-ahead: either
    engine's evals (the opponent's from before the move, the mover's own
    from after it -- never mixed) fall by more than MISTAKE_DROP in winning
    chances below their first."""
    for start in (0, 1):
        scores = game.series(start)
        if not scores or scores[0] is None:
            continue
        first = _winning_chances(scores[0], mover)
        if any(s is not None and first - _winning_chances(s, mover) > MISTAKE_DROP for s in scores[1:]):
            return True
    return False


def recorded_evals(game: PlayedGame | None) -> list[str]:
    """The PGN's evals along the game, as score texts: before the move
    played, then after each reply in the look-ahead, up to the first one
    missing. Empty without the first two."""
    texts = []
    for score in (game.series(0) if game is not None else ()):
        if score is None:
            break
        texts.append(_score_to_cp(score)[_SCORE_TEXT_KEY])
    return texts if len(texts) > 1 else []


def _mating_reply(board: chess.Board, move: chess.Move) -> chess.Move | None:
    """The opponent's mate in one after `move`, if any."""
    after = board.copy(stack=False)
    after.push(move)
    for reply in after.legal_moves:
        after.push(reply)
        mated = after.is_checkmate()
        after.pop()
        if mated:
            return reply
    return None


def _static_blunder(board: chess.Board, move: chess.Move) -> dict | None:
    """`move`'s refutation when it allows mate in one and another move does
    not. Material it hangs is left to the search: it may be a sacrifice."""
    reply = _mating_reply(board, move)
    if reply is None or all(
        _mating_reply(board, m) is not None for m in board.legal_moves if m != move
    ):
        return None
    return {_PV_KEY: [move, reply]}


def played_blunder(board: chess.Board, game: PlayedGame | None) -> dict | None:
    """The move played in a viewed game, judged from the PGN alone: by its
    recorded evals, else by the static check."""
    if game is None:
        return None
    judged, blunder = _recorded_verdict(board, game)
    return blunder if judged else _static_blunder(board, game.move)


async def find_blunder(
    cache: SearchCache,
    engine_launcher: EngineLauncher,
    board: chess.Board,
    move: chess.Move,
    game: PlayedGame | None,
    limit: chess.engine.Limit,
    *,
    live: bool = False,
    **search_kw,
) -> tuple[dict | None, bool]:
    """(`move`'s refutation when it is a blunder, cancelled). The move played
    in a viewed game is judged by the PGN's evals when they cover it; any
    other move -- or that one without them, or one the game slides after
    -- by the static check, then _checked_pair; `live`: by _root_lines
    alone, `limit` deep enough to need no line checks."""
    known = cache.refuted(board, move)
    if known is not None:
        log.info("blunder check %s: refuted earlier this turn (%s)", board.san(move), refutation_san(board, known))
        return known, False
    if game is not None and move == game.move:
        judged, blunder = _recorded_verdict(board, game)
        if judged:
            return blunder, False
    static = _static_blunder(board, move)
    if static is not None:
        log.info("blunder check %s: allows mate in one (%s)", board.san(move), refutation_san(board, static))
        return static, False
    if board.legal_moves.count() < 2:
        return None, False
    if live:
        _, cand, best, cancelled = await _root_lines(
            cache, engine_launcher, board, move, limit, **search_kw,
        )
        if cancelled:
            return None, True
        return _judged(board, move, cand, best, limit), False

    cand, best, _, cancelled = await _checked_pair(
        cache, engine_launcher, board, move, game, limit, **search_kw,
    )
    if cancelled:
        return None, True
    return _judged(board, move, cand, best, limit), False


def _slides_after(board: chess.Board, move: chess.Move, game: PlayedGame | None) -> bool:
    """`move` is the move played, not forced, and the PGN slides against it
    (_pgn_slides)."""
    return (
        game is not None and move == game.move and game.reply is not None
        and board.legal_moves.count() > 1 and _pgn_slides(game, board.turn)
    )


async def _checked_pair(
    cache: SearchCache,
    engine_launcher: EngineLauncher,
    board: chess.Board,
    move: chess.Move,
    game: PlayedGame | None,
    limit: chess.engine.Limit,
    **search_kw,
) -> tuple[dict, dict, bool, bool]:
    """(cand, best, overruled, cancelled): line-checked searches of `move`
    and of the best other move. When the game slides after `move` and the
    game's line (_game_line) scores it lower by more than RECOMMEND_MARGIN_CP,
    that line is cand: overruled."""
    others = [m for m in board.legal_moves if m != move]

    async def search(root_moves: list[chess.Move] | None) -> tuple[dict, bool]:
        return await cache.get_or_search(
            engine_launcher, board.copy(stack=False), limit, root_moves=root_moves, **search_kw,
        )

    # The free search is one side: `move` when it picked it, else the best other.
    cand = best = {}
    overruled = False
    free, cancelled = await search(None)
    if not cancelled and _best_move(free) == move:
        cand = free
        best, cancelled = await search(others)
    elif not cancelled:
        best = free
        cand, cancelled = await search([move])
    if not cancelled:
        cand, cancelled = await _line_checked(cache, engine_launcher, board, cand, limit, **search_kw)
    if not cancelled:
        best, cancelled = await _line_checked(cache, engine_launcher, board, best, limit, **search_kw)
    if not cancelled and _slides_after(board, move, game):
        played, cancelled = await _game_line(cache, engine_launcher, board, game, limit, **search_kw)
        if (
            not cancelled and played.get(_SCORE_KEY) is not None
            # by more than the recommend margin: not one line a ply apart
            and _mover_rank(cand, board.turn) - _mover_rank(played, board.turn) > RECOMMEND_MARGIN_CP
        ):
            log.info(
                "checked %s: the game's line %s scores it lower", board.san(move),
                refutation_san(board, played),
            )
            cand, overruled = played, True
    return cand, best, overruled, cancelled


async def _game_line(
    cache: SearchCache,
    engine_launcher: EngineLauncher,
    board: chess.Board,
    game: PlayedGame,
    limit: chess.engine.Limit,
    **search_kw,
) -> tuple[dict, bool]:
    """(info, cancelled): the move played, searched against the game's own
    reply and line-checked. The opponent had that reply, so the move is
    worth at most this for the mover."""
    after = board.copy(stack=False)
    after.push(game.move)
    info, cancelled = await cache.get_or_search(
        engine_launcher, after.copy(stack=False), limit, root_moves=[game.reply], **search_kw,
    )
    if cancelled:
        return info, True
    line = {**info, _PV_KEY: [game.move, *(info.get(_PV_KEY) or [])]}
    return await _line_checked(cache, engine_launcher, board, line, limit, **search_kw)


async def _yardstick(
    cache: SearchCache,
    engine_launcher: EngineLauncher,
    board: chess.Board,
    move: chess.Move,
    root: dict,
    after_cp: int,
    margin_cp: int,
    limit: chess.engine.Limit,
    searched_after: Callable[[chess.Move], Awaitable[tuple[dict, bool]]],
    siblings: Iterable[int | None],
    **search_kw,
) -> tuple[int, bool]:
    """(the mover cp a failing play_out step's drop is measured from,
    cancelled): the best of `move`'s own eval after it, the evals after the
    first moves already tried at `board` (`siblings`), and the engine's two
    best moves there (refuted ones left out), each searched as its own step
    would be, one ply on. Stops searching once the step fails anyway."""
    mover = board.turn
    best = max((cp for cp in (after_cp, *siblings) if cp is not None), default=after_cp)

    def fails() -> bool:
        return best - after_cp > margin_cp

    def unrefuted(m: chess.Move | None) -> bool:
        return m is not None and cache.refuted(board, m) is None

    rivals = [_best_move(root)]
    # refuted moves drop out of the search itself (SearchCache)
    others = [m for m in board.legal_moves if m != rivals[0]]
    cancelled = False
    if not fails() and others:
        second, cancelled = await cache.get_or_search(
            engine_launcher, board.copy(stack=False), limit, root_moves=others, **search_kw,
        )
        rivals.append(_best_move(second))
    for rival in rivals:
        if cancelled or fails() or rival == move or not unrefuted(rival):
            continue
        info, cancelled = await searched_after(rival)
        cp = _mover_cp(info.get(_SCORE_KEY), mover)
        if not cancelled and cp is not None:
            best = max(best, cp)
    return best, cancelled


def _mover_rank(info: dict, mover: chess.Color) -> int:
    """`info`'s score for `mover`, scoreless lowest (see _rank)."""
    return _rank(_mover_cp(info.get(_SCORE_KEY), mover))


def _judged(
    board: chess.Board, move: chess.Move, cand: dict, best: dict, limit: chess.engine.Limit,
) -> dict | None:
    """`cand` (`move`'s search) when it falls a blunder's worth below `best`
    (the best other move's)."""
    blunder = _is_blunder_drop(best.get(_SCORE_KEY), cand.get(_SCORE_KEY), board.turn)
    log.info(
        "blunder check %s: depth %s, scores %s against best other %s -> %s",
        board.san(move), cand.get(_DEPTH_KEY) or limit.depth, _pov_text(cand, board.turn),
        _pov_text(best, board.turn),
        f"blunder ({refutation_san(board, cand)})" if blunder else "holds",
    )
    return cand if blunder else None


async def _root_lines(
    cache: SearchCache,
    engine_launcher: EngineLauncher,
    board: chess.Board,
    move: chess.Move,
    limit: chess.engine.Limit,
    **search_kw,
) -> tuple[dict, dict, dict, bool]:
    """The engine's best, `move`'s and the best other move's searches,
    cancelled: one 2-line search, plus one of `move` alone when it isn't in
    it, or of the others when the engine gave one line."""
    root = board.copy(stack=False)
    lines, cancelled = await cache.get_or_search_lines(
        engine_launcher, root, limit, _MIN_LINES,
        known=cache.known(
            root, move, _settle_floor(limit.depth or 0, search_kw.get("settings_provider")),
        ),
        **search_kw,
    )
    lines = [i for i in lines if i.get(_PV_KEY)]
    if cancelled or not lines:
        return {}, {}, {}, cancelled
    best = lines[0]
    cand = next((i for i in lines if i[_PV_KEY][0] == move), None)
    other = next((i for i in lines if i[_PV_KEY][0] != move), None)
    if cand is None:
        cand, cancelled = await cache.get_or_search(
            engine_launcher, root, limit, root_moves=[move],
            watch=_trail_watch(cache, root, move, best, limit, search_kw.get("settings_provider")),
            **search_kw,
        )
    if other is None and not cancelled:
        others = [m for m in board.legal_moves if m != move]
        other, cancelled = await cache.get_or_search(
            engine_launcher, root, limit, root_moves=others, **search_kw,
        )
    return best, cand, other, cancelled


def _pov_text(info: dict, color: chess.Color) -> str | None:
    score = info.get(_SCORE_KEY)
    return str(score.pov(color)) if score is not None else None


def refutation_san(board: chess.Board, blunder: dict) -> str:
    """A blunder and the reply that refutes it, in numbered SAN."""
    return _numbered_san(board, (blunder.get(_PV_KEY) or [])[:PLIES_PER_MOVE])


def _step_result(board: chess.Board, info: dict) -> dict:
    """A dominance-check step's panel result: the move the search settled
    on, its eval, and the depth reached."""
    out: dict = {}
    best = _best_move(info)
    if best is not None:
        out[_SAN_KEY] = board.san(best)
    text = _score_to_cp(info.get(_SCORE_KEY)).get(_SCORE_TEXT_KEY)
    if text is not None:
        out[_SCORE_TEXT_KEY] = text
    depth = info.get(_DEPTH_KEY)
    if depth is not None:
        out[_DEPTH_KEY] = depth
    return out


def _best_move(best_info: dict) -> chess.Move | None:
    pv = best_info.get(_PV_KEY)
    return pv[0] if pv else None


def _engine_best_san(board: chess.Board, info: dict) -> str | None:
    """the search's best move in `board`, in SAN; None when it has none"""
    best = _best_move(info)
    return board.san(best) if best is not None and best in board.legal_moves else None


def _engine_best_fields(board: chess.Board, info: dict) -> dict:
    """what the search found, handed to the model: its best move (when it
    has one) and that move's score"""
    out: dict = {"engine_best_score": _score_to_cp(info.get(_SCORE_KEY))}
    if (best := _engine_best_san(board, info)) is not None:
        out[_ENGINE_BEST_KEY] = best
    return out


def _is_dominated(
    move: chess.Move,
    best_info: dict,
    cand_info: dict,
    turn: chess.Color,
    margin_cp: int,
) -> bool:
    """True when the engine's free best beats `move` by more than
    `margin_cp` for `turn`. Never for the engine's own pick (search scores
    are mildly non-deterministic) or a move that forces mate for `turn` (a
    faster engine mate doesn't make it a mistake)."""
    if _best_move(best_info) == move:
        return False
    cand_score = cand_info.get(_SCORE_KEY)
    if cand_score is not None:
        cand_mate = cand_score.pov(turn).mate()
        if cand_mate is not None and cand_mate > 0:
            return False
    return _better_for_stm(cand_score, best_info.get(_SCORE_KEY), turn, margin_cp)


def _mover_cp(score: chess.engine.PovScore | None, mover: chess.Color) -> int | None:
    """`score` in `mover`'s centipawns, a mate counting _MATE_SCORE_CP;
    None when scoreless."""
    if score is None:
        return None
    return score.pov(mover).score(mate_score=_MATE_SCORE_CP)


def _mover_score(cp: int, mover: chess.Color) -> chess.engine.PovScore:
    """`cp` from _mover_cp, one ply on, back as a score at the node: a mate
    stays a mate (one delivered one ply on is mate in one)."""
    moves = _MATE_SCORE_CP - abs(cp)
    if moves < _MATE_SCORE_CP // 2:
        moves = max(moves, 1)
        return chess.engine.PovScore(chess.engine.Mate(moves if cp > 0 else -moves), mover)
    return chess.engine.PovScore(chess.engine.Cp(cp), mover)


def _numbered_san(board: chess.Board, moves: list[chess.Move]) -> str:
    """`moves` from `board` in SAN with move numbers, prompt style:
    '5.Bb5 Nge7 6.exd5', '5...Nge7 6.exd5'."""
    if not moves:
        return ""
    return _NUMBER_GAP_RE.sub(r"\1", board.variation_san(moves))


# python-chess writes '5. Bb5' / '5... Nge7'; the prompt notation is '5.Bb5'.
_NUMBER_GAP_RE = re.compile(rf"({MOVE_NUMBER_PATTERN}) ")


@dataclass(slots=True)
class _IdeaLine:
    """One idea's kept line: its current position, and the moves (both
    sides) that reached it from the live position."""
    board: chess.Board
    moves: list[chess.Move] = field(default_factory=list)


SAN_CHECK_SUFFIX = "+#"


def bare_san(san: str) -> str:
    """`san` without its check or mate mark."""
    return san.rstrip(SAN_CHECK_SUFFIX)


def _reply_sent_back(line: _IdeaLine, raw: str) -> str | None:
    """The reply `line` ends on (SAN), when `raw` names it."""
    before = line.board.copy()
    reply = before.pop()
    return before.san(reply) if parse_move_reporting(before, raw)[0] == reply else None


def idea_key(idea: str) -> str:
    """An idea label's identity: case- and whitespace-insensitive."""
    return " ".join(idea.lower().split())


class PlayOutRecord:
    """Per-turn record of the narrator's `play_out` calls: one line per idea,
    and every first move tried with the mover's eval after it. recommend_move
    takes only a played-out move; the coordinator clears the record at turn
    start (the live position is stable within a turn, not across)."""

    def __init__(self, settings_provider: SettingsProvider | None = None) -> None:
        self._settings_provider = settings_provider
        self.clear()

    def clear(self) -> None:
        self._lines: dict[str, _IdeaLine] = {}
        # idea -> what its kept first step returned
        self._first_steps: dict[str, dict] = {}
        # First move -> the best eval after it (mover cp; None = scoreless).
        self._first_moves: dict[chess.Move, int | None] = {}
        # first moves whose step was kept (didn't fail): played out
        self._survivors: set[chess.Move] = set()
        # first move -> later steps of its lines: bare SAN -> (UCI, kept)
        self._steps: dict[chess.Move, dict[str, tuple[str, bool]]] = {}
        self._ideas: set[str] = set()
        # the engine's own move at the live position, once a first step
        # searched it
        self.engine_best: chess.Move | None = None
        # the red-team's answers: (move UCI, bare aim) -> what it returned
        self.red_teams: dict[tuple[str, str], dict] = {}
        # ideas that open with a first move already played out: no slot
        self._branches: set[str] = set()
        # the turn's cap, read at turn start
        self._max_ideas = _caps(self._settings_provider).max_ideas
        self._idea_cap = self._max_ideas

    @property
    def grant_spent(self) -> bool:
        """True once an idea past the cap (only a grant admits one) was
        played out."""
        return len(self._ideas) > self._max_ideas

    def has_room(self, idea: str, first: chess.Move | None = None) -> bool:
        """False when `idea` is new and the cap is reached, unless it opens
        with `first`, a first move already played out."""
        key = idea_key(idea)
        return (
            key in self._ideas or key in self._branches
            or len(self._ideas) < self._idea_cap
            or first in self._survivors
        )

    def admit(self, idea: str, first: chess.Move | None = None, *, free: bool = False) -> None:
        """Count `idea` in: called once its step has searched. One that
        opens with `first`, already played out, or a `free` one takes no
        slot."""
        key = idea_key(idea)
        if key in self._branches:
            return
        if key not in self._ideas and (free or first in self._survivors):
            self._branches.add(key)
        else:
            self._ideas.add(key)

    def grant_idea(self) -> None:
        """Room for one more new idea: a rejected recommendation must not trap."""
        self._idea_cap = max(self._idea_cap, len(self._ideas) + 1)

    def line(self, idea: str, live: chess.Board) -> _IdeaLine:
        """The idea's kept line, or a fresh one at the live position."""
        kept = self._lines.get(idea_key(idea))
        return kept if kept is not None else _IdeaLine(live.copy())

    def keep_first_step(self, idea: str, out: dict) -> None:
        self._first_steps[idea_key(idea)] = dict(out)

    def first_step(self, idea: str) -> dict | None:
        """What `idea`'s kept first step returned."""
        return self._first_steps.get(idea_key(idea))

    def keep(self, idea: str, line: _IdeaLine) -> None:
        self._lines[idea_key(idea)] = line

    def note_first_move(self, move: chess.Move, mover_cp: int | None) -> None:
        if move not in self._first_moves or _rank(mover_cp) > _rank(self._first_moves[move]):
            self._first_moves[move] = mover_cp

    def note_survivor(self, move: chess.Move) -> None:
        """`move`'s first step was kept: it is played out."""
        self._survivors.add(move)

    def played_out(self, move: chess.Move) -> bool:
        return move in self._survivors

    def note_step(self, first: chess.Move, san: str, uci: str, *, held: bool) -> None:
        """A later step of `first`'s line was kept, or failed."""
        self._steps.setdefault(first, {})[bare_san(san)] = (uci, held)

    def dropped(self, first: chess.Move, move: str) -> bool:
        """True when `move` (SAN or UCI) failed as a later step of `first`'s line."""
        move = bare_san(move)
        return any(
            not held and move in (san, uci)
            for san, (uci, held) in self._steps.get(first, {}).items()
        )

    def kept(self, first: chess.Move) -> list[str]:
        """The later steps (SAN) of `first`'s lines that were kept."""
        return [san for san, (_uci, held) in self._steps.get(first, {}).items() if held]

    def tried(self, move: chess.Move) -> bool:
        """Played as a first step, kept or failed."""
        return move in self._first_moves

    def any_tried(self) -> bool:
        return bool(self._first_moves)

    def first_move_cps(self, keep: Callable[[chess.Move], bool]) -> list[int | None]:
        """The evals after the first moves tried that `keep` keeps."""
        return [cp for m, cp in self._first_moves.items() if keep(m)]

    def best_first_move(self) -> chess.Move | None:
        """The tried first move with the best eval after its first step."""
        if not self._first_moves:
            return None
        return max(self._first_moves, key=lambda m: _rank(self._first_moves[m]))


def _rank(cp: int | None) -> int:
    # Scoreless sorts below every scored eval, a mate against included.
    return cp if cp is not None else -_MATE_SCORE_CP - 1


def make_recommend_move_tool(
    engine_launcher: EngineLauncher,
    bus: EventBus,
    board_provider: BoardProvider,
    game_id_provider: GameIdProvider | None = None,
    settings_provider: SettingsProvider | None = None,
    search_cache: SearchCache | None = None,
    book_move_provider: BookMoveProvider | None = None,
    situation_provider: SituationProvider | None = None,
    play_out_record: PlayOutRecord | None = None,
    fallback_provider: FallbackProvider | None = None,
    game_provider: GameProvider | None = None,
    live_provider: LiveProvider | None = None,
) -> AnalyzeTool:
    """Build the `recommend_move` async tool. Parses UCI/SAN. The turn's
    book move (`book_move_provider`), unless the cache has refuted it, needs
    no play-out: one default-depth check scores it against the engine's best
    (see checked_book_move). Any other move must have been played out
    (`play_out_record`; None skips the rule), and a side ahead that
    recommends a repeating move is rejected before any search. A
    blunder (find_blunder, `game_provider` for a viewed game) is refuted in
    the cache and rejected, naming its refutation. Then two
    engine searches (free + candidate-restricted) at the requested depth;
    if the engine's best scores better for the side to move by more than
    RECOMMEND_MARGIN_CP, a rejection naming it. On acceptance
    returns `{ok, uci, san, post_move_fen, candidate_score,
    engine_best, engine_best_score, depth}`.

    A rejection grants `play_out_record` one more idea (grant_idea).
    Fallback (`fallback_provider()` true: the turn is out of rounds; or
    the grant is spent): a move not played out is replaced by the best
    one played out, the repetition veto is off, and a dominated move is
    accepted, flagged `weaker_than_best`; a blunder is swapped for the
    engine's best. Any change is explained under `note`.

    Live game (`live_provider`): a quiet move or a sacrifice is checked
    toward the max depth; a calm position (see CALM_DEPTHS) stops from the
    asked depth on, never for a sacrifice. A position a search settled
    (SearchCache.settled) takes the settled move -- the model's, or in its
    place -- with no gate or further search; at the max depth a stronger or
    non-blundering best takes a blundering or outclassed move's place. Such
    picks are final (FINAL_KEY), but for a calm stop on the model's own
    move: the coordinator then refuses further tool calls. `check` says
    where and why the final check stopped.
    `search_cache`: see make_analyze_tool."""
    cache = search_cache or SearchCache()

    def accepted(board: chess.Board, move: chess.Move, **fields) -> dict:
        scratch = board.copy(stack=False)
        scratch.push(move)
        return {
            _OK_KEY: True, _UCI_KEY: move.uci(), _SAN_KEY: board.san(move),
            _POST_MOVE_FEN_KEY: scratch.fen(), **fields,
        }

    def rejected(board: chess.Board, move: chess.Move, reason: str, **fields) -> dict:
        return {
            **tool_error(_RECOMMENDATION_REJECTED), REASON_KEY: reason,
            _UCI_KEY: move.uci(), _SAN_KEY: board.san(move), **fields,
        }

    async def checked_book_move(
        board: chess.Board, move: chess.Move, fallback: bool, cancel_token: CancelToken,
    ) -> dict:
        """The book move with both scores, plus the engine's line when it
        prefers another move. Rejected only when clearly worse (the play_out
        margin: theory often trails by less); accepted unchecked when the
        search fails or is cancelled."""
        limit = chess.engine.Limit(depth=min(SEARCH_DEPTH, _max_depth(settings_provider)))
        try:
            searched = await _dominance_searches(
                cache, engine_launcher, board, move, limit, bus=bus,
                game_id=(game_id_provider() if game_id_provider else None) or _ANALYZE_GAME_ID_FALLBACK,
                cancel_token=cancel_token, settings_provider=settings_provider,
            )
        except _SearchError as err:
            log.warning("book move check failed: %s", err.detail)
            searched = None
        if searched is None:
            return accepted(board, move, book=True)
        best_info, cand_info = searched
        fields = {
            _DEPTH_KEY: limit.depth,
            "candidate_score": _score_to_cp(cand_info.get(_SCORE_KEY)),
            **_engine_best_fields(board, best_info),
        }
        san, best = board.san(move), _best_move(best_info)
        caps = _caps(settings_provider)
        if _is_dominated(move, best_info, cand_info, board.turn, caps.margin_cp):
            if not fallback:
                if play_out_record is not None:
                    play_out_record.grant_idea()
                reason = _STRONGER_EXISTS_REASON.format(
                    san=fields.get(_ENGINE_BEST_KEY, _UNNAMED_STRONGER_MOVE),
                )
                return rejected(board, move, reason, **fields)
            fields[_WEAKER_THAN_BEST_KEY] = True
            fields[_NOTE_KEY] = _WEAKER_NOTE.format(san=san)
        elif best is not None and best != move:
            fields[_NOTE_KEY] = _BOOK_PEER_NOTE.format(best=board.san(best), san=san)
            fields[LINE_KEY] = _numbered_san(
                board, best_info[_PV_KEY][:PLIES_PER_MOVE * caps.max_moves],
            )
        return accepted(board, move, book=True, **fields)

    async def recommend_move(input_: dict, *, cancel_token: CancelToken) -> dict:
        cache.take_check()
        result = await recommend(input_, cancel_token=cancel_token)
        if (check := cache.take_check()) is not None and not result.get(_CANCELLED_KEY):
            result[_CHECK_KEY] = check
        return result

    async def recommend(input_: dict, *, cancel_token: CancelToken) -> dict:
        board = board_provider()
        if board is None:
            return tool_error(NO_LIVE_POSITION_ERROR)
        raw = input_.get(MOVE_KEY)
        if not isinstance(raw, str) or not raw.strip():
            return tool_error(INVALID_INPUT_ERROR, MOVE_EMPTY_DETAIL)
        parsed, kind, detail = _parse_move_or_error(board, _strip_move_prefix(raw))
        if parsed is None:
            return _move_error(board, raw, kind, detail)
        fallback = (fallback_provider is not None and fallback_provider()) or (
            play_out_record is not None and play_out_record.grant_spent
        )
        if (
            book_move_provider is not None
            and parsed.uci() == book_move_provider()
            and cache.refuted(board, parsed) is None
        ):
            return await checked_book_move(board, parsed, fallback, cancel_token)

        notes: list[str] = []
        model_pick = parsed
        swap_line: str | None = None
        final_pick = False
        situation = situation_provider() if situation_provider is not None else None

        def repeats_ahead(move_san: str) -> bool:
            return (
                situation is not None
                and situation.margin in AHEAD_MARGINS
                and move_san in situation.repeats
            )

        def take_line(info: dict) -> tuple[dict, dict]:
            """`info`'s move as the pick, its line handed over as if played out."""
            nonlocal parsed, san, swap_line
            parsed = _best_move(info)
            san = board.san(parsed)
            pv = info.get(_PV_KEY) or [parsed]
            swap_line = _numbered_san(board, pv[:PLIES_PER_MOVE * _caps(settings_provider).max_moves])
            if play_out_record is not None:
                play_out_record.note_first_move(parsed, _mover_cp(info.get(_SCORE_KEY), board.turn))
                play_out_record.note_survivor(parsed)
            return info, info

        def settled_pick(info: dict, engine_best: dict) -> dict:
            """Accepts the settled move, the model's or in its place;
            `engine_best`: the settle's leader, `info` itself unless skipped."""
            best = _best_move(info)
            depth = info.get(_DEPTH_KEY)
            forced = cache.forced(board)
            calm = cache.calm(board)
            if best != parsed:
                note = _STOPPED_NOTE if forced else _CALM_NOTE if calm else _SETTLED_NOTE
                notes.append(note.format(orig=board.san(parsed), san=board.san(best), depth=depth))
                log.info(
                    "recommend %s: %s is %s", board.san(parsed), board.san(best),
                    "the pick at the stop" if forced else "calm" if calm else "settled",
                )
            stopped_noted = forced and best != parsed
            calm_own = calm and best == parsed
            take_line(info)
            score = _score_to_cp(info.get(_SCORE_KEY))
            fields: dict = {
                _DEPTH_KEY: depth, "candidate_score": score,
                **_engine_best_fields(board, engine_best),
            }
            if not calm_own:
                # a calm stop on the model's own move is no full check: it
                # stays open to red-teaming
                fields[FINAL_KEY] = True
            if parsed != model_pick:
                fields[REPLACED_KEY] = True
            elif not notes:
                # the model's own move: its line is still there to cite
                notes.append(_LINE_NOTE.strip())
            if forced:
                fields[UNFINISHED_KEY] = True
                if not stopped_noted:
                    notes.append(_STOPPED_OWN_NOTE.format(depth=depth))
            if notes:
                fields[_NOTE_KEY] = " ".join(notes)
            fields[LINE_KEY] = swap_line
            return accepted(board, parsed, **fields)

        def settled_now() -> tuple[dict, dict] | None:
            """(the settled pick's line, the settle's leader), unless the
            leader repeats while ahead. A user-stopped check always ships:
            the next line that doesn't repeat, or the leader."""
            lines = cache.settled_lines(board)
            if not lines:
                return None
            lead = lines[0]
            if cache.calm(board):
                # a calm stop keeps the model's move when it scores as well
                own = next((i for i in lines if _best_move(i) == parsed), None)
                alone = cache.known(board, parsed, lead.get(_DEPTH_KEY) or 0, stable=False)
                if alone is not None and (
                    own is None or (alone.get(_DEPTH_KEY) or 0) > (own.get(_DEPTH_KEY) or 0)
                ):
                    own = alone
                lead_cp = _mover_cp(lead.get(_SCORE_KEY), board.turn)
                own_cp = _mover_cp(own.get(_SCORE_KEY), board.turn) if own else None
                if (
                    own_cp is not None and lead_cp is not None and own_cp >= lead_cp
                    and (play_out_record is None or play_out_record.played_out(parsed))
                    and not repeats_ahead(board.san(parsed))
                ):
                    return own, lead
            if not cache.forced(board):
                return None if repeats_ahead(board.san(_best_move(lead))) else (lead, lead)
            pick = next((i for i in lines if not repeats_ahead(board.san(_best_move(i)))), lead)
            return pick, lead

        live = live_provider is not None and live_provider()
        full = False
        if (calm := cache.settled(board) if cache.calm(board) else None) is not None:
            calm_depth = calm.get(_DEPTH_KEY) or 0
            pick = settled_now()
            if (pick is None or _best_move(pick[0]) != parsed or _is_sacrifice(board, parsed)
                    or cache.unstable(board, parsed)
                    or _asked_depth(input_.get(_DEPTH_KEY)) > calm_depth
                    or cache.deepest(board) > calm_depth):
                # a calm check answers only the move it picked, asked no
                # deeper, with nothing searched deeper since: else the full
                # check (dropped once it runs: a rejection keeps it)
                full = True
        if not full and (settled := settled_now()) is not None:
            return settled_pick(*settled)
        # live: a move tried but failed is checked by the engine as before
        # (at the max depth, the final check ships a move either way)
        if (
            play_out_record is not None and not play_out_record.played_out(parsed)
            and not (live and play_out_record.tried(parsed))
        ):
            best = play_out_record.best_first_move() if fallback else None
            if best is None:
                play_out_record.grant_idea()
                reason = (
                    _FAILED_PLAY_OUT_REASON.format(san=board.san(parsed))
                    if play_out_record.tried(parsed) else _NOT_PLAYED_OUT_REASON
                )
                return rejected(board, parsed, reason)
            if best != parsed:
                notes.append(_REPLACED_NOTE.format(orig=board.san(parsed), san=board.san(best)))
                parsed = best
        san = board.san(parsed)

        if not fallback and repeats_ahead(san):
            return rejected(board, parsed, _REPEAT_AHEAD_REASON.format(san=san))

        # Floor recommend_move's two searches at the verification depth so
        # the dominance check can't confirm a move at a shallow depth the
        # model picked; it may go deeper, never below the floor.
        max_depth = _max_depth(settings_provider)
        floor = _verification_floor(max_depth, settings_provider)
        raw_depth = input_.get(_DEPTH_KEY)
        try:
            depth = min(int(raw_depth), max_depth) if raw_depth is not None else SEARCH_DEPTH
        except (TypeError, ValueError):
            depth = SEARCH_DEPTH
        depth = max(depth, floor)
        limit = chess.engine.Limit(depth=depth)
        game_id = (game_id_provider() if game_id_provider else None) or _ANALYZE_GAME_ID_FALLBACK
        search_kw = dict(
            bus=bus, game_id=game_id, cancel_token=cancel_token,
            settings_provider=settings_provider,
        )
        game = game_provider() if game_provider is not None else None
        calm_from = None
        if live and (raw_depth is None or _is_quiet(board, parsed) or _is_sacrifice(board, parsed)):
            # live: toward the max unless the model asked for less on a forcing
            # move; what punishes a quiet move, or pays for a sacrifice, shows
            # up late. A calm position stops from the asked depth on, deeper
            # than the move's refutation; a sacrifice or an unstable move never.
            if not (full or _is_sacrifice(board, parsed) or cache.unstable(board, parsed)):
                calm_from = max(depth, SEARCH_DEPTH, (cache.refuted_depth(board, parsed) or 0) + 1)
                if calm_from >= max_depth:
                    calm_from = None
            depth = max_depth
            limit = chess.engine.Limit(depth=depth)
        log.info("recommend %s: live=%s depth=%s calm from %s", san, live, depth, calm_from)
        refuted_before = cache.refuted(board, parsed) is not None
        if full:
            cache.drop_calm(board)
        cache.recheck(board, parsed, depth)

        try:
            searched = None
            final = live and depth >= max_depth
            if final:
                # at max depth a move outside the top lines is beaten by the
                # best: no search of the move on its own
                lines, cancelled = await cache.get_or_search_lines(
                    engine_launcher, board.copy(stack=False), limit, _MIN_LINES,
                    forceable=True, calm_from=calm_from, **search_kw,
                )
                if not cancelled and cache.calm(board) and (
                    cache.unstable(board, parsed)
                    or cache.unstable(board, _best_move(cache.settled(board)))
                    or settled_now() is None
                ):
                    # the calm stop can't answer for this move: the full check
                    cache.drop_calm(board)
                    lines, cancelled = await cache.get_or_search_lines(
                        engine_launcher, board.copy(stack=False), limit, _MIN_LINES,
                        forceable=True, **search_kw,
                    )
                if cancelled:
                    return {_CANCELLED_KEY: True}
                if (settled := settled_now()) is not None:
                    return settled_pick(*settled)
                top = [i for i in lines if i.get(_PV_KEY)]
                best = top[0][_PV_KEY][0] if top else None
                # a search of the move alone, as deep as these lines, rating it
                # above the best: the move gets its own search instead of the
                # swap (a shallower one never overrules them)
                lines_depth = (top[0].get(_DEPTH_KEY) or depth) if top else depth
                alone = cache.known(board, parsed, lines_depth, stable=False)
                alone_cp = _mover_cp(alone.get(_SCORE_KEY), board.turn) if alone else None
                top_cp = _mover_cp(top[0].get(_SCORE_KEY), board.turn) if top else None
                if (
                    best is not None and parsed not in [i[_PV_KEY][0] for i in top]
                    and not repeats_ahead(board.san(best))
                    and not cache.unstable(board, parsed)
                    and not (alone_cp is not None and top_cp is not None and alone_cp >= top_cp)
                ):
                    log.info(
                        "recommend %s: not in the top lines, %s is the pick", san, board.san(best),
                    )
                    notes.append(_STRONGER_NOTE.format(orig=san, san=board.san(best)))
                    searched, final_pick = take_line(top[0]), True
            blunder = None
            if searched is None:
                blunder, cancelled = await find_blunder(
                    cache, engine_launcher, board, parsed, game, limit, live=live, **search_kw,
                )
                if cancelled:
                    return {_CANCELLED_KEY: True}
                if (settled := settled_now()) is not None:
                    return settled_pick(*settled)
            if blunder is not None:
                other_info, alt = None, None
                if live and (final or fallback):
                    # the check's own best other line, read before the
                    # refutation changes the search's key (then a cache hit)
                    _, _, other_info, cancelled = await _root_lines(
                        cache, engine_launcher, board, parsed, limit, **search_kw,
                    )
                    if cancelled:
                        return {_CANCELLED_KEY: True}
                    alt = _best_move(other_info)
                if blunder is not cache.refuted(board, parsed):
                    # a searched verdict holds to its depth; the PGN's or a
                    # mate in one (no depth) at any
                    cache.refute(board, parsed, blunder, limit.depth if blunder.get(_DEPTH_KEY) else None)
                swap = final and alt is not None and not repeats_ahead(board.san(alt))
                if not fallback and not swap:
                    if play_out_record is not None:
                        play_out_record.grant_idea()
                    line = refutation_san(board, blunder)
                    reason = _REFUTED_AGAIN_REASON if refuted_before else _BLUNDER_REASON
                    return rejected(board, parsed, reason.format(line=line))
                if alt is not None:
                    note = _BLUNDER_NOTE.format(orig=san, san=board.san(alt))
                    notes.append(note + (_FINAL_NOTE if final else "") + _LINE_NOTE)
                    searched, final_pick = take_line(other_info), final
                else:
                    # refuted moves are left out: the search's best is the next pick
                    best_info, cancelled = await cache.get_or_search(
                        engine_launcher, board.copy(stack=False), limit, **search_kw,
                    )
                    if cancelled:
                        return {_CANCELLED_KEY: True}
                    best = _best_move(best_info)
                    notes.append(_BLUNDER_NOTE.format(orig=san, san=board.san(best)))
                    parsed, san = best, board.san(best)
            if searched is None and not live:
                if _slides_after(board, parsed, game):
                    # find_blunder's pair (cache hits): where the game's own
                    # line overruled the move, both sides line-checked judge it
                    cand_info, best_info, overruled, cancelled = await _checked_pair(
                        cache, engine_launcher, board, parsed, game, limit, **search_kw,
                    )
                    # cancelled: _dominance_searches answers it as ever
                    if overruled and not cancelled:
                        searched = best_info, cand_info
                if searched is None:
                    searched = await _dominance_searches(
                        cache, engine_launcher, board, parsed, limit, **search_kw,
                    )
            elif searched is None:
                best_info, cand_info, _, cancelled = await _root_lines(
                    cache, engine_launcher, board, parsed, limit, **search_kw,
                )
                if not cancelled and (settled := settled_now()) is not None:
                    return settled_pick(*settled)
                searched = None if cancelled else (best_info, cand_info)
                rival = _best_move(best_info) if searched else None
                if (
                    rival is not None and rival != parsed and final
                    and not repeats_ahead(board.san(rival))
                    and _is_dominated(parsed, best_info, cand_info, board.turn, 0)
                ):
                    # nothing deeper to search: the stronger move is the pick
                    notes.append(_STRONGER_NOTE.format(orig=san, san=board.san(rival)))
                    searched, final_pick = take_line(best_info), True
        except _SearchError as err:
            return tool_error(err.kind, err.detail)
        if searched is None:
            # Accept as-is; we couldn't finish verification.
            return accepted(board, parsed, **{_CANCELLED_KEY: True})
        best_info, cand_info = searched
        result_common: dict = {
            _DEPTH_KEY: depth,
            "candidate_score": _score_to_cp(cand_info.get(_SCORE_KEY)),
            **_engine_best_fields(board, best_info),
        }
        if _is_dominated(parsed, best_info, cand_info, board.turn, RECOMMEND_MARGIN_CP):
            if not fallback:
                if play_out_record is not None:
                    play_out_record.grant_idea()
                reason = _STRONGER_EXISTS_REASON.format(
                    san=result_common.get(_ENGINE_BEST_KEY, _UNNAMED_STRONGER_MOVE),
                )
                return rejected(board, parsed, reason, **result_common)
            result_common[_WEAKER_THAN_BEST_KEY] = True
            notes.append(_WEAKER_NOTE.format(san=san))
        if notes:
            result_common[_NOTE_KEY] = " ".join(notes)
        if parsed != model_pick:
            result_common[REPLACED_KEY] = True
        if swap_line is not None:
            result_common[LINE_KEY] = swap_line
        if final_pick:
            result_common[FINAL_KEY] = True
        return accepted(board, parsed, **result_common)

    return recommend_move


# what the model must read even when a script drops it, and its context
_MUST_READ_KEYS = (
    ERROR_KEY, _FAILED_KEY, _ERRORS_KEY, _TRUNCATED_KEY, _CANCELLED_KEY, _NOTE_KEY,
    REFUTED_KEY, REFUTATION_KEY,
)
_MUST_READ_CONTEXT_KEYS = (
    DETAIL_KEY, REASON_KEY, LINE_KEY, _LEGAL_MOVES_KEY, _PLY_KEY, _MOVE_INPUT_KEY,
)


def must_read(output: object) -> dict | None:
    """The part of a result the model must read even when a script drops
    it (an error, a failed step, a note such as a sacrifice's), with its
    context; None when there is none."""
    if not isinstance(output, dict) or not any(output.get(k) for k in _MUST_READ_KEYS):
        return None
    return {k: output[k] for k in (*_MUST_READ_KEYS, *_MUST_READ_CONTEXT_KEYS) if k in output}


_PLAY_OUT_KEPT = (
    "A failed move is not kept -- the "
    "line stays where it was, so the next call with that idea tries "
    "another move; a sacrifice, and the forcing moves after it, are kept "
    "with a note instead. "
)
_PLAY_OUT_NAMED = "Every move of a returned line may be named in prose without `report_line`."
_PLAY_OUT_CARD = (
    "One move per call, yours: the opponent's best reply comes back with "
    "the line so far. Read the reply before choosing the next move; stop "
    "an idea by not calling it again. "
    + _PLAY_OUT_KEPT
    + "Steps of different ideas may go out together as parallel "
    "calls, one step per idea. "
    + _PLAY_OUT_NAMED
)
_PLAY_OUT_SCRIPT_NOTE = (
    "One move per call, yours: the opponent's best reply comes back with "
    "the line so far. Steps of one idea may follow each other in one "
    "script: list at most 3 follow-ups for each idea, best first, and try "
    "them in order until one is kept, so a reply you did not foresee does "
    "not end the script. "
    + _PLAY_OUT_KEPT
    + _PLAY_OUT_NAMED
)


_PLAY_OUT_STEPS = (
    "Play an idea out against the opponent, one move at a time. Pass "
    "the idea (a short label: its first move and aim, e.g. 'Bb5, aim "
    "d4') and your next move in it; the first call with a new idea "
    "starts from the live position. The opponent answers with its "
    "best reply. "
)
_PLAY_OUT_ENGINE_BEST = "the engine's best move where you just moved"
_PLAY_OUT_RULES = (
    f"A move that drops your eval by more than {MARGIN_SLOT}cp "
    f"fails (failed=true) and is not kept, unless it is a sacrifice or a "
    f"forcing move after one. At most {MAX_IDEAS_SLOT} ideas "
    f"per turn, {MAX_MOVES_SLOT} of your moves each; a rejected "
    "recommendation opens room for one more idea."
)

PLAY_OUT_TOOL_SPEC = ToolSpec(
    name=PLAY_OUT_TOOL_NAME,
    description=(
        _PLAY_OUT_STEPS
        + "Returns the reply, the idea's line in SAN, its FEN, "
        f"engine_best: {_PLAY_OUT_ENGINE_BEST}, "
        "the eval before and after your move (white-POV), and drop_cp: how "
        "much your move cost you, from your side (negative: it gained). "
        + _PLAY_OUT_RULES
    ),
    script_description=_PLAY_OUT_STEPS + _PLAY_OUT_RULES,
    input_schema=object_schema(
        {
            PLAY_OUT_IDEA_KEY: string_prop(
                "The idea's label; the same label continues its line."
            ),
            MOVE_KEY: string_prop(
                "Your next move in the idea, UCI or SAN." + MOVE_NOTATION_CONSTRAINT
            ),
        },
        required=[PLAY_OUT_IDEA_KEY, MOVE_KEY],
    ),
    card=_PLAY_OUT_CARD,
    script_note=_PLAY_OUT_SCRIPT_NOTE,
    returns=(
        f"{{{PLAY_OUT_IDEA_KEY}, {MOVE_KEY}, {_REPLY_KEY}: str | None, {LINE_KEY}: SAN, "
        f"{FEN_KEY}, {_EVAL_BEFORE_KEY}, {_EVAL_AFTER_KEY}, {_DROP_KEY}?: int (your "
        "move's cost from your side; negative: it gained), "
        f"{_ENGINE_BEST_KEY}?: str ({_PLAY_OUT_ENGINE_BEST}), {_FAILED_KEY}?: True, "
        f"{REASON_KEY}?, {_NOTE_KEY}?}}; "
        f"an eval is {{{_EVAL_FIELDS_SHAPE}}}, white-POV"
    ),
)


_IDEA_EMPTY_DETAIL = "idea must be a non-empty string"
_IDEA_LIMIT_ERROR = "idea_limit"
_IDEA_LIMIT_DETAIL = (
    "no room for a new idea; continue one in play or recommend a move"
)
_IDEA_DONE_ERROR = "idea_done"
_IDEA_DONE_DETAIL = (
    "this idea has its {moves} moves; play another idea or "
    "recommend a move"
)
_LINE_OVER_ERROR = "line_over"
_LINE_OVER_DETAIL = "this idea's line has ended the game; play out another idea"
_LINE_CONTINUES_NOTE = (
    "This idea's label continues its line (`line`): your move is played after it."
)
# code mode: the move sent is the reply the line already holds
_REPLY_PLAYED_NOTE = (
    "{san} is the opponent's reply, already played in `line`: pass your own next move."
)
_STEP_FAILED_REASON = (
    "{san} drops the eval and is not kept; the line stays where it was. "
    "Replace {san} or drop the idea."
)
_FIRST_STEP_FAILED_NOTE = " A first move that failed can't be recommended."
# A finished game's mate, which _score_to_cp would render as mate 0.
_CHECKMATE_TEXT = "checkmate"


def _outcome_score(outcome: chess.Outcome) -> chess.engine.PovScore:
    """A finished game's settled score: mate given by the winner, else even."""
    if outcome.winner is None:
        return chess.engine.PovScore(chess.engine.Cp(0), chess.WHITE)
    return chess.engine.PovScore(chess.engine.MateGiven, outcome.winner)


def _step_eval(score: chess.engine.PovScore | None) -> dict:
    """play_out's eval fields: _score_to_cp, a delivered mate shown as such."""
    if score is not None and score.white().mate() == 0:
        return {_SCORE_TEXT_KEY: _CHECKMATE_TEXT}
    return _score_to_cp(score)


async def _position_search(
    cache: SearchCache,
    engine_launcher: EngineLauncher,
    board: chess.Board,
    limit: chess.engine.Limit,
    **search_kw,
) -> tuple[chess.engine.InfoDict, bool]:
    """cache.get_or_search of `board`; a finished game needs no engine and
    returns its settled score with no pv."""
    outcome = board.outcome()
    if outcome is not None:
        return {_SCORE_KEY: _outcome_score(outcome)}, False
    return await cache.get_or_search(
        engine_launcher, board.copy(stack=False), limit, **search_kw,
    )


# A listed sacrifice whose line keeps the eval: the model must not write
# it off as unsound against the numbers.
_SACRIFICE_UNPROVEN_NOTE = (
    "This idea gives material up: at depth {depth} the engine doesn't see "
    "the compensation yet, so the step is kept, not failed. Play the idea "
    "on to show it; recommend_move checks a sacrifice at full depth."
)
SACRIFICE_HOLDS_NOTE = (
    "Material is given up but the eval holds: this sacrifice has "
    "compensation here. Do not call it unsound or say it leaves nothing to show."
)


def _is_listed_sacrifice(
    board: chess.Board, first: chess.Move, situation: Situation | None,
) -> bool:
    """`first` (from the live `board`) is a sacrifice the playbook lists
    (docs/ai-playbook-spec.md, Speculative sacrifices)."""
    if situation is None:
        return False
    return board.san(first) in {san for _, san in situation.sacrifices}


def make_play_out_tool(
    engine_launcher: EngineLauncher,
    bus: EventBus,
    board_provider: BoardProvider,
    record: PlayOutRecord,
    game_id_provider: GameIdProvider | None = None,
    settings_provider: SettingsProvider | None = None,
    search_cache: SearchCache | None = None,
    situation_provider: SituationProvider | None = None,
    replay_first_step: Callable[[], bool] | None = None,
    code_mode: Callable[[], bool] | None = None,
) -> AnalyzeTool:
    """Build the `play_out` async tool: one step of an idea per call.
    `replay_first_step` (True in a code-mode turn): an idea's first move
    sent again, as a script run again from the top does, gets its first
    step back. `code_mode` (True in a code-mode turn): a new idea opening
    with the engine's own move takes no slot, and a step that gives
    material up and loses past the margin fails when it gives check or
    comes later in an idea that did not open with a sacrifice; the reply
    sent back as the model's own move is named as the reply, and an
    ambiguous move names the moves it may mean. The
    eval before is a search of the line's position; the search after the
    model's move gives the eval after and, as its pv[0], the opponent's
    reply -- two searches per step (more for a step that would fail: see
    _yardstick), one per ply, the post-reply search
    running as the next step's eval before (and only if that step comes).
    The eval-before search's pv[0] comes back as engine_best: the model
    gets what the search found and still decides. A cached
    search of the move alone, a ply deeper, stands in for the search after
    it. A step whose drop (mover POV) exceeds the margin cap is not kept,
    unless it gives material up or is a forcing move of an idea that
    opened with a sacrifice (searched deeper, kept with
    _SACRIFICE_UNPROVEN_NOTE; never when it walks into mate). Every
    first move tried lands in `record` with its eval after. A kept step of
    an idea that opens with a listed sacrifice (`situation_provider`), whose
    line stays within the margin cap of the live eval, carries
    SACRIFICE_HOLDS_NOTE. A move refuted in the cache fails on its
    refutation. `search_cache`: see make_analyze_tool."""
    cache = search_cache or SearchCache()

    async def play_out(input_: dict, *, cancel_token: CancelToken) -> dict:
        board = board_provider()
        if board is None:
            return tool_error(NO_LIVE_POSITION_ERROR)
        idea = input_.get(PLAY_OUT_IDEA_KEY)
        if not isinstance(idea, str) or not idea.strip():
            return tool_error(INVALID_INPUT_ERROR, _IDEA_EMPTY_DETAIL)
        raw = input_.get(MOVE_KEY)
        if not isinstance(raw, str) or not raw.strip():
            return tool_error(INVALID_INPUT_ERROR, MOVE_EMPTY_DETAIL)
        line = record.line(idea, board)
        if replay_first_step is not None and replay_first_step() and line.moves and (
            (kept := record.first_step(idea)) is not None
            and parse_move_reporting(board, raw)[0] == line.moves[0]
        ):
            return dict(kept)
        if line.board.is_game_over():
            return tool_error(_LINE_OVER_ERROR, _LINE_OVER_DETAIL)
        caps = _caps(settings_provider)
        # Kept moves alternate the model's and the reply: own moves round up.
        if (len(line.moves) + 1) // PLIES_PER_MOVE >= caps.max_moves:
            return tool_error(_IDEA_DONE_ERROR, _IDEA_DONE_DETAIL.format(moves=caps.max_moves))
        strict = code_mode is not None and code_mode()
        move, kind, detail = parse_move_reporting(line.board, raw, name_ambiguous=strict)
        opening = move if move is not None and not line.moves else None
        free = strict and opening is not None and opening == record.engine_best
        if not free and not record.has_room(idea, opening):
            return tool_error(_IDEA_LIMIT_ERROR, _IDEA_LIMIT_DETAIL)
        if move is None:
            # a step kept without a reply leaves the line on the opponent's turn
            own_turn = line.board.turn == board.turn
            err = _move_error(line.board, raw, kind, detail) if own_turn else tool_error(kind, detail)
            err[FEN_KEY] = line.board.fen()
            if line.moves:
                # the model may think the label restarts the idea
                err[LINE_KEY] = _numbered_san(board, line.moves)
                err[_NOTE_KEY] = _LINE_CONTINUES_NOTE
                if strict and own_turn and (reply := _reply_sent_back(line, raw)):
                    err[_NOTE_KEY] = _REPLY_PLAYED_NOTE.format(san=reply)
            return err
        mover = line.board.turn
        after = line.board.copy()
        after.push(move)

        refuted = cache.refuted(line.board, move)
        max_depth = _max_depth(settings_provider)
        base_depth = min(caps.depth, max_depth)
        # every step of an idea that opens with a sacrifice is searched like
        # a quiet move: what the sacrifice is for shows up late. The
        # sacrifice and the forcing moves after it are kept on a drop.
        opened = bool(line.moves) and _is_sacrifice(board, line.moves[0])

        def is_sacrifice(m: chess.Move) -> bool:
            return _is_sacrifice(line.board, m) or (opened and not _is_quiet(line.board, m))

        def step_limit(m: chess.Move) -> chess.engine.Limit:
            return chess.engine.Limit(depth=(
                min(base_depth + QUIET_EXTRA_DEPTH, max_depth) if is_sacrifice(m) or opened
                else _quiet_depth(line.board, m, base_depth, max_depth)
            ))

        sacrifice = is_sacrifice(move)
        limit = step_limit(move)
        game_id = (game_id_provider() if game_id_provider else None) or _ANALYZE_GAME_ID_FALLBACK
        await _publish_search_start(bus, game_id)
        search_kw = dict(
            bus=bus, game_id=game_id, cancel_token=cancel_token,
            settings_provider=settings_provider,
        )
        # A search of the live position paints the engine's best on the
        # board: name it in the panel. Later steps search off the board.
        report = skip_progress if line.moves else report_progress
        try:
            finish = await report(PROGRESS_ENGINE_BEST, {_DEPTH_KEY: limit.depth})
            before_info, cancelled = await _position_search(
                cache, engine_launcher, line.board, limit, **search_kw,
            )
            if not cancelled:
                await finish(_step_result(line.board, before_info))

            async def searched_after(m: chess.Move) -> tuple[dict, bool]:
                """The position after `m`, searched as `m`'s own step would
                be, or as deep as this one. A search of `m` alone a ply deeper stands in for it (the
                same line, one ply on) -- not for a finished game: its eval
                comes from the board."""
                nxt = line.board.copy()
                nxt.push(m)
                # never shallower than the step it measures
                lim = chess.engine.Limit(depth=max(step_limit(m).depth, limit.depth))
                known = (
                    cache.known(line.board, m, (lim.depth or 0) + 1)
                    if not nxt.is_game_over() else None
                )
                if known is not None:
                    return {**known, _PV_KEY: (known.get(_PV_KEY) or [])[1:]}, False
                return await _position_search(cache, engine_launcher, nxt, lim, **search_kw)

            if refuted is not None:
                after_info = {**refuted, _PV_KEY: (refuted.get(_PV_KEY) or [])[1:]}
            elif not cancelled:
                after_info, cancelled = await searched_after(move)
        except _SearchError as err:
            return tool_error(err.kind, err.detail)
        if cancelled:
            return {_CANCELLED_KEY: True}
        record.admit(idea, opening, free=free)

        before = before_info.get(_SCORE_KEY)
        after_score = after_info.get(_SCORE_KEY)
        after_cp = _mover_cp(after_score, mover)
        if not line.moves:
            record.note_first_move(move, after_cp)
        reply = _best_move(after_info)
        if reply is not None and reply not in after.legal_moves:
            reply = None
        step = [move] if reply is None else [move, reply]
        out: dict = {
            PLAY_OUT_IDEA_KEY: idea.strip(),
            MOVE_KEY: line.board.san(move),
            _REPLY_KEY: after.san(reply) if reply is not None else None,
            LINE_KEY: _numbered_san(board, line.moves + step),
            _EVAL_BEFORE_KEY: _step_eval(before),
            _EVAL_AFTER_KEY: _step_eval(after_score),
        }
        if (best := _engine_best_san(line.board, before_info)) is not None:
            out[_ENGINE_BEST_KEY] = best
            if not line.moves:
                record.engine_best = _best_move(before_info)

        def note_step(*, held: bool) -> None:
            if line.moves:
                record.note_step(line.moves[0], out[MOVE_KEY], move.uci(), held=held)

        if refuted is not None:
            out[_FAILED_KEY] = True
            out[REASON_KEY] = _BLUNDER_REASON.format(line=refutation_san(line.board, refuted))
            out[FEN_KEY] = line.board.fen()
            note_step(held=False)
            return out
        before_cp = _mover_cp(before, mover)
        drop = before_cp - after_cp if before_cp is not None and after_cp is not None else None
        # walking into mate is no sacrifice
        if (
            drop is not None and drop > caps.margin_cp
            and (not sacrifice or _mate_sign(after_score, mover) < 0)
        ):
            # the search of this position is shallower than the one after
            # the move, and fails every move, the best included: measure
            # again from the best known one ply on
            siblings = record.first_move_cps(
                lambda m: m != move and cache.refuted(line.board, m) is None,
            ) if not line.moves else []
            try:
                yard, cancelled = await _yardstick(
                    cache, engine_launcher, line.board, move, before_info, after_cp,
                    caps.margin_cp, limit, searched_after, siblings, **search_kw,
                )
            except _SearchError as err:
                return tool_error(err.kind, err.detail)
            if cancelled:
                return {_CANCELLED_KEY: True}
            drop = yard - after_cp
            out[_EVAL_BEFORE_KEY] = _score_to_cp(_mover_score(yard, mover))
        if drop is not None:
            out[_DROP_KEY] = drop
        if drop is not None and drop > caps.margin_cp:
            # walking into mate is no sacrifice; in code mode neither is a
            # check the deeper search still finds losing, nor one inside a
            # quiet idea
            if not sacrifice or _mate_sign(after_score, mover) < 0 or (
                strict and _is_sacrifice(line.board, move)
                and (line.board.gives_check(move) or (bool(line.moves) and not opened))
            ):
                out[_FAILED_KEY] = True
                out[REASON_KEY] = _STEP_FAILED_REASON.format(san=out[MOVE_KEY]) + (
                    "" if line.moves else _FIRST_STEP_FAILED_NOTE
                )
                out[FEN_KEY] = line.board.fen()
                note_step(held=False)
                return out
            out[_NOTE_KEY] = _SACRIFICE_UNPROVEN_NOTE.format(
                depth=after_info.get(_DEPTH_KEY) or limit.depth,
            )
        if not line.moves:
            record.note_survivor(move)
        note_step(held=True)
        if reply is not None:
            after.push(reply)
        record.keep(idea, _IdeaLine(after, line.moves + step))
        out[FEN_KEY] = after.fen()
        first = line.moves[0] if line.moves else move
        situation = situation_provider() if situation_provider is not None else None
        if after_cp is not None and _is_listed_sacrifice(board, first, situation):
            # The live search ran on this idea's first step, a capture: a
            # cache hit at the base depth.
            try:
                root_info, _ = await _position_search(
                    cache, engine_launcher, board, chess.engine.Limit(depth=base_depth),
                    **search_kw,
                )
            except _SearchError:
                if not line.moves:
                    record.keep_first_step(idea, out)
                return out
            root_cp = _mover_cp(root_info.get(_SCORE_KEY), mover)
            if root_cp is not None and root_cp - after_cp <= caps.margin_cp:
                out[_NOTE_KEY] = SACRIFICE_HOLDS_NOTE
        if not line.moves:
            record.keep_first_step(idea, out)
        return out

    return play_out


@dataclass(slots=True)
class AimTest:
    """What one delegate red-teams: the move under test (legal in the live
    position), the aim it works toward (SAN/UCI, legal later if at all), and
    how many replies test_aim has tried against it."""
    move: chess.Move
    aim: str
    replies: int = 0
    # reply -> its result: the same reply again (SAN, then UCI) is free
    tested: dict[chess.Move, dict] = field(default_factory=dict)


# The in-flight delegate's AimTest, or None outside one.
AimProvider = Callable[[], AimTest | None]

# Move-number / continuation prefix on an aim ('7.d4', '7...d5', '...d5').
_MOVE_NUMBER_PREFIX_RE = re.compile(rf"^\s*{MOVE_NUMBER_PATTERN}?\s*")
_UCI_MOVE_RE = re.compile(r"[a-h][1-8][a-h][1-8][qrbn]?")
# chess.SAN_REGEX leaves castling out (parse_san special-cases it).
_CASTLING_RE = re.compile(r"(?:O-O(?:-O)?|0-0(?:-0)?)[+#]?")


def normalize_aim(raw: str) -> str | None:
    """`raw` as one bare SAN/UCI move ('7.d4' -> 'd4'), or None when it
    isn't shaped like a move. Shape only: an aim is legal later, not now."""
    aim = _MOVE_NUMBER_PREFIX_RE.sub("", raw).strip()
    if any(r.fullmatch(aim) for r in (_UCI_MOVE_RE, _CASTLING_RE)) or chess.SAN_REGEX.match(aim):
        return aim
    return None


_TEST_AIM_CARD = (
    "One reply per call; a reply that scores more than "
    f"{MARGIN_SLOT}cp below the opponent's best comes back unsound "
    "and tests nothing. refuted=true: after this reply the aim "
    "never becomes playable along the line -- one refutation settles the "
    "verdict. weaker_aim=true: forcing the aim falls short of the line's own "
    "stronger moves; the idea holds, via the line. untested=true: the "
    "line ended too soon to judge the aim; try another reply. A line that "
    "mates for the side that played the move holds. Cite `line` in SAN."
)


TEST_AIM_TOOL_SPEC = ToolSpec(
    name=TEST_AIM_TOOL_NAME,
    description=(
        "Test an opponent reply against the move under test and its aim. "
        "The move and the reply are played and the engine continues the "
        f"line; at each of the next {AIM_HORIZON} moves of the side that "
        "played the move where the aim is legal, the aim is forced and "
        "scored against the line. Returns `sound` (the reply is near the "
        "opponent's best), the `line` in SAN, and `refuted`. Up to "
        f"{VERIFIER_MAX_REPLIES} replies per move under test."
    ),
    input_schema=object_schema(
        {
            _REPLY_KEY: string_prop(
                "The opponent's reply to the move under test, UCI or SAN."
                + MOVE_NOTATION_CONSTRAINT
            ),
        },
        required=[_REPLY_KEY],
    ),
    card=_TEST_AIM_CARD,
    returns=(
        f"{{{_REPLY_KEY}: SAN, {SOUND_KEY}?: bool, {LINE_KEY}?: SAN str, {REFUTED_KEY}?: bool, "
        f"{_AIM_AT_KEY}?, {_WEAKER_AIM_KEY}?: True, {UNTESTED_KEY}?: True, {REASON_KEY}?, "
        f"{_CANCELLED_KEY}?: True}}"
    ),
)


_NO_AIM_ERROR = "no_move_under_test"
_REPLIES_SPENT_ERROR = "replies_spent"
_REPLIES_SPENT_DETAIL = (
    f"{VERIFIER_MAX_REPLIES} replies tested; give the verdict now"
)
_REPLY_EMPTY_DETAIL = "reply must be a non-empty string"
_UNSOUND_REASON = (
    "unsound reply: the opponent has a stronger one; test that instead."
)
_AIM_NEVER_LEGAL_REASON = "{aim} never becomes playable along the line."
_AIM_FALLS_SHORT_REASON = (
    "forcing {aim} falls short of the line: its own moves are stronger, "
    "and the idea holds via them."
)
_LINE_MATES_REASON = "the line mates: the idea wins outright, whatever the aim."
_AIM_UNTESTED_REASON = (
    "untested: the line ends before the aim could become playable; try "
    "another reply."
)


@dataclass(slots=True)
class _AimWalk:
    """What _aim_attempts saw along the free line."""
    walked: list[chess.Move] = field(default_factory=list)
    # The aim was legal at some tested-side move.
    legal: bool = False
    # Best forced attempt: (mover cp, the aim in numbered SAN).
    best: tuple[int, str] | None = None
    # Every AIM_HORIZON move was read, or the game ended on the line: the
    # line had its say. False when it stopped short.
    complete: bool = False
    cancelled: bool = False


async def _aim_attempts(
    cache: SearchCache,
    engine_launcher: EngineLauncher,
    node: chess.Board,
    free_line: list[chess.Move],
    aim: str,
    limit: chess.engine.Limit,
    **search_kw,
) -> _AimWalk:
    """Walk `free_line` from `node` (the tested side to move) over up to
    AIM_HORIZON of that side's moves; at each where `aim` is legal, search
    it forced and keep the best attempt."""
    mover = node.turn
    node = node.copy()
    walk = _AimWalk()
    for own_move in range(AIM_HORIZON):
        if node.is_game_over():
            walk.complete = True
            return walk
        aim_move = parse_move_canonical(node, aim)
        if aim_move is not None:
            walk.legal = True
            info, cancelled = await cache.get_or_search(
                engine_launcher, node.copy(stack=False), limit,
                root_moves=[aim_move], **search_kw,
            )
            if cancelled:
                walk.cancelled = True
                return walk
            cp = _mover_cp(info.get(_SCORE_KEY), mover)
            if cp is not None and (walk.best is None or cp > walk.best[0]):
                walk.best = (cp, _numbered_san(node, [aim_move]))
        if own_move == AIM_HORIZON - 1:
            walk.complete = True
            return walk
        pair = free_line[len(walk.walked):len(walk.walked) + PLIES_PER_MOVE]
        if len(pair) < PLIES_PER_MOVE:
            return walk
        for move in pair:
            if move not in node.legal_moves:
                return walk
            node.push(move)
            walk.walked.append(move)
    return walk


def make_test_aim_tool(
    engine_launcher: EngineLauncher,
    bus: EventBus,
    board_provider: BoardProvider,
    aim_provider: AimProvider,
    game_id_provider: GameIdProvider | None = None,
    settings_provider: SettingsProvider | None = None,
    search_cache: SearchCache | None = None,
) -> AnalyzeTool:
    """Build the verifier's `test_aim` async tool for the in-flight
    delegate's AimTest (`aim_provider`). Plays the move under test and the
    reply; the reply is sound when within the margin cap of the
    opponent's best (one search, cached across replies, plus the reply's
    own). The reply's search pv past the reply is the free line; the aim
    is forced at each of the tested side's moves on it (see _aim_attempts)
    and its best attempt scored against the line's eval. Refuted: the aim
    is legal nowhere on the full horizon, or its best attempt trails by
    more than the margin cap (the branch and the line root search
    different depths at that node, so the tighter margin would be noise).
    Untested: the line ends short with the aim never legal. A line on
    which the tested side mates holds, whatever the aim. All at
    the play_out depth cap. `search_cache`: see make_analyze_tool."""
    cache = search_cache or SearchCache()

    async def test_aim(input_: dict, *, cancel_token: CancelToken) -> dict:
        board = board_provider()
        if board is None:
            return tool_error(NO_LIVE_POSITION_ERROR)
        test = aim_provider()
        if test is None or test.move not in board.legal_moves:
            return tool_error(_NO_AIM_ERROR)
        raw = input_.get(_REPLY_KEY)
        if not isinstance(raw, str) or not raw.strip():
            return tool_error(INVALID_INPUT_ERROR, _REPLY_EMPTY_DETAIL)
        after = board.copy()
        after.push(test.move)
        reply, kind, detail = parse_move_reporting(after, raw)
        if (tested := test.tested.get(reply)) is not None:
            return tested
        if test.replies >= VERIFIER_MAX_REPLIES:
            return tool_error(_REPLIES_SPENT_ERROR, _REPLIES_SPENT_DETAIL)
        if reply is None:
            return {**tool_error(kind, detail), FEN_KEY: after.fen()}
        test.replies += 1

        caps = _caps(settings_provider)
        limit = chess.engine.Limit(depth=min(caps.depth, _max_depth(settings_provider)))
        game_id = (game_id_provider() if game_id_provider else None) or _ANALYZE_GAME_ID_FALLBACK
        await _publish_search_start(bus, game_id)
        search_kw = dict(
            bus=bus, game_id=game_id, cancel_token=cancel_token,
            settings_provider=settings_provider,
        )
        out: dict = {_REPLY_KEY: after.san(reply)}
        try:
            searched = await _dominance_searches(
                cache, engine_launcher, after, reply, limit, progress=False, **search_kw,
            )
            if searched is None:
                return {**out, _CANCELLED_KEY: True}
            best_info, reply_info = searched
            # the play_out depth is too shallow for the recommend margin
            if _is_dominated(reply, best_info, reply_info, after.turn, caps.margin_cp):
                test.tested[reply] = {**out, SOUND_KEY: False, REASON_KEY: _UNSOUND_REASON}
                return test.tested[reply]
            node = after.copy()
            node.push(reply)
            pv = reply_info.get(_PV_KEY) or []
            free_line = list(pv[1:]) if pv and pv[0] == reply else []
            walk = await _aim_attempts(
                cache, engine_launcher, node, free_line, test.aim, limit, **search_kw,
            )
        except _SearchError as err:
            return tool_error(err.kind, err.detail)
        if walk.cancelled:
            return {**out, _CANCELLED_KEY: True}

        line_score = reply_info.get(_SCORE_KEY)
        line_cp = _mover_cp(line_score, board.turn)
        # The line mates for the tested side: the idea won outright, no aim
        # needs to come.
        line_mate = line_score.pov(board.turn).mate() if line_score is not None else None
        mates = line_mate is not None and line_mate > 0
        falls_short = (
            walk.best is not None and line_cp is not None
            and walk.best[0] < line_cp - caps.margin_cp
        )
        # A line that stops short with the aim never legal says nothing
        # about the aim: the missing moves might have allowed it.
        untested = not mates and not walk.legal and not walk.complete
        out.update({
            SOUND_KEY: True,
            LINE_KEY: _numbered_san(board, [test.move, reply, *walk.walked]),
            REFUTED_KEY: not mates and not untested and not walk.legal,
        })
        if walk.best is not None:
            out[_AIM_AT_KEY] = walk.best[1]
        if mates:
            out[REASON_KEY] = _LINE_MATES_REASON
        elif untested:
            out[UNTESTED_KEY] = True
            out[REASON_KEY] = _AIM_UNTESTED_REASON
        elif not walk.legal:
            out[REASON_KEY] = _AIM_NEVER_LEGAL_REASON.format(aim=test.aim)
        elif falls_short:
            out[_WEAKER_AIM_KEY] = True
            out[REASON_KEY] = _AIM_FALLS_SHORT_REASON.format(aim=test.aim)
        test.tested[reply] = out
        return out

    return test_aim


def make_recommend_verifier(
    engine_launcher: EngineLauncher,
    bus: EventBus,
    board_provider: BoardProvider,
    game_id_provider: GameIdProvider | None = None,
    settings_provider: SettingsProvider | None = None,
    search_cache: SearchCache | None = None,
):
    """Build the end-of-turn recommend-verifier. Returns a callable that
    runs a searchmoves-restricted deep search on the recommended move
    and returns a payload dict (or None on failure). The coordinator
    emits the `ai_recommendation` event through its own _emit so the
    payload gets a seq stamp and lands in the replay buffer.
    `search_cache`: see make_analyze_tool."""
    cache = search_cache or SearchCache()

    async def verify(
        move: chess.Move, depth: int | None, cancel_token: CancelToken,
    ) -> dict | None:
        board = board_provider()
        if board is None or move not in board.legal_moves:
            return None
        game_id = (game_id_provider() if game_id_provider else None) or _ANALYZE_GAME_ID_FALLBACK
        # Verify at least the verification floor deep, going deeper if the
        # model asked for more -- never shallower. Clamped to the cap.
        requested = int(depth) if depth else 0
        floor = _verification_depth(settings_provider)
        d = min(max(requested, floor), _max_depth(settings_provider))
        limit = chess.engine.Limit(depth=d)
        try:
            last_info, _cancelled = await cache.get_or_search(
                engine_launcher, board.copy(stack=False), limit,
                bus=bus, game_id=game_id, cancel_token=cancel_token,
                root_moves=[move],
                settings_provider=settings_provider,
            )
        except _SearchError:
            return None
        payload: dict = {
            _UCI_KEY: move.uci(),
            _SAN_KEY: board.san(move),
        }
        payload.update(_score_to_cp(last_info.get(_SCORE_KEY)))
        depth = last_info.get(_DEPTH_KEY)
        if depth is not None:
            payload[_DEPTH_KEY] = depth
        pv = _pv_to_uci(board, last_info.get(_PV_KEY))
        if pv:
            payload[_PV_KEY] = pv
            payload["pv_uci"] = pv
        return payload

    return verify
