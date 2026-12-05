"""Unit tests for the per-ply PGN eval parser.

Formats supported, all normalized to white POV on output:
1. ``[%eval CP,DEPTH]`` -- integer cp + depth, STM POV (GBSelect/ChessBase).
2. ``[%eval VALUE]`` -- Lichess float pawns or ``#N``, white POV.
3. Cutechess/fastchess trailing ``<eval>/<depth>`` -- float pawns or M<n>, STM POV.
4. Trailing ``<eval> d=<depth>`` -- float pawns, assumed white POV.
5. Our depth-less trailing ``<eval>`` -- STM POV.
"""
from __future__ import annotations

from pathlib import Path

from sturddle_view.play.import_position import (
    _cutechess_time_seconds,
    _parse_pgn_eval,
    _sanitize_comment,
    parse_pgn,
)

FIXTURES = Path(__file__).parent / "fixtures"


# --- Cutechess / fastchess: STM POV, float pawns, eval/depth time ---

def test_cutechess_white_positive_eval():
    # White just moved; +0.35 STM means white thinks it's good for white.
    s = _parse_pgn_eval("(Ng5) 0.35/19 17", mover_white=True)
    assert s == {"cp": 35, "depth": 19}


def test_cutechess_black_negative_eval_is_white_winning():
    # Black just moved with -1.35/28; STM POV means -1.35 = bad for black =
    # good for white. After flip, white POV cp = +135.
    s = _parse_pgn_eval("(exd5 ... blah) -1.35/28 31", mover_white=False)
    assert s == {"cp": 135, "depth": 28}


def test_cutechess_black_positive_eval_is_black_winning():
    # Black just moved with +0.50/26; STM POV means +0.50 = good for black =
    # bad for white. After flip, white POV cp = -50.
    s = _parse_pgn_eval("(h6 ...) 0.50/26 27", mover_white=False)
    assert s == {"cp": -50, "depth": 26}


def test_cutechess_mate_white_winning():
    # White moves with +M5 -- white mates in 5 (white POV).
    s = _parse_pgn_eval("(Qxh7+) +M5/30 1.4", mover_white=True)
    assert s == {"mate": 5, "depth": 30}


def test_cutechess_mate_black_to_move_being_mated():
    # Black just moved, eval -M3 STM means "I (black) get mated in 3".
    # After flip to white POV: white mates in 3.
    s = _parse_pgn_eval("(Kg8) -M3/22 0.8", mover_white=False)
    assert s == {"mate": 3, "depth": 22}


def test_cutechess_no_time_field():
    # Time field is optional in the regex.
    s = _parse_pgn_eval("(Ng5) 0.35/19", mover_white=True)
    assert s == {"cp": 35, "depth": 19}


# --- Bracket [%eval CP,DEPTH] -- GBSelect / ChessBase variant ---

def test_bracket_int_cp_white_positive():
    # White moved, +20 cp STM == good for white. White POV: +20.
    s = _parse_pgn_eval("[%eval 20,27] [%emt 00:00:36]", mover_white=True)
    assert s == {"cp": 20, "depth": 27}


def test_bracket_int_cp_black_negative_is_white_winning():
    # Real sample from kiwi.pgn line 21: black moved fxg4, eval -130,21.
    # STM POV: -130 = bad for black (= good for white). White POV: +130.
    s = _parse_pgn_eval("[%eval -130,21] [%emt 00:01:01]", mover_white=False)
    assert s == {"cp": 130, "depth": 21}


def test_bracket_int_cp_black_positive_is_black_winning():
    # Real sample: 48...Kxf6 [%eval 273,31] -- black just moved, +273
    # STM POV means good for black. White POV: -273.
    s = _parse_pgn_eval("(Kxf6) [%eval 273,31] [%emt 00:00:12]", mover_white=False)
    assert s == {"cp": -273, "depth": 31}


def test_bracket_mate_white():
    # White mates in 4: written as "#4" (positive STM = good for mover).
    s = _parse_pgn_eval("[%eval #4,52]", mover_white=True)
    assert s == {"mate": 4, "depth": 52}


