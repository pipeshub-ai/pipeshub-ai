"""Cross-language binding edges (CG13), from the words and facts ``parsers/code_parser/bindings.py`` puts on blocks.

- ``BINDS impl -> declaration`` (direction as OVERRIDES: concrete -> declared): a JNI C/C++ function to its Java
  ``native`` method, a pybind11/nanobind-registered C++ function or class to its ``.pyi`` stub definition.
- ``CALLS site -> impl`` with ``binding`` set: a Python call into an extension module the repo builds (an
  unresolved import of ``example`` whose ``example.add`` a ``PYBIND11_MODULE(example, m)`` registers).

Every such edge is INFERRED (``resolution: "binding"``; the key it matched is its ``context``). A key with
implementations, or declarations, in more than one file links nothing (counted in ``bindings_ambiguous``): an
ambiguous name is not guessed.

The table is built once per symbol index from the files whose ``referencedNames`` carry a ``=bind:`` key
(``block_projection``), which the index notes as it is built: never a scan of every block or every file's names.
"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import RecordRelations
from app.modules.code_graph.guards import lang_family
from app.modules.code_graph.symbol_index import BIND_REF
from app.modules.parsers.code_parser.bindings import (
    BINDS_MARK,
    BOUND_MARK,
    binding_key_of,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from app.modules.code_graph.edge_builder import ExternalRef, _Builder
    from app.modules.code_graph.symbol_index import SymbolIndex

__all__ = ["BIND_REF", "BIND_TARGET", "RESOLUTION_BINDING", "binding_refs", "changed_bindings", "link_bindings", "link_call",
           "link_module_member", "registration_partners"]

RESOLUTION_BINDING = "binding"
# BIND_REF (symbol_index): a file's referencedNames entry for a binding key it holds (block_projection), and the
# changedNames entry a change to one gives: the files at the key's other end are re-resolved.
_BINDS = RecordRelations.BINDS.value
_CALLS = RecordRelations.CALLS.value
_INFERRED = "INFERRED"
_C = "c"
_PY = "py"
_TABLE = "_binding_table"


class _Table:
    def __init__(self) -> None:
        self.impls: dict[str, set[str]] = {}
        self.decls: dict[str, set[str]] = {}


def _one_file(builder: _Builder, blocks: set[str]) -> bool:
    return len({builder.index.record_by_block[b] for b in blocks}) == 1


def _resolve_target(builder: _Builder, block_id: str, fact: dict) -> str | None:
    """What `&add` / `&Pet::bark` in a registration names, by the C++ call rules from the registration's file."""
    index = builder.index
    record_id = index.record_by_block[block_id] or ""
    result = builder.result
    counts = (result.unresolved, result.ambiguous_skipped, result.external_refs)
    try:
        target, _confidence, _resolution = builder._resolve_direct(
            fact.get("toName") or "", index.file_by_record[record_id] or "", _C, _CALLS,
            fact.get("qualifiedPrefix"), caller=block_id, line=fact.get("line"))
    finally:
        result.unresolved, result.ambiguous_skipped, result.external_refs = counts
    return target if target and index.family_by_block[target] == _C else None


def _table(builder: _Builder) -> _Table:
    index = builder.index
    table = index.__dict__.get(_TABLE)
    if table is not None:
        return table
    table = _Table()
    resolving = builder.resolving
    builder.resolving = None    # the table is the repo's, read by no one record
    try:
        for record_id in sorted(index.binding_records):
            for block_id in index.blocks_by_record[record_id] or ():
                row = index.rows[block_id]
                for word in row.modifiers or ():
                    if word.startswith(BINDS_MARK):
                        table.impls.setdefault(word[len(BINDS_MARK):], set()).add(block_id)
                    elif word.startswith(BOUND_MARK):
                        table.decls.setdefault(word[len(BOUND_MARK):], set()).add(block_id)
                for fact in row.pending_edges or ():
                    key = fact.get("context")
                    if fact.get("relation") == _BINDS and isinstance(key, str) \
                            and (target := _resolve_target(builder, block_id, fact)):
                        table.impls.setdefault(key, set()).add(target)
    finally:
        builder.resolving = resolving
    index.__dict__[_TABLE] = table
    return table


