"""Tests for StorageCleanupHelper (Phase 3 + 4) and the processor wiring
in DataSourceEntitiesProcessor.on_record_deleted and on_records_moved.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.core.base.data_processor.storage_cleanup import StorageCleanupHelper
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.config.constants.arangodb import (
    Connectors as ConnectorsEnum,
    OriginTypes,
)
from app.config.constants.service import Routes
from app.models.entities import FileRecord, RecordType
from app.services.graph_db.common.record_visibility import RecordVisibility


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_graph_provider():
    gp = AsyncMock()
    gp.get_records_by_virtual_record_id = AsyncMock(return_value=[])
    gp.get_document = AsyncMock(return_value=None)
    gp.delete_document = AsyncMock()
    gp.get_record_group_by_id = AsyncMock(return_value=None)
    gp.get_record_group_path = AsyncMock(return_value=[])
    gp.get_record_path = AsyncMock(return_value=None)
    gp.get_record_path_segments = AsyncMock(return_value=[])
    return gp


def _make_config_service():
    cs = AsyncMock()
    cs.get_config = AsyncMock(
        side_effect=[
            {"scopedJwtSecret": "secret"},
            {"cm": {"endpoint": "http://localhost:3001"}},
        ]
    )
    return cs


def _make_cleanup(*, graph_provider=None, config_service=None):
    return StorageCleanupHelper(
        logger=MagicMock(),
        graph_provider=graph_provider or _make_graph_provider(),
        config_service=config_service or _make_config_service(),
    )


def _make_processor():
    logger = MagicMock()
    data_store_provider = MagicMock()
    config_service = AsyncMock()
    proc = DataSourceEntitiesProcessor(logger, data_store_provider, config_service)
    proc.org_id = "org-1"
    proc.messaging_producer = AsyncMock()
    return proc


def _make_tx_store():
    tx_store = AsyncMock()
    tx_store.get_record_by_external_id = AsyncMock(return_value=None)
    tx_store.batch_upsert_records = AsyncMock()
    tx_store.batch_create_edges = AsyncMock()
    tx_store.get_record_group_by_external_id = AsyncMock(return_value=None)
    tx_store.batch_upsert_record_groups = AsyncMock()
    tx_store.create_record_group_relation = AsyncMock()
    tx_store.create_record_relation = AsyncMock()
    tx_store.get_record_by_key = AsyncMock(return_value=None)
    tx_store.batch_upsert_nodes = AsyncMock()
    tx_store.get_user_by_email = AsyncMock(return_value=None)
    tx_store.get_user_group_by_external_id = AsyncMock(return_value=None)
    tx_store.get_all_orgs = AsyncMock(return_value=[{"_key": "org-1", "id": "org-1"}])
    tx_store.delete_edges_to = AsyncMock(return_value=0)
    tx_store.delete_edges_from = AsyncMock(return_value=0)
    tx_store.delete_parent_child_edge_to_record = AsyncMock()
    tx_store.delete_edge = AsyncMock(return_value=True)
    tx_store.get_edge = AsyncMock(return_value=None)
    tx_store.create_inherit_permissions_relation_record_group = AsyncMock()
    tx_store.delete_inherit_permissions_relation_record_group = AsyncMock()
    tx_store.delete_edges_by_relationship_types = AsyncMock(return_value=0)
    tx_store.batch_create_entity_relations = AsyncMock()
    tx_store.get_edges_from_node = AsyncMock(return_value=[])
    tx_store.delete_record_by_key = AsyncMock()
    tx_store.get_app_role_by_external_id = AsyncMock(return_value=None)
    tx_store.batch_upsert_app_users = AsyncMock()
    tx_store.batch_upsert_user_groups = AsyncMock()
    tx_store.batch_upsert_app_roles = AsyncMock()
    tx_store.get_users = AsyncMock(return_value=[])
    tx_store.get_app_users = AsyncMock(return_value=[])
    tx_store.delete_user_group_by_id = AsyncMock()
    tx_store.delete_nodes_and_edges = AsyncMock()
    tx_store.get_app_creator_user = AsyncMock(return_value=None)
    tx_store.create_record_groups_relation = AsyncMock()
    tx_store.get_edges_to_node = AsyncMock(return_value=[])
    tx_store.batch_upsert_record_relations = AsyncMock()
    return tx_store


@pytest.fixture
def mock_graph_provider():
    return _make_graph_provider()


@pytest.fixture
def mock_config_service():
    return _make_config_service()


@pytest.fixture
def helper(mock_graph_provider, mock_config_service):
    return _make_cleanup(
        graph_provider=mock_graph_provider, config_service=mock_config_service
    )


def _make_ctx(tx_store):
    ctx = AsyncMock()
    ctx.__aenter__ = AsyncMock(return_value=tx_store)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx


def _make_record(**overrides):
    defaults = {
        "org_id": "org-1",
        "external_record_id": "ext-1",
        "record_name": "test_file.txt",
        "origin": OriginTypes.CONNECTOR.value,
        "connector_name": ConnectorsEnum.GOOGLE_MAIL,
        "connector_id": "conn-1",
        "record_type": RecordType.FILE,
        "version": 1,
        "mime_type": "text/plain",
        "source_created_at": 1000,
        "source_updated_at": 2000,
    }
    defaults.update(overrides)
    return FileRecord(
        is_file=True,
        extension="txt",
        size_in_bytes=100,
        weburl="https://example.com",
        **defaults,
    )


# ---------------------------------------------------------------------------
# Shared aiohttp mocking helpers (used by TestMoveRecordTree below).
# ---------------------------------------------------------------------------


def _resp(status=200, text_value="", json_value=None):
    r = AsyncMock()
    r.status = status
    r.text = AsyncMock(return_value=text_value)
    r.json = AsyncMock(return_value=json_value)
    r.__aenter__ = AsyncMock(return_value=r)
    r.__aexit__ = AsyncMock(return_value=False)
    return r


def _mock_session(*, delete_resp=None, post_resp=None, get_resp=None):
    session = AsyncMock()
    if delete_resp is not None:
        session.delete = MagicMock(return_value=delete_resp)
    if post_resp is not None:
        session.post = MagicMock(return_value=post_resp)
    if get_resp is not None:
        session.get = MagicMock(return_value=get_resp)
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    return session


# ---------------------------------------------------------------------------
# TestBuildRecordPath -- unified path builder for any record type (file or
# folder), replacing build_storage_path/build_folder_path_prefix/
# build_descendant_storage_path.
# ---------------------------------------------------------------------------


class TestBuildRecordPath:
    async def test_uses_graph_traversal_when_available(self, helper, mock_graph_provider):
        mock_graph_provider.get_record_path_segments.return_value = ["p1", "c1"]
        record = SimpleNamespace(connector_id="conn1", id="rec1", record_group_id=None, record_name="c1", virtual_record_id=None)
        path = await helper.build_record_path(record)
        assert path == "records/conn1/p1/c1"

    async def test_file_falls_back_to_flat_vrid_path_on_traversal_failure(self, helper, mock_graph_provider):
        mock_graph_provider.get_record_path_segments.side_effect = Exception("boom")
        record = SimpleNamespace(connector_id="conn1", id="rec1", record_group_id=None, record_name="c1", virtual_record_id="vrid123")
        path = await helper.build_record_path(record)
        assert path == "records/vrid123"

    async def test_folder_returns_none_on_traversal_failure(self, helper, mock_graph_provider):
        mock_graph_provider.get_record_path_segments.side_effect = Exception("boom")
        record = SimpleNamespace(connector_id="conn1", id="rec1", record_group_id=None, record_name="c1", virtual_record_id=None)
        path = await helper.build_record_path(record)
        assert path is None

    async def test_returns_none_without_connector_id_and_no_vrid(self, helper):
        record = SimpleNamespace(connector_id=None, id="rec1", record_group_id=None, record_name="c1", virtual_record_id=None)
        path = await helper.build_record_path(record)
        assert path is None


# ---------------------------------------------------------------------------
# TestBuildRecordGroupPath -- the prefix every record beneath a record group
# (space/project/drive/team-folder) falls under. Pure string construction,
# no graph traversal, so no async/mocking needed beyond the helper fixture.
# ---------------------------------------------------------------------------


class TestBuildRecordGroupPath:
    def test_builds_prefix_from_connector_and_group_name(self, helper):
        assert helper.build_record_group_path("conn1", "My Space") == "records/conn1/My Space"

    def test_sanitizes_group_name(self, helper):
        assert helper.build_record_group_path("conn1", "a/b:c") == "records/conn1/a_b_c"

    def test_returns_none_without_connector_id(self, helper):
        assert helper.build_record_group_path(None, "My Space") is None

    def test_returns_none_without_group_name(self, helper):
        assert helper.build_record_group_path("conn1", None) is None
        assert helper.build_record_group_path("conn1", "") is None


# ---------------------------------------------------------------------------
# TestMoveRecordTree -- replaces move_record_blob; calls Node's path-based
# /internal/move-tree endpoint instead of moving individual documentIds.
# ---------------------------------------------------------------------------


class TestMoveRecordTree:
    async def test_no_op_when_paths_equal(self, helper):
        result = await helper.move_record_tree("org1", "a/b", "a/b")
        assert result == {"moved": 0}
        # no aiohttp session should have been touched -- assert via a patched
        # aiohttp.ClientSession that raises if constructed
        with patch("aiohttp.ClientSession", side_effect=AssertionError("should not be called")):
            await helper.move_record_tree("org1", "a/b", "a/b")

    async def test_posts_old_and_new_path_to_move_tree_endpoint(self, helper, mock_config_service):
        # A bare AsyncMock chain here would make session.post(...) return a
        # coroutine instead of an async context manager (AsyncMock
        # auto-propagates its type to unspecced child attributes) -- use the
        # file's established _mock_session/_resp helpers instead, same as
        # every other HTTP-call test below.
        session = _mock_session(post_resp=_resp(200, json_value={"moved": 1}))
        with patch(
            "app.connectors.core.base.data_processor.storage_cleanup.aiohttp.ClientSession",
            return_value=session,
        ):
            result = await helper.move_record_tree("org1", "a/b", "a/c")
            args, kwargs = session.post.call_args
            assert args[0].endswith(Routes.STORAGE_MOVE_TREE.value)
            assert kwargs["json"] == {"oldPath": "a/b", "newPath": "a/c"}
            assert result == {"moved": 1}

    async def test_passes_virtual_record_id_when_provided(self, helper, mock_config_service):
        session = _mock_session(post_resp=_resp(200, json_value={"moved": 1, "collision": False}))
        with patch(
            "app.connectors.core.base.data_processor.storage_cleanup.aiohttp.ClientSession",
            return_value=session,
        ):
            result = await helper.move_record_tree(
                "org1", "a/b", "a/c", virtual_record_id="vrid123",
            )
            _, kwargs = session.post.call_args
            assert kwargs["json"] == {
                "oldPath": "a/b", "newPath": "a/c",
                "virtualRecordId": "vrid123",
            }
            assert result["collision"] is False

    # [] is "this folder owns nothing here", not "no list": Node must not
    # sweep up a same-named sibling's content when an empty folder moves.
    @pytest.mark.parametrize("vrids", [["v1", "v2"], []])
    async def test_passes_folder_vrids_even_when_empty(self, helper, mock_config_service, vrids):
        session = _mock_session(post_resp=_resp(200, json_value={"moved": 0, "collision": True}))
        with patch(
            "app.connectors.core.base.data_processor.storage_cleanup.aiohttp.ClientSession",
            return_value=session,
        ):
            await helper.move_record_tree("org1", "a/b", "a/c", virtual_record_ids=vrids)
            _, kwargs = session.post.call_args
            assert kwargs["json"] == {"oldPath": "a/b", "newPath": "a/c", "virtualRecordIds": vrids}

    async def test_returns_collision_true_from_endpoint(self, helper, mock_config_service):
        session = _mock_session(post_resp=_resp(200, json_value={"moved": 1, "collision": True}))
        with patch(
            "app.connectors.core.base.data_processor.storage_cleanup.aiohttp.ClientSession",
            return_value=session,
        ):
            result = await helper.move_record_tree(
                "org1", "a/b", "a/c", virtual_record_id="vrid123",
            )
            assert result["collision"] is True


# ---------------------------------------------------------------------------
# TestOnRecordsMovedWithBlobMove (Phase 4 processor wiring)
# ---------------------------------------------------------------------------



def _live_lookup(record) -> AsyncMock:
    """An external-id lookup that finds *record* (live) and nothing in the trash."""

    async def lookup(*_args, visibility=RecordVisibility.ALL, **_kwargs) -> object:
        return None if visibility is RecordVisibility.DELETED else record

    return AsyncMock(side_effect=lookup)


class TestOnRecordsMovedWithBlobMove:
    """NOTE: `new_record` deliberately never carries `virtual_record_id` --
    the path-based move design (`build_record_path`) doesn't consult vrid at
    all. Old/new paths are derived from the graph's parent-child hierarchy
    and handed to `move_record_tree` instead."""

    def _make_old_record(self, record_id="old-rec-1", record_name="old_name.txt",
                          parent_external_record_id="parent-1"):
        r = MagicMock()
        r.id = record_id
        r.external_revision_id = "rev-1"
        r.record_group_id = None
        r.indexing_status = "completed"
        r.is_internal = False
        r.is_placeholder = False
        r.record_name = record_name
        r.parent_external_record_id = parent_external_record_id
        r.to_kafka_record = MagicMock(return_value={})
        return r

    @pytest.mark.asyncio
    async def test_triggers_blob_move_for_moved_records(self):
        """move_record_tree is called with the old and new paths when a
        moved record's name changed."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        old_record = self._make_old_record()
        tx_store.get_record_by_external_id = _live_lookup(old_record)
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_cleanup = MagicMock()
        mock_cleanup.move_record_tree = AsyncMock(return_value={"moved": 1})
        mock_cleanup.build_record_path = AsyncMock(
            side_effect=["records/conn-1/old_name.txt", "records/conn-1/new_name.txt"]
        )
        proc._storage_cleanup = mock_cleanup

        new_record = _make_record(external_record_id="ext-1", record_name="new_name.txt")
        new_record.id = "old-rec-1"
        new_record.parent_external_record_id = "parent-1"

        await proc.on_records_moved([("ext-old", new_record, [])])

        mock_cleanup.move_record_tree.assert_awaited_once()
        call_args = mock_cleanup.move_record_tree.call_args
        assert call_args[0] == (
            "org-1",
            "records/conn-1/old_name.txt",
            "records/conn-1/new_name.txt",
        )

    @pytest.mark.asyncio
    async def test_blob_move_failure_is_non_fatal(self):
        """A move_record_tree exception does not abort the whole operation."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        old_record = self._make_old_record()
        tx_store.get_record_by_external_id = _live_lookup(old_record)
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_cleanup = MagicMock()
        mock_cleanup.move_record_tree = AsyncMock(side_effect=Exception("storage error"))
        mock_cleanup.build_record_path = AsyncMock(
            side_effect=["records/conn-1/old_name.txt", "records/conn-1/new_name.txt"]
        )
        proc._storage_cleanup = mock_cleanup

        new_record = _make_record(external_record_id="ext-1", record_name="new_name.txt")
        new_record.id = "old-rec-1"
        new_record.parent_external_record_id = "parent-1"

        # Must not raise -- _flush_pending_blob_moves swallows per-move errors.
        await proc.on_records_moved([("ext-old", new_record, [])])

        mock_cleanup.move_record_tree.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_move_when_neither_name_nor_parent_changed(self):
        """When old and new agree on name and parent, no move is computed.

        Replaces the old vrid-presence gate (`test_record_with_no_vrid_skips_blob_move`),
        which has no equivalent in the path-based design -- vrid isn't part
        of the move decision at all anymore, only name/parent comparison is.
        """
        proc = _make_processor()
        tx_store = _make_tx_store()
        old_record = self._make_old_record(record_name="same.txt", parent_external_record_id="parent-1")
        tx_store.get_record_by_external_id = _live_lookup(old_record)
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_cleanup = MagicMock()
        mock_cleanup.move_record_tree = AsyncMock(return_value={"moved": 0})
        mock_cleanup.build_record_path = AsyncMock(return_value="records/conn-1/same.txt")
        proc._storage_cleanup = mock_cleanup

        new_record = _make_record(external_record_id="ext-1", record_name="same.txt")
        new_record.id = "old-rec-1"
        new_record.parent_external_record_id = "parent-1"

        await proc.on_records_moved([("ext-old", new_record, [])])

        mock_cleanup.move_record_tree.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_empty_moves_list_is_noop(self):
        """Empty moves list returns without calling any storage methods."""
        proc = _make_processor()
        mock_cleanup = MagicMock()
        mock_cleanup.move_record_tree = AsyncMock(return_value={"moved": 0})
        proc._storage_cleanup = mock_cleanup

        await proc.on_records_moved([])

        mock_cleanup.move_record_tree.assert_not_awaited()


# ---------------------------------------------------------------------------
# TestHandleUpdatedRecordBlobMove (Task 5 processor wiring)
# ---------------------------------------------------------------------------


class TestHandleUpdatedRecordBlobMove:
    """`_handle_updated_record(record, existing_record, tx_store, old_path)`
    takes `old_path` as an explicit parameter -- the caller (`_process_record`
    et al.) computes it from `existing_record` *before* any graph mutation,
    since the parent-child edge gets repointed before this runs. The method
    itself only computes the *new* path, via `build_record_path(record, ...)`.
    There is no vrid anywhere in the path-based design.

    NOTE: a prior version of this class had a
    `test_uses_existing_records_vrid_not_new_records_vrid` regression test for
    an old/new-vrid mixup. That mixup can't happen anymore: `old_path` is
    always supplied explicitly by the caller (never read off `record` or
    `existing_record` internally), and the new path is always computed from
    `record`. That behavior is already exercised by the name/parent-change
    tests below, so the vrid-specific test was removed rather than adapted.
    """

    @pytest.mark.asyncio
    async def test_returns_pending_move_on_name_change(self):
        """When record_name changes, a pending move descriptor is returned (not executed)."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        old_record = _make_record(record_name="old_name.txt", id="rec-1")
        old_record.parent_external_record_id = "parent-1"

        new_record = _make_record(record_name="new_name.txt", id="rec-1")
        new_record.parent_external_record_id = "parent-1"

        mock_cleanup = AsyncMock()
        mock_cleanup.build_record_path = AsyncMock(return_value="records/conn-1/new_name.txt")
        proc._get_storage_cleanup = MagicMock(return_value=mock_cleanup)

        pending_moves = await proc._handle_updated_record(
            new_record, old_record, tx_store, "records/conn-1/old_name.txt"
        )

        assert pending_moves == [
            ("org-1", "records/conn-1/old_name.txt", "records/conn-1/new_name.txt", None)
        ]
        mock_cleanup.move_record_tree.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_returns_pending_move_on_parent_change(self):
        """When parent_external_record_id changes, a pending move descriptor is returned."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        old_record = _make_record(record_name="file.txt", id="rec-1")
        old_record.parent_external_record_id = "old-parent"

        new_record = _make_record(record_name="file.txt", id="rec-1")
        new_record.parent_external_record_id = "new-parent"

        mock_cleanup = AsyncMock()
        mock_cleanup.build_record_path = AsyncMock(return_value="records/conn-1/new-dir/file.txt")
        proc._get_storage_cleanup = MagicMock(return_value=mock_cleanup)

        pending_moves = await proc._handle_updated_record(
            new_record, old_record, tx_store, "records/conn-1/old-dir/file.txt"
        )

        assert pending_moves == [
            ("org-1", "records/conn-1/old-dir/file.txt", "records/conn-1/new-dir/file.txt", None)
        ]
        mock_cleanup.move_record_tree.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_pending_move_when_nothing_changed(self):
        """When neither name nor parent changed, no pending move is returned."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        old_record = _make_record(record_name="file.txt", id="rec-1")
        old_record.parent_external_record_id = "parent-1"

        new_record = _make_record(record_name="file.txt", id="rec-1")
        new_record.parent_external_record_id = "parent-1"

        mock_cleanup = AsyncMock()
        proc._get_storage_cleanup = MagicMock(return_value=mock_cleanup)

        pending_moves = await proc._handle_updated_record(
            new_record, old_record, tx_store, "records/conn-1/file.txt"
        )

        assert pending_moves == []
        mock_cleanup.build_record_path.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_build_record_path_failure_is_non_fatal(self):
        """If build_record_path raises, _handle_updated_record returns an empty list, does not raise."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        old_record = _make_record(record_name="old.txt", id="rec-1")
        old_record.parent_external_record_id = "p1"

        new_record = _make_record(record_name="new.txt", id="rec-1")
        new_record.parent_external_record_id = "p1"

        mock_cleanup = AsyncMock()
        mock_cleanup.build_record_path = AsyncMock(side_effect=Exception("graph error"))
        proc._get_storage_cleanup = MagicMock(return_value=mock_cleanup)

        # Must not raise
        pending_moves = await proc._handle_updated_record(
            new_record, old_record, tx_store, "records/conn-1/old.txt"
        )

        assert pending_moves == []
        tx_store.batch_upsert_records.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_pending_move_when_old_path_is_none(self):
        """When the caller couldn't determine an old path for existing_record,
        no pending move is returned even though the name changed.

        This is the path-based equivalent of the old 'no vrid' gate: `None`
        is exactly what a caller passes when it couldn't resolve a path for
        existing_record (see `build_record_path`'s None-return cases).
        """
        proc = _make_processor()
        tx_store = _make_tx_store()

        old_record = _make_record(record_name="old.txt", id="rec-1")
        old_record.parent_external_record_id = "p1"

        new_record = _make_record(record_name="new.txt", id="rec-1")
        new_record.parent_external_record_id = "p1"

        mock_cleanup = AsyncMock()
        proc._get_storage_cleanup = MagicMock(return_value=mock_cleanup)

        pending_moves = await proc._handle_updated_record(
            new_record, old_record, tx_store, None
        )

        assert pending_moves == []
        mock_cleanup.build_record_path.assert_not_awaited()


# ---------------------------------------------------------------------------
# TestDeferredBlobMoveFlushing (transaction-ordering fix)
# ---------------------------------------------------------------------------


class TestDeferredBlobMoveFlushing:
    @pytest.mark.asyncio
    async def test_on_new_records_flushes_after_transaction_commits(self):
        """move_record_tree is only awaited after the async-with block exits."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        old_record = _make_record(record_name="old.txt", id="rec-1", external_record_id="ext-1")
        old_record.parent_external_record_id = "p1"
        old_record.external_revision_id = "rev-1"
        tx_store.get_record_by_external_id = AsyncMock(return_value=old_record)

        new_record = _make_record(record_name="new.txt", id="rec-1", external_record_id="ext-1")
        new_record.parent_external_record_id = "p1"
        new_record.external_revision_id = "rev-2"
        new_record.is_internal = False

        mock_cleanup = AsyncMock()
        # First call computes old_path (for existing_record, before the
        # parent-child edge is repointed); second computes new_path (for the
        # incoming record, inside _handle_updated_record).
        mock_cleanup.build_record_path = AsyncMock(
            side_effect=["records/conn-1/old.txt", "records/conn-1/new.txt"]
        )
        call_order = []

        def _side_effect(*a, **kw):
            call_order.append("move_record_tree")
            return {"moved": 1}

        mock_cleanup.move_record_tree = AsyncMock(side_effect=_side_effect)
        proc._get_storage_cleanup = MagicMock(return_value=mock_cleanup)

        ctx = _make_ctx(tx_store)

        async def _aexit(*args):
            call_order.append("transaction_exit")
            return False
        ctx.__aexit__ = _aexit
        proc.data_store_provider.transaction.return_value = ctx

        await proc.on_new_records([(new_record, [])])

        assert call_order == ["transaction_exit", "move_record_tree"]

    @pytest.mark.asyncio
    async def test_batch_failure_prevents_any_blob_move(self):
        """If a later record in the batch fails, no blob move fires for the batch."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_cleanup = AsyncMock()
        mock_cleanup.build_record_path = AsyncMock(return_value="records/conn-1/new_name.txt")
        proc._get_storage_cleanup = MagicMock(return_value=mock_cleanup)

        old_record_1 = _make_record(record_name="old_name.txt", id="rec-1", external_record_id="ext-1")
        old_record_1.parent_external_record_id = "parent-1"
        old_record_1.external_revision_id = "rev-1"

        new_record_1 = _make_record(record_name="new_name.txt", id="rec-1", external_record_id="ext-1")
        new_record_1.parent_external_record_id = "parent-1"
        new_record_1.external_revision_id = "rev-2"

        new_record_2 = _make_record(record_name="second.txt", id="rec-2", external_record_id="ext-2")

        async def _get_by_external_id(connector_id, external_id):
            if external_id == "ext-1":
                return old_record_1
            raise Exception("DB error on second record")

        tx_store.get_record_by_external_id = _get_by_external_id

        with pytest.raises(Exception, match="DB error on second record"):
            await proc.on_new_records([(new_record_1, []), (new_record_2, [])])

        mock_cleanup.move_record_tree.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_on_record_metadata_update_flushes_after_transaction(self):
        """on_record_metadata_update flushes pending moves after its transaction exits."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        old_record = _make_record(record_name="old.txt", id="rec-1", external_record_id="ext-1")
        old_record.parent_external_record_id = "p1"
        old_record.external_revision_id = "rev-1"
        tx_store.get_record_by_external_id = AsyncMock(return_value=old_record)

        new_record = _make_record(record_name="new.txt", id="rec-1", external_record_id="ext-1")
        new_record.parent_external_record_id = "p1"
        new_record.external_revision_id = "rev-2"

        mock_cleanup = AsyncMock()
        mock_cleanup.move_record_tree = AsyncMock(return_value={"moved": 1})
        mock_cleanup.build_record_path = AsyncMock(
            side_effect=["records/conn-1/old.txt", "records/conn-1/new.txt"]
        )
        proc._get_storage_cleanup = MagicMock(return_value=mock_cleanup)
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        await proc.on_record_metadata_update(new_record)

        assert mock_cleanup.move_record_tree.await_count >= 1

    @pytest.mark.asyncio
    async def test_flush_executes_all_moves_sequentially(self):
        """Flush executes moves sequentially (parent-first ordering requires it)."""
        proc = _make_processor()

        call_order: list[str] = []

        async def _tracked_move(*args, **kwargs) -> dict:
            call_order.append(args[1])  # old_path
            return {"moved": 1}

        mock_cleanup = AsyncMock()
        mock_cleanup.move_record_tree = AsyncMock(side_effect=_tracked_move)
        proc._get_storage_cleanup = MagicMock(return_value=mock_cleanup)

        pending_moves: list[tuple] = [
            ("org-1", f"records/conn-1/old-{i}.txt", f"records/conn-1/new-{i}.txt", None)
            for i in range(50)
        ]

        await proc._flush_pending_blob_moves(pending_moves)

        assert mock_cleanup.move_record_tree.await_count == 50
        assert len(call_order) == 50


# ---------------------------------------------------------------------------
# delete_connector_storage
# ---------------------------------------------------------------------------


class TestDeleteConnectorStorage:
    @pytest.mark.asyncio
    async def test_successful_delete_returns_count(self):
        """Happy path: DELETE returns 200 with deleted count."""
        cleanup = _make_cleanup()

        resp_ctx = AsyncMock()
        resp_ctx.status = 200
        resp_ctx.json = AsyncMock(return_value={"deleted": 5})
        resp_ctx.__aenter__ = AsyncMock(return_value=resp_ctx)
        resp_ctx.__aexit__ = AsyncMock(return_value=False)

        session = AsyncMock()
        session.delete = MagicMock(return_value=resp_ctx)
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)

        with patch("app.connectors.core.base.data_processor.storage_cleanup.aiohttp.ClientSession", return_value=session):
            result = await cleanup.delete_connector_storage("org-1", "conn-1")

        assert result == 5

    @pytest.mark.asyncio
    async def test_delete_non_200_raises(self):
        """Non-200 response raises an exception."""
        cleanup = _make_cleanup()

        resp_ctx = AsyncMock()
        resp_ctx.status = 500
        resp_ctx.text = AsyncMock(return_value="Internal Server Error")
        resp_ctx.__aenter__ = AsyncMock(return_value=resp_ctx)
        resp_ctx.__aexit__ = AsyncMock(return_value=False)

        session = AsyncMock()
        session.delete = MagicMock(return_value=resp_ctx)
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)

        with patch("app.connectors.core.base.data_processor.storage_cleanup.aiohttp.ClientSession", return_value=session):
            with pytest.raises(Exception, match="Connector storage delete failed"):
                await cleanup.delete_connector_storage("org-1", "conn-1")

    @pytest.mark.asyncio
    async def test_delete_zero_count(self):
        """Connector with no storage docs returns 0."""
        cleanup = _make_cleanup()

        resp_ctx = AsyncMock()
        resp_ctx.status = 200
        resp_ctx.json = AsyncMock(return_value={"deleted": 0})
        resp_ctx.__aenter__ = AsyncMock(return_value=resp_ctx)
        resp_ctx.__aexit__ = AsyncMock(return_value=False)

        session = AsyncMock()
        session.delete = MagicMock(return_value=resp_ctx)
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)

        with patch("app.connectors.core.base.data_processor.storage_cleanup.aiohttp.ClientSession", return_value=session):
            result = await cleanup.delete_connector_storage("org-1", "conn-1")

        assert result == 0


