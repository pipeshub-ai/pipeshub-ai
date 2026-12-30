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
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.modules.code_graph.guards import CALLABLE_KINDS, TYPE_KINDS, lang_family
from app.modules.code_graph.symbol_store import Table
from app.modules.parsers.code_parser.models import DECLARATION, EXPLICIT

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

__all__ = ["BIND_REF", "OVERRIDING_KINDS", "BlockRow", "SymbolIndex", "build_symbol_index"]

# The kinds the method index holds, so the only ones OVERRIDES edges are drawn between (edge_builder) and the
# only ones whose override lookup the code-graph tools make.
OVERRIDING_KINDS = frozenset({"method", "constructor"})

# A file's referencedNames entry for a binding key it holds (code_graph/bindings.py).
BIND_REF = "=bind:"
_CAND_CACHE_ITEMS = 200_000     # decoded candidate lists kept at once (items)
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


class _EmptyTable(Mapping[str, Any]):
    """The one read-only empty table every row without one shares. A class of its own, not a ``MappingProxyType``,
    because a spilled index pickles its rows: this one is pickled as the shared instance."""

    __slots__ = ()

    def __getitem__(self, key: str) -> Any:  # noqa: ANN401
        raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        return iter(())

    def __len__(self) -> int:
        return 0

    def __hash__(self) -> int:       # hashable, so a dataclass takes it as a field default
        return 0

    def __reduce__(self) -> tuple:
        return (_empty_table, ())


_NO_TABLE: Mapping[str, Any] = _EmptyTable()


