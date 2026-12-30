"""Links between records live on their own relationship type:
NODE_RELATION carries hierarchy only, so the knowledge hub and the access check
cannot walk a link as a parent-child edge."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.migrations.record_link_migration import RecordLinkMigrationService
from app.schema.node_validator import NodeSchemaValidator
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.support.config_double import bridge_cas


def _provider(rows=None) -> tuple[Neo4jProvider, list]:
    provider = Neo4jProvider.__new__(Neo4jProvider)
    provider.logger = MagicMock()
    provider.validator = NodeSchemaValidator()
    queries: list = []

    async def execute(query, parameters=None, txn_id=None) -> list:
        queries.append((query, parameters))
        return rows.pop(0) if rows else []

    provider.client = MagicMock()
    provider.client.execute_query = execute
    return provider, queries


def _edge(to_id: str, relation_type: str | None) -> dict:
    edge = {"from_id": "a", "from_collection": "records", "to_id": to_id, "to_collection": "records"}
    if relation_type is not None:
        edge["relationshipType"] = relation_type
    return edge


class TestWritesRouteByType:
    @pytest.mark.asyncio
    async def test_a_link_is_written_as_a_record_link_and_hierarchy_stays(self) -> None:
        provider, queries = _provider()
        await provider.batch_create_edges(
            [_edge("child", "PARENT_CHILD"), _edge("blocked", "BLOCKS"), _edge("untyped", None)],
            CollectionNames.NODE_RELATIONS.value,
        )
        by_target = {
            e["to_key"]: q for q, params in queries for e in params["edges"]
        }
        assert "MERGE (from)-[r:NODE_RELATION]->(to)" in by_target["child"]
        assert "MERGE (from)-[r:NODE_RELATION]->(to)" in by_target["untyped"]
        assert "MERGE (from)-[r:RECORD_LINK {relationshipType: edge.props.relationshipType}]->(to)" in by_target["blocked"]

    @pytest.mark.asyncio
    async def test_other_collections_are_untouched(self) -> None:
        provider, queries = _provider()
        await provider.batch_create_edges([_edge("g", "BLOCKS")], CollectionNames.BELONGS_TO.value)
        assert "RECORD_LINK" not in queries[0][0]

    @pytest.mark.asyncio
    async def test_foreign_keys_are_links(self) -> None:
        provider, queries = _provider()
        await provider.batch_upsert_node_relations([
            {"from_id": "t1", "to_id": "t2", "relationshipType": "FOREIGN_KEY", "constraintName": "fk"},
        ])
        assert len(queries) == 1 and "MERGE (from)-[r:RECORD_LINK " in queries[0][0]


class TestAnEdgeWriteRefreshesTheEndItChanges:
    """A node's listing labels are read from the hierarchy edges into it and the inheritance edges out of it, so one end of a written
    edge can change. A rewrite of the other end does nothing but double the statement the server plans."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["batch_create_edges", "create_edges_if_absent"])
    @pytest.mark.parametrize("count_created", [False, True], ids=["plain", "counted"])
    @pytest.mark.parametrize(("collection", "relation_type", "changed", "unchanged"), [
        (CollectionNames.INHERIT_PERMISSIONS.value, None, "from", "to"),
        (CollectionNames.NODE_RELATIONS.value, "PARENT_CHILD", "to", "from"),
    ], ids=["inheritance", "hierarchy"])
    async def test_create(self, method, count_created, collection, relation_type, changed, unchanged) -> None:
        provider, queries = _provider()
        await getattr(provider, method)([_edge("b", relation_type)], collection, count_created=count_created)
        (query, _params), = queries
        assert query.count(f"CALL ({changed}) {{") == 1
        assert f"CALL ({unchanged}) {{" not in query

    @pytest.mark.asyncio
    async def test_hierarchy_upsert(self) -> None:
        provider, queries = _provider()
        await provider.batch_upsert_node_relations([_edge("b", "PARENT_CHILD")])
        (query, _params), = queries
        assert query.count("CALL (to) {") == 1
        assert "CALL (from) {" not in query

    @pytest.mark.asyncio
    async def test_an_edge_that_changes_no_label_refreshes_neither_end(self) -> None:
        provider, queries = _provider()
        await provider.batch_create_edges([_edge("b", None)], CollectionNames.BELONGS_TO.value)
        await provider.batch_create_edges([_edge("b", "BLOCKS")], CollectionNames.NODE_RELATIONS.value)
        assert len(queries) == 2
        assert all("CALL (" not in query for query, _params in queries)


