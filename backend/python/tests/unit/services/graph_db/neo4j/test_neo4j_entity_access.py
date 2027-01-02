"""Neo4j entity-access queries: permission scoping for knowledge-graph entity search.

These run against a mocked client, so they pin the contract callers rely on
(fail-closed errors, every ref present in the result, org/connector filters in
the Cypher) rather than Cypher semantics.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import Connectors
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.services.graph_db.common.utils import (
    CONTAINER_INHERIT_MAX_DEPTH,
    ENTITY_CANDIDATE_SCAN_CAP,
)
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.support.neo4j_walk_fake import WalkClient


def _provider(rows: list[dict] | Exception | None = None) -> Neo4jProvider:
    p = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    p.client = AsyncMock()
    if isinstance(rows, Exception):
        p.client.execute_query = AsyncMock(side_effect=rows)
    else:
        p.client.execute_query = AsyncMock(return_value=rows or [])
    return p


def _queries(p: Neo4jProvider) -> list[str]:
    return [c.args[0] for c in p.client.execute_query.call_args_list]


class TestGetEntityAccessContext:
    @pytest.mark.asyncio
    async def test_unknown_user_returns_none(self) -> None:
        p = _provider([])
        assert await p.get_entity_access_context("u1", "org1") is None

    @pytest.mark.asyncio
    async def test_returns_shaped_context(self) -> None:
        app = {"id": "a1", "name": "Drive", "type": "DRIVE", "permissionModel": None}
        p = _provider([{"user_key": "uk1", "apps": [app], "record_group_ids": ["rg1", "rg2"]}])
        ctx = await p.get_entity_access_context("u1", "org1")
        assert ctx == {"user_key": "uk1", "apps": [app], "record_group_ids": ["rg1", "rg2"]}

    @pytest.mark.asyncio
    async def test_binds_parameters_and_transaction(self) -> None:
        p = _provider([])
        await p.get_entity_access_context("u1", "org1", transaction="txn-1")
        call = p.client.execute_query.call_args
        assert call.kwargs["parameters"] == {
            "user_id": "u1",
            "org_id": "org1",
            p._KH_LISTS: {"source_ids": [], "exclude_app_ids": []},
            "kb_type": Connectors.KNOWLEDGE_BASE.value,
        }
        assert call.kwargs["txn_id"] == "txn-1"

    @pytest.mark.asyncio
    async def test_excluded_apps_are_bound_and_filtered(self) -> None:
        p = _provider([])
        await p.get_entity_access_context("u1", "org1", exclude_app_ids=frozenset({"demo-1"}))
        assert p.client.execute_query.call_args.kwargs["parameters"][p._KH_LISTS]["exclude_app_ids"] == ["demo-1"]
        assert f"NOT app.id IN ${p._KH_LISTS}.exclude_app_ids" in _queries(p)[0]

    @pytest.mark.asyncio
    async def test_source_ids_are_bound(self) -> None:
        p = _provider([])
        await p.get_entity_access_context("u1", "org1", ["a1", "kb1"])
        assert p.client.execute_query.call_args.kwargs["parameters"][p._KH_LISTS]["source_ids"] == ["a1", "kb1"]

    @pytest.mark.asyncio
    async def test_query_applies_record_group_scoping(self) -> None:
        p = _provider([])
        await p.get_entity_access_context("u1", "org1")
        query = _queries(p)[0]
        for fragment in (
            "isDeleted",
            "connectorId IN record_level_app_ids",
            "hideChildren",
            f"INHERIT_PERMISSIONS*1..{CONTAINER_INHERIT_MAX_DEPTH}",
            # Records inherit too; the walk must not expand through them.
            # Whole path, not a slice: only this form prunes the expand.
            "all(n IN nodes(p) WHERE n:RecordGroup AND n.connectorId = seed.connectorId)",
            "{type: 'TEAM'}",
            "{type: 'ORG'}",
            "USER_APP_RELATION",
            "rg.orgId = $org_id",
            "child.orgId = $org_id",
            # A hidden KB is reachable only when source_ids names it.
            "coalesce(app.isHidden, false) = false",
            "NOT (coalesce(a.permissionModel, '') = 'APP_LEVEL' AND coalesce(a.accessLimit, '') <> 'CREATOR')",
            # The access limit decides reach; the skipped app messages mark an answer over the app as not exact.
            ".accessLimit, .appMessagesSkipped}",
        ):
            assert fragment in query, fragment

    @pytest.mark.asyncio
    async def test_linked_source_accounts_reach_their_connector(self) -> None:
        p = _provider([])
        await p.get_entity_access_context("u1", "org1")
        query = _queries(p)[0]
        assert "OPTIONAL MATCH (u)-[linked:AUTHENTICATED_AS]->(source_account:User|SourceAccount)" in query
        assert "MATCH (app:App {id: principal.connectorId})" in query
        # USER, group/role and team seeds run per principal, pinned to its connector.
        assert query.count("WITH principal.user AS pu, principal.connectorId AS linked_connector") == 3
        assert query.count("(linked_connector IS NULL OR rg.connectorId = linked_connector)") == 3

    @pytest.mark.asyncio
    async def test_query_failure_propagates(self) -> None:
        """Callers fail closed; swallowing would read as "no access"."""
        p = _provider(RuntimeError("neo4j down"))
        with pytest.raises(RuntimeError, match="neo4j down"):
            await p.get_entity_access_context("u1", "org1")

    @pytest.mark.asyncio
    async def test_missing_client_raises(self) -> None:
        p = _provider([])
        p.client = None
        with pytest.raises(RuntimeError):
            await p.get_entity_access_context("u1", "org1")


class TestGetTaxonomyEntityMembership:
    @pytest.mark.asyncio
    async def test_contract_matches_arango(self) -> None:
        p = _provider([{"id": "t1", "connector_ids": ["c1"], "group_ids": ["g1"]}])

        result = await p.get_taxonomy_entity_membership(
            [{"id": "t1", "type": "topic"}, {"id": "t2", "type": "topic"}], "org1",
        )

        assert result == {
            ("topic", "t1"): {"connectorIds": ["c1"], "recordGroupIds": ["g1"]},
            ("topic", "t2"): {"connectorIds": [], "recordGroupIds": []},
        }
        query = _queries(p)[0]
        assert "OPTIONAL MATCH (rec:Record)-[:BELONGS_TO_TOPIC]->(e)" in query
        assert "rec.orgId = $org_id AND coalesce(rec.isDeleted, false) = false" in query
        assert p.client.execute_query.call_args.kwargs["parameters"] == {
            "refs": [{"id": "t1"}, {"id": "t2"}], "org_id": "org1",
        }

    @pytest.mark.asyncio
    async def test_subcategory_seeks_every_level(self) -> None:
        p = _provider([])
        await p.get_taxonomy_entity_membership([{"id": "s1", "type": "subcategory"}], "org1")
        query = _queries(p)[0]
        for label in ("Subcategories1", "Subcategories2", "Subcategories3"):
            assert f"MATCH (e:{label} {{id: ref.id}})" in query

    @pytest.mark.asyncio
    async def test_unsupported_types_issue_no_query(self) -> None:
        p = _provider([])
        assert await p.get_taxonomy_entity_membership([{"id": "r", "type": "record"}], "o") == {}
        p.client.execute_query.assert_not_called()


class TestGetUnreachedTaxonomyEntities:
    @pytest.mark.asyncio
    async def test_refs_the_query_does_not_return_are_unreached(self) -> None:
        """Only reached refs come back from the CALL; the rest, nodes gone
        included, are the unreached ones."""
        p = _provider([{"id": "t1"}])

        unreached = await p.get_unreached_taxonomy_entities(
            [{"id": "t1", "type": "topic"}, {"id": "t2", "type": "topic"}, {"id": "t2", "type": "topic"}], "org1",
        )

        assert unreached == {("topic", "t2")}
        assert p.client.execute_query.call_args.kwargs["parameters"] == {
            "refs": [{"id": "t1"}, {"id": "t2"}], "org_id": "org1",
        }

    @pytest.mark.asyncio
    async def test_any_live_record_of_the_org_reaches_whatever_its_connector(self) -> None:
        p = _provider([])

        await p.get_unreached_taxonomy_entities([{"id": "t1", "type": "topic"}], "org1")

        (query,) = _queries(p)
        assert "MATCH (rec:Record)-[:BELONGS_TO_TOPIC]->(e)" in query
        assert "rec.orgId = $org_id AND coalesce(rec.isDeleted, false) = false" in query
        assert "connectorId" not in query

    @pytest.mark.asyncio
    async def test_each_entity_stops_at_its_first_live_record(self) -> None:
        p = _provider([])

        await p.get_unreached_taxonomy_entities([{"id": "l1", "type": "language"}], "org1")

        (query,) = _queries(p)
        assert "LIMIT 1" in query
        assert "collect(" not in query

    @pytest.mark.asyncio
    async def test_subcategory_seeks_every_level(self) -> None:
        p = _provider([])

        assert await p.get_unreached_taxonomy_entities([{"id": "s1", "type": "subcategory"}], "org1") == {
            ("subcategory", "s1"),
        }
        query = _queries(p)[0]
        for label in ("Subcategories1", "Subcategories2", "Subcategories3"):
            assert f"MATCH (e:{label} {{id: ref.id}})" in query

    @pytest.mark.asyncio
    async def test_one_query_per_type(self) -> None:
        p = _provider([])

        await p.get_unreached_taxonomy_entities(
            [{"id": "t1", "type": "topic"}, {"id": "c1", "type": "category"}], "org1",
        )

        assert p.client.execute_query.await_count == 2

    @pytest.mark.asyncio
    async def test_no_org_or_no_supported_ref_issues_no_query(self) -> None:
        p = _provider([])
        assert await p.get_unreached_taxonomy_entities([{"id": "t", "type": "topic"}], "") == set()
        assert await p.get_unreached_taxonomy_entities([{"id": "r", "type": "record"}], "o") == set()
        p.client.execute_query.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_failed_query_raises_and_never_reads_as_unreached(self) -> None:
        """Unreached is everything not returned, so an error answered as an
        empty result would delete every point asked about."""
        p = _provider(RuntimeError("neo4j down"))

        with pytest.raises(RuntimeError):
            await p.get_unreached_taxonomy_entities([{"id": "t1", "type": "topic"}], "org1")

    @pytest.mark.asyncio
    async def test_without_a_client_raises(self) -> None:
        p = _provider([])
        p.client = None

        with pytest.raises(RuntimeError):
            await p.get_unreached_taxonomy_entities([{"id": "t1", "type": "topic"}], "org1")


class TestGetEntityCandidateRecords:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "refs, org_id",
        [([], "org1"), ([{"id": "t1", "type": "topic", "connectorIds": ["c1"]}], "")],
    )
    async def test_empty_refs_or_org_issue_no_query(self, refs, org_id) -> None:
        p = _provider([])
        assert await p.get_entity_candidate_records(refs, org_id) == {}
        p.client.execute_query.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_one_query_per_entity_type(self) -> None:
        p = _provider([])
        await p.get_entity_candidate_records(
            [
                {"id": "t1", "type": "topic", "connectorIds": ["c1"]},
                {"id": "t2", "type": "topic", "connectorIds": ["c1"]},
                {"id": "t1", "type": "topic", "connectorIds": ["c2"]},
                {"id": "rg1", "type": "record_group", "connectorIds": ["c1"]},
                {"id": "r1", "type": "record", "connectorIds": ["c1"]},
            ],
            "org1",
        )
        assert p.client.execute_query.await_count == 3
        topic_params = next(
            c.kwargs["parameters"]
            for c in p.client.execute_query.call_args_list
            if ":Topics" in c.args[0]
        )
        assert [r["id"] for r in topic_params["refs"]] == ["t1", "t2"]

    @pytest.mark.asyncio
    async def test_subcategory_matches_every_level(self) -> None:
        p = _provider([])
        await p.get_entity_candidate_records(
            [{"id": "s1", "type": "subcategory", "connectorIds": ["c1"]}], "org1"
        )
        query = _queries(p)[0]
        for label in ("Subcategories1", "Subcategories2", "Subcategories3"):
            assert f":{label} " in query
        assert "BELONGS_TO_CATEGORY" in query

    @pytest.mark.asyncio
    async def test_record_group_is_org_scoped(self) -> None:
        p = _provider([])
        await p.get_entity_candidate_records(
            [{"id": "rg1", "type": "record_group", "connectorIds": ["c1"]}], "org1"
        )
        query = _queries(p)[0]
        assert "e.orgId = $org_id" in query
        assert "(rec:Record)-[:BELONGS_TO]->(e)" in query

    @pytest.mark.asyncio
    async def test_binds_paging_and_record_types(self) -> None:
        p = _provider([])
        await p.get_entity_candidate_records(
            [{"id": "d1", "type": "department", "connectorIds": ["c1"]}],
            "org1",
            record_types=["FILE"],
            limit_per_entity=5,
            offset=10,
            transaction="txn-1",
        )
        call = p.client.execute_query.call_args
        assert call.kwargs["parameters"] == {
            "refs": [{"id": "d1", "connectorIds": ["c1"]}],
            "org_id": "org1",
            "record_types": ["FILE"],
            "offset": 10,
            "limit": 5,
            "scan_cap": ENTITY_CANDIDATE_SCAN_CAP,
            "completed": "COMPLETED",
        }
        assert "rec.indexingStatus = $completed" in call.args[0]
        assert call.kwargs["txn_id"] == "txn-1"
        assert "rec.connectorId IN ref.connectorIds" in call.args[0]

    @pytest.mark.asyncio
    async def test_scan_is_capped_before_the_sort(self) -> None:
        p = _provider([])
        await p.get_entity_candidate_records(
            [{"id": "t1", "type": "topic", "connectorIds": ["c1"]}], "org1",
        )
        query = _queries(p)[0]
        cap = query.index("LIMIT $scan_cap")
        assert query.index("WITH DISTINCT rec") < cap < query.index("ORDER BY")

    @pytest.mark.asyncio
    async def test_unsupported_types_and_empty_ids_are_skipped(self) -> None:
        p = _provider([])
        out = await p.get_entity_candidate_records(
            [
                {"id": "x1", "type": "connector", "connectorIds": ["c1"]},
                {"id": "", "type": "topic", "connectorIds": ["c1"]},
            ],
            "org1",
        )
        assert out == {}
        p.client.execute_query.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_every_queried_ref_is_present(self) -> None:
        row = {"_key": "rec1", "recordName": "Doc", "connectorId": "c1"}
        p = _provider([{"id": "t1", "rows": [row]}])
        out = await p.get_entity_candidate_records(
            [
                {"id": "t1", "type": "topic", "connectorIds": ["c1"]},
                {"id": "t2", "type": "topic", "connectorIds": ["c1"]},
            ],
            "org1",
        )
        assert out == {("topic", "t1"): [row], ("topic", "t2"): []}

    @pytest.mark.asyncio
    async def test_query_failure_propagates(self) -> None:
        p = _provider(RuntimeError("neo4j down"))
        with pytest.raises(RuntimeError, match="neo4j down"):
            await p.get_entity_candidate_records(
                [{"id": "t1", "type": "topic", "connectorIds": ["c1"]}], "org1"
            )


_ALL_METADATA_FILTERS = {
    "departments": ["Engineering"],
    "categories": ["Finance"],
    "subcategories1": ["Tax"],
    "subcategories2": ["VAT"],
    "subcategories3": ["EU"],
    "languages": ["en"],
    "topics": ["Budget"],
}


class TestMetadataFilterLabels:
    """The filters used to match labels that no node carries, so any metadata
    filter silently returned zero records."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "method, args",
        [
            ("_get_virtual_ids_for_connector", ("u1", "org1", "c1")),
            ("_get_kb_virtual_ids", ("u1", "org1", None)),
        ],
    )
    async def test_filters_use_real_taxonomy_labels(self, method, args) -> None:
        p = _provider([])
        if method == "_get_virtual_ids_for_connector":  # the filters sit in the statements that read each level
            walk = WalkClient()
            p.client.execute_query = walk.execute_query
        await getattr(p, method)(*args, _ALL_METADATA_FILTERS)
        query = "\n".join(walk.queries) if method == "_get_virtual_ids_for_connector" else _queries(p)[0]
        for label in (
            ":Departments)",
            ":Categories)",
            ":Subcategories1)",
            ":Subcategories2)",
            ":Subcategories3)",
            ":Languages)",
            ":Topics)",
        ):
            assert label in query, label
        for stale in (":Department)", ":Category)", ":Language)", ":Topic)"):
            assert stale not in query, stale


