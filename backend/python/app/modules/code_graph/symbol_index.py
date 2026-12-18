"""In-memory indexes built from one scan of a repo's blocks, plus its file paths.

The scan is unavoidable -- resolution needs a complete symbol table, and a
partial one produces wrong edges rather than missing ones. Because pendingEdges
live on the same block documents, that single sweep yields the symbol index, the
deferred facts and the per-file type tables together.
"""
from __future__ import annotations

import json
import re
import sys
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from app.modules.code_graph.guards import CALLABLE_KINDS, TYPE_KINDS, lang_family
from app.modules.parsers.code_parser.models import DECLARATION, EXPLICIT

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

__all__ = ["OVERRIDING_KINDS", "BlockRow", "SymbolIndex", "build_symbol_index"]

# The kinds the method index holds, so the only ones OVERRIDES edges are drawn between (edge_builder) and the
# only ones whose override lookup the code-graph tools make.
OVERRIDING_KINDS = frozenset({"method", "constructor"})

_REPEAT = re.compile(r"#\d+(?=\.|$)")
_REPEAT_LAST = re.compile(r"#\d+$")
# Since this parser version a Python `f#n` is an overload stub or setter; before it, `f#n` could be the body the
# name runs (the first definition held the plain name), so older blocks keep binding as they did until re-parsed.
_SHADOWED_SINCE = (2026, 12, 9)


def _version(value: str) -> tuple[int, ...]:
    return tuple(int(p) for p in value.split(".") if p.isdigit())

# A build holds a row per block of the repo, and most blocks have no facts, type table or macro table:
# one shared empty value instead of a new list or dict per row was a fifth of a large repo's index.
# Read-only, so a caller that mutated one would fail instead of changing every row.
_NO_FACTS: tuple[dict, ...] = ()
_NO_TABLE: Mapping[str, Any] = MappingProxyType({})
# modifiers combinations repeat across a repo ("static", "declaration"): one tuple per combination.
# Bounded: C++ modifiers hold type names (`returns:Conn`), so one repo after another would grow it
# for the life of the process; emptied when full, rows keep the tuples they share.
_MODIFIER_SETS: dict[tuple[str, ...], tuple[str, ...]] = {}
_MODIFIER_SETS_MAX = 4096


def _ensure_list(value: object) -> list[dict] | tuple[dict, ...]:
    """Accept a list or a JSON string (Neo4j stores complex props as strings)."""
    if isinstance(value, list):
        return value or _NO_FACTS
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return parsed or _NO_FACTS
        except (json.JSONDecodeError, TypeError):
            pass
    return _NO_FACTS


def _ensure_str_list(value: object) -> tuple[str, ...]:
    if isinstance(value, list):
        return tuple(item for item in value if isinstance(item, str))
    return ()


def _modifiers(value: object) -> tuple[str, ...]:
    found = _ensure_str_list(value)
    if not found:
        return ()
    if found not in _MODIFIER_SETS and len(_MODIFIER_SETS) >= _MODIFIER_SETS_MAX:
        _MODIFIER_SETS.clear()
    return _MODIFIER_SETS.setdefault(found, found)


def _ensure_dict(value: object) -> Mapping[str, Any]:
    if isinstance(value, dict):
        return value or _NO_TABLE
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return parsed or _NO_TABLE
        except (json.JSONDecodeError, TypeError):
            pass
    return _NO_TABLE


def _shared(value: object) -> str | None:
    """One string object for a value every block repeats (a record id, a kind, a language)."""
    return sys.intern(value) if isinstance(value, str) and value else None


