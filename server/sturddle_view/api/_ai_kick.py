"""AI analysis turn kickoff + cancel, called from `/game/analysis/*`.

The client never talks to AI directly: it asks the server to start or
stop analysis, and the server picks the path (engine go-infinite or
AI agent) based on `settings.ai_enabled` at the session's start
(`hve.ai_analysis`). This module owns the AI
half of that choice -- bridging the coordinator, provider factory,
and HVE board snapshot at the API boundary.

Reads HVE state via its accessors (current_board / start_fen /
view_full_moves_san / pre_analysis_mode). Lives at the API boundary
to keep the coordinator free of HTTP/HVE plumbing.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

import chess
from fastapi import HTTPException, Request, status

from ..chess.board import color_name, moves_san
from ..chess.results import UNKNOWN_RESULT
from ..config import PROVIDER_OLLAMA
from ..env_utils import env_int
from ..llm import (
    COACH_MODE,
    COMMENTATOR_MODE,
    PromptMode,
    build_position_data,
    render_playbook,
    structural_playbook,
)
from ..llm.ollama import DEFAULT_BASE_URL as _DEFAULT_OLLAMA_BASE_URL, OllamaProvider
from ..openings import Opening
from ..play.human_vs_engine import live_hve
from ..play.mode import Mode
from ..play.opening_reply import book_ref_from_settings, probe_opening_reply

log = logging.getLogger(__name__)


# Per-comment + total annotation budgets (chars). Caps prompt size.
# Raise via env for larger-context models.
_PER_COMMENT_MAX_DEFAULT = 200
_TOTAL_COMMENT_MAX_DEFAULT = 1500
_PER_COMMENT_MAX_ENV = "SV_AI_ANNOTATION_PER_COMMENT_MAX"
_TOTAL_COMMENT_MAX_ENV = "SV_AI_ANNOTATION_TOTAL_MAX"
# A cap below one char renders nothing -- treated as a bad env value.
_ANNOTATION_CAP_MIN = 1
# Marker appended to a comment that was truncated mid-string.
_TRUNCATION_MARKER = "..."
_AI_FACTORY_MISSING = "AI provider factory not initialized"

# Plies past the matched opening line that still count as "in the opening"
# for the opening-theory directive; beyond it the game has left book and the
# steer is suppressed. Raise via env for slower book-to-middlegame handoffs;
# 0 means "only while exactly on the named line".
_OPENING_PHASE_SLACK_DEFAULT = 12
_OPENING_PHASE_SLACK_ENV = "SV_AI_OPENING_PHASE_SLACK_PLIES"


def _annotation_cap(env_name: str, default: int) -> int:
    return env_int(env_name, default, min_value=_ANNOTATION_CAP_MIN)


def ai_coordinator(state):
    """The app's AI coordinator, or None before it is wired."""
    return getattr(state, "ai_coordinator", None)


def require_ai_provider_factory(request: Request):
    """The app's per-turn provider factory; 503 before it is wired."""
    factory = getattr(request.app.state, "ai_provider_factory", None)
    if factory is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=_AI_FACTORY_MISSING,
        )
    return factory


def _cap_annotations(
    comments: list[str | None] | None,
    root_comment: str | None,
    per_comment_max: int,
    total_max: int,
) -> tuple[list[str | None] | None, str | None]:
    """Truncate each comment to `per_comment_max` chars (with marker),
    then drop trailing entries once the running total exceeds `total_max`.
    Returns (None, None) when nothing survives. Root comment is capped
    independently and counts against the total before per-ply entries.
    """
    capped_root: str | None = None
    budget = total_max
    if root_comment:
        capped_root = _truncate(root_comment, per_comment_max)
        budget -= len(capped_root)
    capped: list[str | None] | None = None
    if comments:
        capped = []
        for c in comments:
            if c is None:
                capped.append(None)
                continue
            if budget <= 0:
                capped.append(None)
                continue
            piece = _truncate(c, min(per_comment_max, budget))
            capped.append(piece)
            budget -= len(piece)
        if not any(p is not None for p in capped):
            capped = None
    return capped, capped_root