class TestFilterNodesWithPermissionRole:
    _NODES = [{"id": "r1", "type": "record"}]

    @pytest.mark.asyncio
    async def test_failure_is_swallowed_by_default(self) -> None:
        p = _provider(RuntimeError("neo4j down"))
        assert await p.filter_nodes_with_permission_role(self._NODES, "uk1", "org1") == set()

    @pytest.mark.asyncio
    async def test_failure_is_raised_when_requested(self) -> None:
        """The batch access check behind it raises one error for every failure,
        carrying the cause, so a caller can tell it from "no access"."""
        p = _provider(RuntimeError("neo4j down"))
        with pytest.raises(PermissionVerificationUnavailableError) as raised:
            await p.filter_nodes_with_permission_role(
                self._NODES, "uk1", "org1", raise_on_error=True
            )
        assert isinstance(raised.value.__cause__, RuntimeError)
        assert str(raised.value.__cause__) == "neo4j down" and "neo4j down" not in str(raised.value)

    @pytest.mark.asyncio
    async def test_missing_client_raises_only_when_requested(self) -> None:
        p = _provider([])
        p.client = None
        assert await p.filter_nodes_with_permission_role(self._NODES, "uk1", "org1") == set()
        with pytest.raises(PermissionVerificationUnavailableError):
            await p.filter_nodes_with_permission_role(
                self._NODES, "uk1", "org1", raise_on_error=True
            )


