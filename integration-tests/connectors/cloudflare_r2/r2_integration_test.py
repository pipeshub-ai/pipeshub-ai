# pyright: ignore-file

"""
Cloudflare R2 Connector – Integration Tests
===========================================

Tests receive a fully set-up connector via the ``r2_connector`` fixture
(conftest.py), which uploads sample data, creates the connector and waits for a
full sync, then tears both down. In CI the account is the R2 simulator (connectors-simulator
behind a TLS front answering the account's R2 host names); with a real
account's settings the same tests run against Cloudflare.

Test cases:
  TC-SYNC-001   — Full sync + graph validation, with links into the Cloudflare dashboard
  TC-INCR-001   — Incremental sync (upload new files, verify new + old unchanged)
  TC-UPDATE-001 — Content change detection (overwrite object, verify update in place)
"""

import logging
from typing import Any
from urllib.parse import quote

import pytest
from app.config.constants.arangodb import PermissionModel
from connectors.cloudflare_r2.conftest import dashboard_buckets_url, r2_eu_bucket
from connectors.cloudflare_r2.r2_storage_helper import R2StorageHelper
from helper.assertions import assert_permission_model
from helper.graph_provider import GraphProviderProtocol
from helper.storage_incremental import (
    assert_incremental_new_files,
    record_names_from_keys,
    settle_record_baseline,
    sync_until_names_visible,
    unique_incremental_csv_files,
)
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]

logger = logging.getLogger("cloudflare-r2-integration-test")


@pytest.mark.integration
@pytest.mark.cloudflare_r2
@pytest.mark.asyncio(loop_scope="session")
class TestCloudflareR2Connector:
    """Sync coverage for the Cloudflare R2 connector."""

    @pytest.mark.order(1)
    async def test_tc_sync_001_full_sync_graph_validation(
        self,
        r2_connector: dict[str, Any],
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """TC-SYNC-001: After full sync, validate the graph and the dashboard links."""
        connector_id = r2_connector["connector_id"]
        bucket = r2_connector["bucket_name"]
        uploaded = r2_connector["uploaded_count"]
        full_count = r2_connector["full_sync_count"]

        await graph_provider.assert_min_records(connector_id, uploaded)
        await graph_provider.assert_record_groups_and_edges(
            connector_id,
            min_groups=1,
            min_record_edges=max(1, full_count - 1),
        )
        await graph_provider.assert_app_record_group_edges(connector_id, min_edges=1)
        await graph_provider.assert_no_orphan_records(connector_id)

        known_name = r2_connector["rename_source_name"]
        await graph_provider.assert_record_paths_or_names_contain(connector_id, [known_name])

        # The link is the connector's own: R2 has no object URL to check it against, only the dashboard.
        key = r2_connector["rename_source_key"]
        record = await graph_provider.get_record_by_external_id(connector_id, f"{bucket}/{key}")
        assert record is not None, f"TC-SYNC-001: {bucket}/{key} is not in the graph"
        expected = f"{dashboard_buckets_url()}/{quote(bucket, safe='')}/objects/{quote(key, safe='')}/details"
        assert record.weburl == expected, f"TC-SYNC-001: link {record.weburl!r}, expected {expected!r}"

        # A jurisdiction is a namespace of its own: the default jurisdiction's listing never holds its buckets.
        groups = set(await graph_provider.fetch_record_group_names(connector_id))
        assert bucket in groups, f"TC-SYNC-001: the bucket's record group is missing: {sorted(groups)}"
        if r2_eu_bucket():
            assert r2_eu_bucket() not in groups, (
                f"TC-SYNC-001: the EU jurisdiction's bucket {r2_eu_bucket()} was listed by the default host"
            )

        await assert_permission_model(
            graph_provider,
            connector_id,
            PermissionModel.APP_LEVEL.value,
            context="TC-SYNC-001",
        )
        logger.info("TC-SYNC-001 passed: %d records for connector %s", full_count, connector_id)

    @pytest.mark.order(2)
    async def test_tc_incr_001_incremental_sync_new_files(
        self,
        r2_connector: dict[str, Any],
        r2_storage: R2StorageHelper,
        pipeshub_client: PipeshubClient,
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """TC-INCR-001: New objects appear as new records; existing ones are untouched."""
        connector_id = r2_connector["connector_id"]
        bucket_name = r2_connector["bucket_name"]

        before_count = await settle_record_baseline(pipeshub_client, graph_provider, connector_id)
        # Under this run's folder: the connector syncs only that folder.
        new_files = {f"{r2_connector['folder']}{k}": v for k, v in unique_incremental_csv_files().items()}
        new_names = record_names_from_keys(new_files)
        for object_key, file_bytes in new_files.items():
            r2_storage.upload_object(bucket_name, object_key, file_bytes, content_type="text/csv")

        after_count = await sync_until_names_visible(pipeshub_client, graph_provider, connector_id, new_names)
        await assert_incremental_new_files(
            graph_provider,
            connector_id,
            before_count=before_count,
            after_count=after_count,
            new_names=new_names,
        )
        logger.info(
            "TC-INCR-001 passed: before=%d, after=%d, new=%s (connector %s)",
            before_count, after_count, new_names, connector_id,
        )

    @pytest.mark.order(3)
    async def test_tc_update_001_content_change_detection(
        self,
        r2_connector: dict[str, Any],
        r2_storage: R2StorageHelper,
        pipeshub_client: PipeshubClient,
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """TC-UPDATE-001: Overwriting an object updates it in place.

        The record count must not move (a second record for the same object is a
        duplicate), and the version must rise (an unchanged one means the change
        was never picked up).
        """
        connector_id = r2_connector["connector_id"]
        bucket_name = r2_connector["bucket_name"]
        target_key = r2_connector["rename_source_key"]
        target_name = r2_connector["rename_source_name"]

        before_count = await settle_record_baseline(pipeshub_client, graph_provider, connector_id)
        before_record = await graph_provider.get_record_by_name(connector_id, target_name)
        assert before_record is not None, f"TC-UPDATE-001: {target_name} is not in the graph before the change"
        before_version = before_record.get("version")

        r2_storage.overwrite_object(bucket_name, target_key, b"col_a,col_b\nupdated,content\n", content_type="text/csv")

        after_count = await sync_until_names_visible(pipeshub_client, graph_provider, connector_id, [target_name])
        assert after_count == before_count, (
            f"TC-UPDATE-001: record count changed from {before_count} to {after_count} after overwriting "
            "one object. An update must not create a second record for the same object."
        )
        after_record = await graph_provider.get_record_by_name(connector_id, target_name)
        assert after_record is not None, f"TC-UPDATE-001: {target_name} disappeared from the graph after the change"
        after_version = after_record.get("version")
        assert isinstance(before_version, int) and isinstance(after_version, int), (
            f"TC-UPDATE-001: version should be an int on both reads, got {before_version!r} then {after_version!r}"
        )
        assert after_version > before_version, (
            f"TC-UPDATE-001: version went from {before_version} to {after_version} after the content "
            "changed; it must increase."
        )
        await graph_provider.assert_no_orphan_records(connector_id)
        logger.info("TC-UPDATE-001 passed: %s updated in place, count stable at %d", target_name, after_count)
