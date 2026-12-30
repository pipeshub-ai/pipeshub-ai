"""Stage-state provider methods (UNIT-ST-01..05): one statement per operation, a lost race
is False, an outage raises, and the stored shape matches the pipeline model."""

import logging
from unittest.mock import AsyncMock

import pytest

from app.modules.pipeline.models import Priority, StageState
from app.schema.arango.documents import (
    STAGE_PRIORITIES,
    STAGE_TIERS,
    stage_state_schema,
)
from app.services.graph_db.arango.arango_http_client import (
    ARANGO_CONFLICT,
    ARANGO_UNIQUE_CONSTRAINT_VIOLATED,
    ArangoQueryError,
)
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.resource_governor.models import ParseTier
from app.utils.error_class import classify_error, mark_error

_logger = logging.getLogger("stage-state-provider")


def _conflict(error_num: int) -> ArangoQueryError:
    return ArangoQueryError("Query failed", 409, f'{{"error":true,"errorNum":{error_num},"code":409}}')


def _arango(rows: object = None, side_effect: object = None) -> ArangoHTTPProvider:
    provider = ArangoHTTPProvider(_logger, AsyncMock())
    provider.http_client = AsyncMock()
    provider.http_client.execute_aql = AsyncMock(return_value=rows if rows is not None else [], side_effect=side_effect)
    return provider


def _neo4j(rows: object = None) -> Neo4jProvider:
    provider = Neo4jProvider(_logger, AsyncMock())
    provider.client = AsyncMock()
    provider.client.execute_query = AsyncMock(return_value=rows if rows is not None else [])
    return provider


def _query(mock: AsyncMock) -> str:
    return " ".join(mock.await_args.args[0].split())


class TestArangoQueryError:
    def test_keeps_the_message_and_parses_the_error_number(self) -> None:
        error = _conflict(ARANGO_CONFLICT)
        assert str(error).startswith("Query failed (status=409): ")
        assert error.status == 409 and error.error_num == ARANGO_CONFLICT

    def test_a_non_json_body_has_no_error_number(self) -> None:
        assert ArangoQueryError("Query failed", 500, "gateway timeout").error_num is None


class TestArangoStageStates:
    @pytest.mark.asyncio
    async def test_the_org_of_a_virtual_record_is_one_stage_state_s(self) -> None:
        provider = _arango(["org-1"])
        assert await provider.stage_state_org_for_virtual_record("vr-1") == "org-1"
        query = _query(provider.http_client.execute_aql)
        assert "doc.virtualRecordId == @vrid" in query and "doc.orgId != null" in query and "LIMIT 1" in query
        assert provider.http_client.execute_aql.await_args.args[1]["vrid"] == "vr-1"

    @pytest.mark.asyncio
    async def test_no_stage_state_names_an_org(self) -> None:
        assert await _arango([]).stage_state_org_for_virtual_record("vr-1") is None

    @pytest.mark.asyncio
    async def test_create_inserts_under_the_key_and_reports_success(self) -> None:
        provider = _arango(["vr:rev:classify"])
        assert await provider.stage_state_create({"id": "vr:rev:classify", "status": "QUEUED"})
        bind = provider.http_client.execute_aql.await_args.args[1]
        assert bind["doc"] == {"_key": "vr:rev:classify", "status": "QUEUED"}
        assert bind["@collection"] == "stageStates"

    @pytest.mark.parametrize("error_num", [ARANGO_UNIQUE_CONSTRAINT_VIOLATED, ARANGO_CONFLICT])
    @pytest.mark.asyncio
    async def test_create_on_an_existing_key_is_false(self, error_num: int) -> None:
        provider = _arango(side_effect=_conflict(error_num))
        assert await provider.stage_state_create({"id": "k"}) is False

    @pytest.mark.asyncio
    async def test_create_raises_on_an_outage(self) -> None:
        provider = _arango(side_effect=ArangoQueryError("Query failed", 503, "unavailable"))
        with pytest.raises(ArangoQueryError):
            await provider.stage_state_create({"id": "k"})

    @pytest.mark.asyncio
    async def test_cas_is_one_filtered_update(self) -> None:
        provider = _arango(["k"])
        assert await provider.stage_state_compare_and_set("k", "QUEUED", "IN_PROGRESS", {"attempt": 1})
        query = _query(provider.http_client.execute_aql)
        assert "FILTER doc._key == @key AND doc.status == @expected" in query
        assert "UPDATE doc WITH MERGE(@fields, { status: @new })" in query

    @pytest.mark.asyncio
    async def test_cas_that_matched_nothing_is_false(self) -> None:
        assert await _arango([]).stage_state_compare_and_set("k", "QUEUED", "IN_PROGRESS", {}) is False

    @pytest.mark.asyncio
    async def test_cas_that_lost_a_write_write_conflict_is_false(self) -> None:
        provider = _arango(side_effect=_conflict(ARANGO_CONFLICT))
        assert await provider.stage_state_compare_and_set("k", "QUEUED", "IN_PROGRESS", {}) is False

    @pytest.mark.asyncio
    async def test_reads_map_the_key_to_id(self) -> None:
        provider = _arango([{"_key": "k", "_id": "stageStates/k", "_rev": "1", "status": "COMPLETED"}])
        assert await provider.stage_state_get("k") == {"id": "k", "status": "COMPLETED"}

    @pytest.mark.asyncio
    async def test_stale_scan_is_ordered_and_bounded(self) -> None:
        provider = _arango([])
        await provider.stage_states_stale(["QUEUED"], 1000, 50)
        query = _query(provider.http_client.execute_aql)
        assert "SORT doc.updatedAtMs ASC LIMIT @limit" in query

    @pytest.mark.asyncio
    async def test_record_fields_are_written_only_on_the_matching_revision(self) -> None:
        provider = _arango(["rec-1"])
        updated = await provider.compare_and_set_record_fields(["rec-1", "rec-1", ""], "rev-a", {"extractionStatus": "COMPLETED"})
        assert updated == ["rec-1"]
        query = _query(provider.http_client.execute_aql)
        assert "doc.contentRev == @rev" in query
        assert provider.http_client.execute_aql.await_args.args[1]["keys"] == ["rec-1"]

    @pytest.mark.asyncio
    async def test_no_record_ids_is_no_query(self) -> None:
        provider = _arango()
        assert await provider.compare_and_set_record_fields([], "rev-a", {}) == []
        provider.http_client.execute_aql.assert_not_awaited()


