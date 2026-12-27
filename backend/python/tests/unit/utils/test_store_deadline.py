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


async def test_a_postgres_unit_keeps_its_own_integer_limit_when_the_deadline_is_later() -> None:
    db = KernelDB.__new__(KernelDB)
    db.cfg = MagicMock(role="r", timeout_class="c")
    seen: list[Any] = []

    @contextlib.asynccontextmanager
    async def opened(_pool: Any, **kw: Any) -> Any:  # noqa: ANN401
        seen.append(kw["timeout_ms"])
        yield MagicMock()

    with patch.object(db, "_pool_here", AsyncMock(return_value=object())), patch.object(db, "_open", opened), \
            org_context.for_org("org-1", job="t"):
        async with db.uow(timeout_ms=1_001):
            pass
        with store_deadline(time.monotonic() + 7):
            async with db.uow(timeout_ms=1_001):
                pass
    assert seen == [1_001, 1_001]


class _Con:
    def __init__(self) -> None:
        self.sent: list[tuple[str, tuple[object, ...]]] = []

    async def execute(self, sql: str, *args: object) -> str:
        self.sent.append((sql, args))
        return "OK"

    async def fetch(self, sql: str, *args: object) -> list:
        self.sent.append((sql, args))
        return []

    def is_in_transaction(self) -> bool:
        return True


def _limits(con: _Con) -> list[int]:
    return [int(args[0]) for sql, args in con.sent if "kernel.deadline" in sql]


async def test_a_postgres_statement_after_a_slow_one_gets_the_time_left() -> None:
    from app.core.db import DbConfig
    from app.core.db.uow import Tx

    con = _Con()
    tx = Tx(con, KernelDB(DbConfig(service="query", dsn="postgresql://x@h/db")), klass="read", idempotent=True, request_id="r")  # type: ignore[arg-type]
    tx.statement_limit_ms = 5_000                       # what the unit began with
    now = [100.0]
    with patch("app.utils.store_deadline.time.monotonic", lambda: now[0]), store_deadline(105.0):
        await tx.fetch("SELECT 1")                      # quick: the unit's limit still holds, no extra round trip
        now[0] = 104.0                                  # the first statement took four of the five seconds
        await tx.fetch("SELECT 2")
        await tx.fetch("SELECT 3")
        assert _limits(con) == [1_000]
        async with tx.savepoint("s", discard=True):     # a read-write unit: the block's rollback is sent at once
            await tx.fetch("SELECT 4")
        now[0] = 104.5
        await tx.fetch("SELECT 5")                      # the rollback may have undone a limit set in the block: set again
    assert _limits(con) == [1_000, 500]
    assert [sql for sql, _ in con.sent if sql.startswith("SELECT ")] == [f"SELECT {n}" for n in range(1, 6)]


@pytest.mark.parametrize("read_only", [True, False])
async def test_an_undone_block_leaves_the_units_own_limit_under_a_deadline_further_away(read_only: bool) -> None:
    from app.core.db import DbConfig
    from app.core.db.uow import Tx

    con = _Con()
    tx = Tx(con, KernelDB(DbConfig(service="query", dsn="postgresql://x@h/db")), klass="read", idempotent=True, request_id="r")  # type: ignore[arg-type]
    tx.statement_limit_ms, tx.read_only = 5_000, read_only
    now = [100.0]
    with patch("app.utils.store_deadline.time.monotonic", lambda: now[0]), store_deadline(700.0):
        async with tx.savepoint("s", discard=True):
            await tx.fetch("SELECT 1")
        await tx.fetch("SELECT 2")
        with pytest.raises(ValueError):
            async with tx.savepoint("s"):
                raise ValueError
        await tx.fetch("SELECT 3")
        assert (_limits(con), tx.statement_limit_ms) == ([], 5_000)      # 600 s are left: nothing to lower, no extra round trip
        now[0] = 698.0
        async with tx.savepoint("s", discard=True):
            await tx.fetch("SELECT 4")                                   # lowered inside the block, so its rollback takes that back
        assert tx.statement_limit_ms == 5_000
        await tx.fetch("SELECT 5")
    assert _limits(con) == [2_000, 2_000]


