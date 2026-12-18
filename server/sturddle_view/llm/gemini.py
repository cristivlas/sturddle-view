"""Google Gemini provider (OpenAI-compatible surface).

Gemini exposes an OpenAI-compatible chat-completions endpoint, so this
provider reuses the shared wire layer in `openai_compat` (translation +
SSE loop) just like Ollama. The differences are auth (a bearer API key
rather than a local daemon), the base URL, and thinking via Gemini's
`extra_body.google.thinking_config` on the compat surface.

Free-tier note: the free tier has tight per-minute / per-day request
limits. The agent loop makes one HTTP round per tool round plus one per
delegated verifier sub-run, so a single rich analysis can hit those
limits. Rate-limit errors (HTTP 429) surface through the shared error
path as a terminal done/error event -> toast, same as any other provider
failure.
"""
from __future__ import annotations

import logging
import re
from http import HTTPStatus
from typing import Any, AsyncIterator
from urllib.parse import quote

import httpx

from ..config import PROVIDER_GEMINI
from ._errors import extract_error_message
from .base import (
    CONTROL_TIMEOUT_S,
    JSON_HEADERS,
    LLMProvider,
    Message,
    ProviderChunk,
    THINKING_NONE,
    ToolWireSpec,
    model_entry,
    thinking_entry,
    with_system_message,
)
from .inline_recovery import recover_inline_tool_calls
from .openai_compat import (
    REASONING_EFFORT_KEY,
    inline_recovery_args,
    messages_anthropic_to_openai,
    stream_openai_compat,
    tools_anthropic_to_openai,
)
from .transcript import Transcript


log = logging.getLogger(__name__)


# OpenAI-compatibility base; note the trailing path includes `/openai`.
# The chat endpoint hangs off this prefix. Model listing uses the native
# base below (the compat /openai/models omits capability metadata).
DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"

# Suffix that turns the OpenAI-compat base into the native one. The native
# /v1beta/models endpoint returns `supportedGenerationMethods` per model;
# the compat /openai/models does not, so capability filtering needs this.
_OPENAI_SUFFIX = "/openai"

# Native generation method a chat model advertises. Filtering on it drops
# embedding/predict-only SKUs. (Image/tts variants also advertise it but
# still 400 on the chat surface -- see list_models for why they're kept.)
_CHAT_GENERATION_METHOD = "generateContent"

# Words in a model's description that mark it, and its whole family, as not
# for chat ("Music Generation model": lyria-4 hides lyria-3-pro-preview too).
# Whole words (or runs of them), case-insensitive.
_NON_CHAT_WORDS = frozenset({"music", "agent", "transcribe", "research", "computer use"})
_WORD_RE = re.compile(r"[a-z]+")

# Model-name parts that vary within a family: versions, dates, channels.
_VARIANT_PART_RE = re.compile(r"\d[\w.]*|preview|latest|exp(?:erimental)?")

# Native model field: a short human-readable description.
_DESCRIPTION_FIELD = "description"

# Native model names carry this prefix ("models/gemini-2.5-flash").
_NATIVE_MODEL_PREFIX = "models/"

# Native model field: whether the model supports thinking.
_THINKING_FIELD = "thinking"

