"""Tests for VRID-level connectorIds / recordGroupIds on vector points."""

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.services.vector_db.collection_locator import StaticCollectionLocator
from app.services.vector_db.const.const import (
    CONNECTOR_IDS_FIELD,
    RECORD_GROUP_IDS_FIELD,
    ROOT_RECORD_GROUP_IDS_FIELD,
)
from app.services.vector_db.filters import canonical_filter_key
from app.services.vector_db.membership import (
    remaining_record_keys,
    reset_membership_context,
    resolve_vector_membership,
    set_membership_context,
    sync_vector_membership,
    vector_point_payload,
)
from app.services.vector_db.membership import (
    rewrite_or_delete_virtual_record as _membership_rewrite,
)
from app.services.vector_db.models import ScrollResult
from tests.support.vector_db import (
    make_collection_registry as _make_collection_registry,
)
from tests.support.write_batch import with_write_path_defaults, write_batch

if TYPE_CHECKING:
    from app.modules.transformers.vectorstore import VectorStore
    from app.services.permissions.scope_fields import ScopeFields

async def rewrite_or_delete_virtual_record(vector_db, locator, graph, vrid, logger, release_mapping=None):  # noqa: ANN201
    """The release runs the way the pipeline wires it: the mapping row is dropped after the points."""

    async def drop_row(ids):  # noqa: ANN202
        await graph.delete_nodes(keys=ids, collection="virtualRecordToDocIdMapping")

    return await _membership_rewrite(vector_db, locator, graph, vrid, logger, release_mapping or drop_row)


pytestmark = pytest.mark.usefixtures("bound_org")


def _loc(names=("records",)) -> StaticCollectionLocator:
    """The single-collection locator these tests previously expressed as a
    bare collection name."""
    return StaticCollectionLocator(list(names))


from app.services.vector_db.models import VectorPoint
from app.services.vector_db.redis.utils import (
    hash_doc_to_payload,
    join_tag_values,
    split_tag_values,
    vector_point_to_hash_fields,
)


def _graph(
    *,
    keys=None,
    records=None,
    edges=None,
):
    gp = AsyncMock()
    gp.get_records_by_virtual_record_id = AsyncMock(return_value=keys or [])
    recs = records or {}

    async def _get_document(key, collection):
        return recs.get(key)

    gp.get_document = AsyncMock(side_effect=_get_document)
    gp.get_edges_from_node = AsyncMock(return_value=edges if edges is not None else [])
    return gp


class TestCanonicalFilterKey:
    def test_metadata_fields_prefixed(self):
        assert canonical_filter_key("orgId") == "metadata.orgId"
        assert canonical_filter_key("virtualRecordId") == "metadata.virtualRecordId"

    def test_already_prefixed_unchanged(self):
        assert canonical_filter_key("metadata.blockId") == "metadata.blockId"

    def test_membership_fields_top_level(self):
        assert canonical_filter_key(CONNECTOR_IDS_FIELD) == CONNECTOR_IDS_FIELD
        assert canonical_filter_key(RECORD_GROUP_IDS_FIELD) == RECORD_GROUP_IDS_FIELD


class TestRemainingRecordKeys:
    def test_string_keys(self):
        assert remaining_record_keys(["a", "b", "a"]) == ["a", "b"]

    def test_dict_keys(self):
        assert remaining_record_keys([{"_key": "a"}, {"id": "b"}]) == ["a", "b"]

    def test_non_list(self):
        assert remaining_record_keys(AsyncMock()) == []

    def test_skips_empty_and_keyless_dicts(self):
        assert remaining_record_keys(["", None, {}, {"name": "x"}, "ok"]) == ["ok"]


class TestResolveVectorMembership:
    @pytest.mark.asyncio
    async def test_unique_record_connector_and_belongs_to(self):
        gp = _graph(
            keys=["rec-1"],
            records={
                "rec-1": {
                    "connectorId": "conn-1",
                    "recordGroupId": "rg-primary",
                }
            },
            edges=[
                {"_to": f"{CollectionNames.RECORD_GROUPS.value}/rg-primary"},
                {"_to": f"{CollectionNames.RECORD_GROUPS.value}/rg-shared"},
                {"_to": f"{CollectionNames.APPS.value}/conn-1"},
            ],
        )
        connectors, groups = await resolve_vector_membership(gp, "vr-1")
        assert connectors == ["conn-1"]
        assert groups == ["rg-primary", "rg-shared"]

    @pytest.mark.asyncio
    async def test_kb_record_empty_groups(self):
        """A Collection contributes no record group, by decision.

        Its records have no recordGroupId and their belongsTo edge targets
        apps/<kbId>, because the Collection *is* the container and its id is
        already in connectorIds. Empty groups here is the intended state, so
        this asserts the contract rather than tolerating a gap: anything
        filtering by container reads connectorIds for Collections.
        """
        gp = _graph(
            keys=["kb-rec"],
            records={"kb-rec": {"connectorId": "kb-1"}},
            edges=[{"_to": f"{CollectionNames.APPS.value}/kb-1"}],
        )
        connectors, groups = await resolve_vector_membership(gp, "vr-kb")
        assert connectors == ["kb-1"]
        assert groups == []

    @pytest.mark.asyncio
    async def test_union_across_duplicate_instances(self):
        gp = _graph(
            keys=["r1", "r2"],
            records={
                "r1": {"connectorId": "drive-1", "recordGroupId": "space-a"},
                "r2": {"connectorId": "drive-2", "recordGroupId": "space-b"},
            },
            edges=[],
        )

        async def _edges(node_id, collection, **kwargs):
            if node_id.endswith("/r1"):
                return [{"_to": f"{CollectionNames.RECORD_GROUPS.value}/space-a"}]
            return [{"_to": f"{CollectionNames.RECORD_GROUPS.value}/space-b"}]

        gp.get_edges_from_node = AsyncMock(side_effect=_edges)
        connectors, groups = await resolve_vector_membership(gp, "vr-dup")
        assert connectors == ["drive-1", "drive-2"]
        assert groups == ["space-a", "space-b"]

    @pytest.mark.asyncio
    async def test_current_record_fallback_when_graph_empty(self):
        gp = _graph(keys=[])
        connectors, groups = await resolve_vector_membership(
            gp,
            "vr-new",
            current_record={"connectorId": "conn-new", "recordGroupId": "rg-new"},
        )
        assert connectors == ["conn-new"]
        assert groups == ["rg-new"]

    @pytest.mark.asyncio
    async def test_current_record_ignored_when_graph_has_connectors(self):
        gp = _graph(
            keys=["rec-1"],
            records={"rec-1": {"connectorId": "c1"}},
            edges=[],
        )
        connectors, groups = await resolve_vector_membership(
            gp,
            "vr-1",
            current_record={"connectorId": "other", "recordGroupId": "rg-x"},
        )
        assert connectors == ["c1"]
        assert groups == []

    @pytest.mark.asyncio
    async def test_empty_vrid_skips_graph_lookup(self):
        gp = _graph(keys=["should-not-load"])
        connectors, groups = await resolve_vector_membership(
            gp, "", current_record={"connector_id": "c1", "record_group_id": "g1"}
        )
        gp.get_records_by_virtual_record_id.assert_not_awaited()
        assert connectors == ["c1"]
        assert groups == ["g1"]

    @pytest.mark.asyncio
    async def test_snake_case_object_record(self):
        class Rec:
            connector_id = "conn-obj"
            connectorId = None
            record_group_id = "rg-obj"
            recordGroupId = None

        gp = _graph(keys=["rec-1"])
        gp.get_document = AsyncMock(return_value=Rec())
        connectors, groups = await resolve_vector_membership(gp, "vr-1")
        assert connectors == ["conn-obj"]
        assert groups == ["rg-obj"]

    @pytest.mark.asyncio
    async def test_non_dict_edges_ignored(self):
        gp = _graph(
            keys=["rec-1"],
            records={"rec-1": {"connectorId": "c1"}},
            edges=["not-an-edge", None, {"_to": "apps/c1"}],
        )
        connectors, groups = await resolve_vector_membership(gp, "vr-1")
        assert connectors == ["c1"]
        assert groups == []


class TestRedisTagMembership:
    def test_join_never_json_dumps(self):
        assert join_tag_values(["a", "b"]) == "a,b"
        assert "[" not in join_tag_values(["a"])

    def test_round_trip(self):
        assert split_tag_values(join_tag_values(["id-1", "id-2"])) == ["id-1", "id-2"]

    def test_hash_fields_store_comma_joined(self):
        point = VectorPoint(
            id="p1",
            dense_vector=[0.0, 0.0],
            payload={
                "page_content": "hi",
                "metadata": {"orgId": "o1", "virtualRecordId": "vr-1"},
                CONNECTOR_IDS_FIELD: ["c1", "c2"],
                RECORD_GROUP_IDS_FIELD: ["g1"],
            },
        )
        fields = vector_point_to_hash_fields(point, dtype="FLOAT16")
        assert fields[CONNECTOR_IDS_FIELD] == "c1,c2"
        assert fields[RECORD_GROUP_IDS_FIELD] == "g1"
        restored = hash_doc_to_payload(fields)
        assert restored[CONNECTOR_IDS_FIELD] == ["c1", "c2"]
        assert restored[RECORD_GROUP_IDS_FIELD] == ["g1"]


