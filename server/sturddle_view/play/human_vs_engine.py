"""Human vs engine driver, on top of python-chess's async UCI interface.

Skips the tournament manager and proxy entirely. Streams engine info (depth,
score, PV, NPS), clock ticks, and game state onto the same event bus the
tournament path uses.
"""
from __future__ import annotations

import asyncio
import datetime
import logging
import time
import uuid
from dataclasses import asdict, dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING

import chess
import chess.engine

from .._atomic import atomic_write_text
from ..chess.board import board_from, moves_san as _moves_san, side_to_move
from ..chess.pgn_build import build_pgn
from ..chess.pgn_tags import (
    TAG_BLACK,
    TAG_DATE,
    TAG_EVENT,
    TAG_SITE,
    TAG_WHITE,
    UNKNOWN_TAG_VALUE,
)
from ..chess.results import (
    DRAW,
    SIDE_BLACK,
    SIDE_WHITE,
    UNKNOWN_RESULT,
    UNKNOWN_TERMINATION,
    UNTERMINATED,
    loser_result,
)
from ..config import (
    AI_ENABLED_KEY,
    ANALYSIS_MULTIPV_KEY,
    AUTO_CLAIM_DRAWS_KEY,
    DEFAULT_TC_INCREMENT_SECONDS,
    DEFAULT_TC_INITIAL_SECONDS,
    ENGINE_SYZYGY_PATH_KEY,
    EVAL_POV_HUMAN,
    HVE_DIFFICULTY_KEY,
    HVE_DIFFICULTY_MAX,
    PGN_AUTOSAVE_KEY,
    PGN_DIR_KEY,
    _DEFAULT_ANALYSIS_MULTIPV,
    _DEFAULT_HVE_DEFICIT_RELIEF_CAP,
    _DEFAULT_HVE_DEFICIT_RELIEF_GAIN,
    _DEFAULT_HVE_REMOVAL_STEP,
    _DEFAULT_HVE_SCORE_CLAMP_CP,
    _DEFAULT_HVE_SWEEP_BUDGET_SECONDS,
    _DEFAULT_HVE_SWEEP_MOVETIME_SECONDS,
    _DEFAULT_HVE_SWEEP_MULTIPV,
    _DEFAULT_HVE_WINPROB_DROP_CAP,
    _DEFAULT_HVE_WINPROB_SCALE_CP,
)
from ..engines import UCI_OPT_OWNBOOK, multipv_cap
from ..env_utils import env_float
from ..error_detail import ERROR_KEY
from ..events import (
    EVT_BOARD_UPDATE,
    EVT_CLOCK_TICK,
    EVT_ENGINE_INFO,
    EVT_ENGINE_SEARCH_START,
    EVT_GAME_RESULT,
    EVT_SYSTEM,
    Event,
    EventBus,
)
from .canonical_hash import FMT_FEN, FMT_PGN, canonical_hash
from .chess_clock import ChessClock, TimeControl
from .difficulty import (
    DIFFICULTY_UNAVAILABLE_ERROR,
    PROBE_DEPTH,
    PROBE_FEN,
    PROBE_MOVETIME_SECONDS,
    PROBE_MOVE_UCI,
    candidate_pool,
    mover_cp,
)
from .engine_analysis import (
    RunClock,
    eval_pov_mode,
    global_engine_defaults,
    log_spawn_failure,
    make_analysis_supervisor,
    resolve_eval_pov_white_or_stm,
    spawn_analysis_engine,
)
from .engine_info_pump import publish_engine_info, pump_engine_info
from .engine_supervisor import EngineSupervisor
from .game_store import DEFAULT_PLAYER_NAME, GameState, GameStore
from .import_position import explain_invalid, parse_fen
from .mode import Mode, ModeConflictError, Op
from .opening_lines import BookRef, book_reply
from .playbook import Situation, classify
from .playbook_catalog import default_catalog
from .tablebase import TablebaseProber

if TYPE_CHECKING:
    from ..engines import ResolvedLaunch
    from ..recent_imports import RecentImports

log = logging.getLogger(__name__)

CLOCK_TICK_INTERVAL = 0.25  # seconds
# How often a long off-clock sweep search re-zeroes the engine's turn stopwatch.
_MIN_SWEEP_CLOCK_HOLD_SECONDS = 0.01
_SWEEP_CLOCK_HOLD_SECONDS = env_float(
    "SV_HVE_SWEEP_CLOCK_HOLD_S", 0.05, min_value=_MIN_SWEEP_CLOCK_HOLD_SECONDS,
)
_INFO_PV = "pv"
_INFO_SCORE = "score"
_INFO_DEPTH = "depth"
_INFO_MULTIPV = "multipv"
# On a replayed row: Search Lines only, not the board (no live search to draw).
_INFO_TABLE_ONLY = "table_only"
# MultiPV rank of the best line; infos without a rank are single-PV.
_BEST_RANK = 1
_INFO_BOUNDS = ("lowerbound", "upperbound")
# How long a stopped analysis may take to wind down before its task is cancelled.
_ANALYSIS_STOP_GRACE_SECONDS = env_float("SV_ANALYSIS_STOP_GRACE_S", 2.0, min_value=0.0)
# A takeback on the human's turn undoes the engine's reply and the human's move.
_FULL_MOVE_PLIES = 2

_NO_ACTIVE_GAME = "no active game"
_NO_LIVE_GAME = "no live game to clone"
_GAME_IS_OVER = "game is over"
_NOTHING_TO_TAKE_BACK = "nothing to take back"

# PGN Termination values. Claimable draws reuse python-chess's names.
_TERM_NORMAL = "normal"
_TERM_RESIGNATION = "resignation"
_TERM_TIME_FORFEIT = "time_forfeit"
_TERM_THREEFOLD = chess.Termination.THREEFOLD_REPETITION.name.lower()
_TERM_FIFTY_MOVES = chess.Termination.FIFTY_MOVES.name.lower()

# Wire keys shared by several event/status payloads (and api/game responses).
VIEWING_KEY = "viewing"
FEN_KEY = "fen"
_RESULT_KEY = "result"
_TERMINATION_KEY = "termination"
_TURN_KEY = "turn"
_ANALYZING_KEY = "analyzing"
_AI_ANALYSIS_KEY = "ai_analysis"
_ENGINE_ANALYSIS_ELAPSED_KEY = "engine_analysis_elapsed_ms"
_VIEW_HASH_KEY = "view_hash"
_VIEW_SUMMARY_KEY = "view_summary"
_IN_PROGRESS_KEY = "in_progress"
_PLAY_GAME_ID_KEY = "play_game_id"
_ERR_ENGINE_TERMINATED = "engine_terminated"

_PGN_SITE = "Sturddle View"
_PGN_EVENT_PLAY = f"{_PGN_SITE} -- Human vs Engine"
_PGN_DATE_FORMAT = "%Y.%m.%d"
_PGN_SUFFIX = ".pgn"
_FILE_TIMESTAMP_FORMAT = "%Y%m%d-%H%M%S"
_FILENAME_SAFE_CHARS = "-_"


@dataclass
class ViewModeParams:
    start_fen: str | None
    moves_uci: list[str]
    clock_history: list[tuple[float | None, float | None]] | None
    final_white_time: float | None = None
    final_black_time: float | None = None
    white_name: str | None = None
    black_name: str | None = None
    eval_history: list[dict | None] | None = None
    comments: list[str | None] | None = None
    root_comment: str | None = None
    pgn_result: str | None = None
    pgn_termination: str | None = None
    view_hash: str | None = None
    view_summary: dict | None = None
    # Verbatim import text (PGN or FEN). When set, get_pgn_text() can
    # return this directly to avoid any re-serialization loss. Treated as
    # write-once on the HVE side -- see _view_original_text.
    view_original_text: str | None = None


class WouldLeaveError(Exception):
    """A position-changed edit commit would leave the live game; the
    caller must confirm and resend with ``leave=True``."""


class EditChange(Enum):
    """What commit_edit changed; the API dispatches the recents write on it."""
    FEN = "fen"
    COMMENT = "comment"
    NONE = "none"


@dataclass(frozen=True, slots=True)
class EditCommit:
    game_id: str
    changed: EditChange
    # COMMENT: the regenerated PGN. COMMENT and FEN: the new view's content
    # hash and summary, which its recents row must match.
    pgn_text: str | None = None
    view_hash: str | None = None
    summary: dict | None = None


@dataclass(eq=False)
class GameBundle:
    """The coherent 'current game': `mode` plus the position and the
    mode-specific payload that must stay consistent with it.

    Held as HumanVsEngine._game, the single unit grouping `mode` with its
    payload so the two cannot describe different games. Today it is mutated
    field-by-field via the _bundle_prop delegators.

    eq=False: identity equality only -- the generated __eq__ would deep-compare
    Board/ChessClock (and null __hash__). Defaults are the idle/no-game state."""
    mode: Mode = Mode.PLAY
    board: chess.Board | None = None
    # FEN before any moves on board.move_stack -- None for startpos games.
    # In view mode the board is rebuilt from view_full_moves[:view_cursor].
    start_fen: str | None = None
    game_id: str | None = None
    # Wall-clock start, for stable PGN filenames across autosaves.
    game_started_wall: float | None = None
    human_white: bool = True
    player_name: str = DEFAULT_PLAYER_NAME
    clock: ChessClock = field(
        default_factory=lambda: ChessClock(
            TimeControl(DEFAULT_TC_INITIAL_SECONDS, DEFAULT_TC_INCREMENT_SECONDS),
        )
    )
    # play payload (PLAY/PAUSED). eval_history matches move_stack length, one
    # entry per pushed move (None for human plies); popped on take-back.
    eval_history: list[dict | None] = field(default_factory=list)
    # Populated only when the play game was forked from a view position
    # (play_from_here) carrying commentary, so it survives into exports.
    play_comments: list[str | None] | None = None
    play_root_comment: str | None = None
    # view payload (VIEWING/EDITING)
    view_cursor: int = 0  # 0..len(view_full_moves) inclusive
    view_full_moves: list[chess.Move] = field(default_factory=list)
    view_clock_history: list[tuple[float | None, float | None]] = field(default_factory=list)
    view_final_white: float | None = None
    view_final_black: float | None = None
    view_white_name: str | None = None
    view_black_name: str | None = None
    view_eval_history: list[dict | None] | None = None
    view_comments: list[str | None] | None = None
    view_root_comment: str | None = None
    view_pgn_result: str | None = None
    view_pgn_termination: str | None = None
    view_hash: str | None = None
    view_summary: dict | None = None
    # Verbatim imported bytes, set once in enter_view_mode; served by
    # get_pgn_text when state hasn't diverged.
    view_original_text: str | None = None
    view_edited: bool = False  # True once diverged from view_original_text
    # mode to restore when leaving ANALYZING
    pre_analysis_mode: Mode = Mode.PLAY
    # ANALYZING is AI-driven, not the engine's go-infinite. Fixed at start:
    # a later ai_enabled flip only applies to the next session.
    analysis_ai: bool = False

    def copy(self) -> GameBundle:
        """Independent copy for edit-mode stash/restore: board and the list
        fields are duplicated. Shared (safe only because edit treats them as
        immutable): scalars, the inert view clock, view_summary, and the eval
        dicts inside the eval lists."""
        return replace(
            self,
            board=self.board.copy() if self.board is not None else None,
            eval_history=list(self.eval_history),
            play_comments=None if self.play_comments is None else list(self.play_comments),
            view_full_moves=list(self.view_full_moves),
            view_clock_history=list(self.view_clock_history),
            view_eval_history=None if self.view_eval_history is None else list(self.view_eval_history),
            view_comments=None if self.view_comments is None else list(self.view_comments),
        )


def _bundle_prop(name: str) -> property:
    """Delegate a `self._<name>` attribute to the self._game bundle, so call
    sites read/write fields unchanged while the bundle stays the single unit
    grouping mode with its payload."""
    return property(
        lambda self: getattr(self._game, name),
        lambda self, value: setattr(self._game, name, value),
    )


def _fit_seed(seed: list | None, n_plies: int) -> list | None:
    """Truncate/pad a per-ply seed list to n_plies entries; None input or
    an all-None result collapses to None (caller applies its default)."""
    if seed is None:
        return None
    fitted = list(seed[:n_plies])
    fitted.extend([None] * (n_plies - len(fitted)))
    return fitted if any(x is not None for x in fitted) else None


def _same_position(a: chess.Board, b: chess.Board) -> bool:
    """Edit-commit "unchanged": piece placement, side to move and castling
    rights match. En passant and move counters are ignored -- the editor
    never writes them."""
    return (
        a.board_fen() == b.board_fen()
        and a.turn == b.turn
        and a.clean_castling_rights() == b.clean_castling_rights()
    )


def _parse_view(params: ViewModeParams) -> tuple[chess.Board, list[chess.Move]]:
    """Start board and validated moves of a view; raises RuntimeError on a
    bad FEN or an illegal move."""
    try:
        start_board = board_from(params.start_fen)
    except ValueError as e:
        raise RuntimeError(f"invalid FEN: {e}") from e
    full_moves: list[chess.Move] = []
    replay = start_board.copy()
    for uci in params.moves_uci:
        try:
            move = chess.Move.from_uci(uci)
        except ValueError as e:
            raise RuntimeError(f"invalid UCI in view moves: {uci}") from e
        if move not in replay.legal_moves:
            raise RuntimeError(f"illegal move in view: {uci}")
        full_moves.append(move)
        replay.push(move)
    return start_board, full_moves


def _ply_entry(per_ply: list | None, ply: int):
    """Entry for the move that reached ``ply`` in a per-ply list; None at
    ply 0, past the end, or when there is no list."""
    if per_ply is None or not 0 < ply <= len(per_ply):
        return None
    return per_ply[ply - 1]


def _claimable_draw(board: chess.Board) -> str | None:
    """Termination of a draw the side to move may claim, else None."""
    if board.can_claim_threefold_repetition():
        return _TERM_THREEFOLD
    if board.can_claim_fifty_moves():
        return _TERM_FIFTY_MOVES
    return None


def _outcome_termination(outcome: chess.Outcome) -> str:
    return outcome.termination.name.lower()


def _pgn_headers(event: str, white: str, black: str) -> dict[str, str]:
    return {
        TAG_EVENT: event,
        TAG_SITE: _PGN_SITE,
        TAG_DATE: datetime.date.today().strftime(_PGN_DATE_FORMAT),
        TAG_WHITE: white,
        TAG_BLACK: black,
    }


def _saved_book(state: GameState) -> BookRef | None:
    """The saved game's book; none for a non-startpos game (books are
    consulted for startpos games only) or an old save."""
    if state.book is None or state.start_fen is not None:
        return None
    return BookRef(**state.book)


