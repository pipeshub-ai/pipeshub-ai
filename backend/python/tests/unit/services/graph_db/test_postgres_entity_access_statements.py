"""The module-level statements of the PostgreSQL entity access reads (``get_record_ids_matching``): built once from
constants, so the string-building lint cannot see into them and these pins hold them instead. Each starts with its tag, holds no unfilled placeholder or brace, uses exactly the
parameters its call binds (read from the call itself), and binds every org-partitioned table to the org."""
from __future__ import annotations

import re
from typing import Any

import pytest

from app.core import org_context
from app.services.graph_db.postgres import entity_access as ea

STATEMENTS = {
    "get_record_ids_matching": ea._RECORD_IDS_MATCHING_SQL,
}


class _Tx:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple]] = []

    async def fetch(self, sql: str, *args: Any) -> list:  # noqa: ANN401
        self.calls.append((sql, args))
        return []


class _Provider(ea.EntityAccessMixin):
    def __init__(self) -> None:
        self.tx = _Tx()

    async def _q(self, fn: Any, _transaction: Any) -> Any:  # noqa: ANN401
        return await fn(self.tx)


async def _bound_calls() -> dict[str, tuple[str, tuple]]:
    provider = _Provider()
    with org_context.for_org("o1", job="test"):
        await provider.get_record_ids_matching(
            ["r1"], "o1", people=[{"roles": ["author"], "ids": ["u1"]}],
        )
    (first,) = provider.tx.calls
    return {"get_record_ids_matching": first}


@pytest.mark.parametrize("name", sorted(STATEMENTS))
def test_statement_is_tagged_and_fully_formatted(name: str) -> None:
    sql = STATEMENTS[name]
    assert sql.startswith(f"/* pipeshub:graph.{name} */ SELECT ")
    assert "{" not in sql and "}" not in sql
    assert not re.search(r"<(plain|people)>", sql)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(STATEMENTS))
async def test_statement_uses_exactly_the_parameters_its_call_binds(name: str) -> None:
    sql, args = (await _bound_calls())[name]
    assert sql is STATEMENTS[name]
    used = {int(n) for n in re.findall(r"\$(\d+)", sql)}
    assert used == set(range(1, len(args) + 1))
    assert args[0] == "o1"


@pytest.mark.parametrize("name", sorted(STATEMENTS))
def test_every_partitioned_table_is_bound_to_the_org(name: str) -> None:
    pytest.importorskip("sqlglot")
    from tests.unit.services.graph_db.test_postgres_org_predicates import unbound_tables

    assert unbound_tables(STATEMENTS[name]) == []