# Thought summaries come back only when thinking_config asks for them
# (include_thoughts), and thinking_config can't ride with reasoning_effort,
# so the effort goes in it too: a thinking_level on Gemini 3+, a budget on
# 2.x (the budgets reasoning_effort maps each level to).
_THINKING_LEVEL_KEY = "thinking_level"
_THINKING_BUDGET_KEY = "thinking_budget"
_EFFORT_BUDGETS = {"low": 1024, "medium": 8192, "high": 24576}
_LMH = ("low", "medium", "high")
_MLMH = ("minimal", *_LMH)
# effort levels per model, from google's thinking docs
# (ai.google.dev/gemini-api/docs/thinking). a -latest alias gets the levels
# every listed model of its kind takes (flash, flash-lite, pro); unlisted
# models get no effort control.
# TODO: maybe probe unlisted models' levels via the api (costs requests/tokens)
_THINKING_LEVELS = {
    "gemini-4-carbon": _LMH,
    "gemini-4-neon": (*_LMH, "xhigh"),
    "gemini-4-hydrogen": (*_LMH, "xhigh"),
    "gemini-3.8-flash": _LMH,
    "gemini-3.6-flash": _MLMH,
    "gemini-3.5-flash-lite": _MLMH,
    "gemini-3.1-pro-preview": _LMH,
    "gemini-3.1-flash-lite": _MLMH,
    "gemini-nano-banana-3": ("minimal", "medium", "high"),
    "gemini-nano-banana-2.1": ("minimal", "medium", "high"),
    "gemini-3.1-flash-lite-image": ("minimal", "high"),
    "gemini-3-flash-preview": _MLMH,
    "gemini-3-pro-preview": ("low", "high"),
    "gemini-robotics-er-2-preview": _MLMH,
    "gemini-2.5-flash": _LMH,
    "gemini-2.5-pro": _LMH,
    "gemini-2.5-flash-lite": _LMH,
}
_FIRST_LEVEL_VERSION = 3.0
# Only 2.5 models turn thinking off ("none"); 2.5 Pro and 3+ can't.
_OFF_VERSION = 2.5
_OFF_EFFORT = "none"
# Turning thinking on needs a level where the default may be off (2.5 Flash-Lite).
_ON_EFFORT = "low"
_ALWAYS_ON_PREFIX = "gemini-2.5-pro"
_VERSION_RE = re.compile(r"^gemini-(\d+(?:\.\d+)?)-")
# gemini-*-latest aliases track the newest family.
_ALIAS_RE = re.compile(r"^gemini-(.*)-latest$")
# Requested thoughts stream inline in the content, wrapped in these.
_THOUGHT_OPEN = "<thought>"
_THOUGHT_CLOSE = "</thought>"


def _version(model: str) -> float | None:
    """Gemini family version from the id; None for non-Gemini ids."""
    m = _VERSION_RE.match(model)
    if m:
        return float(m.group(1))
    return _FIRST_LEVEL_VERSION if _ALIAS_RE.match(model) else None


def _always_thinks(model: str) -> bool:
    v = _version(model)
    return v is not None and (v >= _FIRST_LEVEL_VERSION or model.startswith(_ALWAYS_ON_PREFIX))


def _turns_off(model: str) -> bool:
    return _version(model) == _OFF_VERSION and not _always_thinks(model)


def _kind(model: str) -> str | None:
    """gemini-3-flash-preview -> flash; None for an unversioned id."""
    m = _VERSION_RE.match(model)
    return model[m.end():].removesuffix("-preview") if m else None


def _levels(model: str) -> tuple[str, ...]:
    """effort levels `model` takes; () when the docs don't list it."""
    alias = _ALIAS_RE.match(model)
    if alias:
        sets = [v for k, v in _THINKING_LEVELS.items() if _kind(k) == alias.group(1)]
        return tuple(lvl for lvl in sets[0] if all(lvl in v for v in sets)) if sets else ()
    return model_entry(_THINKING_LEVELS, model) or ()


def _effort_config(model: str, effort: str) -> dict:
    """thinking_config's effort part; empty for the model's default."""
    if not effort:
        return {}
    v = _version(model)
    if v is not None and v < _FIRST_LEVEL_VERSION:
        return {_THINKING_BUDGET_KEY: _EFFORT_BUDGETS[effort]}
    return {_THINKING_LEVEL_KEY: effort}


def _held_prefix(buf: str, tag: str) -> int:
    """Length of the longest suffix of `buf` that starts `tag`."""
    for n in range(min(len(buf), len(tag) - 1), 0, -1):
        if tag.startswith(buf[-n:]):
            return n
    return 0


async def _split_thoughts(inner: AsyncIterator[ProviderChunk]) -> AsyncIterator[ProviderChunk]:
    """Turn <thought>...</thought> spans of the text into thinking chunks."""
    buf = ""
    in_thought = False

    def piece(text: str) -> ProviderChunk:
        return ProviderChunk(kind="thinking" if in_thought else "text", text=text)

    async for chunk in inner:
        if chunk.kind != "text":
            if buf:
                yield piece(buf)
                buf = ""
            yield chunk
            continue
        buf += chunk.text
        while True:
            tag = _THOUGHT_CLOSE if in_thought else _THOUGHT_OPEN
            i = buf.find(tag)
            if i < 0:
                break
            if i:
                yield piece(buf[:i])
            buf = buf[i + len(tag):]
            in_thought = not in_thought
        hold = _held_prefix(buf, tag)
        if len(buf) > hold:
            yield piece(buf[:len(buf) - hold])
            buf = buf[len(buf) - hold:]
    if buf:
        yield piece(buf)