def _own_book_off(engine) -> dict:
    """Per-search OwnBook off (book replies ignore searchmoves, carry no
    score), keyed by the engine's own spelling so the configured value
    cannot shadow it; python-chess restores that value afterwards."""
    opt = engine.options.get(UCI_OPT_OWNBOOK)
    return {} if opt is None else {opt.name: False}


async def _final_lines(analysis) -> dict[int, dict]:
    final: dict[int, dict] = {}
    async for info in analysis:
        if info.get(_INFO_PV) and info.get(_INFO_SCORE) is not None:
            final[info.get(_INFO_MULTIPV, _BEST_RANK)] = info
    return final


def _safe_name(name: str) -> str:
    return "".join(c if c.isalnum() or c in _FILENAME_SAFE_CHARS else "_" for c in name)


def _status_payload(
    *, in_progress: bool, viewing: bool, view_hash: str | None,
    view_summary: dict | None, analyzing: bool, play_game_id: str | None,
) -> dict:
    return {
        _IN_PROGRESS_KEY: in_progress,
        VIEWING_KEY: viewing,
        _VIEW_HASH_KEY: view_hash,
        _VIEW_SUMMARY_KEY: view_summary,
        _ANALYZING_KEY: analyzing,
        _PLAY_GAME_ID_KEY: play_game_id,
    }


def idle_status() -> dict:
    """GET /game/status before any game exists: nothing to guard."""
    return _status_payload(
        in_progress=False, viewing=False, view_hash=None, view_summary=None, analyzing=False,
        play_game_id=None,
    )


def live_hve(state) -> HumanVsEngine | None:
    """The app's HumanVsEngine, or None before the first game."""
    return getattr(state, "hve", None)


