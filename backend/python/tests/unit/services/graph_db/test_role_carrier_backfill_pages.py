"""The role carrier backfill reads one bounded page of a connector's records per call, from the cursor the
connector's node keeps, under a claim only one process holds, and marks the set exact for the version of the
person-role edge types it was read under; on both stores with mocked clients.
tests/integration/graph_db/test_record_query_real_backends.py runs it against servers."""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest
from neo4j.exceptions import Neo4jError

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.common import utils
from app.services.graph_db.common.utils import (
    role_carrier_edge_types,
    role_carriers_version,
)
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

VERSION = role_carriers_version()


def _neo4j(*results: list) -> Neo4jProvider:
    p = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    p.client = AsyncMock()
    p.client.execute_query = AsyncMock(side_effect=list(results))
    return p


def _arango(*results: list) -> ArangoHTTPProvider:
    p = ArangoHTTPProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    p.http_client = AsyncMock()
    p.http_client.execute_aql = AsyncMock(side_effect=list(results))
    return p


def _claimed(after: str | None = None) -> list:
    return [{"done": False, "free": True, "after": after}]


def _page(size: int, last: str | None, carriers: list[str] | None = None) -> list:
    return [{"carriers": carriers or [], "size": size, "last_id": last}]


class TestNeo4j:
    async def test_a_first_page_reads_from_the_start_and_stops_at_the_limit(self) -> None:
        p = _neo4j(_claimed(), _page(50, "r-0050", ["TICKET:ASSIGNED_TO"]), [{"mine": True, "forward": True}])
        assert await p.backfill_role_carriers("org", "app", limit=50) is False
        _, page, write = p.client.execute_query.await_args_list
        assert "LIMIT $limit" in page.args[0] and "r.id > $after" in page.args[0]
        assert page.kwargs["parameters"]["limit"] == 50 and page.kwargs["parameters"]["after"] == ""
        assert page.kwargs["parameters"]["edges"] == role_carrier_edge_types()
        assert "a.roleCarriersAfter = CASE WHEN $done THEN null ELSE $last END" in write.args[0]
        params = write.kwargs["parameters"]
        assert params["last"] == "r-0050" and params["done"] is False and params["version"] == VERSION
        assert params["props"] == {"roleCarrier:TICKET:ASSIGNED_TO": True}

    async def test_a_later_page_resumes_after_the_saved_cursor(self) -> None:
        p = _neo4j(_claimed("r-0400"), _page(3, "r-0403"), [{"mine": True, "forward": True}])
        assert await p.backfill_role_carriers("org", "app") is True
        assert p.client.execute_query.await_args_list[1].kwargs["parameters"]["after"] == "r-0400"
        assert p.client.execute_query.await_args_list[2].kwargs["parameters"]["done"] is True

    async def test_the_page_seeks_the_connector_id_index(self) -> None:
        p = _neo4j(_claimed(), _page(0, None), [{"mine": True, "forward": True}])
        await p.backfill_role_carriers("org", "app")
        page = p.client.execute_query.await_args_list[1]
        # ORDER BY names the index's properties in sequence, or the page is sorted.
        assert "USING INDEX r:Record(connectorId, id)" in page.args[0]
        assert "ORDER BY r.connectorId, r.id" in page.args[0]

    async def test_a_index_still_building_reads_the_page_without_the_hint(self) -> None:
        refused = Neo4jError._hydrate_neo4j(code="Neo.ClientError.Schema.IndexNotFound", message="refused")
        p = _neo4j(_claimed(), refused, _page(0, None), [{"mine": True, "forward": True}])
        assert await p.backfill_role_carriers("org", "app") is True
        _, hinted, unhinted, _ = p.client.execute_query.await_args_list
        assert "USING INDEX" in hinted.args[0] and "USING INDEX" not in unhinted.args[0]
        assert hinted.kwargs["parameters"] == unhinted.kwargs["parameters"]

    @pytest.mark.parametrize("cursor", [[{"done": True, "free": True, "after": None}], []], ids=["exact", "no-node"])
    async def test_nothing_is_read_once_the_set_is_exact_or_without_a_node(self, cursor: list) -> None:
        p = _neo4j(cursor)
        assert await p.backfill_role_carriers("org", "app") is True
        assert p.client.execute_query.await_count == 1

    async def test_a_connector_another_process_pages_is_left_to_it(self) -> None:
        p = _neo4j([{"done": False, "free": False, "after": None}])
        assert await p.backfill_role_carriers("org", "app") is None
        assert p.client.execute_query.await_count == 1

    async def test_a_page_written_after_the_claim_ran_out_is_not_ours(self) -> None:
        p = _neo4j(_claimed(), _page(500, "r-0500"), [{"mine": False, "forward": True}])
        assert await p.backfill_role_carriers("org", "app") is None

    async def test_a_page_another_process_has_passed_leaves_the_cursor_and_asks_for_more(self) -> None:
        p = _neo4j(_claimed(), _page(3, "r-0003"), [{"mine": True, "forward": False}])
        # A short page is the end of the connector only when its write moved the cursor.
        assert await p.backfill_role_carriers("org", "app", limit=500) is False

    async def test_the_cursor_is_written_by_the_owner_and_only_forward(self) -> None:
        p = _neo4j(_claimed(), _page(1, "r-1"), [{"mine": True, "forward": True}])
        await p.backfill_role_carriers("org", "app", limit=1)
        write = p.client.execute_query.await_args_list[2].args[0]
        assert "a.roleCarriersClaim = $owner" in write and "a.roleCarriersAfter < $last" in write
        assert "SET a._LOCK_ = true" in write and "REMOVE a._LOCK_" in write
        claim = p.client.execute_query.await_args_list[0].args[0]
        assert claim.index("SET a._LOCK_ = true") < claim.index("a.roleCarriersClaim = $owner")

    async def test_only_the_orgs_own_apps_are_read_or_marked(self) -> None:
        p = _neo4j(_claimed(), _page(0, None), [{"mine": True, "forward": True}], [])
        await p.backfill_role_carriers("org", "app")
        await p.get_role_carriers("org", ["app"])
        for call in p.client.execute_query.await_args_list:
            query = call.args[0]
            if "a.orgId" not in query and "r.orgId = $org_id" in query:
                continue  # the page reads the org's own records
            assert "a.orgId = $org_id" in query and "ORG_APP_RELATION" in query
            assert call.kwargs["parameters"]["org_id"] == "org"
        assert p.client.execute_query.await_args_list[1].kwargs["parameters"]["org_id"] == "org"

    async def test_a_connector_is_exact_only_for_the_version_it_was_completed_under(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [{"id": "app", "version": VERSION, "carriers": ["TICKET:ASSIGNED_TO"]},
                {"id": "old", "version": "0000000000000000", "carriers": ["MAIL:CREATED_BY"]},
                {"id": "never", "version": None, "carriers": []}]
        p = _neo4j(rows, rows[:1])
        assert await p.get_role_carriers("org", ["app", "old", "never"]) == {
            "app": frozenset({"TICKET:ASSIGNED_TO"}), "old": None, "never": None}
        # Another person-role edge set (a new relation a connector now writes): the same stored version no longer matches.
        monkeypatch.setattr(utils, "PERSON_ROLE_EDGE_TYPES", frozenset({*utils.PERSON_ROLE_EDGE_TYPES, "SPONSORED_BY"}))
        assert role_carriers_version() != VERSION
        assert await p.get_role_carriers("org", ["app"]) == {"app": None}

    async def test_a_completed_connector_under_other_edge_types_is_paged_again_from_the_start(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(utils, "PERSON_ROLE_EDGE_TYPES", frozenset({*utils.PERSON_ROLE_EDGE_TYPES, "SPONSORED_BY"}))
        p = _neo4j(_claimed(), _page(0, None), [{"mine": True, "forward": True}])
        assert await p.backfill_role_carriers("org", "app") is True
        claim, page, write = p.client.execute_query.await_args_list
        assert claim.kwargs["parameters"]["version"] == role_carriers_version() != VERSION
        # The claim reads "done" against that version, and a cursor left by another version is not resumed.
        assert "a.roleCarriersVersion = $version" in claim.args[0]
        assert "a.roleCarriersScan = $version" in claim.args[0]
        assert "SPONSORED_BY" in page.kwargs["parameters"]["edges"]
        assert write.kwargs["parameters"]["version"] == role_carriers_version()


class TestArango:
    @staticmethod
    def _page_row(*, mine: bool = True, forward: bool = True, done: bool = False) -> list:
        return [{"mine": mine, "forward": forward, "done": done}]

    async def test_a_first_page_reads_from_the_start_and_stops_at_the_limit(self) -> None:
        p = _arango([{"after": None}], self._page_row())
        assert await p.backfill_role_carriers("org", "app", limit=50) is False
        page = p.http_client.execute_aql.await_args_list[1]
        assert "LIMIT @limit" in page.args[0] and "@after" not in page.args[0]
        assert page.args[1]["limit"] == 50 and "after" not in page.args[1]
        assert page.args[1]["edges"] == role_carrier_edge_types() and page.args[1]["version"] == VERSION

    async def test_a_later_page_resumes_after_the_saved_cursor(self) -> None:
        p = _arango([{"after": "r-0400"}], self._page_row(done=True))
        assert await p.backfill_role_carriers("org", "app") is True
        page = p.http_client.execute_aql.await_args_list[1]
        assert "r._key > @after" in page.args[0] and page.args[1]["after"] == "r-0400"

    @pytest.mark.parametrize("state", [[{"done": True}], []], ids=["exact", "no-node"])
    async def test_nothing_is_read_once_the_set_is_exact_or_without_a_node(self, state: list) -> None:
        p = _arango([], state)
        assert await p.backfill_role_carriers("org", "app") is True
        assert p.http_client.execute_aql.await_count == 2

    async def test_a_connector_another_process_pages_is_left_to_it(self) -> None:
        p = _arango([], [{"done": False}])
        assert await p.backfill_role_carriers("org", "app") is None
        assert p.http_client.execute_aql.await_count == 2

    async def test_a_page_written_after_the_claim_ran_out_is_not_ours(self) -> None:
        p = _arango([{"after": None}], self._page_row(mine=False))
        assert await p.backfill_role_carriers("org", "app") is None

    async def test_a_page_another_process_has_passed_leaves_the_cursor_and_asks_for_more(self) -> None:
        p = _arango([{"after": None}], self._page_row(forward=False, done=False))
        assert await p.backfill_role_carriers("org", "app") is False

    async def test_the_cursor_is_written_by_the_owner_and_only_forward(self) -> None:
        p = _arango([{"after": None}], self._page_row())
        await p.backfill_role_carriers("org", "app")
        write = p.http_client.execute_aql.await_args_list[1].args[0]
        assert "a.roleCarriersClaim == @owner" in write and "a.roleCarriersAfter < last" in write
        claim = p.http_client.execute_aql.await_args_list[0]
        assert "a.roleCarriersVersion != @version" in claim.args[0]
        assert claim.args[1]["owner"] == p.http_client.execute_aql.await_args_list[1].args[1]["owner"]

    async def test_only_the_orgs_own_apps_are_read_or_marked(self) -> None:
        p = _arango([{"after": None}], self._page_row(done=True), [])
        await p.backfill_role_carriers("org", "app")
        await p.get_role_carriers("org", ["app"])
        for call in p.http_client.execute_aql.await_args_list:
            assert "a.orgId == @org_id" in call.args[0] and "orgAppRelation" in call.args[0]
            assert call.args[1]["org_id"] == "org"

    async def test_a_connector_is_exact_only_for_the_version_it_was_completed_under(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [{"id": "app", "version": VERSION, "carriers": ["TICKET:ASSIGNED_TO"]},
                {"id": "old", "version": "0000000000000000", "carriers": ["MAIL:CREATED_BY"]},
                {"id": "never", "version": None, "carriers": []}]
        p = _arango(rows, rows[:1])
        assert await p.get_role_carriers("org", ["app", "old", "never"]) == {
            "app": frozenset({"TICKET:ASSIGNED_TO"}), "old": None, "never": None}
        monkeypatch.setattr(utils, "PERSON_ROLE_EDGE_TYPES", frozenset({*utils.PERSON_ROLE_EDGE_TYPES, "SPONSORED_BY"}))
        assert await p.get_role_carriers("org", ["app"]) == {"app": None}

    async def test_a_completed_connector_under_other_edge_types_is_paged_again_from_the_start(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(utils, "PERSON_ROLE_EDGE_TYPES", frozenset({*utils.PERSON_ROLE_EDGE_TYPES, "SPONSORED_BY"}))
        p = _arango([{"after": None}], self._page_row(done=True))
        assert await p.backfill_role_carriers("org", "app") is True
        claim, page = p.http_client.execute_aql.await_args_list
        assert claim.args[1]["version"] == role_carriers_version() != VERSION
        # A cursor left by another version is not resumed, and "done" is read against this one.
        assert "OLD.roleCarriersScan == @version" in claim.args[0]
        assert "SPONSORED_BY" in page.args[1]["edges"]
