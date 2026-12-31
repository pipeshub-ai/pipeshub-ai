"""``custom_source.writer`` on each graph store: what is pushed is stored, and who reads it is asked of the product.

Environment: NEO4J_IT_URI, ARANGO_IT_URL (see ``tests/integration/real_graph.py``), PG_CORE_URL (a migrated database).
The content store is a stand-in that writes the real upload rows.
"""
from __future__ import annotations

import asyncio
import contextvars
import copy
import dataclasses
import hashlib
import json
import random
import time
import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.connectors.core.base.data_processor import (
    data_source_entities_processor as processor_module,
)
from app.connectors.core.base.data_processor.permission_sync_gate import AccessLimitOwed
from app.connectors.core.base.data_store.graph_data_store import GraphTransactionStore
from app.connectors.sources.custom_source import graph_writes, rules, writer
from app.connectors.sources.custom_source.model import (
    UNSET,
    Access,
    AccessChange,
    Body,
    Change,
    Content,
    DeleteTarget,
    Grant,
    IngestContext,
)
from app.connectors.sources.custom_source.push_addresses import AddressAnswer
from app.core.org_context import for_org
from app.services.graph_db.common.record_visibility import is_searchable_record
from app.services.graph_db.ingest_rows import RowKey, UploadRow, ingest_rows_for
from tests.integration.graph_db.test_custom_source_graph_writes import (
    World,
    _connect,
    _disconnect,
)
from tests.support.saved_ingest_rows import saved_rows  # noqa: F401 - watches every test here

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from tests.support.saved_ingest_rows import SavedRows

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

CLIENT = "client-1"
NOW = 1_800_000_000_000


class Content_:
    """``content`` without a storage service: the upload rows are real, the bytes are kept here."""

    def __init__(self, store: Any) -> None:  # noqa: ANN401
        self.store = store
        self.stored: dict[str, Body] = {}
        self.refs: dict[tuple[str, str, str, str], str] = {}
        self.files: dict[str, tuple[str, str]] = {}  # name and type of an uploaded file
        self.released: list[str] = []

    async def store_inline(self, ctx: IngestContext, owner_id: str, body: Body) -> writer.Stored:
        upload_id = str(uuid.uuid4())
        async with self.store.transaction() as tx:
            await tx.add_ingest_uploads(
                ctx.org_id, [UploadRow(ctx.org_id, ctx.connector_id, upload_id, owner_id, "ready", NOW, NOW,
                                       document_id=upload_id)]
            )
        self.stored[upload_id] = body
        mime_type = "application/blocks" if body.kind == "blocks" else body.mime_type or "text/plain"
        return writer.Stored(upload_id, upload_id, len(str(body.data)), self.sha(upload_id), "content.txt", mime_type)

    def sha(self, upload_id: str) -> str:
        """The same content has the same checksum, whoever sends it and however often."""
        body = self.stored.get(upload_id)
        return hashlib.sha256(repr(upload_id if body is None else (body.kind, body.mime_type, body.data)).encode()).hexdigest()

    async def read_ref(self, ctx: IngestContext, owner_id: str, ref: str) -> writer.Stored:
        upload_id = self.refs.get((ctx.org_id, ctx.connector_id, owner_id, ref))
        if upload_id is None:
            raise writer.RequestRefused("content_ref_invalid")
        name, mime_type = self.files.get(upload_id, ("report.pdf", "application/pdf"))
        return writer.Stored(upload_id, upload_id, 3, self.sha(upload_id), name, mime_type)

    async def keep(
        self, tx: Any, org_id: str, connector_id: str, upload_id: str, document_id: str,  # noqa: ANN401
    ) -> None:
        assert document_id == upload_id
        assert await tx.move_ingest_upload(org_id, connector_id, upload_id, "ready", "kept")

    async def release(self, tx: Any, org_id: str, connector_id: str, document_id: str) -> None:  # noqa: ANN401
        assert await tx.move_ingest_upload(org_id, connector_id, document_id, "kept", "removing")
        self.released.append(document_id)


class Source(World):
    """``World`` with its first source set up for pushing, and a writer on it."""

    def __init__(self, provider: Any) -> None:  # noqa: ANN401
        super().__init__(provider)
        self.processor.messaging_producer = AsyncMock()
        self.processor.messaging_producer.send_messages.side_effect = lambda _topic, messages: [True] * len(messages)
        self.processor.org_id = ""  # as in the product: one processor for every organization
        self.dropped: list[tuple[str, str]] = []
        self.content = Content_(self.processor.data_store_provider)
        # What the user service would say; an address that is not here was never anybody's.
        self.accounts = {f"{n}@x.io": AddressAnswer(uid, "life-1") for n, (_, uid) in self.people.items()}
        self.writer = writer.Writer(self.processor, self.content, self._drop, self.ask, turns=writer.Turns())
        self.ctx = IngestContext(
            self.org, self.conn, "admin", CLIENT, "request-1", frozenset({"groups", "orgGrants", "combineAll"})
        )

    async def ask(self, org_id: str, addresses: Any) -> dict[str, AddressAnswer]:  # noqa: ANN401
        # Nobody of this organisation has an address in another one.
        known = self.accounts if org_id == self.org else {}
        return {a: known.get(a, AddressAnswer()) for a in addresses}

    async def _drop(self, org_id: str, connector_id: str) -> None:
        self.dropped.append((org_id, connector_id))

    async def seed(self) -> None:
        await super().seed()
        await self.set_source(ingestMode="push", ingestCredentials=[CLIENT])

    def sent(self) -> list[tuple[str, dict]]:
        """What left for the other services, in order, as ``(event, payload)``; forgotten once asked."""
        producer, found = self.processor.messaging_producer, []
        for name, args, _ in producer.mock_calls:
            if name == "send_message":
                found.append((args[1]["eventType"], args[1]["payload"]))
            elif name == "send_messages":
                for _key, message in args[1]:
                    payload = message["payload"]
                    title = payload.get("eventType")
                    found.append((title or message["eventType"], payload))
        producer.reset_mock()
        return found

    async def indexed(self, external_id: str, virtual_record_id: str) -> None:
        node = self.id("item", external_id)
        await self.provider.batch_update_nodes(
            [{"_key": node, "id": node, "virtualRecordId": virtual_record_id}], C.RECORDS.value,
        )

    async def file(self, external_id: str) -> dict:
        return await self.provider.get_document(self.id("item", external_id), C.FILES.value)

    async def set_source(self, **fields: object) -> None:
        await self.provider.batch_update_nodes([{"_key": self.conn, "id": self.conn, **fields}], C.APPS.value)

    async def clean(self) -> None:
        rows = ingest_rows_for(self.processor.data_store_provider.graph_provider)
        for conn in (self.conn, self.other_conn):
            for entity, table in (("item", C.RECORDS), ("container", C.RECORD_GROUPS), ("group", C.GROUPS)):
                for row in (await rows.page(self.org, conn, entity, None, 1000)).rows:
                    self.made[table.value].add(row.id)
            while await rows.delete_source_page(self.org, conn, 1000):
                pass
        await super().clean()

    def id(self, entity: str, external_id: str) -> str:
        return rules.internal_id(self.org, self.conn, entity, external_id)

    async def row(self, entity: str, external_id: str) -> Any:  # noqa: ANN401
        store = self.processor.data_store_provider
        rows = ingest_rows_for(store.graph_provider)
        node_id = self.id(entity, external_id)
        async with store.transaction() as tx:
            return (await rows.read_rows(tx.txn, self.org, self.conn, [node_id])).get(node_id)

    async def record(self, external_id: str) -> dict | None:
        return await self.provider.get_document(self.id("item", external_id), C.RECORDS.value)

    async def who(self, external_id: str, entity: str = "item") -> set[str]:
        return await self.readers(self.id(entity, external_id))


def to(*names: str) -> tuple[Grant, ...]:
    return tuple(Grant("user", email=f"{n}@x.io") for n in names)


def access(version: int, inherit: str = "none", *names: str, combine: str = "any", grants: tuple = ()) -> Access:
    return Access(version, inherit, combine, grants or to(*names))


def body(text: str) -> Body:
    return Body("text", mime_type="text/plain", data=text)


def box(external_id: str = "box", *names: str, version: int = 1, parent: str | None = None) -> Change:
    return Change(
        "container", external_id, version=version, content=Content(title=external_id), parent=parent,
        access=access(version, "parent" if parent else "none", *names),
    )


def doc(
    external_id: str = "doc", *names: str, version: int = 1, text: str = "hello", container: str | None = "box",
    parent: str | None = None, inherit: str = "none", grants: tuple = (), access_version: int | None = None,
) -> Change:
    return Change(
        "item", external_id, version=version, content=Content(title=external_id, body=body(text)),
        container=container, parent=parent,
        access=access(access_version or version, inherit, *names, grants=grants),
    )


def announced(s: Source) -> list[tuple[str, str]]:
    """The new content the broker was given to index, in order."""
    return [
        (message["eventType"], message["payload"]["recordId"])
        for call in s.processor.messaging_producer.send_messages.await_args_list if call.args[0] == "record-events"
        for _key, message in call.args[1] if message["eventType"] in ("newRecord", "updateRecord")
    ]


def answers(outcomes: list) -> list[tuple]:
    return [(o.content, o.access, o.result, o.error.code if o.error else None) for o in outcomes]


STORED = ("applied", "applied", None, None)
UNCHANGED = ("unchanged", "unchanged", None, None)


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def s(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Source]:
    provider = await _connect(request.param, monkeypatch)
    if request.param == "arango":
        from app.services.graph_db.arango.ingest_rows import ArangoIngestRows

        await ArangoIngestRows(provider).ensure_schema()
    source = Source(provider)
    with for_org(source.org, job="custom-source-test"):
        await source.seed()
        try:
            yield source
        finally:
            try:
                await source.clean()
            finally:
                await _disconnect(provider)


# -- the first path ----------------------------------------------------------------------------------------------


async def test_one_container_and_one_item_are_stored_and_read_by_the_one_person_named(s: Source) -> None:
    outcomes = await s.writer.apply(s.ctx, [box("box", "ann"), doc("doc", "bob")])
    assert answers(outcomes) == [STORED, STORED]
    assert await s.who("box", "container") == {"ann"}
    assert await s.who("doc") == {"bob"}
    record = await s.record("doc")
    assert (record["connectorName"], record["externalRecordId"], record["recordName"]) == \
        ("CUSTOM SOURCE", "doc", "doc")
    assert record["storageDocumentId"] in s.content.stored
    assert announced(s) == [("newRecord", s.id("item", "doc"))]


# -- a request ---------------------------------------------------------------------------------------------------


async def test_the_same_id_twice_refuses_both_and_saves_the_rest(s: Source) -> None:
    outcomes = await s.writer.apply(s.ctx, [box("box", "ann"), doc("doc", "ann"), doc("doc", "bob"), doc("other", "ann")])
    assert [a[3] for a in answers(outcomes)] == [None, "duplicate_id", "duplicate_id", None]
    assert await s.record("doc") is None
    assert await s.who("other") == {"ann"}


async def test_a_whole_tree_in_one_request_children_first(s: Source) -> None:
    await s.open_doors()     # whoever is still closed is warned about
    outcomes = await s.writer.apply(s.ctx, [
        doc("low", parent="up", inherit="parent"),
        doc("up", inherit="container"),
        box("inner", parent="outer"),
        doc("deep", container="inner", inherit="container"),
        box("outer", "ann"),
        box("box", "bob"),
    ])
    assert [a[3] for a in answers(outcomes)] == [None] * 6
    assert [o.warnings for o in outcomes] == [()] * 6
    assert await s.who("low") == {"bob"}
    assert await s.who("deep") == {"ann"}