@pytest.mark.parametrize("read_only", [True, False])
async def test_a_limit_a_deadline_set_in_a_released_block_stays_in_force(read_only: bool) -> None:
    """Nothing undoes it on the server, so the unit must not go back to the limit it had when the block began."""
    from app.core.db import DbConfig
    from app.core.db.uow import Tx

    con = _Con()
    tx = Tx(con, KernelDB(DbConfig(service="query", dsn="postgresql://x@h/db")), klass="read", idempotent=True, request_id="r")  # type: ignore[arg-type]
    tx.statement_limit_ms, tx.read_only = 5_000, read_only
    with patch("app.utils.store_deadline.time.monotonic", lambda: 100.0), store_deadline(101.0):
        async with tx.savepoint("s"):
            await tx.fetch("SELECT 1")
        assert tx.statement_limit_ms == 1_000
        await tx.fetch("SELECT 2")
    assert _limits(con) == [1_000]


@pytest.mark.parametrize(("sql", "args", "known"), [
    ("SELECT set_config('statement_timeout', '10s', true)", (), False),
    ("SELECT set_config('statement_timeout', '1s', true) WHERE false", (), False),
    ("SELECT 1 -- set_config('statement_timeout', '1s', true)", (), False),
    ("SET LOCAL statement_timeout = 9000", (), False),
    ("RESET ALL", (), False),
    ("SELECT set_config($1, $2, true)", ("Statement_Timeout", "9s"), False),
    ("SELECT set_config('statement' || $1, '9s', true)", ("_timeout",), False),
    ("SELECT set_config(k, v, true) FROM unnest($1::text[], $2::text[]) x(k, v)", (["jit"], ["off"]), False),
    ("SELECT pg_catalog.set_config ( /* name */ $1, $2, true)", ("statement_timeout", "9s"), False),
    ("SELECT set_config($1, $2, true)", ("enable_sort", "off"), True),
    ("SELECT 'set_config($99, $0, true)' -- set_config($1, $2, true)", (), True),
    ("SELECT $1, $2, $3 /* set_config($4, $5, true) */", (1, None, b"statement_timeout"), True),
    ("SELECT set_config('jit', 'off', true), set_config('enable_sort', $1, true)", ("off",), True),
    ("SELECT 1", (), True),
])
async def test_a_unit_forgets_its_limit_after_a_statement_that_may_have_set_it(sql: str, args: tuple, known: bool) -> None:
    """An unknown limit costs a deadline one round trip, a wrong one would let a statement run past it. Other settings cost none."""
    from app.core.db import DbConfig
    from app.core.db.uow import Tx

    con = _Con()
    tx = Tx(con, KernelDB(DbConfig(service="query", dsn="postgresql://x@h/db")), klass="read", idempotent=True, request_id="r")  # type: ignore[arg-type]
    tx.statement_limit_ms = 5_000
    with patch("app.utils.store_deadline.time.monotonic", lambda: 100.0), store_deadline(110.0):      # further away than the unit's limit
        await tx.execute(sql, *args)
        assert tx.statement_limit_ms == (5_000 if known else None)
        await tx.execute("SELECT 2")
        await tx.execute("SELECT 3")
    assert _limits(con) == ([] if known else [10_000])


async def test_a_postgres_statement_outside_a_deadline_sends_nothing_more() -> None:
    from app.core.db import DbConfig
    from app.core.db.uow import Tx

    con = _Con()
    tx = Tx(con, KernelDB(DbConfig(service="query", dsn="postgresql://x@h/db")), klass="read", idempotent=True, request_id="r")  # type: ignore[arg-type]
    await tx.fetch("SELECT 1")
    assert con.sent == [("SELECT 1", ())]