def test_bracket_mate_black_being_mated():
    # Black moves and writes "-#14" -- "I (black) get mated in 14".
    # White POV: white mates in 14.
    s = _parse_pgn_eval("[%eval -#14,30]", mover_white=False)
    assert s == {"mate": 14, "depth": 30}


# --- Bracket [%eval VALUE] (no comma) -- Lichess style, white POV ---

def test_lichess_float_pawns_already_white_pov():
    # No comma -- Lichess style, value already white POV. Even though black
    # just moved, we don't flip.
    s = _parse_pgn_eval("[%eval -1.85]", mover_white=False)
    assert s == {"cp": -185}


def test_lichess_float_white_pov_positive():
    s = _parse_pgn_eval("[%eval 0.34]", mover_white=True)
    assert s == {"cp": 34}


def test_lichess_mate_white_pov():
    # White POV, no flip: white mates in 5.
    s = _parse_pgn_eval("[%eval #5]", mover_white=False)
    assert s == {"mate": 5}


# --- Edge cases ---

def test_no_eval_returns_none():
    assert _parse_pgn_eval(None, mover_white=True) is None
    assert _parse_pgn_eval("", mover_white=True) is None
    assert _parse_pgn_eval("(book)", mover_white=True) is None
    assert _parse_pgn_eval("just some prose", mover_white=True) is None


def test_garbled_eval_returns_none():
    # Bracket with garbage body.
    assert _parse_pgn_eval("[%eval abc]", mover_white=True) is None
    # Mate without a digit.
    assert _parse_pgn_eval("[%eval #]", mover_white=True) is None


def test_mixed_pv_paren_and_bracket_eval():
    # Real sample shape: cutechess paren PV followed by [%eval]. Bracket
    # wins (it appears first in our regex order).
    s = _parse_pgn_eval("(Bh4) [%eval 110,24] [%emt 00:00:25]", mover_white=True)
    assert s == {"cp": 110, "depth": 24}


# --- Time-only token: must be the entire comment, not prose with a trailing
# "took 7s" / "spent 2.5s" suffix. Regression for false-matching prose. ---

def test_cutechess_time_only_token_is_parsed_as_time():
    # python-chess strips the surrounding braces, so the bare comment we
    # see is just "1.4s".
    assert _cutechess_time_seconds("1.4s") == 1.4
    assert _cutechess_time_seconds("  2s  ") == 2.0
    assert _cutechess_time_seconds("250ms") == 0.25


def test_machine_time_token_after_prose_is_parsed_as_time():
    # The token the sanitizer strips as machine time is read as time.
    assert _cutechess_time_seconds("Good move! 3.2s") == 3.2
    assert _cutechess_time_seconds("Quick reply 250ms") == 0.25


def test_prose_with_trailing_time_is_not_parsed_as_time():
    # Prose comments mentioning seconds must NOT be classified as elapsed-time
    # tokens; otherwise we silently corrupt imported PGNs with annotated prose.
    assert _cutechess_time_seconds("took 7s") is None
    assert _cutechess_time_seconds("spent 2.5s thinking") is None
    assert _cutechess_time_seconds("Engine searched for 12.4s here") is None


def test_prose_with_trailing_time_is_not_stripped_by_sanitize():
    # Annotator prose ending in "...7s" must survive sanitize verbatim.
    assert _sanitize_comment("took 7s") == "took 7s"
    assert _sanitize_comment("spent 2.5s thinking") == "spent 2.5s thinking"


def test_unsigned_integer_fraction_is_not_an_eval():
    assert _parse_pgn_eval("Holds the draw, 1/2", mover_white=True) is None


def test_bare_time_token_is_stripped_by_sanitize():
    # The bare time-only token IS machine annotation and must be removed,
    # leaving no readable prose.
    assert _sanitize_comment("1.4s") is None
    assert _sanitize_comment("  2s  ") is None


