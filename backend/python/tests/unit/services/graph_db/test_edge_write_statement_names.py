"""An edge write is named after the provider method that made it, in the per-statement metrics and in db.query.slow.

The four Neo4j edge writers (batch_create_edges, create_edges_if_absent, replace_edges_to, replace_record_permissions) run their statement
through ``_run_under_app_lock``, whatever their grants: with none it only forwards the statement. Named after that frame, every edge write of
every caller (classification, named entities, sync) landed in one ``_run_under_app_lock`` bucket, which read as app-lock contention (linux
scale run: 13,372 slow calls in that bucket). ArangoDB's edge writers reach theirs through ``_retry_clashes`` and
``_retry_write_conflicts``, which only forward too.

The knowledge hub's reads are named the same way: they reach the client through ``_kh_query``, ``_kh_run``, ``_kh_timed`` and
``_kh_until_deadline``, and named after the last one every slow listing statement landed in one bucket.
"""
import itertools
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.utils import db_query_log
from app.utils import graph_call_metrics as gcm
from app.utils.request_deadline import deadline_after
from tests.support.graph_call_overhead import clean_graph_metrics  # noqa: F401 (a fixture)

SKIP = (__name__,)


class _Client:
    """Stands in for Neo4jClient: its frames are the client the name walk skips, decorated as Neo4jClient.execute_query is."""

    def __init__(self, logger: logging.Logger) -> None:
        self.logger = logger
        self.rows = [{"created": 1, "matched": 1, "done": 1, "made": [], "lock_new": []}]

    @db_query_log.query_logged("neo4j", "execute_query", describe=lambda e: (None, "internal", {}, True), skip=SKIP)
    @gcm.measured("neo4j", "execute_query", skip=SKIP)
    async def execute_query(self, query: str, parameters: dict | None = None, txn_id: str | None = None, **_: object) -> list:
        return self.rows


class _ArangoClient:
    """Stands in for ArangoHTTPClient, decorated as its execute_aql is."""

    def __init__(self, logger: logging.Logger) -> None:
        self.logger = logger

    @db_query_log.query_logged("arango", "execute_aql", describe=lambda e: (None, "internal", {}, True), skip=SKIP)
    @gcm.measured("arango", "execute_aql", skip=SKIP)
    async def execute_aql(self, query: str, bind_vars: dict | None = None, txn_id: str | None = None, **_: object) -> list:
        return [{}]