class TestVectorPointPayloadContext:
    def test_defaults_empty(self):
        payload = vector_point_payload({"orgId": "o"}, "text")
        assert payload[CONNECTOR_IDS_FIELD] == []
        assert payload[RECORD_GROUP_IDS_FIELD] == []
        assert payload["page_content"] == "text"

    def test_reads_bound_context(self):
        tokens = set_membership_context(["c1"], ["g1", "g2"])
        try:
            payload = vector_point_payload({"orgId": "o"}, "text")
            assert payload[CONNECTOR_IDS_FIELD] == ["c1"]
            assert payload[RECORD_GROUP_IDS_FIELD] == ["g1", "g2"]
        finally:
            reset_membership_context(tokens)
        cleared = vector_point_payload({"orgId": "o"}, "text")
        assert cleared[CONNECTOR_IDS_FIELD] == []
        assert cleared[RECORD_GROUP_IDS_FIELD] == []


class TestVectorStoreWritesMembership:
    @pytest.mark.asyncio
    async def test_unique_index_writes_both_arrays(self):
        import logging

        from langchain_core.documents import Document

        from app.config.configuration_service import ConfigurationService
        from app.config.providers.in_memory_store import InMemoryKeyValueStore
        from app.modules.transformers.vectorstore import VectorStore
        from app.services.vector_db.membership import set_membership_context
        from app.services.vector_db.models import VectorDBCapabilities

        mock_vdb = with_write_path_defaults(AsyncMock())
        mock_vdb.get_capabilities = MagicMock(return_value=VectorDBCapabilities())
        mock_vdb.get_service_name = MagicMock(return_value="mock")
        vs = VectorStore(
            logger=MagicMock(),
            # every writer reads the epoch of its collection (the ids of its points depend on it)
            config_service=ConfigurationService(logging.getLogger("m"), InMemoryKeyValueStore(logging.getLogger("m"))),
            graph_provider=AsyncMock(),
            collection_registry=_make_collection_registry(),
            vector_db_service=mock_vdb,
        )
        vs.graph_provider.get_document = AsyncMock(return_value={"_key": "rec-1"})
        vs.dense_embeddings = MagicMock()
        vs.dense_embeddings.aembed_documents = AsyncMock(return_value=[[0.1, 0.2]])
        vs._compute_sparse_embeddings = AsyncMock(return_value=[None])

        tokens = set_membership_context(["conn-1"], ["rg-1"])
        try:
            await write_batch(vs,
                [Document(page_content="hello", metadata={"virtualRecordId": "vr-1"})],
                "rec-1",
                "records",
            )
        finally:
            from app.services.vector_db.membership import reset_membership_context

            reset_membership_context(tokens)

        points = mock_vdb.upsert_points.await_args.kwargs["points"]
        payload = points[0].payload
        assert payload[CONNECTOR_IDS_FIELD] == ["conn-1"]
        assert payload[RECORD_GROUP_IDS_FIELD] == ["rg-1"]
        assert payload["metadata"]["virtualRecordId"] == "vr-1"


class TestBulkDeleteMembership:
    @pytest.mark.asyncio
    async def test_last_record_deletes_points(self):
        from app.modules.indexing.run import IndexingPipeline

        pipeline = IndexingPipeline(
            logger=MagicMock(),
            config_service=AsyncMock(),
            graph_provider=AsyncMock(),
            collection_registry=_make_collection_registry(),
            vector_db_service=with_write_path_defaults(AsyncMock()),
        )
        from app.modules.indexing.stored_content_cleanup import StoredContentCleanup

        pipeline.stored_content = StoredContentCleanup(pipeline.logger, pipeline.graph_provider, AsyncMock())
        pipeline.graph_provider.get_records_by_virtual_record_id = AsyncMock(
            return_value=[]
        )
        pipeline.graph_provider.delete_nodes = AsyncMock()
        pipeline.vector_db_service.filter_collection = AsyncMock(
            return_value=MagicMock()
        )
        pipeline.vector_db_service.delete_points = AsyncMock()
        pipeline.vector_db_service.set_payload = AsyncMock()
        pipeline.vector_db_service.other_orgs_hold_virtual_record = AsyncMock(return_value=False)

        result = await pipeline.bulk_delete_embeddings(["vr-1"])

        assert result["virtual_record_ids_processed"] == 1
        pipeline.vector_db_service.delete_points.assert_awaited_once()
        pipeline.vector_db_service.set_payload.assert_not_awaited()
        pipeline.graph_provider.delete_nodes.assert_awaited_once()      # the last copy: the mapping goes too

    @pytest.mark.asyncio
    async def test_shared_instance_rewrites_arrays(self):
        from app.modules.indexing.run import IndexingPipeline

        pipeline = IndexingPipeline(
            logger=MagicMock(),
            config_service=AsyncMock(),
            graph_provider=AsyncMock(),
            collection_registry=_make_collection_registry(),
            vector_db_service=with_write_path_defaults(AsyncMock()),
        )
        from app.modules.indexing.stored_content_cleanup import StoredContentCleanup

        pipeline.stored_content = StoredContentCleanup(pipeline.logger, pipeline.graph_provider, AsyncMock())
        pipeline.graph_provider.get_records_by_virtual_record_id = AsyncMock(
            return_value=["rec-2"]
        )
        pipeline.graph_provider.get_document = AsyncMock(
            return_value={"connectorId": "conn-2", "recordGroupId": "rg-2"}
        )
        pipeline.graph_provider.get_edges_from_node = AsyncMock(
            return_value=[{"_to": f"{CollectionNames.RECORD_GROUPS.value}/rg-2"}]
        )
        filt = MagicMock()
        pipeline.vector_db_service.filter_collection = AsyncMock(return_value=filt)
        pipeline.vector_db_service.set_payload = AsyncMock()
        pipeline.vector_db_service.delete_points = AsyncMock()

        result = await pipeline.bulk_delete_embeddings(["vr-1"])

        assert result["virtual_record_ids_processed"] == 1
        pipeline.vector_db_service.delete_points.assert_not_awaited()
        payload = pipeline.vector_db_service.set_payload.await_args.args[1]
        assert payload[CONNECTOR_IDS_FIELD] == ["conn-2"]
        assert payload[RECORD_GROUP_IDS_FIELD] == ["rg-2"]


class TestDeletedRecordPayloadIncludesConnectorId:
    @pytest.mark.asyncio
    async def test_arango_payload_has_connector_id(self):
        from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider

        provider = ArangoHTTPProvider.__new__(ArangoHTTPProvider)
        provider.logger = MagicMock()
        result = await provider._create_deleted_record_event_payload(
            {
                "orgId": "o1",
                "_key": "r1",
                "version": 2,
                "virtualRecordId": "v1",
                "connectorId": "conn-9",
                "recordType": "TICKET",
            },
            None,
        )
        assert result["connectorId"] == "conn-9"
        assert result["virtualRecordId"] == "v1"
        # A deleted issue must not request a code edge build (O-8).
        assert result["recordType"] == "TICKET"

    @pytest.mark.asyncio
    async def test_neo4j_payload_has_connector_id(self):
        from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

        provider = Neo4jProvider.__new__(Neo4jProvider)
        provider.logger = MagicMock()
        result = await provider._create_deleted_record_event_payload(
            {
                "orgId": "o1",
                "id": "r1",
                "version": 2,
                "virtualRecordId": "v1",
                "connectorId": "conn-9",
                "recordType": "TICKET",
            },
            None,
        )
        assert result["connectorId"] == "conn-9"
        assert result["recordType"] == "TICKET"
        assert result["virtualRecordId"] == "v1"


class TestProviderMembershipFilters:
    def test_qdrant_match_any_on_top_level_arrays(self):
        from qdrant_client.http.models import MatchAny

        from app.services.vector_db.qdrant.utils import QdrantUtils

        conditions = QdrantUtils.build_conditions(
            {"connectorIds": ["c1", "c2"], "recordGroupIds": ["g1"]}
        )
        by_key = {c.key: c for c in conditions}
        assert isinstance(by_key["connectorIds"].match, MatchAny)
        assert by_key["connectorIds"].match.any == ["c1", "c2"]
        assert isinstance(by_key["recordGroupIds"].match, MatchAny)
        assert by_key["recordGroupIds"].match.any == ["g1"]

    def test_opensearch_terms_on_top_level_arrays(self):
        from app.services.vector_db.models import FieldCondition, FilterExpression
        from app.services.vector_db.opensearch.utils import OpenSearchUtils

        query = OpenSearchUtils.filter_expression_to_bool_query(
            FilterExpression(
                must=[
                    FieldCondition(key="connectorIds", values=["c1", "c2"]),
                    FieldCondition(key="recordGroupIds", values=["g1"]),
                ]
            )
        )
        must = query["bool"]["must"]
        assert {"terms": {"connectorIds": ["c1", "c2"]}} in must
        assert {"terms": {"recordGroupIds": ["g1"]}} in must

    def test_redis_tag_query_on_top_level_arrays(self):
        from app.services.vector_db.models import FieldCondition, FilterExpression
        from app.services.vector_db.redis.utils import filter_expression_to_redis_query

        query = filter_expression_to_redis_query(
            FilterExpression(
                must=[
                    FieldCondition(key="connectorIds", values=["c1", "c2"]),
                    FieldCondition(key="recordGroupIds", values=["g1"]),
                ]
            )
        )
        assert "@connectorIds:{c1|c2}" in query
        assert "@recordGroupIds:{g1}" in query
        assert "metadata_connectorIds" not in query
        assert "metadata_recordGroupIds" not in query


