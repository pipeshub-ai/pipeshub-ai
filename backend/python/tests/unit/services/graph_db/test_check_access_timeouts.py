"""The access check runs each statement under a time limit when its caller sets one, on every
backend: Neo4j's server-side limit (`Query(timeout=)`), ArangoDB's `maxRuntime` with the client
giving up a moment later, and PostgreSQL's statement limit for the units the check runs in. A
check past its limit fails as unavailable, which every caller reads as "hide", never as "show".

The record access route a shared chat's read calls sets the read limit, and answers 503 within
its own budget when the graph stops answering at all, where no server-side limit can fire."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from fastapi import HTTPException

from app.api.routes import chatbot
from app.api.routes.chatbot import check_viewer_record_access
from app.services.graph_db.arango.arango_http_client import ArangoHTTPClient
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.interface.graph_db_provider import (
    ACCESS_CHECK_READ_TIMEOUT_SECONDS,
    AccessCheck,
)
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres import permissions as pg_permissions
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from app.utils.chat_helpers import accessible_node_names
from tests.support.settle import settle

ORG = "org-1"


class TestCheckAccess:
    async def test_the_limit_reaches_the_backends_rows(self) -> None:
        provider = Neo4jProvider.__new__(Neo4jProvider)
        provider.logger = MagicMock()
        seen: dict[str, Any] = {}

        async def rows(user_key: str, org_id: str, node_ids: list, vrids: list, *, access: Any, transaction: Any,  # noqa: ANN401
                       timeout: float | None = None) -> list:
            seen["timeout"] = timeout
            return []

        provider._kh_v3_accessible_rows = rows
        await provider.check_access("user-key", ORG, node_ids=["n1"], timeout=2.0)
        assert seen == {"timeout": 2.0}

    async def test_with_no_limit_a_backend_without_the_keyword_still_answers(self) -> None:
        provider = Neo4jProvider.__new__(Neo4jProvider)
        provider.logger = MagicMock()

        async def rows(user_key: str, org_id: str, node_ids: list, vrids: list, *, access: Any, transaction: Any) -> list:  # noqa: ANN401
            return [{"id": "n1"}]

        provider._kh_v3_accessible_rows = rows
        assert (await provider.check_access("user-key", ORG, node_ids=["n1"])).node_ids == frozenset({"n1"})

    async def test_with_limit_a_backend_without_the_keyword_still_answers(self) -> None:
        provider = Neo4jProvider.__new__(Neo4jProvider)
        provider.logger = MagicMock()

        async def rows(user_key: str, org_id: str, node_ids: list, vrids: list, *, access: Any, transaction: Any) -> list:  # noqa: ANN401
            return [{"id": "n1"}]

        provider._kh_v3_accessible_rows = rows
        assert (await provider.check_access("user-key", ORG, node_ids=["n1"], timeout=2.0)).node_ids == frozenset({"n1"})

    def test_a_read_waits_two_seconds_a_statement(self) -> None:
        assert ACCESS_CHECK_READ_TIMEOUT_SECONDS == 2.0


class TestNeo4j:
    async def test_the_grants_and_the_rows_statements_run_under_the_limit(self) -> None:
        provider = Neo4jProvider.__new__(Neo4jProvider)
        provider.logger = MagicMock()
        provider.client = MagicMock()
        provider.client.execute_query = AsyncMock(side_effect=[
            [{"grantees": ["user-key"], "gatedApps": ["app"], "grantSets": []}],
            [{"items": []}],
        ])

        await provider._kh_v3_accessible_rows("user-key", ORG, ["n1"], [], access=None, transaction=None, timeout=2.0)

        timeouts = [call.kwargs.get("timeout") for call in provider.client.execute_query.await_args_list]
        assert len(timeouts) == 2
        assert all(isinstance(t, float) and 0 < t <= 2.0 for t in timeouts)
        assert timeouts[1] <= timeouts[0]

    async def test_check_access_shares_one_deadline_and_stops_cold_plan_wait(self) -> None:
        from app.exceptions.graph_db_exceptions import (
            PermissionVerificationUnavailableError,
        )
        from app.services.graph_db.common import transaction_timeout as tx_timeout_mod

        provider = Neo4jProvider.__new__(Neo4jProvider)
        provider.logger = MagicMock()
        provider.client = MagicMock()
        now = [100.0]
        seen_timeouts: list[float | None] = []

        async def _staged_query(*_a: object, timeout: float | None = None, **_kw: object) -> list[dict[str, object]]:
            seen_timeouts.append(timeout)
            if len(seen_timeouts) == 1:
                now[0] += 1.25
                return [{"grantees": ["user-key"], "gatedApps": ["app"], "grantSets": []}]
            return [{"items": []}]

        provider.client.execute_query = AsyncMock(side_effect=_staged_query)
        with patch.object(tx_timeout_mod, "_monotonic", side_effect=lambda: now[0]):
            await provider._kh_v3_accessible_rows(
                "user-key", ORG, ["n1"], [], access=None, transaction=None, timeout=2.0,
            )
        assert seen_timeouts == [pytest.approx(2.0), pytest.approx(0.75)]

        # Cold-plan wait is also bounded by check_access timeout (not left to wait on request_deadline).
        cold_provider = Neo4jProvider.__new__(Neo4jProvider)
        cold_provider.logger = MagicMock()
        cold_provider.client = MagicMock()
        cold_provider._KH_SERVER_CHECK_S = 0.0
        plan_started = asyncio.Event()
        release_plan = asyncio.Event()

        async def _hung_cold_plan(*_a: object, **_kw: object) -> list[dict[str, object]]:
            plan_started.set()
            await release_plan.wait()
            return [{"items": []}]

        cold_provider.client.execute_query = AsyncMock(side_effect=_hung_cold_plan)
        real_wait_for = asyncio.wait_for
        expired_plan = False

        async def _expire_plan_after_start(coro: object, timeout: float | None = None) -> object:
            nonlocal expired_plan
            if not expired_plan and timeout is not None and timeout <= 2.0:
                expired_plan = True
                task = asyncio.ensure_future(coro)  # type: ignore[arg-type]
                await real_wait_for(plan_started.wait(), timeout=timeout)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise TimeoutError
            return await real_wait_for(coro, timeout=timeout)  # type: ignore[arg-type]

        try:
            with patch("app.services.graph_db.neo4j.neo4j_provider.asyncio.wait_for", side_effect=_expire_plan_after_start):
                with pytest.raises(TimeoutError):
                    await settle(cold_provider._kh_v3_accessible_rows(
                        "user-key", ORG, ["n1"], [],
                        access={"grantee_ids": ["user-key"], "gated_app_ids": ["app"], "by_connector": {"app": []}},
                        transaction=None,
                        timeout=2.0,
                    ))
            assert plan_started.is_set()
            assert expired_plan is True
        finally:
            release_plan.set()
            planning, _ = cold_provider._kh_plans()
            if planning:
                await settle(asyncio.gather(*list(planning.values()), return_exceptions=True))

        # Public check_access maps a cold-plan timeout to PermissionVerificationUnavailableError.
        plan_started.clear()
        release_plan.clear()
        expired_plan = False
        cold_provider._kh_plans()[1].clear()
        try:
            with patch("app.services.graph_db.neo4j.neo4j_provider.asyncio.wait_for", side_effect=_expire_plan_after_start):
                with pytest.raises(PermissionVerificationUnavailableError) as exc_info:
                    await settle(cold_provider.check_access(
                        "user-key", ORG, node_ids=["n1"],
                        access={"grantee_ids": ["user-key"], "gated_app_ids": ["app"], "by_connector": {"app": []}},
                        timeout=2.0,
                    ))
            assert plan_started.is_set()
            assert expired_plan is True
            assert isinstance(exc_info.value.__cause__, TimeoutError)
        finally:
            release_plan.set()
            planning, _ = cold_provider._kh_plans()
            if planning:
                await settle(asyncio.gather(*list(planning.values()), return_exceptions=True))


def _arango() -> tuple[ArangoHTTPProvider, list[dict[str, Any]]]:
    provider = ArangoHTTPProvider.__new__(ArangoHTTPProvider)
    provider.logger = MagicMock()
    provider.http_client = MagicMock()
    stages = {text: name for name, text in ArangoHTTPProvider._kh_v3_check_aql().items()}
    calls: list[dict[str, Any]] = []

    async def execute_aql(query: str, bind_vars: dict | None = None, **kwargs: Any) -> list:  # noqa: ANN401
        stage = stages.get(query, "grants")
        calls.append({"stage": stage, **kwargs})
        if stage == "grants":
            return [{"grantees": ["u"], "gatedApps": ["app"], "grants": []}]
        if stage == "targets":
            return [{"id": i, "vrid": None, "connectorId": "app", "indexingStatus": "COMPLETED", "isInternal": False,
                     "ok": False, "walk": True} for i in bind_vars["kh_ids"]]
        if stage == "seeds":
            return [{"node": i, "seed": "s1"} for i in bind_vars["kh_ids"]]
        return []

    provider.http_client.execute_aql = AsyncMock(side_effect=execute_aql)
    return provider, calls


class TestArango:
    @pytest.mark.parametrize("concurrent_max", [0, 50], ids=["staged", "side by side"])
    async def test_every_statement_of_the_check_runs_under_the_limit(self, concurrent_max: int) -> None:
        provider, calls = _arango()
        provider._KH_CHECK_CONCURRENT_MAX = concurrent_max

        await provider._kh_v3_accessible_rows("u", ORG, ["a", "b"], [], access=None, transaction=None, timeout=2.0)

        assert {call["stage"] for call in calls} >= {"grants", "targets", "from_app", "declared", "seeds"}
        assert all(
            isinstance(call.get("max_runtime"), float)
            and 0 < call["max_runtime"] <= 2.0
            and call.get("client_timeout") == pytest.approx(call["max_runtime"] + 1.0)
            for call in calls
        ), calls

    async def test_with_no_limit_the_statements_keep_their_own(self) -> None:
        provider, calls = _arango()
        await provider._kh_v3_accessible_rows("u", ORG, ["a"], [], access=None, transaction=None)
        assert all("client_timeout" not in call and "max_runtime" not in call for call in calls), calls


class _Response:
    def __init__(self, body: dict) -> None:
        self.status, self._body = 201, body

    async def json(self) -> dict:
        return self._body

    async def text(self) -> str:
        return ""

    async def __aenter__(self) -> "_Response":
        return self

    async def __aexit__(self, *args: object) -> None:
        return None


class TestArangoClient:
    @pytest.fixture
    def client(self) -> ArangoHTTPClient:
        return ArangoHTTPClient(base_url="http://localhost:8529", username="root", password="x", database="db", logger=MagicMock())

    async def test_the_client_stops_waiting_at_its_own_limit_on_every_page(self, client: ArangoHTTPClient) -> None:
        session = MagicMock()
        session.post.return_value = _Response({"result": [1], "hasMore": True, "id": "c1"})
        session.put.return_value = _Response({"result": [2], "hasMore": False})

        with patch.object(client, "_get_session", AsyncMock(return_value=session)):
            assert await client.execute_aql("RETURN 1", max_runtime=2.0, client_timeout=3.0) == [1, 2]

        assert session.post.call_args.kwargs["timeout"] == aiohttp.ClientTimeout(total=3.0)
        assert session.post.call_args.kwargs["json"]["options"] == {"maxRuntime": 2.0}
        assert session.put.call_args.kwargs["timeout"] == aiohttp.ClientTimeout(total=3.0)

    async def test_without_a_client_limit_the_session_default_applies(self, client: ArangoHTTPClient) -> None:
        session = MagicMock()
        session.post.return_value = _Response({"result": [], "hasMore": False})

        with patch.object(client, "_get_session", AsyncMock(return_value=session)):
            await client.execute_aql("RETURN 1")

        assert "timeout" not in session.post.call_args.kwargs


class _Db:
    """`KernelDB.run` as the provider calls it: records each unit's options and runs its body."""

    def __init__(self) -> None:
        self.units: list[dict[str, Any]] = []

    async def run(self, fn: Any, **opts: Any) -> Any:  # noqa: ANN401
        self.units.append(opts)
        return await fn(MagicMock())


