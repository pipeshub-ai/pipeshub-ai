"""Query-shape tests for Arango artifact gallery listing."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider


@pytest.fixture
def provider():
    p = ArangoHTTPProvider(logger=AsyncMock(), config_service=AsyncMock())
    p.http_client = AsyncMock()
    p.execute_query = AsyncMock(side_effect=[[{"id": "a1"}], [{"owned": True, "total": 1}]])
    return p


def _captured_queries(provider) -> list[str]:
    return [call.args[0] for call in provider.execute_query.await_args_list]


class TestArangoListAccessibleArtifactsQueryShape:
    @pytest.mark.asyncio
    async def test_permission_first_from_graph_user_key(self, provider):
        await provider.list_accessible_artifacts(
            user_id="user-key",
            org_id="org-1",
            skip=0,
            limit=50,
            search=None,
            artifact_types=None,
            conversation_id=None,
            date_from=None,
            date_to=None,
            sort_by="createdAtTimestamp",
            sort_order="desc",
        )
        list_query, count_query = _captured_queries(provider)
        assert "permissionEdge._from == @user_from" in list_query
        assert 'record.recordType == "ARTIFACT"' in list_query
        assert "record.orgId == @org_id" in list_query
        assert "record.isDeleted != true" in list_query
        assert '(artifactDoc.visibility == null OR artifactDoc.visibility == "VISIBLE")' in list_query
        assert "artifactDoc.isTemporary != true" in list_query
        assert 'artifactDoc.artifactType != "TOOL_RESULT"' in list_query
        assert "LIMIT @skip, @limit" in list_query
        assert "record._key" in list_query
        assert "users/user-key" == provider.execute_query.await_args_list[0].kwargs["bind_vars"]["user_from"]
        assert "skip" in provider.execute_query.await_args_list[0].kwargs["bind_vars"]
        assert "limit" in provider.execute_query.await_args_list[0].kwargs["bind_vars"]
        count_bind = provider.execute_query.await_args_list[1].kwargs["bind_vars"]
        assert "skip" not in count_bind
        assert "limit" not in count_bind
        assert 'COLLECT owned = permissionEdge.role == "OWNER" WITH COUNT INTO total' in count_query
        assert "LIMIT @skip, @limit" not in count_query

    @pytest.mark.asyncio
    async def test_search_and_filters_bound(self, provider):
        await provider.list_accessible_artifacts(
            user_id="user-key",
            org_id="org-1",
            skip=10,
            limit=20,
            search="Report",
            artifact_types=["IMAGE", "CHART"],
            conversation_id="conv-1",
            date_from=1,
            date_to=2,
            sort_by="name",
            sort_order="asc",
        )
        list_query, count_query = _captured_queries(provider)
        list_bind = provider.execute_query.await_args_list[0].kwargs["bind_vars"]
        count_bind = provider.execute_query.await_args_list[1].kwargs["bind_vars"]
        assert "FILTER (LIKE(LOWER(artifactDoc.name), @search) OR LIKE(LOWER(artifactDoc.logicalName), @search))" in list_query
        assert "artifactDoc.artifactType IN @artifact_types" in list_query
        assert "artifactDoc.conversationId == @conversation_id" in list_query
        assert "record.createdAtTimestamp >= @date_from" in list_query
        assert "record.createdAtTimestamp <= @date_to" in list_query
        assert "record.createdAtTimestamp >= @date_from" in count_query
        assert "record.createdAtTimestamp <= @date_to" in count_query
        assert "SORT artifactDoc.name ASC" in list_query
        assert list_bind["search"] == "%report%"
        assert list_bind["artifact_types"] == ["IMAGE", "CHART"]
        assert list_bind["conversation_id"] == "conv-1"
        assert list_bind["date_from"] == 1
        assert list_bind["date_to"] == 2
        assert list_bind["skip"] == 10
        assert list_bind["limit"] == 20
        assert count_bind["date_from"] == 1
        assert count_bind["date_to"] == 2
        assert "skip" not in count_bind
        assert "limit" not in count_bind


class TestArangoGalleryOwnership:
    @pytest.mark.asyncio
    async def test_without_counts_it_asks_only_for_the_page(self, provider) -> None:
        rows, counts = await provider.list_accessible_artifacts(
            "user-key", "org-1", 0, 50, None, None, None, None, None, "createdAtTimestamp", "desc", with_counts=False,
        )
        assert ([row["id"] for row in rows], counts) == (["a1"], {})
        assert provider.execute_query.await_count == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("ownership", "clause"),
        [("mine", 'FILTER permissionEdge.role == "OWNER"'), ("shared", 'FILTER permissionEdge.role != "OWNER"')],
    )
    async def test_a_tab_filters_the_page_but_not_the_counts(self, provider, ownership, clause) -> None:
        provider.execute_query = AsyncMock(
            side_effect=[[{"id": "a1"}], [{"owned": True, "total": 4}, {"owned": False, "total": 7}]]
        )
        rows, counts = await provider.list_accessible_artifacts(
            user_id="user-key",
            org_id="org-1",
            skip=0,
            limit=50,
            search=None,
            artifact_types=None,
            conversation_id=None,
            date_from=None,
            date_to=None,
            sort_by="createdAtTimestamp",
            sort_order="desc",
            ownership=ownership,
        )
        list_query, count_query = _captured_queries(provider)
        assert clause in list_query
        assert clause not in count_query
        assert rows == [{"id": "a1"}]
        assert counts == {"mine": 4, "shared": 7}

    @pytest.mark.asyncio
    async def test_all_adds_no_role_filter(self, provider) -> None:
        await provider.list_accessible_artifacts(
            user_id="user-key",
            org_id="org-1",
            skip=0,
            limit=50,
            search=None,
            artifact_types=None,
            conversation_id=None,
            date_from=None,
            date_to=None,
            sort_by="createdAtTimestamp",
            sort_order="desc",
        )
        list_query, _ = _captured_queries(provider)
        assert "permissionEdge.role" not in list_query.split("RETURN {")[0]


class TestArangoGetArtifactDetailQueryShape:
    @pytest.mark.asyncio
    async def test_filters_on_artifact_id(self, provider):
        provider.execute_query = AsyncMock(return_value=[{"id": "art-1"}])
        row = await provider.get_artifact_detail("user-key", "org-1", "art-1")
        assert row["id"] == "art-1"
        query = provider.execute_query.await_args.args[0]
        bind = provider.execute_query.await_args.kwargs["bind_vars"]
        assert "permissionEdge._from == @user_from" in query
        assert 'permissionEdge.type == "USER"' in query
        assert "record.orgId == @org_id" in query
        assert 'record.recordType == "ARTIFACT"' in query
        # before a record is read: the others the person holds are not looked at
        assert query.index("permissionEdge._to IN @record_refs") < query.index("DOCUMENT(")
        assert 'artifactDoc.artifactType != "TOOL_RESULT"' in query
        assert "artifactDoc.isTemporary != true" in query
        assert '(artifactDoc.visibility == null OR artifactDoc.visibility == "VISIBLE")' in query
        assert bind["user_from"] == "users/user-key"
        assert bind["org_id"] == "org-1"
        assert bind["record_refs"] == ["records/art-1"]

    @pytest.mark.asyncio
    async def test_reads_many_in_one_statement(self, provider) -> None:
        provider.execute_query = AsyncMock(return_value=[{"id": "art-1"}])
        assert await provider.get_artifact_details("user-key", "org-1", ["art-1", "art-2", "art-1"]) == [{"id": "art-1"}]
        assert provider.execute_query.await_count == 1
        assert provider.execute_query.await_args.kwargs["bind_vars"]["record_refs"] == ["records/art-1", "records/art-2"]

    @pytest.mark.asyncio
    async def test_of_two_edges_onto_one_the_owners_row_is_given_in_either_order(self, provider) -> None:
        mine, given = ({"id": "art-1", "permission": {"role": role}} for role in ("OWNER", "READER"))
        other = {"id": "art-2", "permission": {"role": "READER"}}
        for rows in ([mine, other, given], [given, other, mine]):
            provider.execute_query = AsyncMock(return_value=rows)
            assert sorted(await provider.get_artifact_details("user-key", "org-1", ["art-1", "art-2"]), key=lambda r: r["id"]) == [mine, other]
            assert await provider.get_artifact_detail("user-key", "org-1", "art-1") == mine

    @pytest.mark.asyncio
    async def test_reads_the_grants_on_many_records_in_one_statement(self, provider) -> None:
        edge = {"_from": "users/u", "_to": "records/a", "role": "READER"}
        provider.http_client = MagicMock(execute_aql=AsyncMock(return_value=[edge, {**edge, "_from": "users/o", "role": "OWNER"}]))
        assert {i: [e["role"] for e in edges] for i, edges in (await provider.get_record_grants(["a", "b"])).items()} == {"a": ["READER", "OWNER"]}
        assert provider.http_client.execute_aql.await_count == 1
        assert provider.http_client.execute_aql.await_args.kwargs["bind_vars"] == {"record_refs": ["records/a", "records/b"]}


class TestArangoGalleryReadFailuresPropagate:
    @pytest.mark.asyncio
    async def test_list_failure_is_raised_not_returned_as_an_empty_page(self, provider):
        provider.execute_query = AsyncMock(side_effect=RuntimeError("arango down"))
        with pytest.raises(RuntimeError, match="arango down"):
            await provider.list_accessible_artifacts(
                user_id="user-key",
                org_id="org-1",
                skip=0,
                limit=50,
                search=None,
                artifact_types=None,
                conversation_id=None,
                date_from=None,
                date_to=None,
                sort_by="createdAtTimestamp",
                sort_order="desc",
            )

    @pytest.mark.asyncio
    async def test_count_query_failure_is_raised(self, provider):
        provider.execute_query = AsyncMock(
            side_effect=[[{"id": "a1"}], RuntimeError("count failed")]
        )
        with pytest.raises(RuntimeError, match="count failed"):
            await provider.list_accessible_artifacts(
                user_id="user-key",
                org_id="org-1",
                skip=0,
                limit=50,
                search=None,
                artifact_types=None,
                conversation_id=None,
                date_from=None,
                date_to=None,
                sort_by="createdAtTimestamp",
                sort_order="desc",
            )

    @pytest.mark.asyncio
    async def test_detail_failure_is_raised_not_returned_as_not_found(self, provider):
        provider.execute_query = AsyncMock(side_effect=RuntimeError("arango down"))
        with pytest.raises(RuntimeError, match="arango down"):
            await provider.get_artifact_detail("user-key", "org-1", "art-1")

    @pytest.mark.asyncio
    async def test_detail_with_no_visible_row_is_still_none(self, provider):
        provider.execute_query = AsyncMock(return_value=[])
        assert await provider.get_artifact_detail("user-key", "org-1", "art-1") is None


class TestArangoAllRecordsExcludesArtifacts:
    """An artifact is a record with a direct grant and the connector id of no App
    (``coding_sandbox_<org>``). The All Records list is the Knowledge Hub listing,
    one page per App the user may enter, so an artifact stays out by never
    reaching a page: it is in no bucket of the user's grants, its connector id
    lists nothing, and a page picks up a granted node only of its own App."""

    ARTIFACT_CONNECTOR = "coding_sandbox_org-1"

    @pytest.mark.asyncio
    async def test_a_granted_artifact_is_in_no_connector_bucket(self, provider) -> None:
        provider.http_client.execute_aql = AsyncMock(return_value=[{
            "grantees": ["user-key"],
            "gatedApps": ["app-1"],
            "grants": [
                {"id": "rec-1", "connectorId": "app-1"},
                {"id": "art-1", "connectorId": self.ARTIFACT_CONNECTOR},
            ],
        }])
        access = await provider.get_knowledge_hub_access_v3("user-key", "org-1")
        assert access["by_connector"] == {"app-1": ["rec-1"]}

    @pytest.mark.asyncio
    async def test_the_connector_id_of_an_artifact_lists_nothing(self, provider) -> None:
        provider.http_client.execute_aql = AsyncMock(return_value=[])
        page = await provider.get_knowledge_hub_connector_page_v3(
            self.ARTIFACT_CONNECTOR, "org-1", ["user-key"], ["app-1"], ["art-1"],
        )
        assert page["rows"] == [] and page["total"] == 0
        provider.http_client.execute_aql.assert_not_awaited()

    def test_a_page_takes_a_granted_node_only_of_its_own_app(self, provider) -> None:
        """The statements that read the grant list rather than walk from the App."""
        listing = provider._kh_v3_listing_aql()
        assert "FILTER kh_s.connectorId == @app_id" in listing["seeds"]
        assert "g.connectorId == @app_id" in listing["declared"]
        assert "c.connectorId == @app_id" in listing["chain_top_groups"]