class TestRecordTaxonomyLinksDepartments:
    """Label and permission reads leave departments out; the record-delete
    cleanup asks for them, since a department has an entity point too."""

    @pytest.mark.asyncio
    async def test_departments_are_left_out_by_default(self) -> None:
        p = _provider([])

        await p.get_record_taxonomy_links(["r1"])

        (query,) = _queries(p)
        assert "BELONGS_TO_DEPARTMENT" not in query
        assert "Departments" not in p.client.execute_query.call_args.kwargs["parameters"]["labels"]

    @pytest.mark.asyncio
    async def test_the_delete_cleanup_reads_departments_by_their_name(self) -> None:
        p = _provider([{"recordId": "r1", "entityId": "d1", "nodeLabels": ["Departments"], "name": "Engineering"}])

        rows = await p.get_record_taxonomy_links(["r1"], include_departments=True)

        (query,) = _queries(p)
        assert "BELONGS_TO_DEPARTMENT" in query
        assert "BELONGS_TO_TOPIC" in query
        assert "coalesce(n.name, n.departmentName)" in query
        assert "Departments" in p.client.execute_query.call_args.kwargs["parameters"]["labels"]
        assert [(r["collection"], r["entityId"], r["name"]) for r in rows] == [("departments", "d1", "Engineering")]
