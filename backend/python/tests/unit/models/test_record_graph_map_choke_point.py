"""A record turned back into a graph map gets its ``connectorName`` from ``record_graph_map`` only.

A parser reads a missing or unknown stored ``connectorName`` as the knowledge base so the record still loads; that
default keeps its stored link. A map that copies the parsed ``connector_name`` (an attribute, or ``connector_name``
of a dump) hands that default to ``get_record`` and the link rule, which then print a folder-spelling link. This
scan fails on any ``connectorName`` key or keyword whose value reads a ``connector_name`` from another object.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[3] / "app"

#: Maps whose ``connector_name`` is not a parsed record's, with the reason.
ALLOWED = {
    ("connectors/core/base/user_access_invites.py", "request.connector_name"): "an invite request, not a record",
    ("modules/record_index/catalog.py", "d.connector_name"): "a catalog field definition, not a record",
    ("modules/attributes/rows.py", "d.connector_name"): "an attribute definition written to a catalog row, not a record",
    ("services/graph_db/postgres/lookups.py", "r['connector_name']"): "the stored column itself, as the store holds it",
}


def _reads_connector_name(node: ast.AST) -> bool:
    # shortcut: a record's own methods (``self.connector_name``, the write converters) are passed over; a parsed
    # record written back still writes the default. Upgrade: a typed source name that writes what the document held.
    for n in ast.walk(node):
        own = isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "self"
        if isinstance(n, ast.Attribute) and n.attr == "connector_name" and not own:
            return True
        key_read = isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in {"get", "pop"}
        if key_read and n.args and isinstance(n.args[0], ast.Constant) and n.args[0].value == "connector_name":
            return True
        if isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Constant) and n.slice.value == "connector_name":
            return True
    return False


def scan(source: str) -> list[tuple[int, str]]:
    """Each ``connectorName`` value in ``source`` built from another object's ``connector_name``."""
    found = []
    for node in ast.walk(ast.parse(source)):
        values: list[ast.expr] = []
        if isinstance(node, ast.Dict):
            values = [
                v for k, v in zip(node.keys, node.values) if isinstance(k, ast.Constant) and k.value == "connectorName"
            ]
        elif isinstance(node, ast.Call):
            values = [k.value for k in node.keywords if k.arg == "connectorName"]
        found += [(v.lineno, ast.unparse(v)) for v in values if _reads_connector_name(v)]
    return found


@pytest.mark.timeout(180)
def test_no_record_to_graph_map_conversion_bypasses_record_graph_map() -> None:
    bad, seen = [], set()
    for path in sorted(APP.rglob("*.py")):
        rel = path.relative_to(APP).as_posix()
        for line, expr in scan(path.read_text(encoding="utf-8-sig")):
            if (rel, expr) in ALLOWED:
                seen.add((rel, expr))
            else:
                bad.append(f"  app/{rel}:{line} {expr}")
    assert not bad, "A graph map copies a parsed connector_name; build it with record_graph_map:\n" + "\n".join(bad)
    assert not set(ALLOWED) - seen, f"stale allow-list entries: {sorted(set(ALLOWED) - seen)}"


@pytest.mark.parametrize("source", [
    'm = {"connectorName": meta.get("connector_name")}',
    'm = {"connectorName": meta["connector_name"]}',
    'm = {"connectorName": record.connector_name}',
    'm = {"connectorName": record.connector_name.value}',
    'm = {"connectorName": getattr(rec.connector_name, "value", None)}',
    'm = dict(connectorName=meta.get("connector_name"))',
    'm = {vrid: {"id": i, "connectorName": graph_record.model_dump().get("connector_name")}}',
])
def test_a_planted_copy_is_found(source: str) -> None:
    assert scan(source)


@pytest.mark.parametrize("source", [
    "m = {vrid: record_graph_map(graph_record, rid)}",
    'm = {"connectorName": doc.get("connectorName")}',
    'm = {"connectorName": connector_name}',
    'm = {"connectorName": self.connector_name.value}',
    'm = {"connectorName": "KB"}',
])
def test_a_non_copy_is_passed(source: str) -> None:
    assert not scan(source)
