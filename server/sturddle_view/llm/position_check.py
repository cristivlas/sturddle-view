"""Lightweight prose check against the single current board.

Pure functions over (text, board) -> list[str]. A claim is flagged when
it does not match the board at the cursor. Unlike the removed multi-board
validator, there is no history walk and no examined-position carve-out:
the coordinator surfaces a flag as a clarifying question ("do you mean a
past or hypothetical position?"), not a rewrite demand, so a legitimate
reference to another position is the model's to explain rather than ours
to prove.
"""
from __future__ import annotations

import functools
import re
from typing import Callable, Iterable

import chess

from ..chess.san_patterns import (
    SAN_CASTLE,
    SAN_MOVE,
    SAN_MOVE_NUMBER,
    SAN_PAWN_CAPTURE,
    SAN_PAWN_PUSH,
    SAN_PIECE_MOVE,
)
from ..play.tactics import Fork, Pin, all_forks, all_pins, piece_label


_SAN_GLYPHS = r"[!?]{0,2}"


# SAN-like token recognizer. Bare pawn pushes (e4) are NOT matched: prose
# names squares constantly with no marker to tell description from move.
# A leading "..." marks a Black move per SAN convention ("...Nd3"). When the
# "..." is glued to a preceding word ("develops...Nf3") it is ambiguous --
# trailing punctuation or the marker -- and we deliberately read it as the
# marker (validate from Black). Not a bug: do not "fix" the boundary.
# An optional leading move number ("17.", "17...") is captured so a move
# citing another ply (past or hypothetical line) can be left alone. The dot
# run is its own group: "..." (after a number or standalone) marks Black.
_SAN_TOKEN_RE = re.compile(
    rf"(?:(?P<num>\d+)(?P<dots>\.{{0,3}})\s*)?(?P<prefix>\.\.\.)?\b"
    rf"(?P<token>(?:{SAN_CASTLE}|{SAN_PIECE_MOVE}|{SAN_PAWN_CAPTURE}){_SAN_GLYPHS})"
)


def _marks_black(match: re.Match) -> bool:
    """Black-move marker: a standalone "..." prefix, or a numbered move whose
    dot run is "..." ("16...Nd3" is Black's 16th)."""
    return match.group("prefix") == "..." or match.group("dots") == "..."


def _cites_other_ply(match: re.Match, board: chess.Board) -> bool:
    """True iff a numbered token cites a non-live ply (past/hypothetical), so we
    skip it. Live = number is the current fullmove AND the move's color is to
    move; '19.Ke2' once it is Black's turn is already played, not live."""
    num = match.group("num")
    if num is None:
        return False
    move_color = chess.BLACK if _marks_black(match) else chess.WHITE
    return not (int(num) == board.fullmove_number and move_color == board.turn)


def _matches_played(num: int, is_black: bool, bare: str, board: chess.Board) -> bool:
    """True iff prose move `bare` is the move actually played at that ply --
    parsed in its pre-move position and compared by from/to, so a correct
    history reference (even one illegal now) is left alone."""
    ply = 2 * (num - 1) + (1 if is_black else 0)
    if ply < 0 or ply >= len(board.move_stack):
        return False
    played = board.move_stack[ply]
    before = board.copy()
    while len(before.move_stack) > ply:
        before.pop()
    try:
        return before.parse_san(bare) == played
    except (chess.IllegalMoveError, chess.InvalidMoveError, chess.AmbiguousMoveError):
        return False


_MOVE_NUMBER_RE = re.compile(r"\b(\d+)\.")


def truncate_at_future_line(text: str, board: chess.Board) -> str:
    """Prose up to the first move number past the current fullmove. Beyond that
    the model has entered a hypothetical line ('20.Nf3 ...' at move 19), so we
    stop validating the rest -- everything after is analysis, not the board."""
    for m in _MOVE_NUMBER_RE.finditer(text):
        if int(m.group(1)) > board.fullmove_number:
            return text[: m.start()]
    return text


def _pov_for(match: re.Match, board: chess.Board) -> chess.Color:
    """Side a SAN is validated from: Black when the token is marked Black (a
    leading "..." or "16..."), else the side to move."""
    return chess.BLACK if _marks_black(match) else board.turn


def _board_for_pov(board: chess.Board, color: chess.Color) -> chess.Board | None:
    """A copy of `board` with `color` to move. None when flipping the turn
    would be illegal (the side to move is in check, so the other side can't
    be on move). The same-color case returns the board unflipped."""
    if board.turn == color:
        return board
    if board.is_check():
        return None
    probe = board.copy(stack=False)
    probe.turn = color
    return probe


def _uci_key(move: chess.Move) -> str:
    """A move's from+to squares ('g2b3'), dropping any promotion suffix -- the
    destination's reachability is what dedup turns on, so 'e8=Q' and 'e8=R'
    share a key. The cross-recognizer dedup token for a concrete move."""
    return chess.square_name(move.from_square) + chess.square_name(move.to_square)


def _first_seen(seen: set[str], keys: list[str]) -> bool:
    """True if none of `keys` were in `seen` (this flag is new); records them.
    False if any key was already flagged by an earlier recognizer -- skip it."""
    if seen.intersection(keys):
        return False
    seen.update(keys)
    return True


_GLYPH_RE = re.compile(r"[!?]{1,2}$")


def _strip_annotation_glyphs(token: str) -> str:
    return _GLYPH_RE.sub("", token)


_SAN_LABEL_RE = re.compile(r"^([KQRBN])[a-h]?[1-8]?([a-h][1-8])$")
# SAN piece letter -> piece type, for the [KQRBN] the label regex allows.
_PIECE_LETTER_TO_TYPE = {
    "K": chess.KING, "Q": chess.QUEEN, "R": chess.ROOK,
    "B": chess.BISHOP, "N": chess.KNIGHT,
}


def _is_san_label(bare: str, board: chess.Board) -> bool:
    """True when `bare` is a 'piece(+disambiguator)+square' SAN-shape naming a
    piece of that type already on that square -- 'Qd1', the disambiguated
    'Ngf3', or the opponent's 'Nc3' ('pressuring the Nc3'). Labels in prose,
    not moves. Color is irrelevant: the square is occupied, so no quiet move
    lands there (a capture is written 'Nxc3'). Trailing two chars are the
    square."""
    m = _SAN_LABEL_RE.match(bare)
    if m is None:
        return False
    square = chess.parse_square(m.group(2))
    piece = board.piece_at(square)
    if piece is None:
        return False
    return piece.piece_type == _PIECE_LETTER_TO_TYPE[m.group(1)]


def _is_phantom_capture(bare: str, move: chess.Move, board: chess.Board) -> bool:
    """True when `bare` writes a capture (`x`) but `move` takes nothing.
    python-chess parses 'Bxe4' onto an empty e4 as a quiet move, masking a
    false capture claim; both the parse and the legality check reject it."""
    return "x" in bare and not board.is_capture(move)


def _parse_san_real(board: chess.Board, bare: str) -> chess.Move | None:
    """parse_san, but reject a phantom capture (see `_is_phantom_capture`)."""
    try:
        move = board.parse_san(bare)
    except (chess.IllegalMoveError, chess.InvalidMoveError, chess.AmbiguousMoveError):
        return None
    return None if _is_phantom_capture(bare, move, board) else move


def _token_is_illegal(bare: str, board: chess.Board) -> bool:
    try:
        move = board.parse_san(bare)
    except chess.IllegalMoveError:
        return not _is_san_label(bare, board)
    except (chess.InvalidMoveError, chess.AmbiguousMoveError):
        return False
    # Parsed cleanly -- illegal only if it claims a capture but takes nothing.
    return _is_phantom_capture(bare, move, board)


def _san_uci_or_label(bare: str, board: chess.Board) -> str:
    """Dedup key for a SAN token: its from+to uci when it parses to a move
    (even an illegal one), else the bare token -- so an unparseable SAN still
    has a stable key for cross-recognizer dedup."""
    try:
        return _uci_key(board.parse_san(bare))
    except (chess.IllegalMoveError, chess.InvalidMoveError, chess.AmbiguousMoveError):
        # SAN case is meaningful (piece letter); keep it so 'Be5' != 'be5'.
        return bare


def _in_spans(pos: int, spans: list[tuple[int, int]]) -> bool:
    """True if `pos` falls within any (start, end) span -- used to skip a token
    that sits inside a continuation run already validated as a whole."""
    return any(start <= pos < end for start, end in spans)