# ---------------------------------------------------------------------------
# _get_auth_headers_and_endpoint — error paths
# ---------------------------------------------------------------------------


class TestGetAuthHeadersAndEndpoint:
    @pytest.mark.asyncio
    async def test_missing_jwt_secret_raises_value_error(self):
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(
            side_effect=[
                {"scopedJwtSecret": ""},
                {"cm": {"endpoint": "http://localhost:3001"}},
            ]
        )
        cleanup = _make_cleanup(config_service=config_service)
        with pytest.raises(ValueError, match="Missing scoped JWT secret"):
            await cleanup._get_auth_headers_and_endpoint("org-1")

    @pytest.mark.asyncio
    async def test_missing_endpoint_raises_value_error(self):
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(
            side_effect=[
                {"scopedJwtSecret": "secret"},
                {"cm": {"endpoint": ""}},
            ]
        )
        cleanup = _make_cleanup(config_service=config_service)
        with pytest.raises(ValueError, match="Missing CM endpoint"):
            await cleanup._get_auth_headers_and_endpoint("org-1")


# ---------------------------------------------------------------------------
# move_record_tree — HTTP error
# ---------------------------------------------------------------------------


class TestMoveRecordTreeHTTPError:
    @pytest.mark.asyncio
    async def test_non_200_response_raises(self):
        cleanup = _make_cleanup()

        resp_ctx = AsyncMock()
        resp_ctx.status = 500
        resp_ctx.text = AsyncMock(return_value="Internal Server Error")
        resp_ctx.__aenter__ = AsyncMock(return_value=resp_ctx)
        resp_ctx.__aexit__ = AsyncMock(return_value=False)

        session = AsyncMock()
        session.post = MagicMock(return_value=resp_ctx)
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)

        with patch("app.connectors.core.base.data_processor.storage_cleanup.aiohttp.ClientSession", return_value=session):
            with pytest.raises(Exception, match="move-tree failed"):
                await cleanup.move_record_tree("org-1", "old/path", "new/path")

    @pytest.mark.asyncio
    async def test_successful_move(self):
        cleanup = _make_cleanup()

        resp_ctx = AsyncMock()
        resp_ctx.status = 200
        resp_ctx.__aenter__ = AsyncMock(return_value=resp_ctx)
        resp_ctx.__aexit__ = AsyncMock(return_value=False)

        session = AsyncMock()
        session.post = MagicMock(return_value=resp_ctx)
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)

        with patch("app.connectors.core.base.data_processor.storage_cleanup.aiohttp.ClientSession", return_value=session):
            await cleanup.move_record_tree("org-1", "old/path", "new/path")

        call_args = session.post.call_args
        body = call_args[1]["json"]
        assert body["oldPath"] == "old/path"
        assert body["newPath"] == "new/path"


