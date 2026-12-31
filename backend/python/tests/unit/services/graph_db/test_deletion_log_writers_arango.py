"""Static guards over the ArangoDB provider for the deletion log and ``attrRev``.

- Every statement that can remove a ``records``, ``recordGroups`` or ``apps`` document writes its deletion log row
  (``_aql_log_removed``) in the same statement (the same string literal, not just the same function), or its function is listed
  below with why it cannot remove one. The fragment itself is checked to write the row, and to write nothing with the release
  switch off. A REMOVE whose
  collection is bound at run time counts as one that can, unless the function's binding names a collection by
  ``CollectionNames``. A delete through the document API (``batch_delete_documents``, ``delete_document``) must be guarded by
  ``LOGGED_COLLECTIONS``.
- No AQL ``REPLACE`` and no ``overwriteMode: replace`` anywhere in ``app/`` can replace a record unless it keeps the stored
  ``attrRev`` and claims (``_aql_replacement``): the computed value counts from what the replacement carries, so a replacement
  without them would restart the counter at 1 and drop the claim maps. The real-store test of the keep is
  ``test_a_whole_record_replace_keeps_its_attr_rev_and_claims``.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[4] / "app"
PROVIDER = APP / "services/graph_db/arango/arango_http_provider.py"
STEPS = APP / "services/graph_db/arango/connector_delete.py"

_LOGGED = {"RECORDS", "RECORD_GROUPS", "APPS"}
_REMOVE = re.compile(r"\bREMOVE\s+\S+?\s+IN\s+(@@\w+|\{[^}]+\}|\w+)")
_DOCUMENT_API_DELETE = re.compile(r"\.(batch_delete_documents|delete_document)\(")
_EDGES = "edges only: an edge collection, never a record, record group or app"

#: Functions with a REMOVE the scan cannot prove safe, and why none removes a logged document.
NOT_LOGGED: dict[str, str] = {
    "_absorb_graph_user_stub": _EDGES + " (a user stub's edges)",
    "_delete_all_edges_for_nodes": _EDGES,
    "_delete_blocks_where": "blocks and their edges (the code graph)",
    "_delete_edges_by_connector_id": _EDGES,
    "_delete_edges_by_node_ids": _EDGES,
    "_delete_every_edge_of_record": _EDGES,
    "_delete_nodes_by_connector_id": "sync points only (its one caller, the connector purge, names syncPoints)",
    "_remove_created_edges": _EDGES,
    "_sweep_orphan_type_docs_for_org": "type documents (files, mails, tickets, ...): their record is logged where it is removed",
    "batch_delete_edges": _EDGES,
    "delete_all_edges_for_node": _EDGES,
    "delete_access_edges_of_missing_records": _EDGES,
    "delete_dangling_edges": _EDGES,
    "delete_edge": _EDGES,
    "delete_edges_between_collections": _EDGES,
    "delete_edges_by_relationship_types": _EDGES,
    "delete_edges_by_source_keys": _EDGES,
    "delete_edges_from": _EDGES,
    "delete_edges_to": _EDGES,
    "delete_edges_to_groups": _EDGES,
    "delete_edges_touching_nodes": _EDGES,
    "drop_redundant_group_edges": _EDGES,
    "migrate_person_to_user": "people and their edges",
    "move_taxonomy_edges": _EDGES,
    "remove_dangling_team_edges": _EDGES,
    "remove_grants_on_records_owned_by": _EDGES + " (permission)",
    "remove_sync_point": "sync points",
    "remove_user_access_to_connector": _EDGES + " (permission)",
    "remove_user_access_to_record": _EDGES + " (permission)",
    "replace_record_entity_relations": _EDGES + " (entityRelations)",
    "set_directory_link": _EDGES + " (links)",
    "split_link_edges": _EDGES,
    "stage_states_delete_for_virtual_records": "stage states",
    "stage_states_delete_unheld_revisions": "stage states",
    "trim_deletion_log": "the deletion log itself",
    "purge_deletion_log": "the deletion log itself",
}


#: Module-level statement constants (outside any function), by the collection they remove from, and why.
MODULE_TARGETS: dict[str, str] = {
    "@@edge_collection": "_DELETE_EDGES_FROM_AQL and _DELETE_EDGES_TO_AQL: " + _EDGES,
}


def _functions(source: str) -> dict[str, str]:
    """Each function's text, and under ``<module>`` the lines no function holds (by line, not ``get_source_segment``,
    which reads the file from its start for each function)."""
    lines = source.splitlines()
    out: dict[str, str] = {}
    inside: set[int] = set()
    for n in ast.walk(ast.parse(source)):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.end_lineno is not None:
            out[n.name] = out.get(n.name, "") + "\n".join(lines[n.lineno - 1:n.end_lineno])
            inside.update(range(n.lineno - 1, n.end_lineno))
    out["<module>"] = "\n".join(line for i, line in enumerate(lines) if i not in inside)
    return out


def _can_remove_a_logged_document(body: str, allowed: dict[str, str] | None = None) -> bool:
    for target in _REMOVE.findall(body):
        if allowed and target in allowed:
            continue
        if target == "{attr_rev.RECORD_VALUES}":      # a record's resolved values: removed with their record, never logged
            continue
        named = re.fullmatch(r"\{CollectionNames\.(\w+)\.value\}", target)
        if named:
            if named.group(1) in _LOGGED:
                return True
            continue
        if target.startswith("@@"):
            bound = re.search(r"[\"']" + re.escape(target[1:]) + r"[\"']\s*:\s*([^,}\n]+)", body)
            named = re.fullmatch(r"CollectionNames\.(\w+)\.value", bound.group(1).strip()) if bound else None
            if named and named.group(1) not in _LOGGED:
                continue
        return True
    return False


def _text(node: ast.expr) -> str:
    """A string literal's text, an f-string's with each placeholder as ``{its source}``, so a statement reads as written."""
    if isinstance(node, ast.Constant):
        return node.value
    return "".join(_text(part) if isinstance(part, ast.Constant) else "{" + ast.unparse(part.value) + "}"  # type: ignore[attr-defined]
                   for part in node.values)  # type: ignore[attr-defined]


def _statements(source: str) -> dict[str, list[str]]:
    """Each function's string literals (outermost only: an f-string's parts are not counted again), by function name."""
    out: dict[str, list[str]] = {}
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        inner = {id(v) for n in ast.walk(fn) if isinstance(n, ast.JoinedStr) for v in n.values}
        out.setdefault(fn.name, []).extend(
            _text(n) for n in ast.walk(fn)
            if (isinstance(n, ast.JoinedStr) or (isinstance(n, ast.Constant) and isinstance(n.value, str))) and id(n) not in inner)
    return out


def unlogged_removers(source: str) -> list[str]:
    """The functions of ``source`` with a statement that can remove a logged document without writing its row in that same
    statement, and are not listed. A collection bound at run time is read from the whole function's bindings."""
    out = []
    statements = _statements(source)
    for name, body in _functions(source).items():
        if name in NOT_LOGGED:
            continue
        if name == "<module>":
            if _can_remove_a_logged_document(body, MODULE_TARGETS) and "_aql_log_removed(" not in body:
                out.append(name)
            continue
        for statement in statements.get(name, []):
            if not _REMOVE.search(statement) or "_aql_log_removed(" in statement:
                continue
            removes = "\n".join(m.group(0) for m in _REMOVE.finditer(statement))
            if _can_remove_a_logged_document(removes + "\n" + body.replace(statement, "")):
                out.append(name)
        if _DOCUMENT_API_DELETE.search(body) and "LOGGED_COLLECTIONS" not in body:
            out.append(name)
    return sorted(set(out))


