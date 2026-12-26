"""One driver for the stored-row equality test on every graph store.

The git source classifies a repository's files against what is stored, reading each stored record from the record group's
listing (``get_records_in_record_group``). The processor decides a save from a different read inside its transaction
(``tx_store.get_record_by_external_id``). The classification is sound only when both reads give the same
``StoredRow`` for the same stored record, on every store. The driver writes the records through the processor (the write path a
sync runs), moves some into states a sync meets (indexed, indexing turned off, trashed by the connector or by a user,
restored), then reads each record both ways.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.core.base.content_cache.types import StoredRow
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.sources.github_teams.models import blob_external_id
from app.models.entities import CodeFileRecord, RecordGroup, RecordGroupType, RecordType
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from app.utils.user_errors import INDEXING_STOPPED

if TYPE_CHECKING:
    from app.services.graph_db.common.record_visibility import RecordVisibility
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

REPO_ID = 4242
SHA_A, SHA_B = "a" * 40, "b" * 40


@dataclass(frozen=True)
class Scenario:
    """A file as the sync left it, and the row both reads must give."""

    path: str
    status: str | None = None  # the indexing status the record is moved to after the save
    reason: str | None = None  # stored with that status
    trashed_by: str | None = None  # CONNECTOR or USER: moved to the trash by the provider's own call
    placeholder: bool = False
    mime: str = "text/x-python"
    sha: str = SHA_A
    revision: str | None = None  # an external revision id that differs from the content hash
    foreign_external_id: str | None = None  # the record is stored under another external id than its path implies


SCENARIOS = (
    Scenario("src/new.py"),
    Scenario("src/indexed.py", status=ProgressStatus.COMPLETED.value),
    Scenario("src/queued.py", status=ProgressStatus.QUEUED.value),
    Scenario("src/off.py", status=ProgressStatus.AUTO_INDEX_OFF.value),
    Scenario("src/stopped.py", status=ProgressStatus.AUTO_INDEX_OFF.value, reason=INDEXING_STOPPED),
    Scenario("src/failed.py", status=ProgressStatus.FAILED.value),
    Scenario("src/by-connector.py", status=ProgressStatus.COMPLETED.value, trashed_by="CONNECTOR"),
    Scenario("src/by-user.py", status=ProgressStatus.COMPLETED.value, trashed_by="USER"),
    Scenario("src/stub.py", placeholder=True),
    Scenario("scripts/run.sh", mime="application/x-sh", sha=SHA_B),
    Scenario("docs/with space.md", mime="text/markdown"),
    Scenario("src/renamed.py", foreign_external_id="/4242/blob/src/was-here.py"),
)


# Stored with an external revision id that is not the content hash (a source that versions a file by something else). The
# two reads disagree on it: see ``test_a_record_with_a_revision_apart_from_its_hash_gives_one_row``.
DIVERGENT = Scenario("src/revised.py", revision="rev-7")
EVERY = (*SCENARIOS, DIVERGENT)


@dataclass
class World:
    provider: IGraphDBProvider
    processor: DataSourceEntitiesProcessor
    org: str
    connector_id: str
    group_external_id: str
    ids: dict[str, str]  # path -> record id

    async def listing(self, visibility: RecordVisibility) -> dict[str, StoredRow]:
        """The listing's rows, paged as the sync pages them (two records a page, so a boundary is crossed)."""
        rows: dict[str, StoredRow] = {}
        after: str | None = None
        while True:
            page = await self.processor.get_records_in_record_group(
                connector_id=self.connector_id, external_group_id=self.group_external_id, limit=2, after_key=after,
                visibility=visibility,
            )
            if not page:
                return rows
            for rec in page:
                path = rec.file_path
                rows[path] = StoredRow.from_record(
                    rec, path.encode(), org_id=self.org, external_id=blob_external_id(REPO_ID, path)
                )
            if len(page) < 2:
                return rows
            after = page[-1].id

    async def transactional(self, scenario: Scenario) -> StoredRow | None:
        """The row the processor's save reads inside its transaction for the path's external id."""
        external = scenario.foreign_external_id or blob_external_id(REPO_ID, scenario.path)
        async with self.processor.data_store_provider.transaction() as tx_store:
            rec = await tx_store.get_record_by_external_id(connector_id=self.connector_id, external_id=external)
        if rec is None:
            return None
        return StoredRow.from_record(
            rec, scenario.path.encode(), org_id=self.org, external_id=blob_external_id(REPO_ID, scenario.path)
        )


