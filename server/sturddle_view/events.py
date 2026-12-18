"""Typed event bus.

All live activity (engine info, board updates, clock ticks, tournament
standings, AI analysis stream) flows through this bus. Clients consume
it via WebSocket.
"""
from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Literal


# Stable for the lifetime of this process. Emitted on every outgoing
# event so the client can detect a server restart and reload, dropping
# stale UI state (view-mode cursor, dismissed toasts, edit drafts) that
# the new server session can't possibly honor.
SESSION_EPOCH = uuid.uuid4().hex


# Event-kind string constants. Emitters reference these rather than raw
# literals so a typo is a NameError, not a silently dropped event. The
# `EventKind` Literal below is kept in lockstep with these (Literal can't
# take runtime values, so it can't be derived) -- the wire-protocol enum
# the client switches on.
EVT_ENGINE_INFO = "engine_info"
EVT_ENGINE_SEARCH_START = "engine_search_start"
EVT_UCI_LOG = "uci_log"
EVT_BOARD_UPDATE = "board_update"
EVT_CLOCK_TICK = "clock_tick"
EVT_GAME_RESULT = "game_result"
EVT_TOURNAMENT_UPDATE = "tournament_update"
EVT_TOURNAMENT_STATUS = "tournament_status"
EVT_AI_INFO = "ai_info"
EVT_AI_THINKING = "ai_thinking"
EVT_AI_TOOL_CALL = "ai_tool_call"
EVT_AI_TOOL_CALL_FAILED = "ai_tool_call_failed"
EVT_AI_TOOL_CALL_COMPLETE = "ai_tool_call_complete"
EVT_AI_RECOMMENDATION = "ai_recommendation"
EVT_AI_POSITION_NOTE = "ai_position_note"
EVT_AI_OPENING_LINKS = "ai_opening_links"
EVT_AI_USAGE = "ai_usage"
# The turn's model and the reasoning effort it sends (payload: model, effort).
EVT_AI_TURN_INFO = "ai_turn_info"
EVT_SYSTEM = "system"
# A non-loopback client completed the /auth handshake (phone scanned the QR).
EVT_REMOTE_CONNECTED = "remote_connected"


EventKind = Literal[
    "engine_info",
    "engine_search_start",
    "uci_log",
    "board_update",
    "clock_tick",
    "game_result",
    "tournament_update",
    "tournament_status",
    "ai_info",
    "ai_thinking",
    "ai_tool_call",
    "ai_tool_call_failed",
    "ai_tool_call_complete",
    "ai_recommendation",
    "ai_position_note",
    "ai_opening_links",
    "ai_usage",
    "ai_turn_info",
    "system",
    "remote_connected",
]


# Envelope field names for the serialized event sent over the WS and for
# the tournament-history dicts that mirror that shape. Producers (ws.py,
# orchestrator) and consumers (tournaments API, replay buffer) share these
# so the wrapper shape can't drift between them.
ENVELOPE_KIND = "kind"
ENVELOPE_PAYLOAD = "payload"
ENVELOPE_GAME_ID = "game_id"
ENVELOPE_SESSION_EPOCH = "session_epoch"


@dataclass(slots=True)
class Event:
    kind: EventKind
    payload: dict[str, Any] = field(default_factory=dict)
    game_id: str | None = None


class EventBus:
    """In-process pub/sub. Each subscriber gets its own bounded queue."""

    def __init__(self, queue_size: int = 1024) -> None:
        self._subscribers: set[asyncio.Queue[Event]] = set()
        self.queue_size = queue_size
        self._lock = asyncio.Lock()
        self._observers: list[Callable[[Event], None]] = []

    def observe(self, fn: Callable[[Event], None]) -> None:
        """Run `fn` on every publish, synchronously, before any queue sees it."""
        self._observers.append(fn)

    async def subscribe(self) -> asyncio.Queue[Event]:
        q: asyncio.Queue[Event] = asyncio.Queue(maxsize=self.queue_size)
        async with self._lock:
            self._subscribers.add(q)
        return q

    async def unsubscribe(self, q: asyncio.Queue[Event]) -> None:
        async with self._lock:
            self._subscribers.discard(q)

    async def publish(self, event: Event) -> None:
        for fn in self._observers:
            fn(event)
        async with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                # Slow consumer: drop oldest, push new. Observability gap is acceptable;
                # blocking the publisher is not.
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    q.put_nowait(event)
                except asyncio.QueueFull:
                    pass