def iter_illegal_moves(
    text: str,
    board: chess.Board,
    seen: set[str] | None = None,
    skip_spans: list[tuple[int, int]] | None = None,
):
    """Yield (surface, label) for each illegal SAN token. `surface` is the
    exact prose span (with "..." and glyphs) to strike; `label` the bare token.
    A leading "..." validates from Black's POV ("...Nd3"), else side to move.
    Legal moves, square-labels ('Qd1'), and phantom-capture-free parses pass.
    `seen` is the shared cross-recognizer dedup set (uci or label keys).
    `skip_spans` are char ranges of validated continuation runs whose moves
    must not be re-checked in isolation."""
    if seen is None:
        seen = set()
    for match in _SAN_TOKEN_RE.finditer(text):
        token = match.group("token")
        bare = _strip_annotation_glyphs(token)
        num = match.group("num")
        if skip_spans and _in_spans(match.start("token"), skip_spans):
            continue
        # Free pass: a numbered move that matches what was actually played at
        # that ply is a correct history reference -- skip it.
        if num and _matches_played(int(num), _marks_black(match), bare, board):
            continue
        if _cites_other_ply(match, board):
            continue
        pov_board = _board_for_pov(board, _pov_for(match, board))
        if pov_board is None:
            continue
        if _parse_san_real(pov_board, bare) is not None:
            continue
        if _is_san_label(bare, pov_board):
            continue
        if _token_is_illegal(bare, pov_board):
            if _first_seen(seen, [_san_uci_or_label(bare, pov_board)]):
                yield match.group(0), bare


def find_illegal_moves(text: str, board: chess.Board) -> list[str]:
    """Bare illegal-move labels (see iter_illegal_moves for the surface form)."""
    return [label for _surface, label in iter_illegal_moves(text, board)]


# Pawn pushes carrying a move marker (number or "..."): "8. c5", "...e5".
# Bare pushes stay excluded (square-name ambiguity, see _SAN_TOKEN_RE), but
# the marker settles it -- nobody writes "the knight on 8. c5". Same group
# names as _SAN_TOKEN_RE so the shared match guards apply unchanged.
_MARKED_PAWN_PUSH_RE = re.compile(
    rf"(?:(?P<num>\d+)(?P<dots>\.{{1,3}})\s*|(?P<prefix>\.\.\.))"
    rf"(?P<token>{SAN_PAWN_PUSH}{_SAN_GLYPHS})\b"
)

# Raw UCI in prose ("c4c5", "8.b1d2"): a glued square pair is unambiguous,
# so no marker is required (marker optional for the ply-citation guard).
# Models are told to write SAN but drift into UCI; the check must still see
# the move. Same group names as _SAN_TOKEN_RE for the shared guards.
_UCI_TOKEN_RE = re.compile(
    r"(?:(?P<num>\d+)(?P<dots>\.{1,3})\s*|(?P<prefix>\.\.\.))?\b"
    r"(?P<token>[a-h][1-8][a-h][1-8][qrbn]?)\b"
)


def _parse_stm_token(bare: str, board: chess.Board) -> chess.Move | None:
    """A prose move token as a legal STM move: UCI first (square-pair shape
    can't be SAN), then SAN with the label/phantom-capture guards."""
    try:
        move = chess.Move.from_uci(bare)
        return move if move in board.legal_moves else None
    except chess.InvalidMoveError:
        pass
    if _is_san_label(bare, board):
        return None
    return _parse_san_real(board, bare)


def iter_stm_moves(text: str, board: chess.Board):
    """Yield (surface, bare, move) for each move token that is legal for the
    side to move. The mirror of iter_illegal_moves: same skip rules
    ("..."-marked Black moves, other-ply citations, square labels like
    'Qd1'), keeping only what parses cleanly from the live POV. Marked pawn
    pushes ("8. c5") and raw UCI ("c4c5") count; bare SAN pushes stay
    square-name-ambiguous."""
    for regex in (_SAN_TOKEN_RE, _MARKED_PAWN_PUSH_RE, _UCI_TOKEN_RE):
        for match in regex.finditer(text):
            bare = _strip_annotation_glyphs(match.group("token"))
            # Unmarked tokens validate from the side to move (as _pov_for);
            # only an explicit Black marker on a White turn is another side's.
            if _marks_black(match) and board.turn == chess.WHITE:
                continue
            if _cites_other_ply(match, board):
                continue
            move = _parse_stm_token(bare, board)
            if move is not None:
                yield match.group(0), bare, move


# A bare pawn push ("e4") reads as a square in prose, so the bare-token
# recognizer skips it; the word "move" disambiguates it as a move to check.
# Pawn captures ("dxc4") are unambiguous and already matched there -- pushes
# only here.
_MOVE_WORD_PAWN_RE = re.compile(
    rf"\bmove\s+(?P<token>{SAN_PAWN_PUSH}{_SAN_GLYPHS})",
)


def iter_illegal_pawn_moves(text: str, board: chess.Board, seen: set[str] | None = None):
    """Yield (surface, label) for an illegal pawn push named as 'move e5'. The
    'move' marker tells a push from a square reference; validated from the side
    to move (a pawn push carries no color marker). `seen` is the shared dedup
    set (uci or label keys)."""
    if seen is None:
        seen = set()
    for m in _MOVE_WORD_PAWN_RE.finditer(text):
        bare = _strip_annotation_glyphs(m.group("token"))
        if _parse_san_real(board, bare) is None:
            if _first_seen(seen, [_san_uci_or_label(bare, board)]):
                yield m.group(0), bare


def find_illegal_pawn_moves(text: str, board: chess.Board) -> list[str]:
    """Bare illegal pawn-move labels (see iter_illegal_pawn_moves)."""
    return [label for _surface, label in iter_illegal_pawn_moves(text, board)]


# A single move inside a continuation. Adds bare pawn pushes (e4): inside a
# whitespace-delimited run a push reads as a move, not a square reference.
_CONT_MOVE = rf"{SAN_MOVE}{_SAN_GLYPHS}"
# Per-move move-number prefix: "1.", "12.", "3...". Captured so a white-only
# shorthand ("1.e4 2.Nf3", skipping Black) can be told from a true sequence.
_MOVE_NUM = rf"({SAN_MOVE_NUMBER}\s*)?"
# Two or more moves separated only by whitespace and optional move numbers.
# A prose word between moves breaks the run, so only genuine lines (not
# "Nf3 is strong, and Bb5 too") are captured.
_CONTINUATION_RE = re.compile(
    rf"\b{_MOVE_NUM}(?:{_CONT_MOVE})(?:\s+{_MOVE_NUM}(?:{_CONT_MOVE}))+"
)
_CONT_PAIR_RE = re.compile(rf"{_MOVE_NUM}({_CONT_MOVE})")
# A run is a real line (not prose listing squares) only with a move number,
# piece letter, castle, capture, or promotion somewhere in it.
_LINE_PROOF_RE = re.compile(r"\d+\.|[KQRBN]|O-O|[a-h]x|=[QRBN]")


def _is_white_only_shorthand(pairs) -> bool:
    """True iff the run is white-only numbered shorthand ("1.e4 2.Nf3") that
    skips Black's replies -- every move numbered and none marked Black ("...").
    A "2...Nc6 3.Bxc6" pair carries a Black marker, so it alternates and is a
    real replayable line, not shorthand."""
    return (
        len(pairs) >= 2
        and all(num for num, _move in pairs)
        and not any("..." in num for num, _move in pairs)
    )


def _move_legal(san: str, board: chess.Board) -> bool:
    try:
        board.parse_san(san)
    except (chess.IllegalMoveError, chess.InvalidMoveError, chess.AmbiguousMoveError):
        return False
    return True


def _line_check_owns_run(moves, anchor: chess.Board) -> bool:
    """True iff the line check takes responsibility for this run: its first move
    is legal at the anchor. Such a run is either cleared (replays whole) or
    flagged at its breaking move. A run whose first move is already illegal is
    left to the per-token recognizer instead, so the shared guard lives here."""
    return _move_legal(moves[0], anchor)


def _first_broken_move(moves, board: chess.Board) -> int | None:
    """Index of the first move that won't play in order from a copy of `board`,
    or None if the whole line plays. Moves after the break can't be judged --
    the board never legally reaches that point -- so only this one is the flag."""
    walker = board.copy()
    for i, san in enumerate(moves):
        if not _move_legal(san, walker):
            return i
        walker.push_san(san)
    return None


_LEADING_NUM_RE = re.compile(r"^\s*(\d+)(\.\.\.|\.)")


def _anchor_board(run: str, board: chess.Board) -> chess.Board | None:
    """Position the run is anchored at, from its leading move number N. A "N."
    lead anchors at the start of White's move N, "N..." at Black's. N == the
    current ply needs no popping; an earlier ply pops back to it (when the move
    stack reaches that far); a future ply, or one earlier than the stack's base,
    is unanchorable -> None."""
    m = _LEADING_NUM_RE.match(run)
    if m is None:
        return board
    num = int(m.group(1))
    target_color = chess.BLACK if m.group(2) == "..." else chess.WHITE
    if board.fullmove_number == num and board.turn == target_color:
        return board
    # Pop plies until the board sits at the target ply, measured against the
    # live board so an import FEN's base number is honored. Running out of
    # history means the target predates the stack base -> unanchorable.
    anchor = board.copy()
    while not (anchor.fullmove_number == num and anchor.turn == target_color):
        if not anchor.move_stack:
            return None
        anchor.pop()
    return anchor


