"""The module-level statements of the PostgreSQL entity access reads (``get_record_ids_matching``, ``get_entity_candidate_records``,
``get_recent_record_keys``): built once from constants, so the string-building lint cannot see into them and these pins hold them instead. Each starts with its tag, holds no unfilled placeholder or brace, uses exactly the
parameters its call binds (read from the call itself), and binds every org-partitioned table to the org."""
from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from typing import Any

import pytest

from app.core import org_context
from app.services.graph_db.postgres import entity_access as ea

STATEMENTS = {
    "get_record_ids_matching": ea._RECORD_IDS_MATCHING_SQL,
    "get_entity_candidate_records": ea._CANDIDATES_SQL,
    "recent_record_keys": ea._RECENT_SQL,
    "recent_record_keys_read": ea._RECENT_READ_SQL,
    "recent_record_keys_named": ea._RECENT_NAMED_SQL,
    "recent_record_keys_members": ea._RECENT_MEMBERS_SQL,
}


class _Tx:
    def __init__(self, *, filled: bool = True) -> None:
        self.calls: list[tuple[str, tuple]] = []
        self.filled = filled

    async def fetch(self, sql: str, *args: Any) -> list:  # noqa: ANN401
        self.calls.append((sql, args))
        return []

    async def fetchrow(self, sql: str, *_args: Any) -> Any:  # noqa: ANN401 -- the planner settings of a seek, and whether graph.record_status is filled
        return {"after": "", "done": self.filled} if "record_status_sweep" in sql else ("on",) * 5


class _Provider(ea.EntityAccessMixin):
    def __init__(self) -> None:
        self.tx = _Tx()

    async def _q(self, fn: Any, _transaction: Any, **_how: Any) -> Any:  # noqa: ANN401
        return await fn(self.tx)


async def _bound_calls() -> dict[str, tuple[str, tuple]]:
    provider = _Provider()
    with org_context.for_org("o1", job="test"):
        await provider.get_record_ids_matching(
            ["r1"], "o1", people=[{"roles": ["author"], "ids": ["u1"]}],
        )
        await provider.get_entity_candidate_records([{"id": "t1", "type": "topic", "connectorIds": ["c1"]}], "o1")
        await provider.get_recent_record_keys("o1", connector_ids=["c1"], limit=5)
        await provider.get_recent_record_keys("o1", connector_ids=["c1"], limit=5, within=[{"apps": [], "groups": ["g1"], "records": ["r1"]}])
        provider.tx.filled = False
        await provider.get_recent_record_keys("o1", connector_ids=["c1"], limit=5)
    return dict(zip(("get_record_ids_matching", "get_entity_candidate_records", "recent_record_keys", "recent_record_keys_members", "recent_record_keys_named",
                     "recent_record_keys_read"), provider.tx.calls, strict=True))


@pytest.mark.parametrize("name", sorted(STATEMENTS))
def test_statement_is_tagged_and_fully_formatted(name: str) -> None:
    sql = STATEMENTS[name]
    assert sql.startswith(f"/* pipeshub:graph.{name} */ SELECT ")
    assert "{" not in sql and "}" not in sql
    assert not re.search(r"<(plain|people|candidate)>", sql)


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



ROW_SECURITY_LIST = (Path(__file__).parents[3] / "integration" / "graph_db" / "postgres" / "row_security_index_use.json")
TAG = re.compile(r"/\*\s*pipeshub:([A-Za-z0-9_.]+)\s*\*/")
# Planned by the row-security check though it reads no table past an index today (so it is not listed): a change that makes it do so must fail there.
HARVESTED = ("_PERSON_ANY_ORDER_SQL",)


def test_the_statements_the_row_security_check_plans_are_constants_it_can_read() -> None:
    """``test_row_security_index_use`` plans the tagged statements it finds as string constants in the source. A statement built at run time
    (an f-string, a ``replace``) drops out of that check without a word, and a listed one fails only as gone, behind any other finding."""
    constants = {node.value for node in ast.walk(ast.parse(Path(ea.__file__).read_text(encoding="utf-8")))
                 if isinstance(node, ast.Constant) and isinstance(node.value, str)}
    listed = json.loads(ROW_SECURITY_LIST.read_text(encoding="utf-8"))
    tagged = {name: v for name, v in vars(ea).items() if isinstance(v, str) and v.lstrip().startswith("/*") and TAG.search(v)}
    held = {name for name, sql in tagged.items() if TAG.search(sql).group(1) in listed} | set(HARVESTED)
    assert set(HARVESTED) <= set(tagged)
    assert sorted(name for name in held if tagged[name] not in constants) == []
