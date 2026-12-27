"""A requested re-index of Dropbox files shared with a person outside the team, with a sync running in it: whoever is
granted a file is a member of the connector, and nobody else. The real Dropbox connector's re-index through
``EventService``, the real processor and store; what Dropbox answers for a file is given. Run by the same files as
``legacy_page_reindex_contract``."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from app.config.constants.arangodb import Connectors, OriginTypes
from app.connectors.core.base.data_processor import (
    data_source_entities_processor as processor_module,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.core.sync.sync_runner import run_sync_task
from app.connectors.core.sync.task_manager import reindex_task_manager
from app.connectors.services.event_service import EventService
from app.connectors.sources.dropbox.connector import DropboxConnector
from app.connectors.sources.microsoft.common.msgraph_client import RecordUpdate
from app.core.org_context import for_org
from app.models.entities import FileRecord, RecordType
from app.models.permission import EntityType, Permission, PermissionType
from tests.integration.graph_db.outsider_reindex_support import Organizations
from tests.support.in_memory_config import InMemoryConfigService

logger = logging.getLogger("dropbox-reindex-after-sync-it")


async def _reindex_of_two_files(graph: Any, *, when: str | None) -> None:  # noqa: ANN401
    """``after_one``: the sync runs once the first file's grant is saved, before the second file's write;
    ``before_any``: before anything is saved; ``removed``: the same, and it takes the person off both files; None: no
    sync."""
    run = uuid.uuid4().hex[:8]
    connector_id = f"dropbox-{run}"
    alice, email = f"alice-{run}", f"alice-{run}@example.com"
    orgs = Organizations(graph, run, connector_id, {
        "name": "Dropbox", "type": "Dropbox", "appGroup": "Dropbox", "scope": "team", "isActive": True, "createdBy": alice})
    org_id = orgs.org_id
    config = InMemoryConfigService()
    processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, graph), config)
    processor.org_id = org_id
    send = AsyncMock(side_effect=lambda _topic, messages, **_: [True] * len(messages))
    processor.messaging_producer = MagicMock(send_messages=send, send_message=AsyncMock(return_value=True))

    def connector() -> DropboxConnector:
        made = DropboxConnector(logger, processor, processor.data_store_provider, config, connector_id, "team", alice)
        made.data_source, made._team_emails = MagicMock(), {email}
        return made

    def file(name: str, revision: str = "1", record_id: str | None = None) -> FileRecord:
        folder = name == "d"
        return FileRecord(
            **({"id": record_id} if record_id else {}), org_id=org_id, record_name=name,
            record_type=RecordType.FILE, external_record_id=f"id:{name}-{run}", external_revision_id=revision, version=0,
            origin=OriginTypes.CONNECTOR, connector_name=Connectors.DROPBOX, connector_id=connector_id,
            parent_external_record_id=None if folder else f"id:d-{run}", is_file=not folder)

    def reader(address: str) -> Permission:
        return Permission(email=address, type=PermissionType.READ, entity_type=EntityType.USER)

    with for_org(org_id, job="dropbox-reindex-it"):
        try:
            await orgs.make({alice: email})
            shared = [reader(email), reader(orgs.outsider)]
            await processor.on_new_records([(file("d"), [reader(email)])])
            await processor.on_new_records(
                [(file(n), shared if when == "removed" else [reader(email)]) for n in ("a", "b")])
            stored = {
                n: (await processor.get_record_by_external_id(connector_id, f"id:{n}-{run}")).id for n in ("d", "a", "b")}
            ids = {n: stored[n] for n in ("a", "b")}
            if when == "removed":
                await processor.on_external_app_users([orgs.outsider], connector_id)
                await orgs.check(processor, ids, ["a", "b"])

            dropped: list[bool] = []

            async def as_a_sync_does() -> None:
                if when == "removed":
                    for name, record_id in ids.items():
                        await processor.on_updated_record_permissions(file(name, record_id=record_id), [reader(email)])
                    await processor.reap_external_app_users(connector_id)
                    dropped.append(await orgs.drop_membership())

            syncing = connector()
            syncing.run_sync = as_a_sync_does
            ran: list[bool] = []

            async def start_the_sync() -> None:
                if processor_module._REINDEX_STAMP.get() is None or ran or when is None:
                    return
                ran.append(True)

                async def sync() -> None:
                    with for_org(org_id, job="dropbox-reindex-it"):
                        await run_sync_task(syncing, connector_id, graph, logger)

                await asyncio.create_task(sync(), context=contextvars.Context())

            reindexing = connector()
            asked: list[str] = []

            async def fetched(_org_id: str, record: Any) -> RecordUpdate | None:  # noqa: ANN401
                if record.record_name == "d":
                    return None
                asked.append(record.record_name)
                if len(asked) == 1 and when in ("before_any", "removed"):
                    await start_the_sync()
                # The first file read: its members too. In ``after_one`` the second: new content and its members not
                # read, so it is written on its own after the first file's batch.
                second = when == "after_one" and len(asked) == 2
                return RecordUpdate(
                    record=file(record.record_name, revision="2" if second else "1", record_id=record.id), is_new=False,
                    is_updated=True, is_deleted=False, metadata_changed=False, content_changed=second,
                    permissions_changed=not second, new_permissions=None if second else shared,
                    external_record_id=record.external_record_id)

            reindexing._check_and_fetch_updated_record = fetched
            content_update = processor.on_record_content_update

            async def updated(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
                await start_the_sync()
                return await content_update(*args, **kwargs)

            processor.on_record_content_update = updated
            service = EventService(logger, SimpleNamespace(connectors_map={connector_id: reindexing}), graph)
            assert await service._handle_reindex(
                "dropbox", {"connectorId": connector_id, "orgId": org_id, "recordId": stored["d"], "depth": 1})
            for task_key, task in list(reindex_task_manager._tasks.items()):
                if connector_id in task_key:
                    await asyncio.wait_for(asyncio.shield(task), 200)

            assert bool(ran) == (when is not None), "the sync did not start inside the re-index"
            assert dropped == ([True] if when == "removed" else []), "the person was not removed before the re-index went on"
            granted = {"after_one": asked[:1], "before_any": [], "removed": [], None: ["a", "b"]}[when]
            await orgs.check(processor, ids, granted)
        finally:
            await orgs.remove()


async def a_dropbox_grant_saved_before_a_refused_write_comes_with_its_membership(graph: Any) -> None:  # noqa: ANN401
    await _reindex_of_two_files(graph, when="after_one")


async def a_refused_dropbox_grant_gives_no_membership(graph: Any) -> None:  # noqa: ANN401
    await _reindex_of_two_files(graph, when="before_any")


async def a_person_a_sync_removed_from_dropbox_files_gets_nothing_back(graph: Any) -> None:  # noqa: ANN401
    await _reindex_of_two_files(graph, when="removed")


async def control_a_dropbox_reindex_makes_the_member_of_a_person_it_grants(graph: Any) -> None:  # noqa: ANN401
    await _reindex_of_two_files(graph, when=None)


DROPBOX_SCENARIOS = (
    a_dropbox_grant_saved_before_a_refused_write_comes_with_its_membership,
    a_refused_dropbox_grant_gives_no_membership,
    a_person_a_sync_removed_from_dropbox_files_gets_nothing_back,
    control_a_dropbox_reindex_makes_the_member_of_a_person_it_grants,
)