def _postgres() -> PostgresGraphProvider:
    provider = PostgresGraphProvider.__new__(PostgresGraphProvider)
    provider.logger = MagicMock()
    provider._db = _Db()
    provider._txns = {}
    return provider


@pytest.fixture
def pg_request() -> Any:  # noqa: ANN401
    user = SimpleNamespace(kind="user")
    with (
        patch.object(pg_permissions, "current_org_id", return_value=ORG),
        patch.object(pg_permissions, "current_or_system", return_value=user),
        patch("app.services.graph_db.postgres.base.current_or_system", return_value=user),
        patch.object(pg_permissions.access_sql, "accessible_rows", AsyncMock(return_value=[])),
    ):
        yield


class TestPostgres:
    async def test_the_grants_and_the_walk_run_in_the_checks_one_limited_unit(self, pg_request: Any) -> None:  # noqa: ANN401
        # One check reads one state of the graph: the gate, the grants and the walk share the check's own unit.
        provider = _postgres()
        gate = AsyncMock(return_value=None)
        with patch.object(pg_permissions.kg_read, "enabled", return_value=False), \
                patch.object(PostgresGraphProvider, "_gate_rows", gate):
            await provider._kh_v3_accessible_rows("user-key", ORG, ["n1"], [], access=None, transaction=None, timeout=2.0)

        assert [unit.get("timeout_ms") for unit in provider._db.units] == [2000]
        walk = pg_permissions.access_sql.accessible_rows
        assert gate.await_count == walk.await_count == 1
        # Both on the connection of that one unit.
        assert gate.await_args.args[0] is walk.await_args.args[0]

    async def test_the_kg_read_runs_in_a_limited_unit_too(self, pg_request: Any) -> None:  # noqa: ANN401
        provider = _postgres()

        async def kg_rows(run: Any, *_a: Any, **_k: Any) -> list:  # noqa: ANN401
            await run(AsyncMock(return_value=None))
            return []

        with patch.object(pg_permissions.kg_read, "enabled", return_value=True), \
                patch.object(pg_permissions.kg_read, "accessible_rows", kg_rows):
            await provider._kh_v3_accessible_rows(
                "user-key", ORG, ["n1"], [], access={"grantee_ids": [], "gated_app_ids": [], "by_connector": {}},
                transaction=None, timeout=2.0,
            )

        assert [unit.get("timeout_ms") for unit in provider._db.units] == [2000]

    async def test_with_no_limit_the_units_keep_the_class_limit(self, pg_request: Any) -> None:  # noqa: ANN401
        provider = _postgres()
        with patch.object(pg_permissions.kg_read, "enabled", return_value=False), \
                patch.object(PostgresGraphProvider, "_gate_rows", AsyncMock(return_value=None)):
            await provider._kh_v3_accessible_rows("user-key", ORG, ["n1"], [], access=None, transaction=None)

        assert all("timeout_ms" not in unit for unit in provider._db.units)


def _request(body: dict) -> MagicMock:
    request = MagicMock()
    request.json = AsyncMock(return_value=body)
    return request


class TestTheRecordAccessRoute:
    async def test_the_check_behind_a_read_runs_with_the_read_limit(self) -> None:
        with patch("app.api.routes.chatbot.readable_for_reader", AsyncMock(return_value={})) as check:
            await check_viewer_record_access(_request({"recordIds": ["a"]}), AsyncMock(), {"orgId": ORG, "userId": "viewer"})
        assert check.await_args.kwargs["timeout"] == ACCESS_CHECK_READ_TIMEOUT_SECONDS

    async def test_a_graph_that_stops_answering_is_a_503_within_the_routes_budget(self) -> None:
        async def never(*_a: object, **_k: object) -> dict:
            await asyncio.Event().wait()
            return {}

        with patch("app.api.routes.chatbot.readable_for_reader", never), \
                patch.object(chatbot, "RECORD_ACCESS_BUDGET_SECONDS", 0.05, create=True):
            with pytest.raises(HTTPException) as err:
                await asyncio.wait_for(
                    check_viewer_record_access(_request({"recordIds": ["a"]}), AsyncMock(), {"orgId": ORG, "userId": "viewer"}),
                    2,
                )
        assert err.value.status_code == 503

    async def test_an_address_lookup_that_stops_answering_is_a_503_too(self) -> None:
        graph = AsyncMock()

        async def never(*_a: object, **_k: object) -> list:
            await asyncio.Event().wait()
            return []

        graph.get_records_by_weburls = never
        with patch.object(chatbot, "RECORD_ACCESS_BUDGET_SECONDS", 0.05, create=True):
            with pytest.raises(HTTPException) as err:
                await asyncio.wait_for(
                    check_viewer_record_access(_request({"webUrls": ["https://x/r"]}), graph, {"orgId": ORG, "userId": "viewer"}),
                    2,
                )
        assert err.value.status_code == 503


class TestAccessibleNodeNames:
    async def test_the_limit_reaches_the_check(self) -> None:
        graph = AsyncMock()
        graph.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key"})
        graph.check_access = AsyncMock(return_value=AccessCheck(node_ids=frozenset({"a"}), names={"a": "A"}))

        assert await accessible_node_names(graph, {"a"}, "viewer", ORG, timeout=2.0) == {"a": "A"}
        assert graph.check_access.await_args.kwargs["timeout"] == 2.0

    async def test_with_no_limit_the_check_is_called_as_before(self) -> None:
        graph = AsyncMock()
        graph.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key"})
        graph.check_access = AsyncMock(return_value=AccessCheck())

        await accessible_node_names(graph, {"a"}, "viewer", ORG)
        assert "timeout" not in graph.check_access.await_args.kwargs


class _FakeAccessTimeoutTx:
    def __init__(self, *, blocked: asyncio.Event | None = None, user_row: dict[str, object] | None = None) -> None:
        self._blocked = blocked
        self._user_row = user_row

    async def fetch(self, _sql: str, *_args: object) -> list[dict[str, object]]:
        if self._blocked is not None:
            await self._blocked.wait()
        return []

    async def fetchrow(self, _sql: str, *_args: object) -> dict[str, object] | None:
        if self._blocked is not None:
            await self._blocked.wait()
        return self._user_row

    async def fetchval(self, _sql: str, *_args: object) -> object:
        if self._blocked is not None:
            await self._blocked.wait()
        return None


class _FakeAccessTimeoutDb:
    def __init__(self, tx: _FakeAccessTimeoutTx) -> None:
        self._tx = tx
        self.units: list[dict[str, object]] = []

    async def run(self, fn: object, **kwargs: object) -> object:
        self.units.append(dict(kwargs))
        return await fn(self._tx)  # type: ignore[operator]


def _make_neo4j_access_provider(*, return_value: object = None, blocked: asyncio.Event | None = None) -> object:
    from unittest.mock import AsyncMock, MagicMock

    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    provider.client = AsyncMock()
    if blocked is not None:

        async def _slow(*_args: object, **_kwargs: object) -> object:
            await blocked.wait()
            return return_value or []

        provider.client.execute_query = AsyncMock(side_effect=_slow)
    else:
        provider.client.execute_query = AsyncMock(return_value=return_value if return_value is not None else [])
    return provider


