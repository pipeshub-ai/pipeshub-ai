"""ArangoDB people reads probe each record's own edges: ``record_filter_matching`` (the record-filter engine's people
kind) and ``get_record_ids_matching`` (the knowledge hub's author filter) build their query from one shared probe.
Building the query runs here without a store, so a probe lost in a merge fails in the unit tier, not only against a
real store (where a search answers "unavailable" and a listing nothing)."""
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.common.record_filter_spec import PeopleSpec


@pytest.fixture
def provider() -> ArangoHTTPProvider:
    p = ArangoHTTPProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    p.http_client = AsyncMock()
    p.execute_query = AsyncMock(return_value=["r-1"])
    return p


def _query(provider: ArangoHTTPProvider) -> tuple[str, dict]:
    call = provider.execute_query.await_args
    return call.args[0], call.kwargs["bind_vars"]


SPEC = PeopleSpec(user_ids=("u-1",), person_ids=("p-1",), out_types=("CREATED_BY",), in_types=("SHARED_WITH",))


@pytest.mark.asyncio
async def test_the_engine_people_read_probes_each_record_for_the_clause(provider: ArangoHTTPProvider) -> None:
    assert await provider.record_filter_matching("org-1", SPEC, ["r-1", "r-2"]) == {"r-1"}
    query, bind = _query(provider)
    assert "FOR ref IN @people" in query and "OUTBOUND rec" in query and "INBOUND rec" in query
    assert "p.orgId == @org_id" in query          # a person of another org never matches
    assert bind["org_id"] == "org-1" and bind["people"] == [SPEC.as_ref()]


@pytest.mark.asyncio
async def test_the_listing_people_read_probes_each_record_for_every_clause(provider: ArangoHTTPProvider) -> None:
    await provider.get_record_ids_matching(["r-1"], "org-1", people=[SPEC.as_ref()])
    query, bind = _query(provider)
    assert "FOR ref IN @people" in query and "p.orgId == @org_id" in query
    assert bind["org_id"] == "org-1"