def test_every_arango_statement_that_removes_a_record_group_or_app_logs_it() -> None:
    assert unlogged_removers(PROVIDER.read_text(encoding="utf-8")) == []


def _ends_at_its_row(statement: str) -> bool:
    """Whether nothing follows the row's fragment: the fragment is a LET, and ArangoDB refuses a statement that ends with one."""
    _before, row, after = statement.rpartition("_aql_log_removed(")
    return bool(row) and not re.search(r"\bRETURN\b", after)


def test_every_arango_statement_with_a_row_goes_on_after_it() -> None:
    with_row = [(name, s) for name, found in _statements(PROVIDER.read_text(encoding="utf-8")).items() for s in found if "_aql_log_removed(" in s]
    assert with_row
    assert [name for name, s in with_row if _ends_at_its_row(s)] == []


@pytest.mark.parametrize(("tail", "refused"), [("", True), (" RETURN 1", False)])
def test_a_planted_statement_that_ends_at_its_row_is_caught(tail: str, refused: bool) -> None:
    assert _ends_at_its_row("FOR a IN apps REMOVE a IN apps {_aql_log_removed(APPS)}" + tail) is refused


def test_the_steps_of_a_connector_delete_remove_without_a_row_only_where_the_connector_has_one() -> None:
    """One row for the whole connector is written before the first step (``test_connector_delete_steps.py``). The other two
    remove the delete's own notes and the records' resolved values."""
    assert unlogged_removers(STEPS.read_text(encoding="utf-8")) == ["_drop_notes", "_empty_loose", "_remove_keys"]


def test_every_listed_function_still_removes_something() -> None:
    functions = _functions(PROVIDER.read_text(encoding="utf-8"))
    stale = [name for name in NOT_LOGGED if name not in functions or not _REMOVE.search(functions[name])]
    assert stale == []