class TestNeo4jStageStates:
    @pytest.mark.asyncio
    async def test_the_org_of_a_virtual_record_is_one_stage_state_s(self) -> None:
        provider = _neo4j([{"org": "org-1"}])
        assert await provider.stage_state_org_for_virtual_record("vr-1") == "org-1"
        query = _query(provider.client.execute_query)
        assert "n.virtualRecordId = $vrid" in query and "n.orgId IS NOT NULL" in query and "LIMIT 1" in query

    @pytest.mark.asyncio
    async def test_no_stage_state_names_an_org(self) -> None:
        assert await _neo4j([]).stage_state_org_for_virtual_record("vr-1") is None

    @pytest.mark.asyncio
    async def test_create_merges_on_the_unique_id_and_reports_whether_it_created(self) -> None:
        document = {
            "id": "k", "orgId": "o", "virtualRecordId": "v", "rev": "r", "stage": "parse", "status": "QUEUED",
            "stageVersion": 1, "recordIds": ["r1"], "connectorId": "c", "tier": "heavy", "priority": "interactive",
            "trigger": "t", "textDigest": "a", "blocksDigest": "b", "textChars": 0, "hasTables": False,
            "hasImages": False, "updatedAtMs": 1,
        }
        provider = _neo4j([{"created": True}])
        assert await provider.stage_state_create(document)
        query = _query(provider.client.execute_query)
        assert "MERGE (n:StageState {id: $id}) ON CREATE SET n += $props" in query
        provider.client.execute_query = AsyncMock(return_value=[{"created": False}])
        assert await provider.stage_state_create(document) is False

    @pytest.mark.asyncio
    async def test_cas_takes_the_write_lock_before_reading_status(self) -> None:
        provider = _neo4j([{"id": "k"}])
        assert await provider.stage_state_compare_and_set("k", "QUEUED", "IN_PROGRESS", {"attempt": 1})
        query = _query(provider.client.execute_query)
        assert query.index("SET n.matchLock = true") < query.index("WHERE n.status = $expected")
        assert "REMOVE n.matchLock" in query

    @pytest.mark.asyncio
    async def test_cas_that_matched_nothing_is_false(self) -> None:
        assert await _neo4j([]).stage_state_compare_and_set("k", "QUEUED", "IN_PROGRESS", {}) is False

    @pytest.mark.asyncio
    async def test_record_fields_check_the_revision_under_the_lock(self) -> None:
        provider = _neo4j([{"id": "rec-1"}])
        assert await provider.compare_and_set_record_fields(["rec-1"], "rev-a", {"extractionStatus": "SKIPPED"}) == ["rec-1"]
        query = _query(provider.client.execute_query)
        assert query.index("SET n.matchLock = true") < query.index("WHERE n.contentRev = $rev")
        assert provider.client.execute_query.await_args.kwargs["parameters"]["fields"] == {"extractionStatus": "SKIPPED"}

    @pytest.mark.asyncio
    async def test_record_fields_lock_records_in_one_order(self) -> None:
        provider = _neo4j([])
        await provider.compare_and_set_record_fields(["rec-2", "rec-1", "rec-2", ""], "rev-a", {"extractionStatus": "SKIPPED"})
        assert provider.client.execute_query.await_args.kwargs["parameters"]["keys"] == ["rec-1", "rec-2"]

    @pytest.mark.asyncio
    async def test_a_completed_indexing_status_sets_has_indexed_copy(self) -> None:
        provider = _neo4j([{"id": "rec-1"}])
        await provider.compare_and_set_record_fields(["rec-1"], "rev-a", {"indexingStatus": "COMPLETED"})
        fields = provider.client.execute_query.await_args.kwargs["parameters"]["fields"]
        assert fields == {"indexingStatus": "COMPLETED", "hasIndexedCopy": True, "parkedWhileOff": None}      # a status write leaves the park
        await provider.compare_and_set_record_fields(["rec-1"], "rev-a", {"indexingStatus": "EMPTY"})
        fields = provider.client.execute_query.await_args.kwargs["parameters"]["fields"]
        assert fields == {"indexingStatus": "EMPTY", "hasIndexedCopy": False, "parkedWhileOff": None}

    @pytest.mark.asyncio
    async def test_an_unconnected_client_raises(self) -> None:
        provider = Neo4jProvider(_logger, AsyncMock())
        provider.client = None
        with pytest.raises(RuntimeError, match="not connected"):
            await provider.stage_state_get("k")


