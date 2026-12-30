"""The connector listings, the knowledge-hub filter options and the member list raise a failed read when asked (``raise_on_error``), on every store.

``get_filtered_connector_instances`` and ``get_user_connector_instances`` (the connector lists) and
``get_knowledge_hub_filter_options`` (the knowledge-graph routes' connector catalog) answer a failed read with the absent
value by default, so the code-graph tool gating, Slack thread and agent readers keep reading ``[]`` as "nothing to do". A route that
would list that as "no connectors" or "not found" passes ``raise_on_error=True``, as the code graph's repo resolution does.
``get_records_by_record_group`` (a record group's records) takes the same flag. Each store is the real provider with
only its lowest client faked: every query fails with a connection error (``down``) or matches nothing (``empty``).
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.org_context import MissingOrgContext, OrgContext, bind, pop, push
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres.provider import PostgresGraphProvider

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

ORG, USER, USER_KEY = "org-1", "u1", "uk1"


class _Down(ConnectionError):
    """What a stopped store raises (Neo4j ServiceUnavailable, aiohttp ClientConnectorError, asyncpg OSError)."""


def _query(mode: str) -> Callable[..., Any]:
    async def answer(*_a: object, **_k: object) -> list:
        if mode == "down":
            raise _Down("graph down at 10.0.0.7:7687")
        return []
    return answer


def _neo4j(mode: str) -> Neo4jProvider:
    p = Neo4jProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    p.client = AsyncMock()
    p.client.execute_query = AsyncMock(side_effect=_query(mode))
    return p


def _arango(mode: str) -> ArangoHTTPProvider:
    p = ArangoHTTPProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    p.http_client = AsyncMock()
    p.http_client.execute_aql = AsyncMock(side_effect=_query(mode))
    return p


def _postgres(mode: str) -> PostgresGraphProvider:
    class _Tx:
        async def fetchrow(self, sql: str, *_a: object) -> tuple | None:
            # a server always answers the planner settings read (kg.reader.seeks); every other row is absent
            return ("on", "on", "on", "on", "off", "off", "off", "off", "off", "off") if "pipeshub:kg.seek_on" in sql else None

        async def fetch(self, *_a: object) -> list:
            return []

        async def fetchval(self, *_a: object) -> int:
            return 0

    async def run(fn: Callable, *_a: object, **_k: object) -> object:
        if mode == "down":
            raise _Down("graph down at 10.0.0.7:5432")
        return await fn(_Tx())

    db = MagicMock()
    db.run = AsyncMock(side_effect=run)
    return PostgresGraphProvider(MagicMock(spec=logging.Logger), db)


STORES = {"neo4j": _neo4j, "arango": _arango, "postgres": _postgres}

# (method, positional args, keyword args, the absent answer)
READS: dict[str, tuple[tuple[Any, ...], dict[str, Any], Any]] = {
    "get_filtered_connector_instances": (("apps", "orgAppRelation", ORG, USER), {"scope": "team", "is_admin": True}, ([], 0)),
    "get_user_connector_instances": (("apps", USER, ORG, "team", "personal"), {}, []),
    "get_knowledge_hub_filter_options": ((USER_KEY, ORG), {}, {"apps": []}),
    "get_organization_users": ((ORG,), {"search": "ann"}, ([], 0)),
    # the code graph's per-repo access sample (the ``sample_record_ids_in_group`` default) reads through it with the flag
    "get_records_by_record_group": (("rg-1", "conn-1", ORG, 0), {"limit": 5}, []),
}


@pytest.fixture(autouse=True)
def _org() -> Iterator[None]:
    with bind(OrgContext(ORG, USER, "user", f"user:{USER}", "t")):
        yield


def _failure_lines(provider: Any) -> list:  # noqa: ANN401 - any of the three providers
    return [c for c in provider.logger.mock_calls if "graph.provider" in str(c)]


async def _call(provider: Any, method: str, **kw: object) -> object:  # noqa: ANN401
    args, base_kw, _ = READS[method]
    return await getattr(provider, method)(*args, **base_kw, **kw)


@pytest.mark.parametrize("method", READS)
@pytest.mark.parametrize("store", STORES)
class TestEveryStoreAndRead:
    async def test_a_failed_read_raises_when_asked_and_logs_nothing(self, store: str, method: str) -> None:
        provider = STORES[store]("down")
        with pytest.raises(_Down):
            await _call(provider, method, raise_on_error=True)
        assert _failure_lines(provider) == []  # the route that answers the 503 logs it, once

    async def test_without_the_flag_a_failed_read_keeps_the_absent_answer_and_logs_it(self, store: str, method: str) -> None:
        provider = STORES[store]("down")
        assert await _call(provider, method) == READS[method][2]
        assert _failure_lines(provider)

    @pytest.mark.parametrize("flag", [False, True])
    async def test_a_real_absence_is_the_absent_answer(self, store: str, method: str, flag: bool) -> None:
        flagged = {"raise_on_error": True} if flag else {}
        assert await _call(STORES[store]("empty"), method, **flagged) == READS[method][2]


class TestPostgresOrg:
    # Another org, or no org id, is an absence the provider answers before it reads: never an error, even under the flag.
    @pytest.mark.parametrize(("method", "args"), [
        ("get_filtered_connector_instances", ("apps", "orgAppRelation", "org-2", USER)),
        ("get_filtered_connector_instances", ("apps", "orgAppRelation", "", USER)),
        ("get_user_connector_instances", ("apps", USER, "org-2", "team", "personal")),
        ("get_knowledge_hub_filter_options", (USER_KEY, "org-2")),
    ])
    async def test_another_org_is_absent_not_an_error_under_the_flag(self, method: str, args: tuple) -> None:
        assert await getattr(_postgres("down"), method)(*args, raise_on_error=True) == READS[method][2]

    @pytest.mark.parametrize("method", ["get_filtered_connector_instances", "get_user_connector_instances"])
    async def test_no_bound_org_is_an_error_with_or_without_the_flag(self, method: str) -> None:
        token = push(None)
        try:
            for flagged in ({}, {"raise_on_error": True}):
                with pytest.raises(MissingOrgContext):
                    await _call(_postgres("empty"), method, **flagged)
        finally:
            pop(token)
