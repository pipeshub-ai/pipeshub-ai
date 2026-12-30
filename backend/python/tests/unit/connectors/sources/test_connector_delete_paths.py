"""Every connector deletes records through a call that honours the trash.

``tests/integration/test_soft_delete_checklist_e2e.py`` proves on real Neo4j and
ArangoDB that each of these entry points puts the record in the trash when
``ENABLE_SOFT_DELETE`` is on. That only covers the connectors if they have no
other way to remove a record, which is what this checks, statically, over every
module under ``app/connectors/sources``:

- a connector may remove records only through the trash-aware entry points;
- the raw hard deletes of the data store are allowed only in modules that read
  the flag and send the same set to the trash instead
  (``test_sync_deletes_soft_delete.py`` covers those two);
- every entry point a connector uses is one the end-to-end test drives.
"""

from __future__ import annotations

import ast
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

import pytest

from tests.support.app_tree import sources

SOURCES = Path(__file__).resolve().parents[4] / "app" / "connectors" / "sources"

# Entry point -> the case of CONNECTOR_DELETES in test_soft_delete_checklist_e2e.py that drives it.
TRASH_AWARE = {
    "on_record_deleted": "record",
    "on_records_deleted_cascade": "cascade",
    "delete_record_by_external_id": "by external id",
    "on_records_soft_deleted": "own batch",
    "remove_records_not_listed": "listing scan",
    # Calls on_record_deleted for each record outside the folders kept in scope.
    "remove_records_outside_scope": "listing scan",
}

# The data store's record deletes that never look at the flag.
RAW_HARD_DELETES = {
    "delete_records_and_relations",
    "delete_record_by_key",
    "delete_nodes_and_edges",
    "delete_records_recursive",
    "delete_single_record",
}

# Read ENABLE_SOFT_DELETE themselves and call on_records_soft_deleted when it is on.
# Linear and Jira Data Center delete through on_records_deleted_cascade, which
# reads the flag itself, so no connector checks it around a raw hard delete.
FLAG_CHECKING_HARD_DELETERS: set[str] = set()

# Whole-collection delete: a hard delete by design, as in the soft-delete design (section 6).
KB_DELETE = {"localKB/handlers/kb_service.py": {"delete_connector_instance"}}

# A push whose create committed after the knowledge base was marked DELETING removes that
# record itself, because the cascade may have collected before it: the record belongs to a
# knowledge base being hard-deleted (as KB_DELETE above), and nobody was ever shown it.
KB_DELETE_COMPENSATION = {"localKB/push/service.py": ("KbPushService._undo_create_in_deleted_kb", "delete_nodes_and_edges")}


# A custom source does not use the trash: from it an item could come back with its old readers while the source's own
# ledger says it is deleted. Each exemption is one call in one function, so a raw delete anywhere else still fails.
CUSTOM_SOURCE_DELETES = {
    # A deleted item goes for good, file and links with it; the way back is the source sending it again.
    ("custom_source/writer.py", "Writer._delete_record"): "delete_single_record",
    # Containers, groups and entries that never became a record: the trash holds none of these.
    ("custom_source/graph_writes.py", "remove_nodes"): "delete_nodes_and_edges",
    # Not a delete of the item: it changed type, so the old type's document goes and the record stays.
    ("custom_source/graph_writes.py", "put_item"): "delete_nodes_and_edges",
    # The stand-in for an address that waited for an account, once none of its grants is left. No content.
    ("custom_source/doors.py", "Doors.settle_pen.drop"): "delete_nodes_and_edges",
    # The user node of a person removed for good, once none of their grants is left. No content.
    ("custom_source/doors.py", "Doors.remove.work"): "delete_nodes_and_edges",
}

EXEMPT = {
    **{(module, function): call for module, (function, call) in KB_DELETE_COMPENSATION.items()},
    **CUSTOM_SOURCE_DELETES,
}


def _approved(module: str) -> set[str]:
    return {function for exempt, function in EXEMPT if exempt == module}


def _called_names(module: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(module):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute):
                names.add(func.attr)
            elif isinstance(func, ast.Name):
                names.add(func.id)
    return names


# Every module is parsed once, and both scans below take what they need from that one tree. No prefilter: the
# raw-delete rule also reads string values, which can be split or escaped, so no text test is sound for it.
# One pass over app/connectors/sources is several seconds on an idle core and a multiple of that under load.
pytestmark = pytest.mark.timeout(120)