def _model_id(model: dict) -> str:
    return model["name"].removeprefix(_NATIVE_MODEL_PREFIX)


def _model_family(model_id: str) -> tuple[str, ...]:
    """The name parts a family's versions share: gemini-3.5-transcribe and
    gemini-transcribe-1 -> (gemini, transcribe)."""
    return tuple(p for p in model_id.lower().split("-") if not _VARIANT_PART_RE.fullmatch(p))


def _non_chat_families(models: list[dict]) -> dict[tuple[str, ...], tuple[str, str]]:
    """Families of the models whose description has a _NON_CHAT_WORDS word,
    each with the first such model and its word."""
    out = {}
    for m in models:
        if (word := _non_chat_word(m)) and (family := _model_family(_model_id(m))):
            out.setdefault(family, (_model_id(m), word))
    return out


def _non_chat_word(model: dict) -> str | None:
    """A _NON_CHAT_WORDS entry in the model's description, if any."""
    text = " " + " ".join(_WORD_RE.findall(str(model.get(_DESCRIPTION_FIELD) or "").lower())) + " "
    return min((w for w in _NON_CHAT_WORDS if f" {w} " in text), default=None)


def _blocked_why(model: dict, blocked: dict[tuple[str, ...], tuple[str, str]]) -> str | None:
    """Why `model` is hidden: its description, or its family being a blocked
    one or extending one (lyria-pro of lyria); None when it is not."""
    if word := _non_chat_word(model):
        return f'described as "{word}"'
    family = _model_family(_model_id(model))
    for b, (flagged, word) in blocked.items():
        if family[:len(b)] == b:
            return f'family of {flagged}, described as "{word}"'
    return None


