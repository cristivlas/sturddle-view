"""LLM provider abstractions for AI analysis & commentary.

Five real providers (Anthropic, OpenAI, Gemini, Grok, Ollama) and two
test doubles (CannedProvider, ScriptedProvider) that serve as the
provider-level mock boundary so the coordinator can be tested without
HTTP.
"""
from __future__ import annotations

from ._errors import ContextFull
from .base import LLMProvider, Message, ProviderChunk, ProviderUsage, ToolWireSpec
from .canned import CannedProvider
from .markdown_strip import strip_markdown_stream
from .openai_compat import TOOL_SIGNATURE_KEY
from .playbook import render_playbook, structural_playbook
from .prompts import (
    BOOK_REPLY_GUIDANCE,
    COACH_MODE,
    COMMENTATOR_MODE,
    HARNESS_TAG,
    OPENING_PHASE_GUIDANCE,
    PLAYBOOK_LEAD,
    PromptMode,
    assemble_system_prompt,
    build_position_data,
    split_narrator_steers,
    turn_request,
)
from .scripted import ScriptedProvider
from .tools import ToolRegistry, ToolSpec, UnknownToolError
from .transcript import (
    NullTranscript,
    Transcript,
    open_transcript,
    transcript_enabled,
)

__all__ = [
    "ContextFull",
    "LLMProvider",
    "Message",
    "ProviderChunk",
    "ProviderUsage",
    "PromptMode",
    "BOOK_REPLY_GUIDANCE",
    "COACH_MODE",
    "COMMENTATOR_MODE",
    "HARNESS_TAG",
    "OPENING_PHASE_GUIDANCE",
    "PLAYBOOK_LEAD",
    "render_playbook",
    "structural_playbook",
    "TOOL_SIGNATURE_KEY",
    "ToolWireSpec",
    "CannedProvider",
    "ScriptedProvider",
    "ToolRegistry",
    "ToolSpec",
    "UnknownToolError",
    "assemble_system_prompt",
    "build_position_data",
    "split_narrator_steers",
    "turn_request",
    "strip_markdown_stream",
    "Transcript",
    "NullTranscript",
    "open_transcript",
    "transcript_enabled",
]
