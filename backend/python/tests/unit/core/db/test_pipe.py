"""Statement-mode reads (app/core/db/pipe.py): placeholder conversion, the Record-like row, error mapping, and what makes a unit leave statement mode."""

import asyncpg
import pytest

from app.core.db.pipe import Row, _as_asyncpg, convert
from app.core.db.uow import _changes_settings


def test_convert_orders_repeats_and_escapes_percent() -> None:
    q, order = convert("SELECT x FROM t WHERE a = $1 AND b = ANY($3::text[]) AND c LIKE '50%' AND d = $1 AND e = $2")
    assert q == "SELECT x FROM t WHERE a = %s AND b = ANY(%s::text[]) AND c LIKE '50%%' AND d = %s AND e = %s"
    assert order == (1, 3, 1, 2)


def test_convert_leaves_dollar_quotes_alone() -> None:
    q, order = convert("SELECT $$a$$, $1")
    assert q == "SELECT $$a$$, %s" and order == (1,)


def test_row_reads_like_a_record() -> None:
    r = Row({"id": 0, "doc": 1}, ("n1", '{"a": 1}'))
    assert r["id"] == "n1" and r[1] == '{"a": 1}' and r[-1] == '{"a": 1}'
    assert r.get("doc") == '{"a": 1}' and r.get("missing", 7) == 7
    assert dict(r) == {"id": "n1", "doc": '{"a": 1}'}
    assert list(r) == ["n1", '{"a": 1}'] and tuple(r) == ("n1", '{"a": 1}') and len(r) == 2
    assert list(r.keys()) == ["id", "doc"] and list(r.items()) == [("id", "n1"), ("doc", '{"a": 1}')]
    assert "id" in r and "x" not in r
    assert r == ("n1", '{"a": 1}')
    with pytest.raises(KeyError):
        r["missing"]


class _Diag:
    message_primary = "canceling statement due to statement timeout"
    message_detail = None
    severity = "ERROR"


class _PgErr(Exception):
    sqlstate = "57014"
    diag = _Diag()


def test_server_errors_become_asyncpg_errors_of_the_same_state() -> None:
    e = _as_asyncpg(_PgErr("x"))
    assert isinstance(e, asyncpg.QueryCanceledError)
    assert e.sqlstate == "57014"


def test_an_error_without_state_is_a_lost_connection() -> None:
    assert isinstance(_as_asyncpg(Exception("server closed the connection")), OSError)


@pytest.mark.parametrize("sql", [
    "SELECT set_config('enable_sort', 'off', true)",
    "/* x */ SELECT s.a, SET_CONFIG ('jit', 'off', true) FROM s",
    "SET LOCAL enable_seqscan TO DEFAULT",
    "SET enable_seqscan = off",
    "RESET ALL",
])
def test_settings_changes_need_a_transaction(sql: str) -> None:
    assert _changes_settings(sql)


@pytest.mark.parametrize("sql", [
    "SELECT current_setting('plan_cache_mode')",
    "SELECT id FROM graph.nodes WHERE org_id = $1 OFFSET $2",
    "SELECT n.doc->>'settings' AS s FROM graph.nodes n",
])
def test_plain_reads_stay_in_statement_mode(sql: str) -> None:
    assert not _changes_settings(sql)