class GeminiProvider(LLMProvider):
    provider_name = PROVIDER_GEMINI

    def __init__(
        self,
        api_key: str,
        model: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        thinking_enabled: bool = False,
        thinking_effort: str = "",
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._base_url = base_url.rstrip("/")
        self._thinking_enabled = thinking_enabled
        self._thinking_effort = thinking_effort
        # Listed models reporting no thinking support (list_models).
        self._no_thinking: set[str] = set()

    def _auth_headers(self) -> dict[str, str]:
        # Compat surface (chat/completions) takes OpenAI-style Bearer auth.
        return {"Authorization": f"Bearer {self._api_key}", **JSON_HEADERS}

    def _native_headers(self) -> dict[str, str]:
        # Native surface (/v1beta/models) rejects Bearer with 401; it wants
        # the key in x-goog-api-key.
        return {"x-goog-api-key": self._api_key, **JSON_HEADERS}

    def _native_base(self) -> str:
        """Native API base (drops the `/openai` compat suffix). Model
        listing uses it because the compat surface omits the capability
        metadata needed to filter chat-usable models."""
        if self._base_url.endswith(_OPENAI_SUFFIX):
            return self._base_url[: -len(_OPENAI_SUFFIX)]
        return self._base_url

    async def list_models(self) -> list[str]:
        """Native /models, kept to those advertising `generateContent`.

        Drops embedding/predict SKUs, and the families of models whose
        description names a non-chat use (_NON_CHAT_WORDS). Image/tts
        variants stay (they also advertise it but 400 on chat -- no
        metadata distinguishes them). Raises on auth/network failure so
        the UI falls back to free-text entry.
        """
        self._require_api_key(self._api_key)
        url = f"{self._native_base()}/models"
        models: list[dict] = []
        page = ""
        seen_pages: set[str] = set()
        async with httpx.AsyncClient(timeout=CONTROL_TIMEOUT_S) as client:
            # every page first: a family is flagged by any of its members
            while True:
                page_url = f"{url}?pageToken={quote(page)}" if page else url
                resp = await client.get(page_url, headers=self._native_headers())
                if resp.status_code != HTTPStatus.OK:
                    raise RuntimeError(
                        f"{PROVIDER_GEMINI} /models returned {resp.status_code}: "
                        f"{extract_error_message(resp.text)}"
                    )
                body = resp.json()
                models += [
                    m for m in body.get("models") or [] if isinstance(m, dict) and m.get("name")
                ]
                page = body.get("nextPageToken") or ""
                if not page or page in seen_pages:  # a repeated token would loop forever
                    break
                seen_pages.add(page)
        blocked = _non_chat_families(models)
        ids: list[str] = []
        hidden: dict[str, str] = {}
        for m in models:
            # Strip the native prefix so the dropdown shows bare ids the
            # chat endpoint also accepts.
            model_id = _model_id(m)
            methods = m.get("supportedGenerationMethods") or []
            if _CHAT_GENERATION_METHOD not in methods:
                hidden[model_id] = f"no {_CHAT_GENERATION_METHOD}"
                continue
            if why := _blocked_why(m, blocked):
                hidden[model_id] = why
                continue
            ids.append(model_id)
            # An absent field says nothing; only an explicit false counts.
            if m.get(_THINKING_FIELD) is False:
                self._no_thinking.add(model_id)
        for model_id, why in sorted(hidden.items()):
            log.info("%s: hiding %s: %s", PROVIDER_GEMINI, model_id, why)
        return sorted(set(ids))

    def _effort(self, thinks: bool) -> str:
        """The effort a call that `thinks` sends; "" for the model's default."""
        if not thinks:
            return ""
        if self._thinking_effort in _levels(self._model):
            return self._thinking_effort
        return _ON_EFFORT if _turns_off(self._model) else ""

    async def effort_in_force(self) -> str:
        return self._effort(self._thinking_enabled or _always_thinks(self._model))

    def thinking_caps(self, models: list[str]) -> dict[str, dict]:
        return {
            m: thinking_entry(THINKING_NONE) if m in self._no_thinking
            else thinking_entry(always_on=_always_thinks(m), efforts=_levels(m))
            for m in models
        }

    def stream(
        self,
        system: str,
        messages: list[Message],
        tools: list[ToolWireSpec] | None = None,
        *,
        transcript: Transcript | None = None,
        round_index: int = 0,
        thinking: bool | None = None,
        force_tool_call: bool = False,
    ) -> AsyncIterator[ProviderChunk]:
        self._require_api_key(self._api_key)

        body: dict[str, Any] = {
            "model": self._model,
            "messages": with_system_message(system, messages_anthropic_to_openai(messages)),
            "stream": True,
            # Ask for the usage-bearing final chunk (token accounting for
            # the UI; also reveals Gemini's implicit-cache hits via
            # prompt_tokens_details.cached_tokens).
            "stream_options": {"include_usage": True},
        }
        forced = force_tool_call and bool(tools)
        if tools:
            body["tools"] = tools_anthropic_to_openai(tools)
            if forced:
                # OpenAI-compat spelling of "must call a tool this round"
                # (verifier first rounds, nudged narrator round). See LLMProvider.stream().
                body["tool_choice"] = "required"
        # `thinking=False` forces it off for this call (verifier sub-runs),
        # and so does a forced tool call (forcing is unverified with
        # reasoning on); a model that always thinks then keeps only its
        # effort, without the thoughts.
        always = _always_thinks(self._model)
        shows = thinking is not False and not forced and (self._thinking_enabled or always)
        config = _effort_config(self._model, self._effort(shows or always))
        if shows:
            config["include_thoughts"] = True
        if config:
            body["extra_body"] = {"google": {"thinking_config": config}}
        elif _turns_off(self._model):
            # off has to be asked for: 2.5 Flash thinks by default
            body[REASONING_EFFORT_KEY] = _OFF_EFFORT

        inner = stream_openai_compat(
            self,
            url=f"{self._base_url}/chat/completions",
            body=body,
            headers=self._auth_headers(),
            error_label=PROVIDER_GEMINI,
            transcript=transcript,
            round_index=round_index,
        )
        # Reuse the same inline-tool-call recovery as Ollama: free-tier
        # flash models occasionally emit tool calls as prose. Inert when
        # the model behaves.
        if shows:
            inner = _split_thoughts(inner)
        tool_names, tool_schemas = inline_recovery_args(tools)
        return recover_inline_tool_calls(
            inner, tool_names=tool_names, tool_schemas=tool_schemas,
        )
