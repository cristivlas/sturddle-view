"""AI analysis coordinator.

Owns the LLM session for live play. Drains the provider's chunk stream
onto the websocket event bus as `ai_info` events.

Runs a multi-turn agent loop: each round = one `provider.stream()` call.
On a tool_use chunk the coordinator dispatches via the registry, appends
assistant + tool_result messages, and runs another round. Bounded by
MAX_TOOL_ROUNDS so a stuck model can't burn budget forever.

Tuned and live-tested: see "Stability" in docs/ai-analysis-spec.md before
changing the round loop or the final check.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
import re
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, fields, replace
from typing import Any, AsyncIterator, Awaitable, Callable, Iterable, Sequence

import chess

from ..config import (
    _DEFAULT_AI_MAX_RECOMMEND_FAILURES,
    _DEFAULT_AI_MAX_SAME_CALLS,
    _DEFAULT_AI_MAX_TOOL_ROUNDS,
    _DEFAULT_AI_VERIFIER_MAX_ROUNDS,
)
from ..env_utils import env_bool, env_int
from ..error_detail import ERROR_KEY, REASON_KEY
from ..events import (
    ENVELOPE_GAME_ID,
    ENVELOPE_KIND,
    ENVELOPE_PAYLOAD,
    EVT_AI_INFO,
    EVT_AI_OPENING_LINKS,
    EVT_AI_POSITION_NOTE,
    EVT_AI_RECOMMENDATION,
    EVT_AI_THINKING,
    EVT_AI_TOOL_CALL,
    EVT_AI_TOOL_CALL_COMPLETE,
    EVT_AI_TOOL_CALL_FAILED,
    EVT_AI_TURN_INFO,
    EVT_AI_USAGE,
    Event,
    EventBus,
)
from ..llm import (
    ContextFull,
    HARNESS_TAG,
    LLMProvider,
    Message,
    PromptMode,
    ProviderChunk,
    ProviderUsage,
    TOOL_SIGNATURE_KEY,
    ToolRegistry,
    ToolSpec,
    UnknownToolError,
    assemble_system_prompt,
    open_transcript,
    split_narrator_steers,
    strip_markdown_stream,
    turn_request,
)
from ..llm.base import PROVIDER_OUTPUT_KEY, TOOL_RESULT_BLOCK
from ..llm.prompts import RED_TEAM_WHEN_SLOT, assemble_explain_prompt
from ..llm.cancel import CancelToken
from ..chess.san_patterns import SAN_CASTLE, SAN_PAWN_CAPTURE, SAN_PIECE_MOVE
from ..llm.position_check import (
    describe_square,
    find_tool_mentions,
    has_position_flags,
    iter_false_bishop_color_refs,
    iter_false_claim_squares,
    iter_false_file_claims,
    iter_false_file_openness,
    iter_false_illegality_claims,
    iter_false_occupancy_claims,
    iter_false_tactic_claims,
    handled_continuation_spans,
    iter_illegal_continuations,
    iter_illegal_moves,
    iter_illegal_pawn_moves,
    iter_illegal_piece_moves,
    iter_illegal_square_moves,
    iter_stm_moves,
    iter_tool_label_leaks,
    truncate_at_future_line,
)
from ..llm.position_judge import POSITION_JUDGE_CALL_NAME, judge_other_position
from ..llm.tool_progress import ProgressReporter, StepFinisher, reporting_progress
from ..llm.tools import (
    DETAIL_KEY,
    INVALID_INPUT_ERROR,
    MALFORMED_TOOL_ARGUMENTS_ERROR,
    TOOL_FAILED_ERROR,
    TOOL_NAME_KEY,
    UNKNOWN_TOOL_ERROR,
    object_schema,
    string_prop,
    tool_error,
)
from ..openings import Opening, find_opening_names
from .engine_analysis import RunClock
from .tools_engine import (
    AIM_HORIZON,
    AIM_KEY,
    ANALYZE_TOOL_NAME,
    FEN_KEY,
    INVALID_MOVE_ERROR,
    LINE_KEY,
    MATERIAL_TOOL_NAME,
    MOVE_NUMBER_PATTERN,
    MOVE_EMPTY_DETAIL,
    MOVE_KEY,
    MOVE_UCI_KEY,
    PIECE_AT_TOOL_NAME,
    PLAY_OUT_IDEA_KEY,
    PLAY_OUT_TOOL_NAME,
    RECOMMEND_MOVE_TOOL_NAME,
    FINAL_KEY,
    REPLACED_KEY,
    REFUTATION_KEY,
    REFUTED_KEY,
    REPORT_LINE_TOOL_NAME,
    SOUND_KEY,
    UNTESTED_KEY,
    TACTICS_TOOL_NAME,
    TEST_AIM_TOOL_NAME,
    TOP_MOVES_TOOL_NAME,
    VALIDATE_MOVE_TOOL_NAME,
    AimTest,
    PlayOutRecord,
    SAN_CHECK_SUFFIX,
    SearchCache,
    bare_san,
    idea_key,
    normalize_aim,
    parse_move_canonical,
    parse_move_reporting,
)
from .tools_openings import BookProvider
from .tools_script import (
    CODE_KEY,
    NARRATOR_EXAMPLE,
    SCRIPT_ONLY_DETAIL,
    SCRIPT_TOOL_NAME,
    SCRIPT_TOOL_SPEC,
    VERIFIER_EXAMPLE,
    execute_script,
    script_api,
    unreachable,
)


BoardProvider = Callable[[], chess.Board | None]
# End-of-turn verifier; returns payload for ai_recommendation, or None.
RecommendVerifier = Callable[[chess.Move, int | None, CancelToken], Awaitable[dict | None]]
# Runs at turn start, once the search cache is fresh; what it returns is
# appended to the turn's position data.
TurnPrep = Callable[[], str | None]
# What else the searches depend on (the analysis engine and its options):
# a turn keeps the last turn's searches only while it and the position hold.
CacheScopeProvider = Callable[[], object]


log = logging.getLogger(__name__)


# Cap on agent loop rounds per turn (spec sec. Guardrails: "Tool call cap
# per agent turn"). UI-settable; env is the headless/no-UI default.
MAX_TOOL_ROUNDS = env_int("SV_AI_MAX_TOOL_ROUNDS", _DEFAULT_AI_MAX_TOOL_ROUNDS)

# Verifier sub-runs get a tighter round budget: one move, a tool call or
# two, a verdict. UI-settable; env is the headless/no-UI default.
VERIFIER_MAX_ROUNDS = env_int("SV_AI_VERIFIER_MAX_ROUNDS", _DEFAULT_AI_VERIFIER_MAX_ROUNDS)

# LLM judge that clears regex position-check flags the prose meant about a
# past/hypothetical/alternate position, not the live board. Only drops flags,
# never adds; off reverts to regex-only. Env: SV_AI_SEMANTIC_CHECK.
SEMANTIC_CHECK_ENABLED = env_bool("SV_AI_SEMANTIC_CHECK", True)

# Consecutive failed recommend_move calls before the loop force-nudges the
# model to play out a new idea instead of retrying.
MAX_RECOMMEND_FAILURES = env_int(
    "SV_AI_MAX_RECOMMEND_FAILURES", _DEFAULT_AI_MAX_RECOMMEND_FAILURES
)

# One call made this many times in a row for no progress: the narrator
# falls back as it does out of rounds.
MAX_SAME_CALLS = env_int(
    "SV_AI_MAX_SAME_CALLS", _DEFAULT_AI_MAX_SAME_CALLS, min_value=2,
)

# Rounds left when a narrator still without a pick is told to recommend now
# and recommend_move takes the best played-out move unconditionally: the
# recommend round plus the prose round.
_DEFAULT_FALLBACK_ROUNDS_LEFT = 2
FALLBACK_ROUNDS_LEFT = env_int(
    "SV_AI_FALLBACK_ROUNDS_LEFT", _DEFAULT_FALLBACK_ROUNDS_LEFT, min_value=1,
)

_VERIFIER_MODE: PromptMode = "verifier"

# Field names summed into the per-turn usage totals (and mirrored as the
# ai_usage payload keys). Derived from ProviderUsage so a new field there
# flows through without a manual edit here.
_USAGE_TOTAL_KEYS = tuple(f.name for f in fields(ProviderUsage))


# Max length of error_detail copied into the done event. Keeps the
# bus payload small even when a provider returns a wall of HTML / a
# verbose stack trace. Full detail is in the transcript anyway.
ERROR_DETAIL_MAX_LEN = 500
_ERROR_DETAIL_KEY = "error_detail"


def _exc_detail(exc: BaseException) -> str:
    """str(exc), or for a bare exception (httpx.ConnectError may carry no
    message) the first cause in its chain that has one, type-prefixed."""
    link, seen = exc, set()
    while link is not None and id(link) not in seen:
        seen.add(id(link))
        if str(link):
            return str(link) if link is exc else f"{type(link).__name__}: {link}"
        link = link.__cause__ or link.__context__
    return ""


def _error_fields(exc: BaseException) -> dict[str, str]:
    """A failed run's error name and capped detail, for its done payload."""
    return {
        ERROR_KEY: type(exc).__name__,
        _ERROR_DETAIL_KEY: _exc_detail(exc)[:ERROR_DETAIL_MAX_LEN],
    }


_QUESTION_ARG_KEY = "question"

# Per-round prose check against the live board. On a hit the model gets a
# gentle, fact-anchored correction. Move and claim errors get separate asks:
# a bad move may just be the other side's reply or another ply (the checker
# accepts "..." or a move number), but a square's content is plain truth.
_POSITION_CHECK_LEAD = "Quick check on the current position."
# Move/line clause: offer the outs the checker honors before asking to restate.
_POSITION_CHECK_MOVE_CLAUSE = (
    "{facts}. If you meant one of black's moves, write it with a leading "
    "\"...\" (like ...Nf6); if you meant a move from a different turn, write "
    "its move number. Otherwise restate it for the position as it stands now."
)
# Claim clause: square content is POV-independent, so just ask for a restate.
_POSITION_CHECK_CLAIM_CLAUSE = (
    "{facts}. Restate this using only the pieces in the current position."
)
# Tool-mention clause: the reader sees chess only, never the machinery. No
# strike (the phrase is woven into the sentence) -- ask for a rewrite instead.
_POSITION_CHECK_TOOL_CLAUSE = (
    "The reader sees chess only -- never name the tools or engine. Remove "
    "{mentions} and rewrite that sentence to describe only the position."
)
# Leak clause: a tool name / result key written into prose breaks the ground
# rules; the round's prose was hidden, so ask for the analysis again.
_POSITION_CHECK_LEAK_CLAUSE = (
    "Rule violation: you wrote {leaks} in the prose. Tool names and result "
    "fields never appear there -- the reader sees chess only -- so that "
    "analysis was withheld from the reader. Write it again as chess analysis "
    "only, with no tool names."
)
# Joined fact line when an illegal move is flagged (no square to describe).
_ILLEGAL_MOVE_FACT = "{move} isn't legal for the side to move"
# Rephrase clause: items the judge placed in another position. Not wrong, but
# they read as claims about the current board. Forward guidance only (the
# prose stays unstruck, so a restatement would repeat it): the anchor the
# checker honors (a numbered line) or an explicit earlier-move reference.
_POSITION_CHECK_REPHRASE_CLAUSE = (
    "{items} read as the current position, though you meant a different one. "
    "Don't restate it; from here on, name any other position you discuss: "
    "give the moves that reach it with move numbers (like 24...Bd7), or the "
    "earlier move it came before."
)

# Sent once at end-of-turn if the model never called recommend_move; a
# completeness nudge. Trailing _NO_ACK_CLAUSE suppresses the
# "Understood, I'll..." preamble.
_NO_ACK_CLAUSE = " Respond with the tool call only, no acknowledgment."
_RECOMMEND_NUDGE_PROMPTS = {
    "coach": "A `recommend_move` call is still needed." + _NO_ACK_CLAUSE,
    "commentator": (
        "A `recommend_move` call is still needed for the move you "
        "would have played in the position under review." + _NO_ACK_CLAUSE
    ),
}

# Asks for the analysis: closes the request to explain a final pick, follows a
# cut-off explanation, and is sent once when the model stops without one (small
# models treat the accepting call as the end). {san} names the recorded move so
# the prose can't drift to another.
# After a final pick (FINAL_KEY) the model is only asked to explain it, with
# no tools (see _explain_request). A call written as text can still come: it is
# refused, and past _FINAL_REFUSALS_MAX refusals the turn ends.
_MOVE_FINAL_ERROR = "move_final"
_MOVE_FINAL_DETAIL = "the recommended move is final; no more tool calls -- explain it now"
_FINAL_REFUSALS_MAX = 2
_POST_RECOMMEND_NUDGE = (
    "{san} is the recommended move. Explain it now: why {san} is best and "
    "the plan it serves, in a few sentences."
)

# Heads what the turn found, in the request to explain a final pick.
_FINDINGS_LEAD = "Findings of the analysis:"
_PROSE_SO_FAR_LEAD = "Already written for the reader, not to be repeated:"

# Injected once when the closing prose describes a move other than the one
# recorded -- the arrow shows the recorded move, so the two disagree on
# screen. Re-assertion is struck rather than re-prompted.
_RECOMMEND_MISMATCH_NUDGE = (
    "The recommended move is {san}, but the conclusion describes {named} "
    "instead. Restate the conclusion for {san} -- it is the move the "
    "reader sees."
)

# Injected after MAX_RECOMMEND_FAILURES consecutive failed recommend_move
# calls: stop retrying, play out a new idea. Re-armed by any
# successful play_out call.
_RECOMMEND_FAILURE_NUDGE = (
    "Stop retrying `recommend_move`. Play out a new idea with `play_out`, "
    "then recommend the best move that survives." + _NO_ACK_CLAUSE
)

# A round's calls all run, in order. A second step of one idea in the same
# round was chosen before its reply came back, so it is refused undispatched
# (a pre-scripted line breaks once the engine diverges); so is a second
# recommend_move, chosen before the first's verdict.
_ONE_STEP_PER_IDEA_ERROR = "one_step_per_idea"
_ONE_STEP_PER_IDEA_DETAIL = (
    "this idea already moved this round; read its reply before its next move"
)
_ONE_PICK_PER_ROUND_ERROR = "one_pick_per_round"
_ONE_PICK_PER_ROUND_DETAIL = (
    "a move was already recommended this round; read its result first"
)

# Injected once, FALLBACK_ROUNDS_LEFT rounds before the cap, when nothing
# was accepted yet but something was played out.
_RECOMMEND_NOW = (
    "call `recommend_move` now with the best move you played out." + _NO_ACK_CLAUSE
)
_FALLBACK_NUDGE = "Rounds are nearly spent: " + _RECOMMEND_NOW
# the same fallback, rounds to spare: one call made MAX_SAME_CALLS times
# for no progress
_STALLED_NUDGE = "The same call keeps coming back with nothing new: " + _RECOMMEND_NOW

# Consecutive rounds that stopped at the output-token cap with no tool call:
# the first is asked to act (after a final pick, to explain it); the second
# falls back (as at the round cap) when a pick is pending and something was
# played out; otherwise the round exits as usual.
_TRUNCATED_NUDGE = (
    "Your reply ran out of output tokens before you acted. Think less and "
    "act now: make the next tool call, or give your answer."
)
_TRUNCATED_FALLBACK_NUDGE = "Your reply ran out of output tokens again: " + _RECOMMEND_NOW

# One-shot, both narrator modes: the model accepted a move it never
# red-teamed. Hold the accept and ask for a delegate check of its aim;
# a stalled model still gets its pick on the next attempt.
_RED_TEAM_FIRST_ERROR = "red_team_first"
_RED_TEAM_FIRST_NUDGE = (
    "Before settling, hand this move and its aim to `delegate` to "
    "red-team it, then recommend it again." + _NO_ACK_CLAUSE
)

# One-shot per move: a pick sent in the round that refuted its aim has not
# read the verdict.
_VERDICT_UNREAD_ERROR = "verdict_unread"
_VERDICT_UNREAD_NUDGE = (
    "The red-team refuted this move's aim in this same step. Read its "
    "verdict, then recommend this move again or another." + _NO_ACK_CLAUSE
)