def _make_arango_access_provider(*, return_value: object = None, blocked: asyncio.Event | None = None) -> object:
    from unittest.mock import AsyncMock, MagicMock

    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider

    provider = ArangoHTTPProvider(logger=MagicMock(), config_service=MagicMock())
    provider.http_client = AsyncMock()
    if blocked is not None:

        async def _slow(*_args: object, **_kwargs: object) -> object:
            await blocked.wait()
            return return_value or []

        provider.http_client.execute_aql = AsyncMock(side_effect=_slow)
    else:
        provider.http_client.execute_aql = AsyncMock(return_value=return_value if return_value is not None else [])
    return provider


@pytest.mark.asyncio
async def test_neo4j_access_reads_propagate_and_omit_timeout() -> None:
    from unittest.mock import AsyncMock

    from app.core.org_context import for_org

    provider = _make_neo4j_access_provider(return_value=[])
    user_doc = {"_key": "uk1", "id": "uk1", "userId": "u1", "orgId": "org1"}
    with for_org("org1", job="t"):
        await provider.get_entity_access_context("u1", "org1", timeout=2.5)
        assert 0 < provider.client.execute_query.await_args.kwargs["timeout"] <= 2.5

        provider.client.execute_query.reset_mock()
        await provider.get_entity_access_context("u1", "org1")
        assert "timeout" not in provider.client.execute_query.await_args.kwargs

        with pytest.raises(TimeoutError):
            await provider.get_entity_access_context("u1", "org1", timeout=0)

        provider.client.execute_query.reset_mock()
        await provider.get_knowledge_hub_access_context_v2("u1", "org1", timeout=3.0)
        assert 0 < provider.client.execute_query.await_args.kwargs["timeout"] <= 3.0

        provider.client.execute_query.reset_mock()
        await provider.get_knowledge_hub_access_context_v2("u1", "org1")
        assert "timeout" not in provider.client.execute_query.await_args.kwargs

        provider.get_user_by_user_id = AsyncMock(return_value=user_doc)  # type: ignore[method-assign]
        provider.client.execute_query.reset_mock()
        await provider.get_accessible_virtual_record_ids("u1", "org1", filters={"apps": ["c1"]}, timeout=2.5)
        assert provider.client.execute_query.await_args_list
        assert all(0 < c.kwargs["timeout"] <= 2.5 for c in provider.client.execute_query.await_args_list)

        provider.client.execute_query.reset_mock()
        await provider.get_accessible_virtual_record_ids("u1", "org1", filters={"apps": ["c1"]})
        assert provider.client.execute_query.await_args_list
        assert all("timeout" not in c.kwargs for c in provider.client.execute_query.await_args_list)

        containers_provider = _make_neo4j_access_provider(return_value=[])
        containers_provider = _make_neo4j_access_provider(return_value=[{"id": "app1", "ready": True}])
        containers_provider.get_user_by_user_id = AsyncMock(return_value=user_doc)  # type: ignore[method-assign]
        containers_provider.get_knowledge_hub_access_context_v2 = AsyncMock(  # type: ignore[method-assign]
            return_value={"gated_app_ids": ["app1"], "grantee_ids": []},
        )
        containers = await containers_provider.get_accessible_containers("u1", "org1", timeout=2.5)
        assert containers.fallback_reason is None
        assert containers.app_ids == frozenset({"app1"})
        assert all(0 < c.kwargs["timeout"] <= 2.5 for c in containers_provider.client.execute_query.await_args_list)

        containers_provider.client.execute_query.reset_mock()
        await containers_provider.get_accessible_containers("u1", "org1")
        containers_no_timeout = await containers_provider.get_accessible_containers("u1", "org1")
        assert containers_no_timeout.app_ids == frozenset({"app1"})
        assert all("timeout" not in c.kwargs for c in containers_provider.client.execute_query.await_args_list)


@pytest.mark.asyncio
async def test_neo4j_hung_access_reads_fail_within_timeout() -> None:
    from unittest.mock import AsyncMock

    from app.core.org_context import for_org

    hung = _make_neo4j_access_provider(blocked=asyncio.Event())
    with for_org("org1", job="t"):
        with pytest.raises(TimeoutError):
            await hung.get_entity_access_context("u1", "org1", timeout=0.05)
        with pytest.raises(TimeoutError):
            await hung.get_knowledge_hub_access_context_v2("uk1", "org1", timeout=0.05)
        with pytest.raises(TimeoutError):
            await hung.get_gated_apps("uk1", "org1", timeout=0.05)
        with pytest.raises(TimeoutError):
            await hung.get_accessible_virtual_record_ids(
                "u1", "org1", filters={"apps": ["c1"]}, raise_on_error=True, timeout=0.05,
            )

        containers = await hung.get_accessible_containers("u1", "org1", timeout=0.05)
        assert containers.fallback_reason == "query_failed"

        # Timeout also applies once user resolves and the grants query hangs.
        hung.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1", "id": "uk1"})  # type: ignore[method-assign]
        with pytest.raises(TimeoutError):
            await hung.get_accessible_virtual_record_ids(
                "u1", "org1", filters={"apps": ["c1"]}, raise_on_error=True, timeout=0.05,
            )
        assert (await hung.get_accessible_containers("u1", "org1", timeout=0.05)).fallback_reason == "query_failed"


@pytest.mark.asyncio
async def test_arango_access_reads_propagate_and_omit_timeout() -> None:
    from unittest.mock import AsyncMock

    from app.core.org_context import for_org

    provider = _make_arango_access_provider(return_value=[])
    user_doc = {"_key": "uk1", "id": "uk1", "userId": "u1", "orgId": "org1"}
    with for_org("org1", job="t"):
        await provider.get_entity_access_context("u1", "org1", timeout=2.5)
        kwargs = provider.http_client.execute_aql.await_args.kwargs
        assert 0 < kwargs["max_runtime"] <= 2.5
        assert kwargs["client_timeout"] > kwargs["max_runtime"]

        provider.http_client.execute_aql.reset_mock()
        await provider.get_entity_access_context("u1", "org1")
        kwargs = provider.http_client.execute_aql.await_args.kwargs
        assert "max_runtime" not in kwargs
        assert "client_timeout" not in kwargs

        with pytest.raises(TimeoutError):
            await provider.get_entity_access_context("u1", "org1", timeout=0)

        provider.http_client.execute_aql.reset_mock()
        await provider.get_knowledge_hub_access_context_v2("u1", "org1", timeout=3.0)
        assert 0 < provider.http_client.execute_aql.await_args.kwargs["max_runtime"] <= 3.0

        provider.get_user_by_user_id = AsyncMock(return_value=user_doc)  # type: ignore[method-assign]
        provider.http_client.execute_aql.reset_mock()
        await provider.get_accessible_virtual_record_ids("u1", "org1", filters={"apps": ["c1"]}, timeout=2.5)
        assert 0 < provider.http_client.execute_aql.await_args.kwargs["max_runtime"] <= 2.5

        provider_c = _make_arango_access_provider(return_value=[])
        provider_c.get_user_by_user_id = AsyncMock(return_value=user_doc)  # type: ignore[method-assign]
        containers = await provider_c.get_accessible_containers("u1", "org1", timeout=2.5)
        assert containers.fallback_reason is None
        assert 0 < provider_c.http_client.execute_aql.await_args.kwargs["max_runtime"] <= 2.5

        provider_c.http_client.execute_aql.reset_mock()
        await provider_c.get_accessible_containers("u1", "org1")
        assert "max_runtime" not in provider_c.http_client.execute_aql.await_args.kwargs


@pytest.mark.asyncio
async def test_arango_hung_access_reads_fail_within_timeout() -> None:
    from unittest.mock import AsyncMock

    from app.core.org_context import for_org

    hung = _make_arango_access_provider(blocked=asyncio.Event())
    with for_org("org1", job="t"):
        with pytest.raises(TimeoutError):
            await hung.get_entity_access_context("u1", "org1", timeout=0.05)
        with pytest.raises(TimeoutError):
            await hung.get_knowledge_hub_access_context_v2("uk1", "org1", timeout=0.05)
        with pytest.raises(TimeoutError):
            await hung.get_gated_apps("uk1", "org1", timeout=0.05)
        with pytest.raises(TimeoutError):
            await hung.get_accessible_virtual_record_ids(
                "u1", "org1", filters={"apps": ["c1"]}, raise_on_error=True, timeout=0.05,
            )

        containers = await hung.get_accessible_containers("u1", "org1", timeout=0.05)
        assert containers.fallback_reason == "query_failed"

        hung.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1", "id": "uk1"})  # type: ignore[method-assign]
        with pytest.raises(TimeoutError):
            await hung.get_accessible_virtual_record_ids(
                "u1", "org1", filters={"apps": ["c1"]}, raise_on_error=True, timeout=0.05,
            )
        assert (await hung.get_accessible_containers("u1", "org1", timeout=0.05)).fallback_reason == "query_failed"


