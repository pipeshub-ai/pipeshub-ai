"""Another write holds the source's row: how long each request that somebody waits for tries, on a clock of the test's own.
PostgreSQL refuses after 5 s, and after 10 s where a second write waits for the same row, so tries do not all take as long."""

from __future__ import annotations

import contextlib
import logging
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from app.connectors.core.base.data_store import graph_data_store
from app.connectors.sources.custom_source import busy, credentials, old_text, writer
from app.connectors.sources.custom_source.content import Content
from app.connectors.sources.custom_source.model import (
    Body,
    Change,
    IngestContext,
)
from app.connectors.sources.custom_source.model import Content as Of

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterator

FRONT_DOOR = 45
CONTEXT = IngestContext("o1", "s1", "u", "c", "r", frozenset())


class LockTimeout(Exception):
    pass


PROVIDER = SimpleNamespace(
    is_write_conflict=lambda e: isinstance(e, LockTimeout), is_transient_error=lambda _e, explicit: False,
)


class Row:
    """The held row. The n-th try is refused after ``waits[n]`` seconds, the later ones after the last of them."""

    def __init__(self, *waits: float) -> None:
        self.waits, self.now, self.tried = waits, 1000.0, 0

    def monotonic(self) -> float:
        return self.now

    async def take(self, *_: object, **__: object) -> None:
        self.now += self.waits[min(self.tried, len(self.waits) - 1)]
        self.tried += 1
        raise LockTimeout

    @property
    def seconds(self) -> float:
        return self.now - 1000


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., Row]]:
    def of(*waits: float) -> Row:
        row = Row(*waits)
        monkeypatch.setattr(busy, "time", row)
        return row

    return of


async def upload_step(row: Row) -> None:
    """Every step of an upload, and the text of a push, goes through ``_in_tx``."""
    @contextlib.asynccontextmanager
    async def transaction(*, explicit: bool | None = None) -> AsyncIterator[None]:
        yield None

    content = Content.__new__(Content)
    content._store = SimpleNamespace(transaction=transaction, graph_provider=PROVIDER)
    with pytest.raises(LockTimeout):
        await content._in_tx(row.take)


async def admin_change(row: Row) -> None:
    with pytest.raises(credentials.Refused, match="The source is busy"):
        await credentials.when_free(PROVIDER, row.take)


def _writer(monkeypatch: pytest.MonkeyPatch, row: Row, *, text: bool) -> writer.Writer:
    @contextlib.asynccontextmanager
    async def dropping(_ctx: object) -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace()

    made = writer.Writer.__new__(writer.Writer)
    made._store = made._ask = made._open_people = None
    made._turns, made._retry_seconds, made._provider = writer.Turns(2), 60, PROVIDER
    made.send_unsent, made.dropping_access, made._tell = AsyncMock(), dropping, AsyncMock()
    made._store_content = row.take if text else AsyncMock()
    made._transaction = row.take
    monkeypatch.setattr(writer.people, "resolve", AsyncMock(return_value={}))
    return made


def _push(monkeypatch: pytest.MonkeyPatch, *, text: bool) -> Callable[[Row], Awaitable[None]]:
    async def push(row: Row) -> None:
        body = Body("text", "text/plain", "x") if text else Body("none")
        items = [Change("item", f"i{n}", version=1, content=Of(title="t", body=body)) for n in range(60)]  # three groups
        outcomes = await _writer(monkeypatch, row, text=text).apply(CONTEXT, items, deadline=time.monotonic() + 25)
        assert {(o.error.code, o.error.retryable) for o in outcomes} == {("not_processed", True)} and len(outcomes) == 60

    return push