# ---------------------------------------------------------------------------
# StorageCleanupHelper.build_record_path delegation
# ---------------------------------------------------------------------------


class TestBuildRecordPathDelegation:
    @pytest.mark.asyncio
    async def test_delegates_to_shared_utility(self):
        gp = _make_graph_provider()
        gp.get_record_path_segments = AsyncMock(return_value=["folder", "file.txt"])
        gp.get_record_group_by_id = AsyncMock(return_value=None)
        cleanup = _make_cleanup(graph_provider=gp)

        record = SimpleNamespace(
            connector_id="conn-1",
            id="rec-1",
            record_name="file.txt",
            virtual_record_id="vrid-1",
            record_group_id=None,
            connector_name=None,
            weburl=None,
        )
        result = await cleanup.build_record_path(record)
        assert result == "records/conn-1/folder/file.txt"

    @pytest.mark.asyncio
    async def test_forwards_transaction(self):
        gp = _make_graph_provider()
        gp.get_record_path_segments = AsyncMock(return_value=["folder", "file.txt"])
        cleanup = _make_cleanup(graph_provider=gp)

        record = SimpleNamespace(
            connector_id="conn-1",
            id="rec-1",
            record_name="file.txt",
            virtual_record_id="vrid-1",
            record_group_id=None,
            connector_name=None,
            weburl=None,
        )
        await cleanup.build_record_path(record, transaction="tx-123")
        gp.get_record_path_segments.assert_called_once_with(
            "rec-1", transaction="tx-123", raise_on_error=True
        )


