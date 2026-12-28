"""A full sync deletes the records of content that is gone from the source, instead of only unlinking them.

A page trashed and then purged between two syncs never shows up as a change: Confluence lists neither. The next full
sync no longer sees it, and with ``dataRetention.fullSyncDelete`` live its record goes to the trash, for the purge to
remove, while the pages still at the source stay. Runs against the Confluence simulator, in a space of its own.
"""

from __future__ import annotations

import logging
import os
import uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass
import pytest
import pytest_asyncio
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]

from connectors.confluence import confluence_sim as sim
from connectors.confluence.constants import connector_base_url
from helper.data_retention import retention_changed
from helper.graph_provider import GraphProviderProtocol
from helper.graph_provider_utils import wait_for_sync_completion
from helper.source_removal import assert_in_trash

logger = logging.getLogger("confluence-full-sync-delete")

pytestmark = [pytest.mark.integration, pytest.mark.confluence, pytest.mark.asyncio(loop_scope="session")]


@dataclass
class Space:
    connector_id: str
    pages: dict[str, str]  # key -> Confluence page id


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def space(pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol) -> AsyncGenerator[Space, None]:
    sim.require_simulator()
    tag = uuid.uuid4().hex[:6].upper()
    key = f"ITF{tag}"
    connector_id = None
    try:
        space_id = str(sim.create_space(key, f"PipesHub IT full sync delete {tag}")["id"])
        pages = {name: sim.create_page(space_id, f"PipesHub IT fsd {name} {tag}", f"{name} page of run {tag}")
                 for name in ("kept", "purged")}
        instance = pipeshub_client.create_connector(
            connector_type="Confluence", instance_name=f"confluence-fsd-{tag.lower()}", scope="team",
            auth_type="API_TOKEN",
            config={
                "auth": {"authType": "API_TOKEN", "baseUrl": connector_base_url(),
                         "email": os.getenv("CONFLUENCE_TEST_EMAIL"),
                         "apiToken": os.getenv("CONFLUENCE_TEST_API_TOKEN")},
                "filters": {"sync": {"values": {"space_keys": {"operator": "in", "type": "list", "value": [key]}}}},
            },
        )
        connector_id = instance.connector_id
        assert connector_id, "Connector must have a valid ID"
        pipeshub_client.toggle_sync(connector_id, enable=True)
        await wait_for_sync_completion(pipeshub_client, graph_provider, connector_id, timeout=sim.SYNC_TIMEOUT_SEC)

        async def all_synced() -> bool:
            return all([await graph_provider.get_record_by_external_id(connector_id, pid) for pid in pages.values()])
        await sim.poll(all_synced, "both pages synced")
        yield Space(connector_id, pages)
    finally:
        if connector_id:
            try:
                pipeshub_client.toggle_sync(connector_id, enable=False)
                pipeshub_client.delete_connector(connector_id)
            except Exception as e:  # noqa: BLE001 - teardown must not mask the result
                logger.warning("TEARDOWN: delete failed for %s: %s", connector_id, e)
        try:
            sim.delete_space(key)
        except Exception as e:  # noqa: BLE001
            logger.warning("TEARDOWN: could not delete space %s: %s", key, e)


async def _record_id(graph_provider: GraphProviderProtocol, connector_id: str, page_id: str) -> str:
    record = await graph_provider.get_record_by_external_id(connector_id, page_id)
    assert record is not None, f"page {page_id} is not in the graph"
    return str(record.id)


async def test_full_sync_deletes_a_page_purged_at_the_source(
    space: Space, pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol,
) -> None:
    purged_id = await _record_id(graph_provider, space.connector_id, space.pages["purged"])
    kept_id = await _record_id(graph_provider, space.connector_id, space.pages["kept"])

    page_id = space.pages["purged"]
    sim.trash_page(page_id)
    sim.ok("DELETE", f"/wiki/api/v2/pages/{page_id}?purge=true")

    with retention_changed(pipeshub_client, fullSyncDelete={"enabled": True, "dryRun": False}):
        await sim.run_sync(pipeshub_client, graph_provider, space.connector_id, full=True)

        async def gone() -> bool:
            return await graph_provider.get_record_by_external_id(space.connector_id, page_id) is None
        await sim.poll(gone, f"the record {purged_id} of the purged page to be deleted by the full sync")
        await assert_in_trash(graph_provider, purged_id, f"the purged page {page_id}")

    kept = await graph_provider.get_record_by_external_id(space.connector_id, space.pages["kept"])
    assert kept is not None and str(kept.id) == kept_id, f"the full sync deleted {kept_id}, a page still at the source"