@pytest.mark.asyncio
async def test_postgres_access_reads_propagate_and_omit_timeout() -> None:
    import logging

    from app.core.org_context import for_org
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

    user_row = {"node_id": "uk1", "doc": {"_key": "uk1", "id": "uk1", "userId": "u1", "orgId": "org1"}}
    tx = _FakeAccessTimeoutTx(user_row=user_row)
    db = _FakeAccessTimeoutDb(tx)
    provider = PostgresGraphProvider(logging.getLogger("t"), db)

    with for_org("org1", job="t"):
        await provider.get_entity_access_context("u1", "org1", timeout=2.5)
        assert any("timeout_ms" in u and 0 < int(u["timeout_ms"]) <= 2500 for u in db.units)  # type: ignore[arg-type]

        db.units.clear()
        await provider.get_entity_access_context("u1", "org1")
        assert db.units and all("timeout_ms" not in u for u in db.units)

        db.units.clear()
        await provider.get_knowledge_hub_access_context_v2("u1", "org1", timeout=2.5)
        assert db.units and all(0 < int(u["timeout_ms"]) <= 2500 for u in db.units)  # type: ignore[arg-type]

        db.units.clear()
        await provider.get_accessible_virtual_record_ids("u1", "org1", filters={"apps": ["c1"]}, timeout=2.5)
        assert any("timeout_ms" in u and 0 < int(u["timeout_ms"]) <= 2500 for u in db.units)  # type: ignore[arg-type]

        db.units.clear()
        await provider.get_accessible_virtual_record_ids("u1", "org1", filters={"apps": ["c1"]})
        assert db.units and all("timeout_ms" not in u for u in db.units)

        db.units.clear()
        await provider.get_accessible_containers("u1", "org1", timeout=2.5)
        assert any("timeout_ms" in u and 0 < int(u["timeout_ms"]) <= 2500 for u in db.units)  # type: ignore[arg-type]

        db.units.clear()
        await provider.get_gated_apps("u1", "org1", timeout=2.5)
        assert db.units and all(0 < int(u["timeout_ms"]) <= 2500 for u in db.units)  # type: ignore[arg-type]

    hung_db = _FakeAccessTimeoutDb(_FakeAccessTimeoutTx(blocked=asyncio.Event()))
    hung_provider = PostgresGraphProvider(logging.getLogger("t"), hung_db)
    with for_org("org1", job="t"):
        with pytest.raises(TimeoutError):
            await hung_provider.get_entity_access_context("u1", "org1", timeout=0.05)
        with pytest.raises(TimeoutError):
            await hung_provider.get_knowledge_hub_access_context_v2("uk1", "org1", timeout=0.05)
        with pytest.raises(TimeoutError):
            await hung_provider.get_gated_apps("uk1", "org1", timeout=0.05)
        with pytest.raises(TimeoutError):
            await hung_provider.get_accessible_virtual_record_ids(
                "u1", "org1", filters={"apps": ["c1"]}, raise_on_error=True, timeout=0.05,
            )
        containers = await hung_provider.get_accessible_containers("u1", "org1", timeout=0.05)
        assert containers.fallback_reason == "query_failed"


@pytest.mark.asyncio
async def test_neo4j_memoized_accessible_containers_honors_shorter_caller_timeout() -> None:
    from unittest.mock import AsyncMock

    from app.core.org_context import for_org
    from app.utils.turn_memo import begin_turn, end_turn

    provider = _make_neo4j_access_provider()
    provider.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1", "id": "uk1"})  # type: ignore[method-assign]
    provider.get_knowledge_hub_access_context_v2 = AsyncMock(  # type: ignore[method-assign]
        return_value={"gated_app_ids": ["a"], "grantee_ids": []},
    )
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_once(*_args: object, **_kwargs: object) -> list[dict[str, object]]:
        started.set()
        await release.wait()
        return [{"id": "a", "ready": True}]

    provider.client.execute_query = AsyncMock(side_effect=slow_once)

    with for_org("org1", job="t"):
        turn_tasks = begin_turn()
        try:
            first_task = asyncio.create_task(
                provider.get_accessible_containers("u1", "org1", timeout=5.0),
            )
            await settle(started.wait())

            short = await settle(provider.get_accessible_containers("u1", "org1", timeout=0.05))

            assert not release.is_set()
            assert not first_task.done()
            assert short.fallback_reason == "query_failed"

            release.set()
            first = await settle(first_task)
            assert first.app_ids == frozenset({"a"})
            assert provider.client.execute_query.await_count == 1
        finally:
            await end_turn(turn_tasks)


@pytest.mark.asyncio
async def test_neo4j_memoized_accessible_containers_longer_joiner_survives_short_caller_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from app.core.org_context import for_org
    from app.services.graph_db.common import transaction_timeout as tt_mod
    from app.utils import turn_memo
    from app.utils.turn_memo import begin_turn, end_turn

    now = [100.0]
    monkeypatch.setattr(tt_mod, "_monotonic", lambda: now[0])

    provider = _make_neo4j_access_provider()
    provider.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1", "id": "uk1"})  # type: ignore[method-assign]
    provider.get_knowledge_hub_access_context_v2 = AsyncMock(  # type: ignore[method-assign]
        return_value={"gated_app_ids": ["a"], "grantee_ids": []},
    )
    short_started = asyncio.Event()
    long_joined = asyncio.Event()
    release_short = asyncio.Event()
    seen_timeouts: list[float | None] = []
    orig_shield = turn_memo._shield
    shield_calls = 0

    def _track_join(fut: object) -> object:
        nonlocal shield_calls
        shield_calls += 1
        shielded = orig_shield(fut)  # type: ignore[arg-type]
        if shield_calls >= 2:
            long_joined.set()
        return shielded

    monkeypatch.setattr(turn_memo, "_shield", _track_join)

    async def timeout_sensitive_query(*_args: object, **kwargs: object) -> list[dict[str, object]]:
        t = kwargs.get("timeout")
        seen_timeouts.append(t if isinstance(t, float) else None)
        if isinstance(t, float) and t < 3.0:
            short_started.set()
            await release_short.wait()
            raise TimeoutError("short caller budget exhausted")
        return [{"id": "a", "ready": True}]

    provider.client.execute_query = AsyncMock(side_effect=timeout_sensitive_query)

    with for_org("org1", job="t"):
        turn_tasks = begin_turn()
        try:
            short_task = asyncio.create_task(
                provider.get_accessible_containers("u1", "org1", timeout=2.0),
            )
            await settle(short_started.wait())

            long_task = asyncio.create_task(
                provider.get_accessible_containers("u1", "org1", timeout=10.0),
            )
            await settle(long_joined.wait())
            release_short.set()

            short = await settle(short_task)
            long_result = await settle(long_task)

            assert short.fallback_reason == "query_failed"
            assert long_result.app_ids == frozenset({"a"})
            assert len(seen_timeouts) == 2
            assert seen_timeouts[1] is not None and seen_timeouts[1] > 3.0
        finally:
            await end_turn(turn_tasks)


@pytest.mark.asyncio
async def test_neo4j_memoized_accessible_containers_longer_joiner_retries_after_elapsed_short_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from app.core.org_context import for_org
    from app.services.graph_db.common import transaction_timeout as tt_mod
    from app.utils import turn_memo
    from app.utils.turn_memo import begin_turn, end_turn

    now = [100.0]
    monkeypatch.setattr(tt_mod, "_monotonic", lambda: now[0])

    provider = _make_neo4j_access_provider()
    provider.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1", "id": "uk1"})  # type: ignore[method-assign]
    provider.get_knowledge_hub_access_context_v2 = AsyncMock(  # type: ignore[method-assign]
        return_value={"gated_app_ids": ["a"], "grantee_ids": []},
    )
    short_started = asyncio.Event()
    long_joined = asyncio.Event()
    release_short = asyncio.Event()
    seen_timeouts: list[float | None] = []
    orig_shield = turn_memo._shield
    shield_calls = 0

    def _track_join(fut: object) -> object:
        nonlocal shield_calls
        shield_calls += 1
        shielded = orig_shield(fut)  # type: ignore[arg-type]
        if shield_calls >= 2:
            long_joined.set()
        return shielded

    monkeypatch.setattr(turn_memo, "_shield", _track_join)

    async def elapsed_then_ok(*_args: object, **kwargs: object) -> list[dict[str, object]]:
        t = kwargs.get("timeout")
        seen_timeouts.append(t if isinstance(t, float) else None)
        if len(seen_timeouts) == 1:
            short_started.set()
            await release_short.wait()
            now[0] += 4.9  # 5s caller nearly exhausted before timing out; 6s joiner has ~1.1s left (< 5s).
            raise TimeoutError("short computation timed out near its deadline")
        return [{"id": "a", "ready": True}]

    provider.client.execute_query = AsyncMock(side_effect=elapsed_then_ok)

    with for_org("org1", job="t"):
        turn_tasks = begin_turn()
        try:
            short_task = asyncio.create_task(
                provider.get_accessible_containers("u1", "org1", timeout=5.0),
            )
            await settle(short_started.wait())

            long_task = asyncio.create_task(
                provider.get_accessible_containers("u1", "org1", timeout=6.0),
            )
            await settle(long_joined.wait())
            release_short.set()

            short = await settle(short_task)
            long_result = await settle(long_task)

            assert short.fallback_reason == "query_failed"
            assert long_result.app_ids == frozenset({"a"})
            assert len(seen_timeouts) == 2
            assert seen_timeouts[0] == pytest.approx(5.0)
            assert seen_timeouts[1] == pytest.approx(1.1)
        finally:
            await end_turn(turn_tasks)


