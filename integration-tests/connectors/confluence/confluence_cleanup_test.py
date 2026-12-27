"""What a Confluence connector leaves behind when its scope shrinks, its indexing is turned off, or it is deleted.

Each test builds its own spaces on the Confluence simulator and its own connector over them, and removes both after:

* Scope deselect: a space taken out of the sync filter is deleted by the next full sync with
  ``dataRetention.fullSyncDelete`` live (its records in the trash for the purge to remove, not only unlinked); the space
  still selected keeps its records.
* The valve: a full sync that would delete a larger share of what it stores than ``fullSyncDelete.maxDeleteFraction``
  deletes nothing; once the share is allowed, the next full sync deletes it. Shown on a user group, because the connector
  removes the pages a space no longer lists itself, before the full sync's delete and outside its valve.
* Indexing off: with ``dataRetention.indexingOffDeindex`` live, turning off the pages indexing filter takes back the
  vectors of pages indexed before the change; the records stay, AUTO_INDEX_OFF.
* Connector delete: no record, record group or app node is left, and every key the connector kept under
  ``/services/connectors/<id>/`` in the key-value store is gone, and stays gone.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import pytest
import redis
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]

from connectors.confluence import confluence_sim as sim
from connectors.confluence.constants import connector_base_url
from helper.data_retention import retention_changed
from helper.graph_provider import GraphProviderProtocol
from helper.graph_provider_utils import apply_filter_full_sync, wait_for_sync_completion
from helper.source_removal import assert_in_trash, stored_record

logger = logging.getLogger("confluence-cleanup")

pytestmark = [pytest.mark.integration, pytest.mark.confluence, pytest.mark.asyncio(loop_scope="session")]

RECORDS = "records"
APPS = "apps"
LIVE = {"enabled": True, "dryRun": False}
# How long a delete or a vector removal may take after its sync has finished.
CLEANUP_TIMEOUT = 300


@dataclass
class Site:
    connector_id: str
    keys: dict[str, str]                 # label -> space key
    pages: dict[str, dict[str, str]]     # label -> page name -> Confluence page id


def _space_filter(keys: list[str]) -> dict[str, Any]:
    return {"sync": {"values": {"space_keys": {"operator": "in", "type": "list", "value": keys}}}}


@asynccontextmanager
async def _confluence(
    client: PipeshubClient, graph: GraphProviderProtocol, spaces: dict[str, list[str]],
) -> AsyncIterator[Site]:
    """Spaces with the named pages, and a connector over all of them that has synced every page."""
    sim.require_simulator()
    tag = uuid.uuid4().hex[:6].upper()
    keys = {label: f"ITC{label[:3].upper()}{tag}" for label in spaces}
    connector_id = None
    try:
        pages: dict[str, dict[str, str]] = {}
        for label, names in spaces.items():
            space_id = str(sim.create_space(keys[label], f"PipesHub IT cleanup {label} {tag}")["id"])
            pages[label] = {name: sim.create_page(space_id, f"PipesHub IT {label} {name} {tag}",
                                                  f"The {name} page of the {label} space, run {tag}")
                            for name in names}
        instance = client.create_connector(
            connector_type="Confluence", instance_name=f"confluence-cleanup-{tag.lower()}", scope="team",
            auth_type="API_TOKEN",
            config={
                "auth": {"authType": "API_TOKEN", "baseUrl": connector_base_url(),
                         "email": os.getenv("CONFLUENCE_TEST_EMAIL"),
                         "apiToken": os.getenv("CONFLUENCE_TEST_API_TOKEN")},
                "filters": _space_filter(list(keys.values())),
            },
        )
        connector_id = instance.connector_id
        assert connector_id, "Connector must have a valid ID"
        client.toggle_sync(connector_id, enable=True)
        await wait_for_sync_completion(client, graph, connector_id, timeout=sim.SYNC_TIMEOUT_SEC)
        page_ids = [pid for named in pages.values() for pid in named.values()]

        async def all_synced() -> bool:
            return all([await graph.get_record_by_external_id(connector_id, pid) for pid in page_ids])
        await sim.poll(all_synced, "every page synced")
        yield Site(connector_id, keys, pages)
    finally:
        if connector_id:
            try:
                client.toggle_sync(connector_id, enable=False)
                client.delete_connector(connector_id)
            except Exception as e:  # noqa: BLE001 - teardown must not mask the result; a deleted one 404s here
                logger.info("TEARDOWN: delete of %s: %s", connector_id, e)
        for key in keys.values():
            try:
                sim.delete_space(key)
            except Exception as e:  # noqa: BLE001
                logger.warning("TEARDOWN: could not delete space %s: %s", key, e)


async def _record_ids(graph: GraphProviderProtocol, site: Site, label: str) -> dict[str, str]:
    out = {}
    for name, page_id in site.pages[label].items():
        record = await graph.get_record_by_external_id(site.connector_id, page_id)
        assert record is not None, f"page {page_id} ({label}/{name}) is not in the graph"
        out[name] = str(record.id)
    return out


def _is_live(record: dict[str, Any] | None) -> bool:
    """A record in the trash still has its node, and is deleted all the same."""
    return record is not None and record.get("isDeleted") is not True


async def _wait_in_trash(graph: GraphProviderProtocol, record_ids: list[str], why: str) -> None:
    async def gone() -> bool:
        return not any([_is_live(await stored_record(graph, r)) for r in record_ids])
    await sim.poll(gone, why, timeout=CLEANUP_TIMEOUT, interval=5)
    for record_id in record_ids:
        await assert_in_trash(graph, record_id, f"{why}, record {record_id}")


async def _assert_kept(graph: GraphProviderProtocol, record_ids: list[str], why: str) -> None:
    for record_id in record_ids:
        assert _is_live(await stored_record(graph, record_id)), f"{why}: record {record_id} was deleted"


async def test_a_space_taken_out_of_the_filter_is_deleted_by_the_next_full_sync(
    pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol,
) -> None:
    async with _confluence(pipeshub_client, graph_provider, {"kept": ["a", "b"], "dropped": ["c", "d"]}) as site:
        kept = list((await _record_ids(graph_provider, site, "kept")).values())
        dropped = list((await _record_ids(graph_provider, site, "dropped")).values())

        with retention_changed(pipeshub_client, fullSyncDelete=LIVE):
            # The save stamps the scope change and owes a full sync, which the re-enable runs.
            await apply_filter_full_sync(pipeshub_client, graph_provider, site.connector_id,
                                         _space_filter([site.keys["kept"]]), timeout=sim.SYNC_TIMEOUT_SEC)
            await _wait_in_trash(graph_provider, dropped, "the records of the space taken out of the filter to be deleted")

        await _assert_kept(graph_provider, kept, "the full sync after the scope change deleted a page still in scope")


async def test_a_full_sync_past_the_delete_share_deletes_nothing(
    pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol,
) -> None:
    async with _confluence(pipeshub_client, graph_provider, {"main": ["one"]}) as site:
        group_id = sim.create_group(f"it-cleanup-{uuid.uuid4().hex[:8]}")

        async def group_stored() -> bool:
            return await graph_provider.get_user_group_by_external_id(site.connector_id, group_id) is not None
        try:
            await sim.run_sync(pipeshub_client, graph_provider, site.connector_id, full=True)
            assert await group_stored(), "the new group was not synced, so its removal would prove nothing"
        finally:
            sim.delete_group(group_id)

        # The connector itself removes a page its space no longer lists, and a group Confluence answers 404 for. A group
        # missing from the list whose lookup is refused it leaves to the full sync's own delete, which the valve guards.
        refused = {"match": {"path_regex": f"/group/{group_id}/membersByGroupId$"},
                   "effect": {"type": "status", "code": 403}}
        valve = {**LIVE, "maxDeleteFraction": 0, "maxDeleteFractionAfterScopeChange": 0, "minDeletesForValve": 0}
        with sim.faults(refused), retention_changed(pipeshub_client, fullSyncDelete=valve):
            await sim.run_sync(pipeshub_client, graph_provider, site.connector_id, full=True)
            # The decision is the full sync's own; a delete it made would show within this wait.
            await asyncio.sleep(30)
            assert sim.faults_fired(), "the connector never looked the missing group up: the fault did not fire"
            assert await group_stored(), "a full sync over the delete share deleted the group"

            # The same sync with the share allowed deletes it: the stack applies these settings, so the keep above
            # was the valve's.
            with retention_changed(pipeshub_client, fullSyncDelete={"maxDeleteFraction": 1.0,
                                                                     "maxDeleteFractionAfterScopeChange": 1.0}):
                await sim.run_sync(pipeshub_client, graph_provider, site.connector_id, full=True)

                async def group_gone() -> bool:
                    return not await group_stored()
                await sim.poll(group_gone, "the group to be deleted once the share allows it",
                               timeout=CLEANUP_TIMEOUT, interval=5)

        await _assert_kept(graph_provider, list((await _record_ids(graph_provider, site, "main")).values()),
                           "the full sync deleted a page still at the source")


async def test_turning_off_page_indexing_removes_the_pages_vectors(
    pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol, vector_store: Any,  # noqa: ANN401
) -> None:
    async with _confluence(pipeshub_client, graph_provider, {"main": ["one", "two"]}) as site:
        page_ids = list(site.pages["main"].values())

        async def indexed() -> dict[str, str] | None:
            vrids = {}
            for page_id in page_ids:
                record = await graph_provider.get_record_by_external_id(site.connector_id, page_id)
                if record is None or record.indexing_status != "COMPLETED" or not record.virtual_record_id:
                    return None
                if await vector_store.count_for_virtual_record(record.virtual_record_id) == 0:
                    return None
                vrids[str(record.id)] = record.virtual_record_id
            return vrids
        vrids = await sim.poll(indexed, "both pages indexed, with vectors", timeout=CLEANUP_TIMEOUT, interval=5)

        off = {"indexing": {"values": {"pages": {"operator": "is", "type": "boolean", "value": False}}}}
        with retention_changed(pipeshub_client, indexingOffDeindex=LIVE):
            # An indexing change owes a full sync, which the re-enable runs; it saves the pages AUTO_INDEX_OFF.
            await apply_filter_full_sync(pipeshub_client, graph_provider, site.connector_id, off,
                                         timeout=sim.SYNC_TIMEOUT_SEC)

            async def deindexed() -> bool:
                for record_id, vrid in vrids.items():
                    record = await stored_record(graph_provider, record_id)
                    assert _is_live(record), f"turning indexing off deleted the record {record_id}"
                    if record.get("indexingStatus") != "AUTO_INDEX_OFF":
                        return False
                    if await vector_store.count_for_virtual_record(vrid) != 0:
                        return False
                return True
            await sim.poll(deindexed, "the pages AUTO_INDEX_OFF with no vectors left",
                           timeout=CLEANUP_TIMEOUT, interval=5)


def _connector_keys(connector_id: str) -> list[str]:
    """The keys the stack's Redis key-value store holds under the connector's own directory."""
    store = redis.Redis(
        host=os.getenv("REDIS_HOST", "localhost"), port=int(os.getenv("REDIS_PORT", "6379")),
        password=os.getenv("REDIS_PASSWORD") or None, db=int(os.getenv("REDIS_DB", "0")),
    )
    prefix = os.getenv("REDIS_KV_PREFIX", "pipeshub:kv:")
    try:
        return [k.decode() for k in store.scan_iter(match=f"{prefix}/services/connectors/{connector_id}/*")]
    finally:
        store.close()


async def test_a_deleted_connector_leaves_no_graph_node_and_no_key(
    pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol,
) -> None:
    async with _confluence(pipeshub_client, graph_provider, {"main": ["one"]}) as site:
        connector_id = site.connector_id
        record_ids = list((await _record_ids(graph_provider, site, "main")).values())
        if not _connector_keys(connector_id):
            pytest.skip("The connector's config is not in the Redis this test reads (KV_STORE_TYPE is not redis, or "
                        "REDIS_HOST/REDIS_KV_PREFIX differ from the stack's), so its removal cannot be checked")

        pipeshub_client.toggle_sync(connector_id, enable=False)
        pipeshub_client.delete_connector(connector_id)

        await graph_provider.assert_connector_graph_fully_cleaned(connector_id, timeout=CLEANUP_TIMEOUT)
        assert await graph_provider.get_document(connector_id, APPS) is None, "the connector's app node is left"
        for record_id in record_ids:
            assert await graph_provider.get_document(record_id, RECORDS) is None, f"record {record_id} is left"

        async def keys_gone() -> bool:
            return not _connector_keys(connector_id)
        await sim.poll(keys_gone, f"the keys under /services/connectors/{connector_id}/ to be deleted",
                       timeout=CLEANUP_TIMEOUT, interval=5)
        # A late write (a sync step or a token save still in flight) must not put the credentials back.
        await asyncio.sleep(60)
        left = _connector_keys(connector_id)
        assert not left, f"keys of the deleted connector came back: {left}"