def _count(builder: _Builder, key: str) -> None:
    kinds = builder.result.binding_edges
    kind = key.partition(":")[0]
    kinds[kind] = kinds.get(kind, 0) + 1


def link_bindings(builder: _Builder, records: set[str]) -> None:
    """BINDS from each implementation in *records* to its declaration (the edge is the implementation's file's)."""
    table = _table(builder)
    if not table.impls or not table.decls:
        return
    index = builder.index
    for key in sorted(table.impls.keys() & table.decls.keys()):
        impls, decls = table.impls[key], table.decls[key]
        mine = sorted(b for b in impls if index.record_by_block[b] in records)
        if not mine:
            continue
        if not _one_file(builder, impls) or not _one_file(builder, decls):
            builder.result.bindings_ambiguous += 1
            continue
        for impl in mine:
            for decl in sorted(decls):
                builder._add_edge(builder._block_key(impl), builder._block_key(decl), _BINDS,
                                  confidence=_INFERRED, line=None, resolution=RESOLUTION_BINDING, context=key)
                _count(builder, key)


def _call_keys(ref: ExternalRef) -> list[str]:
    """`import example as ex; ex.add()` -> ExternalRef("example", "add") -> `py:example.add`. The module is the
    extension's own name, the import's last segment (`import pkg._core`); `from pkg import _core; _core.add()`
    names it as the reference's first segment. A module reached through a package (`pkg._core`, `pkg` + `_core.add`)
    is the repo's only when the package is (``ref.inside``): `numpy.linalg` or `torch._C` of a library is not the
    repo's own `linalg`/`_C`."""
    specifier = ref.inside or ref.specifier
    if not ref.name or not specifier:
        return []
    keys = [f"{_PY}:{specifier.rpartition('.')[2]}.{ref.name}"] if ref.inside or "." not in specifier else []
    if "." in ref.name and ref.inside:
        keys.append(f"{_PY}:{ref.name}")
    return keys


def link_call(builder: _Builder, block_id: str, ref: ExternalRef, fact: dict[str, Any] | None) -> bool:
    """A Python call left on a library: a binding CALLS edge when the library is an extension module this repo
    registers one implementation for. True when linked."""
    index = builder.index
    if index.family_by_block[block_id] != _PY:
        return False
    table = _table(builder)
    if not table.impls:
        return False
    for key in _call_keys(ref):
        impls = table.impls.get(key)
        if not impls:
            continue
        if len(impls) > 1:
            builder.result.bindings_ambiguous += 1
            return False
        impl, = impls
        source = builder._source_key(block_id, fact) if fact else builder._block_key(block_id)
        builder._add_edge(source, builder._block_key(impl), _CALLS, confidence=_INFERRED,
                          line=fact.get("line") if fact else None, resolution=RESOLUTION_BINDING, context=key)
        _count(builder, key)
        return True
    return False


def link_module_member(builder: _Builder, block_id: str, fact: dict[str, Any], record_id: str) -> bool:
    """A Python member call on a module of a repo package that has no source file (an extension module), which the
    build would count unresolved: `from pkg import _core; _core.add()` / `from . import _core` (a name the package's
    `__init__.py` does not define) and `import pkg._core; pkg._core.add()` (an in-repo specifier no file holds).
    Both name a package of this repo, so the in-repo check holds by construction. True when linked."""
    # edge_builder imports this module, so its ExternalRef is read at call time.
    from app.modules.code_graph.edge_builder import ExternalRef

    # `def run(_core: IOBase): _core.close()` / `_core = open(p)`: a typed or assigned local hides the imported module.
    if builder.index.family_by_block[block_id] != _PY or fact.get("receiverType") or fact.get("headType"):
        return False
    call_file = builder.index.file_by_record[record_id] or ""
    prefix = fact.get("qualifiedPrefix") or fact.get("receiver") or ""
    name = fact.get("toName") or ""
    module = builder.module_bindings.get(call_file, {}).get(prefix)
    if isinstance(module, ExternalRef):
        ref = module.member(name)
    elif imported := builder.value_imports.get(call_file, {}).get(prefix):
        ref = ExternalRef("", name, imported[1])   # inside = the module's own name: key `py:_core.add`
    else:
        return False
    return bool(ref.inside) and link_call(builder, block_id, ref, fact)