@pytest.mark.asyncio
async def test_neo4j_memoized_accessible_containers_three_callers_successive_timeouts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from app.core.org_context import for_org
    from app.services.graph_db.common import transaction_timeout as tt_mod
    from app.utils import turn_memo
    from app.utils.turn_memo import begin_turn, end_turn

    now = [100.0]
    monkeypatch.setattr(tt_mod, "_monotonic", lambda: now[0])

    provider = _make_neo4j_access_provider()
    provider.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1", "id": "uk1"})  # type: ignore[method-assign]
    provider.get_knowledge_hub_access_context_v2 = AsyncMock(  # type: ignore[method-assign]
        return_value={"gated_app_ids": ["a"], "grantee_ids": []},
    )
    a_started = asyncio.Event()
    b_started = asyncio.Event()
    b_joined_a = asyncio.Event()
    c_joined_a = asyncio.Event()
    c_joined_b = asyncio.Event()
    release_a = asyncio.Event()
    release_b = asyncio.Event()
    seen_timeouts: list[float | None] = []
    orig_shield = turn_memo._shield
    shield_calls = 0

    def _track_join(fut: object) -> object:
        nonlocal shield_calls
        shield_calls += 1
        shielded = orig_shield(fut)  # type: ignore[arg-type]
        if shield_calls == 2:
            b_joined_a.set()
        elif shield_calls == 3:
            c_joined_a.set()
        elif shield_calls == 5:
            c_joined_b.set()
        return shielded

    monkeypatch.setattr(turn_memo, "_shield", _track_join)

    async def cascading_timeouts(*_args: object, **kwargs: object) -> list[dict[str, object]]:
        t = kwargs.get("timeout")
        seen_timeouts.append(t if isinstance(t, float) else None)
        if len(seen_timeouts) == 1:
            a_started.set()
            await release_a.wait()
            now[0] += 0.9
            raise TimeoutError("caller A timed out")
        if len(seen_timeouts) == 2:
            b_started.set()
            await release_b.wait()
            now[0] += 1.0
            raise TimeoutError("caller B timed out")
        return [{"id": "a", "ready": True}]

    provider.client.execute_query = AsyncMock(side_effect=cascading_timeouts)

    with for_org("org1", job="t"):
        turn_tasks = begin_turn()
        try:
            task_a = asyncio.create_task(provider.get_accessible_containers("u1", "org1", timeout=1.0))
            await settle(a_started.wait())

            task_b = asyncio.create_task(provider.get_accessible_containers("u1", "org1", timeout=2.0))
            await settle(b_joined_a.wait())
            task_c = asyncio.create_task(provider.get_accessible_containers("u1", "org1", timeout=5.0))
            await settle(c_joined_a.wait())

            release_a.set()
            await settle(b_started.wait())
            await settle(c_joined_b.wait())
            release_b.set()

            assert (await settle(task_a)).fallback_reason == "query_failed"
            assert (await settle(task_b)).fallback_reason == "query_failed"
            assert (await settle(task_c)).app_ids == frozenset({"a"})
            assert len(seen_timeouts) == 3
            assert seen_timeouts[0] == pytest.approx(1.0)
            assert seen_timeouts[1] == pytest.approx(1.1)
            assert seen_timeouts[2] == pytest.approx(3.1)
        finally:
            await end_turn(turn_tasks)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code",
    [
        "Neo.ClientError.Transaction.TransactionTimedOut",
        "Neo.ClientError.Transaction.TransactionTimedOutClientConfiguration",
    ],
)
async def test_neo4j_memoized_accessible_containers_classifies_server_timeout_codes(
    monkeypatch: pytest.MonkeyPatch,
    code: str,
) -> None:
    from unittest.mock import AsyncMock

    from neo4j.exceptions import Neo4jError

    from app.core.org_context import for_org
    from app.services.graph_db.common import transaction_timeout as tt_mod
    from app.utils import turn_memo
    from app.utils.turn_memo import begin_turn, end_turn

    now = [100.0]
    monkeypatch.setattr(tt_mod, "_monotonic", lambda: now[0])

    provider = _make_neo4j_access_provider()
    provider.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1", "id": "uk1"})  # type: ignore[method-assign]
    provider.get_knowledge_hub_access_context_v2 = AsyncMock(  # type: ignore[method-assign]
        return_value={"gated_app_ids": ["a"], "grantee_ids": []},
    )
    short_started = asyncio.Event()
    long_joined = asyncio.Event()
    release_short = asyncio.Event()
    calls = 0
    orig_shield = turn_memo._shield
    shield_calls = 0

    def _track_join(fut: object) -> object:
        nonlocal shield_calls
        shield_calls += 1
        shielded = orig_shield(fut)  # type: ignore[arg-type]
        if shield_calls >= 2:
            long_joined.set()
        return shielded

    monkeypatch.setattr(turn_memo, "_shield", _track_join)

    async def server_timed_out(*_args: object, **kwargs: object) -> list[dict[str, object]]:
        nonlocal calls
        calls += 1
        if isinstance(kwargs.get("timeout"), float) and kwargs["timeout"] < 3.0:
            short_started.set()
            await release_short.wait()
            raise Neo4jError._hydrate_neo4j(code=code, message="The transaction has been terminated.")
        return [{"id": "a", "ready": True}]

    provider.client.execute_query = AsyncMock(side_effect=server_timed_out)

    with for_org("org1", job="t"):
        turn_tasks = begin_turn()
        try:
            short_task = asyncio.create_task(
                provider.get_accessible_containers("u1", "org1", timeout=2.0),
            )
            await settle(short_started.wait())

            long_task = asyncio.create_task(
                provider.get_accessible_containers("u1", "org1", timeout=10.0),
            )
            await settle(long_joined.wait())
            release_short.set()

            assert (await settle(short_task)).fallback_reason == "query_failed"
            assert (await settle(long_task)).app_ids == frozenset({"a"})
            assert calls == 2
        finally:
            await end_turn(turn_tasks)


@pytest.mark.asyncio
async def test_neo4j_memoized_kh_access_v3_isolates_short_timeout_from_required_reads() -> None:
    from unittest.mock import AsyncMock

    from app.core.org_context import for_org
    from app.utils.turn_memo import begin_turn, end_turn

    provider = _make_neo4j_access_provider()
    notice_started = asyncio.Event()
    release_notice = asyncio.Event()
    seen_timeouts: list[float | None] = []

    async def query_by_timeout(*_args: object, **kwargs: object) -> list[dict[str, object]]:
        t = kwargs.get("timeout")
        seen_timeouts.append(t if isinstance(t, float) else None)
        if isinstance(t, float):
            notice_started.set()
            await release_notice.wait()
            raise TimeoutError("notice budget exhausted")
        return [{"grantees": ["uk1"], "gatedApps": ["app1"], "grantSets": []}]

    provider.client.execute_query = AsyncMock(side_effect=query_by_timeout)

    with for_org("org1", job="t"):
        turn_tasks = begin_turn()
        try:
            # Exceeds settle's 20s backstop so the event-controlled callback, not a real timer, produces the timeout.
            short_notice = asyncio.create_task(
                provider.get_knowledge_hub_access_v3("uk1", "org1", timeout=30.0),
            )
            await settle(notice_started.wait())

            required = asyncio.create_task(
                provider.get_knowledge_hub_access_v3("uk1", "org1"),
            )
            assert (await settle(required))["gated_app_ids"] == ["app1"]

            release_notice.set()
            await settle(asyncio.wait({short_notice}))
            assert short_notice.done()
            with pytest.raises(TimeoutError, match="notice budget exhausted"):
                short_notice.result()

            assert None in seen_timeouts
            assert any(t is not None and 0 < t <= 30.0 for t in seen_timeouts)
        finally:
            await end_turn(turn_tasks)


@pytest.mark.asyncio
async def test_neo4j_memoized_kh_access_v3_reuses_completed_result_without_duplicates() -> None:
    from unittest.mock import AsyncMock

    from app.core.org_context import for_org
    from app.utils.turn_memo import begin_turn, end_turn

    provider = _make_neo4j_access_provider()
    provider.client.execute_query = AsyncMock(
        return_value=[{"grantees": ["uk1"], "gatedApps": ["app1"], "grantSets": []}],
    )

    with for_org("org1", job="t"):
        turn_tasks = begin_turn()
        try:
            first = await provider.get_knowledge_hub_access_v3("uk1", "org1", timeout=2.0)
            second = await provider.get_knowledge_hub_access_v3("uk1", "org1", timeout=5.0)
            third = await provider.get_knowledge_hub_access_v3("uk1", "org1")

            assert first["gated_app_ids"] == ["app1"]
            assert second == first
            assert third == first
            assert provider.client.execute_query.await_count == 1
            assert list(turn_tasks.keys()) == [("kh_access_v3", "uk1", "org1")]
        finally:
            await end_turn(turn_tasks)


@pytest.mark.asyncio
async def test_neo4j_connector_cache_loader_computes_remaining_timeout_at_invocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from app.config.constants.arangodb import PermissionModel
    from app.services.graph_db.common import transaction_timeout as tt_mod

    clock = [100.0]
    monkeypatch.setattr(tt_mod, "_monotonic", lambda: clock[0])

    provider = _make_neo4j_access_provider()
    seen_timeouts: list[float | None] = []

    async def fake_all(_cid: str, *, timeout: float | None = None) -> dict[str, str]:
        seen_timeouts.append(timeout)
        return {"vr1": "r1"}

    async def fake_user(
        _uid: str, _oid: str, _cid: str, _mf: object, *, raise_on_error: bool = False, timeout: float | None = None,
    ) -> dict[str, str]:
        assert raise_on_error is True
        seen_timeouts.append(timeout)
        return {"vr2": "r2"}

    async def compute_after_lock(_org: str, _cid: str, loader: object) -> dict[str, str]:
        clock[0] += 1.5
        return await loader()  # type: ignore[operator]

    async def compute_user_after_lock(_org: str, _cid: str, _uid: str, loader: object) -> dict[str, str]:
        clock[0] += 2.0
        return await loader()  # type: ignore[operator]

    cache = MagicMock()
    cache.get_or_compute_app_connector = AsyncMock(side_effect=compute_after_lock)
    cache.get_or_compute_user_connector = AsyncMock(side_effect=compute_user_after_lock)
    provider.accessible_records_cache = cache
    provider._get_all_virtual_ids_for_connector = AsyncMock(side_effect=fake_all)  # type: ignore[method-assign]
    provider._get_virtual_ids_for_connector = AsyncMock(side_effect=fake_user)  # type: ignore[method-assign]

    assert await provider._get_connector_virtual_ids_cached(
        "u1", "org1", "app1", PermissionModel.APP_LEVEL.value, timeout=5.0,
    ) == {"vr1": "r1"}
    assert await provider._get_connector_virtual_ids_cached(
        "u1", "org1", "app2", PermissionModel.RECORD_LEVEL.value, timeout=5.0,
    ) == {"vr2": "r2"}
    assert seen_timeouts == [pytest.approx(3.5), pytest.approx(3.0)]