class TestSyncAndRewriteMembership:
    @pytest.mark.asyncio
    async def test_sync_rewrites_both_arrays(self):
        gp = _graph(
            keys=["rec-1"],
            records={"rec-1": {"connectorId": "c1", "recordGroupId": "g1"}},
            edges=[{"_to": f"{CollectionNames.RECORD_GROUPS.value}/g1"}],
        )
        vdb = AsyncMock()
        filt = object()
        vdb.filter_collection = AsyncMock(return_value=filt)

        await sync_vector_membership(vdb, _loc(), gp, "vr-1", MagicMock())

        vdb.set_payload.assert_awaited_once_with(
            "records",
            {
                CONNECTOR_IDS_FIELD: ["c1"],
                RECORD_GROUP_IDS_FIELD: ["g1"],
                # empty: this connector is not root-scoped, so nothing filters on it
                ROOT_RECORD_GROUP_IDS_FIELD: [],
            },
            filt,
        )

    @pytest.mark.asyncio
    async def test_sync_derives_the_root_for_a_root_scoped_connector(self):
        """A Slack record synced before rootRecordGroupId existed has none
        stored, so the root is walked from the group edges instead. Without
        this, scoping Slack by root would drop everything already indexed."""
        gp = _graph(
            keys=["rec-1"],
            records={
                "rec-1": {
                    "connectorId": "c1",
                    "recordGroupId": "thread-1",
                    "connectorName": "SLACK",
                }
            },
            edges=[{"_to": f"{CollectionNames.RECORD_GROUPS.value}/thread-1"}],
        )
        # thread-1 belongs to channel-1, which has no parent of its own
        async def edges_from(node_id, _collection, **kwargs):
            if node_id.endswith("/thread-1"):
                return [{"_to": f"{CollectionNames.RECORD_GROUPS.value}/channel-1"}]
            if node_id.endswith("/channel-1"):
                return []
            return [{"_to": f"{CollectionNames.RECORD_GROUPS.value}/thread-1"}]

        gp.get_edges_from_node = AsyncMock(side_effect=edges_from)
        vdb = AsyncMock()
        vdb.filter_collection = AsyncMock(return_value=object())

        await sync_vector_membership(vdb, _loc(), gp, "vr-1", MagicMock())

        payload = vdb.set_payload.await_args.args[1]
        assert payload[ROOT_RECORD_GROUP_IDS_FIELD] == ["channel-1"]

    @pytest.mark.asyncio
    async def test_sync_leaves_the_stored_root_alone_when_the_walk_fails(self):
        """set_payload merges, so writing the array we resolved would replace a
        good root with an empty one on a transient graph error, and the record
        would then match no container filter for a root-scoped connector."""
        gp = _graph(
            keys=["rec-1"],
            records={
                "rec-1": {
                    "connectorId": "c1",
                    "recordGroupId": "thread-1",
                    "connectorName": "SLACK",
                }
            },
            edges=[{"_to": f"{CollectionNames.RECORD_GROUPS.value}/thread-1"}],
        )

        async def edges_from(node_id, _collection, **kwargs):
            if node_id.endswith("/thread-1"):
                raise RuntimeError("graph unavailable")
            return [{"_to": f"{CollectionNames.RECORD_GROUPS.value}/thread-1"}]

        gp.get_edges_from_node = AsyncMock(side_effect=edges_from)
        vdb = AsyncMock()
        vdb.filter_collection = AsyncMock(return_value=object())

        await sync_vector_membership(vdb, _loc(), gp, "vr-1", MagicMock())

        payload = vdb.set_payload.await_args.args[1]
        assert ROOT_RECORD_GROUP_IDS_FIELD not in payload
        # the rest of the membership is still current and must still be written
        assert payload[CONNECTOR_IDS_FIELD] == ["c1"]
        assert payload[RECORD_GROUP_IDS_FIELD] == ["thread-1"]

    @pytest.mark.asyncio
    async def test_a_provider_that_answers_a_failed_walk_read_with_empty_does_not_publish_a_root(self) -> None:
        """The default providers turn a read error into []: the walk must ask to be told, or the group it started from reads as the root."""
        gp = _graph(
            keys=["rec-1"],
            records={"rec-1": {"connectorId": "c1", "recordGroupId": "thread-1", "connectorName": "SLACK"}},
            edges=[{"_to": f"{CollectionNames.RECORD_GROUPS.value}/thread-1"}],
        )

        async def edges_from(node_id, _collection, *, raise_on_error=False, **kwargs) -> list[dict]:
            if node_id.endswith("/thread-1"):  # the walk's first hop
                if raise_on_error:
                    raise RuntimeError("graph unavailable")
                return []  # what the providers do otherwise
            return [{"_to": f"{CollectionNames.RECORD_GROUPS.value}/thread-1"}]

        gp.get_edges_from_node = AsyncMock(side_effect=edges_from)
        vdb = AsyncMock()
        vdb.filter_collection = AsyncMock(return_value=object())

        await sync_vector_membership(vdb, _loc(), gp, "vr-1", MagicMock())

        assert ROOT_RECORD_GROUP_IDS_FIELD not in vdb.set_payload.await_args.args[1]  # not "thread-1 is its own root"

    @pytest.mark.asyncio
    async def test_sync_does_not_walk_edges_for_other_connectors(self):
        """The walk is one graph call per group; only root-scoped connectors
        can use the result, so everyone else must not pay for it."""
        gp = _graph(
            keys=["rec-1"],
            records={"rec-1": {"connectorId": "c1", "recordGroupId": "g1",
                               "connectorName": "DRIVE"}},
            edges=[{"_to": f"{CollectionNames.RECORD_GROUPS.value}/g1"}],
        )
        before = gp.get_edges_from_node.await_count if hasattr(
            gp.get_edges_from_node, "await_count") else 0
        vdb = AsyncMock()
        vdb.filter_collection = AsyncMock(return_value=object())

        await sync_vector_membership(vdb, _loc(), gp, "vr-1", MagicMock())

        # one call per record for its belongsTo edges, none for the root walk
        assert gp.get_edges_from_node.await_count - before == 1
        assert vdb.set_payload.await_args.args[1][ROOT_RECORD_GROUP_IDS_FIELD] == []

    @pytest.mark.asyncio
    async def test_sync_skips_empty_vrid(self):
        vdb = AsyncMock()
        await sync_vector_membership(vdb, _loc(), _graph(), "", MagicMock())
        vdb.set_payload.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_rewrite_when_records_remain(self):
        gp = _graph(
            keys=["rec-1"],
            records={"rec-1": {"connectorId": "c1"}},
            edges=[],
        )
        vdb = AsyncMock()
        vdb.filter_collection = AsyncMock(return_value=MagicMock())

        result = await rewrite_or_delete_virtual_record(
            vdb, _loc(), gp, "vr-1", MagicMock()
        )

        assert result == "rewritten"
        vdb.set_payload.assert_awaited_once()
        vdb.delete_points.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_delete_when_none_remain(self):
        gp = _graph(keys=[])
        vdb = AsyncMock()
        vdb.filter_collection = AsyncMock(return_value=MagicMock())
        vdb.scroll = AsyncMock(return_value=ScrollResult(points=[], next_offset=None))
        vdb.other_orgs_hold_virtual_record = AsyncMock(return_value=None)  # answered by the scroll

        result = await rewrite_or_delete_virtual_record(
            vdb, _loc(), gp, "vr-1", MagicMock()
        )

        assert result == "deleted"
        gp.delete_nodes.assert_awaited_once()
        vdb.delete_points.assert_awaited_once()
        vdb.set_payload.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_unreadable_graph_does_not_delete_the_vectors(self):
        """An empty answer here deletes this virtual record's points from
        every managed collection, and then the mapping -- which the code's own
        comment calls the way an orphaned point set is found again. A graph
        that cannot be read answered empty, so a restart destroyed the vectors
        of records that were perfectly alive, leaving them indexed, COMPLETED
        and absent from every search.
        """
        gp = _graph(keys=[])

        async def unreadable_graph(*_args, raise_on_error: bool = False, **_kwargs):
            # What both providers do: swallow and answer [] unless asked not
            # to. A double that raised either way would pass without the fix.
            if raise_on_error:
                raise RuntimeError("graph is restarting")
            return []

        gp.get_records_by_virtual_record_id = AsyncMock(side_effect=unreadable_graph)
        vdb = AsyncMock()
        vdb.filter_collection = AsyncMock(return_value=MagicMock())

        with pytest.raises(RuntimeError):
            await rewrite_or_delete_virtual_record(
                vdb, _loc(), gp, "vr-1", MagicMock()
            )

        vdb.delete_points.assert_not_awaited()
        gp.delete_nodes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_collection_listing_keeps_the_mapping(self):
        """Both graph reads succeed and find no records, so deleting is right --
        but listing the collections fails. Unless strict, that listing answers
        [] exactly like a deployment with nothing in it, the loop deletes from
        nowhere, and the mapping row is dropped with the points still there.
        """
        gp = _graph(keys=[])
        gp.delete_nodes = AsyncMock()

        class _UnlistableCollections:
            # What list_managed_collections does: degrade to [] unless strict.
            # A double that raised either way would pass without the fix.
            async def all_collections(self, *, fresh=False, strict=False):
                if strict:
                    raise RuntimeError("vector DB unreachable")
                return []

        vdb = AsyncMock()
        vdb.filter_collection = AsyncMock(return_value=MagicMock())

        with pytest.raises(RuntimeError):
            await rewrite_or_delete_virtual_record(
                vdb, _UnlistableCollections(), gp, "vr-1", MagicMock()
            )

        vdb.delete_points.assert_not_awaited()
        gp.delete_nodes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_graph_that_fails_only_on_the_confirming_read_does_not_delete(self):
        """The confirming re-read is its own call site. The candidate pass
        reads a genuinely empty result and the graph goes down in the half
        second before the confirmation, which is the window that read exists
        to cover.
        """
        gp = _graph(keys=[])
        calls = {"n": 0}

        async def fails_on_the_second_read(*_args, raise_on_error=False, **_kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return []
            if raise_on_error:
                raise RuntimeError("graph went down between the two reads")
            return []

        gp.get_records_by_virtual_record_id = AsyncMock(
            side_effect=fails_on_the_second_read
        )
        vdb = AsyncMock()
        vdb.filter_collection = AsyncMock(return_value=MagicMock())

        with pytest.raises(RuntimeError):
            await rewrite_or_delete_virtual_record(
                vdb, _loc(), gp, "vr-1", MagicMock()
            )

        assert calls["n"] == 2
        vdb.delete_points.assert_not_awaited()
        gp.delete_nodes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_points_go_before_the_release_of_the_mapping(self):
        gp = _graph(keys=[])
        release = AsyncMock(return_value=[])
        vdb = AsyncMock()
        vdb.filter_collection = AsyncMock(return_value=MagicMock())
        vdb.other_orgs_hold_virtual_record = AsyncMock(return_value=False)
        order: list[str] = []
        vdb.delete_points = AsyncMock(side_effect=lambda **_k: order.append("points"))
        release.side_effect = lambda ids: order.append("release") or []

        result = await rewrite_or_delete_virtual_record(
            vdb, _loc(), gp, "vr-1", MagicMock(), release_mapping=release
        )

        assert result == "deleted"
        assert order == ["points", "release"]
        release.assert_awaited_once_with(["vr-1"])


class TestVectorStoreBindMembership:
    @pytest.mark.asyncio
    async def test_bind_resolves_from_graph(self):
        from app.modules.transformers.vectorstore import VectorStore
        from app.services.vector_db.models import VectorDBCapabilities

        mock_vdb = with_write_path_defaults(AsyncMock())
        mock_vdb.get_capabilities = MagicMock(return_value=VectorDBCapabilities())
        mock_vdb.get_service_name = MagicMock(return_value="mock")
        vs = VectorStore(
            logger=MagicMock(),
            config_service=AsyncMock(),
            graph_provider=_graph(
                keys=["rec-1"],
                records={"rec-1": {"connectorId": "conn-1", "recordGroupId": "rg-1"}},
                edges=[{"_to": f"{CollectionNames.RECORD_GROUPS.value}/rg-1"}],
            ),
            collection_registry=_make_collection_registry(),
            vector_db_service=mock_vdb,
        )

        tokens = await vs._bind_membership("vr-1")
        try:
            payload = vector_point_payload({"orgId": "o"}, "chunk")
        finally:
            reset_membership_context(tokens)

        assert payload[CONNECTOR_IDS_FIELD] == ["conn-1"]
        assert payload[RECORD_GROUP_IDS_FIELD] == ["rg-1"]

    @pytest.mark.asyncio
    async def test_bind_failure_raises_instead_of_writing_empty(self):
        """A resolve failure must not look like legitimately-empty membership.

        Points written with empty arrays are indistinguishable from a KB record
        that genuinely has no groups, so only a backfill could repair them.
        """
        from app.exceptions.indexing_exceptions import VectorStoreError
        from app.modules.transformers.vectorstore import VectorStore
        from app.services.vector_db.models import VectorDBCapabilities

        mock_vdb = with_write_path_defaults(AsyncMock())
        mock_vdb.get_capabilities = MagicMock(return_value=VectorDBCapabilities())
        mock_vdb.get_service_name = MagicMock(return_value="mock")
        gp = AsyncMock()
        gp.get_records_by_virtual_record_id = AsyncMock(side_effect=RuntimeError("graph down"))
        vs = VectorStore(
            logger=MagicMock(),
            config_service=AsyncMock(),
            graph_provider=gp,
            collection_registry=_make_collection_registry(),
            vector_db_service=mock_vdb,
        )

        with pytest.raises(VectorStoreError):
            await vs._bind_membership("vr-1")


class TestPayloadKeywordIndexes:
    def test_indexes_include_membership_fields(self):
        from app.services.vector_db.const.const import PAYLOAD_KEYWORD_INDEXES

        fields = [name for name, _ in PAYLOAD_KEYWORD_INDEXES]
        assert CONNECTOR_IDS_FIELD in fields
        assert RECORD_GROUP_IDS_FIELD in fields
        assert "metadata.virtualRecordId" in fields
        assert "metadata.orgId" in fields



class TestMembershipConcurrency:
    """Concurrent writers for one VRID must not let the staler read win."""

    @pytest.mark.asyncio
    async def test_syncs_for_one_vrid_are_serialised(self):
        """read→write must be atomic per VRID.

        Unserialised, both callers read before either writes, so the staler read
        overwrites the fresher one and an instance is dropped for good.
        """
        import asyncio

        from app.services.vector_db.membership import sync_vector_membership

        trace = []
        recs = {"r1": {"connectorId": "c1"}, "r2": {"connectorId": "c2"}}
        state = {"keys": ["r1"]}

        gp = AsyncMock()

        async def _keys(vrid, *a, **k):
            trace.append("read")
            return list(state["keys"])

        async def _doc(key, collection):
            await asyncio.sleep(0.01)  # yield between read and write
            return recs.get(key)

        gp.get_records_by_virtual_record_id = AsyncMock(side_effect=_keys)
        gp.get_document = AsyncMock(side_effect=_doc)
        gp.get_edges_from_node = AsyncMock(return_value=[])

        vdb = AsyncMock()
        vdb.filter_collection = AsyncMock(return_value=MagicMock())

        async def _set_payload(collection, payload, filt):
            trace.append("write")
            # a second instance appears once the first write has happened
            state["keys"] = ["r1", "r2"]

        vdb.set_payload = AsyncMock(side_effect=_set_payload)

        await asyncio.gather(
            sync_vector_membership(vdb, _loc(), gp, "vr-1", None),
            sync_vector_membership(vdb, _loc(), gp, "vr-1", None),
        )

        assert trace == ["read", "write", "read", "write"], (
            f"read/write interleaved across callers: {trace}"
        )

    @pytest.mark.asyncio
    async def test_different_vrids_are_not_serialised(self):
        """The lock is per VRID; unrelated records must still run concurrently."""
        import asyncio

        from app.services.vector_db.membership import sync_vector_membership

        active = {"n": 0, "max": 0}
        gp = _graph(keys=["r1"], records={"r1": {"connectorId": "c1"}}, edges=[])
        vdb = AsyncMock()
        vdb.filter_collection = AsyncMock(return_value=MagicMock())

        async def _set_payload(collection, payload, filt):
            active["n"] += 1
            active["max"] = max(active["max"], active["n"])
            await asyncio.sleep(0.01)
            active["n"] -= 1

        vdb.set_payload = AsyncMock(side_effect=_set_payload)

        await asyncio.gather(
            sync_vector_membership(vdb, _loc(), gp, "vr-a", None),
            sync_vector_membership(vdb, _loc(), gp, "vr-b", None),
        )
        assert active["max"] == 2, "different VRIDs should not block each other"

    @pytest.mark.asyncio
    async def test_rewrite_or_delete_does_not_deadlock(self):
        """rewrite path calls the sync body; a reentrant acquire would hang."""
        import asyncio

        gp = _graph(keys=["r1"], records={"r1": {"connectorId": "c1"}}, edges=[])
        vdb = AsyncMock()
        vdb.filter_collection = AsyncMock(return_value=MagicMock())

        result = await asyncio.wait_for(
            rewrite_or_delete_virtual_record(vdb, _loc(), gp, "vr-1", None),
            timeout=5,
        )
        assert result == "rewritten"


class TestVridWriteLocks:
    """The re-read and the write are one critical section per VRID.

    The connector purge computes a point's new membership from what it reads,
    so anything that escapes this block is a lost update.
    """

    @pytest.mark.asyncio
    async def test_locks_are_taken_in_sorted_order(self):
        """Two batches overlapping in opposite order would otherwise each hold
        the lock the other wants."""
        import app.services.vector_db.membership as m

        recorded = []
        original = m._vrid_lock

        def _recording(virtual_record_id):
            recorded.append(virtual_record_id)
            return original(virtual_record_id)

        m._vrid_lock = _recording
        try:
            async with m.vrid_write_locks(["vr-c", "vr-a", "vr-b"]):
                pass
        finally:
            m._vrid_lock = original

        assert recorded == ["vr-a", "vr-b", "vr-c"], recorded

    @pytest.mark.asyncio
    async def test_overlapping_batches_in_opposite_order_both_finish(self):
        """The smoke test for the property above: sorted acquisition means one
        batch always wins outright instead of the two wedging each other."""
        import asyncio

        from app.services.vector_db.membership import vrid_write_locks

        async def _batch(ids):
            async with vrid_write_locks(ids):
                await asyncio.sleep(0)

        await asyncio.wait_for(
            asyncio.gather(_batch(["vr-a", "vr-b"]), _batch(["vr-b", "vr-a"])),
            timeout=5,
        )

    @pytest.mark.asyncio
    async def test_no_read_happens_before_the_lock(self):
        """The whole point of the fix. While another writer holds one of the
        batch's VRIDs, the batch must not have looked at anything yet."""
        import asyncio

        from app.services.vector_db.membership import _vrid_lock, vrid_write_locks

        held = _vrid_lock("vr-b")  # strong ref: the registry is weak-valued
        await held.acquire()
        entered = {"yes": False}

        async def _batch():
            async with vrid_write_locks(["vr-a", "vr-b"]):
                entered["yes"] = True

        task = asyncio.create_task(_batch())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert entered["yes"] is False, "entered the block while vr-b was held"

        held.release()
        await asyncio.wait_for(task, timeout=5)
        assert entered["yes"] is True

    @pytest.mark.asyncio
    async def test_the_write_half_does_not_take_the_lock_again(self):
        """It is called from inside the block, and asyncio.Lock is not
        reentrant — a locking write half would wedge every batch."""
        import asyncio

        from app.services.vector_db.membership import (
            vrid_write_locks,
            write_membership_batch_locked,
        )

        vdb = AsyncMock()
        vdb.filter_collection = AsyncMock(return_value=MagicMock())

        async with vrid_write_locks(["vr-a"]):
            await asyncio.wait_for(
                write_membership_batch_locked(
                    vdb, "records", ["vr-a"], ["conn-2"], None, None
                ),
                timeout=5,
            )

        vdb.set_payload.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_locks_are_released_when_the_body_raises(self):
        """A disconnect mid-read must not strand every VRID in the batch."""
        from app.services.vector_db.membership import _vrid_lock, vrid_write_locks

        with pytest.raises(ConnectionError):
            async with vrid_write_locks(["vr-a", "vr-b"]):
                raise ConnectionError("vector db gone")

        still_held = [v for v in ("vr-a", "vr-b") if _vrid_lock(v).locked()]
        assert still_held == [], still_held

    @pytest.mark.asyncio
    async def test_locks_are_released_when_cancelled(self):
        import asyncio

        from app.services.vector_db.membership import _vrid_lock, vrid_write_locks

        started = asyncio.Event()

        async def _hold():
            async with vrid_write_locks(["vr-cancel"]):
                started.set()
                await asyncio.sleep(3600)

        task = asyncio.create_task(_hold())
        await started.wait()
        assert _vrid_lock("vr-cancel").locked()

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not _vrid_lock("vr-cancel").locked()

    @pytest.mark.asyncio
    async def test_a_timeout_during_the_read_releases_every_lock(self):
        """The timeout covers the whole block, not just acquisition, so it can
        fire while the caller is mid-read — with every lock still held."""
        import asyncio

        import app.services.vector_db.membership as m

        original = m.MEMBERSHIP_LOCK_TIMEOUT_SECONDS
        m.MEMBERSHIP_LOCK_TIMEOUT_SECONDS = 0.05
        try:
            with pytest.raises(asyncio.TimeoutError):
                async with m.vrid_write_locks(["vr-t1", "vr-t2"]):
                    await asyncio.sleep(1)
        finally:
            m.MEMBERSHIP_LOCK_TIMEOUT_SECONDS = original

        still_held = [v for v in ("vr-t1", "vr-t2") if m._vrid_lock(v).locked()]
        assert still_held == [], still_held


class TestMembershipLockRelease:
    """The lock must never survive the operation that took it."""

    @pytest.mark.asyncio
    async def test_released_when_vector_db_raises(self):
        """A disconnect mid-write must not strand the lock."""
        import asyncio

        from app.services.vector_db.membership import (
            _vrid_lock,
            sync_vector_membership,
        )

        gp = _graph(keys=["r1"], records={"r1": {"connectorId": "c1"}}, edges=[])
        vdb = AsyncMock()
        vdb.filter_collection = AsyncMock(return_value=MagicMock())
        vdb.set_payload = AsyncMock(side_effect=ConnectionError("vector db gone"))

        with pytest.raises(ConnectionError):
            await sync_vector_membership(vdb, _loc(), gp, "vr-err", None)

        assert not _vrid_lock("vr-err").locked()
        # and the VRID is still usable afterwards
        vdb.set_payload = AsyncMock()
        await asyncio.wait_for(
            sync_vector_membership(vdb, _loc(), gp, "vr-err", None), timeout=5
        )

    @pytest.mark.asyncio
    async def test_released_on_cancellation(self):
        """Consumer shutdown cancels in-flight tasks; the lock must come back."""
        import asyncio

        from app.services.vector_db.membership import (
            _vrid_lock,
            sync_vector_membership,
        )

        started = asyncio.Event()
        gp = _graph(keys=["r1"], records={"r1": {"connectorId": "c1"}}, edges=[])
        vdb = AsyncMock()
        vdb.filter_collection = AsyncMock(return_value=MagicMock())

        async def _hang(*a, **k):
            started.set()
            await asyncio.sleep(3600)

        vdb.set_payload = AsyncMock(side_effect=_hang)

        task = asyncio.create_task(
            sync_vector_membership(vdb, _loc(), gp, "vr-cancel", None)
        )
        await started.wait()
        assert _vrid_lock("vr-cancel").locked()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert not _vrid_lock("vr-cancel").locked()

    @pytest.mark.asyncio
    async def test_hung_write_does_not_block_the_vrid_forever(self):
        """A stuck call expires instead of wedging every later write."""
        import asyncio

        from app.services.vector_db import membership as m

        gp = _graph(keys=["r1"], records={"r1": {"connectorId": "c1"}}, edges=[])
        vdb = AsyncMock()
        vdb.filter_collection = AsyncMock(return_value=MagicMock())

        async def _hang(*a, **k):
            await asyncio.sleep(3600)

        vdb.set_payload = AsyncMock(side_effect=_hang)

        original = m.MEMBERSHIP_LOCK_TIMEOUT_SECONDS
        m.MEMBERSHIP_LOCK_TIMEOUT_SECONDS = 0.05
        try:
            with pytest.raises(asyncio.TimeoutError):
                await m.sync_vector_membership(vdb, _loc(), gp, "vr-hang", None)
            assert not m._vrid_lock("vr-hang").locked()
        finally:
            m.MEMBERSHIP_LOCK_TIMEOUT_SECONDS = original


class TestDeleteConfirmation:
    """A stale 'no records remain' read must not destroy embeddings."""

    @pytest.mark.asyncio
    async def test_lagging_read_does_not_delete(self):
        """First read is empty (follower lag), second sees the record."""
        from app.services.vector_db import membership as m

        reads = [[], ["r1"]]
        gp = AsyncMock()
        gp.get_records_by_virtual_record_id = AsyncMock(
            side_effect=lambda *a, **k: reads.pop(0) if reads else ["r1"]
        )
        gp.get_document = AsyncMock(return_value={"connectorId": "c1"})
        gp.get_edges_from_node = AsyncMock(return_value=[])

        vdb = AsyncMock()
        vdb.filter_collection = AsyncMock(return_value=MagicMock())

        original = m.EMPTY_CONFIRM_DELAY_SECONDS
        m.EMPTY_CONFIRM_DELAY_SECONDS = 0
        try:
            result = await rewrite_or_delete_virtual_record(
                vdb, _loc(), gp, "vr-lag", MagicMock()
            )
        finally:
            m.EMPTY_CONFIRM_DELAY_SECONDS = original

        assert result == "rewritten"
        vdb.delete_points.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_genuinely_empty_still_deletes(self):
        from app.services.vector_db import membership as m

        gp = AsyncMock()
        gp.get_records_by_virtual_record_id = AsyncMock(return_value=[])
        vdb = AsyncMock()
        vdb.filter_collection = AsyncMock(return_value=MagicMock())
        vdb.other_orgs_hold_virtual_record = AsyncMock(return_value=False)

        original = m.EMPTY_CONFIRM_DELAY_SECONDS
        m.EMPTY_CONFIRM_DELAY_SECONDS = 0
        try:
            result = await rewrite_or_delete_virtual_record(
                vdb, _loc(), gp, "vr-gone", None
            )
        finally:
            m.EMPTY_CONFIRM_DELAY_SECONDS = original

        assert result == "deleted"
        vdb.delete_points.assert_awaited_once()
        gp.delete_nodes.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_points_deleted_before_mapping(self):
        """The mapping is how orphaned points are found; it must outlive them."""
        from app.services.vector_db import membership as m

        order = []
        gp = AsyncMock()
        gp.get_records_by_virtual_record_id = AsyncMock(return_value=[])
        gp.delete_nodes = AsyncMock(side_effect=lambda **k: order.append("mapping"))
        vdb = AsyncMock()
        vdb.filter_collection = AsyncMock(return_value=MagicMock())
        vdb.scroll = AsyncMock(return_value=ScrollResult(points=[], next_offset=None))
        vdb.other_orgs_hold_virtual_record = AsyncMock(return_value=None)  # answered by the scroll
        vdb.delete_points = AsyncMock(side_effect=lambda **k: order.append("points"))

        original = m.EMPTY_CONFIRM_DELAY_SECONDS
        m.EMPTY_CONFIRM_DELAY_SECONDS = 0
        try:
            await rewrite_or_delete_virtual_record(vdb, _loc(), gp, "vr-x", None)
        finally:
            m.EMPTY_CONFIRM_DELAY_SECONDS = original

        assert order == ["points", "mapping"], order


class TestQuantizationDefaultsAcrossProviders:
    """INT8 by default, never pinned to RAM — and NONE must actually mean none."""

    def test_collection_config_defaults(self):
        from app.services.vector_db.models import CollectionConfig, QuantizationType

        cfg = CollectionConfig()
        assert cfg.quantization == QuantizationType.SCALAR  # INT8
        assert cfg.quantization_always_ram is False
        assert cfg.on_disk_vectors is True
        assert cfg.on_disk_sparse is True
        assert cfg.on_disk_hnsw is True

    def test_qdrant_builds_int8_not_pinned(self):
        from app.services.vector_db.models import CollectionConfig
        from app.services.vector_db.qdrant.qdrant import _build_quantization_config

        q = _build_quantization_config(CollectionConfig())
        assert q.scalar.type.value == "int8"
        assert q.scalar.always_ram is False

    def test_qdrant_none_means_no_quantization(self):
        from app.services.vector_db.models import CollectionConfig, QuantizationType
        from app.services.vector_db.qdrant.qdrant import _build_quantization_config

        assert (
            _build_quantization_config(
                CollectionConfig(quantization=QuantizationType.NONE)
            )
            is None
        )

    def test_redis_only_supports_float_dtypes(self):
        """Redis cannot express INT8 or an off-RAM copy; FLOAT16 is its lever."""
        from app.services.vector_db.redis.config import (
            _DEFAULT_DENSE_DTYPE,
            _VALID_DENSE_DTYPES,
        )

        assert "INT8" not in _VALID_DENSE_DTYPES
        assert _DEFAULT_DENSE_DTYPE == "FLOAT16"

    def test_opensearch_quantizes_by_default(self):
        from app.services.vector_db.opensearch.config import OpenSearchConfig

        # 7-bit Lucene SQ ≈ Qdrant INT8; Lucene mmaps it, so nothing is pinned.
        assert OpenSearchConfig().quantization_bits == 7


class TestLockIsEventLoopSafe:
    """Indexing runs work on both the main loop and the consumer's worker loop."""

    def test_same_vrid_reused_across_loops_does_not_raise(self):
        """A lock shared across loops raises RuntimeError on the second one.

        The strong reference matters: without it the WeakValueDictionary drops
        the lock when the first loop closes and a fresh one is handed out,
        hiding the collision.
        """
        import asyncio

        from app.services.vector_db.membership import _vrid_lock

        held = []

        async def _use():
            lock = _vrid_lock("vr-cross-loop")
            held.append(lock)  # keep the map entry alive across loops
            async with lock:
                pass

        for _ in range(2):
            loop = asyncio.new_event_loop()
            try:
                loop.run_until_complete(_use())
            finally:
                loop.close()

        # Two loops, two distinct locks — never the same object reused.
        assert held[0] is not held[1]

    def test_lock_still_serialises_within_one_loop(self):
        import asyncio

        from app.services.vector_db.membership import _vrid_lock

        async def _check():
            assert _vrid_lock("vr-same") is _vrid_lock("vr-same")

        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(_check())
        finally:
            loop.close()


class TestResolveFansOut:
    """A deduped VRID must not cost 1 + 2N serial round trips."""

    @pytest.mark.asyncio
    async def test_record_fetches_are_concurrent(self):
        import asyncio

        active = {"n": 0, "max": 0}

        async def _slow(*a, **k):
            active["n"] += 1
            active["max"] = max(active["max"], active["n"])
            await asyncio.sleep(0.01)
            active["n"] -= 1
            return {"connectorId": "c1"}

        gp = AsyncMock()
        gp.get_records_by_virtual_record_id = AsyncMock(
            return_value=["r1", "r2", "r3", "r4"]
        )
        gp.get_document = AsyncMock(side_effect=_slow)
        gp.get_edges_from_node = AsyncMock(return_value=[])

        await resolve_vector_membership(gp, "vr-dup")
        assert active["max"] > 1, "record fetches ran serially"

    @pytest.mark.asyncio
    async def test_results_stay_in_key_order(self):
        recs = {
            "r1": {"connectorId": "c1"},
            "r2": {"connectorId": "c2"},
            "r3": {"connectorId": "c3"},
        }

        async def _doc(key, collection):
            return recs[key]

        gp = AsyncMock()
        gp.get_records_by_virtual_record_id = AsyncMock(return_value=["r1", "r2", "r3"])
        gp.get_document = AsyncMock(side_effect=_doc)
        gp.get_edges_from_node = AsyncMock(return_value=[])

        connectors, _ = await resolve_vector_membership(gp, "vr-order")
        assert connectors == ["c1", "c2", "c3"]


class TestStorageReconcileIsOptIn:
    """The rewrite is expensive and unattended-unsafe; it must not run by default."""

    @pytest.mark.asyncio
    async def test_disabled_by_default(self):
        import os
        from unittest.mock import patch as _patch

        from app.modules.transformers.vectorstore import VectorStore
        from app.services.vector_db.models import VectorDBCapabilities

        vdb = AsyncMock()
        vdb.get_capabilities = MagicMock(return_value=VectorDBCapabilities())
        vdb.get_service_name = MagicMock(return_value="mock")
        vs = VectorStore(
            logger=MagicMock(),
            config_service=AsyncMock(),
            graph_provider=AsyncMock(),
            collection_registry=_make_collection_registry(),
            vector_db_service=vdb,
        )

        with _patch.dict(os.environ, {}, clear=False):
            os.environ.pop("VECTOR_STORAGE_RECONCILE_ENABLED", None)
            await vs._reconcile_storage_layout("records", 1024)

        vdb.reconcile_storage_layout.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_runs_when_operator_opts_in(self):
        import os
        from unittest.mock import patch as _patch

        from app.modules.transformers.vectorstore import VectorStore
        from app.services.vector_db.models import VectorDBCapabilities

        vdb = AsyncMock()
        vdb.get_capabilities = MagicMock(return_value=VectorDBCapabilities())
        vdb.get_service_name = MagicMock(return_value="mock")
        vs = VectorStore(
            logger=MagicMock(),
            config_service=AsyncMock(),
            graph_provider=AsyncMock(),
            collection_registry=_make_collection_registry(),
            vector_db_service=vdb,
        )

        with _patch.dict(os.environ, {"VECTOR_STORAGE_RECONCILE_ENABLED": "true"}):
            await vs._reconcile_storage_layout("records", 1024)

        vdb.reconcile_storage_layout.assert_awaited_once()

    def test_only_green_is_treated_as_settled(self):
        """grey means optimizations are pending; stacking onto it is the bug."""
        from app.services.vector_db.qdrant.qdrant import _optimizers_idle

        def _info(status):
            return MagicMock(status=status, optimizer_status="ok")

        assert _optimizers_idle(_info("green")) is True
        assert _optimizers_idle(_info("grey")) is False
        assert _optimizers_idle(_info("yellow")) is False
        assert _optimizers_idle(_info("red")) is False


class TestDeleteDuringIndexLeavesNoOrphans:
    """The per-VRID lock does not span embed→upsert, and cannot.

    Embedding takes minutes; holding the lock across it would block every delete
    for that whole time. So the window is closed after the fact instead: the
    post-write reconcile decides from the graph, and deletes points whose record
    disappeared while they were being embedded.
    """

    def _vectorstore(self, graph, vdb):
        from app.modules.transformers.vectorstore import VectorStore
        from app.services.vector_db.models import VectorDBCapabilities

        vdb.get_capabilities = MagicMock(return_value=VectorDBCapabilities())
        vdb.get_service_name = MagicMock(return_value="mock")
        return VectorStore(
            logger=MagicMock(),
            config_service=AsyncMock(),
            graph_provider=graph,
            collection_registry=_make_collection_registry(),
            vector_db_service=vdb,
        )

    @pytest.mark.asyncio
    async def test_points_are_removed_when_the_record_vanished_mid_embed(self):
        from app.services.vector_db import membership as m

        gp = AsyncMock()
        gp.get_records_by_virtual_record_id = AsyncMock(return_value=[])
        gp.get_document = AsyncMock(return_value=None)
        gp.get_edges_from_node = AsyncMock(return_value=[])
        gp.delete_nodes = AsyncMock()

        vdb = AsyncMock()
        vdb.filter_collection = AsyncMock(return_value=MagicMock())
        vs = self._vectorstore(gp, vdb)

        original = m.EMPTY_CONFIRM_DELAY_SECONDS
        m.EMPTY_CONFIRM_DELAY_SECONDS = 0
        try:
            # record_id is required: the delete branch is entered only after
            # positively confirming *that* record is gone, never inferred from
            # an empty VRID lookup.
            async def release(_org, vrid) -> None:
                await m.rewrite_or_delete_virtual_record(vdb, vs.collection_locator, gp, vrid, MagicMock(), AsyncMock(return_value=[]))

            vs.release_abandoned_virtual_record = release
            await vs._resync_membership_after_write("vr-gone", "rec-gone")
        finally:
            m.EMPTY_CONFIRM_DELAY_SECONDS = original

        # Without this the points would survive with no VRID→doc mapping to find
        # them, so only a full collection cleanup could ever remove them.
        vdb.delete_points.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_live_record_keeps_its_points(self):
        gp = AsyncMock()
        gp.get_records_by_virtual_record_id = AsyncMock(return_value=["rec-1"])
        gp.get_document = AsyncMock(return_value={"connectorId": "c1"})
        gp.get_edges_from_node = AsyncMock(return_value=[])

        vdb = AsyncMock()
        vdb.filter_collection = AsyncMock(return_value=MagicMock())
        vs = self._vectorstore(gp, vdb)

        await vs._resync_membership_after_write("vr-live", "rec-1")

        vdb.delete_points.assert_not_awaited()
        vdb.set_payload.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_delete_without_a_confirmed_missing_record(self):
        """Not knowing is not the same as knowing it is gone.

        Without this, an unrelated empty VRID lookup would let an ordinary index
        delete the points it had just written.
        """
        gp = AsyncMock()
        gp.get_records_by_virtual_record_id = AsyncMock(return_value=[])
        gp.get_document = AsyncMock(side_effect=ConnectionError("graph flaky"))
        gp.get_edges_from_node = AsyncMock(return_value=[])

        vdb = AsyncMock()
        vdb.filter_collection = AsyncMock(return_value=MagicMock())
        vs = self._vectorstore(gp, vdb)

        await vs._resync_membership_after_write("vr-x", "rec-1")

        vdb.delete_points.assert_not_awaited()


class TestOtherOrgsHoldPoints:
    """A provider that answers the cross-org question itself (pgvector: its reads must name one org) is not scrolled."""

    @pytest.mark.parametrize("answer", [True, False])
    async def test_the_providers_answer_is_used_without_a_scroll(self, answer) -> None:
        from app.services.vector_db.membership import _other_orgs_hold_points

        vdb = AsyncMock()
        vdb.other_orgs_hold_virtual_record = AsyncMock(return_value=answer)
        assert await _other_orgs_hold_points(vdb, ["records"], "vr-1", "org-a") is answer
        vdb.other_orgs_hold_virtual_record.assert_awaited_once_with("vr-1", "org-a")
        vdb.scroll.assert_not_awaited()

    async def test_none_falls_back_to_a_scroll_that_excludes_the_org(self) -> None:
        from app.services.vector_db.membership import _other_orgs_hold_points

        vdb = AsyncMock()
        vdb.other_orgs_hold_virtual_record = AsyncMock(return_value=None)
        vdb.filter_collection = AsyncMock(side_effect=lambda **kw: kw)
        vdb.scroll = AsyncMock(return_value=ScrollResult(points=[VectorPoint(id="p", payload={})], next_offset=None))
        assert await _other_orgs_hold_points(vdb, ["records"], "vr-1", "org-a") is True
        assert vdb.scroll.await_args.kwargs["scroll_filter"] == {"must": {"virtualRecordId": "vr-1"}, "must_not": {"orgId": "org-a"}}


class TestPostIndexResyncFailure:
    """A resync that cannot run asks the per-connector backfill to walk the record's connector again, once: not for a store
    outage (one WARNING per record with no traceback, and the stale marker is what is redone), not while a walk is already
    pending, and not for a connector the backfill gave up on. Anything else stays an ERROR."""

    def _vectorstore(self, vdb: MagicMock, app: dict | None = None) -> "tuple[VectorStore, AsyncMock]":
        import logging

        from app.modules.transformers.vectorstore import VectorStore
        from app.services.vector_db.models import VectorDBCapabilities

        gp = AsyncMock()
        gp.get_records_by_virtual_record_id = AsyncMock(return_value=["rec-1"])
        app_doc = {"_key": "c1", "vectorMembershipBackfilled": True} if app is None else app

        async def get_document(key: str, collection: str) -> dict | None:
            return app_doc if collection == "apps" else {"connectorId": "c1"}

        gp.get_document = AsyncMock(side_effect=get_document)
        gp.get_edges_from_node = AsyncMock(return_value=[])
        gp.update_node = AsyncMock()
        vdb.get_capabilities = MagicMock(return_value=VectorDBCapabilities())
        vdb.get_service_name = MagicMock(return_value="mock")
        vdb.transient_search_error = MagicMock(return_value=None)
        vdb.filter_collection = AsyncMock(return_value=MagicMock())
        return VectorStore(
            logger=logging.getLogger("test.resync"),
            config_service=AsyncMock(),
            graph_provider=gp,
            collection_registry=_make_collection_registry(),
            vector_db_service=vdb,
        ), gp

    @pytest.mark.asyncio
    async def test_a_store_outage_is_one_warning_without_a_traceback_and_arms_no_walk(self, caplog: pytest.LogCaptureFixture) -> None:
        import logging

        vdb = AsyncMock()
        vdb.set_payload = AsyncMock(side_effect=TimeoutError("Deadline Exceeded"))
        vs, gp = self._vectorstore(vdb)

        with caplog.at_level(logging.DEBUG, logger="test.resync"):
            await vs._resync_membership_after_write("vr-1", "rec-1")

        lines = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert [(r.levelno, r.getMessage()) for r in lines] == [(logging.WARNING, "membership.resync_deferred")]
        assert lines[0].exc_info is None and not getattr(lines[0], "exc_text", None)
        assert lines[0].virtual_record_id == "vr-1" and lines[0].record_id == "rec-1"
        gp.update_node.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_any_other_failure_stays_an_error_and_also_asks_for_a_repair(self, caplog: pytest.LogCaptureFixture) -> None:
        import logging

        vdb = AsyncMock()
        vdb.set_payload = AsyncMock(side_effect=ValueError("bad payload"))
        vs, gp = self._vectorstore(vdb)

        with caplog.at_level(logging.DEBUG, logger="test.resync"):
            await vs._resync_membership_after_write("vr-1", "rec-1")

        assert any(r.levelno == logging.ERROR and r.getMessage() == "membership.resync_failed" for r in caplog.records)
        gp.update_node.assert_awaited_once_with("c1", "apps", {"vectorMembershipBackfilled": False})

    @pytest.mark.asyncio
    async def test_a_repair_that_cannot_be_asked_for_is_logged_and_does_not_fail_the_index(self, caplog: pytest.LogCaptureFixture) -> None:
        import logging

        vdb = AsyncMock()
        vdb.set_payload = AsyncMock(side_effect=ValueError("bad payload"))
        vs, gp = self._vectorstore(vdb)
        gp.update_node = AsyncMock(side_effect=ConnectionError("graph down"))

        with caplog.at_level(logging.DEBUG, logger="test.resync"):
            await vs._resync_membership_after_write("vr-1", "rec-1")

        assert any(r.getMessage() == "membership.repair_request_failed" for r in caplog.records)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "app",
        [
            {"_key": "c1", "vectorMembershipBackfilled": True, "vectorMembershipBackfillExhausted": True},
            {"_key": "c1", "vectorMembershipBackfilled": False},
            {"_key": "c1"},
        ],
        ids=["the backfill gave up on it", "a walk is already pending", "it was never backfilled"],
    )
    async def test_a_connector_that_needs_no_new_walk_is_not_rearmed(self, app: dict) -> None:
        vdb = AsyncMock()
        vdb.set_payload = AsyncMock(side_effect=ValueError("bad payload"))
        vs, gp = self._vectorstore(vdb, app=app)
        await vs._resync_membership_after_write("vr-1", "rec-1")
        gp.update_node.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_records_failing_during_an_outage_leave_an_exhausted_connector_unselected(self) -> None:
        """Every record indexed while the store times out fails its resync; none of them puts the connector back in the
        backfill's selection (``vectorMembershipBackfilled != true``)."""
        app = {"_key": "c1", "vectorMembershipBackfilled": True, "vectorMembershipBackfillExhausted": True}
        vdb = AsyncMock()
        vdb.set_payload = AsyncMock(side_effect=TimeoutError("Deadline Exceeded"))
        vs, gp = self._vectorstore(vdb, app=app)
        for n in range(5):
            await vs._resync_membership_after_write(f"vr-{n}", f"rec-{n}")
        gp.update_node.assert_not_awaited()
        assert app["vectorMembershipBackfilled"] is True


