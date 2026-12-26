"""The writer of a record's resolved values (``IGraphDBProvider.write_resolved_values``) without a store: the rows it takes, and the
Neo4j statement, whose property names are only ``attr_rev.RESOLVED_VALUE_PROPERTIES`` (a property key name is database-wide on
Neo4j, so a name built from a value would grow without bound). The real-store behaviour is in
``tests/integration/graph_db/test_projection_feed_real_backends.py``."""

from __future__ import annotations

import ast
import inspect
import logging
import re
import textwrap
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db import attr_rev
from app.services.graph_db.attr_rev import ResolvedValuesRow
from app.services.graph_db.neo4j import neo4j_provider as neo4j
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.unit.services.graph_db.attr_rev_writers import DOES_NOT_BUMP

RV = attr_rev.RESOLVED_VALUE_PROPERTIES
REAL_STORE_TESTS = Path(__file__).resolve().parents[3] / "integration" / "graph_db" / "test_projection_feed_real_backends.py"


def _row(**over: object) -> ResolvedValuesRow:
    base: dict = {"key": "r1", "connector_id": "c1", "attr_rev": 3, "fence": (1 << 32) | 3, "rv_hash": "h",
                  "values": {"rv_kw": ["a=b"], "rv_nk": ["n"], "rv_nv": [1.5]}}
    return ResolvedValuesRow(**{**base, **over})


def _provider() -> tuple[Neo4jProvider, AsyncMock]:
    provider = Neo4jProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    client = MagicMock()
    client.execute_query = AsyncMock(return_value=[{"id": "r1"}])
    provider.client = client
    return provider, client.execute_query


# ---- the row --------------------------------------------------------------------------------------------------------------------


def test_a_row_stores_every_name_with_one_left_out_as_null() -> None:
    stored = _row().stored()
    assert tuple(stored) == RV
    assert stored["rv_kw"] == ["a=b"] and stored["rv_dk"] is None
    assert (stored["rvFence"], stored["rvHash"]) == ((1 << 32) | 3, "h")


@pytest.mark.parametrize(("over", "message"), [
    ({"values": {"rv_kw": [], "p_priority": ["x"]}}, "not resolved value names"),
    ({"values": {"rvFence": 1}}, "not resolved value names"),
    ({"values": {"rv_kw": "a=b"}}, "rv_kw is a list"),
    ({"values": {"rv_nk": ["n"], "rv_nv": ["1"]}}, "rv_nv is a list of numbers"),
    ({"values": {"rv_nk": ["n", "m"], "rv_nv": [1]}}, "index-aligned"),
    ({"values": {"rv_dk": ["d"]}}, "index-aligned"),
    ({"attr_rev": -1}, "attr_rev"),
    ({"attr_rev": True}, "attr_rev"),
    ({"fence": 2**63}, "fence"),
    ({"rv_hash": ""}, "rv_hash"),
    ({"key": ""}, "names its record"),
    ({"connector_id": ""}, "names its record"),
])
def test_a_row_refuses_what_no_store_may_write(over: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _row(**over)


def test_a_batch_is_in_key_order_bounded_and_one_row_per_record() -> None:
    rows = [_row(key="b"), _row(key="a")]
    assert [r.key for r in attr_rev.resolved_values_batch(rows)] == ["a", "b"]
    with pytest.raises(ValueError, match="one record"):
        attr_rev.resolved_values_batch([_row(), _row()])
    with pytest.raises(ValueError, match="at most"):
        attr_rev.resolved_values_batch([_row(key=f"k{i}") for i in range(attr_rev.FEED_PAGE_MAX + 1)])


@pytest.mark.parametrize("limit", [0, attr_rev.FEED_PAGE_MAX + 1, True, 1.5])
def test_a_feed_page_outside_its_bounds_is_refused(limit: object) -> None:
    with pytest.raises(ValueError, match="page"):
        attr_rev.feed_page(limit)  # type: ignore[arg-type]


# ---- the Neo4j statement --------------------------------------------------------------------------------------------------------


async def test_the_neo4j_write_sets_only_the_fixed_names() -> None:
    provider, query = _provider()
    assert await provider.write_resolved_values("o1", [_row()]) == ["r1"]
    text = query.await_args.args[0]
    set_clause = text[text.rindex("SET "):text.index("RETURN")]
    assert set(re.findall(r"\br\.(\w+)\s*=", set_clause)) == set(RV)
    assert "_cypher_attr_bump" not in text and "attrRev =" not in text and "changedAt =" not in text
    row = query.await_args.kwargs["parameters"]["rows"][0]
    assert set(row["v"]) == set(RV), "the values map carries the fixed names only"


async def test_the_neo4j_write_refuses_a_name_outside_the_set_before_any_statement() -> None:
    provider, query = _provider()
    with pytest.raises(ValueError):
        await provider.write_resolved_values("o1", [_row(values={"rv_kw`=1 SET r.x": ["a"]})])
    query.assert_not_awaited()


def test_the_neo4j_property_names_are_built_only_from_the_fixed_set() -> None:
    """The clauses that name the properties are string literals naming exactly ``RESOLVED_VALUE_PROPERTIES``, and the statements
    interpolate nothing else that names a property."""
    tree = ast.parse(Path(neo4j.__file__).read_text())
    built = {t.id: node.value for node in tree.body if isinstance(node, ast.Assign)
             for t in node.targets if isinstance(t, ast.Name) and t.id in ("_RESOLVED_VALUES_SET", "_RESOLVED_VALUES_MAP")}
    assert set(built) == {"_RESOLVED_VALUES_SET", "_RESOLVED_VALUES_MAP"}
    assert all(isinstance(value, ast.Constant) and isinstance(value.value, str) for value in built.values())
    names = attr_rev.RESOLVED_VALUE_PROPERTIES
    assert neo4j._RESOLVED_VALUES_SET == ", ".join(f"r.{name} = row.v.{name}" for name in names)
    assert neo4j._RESOLVED_VALUES_MAP == ", ".join(f".{name}" for name in names)
    for name in ("write_resolved_values", "read_resolved_values"):
        fn = ast.parse(textwrap.dedent(inspect.getsource(getattr(Neo4jProvider, name))))
        interpolated = {ast.unparse(v.value) for v in ast.walk(fn) if isinstance(v, ast.FormattedValue)}
        assert interpolated <= {"_MATCH_LOCK", "_RESOLVED_VALUES_SET", "_RESOLVED_VALUES_MAP"}, interpolated


def test_a_neo4j_number_list_holds_one_type() -> None:
    assert neo4j._neo4j_resolved_values({"rv_nv": [1, 2.5], "rv_dv": [3]}) == {"rv_nv": [1.0, 2.5], "rv_dv": [3]}


# ---- the classification ---------------------------------------------------------------------------------------------------------


def test_each_writer_that_must_not_bump_has_a_real_store_recipe_that_proves_it() -> None:
    tree = ast.parse(REAL_STORE_TESTS.read_text())
    recipes = [fn for fn in tree.body if isinstance(fn, ast.AsyncFunctionDef) and "moves_neither_attr_rev_nor_changed_at" in fn.name]
    called = {n.func.attr for fn in recipes for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    assert sorted(DOES_NOT_BUMP - called) == []