class TestStageStateSchema:
    def test_enums_match_the_pipeline_model(self) -> None:
        assert STAGE_TIERS == [tier.value for tier in ParseTier]
        assert STAGE_PRIORITIES == [priority.value for priority in Priority]

    def test_properties_are_the_model_fields_except_the_key(self) -> None:
        aliases = {field.alias or name for name, field in StageState.model_fields.items()}
        properties = set(stage_state_schema["rule"]["properties"])
        assert properties == aliases - {"key"}
        assert set(stage_state_schema["rule"]["required"]) <= properties


class TestDeletingTheStageStatesOfVirtualRecords:
    @pytest.mark.asyncio
    async def test_arango_removes_every_revision_in_one_statement(self) -> None:
        provider = _arango([3])
        assert await provider.stage_states_delete_for_virtual_records(["vr-2", "vr-1", "vr-2", ""]) == 3
        query = _query(provider.http_client.execute_aql)
        assert "FILTER doc.virtualRecordId IN @ids" in query and "REMOVE doc IN @@collection" in query
        assert "COLLECT WITH COUNT INTO removed RETURN removed" in query
        assert "rev" not in query
        bind = provider.http_client.execute_aql.await_args.args[1]
        assert bind["ids"] == ["vr-1", "vr-2"] and bind["@collection"] == "stageStates"

    @pytest.mark.asyncio
    async def test_neo4j_removes_every_revision_in_one_statement(self) -> None:
        provider = _neo4j([{"deleted": 6}])
        assert await provider.stage_states_delete_for_virtual_records(["vr-2", "vr-1"]) == 6
        query = _query(provider.client.execute_query)
        assert "MATCH (n:StageState) WHERE n.virtualRecordId IN $ids AND n.rev IS NOT NULL DETACH DELETE n" in query
        assert provider.client.execute_query.await_args.kwargs["parameters"] == {"ids": ["vr-1", "vr-2"]}

    @pytest.mark.asyncio
    async def test_a_long_id_list_is_deleted_in_bounded_batches(self) -> None:
        arango, neo4j = _arango([2]), _neo4j([{"deleted": 2}])
        ids = [f"vr-{i:04d}" for i in range(2500)]
        assert await arango.stage_states_delete_for_virtual_records(ids) == 6
        assert await neo4j.stage_states_delete_for_virtual_records(ids) == 6
        arango_batches = [c.args[1]["ids"] for c in arango.http_client.execute_aql.await_args_list]
        neo4j_batches = [c.kwargs["parameters"]["ids"] for c in neo4j.client.execute_query.await_args_list]
        assert [len(b) for b in arango_batches] == [len(b) for b in neo4j_batches] == [1000, 1000, 500]
        assert sum(arango_batches, []) == sorted(ids)

    @pytest.mark.asyncio
    async def test_no_virtual_record_is_no_query(self) -> None:
        arango, neo4j = _arango(), _neo4j()
        assert await arango.stage_states_delete_for_virtual_records([""]) == 0
        assert await neo4j.stage_states_delete_for_virtual_records([]) == 0
        arango.http_client.execute_aql.assert_not_awaited()
        neo4j.client.execute_query.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_outage_raises(self) -> None:
        provider = _arango(side_effect=ArangoQueryError("Query failed", 503, "unavailable"))
        with pytest.raises(ArangoQueryError):
            await provider.stage_states_delete_for_virtual_records(["vr-1"])



