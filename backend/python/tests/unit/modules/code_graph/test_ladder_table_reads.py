"""S2 item 1: the resolution ladder reads its tables with ``t[key]`` (``None`` for absent), never ``.get`` / ``in``.

A table (``SpillDict`` and its kin, or the in-memory ``Table``) answers ``t[key]`` at C speed on a hit and on a remembered
absence; ``.get`` and ``in`` are a Python call each. One ``index.rows.get(x)`` in a hot loop costs what the tier saved, so
the ladder modules are held to the idiom by walking their syntax trees. ``setdefault`` and ``pop`` are writes: the scan may
use them (listed below), a resolution never should.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[4] / "app" / "modules" / "code_graph"
LADDER = ["edge_builder.py", "partitioned_build.py", "import_resolution.py", "symbol_index.py",
          *sorted(f"resolvers/{p.name}" for p in (ROOT / "resolvers").glob("*.py"))]

# The tables of the symbol index, and the other holders the build keeps in its scratch store.
TABLES = {"rows", "file_by_block", "record_by_block", "family_by_block", "file_by_record", "record_by_file",
          "type_table_by_record", "macro_table_by_record", "names_by_record", "referenced_names_by_record",
          "blocks_by_record", "by_name", "method_index", "explicit_impls", "declared_types",
          "_by_record_name", "_modules_by_suffix", "_packages_by_suffix", "_jvm_by_suffix", "_table", "_current", "_plain"}

# (file, function) pairs allowed to ``setdefault`` / ``pop`` on a table, and why. Reads (``.get``, ``in``) are never allowed.
ALLOWED: dict[tuple[str, str], str] = {
    ("symbol_index.py", "_add"): "the scan records the first record of a path and the first path of a record",
    ("symbol_index.py", "add"): "the in-memory owner -> methods list is appended to as methods are scanned",
    ("symbol_index.py", "_add_type"): "a definition retires the forward declarations that stood for it",
    ("edge_builder.py", "__init__"): "an in-memory builder fills (record, name) -> blocks once, from the rows",
}


def _aliases(fn: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) \
                and isinstance(node.value, ast.Attribute) and node.value.attr in TABLES:
            names.add(node.targets[0].id)
    return names


def table_reads_by_method(source: str, filename: str = "<src>") -> list[str]:
    """``file:line function: text`` for every ``.get`` / ``setdefault`` / ``pop`` call and ``in`` test on a table."""
    tree = ast.parse(source)
    found: list[str] = []
    for fn in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
        names = _aliases(fn)

        def is_table(node: ast.AST, names: set[str] = names) -> bool:
            # ``crates.by_name`` is the Rust crate map, a plain dict that merely shares a name with the index's table
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "crates":
                return False
            return (isinstance(node, ast.Attribute) and node.attr in TABLES) or (isinstance(node, ast.Name) and node.id in names)

        for node in ast.walk(fn):
            hit = False
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and is_table(node.func.value):
                method = node.func.attr
                hit = method == "get" or (method in ("setdefault", "pop") and (filename, fn.name) not in ALLOWED)
            elif isinstance(node, ast.Compare) and any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops) \
                    and any(is_table(c) for c in node.comparators):
                hit = True
            if hit:
                found.append(f"{filename}:{node.lineno} {fn.name}: {ast.get_source_segment(source, node)}")
    return sorted(set(found))


@pytest.mark.parametrize("module", LADDER)
def test_the_ladder_reads_its_tables_by_subscript(module) -> None:
    hits = table_reads_by_method((ROOT / module).read_text(), module)
    assert not hits, "read a table with t[key] (None is absent), not .get / in:\n" + "\n".join(hits)


def test_the_check_finds_a_get_on_a_table() -> None:
    """The control: the same walk fails on one ``index.rows.get(x)`` slipped into the real ladder."""
    source = (ROOT / "edge_builder.py").read_text()
    marker = "    def _resolve_module_qualified_call("
    assert marker in source
    broken = source.replace(marker, "    def _probe(self, x):\n        return self.index.rows.get(x)\n\n" + marker, 1)
    assert any("_probe" in hit for hit in table_reads_by_method(broken, "edge_builder.py"))
    for slipped in ("self.index.by_name.get(x, [])", "x in self.index.family_by_block", "x not in index.rows",
                    "self.index.method_index.setdefault(x, 1)", "self.index.declared_types.pop(x)"):
        assert table_reads_by_method(f"def f(self, x, index):\n    return {slipped}\n"), slipped
    local = "def f(self, x):\n    rows = self.index.rows\n    return rows.get(x)\n"
    assert table_reads_by_method(local), "an alias of a table is a table"
    assert not table_reads_by_method("def f(d, x):\n    return d.get(x)\n"), "a plain dict is not held to it"