def _count_same_call(st: "_LoopState", call: ProviderChunk, output: dict) -> None:
    """Count `call` in when it repeats the call before it and failed again
    or came back the same: no progress. recommend_move has its own
    escalation and never counts."""
    def dump(value: Any) -> str:
        return json.dumps(value, sort_keys=True, default=str)

    key = dump([call.tool_name, call.tool_input])
    out = dump(output)
    failed = isinstance(output, dict) and bool(output.get(ERROR_KEY))
    repeat = (
        st.last_top_call is not None and st.last_top_call[0] == key
        and (failed or st.last_top_call[1] == out)
    )
    counts = call.tool_name != RECOMMEND_MOVE_TOOL_NAME
    st.same_calls = (st.same_calls + 1 if repeat else 1) if counts else 0
    st.last_top_call = (key, out)


def _held(output: dict, error: str, reason: str) -> dict:
    """An accepted recommend_move `output`, turned into a hold."""
    return {**{k: v for k, v in output.items() if k != "ok"}, ERROR_KEY: error, REASON_KEY: reason}


# Verifier completeness nudge: a verdict before any sound test_aim.
# One-shot per sub-run; a repeat untested verdict is dropped
# (verdict_withheld).
_VERIFIER_SEARCH_NUDGE = (
    "A verdict needs a tested reply first: call `test_aim` with the "
    "opponent's strongest reply to the move." + _NO_ACK_CLAUSE
)

# A verifier reply must open with one of these (the client badges off the
# same words). Anything else -- a question, chatter -- is not a verdict.
# Leading non-alphanumerics skip wrappers the stream strip leaves (*, #, >, ").
_VERDICT_HOLDS = "holds"
_VERDICT_REFUTED = "refuted"
_VERDICT_LEAD_RE = re.compile(
    rf"^[^A-Za-z0-9]*(?P<kind>{_VERDICT_HOLDS}|{_VERDICT_REFUTED})(?![A-Za-z0-9])",
    re.IGNORECASE,
)
# Delegate result key carrying the verdict prose; also a label the
# narrator must never copy into its prose ("Verdict:").
_VERDICT_KEY = "verdict"

# One-shot: the verifier replied with something other than a verdict. A
# second non-verdict is dropped (no verdict), never passed on.
_VERIFIER_VERDICT_NUDGE = (
    f'Reply with the verdict only: open with "{_VERDICT_HOLDS}" or '
    f'"{_VERDICT_REFUTED}", then a one-line reason. No questions.'
)

# Label introducing the narrator's question in the verifier's user
# message (its position context is in the system prompt).
_VERIFIER_QUESTION_LABEL = "Question to verify:"


@dataclass(frozen=True, slots=True)
class VerifierResult:
    """A verifier sub-run's outcome: the verdict prose ("" when none
    survived the verdict gates), whether the round cap cut it short, the
    SAN lines its test_aim calls replayed, and those that refuted the aim."""
    verdict: str
    round_cap: bool = False
    lines: tuple[str, ...] = ()
    refutations: tuple[str, ...] = ()


# Delegate tool invokes this: narrator question, the parsed move under test
# and its aim in, the sub-run's outcome out. No cancel token -- the sub-run
# shares the turn's self._cancel_token.
VerifierRunner = Callable[[str, chess.Move, str], Awaitable[VerifierResult]]


# A delegate with no usable verdict. no_verdict: the round cap cut the
# sub-run short (the client's gear deep-links to that setting).
# verdict_withheld: a reply the gates rejected -- more rounds won't help.
# The narrator reads the detail, so it names neither the engine nor tools.
_NO_VERDICT_ERROR = "no_verdict"
_VERDICT_WITHHELD_ERROR = "verdict_withheld"
_NO_CONCLUSION_DETAIL = 'no conclusion. Try increasing "Max subagent rounds"'
_UNUSABLE_REPLY_DETAIL = "discarded: the reply was not a usable verdict"
_FALSE_FACT_DETAIL = "discarded: the verdict misstated the position"
_UNCONFIRMED_REFUTATION_DETAIL = "discarded: the refutation does not hold up"
_IGNORED_REFUTATION_DETAIL = "discarded: the aim was refuted; the refutation line stands"
_QUESTION_EMPTY_DETAIL = "question must be a non-empty string"
_AIM_INVALID_DETAIL = "aim must be one move in SAN, e.g. 'd4'"
# Set on a withheld refutation no test_aim backed: the aim survived the
# adversarial check, so it satisfies the red-team hold like a verdict does.
MOVE_SURVIVED_KEY = "move_survived"


def _verdict_kind(verdict: str) -> str | None:
    """'holds' / 'refuted' from the verdict's lead word, else None."""
    m = _VERDICT_LEAD_RE.match(verdict)
    return m.group("kind").lower() if m else None


# `delegate` is defined in this module (DELEGATE_TOOL_SPEC); the engine
# tool names are imported from tools_engine (single source of truth).
_DELEGATE_TOOL_NAME = "delegate"
# ai_tool_call payload: the client offers "Answer now" on this call
_STOPPABLE_KEY = "stoppable"


# Declarative, not imperative: a "you do X" instruction invites small
# models to reply "Understood, I will..." as prose. Describing behavior
# removes the thing being acknowledged (same pattern across all cards).
_DELEGATE_ONE_IDEA = "One idea per call. "
_VERDICT_ADVISORY = "advisory not quotable"
_DELEGATE_NARRATED = (
    "A refuted aim is narrated: "
    "justify the move from its played-out line, or drop the idea. The move "
    "itself still stands if the final check passes it."
)
_DELEGATE_TOOL_CARD = (
    _DELEGATE_ONE_IDEA
    + "The result echoes the canonical `move_uci` and a "
    f"holds/refuted verdict on the aim, {_VERDICT_ADVISORY}; a refuted "
    "verdict carries the `refutation` line. "
    + _DELEGATE_NARRATED
)

_DELEGATE_SCRIPT_NOTE = (
    _DELEGATE_ONE_IDEA
    + _DELEGATE_NARRATED
    + " One call per script. The aim is a move `play_out` kept in the "
    "idea's line, after the move under test: never the move under test "
    "itself, never an opponent's move; one that `failed` there is "
    "rejected. A script that plays "
    "the aim out takes it from that result, never a literal picked before "
    "the reply. Return its `verdict`."
)
_AIM_FAILED_ERROR = "aim_failed"
_AIM_FAILED_DETAIL = "{aim} failed when this line was played out"
_AIM_IS_MOVE_ERROR = "aim_is_move"
_AIM_IS_MOVE_DETAIL = "the aim is a later move of the idea, not the move under test"
_AIM_IS_REPLY_ERROR = "aim_is_reply"
_AIM_IS_REPLY_DETAIL = (
    "{aim} is the opponent's move: the aim is a later move of the side that plays {move}"
)
# closes both: what to aim at instead
_AIM_KEPT_HINT = "; moves its line kept: {kept}"
_AIM_NONE_KEPT_HINT = "; play the idea on with `play_out` to find one"


def _aim_error(
    error: str, detail: str, record: PlayOutRecord | None, move: chess.Move,
) -> dict:
    kept = record.kept(move) if record is not None else []
    hint = _AIM_KEPT_HINT.format(kept=", ".join(kept)) if kept else _AIM_NONE_KEPT_HINT
    return tool_error(error, detail + hint)
# the engine prefers another move nobody played out: a pick of this one
# would be rejected for it, so its red-team would be wasted
_STRONGER_UNTRIED_ERROR = "stronger_untried"
_STRONGER_UNTRIED_DETAIL = (
    "the engine prefers {best}: play it out with `play_out` before red-teaming {move}"
)
_ONE_RED_TEAM_ERROR = "one_red_team_per_script"
_ONE_RED_TEAM_DETAIL = f"one `{_DELEGATE_TOOL_NAME}` call per script; use the verdict you have"


# Prefixed to the delegated question so the verifier knows the exact
# move and aim under attack even when the narrator's question doesn't
# name them.
_MOVE_UNDER_TEST_PREFIX = "Move under test:"
_AIM_PREFIX = "Aim:"


DELEGATE_TOOL_SPEC = ToolSpec(
    name=_DELEGATE_TOOL_NAME,
    description=(
        f"Red-team an idea's aim{RED_TEAM_WHEN_SLOT}: an "
        "adversary looks for the opponent replies that stop the aim, tests "
        "each against the engine, and returns a verdict, holds or refuted "
        "with the reason."
    ),
    input_schema=object_schema(
        {
            MOVE_KEY: string_prop(
                "The idea's first move, UCI or SAN (e.g. 'Bb5', 'f1b5')."
            ),
            AIM_KEY: string_prop(
                "The move the idea works toward within its next "
                f"{AIM_HORIZON} moves, SAN (e.g. 'd4')."
            ),
            _QUESTION_ARG_KEY: string_prop(
                "What to probe, e.g. "
                "'can the opponent stop d4 with ...cxd4?'."
            ),
        },
        required=[MOVE_KEY, AIM_KEY, _QUESTION_ARG_KEY],
    ),
    card=_DELEGATE_TOOL_CARD,
    returns=(
        f"{{{MOVE_UCI_KEY}, {_VERDICT_KEY}: 'holds ...' or 'refuted ...' ({_VERDICT_ADVISORY}), "
        f"{REFUTATION_KEY}?: line}}"
    ),
    script_note=_DELEGATE_SCRIPT_NOTE,
)


# Move-number / continuation prefix before a SAN token in prose.
_PROSE_MOVE_NUMBER = rf"(?<![\d.]){MOVE_NUMBER_PATTERN}\s*"
_LINE_MOVE_NUMBER_RE = re.compile(MOVE_NUMBER_PATTERN)
_BARE_SQUARE_RE = re.compile(r"[a-h][1-8]")
# A move named in a delegated aim (a pawn push reads as a bare square: left out).
_AIM_MOVE_RE = re.compile(
    rf"(?<![\w-])(?:{SAN_CASTLE}|{SAN_PIECE_MOVE}|{SAN_PAWN_CAPTURE})(?![\w-])"
)


def _san_run_re(sans: Iterable[str], prefix: str) -> re.Pattern | None:
    """Matcher for any of `sans` (check suffix optional) after `prefix`."""
    alternation = "|".join(re.escape(san) for san in sorted(sans, key=len, reverse=True))
    if not alternation:
        return None
    return re.compile(
        rf"{prefix}(?<![\w-])(?:{alternation})[{SAN_CHECK_SUFFIX}]?(?![\w-])"
    )


def _line_sans(line: str) -> list[str]:
    """The SAN moves of a numbered line, check marks dropped."""
    return [bare_san(tok) for tok in _LINE_MOVE_NUMBER_RE.sub(" ", line).split()]


def _line_boards(board: chess.Board, lines: Iterable[str]) -> list[chess.Board]:
    """The positions along `lines`, each played from `board`."""
    out = []
    for line in lines:
        at = board.copy()
        for san in _line_sans(line):
            at.push_san(san)
            out.append(at.copy())
    return out


def _without_line_moves(text: str, lines: Iterable[str], aim: str = "") -> str:
    """`text` with the later moves of the numbered-SAN `lines` blanked (move
    number included), so a board check skips moves the server replayed; so
    are the moves of a delegated `aim` (planned later in a line). A
    line's first move is played from the live board, so it stays checked
    (claims bind to it) unless it is also a later move of another line. A
    pawn push reads as a bare square ('d4'), so it is blanked only when
    numbered ('3.d4', '...d5') or the second half of a white-numbered pair
    of line moves ('29.Kh2 d5', the first move kept): alone, it may be a
    piece-on-square claim, which stays checked. The narrator's prose is
    checked the same way."""
    tokens = [_line_sans(line) for line in lines]
    sans = {tok for toks in tokens for tok in toks[1:]} | {
        bare_san(m.group(0)) for m in _AIM_MOVE_RE.finditer(aim)
    }
    pushes = {san for san in sans if _BARE_SQUARE_RE.fullmatch(san)}
    white = _san_run_re({tok for toks in tokens for tok in toks}, r"(?<![\d.])\d+\.(?!\.)\s*")
    if pushes and white is not None:
        # a push answering a white move of a line: blanked, the white move
        # left to the patterns below
        push = "|".join(re.escape(san) for san in pushes)
        text = re.sub(
            rf"({white.pattern})\s+(?:{push})[{SAN_CHECK_SUFFIX}]?(?![\w-])", r"\1 ", text,
        )
    for pattern in (
        _san_run_re(sans - pushes, f"(?:{_PROSE_MOVE_NUMBER})?"),
        _san_run_re(pushes, _PROSE_MOVE_NUMBER),
    ):
        if pattern is not None:
            text = pattern.sub(" ", text)
    return text


def make_delegate_tool(
    runner: VerifierRunner,
    board_provider: BoardProvider,
    play_out_record: PlayOutRecord | None = None,
) -> Callable:
    """Build the `delegate` tool. Parses `move` to canonical UCI against
    the live board and checks `aim` is shaped like one move, dispatches the
    narrator's question to a verifier sub-run, and echoes the canonical
    `move_uci` back. Malformed input returns a structured error so the
    narrator can recover, and so does an aim that tests nothing (the move
    itself, an opponent's move, a step `play_out_record` saw fail) or a move
    whose engine pick nobody played out. The same move and aim asked again
    get the first answer. A verdict that misstates the board (later moves
    of its test_aim lines exempt), a "refuted" no test_aim result in the
    sub-run backs, or a "holds" past one that refuted, is withheld; the
    refuting line rides along whenever there is one."""
    async def delegate(input_: dict, *, cancel_token: CancelToken) -> dict:
        question = input_.get(_QUESTION_ARG_KEY)
        if not isinstance(question, str) or not question.strip():
            return tool_error(INVALID_INPUT_ERROR, _QUESTION_EMPTY_DETAIL)
        raw_move = input_.get(MOVE_KEY)
        if not isinstance(raw_move, str) or not raw_move.strip():
            return tool_error(INVALID_INPUT_ERROR, MOVE_EMPTY_DETAIL)
        raw_aim = input_.get(AIM_KEY)
        aim = normalize_aim(raw_aim) if isinstance(raw_aim, str) else None
        if aim is None:
            return tool_error(INVALID_INPUT_ERROR, _AIM_INVALID_DETAIL)
        board = board_provider()
        if board is None:
            return tool_error(INVALID_MOVE_ERROR, f"could not parse {raw_move!r}")
        # Surface the real kind (illegal_move vs invalid_move) and the FEN we
        # validated against, so the narrator sees e.g. a wrong-side-to-move
        # move for what it is instead of a flat "could not parse".
        move, kind, detail = parse_move_reporting(board, raw_move)
        if move is None:
            return {**tool_error(kind, detail), FEN_KEY: board.fen()}
        best = play_out_record.engine_best if play_out_record is not None else None
        if (
            best is not None and best != move and best in board.legal_moves
            and not play_out_record.played_out(best)
        ):
            return tool_error(_STRONGER_UNTRIED_ERROR, _STRONGER_UNTRIED_DETAIL.format(
                best=board.san(best), move=board.san(move),
            ))
        own = (bare_san(board.san(move)), move.uci(), chess.square_name(move.to_square))
        if bare_san(aim) in own:
            return _aim_error(_AIM_IS_MOVE_ERROR, _AIM_IS_MOVE_DETAIL, play_out_record, move)
        if _is_reply(board, move, aim):
            detail = _AIM_IS_REPLY_DETAIL.format(aim=aim, move=board.san(move))
            return _aim_error(_AIM_IS_REPLY_ERROR, detail, play_out_record, move)
        if play_out_record is not None and play_out_record.dropped(move, aim):
            return _aim_error(
                _AIM_FAILED_ERROR, _AIM_FAILED_DETAIL.format(aim=aim), play_out_record, move,
            )
        # a red-team is an AI run of its own: asked again, the same answer
        asked = play_out_record.red_teams if play_out_record is not None else {}
        key = (move.uci(), bare_san(aim))
        if key not in asked:
            result = await runner(
                f"{_MOVE_UNDER_TEST_PREFIX} {board.san(move)}. {_AIM_PREFIX} {aim}. "
                f"{question.strip()}",
                move, aim,
            )
            asked[key] = _judged(board, move, aim, result)
        return dict(asked[key])

    return delegate


def _is_reply(board: chess.Board, move: chess.Move, aim: str) -> bool:
    """`aim` is a move only the opponent can play right after `move`."""
    after = board.copy(stack=False)
    after.push(move)
    flipped = after.copy(stack=False)
    flipped.push(chess.Move.null())
    return (
        parse_move_reporting(after, aim)[0] is not None
        and parse_move_reporting(flipped, aim)[0] is None
    )