@pytest.mark.asyncio
async def test_neo4j_kh_access_v3_rejects_zero_timeout_and_bounds_client_read() -> None:
    from unittest.mock import AsyncMock

    from app.core.org_context import for_org

    provider = _make_neo4j_access_provider()
    provider.client.execute_query = AsyncMock(return_value=[])

    with for_org("org1", job="t"), pytest.raises(TimeoutError):
        await provider.get_knowledge_hub_access_v3("uk1", "org1", timeout=0)
    assert provider.client.execute_query.await_count == 0


@pytest.mark.asyncio
async def test_postgres_identity_lookup_forwards_timeout_ms_through_one() -> None:
    import logging
    from unittest.mock import AsyncMock, MagicMock

    from app.core.org_context import for_org
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

    seen_timeout_ms: list[int | None] = []

    async def fake_run(fn: object, **kwargs: object) -> object:
        seen_timeout_ms.append(kwargs.get("timeout_ms"))  # type: ignore[arg-type]
        tx = MagicMock()
        tx.fetchrow = AsyncMock(return_value={"doc": {"id": "uk1", "userId": "u1", "orgId": "org1"}})
        tx.fetch = AsyncMock(return_value=[])
        return await fn(tx)  # type: ignore[operator]

    db = MagicMock()
    db.run = AsyncMock(side_effect=fake_run)
    provider = PostgresGraphProvider(logging.getLogger("test.pg_identity_timeout"), db, MagicMock())

    with for_org("org1", job="t"):
        # Untimed call keeps default (no timeout_ms passed).
        untimed = await provider.get_user_by_user_id("u1")
        assert untimed is not None and untimed["id"] == "uk1"
        assert seen_timeout_ms[-1] is None

        # Timed identity lookup forwards server-side timeout_ms through PgBase._one.
        timed = await provider.get_user_by_user_id("u1", timeout=2.5)
        assert timed is not None and timed["id"] == "uk1"
        assert seen_timeout_ms[-1] is not None and 0 < seen_timeout_ms[-1] <= 2500

        # Entity access context and container/vrid reads forward timeout_ms to the initial identity statement.
        seen_timeout_ms.clear()
        await provider.get_entity_access_context("u1", "org1", timeout=3.0)
        assert len(seen_timeout_ms) >= 2
        assert all(t is not None and 0 < t <= 3000 for t in seen_timeout_ms)

        seen_timeout_ms.clear()
        provider.get_knowledge_hub_access_context_v2 = AsyncMock(return_value={"gated_app_ids": []})  # type: ignore[method-assign]
        await provider.get_accessible_containers("u1", "org1", timeout=3.0)
        assert seen_timeout_ms and all(t is not None and 0 < t <= 3000 for t in seen_timeout_ms)

        seen_timeout_ms.clear()
        provider.get_knowledge_hub_access_v3 = AsyncMock(return_value={"gated_app_ids": [], "by_connector": {}})  # type: ignore[method-assign]
        await provider.get_accessible_virtual_record_ids("u1", "org1", raise_on_error=True, timeout=3.0)
        assert seen_timeout_ms and all(t is not None and 0 < t <= 3000 for t in seen_timeout_ms)


@pytest.mark.asyncio
async def test_memo_timeout_isolated_shares_compatible_required_reads_and_retries_after_earlier_cutoff() -> None:
    from app.core.org_context import for_org
    from app.utils.turn_memo import (
        begin_turn,
        end_turn,
        memo_timeout_isolated,
        optional_turn_lookups,
    )

    # 1. Compatible required timed reads with slight timeout differences share one in-flight call.
    started = asyncio.Event()
    second_joined = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def shared_read(rem: float | None) -> str:
        nonlocal calls
        calls += 1
        assert rem is not None and rem > 0
        started.set()
        await release.wait()
        return "shared-ok"

    real_wait_for = asyncio.wait_for
    waiters_entered = 0

    async def _track_second_waiter(coro: object, timeout: float | None = None) -> object:
        nonlocal waiters_entered
        if timeout is not None and timeout <= 10.0:
            waiters_entered += 1
            if waiters_entered == 2:
                second_joined.set()
        return await real_wait_for(coro, timeout=timeout)  # type: ignore[arg-type]

    with for_org("org1", job="t"):
        turn_tasks = begin_turn()
        try:
            with patch("app.utils.turn_memo.asyncio.wait_for", side_effect=_track_second_waiter):
                t1 = asyncio.create_task(memo_timeout_isolated("k1", 4.99, shared_read))
                await settle(started.wait())
                t2 = asyncio.create_task(memo_timeout_isolated("k1", 4.98, shared_read))
                await settle(second_joined.wait())
                release.set()
                assert await settle(t1) == "shared-ok"
                assert await settle(t2) == "shared-ok"
                assert calls == 1
        finally:
            await end_turn(turn_tasks)

    # 2. Longer-budget required waiter retries with its own remaining budget when an earlier-cutoff shared read times out,
    #    while optional reads stay on a separate in-flight slot.
    first_started = asyncio.Event()
    long_joined = asyncio.Event()
    fail_first = asyncio.Event()
    opt_started = asyncio.Event()
    release_opt = asyncio.Event()
    seen_required_timeouts: list[float | None] = []

    async def flaky_required(rem: float | None) -> str:
        seen_required_timeouts.append(rem)
        if len(seen_required_timeouts) == 1:
            first_started.set()
            await fail_first.wait()
            raise TimeoutError("earlier cutoff expired")
        return "retried-ok"

    async def slow_optional(_rem: float | None) -> str:
        opt_started.set()
        await release_opt.wait()
        return "opt-ok"

    req_waiters = 0

    async def _track_long_waiter(coro: object, timeout: float | None = None) -> object:
        nonlocal req_waiters
        if timeout is not None and timeout <= 10.0:
            req_waiters += 1
            if req_waiters == 2:
                long_joined.set()
        return await real_wait_for(coro, timeout=timeout)  # type: ignore[arg-type]

    with for_org("org1", job="t"):
        turn_tasks = begin_turn()
        try:
            with optional_turn_lookups():
                opt_task = asyncio.create_task(memo_timeout_isolated("k2", 10.0, slow_optional))
            await settle(opt_started.wait())

            with patch("app.utils.turn_memo.asyncio.wait_for", side_effect=_track_long_waiter):
                short_req = asyncio.create_task(memo_timeout_isolated("k2", 2.0, flaky_required))
                await settle(first_started.wait())
                long_req = asyncio.create_task(memo_timeout_isolated("k2", 10.0, flaky_required))
                await settle(long_joined.wait())
                fail_first.set()

                with pytest.raises(TimeoutError, match="earlier cutoff expired"):
                    await settle(short_req)
                assert await settle(long_req) == "retried-ok"
            assert len(seen_required_timeouts) == 2
            assert seen_required_timeouts[0] is not None and seen_required_timeouts[0] <= 2.0
            assert seen_required_timeouts[1] is not None and 2.0 < seen_required_timeouts[1] <= 10.0

            release_opt.set()
            assert await settle(opt_task) == "opt-ok"
        finally:
            await end_turn(turn_tasks)

    # 3. Shorter-budget waiter joining a longer-budget shared read times out on its own wait
    #    without cancelling the shared read for the longer-budget owner.
    long_started = asyncio.Event()
    release_long = asyncio.Event()
    long_calls = 0

    async def long_shared(_rem: float | None) -> str:
        nonlocal long_calls
        long_calls += 1
        long_started.set()
        await release_long.wait()
        return "long-ok"

    real_wait_for = asyncio.wait_for
    shorter_timed_out = False

    async def _expire_shorter_wait(coro: object, timeout: float | None = None) -> object:
        nonlocal shorter_timed_out
        if not shorter_timed_out and timeout is not None and timeout <= 2.5:
            shorter_timed_out = True
            # Cancel the shielded wrapper (not the underlying task) and raise TimeoutError,
            # matching asyncio.wait_for expiry deterministically without a wall-clock sleep.
            task = asyncio.ensure_future(coro)  # type: ignore[arg-type]
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise TimeoutError
        return await real_wait_for(coro, timeout=timeout)  # type: ignore[arg-type]

    with for_org("org1", job="t"):
        turn_tasks = begin_turn()
        try:
            long_owner = asyncio.create_task(memo_timeout_isolated("k3", 10.0, long_shared))
            await settle(long_started.wait())
            with patch("app.utils.turn_memo.asyncio.wait_for", side_effect=_expire_shorter_wait):
                with pytest.raises(TimeoutError):
                    await settle(memo_timeout_isolated("k3", 2.0, long_shared))
            assert shorter_timed_out is True
            assert not long_owner.done()
            release_long.set()
            assert await settle(long_owner) == "long-ok"
            assert long_calls == 1
        finally:
            await end_turn(turn_tasks)


