"""``get_people_by_emails`` on each provider and the data store: every person with an address is returned, since two can
share one and a caller taking grants off a person's content must reach both."""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.base.data_store.graph_data_store import GraphTransactionStore
from app.core.org_context import for_org
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres.people import PeopleMixin

# Two people share bo's address; the store answers them out of id order.
PEOPLE = [("p-bo-2", "bo@x.test"), ("p-ana", "ana@x.test"), ("p-bo-1", "bo@x.test")]
WANT = {"ana@x.test": ["p-ana"], "bo@x.test": ["p-bo-1", "p-bo-2"]}


def _arango() -> ArangoHTTPProvider:
    p = ArangoHTTPProvider.__new__(ArangoHTTPProvider)
    p.logger = MagicMock()
    p.http_client = MagicMock(execute_aql=AsyncMock(return_value=[{"email": e, "id": k} for k, e in PEOPLE]))
    return p


def _neo4j() -> Neo4jProvider:
    p = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    p.client = MagicMock(execute_query=AsyncMock(return_value=[{"email": e, "id": k} for k, e in PEOPLE]))
    return p


def _pg_vetted() -> PeopleMixin:
    p = object.__new__(PeopleMixin)
    p.logger = logging.getLogger("t")
    p._principals_by_email = AsyncMock(return_value=[{"node_id": k, "doc": {"email": e}} for k, e in PEOPLE])
    p._id_rows = AsyncMock(return_value=[])
    return p


def _pg_statement() -> PeopleMixin:
    """The vetted read cannot answer (out of its bounds), so the statement does."""
    p = object.__new__(PeopleMixin)
    p.logger = logging.getLogger("t")
    p._principals_by_email = AsyncMock(return_value=None)
    p._id_rows = AsyncMock(return_value=[{"node_id": k, "doc": {"email": e}} for k, e in PEOPLE])
    return p


@pytest.mark.parametrize("make", [_arango, _neo4j, _pg_vetted, _pg_statement],
                         ids=["arango", "neo4j", "postgres-vetted", "postgres-statement"])
@pytest.mark.asyncio
async def test_every_person_with_an_address_is_returned_in_id_order(make) -> None:
    p = make()
    with for_org("o1", job="t"):
        assert await p.get_people_by_emails(["bo@x.test", "ana@x.test", "nobody@x.test"], "o1") == WANT


@pytest.mark.parametrize("make", [_arango, _neo4j, _pg_vetted], ids=["arango", "neo4j", "postgres"])
@pytest.mark.asyncio
async def test_no_addresses_read_nothing(make) -> None:
    p = make()
    with for_org("o1", job="t"):
        assert await p.get_people_by_emails([], "o1") == {}


@pytest.mark.asyncio
async def test_the_data_store_passes_every_match_through_in_its_transaction() -> None:
    provider = MagicMock(get_people_by_emails=AsyncMock(return_value=WANT))
    store = GraphTransactionStore.__new__(GraphTransactionStore)
    store.graph_provider, store.txn = provider, "txn-1"

    assert await store.get_people_by_emails(["ana@x.test", "bo@x.test"], "o1") == WANT
    provider.get_people_by_emails.assert_awaited_once_with(["ana@x.test", "bo@x.test"], "o1", transaction="txn-1")
