# pyright: basic
"""A model's words that arrive together, handed to its SDK as one event.

A model sends an event per word, and an SDK, and LangChain above it, build and check several objects for each, however
short it is: with LangChain about half of what a busy query process does for an answer. ``join_texts`` puts a reader
before them that makes one event of neighbours that differ in nothing but the text they add. Everything else a provider
sends stays as it is and where it is."""

from __future__ import annotations

import itertools
import json
from collections.abc import AsyncIterator, Iterator
from typing import Any, override

import httpx

__all__ = ["join_texts"]

_END = b"\n\n"
#: Differ from event to event and say nothing about the text: padding, a running number, a gateway's (Bifrost) timings.
_NO_MATTER = ("obfuscation", "sequence_number", "extra_fields")
#: The names a delta gives the text it adds: OpenAI's and those of compatible servers, then Anthropic's.
_TEXTS = ("content", "reasoning_content", "text", "thinking", "partial_json")


def join_texts(client: object) -> None:
    """Read the event streams an httpx async client receives this way; anything else is left alone."""
    if isinstance(client, httpx.AsyncClient) and _read_joined not in client.event_hooks["response"]:
        client.event_hooks["response"].append(_read_joined)


async def _read_joined(response: httpx.Response) -> None:
    kind, packed = response.headers.get("content-type", ""), response.headers.get("content-encoding")
    if kind.startswith("text/event-stream") and not packed and isinstance(response.stream, httpx.AsyncByteStream):
        response.stream = _Joined(response.stream)


class _Joined(httpx.AsyncByteStream):
    def __init__(self, stream: httpx.AsyncByteStream) -> None:
        self._stream = stream

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        start: list[bytes] = []  # of an event whose end is still to come: each block is searched once, it can be megabytes
        async for block in self._stream:
            if not block:
                continue
            ends = _END in (start[-1][-1:] + block if start else block)
            start.append(block)
            if b"\r" in block:  # other line ends, which no provider is known to send: all as it came
                yield b"".join(start)
                start = []
            elif ends:
                whole, _, rest = b"".join(start).rpartition(_END)
                start = [rest] if rest else []
                events = whole.split(_END)
                yield b"".join(event + _END for event in _joined(events)) if len(events) > 1 else whole + _END
        if start:
            yield b"".join(start)

    @override
    async def aclose(self) -> None:
        await self._stream.aclose()


def _joined(events: list[bytes]) -> Iterator[bytes]:
    for _, run in itertools.groupby(map(_apart, events), key=lambda event: event[0]):
        (_, first, text), *others = run
        if others:
            name, _, data = first.partition(b"data:")
            event = json.loads(data.decode("utf-8"))
            holder, key = _place_of_text(event)  # pyright: ignore[reportGeneralTypeIssues]
            holder[key] = text + "".join(more for _, _, more in others)
            first = name + b"data: " + json.dumps(event, separators=(",", ":")).encode()
        yield first


def _apart(raw: bytes) -> tuple[object, bytes, str]:
    """What an event says besides the text it adds, the event, and that text. One that adds none is like no other."""
    name, _, data = raw.partition(b"data:")
    try:
        event = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        return object(), raw, ""
    place = _place_of_text(event)
    if place is None:
        return object(), raw, ""
    holder, key = place
    text, holder[key] = holder[key], ""
    for field in _NO_MATTER:
        event.pop(field, None)
    return (name, event), raw, text


def _place_of_text(event: Any) -> tuple[dict[str, Any], str] | None:
    """The dict and the key that hold the text an event adds: to an answer, a reasoning, or a call's arguments. None for
    an event that adds nothing or more than that one text, which two equal neighbours would then add only once."""
    if not isinstance(event, dict):
        return None
    choices = event.get("choices")
    said = choices[0] if isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict) else event
    delta = said.get("delta")
    if said.get("logprobs"):
        return None
    if isinstance(delta, str):  # OpenAI's Responses API
        return said, "delta"
    if not isinstance(delta, dict):
        return None
    texts, calls = [key for key in _TEXTS if delta.get(key)], delta.get("tool_calls")
    if len(texts) == 1 and not calls:
        return (delta, texts[0]) if isinstance(delta[texts[0]], str) else None
    call = calls[0].get("function") if isinstance(calls, list) and len(calls) == 1 and isinstance(calls[0], dict) else None
    if not texts and isinstance(call, dict) and call.get("arguments") and isinstance(call["arguments"], str):
        return call, "arguments"
    return None