class HumanVsEngine:
    """Single-game driver. Holds one active game at a time."""

    def __init__(
        self,
        engine_path: str,
        bus: EventBus,
        openings=None,
        settings=None,
        store: GameStore | None = None,
        recents: RecentImports | None = None,
        engines=None,
    ) -> None:
        self._bus = bus
        self._openings = openings  # Optional[OpeningBook]
        self._settings = settings  # Optional[Settings]
        self._store = store
        # Optional EngineRegistry. Lets engine-only analysis resolve the
        # configured analysis engine (resolve_analysis); None -> fall back to
        # the play supervisor (test doubles that don't wire a registry).
        self._engines = engines
        # Optional RecentImports. When set, finished games are saved into
        # the imports store on game-end so they survive reloads and appear
        # in the recents dropdown. Tagged with summary["source"]="play".
        self._recents = recents
        # UCI engine session: spawn/configure/cancel/quit/swap + log fanout.
        # HVE keeps the search loops (_think_and_play, _run_analysis) and
        # only delegates process lifecycle.
        self._supervisor = EngineSupervisor(
            engine_path=engine_path, bus=bus, settings=settings,
        )
        # The coherent 'current game': groups mode with its payload so the two
        # cannot describe different games. Mutated field-by-field today.
        # View mode is a cursor-based playback whose board is rebuilt from
        # view_full_moves[:view_cursor]; edit mode is entered from view only.
        # Per-field reads/writes (self._board, self._mode, self._view_*, ...)
        # delegate here via _bundle_prop.
        self._game = GameBundle()
        self._think_task: asyncio.Task | None = None
        self._analysis = None  # active chess.engine.AnalysisResult, if any
        self._think_gen: int = 0  # search generation; bumped on cancel
        self._tick_task: asyncio.Task | None = None
        self._analysis_task: asyncio.Task | None = None
        # engine-only run time; read only while ANALYZING (AI turns time themselves)
        self._analysis_clock = RunClock()
        # Search Lines rows as the client's table holds them: one merged
        # engine_info per (depth, rank), any publisher, cleared by the same
        # rules. /game/sync re-emits them for a reload or remount.
        self._search_info: dict[tuple[int, int], dict] = {}
        self._search_game: str | None = None
        bus.observe(self._observe_search)
        # Set inside the game-end / Leaving lock by _stash_recents_payload();
        # drained after the lock by _flush_recents_save(). Carries (text,
        # summary, game_id, fork_link) so the async write happens outside the
        # critical section, with the link captured before the replacing
        # operation resets it.
        self._pending_recents_save: (
            tuple[str, dict, str, tuple[str, int] | None] | None
        ) = None
        # X-game navigation fork link. Set by play_from_here(cursor>=1):
        # (parent_game_id, fork_ply). Consumed by paths that durably save
        # the child to recents (_stash_recents_payload on game end and
        # Leaving, commit_edit via the api layer). Set by new_game (None for
        # a plain new game), so a stale link never carries forward.
        # Persisted in the crash-recovery snapshot.
        self._fork_link: tuple[str, int] | None = None
        # Live game suspended under a live clone, kept in memory for Return
        # to live (same game, no fork). Set only by _enter_live_clone;
        # cleared by its restore: navigation or an edit exit onto the last
        # ply, and Leaving (new_game, enter_view_mode).
        self._suspended_play: GameState | None = None
        # Pre-edit view bundle stashed by enter_edit_mode; restored wholesale
        # (self._game = it) by cancel_edit and the FEN-unchanged commit_edit.
        self._edit_saved_view: GameBundle | None = None
        self._tb: TablebaseProber | None = None
        # Per-game PGN book reference. Each engine turn prefix-matches the
        # moves played so far against the book's lines (book_reply); the
        # first empty pool latches _out_of_book so later turns skip the
        # lookup (takeback unlatches -- a shorter prefix can match again).
        # None when no book. Reset per new_game; restore_from re-arms it
        # from the saved game.
        self._book: BookRef | None = None
        self._out_of_book = False
        # Difficulty searchmoves probe result, cached per engine
        # process: (engine instance, honors searchmoves). A respawn is a
        # new instance, so identity comparison re-probes automatically.
        self._searchmoves_ok: tuple[object, bool] | None = None
        self._lock = asyncio.Lock()

    # Coherent-game fields delegate to the self._game bundle, so call sites
    # read/write self._<field> unchanged while the bundle stays the single
    # unit grouping mode with its payload.
    _mode = _bundle_prop("mode")
    _board = _bundle_prop("board")
    _start_fen = _bundle_prop("start_fen")
    _game_id = _bundle_prop("game_id")
    _game_started_wall = _bundle_prop("game_started_wall")
    _human_white = _bundle_prop("human_white")
    _player_name = _bundle_prop("player_name")
    _clock = _bundle_prop("clock")
    _eval_history = _bundle_prop("eval_history")
    _play_comments = _bundle_prop("play_comments")
    _play_root_comment = _bundle_prop("play_root_comment")
    _view_cursor = _bundle_prop("view_cursor")
    _view_full_moves = _bundle_prop("view_full_moves")
    _view_clock_history = _bundle_prop("view_clock_history")
    _view_final_white = _bundle_prop("view_final_white")
    _view_final_black = _bundle_prop("view_final_black")
    _view_white_name = _bundle_prop("view_white_name")
    _view_black_name = _bundle_prop("view_black_name")
    _view_eval_history = _bundle_prop("view_eval_history")
    _view_comments = _bundle_prop("view_comments")
    _view_root_comment = _bundle_prop("view_root_comment")
    _view_pgn_result = _bundle_prop("view_pgn_result")
    _view_pgn_termination = _bundle_prop("view_pgn_termination")
    _view_hash = _bundle_prop("view_hash")
    _view_summary = _bundle_prop("view_summary")
    _view_original_text = _bundle_prop("view_original_text")
    _view_edited = _bundle_prop("view_edited")
    _pre_analysis_mode = _bundle_prop("pre_analysis_mode")
    _analysis_ai = _bundle_prop("analysis_ai")

    @property
    def engine_path(self) -> str:
        return self._supervisor.engine_path

    # Derived bool views -- tests and API layer read these directly.
    # _viewing is True in VIEWING, EDITING, and ANALYZING-from-view: a
    # session that began as a view has no live game and a frozen clock,
    # and every reader of _viewing must see that.
    _VIEW_MASK = int(Mode.VIEWING | Mode.EDITING)

    @property
    def _paused(self) -> bool:
        return self._mode is Mode.PAUSED

    @property
    def _analysis_mode(self) -> bool:
        return self._mode is Mode.ANALYZING

    @property
    def _clock_running(self) -> bool:
        """Clock ticks only in live play: board present, mode is PLAY, game
        not over. Shared by republish_state (gate to start the tick) and
        _clock_event (advertises `running` to clients)."""
        return (
            self._board is not None
            and self._mode is Mode.PLAY
            and not self._board.is_game_over()
        )

    @property
    def _viewing(self) -> bool:
        if self._mode & self._VIEW_MASK:
            return True
        # ANALYZING entered from a view session must still appear as viewing
        # to _clock_event, _board_event, _persist, etc.
        return self._mode is Mode.ANALYZING and self._pre_analysis_mode is Mode.VIEWING

    @property
    def _editing(self) -> bool:
        return self._mode is Mode.EDITING

    @property
    def ai_analysis(self) -> bool:
        return self._analysis_mode and self._analysis_ai

    def _engine_analysis_elapsed_ms(self) -> int | None:
        """ms into the engine-only analysis run; None outside one."""
        if not self._analysis_mode or self._analysis_ai:
            return None
        return self._analysis_clock.elapsed_ms()

    @property
    def game_id(self) -> str | None:
        return self._game_id

    @property
    def is_live_clone(self) -> bool:
        """A view session holding a suspended live game."""
        return self._suspended_play is not None

    @property
    def live_game_id(self) -> str | None:
        """The game in progress -- playing, or suspended under a live
        clone (same id) -- or None."""
        if self.is_live_clone or (not self._viewing and self._has_game):
            return self._game_id
        return None

    @property
    def is_paused(self) -> bool:
        return self._mode is Mode.PAUSED

    @property
    def is_analyzing(self) -> bool:
        return self._mode is Mode.ANALYZING

    @property
    def is_editing(self) -> bool:
        return self._mode is Mode.EDITING

    # ----- accessors for the AI start path. Surface read-only views of
    # internals so api/_ai_kick.py doesn't reach across the abstraction.
    # Returning Optionals (vs raising) keeps the call site branchless.

    def current_board(self) -> chess.Board | None:
        return self._board

    def start_fen(self) -> str | None:
        return self._start_fen

    def book_ref(self) -> BookRef | None:
        """Per-game PGN book reference armed at new_game -- its anchor is
        the game-start cursor, unlike the live settings cursor which has
        already advanced; restored with a saved game. None when the game
        has no book."""
        return self._book

    def view_full_moves_san(self) -> list[str]:
        """Full game's moves when HVE is in view mode (or analyzing-from-
        view); empty in play mode."""
        if self._view_full_moves:
            return self._view_moves_san()
        return []

    def pre_analysis_mode(self) -> Mode | None:
        return self._pre_analysis_mode

    def engine_display_name(self) -> str | None:
        return self._engine_name

    def human_color(self) -> chess.Color:
        """Side the human plays in the live game."""
        return chess.WHITE if self._human_white else chess.BLACK

    def situation(self, our_color: chess.Color) -> Situation:
        """Playbook tags for the position under review from `our_color`'s
        point of view (docs/ai-playbook-spec.md)."""
        return classify(
            self._board, score_white=self._position_eval(), our_color=our_color,
            matchers=default_catalog().matchers,
        )

    def view_move_at(self, ply: int) -> chess.Move | None:
        """The viewed game's move from the position at `ply`; None past
        its end or outside view mode."""
        moves = self._view_full_moves
        return moves[ply] if moves and ply < len(moves) else None

    def view_eval_at(self, ply: int) -> dict | None:
        """The viewed game's recorded white-POV eval of the position at
        `ply`; None when it has none."""
        return _ply_entry(self._view_eval_history, ply)

    def _position_eval(self) -> dict | None:
        """White-POV eval dict ({cp} or {mate}) for the position under
        review: the viewed game's eval at the cursor, else the live game's
        latest engine eval. None when none is recorded."""
        if self._view_full_moves:
            return _ply_entry(self._view_eval_history, self._view_cursor)
        for entry in reversed(self._eval_history or ()):
            if entry is not None:
                return entry
        return None

    def play_side_names(self, human_white: bool) -> tuple[str, str]:
        """(white, black) display names for a play game with the given side:
        configured player name on the human side, engine label on the other.
        Same convention as the PGN export headers."""
        engine_label = self._engine_name or Path(self._engine_path).name
        if human_white:
            return self._player_name, engine_label
        return engine_label, self._player_name

    def viewed_pgn_result(self) -> str | None:
        """PGN result tag of the game currently being viewed
        ('1-0', '0-1', '1/2-1/2', '*'), or None when not in view mode."""
        return self._view_pgn_result

    def lookup_opening(self):
        """Most-specific opening reached. Covers play (live move_stack) and
        view (full PGN); returns None when no book is loaded, no moves yet,
        or no registered line matches."""
        if self._openings is not None and self._view_full_moves:
            return self._openings.lookup([m.uci() for m in self._view_full_moves])
        return self._board_opening()

    def _board_opening(self):
        """Most-specific opening reached on the board. Book lines key on
        the standard start, so non-startpos games have none."""
        board = self._board
        if (
            self._openings is None
            or board is None
            or not board.move_stack
            or self._start_fen is not None
        ):
            return None
        return self._openings.lookup([m.uci() for m in board.move_stack])

    # ----- supervisor passthroughs: tests and API layer still poke these
    # attributes directly on the HVE object; preserve the access pattern
    # so the supervisor extraction is a no-op at the call site.

    @property
    def _engine(self) -> chess.engine.UciProtocol | None:
        return self._supervisor.engine

    @_engine.setter
    def _engine(self, value: chess.engine.UciProtocol | None) -> None:
        self._supervisor.engine = value

    @property
    def _engine_path(self) -> str:
        return self._supervisor.engine_path

    @_engine_path.setter
    def _engine_path(self, value: str) -> None:
        self._supervisor.engine_path = value

    @property
    def _engine_name(self) -> str | None:
        return self._supervisor.engine_name

    @_engine_name.setter
    def _engine_name(self, value: str | None) -> None:
        self._supervisor.engine_name = value

    @property
    def _engine_options(self) -> dict:
        return self._supervisor.options

    @_engine_options.setter
    def _engine_options(self, value: dict) -> None:
        self._supervisor.options = value

    @property
    def _engine_args(self) -> list[str]:
        return self._supervisor.args

    @_engine_args.setter
    def _engine_args(self, value: list[str]) -> None:
        self._supervisor.args = value

    @property
    def _engine_env(self) -> dict[str, str]:
        return self._supervisor.env

    @_engine_env.setter
    def _engine_env(self, value: dict[str, str]) -> None:
        self._supervisor.env = value

    def set_engines(self, engines) -> None:
        self._engines = engines

    def set_engine_options(self, options: dict | None) -> None:
        """Set the UCI options to apply on the next engine launch.

        Updates take effect when the engine is (re)spawned. The API layer
        calls this on every fetch from the registry so registry edits
        propagate to the next game.
        """
        self._supervisor.options = options or {}

    def set_engine_args(self, args: list[str] | None) -> None:
        """Set the extra argv passed on the next engine launch."""
        self._supervisor.args = args or []

    def set_engine_env(self, env: dict[str, str] | None) -> None:
        """Set the per-engine env overlay applied on the next launch."""
        self._supervisor.env = env or {}

    def set_engine_name(self, name: str | None) -> None:
        """Override the display name shown to the user.

        Called by the API layer with the engine-registry name so the clock
        label matches the Engines list. A None/empty value is ignored -- it
        does not clear a previously-resolved name (otherwise a fallback
        fetch after the registry entry is removed would wipe the label).
        """
        if name:
            self._supervisor.engine_name = name

    def apply_launch(self, launch: ResolvedLaunch) -> None:
        """Adopt a registry launch profile (display name, UCI options,
        argv, env) for the next engine launch."""
        self.set_engine_name(launch.name)
        self.set_engine_options(launch.options)
        self.set_engine_args(launch.args)
        self.set_engine_env(launch.env)

    async def _ensure_engine(self) -> chess.engine.UciProtocol:
        return await self._supervisor.ensure(
            global_defaults=self._global_engine_defaults(),
        )

    async def _spawn_engine(
        self, overrides: dict | None = None,
    ) -> chess.engine.UciProtocol:
        return await self._supervisor.spawn(
            overrides=overrides,
            global_defaults=self._global_engine_defaults(),
        )

    def _engine_color(self) -> chess.Color:
        return chess.BLACK if self._human_white else chess.WHITE

    def _reset_view_state(self) -> None:
        self._view_full_moves = []
        self._view_clock_history = []
        self._view_final_white = None
        self._view_final_black = None
        self._view_white_name = None
        self._view_black_name = None
        self._view_eval_history = None
        self._view_comments = None
        self._view_root_comment = None
        self._view_pgn_result = None
        self._view_pgn_termination = None
        self._view_hash = None
        self._view_summary = None
        self._view_original_text = None
        self._view_edited = False
        self._view_cursor = 0

    def _eval_pov(self, stm: chess.Color = chess.WHITE) -> chess.Color:
        """Resolve play_eval_pov setting -> chess.Color for serialization.
        Handles 'human' via the human's color; delegates white/engine to
        the shared helper so tools and HVE stay in sync."""
        if eval_pov_mode(self._settings) == EVAL_POV_HUMAN:
            return self.human_color()
        return resolve_eval_pov_white_or_stm(self._settings, stm)

    @property
    def _has_game(self) -> bool:
        return self._board is not None and self._game_id is not None

    def _require_game(self) -> None:
        if not self._has_game:
            raise RuntimeError(_NO_ACTIVE_GAME)

    def _global_engine_defaults(self) -> dict:
        """Delegates to the shared engine-analysis helper so HVE,
        the AI analysis tool, and any future caller derive engine
        defaults from one place."""
        return global_engine_defaults(self._settings)

    def _ensure_tablebase(self) -> None:
        sp = getattr(self._settings, ENGINE_SYZYGY_PATH_KEY, None)
        if self._tb is not None and self._tb.path != sp:
            self._tb.close()
            self._tb = None
        if self._tb is None and sp:
            self._tb = TablebaseProber(sp)

    async def new_game(
        self,
        human_white: bool,
        tc: TimeControl,
        player_name: str | None = None,
        start_fen: str | None = None,
        start_moves_uci: list[str] | None = None,
        seed_clock_history: list[tuple[float | None, float | None]] | None = None,
        seed_final_white_time: float | None = None,
        seed_final_black_time: float | None = None,
        seed_comments: list[str | None] | None = None,
        seed_root_comment: str | None = None,
        seed_eval_history: list[dict | None] | None = None,
        book: BookRef | None = None,
        fork_link: tuple[str, int] | None = None,
    ) -> str:
        """Start a fresh game.

        Optional `start_fen` seeds the board (after replaying any
        `start_moves_uci`). When `seed_clock_history` is supplied (e.g. from
        a PGN with [%clk] comments), per-ply clocks are restored and
        take-back can undo into the seeded plies. None entries fall back
        to `tc.initial_seconds`.

        `seed_comments` / `seed_root_comment` populate the play-side
        comment storage when forking from a view game (play_from_here),
        so imported annotations survive into the eventual PGN export and
        recents save.

        `seed_eval_history` seeds per-ply evals the same way, so the eval
        graph keeps the forked prefix instead of restarting empty.

        `book` arms the PGN opening book for this game (startpos games
        only; the lookup gate also checks start_fen).

        `fork_link` is the new game's ``(parent_game_id, fork_ply)``
        (play_from_here); None for a plain new game.
        """
        async with self._lock:
            if not (self._mode & Op.NEW_GAME._mask):
                raise ModeConflictError(self._mode, Op.NEW_GAME)
            self._ensure_tablebase()
            # prepare: everything that can raise runs before the bundle swap,
            # so a failure (bad FEN, illegal seed, engine spawn) leaves _game
            # untouched. Cancelling the prior search/tick is coherence-safe.
            await self._cancel_analysis()
            await self._cancel_think()
            await self._cancel_tick()
            engine = await self._ensure_engine()
            try:
                board = board_from(start_fen)
            except ValueError as e:
                raise RuntimeError(f"invalid FEN: {e}") from e
            for uci in start_moves_uci or []:
                try:
                    move = chess.Move.from_uci(uci)
                except ValueError as e:
                    raise RuntimeError(f"invalid UCI in seed moves: {uci}") from e
                if move not in board.legal_moves:
                    raise RuntimeError(f"illegal seed move: {uci}")
                board.push(move)
            if board.is_game_over():
                raise RuntimeError("seeded position is already over")
            n_plies = len(board.move_stack)
            clock = ChessClock(tc)
            clock.reseed_from_pgn(
                n_plies=n_plies,
                seed_history=seed_clock_history,
                final_w=seed_final_white_time,
                final_b=seed_final_black_time,
            )
            clock.start_turn()
            # Seed play-side comments/evals from a forking caller
            # (play_from_here). Truncate/pad to move_stack length so
            # take-back can shrink alongside.
            play_comments = _fit_seed(seed_comments, n_plies)
            seeded_evals = _fit_seed(seed_eval_history, n_plies)
            next_game = GameBundle(
                mode=Mode.PLAY,
                board=board,
                start_fen=start_fen,  # None for startpos games
                game_id=str(uuid.uuid4()),
                game_started_wall=time.time(),
                human_white=human_white,
                player_name=player_name or DEFAULT_PLAYER_NAME,
                clock=clock,
                eval_history=seeded_evals or [None] * n_plies,
                play_comments=play_comments,
                play_root_comment=seed_root_comment or None,
            )
            # commit: nothing below may raise. Leave the live game, then
            # install the fresh one with its own fork link.
            await self._leave_live_game()
            self._fork_link = fork_link
            self._book = book
            self._out_of_book = False
            engine.send_line("ucinewgame")
            self._game = next_game
            await self._persist()
            await self._publish_board()
            await self._publish_clock()
        await self._flush_recents_save()
        self._start_tick()
        if self._board.turn == self._engine_color():
            await self._engine_to_move()
        return self._game_id

    async def submit_move(self, uci: str) -> None:
        async with self._lock:
            self._require_game()
            if not (self._mode & Op.SUBMIT_MOVE._mask):
                raise ModeConflictError(self._mode, Op.SUBMIT_MOVE)
            if self._board.turn != self.human_color():
                raise RuntimeError("not human's turn")
            try:
                move = chess.Move.from_uci(uci)
            except ValueError as e:
                raise RuntimeError(f"invalid uci: {uci}") from e
            if move not in self._board.legal_moves:
                raise RuntimeError(f"illegal move: {uci}")
            # Snapshot clocks BEFORE consuming, so take-back restores the state
            # at the start of this turn.
            self._clock.append_snapshot()
            self._consume_turn_time()
            self._board.push(move)
            # Human ply: no engine search, eval slot is None.
            self._eval_history.append(None)
            if self._play_comments is not None:
                self._play_comments.append(None)
            await self._persist()
            await self._publish_board()
            await self._publish_clock()
            ended = self._is_ended()
            if ended:
                end_game_id, end_payload = self._finalize_game_locked()
            else:
                self._maybe_save_pgn()
        if ended:
            await self._cancel_tick()
            await self._announce_game_end(end_game_id, end_payload)
        else:
            await self._engine_to_move()

    async def republish_state(self) -> None:
        """Re-emit the current board + clock so a stale client can resync.

        Also kicks off the tick loop (and the engine, if it's its turn) on
        the first call after a restored game (see `restore_from`): the
        side-to-move's clock starts ticking now, not at server-boot time.
        """
        kick_engine = False
        async with self._lock:
            if not self._has_game:
                return
            # In view mode there is no live game: clocks are frozen at 0,
            # the engine isn't thinking, and starting the tick here would
            # immediately fire a flag-fall on white_time=0.
            if self._viewing:
                await self._publish_board()
                await self._publish_clock()
                await self.republish_search_info()
                return
            if self._clock.turn_started_at is None and self._clock_running:
                self._clock.start_turn()
                self._start_tick()
                if self._board.turn == self._engine_color() and self._think_task is None:
                    kick_engine = True
            await self._publish_board()
            await self._publish_clock()
            await self.republish_search_info()
        if kick_engine:
            await self._engine_to_move()

    @property
    def _in_progress(self) -> bool:
        """A live game with moves, on the board or suspended under a live
        clone. Every game-end path nulls the board, so board presence
        implies the game isn't over."""
        if self._suspended_play is not None:
            return bool(self._suspended_play.moves_uci)
        return not self._viewing and self._board is not None and bool(self._board.move_stack)

    async def status(self) -> dict:
        """Server-authoritative snapshot of the state behind the client's
        discard/replace confirmations (GET /game/status)."""
        async with self._lock:
            viewing = self._viewing
            in_progress = self._in_progress
            return _status_payload(
                in_progress=in_progress,
                viewing=viewing,
                view_hash=self._view_hash if viewing else None,
                view_summary=self._view_summary if viewing else None,
                analyzing=self._analysis_mode,
                # A live clone keeps the live game's id, so this is it.
                play_game_id=self._game_id if in_progress else None,
            )

    def _observe_search(self, event: Event) -> None:
        """Mirror the client's table: cleared on a game change (play.js) or
        a depth-1 best line after deeper rows (pv-table.js update())."""
        if event.kind in (EVT_BOARD_UPDATE, EVT_ENGINE_INFO) and event.game_id != self._search_game:
            self._search_info.clear()
            self._search_game = event.game_id
        p = event.payload
        depth, rank = p.get(_INFO_DEPTH), p.get(_INFO_MULTIPV, _BEST_RANK)
        if event.kind != EVT_ENGINE_INFO or depth is None:
            return
        if depth == 1 and rank == _BEST_RANK and any(d > 1 for d, _ in self._search_info):
            self._search_info.clear()
        # Moved last, so a replay ends on each rank's latest info.
        self._search_info[(depth, rank)] = {**self._search_info.pop((depth, rank), {}), **p}

    async def republish_search_info(self, full: bool = False) -> None:
        """Re-emit Search Lines rows: all for a fresh table (`full`), else
        each rank's latest while a search runs, redrawing the arrows the
        board_update cleared. (1, best) goes first: it restarts the table
        (and this cache) as it did live. At most half a subscriber queue,
        newest first, so the board update before can't overflow out."""
        live = self._analysis is not None
        if not (full or live):
            return
        rows = sorted(self._search_info.items(), key=lambda kv: kv[0] != (1, _BEST_RANK))
        if not full:
            rows = {key[1]: (key, p) for key, p in rows if p.get("pv_uci")}.values()
        for _, payload in list(rows)[-(self._bus.queue_size // 2):]:
            await publish_engine_info(
                {**payload, _INFO_TABLE_ONLY: not live}, bus=self._bus, game_id=self._game_id,
            )

    def snapshot_events(self) -> list[Event]:
        if not self._has_game:
            return []
        return [self._board_event(), self._clock_event()]

    async def takeback(self) -> None:
        """Undo back to the human's turn. Cancels any in-flight engine search.

        - If it's currently the human's turn and the engine just played, pop
          two plies (engine + human's previous).
        - If it's currently the engine's turn (engine is thinking), cancel and
          pop one ply (the human's just-played move).
        - Otherwise no-op.
        """
        async with self._lock:
            self._require_game()
            if not (self._mode & Op.TAKEBACK._mask):
                raise ModeConflictError(self._mode, Op.TAKEBACK)
            await self._cancel_think()
            def _pop_one() -> None:
                self._board.pop()
                self._clock.pop_snapshot()
                self._eval_history.pop()
                if self._play_comments is not None:
                    self._play_comments.pop()
                    if not any(c is not None for c in self._play_comments):
                        self._play_comments = None

            if self._board.turn == self.human_color():
                # Pop engine's reply, then human's last.
                if len(self._board.move_stack) < _FULL_MOVE_PLIES:
                    raise RuntimeError(_NOTHING_TO_TAKE_BACK)
                _pop_one()
                _pop_one()
            else:
                # Engine was thinking; pop the human's last move.
                if not self._board.move_stack:
                    raise RuntimeError(_NOTHING_TO_TAKE_BACK)
                _pop_one()
            # Undo shortens the played prefix, so book lines that fell out
            # of the matching pool may match again: unlatch and let the
            # next engine turn re-check the book.
            self._out_of_book = False
            # Preserve pause state across takeback: undoing should not
            # silently resume the clock.
            if self._paused:
                self._clock.stop_turn()
            else:
                self._clock.start_turn()
            await self._persist()
            await self._publish_board()
            await self._publish_clock()

    async def switch_sides(self) -> None:
        """Swap which color the human plays; engine takes the other side.

        Cancels any in-flight engine search, snaps the side-to-move's
        clock so the human isn't charged for the engine's upcoming think
        (and vice versa), then kicks the engine if it's now its turn.

        Rejected when paused or when the game is over. At any ply,
        including ply 0 (start position).
        """
        kick_engine = False
        async with self._lock:
            self._require_game()
            if not (self._mode & Op.SWITCH_SIDES._mask):
                raise ModeConflictError(self._mode, Op.SWITCH_SIDES)
            if self._board.is_game_over():
                raise RuntimeError(_GAME_IS_OVER)
            await self._cancel_think()
            # Bake elapsed think time into the side-to-move's clock without
            # crediting the increment (no move was completed). Then restart
            # the timer so the new thinker's clock starts fresh from now.
            # While paused, the clock isn't running so neither step applies.
            self._clock.snap_for_switch(self._board.turn)
            self._human_white = not self._human_white
            await self._persist()
            await self._publish_board()
            await self._publish_clock()
            # Don't kick the engine outside live play. SWITCH_SIDES is also
            # allowed in ANALYZING/VIEWING (board orientation flip only) where
            # the engine must NOT be kicked -- _clock_running enforces that.
            if self._clock_running and self._board.turn == self._engine_color():
                kick_engine = True
        if kick_engine:
            await self._engine_to_move()

    async def resign(self) -> None:
        async with self._lock:
            if not (self._mode & Op.RESIGN._mask):
                raise ModeConflictError(self._mode, Op.RESIGN)
            await self._cancel_analysis()
            self._mode = Mode.PLAY
            await self._cancel_think()
            await self._cancel_tick()
            if self._game_id is None:
                return
            # Result from human's perspective: human resigned -> engine wins.
            result = loser_result(self._human_white)
            self._maybe_save_pgn(result=result, termination=_TERM_RESIGNATION)
            self._stash_recents_payload(result=result, termination=_TERM_RESIGNATION)
            end_game_id = self._game_id
            self._game_id = None
            self._board = None
            self._clear_store()
        await self._announce_game_end(end_game_id, {_RESULT_KEY: "resign", "by": "human"})

    async def pause(self) -> None:
        """Pause the clock. Only valid on the human's turn.

        Bakes elapsed think time into the side-to-move's stored clock
        (without crediting the increment -- that fires only on a completed
        move), stops the tick loop, and rejects subsequent submit_move
        calls until resume().
        """
        async with self._lock:
            self._require_game()
            if self._mode is Mode.PAUSED:
                return
            if not (self._mode & Op.PAUSE._mask):
                raise ModeConflictError(self._mode, Op.PAUSE)
            if self._board.is_game_over():
                raise RuntimeError(_GAME_IS_OVER)
            if self._board.turn != self.human_color():
                raise RuntimeError("can only pause on your turn")
            await self._pause_locked()
            await self._persist()
            await self._publish_clock()

    async def _pause_locked(self) -> None:
        """Bake the side to move's elapsed time and stop the tick. Caller
        holds the lock and has checked it is the human's turn."""
        self._clock.pause(self._board.turn)
        self._mode = Mode.PAUSED
        await self._cancel_tick()

    async def resume(self) -> None:
        kick_engine = False
        async with self._lock:
            self._require_game()
            if self._mode is not Mode.PAUSED:
                return
            self._mode = Mode.PLAY
            self._clock.resume()
            await self._persist()
            # Start the tick under the lock so a racing pause() cannot land
            # between unlock and _start_tick (which would leave the loop
            # running with _paused=True flapping).
            self._start_tick()
            await self._publish_clock()
            if not self._board.is_game_over():
                if (
                    self._board.turn == self._engine_color()
                    and self._think_task is None
                ):
                    kick_engine = True
        if kick_engine:
            await self._engine_to_move()

    async def start_analysis(self) -> None:
        """Enter analysis mode on the current position.

        When `settings.ai_enabled` is on, no engine search is launched
        -- the AI agent drives engine use via tool calls instead. Mode
        and state transitions are identical so the client UI is uniform.

        Only valid from a paused game -- guarantees no in-flight search.
        """
        async with self._lock:
            self._require_game()
            if self._mode is Mode.ANALYZING:
                return
            if not (self._mode & Op.START_ANALYSIS._mask):
                raise ModeConflictError(self._mode, Op.START_ANALYSIS)
            if self._board.is_game_over():
                raise RuntimeError(_GAME_IS_OVER)
            self._pre_analysis_mode = self._mode
            self._mode = Mode.ANALYZING
            ai = self._analysis_ai = bool(getattr(self._settings, AI_ENABLED_KEY, False))
            if not ai:
                self._analysis_clock.start()
            # Snapshot game_id + board under the lock so the task doesn't
            # need to re-acquire it for setup (avoids a deadlock window
            # against operations that hold the lock while cancelling us).
            game_id = self._game_id
            board = self._board.copy()
            await self._publish_board()
            await self._publish_clock()
        if not ai:
            self._analysis_task = asyncio.create_task(self._run_analysis(game_id, board))

    async def stop_analysis(self) -> None:
        """Leave analysis mode. Game stays paused until the user resumes;
        on resume, the engine kicks off if it's its turn."""
        async with self._lock:
            if self._mode is not Mode.ANALYZING:
                return
        await self._cancel_analysis()
        async with self._lock:
            if not self._has_game:
                return
            # In play mode, land in PAUSED (no engine search, clock frozen).
            # In view mode, restore VIEWING -- no clock to freeze.
            self._mode = Mode.VIEWING if self._pre_analysis_mode is Mode.VIEWING else Mode.PAUSED
            self._clock.stop_turn()
            await self._persist()
            await self._publish_board()
            await self._publish_clock()

    # ----- view mode -----

    def current_fen(self) -> str | None:
        """Snapshot of the current board's full FEN, or None if no game
        is set up yet. Read-only; does not acquire the lock."""
        return self._board.fen() if self._board is not None else None

    def play_game_comments(self) -> tuple[list[str | None] | None, str | None]:
        """Return (comments, root_comment) from the current play-mode game.

        Populated only when the play game was seeded from a view fork
        (play_from_here) or committed on a live clone. Seeds the live
        clone's view."""
        comments = list(self._play_comments) if self._play_comments is not None else None
        return comments, self._play_root_comment

    def view_game_comments(self) -> tuple[list[str | None] | None, str | None]:
        """Return (comments, root_comment) from the loaded PGN, sanitized.
        None when no PGN is loaded or it had no human commentary. Used
        by the AI-analysis kick in view mode to feed prior annotations
        into the commentator prompt."""
        comments = list(self._view_comments) if self._view_comments is not None else None
        return comments, self._view_root_comment

    async def enter_view_mode(
        self,
        params: ViewModeParams,
        game_id: str | None = None,
        land_at_ply: int | None = None,
    ) -> str:
        """Load a game into view mode (import, FEN-edit commit).

        Leaves any live game, playing or suspended under a live clone
        (saved to autosave and Recents first). No clocks tick, no engine
        thinks, no autosave fires. Navigation is via
        view_first/back/forward/last. Exit via play_from_here (seeds a
        fresh play game).

        ``game_id`` is an opaque server-side identity for the loaded
        content. When the caller has one (e.g. import path found the
        content already in the store), pass it through so the live
        session and the store agree. When omitted, a fresh uuid4 is
        minted. A view has no fork link: its lineage lives in its
        Recents row.
        """
        async with self._lock:
            if not (self._mode & Op.ENTER_VIEW_MODE._mask):
                raise ModeConflictError(self._mode, Op.ENTER_VIEW_MODE)
            parsed = _parse_view(params)
            await self._leave_live_game()
            await self._install_view(params, parsed, game_id, land_at_ply)
            self._fork_link = None
            await self._publish_board()
            await self._publish_clock()
        await self._flush_recents_save()
        return self._game_id

    async def enter_live_clone(self, ply: int) -> str:
        """Scrub back: suspend the live game into a live clone at ``ply``,
        a past ply (1 to one less than the move count). Returns the shared
        game_id."""
        async with self._lock:
            if not (self._mode & Op.ENTER_VIEW_MODE._mask):
                raise ModeConflictError(self._mode, Op.ENTER_VIEW_MODE)
            if self._viewing or not self._has_game:
                raise RuntimeError(_NO_LIVE_GAME)
            n_plies = len(self._board.move_stack)
            if not 1 <= ply < n_plies:
                raise RuntimeError(f"ply {ply} out of range 1..{n_plies - 1}")
            await self._enter_live_clone(ply)
            await self._publish_board()
            await self._publish_clock()
        return self._game_id

    async def _enter_live_clone(self, ply: int | None) -> None:
        """Only builder of a live clone: a view of the live game that keeps
        its game_id and Recents hash and holds the game suspended for Return
        to live. Caller holds the lock and publishes."""
        assert self._lock.locked(), "_enter_live_clone called without lock"
        if self._viewing or not self._has_game:
            raise RuntimeError(_NO_LIVE_GAME)
        n_plies = len(self._board.move_stack)
        if ply is None:
            ply = n_plies
        if not 0 <= ply <= n_plies:
            raise RuntimeError(f"ply {ply} out of range 0..{n_plies}")
        suspended = self._game_state_snapshot(live_clocks=True)
        summary = self.play_game_summary()
        comments, root_comment = self.play_game_comments()
        game_id = self._game_id
        params = ViewModeParams(
            start_fen=self._start_fen,
            moves_uci=suspended.moves_uci,
            clock_history=list(self._clock.history) or None,
            final_white_time=self._clock.white_time,
            final_black_time=self._clock.black_time,
            eval_history=(
                list(self._eval_history)
                if any(e is not None for e in self._eval_history)
                else None
            ),
            white_name=summary[SIDE_WHITE] if summary else None,
            black_name=summary[SIDE_BLACK] if summary else None,
            view_summary=summary,
            comments=comments,
            root_comment=root_comment,
            view_hash=self._recents.hash_for_id(game_id) if self._recents else None,
        )
        await self._install_view(params, _parse_view(params), game_id, ply)
        self._suspended_play = suspended

    async def _install_view(
        self,
        params: ViewModeParams,
        parsed: tuple[chess.Board, list[chess.Move]],
        game_id: str | None,
        land_at_ply: int | None,
    ) -> None:
        """Stop play activity and install the view session from ``params``
        already validated by ``_parse_view``. Caller holds the lock, owns
        the fork link and suspend fields, and publishes."""
        assert self._lock.locked(), "_install_view called without lock"
        start_board, full_moves = parsed
        await self._cancel_analysis()
        await self._cancel_think()
        await self._cancel_tick()
        self._ensure_tablebase()
        self._mode = Mode.VIEWING
        self._view_full_moves = full_moves
        self._view_clock_history = list(params.clock_history) if params.clock_history else []
        self._view_final_white = params.final_white_time
        self._view_final_black = params.final_black_time
        self._view_white_name = params.white_name
        self._view_black_name = params.black_name
        self._view_pgn_result = params.pgn_result
        self._view_pgn_termination = params.pgn_termination
        self._view_eval_history = list(params.eval_history) if params.eval_history else None
        self._view_comments = list(params.comments) if params.comments else None
        self._view_root_comment = params.root_comment or None
        self._view_hash = params.view_hash or None
        self._view_summary = params.view_summary or None
        self._view_original_text = params.view_original_text or None
        self._view_edited = False
        # Default: land at start so the user is not greeted with the
        # end-of-game modal. Callers (e.g. x-game nav) can request a
        # specific ply so the first published board_update is already
        # at the target position -- avoids an animation flicker when
        # the cursor is then re-targeted from the client.
        if land_at_ply is not None and 0 < land_at_ply <= len(full_moves):
            self._view_cursor = land_at_ply
            replay = start_board.copy()
            for m in full_moves[:land_at_ply]:
                replay.push(m)
            self._board = replay
        else:
            self._view_cursor = 0
            self._board = start_board
        self._start_fen = params.start_fen
        self._game_id = game_id if game_id is not None else str(uuid.uuid4())
        self._game_started_wall = None  # not a play game; no autosave
        # Clocks frozen -- irrelevant in view mode but keep types sane.
        self._clock = ChessClock(TimeControl(0.0, 0.0))

    def _comment_nav(self, cursor: int) -> dict:
        """Return prev/next ply indices (0..n) that have a comment, nearest first."""
        # Build a flat lookup: ply 0 -> root comment, ply i -> _view_comments[i-1].
        def has_comment(ply: int) -> bool:
            if ply == 0:
                return self._view_root_comment is not None
            return _ply_entry(self._view_comments, ply) is not None

        n = len(self._view_full_moves)
        prev_c = next(
            (i for i in range(cursor - 1, -1, -1) if has_comment(i)), None
        )
        next_c = next(
            (i for i in range(cursor + 1, n + 1) if has_comment(i)), None
        )
        return {"prev_comment": prev_c, "next_comment": next_c}

    async def view_goto(self, ply: int) -> None:
        """Move the view cursor to ``ply`` (0..len(full_moves)). Rebuilds
        the board by replaying from start. Rejected during analysis.
        Comment-nav state is shipped in the resulting board_update payload.
        A live clone landing on its last ply returns to live instead."""
        async with self._lock:
            if not (self._mode & Op.VIEW_GOTO._mask):
                raise ModeConflictError(self._mode, Op.VIEW_GOTO)
            n = len(self._view_full_moves)
            if ply < 0 or ply > n:
                raise RuntimeError(f"ply out of range: {ply} (0..{n})")
            # Build into a local first; assign cursor+board together so a
            # replay failure can't leave the cursor pointing past the board.
            board = board_from(self._start_fen)
            for m in self._view_full_moves[:ply]:
                board.push(m)
            self._view_cursor = ply
            self._board = board
            returned = await self._return_to_live_at_last_ply()
            if not returned:
                await self._publish_board()
                await self._publish_clock()
        if returned:
            await self.republish_state()

    async def _return_to_live_at_last_ply(self) -> bool:
        """Last-ply rule: a live clone never rests on its last ply. Returns
        to live when the cursor is there; True if it did. Caller holds the
        lock and calls ``republish_state`` after releasing it."""
        assert self._lock.locked(), "_return_to_live_at_last_ply called without lock"
        if not self.is_live_clone or self._view_cursor != len(self._view_full_moves):
            return False
        await self._restore_suspended_play()
        return True

    async def view_first(self) -> None:
        await self.view_goto(0)

    async def view_back(self) -> None:
        async with self._lock:
            target = max(0, self._view_cursor - 1)
        await self.view_goto(target)

    async def view_forward(self) -> None:
        async with self._lock:
            target = min(len(self._view_full_moves), self._view_cursor + 1)
        await self.view_goto(target)

    async def view_last(self) -> None:
        await self.view_goto(len(self._view_full_moves))

    async def enter_edit_mode(self) -> str:
        """Enter board editing on a view, or from play on a live clone at
        the last ply. Stops analysis if running. Snapshots the current FEN
        so cancel can restore it. Returns the snapshotted FEN. One lock,
        one board update.
        """
        async with self._lock:
            if not (self._mode & Op.ENTER_EDIT_MODE._mask):
                raise ModeConflictError(self._mode, Op.ENTER_EDIT_MODE)
            if self._board is None:
                raise RuntimeError("no position")
            if not self._viewing:
                await self._clone_live_game_for_edit()
            elif self._mode is Mode.ANALYZING:
                await self._cancel_analysis()
                self._mode = Mode.VIEWING
            pre_fen = self._board.fen()
            # Stash a copy of the view bundle (mode is VIEWING here) so cancel
            # / FEN-unchanged commit can restore it by swapping it back in.
            self._edit_saved_view = self._game.copy()
            self._mode = Mode.EDITING
            await self._publish_board()
            await self._publish_clock()
        return pre_fen

    async def _clone_live_game_for_edit(self) -> None:
        """Edit from play: stop analysis or the engine's search, pause on
        the human's turn, then clone the live game at its last ply. Caller
        holds the lock and publishes."""
        assert self._lock.locked(), "_clone_live_game_for_edit called without lock"
        if self._analysis_mode:
            await self._cancel_analysis()
            self._mode = self._pre_analysis_mode
        await self._cancel_think()
        if (
            self._mode is Mode.PLAY
            and self._board.turn == self.human_color()
            and not self._board.is_game_over()
        ):
            await self._pause_locked()
            await self._persist()
        await self._enter_live_clone(None)

    async def commit_edit(
        self,
        fen: str,
        *,
        apply_comment: bool = False,
        comment_text: str = "",
        leave: bool = False,
    ) -> EditCommit:
        """Apply the edited FEN (and optionally an annotation at the
        edit-entry ply) as the next view-mode state. On any failure
        (FEN parse, illegality, replay) leaves edit mode intact so the
        user can fix and retry.

        ``apply_comment=True`` requests an annotation commit at the
        snapshotted entry ply (cursor at enter_edit_mode time). Empty
        ``comment_text`` deletes the annotation. Annotation commit is
        only honored on the FEN-unchanged branch; if the FEN changed
        the game is truncated and the requested annotation has no
        valid target.

        Returns an EditCommit. The API layer uses ``changed`` to dispatch
        the recents-store write (FEN -> save a FEN-only row; COMMENT ->
        replace_at; NONE -> no recents touch).

        A changed position on a live clone whose game has moves would
        leave that game: raises WouldLeaveError, still editing, unless
        ``leave``. An unchanged exit applies the last-ply rule.
        """
        async with self._lock:
            if not (self._mode & Op.COMMIT_EDIT._mask):
                raise ModeConflictError(self._mode, Op.COMMIT_EDIT)
            try:
                board = board_from(fen)
            except ValueError as e:
                raise RuntimeError(f"invalid FEN: {e}") from e
            if not board.is_valid():
                raise RuntimeError(explain_invalid(board))
            target_fen = board.fen()
            saved = self._edit_saved_view
            unchanged = (
                saved is not None
                and saved.board is not None
                and _same_position(board, saved.board)
            )
            if not unchanged and not leave and self._in_progress:
                raise WouldLeaveError()
            self._mode = Mode.VIEWING
        if unchanged and saved is not None:
            async with self._lock:
                # Restore the pre-edit view by swapping the stashed bundle back.
                self._game = saved
                self._edit_saved_view = None
                # Annotation branch: apply requested comment at the entry ply,
                # regen PGN + hash, publish, on the just-restored base state.
                if apply_comment:
                    annot = self._apply_view_annotation(
                        ply=saved.view_cursor, text=comment_text,
                    )
                else:
                    annot = None
                if annot is not None and self.is_live_clone:
                    await self._send_comments_home()
                if annot is not None:
                    pgn_text, new_hash = annot
                    commit = EditCommit(
                        game_id=self._game_id,
                        changed=EditChange.COMMENT,
                        pgn_text=pgn_text,
                        view_hash=new_hash,
                        summary=self._view_summary,
                    )
                else:
                    commit = EditCommit(game_id=self._game_id, changed=EditChange.NONE)
                returned = await self._return_to_live_at_last_ply()
                if not returned:
                    await self._publish_board()
                    await self._publish_clock()
            if returned:
                await self.republish_state()
            return commit
        # FEN changed -- drop history, enter fresh view at new position. Its
        # hash and summary are the recents row's (as on import), so the
        # client can tell that row is the game in view.
        try:
            view_hash = canonical_hash(target_fen, FMT_FEN)
            summary = parse_fen(target_fen).summary
            game_id = await self.enter_view_mode(ViewModeParams(
                start_fen=target_fen, moves_uci=[], clock_history=None,
                view_hash=view_hash, view_summary=summary,
            ))
        except Exception:
            async with self._lock:
                self._mode = Mode.EDITING
            raise
        async with self._lock:
            self._edit_saved_view = None
        return EditCommit(
            game_id=game_id, changed=EditChange.FEN, view_hash=view_hash, summary=summary,
        )

    def _apply_view_annotation(
        self, *, ply: int, text: str,
    ) -> tuple[str | None, str | None] | None:
        """Mutate view-state to set/clear the comment at ``ply`` (0 ==
        root, N == comment after move N), regen the PGN + canonical
        hash, update ``_view_hash``. Returns ``(pgn_text, new_hash)``
        or None when the requested annotation matches what's already
        there (no-op). On a live clone only the comments change:
        returns ``(None, unchanged hash)``, as the clone never has a row.

        Caller MUST hold the lock. ``_view_original_text`` is intentionally
        NOT touched -- it stays the original import bytes.
        """
        assert self._lock.locked(), "_apply_view_annotation called without lock"
        new_value = text.strip() or None
        if ply == 0:
            current = self._view_root_comment
            if current == new_value:
                return None
            self._view_root_comment = new_value
        else:
            n = len(self._view_full_moves)
            if not (0 < ply <= n):
                raise RuntimeError(f"ply {ply} out of range [0, {n}]")
            idx = ply - 1
            if self._view_comments is None:
                if new_value is None:
                    return None  # nothing to clear; was already absent
                self._view_comments = [None] * n
            current = self._view_comments[idx]
            if current == new_value:
                return None
            self._view_comments[idx] = new_value
            # Collapse to None if no comments remain anywhere.
            if all(c is None for c in self._view_comments):
                self._view_comments = None
        if self.is_live_clone:
            return None, self._view_hash
        built = self._build_view_pgn()
        if built is None:
            return None
        pgn_text, _w, _b = built
        new_hash = canonical_hash(pgn_text, FMT_PGN)
        self._view_hash = new_hash
        self._view_edited = True
        return pgn_text, new_hash

    async def _send_comments_home(self) -> None:
        """Copy a live clone's comments into its suspended game and write
        that snapshot (``_persist`` skips views): the only carrier of notes
        home, for Return to live and for a restart. Caller holds the lock."""
        assert self._lock.locked(), "_send_comments_home called without lock"
        home = self._suspended_play
        self._suspended_play = replace(
            home,
            play_comments=_fit_seed(self._view_comments, len(home.moves_uci)),
            play_root_comment=self._view_root_comment,
        )
        await self._save_state(self._suspended_play)

    async def cancel_edit(self) -> str:
        """Leave edit mode; restore the pre-edit view by swapping its bundle
        back in (its mode is VIEWING, so this also leaves edit mode). A live
        clone at its last ply (edit from play) returns to live."""
        async with self._lock:
            if not (self._mode & Op.CANCEL_EDIT._mask):
                raise ModeConflictError(self._mode, Op.CANCEL_EDIT)
            saved = self._edit_saved_view
            assert saved is not None, "enter_edit_mode always sets _edit_saved_view"
            self._game = saved
            self._edit_saved_view = None
            returned = await self._return_to_live_at_last_ply()
            if not returned:
                await self._publish_board()
                await self._publish_clock()
        if returned:
            await self.republish_state()
        return self._game_id

    async def play_from_here(
        self,
        tc: TimeControl,
        inherit_clocks: bool = False,
        player_name: str | None = None,
    ) -> str:
        """Exit view mode by starting a fresh play game seeded with plies
        0..cursor. New game_id, new autosave file. Side-to-play is whoever
        is to move at the cursor (matches today's import default).

        ``inherit_clocks``: when True, seed live clocks from the PGN cursor
        (study time pressure / repro engine behavior). When False, live
        clocks reset to ``tc.initial_seconds``.
        """
        async with self._lock:
            if not (self._mode & Op.PLAY_FROM_HERE._mask):
                raise ModeConflictError(self._mode, Op.PLAY_FROM_HERE)
            cursor = self._view_cursor
            seed_moves = [m.uci() for m in self._view_full_moves[:cursor]]
            seed_clocks = (
                list(self._view_clock_history[:cursor])
                if self._view_clock_history
                else None
            )
            # Live clocks AFTER the seeded plies (post-move-cursor):
            # - cursor at last ply -- use the imported final_*_time (no
            #   pre-move snapshot beyond it exists);
            # - cursor mid-game    -- use the next ply's pre-move snapshot
            #   (pre-move-(cursor+1) == post-move-cursor).
            # Only consulted when inherit_clocks is True.
            seed_final_w: float | None = None
            seed_final_b: float | None = None
            if inherit_clocks and self._view_clock_history:
                if cursor == len(self._view_full_moves):
                    seed_final_w = self._view_final_white
                    seed_final_b = self._view_final_black
                elif cursor < len(self._view_clock_history):
                    nw, nb = self._view_clock_history[cursor]
                    seed_final_w, seed_final_b = nw, nb
            # Snapshot the view-mode commentary + eval slices to seed the
            # play game.
            seed_comments = (
                list(self._view_comments[:cursor])
                if self._view_comments is not None
                else None
            )
            seed_evals = (
                list(self._view_eval_history[:cursor])
                if self._view_eval_history is not None
                else None
            )
            seed_root_comment = self._view_root_comment
            start_fen = self._start_fen
            # Determine side-to-move at the cursor without leaving the lock.
            board = board_from(start_fen)
            for m in self._view_full_moves[:cursor]:
                board.push(m)
            # Reject a finished cursor position up front: a clear, specific
            # error instead of new_game's generic "seeded position is over".
            if board.is_game_over():
                raise RuntimeError("game is over at this ply; back up first")
            human_white = (board.turn == chess.WHITE)
            # The parent is the viewed game. A fork at ply 0 is a plain new
            # game: no link.
            parent_game_id = self._game_id
            fork_link = (
                (parent_game_id, cursor)
                if parent_game_id is not None and cursor >= 1
                else None
            )
            # Stay in VIEWING across the lock release: new_game (legal from
            # VIEWING) swaps in the play bundle atomically, so a failed engine
            # spawn leaves us cleanly in view mode instead of stranded.
        new_id = await self.new_game(
            human_white=human_white,
            tc=tc,
            player_name=player_name or self._player_name,
            start_fen=start_fen,
            start_moves_uci=seed_moves,
            seed_clock_history=seed_clocks,
            seed_final_white_time=seed_final_w,
            seed_final_black_time=seed_final_b,
            seed_comments=seed_comments,
            seed_root_comment=seed_root_comment,
            seed_eval_history=seed_evals,
            fork_link=fork_link,
        )
        return new_id

    async def _restore_suspended_play(self) -> None:
        """Swap the view session out for the suspended live game. Caller
        holds the lock, has checked ``_suspended_play``, and calls
        ``republish_state`` after releasing it."""
        assert self._lock.locked(), "_restore_suspended_play called without lock"
        state = self._suspended_play
        self._suspended_play = None
        await self._cancel_analysis()
        await self._cancel_think()
        await self._cancel_tick()
        self._reset_view_state()
        # restore_from sets the mode (PLAY, or PAUSED if it was paused on
        # entry), rebuilds the live board/clock, and leaves the tick stopped;
        # republish_state starts ticking + kicks the engine if it's its turn.
        self.restore_from(state)

    async def _leave_live_game(self) -> None:
        """Leaving: the live game (on a live clone: restored first, without
        publishing) is saved like a finished one -- PGN autosave and a
        Recents row, notes included -- then dropped with its crash-recovery
        snapshot. No moves: nothing saved. Caller holds the lock, has run
        everything that can fail, replaces the game, then flushes."""
        assert self._lock.locked(), "_leave_live_game called without lock"
        if self.is_live_clone:
            await self._restore_suspended_play()
        if self._viewing or not self._has_game:
            return
        self._maybe_save_pgn()
        self._stash_recents_payload(result=None, termination=UNTERMINATED)
        self._clear_store()

    async def apply_engine_settings_live(self) -> None:
        """Force the play engine to respawn so the latest options/args/env
        and global defaults take effect on the next move.

        Skipped during analysis -- the analysis engine is a throwaway and
        respawns per session anyway; clobbering it would interrupt the user.
        Caller is expected to have already updated _engine_options /
        _engine_args / _engine_env via the setters; this just discards the
        live process so _ensure_engine respawns with the new layering.
        """
        kick_engine = False
        async with self._lock:
            if self._analysis_mode:
                return
            await self._cancel_think()
            await self._quit_engine()
            if (
                self._clock_running
                and self._game_id is not None
                and self._board.turn == self._engine_color()
            ):
                kick_engine = True
        if kick_engine:
            await self._engine_to_move()

    async def swap_engine(self, path: str) -> None:
        """Replace the engine binary; preserves the active game.

        Per-engine UCI options / args / env from the previous binary are
        cleared so they don't leak into the new spawn. The API layer
        re-seeds them from the registry on the next fetch.
        """
        kick_engine = False
        async with self._lock:
            await self._cancel_analysis()
            if self._mode is Mode.ANALYZING:
                self._mode = self._pre_analysis_mode
            await self._cancel_think()
            await self._supervisor.swap(path)
            if self._has_game:
                await self._publish_board()
                if self._clock_running and self._board.turn == self._engine_color():
                    kick_engine = True
        if kick_engine:
            await self._engine_to_move()

    async def shutdown(self) -> None:
        async with self._lock:
            await self._cancel_analysis()
            if self._mode is Mode.ANALYZING:
                self._mode = self._pre_analysis_mode
            await self._cancel_think()
            await self._cancel_tick()
            await self._quit_engine()
            if self._tb is not None:
                self._tb.close()
                self._tb = None

    # ----- persistence -----

    def _game_state_snapshot(self, *, live_clocks: bool = False) -> GameState:
        """Build a GameState from the live play game. Call under self._lock
        with a live (non-view) game set up. Shared by _persist (disk) and
        the live clone (in-memory suspend for no-fork resume).

        ``live_clocks``: debit the in-progress turn's elapsed time so the
        captured clocks are the live remaining, not the banked total. Used by
        the suspend path -- otherwise scrubbing back mid-turn would refund the
        time already spent on the move. _persist banks at move boundaries so
        it keeps the default (banked) reading."""
        wt, bt = self._clock.white_time, self._clock.black_time
        if live_clocks:
            stm, over = self._board.turn, self._board.is_game_over()
            wt = self._clock.remaining(chess.WHITE, stm=stm, game_over=over)
            bt = self._clock.remaining(chess.BLACK, stm=stm, game_over=over)
        # Analysis runs from a paused game: record where it will return.
        mode = self._pre_analysis_mode if self._analysis_mode else self._mode
        parent_game_id, fork_ply = self._fork_link or (None, None)
        return GameState(
            game_id=self._game_id,
            human_white=self._human_white,
            tc_initial_seconds=self._clock.tc.initial_seconds,
            tc_increment_seconds=self._clock.tc.increment_seconds,
            white_time=wt,
            black_time=bt,
            paused=mode is Mode.PAUSED,
            moves_uci=[m.uci() for m in self._board.move_stack],
            clock_history=[[w, b] for (w, b) in self._clock.history],
            eval_history=list(self._eval_history),
            start_fen=self._start_fen,
            game_started_wall=self._game_started_wall,
            player_name=self._player_name,
            play_comments=None if self._play_comments is None else list(self._play_comments),
            play_root_comment=self._play_root_comment,
            parent_game_id=parent_game_id,
            fork_ply=fork_ply,
            book=None if self._book is None else asdict(self._book),
        )

    async def _persist(self) -> None:
        """Snapshot the active game to disk. Call under self._lock.

        The state object is built synchronously (so it captures the values
        at lock-held time), but the disk write happens off the event loop
        via asyncio.to_thread -- keeping the WS broadcast loop responsive
        on slow filesystems (network FS, encrypted volumes).
        """
        if self._store is None or not self._has_game:
            return
        if self._viewing:
            return  # view sessions aren't persisted; the source PGN is on disk
        await self._save_state(self._game_state_snapshot())

    async def _save_state(self, state: GameState) -> None:
        """Write ``state`` to the store off the event loop. Best-effort."""
        if self._store is None:
            return
        try:
            await asyncio.to_thread(self._store.save, state)
        except Exception:
            # Persistence is best-effort: never let a save failure (disk full,
            # serialization quirk, permissions) abort the move that triggered it.
            log.error("could not persist game state", exc_info=True)

    def _clear_store(self) -> None:
        if self._store is not None:
            self._store.clear()

    def restore_from(self, state: GameState) -> None:
        """Rehydrate from a saved snapshot. Engine process is NOT spawned;
        it'll spawn lazily on the first call that needs it (`_ensure_engine`).

        The tick loop is intentionally NOT started here: a server that boots
        into a near-zero clock with no client connected would otherwise time-flag
        before anyone could see the position. The first `republish_state()`
        call (i.e. a client subscribed) starts ticking and resets
        `turn_started_at` so the side-to-move's clock isn't charged for the
        gap between boot and connect.
        """
        self._board = board_from(state.start_fen)
        self._start_fen = state.start_fen
        for uci in state.moves_uci:
            self._board.push(chess.Move.from_uci(uci))
        self._game_id = state.game_id
        # Fall back to now() for older saves missing this field -- preserves
        # autosave behavior, just renames the file going forward.
        self._game_started_wall = state.game_started_wall or time.time()
        self._human_white = state.human_white
        self._player_name = state.player_name or DEFAULT_PLAYER_NAME
        self._clock = ChessClock(TimeControl(
            initial_seconds=state.tc_initial_seconds,
            increment_seconds=state.tc_increment_seconds,
        ))
        self._clock.white_time = state.white_time
        self._clock.black_time = state.black_time
        self._clock.history = [(w, b) for (w, b) in state.clock_history]
        # Marker: turn hasn't started ticking yet. republish_state() sets it.
        self._clock.stop_turn()
        n_plies = len(self._board.move_stack)
        if len(state.eval_history) == n_plies:
            self._eval_history = list(state.eval_history)
        else:
            # Older save (pre-eval_history persistence) or schema drift: fall
            # back to all-None so the per-ply invariant holds and subsequent
            # engine searches can still extend the list.
            self._eval_history = [None] * n_plies
        self._play_comments = _fit_seed(state.play_comments, n_plies)
        self._play_root_comment = state.play_root_comment or None
        self._fork_link = (
            (state.parent_game_id, state.fork_ply)
            if state.parent_game_id is not None and state.fork_ply is not None
            else None
        )
        self._book = _saved_book(state)
        self._out_of_book = False
        self._mode = Mode.PAUSED if state.paused else Mode.PLAY

    # ----- internals -----

    def _consume_turn_time(self) -> None:
        """Debit elapsed from side-just-moved (board.turn pre-push), add increment."""
        if self._board is None:
            return
        self._clock.consume_turn(self._board.turn)

    def _remaining(self, side: chess.Color) -> float:
        """Live remaining for `side`, ticking down only on its turn."""
        if self._board is None:
            return self._clock.white_time if side == chess.WHITE else self._clock.black_time
        return self._clock.remaining(
            side,
            stm=self._board.turn,
            game_over=self._paused or self._board.is_game_over(),
        )

    async def _cancel_think(self) -> None:
        """Stop the current search; keep the engine alive for reuse.

        Tears down the transport only when the engine fails to acknowledge
        `stop` within the grace period (wedged/crashed). Callers that need
        the subprocess gone (swap, shutdown) must follow up with
        `_quit_engine`.
        """
        self._think_gen += 1
        think_task = self._think_task
        analysis = self._analysis
        self._think_task = None
        self._analysis = None
        await self._supervisor.cancel(think_task=think_task, analysis=analysis)

    async def _quit_engine(self) -> None:
        """Gracefully terminate the engine subprocess. Call after `_cancel_think`."""
        await self._supervisor.quit()

    async def _cancel_analysis(self) -> None:
        """Stop the infinite-analysis loop gracefully.

        Sends UCI `stop` via AnalysisResult.stop(), then awaits the task
        briefly. Falls back to task cancellation if the engine doesn't
        wind down within the grace period -- keeps the engine process
        alive across analysis toggles (avoids re-warming hash/NN).
        """
        if self._analysis is not None:
            try:
                self._analysis.stop()
            except Exception:
                pass
        if self._analysis_task and not self._analysis_task.done():
            try:
                await asyncio.wait_for(
                    asyncio.shield(self._analysis_task), timeout=_ANALYSIS_STOP_GRACE_SECONDS,
                )
            except asyncio.TimeoutError:
                self._analysis_task.cancel()
                try:
                    await self._analysis_task
                except (asyncio.CancelledError, Exception):
                    pass
            except (asyncio.CancelledError, Exception):
                pass
        self._analysis_task = None
        self._analysis = None

    async def _cancel_tick(self) -> None:
        if self._tick_task and not self._tick_task.done():
            self._tick_task.cancel()
            try:
                await self._tick_task
            except (asyncio.CancelledError, Exception):
                pass
        self._tick_task = None

    def _start_tick(self) -> None:
        if self._tick_task is None or self._tick_task.done():
            self._tick_task = asyncio.create_task(self._tick_loop())

    async def _tick_loop(self) -> None:
        try:
            while self._has_game:
                if self._board.is_game_over():
                    break
                await self._publish_clock()
                # Detect flag fall.
                if self._remaining(self._board.turn) <= 0.0:
                    await self._handle_flag_fall()
                    return
                await asyncio.sleep(CLOCK_TICK_INTERVAL)
        except asyncio.CancelledError:
            return
        except Exception:
            log.error("clock tick loop crashed", exc_info=True)

    async def _handle_flag_fall(self) -> None:
        async with self._lock:
            if not self._has_game:
                return
            loser = side_to_move(self._board)
            game_id = self._game_id
            await self._cancel_think()
            # Loser is the side to move when the flag fell.
            result = loser_result(loser == SIDE_WHITE)
            self._maybe_save_pgn(result=result, termination=_TERM_TIME_FORFEIT)
            self._stash_recents_payload(result=result, termination=_TERM_TIME_FORFEIT)
        await self._announce_game_end(game_id, {_RESULT_KEY: "timeout", "loser": loser})
        async with self._lock:
            # Only clear if the same game is still active. A racing
            # new_game / enter_view_mode between the two critical sections
            # may have replaced the game; in that case we must not trample
            # the freshly-installed state.
            if self._game_id == game_id:
                self._game_id = None
                self._board = None
                self._clear_store()

    async def _engine_to_move(self) -> None:
        self._think_task = asyncio.create_task(self._think_and_play())

    async def _announce_game_end(self, game_id: str, payload: dict) -> None:
        # Flush BEFORE announcing: clients react to game_result by
        # loading the finished game from recents (auto view mode).
        await self._flush_recents_save()
        await self._bus.publish(Event(kind=EVT_GAME_RESULT, game_id=game_id, payload=payload))

    async def _publish_search_start(self, game_id: str) -> None:
        """Blank the live engine panel; the search's info events refill it."""
        await self._bus.publish(Event(kind=EVT_ENGINE_SEARCH_START, game_id=game_id, payload={}))

    async def _publish_error(self, game_id: str, error: str, **fields) -> None:
        await self._bus.publish(
            Event(kind=EVT_SYSTEM, game_id=game_id, payload={ERROR_KEY: error, **fields})
        )

    def _search_is_current(self, game_id: str, gen: int) -> bool:
        """True while the game and search generation a search started
        under are still live (no takeback, new game, or cancel since)."""
        return self._board is not None and self._game_id == game_id and self._think_gen == gen

    async def _pump_engine_info(
        self,
        analysis,
        game_id: str,
        board: chess.Board,
        capture_score: dict | None = None,
    ) -> tuple[chess.engine.InfoDict, bool]:
        """Drain analysis info events, serialize + publish.

        Thin wrapper that pins HVE-specific behavior (eval POV honoring
        `play_eval_pov`) over the shared `pump_engine_info` loop. Returns
        the pump's (last_info, cancelled).
        """
        return await pump_engine_info(
            analysis,
            bus=self._bus,
            game_id=game_id,
            board=board,
            pov=self._eval_pov(board.turn),
            capture_score=capture_score,
        )  # cancel handled via asyncio task cancellation, not cancel_token

    async def _book_move(
        self, book: BookRef, played: list[str], game_id: str, gen: int,
    ) -> chess.Move | None:
        """Prefix-match book lookup, run off the event loop (a big book's
        first index build takes real time). A miss latches _out_of_book
        under the same game/gen guard a move commit uses, so a stale
        lookup can't latch a game started meanwhile."""
        uci = await asyncio.to_thread(
            book_reply, book.path, played, book.plies, book.order, book.anchor,
        )
        if uci is not None:
            return chess.Move.from_uci(uci)
        async with self._lock:
            if self._search_is_current(game_id, gen):
                self._out_of_book = True
        return None

    async def _search_round(
        self,
        engine,
        board: chess.Board,
        limit: chess.engine.Limit,
        game_id: str,
        root_moves: list[chess.Move] | None = None,
        capture_score: dict | None = None,
        *,
        options: dict,
    ) -> chess.Move | None:
        """One engine search with live info pumped to the bus, optionally
        restricted to `root_moves` (the difficulty pool). Returns the
        bestmove (None when the search was stopped before one)."""
        with await engine.analysis(
            board, limit=limit, root_moves=root_moves, options=options,
        ) as analysis:
            self._analysis = analysis
            try:
                await self._pump_engine_info(
                    analysis, game_id, board, capture_score=capture_score,
                )
                best = await analysis.wait()
            finally:
                self._analysis = None
        return best.move

    async def _probe_searchmoves(self, engine) -> bool:
        """True when the engine honors `go searchmoves` (cached per engine
        process). Restricted to a quiet move in a mate-in-1 position, a
        compliant engine must return the quiet move. The caller degrades
        a failed probe to full strength and notifies per move."""
        cached = self._searchmoves_ok
        if cached is not None and cached[0] is engine:
            return cached[1]
        probe_move = chess.Move.from_uci(PROBE_MOVE_UCI)
        limit = chess.engine.Limit(depth=PROBE_DEPTH, time=PROBE_MOVETIME_SECONDS)
        result = await engine.play(
            chess.Board(PROBE_FEN), limit, root_moves=[probe_move], options=_own_book_off(engine),
        )
        ok = result.move == probe_move
        if not ok:
            log.warning(
                "engine %s ignores searchmoves (probe returned %s); "
                "difficulty unavailable, playing at full strength",
                self._supervisor.engine_name or self.engine_path,
                result.move.uci() if result.move else None,
            )
        self._searchmoves_ok = (engine, ok)
        return ok

    async def _notify_difficulty_unavailable(self, game_id: str) -> None:
        """Publish the difficulty-unavailable notice. Sent on every
        degraded engine move; the client dedupes while its toast is up.
        Carries the engine's UCI id name so the details popup can call
        the engine out (empty when the engine never reported one)."""
        await self._publish_error(
            game_id, DIFFICULTY_UNAVAILABLE_ERROR, engine=self._supervisor.engine_name or "",
        )

    async def _visible_pool(
        self, engine, board: chess.Board, level: int, game_id: str, gen: int,
    ) -> list[chess.Move] | None:
        """Shallow off-clock sweep + blinding pass (spec steps 1-3): the
        level-blinded pool the real search may see. None when the
        game/generation changed mid-sweep."""
        # Sweep on a copy: the live board must not have stale state sent
        # mid-sweep while takeback/new-game can run concurrently.
        root = board.copy()
        moves = list(root.legal_moves)
        scores = await self._sweep_scores(engine, root, moves, game_id, gen)
        if scores is None:
            return None
        step = getattr(self._settings, "hve_removal_step", _DEFAULT_HVE_REMOVAL_STEP)
        wp_scale = getattr(
            self._settings, "hve_winprob_scale_cp", _DEFAULT_HVE_WINPROB_SCALE_CP,
        )
        wp_drop = getattr(
            self._settings, "hve_winprob_drop_cap", _DEFAULT_HVE_WINPROB_DROP_CAP,
        )
        relief_gain = getattr(
            self._settings, "hve_deficit_relief_gain", _DEFAULT_HVE_DEFICIT_RELIEF_GAIN,
        )
        relief_cap = getattr(
            self._settings, "hve_deficit_relief_cap", _DEFAULT_HVE_DEFICIT_RELIEF_CAP,
        )
        indices, relief = candidate_pool(
            scores, level, HVE_DIFFICULTY_MAX, step, wp_scale, wp_drop,
            relief_gain, relief_cap,
        )
        pool = [moves[i] for i in indices]
        log.info(
            "difficulty %d relief %.2f: pool %s of %d legal moves",
            level, relief, [m.uci() for m in pool], len(moves),
        )
        return pool

    async def _sweep_scores(
        self, engine, root: chess.Board, moves: list[chess.Move], game_id: str, gen: int,
    ) -> list[float] | None:
        """Mover-POV cp per move in `moves` (spec step 1): one MultiPV
        search if supported, `searchmoves` per move for any it leaves
        unscored. None when cancelled mid-sweep."""
        clamp = getattr(self._settings, "hve_score_clamp_cp", _DEFAULT_HVE_SCORE_CLAMP_CP)
        floor_s = getattr(
            self._settings, "hve_sweep_movetime_seconds",
            _DEFAULT_HVE_SWEEP_MOVETIME_SECONDS,
        )
        budget_s = getattr(
            self._settings, "hve_sweep_budget_seconds",
            _DEFAULT_HVE_SWEEP_BUDGET_SECONDS,
        )
        book_off = _own_book_off(engine)
        per_move_s = max(floor_s, budget_s / len(moves))
        scores: dict[chess.Move, float] = {}
        lines = self._sweep_multipv_lines(engine, len(moves))
        if lines > 1:
            scores = await self._multipv_scores(
                engine, root, lines, chess.engine.Limit(time=per_move_s * lines),
                book_off, clamp, game_id, gen,
            )
            log.info("sweep: MultiPV %d scored %d of %d legal moves", lines, len(scores), len(moves))
        limit = chess.engine.Limit(time=per_move_s)
        for mv in moves:
            if not self._search_is_current(game_id, gen):
                return None
            if mv in scores:
                continue
            # Keep the sweep off-clock as it runs: without this the
            # engine clock visibly counts down (and can even flag)
            # during the sweep.
            self._clock.start_turn()
            info = await engine.analyse(root, limit, root_moves=[mv], options=book_off)
            score = info.get(_INFO_SCORE)
            if score is None:
                log.warning("sweep: no score for %s; treating as 0cp", mv.uci())
                scores[mv] = 0.0
                continue
            scores[mv] = mover_cp(score.pov(chess.WHITE), root.turn, clamp)
        return [scores[mv] for mv in moves]

    async def _multipv_scores(
        self, engine, root: chess.Board, lines: int, limit: chess.engine.Limit,
        options: dict, clamp: float, game_id: str, gen: int,
    ) -> dict[chess.Move, float]:
        """Mover-POV cp per root move from the final exact MultiPV lines;
        a move on two lines (one stale from a stopped depth) keeps the deeper."""
        with await engine.analysis(root, limit, multipv=lines, options=options) as analysis:
            self._analysis = analysis
            try:
                final = await self._off_clock(_final_lines(analysis), analysis, game_id, gen)
            finally:
                self._analysis = None
        best: dict[chess.Move, tuple[int, float]] = {}
        for info in final.values():
            if any(info.get(key) for key in _INFO_BOUNDS):
                continue
            mv, depth = info[_INFO_PV][0], info.get(_INFO_DEPTH, 0)
            prev = best.get(mv)
            if prev is None or depth > prev[0]:
                score = info[_INFO_SCORE].pov(chess.WHITE)
                best[mv] = (depth, mover_cp(score, root.turn, clamp))
        return {mv: cp for mv, (_, cp) in best.items()}

    def _sweep_multipv_lines(self, engine, n_moves: int) -> int:
        """0 = per-move sweep."""
        if not getattr(self._settings, "hve_sweep_multipv", _DEFAULT_HVE_SWEEP_MULTIPV):
            return 0
        return multipv_cap(engine, n_moves)

    async def _off_clock(self, coro, analysis, game_id: str, gen: int):
        """Await `coro` with the turn stopwatch held at zero. Once stale,
        stop `analysis`: a raw `stop` that raced ahead of its `go` is lost."""
        task = asyncio.create_task(coro)
        try:
            while not task.done():
                if self._search_is_current(game_id, gen):
                    self._clock.start_turn()
                else:
                    analysis.stop()
                await asyncio.wait({task}, timeout=_SWEEP_CLOCK_HOLD_SECONDS)
            return task.result()
        finally:
            task.cancel()

    async def _handle_engine_termination(self, engine, game_id: str, gen: int) -> None:
        """Drop the dead engine reference and surface the crash unless it
        was a deliberate teardown (takeback/shutdown bumped the
        generation)."""
        if self._engine is engine:
            self._engine = None
        if self._think_gen == gen:
            log.error("engine crashed mid-search")
            await self._cancel_tick()
            await self._publish_error(game_id, _ERR_ENGINE_TERMINATED)
        else:
            log.info("engine terminated (takeback or shutdown)")

    async def _think_and_play(self) -> None:
        async with self._lock:
            if not self._has_game:
                return
            game_id = self._game_id
            board = self._board
            gen = self._think_gen
            # Book gate: armed, not latched out, startpos game. The played
            # moves are snapshotted under the lock; the lookup itself runs
            # outside it and commits under the usual cancel guard.
            book = (
                self._book
                if not self._out_of_book and self._start_fen is None
                else None
            )
            played = [m.uci() for m in board.move_stack]
        # Book move: skip the search entirely. _commit_engine_move re-acquires
        # the lock under the same cancel guard as a finished search would.
        if book is not None:
            book_move = await self._book_move(book, played, game_id, gen)
            if book_move is not None:
                # Blank the live engine panel: without this, a prior
                # search's info (possibly from a taken-back position)
                # would sit under an instant book reply.
                await self._publish_search_start(game_id)
                await self._commit_engine_move(book_move, {}, game_id, gen)
                return
        async with self._lock:
            if not self._search_is_current(game_id, gen):
                return
            try:
                engine = await self._ensure_engine()
            except Exception:
                log.error("could not start engine for search", exc_info=True)
                return
        difficulty = getattr(self._settings, HVE_DIFFICULTY_KEY, HVE_DIFFICULTY_MAX)
        # Below max difficulty (and with a searchmoves-compliant engine):
        # off-clock sweep + blinding pass build the visible pool; the
        # normal search below is then restricted to it. A failed probe
        # degrades to full strength and notifies on every such move.
        pool: list[chess.Move] | None = None
        if difficulty < HVE_DIFFICULTY_MAX:
            try:
                if not await self._probe_searchmoves(engine):
                    await self._notify_difficulty_unavailable(game_id)
                else:
                    # Blank stale info for the silent sweep; the
                    # restricted search repopulates the panel.
                    await self._publish_search_start(game_id)
                    pool = await self._visible_pool(engine, board, difficulty, game_id, gen)
                    if pool is None:
                        return  # cancelled mid-sweep
                    # Sweep was off-clock; the restricted search runs
                    # on-clock from a fresh turn stopwatch.
                    async with self._lock:
                        if not self._search_is_current(game_id, gen):
                            return
                        self._clock.start_turn()
            except chess.engine.EngineTerminatedError:
                await self._handle_engine_termination(engine, game_id, gen)
                return
            except (asyncio.CancelledError, RuntimeError, BrokenPipeError):
                return
        # Use the live remaining time, not the snapshot at turn start.
        white_clock = self._remaining(chess.WHITE)
        black_clock = self._remaining(chess.BLACK)
        limit = chess.engine.Limit(
            white_clock=white_clock,
            black_clock=black_clock,
            white_inc=self._clock.tc.increment_seconds,
            black_inc=self._clock.tc.increment_seconds,
        )
        # Clear the live engine panel at search start; real info events will
        # repopulate it. The book branch publishes the same clear before
        # committing, so the panel is blank after a book move -- the
        # signal we want.
        await self._publish_search_start(game_id)
        captured: dict = {}
        try:
            best = await self._search_round(
                engine, board, limit, game_id,
                root_moves=pool,
                capture_score=captured,
                options={} if pool is None else _own_book_off(engine),
            )
            if best is None:
                return
        except chess.engine.EngineTerminatedError:
            await self._handle_engine_termination(engine, game_id, gen)
            return
        except (asyncio.CancelledError, RuntimeError, BrokenPipeError):
            return
        await self._commit_engine_move(best, captured, game_id, gen)

    async def _commit_engine_move(
        self, move: chess.Move, captured: dict, game_id: str, gen: int,
    ) -> None:
        """Apply the engine's chosen move (book or search) under the lock,
        with the cancel guard, clock/eval bookkeeping, publish, and end
        check. Shared by the book branch and the search bestmove path."""
        async with self._lock:
            if not self._search_is_current(game_id, gen):
                # Search was cancelled; ignore its bestmove.
                return
            self._clock.append_snapshot()
            self._consume_turn_time()
            self._board.push(move)
            self._eval_history.append(captured or None)
            if self._play_comments is not None:
                self._play_comments.append(None)
            await self._persist()
            await self._publish_board()
            await self._publish_clock()
            ended = self._is_ended()
            if ended:
                end_game_id, end_payload = self._finalize_game_locked()
            else:
                self._maybe_save_pgn()
        if ended:
            await self._cancel_tick()
            await self._announce_game_end(end_game_id, end_payload)

    async def _fail_analysis_start(self, game_id: str, detail: str) -> None:
        """Analysis engine failed to start: leave ANALYZING so the client
        doesn't hang, and surface a descriptive failure over the bus instead
        of silently no-opping. All gated on still being in ANALYZING so a
        concurrent stop wins (no spurious toast)."""
        async with self._lock:
            if self._mode is Mode.ANALYZING:
                self._mode = self._pre_analysis_mode
                await self._publish_board()
                await self._publish_clock()
                await self._publish_error(game_id, "analysis_engine_failed", detail=detail)

    async def _run_analysis(self, game_id: str, board: chess.Board) -> None:
        """Drive analysis on a dedicated engine instance.

        A throwaway process avoids re-configuring + reverting Threads on the
        play engine (and any state bleed it could cause). Killed on exit.
        Spawn + settings-derived options are owned by the shared
        engine-analysis helper so this stays in sync with the AI tool.
        """
        try:
            # Engine-only analysis runs on the configured analysis engine
            # (resolve_analysis), never the play engine -- a missing registry
            # surfaces as a failure below rather than quietly using the wrong one.
            sup = make_analysis_supervisor(self._engines, self._settings, self._bus)
            engine, cleanup = await spawn_analysis_engine(sup, self._settings)
        except Exception as exc:
            log_spawn_failure(exc, "analysis")
            await self._fail_analysis_start(game_id, str(exc))
            return
        await self._publish_search_start(game_id)
        want = getattr(self._settings, ANALYSIS_MULTIPV_KEY, _DEFAULT_ANALYSIS_MULTIPV)
        try:
            with await engine.analysis(board, multipv=multipv_cap(engine, want) or None) as analysis:
                self._analysis = analysis
                await self._pump_engine_info(analysis, game_id, board)
                best = await analysis.wait()
                if best.move:
                    await self._bus.publish(Event(
                        kind=EVT_ENGINE_INFO, game_id=game_id,
                        payload={"pv_uci": [best.move.uci()]},
                    ))
        except chess.engine.EngineTerminatedError:
            log.error("engine crashed mid-analysis")
            await self._publish_error(game_id, _ERR_ENGINE_TERMINATED)
        except (asyncio.CancelledError, RuntimeError, BrokenPipeError):
            return
        finally:
            self._analysis = None
            # cleanup() is documented to swallow quit/pipe errors;
            # no surrounding try needed (and the previous narrow tuple
            # missed OSError from Windows proactor on pipe close).
            await cleanup()

    def _opening_payload(self) -> dict | None:
        """Opening reached on the board, for the board_update payload."""
        hit = self._board_opening()
        return {"eco": hit.eco, "name": hit.name} if hit is not None else None

    def _view_moves_san(self) -> list[str]:
        """Full-game SAN list for view mode (the UI highlights one ply via
        cursor; in play mode the moves come straight off the live board)."""
        full_board = board_from(self._start_fen)
        out: list[str] = []
        for m in self._view_full_moves:
            out.append(full_board.san(m))
            full_board.push(m)
        return out

    def _view_payload(self) -> dict:
        """Build the per-event view-mode payload (cursor, eval, comment,
        game_over, result/termination). Only called when self._viewing is
        True; reads only view-mode attrs + self._board."""
        # Eval at the cursor = eval recorded for the last played move.
        # cursor==0 means initial position, no move yet -> no eval.
        eval_at_cursor = _ply_entry(self._view_eval_history, self._view_cursor)
        has_any_eval = (
            self._view_eval_history is not None
            and any(e is not None for e in self._view_eval_history)
        )
        comment_at_cursor = (
            self._view_root_comment
            if self._view_cursor == 0
            else _ply_entry(self._view_comments, self._view_cursor)
        )
        has_any_comment = (
            self._view_root_comment is not None
            or (
                self._view_comments is not None
                and any(c is not None for c in self._view_comments)
            )
        )
        outcome = self._board.outcome()
        pgn_result = self._view_pgn_result
        has_pgn_result = bool(pgn_result) and pgn_result != UNKNOWN_RESULT
        # UI disables Play-from-here when the cursor lands on a finished
        # position (mirror of the backend guard). game_over is true for
        # forced endings AND claimable draws recorded in the PGN headers.
        game_over = outcome is not None or (
            has_pgn_result and self._view_cursor == len(self._view_full_moves)
        )
        if outcome is not None:
            result_termination = {
                _RESULT_KEY: outcome.result(),
                _TERMINATION_KEY: _outcome_termination(outcome),
            }
        elif has_pgn_result:
            termination = self._view_pgn_termination
            if termination == _TERM_NORMAL:
                termination = _claimable_draw(self._board) or termination
            result_termination = {_RESULT_KEY: pgn_result, _TERMINATION_KEY: termination}
        else:
            result_termination = {}
        return {
            "cursor": self._view_cursor,
            "total_plies": len(self._view_full_moves),
            "white_name": self._view_white_name,
            "black_name": self._view_black_name,
            "eval": eval_at_cursor,
            "has_eval": has_any_eval,
            "comment": comment_at_cursor,
            "has_comment": has_any_comment,
            "game_over": game_over,
            # A live clone's player color, so the client can restore the
            # board POV on remount (the board event's human_white is null in
            # view mode). None for other views.
            "resume_human_white": (
                self._suspended_play.human_white if self._suspended_play else None
            ),
            _VIEW_HASH_KEY: self._view_hash,
            _VIEW_SUMMARY_KEY: self._view_summary,
            **self._comment_nav(self._view_cursor),
            **result_termination,
        }

    def _board_event(self) -> Event:
        assert self._has_game
        if self._viewing:
            moves_san = self._view_moves_san()
            view_payload = self._view_payload()
            # Whole game's evals (white POV) for the eval strip; the gauge
            # reads the cursor's eval from view_payload.
            eval_history = (
                self._view_eval_history[:len(self._view_full_moves)]
                if self._view_eval_history is not None
                else None
            )
        else:
            moves_san = _moves_san(self._board, self._start_fen)
            view_payload = None
            # Per-ply engine eval (white POV, None on human plies). Drives the
            # Play eval strip; the client maps to engine POV.
            eval_history = list(self._eval_history)
        return Event(
            kind=EVT_BOARD_UPDATE,
            game_id=self._game_id,
            payload={
                FEN_KEY: self._board.fen(),
                _TURN_KEY: side_to_move(self._board),
                "ply": self._board.ply(),
                "moves_san": moves_san,
                "last_move": self._board.peek().uci() if self._board.move_stack else None,
                # human_white is meaningless in view mode (the user isn't
                # playing); omit so the UI's local flip isn't clobbered.
                "human_white": None if self._viewing else self._human_white,
                "engine_name": self._engine_name,
                "player_name": self._player_name,
                "opening": self._opening_payload(),
                "tablebase": {
                    "halfmove_clock": self._board.halfmove_clock,
                    **(self._tb.probe(self._board) or {} if self._tb else {}),
                },
                _ANALYZING_KEY: self._analysis_mode,
                _AI_ANALYSIS_KEY: self.ai_analysis,
                _ENGINE_ANALYSIS_ELAPSED_KEY: self._engine_analysis_elapsed_ms(),
                _IN_PROGRESS_KEY: self._in_progress,
                "editing": self._editing,
                "view": view_payload,
                "eval_history": eval_history,
            },
        )

    def _clock_payload(
        self, white_time: float | None, black_time: float | None,
        *, running: bool, paused: bool,
    ) -> dict:
        return {
            "white_time": white_time,
            "black_time": black_time,
            _TURN_KEY: side_to_move(self._board),
            "running": running,
            "paused": paused,
            _ANALYZING_KEY: self._analysis_mode,
        }

    def _clock_event(self) -> Event:
        assert self._has_game
        if self._viewing:
            # Historical clocks at the cursor when the imported PGN carried
            # [%clk]; otherwise null so the UI can render dashes. Either way
            # the clocks are frozen and the UI should style them as disabled.
            wt: float | None = None
            bt: float | None = None
            if self._view_clock_history:
                idx = min(self._view_cursor, len(self._view_clock_history) - 1)
                wt, bt = self._view_clock_history[idx]
            payload = self._clock_payload(wt, bt, running=False, paused=False)
            payload[VIEWING_KEY] = True
        else:
            payload = self._clock_payload(
                self._remaining(chess.WHITE), self._remaining(chess.BLACK),
                running=self._clock_running, paused=self._paused,
            )
        return Event(kind=EVT_CLOCK_TICK, game_id=self._game_id, payload=payload)

    def _is_ended(self) -> bool:
        """True if the game is over, including claimable draws when auto_claim_draws is on."""
        assert self._board is not None
        if self._board.is_game_over():
            return True
        if getattr(self._settings, AUTO_CLAIM_DRAWS_KEY, True):
            return _claimable_draw(self._board) is not None
        return False

    async def _publish_board(self) -> None:
        await self._bus.publish(self._board_event())

    async def _publish_clock(self) -> None:
        if not self._has_game:
            return
        await self._bus.publish(self._clock_event())

    def _finalize_game_locked(self) -> tuple[str, dict]:
        """Caller MUST hold self._lock -- clearing in the same critical
        section as the game-over detection prevents /game/sync from
        republishing the just-ended board as if the game were live."""
        assert self._lock.locked(), "_finalize_game_locked called without lock"
        assert self._has_game
        outcome = self._board.outcome()
        if outcome:
            result, termination = outcome.result(), _outcome_termination(outcome)
        elif (claimable := _claimable_draw(self._board)) is not None:
            result, termination = DRAW, claimable
        else:
            result, termination = UNKNOWN_RESULT, UNKNOWN_TERMINATION
        self._maybe_save_pgn(result=result, termination=termination)
        self._stash_recents_payload(result=result, termination=termination)
        self._clear_store()
        game_id = self._game_id
        self._game_id = None
        self._board = None
        return game_id, {_RESULT_KEY: result, _TERMINATION_KEY: termination}

    def _start_stamp(self) -> str:
        """Game-start wall time for file names; stable across autosaves."""
        wall = self._game_started_wall or time.time()
        return datetime.datetime.fromtimestamp(wall).strftime(_FILE_TIMESTAMP_FORMAT)

    def _make_pgn_filename(self, white: str, black: str) -> str:
        return (
            f"sturddle-{self._start_stamp()}-{_safe_name(white)}"
            f"-vs-{_safe_name(black)}{_PGN_SUFFIX}"
        )

    def _build_play_game_pgn(
        self, *, result: str = UNKNOWN_RESULT, termination: str = UNTERMINATED,
    ) -> tuple[str, str, str] | None:
        """Build a play-mode PGN from the live board, headers, opening,
        time control, clocks, and eval history. Returns (pgn_text,
        white, black) or None when there's nothing to build (no game or
        no moves). Caller is responsible for the lock when serializing
        with concurrent mutators.

        Shared by ``get_pgn_text`` (download), ``_maybe_save_pgn`` (disk
        autosave), and ``_stash_recents_payload`` (recent-imports save).
        """
        if not self._has_game:
            return None
        if not self._board.move_stack:
            return None
        white, black = self.play_side_names(self._human_white)
        headers = _pgn_headers(_PGN_EVENT_PLAY, white, black)
        hit = self._board_opening()
        opening = (hit.eco, hit.name) if hit is not None else None
        tc = None
        if self._clock.tc.initial_seconds:
            tc = (int(self._clock.tc.initial_seconds), int(self._clock.tc.increment_seconds))
        # Comments slice must match move_stack length. _play_comments is
        # maintained in lockstep with the board by new_game (seed) and
        # take_back (pop), so just clip defensively in case the lengths
        # ever drift.
        n_plies = len(self._board.move_stack)
        comments = (
            list(self._play_comments[:n_plies])
            if self._play_comments is not None
            else None
        )
        pgn_text = build_pgn(
            start_fen=self._start_fen,
            moves_uci=[m.uci() for m in self._board.move_stack],
            clock_history=list(self._clock.history),
            final_clocks=(self._clock.white_time, self._clock.black_time),
            headers=headers,
            opening=opening,
            result=result,
            termination=termination,
            time_control=tc,
            eval_history=list(self._eval_history),
            comments=comments,
            root_comment=self._play_root_comment,
        )
        return pgn_text, white, black

    def get_pgn_text(self) -> tuple[str, str] | None:
        """Return (pgn_text, suggested_filename) for the current game, or None.

        Covers play mode (in-progress or finished) and view mode after a PGN
        import or a play_from_here fork.  Returns None when there is nothing
        to export (no board, no moves, or FEN-only view with no game history).
        """
        if self._board is None:
            return None

        if self._viewing and self._view_original_text and not self._view_edited:
            # Verbatim round-trip: return original import bytes unchanged.
            # Covers zero-move PGNs (headers-only) as well as full games.
            # Skipped when structured state has diverged from the import
            # (e.g. annotation edit) -- fall through to _build_view_pgn.
            white = self._view_white_name or UNKNOWN_TAG_VALUE
            black = self._view_black_name or UNKNOWN_TAG_VALUE
            return self._view_original_text, self._make_pgn_filename(white, black)

        if self._viewing and not self._view_full_moves:
            return None  # FEN-only view with no verbatim text: nothing to export

        if self._viewing:
            built = self._build_view_pgn()
            if built is None:
                return None
            pgn_text, white, black = built
        else:
            built = self._build_play_game_pgn()
            if built is None:
                return None
            pgn_text, white, black = built

        return pgn_text, self._make_pgn_filename(white, black)

    def _build_view_pgn(self) -> tuple[str, str, str] | None:
        """Assemble a PGN from the live view-mode state. Returns
        (pgn_text, white, black) or None when there's nothing to build
        (no moves). Shared by ``get_pgn_text`` (download when no raw
        text is available) and ``commit_edit`` (annotation save: regen
        from the post-edit comment array).

        Always passes ``comments`` and ``root_comment`` to ``build_pgn``
        so user prose round-trips. Caller is responsible for holding
        the lock when serializing with concurrent mutators.
        """
        if not self._view_full_moves:
            return None
        result = self._view_pgn_result or UNKNOWN_RESULT
        termination = self._view_pgn_termination or UNTERMINATED
        white = self._view_white_name or UNKNOWN_TAG_VALUE
        black = self._view_black_name or UNKNOWN_TAG_VALUE
        # Event is the bare site (no player label): origin unknown after fork/rebuild.
        headers = _pgn_headers(_PGN_SITE, white, black)
        view_evals = (
            list(self._view_eval_history)
            if self._view_eval_history is not None
            else [None] * len(self._view_full_moves)
        )
        n_plies = len(self._view_full_moves)
        comments = (
            list(self._view_comments[:n_plies])
            if self._view_comments is not None
            else None
        )
        pgn_text = build_pgn(
            start_fen=self._start_fen,
            moves_uci=[m.uci() for m in self._view_full_moves],
            clock_history=list(self._view_clock_history) or None,
            final_clocks=(
                (self._view_final_white, self._view_final_black)
                if self._view_final_white is not None and self._view_final_black is not None
                else None
            ),
            headers=headers,
            result=result,
            termination=termination,
            eval_history=view_evals,
            comments=comments,
            root_comment=self._view_root_comment,
        )
        return pgn_text, white, black

    def _maybe_save_pgn(
        self, *, result: str = UNKNOWN_RESULT, termination: str = UNTERMINATED,
    ) -> Path | None:
        if not self._has_game:
            return None
        if self._viewing:
            return None
        if self._settings is None or not getattr(self._settings, PGN_AUTOSAVE_KEY, False):
            return None
        if not self._board.move_stack:
            return None

        raw = getattr(self._settings, PGN_DIR_KEY, None)
        if not raw:
            return None
        pgn_dir = Path(raw).expanduser()
        try:
            pgn_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            log.error("could not create PGN dir %s", pgn_dir, exc_info=True)
            return None

        try:
            built = self._build_play_game_pgn(result=result, termination=termination)
        except Exception:
            log.error("could not build PGN for autosave", exc_info=True)
            return None
        if built is None:
            return None
        pgn_text, _white, _black = built

        # Game-start timestamp keeps the path stable across per-move autosaves
        # and the final end-of-game write, so the file is overwritten in place.
        path = pgn_dir / f"{self._start_stamp()}-{self._game_id}{_PGN_SUFFIX}"
        try:
            atomic_write_text(path, pgn_text)
        except OSError:
            log.error("could not write PGN to %s", path, exc_info=True)
            return None
        log.info("saved PGN to %s", path)
        return path

    def _stash_recents_payload(self, *, result: str | None, termination: str) -> None:
        """Build the game's PGN + summary and stash on
        ``_pending_recents_save`` for the post-lock async flush, with the
        fork link it consumes. ``result`` None: a left game, still in
        progress.

        Caller MUST hold ``self._lock``. No-op when there's no recents
        store wired, no active game, no moves, or no game_id. Tagged
        with ``summary["source"]="play"`` so the UI can distinguish
        these from user-initiated imports.
        """
        assert self._lock.locked(), "_stash_recents_payload called without lock"
        fork_link = self._fork_link
        self._fork_link = None
        if self._recents is None:
            return
        try:
            built = self._build_play_game_pgn(
                result=result or UNKNOWN_RESULT, termination=termination,
            )
        except Exception:
            log.error("could not build PGN for recents save", exc_info=True)
            return
        if built is None:
            return
        pgn_text, white, black = built
        summary = self._play_summary(white=white, black=black, result=result)
        self._pending_recents_save = (pgn_text, summary, self._game_id, fork_link)

    def _play_summary(
        self, *, white: str, black: str, result: str | None,
    ) -> dict:
        return {
            "white": white,
            "black": black,
            "result": result,
            "side_to_move": side_to_move(self._board),
            "source": "play",
        }

    def play_game_summary(self) -> dict | None:
        """Minimal summary dict for the in-flight play game, matching the
        shape stashed for recents on game-end. Returns None when there's
        no live play game with moves. Labels the live clone."""
        if not self._has_game or not self._board.move_stack:
            return None
        white, black = self.play_side_names(self._human_white)
        return self._play_summary(white=white, black=black, result=None)

    async def _flush_recents_save(self) -> None:
        """Drain the stash set by _stash_recents_payload. Call AFTER
        releasing self._lock. Best-effort: a failure here must not
        block game-end signaling. Uses the stashed fork link, never the
        live field (the replacing operation has reset it)."""
        payload = self._pending_recents_save
        self._pending_recents_save = None
        if payload is None or self._recents is None:
            return
        text, summary, game_id, fork_link = payload
        try:
            await self._save_to_recents(text, summary, game_id, fork_link)
        except Exception:
            log.error("could not save finished game to recents", exc_info=True)

    async def _save_to_recents(
        self, text: str, summary: dict, game_id: str, fork_link: tuple[str, int] | None,
    ) -> str:
        """Write the game's recents row, recording its fork link. A user
        export may already have written an in-progress row for this
        game_id: replace_at swaps the new PGN in atomically (no game_id
        collision); save() covers the common no-prior-row case."""
        parent_game_id, fork_ply = fork_link if fork_link is not None else (None, None)
        old_hash = self._recents.hash_for_id(game_id)
        if old_hash is None:
            return await self._recents.save(
                fmt=FMT_PGN, text=text, summary=summary, game_id=game_id,
                parent_game_id=parent_game_id, fork_ply=fork_ply,
            )
        return await self._recents.replace_at(
            old_hash=old_hash, fmt=FMT_PGN,
            text=text, summary=summary, game_id=game_id,
            parent_game_id=parent_game_id, fork_ply=fork_ply,
        )

    async def export_to_recents(self) -> str | None:
        """User-driven save: write the in-progress play game to recents
        in addition to whatever download the caller does.

        Update-in-place semantics: if a row for this ``game_id`` already
        exists, ``replace_at`` swaps in the latest content (the same
        path used by edit-commit annotations). Avoids the collision the
        eventual game-end auto-save would otherwise hit.

        Carries the stashed fork link so a forked play game saved
        before finalization still records its parent_game_id + fork_ply.
        The link is consumed on success only; on write failure it stays
        live so a later finalization can still establish it.

        Returns the new hash, or ``None`` when there is nothing to save
        (no game, no moves, no recents store). View-mode games are
        already in recents -- nothing to do here.
        """
        log.info("xgame.export_to_recents called (mode=%s)", self._mode)
        if self._recents is None:
            log.info("xgame.export_to_recents: no recents wired")
            return None
        async with self._lock:
            # Save PGN pauses to freeze state and clock; accept PLAY
            # and PAUSED. View-mode games are already in recents.
            if self._mode not in (Mode.PLAY, Mode.PAUSED):
                log.info(
                    "xgame.export_to_recents: skip (mode=%s, not PLAY/PAUSED)",
                    self._mode,
                )
                return None
            built = self._build_play_game_pgn()
            if built is None:
                log.info("xgame.export_to_recents: build_pgn returned None")
                return None
            pgn_text, white, black = built
            summary = self._play_summary(white=white, black=black, result=None)
            game_id = self._game_id
            fork_link = self._fork_link
        log.info(
            "xgame.export_to_recents proceeding game_id=%s fork_link=%s",
            game_id, fork_link,
        )
        # Outside the lock: hit the recents store.
        try:
            result = await self._save_to_recents(pgn_text, summary, game_id, fork_link)
        except Exception:
            log.error("could not export play game to recents", exc_info=True)
            return None
        # Consume the link only after the write succeeded; on failure
        # leave it in place so a later finalization can still record it.
        async with self._lock:
            if self._fork_link == fork_link:
                self._fork_link = None
        return result
