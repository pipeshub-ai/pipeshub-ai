"""A record made again under its key starts with the access its source gives it now: one scenario for every graph store.

A store that keeps an edge without its nodes can hold access edges of a record that is gone. ``leave`` puts one there; the record then
comes back through the processor, listed for someone else, and the product's own access check says who opens it.
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

from app.config.constants.arangodb import Connectors, OriginTypes
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.core.org_context import for_org
from app.models.entities import (
    AppUserGroup,
    FileRecord,
    RecordGroup,
    RecordGroupType,
    RecordType,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.services.graph_db.push_claim import PushSet
from tests.integration.graph_db import grant_writers_support as gw
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    import pytest

R, U, P, G, RG, INHERITS = gw.R, gw.U, gw.P, "groups", "recordGroups", "inheritPermissions"
JOB = "grant-writers"
KINDS = ["person", "group", "inherited"]
SOURCES = ["left", "race"]
PATHS = ["new_records", "content_update", "push"]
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


async def only_the_listed_person_opens_it(graph: Any, drop: Callable[[list[str]], Awaitable[object]], kind: str, source: str, path: str) -> None:  # noqa: ANN401
    """``drop`` deletes records and leaves their edges where the store can keep an edge without its nodes."""
    async with world(graph) as a:
        key, (coll, edge) = a.w.replaced, a.edge(kind)
        if source == "left":
            await graph.batch_create_edges([edge], coll)
            await drop([key])
        else:      # the edge is written while the record is being deleted, and committed after it is gone
            txn = await graph.begin_transaction(read=[], write=[coll, "apps", "organizations", R, RG, "teams"])
            await graph.batch_create_edges([edge], coll, txn)
            assert (await graph.delete_records_recursive([key], a.w.conn))["success"]
            await graph.commit_transaction(txn)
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
    """The record is stored (under another external id) when its slice is read and gone at its turn: it is made again there, for its source's
    list."""
    async with world(graph) as a:
        key, (coll, edge) = a.w.replaced, a.edge("person")
        await graph.batch_create_edges([edge], coll)
        handle, dropped = a.processor._process_record, []

        async def gone_at_its_turn(record: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if record.id == key and not dropped:
                dropped.append(key)
                await drop([key])
            return await handle(record, *args, **kwargs)
        monkeypatch.setattr(a.processor, "_process_record", gone_at_its_turn)
        await a.processor.on_new_records([(a.record(f"{a.w.conn}-parent"), a.listed(a.now)), (a.record(key, external_record_id="renamed"), a.listed(a.now))])
        assert dropped == [key]
        assert await a.opens(a.now, key) == {key}
        assert await a.opens(a.before, key) == set()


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


async def two_syncs_create_them_at_once(graph: Any, monkeypatch: pytest.MonkeyPatch, hold: str) -> None:  # noqa: ANN401
    """Two syncs create the same two records in opposite order, each listing its own reader. The first is held right after its delete, or after
    all its writes and before its commit, while the second runs; in ``rolled_back`` the first then fails."""
    async with world(graph) as a:
        keys = [f"{a.w.conn}-{n}" for n in ("parent", "child")]
        held, go = asyncio.Event(), asyncio.Event()

        async def wait_here() -> None:
            if not held.is_set():
                held.set()
                await go.wait()
                if hold == "rolled_back":
                    raise RuntimeError("the first sync fails")
        if hold == "after_the_delete":
            delete = graph.delete_access_edges_of_missing_records

            async def then_wait(*args: Any, **kwargs: Any) -> int:  # noqa: ANN401
                gone = await delete(*args, **kwargs)
                await wait_here()
                return gone
            monkeypatch.setattr(graph, "delete_access_edges_of_missing_records", then_wait)
        else:
            write, written = a.processor._handle_record_permissions, []

            async def then_wait(record: Any, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
                await write(record, *args, **kwargs)
                written.append(record.id)
                if len(written) == len(keys):
                    await wait_here()
            monkeypatch.setattr(a.processor, "_handle_record_permissions", then_wait)
        first = asyncio.create_task(a.processor.on_new_records([(a.record(k), a.listed(a.before)) for k in keys]))
        await asyncio.wait_for(held.wait(), 30)
        second = asyncio.create_task(_processor(graph, a.w.org).on_new_records([(a.record(k), a.listed(a.now)) for k in reversed(keys)]))
        await asyncio.wait({second}, timeout=1)
        go.set()
        ended = await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), 90)
        assert [type(e).__name__ for e in ended] == ["RuntimeError" if hold == "rolled_back" else "list", "list"], ended
        assert await a.opens(a.now, *keys) == set(keys)
        assert await a.opens(a.before, *keys) == (set() if hold == "rolled_back" else set(keys))
