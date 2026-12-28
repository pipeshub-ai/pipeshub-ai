"""A push against the steps that change whose a user node is, or remove it, on each graph store: the push is stopped
right before its commit, or the other step is, and the second one starts meanwhile.

Environment: as in ``test_custom_source_graph_writes.py``.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.config.custom_source_stores import CustomSourcesNotSupported
from app.connectors.sources.custom_source.push_addresses import AddressAnswer
from app.services.messaging.kafka.handlers import entity
from tests.integration.graph_db.test_custom_source_doors import d  # noqa: F401
from tests.integration.graph_db.test_custom_source_writer import box, doc

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from tests.integration.graph_db.test_custom_source_doors import Doored

logger = logging.getLogger(__name__)
pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ANN = "ann@x.io"
APPLIED = ("applied", None)
#: Long enough for the second step to reach the lock the first one holds.
MEANWHILE = 1.0


@contextlib.asynccontextmanager
async def stopped_before_commit(d: Doored, work: Callable[[], Awaitable[Any]], nth: int | None = None) -> AsyncIterator[asyncio.Task]:  # noqa: F811
    """``work`` in a task of its own, stopped before it commits: the first transaction that holds a person's node, or its
    ``nth`` one. It goes on when the block ends."""
    provider, people = d.provider, {C.USERS.value, C.PEOPLE.value}
    reached, go_on, holding, seen = asyncio.Event(), asyncio.Event(), set(), 0
    kept = {n: getattr(provider, n) for n in ("commit_transaction", "lock_nodes", "hold_people", "make_address_nodes", "batch_upsert_nodes") if hasattr(provider, n)}

    def noting(name: str) -> Callable[..., Awaitable[Any]]:
        async def call(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if name == "make_address_nodes" or people & {x for x in args if isinstance(x, str)}:
                holding.add(kwargs.get("transaction") or args[-1])
            return await kept[name](*args, **kwargs)

        return call

    async def held(transaction: str) -> None:
        nonlocal seen
        # A push commits in a task of its own.
        if not reached.is_set() and (nth is None or asyncio.current_task() is task):
            seen += 1
            if transaction in holding if nth is None else seen == nth:
                reached.set()
                await go_on.wait()
        await kept["commit_transaction"](transaction)

    async def run() -> Any:  # noqa: ANN401
        return await work()

    for name in kept:
        setattr(provider, name, held if name == "commit_transaction" else noting(name))
    task = asyncio.create_task(run())
    try:
        waits = asyncio.create_task(reached.wait())
        await asyncio.wait({task, waits}, return_when=asyncio.FIRST_COMPLETED)
        waits.cancel()
        if not reached.is_set():
            await task
            raise AssertionError("no commit was reached")
        yield task
    finally:
        go_on.set()
        await asyncio.wait({task})
        for name, method in kept.items():
            setattr(provider, name, method)


async def no_node(d: Doored, name: str) -> bool:  # noqa: F811
    return await d.user(name) is None


# -- removed for good --------------------------------------------------------------------------------------------


async def test_a_removed_account_leaves_a_waiting_row_for_everything_it_had(d: Doored) -> None:  # noqa: F811
    await d.settle("ann", "bob")
    await d.push(box("box", "ann"), doc("doc", "ann", "bob"))
    await d.doors.remove(d.org, d.people["ann"][0])
    assert await no_node(d, "ann")
    assert (await d.waiting(), await d.waiting("box", "container")) == ({ANN: False}, {ANN: False})
    assert await d.who("doc") == {"bob"}


async def test_a_push_between_emptying_a_node_and_removing_it_leaves_a_waiting_row(d: Doored) -> None:  # noqa: F811
    """It asked who has the address while the account was still there."""
    await d.settle("ann")
    await d.push(box(), doc("before", "ann"))
    give_back, pushed = d.doors.give_back, []

    async def then_a_push(org_id: str, node_id: str) -> None:
        await give_back(org_id, node_id)
        if not pushed:
            pushed.extend(await d.push(doc("late", "ann")))

    d.doors.give_back = then_a_push
    await d.doors.remove(d.org, d.people["ann"][0])
    assert [a[1] for a in pushed] == ["applied"]
    assert await no_node(d, "ann")
    assert (await d.waiting("before"), await d.waiting("late")) == ({ANN: False}, {ANN: False})


async def test_a_push_that_commits_while_the_node_is_removed_leaves_a_waiting_row(d: Doored) -> None:  # noqa: F811
    await d.settle("ann")
    await d.push(box(), doc("before", "ann"))
    async with stopped_before_commit(d, lambda: d.push(doc("late", "ann"))) as push:
        asked, lock_nodes = asyncio.Event(), d.provider.lock_nodes

        async def noting_the_lock(collection: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if collection == C.USERS.value:
                asked.set()
            return await lock_nodes(collection, *args, **kwargs)

        d.provider.lock_nodes = noting_the_lock     # undone with the others when the block ends
        removal = asyncio.create_task(d.doors.remove(d.org, d.people["ann"][0]))
        async with asyncio.timeout(30):
            await asked.wait()
        done, _ = await asyncio.wait({removal}, timeout=MEANWHILE)
        assert not done, "removed under a push that has given it something"
    assert [a[1] for a in push.result()] == ["applied"]
    await removal
    assert await no_node(d, "ann")
    assert (await d.waiting("before"), await d.waiting("late")) == ({ANN: False}, {ANN: False})


async def test_a_node_that_is_given_something_each_time_stays_and_says_so(d: Doored) -> None:  # noqa: F811
    await d.settle("ann")
    await d.push(box())
    give_back, count = d.doors.give_back, 0

    async def then_a_push(org_id: str, node_id: str) -> None:
        nonlocal count
        await give_back(org_id, node_id)
        count += 1
        await d.push(doc(f"late-{count}", "ann"))

    d.doors.give_back = then_a_push
    with pytest.raises(RuntimeError, match="stays until the next purge"):
        await d.doors.remove(d.org, d.people["ann"][0])
    assert not await no_node(d, "ann")
    d.doors.give_back = give_back
    await d.doors.remove(d.org, d.people["ann"][0])
    assert await no_node(d, "ann")
    assert [await d.waiting(f"late-{i}") for i in range(1, count + 1)] == [{ANN: False}] * count


# -- the account is removed (the event) --------------------------------------------------------------------------


@pytest.fixture
def removed(d: Doored, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Awaitable[tuple[Any, list[str]]]]:  # noqa: F811
    """The event of a removal: what it answered or raised, and the steps in order."""
    order: list[str] = []
    monkeypatch.setattr(entity, "notify_principals_changed", AsyncMock(side_effect=lambda *_, **__: order.append("cache")))
    monkeypatch.setattr(entity, "erase_skill_author", AsyncMock(return_value=(0, 0)))
    monkeypatch.setattr(entity, "stop_user_runs", AsyncMock())
    events = entity.EntityEventService(logger, d.provider, MagicMock(connectors_map={}, data_store=AsyncMock()))
    for step in ("_unlink_source_accounts", "_remove_mcp_data", "_remove_personal_toolsets", "_remove_api_toolset_data", "_remove_personal_oauth_apps"):
        monkeypatch.setattr(events, step, AsyncMock(side_effect=lambda *_: order.append("credentials")))
    close = d.provider.close_push_doors

    async def run(*, busy: bool = False) -> tuple[Any, list[str]]:
        order.clear()

        async def closing(org_id: str, accounts: list[str]) -> int:
            order.append("close")
            if busy:
                raise TimeoutError("busy")
            return await close(org_id, accounts)

        monkeypatch.setattr(d.provider, "close_push_doors", closing)
        try:
            answer = await events.process_event("userDeleted", {"orgId": d.org, "userId": d.uid("ann"), "email": ANN})
        except (TimeoutError, CustomSourcesNotSupported) as e:
            answer = str(e)
        return answer, list(order)

    return run


STEPS = ["cache", "credentials", "cache", *["credentials"] * 4, "close"]


@pytest.mark.parametrize("source", [True, False], ids=["with a source", "without a source"])
async def test_a_removal_that_could_not_close_took_the_rest_and_the_repeat_closes(
    d: Doored, removed: Callable, source: bool,  # noqa: F811
) -> None:
    await d.settle("ann", "bob")
    await d.push(box(), doc("doc", "ann", "bob"))
    if not source:
        await d.set_source(ingestMode=None)
    bob = await d.user("bob")

    assert await removed(busy=True) == ("busy", [*STEPS, "cache"])
    assert (await d.user("ann"))["isActive"] is False
    assert await removed() == (True, [*STEPS, "cache"])
    ann = await d.user("ann")
    assert ann["isActive"] is False
    assert not [f for f in ("pushOpenFor", "pushCheck", "pushOwnerAccount", "pushOwnerLife", "pushAddresses") if ann.get(f)]
    assert await d.user("bob") == bob
    assert await d.who("doc") == {"bob"}


async def test_whoever_returns_after_a_removal_finds_nothing_of_before(d: Doored, removed: Callable) -> None:  # noqa: F811
    await d.settle("ann")
    await d.push(box(), doc("doc", "ann"))
    assert (await removed())[0] is True
    d.accounts[ANN] = AddressAnswer(d.uid("ann"), "life-2", used_before=True)
    await d.provider.batch_update_nodes([{"_key": d.people["ann"][0], "id": d.people["ann"][0], "isActive": True}], C.USERS.value)
    await d.settle("ann")
    assert (await d.who("doc"), await d.grants("ann")) == (set(), [])


async def test_nobody_gains_anything_between_the_dropped_cache_and_the_closing(d: Doored, removed: Callable) -> None:  # noqa: F811
    """The closing is still to come: whoever reads the graph now finds no more than before the removal. The account itself
    is switched off, and its way back closes first; one that came back without that is cleaned when it is opened."""
    await d.settle("ann", "bob")
    await d.push(box(), doc("anns", "ann"), doc("bobs", "bob"))
    before = {name: await d.who(name) for name in ("anns", "bobs")}
    assert before == {"anns": {"ann"}, "bobs": {"bob"}}

    assert (await removed(busy=True))[0] == "busy"
    assert (await d.user("ann"))["isActive"] is False
    assert {name: await d.who(name) for name in before} == before

    # Somebody else gets the address meanwhile, before anything was closed.
    d.accounts[ANN] = AddressAnswer(d.uid("bob"), "life-1", used_before=True)
    assert (await d.provider.apply_verified_user_email(d.uid("bob"), d.org, ANN))["mergedStubKeys"] == []
    await d.settle("bob")
    assert await d.who("anns") <= {"ann"}

    # And the account comes back, through a release that closes nothing, with the event still to be repeated.
    d.accounts["ann-2@x.io"] = AddressAnswer(d.uid("ann"), "life-2", used_before=True)
    await d.set_user("ann", isActive=True, email="ann-2@x.io")
    await d.settle("ann")
    assert await d.who("anns") == set()
    await d.hourly()
    assert (await d.who("anns"), await d.who("bobs")) == (set(), {"bob"})
