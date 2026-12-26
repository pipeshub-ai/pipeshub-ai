"""``in_pieces``: a model's tokens joined into pieces a fixed time apart, nothing lost, reordered or held back at the end."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING

import pytest

from harness_core.kernel.core.messages import AssistantMessage
from harness_core.kernel.core.responses import ModelResponse, TokenUsage
from harness_core.kernel.core.streaming import (
    StreamCompleteEvent,
    StreamEvent,
    TextDeltaEvent,
    ThinkingDeltaEvent,
    ToolCallDeltaEvent,
    batches,
    in_pieces,
)
from harness_core.testing.virtual_time import on_virtual_time

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

DONE = StreamCompleteEvent(response=ModelResponse(message=AssistantMessage(content="x"), usage=TokenUsage(), model="m"))


async def _stream(*steps: StreamEvent | float | Exception, closed: list[str] | None = None) -> AsyncIterator[StreamEvent]:
    """The events, with a pause for each number and a failure for each exception."""
    try:
        for step in steps:
            if isinstance(step, Exception):
                raise step
            if isinstance(step, float):
                await asyncio.sleep(step)
            else:
                yield step
    finally:
        if closed is not None:
            await asyncio.sleep(0.01)
            closed.append("closed")


def _tokens(text: str, apart: float) -> list[StreamEvent | float]:
    return [step for word in text.split() for step in (TextDeltaEvent(delta=word + " "), apart)]


async def _timed(events: AsyncIterator[StreamEvent]) -> list[tuple[float, StreamEvent]]:
    start = asyncio.get_running_loop().time()
    return [(round(asyncio.get_running_loop().time() - start, 3), event) async for event in events]


@on_virtual_time
async def test_the_first_token_goes_out_at_once_and_later_ones_in_joined_pieces() -> None:
    got = await _timed(in_pieces(_stream(*_tokens("a b c d e f", 0.015), DONE), 0.05))

    assert got == [
        (0.0, TextDeltaEvent(delta="a ")),
        (0.05, TextDeltaEvent(delta="b c d ")),
        (0.09, TextDeltaEvent(delta="e f ")),
        (0.09, DONE),
    ]


@on_virtual_time
async def test_a_slow_stream_is_passed_on_as_it_comes() -> None:
    got = await _timed(in_pieces(_stream(*_tokens("a b c", 0.2), DONE), 0.05))

    assert got == [(0.0, TextDeltaEvent(delta="a ")), (0.2, TextDeltaEvent(delta="b ")), (0.4, TextDeltaEvent(delta="c ")), (0.6, DONE)]


@on_virtual_time
async def test_the_last_event_goes_out_at_once_when_the_stream_stays_open_after_it() -> None:
    got = await _timed(in_pieces(_stream(*_tokens("a b c", 0.01), DONE, 5.0), 0.05))

    assert got == [(0.0, TextDeltaEvent(delta="a ")), (0.03, TextDeltaEvent(delta="b c ")), (0.03, DONE)]


@on_virtual_time
async def test_a_source_that_keeps_about_the_distance_itself_is_passed_on_as_it_comes() -> None:
    got = await _timed(in_pieces(_stream(*_tokens("a b c d", 0.04), DONE), 0.05))

    assert got == [(0.04 * i, TextDeltaEvent(delta=word)) for i, word in enumerate(("a ", "b ", "c ", "d "))] + [(0.16, DONE)]


@on_virtual_time
async def test_events_of_another_kind_or_another_tool_call_are_not_joined_and_keep_their_order() -> None:
    got = [event async for event in in_pieces(_stream(
        ThinkingDeltaEvent(delta="first"), 0.01,
        ThinkingDeltaEvent(delta="look "), ThinkingDeltaEvent(delta="it up"), TextDeltaEvent(delta="One "), TextDeltaEvent(delta="moment."),
        ToolCallDeltaEvent(index=0, id="c0", name="search", arguments_delta=""), ToolCallDeltaEvent(index=0, arguments_delta='{"q":'),
        ToolCallDeltaEvent(index=0, arguments_delta='"x"}'), ToolCallDeltaEvent(index=1, id="c1", name="fetch", arguments_delta="{}"),
        ToolCallDeltaEvent(index=0, arguments_delta=" "), DONE,
    ), 0.05)]

    assert got == [
        ThinkingDeltaEvent(delta="first"),
        ThinkingDeltaEvent(delta="look it up"),
        TextDeltaEvent(delta="One moment."),
        ToolCallDeltaEvent(index=0, id="c0", name="search", arguments_delta='{"q":"x"}'),
        ToolCallDeltaEvent(index=1, id="c1", name="fetch", arguments_delta="{}"),
        ToolCallDeltaEvent(index=0, arguments_delta=" "),
        DONE,
    ]


@on_virtual_time
async def test_a_failure_is_raised_after_the_text_that_came_before_it() -> None:
    got: list[StreamEvent] = []
    with pytest.raises(ConnectionError, match="gone"):
        async for event in in_pieces(_stream(*_tokens("a b c", 0.001), ConnectionError("gone")), 0.05):
            got.append(event)  # noqa: PERF401 - a comprehension would lose what came before the failure

    assert got == [TextDeltaEvent(delta="a "), TextDeltaEvent(delta="b c ")]
    assert asyncio.get_running_loop().time() < 0.05, "the end of a stream does not wait for the next piece's turn"


@on_virtual_time
async def test_a_stopped_reader_closes_the_models_stream_even_if_it_is_stopped_twice() -> None:
    closed: list[str] = []
    started = asyncio.Event()

    async def read() -> None:
        async for _ in in_pieces(_stream(TextDeltaEvent(delta="a"), 3600.0, DONE, closed=closed), 0.05):
            started.set()

    reading = asyncio.create_task(read())
    await started.wait()
    await asyncio.sleep(1)
    reading.cancel()
    await asyncio.sleep(0.001)
    reading.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reading
    await asyncio.sleep(0.05)
    assert closed == ["closed"]


@on_virtual_time
async def test_a_stop_counts_also_when_a_timeout_of_the_source_runs_out_at_that_moment() -> None:
    loop = asyncio.get_running_loop()

    async def tries_twice() -> AsyncIterator[str]:
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(1.0):
                await asyncio.sleep(3600)
        await asyncio.sleep(3600)
        yield "the second answer"

    stop = loop.create_future()
    loop.call_at(1.0, stop.set_result, None)
    assert [some async for some in batches(tries_twice(), stop=lambda: stop)] == []
    assert loop.time() == 1.0


@on_virtual_time
async def test_leaving_the_loop_early_closes_the_models_stream() -> None:
    closed: list[str] = []
    pieces = in_pieces(_stream(*_tokens("a b c", 0.02), DONE, closed=closed), 0.05)
    async for _ in pieces:
        break
    await pieces.aclose()  # pyright: ignore[reportAttributeAccessIssue]

    assert closed == ["closed"]


@on_virtual_time
async def test_with_no_interval_every_event_is_passed_on_by_itself() -> None:
    steps = [TextDeltaEvent(delta="a"), TextDeltaEvent(delta="b"), ThinkingDeltaEvent(delta="c"), DONE]

    assert [event async for event in in_pieces(_stream(*steps), 0.0)] == steps