def _empty_table() -> Mapping[str, Any]:
    return _NO_TABLE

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
    three more entries per block of the repo. Answers as a ``Table`` does: ``None`` for a block it does not hold."""

    __slots__ = ("_field", "_rows")

    def __init__(self, rows: dict[str, BlockRow], field_name: str) -> None:
        self._rows = rows
        self._field = field_name

    def __getitem__(self, key: str) -> str | None:
        row = self._rows.get(key)
        return getattr(row, self._field) if row is not None else None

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


class Cand(str):
    """A candidate block key that carries what the ladder's filters read about it , so a candidate the filters
    reject is never loaded: its family, its kind, whether it is a constructor, whether it is a forward declaration. It is the
    key (a ``str``), so every site that takes a block key takes it unchanged."""

    __slots__ = ("family", "kind", "ctor", "decl")
    family: str | None
    kind: str | None
    ctor: bool
    decl: bool

    def __new__(cls, key: str, family: str | None, kind: str | None, ctor: bool, decl: bool) -> "Cand":  # noqa: FBT001
        self = super().__new__(cls, key)
        self.family, self.kind, self.ctor, self.decl = family, kind, ctor, decl
        return self

    def __reduce__(self) -> tuple:
        return (str, (str(self),))       # stored or copied, it is the key and nothing more


_SEP = "\x1f"


def is_constructor_row(row: "BlockRow") -> bool:
    """A method named for its type (Java, C#, C++, Kotlin): the call names the type."""
    if row.kind not in ("method", "constructor") or not row.qualified_name:
        return False
    path = row.qualified_name.partition(":")[2].split(".")
    return len(path) >= 2 and path[-2] == row.name


def encode_candidate(row: "BlockRow", family: str | None) -> str:
    return _SEP.join((row.key, family or "", row.kind or "", "1" if is_constructor_row(row) else "0",
                      "1" if DECLARATION in row.modifiers else "0"))


def decode_candidate(item: str) -> Cand:
    key, family, kind, ctor, decl = item.split(_SEP)
    return Cand(key, family or None, kind or None, ctor == "1", decl == "1")


class KindFlag:
    """``block in view``: whether the block's row says it is callable (``callable_blocks``) or a type (``type_blocks``).

    A spilled index keeps no table for either: both are functions of the row (its kind and, for a C++ forward declaration,
    whether a definition of the same qualified name exists), so the answer comes with the row the ladder reads anyway.
    """

    def __init__(self, index: "SymbolIndex", callable_flag: bool) -> None:  # noqa: FBT001
        self._index, self._callable = index, callable_flag

    def __iter__(self):  # noqa: ANN204 -- one pass over the rows, for the rare caller that wants the members
        for key, row in self._index.rows.items():
            if self._member(row):
                yield key

    # Lookups answered from a candidate that carried its kind, and lookups that had to read the row (a plain key): the second
    # is the cost item 2 exists to remove, counted so a test can hold it down.
    answered_by_candidate = 0
    answered_by_row = 0

    def __contains__(self, block: object) -> bool:
        if block.__class__ is Cand:                  # the candidate list carried the kind: no row is read
            KindFlag.answered_by_candidate += 1
            kind = block.kind
            if self._callable:
                return kind in CALLABLE_KINDS
            if kind in CALLABLE_KINDS or kind not in TYPE_KINDS:
                return False
            if not block.decl:
                return True
        else:
            KindFlag.answered_by_row += 1
        row = self._index.rows[block]
        return row is not None and self._member(row)

    def _member(self, row: "BlockRow") -> bool:
        kind = row.kind
        if self._callable:
            return kind in CALLABLE_KINDS
        if kind in CALLABLE_KINDS or kind not in TYPE_KINDS:
            return False
        if DECLARATION not in row.modifiers:
            return True
        # A forward declaration is a type only while no definition of the same qualified name is indexed.
        return _REPEAT.sub("", (row.qualified_name or "").partition(":")[2]) not in self._index.defined_types


class MethodsByOwner:
    """Owner block -> [(method name, block key)], in memory or (``spilled``) as one store row per method."""

    def __init__(self, table: Any = None, current: Any = None) -> None:  # noqa: ANN401
        self._table = table
        self._plain: dict[str, list[tuple[str, str]]] = Table()
        # ``method_index``: where two methods of an owner share a name (overloads) it keeps the last one, and so must this.
        self._current = current

    def add(self, owner: str, name: str, key: str) -> None:
        if self._table is not None:
            self._table.append(owner, f"{name}\x1f{key}")
        else:
            self._plain.setdefault(owner, []).append((name, key))

    def of(self, owner: str) -> list[tuple[str, str]]:
        if self._table is None:
            items = (self._plain[owner] or [])
        else:
            items = [tuple(item.split("\x1f", 1)) for item in (self._table[owner] or ())]
        if self._current is None:
            return items
        seen: set[tuple[str, str]] = set()
        out = []
        for name, key in items:
            if (name, key) not in seen and self._current[(owner, name)] == key:
                seen.add((name, key))
                out.append((name, key))
        return out


@dataclass
class SymbolIndex:
    """Every lookup the resolution ladder performs."""

    by_name: dict[str, list[str]] = field(default_factory=Table)
    rows: dict[str, BlockRow] = field(default_factory=Table)
    # In memory these are views over `rows`, not dicts of their own (``__post_init__``); a spilled index keeps
    # them as tables, so that answering one reads a small value and not the block's whole row from disk.
    file_by_block: Mapping[str, str] | None = None
    record_by_block: Mapping[str, str] | None = None
    family_by_block: Mapping[str, str] | None = None
    callable_blocks: set[str] = field(default_factory=set)
    type_blocks: set[str] = field(default_factory=set)
    # (parent_block_id, method_name) -> block key. Derived from parentBlockId +
    # kind rather than re-reading the METHOD edges, which saves a query.
    method_index: dict[tuple[str, str], str] = field(default_factory=Table)
    # owner block -> its methods (name, block key): what OVERRIDES linking reads for the owners a unit resolves, so it
    # never walks every method of the repo.
    methods_by_owner: MethodsByOwner = field(default_factory=MethodsByOwner)
    # Explicit interface implementations (block key -> the interface's name), kept out of method_index.
    explicit_impls: dict[str, str] = field(default_factory=Table)
    blocks_by_record: dict[str, list[str]] = field(default_factory=Table)
    file_by_record: dict[str, str] = field(default_factory=Table)
    record_by_file: dict[str, str] = field(default_factory=Table)
    type_table_by_record: dict[str, dict[str, str]] = field(default_factory=Table)
    macro_table_by_record: dict[str, dict[str, list]] = field(default_factory=Table)
    names_by_record: dict[str, set[str]] = field(default_factory=Table)
    # Names each file references: its `referencedNames` list plus the names in
    # whatever facts its blocks carry, so a node projected before the residue
    # change (full facts, no list) is covered the same way. In memory, a file with a list holds that tuple
    # itself: a set copy of every file's list was the largest part of a large repo's index after the rows.
    referenced_names_by_record: dict[str, set[str] | tuple[str, ...]] = field(default_factory=Table)
    # Qualified paths of the types defined so far, and the forward declarations standing in for undefined ones.
    defined_types: set[str] = field(default_factory=set)
    declared_types: dict[str, list[str]] = field(default_factory=Table)
    # C/C++ per-file lookups memoized for one build (resolvers/c_family.py): same-stem sources, and the files seen.
    c_paired: dict[str, list[str]] = field(default_factory=dict)
    c_visible: dict[str, set[str]] = field(default_factory=dict)
    # A Python name's other definitions in its file (`f#2`: an `@overload` stub, a property setter, a definition
    # rebound later): the parser gives the plain name to the one the name is bound to, so nothing binds to these.
    shadowed: set[str] = field(default_factory=set)
    # A spilled index keeps, in each ``by_name`` entry, what the filters read about the candidate (``Cand``).
    denormalised: bool = False
    _cands: dict[str, list] = field(default_factory=dict)
    _type_cands: dict[str, list] = field(default_factory=dict)
    _cand_items: int = 0
    _type_items: int = 0
    # While a scanned page is added: the names and references it gives each record, merged into the tables once per record (a record's
    # blocks are spread over the scan, and each merge into a spilled table is a read and a write).
    _staged: dict | None = None
    _refs_done: set = field(default_factory=set)      # records whose codeFiles references were added (they are the same for every block)
    # Records whose codeFiles references carry a binding key (``=bind:``, code_graph/bindings.py): the binding table reads these
    # alone, never every record's references (on a spilled index that read is the whole table).
    binding_records: set[str] = field(default_factory=set)

    @classmethod
    def spilled(cls, store: Any) -> SymbolIndex:  # noqa: ANN401
        """An index whose repo-sized tables live in ``store`` (a ``ScratchStore``) behind a byte-bounded cache."""
        index = cls()
        for name, share in (("rows", .3), ("file_by_block", .08), ("record_by_block", .08), ("family_by_block", .04),
                            ("file_by_record", .03), ("record_by_file", .03),
                            ("type_table_by_record", .04), ("macro_table_by_record", .02)):
            setattr(index, name, store.dict(share))
            getattr(index, name).label = name
        # What a record names and references: one store row per item (appended, never read back to be extended), read as a list.
        for name in ("names_by_record", "referenced_names_by_record"):
            setattr(index, name, store.multi(.05))
            getattr(index, name).label = name
        index.blocks_by_record = store.multi(.1)
        index.by_name = store.multi(.12)
        index.denormalised = True
        index.method_index = store.dict(.06)
        index.methods_by_owner = MethodsByOwner(store.multi(.04), index.method_index)
        index.explicit_impls = store.dict(.01)
        index.declared_types = store.multi(.01)
        index.defined_types = store.set(.04)
        index.callable_blocks = KindFlag(index, True)
        index.type_blocks = KindFlag(index, False)
        return index

    def __post_init__(self) -> None:
        if self.methods_by_owner._current is None:
            self.methods_by_owner._current = self.method_index
        if self.file_by_block is None:
            self.file_by_block = _RowField(self.rows, "file_path")
        if self.record_by_block is None:
            self.record_by_block = _RowField(self.rows, "record_id")
        if self.family_by_block is None:
            self.family_by_block = _RowField(self.rows, "family")

    @property
    def per_block_tables(self) -> bool:
        """Whether ``file_by_block``, ``record_by_block`` and ``family_by_block`` are tables of their own (spilled)
        and so filled as blocks are added, not views over ``rows``."""
        return not isinstance(self.record_by_block, _RowField)

    def candidates(self, name: str) -> list[str]:
        if not self.denormalised:
            return (self.by_name[name] or [])
        found = self._cands.get(name)
        if found is None:
            found = [decode_candidate(item) for item in (self.by_name[name] or ())]
            if len(found) + 1 > _CAND_CACHE_ITEMS:
                return found        # over the cache's size on its own: answered for this lookup, not kept
            if self._cand_items + len(found) + 1 > _CAND_CACHE_ITEMS:
                self._cands.clear()
                self._cand_items = 0
            self._cands[name] = found
            self._cand_items += len(found) + 1      # +1: an entry with no candidates still costs a dict slot and a list
        return found

    def type_candidates(self, name: str) -> list[str]:
        """The candidates named *name* that are types, in ``candidates`` order. A spilled index answers from a per-name cache (the
        ladder asks the same names again and again, and each ``in type_blocks`` is a Python call): the scan is over by then, so
        what is a type does not change."""
        if not self.denormalised:
            return [cid for cid in (self.by_name[name] or ()) if cid in self.type_blocks]
        found = self._type_cands.get(name)
        if found is None:
            types = self.type_blocks
            found = [cid for cid in self.candidates(name) if cid in types]
            budget = _CAND_CACHE_ITEMS // 4
            cost = len(found) + 1
            if cost > budget:
                return found        # a list that is over the budget on its own is not kept
            if self._type_items + cost > budget:
                self._type_cands.clear()
                self._type_items = 0
            self._type_cands[name] = found
            self._type_items += cost
        return found

    def add_docs(self, docs: Iterable[dict[str, Any]], paths: dict[str, str],
                 referenced_names: dict[str, tuple[str, ...]]) -> None:
        """Index block docs; called once per scanned page, so no full list is kept (SC-1)."""
        self._staged = {"names": {}, "refs": {}}
        try:
            for doc in docs:
                row = BlockRow.from_doc(doc, paths)
                if row.key:
                    self._add(row, referenced_names.get(row.record_id))
            staged = self._staged
        finally:
            self._staged = None
        for table, key in ((self.names_by_record, "names"), (self.referenced_names_by_record, "refs")):
            for record_id, items in staged[key].items():
                _extend_set(table, record_id, items)

    def _note_bindings(self, record_id: str, refs: Iterable[str]) -> None:
        if any(isinstance(n, str) and n.startswith(BIND_REF) for n in refs):
            self.binding_records.add(record_id)

    def _extend(self, kind: str, table: Any, record_id: str, items: Iterable[str]) -> None:  # noqa: ANN401
        if self._staged is None:
            _extend_set(table, record_id, items)
        else:
            self._staged[kind].setdefault(record_id, set()).update(items)

    def _add(self, row: BlockRow, file_refs: tuple[str, ...] | None) -> None:
        self.rows[row.key] = row
        family = row.family
        if self.per_block_tables:
            self.record_by_block[row.key] = row.record_id
            if row.file_path:
                self.file_by_block[row.key] = row.file_path
            if family:
                self.family_by_block[row.key] = family
        order = source_order_text(row) if self.denormalised else ""      # a spilled table sorts by it, with no read of the row
        _append(self.blocks_by_record, row.record_id, row.key, order)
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
            if self.denormalised:
                if row.record_id not in self._refs_done:
                    self._refs_done.add(row.record_id)
                    self._note_bindings(row.record_id, file_refs)
                    self._extend("refs", self.referenced_names_by_record, row.record_id, file_refs)
            else:
                if self.referenced_names_by_record[row.record_id] is not file_refs:   # once per record, not per block
                    self._note_bindings(row.record_id, file_refs)
                self.referenced_names_by_record[row.record_id] = file_refs
        else:
            self._extend("refs", self.referenced_names_by_record, row.record_id, [
                *row.referenced_names,
                *(name for name in (fact.get("toName") for fact in row.pending_edges) if isinstance(name, str) and name),
            ])

        if row.name:
            self._extend("names", self.names_by_record, row.record_id, [row.name])
        if (family == "py" and _REPEAT_LAST.search(row.qualified_name or "")
                and _version(row.parser_version) >= _SHADOWED_SINCE):
            self.shadowed.add(row.key)
        elif row.name:
            if self.denormalised:
                _append(self.by_name, row.name, encode_candidate(row, family or lang_family(None, row.file_path)), order)
            else:
                _append(self.by_name, row.name, row.key)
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
                    held = self.method_index[method]
                    if held is None or _overload_order(row) < _overload_order(self.rows[held]):
                        self.method_index[method] = row.key
                    self.methods_by_owner.add(row.parent_block_id, row.name, row.key)
        if row.kind in CALLABLE_KINDS:
            if not isinstance(self.callable_blocks, KindFlag):
                self.callable_blocks.add(row.key)
        elif row.kind in TYPE_KINDS:
            self._add_type(row)

    def sort(self) -> None:
        """Put the lists a lookup takes the first of, or folds in order, in source order once the scan is done.

        The scan runs in `_key` order, a hash of the record id, so without this a tie (two same-named candidates,
        two imports binding one name) went to whichever block hashed first, and a repo indexed again under new
        record ids got different edges.

        A spilled index stores each item's order key (``source_order_text``) beside it as the scan appends it, and a list read from the
        table comes back sorted by it: here the tables only drop what the hot tier holds in arrival order, and no row is read.

        The order of ``by_name`` and of the lists of ``declared_types`` is a tie-break the ladder's callers take the first of; I found no
        case in which it decides an edge that the order of ``blocks_by_record`` does not already decide, and it is kept so that a later
        rung reading the first candidate of a name is as deterministic as the rest.
        """
        if self.denormalised:
            for table in (self.by_name, self.blocks_by_record, self.declared_types):
                table.settle()
            return
        rows = self.rows

        def place(key: str) -> tuple[str, int, str, str]:
            return _source_order(rows[key])

        for lists in (self.by_name.values(), self.blocks_by_record.values(), self.declared_types.values()):
            for keys in lists:
                if len(keys) > 1:
                    keys.sort(key=place)

    def _add_type(self, row: BlockRow) -> None:
        """A C++ forward declaration (`class Conn;`) is a type only while no definition of the same qualified name is
        indexed: a definition is never second to it, and one tree-sitter misparsed (abseil's attribute macros on
        `class Mutex`) leaves the declaration to stand for it. Order-independent, as the scan is paged."""
        path = _REPEAT.sub("", (row.qualified_name or "").partition(":")[2])
        if isinstance(self.type_blocks, KindFlag):
            if DECLARATION not in row.modifiers:
                self.defined_types.add(path)
            return
        if DECLARATION not in row.modifiers:
            self.type_blocks.add(row.key)
            self.defined_types.add(path)
            self.type_blocks.difference_update(self.declared_types.pop(path, ()))
        elif path not in self.defined_types:
            self.type_blocks.add(row.key)
            _append(self.declared_types, path, row.key, source_order_text(row) if self.denormalised else "")


def _append(table: Any, key: str, item: str, order: str = "") -> None:  # noqa: ANN401
    if hasattr(table, "append"):
        table.append(key, item, order)
    else:
        table.setdefault(key, []).append(item)


def _extend_set(table: Any, key: str, items: Iterable[str]) -> None:  # noqa: ANN401
    if hasattr(table, "append"):             # a spilled table keeps one row per item; readers take the set of them
        for item in items:
            table.append(key, item)
    else:
        table.setdefault(key, set()).update(items)


_MAX_LINE = 10**11 - 2


def _line_of(row: BlockRow) -> int:
    """A block's line for ordering: ``-1`` for none, and a line outside what an 11-digit text holds clamped (a corrupt stored value)."""
    return -1 if row.start_line is None else min(max(row.start_line, -1), _MAX_LINE)


def _source_order(row: BlockRow) -> tuple[str, int, str, str]:
    """File, line, qualified name (`f`, then `f#2`, for two on one line), key: a block's place in the source,
    whatever order it was scanned in."""
    return (row.file_path or "", _line_of(row), row.qualified_name or "", row.key)


def source_order_text(row: BlockRow) -> str:
    """``_source_order`` as one string whose order is the tuple's (what a table sorts by). The fields are joined by NUL, below every
    character a path or a name holds (a tab, a newline or a unit separator in a path is legal), and the line is offset to be
    non-negative at a fixed width (``-1``, no line, first). SQLite's BINARY collation compares bound text by its length, so the NULs are
    safe; ``test_source_order_text_sorts_as_the_tuple_does`` checks it against the database."""
    return f"{row.file_path or ''}\x00{_line_of(row) + 1:011d}\x00{row.qualified_name or ''}\x00{row.key}"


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