@pytest.mark.parametrize("statement", [
    "REMOVE doc IN {CollectionNames.RECORDS.value}",
    "REMOVE doc IN {CollectionNames.APPS.value}",
    "REMOVE doc IN @@c",
    "REMOVE doc IN {collection}",
])
def test_a_planted_remove_without_its_row_is_caught(statement: str) -> None:
    planted = f'async def planted(self, collection):\n    await self.q(f"""FOR doc IN x {statement} RETURN 1""")\n'
    assert unlogged_removers(planted) == ["planted"]


def test_a_second_statement_without_its_row_is_caught_beside_a_logged_one() -> None:
    planted = ('async def two(self, c):\n'
               '    await self.q(f"FOR d IN @@c REMOVE d IN @@c {_aql_log_removed(c)} RETURN 1", {"@c": c})\n'
               '    await self.q("FOR d IN @@c REMOVE d IN @@c RETURN 1", {"@c": c})\n')
    assert unlogged_removers(planted) == ["two"]


def test_a_remove_bound_to_another_collection_or_logged_passes() -> None:
    bound = ('async def edges(self):\n    await self.q("FOR e IN @@c REMOVE e IN @@c", '
             '{"@c": CollectionNames.PERMISSION.value})\n')
    logged = 'async def recs(self):\n    await self.q(f"REMOVE d IN @@c {_aql_log_removed(RECORDS)}", {"@c": c})\n'
    assert unlogged_removers(bound + logged) == []


# ---- no REPLACE of a record that restarts attrRev -----------------------------------------------------------------------

_AQL_REPLACE = re.compile(r"\bREPLACE\s+\S+\s+(?:WITH\s+[^\n]{1,200}?\s+)?IN\s+(@@\w+|\{[^}]+\}|\w+)")
_REPLACE_MODE = re.compile(r"""overwriteMode\W{0,6}replace|overwrite_mode\s*=\s*["']replace""")

#: Replacing statements that cannot replace a record, and why.
REPLACES: dict[tuple[str, str], str] = {
    ("services/graph_db/arango/arango_http_provider.py", "migrate_legacy_relation_edge"):
        "folds one edge collection into another: edges, never records",
    ("services/graph_db/arango/arango_http_provider.py", "lock_nodes"):
        "each document by itself, whole: its counter and claims are part of what is written back",
    ("modules/named_entities/graph_ops.py", "*"): "named-entity value documents, never records",
}


def _fixed_collection(target: str) -> str | None:
    """The collection a REPLACE target names when it is a constant (``{CollectionNames.X.value}`` or ``{attr_rev.X}``),
    read from the code itself; None for a bound or computed target, which can be any collection."""
    from app.config.constants.arangodb import CollectionNames
    from app.services.graph_db import attr_rev

    named = re.fullmatch(r"\{CollectionNames\.(\w+)\.value\}", target)
    if named:
        member = CollectionNames.__members__.get(named.group(1))
        return member.value if member else None
    constant = re.fullmatch(r"\{attr_rev\.(\w+)\}", target)
    value = getattr(attr_rev, constant.group(1), None) if constant else None
    return value if isinstance(value, str) else None


def record_replacers(files: dict[str, str]) -> list[tuple[str, str]]:
    """The (file, function) pairs of ``files`` whose AQL REPLACE or replace-mode insert can replace a record without keeping
    its attrRev and claims, and are not listed. A REPLACE into a constant collection other than ``records`` cannot."""
    from app.config.constants.arangodb import CollectionNames

    records = CollectionNames.RECORDS.value
    out = []
    for rel, source in files.items():
        if not (_AQL_REPLACE.search(source) or _REPLACE_MODE.search(source)):
            continue
        for name, body in _functions(source).items():
            hits = [m for m in _AQL_REPLACE.finditer(body) if _fixed_collection(m.group(1)) in (None, records)]
            # Each statement on its own: one that keeps the stored fields does not clear another in the same function.
            risky = any("_aql_replacement(" not in m.group(0) for m in hits) or _REPLACE_MODE.search(body)
            if risky and (rel, name) not in REPLACES and (rel, "*") not in REPLACES:
                out.append((rel, name))
    return sorted(out)


def _app_sources() -> dict[str, str]:
    return {p.relative_to(APP).as_posix(): p.read_text(encoding="utf-8-sig") for p in APP.rglob("*.py")}


def test_no_code_path_replaces_a_whole_record_without_its_attr_rev() -> None:
    assert record_replacers(_app_sources()) == []


