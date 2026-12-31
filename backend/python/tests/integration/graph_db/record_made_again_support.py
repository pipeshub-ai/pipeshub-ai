"""A record made again under its key starts with the access its source gives it now: one scenario for every graph store.

The record is deleted and comes back through the processor, listed for someone else; the product's own access check says who opens it.
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import Connectors, OriginTypes
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import (
    GraphDataStore,
    GraphTransactionStore,
)
from app.core.org_context import for_org
from app.models.entities import (
    AppUserGroup,
    FileRecord,
    RecordGroup,
    RecordGroupType,
    RecordType,
    WebpageRecord,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.services.graph_db.push_claim import PushSet
from tests.integration.graph_db import grant_writers_support as gw
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

R, U, P, G, RG, INHERITS = gw.R, gw.U, gw.P, "groups", "recordGroups", "inheritPermissions"
JOB = "grant-writers"
KINDS = ["person", "group", "inherited"]
SOURCES = ["left", "race"]
PATHS = ["new_records", "content_update", "push"]
FAILS = ["slice", "at_its_turn", "content_update"]
BACKS = ["other_readers", "another_group", "another_type", "child_stopped_inheriting"]
HOLDS = ["after_the_delete", "after_the_writes", "rolled_back"]
logger = logging.getLogger("made-again-it")


@dataclass
class Again:
    graph: Any
    w: gw.World
    processor: DataSourceEntitiesProcessor

    @property
    def before(self) -> str:
        return self.w.users[0]

    @property
    def now(self) -> str:
        return self.w.users[1]

    @property
    def group(self) -> str:
        return f"gw-group-{self.w.conn}"

    @property
    def record_group(self) -> str:
        return f"gw-rg-{self.w.conn}"

    def record(self, key: str, **over: Any) -> FileRecord:  # noqa: ANN401
        return FileRecord(**{
            "id": key, "org_id": self.w.org, "record_name": "r", "record_type": RecordType.FILE, "external_record_id": f"e-{key}", "version": 0,
            "origin": OriginTypes.CONNECTOR, "connector_name": Connectors.GOOGLE_DRIVE, "connector_id": self.w.conn, "is_file": True,
            "extension": "txt", "mime_type": "text/plain", "inherit_permissions": False, "external_record_group_id": self.record_group,
            "record_group_type": RecordGroupType.DRIVE, **over})

    def listed(self, *users: str) -> list[Permission]:
        return [Permission(email=f"{u}@example.com", type=PermissionType.READ, entity_type=EntityType.USER) for u in users]

    async def opens(self, user: str, *keys: str) -> set[str]:
        return set((await self.graph.check_access(user, self.w.org, node_ids=list(keys))).node_ids) & set(keys)

    def edge(self, kind: str) -> tuple[str, dict]:
        """The access edge ``before`` reads the replaced record by."""
        ends = {"person": (U, self.before, R, self.w.replaced), "group": (G, self.group, R, self.w.replaced),
                "inherited": (R, self.w.replaced, RG, self.record_group)}[kind]
        return INHERITS if kind == "inherited" else P, _edge(*ends, **({} if kind == "inherited" else {"type": kind.replace("person", "user").upper()}))


def _edge(from_coll: str, from_id: str, to_coll: str, to_id: str, **props: str) -> dict:
    return {"from_id": from_id, "from_collection": from_coll, "to_id": to_id, "to_collection": to_coll,
            **({"role": "READER"} if props else {}), "createdAtTimestamp": 1, "updatedAtTimestamp": 1, **props}


def _processor(graph: Any, org: str) -> DataSourceEntitiesProcessor:  # noqa: ANN401
    processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, graph), InMemoryConfigService())
    processor.org_id = org
    processor.messaging_producer = MagicMock(send_message=AsyncMock(return_value=True), send_messages=AsyncMock(return_value=[]))
    return processor


@asynccontextmanager
async def world(graph: Any) -> AsyncIterator[Again]:  # noqa: ANN401
    w = await gw.seed(graph, 1, 1)
    a = Again(graph, w, _processor(graph, w.org))
    extra = [f"{w.conn}-{n}" for n in ("parent", "child")]
    try:
        with for_org(w.org, job=JOB):
            await graph.batch_upsert_user_groups([AppUserGroup(id=a.group, org_id=w.org, app_name=Connectors.GOOGLE_DRIVE, connector_id=w.conn,
                                                               source_user_group_id=a.group, name="g")])
            await graph.batch_upsert_record_groups([RecordGroup(id=a.record_group, org_id=w.org, name="rg", external_group_id=a.record_group,
                                                                connector_name=Connectors.GOOGLE_DRIVE, connector_id=w.conn, group_type=RecordGroupType.DRIVE)])
            await graph.batch_create_edges([_edge(U, a.before, G, a.group, type="USER"), _edge(U, a.before, RG, a.record_group, type="USER")], P)
            yield a
    finally:
        with for_org(w.org, job=JOB):
            stubs = [r.id for x in extra if (r := await graph.get_record_by_external_id(w.conn, f"e-{x}"))]
            await graph.delete_nodes_and_edges([*{*extra, *stubs}], R)
            await graph.delete_nodes_and_edges([w.shared, w.replaced], R)
            await graph.delete_nodes_and_edges([a.group], G)
            await graph.delete_nodes_and_edges([a.record_group], RG)
        await gw.remove(graph, w)


@asynccontextmanager
async def transactions(graph: Any, cols: list[str], count: int) -> AsyncIterator[list[str]]:  # noqa: ANN401
    """Transactions of a case. Those it has not taken off the list by ending them are undone, so ``world`` never cleans up against their locks."""
    still_open: list[str] = []
    try:
        for _ in range(count):
            txn = await graph.begin_transaction(read=cols, write=cols)
            still_open.append(txn)
        yield still_open
    finally:
        await asyncio.gather(*(graph.rollback_transaction(txn) for txn in still_open), return_exceptions=True)


async def only_the_listed_person_opens_it(graph: Any, drop: Callable[[list[str]], Awaitable[object]], kind: str, source: str, path: str) -> None:  # noqa: ANN401
    """``drop`` deletes records and leaves their edges where the store can keep an edge without its nodes."""
    async with world(graph) as a:
        key, (coll, edge) = a.w.replaced, a.edge(kind)
        if source == "left":
            await graph.batch_create_edges([edge], coll)
            await drop([key])
        else:      # the edge is written while the record is being deleted, and committed after it is gone
            async with transactions(graph, [coll, "apps", "organizations", R, RG, "teams"], 1) as still_open:
                await graph.batch_create_edges([edge], coll, still_open[0])
                assert (await graph.delete_records_recursive([key], a.w.conn))["success"]
                await graph.commit_transaction(still_open[0])
                still_open.clear()
        assert await graph.get_document(key, R) is None
        if path == "new_records":
            await a.processor.on_new_records([(a.record(key), a.listed(a.now))])
            assert await a.opens(a.now, key) == {key}
        elif path == "push":
            await graph.update_node(a.w.conn, gw.A, {"type": "KB"})
            await graph.delete_edges_to(a.w.conn, gw.A, P)      # a member of the collection opens what is pushed into it
            pushed = a.record(key, origin=OriginTypes.UPLOAD, connector_name=Connectors.KNOWLEDGE_BASE, external_revision_id="r1",
                              external_record_group_id=a.w.conn, record_group_type=None, push_origin=True)
            await a.processor.on_pushed_record(pushed, expected=None, new=PushSet(pushed.external_record_id, 0), content_changed=True)
        else:
            await a.processor.on_record_content_update(a.record(key))
        assert await graph.get_document(key, R) is not None
        assert await a.opens(a.before, key) == set()


async def deleted_after_the_slice_was_read(graph: Any, drop: Callable[[list[str]], Awaitable[object]], monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401
    """The record is stored (under another external id) when the save looks its slice up and gone before the save locks it: it is made again,
    for its source's list. Once it is locked, a delete on a store that locks rows waits for the save (``a_delete_at_its_turn_waits``)."""
    async with world(graph) as a:
        key, (coll, edge) = a.w.replaced, a.edge("person")
        await graph.batch_create_edges([edge], coll)
        lock, dropped = GraphTransactionStore._lock_rows, []

        async def gone_before_the_lock(store: GraphTransactionStore, orgs: dict[str, str]) -> None:
            if key in orgs and not dropped:
                dropped.append(key)
                await drop([key])
            await lock(store, orgs)
        monkeypatch.setattr(GraphTransactionStore, "_lock_rows", gone_before_the_lock)
        await a.processor.on_new_records([(a.record(f"{a.w.conn}-parent"), a.listed(a.now)), (a.record(key, external_record_id="renamed"), a.listed(a.now))])
        assert dropped == [key]
        assert await a.opens(a.now, key) == {key}
        assert await a.opens(a.before, key) == set()


