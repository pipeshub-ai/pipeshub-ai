"""``custom_source.people`` on each graph store.

Environment: as ``test_custom_source_graph_writes``.
"""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.connectors.core.base.data_store.graph_data_store import retry_on_deadlock
from app.connectors.sources.custom_source import graph_writes as gw
from app.connectors.sources.custom_source import people
from app.connectors.sources.custom_source.model import Grant
from app.connectors.sources.custom_source.push_addresses import AddressAnswer
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.push_rows import pen_id, push_rows_for
from tests.integration.graph_db.test_custom_source_graph_writes import World, ids, w

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = ["w"]      # the three-store world fixture

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


def asker(w: World, **known: AddressAnswer) -> people.Ask:
    """What the user service says of ``w.people``: each has its own address, and was never on hold."""
    accounts = {f"{name}@x.io": AddressAnswer(uid, "life-1") for name, (_, uid) in w.people.items()}
    accounts |= {f"{name}@x.io": answer for name, answer in known.items()}

    async def ask(org_id: str, addresses: Iterable[str]) -> dict[str, AddressAnswer]:
        assert org_id == w.org
        return {a: accounts.get(a, AddressAnswer()) for a in addresses}

    return ask


async def resolve(w: World, *emails: str) -> dict[str, people.Holder]:
    found = await people.resolve(w.processor.data_store_provider, w.org, emails, asker(w))
    w.made.setdefault(C.PEOPLE.value, set()).update(h.node_id for h in found.values() if h.kind == "pen")
    return found