async def test_one_bad_entry_saves_the_other_24(s: Source) -> None:
    entries = [doc(f"d{i}", "ann") for i in range(24)]
    bad = doc("bad", "ann", container="nowhere")
    outcomes = await s.writer.apply(s.ctx, [box("box"), *entries[:12], bad, *entries[12:]])
    assert [o.external_id for o in outcomes if o.error] == ["bad"]
    assert [(await s.row("item", f"d{i}")).state for i in (0, 23)] == ["live", "live"]
    assert await s.row("item", "bad") is None or (await s.row("item", "bad")).state == "undefined"


async def test_a_fault_of_one_entry_does_not_keep_the_others_out(s: Source, monkeypatch: pytest.MonkeyPatch) -> None:
    write = s.writer._write_item

    async def broken(state: Any, row: Any, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        if row.external_id == "d1":
            raise RuntimeError("boom")
        await write(state, row, *args, **kwargs)

    monkeypatch.setattr(s.writer, "_write_item", broken)
    outcomes = await s.writer.apply(s.ctx, [box("box"), doc("d0", "ann"), doc("d1", "ann"), doc("d2", "ann")])
    assert [a[3] for a in answers(outcomes)] == [None, None, "not_processed", None]
    assert await s.who("d0") == {"ann"}
    assert await s.record("d1") is None
    assert await s.row("item", "d1") is None


async def test_the_same_request_again_is_unchanged_and_leaves_the_source_alone(s: Source) -> None:
    entries = [box("box", "ann"), doc("doc", "bob", inherit="container")]
    await s.writer.apply(s.ctx, entries)
    before = await s.provider.get_document(s.conn, C.APPS.value)
    stored, dropped = len(s.content.stored), len(s.dropped)
    assert answers(await s.writer.apply(s.ctx, entries)) == [UNCHANGED, UNCHANGED]
    after = await s.provider.get_document(s.conn, C.APPS.value)
    assert after["ingestSeq"] == before["ingestSeq"]
    assert (len(s.content.stored), len(s.dropped)) == (stored, dropped)
    assert len(announced(s)) == 1


async def test_totals_follow_what_is_live(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann"), doc("child", parent="later")])

    async def totals() -> dict:
        found = (await s.provider.get_document(s.conn, C.APPS.value))["ingestTotals"]
        return json.loads(found) if isinstance(found, str) else found

    assert {k: v for k, v in (await totals()).items() if v} == {"containers": 1, "items": 2, "undefined": 1}
    await s.writer.delete(s.ctx, [DeleteTarget("item", "doc", 2)])
    assert (await totals())["items"] == 1


# -- the review cases --------------------------------------------------------------------------------------------


async def test_a_parent_in_another_container_is_refused(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("box", "ann"), box("open", "bob", "cat"), doc("p", inherit="container")])
    outcomes = await s.writer.apply(s.ctx, [doc("c", container="open", parent="p", inherit="parent")])
    assert answers(outcomes)[0][3] == "parent_in_other_container"
    assert await s.record("c") is None


async def test_a_parent_not_sent_yet_admits_nobody_and_then_only_its_readers(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("box", "ann", "bob")])
    first = await s.writer.apply(s.ctx, [doc("c", parent="p", inherit="parent")])
    assert [w.code for w in first[0].warnings] == ["parent_not_defined"]
    assert await s.who("c") == set()
    assert await s.who("p") == set()
    await s.writer.apply(s.ctx, [doc("p", "cat")])
    assert await s.who("c") == {"cat"}


async def test_a_parent_that_turns_up_elsewhere_takes_its_readers_with_it(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("box", "ann"), box("open", "bob", "cat")])
    await s.writer.apply(s.ctx, [doc("c", parent="p", inherit="parent")])
    await s.writer.apply(s.ctx, [doc("p", container="open", inherit="container")])
    assert await s.who("c") == set()
    assert (await s.row("item", "c")).access_state == "unresolved"


async def test_a_change_of_title_alone_keeps_a_restricted_item_restricted(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("box", "ann", "bob"), doc("doc", "cat")])
    retitled = Change("item", "doc", version=2, content=Content(title="renamed"))
    assert answers(await s.writer.apply(s.ctx, [retitled]))[0][0] == "applied"
    assert await s.who("doc") == {"cat"}
    record = await s.record("doc")
    assert record["recordName"] == "renamed"
    assert record["storageDocumentId"] in s.content.stored