# The changedNames entry naming a registration's C++ target (`&add`) that was added or removed: the files defining it
# own the BINDS edges of that target, and are re-resolved.
BIND_TARGET = "=bindto:"


def _decoded(value: Any) -> Any:  # noqa: ANN401 -- a stored list, or its JSON (Neo4j)
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _keys_of_row(modifiers: Any, facts: Any) -> set[tuple[str, str | None, str | None]]:  # noqa: ANN401
    """(key, registration target or None, its qualifier) of one block: its binding words and BINDS facts. The
    qualifier is part of the identity: `&A::f` retargeted to `&B::f` is a change."""
    out: set[tuple[str, str | None, str | None]] = set()
    for word in _decoded(modifiers) or ():
        if isinstance(word, str) and (key := binding_key_of(word)):
            out.add((key, None, None))
    for fact in _decoded(facts) or ():
        if isinstance(fact, dict) and fact.get("relation") == _BINDS and isinstance(fact.get("context"), str):
            out.add((fact["context"], fact.get("toName"), fact.get("qualifiedPrefix")))
    return out


def binding_refs(modifiers: Any, facts: Any) -> set[str]:  # noqa: ANN401
    """The referencedNames entries of one block: ``=bind:<key>`` per key it holds."""
    return {BIND_REF + key for key, _, _ in _keys_of_row(modifiers, facts)}


def changed_bindings(before: Iterable[dict[str, Any]], after: Iterable[dict[str, Any]]) -> set[str]:
    """changedNames for binding keys a file gained or lost (a `native` added, a `m.def` renamed): the key (the other
    end's files reference it), a Python key's last name (its callers reference that), a registration's target."""
    def keys(rows: Iterable[dict[str, Any]]) -> set[tuple[str, str | None, str | None]]:
        return {k for row in rows for k in _keys_of_row(row.get("modifiers"), row.get("pendingEdges"))}

    out: set[str] = set()
    for key, target, _qualifier in keys(before) ^ keys(after):
        out.add(BIND_REF + key)
        if key.startswith(f"{_PY}:"):
            out.add(key.rpartition(".")[2])
        if target:
            out.add(BIND_TARGET + target)
    return out


def registration_partners(index: SymbolIndex, selected: set[str], changed_names: Iterable[str]) -> set[str]:
    """The C/C++ files defining a registration target of *selected* files, or one a touched file added or removed:
    they own its BINDS edges; and the Python files calling a registration whose target a touched file defined or
    dropped. By name, so a few same-named files more than needed, never fewer."""
    changed = set(changed_names)
    names = {n[len(BIND_TARGET):] for n in changed if n.startswith(BIND_TARGET)}
    exported: set[str] = set()   # the Python names of registrations whose target gained or lost a definition
    for record_id in selected:
        for block_id in index.blocks_by_record[record_id] or ():
            for fact in index.rows[block_id].pending_edges or ():
                if fact.get("relation") == _BINDS and (target := fact.get("toName")):
                    names.add(target)
                    if target in changed and isinstance(key := fact.get("context"), str):
                        exported.add(key.rpartition(".")[2])
    if not names:
        return set()
    partners = {record_id for record_id, defined in index.names_by_record.items()
                if not names.isdisjoint(defined or ()) and lang_family(None, index.file_by_record[record_id]) == _C}
    if exported:   # `example.add()` callers: a new `f` behind `m.def("add", &f)` is their call's target now
        partners |= {record_id for record_id, refs in index.referenced_names_by_record.items()
                     if record_id not in selected and not exported.isdisjoint(refs or ())
                     and lang_family(None, index.file_by_record[record_id]) == _PY}
    return partners