async def add_user(w: World, name: str, email: str, org: str | None = None) -> str:
    key = f"u-{name}-{w.conn}"
    w.people[name] = (key, f"uid-{name}-{w.conn}")
    org = org or w.org
    await w.provider.batch_upsert_nodes(
        [{"_key": key, "id": key, "userId": w.people[name][1], "orgId": org, "email": email, "isActive": True,
          "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], C.USERS.value)
    link = {"from_id": key, "from_collection": C.USERS.value, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}
    await w.provider.batch_create_edges(
        [{**link, "to_id": w.org, "to_collection": C.ORGS.value, "entityType": "ORGANIZATION"}], C.BELONGS_TO.value)
    await w.provider.batch_create_edges(
        [{**link, "to_id": w.conn, "to_collection": C.APPS.value, "syncState": "COMPLETED", "lastSyncUpdate": 1}],
        C.USER_APP_RELATION.value)
    return key


def grantee(holder: people.Holder, address: str) -> gw.Holder:
    return gw.Holder(Grant("user", email=address), holder.node_id, holder.collection)


async def shared_doc(w: World) -> str:
    box, doc = ids(w, "box", "doc")
    await w.container(box)
    await w.item(doc, box)
    return doc


async def give(w: World, doc: str, seen: dict[str, people.Holder]) -> None:
    async def work(tx: Any) -> None:  # noqa: ANN401
        now = await people.recheck(tx, w.org, seen)
        await gw.change_access(tx, w.node("item", doc), add=[grantee(h, a) for a, h in now.items()], remove=[])

    await w.write(work)


async def count_of(w: World, collection: str) -> int:
    return len(await w.provider.get_nodes_by_field_in(collection, "orgId", [w.org], None, raise_on_error=True))


async def test_push_never_creates_user_member_or_source_link(w: World) -> None:
    users = await count_of(w, C.USERS.value)
    found = await resolve(w, "Ann@x.io", "new@x.io", "new@x.io")
    ann, new = found["ann@x.io"], found["new@x.io"]
    assert (ann.node_id, ann.kind, ann.answer.account_id) == (w.people["ann"][0], "user", w.people["ann"][1])
    assert (new.kind, new.node_id) == ("pen", pen_id(w.org, "new@x.io"))
    await give(w, await shared_doc(w), found)
    assert await count_of(w, C.USERS.value) == users
    pen = await w.provider.get_document(new.node_id, C.PEOPLE.value)
    assert (pen["orgId"], pen["pushAddress"], pen.get("email")) == (w.org, "new@x.io", None)
    for edges in (C.BELONGS_TO.value, C.USER_APP_RELATION.value):
        assert await w.targets(C.PEOPLE.value, new.node_id, edges) == []


async def test_the_first_grant_makes_the_node_the_accounts(w: World) -> None:
    await give(w, await shared_doc(w), await resolve(w, "ann@x.io"))
    ann = await w.provider.get_document(w.people["ann"][0], C.USERS.value)
    assert (ann["pushOwnerAccount"], ann["pushOwnerLife"], ann["pushAddresses"]) == (w.people["ann"][1], "life-1", ["ann@x.io"])


@pytest.mark.parametrize("answer", [
    AddressAnswer(None, "", used_before=True), AddressAnswer(None, "", on_hold=True, used_before=True),
    AddressAnswer("uid", "life-1", on_hold=True), AddressAnswer("no-node", "life-1"), AddressAnswer("uid", "life-2"),
], ids=["used", "held and used", "held", "no node yet", "another life"])
async def test_an_address_that_may_have_nothing_now_waits(w: World, answer: AddressAnswer) -> None:
    key, uid = w.people["ann"]
    await w.provider.batch_update_nodes(
        [{"_key": key, "id": key, "pushOwnerAccount": uid, "pushOwnerLife": "life-1"}], C.USERS.value)
    if answer.account_id == "uid":
        answer = dataclasses.replace(answer, account_id=uid)
    found = await people.resolve(w.processor.data_store_provider, w.org, ["ann@x.io"], asker(w, ann=answer))
    assert found == {"ann@x.io": people.Holder(answer=answer, waits=True)}


async def test_an_account_at_an_address_used_before_that_is_not_on_hold_gets_the_grant(w: World) -> None:
    key, uid = w.people["ann"]
    answer = AddressAnswer(uid, "life-1", used_before=True)
    found = await people.resolve(w.processor.data_store_provider, w.org, ["ann@x.io"], asker(w, ann=answer))
    assert found == {"ann@x.io": people.Holder(key, "user", answer, is_open=False)}
    await w.open_doors()
    found = await people.resolve(w.processor.data_store_provider, w.org, ["ann@x.io"], asker(w, ann=answer))
    assert found == {"ann@x.io": people.Holder(key, "user", answer)}


async def test_another_organizations_account_is_not_found(w: World) -> None:
    await add_user(w, "eve", "eve@x.io", org=f"other-{w.conn}")
    assert (await resolve(w, "eve@x.io"))["eve@x.io"].node_id is None


async def test_an_address_the_stores_would_read_as_another_is_nobodys(w: World) -> None:
    await add_user(w, "kim", "kim@x.io")
    kelvin = "\u212aim@x.io"      # KELVIN SIGN, which full lowering turns into "k"
    assert await resolve(w, kelvin) == {kelvin: people.Holder()}


async def test_a_missing_answer_is_an_error(w: World) -> None:
    async def silent(_org: str, _addresses: Iterable[str]) -> dict[str, AddressAnswer]:
        return {"ann@x.io": AddressAnswer()}

    with pytest.raises(RuntimeError):
        await people.resolve(w.processor.data_store_provider, w.org, ["ann@x.io", "new@x.io"], silent)


@pytest.mark.parametrize("change", [{"pushOwnerAccount": "else", "pushOwnerLife": "life-1"}, {"userId": "else"}])
async def test_node_changes_hands_between_lookup_and_write(w: World, change: dict) -> None:
    doc, ann = await shared_doc(w), w.people["ann"][0]
    seen = await resolve(w, "ann@x.io")
    await w.provider.batch_update_nodes([{"_key": ann, "id": ann, **change}], C.USERS.value)
    with pytest.raises(people.PeopleChanged):
        await give(w, doc, seen)
    assert await w.readers(doc) == set()


async def test_a_rechecked_holder_cannot_change_before_the_commit(w: World) -> None:
    seen = await resolve(w, "ann@x.io")
    ann = w.people["ann"][0]

    async def change() -> None:
        await w.provider.batch_update_nodes([{"_key": ann, "id": ann, "email": "moved@x.io"}], C.USERS.value)

    async def work(tx: Any) -> tuple[bool, asyncio.Task]:  # noqa: ANN401
        await people.recheck(tx, w.org, seen)
        other = asyncio.create_task(change())
        done, _ = await asyncio.wait({other}, timeout=2)
        # ArangoDB refuses the second writer at once, the others make it wait.
        return bool(done) and other.exception() is None, other

    changed_inside, other = await w.write(work)
    assert not changed_inside
    with contextlib.suppress(Exception):
        await other


async def test_a_pen_deleted_between_lookup_and_write_is_made_again(w: World) -> None:
    doc = await shared_doc(w)
    seen = await resolve(w, "dee@x.io")
    pen = seen["dee@x.io"].node_id
    await give(w, doc, seen)
    await w.provider.delete_nodes_and_edges([pen], C.PEOPLE.value)
    await give(w, doc, seen)
    edges = await w.provider.get_edges_to_node(f"records/{doc}", C.PERMISSION.value, raise_on_error=True)
    assert [gw._end(e, "from") for e in edges] == [(C.PEOPLE.value, pen)]


@pytest.mark.parametrize("count", [10, 5_000])
async def test_a_fixed_number_of_store_calls(w: World, count: int, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def counted(on: Any, name: str) -> None:  # noqa: ANN401
        real = getattr(on, name)

        async def call(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            calls.append(name)
            return await real(*args, **kwargs)

        monkeypatch.setattr(on, name, call)

    for name in ("batch_upsert_nodes", "lock_nodes", "batch_update_nodes", "get_users_by_emails", "get_people_by_emails"):
        counted(w.provider, name)
    counted(type(push_rows_for(w.provider)), "persons")
    known = {"ann@x.io", "bob@x.io"}
    seen = await resolve(w, *known, *(f"p{i}-{w.conn}@x.io" for i in range(count)))
    assert len({h.node_id for h in seen.values()}) == count + 2
    assert calls == ["persons"]
    calls.clear()

    async def work(tx: Any) -> dict[str, people.Holder]:  # noqa: ANN401
        return await people.recheck(tx, w.org, seen)

    assert await w.write(work) == seen
    # The pens, the lock on the two accounts' nodes, one look at them, and whose they are now. The lock is one update on
    # Neo4j and PostgreSQL, and a statement of its own on ArangoDB.
    lock = ["lock_nodes"] if isinstance(w.provider, ArangoHTTPProvider) else ["lock_nodes", "batch_update_nodes"]
    assert calls == ["batch_upsert_nodes", *lock, "persons", "batch_update_nodes"]


class Writer:
    """How the writer runs a group: a retried method that opens the processor's transaction."""

    def __init__(self, w: World) -> None:
        self.w, self.data_store_provider, self.attempts = w, w.processor.data_store_provider, 0

    @retry_on_deadlock()
    async def group(self, doc: str, seen: dict[str, people.Holder], lost: asyncio.Event) -> None:
        self.attempts += 1
        try:
            await give(self.w, doc, seen)
        except Exception:
            lost.set()
            raise


# Only ArangoDB refuses a held grant lock; the other stores make the second writer wait.
@pytest.mark.parametrize("w", ["arango"], indirect=True)
async def test_a_lost_grant_lock_is_run_again_by_the_writers_runner(w: World) -> None:
    doc = await shared_doc(w)
    seen = await resolve(w, "ann@x.io")
    other = f"other-{w.conn}"
    await w.item(other, ids(w, "box")[0])
    holder = await w.provider.begin_transaction(
        [], [C.RECORDS.value, C.PERMISSION.value, C.APPS.value, C.ORGS.value, C.USERS.value])
    await w.provider.batch_create_edges(
        [{"from_id": w.people["bob"][0], "from_collection": C.USERS.value, "to_id": other,
          "to_collection": C.RECORDS.value, "type": "USER", "role": "READER",
          "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], C.PERMISSION.value, holder)
    writer, lost = Writer(w), asyncio.Event()
    run = asyncio.create_task(writer.group(doc, seen, lost))
    try:
        await asyncio.wait_for(lost.wait(), 30)
    finally:
        await w.provider.commit_transaction(holder)
    await run
    assert writer.attempts >= 2
    assert await w.readers(doc) == {"ann"}