def iter_illegal_continuations(text: str, board: chess.Board):
    """Yield (surface, label, span) for the breaking move of each illegal
    continuation run (2+ moves): replayed from its anchor (see `_anchor_board`),
    the first move that won't play is the flag. `surface` is that move's exact
    prose span (with glyphs) to strike; `label` its bare SAN; `span` its (start,
    end) char offsets. Earlier moves in the run are legal, and moves after the
    break can't be judged from a position never legally reached, so neither is
    flagged. White-only shorthand, and unanchorable runs, are left alone.

    A run that replays cleanly yields nothing here, but its span is returned by
    `handled_continuation_spans` so per-token recognizers skip its moves -- e.g.
    Black's "Qxf6" in "24.Nf6+ Qxf6" carries no "..." marker and would
    otherwise read as an illegal White move."""
    for _run, _span, moves, move_spans, anchor in _iter_anchored_runs(text, board):
        if not _line_check_owns_run(moves, anchor):
            continue
        broken = _first_broken_move(moves, anchor)
        if broken is None:
            continue
        surface, m_span = move_spans[broken]
        yield surface, moves[broken], m_span


def _iter_anchored_runs(text: str, board: chess.Board):
    """Yield (run, span, moves, move_spans, anchor_board) for each well-formed,
    anchorable continuation run. `move_spans` is a list parallel to `moves` of
    (surface, (start, end)) for each move token's absolute prose position.
    Shared by the illegal-line check and the handled-span scan so both apply the
    same anchoring and run-shape rules."""
    seen: set[str] = set()
    for match in _CONTINUATION_RE.finditer(text):
        run = match.group(0)
        pairs = _CONT_PAIR_RE.findall(run)
        moves = [_strip_annotation_glyphs(move) for _num, move in pairs]
        if len(moves) < 2 or _is_white_only_shorthand(pairs):
            continue
        key = " ".join(moves)
        if key in seen or not _LINE_PROOF_RE.search(run):
            continue
        seen.add(key)
        anchor = _anchor_board(run, board)
        if anchor is None:
            continue
        move_spans = _run_move_spans(run, match.start())
        yield run, match.span(), moves, move_spans, anchor


def _run_move_spans(run: str, base: int) -> list[tuple[str, tuple[int, int]]]:
    """(surface, (start, end)) for each move token in `run`, offsets absolute in
    the source text (`base` is the run's start). The surface is the move token
    only -- not its move-number prefix -- so a flagged break strikes the move."""
    out: list[tuple[str, tuple[int, int]]] = []
    for m in _CONT_PAIR_RE.finditer(run):
        out.append((m.group(2), (base + m.start(2), base + m.end(2))))
    return out


def handled_continuation_spans(text: str, board: chess.Board) -> list[tuple[int, int]]:
    """(start, end) char spans of continuation runs the line check takes
    responsibility for: the first move is legal at the anchor, so the run is
    either cleared (replays whole) or flagged as a broken line. A later
    move-token recognizer skips any match inside these, so a move in a handled
    line is not re-checked in isolation -- avoiding a wrong-POV false flag on a
    cleared line, or a double strike on a flagged one. A run whose first move is
    already illegal is NOT handled here; its tokens stay visible to per-token.
    Nor is a run at a ply `board` can't reach (see _unanchored_run_spans), but
    its span is returned too: no check here can judge it."""
    return [
        span
        for _run, span, moves, _move_spans, anchor in _iter_anchored_runs(text, board)
        if _line_check_owns_run(moves, anchor)
    ] + _unanchored_run_spans(text, board)


def _unanchored_run_spans(text: str, board: chess.Board) -> list[tuple[int, int]]:
    """Spans of numbered runs whose lead ply `board` can't reach (a later
    move, or one before its history): lines in another position, such as a
    continuation after moves named elsewhere ("27...Rg8 28.gxf6+ Kf8"). Their
    unmarked moves are no claims about `board`, so per-token checks skip them,
    as they already skip a numbered token citing another ply."""
    return [
        match.span()
        for match in _CONTINUATION_RE.finditer(text)
        if _LEADING_NUM_RE.match(match.group(0)) and _anchor_board(match.group(0), board) is None
    ]


def find_illegal_continuations(text: str, board: chess.Board) -> list[str]:
    """Breaking-move SAN of each illegal line (see iter_illegal_continuations)."""
    return [label for _surface, label, _span in iter_illegal_continuations(text, board)]


def projected_boards(text: str, board: chess.Board) -> list[chess.Board]:
    """Boards reachable by the valid SAN moves named in `text`, one 1-ply hop
    each from `board`. Lets a piece-claim about a square a named move reaches
    ("a knight on d3 after ...Nd3") validate against the projected position.
    POV per token: Black on a leading "...", else the side to move.

    By design the claim and the move need not be linked: a claim clears if ANY
    move named anywhere in the prose reaches it. Loose by intent -- the check
    only asks the model to clarify, so we bias toward not flagging.

    Still needed alongside plain reachability: a named opponent move can place
    a piece where the next hop reaches a square unreachable from the current
    board (white to move, "...Nd3" then a claim about d3->f2)."""
    out: list[chess.Board] = []
    seen: set[str] = set()
    for match in _SAN_TOKEN_RE.finditer(text):
        token = match.group("token")
        if token in seen:
            continue
        seen.add(token)
        if _cites_other_ply(match, board):
            continue
        pov_board = _board_for_pov(board, _pov_for(match, board))
        if pov_board is None:
            continue
        move = _parse_san_real(pov_board, _strip_annotation_glyphs(token))
        if move is None:
            continue
        hop = pov_board.copy(stack=False)
        hop.push(move)
        out.append(hop)
    return out


# Piece-on-square claim recognizer. Two phrasings: "<piece> on <square>"
# ("the knight on f1") and "<square> <piece>" ("the b5 pawn"), each with
# optional leading color and article. Case-insensitive words, exact coords.
_PIECE_WORDS = {
    "king":   chess.KING,
    "queen":  chess.QUEEN,
    "rook":   chess.ROOK,
    "bishop": chess.BISHOP,
    "knight": chess.KNIGHT,
    "pawn":   chess.PAWN,
}
_COLOR_WORDS = {"white": chess.WHITE, "black": chess.BLACK}
_COLOR_TO_WORD = {color: word for word, color in _COLOR_WORDS.items()}
_PIECE_ALT = "|".join(_PIECE_WORDS)
# Color cue before a piece: an explicit "white"/"black", or "(your) opponent"
# which names the side NOT to move (the AI plays the side to move). The
# opponent cue may govern the move through a short modal+verb gap ("opponent
# must move the king to g7"), so a few filler words are allowed between it and
# the piece. Each part is optional, as is a leading article.
_OPP_GAP = r"(?:\w+\s+){0,3}"
_COLOR_OPT = (
    rf"(?:(?:your\s+)?(?P<opp>opponent)(?:'s)?\s+(?P<gap>{_OPP_GAP}))?"
    r"(?:(?P<color>white|black)(?:'s)?\s+)?(?:the\s+)?"
)
# Optional capture verb before a claim ("captured the rook on a1"). A captured
# piece is a past event, not a live-board claim, so such matches are skipped.
_CAPTURE_VERB = r"(?P<cap>captured|took|exchanged|traded|sacrificed)\s+"
_CAPTURE_OPT = rf"(?:{_CAPTURE_VERB})?"
_PIECE_ON_SQUARE_RE = re.compile(
    rf"\b{_CAPTURE_OPT}{_COLOR_OPT}(?P<piece>{_PIECE_ALT})\s+on\s+(?P<square>[a-h][1-8])\b",
    re.IGNORECASE,
)
_SQUARE_PIECE_RE = re.compile(
    rf"\b{_CAPTURE_OPT}{_COLOR_OPT}(?P<square>[a-h][1-8])\s+(?P<piece>{_PIECE_ALT})\b",
    re.IGNORECASE,
)
# Optional movement verb between piece and "to" in a "<piece> to <square>"
# move phrase. Closed set so "tied to"/"according to" don't match;
# (?:re)?(?:direct|deploy)\w* covers direct/redirect/redeployment/etc.
_MOVE_VERB = (
    r"(?:goes|moves|moving|jumps|hops|swings|lifts|drops|retreats|"
    r"advances|heads|comes|returns|relocates|travels|slides|"
    r"(?:re)?(?:direct|deploy)\w*)\s+"
)
_PIECE_TO_SQUARE_RE = re.compile(
    rf"\b{_COLOR_OPT}(?P<piece>{_PIECE_ALT})\s+(?:{_MOVE_VERB})?to\s+(?P<square>[a-h][1-8])\b",
    re.IGNORECASE,
)
# A move named by source square: "g2 to b3", "g2 moves to b3", "from g2 to b3".
# Flagged when the source piece cannot legally reach the destination.
_SQUARE_TO_SQUARE_RE = re.compile(
    rf"\b(?:from\s+)?(?P<src>[a-h][1-8])\s+(?:{_MOVE_VERB})?to\s+(?P<dst>[a-h][1-8])\b",
    re.IGNORECASE,
)


def _owns_piece(m: re.Match) -> bool:
    """An opponent cue owns the piece only with nothing but the possessive
    between them ("opponent's knight"); a verb gap names the mover."""
    return bool(m.group("opp")) and not m.group("gap")


