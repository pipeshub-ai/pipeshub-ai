"""The module-level statements of the PostgreSQL entity access reads (``get_record_ids_matching``, ``get_entity_candidate_records``): built once from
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
    "get_entity_candidate_records": ea._CANDIDATES_SQL,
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
        await provider.get_entity_candidate_records([{"id": "t1", "type": "topic", "connectorIds": ["c1"]}], "o1")
    first, second = provider.tx.calls
    return {"get_record_ids_matching": first, "get_entity_candidate_records": second}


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


def test_the_listed_statement_swaps_the_indexing_gate_once_and_is_tagged() -> None:
    """The listed read is the indexed read with its gate replaced, never the indexed read left in by a text that no longer
    matches."""
    listed = ea._PERSON_ANY_ORDER_LISTED_SQL
    assert listed != ea._PERSON_ANY_ORDER_SQL
    assert ea._INDEXED_RECORD not in listed and listed.count(ea._LISTED_RECORD) == 1
    assert listed.startswith("/* pipeshub:graph.get_entity_candidate_records_person_any_listed */")


def test_a_statement_without_the_indexing_gate_is_refused_at_build_time() -> None:
    with pytest.raises(AssertionError):
        ea._listed_variant("/* pipeshub:graph.get_entity_candidate_records_person_any */ SELECT 1", "person_any")
    twice = f"/* pipeshub:graph.get_entity_candidate_records_person_any */ {ea._INDEXED_RECORD} {ea._INDEXED_RECORD}"
    with pytest.raises(AssertionError):
        ea._listed_variant(twice, "person_any")


@pytest.mark.asyncio
@pytest.mark.parametrize(("limit", "per_statement"), [(None, 1), (40, 25), (4000, 2)])
async def test_entities_of_one_type_share_a_statement_and_keep_their_own_rows(limit, per_statement) -> None:
    """One statement per type and per as many entities as keep its rows within one entity's capped scan (at most ``_SCAN_BATCH``): a capped scan
    (``limit`` None) reads one entity per statement, the first ``limit`` in any order share one. Each row goes to the entity its ``n`` names, an entity
    with none stays empty."""
    class Tx(_Tx):
        async def fetch(self, sql: str, *args: Any) -> list:  # noqa: ANN401
            self.calls.append((sql, args))
            return [{"n": n, "id": f"rec-of-{i}" if i != "t1" else None, "doc": "{}", "scanned": 1} for n, i in enumerate(args[9], 1)]

    provider = _Provider()
    provider.tx = Tx()
    topics = [f"t{i}" for i in range(ea._SCAN_BATCH + 2)]
    refs = [{"id": t, "type": "topic", "connectorIds": ["c1"]} for t in topics] + [{"id": "l1", "type": "language", "connectorIds": ["c2"]}]
    with org_context.for_org("o1", job="test"):
        if limit is None:
            found = await provider.get_entity_candidate_records(refs, "o1")
        else:
            await provider._scan(provider.tx, "o1", "o1", "topic", refs[:-1], None, None, 0, limit, any_order=True)
            found = None

    sizes = [len(args[9]) for _, args in provider.tx.calls]
    assert sizes == [per_statement] * (len(topics) // per_statement) + ([len(topics) % per_statement] if len(topics) % per_statement else []) + (
        [1] if limit is None else [])
    if found is None:
        return
    assert {key: [row["_key"] for row in rows] for key, rows in found.items()} == {
        **{("topic", t): [f"rec-of-{t}"] if t != "t1" else [] for t in topics}, ("language", "l1"): ["rec-of-l1"],
    }
