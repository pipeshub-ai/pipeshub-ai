"""A requested re-index of a Confluence page still stored as text/html converts it to blocks and writes nothing else of
it, so what a sync wrote while the re-index asked Confluence stays. The other saves a
re-index can reach are refused once a sync has run. The re-index goes through ``EventService`` and the sync through
``run_sync_task``; Confluence is stubbed, and the connector,
the processor and the store are real. Run by ``test_reindex_after_sync_real_backends.py`` (Neo4j,
ArangoDB) and ``postgres/test_reindex_after_sync_pg.py``."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import os
import sys
import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    MimeTypes,
    OriginTypes,
)
from app.connectors.core.base.data_processor import (
    data_source_entities_processor as processor_module,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
    ReindexSuperseded,
    unless_synced_since,
)
from app.connectors.core.base.data_store.graph_data_store import (
    GraphDataStore,
    GraphTransactionStore,
)
from app.connectors.core.sync.sync_runner import run_sync_task
from app.connectors.core.sync.task_manager import reindex_task_manager
from app.connectors.core.sync_routing import save_synced_records, synced
from app.connectors.services.event_service import EventService
from app.connectors.sources.atlassian.confluence_cloud.connector import (
    ConfluenceConnector,
)
from app.core.db import DbConfig, KernelDB
from app.core.org_context import MissingOrgContext, OrgMismatch, for_org
from app.edition_services import PostgresGraphProvider
from app.models.entities import (
    AccessRule,
    CommentRecord,
    RecordGroup,
    RecordGroupType,
    RecordType,
    WebpageRecord,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.services.graph_db.attr_rev import STORE_SET_FIELDS
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration.real_graph import connect_arango, connect_neo4j
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

logger = logging.getLogger("legacy-page-reindex-it")
RECORDS = CollectionNames.RECORDS.value
SPACE = "space"
PEOPLE = ("alice", "erin")


class World:
    """One organization with a Confluence connector, two users and a space both can read."""

    def __init__(self, graph: Any) -> None:  # noqa: ANN401 - IGraphDBProvider
        run = uuid.uuid4().hex[:10]
        self.graph, self.run = graph, run
        self.org_id, self.connector_id = uuid.uuid4().hex[:24], f"conf-{run}"
        self.users = {name: f"{name}-{run}" for name in PEOPLE}
        store = GraphDataStore(logger, graph)
        self.store, self.config = store, InMemoryConfigService()
        config = self.config
        self.processor = DataSourceEntitiesProcessor(logger, store, config)
        self.processor.org_id = self.org_id
        self.processor.messaging_producer = AsyncMock()
        self.processor.messaging_producer.send_messages.side_effect = lambda _topic, messages, **_: [True] * len(messages)
        self.connector = self.new_connector()
        #: Runs once, while the re-index asks Confluence about a page: what happens in the meantime.
        self.while_asked: Callable[[], Awaitable[None]] | None = None

        async def get_page(page_id: str, body_format: str, status: list[str]) -> MagicMock:
            meanwhile, self.while_asked = self.while_asked, None
            if meanwhile:
                await meanwhile()
            return MagicMock(status=200, json=MagicMock(return_value={"id": page_id, "version": {"number": 7}}))

        self.connector._get_fresh_datasource = AsyncMock(return_value=MagicMock(get_page_content_v2=get_page))

    def new_connector(self) -> ConfluenceConnector:
        made = ConfluenceConnector(
            logger, self.processor, self.store, self.config, self.connector_id, "team", "admin")
        made.external_client = made.data_source = MagicMock()
        return made

    async def make(self) -> None:
        now = get_epoch_timestamp_in_ms()
        stamps = {"createdAtTimestamp": now, "updatedAtTimestamp": now}
        assert await self.graph.batch_upsert_nodes(
            [{"id": self.org_id, "name": "Acme", "accountType": "enterprise", "isActive": True, **stamps}],
            collection=CollectionNames.ORGS.value)
        assert await self.graph.batch_upsert_nodes(
            [{"id": self.connector_id, "orgId": self.org_id, "name": "Confluence", "type": Connectors.CONFLUENCE.value,
              "appGroup": "Atlassian", "scope": "team", "isActive": True, **stamps}], collection=CollectionNames.APPS.value)
        for name, key in self.users.items():
            assert await self.graph.batch_upsert_nodes(
                [{"id": key, "userId": key, "orgId": self.org_id, "email": f"{key}@example.com", "fullName": name,
                  "isActive": True, **stamps}], collection=CollectionNames.USERS.value)
            assert await self.graph.batch_create_edges(
                [{"from_id": key, "from_collection": CollectionNames.USERS.value, "to_id": self.org_id,
                  "to_collection": CollectionNames.ORGS.value, "entityType": "ORGANIZATION", **stamps}],
                collection=CollectionNames.BELONGS_TO.value)
            assert await self.graph.batch_create_edges(
                [{"from_id": key, "from_collection": CollectionNames.USERS.value, "to_id": self.connector_id,
                  "to_collection": CollectionNames.APPS.value, "syncState": "NOT_STARTED", "lastSyncUpdate": now,
                  **stamps}], collection=CollectionNames.USER_APP_RELATION.value)
        space = RecordGroup(
            org_id=self.org_id, name="Space", external_group_id=SPACE, group_type=RecordGroupType.CONFLUENCE_SPACES,
            connector_name=Connectors.CONFLUENCE, connector_id=self.connector_id)
        await self.processor.on_new_record_groups([(space, [self.grant(n) for n in PEOPLE])])

    async def remove(self) -> None:
        with contextlib.suppress(Exception):
            await self.graph.delete_connector_instance(self.connector_id, self.org_id)
        for collection, keys in ((CollectionNames.USERS.value, list(self.users.values())),
                                 (CollectionNames.ORGS.value, [self.org_id])):
            with contextlib.suppress(Exception):
                await self.graph.delete_nodes(keys, collection)

    def grant(self, name: str) -> Permission:
        return Permission(email=f"{self.users[name]}@example.com", entity_type=EntityType.USER, type=PermissionType.READ)

    def page(self, page_id: str = "101", **over: Any) -> WebpageRecord:  # noqa: ANN401
        """As a sync builds it: a new object each time."""
        fields: dict[str, Any] = {
            "record_name": f"Page {page_id}", "access_rule": AccessRule.STRICT, "mime_type": MimeTypes.HTML.value} | over
        return WebpageRecord(
            org_id=self.org_id, record_type=RecordType.CONFLUENCE_PAGE, external_record_id=page_id,
            external_revision_id="7", version=0, origin=OriginTypes.CONNECTOR, connector_name=Connectors.CONFLUENCE,
            connector_id=self.connector_id, external_record_group_id=SPACE,
            record_group_type=RecordGroupType.CONFLUENCE_SPACES,
            inherit_permissions=True, rewrite_permissions=True, **fields)

    async def add_page(self, page_id: str = "101") -> str:
        """A page as older versions stored it (text/html), with one comment record under it."""
        page = self.page(page_id)
        await self.processor.on_new_records([(page, [])])
        comment = CommentRecord(
            org_id=self.org_id, record_name="A comment", record_type=RecordType.COMMENT,
            external_record_id=f"c-{page_id}", parent_external_record_id=page_id, parent_record_type=RecordType.WEBPAGE,
            external_revision_id="1", version=0, origin=OriginTypes.CONNECTOR, connector_name=Connectors.CONFLUENCE,
            connector_id=self.connector_id, external_record_group_id=SPACE,
            record_group_type=RecordGroupType.CONFLUENCE_SPACES, mime_type=MimeTypes.HTML.value,
            author_source_id="author", inherit_permissions=True)
        await self.processor.on_new_records([(comment, [])])
        self.processor.messaging_producer.send_messages.reset_mock()
        return page.id

    async def save_as_a_sync_does(self, page_id: str, *, restricted_to: tuple[str, ...] = ()) -> None:
        """A sync's save of the page as it builds it now (blocks): restricted to these people, or open."""
        existing = await self.processor.get_record_by_external_id(self.connector_id, page_id)
        record = self.page(
            page_id, id=existing.id, mime_type=MimeTypes.BLOCKS.value,
            access_rule=AccessRule.RESTRICTED if restricted_to else AccessRule.STRICT)
        await save_synced_records(
            self.processor, [synced(record, [self.grant(n) for n in restricted_to], existing)])

    async def sync(
        self, work: Callable[[ConfluenceConnector], Awaitable[None]], *, still_running: asyncio.Event | None = None,
    ) -> asyncio.Task:
        """One sync through its real start and end (``run_sync_task``), in a context of its own, doing ``work``. Returns
        once ``work`` is done; with ``still_running`` the sync ends only when that is set."""
        connector, done = self.new_connector(), asyncio.Event()

        async def run_sync() -> None:
            await work(connector)
            done.set()
            if still_running:
                await still_running.wait()

        async def run() -> None:
            with for_org(self.org_id, job="legacy-page-reindex-it"):
                await run_sync_task(connector, self.connector_id, self.graph, logger)

        connector.run_sync = run_sync
        task = asyncio.create_task(run(), context=contextvars.Context())
        finished = asyncio.ensure_future(done.wait())
        await asyncio.wait({task, finished}, return_when=asyncio.FIRST_COMPLETED, timeout=60)
        finished.cancel()
        assert done.is_set(), task.exception() if task.done() else "the sync did not reach its work"
        if not still_running:
            await task
        return task

    async def reindex(self) -> None:
        """A requested re-index of the connector's records, as the event consumer runs it."""
        service = EventService(logger, SimpleNamespace(connectors_map={self.connector_id: self.connector}), self.graph)
        assert await service._handle_reindex("confluence", {
            "connectorId": self.connector_id, "orgId": self.org_id,
            "statusFilters": ["QUEUED", "NOT_STARTED", "COMPLETED", "FAILED", "AUTO_INDEX_OFF"]})
        for key, task in list(reindex_task_manager._tasks.items()):
            if self.connector_id in key:
                await asyncio.wait_for(asyncio.shield(task), 120)

    async def read(self, *record_ids: str) -> list:
        found = await self.processor.get_typed_records_by_ids(list(record_ids), raise_on_error=True)
        return [found[record_id] for record_id in record_ids]

    async def stored(self, record_id: str) -> dict | None:
        return await self.graph.get_document(record_id, RECORDS)

    async def readers(self, record_id: str) -> list[str]:
        return sorted([
            name for name, key in self.users.items()
            if record_id in (await self.graph.check_access(key, self.org_id, node_ids=[record_id])).node_ids])

    async def has_comment(self, page_id: str = "101") -> bool:
        return bool(await self.processor.get_records_by_parent(self.connector_id, page_id))   # live ones only

    def announced(self, record_id: str) -> list[str]:
        """The mime types of the re-index events published for the record."""
        return [
            message["payload"]["mimeType"]
            for call in self.processor.messaging_producer.send_messages.await_args_list
            for _key, message in call.args[1]
            if message["eventType"] == "reindexRecord" and message["payload"]["recordId"] == record_id]


