"""Accounts on hold, pens, waiting rows and doors of a custom source, on each graph store: pushed by the writer, read
back through the product's own access check, which reads a source only through an open door.

Environment: as in ``test_custom_source_graph_writes.py``.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api.routes import entity as entity_routes
from app.config.constants.arangodb import CollectionNames as C
from app.config.constants.arangodb import Connectors
from app.connectors.sources.custom_source import doors as doors_module
from app.connectors.sources.custom_source import graph_writes as gw
from app.connectors.sources.custom_source.doors import Doors
from app.connectors.sources.custom_source.model import (
    AccessChange,
    Change,
    Content,
    DeleteTarget,
    Grant,
)
from app.connectors.sources.custom_source.push_addresses import AddressAnswer, NoAnswer
from app.core.org_context import for_org
from app.services.graph_db import user_email_identity
from app.services.graph_db.ingest_rows import RowKey
from app.services.graph_db.push_rows import WaitingRow, pen_id, push_rows_for
from app.services.graph_db.user_email_identity import released_address
from app.services.messaging.kafka.handlers import entity
from tests.integration.graph_db.test_custom_source_graph_writes import (
    _connect,
    _disconnect,
    logger,
)
from tests.integration.graph_db.test_custom_source_people import add_user
from tests.integration.graph_db.test_custom_source_writer import (
    STORED,
    UNCHANGED,
    Source,
    access,
    answers,
    box,
    doc,
    to,
)
from tests.integration.real_graph import connect_arango

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


class Halt(Exception):
    pass


class Doored(Source):
    """``Source`` of the real type, so that its access is read only through an open door."""

    def __init__(self, provider: Any) -> None:  # noqa: ANN401
        super().__init__(provider)
        self.bumped: list[tuple] = []
        self.rows = push_rows_for(provider)
        self.doors = self.new_doors()

    def new_doors(self, **over: Any) -> Doors:  # noqa: ANN401
        async def bump(org_id: str, accounts: Any) -> None:  # noqa: ANN401
            assert org_id == self.org
            for name, (_, uid) in self.people.items():
                if uid in accounts:
                    seen = await self.user(name)
                    self.bumped.append((uid, seen.get("pushOpenFor"), (seen.get("pushOwnerLife") or "").partition(":")[0]))

        given = {"ask": self.ask, "bump": bump, "drop_access": self._drop, **over}
        return Doors(self.processor.data_store_provider, **given)

    async def seed(self) -> None:
        await super().seed()
        await self.set_source(type=Connectors.CUSTOM_SOURCE.value)

    async def clean(self) -> None:
        self.made[C.PEOPLE.value] = {i for i, _ in await self.rows.page_pens(self.org, "", 1000)}
        await super().clean()

    def uid(self, name: str) -> str:
        return self.people[name][1]

    async def settle(self, *names: str) -> None:
        await self.doors.settle(self.org, [self.uid(n) for n in names or self.people])

    async def hourly(self, doors: Doors | None = None) -> None:
        after = None
        while True:
            _, after = await (doors or self.doors).settle_page(self.org, after)
            if after is None:
                return

    async def user(self, name: str) -> dict:
        return await self.provider.get_document(self.people[name][0], C.USERS.value)

    async def set_user(self, name: str, **fields: object) -> None:
        key = self.people[name][0]
        await self.provider.batch_update_nodes([{"_key": key, "id": key, **fields}], C.USERS.value)

    async def waiting(self, external_id: str = "doc", entity: str = "item") -> dict[str, bool]:
        async with self.processor.data_store_provider.transaction() as tx:
            found = await self.rows.read_waiting(tx.txn, self.org, self.conn, [self.id(entity, external_id)])
        return {w.address: w.ready for w in found}

    async def grants(self, name: str) -> list[str]:
        found = await self.rows.page_grants(self.org, C.USERS.value, self.people[name][0], "", 1000)
        return sorted(g.address for g in found)

    async def penned(self, address: str) -> int:
        return len(await self.rows.page_grants(self.org, C.PEOPLE.value, pen_id(self.org, address), "", 1000))

    async def push(self, *entries: Any) -> list[tuple]:  # noqa: ANN401
        return answers(await self.writer.apply(self.ctx, list(entries)))

    async def takes_over(self, new: str, old: str) -> None:
        """``old`` gets another address, and ``new`` the one it had."""
        address = f"{old}@x.io"
        lives = {n: self.accounts[f"{n}@x.io"].life for n in (old, new)}
        await self.set_user(old, email=f"{old}-later@x.io")
        await self.set_user(new, email=address)
        self.accounts[f"{old}-later@x.io"] = AddressAnswer(self.uid(old), lives[old])
        self.accounts[address] = AddressAnswer(self.uid(new), lives[new], used_before=True)
        self.accounts.pop(f"{new}@x.io", None)


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def d(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Doored]:
    # A database of its own: the schema of a collection is written once, and the other tests' one may be older.
    provider = await (connect_arango(logger, "custom_source_doors") if request.param == "arango" else _connect(request.param, monkeypatch))
    await provider.ensure_schema()
    source = Doored(provider)
    with for_org(source.org, job="custom-source-test"):
        await source.seed()
        try:
            yield source
        finally:
            try:
                await source.clean()
            finally:
                await _disconnect(provider)


# -- the door ----------------------------------------------------------------------------------------------------


async def test_door_needs_account_and_life(d: Doored) -> None:
    assert await d.push(box(), doc("doc", "ann")) == [STORED, STORED]
    assert await d.who("doc") == set(), "nobody opened the node"
    await d.settle("ann")
    assert await d.who("doc") == {"ann"}
    # The node now names another account: what it carries is not that one's.
    await d.set_user("ann", userId="uid-new")
    assert await d.who("doc") == set()


async def test_what_was_cached_is_dropped_after_the_node_was_opened_for_the_life(d: Doored) -> None:
    await d.settle("ann")
    assert d.bumped == [(d.uid("ann"), d.uid("ann"), "life-1")]
    user = await d.user("ann")
    assert (user["pushOpenFor"], user["pushOwnerAccount"], user["pushOwnerLife"].partition(":")[0], user["pushCheck"]) == \
        (d.uid("ann"), d.uid("ann"), "life-1", "")


async def test_a_closed_node_is_used_again_only_after_its_grants_are_gone(d: Doored) -> None:
    await d.settle("ann")
    await d.push(box(), doc("doc", "ann"))
    assert await d.who("doc") == {"ann"}
    await d.provider.close_push_doors(d.org, [d.uid("ann")])
    assert await d.who("doc") == set()
    user = await d.user("ann")
    assert not {k for k in user if k.startswith("push") and user[k]}
    # The account is back in a new life. A push must not make the node that life's while it carries the old grant.
    d.accounts["ann@x.io"] = AddressAnswer(d.uid("ann"), "life-2")
    assert await d.push(doc("new", "ann")) == [STORED]
    assert (await d.grants("ann"), await d.waiting("new")) == (["ann@x.io"], {"ann@x.io": False})
    assert not (await d.user("ann")).get("pushOwnerAccount")
    await d.settle("ann")
    assert (await d.user("ann"))["pushOwnerLife"].startswith("life-2:")
    assert (await d.who("doc"), await d.grants("ann")) == (set(), [])
    assert (await d.waiting("doc"), await d.waiting("new")) == ({"ann@x.io": True}, {"ann@x.io": True})


async def test_the_grants_of_a_closed_account_on_hold_wait_for_the_next_owner(d: Doored) -> None:
    await d.settle("ann")
    await d.push(box(), doc("doc", "ann"))
    await d.provider.close_push_doors(d.org, [d.uid("ann")])
    d.accounts["ann@x.io"] = AddressAnswer(d.uid("ann"), "life-2", on_hold=True)
    await d.hourly()
    assert (await d.grants("ann"), await d.waiting()) == ([], {"ann@x.io": False})
    assert not (await d.user("ann")).get("pushOpenFor")
    await d.takes_over("bob", "ann")
    await d.settle("bob")
    assert await d.waiting() == {"ann@x.io": True}


async def test_no_door_is_opened_while_the_store_might_refuse_to_close_it(d: Doored, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(d.provider, "can_open_push_doors", AsyncMock(return_value=False))
    before = await d.user("ann")
    await d.settle("ann")
    assert (await d.user("ann"), d.bumped) == (before, [])


async def test_each_opening_has_its_own_life_value_and_keeps_the_grants(d: Doored) -> None:
    await d.settle("ann")
    await d.push(box(), doc("doc", "ann"))
    first = (await d.user("ann"))["pushOwnerLife"]
    await d.settle("ann")       # Already open: this is no new opening.
    assert (await d.user("ann"))["pushOwnerLife"] == first
    await d.set_user("ann", pushOpenFor="")
    d.bumped.clear()
    await d.settle("ann")
    again = (await d.user("ann"))["pushOwnerLife"]
    assert again != first and again.startswith("life-1:")
    assert d.bumped == [(d.uid("ann"), d.uid("ann"), "life-1")]
    assert await d.who("doc") == {"ann"}


async def test_a_cache_that_could_not_be_dropped_is_dropped_by_the_next_pass(d: Doored) -> None:
    with pytest.raises(Halt):
        await d.new_doors(bump=AsyncMock(side_effect=Halt)).settle(d.org, [d.uid("ann")])
    assert d.bumped == []
    await d.hourly()
    assert (d.uid("ann"), d.uid("ann"), "life-1") in d.bumped
    assert (await d.user("ann"))["pushCheck"] == ""


async def test_open_checks_owner_and_nonce_in_one_write(d: Doored) -> None:
    async def another_attempt(org_id: str, addresses: Any) -> dict:  # noqa: ANN401
        await d.set_user("ann", pushCheck=f"{d.uid('ann')}:other")
        return await d.ask(org_id, addresses)

    await d.new_doors(ask=another_attempt).settle(d.org, [d.uid("ann")])
    assert not (await d.user("ann")).get("pushOpenFor"), "a newer attempt replaced the nonce"

    async def changes_hands(org_id: str, addresses: Any) -> dict:  # noqa: ANN401
        await d.set_user("ann", pushOwnerAccount="uid-else", pushOwnerLife="life-9")
        return await d.ask(org_id, addresses)

    await d.new_doors(ask=changes_hands).settle(d.org, [d.uid("ann")])
    assert not (await d.user("ann")).get("pushOpenFor")


@pytest.mark.parametrize("answer", ["held", "failed"])
async def test_a_held_account_and_a_failed_answer_open_nothing(d: Doored, answer: str) -> None:
    d.accounts["ann@x.io"] = AddressAnswer(d.uid("ann"), "life-1", on_hold=True, used_before=True)
    if answer == "failed":
        with pytest.raises(NoAnswer):
            await d.new_doors(ask=AsyncMock(side_effect=NoAnswer("x"))).settle(d.org, [d.uid("ann")])
    else:
        await d.settle("ann")
    assert not (await d.user("ann")).get("pushOpenFor")


# -- a push ------------------------------------------------------------------------------------------------------


async def test_a_failed_answer_fails_the_push_and_writes_nothing(d: Doored) -> None:
    d.writer._ask = AsyncMock(side_effect=NoAnswer("x"))
    assert [a[3] for a in await d.push(box(), doc("doc", "ann"))] == [None, "not_processed"]
    assert await d.record("doc") is None


async def test_push_to_a_renamed_suspended_account_waits(d: Doored) -> None:
    # Ann's address was given up by an account that is on hold: the service names nobody, and that it was used.
    d.accounts["ann@x.io"] = AddressAnswer(None, "", on_hold=True, used_before=True)
    assert await d.push(box(), doc("doc", "ann", "bob")) == [STORED, STORED]
    assert await d.waiting() == {"ann@x.io": False}
    assert await d.grants("ann") == []
    await d.settle()
    assert await d.who("doc") == {"bob"}


async def test_an_address_nobody_had_goes_to_a_pen_and_to_the_person_that_joins(d: Doored) -> None:
    del d.accounts["cat@x.io"]
    await d.push(box(), doc("doc", "cat"))
    assert (await d.penned("cat@x.io"), await d.waiting()) == (1, {})
    await d.settle()
    assert await d.who("doc") == set()
    d.accounts["cat@x.io"] = AddressAnswer(d.uid("cat"), "life-1")
    d.dropped.clear()
    await d.settle("cat")
    assert await d.who("doc") == {"cat"}
    assert d.dropped == [(d.org, d.conn)]
    assert await d.penned("cat@x.io") == 0
    assert await d.rows.page_pens(d.org, "", 10) == []


def team(version: int, *names: str) -> Change:
    return Change("group", "team", version=version, content=Content(title="team"), access=access(version, "none", *names))


@pytest.mark.parametrize("join_comes", ["between its read and its write", "while the removal is open"])
@pytest.mark.parametrize("how", ["address", "whole list", "group member"])
async def test_a_join_that_overlaps_a_removal_leaves_no_access(
    d: Doored, monkeypatch: pytest.MonkeyPatch, how: str, join_comes: str,
) -> None:
    del d.accounts["cat@x.io"]
    if how == "group member":
        await d.push(team(1, "cat"), box(), doc("doc", grants=(Grant("group", id="team"),)))
        removal = team(2)
    else:
        await d.push(box(), doc("doc", "cat"))
        removal = doc("doc", version=2) if how == "whole list" else \
            AccessChange("item", "doc", version=2, base_version=1, remove=to("cat"))
    assert await d.penned("cat@x.io") == 1
    d.accounts["cat@x.io"] = AddressAnswer(d.uid("cat"), "life-1")
    joins: list[asyncio.Task] = []

    async def start_join() -> None:
        if not joins:
            joins.append(asyncio.create_task(d.settle("cat")))
            await asyncio.wait(joins, timeout=1)      # done, refused, or waiting for the removal

    names = ["stored_grants"] if join_comes == "between its read and its write" else ["change_access", "replace_access"]
    for name in names:
        async def then_join(*args: Any, _real: Any = getattr(gw, name), **kwargs: Any) -> Any:  # noqa: ANN401
            found = await _real(*args, **kwargs)
            await start_join()
            return found

        monkeypatch.setattr(gw, name, then_join)
    assert [a[3] for a in await d.push(removal)] == [None]
    await asyncio.gather(*joins, return_exceptions=True)
    await d.hourly()
    assert joins
    assert await d.who("doc") == set()
    assert (await d.waiting(), await d.penned("cat@x.io"), await d.grants("cat")) == ({}, 0, [])


async def test_a_join_that_meets_a_push_is_not_lost(d: Doored, monkeypatch: pytest.MonkeyPatch) -> None:
    """The account joins while a push is writing another grant to the pen of its address."""
    del d.accounts["cat@x.io"]
    await d.push(box(), doc("one", "cat"))
    joins, real = [], gw.replace_access

    async def then_join(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        found = await real(*args, **kwargs)
        if not joins:
            d.accounts["cat@x.io"] = AddressAnswer(d.uid("cat"), "life-1")
            joins.append(asyncio.create_task(d.settle("cat")))
            await asyncio.wait(joins, timeout=1)
        return found

    monkeypatch.setattr(gw, "replace_access", then_join)
    assert [a[3] for a in await d.push(doc("two", "cat"))] == [None]
    await asyncio.gather(*joins, return_exceptions=True)
    await d.hourly()
    assert joins
    assert (await d.who("one"), await d.who("two")) == ({"cat"}, {"cat"})
    assert await d.penned("cat@x.io") == 0


async def test_a_person_that_joined_between_lookup_and_write_gets_the_grant(d: Doored) -> None:
    async def ask_then_join(org_id: str, addresses: Any) -> dict:  # noqa: ANN401
        d.accounts.pop("cat@x.io", None)
        answered = await d.ask(org_id, addresses)
        d.accounts["cat@x.io"] = AddressAnswer(d.uid("cat"), "life-1")
        await d.settle("cat")
        return answered

    d.writer._ask = ask_then_join
    await d.push(box(), doc("doc", "cat"))
    assert await d.who("doc") == set()
    await d.hourly()
    assert await d.who("doc") == {"cat"}


async def test_one_node_that_cannot_be_closed_keeps_nobody_else_open(d: Doored, monkeypatch: pytest.MonkeyPatch) -> None:
    await d.settle()
    await d.push(box(), doc("doc", "ann", "bob"))
    for name in ("ann", "bob"):
        d.accounts[f"{name}@x.io"] = AddressAnswer(d.uid(name), "life-2", on_hold=True, used_before=True)
    stuck = min(d.people[n][0] for n in ("ann", "bob"))     # the first that the pass looks at
    doors = d.new_doors()
    clean = doors._clean

    async def fails(org_id: str, person: Any) -> bool:  # noqa: ANN401
        if person.id == stuck:
            raise RuntimeError("no")
        return await clean(org_id, person)

    monkeypatch.setattr(doors, "_clean", fails)
    await d.hourly(doors)
    assert await d.who("doc") == {n for n in ("ann", "bob") if d.people[n][0] == stuck}
    await d.hourly()
    assert await d.who("doc") == set()


async def test_every_pass_checks_every_open_node(d: Doored, monkeypatch: pytest.MonkeyPatch) -> None:
    """Whether passes are an hour or a day apart, and whenever they run: nobody waits for more than the next one."""
    await d.settle()
    monkeypatch.setattr(doors_module, "OPEN", 1, raising=False)     # more than one step
    asked: set[str] = set()

    async def ask(org_id: str, addresses: Any) -> dict:  # noqa: ANN401
        asked.update(addresses)
        return await d.ask(org_id, addresses)

    for _ in range(2):
        asked.clear()
        await d.hourly(d.new_doors(ask=ask))
        assert asked == {f"{n}@x.io" for n in d.people}


async def test_a_pass_writes_nothing_to_people_it_cannot_open(d: Doored) -> None:
    """Somebody on hold and a connector's user without an account come back in every pass."""
    d.accounts["ann@x.io"] = AddressAnswer(d.uid("ann"), "", on_hold=True, used_before=True)
    d.accounts["bob@x.io"] = AddressAnswer(None, "", on_hold=False, used_before=False)
    before = {n: await d.user(n) for n in ("ann", "bob")}
    await d.hourly()
    assert {n: await d.user(n) for n in ("ann", "bob")} == before
    assert (await d.user("cat")).get("pushOpenFor") == d.uid("cat")
    d.accounts["ann@x.io"] = AddressAnswer(d.uid("ann"), "", on_hold=False, used_before=True)
    await d.hourly()
    assert (await d.user("ann")).get("pushOpenFor") == d.uid("ann"), "confirmed since"