class TestStageStatesWithRecords:
    """A stage with no record field (entities) is retried by its own state, one bounded page at a time."""

    @pytest.mark.asyncio
    async def test_arango_pages_the_states_by_key_off_the_page_index(self) -> None:
        provider = _arango([{"key": "vr1:rev:entities", "records": ["r1", "r2"]}, {"key": "vr2:rev:entities", "records": []}])
        got = await provider.get_stage_states_with_records(
            "org-1", "conn-1", "entities", "FAILED", limit=100, after_key="vr0:rev:entities",
            exclude_indexing_statuses=["IN_PROGRESS"],
        )
        assert got == [("vr1:rev:entities", ["r1", "r2"]), ("vr2:rev:entities", [])]
        query = _query(provider.http_client.execute_aql)
        assert 'OPTIONS {indexHint: "stage_state_connector_stage_status_key"}' in query
        assert "forceIndexHint" not in query
        assert "state.status == @status AND state._key > @after_key SORT state._key LIMIT @limit" in query
        assert "record.contentRev == state.rev" in query and "record.indexingStatus NOT IN @exclude" in query
        assert "record.isPlaceholder != true" in query and "isDeleted" in query
        bind = provider.http_client.execute_aql.await_args.args[1]
        assert bind == {
            "@collection": "stageStates", "connector_id": "conn-1", "org_id": "org-1", "stage": "entities",
            "status": "FAILED", "exclude": ["IN_PROGRESS"], "limit": 100, "after_key": "vr0:rev:entities",
        }

    @pytest.mark.asyncio
    async def test_arango_first_page_has_no_cursor(self) -> None:
        provider = _arango([])
        assert await provider.get_stage_states_with_records("o", "c", "entities", "FAILED", limit=10) == []
        query = _query(provider.http_client.execute_aql)
        assert "after_key" not in query
        assert "after_key" not in provider.http_client.execute_aql.await_args.args[1]

    @pytest.mark.asyncio
    async def test_neo4j_pages_the_states_in_index_order(self) -> None:
        provider = _neo4j([{"key": "vr1:rev:entities", "records": ["r1"]}])
        got = await provider.get_stage_states_with_records(
            "org-1", "conn-1", "entities", "FAILED", limit=100, after_key="vr0:rev:entities",
            exclude_indexing_statuses=["IN_PROGRESS"],
        )
        assert got == [("vr1:rev:entities", ["r1"])]
        query = _query(provider.client.execute_query)
        assert "state.status = $status AND state.id > $after_key" in query
        assert "ORDER BY state.connectorId, state.stage, state.status, state.id LIMIT $limit" in query
        assert "OPTIONAL MATCH (r:Record {virtualRecordId: state.virtualRecordId})" in query
        assert "r.contentRev = state.rev" in query and "NOT coalesce(r.indexingStatus, '') IN $exclude" in query
        params = provider.client.execute_query.await_args.kwargs["parameters"]
        assert params["exclude"] == ["IN_PROGRESS"] and params["status"] == "FAILED"

    @pytest.mark.asyncio
    async def test_neo4j_first_page_seeks_from_the_start(self) -> None:
        provider = _neo4j([])
        await provider.get_stage_states_with_records("o", "c", "entities", "FAILED", limit=10)
        assert "state.id IS NOT NULL" in _query(provider.client.execute_query)

    @pytest.mark.asyncio
    async def test_no_room_is_no_query(self) -> None:
        arango, neo4j = _arango(), _neo4j()
        assert await arango.get_stage_states_with_records("o", "c", "entities", "FAILED", limit=0) == []
        assert await neo4j.get_stage_states_with_records("o", "c", "entities", "FAILED", limit=0) == []
        arango.http_client.execute_aql.assert_not_awaited()
        neo4j.client.execute_query.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_outage_raises(self) -> None:
        provider = _arango(side_effect=ArangoQueryError("Query failed", 503, "unavailable"))
        with pytest.raises(ArangoQueryError):
            await provider.get_stage_states_with_records("o", "c", "entities", "FAILED", limit=10)

    def test_neo4j_has_the_page_index(self) -> None:
        from app.services.graph_db.neo4j.neo4j_provider import _STAGE_STATE_INDEXES

        assert any("(n.connectorId, n.stage, n.status, n.id)" in index for index in _STAGE_STATE_INDEXES)

    def test_neo4j_indexes_a_virtual_record_lookup_without_a_revision(self) -> None:
        from app.services.graph_db.neo4j.neo4j_provider import _STAGE_STATE_INDEXES

        # stage_state_org_for_virtual_record filters on virtualRecordId alone.
        assert any(index.endswith("ON (n.virtualRecordId)") for index in _STAGE_STATE_INDEXES)


def _connector_delete_ready(provider: ArangoHTTPProvider | Neo4jProvider, *, stages_ok: bool = True) -> None:
    """Stub every step of a connector delete but the stage states, which are what is checked."""
    provider.get_document = AsyncMock(return_value={"_key": "c1", "type": "Drive"})
    provider.collect_connector_entities = AsyncMock(return_value={
        "record_keys": [], "record_ids": [], "virtual_record_ids": [], "record_group_keys": [],
        "role_keys": [], "group_keys": [], "all_node_ids": [],
    })
    provider._get_all_edge_collections = AsyncMock(return_value=["permission"])
    provider._node_edge_collections = AsyncMock(return_value=[])
    provider._collect_isoftype_targets = AsyncMock(return_value=([], True))
    provider._delete_edges_by_connector_id = AsyncMock(return_value=(0, []))
    provider._delete_isoftype_targets_from_collected = AsyncMock(return_value=(0, []))
    provider._delete_nodes_by_keys = AsyncMock(return_value=(1, 0))
    provider.remove_authenticated_as = AsyncMock()
    provider.kh_scope_forget = AsyncMock()
    provider._delete_nodes_by_connector_id = AsyncMock(return_value=(3, True))
    provider._delete_stage_states_by_connector_id = AsyncMock(return_value=(3, stages_ok))
    provider.begin_transaction = AsyncMock(return_value="txn1")
    provider.commit_transaction = AsyncMock()
    provider.rollback_transaction = AsyncMock()
    provider._empty_connector = AsyncMock()
    provider._noted_ids = AsyncMock(return_value=[])
    provider._drop_notes = AsyncMock()
    if isinstance(provider, Neo4jProvider):
        # Auto-committed batches stash the ids the cleanup needs and drop the stash with the app.
        provider._stash_connector_delete_handles = AsyncMock(side_effect=lambda _c, groups, vrids: (list(groups), vrids))
        provider._delete_connector_with_its_delete_handles = AsyncMock(return_value=1)