def _iter_piece_claims(text: str):
    """Yield (surface, color_word, opponent, piece_word, square_name) per
    claim; `opponent` marks an owning "opponent's" cue. Capture-led claims
    ('captured the rook on a1') are past events and skipped."""
    for regex in (_PIECE_ON_SQUARE_RE, _SQUARE_PIECE_RE):
        for m in regex.finditer(text):
            if m.group("cap"):
                continue
            color = (m.group("color") or "").lower()
            yield (
                m.group(0), color, _owns_piece(m),
                m.group("piece").lower(), m.group("square").lower(),
            )


_TYPE_TO_NAME = {t: n for n, t in _PIECE_WORDS.items()}


def describe_square(square_name: str, board: chess.Board) -> str:
    """Ground truth for a square: 'd5 is empty' or 'd5 has a white knight'.
    Used to anchor the corrective so a weak model can't just restate."""
    square = chess.parse_square(square_name)
    piece = board.piece_at(square)
    if piece is None:
        return f"{square_name} is empty"
    color = _COLOR_TO_WORD[piece.color]
    return f"{square_name} has a {color} {_TYPE_TO_NAME[piece.piece_type]}"


def _claim_holds(
    board: chess.Board, square: int, piece_type: int, color_word: str,
) -> bool:
    """True iff `board` has a piece of `piece_type` (and matching color word,
    if given) on `square`."""
    actual = board.piece_at(square)
    if actual is None or actual.piece_type != piece_type:
        return False
    return not color_word or actual.color == _COLOR_WORDS[color_word]


def _prose_pov(color_word: str, board: chess.Board, opponent: bool = False) -> chess.Color:
    """Side a prose claim/move is validated from: the named color when given,
    else the opponent's side when "opponent" cued it ("your opponent must move
    the king"), else the side to move. The AI plays the side to move, so
    "opponent" is the not-to-move side. Strict otherwise -- a bare "knight on
    d3" about the side NOT to move is still flagged (clarify, not rewrite)."""
    if color_word:
        return _COLOR_WORDS[color_word]
    if opponent:
        return not board.turn
    return board.turn


def _claim_reachable(
    board: chess.Board, square: int, piece_type: int, color_word: str,
) -> bool:
    """Side-to-move reachability only: a bare or own-side claim ('a knight
    on d3') may be the recommended move stated without SAN. The other side
    reaching a square is a hypothetical reply -- it belongs in SAN."""
    if color_word and _COLOR_WORDS[color_word] != board.turn:
        return False
    return _reaches_for_color(board, square, piece_type, board.turn)


def _resolve_color_word(color_word: str, opponent: bool, board: chess.Board) -> str:
    """Named color as written; an owning opponent cue names the other side."""
    if color_word or not opponent:
        return color_word
    return _COLOR_TO_WORD[_prose_pov(color_word, board, opponent)]


def iter_false_claim_squares(text: str, board: chess.Board):
    """Yield (surface, label, square_name) per false piece claim. Holds when
    the piece is there now, on a board projected from an earlier SAN, or (own
    side only) reachable this turn. An "opponent" cue resolves to a color."""
    boards = [board, *projected_boards(text, board)]
    seen: set[str] = set()
    for surface, color_word, opponent, piece_word, square_name in _iter_piece_claims(text):
        color_word = _resolve_color_word(color_word, opponent, board)
        key = f"{color_word}|{piece_word}|{square_name}"
        if key in seen:
            continue
        seen.add(key)
        square = chess.parse_square(square_name)
        piece_type = _PIECE_WORDS[piece_word]
        if any(_claim_holds(b, square, piece_type, color_word) for b in boards):
            continue
        if _claim_reachable(board, square, piece_type, color_word):
            continue
        prefix = f"{color_word} " if color_word else ""
        yield surface, f"{prefix}{piece_word} on {square_name}", square_name


def find_false_piece_claims(text: str, board: chess.Board) -> list[str]:
    """'piece on square' claims that hold on no current/reachable/projected
    board; 'a knight on d3' clears once the side to move can play it."""
    return [label for _surface, label, _square in iter_false_claim_squares(text, board)]


# Piece-on-file claim recognizer: "<color?> <piece> on the <x>-file" ("the
# white queen on the c-file"). An open/half-open/semi-open adjective may
# precede the file; hyphen or space may join the file letter.
_FILE_ADJ_OPT = r"(?:(?:(?:half|semi)[-\s]?)?open\s+)?"
_PIECE_ON_FILE_RE = re.compile(
    rf"\b{_CAPTURE_OPT}{_COLOR_OPT}(?P<piece>{_PIECE_ALT})\s+on\s+(?:the\s+)?"
    rf"{_FILE_ADJ_OPT}(?P<file>[a-h])[-\s]file\b",
    re.IGNORECASE,
)


def _iter_file_claims(text: str):
    """Yield (surface, color_word, opponent, piece_word, file_index) per
    '<piece> on the <x>-file' claim; `opponent` marks an owning "opponent's"
    cue. Capture-led claims are past events and skipped."""
    for m in _PIECE_ON_FILE_RE.finditer(text):
        if m.group("cap"):
            continue
        color = (m.group("color") or "").lower()
        file_index = chess.FILE_NAMES.index(m.group("file").lower())
        yield m.group(0), color, _owns_piece(m), m.group("piece").lower(), file_index


def _claim_colors(color_word: str) -> list[chess.Color]:
    """Sides a claim speaks for: the named one, else both."""
    return [_COLOR_WORDS[color_word]] if color_word else [chess.WHITE, chess.BLACK]


def _pieces_on_file(
    board: chess.Board, file_index: int, piece_type: int, color_word: str,
) -> chess.SquareSet:
    found = chess.SquareSet()
    for color in _claim_colors(color_word):
        found |= board.pieces(piece_type, color) & chess.BB_FILES[file_index]
    return found


def _file_claim_reachable(
    board: chess.Board, file_index: int, piece_type: int, color_word: str,
) -> bool:
    """True iff the prose POV side can land a piece of `piece_type` anywhere
    on the file this turn."""
    color = _prose_pov(color_word, board)
    return any(
        _reaches_for_color(board, square, piece_type, color)
        for square in chess.SquareSet(chess.BB_FILES[file_index])
    )


def _join_squares(names: list[str]) -> str:
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def describe_file(
    file_index: int, board: chess.Board, piece_type: int, color_word: str,
) -> str:
    """Ground truth for a file claim: 'no white queen on the c-file; the
    white queen is on b2' (plural: 'the white rooks are on a1 and e1';
    absent: 'White has no queen'). A bare claim lists both sides' pieces."""
    piece_word = _TYPE_TO_NAME[piece_type]
    name = f"{color_word} {piece_word}" if color_word else piece_word
    file_name = chess.FILE_NAMES[file_index]
    squares = sorted(
        sq for color in _claim_colors(color_word)
        for sq in board.pieces(piece_type, color)
    )
    lead = f"no {name} on the {file_name}-file"
    if not squares:
        if color_word:
            return f"{lead}; {color_word.capitalize()} has no {piece_word}"
        return f"{lead}; neither side has a {piece_word}"
    names = [chess.square_name(sq) for sq in squares]
    if len(names) == 1:
        return f"{lead}; the {name} is on {names[0]}"
    return f"{lead}; the {name}s are on {_join_squares(names)}"


def iter_false_file_claims(text: str, board: chess.Board):
    """Yield (surface, label, fact) per false '<piece> on the <x>-file' claim:
    holds now or on a projected board, or (bare claims only) reachable by the
    side to move -- a named color gets no out: a rook reaches any file."""
    boards = [board, *projected_boards(text, board)]
    seen: set[str] = set()
    for surface, color_word, opponent, piece_word, file_index in _iter_file_claims(text):
        color_word = _resolve_color_word(color_word, opponent, board)
        key = f"{color_word}|{piece_word}|{file_index}"
        if key in seen:
            continue
        seen.add(key)
        piece_type = _PIECE_WORDS[piece_word]
        if any(_pieces_on_file(b, file_index, piece_type, color_word) for b in boards):
            continue
        if not color_word and _file_claim_reachable(board, file_index, piece_type, color_word):
            continue
        prefix = f"{color_word} " if color_word else ""
        label = f"{prefix}{piece_word} on the {chess.FILE_NAMES[file_index]}-file"
        yield surface, label, describe_file(file_index, board, piece_type, color_word)


def find_false_file_claims(text: str, board: chess.Board) -> list[str]:
    """Normalized labels of '<piece> on the <x>-file' claims that hold on no
    current/projected board (see iter_false_file_claims). 'the white queen
    on the c-file' with the queen on b2 is flagged."""
    return [label for _surface, label, _fact in iter_false_file_claims(text, board)]