def _judged(board: chess.Board, move: chess.Move, aim: str, result: VerifierResult) -> dict:
    """The red-team's answer as the narrator reads it: the verdict, or why
    it was withheld."""
    verdict = result.verdict
    if not verdict:
        if result.round_cap:
            return tool_error(_NO_VERDICT_ERROR, _NO_CONCLUSION_DETAIL)
        return tool_error(_VERDICT_WITHHELD_ERROR, _UNUSABLE_REPLY_DETAIL)
    # The verdict straddles the move under test and cites its tested lines:
    # flag only claims wrong on every one of those boards (replayed later
    # moves exempt), and withhold it whole. Full
    # stack on the copy keeps numbered history refs' replay free-pass.
    after = board.copy()
    after.push(move)
    if has_position_flags(
        verdict, board, after, later=_line_boards(board, result.lines),
        blank=lambda text: _without_line_moves(text, result.lines, aim),
    ):
        log.info("delegate verdict misstates the board; withheld: %r", verdict)
        return tool_error(_VERDICT_WITHHELD_ERROR, _FALSE_FACT_DETAIL)
    out = {MOVE_UCI_KEY: move.uci(), _VERDICT_KEY: verdict}
    refuted = _verdict_kind(verdict) == _VERDICT_REFUTED
    # A refutation stands only on a test_aim that refuted the aim, and
    # one such result settles it: "holds" past it is false.
    if refuted and not result.refutations:
        log.info("delegate refutation of %s not backed by test_aim; withheld", move.uci())
        return {
            **tool_error(_VERDICT_WITHHELD_ERROR, _UNCONFIRMED_REFUTATION_DETAIL),
            MOVE_SURVIVED_KEY: True,
        }
    if not refuted and result.refutations:
        log.info("delegate holds on %s past a refuting test_aim; withheld", move.uci())
        return {
            **tool_error(_VERDICT_WITHHELD_ERROR, _IGNORED_REFUTATION_DETAIL),
            REFUTATION_KEY: result.refutations[0],
        }
    if result.refutations:
        out[REFUTATION_KEY] = result.refutations[0]
    return out


# Tool-arg normalizers for the dedup cache. Each maps (input, board) ->
# hashable key, or None to skip caching this call.


def _norm_move_arg(input_: dict, board: chess.Board | None) -> tuple | None:
    # depth is part of the key for recommend_move; harmless for
    # validate_move which doesn't accept it (always None).
    raw = input_.get(MOVE_KEY)
    if not isinstance(raw, str) or board is None:
        return None
    move = parse_move_canonical(board, raw)
    return ("move", move.uci(), input_.get("depth")) if move else None


def _norm_square_arg(input_: dict, board: chess.Board | None) -> tuple | None:
    raw = input_.get("square")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        square = chess.square_name(chess.parse_square(raw.lower()))
    except ValueError:
        return None
    # piece_at reads a supplied fen or the live board; key on the position
    # (EPD -- clocks ignored) so a query against one position can't reuse a
    # result from another. An explicit fen matching the live board dedups.
    fen = input_.get(FEN_KEY)
    if isinstance(fen, str) and fen.strip():
        try:
            # 'startpos' isn't expanded here, so it won't dedup (matches
            # _canonical_fen); the tool itself still resolves it.
            pos = chess.Board(fen.strip()).epd()
        except ValueError:
            return None
    elif board is not None:
        pos = board.epd()
    else:
        return None
    return ("square", pos, square)


def _norm_top_moves(input_: dict, board: chess.Board | None) -> tuple | None:
    # Two-tier key: "canonical" (all candidates parse -> tuple of UCIs)
    # or "raw" fallback (stripped+lowered strings). Tags don't collide.
    raw_moves = input_.get("moves")
    if not isinstance(raw_moves, list) or board is None:
        return None
    ucis: list[str] = []
    all_parseable = True
    for r in raw_moves:
        if not isinstance(r, str):
            return None
        move = parse_move_canonical(board, r)
        if move is None:
            all_parseable = False
            break
        ucis.append(move.uci())
    depth = input_.get("depth")
    if all_parseable:
        # Sort: engine sees `searchmoves` as a set, list order is irrelevant.
        return ("moves", "canonical", tuple(sorted(ucis)), depth)
    raws = tuple(sorted(r.strip().lower() for r in raw_moves))
    return ("moves", "raw", raws, depth)


def _canonical_fen(input_: dict) -> str | None:
    # Canonical key for a position: normalized FEN minus the halfmove and
    # fullmove counters, so the same board with different clocks shares a
    # key. 'startpos' isn't expanded here, so it won't dedup.
    fen = input_.get(FEN_KEY)
    if not isinstance(fen, str) or not fen.strip():
        return None
    try:
        board_fen = chess.Board(fen.strip()).fen()
    except ValueError:
        return None
    # Keep the first 4 fields (placement, side, castling, en passant);
    # the last 2 (halfmove clock, fullmove number) don't affect results.
    return " ".join(board_fen.split(" ")[:4])


def _norm_report_line(input_: dict, board: chess.Board | None) -> tuple | None:
    # Key on the start position (EPD) + the raw move strings in order. Raw
    # (not canonical) so a broken line -- one a retry would repeat
    # verbatim -- still dedups; order matters, so no sorting.
    raw_moves = input_.get("moves")
    if not isinstance(raw_moves, list) or not raw_moves:
        return None
    if not all(isinstance(m, str) for m in raw_moves):
        return None
    from_fen = input_.get("from_fen")
    if isinstance(from_fen, str) and from_fen.strip():
        try:
            pos = chess.Board(from_fen.strip()).epd()
        except ValueError:
            return None
    elif board is not None:
        pos = board.epd()
    else:
        return None
    moves = tuple(m.strip().lower() for m in raw_moves)
    return (REPORT_LINE_TOOL_NAME, pos, moves)


def _norm_analyze(input_: dict, board: chess.Board | None) -> tuple | None:
    canonical = _canonical_fen(input_)
    if canonical is None:
        return None
    return (ANALYZE_TOOL_NAME, canonical, input_.get("depth"))


def _fen_only_normalizer(
    tool_name: str,
) -> Callable[[dict, chess.Board | None], tuple | None]:
    """Dedup key for a tool whose only input is a FEN (material, tactics)."""
    def norm(input_: dict, board: chess.Board | None) -> tuple | None:
        canonical = _canonical_fen(input_)
        if canonical is None:
            return None
        return (tool_name, canonical)
    return norm


_NORMALIZERS: dict[str, Callable[[dict, chess.Board | None], tuple | None]] = {
    RECOMMEND_MOVE_TOOL_NAME: _norm_move_arg,
    VALIDATE_MOVE_TOOL_NAME: _norm_move_arg,
    PIECE_AT_TOOL_NAME: _norm_square_arg,
    TOP_MOVES_TOOL_NAME: _norm_top_moves,
    REPORT_LINE_TOOL_NAME: _norm_report_line,
    ANALYZE_TOOL_NAME: _norm_analyze,
    MATERIAL_TOOL_NAME: _fen_only_normalizer(MATERIAL_TOOL_NAME),
    TACTICS_TOOL_NAME: _fen_only_normalizer(TACTICS_TOOL_NAME),
}


# Stand-in for an assistant turn that produced no real content. Anthropic
# rejects empty assistant content, so a silent round still needs a valid
# turn to keep role alternation (the post-recommend nudge relies on this).
_EMPTY_TURN_PLACEHOLDER = "(no output)"


def _assistant_message(chunks: list[ProviderChunk]) -> Message:
    """Reassemble a provider chunk stream into the assistant turn that
    must be appended to messages before sending the next round.

    Anthropic's wire shape requires the assistant content to be a list
    of blocks ({type:"text"|"tool_use", ...}) -- we collapse contiguous
    text deltas into one block and emit a tool_use block per call. Blank
    text blocks are dropped; a turn that ends up empty gets a placeholder
    so it stays wire-valid. Thinking chunks are left out: a provider that
    sends thinking back (Anthropic's signed blocks) keeps it in its
    provider_output chunk, which rides along under PROVIDER_OUTPUT_KEY.
    """
    content: list[dict] = []
    provider_output = ""
    text_buf: list[str] = []

    def _flush_text() -> None:
        # Drop blank text blocks -- Anthropic rejects empty content, and a
        # whitespace-only block carries nothing the model needs to re-read.
        joined = "".join(text_buf)
        text_buf.clear()
        if joined.strip():
            content.append({"type": "text", "text": joined})

    for c in chunks:
        # Thinking chunks are omitted: reasoning-as-text is the wrong shape
        # (signed blocks come back through provider_output).
        if c.kind == "text":
            text_buf.append(c.text)
        elif c.kind == "tool_use":
            _flush_text()
            block = {
                "type": "tool_use",
                "id": c.tool_use_id,
                "name": c.tool_name,
                "input": c.tool_input,
            }
            # Carry an opaque provider signature (Gemini's thought_signature)
            # so it can be echoed back next round. Empty for providers that
            # don't use it; the wire mapping lives in openai_compat.
            if c.tool_signature:
                block[TOOL_SIGNATURE_KEY] = c.tool_signature
            content.append(block)
        elif c.kind == "provider_output":
            provider_output = c.provider_output
    _flush_text()
    if not content:
        content.append({"type": "text", "text": _EMPTY_TURN_PLACEHOLDER})
    message: Message = {"role": "assistant", "content": content}
    if provider_output:
        message[PROVIDER_OUTPUT_KEY] = provider_output
    return message


class _ThinkTimer:
    """Times a round's thinking phase. Started on the first thinking chunk,
    spent once into the first non-thinking event's payload as thinking_ms.
    Spending is idempotent so prose and tool-call paths can both call it."""

    def __init__(self) -> None:
        self._start: float | None = None
        self._spent = False

    def start(self) -> None:
        if self._start is None:
            self._start = time.monotonic()

    def spend_into(self, payload: dict) -> None:
        ms = self.flush_ms()
        if ms is not None:
            payload["thinking_ms"] = ms

    def flush_ms(self) -> int | None:
        # Elapsed thinking, once. None if already spent or never started.
        if self._start is None or self._spent:
            return None
        self._spent = True
        return round((time.monotonic() - self._start) * 1000)


async def _flush_think(emit, timer: _ThinkTimer, game_id, round_index: int) -> None:
    # Carry unspent thinking on a delta-less ai_thinking when no prose/tool
    # event surfaced it (thinking-only / cached / nested-tool rounds).
    ms = timer.flush_ms()
    if ms is not None:
        await emit(Event(
            kind=EVT_AI_THINKING,
            game_id=game_id,
            payload={"round": round_index, "thinking_ms": ms},
        ))


def _round_produced_output(chunks: list[ProviderChunk]) -> bool:
    """True iff the round produced real fed-back output -- a tool_use or
    non-whitespace text (thinking alone doesn't count).
    The completeness nudge ends the turn on a silent round instead of
    re-nudging a model that produced nothing."""
    for c in chunks:
        if c.kind == "tool_use":
            return True
        if c.kind == "text" and c.text and c.text.strip():
            return True
    return False


def _is_accepted_recommend(output) -> bool:
    """True when a recommend_move result is an accept (ok + a uci string)."""
    return (
        isinstance(output, dict)
        and bool(output.get("ok"))
        and isinstance(output.get("uci"), str)
    )


# Result key holding the SAN line a tool replayed, per tool that returns
# one. A delegate's withheld "holds" still carries its refutation.
_REPLAYED_LINE_KEYS = {
    PLAY_OUT_TOOL_NAME: LINE_KEY,
    # a move recommend_move put in place of the model's comes with its line
    RECOMMEND_MOVE_TOOL_NAME: LINE_KEY,
    TEST_AIM_TOOL_NAME: LINE_KEY,
    _DELEGATE_TOOL_NAME: REFUTATION_KEY,
}


def _replayed_lines(call: ProviderChunk, output) -> list[str]:
    """The replayed SAN line a tool result hands back, if any."""
    key = _REPLAYED_LINE_KEYS.get(call.tool_name)
    line = output.get(key) if key and isinstance(output, dict) else None
    return [line] if isinstance(line, str) and line else []


def _repeats_in_round(call: ProviderChunk, seen: set) -> dict | None:
    """The refusal for a call this round already took: a play_out step of
    an idea in `seen` (this round's), or a second recommend_move; None
    otherwise, recording the call there."""
    if call.tool_name == RECOMMEND_MOVE_TOOL_NAME:
        key = (RECOMMEND_MOVE_TOOL_NAME,)
        error = (_ONE_PICK_PER_ROUND_ERROR, _ONE_PICK_PER_ROUND_DETAIL)
    else:
        idea = call.tool_input.get(PLAY_OUT_IDEA_KEY) if call.tool_name == PLAY_OUT_TOOL_NAME else None
        if not isinstance(idea, str):
            return None
        key = (PLAY_OUT_TOOL_NAME, idea_key(idea))
        error = (_ONE_STEP_PER_IDEA_ERROR, _ONE_STEP_PER_IDEA_DETAIL)
    if key in seen:
        return tool_error(*error)
    seen.add(key)
    return None


def _inject_nudge(
    messages: list[Message], round_chunks: list[ProviderChunk], content: str,
) -> None:
    """Append the model's own round turn, then a user nudge. The assistant
    message lands first so the model sees its analysis above the request.
    An empty round becomes a placeholder assistant turn (see
    `_assistant_message`) so the post-recommend nudge can still prompt a
    model that went silent after its accepting call."""
    messages.append(_assistant_message(round_chunks))
    messages.append(_harness_message(content))


# a tool event's row nests under this call's (client)
_PARENT_ID_KEY = "parent_tool_use_id"


def _nest_under(event: Event, parent_id: str | None) -> None:
    # setdefault: a progress step already names its own parent
    event.payload.setdefault(_PARENT_ID_KEY, parent_id)


def _post_recommend_nudge(san: str | None) -> str:
    return _POST_RECOMMEND_NUDGE.format(san=san or "the move")


def _harness_text(content: str) -> str:
    return f"{HARNESS_TAG} {content}"


def _harness_message(content: str) -> Message:
    """User-role message injected by the loop, tagged so the model knows
    the user didn't write it (see the Automated messages rule)."""
    return {"role": "user", "content": _harness_text(content)}


def _tool_results_message(
    results: Sequence[tuple[str, dict | str, str | None]],
) -> Message:
    """Build the user-role message that closes a round's tool calls, from
    (tool_use_id, result, card) per call.

    Wire shape mirrors Anthropic's: every tool_result block first (the
    API wants them leading), in call order. The providers for Ollama and
    OpenAI-compat translate to one `tool` message per result.

    A `card` (tool-card body) rides as a separate text content block after
    the results. Kept distinct from the tool_result content -- transcripts
    and log parsers see "data" vs "guidance" cleanly. Injected by the
    coordinator only on the first call to a given tool per turn (see
    docs/ai-analysis-spec.md sec. Skills layer).
    """
    content: list[dict] = []
    cards: list[dict] = []
    for tool_use_id, result, card in results:
        if not isinstance(result, str):
            # ensure_ascii=False: escaped non-ASCII (accented opening names)
            # gets parroted into the model's prose verbatim.
            result = json.dumps(result, ensure_ascii=False)
        content.append({"type": TOOL_RESULT_BLOCK, "tool_use_id": tool_use_id, "content": result})
        if card:
            cards.append({"type": "text", "text": _harness_text(card)})
    return {"role": "user", "content": content + cards}


def _finding(input_: dict, result: str) -> str:
    """A tool result behind the input it answers (a FEN, a square), the
    tool unnamed. A script's code is left out: it names the tools."""
    asked = {k: v for k, v in input_.items() if k != CODE_KEY}
    return f"{json.dumps(asked, ensure_ascii=False)} -> {result}" if asked else result


def _explain_request(messages: list[Message], san: str | None) -> Message:
    """The turn so far as one user message asking to explain `san`: the
    request, the prose written with its corrections, and what the tools
    found. Plain text: with no tool call in it, it needs no tools listed,
    whatever the provider."""
    prose: list[str] = []
    findings: list[str] = []
    # a round's results follow its calls, one each, in order
    inputs: deque[dict] = deque()
    for m in messages[1:]:
        if isinstance(m["content"], str):
            # the other nudges steer toward a pick: moot now
            if m["content"].startswith(_harness_text(_POSITION_CHECK_LEAD)):
                prose.append(m["content"])
            continue
        for block in m["content"]:
            if block["type"] == "tool_use":
                inputs.append(block["input"])
            elif block["type"] == TOOL_RESULT_BLOCK:
                findings.append(_finding(inputs.popleft(), block["content"]))
            elif (
                m["role"] == "assistant" and block["type"] == "text"
                and block["text"] != _EMPTY_TURN_PLACEHOLDER
            ):
                prose.append(block["text"])
    parts = [messages[0]["content"]]
    if prose:
        parts.append(_harness_text("\n".join([_PROSE_SO_FAR_LEAD, *prose])))
    parts.append(_harness_text("\n".join([_FINDINGS_LEAD, *findings])))
    parts.append(_harness_text(_post_recommend_nudge(san)))
    return {"role": "user", "content": "\n\n".join(parts)}


