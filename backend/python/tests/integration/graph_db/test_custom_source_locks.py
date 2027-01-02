"""Whoever locks a node second reads what the holder before it committed, or is refused and runs again.

In each case one transaction has already read when another one does all of its work and commits; only then does the
first one lock and go on. Nothing depends on timing. ArangoDB keeps to the state a transaction first read, so it has
to refuse the lock; the other two stores show the newer state to the next statement.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.connectors.core.base.data_store.graph_data_store import (
    GraphDataStore,
    GraphTransactionStore,
)
from app.connectors.sources.custom_source import graph_writes, old_text, people
from app.connectors.sources.custom_source.doors import Doors
from app.connectors.sources.custom_source.push_addresses import AddressAnswer
from app.modules.indexing.derived_data import hold_text
from app.modules.pipeline.leases import RevisionSuperseded
from app.services.graph_db.attr_rev import STORE_SET_FIELDS
from app.services.graph_db.push_rows import pen_id
from tests.integration.graph_db.test_custom_source_derived_data import (
    CATEGORY,
    COMPANY,
    LANGUAGE,
    PERSON,
    TOPIC,
    Job,
    told,
)
from tests.integration.graph_db.test_custom_source_doors import (
    d,  # noqa: F401 - the fixture
)
from tests.integration.graph_db.test_custom_source_old_text import (  # noqa: F401 - p, source: the fixtures
    Pushed,
    access,
    logger,
    p,
    source,
)
from tests.integration.graph_db.test_custom_source_writer import box, doc

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.services.graph_db.push_rows import PersonNode
    from tests.integration.graph_db.test_custom_source_doors import Doored

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


def _item(p: Pushed) -> graph_writes.Node:  # noqa: F811
    return graph_writes.Node(p.world.org, p.world.conn, "item", p.id("doc"))


async def _reads(p: Pushed, tx: GraphTransactionStore) -> None:  # noqa: F811
    """The transaction has seen the item, its grants and its people from now on."""
    assert await tx.get_record_by_key(p.id("doc"), raise_on_error=True)
    for key, _ in p.world.people.values():
        assert await tx.graph_provider.get_document(key, C.USERS.value, transaction=tx.txn)
    await graph_writes.stored_grants(tx, _item(p))


async def second(
    p: Pushed, first: Callable[[], Awaitable[Any]], then: Callable[[GraphTransactionStore], Awaitable[Any]],  # noqa: F811
) -> Any:  # noqa: ANN401
    """``then`` in a transaction that is run again as the product's are. Its first attempt has read before ``first``
    does its work and commits."""
    attempts = 0

    async def work(tx: GraphTransactionStore) -> Any:  # noqa: ANN401
        nonlocal attempts
        attempts += 1
        await _reads(p, tx)
        if attempts == 1:
            await first()
        return await then(tx)

    return await GraphDataStore(logger, p.provider).execute_in_transaction(work, explicit=True)


async def _account(p: Pushed, name: str) -> tuple[Doors, PersonNode]:  # noqa: F811
    key, account = p.world.people[name]
    doors = Doors(GraphDataStore(logger, p.provider), AsyncMock(), AsyncMock(), AsyncMock())
    [person] = [n for n in await doors._rows.persons(p.world.org, [account]) if n.id == key]
    return doors, person


async def _holders(p: Pushed, *names: str) -> dict[str, people.Holder]:  # noqa: F811
    async def ask(_org: str, addresses: Any) -> dict[str, AddressAnswer]:  # noqa: ANN401
        return {a: AddressAnswer(p.world.people[a.partition("@")[0]][1]) for a in addresses}

    found = await people.resolve(GraphDataStore(logger, p.provider), p.world.org, [f"{n}@x.io" for n in names], ask)
    assert [h.node_id for h in found.values()] == [p.world.people[n][0] for n in names]
    return found


# -- what was read out of a text ----------------------------------------------------------------------------------


async def test_a_job_that_locks_after_the_push_finds_the_new_text(p: Pushed) -> None:  # noqa: F811
    text = (await p.record())["externalRevisionId"]
    with pytest.raises(RevisionSuperseded):
        await second(
            p, lambda: p.item(2, "second text", container="box", access=access(2, "ann")),
            lambda tx: hold_text(tx, p.id("doc"), text),
        )


@pytest.mark.parametrize("writes", ["classify", "companies", "names", "all"])
async def test_a_push_that_locks_after_a_job_removes_what_the_job_wrote(p: Pushed, writes: str) -> None:  # noqa: F811
    job, real, ran = await Job.reads(p), GraphTransactionStore.lock_nodes, []

    async def after_the_job(self: Any, collection: str, node_ids: Any) -> None:  # noqa: ANN401
        if collection == C.RECORDS.value and not ran:
            ran.append(1)
            await _reads(p, self)
            await getattr(job, writes)()
            assert await told(p), "the job wrote nothing"
        await real(self, collection, node_ids)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(GraphTransactionStore, "lock_nodes", after_the_job)
        await p.item(2, "second text", container="box", access=access(2, "ann"))
    assert ran
    assert await told(p) == set()


@pytest.mark.parametrize("writes", ["classify", "companies", "names"])
async def test_what_a_job_read_is_stored_although_the_item_was_locked_in_between(p: Pushed, writes: str) -> None:  # noqa: F811
    """A refused lock is tried again: nobody else asks for the organisations of a text once more."""
    job, real, ran = await Job.reads(p), GraphTransactionStore.lock_nodes, []
    other = {"classify": job.companies, "companies": job.names, "names": job.classify}[writes]

    async def after_another(self: Any, collection: str, node_ids: Any) -> None:  # noqa: ANN401
        if collection == C.RECORDS.value and not ran:
            ran.append(1)
            await _reads(p, self)
            await other()
        await real(self, collection, node_ids)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(GraphTransactionStore, "lock_nodes", after_another)
        await getattr(job, writes)()
    assert ran
    expected = {"classify": {TOPIC, CATEGORY, LANGUAGE}, "companies": {COMPANY}, "names": {PERSON, "EUR 870"}}
    done = {job.companies: "companies", job.names: "names", job.classify: "classify"}[other]
    assert await told(p) == expected[writes] | expected[done]


async def test_hiding_an_earlier_text_finds_one_that_was_just_replaced(p: Pushed) -> None:  # noqa: F811
    await second(
        p, lambda: p.item(2, "second text", container="box", access=access(2, "ann")),
        lambda tx: old_text.hide_items(tx, p.world.org, p.world.conn, [p.id("doc")]),
    )
    assert await p.sees() == set()


# -- who reads an item --------------------------------------------------------------------------------------------


NEW = {"type": "user", "email": "new@y.io"}  # nobody has this address: its grant waits on a node of its own


async def _granted_to_an_address(p: Pushed) -> str:  # noqa: F811
    await p.item(2, container="box", access={**access(2, "ann"), "grants": [{"type": "user", "email": "ann@x.io"}, NEW]})
    return pen_id(p.world.org, NEW["email"])


async def test_the_grants_of_an_item_are_read_after_a_join_moved_one(p: Pushed) -> None:  # noqa: F811
    """A join moves the grant from the address to the account that has it now. A removal that misses it leaves it behind."""
    pen = await _granted_to_an_address(p)
    ann, cat = p.world.people["ann"][0], p.world.people["cat"][0]

    def edge(collection: str, holder: str) -> dict[str, Any]:
        return {
            "from_collection": collection, "from_id": holder, "to_collection": C.RECORDS.value, "to_id": p.id("doc"), "type": "USER",
            "role": "READER", "pushAddress": NEW["email"], "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        }

    async def move(tx: GraphTransactionStore) -> None:
        await tx.lock_nodes(C.PEOPLE.value, [pen])
        await tx.batch_create_edges([edge(C.USERS.value, cat)], C.PERMISSION.value)
        await tx.batch_delete_edges([edge(C.PEOPLE.value, pen)], C.PERMISSION.value)

    holders = await second(
        p, lambda: GraphDataStore(logger, p.provider).execute_in_transaction(move, explicit=True),
        lambda tx: graph_writes._locked_grants(tx, _item(p)),
    )
    assert set(holders) == {(C.USERS.value, ann), (C.USERS.value, cat)}


async def test_a_push_grants_nothing_to_a_node_that_changed_hands(p: Pushed) -> None:  # noqa: F811
    holders = await _holders(p, "ann")
    with pytest.raises(people.PeopleChanged):
        await second(
            p, lambda: p.provider.update_node(
                p.world.people["ann"][0], C.USERS.value, {"pushOwnerAccount": "another", "pushOwnerLife": "life-9"}),
            lambda tx: people.recheck(tx, p.world.org, holders),
        )


async def test_a_grant_for_an_address_the_node_just_gave_up_names_it_again(p: Pushed) -> None:  # noqa: F811
    """Without its name on the node nobody finds the grant when the address goes to another account."""
    await p.item(2, container="box", access=access(2, "ann", "cat"))
    await p.item(3, container="box", access=access(3, "ann"))
    (cat, _), holders = p.world.people["cat"], await _holders(p, "cat")
    doors, person = await _account(p, "cat")
    assert person.addresses == ("cat@x.io",)

    async def given_up() -> None:
        await doors._forget_address(p.world.org, person, "cat@x.io")
        assert (await _account(p, "cat"))[1].addresses == ()

    await second(p, given_up, lambda tx: people.recheck(tx, p.world.org, holders))
    assert [n.id for n in await doors._rows.holders_of(p.world.org, ["cat@x.io"])] == [cat]


async def test_an_opening_finds_that_the_door_was_closed(p: Pushed) -> None:  # noqa: F811
    doors, person = await _account(p, "ann")
    assert person.is_open
    now = await second(
        p, lambda: p.provider.close_push_doors(p.world.org, [person.account_id]),
        lambda tx: doors._person(tx, p.world.org, person),
    )
    assert now is not None
    assert not now.is_open


async def test_a_late_grant_for_an_address_that_changed_hands_is_taken_back(d: Doored, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """A push that asked who has the address before it changed hands writes while the earlier holder's node gives it up."""
    await d.push(box(), doc("doc", "ann"))
    await d.settle()
    earlier = dict(d.accounts)
    await d.takes_over("bob", "ann")
    forget, lock, now = Doors._forget_address, GraphTransactionStore.lock_nodes, []

    async def forgets(self: Doors, *args: Any) -> None:  # noqa: ANN401
        now.append("forgets")
        await forget(self, *args)

    async def late(_org: str, addresses: Any) -> dict[str, AddressAnswer]:  # noqa: ANN401
        return {a: earlier.get(a, AddressAnswer()) for a in addresses}

    async def after_the_push(self: Any, collection: str, node_ids: Any) -> None:  # noqa: ANN401
        if now == ["forgets"]:
            now.append("pushed")
            assert (await self.graph_provider.get_document(d.people["ann"][0], C.USERS.value, transaction=self.txn))["pushAddresses"]
            assert await d.grants("ann") == []
            with pytest.MonkeyPatch.context() as asked_before:
                asked_before.setattr(d.writer, "_ask", late)
                assert (await d.push(doc("doc", "ann", version=2)))[0][1] == "applied"
            assert await d.grants("ann") == ["ann@x.io"]
        await lock(self, collection, node_ids)

    with monkeypatch.context() as patch:
        patch.setattr(Doors, "_forget_address", forgets)
        patch.setattr(GraphTransactionStore, "lock_nodes", after_the_push)
        await d.settle("bob")
    assert now[:2] == ["forgets", "pushed"]
    for _ in range(2):
        await d.hourly()
        assert await d.who("doc") == set()
        assert await d.grants("ann") == []
    await d.push(doc("doc", "ann", version=2))
    assert await d.who("doc") == {"bob"}