def _providers() -> list[ArangoHTTPProvider | Neo4jProvider]:
    return [_arango(), _neo4j()]


class TestAConnectorDeleteTakesItsStageStates:
    @pytest.mark.parametrize("provider", _providers(), ids=["arango", "neo4j"])
    @pytest.mark.asyncio
    async def test_its_stage_states_go_in_the_delete_transaction(self, provider) -> None:
        _connector_delete_ready(provider)
        order: list[object] = []
        provider._delete_stage_states_by_connector_id.side_effect = lambda txn, _c: order.append(txn) or (3, True)
        provider.commit_transaction.side_effect = lambda txn: order.append(f"commit {txn}")

        result = await provider.delete_connector_instance("c1", "org1")

        assert result["success"] is True
        # In the delete transaction, then swept again after the commit, for states written meanwhile.
        assert order == ["txn1", "commit txn1", None]
        assert "stageStates" in provider.begin_transaction.await_args.kwargs["write"]
        provider.commit_transaction.assert_awaited_once_with("txn1")

    @pytest.mark.parametrize("provider", _providers(), ids=["arango", "neo4j"])
    @pytest.mark.asyncio
    async def test_a_failed_stage_state_delete_rolls_the_delete_back(self, provider) -> None:
        _connector_delete_ready(provider, stages_ok=False)

        result = await provider.delete_connector_instance("c1", "org1")

        assert result["success"] is False
        provider.rollback_transaction.assert_awaited_once_with("txn1")
        provider.commit_transaction.assert_not_awaited()


class TestAConnectorsStageStatesGoInBoundedBatches:
    """What becomes of the states of shared content is checked on the stores (``test_shared_stage_states_real_backends``)."""

    @pytest.mark.asyncio
    async def test_arango_repeats_a_batch_until_one_comes_back_short_counting_the_shared_ones_as_used(self) -> None:
        provider = _arango()
        shared = [{"key": "v1:r:embed", "heir": "c2"}]
        provider.http_client.execute_aql = AsyncMock(side_effect=[
            [{"removed": 5000, "shared": []}], [{"removed": 4999, "shared": shared}], [], [{"removed": 7, "shared": []}],
        ])

        assert await provider._delete_stage_states_by_connector_id("txn1", "c1") == (10006, True)

        calls = provider.http_client.execute_aql.await_args_list
        assert len(calls) == 4 and all(c.kwargs["txn_id"] == "txn1" for c in calls)
        assert calls[0].kwargs["bind_vars"] == {
            "@collection": "stageStates", "@records": "records", "connector_id": "c1", "batch": 5000,
        }
        assert calls[2].kwargs["bind_vars"] == {"@collection": "stageStates", "shared": shared}

    @pytest.mark.asyncio
    async def test_arango_goes_on_without_the_index_name_when_the_index_is_gone(self) -> None:
        provider = _arango()
        provider.http_client.get_indexes = AsyncMock(
            return_value=[{"type": "persistent", "fields": ["virtualRecordId", "orgId"], "name": "by_content"}]
        )
        refused = ArangoQueryError("Query failed", 500, f'{{"error":true,"errorNum":{provider._FORCED_HINT_REFUSED},"code":500}}')
        provider.http_client.execute_aql = AsyncMock(side_effect=[refused, [{"removed": 7, "shared": []}]])

        assert await provider._delete_stage_states_by_connector_id("txn1", "c1") == (7, True)

        named, plain = (c.kwargs["query"] for c in provider.http_client.execute_aql.await_args_list)
        assert 'indexHint: "by_content"' in named and "indexHint" not in plain

    @pytest.mark.asyncio
    async def test_neo4j_repeats_a_batch_until_one_comes_back_short_counting_the_shared_ones_as_used(self) -> None:
        provider = _neo4j()
        full = [{"ref": f"n{i}", "heir": None} for i in range(4999)] + [{"ref": "s", "heir": "c2"}]
        provider.client.execute_query = AsyncMock(side_effect=[full, [], [], [{"ref": "last", "heir": None}], []])

        assert await provider._delete_stage_states_by_connector_id("txn1", "c1") == (5000, True)

        read, hand_over, delete, *_ = calls = provider.client.execute_query.await_args_list
        assert len(calls) == 5 and all(c.kwargs["txn_id"] == "txn1" for c in calls)
        assert read.kwargs["parameters"] == {"connector_id": "c1", "batch": 5000}
        # By estimates alone the planner may read every record of the org, once per state.
        assert "USING INDEX SEEK r:Record(virtualRecordId)" in read.args[0]
        assert hand_over.kwargs["parameters"] == {"shared": [{"ref": "s", "heir": "c2"}]}
        assert delete.kwargs["parameters"]["refs"] == [f"n{i}" for i in range(4999)]

    @pytest.mark.parametrize("provider", _providers(), ids=["arango", "neo4j"])
    @pytest.mark.asyncio
    async def test_a_failed_batch_reports_failure(self, provider) -> None:
        client = getattr(provider, "http_client", None) if isinstance(provider, ArangoHTTPProvider) else provider.client
        method = "execute_aql" if isinstance(provider, ArangoHTTPProvider) else "execute_query"
        setattr(client, method, AsyncMock(side_effect=RuntimeError("down")))

        assert await provider._delete_stage_states_by_connector_id("txn1", "c1") == (0, False)

    @pytest.mark.parametrize("provider", _providers(), ids=["arango", "neo4j"])
    async def test_a_step_ended_by_a_lock_keeps_its_class(self, provider) -> None:
        ended = RuntimeError("ended at its limit")
        mark_error(ended, "timeout")
        provider._drop_notes = AsyncMock()
        for client, method in (("http_client", "execute_aql"), ("client", "execute_query")):
            if getattr(provider, client, None) is not None:
                setattr(getattr(provider, client), method, AsyncMock(side_effect=ended))
        for step in (
            provider._delete_stage_states_by_connector_id("txn1", "c1"),
            provider._delete_nodes_by_connector_id("txn1", "c1", "syncPoints"),
            provider._collect_isoftype_targets(None, "c1"),
        ):
            with pytest.raises(RuntimeError) as failed:
                await step
            assert classify_error(failed.value) == "timeout"


