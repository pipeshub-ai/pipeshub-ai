# pyright: ignore-file

"""Salesforce: API limits, failed reads and manual indexing (simulator only, base scenario).

  TC-SF-FLT-01  the org's API limit (403 REQUEST_LIMIT_EXCEEDED on reads) fails the sync and removes nothing; the
                next sync picks up what changed meanwhile
  TC-SF-FLT-02  a person whose access read fails (503 on their UserRecordAccess queries) keeps what they could
                read; everyone else's change applies; the next clean sync applies theirs
  TC-SF-IDX-01  with manual indexing on, a new record is synced (readable as in Salesforce) but not indexed
                (AUTO_INDEX_OFF) until it is indexed on demand
"""

import logging

import pytest

from connectors.salesforce.access import (  # type: ignore[import-not-found]
    _access_diff,
    _readable,
    _records,
    _simulated_only,
    _sync_until,
)
from connectors.salesforce.constants import SYNC_TIMEOUT_SEC  # type: ignore[import-not-found]
from connectors.salesforce.scenario import email  # type: ignore[import-not-found]
from helper.graph_provider_utils import async_poll_until, wait_for_sync_completion
from pipeshub_client import PipeshubClient

logger = logging.getLogger("salesforce-sim-failure")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.salesforce,
    pytest.mark.salesforce_sim,
    pytest.mark.asyncio(loop_scope="session"),
]

MANUAL_INDEXING = {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": True}}


@pytest.fixture(scope="module")
def org_id(pipeshub_client: PipeshubClient) -> str:
    return pipeshub_client.org_id


@pytest.fixture(scope="module")
def base(salesforce_source, salesforce_base_org):
    _simulated_only(salesforce_source)
    return salesforce_source


async def _matches(source, graph_provider, connector_id, users, org_id) -> bool:
    problems = await _access_diff(source, graph_provider, connector_id, users, org_id)
    if problems:
        logger.info("still different from Salesforce: %s", problems[:8])
    return not problems


class TestSalesforceFailures:

    @pytest.mark.order(1)
    async def test_tc_sf_flt_01_api_limit_fails_the_sync_and_removes_nothing(
            self, base, salesforce_connector, salesforce_users, pipeshub_client, graph_provider, org_id):
        sim = base.sim
        before = set(await _records(graph_provider, salesforce_connector))
        (base.ids["limited"],) = sim.ops(
            {"op": "add_case", "key": "limited", "subject": "Raised during the limit", "owner": "maya",
             "account": "acme"})
        sim.fail_queries("FROM Case", status=403, times=3)
        try:
            pipeshub_client.resync_connector(salesforce_connector, full_sync=False, connector_name="Salesforce")
            await wait_for_sync_completion(pipeshub_client, graph_provider, salesforce_connector, timeout=SYNC_TIMEOUT_SEC)
            after = set(await _records(graph_provider, salesforce_connector))
            assert before <= after, f"a sync that hit the API limit removed records: {sorted(before - after)[:10]}"
        finally:
            sim.clear_faults()

        async def caught_up() -> bool:
            return base.ids["limited"] in set(await _records(graph_provider, salesforce_connector)) and \
                await _matches(base, graph_provider, salesforce_connector, salesforce_users, org_id)
        await _sync_until(pipeshub_client, graph_provider, salesforce_connector, caught_up,
                          "the case raised during the limit")

    @pytest.mark.order(2)
    async def test_tc_sf_flt_02_failed_access_read_keeps_that_persons_access(
            self, base, salesforce_connector, salesforce_users, pipeshub_client, graph_provider, org_id):
        sim, ids = base.sim, base.ids
        maya, raj = email("maya"), email("raj")
        sim.ops({"op": "share", "record": "expansion", "to": "maya", "level": "Read"})

        async def maya_reads() -> bool:
            return ids["expansion"] in await _readable(graph_provider, salesforce_connector, salesforce_users[maya],
                                                       org_id)
        await _sync_until(pipeshub_client, graph_provider, salesforce_connector, maya_reads, "the share to maya")

        # The share goes, raj's deal gets a reader (olga reads nothing today), and maya's access read fails.
        sim.ops({"op": "unshare", "record": "expansion", "to": "maya"},
                {"op": "share", "record": "expansion", "to": "olga", "level": "Read"})
        sim.fail_queries(f"UserId='{ids['maya']}'", status=503, times=50)
        try:
            pipeshub_client.resync_connector(salesforce_connector, full_sync=False, connector_name="Salesforce")
            await wait_for_sync_completion(pipeshub_client, graph_provider, salesforce_connector, timeout=SYNC_TIMEOUT_SEC)

            async def olga_reads() -> bool:
                return ids["expansion"] in await _readable(graph_provider, salesforce_connector,
                                                           salesforce_users[email("olga")], org_id)
            await _sync_until(pipeshub_client, graph_provider, salesforce_connector, olga_reads, "the share to olga")
            assert await maya_reads(), "an unread person lost access the failed read could not confirm"
            assert ids["expansion"] in await _readable(graph_provider, salesforce_connector, salesforce_users[raj],
                                                       org_id)
        finally:
            sim.clear_faults()

        async def revoked() -> bool:
            return not await maya_reads() and \
                await _matches(base, graph_provider, salesforce_connector, salesforce_users, org_id)
        await _sync_until(pipeshub_client, graph_provider, salesforce_connector, revoked,
                          "maya's revoked share after a clean read")
        sim.ops({"op": "unshare", "record": "expansion", "to": "olga"})

    @pytest.mark.order(3)
    async def test_tc_sf_idx_01_manual_indexing(self, base, salesforce_connector, salesforce_users,
                                                pipeshub_client, graph_provider, org_id):
        sim = base.sim
        was_active = bool(pipeshub_client.get_connector(salesforce_connector).get("isActive"))
        try:
            pipeshub_client.update_connector_filters_sync_safe(
                salesforce_connector, filters={"indexing": {"values": MANUAL_INDEXING}})
            await wait_for_sync_completion(pipeshub_client, graph_provider, salesforce_connector, timeout=SYNC_TIMEOUT_SEC)
            (base.ids["manual"],) = sim.ops(
                {"op": "add_case", "key": "manual", "subject": "Index me by hand", "owner": "raj",
                 "account": "globex"})

            async def synced() -> bool:
                return base.ids["manual"] in await _records(graph_provider, salesforce_connector) and \
                    await _matches(base, graph_provider, salesforce_connector, salesforce_users, org_id)
            await _sync_until(pipeshub_client, graph_provider, salesforce_connector, synced, "the new case")
            record = (await _records(graph_provider, salesforce_connector))[base.ids["manual"]]
            assert record.get("indexingStatus") == "AUTO_INDEX_OFF", record.get("indexingStatus")

            pipeshub_client.reindex_record(record.get("id") or record.get("_key"))

            async def queued() -> bool:
                again = (await _records(graph_provider, salesforce_connector))[base.ids["manual"]]
                return again.get("indexingStatus") != "AUTO_INDEX_OFF"
            await async_poll_until(queued, timeout=120, interval=5, description="the case leaves AUTO_INDEX_OFF")
        finally:
            try:
                pipeshub_client.update_connector_filters_sync_safe(salesforce_connector,
                                                                   filters={"indexing": {"values": {}}})
            finally:
                if was_active and not pipeshub_client.get_connector(salesforce_connector).get("isActive"):
                    pipeshub_client.toggle_sync(salesforce_connector, enable=True)
                await wait_for_sync_completion(pipeshub_client, graph_provider, salesforce_connector, timeout=SYNC_TIMEOUT_SEC)