@pytest.mark.asyncio
async def test_neo4j_get_user_by_user_id_forwards_timeout_and_isolates_timed_memo() -> None:
    from app.core.org_context import for_org
    from app.utils.turn_memo import begin_turn, end_turn

    provider = _make_neo4j_access_provider()
    timed_started = asyncio.Event()
    release_timed = asyncio.Event()
    seen_timeouts: list[float | None] = []

    async def _query(*_a: object, **kw: object) -> list[dict[str, object]]:
        t = kw.get("timeout")
        seen_timeouts.append(t if isinstance(t, float) else None)
        if isinstance(t, float):
            timed_started.set()
            await release_timed.wait()
            raise TimeoutError("short user lookup timed out")
        return [{"u": {"id": "uk1", "userId": "u1", "orgId": "org1"}}]

    provider.client.execute_query = AsyncMock(side_effect=_query)
    provider._neo4j_to_arango_node = lambda node, *_a, **_kw: dict(node)  # type: ignore[method-assign]

    with for_org("org1", job="t"):
        turn_tasks = begin_turn()
        try:
            short_call = asyncio.create_task(
                provider.get_user_by_user_id("u1", raise_on_error=True, org_id="org1", timeout=30.0),
            )
            await settle(timed_started.wait())
            # Untimed caller is not constrained by the in-flight timed read.
            untimed = await settle(provider.get_user_by_user_id("u1", raise_on_error=True, org_id="org1"))
            assert untimed is not None and untimed["id"] == "uk1"

            release_timed.set()
            await settle(asyncio.wait({short_call}))
            assert short_call.done()
            with pytest.raises(TimeoutError, match="short user lookup timed out"):
                short_call.result()
            assert None in seen_timeouts
            assert any(t is not None and 0 < t <= 30.0 for t in seen_timeouts)
        finally:
            await end_turn(turn_tasks)


@pytest.mark.asyncio
async def test_check_access_legacy_adapter_enforces_client_timeout_and_filter_forwards_user_timeout() -> None:
    from app.exceptions.graph_db_exceptions import (
        PermissionVerificationUnavailableError,
    )

    provider = Neo4jProvider.__new__(Neo4jProvider)
    provider.logger = MagicMock()
    started = asyncio.Event()
    blocked = asyncio.Event()

    async def legacy_rows(
        user_key: str, org_id: str, node_ids: list, vrids: list, *, access: Any, transaction: Any,  # noqa: ANN401
    ) -> list:
        started.set()
        await blocked.wait()
        return []

    provider._kh_v3_accessible_rows = legacy_rows  # type: ignore[method-assign]
    real_wait_for = asyncio.wait_for

    async def _expire_legacy_after_start(coro: object, timeout: float | None = None) -> object:
        if timeout is not None and timeout <= 2.0:
            task = asyncio.ensure_future(coro)  # type: ignore[arg-type]
            await real_wait_for(started.wait(), timeout=timeout)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise TimeoutError
        return await real_wait_for(coro, timeout=timeout)  # type: ignore[arg-type]

    try:
        with patch("app.services.graph_db.interface.graph_db_provider.asyncio.wait_for", side_effect=_expire_legacy_after_start):
            with pytest.raises(PermissionVerificationUnavailableError) as exc_info:
                await settle(provider.check_access("user-key", ORG, node_ids=["n1"], timeout=2.0))
        assert started.is_set()
        assert isinstance(exc_info.value.__cause__, TimeoutError)
    finally:
        blocked.set()

    # filter_accessible_virtual_record_ids forwards remaining timeout to get_user_by_user_id when supported.
    seen_user_timeouts: list[float | None] = []

    async def timed_user(
        user_id: str, *, raise_on_error: bool = False, org_id: str | None = None, timeout: float | None = None,
    ) -> dict[str, str]:
        seen_user_timeouts.append(timeout)
        return {"id": "uk1"}

    provider.get_user_by_user_id = timed_user  # type: ignore[method-assign]
    provider.check_access = AsyncMock(return_value=MagicMock(records_by_vrid={"vr1": "r1"}))  # type: ignore[method-assign]
    out = await provider.filter_accessible_virtual_record_ids(["vr1"], "u1", ORG, timeout=3.0)
    assert out == {"vr1": "r1"}
    assert len(seen_user_timeouts) == 1 and seen_user_timeouts[0] is not None and 0 < seen_user_timeouts[0] <= 3.0

    # filter_accessible_virtual_record_ids validates deadline before returning {} for a missing user.
    from app.services.graph_db.common import transaction_timeout as tt_mod

    now = [100.0]

    async def missing_user_after_expiry(
        user_id: str, *, raise_on_error: bool = False, org_id: str | None = None, timeout: float | None = None,
    ) -> dict[str, str] | None:
        now[0] += 4.0  # Exceeds the 3.0s deadline before returning None.
        return None

    async def missing_user_before_expiry(
        user_id: str, *, raise_on_error: bool = False, org_id: str | None = None, timeout: float | None = None,
    ) -> dict[str, str] | None:
        now[0] += 0.5
        return None

    with patch.object(tt_mod, "_monotonic", side_effect=lambda: now[0]):
        provider.get_user_by_user_id = missing_user_before_expiry  # type: ignore[method-assign]
        assert await provider.filter_accessible_virtual_record_ids(["vr1"], "u1", ORG, timeout=3.0) == {}
        provider.get_user_by_user_id = missing_user_after_expiry  # type: ignore[method-assign]
        with pytest.raises(PermissionVerificationUnavailableError) as expired_exc:
            await provider.filter_accessible_virtual_record_ids(["vr1"], "u1", ORG, timeout=3.0)
        assert isinstance(expired_exc.value.__cause__, TimeoutError)


def test_kg_read_profile_caps_statement_timeout_without_raising_shorter_unit_limit() -> None:
    from app.services.graph_db.postgres.kg import read as kg_read

    assert "pg_settings" in kg_read.PROFILE
    assert "LEAST(" in kg_read.PROFILE
    assert "2000" in kg_read.PROFILE
    assert "set_config('statement_timeout', '2s', true)" not in kg_read.PROFILE


async def test_check_access_does_not_leave_unawaited_coroutine_when_positive_budget_expires() -> None:
    from app.exceptions.graph_db_exceptions import (
        PermissionVerificationUnavailableError,
    )
    from app.services.graph_db.common import transaction_timeout as tt_mod

    provider = Neo4jProvider.__new__(Neo4jProvider)
    provider.logger = MagicMock()
    called = False

    def fake_rows(
        user_key: str,
        org_id: str,
        node_ids: list[str],
        virtual_record_ids: list[str],
        *,
        access: dict[str, Any] | None = None,
        transaction: str | None = None,
        timeout: float | None = None,
    ) -> Any:  # noqa: ANN401
        nonlocal called
        called = True

        async def _inner() -> list[dict[str, Any]]:
            return []

        return _inner()

    provider._kh_v3_accessible_rows = fake_rows  # type: ignore[method-assign]
    ticks = iter([100.0, 105.0])
    with patch.object(tt_mod, "_monotonic", side_effect=lambda: next(ticks)):
        with pytest.raises(PermissionVerificationUnavailableError) as exc_info:
            await provider.check_access("user-key", ORG, node_ids=["n1"], timeout=2.0)

    assert called is False
    assert isinstance(exc_info.value.__cause__, TimeoutError)


async def test_check_access_in_explicit_transaction_does_not_reject_successful_row_read_after_caller_timer() -> None:
    from app.services.graph_db.common import transaction_timeout as tt_mod

    provider = Neo4jProvider.__new__(Neo4jProvider)
    provider.logger = MagicMock()
    now = [100.0]

    async def slow_txn_rows(
        user_key: str,
        org_id: str,
        node_ids: list[str],
        virtual_record_ids: list[str],
        *,
        access: dict[str, Any] | None = None,
        transaction: str | None = None,
        timeout: float | None = None,
    ) -> list[dict[str, Any]]:
        now[0] += 5.0  # Exceeds caller's 2.0s timer, but transaction completed cleanly.
        return [{"id": "n1", "vrid": None, "connectorId": "app", "indexingStatus": "COMPLETED", "isInternal": False}]

    provider._kh_v3_accessible_rows = slow_txn_rows  # type: ignore[method-assign]
    with patch.object(tt_mod, "_monotonic", side_effect=lambda: now[0]):
        result = await provider.check_access(
            "user-key", ORG, node_ids=["n1"], transaction="txn-1", timeout=2.0,
        )
    assert result.node_ids == frozenset({"n1"})


async def test_run_with_read_timeout_detaches_standalone_and_keeps_caller_transaction_attached() -> None:
    from app.services.graph_db.common.transaction_timeout import run_with_read_timeout
    from app.utils import request_deadline as deadline_mod

    started = asyncio.Event()
    cancelled = asyncio.Event()
    allow_cleanup = asyncio.Event()

    async def slow_cleanup_read() -> str:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            await allow_cleanup.wait()
            raise
        return "done"

    real_wait = asyncio.wait

    async def expire_after_start(
        fs: set[asyncio.Task[object]],
        *,
        timeout: float | None = None,
        return_when: str = asyncio.ALL_COMPLETED,
    ) -> tuple[set[asyncio.Task[object]], set[asyncio.Task[object]]]:
        waiter = asyncio.create_task(started.wait())
        try:
            done, _ = await real_wait({*fs, waiter}, return_when=asyncio.FIRST_COMPLETED)
            if waiter in done and not any(t in done for t in fs):
                return set(), set(fs)
            return {t for t in fs if t in done}, {t for t in fs if t not in done}
        finally:
            if not waiter.done():
                waiter.cancel()

    # Standalone read (detach=True): returns TimeoutError without awaiting slow cleanup.
    try:
        with patch.object(deadline_mod.asyncio, "wait", side_effect=expire_after_start):
            with pytest.raises(TimeoutError):
                await settle(run_with_read_timeout(slow_cleanup_read(), 2.0, grace=0.5, detach=True))
        await settle(cancelled.wait())
        assert deadline_mod._DETACHED_TIMED_OUT_TASKS
    finally:
        allow_cleanup.set()
        if deadline_mod._DETACHED_TIMED_OUT_TASKS:
            await settle(asyncio.gather(*list(deadline_mod._DETACHED_TIMED_OUT_TASKS), return_exceptions=True))

    # Caller-owned transaction (detach=False): uses asyncio.wait_for and awaits cleanup before raising.
    started.clear()
    cancelled.clear()
    allow_cleanup.clear()
    txn_task = asyncio.create_task(run_with_read_timeout(slow_cleanup_read(), 0.01, grace=0.0, detach=False))
    await settle(cancelled.wait())
    assert not txn_task.done()
    allow_cleanup.set()
    with pytest.raises(TimeoutError):
        await settle(txn_task)