class TestRecordContentRevs:
    """A classify retry re-checks its selection while it reads each record's revision."""

    _SELECTION = {"status_field": "extractionStatus", "statuses": ["FAILED"], "exclude_indexing_statuses": ["IN_PROGRESS"]}

    @pytest.mark.asyncio
    async def test_arango_reads_revisions_of_records_still_selected(self) -> None:
        provider = _arango([{"key": "r1", "rev": "rev-a"}, {"key": "r2", "rev": None}])
        assert await provider.get_record_content_revs(["r1", "r2", "r1", ""], **self._SELECTION) == {"r1": "rev-a", "r2": None}
        query = _query(provider.http_client.execute_aql)
        assert "FILTER doc._key IN @keys AND doc[@field] IN @statuses AND doc.indexingStatus NOT IN @exclude" in query
        assert "isDeleted" in query
        assert provider.http_client.execute_aql.await_args.args[1] == {
            "@collection": "records", "keys": ["r1", "r2"], "field": "extractionStatus",
            "statuses": ["FAILED"], "exclude": ["IN_PROGRESS"],
        }

    @pytest.mark.asyncio
    async def test_neo4j_reads_revisions_of_records_still_selected(self) -> None:
        provider = _neo4j([{"key": "r1", "rev": "rev-a"}, {"key": "r2", "rev": None}])
        assert await provider.get_record_content_revs(["r1", "r2"], **self._SELECTION) == {"r1": "rev-a", "r2": None}
        query = _query(provider.client.execute_query)
        assert "WHERE r.id IN $keys AND r[$field] IN $statuses AND NOT coalesce(r.indexingStatus, '') IN $exclude" in query
        assert "isDeleted" in query
        assert provider.client.execute_query.await_args.kwargs["parameters"] == {
            "keys": ["r1", "r2"], "field": "extractionStatus", "statuses": ["FAILED"], "exclude": ["IN_PROGRESS"],
        }

    @pytest.mark.parametrize(("ids", "statuses"), [([], ["FAILED"]), (["r1"], [])])
    @pytest.mark.asyncio
    async def test_nothing_to_select_is_no_query(self, ids: list[str], statuses: list[str]) -> None:
        arango, neo4j = _arango(), _neo4j()
        for provider in (arango, neo4j):
            assert await provider.get_record_content_revs(ids, status_field="extractionStatus", statuses=statuses) == {}
        arango.http_client.execute_aql.assert_not_awaited()
        neo4j.client.execute_query.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_read_raises(self) -> None:
        provider = _arango(side_effect=ConnectionError("graph down"))
        with pytest.raises(ConnectionError):
            await provider.get_record_content_revs(["r1"], **self._SELECTION)


class TestAStatusThisReleaseDoesNotKnow:
    """A later release may write a status value the stored schema accepts (any string)."""

    def _document(self, **overrides: object) -> dict:
        document = {
            "id": "vr:rev:classify", "orgId": "o", "virtualRecordId": "vr", "rev": "rev", "stage": "classify",
            "status": "IN_PROGRESS", "stageVersion": 1, "recordIds": ["r"], "connectorId": "c", "tier": "light",
            "priority": "bulk", "trigger": "embed", "textDigest": "t", "blocksDigest": "b", "textChars": 1,
            "hasTables": False, "hasImages": False, "updatedAtMs": 1, "sweepAtMs": 5,
        }
        return {**document, **overrides}

    def test_reads_as_foreign_and_ignores_unknown_fields(self) -> None:
        from app.modules.pipeline.models import ForeignStatus
        from app.modules.pipeline.state import _from_document

        state = _from_document(self._document(status="SPLIT"))

        assert state.status == ForeignStatus("SPLIT")
        assert state.attempt == 0

    def test_a_known_status_is_unchanged(self) -> None:
        from app.config.constants.arangodb import ProgressStatus
        from app.modules.pipeline.state import _from_document

        assert _from_document(self._document(status="COMPLETED")).status is ProgressStatus.COMPLETED