class TestReadsCoverBoth:
    def test_node_relations_reads_cover_links(self) -> None:
        assert Neo4jProvider._rel_pattern(CollectionNames.NODE_RELATIONS.value) == "NODE_RELATION|RECORD_LINK"
        assert Neo4jProvider._rel_pattern(CollectionNames.BELONGS_TO.value) == "BELONGS_TO"

    @pytest.mark.asyncio
    async def test_link_cleanup_reaches_record_links(self) -> None:
        provider, queries = _provider(rows=[[{"deleted_count": 2}]])
        deleted = await provider.delete_edges_by_relationship_types(
            "a", "records", CollectionNames.NODE_RELATIONS.value, ["BLOCKS"],
        )
        assert deleted == 2 and "NODE_RELATION|RECORD_LINK" in queries[0][0]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("collection", "types", "rewrites"), [
        (CollectionNames.NODE_RELATIONS.value, ["BLOCKS", "LINKED_TO"], False),
        (CollectionNames.NODE_RELATIONS.value, ["MODIFIES"], False),
        (CollectionNames.NODE_RELATIONS.value, ["PARENT_CHILD"], True),
        (CollectionNames.NODE_RELATIONS.value, ["BLOCKS", "ATTACHMENT"], True),
        (CollectionNames.INHERIT_PERMISSIONS.value, ["BLOCKS"], True),
    ], ids=["links", "modifies", "hierarchy", "mixed", "inherit-edges"])
    async def test_only_a_delete_that_can_change_the_tree_rewrites_the_listing_labels(
        self, collection: str, types: list[str], rewrites: bool,
    ) -> None:
        """The rewrite is most of the statement, and a link is no part of the tree: a link delete does not carry it."""
        provider, queries = _provider(rows=[[{"deleted_count": 1}]])
        assert await provider.delete_edges_by_relationship_types("a", "records", collection, types) == 1
        (query, params), = queries
        assert params == {"from_id": "a", "relationship_types": types}
        assert "DELETE rel" in query and "AS deleted_count" in query
        assert ("KhInherits" in query, "khOrd" in query) == (rewrites, rewrites)

    @pytest.mark.asyncio
    async def test_a_failed_link_cleanup_raises_when_asked_and_reads_as_zero_otherwise(self) -> None:
        """0 also means "nothing to delete": a caller that writes replacements next asks for the failure."""
        provider, _ = _provider()

        async def down(query, parameters=None, txn_id=None) -> list:
            raise ConnectionError("neo4j unavailable")

        provider.client.execute_query = down
        args = ("a", "records", CollectionNames.NODE_RELATIONS.value, ["MODIFIES"])
        assert await provider.delete_edges_by_relationship_types(*args) == 0
        with pytest.raises(ConnectionError):
            await provider.delete_edges_by_relationship_types(*args, raise_on_error=True)

    @pytest.mark.asyncio
    async def test_a_single_pair_delete_stays_on_the_hierarchy(self) -> None:
        """Re-parenting deletes the old hierarchy edge; a link between the same
        pair must survive it."""
        provider, queries = _provider(rows=[[{"deleted": 1}]])
        await provider.delete_edge("p", "records", "c", "records", CollectionNames.NODE_RELATIONS.value)
        assert "RECORD_LINK" not in queries[0][0]


class TestMigration:
    @pytest.mark.asyncio
    async def test_the_split_is_one_scan_committed_in_batches(self) -> None:
        provider, queries = _provider(rows=[[{"n": 1007}]])
        assert await provider.split_link_edges(batch_size=500) == {"migrated": 1007}
        (query, params), = queries
        assert "coalesce(r.relationshipType, r.relationType)" in query
        assert "IN TRANSACTIONS OF 500 ROWS" in query
        assert params["hierarchy"] == ["ATTACHMENT", "PARENT_CHILD"]

    @pytest.mark.asyncio
    async def test_the_split_keeps_the_upsert_key(self) -> None:
        """Two foreign keys between the same tables differ by constraint name."""
        provider, queries = _provider(rows=[[{"n": 0}]])
        await provider.split_link_edges()
        assert "{relationshipType: t, constraintName: coalesce(r.constraintName, '')}" in queries[0][0]

    @staticmethod
    def _service(provider, done=False) -> tuple[RecordLinkMigrationService, MagicMock]:
        config = MagicMock()
        config.get_config = AsyncMock(return_value={"done": True} if done else None)
        bridge_cas(config)
        config.set_config = AsyncMock()
        bridge_cas(config)
        return RecordLinkMigrationService(provider, config, MagicMock()), config

    @pytest.mark.asyncio
    async def test_the_flag_is_set_after_a_successful_run(self) -> None:
        provider = MagicMock()
        provider.split_link_edges = AsyncMock(return_value={"migrated": 3})
        service, config = self._service(provider)
        assert await service.migrate() == {"success": True, "migrated": 3}
        assert config.set_config.await_args.args[0] == "/migrations/record_link_v1"

    @pytest.mark.asyncio
    async def test_a_backend_without_the_split_is_skipped_and_not_flagged(self) -> None:
        provider = MagicMock()
        provider.split_link_edges = AsyncMock(side_effect=NotImplementedError)
        service, config = self._service(provider)
        result = await service.migrate()
        assert result["success"] and result["unsupported"]
        config.set_config.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_failure_is_retried_next_startup(self) -> None:
        provider = MagicMock()
        provider.split_link_edges = AsyncMock(side_effect=RuntimeError("down"))
        service, config = self._service(provider)
        assert (await service.migrate())["success"] is False
        config.set_config.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_finished_migration_does_not_run_again(self) -> None:
        provider = MagicMock()
        provider.split_link_edges = AsyncMock()
        service, _ = self._service(provider, done=True)
        assert (await service.migrate())["skipped"] is True
        provider.split_link_edges.assert_not_called()