# A bishop named by the color of squares it travels on. True = light. Unlike a
# piece-on-square claim, square color is invariant -- a bishop never changes it
# -- so these are pure board-state checks: no reachability, no projection.
_SQUARE_COLOR_WORDS = {"light": True, "dark": False}
_SQUARE_COLOR_ALT = "|".join(_SQUARE_COLOR_WORDS)
# Adjective form: "dark-squared bishop", "light squared bishop", "dark-square
# bishop", or the bare "dark bishop". The "squared"/"square"/"squares" middle
# is optional; hyphen or space joins it. An "on <square>" tail binds the claim
# to a square whose color must match the adjective.
_BISHOP_COLOR_ADJ_RE = re.compile(
    rf"\b{_CAPTURE_OPT}{_COLOR_OPT}(?P<sqcolor>{_SQUARE_COLOR_ALT})"
    rf"(?:[-\s](?:squares?|squared))?\s+bishop\b(?:\s+on\s+(?P<square>[a-h][1-8])\b)?",
    re.IGNORECASE,
)
# Reversed form: "bishop on the dark squares", "bishop on light square". A
# leading color word ("Black's bishop on the dark squares") is honored.
_BISHOP_ON_COLOR_RE = re.compile(
    rf"\b{_CAPTURE_OPT}{_COLOR_OPT}bishop\s+on\s+(?:the\s+)?"
    rf"(?P<sqcolor>{_SQUARE_COLOR_ALT})\s+squares?\b",
    re.IGNORECASE,
)
# Clause boundaries for SAN->claim binding: punctuation ending the
# grammatical unit a SAN's verb governs. Move-number dots glued to their
# move ("13...Rc8", "14.Qb3") are notation, not boundaries.
_CLAUSE_SPLIT_RE = re.compile(r"[.,;:!?()]")
_MOVE_NUMBER_DOT_RE = re.compile(r"\d\.*$")
# Destination square at the end of a piece-move SAN (after glyph strip).
_SAN_DEST_RE = re.compile(r"([a-h][1-8])[+#]?$")


def _is_light_square(square: int) -> bool:
    return bool(chess.BB_LIGHT_SQUARES & chess.BB_SQUARES[square])


def _bishop_square_colors(board: chess.Board, color: chess.Color | None) -> set[bool]:
    """Square colors (True=light) carried by `color`'s bishops, or both sides'
    when `color` is None. Empty when no such bishop exists."""
    out: set[bool] = set()
    for square in board.pieces(chess.BISHOP, chess.WHITE) if color in (None, chess.WHITE) else []:
        out.add(_is_light_square(square))
    for square in board.pieces(chess.BISHOP, chess.BLACK) if color in (None, chess.BLACK) else []:
        out.add(_is_light_square(square))
    return out


def _bishop_color_ref_holds(board: chess.Board, color_word: str, light: bool) -> bool:
    """True iff a bishop of the named side (or either side, bare) sits on a
    square of the claimed color. Bare references clear if ANY side has one --
    lenient, since the prose didn't say whose bishop it is."""
    color = _COLOR_WORDS[color_word] if color_word else None
    return light in _bishop_square_colors(board, color)


def _square_color_name(light: bool) -> str:
    return "light" if light else "dark"


def _bishop_square_part(square: int) -> str:
    light = _is_light_square(square)
    return f"{chess.square_name(square)} is {_square_color_name(light)}-squared"


def _bishop_parts(squares: list[int]) -> str:
    """The bishops' real square colors as one list: 'f1 is light-squared; h3 is
    light-squared'. The shared body of every corrective parenthetical; callers
    add the agreeing prefix ('its bishop on' / 'bishops:')."""
    return "; ".join(_bishop_square_part(sq) for sq in squares)


def _bishop_squares_phrase(squares: list[int]) -> str:
    """The possessive parenthetical for a named side, agreeing in number: '' (no
    bishops -- caller words that case), 'its bishop on e6 is light-squared'
    (one), or 'its bishops: f1 is light-squared; h3 is light-squared' (two+,
    e.g. promotion)."""
    if not squares:
        return ""
    parts = _bishop_parts(squares)
    if len(squares) == 1:
        return f"its bishop on {parts}"
    return f"its bishops: {parts}"


def describe_bishops(board: chess.Board, color_word: str, light: bool) -> str:
    """Ground truth for a bishop-by-square-color claim, anchoring the corrective
    with the actual bishop squares so a weak model can't just restate the false
    color. Named side: 'Black has no dark-squared bishop (its bishop on e6 is
    light-squared)'. Bare (no side named): describes every bishop on the board,
    since the prose didn't say whose -- 'no dark-squared bishop on the board
    (bishops: d3 is light-squared; e6 is light-squared)'."""
    want = _square_color_name(light)
    if color_word:
        squares = list(board.pieces(chess.BISHOP, _COLOR_WORDS[color_word]))
        if not squares:
            return f"{color_word} has no {want}-squared bishop (no bishop on the board)"
        return f"{color_word} has no {want}-squared bishop ({_bishop_squares_phrase(squares)})"
    squares = list(board.pieces(chess.BISHOP, chess.WHITE)) + list(
        board.pieces(chess.BISHOP, chess.BLACK)
    )
    if not squares:
        return f"no {want}-squared bishop (no bishop on the board)"
    return f"no {want}-squared bishop on the board (bishops: {_bishop_parts(squares)})"


def _iter_bishop_color_refs(text: str):
    """Yield (surface, span, color_word, light, square_name) for every light/
    dark-squared bishop reference, both phrasings. `square_name` is the bound
    square of an "on <square>" tail (adjective form only), else None. A
    capture-verb lead marks a past trade, not a live-board claim: skipped."""
    for regex in (_BISHOP_COLOR_ADJ_RE, _BISHOP_ON_COLOR_RE):
        for m in regex.finditer(text):
            if m.group("cap"):
                continue
            color_word = (m.group("color") or "").lower()
            light = _SQUARE_COLOR_WORDS[m.group("sqcolor").lower()]
            square_name = (m.groupdict().get("square") or "").lower() or None
            yield m.group(0), m.span(), color_word, light, square_name


def _is_notation_dot(text: str, pos: int) -> bool:
    """A dot between a move number and its move ("14.Qb3", "13...Rc8"):
    digits and dots before it, non-space after the dot run. A sentence-
    ending "Bxe5." is a real boundary -- squares and SANs end in digits."""
    if not _MOVE_NUMBER_DOT_RE.search(text, 0, pos):
        return False
    end = pos
    while end < len(text) and text[end] == ".":
        end += 1
    return end < len(text) and not text[end].isspace()


def _clause_start(text: str, pos: int) -> int:
    """Start of the clause holding `pos`: just past the last punctuation
    (_CLAUSE_SPLIT_RE) before it, move-number dots glued to their move
    ("13...Rc8", "14.Qb3") excepted."""
    clause_start = 0
    for m_split in _CLAUSE_SPLIT_RE.finditer(text, 0, pos):
        if m_split.group(0) == "." and _is_notation_dot(text, m_split.start()):
            continue
        clause_start = m_split.end()
    return clause_start


def _clause_sans(text: str, pos: int) -> list[re.Match]:
    """SAN tokens before `pos` within its clause, in order."""
    return list(_SAN_TOKEN_RE.finditer(text, _clause_start(text, pos), pos))


def _clause_last_san(text: str, pos: int) -> re.Match | None:
    """Nearest SAN token before `pos` within its clause, or None."""
    sans = _clause_sans(text, pos)
    return sans[-1] if sans else None


# Verbs whose object is the moved or captured piece, as (participle, "which"
# form): a comma clause opening on either describes the move just before the
# comma ("10...Nxe3, eliminating the light-squared bishop"; "7.Bg2, which
# develops the light-squared bishop"). Other verbs ("which frees the
# bishop") name another piece and stay unbound.
_HOST_VERBS = (
    ("eliminating", "eliminates"), ("removing", "removes"),
    ("capturing", "captures"), ("winning", "wins"), ("taking", "takes"),
    ("trading", "trades"), ("exchanging", "exchanges"),
    ("liquidating", "liquidates"), ("grabbing", "grabs"), ("netting", "nets"),
    ("picking up", "picks up"), ("developing", "develops"),
    ("activating", "activates"), ("rerouting", "reroutes"),
    ("relocating", "relocates"),
)
_PARTICIPLE_HOST_RE = re.compile(
    r"\s*(?:"
    + "|".join(participle for participle, _ in _HOST_VERBS)
    + r"|which\s+(?:"
    + "|".join(verb for _, verb in _HOST_VERBS)
    + r"))\b",
    re.IGNORECASE,
)


def _participle_host_san(text: str, pos: int) -> re.Match | None:
    """The SAN a host-verb clause at `pos` describes: the last one in the
    clause before its comma, when the clause opens on a _HOST_VERBS form.
    ", and the bishop will follow" names a new subject and stays unbound."""
    start = _clause_start(text, pos)
    if start == 0 or text[start - 1] != "," or not _PARTICIPLE_HOST_RE.match(text, start):
        return None
    return _clause_last_san(text, start - 1)