def _raw_delete_references(tree: ast.AST, approved: "set[str] | frozenset[str]" = frozenset()) -> set[str]:
    """The raw hard deletes a module mentions outside the ``approved`` functions, each named from the module down
    (``Class.method.inner``).

    A mention is a call through an attribute or a bare name, an import, an alias
    (``drop = graph.delete_nodes_and_edges``) or the name as a string (``getattr``), so a call
    that goes round the attribute check is still seen. An approved function's body is left out.
    """
    names: set[str] = set()

    def visit(node: ast.AST, within: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = within
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                inner = f"{within}.{child.name}" if within else child.name
                if inner in approved:
                    continue
            if isinstance(child, ast.Attribute):
                names.add(child.attr)
            elif isinstance(child, ast.Name):
                names.add(child.id)
            elif isinstance(child, ast.alias):
                names.add(child.name)
            elif isinstance(child, ast.Constant) and isinstance(child.value, str):
                names.add(child.value)
            visit(child, inner)

    visit(tree, "")
    return names & RAW_HARD_DELETES


def _scan_modules(files: "tuple[tuple[Path, str], ...]", root: Path) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    calls: dict[str, set[str]] = {}
    raw: dict[str, set[str]] = {}
    for path, text in files:
        module = path.relative_to(root).as_posix()
        parsed = ast.parse(text, filename=str(path))
        calls[module] = _called_names(parsed)
        raw[module] = _raw_delete_references(parsed, _approved(module))
    return calls, raw


@lru_cache(maxsize=1)
def _scan_sources() -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """One pass per process; the tests share it and only read it."""
    return _scan_modules(sources(SOURCES), SOURCES)


def _calls_by_module() -> dict[str, set[str]]:
    return _scan_sources()[0]


def _raw_deletes_by_module() -> dict[str, set[str]]:
    return _scan_sources()[1]


def _function(tree: ast.AST, dotted: str) -> ast.AST:
    """The one function or class ``dotted`` names; a KB exemption gives the bare name of a method."""
    found: list[ast.AST] = []

    def visit(node: ast.AST, within: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = within
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                inner = f"{within}.{child.name}" if within else child.name
                if inner == dotted or inner.endswith(f".{dotted}"):
                    found.append(child)
            visit(child, inner)

    visit(tree, "")
    (only,) = found
    return only


def test_each_exempt_hard_delete_is_in_its_function() -> None:
    for (module, function), call in EXEMPT.items():
        tree = ast.parse((SOURCES / module).read_text(encoding="utf-8"))
        # The exemption is the function's body, so it has to contain the call it exempts, and no other raw delete.
        assert _raw_delete_references(_function(tree, function)) == {call}, (module, function)


@pytest.mark.parametrize("module", sorted({module for module, _ in CUSTOM_SOURCE_DELETES}))
def test_another_raw_delete_in_a_custom_source_module_is_still_found(module: str, tmp_path: Path) -> None:
    planted = tmp_path / module
    planted.parent.mkdir(parents=True)
    text = (SOURCES / module).read_text(encoding="utf-8")
    planted.write_text(text + "\n\nasync def another(tx):\n    await tx.delete_records_recursive([1])\n"
                       "\n\nasync def drop(tx):\n    await tx.delete_record_by_key(1)\n", encoding="utf-8")
    _, raw = _scan_modules(((planted, planted.read_text(encoding="utf-8")),), tmp_path)
    assert raw[module] == {"delete_records_recursive", "delete_record_by_key"}


def test_the_scan_for_raw_deletes_sees_every_way_to_call_one() -> None:
    for source in (
        "async def other(g):\n    await g.delete_nodes_and_edges([1], 'records')\n",
        "from x import delete_nodes_and_edges\nasync def other():\n    await delete_nodes_and_edges([1])\n",
        "async def other(g):\n    drop = g.delete_nodes_and_edges\n    await drop([1])\n",
        "async def other(g):\n    await getattr(g, 'delete_nodes_and_edges')([1])\n",
    ):
        tree = ast.parse(source + "async def approved(g):\n    await g.delete_nodes_and_edges([2])\n")
        assert _raw_delete_references(tree, {"approved"}) == {"delete_nodes_and_edges"}, source
    only_approved = ast.parse("async def approved(g):\n    await g.delete_nodes_and_edges([2])\n")
    assert _raw_delete_references(only_approved, {"approved"}) == set()


def test_the_scan_sees_the_connectors() -> None:
    calls = _calls_by_module()
    users = {module for module, names in calls.items() if names & TRASH_AWARE.keys()}
    # A scan that read nothing would pass every check below.
    assert len(users) >= 25, sorted(users)
    assert "google/drive/team/connector.py" in users and "gitlab/repos.py" in users


def test_only_flag_checking_connectors_call_a_raw_hard_delete() -> None:
    offenders = {
        module: sorted(names)
        for module, names in _raw_deletes_by_module().items()
        if names and module not in FLAG_CHECKING_HARD_DELETERS
    }
    assert offenders == {}, (
        "These connectors remove records without the trash. Use on_record_deleted, "
        "on_records_deleted_cascade or on_records_soft_deleted, or read ENABLE_SOFT_DELETE "
        f"and send the same set to the trash: {offenders}"
    )


def test_the_flag_checking_connectors_send_to_the_trash() -> None:
    calls = _calls_by_module()
    for module in FLAG_CHECKING_HARD_DELETERS:
        assert {"is_soft_delete_enabled", "on_records_soft_deleted"} <= calls[module], module


def test_every_entry_point_a_connector_uses_is_driven_end_to_end() -> None:
    from tests.integration.test_soft_delete_checklist_e2e import CONNECTOR_DELETES

    driven = {case.entry for case in CONNECTOR_DELETES}
    used: dict[str, list[str]] = defaultdict(list)
    for module, names in _calls_by_module().items():
        for name in names & TRASH_AWARE.keys():
            used[TRASH_AWARE[name]].append(module)
    missing = {entry: modules for entry, modules in used.items() if entry not in driven}
    assert missing == {}, missing


def test_the_only_whole_connector_delete_is_the_collection_delete() -> None:
    whole = {
        module: names & {"delete_connector_instance"}
        for module, names in _calls_by_module().items()
        if "delete_connector_instance" in names
    }
    assert whole == KB_DELETE


# Forms of a raw delete the old scan saw: all must be seen, with no text prefilter in the way.
_RAW_FORMS = {
    "attr": "async def f(g):\n    await g.delete_nodes_and_edges([1])\n",
    "fullwidth_attr": "async def f(g):\n    await g.\uff44elete_record_by_key(1)\n",
    "getattr_plain": "async def f(g):\n    await getattr(g, 'delete_record_by_key')('k')\n",
    "getattr_concat": "async def f(g):\n    await getattr(g, 'delete_record' '_by_key')('k')\n",
    "getattr_concat_parens": "async def f(g):\n    await getattr(g, ('delete_'\n    'single_record'))(1)\n",
    "getattr_hex_escape": "async def f(g):\n    await getattr(g, 'delete_record_by_ke\\x79')('k')\n",
    "getattr_oct_escape": "async def f(g):\n    await getattr(g, 'delete_record_by_ke\\171')('k')\n",
    "getattr_unicode_escape": "async def f(g):\n    await getattr(g, 'delete_record_by_ke\\u0079')('k')\n",
    "getattr_named_escape": "async def f(g):\n    await getattr(g, 'delete_record_by_key\\N{LOW LINE}'[:-1])('k')\n",
    "import_alias": "from x import delete_nodes_and_edges as d\n",
}
_EXPECTED_RAW = {
    "attr": {"delete_nodes_and_edges"},
    "fullwidth_attr": {"delete_record_by_key"},
    "getattr_plain": {"delete_record_by_key"},
    "getattr_concat": {"delete_record_by_key"},
    "getattr_concat_parens": {"delete_single_record"},
    "getattr_hex_escape": {"delete_record_by_key"},
    "getattr_oct_escape": {"delete_record_by_key"},
    "getattr_unicode_escape": {"delete_record_by_key"},
    "getattr_named_escape": set(),  # a slice of a longer string is not the name; the old scan agreed
    "import_alias": {"delete_nodes_and_edges"},
}


def _old_raw(text: str) -> set[str]:
    return _raw_delete_references(ast.parse(text))


@pytest.mark.parametrize("form", sorted(_RAW_FORMS))
def test_the_module_scan_finds_every_planted_raw_delete_form_as_the_old_scan_did(tmp_path: Path, form: str) -> None:
    (tmp_path / "bad").mkdir()
    (tmp_path / "bad" / "connector.py").write_text(_RAW_FORMS[form], encoding="utf-8")
    (tmp_path / "good.py").write_text("async def f(p):\n    await p.on_record_deleted(1)\n", encoding="utf-8")
    calls, raw = _scan_modules(sources(tmp_path), tmp_path)
    assert raw == {"bad/connector.py": _old_raw(_RAW_FORMS[form]), "good.py": set()}
    assert raw["bad/connector.py"] == _EXPECTED_RAW[form]
    assert "on_record_deleted" in calls["good.py"]