async def test_memo_timeout_isolated_lets_longer_waiter_proceed_after_shorter_owner_cutoff() -> None:
    from app.utils import request_deadline as deadline_mod
    from app.utils import turn_memo

    owner_started = asyncio.Event()
    waiter_attached = asyncio.Event()
    owner_release = asyncio.Event()
    calls = 0
    long_waiter: asyncio.Task[str] | None = None
    orig_shield = turn_memo._shield
    real_wait = asyncio.wait

    def _spy_shield(fut: Any) -> Any:  # noqa: ANN401
        if long_waiter is not None and asyncio.current_task() is long_waiter:
            waiter_attached.set()
        return orig_shield(fut)

    async def _expire_owner_after_waiter_joins(
        fs: set[asyncio.Task[Any]],
        *,
        timeout: float | None = None,
        return_when: str = asyncio.FIRST_COMPLETED,
    ) -> tuple[set[asyncio.Task[Any]], set[asyncio.Task[Any]]]:
        if timeout is not None and timeout <= 2.0:
            await waiter_attached.wait()
            return set(), set(fs)
        return await real_wait(fs, timeout=timeout, return_when=return_when)

    async def compute(timeout: float | None = None) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            owner_started.set()
            await owner_release.wait()
            return "stale-owner"
        return "fresh-long"

    lookups = turn_memo.begin_turn()
    try:
        with (
            patch.object(turn_memo, "_shield", side_effect=_spy_shield),
            patch.object(asyncio, "wait", side_effect=_expire_owner_after_waiter_joins),
        ):
            short_owner = asyncio.create_task(
                turn_memo.memo_timeout_isolated(("ns", "stall-k"), 2.0, compute),
            )
            await settle(owner_started.wait())
            long_waiter = asyncio.create_task(
                turn_memo.memo_timeout_isolated(("ns", "stall-k"), 10.0, compute),
            )
            await settle(waiter_attached.wait())
            assert await settle(long_waiter) == "fresh-long"
            with pytest.raises(TimeoutError):
                await settle(short_owner)
            assert calls == 2
    finally:
        owner_release.set()
        waiter_attached.set()
        await turn_memo.end_turn(lookups)
        if deadline_mod._DETACHED_TIMED_OUT_TASKS:
            await settle(asyncio.gather(*list(deadline_mod._DETACHED_TIMED_OUT_TASKS), return_exceptions=True))


async def test_get_selection_nodes_forwards_timeout_across_providers() -> None:
    from app.core.org_context import for_org
    from app.services.graph_db.postgres.permissions import PermissionsMixin

    # Neo4j forwards remaining timeout to _kh_query (and None when untimed).
    neo4j = Neo4jProvider.__new__(Neo4jProvider)
    neo4j.logger = MagicMock()
    neo4j_timeouts: list[float | None] = []

    async def fake_kh_query(_query: str, parameters: dict | None = None, txn_id: str | None = None, *, timeout: float | None = None) -> list[dict]:
        neo4j_timeouts.append(timeout)
        return []

    neo4j._kh_query = fake_kh_query  # type: ignore[method-assign]
    await neo4j.get_selection_nodes(ORG, group_ids=["g1"], record_ids=["r1"], exact_record_ids=[], limit=10, timeout=3.0)
    await neo4j.get_selection_nodes(ORG, group_ids=["g1"], record_ids=[], exact_record_ids=[], limit=10)
    assert len(neo4j_timeouts) == 3
    assert neo4j_timeouts[0] is not None and 0 < neo4j_timeouts[0] <= 3.0
    assert neo4j_timeouts[1] is not None and 0 < neo4j_timeouts[1] <= neo4j_timeouts[0]
    assert neo4j_timeouts[2] is None

    # Arango forwards _kh_check_limits to execute_aql (and omits them when untimed).
    arango = ArangoHTTPProvider.__new__(ArangoHTTPProvider)
    arango.logger = MagicMock()
    arango.http_client = MagicMock()
    arango_calls: list[dict[str, Any]] = []

    async def fake_execute_aql(_query: str, bind_vars: dict | None = None, **kwargs: Any) -> list[dict]:  # noqa: ANN401
        arango_calls.append(kwargs)
        return [{"rows": [], "truncated": False}]

    arango.http_client.execute_aql = AsyncMock(side_effect=fake_execute_aql)
    await arango.get_selection_nodes(ORG, group_ids=["g1"], record_ids=["r1"], exact_record_ids=[], limit=10, timeout=2.5)
    await arango.get_selection_nodes(ORG, group_ids=["g1"], record_ids=[], exact_record_ids=[], limit=10)
    assert len(arango_calls) == 3
    assert 0 < arango_calls[0]["max_runtime"] <= 2.5
    assert 0 < arango_calls[1]["max_runtime"] <= arango_calls[0]["max_runtime"]
    assert "max_runtime" not in arango_calls[2] and "client_timeout" not in arango_calls[2]

    # Postgres forwards timeout_ms to _q (and None when untimed).
    class _PgSelection(PermissionsMixin):
        def __init__(self) -> None:
            self.seen_ms: list[int | None] = []

        async def _q(self, fn: Any, txn: str | None, *, isolation: str | None = None, timeout_ms: int | None = None) -> dict:  # noqa: ANN401
            self.seen_ms.append(timeout_ms)
            return {"groups": [], "records": []}

    pg = _PgSelection()
    with for_org(ORG, job="test"):
        await pg.get_selection_nodes(ORG, group_ids=["g1"], record_ids=[], exact_record_ids=[], limit=10, timeout=1.5)
        await pg.get_selection_nodes(ORG, group_ids=["g1"], record_ids=[], exact_record_ids=[], limit=10)
    assert len(pg.seen_ms) == 2
    assert pg.seen_ms[0] is not None and 0 < pg.seen_ms[0] <= 1500
    assert pg.seen_ms[1] is None


async def test_memo_timeout_isolated_computes_remaining_timeout_when_attempt_starts() -> None:
    from app.utils import turn_memo

    now = [100.0]
    seen_limits: list[float | None] = []

    async def compute(timeout: float | None = None) -> str:
        seen_limits.append(timeout)
        return "ok"

    with patch.object(turn_memo, "_monotonic", side_effect=lambda: now[0]):
        lookups = turn_memo.begin_turn()
        try:
            # Delay between spawning _run and executing it: remaining time is computed when _run starts.
            orig_spawn = turn_memo.spawn_in_request

            def advance_before_run(coro: Any) -> asyncio.Task[Any]:  # noqa: ANN401
                async def delayed() -> Any:  # noqa: ANN401
                    now[0] += 0.4
                    return await coro
                return orig_spawn(delayed())

            with patch.object(turn_memo, "spawn_in_request", side_effect=advance_before_run):
                assert await turn_memo.memo_timeout_isolated(("ns", "k1"), 2.0, compute) == "ok"
            assert seen_limits == [pytest.approx(1.6)]

            # If time expires before _run begins, raise without calling compute.
            seen_limits.clear()

            def expire_before_run(coro: Any) -> asyncio.Task[Any]:  # noqa: ANN401
                async def delayed() -> Any:  # noqa: ANN401
                    now[0] += 3.0
                    return await coro
                return orig_spawn(delayed())

            with patch.object(turn_memo, "spawn_in_request", side_effect=expire_before_run):
                with pytest.raises(TimeoutError):
                    await turn_memo.memo_timeout_isolated(("ns", "k2"), 2.0, compute)
            assert seen_limits == []
        finally:
            await turn_memo.end_turn(lookups)


async def test_arango_user_lookups_forward_remaining_timeout_and_preserve_none() -> None:
    arango = ArangoHTTPProvider.__new__(ArangoHTTPProvider)
    arango.logger = MagicMock()
    arango.http_client = MagicMock()
    arango.http_client.execute_aql = AsyncMock(return_value=[])
    seen_timeouts: list[float | None] = []

    async def fake_user(
        user_id: str, *, raise_on_error: bool = False, org_id: str | None = None, timeout: float | None = None,
    ) -> dict[str, Any]:
        seen_timeouts.append(timeout)
        return {"_key": "u-key-1"}

    arango.get_user_by_user_id = fake_user  # type: ignore[method-assign]
    arango.get_gated_apps = AsyncMock(return_value=[{"_key": "app-1"}])
    arango.get_knowledge_hub_access_context_v2 = AsyncMock(return_value={"gated_app_ids": ["app-1"]})

    assert await arango._get_user_app_ids("u1", org_id=ORG, timeout=2.5) == ["app-1"]
    assert await arango._get_user_app_ids("u1", org_id=ORG) == ["app-1"]
    await arango.get_accessible_containers("u1", ORG, timeout=3.0)
    await arango.get_accessible_containers("u1", ORG)

    assert len(seen_timeouts) == 4
    assert seen_timeouts[0] is not None and 0.0 < seen_timeouts[0] <= 2.5
    assert seen_timeouts[1] is None
    assert seen_timeouts[2] is not None and 0.0 < seen_timeouts[2] <= 3.0
    assert seen_timeouts[3] is None