@contextlib.asynccontextmanager
async def world(graph: Any) -> AsyncIterator[World]:  # noqa: ANN401
    made = World(graph)
    with for_org(made.org_id, job="legacy-page-reindex-it"):
        try:
            await made.make()
            yield made
        finally:
            await made.remove()


async def _a_sync_runs_while_the_page_is_asked_about(
    graph: Any, *, stored: tuple[str, ...], synced_to: tuple[str, ...], still_running: bool,  # noqa: ANN401
) -> None:
    """The page is stored restricted to ``stored`` (open when empty); while the re-index asks Confluence about it, a sync
    saves it restricted to ``synced_to``. What the sync saved stays."""
    async with world(graph) as w:
        rid = await w.add_page()
        if stored:
            await w.save_as_a_sync_does("101", restricted_to=stored)
            assert await w.graph.update_node(rid, RECORDS, {"mimeType": MimeTypes.HTML.value})
        hold, running = asyncio.Event(), []

        async def sync_meanwhile() -> None:
            async def work(_connector: ConfluenceConnector) -> None:
                await w.save_as_a_sync_does("101", restricted_to=synced_to)
            running.append(await w.sync(work, still_running=hold if still_running else None))

        w.while_asked = sync_meanwhile
        try:
            await w.reindex()
        finally:
            hold.set()
            for task in running:
                await task

        want = sorted(synced_to) or sorted(PEOPLE)
        now = await w.stored(rid)
        readers = await w.readers(rid)
        assert readers == want, f"readers {readers}, the sync saved {want} (rule {now.get('accessRule')})"
        assert now["accessRule"] == (AccessRule.RESTRICTED if synced_to else AccessRule.STRICT).value
        assert now["mimeType"] == MimeTypes.BLOCKS.value
        assert set(w.announced(rid)) <= {MimeTypes.BLOCKS.value}