# ---------------------------------------------------------------------------
# build_record_group_hierarchical_prefix
# ---------------------------------------------------------------------------


class TestBuildRecordGroupHierarchicalPrefix:
    @pytest.mark.asyncio
    async def test_nested_groups_return_full_prefix(self):
        gp = _make_graph_provider()
        gp.get_record_group_path = AsyncMock(return_value=["Root", "Parent", "Leaf"])
        cleanup = _make_cleanup(graph_provider=gp)
        result = await cleanup.build_record_group_hierarchical_prefix("grp-1", "conn-1")
        assert result == "records/conn-1/Root/Parent/Leaf"

    @pytest.mark.asyncio
    async def test_single_group(self):
        gp = _make_graph_provider()
        gp.get_record_group_path = AsyncMock(return_value=["OnlyGroup"])
        cleanup = _make_cleanup(graph_provider=gp)
        result = await cleanup.build_record_group_hierarchical_prefix("grp-1", "conn-1")
        assert result == "records/conn-1/OnlyGroup"

    @pytest.mark.asyncio
    async def test_override_leaf_name_replaces_last_element(self):
        gp = _make_graph_provider()
        gp.get_record_group_path = AsyncMock(return_value=["Root", "Parent", "NewName"])
        cleanup = _make_cleanup(graph_provider=gp)
        result = await cleanup.build_record_group_hierarchical_prefix(
            "grp-1", "conn-1", override_leaf_name="OldName"
        )
        assert result == "records/conn-1/Root/Parent/OldName"

    @pytest.mark.asyncio
    async def test_empty_chain_falls_back_to_flat_path(self):
        gp = _make_graph_provider()
        gp.get_record_group_path = AsyncMock(return_value=[])
        gp.get_record_group_by_id = AsyncMock(return_value={"groupName": "FlatGroup"})
        cleanup = _make_cleanup(graph_provider=gp)
        result = await cleanup.build_record_group_hierarchical_prefix("grp-1", "conn-1")
        assert result == "records/conn-1/FlatGroup"

    @pytest.mark.asyncio
    async def test_traversal_exception_returns_none_not_flat_guess(self):
        # A flat guess for a nested group could name a same-named root group's tree.
        gp = _make_graph_provider()
        gp.get_record_group_path = AsyncMock(side_effect=RuntimeError("graph error"))
        gp.get_record_group_by_id = AsyncMock(return_value={"groupName": "Fallback"})
        cleanup = _make_cleanup(graph_provider=gp)
        result = await cleanup.build_record_group_hierarchical_prefix("grp-1", "conn-1")
        assert result is None
        gp.get_record_group_by_id.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_everything_fails_returns_none(self):
        gp = _make_graph_provider()
        gp.get_record_group_path = AsyncMock(side_effect=RuntimeError("fail"))
        gp.get_record_group_by_id = AsyncMock(side_effect=RuntimeError("fail"))
        cleanup = _make_cleanup(graph_provider=gp)
        result = await cleanup.build_record_group_hierarchical_prefix("grp-1", "conn-1")
        assert result is None

    @pytest.mark.asyncio
    async def test_a_failed_group_name_lookup_outside_a_transaction_returns_none(self) -> None:
        gp = _make_graph_provider()
        gp.get_record_group_path = AsyncMock(return_value=[])
        gp.get_record_group_by_id = AsyncMock(side_effect=RuntimeError("graph down"))
        cleanup = _make_cleanup(graph_provider=gp)
        result = await cleanup.build_record_group_hierarchical_prefix("grp-1", "conn-1")
        assert result is None
        cleanup.logger.warning.assert_called_once_with("get_record_group_by_id failed")

    @pytest.mark.asyncio
    async def test_a_failed_group_name_lookup_inside_a_transaction_is_reraised(self) -> None:
        gp = _make_graph_provider()
        gp.get_record_group_path = AsyncMock(return_value=[])
        gp.get_record_group_by_id = AsyncMock(side_effect=RuntimeError("graph down"))
        cleanup = _make_cleanup(graph_provider=gp)
        with pytest.raises(RuntimeError, match="graph down"):
            await cleanup.build_record_group_hierarchical_prefix("grp-1", "conn-1", transaction="tx-1")

    @pytest.mark.asyncio
    async def test_a_failed_group_path_inside_a_transaction_is_reraised(self) -> None:
        gp = _make_graph_provider()
        gp.get_record_group_path = AsyncMock(side_effect=RuntimeError("graph down"))
        cleanup = _make_cleanup(graph_provider=gp)
        with pytest.raises(RuntimeError, match="graph down"):
            await cleanup.build_record_group_hierarchical_prefix("grp-1", "conn-1", transaction="tx-1")

    @pytest.mark.asyncio
    async def test_transaction_forwarded(self):
        gp = _make_graph_provider()
        gp.get_record_group_path = AsyncMock(return_value=["G"])
        cleanup = _make_cleanup(graph_provider=gp)
        await cleanup.build_record_group_hierarchical_prefix(
            "grp-1", "conn-1", transaction="tx-1"
        )
        gp.get_record_group_path.assert_awaited_once_with(
            "grp-1", transaction="tx-1", raise_on_error=True
        )

    @pytest.mark.asyncio
    async def test_swallowed_graph_error_is_not_mistaken_for_a_root_group(self):
        gp = _make_graph_provider()

        async def group_path(record_group_id, *, transaction=None, raise_on_error=False):
            if raise_on_error:
                raise RuntimeError("graph down")
            return []

        gp.get_record_group_path = AsyncMock(side_effect=group_path)
        gp.get_record_group_by_id = AsyncMock(return_value={"groupName": "Leaf"})
        cleanup = _make_cleanup(graph_provider=gp)
        assert await cleanup.build_record_group_hierarchical_prefix("grp-1", "conn-1") is None
        gp.get_record_group_by_id.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_placeholder_scenario(self):
        gp = _make_graph_provider()
        gp.get_record_group_path = AsyncMock(return_value=["Root", "Parent", "RealName"])
        cleanup = _make_cleanup(graph_provider=gp)
        result = await cleanup.build_record_group_hierarchical_prefix(
            "grp-1", "conn-1", override_leaf_name="placeholder-id-123"
        )
        assert result == "records/conn-1/Root/Parent/placeholder-id-123"

    @pytest.mark.asyncio
    async def test_override_leaf_with_empty_chain_uses_override_directly(self):
        gp = _make_graph_provider()
        gp.get_record_group_path = AsyncMock(return_value=[])
        cleanup = _make_cleanup(graph_provider=gp)
        result = await cleanup.build_record_group_hierarchical_prefix(
            "grp-1", "conn-1", override_leaf_name="ForcedName"
        )
        assert result == "records/conn-1/ForcedName"