def _clause_bound_square(text: str, pos: int, board: chess.Board) -> int | None:
    """Square a bare color-bishop phrase at `pos` is bound to by the nearest
    preceding SAN in its clause, or None when unbound. A bishop SAN binds its
    destination textually -- everything a bishop move touches (mover, victim,
    attacked pieces) shares the destination's square color, and that geometry
    holds on any board, so no parse is needed. Any other SAN binds only when
    it captures a bishop on `board` (the victim's square); a nearest SAN that
    is neither leaves the phrase unbound."""
    last = _clause_last_san(text, pos) or _participle_host_san(text, pos)
    if last is None:
        return None
    token = _strip_annotation_glyphs(last.group("token"))
    if token.startswith("B"):
        dest = _SAN_DEST_RE.search(token)
        return chess.parse_square(dest.group(1)) if dest else None
    pov_board = _board_for_pov(board, _pov_for(last, board))
    if pov_board is None:
        return None
    move = _parse_san_real(pov_board, token)
    if move is None or not pov_board.is_capture(move):
        return None
    victim = pov_board.piece_at(move.to_square)
    if victim is None or victim.piece_type != chess.BISHOP:
        return None
    return move.to_square


def _square_bound_flag(
    surface: str, color_word: str, light: bool, square: int, seen: set[str],
):
    """(surface, label, fact) for a square-bound color mismatch, or None when
    an equal claim was already flagged. The fact anchors the square's real
    color ('g5 is dark-squared') so the corrective can't just restate."""
    want = _square_color_name(light)
    square_name = chess.square_name(square)
    key = f"{color_word}|{want}|{square_name}"
    if key in seen:
        return None
    seen.add(key)
    prefix = f"{color_word} " if color_word else ""
    return (
        surface,
        f"{prefix}{want}-squared bishop on {square_name}",
        _bishop_square_part(square),
    )


def iter_false_bishop_color_refs(text: str, board: chess.Board):
    """Yield (surface, label, fact) for each light/dark-squared bishop
    reference that holds on no bishop present. `surface` is the exact prose
    span for the UI to strike; `label` the normalized '<color >dark-squared
    bishop'; `fact` the corrective ground truth (see `describe_bishops`).
    Square color is invariant, so this is board-state only -- no reachability.

    A square-bound claim checks only that the square's color matches the
    adjective. The square comes from an explicit 'on f5' tail, or from the
    nearest preceding SAN in the claim's clause ('Bxg5 eliminates ...' or
    'Bb2 develops ...' bind the destination -- see `_clause_bound_square`).
    Presence on the square is the piece-claim recognizer's job; a bound
    phrase never reaches the lenient bare check, so one claim is never
    struck twice."""
    seen: set[str] = set()
    for surface, span, color_word, light, square_name in _iter_bishop_color_refs(text):
        square = (
            chess.parse_square(square_name) if square_name is not None
            else _clause_bound_square(text, span[0], board)
        )
        if square is not None:
            if _is_light_square(square) != light:
                row = _square_bound_flag(surface, color_word, light, square, seen)
                if row is not None:
                    yield row
            continue
        want = _square_color_name(light)
        key = f"{color_word}|{want}|"
        if key in seen:
            continue
        seen.add(key)
        if _bishop_color_ref_holds(board, color_word, light):
            continue
        prefix = f"{color_word} " if color_word else ""
        yield surface, f"{prefix}{want}-squared bishop", describe_bishops(
            board, color_word, light,
        )


def find_false_bishop_color_refs(text: str, board: chess.Board) -> list[str]:
    """Normalized labels of light/dark-squared bishop references that match no
    bishop on the board (see iter_false_bishop_color_refs). 'Black's
    dark-squared bishop' when Black's only bishop is light-squared is flagged."""
    return [label for _surface, label, _fact in iter_false_bishop_color_refs(text, board)]


# File-openness claims: "open / semi-open / half-open / closed <x>-file",
# or the bare "a semi-open file" bound to its clause's only SAN. Pawn
# structure only: open = no pawns, semi-open = one side's, closed = both.
_OPEN = "open"
_SEMI_OPEN = "semi-open"
_CLOSED = "closed"
_OPENNESS_KIND = r"(?P<kind>(?:(?:semi|half)[-\s]?)?open|closed)"
_ARTICLE_OPT = r"(?:(?:a|an|the)\s+)?"
_OPENNESS_FILE_RE = re.compile(
    rf"\b{_ARTICLE_OPT}{_OPENNESS_KIND}\s+(?P<file>[a-h])[-\s]file\b",
    re.IGNORECASE,
)
_OPENNESS_BARE_RE = re.compile(
    rf"\b{_ARTICLE_OPT}{_OPENNESS_KIND}\s+file\b", re.IGNORECASE,
)


def _canon_openness(kind: str) -> str:
    """'half-open' / 'semi open' -> 'semi-open'; 'open' and 'closed' as-is."""
    k = kind.lower()
    return _SEMI_OPEN if k.startswith(("semi", "half")) else k


def _iter_openness_claims(text: str):
    """Yield (surface, pos, kind, file_index) for every openness claim;
    `file_index` is None for the bare form (bound later by clause)."""
    for m in _OPENNESS_FILE_RE.finditer(text):
        file_index = chess.FILE_NAMES.index(m.group("file").lower())
        yield m.group(0), m.start(), _canon_openness(m.group("kind")), file_index
    for m in _OPENNESS_BARE_RE.finditer(text):
        yield m.group(0), m.start(), _canon_openness(m.group("kind")), None


def _clause_bound_file(text: str, pos: int) -> int | None:
    """File of the destination square of the clause's only SAN; None when
    the clause holds none or several (binding would be a guess) or the
    SAN has no destination (castling)."""
    sans = _clause_sans(text, pos)
    if len(sans) != 1:
        return None
    dest = _SAN_DEST_RE.search(_strip_annotation_glyphs(sans[0].group("token")))
    return chess.square_file(chess.parse_square(dest.group(1))) if dest else None


def _file_pawns(board: chess.Board, file_index: int, color: chess.Color) -> list[str]:
    squares = board.pieces(chess.PAWN, color) & chess.BB_FILES[file_index]
    return [chess.square_name(sq) for sq in sorted(squares)]


def _file_openness(board: chess.Board, file_index: int) -> str:
    sides = sum(1 for color in _COLOR_WORDS.values() if _file_pawns(board, file_index, color))
    if sides == 0:
        return _OPEN
    return _SEMI_OPEN if sides == 1 else _CLOSED


def describe_file_openness(file_index: int, board: chess.Board) -> str:
    """Ground truth for an openness claim: 'the c-file is open: no pawns on
    it' / 'the c-file is semi-open: only a black pawn on c7' / 'the e-file
    is closed: a white pawn on e4 and a black pawn on e7'."""
    file_name = chess.FILE_NAMES[file_index]
    kind = _file_openness(board, file_index)
    parts: list[str] = []
    for color_word, color in _COLOR_WORDS.items():
        names = _file_pawns(board, file_index, color)
        if len(names) == 1:
            parts.append(f"a {color_word} pawn on {names[0]}")
        elif names:
            parts.append(f"{color_word} pawns on {_join_squares(names)}")
    if kind == _OPEN:
        detail = "no pawns on it"
    elif kind == _SEMI_OPEN:
        detail = f"only {parts[0]}"
    else:
        detail = " and ".join(parts)
    return f"the {file_name}-file is {kind}: {detail}"


def iter_false_file_openness(text: str, board: chess.Board):
    """Yield (surface, label, fact) per open/semi-open/closed claim the pawn
    structure contradicts on every current/projected board. The bare form
    binds to its clause's only SAN destination file, else is skipped."""
    boards = [board, *projected_boards(text, board)]
    seen: set[str] = set()
    for surface, pos, kind, file_index in _iter_openness_claims(text):
        if file_index is None:
            file_index = _clause_bound_file(text, pos)
            if file_index is None:
                continue
        key = f"{kind}|{file_index}"
        if key in seen:
            continue
        seen.add(key)
        if any(_file_openness(b, file_index) == kind for b in boards):
            continue
        label = f"{kind} {chess.FILE_NAMES[file_index]}-file"
        yield surface, label, describe_file_openness(file_index, board)


def find_false_file_openness(text: str, board: chess.Board) -> list[str]:
    """Normalized labels of openness claims the pawn structure contradicts
    (see iter_false_file_openness). 'a semi-open file' after 13...Rc8 with
    no pawns on the c-file is flagged as 'semi-open c-file'."""
    return [label for _surface, label, _fact in iter_false_file_openness(text, board)]


# Pin / fork claims: a tactic word in a clause that also names a piece or a
# square. Held against the pins/forks actually on the board (or one SAN hop
# away). Negated, modal or conditional clauses describe a possibility, not
# the board, and are skipped -- the check is conservative by design.
_TACTIC_PIN = "pin"
_TACTIC_FORK = "fork"
_TACTIC_WORD_RE = re.compile(
    rf"\b(?P<kind>{_TACTIC_PIN}|{_TACTIC_FORK})(?:s|ned|ning|ed|ing)?\b",
    re.IGNORECASE,
)
_TACTIC_SKIP_RE = re.compile(
    r"\b(?:no|not|never|without|unpin\w*|avoid\w*|prevent\w*|break\w*|escap\w*|"
    r"would|could|can|may|might|will|threat\w*|potential\w*|possib\w*|"
    r"allow\w*|risk\w*|if|after|before|then|next|unless)\b|n't",
    re.IGNORECASE,
)
_BARE_SQUARE_RE = re.compile(r"\b([a-h][1-8])\b")
_PIECE_WORD_RE = re.compile(rf"\b({_PIECE_ALT})s?\b", re.IGNORECASE)


