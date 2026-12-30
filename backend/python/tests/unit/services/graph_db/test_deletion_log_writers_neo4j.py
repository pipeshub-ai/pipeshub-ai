"""Every Neo4j statement that can delete a record, record group or app writes its deletion log row in the same statement
(``_cypher_log_deletion``).

The scan reads each Cypher statement of every module that runs Cypher deletes: one string expression (a literal, an f-string
or a ``+`` chain of them), docstrings excluded. It finds the node variables a ``DELETE`` removes and the labels each is
matched with in that statement. A variable matched as ``Record``, ``RecordGroup`` or ``App``, with a label built at run time,
or with no label in the statement, can be a logged subject: the same statement must call ``_cypher_log_deletion`` on that
variable, or ``(module, function)`` is listed in ``NOT_A_SUBJECT`` with the reason it cannot delete one. Checking the
statement and the variable, not the function, catches a function whose second delete statement forgot the row.

A label an f-string takes from a constant in ``LABEL_CONSTANTS`` reads as its value, and a ``FOREACH`` variable has the
labels of the variables its list names. So a typed non-subject delete passes on its label, not on an allowlisted variable
name that a record delete in the same function could reuse.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from app.services.graph_db import attr_rev
from app.services.graph_db.deletion_log import DELETION_LOG_NEO4J_LABEL
from app.services.graph_db.neo4j import neo4j_provider
from app.services.graph_db.neo4j.link_keys import LINK_STATE_LABEL

APP = Path(__file__).resolve().parents[4] / "app"
PROVIDER = "services/graph_db/neo4j/neo4j_provider.py"
#: Every module under app/ that runs a Cypher delete (``test_no_other_module_runs_a_cypher_delete`` keeps this true).
LINK_KEYS = "services/graph_db/neo4j/link_keys.py"
STEPS = "services/graph_db/neo4j/connector_delete.py"
MODULES = (PROVIDER, LINK_KEYS, STEPS, "services/graph_db/neo4j/kh_scope.py", "modules/named_entities/graph_ops.py",
           "scripts/connector_deletion_integration_test.py",
           "services/graph_db/neo4j/ingest_rows.py", "services/graph_db/neo4j/push_rows.py")
HELPER = "_cypher_log_deletion"
SUBJECT_LABELS = frozenset({"Record", "RecordGroup", "App"})
#: Constants a statement names a label with (``(s:{LINK_STATE_LABEL})``), read from their module so the value cannot drift.
#: Any other f-string value in a label is built at run time.
LABEL_CONSTANTS = {"LINK_STATE_LABEL": LINK_STATE_LABEL}
_ONE_ROW = "a step of a connector delete: the connector has one row of its own, written before the first step (test_connector_delete_steps.py)"

#: (module, function, variable) a delete statement removes that the scan cannot type, and why it is never a record, group or
#: app. ``"*"`` covers every variable of the function's statements.
NOT_A_SUBJECT: dict[tuple[str, str, str], str] = {
    **{("services/graph_db/neo4j/ingest_rows.py", fn, "*"): "a custom source's own rows, not graph nodes"
       for fn in ("delete_rows", "delete_uploads", "delete_sessions", "delete_source_page")},
    ("services/graph_db/neo4j/push_rows.py", "delete_waiting", "*"): "a custom source's waiting rows, not graph nodes",
    (PROVIDER, "_taxonomy_aliases_go_with", "*"): "taxonomy alias nodes of a deleted taxonomy node",
    (PROVIDER, "_remove_duplicate_stage_states", "*"): "stage state nodes",
    (PROVIDER, "_remove_duplicate_sync_points", "*"): "sync point nodes",
    (PROVIDER, "remove_sync_point", "*"): "a sync point node",
    (PROVIDER, "_delete_type_docs_matching_record_keys", "*"): "type nodes with a deleted record's id",
    (PROVIDER, "sweep", "*"): "type nodes no record links (_sweep_orphan_type_docs_for_org)",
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
    (STEPS, "_drop_notes", "h"): "the notes of a connector's delete",
    (STEPS, "_remove_page", "*"): _ONE_ROW,
    (STEPS, "_remove_where", "n"): _ONE_ROW + "; and block nodes",
    (PROVIDER, "_delete_records_with_their_types", "t"): "the type nodes of the records the statement deletes and logs",
    (PROVIDER, "delete_records_recursive", "t"): "the type nodes of the records the statement deletes and logs",
    (PROVIDER, "delete_single_record", "t"): "the type nodes of the record the statement deletes and logs",
    (PROVIDER, "purge_trashed_records", "t"): "the type nodes of the records the statement deletes and logs",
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
    parts = []
    for n in ast.walk(node):
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            parts.append(n.value)
        elif isinstance(n, ast.FormattedValue) and isinstance(n.value, ast.Name) and n.value.id in LABEL_CONSTANTS:
            parts.append(LABEL_CONSTANTS[n.value.id])
    return "\n".join(parts)


def _logged(node: ast.AST) -> set[str]:
    """The variables the statement passes to the helper."""
    return {
        n.args[0].value for n in ast.walk(node)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == HELPER
        and n.args and isinstance(n.args[0], ast.Constant)
    }


_CYPHER_WORDS = frozenset({"CASE", "WHEN", "THEN", "ELSE", "END", "IS", "NOT", "NULL", "AND", "OR"})


def _subject_deletes(text: str) -> list[str]:
    """The node variables a DELETE in ``text`` removes that can be a logged subject."""
    text = re.sub(r"//[^\n]*", "", text)
    out = []
    # Every variable of a DELETE list (``DETACH DELETE t, r``), not only the first.
    names = {v for group in re.findall(r"\bDELETE\s+([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)", text)
             for v in re.split(r"\s*,\s*", group)}

    def labels_of(v: str) -> list[str]:
        return re.findall(r"\(\s*" + v + r"\s*:\s*([A-Za-z_]\w*|\{)", text)

    for v in sorted(names):
        if re.search(r"\[\s*" + v + r"\b", text):
            continue        # a relationship
        labels = labels_of(v)
        # ``FOREACH (v IN CASE WHEN x IS NULL THEN [] ELSE [x] END | DELETE v)`` deletes x: v is typed as what its list names.
        # A listed name with no label of its own (``[x, y]``, ``collect(t)``) leaves v untyped.
        for listed in re.findall(r"\bFOREACH\s*\(\s*" + v + r"\s+IN\s+([^|]*)\|", text):
            for name in set(re.findall(r"[A-Za-z_]\w*", listed)) - _CYPHER_WORDS - {v}:
                labels += labels_of(name) or ["{"]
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


def test_a_link_state_delete_passes_by_its_label_and_a_record_delete_beside_it_is_found() -> None:
    def scan(module: str, fn: str, *statements: str) -> dict[str, list[str]]:
        return unlogged(f"async def {fn}(self):\n" + "".join(f"    await self.run(f\"{s}\")\n" for s in statements), module)
    when_present = "FOREACH (st IN CASE WHEN link_st IS NULL THEN [] ELSE [link_st] END | DELETE st)"
    state = "OPTIONAL MATCH (link_st:{LINK_STATE_LABEL} {{id: r.id}}) " + when_present
    assert scan(PROVIDER, "purge_trashed_records", state) == {}
    assert scan(LINK_KEYS, "hard_delete_marks", "OPTIONAL MATCH (link_st:{LINK_STATE_LABEL}) DETACH DELETE link_st") == {}
    assert scan(LINK_KEYS, "materialise_links", "MATCH (s:{LINK_STATE_LABEL}) CALL (s) {{ DELETE s }}") == {}
    # The same functions and variable names deleting a record, a group or a node of a label built at run time.
    assert scan(LINK_KEYS, "materialise_links", "MATCH (s:Record) DETACH DELETE s") == {"materialise_links": ["s"]}
    assert scan(LINK_KEYS, "hard_delete_marks", "MATCH (link_st:{label}) DETACH DELETE link_st") == {"hard_delete_marks": ["link_st"]}
    assert scan(PROVIDER, "purge_trashed_records", state, "MATCH (st:RecordGroup) DETACH DELETE st") == {
        "purge_trashed_records": ["st"]}
    assert scan(PROVIDER, "purge_trashed_records", "MATCH (link_st:Record) " + when_present) == {"purge_trashed_records": ["st"]}
    listed = "MATCH (link_st:{LINK_STATE_LABEL}) FOREACH (st IN [link_st, other] | DETACH DELETE st)"
    assert scan(PROVIDER, "purge_trashed_records", listed) == {"purge_trashed_records": ["st"]}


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
    assert f"CREATE (:{DELETION_LOG_NEO4J_LABEL} {{" in on
    for field in ("orgId:", "scope: 'node'", "coll:", "connectorId:", "nodeId: v.id", "deletedAt: timestamp()"):
        assert field in on
    assert "v:Record" in on and "v:RecordGroup" in on and "v:App" in on
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", False)
    assert neo4j_provider._cypher_log_deletion("v") == ""
