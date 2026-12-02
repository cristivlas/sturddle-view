"""Eval margin bands: one table for the AI playbook and the analysis verdict."""
from __future__ import annotations

import chess

from ..env_utils import env_int
from .results import SIDE_BLACK, SIDE_WHITE
from .score import SCORE_CP, SCORE_MATE

MARGIN_LOST = "lost"
MARGIN_HOPELESS = "hopeless"
MARGIN_LOSING = "losing"
MARGIN_WORSE = "worse"
MARGIN_SLIGHTLY_WORSE = "slightly_worse"
MARGIN_EVEN = "even"
MARGIN_SLIGHTLY_BETTER = "slightly_better"
MARGIN_BETTER = "better"
MARGIN_WINNING = "winning"
MARGIN_DECISIVE = "decisive"
MARGIN_CRUSHING = "crushing"

# band floors, centipawns from our side; behind mirrors them
_DEFAULT_SLIGHT_CP = 30
_DEFAULT_CLEAR_CP = 70
_DEFAULT_WINNING_CP = 150
_DEFAULT_DECISIVE_CP = 300
# the playbook's convert / resign notes; mate scores map here
_DEFAULT_RESIGN_CP = 900
SLIGHT_CP = env_int("SV_MARGIN_SLIGHT_CP", _DEFAULT_SLIGHT_CP)
CLEAR_CP = env_int("SV_MARGIN_CLEAR_CP", _DEFAULT_CLEAR_CP)
WINNING_CP = env_int("SV_MARGIN_WINNING_CP", _DEFAULT_WINNING_CP)
DECISIVE_CP = env_int("SV_MARGIN_DECISIVE_CP", _DEFAULT_DECISIVE_CP)
RESIGN_CP = env_int("SV_MARGIN_RESIGN_CP", _DEFAULT_RESIGN_CP)

_BANDS = (
    (RESIGN_CP, MARGIN_CRUSHING, MARGIN_LOST),
    (DECISIVE_CP, MARGIN_DECISIVE, MARGIN_HOPELESS),
    (WINNING_CP, MARGIN_WINNING, MARGIN_LOSING),
    (CLEAR_CP, MARGIN_BETTER, MARGIN_WORSE),
    (SLIGHT_CP, MARGIN_SLIGHTLY_BETTER, MARGIN_SLIGHTLY_WORSE),
)

MARGIN_WORDS = {
    MARGIN_LOST: "lost",
    MARGIN_HOPELESS: "lost",
    MARGIN_LOSING: "losing",
    MARGIN_WORSE: "clearly worse",
    MARGIN_SLIGHTLY_WORSE: "slightly worse",
    MARGIN_SLIGHTLY_BETTER: "slightly better",
    MARGIN_BETTER: "clearly better",
    MARGIN_WINNING: "winning",
    MARGIN_DECISIVE: "completely winning",
    MARGIN_CRUSHING: "completely winning",
}
_EVEN_STANDING = "the position is about equal"
YOU = "you"
SIDE_WORDS = {chess.WHITE: SIDE_WHITE.capitalize(), chess.BLACK: SIDE_BLACK.capitalize()}


def margin_tag(cp_ours: int) -> str:
    for floor, ahead, behind in _BANDS:
        if cp_ours >= floor:
            return ahead
        if cp_ours <= -floor:
            return behind
    return MARGIN_EVEN


def standing(margin: str, subject: str) -> str:
    """'White is winning' / 'you are slightly worse' / 'the position is about equal'."""
    if margin == MARGIN_EVEN:
        return _EVEN_STANDING
    verb = "are" if subject == YOU else "is"
    return f"{subject} {verb} {MARGIN_WORDS[margin]}"


def verdict(score: dict, pov: chess.Color) -> str:
    """'White is winning.' / 'Black mates in 3.'; empty for mate 0."""
    mate = score.get(SCORE_MATE)
    value = mate or score.get(SCORE_CP)
    if value is None:
        return ""
    leader = pov if value > 0 else not pov
    if mate:
        return f"{SIDE_WORDS[leader]} mates in {abs(mate)}."
    text = standing(margin_tag(abs(value)), SIDE_WORDS[leader])
    return f"{text[0].upper()}{text[1:]}."