def _clause_bounds(text: str, pos: int) -> tuple[int, int]:
    """[start, end) of the punctuation-bounded clause holding `pos`; move-
    number dots ("14.Qb3") do not split, as in `_clause_sans`."""
    start = 0
    for m in _CLAUSE_SPLIT_RE.finditer(text, 0, pos):
        if m.group(0) == "." and _is_notation_dot(text, m.start()):
            continue
        start = m.end()
    end = len(text)
    for m in _CLAUSE_SPLIT_RE.finditer(text, pos):
        if m.group(0) == "." and _is_notation_dot(text, m.start()):
            continue
        end = m.start()
        break
    return start, end


def _tactic_squares(tactic: Pin | Fork) -> set[int]:
    if isinstance(tactic, Pin):
        return {tactic.attacker, tactic.pinned, tactic.shield}
    return {tactic.attacker, *tactic.targets}


def _tactic_holds(
    board: chess.Board, kind: str, piece_types: set[int], squares: set[int],
) -> bool:
    """True iff some pin/fork on `board` involves every named piece type
    and every named square."""
    tactics = all_pins(board) if kind == _TACTIC_PIN else all_forks(board)
    for tactic in tactics:
        involved = _tactic_squares(tactic)
        types = {board.piece_type_at(sq) for sq in involved}
        if squares <= involved and piece_types <= types:
            return True
    return False


def describe_tactics(board: chess.Board, kind: str) -> str:
    """Ground truth for a tactic claim: 'no pins on the board' or the
    list of pins/forks present, pieces named by color and square."""
    if kind == _TACTIC_PIN:
        parts = [
            f"{piece_label(board, p.pinned)} pinned to {piece_label(board, p.shield)} "
            f"by {piece_label(board, p.attacker)}"
            for p in all_pins(board)
        ]
    else:
        parts = [
            f"{piece_label(board, f.attacker)} forks "
            + " and ".join(piece_label(board, sq) for sq in f.targets)
            for f in all_forks(board)
        ]
    if not parts:
        return f"no {kind}s on the board"
    return f"{kind}s on the board: " + "; ".join(parts)


def iter_false_tactic_claims(text: str, board: chess.Board):
    """Yield (surface, label, fact) per pin/fork clause the board contradicts
    on every current/projected board. The surface is the whole clause. A
    clause naming no piece and no square is ungroundable and skipped, as
    is one hedged by negation, a modal, or a condition."""
    boards = [board, *projected_boards(text, board)]
    seen: set[str] = set()
    for m in _TACTIC_WORD_RE.finditer(text):
        start, end = _clause_bounds(text, m.start())
        clause = text[start:end]
        if _TACTIC_SKIP_RE.search(clause):
            continue
        kind = m.group("kind").lower()
        piece_words = sorted({w.lower() for w in _PIECE_WORD_RE.findall(clause)})
        square_names = sorted({s.lower() for s in _BARE_SQUARE_RE.findall(clause)})
        if not piece_words and not square_names:
            continue
        key = f"{kind}|{','.join(piece_words)}|{','.join(square_names)}"
        if key in seen:
            continue
        seen.add(key)
        piece_types = {_PIECE_WORDS[w] for w in piece_words}
        squares = {chess.parse_square(s) for s in square_names}
        if any(_tactic_holds(b, kind, piece_types, squares) for b in boards):
            continue
        label = f"{kind}: {', '.join(piece_words + square_names)}"
        yield clause.strip(), label, describe_tactics(board, kind)


def find_false_tactic_claims(text: str, board: chess.Board) -> list[str]:
    """Normalized labels of pin/fork clauses no board tactic supports (see
    iter_false_tactic_claims). 'the knight on f3 is pinned' with no pin on
    the board is flagged as 'pin: knight, f3'."""
    return [label for _surface, label, _fact in iter_false_tactic_claims(text, board)]


def _reaches_for_color(
    board: chess.Board, square: int, piece_type: int, color: chess.Color,
) -> bool:
    """True iff `color` has a legal move landing a piece of `piece_type` on
    `square`. Tests the named side by flipping turn when it isn't theirs;
    flipping into check is illegal, so that case is False. Promotions resolve
    to the promoted type."""
    pov = _board_for_pov(board, color)
    if pov is None:
        return False
    for move in pov.legal_moves:
        if move.to_square != square:
            continue
        mover = pov.piece_at(move.from_square)
        if mover is None:
            continue
        landed = move.promotion if move.promotion else mover.piece_type
        if landed == piece_type:
            return True
    return False


def _can_move(board: chess.Board, from_sq: int, to_sq: int) -> bool:
    """Legal `from->to` move, allowing promotion: a pawn to the back rank needs
    a promotion piece, so try a queen-promotion when the plain move is not
    legal (any promotion piece shares the same legality)."""
    if board.is_legal(chess.Move(from_sq, to_sq)):
        return True
    return board.is_legal(chess.Move(from_sq, to_sq, promotion=chess.QUEEN))


def _piece_move_keys(
    board: chess.Board, square: int, piece_type: int, color: chess.Color,
) -> list[str] | None:
    """Dedup keys for a '<piece> to <square>' flag: the from+to uci of every
    piece of that type/color, paired with `square`. None when one can legally
    reach it (not a flag). Empty list when no such piece exists at all."""
    pov = _board_for_pov(board, color)
    if pov is None:
        return []
    keys: list[str] = []
    for from_sq in pov.pieces(piece_type, color):
        if _can_move(pov, from_sq, square):
            return None
        keys.append(chess.square_name(from_sq) + chess.square_name(square))
    return keys


def iter_illegal_piece_moves(text: str, board: chess.Board, seen: set[str] | None = None):
    """Yield (surface, label) for each '<piece> to <square>' prose move whose
    destination no piece of that type can legally reach. `surface` is the exact
    prose span for the UI to strike. Forward-looking, so a reachable plan is
    fine; only an impossible move ('bishop to a1') is flagged. POV: the named
    color when given, else the side to move (see _prose_pov). `seen` is the
    shared dedup set (per-piece from+to ucis, or the label when none exist)."""
    if seen is None:
        seen = set()
    for m in _PIECE_TO_SQUARE_RE.finditer(text):
        color_word = (m.group("color") or "").lower()
        piece_word = m.group("piece").lower()
        square_name = m.group("square").lower()
        piece_type = _PIECE_WORDS[piece_word]
        color = _prose_pov(color_word, board, bool(m.group("opp")))
        keys = _piece_move_keys(
            board, chess.parse_square(square_name), piece_type, color,
        )
        if keys is None:
            continue
        prefix = f"{color_word} " if color_word else ""
        label = f"{prefix}{piece_word} to {square_name}"
        if _first_seen(seen, keys or [label]):
            yield m.group(0), label


def find_illegal_piece_moves(text: str, board: chess.Board) -> list[str]:
    """Normalized '<piece> to <square>' labels (see iter_illegal_piece_moves)."""
    return [label for _surface, label in iter_illegal_piece_moves(text, board)]


def _square_move_legal(src: int, dst: int, board: chess.Board) -> bool:
    """True iff the piece on `src` has a legal move to `dst`. Tries both turns
    (the mover's color may not be the side to move); an empty source is never
    legal."""
    mover = board.piece_at(src)
    if mover is None:
        return False
    pov = _board_for_pov(board, mover.color)
    if pov is None:
        return False
    return _can_move(pov, src, dst)


def iter_illegal_square_moves(text: str, board: chess.Board, seen: set[str] | None = None):
    """Yield (surface, label) for each '<square> to <square>' prose move whose
    source piece cannot legally reach the destination ('g2 to b3' when the g2
    bishop has no such move). An empty source square is flagged too. `seen` is
    the shared dedup set; the key is the src+dst uci ('g2b3')."""
    if seen is None:
        seen = set()
    for m in _SQUARE_TO_SQUARE_RE.finditer(text):
        src_name = m.group("src").lower()
        dst_name = m.group("dst").lower()
        if _square_move_legal(
            chess.parse_square(src_name), chess.parse_square(dst_name), board,
        ):
            continue
        if _first_seen(seen, [src_name + dst_name]):
            yield m.group(0), f"{src_name} to {dst_name}"


def find_illegal_square_moves(text: str, board: chess.Board) -> list[str]:
    """Normalized '<square> to <square>' labels (see iter_illegal_square_moves)."""
    return [label for _surface, label in iter_illegal_square_moves(text, board)]