class TestATierOrPriorityThisReleaseDoesNotKnow:
    """A reader never raises on a value a newer writer may add; one such row never blocks the others."""

    def _document(self, **overrides: object) -> dict:
        return TestAStatusThisReleaseDoesNotKnow()._document(**overrides)

    def test_an_unknown_tier_is_heavy_and_an_unknown_priority_is_bulk(self) -> None:
        from app.modules.pipeline.models import Priority
        from app.modules.pipeline.state import _from_document
        from app.services.resource_governor.models import ParseTier

        state = _from_document(self._document(tier="nano", priority="urgent"))

        assert state.tier is ParseTier.HEAVY
        assert state.priority is Priority.BULK

    def test_known_values_are_unchanged(self) -> None:
        from app.modules.pipeline.models import Priority
        from app.modules.pipeline.state import _from_document
        from app.services.resource_governor.models import ParseTier

        state = _from_document(self._document(tier="light", priority="interactive"))

        assert (state.tier, state.priority) == (ParseTier.LIGHT, Priority.INTERACTIVE)

    def test_a_value_is_logged_once(self, caplog: pytest.LogCaptureFixture) -> None:
        from app.modules.pipeline import models
        from app.modules.pipeline.state import _from_document

        models._REPORTED.discard(("tier", "pico"))
        with caplog.at_level("WARNING", logger=models.__name__):
            for _ in range(3):
                _from_document(self._document(tier="pico"))

        assert [r.getMessage() for r in caplog.records].count(
            "Stage state with unknown tier 'pico' (written by a newer release): read as heavy"
        ) == 1

    @pytest.mark.asyncio
    async def test_one_bad_row_does_not_stop_get_many_for_its_revision(self) -> None:
        from app.modules.pipeline.state import GraphStageStateStore

        graph = AsyncMock()
        graph.stage_states_for_revision = AsyncMock(return_value=[
            self._document(), self._document(id="vr:rev:entities", stage="entities", tier="nano", priority="urgent"),
        ])

        states = await GraphStageStateStore(graph).get_many("vr", "rev")

        assert set(states) == {"classify", "entities"}


class TestArangoOwedCopyWritesRetryWriteConflicts:
    """A write-write conflict is not a fence mismatch: a copy whose due time was not written is never visited again."""

    @pytest.fixture(autouse=True)
    def _no_backoff(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("app.services.graph_db.arango.arango_http_provider.asyncio.sleep", AsyncMock())
        monkeypatch.setattr("app.services.graph_db.arango.arango_http_provider.current_org_id", lambda: "org-1")

    CALLS = (
        ("settle_owed_copy", ("copy-1", "rev-a", "classify", {}), {}),
        ("set_owed_due_time", ("copy-1", "rev-a", "classify", 5), {}),
        ("remove_orphan_owed_markers", ("copy-1", "rev-a"), {}),
    )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("method", "args", "kwargs"), CALLS)
    async def test_a_conflict_is_retried_and_the_write_lands(self, method: str, args: tuple, kwargs: dict) -> None:
        provider = _arango(side_effect=[_conflict(ARANGO_CONFLICT), _conflict(ARANGO_CONFLICT), [1]])
        assert await getattr(provider, method)(*args, **kwargs) is True
        assert provider.http_client.execute_aql.await_count == 3

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("method", "args", "kwargs"), CALLS)
    async def test_a_conflict_that_outlasts_the_retries_raises_for_the_caller_to_defer(self, method: str, args: tuple, kwargs: dict) -> None:
        from app.exceptions.graph_db_exceptions import GraphLockUnavailableError

        provider = _arango(side_effect=_conflict(ARANGO_CONFLICT))
        with pytest.raises(GraphLockUnavailableError):
            await getattr(provider, method)(*args, **kwargs)