@pytest.fixture(autouse=True)
def _fresh(clean_graph_metrics: None, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setenv("DB_SLOW_QUERY_MS", "1")
    # every reading of db_query_log's clock is a second after the last, so each call is over the 1 ms slow threshold
    clock = itertools.count()
    monkeypatch.setattr(db_query_log, "time", SimpleNamespace(perf_counter=lambda: float(next(clock))))


@pytest.fixture
def provider() -> Neo4jProvider:
    p = Neo4jProvider.__new__(Neo4jProvider)
    p.logger = logging.getLogger("test_edge_write_statement_names")
    p.validator = MagicMock()
    p.client = _Client(p.logger)
    return p


@pytest.fixture
def arango() -> ArangoHTTPProvider:
    p = ArangoHTTPProvider.__new__(ArangoHTTPProvider)
    p.logger = logging.getLogger("test_edge_write_statement_names")
    p.http_client = _ArangoClient(p.logger)
    return p


def _edges() -> list[dict]:
    return [{"from_id": "r1", "from_collection": CollectionNames.RECORDS.value, "to_id": "c1",
             "to_collection": CollectionNames.CATEGORIES.value, "createdAtTimestamp": 1}]


def _names() -> list[str]:
    return sorted(r["statement"] for r in gcm.snapshot()["statements"])


def _slow_callers(caplog: pytest.LogCaptureFixture) -> list[str]:
    return sorted({r.caller for r in caplog.records if getattr(r, "caller", None)})


async def test_batch_create_edges_without_grants_is_named_after_itself(provider, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger=provider.logger.name):
        await provider.batch_create_edges(_edges(), CollectionNames.BELONGS_TO_CATEGORY.value)
    assert _names() == ["neo4j_provider.Neo4jProvider.batch_create_edges"]
    assert _slow_callers(caplog) == ["neo4j_provider.Neo4jProvider.batch_create_edges"]


async def test_create_edges_if_absent_without_grants_is_named_after_itself(provider, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger=provider.logger.name):
        await provider.create_edges_if_absent(_edges(), CollectionNames.BELONGS_TO_CATEGORY.value)
    assert _names() == ["neo4j_provider.Neo4jProvider.create_edges_if_absent"]
    assert _slow_callers(caplog) == ["neo4j_provider.Neo4jProvider.create_edges_if_absent"]


async def test_a_grant_write_under_the_app_lock_is_named_after_its_method_too(provider) -> None:
    grant = [{"from_id": "u1", "from_collection": CollectionNames.USERS.value, "to_id": "r1",
              "to_collection": CollectionNames.RECORDS.value, "type": "USER", "role": "READER", "createdAtTimestamp": 1}]
    await provider.batch_create_edges(grant, CollectionNames.PERMISSION.value,
                                      lock_grants=[("users", "u1", "records", "r1")], lock_held=set())
    assert _names() == ["neo4j_provider.Neo4jProvider.batch_create_edges"]


async def test_a_batch_committing_write_is_named_after_its_method_through_the_retry_loop(
    provider, caplog: pytest.LogCaptureFixture,
) -> None:
    """heal_taxonomy_alias_nodes runs a ``CALL {} IN TRANSACTIONS`` statement through _run_idempotent_write and _retry_idempotent_write."""
    provider.client.rows = [{"healed": 0}]      # not healed yet: one batch statement per taxonomy collection
    with caplog.at_level(logging.WARNING, logger=provider.logger.name):
        await provider.heal_taxonomy_alias_nodes()
    assert _names() == ["neo4j_provider.Neo4jProvider.heal_taxonomy_alias_nodes"]
    assert _slow_callers(caplog) == ["neo4j_provider.Neo4jProvider.heal_taxonomy_alias_nodes"]


@pytest.mark.parametrize(("deadline_s", "transaction"), [(30, None), (None, None), (None, "txn-1")],
                         ids=["under-a-deadline", "no-deadline", "in-a-transaction"])
async def test_a_knowledge_hub_read_is_named_after_the_method_that_built_it(
    provider, caplog: pytest.LogCaptureFixture, deadline_s: float | None, transaction: str | None,
) -> None:
    provider._KH_SERVER_CHECK_S = 0      # no read of the server's start time beside the statements

    async def read_both() -> None:
        await provider._kh_v3_chain_top_candidates("app-1", ["r1"], transaction)
        await provider._kh_v3_chain_top_groups("app-1", "org-1", ["r1"], None, transaction)

    await read_both()      # outside a transaction a statement's first run makes its plan, in a task of its own
    caplog.clear()
    gcm.reset()
    with caplog.at_level(logging.WARNING, logger=provider.logger.name), deadline_after(deadline_s):
        await read_both()
    builders = ["neo4j_provider.Neo4jProvider._kh_v3_chain_top_candidates", "neo4j_provider.Neo4jProvider._kh_v3_chain_top_groups"]
    assert _names() == builders
    assert _slow_callers(caplog) == builders


@pytest.mark.parametrize("method", ["batch_create_edges", "create_edges_if_absent"])
async def test_an_arango_edge_write_is_named_after_its_method_through_the_retry_loops(
    arango, method: str, caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger=arango.logger.name):
        await getattr(arango, method)(_edges(), CollectionNames.BELONGS_TO_CATEGORY.value)
    assert _names() == [f"arango_http_provider.ArangoHTTPProvider.{method}"]
    assert _slow_callers(caplog) == [f"arango_http_provider.ArangoHTTPProvider.{method}"]