# Emit sink type: the loop calls it for every ai_* event. Narrator passes
# the coordinator's real _emit; the verifier sub-run passes a filtering
# sink that forwards its tool-call activity but suppresses its prose.
EmitSink = Callable[[Event], Awaitable[None]]


# Event kinds a verifier sub-run forwards to the UI: its engine searches
# (so the user sees progress under "Verifying line"), but NOT its prose
# (ai_info) or reasoning (ai_thinking) -- the verdict stays internal.
_VERIFIER_FORWARDED_KINDS = frozenset(
    {"ai_tool_call", "ai_tool_call_complete", "ai_tool_call_failed"}
)


@dataclass(slots=True)
class _LoopConfig:
    """Per-invocation knobs for the shared agent loop. Narrator and
    verifier sub-runs differ only in these fields; everything else in
    `_run_loop` is shared."""
    mode: PromptMode
    registry: ToolRegistry
    system_prompt: str
    tool_schemas: list[dict] | None
    max_rounds: int
    emit: EmitSink
    game_id: str | None
    provider: LLMProvider
    transcript: object
    # Narrator: nudge to recommend_move when the model never calls it.
    # Verifier: nudge to call a tool before concluding. None disables.
    completeness_nudge: str | None = None
    # True only for the narrator loop -- enables recommend_move tracking
    # so the end-of-turn verifier fires on the chosen move.
    track_recommend: bool = False
    # Narrator: replaces system_prompt, with no tools, once the pick is final.
    explain_prompt: str = ""
    # Hold the first accepted recommend_move until a delegate verdict on it ran
    # this turn. Only set when `delegate` is actually registered, and off in
    # a live game.
    enforce_red_team: bool = False
    # the turn analyzes the live game's position (SearchCache.live)
    live: bool = False
    # Theory reply for the turn (UCI). A recommend_move naming it skips the
    # red-team hold -- the book vetted it, not `delegate`.
    book_move_uci: str | None = None
    # Per-call thinking override passed to provider.stream(). None = use
    # the provider's setting (narrator); False = force off (verifier).
    thinking_override: bool | None = None
    # Require a tool call on round 0 (verifier: a tool-free verdict is
    # structurally impossible where the provider honors tool_choice, so
    # the no-tool nudge round never runs). Nudge stays as the fallback
    # for providers/models that ignore it.
    force_first_round_tool: bool = False
    # Verifier: the final reply must open with holds/refuted; a non-verdict
    # draws one nudge, then is dropped (empty final_text -> verdict_withheld).
    require_verdict: bool = False
    # Narrator: link opening names in its clean prose (ai_opening_links).
    # The verifier's prose never reaches the panel.
    link_openings: bool = False
    # Verifier: a verdict counts only after a sound reply's test_aim -- the
    # aim is judged on the board, not from intuition.
    require_aim_test: bool = False
    # code mode: every tool of the run, for a run_script's calls; `registry`
    # holds what the model calls directly
    script_registry: ToolRegistry | None = None


@dataclass(slots=True)
class _LoopResult:
    """What the shared loop reports back. `final_text` is the last round's
    prose -- the verifier verdict, with cross-round tool-call self-talk
    dropped (falls back to all-rounds text on round-cap). `recommended_uci`
    is set only when the narrator tracked an accepted recommend_move.
    `rounds` counts provider calls, silent ones included."""
    final_text: str = ""
    recommended_uci: str | None = None
    recommended_depth: int | None = None
    round_cap_hit: bool = False
    text_published: bool = False
    rounds: int = 0
    # Verifier: every sound-reply test_aim result, in call order.
    aim_tests: list[dict] = field(default_factory=list)


@dataclass(slots=True)
class _LoopState:
    """Turn-wide mutable state of one `_run_loop` call, shared by its
    per-round helpers."""
    cards_injected: set[str] = field(default_factory=set)
    last_call: tuple[tuple, dict] | None = None
    # consecutive rounds that stopped at the output-token cap, no tool call
    truncations: int = 0
    text_parts: list[str] = field(default_factory=list)
    recommended_uci: str | None = None
    recommended_depth: int | None = None
    # SAN of the accepted move -- what the nudges and the mismatch
    # corrective name, since prose speaks SAN, not uci.
    recommended_san: str | None = None
    # Verifier: every sound-reply test_aim result, in call order.
    aim_tests: list[dict] = field(default_factory=list)
    # SAN lines tools replayed and returned this run (play_out, test_aim,
    # a delegate's refutation): moves the prose board check skips.
    replayed_lines: list[str] = field(default_factory=list)
    nudge_sent: bool = False
    # Narrator: re-nudge toward an accepted recommend_move each clean
    # exit until one lands, but stop once a nudge draws no new attempt.
    # These two track "progress since the last nudge" for that guard.
    recommend_attempts: int = 0
    attempts_at_last_nudge: int = -1
    # Consecutive failed recommend_move calls (illegal/rejected); when it
    # hits MAX_RECOMMEND_FAILURES the model is nudged to play out a new
    # idea. Reset by an accepted recommend or a play_out call.
    consecutive_recommend_failures: int = 0
    recommend_failure_nudge_armed: bool = True
    # Moves (UCI) a delegate call returned a verdict on this turn. Gates the
    # red-team hold: the first accepted recommend_move of another move is
    # held so the pick survives an adversarial check before it ships.
    red_teamed: set[str] = field(default_factory=set)
    # the last top-level call and its output (JSON), and how many times in
    # a row it was resent for no progress (see _count_same_call)
    last_top_call: tuple[str, str] | None = None
    same_calls: int = 0
    red_team_nudge_sent: bool = False
    # move (UCI) -> the round a delegate refuted its aim in
    unread_refuted: dict[str, int] = field(default_factory=dict)
    # Flips when prose lands after recommend_move is accepted (the
    # closing conclusion); gates the post-recommend nudge.
    prose_after_recommend: bool = False
    post_recommend_nudge_sent: bool = False
    # recommend_move marked the pick final (FINAL_KEY); rounds whose
    # tool calls were refused since.
    final_pick: bool = False
    final_refusals: int = 0
    # One-shot: after the corrective, a re-asserted wrong move is struck.
    mismatch_nudge_sent: bool = False
    verdict_nudge_sent: bool = False
    round_cap_hit: bool = True  # flipped to False on natural exit
    text_published: bool = False  # flips on first non-whitespace text chunk
    final_text: str = ""  # last round's prose only (verifier verdict)
    # Position-check items already corrected this turn. A re-flagged item
    # is struck without another corrective: the model's acknowledgment
    # repeats the wrong phrase, so re-prompting loops until the round cap.
    corrected_items: set[str] = field(default_factory=set)
    # Labels already asked to name their other position. One-shot: prose
    # about a past position can't be phrased past the regex, so a re-tag
    # must not re-ask forever.
    rephrase_asked: set[str] = field(default_factory=set)
    # Set by the narrator's completeness nudge: the next round is forced.
    force_tool_next: bool = False
    # Narrator: the rounds ran low with no pick (see _maybe_fall_back);
    # recommend_move takes the best played-out move, no red-team hold.
    fallback: bool = False
    # One-shot: a silent round after a fresh attempt still gets nudged.
    silent_renudge_used: bool = False
    rounds: int = 0


@dataclass(slots=True)
class _Round:
    """One provider round: its chunks and every tool call the response
    carried, run in order."""
    index: int
    chunks: list[ProviderChunk] = field(default_factory=list)
    pending_tools: list[ProviderChunk] = field(default_factory=list)
    # Per-round thinking duration, carried on the first non-thinking
    # event so the client shows it correctly on replay (a client-side
    # Date.now() delta collapses to ~0 when replay fires at once).
    think_timer: _ThinkTimer = field(default_factory=_ThinkTimer)
    # A tool call this round was refused: the move is final.
    refused: bool = False
    # The round stopped at its output-token cap.
    truncated: bool = False

    @property
    def had_text(self) -> bool:
        return any(c.kind == "text" and c.text for c in self.chunks)


def _sort_surfaces(surfaces: list[str]) -> list[str]:
    """Longest first so a span isn't half-matched by a shorter one nested
    inside it; deduped."""
    return sorted(set(surfaces), key=len, reverse=True)


# Repeat keys: square for claims (reworded claims match), else lowercased
# label. Type-prefixed so claim e4 != pawn move e4; moves and lines share a
# prefix (a move in a line and standalone is one error).
_MOVE_KEY_PREFIX = "mv:"
_CLAIM_KEY_PREFIX = "sq:"
_FACT_KEY_PREFIX = "fact:"
_TOOL_KEY_PREFIX = "tool:"


def _move_key(item: tuple[str, str]) -> str:
    return _MOVE_KEY_PREFIX + item[1].lower()


def _claim_key(item: tuple[str, str, str]) -> str:
    return _CLAIM_KEY_PREFIX + item[2]


def _fact_key(item: tuple[str, str, str]) -> str:
    return _FACT_KEY_PREFIX + item[1].lower()


def _tool_key(item: str) -> str:
    return _TOOL_KEY_PREFIX + item


def _leak_key(item: tuple[str, str]) -> str:
    return _TOOL_KEY_PREFIX + item[1]


def _split_by_key(items, key, corrected: set[str]) -> tuple[list, list]:
    """(new, repeat): items whose key is / isn't in `corrected`."""
    new = [it for it in items if key(it) not in corrected]
    rep = [it for it in items if key(it) in corrected]
    return new, rep


@dataclass(slots=True)
class _PositionCheck:
    """One round's prose-check result. Each flagged item carries both its
    exact prose `surface` (for the UI to strike) and a normalized `label`
    (for facts/keys); claims also carry their `square`. Empty when clean."""
    board: chess.Board | None
    move_pairs: list[tuple[str, str]]
    claim_triples: list[tuple[str, str, str]]
    line_pairs: list[tuple[str, str]]
    # Tool/engine self-references caught in the prose. Corrective-only -- not
    # struck, since the phrase is woven into the sentence (see find_tool_mentions).
    tool_mentions: list[str] = field(default_factory=list)
    # Plain board-truth claims with a precomputed corrective, each
    # (surface, label, fact): bishop-color references, piece-on-file and
    # file-openness claims, pin/fork claims. Never judged (see judge_items).
    fact_triples: list[tuple[str, str, str]] = field(default_factory=list)
    # Tool names / result keys written into the prose, each (surface, name):
    # 'recommend_move', 'Verdict:'. A rule violation, not a board error: a new
    # leak hides the round's prose from the reader; a repeat is struck.
    tool_leaks: list[tuple[str, str]] = field(default_factory=list)

    @property
    def hit(self) -> bool:
        return bool(
            self.move_pairs or self.claim_triples
            or self.line_pairs or self.tool_mentions
            or self.fact_triples or self.tool_leaks
        )

    @property
    def move_labels(self) -> list[str]:
        return [label for _surface, label in self.move_pairs]

    @property
    def line_labels(self) -> list[str]:
        return [label for _surface, label in self.line_pairs]

    @property
    def surfaces(self) -> list[str]:
        # Exact prose spans for the client to strike.
        return _sort_surfaces(
            [s for s, _ in self.move_pairs]
            + [s for s, _, _ in self.claim_triples]
            + [s for s, _ in self.line_pairs]
            + [s for s, _, _ in self.fact_triples]
        )

    @property
    def hides_prose(self) -> bool:
        return bool(self.tool_leaks)

    @property
    def leak_surfaces(self) -> list[str]:
        return [s for s, _ in self.tool_leaks]

    @property
    def keys(self) -> set[str]:
        """Repeat keys of every flagged item (see _move_key and friends)."""
        return (
            set(map(_move_key, self.move_pairs))
            | set(map(_claim_key, self.claim_triples))
            | set(map(_move_key, self.line_pairs))
            | set(map(_tool_key, self.tool_mentions))
            | set(map(_fact_key, self.fact_triples))
            | set(map(_leak_key, self.tool_leaks))
        )

    def partition(self, corrected: set[str]) -> tuple[_PositionCheck, _PositionCheck]:
        """Split into (new, repeat) by repeat key against `corrected`."""
        moves = _split_by_key(self.move_pairs, _move_key, corrected)
        claims = _split_by_key(self.claim_triples, _claim_key, corrected)
        lines = _split_by_key(self.line_pairs, _move_key, corrected)
        tools = _split_by_key(self.tool_mentions, _tool_key, corrected)
        facts = _split_by_key(self.fact_triples, _fact_key, corrected)
        leaks = _split_by_key(self.tool_leaks, _leak_key, corrected)
        return (
            _PositionCheck(
                self.board, moves[0], claims[0], lines[0], tools[0], facts[0], leaks[0],
            ),
            _PositionCheck(
                self.board, moves[1], claims[1], lines[1], tools[1], facts[1], leaks[1],
            ),
        )

    @property
    def judge_items(self) -> list[tuple[str, str]]:
        """(label, board fact) for every board-context flag the judge may rule
        on (moves, lines, claims); the fact is what makes it false now. Never
        included: tool mentions (board-independent style violations) and fact
        labels (precomputed board facts; the judge kept clearing the bishop
        class wrongly, so the regex verdict is final for the whole class)."""
        if self.board is None:
            return []
        return (
            [(label, _ILLEGAL_MOVE_FACT.format(move=label))
             for label in self.move_labels + self.line_labels]
            + [(label, describe_square(square, self.board))
               for _surface, label, square in self.claim_triples]
        )

    def without_labels(self, cleared: set[str]) -> _PositionCheck:
        """A copy with every flag whose label is in `cleared` dropped. Tool
        mentions and leaks pass through (never judged). Empty `cleared` is a
        no-op."""
        if not cleared:
            return self
        return _PositionCheck(
            self.board,
            [(s, label) for s, label in self.move_pairs if label not in cleared],
            [(s, label, sq) for s, label, sq in self.claim_triples if label not in cleared],
            [(s, label) for s, label in self.line_pairs if label not in cleared],
            self.tool_mentions,
            [(s, label, f) for s, label, f in self.fact_triples if label not in cleared],
            self.tool_leaks,
        )


def _progress_reporter(
    emit: EmitSink, game_id: str | None, round_index: int, parent_id: str,
) -> ProgressReporter:
    """Surface each progress step of the tool `parent_id` as a panel row
    nested under it, and its finish as that row's result (see tool_progress)."""
    steps = itertools.count(1)

    async def report(name: str, input_: dict) -> StepFinisher:
        step_id = f"{parent_id}-{name}-{next(steps)}"
        await emit(Event(
            kind=EVT_AI_TOOL_CALL,
            game_id=game_id,
            payload={
                "round": round_index,
                "name": name,
                "input": input_,
                "tool_use_id": step_id,
                _PARENT_ID_KEY: parent_id,
            },
        ))

        async def finish(output: object) -> None:
            await emit(Event(
                kind=EVT_AI_TOOL_CALL_COMPLETE,
                game_id=game_id,
                payload={
                    "round": round_index,
                    "name": name,
                    "tool_use_id": step_id,
                    "output": output,
                },
            ))

        return finish

    return report


def _quote_join(items: Sequence[str]) -> str:
    """'"a", "b"' -- prose spans named back to the model."""
    return ", ".join(f'"{item}"' for item in items)


def _judge_summary(labels: list[str], cleared: set[str]) -> str:
    """Panel OUT text: 'cleared 1/2: rook on b1; kept: Nf5'."""
    kept = [label for label in labels if label not in cleared]
    dropped = [label for label in labels if label in cleared]
    head = f"cleared {len(dropped)}/{len(labels)}"
    if dropped:
        head += ": " + ", ".join(dropped)
    return head + (f"; kept: {', '.join(kept)}" if kept else "")