# slots: a large repo holds millions of rows, and a __dict__ per row was a fifth of its index.
@dataclass(frozen=True, slots=True)
class BlockRow:
    key: str
    record_id: str
    name: str | None
    kind: str | None
    qualified_name: str | None
    file_path: str | None
    language: str | None
    is_block_group: bool
    parent_block_id: str | None
    pending_edges: list[dict] | tuple[dict, ...]
    type_table: Mapping[str, str]
    # Set on one block per file. The other blocks' facts hold only the resident
    # relations, so this is the complete list of names the file references.
    referenced_names: tuple[str, ...] = ()
    # Block `modifiers` (C/C++: "declaration", "static", "returns:<Class>").
    modifiers: tuple[str, ...] = ()
    # The file-summary block's `macroTable`: C/C++ function-like macro -> [line, names its body calls].
    macro_table: Mapping[str, list] = _NO_TABLE
    type_param_count: int = 0
    # Where the definition starts: a top-level one after an import of the same name rebinds that name.
    start_line: int | None = None
    # The stored Block.externalRefs: the edge build rewrites only the lists that change.
    external_refs: tuple[str, ...] = ()
    # A property / getter (block `isAccessor`): a member value landing on it is a read.
    is_accessor: bool = False
    # lang_family(language, file_path), worked out once per row.
    family: str | None = None
    # The PARSER_VERSION the block was projected under ("" when unstamped).
    parser_version: str = ""

    @staticmethod
    def from_doc(doc: dict[str, Any], paths: dict[str, str]) -> "BlockRow":
        """``paths`` maps recordId -> file path.

        The path lives on the record, not the block: a directory rename moves
        every file and changes no symbol, so storing it per block would mean ~30
        stale copies per file.
        """
        record_id = _shared(doc.get("recordId")) or ""
        file_path = paths.get(record_id) or None
        language = _shared(doc.get("language"))
        return BlockRow(
            key=doc.get("_key") or doc.get("id") or "",
            record_id=record_id,
            name=doc.get("name"),
            kind=_shared(doc.get("kind")),
            qualified_name=doc.get("qualifiedName"),
            file_path=file_path,
            language=language,
            is_block_group=bool(doc.get("isBlockGroup")),
            parent_block_id=doc.get("parentBlockId"),
            pending_edges=_ensure_list(doc.get("pendingEdges")),
            type_table=_ensure_dict(doc.get("typeTable")),
            referenced_names=_ensure_str_list(doc.get("referencedNames")),
            modifiers=_modifiers(doc.get("modifiers")),
            macro_table=_ensure_dict(doc.get("macroTable")),
            type_param_count=doc.get("typeParamCount") or 0,
            start_line=doc.get("startLine") if isinstance(doc.get("startLine"), int) else None,
            external_refs=_ensure_str_list(doc.get("externalRefs")),
            is_accessor=bool(doc.get("isAccessor")),
            family=lang_family(language, file_path) or None,
            # One string per version, not per block.
            parser_version=sys.intern(str(doc.get("parserVersion") or "")),
        )


class _RowField(Mapping[str, str]):
    """block key -> one field of its row, read off the row: a dict per field repeated what every row holds,
    three more entries per block of the repo."""

    __slots__ = ("_field", "_rows")

    def __init__(self, rows: dict[str, BlockRow], field_name: str) -> None:
        self._rows = rows
        self._field = field_name

    def __getitem__(self, key: str) -> str:
        row = self._rows.get(key)
        value = getattr(row, self._field) if row is not None else None
        if value is None:
            raise KeyError(key)
        return value

    def get(self, key: str, default: object = None) -> object:
        row = self._rows.get(key)
        value = getattr(row, self._field) if row is not None else None
        return default if value is None else value

    def __contains__(self, key: object) -> bool:
        return self.get(key) is not None  # type: ignore[arg-type]

    def __iter__(self) -> Iterator[str]:
        return (key for key, row in self._rows.items() if getattr(row, self._field) is not None)

    def __len__(self) -> int:
        return sum(1 for _ in self)


