"""``Tx._run`` judges a statement's text once per text: the kept answer is the one judging it again gives, and a refused text stays refused."""
from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.db import UowUsageError, uow
from app.core.db.uow import Tx

if TYPE_CHECKING:
    from collections.abc import Iterator

REBIND = "a statement may not change the unit's org, role or settings"
TXN = "transaction control statements are not allowed inside a unit; use tx.savepoint()"
PREPARE = "SQL-level PREPARE, EXECUTE and DEALLOCATE are not allowed inside a unit"
# (text, refusal, writes graph.nodes/edges, names the graph schema, writes when fetched, site, whether it may set the statement limit)
CASES = [
    ("/* pipeshub:kg.read */ SELECT 1 FROM graph.nodes WHERE org_id = $1", None, False, True, None, "kg.read", False),
    ("SELECT set_config('app.org_id', $1, true)", REBIND, False, False, None, "untagged", False),
    ("SELECT set_config('role', 'x', true)", REBIND, False, False, None, "untagged", False),
    ("DO $$BEGIN SET ROLE x; END$$", REBIND, False, False, None, "untagged", False),
    ("EXECUTE 'SET LOCAL ROLE x'", REBIND, False, False, None, "untagged", False),
    ("SELECT 1; COMMIT", TXN, False, False, None, "untagged", False),
    ("rollback", TXN, False, False, None, "untagged", False),
    ("SAVEPOINT s", TXN, False, False, None, "untagged", False),
    ("UPDATE t SET role = $1", None, False, False, True, "untagged", False),
    ("SELECT 'commit; set role x' AS s", REBIND, False, False, None, "untagged", False),     # a quoted SET ROLE is refused too (EXECUTE 'SET ROLE ..')
    ("SELECT 'commit' AS s /* COMMIT */", None, False, False, None, "untagged", False),
    ("/* pipeshub:p.w */ INSERT INTO graph.edges (a) VALUES ($1) RETURNING a", None, True, True, True, "p.w", False),
    ("/* pipeshub:p.l */ SELECT * FROM graph.nodes FOR UPDATE", None, False, True, None, "p.l", False),
    ("SELECT 'graph.nodes'", None, False, False, None, "untagged", False),
    ("PREPARE leak AS SELECT 'secret'", PREPARE, False, False, None, "untagged", False),     # the pooler's reset keeps named statements
    ("SELECT 1; execute leak", PREPARE, False, False, None, "untagged", False),
    ("/* pipeshub:p.d */ DEALLOCATE ALL", PREPARE, False, False, None, "p.d", False),
    ("PREPARE TRANSACTION 'x'", TXN, False, False, None, "untagged", False),
    ("SELECT 'prepare' AS s", None, False, False, None, "untagged", False),
    ("/* pipeshub:p.t */ SELECT set_config('statement_timeout', '10s', true)", None, False, False, None, "p.t", True),
    ("SELECT set_config('jit', 'off', true), set_config('statement_timeout', $1, true)", None, False, False, None, "untagged", True),
    ("SET LOCAL statement_timeout = 9000", None, False, False, None, "untagged", True),
    ("SELECT set_config($1, $2, true)", REBIND, False, False, None, "untagged", False),
    ("/* pipeshub:kg.seek_on */ SELECT set_config('enable_sort', 'off', true)", None, False, False, None, "kg.seek_on", False),
    ("SET LOCAL enable_sort TO DEFAULT", None, False, False, None, "untagged", False),
    ("SELECT pg_advisory_xact_lock($1)", None, False, False, None, "untagged", False),
    ("SELECT 'savepoint', offset_ FROM graph.nodes /* advisory */ WHERE setting = $1", None, False, True, None, "untagged", False),
]
# what may leave something in the transaction, so no other unit goes on in it (app.core.db.lane)
LEAVES = {"SELECT set_config('app.org_id', $1, true)", "SELECT set_config('role', 'x', true)", "SAVEPOINT s", "SET LOCAL enable_sort TO DEFAULT",
          "/* pipeshub:kg.seek_on */ SELECT set_config('enable_sort', 'off', true)", "SELECT pg_advisory_xact_lock($1)",
          "/* pipeshub:p.t */ SELECT set_config('statement_timeout', '10s', true)", "SET LOCAL statement_timeout = 9000", "SELECT set_config($1, $2, true)",
          "SELECT set_config('jit', 'off', true), set_config('statement_timeout', $1, true)"}


@pytest.fixture(autouse=True)
def _empty_text_memo() -> Iterator[None]:
    """Each test starts with an empty memo, so a count of its hits does not depend on what an earlier test or run left in it."""
    uow._text_memo.cache_clear()
    yield
    uow._text_memo.cache_clear()


@pytest.mark.parametrize(("sql", "refusal", "graph_dml", "on_graph", "writes", "site", "may_set_limit"), CASES)
def test_the_kept_answer_is_the_judged_one(sql: str, refusal: str | None, graph_dml: bool, on_graph: bool, writes: bool | None, site: str,
                                              may_set_limit: bool) -> None:
    want = uow._Text(refusal, graph_dml, on_graph, writes, site, sql in LEAVES, may_set_limit)
    assert uow._judge(sql) == want
    assert uow._text(sql) == want
    assert uow._text(sql) == want      # from the memo
    assert (uow._on_graph(sql), uow._writes("fetch", sql), uow._site(sql)) == (on_graph, writes, site)


@pytest.mark.parametrize("sql", [c[0] for c in CASES if c[1]])
async def test_a_refused_text_is_refused_every_time_before_it_reaches_the_server(sql: str) -> None:
    con = MagicMock()
    con.execute = AsyncMock()
    tx = Tx(con, MagicMock(), klass="query", idempotent=False, request_id="r")
    for _ in range(3):
        with pytest.raises(UowUsageError):
            await tx.execute(sql)
        with pytest.raises(UowUsageError):
            Tx._check_usage(sql)
    con.execute.assert_not_awaited()


def test_the_memo_is_bounded_and_skips_long_texts() -> None:
    assert uow._text_memo.cache_info().maxsize == uow.TEXT_MEMO_MAX
    long = "SELECT 1 /*" + "x" * uow.TEXT_MEMO_CHARS + "*/; COMMIT"
    before = uow._text_memo.cache_info().currsize
    assert uow._text(long).refusal == TXN
    assert uow._text_memo.cache_info().currsize == before


def test_a_text_is_judged_once() -> None:
    sql = "/* pipeshub:memo.once */ SELECT 42 FROM graph.nodes"
    hits = uow._text_memo.cache_info().hits
    for _ in range(5):
        uow._text(sql)
    assert uow._text_memo.cache_info().hits - hits == 4
