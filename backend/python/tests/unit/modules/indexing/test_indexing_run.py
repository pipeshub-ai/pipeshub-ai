"""Unit tests for app.modules.indexing.run.IndexingPipeline."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import app.modules.indexing.run as run_mod
from app.modules.indexing.run import ScanResult


pytestmark = pytest.mark.usefixtures("bound_org")


def _scan_scope():
    from app.services.vector_db.strategy import DeleteAction, DeleteScope

    return DeleteScope(
        action=DeleteAction.FILTERED_DELETE,
        collection_names=["records"],
        filter_field="connectorIds",
        filter_values=["conn-1"],
    )


from tests.support.vector_db import (
    make_collection_registry as _make_collection_registry,
)

# ===================================================================
# IndexingPipeline
# ===================================================================



def _make_indexing_pipeline():
    """Create an IndexingPipeline with all dependencies mocked."""
    with patch(
        "app.modules.indexing.run.FastEmbedSparse"
    ) as mock_sparse:
        mock_sparse.return_value = MagicMock()
        from app.modules.indexing.run import IndexingPipeline

        pipeline = IndexingPipeline(
            logger=MagicMock(),
            config_service=AsyncMock(),
            graph_provider=AsyncMock(),
            collection_registry=_make_collection_registry(),
            vector_db_service=AsyncMock(),
        )
        # no other org holds points unless a test says so (the shared-VRID release check reads this)
        pipeline.vector_db_service.scroll = AsyncMock(return_value=MagicMock(points=[]))
        pipeline.vector_db_service.other_orgs_hold_virtual_record = AsyncMock(return_value=None)  # answered by the scroll
        # a release removes the stored content and then the mapping row through the cleanup, as the container wires it
        from app.modules.indexing.stored_content_cleanup import StoredContentCleanup

        pipeline.stored_content = StoredContentCleanup(pipeline.logger, pipeline.graph_provider, AsyncMock())
        return pipeline


class TestIndexingPipelineInit:
    """Tests for IndexingPipeline.__init__."""

    def test_stores_all_deps(self):
        pipeline = _make_indexing_pipeline()
        assert pipeline.collection_registry is not None
        assert pipeline.collection_locator is not None

    @pytest.mark.skip(reason="FastEmbedSparse not used in IndexingPipeline.__init__")
    def test_sparse_embed_failure_raises(self):
        """Raises IndexingError when sparse embed init fails."""
        from app.exceptions.indexing_exceptions import IndexingError
        with patch(
            "app.modules.indexing.run.FastEmbedSparse",
            side_effect=RuntimeError("sparse fail"),
        ):
            with pytest.raises(IndexingError):
                from app.modules.indexing.run import IndexingPipeline
                IndexingPipeline(
                    logger=MagicMock(),
                    config_service=AsyncMock(),
                    graph_provider=AsyncMock(),
                    collection_registry=_make_collection_registry(),
                    vector_db_service=AsyncMock(),
                )


@pytest.mark.skip(reason="_initialize_collection is in VectorStore, not IndexingPipeline")
class TestIndexingPipelineInitializeCollection:
    """Tests for IndexingPipeline._initialize_collection."""

    @pytest.mark.asyncio
    async def test_creates_collection_when_not_found(self):
        pipeline = _make_indexing_pipeline()
        pipeline.vector_db_service.get_collection = AsyncMock(return_value=None)
        pipeline.vector_db_service.create_collection = AsyncMock()
        pipeline.vector_db_service.create_index = AsyncMock()

        await pipeline._initialize_collection(embedding_size=768)

        pipeline.vector_db_service.create_collection.assert_awaited_once()
        assert pipeline.vector_db_service.create_index.call_count == 2

    @pytest.mark.asyncio
    async def test_recreates_on_mismatch(self):
        pipeline = _make_indexing_pipeline()
        mock_info = MagicMock()
        mock_info.config.params.vectors = {"dense": MagicMock(size=512)}
        pipeline.vector_db_service.get_collection = AsyncMock(return_value=mock_info)
        pipeline.vector_db_service.delete_collection = AsyncMock()
        pipeline.vector_db_service.create_collection = AsyncMock()
        pipeline.vector_db_service.create_index = AsyncMock()

        await pipeline._initialize_collection(embedding_size=768)

        pipeline.vector_db_service.delete_collection.assert_awaited_once()
        pipeline.vector_db_service.create_collection.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_recreate_when_same_size(self):
        pipeline = _make_indexing_pipeline()
        mock_info = MagicMock()
        mock_info.config.params.vectors = {"dense": MagicMock(size=768)}
        pipeline.vector_db_service.get_collection = AsyncMock(return_value=mock_info)

        await pipeline._initialize_collection(embedding_size=768)

        pipeline.vector_db_service.create_collection.assert_not_awaited()


class TestIndexingPipelineProcessMetadata:
    """Tests for IndexingPipeline._process_metadata."""

    def test_basic_metadata(self):
        pipeline = _make_indexing_pipeline()
        meta = {
            "orgId": "org-1",
            "virtualRecordId": "vr-1",
            "recordName": "test.pdf",
            "blockType": "text",
        }
        result = pipeline._process_metadata(meta)
        assert result["orgId"] == "org-1"
        assert result["virtualRecordId"] == "vr-1"
        assert result["recordName"] == "test.pdf"
        assert result["blockType"] == "text"

    def test_block_type_list_takes_first(self):
        pipeline = _make_indexing_pipeline()
        meta = {"blockType": ["heading", "text"]}
        result = pipeline._process_metadata(meta)
        assert result["blockType"] == "heading"

    def test_optional_fields(self):
        pipeline = _make_indexing_pipeline()
        meta = {
            "bounding_box": [{"x": 0, "y": 0}],
            "sheetName": "Sheet1",
            "sheetNum": 1,
            "pageNum": 3,
        }
        result = pipeline._process_metadata(meta)
        assert result["bounding_box"] == [{"x": 0, "y": 0}]
        assert result["sheetName"] == "Sheet1"
        assert result["sheetNum"] == 1
        assert result["pageNum"] == 3

    def test_defaults_for_missing_fields(self):
        pipeline = _make_indexing_pipeline()
        meta = {}
        result = pipeline._process_metadata(meta)
        assert result["orgId"] == ""
        assert result["virtualRecordId"] == ""
        assert result["blockType"] == "text"
        assert result["blockNum"] == [0]


class TestVectorDeletesAreScopedToTheOrg:
    """A delete by virtual record id alone reaches every org's points that carry the id."""

    @pytest.mark.asyncio
    async def test_a_re_embed_delete_pins_the_org(self) -> None:
        from app.services.vector_db.strategy import RecordContext

        pipeline = _make_indexing_pipeline()
        pipeline.vector_db_service.filter_collection = AsyncMock(return_value={})
        pipeline.vector_db_service.delete_points = AsyncMock()

        await pipeline.delete_points_for_virtual_record("vr-1", RecordContext(org_id="org-1"))

        assert pipeline.vector_db_service.filter_collection.await_args.kwargs["must"] == {
            "orgId": "org-1",
            "virtualRecordId": "vr-1",
        }
        # index.end is the record's INFO line; this one is per record too.
        pipeline.logger.debug.assert_called()
        pipeline.logger.info.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_re_embed_delete_without_an_org_deletes_nothing(self) -> None:
        from app.exceptions.indexing_exceptions import EmbeddingDeletionError
        from app.services.vector_db.strategy import RecordContext

        pipeline = _make_indexing_pipeline()
        pipeline.vector_db_service.delete_points = AsyncMock()

        with pytest.raises(EmbeddingDeletionError):
            await pipeline.delete_points_for_virtual_record("vr-1", RecordContext(org_id=""))

        pipeline.vector_db_service.delete_points.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_bulk_delete_pins_the_org_it_is_given(self) -> None:
        pipeline = _make_indexing_pipeline()
        pipeline.graph_provider.get_records_by_virtual_record_id = AsyncMock(return_value=[])
        pipeline.graph_provider.delete_nodes = AsyncMock()
        pipeline.vector_db_service.filter_collection = AsyncMock(return_value={})
        pipeline.vector_db_service.delete_points = AsyncMock()

        await pipeline.bulk_delete_embeddings(["vr-1"], "org-1")

        assert pipeline.vector_db_service.filter_collection.await_args_list[0].kwargs["must"] == {
            "orgId": "org-1",
            "virtualRecordId": ["vr-1"],
        }