async def what_a_sync_saved_stays(graph: Any) -> None:  # noqa: ANN401
    await _a_sync_runs_while_the_page_is_asked_about(graph, stored=(), synced_to=("alice",), still_running=False)


async def what_a_sync_still_running_saved_stays(graph: Any) -> None:  # noqa: ANN401
    await _a_sync_runs_while_the_page_is_asked_about(graph, stored=(), synced_to=("alice",), still_running=True)


async def what_a_sync_saved_over_an_earlier_save_stays(graph: Any) -> None:  # noqa: ANN401
    await _a_sync_runs_while_the_page_is_asked_about(graph, stored=("alice",), synced_to=(), still_running=False)


async def _the_page_is_converted_during_a_sync(graph: Any, *, already_running: bool) -> None:  # noqa: ANN401
    """Control: a sync that does not save this page runs beside the re-index. The page is stored as blocks and announced
    once as blocks. Its comment record's delete is refused like any delete then, so the next re-index drops it."""
    async with world(graph) as w:
        rid = await w.add_page()
        hold, running = asyncio.Event(), []

        async def sync_meanwhile() -> None:
            async def work(_connector: ConfluenceConnector) -> None:
                return None
            running.append(await w.sync(work, still_running=hold))

        if already_running:
            await sync_meanwhile()
        else:
            w.while_asked = sync_meanwhile
        try:
            await w.reindex()
        finally:
            hold.set()
            for task in running:
                await task

        assert (await w.stored(rid))["mimeType"] == MimeTypes.BLOCKS.value
        assert w.announced(rid) == [MimeTypes.BLOCKS.value]
        assert await w.has_comment(), "a delete went through while a sync ran"

        await w.reindex()

        assert not await w.has_comment()


