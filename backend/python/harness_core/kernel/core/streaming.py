# pyright: basic
"""Streaming event contract: what `Model.stream()`/`LLMTransport.stream()`
yield, replacing the old "yield partial Messages, last one is the real one,
tell them apart positionally" convention (undiscoverable from the type
signature alone, and impossible to express a mid-stream tool-call delta
in — a `Message` has no notion of "partial tool call").

Every event is explicitly tagged (`type` discriminator) so a consumer
(`Agent.step()`'s streaming branch, the CLI's incremental renderer) can
`match`/dispatch on shape instead of on yield position.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator
from typing import Annotated, Any, Literal, TypeVar

from pydantic import BaseModel, Field

from harness_core.kernel.core.responses import ModelResponse

__all__ = [
    "TextDeltaEvent",
    "ThinkingDeltaEvent",
    "ToolCallDeltaEvent",
    "StreamCompleteEvent",
    "StreamEvent",
    "batches",
    "in_pieces",
]

_T = TypeVar("_T")


class TextDeltaEvent(BaseModel):
    type: Literal["text_delta"] = "text_delta"
    delta: str


class ThinkingDeltaEvent(BaseModel):
    type: Literal["thinking_delta"] = "thinking_delta"
    delta: str


class ToolCallDeltaEvent(BaseModel):
    """A fragment of a tool call under construction. `index` disambiguates
    multiple concurrent tool calls in one response (providers stream tool
    call arguments incrementally, indexed by position) — accumulate by
    `index` until `StreamCompleteEvent` arrives with the fully-assembled
    `ToolCall`s on `response.message.tool_calls`."""

    type: Literal["tool_call_delta"] = "tool_call_delta"
    index: int
    id: str | None = None
    name: str | None = None
    arguments_delta: str = ""


class StreamCompleteEvent(BaseModel):
    """Terminal event: exactly one per `stream()` call, carrying the fully
    assembled `ModelResponse` (same shape `complete()` would have returned
    for the same input) — same "always exactly one, always last" contract
    the old design had for its final `Message`, now made explicit in the type."""

    type: Literal["complete"] = "complete"
    response: ModelResponse


StreamEvent = Annotated[
    TextDeltaEvent | ThinkingDeltaEvent | ToolCallDeltaEvent | StreamCompleteEvent,
    Field(discriminator="type"),
]


async def batches(
    items: AsyncIterator[_T], every_s: float = 0.0, *, is_last: Callable[[_T], bool] | None = None,
    stop: Callable[[], Awaitable[object]] | None = None,
) -> AsyncIterator[list[_T]]:
    """``items`` as lists: all that are there at one moment, and about one list every ``every_s`` seconds at most. The
    first goes out at once, and nothing is held back once ``is_last`` is true of an item. When ``stop()`` returns, the
    lists end, and with them a read that still waits for the next item."""
    loop = asyncio.get_running_loop()
    held: list[_T] = []
    some, go = asyncio.Event(), asyncio.Event()
    over = cancelled = False

    def hold_nothing_back(_: object = None) -> None:
        nonlocal over
        over = True
        go.set()
        some.set()

    async def read() -> None:
        async for item in items:
            held.append(item)
            some.set()
            if is_last is not None and is_last(item):
                hold_nothing_back()

    def cancel_once(_: object = None) -> None:
        # A second cancel would cut short the reader's closing of the provider's connection. `reader.cancelling()` does
        # not tell: a timeout of the reader's own that runs out at this moment counts as one.
        nonlocal cancelled
        if not cancelled:
            cancelled = True
            reader.cancel()

    reader = asyncio.create_task(read())
    reader.add_done_callback(hold_nothing_back)
    stopped = asyncio.ensure_future(stop()) if stop is not None else None
    if stopped is not None:
        stopped.add_done_callback(cancel_once)
    due = 0.0
    try:
        while held or not reader.done():
            await some.wait()
            # Items that keep their distance by themselves, a quarter early or late, pay for no timer.
            if not over and due - loop.time() > every_s / 4:
                go.clear()
                timer = loop.call_at(due, go.set)
                try:
                    await go.wait()
                finally:
                    timer.cancel()
            some.clear()
            batch = held.copy()
            held.clear()
            if batch:
                yield batch
                due = loop.time() + every_s
        if stopped is None or not stopped.done():
            await reader      # raises what ended the items early
    finally:
        ending: list[asyncio.Future[Any]] = [reader]
        if stopped is not None:
            stopped.remove_done_callback(cancel_once)
            stopped.cancel()
            ending.append(stopped)
        cancel_once()
        # Shielded: a second cancel of the turn must not reach the reader either.
        await asyncio.shield(asyncio.gather(*ending, return_exceptions=True))


async def in_pieces(events: AsyncIterator[StreamEvent], every_s: float) -> AsyncIterator[StreamEvent]:
    """``events``, those that arrive within ``every_s`` seconds of the last piece joined into the next one (0: as they come).

    A model sends one event per token, and each costs everything after it, up to the user's browser, the same however
    short it is. The first piece goes out at once, and the end of the stream waits for nothing."""
    if every_s <= 0:
        async for event in events:
            yield event
        return
    async with contextlib.aclosing(batches(events, every_s, is_last=lambda e: isinstance(e, StreamCompleteEvent))) as arrived:
        async for batch in arrived:
            for piece in _joined(batch):
                yield piece


def _joined(events: Iterable[StreamEvent]) -> Iterator[StreamEvent]:
    for (kind, _), run in itertools.groupby(events, key=lambda e: (type(e), getattr(e, "index", None))):
        first, *rest = run
        if not rest or kind is StreamCompleteEvent:
            yield from (first, *rest)
        elif isinstance(first, ToolCallDeltaEvent):
            parts: list[ToolCallDeltaEvent] = [first, *rest]  # pyright: ignore[reportAssignmentType]
            yield ToolCallDeltaEvent(
                index=first.index, id=next((p.id for p in parts if p.id), None), name=next((p.name for p in parts if p.name), None),
                arguments_delta="".join(p.arguments_delta for p in parts),
            )
        else:
            yield kind(delta="".join(e.delta for e in (first, *rest)))  # pyright: ignore[reportAttributeAccessIssue,reportCallIssue]