@dataclass
class SymbolIndex:
    """Every lookup the resolution ladder performs."""

    by_name: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    rows: dict[str, BlockRow] = field(default_factory=dict)
    # Views over `rows`, not dicts of their own.
    file_by_block: Mapping[str, str] = field(init=False)
    record_by_block: Mapping[str, str] = field(init=False)
    family_by_block: Mapping[str, str] = field(init=False)
    callable_blocks: set[str] = field(default_factory=set)
    type_blocks: set[str] = field(default_factory=set)
    # (parent_block_id, method_name) -> block key. Derived from parentBlockId +
    # kind rather than re-reading the METHOD edges, which saves a query.
    method_index: dict[tuple[str, str], str] = field(default_factory=dict)
    # Explicit interface implementations (block key -> the interface's name), kept out of method_index.
    explicit_impls: dict[str, str] = field(default_factory=dict)
    blocks_by_record: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    file_by_record: dict[str, str] = field(default_factory=dict)
    record_by_file: dict[str, str] = field(default_factory=dict)
    type_table_by_record: dict[str, dict[str, str]] = field(default_factory=dict)
    macro_table_by_record: dict[str, dict[str, list]] = field(default_factory=dict)
    names_by_record: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    # Names each file references: its `referencedNames` list plus the names in
    # whatever facts its blocks carry, so a node projected before the residue
    # change (full facts, no list) is covered the same way. A file with a list
    # holds that tuple itself: a set copy of every file's list was the largest
    # part of a large repo's index after the rows.
    referenced_names_by_record: dict[str, set[str] | tuple[str, ...]] = field(default_factory=dict)
    # Qualified paths of the types defined so far, and the forward declarations standing in for undefined ones.
    defined_types: set[str] = field(default_factory=set)
    declared_types: dict[str, list[str]] = field(default_factory=dict)
    # C/C++ per-file lookups memoized for one build (resolvers/c_family.py): same-stem sources, and the files seen.
    c_paired: dict[str, list[str]] = field(default_factory=dict)
    c_visible: dict[str, set[str]] = field(default_factory=dict)
    # A Python name's other definitions in its file (`f#2`: an `@overload` stub, a property setter, a definition
    # rebound later): the parser gives the plain name to the one the name is bound to, so nothing binds to these.
    shadowed: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.file_by_block = _RowField(self.rows, "file_path")
        self.record_by_block = _RowField(self.rows, "record_id")
        self.family_by_block = _RowField(self.rows, "family")

    def candidates(self, name: str) -> list[str]:
        return self.by_name.get(name, [])

    def add_docs(self, docs: Iterable[dict[str, Any]], paths: dict[str, str],
                 referenced_names: dict[str, tuple[str, ...]]) -> None:
        """Index block docs; called once per scanned page, so no full list is kept (SC-1)."""
        for doc in docs:
            row = BlockRow.from_doc(doc, paths)
            if row.key:
                self._add(row, referenced_names.get(row.record_id))

    def _add(self, row: BlockRow, file_refs: tuple[str, ...] | None) -> None:
        self.rows[row.key] = row
        self.blocks_by_record[row.record_id].append(row.key)
        if row.file_path:
            self.file_by_record.setdefault(row.record_id, row.file_path)
            self.record_by_file.setdefault(row.file_path, row.record_id)
        if row.type_table:
            self.type_table_by_record[row.record_id] = row.type_table
        if row.macro_table:
            self.macro_table_by_record[row.record_id] = row.macro_table

        # referencedNames comes from codeFiles (passed in referenced_names).
        # Fallback to block's resident facts for nodes projected before the
        # move, or for files that lack a codeFiles entry (uploaded .py).
        if file_refs:
            self.referenced_names_by_record[row.record_id] = file_refs
        else:
            ref_set = self.referenced_names_by_record.setdefault(row.record_id, set())
            ref_set.update(row.referenced_names)
            ref_set.update(
                name for name in (fact.get("toName") for fact in row.pending_edges)
                if isinstance(name, str) and name
            )

        if row.name:
            self.names_by_record[row.record_id].add(row.name)
        if (row.family == "py" and _REPEAT_LAST.search(row.qualified_name or "")
                and _version(row.parser_version) >= _SHADOWED_SINCE):
            self.shadowed.add(row.key)
        elif row.name:
            self.by_name[row.name].append(row.key)
            if row.parent_block_id and row.kind in OVERRIDING_KINDS:
                explicit = next((m[len(EXPLICIT):] for m in row.modifiers if m.startswith(EXPLICIT)), None)
                if explicit:
                    # `Task IHandler.Handle(..)` is IHandler.Handle's implementation, never `Handle` of its type.
                    self.explicit_impls[row.key] = explicit
                else:
                    # Overloads share (owner, name): a body holds it (a TS overload's implementation, not its
                    # signatures), then the first declared -- never the last the key-ordered scan met, which follows
                    # the record id's hash and so differs between two indexings of one repo.
                    method = (row.parent_block_id, row.name)
                    held = self.method_index.get(method)
                    if held is None or _overload_order(row) < _overload_order(self.rows[held]):
                        self.method_index[method] = row.key
        if row.kind in CALLABLE_KINDS:
            self.callable_blocks.add(row.key)
        elif row.kind in TYPE_KINDS:
            self._add_type(row)

    def sort(self) -> None:
        """Put the lists a lookup takes the first of, or folds in order, in source order once the scan is done.

        The scan runs in `_key` order, a hash of the record id, so without this a tie (two same-named candidates,
        two imports binding one name) went to whichever block hashed first, and a repo indexed again under new
        record ids got different edges.
        """
        order = {key: _source_order(row) for key, row in self.rows.items()}
        for lists in (self.by_name.values(), self.blocks_by_record.values(), self.declared_types.values()):
            for keys in lists:
                keys.sort(key=order.__getitem__)

    def _add_type(self, row: BlockRow) -> None:
        """A C++ forward declaration (`class Conn;`) is a type only while no definition of the same qualified name is
        indexed: a definition is never second to it, and one tree-sitter misparsed (abseil's attribute macros on
        `class Mutex`) leaves the declaration to stand for it. Order-independent, as the scan is paged."""
        path = _REPEAT.sub("", (row.qualified_name or "").partition(":")[2])
        if DECLARATION not in row.modifiers:
            self.type_blocks.add(row.key)
            self.defined_types.add(path)
            self.type_blocks.difference_update(self.declared_types.pop(path, ()))
        elif path not in self.defined_types:
            self.type_blocks.add(row.key)
            self.declared_types.setdefault(path, []).append(row.key)


def _source_order(row: BlockRow) -> tuple[str, int, str, str]:
    """File, line, qualified name (`f`, then `f#2`, for two on one line), key: a block's place in the source,
    whatever order it was scanned in."""
    return (row.file_path or "", row.start_line if row.start_line is not None else -1, row.qualified_name or "",
            row.key)


def _overload_order(row: BlockRow) -> tuple[bool, tuple[str, int, str, str]]:
    return DECLARATION in row.modifiers, _source_order(row)


def build_symbol_index(
    docs: Iterable[dict[str, Any]],
    paths: dict[str, str] | None = None,
    referenced_names: dict[str, tuple[str, ...]] | None = None,
) -> SymbolIndex:
    index = SymbolIndex()
    index.add_docs(docs, paths or {}, referenced_names or {})
    index.sort()
    return index