class TestReindexOneHolder:

    def _graph(self, holders_by_vrid, docs, unreadable=()):
        gp = _make_graph_provider()
        gp.get_records_by_virtual_record_id = AsyncMock(
            side_effect=lambda vrid, **_kw: holders_by_vrid.get(vrid, [])
        )

        async def get_document(key, collection, *, raise_on_error=False):
            # As both providers do: a failed read answers None unless asked to raise.
            if (key, collection) in unreadable:
                if raise_on_error:
                    raise RuntimeError("graph did not answer")
                return None
            return docs.get(key)

        gp.get_document = AsyncMock(side_effect=get_document)
        gp._create_reindex_event_payload = AsyncMock(
            side_effect=lambda record, file_record: {"recordId": record["_key"], "file": file_record}
        )
        return gp

    @pytest.mark.asyncio
    async def test_force_reindexes_the_first_live_holder(self):
        gp = self._graph(
            holders_by_vrid={"v1": ["r-gone", "r-team", "r-other"]},
            docs={
                "r-team": {"_key": "r-team", "recordType": "FILE"},
                "r-other": {"_key": "r-other", "recordType": "FILE"},
            },
        )
        publish = AsyncMock()

        outcome = await _make_cleanup(graph_provider=gp).reindex_one_holder("v1", publish)

        assert outcome.published and outcome.record_key == "r-team"

        topic, event = publish.await_args.args
        assert topic == "record-events"
        assert event["eventType"] == "newRecord"
        assert event["payload"]["recordId"] == "r-team"
        assert event["payload"]["forceReindex"] is True

    @pytest.mark.asyncio
    async def test_a_vrid_with_no_live_holder_publishes_nothing(self):
        gp = self._graph(holders_by_vrid={"v1": ["r-gone"]}, docs={})
        publish = AsyncMock()

        outcome = await _make_cleanup(graph_provider=gp).reindex_one_holder("v1", publish)

        assert not outcome.published and not outcome.under_way
        publish.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["NOT_STARTED", "QUEUED", "IN_PROGRESS"])
    async def test_nothing_is_published_while_a_holder_is_being_indexed(self, status):
        gp = self._graph(
            holders_by_vrid={"v1": ["r-done", "r-busy"]},
            docs={
                "r-done": {"_key": "r-done", "indexingStatus": "COMPLETED"},
                "r-busy": {"_key": "r-busy", "indexingStatus": status},
            },
        )
        publish = AsyncMock()

        outcome = await _make_cleanup(graph_provider=gp).reindex_one_holder("v1", publish)

        assert outcome.under_way and outcome.record_key == "r-busy"
        publish.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_published_holder_is_marked_queued_from_its_current_status(self):
        gp = self._graph(
            holders_by_vrid={"v1": ["r1"]},
            docs={"r1": {"_key": "r1", "indexingStatus": "FAILED"}},
        )
        calls = []
        publish = AsyncMock(side_effect=lambda *a: calls.append("publish") or True)
        gp.compare_and_set_indexing_status = AsyncMock(
            side_effect=lambda *a, **kw: calls.append("mark") or ["r1"]
        )

        await _make_cleanup(graph_provider=gp).reindex_one_holder("v1", publish)

        assert calls == ["publish", "mark"]
        gp.compare_and_set_indexing_status.assert_awaited_once_with(["r1"], "FAILED", "QUEUED")

    @pytest.mark.asyncio
    async def test_a_failed_queued_mark_still_reports_the_publish(self):
        gp = self._graph(holders_by_vrid={"v1": ["r1"]}, docs={"r1": {"_key": "r1"}})
        gp.compare_and_set_indexing_status = AsyncMock(side_effect=RuntimeError("graph down"))

        outcome = await _make_cleanup(graph_provider=gp).reindex_one_holder("v1", AsyncMock())

        assert outcome.published

    @pytest.mark.asyncio
    async def test_a_publish_reporting_failure_raises(self):
        gp = self._graph(holders_by_vrid={"v1": ["r1"]}, docs={"r1": {"_key": "r1"}})

        with pytest.raises(RuntimeError, match="not published"):
            await _make_cleanup(graph_provider=gp).reindex_one_holder(
                "v1", AsyncMock(return_value=False),
            )


    @pytest.mark.asyncio
    async def test_a_holder_that_cannot_be_read_raises_instead_of_reading_as_gone(self):
        """Read as gone, a QUEUED holder would be passed over for a second, concurrent re-index."""
        gp = self._graph(
            holders_by_vrid={"v1": ["r-busy", "r-done"]},
            docs={
                "r-busy": {"_key": "r-busy", "indexingStatus": "QUEUED"},
                "r-done": {"_key": "r-done", "indexingStatus": "COMPLETED"},
            },
            unreadable={("r-busy", "records")},
        )
        publish = AsyncMock()

        with pytest.raises(RuntimeError):
            await _make_cleanup(graph_provider=gp).reindex_one_holder("v1", publish)

        publish.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_file_whose_file_node_cannot_be_read_is_not_published_without_it(self):
        gp = self._graph(
            holders_by_vrid={"v1": ["r1"]},
            docs={"r1": {"_key": "r1", "recordType": "FILE"}},
            unreadable={("r1", "files")},
        )
        publish = AsyncMock()

        with pytest.raises(RuntimeError):
            await _make_cleanup(graph_provider=gp).reindex_one_holder("v1", publish)

        publish.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_published_holders_org_is_reported(self):
        """Holders are found across orgs, so the caller cannot assume its own."""
        gp = self._graph(
            holders_by_vrid={"v1": ["r1"]},
            docs={"r1": {"_key": "r1", "orgId": "org-2"}},
        )

        outcome = await _make_cleanup(graph_provider=gp).reindex_one_holder("v1", AsyncMock())

        assert outcome.published and outcome.org_id == "org-2"