def _as_upserted(connectors, groups, roots=(), scope=None) -> dict:
    """What ``vector_point_payload`` stamps on every point of a write bound with this membership."""
    tokens = set_membership_context(connectors, groups, roots, scope)
    try:
        return vector_point_payload({}, "")
    finally:
        reset_membership_context(tokens)


def _edge(group: str) -> dict:
    return {"_to": f"{CollectionNames.RECORD_GROUPS.value}/{group}"}


def _one_record(*groups: str, connector: str = "c1") -> AsyncMock:
    """rec-1 of ``connector`` in ``groups`` (its own group first), the only record of vr-1."""
    return _graph(
        keys=["rec-1"],
        records={"rec-1": {"connectorId": connector, "recordGroupId": groups[0]}},
        edges=[_edge(g) for g in groups],
    )


def _vdb() -> AsyncMock:
    vdb = AsyncMock()
    vdb.filter_collection = AsyncMock(return_value=object())
    return vdb


def _mark():  # noqa: ANN202
    """vr-1's write mark, taken before the write the test then describes with ``written``."""
    from app.services.vector_db.membership import membership_write_mark

    return membership_write_mark("vr-1")


class TestResyncSkipsWhatTheUpsertWrote:
    """The resync after a first full index is given what its upsert stamped on every point. It writes nothing when the
    graph, read under the VRID lock, still resolves exactly that; any difference is written as before."""

    @pytest.mark.asyncio
    async def test_unchanged_membership_writes_nothing(self) -> None:
        vdb = _vdb()
        written = {"records": _as_upserted(["c1"], ["g1"])}
        await sync_vector_membership(vdb, _loc(), _one_record("g1"), "vr-1", MagicMock(), written=written, since=_mark())
        vdb.set_payload.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_without_a_write_mark_it_writes(self) -> None:
        vdb = _vdb()
        written = {"records": _as_upserted(["c1"], ["g1"])}
        await sync_vector_membership(vdb, _loc(), _one_record("g1"), "vr-1", MagicMock(), written=written, since=None)
        vdb.set_payload.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_write_of_the_points_after_the_mark_is_written_over(self) -> None:
        # Another sync wrote vr-1's points after the mark (a move's, between two batches): some points may hold what it wrote,
        # so the resync writes even though the graph is back to what the upsert stamped.
        vdb, mark = _vdb(), _mark()
        await sync_vector_membership(vdb, _loc(), _one_record("g1"), "vr-1", MagicMock())
        written = {"records": _as_upserted(["c1"], ["g1"])}
        await sync_vector_membership(vdb, _loc(), _one_record("g1"), "vr-1", MagicMock(), written=written, since=mark)
        assert vdb.set_payload.await_count == 2

    @pytest.mark.asyncio
    async def test_a_write_that_started_before_the_mark_and_landed_after_it_is_written_over(self) -> None:
        # A sync is counted and sends its set_payload; the index then takes its mark, and the slow write lands old values on
        # points after the mark. The count taken when the write ends makes the resync see it.
        import asyncio

        entered, release = asyncio.Event(), asyncio.Event()

        async def slow_set_payload(*_args, **_kwargs) -> None:
            entered.set()
            await release.wait()

        slow = _vdb()
        slow.set_payload = AsyncMock(side_effect=slow_set_payload)
        straddling = asyncio.create_task(
            sync_vector_membership(slow, _loc(), _one_record("g1"), "vr-2-straddle", MagicMock()),
        )
        await entered.wait()
        from app.services.vector_db.membership import membership_write_mark

        mark = membership_write_mark("vr-2-straddle")
        release.set()
        await straddling
        vdb = _vdb()
        written = {"records": _as_upserted(["c1"], ["g1"])}
        await sync_vector_membership(vdb, _loc(), _one_record("g1"), "vr-2-straddle", MagicMock(), written=written, since=mark)
        vdb.set_payload.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_writes_of_other_virtual_records_do_not_count(self) -> None:
        vdb, mark = _vdb(), _mark()
        await sync_vector_membership(vdb, _loc(), _one_record("g1"), "vr-2", MagicMock())
        written = {"records": _as_upserted(["c1"], ["g1"])}
        await sync_vector_membership(vdb, _loc(), _one_record("g1"), "vr-1", MagicMock(), written=written, since=mark)
        assert vdb.set_payload.await_count == 1  # vr-2's sync only

    def test_the_write_counts_live_only_as_long_as_a_mark(self) -> None:
        import gc

        from app.services.vector_db import membership

        mark = membership.membership_write_mark("vr-held")
        membership._count_writes(["vr-held", "vr-unwatched"])
        assert mark.written_since()
        assert "vr-unwatched" not in membership._vrid_write_counts
        del mark
        gc.collect()
        assert "vr-held" not in membership._vrid_write_counts

    @pytest.mark.asyncio
    async def test_without_what_was_written_it_writes_as_before(self) -> None:
        vdb = _vdb()
        await sync_vector_membership(vdb, _loc(), _one_record("g1"), "vr-1", MagicMock(), written=None)
        vdb.set_payload.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("connectors", "groups", "roots"),
        [(["c2"], ["g1"], []), (["c1"], ["g0"], []), (["c1"], ["g1"], ["r-old"]), (["c1", "c2"], ["g1"], [])],
        ids=["another connector", "another group", "another root", "a connector more"],
    )
    async def test_any_difference_is_written(self, connectors, groups, roots) -> None:
        vdb = _vdb()
        written = {"records": _as_upserted(connectors, groups, roots)}
        await sync_vector_membership(vdb, _loc(), _one_record("g1"), "vr-1", MagicMock(), written=written, since=_mark())
        vdb.set_payload.assert_awaited_once()
        assert vdb.set_payload.await_args.args[1] == {
            CONNECTOR_IDS_FIELD: ["c1"], RECORD_GROUP_IDS_FIELD: ["g1"], ROOT_RECORD_GROUP_IDS_FIELD: [],
        }

    @pytest.mark.asyncio
    async def test_the_order_of_ids_does_not_matter(self) -> None:
        # The filters read these arrays as has-any, so the same ids in another order are the same membership.
        vdb = _vdb()
        written = {"records": _as_upserted(["c1"], ["g2", "g1"])}
        await sync_vector_membership(vdb, _loc(), _one_record("g1", "g2"), "vr-1", MagicMock(), written=written, since=_mark())
        vdb.set_payload.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_shared_group_the_bind_did_not_see_is_written(self) -> None:
        # The bind ran before the graph listed the record under its VRID, so it fell back to the record in hand: its own
        # group only. The graph now also lists a group the record is shared into.
        from app.services.vector_db.membership import resolve_virtual_record_state

        bound = await resolve_virtual_record_state(
            _graph(keys=[]), "vr-1", current_record={"connectorId": "c1", "recordGroupId": "g1"},
        )
        written = {"records": _as_upserted(bound.connector_ids, bound.record_group_ids, bound.root_record_group_ids)}
        vdb = _vdb()
        await sync_vector_membership(vdb, _loc(), _one_record("g1", "g-shared"), "vr-1", MagicMock(), written=written, since=_mark())
        assert vdb.set_payload.await_args.args[1][RECORD_GROUP_IDS_FIELD] == ["g1", "g-shared"]

    @pytest.mark.asyncio
    async def test_a_virtual_record_shared_with_another_org_is_written(self) -> None:
        # The bind reads every org's records of the VRID; the resync only this org's. The points are this org's.
        from app.services.vector_db.membership import resolve_virtual_record_state

        gp = _graph(
            keys=["rec-1", "rec-2"],
            records={
                "rec-1": {"orgId": "org-1", "connectorId": "c1", "recordGroupId": "g1"},
                "rec-2": {"orgId": "org-2", "connectorId": "c2", "recordGroupId": "g2"},
            },
        )

        async def edges_from(node_id, _collection, **_kw) -> list[dict]:
            return [_edge("g1" if node_id.endswith("/rec-1") else "g2")]

        gp.get_edges_from_node = AsyncMock(side_effect=edges_from)
        bound = await resolve_virtual_record_state(gp, "vr-1")
        assert bound.connector_ids == ["c1", "c2"]
        written = {"records": _as_upserted(bound.connector_ids, bound.record_group_ids, bound.root_record_group_ids)}
        vdb = _vdb()
        await sync_vector_membership(vdb, _loc(), gp, "vr-1", MagicMock(), written=written, since=_mark())
        payload = vdb.set_payload.await_args.args[1]
        assert (payload[CONNECTOR_IDS_FIELD], payload[RECORD_GROUP_IDS_FIELD]) == (["c1"], ["g1"])

    @pytest.mark.asyncio
    async def test_an_unresolved_root_is_not_compared(self) -> None:
        # The resync leaves the stored root alone when its walk fails, so only the arrays it would write are compared.
        gp = _graph(
            keys=["rec-1"],
            records={"rec-1": {"connectorId": "c1", "recordGroupId": "thread-1", "connectorName": "SLACK"}},
            edges=[_edge("thread-1")],
        )

        async def edges_from(node_id, _collection, **_kw) -> list[dict]:
            if node_id.endswith("/thread-1"):
                raise RuntimeError("graph unavailable")
            return [_edge("thread-1")]

        gp.get_edges_from_node = AsyncMock(side_effect=edges_from)
        vdb, logger = _vdb(), MagicMock()
        written = {"records": _as_upserted(["c1"], ["thread-1"], ["channel-1"])}
        await sync_vector_membership(vdb, _loc(), gp, "vr-1", logger, written=written, since=_mark())
        vdb.set_payload.assert_not_awaited()
        assert any("rootRecordGroupIds untouched" in str(c.args[0]) for c in logger.warning.call_args_list)

    @pytest.mark.asyncio
    async def test_every_collection_is_written_when_the_upsert_covered_only_one(self) -> None:
        vdb = _vdb()
        written = {"records": _as_upserted(["c1"], ["g1"])}
        await sync_vector_membership(vdb, _loc(("records", "records_2")), _one_record("g1"), "vr-1", MagicMock(), written=written, since=_mark())
        assert [c.args[0] for c in vdb.set_payload.await_args_list] == ["records", "records_2"]

    @pytest.mark.asyncio
    async def test_the_skip_is_one_debug_event_without_ids(self, caplog: pytest.LogCaptureFixture) -> None:
        import logging

        from tests.support.log_capture import assert_not_logged

        logger = logging.getLogger("test.membership.resync")
        written = {"records": _as_upserted(["conn-private"], ["group-private"])}
        with caplog.at_level(logging.DEBUG, logger="test.membership.resync"):
            await sync_vector_membership(
                _vdb(), _loc(), _one_record("group-private", connector="conn-private"), "vr-1", logger, written=written, since=_mark(),
            )
        skipped = [r for r in caplog.records if r.getMessage() == "membership.resync_skipped"]
        assert len(skipped) == 1
        assert skipped[0].levelno == logging.DEBUG
        assert (skipped[0].virtual_record_id, skipped[0].collection_count) == ("vr-1", 1)
        assert_not_logged(caplog.records, "conn-private", "group-private")


