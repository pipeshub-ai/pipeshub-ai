"""ArangoDB refuses a whole write that names a field the collection's rule does not list, while Neo4j and PostgreSQL
take it, so a new field shows only on an ArangoDB installation. The fields are read from the code.

What is read: ``update_node`` / ``batch_update_nodes`` / ``batch_upsert_nodes`` / ``update_node_fields_if*`` on the four strict collections whose
values are dictionaries built in the same function, also through a helper of the same module. Not read: a dictionary
built elsewhere (a model's ``to_arango_*``) and a provider's own queries."""
from __future__ import annotations

import ast
from collections import defaultdict
from functools import lru_cache

import pytest

from app.schema.arango import documents
from tests.support.app_tree import APP, may_contain_name, sources

COLLECTIONS = {"APPS": "apps", "RECORDS": "records", "RECORD_GROUPS": "recordGroups", "USERS": "users"}
RULES = {
    "apps": documents.app_schema, "records": documents.record_schema,
    "recordGroups": documents.record_group_schema, "users": documents.user_schema,
}
# method: (position of the collection, position of the values)
WRITES = {"update_node": (1, 2), "batch_update_nodes": (1, 0), "batch_upsert_nodes": (1, 0),
          "update_node_fields_if_match": (1, 2), "update_node_fields_if": (1, 2)}
# method that writes the app document: position of the values
APP_WRITES = {"close_for_resync": 1, "close_app_for_resync": 1, "_write_app_access": 2}


def _collection(node: ast.expr | None, names: dict[str, str]) -> str | None:
    if isinstance(node, ast.Attribute) and node.attr == "value":
        node = node.value
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "CollectionNames":
        return COLLECTIONS.get(node.attr)
    return names.get(node.id) if isinstance(node, ast.Name) else None


def _write(call: ast.Call, names: dict[str, str]) -> tuple[str, ast.expr] | None:
    """The collection and the values of a write call on one of the collections."""
    if not isinstance(call.func, ast.Attribute):
        return None
    position = APP_WRITES.get(call.func.attr)
    if position is not None:
        return ("apps", call.args[position]) if len(call.args) > position else None
    if call.func.attr not in WRITES:
        return None
    where, what = WRITES[call.func.attr]
    named = {k.arg: k.value for k in call.keywords}
    collection = _collection(call.args[where] if len(call.args) > where else named.get("collection"), names)
    values = call.args[what] if len(call.args) > what else (
        named.get("node_updates") or named.get("nodes") or named.get("updates"))
    return (collection, values) if collection and values is not None else None


def _keys(node: ast.expr, built: dict[str, set[str]]) -> set[str]:
    if isinstance(node, ast.Dict):
        found: set[str] = set()
        for key, value in zip(node.keys, node.values, strict=True):
            if key is None:
                found |= _keys(value, built)
            elif isinstance(key, ast.Constant):
                found.add(key.value)
        return found
    if isinstance(node, (ast.List, ast.Tuple)):
        return set().union(*(_keys(item, built) for item in node.elts))
    return set(built.get(node.id, ())) if isinstance(node, ast.Name) else set()


def _fields_of(source: str) -> list[tuple[str, str, int]]:
    """(collection, field, line) of every write in one module."""
    tree = ast.parse(source)
    module = {
        s.targets[0].id: found for s in tree.body
        if isinstance(s, ast.Assign) and isinstance(s.targets[0], ast.Name) and (found := _collection(s.value, {}))
    }
    functions = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    helpers: dict[str, tuple[int, str]] = {}    # name: (position of the values among its arguments, collection)
    for function in functions:
        params = [a.arg for a in function.args.args if a.arg not in ("self", "cls")]
        for node in ast.walk(function):
            if (isinstance(node, ast.Call) and (write := _write(node, module))
                    and isinstance(write[1], ast.Name) and write[1].id in params):
                helpers[function.name] = (params.index(write[1].id), write[0])

    out = []
    for function in functions:
        names = dict(module)
        built: dict[str, set[str]] = defaultdict(set)
        for node in ast.walk(function):
            if not isinstance(node, (ast.Assign, ast.AnnAssign)) or node.value is None:
                continue
            target = node.targets[0] if isinstance(node, ast.Assign) else node.target
            if isinstance(target, ast.Name):
                if isinstance(node.value, ast.Dict):
                    built[target.id] |= _keys(node.value, built)
                elif found := _collection(node.value, {}):
                    names[target.id] = found
            elif (isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name)
                  and isinstance(target.slice, ast.Constant)):
                built[target.value.id].add(target.slice.value)
        for node in ast.walk(function):
            if not isinstance(node, ast.Call):
                continue
            write = _write(node, names)
            called = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", None)
            if write is None and called in helpers and len(node.args) > helpers[called][0]:
                position, collection = helpers[called]
                write = (collection, node.args[position])
            if write:
                out += [(write[0], field, node.lineno) for field in _keys(write[1], built)]
    return out


@lru_cache(maxsize=1)
def _written() -> dict[tuple[str, str], set[str]]:
    found: dict[tuple[str, str], set[str]] = defaultdict(set)
    for path, text in sources():
        if not may_contain_name(text, *WRITES, *APP_WRITES):    # a helper is found through the write in its own module
            continue
        for collection, field, line in _fields_of(text):
            found[collection, field].add(f"{path.relative_to(APP)}:{line}")
    return found


def test_every_field_the_code_writes_is_listed_by_the_collections_rule() -> None:
    unlisted = {
        f"{collection}.{field}": sorted(where)
        for (collection, field), where in _written().items()
        if RULES[collection]["rule"].get("additionalProperties") is False
        and field not in RULES[collection]["rule"]["properties"] and field not in ("id", "_key")
    }
    assert not unlisted, f"ArangoDB would refuse these writes: {unlisted}"


def test_the_writes_are_still_found() -> None:
    """A change of how a write is spelled must not leave the test above with nothing to check."""
    counts = {c: len({field for collection, field in _written() if collection == c}) for c in RULES}
    assert counts["apps"] >= 25 and counts["records"] >= 25 and counts["users"] >= 12, counts
    assert ("apps", "resyncRequired") in _written()   # written by close_for_resync


@pytest.mark.parametrize("method", ["update_node_fields_if_match", "update_node_fields_if"])
def test_a_conditional_write_is_read(method: str) -> None:
    source = f'''
async def open_it(graph, key, held):
    await graph.{method}(key, CollectionNames.APPS.value, {{"newField": 1}}, held)
'''
    assert [(c, f) for c, f, _ in _fields_of(source)] == [("apps", "newField")]


@pytest.mark.parametrize("call", [
    "processor.close_for_resync(key, marks)", "tx.close_app_for_resync(key, marks, held)",
    "self._write_app_access(key, app, marks, held)",
])
def test_a_write_of_the_app_document_is_read(call: str) -> None:
    source = f'''
async def close(self, processor, tx, app, key, held):
    marks = {{"newField": 1}}
    await {call}
'''
    assert [(c, f) for c, f, _ in _fields_of(source)] == [("apps", "newField")]


def test_a_field_written_through_a_helper_is_read() -> None:
    source = """
async def _update(graph, key, fields):
    await graph.update_node(key, CollectionNames.APPS.value, fields)

async def mark(graph, key):
    doc = {"first": 1}
    doc["second"] = 2
    await _update(graph, key, {"third": 3, **doc})
"""
    assert {(c, f) for c, f, _ in _fields_of(source)} == {("apps", "first"), ("apps", "second"), ("apps", "third")}