def _truncate(s: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(s) <= limit:
        return s
    # Marker would overflow the cap; drop it and hard-cut.
    if limit < len(_TRUNCATION_MARKER):
        return s[:limit]
    return s[:limit - len(_TRUNCATION_MARKER)] + _TRUNCATION_MARKER


def _san_history_for(hve) -> list[str]:
    """Pick the right move list to ship to the agent.

    View mode: the FULL game's moves. The current cursor position is
    carried by the FEN; everything past that ply is "future" the
    commentator can reference.

    Play mode: the live board's move_stack -- there is no future.
    """
    full = hve.view_full_moves_san()
    if full:
        return full
    return moves_san(hve.current_board(), hve.start_fen())


def _short_engine_name(full: str | None) -> str | None:
    # First whitespace token only: full UCI ids ("MyEngine 2.5.1-rc9.050226")
    # otherwise leak verbatim into model prose.
    if not full:
        return full
    return full.split()[0] or full


def _prompt_mode_for(hve) -> PromptMode:
    """Pick the persona from where analysis was entered.

    - View mode (replaying a PGN) -> commentator: third-person, can
      reference what happens later.
    - Anywhere else (live play, paused) -> coach: second-person.
    """
    if hve is None:
        return COACH_MODE
    if hve.pre_analysis_mode() is Mode.VIEWING:
        return COMMENTATOR_MODE
    return COACH_MODE


def _situation_for(hve, board: chess.Board, mode: PromptMode):
    """Playbook tags (docs/ai-playbook-spec.md). "Our side" is the human for
    the coach, the side to move for the commentator."""
    our_color = board.turn if mode == COMMENTATOR_MODE else hve.human_color()
    return hve.situation(our_color)


def _playbook_for(hve, board: chess.Board, mode: PromptMode) -> str:
    """Rendered plan line for the `plan` tool."""
    return render_playbook(_situation_for(hve, board, mode), mode, board.turn)


def live_playbook(state) -> str | None:
    """The plan line for the live position, in the persona the turn runs
    in (the narrator's `plan` tool); None without a live position."""
    hve = live_hve(state)
    board = hve.current_board() if hve is not None else None
    if board is None:
        return None
    return _playbook_for(hve, board, _prompt_mode_for(hve))


@dataclass(slots=True, frozen=True)
class TurnInputs:
    """What one AI turn is kicked with: the turn's position data, the
    book move (UCI) the loop accepts without a red-team hold, if any,
    its sibling theory moves for the board's secondary arrows, and the
    opening the game is in (prose naming it is linked to its line)."""

    position_data: str
    book_move_uci: str | None
    book_alternatives: tuple[str, ...]
    opening: Opening | None


async def _build_turn_inputs(hve, settings, eco_book) -> TurnInputs | None:
    """Build the position data (and book move, if any) for one turn from a
    single SAN walk."""
    if hve is None:
        return None
    board = hve.current_board()
    if board is None:
        return None
    opening = hve.lookup_opening()
    raw_result = hve.viewed_pgn_result()
    result = raw_result if raw_result and raw_result != UNKNOWN_RESULT else None
    san_history = _san_history_for(hve)
    # SAN at the current ply is the move played from the position under
    # review (view mode); None in play mode where there is no future.
    ply = len(board.move_stack)
    move_played = san_history[ply] if ply < len(san_history) else None
    mode = _prompt_mode_for(hve)
    annotations: list[str | None] | None = None
    root_annotation: str | None = None
    # Gate on the prompt persona, not Mode.VIEWING: keeps annotation
    # plumbing aligned with the commentator addendum that tells the
    # model how to weigh them.
    if mode == COMMENTATOR_MODE:
        raw_comments, raw_root = hve.view_game_comments()
        per_max = _annotation_cap(_PER_COMMENT_MAX_ENV, _PER_COMMENT_MAX_DEFAULT)
        total_max = _annotation_cap(_TOTAL_COMMENT_MAX_ENV, _TOTAL_COMMENT_MAX_DEFAULT)
        annotations, root_annotation = _cap_annotations(
            raw_comments, raw_root, per_max, total_max,
        )
    # Both personas: when the position is still in (or just past) the named
    # opening line, trigger the opening-theory directive (a related_openings
    # call + one grounded sentence). Coach teaches the plan as it is played;
    # commentator contrasts variations after the fact.
    in_opening = opening is not None and ply <= opening.ply + env_int(
        _OPENING_PHASE_SLACK_ENV, _OPENING_PHASE_SLACK_DEFAULT
    )
    # Theory fast path (see BOOK_REPLY_GUIDANCE): the reply rides the
    # message and clears the loop's red-team hold. Off-loop: the book's
    # first index build is slow. The armed ref's anchor is the game-start
    # cursor, so it names the engine's own line. View mode: the move
    # played here is the reply whenever theory knows it.
    reply = None
    if hve.start_fen() is None:
        reply = await asyncio.to_thread(
            probe_opening_reply,
            eco_book,
            hve.book_ref() or book_ref_from_settings(settings),
            board.copy(),
            opening,
            board.parse_san(move_played).uci() if move_played else None,
        )
    else:
        log.info("opening reply: probe skipped (custom start FEN)")
    position_data = build_position_data(
        fen=board.fen(),
        san_history=san_history,
        engine_name=_short_engine_name(hve.engine_display_name()),
        opening_eco=opening.eco if opening else None,
        opening_name=opening.name if opening else None,
        result=result,
        move_played=move_played,
        annotations=annotations,
        root_annotation=root_annotation,
        in_opening=in_opening,
        book_reply=reply,
        player_side=color_name(hve.human_color()) if mode == COACH_MODE else None,
        plan_line=structural_playbook(_situation_for(hve, board, mode)),
    )
    if reply is None:
        return TurnInputs(position_data, None, (), opening)
    return TurnInputs(
        position_data, reply.uci, tuple(a.uci for a in reply.alternatives), opening,
    )


async def _evict_stale_ollama_models(base_url: str, target_model: str) -> None:
    """Ask the daemon (/api/ps) what's loaded and evict anything other
    than `target_model`. All failures swallowed: worst case is the
    daemon's own "resource limits" error on the next load."""
    if not target_model:
        log.debug("%s: no target model selected; skipping stale-model evict", PROVIDER_OLLAMA)
        return
    provider = OllamaProvider(base_url=base_url, model="")
    try:
        loaded = await provider.list_loaded_models()
    except Exception as exc:
        log.warning("%s: list_loaded_models failed: %s", PROVIDER_OLLAMA, exc)
        return
    for name in loaded:
        if name == target_model:
            continue
        try:
            await provider.evict_model(name)
            log.info("%s: evicted stale model %s", PROVIDER_OLLAMA, name)
        except Exception as exc:
            log.warning("%s: evict_model(%s) failed: %s", PROVIDER_OLLAMA, name, exc)


def _on_turn_done(task: asyncio.Task, state) -> None:
    # Read the result so asyncio doesn't warn about an unretrieved
    # exception. The coordinator already logs + publishes a done event
    # with error/error_detail for any failure it sees.
    if task.cancelled():
        return
    if task.exception() is None:
        return
    # Identity guard: a later turn may have started after this one errored
    # (user re-Analyzed). Only the still-current task may exit ANALYZING --
    # else this stale callback tears down the live turn's mode.
    if task is not getattr(state, "ai_task", None):
        return
    hve = live_hve(state)
    if hve is None:
        return
    # A turn that died never produced analysis: exit ANALYZING so the
    # server doesn't sit in a mode with no turn running. The callback is
    # sync, so schedule it; pin the task on state (same GC hazard as the
    # turn task -- an unreferenced task can be reaped mid-flight).
    state.ai_stop_task = asyncio.ensure_future(hve.stop_analysis())


async def start_ai_turn(request: Request) -> None:
    """Kick one AI analysis turn. Idempotent w.r.t. start_analysis --
    callers should invoke this only for an AI session (`hve.ai_analysis`).

    Raises HTTPException on configuration/provider errors so the
    /game/analysis/start endpoint can surface them as 4xx/5xx.
    """
    coord = ai_coordinator(request.app.state)
    if coord is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AI coordinator not initialized",
        )
    factory = require_ai_provider_factory(request)
    s = request.app.state.settings
    if (s.ai_provider or "").lower() == PROVIDER_OLLAMA:
        base_url = s.ai_base_url or _DEFAULT_OLLAMA_BASE_URL
        await _evict_stale_ollama_models(base_url, s.ai_model or "")
    hve = request.app.state.hve
    game_id = getattr(hve, "game_id", None) if hve else None
    inputs = await _build_turn_inputs(
        hve, s, getattr(request.app.state, "openings", None)
    )
    mode = _prompt_mode_for(hve)
    # Latest-start-wins: hard-stop any in-flight turn first. run() holds a
    # single lock for the whole turn, so without this the new turn queues
    # behind the old one instead of superseding it. Idempotent; no-op if idle.
    await coord.cancel()
    # Build the provider per turn so settings changes (model, base URL,
    # API key) flow through without a coordinator rebuild. Not in the
    # hot path -- happens once per AI turn.
    try:
        provider = factory()
    except Exception as e:
        # Surfaced to the client as HTTP 500 with the message; the stack
        # is noise (config/build failure, not an internal bug).
        log.error("AI provider factory failed: %s", e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"AI provider error: {e}",
        ) from e
    # Pin the task on app.state so the event loop holds a strong ref --
    # asyncio GC can otherwise reap an unreferenced task mid-flight.
    task = asyncio.create_task(
        coord.run(
            game_id=game_id,
            provider=provider,
            position_data=inputs.position_data if inputs else None,
            book_move_uci=inputs.book_move_uci if inputs else None,
            book_alternatives=inputs.book_alternatives if inputs else (),
            opening=inputs.opening if inputs else None,
            mode=mode,
            max_tool_rounds=s.ai_max_tool_rounds,
            verifier_max_rounds=s.ai_verifier_max_rounds,
        )
    )
    state = request.app.state
    state.ai_task = task
    task.add_done_callback(lambda t: _on_turn_done(t, state))


async def cancel_ai_turn(request: Request) -> None:
    """Cancel any in-flight AI turn. No-op if nothing is running."""
    coord = ai_coordinator(request.app.state)
    if coord is None:
        return
    await coord.cancel()