@pytest.mark.parametrize("on_hold", [True, False])
async def test_an_open_node_of_an_earlier_life_is_closed_by_the_next_pass(d: Doored, on_hold: bool) -> None:
    """The account came back without the closing step, or the graph is older than the accounts."""
    await d.settle("ann", "bob")
    await d.push(box(), doc("doc", "ann", "bob"))
    d.accounts["ann@x.io"] = AddressAnswer(d.uid("ann"), "life-2", on_hold=on_hold, used_before=True)
    bob = await d.user("bob")
    await d.hourly()
    assert await d.who("doc") == {"bob"}
    assert await d.waiting() == {"ann@x.io": not on_hold}
    assert await d.user("bob") == bob, "nothing was done to somebody whose life is the same"


async def test_a_person_brought_back_unclosed_reads_nothing_from_before_once_the_graph_is_closed(d: Doored, monkeypatch: pytest.MonkeyPatch) -> None:
    """An older release switched the account on again. The user service's pass sends it through the route of every return, and leaves it on."""
    await d.settle("ann", "bob")
    await d.push(box("box", "ann", "bob"), doc("doc", "ann", "bob"))
    await d.indexed("doc", "vrid-early")
    # The search and the list show what a run has indexed.
    record = d.id("item", "doc")
    await d.provider.batch_update_nodes([{"_key": record, "id": record, "indexingStatus": "COMPLETED", "hasIndexedCopy": True}], C.RECORDS.value)

    async def reads(name: str) -> dict[str, bool]:
        uid = d.uid(name)
        searched = await d.provider.get_accessible_virtual_record_ids(uid, d.org, raise_on_error=True)
        opened = await d.provider.check_record_access_with_details(uid, d.org, record)
        listed, _ = await d.provider.record_filter_readable(
            uid, d.org, connector_ids=[d.conn], filters=None, time_range=None, ceiling=1000)
        return {"search": "vrid-early" in searched, "open": opened is not None, "list": "vrid-early" in listed}

    everything, nothing = dict.fromkeys(("search", "open", "list"), True), dict.fromkeys(("search", "open", "list"), False)
    d.accounts["ann@x.io"] = AddressAnswer(d.uid("ann"), "life-2", on_hold=True, used_before=True)
    assert (await reads("ann"), await reads("bob")) == (everything, everything), "before the pass"

    bumped: list[str] = []
    monkeypatch.setattr(entity_routes, "get_permission_epochs", lambda: SimpleNamespace(bump=AsyncMock(side_effect=bumped.extend)))
    request = SimpleNamespace(state=SimpleNamespace(user={"orgId": d.org}), app=SimpleNamespace(state=SimpleNamespace(graph_provider=d.provider)))
    answer = await entity_routes.close_push_doors_route(request, entity_routes.PushDoorCloseRequest(userIds=[d.uid("ann")]))
    assert (answer.status_code, len(bumped)) == (200, 1)
    assert (await reads("ann"), await reads("bob")) == (nothing, everything), "after the pass"

    await d.hourly()
    await d.push(doc("doc", "ann", "bob", version=2))
    assert (await reads("ann"), await reads("bob")) == (nothing, everything), "on hold until an administrator confirms"