def _record(world: World, s: Scenario) -> CodeFileRecord:
    name = s.path.rsplit("/", 1)[-1]
    return CodeFileRecord(
        id=str(uuid.uuid4()), org_id=world.org, record_name=name, record_type=RecordType.CODE_FILE.value,
        connector_name=Connectors.GITHUB, connector_id=world.connector_id,
        external_record_id=s.foreign_external_id or blob_external_id(REPO_ID, s.path), version=0,
        origin=OriginTypes.CONNECTOR.value, record_group_type=RecordGroupType.PROJECT.value,
        external_record_group_id=world.group_external_id, mime_type=s.mime,
        external_revision_id=s.revision or s.sha, extension=(name.rpartition(".")[2] or None), file_path=s.path,
        file_hash=s.sha, is_placeholder=s.placeholder, inherit_permissions=True,
    )


async def build_world(provider: IGraphDBProvider, org: str, *, with_org_node: bool) -> World:
    """A connector, a record group and one record per scenario, written through the processor, then moved to their states."""
    now = get_epoch_timestamp_in_ms()
    connector_id = f"s8a-{uuid.uuid4().hex[:12]}"
    if with_org_node:
        await provider.batch_upsert_nodes(
            [{"_key": org, "accountType": "enterprise", "isActive": True, "name": "Org", "createdAtTimestamp": now,
              "updatedAtTimestamp": now}],
            collection=CollectionNames.ORGS.value,
        )
    await provider.batch_upsert_nodes(
        [{"_key": connector_id, "orgId": org, "name": "GitHub", "type": Connectors.GITHUB.value, "appGroup": "GitHub",
          "scope": "team", "isActive": True, "createdAtTimestamp": now}],
        collection=CollectionNames.APPS.value,
    )
    processor = DataSourceEntitiesProcessor(MagicMock(), GraphDataStore(MagicMock(), provider), AsyncMock())
    processor.org_id = org
    processor.messaging_producer = AsyncMock()
    world = World(provider, processor, org, connector_id, f"{REPO_ID}-code-repository", {})
    await processor.on_new_record_groups([(RecordGroup(
        org_id=org, name="repo", external_group_id=world.group_external_id, connector_name=Connectors.GITHUB,
        connector_id=connector_id, group_type=RecordGroupType.PROJECT, inherit_permissions=True,
    ), [])])
    records = [(_record(world, s), []) for s in EVERY]
    await processor.on_new_records(records)
    world.ids = {s.path: r.id for s, (r, _) in zip(EVERY, records, strict=True)}
    for s in EVERY:
        stored = await provider.get_record_by_external_id(connector_id, s.foreign_external_id or blob_external_id(REPO_ID, s.path))
        assert stored is not None, f"the processor did not store {s.path}"
        world.ids[s.path] = stored.id
    for s in EVERY:
        if s.status is not None:
            await provider.batch_update_nodes(
                [{"_key": world.ids[s.path], "indexingStatus": s.status, "reason": s.reason}], CollectionNames.RECORDS.value
            )
    for source in ("CONNECTOR", "USER"):
        trashed = [world.ids[s.path] for s in EVERY if s.trashed_by == source]
        result: dict[str, Any] = await provider.soft_delete_records(
            trashed, connector_id, delete_source=source, batch_id=f"batch-{source.lower()}-{uuid.uuid4().hex[:6]}",
            deleted_by_user_id=None,
        )
        assert result["successfully_deleted"] == len(trashed), result
    return world


async def delete_world(provider: IGraphDBProvider, world: World) -> None:
    """Remove what the test wrote: its records, group and app (and the org node a store needs)."""
    import contextlib

    with contextlib.suppress(Exception):
        await provider.delete_nodes_and_edges(list(world.ids.values()), CollectionNames.RECORDS.value)