class TestOwedCopyFieldsAreWrittenOnlyWhereTheLiveSchemaDeclaresThem:
    """A mixed fleet during an upgrade: the replicas share one database. While the live ``records`` schema does not declare the owed markers and the
    reconcile token, a replica of this release writes a copy as before they existed (COMPLETED, owing nothing) and arms no token; once the schema is
    widened, every replica writes them, an older one that started first included."""

    @staticmethod
    def _fleet() -> tuple[dict, ArangoHTTPProvider, ArangoHTTPProvider]:
        from app.schema.arango.documents import record_schema

        live = {"schema": {"rule": {"properties": {k: v for k, v in record_schema["rule"]["properties"].items()
                                                   if k not in ("classifyOwed", "classifyOwedDueAt", "entitiesOwed", "entitiesOwedDueAt", "duplicateReconcileToken",
                                                                "owedSince")}}}}
        replicas = []
        for _ in range(2):
            provider = _arango()
            provider.http_client.get_collection_schema = AsyncMock(side_effect=lambda _name: live["schema"])
            replicas.append(provider)
        return live, replicas[0], replicas[1]

    @pytest.mark.asyncio
    async def test_the_fields_wait_for_the_schema_on_every_replica_and_follow_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.schema.arango.documents import record_schema

        live, first, second = self._fleet()
        assert [await first.accepts_owed_copy_fields(), await second.accepts_owed_copy_fields()] == [False, False]
        live["schema"] = {"rule": {"properties": record_schema["rule"]["properties"]}}      # a replica of this release widened it
        assert await first.accepts_owed_copy_fields() is False, "a no is read again only after the recheck interval"
        first._owed_schema_recheck_at = 0.0
        second._owed_schema_recheck_at = 0.0
        assert [await first.accepts_owed_copy_fields(), await second.accepts_owed_copy_fields()] == [True, True]
        live["schema"] = {"rule": {"properties": {}}}
        assert await first.accepts_owed_copy_fields() is True, "a yes is kept"

    @pytest.mark.asyncio
    async def test_a_copy_is_written_as_before_the_markers_while_the_schema_lacks_them(self) -> None:
        from app.services.graph_db.interface.graph_db_provider import (
            copy_enrichment_fields,
        )

        _live, first, _second = self._fleet()
        twin = {"extractionStatus": "COMPLETED", "contentRev": "r1"}
        fields = copy_enrichment_fields("COMPLETED", twin, 1, entities_owed=True, owed_markers=await first.accepts_owed_copy_fields())
        assert fields == {"extractionStatus": "COMPLETED"}
        assert "classifyOwed" in copy_enrichment_fields("COMPLETED", twin, 1, entities_owed=True)

    @pytest.mark.asyncio
    async def test_the_reconcile_token_is_not_written_while_the_schema_lacks_it(self) -> None:
        _live, first, _second = self._fleet()
        first.http_client.execute_aql = AsyncMock(return_value=[1])
        assert await first.update_node_fields_if_match("r1", "records", {"duplicateReconcilePending": True, "duplicateReconcileToken": 2}, {"duplicateReconcilePending": None})
        assert "duplicateReconcileToken" not in first.http_client.execute_aql.await_args.kwargs["bind_vars"]["updates"]

    @pytest.mark.asyncio
    async def test_a_schema_that_cannot_be_read_is_an_outage_not_a_narrow_schema(self) -> None:
        """A failed read must not answer "no" (the copy would be written COMPLETED with no markers and never settled): it raises, and the
        next call reads again."""
        _live, first, _second = self._fleet()
        first.http_client.get_collection_schema = AsyncMock(side_effect=ConnectionError("database down"))
        with pytest.raises(ConnectionError):
            await first.accepts_owed_copy_fields()
        with pytest.raises(ConnectionError):
            await first.accepts_owed_copy_fields()
        assert first.http_client.get_collection_schema.await_count == 2, "a failed read is not remembered as a no"

    @pytest.mark.asyncio
    async def test_the_promotion_arms_the_primary_without_the_token_while_the_schema_lacks_it(self) -> None:
        """``batch_update_nodes`` does not strip the token itself: the promotion leaves it out by the same answer its copies' payload was
        built with, so the write is not refused and the copies are promoted from a payload that agrees with it."""
        _live, first, _second = self._fleet()
        primary = {"_key": "r1", "id": "r1", "md5Checksum": "m", "orgId": "org", "extractionStatus": "COMPLETED", "contentRev": "r1"}
        queued = {"_key": "copy", "id": "copy", "indexingStatus": "QUEUED", "orgId": "org", "md5Checksum": "m"}
        first.http_client.execute_aql = AsyncMock(side_effect=[[primary], [queued]])
        first.batch_update_nodes = AsyncMock(return_value=True)
        first._promote_queued_copies = AsyncMock(return_value=1)
        assert await first.update_queued_duplicates_status("r1", "COMPLETED", "vr-1", run_md5="m") == 1
        nodes = first.batch_update_nodes.await_args.args[0]
        assert "duplicateReconcileToken" not in nodes[0] and nodes[0]["duplicateReconcilePending"] is True
        promoted = first._promote_queued_copies.await_args.args[0]
        assert "classifyOwed" not in promoted[0], "the payload agrees: no owed markers either"


class TestParkFlagOnTheStatusWrite:
    @pytest.mark.asyncio
    async def test_fields_without_a_reason_keep_the_flag_of_a_record_that_stays_parked(self) -> None:
        provider = _neo4j([])
        await provider.update_indexing_status_for_record_ids(["r1"], "AUTO_INDEX_OFF", fields={"refreshIntentId": "x"})
        statement = _query(provider.client.execute_query)
        assert "n.parkedWhileOff = CASE WHEN $status = 'AUTO_INDEX_OFF' THEN n.parkedWhileOff ELSE null END" in statement
        assert "$fields.reason" not in statement

    @pytest.mark.asyncio
    async def test_fields_with_a_reason_set_or_clear_it_by_that_reason(self) -> None:
        provider = _neo4j([])
        await provider.update_indexing_status_for_record_ids(["r1"], "AUTO_INDEX_OFF", fields={"reason": "x"})
        assert "$status = 'AUTO_INDEX_OFF' AND $fields.reason = " in _query(provider.client.execute_query)
