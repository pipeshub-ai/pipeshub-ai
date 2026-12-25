"""Every Neo4j statement that can delete a record, record group or app writes its deletion log row in the same statement
(``_cypher_log_deletion``).

The scan reads each Cypher statement of every module that runs Cypher deletes: one string expression (a literal, an f-string
or a ``+`` chain of them), docstrings excluded. It finds the node variables a ``DELETE`` removes and the labels each is
matched with in that statement. A variable matched as ``Record``, ``RecordGroup`` or ``App``, with a label built at run time,
or with no label in the statement, can be a logged subject: the same statement must call ``_cypher_log_deletion`` on that
variable, or ``(module, function)`` is listed in ``NOT_A_SUBJECT`` with the reason it cannot delete one. Checking the
statement and the variable, not the function, catches a function whose second delete statement forgot the row.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from app.services.graph_db import attr_rev
from app.services.graph_db.deletion_log import NEO4J_LABEL
from app.services.graph_db.neo4j import neo4j_provider

APP = Path(__file__).resolve().parents[4] / "app"
PROVIDER = "services/graph_db/neo4j/neo4j_provider.py"
#: Every module under app/ that runs a Cypher delete (``test_no_other_module_runs_a_cypher_delete`` keeps this true).
LINK_KEYS = "services/graph_db/neo4j/link_keys.py"
MODULES = (PROVIDER, LINK_KEYS, "services/graph_db/neo4j/kh_scope.py", "modules/named_entities/graph_ops.py",
           "scripts/connector_deletion_integration_test.py")
HELPER = "_cypher_log_deletion"
SUBJECT_LABELS = frozenset({"Record", "RecordGroup", "App"})

#: (module, function, variable) a delete statement removes that the scan cannot type, and why it is never a record, group or
#: app. ``"*"`` covers every variable of the function's statements.
NOT_A_SUBJECT: dict[tuple[str, str, str], str] = {
    (PROVIDER, "_taxonomy_aliases_go_with", "*"): "taxonomy alias nodes of a deleted taxonomy node",
    (PROVIDER, "_remove_duplicate_stage_states", "*"): "stage state nodes",
    (PROVIDER, "_remove_duplicate_sync_points", "*"): "sync point nodes",
    (PROVIDER, "remove_sync_point", "*"): "a sync point node",
    (PROVIDER, "_delete_type_docs_matching_record_keys", "*"): "type nodes with a deleted record's id",
    (PROVIDER, "_sweep_orphan_type_docs_for_org", "*"): "type nodes no record links",
    (PROVIDER, "_delete_stage_states_by_connector_id", "*"): "stage state nodes",
    (PROVIDER, "delete_sync_points_by_connector_id", "*"): "sync point nodes",
    (PROVIDER, "_delete_blocks_where", "*"): "block nodes",
    (PROVIDER, "stage_states_delete_for_virtual_records", "*"): "stage state nodes",
    (PROVIDER, "stage_states_delete_unheld_revisions", "*"): "stage state nodes",
    (PROVIDER, "migrate_person_to_user", "*"): "a person node merged into its user",
    (PROVIDER, "hard_delete_agent", "*"): "an agent and its knowledge, tool, toolset and server nodes",
    (PROVIDER, "hard_delete_all_agents", "*"): "agents and their knowledge, tool, toolset and server nodes",
    (PROVIDER, "delete_all_edges_for_node", "*"): "relationships, gathered into a list before the DELETE",
    (PROVIDER, "reap_stale_external_app_relations", "*"): "app membership relationships, gathered into a list before the DELETE",
    (PROVIDER, "trim_deletion_log", "d"): "deletion log rows",
    (PROVIDER, "purge_deletion_log", "d"): "deletion log rows",
    (PROVIDER, "_delete_connector_with_its_delete_handles", "h"): "the connector's delete handle nodes (its app is logged)",
    (PROVIDER, "_delete_records_with_their_types", "t"): "the type nodes of the records the statement deletes and logs",
    (PROVIDER, "delete_records_recursive", "t"): "the type nodes of the records the statement deletes and logs",
    (PROVIDER, "delete_single_record", "t"): "the type nodes of the record the statement deletes and logs",
    (PROVIDER, "purge_trashed_records", "t"): "the type nodes of the records the statement deletes and logs",
    (PROVIDER, "purge_trashed_records", "st"): "the link state node of the record the statement deletes and logs",
    (LINK_KEYS, "hard_delete_marks", "link_st"): "link state nodes (label LINK_STATE_LABEL) of records a hard delete logs",
    (LINK_KEYS, "materialise_links", "s"): "a link state node (label LINK_STATE_LABEL) left with no work and no links",
    (PROVIDER, "delete_records_and_relations", "n"): "type nodes by type label (_record_type_labels) of a record already deleted and logged",
    ("services/graph_db/neo4j/kh_scope.py", "_ensure_meta_constraint", "extra"): "duplicate KhScopeMeta nodes",
    ("modules/named_entities/graph_ops.py", "<module>", "*"): "named entity values, their aliases and mention links",
    ("scripts/connector_deletion_integration_test.py", "cleanup_connector_nodes", "*"): "a manual test script removing its own test data",
    ("scripts/connector_deletion_integration_test.py", "cleanup_isoftype_target", "*"): "a manual test script removing its own test data",
}


def _allowed(module: str, fn: str, var: str) -> bool:
    return (module, fn, var) in NOT_A_SUBJECT or (module, fn, "*") in NOT_A_SUBJECT


def _read(module: str) -> str:
    return (APP / module).read_text(encoding="utf-8-sig")


def _docstrings(tree: ast.AST) -> set[int]:
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                out.add(id(first.value))
    return out


def _is_text(node: ast.AST) -> bool:
    if isinstance(node, ast.JoinedStr):
        return True
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _is_text(node.left) or _is_text(node.right)
    return False


def _statements(tree: ast.AST) -> list[tuple[str, ast.AST]]:
    """``(enclosing function, statement expression)``: the outermost text expressions, so a ``+`` chain or an f-string is one."""
    docs = _docstrings(tree)
    out: list[tuple[str, ast.AST]] = []

    def visit(node: ast.AST, fn: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn = node.name
        if _is_text(node) and id(node) not in docs:
            out.append((fn, node))
            return
        for child in ast.iter_child_nodes(node):
            visit(child, fn)

    visit(tree, "<module>")
    return out


def _text(node: ast.AST) -> str:
    return "\n".join(n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str))


def _logged(node: ast.AST) -> set[str]:
    """The variables the statement passes to the helper."""
    return {
        n.args[0].value for n in ast.walk(node)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == HELPER
        and n.args and isinstance(n.args[0], ast.Constant)
    }


def _subject_deletes(text: str) -> list[str]:
    """The node variables a DELETE in ``text`` removes that can be a logged subject."""
    text = re.sub(r"//[^\n]*", "", text)
    out = []
    # Every variable of a DELETE list (``DETACH DELETE t, r``), not only the first.
    names = {v for group in re.findall(r"\bDELETE\s+([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)", text)
             for v in re.split(r"\s*,\s*", group)}
    for v in sorted(names):
        if re.search(r"\[\s*" + v + r"\b", text):
            continue        # a relationship
        labels = re.findall(r"\(\s*" + v + r"\s*:\s*([A-Za-z_]\w*|\{)", text)
        if not labels or any(label in SUBJECT_LABELS or label == "{" for label in labels):
            out.append(v)
    return out


def unlogged(source: str, module: str = PROVIDER) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for fn, node in _statements(ast.parse(source)):
        missing = [v for v in _subject_deletes(_text(node)) if v not in _logged(node) and not _allowed(module, fn, v)]
        if missing:
            found.setdefault(fn, []).extend(missing)
    return found


@pytest.mark.parametrize("module", MODULES)
def test_every_statement_that_can_delete_a_subject_logs_it(module: str) -> None:
    assert unlogged(_read(module), module) == {}


def test_the_allowlist_names_deletes_that_still_exist() -> None:
    deleting = set()
    for module in MODULES:
        for fn, node in _statements(ast.parse(_read(module))):
            for v in _subject_deletes(_text(node)):
                deleting |= {(module, fn, v), (module, fn, "*")}
    assert set(NOT_A_SUBJECT) - deleting == set()


def test_no_other_module_runs_a_cypher_delete() -> None:
    scanned = {APP / m for m in MODULES}
    others = []
    for path in APP.rglob("*.py"):
        if path in scanned or "arango" in path.parts or "postgres" in path.parts:
            continue
        source = path.read_text(encoding="utf-8-sig")
        if not re.search(r"\bDELETE\s+[A-Za-z_]", source):
            continue
        tree = ast.parse(source)
        if any(re.search(r"\bMATCH\b", _text(node)) and _subject_deletes(_text(node)) for _, node in _statements(tree)):
            others.append(str(path.relative_to(APP)))
    assert others == []


def test_an_unlogged_record_delete_is_found() -> None:
    planted = 'async def drop(self):\n    await self.client.execute_query("MATCH (r:Record {id: $id}) DETACH DELETE r")\n'
    assert unlogged(planted) == {"drop": ["r"]}
    dynamic = 'async def drop(self, label):\n    await self.client.execute_query(f"MATCH (n:{label}) DETACH DELETE n")\n'
    assert unlogged(dynamic) == {"drop": ["n"]}
    edge = 'async def drop(self):\n    await self.client.execute_query("MATCH (a)-[r:X]->(b) DELETE r")\n'
    assert unlogged(edge) == {}
    listed = 'async def drop(self):\n    await self.client.execute_query("MATCH (t:Ticket), (r:Record) DETACH DELETE t, r")\n'
    assert unlogged(listed) == {"drop": ["r"]}


def test_a_second_statement_without_the_row_is_found_though_the_function_logs_once() -> None:
    planted = (
        'async def drop(self):\n'
        '    await self.client.execute_query(f"MATCH (r:Record) {_cypher_log_deletion(\'r\')} DETACH DELETE r")\n'
        '    await self.client.execute_query("MATCH (g:RecordGroup) DETACH DELETE g")\n'
    )
    assert unlogged(planted) == {"drop": ["g"]}
    wrong_var = 'async def drop(self):\n    await self.client.execute_query(f"MATCH (r:Record) {_cypher_log_deletion(\'x\')} DETACH DELETE r")\n'
    assert unlogged(wrong_var) == {"drop": ["r"]}


def test_the_helper_creates_a_row_with_the_switch_on_and_nothing_with_it_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)
    on = neo4j_provider._cypher_log_deletion("v")
    assert f"CREATE (:{NEO4J_LABEL} {{" in on
    for field in ("orgId:", "scope: 'node'", "coll:", "connectorId:", "nodeId: v.id", "deletedAt: timestamp()"):
        assert field in on
    assert "v:Record" in on and "v:RecordGroup" in on and "v:App" in on
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", False)
    assert neo4j_provider._cypher_log_deletion("v") == ""
