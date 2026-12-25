# pyright: ignore-file

"""
S3 Connector – Integration Tests
==================================

Tests receive a fully set-up connector via the ``s3_connector`` fixture
(defined in conftest.py), which handles:
  - Constructor: container creation, sample data upload, connector creation, full sync
  - Destructor:  connector disable/delete + graph cleanup, container deletion

Test cases:
  TC-SYNC-001   — Full sync + graph validation
  TC-INCR-001   — Incremental sync (upload new files, verify new + old unchanged)
  TC-UPDATE-001 — Content change detection (overwrite blob, verify update in place)
  TC-RENAME-001 — Rename detection (old name gone, new name present)
  TC-MOVE-001   — Move detection (file path reflects new prefix under same container group)
  TC-DELETE-001 — Delete at the source (the record goes to the trash and nobody reaches it)
  TC-FILTER-DATE-001 — Narrowing the modified date filter removes older records
"""

import logging
import sys
import uuid
from pathlib import Path
from typing import Any, Dict

import pytest

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]  # noqa: E402
from helper.graph_provider import GraphProviderProtocol  # noqa: E402
from app.config.constants.arangodb import PermissionModel  # noqa: E402
from helper.assertions import (  # noqa: E402
    assert_app_level_permissions,
    assert_permission_model,
)
from helper.graph_provider_utils import (  # noqa: E402
    apply_filter_full_sync,
    async_poll_until,
    async_wait_for_stable_record_count,
    wait_until_graph_condition,
)
from helper.storage_incremental import (  # noqa: E402
    assert_incremental_new_files,
    record_names_from_keys,
    settle_record_baseline,
    sync_until_names_visible,
    unique_incremental_csv_files,
    wait_for_record_reindex,
)
from connectors.s3.s3_storage_helper import (  # type: ignore[import-not-found]  # noqa: E402
    S3StorageHelper,
)
from helper.run_folder import folder_filter  # noqa: E402
from helper.source_removal import assert_hidden, assert_in_trash, assert_reachable  # noqa: E402
from helper.vector_store import VectorStoreProbe  # noqa: E402

logger = logging.getLogger("s3-lifecycle-test")


