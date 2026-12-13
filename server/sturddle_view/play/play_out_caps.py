"""play_out caps per turn: ideas, the model's own moves per idea, the eval
drop that fails a step, and each step's depth. Own module so the prompts
can name them without importing the tools.

The module consts are the fallbacks when no settings are wired; at run
time the caps come from Settings (`play_out_caps`). Texts naming a cap
carry a slot that `render_caps` fills with the current value, so the
model always reads the caps in force.
"""
from __future__ import annotations

from dataclasses import dataclass

from ..config import (
    AI_MAX_IDEAS_KEY,
    AI_PLAY_OUT_DEPTH_KEY,
    AI_PLAY_OUT_MARGIN_KEY,
    AI_PLAY_OUT_MAX_MOVES_KEY,
    _DEFAULT_AI_MAX_IDEAS,
    _DEFAULT_AI_PLAY_OUT_DEPTH,
    _DEFAULT_AI_PLAY_OUT_MARGIN,
    _DEFAULT_AI_PLAY_OUT_MAX_MOVES,
)
from ..env_utils import env_int

MAX_IDEAS = env_int("SV_AI_MAX_IDEAS", _DEFAULT_AI_MAX_IDEAS, min_value=1)
PLAY_OUT_MAX_MOVES = env_int("SV_AI_PLAY_OUT_MAX_MOVES", _DEFAULT_AI_PLAY_OUT_MAX_MOVES, min_value=1)
PLAY_OUT_MARGIN_CP = env_int("SV_AI_PLAY_OUT_MARGIN", _DEFAULT_AI_PLAY_OUT_MARGIN)
PLAY_OUT_DEPTH = env_int("SV_AI_PLAY_OUT_DEPTH", _DEFAULT_AI_PLAY_OUT_DEPTH, min_value=1)

MAX_IDEAS_SLOT = "{max_ideas}"
MAX_MOVES_SLOT = "{play_out_max_moves}"
MARGIN_SLOT = "{play_out_margin}"


@dataclass(frozen=True)
class PlayOutCaps:
    max_ideas: int = MAX_IDEAS
    max_moves: int = PLAY_OUT_MAX_MOVES
    margin_cp: int = PLAY_OUT_MARGIN_CP
    depth: int = PLAY_OUT_DEPTH


def play_out_caps(settings) -> PlayOutCaps:
    """The caps in `settings`; the module consts where unset or None."""
    def read(attr: str, fallback: int) -> int:
        value = getattr(settings, attr, None) if settings is not None else None
        return value if isinstance(value, int) else fallback

    return PlayOutCaps(
        max_ideas=read(AI_MAX_IDEAS_KEY, MAX_IDEAS),
        max_moves=read(AI_PLAY_OUT_MAX_MOVES_KEY, PLAY_OUT_MAX_MOVES),
        margin_cp=read(AI_PLAY_OUT_MARGIN_KEY, PLAY_OUT_MARGIN_CP),
        depth=read(AI_PLAY_OUT_DEPTH_KEY, PLAY_OUT_DEPTH),
    )


def render_caps(text: str, caps: PlayOutCaps) -> str:
    """`text` with its cap slots filled."""
    return (
        text.replace(MAX_IDEAS_SLOT, str(caps.max_ideas))
        .replace(MAX_MOVES_SLOT, str(caps.max_moves))
        .replace(MARGIN_SLOT, str(caps.margin_cp))
    )
