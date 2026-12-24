"""Inside ``store_deadline`` every graph store statement carries the time left as its server-side limit (Neo4j
``Query(timeout=)``, ArangoDB ``maxRuntime``, a PostgreSQL unit's ``timeout_ms``), or its own limit when that is shorter;
outside one nothing changes."""
from __future__ import annotations

import contextlib
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core import org_context
from app.core.db.uow import KernelDB
from app.services.graph_db.arango.arango_http_client import ArangoHTTPClient
from app.services.graph_db.neo4j.neo4j_client import Neo4jClient
from app.utils.store_deadline import store_deadline, store_timeout


def test_outside_a_deadline_a_statement_keeps_its_own_limit() -> None:
    assert store_timeout(None) is None
    assert store_timeout(3.0) == 3.0


def test_inside_one_the_shorter_of_its_own_limit_and_the_time_left_applies() -> None:
    with store_deadline(time.monotonic() + 10):
        assert 9 < store_timeout(None) <= 10
        assert store_timeout(2.0) == 2.0
        with store_deadline(time.monotonic() + 100):  # a later deadline inside an earlier one keeps the earlier
            assert store_timeout(None) <= 10
    assert store_timeout(None) is None


def test_a_passed_deadline_still_sets_a_limit_so_the_store_refuses_the_statement() -> None:
    with store_deadline(time.monotonic() - 5):
        assert store_timeout(None) == pytest.approx(0.001)


class _Response:
    status = 201

    async def json(self) -> dict:
        return {"result": [], "hasMore": False}

    async def text(self) -> str:
        return ""

    async def __aenter__(self) -> "_Response":
        return self

    async def __aexit__(self, *_: object) -> None:
        return None


async def test_arango_sends_the_time_left_as_max_runtime() -> None:
    client = ArangoHTTPClient(base_url="http://localhost:8529", username="root", password="x", database="db", logger=MagicMock())
    session = MagicMock()
    session.post.return_value = _Response()
    with patch.object(client, "_get_session", AsyncMock(return_value=session)):
        await client.execute_aql("RETURN 1")
        assert "options" not in session.post.call_args.kwargs["json"]
        with store_deadline(time.monotonic() + 7):
            await client.execute_aql("RETURN 1")
            assert 6 < session.post.call_args.kwargs["json"]["options"]["maxRuntime"] <= 7
            await client.execute_aql("RETURN 1", max_runtime=2.0)
            assert session.post.call_args.kwargs["json"]["options"]["maxRuntime"] == 2.0


async def test_neo4j_sends_the_time_left_as_the_statement_timeout() -> None:
    client = Neo4jClient(uri="bolt://localhost:7687", username="neo4j", password="pw", database="neo4j", logger=MagicMock())
    statements: list[Any] = []

    async def run_and_read(_runner: Any, statement: Any, *_: Any, **__: Any) -> list:  # noqa: ANN401
        statements.append(statement)
        return []

    driver = MagicMock()

    class _Async:
        def __init__(self, inner: Any) -> None:  # noqa: ANN401
            self.inner = inner

        async def __aenter__(self) -> Any:  # noqa: ANN401
            return self.inner

        async def __aexit__(self, *_: object) -> None:
            return None

    driver.session.return_value = _Async(MagicMock())
    with patch.object(client, "_live_driver", AsyncMock(return_value=driver)), \
            patch.object(client, "_run_and_read", side_effect=run_and_read):
        await client.execute_query("RETURN 1")
        with store_deadline(time.monotonic() + 7):
            await client.execute_query("RETURN 1")
            await client.execute_query("RETURN 1", timeout=2.0)
    assert statements[0] == "RETURN 1"
    assert 6 < statements[1].timeout <= 7 and statements[2].timeout == 2.0


async def test_a_postgres_unit_takes_the_time_left_as_its_limit() -> None:
    db = KernelDB.__new__(KernelDB)
    db.cfg = MagicMock(role="r", timeout_class="c")
    seen: list[Any] = []

    @contextlib.asynccontextmanager
    async def opened(_pool: Any, **kw: Any) -> Any:  # noqa: ANN401
        seen.append(kw["timeout_ms"])
        yield MagicMock()

    with patch.object(db, "_pool_here", AsyncMock(return_value=object())), patch.object(db, "_open", opened), \
            org_context.for_org("org-1", job="t"):
        async with db.uow():
            pass
        with store_deadline(time.monotonic() + 7):
            async with db.uow():
                pass
            async with db.uow(timeout_ms=2_000):
                pass
    assert seen[0] is None and 6_000 < seen[1] <= 7_000 and seen[2] == 2_000