# ---------------------------------------------------------------------------
# Asking storage which documents are gone
# ---------------------------------------------------------------------------


class TestFindMissingDocuments:
    def _session(self, status, body=None, text=""):
        resp_ctx = AsyncMock()
        resp_ctx.status = status
        resp_ctx.json = AsyncMock(return_value=body)
        resp_ctx.text = AsyncMock(return_value=text)
        resp_ctx.__aenter__ = AsyncMock(return_value=resp_ctx)
        resp_ctx.__aexit__ = AsyncMock(return_value=False)
        session = AsyncMock()
        session.closed = False
        session.post = MagicMock(return_value=resp_ctx)
        return session

    async def _ask(self, session, ids):
        with patch(
            "app.connectors.core.base.data_processor.storage_cleanup.aiohttp.ClientSession",
            return_value=session,
        ):
            return await _make_cleanup().find_missing_documents("org-1", ids)

    @pytest.mark.asyncio
    async def test_answers_the_ids_storage_reports_missing(self):
        session = self._session(200, {"missing": ["d2"]})

        assert await self._ask(session, ["d1", "d2"]) == ["d2"]

        url = session.post.call_args.args[0]
        assert url == f"http://localhost:3001{Routes.STORAGE_MISSING_DOCUMENTS.value}"
        assert session.post.call_args.kwargs["json"] == {"documentIds": ["d1", "d2"]}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [404, 405])
    async def test_a_node_without_the_route_is_reported_as_such(self, status):
        from app.connectors.core.base.data_processor.storage_cleanup import (
            MissingDocumentsRouteUnavailable,
        )

        with pytest.raises(MissingDocumentsRouteUnavailable):
            await self._ask(self._session(status, text="Not found"), ["d1"])

    @pytest.mark.asyncio
    async def test_any_other_failure_raises_without_answering(self):
        from app.connectors.core.base.data_processor.storage_cleanup import (
            MissingDocumentsRouteUnavailable,
        )

        with pytest.raises(Exception, match="500") as raised:
            await self._ask(self._session(500, text="boom"), ["d1"])
        assert not isinstance(raised.value, MissingDocumentsRouteUnavailable)

    @pytest.mark.asyncio
    async def test_a_malformed_answer_raises(self):
        with pytest.raises(ValueError, match="malformed"):
            await self._ask(self._session(200, {"nope": 1}), ["d1"])

    @pytest.mark.asyncio
    async def test_no_ids_means_no_call(self):
        session = self._session(200, {"missing": []})

        assert await self._ask(session, []) == []
        session.post.assert_not_called()
