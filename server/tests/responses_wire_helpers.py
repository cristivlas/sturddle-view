"""Fake HTTP for the Responses API providers' wire tests (OpenAI, Grok).

Model listing uses each provider module's own httpx, the stream
openai_compat's.
"""
from __future__ import annotations

import json
from typing import AsyncIterator

from sturddle_view.llm import openai_compat as openai_compat_mod


TOOLS = [{"name": "analyze", "description": "d", "input_schema": {"type": "object"}}]


class _FakeResponse:
    def __init__(self, status_code: int, body: dict | str = "") -> None:
        self.status_code = status_code
        self._body = body

    def json(self) -> dict:
        assert isinstance(self._body, dict)
        return self._body

    @property
    def text(self) -> str:
        return self._body if isinstance(self._body, str) else json.dumps(self._body)


class _FakeGetClient:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response
        self.last_url: str | None = None
        self.last_headers: dict | None = None

    async def __aenter__(self) -> "_FakeGetClient":
        return self

    async def __aexit__(self, *args) -> None:
        return

    async def get(self, url: str, *, headers: dict | None = None) -> _FakeResponse:
        self.last_url = url
        self.last_headers = headers
        return self._response


def _install_get(monkeypatch, module, response: _FakeResponse) -> _FakeGetClient:
    client = _FakeGetClient(response)

    class _ShimHttpx:
        AsyncClient = lambda *a, **kw: client  # noqa: E731

    monkeypatch.setattr(module, "httpx", _ShimHttpx)
    return client


class _CapturingStreamClient:
    last_body: dict | None = None
    last_url: str | None = None
    last_headers: dict | None = None

    async def __aenter__(self) -> "_CapturingStreamClient":
        return self

    async def __aexit__(self, *args) -> None:
        return

    def stream(self, method, url, *, json=None, headers=None):
        type(self).last_body = json
        type(self).last_url = url
        type(self).last_headers = headers
        return _StreamCM()


class _StreamResponse:
    status_code = 200
    lines: list[str] = []

    async def aiter_lines(self) -> AsyncIterator[str]:
        for line in type(self).lines:
            yield line


class _StreamCM:
    response_cls: type[_StreamResponse] = _StreamResponse

    async def __aenter__(self) -> _StreamResponse:
        return type(self).response_cls()

    async def __aexit__(self, *args) -> None:
        return


def _sse(*events: dict) -> list[str]:
    lines: list[str] = []
    for e in events:
        lines += [f"event: {e['type']}", f"data: {json.dumps(e)}", ""]
    return lines


_HI = {"type": "response.output_text.delta", "delta": "hi"}
_COMPLETED = {"type": "response.completed", "response": {}}


def _install_stream(monkeypatch, *events: dict, terminal: dict | None = _COMPLETED) -> type[_CapturingStreamClient]:
    body = events or (_HI,)
    _StreamResponse.lines = _sse(*body, *([terminal] if terminal else []))

    class _ShimHttpx:
        AsyncClient = lambda *a, **kw: _CapturingStreamClient()  # noqa: E731

    monkeypatch.setattr(openai_compat_mod, "httpx", _ShimHttpx)
    return _CapturingStreamClient


async def _drain(provider, **kw) -> list:
    return [c async for c in provider.stream(system="SYS", messages=[], **kw)]


def _item_done(item: dict, output_index: int | None = None) -> dict:
    evt = {"type": "response.output_item.done", "item": item}
    if output_index is not None:
        evt["output_index"] = output_index
    return evt


def _call(call_id: str, args: str = "{}") -> dict:
    return {"type": "function_call", "call_id": call_id, "name": "analyze", "arguments": args}
