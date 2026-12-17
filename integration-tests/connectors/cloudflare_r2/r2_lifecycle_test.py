# pyright: ignore-file

"""Cloudflare R2 connector lifecycle and downloads.

Every object this module writes is under its own prefix, removed at teardown.

  TC-LIFE-001  Disable stops syncing and keeps the data; re-enable resumes from the saved checkpoint
  TC-LIFE-002  Delete is refused while an agent uses the connector, naming the agent
  TC-LIFE-003  Only the creator or an admin can delete
  TC-LIFE-004  A record streams the object's bytes through a presigned URL; its link opens the object
               in the Cloudflare dashboard
  TC-LIFE-007  Delete while a sync runs: it stops, a second delete is refused, and every node goes

The connector's settings, keys and tokens (TC-LIFE-005, -006, -008 in the MinIO suite) are R2's own and
live in r2_settings_test.py.
"""

import logging
import time
import uuid
from typing import Any
from urllib.parse import quote

import pytest
import pytest_asyncio
import requests
from connectors.cloudflare_r2.conftest import (
    CONNECTOR_TYPE,
    dashboard_buckets_url,
    r2_bucket,
)
from connectors.cloudflare_r2.r2_storage_helper import R2StorageHelper
from connectors.cloudflare_r2.r2_sync import config_for, wait_for_sync
from helper.clients.agents_client import AgentsClient
from helper.graph_provider import GraphProviderProtocol
from helper.second_user import create_second_user, delete_second_user
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]

logger = logging.getLogger("cloudflare-r2-lifecycle-test")

# More than one ListObjectsV2 page (R2 returns at most 1000 keys), and enough that a full sync is still
# running when the test looks for it.
FILE_COUNT = 1200
# Spaces, accents and the characters a presigned URL and a dashboard link must encode.
TRICKY_KEY = "Résumé dossier/naïve & co #1+2.txt"


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def synced(r2_storage: R2StorageHelper, pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol):
    """A team R2 connector on this module's prefix, after its first sync."""
    bucket = r2_bucket()
    prefix = f"it-life-{uuid.uuid4().hex[:8]}/"
    keys = [f"{prefix}batch-{i // 100}/file-{i:04d}.txt" for i in range(FILE_COUNT)] + [f"{prefix}{TRICKY_KEY}"]
    for i, key in enumerate(keys):
        if i == len(keys) - 1:
            # LastModified has one-second precision: the last object alone sits in the checkpoint's second.
            time.sleep(2)
        r2_storage.upload_object(bucket, key, f"lifecycle file {i} {key}".encode())
    modified = {
        o["Key"]: o["LastModified"]
        for page in r2_storage._client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix)
        for o in page.get("Contents") or []
    }
    started = int(time.time() * 1000)
    state: dict[str, Any] = {"bucket": bucket, "prefix": prefix, "files": keys, "modified": modified}
    connector = None
    try:
        connector = pipeshub_client.create_connector(
            CONNECTOR_TYPE, f"r2-life-{uuid.uuid4().hex[:8]}", scope="team", config=config_for(prefix),
        )
        state["connector_id"] = connector.connector_id
        pipeshub_client.toggle_sync(connector.connector_id, enable=True)
        wait_for_sync(pipeshub_client, connector.connector_id, started)
        state["records"] = await graph_provider.count_records(connector.connector_id)
        # Every object and every folder above one (folders are FILE records too), so the listing went past its first page.
        folders = {key.rsplit("/", i)[0] + "/" for key in keys for i in range(1, key.count("/") + 1)}
        assert await graph_provider.count_records_by_type(connector.connector_id, "FILE") == len(keys) + len(folders)
        yield state
    finally:
        try:
            if connector is not None and not state.get("deleted"):
                pipeshub_client.delete_connector(connector.connector_id)
                await graph_provider.assert_connector_graph_fully_cleaned(connector.connector_id, timeout=300)
        finally:
            for key in keys:
                r2_storage.delete_object(bucket, key)


