"""A connector's records in a folder tree, for the folder-ID scope tests.

Records are stored the way the processor stores them: each names its parent by
``parent_external_record_id``. Deleting one re-points what is still under it at
the record above (``_collect_orphans`` / ``_reparent_orphans``); with soft delete
it goes to the trash, and what is under it keeps naming it, though it is no longer
live. An id that is not stored is deleted as the processor deletes it: with soft
delete nothing happens and False comes back, without an error; without, it raises.
The processor and the config service are autospecced from the real classes, so a
call with an argument they do not take fails.

``ScopedConnector`` places records by their stored parents, the way a connector
whose items name their parent folder (Box) plugs into ``FolderIdScoped``.
"""
from __future__ import annotations

import copy
import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, NonCallableMagicMock, create_autospec

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import (
    AppStatus,
    Connectors,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.registry.filters import FilterCollection
from app.connectors.core.registry.folder_id_scope import Ancestry, FolderIdScoped
from app.connectors.services.event_service import EventService
from app.models.entities import FileRecord, RecordType
from tests.support.config_double import bridge_cas

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from app.models.entities import Record

CONNECTOR_ID = "c1"
ORG_ID = "org1"
CONFIG_PATH = f"/services/connectors/{CONNECTOR_ID}/config"


def record(external_id: str, parent: str | None = None, *, folder: bool = False,
           status: str = ProgressStatus.COMPLETED.value) -> FileRecord:
    """A stored record whose id differs from its external id, as a connector's does."""
    return FileRecord(
        id=f"rec-{external_id}", org_id=ORG_ID, record_name=external_id, record_type=RecordType.FILE,
        external_record_id=external_id, parent_external_record_id=parent, version=0,
        origin=OriginTypes.CONNECTOR, connector_name=Connectors.BOX, connector_id=CONNECTOR_ID,
        mime_type=MimeTypes.FOLDER.value if folder else "text/plain", is_file=not folder,
        extension=None if folder else "txt", indexing_status=status,
    )


class World:
    """The stored records of one connector, and a processor over them."""

    def __init__(self, *records: FileRecord, soft_delete: bool = False) -> None:
        self.records: dict[str, FileRecord] = {r.id: r for r in records}
        self.soft_delete = soft_delete
        self.trash: dict[str, FileRecord] = {}
        self.deleted: list[str] = []
        self.unplaceable: set[str] = set()
        self.refuse_delete: set[str] = set()
        self.ancestry_calls = 0
        processor = create_autospec(DataSourceEntitiesProcessor, instance=True)
        processor.get_records_by_status.side_effect = self._page
        processor.get_records_by_parent.side_effect = self._children
        processor.get_record_by_external_id.side_effect = self._by_external_id
        processor.on_record_deleted.side_effect = self._delete
        processor.reindex_existing_records = AsyncMock(return_value=[])
        self.processor = processor

    def external(self, external_id: str) -> FileRecord | None:
        return next((r for r in self.records.values() if r.external_record_id == external_id), None)

    def stored(self) -> set[str]:
        """External ids of the records still stored."""
        return {r.external_record_id for r in self.records.values()}

    async def _page(self, connector_id: str, status_filters: list[str] | None, limit: int | None = None,
                    after_key: str | None = None, **_: object) -> list[Record]:
        ordered = sorted(r for r in self.records if after_key is None or r > after_key)
        return [self.records[k] for k in ordered[:limit]]

    async def _children(self, connector_id: str, parent_external_record_id: str, *_: object, **__: object) -> list[Record]:
        return [r for r in self.records.values() if r.parent_external_record_id == parent_external_record_id]

    async def _by_external_id(self, connector_id: str, external_record_id: str, *,
                              raise_on_error: bool = False) -> Record | None:
        return self.external(external_record_id)

    async def _delete(self, record_id: str) -> bool:
        if record_id in self.refuse_delete:
            raise RuntimeError("store refused the delete")
        if record_id not in self.records:
            if self.soft_delete:
                return False
            raise RuntimeError("Deleting a record that is not stored failed")
        gone = self.records.pop(record_id)
        self.deleted.append(gone.external_record_id)
        if self.soft_delete:
            self.trash[record_id] = gone
            return True
        for child in self.records.values():
            if child.parent_external_record_id == gone.external_record_id:
                child.parent_external_record_id = gone.parent_external_record_id
        return False

    async def ancestry(self, records: Sequence[Record]) -> Mapping[str, Ancestry | None]:
        """Each record placed by its stored parents; a parent not stored ends the chain, incomplete."""
        self.ancestry_calls += 1
        placed: dict[str, Ancestry | None] = {}
        for rec in records:
            if rec.external_record_id in self.unplaceable:
                placed[rec.id] = None
                continue
            parents: list[str] = []
            parent_id = rec.parent_external_record_id
            complete = True
            while parent_id is not None:
                parents.append(parent_id)
                parent = self.external(parent_id)
                if parent is None or len(parents) > len(self.records):
                    complete = False
                    break
                parent_id = parent.parent_external_record_id
            own = rec.external_record_id if rec.mime_type == MimeTypes.FOLDER.value else None
            placed[rec.id] = Ancestry(own, tuple(parents), complete)
        return placed


def config_service(values: dict[str, object] | None = None, *, unreadable: bool = False,
                   refuse_writes: bool = False) -> NonCallableMagicMock:
    """A ConfigurationService over ``values``. ``unreadable``: every read fails as a store outage does."""
    stored: dict[str, object] = values if values is not None else {}
    service = create_autospec(ConfigurationService, instance=True)

    async def get_config(key: str, default: object = None, use_cache: bool = False, *,
                         raise_on_error: bool = False, **_: object) -> object:
        if unreadable:
            if raise_on_error:
                raise ConnectionError("kv store unavailable")
            return default
        return copy.deepcopy(stored.get(key, default))

    async def set_config(key: str, value: object, **_: object) -> bool:
        if refuse_writes:
            return False
        stored[key] = copy.deepcopy(value)
        return True

    service.get_config.side_effect = get_config
    service.set_config.side_effect = set_config
    service.stored = stored
    return bridge_cas(service, raise_on_failure=True)


def saved_config(operator: str | None = None, folders: list[object] | None = None, **other: dict) -> dict:
    """A connector config as the filter save writes it, with a ``folder_ids`` filter when ``operator`` is given."""
    values = dict(other)
    if operator is not None:
        values["folder_ids"] = {"operator": operator, "type": "list", "value": folders or []}
    return {"auth": {}, "filters": {"sync": {"values": values}, "indexing": {"values": {}}}}


class ScopedConnector(FolderIdScoped):
    """A connector that plugs in with its own placement only: by stored parents."""

    REQUEUE_PARKED = False

    def __init__(self, world: World, config: NonCallableMagicMock) -> None:
        self.connector_id = CONNECTOR_ID
        self.config_service = config
        self.data_entities_processor = world.processor
        self.logger = logging.getLogger("test.folder_scope")
        self.world = world
        # What an instance holds in a process that never synced it.
        self.sync_filters = FilterCollection()
        self.reindex_records = AsyncMock()
        self.requeue_records = AsyncMock()

    async def folder_ancestry(self, records: Sequence[Record]) -> Mapping[str, Ancestry | None]:
        return await self.world.ancestry(records)


def reindex_service(*, app_status: str = AppStatus.IDLE.value) -> EventService:
    """An EventService over a graph whose connector app is in ``app_status``."""
    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value={"_key": CONNECTOR_ID, "status": app_status})
    graph.update_indexing_status_for_record_ids = AsyncMock()
    return EventService(MagicMock(spec=logging.Logger), MagicMock(), graph)


def serve_batches(service: EventService, mode: str, pages: list[list]) -> None:
    """The graph answers the reindex ``mode``'s selection with ``pages``, one per batch."""
    graph = service.graph_provider
    by_id = {r.id: r for page in pages for r in page}
    if mode == "folder":
        graph.get_records_by_parent_record = AsyncMock(side_effect=pages)
    elif mode == "record_group":
        graph.get_records_by_record_group = AsyncMock(side_effect=pages)
    elif mode in ("status", "stage_by_field"):
        graph.get_records_by_status = AsyncMock(side_effect=pages)
        graph.get_record_content_revs = AsyncMock(side_effect=lambda ids, **_: dict.fromkeys(ids, "rev"))
    elif mode == "stage_by_state":
        graph.get_stage_states_with_records = AsyncMock(
            side_effect=[[(f"vr-{r.id}:rev:entities", [r.id]) for r in page] for page in pages]
        )
    graph.get_typed_records_batch = AsyncMock(side_effect=lambda keys, **_: {k: by_id[k] for k in keys if k in by_id})