async def test_delete_and_restore(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann", version=10)])
    first = (await s.record("doc"))["storageDocumentId"]
    assert answers(await s.writer.delete(s.ctx, [DeleteTarget("item", "doc", 10)]))[0][3] is None
    assert await s.record("doc") is None
    assert (s.org, s.conn) in s.dropped
    rows = ingest_rows_for(s.processor.data_store_provider.graph_provider)
    async with s.processor.data_store_provider.transaction() as tx:
        assert (await rows.read_uploads(tx.txn, s.org, s.conn, [first]))[first].state == "removing"
    # A retry of the old push must not bring it back.
    again = await s.writer.apply(s.ctx, [doc("doc", "ann", version=10)])
    assert answers(again)[0][3] == "item_deleted"
    assert await s.record("doc") is None
    restore = dataclasses.replace(doc("doc", "bob", version=9, access_version=11), restore_of=10)
    assert answers(await s.writer.apply(s.ctx, [restore]))[0][3] is None
    assert await s.who("doc") == {"bob"}
    # A delete at or below the last one, of a live item, is never "unchanged".
    lost = await s.writer.delete(s.ctx, [DeleteTarget("item", "doc", 10)])
    assert answers(lost)[0][2] == "conflict" or await s.record("doc") is None


async def test_a_deleted_group_keeps_its_grants_and_its_id_cannot_be_used_again(s: Source) -> None:
    group = Change("group", "team", version=1, content=Content(title="team"), access=access(1, "none", "ann"))
    named = (Grant("group", id="team"),)
    await s.writer.apply(s.ctx, [group, box("box"), doc("doc", grants=named)])
    assert await s.who("doc") == {"ann"}
    await s.writer.delete(s.ctx, [DeleteTarget("group", "team", 2)])
    assert await s.who("doc") == set()
    back = Change(
        "group", "team", version=3, content=Content(title="team"), access=access(3, "none", "bob"), restore_of=2
    )
    # Whoever came back under the id would get the grants still made to it.
    assert answers(await s.writer.apply(s.ctx, [back]))[0][3] == "group_id_retired"
    again = dataclasses.replace(back, restore_of=None)
    assert answers(await s.writer.apply(s.ctx, [again]))[0][3] == "group_id_retired"
    assert await s.who("doc") == set()
    row = await s.row("group", "team")
    assert (row.state, row.expires_at) == ("deleted", None)


async def test_a_group_deleted_before_it_was_ever_sent_does_not_block_the_lists_that_name_it(s: Source) -> None:
    await s.writer.delete(s.ctx, [DeleteTarget("group", "ghost", 1)])
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann", "bob")])
    named = (*to("ann"), Grant("group", id="ghost"))

    outcomes = await s.writer.apply(s.ctx, [doc("doc", version=2, grants=named)])

    assert answers(outcomes)[0][3] is None
    assert await s.who("doc") == {"ann"}
    assert (await s.row("group", "ghost")).state == "deleted"


@pytest.mark.parametrize("gone", ["deleted_first", "swept"])
async def test_the_next_push_of_a_child_makes_it_readable_again_under_its_restored_parent(
    s: Source, gone: str,
) -> None:
    child = doc("child", parent="top", inherit="parent")
    if gone == "swept":
        await s.writer.apply(s.ctx, [box("box"), doc("top", "ann"), child])
        await s.writer.delete(s.ctx, [DeleteTarget("item", "top", sweep_round=1)])
    else:
        await s.writer.apply(s.ctx, [box("box"), doc("top", "ann")])
        await s.writer.delete(s.ctx, [DeleteTarget("item", "top", 2)])
        await s.writer.apply(s.ctx, [child])
    assert await s.who("child") == set()
    assert (await s.row("item", "child")).access_state == "unresolved"
    top = await s.row("item", "top")
    restored = dataclasses.replace(doc("top", "ann", version=3), restore_of=top.delete_version)
    assert answers(await s.writer.apply(s.ctx, [restored]))[0][3] is None

    await s.writer.apply(s.ctx, [child])

    assert (await s.row("item", "child")).access_state == "ok"
    assert await s.who("child") == {"ann"}


async def test_every_child_of_a_removed_parent_is_marked_and_no_unclaimed_row_is_saved_whole(
    s: Source, monkeypatch: pytest.MonkeyPatch,
) -> None:
    children = [f"child-{n}" for n in range(3)]
    await s.writer.apply(
        s.ctx, [box("box"), doc("top", "ann"), *(doc(c, parent="top", inherit="parent") for c in children)]
    )
    monkeypatch.setattr(writer, "_PAGE", 1)  # one child is claimed, the others are not
    claimed: set[str] = set()
    saved: set[str] = set()
    lock, save = GraphTransactionStore.lock_ingest_rows, GraphTransactionStore.save_ingest_rows

    async def locking(tx: Any, org: str, conn: str, keys: Any) -> Any:  # noqa: ANN401
        claimed.update(k.id for k in keys)
        return await lock(tx, org, conn, keys)

    async def saving(tx: Any, org: str, rows: Any) -> None:  # noqa: ANN401
        saved.update(r.id for r in rows)
        await save(tx, org, rows)

    monkeypatch.setattr(GraphTransactionStore, "lock_ingest_rows", locking)
    monkeypatch.setattr(GraphTransactionStore, "save_ingest_rows", saving)

    await s.writer.delete(s.ctx, [DeleteTarget("item", "top", sweep_round=1)])

    assert saved <= claimed
    for name in children:
        row = await s.row("item", name)
        assert (row.access_state, row.last_error) == ("unresolved", "parent_missing"), name


async def test_a_group_named_before_it_is_sent_gives_access_once_it_has_members(s: Source) -> None:
    named = (Grant("group", id="team"),)
    first = await s.writer.apply(s.ctx, [box("box"), doc("doc", grants=named)])
    assert [w.code for w in first[1].warnings] == ["group_not_defined"]
    assert await s.who("doc") == set()
    group = Change("group", "team", version=1, content=Content(title="team"), access=access(1, "none", "ann"))
    assert answers(await s.writer.apply(s.ctx, [group]))[0][3] is None
    assert await s.who("doc") == {"ann"}


async def test_add_and_remove_one_reader(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann")])
    change = AccessChange("item", "doc", 2, 1, add=to("bob"), remove=to("ann"))
    assert answers(await s.writer.change_access(s.ctx, [change]))[0][3] is None
    assert await s.who("doc") == {"bob"}
    assert (s.org, s.conn) in s.dropped


async def test_remove_only_never_adds(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann", "bob")])
    taking = dataclasses.replace(doc("doc", "bob", "cat", version=2), mode="remove_only")
    await s.writer.apply(s.ctx, [taking])
    assert await s.who("doc") == {"bob"}
    new = dataclasses.replace(doc("new", "cat"), mode="remove_only")
    await s.writer.apply(s.ctx, [new])
    assert await s.record("new") is None


async def test_loops_are_refused_also_when_two_moves_come_at_once(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("a", "ann"), box("b", "bob")])
    other = writer.Writer(s.processor, s.content, s._drop, s.ask, turns=writer.Turns())
    moves = [
        s.writer.apply(s.ctx, [box("a", "ann", version=2, parent="b")]),
        other.apply(s.ctx, [box("b", "bob", version=2, parent="a")]),
    ]
    codes = sorted(str(answers(o)[0][3]) for o in await asyncio.gather(*moves))
    assert codes == ["None", "parent_cycle"]
    assert [(await s.row("container", x)).parent for x in "ab"].count(None) == 1


async def test_a_push_and_the_delete_of_its_container_never_leave_an_item_in_a_gone_container(s: Source) -> None:
    other = writer.Writer(s.processor, s.content, s._drop, s.ask, turns=writer.Turns())
    for n in range(8):
        await s.writer.apply(s.ctx, [box(f"box{n}", "ann")])
        pushed, deleted = await asyncio.gather(
            s.writer.apply(s.ctx, [doc(f"d{n}", "ann", container=f"box{n}", inherit="container")]),
            other.delete(s.ctx, [DeleteTarget("container", f"box{n}", 2)]),
        )
        gone = (await s.row("container", f"box{n}")).state == "deleted"
        item = await s.row("item", f"d{n}")
        assert not (gone and item is not None and item.state == "live"), (answers(pushed), answers(deleted))


# -- the source --------------------------------------------------------------------------------------------------


async def test_revoked_credential_writes_nothing_after_the_revoke_answered(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("box", "ann")])
    await s.set_source(ingestCredentials=["client-2"])
    with pytest.raises(writer.RequestRefused) as refused:
        await s.writer.apply(s.ctx, [doc("doc", "ann")])
    assert refused.value.code == "not_authenticated"
    assert await s.row("item", "doc") is None
    assert await s.record("doc") is None


def before_the_source_is_taken(monkeypatch: pytest.MonkeyPatch, change: Callable[[], Awaitable[None]]) -> None:
    """``change`` happens once, after the transaction first read the source and before it holds it."""
    touch = GraphTransactionStore.touch_ingest_source
    done = False

    async def changed_first(*args: Any) -> Any:  # noqa: ANN401
        nonlocal done
        if not done:
            done = True
            await change()
        return await touch(*args)

    monkeypatch.setattr(GraphTransactionStore, "touch_ingest_source", changed_first)


@pytest.mark.parametrize(
    ("change", "code"),
    [({"ingestCredentials": ["client-2"]}, "not_authenticated"), ({"status": "DELETING"}, "source_deleting")],
    ids=["revoked", "deleting"],
)
async def test_what_happens_to_the_source_while_a_group_is_read_is_seen_under_its_lock(
    s: Source, monkeypatch: pytest.MonkeyPatch, change: dict, code: str
) -> None:
    await s.writer.apply(s.ctx, [box("box", "ann")])
    before_the_source_is_taken(monkeypatch, lambda: s.set_source(**change))
    with pytest.raises(writer.RequestRefused) as refused:
        await s.writer.apply(s.ctx, [doc("doc", "ann")])
    assert refused.value.code == code
    assert await s.record("doc") is None


async def test_org_grants_switched_off_while_a_group_is_read_are_not_written(
    s: Source, monkeypatch: pytest.MonkeyPatch
) -> None:
    await s.set_source(orgGrantsAllowed=True)
    await s.writer.apply(s.ctx, [box("box", "ann")])
    before_the_source_is_taken(monkeypatch, lambda: s.set_source(orgGrantsAllowed=False))
    outcomes = await s.writer.apply(s.ctx, [doc("doc", "ann", grants=(Grant("org"), *to("ann")))])
    assert answers(outcomes)[0][3] == "org_grant_not_allowed"
    assert await s.who("doc") == {"ann"}


async def test_guard_failure_rolls_back(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann")])

    async def refuse(tx: Any, source: Any) -> None:  # noqa: ANN401
        assert source.mode == "push"
        raise LookupError("not now")

    with pytest.raises(LookupError):
        await s.writer.apply(s.ctx, [doc("doc", "bob", version=2), doc("new", "bob")], refuse)
    assert await s.who("doc") == {"ann"}
    assert await s.record("new") is None
    assert await s.row("item", "new") is None


async def test_another_org_and_another_source_write_nothing(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann")])
    elsewhere = dataclasses.replace(s.ctx, org_id=uuid.uuid4().hex[:24])

    async def as_the_other_org() -> None:
        with for_org(elsewhere.org_id, job="custom-source-test"):
            await s.writer.apply(elsewhere, [doc("doc", "bob", version=2)])

    with pytest.raises(writer.RequestRefused) as refused:
        await asyncio.get_running_loop().create_task(as_the_other_org(), context=contextvars.Context())
    assert refused.value.code == "not_found"
    sibling = dataclasses.replace(s.ctx, connector_id=s.other_conn)
    with pytest.raises(writer.RequestRefused):
        await s.writer.delete(sibling, [DeleteTarget("item", "doc", 2)])
    assert await s.who("doc") == {"ann"}
    for missing in ("org_id", "connector_id", "client_id"):
        with pytest.raises(ValueError, match="needs"):
            await s.writer.apply(dataclasses.replace(s.ctx, **{missing: ""}), [doc("doc", "bob", version=2)])


async def test_an_address_on_hold_waits_and_no_answer_is_an_error(s: Source, monkeypatch: pytest.MonkeyPatch) -> None:
    await s.open_doors()     # whoever is still closed is warned about
    s.accounts["bob@x.io"] = AddressAnswer(s.people["bob"][1], "life-1", on_hold=True, used_before=True)
    outcomes = await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann", "bob")])
    assert [w.code for w in outcomes[1].warnings] == ["email_pending"]
    assert await s.who("doc") == {"ann"}

    async def silent(org_id: str, addresses: Any) -> dict:  # noqa: ANN401
        return {}

    monkeypatch.setattr(s.writer, "_ask", silent)
    outcomes = await s.writer.apply(s.ctx, [doc("other", "ann")])
    assert answers(outcomes)[0][3] == "not_processed"
    assert await s.record("other") is None


async def test_the_open_deletes_reach_everything_above_and_below_their_roots(
    s: Source, monkeypatch: pytest.MonkeyPatch, saved_rows: SavedRows,  # noqa: F811
) -> None:
    await s.writer.apply(s.ctx, [
        box("outer"), box("inner", parent="outer"), box("sub", parent="inner"), box("aside"),
        box("under_it", parent="sub"),
        doc("page", container="outer"),
    ])
    row = await s.row("container", "sub")
    async with s.processor.write_transaction() as tx:
        await tx.lock_ingest_rows(s.org, s.conn, [RowKey(row.id, "container", "sub")])
        with saved_rows.by_hand():
            await tx.save_ingest_rows(s.org, [dataclasses.replace(row, state="deleting")])
    seen: dict[str, tuple[bool, bool]] = {}
    facts = writer.Facts

    def spy(**kwargs: Any) -> Any:  # noqa: ANN401
        seen[current[0]] = (kwargs["deleting_below"], kwargs["deleting_above"])
        return facts(**kwargs)

    monkeypatch.setattr(writer, "Facts", spy)
    current = [""]
    for name, entry in (
        ("outer", box("outer", "ann", version=2)),
        ("inner", box("inner", "ann", version=2, parent="outer")),
        ("aside", box("aside", "ann", version=2)),
        ("page", doc("page", "ann", version=2, container="outer")),
        ("under", doc("under", "ann", container="under_it")),
        ("group", Change("group", "team", version=1, content=Content(title="t"), access=access(1, "none", "ann"))),
    ):
        current[0] = name
        await s.writer.apply(s.ctx, [entry])
    assert seen == {
        "outer": (True, False), "inner": (True, False), "aside": (False, False), "page": (False, False),
        "under": (False, True), "group": (True, False),
    }


async def test_a_push_without_a_list_follows_no_parent_below_what_is_being_deleted(
    s: Source, saved_rows: SavedRows,  # noqa: F811
) -> None:
    """``low`` lost its parent while that was in another folder. ``top``, above both, is on its way out."""
    def over(version: int, container: str) -> Change:
        return doc("over", "ann", version=version, container=container)

    low = doc("low", version=1, container="sub", parent="over", inherit="parent")
    await s.writer.apply(s.ctx, [box("top"), box("sub", parent="top"), box("aside"), over(1, "sub"), low])
    assert await s.who("low") == {"ann"}
    await s.writer.apply(s.ctx, [over(2, "aside")])
    await s.writer.apply(s.ctx, [over(3, "sub")])
    assert (await s.who("over"), await s.who("low")) == ({"ann"}, set())
    row = await s.row("container", "top")
    async with s.processor.write_transaction() as tx:
        await tx.lock_ingest_rows(s.org, s.conn, [RowKey(row.id, "container", "top")])
        with saved_rows.by_hand():
            await tx.save_ingest_rows(s.org, [dataclasses.replace(row, state="deleting")])
    outcomes = await s.writer.apply(s.ctx, [dataclasses.replace(low, access=UNSET)])
    assert await s.who("low") == set()
    assert [(o.error.code, o.error.retryable) for o in outcomes] == [("entity_deleting", True)]


# -- crashes -----------------------------------------------------------------------------------------------------


class Killed(BaseException):
    """The process is gone: nothing below catches it."""


@pytest.mark.parametrize("step", ["stored", "claimed", "written", "counted", "committed", "published"])
async def test_a_process_killed_after_any_step_repairs_itself_and_never_widens(
    s: Source, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    await s.writer.apply(s.ctx, [box("box", "ann", "bob"), doc("doc", "ann", "bob")])
    push = [doc("doc", "bob", version=2, text="new")]
    targets: dict[str, tuple[Any, str]] = {
        "stored": (s.content, "store_inline"),
        "claimed": (writer.people, "recheck"),
        "written": (s.writer, "_write_access"),
        "counted": (s.writer, "_entry"),
        "committed": (s.writer, "_transaction"),
        "published": (s.processor, "publish_record_events"),
    }
    owner, name = targets[step]
    real = getattr(owner, name)

    async def die(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        await real(*args, **kwargs)
        raise Killed

    with monkeypatch.context() as broken:
        broken.setattr(owner, name, die)
        with pytest.raises(Killed):
            await s.writer.apply(s.ctx, push)
    committed = step in ("committed", "published")
    assert await s.who("doc") == ({"bob"} if committed else {"ann", "bob"})
    outcomes = await s.writer.apply(s.ctx, push)
    assert answers(outcomes) == [UNCHANGED if committed else STORED]
    assert await s.who("doc") == {"bob"}
    assert s.content.stored[(await s.record("doc"))["storageDocumentId"]].data == "new"


# -- order -------------------------------------------------------------------------------------------------------


async def test_shuffled_and_repeated_batches_end_the_same(s: Source) -> None:
    batch = [
        box("box", "ann"), box("sub", "bob", parent="box"),
        doc("p", container="sub", inherit="container"), doc("c", container="sub", parent="p", inherit="parent"),
        doc("v", "cat", version=2), doc("v2", "ann"),
    ]
    late = [doc("v", "ann", version=1)]
    order = random.Random(7)
    for _ in range(3):
        sent = order.sample(batch, len(batch))
        await s.writer.apply(s.ctx, sent)
        await s.writer.apply(s.ctx, late)
    found = {x: await s.who(x) for x in ("p", "c", "v", "v2")}
    assert found == {"p": {"ann", "bob"}, "c": {"ann", "bob"}, "v": {"cat"}, "v2": {"ann"}}


# -- races -------------------------------------------------------------------------------------------------------


async def test_a_title_change_at_the_same_moment_keeps_combine_all(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("box", "ann"), doc("doc", "ann", "bob")])
    other = writer.Writer(s.processor, s.content, s._drop, s.ask, turns=writer.Turns())
    closed = Change("item", "doc", version=3, access=access(3, "container", "ann", "bob", combine="all"))
    retitled = Change("item", "doc", version=2, content=Content(title="renamed"))
    await asyncio.gather(s.writer.apply(s.ctx, [closed]), other.apply(s.ctx, [retitled]))
    assert await s.who("doc") == {"ann"}


async def test_where_all_is_no_longer_supported_a_whole_entry_may_only_take_readers_away(s: Source) -> None:
    def whole(version: int, *names: str, container: str = "box") -> Change:
        return dataclasses.replace(doc("doc", version=version, container=container),
                                   access=access(version, "container", *names, combine="all"))

    everyone = [box("box", "ann", "bob", "cat"), box("open", "ann", "bob", "cat")]
    first = await s.writer.apply(s.ctx, [*everyone, whole(1, "ann", "bob")])
    assert not [o.error for o in first if o.error]
    ctx = dataclasses.replace(s.ctx, capabilities=s.ctx.capabilities - {"combineAll"})
    for refused in (whole(2, "ann", "bob", "cat"), whole(2, "ann", "cat"), whole(2, "ann", container="open")):
        assert [o.error and o.error.code for o in await s.writer.apply(ctx, [refused])] == ["not_supported_yet"]
        assert await s.who("doc") == {"ann", "bob"}
    assert answers(await s.writer.apply(ctx, [dataclasses.replace(whole(2, "ann"), content=UNSET)])) \
        == [("unchanged", "applied", None, None)]  # its container came again
    assert await s.who("doc") == {"ann"}
    assert (await s.row("item", "doc")).combine == "all"


@pytest.mark.parametrize("later", ["the same", "a newer one"])
async def test_a_push_sent_again_while_the_first_still_waits_for_a_row_ends_as_one(s: Source, later: str) -> None:
    """A client whose connection was cut sends its push again, and another process takes it. ``single`` was pushed once."""
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann", text="old"), doc("single", "ann", text="old")])
    first = [doc("doc", "bob", version=2, text="new"), doc("fresh", "bob", version=2, text="new")]
    newer = [doc("doc", "cat", version=3, text="newest"), doc("fresh", "cat", version=3, text="newest")]
    second = first if later == "the same" else newer
    other = writer.Writer(s.processor, s.content, s._drop, s.ask, turns=writer.Turns())
    s.sent()

    async with s.processor.data_store_provider.transaction(explicit=True) as tx:
        await tx.lock_ingest_rows(s.org, s.conn, [RowKey(s.id("item", "doc"), "item", "doc")])
        pushes = [asyncio.create_task(s.writer.apply(s.ctx, first))]
        await asyncio.sleep(1)
        pushes.append(asyncio.create_task(other.apply(s.ctx, second)))
        await asyncio.sleep(2)
        assert not any(push.done() for push in pushes)
        assert (await s.record("doc"))["recordName"] == "doc"
        assert await s.who("doc") == {"ann"}
    outcomes = [answers(done) for done in await asyncio.gather(*pushes)]

    # Whoever gets the freed row first writes first. An older push that comes second is told so; nothing else is refused.
    overtaken = {("stale", "stale", None, "stale_version")} if later == "a newer one" else set()
    assert not [o for o in outcomes[1] if o[3]] and not {o for o in outcomes[0] if o[3]} - overtaken, outcomes
    if later == "the same":
        assert sorted(outcomes) == [[STORED] * 2, [UNCHANGED] * 2]
        told = [p["recordId"] for event, p in s.sent() if event in ("newRecord", "updateRecord", "reindexRecord")]
        assert len(told) == len(set(told)) == 2, told
    await s.writer.apply(s.ctx, [dataclasses.replace(second[0], external_id="single")])
    version, reader, text = (2, "bob", "new") if later == "the same" else (3, "cat", "newest")
    edges = {}
    for name in ("doc", "fresh", "single"):
        row, record, node = await s.row("item", name), await s.record(name), s.id("item", name)
        assert (row.version, row.state, await s.who(name)) == (version, "live", {reader}), name
        assert s.content.stored[record["storageDocumentId"]].data == text, name
        edges[name] = {
            c: len(await s.provider.get_edges_to_node(f"{C.RECORDS.value}/{node}", c)
                   + await s.provider.get_edges_from_node(f"{C.RECORDS.value}/{node}", c))
            for c in (C.PERMISSION.value, C.BELONGS_TO.value, C.IS_OF_TYPE.value, C.INHERIT_PERMISSIONS.value)
        }
    assert edges["doc"] == edges["fresh"] == edges["single"], edges


async def test_two_whole_lists_at_the_same_moment_never_both_stay(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann")])
    other = writer.Writer(s.processor, s.content, s._drop, s.ask, turns=writer.Turns())
    lists = {2: "bob", 3: "cat"}
    await asyncio.gather(*(
        w.apply(s.ctx, [Change("item", "doc", version=v, access=access(v, "none", lists[v]))])
        for w, v in ((s.writer, 2), (other, 3))
    ))
    assert await s.who("doc") == {"cat"}


@pytest.mark.parametrize("first", ["move", "child"])
async def test_a_child_never_keeps_inheriting_from_a_parent_that_moved_away(s: Source, first: str) -> None:
    await s.writer.apply(s.ctx, [box("box", "ann"), box("open", "bob"), doc("p", inherit="container")])
    other = writer.Writer(s.processor, s.content, s._drop, s.ask, turns=writer.Turns())
    move = lambda: s.writer.apply(s.ctx, [doc("p", version=2, container="open", inherit="container")])  # noqa: E731
    push = lambda: other.apply(s.ctx, [doc("c", parent="p", inherit="parent")])  # noqa: E731
    one, two = (move, push) if first == "move" else (push, move)
    task = asyncio.create_task(one())
    await asyncio.sleep(0.02)
    await asyncio.gather(task, two())
    assert await s.who("p") == {"bob"}
    assert await s.who("c") == set()


async def test_a_title_change_does_not_index_again(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann")])
    key = s.id("item", "doc")
    await s.provider.batch_update_nodes(
        [{"_key": key, "id": key, "indexingStatus": "COMPLETED"}], C.RECORDS.value
    )
    await s.writer.apply(s.ctx, [Change("item", "doc", version=2, content=Content(title="renamed"))])
    assert (await s.record("doc"))["indexingStatus"] == "COMPLETED"
    assert len(announced(s)) == 1


# -- licence -----------------------------------------------------------------------------------------------------


async def test_a_revoke_without_a_licence_is_applied(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann", "bob")])
    # A stored type the gate does hold back, and no licence.
    await s.set_source(type="Jira", scope="team")
    s.processor._reads_licence = True
    s.processor.config_service = MagicMock(get_config=AsyncMock(return_value={"allowed": False}))
    assert await s.processor._unlicensed(s.conn)
    change = AccessChange("item", "doc", 2, 1, remove=to("bob"))
    assert answers(await s.writer.change_access(s.ctx, [change]))[0][3] is None
    assert await s.who("doc") == {"ann"}


async def test_an_access_write_that_raises_rolls_back_the_claim(
    s: Source, monkeypatch: pytest.MonkeyPatch
) -> None:
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann", "bob")])

    async def owed(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        raise AccessLimitOwed("lapsed")

    push = doc("doc", "ann", version=2)
    with monkeypatch.context() as broken:
        broken.setattr(writer.graph_writes, "replace_access", owed)
        assert answers(await s.writer.apply(s.ctx, [push]))[0][3] == "not_processed"
        assert (await s.row("item", "doc")).version == 1
        assert await s.who("doc") == {"ann", "bob"}
    assert answers(await s.writer.apply(s.ctx, [push])) == [("unchanged", "applied", None, None)]
    assert await s.who("doc") == {"ann"}


async def test_a_file_by_reference_is_stored_and_a_wrong_reference_refuses_only_its_entry(s: Source) -> None:
    owner = s.id("item", "file")
    stored = await s.content.store_inline(s.ctx, owner, body("abc"))
    s.content.refs[(s.org, s.conn, owner, "ref-1")] = stored.upload_id

    def pushed(external_id: str, ref: str) -> Change:
        content = Content(title=external_id, body=Body("ref", ref=ref))
        return Change("item", external_id, version=1, content=content, container="box", access=access(1, "none", "ann"))

    outcomes = await s.writer.apply(s.ctx, [box("box"), pushed("file", "ref-1"), pushed("other", "ref-1")])
    assert [a[3] for a in answers(outcomes)] == [None, None, "content_ref_invalid"]
    record = await s.record("file")
    assert (record["mimeType"], record["storageDocumentId"]) == ("application/pdf", stored.document_id)
    assert (await s.file("file"))["extension"] == "pdf"
    assert await s.record("other") is None
    assert await s.row("item", "other") is None


async def test_a_new_reference_to_the_same_file_changes_nothing_and_a_new_title_keeps_its_type(s: Source) -> None:
    owner = s.id("item", "file")
    stored = await s.content.store_inline(s.ctx, owner, body("abc"))
    for ref in ("ref-1", "ref-2"):
        s.content.refs[(s.org, s.conn, owner, ref)] = stored.upload_id

    def pushed(version: int, ref: str | None, title: str = "Plan") -> Change:
        sent = Content(title=title) if ref is None else Content(title=title, body=Body("ref", ref=ref))
        return Change("item", "file", version=version, content=sent, container="box", access=access(1, "none", "ann"))

    await s.writer.apply(s.ctx, [box("box"), pushed(1, "ref-1")])
    assert answers(await s.writer.apply(s.ctx, [pushed(1, "ref-2")])) == [("unchanged", "unchanged", None, None)]
    assert answers(await s.writer.apply(s.ctx, [pushed(2, None, "Renamed")])) == [("applied", "unchanged", None, None)]
    record = await s.record("file")
    assert (record["recordName"], record["mimeType"], record["storageDocumentId"]) == (
        "Renamed", "application/pdf", stored.document_id,
    )
    assert (await s.file("file"))["extension"] == "pdf"


async def test_people_are_read_again_only_after_the_source_is_taken(
    s: Source, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two pushes of one source would otherwise each hold a person the other one waits for."""
    steps: list[str] = []
    recheck, touch = writer.people.recheck, GraphTransactionStore.touch_ingest_source

    async def rechecked(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        steps.append("people")
        return await recheck(*args, **kwargs)

    async def touched(*args: Any) -> Any:  # noqa: ANN401
        steps.append("source")
        return await touch(*args)

    monkeypatch.setattr(writer.people, "recheck", rechecked)
    monkeypatch.setattr(GraphTransactionStore, "touch_ingest_source", touched)
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann")])
    assert steps[:2] == ["source", "people"]


async def test_each_change_tells_the_other_services_what_a_connector_would(s: Source) -> None:
    def seen() -> list[tuple[str, str, str | None]]:
        sent = s.sent()
        assert {p["orgId"] for _, p in sent} <= {s.org}
        return sorted((event, p["recordId"], p.get("recordName")) for event, p in sent if "recordId" in p)

    await s.writer.apply(s.ctx, [box("box"), box("other"), doc("doc", "ann")])
    node = s.id("item", "doc")
    assert seen() == [("newRecord", node, "doc"), ("upsert", node, "doc")]

    await s.writer.apply(s.ctx, [doc("doc", "ann", version=2, text="new text")])
    assert seen() == [("updateRecord", node, "doc")]

    renamed = dataclasses.replace(doc("doc", "ann", version=3, text="new text"),
                                  content=Content(title="Renamed", body=body("new text")))
    await s.writer.apply(s.ctx, [renamed])
    assert seen() == [("upsert", node, "Renamed")]

    await s.writer.apply(s.ctx, [dataclasses.replace(renamed, version=3, access=access(4, "none", "bob"))])
    assert s.sent() == []

    await s.indexed("doc", "vrid-1")
    await s.writer.apply(s.ctx, [dataclasses.replace(renamed, version=5, container="other")])
    sent = s.sent()
    assert ("syncVectorMembership", {"virtualRecordId": "vrid-1", "orgId": s.org, "connectorId": s.conn}) in sent
    assert [e for e, _ in sent if e != "syncVectorMembership"] == ["upsert"]


async def test_a_delete_sends_what_a_connector_delete_sends(s: Source, monkeypatch: pytest.MonkeyPatch) -> None:
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann"), doc("twin", "ann")])
    await s.indexed("doc", "vrid-1")
    await s.indexed("twin", "vrid-2")
    s.sent()
    await s.writer.delete(s.ctx, [DeleteTarget("item", "doc", 2)])
    pushed = s.sent()

    connector = copy.copy(s.processor)
    connector.org_id = s.org
    # A custom source never uses the trash; a connector with the trash switched off deletes the same way.
    monkeypatch.setattr(processor_module, "is_soft_delete_enabled", AsyncMock(return_value=False))
    await connector.on_record_deleted(s.id("item", "twin"))
    built_in = s.sent()

    def alike(sent: list, record_id: str, virtual_record_id: str) -> list:
        text = json.dumps(sent, sort_keys=True).replace(record_id, "ID").replace(virtual_record_id, "VRID")
        return [(event, {**payload, "timestamp": 0}) for event, payload in json.loads(text)]

    assert [e for e, _ in pushed] == ["deleteRecord", "delete"]
    assert alike(pushed, s.id("item", "doc"), "vrid-1") == alike(built_in, s.id("item", "twin"), "vrid-2")
    assert pushed[0][1]["virtualRecordId"] == "vrid-1"
    assert await s.record("doc") is None


async def test_a_parent_is_deleted_only_once_empty_and_a_restore_is_a_new_record(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("box"), doc("top", "ann"), doc("child", "ann", parent="top")])
    await s.indexed("child", "vrid-1")
    s.sent()
    refused = await s.writer.delete(s.ctx, [DeleteTarget("item", "top", 2)])
    assert [o.error.code for o in refused] == ["has_children"]
    assert s.sent() == []

    await s.writer.delete(s.ctx, [DeleteTarget("item", "child", 2)])
    await s.writer.delete(s.ctx, [DeleteTarget("item", "top", 2)])
    # As for any connector, a record that was never indexed has a title to drop and nothing else.
    assert [(e, p["recordId"]) for e, p in s.sent()] == [
        ("deleteRecord", s.id("item", "child")), ("delete", s.id("item", "child")), ("delete", s.id("item", "top")),
    ]

    await s.writer.apply(s.ctx, [dataclasses.replace(doc("top", "ann", version=3), restore_of=2)])
    assert sorted(e for e, p in s.sent() if p["recordId"] == s.id("item", "top")) == ["newRecord", "upsert"]


async def as_indexed(s: Source, external_id: str, virtual_record_id: str) -> None:
    node = s.id("item", external_id)
    await s.provider.batch_update_nodes([{
        "_key": node, "id": node, "virtualRecordId": virtual_record_id, "hasIndexedCopy": True,
        "indexingStatus": "COMPLETED",
    }], C.RECORDS.value)


def without_text(external_id: str, version: int) -> Change:
    content = Content(title=external_id, body=Body("none", reason="removed"))
    return dataclasses.replace(doc(external_id, "ann", version=version), content=content)


async def test_text_taken_out_of_an_item_is_no_longer_searchable(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann"), doc("twin", "ann")])
    await as_indexed(s, "doc", "shared")
    await as_indexed(s, "twin", "shared")
    s.sent()

    await s.writer.apply(s.ctx, [without_text("doc", 2)])

    record = await s.record("doc")
    assert (record.get("virtualRecordId"), record.get("hasIndexedCopy")) == (None, False)
    assert not is_searchable_record(record)
    # The consumer keeps what another record still names: this one has let go, the other has not.
    assert is_searchable_record(await s.record("twin"))
    assert [(e, p) for e, p in s.sent() if e == "deindexRecord"] == [("deindexRecord", {
        "orgId": s.org, "connectorId": s.conn, "recordId": s.id("item", "doc"), "virtualRecordId": "shared",
    })]

    await s.writer.apply(s.ctx, [without_text("doc", 3)])
    assert [e for e, _ in s.sent() if e == "deindexRecord"] == []


@pytest.mark.parametrize("indexed_before", [False, True])
async def test_text_taken_out_while_it_is_being_indexed_is_announced_and_changes_the_revision(
    s: Source, indexed_before: bool,
) -> None:
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann")])
    if indexed_before:
        await as_indexed(s, "doc", "vrid-1")
        await s.writer.apply(s.ctx, [doc("doc", "ann", version=2, text="other text")])
    revision = (await s.record("doc"))["externalRevisionId"]
    s.sent()

    await s.writer.apply(s.ctx, [without_text("doc", 3)])

    assert revision and (await s.record("doc")).get("externalRevisionId") is None
    assert [(p["recordId"], p["virtualRecordId"]) for e, p in s.sent() if e == "deindexRecord"] == [
        (s.id("item", "doc"), "vrid-1" if indexed_before else None)
    ]


async def test_replaced_text_stays_found_until_the_new_text_is_indexed_as_for_any_connector(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann")])
    await as_indexed(s, "doc", "vrid-1")
    await s.writer.apply(s.ctx, [doc("doc", "ann", version=2, text="other text")])
    record = await s.record("doc")
    assert (record["virtualRecordId"], record["indexingStatus"]) == ("vrid-1", "QUEUED")
    assert is_searchable_record(record)


async def test_blocks_are_stored_as_blocks(s: Source) -> None:
    content = Content(title="doc", body=Body("blocks", data={"blocks": []}))
    await s.writer.apply(s.ctx, [box("box"), dataclasses.replace(doc("doc", "ann"), content=content)])
    assert (await s.record("doc"))["mimeType"] == "application/blocks"


def broker_refuses(s: Source, *events: str) -> None:
    """The broker takes everything but these events; called with none, it takes everything again."""
    s.processor.messaging_producer.send_messages.side_effect = (
        lambda _topic, messages: [m["eventType"] not in events for _key, m in messages]
    )


@pytest.mark.parametrize("by", ["asked", "next_write"])
async def test_a_delete_the_broker_did_not_take_is_kept_and_sent_again(
    s: Source, monkeypatch: pytest.MonkeyPatch, by: str,
) -> None:
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann")])
    await s.indexed("doc", "vrid-1")
    monkeypatch.setattr(writer, "_BROKER_PAUSE", 0)
    broker_refuses(s, "deleteRecord")
    await s.writer.delete(s.ctx, [DeleteTarget("item", "doc", 2)])
    assert (await s.row("item", "doc")).retry_at is not None
    broker_refuses(s)
    s.sent()

    # Another organization, naming this source, is given nothing and takes nothing.
    stranger = uuid.uuid4().hex[:24]

    async def as_the_other_org() -> int:
        with for_org(stranger, job="custom-source-test"):
            return await s.writer.send_unsent(stranger, s.conn)

    assert await asyncio.get_running_loop().create_task(as_the_other_org(), context=contextvars.Context()) == 0
    assert s.sent() == []

    if by == "asked":
        assert await s.writer.send_unsent(s.org, s.conn) == 1
    else:
        await s.writer.apply(s.ctx, [doc("other", "ann")])
    again = [p for e, p in s.sent() if e == "deleteRecord"]
    assert [(p["orgId"], p["recordId"], p["virtualRecordId"]) for p in again] == [
        (s.org, s.id("item", "doc"), "vrid-1")
    ]
    assert (await s.row("item", "doc")).retry_at is None
    assert await s.writer.send_unsent(s.org, s.conn) == 0
    assert [e for e, _ in s.sent() if e == "deleteRecord"] == []


async def test_every_delete_still_owed_is_sent_also_after_a_second_life(
    s: Source, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(writer, "_BROKER_PAUSE", 0)
    broker_refuses(s, "deleteRecord")
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann")])
    await s.indexed("doc", "vrid-1")
    await s.writer.delete(s.ctx, [DeleteTarget("item", "doc", 2)])
    await s.writer.apply(s.ctx, [dataclasses.replace(doc("doc", "ann", version=3), restore_of=2)])
    await s.indexed("doc", "vrid-2")
    await s.writer.delete(s.ctx, [DeleteTarget("item", "doc", 4)])
    broker_refuses(s)
    s.sent()

    assert await s.writer.send_unsent(s.org, s.conn) == 1

    assert sorted(p["virtualRecordId"] for e, p in s.sent() if e == "deleteRecord") == ["vrid-1", "vrid-2"]
    assert (await s.row("item", "doc")).retry_at is None


async def test_a_removed_text_the_broker_did_not_hear_of_is_announced_again(
    s: Source, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(writer, "_BROKER_PAUSE", 0)
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann")])
    await as_indexed(s, "doc", "vrid-1")
    broker_refuses(s, "deindexRecord")
    await s.writer.apply(s.ctx, [without_text("doc", 2)])
    assert (await s.row("item", "doc")).retry_at is not None
    broker_refuses(s)
    s.sent()

    await s.writer.apply(s.ctx, [doc("other", "ann")])

    assert [(p["recordId"], p["virtualRecordId"]) for e, p in s.sent() if e == "deindexRecord"] == [
        (s.id("item", "doc"), "vrid-1")
    ]
    assert (await s.row("item", "doc")).retry_at is None


@pytest.mark.parametrize("broken", ["refuses", "hangs"])
async def test_a_push_does_not_pay_for_a_broker_that_is_down(
    s: Source, monkeypatch: pytest.MonkeyPatch, broken: str,
) -> None:
    monkeypatch.setattr(writer, "_BROKER_SECONDS", 0.2)
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann"), doc("second", "ann")])
    await s.indexed("doc", "vrid-1")
    await s.indexed("second", "vrid-2")
    tries: list[int] = []

    async def down(topic: str, messages: list) -> list[bool]:
        if topic != "record-events":
            return [True] * len(messages)
        tries.append(len(messages))
        if broken == "hangs":
            await asyncio.sleep(60)
        return [False] * len(messages)

    s.processor.messaging_producer.send_messages.side_effect = down
    started = time.monotonic()

    await s.writer.delete(s.ctx, [DeleteTarget("item", "doc", 2)])
    await s.writer.delete(s.ctx, [DeleteTarget("item", "second", 2)])
    await s.writer.apply(s.ctx, [box("aside")])

    assert tries == [1], "after a failure nothing is tried for a while"
    assert time.monotonic() - started < 30
    for name in ("doc", "second"):
        assert (await s.row("item", name)).retry_at is not None, name


async def test_access_is_dropped_when_nobody_knows_whether_the_commit_landed(
    s: Source, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann", "bob")])
    s.dropped.clear()
    commit, touch = GraphTransactionStore.commit, GraphTransactionStore.touch_ingest_source
    writing: list[Any] = []
    lost: list[bool] = []

    async def noting(tx: Any, *args: Any) -> Any:  # noqa: ANN401
        writing.append(tx)
        return await touch(tx, *args)

    async def landed_then_lost(tx: Any) -> None:  # noqa: ANN401
        await commit(tx)
        if tx in writing and not lost:
            lost.append(True)
            raise ConnectionError("the answer of the commit was lost")

    monkeypatch.setattr(GraphTransactionStore, "touch_ingest_source", noting)
    monkeypatch.setattr(GraphTransactionStore, "commit", landed_then_lost)

    await s.writer.apply(s.ctx, [doc("doc", "ann", version=2)])

    assert lost and await s.who("doc") == {"ann"}
    assert s.dropped == [(s.org, s.conn)]


async def test_more_children_than_one_move_can_cut_is_not_supported_yet(
    s: Source, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await s.writer.apply(s.ctx, [
        box("box"), box("elsewhere"), doc("top", "ann"),
        *(doc(f"child-{n}", parent="top", inherit="parent") for n in range(3)),
    ])
    monkeypatch.setattr(graph_writes, "MAX_CUT_CHILDREN", 2)

    moved = await s.writer.apply(s.ctx, [doc("top", "ann", version=2, container="elsewhere")])

    assert [(o.error.code, o.error.retryable) for o in moved] == [("not_supported_yet", False)]
    assert (await s.row("item", "top")).container == "box"
    assert await s.who("child-0") == {"ann"}


@pytest.mark.parametrize("refusal", ["request", "guard"])
async def test_what_was_saved_before_a_refusal_is_still_answered(
    s: Source, monkeypatch: pytest.MonkeyPatch, refusal: str,
) -> None:
    await s.writer.apply(s.ctx, [box("box")])
    transaction = writer.Writer._transaction

    async def refused_from_the_third(self: Any, ctx: Any, group: list, *rest: Any) -> Any:  # noqa: ANN401
        if len(group) > 1:
            raise ValueError("one of them is at fault")
        if group[0].external_id == "c":
            raise (writer.RequestRefused("not_authenticated") if refusal == "request"
                   else writer._GuardRefused(RuntimeError("revoked")))
        return await transaction(self, ctx, group, *rest)

    monkeypatch.setattr(writer.Writer, "_transaction", refused_from_the_third)

    outcomes = await s.writer.apply(s.ctx, [doc("a", "ann"), doc("b", "ann"), doc("c", "ann"), doc("d", "ann")])

    assert [o.error.code if o.error else o.content for o in outcomes] == [
        "applied", "applied", "not_processed", "not_processed"
    ]


async def test_two_machines_pushing_the_same_item_are_ordered_by_version(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann")])
    other = writer.Writer(s.processor, s.content, s._drop, s.ask, turns=writer.Turns())
    newer, older = await asyncio.gather(
        s.writer.apply(s.ctx, [doc("doc", "cat", version=3, text="three")]),
        other.apply(s.ctx, [doc("doc", "bob", version=2, text="two")]),
    )
    assert answers(newer) == [STORED]
    # Either it went first, or it is told it is behind.
    assert answers(older) == [STORED] or (older[0].content, older[0].access) == ("stale", "stale")
    assert await s.who("doc") == {"cat"}
    assert s.content.stored[(await s.record("doc"))["storageDocumentId"]].data == "three"


async def test_groups_naming_the_same_people_in_opposite_orders_all_finish(s: Source) -> None:
    await s.set_source(ingestCredentials=[CLIENT])
    other = writer.Writer(s.processor, s.content, s._drop, s.ask, turns=writer.Turns())
    second = dataclasses.replace(s.ctx, connector_id=s.other_conn)
    await s.provider.batch_update_nodes(
        [{"_key": s.other_conn, "id": s.other_conn, "ingestMode": "push", "ingestCredentials": [CLIENT]}], C.APPS.value
    )
    first_push = [box("box"), *(doc(f"d{i}", "ann", "bob") for i in range(10))]
    second_push = [box("box"), *(doc(f"d{i}", "bob", "ann") for i in reversed(range(10)))]
    for outcomes in await asyncio.gather(s.writer.apply(s.ctx, first_push), other.apply(second, second_push)):
        assert [a[3] for a in answers(outcomes)] == [None] * 11


# -- time and cancellation ---------------------------------------------------------------------------------------


async def test_past_the_deadline_no_group_is_started_and_the_committed_ones_are_answered(
    s: Source, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = s.writer._transaction
    groups = 0

    async def slow(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        nonlocal groups
        groups += 1
        done = await write(*args, **kwargs)
        await asyncio.sleep(max(0.0, deadline - time.monotonic()) + 0.05)
        return done

    monkeypatch.setattr(s.writer, "_transaction", slow)
    entries = [box("box"), *(doc(f"d{i}", "ann") for i in range(30))]
    deadline = time.monotonic() + 5
    outcomes = await s.writer.apply(s.ctx, entries, deadline=deadline)
    assert groups == 1
    assert [a[3] for a in answers(outcomes)] == [None] * 25 + ["not_processed"] * 6
    assert all(o.error.retryable for o in outcomes[25:])
    assert await s.row("item", "d24") is None
    assert answers(await s.writer.apply(s.ctx, entries))[25:] == [STORED] * 6


async def test_a_cancel_right_after_a_commit_still_publishes_its_events(
    s: Source, monkeypatch: pytest.MonkeyPatch
) -> None:
    await s.writer.apply(s.ctx, [box("box")])
    write = s.writer._transaction
    committed = asyncio.Event()

    async def held(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        done = await write(*args, **kwargs)
        committed.set()
        await asyncio.sleep(0.2)
        return done

    monkeypatch.setattr(s.writer, "_transaction", held)
    task = asyncio.create_task(s.writer.apply(s.ctx, [doc("doc", "ann"), *(doc(f"d{i}", "ann") for i in range(30))]))
    await committed.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # The group that committed is published before the cancel is passed on; no later one is started.
    assert len(announced(s)) == 25
    assert (await s.record("doc"))["indexingStatus"] == "QUEUED"
    assert await s.row("item", "d29") is None


async def test_a_process_that_dies_before_publishing_leaves_the_record_for_the_stranded_sweep(
    s: Source, monkeypatch: pytest.MonkeyPatch
) -> None:
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann")])
    assert (await s.record("doc"))["indexingStatus"] == "QUEUED"

    async def die(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        raise Killed

    changed = doc("doc", "ann", version=2, text="new")
    with monkeypatch.context() as broken:
        broken.setattr(s.processor, "publish_record_events", die)
        with pytest.raises(Killed):
            await s.writer.apply(s.ctx, [changed, doc("fresh", "ann")])
    # The sweep sends these again; a repeat of the push has nothing left to write.
    for external_id in ("doc", "fresh"):
        assert (await s.record(external_id))["indexingStatus"] == "NOT_STARTED"
    assert answers(await s.writer.apply(s.ctx, [changed])) == [UNCHANGED]


async def test_a_cache_that_cannot_be_dropped_does_not_turn_a_commit_into_a_failure(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann", "bob")])

    async def broken(org_id: str, connector_id: str) -> None:
        raise ConnectionError("cache")

    s.writer._drop = broken
    push = doc("doc", "ann", version=2, text="new")
    assert [a[3] for a in answers(await s.writer.apply(s.ctx, [push]))] == [None]
    assert len(announced(s)) == 2
    assert await s.who("doc") == {"ann"}


# -- a delete that takes what is under it ---------------------------------------------------------------------------


def folder_tree() -> list[Change]:
    """top > (sub > (deep, deeper under deep), page, child under page); aside is not under it."""
    return [
        box("top", "ann"), box("sub", parent="top"), box("aside", "ann"),
        doc("page", "ann", container="top"), doc("child", "ann", container="top", parent="page"),
        doc("deep", "ann", container="sub"), doc("deeper", "ann", container="sub", parent="deep"),
        doc("kept", "ann", container="aside"),
    ]


UNDER = ("page", "child", "deep", "deeper")


async def nothing_changed(s: Source) -> None:
    for name in (*UNDER, "kept"):
        assert await s.who(name) == {"ann"}, name
        assert (await s.row("item", name)).state == "live", name
    assert [(await s.row("container", c)).state for c in ("top", "sub", "aside")] == ["live"] * 3


async def test_a_folder_delete_with_cascade_leaves_nothing_readable_under_it(s: Source) -> None:
    await s.writer.apply(s.ctx, folder_tree())
    for n, name in enumerate(UNDER):
        await s.indexed(name, f"vrid-{n}")
    s.sent()

    outcomes = await s.writer.delete(s.ctx, [DeleteTarget("container", "top", 2, cascade=True)])

    assert answers(outcomes) == [(None, None, "applied", None)]
    for name in UNDER:
        assert await s.who(name) == set(), name
        assert await s.record(name) is None, name
        assert (await s.row("item", name)).state == "deleted", name
    assert [(await s.row("container", c)).state for c in ("top", "sub")] == ["deleted"] * 2
    assert sorted(p["virtualRecordId"] for e, p in s.sent() if e == "deleteRecord") == [
        f"vrid-{n}" for n in range(len(UNDER))
    ]
    assert await s.who("kept") == {"ann"}
    totals = (await s.provider.get_document(s.conn, C.APPS.value))["ingestTotals"]
    assert (totals["containers"], totals["items"]) == (1, 1)
    # A push that was on its way does not bring an entry back.
    late = await s.writer.apply(s.ctx, [doc("deep", "ann", container="sub")])
    assert late[0].error is not None
    assert await s.record("deep") is None


async def test_an_item_delete_with_cascade_takes_its_children(s: Source) -> None:
    await s.writer.apply(s.ctx, folder_tree())

    outcomes = await s.writer.delete(s.ctx, [DeleteTarget("item", "page", 2, cascade=True)])

    assert answers(outcomes)[0][2:] == ("applied", None)
    assert [await s.record(n) is None for n in ("page", "child", "deep")] == [True, True, False]


@pytest.mark.parametrize("why", ["too_many", "stale", "a_fault_on_the_way"])
async def test_a_cascade_that_cannot_be_finished_changes_nothing(
    s: Source, monkeypatch: pytest.MonkeyPatch, why: str,
) -> None:
    await s.writer.apply(s.ctx, folder_tree())
    await s.writer.apply(s.ctx, [box("top", "ann", version=5)])
    if why == "too_many":
        monkeypatch.setattr(writer, "MAX_CASCADE", 4)
    if why == "a_fault_on_the_way":
        delete, done = GraphTransactionStore.delete_single_record, []

        async def dies_on_the_third(tx: Any, record_id: str) -> Any:  # noqa: ANN401
            done.append(record_id)
            if len(done) % 3 == 0:
                raise ConnectionError("cut")
            return await delete(tx, record_id)

        monkeypatch.setattr(GraphTransactionStore, "delete_single_record", dies_on_the_third)

    outcome = (await s.writer.delete(
        s.ctx, [DeleteTarget("container", "top", 4 if why == "stale" else 9, cascade=True)]
    ))[0]

    assert outcome.error.code == {
        "too_many": "not_supported_yet", "stale": "stale_version", "a_fault_on_the_way": "not_processed",
    }[why]
    await nothing_changed(s)


async def test_what_is_added_under_a_folder_while_it_is_being_deleted_goes_with_it(
    s: Source, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await s.writer.apply(s.ctx, folder_tree())

    async def add() -> None:
        # Another machine: it has turns of its own, so it does not wait for the delete under way.
        other = writer.Writer(s.processor, s.content, s._drop, s.ask, turns=writer.Turns())
        assert answers(await other.apply(s.ctx, [doc("late", "ann", container="sub")])) == [STORED]

    before_the_source_is_taken(monkeypatch, add)

    outcomes = await s.writer.delete(s.ctx, [DeleteTarget("container", "top", 2, cascade=True)])

    assert answers(outcomes)[0][2:] == ("applied", None)
    assert await s.record("late") is None
    assert (await s.row("item", "late")).state == "deleted"


@pytest.mark.parametrize("seed", range(4))
async def test_random_trees_lose_exactly_what_is_under_the_deleted_folder(s: Source, seed: int) -> None:
    rng = random.Random(seed)
    folders: dict[str, str | None] = {}
    for n in range(6):
        folders[f"f{n}"] = rng.choice([None, *folders]) if n else None
    items: dict[str, tuple[str, str | None]] = {}
    for n in range(12):
        folder = rng.choice(list(folders))
        parent = rng.choice([None, *(i for i, (f, _) in items.items() if f == folder)])
        items[f"i{n}"] = (folder, parent)
    await s.writer.apply(s.ctx, [
        *(box(f, "ann", parent=p) if p is None else box(f, parent=p) for f, p in folders.items()),
        *(doc(i, "ann", container=f, parent=p) for i, (f, p) in items.items()),
    ])
    top = rng.choice(list(folders))
    gone = {top}
    while more := {f for f, p in folders.items() if p in gone} - gone:
        gone |= more

    outcomes = await s.writer.delete(s.ctx, [DeleteTarget("container", top, 2, cascade=True)])

    assert answers(outcomes)[0][2:] == ("applied", None)
    for name, (folder, _) in items.items():
        assert await s.who(name) == (set() if folder in gone else {"ann"}), (name, folders, items, top)
        assert (await s.row("item", name)).state == ("deleted" if folder in gone else "live"), name
    for name in folders:
        assert (await s.row("container", name)).state == ("deleted" if name in gone else "live"), name


# -- change calls ----------------------------------------------------------------------------------------------------


def changed(
    entity: str, external_id: str, base: int, *, add: tuple = (), remove: tuple = (), version: int | None = None,
) -> AccessChange:
    return AccessChange(entity, external_id, version or base + 1, base, add=add, remove=remove)


async def test_change_calls_add_and_remove_readers_of_an_item_a_container_and_a_group(s: Source) -> None:
    team = Change("group", "team", version=1, content=Content(title="team"), access=access(1, "none", "ann"))
    await s.writer.apply(s.ctx, [
        team, box("box", "cat"), doc("doc", "bob"), doc("inside", inherit="container"),
        doc("shared", grants=(Grant("group", id="team"),)),
    ])

    outcomes = await s.writer.change_access(s.ctx, [
        changed("item", "doc", 1, add=to("cat"), remove=to("bob")),
        changed("container", "box", 1, add=to("bob")),
        changed("group", "team", 1, add=to("bob"), remove=to("ann")),
    ])

    assert [(o.access, o.error) for o in outcomes] == [("applied", None)] * 3
    assert await s.who("doc") == {"cat"}
    assert await s.who("inside") == {"cat", "bob"}
    assert await s.who("shared") == {"bob"}
    late = await s.writer.change_access(s.ctx, [changed("item", "doc", 1, add=to("bob"), version=9)])
    assert [o.error.code for o in late] == ["base_version_mismatch"]
    assert await s.who("doc") == {"cat"}


async def test_a_thousand_readers_are_added_and_removed_in_one_call(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("box", "ann")])
    many = to(*(f"p{n}" for n in range(1000)))

    added = await s.writer.change_access(s.ctx, [changed("container", "box", 1, add=many)])
    removed = await s.writer.change_access(s.ctx, [changed("container", "box", 2, remove=many)])

    assert [(o.access, o.error) for o in (*added, *removed)] == [("applied", None)] * 2
    assert await s.who("box", "container") == {"ann"}
    assert (await s.row("container", "box")).grant_count == 1


@pytest.mark.parametrize("seed", range(3))
async def test_random_change_calls_leave_exactly_the_readers_of_a_model(s: Source, seed: int) -> None:
    rng = random.Random(seed)
    names = ["ann", "bob", "cat"]
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann")])
    readers, version = {"ann"}, 1
    for _ in range(15):
        add = {n for n in rng.sample(names, rng.randint(0, 2)) if n not in readers}
        remove = set(rng.sample(sorted(readers), min(len(readers), rng.randint(0, 2))))
        if not add | remove:
            continue
        [outcome] = await s.writer.change_access(
            s.ctx, [changed("item", "doc", version, add=to(*sorted(add)), remove=to(*sorted(remove)))]
        )
        assert outcome.error is None, outcome
        version += 1
        readers = (readers | add) - remove
        assert await s.who("doc") == readers


# -- what an item is, who is on it, what it links to -----------------------------------------------------------------


def detailed(external_id: str, version: int, **content: Any) -> Change:  # noqa: ANN401
    change = doc(external_id, "ann", version=version)
    return dataclasses.replace(change, content=dataclasses.replace(change.content, **content))


def only(external_id: str, version: int, **content: Any) -> Change:  # noqa: ANN401
    """An update that names these parts and nothing else: the rest stays as stored."""
    return Change("item", external_id, version=version, content=Content(**content))


ASSIGNED = ({"role": "assignee", "email": "bob@x.io", "name": "Bob"},)
BLOCKED = ({"type": "blocks", "id": "other"},)


async def details(s: Source, external_id: str) -> Any:  # noqa: ANN401
    store = s.processor.data_store_provider
    node_id = s.id("item", external_id)
    async with store.transaction() as tx:
        found = await ingest_rows_for(store.graph_provider).read_details(tx.txn, s.org, s.conn, [node_id])
    return found.get(node_id)


async def linked(s: Source, external_id: str) -> set[tuple[str, str]]:
    node = s.id("item", external_id)
    async with s.processor.data_store_provider.transaction() as tx:
        edges = await tx.get_edges_from_node(f"records/{node}", C.ENTITY_RELATIONS.value, raise_on_error=True)
        links = await tx.get_edges_from_node(f"records/{node}", C.NODE_RELATIONS.value, raise_on_error=True)
    found = {("person", e.get("edgeType")) for e in edges}
    return found | {("record", e["relationshipType"]) for e in links if e["relationshipType"] != "PARENT_CHILD"}


async def attributes_of(s: Source, external_id: str) -> dict:
    stored = (await s.record(external_id)).get("sourceAttributes")
    return json.loads(stored) if isinstance(stored, str) else stored or {}


def values_of(attributes: dict) -> set:
    return {v for v in attributes.values() if isinstance(v, str)}


async def test_type_people_links_fields_and_attributes_are_written_with_the_item(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("box"), doc("other", "ann")])
    change = detailed(
        "doc", 1, type="ticket", people=ASSIGNED, links=BLOCKED, fields={"status": "Open"},
        attributes={"values": {"region": "emea"}},
    )

    assert answers(await s.writer.apply(s.ctx, [change])) == [STORED]

    assert (await s.record("doc"))["recordType"] == "TICKET"
    assert {"emea", "Open"} <= values_of(await attributes_of(s, "doc"))
    assert {kind for kind, _ in await linked(s, "doc")} == {"person", "record"}
    assert (await details(s, "doc")).facts["fields"]["status"] == "Open"
    assert await s.who("doc") == {"ann"}, "a person on an item is not given access to it"

    before = await s.record("doc")
    assert answers(await s.writer.apply(s.ctx, [change])) == [UNCHANGED]
    assert await s.record("doc") == before

    # Left out: kept. Also on the write of something else.
    await s.writer.apply(s.ctx, [only("doc", 2, title="renamed")])
    assert (await s.record("doc"))["recordType"] == "TICKET"
    assert {"emea", "Open"} <= values_of(await attributes_of(s, "doc"))
    assert {kind for kind, _ in await linked(s, "doc")} == {"person", "record"}

    # Sent: replaced as a whole. Empty or null: cleared.
    await s.writer.apply(s.ctx, [only("doc", 3, fields={"status": "Done"}, attributes={"values": {}})])
    assert values_of(await attributes_of(s, "doc")) & {"emea", "Open", "Done"} == {"Done"}
    await s.writer.apply(s.ctx, [only("doc", 4, people=(), links=(), type=None, fields={})])
    assert (await s.record("doc"))["recordType"] == "FILE"
    assert await linked(s, "doc") == set()
    assert not values_of(await attributes_of(s, "doc")) & {"emea", "Open", "Done"}


async def test_details_are_rolled_back_with_the_rest_when_the_save_fails(
    s: Source, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await s.writer.apply(s.ctx, [box("box"), doc("other", "ann"), doc("doc", "ann")])
    before = await s.record("doc"), await linked(s, "doc"), await details(s, "doc")

    async def fails(*_args: Any) -> None:  # noqa: ANN401
        raise ValueError("cannot be saved")

    monkeypatch.setattr(GraphTransactionStore, "save_ingest_details", fails)

    [outcome] = await s.writer.apply(s.ctx, [detailed(
        "doc", 2, type="ticket", people=ASSIGNED, links=BLOCKED, attributes={"values": {"region": "emea"}},
    )])

    assert outcome.error.code == "not_processed"
    assert (await s.record("doc"), await linked(s, "doc"), await details(s, "doc")) == before


# -- what one broken line would otherwise get away with ----------------------------------------------------------------


async def test_replaced_content_releases_the_file_it_replaces(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann")])
    first = (await s.record("doc"))["storageDocumentId"]
    assert s.content.released == []

    await s.writer.apply(s.ctx, [doc("doc", "ann", version=2, text="new")])

    assert s.content.released == [first]


@pytest.mark.parametrize(
    "change",
    [
        lambda: doc("doc", "ann", version=2),
        lambda: doc("doc", "bob", version=2, container="other", inherit="container"),
        lambda: box("sub", version=2, parent="other"),
    ],
    ids=["shorter_list", "item_moved", "container_moved"],
)
async def test_what_takes_access_away_drops_the_cached_access(s: Source, change: Callable[[], Change]) -> None:
    # The item is read through its container too, so both a shorter list and a move take a reader away.
    await s.writer.apply(s.ctx, [
        box("box", "ann"), box("other"), box("sub", parent="box"), doc("doc", "ann", "bob", inherit="container"),
    ])
    s.dropped.clear()

    [outcome] = await s.writer.apply(s.ctx, [change()])

    assert outcome.error is None
    assert s.dropped == [(s.org, s.conn)]


async def test_children_are_claimed_with_the_parent_that_moves_to_another_container(
    s: Source, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await s.writer.apply(s.ctx, [box("box"), box("other"), doc("page", "ann"), doc("child", "ann", parent="page")])
    claimed: set[str] = set()
    lock = GraphTransactionStore.lock_ingest_rows

    async def noting(tx: Any, org: str, conn: str, keys: Any) -> Any:  # noqa: ANN401
        claimed.update(k.id for k in keys)
        return await lock(tx, org, conn, keys)

    monkeypatch.setattr(GraphTransactionStore, "lock_ingest_rows", noting)
    await s.writer.apply(s.ctx, [doc("page", "ann", version=2, container="other")])

    assert s.id("item", "child") in claimed


async def test_stored_inherit_link_that_is_no_longer_named_is_removed(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("box", "ann"), doc("doc", "bob", inherit="container")])
    assert await s.who("doc") == {"ann", "bob"}

    [outcome] = await s.writer.apply(s.ctx, [doc("doc", "bob", inherit="none", access_version=2)])

    assert outcome.access == "applied"
    assert await s.who("doc") == {"bob"}


async def test_update_that_does_not_name_dates_and_url_keeps_them(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("box"), detailed(
        "doc", 1, url="https://x.io/d", created_at="2026-01-02T03:04:05Z", updated_at="2026-02-02T03:04:05Z",
    )])
    before = await s.record("doc")
    kept = ("webUrl", "sourceCreatedAtTimestamp", "sourceLastModifiedTimestamp")
    assert all(before.get(name) for name in kept)

    await s.writer.apply(s.ctx, [only("doc", 2, title="renamed")])

    after = await s.record("doc")
    assert [after.get(name) for name in kept] == [before.get(name) for name in kept]


async def test_parent_not_sent_yet_is_not_readable_by_the_readers_of_the_container(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("box", "ann"), doc("child", "bob", parent="later", inherit="parent")])

    assert await s.who("later") == set()
    assert await s.who("child") == {"bob"}


async def test_outcomes_keep_the_place_of_their_entry(s: Source) -> None:
    changes = [doc("page", "ann"), box("sub", parent="box"), box("box")]

    outcomes = await s.writer.apply(s.ctx, changes)

    assert [(o.index, o.external_id) for o in outcomes] == [(0, "page"), (1, "sub"), (2, "box")]


@pytest.mark.parametrize("together", [False, True], ids=["one_by_one", "in_one_request"])
async def test_item_limit_stops_new_items(s: Source, together: bool) -> None:
    await s.writer.apply(s.ctx, [box("box")])
    await s.set_source(ingestItemLimit=2)
    docs = [doc(name, "ann") for name in ("a", "b", "c")]

    if together:
        outcomes = await s.writer.apply(s.ctx, docs)
    else:
        outcomes = [(await s.writer.apply(s.ctx, [d]))[0] for d in docs]

    assert [o.error.code if o.error else None for o in outcomes] == [None, None, "too_many_items"]
    assert await s.record("c") is None


async def test_container_cannot_be_moved_where_what_is_below_it_would_be_too_deep(s: Source) -> None:
    chain = [box("top0")] + [box(f"top{n}", parent=f"top{n - 1}") for n in range(1, 18)]
    await s.writer.apply(s.ctx, [*chain, box("sub"), box("subsub", parent="sub"), box("third", parent="subsub")])

    [outcome] = await s.writer.apply(s.ctx, [box("sub", version=2, parent="top17")])

    assert outcome.error.code == "too_deep"


@pytest.mark.parametrize("fault", ["conflict", "people_changed"])
async def test_group_that_lost_to_another_writer_is_run_again(
    s: Source, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    await s.writer.apply(s.ctx, [box("box")])
    error = writer.people.PeopleChanged() if fault == "people_changed" else ValueError("conflict")
    provider = s.processor.data_store_provider.graph_provider
    real = provider.is_write_conflict
    monkeypatch.setattr(provider, "is_write_conflict", lambda e: e is error or real(e))
    recheck, failed = writer.people.recheck, []

    async def fails_once(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if not failed:
            failed.append(True)
            raise error
        return await recheck(*args, **kwargs)

    monkeypatch.setattr(writer.people, "recheck", fails_once)

    assert answers(await s.writer.apply(s.ctx, [doc("doc", "ann")])) == [STORED]


async def test_text_replaced_after_it_was_compared_is_stored_and_written(s: Source, monkeypatch: pytest.MonkeyPatch) -> None:
    """Version 3 brings the stored text, so nothing is stored for it. Version 2, saved before version 3 has the row, replaces that text."""
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann", text="first")])
    look, between = s.writer._store_content, []

    async def another_push_follows(*args: Any) -> None:  # noqa: ANN401
        await look(*args)
        if not between:
            between.append(None)  # the other push comes through here too
            between[:] = await s.writer.apply(s.ctx, [doc("doc", "ann", version=2, text="second")])

    monkeypatch.setattr(s.writer, "_store_content", another_push_follows)

    outcomes = await s.writer.apply(s.ctx, [doc("doc", "ann", version=3, text="first")])

    # Checked here: inside, the writer would take a failed check for a fault of the entry.
    assert [(o.content, o.error) for o in between] == [("applied", None)], "the other push replaced the text"
    assert [(o.content, o.error) for o in outcomes] == [("applied", None)]
    assert s.content.stored[(await s.record("doc"))["storageDocumentId"]].data == "first"
    assert (await s.row("item", "doc")).version == 3
    assert len(s.content.released) == 2, "both replaced files are given up"


async def test_session_of_a_change_is_read_under_its_lock_and_a_newer_one_brings_back_a_swept_item(
    s: Source, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann")])
    await s.writer.delete(s.ctx, [DeleteTarget("item", "doc", 2)])
    row = await s.row("item", "doc")
    async with s.processor.data_store_provider.transaction() as tx:
        await tx.lock_ingest_rows(s.org, s.conn, [RowKey(row.id, "item", "doc")])
        await tx.save_ingest_rows(s.org, [dataclasses.replace(row, state="swept", swept_round=1, version=1)])
    rows = type(ingest_rows_for(s.processor.data_store_provider.graph_provider))
    locked: list[str] = []

    async def lock_session(_self: Any, _txn: Any, org: str, conn: str) -> Any:  # noqa: ANN401
        locked.append(conn)
        return SimpleNamespace(session_id="run-2", round=5)

    monkeypatch.setattr(rows, "lock_session", lock_session)

    [outcome] = await s.writer.apply(s.ctx, [dataclasses.replace(doc("doc", "ann"), session="run-2")])

    assert locked == [s.conn]
    assert outcome.error is None
    assert await s.who("doc") == {"ann"}


@pytest.mark.parametrize("job", ["removing_lists"])
async def test_while_a_list_is_being_removed_nothing_is_made_wider(s: Source, job: str) -> None:
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann")])
    await s.set_source(removingLists=1)

    [outcome] = await s.writer.apply(s.ctx, [doc("new", "ann")])

    assert outcome.error.code == "access_applying"
    assert await s.record("new") is None


async def test_removals_get_the_next_turn_before_writes_that_waited_longer() -> None:
    turns, order = writer.Turns(connections=1), []

    async def run(source: str, *, removal: bool) -> None:
        async with turns.take(source, removal=removal):
            order.append(source)

    async with turns.take("busy"):
        waiting = [asyncio.create_task(run("write", removal=False))]
        await asyncio.sleep(0)
        waiting.append(asyncio.create_task(run("removal", removal=True)))
        await asyncio.sleep(0)
    await asyncio.gather(*waiting)

    assert order == ["removal", "write"]


async def test_new_content_waits_while_the_change_log_is_long_and_growing() -> None:
    now, length, slept = [0.0], [200_000], []

    async def backlog() -> int:
        return length[0]

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    turns = writer.Turns(backlog=backlog, clock=lambda: now[0], sleep=sleep)
    await turns.before_content()
    now[0], length[0] = 61.0, 300_000
    await turns.before_content()

    assert slept == [2.0]


async def test_every_group_of_a_request_takes_a_turn_and_deletes_say_they_remove(
    s: Source, monkeypatch: pytest.MonkeyPatch,
) -> None:
    taken: list[bool] = []
    take = writer.Turns.take

    def noting(self: Any, source: str, **kwargs: Any) -> Any:  # noqa: ANN401
        taken.append(kwargs.get("removal", False))
        return take(self, source, **kwargs)

    monkeypatch.setattr(writer.Turns, "take", noting)
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann")])
    await s.writer.delete(s.ctx, [DeleteTarget("item", "doc", 2)])

    assert taken == [False, True]



# -- two addresses of one person ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("removed", ["bob", "bob2"])
async def test_removing_either_of_one_persons_two_addresses_removes_the_grant(s: Source, removed: str) -> None:
    s.accounts["bob2@x.io"] = s.accounts["bob@x.io"]
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann", "bob", "bob2")])
    assert await s.who("doc") == {"ann", "bob"}

    change = AccessChange("item", "doc", version=2, base_version=1, remove=to(removed))
    [outcome] = await s.writer.change_access(s.ctx, [change])

    assert (outcome.access, outcome.error) == ("applied", None)
    assert await s.who("doc") == {"ann"}


def held(s: Source, *names: str) -> None:
    for name in names:
        s.accounts[f"{name}@x.io"] = AddressAnswer(s.people["bob"][1], "life-1", on_hold=True, used_before=True)


@pytest.mark.parametrize("removed", ["bob", "bob2"])
async def test_removing_an_address_of_a_held_person_removes_the_grant_given_before_the_hold(
    s: Source, removed: str,
) -> None:
    s.accounts["bob2@x.io"] = s.accounts["bob@x.io"]
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann", "bob", "bob2")])
    held(s, "bob", "bob2")

    change = AccessChange("item", "doc", version=2, base_version=1, remove=to(removed))
    [outcome] = await s.writer.change_access(s.ctx, [change])

    assert (outcome.access, outcome.error) == ("applied", None)
    assert await s.who("doc") == {"ann"}


async def test_removing_the_address_of_a_person_held_when_it_was_sent_leaves_nothing_waiting(s: Source) -> None:
    held(s, "bob")
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann", "bob")])

    change = AccessChange("item", "doc", version=2, base_version=1, remove=to("bob"))
    [outcome] = await s.writer.change_access(s.ctx, [change])

    assert (outcome.access, outcome.error) == ("applied", None)
    assert await s.who("doc") == {"ann"}
    async with s.processor.data_store_provider.transaction() as tx:
        assert await tx.push_rows().read_waiting(tx.txn, s.org, s.conn, [s.id("item", "doc")]) == []


async def test_removing_an_address_nobody_has_touches_no_one_and_makes_no_person(s: Source) -> None:
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann", "bob")])

    change = AccessChange("item", "doc", version=2, base_version=1, remove=to("nobody"))
    [outcome] = await s.writer.change_access(s.ctx, [change])

    assert outcome.error.code == "nothing_to_remove"
    assert await s.who("doc") == {"ann", "bob"}
    async with s.processor.data_store_provider.transaction() as tx:
        assert await tx.get_person_by_email("nobody@x.io", s.org) is None


# -- what is told about removed containers, and for which organization --------------------------------------------------


@pytest.mark.parametrize("cascade", [False, True], ids=["empty", "with_what_is_in_it"])
async def test_names_of_removed_containers_are_taken_out_of_search(s: Source, cascade: bool) -> None:
    await s.writer.apply(s.ctx, [box("box"), box("sub", parent="box")])
    if cascade:
        await s.writer.apply(s.ctx, [doc("page", "ann", container="sub")])
    s.sent()
    target = DeleteTarget("container", "box" if cascade else "sub", 2, cascade=cascade)

    [outcome] = await s.writer.delete(s.ctx, [target])

    assert outcome.error is None
    named = {p["recordId"] for _, p in s.sent() if p.get("group")}
    gone = ["box", "sub"] if cascade else ["sub"]
    assert named == {s.id("container", name) for name in gone}


async def test_the_organization_is_not_set_through_the_processors_setter(s: Source) -> None:
    passed_on: list[str] = []
    kind = type(s.processor)

    class Passing(kind):
        def __setattr__(self, name: str, value: object) -> None:
            if name == "org_id":
                passed_on.append(str(value))
            super().__setattr__(name, value)

    s.processor.__class__ = Passing
    try:
        await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann")])
        s.sent()
        await s.writer.apply(s.ctx, [doc("doc", "ann", version=2, container="box", text="other")])
    finally:
        s.processor.__class__ = kind

    assert passed_on == []
    assert {p["orgId"] for _, p in s.sent()} == {s.org}


async def test_a_row_left_for_a_job_would_be_noticed(
    s: Source, monkeypatch: pytest.MonkeyPatch, saved_rows: SavedRows,  # noqa: F811
) -> None:
    """The control of ``saved_rows``: a delete that is saved as begun, for a job to finish."""
    await s.writer.apply(s.ctx, folder_tree())
    assert (saved_rows.seen > 0, saved_rows.take()) == (True, [])
    decide = rules.decide_delete

    def begun(*args: Any) -> Any:  # noqa: ANN401
        decision = decide(*args)
        return dataclasses.replace(
            decision, writes=dataclasses.replace(decision.writes, needs_job=False, remove=None))

    monkeypatch.setattr(rules, "decide_delete", begun)
    await s.writer.delete(s.ctx, [DeleteTarget("container", "top", 2, cascade=True)])
    assert saved_rows.take() == [("container", "top")]


@pytest.mark.parametrize("case", ["big_cascade", "long_list_delete", "long_list_change", "large_move"])
async def test_nothing_is_left_half_done_for_a_job_that_does_not_exist(
    s: Source, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    """There are no jobs yet, and the rules for deletes and list changes under way rely on none ever starting."""
    await s.writer.apply(s.ctx, folder_tree())
    if case == "long_list_change":
        await s.writer.apply(s.ctx, [box("aside", "ann", "bob", version=2)])
    fewer = box("aside", "ann", version=5)
    monkeypatch.setattr(*{
        "big_cascade": (writer, "MAX_CASCADE", 4),
        "long_list_delete": (rules, "MAX_INLINE_GRANTS", 0),
        "long_list_change": (rules, "MAX_INLINE_GRANTS", 1),
        "large_move": (rules, "MAX_MOVE_IN_ONE_TRANSACTION", 0),
    }[case])

    if case == "big_cascade":
        outcomes = await s.writer.delete(s.ctx, [DeleteTarget("container", "top", 9, cascade=True)])
    elif case == "long_list_delete":
        outcomes = await s.writer.delete(s.ctx, [DeleteTarget("container", "aside", 9, cascade=True)])
    elif case == "long_list_change":
        outcomes = await s.writer.apply(s.ctx, [fewer])
    else:
        moved = dataclasses.replace(box("sub", version=5), parent="aside", access=access(5, "parent"))
        outcomes = await s.writer.apply(s.ctx, [moved])

    assert [o.error and o.error.code for o in outcomes] == ["not_supported_yet"]
    # The way out of a long list is said only where a long list is why.
    assert outcomes[0].error.details.get("message") == (rules.LONG_LIST if case.startswith("long_list") else None)
    await nothing_changed(s)
    for name in ("top", "sub", "aside"):
        assert (await s.row("container", name)).list_job is None, name
    app = await s.provider.get_document(s.conn, C.APPS.value)
    assert not app.get("removingLists")