async def _settled_update_times(graph_provider: GraphProviderProtocol, cid: str, synced: dict[str, Any], keys: list[str]) -> dict[str, int]:
    """Each file record's last update time, once no file is still waiting for or in indexing."""
    deadline = time.monotonic() + 900
    while True:
        records = {k: await graph_provider.get_record_by_external_id(cid, f"{synced['bucket']}/{k}") for k in keys}
        busy = [k for k, r in records.items() if r is None or r.indexing_status in ("NOT_STARTED", "QUEUED", "IN_PROGRESS")]
        if not busy:
            return {k: r.updated_at for k, r in records.items()}
        assert time.monotonic() < deadline, f"indexing never settled: {busy[:5]}"
        time.sleep(5)


@pytest.mark.integration
@pytest.mark.cloudflare_r2
@pytest.mark.asyncio(loop_scope="session")
class TestCloudflareR2Lifecycle:
    @pytest.mark.order(1)
    async def test_tc_life_001_disable_keeps_data_and_re_enable_resumes(
        self, synced, pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol,
    ) -> None:
        cid = synced["connector_id"]
        sync_point_key = f"FILE/bucket/{synced['bucket']}/{synced['prefix']}"
        saved = await graph_provider.get_sync_point(cid, sync_point_key)
        assert saved and saved.get("last_sync_time"), f"no checkpoint saved for {sync_point_key}: {saved}"
        checkpoint_ms = int(saved["last_sync_time"])
        # A sample keeps the polling short; indexing writes to records too, so wait until it is done.
        sample = sorted(synced["files"], key=lambda k: synced["modified"][k])[::100] + [synced["files"][-1]]
        before = await _settled_update_times(graph_provider, cid, synced, sample)
        pipeshub_client.toggle_sync(cid, enable=False)
        assert not pipeshub_client.get_connector(cid).get("isActive")

        resync = pipeshub_client.request("POST", f"/api/v1/connectors/{cid}/resync", json={"connectorName": CONNECTOR_TYPE, "fullSync": False})
        assert resync.status_code >= 400, f"a disabled connector must not sync; got HTTP {resync.status_code}"
        assert await graph_provider.count_records(cid) == synced["records"], "disabling must keep the data"

        started = int(time.time() * 1000)
        pipeshub_client.toggle_sync(cid, enable=True)
        finished = wait_for_sync(pipeshub_client, cid, started)

        assert finished.get("lastSyncOutcome") == "succeeded", finished
        assert await graph_provider.count_records(cid) == synced["records"]
        after = {key: await graph_provider.get_record_by_external_id(cid, f"{synced['bucket']}/{key}") for key in before}
        # Re-sent objects keep version 0: their content did not change.
        assert all(r is not None and r.version == 0 for r in after.values()), {k: getattr(r, "version", None) for k, r in after.items()}
        # Resumed from the saved checkpoint: objects older than it are not re-sent. The checkpoint trails
        # the listing's start by the stores' 15-minute clock-skew allowance, so objects written just
        # before the first sync are, by design, read again.
        older = [k for k in before if synced["modified"][k].timestamp() * 1000 < checkpoint_ms]
        resent = [k for k in older if after[k].updated_at != before[k]]
        assert not resent, f"re-enable re-sent objects older than the checkpoint: {resent}"
        if not older:
            logger.info("TC-LIFE-001: every object is inside the checkpoint's clock-skew window; resume shown by the saved checkpoint only")

    @pytest.mark.order(2)
    async def test_tc_life_002_delete_refused_while_an_agent_uses_it(
        self, synced, pipeshub_client: PipeshubClient,
    ) -> None:
        # Its own connector: a deleted agent is kept (soft delete) with its knowledge link,
        # which would otherwise stay behind as a node of the connector the other tests clean up.
        connector = pipeshub_client.create_connector(
            CONNECTOR_TYPE, f"r2-agent-use-{uuid.uuid4().hex[:8]}", scope="team", config=config_for(synced["prefix"]),
        )
        cid = connector.connector_id
        agents = AgentsClient(pipeshub_client)
        name = f"it-r2-agent-{uuid.uuid4().hex[:6]}"
        agent_key = None
        try:
            created = agents.create_agent(
                name=name, description="Uses the Cloudflare R2 connector as knowledge.", systemPrompt="Answer from the files.",
                knowledge=[{"connectorId": cid, "filters": {}}],
            )
            assert created.status_code in (200, 201), f"creating the agent: {created.status_code} {created.text[:300]}"
            agent_key = created.json()["agent"]["_key"]
            resp = pipeshub_client.request("DELETE", f"/api/v1/connectors/{cid}")
            assert resp.status_code == 409, f"delete must be refused while an agent uses it; got {resp.status_code}"
            assert name in resp.text, f"the refusal must name the agent; body: {resp.text[:300]}"
            assert pipeshub_client.get_connector(cid).get("status") != "DELETING"
        finally:
            if agent_key:
                agents.delete_agent(agent_key)
            pipeshub_client.delete_connector(cid)

    @pytest.mark.order(3)
    async def test_tc_life_003_only_the_creator_or_an_admin_can_delete(
        self, synced, pipeshub_client: PipeshubClient,
    ) -> None:
        cid = synced["connector_id"]
        user = create_second_user(pipeshub_client)
        try:
            resp = requests.delete(f"{user.base_url}/api/v1/connectors/{cid}", headers=user.headers, timeout=user.timeout)
            assert resp.status_code in (403, 404), f"a member who did not create it must not delete it; got {resp.status_code}"
            assert pipeshub_client.get_connector(cid).get("status") != "DELETING"
        finally:
            delete_second_user(pipeshub_client, user, strict=True)

    @pytest.mark.order(4)
    async def test_tc_life_004_stream_and_dashboard_link(
        self, synced, r2_storage: R2StorageHelper, pipeshub_client: PipeshubClient,
        graph_provider: GraphProviderProtocol,
    ) -> None:
        cid, bucket = synced["connector_id"], synced["bucket"]
        key = f"{synced['prefix']}{TRICKY_KEY}"
        record = await graph_provider.get_record_by_external_id(cid, f"{bucket}/{key}")
        assert record is not None

        # The dashboard needs a Cloudflare login, so only the link's form is checked.
        assert record.weburl == f"{dashboard_buckets_url()}/{quote(bucket, safe='')}/objects/{quote(key, safe='')}/details", record.weburl
        # A folder opens the bucket's listing at that prefix.
        folder_path = f"{synced['prefix']}batch-0"
        folder = await graph_provider.get_record_by_external_id(cid, f"{bucket}/{folder_path}")
        assert folder is not None, f"no folder record for {bucket}/{folder_path}"
        assert folder.weburl == f"{dashboard_buckets_url()}/{quote(bucket, safe='')}?prefix={quote(folder_path + '/', safe='/')}", folder.weburl

        # The connector presigns for region "auto" (the simulator refuses any other region) and PipesHub
        # fetches the URL itself, over TLS to the R2 host, so this is the whole download path.
        resp = pipeshub_client.stream_record(record.id)
        assert resp.status_code == 200, f"stream failed: HTTP {resp.status_code}: {resp.text[:300]}"
        assert resp.content == r2_storage.read_object(bucket, key)

    @pytest.mark.order(7)
    async def test_tc_life_007_delete_while_syncing_stops_it_and_removes_everything(
        self, synced, pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol,
    ) -> None:
        cid = synced["connector_id"]
        pipeshub_client.resync_connector(cid, full_sync=True, connector_name=CONNECTOR_TYPE)
        # The resync is only queued; delete once the sync is seen running. A full sync locks the connector
        # while it clears its sync points, and a delete in that moment is refused with 409 by design, so
        # wait for the lock to go too.
        deadline = time.monotonic() + 60
        while True:
            connector = pipeshub_client.get_connector(cid)
            if connector.get("status") in ("FULL_SYNCING", "SYNCING") and not connector.get("isLocked"):
                break
            assert time.monotonic() < deadline, f"the full sync was never seen running unlocked: {connector!r}"
            time.sleep(0.2)

        first = pipeshub_client.request("DELETE", f"/api/v1/connectors/{cid}")
        assert first.status_code in (200, 202), f"delete: HTTP {first.status_code}: {first.text[:300]}"
        synced["deleted"] = True
        second = pipeshub_client.request("DELETE", f"/api/v1/connectors/{cid}")
        if second.status_code != 404:  # 404 once the delete already finished
            assert second.status_code == 409, f"a second delete must be refused; got HTTP {second.status_code}"
            assert "already in progress" in second.text

        await graph_provider.assert_connector_graph_fully_cleaned(cid, timeout=300)
        # The stopped sync writes nothing after the delete.
        time.sleep(10)
        assert await graph_provider.count_any_nodes_with_connector_id(cid) == 0
