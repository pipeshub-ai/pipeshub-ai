"""An update that names no field is no lock on every store: a node is locked with ``lock_nodes``."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

APP = Path(__file__).parents[5] / "app"
PLACES = [
    *sorted((APP / "connectors/sources/custom_source").rglob("*.py")), *sorted((APP / "modules/indexing").rglob("*.py")),
    *sorted((APP / "modules/pipeline").rglob("*.py")), APP / "services/graph_db/user_email_identity.py",
    APP / "modules/transformers/graphdb.py", *sorted((APP / "modules/named_entities").rglob("*.py")),
]
WRITERS = {"batch_update_nodes", "update_node", "update_node_fields_if", "update_node_fields_if_match"}


def _names_no_field(node: ast.AST) -> bool:
    """A literal node of only its key, or an empty one."""
    return isinstance(node, ast.Dict) and all(isinstance(k, ast.Constant) and k.value in ("_key", "id") for k in node.keys)


def empty_updates(tree: ast.AST) -> list[int]:
    found = []
    for call in ast.walk(tree):
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr in WRITERS):
            continue
        given = call.args[0] if call.func.attr == "batch_update_nodes" and call.args else call.args[2] if len(call.args) > 2 else None
        if isinstance(given, (ast.ListComp, ast.GeneratorExp)):
            given = given.elt
        nodes = given.elts if isinstance(given, ast.List) else [given]
        if any(n is not None and _names_no_field(n) for n in nodes):
            found.append(call.lineno)
    return found


def test_nothing_of_a_custom_source_locks_with_an_empty_update() -> None:
    assert len(PLACES) > 30
    assert {str(f.relative_to(APP)): lines for f in PLACES if (lines := empty_updates(ast.parse(f.read_text())))} == {}


@pytest.mark.parametrize(("code", "found"), [
    ('tx.batch_update_nodes([{"_key": i, "id": i} for i in ids], c)', [1]),
    ('tx.batch_update_nodes([{"_key": i, "id": i}], c)', [1]),
    ('p.update_node_fields_if_match(i, c, {}, {"orgId": o})', [1]),
    ('tx.batch_update_nodes([{"_key": i, "id": i, "a": 1}], c)', []),
    ('tx.batch_update_nodes([{"_key": i, "id": i, **more}], c)', []),
    ('tx.batch_update_nodes(rows, c)', []),
])
def test_the_search_finds_one(code: str, found: list[int]) -> None:
    assert empty_updates(ast.parse(code)) == found