class TestResyncSkipWithScopeFields:
    """With scope fields on, the stamp the upsert wrote is compared too (stamp, ids, version and generation)."""

    @pytest.fixture
    def fields(self, monkeypatch: pytest.MonkeyPatch) -> "ScopeFields":
        from app.services.permissions.scope_fields import ScopeFields, Stamp
        from app.services.vector_db import membership

        monkeypatch.setenv("ACL_SCOPE_FIELDS", "on")
        fields = ScopeFields(Stamp.CONTAINER, version=3, generation=7)
        monkeypatch.setattr(membership, "scope_fields_for_state", AsyncMock(return_value=fields))
        return fields

    @pytest.mark.asyncio
    async def test_an_unchanged_stamp_and_membership_write_nothing(self, fields) -> None:
        vdb = _vdb()
        written = {"records": _as_upserted(["c1"], ["g1"], scope=fields)}
        await sync_vector_membership(vdb, _loc(), _one_record("g1"), "vr-1", MagicMock(), written=written, since=_mark())
        vdb.set_payload.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "change",
        [{"generation": 6}, {"version": 2}, {"stamp": "legacy"}, {"path_ids": ("p-1",)}, {"acl_scope": ("u-1",)}, None],
        ids=["generation bumped since the bind", "older version", "another stamp", "other path ids", "other acl scope alone",
             "written without a stamp"],
    )
    async def test_a_different_stamp_writes_the_stamp_then_the_membership(self, fields, change) -> None:
        from dataclasses import replace

        from app.services.permissions.scope_fields import Stamp

        if change is None:
            bound = None
        else:
            bound = replace(fields, **{k: Stamp(v) if k == "stamp" else v for k, v in change.items()})
        vdb = _vdb()
        written = {"records": _as_upserted(["c1"], ["g1"], scope=bound)}
        await sync_vector_membership(vdb, _loc(), _one_record("g1"), "vr-1", MagicMock(), written=written, since=_mark())
        payloads = [c.args[1] for c in vdb.set_payload.await_args_list]
        assert payloads == [fields.to_payload(), {CONNECTOR_IDS_FIELD: ["c1"], RECORD_GROUP_IDS_FIELD: ["g1"], ROOT_RECORD_GROUP_IDS_FIELD: []}]