# Self-reference to the machinery the prose must never name. Board-independent
# -- a style violation, not a board-fact check. Tight on purpose: "the tool",
# "the tools", "the engine", "the system" as whole phrases. Tool names and
# verbs like "analyze" are left out (they read as ordinary chess prose); extend
# the set if real leaks warrant it.
_TOOL_MENTION_RE = re.compile(
    r"\bthe\s+(?:tools?|engine|system)\b", re.IGNORECASE,
)


def find_tool_mentions(text: str) -> list[str]:
    """Lowercased, de-duplicated self-references to the tools/engine/system in
    `text` ('the tool', 'the engine'). Order-preserving. Empty when clean. The
    coordinator turns these into a corrective; nothing is struck, since the
    phrase is woven into the sentence and a strike would leave a fragment."""
    out: list[str] = []
    seen: set[str] = set()
    for m in _TOOL_MENTION_RE.finditer(text):
        phrase = " ".join(m.group(0).lower().split())
        if phrase not in seen:
            seen.add(phrase)
            out.append(phrase)
    return out


# Tool machinery written into prose: a snake_case tool name as-is, or any
# name (or tool result key) as a "Title Case:" label ("Recommend Move:",
# "Verdict:"). Unlike the woven phrases above, both betray process talk, so
# the coordinator hides the whole round's prose from the reader.
_SNAKE_SEP = "_"
_WORD_GAP = r"\s+"
_LABEL_TAIL = r"\s*:"
# A label opens a line or a sentence, after any markdown wrapper
# ("*Verdict:*"); mid-sentence "the final verdict: ..." is prose.
_LABEL_LEAD = r"(?:^|(?<=[.!?]\s))[^\w\n]*"
_LEAK_GROUP = "leak"


@functools.cache
def _tool_leak_res(name: str) -> tuple[re.Pattern, ...]:
    words = name.split(_SNAKE_SEP)
    label = re.compile(
        rf"{_LABEL_LEAD}(?P<{_LEAK_GROUP}>"
        rf"{_WORD_GAP.join(map(re.escape, words))}{_LABEL_TAIL})",
        re.IGNORECASE | re.MULTILINE,
    )
    if len(words) == 1:
        return (label,)
    snake = re.compile(rf"(?P<{_LEAK_GROUP}>\b{re.escape(name)}\b)", re.IGNORECASE)
    return (snake, label)


def iter_tool_label_leaks(text: str, names: Iterable[str]):
    """Yield (surface, name) per tool name or result key leaked into `text`:
    'recommend_move' anywhere, or 'Recommend Move:' / 'Verdict:' as a label
    opening a line or sentence. One yield per distinct surface;
    case-insensitive."""
    seen: set[str] = set()
    for name in names:
        for pattern in _tool_leak_res(name):
            for m in pattern.finditer(text):
                surface = m.group(_LEAK_GROUP)
                if surface not in seen:
                    seen.add(surface)
                    yield surface, name


# "the move is illegal", "Re6 can't be played": a legality verdict. The
# verifier's move under test is legal by construction (delegate parses it
# first), so any such phrase in a verdict is false.
_ILLEGAL_WORDS = (
    r"(?i:(?:is|was)\s+(?:illegal|not\s+legal|not\s+a\s+legal\s+move)"
    r"|can(?:not|'t|\s+not)\s+be\s+played)"
)
_ILLEGALITY_RE = re.compile(rf"\b{_ILLEGAL_WORDS}")
# "<SAN> is illegal": held against the live board. Bare pawn pushes count
# here -- the legality verb rules out a plain square name.
_SAN_ILLEGAL_CLAIM_RE = re.compile(
    rf"\b(?P<token>{SAN_MOVE})\s+{_ILLEGAL_WORDS}"
)
_LEGAL_MOVE_FACT = "{san} is legal here"


def mentions_illegality(text: str) -> bool:
    """True if `text` calls some move illegal (see _ILLEGALITY_RE)."""
    return _ILLEGALITY_RE.search(text) is not None


def iter_false_illegality_claims(text: str, board: chess.Board):
    """Yield (surface, label, fact) per '<SAN> is illegal' claim about a move
    that is legal for the side to move on `board`."""
    seen: set[str] = set()
    for m in _SAN_ILLEGAL_CLAIM_RE.finditer(text):
        token = m.group("token")
        if token in seen:
            continue
        seen.add(token)
        move = _parse_san_real(board, token)
        if move is None:
            continue
        san = board.san(move)
        yield m.group(0), f"{token} illegal", _LEGAL_MOVE_FACT.format(san=san)


# "e6 is occupied" / "e6 is empty": square occupancy with no piece named.
_OCCUPANCY_RE = re.compile(
    r"\b(?P<square>[a-h][1-8])\s+(?:is|was)\s+"
    r"(?:(?P<occupied>occupied|taken)|empty|vacant|unoccupied)\b",
    re.IGNORECASE,
)
_OCCUPIED_WORD = "occupied"
_EMPTY_WORD = "empty"


def iter_false_occupancy_claims(text: str, board: chess.Board):
    """Yield (surface, label, fact) per occupied/empty claim that holds on
    neither the current nor any projected board (same looseness as the
    piece claims: a named move reaching the square clears it)."""
    boards = [board, *projected_boards(text, board)]
    seen: set[str] = set()
    for m in _OCCUPANCY_RE.finditer(text):
        name = m.group("square").lower()
        occupied = m.group("occupied") is not None
        label = f"{name} {_OCCUPIED_WORD if occupied else _EMPTY_WORD}"
        if label in seen:
            continue
        seen.add(label)
        square = chess.parse_square(name)
        if any((b.piece_at(square) is not None) == occupied for b in boards):
            continue
        yield m.group(0), label, describe_square(name, board)


def _flagged_surfaces(text: str, board: chess.Board) -> set[str]:
    """Exact prose spans a non-LLM board recognizer flags on `board`: illegal
    moves/lines, false piece, file, file-openness, bishop-color, pin/fork,
    occupancy and "<SAN> is illegal" claims. Tool mentions are
    board-independent and excluded here (see has_position_flags). Strict --
    the whole text, no future-line truncation or opening carve-out. One shared
    dedup set across the move recognizers, as the striking path uses. A move
    called illegal is judged by that claim alone, never as a move played."""
    claims = list(iter_false_illegality_claims(text, board))
    text = _SAN_ILLEGAL_CLAIM_RE.sub(lambda m: " " * len(m.group(0)), text)
    handled_spans = handled_continuation_spans(text, board)
    seen_moves: set[str] = set()
    out: set[str] = set()
    for surface, _label in iter_illegal_moves(text, board, seen_moves, handled_spans):
        out.add(surface)
    for surface, _label in iter_illegal_piece_moves(text, board, seen_moves):
        out.add(surface)
    for surface, _label in iter_illegal_square_moves(text, board, seen_moves):
        out.add(surface)
    for surface, _label in iter_illegal_pawn_moves(text, board, seen_moves):
        out.add(surface)
    for surface, _label, _span in iter_illegal_continuations(text, board):
        out.add(surface)
    for surface, _label, _square in iter_false_claim_squares(text, board):
        out.add(surface)
    for surface, _label, _fact in iter_false_bishop_color_refs(text, board):
        out.add(surface)
    for surface, _label, _fact in iter_false_file_claims(text, board):
        out.add(surface)
    for surface, _label, _fact in iter_false_file_openness(text, board):
        out.add(surface)
    for surface, _label, _fact in iter_false_tactic_claims(text, board):
        out.add(surface)
    for surface, _label, _fact in iter_false_occupancy_claims(text, board):
        out.add(surface)
    for surface, _label, _fact in claims:
        out.add(surface)
    return out


def has_position_flags(
    text: str, before: chess.Board, after: chess.Board,
    later: Iterable[chess.Board] = (), blank: Callable[[str], str] | None = None,
) -> bool:
    """True if `text` names a genuine error, validating across the move
    boundary. A verifier verdict restates the move it evaluated (legal on
    `before`) and its replies (legal on `after`); a single board misfires on
    whichever side it isn't. So a board claim flags only when it holds on
    NEITHER board -- a real illegality/falsehood, not a boundary artifact.
    "<SAN> is illegal" is such a claim; tool mentions are board-independent,
    so they flag regardless, as does calling the move under test (`after`'s
    last move, legal on `before`) illegal, by name or naming no move.
    `later`: positions of the lines it cites, where a claim may hold too.
    `blank` drops the moves exempt from the check; not the one a
    "<SAN> is illegal" names, or the claim would name no move."""
    prose = _SAN_ILLEGAL_CLAIM_RE.sub(" ", text)
    if find_tool_mentions(text) or mentions_illegality(prose):
        return True
    if after.move_stack and any(
        _parse_san_real(before, m.group("token")) == after.move_stack[-1]
        for m in _SAN_ILLEGAL_CLAIM_RE.finditer(text)
    ):
        return True
    if blank is not None:
        text = ". ".join(
            [blank(prose), *(m.group(0) for m in _SAN_ILLEGAL_CLAIM_RE.finditer(text))]
        )
    flagged = _flagged_surfaces(text, before)
    for board in (after, *later):
        if not flagged:
            break
        flagged &= _flagged_surfaces(text, board)
    return bool(flagged)