async def test_a_grant_that_arrives_during_a_merge_is_kept(d: Doored, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """Its push was answered as applied. The node carried grants before and has none when the merge chooses it."""
    await d.settle("ann", "bob")
    await d.push(box(), doc("doc", "ann"))
    await d.push(doc("doc", version=2))
    assert (await d.grants("ann"), (await d.user("ann"))["pushAddresses"]) == ([], ["ann@x.io"])
    real, pushed = type(d.provider).lock_nodes, []

    async def after_the_push(self: Any, collection: str, node_ids: Any, transaction: str) -> None:  # noqa: ANN401
        if not pushed:
            pushed.append(1)
            assert await self.get_document(d.people["ann"][0], C.USERS.value, transaction=transaction)
            assert (await d.push(doc("doc", "ann", version=3)))[0][1] == "applied"
        await real(self, collection, node_ids, transaction)

    async def merge() -> dict:
        return await d.provider.apply_verified_user_email(d.uid("bob"), d.org, "ann@x.io")

    with monkeypatch.context() as patch:
        patch.setattr(type(d.provider), "lock_nodes", after_the_push)
        try:
            merged = await merge()
        except RuntimeError as refused:
            assert "got a grant" in str(refused)
            merged = await merge()
    assert pushed
    assert merged["mergedStubKeys"] == []
    assert await d.grants("ann") == ["ann@x.io"]
    assert await d.who("doc") == {"ann"}


@pytest.mark.parametrize("collection", [C.RECORDS.value, C.USERS.value, C.PEOPLE.value])
async def test_a_lock_leaves_the_node_as_it_is(p: Pushed, collection: str) -> None:  # noqa: F811
    pen = await _granted_to_an_address(p)
    key = {C.RECORDS.value: p.id("doc"), C.USERS.value: p.world.people["ann"][0], C.PEOPLE.value: pen}[collection]
    before = await p.provider.get_document(key, collection)
    assert before
    async with GraphDataStore(logger, p.provider).transaction(explicit=True) as tx:
        await tx.lock_nodes(collection, [key, "missing", key])
        await tx.lock_nodes(collection, [])
    after = await p.provider.get_document(key, collection)
    moved = {"_rev", *STORE_SET_FIELDS}
    assert {k: v for k, v in after.items() if k not in moved} == {k: v for k, v in before.items() if k not in moved}
    assert not await p.provider.get_document("missing", collection)