async def test_an_account_that_takes_over_a_person_leaves_the_pen(d: Doored) -> None:
    """A join hands over what other connectors gave the person; a pen is not found by its address there."""
    del d.accounts["cat@x.io"]
    await d.push(box(), doc("doc", "cat"))
    await d.provider.migrate_person_to_user("cat@x.io", d.people["cat"][0], d.org)
    assert (await d.penned("cat@x.io"), await d.grants("cat")) == (1, [])


async def test_a_new_account_at_a_removed_ones_address_gets_nothing_until_it_is_confirmed(d: Doored, monkeypatch: pytest.MonkeyPatch) -> None:
    """The removed account gives its address up and keeps its own node; what was and is pushed for the address waits."""
    monkeypatch.setattr(doors_module, "doors_for", lambda *_: d.doors)
    monkeypatch.setattr(entity, "notify_principals_changed", AsyncMock())
    await d.settle("ann")
    await d.push(box(), doc("old", "ann"))
    assert await d.who("old") == {"ann"}
    # Ann is removed: closed, switched off, and her node still carries the mark of an account.
    await d.provider.close_push_doors(d.org, [d.uid("ann")])
    await d.set_user("ann", isActive=False, connectorStub=False)
    new = f"uid-new-{d.conn}"
    d.accounts["ann@x.io"] = AddressAnswer(new, "life-1", on_hold=True, used_before=True)

    container = MagicMock(connectors_map={}, data_store=AsyncMock())
    events = entity.EntityEventService(logger, d.provider, container)
    monkeypatch.setattr(events, "_get_or_create_knowledge_base", AsyncMock())
    assert await events.process_event("userAdded", {
        "orgId": d.org, "userId": new, "email": "ann@x.io", "fullName": "New", "syncAction": "none"})
    [node] = await d.provider.get_nodes_by_filters(C.USERS.value, {"orgId": d.org, "userId": new}, raise_on_error=True)
    d.people["new"] = (node.get("id") or node.get("_key"), new)
    assert d.people["new"][0] != d.people["ann"][0]
    assert (await d.user("ann"))["email"] == released_address(d.uid("ann"))
    await d.provider.batch_create_edges(
        [{"from_id": d.people["new"][0], "from_collection": C.USERS.value, "to_id": d.conn, "to_collection": C.APPS.value,
          "syncState": "COMPLETED", "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "lastSyncUpdate": 1}], C.USER_APP_RELATION.value)

    await d.push(doc("later", "ann"))
    await d.hourly()
    assert (await d.who("old"), await d.who("later")) == (set(), set())
    assert await d.waiting("later") == {"ann@x.io": False}

    d.accounts["ann@x.io"] = AddressAnswer(new, "life-1", used_before=True)     # An admin says that it is the same person.
    await d.settle("new")
    await d.push(doc("old", "ann"), doc("later", "ann"))
    assert (await d.who("old"), await d.who("later")) == ({"new"}, {"new"})


async def test_a_verified_address_brings_nothing_that_was_pushed_for_its_earlier_holder(d: Doored) -> None:
    """The removed account's node carries no mark of an account any more, as a connector's stub does not."""
    await d.settle("ann", "bob")
    await d.push(box(), doc("doc", "ann"))
    assert await d.who("doc") == {"ann"}
    await d.provider.close_push_doors(d.org, [d.uid("ann")])
    await d.set_user("ann", isActive=False)
    d.accounts["ann@x.io"] = AddressAnswer(d.uid("bob"), "life-1", on_hold=True, used_before=True)

    assert (await d.provider.apply_verified_user_email(d.uid("bob"), d.org, "ann@x.io"))["mergedStubKeys"] == []
    assert (await d.who("doc"), await d.grants("bob"), await d.grants("ann")) == (set(), [], ["ann@x.io"])
    assert (await d.user("ann"))["email"] == released_address(d.uid("ann"))
    await d.hourly()
    assert (await d.who("doc"), await d.waiting(), await d.grants("ann")) == (set(), {"ann@x.io": False}, [])

    d.accounts["ann@x.io"] = AddressAnswer(d.uid("bob"), "life-1", used_before=True)      # An admin confirms it.
    await d.settle("bob")
    await d.push(doc("doc", "ann"))
    assert await d.who("doc") == {"bob"}


@pytest.mark.parametrize("in_all_team", [True, False])
async def test_an_account_of_an_older_release_is_not_merged_into_the_next_holder_of_its_address(
    d: Doored, monkeypatch: pytest.MonkeyPatch, in_all_team: bool,
) -> None:
    """Such a node has no ``kind``, ``connectorStub`` or ``defaultKnowledgeBaseId``. Its one mark is the "All" team, and
    an administrator can take the person out of that."""
    monkeypatch.setattr(entity, "notify_principals_changed", AsyncMock())
    monkeypatch.setattr(entity, "erase_skill_author", AsyncMock(return_value=(0, 0)))
    ann = d.people["ann"][0]
    assert not {"kind", "connectorStub", "defaultKnowledgeBaseId"} & {k for k, v in (await d.user("ann")).items() if v is not None}
    for name in ("bob", "ann"):
        await d.provider.add_user_to_all_team(d.org, d.people[name][0])
    await d.settle()
    await d.push(box(), doc("doc", "ann"))
    assert await d.who("doc") == {"ann"}
    if not in_all_team:
        await d.provider.batch_delete_edges([{"from_id": ann, "from_collection": C.USERS.value, "to_id": f"all_{d.org}",
                                              "to_collection": C.TEAMS.value}], C.PERMISSION.value)

    await d.provider.close_push_doors(d.org, [d.uid("ann")])
    events = entity.EntityEventService(logger, d.provider, MagicMock(connectors_map={}, data_store=AsyncMock()))
    for step in ("_stop_running_answers", "_unlink_source_accounts", "_remove_mcp_data", "_remove_personal_toolsets",
                 "_remove_api_toolset_data", "_remove_personal_oauth_apps", "_after_user_deactivated"):
        monkeypatch.setattr(events, step, AsyncMock())
    assert await events.process_event("userDeleted", {"orgId": d.org, "userId": d.uid("ann"), "email": "ann@x.io"})
    assert (await d.user("ann"))["kind"] == "human", "a removal proves that it was an account"

    d.accounts["ann@x.io"] = AddressAnswer(d.uid("bob"), "life-1", on_hold=True, used_before=True)
    assert (await d.provider.apply_verified_user_email(d.uid("bob"), d.org, "ann@x.io"))["mergedStubKeys"] == []
    assert await d.who("doc") == set()
    await d.settle("bob")
    await d.hourly()
    assert (await d.who("doc"), await d.waiting()) == (set(), {"ann@x.io": False})


@pytest.mark.parametrize("address", ["b@" + "x" * 330 + ".io", "b\x01b@x.io"])
async def test_an_address_the_user_service_refuses_keeps_nobody_else_shut(d: Doored, address: str) -> None:
    await d.set_user("bob", email=address)

    async def ask(org_id: str, addresses: Any) -> dict:  # noqa: ANN401
        assert address not in addresses, "the user service refuses the whole request"
        return await d.ask(org_id, addresses)

    await d.hourly(d.new_doors(ask=ask))
    assert {n for n in d.people if (await d.user(n)).get("pushOpenFor")} >= {"ann", "cat"}
    assert not (await d.user("bob")).get("pushOpenFor")


async def test_a_merge_fails_when_a_grant_arrived_since_the_nodes_were_chosen(d: Doored, monkeypatch: pytest.MonkeyPatch) -> None:
    """Merged, the grant would be gone, though its push was answered as applied."""
    await d.settle("ann", "bob")
    await d.push(box(), doc("doc", "ann"))
    with monkeypatch.context() as chosen_before:
        chosen_before.setattr(user_email_identity, "is_account_node", AsyncMock(return_value=False))
        with pytest.raises(RuntimeError, match="while it was being merged"):
            await d.provider.apply_verified_user_email(d.uid("bob"), d.org, "ann@x.io")
    assert await d.who("doc") == {"ann"}
    assert [(await d.user(n))["email"] for n in ("ann", "bob")] == ["ann@x.io", "bob@x.io"]
    d.accounts["ann@x.io"] = AddressAnswer(d.uid("bob"), "life-1", on_hold=True, used_before=True)
    assert (await d.provider.apply_verified_user_email(d.uid("bob"), d.org, "ann@x.io"))["mergedStubKeys"] == []
    await d.settle("bob")
    await d.hourly()
    assert (await d.grants("ann"), await d.grants("bob")) == (["ann@x.io"], []), "still hers while the new holder is on hold"
    assert await d.who("doc") == {"ann"}
    d.accounts["ann@x.io"] = AddressAnswer(d.uid("bob"), "life-1", used_before=True)
    await d.settle("bob")
    assert (await d.who("doc"), await d.waiting()) == (set(), {"ann@x.io": True})


async def test_a_merge_of_two_nodes_moves_no_grant_of_a_custom_source(d: Doored) -> None:
    """Also when the grant arrives after the nodes to merge were chosen."""
    await d.settle("ann", "bob")
    await d.push(box("bobs", "bob"), box(), doc("doc", "ann"))
    merge = getattr(d.provider, "_absorb_graph_user_stub", None) or d.provider._absorb_user_stub
    async with d.processor.data_store_provider.transaction() as tx:
        await merge(d.people["bob"][0], d.people["ann"][0], tx.txn)
    assert await d.grants("bob") == ["bob@x.io"]
    assert await d.who("doc") == set()


async def test_a_merge_and_a_push_at_the_same_time_both_finish(d: Doored) -> None:
    """They lock the person and the source in another order. One may be refused; asked again it succeeds, nobody gets the
    other's grant, and a grant that was answered as applied is kept somewhere."""
    async def again(work: Any) -> Any:  # noqa: ANN401
        for _ in range(5):
            try:
                return await work()
            except Exception as error:
                failed = error
                await asyncio.sleep(0.05)
        raise failed

    merges = 0
    for n in range(8):
        name, entry = f"stub{n}", f"doc{n}"
        address = f"{name}@x.io"
        key = await add_user(d, name, address)
        d.accounts[address] = AddressAnswer(d.uid(name), "life-1")
        # A grant that the merge moves: it is written under the lock of this source.
        moved = {"from_id": key, "from_collection": C.USERS.value, "to_id": d.conn, "to_collection": C.APPS.value}
        await d.provider.batch_create_edges(
            [{**moved, "type": "USER", "role": "READER", "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], C.PERMISSION.value)

        async def push(entry: str = entry, name: str = name, later: float = 0.15 * n) -> None:
            await asyncio.sleep(later)     # first the push is ahead, in the last rounds the merge
            answer = (await d.push(box(), doc(entry, name)))[-1]
            assert answer[1] == "applied", answer

        async def merge(address: str = address) -> list[str]:
            return (await d.provider.apply_verified_user_email(d.uid("bob"), d.org, address))["mergedStubKeys"]

        _, merged = await asyncio.wait_for(asyncio.gather(again(push), again(merge)), 60)
        assert await d.grants("bob") == []
        merges += len(merged)
        if merged:
            assert await d.penned(address) or await d.waiting(entry)
            await d.provider.batch_delete_edges([{**moved, "from_id": d.people["bob"][0]}], C.PERMISSION.value)     # moved again next time
        else:
            assert await d.grants(name) == [address]
        await d.set_user("bob", email="bob@x.io")
    assert merges, "the merge never came first"


async def test_the_pen_of_a_used_address_waits(d: Doored) -> None:
    del d.accounts["cat@x.io"]
    await d.push(box(), doc("doc", "cat"))
    d.accounts["cat@x.io"] = AddressAnswer(d.uid("cat"), "life-1", used_before=True)
    await d.settle("cat")
    assert await d.who("doc") == set()
    assert await d.waiting() == {"cat@x.io": True}
    assert await d.push(box(), doc("doc", "cat")) == [UNCHANGED, ("unchanged", "applied", None, None)]
    assert await d.who("doc") == {"cat"}


async def test_second_address_leaves_a_waiting_row(d: Doored) -> None:
    d.accounts["ann-two@x.io"] = AddressAnswer(d.uid("ann"), "life-1", used_before=True)
    await d.push(box(), doc("doc", "ann"))
    change = AccessChange("item", "doc", version=2, base_version=1, add=to("ann-two"))
    assert answers(await d.writer.apply(d.ctx, [change]))[0][3] is None
    assert (await d.grants("ann"), await d.waiting()) == (["ann-two@x.io"], {"ann@x.io": False})
    await d.settle("ann")
    assert await d.waiting() == {"ann@x.io": True}
    # Taking the second away must not take what the first still gives, once it is sent again.
    answers(await d.writer.apply(d.ctx, [AccessChange("item", "doc", version=3, base_version=2, add=to("ann"), remove=to("ann-two"))]))
    assert (await d.grants("ann"), await d.waiting()) == (["ann@x.io"], {})
    assert await d.who("doc") == {"ann"}


async def test_an_address_leaves_the_node_that_had_it_on_the_entry(d: Doored) -> None:
    await d.push(box(), doc("doc", "ann"))
    await d.settle()
    await d.takes_over("bob", "ann")
    await d.settle()
    await d.push(doc("doc", "ann", version=2))
    assert await d.who("doc") == {"bob"}
    assert await d.grants("ann") == []


async def test_whole_list_and_delete_remove_rows(d: Doored) -> None:
    d.accounts["ann@x.io"] = AddressAnswer(None, "", used_before=True)
    d.accounts["bob@x.io"] = AddressAnswer(None, "", used_before=True)
    await d.push(box(), doc("doc", "ann", "bob"))
    assert await d.waiting() == {"ann@x.io": False, "bob@x.io": False}
    await d.push(doc("doc", "ann", version=2))
    assert await d.waiting() == {"ann@x.io": False}
    await d.writer.apply(d.ctx, [AccessChange("item", "doc", version=3, base_version=2, remove=to("ann"))])
    assert await d.waiting() == {}
    await d.push(doc("doc", "ann", version=4))
    await d.writer.delete(d.ctx, [DeleteTarget("item", "doc", 5)])
    assert await d.waiting() == {}


async def test_a_deleted_container_takes_what_waits_below_it(d: Doored) -> None:
    d.accounts["bob@x.io"] = AddressAnswer(d.uid("bob"), "life-1", on_hold=True, used_before=True)
    await d.push(box("box", "bob"), doc("doc", "ann", "bob"))
    assert (await d.waiting("box", "container"), await d.waiting()) == ({"bob@x.io": False}, {"bob@x.io": False})
    [outcome] = await d.writer.delete(d.ctx, [DeleteTarget("container", "box", 2, cascade=True)])
    assert (outcome.error, outcome.result) == (None, "applied")
    assert (await d.waiting("box", "container"), await d.waiting()) == ({}, {})


async def test_a_change_call_takes_a_ready_address_away(d: Doored) -> None:
    d.accounts["ann@x.io"] = AddressAnswer(d.uid("ann"), "life-1", on_hold=True, used_before=True)
    await d.push(box(), doc("doc", "ann"))
    d.accounts["ann@x.io"] = AddressAnswer(d.uid("ann"), "life-1", used_before=True)
    await d.settle("ann")
    assert await d.waiting() == {"ann@x.io": True}
    await d.writer.apply(d.ctx, [AccessChange("item", "doc", version=2, base_version=1, remove=to("ann"))])
    assert await d.waiting() == {}
    assert await d.who("doc") == set()


@pytest.mark.parametrize("call", ["list", "change"])
async def test_an_address_that_may_come_in_now_is_an_addition(d: Doored, monkeypatch: pytest.MonkeyPatch, call: str) -> None:
    """It waited until this push's answer. A removal that is still under way holds it back as it does any new reader."""
    d.accounts["bob@x.io"] = AddressAnswer(d.uid("bob"), "life-1", on_hold=True, used_before=True)
    await d.push(box(), doc("doc", "ann", "bob"))
    assert await d.waiting() == {"bob@x.io": False}
    d.accounts["bob@x.io"] = AddressAnswer(d.uid("bob"), "life-1", used_before=True)
    entry = doc("doc", "ann", "bob", "cat", version=2) if call == "list" else \
        AccessChange("item", "doc", version=2, base_version=1, add=to("bob"))
    facts = d.writer._facts

    async def removing(*args: Any) -> Any:  # noqa: ANN401
        return dataclasses.replace(await facts(*args), deleting_below=True)

    with monkeypatch.context() as patched:
        patched.setattr(d.writer, "_facts", removing)
        await d.push(entry)
    assert (await d.grants("bob"), await d.waiting()) == ([], {"bob@x.io": False})
    await d.push(entry)
    assert (await d.grants("bob"), await d.waiting()) == (["bob@x.io"], {})


@pytest.mark.parametrize("call", ["list", "change"])
async def test_an_answer_never_reads_as_if_a_held_person_had_access(d: Doored, call: str) -> None:
    """An address that waits counts as stored: sent again it is ``unchanged``, not a conflict. Nobody reads through it, so
    each such answer says ``email_pending`` again."""
    await d.settle()
    d.accounts["bob@x.io"] = AddressAnswer(d.uid("bob"), "life-1", on_hold=True, used_before=True)
    await d.writer.apply(d.ctx, [box(), doc("doc", "ann")])
    again = doc("doc", "ann", "bob", version=2) if call == "list" else \
        AccessChange("item", "doc", version=2, base_version=1, add=to("bob"))
    await d.writer.apply(d.ctx, [again])
    for entry, answered in (
        (again, "unchanged"),
        (AccessChange("item", "doc", version=3, base_version=2, add=to("bob", "cat")), "applied"),
    ):
        [outcome] = await d.writer.apply(d.ctx, [entry])
        assert (outcome.error, outcome.access) == (None, answered)
        assert [(w.code, w.ref) for w in outcome.warnings] == [("email_pending", "bob@x.io")]
        assert "bob" not in await d.who("doc")


# -- a confirmation ----------------------------------------------------------------------------------------------


async def test_the_same_bytes_are_readable_after_a_confirmation(d: Doored) -> None:
    d.accounts["ann@x.io"] = AddressAnswer(d.uid("ann"), "life-1", on_hold=True, used_before=True)
    entries = [box(), doc("doc", "ann")]
    await d.push(*entries)
    assert await d.push(*entries) == [UNCHANGED, UNCHANGED]
    d.accounts["ann@x.io"] = AddressAnswer(d.uid("ann"), "life-1", used_before=True)
    await d.settle("ann")
    assert await d.rows.count_ready(d.org, d.conn) == 1
    assert await d.push(*entries) == [UNCHANGED, ("unchanged", "applied", None, None)]
    assert await d.who("doc") == {"ann"}
    assert (await d.waiting(), await d.rows.count_ready(d.org, d.conn)) == ({}, 0)
    assert await d.push(*entries) == [UNCHANGED, UNCHANGED]


async def test_resend_needed_names_only_the_entry(d: Doored) -> None:
    d.accounts["ann@x.io"] = AddressAnswer(d.uid("ann"), "life-1", on_hold=True, used_before=True)
    await d.push(box(), doc("a", "ann"), doc("b", "ann", "bob"), doc("c", "bob"))
    d.accounts["ann@x.io"] = AddressAnswer(d.uid("ann"), "life-1", used_before=True)
    await d.settle("ann")
    a, b = sorted(d.id("item", x) for x in ("a", "b"))
    assert await d.rows.page_ready(d.org, d.conn, "", 1) == [(a, "item")]
    assert await d.rows.page_ready(d.org, d.conn, a, 10) == [(b, "item")]
    assert await d.rows.count_ready(d.org, d.conn) == 2


@pytest.mark.parametrize("job", ["removing", "adding", "checking"])
async def test_hold_lifted_around_each_job_phase(d: Doored, job: str) -> None:
    d.accounts["ann@x.io"] = AddressAnswer(d.uid("ann"), "life-1", on_hold=True, used_before=True)
    await d.push(box(), doc("doc", "ann"))
    row = await d.row("item", "doc")

    async def set_job(value: str | None) -> None:
        async with d.processor.data_store_provider.transaction() as tx:
            now = (await tx.lock_ingest_rows(d.org, d.conn, [RowKey(row.id, "item", "doc")]))[row.id]
            await tx.save_ingest_rows(d.org, [dataclasses.replace(now, list_job=value)])

    await set_job(job)
    d.accounts["ann@x.io"] = AddressAnswer(d.uid("ann"), "life-1", used_before=True)
    await d.settle("ann")
    assert await d.waiting() == {"ann@x.io": False}, "the job reads the row, so it stays as it was"
    await set_job(None)
    await d.hourly()
    assert await d.waiting() == {"ann@x.io": True}
    assert (await d.row("item", "doc")).adds_due


# -- an address that changes hands -------------------------------------------------------------------------------


async def test_sweep_deletes_the_other_persons_grant(d: Doored) -> None:
    entries = [box(), doc("doc", "ann"), doc("other", "cat")]
    await d.push(*entries)
    await d.settle()
    assert await d.who("doc") == {"ann"}
    d.dropped.clear()
    await d.takes_over("bob", "ann")
    await d.settle("bob")
    assert await d.who("doc") == set()
    assert (await d.grants("ann"), await d.waiting()) == ([], {"ann@x.io": True})
    assert (await d.user("ann"))["pushAddresses"] == []
    assert d.dropped == [(d.org, d.conn)], "a cached answer must not keep the entry open"
    await d.push(*entries)
    assert await d.who("doc") == {"bob"}
    assert await d.who("other") == {"cat"}


async def test_the_hourly_pass_finds_an_address_that_changed_hands(d: Doored) -> None:
    await d.push(box(), doc("doc", "ann"))
    await d.settle()
    await d.takes_over("bob", "ann")
    await d.hourly()
    assert await d.who("doc") == set()
    assert await d.waiting() == {"ann@x.io": True}


async def test_a_new_life_of_the_account_starts_without_the_old_grants(d: Doored) -> None:
    await d.push(box(), doc("doc", "ann"))
    await d.settle()
    await d.set_user("ann", pushOpenFor="")
    d.accounts["ann@x.io"] = AddressAnswer(d.uid("ann"), "life-2", used_before=True)
    await d.settle("ann")
    assert await d.who("doc") == set()
    assert (await d.user("ann"))["pushOwnerLife"].startswith("life-2:")
    assert await d.waiting() == {"ann@x.io": True}


async def test_slow_cleaning_page_does_nothing(d: Doored, monkeypatch: pytest.MonkeyPatch) -> None:
    """A second pass cleaned the node and opened it while the first held a page: that page writes nothing."""
    await d.push(box(), doc("doc", "ann"))
    await d.settle()
    await d.set_user("ann", pushOpenFor="")
    d.accounts["ann@x.io"] = AddressAnswer(d.uid("ann"), "life-2")
    slow, pages = d.new_doors(), d.doors._pages

    async def late(org_id: str, collection: str, node_id: str, address: Any, change: Any) -> bool:  # noqa: ANN401
        held = await d.rows.page_grants(org_id, collection, node_id, "", 10)
        await d.settle("ann")
        await d.push(doc("doc", "ann", version=2))
        assert await d.who("doc") == {"ann"}
        return await slow._write(lambda tx: change(tx, d.conn, held))

    assert pages
    monkeypatch.setattr(slow, "_pages", late)
    await slow.settle(d.org, [d.uid("ann")])
    assert await d.who("doc") == {"ann"}
    assert await d.waiting() == {}


async def test_an_address_shared_by_two_accounts_on_one_entry_gives_each_its_own(d: Doored) -> None:
    await d.push(box(), doc("doc", "ann", "bob"))
    await d.settle()
    assert await d.who("doc") == {"ann", "bob"}
    await d.takes_over("bob", "ann")
    await d.settle()
    # Bob's node holds bob@, which is nobody's now; ann@ is Bob's and waits for the source.
    assert "ann" not in await d.who("doc")
    await d.push(doc("doc", "ann", version=2))
    assert await d.who("doc") == {"bob"}


# -- purge, other orgs, a stop at every step ---------------------------------------------------------------------


async def test_a_purge_hands_nothing_on(d: Doored) -> None:
    await d.push(box("box", "ann"), doc("doc", "ann"))
    await d.settle()
    await d.doors.give_back(d.org, d.people["ann"][0])
    assert await d.grants("ann") == []
    assert (await d.waiting(), await d.waiting("box", "container")) == ({"ann@x.io": False}, {"ann@x.io": False})


async def test_another_org_reads_and_changes_nothing(d: Doored) -> None:
    del d.accounts["cat@x.io"]
    d.accounts["bob@x.io"] = AddressAnswer(None, "", used_before=True)
    await d.push(box(), doc("doc", "ann", "bob", "cat"))
    await d.settle()
    other, node = "f" * 24, d.people["ann"][0]
    entry = d.id("item", "doc")

    async def as_other() -> None:
        with for_org(other, job="custom-source-test"):
            assert await d.rows.persons(other, [d.uid("ann")]) == []
            assert await d.rows.holders_of(other, ["ann@x.io"]) == []
            assert await d.rows.page_grants(other, C.USERS.value, node, "", 10) == []
            assert await d.rows.page_pens(other, "", 10) == []
            assert await d.rows.waiting_addresses(other, "", 10) == []
            assert await d.rows.page_waiting(other, "bob@x.io", "", 10) == []
            assert await d.rows.count_ready(other, d.conn) == 0
            await d.doors.give_back(other, node)
            async with d.processor.data_store_provider.transaction() as tx:
                assert await d.rows.read_waiting(tx.txn, other, d.conn, [entry]) == []
                assert await d.rows.delete_waiting(tx.txn, other, d.conn, [entry]) == 0
                with pytest.raises(ValueError):
                    await d.rows.save_waiting(tx.txn, other, [WaitingRow(d.org, d.conn, entry, "item", "bob@x.io")])

    # An organisation cannot be bound inside another.
    await asyncio.create_task(as_other(), context=contextvars.Context())
    assert await d.who("doc") == {"ann"}
    assert await d.waiting() == {"bob@x.io": False}
    assert await d.penned("cat@x.io") == 1
    assert pen_id(other, "cat@x.io") != pen_id(d.org, "cat@x.io")


# -- the first source of an organization that has people -----------------------------------------------------------


async def crowd(d: Doored, count: int) -> list[str]:
    """People who were there before the source, next to ann, bob and cat; the names of all of them."""
    for n in (f"p{i:03}" for i in range(count)):
        d.people[n] = (f"u-{n}-{d.conn}", f"uid-{n}-{d.conn}")
        d.accounts[f"{n}@x.io"] = AddressAnswer(d.uid(n), "life-1")
    await d.provider.batch_upsert_nodes(
        [{"_key": k, "id": k, "userId": u, "orgId": d.org, "email": f"{n}@x.io", "isActive": True,
          "createdAtTimestamp": 1, "updatedAtTimestamp": 1} for n, (k, u) in d.people.items()], C.USERS.value)
    await d.provider.batch_create_edges(
        [{"from_id": k, "from_collection": C.USERS.value, "to_id": d.org, "to_collection": C.ORGS.value, "entityType": "ORGANIZATION",
          "createdAtTimestamp": 1, "updatedAtTimestamp": 1} for k, _ in d.people.values()], C.BELONGS_TO.value)
    await d.provider.batch_create_edges(
        [{"from_id": k, "from_collection": C.USERS.value, "to_id": d.conn, "to_collection": C.APPS.value, "syncState": "COMPLETED",
          "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "lastSyncUpdate": 1} for k, _ in d.people.values()], C.USER_APP_RELATION.value)
    return sorted(d.people)


async def opened(d: Doored) -> set[str]:
    return {n for n in d.people if (await d.user(n)).get("pushOpenFor") == d.uid(n)}


@pytest.mark.parametrize("pushed", ["before", "after"])
async def test_people_from_before_the_first_source_read_what_it_lists(d: Doored, monkeypatch: pytest.MonkeyPatch, pushed: str) -> None:
    monkeypatch.setattr(doors_module, "PERSONS", 2)
    names = await crowd(d, 5)
    d.accounts["bob@x.io"] = AddressAnswer(d.uid("bob"), "life-1", on_hold=True, used_before=True)
    d.accounts["cat@x.io"] = AddressAnswer(d.uid("cat"), "life-1", used_before=True)
    if pushed == "before":
        await d.push(box(), doc("doc", *names))
        assert await d.who("doc") == set()
    await d.doors.settle_org(d.org)
    assert await opened(d) == set(names) - {"bob"}
    if pushed == "after":
        await d.push(box(), doc("doc", *names))
    assert await d.who("doc") == set(names) - {"bob"}
    assert await d.waiting() == {"bob@x.io": False}
    assert (await d.user("bob")).get("pushOwnerAccount") in (None, "")


async def test_a_run_for_a_new_source_that_was_cut_short_is_done_by_the_next(d: Doored, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doors_module, "PERSONS", 2)
    names = await crowd(d, 5)

    async def marked() -> set[str]:
        return {n for n in names if (await d.user(n)).get("pushCheck")} - await opened(d)

    async def once(org_id: str, addresses: Any) -> dict:  # noqa: ANN401
        if len(await opened(d)) == 4 and await marked():     # in the middle of opening the third page
            raise Halt
        return await d.ask(org_id, addresses)

    with pytest.raises(Halt):
        await d.new_doors(ask=once).settle_org(d.org)
    assert len(await opened(d)) == 4
    assert await marked(), "stopped with somebody marked and not open"
    lives = {n: (await d.user(n))["pushOwnerLife"] for n in await opened(d)}
    await d.doors.settle_org(d.org)
    assert await opened(d) == set(names)
    assert {n: (await d.user(n))["pushOwnerLife"] for n in lives} == lives, "an open one is left alone"


async def test_people_who_join_or_leave_while_a_first_source_is_made(d: Doored, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doors_module, "PERSONS", 2)
    await crowd(d, 2)
    await d.push(box(), doc("doc", "ann", "bob", "cat"))
    late, joined = "a-late", []

    async def meanwhile(org_id: str, addresses: Any) -> dict:  # noqa: ANN401
        found = await d.ask(org_id, addresses)
        if "ann@x.io" in addresses:       # Removed after Node answered for her and before the door opens.
            d.accounts["ann@x.io"] = AddressAnswer(None, None, used_before=True)
            await d.provider.close_push_doors(d.org, [d.uid("ann")])
        if not joined:
            # Its key sorts before the page the run is at, so the run cannot see it: its own event finds the source.
            joined.append(late)
            d.people[late] = (f"a-{d.conn}", f"uid-late-{d.conn}")
            d.accounts[f"{late}@x.io"] = AddressAnswer(d.uid(late), "life-1")
            await d.provider.batch_upsert_nodes(
                [{"_key": d.people[late][0], "id": d.people[late][0], "userId": d.uid(late), "orgId": d.org,
                  "email": f"{late}@x.io", "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], C.USERS.value)
            assert await doors_module.has_source(d.processor.data_store_provider, d.org)
            await d.settle(late)
        return found

    await d.new_doors(ask=meanwhile).settle_org(d.org)
    assert await opened(d) == set(d.people) - {"ann"}
    assert await d.who("doc") == {"bob", "cat"}


async def test_making_a_source_does_not_wait_for_the_people(d: Doored, monkeypatch: pytest.MonkeyPatch) -> None:
    """And an answer that fails is asked for again."""
    monkeypatch.setattr(doors_module, "_WAITS", (0.01,))
    go, asked = asyncio.Event(), []

    async def slow(org_id: str, addresses: Any) -> dict:  # noqa: ANN401
        await go.wait()
        asked.append(org_id)
        if len(asked) == 1:
            raise ConnectionError
        return await d.ask(org_id, addresses)

    monkeypatch.setattr(doors_module, "doors_for", lambda *_: d.new_doors(ask=slow))
    task = doors_module.open_soon(d.processor.data_store_provider, None, d.org)
    await asyncio.sleep(0)
    assert not task.done()
    go.set()
    await task
    assert await opened(d) == set(d.people)


async def test_an_opening_that_keeps_failing_is_left_to_the_pass(d: Doored, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doors_module, "_WAITS", (0.01,))
    monkeypatch.setattr(doors_module, "doors_for", lambda *_: d.new_doors(ask=AsyncMock(side_effect=ConnectionError)))
    await doors_module.open_soon(d.processor.data_store_provider, None, d.org)
    assert await opened(d) == set()
    await d.hourly()
    assert await opened(d) == set(d.people)


async def test_a_push_opens_the_people_it_names(d: Doored, monkeypatch: pytest.MonkeyPatch) -> None:
    """What opens them at the source's creation may have died with its process."""
    d.accounts["bob@x.io"] = AddressAnswer(d.uid("bob"), "life-1", on_hold=True, used_before=True)
    tasks = []
    monkeypatch.setattr(doors_module, "doors_for", lambda *_: d.doors)
    monkeypatch.setattr(d.writer, "_open_people", lambda org, accounts: tasks.append(
        (accounts, doors_module.open_soon(d.processor.data_store_provider, None, org, accounts))))
    [_, outcome] = await d.writer.apply(d.ctx, [box(), doc("doc", "ann", "bob")])
    assert {w.ref for w in outcome.warnings if w.code == "email_pending"} == {"ann@x.io", "bob@x.io"}, "neither reads it yet"
    await asyncio.gather(*(t for _, t in tasks))
    assert [accounts for accounts, _ in tasks] == [[d.uid("ann")]]
    assert await opened(d) == {"ann"}
    assert await d.who("doc") == {"ann"}
    [outcome] = await d.writer.apply(d.ctx, [doc("doc", "ann", version=2)])
    assert (outcome.warnings, len(tasks)) == ((), 1), "nobody is closed any more"


async def test_an_org_without_a_source_and_another_org_are_left_alone(d: Doored) -> None:
    await d.set_source(ingestMode=None)
    await d.provider.batch_update_nodes([{"_key": d.other_conn, "id": d.other_conn, "ingestMode": None}], C.APPS.value)
    await d.doors.settle_org(d.org)
    assert await opened(d) == set()
    await d.set_source(ingestMode="push")

    async def as_other() -> None:
        with for_org("f" * 24, job="custom-source-test"):
            await d.doors.settle_org("f" * 24)

    await asyncio.create_task(as_other(), context=contextvars.Context())
    assert await opened(d) == set()


async def test_a_stop_after_any_step_is_finished_by_the_next_pass(d: Doored, monkeypatch: pytest.MonkeyPatch) -> None:
    """Three hand-overs at once (a changed address, a new life, a pen), stopped after the first, second, … write."""
    monkeypatch.setattr(doors_module, "PAGE", 1)
    version = 0
    for stop in range(1, 60):
        version += 1
        d.accounts = {f"{n}@x.io": AddressAnswer(d.uid(n), f"life-{version}") for n in ("ann", "bob")}
        for name in d.people:
            await d.set_user(name, email=f"{name}@x.io")
        await d.push(box(version=version), *(doc(i, "ann", "cat", version=version) for i in ("one", "two")))
        await d.hourly()
        version += 1
        await d.push(box(version=version), *(doc(i, "ann", "cat", version=version) for i in ("one", "two")))
        assert await d.who("one") == {"ann"}, stop
        await d.takes_over("bob", "ann")
        d.accounts["cat@x.io"] = AddressAnswer(d.uid("cat"), f"life-{version}")
        doors, left = d.new_doors(), [stop]
        write = doors._write

        async def counted(work: Any, write: Any = write, left: Any = left) -> Any:  # noqa: ANN401
            if left[0] == 0:
                raise Halt
            left[0] -= 1
            return await write(work)

        doors._write = counted
        with contextlib.suppress(Halt):
            await d.hourly(doors)
        assert "ann" not in await d.who("one") or await d.waiting("one") == {}, stop
        await d.hourly()
        assert await d.who("one") == {"cat"}, stop
        assert await d.waiting("one") == {"ann@x.io": True}, stop
        assert await d.grants("ann") == []
        if left[0]:
            assert stop > 5
            return
        # Cat goes back to being nobody, so that the next round has a pen again.
        await d.doors.give_back(d.org, d.people["cat"][0])
        await d.set_user("cat", pushOpenFor="", pushOwnerAccount="", pushOwnerLife="", pushAddresses=[])
        for name in ("ann", "bob"):
            await d.set_user(name, pushOpenFor="")
    raise AssertionError("the pass never ended")
