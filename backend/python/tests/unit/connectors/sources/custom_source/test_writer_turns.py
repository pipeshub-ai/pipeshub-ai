"""Whose turn it is to write, and how a request is cut into groups. No database."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.custom_source import writer
from app.connectors.sources.custom_source.model import (
    Access,
    Body,
    Change,
    Content,
    Grant,
    IngestContext,
    Problem,
)


async def _settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


class _Holders:
    """Takes turns and stays in until told."""

    def __init__(self, turns: writer.Turns) -> None:
        self.turns = turns
        self.inside: list[str] = []
        self.order: list[str] = []
        self.leave: dict[str, asyncio.Event] = {}
        self.tasks: dict[str, asyncio.Task] = {}

    async def start(self, name: str, source: str, **how: Any) -> None:  # noqa: ANN401
        self.leave[name] = asyncio.Event()

        async def run() -> None:
            async with self.turns.take(source, **how):
                self.inside.append(name)
                self.order.append(name)
                await self.leave[name].wait()
                self.inside.remove(name)

        self.tasks[name] = asyncio.create_task(run())
        await _settle()

    async def finish(self, name: str) -> None:
        self.leave[name].set()
        await self.tasks[name]
        await _settle()


async def test_one_source_never_holds_two_connections() -> None:
    held = _Holders(writer.Turns(4))
    await held.start("first", "a")
    await held.start("second", "a")
    await held.start("other", "b")
    assert held.inside == ["first", "other"]
    await held.finish("first")
    assert held.inside == ["other", "second"]


async def test_background_work_leaves_two_connections_to_pushes() -> None:
    held = _Holders(writer.Turns(4))
    for name in ("p1", "p2", "p3", "p4"):
        await held.start(name, name)
    for name in ("j1", "j2", "j3"):
        await held.start(name, name, background=True)
    await held.start("p5", "p5")
    await held.finish("p1")
    await held.finish("p2")
    # p5 goes before the jobs, and while a push waits no more than two jobs get in.
    assert held.inside == ["p3", "p4", "p5", "j1"]
    await held.start("p6", "p6")
    await held.start("p7", "p7")
    for name in ("p3", "p4", "p5"):
        await held.finish(name)
    assert sum(n.startswith("j") for n in held.inside) == 2
    assert len(held.inside) == 4


async def test_without_a_push_waiting_background_work_may_use_every_connection() -> None:
    held = _Holders(writer.Turns(4))
    for name in ("j1", "j2", "j3", "j4", "j5"):
        await held.start(name, name, background=True)
    assert held.inside == ["j1", "j2", "j3", "j4"]


async def test_removals_go_first() -> None:
    held = _Holders(writer.Turns(1))
    await held.start("running", "a")
    await held.start("push", "b")
    await held.start("job", "c", background=True, removal=True)
    await held.start("removal", "d", removal=True)
    for name in ("running", "removal", "job", "push"):
        await held.finish(name)
    assert held.order == ["running", "removal", "job", "push"]


async def test_a_waiter_that_gives_up_takes_no_turn_with_it() -> None:
    held = _Holders(writer.Turns(1))
    await held.start("running", "a")
    await held.start("gone", "b")
    held.tasks["gone"].cancel()
    await _settle()
    await held.start("next", "c")
    await held.finish("running")
    assert held.inside == ["next"]


async def test_the_pause_starts_and_ends_with_the_change_log() -> None:
    now, length, slept = [0.0], [0], []

    async def backlog() -> int:
        return length[0]

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    turns = writer.Turns(backlog=backlog, clock=lambda: now[0], sleep=sleep)

    async def at(second: float, rows: int) -> int:
        now[0], length[0] = second, rows
        slept.clear()
        await turns.before_content()
        return len(slept)

    assert await at(0, 150_000) == 0          # long, not yet watched for a minute
    assert await at(30, 160_000) == 0
    assert await at(61, 170_000) == 1         # longer than a minute ago
    assert await at(100, 160_000) == 0        # no longer than it was at 30
    assert await at(200, 90_000) == 0         # short again
    assert await at(300, 95_000) == 0         # growing but short


def _change(entity: str, id_: str, parent: str | None = None, grants: int = 0) -> Change:
    access = Access(1, "none", "any", tuple(Grant("user", email=f"{i}@x.io") for i in range(grants)))
    return Change(entity, id_, version=1, content=Content(title=id_), parent=parent, access=access)


def test_parents_and_containers_are_written_first() -> None:
    entries = [
        _change("item", "c", parent="b"), _change("item", "b", parent="a"), _change("container", "sub", parent="top"),
        _change("item", "a"), _change("container", "top"), _change("group", "g"),
    ]
    ordered = writer._parents_first([writer._Work(i, e) for i, e in enumerate(entries)])
    assert [w.external_id for w in ordered] == ["g", "top", "sub", "a", "b", "c"]


def test_a_loop_in_the_request_does_not_hang_the_ordering() -> None:
    entries = [_change("item", "a", parent="b"), _change("item", "b", parent="a")]
    assert len(writer._parents_first([writer._Work(i, e) for i, e in enumerate(entries)])) == 2


def test_a_group_holds_25_entries_or_5000_grants() -> None:
    work = [writer._Work(i, _change("item", str(i))) for i in range(60)]
    assert [len(g) for g in writer._groups(work)] == [25, 25, 10]
    work = [writer._Work(i, _change("item", str(i), grants=2_000)) for i in range(5)]
    assert [len(g) for g in writer._groups(work)] == [2, 2, 1]


def _storing(refused: Exception, *, apps: list | None = None) -> tuple[writer.Writer, list]:
    """A writer whose storage takes no body, and one item with text beside one without."""
    @asynccontextmanager
    async def transaction(*, explicit: bool | None = None):  # noqa: ANN202
        yield MagicMock(get_nodes_by_field_in=AsyncMock(return_value=apps or []))

    made = writer.Writer.__new__(writer.Writer)
    made._store, made._rows = MagicMock(transaction=transaction), MagicMock(read_rows=AsyncMock(return_value={}))
    made._content = MagicMock(store_inline=AsyncMock(side_effect=refused))
    items = [
        Change("item", "text", version=1, content=Content(title="t", body=Body("text", "text/plain", "x"))),
        Change("item", "title", version=1, content=Content(title="t", body=Body("none"))),
    ]
    return made, [writer._Work(i, item) for i, item in enumerate(items)]


async def test_a_body_storage_cannot_keep_is_refused_for_its_entry_only() -> None:
    made, group = _storing(writer.RequestRefused("not_supported_yet", "Use S3."))
    uploads: dict = {}

    await made._store_content(IngestContext("o1", "s1", "u", "c", "r", frozenset()), group, uploads)

    assert list(uploads.values()) == [Problem("not_supported_yet", False, {"message": "Use S3."})]


async def test_no_body_is_stored_for_a_paused_source() -> None:
    made, group = _storing(AssertionError("stored"), apps=[{"orgId": "o1", "isActive": False}])
    uploads: dict = {}

    await made._store_content(IngestContext("o1", "s1", "u", "c", "r", frozenset()), group, uploads)

    assert list(uploads.values()) == [Problem("source_paused", False)]
    made._content.store_inline.assert_not_awaited()


async def test_a_busy_storage_still_refuses_the_request() -> None:
    made, group = _storing(writer.RequestRefused("server_busy"))

    with pytest.raises(writer.RequestRefused, match="server_busy"):
        await made._store_content(IngestContext("o1", "s1", "u", "c", "r", frozenset()), group, {})
