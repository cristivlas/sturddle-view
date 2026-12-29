"""Tool registry: structured tool specs + dispatch lookup.

The coordinator owns the multi-turn agent loop; this module owns the
name -> (schema, callable) mapping it consults each round. Two surfaces:

- `register(spec, fn)`: tool implementations register themselves
  (typically at app construction time).
- `schemas()`: produces the `tools=[...]` payload providers send on the
  wire. Anthropic-flavored shape (`{name, description, input_schema}`);
  Ollama's provider translates to OpenAI on the wire.

Tool callables are async with the shape:
    `async def tool(input: dict, *, cancel_token) -> dict`
The `cancel_token` is per call (see cancel.py).
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Awaitable, Callable

from ..error_detail import ERROR_KEY
from .base import ToolWireSpec

_TYPE_KEY = "type"
_DESCRIPTION_KEY = "description"
_REQUIRED_KEY = "required"
_PROPERTIES_KEY = "properties"
_STRING_TYPE = "string"

# Result keys shared by every tool and the dispatcher: the tool's name
# on dispatcher errors, the human-readable detail beside an error code.
TOOL_NAME_KEY = "name"
DETAIL_KEY = "detail"

# Error codes several tools, or the dispatcher, return.
NO_LIVE_POSITION_ERROR = "no_live_position"
INVALID_INPUT_ERROR = "invalid_input"
UNKNOWN_TOOL_ERROR = "unknown_tool"
TOOL_FAILED_ERROR = "tool_failed"
MALFORMED_TOOL_ARGUMENTS_ERROR = "malformed_tool_arguments"


def object_schema(
    properties: dict[str, Any], required: list[str] | None = None,
) -> dict[str, Any]:
    """A tool's JSON Schema input: an object with these properties.
    ``required`` is left out of the schema when None."""
    schema: dict[str, Any] = {_TYPE_KEY: "object", _PROPERTIES_KEY: properties}
    if required is not None:
        schema[_REQUIRED_KEY] = required
    return schema


def tool_error(kind: str, detail: str | None = None) -> dict[str, Any]:
    """A failed tool result: `{error: kind}`, plus `detail` when given."""
    out: dict[str, Any] = {ERROR_KEY: kind}
    if detail is not None:
        out[DETAIL_KEY] = detail
    return out


def string_prop(description: str) -> dict[str, Any]:
    return {_TYPE_KEY: _STRING_TYPE, _DESCRIPTION_KEY: description}


def integer_prop(description: str) -> dict[str, Any]:
    return {_TYPE_KEY: "integer", _DESCRIPTION_KEY: description}


def string_list_prop(description: str) -> dict[str, Any]:
    return {
        _TYPE_KEY: "array",
        "items": {_TYPE_KEY: _STRING_TYPE},
        _DESCRIPTION_KEY: description,
    }


class UnknownToolError(KeyError):
    """Raised when the agent loop requests a tool name not in the
    registry. The runner converts this to a structured tool_result so
    the model can recover instead of crashing the turn."""


@dataclass(slots=True, frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    # Post-call usage guidance, lazy-loaded on first tool call per turn.
    # See docs/ai-analysis-spec.md sec. Skills layer. None = no card injected.
    card: str | None = None
    # Properties merged into input_schema each time schemas() is built, for
    # args that exist only under live conditions (analyze's `lines`).
    extra_properties: Callable[[], dict[str, Any]] | None = None
    # the result's shape; set = callable only from run_script in code mode
    returns: str | None = None
    # code mode: usage notes for a script's calls, in place of the card;
    # "" when the rules and description already say it all
    script_note: str | None = None
    # code mode: the description minus what `returns` already says
    script_description: str | None = None

    def wire_schema(self) -> dict[str, Any]:
        extra = self.extra_properties() if self.extra_properties else None
        if not extra:
            return self.input_schema
        props = {**self.input_schema[_PROPERTIES_KEY], **extra}
        return {**self.input_schema, _PROPERTIES_KEY: props}


# Forward reference for the cancel token; concrete class lives in
# llm/cancel.py. Typed as Any here to avoid a back-import that would
# couple the two modules.
ToolCallable = Callable[..., Awaitable[dict[str, Any]]]


class ToolRegistry:
    def __init__(self, render: Callable[[str], str] | None = None) -> None:
        # Insertion-ordered dict so schemas() output is stable across
        # calls -- the tool block the model sees doesn't reshuffle.
        self._tools: dict[str, tuple[ToolSpec, ToolCallable]] = {}
        # fills the live values into the texts the model reads (see
        # play_out_caps.render_caps); applied on every read
        self._render = render

    def render(self, text: str) -> str:
        return self._render(text) if self._render else text

    def _rendered(self, spec: ToolSpec) -> ToolSpec:
        if not self._render:
            return spec
        card = self._render(spec.card) if spec.card else spec.card
        script = spec.script_description
        return replace(
            spec, description=self._render(spec.description), card=card,
            script_description=self._render(script) if script else script,
        )

    def register(self, spec: ToolSpec, fn: ToolCallable) -> None:
        if spec.name in self._tools:
            raise ValueError(f"tool already registered: {spec.name}")
        self._tools[spec.name] = (spec, fn)

    def get(self, name: str) -> ToolCallable:
        try:
            return self._tools[name][1]
        except KeyError as e:
            raise UnknownToolError(name) from e

    def spec(self, name: str) -> ToolSpec:
        try:
            return self._rendered(self._tools[name][0])
        except KeyError as e:
            raise UnknownToolError(name) from e

    def schemas(self) -> list[ToolWireSpec]:
        return [
            {
                TOOL_NAME_KEY: spec.name,
                _DESCRIPTION_KEY: self.render(spec.description),
                "input_schema": spec.wire_schema(),
            }
            for spec, _ in self._tools.values()
        ]

    def names(self) -> list[str]:
        return list(self._tools.keys())

    def without(self, names: set[str]) -> ToolRegistry:
        """A copy minus `names`, same order and renderer."""
        out = ToolRegistry(render=self._render)
        out._tools = {k: v for k, v in self._tools.items() if k not in names}
        return out

    def specs(self) -> list[ToolSpec]:
        return [self._rendered(spec) for spec, _ in self._tools.values()]

    def script_specs(self) -> list[ToolSpec]:
        """the tools that give a result shape: script-only in code mode"""
        return [spec for spec in self.specs() if spec.returns]