class AIAnalysisCoordinator:
    def __init__(
        self,
        bus: EventBus,
        provider: LLMProvider,
        registry: ToolRegistry | None = None,
        *,
        board_provider: BoardProvider | None = None,
        recommend_verifier: RecommendVerifier | None = None,
        verifier_registry: ToolRegistry | None = None,
        search_cache: SearchCache | None = None,
        book_provider: BookProvider | None = None,
        play_out_record: PlayOutRecord | None = None,
        turn_prep: TurnPrep | None = None,
        cache_scope_provider: CacheScopeProvider | None = None,
        code_mode: bool = False,
    ) -> None:
        self._bus = bus
        # Default provider for callers that don't supply one per turn.
        # Per-turn override (run(provider=...)) is the seam later phases
        # use to swap prompts / agents without rebuilding the coordinator.
        self._provider = provider
        self._registry = registry if registry is not None else ToolRegistry()
        # run_script in place of the tools a script can chain (SV_AI_CODE),
        # for a provider that takes it: see turn_code_mode
        self._code_mode = code_mode
        # Engine-backed toolset for verifier sub-runs (delegate target).
        # When None, `delegate` has nothing to dispatch to and the
        # narrator runs without subagents -- the pre-subagent behavior.
        self._verifier_registry = verifier_registry
        # Board provider gives the dedup-key normalizers the live position
        # to canonicalize move/square args against. None disables dedup
        # keying for those tools (tests / non-live callers).
        self._board_provider = board_provider
        # End-of-turn verifier; None disables it.
        self._recommend_verifier = recommend_verifier
        # Cross-tool engine-search cache, shared with the engine tools.
        # Cleared at turn start (position is stable within a turn, not
        # across). None when the tools aren't cache-wired (tests).
        self._search_cache = search_cache
        self._search_cache_scope: object = None
        self._cache_scope_provider = cache_scope_provider
        # The narrator's play_out lines and first moves, shared with the
        # play_out and recommend_move tools. Cleared at turn start like the
        # search cache. None when the tools aren't wired (tests).
        self._play_out_record = play_out_record
        self._turn_prep = turn_prep
        # True once the turn fell back (see _maybe_fall_back); read by
        # recommend_move through turn_fallback(). False outside a turn.
        self._turn_fallback: bool = False
        # The in-flight delegate's move and aim, for its verifier's test_aim
        # (through active_aim()). None outside a delegate.
        self._active_aim: AimTest | None = None
        # Opening book: lets prose links tell another opening's full name
        # from a short form of the turn's own. None skips that guard.
        self._book_provider = book_provider
        self._lock = asyncio.Lock()
        # Turns waiting on `_lock` (a prior turn still in its teardown):
        # running already, for turn_running.
        self._starting: set[asyncio.Task] = set()
        self._task: asyncio.Task | None = None
        self._cancel_token: CancelToken | None = None
        # Provider active for the current turn. Set in run() so verifier
        # sub-runs (delegate) reuse the same per-turn provider instead of
        # the default. None outside a turn.
        self._active_provider: LLMProvider | None = None
        # The turn's position data (FEN, side-to-move, moves), narrator
        # steers stripped. Lets verifier sub-runs ground their tool calls
        # in the same position the narrator sees. Empty outside a turn.
        self._turn_context: str = ""
        # True when this turn carries the opening-theory steer: prose may
        # cite off-board sibling-variation moves, so board-legality checks
        # are skipped (see _position_check). False outside a turn.
        self._opening_turn: bool = False
        # The turn's book move (UCI); recommend_move accepts it unsearched.
        self._turn_book_move: str | None = None
        # Openings put in front of the narrator this turn, by name: the
        # game's own plus every related_openings row. Prose naming one is
        # linked to its line (see _emit_opening_links). Empty outside a turn.
        self._turn_openings: dict[str, Opening] = {}
        # tool_use_id of the in-flight delegate call; its verifier's
        # nested tool events stamp this so the client renders them under
        # the right "Verifying line" row. Late-bound. None when idle.
        self._active_delegate_id: str | None = None
        # game_id of the current turn, for stamping verifier-origin tool
        # events so the client muxes them into this session. None outside
        # a turn.
        self._turn_game_id: str | None = None
        # Round cap for verifier sub-runs this turn. Set in run() from the
        # caller's setting; the module default applies outside a turn.
        self._verifier_max_rounds: int = VERIFIER_MAX_ROUNDS
        # True if any delegate's verifier sub-run capped out this turn.
        self._verifier_round_cap_hit: bool = False
        # In-mem buffer of events emitted by the current/most-recent
        # turn. Reset on run() start, cleared on analysis stop or a failed
        # turn's ack. Lets a reconnecting client rehydrate the panel.
        self._replay_buffer: list[dict] = []
        # Per-turn token totals (narrator + verifier sub-runs combined).
        # None until the provider reports usage -- providers without
        # accounting leave it None, so the done event omits `usage`.
        self._turn_usage: dict[str, int] | None = None
        # Monotonic per-turn sequence stamped on each emitted event;
        # the client uses it to dedupe replay vs live events.
        self._seq = 0
        # Runs from run() start to turn end. Feeds the panel's elapsed timer
        # (done payload, replay of an in-flight turn).
        self._turn_clock = RunClock()

    async def run(
        self,
        *,
        game_id: str | None = None,
        provider: LLMProvider | None = None,
        mode: PromptMode = "coach",
        position_data: str | None = None,
        book_move_uci: str | None = None,
        book_alternatives: tuple[str, ...] = (),
        opening: Opening | None = None,
        max_tool_rounds: int = MAX_TOOL_ROUNDS,
        verifier_max_rounds: int = VERIFIER_MAX_ROUNDS,
    ) -> None:
        """Run one analysis turn end-to-end.

        Loops: provider round -> on tool_use, dispatch via registry,
        append assistant + tool_result, next round. Stops when the model
        returns without a tool_use or `max_tool_rounds` is reached. Emits
        a terminal ai_info event on every exit path so the UI never
        hangs. `max_tool_rounds`/`verifier_max_rounds` default to the
        env-backed module caps; the UI overrides them per turn.

        `position_data` carries the game context (FEN + SAN history) the
        agent needs to actually analyze something, in the system prompt;
        the user message is only the mode's request (turn_request). Built
        by the caller (`api/_ai_kick.py`) via `build_position_data`. None
        leaves it out, for tests that don't care about position context.

        `book_move_uci` is the theory reply the caller found for the
        position: a `recommend_move` of it is accepted without the
        red-team hold. `book_alternatives` (UCI) ride the
        `ai_recommendation` payload when that move is the accepted pick,
        for the board's secondary arrows. `opening` is the opening the
        game is in; prose naming it is linked to its line.
        """
        active = provider or self._provider
        position_data = position_data or ""
        request = turn_request(mode)
        async with self._turn_lock(game_id):
            # read with the board, under the lock: prompt and hold agree
            live = self._search_cache is not None and self._search_cache.live()
            self._task = asyncio.current_task()
            self._cancel_token = CancelToken()
            self._active_provider = active
            # Searches are keyed by position: a new turn on the same one, with
            # the same engine, reuses them; refutations are the turn's own.
            if self._search_cache is not None:
                board = self._board_provider() if self._board_provider is not None else None
                scope = (
                    board.epd() if board is not None else None,
                    self._cache_scope_provider() if self._cache_scope_provider is not None else None,
                )
                if scope != self._search_cache_scope:
                    self._search_cache.clear()
                    self._search_cache_scope = scope
                self._search_cache.clear_refuted()
                self._search_cache.clear_forced()
            if self._play_out_record is not None:
                self._play_out_record.clear()
            if self._turn_prep is not None:
                note = self._turn_prep()
                if note:
                    position_data += note + "\n"
            registry, script_registry, api = self._split_registry(
                self._registry, NARRATOR_EXAMPLE,
            )
            system_prompt = registry.render(
                assemble_system_prompt(
                    mode, tools=registry.specs(), tools_api=api,
                    prompt_rules=active.prompt_rules, position_data=position_data,
                    prompt_swaps=active.prompt_swaps,
                )
            )
            # turn_context grounds verifier sub-runs. Strip the narrator-only
            # steers: opening steers name tools the verifier registry lacks,
            # the playbook line is strategy prose that would only bias it.
            turn_context, self._opening_turn = split_narrator_steers(position_data)
            self._turn_context = turn_context
            self._turn_book_move = book_move_uci
            self._turn_openings = {opening.name: opening} if opening else {}
            self._turn_game_id = game_id
            self._verifier_max_rounds = verifier_max_rounds
            # OR'd true by any delegate whose verifier sub-run hits its round
            # cap this turn; surfaced once on the done event (gear note).
            self._verifier_round_cap_hit = False
            self._seq = 0
            self._replay_buffer = []
            self._turn_usage = None
            self._turn_clock.start()
            self._turn_fallback = False
            messages: list[Message] = [{"role": "user", "content": request}]
            tool_schemas = registry.schemas() or None
            has_recommend_move = any(
                t.get("name") == RECOMMEND_MOVE_TOOL_NAME
                for t in (tool_schemas or [])
            )
            # code mode: a script's function, not in tool_schemas
            has_delegate = _DELEGATE_TOOL_NAME in self._registry.names()
            done_payload: dict = {"done": True}
            async with open_transcript() as transcript:
                await transcript.turn_start({
                    "mode": mode,
                    "game_id": game_id,
                    "provider": type(active).__name__,
                    "tools": [t.get("name") for t in tool_schemas] if tool_schemas else [],
                })
                await transcript.system_prompt(system_prompt)
                await transcript.user_message(request)
                config = _LoopConfig(
                    mode=mode,
                    registry=registry,
                    script_registry=script_registry,
                    system_prompt=system_prompt,
                    tool_schemas=tool_schemas,
                    max_rounds=max_tool_rounds,
                    emit=self._emit,
                    game_id=game_id,
                    provider=active,
                    transcript=transcript,
                    completeness_nudge=(
                        _RECOMMEND_NUDGE_PROMPTS[mode] if has_recommend_move else None
                    ),
                    track_recommend=has_recommend_move,
                    explain_prompt=assemble_explain_prompt(
                        mode, position_data, active.prompt_rules,
                    ),
                    enforce_red_team=has_recommend_move and has_delegate and not live,
                    live=live,
                    book_move_uci=book_move_uci,
                    link_openings=True,
                )
                recommended_uci: str | None = None
                recommended_depth: int | None = None
                try:
                    # what runs, for every client's panel title (replayed
                    # too); inside the try: the effort lookup may be cancelled
                    if active.model:
                        await self._emit(Event(
                            kind=EVT_AI_TURN_INFO, game_id=game_id,
                            payload={"model": active.model, "effort": await active.effort_in_force()},
                        ))
                    result = await self._run_loop(messages, config)
                    recommended_uci = result.recommended_uci
                    recommended_depth = result.recommended_depth
                    # A delegate's verifier sub-run that capped out this turn
                    # never produced a verdict; surface the gear note so the
                    # user can raise the verifier-rounds setting.
                    if self._verifier_round_cap_hit:
                        done_payload["verifier_round_cap"] = True
                    if result.round_cap_hit:
                        # Loop hit the guardrail, not a natural answer;
                        # lets the UI surface "stopped early; raise the
                        # cap in Settings" if it wants to.
                        done_payload["round_cap"] = True
                        log.warning(
                            "AI agent loop hit round cap (%d); raise the Max tool rounds setting if intentional",
                            max_tool_rounds,
                        )
                    elif not result.text_published:
                        # Model exited the loop with zero user-facing
                        # text (reasoning-only models, refusals).
                        done_payload["no_response"] = True
                    elif has_recommend_move and recommended_uci is None:
                        # Naturally ended without any move despite the repeated
                        # nudge -- distinct from a round-cap so the UI says "no
                        # move chosen", not "raise the cap".
                        done_payload["no_recommendation"] = True
                        # Server count: the client can't see silent rounds.
                        done_payload["rounds"] = result.rounds
                        log.info("AI turn ended with no accepted recommend_move")
                except asyncio.CancelledError:
                    done_payload["cancelled"] = True
                    raise
                except Exception as exc:
                    # Trace only for a bare exception (its cause chain is the
                    # detail); for provider rejections it is noise.
                    log.error(
                        "AI agent loop failed: %s: %s", type(exc).__name__, exc,
                        exc_info=not str(exc),
                    )
                    done_payload.update(_error_fields(exc))
                    raise
                finally:
                    if (
                        recommended_uci is not None
                        and not done_payload.get("cancelled")
                        and self._recommend_verifier is not None
                        and self._cancel_token is not None
                    ):
                        try:
                            payload = await self._recommendation_payload(
                                recommended_uci, recommended_depth,
                                book_move_uci, book_alternatives,
                            )
                            if payload is not None:
                                await self._emit(
                                    Event(
                                        kind=EVT_AI_RECOMMENDATION,
                                        game_id=game_id,
                                        payload=payload,
                                    )
                                )
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            log.warning(
                                "recommendation verification failed for %s: %s: %s",
                                recommended_uci, type(exc).__name__, exc,
                            )
                    # Final totals ride the done event too, so a client that
                    # missed the per-round ai_usage stream (or replays only
                    # the terminal event) still renders the turn's cost.
                    if self._turn_usage is not None:
                        done_payload["usage"] = dict(self._turn_usage)
                        if active.provider_name:
                            done_payload["provider"] = active.provider_name
                    done_payload["elapsed_ms"] = self.turn_elapsed_ms()
                    await transcript.turn_end(done_payload)
                    await self._emit(
                        Event(
                            kind=EVT_AI_INFO,
                            game_id=game_id,
                            payload=done_payload,
                        )
                    )
                    self._task = None
                    self._cancel_token = None
                    self._active_provider = None
                    self._turn_clock.stop()
                    self._turn_context = ""
                    self._opening_turn = False
                    self._turn_book_move = None
                    self._turn_openings = {}
                    self._turn_game_id = None
                    self._active_delegate_id = None
                    self._turn_fallback = False

    async def _run_loop(
        self, messages: list[Message], config: _LoopConfig,
    ) -> _LoopResult:
        """Shared multi-round agent loop. Drives provider rounds, streams
        text/thinking via `config.emit`, and dispatches tool calls (with
        single-slot dedup + lazy card injection). Returns a `_LoopResult`;
        the caller owns transcript framing, recommend verification, and the
        terminal done event.

        Used by both the narrator turn (`run`, real emit) and verifier
        sub-runs (`_run_verifier`, silent emit). The two differ only via
        `config`."""
        st = _LoopState()
        for round_index in range(config.max_rounds):
            # stuck making one call for no progress, no fallback left; not
            # the round cap: more rounds would not help
            if st.same_calls >= MAX_SAME_CALLS and not self._can_fall_back(config, st):
                log.info(
                    "stuck (%s): one call made %d times for no progress; ending",
                    config.mode, st.same_calls,
                )
                st.round_cap_hit = False
                break
            st.rounds = round_index + 1
            self._maybe_fall_back(messages, config, st, round_index)
            rnd = await self._stream_round(messages, config, st, round_index)
            if not rnd.truncated or rnd.pending_tools:
                st.truncations = 0
            correction = await self._check_round_prose(config, st, rnd)
            if rnd.pending_tools:
                await self._dispatch_round_tools(messages, config, st, rnd, correction)
                if rnd.refused:
                    if self._after_final_refusal(messages, st, rnd):
                        break
                elif st.final_pick:
                    messages[:] = [_explain_request(messages, st.recommended_san)]
                    config = replace(config, tool_schemas=None, system_prompt=config.explain_prompt)
                continue
            # a correction goes first: it is injected below, and its items
            # are already marked as corrected
            if rnd.truncated and correction is None and self._after_truncation(
                messages, config, st, rnd,
            ):
                continue
            if correction is not None:
                # A mismatch blocks natural exit: append the round's prose and
                # inject the corrective so the model self-corrects next round.
                _inject_nudge(messages, rnd.chunks, correction)
                continue
            if await self._handle_natural_exit(messages, config, st, rnd):
                break
        # On round-cap the narrator falls back to all-rounds text (consumer
        # is recommended_uci). The verifier must NOT -- its prose IS the
        # verdict; cross-round self-talk would poison it. Empty -> no verdict.
        final = st.final_text or ("".join(st.text_parts) if config.track_recommend else "")
        return _LoopResult(
            final_text=final,
            recommended_uci=st.recommended_uci,
            recommended_depth=st.recommended_depth,
            round_cap_hit=st.round_cap_hit,
            text_published=st.text_published,
            rounds=st.rounds,
            aim_tests=st.aim_tests,
        )

    def _after_final_refusal(
        self, messages: list[Message], st: _LoopState, rnd: _Round,
    ) -> bool:
        """A round whose tool calls were refused after a final pick. True ends
        the turn: prose came with the calls, or the calls kept coming; else
        the request to explain is sent again, with the refusal."""
        st.final_refusals += 1
        if rnd.had_text or st.final_refusals > _FINAL_REFUSALS_MAX:
            log.info("final pick: ending the turn after %d refusals", st.final_refusals)
            st.round_cap_hit = False
            return True
        del messages[1:]
        _inject_nudge(messages, [], _MOVE_FINAL_DETAIL)
        return False

    def _after_truncation(
        self, messages: list[Message], config: _LoopConfig, st: _LoopState, rnd: _Round,
    ) -> bool:
        """A round cut at its output-token cap with no tool call. True when a
        nudge was injected for another round; False lets it exit as usual."""
        st.truncations += 1
        pick_pending = config.track_recommend and st.recommended_uci is None
        if st.truncations == 1:
            nudge = _post_recommend_nudge(st.recommended_san) if st.final_pick else _TRUNCATED_NUDGE
        elif (
            st.truncations == 2 and pick_pending and not st.fallback
            and self._play_out_record is not None
            and self._play_out_record.any_tried()
        ):
            st.fallback = True
            self._turn_fallback = True
            nudge = _TRUNCATED_FALLBACK_NUDGE
        else:
            log.info("output cap (%s): round %d truncated again; exiting", config.mode, rnd.index)
            return False
        log.info("output cap (%s): round %d truncated; nudging", config.mode, rnd.index)
        st.force_tool_next = pick_pending
        _inject_nudge(messages, rnd.chunks, nudge)
        return True

    def _can_fall_back(self, config: _LoopConfig, st: _LoopState) -> bool:
        """No pick yet, no fallback yet, and something tried to fall back on."""
        return (
            config.track_recommend
            and not st.fallback
            and st.recommended_uci is None
            and self._play_out_record is not None
            and self._play_out_record.any_tried()
        )

    def _maybe_fall_back(
        self,
        messages: list[Message],
        config: _LoopConfig,
        st: _LoopState,
        round_index: int,
    ) -> None:
        """FALLBACK_ROUNDS_LEFT or fewer rounds before the cap, or stuck
        making one call for no progress, with no pick yet: tell the narrator to
        recommend now, and from here recommend_move takes the best
        played-out move unconditionally (a player out of clock plays the
        best move found). Once, at the first such round with something
        tried -- with nothing, no move could be taken."""
        out_of_rounds = config.max_rounds - round_index <= FALLBACK_ROUNDS_LEFT
        stuck = st.same_calls >= MAX_SAME_CALLS
        if not (out_of_rounds or stuck) or not self._can_fall_back(config, st):
            return
        log.info(
            "fallback nudge (%s): %d rounds left, %d same calls",
            config.mode, config.max_rounds - round_index, st.same_calls,
        )
        st.fallback = True
        self._turn_fallback = True
        st.force_tool_next = True
        messages.append(_harness_message(_FALLBACK_NUDGE if out_of_rounds else _STALLED_NUDGE))

    async def _stream_round(
        self,
        messages: list[Message],
        config: _LoopConfig,
        st: _LoopState,
        round_index: int,
    ) -> _Round:
        """Run one provider call, streaming its text and thinking onto the
        bus. All its tool calls are returned as `pending_tools`, to run in
        order. Providers send calls last, so prose after one is an inline
        call's made-up continuation: skipped (thinking is kept)."""
        emit = config.emit
        game_id = config.game_id
        rnd = _Round(index=round_index)
        force_tool = st.force_tool_next or (
            config.force_first_round_tool and round_index == 0
        )
        st.force_tool_next = False
        provider_stream = config.provider.stream(
            system=config.system_prompt,
            messages=messages,
            tools=config.tool_schemas,
            transcript=config.transcript,
            round_index=round_index,
            thinking=config.thinking_override,
            force_tool_call=force_tool,
        )
        # Strip paired markdown (**, __, `) so the panel renders clean
        # prose rather than raw emphasis markers.
        async for chunk in strip_markdown_stream(provider_stream):
            if rnd.pending_tools and chunk.kind == "text":
                continue
            rnd.chunks.append(chunk)
            await config.transcript.chunk(round_index, chunk)
            if chunk.kind == "text" and chunk.text:
                # Non-whitespace only: a whitespace-only turn produced no
                # real answer, so it reads as no_response, not a (missing)
                # recommendation. Matches _round_produced_output's strip.
                if chunk.text.strip():
                    st.text_published = True
                st.text_parts.append(chunk.text)
                payload = {"delta": chunk.text, "round": round_index}
                rnd.think_timer.spend_into(payload)
                await emit(
                    Event(kind=EVT_AI_INFO, game_id=game_id, payload=payload)
                )
            elif chunk.kind == "thinking" and chunk.text:
                rnd.think_timer.start()
                await emit(
                    Event(
                        kind=EVT_AI_THINKING,
                        game_id=game_id,
                        payload={"delta": chunk.text, "round": round_index},
                    )
                )
            elif chunk.kind == "usage" and chunk.usage is not None:
                await self._add_usage(chunk.usage)
            elif chunk.kind == "truncated":
                rnd.truncated = True
            elif chunk.kind == "tool_use":
                rnd.pending_tools.append(chunk)
        return rnd

    async def _check_round_prose(
        self, config: _LoopConfig, st: _LoopState, rnd: _Round,
    ) -> str | None:
        """Single-board prose check, every round. A new hit surfaces a
        self-correction note and returns a fact-anchored corrective to
        inject; a repeat is only struck. A clean round's opening names are
        linked instead. None when nothing needs correcting."""
        emit = config.emit
        game_id = config.game_id
        round_index = rnd.index
        pc, repeat_pc = self._position_check(
            rnd.chunks, st.replayed_lines,
        ).partition(st.corrected_items)
        # Split off flags the prose placed in another position: not struck,
        # but the narrator is asked (once per item) to name such positions.
        # Repeats were already ruled on, so they skip the judge.
        pc, other = await self._apply_semantic_check(pc, rnd.chunks, config, round_index)
        # The ask rides along only when a round follows anyway (a corrective
        # or a pending tool call): a round forced for it would repeat the
        # unstruck prose.
        rephrase = (
            sorted(other - st.rephrase_asked)
            if pc.hit or rnd.pending_tools else []
        )
        st.rephrase_asked.update(rephrase)
        # Tool-mention-only hits carry no surface to strike; skip the UI
        # note (it would mark nothing) but still return the corrective so
        # the model rewrites the sentence. A new leak hides the round's
        # prose (the corrective asks for it again); a repeat draws no retry,
        # so hiding would leave the reader nothing -- strike it.
        surfaces = _sort_surfaces(
            pc.surfaces + repeat_pc.surfaces + repeat_pc.leak_surfaces
        )
        hide_prose = pc.hides_prose
        if surfaces or hide_prose:
            await self._emit_position_note(
                emit=emit, game_id=game_id, round_index=round_index,
                surfaces=surfaces, hide_prose=hide_prose,
            )
        elif config.link_openings:
            await self._emit_opening_links(
                emit=emit, game_id=game_id, round_index=round_index,
                chunks=rnd.chunks,
            )
        if pc.hit:
            st.corrected_items |= pc.keys
        if not (pc.hit or rephrase):
            return None
        return self._position_check_message(pc, rephrase)

    async def _handle_natural_exit(
        self,
        messages: list[Message],
        config: _LoopConfig,
        st: _LoopState,
        rnd: _Round,
    ) -> bool:
        """A round that ended without a tool call. Returns True when the turn
        ends here, False when a nudge was injected for another round.

        Completeness nudge: narrator re-nudges each clean exit until a move
        is accepted (stopping on a stall); verifier nudges once to search
        the move before concluding. Gated on real output: a silent round
        ends the turn (a model that produced nothing won't comply with one
        more prompt) rather than burning rounds re-nudging it. Exception,
        once: the narrator went silent right after a fresh (rejected)
        attempt -- it is still engaged, so force one more try."""
        emit = config.emit
        game_id = config.game_id
        mode = config.mode
        round_chunks = rnd.chunks
        produced = _round_produced_output(round_chunks)
        silent_retry = (
            not produced
            and config.track_recommend
            and not st.silent_renudge_used
            and st.nudge_sent
            and st.recommend_attempts > st.attempts_at_last_nudge
        )
        if self._needs_nudge(
            config, st.nudge_sent, st.recommended_uci, bool(st.aim_tests),
            st.recommend_attempts, st.attempts_at_last_nudge,
        ) and (produced or silent_retry):
            st.silent_renudge_used = st.silent_renudge_used or silent_retry
            log.info("completeness nudge (%s): injecting nudge", mode)
            st.nudge_sent = True
            st.attempts_at_last_nudge = st.recommend_attempts
            # Narrator: the nudged round must call a tool, so it can't
            # exit in prose again without attempting a move.
            st.force_tool_next = config.track_recommend
            _inject_nudge(messages, round_chunks, config.completeness_nudge)
            return False
        # Prose in a post-acceptance round is the conclusion we
        # wanted -- record it so the nudge below doesn't fire.
        if st.recommended_uci is not None and rnd.had_text:
            st.prose_after_recommend = True
        # Move accepted but no closing conclusion yet: ask for it
        # once. Small models treat the tool call as the end; this
        # backstops the prompt. Narrator-only (track_recommend).
        if (
            config.track_recommend
            and st.recommended_uci is not None
            and not st.prose_after_recommend
            and not st.post_recommend_nudge_sent
        ):
            # Fires even on a silent round -- that IS the trigger
            # (model treated the accepting call as the end). The
            # empty turn becomes a placeholder so the wire stays valid.
            log.info("post-recommend nudge (%s): asking for conclusion", mode)
            st.post_recommend_nudge_sent = True
            _inject_nudge(
                messages,
                round_chunks,
                _post_recommend_nudge(st.recommended_san),
            )
            return False
        # Prose naming a different move than the one recorded: the
        # arrow and the text disagree on screen. Re-prompt once, then
        # strike the offending spans and ship (a stalled model would
        # otherwise burn the round budget re-asserting).
        mismatch = self._recommend_mismatch(
            round_chunks, st.recommended_uci, st.recommended_san,
        )
        if mismatch is not None:
            surfaces, named = mismatch
            if not st.mismatch_nudge_sent:
                log.info(
                    "recommend-mismatch nudge (%s): prose names %s, recorded %s",
                    mode, named, st.recommended_san,
                )
                st.mismatch_nudge_sent = True
                _inject_nudge(
                    messages,
                    round_chunks,
                    _RECOMMEND_MISMATCH_NUDGE.format(
                        san=st.recommended_san, named=named,
                    ),
                )
                return False
            await self._emit_position_note(
                emit=emit, game_id=game_id, round_index=rnd.index,
                surfaces=surfaces,
            )
        # Verdict = this final round's prose only, so cross-round
        # tool-call self-talk ("I need the FEN", "let me check")
        # doesn't leak up to the narrator.
        round_text = "".join(
            c.text for c in round_chunks if c.kind == "text" and c.text
        )
        if (
            config.require_verdict
            and round_text.strip()
            and not _VERDICT_LEAD_RE.match(round_text)
        ):
            if not st.verdict_nudge_sent:
                log.info("verdict nudge (%s): reply is not a verdict", mode)
                st.verdict_nudge_sent = True
                _inject_nudge(messages, round_chunks, _VERIFIER_VERDICT_NUDGE)
                return False
            log.warning("verifier reply is not a verdict; dropped: %r", round_text)
            round_text = ""
        # Past the one test nudge: a verdict with no tested reply is
        # invented, so it is dropped rather than passed on.
        if config.require_aim_test and round_text.strip() and not st.aim_tests:
            log.warning("verifier verdict without a test_aim; dropped: %r", round_text)
            round_text = ""
        st.round_cap_hit = False
        await _flush_think(emit, rnd.think_timer, game_id, rnd.index)
        st.final_text = round_text
        return True

    async def _dispatch_round_tools(
        self,
        messages: list[Message],
        config: _LoopConfig,
        st: _LoopState,
        rnd: _Round,
        correction: str | None,
    ) -> None:
        """Run the round's tool calls in order and append their results in
        one message (plus any `correction` and failure nudge) for the next
        round."""
        messages.append(_assistant_message(rnd.chunks))
        results: list[tuple[str, dict, str | None]] = []
        seen: set = set()
        # a call refused after a pick that turned final in this same round
        # was chosen before that verdict: no refusal round
        final_before = st.final_pick
        for call in rnd.pending_tools:
            output = await self._run_round_call(config, st, rnd, call, seen)
            _count_same_call(st, call, output)
            card = self._inject_card_once(
                call.tool_name, st.cards_injected, registry=config.registry,
            )
            results.append((call.tool_use_id, output, card))
        rnd.refused = rnd.refused and final_before
        messages.append(_tool_results_message(results))
        # Correct a mismatch in this round's prose. After the tool_results
        # so every assistant tool_use is paired before this user message.
        if correction is not None:
            messages.append(_harness_message(correction))
        # Steer to a new play_out idea after enough failed recommend attempts.
        # After the tool_results (every tool_use needs a matching result
        # before a user-role nudge). One-shot until a play_out re-arms it.
        if (
            st.recommend_failure_nudge_armed
            and st.consecutive_recommend_failures >= MAX_RECOMMEND_FAILURES
        ):
            log.info(
                "recommend-failure nudge (%s): new idea after %d failures",
                config.mode, st.consecutive_recommend_failures,
            )
            st.recommend_failure_nudge_armed = False
            messages.append(_harness_message(_RECOMMEND_FAILURE_NUDGE))
        await _flush_think(config.emit, rnd.think_timer, config.game_id, rnd.index)

    async def _run_round_call(
        self,
        config: _LoopConfig,
        st: _LoopState,
        rnd: _Round,
        pending_tool: ProviderChunk,
        seen: set,
    ) -> dict:
        """One tool call of the round: its dispatch (or dedup hit), the
        loop policy it feeds, its UI events and transcript entry. Returns
        the result the model reads. `seen` collects this round's play_out
        ideas and pick (see _repeats_in_round); a repeat is refused
        undispatched."""
        emit = config.emit
        game_id = config.game_id
        mode = config.mode
        round_index = rnd.index
        # Single-slot dedup. Cache hit returns the prior result
        # without re-dispatching and without a duplicate UI dot.
        key = self._dedup_key(pending_tool)
        refuse = st.final_pick
        rnd.refused = rnd.refused or refuse
        repeat = None if refuse else _repeats_in_round(pending_tool, seen)
        cache_hit = (
            not refuse
            and repeat is None
            and key is not None
            and st.last_call is not None
            and st.last_call[0] == key
        )
        if cache_hit:
            log.info("tool dedup hit: %s", pending_tool.tool_name)
            tool_output = st.last_call[1]
        else:
            # Surface the call to the UI only on a real dispatch.
            tool_payload = {
                "round": round_index,
                "name": pending_tool.tool_name,
                "input": pending_tool.tool_input,
                "tool_use_id": pending_tool.tool_use_id,
            }
            if (
                config.live and pending_tool.tool_name == RECOMMEND_MOVE_TOOL_NAME
                and not refuse and repeat is None
            ):
                # its final check takes "Answer now" (answer_now)
                tool_payload[_STOPPABLE_KEY] = True
            rnd.think_timer.spend_into(tool_payload)
            await emit(
                Event(
                    kind=EVT_AI_TOOL_CALL,
                    game_id=game_id,
                    payload=tool_payload,
                )
            )
            # Tag the verifier's nested events with this delegate's
            # id (client nesting); cleared after so a later narrator
            # call isn't misattributed.
            is_delegate = pending_tool.tool_name == _DELEGATE_TOOL_NAME
            if is_delegate:
                self._active_delegate_id = pending_tool.tool_use_id
            reporter = _progress_reporter(
                emit, game_id, round_index, pending_tool.tool_use_id,
            )
            try:
                with reporting_progress(reporter):
                    if refuse:
                        tool_output = tool_error(_MOVE_FINAL_ERROR, _MOVE_FINAL_DETAIL)
                    elif repeat is not None:
                        tool_output = repeat
                    elif (
                        pending_tool.tool_name == SCRIPT_TOOL_NAME
                        and pending_tool.tool_input_error is None
                        and config.script_registry is not None
                    ):
                        tool_output = await self._run_script(config, st, rnd, pending_tool)
                    else:
                        tool_output = await self._dispatch_tool(
                            pending_tool, registry=config.registry,
                            script_registry=config.script_registry,
                        )
            finally:
                if is_delegate:
                    self._active_delegate_id = None
            if key is not None and repeat is None:
                # Cache success and error alike (deterministic rejection
                # is as redundant as success) -- and always the raw
                # result: the red-team hold below is per-call policy. Not a
                # repeat's refusal: the same call next round must run.
                st.last_call = (key, tool_output)
            elif pending_tool.tool_name == PLAY_OUT_TOOL_NAME:
                # a play_out changes recommend_move's ruling: a repeat after
                # it is a new call
                st.last_call = None
        # Hold the first un-red-teamed accept (one-shot; book move, fallback,
        # a move recommend_move put in place of the model's or settled as
        # final, and one already accepted exempt) BEFORE any event/transcript
        # sees the output, so the UI, the transcript, and the model all read
        # the same result.
        if (
            config.track_recommend
            and pending_tool.tool_name == RECOMMEND_MOVE_TOOL_NAME
            and config.enforce_red_team
            and not st.fallback
            and not self._grant_spent()
            and not st.red_team_nudge_sent
            and _is_accepted_recommend(tool_output)
            and not tool_output.get(REPLACED_KEY)
            and not tool_output.get(FINAL_KEY)
            and tool_output["uci"] not in (
                config.book_move_uci, st.recommended_uci, *st.red_teamed,
            )
        ):
            st.red_team_nudge_sent = True
            tool_output = _held(tool_output, _RED_TEAM_FIRST_ERROR, _RED_TEAM_FIRST_NUDGE)
            log.info("red-team nudge (%s): holding unchecked accept", mode)
        elif (
            config.track_recommend
            and pending_tool.tool_name == RECOMMEND_MOVE_TOOL_NAME
            and not st.fallback
            and _is_accepted_recommend(tool_output)
            and st.unread_refuted.pop(tool_output["uci"], None) == rnd.index
        ):
            tool_output = _held(tool_output, _VERDICT_UNREAD_ERROR, _VERDICT_UNREAD_NUDGE)
            log.info("holding a pick sent beside its unread refutation (%s)", mode)
        if not cache_hit:
            await emit(
                Event(
                    kind=EVT_AI_TOOL_CALL_COMPLETE,
                    game_id=game_id,
                    payload={
                        "round": round_index,
                        "name": pending_tool.tool_name,
                        "tool_use_id": pending_tool.tool_use_id,
                        # Surfaced in the panel's tool-call OUT block.
                        "output": tool_output,
                    },
                )
            )
        # A *successful* play_out call resets the failure streak and
        # re-arms the nudge. An errored call (malformed args, illegal move)
        # doesn't count, or repeated bad calls would never escalate.
        if (
            config.track_recommend
            and pending_tool.tool_name == PLAY_OUT_TOOL_NAME
            and isinstance(tool_output, dict)
            and not tool_output.get(ERROR_KEY)
        ):
            st.consecutive_recommend_failures = 0
            st.recommend_failure_nudge_armed = True
        # A verdict-bearing delegate marks its move red-teamed, and so does
        # a refutation no test_aim backed (the aim survived); other
        # errors (bad move, no verdict) don't count.
        if (
            config.track_recommend
            and pending_tool.tool_name == _DELEGATE_TOOL_NAME
            and isinstance(tool_output, dict)
            and (not tool_output.get(ERROR_KEY) or tool_output.get(MOVE_SURVIVED_KEY))
        ):
            # a verdict means its move parsed
            move = parse_move_canonical(self._board_provider(), pending_tool.tool_input[MOVE_KEY])
            st.red_teamed.add(move.uci())
            if tool_output.get(REFUTATION_KEY):
                st.unread_refuted[move.uci()] = rnd.index
        # Only a sound reply whose line could judge the aim tests it.
        if (
            config.require_aim_test
            and pending_tool.tool_name == TEST_AIM_TOOL_NAME
            and isinstance(tool_output, dict)
            and tool_output.get(SOUND_KEY) is True
            and not tool_output.get(UNTESTED_KEY)
        ):
            st.aim_tests.append(tool_output)
        # Lines the server replayed and handed the model: their moves are
        # exempt from the prose board check (see _position_check).
        st.replayed_lines.extend(_replayed_lines(pending_tool, tool_output))
        # An accepted recommend_move is the turn's pick. Safe to read a
        # cached result: the cached uci matches a fresh dispatch's.
        if config.track_recommend and pending_tool.tool_name == RECOMMEND_MOVE_TOOL_NAME:
            st.recommend_attempts += 1
            accepted = _is_accepted_recommend(tool_output)
            if accepted:
                st.consecutive_recommend_failures = 0
                st.recommended_uci = tool_output["uci"]
                st.recommended_depth = tool_output.get("depth")
                st.recommended_san = tool_output.get("san")
                st.final_pick = bool(tool_output.get(FINAL_KEY))
                if st.recommended_uci == config.book_move_uci:
                    log.info("book move accepted (%s): %s", mode, st.recommended_uci)
                # A conclusion alongside the accepting call counts -- no
                # separate post-move round needed, unless the server switched
                # the move (that prose concluded on another one). Prose in a
                # later round is handled at the natural-exit check.
                if rnd.had_text and not tool_output.get(REPLACED_KEY):
                    st.prose_after_recommend = True
            elif tool_output.get(ERROR_KEY) not in (
                _RED_TEAM_FIRST_ERROR, _VERDICT_UNREAD_ERROR, _MOVE_FINAL_ERROR,
                _ONE_PICK_PER_ROUND_ERROR,
            ):
                st.consecutive_recommend_failures += 1
        await config.transcript.tool_result(
            round_index, pending_tool.tool_use_id, tool_output
        )
        # A survived envelope (overruled refutation) carries an error for
        # the model but isn't a failure: the move passed. The panel badges
        # it from the complete event instead.
        if (
            isinstance(tool_output, dict)
            and tool_output.get(ERROR_KEY)
            and not tool_output.get(MOVE_SURVIVED_KEY)
        ):
            await emit(
                Event(
                    kind=EVT_AI_TOOL_CALL_FAILED,
                    game_id=game_id,
                    payload={
                        "round": round_index,
                        "tool_use_id": pending_tool.tool_use_id,
                        ERROR_KEY: tool_output.get(ERROR_KEY),
                        DETAIL_KEY: tool_output.get(DETAIL_KEY),
                    },
                )
            )
        return tool_output

    def _position_check(
        self, chunks: list[ProviderChunk], replayed_lines: Sequence[str] = (),
    ) -> _PositionCheck:
        """Run the single-board checks on a round's assembled prose, capturing
        each flag's prose surface (for striking) plus its normalized label.
        Later moves of `replayed_lines` are exempt (blanked first): the
        server replayed them. Empty when no board_provider, no live board,
        or no prose."""
        board = self._board_provider() if self._board_provider else None
        if board is None:
            return _PositionCheck(None, [], [], [])
        full_text = "".join(
            c.text for c in chunks if c.kind == "text" and c.text
        )
        # Tool mentions are a style violation, wrong anywhere -- scanned on the
        # full prose, not the truncated board view, so a leak after a future
        # line still counts.
        tool_mentions = find_tool_mentions(full_text)
        tool_leaks = list(iter_tool_label_leaks(full_text, self._leak_names()))
        # Opening turns discuss off-board alternatives (sibling variations,
        # earlier-ply moves), so the board-legality/claim recognizers misfire.
        # Keep only the board-independent tool guards.
        if self._opening_turn:
            return _PositionCheck(
                board, [], [], [], tool_mentions, tool_leaks=tool_leaks,
            )
        # Stop at the first move number past the live ply: beyond it the model
        # is in a hypothetical line, not describing the board. Then blank the
        # replayed lines' moves left before that point (an unnumbered "Bb5
        # then Nge7"). Blanking first would lift the cut and check the prose
        # about a line's end position against the live board.
        text = _without_line_moves(truncate_at_future_line(full_text, board), replayed_lines)
        if not text.strip():
            return _PositionCheck(
                board, [], [], [], tool_mentions, tool_leaks=tool_leaks,
            )
        # SAN moves ('Bxe4') and prose moves ('bishop to a1') are the same
        # kind of error -- an impossible move -- so they share one bucket.
        # One shared dedup set across the move recognizers: a move flagged by
        # an earlier one (keyed by from+to uci, or label) is skipped by later
        # ones, so the same move is never struck twice via different phrasings.
        # The line check owns numbered continuation runs it can anchor: the
        # SAN-token recognizer skips moves inside those spans, so a numbered
        # pair's unmarked Black reply ('24.Nf6+ Qxf6') is neither re-checked
        # from the wrong POV (cleared line) nor struck twice (broken line).
        # Only the bare-token recognizer reads inside a run, so only it takes
        # the spans.
        handled_spans = handled_continuation_spans(text, board)
        seen_moves: set[str] = set()
        move_pairs = (
            list(iter_illegal_moves(text, board, seen_moves, handled_spans))
            + list(iter_illegal_piece_moves(text, board, seen_moves))
            + list(iter_illegal_square_moves(text, board, seen_moves))
            + list(iter_illegal_pawn_moves(text, board, seen_moves))
        )
        line_pairs = [
            (surface, label)
            for surface, label, _span in iter_illegal_continuations(text, board)
        ]
        return _PositionCheck(
            board,
            move_pairs,
            list(iter_false_claim_squares(text, board)),
            line_pairs,
            tool_mentions,
            list(iter_false_bishop_color_refs(text, board))
            + list(iter_false_file_claims(text, board))
            + list(iter_false_file_openness(text, board))
            + list(iter_false_tactic_claims(text, board))
            + list(iter_false_illegality_claims(text, board))
            + list(iter_false_occupancy_claims(text, board)),
            tool_leaks,
        )

    def _leak_names(self) -> list[str]:
        """Tool names and result keys the prose must never carry."""
        names = self._registry.names() + [_VERDICT_KEY]
        if self.turn_code_mode():
            names.append(SCRIPT_TOOL_NAME)
        if self._verifier_registry is not None:
            names += self._verifier_registry.names()
        return list(dict.fromkeys(names))

    def _recommend_mismatch(
        self,
        chunks: list[ProviderChunk],
        recommended_uci: str | None,
        recommended_san: str | None,
    ) -> tuple[list[str], str] | None:
        """Detect closing prose that describes a move other than the recorded
        one -- the bug where the arrow shows Qg3 and the text explains Ne3.
        Returns (surfaces to strike, first named move) or None when clean.

        Only fires when the recorded move is absent from the prose entirely:
        naming it alongside a rejected alternative ("Qg3 is stronger than
        Ne3") is legitimate comparison, not a mismatch."""
        board = self._board_provider() if self._board_provider else None
        if board is None or not recommended_uci or not recommended_san:
            return None
        text = "".join(c.text for c in chunks if c.kind == "text" and c.text)
        if not text.strip():
            return None
        named: list[tuple[str, str]] = []
        for surface, bare, move in iter_stm_moves(text, board):
            if move.uci() == recommended_uci:
                return None
            named.append((surface, bare))
        if not named:
            return None
        return [surface for surface, _bare in named], named[0][1]

    async def _apply_semantic_check(
        self,
        pc: _PositionCheck,
        chunks: list[ProviderChunk],
        config: _LoopConfig,
        round_index: int,
    ) -> tuple[_PositionCheck, set[str]]:
        """Split off the flags the model judges the prose to place in another
        position: returns (pc without them, their labels). No-op when the flag
        is off or nothing is judgeable. The round trip shows in the panel's
        tool list as a call/result pair."""
        if not SEMANTIC_CHECK_ENABLED or pc.board is None:
            return pc, set()
        items = pc.judge_items
        if not items:
            return pc, set()
        labels = [label for label, _fact in items]
        prose = "".join(c.text for c in chunks if c.kind == "text" and c.text)
        # Delegate prefix keeps a verifier sub-run's id distinct from the
        # narrator's for the same round index.
        scope = f"{self._active_delegate_id}-" if self._active_delegate_id else ""
        call_id = f"{scope}{POSITION_JUDGE_CALL_NAME}-{round_index}"
        await config.emit(Event(
            kind=EVT_AI_TOOL_CALL,
            game_id=config.game_id,
            payload={
                "round": round_index,
                "name": POSITION_JUDGE_CALL_NAME,
                "input": {"labels": labels},
                "tool_use_id": call_id,
            },
        ))
        other = await judge_other_position(config.provider, pc.board, prose, items)
        await config.emit(Event(
            kind=EVT_AI_TOOL_CALL_COMPLETE,
            game_id=config.game_id,
            payload={
                "round": round_index,
                "name": POSITION_JUDGE_CALL_NAME,
                "tool_use_id": call_id,
                "output": _judge_summary(labels, other),
            },
        ))
        return pc.without_labels(other), other

    async def _emit_position_note(
        self,
        *,
        emit: EmitSink,
        game_id: str | None,
        round_index: int,
        surfaces: list[str],
        hide_prose: bool = False,
    ) -> None:
        """Surface a position-check hit to the UI. `surfaces` are the exact
        prose spans the client strikes in the round's folded prose;
        `hide_prose` (a tool leak) hides that prose from the reader instead."""
        log.info(
            "position check round %d: surfaces=%s hide_prose=%s",
            round_index, surfaces, hide_prose,
        )
        payload: dict = {"round": round_index, "surfaces": surfaces}
        if hide_prose:
            payload["hide_prose"] = True
        await emit(Event(kind=EVT_AI_POSITION_NOTE, game_id=game_id, payload=payload))

    async def _emit_opening_links(
        self,
        *,
        emit: EmitSink,
        game_id: str | None,
        round_index: int,
        chunks: list[ProviderChunk],
    ) -> None:
        """Link the turn's openings where a clean round's prose names them:
        each item is the exact prose `surface` plus the opening's `uci` line
        from the start position, which the client plays on double-click. A
        null `uci` marks a span to leave plain: a name that is not ours to
        link but contains a linked surface."""
        prose = "".join(c.text for c in chunks if c.kind == "text" and c.text)
        book = self._book_provider() if self._book_provider is not None else None
        # One item per surface: the client wraps every occurrence of it.
        names = dict(find_opening_names(prose, self._turn_openings.values(), book))
        linked = [surface for surface, opening in names.items() if opening is not None]
        if not linked:
            return
        items = [
            {"surface": surface, "uci": list(opening.moves) if opening else None}
            for surface, opening in names.items()
            if opening is not None or any(s in surface for s in linked)
        ]
        await emit(Event(
            kind=EVT_AI_OPENING_LINKS, game_id=game_id,
            payload={"round": round_index, "items": items},
        ))

    @staticmethod
    def _position_check_message(pc: _PositionCheck, rephrase: Sequence[str] = ()) -> str:
        """Fact-anchored correction with separate asks per error type. Illegal
        moves/lines get the "..."/move-number outs (they may be another side or
        ply); false piece claims state the square's real content and ask only
        for a restate. `rephrase` labels (judged to mean another position) are
        asked to name that position."""
        clauses: list[str] = []
        # Dedup: a move named both in a broken line and standalone in the prose
        # would otherwise repeat its fact. Order-preserving via dict.fromkeys.
        move_facts = [
            _ILLEGAL_MOVE_FACT.format(move=move)
            for move in dict.fromkeys(pc.move_labels + pc.line_labels)
        ]
        if move_facts:
            clauses.append(_POSITION_CHECK_MOVE_CLAUSE.format(facts="; ".join(move_facts)))
        # Square claims and fact claims are all plain board truth -- one
        # "restate" clause, facts joined. Fact correctives are precomputed
        # (see their recognizers).
        claim_facts = (
            [describe_square(square, pc.board) for _surface, _label, square in pc.claim_triples]
            + [fact for _surface, _label, fact in pc.fact_triples]
        )
        if claim_facts:
            clauses.append(_POSITION_CHECK_CLAIM_CLAUSE.format(facts="; ".join(claim_facts)))
        if pc.tool_mentions:
            clauses.append(_POSITION_CHECK_TOOL_CLAUSE.format(mentions=_quote_join(pc.tool_mentions)))
        if pc.tool_leaks:
            clauses.append(_POSITION_CHECK_LEAK_CLAUSE.format(leaks=_quote_join(pc.leak_surfaces)))
        if rephrase:
            clauses.append(_POSITION_CHECK_REPHRASE_CLAUSE.format(items=_quote_join(rephrase)))
        return " ".join([_POSITION_CHECK_LEAD, *clauses])

    @staticmethod
    def _needs_nudge(
        config: _LoopConfig,
        nudge_sent: bool,
        recommended_uci: str | None,
        aim_tested: bool,
        recommend_attempts: int,
        attempts_at_last_nudge: int,
    ) -> bool:
        """Completeness nudge decision. Narrator re-nudges toward an
        accepted recommend_move on every clean exit until one lands,
        stopping only when a prior nudge drew no new attempt (the model is
        ignoring it -- round_cap is the remaining backstop). Verifier nudge
        stays one-shot: test a reply before concluding."""
        if config.completeness_nudge is None:
            return False
        if config.track_recommend:
            if recommended_uci is not None:
                return False
            # First nudge always allowed; re-nudge only if the last one
            # produced a fresh attempt (else we'd loop on a stuck model).
            if not nudge_sent:
                return True
            return recommend_attempts > attempts_at_last_nudge
        return not nudge_sent and not aim_tested

    def note_openings(self, openings: Iterable[Opening]) -> None:
        """Record openings a tool put in front of the narrator this turn
        (related_openings' `on_shown`), so prose naming them is linked."""
        for opening in openings:
            self._turn_openings.setdefault(opening.name, opening)

    def turn_book_move(self) -> str | None:
        """The in-flight turn's book move (UCI), for recommend_move's
        book_move_provider; None between turns or off book."""
        return self._turn_book_move

    def _grant_spent(self) -> bool:
        """recommend_move falls back: the turn's idea grant is spent."""
        record = self._play_out_record
        return record is not None and record.grant_spent

    def turn_code_mode(self) -> bool:
        """Code mode for the turn's provider (the default one between
        turns): on unless SV_AI_CODE or the provider turns it off."""
        provider = self._active_provider or self._provider
        return self._code_mode and getattr(provider, "code_mode", True)

    def turn_fallback(self) -> bool:
        """True once the in-flight turn fell back, for recommend_move's
        fallback_provider; False between turns."""
        return self._turn_fallback

    def active_aim(self) -> AimTest | None:
        """The in-flight delegate's move and aim, for test_aim's
        aim_provider; None outside a delegate."""
        return self._active_aim

    async def _recommendation_payload(
        self,
        uci: str,
        depth: int | None,
        book_move_uci: str | None,
        book_alternatives: tuple[str, ...],
    ) -> dict | None:
        """The `ai_recommendation` payload for the turn's accepted pick. The
        book move ships as is -- recommend_move already checked it -- with
        its siblings for the board (arrows for siblings of a pick the model
        rejected would mislead); any other pick goes through the verifier."""
        move = chess.Move.from_uci(uci)
        board = self._board_provider() if self._board_provider else None
        if uci != book_move_uci:
            payload = await self._recommend_verifier(move, depth, self._cancel_token)
        elif board is None or move not in board.legal_moves:
            return None
        else:
            payload = {"uci": uci, "san": board.san(move)}
            if book_alternatives:
                payload["alternatives"] = list(book_alternatives)
        # The position the pick belongs to. The client's arrow re-apply
        # guard keys on it -- its own board fen is unsynced mid-replay.
        if payload is not None and board is not None:
            payload[FEN_KEY] = board.fen()
        return payload

    def _split_registry(
        self, registry: ToolRegistry, example: str,
    ) -> tuple[ToolRegistry, ToolRegistry | None, str]:
        """The tools of `registry` the model calls directly and, in code
        mode, all of them for its scripts' calls plus the prompt text on
        those (with the `example` script)."""
        if not self.turn_code_mode():
            return registry, None, ""
        specs = registry.script_specs()
        direct = registry.without({s.name for s in specs})
        direct.register(SCRIPT_TOOL_SPEC, unreachable)
        return direct, registry, script_api(specs, example)

    def delegate_runner(self) -> VerifierRunner:
        """The verifier sub-run callable to hand `make_delegate_tool`.
        Public seam so wiring (app.py) doesn't reach into a private
        method to build the narrator's `delegate` tool."""
        return self._run_verifier

    async def _run_verifier(
        self, question: str, move: chess.Move, aim: str,
    ) -> VerifierResult:
        """Run one verifier sub-run for the narrator's `delegate` call on
        `move` (parsed against the live board) and its `aim`, which the
        sub-run's test_aim reads through active_aim().

        Forwards only its tool-call events to the UI (via `_verifier_emit`,
        nested under the delegate row) and suppresses its prose/thinking;
        the verdict is returned, not streamed. Uses the verifier registry
        (engine tools, no `delegate` -- one level deep, no recursion) and
        the verifier prompt. Returns the verdict prose (empty when none
        survived the gates) and whether the round cap cut the run short.

        Runs inline within the narrator's turn, sharing its cancel token
        (self._cancel_token); no lock re-entry. Opens its own transcript
        turn for traceability.
        """
        if self._verifier_registry is None:
            return VerifierResult("")
        provider = self._active_provider or self._provider
        # Ground the verifier in the same position the narrator sees;
        # without it the model has no FEN/side-to-move and can't form a
        # tool call, so it begs for the position instead of verifying.
        registry, script_registry, api = self._split_registry(
            self._verifier_registry, VERIFIER_EXAMPLE,
        )
        system_prompt = registry.render(
            assemble_system_prompt(
                _VERIFIER_MODE, tools=registry.specs(), tools_api=api,
                prompt_rules=provider.prompt_rules, position_data=self._turn_context,
                prompt_swaps=provider.prompt_swaps,
            )
        )
        tool_schemas = registry.schemas() or None
        user_content = f"{_VERIFIER_QUESTION_LABEL} {question}"
        messages: list[Message] = [{"role": "user", "content": user_content}]
        async with open_transcript() as transcript:
            await transcript.turn_start({
                "mode": _VERIFIER_MODE,
                "game_id": None,
                "provider": type(provider).__name__,
                "tools": [t.get("name") for t in tool_schemas] if tool_schemas else [],
                "delegated_question": question,
            })
            await transcript.system_prompt(system_prompt)
            await transcript.user_message(user_content)
            config = _LoopConfig(
                mode=_VERIFIER_MODE,
                registry=registry,
                script_registry=script_registry,
                system_prompt=system_prompt,
                tool_schemas=tool_schemas,
                max_rounds=self._verifier_max_rounds,
                emit=self._verifier_emit,
                game_id=self._turn_game_id,
                provider=provider,
                transcript=transcript,
                completeness_nudge=_VERIFIER_SEARCH_NUDGE,
                track_recommend=False,
                # Engine does the reasoning; model thinking only adds
                # latency (x fan-out) and risks Ollama <think> in verdicts.
                thinking_override=False,
                force_first_round_tool=True,
                require_verdict=True,
                require_aim_test=True,
            )
            # done_payload feeds the transcript turn_end only -- a verifier
            # sub-run emits no user-facing done event (it's internal).
            done_payload: dict = {"done": True}
            self._active_aim = AimTest(move, aim)
            try:
                result = await self._run_loop(messages, config)
                if result.round_cap_hit:
                    done_payload["round_cap"] = True
                    # Flag the turn so the done event shows the gear note for
                    # the verifier-rounds setting. final_text is "" on a cap
                    # (delegate maps that to no_verdict); warn for diagnosis.
                    self._verifier_round_cap_hit = True
                    log.warning(
                        "verifier sub-run hit round cap (%d) without a verdict; question=%r",
                        self._verifier_max_rounds, question,
                    )
                tests = result.aim_tests
                return VerifierResult(
                    result.final_text, result.round_cap_hit,
                    lines=tuple(t[LINE_KEY] for t in tests),
                    refutations=tuple(t[LINE_KEY] for t in tests if t.get(REFUTED_KEY)),
                )
            except Exception as exc:
                done_payload.update(_error_fields(exc))
                raise
            finally:
                self._active_aim = None
                await transcript.turn_end(done_payload)

    async def _add_usage(self, usage: ProviderUsage) -> None:
        """Fold one round's usage into the turn totals and publish the
        cumulative ai_usage event. Called from narrator and verifier
        loops alike -- delegate fan-out is real cost, so it counts toward
        the same turn. Emits via `_emit` directly (not the loop's sink):
        the event is turn-scoped, and the verifier's filtering sink
        would drop it."""
        totals = self._turn_usage
        if totals is None:
            totals = self._turn_usage = {key: 0 for key in _USAGE_TOTAL_KEYS}
        for key in _USAGE_TOTAL_KEYS:
            totals[key] += getattr(usage, key)
        payload = dict(totals)
        # Carried so the client can apply provider-specific billing
        # weights (eff-in). Empty for test doubles -> key omitted.
        name = self._provider_wire_name()
        if name:
            payload["provider"] = name
        await self._emit(
            Event(
                kind=EVT_AI_USAGE,
                game_id=self._turn_game_id,
                payload=payload,
            )
        )

    def _provider_wire_name(self) -> str:
        provider = self._active_provider
        return provider.provider_name if provider is not None else ""

    async def _verifier_emit(self, event: Event) -> None:
        """Emit sink for verifier sub-runs. Forwards engine-search tool
        events (so the user sees progress under the originating "Verifying
        line" row) and drops the verifier's prose/thinking. Each forwarded
        event is stamped with the active delegate's tool_use_id (for
        client-side nesting) and the turn's game_id (for session muxing)."""
        if event.kind not in _VERIFIER_FORWARDED_KINDS:
            return
        # Safe to mutate in place: _run_loop builds a fresh Event per emit.
        _nest_under(event, self._active_delegate_id)
        if event.game_id is None:
            event.game_id = self._turn_game_id
        await self._emit(event)

    async def _emit(self, event: Event) -> None:
        self._seq += 1
        event.payload["seq"] = self._seq
        # Shallow-copy the payload so a downstream subscriber that
        # mutates what it receives can't retroactively change replay.
        self._replay_buffer.append({
            ENVELOPE_KIND: event.kind,
            ENVELOPE_PAYLOAD: dict(event.payload),
            ENVELOPE_GAME_ID: event.game_id,
        })
        await self._bus.publish(event)

    def replay(self) -> list[dict]:
        return list(self._replay_buffer)

    def turn_elapsed_ms(self) -> int | None:
        """Milliseconds since the current turn's run() began; None outside one."""
        return self._turn_clock.elapsed_ms()

    def turn_running(self) -> bool:
        """True while a turn is in flight, events emitted or not -- from the
        moment run() starts, before it holds the lock."""
        if any(not task.done() for task in self._starting):
            return True
        return self._task is not None and not self._task.done()

    @asynccontextmanager
    async def _turn_lock(self, game_id: str | None) -> AsyncIterator[None]:
        """`_lock` for one turn; while waiting for it, the turn counts as
        running (turn_running). Cancelled while waiting, with no other turn
        live to end with its own done event, it emits one: a client that
        saw it running must not keep spinning."""
        me = asyncio.current_task()
        self._starting.add(me)
        acquired = False
        try:
            async with self._lock:
                acquired = True
                self._starting.discard(me)
                yield
        except asyncio.CancelledError:
            self._starting.discard(me)
            if not acquired and not self.turn_running():
                await self._emit(Event(
                    kind=EVT_AI_INFO, game_id=game_id,
                    payload={"done": True, "cancelled": True},
                ))
            raise
        finally:
            self._starting.discard(me)

    def clear_replay(self) -> None:
        # Rebind (not .clear()) so an in-flight replay() iteration on
        # the old list stays consistent.
        self._replay_buffer = []

    def clear_failed_replay(self) -> None:
        # A client showed the failed turn's error. Only a failed turn ends on
        # an error, so a late ack can't wipe a newer turn's buffer.
        if self._replay_buffer and self._replay_buffer[-1][ENVELOPE_PAYLOAD].get(ERROR_KEY):
            self.clear_replay()

    def seed_replay(self, events: list[dict]) -> None:
        # Test-support: prime the buffer so a page load rehydrates the panel
        # exactly as a client reconnecting post-turn would. Normalizes to the
        # same envelope shape _emit() produces.
        for ev in events:
            self._replay_buffer.append({
                ENVELOPE_KIND: ev[ENVELOPE_KIND],
                ENVELOPE_PAYLOAD: dict(ev.get(ENVELOPE_PAYLOAD) or {}),
                ENVELOPE_GAME_ID: ev.get(ENVELOPE_GAME_ID),
            })

    def _inject_card_once(
        self, tool_name: str, injected: set[str], *, registry: ToolRegistry,
    ) -> str | None:
        """Return the tool's card on first call this turn, else None.
        Unknown tool names yield None (no card to inject). Mutates
        `injected` to record the first-use moment."""
        if tool_name in injected:
            return None
        try:
            spec = registry.spec(tool_name)
        except UnknownToolError:
            return None
        injected.add(tool_name)
        return spec.card

    async def _run_script(
        self, config: _LoopConfig, st: _LoopState, rnd: _Round, call: ProviderChunk,
    ) -> dict:
        """run_script: every call the script makes runs through
        _run_round_call like one of the model's own, its events nested under
        the script's row. Exempt from one step per idea per round: the
        script reads each reply before its next move. One delegate per
        script: each is an AI run of its own."""
        script_id = call.tool_use_id
        registry = config.script_registry

        async def nested_emit(event: Event) -> None:
            _nest_under(event, script_id)
            await config.emit(event)

        inner_config = replace(config, registry=registry, script_registry=None, emit=nested_emit)
        ids = itertools.count(1)
        delegated = False

        async def call_tool(name: str, args: dict) -> dict:
            nonlocal delegated
            if name == _DELEGATE_TOOL_NAME:
                if delegated:
                    return tool_error(_ONE_RED_TEAM_ERROR, _ONE_RED_TEAM_DETAIL)
                delegated = True
            chunk = ProviderChunk(
                kind="tool_use", tool_use_id=f"{script_id}.{next(ids)}",
                tool_name=name, tool_input=args,
            )
            await config.transcript.chunk(rnd.index, chunk)
            return await self._run_round_call(inner_config, st, rnd, chunk, set())

        tools = frozenset(s.name for s in registry.script_specs())
        return await execute_script(call.tool_input.get(CODE_KEY), call_tool, tools)

    def _dedup_key(self, call: ProviderChunk) -> tuple | None:
        """Compute the dedup cache key for a tool call, or None when
        the call can't be normalized (no normalizer / malformed args /
        no live board)."""
        normalizer = _NORMALIZERS.get(call.tool_name)
        if normalizer is None:
            return None
        board = self._board_provider() if self._board_provider else None
        norm = normalizer(call.tool_input, board)
        if norm is None:
            return None
        if call.tool_name == RECOMMEND_MOVE_TOOL_NAME:
            # Fallback or a spent idea grant changes the ruling: a retry
            # under it is a new call.
            return (call.tool_name, norm, self._turn_fallback, self._grant_spent())
        return (call.tool_name, norm)

    async def _dispatch_tool(
        self, call: ProviderChunk, *, registry: ToolRegistry,
        script_registry: ToolRegistry | None = None,
    ) -> dict:
        """Look up + invoke a tool. Unparseable arguments, unknown name, or
        tool-raised exceptions produce structured error results instead of
        breaking the loop -- the model reads the error and recovers (or
        gives up gracefully)."""
        if call.tool_input_error is not None:
            # The provider couldn't parse this call's arguments (e.g. two
            # concatenated JSON objects). Don't invoke the tool with empty
            # input; hand the model the failure so it re-emits one clean call.
            return {
                **tool_error(MALFORMED_TOOL_ARGUMENTS_ERROR, call.tool_input_error),
                TOOL_NAME_KEY: call.tool_name,
            }
        try:
            fn = registry.get(call.tool_name)
        except UnknownToolError:
            # code mode: a script's function called directly
            detail = (
                SCRIPT_ONLY_DETAIL.format(name=call.tool_name)
                if script_registry is not None and call.tool_name in script_registry.names()
                else None
            )
            return {**tool_error(UNKNOWN_TOOL_ERROR, detail), TOOL_NAME_KEY: call.tool_name}
        try:
            return await fn(call.tool_input, cancel_token=self._cancel_token)
        except (asyncio.CancelledError, ContextFull):
            # Propagate cancellation; the outer except in run() emits
            # the terminal done/cancelled event. A full context ends the
            # turn too (see ContextFull).
            raise
        except Exception as exc:
            # Returned to the model as a structured error it recovers from
            # (e.g. a provider 429 on a verifier sub-run), so the stack
            # trace is noise -- log the message only.
            log.error("tool %s raised: %s", call.tool_name, exc)
            return {**tool_error(TOOL_FAILED_ERROR, str(exc)), TOOL_NAME_KEY: call.tool_name}

    def answer_now(self) -> bool:
        """Stops the running final check and ships its best line so far,
        marked unfinished; False when there is none to stop yet."""
        return self._search_cache is not None and self._search_cache.answer_now()

    async def cancel(self) -> None:
        """Cancel the running turn (if any), and any turn still waiting for
        it to let go of the lock. Hard-stop per spec: drops the agent loop,
        surfaces partial prose as-is. Idempotent."""
        token = self._cancel_token
        if token is not None:
            token.cancel()
        me = asyncio.current_task()
        tasks = [t for t in (*self._starting, self._task) if t is not None and t is not me]
        tasks = [t for t in tasks if not t.done()]
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await asyncio.shield(task)
            except (asyncio.CancelledError, Exception):
                pass