@pytest.mark.integration
@pytest.mark.s3
@pytest.mark.asyncio(loop_scope="session")
class TestS3Connector:
    """Integration tests for the S3 connector (constructor/destructor in conftest)."""

    # ------------------------------------------------------------------ #
    # TC-SYNC-001 — Full sync + graph validation
    # ------------------------------------------------------------------ #
    @pytest.mark.order(1)
    async def test_tc_sync_001_full_sync_graph_validation(
        self,
        s3_connector: Dict[str, Any],
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """
        TC-SYNC-001: After full sync, validate the graph thoroughly.
        """
        connector_id = s3_connector["connector_id"]
        uploaded = s3_connector["uploaded_count"]
        full_count = s3_connector["full_sync_count"]

        await graph_provider.assert_min_records(connector_id, uploaded)

        await graph_provider.assert_record_groups_and_edges(
            connector_id,
            min_groups=1,
            min_record_edges=max(1, full_count - 1),
        )

        await graph_provider.assert_app_record_group_edges(connector_id, min_edges=1)
        await graph_provider.assert_no_orphan_records(connector_id)

        known_name = s3_connector.get("rename_source_name")
        if known_name:
            await graph_provider.assert_record_paths_or_names_contain(
                connector_id, [known_name]
            )

        await assert_permission_model(
            graph_provider, connector_id, PermissionModel.APP_LEVEL.value,
            context="TC-SYNC-001",
        )
        await assert_app_level_permissions(
            graph_provider, connector_id, full_count, context="TC-SYNC-001",
        )

        summary = await graph_provider.graph_summary(connector_id)
        logger.info("Graph summary after full sync: %s (connector %s)", summary, connector_id)

    # ------------------------------------------------------------------ #
    # TC-INCR-001 — Incremental sync (new files)
    # ------------------------------------------------------------------ #
    @pytest.mark.order(2)
    async def test_tc_incr_001_incremental_sync_new_files(
        self,
        s3_connector: Dict[str, Any],
        s3_storage: S3StorageHelper,
        pipeshub_client: PipeshubClient,
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """
        TC-INCR-001: Upload new files, run incremental sync, verify:
        - New files appear as new Records in the graph
        - Existing record count is stable (old records unchanged)
        """
        connector_id = s3_connector["connector_id"]
        bucket_name = s3_connector["bucket_name"]

        before_count = await settle_record_baseline(
            pipeshub_client, graph_provider, connector_id
        )
        # Under this run's folder: the connector syncs only that folder.
        new_files = {f"{s3_connector['folder']}{k}": v for k, v in unique_incremental_csv_files().items()}
        new_names = record_names_from_keys(new_files)
        for blob_key, file_bytes in new_files.items():
            s3_storage.upload_object(
                bucket_name, blob_key, file_bytes, content_type="text/csv"
            )
        logger.info(
            "Uploaded %d new files for incremental sync (connector %s): %s",
            len(new_files), connector_id, new_names,
        )

        after_count = await sync_until_names_visible(
            pipeshub_client, graph_provider, connector_id, new_names
        )
        await assert_incremental_new_files(
            graph_provider,
            connector_id,
            before_count=before_count,
            after_count=after_count,
            new_names=new_names,
        )

        s3_connector["incr_sync_count"] = after_count
        logger.info(
            "TC-INCR-001 passed: before=%d, after=%d, new=%s (connector %s)",
            before_count, after_count, new_names, connector_id,
        )

    # ------------------------------------------------------------------ #
    # TC-UPDATE-001 — Content change detection
    # ------------------------------------------------------------------ #
    @pytest.mark.order(3)
    async def test_tc_update_001_content_change_detection(
        self,
        s3_connector: Dict[str, Any],
        s3_storage: S3StorageHelper,
        pipeshub_client: PipeshubClient,
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """
        TC-UPDATE-001: Overwrite an existing object with new content. After sync:
        - The Record still exists (updated in place)
        - Record count is unchanged
        - ETag changes
        """
        connector_id = s3_connector["connector_id"]
        bucket_name = s3_connector["bucket_name"]
        update_key = s3_connector["update_target_key"]
        update_name = s3_connector["update_target_name"]

        await async_wait_for_stable_record_count(graph_provider, connector_id)
        before_count = await graph_provider.count_records(connector_id)

        # The etag check below proves the *object* changed. This proves the
        # *record* was re-indexed: the connector derives a new version from the
        # existing record when it updates one, so a version that does not move
        # means the change was never picked up. A stable count alone cannot tell
        # those apart — a connector that ignored the object keeps it stable too.
        before_record = await graph_provider.get_record_by_name(
            connector_id, update_name
        )
        assert before_record is not None, (
            f"TC-UPDATE-001: {update_name} is not in the graph before the update "
            f"(connector {connector_id})"
        )
        before_version = before_record.get("version")
        logger.info(
            "TC-UPDATE-001 baseline: %d records (connector %s)",
            before_count, connector_id,
        )

        pre_meta = s3_storage.get_object_metadata(bucket_name, update_key)
        logger.info(
            "Pre-update metadata for %s: etag=%s (connector %s)",
            update_key, pre_meta.get("etag"), connector_id,
        )

        new_content = f"Updated content at {uuid.uuid4().hex}".encode()
        s3_storage.overwrite_object(
            bucket_name, update_key, new_content, content_type="text/plain"
        )

        post_meta = s3_storage.get_object_metadata(bucket_name, update_key)
        assert post_meta["etag"] != pre_meta["etag"], (
            f"Object ETag should change after overwrite; "
            f"before={pre_meta['etag']}, after={post_meta['etag']} (connector {connector_id})"
        )

        pipeshub_client.toggle_sync(connector_id, enable=False)
        pipeshub_client.wait(3)
        pipeshub_client.toggle_sync(connector_id, enable=True)

        # Wait for the re-index itself. A count-based wait returns on the
        # first poll after an in-place update, which would race the
        # version read below: a connector that is merely slow would look
        # the same as one that ignored the change.
        after_record = await wait_for_record_reindex(
            graph_provider, connector_id, update_name, before_version
        )

        await graph_provider.assert_record_paths_or_names_contain(
            connector_id, [update_name]
        )

        after_count = await graph_provider.count_records(connector_id)
        assert after_count == before_count, (
            f"Record count must be stable after content update; "
            f"before={before_count}, after={after_count} (connector {connector_id})"
        )

        assert after_record.get("version") != before_version, (
            f"TC-UPDATE-001: record version stayed at {before_version} after the "
            f"object content changed, so it was never re-indexed. The ETag and "
            f"count assertions above pass either way (connector {connector_id})"
        )

        logger.info(
            "TC-UPDATE-001 passed: record count stable at %d, "
            "ETag changed %s -> %s (connector %s)",
            after_count, pre_meta["etag"], post_meta["etag"], connector_id,
        )

    # ------------------------------------------------------------------ #
    # TC-RENAME-001 — Rename detection
    # ------------------------------------------------------------------ #
    @pytest.mark.order(4)
    async def test_tc_rename_001_rename_detection(
        self,
        s3_connector: Dict[str, Any],
        s3_storage: S3StorageHelper,
        pipeshub_client: PipeshubClient,
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """
        TC-RENAME-001: Rename an object in S3. After incremental sync:
        - A Record exists for the new name
        - The Record for the old name is gone from the graph
        """
        connector_id = s3_connector["connector_id"]
        bucket_name = s3_connector["bucket_name"]
        old_key = s3_connector["rename_source_key"]
        old_name = Path(old_key).name

        new_name = f"renamed-{old_name}"
        parts = old_key.rsplit("/", 1)
        new_key = f"{parts[0]}/{new_name}" if len(parts) == 2 else new_name

        logger.info(
            "Renaming %s/%s -> %s (connector %s)",
            bucket_name, old_key, new_key, connector_id,
        )

        s3_storage.rename_object(bucket_name, old_key, new_key)

        pipeshub_client.toggle_sync(connector_id, enable=False)
        pipeshub_client.wait(3)
        pipeshub_client.toggle_sync(connector_id, enable=True)

        async def _rename_visible() -> bool:
            return await graph_provider.record_paths_or_names_contain(connector_id, [new_name])

        await wait_until_graph_condition(
            connector_id,
            check=_rename_visible,
            timeout=120,
            poll_interval=10,
            description="rename sync",
        )

        await graph_provider.assert_record_paths_or_names_contain(connector_id, [new_name])
        await graph_provider.assert_record_not_exists(connector_id, old_name)

        s3_connector["move_source_key"] = new_key
        s3_connector["move_source_name"] = new_name
        logger.info(
            "TC-RENAME-001 passed: '%s' -> '%s', old name absent (connector %s)",
            old_name, new_name, connector_id,
        )

    # ------------------------------------------------------------------ #
    # TC-MOVE-001 — Move detection (same bucket)
    # ------------------------------------------------------------------ #
    @pytest.mark.order(5)
    async def test_tc_move_001_move_detection(
        self,
        s3_connector: Dict[str, Any],
        s3_storage: S3StorageHelper,
        pipeshub_client: PipeshubClient,
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """
        TC-MOVE-001: Move an object to a different prefix. After sync:
        - Record exists at the new path (File.path includes the new prefix)

        Object-store connectors use one RecordGroup per bucket; folder prefixes are paths,
        not additional RecordGroups.
        """
        connector_id = s3_connector["connector_id"]
        bucket_name = s3_connector["bucket_name"]
        old_key = s3_connector["move_source_key"]
        move_name = s3_connector["move_source_name"]

        new_prefix = "moved-folder"
        new_key = f"{s3_connector['folder']}{new_prefix}/{move_name}"

        logger.info(
            "Moving %s/%s -> %s (connector %s)",
            bucket_name, old_key, new_key, connector_id,
        )

        s3_storage.move_object(bucket_name, old_key, new_key)

        pipeshub_client.toggle_sync(connector_id, enable=False)
        pipeshub_client.wait(3)
        pipeshub_client.toggle_sync(connector_id, enable=True)

        async def _move_visible() -> bool:
            return await graph_provider.record_name_path_contains(
                connector_id, move_name, new_prefix
            )

        await wait_until_graph_condition(
            connector_id,
            check=_move_visible,
            timeout=120,
            poll_interval=10,
            description="move sync",
        )

        assert await graph_provider.record_name_path_contains(
            connector_id, move_name, new_prefix
        ), (
            f"Expected File.path for {move_name!r} to contain {new_prefix!r} "
            f"(connector {connector_id})"
        )

        logger.info(
            "TC-MOVE-001 passed: file at new path under %s/ (connector %s)",
            new_prefix, connector_id,
        )

    # ------------------------------------------------------------------ #
    # TC-KEYS-001 — Keys with %, + and spaces download (PP-98)
    # ------------------------------------------------------------------ #
    @pytest.mark.order(6)
    async def test_tc_keys_001_special_character_keys_stream(
        self,
        s3_connector: Dict[str, Any],
        s3_storage: S3StorageHelper,
        pipeshub_client: PipeshubClient,
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """
        TC-KEYS-001: Objects whose keys hold ``%XX``, ``+`` and spaces sync and
        stream back byte for byte. The signed URL used to decode the stored key
        and named another object, so these returned 404.
        """
        connector_id = s3_connector["connector_id"]
        bucket_name = s3_connector["bucket_name"]
        tag = uuid.uuid4().hex[:8]
        files = {
            f"{s3_connector['folder']}keys-{tag}/100%25 {name}": f"{name} {tag}".encode()
            for name in ("a+b.txt", "a%20b.txt")
        }
        for key, body in files.items():
            s3_storage.upload_object(bucket_name, key, body, content_type="text/plain")

        await sync_until_names_visible(
            pipeshub_client, graph_provider, connector_id, record_names_from_keys(files)
        )

        for key, body in files.items():
            record = await graph_provider.get_record_by_external_id(connector_id, f"{bucket_name}/{key}")
            assert record is not None, f"No record for {key!r} (connector {connector_id})"
            resp = pipeshub_client.request("GET", f"/api/v1/knowledgeBase/stream/record/{record.id}")
            assert resp.status_code == 200, f"Streaming {key!r}: {resp.status_code} {resp.text[:300]}"
            assert resp.content == body, f"Streaming {key!r} returned other bytes"

        logger.info("TC-KEYS-001 passed: %d special-character keys stream (connector %s)", len(files), connector_id)

    # ------------------------------------------------------------------ #
    # TC-MOVE-002 — A move keeps the record's indexed content (PP-116)
    # ------------------------------------------------------------------ #
    @pytest.mark.order(7)
    async def test_tc_move_002_move_keeps_indexed_content(
        self,
        s3_connector: Dict[str, Any],
        s3_storage: S3StorageHelper,
        pipeshub_client: PipeshubClient,
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """
        TC-MOVE-002: Renaming a prefix moves each object in place. The record keeps
        its id, virtual record and indexing status; it is not queued for indexing again.
        """
        connector_id = s3_connector["connector_id"]
        bucket_name = s3_connector["bucket_name"]
        tag = uuid.uuid4().hex[:8]
        name = f"keep-{tag}.txt"
        old_key = f"{s3_connector['folder']}move-from-{tag}/{name}"
        new_key = f"{s3_connector['folder']}move-to-{tag}/{name}"
        s3_storage.upload_object(bucket_name, old_key, f"unchanged {tag}".encode(), content_type="text/plain")
        await sync_until_names_visible(pipeshub_client, graph_provider, connector_id, [name])
        before = await graph_provider.get_record_by_name(connector_id, name)
        assert before is not None

        s3_storage.move_object(bucket_name, old_key, new_key)

        async def _moved() -> bool:
            return await graph_provider.record_name_path_contains(connector_id, name, f"move-to-{tag}")

        pipeshub_client.toggle_sync(connector_id, enable=False)
        pipeshub_client.wait(3)
        pipeshub_client.toggle_sync(connector_id, enable=True)
        await wait_until_graph_condition(
            connector_id, check=_moved, timeout=120, poll_interval=10, description="move sync",
        )

        after = await graph_provider.get_record_by_name(connector_id, name)
        assert (after.get("_key") or after.get("id")) == (before.get("_key") or before.get("id")), (
            "A move must reuse the record, not create a new one"
        )
        assert after.get("virtualRecordId") == before.get("virtualRecordId")
        if before.get("indexingStatus") == "COMPLETED":
            assert after.get("indexingStatus") == "COMPLETED", "A move without a content change was indexed again"
        logger.info("TC-MOVE-002 passed: %s moved in place (connector %s)", name, connector_id)

    # ------------------------------------------------------------------ #
    # TC-DELETE-001 — Delete at the source
    # ------------------------------------------------------------------ #
    @pytest.mark.order(8)
    async def test_tc_delete_001_deleted_object_leaves_the_index(
        self,
        s3_connector: Dict[str, Any],
        s3_storage: S3StorageHelper,
        pipeshub_client: PipeshubClient,
        graph_provider: GraphProviderProtocol,
        vector_store: VectorStoreProbe,
    ) -> None:
        """
        TC-DELETE-001: Delete an object in S3. After sync:
        - Its Record is in the trash
        - The person who found and opened it before no longer does either (PP-103)
        - The other records stay
        """
        connector_id = s3_connector["connector_id"]
        bucket_name = s3_connector["bucket_name"]

        used = {s3_connector["update_target_key"], s3_connector["move_source_key"]}
        keys = [k for k in s3_storage.list_objects(bucket_name, prefix=s3_connector["folder"]) if not k.endswith("/")]
        names = [Path(k).name for k in keys]
        parents = [Path(k).parent for k in keys]
        # A unique name, so the lookup by name finds this record; a sibling, so its folder record stays.
        candidates = sorted(
            k for k in keys
            if k not in used and names.count(Path(k).name) == 1 and parents.count(Path(k).parent) > 1
        )
        assert candidates, f"TC-DELETE-001: no object left to delete (connector {connector_id})"
        delete_key = next((k for k in candidates if k.endswith((".txt", ".csv", ".md"))), candidates[0])
        delete_name = Path(delete_key).name

        async def _indexed() -> tuple[Dict[str, Any], str] | None:
            record = await graph_provider.get_record_by_name(connector_id, delete_name)
            vrid = (record or {}).get("virtualRecordId")
            text = max(await vector_store.content_texts(vrid), key=len, default="") if vrid else ""
            return (record, text) if text else None

        record, text = await async_poll_until(_indexed, timeout=300, interval=10, description=f"{delete_name} indexed")
        record_id = record.get("_key") or record["id"]
        ask = {
            "record_id": record_id, "virtual_record_id": record["virtualRecordId"], "query": text, "what": delete_name,
        }
        # A delete test that starts with a file nobody can find proves nothing about hiding it.
        await assert_reachable(pipeshub_client, connector_id, **ask)
        await async_wait_for_stable_record_count(graph_provider, connector_id)
        before_count = await graph_provider.count_records(connector_id)

        s3_storage.delete_object(bucket_name, delete_key)
        pipeshub_client.toggle_sync(connector_id, enable=False)
        pipeshub_client.wait(3)
        pipeshub_client.toggle_sync(connector_id, enable=True)

        async def _gone() -> bool:
            return await graph_provider.get_record_by_name(connector_id, delete_name) is None

        await wait_until_graph_condition(
            connector_id, check=_gone, timeout=180, poll_interval=10, description="delete sync",
        )

        await assert_in_trash(graph_provider, record_id, delete_name)
        await assert_hidden(pipeshub_client, connector_id, **ask)
        after_count = await graph_provider.count_records(connector_id)
        assert after_count == before_count - 1, (
            f"TC-DELETE-001: only {delete_name} should leave the graph; "
            f"before={before_count}, after={after_count} (connector {connector_id})"
        )
        logger.info("TC-DELETE-001 passed: %s in the trash and hidden (connector %s)", delete_name, connector_id)

    # ------------------------------------------------------------------ #
    # TC-FILTER-DATE-001 — Narrowing the modified date filter (PP-118)
    # ------------------------------------------------------------------ #
    @pytest.mark.order(9)
    async def test_tc_filter_date_001_modified_filter_removes_older_records(
        self,
        s3_connector: Dict[str, Any],
        s3_storage: S3StorageHelper,
        pipeshub_client: PipeshubClient,
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """
        TC-FILTER-DATE-001: Set Modified "is after" a time between two objects. After the sync:
        - The older object's Record is gone
        - The newer object's Record stays
        """
        connector_id = s3_connector["connector_id"]
        bucket_name = s3_connector["bucket_name"]
        folder = s3_connector["folder"]
        old_key, old_name = s3_connector["update_target_key"], s3_connector["update_target_name"]
        assert await graph_provider.get_record_by_name(connector_id, old_name) is not None

        new_key = f"{folder}date-filter-{uuid.uuid4().hex[:8]}.txt"
        new_name = Path(new_key).name
        pipeshub_client.wait(5)
        s3_storage.upload_object(bucket_name, new_key, f"Newer than the cutoff {uuid.uuid4().hex}".encode(), "text/plain")
        # The cutoff comes from S3's own clock, so skew between this host and S3 cannot move it.
        old_ms = int(s3_storage.get_object_metadata(bucket_name, old_key)["last_modified"].timestamp() * 1000)
        new_ms = int(s3_storage.get_object_metadata(bucket_name, new_key)["last_modified"].timestamp() * 1000)
        assert new_ms - old_ms >= 2000, f"TC-FILTER-DATE-001: objects too close in time ({old_ms}, {new_ms})"
        cutoff_ms = (old_ms + new_ms) // 2

        filters = folder_filter(folder)
        filters["sync"]["values"]["modified"] = {
            "operator": "is_after", "type": "datetime", "value": {"start": cutoff_ms, "end": None},
        }
        await apply_filter_full_sync(pipeshub_client, graph_provider, connector_id, filters)

        async def _narrowed() -> bool:
            return (
                await graph_provider.get_record_by_name(connector_id, old_name) is None
                and await graph_provider.get_record_by_name(connector_id, new_name) is not None
            )

        await wait_until_graph_condition(
            connector_id, check=_narrowed, timeout=180, poll_interval=10, description="date filter sync",
        )
        await graph_provider.assert_record_not_exists(connector_id, old_name)
        logger.info("TC-FILTER-DATE-001 passed: %s removed, %s kept (connector %s)", old_name, new_name, connector_id)