async def control_a_page_the_sync_did_not_save_is_converted(graph: Any) -> None:  # noqa: ANN401
    await _the_page_is_converted_during_a_sync(graph, already_running=False)


async def control_a_page_reindexed_during_a_sync_is_converted(graph: Any) -> None:  # noqa: ANN401
    await _the_page_is_converted_during_a_sync(graph, already_running=True)


async def a_changed_page_refused_leaves_the_old_page_announced_as_blocks(graph: Any) -> None:  # noqa: ANN401
    """One batch holds a page that changed at Confluence and an old one that did not. A running sync has the changed
    page's save refused; the batch is announced again from the stored rows, and the old page's says blocks."""
    async with world(graph) as w:
        rid = await w.add_page("101")
        changed = await w.add_page("102")

        async def check(_org_id: str, record: Any) -> tuple | None:  # noqa: ANN401
            if record.external_record_id != "102":
                return None
            return w.page("102", id=changed, mime_type=MimeTypes.BLOCKS.value), [w.grant(n) for n in PEOPLE]

        w.connector._check_and_fetch_updated_record = check
        hold = asyncio.Event()

        async def work(_connector: ConfluenceConnector) -> None:
            return None

        running = await w.sync(work, still_running=hold)
        try:
            await w.reindex()
        finally:
            hold.set()
            await running

        for name, record_id in (("old", rid), ("changed", changed)):
            stored, announced = (await w.stored(record_id))["mimeType"], w.announced(record_id)
            assert (stored, announced) == (MimeTypes.BLOCKS.value, [MimeTypes.BLOCKS.value]), (
                f"the {name} page is stored as {stored} and announced as {announced}")