def test_cutechess_time_only_regex_rejects_prose():
    # Prose comment with a trailing "took 7s" must survive sanitize verbatim
    # (no machine-annotation strip) and must not be misread as elapsed time.
    prose = "Brilliant move! Took 7s to find"
    assert _sanitize_comment(prose) == prose
    assert _cutechess_time_seconds(prose) is None


# --- Depth-less cutechess token: our writer's "<eval> <time>s" with no
# "/depth" (an eval that came in without one, e.g. a Lichess import). Exactly
# the written shape: signed two-decimal pawns or [+-]M<n>, STM POV. ---

def test_depthless_token_white_eval():
    assert _parse_pgn_eval("+0.34", mover_white=True) == {"cp": 34}


def test_depthless_token_black_eval_is_flipped():
    assert _parse_pgn_eval("-0.20 1.0s", mover_white=False) == {"cp": 20}


def test_depthless_token_mate():
    assert _parse_pgn_eval("-M3", mover_white=False) == {"mate": 3}


def test_depthless_token_after_prose():
    assert _parse_pgn_eval("Good move! +0.34 1.0s", mover_white=True) == {"cp": 34}


def test_depthless_token_time_is_parsed():
    assert _cutechess_time_seconds("+0.34 1.0s") == 1.0
    assert _cutechess_time_seconds("Good move! -M3 250ms") == 0.25


def test_depthless_token_is_stripped_by_sanitize():
    assert _sanitize_comment("Good move! +0.34 1.0s") == "Good move!"
    assert _sanitize_comment("+0.34") is None


# --- "<eval> d=<depth> <time>s" token, e.g. "-0.61 d=25 39.9s": no stated
# POV, assumed white (no flip for black). ---

def test_d_key_token_is_white_pov():
    assert _parse_pgn_eval("-0.61 d=25 39.9s", mover_white=True) == {"cp": -61, "depth": 25}
    assert _parse_pgn_eval("2.28 d=22 10.2s", mover_white=False) == {"cp": 228, "depth": 22}


def test_d_key_token_time_is_parsed():
    assert _cutechess_time_seconds("0.00 d=30 13.6s") == 13.6
    assert _cutechess_time_seconds("0.00 d=30 40s") == 40
    assert _cutechess_time_seconds("0.00 d=30 250ms") == 0.25
    assert _cutechess_time_seconds("0.00 d=30") is None


def test_d_key_token_is_stripped_by_sanitize():
    assert _sanitize_comment("-0.61 d=25 39.9s") is None
    assert _sanitize_comment("Good move! 12.17 d=26 7.5s") == "Good move!"


def test_d_key_fixture_every_commented_ply_is_an_eval():
    pos = parse_pgn((FIXTURES / "Bitfox vs Sturddle, 2026.pgn").read_text(encoding="utf-8"))
    # book moves (1. c4 .. 8...a5) carry no comment
    assert pos.eval_history[:16] == [None] * 16
    assert None not in pos.eval_history[16:]
    # 9. e4 {-0.61 d=25 39.9s} Nd7 {-0.31 d=25 26.3s}: black's not flipped
    assert pos.eval_history[16:18] == [{"cp": -61, "depth": 25}, {"cp": -31, "depth": 25}]
    assert pos.comments is None


def test_sanitize_strips_exactly_one_trailing_token():
    # Prose ending in a token shape, then the one token our writer appended:
    # only the appended token goes.
    assert _sanitize_comment("I think +0.50 +0.34/18 1.2s") == "I think +0.50"
    assert _sanitize_comment("took 3.2s +0.34/18 1.2s") == "took 3.2s"
    assert _sanitize_comment("took 3.2s 1.2s") == "took 3.2s"
    assert _parse_pgn_eval("I think +0.50 +0.34/18 1.2s", mover_white=True) == {"cp": 34, "depth": 18}


def test_depthless_token_requires_written_shape():
    # One decimal, unsigned, or parenthesized: not ours, left as prose.
    for text in ("+0.3", "2.50", "Black is better (+0.50)"):
        assert _parse_pgn_eval(text, mover_white=True) is None
        assert _sanitize_comment(text) == text