class TestIndexingPipelineBulkDelete:
    """Tests for IndexingPipeline.bulk_delete_embeddings."""

    @pytest.mark.asyncio
    async def test_empty_list_returns_success(self):
        pipeline = _make_indexing_pipeline()
        result = await pipeline.bulk_delete_embeddings([])
        assert result["success"] is True
        assert result["virtual_record_ids_processed"] == 0

    @pytest.mark.asyncio
    async def test_filters_empty_ids(self):
        pipeline = _make_indexing_pipeline()
        result = await pipeline.bulk_delete_embeddings(["", "  "])
        assert result["success"] is True
        assert result["virtual_record_ids_processed"] == 0

    @pytest.mark.asyncio
    async def test_rewrites_ids_with_remaining_records(self):
        pipeline = _make_indexing_pipeline()
        pipeline.graph_provider.get_records_by_virtual_record_id = AsyncMock(
            return_value=["rec-1"]
        )
        pipeline.graph_provider.get_document = AsyncMock(
            return_value={"connectorId": "conn-1", "recordGroupId": "rg-1"}
        )
        pipeline.graph_provider.get_edges_from_node = AsyncMock(return_value=[])
        pipeline.vector_db_service.filter_collection = AsyncMock(return_value=MagicMock())
        pipeline.vector_db_service.set_payload = AsyncMock()
        pipeline.vector_db_service.delete_points = AsyncMock()

        result = await pipeline.bulk_delete_embeddings(["vr-1"])

        assert result["success"] is True
        assert result["virtual_record_ids_processed"] == 1
        pipeline.vector_db_service.set_payload.assert_awaited_once()
        pipeline.vector_db_service.delete_points.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_deletes_safe_ids(self):
        pipeline = _make_indexing_pipeline()
        pipeline.graph_provider.get_records_by_virtual_record_id = AsyncMock(return_value=[])
        pipeline.graph_provider.delete_nodes = AsyncMock()
        pipeline.vector_db_service.filter_collection = AsyncMock(return_value={})
        pipeline.vector_db_service.delete_points = AsyncMock()

        result = await pipeline.bulk_delete_embeddings(["vr-1"])

        assert result["success"] is True
        assert result["virtual_record_ids_processed"] == 1
        pipeline.vector_db_service.delete_points.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("keep_mapping", [False, True])
    async def test_a_soft_delete_keeps_the_mapping_row(self, keep_mapping) -> None:
        """The row leads to the record's stored content, which stays until the purge."""
        pipeline = _make_indexing_pipeline()
        pipeline.graph_provider.get_records_by_virtual_record_id = AsyncMock(return_value=[])
        pipeline.graph_provider.delete_nodes = AsyncMock()
        pipeline.vector_db_service.filter_collection = AsyncMock(return_value={})
        pipeline.vector_db_service.delete_points = AsyncMock()

        result = await pipeline.bulk_delete_embeddings(["vr-1"], keep_mapping=keep_mapping)

        assert result["success"] is True
        pipeline.vector_db_service.delete_points.assert_awaited_once()
        assert pipeline.graph_provider.delete_nodes.await_count == (0 if keep_mapping else 1)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("keep_mapping", [False, True])
    async def test_a_soft_delete_keeps_the_stored_content(self, keep_mapping) -> None:
        """With storage cleanup wired, keep_mapping must skip it too, not just the row delete."""
        pipeline = _make_indexing_pipeline()
        pipeline.stored_content = AsyncMock()
        pipeline.stored_content.release_virtual_records = AsyncMock(return_value=[])
        pipeline.graph_provider.get_records_by_virtual_record_id = AsyncMock(return_value=[])
        pipeline.vector_db_service.filter_collection = AsyncMock(return_value={})
        pipeline.vector_db_service.delete_points = AsyncMock()

        result = await pipeline.bulk_delete_embeddings(["vr-1"], "org-1", keep_mapping=keep_mapping)

        assert result["success"] is True
        assert result["stored_content_pending"] == 0
        pipeline.vector_db_service.delete_points.assert_awaited_once()
        assert pipeline.stored_content.release_virtual_records.await_count == (0 if keep_mapping else 1)

    @pytest.mark.asyncio
    async def test_an_unreadable_graph_skips_instead_of_deleting(self):
        """The connector purge keeps its own copy of the candidate read, so
        the raise inside rewrite_or_delete does not reach it. An unreadable
        graph answered [] here, both passes agreed, and the batch deleted the
        points and mapping for every shared virtual record in it.
        """
        pipeline = _make_indexing_pipeline()

        async def unreadable_graph(*_args, raise_on_error=False, **_kwargs):
            # What both providers do: swallow and answer [] unless asked not
            # to. A double that raised either way would pass without the fix.
            if raise_on_error:
                raise RuntimeError("graph is restarting")
            return []

        pipeline.graph_provider.get_records_by_virtual_record_id = AsyncMock(
            side_effect=unreadable_graph
        )
        pipeline.graph_provider.delete_nodes = AsyncMock()
        pipeline.vector_db_service.filter_collection = AsyncMock(return_value={})
        pipeline.vector_db_service.delete_points = AsyncMock()

        result = await pipeline.bulk_delete_embeddings(["vr-1"])

        assert result["success"] is True
        assert result["virtual_record_ids_processed"] == 0
        pipeline.vector_db_service.delete_points.assert_not_awaited()
        pipeline.graph_provider.delete_nodes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_graph_that_fails_only_on_the_confirming_pass_still_skips(self):
        """The two reads are separate call sites and the second was easy to
        leave behind: the candidate pass reads a genuinely empty result, and
        the graph goes down in the half second before the confirmation.
        """
        calls = {"n": 0}

        async def fails_on_the_second_read(*_args, raise_on_error=False, **_kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return []
            if raise_on_error:
                raise RuntimeError("graph went down between the two passes")
            return []

        pipeline = _make_indexing_pipeline()
        pipeline.graph_provider.get_records_by_virtual_record_id = AsyncMock(
            side_effect=fails_on_the_second_read
        )
        pipeline.graph_provider.delete_nodes = AsyncMock()
        pipeline.vector_db_service.filter_collection = AsyncMock(return_value={})
        pipeline.vector_db_service.delete_points = AsyncMock()

        result = await pipeline.bulk_delete_embeddings(["vr-1"])

        assert result["virtual_record_ids_processed"] == 0
        pipeline.vector_db_service.delete_points.assert_not_awaited()
        pipeline.graph_provider.delete_nodes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_mixed_rewrite_and_delete(self):
        pipeline = _make_indexing_pipeline()

        async def remaining(virtual_record_id, *_args, raise_on_error=False, **_kwargs):
            return ["rec-keep"] if virtual_record_id == "vr-shared" else []

        pipeline.graph_provider.get_records_by_virtual_record_id = AsyncMock(
            side_effect=remaining
        )
        pipeline.graph_provider.get_document = AsyncMock(
            return_value={"connectorId": "conn-2"}
        )
        pipeline.graph_provider.get_edges_from_node = AsyncMock(return_value=[])
        pipeline.graph_provider.delete_nodes = AsyncMock()
        pipeline.vector_db_service.filter_collection = AsyncMock(return_value=MagicMock())
        pipeline.vector_db_service.set_payload = AsyncMock()
        pipeline.vector_db_service.delete_points = AsyncMock()

        result = await pipeline.bulk_delete_embeddings(["vr-shared", "vr-last"])

        assert result["success"] is True
        assert result["virtual_record_ids_processed"] == 2
        pipeline.vector_db_service.set_payload.assert_awaited_once()
        pipeline.vector_db_service.delete_points.assert_awaited_once()
        pipeline.graph_provider.delete_nodes.assert_awaited_once()


class TestBulkDeleteConfirmation:
    """Bulk deletion must re-confirm before destroying points."""

    @pytest.mark.asyncio
    async def test_vrid_that_reappears_is_rewritten_not_deleted(self):
        from unittest.mock import AsyncMock, MagicMock

        from app.modules.indexing import run as run_mod

        gp = AsyncMock()
        # empty on the candidate pass, populated on the confirming pass
        reads = [[], ["r1"]]
        gp.get_records_by_virtual_record_id = AsyncMock(
            side_effect=lambda *a, **k: reads.pop(0) if reads else ["r1"]
        )
        gp.get_document = AsyncMock(return_value={"connectorId": "c1"})
        gp.get_edges_from_node = AsyncMock(return_value=[])

        vdb = AsyncMock()
        vdb.filter_collection = AsyncMock(return_value=MagicMock())

        pipeline = run_mod.IndexingPipeline(
            logger=MagicMock(),
            config_service=AsyncMock(),
            graph_provider=gp,
            collection_registry=_make_collection_registry("records"),
            vector_db_service=vdb,
        )

        original = run_mod.EMPTY_CONFIRM_DELAY_SECONDS
        run_mod.EMPTY_CONFIRM_DELAY_SECONDS = 0
        try:
            result = await pipeline.bulk_delete_embeddings(["vr-lag"])
        finally:
            run_mod.EMPTY_CONFIRM_DELAY_SECONDS = original

        assert result["success"] is True
        assert result["virtual_record_ids_deleted"] == 0
        assert result["virtual_record_ids_rewritten"] == 1
        vdb.delete_points.assert_not_awaited()


def _point(virtual_record_id, connector_ids, record_group_ids=()):
    """A scrolled point carrying only the projected membership fields."""
    from app.services.vector_db.models import VectorPoint

    return VectorPoint(
        id=f"p-{virtual_record_id}",
        payload={
            "metadata": {"virtualRecordId": virtual_record_id},
            "connectorIds": list(connector_ids),
            "recordGroupIds": list(record_group_ids),
        },
    )


def _scroll_pages(pipeline, pages, scan_points=None, reread_pages=None):
    """Feed pages to the purge's three scroll phases, then empty ones forever.

    The purge scrolls for three different reasons, so one shared queue would let
    an earlier phase eat a later one's page:

    * the scan, which learns which VRIDs this connector solely owns,
    * the strip pass, which pulls a page of points still carrying it,
    * the re-read the strip pass does under each VRID's lock before writing.

    The first is told apart by its projection — only the strip path needs
    recordGroupIds. The last two share that projection, so the *filter*
    separates them: only the re-read names virtualRecordIds. Left as None,
    ``reread_pages`` replays the strip page it followed, which is what a store
    nobody else touched would return.
    """
    from app.services.vector_db.const.const import RECORD_GROUP_IDS_FIELD
    from app.services.vector_db.models import ScrollResult

    strip_queue = list(pages)
    scan_queue = [list(scan_points)] if scan_points else []
    reread_queue = None if reread_pages is None else [list(p) for p in reread_pages]
    last_strip_page: list = []

    def _names_vrids(scroll_filter) -> bool:
        if not isinstance(scroll_filter, dict):
            return False
        return "virtualRecordId" in (scroll_filter.get("must") or {})

    async def _scroll(**kwargs):
        nonlocal last_strip_page
        with_payload = kwargs.get("with_payload") or []
        if RECORD_GROUP_IDS_FIELD not in with_payload:
            page = scan_queue.pop(0) if scan_queue else []
            return ScrollResult(points=page, next_offset=None)
        if not _names_vrids(kwargs.get("scroll_filter")):
            last_strip_page = strip_queue.pop(0) if strip_queue else []
            return ScrollResult(points=last_strip_page, next_offset=None)
        if reread_queue is None:
            wanted = set(kwargs["scroll_filter"]["must"]["virtualRecordId"])
            replay = [
                p
                for p in last_strip_page
                if (p.payload.get("metadata") or {}).get("virtualRecordId") in wanted
            ]
            return ScrollResult(points=replay, next_offset=None)
        page = reread_queue.pop(0) if reread_queue else []
        return ScrollResult(points=page, next_offset=None)

    pipeline.vector_db_service.scroll = AsyncMock(side_effect=_scroll)


class TestPurgeConnectorByMembership:
    """The membership-based purge: no graph reads, ids never shipped.

    Pass 1 deletes points whose ``connectorIds`` holds nothing but this
    connector — "contains me and has at most one value" means that value IS me.
    Pass 2 strips the connector (and its now-deleted record groups) from what
    survives, which is shared with a live connector by construction.
    """

    def _ctx(self):
        from app.services.vector_db.strategy import DeleteContext

        return DeleteContext(org_id="org-1", connector_id="conn-1")

    def _filtered_scope(self):
        from app.services.vector_db.strategy import DeleteAction, DeleteScope

        return DeleteScope(
            action=DeleteAction.FILTERED_DELETE,
            collection_names=["records"],
            filter_field="connectorIds",
            filter_values=["conn-1"],
        )

    def _pipeline(self, collections=("records",)):
        pipeline = _make_indexing_pipeline()
        pipeline.collection_registry.resolve_delete_scope = AsyncMock(
            return_value=self._filtered_scope()
        )
        pipeline.collection_locator.all_collections = AsyncMock(
            return_value=list(collections)
        )
        pipeline.vector_db_service.delete_points = AsyncMock()
        pipeline.vector_db_service.set_payload = AsyncMock()
        pipeline.vector_db_service.filter_collection = AsyncMock(
            side_effect=lambda **kw: kw
        )
        pipeline.vector_db_service.count_points = AsyncMock(return_value=0)
        pipeline._forget_virtual_record_mappings = AsyncMock()
        return pipeline

    @pytest.mark.asyncio
    async def test_exclusive_delete_uses_an_array_length_bound(self):
        """The predicate that makes this safe at all: without the length bound
        a connectorIds filter-delete would take a live connector's shared
        points with it."""
        pipeline = self._pipeline()
        _scroll_pages(pipeline, [[]])

        await pipeline.purge_connector(self._ctx())

        delete_filters = [
            c.kwargs["filter"] for c in pipeline.vector_db_service.delete_points.await_args_list
        ]
        assert any(
            f.get("must") == {"orgId": "org-1", "connectorIds": "conn-1"}
            and f.get("max_values") == {"connectorIds": 1}
            for f in delete_filters
        ), delete_filters

    @pytest.mark.asyncio
    async def test_makes_no_graph_calls(self):
        """The whole reason the event no longer ships ids."""
        pipeline = self._pipeline()
        _scroll_pages(pipeline, [[]])

        await pipeline.purge_connector(self._ctx())

        assert pipeline.graph_provider.get_records_by_virtual_record_id.await_count == 0

    @pytest.mark.asyncio
    async def test_shared_point_keeps_the_other_connector(self):
        pipeline = self._pipeline()
        _scroll_pages(pipeline, [[_point("vr-shared", ["conn-1", "conn-2"])]])

        with patch(
            "app.modules.indexing.run.write_membership_batch_locked", new=AsyncMock()
        ) as write:
            result = await pipeline.purge_connector(self._ctx())

        write.assert_awaited_once()
        assert write.await_args.args[2] == ["vr-shared"]
        assert write.await_args.args[3] == ["conn-2"]
        assert result["virtual_record_ids_rewritten"] == 1

    @pytest.mark.asyncio
    async def test_dead_record_groups_are_stripped_in_the_same_write(self):
        """The connector's groups went with it, so a surviving shared point
        would otherwise keep pointing at groups that no longer exist."""
        pipeline = self._pipeline()
        _scroll_pages(
            pipeline,
            [[_point("vr-shared", ["conn-1", "conn-2"], ["rg-dead", "rg-live"])]],
        )

        with patch(
            "app.modules.indexing.run.write_membership_batch_locked", new=AsyncMock()
        ) as write:
            await pipeline.purge_connector(self._ctx(), ["rg-dead"])

        assert write.await_args.args[3] == ["conn-2"]
        assert write.await_args.args[4] == ["rg-live"]

    @pytest.mark.asyncio
    async def test_groups_untouched_when_the_producer_sent_none(self):
        """Blanking the array would be worse than leaving it stale."""
        pipeline = self._pipeline()
        _scroll_pages(pipeline, [[_point("vr-shared", ["conn-1", "conn-2"], ["rg-1"])]])

        with patch(
            "app.modules.indexing.run.write_membership_batch_locked", new=AsyncMock()
        ) as write:
            await pipeline.purge_connector(self._ctx())

        assert write.await_args.args[4] is None

    @pytest.mark.asyncio
    async def test_vrids_reducing_to_the_same_arrays_share_one_write(self):
        pipeline = self._pipeline()
        _scroll_pages(
            pipeline,
            [[
                _point("vr-a", ["conn-1", "conn-2"]),
                _point("vr-b", ["conn-1", "conn-2"]),
                _point("vr-c", ["conn-1", "conn-3"]),
            ]],
        )

        with patch(
            "app.modules.indexing.run.write_membership_batch_locked", new=AsyncMock()
        ) as write:
            await pipeline.purge_connector(self._ctx())

        assert write.await_count == 2
        grouped = {
            tuple(c.args[3]): sorted(c.args[2]) for c in write.await_args_list
        }
        assert grouped == {("conn-2",): ["vr-a", "vr-b"], ("conn-3",): ["vr-c"]}

    @pytest.mark.asyncio
    async def test_both_passes_span_every_managed_collection(self):
        """Not just the scope's. A point can sit in a collection the strategy
        would not name today — membership only ever writes to the collections a
        VRID's records resolve to, and the stale-point drop fails closed."""
        pipeline = self._pipeline(collections=["records", "slack_records"])
        _scroll_pages(pipeline, [[]])

        await pipeline.purge_connector(self._ctx())

        targeted = {
            c.kwargs["collection_name"]
            for c in pipeline.vector_db_service.delete_points.await_args_list
        }
        assert targeted == {"records", "slack_records"}

    @pytest.mark.asyncio
    async def test_every_collection_shares_one_time_budget(self) -> None:
        """A budget per collection would let a purge over several pass the consumer's own timeout before the bound fires."""
        pipeline = self._pipeline(collections=["records", "slack_records"])
        _scroll_pages(pipeline, [[]])
        real = pipeline._delete_exclusive_in_slices
        deadlines: list[float] = []

        async def spy(*args: object) -> None:
            deadlines.append(args[-1])
            await real(*args)

        pipeline._delete_exclusive_in_slices = spy
        await pipeline.purge_connector(self._ctx())

        assert len(deadlines) == 2 and deadlines[0] == deadlines[1]

    @pytest.mark.asyncio
    async def test_mapping_rows_are_forgotten_only_after_the_delete(self):
        """They are the only handle the orphan sweeper has on a point set, so
        they must outlive the points they describe."""
        pipeline = self._pipeline()
        order = []
        pipeline.vector_db_service.delete_points = AsyncMock(
            side_effect=lambda **kw: order.append("delete")
        )
        pipeline._forget_virtual_record_mappings = AsyncMock(
            side_effect=lambda ids, **_: order.append("forget")
        )
        _scroll_pages(pipeline, [[]], scan_points=[_point("vr-only", ["conn-1"])])

        await pipeline.purge_connector(self._ctx())

        assert order.index("delete") < order.index("forget")
        assert pipeline._forget_virtual_record_mappings.await_args.args[0] == ["vr-only"]

    @pytest.mark.asyncio
    async def test_survivors_beyond_the_first_confirm_page_keep_their_rows(self):
        """The confirming re-read has to walk every page of the matched set.

        It filters on virtualRecordId, and the filter matches *points* — a
        record holds many chunks, so one page can be filled by a single VRID
        while another's points sit on the next. Treating one page as the whole
        answer reads those as "no points left" and forgets the mapping row of a
        record that is still searchable, which is the one mistake here that
        cannot be undone.
        """
        from app.services.vector_db.const.const import (
            CONNECTOR_IDS_FIELD,
            RECORD_GROUP_IDS_FIELD,
        )
        from app.services.vector_db.models import ScrollResult

        pipeline = self._pipeline()

        scan_queue = [[_point("vr-a", ["conn-1"]), _point("vr-b", ["conn-1"])]]
        # vr-a fills the first page; vr-b only shows up on the second.
        confirm_queue = [[_point("vr-a", ["conn-1"])], [_point("vr-b", ["conn-1"])]]
        strip_queue = [[]]

        async def _scroll(**kwargs):
            with_payload = kwargs.get("with_payload") or []
            if RECORD_GROUP_IDS_FIELD in with_payload:
                queue = strip_queue
            elif CONNECTOR_IDS_FIELD in with_payload:
                queue = scan_queue
            else:
                queue = confirm_queue
            if not queue:
                return ScrollResult(points=[], next_offset=None)
            page = queue.pop(0)
            return ScrollResult(
                points=page, next_offset=f"off-{len(queue)}" if queue else None
            )

        pipeline.vector_db_service.scroll = AsyncMock(side_effect=_scroll)

        await pipeline.purge_connector(self._ctx())

        forgotten = pipeline._forget_virtual_record_mappings.await_args.args[0]
        assert "vr-b" not in forgotten, (
            f"vr-b still has a point on the second page; forgetting its mapping "
            f"row strands it. forgot={forgotten}"
        )
        assert forgotten == []

    @pytest.mark.asyncio
    async def test_an_unconfirmable_batch_keeps_every_row(self):
        """A walk that never reaches the end proves nothing, so nothing is
        reclaimed. Here the cursor stops advancing, which is the shape a
        provider bug takes: it looks exactly like more pages forever."""
        from app.services.vector_db.const.const import (
            CONNECTOR_IDS_FIELD,
            RECORD_GROUP_IDS_FIELD,
        )
        from app.services.vector_db.models import ScrollResult
        from app.modules.indexing import run as run_mod

        pipeline = self._pipeline()
        scan_queue = [[_point("vr-a", ["conn-1"])]]

        async def _scroll(**kwargs):
            with_payload = kwargs.get("with_payload") or []
            if RECORD_GROUP_IDS_FIELD in with_payload:
                return ScrollResult(points=[], next_offset=None)
            if CONNECTOR_IDS_FIELD in with_payload:
                if scan_queue:
                    return ScrollResult(points=scan_queue.pop(0), next_offset=None)
                return ScrollResult(points=[], next_offset=None)
            # Confirm phase: endless pages that never mention vr-a.
            return ScrollResult(points=[_point("vr-other", ["conn-9"])], next_offset="n")

        pipeline.vector_db_service.scroll = AsyncMock(side_effect=_scroll)

        original = run_mod.PURGE_SCAN_MAX_POINTS
        run_mod.PURGE_SCAN_MAX_POINTS = 3
        try:
            await pipeline.purge_connector(self._ctx())
        finally:
            run_mod.PURGE_SCAN_MAX_POINTS = original

        assert pipeline._forget_virtual_record_mappings.await_args.args[0] == []

    @pytest.mark.asyncio
    async def test_absence_is_proven_however_many_points_the_live_ones_hold(self) -> None:
        """98 live VRIDs of 2,000 points each fill the matched set far past the
        walk's point bound. Narrowing the filter after every hit still proves
        the 2 empty ones absent, in at most one page per VRID plus one."""
        from types import SimpleNamespace

        from app.services.vector_db.models import ScrollResult

        pipeline = self._pipeline()
        live = [f"vr-live-{i:03d}" for i in range(98)]
        empty = ["vr-empty-a", "vr-empty-b"]
        per_vrid = 2_000
        calls = []

        async def _scroll(**kw: object) -> ScrollResult:
            # Honours the filter, in VRID-major point order, offset = position.
            wanted = set(kw["scroll_filter"]["must"]["virtualRecordId"])
            calls.append(len(wanted))
            matched = [v for v in live if v in wanted]
            start = kw["offset"] or 0
            stop = min(start + kw["limit"], len(matched) * per_vrid)
            points = [
                SimpleNamespace(payload={"metadata": {"virtualRecordId": matched[i // per_vrid]}})
                for i in range(start, stop)
            ]
            return ScrollResult(points=points, next_offset=stop if stop < len(matched) * per_vrid else None)

        pipeline.vector_db_service.scroll = AsyncMock(side_effect=_scroll)

        absent = await pipeline._vrids_without_surviving_points(["records"], live[:49] + empty + live[49:])

        assert absent == empty
        assert len(calls) <= len(live) + len(empty) + 1, len(calls)
        pipeline.logger.warning.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_stalled_rewrite_raises_instead_of_reporting_success(self):
        """Acking would retire the only event that can finish the job."""
        from app.exceptions.indexing_exceptions import EmbeddingDeletionError
        from app.services.vector_db.models import ScrollResult

        pipeline = self._pipeline()
        stuck = [_point("vr-shared", ["conn-1", "conn-2"])]
        pipeline.vector_db_service.scroll = AsyncMock(
            return_value=ScrollResult(points=stuck, next_offset=None)
        )
        with patch(
            "app.modules.indexing.run.write_membership_batch_locked", new=AsyncMock()
        ):
            with pytest.raises(EmbeddingDeletionError):
                await pipeline.purge_connector(self._ctx())

    @pytest.mark.asyncio
    async def test_untagged_points_do_not_retry_forever(self):
        """No retry can give a point a virtualRecordId, so failing the event
        for ever is worse than surfacing it and finishing."""
        from app.services.vector_db.models import ScrollResult, VectorPoint

        pipeline = self._pipeline()
        pipeline.vector_db_service.scroll = AsyncMock(
            return_value=ScrollResult(
                points=[VectorPoint(id="p1", payload={"connectorIds": ["conn-1"]})],
                next_offset=None,
            )
        )

        result = await pipeline.purge_connector(self._ctx())

        assert result["success"] is True
        pipeline.logger.error.assert_called()

    @pytest.mark.asyncio
    async def test_no_managed_collections_is_a_noop_ack(self):
        """A connector created and deleted without ever indexing. strict=True
        means the empty list is a real answer, not a failed read."""
        pipeline = self._pipeline(collections=[])

        result = await pipeline.purge_connector(self._ctx())

        assert result == {"action": "noop", "collections": [], "success": True}
        pipeline.vector_db_service.delete_points.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_unreadable_enumeration_propagates(self):
        """strict=True turns a failed read into a raise, so the message is
        redelivered rather than acked as a completed purge."""
        pipeline = self._pipeline()
        pipeline.collection_locator.all_collections = AsyncMock(
            side_effect=RuntimeError("vector db unreachable")
        )

        with pytest.raises(RuntimeError, match="unreachable"):
            await pipeline.purge_connector(self._ctx())

    @pytest.mark.asyncio
    async def test_rerunning_after_completion_is_harmless(self):
        pipeline = self._pipeline()
        _scroll_pages(pipeline, [[]])

        first = await pipeline.purge_connector(self._ctx())
        second = await pipeline.purge_connector(self._ctx())

        assert first["success"] is True
        assert second["success"] is True

    @pytest.mark.asyncio
    async def test_a_layout_with_a_collection_per_org_reads_only_the_orgs_collections(self) -> None:
        """Where each org has a records collection of its own, the purge touches that one and any collection the layout
        does not narrow (here a shared one, and one the managed list does not describe), never another org's."""
        from app.services.vector_db.collection_manifest import ManagedCollection
        from app.services.vector_db.strategies.single import SingleCollectionStrategy

        class OwnCollectionPerOrg(SingleCollectionStrategy):
            def collections_by_org(self, org_ids, collection_type, managed) -> dict[str, list[str]]:
                names = {m.name for m in managed if m.collection_type == collection_type.value}
                shared = sorted(n for n in names if not n.endswith("_records"))
                return {o: sorted({f"{o}_records"} & names) + shared for o in org_ids}

        names = ["org-1_records", "org-2_records", "org-3_records", "records", "undescribed"]
        pipeline = self._pipeline(collections=names)
        pipeline.collection_registry.strategy = OwnCollectionPerOrg()
        pipeline.collection_registry.list_managed_collections = AsyncMock(return_value=[
            ManagedCollection(name=n, collection_type="records", embedding_dimension=8, strategy_name="s")
            for n in names[:4]
        ])
        _scroll_pages(pipeline, [[]])

        result = await pipeline.purge_connector(self._ctx())

        touched = {c.kwargs["collection_name"] for c in pipeline.vector_db_service.delete_points.await_args_list}
        scanned = {c.kwargs["collection_name"] for c in pipeline.vector_db_service.scroll.await_args_list}
        assert touched == {"org-1_records", "records", "undescribed"}
        assert scanned <= {"org-1_records", "records", "undescribed"} and scanned
        assert result["collections"] == ["org-1_records", "records", "undescribed"]


class TestConcurrentConnectorPurgesDoNotLoseMembership:
    """Two connectors deleted at once can share a virtual record.

    Each purge rewrites the shared point's ``connectorIds`` to "what it read,
    minus me". If the read is not inside the VRID's lock, the purge that reads
    first and writes last computes from a snapshot taken before the other's
    write landed — and puts the other connector's id back on a live point. The
    graph says that connector is gone; every instance-scoped filter still finds
    its vectors, and nothing repairs it, because the orphan sweeper only visits
    VRIDs that have no records left at all.
    """

    def _pipeline(self, store):
        """A pipeline over *store*: a dict of virtualRecordId -> connectorIds.

        The scroll and the payload write both go through the same dict, so a
        read really does observe whatever the other purge has written by then.
        """
        from app.services.vector_db.models import ScrollResult, VectorPoint

        pipeline = _make_indexing_pipeline()
        pipeline.collection_locator.all_collections = AsyncMock(
            return_value=["records"]
        )
        pipeline.vector_db_service.filter_collection = AsyncMock(
            side_effect=lambda **kw: kw
        )
        pipeline.rewrite_or_delete_vector_membership = AsyncMock(
            return_value="deleted"
        )

        def _points_for(vrids):
            return [
                VectorPoint(
                    id=f"p-{vrid}",
                    payload={
                        "metadata": {"virtualRecordId": vrid},
                        "connectorIds": list(store[vrid]),
                        "recordGroupIds": [],
                    },
                )
                for vrid in sorted(vrids)
            ]

        async def _scroll(**kwargs):
            must = (kwargs.get("scroll_filter") or {}).get("must") or {}
            if "virtualRecordId" in must:
                wanted = must["virtualRecordId"]
                if isinstance(wanted, str):
                    wanted = [wanted]
                matched = [v for v in wanted if v in store]
            else:
                connector_id = must.get("connectorIds")
                matched = [v for v, cids in store.items() if connector_id in cids]
            return ScrollResult(points=_points_for(matched), next_offset=None)

        async def _set_payload(collection, payload, filt, refresh=False):
            for vrid in filt["must"]["virtualRecordId"]:
                if vrid in store:
                    store[vrid] = list(payload["connectorIds"])

        pipeline.vector_db_service.scroll = AsyncMock(side_effect=_scroll)
        pipeline.vector_db_service.set_payload = AsyncMock(side_effect=_set_payload)
        return pipeline

    def _gate_after_enumeration(self, pipeline, connector_id):
        """Park *connector_id*'s purge between enumeration and its first write.

        Returns ``(enumerated, release)``. The page is fetched before the gate,
        so the parked purge holds exactly the stale snapshot the bug feeds on —
        and it holds no lock yet, so the other purge can run right through.
        """
        enumerated = asyncio.Event()
        release = asyncio.Event()
        fired = {"done": False}
        inner = pipeline.vector_db_service.scroll.side_effect

        async def _gated(**kwargs):
            result = await inner(**kwargs)
            must = (kwargs.get("scroll_filter") or {}).get("must") or {}
            if not fired["done"] and must.get("connectorIds") == connector_id:
                fired["done"] = True
                enumerated.set()
                await release.wait()
            return result

        pipeline.vector_db_service.scroll = AsyncMock(side_effect=_gated)
        return enumerated, release

    @pytest.mark.asyncio
    async def test_a_purge_does_not_resurrect_a_concurrently_removed_connector(self):
        """conn-1's purge enumerates, conn-2's purge runs to completion, then
        conn-1 writes. Only conn-3 is still alive, so that is the whole array.

        Computed from the page conn-1 enumerated, the write is
        ``["conn-2", "conn-3"]``: conn-2 is back from the dead and its own
        removal has been undone.
        """
        store = {"vr-shared": ["conn-1", "conn-2", "conn-3"]}
        pipeline = self._pipeline(store)
        enumerated, release = self._gate_after_enumeration(pipeline, "conn-1")

        purge_a = asyncio.create_task(
            pipeline._strip_connector_from_shared_points(["records"], "conn-1", set())
        )
        await enumerated.wait()

        # conn-2 must not be blocked by conn-1 sitting on its enumerated page.
        # A fix that widened the lock to cover the page walk would hang here
        # rather than fail, so name that instead of timing out the whole suite.
        await asyncio.wait_for(
            pipeline._strip_connector_from_shared_points(["records"], "conn-2", set()),
            timeout=5,
        )
        release.set()
        await asyncio.wait_for(purge_a, timeout=5)

        assert store["vr-shared"] == ["conn-3"], (
            "conn-1 wrote an array it computed before conn-2's write landed: "
            f"{store['vr-shared']}"
        )

    @pytest.mark.asyncio
    async def test_the_array_written_is_the_one_read_under_the_lock(self):
        """Asserts the write, not just the end state.

        An implementation that re-reads and then writes the enumerated value
        anyway can still land on the right answer by ordering luck; it cannot
        also emit the right payload.
        """
        store = {"vr-shared": ["conn-1", "conn-2", "conn-3"]}
        pipeline = self._pipeline(store)
        enumerated, release = self._gate_after_enumeration(pipeline, "conn-1")

        purge_a = asyncio.create_task(
            pipeline._strip_connector_from_shared_points(["records"], "conn-1", set())
        )
        await enumerated.wait()
        await asyncio.wait_for(
            pipeline._strip_connector_from_shared_points(["records"], "conn-2", set()),
            timeout=5,
        )
        release.set()
        await asyncio.wait_for(purge_a, timeout=5)

        written = [
            list(c.args[1]["connectorIds"])
            for c in pipeline.vector_db_service.set_payload.await_args_list
        ]
        assert written[-1] == ["conn-3"], (
            f"last write was computed from the stale page: {written}"
        )

    @pytest.mark.asyncio
    async def test_a_vrid_that_only_looks_orphaned_on_the_re_read_takes_the_graph_path(
        self,
    ):
        """conn-2 leaves while conn-1 is parked, so by the time conn-1 looks
        again nothing else owns the point. Blanking the array on the strength of
        the payload alone is what the graph arbitration exists to prevent.

        Wrapped in wait_for because the orphan path re-takes the VRID's lock:
        resolving it while the batch still holds that lock wedges the purge
        until the 120s timeout rather than failing.
        """
        store = {"vr-x": ["conn-1", "conn-2"]}
        pipeline = self._pipeline(store)
        enumerated, release = self._gate_after_enumeration(pipeline, "conn-1")

        purge_a = asyncio.create_task(
            pipeline._strip_connector_from_shared_points(["records"], "conn-1", set())
        )
        await enumerated.wait()
        await asyncio.wait_for(
            pipeline._strip_connector_from_shared_points(["records"], "conn-2", set()),
            timeout=5,
        )
        release.set()
        _, orphans, _ = await asyncio.wait_for(purge_a, timeout=5)

        pipeline.rewrite_or_delete_vector_membership.assert_awaited_once_with("vr-x")
        assert orphans == 1
        blanked = [
            c.args[1]
            for c in pipeline.vector_db_service.set_payload.await_args_list
            if c.args[1].get("connectorIds") == []
        ]
        assert blanked == [], (
            f"membership was blanked without asking the graph: {blanked}"
        )

    @pytest.mark.asyncio
    async def test_a_vrid_whose_points_vanished_before_the_re_read_is_skipped(self):
        """A concurrent delete of the last chunk is normal, not a stall.

        Treating "no points" as a failed rewrite fails the event for ever;
        treating it as an orphan deletes on the strength of a read that found
        nothing.
        """
        store = {"vr-gone": ["conn-1", "conn-2"], "vr-live": ["conn-1", "conn-2"]}
        pipeline = self._pipeline(store)
        enumerated, release = self._gate_after_enumeration(pipeline, "conn-1")

        purge = asyncio.create_task(
            pipeline._strip_connector_from_shared_points(["records"], "conn-1", set())
        )
        await enumerated.wait()
        del store["vr-gone"]
        release.set()
        await asyncio.wait_for(purge, timeout=5)

        written = [
            sorted(c.args[2]["must"]["virtualRecordId"])
            for c in pipeline.vector_db_service.set_payload.await_args_list
        ]
        assert written == [["vr-live"]], f"vr-gone should not be written: {written}"
        pipeline.rewrite_or_delete_vector_membership.assert_not_awaited()
        pipeline.logger.error.assert_not_called()

    @pytest.mark.asyncio
    async def test_the_re_read_is_scoped_to_the_batch_not_the_whole_connector(self):
        """Re-reading by connector would pull the whole page back under the
        lock and defeat the batching."""
        store = {"vr-shared": ["conn-1", "conn-2"]}
        pipeline = self._pipeline(store)

        await pipeline._strip_connector_from_shared_points(["records"], "conn-1", set())

        rereads = [
            c.kwargs["scroll_filter"]
            for c in pipeline.vector_db_service.scroll.await_args_list
            if "virtualRecordId" in (c.kwargs["scroll_filter"].get("must") or {})
        ]
        assert rereads, "the strip pass never re-read membership under the lock"
        assert all("connectorIds" not in f["must"] for f in rereads), rereads

    def _paging_pipeline(self, reread):
        """A pipeline whose re-read is driven by *reread*, an offset -> page fn.

        The enumeration page is served once and then runs dry, so the walk under
        test is the re-read's own, not the strip loop's.
        """
        from app.services.vector_db.models import ScrollResult, VectorPoint

        pipeline = _make_indexing_pipeline()
        pipeline.collection_locator.all_collections = AsyncMock(
            return_value=["records"]
        )
        pipeline.vector_db_service.filter_collection = AsyncMock(
            side_effect=lambda **kw: kw
        )
        pipeline.vector_db_service.set_payload = AsyncMock()
        pipeline.rewrite_or_delete_vector_membership = AsyncMock(
            return_value="deleted"
        )

        def _pt(vrid):
            return VectorPoint(
                id=f"p-{vrid}",
                payload={
                    "metadata": {"virtualRecordId": vrid},
                    "connectorIds": ["conn-1", "conn-2"],
                    "recordGroupIds": [],
                },
            )

        async def _scroll(**kwargs):
            must = (kwargs.get("scroll_filter") or {}).get("must") or {}
            if "virtualRecordId" not in must:
                return ScrollResult(
                    points=[_pt("vr-a"), _pt("vr-b")], next_offset=None
                )
            points, next_offset = reread(kwargs.get("offset"))
            return ScrollResult(
                points=[_pt(v) for v in points], next_offset=next_offset
            )

        pipeline.vector_db_service.scroll = AsyncMock(side_effect=_scroll)
        return pipeline

    @pytest.mark.asyncio
    async def test_the_re_read_pages_until_every_vrid_is_seen(self):
        """A batch's points outrun one page: 200 VRIDs with many chunks each.

        Stopping at page one would write only what that page happened to carry
        and leave the rest still naming the deleted connector.
        """
        pipeline = self._paging_pipeline(
            lambda offset: (["vr-a"], "1") if offset is None else (["vr-b"], None)
        )

        await pipeline._strip_connector_from_shared_points(["records"], "conn-1", set())

        written = sorted(
            v
            for c in pipeline.vector_db_service.set_payload.await_args_list
            for v in c.args[2]["must"]["virtualRecordId"]
        )
        assert written == ["vr-a", "vr-b"], f"re-read stopped at page one: {written}"

    @pytest.mark.asyncio
    async def test_a_stalled_re_read_leaves_the_batch_unproven(self):
        """A walk that stops advancing has not proved anything.

        Writing from it would rewrite membership on the strength of a read that
        never finished, and forgetting the VRID would strand it. The purge
        reports incomplete instead, so the event is redelivered.
        """
        pipeline = self._paging_pipeline(
            lambda offset: (["vr-a"], "1") if offset is None else (["vr-a"], "1")
        )

        _, _, complete = await pipeline._strip_connector_from_shared_points(
            ["records"], "conn-1", set()
        )

        written = sorted(
            v
            for c in pipeline.vector_db_service.set_payload.await_args_list
            for v in c.args[2]["must"]["virtualRecordId"]
        )
        assert written == ["vr-a"], (
            f"vr-b was never proven, so must not be written: {written}"
        )
        pipeline.logger.warning.assert_called()
        assert complete is False


class TestPurgeConnector:
    """Tests for IndexingPipeline.purge_connector_by_virtual_record_ids."""

    @pytest.mark.asyncio
    async def test_drop_collection_action_drops_and_skips_bulk_delete(self):
        from app.services.vector_db.strategy import (
            DeleteAction,
            DeleteContext,
            DeleteScope,
        )

        pipeline = _make_indexing_pipeline()
        pipeline.collection_registry.resolve_delete_scope = AsyncMock(
            return_value=DeleteScope(
                action=DeleteAction.DROP_COLLECTION,
                collection_names=["google_drive_records"],
            )
        )
        pipeline.collection_registry.delete_collection = AsyncMock()
        pipeline.bulk_delete_embeddings = AsyncMock()

        ctx = DeleteContext(org_id="org-1", connector_id="conn-1", connector_name="GOOGLE_DRIVE")
        result = await pipeline.purge_connector_by_virtual_record_ids(ctx, ["vr-1", "vr-2"])

        pipeline.collection_registry.delete_collection.assert_awaited_once_with(
            "google_drive_records"
        )
        pipeline.bulk_delete_embeddings.assert_not_awaited()
        assert result["action"] == "drop_collection"

    @pytest.mark.asyncio
    async def test_drop_recovers_vrids_before_dropping_when_none_supplied(self):
        """A legacy `bulkDeleteRecords` carries no `virtualRecordIds`, and the
        handler turns that into `[]`. Dropping first would destroy the only
        thing left to enumerate, stranding every mapping row -- and a stranded
        row makes its VRID look like a live orphan to the sweeper forever.
        """
        from app.services.vector_db.strategy import (
            DeleteAction,
            DeleteContext,
            DeleteScope,
        )

        pipeline = _make_indexing_pipeline()
        pipeline.collection_registry.resolve_delete_scope = AsyncMock(
            return_value=DeleteScope(
                action=DeleteAction.DROP_COLLECTION,
                collection_names=["google_drive_records"],
            )
        )
        order: list = []
        pipeline.collection_registry.delete_collection = AsyncMock(
            side_effect=lambda name: order.append(f"drop:{name}")
        )
        pipeline._scan_virtual_record_ids = AsyncMock(
            side_effect=lambda scope: order.append("scan")
            or ScanResult(["vr-a", "vr-b"], True)
        )
        pipeline.graph_provider.delete_nodes = AsyncMock(
            side_effect=lambda **kw: order.append("forget")
        )

        ctx = DeleteContext(org_id="org-1", connector_id="conn-1", connector_name="GOOGLE_DRIVE")
        await pipeline.purge_connector_by_virtual_record_ids(ctx, [])

        assert order == ["scan", "drop:google_drive_records", "forget"]
        assert pipeline.graph_provider.delete_nodes.await_args.kwargs["keys"] == [
            "vr-a",
            "vr-b",
        ]

    @pytest.mark.asyncio
    async def test_drop_scan_uses_the_connector_membership_predicate(self):
        """A drop scope carries no filter, and `_scan_virtual_record_ids`
        refuses to scan without one -- so the recovery has to supply the same
        membership predicate the registry uses when it downgrades a drop."""
        from app.services.vector_db.const.const import CONNECTOR_IDS_FIELD
        from app.services.vector_db.strategy import (
            DeleteAction,
            DeleteContext,
            DeleteScope,
        )

        pipeline = _make_indexing_pipeline()
        pipeline.collection_registry.resolve_delete_scope = AsyncMock(
            return_value=DeleteScope(
                action=DeleteAction.DROP_COLLECTION,
                collection_names=["google_drive_records"],
            )
        )
        pipeline.collection_registry.delete_collection = AsyncMock()
        pipeline._scan_virtual_record_ids = AsyncMock(return_value=ScanResult([], True))

        ctx = DeleteContext(org_id="org-1", connector_id="conn-1", connector_name="GOOGLE_DRIVE")
        await pipeline.purge_connector_by_virtual_record_ids(ctx, None)

        scanned = pipeline._scan_virtual_record_ids.await_args.args[0]
        assert scanned.filter_field == CONNECTOR_IDS_FIELD
        assert scanned.filter_values == ["conn-1"]
        assert scanned.collection_names == ["google_drive_records"]

    @pytest.mark.asyncio
    async def test_drop_with_supplied_vrids_does_not_scan(self):
        """The producer's list is authoritative; recovery is only for its
        absence."""
        from app.services.vector_db.strategy import (
            DeleteAction,
            DeleteContext,
            DeleteScope,
        )

        pipeline = _make_indexing_pipeline()
        pipeline.collection_registry.resolve_delete_scope = AsyncMock(
            return_value=DeleteScope(
                action=DeleteAction.DROP_COLLECTION,
                collection_names=["google_drive_records"],
            )
        )
        pipeline.collection_registry.delete_collection = AsyncMock()
        pipeline._scan_virtual_record_ids = AsyncMock(
            return_value=ScanResult(["vr-scanned"], True)
        )
        pipeline.graph_provider.delete_nodes = AsyncMock()

        ctx = DeleteContext(org_id="org-1", connector_id="conn-1", connector_name="GOOGLE_DRIVE")
        await pipeline.purge_connector_by_virtual_record_ids(ctx, ["vr-1"])

        pipeline._scan_virtual_record_ids.assert_not_awaited()
        assert pipeline.graph_provider.delete_nodes.await_args.kwargs["keys"] == ["vr-1"]

    @pytest.mark.asyncio
    async def test_filtered_delete_with_vrids_delegates_to_membership_aware_delete(self):
        """A collection shared with a still-live connector must go through the
        VRID rewrite-or-delete path, never a raw filter delete on connectorIds --
        that would remove points still referenced by another connector."""
        from app.services.vector_db.strategy import (
            DeleteAction,
            DeleteContext,
            DeleteScope,
        )

        pipeline = _make_indexing_pipeline()
        pipeline.collection_registry.resolve_delete_scope = AsyncMock(
            return_value=DeleteScope(
                action=DeleteAction.FILTERED_DELETE,
                collection_names=["records"],
                filter_field="connectorIds",
                filter_values=["conn-1"],
            )
        )
        pipeline.bulk_delete_embeddings = AsyncMock(
            return_value={"virtual_record_ids_processed": 2, "success": True}
        )

        ctx = DeleteContext(org_id="org-1", connector_id="conn-1")
        result = await pipeline.purge_connector_by_virtual_record_ids(ctx, ["vr-1", "vr-2"])

        pipeline.bulk_delete_embeddings.assert_awaited_once_with(["vr-1", "vr-2"], org_id="org-1")
        pipeline.vector_db_service.delete_points.assert_not_awaited()
        assert result["action"] == "filtered_delete"
        assert result["virtual_record_ids_processed"] == 2

    @pytest.mark.asyncio
    async def test_filtered_delete_with_no_filter_refuses_to_delete(self):
        """A predicate-less delete would empty the collection for every
        connector sharing it, so an unfiltered scope must be refused."""
        from app.services.vector_db.strategy import (
            DeleteAction,
            DeleteContext,
            DeleteScope,
        )

        pipeline = _make_indexing_pipeline()
        pipeline.collection_registry.resolve_delete_scope = AsyncMock(
            return_value=DeleteScope(
                action=DeleteAction.FILTERED_DELETE,
                collection_names=["records"],
                filter_field=None,
                filter_values=None,
            )
        )
        pipeline.vector_db_service.delete_points = AsyncMock()

        result = await pipeline.purge_connector_by_virtual_record_ids(
            DeleteContext(org_id="org-1", connector_id="conn-1"), []
        )

        pipeline.vector_db_service.delete_points.assert_not_awaited()
        # Nothing to scan without a predicate, and nothing supplied to delete.
        assert result["action"] == "noop"

    @pytest.mark.asyncio
    async def test_filtered_delete_without_vrids_recovers_them_by_scanning(self):
        """A producer that sent no VRID list must not become a raw connectorIds
        delete: that would take out points this connector shares with a live
        one through dedup. The ids are recovered from the collection instead,
        then routed through the membership-aware path."""
        from app.services.vector_db.models import ScrollResult, VectorPoint
        from app.services.vector_db.strategy import (
            DeleteAction,
            DeleteContext,
            DeleteScope,
        )

        pipeline = _make_indexing_pipeline()
        pipeline.collection_registry.resolve_delete_scope = AsyncMock(
            return_value=DeleteScope(
                action=DeleteAction.FILTERED_DELETE,
                collection_names=["records"],
                filter_field="connectorIds",
                filter_values=["conn-1"],
            )
        )
        pipeline.vector_db_service.filter_collection = AsyncMock(return_value=MagicMock())
        pipeline.vector_db_service.delete_points = AsyncMock()
        pipeline.vector_db_service.scroll = AsyncMock(
            return_value=ScrollResult(
                points=[
                    VectorPoint(
                        id="p1",
                        dense_vector=[0.0],
                        payload={"metadata": {"virtualRecordId": "vr-1"}},
                    )
                ],
                next_offset=None,
            )
        )
        pipeline.bulk_delete_embeddings = AsyncMock(
            return_value={"virtual_record_ids_processed": 1, "success": True}
        )

        ctx = DeleteContext(org_id="org-1", connector_id="conn-1")
        result = await pipeline.purge_connector_by_virtual_record_ids(ctx, [])

        pipeline.bulk_delete_embeddings.assert_awaited_once_with(["vr-1"], org_id="org-1")
        pipeline.vector_db_service.delete_points.assert_not_awaited()
        assert result["action"] == "filtered_delete"

    @pytest.mark.asyncio
    async def test_an_exhausted_scan_reports_complete(self):
        from app.services.vector_db.models import ScrollResult, VectorPoint
        from app.services.vector_db.strategy import DeleteAction, DeleteScope

        pipeline = _make_indexing_pipeline()
        pipeline.vector_db_service.filter_collection = AsyncMock(return_value=MagicMock())
        pipeline.vector_db_service.scroll = AsyncMock(
            return_value=ScrollResult(
                points=[
                    VectorPoint(
                        id="p1",
                        dense_vector=[0.0],
                        payload={"metadata": {"virtualRecordId": "vr-1"}},
                    )
                ],
                next_offset=None,
            )
        )

        found = await pipeline._scan_virtual_record_ids(_scan_scope())

        assert found.complete is True

    @pytest.mark.asyncio
    async def test_a_scan_stopped_by_the_point_cap_reports_incomplete(self):
        """The caller has to be able to tell "this connector had these VRIDs"
        from "these are the ones we managed to read" — the drop path deletes
        the collection those ids came from."""
        from app.services.vector_db.models import ScrollResult, VectorPoint

        pipeline = _make_indexing_pipeline()
        pipeline.vector_db_service.filter_collection = AsyncMock(return_value=MagicMock())

        cursor = {"n": 0}

        async def _endless(**kwargs):
            cursor["n"] += 1
            return ScrollResult(
                points=[
                    VectorPoint(
                        id=f"p{cursor['n']}-{i}",
                        dense_vector=[0.0],
                        payload={"metadata": {"virtualRecordId": f"vr-{cursor['n']}-{i}"}},
                    )
                    for i in range(run_mod.PURGE_SCAN_PAGE_SIZE)
                ],
                next_offset=f"off-{cursor['n']}",
            )

        pipeline.vector_db_service.scroll = AsyncMock(side_effect=_endless)

        found = await pipeline._scan_virtual_record_ids(_scan_scope())

        assert found.complete is False
        assert len(found.ids) >= run_mod.PURGE_SCAN_MAX_POINTS

    @pytest.mark.asyncio
    async def test_a_failed_scroll_reports_incomplete(self):
        pipeline = _make_indexing_pipeline()
        pipeline.vector_db_service.filter_collection = AsyncMock(return_value=MagicMock())
        pipeline.vector_db_service.scroll = AsyncMock(side_effect=RuntimeError("boom"))

        found = await pipeline._scan_virtual_record_ids(_scan_scope())

        assert found.complete is False
        assert found.ids == []

    @pytest.mark.asyncio
    async def test_a_filterless_scope_reports_incomplete(self):
        """Refusing to scan is not the same as having scanned everything."""
        from app.services.vector_db.strategy import DeleteAction, DeleteScope

        pipeline = _make_indexing_pipeline()

        found = await pipeline._scan_virtual_record_ids(
            DeleteScope(action=DeleteAction.DROP_COLLECTION, collection_names=["records"])
        )

        assert found == ([], False)

    @pytest.mark.asyncio
    async def test_an_incomplete_scan_still_drops_but_warns(self):
        """Refusing the drop would leave the whole collection behind, and the
        cap is reached precisely on the large collections a drop exists for.
        The rows beyond it are reclaimed by the orphan sweeper, which walks
        the mapping collection itself — so proceed, and say so."""
        from app.services.vector_db.strategy import (
            DeleteAction,
            DeleteContext,
            DeleteScope,
        )

        pipeline = _make_indexing_pipeline()
        pipeline.logger = MagicMock()
        pipeline.collection_registry.resolve_delete_scope = AsyncMock(
            return_value=DeleteScope(
                action=DeleteAction.DROP_COLLECTION,
                collection_names=["drive_records"],
            )
        )
        pipeline.collection_registry.delete_collection = AsyncMock()
        pipeline._scan_virtual_record_ids = AsyncMock(
            return_value=ScanResult(["vr-a"], False)
        )
        pipeline.graph_provider.delete_nodes = AsyncMock()

        ctx = DeleteContext(org_id="org-1", connector_id="conn-1", connector_name="GOOGLE_DRIVE")
        await pipeline.purge_connector_by_virtual_record_ids(ctx, [])

        pipeline.collection_registry.delete_collection.assert_awaited_once()
        assert pipeline.graph_provider.delete_nodes.await_args.kwargs["keys"] == ["vr-a"]
        assert pipeline.logger.warning.called, "an incomplete drop must be visible"

    @pytest.mark.asyncio
    async def test_scan_stops_when_the_cursor_stops_advancing(self):
        """A provider returning the same offset forever must not spin: the
        point cap cannot stop it on its own, since a repeated page never
        advances the count."""
        from app.services.vector_db.models import ScrollResult, VectorPoint
        from app.services.vector_db.strategy import DeleteAction, DeleteScope

        pipeline = _make_indexing_pipeline()
        pipeline.vector_db_service.filter_collection = AsyncMock(return_value=MagicMock())
        pipeline.vector_db_service.scroll = AsyncMock(
            return_value=ScrollResult(
                points=[
                    VectorPoint(
                        id="p1",
                        dense_vector=[0.0],
                        payload={"metadata": {"virtualRecordId": "vr-1"}},
                    )
                ],
                next_offset=None,
            )
        )

        found = await pipeline._scan_virtual_record_ids(
            DeleteScope(
                action=DeleteAction.FILTERED_DELETE,
                collection_names=["records"],
                filter_field="connectorIds",
                filter_values=["conn-1"],
            )
        )

        assert found.ids == ["vr-1"]
        assert pipeline.vector_db_service.scroll.await_count == 1


# ===================================================================
# Connector purge: collection targeting and orphan safety
# ===================================================================


class TestConnectorPurgeDoesNotOrphanPoints:
    """A VRID's points must never outlive the mapping row that finds them.

    `virtualRecordToDocIdMapping` is the orphan sweeper's only handle on a
    point set. Forgetting it while the points survive makes them permanently
    unreachable — not merely stale.
    """

    @pytest.mark.asyncio
    async def test_no_managed_collections_deletes_nothing_and_forgets_nothing(self):
        """An empty or stale manifest resolves no collections. Falling through
        would drop the mapping rows while every point survived."""
        pipeline = _make_indexing_pipeline()
        pipeline.graph_provider.get_records_by_virtual_record_id = AsyncMock(return_value=[])
        pipeline.graph_provider.delete_nodes = AsyncMock()
        pipeline.vector_db_service.filter_collection = AsyncMock(return_value=MagicMock())
        pipeline.vector_db_service.delete_points = AsyncMock()
        pipeline.collection_locator.all_collections = AsyncMock(return_value=[])

        result = await pipeline.bulk_delete_embeddings(["vr-1"])

        pipeline.vector_db_service.delete_points.assert_not_awaited()
        pipeline.graph_provider.delete_nodes.assert_not_awaited()
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_a_failed_batch_keeps_its_mapping(self):
        """The points are still there; the row that finds them must be too."""
        pipeline = _make_indexing_pipeline()
        pipeline.graph_provider.get_records_by_virtual_record_id = AsyncMock(return_value=[])
        pipeline.graph_provider.delete_nodes = AsyncMock()
        pipeline.vector_db_service.filter_collection = AsyncMock(return_value=MagicMock())
        pipeline.vector_db_service.delete_points = AsyncMock(
            side_effect=ConnectionError("vector db down")
        )
        pipeline.collection_locator.all_collections = AsyncMock(return_value=["records"])

        await pipeline.bulk_delete_embeddings(["vr-1"])

        pipeline.graph_provider.delete_nodes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_successful_delete_forgets_its_mapping(self):
        pipeline = _make_indexing_pipeline()
        pipeline.graph_provider.get_records_by_virtual_record_id = AsyncMock(return_value=[])
        pipeline.graph_provider.delete_nodes = AsyncMock()
        pipeline.vector_db_service.filter_collection = AsyncMock(return_value=MagicMock())
        pipeline.vector_db_service.delete_points = AsyncMock()
        pipeline.collection_locator.all_collections = AsyncMock(return_value=["records"])

        await pipeline.bulk_delete_embeddings(["vr-1"])

        pipeline.graph_provider.delete_nodes.assert_awaited_once()
        assert pipeline.graph_provider.delete_nodes.await_args.kwargs["keys"] == ["vr-1"]

    @pytest.mark.asyncio
    async def test_the_delete_reads_a_fresh_manifest(self):
        """A 30s-stale enumeration resolves fewer collections than exist, and
        points left in the missed ones are unreachable afterwards.

        ``strict`` matters for the same reason: without it a failed enumeration
        is indistinguishable from an empty one, and the delete would ack a
        purge it never performed."""
        pipeline = _make_indexing_pipeline()
        pipeline.graph_provider.get_records_by_virtual_record_id = AsyncMock(return_value=[])
        pipeline.graph_provider.delete_nodes = AsyncMock()
        pipeline.vector_db_service.filter_collection = AsyncMock(return_value=MagicMock())
        pipeline.vector_db_service.delete_points = AsyncMock()
        pipeline.collection_locator.all_collections = AsyncMock(return_value=["records"])

        await pipeline.bulk_delete_embeddings(["vr-1"])

        kwargs = pipeline.collection_locator.all_collections.await_args.kwargs
        assert kwargs["fresh"] is True
        assert kwargs["strict"] is True


class TestConnectorPurgeSweepsTheCollectionsAVridLeft:
    """The connector's own collection, when the VRID survives elsewhere.

    Deleting a Drive connector whose file was deduplicated into Slack leaves
    the VRID alive (Slack still has a record), so the rewrite branch runs. That
    branch must still purge the Drive collection — otherwise it keeps points
    for a record that no longer exists.
    """

    @pytest.mark.asyncio
    async def test_a_surviving_vrid_goes_through_the_delete_aware_rewrite(self):
        pipeline = _make_indexing_pipeline()
        pipeline.graph_provider.get_records_by_virtual_record_id = AsyncMock(
            return_value=["rec-still-here"]
        )
        pipeline.rewrite_or_delete_vector_membership = AsyncMock(return_value="rewritten")
        pipeline.sync_vector_membership = AsyncMock()

        result = await pipeline.bulk_delete_embeddings(["vr-shared"])

        # sync_vector_membership only re-stamps where records remain; it would
        # leave the departed connector's collection holding orphans.
        pipeline.sync_vector_membership.assert_not_awaited()
        pipeline.rewrite_or_delete_vector_membership.assert_awaited_once_with("vr-shared")
        assert result["virtual_record_ids_rewritten"] == 1

    @pytest.mark.asyncio
    async def test_a_vrid_that_reappears_on_recheck_also_takes_that_path(self):
        pipeline = _make_indexing_pipeline()
        calls = {"n": 0}

        async def _records(virtual_record_id=None, **kw):
            calls["n"] += 1
            return [] if calls["n"] == 1 else ["rec-reappeared"]

        pipeline.graph_provider.get_records_by_virtual_record_id = AsyncMock(side_effect=_records)
        pipeline.rewrite_or_delete_vector_membership = AsyncMock(return_value="rewritten")
        pipeline.sync_vector_membership = AsyncMock()

        result = await pipeline.bulk_delete_embeddings(["vr-flaky"])

        pipeline.rewrite_or_delete_vector_membership.assert_awaited_once_with("vr-flaky")
        pipeline.sync_vector_membership.assert_not_awaited()
        assert result["virtual_record_ids_rewritten"] == 1