async def a_delete_at_its_turn_waits(graph: Any, drop: Callable[[list[str]], Awaitable[object]], monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401
    """On a store that locks what a save has read until it commits: a delete made at the record's turn finishes after the commit, and the next
    save of that id opens the record to its source's list only."""
    async with world(graph) as a:
        key, (coll, edge) = a.w.replaced, a.edge("person")
        await graph.batch_create_edges([edge], coll)
        handle, deletes = a.processor._process_record, []

        async def deleted_at_its_turn(record: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if record.id == key and not deletes:
                deletes.append(asyncio.create_task(drop([key])))
                finished, _ = await asyncio.wait(deletes, timeout=1)
                assert not finished, "the delete did not wait for the save"
            return await handle(record, *args, **kwargs)
        monkeypatch.setattr(a.processor, "_process_record", deleted_at_its_turn)
        await a.processor.on_new_records([(a.record(f"{a.w.conn}-parent"), a.listed(a.now)), (a.record(key, external_record_id="renamed"), a.listed(a.now))])
        await asyncio.wait_for(deletes[0], 30)
        assert await graph.get_document(key, R) is None
        await a.processor.on_new_records([(a.record(key, external_record_id="renamed"), a.listed(a.now))])
        assert await a.opens(a.now, key) == {key}
        assert await a.opens(a.before, key) == set()


async def a_failed_clear_writes_nothing(graph: Any, drop: Callable[[list[str]], Awaitable[object]], monkeypatch: pytest.MonkeyPatch, path: str) -> None:  # noqa: ANN401
    """The clean start fails: the caller is told, and no record of the unit of work is stored, so none opens by an old edge."""
    async with world(graph) as a:
        key, first, (coll, edge) = a.w.replaced, f"{a.w.conn}-parent", a.edge("person")
        await graph.batch_create_edges([edge], coll)
        await drop([key])
        clear, handle, asked = graph.delete_access_edges_of_missing_records, a.processor._process_record, []

        async def fails(keys: list[str], **kwargs: Any) -> int:  # noqa: ANN401
            asked.append(list(keys))
            if key in keys and not (path == "at_its_turn" and len(asked) == 1):
                raise RuntimeError("the clean start fails")
            return await clear(keys, **kwargs)
        monkeypatch.setattr(graph, "delete_access_edges_of_missing_records", fails)

        async def owed_at_its_turn(record: Any, permissions: Any, tx_store: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if record.id == key and path == "at_its_turn":      # as for a record deleted after the slice was read: the first one is written by then
                tx_store.cleared_keys.discard(key)
            return await handle(record, permissions, tx_store, *args, **kwargs)
        monkeypatch.setattr(a.processor, "_process_record", owed_at_its_turn)
        with pytest.raises(RuntimeError, match="the clean start fails"):
            if path == "content_update":
                await a.processor.on_record_content_update(a.record(key))
            else:
                await a.processor.on_new_records([(a.record(first), a.listed(a.now)), (a.record(key, external_record_id="renamed"), a.listed(a.now))])
        assert [key in keys for keys in asked] == ([True, True] if path == "at_its_turn" else [True])
        stored = [k for k in (first, key) if await graph.get_document(k, R)]
        assert stored == [], stored
        assert await a.opens(a.before, first, key) == set()


async def rightful_access_stays(graph: Any) -> None:  # noqa: ANN401
    async with world(graph) as a:
        parent, child = (f"{a.w.conn}-{n}" for n in ("parent", "child"))
        # one slice names a record twice, each time with one more reader
        await a.processor.on_new_records([(a.record(parent, external_record_id="twice"), a.listed(a.before)),
                                          (a.record(parent, external_record_id="twice", adds_permissions=True), a.listed(a.now))])
        assert (await a.opens(a.before, parent), await a.opens(a.now, parent)) == ({parent}, {parent})
        # stored by someone else since it was read as missing: every edge stays
        assert await graph.delete_access_edges_of_missing_records([parent, a.w.shared]) == 0
        assert (await a.opens(a.before, parent), await a.opens(a.now, parent)) == ({parent}, {parent})
        # in the trash it is still stored
        await graph.update_node(parent, R, {"isDeleted": True})
        assert await graph.delete_access_edges_of_missing_records([parent]) == 0
        await graph.update_node(parent, R, {"isDeleted": False})
        assert (await a.opens(a.before, parent), await a.opens(a.now, parent)) == ({parent}, {parent})
        # a child read before its parent hangs under a stand-in, which the parent then replaces: the child still inherits
        await graph.delete_nodes_and_edges([parent], R)
        await a.processor.on_new_records([(a.record(child, inherit_permissions=True, parent_external_record_id=f"e-{parent}",
                                                    parent_record_type=RecordType.FILE), [])])
        await a.processor.on_new_records([(a.record(parent), a.listed(a.now))])
        assert await a.opens(a.now, child) == {child}


def _child(a: Again, key: str, over: str) -> FileRecord:
    return a.record(key, inherit_permissions=True, parent_external_record_id=f"e-{over}", parent_record_type=RecordType.FILE)


async def a_parent_made_again_lends_nothing_yet(graph: Any, drop: Callable[[list[str]], Awaitable[object]], back: str) -> None:  # noqa: ANN401
    """Only the parent comes back: with other readers, in another group, as another type, or after its child stopped inheriting while it was
    gone. What inherited from it, directly or further down, opens for nobody new, and opens again once it is written with its source's inheritance."""
    async with world(graph) as a:
        parent, child, below = f"{a.w.conn}-parent", f"{a.w.conn}-child", a.w.replaced
        await drop([below])
        await a.processor.on_new_records([(a.record(parent), a.listed(a.before)), (_child(a, child, parent), []), (_child(a, below, child), [])])
        assert await a.opens(a.before, parent, child, below) == {parent, child, below}
        other, own = f"{a.record_group}-2", a.w.users[2]
        await graph.batch_upsert_record_groups([RecordGroup(id=other, org_id=a.w.org, name="rg2", external_group_id=other, connector_name=Connectors.GOOGLE_DRIVE,
                                                            connector_id=a.w.conn, group_type=RecordGroupType.DRIVE)])
        try:
            await drop([parent])
            if back == "child_stopped_inheriting":
                await a.processor.on_updated_record_permissions(_child(a, child, parent).model_copy(update={"inherit_permissions": False}), a.listed(own))
            again = a.record(parent, **({"external_record_group_id": other} if back == "another_group" else {}))
            if back == "another_type":
                shared = {f: getattr(again, f) for f in ("id", "org_id", "record_name", "external_record_id", "version", "origin", "connector_name", "connector_id",
                                                         "mime_type", "inherit_permissions", "external_record_group_id", "record_group_type")}
                again = WebpageRecord(**shared, record_type=RecordType.WEBPAGE)
            await a.processor.on_new_records([(again, a.listed(a.now))])
            assert await a.opens(a.now, parent, child, below) == {parent}
            assert await a.opens(a.before, parent, child, below) == set()
            if back == "child_stopped_inheriting":
                assert await a.opens(own, parent, child, below) == {child, below}
            elif back != "another_group":
                await a.processor.on_new_records([(_child(a, child, parent), [])])
                assert await a.opens(a.now, parent, child, below) == {parent, child, below}
                assert await a.opens(a.before, parent, child, below) == set()
        finally:
            await graph.delete_nodes_and_edges([other], RG)


async def both_made_again(graph: Any, drop: Callable[[list[str]], Awaitable[object]], first: str) -> None:  # noqa: ANN401
    """The child was deleted too and no longer inherits: the link of its earlier life opens it for nobody, whichever comes back first."""
    async with world(graph) as a:
        parent, child = (f"{a.w.conn}-{n}" for n in ("parent", "child"))
        await a.processor.on_new_records([(a.record(parent), a.listed(a.before)), (_child(a, child, parent), [])])
        assert await a.opens(a.before, parent, child) == {parent, child}
        await drop([parent, child])
        back = [(a.record(parent), a.listed(a.now)), (a.record(child), [])]
        for each in back if first == "parent" else reversed(back):
            await a.processor.on_new_records([each])
        assert await graph.get_document(child, R) is not None
        assert await a.opens(a.now, parent, child) == {parent}
        assert await a.opens(a.before, parent, child) == set()


async def a_grant_written_meanwhile_stays(graph: Any, drop: Callable[[list[str]], Awaitable[object]], waits: tuple[Callable[[str], Awaitable[int]], Callable[[int], Awaitable[bool]]] | None) -> None:  # noqa: ANN401
    """Another writer makes the record and writes its grant over the old one while a transaction that began before clears the key. With
    ``waits`` (a transaction's session, and whether that session waits for a lock) the other writer commits once the clear waits for it, else
    before the clear."""
    async with world(graph) as a:
        key, (coll, edge) = a.w.replaced, a.edge("person")
        await graph.batch_create_edges([edge], coll)
        await drop([key])
        cols = [coll, INHERITS, "belongsTo", R, "files", "isOfType", "apps", "organizations"]
        async with transactions(graph, cols, 2) as still_open:
            clears, other = still_open
            assert await graph.get_document(key, R, clears) is None
            session = None if waits is None else await waits[0](clears)
            await graph.batch_upsert_records([a.record(key)], other)
            await graph.batch_create_edges([edge], coll, other)
            if waits is None:
                await graph.commit_transaction(other)
                still_open.remove(other)
            clear = asyncio.create_task(graph.delete_access_edges_of_missing_records([key], transaction=clears))
            try:
                if waits is not None:
                    async with asyncio.timeout(30):
                        while not clear.done() and not await waits[1](session):      # noqa: ASYNC110 -- only the database knows when it waits
                            await asyncio.sleep(0.02)
                    assert not clear.done()
                    await graph.commit_transaction(other)
                    still_open.remove(other)
                [ended] = await asyncio.wait_for(asyncio.gather(clear, return_exceptions=True), 30)
            finally:
                clear.cancel()
                await asyncio.gather(clear, return_exceptions=True)
            if isinstance(ended, Exception):
                assert graph.is_write_conflict(ended), ended
            else:
                await graph.commit_transaction(clears)
                still_open.remove(clears)
        assert await a.opens(a.before, key) == {key}


async def two_syncs_create_them_at_once(graph: Any, monkeypatch: pytest.MonkeyPatch, hold: str) -> None:  # noqa: ANN401
    """Two syncs create the same two records in opposite order, each listing its own reader. The first is held right after its clean start, or
    after all its writes and before its commit, until the second is at its own clean start; in ``rolled_back`` the first then fails."""
    async with world(graph) as a:
        keys = [f"{a.w.conn}-{n}" for n in ("parent", "child")]
        held, second_there, go = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def wait_here() -> None:
            if not held.is_set():
                held.set()
                await go.wait()
                if hold == "rolled_back":
                    raise RuntimeError("the first sync fails")
        clear, write, written = graph.delete_access_edges_of_missing_records, a.processor._handle_record_permissions, []

        async def clears(*args: Any, **kwargs: Any) -> int:  # noqa: ANN401
            if held.is_set():
                second_there.set()
            gone = await clear(*args, **kwargs)
            if hold == "after_the_delete":
                await wait_here()
            return gone

        async def writes(record: Any, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
            await write(record, *args, **kwargs)
            written.append(record.id)
            if len(written) == len(keys):
                await wait_here()
        monkeypatch.setattr(graph, "delete_access_edges_of_missing_records", clears)
        monkeypatch.setattr(a.processor, "_handle_record_permissions", writes)
        syncs = [asyncio.create_task(a.processor.on_new_records([(a.record(k), a.listed(a.before)) for k in keys]))]
        try:
            await asyncio.wait_for(held.wait(), 30)
            syncs.append(asyncio.create_task(_processor(graph, a.w.org).on_new_records([(a.record(k), a.listed(a.now)) for k in reversed(keys)])))
            await asyncio.wait_for(second_there.wait(), 30)
            go.set()
            ended = await asyncio.wait_for(asyncio.gather(*syncs, return_exceptions=True), 90)
        finally:      # neither sync outlives the world it writes in
            go.set()
            for sync in syncs:
                sync.cancel()
            await asyncio.gather(*syncs, return_exceptions=True)
        assert [type(e).__name__ for e in ended] == ["RuntimeError" if hold == "rolled_back" else "list", "list"], ended
        assert await a.opens(a.now, *keys) == set(keys)
        assert await a.opens(a.before, *keys) == (set() if hold == "rolled_back" else set(keys))
