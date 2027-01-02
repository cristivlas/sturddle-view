"""Provider abstraction.

One HTTP round per `stream()` call. The provider knows nothing about
multi-turn assembly or tool execution -- those live in the coordinator.

The provider boundary is also the test mock boundary: `CannedProvider`
(text-only) and `ScriptedProvider` (text + tool_use) live in sibling
modules and let the coordinator be tested without HTTP. We do NOT mock
at the HTTP layer.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, AsyncIterator, Literal, Sequence

from ..env_utils import env_float

if TYPE_CHECKING:
    from .transcript import Transcript


ChunkKind = Literal["text", "thinking", "tool_use", "usage", "provider_output", "truncated"]

# Canonical (Anthropic-shaped) content-block type of one tool's result.
TOOL_RESULT_BLOCK = "tool_result"

# Optional key on a canonical assistant message: the round's raw output as
# the provider serialized it (a `provider_output` chunk), stored and sent
# back by the coordinator without interpretation so the provider can replay
# the round faithfully. Absent unless the provider emitted one.
PROVIDER_OUTPUT_KEY = "provider_output"

# Per-request timeout for providers' control-plane calls (model listing,
# daemon housekeeping). Streaming chat runs without a timeout.
_DEFAULT_CONTROL_TIMEOUT_S = 10.0
CONTROL_TIMEOUT_S = env_float("SV_AI_CONTROL_TIMEOUT_S", _DEFAULT_CONTROL_TIMEOUT_S)

JSON_HEADERS = {"Content-Type": "application/json"}

# Thinking controls a model takes (LLMProvider.thinking_caps).
THINKING_ADAPTIVE = "adaptive"   # on/off; the model sizes its own thinking
THINKING_EXTENDED = "extended"   # on/off + a token budget
THINKING_TOGGLE = "toggle"       # plain on/off
THINKING_NONE = "none"           # no thinking control


def thinking_entry(
    mode: str = THINKING_TOGGLE, *, always_on: bool = False, efforts: Sequence[str] = (),
) -> dict:
    """One model's entry in LLMProvider.thinking_caps().

    `always_on`: thinking can't be turned off. `efforts`: the levels the
    model takes; the list on offer leads with "" (the model's own
    default). Empty = no effort control.
    """
    return {"mode": mode, "always_on": always_on, "efforts": ["", *efforts] if efforts else []}


def model_entry(table: dict, model: str):
    """`table`'s entry for `model`, or for the longest id it extends (a dated
    "-2026-03-05" id); None when unlisted."""
    keys = [k for k in table if model == k or model.startswith(k + "-")]
    return table[max(keys, key=len)] if keys else None


def with_system_message(system: str, messages: list[dict]) -> list[dict]:
    """Chat-completions shape: the system prompt as a leading message."""
    lead = [{"role": "system", "content": system}] if system else []
    return [*lead, *messages]


@dataclass(slots=True, frozen=True)
class ProviderUsage:
    """Token accounting for one provider round.

    Field names mirror Anthropic's usage block (the canonical wire
    shape). Providers without cache accounting leave the cache fields
    at 0. `input_tokens` is the uncached remainder only -- total prompt
    size is input + cache_read + cache_creation."""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0


@dataclass(slots=True, frozen=True)
class ProviderChunk:
    """One streamed unit from a provider.

    Text / thinking: `text` carries the delta; tool_* fields stay empty.
    Tool use: `text` empty; `tool_use_id`/`tool_name`/`tool_input` describe
    the call the model wants to make. The coordinator dispatches it and
    appends a tool_result message to the next round's input -- tool_results
    flow over the wire as `messages`, not as `ProviderChunk`s, so there is
    no `tool_result` chunk kind on the read side.

    Usage: `kind="usage"` with `usage` set; emitted at most once per
    round, at stream end, carrying the round's token accounting. Ordered
    before any deferred tool_use chunk: a round's tool calls come last.

    `tool_signature` is opaque provider-side state attached to a tool_use
    that must be echoed back verbatim on the next round (Gemini's encrypted
    `thought_signature`). Empty for providers that don't use it.

    Provider output: `kind="provider_output"` with `provider_output` set;
    at most once per round, opaque to the coordinator, which stores it on
    the round's assistant message under PROVIDER_OUTPUT_KEY. Ordered before
    any tool_use, like usage.

    Truncated: `kind="truncated"`, at most once per round, before any
    tool_use: the round stopped at its output-token cap (Anthropic), or
    its thinking ran past the budget (Ollama).

    `tool_input_error` carries why a tool_use's arguments could not be
    parsed (e.g. concatenated JSON objects). When set, the coordinator skips
    dispatch and feeds back a structured error instead of aborting the turn.
    None on a well-formed call.
    """
    kind: ChunkKind
    text: str = ""
    tool_use_id: str = ""
    tool_name: str = ""
    tool_input: dict[str, Any] = field(default_factory=dict)
    tool_signature: str = ""
    tool_input_error: str | None = None
    usage: ProviderUsage | None = None
    provider_output: str = ""


Message = dict[str, Any]
# Wire-shape tool schema as sent to the provider. Canonical shape is
# Anthropic's: {name, description, input_schema}. The spec's Providers
# section locks this choice -- Ollama's provider translates to OpenAI's
# function-call format ({"type": "function", "function": {name, description, parameters}})
# on the wire. The same translation applies to tool_use blocks in
# responses and tool_result messages on the way back up.
#
# Structured ToolSpec lives in llm/tools.py; ToolRegistry.schemas()
# exports to this canonical (Anthropic) shape.
ToolWireSpec = dict[str, Any]


class LLMProvider(ABC):
    # Stable wire identity ("anthropic", "gemini", "grok", "ollama", "openai")
    # carried on usage events so the client can apply provider-specific
    # billing weights. Empty on providers without one (test doubles) --
    # the client then shows raw counts only.
    provider_name: str = ""
    # extra system-prompt rules for this provider's models; "" for none
    prompt_rules: str = ""
    # (shared rule, this provider's version) pairs swapped into the prompt
    prompt_swaps: tuple[tuple[str, str], ...] = ()
    # code mode (SV_AI_CODE) for this provider's models: False calls every
    # tool directly
    code_mode: bool = True

    def _require_api_key(self, api_key: str) -> None:
        if not api_key:
            raise RuntimeError(f"{self.provider_name}: API key not configured")

    async def _tx_request(
        self,
        transcript: "Transcript | None",
        round_index: int,
        body: dict[str, Any],
    ) -> None:
        """Capture the request body about to go on the wire.

        Centralized here so every provider's transcript story is the
        same: same event label, same null-handling, same place to extend
        when transcript schema evolves.
        """
        if transcript is not None:
            await transcript.request(round_index, body)

    async def _tx_wire(
        self,
        transcript: "Transcript | None",
        round_index: int,
        line: str,
    ) -> None:
        """Capture one raw line off the wire (parsed or not).

        Called *before* the provider attempts to parse the line, so a
        crash in parsing still leaves the byte trail behind.
        """
        if transcript is not None:
            await transcript.wire_line(round_index, line)

    @abstractmethod
    def stream(
        self,
        system: str,
        messages: list[Message],
        tools: list[ToolWireSpec] | None = None,
        *,
        transcript: "Transcript | None" = None,
        round_index: int = 0,
        thinking: bool | None = None,
        force_tool_call: bool = False,
    ) -> AsyncIterator[ProviderChunk]:
        """Run one round and stream its chunks.

        - `system`: system prompt (assembled by the coordinator).
        - `messages`: full accumulated transcript so far (user + assistant
          + tool_result messages). The provider sends this as-is to the
          wire and does not mutate it.
        - `tools`: tool schemas the model may request; None when the
          coordinator runs without tools.
        - `transcript`: optional sink for the request body and the raw
          wire bytes coming back from the model. When None, the provider
          does no transcript writes. The coordinator passes a
          NullTranscript by default so subclasses never need to null-check.
        - `round_index`: which round of the agent loop this call belongs
          to (0-based). Carried into transcript labels.
        - `thinking`: per-call override of the provider's thinking setting.
          None uses the provider default; False forces thinking off for
          this call (verifier sub-runs pass False -- the engine does the
          reasoning, so model thinking only adds latency). True is not used
          (enabling requires per-instance budget config).
        - `force_tool_call`: require the model to call a tool this round
          (verifier first rounds -- a tool-free verdict becomes structurally
          impossible instead of nudge-discouraged; the narrator round after
          a completeness nudge, so it must attempt a move). Providers translate to
          their wire shape (OpenAI-compat `tool_choice: required`);
          providers/models without support ignore it (Anthropic always
          does), and the coordinator's nudge remains the fallback. No-op
          when `tools` is empty. Ollama and Gemini drop thinking for that
          round (Ollama can force only on its thinking-off path).

        Subclasses MUST be cancel-safe -- a cancelled task on the
        consumer side must not leak provider state or HTTP connections.
        """

    async def list_models(self) -> list[str]:
        """Return the provider's available model ids.

        Default: raises NotImplementedError so unimplemented providers
        fail loud in the Settings UI (the endpoint surfaces it as a
        5xx that the client falls back from to a free-text input).
        Real providers override.
        """
        raise NotImplementedError(
            f"{type(self).__name__}.list_models is not implemented"
        )

    @property
    def model(self) -> str:
        """The model id this provider talks to; "" for stand-ins."""
        return getattr(self, "_model", "")

    async def effort_in_force(self) -> str:
        """The reasoning effort a narrator round sends; "" when none
        (thinking off, or the model's own default). Default: none."""
        return ""

    def thinking_caps(self, models: list[str]) -> dict[str, dict]:
        """Map model id -> its thinking controls (a `thinking_entry`).

        The Settings UI offers only these; a model left out gets a plain
        on/off toggle. Default: empty -- for providers that can't tell
        models apart. Call after list_models(), which is what populates
        the underlying capability data.
        """
        return {}