@pytest.mark.parametrize("statement", [
    'f"FOR d IN @@c FILTER d._key == @k REPLACE d WITH @node IN @@c"',
    '"REPLACE @key WITH @doc IN records"',
    '"INSERT @d INTO @@c OPTIONS { overwriteMode: \\"replace\\" }"',
    'f"UPSERT {{_key: @k}} INSERT @d REPLACE @d IN {CollectionNames.RECORDS.value}"',
    'f"UPSERT {{_key: @k}} INSERT @d REPLACE @d IN @@c"',
    'f"REPLACE @k WITH @d IN {attr_rev.NO_SUCH_COLLECTION}"',
])
def test_a_planted_record_replace_is_caught(statement: str) -> None:
    planted = f"async def planted(self):\n    await self.q({statement})\n"
    assert record_replacers({"services/x.py": planted}) == [("services/x.py", "planted")]


def test_a_record_replace_beside_one_that_keeps_the_stored_fields_is_caught() -> None:
    mixed = ('async def mixed(self, c):\n'
             '    q = f"REPLACE d WITH {_aql_replacement(c, \'@n\', \'d\')} IN @@c"\n'
             '    q2 = "FOR d IN @@c FILTER d._key == @k REPLACE d WITH @node IN @@c"\n')
    assert record_replacers({"services/x.py": mixed}) == [("services/x.py", "mixed")]


def test_a_replace_that_keeps_the_stored_fields_passes() -> None:
    kept = 'async def keeps(self, c):\n    q = f"REPLACE d WITH {_aql_replacement(c, \'@n\', \'d\')} IN @@c"\n'
    assert record_replacers({"services/x.py": kept}) == []


def test_a_replace_into_a_constant_collection_other_than_records_passes() -> None:
    values = ('async def tombstone(self):\n    await self.q(f"UPSERT {{_key: @k}} INSERT @t REPLACE @t '
              'IN {attr_rev.RECORD_VALUES}")\n')
    other = 'async def other(self):\n    await self.q(f"REPLACE @k WITH @d IN {CollectionNames.FILES.value}")\n'
    assert record_replacers({"services/x.py": values + other}) == []


# ---- the fragments themselves -----------------------------------------------------------------------------------------------

def _provider_module():  # noqa: ANN202
    from app.services.graph_db.arango import arango_http_provider

    return arango_http_provider


@pytest.mark.parametrize("collection", ["records", "recordGroups", "apps"])
def test_the_log_fragment_inserts_a_row_of_every_field_into_the_log(collection: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.graph_db import attr_rev
    from app.services.graph_db.deletion_log import DELETION_LOG, ROW_FIELDS

    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)
    fragment = _provider_module()._aql_log_removed(collection)
    assert re.search(r"INSERT\s*\{[^}]*\}\s*INTO\s+" + DELETION_LOG, fragment)
    row = re.search(r"INSERT\s*\{([^}]*)\}", fragment).group(1)
    # rowId is the row's own key, which the store assigns
    assert [f for f in ROW_FIELDS if f != "rowId" and not re.search(rf"\b{f}\s*:", row)] == []
    assert f"coll: '{collection}'" in row and "scope: 'node'" in row and "deletedAt: DATE_NOW()" in row
    assert ("connectorId: gone._key" if collection == "apps" else "connectorId: gone.connectorId") in row


def test_the_log_fragment_is_empty_for_another_collection_and_with_the_switch_off(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.graph_db import attr_rev

    module = _provider_module()
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)
    assert module._aql_log_removed("tickets") == ""
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", False)
    assert module._aql_log_removed("records") == ""


def test_the_type_row_fragment_rewrites_the_record_of_the_same_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.graph_db import attr_rev

    module = _provider_module()
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)
    fragment = module._aql_bump_typed_record("tickets")
    assert re.search(r"FOR typedRecord IN records FILTER NEW != null AND typedRecord\._key == NEW\._key\s+"
                     r"UPDATE typedRecord WITH \{\} IN records", fragment)
    assert module._aql_bump_typed_record("records") == ""
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", False)
    assert module._aql_bump_typed_record("tickets") == ""


#: The generic node writers, each of which can be handed a type collection (tickets, files, ...).
GENERIC_NODE_WRITERS = (
    "update_node_fields_if", "update_nodes_if", "compare_and_set_nodes", "update_node_if_match", "update_node_fields_if_match",
    "update_nodes_fields_if_match", "increment_node_field", "create_node_if_absent", "ensure_nodes", "update_node_if_unchanged",
    "update_node", "batch_update_nodes", "batch_upsert_nodes",
)


@pytest.mark.parametrize("writer", GENERIC_NODE_WRITERS)
def test_every_generic_node_writer_bumps_the_record_of_a_type_row(writer: str) -> None:
    functions = _functions(PROVIDER.read_text(encoding="utf-8"))
    body = functions[writer]
    if "self._upsert_nodes(" in body:
        # the public writer delegates with the bump on; only a batch whose records the same call wrote turns it off
        assert "bump_records=True" in body
        body = functions["_upsert_nodes"]
    assert "_aql_bump_typed_record(" in body or "_bump_records(" in body or "_bumps_records(" in body