async def _a_sync_starts_while_the_reindex_saves(graph: Any, *, before_the_write: bool) -> None:  # noqa: ANN401
    """The sync starts inside the re-index's own save. After the write it waits for the commit and saves over it, so it
    ends the same either way."""
    async with world(graph) as w:
        rid = await w.add_page()
        running: list[asyncio.Task] = []
        real_save, real_update = GraphTransactionStore.batch_upsert_records, w.graph.update_nodes_if

        at_work = asyncio.Event()

        async def sync_restricts() -> None:
            async def work(_connector: ConfluenceConnector) -> None:
                at_work.set()
                await w.save_as_a_sync_does("101", restricted_to=("alice",))
            running.append(await w.sync(work))

        def around(real: Callable) -> Callable:
            async def write(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
                # The re-index's write, not the sync's (which runs in a context without a stamp) nor a second one.
                if processor_module._REINDEX_STAMP.get() is None or running:
                    return await real(*args, **kwargs)
                if before_the_write:
                    syncing = asyncio.create_task(sync_restricts())
                    # The sync has started (its start is stored) and is about to save.
                    await asyncio.wait_for(at_work.wait(), 60)
                    out = await real(*args, **kwargs)
                else:
                    out = await real(*args, **kwargs)
                    syncing = asyncio.create_task(sync_restricts())
                    await asyncio.wait_for(at_work.wait(), 60)
                running.append(syncing)
                return out
            return write

        GraphTransactionStore.batch_upsert_records = around(real_save)
        w.graph.update_nodes_if = around(real_update)
        try:
            await w.reindex()
            assert running, "the re-index made no save"
            for task in running.copy():     # the sync's starter, then the sync itself
                await task
        finally:
            GraphTransactionStore.batch_upsert_records = real_save
            w.graph.update_nodes_if = real_update

        readers = await w.readers(rid)
        assert readers == ["alice"], f"readers: {readers}"
        assert (await w.stored(rid))["accessRule"] == AccessRule.RESTRICTED.value


async def a_sync_starting_in_the_save_before_the_write_stays(graph: Any) -> None:  # noqa: ANN401
    await _a_sync_starts_while_the_reindex_saves(graph, before_the_write=True)


async def a_sync_starting_in_the_save_after_the_write_stays(graph: Any) -> None:  # noqa: ANN401
    await _a_sync_starts_while_the_reindex_saves(graph, before_the_write=False)


async def a_sync_in_another_process_stays(graph: Any) -> None:  # noqa: ANN401
    """Only what is stored says that a sync ran: it starts, saves and ends in another process."""
    async with world(graph) as w:
        rid = await w.add_page()

        async def sync_elsewhere() -> None:
            of = {"store": type(graph).__name__, "database": getattr(getattr(graph, "http_client", None), "database", None),
                  "org": w.org_id, "run": w.run, "connector": w.connector_id, "users": w.users}
            child = await asyncio.create_subprocess_exec(
                sys.executable, "-m", __name__, json.dumps(of), env=os.environ.copy(),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            out, _ = await asyncio.wait_for(child.communicate(), 120)
            assert child.returncode == 0, out.decode()[-3000:]

        w.while_asked = sync_elsewhere
        await w.reindex()

        readers = await w.readers(rid)
        assert readers == ["alice"], f"readers: {readers}"
        assert (await w.stored(rid))["accessRule"] == AccessRule.RESTRICTED.value


async def _sync_of_another_process(of: dict) -> None:
    """``a_sync_in_another_process_stays``' child: one sync that restricts the page to alice."""
    monkeypatch, database = pytest.MonkeyPatch(), None
    if of["store"].startswith("Neo4j"):
        graph = await connect_neo4j(logger, monkeypatch)
    elif of["store"].startswith("Arango"):
        graph = await connect_arango(logger, of["database"])
    else:
        database = KernelDB(DbConfig.from_env("connectors"))
        await database.start()
        graph = PostgresGraphProvider(logger, database)
    w = World(graph)
    w.org_id, w.run, w.connector_id, w.users = of["org"], of["run"], of["connector"], of["users"]
    w.processor.org_id, w.connector = w.org_id, w.new_connector()

    async def work(_connector: ConfluenceConnector) -> None:
        await w.save_as_a_sync_does("101", restricted_to=("alice",))

    with for_org(w.org_id, job="legacy-page-reindex-it"):
        await w.sync(work)
    await (database.close() if database else graph.disconnect())


async def without_a_sync_the_page_is_converted(graph: Any) -> None:  # noqa: ANN401
    async with world(graph) as w:
        rid = await w.add_page("101")
        restricted = await w.add_page("102")
        await w.save_as_a_sync_does("102", restricted_to=("alice",))
        assert await w.graph.update_node(restricted, RECORDS, {"mimeType": MimeTypes.HTML.value})

        await w.reindex()

        assert await w.readers(rid) == sorted(PEOPLE)
        assert await w.readers(restricted) == ["alice"]
        for record_id in (rid, restricted):
            now = await w.stored(record_id)
            assert (now["mimeType"], now["previewRenderable"]) == (MimeTypes.BLOCKS.value, False)
            assert w.announced(record_id) == [MimeTypes.BLOCKS.value]
        assert not await w.has_comment("101")


async def a_syncs_own_reindex_of_changed_comments_converts_the_page(graph: Any) -> None:  # noqa: ANN401
    """The same save from inside a sync, which no re-index guard covers: as before."""
    async with world(graph) as w:
        rid = await w.add_page()

        async def work(connector: ConfluenceConnector) -> None:
            connector.pages_sync_point = MagicMock(
                read_sync_point=AsyncMock(return_value={"checked_at": "2026-01-01T00:00:00.000Z"}),
                update_sync_point=AsyncMock())
            connector._containers_changed_since = AsyncMock(return_value={"101": "page"})
            await connector._reindex_pages_with_changed_comments(SPACE)

        await w.sync(work)

        assert (await w.stored(rid))["mimeType"] == MimeTypes.BLOCKS.value
        assert w.announced(rid) == [MimeTypes.BLOCKS.value]
        assert not await w.has_comment()


async def _gone_between_read_and_write(graph: Any, *, trashed: bool) -> None:  # noqa: ANN401
    async with world(graph) as w:
        rid = await w.add_page("101")
        kept = await w.add_page("102")

        async def gone() -> None:
            if trashed:
                assert await w.graph.update_node(rid, RECORDS, {"isDeleted": True})
            else:
                await w.processor.on_record_deleted(rid)

        w.while_asked = gone
        await w.reindex()

        now = await w.stored(rid)
        assert now is None or (now["isDeleted"], now["mimeType"]) == (True, MimeTypes.HTML.value), "the page was written back"
        if trashed:
            assert await w.has_comment(), "the comments of a page that was not converted were deleted"
        assert w.announced(rid) == []
        assert (await w.stored(kept))["mimeType"] == MimeTypes.BLOCKS.value
        assert w.announced(kept) == [MimeTypes.BLOCKS.value]
        assert not await w.has_comment("102")


async def a_page_trashed_between_read_and_write_is_left_alone(graph: Any) -> None:  # noqa: ANN401
    await _gone_between_read_and_write(graph, trashed=True)


async def a_page_deleted_between_read_and_write_stays_deleted(graph: Any) -> None:  # noqa: ANN401
    await _gone_between_read_and_write(graph, trashed=False)


async def the_conversion_writes_only_the_type_within_the_organization(graph: Any) -> None:  # noqa: ANN401
    async with world(graph) as w:
        rid = await w.add_page()
        pages = await w.read(rid)
        before = dict(await w.stored(rid))

        other = DataSourceEntitiesProcessor(logger, w.store, w.config)
        other.org_id = uuid.uuid4().hex[:24]
        with pytest.raises(OrgMismatch):     # inside this organization's work, another's write does not start
            await other.mark_records_as_blocks(pages)
        # In work of its own, the other organization's write finds no record of its own.
        assert await asyncio.create_task(other.mark_records_as_blocks(pages), context=contextvars.Context()) == set()
        other.org_id = ""
        with pytest.raises(MissingOrgContext):
            await asyncio.create_task(other.mark_records_as_blocks(pages), context=contextvars.Context())
        assert await w.stored(rid) == before

        assert await w.processor.mark_records_as_blocks(pages) == {rid}
        after = await w.stored(rid)
        # _rev is ArangoDB's own revision of the document, and the store moves its clock with every write; status and updatedAtTimestamp count like any other field.
        changed = {k for k in before.keys() | after.keys() if k not in ("_rev", *STORE_SET_FIELDS) and before.get(k) != after.get(k)}
        assert changed == {"mimeType", "previewRenderable"}


async def _after_a_sync(w: World, call: Callable[[], Awaitable[object]]) -> None:
    """``call`` as a re-index makes it, a sync having run since the re-index began."""
    async def work(_connector: ConfluenceConnector) -> None:
        return None

    async with unless_synced_since(w.graph, w.connector_id):
        await w.sync(work)
        await call()


async def the_saves_a_reindex_reaches_are_refused_after_a_sync(graph: Any) -> None:  # noqa: ANN401
    """The permission save is proven through a re-index above and in the Drive tests; detaching from a parent and the app
    membership of outsiders are guarded as a precaution."""
    async with world(graph) as w:
        rid = await w.add_page()
        await w.save_as_a_sync_does("101", restricted_to=("alice",))
        (page,) = await w.read(rid)
        assert await w.graph.update_node(rid, RECORDS, {"externalParentId": "gone"})
        before = dict(await w.stored(rid))
        outsider = f"outsider-{w.run}@other.test"
        for call in (
            lambda: w.processor.batch_upsert_records([page.model_copy(update={"access_rule": AccessRule.STRICT})]),
            lambda: w.processor.add_permission_to_record(page, [w.grant("erin")]),
            lambda: w.processor.on_records_detached_from_parent([rid]),
            lambda: w.processor.delete_records_and_relations(rid),
            lambda: w.processor.on_records_deleted_cascade([rid], w.connector_id),
            lambda: w.processor.on_records_deleted_cascade([rid], w.connector_id, soft_delete=False),
            lambda: w.processor.on_records_deleted_cascade([rid], w.connector_id, include_trashed_roots=True),
            lambda: w.processor.on_record_group_deleted(SPACE, w.connector_id),
            lambda: w.processor.on_external_app_users([outsider], w.connector_id),
        ):
            with pytest.raises(ReindexSuperseded):
                await _after_a_sync(w, call)
            assert await w.stored(rid) == before
            assert await w.readers(rid) == ["alice"]

        # Outside a re-index the same calls save, as a running sync's do.
        await w.processor.add_permission_to_record(page, [w.grant("erin")])
        assert await w.readers(rid) == sorted(PEOPLE)


async def a_delete_started_before_a_sync_is_not_applied(graph: Any) -> None:  # noqa: ANN401
    """Deleting a page but keeping what is under it, with the trash off, moves the child up to the space: refused once a
    sync has run, which may have saved that page."""
    async with world(graph) as w:
        rid = await w.add_page()
        child = w.page("102", parent_external_record_id="101", parent_record_type=RecordType.WEBPAGE)
        await w.processor.on_new_records([(child, [])])

        async def work(_connector: ConfluenceConnector) -> None:
            await w.save_as_a_sync_does("101", restricted_to=("alice",))

        with pytest.raises(ReindexSuperseded):
            async with unless_synced_since(w.graph, w.connector_id):
                await w.sync(work)
                await w.processor.on_records_deleted_cascade(
                    [rid], w.connector_id, cascade_children=False, soft_delete=False)

        assert await w.stored(rid) is not None
        assert await w.readers(child.id) == ["alice"]


async def stopping_inheritance_is_applied_after_a_sync(graph: Any) -> None:  # noqa: ANN401
    """``stop_inheriting_permissions`` is not refused: it adds no reader to a STRICT child with a grant of its own."""
    async with world(graph) as w:
        rid = await w.add_page()
        child = w.page("102", parent_external_record_id="101", parent_record_type=RecordType.WEBPAGE)
        await w.processor.on_new_records([(child, [w.grant("erin")])])
        await w.save_as_a_sync_does("101", restricted_to=("alice",))
        assert await w.readers(rid) == ["alice"]
        before = await w.readers(child.id)
        assert "erin" not in before

        await _after_a_sync(w, lambda: w.processor.stop_inheriting_permissions(child.id, w.connector_id))

        after = await w.readers(child.id)
        assert set(after) <= set(before), f"readers went from {before} to {after}"


async def an_older_removal_during_a_sync_only_narrows(graph: Any) -> None:  # noqa: ANN401
    """Removals are not refused: applying an older one leaves fewer readers, and the next sync's save gives access back."""
    async with world(graph) as w:
        rid = await w.add_page()
        await w.save_as_a_sync_does("101", restricted_to=PEOPLE)

        await _after_a_sync(w, lambda: w.processor.delete_permission_from_record(
            rid, f"{w.users['erin']}@example.com", w.connector_id))

        assert await w.readers(rid) == ["alice"]
        await w.save_as_a_sync_does("101", restricted_to=PEOPLE)
        assert await w.readers(rid) == sorted(PEOPLE)


SCENARIOS = (
    what_a_sync_saved_stays,
    what_a_sync_still_running_saved_stays,
    what_a_sync_saved_over_an_earlier_save_stays,
    control_a_page_the_sync_did_not_save_is_converted,
    control_a_page_reindexed_during_a_sync_is_converted,
    a_changed_page_refused_leaves_the_old_page_announced_as_blocks,
    a_page_trashed_between_read_and_write_is_left_alone,
    a_page_deleted_between_read_and_write_stays_deleted,
    the_conversion_writes_only_the_type_within_the_organization,
    the_saves_a_reindex_reaches_are_refused_after_a_sync,
    a_delete_started_before_a_sync_is_not_applied,
    an_older_removal_during_a_sync_only_narrows,
    stopping_inheritance_is_applied_after_a_sync,
    a_sync_starting_in_the_save_before_the_write_stays,
    a_sync_starting_in_the_save_after_the_write_stays,
    a_sync_in_another_process_stays,
    without_a_sync_the_page_is_converted,
    a_syncs_own_reindex_of_changed_comments_converts_the_page,
)


if __name__ == "__main__":
    asyncio.run(_sync_of_another_process(json.loads(sys.argv[1])))