@pytest.fixture(params=["upload step", "admin's change", "push", "push with text"])
def request_(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Callable[[Row], Awaitable[None]]:
    return {
        "upload step": upload_step, "admin's change": admin_change,
        "push": _push(monkeypatch, text=False), "push with text": _push(monkeypatch, text=True),
    }[request.param]


@pytest.mark.parametrize(("waits", "seconds"), [
    ((5.0,), 15),            # the only write that waits
    ((10.0,), 10),           # always behind another one
    ((5.0, 10.0), 15),       # the last try takes longer than the one before it
    ((5.0, 5.0, 10.0), 20),  # the longest there is
])
async def test_the_answer_comes_long_before_the_front_door_gives_up(
    held: Callable[..., Row], request_: Callable[[Row], Awaitable[None]], waits: tuple[float, ...], seconds: float,
) -> None:
    row = held(*waits)

    await request_(row)

    assert row.seconds == seconds < FRONT_DOOR / 2


async def test_a_row_that_is_free_again_in_time_is_written(held: Callable[..., Row]) -> None:
    row = held(5.0)

    async def write() -> bool:
        if row.tried == 2:
            return True
        await row.take()
        return False

    assert await credentials.when_free(PROVIDER, write) is True


async def test_the_work_of_a_large_push_is_not_waiting(held: Callable[..., Row], monkeypatch: pytest.MonkeyPatch) -> None:
    row = held(0.01)
    made = _writer(monkeypatch, row, text=False)

    async def texts(*_: object) -> None:
        row.now += 14  # a busy host

    async def third_time(*_: object) -> tuple:
        if row.tried < 3:
            await row.take()
        return {0: None}, None, False

    made._store_content, made._transaction = texts, third_time
    items = [Change("item", "i0", version=1, content=Of(title="t", body=Body("text", "text/plain", "x")))]

    assert await made.apply(CONTEXT, items, deadline=time.monotonic() + 25) == [None]
    assert row.tried == 3


class Hiding:
    """A push that finds too many earlier texts first, over a store that tries again by itself where it is let.
    ``pages``: what hiding each page of them does, in turn: ``held`` (5 s, refused), ``more`` (14 s, there is another
    page) or ``last`` (8 s)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, row: Row, *pages: str) -> None:
        self.row, self.pages, self.steps = row, pages, []
        self.graph_provider, self.logger = PROVIDER, logging.getLogger("store")
        self.made = _writer(monkeypatch, row, text=False)
        self.made._transaction, self.made._store = self.write, self
        self.lock_ingest_rows = self.touch_ingest_source = self.save_ingest_rows = AsyncMock(return_value={})
        monkeypatch.setattr(graph_data_store, "_retry_delay", lambda _attempt: 0)
        monkeypatch.setattr(old_text, "PAGE", 1)

    execute_in_transaction = graph_data_store.GraphDataStore.execute_in_transaction

    def is_transient_error(self, error: Exception, *, explicit: bool | None = None) -> bool:
        return isinstance(error, LockTimeout)

    @contextlib.asynccontextmanager
    async def transaction(self, *, explicit: bool | None = None) -> AsyncIterator[Hiding]:
        yield self

    async def get_ingest_old_texts(self, *_: object) -> list:
        page = self.pages[min(len(self.steps) - 1, len(self.pages) - 1)]
        self.steps.append(page)
        self.row.now += {"held": 5, "more": 14, "last": 8}[page]
        if page == "held":
            raise LockTimeout
        return [SimpleNamespace(id="r", entity="item", external_id="x")] if page == "more" else []

    async def write(self, *_: object) -> tuple:
        self.steps.append("write")
        if "last" not in self.steps:
            self.row.now += 8
            raise old_text.TooManyOldTexts
        return {0: None}, None, False

    async def push(self, seconds: float = 25) -> list:
        items = [Change("item", "i0", version=1, content=Of(title="t", body=Body("none")))]
        # The writer's clock reads the deadline, whichever one that is here.
        return await self.made.apply(CONTEXT, items, deadline=writer.time.monotonic() + seconds)


@pytest.mark.parametrize("pages", [("last",), ("more", "more", "held", "last")], ids=["at once", "what got done is no waiting"])
async def test_earlier_texts_to_hide_first_are_no_refused_try(
    held: Callable[..., Row], monkeypatch: pytest.MonkeyPatch, pages: tuple[str, ...],
) -> None:
    """However long the try took that found too many of them: refused, the same push would end here every time."""
    push = Hiding(monkeypatch, held(0.0), *pages)

    assert await push.push() == [None]
    assert push.steps == ["write", *pages, "write"], "hidden before anything is written again"


async def test_hiding_that_meets_a_held_row_ends_like_a_write_that_does(
    held: Callable[..., Row], monkeypatch: pytest.MonkeyPatch,
) -> None:
    push = Hiding(monkeypatch, held(0.0), "held")

    [outcome] = await push.push()

    assert (outcome.error.code, outcome.error.retryable) == ("not_processed", True)
    assert push.steps == ["write", "held", "held", "held"]
    assert push.row.seconds == 8 + 15


async def test_no_time_left_to_hide_them_is_no_error(
    held: Callable[..., Row], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    push = Hiding(monkeypatch, held(0.0), "last")

    # The writer reads this clock too, so the push's time passes when the test says so.
    monkeypatch.setattr(writer, "time", SimpleNamespace(time=time.time, monotonic=push.row.monotonic))

    async def too_late(*_: object) -> tuple:
        push.row.now = float("inf")
        raise old_text.TooManyOldTexts

    push.made._transaction = too_late
    with caplog.at_level(logging.INFO):
        [outcome] = await push.push(seconds=30)

    assert outcome.error.retryable
    [line] = [r for r in caplog.records if "were not written" in r.getMessage()]
    assert line.levelname == "WARNING"
    assert "TooManyOldTexts: 1" in line.getMessage()


@pytest.mark.parametrize(("faults", "level", "reason"), [
    ({}, "WARNING", "2 entries were not written (LockTimeout: 2)"),
    ({"i0": ValueError, "i1": ValueError}, "ERROR", "2 entries were not written (ValueError: 2)"),
    ({"i0": ValueError}, "ERROR", "2 entries were not written (LockTimeout: 1, ValueError: 1)"),
], ids=["the row was busy", "a fault", "both"])
async def test_one_line_says_why_entries_were_not_written_and_a_busy_row_is_no_error(
    held: Callable[..., Row], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    faults: dict[str, type[Exception]], level: str, reason: str,
) -> None:
    row = held(5.0)
    made = _writer(monkeypatch, row, text=False)

    async def commit(_ctx: object, group: list, *_: object) -> None:
        for work in group:  # one that is at fault fails the whole group, which is then written one by one
            if fault := faults.get(work.external_id):
                raise fault
        await row.take()

    made._commit = commit
    items = [Change("item", f"i{n}", version=1, content=Of(title="t", body=Body("none"))) for n in range(2)]
    with caplog.at_level(logging.WARNING, logger=writer.logger.name):
        outcomes = await made.apply(CONTEXT, items, deadline=time.monotonic() + 25)

    assert {(o.error.code, o.error.retryable) for o in outcomes} == {("not_processed", True)}
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [(level, f"custom source s1: {reason}")]


@pytest.mark.parametrize(("what", "fault", "level", "line"), [
    ("owed", LockTimeout, "WARNING", "what is owed will be told again (LockTimeout)"),
    ("owed", ValueError, "ERROR", "what is owed was not announced after a write (ValueError)"),
    ("events", LockTimeout, "ERROR", "new content was not announced after a write (LockTimeout)"),
], ids=["owed, the row was busy", "owed, a fault", "not owed"])
async def test_only_what_is_stored_until_told_may_wait_for_a_busy_row(
    caplog: pytest.LogCaptureFixture, what: str, fault: type[Exception], level: str, line: str,
) -> None:
    made = writer.Writer.__new__(writer.Writer)
    made._provider, made._open_people = PROVIDER, None
    failing = AsyncMock(side_effect=fault)
    made._send_owed = failing
    made._processor_of = lambda _org: SimpleNamespace(publish_record_events=failing)
    tell = writer._Tell()
    getattr(tell, what).append(("n1", "n1", {}))

    with caplog.at_level(logging.WARNING, logger=writer.logger.name):
        await made._tell("o1", "s1", tell, {})

    failing.assert_awaited_once()
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [(level, f"custom source s1: {line}")]
