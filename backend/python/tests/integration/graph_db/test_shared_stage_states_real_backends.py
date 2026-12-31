"""A connector is deleted while another one holds the same files: what becomes of the files' pipeline stage states.

Content is indexed once, and its stage states name the connector it was read through first. The delete of that connector
hands the states of content another connector of the org still holds to that connector and removes the others. Without
them the copy sweep takes the copies for content no stage ever saw, and ends them without a classification.

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD, PG_CORE_URL (scripts/prepare_pg_test_db.sh).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.core.db import DbConfig, KernelDB
from app.core.org_context import for_org
from app.models.blocks import Block, BlocksContainer, BlockType, DataFormat
from app.modules.pipeline.followers import FOLLOWER_TOPIC
from app.modules.pipeline.models import Priority, StageJob, StageState
from app.modules.pipeline.runtime import build_pipeline_runtime
from app.services.graph_db.interface.graph_db_provider import (
    DUPLICATE_RECONCILE_GRACE_MS,
    copy_enrichment_fields,
)
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from app.services.messaging.config import StreamMessage
from app.services.resource_governor.models import ParseTier
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "shared_stage_states_it"
APPS, RECORDS, STATES = CollectionNames.APPS.value, CollectionNames.RECORDS.value, CollectionNames.STAGE_STATES.value
REV = "rev-1"
logger = logging.getLogger("shared-stage-states-it")


class World:
    """An org with connector ``gone``, which is deleted, and connector ``kept``."""

    def __init__(self, provider: Any, run: str, org: str | None = None) -> None:  # noqa: ANN401
        self.provider, self.run = provider, run
        self.org, self.gone, self.kept = org or f"org-{run}", f"gone-{run}", f"kept-{run}"
        self.orgs = [self.org, f"other-{run}"]

    async def connector(self, key: str, org: str) -> None:
        now = int(time.time() * 1000)
        assert await self.provider.batch_upsert_nodes([{
            "id": key, "name": key, "type": "Drive", "appGroup": "Google Workspace", "isActive": True, "orgId": org,
            "scope": "team", "createdAtTimestamp": now, "updatedAtTimestamp": now,
        }], APPS)

    async def record(self, name: str, connector: str, content: str, org: str | None = None, **fields: Any) -> str:  # noqa: ANN401
        key = f"{name}-{self.run}"
        assert await self.provider.batch_upsert_nodes([{
            "id": key, "orgId": org or self.org, "recordName": key, "externalRecordId": f"ext-{key}", "recordType": "FILE",
            "origin": "CONNECTOR", "connectorName": "DRIVE", "connectorId": connector, "version": 0, "isDeleted": False,
            "mimeType": "text/plain", "md5Checksum": f"md5-{content}", "sizeInBytes": 10, "virtualRecordId": self.vrid(content),
            "contentRev": REV, "indexingStatus": "COMPLETED", "createdAtTimestamp": 1, "updatedAtTimestamp": 1, **fields,
        }], RECORDS)
        return key

    def vrid(self, content: str) -> str:
        return f"{content}-{self.run}"

    async def state(self, content: str, connector: str) -> dict[str, Any]:
        job = StageJob(
            stage="classify", stage_version=1, org_id=self.org, virtual_record_id=self.vrid(content), rev=REV,
            record_ids=("r1",), connector_id=connector, tier=ParseTier.LIGHT, priority=Priority.BULK, trigger="embed",
            text_digest="t", blocks_digest="b", text_chars=10, has_tables=False, has_images=False,
        )
        document = StageState.from_job(job, ProgressStatus.QUEUED, 1).model_dump(mode="json", by_alias=True)
        document["id"] = document.pop("key")
        assert await self.provider.stage_state_create(document)
        return (await self.states(content))["classify"]

    async def states(self, content: str) -> dict[str, dict[str, Any]]:
        return {d["stage"]: d for d in await self.provider.stage_states_for_revision(self.vrid(content), REV)}

    async def remove(self) -> None:
        if hasattr(self.provider, "http_client"):
            for collection in (STATES, RECORDS, APPS):
                await self.provider.http_client.execute_aql(
                    "FOR d IN @@c FILTER d.orgId IN @orgs REMOVE d IN @@c", {"@c": collection, "orgs": self.orgs},
                )
        else:
            await self.provider.client.execute_query(
                "MATCH (n) WHERE n.orgId IN $orgs DETACH DELETE n", parameters={"orgs": self.orgs},
            )


@contextlib.asynccontextmanager
async def _postgres() -> AsyncIterator[tuple[Any, str]]:
    """The provider on a migrated database, bound to a fresh org, whose rows are removed afterwards."""
    if not os.environ.get("PG_CORE_URL"):
        pytest.skip("PG_CORE_URL is not set")
    db, org = KernelDB(DbConfig.from_env("connectors")), uuid.uuid4().hex[:24]
    await db.start()
    try:
        with for_org(org, job="shared-stage-states"):
            try:
                yield PostgresGraphProvider(logger, db), org
            finally:
                for table in ("edges", "nodes"):
                    await db.run(lambda tx, table=table: tx.execute(f"DELETE FROM graph.{table} WHERE org_id = $1", org), write=True)
    finally:
        await db.close()


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    if request.param == "postgres":
        async with _postgres() as (provider, org):
            world = World(provider, uuid.uuid4().hex[:10], org)
            await world.connector(world.gone, world.org)
            await world.connector(world.kept, world.org)
            yield world
        return
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            provider = await (
                connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, ARANGO_DB)
            )
        except Exception as exc:
            backend_unavailable(request.param, exc)
        cleanup.push_async_callback(provider.disconnect)
        world = World(provider, uuid.uuid4().hex[:10])
        cleanup.push_async_callback(world.remove)
        await world.connector(world.gone, world.org)
        await world.connector(world.kept, world.org)
        with for_org(world.org, job="shared-stage-states"):
            yield world


async def test_only_the_states_of_content_another_connector_of_the_org_holds_stay(world: World) -> None:
    await world.record("a1", world.gone, "shared")
    await world.record("b1", world.kept, "shared")
    shared = await world.state("shared", world.gone)
    await world.record("a2", world.gone, "own")
    await world.state("own", world.gone)
    await world.record("a3", world.gone, "foreign")
    await world.record("c3", f"theirs-{world.run}", "foreign", org=world.orgs[1])
    await world.state("foreign", world.gone)
    await world.record("b4", world.kept, "theirs")
    theirs = await world.state("theirs", world.kept)

    result = await world.provider.delete_connector_instance(world.gone, world.org)

    assert result["success"] is True
    # Nothing else of a state changes, so its stage goes on where it was.
    assert (await world.states("shared"))["classify"] == {**shared, "connectorId": world.kept}
    assert await world.states("own") == {}
    # The holder is in another org: a state never moves to another org's connector.
    assert await world.states("foreign") == {}
    assert (await world.states("theirs"))["classify"] == theirs
    # What the sweep after a delete counts as left behind.
    assert (await world.provider.sweep_deleted_connector_writes(world.gone))[1] == 0


@pytest.mark.parametrize("first", ["copy_sweep", "waiting_job"])
async def test_a_copy_left_in_another_connector_is_classified_by_a_job_of_its_own(
    world: World, first: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The file was still waiting for its classification when the connector it was read through went."""
    # Neo4j and ArangoDB start a run for copies only on an installation with exactly one organization (``may_run_for_followers``).
    # That count is not under test, and the database is shared with tests that add organizations.
    monkeypatch.setattr(world.provider, "stage_states_by_org", True, raising=False)
    sent: list[tuple[str, str, dict[str, Any]]] = []

    async def send_event(topic: str, event_type: str, payload: dict[str, Any], key: str | None = None) -> bool:
        sent.append((topic, event_type, payload))
        return True

    sink = MagicMock(blob_storage=AsyncMock(), sync_entities_for_duplicate=AsyncMock(return_value=True))
    sink.entity_resolution_mode.return_value = "off"
    config = AsyncMock()
    config.get_config = AsyncMock(return_value={})
    runtime = build_pipeline_runtime(
        logger=logger, config_service=config, graph=world.provider, sink=sink, document_extraction=AsyncMock(),
        extraction_client=None, record_from_document=MagicMock(),
    )
    runtime.publisher.bind(SimpleNamespace(send_event=send_event), asyncio.get_running_loop())

    async def deliver(topic: str) -> None:
        waiting = [m for m in sent if m[0] == topic]
        sent[:] = [m for m in sent if m[0] != topic]
        handler = runtime.followers if topic == FOLLOWER_TOPIC else runtime.handler
        for _, event_type, payload in waiting:
            async for _ in handler(StreamMessage(eventType=event_type, payload=payload)):
                pass

    source = await world.record("a1", world.gone, "shared", extractionStatus="QUEUED")
    text = Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, data="Quarterly plan of the northern region. " * 20)
    await runtime.ingress.on_indexed(SimpleNamespace(
        id=source, org_id=world.org, virtual_record_id=world.vrid("shared"), connector_id=world.gone, mime_type="text/plain",
        extension="txt", connector_name="DRIVE", block_containers=BlocksContainer(blocks=[text], block_groups=[]),
    ), trigger="newRecord")
    # The copy, as the promotion of a duplicate writes it, with its due time come.
    long_ago = int(time.time() * 1000) - DUPLICATE_RECONCILE_GRACE_MS - 1000
    owed = copy_enrichment_fields("COMPLETED", await world.provider.get_document(source, RECORDS), long_ago, entities_owed=True)
    copy = await world.record("b1", world.kept, "shared", hasIndexedCopy=True, **owed)
    assert {s: d["status"] for s, d in (await world.states("shared")).items()} == {
        "embed": "COMPLETED", "classify": "QUEUED", "entities": "QUEUED",
    }

    assert (await world.provider.delete_connector_instance(world.gone, world.org))["success"] is True
    if first == "copy_sweep":
        await runtime.follower_sweep.run_org(world.org)
    # The deleted connector's job waited out the delete; it finds none of its records left.
    await deliver("pipeline.classify")
    await deliver(FOLLOWER_TOPIC)
    await runtime.follower_sweep.run_org(world.org)

    assert [payload["recordIds"] for topic, _, payload in sent if topic == "pipeline.classify"] == [[copy]]
    assert (await world.provider.get_document(copy, RECORDS))["extractionStatus"] == "QUEUED"
