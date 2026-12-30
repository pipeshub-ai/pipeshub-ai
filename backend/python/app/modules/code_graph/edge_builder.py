"""Corpus-wide edge resolution for a code repository.

Ordering is load-bearing. Imports resolve first because their output is the
evidence table every later step consults; member calls resolve last because they
need both the type tables and the method index.
"""
from __future__ import annotations

import asyncio
import builtins
import logging
import pickle
import posixpath
import re
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames, RecordRelations
from app.core.org_context import spawn_in_request
from app.modules.code_graph.build_cost import BuildCosts, prefer_full
from app.modules.code_graph.family_rules import FamilyRules, rules_for
from app.modules.code_graph.guards import (
    CALLABLE_KINDS,
    TYPE_KINDS,
    is_test_path,
    lang_family,
    path_proximity_winner,
    prefer_non_test,
)
from app.modules.code_graph.import_resolution import ImportResolution
from app.modules.code_graph.module_refs import (
    HERITAGE_CHANGED_PREFIX,
    INCLUDES_CHANGED_PREFIX,
    MODULE_PREFIX,
    module_ref,
    module_refs_of_path,
)
from app.modules.code_graph.repo_globals import RepoGlobals, take_repo_globals
from app.modules.code_graph.symbol_index import (
    BlockRow,
    Cand,
    SymbolIndex,
    _source_order,
    source_order_text,
)
from app.modules.code_graph.symbol_store import Table
from app.modules.code_graph.ts_config import TsConfigs, is_ts_config
from app.modules.parsers.code_parser.languages import c_family as c_family_parser
from app.modules.parsers.code_parser.languages.rust import HELD, POINTED, PRELUDE
from app.modules.parsers.code_parser.models import (
    CONSTRUCT,
    DECLARATION,
    DECORATOR,
    FIXTURE_MARK,
    INITIALIZER,
    PROPERTY_DONOR,
    READ,
    RETURNS,
    SINGLETON_MIXIN,
    STAR_EXPORTS_MARK,
    STATIC,
    WRITE,
)
from app.services.graph_db.conditions import NULL_OR_LE, Cond
from app.utils.env_config import env_int

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Container, Iterable, Iterator

    from app.modules.code_graph.facts_source import CodeFactsSource, RecordFacts
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

__all__ = ["CODE_GRAPH_SOURCE", "EdgeBuildAbortedError", "EdgeBuildResult", "build_code_graph_edges"]

CODE_GRAPH_SOURCE = "code_graph"

CONFIDENCE_EXTRACTED = "EXTRACTED"
CONFIDENCE_INFERRED = "INFERRED"

_SCAN_PAGE = 2000
_WRITE_CHUNK = 500

# Exactly what `BlockRow.from_doc` reads; the rest of the block document (its
# text, hashes, timestamps) never reaches the symbol index.
_BLOCK_SCAN_FIELDS = [
    "_key", "recordId", "name", "kind", "qualifiedName", "language",
    "isBlockGroup", "parentBlockId", "pendingEdges", "typeTable", "referencedNames", "modifiers", "macroTable",
    "typeParamCount",
    "startLine", "externalRefs", "isAccessor", "parserVersion",
]

_INDIRECT = RecordRelations.INDIRECT_CALL.value
# Both resolve by the call ladder; an indirect call never takes the bare-name guess, a class or a field.
_CALL_RELATIONS = {RecordRelations.CALLS.value, _INDIRECT}
# The parser's context for `TABLE[k]()`: one site naming every value of a table.
_DISPATCH = "dispatch"
# A repeated definition's `#n` (`method:S.Copy#2`, an overload).
_REPEAT_SUFFIX = re.compile(r"#\d+(?=\.|$)")
# What a C++ construction constructs: a class, never an alias of one or an enum.
_CLASS_KINDS = frozenset({"class", "struct"})
_MODULE_RELATIONS = {
    RecordRelations.IMPORTS_FROM.value,
    RecordRelations.RE_EXPORTS.value,
}
# Facts parsed before EXTENDS merged into INHERITS still say EXTENDS (that
# merge re-indexes nothing); they resolve, and are written, as INHERITS.
_LEGACY_EXTENDS = "EXTENDS"
_TYPE_RELATIONS = {
    RecordRelations.INHERITS.value,
    _LEGACY_EXTENDS,
    RecordRelations.IMPLEMENTS.value,
}

# Kinds a grammar spells out as a contract rather than an implementation.
# `trait` is Rust's, `protocol` Swift's; both behave like an interface here.
_INTERFACE_KINDS = frozenset({"interface", "trait", "protocol"})

# Python has no interface keyword -- `class Foo(ABC)` is the idiom, and the
# heritage fact naming the base is already on the class block, so no new
# indexed field is needed to recognise it. `@abstractmethod` would be the
# sharper signal but decorators are not projected onto block nodes.
_ABSTRACT_BASE_NAMES = frozenset({"ABC", "ABCMeta", "Protocol"})

# Why an edge exists, stored on it so a wrong edge can be traced to its rule.
RESOLUTION_IMPORT = "import-binding"
RESOLUTION_SAME_FILE = "same-file"
RESOLUTION_QUALIFIER = "qualifier"
RESOLUTION_MODULE = "module-import"
RESOLUTION_TYPE = "receiver-type"
RESOLUTION_NAME = "name-heuristic"
RESOLUTION_EXTENSION = "extension-method"
# `opts.onClick()`: a call through a function-typed property runs whatever was
# assigned to it, so the property is not the code that runs. Kept for "who
# triggers onClick", tagged so a caller can tell it from a call to a definition.
RESOLUTION_CALLBACK = "callback-property"
# `serverLog(...)` through `#define serverLog(...) _serverLog(...)`: the one repo function the macro expands to.
RESOLUTION_WRAPPER = "wrapper"
# How deep a wrapper macro's nested macros are expanded, at resolution and when selecting re-resolved files.
_MAX_MACRO_DEPTH = 8

# The parser's context for a Go embedded field: method promotion, never a heritage edge.
_EMBEDS = "embeds"
# The parser's context for the module of a Python `from m import f`, which binds no name `m`.
_FROM_IMPORT = "from"
# The IMPORTS name of `from m import *`.
_STAR = "*"
# The type-table key prefix of a pytest fixture's type (the parser marks a parameter that may be one FIXTURE_MARK).
_FIXTURE_KEY = "fixture:"


@dataclass(frozen=True)
class ExternalRef:
    """A local name an import binds outside the repo: `from requests import get` is ("requests", "get"),
    `import numpy as np` is ("numpy", ""). It shadows every repo definition of that name in the file. Falsy, so a
    binding test (`if bound:`) reads it as "nothing in the repo". An empty specifier is an import the resolver
    cannot place that still names repo code (`_unplaced`): it shadows the same way, but names no library."""

    specifier: str
    name: str = ""

    def __bool__(self) -> bool:
        return False

    def member(self, name: str) -> ExternalRef:
        """`np.array`, `func.count`: a name reached through this binding."""
        return ExternalRef(self.specifier, f"{self.name}.{name}" if self.name else name)

    def __str__(self) -> str:
        return f"{self.specifier}:{self.name}"


def _is_external(binding: object) -> bool:
    return isinstance(binding, ExternalRef)


def _split_arity(type_name: str, family: str | None) -> tuple[str, int]:
    """(name, type-argument count) of a type-table name: `IHandler`1` -> ("IHandler", 1) where the family's
    rule writes arity (C#); any other name, a TS template-literal type among them, untouched with 0."""
    name, _, arity = type_name.partition("`")
    if rules_for(family).disambiguate_repeats_by_arity and arity.isdigit():
        return name, int(arity)
    return type_name, 0


# Above this share of re-resolved files without readable facts (and at least
# this many), the store is presumed unavailable rather than a few blobs being
# missing, and the build stops before touching any edge.
_MAX_MISSING_FACTS_SHARE = 0.2
# Files a build resolves at a time when it is built in this process: a repository that fits the memory the host has
# free. Every file's call facts held at once were most of a large repo's build (torvalds/linux: 1.9 GB, then more than
# the 12 GB it was given while resolving); a slice is resolved, written and dropped. A repository too large for that is
# built bounded (``bounded_build``), against tables on disk: no repository is refused for its size.
FULL_BUILD_CHUNK_FILES = max(1, env_int("CODE_EDGE_BUILD_CHUNK_FILES", 2000))
# A bare name with no import, same-file or module evidence and more definitions
# than this is left unresolved: a proximity guess among that many is how god
# nodes form, and scoring every candidate per call made builds quadratic.
_MAX_HEURISTIC_CANDIDATES = 64
# A package re-exporting a name re-exported by another: followed this many hops.
_MAX_REEXPORT_HOPS = 4
_MIN_MISSING_FACTS_TO_ABORT = 5

logger = logging.getLogger(__name__)


class EdgeBuildAbortedError(RuntimeError):
    """The build stopped before writing: the inputs it read cannot be trusted.

    Raised before any edge is deleted, so the graph keeps its previous edges,
    the watermark is not advanced and the repo stays owed a build.
    """


@dataclass
class EdgeBuildResult:
    files_total: int = 0
    files_touched: int = 0
    files_reresolved: int = 0
    blocks: int = 0
    pending_edges_seen: int = 0
    edges_by_type: dict[str, int] = field(default_factory=dict)
    # A reference to a name no file in the repo defines -- a third-party import,
    # a stdlib call. Expected, not a failure, and separated from `unresolved` so
    # a large total does not read as a bug.
    external_refs: int = 0
    unresolved: int = 0
    ambiguous_skipped: int = 0
    # Calls through a function-like macro that expands to no single repo function: no edge.
    wrappers_unresolved: int = 0
    external_nodes: int = 0
    edges_written: int = 0
    edges_removed: int = 0
    # Re-resolved files whose full facts came from the blob, and those whose
    # blob could not be read and were resolved from their node residue alone.
    facts_loaded: int = 0
    facts_missing: int = 0
    # tsconfig/jsconfig files whose stored parse could not be read: their folders resolve as if they had none.
    ts_configs_unread: int = 0
    # Blocks whose externalRefs this build rewrote: only those whose list changed.
    external_refs_written: int = 0
    duration_s: float = 0.0
    # The build ran as a full one: asked for, an incremental selection past the cost crossover, or one that re-resolved more files than a slice.
    full: bool = False
    # Files a bounded build left alone (unreadable facts): they keep their edges and join the next selection.
    skipped_files: list[str] = field(default_factory=list)
    # Scratch store counters of a bounded build (store calls, faults, rows-table writes after the scan); empty in process.
    store: dict[str, int] = field(default_factory=dict)
    # The Go module vote this build's Go edges stand under (go.mod folder -> module path; {} without Go), which the next
    # incremental build compares with its own; None: nothing to store (keep the stored one).
    go_modules: dict[str, str] | None = None

    def as_log_fields(self) -> dict[str, Any]:
        return {
            "files_total": self.files_total,
            "files_touched": self.files_touched,
            "files_reresolved": self.files_reresolved,
            "full": self.full,
            "blocks": self.blocks,
            "pending_edges_seen": self.pending_edges_seen,
            "edges_by_type": self.edges_by_type,
            "external_refs": self.external_refs,
            "unresolved": self.unresolved,
            "ambiguous_skipped": self.ambiguous_skipped,
            "wrappers_unresolved": self.wrappers_unresolved,
            "external_nodes": self.external_nodes,
            "edges_written": self.edges_written,
            "edges_removed": self.edges_removed,
            "facts_loaded": self.facts_loaded,
            "facts_missing": self.facts_missing,
            "ts_configs_unread": self.ts_configs_unread,
            "external_refs_written": self.external_refs_written,
            "duration_s": round(self.duration_s, 2),
        }


async def _off_loop(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
    """``asyncio.to_thread`` that leaves nothing of the call behind in the pool.

    Cancelling the caller waits for the thread to finish before the cancellation goes on (see below).

    The thread that runs a call wakes the event loop before it drops its work item, and the work item holds the arguments and (through
    its future) the result. Here both travel in one-slot boxes that are emptied as they are used, so what the thread still holds for a
    moment is two empty boxes: an in-process build that trips its memory guard right after a call can release the builder and the index
    at once, not whenever the pool thread gets round to letting go."""
    box = [fn, args, kwargs]
    answer: list[Any] = []
    lock = threading.Lock()
    phase = ["new"]            # new -> running -> ended, or new -> abandoned when the call was cancelled before a thread took it

    def run() -> list[Any]:
        with lock:
            if phase[0] == "abandoned":
                return answer
            phase[0] = "running"
        try:
            func, arguments, keywords = box
            box.clear()
            answer.append(func(*arguments, **keywords))
            return answer
        finally:
            phase[0] = "ended"

    work = spawn_in_request(asyncio.to_thread(run), name="code-graph-off-loop")        # request child work: the caller's org context is kept
    try:
        await asyncio.shield(work)
    except asyncio.CancelledError:
        # Cancelling a task does not stop the thread it waits on. The caller owns what the thread uses (the scratch store, the disk claim, the
        # process's gc freeze) and releases it as it unwinds, so it waits here for the thread to finish before it does. The thread's own
        # phase is what is waited on: at shutdown the work task itself is cancelled and reads as done while the thread still runs.
        with lock:
            if phase[0] == "new":
                phase[0] = "abandoned"
        while phase[0] == "running":
            try:
                await asyncio.sleep(0.005)
            except asyncio.CancelledError:
                continue
        while not work.done():
            try:
                await asyncio.wait({work})
            except asyncio.CancelledError:
                continue
        if not work.cancelled():
            work.exception()          # the thread's own error, if any, is not lost as "never retrieved"
        raise
    return answer.pop()


class _RepoFiles:
    """recordId -> path and referencedNames, read from codeFiles.

    Resolution is path-driven -- a relative import resolves against the
    importing file's directory, and the proximity guards score on it -- but the
    path lives on the codeFiles node, so it is fetched once per record rather
    than read off every block.
    """

    def __init__(self, graph_provider: IGraphDBProvider, org_id: str, store: Any = None) -> None:  # noqa: ANN401
        self._graph_provider = graph_provider
        self._org_id = org_id
        # With a scratch store the per-file tables live in it; without one they are plain dicts.
        self.paths: dict[str, str] = store.dict(.3) if store is not None else Table()
        self.referenced: dict[str, tuple[str, ...]] = store.dict(.3) if store is not None else Table()
        self._asked: set[str] = store.set(.1) if store is not None else set()

    async def load(self, record_ids: Iterable[str]) -> None:
        todo = sorted({r for r in record_ids if r and r not in self._asked})
        self._asked.update(todo)
        for chunk in _chunks(todo, 2000):
            info = await self._graph_provider.get_file_paths_for_records(
                org_id=self._org_id, record_ids=chunk, raise_on_error=True
            )
            for record_id, file_info in info.items():
                if file_info.file_path:
                    self.paths[record_id] = file_info.file_path
                if file_info.referenced_names:
                    self.referenced[record_id] = file_info.referenced_names


async def _scan_repo_files(graph_provider: IGraphDBProvider, org_id: str,
                           record_group_id: str, store: Any = None) -> _RepoFiles:  # noqa: ANN401
    """Every code file in the repo, including those with no blocks.

    Import resolution needs the empty ones: an empty `__init__.py` is what
    makes its directory a package, and without it `import requests` matches
    `app/legacy/requests.py` as though `legacy/` were a source root.
    """
    files = _RepoFiles(graph_provider, org_id, store)
    await files.load(await graph_provider.get_code_file_ids(org_id, record_group_id))
    return files


async def _index_blocks(graph_provider: IGraphDBProvider, org_id: str,
                        record_group_id: str, files: _RepoFiles, index: SymbolIndex | None = None,
                        guard: Callable[[str], None] | None = None) -> SymbolIndex:
    """Keyset sweep of every block in the repo, folded into the index page by page.

    A growing offset makes each page rescan everything before it; seeking on
    `_key > last` keeps every page the same cost. Each page is indexed and
    dropped, so the repo's blocks are never held twice (SC-1).
    """
    index = index if index is not None else SymbolIndex()
    # The start of the keyset, not None: a first page with no cursor is another statement, which Neo4j answered from every symbol of the store.
    after_key = ""
    filters = {"orgId": org_id, "recordGroupId": record_group_id}
    while True:
        page = await graph_provider.get_documents_paginated(
            collection=CollectionNames.BLOCKS.value,
            limit=_SCAN_PAGE,
            filters=filters,
            sort_field="_key",
            after_key=after_key,
            return_fields=_BLOCK_SCAN_FIELDS,
            raise_on_error=True,
        )
        if not page:
            break
        # A block of a record with no codeFiles row in this repo (an upload).
        await files.load(doc.get("recordId") for doc in page)
        await _off_loop(index.add_docs, page, files.paths, files.referenced)
        if guard is not None:
            guard("scan")
        if len(page) < _SCAN_PAGE:
            break
        after_key = page[-1].get("_key")
        if not after_key:
            break
    await asyncio.to_thread(index.sort)
    return index


_EXPR_DEPTH = 6
# `dict.fromkeys`, `str.maketrans`: a chain starting at a builtin is never a repo method.
_PY_BUILTINS = frozenset(dir(builtins))
_PY_SUPER = re.compile(r"super\(\s*([A-Za-z_]\w*)\s*,.*\)", re.S)
# Methods of builtin values (`d.get`, `xs.count`, `s.split`): a name-only guess for one would
# mostly land on an unrelated repo method, so these resolve only through a known receiver type.
_PY_BUILTIN_METHODS = frozenset(
    name for kind in (dict, list, str, set, bytes, tuple, int, float) for name in dir(kind)
) | {"read", "readline", "readlines", "write", "close", "seek", "flush", "group", "groups", "groupdict", "span"}
_CLASS_ARG_CALLS = frozenset({"createInstance", "get"})
_SEGMENT = re.compile(r"[A-Za-z_$][\w$]*")
_RUBY_CONSTANT = re.compile(r"(::)?[A-Z]\w*(::[A-Z]\w*)*")
# Receiver chains (`typed_receiver_chains`): what a held value's methods (`?T`: an Option, a Result, a Mutex; Rust's
# parser marks them, languages/rust.py) give back: the value inside, or a value still held.
_UNWRAP_METHODS = frozenset({
    "unwrap", "expect", "unwrap_or", "unwrap_or_default", "unwrap_or_else", "unwrap_unchecked", "into_inner",
    "borrow", "borrow_mut", "get_mut",
})
_HOLDER_METHODS = frozenset({
    "as_ref", "as_mut", "as_deref", "as_deref_mut", "ok", "ok_or", "ok_or_else", "take", "cloned", "copied",
    "clone", "lock", "read", "write", "replace", "or", "or_else", "filter",
})
# A pointer's own methods (`*T`: Box, Rc, Arc, Cow): the derefs give the value, the rest stay the pointer's.
_POINTER_DEREFS = frozenset({"as_ref", "as_mut", "borrow", "borrow_mut", "deref", "deref_mut", "to_mut",
                             "into_owned", "get_mut", "make_mut"})
_POINTER_METHODS = _POINTER_DEREFS | {"clone", "downgrade", "upgrade", "strong_count", "weak_count", "ptr_eq"}
# Methods an unmarked type that does not define one hands on unchanged (a derived `clone()`).
_PASS_THROUGH_METHODS = frozenset({"clone", "to_owned", "borrow", "borrow_mut", "deref", "deref_mut"})


def _split_mark(value: str) -> tuple[str, str]:
    """`?T` -> (`?`, `T`): what wraps a Rust chain value, and the value."""
    return (value[0], value[1:]) if value[:1] in (HELD, POINTED) else ("", value)


def _impl_order(row: BlockRow) -> tuple[bool, tuple[str, int, str, str]]:
    """Inherent impls before trait impls (Rust calls the inherent method of a name both have), then source order."""
    return any(fact.get("relation") == RecordRelations.IMPLEMENTS.value for fact in row.pending_edges), \
        _source_order(row)


@dataclass
class _ImplNames:
    """Where impls name their type (`impl_blocks_name_their_type`): impl and type blocks by name, and the names a
    `use ... as` links (`use s::Daemon as DaemonSettings; impl DaemonSettings`). Read without import bindings."""

    impls: dict[str, list[str]]
    types: dict[str, list[str]]
    links: dict[str, set[str]]

    @classmethod
    def of(cls, index: SymbolIndex) -> _ImplNames:
        """Read from every row (an in-memory index holds every fact), or, for a spilled index, from what a unit holds: the repo's
        impls and types by name are read from the rows once per build, and each unit adds the links its own facts (pinned beside
        its rows) and any resident ones (a node projected before facts moved out of the rows) hold."""
        pinned = getattr(index.rows, "_pinned", None)
        if pinned is None:
            out, wanted = cls({}, {}, {}), {}
            for block_id in sorted(index.rows):
                row = index.rows[block_id]
                if out._wanted(index, block_id, row, wanted):
                    out._add(index, block_id, row)
                    out._link(cls._links_of(row))
            out._sort_impls(index)
            return out
        built = index.__dict__.get("_impl_names_static")
        if built is None:
            static, wanted, resident = cls({}, {}, {}), {}, {}
            for block_id in sorted(index.rows):
                row = index.rows[block_id]
                if static._wanted(index, block_id, row, wanted):
                    static._add(index, block_id, row)
                    if pairs := cls._links_of(row):
                        resident[block_id] = pairs
            static._sort_impls(index)
            built = index.__dict__["_impl_names_static"] = (static, wanted, resident)
        static, wanted, resident = built
        out = cls(static.impls, static.types, {})
        for block_id, pairs in resident.items():
            if block_id not in pinned:
                out._link(pairs)
        for block_id, row in pinned.items():
            if out._wanted(index, block_id, row, wanted):
                out._link(cls._links_of(row))
        return out

    def _sort_impls(self, index: SymbolIndex) -> None:
        """Inherent impls before trait impls, then source order. ``_impls_of_type`` sorts what it takes again, and I found no case in
        which this order alone decides an edge; it keeps what ``_ImplNames`` hands out the same in every build."""
        for impls in self.impls.values():
            impls.sort(key=lambda block_id: _impl_order(index.rows[block_id]))

    @staticmethod
    def _links_of(row: BlockRow) -> list[tuple[str, str]]:
        return [(name, local) for fact in row.pending_edges
                if fact.get("relation") == RecordRelations.IMPORTS.value
                and (local := fact.get("localName")) and (name := fact.get("toName")) and local != name]

    @staticmethod
    def _wanted(index: SymbolIndex, block_id: str, row: BlockRow, wanted: dict) -> bool:
        family = index.family_by_block[block_id] or lang_family(None, row.file_path)
        if family not in wanted:
            wanted[family] = rules_for(family).impl_blocks_name_their_type
        return wanted[family]

    def _add(self, index: SymbolIndex, block_id: str, row: BlockRow) -> None:
        if row.name and row.kind == "impl":
            self.impls.setdefault(row.name, []).append(block_id)
        elif row.name and block_id in index.type_blocks:
            self.types.setdefault(row.name, []).append(block_id)

    def _link(self, pairs: list[tuple[str, str]]) -> None:
        for name, local in pairs:
            self.links.setdefault(name, set()).add(local)
            self.links.setdefault(local, set()).add(name)

    def group(self, name: str) -> set[str]:
        """*name* and every name a chain of `use ... as` links to it."""
        seen, queue = {name}, [name]
        while queue:
            for linked in self.links.get(queue.pop(), ()):
                if linked not in seen:
                    seen.add(linked)
                    queue.append(linked)
        return seen


class _FileBindings:
    """A file's import bindings, read only when a hook asks for a name, so an incremental build notes (and then
    re-resolves) only the files whose bindings decided something."""

    def __init__(self, bindings: dict[str, dict[str, str]], file_path: str) -> None:
        self._bindings, self._file = bindings, file_path

    def get(self, name: str, default: str | None = None) -> str | None:
        return self._bindings.get(self._file, {}).get(name, default)


def _receiver_segments(expr: str) -> list[tuple[str, bool, str]] | None:
    """`this._editor.getModel()!` -> [(this, False, ''), (_editor, False, ''), (getModel, True, '')].

    The third item is a call's first argument; an index (`a[0]`) or any other syntax gives None.
    """
    out: list[tuple[str, bool, str]] = []
    i, n = 0, len(expr)
    while i < n:
        m = _SEGMENT.match(expr, i)
        if not m:
            return None
        name, i, called, first_arg = m.group(), m.end(), False, ""
        while i < n and expr[i] in "!?<(":
            if expr[i] in "<(":
                close = {"<": ">", "(": ")"}[expr[i]]
                open_, depth, start = expr[i], 0, i
                while i < n:
                    depth += (expr[i] == open_) - (expr[i] == close)
                    i += 1
                    if depth == 0:
                        break
                if open_ == "(":
                    called, first_arg = True, expr[start + 1:i - 1].split(",", 1)[0].strip()
            else:
                i += 1
        out.append((name, called, first_arg))
        if i < n:
            if expr[i] != ".":
                return None
            i += 1
    return out


_ABSENT = object()


class _BindingMap(dict[str, Any]):
    """File -> what its imports bind. In an incremental build, notes the files it is
    asked about whose imports this build did not bind (``bound`` is None: all are)."""

    def __init__(self, note: Callable[[str], None]) -> None:
        super().__init__()
        self.bound: set[str] | None = None
        self._note = note
        # Bindings of files this unit does not resolve, kept in the build's scratch store.
        self.backing: Any = None

    def get(self, key: str, default: Any = None) -> Any:  # noqa: ANN401 -- a dict's own get
        if self.bound is not None and key not in self.bound:
            self._note(key)
        found = super().get(key, _ABSENT)
        if found is _ABSENT and self.backing is not None:
            found = self.backing[key]           # a table: None is absent (``_ABSENT`` is for the dict above)
            if found is None:
                found = _ABSENT
        return default if found is _ABSENT else found


class _AllBut:
    """Every key but ``lacking``, for the membership tests of ``_BindingMap.bound`` and ``_Builder.types_loaded``."""

    def __init__(self, lacking: set[str]) -> None:
        self.lacking = lacking

    def __contains__(self, key: object) -> bool:
        return key not in self.lacking


class _BackedDict(dict[str, Any]):
    """A plain per-file table that also answers from the scratch store (see ``_BindingMap.backing``)."""

    backing: Any = None

    def get(self, key: str, default: Any = None) -> Any:  # noqa: ANN401
        found = super().get(key, _ABSENT)
        if found is _ABSENT and self.backing is not None:
            found = self.backing[key]           # a table: None is absent (``_ABSENT`` is for the dict above)
            if found is None:
                found = _ABSENT
        return default if found is _ABSENT else found


class _UnionSet:
    """Membership and iteration over two collections without copying them (the repo's files, repo-sized)."""

    steps = 0       # items yielded by any union since the process began: a build's file-table passes, counted by the tests
    keep_paths = True    # keep the paths of a union that was walked whole (a repo's files are tens of thousands, not millions)

    def __init__(self, *parts: Any) -> None:  # noqa: ANN401
        self._parts = [p for p in parts if p is not None]
        # A table answers ``p[item]`` (None for absent) at C speed; a plain set only has ``in``.
        self._probe = [(p, isinstance(p, dict)) for p in self._parts]
        self._len: int | None = None
        self._items: list | None = None

    def __contains__(self, item: object) -> bool:
        for part, keyed in self._probe:
            if (part[item] is not None) if keyed else (item in part):
                return True
        return False

    def __iter__(self):  # noqa: ANN204
        if self._items is not None:          # one pass over the stores' file tables, ever: later ones walk the paths in memory
            yield from self._items
            return
        seen = 0
        items: list | None = [] if _UnionSet.keep_paths else None
        for n, part in enumerate(self._parts):
            for item in part:
                if not any(item in earlier for earlier in self._parts[:n]):
                    _UnionSet.steps += 1
                    seen += 1
                    if items is not None:
                        items.append(item)
                    yield item
        self._len = seen       # a whole pass counted them: ``len`` costs no pass of its own
        self._items = items    # the paths of the files: about 100 bytes a file, against a pass per memo per resolver

    def __bool__(self) -> bool:
        return any(bool(p) for p in self._parts)

    def __len__(self) -> int:
        # The parts do not change while a build runs, and resolvers key their memos on len(): count once.
        if self._len is None:
            self._len = sum(1 for _ in self)
        return self._len


class _NestedNames(Table):
    """record -> name -> its blocks (a lone block held as itself): the by-record-name table of a build in this process. Read as the
    index's tables are, ``t[record]`` (``None`` when the file holds no named block)."""


class _Builder:
    def __init__(self, index: SymbolIndex, org_id: str, record_group_id: str,
                 log: logging.Logger, repo_paths: set[str] | None = None,
                 ts_configs: TsConfigs | None = None, store: Any = None, shared: Any = None, generation: int = 0) -> None:  # noqa: ANN401
        self.index = index
        self.org_id = org_id
        self.record_group_id = record_group_id
        self.log = log
        self.result = EdgeBuildResult()
        self.build_id = uuid.uuid4().hex
        # The repo's build generation (a counter the sync point hands each build, higher for a later owner): what an
        # edge write is ordered by, so a lapsed owner never replaces a later owner's edge, whatever the clocks say.
        self.generation = generation
        # (from, to, relation) -> (confidence, resolution, line). The edge
        # documents are built per write chunk: a full dict per edge held at once
        # was most of a large build's heap (SC-1).
        self.edges: dict[tuple[str, str, str], tuple[str, str | None, int | None]] = {}
        # (from, to, INDIRECT_CALL) -> the value's position (argument, collection, ...).
        self.edge_context: dict[tuple[str, str, str], str] = {}
        # Edges an earlier slice of a full build wrote from a block outside its own files (a Rust
        # `impl` puts IMPLEMENTS on the type's block): a later slice finding one again skips it,
        # as one pass would.
        self.written_from_elsewhere: set[tuple[str, str, str]] = set()
        self.external_nodes: dict[str, dict] = {}
        # Files whose import bindings a resolution read but this build did not bind.
        self.bindings_missing: dict[str, set[str]] = {}
        # The record whose facts are being resolved: what it reads, it depends on.
        self.resolving: str | None = None
        # One set per memoized computation running: the misses it noted, (is a binding, key), kept with its
        # value so a later reader of the cached value is noted too.
        self._capturing: list[set[tuple[bool, str]]] = []
        self._bases_misses: dict[str, set[tuple[bool, str]]] = {}
        self._named_misses: dict[tuple, set[tuple[bool, str]]] = {}
        # file -> imported module files, the evidence a module-level reference uses
        self.module_imports: dict[str, set[str]] = _BindingMap(self._note_binding_miss)
        # file -> local name -> what the file's imports bind it to: a block for
        # `from m import f`, a file for `import m` / `import * as m`, or
        # an ExternalRef. Calls resolve through these before any name matching.
        self.symbol_bindings: dict[str, dict[str, str | ExternalRef]] = _BindingMap(self._note_binding_miss)
        self.module_bindings: dict[str, dict[str, str | ExternalRef]] = _BindingMap(self._note_binding_miss)
        # block -> the library names its calls reach (`requests:get`), written as Block.externalRefs.
        self.external_refs_by_block: dict[str, set[str]] = {}
        # file -> local name -> every (block holding the import, its line) a binding was made at: one at module
        # level and others inside functions bind the name for different callers.
        self.module_binding_sites: dict[str, dict[str, list[tuple[str, int | None]]]] = _BackedDict()
        # (block holding the import, local name) -> the module that import binds, for the binding a scope sees.
        # By file, as the other binding maps are, so a bounded build keeps it for the files it is not resolving.
        self.module_binding_at: dict[str, dict[tuple[str, str], str | ExternalRef]] = _BackedDict()
        self.symbol_binding_sites: dict[str, dict[str, list[tuple[str, int | None]]]] = _BackedDict()
        # file -> the repo modules it imports with `from m import *` (only what m exports).
        self.star_imports: dict[str, set[str]] = _BackedDict()
        # Python: file -> local name -> (file, name) of a module-level value it imports
        # (`from django.apps import apps`), whose type that file's assignment gives.
        self.value_imports: dict[str, dict[str, tuple[str, str]]] = _BindingMap(self._note_binding_miss)
        self._outside_imports: dict[str, dict[str, str]] = {}
        self._impl_names: _ImplNames | None = None
        # Edges this builder wrote on behalf of a type (an impl in one file naming a type of another): see ``resolve_rest``.
        self.owner_sourced: set[tuple[str, str, str]] = set()
        # Heritage edges from a Ruby `extend M` only (not also an `include M`): no OVERRIDES are derived from them.
        self.singleton_mixins: set[tuple[str, str, str]] = set()
        self._instance_heritage: set[tuple[str, str, str]] = set()
        self._impl_owners: dict[str, str | None] = {}
        self._impls_of_type: dict[str, list[str]] = {}
        self._py_classes: dict[str, list[str]] | None = None
        self._py_reach: dict[str, tuple[set[str], set[str]]] = {}
        # Barrel hops of the whole repo: a partitioned build reads every row once for them (``shared[2]``), not per unit.
        self.re_exports: dict[str, set[str]] = shared[2] if shared is not None and len(shared) > 2 else {}
        self._re_exports_ready = shared is not None and len(shared) > 2
        # `shared` = (ImportResolution, by-record-name table) built once for the repo by a partitioned build; the
        # per-unit builders reuse them instead of re-deriving repo-sized tables from every row.
        self.imports = shared[0] if shared is not None else ImportResolution(
            _UnionSet(index.record_by_file, repo_paths) if store is not None
            else set(index.record_by_file) | (repo_paths or set()), index=index, ts_configs=ts_configs, store=store)
        self._interface_memo: dict[str, bool] = {}
        # Files whose type tables are in the index; None when all are (a full build).
        # An incremental build loads only the re-resolved files' tables, so the
        # others a resolution reads are noted, loaded, and resolved again.
        self.types_loaded: set[str] | None = None
        self.types_missing: dict[str, set[str]] = {}
        self._expr_memo: dict[tuple, str | None] = {}
        self._named_memo: dict[tuple[str, str | None], list[str]] = {}
        self._named_from_memo: dict[tuple[str, str | None, str | None], str | None] = {}
        self._top_level_memo: dict[tuple[str, str], str | None] = {}
        self._go_function_memo: dict[tuple[str, str], str | None] = {}
        self._bases_memo: dict[str, list[str]] = {}
        # Ruby: type -> (base, how it is reached: "inherit", "include" or "extend"), beside `_bases_memo`.
        self._base_vias: dict[str, list[tuple[str, str]]] = {}
        # file -> macro -> callees, of the macros its macro scope (its includes) defines.
        self._scoped_macros: dict[str, dict[str, list[str]]] = {}
        # record -> name -> blocks: the same-file and imported-module rungs look
        # up one file's definitions instead of filtering every same-named block.
        # In this process: nested, and a lone block held as itself (a (record, name) tuple and a one-item list per
        # block were a tenth of a large repo's build); each file's blocks are read in source order (``blocks_by_record``), so of two
        # blocks of one name the first in the source is the first held. A bounded build keeps one table of (record, name) keys, in its
        # scratch store, shared by every unit: it reads the rows in one pass and gives each item its order key, so a list reads in source
        # order. (No case I found has this order decide an edge; it is the tie-break of the whole build, kept for determinism.)
        self._by_record_name: Any = (
            shared[1] if shared is not None else store.multi(.1) if store is not None else _NestedNames())
        self._nested_names = isinstance(self._by_record_name, _NestedNames)
        if shared is None and store is not None:
            for block_id, row in index.rows.items():
                if row.name and block_id not in index.shadowed:
                    self._by_record_name.append((row.record_id, row.name), block_id, source_order_text(row))
            self._by_record_name.settle()
        elif shared is None:
            for record_blocks in index.blocks_by_record.values():
                for block_id in record_blocks:
                    row = index.rows[block_id]
                    if row.name and block_id not in index.shadowed:
                        names = self._by_record_name.setdefault(row.record_id, {})
                        held = names.get(row.name)
                        if held is None:
                            names[row.name] = block_id
                        elif isinstance(held, list):
                            held.append(block_id)
                        else:
                            names[row.name] = [held, block_id]
        # Names some property has: a Python attribute read or write of any other name runs nothing.
        # Once per index, not per unit: a bounded build's units share the index, and this reads every row.
        if "_accessor_names" not in index.__dict__:
            index.__dict__["_accessor_names"] = {row.name for row in index.rows.values() if row.is_accessor and row.name}
        self._accessor_names: set[str] = index.__dict__["_accessor_names"]
        # (class, property name) -> (getter, setter) the class ends up with.
        self._property_cache: dict[tuple[str, str], tuple[str | None, str | None]] = {}

    def forget_per_file_lookups(self) -> None:
        """Drop the lookups worked out for one calling file at a time, rebuilt when asked again.

        A full build in slices calls this between slices: kept, a C file's include closure and the
        macros it sees (thousands, through the kernel's headers) grew the build by a slice's worth
        of memory each time.
        """
        self._expr_memo.clear()
        self._scoped_macros.clear()
        self._outside_imports.clear()
        self.index.c_visible.clear()
        self.index.c_paired.clear()
        self.index.__dict__.pop("_c_scope", None)
        self.index.__dict__.pop("_c_scope_sets", None)

    def track_unloaded(self, reresolve: set[str], types_loaded: set[str]) -> None:
        """Incremental: only ``reresolve``'s imports are bound and ``types_loaded``'s
        type tables loaded; note what a resolution reads beyond them."""
        self.types_loaded = types_loaded
        bound = {self.index.file_by_record[r] or "" for r in reresolve}
        # Not `re_exports`: `_collect_re_exports` reads every row's resident facts, so it
        # is complete in an incremental build too.
        for bindings in (self.module_imports, self.symbol_bindings, self.module_bindings,
                         self.value_imports):
            bindings.bound = bound  # type: ignore[attr-defined]

    def track_unreadable(self, paths: set[str], records: set[str]) -> None:
        """A full build whose pre-pass could not read some files' facts: their import bindings and type tables are absent, and a
        resolution that reads one is noted (``readers_of``), as an incremental build notes what it did not load."""
        self.types_loaded = _AllBut(records)        # type: ignore[assignment]
        for bindings in (self.module_imports, self.symbol_bindings, self.module_bindings, self.value_imports):
            bindings.bound = _AllBut(paths)  # type: ignore[attr-defined]

    def _types(self, record_id: str | None) -> dict[str, str]:
        """A file's type table, noting it when this build has not loaded it."""
        if record_id and self.types_loaded is not None and record_id not in self.types_loaded:
            self._note_miss(record_id, binding=False)
        return (self.index.type_table_by_record[record_id] or {}) if record_id else {}

    def _note_binding_miss(self, file_path: str) -> None:
        self._note_miss(file_path, binding=True)

    def _note_miss(self, key: str, *, binding: bool) -> None:
        """The record being resolved read a file this build did not load (its bindings or its type table)."""
        readers = (self.bindings_missing if binding else self.types_missing).setdefault(key, set())
        if self.resolving is not None:
            readers.add(self.resolving)
        for captured in self._capturing:
            captured.add((binding, key))

    def _replay_misses(self, misses: set[tuple[bool, str]] | None) -> None:
        """A cached value read now: its reader read what computing it read."""
        for binding, key in misses or ():
            self._note_miss(key, binding=binding)

    def _captured[T](self, compute: Callable[[], T]) -> tuple[T, set[tuple[bool, str]]]:
        self._capturing.append(set())
        try:
            return compute(), self._capturing[-1]
        finally:
            self._capturing.pop()

    def readers_of(self, record_ids: set[str]) -> set[str]:
        """The records whose resolution read these records' bindings or type tables."""
        readers: set[str] = set()
        for record_id in record_ids:
            readers |= self.types_missing.get(record_id, set())
            readers |= self.bindings_missing.get(self.index.file_by_record[record_id] or "", set())
        return readers

    # -- emit -----------------------------------------------------------

    def _add_edge(self, from_key: str, to_key: str, relation: str, *,
                  confidence: str, line: int | None, resolution: str | None = None,
                  context: str | None = None) -> None:
        if from_key == to_key:  # self-loop
            return
        if relation in _CALL_RELATIONS and self._uncallable(to_key.partition("/")[2]):
            return
        dedup = (from_key, to_key, relation)
        if dedup in self.edges or dedup in self.written_from_elsewhere:
            return
        if relation == _INDIRECT:  # a value may run later, or never: whatever rung found it
            confidence = CONFIDENCE_INFERRED
            if context:
                self.edge_context[dedup] = context
        self.edges[dedup] = (confidence, resolution, line)
        self.result.edges_by_type[relation] = self.result.edges_by_type.get(relation, 0) + 1
        if relation in _CALL_RELATIONS:
            owner = self._closure_owner(from_key.partition("/")[2])
            # A sibling closure is the owner's own local, not something it calls.
            if owner and not self._nested_in(to_key.partition("/")[2], owner):
                self._add_edge(self._block_key(owner), to_key, relation, confidence=confidence,
                               line=line, resolution=resolution, context=context)

    def _uncallable(self, block_id: str) -> bool:
        """A block its family says no call can run, whichever rung resolved the call to it."""
        row = self.index.rows[block_id]
        if row is None:
            return False
        rules = rules_for(self._family_of(block_id))
        return row.kind in rules.uncallable_kinds or (
            rules.top_level_fields_uncallable and row.kind == "field" and not row.parent_block_id)

    def _nested_in(self, block_id: str, ancestor: str) -> bool:
        row = self.index.rows[block_id]
        for _ in range(16):  # parent chains are shallow; the bound only guards a cycle
            if row is None or not row.parent_block_id:
                return False
            if row.parent_block_id == ancestor:
                return True
            row = self.index.rows[row.parent_block_id]
        return False

    def _closure_owner(self, block_id: str) -> str | None:
        """`const map = (r) => this.toRuntime(r)` inside a method: that method.

        The method runs the call whenever it runs the closure, so a caller walking
        callers of `toRuntime` should reach the method in one hop, not through `map`.
        """
        row = self.index.rows[block_id]
        if row is None or row.kind != "function" or self.index.family_by_block[block_id] != "js":
            return None
        parent = self.index.rows[row.parent_block_id] if row.parent_block_id else None
        return row.parent_block_id if parent is not None and parent.kind in ("function", "method") else None

    def edge_document(self, key: tuple[str, str, str],
                      meta: tuple[str, str | None, int | None], now: int) -> dict:
        from_key, to_key, relation = key
        confidence, resolution, line = meta
        context = self.edge_context.get(key)
        return {
            **({"context": context} if context else {}),
            "_from": from_key,
            "_to": to_key,
            "relationshipType": relation,
            "constraintName": f"{CODE_GRAPH_SOURCE}:{relation.lower()}:{from_key}:{to_key}",
            "orgId": self.org_id,
            "recordGroupId": self.record_group_id,
            "source": CODE_GRAPH_SOURCE,
            "confidence": confidence,
            "resolution": resolution,
            "line": line,
            "createdAtTimestamp": now,
            "updatedAtTimestamp": now,
            "buildId": self.build_id,
            "buildGeneration": self.generation,
        }

    @staticmethod
    def _block_key(block_id: str) -> str:
        return f"{CollectionNames.BLOCKS.value}/{block_id}"

    @staticmethod
    def _record_key(record_id: str) -> str:
        return f"{CollectionNames.RECORDS.value}/{record_id}"

    def _source_key(self, block_id: str, fact: dict) -> str:
        if fact.get("fromKind") == "record":
            return self._record_key((self.index.record_by_block[block_id] or ""))
        return self._block_key(block_id)

    def _add_import_edge(self, block_id: str, fact: dict, to_key: str, relation: str) -> None:
        """An import edge from the block holding the statement, or from the file when the statement sits inside
        a definition and the family counts such an import as the file's (FamilyRules)."""
        source = self._source_key(block_id, fact)
        row = self.index.rows[block_id]
        if row is not None and row.kind in CALLABLE_KINDS | TYPE_KINDS \
                and rules_for(self._family_of(block_id)).local_imports_are_the_files:
            source = self._record_key(row.record_id)
        self._add_edge(source, to_key, relation, confidence=CONFIDENCE_EXTRACTED, line=fact.get("line"),
                       resolution=RESOLUTION_IMPORT)

    # -- step 3: imports ------------------------------------------------

    def resolve_imports(self, work: list[tuple[str, dict]]) -> None:
        """Module specifiers -> edges to the imported file, plus evidence.

        Sourced from the imports block that holds the statement, not from the
        file record -- the innermost block containing a reference owns it.
        """
        if not self._re_exports_ready:
            self._collect_re_exports()
        self.imports.learn_go_modules(
            fact.get("toName") or "" for block_id, fact in work
            if fact.get("relation") == RecordRelations.IMPORTS_FROM.value
            and self.index.family_by_block[block_id] == "go"
        )
        for block_id, fact in work:
            relation = fact.get("relation")
            if relation not in _MODULE_RELATIONS:
                continue
            record_id = (self.index.record_by_block[block_id] or "")
            self.resolving = record_id
            from_file = self.index.file_by_record[record_id]
            family = self.index.family_by_block[block_id] or lang_family(None, from_file)
            specifier = fact.get("toName") or ""
            target_file = self.imports.resolve(specifier, from_file or "", family)
            if relation == RecordRelations.IMPORTS_FROM.value:
                # `import m` binds `m`, `from m import f` binds only `f`; a JS import binds a module only as
                # `* as ns`.
                local = fact.get("localName") or (
                    specifier if family == "py" and fact.get("context") != _FROM_IMPORT else None)
                if local:
                    self.module_bindings.setdefault(from_file or "", {})[local] = \
                        self.module_binding_at.setdefault(from_file or "", {})[(block_id, local)] = (
                            target_file or self._unplaced(specifier, from_file or "", family))
                    self.module_binding_sites.setdefault(from_file or "", {}).setdefault(local, []).append(
                        (block_id, fact.get("line")))
            if not target_file:
                # A bare specifier (`react`, `os`) resolves to no repo file.
                self.result.external_refs += 1
                if family == "go" and not local and relation == RecordRelations.IMPORTS_FROM.value:
                    # `. "example.org/q"` (the parse does not tell it from `_`): an outside package may define a bare
                    # callee, which `_go_call_result` then cannot tell from the package's own.
                    self.module_bindings.setdefault(from_file or "", {})["."] = self._unplaced(
                        specifier, from_file or "", family)
                continue
            if family == "go":
                # A Go import names a package, a folder of files: an edge to each of its non-test files.
                package_files = self.imports.go_package_files(target_file)
                self.module_imports.setdefault(from_file or "", set()).update(package_files)
                for package_file in package_files:
                    if (package_record := self.index.record_by_file[package_file]):
                        self._add_import_edge(block_id, fact, self._record_key(package_record), relation)
                continue
            self.module_imports.setdefault(from_file or "", set()).add(target_file)
            target_record = self.index.record_by_file[target_file]
            if not target_record:
                continue
            self._add_import_edge(block_id, fact, self._record_key(target_record), relation)

        # Symbol-level imports bind a local name and, when the symbol is in the
        # repo, become an edge to the definition itself.
        for block_id, fact in work:
            if fact.get("relation") == RecordRelations.IMPORTS.value:
                self.resolving = self.index.record_by_block[block_id]
                self._bind_symbol_import(block_id, fact)
        self.resolving = None

    def _bind_symbol_import(self, block_id: str, fact: dict) -> None:
        record_id = (self.index.record_by_block[block_id] or "")
        from_file = self.index.file_by_record[record_id] or ""
        name = fact.get("toName") or ""
        family = self.index.family_by_block[block_id] or lang_family(None, from_file)
        specifier = fact.get("qualifiedPrefix") or ""
        if name == _STAR:  # binds no one name: _follow_reexport and the imported-modules rung read it
            source = self.imports.resolve(specifier, from_file, family)
            if source and rules_for(family).star_import_obeys_all:
                self.star_imports.setdefault(from_file, set()).add(source)
            return
        local = fact.get("localName") or name
        bindings = self.symbol_bindings.setdefault(from_file, {})
        self.symbol_binding_sites.setdefault(from_file, {}).setdefault(local, []).append((block_id, fact.get("line")))
        target_file = self.imports.resolve(specifier, from_file, family)
        if not target_file:
            # A package import (`requests`, `lodash`). Matching the name across
            # the repo instead is how `from requests import get` used to land
            # on a repo `get` and an import of `logging` on audit/logging.py.
            # `import ax from "axios"`: the module's default export, whatever this file calls it.
            bindings[local] = self._unplaced(specifier, from_file, family,
                                             "default" if fact.get("context") == "default" else name)
            self.result.external_refs += 1
            return
        # A Rust `impl Foo` block shares its type's name but is never what `use m::Foo` imports.
        skip_impls = rules_for(family).impl_blocks_name_their_type

        def defined_in(file_path: str) -> list[str]:
            return [cid for cid in self.index.candidates(name)
                    if self.index.file_by_block[cid] == file_path
                    and not (skip_impls and self.index.rows[cid].kind == "impl")]

        # JS/TS: the named module's own top-level definition comes first: one `export { b } from "./x"` beside
        # `export const a` does not make the module a barrel for `a`.
        candidates = [cid for cid in defined_in(target_file) if not self._parent_of(cid)] if family == "js" else []
        if not candidates:
            target_file = self.imports.walk_barrel_chain(target_file, self.re_exports)
            candidates = defined_in(target_file)
        top_level = [cid for cid in candidates if not self._parent_of(cid)]
        candidates = top_level or candidates
        if len(candidates) > 1 and family == "js":
            # TS declaration merging: `interface Event` and `namespace Event` are one name;
            # bind the declaration, and `Event.map()` finds the namespace beside it.
            declared = [cid for cid in candidates if self.index.rows[cid].kind != "module"]
            if len(declared) > 1:
                # A value merged with a type (`const Kind` beside `type Kind`): the type.
                declared = [cid for cid in declared if self.index.rows[cid].kind != "field"]
            candidates = declared if len(declared) == 1 else candidates
        # A member, not a nested type: `import a.Outer.Inner` still names Inner.
        owner = (self._parent_of(candidates[0])
                 if candidates and family == "jvm" and candidates[0] not in self.index.type_blocks
                 else None)
        if owner and all(self._parent_of(cid) == owner for cid in candidates):
            # `import static ...Preconditions.checkNotNull` brings in every overload,
            # and the statement names the class, so the edge goes to Preconditions.
            candidates = candidates[:1]
        if len(candidates) == 1:
            bindings[local] = candidates[0]
            self._add_import_edge(block_id, fact, self._block_key(owner or candidates[0]),
                                  RecordRelations.IMPORTS.value)
            return
        if candidates:
            self.result.ambiguous_skipped += 1
            return
        reexported = self._follow_reexport(target_file, name, family)
        if reexported:
            # `from django.urls import reverse`: the package re-exports it from base.py.
            bindings[local] = reexported
            self._add_import_edge(block_id, fact, self._block_key(reexported), RecordRelations.IMPORTS.value)
            return
        submodule = self._python_submodule(specifier, name, from_file, family)
        if submodule:
            # `from app.analytics import jobs`: the name is a module, not a symbol.
            self.module_bindings.setdefault(from_file, {})[local] = self.module_binding_at.setdefault(from_file, {})[(block_id, local)] = submodule
            self.module_binding_sites.setdefault(from_file, {}).setdefault(local, []).append(
                (block_id, fact.get("line")))
            self.module_imports.setdefault(from_file, set()).add(submodule)
            self._add_import_edge(block_id, fact, self._record_key(self.index.record_by_file[submodule]),
                                  RecordRelations.IMPORTS_FROM.value)
        elif self._star_withholds(target_file, name, family):
            # `from pkg import hidden` where pkg's `from .m import *` leaves `hidden` out (m's `__all__`, or a
            # leading `_`): an ImportError, never a call into m. Checked after the submodule: Python falls back
            # to importing `pkg.hidden` when the attribute is missing. It hides the name, naming no library.
            bindings[local] = ExternalRef("", name)
        elif family == "py":
            # A module-level value (`apps = Apps()`), or a name the file re-exports:
            # calls on it are typed from that file's assignment.
            self.value_imports.setdefault(from_file, {})[local] = (target_file, name)
        # Otherwise the file re-exports the name from elsewhere (a Python
        # `__init__`); it stays unbound and resolves by the weaker rules.

    def _unplaced(self, specifier: str, from_file: str, family: str | None, name: str = "") -> ExternalRef:
        """What an import the resolver cannot place binds: the outside library it names, or, for a path that
        starts in the repo (Rust `crate::m`), a ref naming no library, which hides the name all the same."""
        return ExternalRef("" if self.imports.in_repo(specifier, from_file, family) else specifier, name)

    def _python_submodule(self, specifier: str, name: str, from_file: str,
                          family: str | None) -> str | None:
        if family != "py" or not specifier:
            return None
        joined = f"{specifier}{name}" if specifier.endswith(".") else f"{specifier}.{name}"
        target = self.imports.resolve(joined, from_file, family)
        return target if (self.index.record_by_file[target] is not None) else None

    def _parent_of(self, block_id: str) -> str | None:
        row = self.index.rows[block_id]
        return row.parent_block_id if row else None

    def _collect_re_exports(self) -> None:
        """Barrel hops, read from every row rather than the re-resolve slice.

        `walk_barrel_chain` looks up barrels an incremental run is not
        re-resolving, so building this from `work` alone would stop the walk at
        the barrel and drop the import edge to the defining module.
        """
        for block_id, row in self.index.rows.items():
            from_file = row.file_path or ""
            if not from_file:
                continue
            for fact in row.pending_edges:
                if fact.get("relation") != RecordRelations.RE_EXPORTS.value:
                    continue
                family = (self.index.family_by_block[block_id]
                          or lang_family(None, from_file))
                target_file = self.imports.resolve(
                    fact.get("toName") or "", from_file, family
                )
                if target_file:
                    self.re_exports.setdefault(from_file, set()).add(target_file)

    # -- evidence -------------------------------------------------------

    def _kind(self, block_id: str) -> str | None:
        if block_id.__class__ is Cand:
            return block_id.kind
        return row.kind if (row := self.index.rows[block_id]) is not None else None

    def _family_of(self, block_id: str) -> str | None:
        if block_id.__class__ is Cand:
            return block_id.family
        return (self.index.family_by_block[block_id]
                or lang_family(None, self.index.file_by_block[block_id]))

    def _has_module_evidence(self, candidate_id: str, call_site_file: str) -> bool:
        """The call site's file imports the module that defines the candidate.

        Deliberately not "imports some symbol of that name": that matched any
        same-named definition, so an imported `validate` lent its evidence to a
        same-directory decoy.
        """
        row = self.index.rows[candidate_id]
        return row is not None and (row.file_path or "") in self.module_imports.get(call_site_file, ())

    # -- steps 4/6/7: everything else ------------------------------------

    def resolve_rest(self, work: list[tuple[str, dict]]) -> None:
        # Added after every written call: a caller that also calls the wrapped function directly keeps that edge.
        wrapped: list[tuple[str, str, int | None]] = []
        flooded = self._flooded_dispatch_sites(work)
        for block_id, fact in work:
            if fact.get("context") == _DISPATCH and (block_id, fact.get("line")) in flooded:
                continue
            self.resolving = self.index.record_by_block[block_id]
            relation = fact.get("relation")
            if relation == _LEGACY_EXTENDS:
                relation = RecordRelations.INHERITS.value
            if relation in _MODULE_RELATIONS or relation == RecordRelations.IMPORTS.value:
                continue
            name = fact.get("toName") or ""
            if not name:
                continue

            record_id = (self.index.record_by_block[block_id] or "")
            call_file = self.index.file_by_record[record_id] or ""
            family = self.index.family_by_block[block_id]

            if fact.get("restrictToFile"):
                target = self._resolve_within_record(record_id, name)
                if target:
                    self._add_edge(
                        self._source_key(block_id, fact), self._block_key(target), relation,
                        confidence=CONFIDENCE_EXTRACTED, line=fact.get("line"),
                    )
                else:
                    self.result.unresolved += 1
                continue

            if fact.get("context") in (CONSTRUCT, INITIALIZER):
                qualifier = fact.get("qualifiedPrefix")
                target = self._initialized_base(block_id, name, qualifier, record_id, family) \
                    if fact["context"] == INITIALIZER else self._constructed_type(name, qualifier, record_id, family)
                if target:
                    self._add_edge(self._source_key(block_id, fact), self._block_key(target), relation,
                                   confidence=CONFIDENCE_EXTRACTED, line=fact.get("line"), resolution=RESOLUTION_TYPE)
                else:
                    self.result.unresolved += 1
                continue

            if fact.get("context") in (READ, WRITE):
                # `obj.name` / `obj.name = v` runs a property's getter / setter; a plain attribute runs nothing, and
                # a property found only by its name is no evidence. Neither counts as an unresolved call.
                if name not in self._accessor_names:
                    continue
                counts = self.result.unresolved, self.result.ambiguous_skipped, self.result.external_refs
                target, confidence, resolution = self._resolve_member_call(block_id, fact, record_id)
                self.result.unresolved, self.result.ambiguous_skipped, self.result.external_refs = counts
                for one in (target if isinstance(target, list) else [target] if target else []):
                    if resolution == RESOLUTION_NAME or not self.index.rows[one].is_accessor:
                        continue
                    owner = self.index.rows[one].parent_block_id
                    getter, setter = self._property_roles(owner, name) if owner else (one, None)
                    accessor = setter if fact["context"] == WRITE else getter
                    if accessor and self.index.rows[accessor].is_accessor:
                        self._add_edge(self._source_key(block_id, fact), self._block_key(accessor), relation,
                                       confidence=confidence, line=fact.get("line"), resolution=resolution,
                                       context=fact["context"])
                continue

            if fact.get("isMemberCall"):
                target, confidence, resolution = self._resolve_member_call(block_id, fact, record_id)
                if not target and not _is_external(resolution) and relation == RecordRelations.CALLS.value:
                    target, confidence, resolution = self._extension_method(fact, record_id, family)
                targets = target if isinstance(target, list) else [target] if target else []
                if relation == _INDIRECT:
                    # A value hands over a callable; `self.text` on a property, here or inherited, reads it now.
                    # `self.cursor` that no type places is an attribute likelier than another class's method.
                    targets = [one for one in targets
                               if one in self.index.callable_blocks and not self.index.rows[one].is_accessor
                               and resolution != RESOLUTION_NAME]
                elif resolution == RESOLUTION_TYPE and not rules_for(family).typed_calls_reach_fields:
                    # Python's `app_container.config_service()` on a dependency-injector provider field is no call
                    # of the field.
                    targets = [one for one in targets
                               if one in self.index.type_blocks or one in self.index.callable_blocks]
                if targets:
                    for one in targets:
                        self._add_edge(
                            self._source_key(block_id, fact), self._block_key(one), relation,
                            confidence=confidence, line=fact.get("line"), resolution=resolution,
                            context=fact.get("context"),
                        )
                elif _is_external(resolution) or not self.index.candidates(name):
                    # `resp.json()` on a third-party object -- the method name
                    # exists nowhere in the repo.
                    self.result.external_refs += 1
                    self._note_external(block_id, relation, resolution)
                else:
                    self.result.unresolved += 1
                continue

            if fact.get("context") == _EMBEDS:
                continue  # Go embedding feeds method lookup (_base_types_of), not the heritage graph
            if relation == RecordRelations.CALLS.value and not fact.get("qualifiedPrefix"):
                # The preprocessor runs first: a call through a function-like macro calls what it expands to.
                is_macro, target = self._through_wrapper(name, record_id, call_file, family, fact.get("line"))
                if target:
                    wrapped.append((self._source_key(block_id, fact), self._block_key(target), fact.get("line")))
                if is_macro:
                    continue

            if relation == RecordRelations.CALLS.value and rules_for(family).constant_receivers and name[:1].isupper():
                # Ruby `User.new` (the parser names the class): the class the constant names, looked up as a call on it.
                # None found (`Logger.new`) goes on to the name ladder.
                qualifier = fact.get("qualifiedPrefix")
                target = self._ruby_constructed(block_id, name, qualifier, call_file, family)
                if target:
                    # Evidence as the name ladder grades it: a written path or this file's class, else a name.
                    resolution = RESOLUTION_QUALIFIER if qualifier else (
                        RESOLUTION_SAME_FILE if self.index.file_by_block[target] == call_file else RESOLUTION_NAME)
                    self._add_edge(self._source_key(block_id, fact), self._block_key(target), relation,
                                   confidence=CONFIDENCE_INFERRED if resolution == RESOLUTION_NAME
                                   else CONFIDENCE_EXTRACTED, line=fact.get("line"), resolution=resolution)
                    continue
            if relation in _CALL_RELATIONS and rules_for(family).bare_call_reaches_method == "same_class":
                # `getPet(id)` inside a Java method is `this.getPet(id)`: the class's
                # own method or an inherited one, before any guess by name.
                owner = self._enclosing_type(block_id)
                target = self._self_method(block_id, owner, name) if owner else None
                # `new Builder()` inside Builder names the class, not its constructor.
                if target and not self._is_constructor(target):
                    self._add_edge(
                        self._source_key(block_id, fact), self._block_key(target), relation,
                        confidence=CONFIDENCE_EXTRACTED, line=fact.get("line"),
                        resolution=RESOLUTION_TYPE,
                    )
                    continue
                if rules_for(family).bare_calls_stay_in_scope and not fact.get("qualifiedPrefix") and name[:1].islower():
                    # Ruby's `params` in a controller is an inherited library method: another file's `def params`
                    # is never it. Besides the class chain only this file's defs of the same class or module (one
                    # in `class << self`) or its top level are in scope.
                    top = next((cid for cid in self._defined_in(call_file, name) if owner
                                and cid in self.index.callable_blocks and self._enclosing_type(cid) == owner),
                               None) or self._top_level_in_file(call_file, name)
                    if top in self.index.callable_blocks:
                        self._add_edge(self._source_key(block_id, fact), self._block_key(top), relation,
                                       confidence=CONFIDENCE_EXTRACTED, line=fact.get("line"),
                                       resolution=RESOLUTION_SAME_FILE)
                    elif self.index.candidates(name):
                        self.result.unresolved += 1
                    else:
                        self.result.external_refs += 1
                    continue
            if family == "py" and relation in _CALL_RELATIONS and not fact.get("qualifiedPrefix"):
                target = self._class_body_name(block_id, name, fact)
                if target:
                    self._add_edge(self._source_key(block_id, fact), self._block_key(target), relation,
                                   confidence=CONFIDENCE_EXTRACTED, line=fact.get("line"),
                                   resolution=RESOLUTION_SAME_FILE, context=fact.get("context"))
                    continue
            source = self._source_key(block_id, fact)
            if (relation in _TYPE_RELATIONS and rules_for(family).enclosing_type
                    and block_id not in self.index.type_blocks):
                # `impl Trait for Engine` is Engine's heritage, wherever the impl is written; an
                # impl on a type outside the repo (`impl Ext for Vec<T>`) is nobody's.
                owner = self._hooked_type(block_id)
                if not owner:
                    continue
                source = self._block_key(owner)
            if fact.get("context") == PRELUDE:
                # `impl Copy for X`: std's Copy unless this file binds or defines a repo trait so named.
                target, confidence, resolution = self._shadowing_trait(call_file, name)
                if not target:
                    self.result.external_refs += 1
                    continue
            else:
                target, confidence, resolution = self._resolve_direct(
                    name, call_file, family, relation, fact.get("qualifiedPrefix"),
                    type_args=fact.get("typeArgs"), caller=block_id, line=fact.get("line"),
                )
            if not target:
                self._note_external(block_id, relation, resolution)
                continue
            heritage = self._heritage_relation(relation, block_id, target)
            self._add_edge(
                source, self._block_key(target), heritage,
                confidence=confidence, line=fact.get("line"), resolution=resolution,
                context=fact.get("context"),
            )
            # Only a Ruby heritage edge can be an `extend` (the overrides pass reads no other): kept for no other edge.
            if heritage in _TYPE_RELATIONS and rules_for(family).modules_are_mixins:
                key = (source, self._block_key(target), heritage)
                if fact.get("context") != SINGLETON_MIXIN:
                    self._instance_heritage.add(key)
                    self.singleton_mixins.discard(key)
                elif key not in self._instance_heritage:
                    self.singleton_mixins.add(key)
            if source != self._source_key(block_id, fact):
                # Written from an owner's point of view: any other file's impl of the same type may write this very edge, so
                # which fact's data it keeps depends on the order the files are resolved in (see ``claim_owner_edges``).
                self.owner_sourced.add((source, self._block_key(target), heritage))
        for source, target, line in wrapped:
            self._add_edge(source, target, RecordRelations.CALLS.value, confidence=CONFIDENCE_INFERRED, line=line,
                           resolution=RESOLUTION_WRAPPER)

    def _note_external(self, block_id: str, relation: str, resolution: object) -> None:
        """A call into a library this file imports by name."""
        if relation == RecordRelations.CALLS.value and _is_external(resolution) and resolution.specifier:
            self.external_refs_by_block.setdefault(block_id, set()).add(str(resolution))

    def _flooded_dispatch_sites(self, work: list[tuple[str, dict]]) -> set[tuple[str, int | None]]:
        """`COMMANDS[k]()` sites (block, line) whose table holds more values than a guess may
        weigh: linking each would flood impact from one line, so they link none, counted."""
        sites: dict[tuple[str, int | None], int] = {}
        for block_id, fact in work:
            if fact.get("context") == _DISPATCH:
                site = (block_id, fact.get("line"))
                sites[site] = sites.get(site, 0) + 1
        flooded = {site for site, values in sites.items() if values > _MAX_HEURISTIC_CANDIDATES}
        self.result.ambiguous_skipped += len(flooded)
        return flooded

    def _shadowing_trait(self, file_path: str, name: str) -> tuple[str | None, str, str | None]:
        """The repo trait a prelude name means in *file_path*: the one its import binds, else the one it
        defines; (None, ...) when neither is a trait, so the name is the standard library's."""
        bound = self.symbol_bindings.get(file_path, {}).get(name)
        if bound and (row := self.index.rows[bound]) is not None and row.kind == "trait":
            return bound, CONFIDENCE_EXTRACTED, RESOLUTION_IMPORT
        own = [cid for cid in self._defined_in(file_path, name) if self.index.rows[cid].kind == "trait"]
        if len(own) == 1:
            return own[0], CONFIDENCE_EXTRACTED, RESOLUTION_SAME_FILE
        return None, CONFIDENCE_INFERRED, None

    def _heritage_relation(self, relation: str, source: str, target: str) -> str:
        """`INHERITS` becomes `IMPLEMENTS` when the base turns out to be a contract.

        Only decidable here. The parser sees `class Foo(ABC)` and can emit the
        base's NAME; whether that name is an interface is known once it
        resolves to a block. A base that resolves to nothing stays `INHERITS` --
        a third-party class we cannot inspect is not evidence of a contract,
        and neither is an interface extending another one.
        """
        if relation != RecordRelations.INHERITS.value or self._declared_interface(source):
            return relation
        return (RecordRelations.IMPLEMENTS.value if self._is_interface(target)
                else relation)

    def _declared_interface(self, block_id: str) -> bool:
        row = self.index.rows[block_id]
        return bool(row) and (row.kind or "").lower() in _INTERFACE_KINDS

    def _is_interface(self, block_id: str) -> bool:
        """Whether a resolved type block is an interface or an abstract base."""
        cached = self._interface_memo.get(block_id)
        if cached is not None:
            return cached
        row = self.index.rows[block_id]
        verdict = bool(row) and (
            (row.kind or "").lower() in _INTERFACE_KINDS
            or any(
                fact.get("relation") in _TYPE_RELATIONS and fact.get("context") != _EMBEDS
                and (fact.get("toName") or "") in _ABSTRACT_BASE_NAMES
                for fact in row.pending_edges
            )
        )
        self._interface_memo[block_id] = verdict
        return verdict

    # -- step 7b: overrides ---------------------------------------------

    def link_overrides(self, records: set[str]) -> None:
        """``C.m --OVERRIDES--> B.m`` for every resolved base that defines ``m``.

        The base does not have to be an interface. A call typed as the base
        still lands on the base method, and this edge is what an inbound walk
        follows to the implementation. If the direct base does not define the
        method, the nearest ancestor that does is the target, so a middle class
        that only inherits ``run`` does not hide ``A.run`` from ``C``. A middle
        class that defines ``run`` stops the walk: ``C.run`` overrides
        ``B.run``, and ``B.run`` overrides ``A.run``.

        Runs after `resolve_rest`, over the heritage edges it just wrote. The
        subclass's heritage fact and its methods live in the same record, so an
        incremental run that re-resolves a subclass re-derives its overrides in
        the same pass.
        """
        methods_by_owner = self.index.methods_by_owner
        # `Task IHandler.Handle(..)` beside `Task Handle(T e)`: the explicit one implements IHandler.Handle,
        # so the type's own same-named member does not.
        # An explicit impl names its interface with its arity (`IHandler`0` beside an `IHandler<T>` base).
        # Only those of the records being resolved are read (a heritage edge's child and the impls below both belong to them):
        # walking every explicit impl of the repo would read a repo-sized table once per unit.
        interfaces = {b: _split_arity(interface, self._family_of(b))
                      for record in sorted(records) for b in (self.index.blocks_by_record[record] or ())
                      if (interface := self.index.explicit_impls[b]) is not None}
        explicitly = {(self.index.rows[b].parent_block_id, self.index.rows[b].name, interface)
                      for b, interface in interfaces.items()}

        def name_and_arity(type_block: str | None) -> tuple[str | None, int] | None:
            row = self.index.rows[type_block or ""]
            return (row.name, row.type_param_count) if row is not None else None

        def declaring_type(method: str) -> tuple[str | None, int] | None:
            return name_and_arity(self.index.rows[method].parent_block_id)

        for from_key, to_key, relation in list(self.edges):
            if relation not in _TYPE_RELATIONS or (from_key, to_key, relation) in self.singleton_mixins:
                continue  # a Ruby `extend M` gives singleton methods, which no instance method overrides
            base = to_key.rpartition("/")[2]
            child = from_key.rpartition("/")[2]
            # The base chain read here is the child's dependency, as in `resolve_rest`.
            self.resolving = self.index.record_by_block[child]
            for method_name, block_id in methods_by_owner.of(child):
                # Start at the base, not the child: the child's own method
                # would otherwise match and the edge would be a self-loop.
                base_method = self._resolve_self_method(base, method_name, prefer_body=False)
                if not base_method or base_method == block_id \
                        or (child, method_name, declaring_type(base_method)) in explicitly:
                    continue
                self._add_edge(
                    self._block_key(block_id), self._block_key(base_method),
                    RecordRelations.OVERRIDES.value,
                    # Proven, not guessed: a heritage edge the parser extracted
                    # plus an exact name match on the base chain.
                    confidence=CONFIDENCE_EXTRACTED, line=None, resolution=RESOLUTION_TYPE,
                )
        for block_id, interface in interfaces.items():
            row = self.index.rows[block_id]
            if row.record_id not in records:
                continue
            self.resolving = row.record_id
            # `Task IHandler.Handle(..)` overrides IHandler's Handle: the nearest base of its type so named,
            # direct or reached through another interface (`class C : IDerived`, `IDerived : IA`).
            named = next((t for t, _ in self._type_chain(row.parent_block_id or "")
                          if t != row.parent_block_id and name_and_arity(t) == interface), None)
            target = self._resolve_self_method(named, row.name or "", prefer_body=False) if named else None
            if target and target != block_id:
                self._add_edge(self._block_key(block_id), self._block_key(target), RecordRelations.OVERRIDES.value,
                               confidence=CONFIDENCE_EXTRACTED, line=None, resolution=RESOLUTION_TYPE)
        self.resolving = None

    def _class_body_name(self, block_id: str, name: str, fact: dict) -> str | None:
        """A bare name in a Python class body (a field's value, a decorator of a method) reads the class namespace
        first, top-down: the class's own definition of *name* above the use. A method body never sees it."""
        row = self.index.rows[block_id]
        if row is None or not row.parent_block_id or row.parent_block_id not in self.index.type_blocks \
                or (row.kind in CALLABLE_KINDS and fact.get("context") != DECORATOR) or fact.get("nestedScope"):
            return None
        line = fact.get("line") or 0
        indirect = fact.get("relation") == _INDIRECT
        # Every definition of *name*, a later-rebound one too (`C.f#2`): the use sees the one above it.
        rows = self.index.rows
        above = [(rows[cid].start_line or 0, cid) for cid in self.index.blocks_by_record[row.record_id] or ()
                 if rows[cid].name == name and cid != block_id and rows[cid].parent_block_id == row.parent_block_id
                 and (cid in self.index.callable_blocks or not indirect and cid in self.index.type_blocks)
                 and (rows[cid].start_line or 0) < line]
        if not above:
            return None
        above.sort()
        found = above[-1][1]
        if rows[found].is_accessor:   # `left = left_expr` after `@left_expr.setter` names the property: its getter
            found = next((cid for _, cid in reversed(above)
                          if "setter" not in (mods := rows[cid].modifiers) and "deleter" not in mods), found)
        return found

    def _property_roles(self, owner: str, name: str, seen: frozenset[str] = frozenset()) -> tuple[str | None, str | None]:
        """(getter, setter) of the property *name* class *owner* ends up with, from its same-named definitions in
        order: `@property` starts one, `@x.getter` / `@x.setter` replace a part, `@Base.x.setter` copies Base's first
        (`.deleter` keeps both)."""
        if (owner, name) in self._property_cache:
            return self._property_cache[owner, name]
        rows = self.index.rows
        getter = setter = None
        if owner not in seen and (owner_row := rows[owner]) is not None:
            defs = sorted((rows[b].start_line or 0, b) for b in self.index.blocks_by_record[owner_row.record_id] or ()
                          if rows[b].parent_block_id == owner and rows[b].name == name)
            for _, block_id in defs:
                mods = rows[block_id].modifiers
                donor = next((m[len(PROPERTY_DONOR):] for m in mods if m.startswith(PROPERTY_DONOR)), None)
                if donor is not None:
                    getter, setter = self._donor_roles(owner, donor, name, seen | {owner})
                elif "getter" not in mods and "setter" not in mods and "deleter" not in mods:
                    getter, setter = block_id, None   # a new binding
                if "getter" in mods:
                    getter = block_id
                elif "setter" in mods:
                    setter = block_id
        if not seen:
            self._property_cache[owner, name] = getter, setter
        return getter, setter

    def _donor_roles(self, owner: str, donor: str, name: str, seen: frozenset[str]) -> tuple[str | None, str | None]:
        """The (getter, setter) `@<donor>.x.setter` copies: the base named *donor*'s property, else the nearest
        base's."""
        bases = [base for base, _ in self._type_chain(owner) if base != owner]
        last = donor.rpartition(".")[2]
        named = [base for base in bases if (row := self.index.rows[base]) is not None and row.name == last]
        found = next((found for base in (*named, *bases)
                      if (found := self._resolve_self_method(base, name, prefer_body=False))), None)
        parent = self.index.rows[found].parent_block_id if found else None
        return self._property_roles(parent, name, seen) if parent else (None, None)

    def _resolve_within_record(self, record_id: str, name: str) -> str | None:
        for block_id in (self.index.blocks_by_record[record_id] or ()):
            row = self.index.rows[block_id]
            if row and row.name == name and block_id not in self.index.shadowed:
                return block_id
        return None

    def _through_wrapper(self, name: str, record_id: str, call_file: str, family: str | None,
                         line: int | None) -> tuple[bool, str | None]:
        """(whether *name* is a function-like macro the call sees, the one repo function its expansion calls).

        Nested macros are expanded, a name already being expanded is a function (as the preprocessor leaves
        it), and a callee no repo file defines (a builtin, libc) is left out. Anything else -- two functions,
        a repo name that does not resolve, nesting past the bound -- makes no edge.
        """
        callees = self._macro_callees(name, record_id, call_file, family, line)
        if callees is None:
            return False, None
        reached: set[str] = set()
        if self._expand(callees, record_id, call_file, family, line, frozenset({name}), 1, reached) \
                and len(reached) == 1:
            return True, next(iter(reached))
        self.result.wrappers_unresolved += 1
        return True, None

    def _expand(self, callees: list[str], record_id: str, call_file: str, family: str | None, line: int | None,
                seen: frozenset[str], depth: int, reached: set[str]) -> bool:
        """Add the repo functions *callees* reach to *reached*; False when the expansion cannot be followed."""
        if depth > _MAX_MACRO_DEPTH:
            return False
        for callee in callees:
            inner = None if callee in seen else self._macro_callees(callee, record_id, call_file, family, line)
            if inner is not None:
                if not self._expand(inner, record_id, call_file, family, line, seen | {callee}, depth + 1, reached):
                    return False
                continue
            # Resolved as the call itself would be, without counting it: no fact of the file names it.
            counted, self.result = self.result, EdgeBuildResult()
            try:
                target, _, _ = self._resolve_direct(callee, call_file, family, RecordRelations.CALLS.value)
            finally:
                self.result = counted
            if target:
                reached.add(target)
            elif any(cid in self.index.callable_blocks for cid in self.index.candidates(callee)):
                return False
        return True

    def _macro_callees(self, name: str, record_id: str, call_file: str, family: str | None,
                       line: int | None) -> list[str] | None:
        """What the function-like macro *name* calls, as a call at *line* of *call_file* sees it: defined above
        the call in its file or anywhere in its macro scope. None when the call sees no such macro, or its own
        file defines a function so named (the macro is #undef'd there, or the call is written `(f)(x)`)."""
        scope = rules_for(family).macro_scope
        if scope is None:
            return None
        own = _macro_entry((self.index.macro_table_by_record[record_id] or {}).get(name))
        own_callees = own[1] if own and (line is None or own[0] < line) else None
        if call_file not in self._scoped_macros:
            seen: dict[str, list[str]] = {}
            for path in scope(self.index, call_file):
                for macro, raw in (self.index.macro_table_by_record[(self.index.record_by_file[path] or "")] or {}).items():
                    entry = _macro_entry(raw)
                    if entry:  # defined in two headers: what either calls
                        seen[macro] = list(dict.fromkeys([*seen.get(macro, ()), *entry[1]]))
            self._scoped_macros[call_file] = seen
        scoped = self._scoped_macros[call_file].get(name)
        if (own_callees is None and scoped is None) \
                or self._eligible(self._defined_in(call_file, name), family, RecordRelations.CALLS.value):
            return None
        return list(dict.fromkeys([*(own_callees or ()), *(scoped or ())]))

    def _resolve_direct(self, name: str, call_file: str, family: str | None,
                        relation: str, qualified_prefix: str | None = None, *, type_args: int | None = None,
                        caller: str | None = None, line: int | None = None,
                        ) -> tuple[str | None, str, str | ExternalRef | None]:
        """Name -> definition, strongest evidence first.

        An import binding decides outright; then a dotted qualifier, a
        same-file definition, an imported module defining the name; a bare-name
        guess comes last and is only ever INFERRED.
        """
        bound = self.symbol_bindings.get(call_file, {}).get(name) if not qualified_prefix else None
        if bound is not None and self._own_definition_wins(call_file, name, caller, family,
                                                           self.symbol_binding_sites, line):
            bound = None
        if _is_external(bound):
            self.result.external_refs += 1
            return None, CONFIDENCE_INFERRED, bound
        if (bound and (family is None or self._family_of(bound) == family)
                and (relation not in _TYPE_RELATIONS or bound in self.index.type_blocks)):
            if relation == _INDIRECT and bound not in self.index.callable_blocks:
                return None, CONFIDENCE_INFERRED, None  # an imported class or constant, passed along
            return bound, CONFIDENCE_EXTRACTED, RESOLUTION_IMPORT
        rules = rules_for(family)
        modules_bound = self.module_bindings.get(call_file, {}) if not bound and not qualified_prefix else {}
        if (name in modules_bound and rules.module_binding_is_the_module
                and not self._own_definition_wins(call_file, name, caller, family, self.module_binding_sites, line)):
            # `import * as message from "./message"`, `const f = require("./f")`, `from django.core.mail import
            # message`, `import time`: the name is that module, never a same-named definition elsewhere; where a
            # module can be a function or class (CommonJS), the module's own top-level definition of that name.
            module = modules_bound[name]
            if _is_external(module) and module.specifier:
                # `import requests; requests(url)`, `const debug = require("debug"); debug()`: the library itself.
                self.result.external_refs += 1
                return None, CONFIDENCE_INFERRED, module
            target = (self._top_level_in_file(module, name)
                      if not _is_external(module) and rules.module_may_be_callable else None)
            if target and (relation != _INDIRECT or target in self.index.callable_blocks):
                return target, CONFIDENCE_EXTRACTED, RESOLUTION_MODULE
            self.result.unresolved += 1
            return None, CONFIDENCE_INFERRED, None

        if qualified_prefix and rules.qualified_path_separator and relation in _CALL_RELATIONS:
            # `helpers::f()`, `crate::a::f()`: the path names the function, wherever the file's `use`s lead;
            # `convert::usize()` beside an inline `mod convert { .. }` is that module's.
            inline = self._namespace_member("", qualified_prefix.removeprefix("self::"), name,
                                            (self.index.record_by_file[call_file] or ""))
            if inline:
                return inline, CONFIDENCE_EXTRACTED, RESOLUTION_SAME_FILE
            return self._qualified_path_target(f"{qualified_prefix}{rules.qualified_path_separator}{name}",
                                               name, call_file, family, relation)

        if qualified_prefix and relation in _TYPE_RELATIONS:
            # `class C(pkg.B)` with `from .x import A as B` in pkg: the re-export names A, and nothing is called B.
            # Read as `_resolve_type_name` reads the base chain, so INHERITS and inherited calls agree.
            module = self._module_binding(call_file, qualified_prefix, caller)
            hit = self._defined_or_reexported(module, name) if module else None
            if hit in self.index.type_blocks:
                return hit, CONFIDENCE_EXTRACTED, RESOLUTION_QUALIFIER

        if not self.index.candidates(name):
            # Nothing in the repo defines this name at all: a third-party or
            # stdlib reference, not a resolution failure.
            self.result.external_refs += 1
            return None, CONFIDENCE_INFERRED, None

        if qualified_prefix:
            # `pkg.mod.Parent` and `Outer.Inner` are evidence the bare name is
            # not. A qualifier that does not leave exactly one candidate is
            # ignored, so an unresolved module path falls through below.
            pinned = self._prefix_candidates(
                self._linkable(self._eligible(self.index.candidates(name), family, relation), call_file, family),
                qualified_prefix, call_file, family, caller,
            )
            if pinned:
                return pinned[0], CONFIDENCE_EXTRACTED, RESOLUTION_QUALIFIER
            if (relation in _TYPE_RELATIONS or relation in _CALL_RELATIONS) and rules.qualified_types_pin_or_external:
                self.result.external_refs += 1
                return None, CONFIDENCE_INFERRED, None

        if qualified_prefix and rules.qualified_path_separator and relation in _TYPE_RELATIONS:
            # `impl sqlx::FromRow for X`: the whole path names the definition, and a path the
            # family's resolver cannot place is outside the repo, never a same-named repo type.
            return self._qualified_path_target(f"{qualified_prefix}{rules.qualified_path_separator}{name}",
                                               name, call_file, family, relation)

        same_file = self._eligible(self._defined_in(call_file, name), family, relation)
        if rules.lexical_module_scope and relation in _CALL_RELATIONS:
            # A bare JS/TS call never reaches a method: that takes `this.` or a receiver.
            same_file = [cid for cid in same_file if self.index.rows[cid].kind != "method"]
        if same_file:
            candidates, confidence, resolution = same_file, CONFIDENCE_EXTRACTED, RESOLUTION_SAME_FILE
        else:
            modules = set(self.module_imports.get(call_file, ())) if rules.bare_names_from_imported_modules else set()
            if rules.implicit_scope:
                modules.update(rules.implicit_scope(self.index, call_file))
            stars = self.star_imports.get(call_file, set())
            imported = self._eligible(
                [cid for module in sorted(modules) for cid in self._defined_in(module, name)
                 if module not in stars or self._star_exports(module, name)],
                family, relation,
            )
            imported = self._nearest_scope_level(imported, call_file, rules)
            inferred = self._linkable(self._eligible(
                [cid for module in (rules.inferred_scope(self.index, call_file) if rules.inferred_scope else ())
                 for cid in self._defined_in(module, name)], family, relation), call_file, family) \
                if not imported else []
            if imported:
                candidates, confidence, resolution = imported, CONFIDENCE_EXTRACTED, RESOLUTION_MODULE
            elif inferred:
                candidates, confidence, resolution = inferred, CONFIDENCE_INFERRED, RESOLUTION_MODULE
            elif any(self._defined_in(module, name) for module in stars):
                # `from lib import *` where lib defines `hidden` outside its `__all__` (or `_under`): the star
                # import binds no such name, so neither does a guess by name.
                self.result.unresolved += 1
                return None, CONFIDENCE_INFERRED, None
            elif relation == _INDIRECT or (rules.lexical_module_scope and relation in _CALL_RELATIONS):
                # ES modules have no implicit cross-module scope: without an
                # import the call cannot be reaching this definition. A value
                # with no evidence is likelier a variable than a function, so it
                # is never guessed by name either.
                self.result.unresolved += 1
                return None, CONFIDENCE_INFERRED, None
            else:
                every = self.index.candidates(name)
                if len(every) > _MAX_HEURISTIC_CANDIDATES:
                    self.result.ambiguous_skipped += 1
                    return None, CONFIDENCE_INFERRED, None
                candidates = self._linkable(self._eligible(every, family, relation), call_file, family)
                if not candidates:
                    self.result.unresolved += 1
                    return None, CONFIDENCE_INFERRED, None
                confidence, resolution = CONFIDENCE_INFERRED, RESOLUTION_NAME

        candidates = prefer_non_test(candidates, self.index.file_by_block, call_file)
        candidates = self._by_arity(candidates, type_args, family)
        candidates = path_proximity_winner(candidates, self.index.file_by_block, call_file)
        if len(candidates) != 1:
            self.result.ambiguous_skipped += 1
            return None, confidence, None
        return candidates[0], confidence, resolution

    def _library_member(self, path: str, call_file: str, family: str | None) -> ExternalRef | None:
        """The library item an unplaced path calls, named as a call through a module binding names it: through
        the file's binding of its head (`use std::thread; thread::spawn()` is `std::thread:spawn`), else, for a
        path whose head is no repo name, the path itself (`serde_json::to_string()` is `serde_json:serde_json.
        to_string`). None for a repo path the resolver cannot place."""
        separator = rules_for(family).qualified_path_separator or "."
        head, _, rest = path.partition(separator)
        if not rest:
            return None
        binding = self.module_bindings.get(call_file, {}).get(head)
        if binding is None:  # not `or`: an ExternalRef is falsy
            binding = self.symbol_bindings.get(call_file, {}).get(head)
        if _is_external(binding):
            return binding.member(rest.replace(separator, ".")) if binding.specifier else None
        if binding is not None or self.imports.in_repo(path, call_file, family):
            return None
        module, _, item = path.rpartition(separator)
        return ExternalRef(module, module.rpartition(separator)[2]).member(item)

    def _qualified_path_target(self, path: str, name: str, call_file: str, family: str | None,
                               relation: str) -> tuple[str | None, str, str | ExternalRef | None]:
        """The definition *path* names in the file the family's resolver places it in: the one whose qualified
        name is the path's longest tail there (`a::testing::f` is `testing.f`, in an inline `mod testing`, before
        a top-level `f`). A path the resolver cannot place is outside the repo, never a same-named definition."""
        separator = rules_for(family).qualified_path_separator or "."
        defining = self.imports.resolve(path, call_file, family)
        if not defining:
            self.result.external_refs += 1
            return None, CONFIDENCE_INFERRED, self._library_member(path.removeprefix(separator), call_file, family)
        segments = path.split(separator)
        tails = {".".join(segments[i:]): i for i in range(len(segments))}
        in_file = sorted((tails[tail], cid) for cid in self._eligible(self.index.candidates(name), family, relation)
                         if self.index.file_by_block[cid] == defining
                         and (tail := (self.index.rows[cid].qualified_name or "").partition(":")[2]) in tails)
        if not in_file or (len(in_file) > 1 and in_file[0][0] == in_file[1][0]):
            return None, CONFIDENCE_INFERRED, None
        return in_file[0][1], CONFIDENCE_EXTRACTED, RESOLUTION_QUALIFIER

    def _named_in(self, record_id: str | None, name: str) -> list[str]:
        """The blocks of one file with this name."""
        if not record_id:
            return []
        if self._nested_names:
            held = (self._by_record_name[record_id] or {}).get(name)
            if held is None:
                return []
            return list(held) if isinstance(held, list) else [held]
        return list(self._by_record_name[(record_id, name)] or ())

    def _defined_in(self, file_path: str, name: str) -> list[str]:
        record_id = self.index.record_by_file[file_path]
        return self._named_in(record_id, name)

    def _eligible(self, candidates: list[str], family: str | None, relation: str) -> list[str]:
        """Same language family; a type for a type relation, a callable for a call."""
        if family:
            candidates = [cid for cid in candidates if self._family_of(cid) == family]
        if relation in _TYPE_RELATIONS:
            if rules_for(family).modules_are_mixins:  # Ruby: `include M` is a module, `< B` a class, never the other
                if relation == RecordRelations.IMPLEMENTS.value:
                    return [cid for cid in candidates if self._kind(cid) == "module"]
                return [cid for cid in candidates if cid in self.index.type_blocks]
            typed = [cid for cid in candidates if cid in self.index.type_blocks]
            return typed or candidates
        if relation in _CALL_RELATIONS:
            if rules_for(family).bare_call_reaches_method == "never":
                candidates = [cid for cid in candidates if (cid.kind if cid.__class__ is Cand else
                              (r.kind if (r := self.index.rows[cid]) is not None else None)) != "method"]
            # Class exclusion: `select(Model)` is not a call to Model.
            callable_only = [cid for cid in candidates
                             if cid in self.index.callable_blocks and not self._is_constructor(cid)]
            if callable_only or relation == _INDIRECT:  # a class passed as a value is not run
                return callable_only
            # `Foo()` / `new Foo()` calls the type, which is where a constructor
            # call points in every language; a field or variable never is (P-3).
            return [cid for cid in candidates if cid in self.index.type_blocks]
        return candidates

    def _linkable(self, candidates: list[str], call_file: str, family: str | None) -> list[str]:
        """Without the internal-linkage definitions (`static` C functions) outside *call_file*'s translation unit;
        none at all when one may be in it (unknown): the other candidates are then no safer a guess."""
        same_unit = rules_for(family).same_unit
        if same_unit is None:
            return candidates
        verdicts = {cid: same_unit(self.index, call_file, self.index.file_by_block[cid] or "")
                    for cid in candidates if STATIC in self.index.rows[cid].modifiers}
        if None in verdicts.values():
            return []
        return [cid for cid in candidates if verdicts.get(cid, True)]

    def _is_constructor(self, block_id: str) -> bool:
        """A method named for its type (Java, C#, C++, Kotlin): the call names the type."""
        if block_id.__class__ is Cand:
            return block_id.ctor
        row = self.index.rows[block_id]
        if row is None or row.kind not in ("method", "constructor") or not row.qualified_name:
            return False
        # `method:img.Resizer.Resizer`: its owner is the segment before its name,
        # whether the method sits in the class body or is defined out of line.
        path = row.qualified_name.partition(":")[2].split(".")
        return len(path) >= 2 and path[-2] == row.name

    def _resolve_module_qualified_call(self, fact: dict, record_id: str) -> str | None:
        """`import analysis; analysis.analyze_game()`.

        The receiver is a module, not a typed variable, so the type table can
        never carry it. Resolve the receiver as an import specifier instead and
        look the name up among that file's own definitions.
        """
        receiver = fact.get("receiver")
        name = fact.get("toName") or ""
        if not receiver or not name:
            return None

        from_file = self.index.file_by_record[record_id] or ""
        family = lang_family(None, from_file)
        # Only a module this file imports: an untyped variable (`def run(config):
        # config.load()`) would otherwise bind to any repo file of that name.
        imported = self.module_imports.get(from_file, ())
        bound = receiver.split(".", 1)[0] in self.module_bindings.get(from_file, {})
        # The full dotted prefix first (`pkg.mod.fn()`), then the bare receiver.
        for specifier in filter(None, (fact.get("qualifiedPrefix"), receiver)):
            target_file = self.imports.resolve(specifier, from_file, family)
            if not target_file or not (bound or target_file in imported):
                continue
            target_file = self.imports.walk_barrel_chain(target_file, self.re_exports)
            hit = self._defined_or_reexported(target_file, name)
            if hit:
                return hit
        return None

    def _resolve_member_call(self, block_id: str, fact: dict, record_id: str,
                             ) -> tuple[str | list[str] | None, str, str | ExternalRef | None]:
        """`obj.method()` -- find the receiver's type, then its method.

        Returns ``(target, confidence, resolution)``, the target a list when the
        receiver's type is a union alias (one per member); a resolution of
        an ExternalRef with no target means the receiver is a third-party or
        stdlib module (`logging.getLogger`), and names what was called.
        """
        name = fact.get("toName") or ""
        receiver_type = fact.get("receiverType")
        receiver = fact.get("receiver")
        scoped = bool(fact.get("headType")) and fact.get("qualifiedPrefix") == receiver
        # `a.f().g()` keeps `f()` as the receiver, which would match a bare `function f()`'s
        # return type; the chain is evaluated whole below instead.
        chained_call = receiver.endswith(")") and fact.get("qualifiedPrefix") != receiver if receiver else False
        family = self._family_of(block_id)
        rules = rules_for(family)
        if not receiver_type and receiver and not scoped and not chained_call and rules.file_wide_receiver_types:
            receiver_type = self._types(record_id).get(receiver)
        if receiver_type and receiver_type.startswith("=") and family == "go":
            return self._go_call_result(receiver_type[1:], name, record_id)
        if receiver_type and receiver_type.startswith("=") and rules.typed_receiver_chains:
            state = self._chain_type(receiver_type[1:], record_id, self._enclosing_type(block_id), family)
            if state:   # a known value: its method or none (`self.f.take()` on an `Option<Foo>` field is Option's)
                return self._call_on(state, name, record_id) or None, CONFIDENCE_INFERRED, RESOLUTION_TYPE
            # Else what the file's table says the last name is (`self.client` typed by the field `client`), a guess
            # by name that says nothing of how this use holds it: its wrapper mark goes.
            # shortcut: also for a local the chain stands for (`let b = make(); b.build()` when `make()` cannot be
            # typed), where another fn's same-named variable may be wrong; scope the guess if such calls show up.
            file_wide = self._types(record_id).get(receiver) if receiver and not chained_call else None
            receiver_type = _split_mark(file_wide)[1] if file_wide else None
        if rules.typed_receiver_chains and receiver_type and _split_mark(receiver_type)[0]:
            mark, receiver_type = _split_mark(receiver_type)
            if mark == HELD or name in _POINTER_METHODS:
                return None, CONFIDENCE_INFERRED, None   # the wrapper's own method: `opt.map(..)`, `arc.clone()`
        type_record = record_id
        if receiver_type and receiver_type.startswith(FIXTURE_MARK):  # only Python's parser writes it
            receiver_type, type_record = self._fixture_type(receiver_type[len(FIXTURE_MARK):], record_id)
        if receiver_type and receiver_type.startswith("=") and family == "py":
            # The parser's chain for what the receiver holds where it is read (`=self.http.execute()`, `=make()`).
            owner = self._expr_type(receiver_type[1:], record_id, self._enclosing_type(block_id))
            if owner:
                return self._methods_on(owner, name) or None, CONFIDENCE_INFERRED, RESOLUTION_TYPE
            call_file = self.index.file_by_record[record_id] or ""
            if receiver and receiver.isidentifier() and (receiver in self.module_bindings.get(call_file, {})
                                                         or receiver in self.symbol_bindings.get(call_file, {})):
                return None, CONFIDENCE_INFERRED, None  # a local the chain could not type still shadows an import
        # C++ `auto& cfg = DBConfig::GetConfig(ctx); cfg.Set()`: a local the initializer types (`=` alone when the
        # parser could not read it), which shadows any field so named.
        initialized = rules.evaluated_receivers and bool(receiver_type) and receiver_type.startswith("=")
        initializer = receiver_type[1:] if initialized else None
        if receiver_type and (receiver_type.startswith("=") or receiver_type.endswith("[]")):
            receiver_type = None
        if initializer:
            owner = self._expr_type(initializer, record_id, self._enclosing_type(block_id))
            if owner:
                return self._methods_on(owner, name) or None, CONFIDENCE_INFERRED, RESOLUTION_TYPE
        if initialized:  # not evaluated: what the file declares the name with, if one thing (never a field)
            declared = self._types(record_id).get(receiver or "") or ""
            if declared.startswith("=") and declared[1:] and declared[1:] != initializer:
                owner = self._expr_type(declared[1:], record_id, self._enclosing_type(block_id))
                if owner:
                    return self._methods_on(owner, name) or None, CONFIDENCE_INFERRED, RESOLUTION_TYPE
            receiver_type = declared if declared and not declared.startswith("=") else None
        if not receiver_type and not initialized and rules.implicit_member_receivers and receiver \
                and fact.get("qualifiedPrefix") in (receiver, f"this->{receiver}", f"this.{receiver}"):
            field_type = self._field_of_enclosing_type(block_id, receiver)
            if field_type:
                target = self._methods_on(field_type, name) or (self._through_arrow(
                    field_type, name, self._field_of_enclosing_type(block_id, receiver, suffix="<>"))
                    if fact.get("arrow") else None)
                return target or None, CONFIDENCE_INFERRED, RESOLUTION_TYPE
        if not receiver_type and receiver in rules.self_receivers:
            owner = self._enclosing_type(block_id)
            if owner:
                target = self._self_method(block_id, owner, name)
                if target or family != "py":
                    return target, CONFIDENCE_INFERRED, RESOLUTION_TYPE
                # A mixin calling a method its concrete classes supply.
                return self._py_unique_method(name, fact, record_id)
        two_arg = _PY_SUPER.fullmatch(receiver or "") if family == "py" else None
        if not receiver_type and (receiver in rules.super_receivers or two_arg):
            # `super().__init__()`, `super.save()`: the nearest base that defines it. A declared
            # interface is never one (C# `base.`, Java `super.`, PHP `parent::`); a Python ABC is a class.
            # `super(C, self).m()` starts above C, which need not be the enclosing class.
            owner = self._enclosing_type(block_id)
            start = owner
            if two_arg:
                named = self._type_candidates(two_arg.group(1), record_id, family)
                start = named[0] if len(named) == 1 else None
            if family == "py" and owner and start:
                # The classes after `start` in the enclosing class's MRO: `super(A, self)` in
                # `Child(A, B)` reaches B even though A does not inherit it.
                mro = self._py_mro(owner)
                order = mro[mro.index(start) + 1:] if start in mro else self._py_mro(start)[1:]
                for cls in order:
                    target = self.index.method_index[(cls, name)] or self._method_by_owner_name(cls, name)
                    if target:
                        return target, CONFIDENCE_INFERRED, RESOLUTION_TYPE
                return None, CONFIDENCE_INFERRED, None
            for base in self._base_types_of(start) if start else ():
                if self._declared_interface(base):
                    continue
                target = self._resolve_self_method(base, name)
                if target:
                    return target, CONFIDENCE_INFERRED, RESOLUTION_TYPE
            return None, CONFIDENCE_INFERRED, None
        if not receiver_type and receiver:
            bound = self._resolve_bound_receiver(receiver, name, record_id, fact.get("qualifiedPrefix"))
            if bound is not None:
                return bound
        if not receiver_type and receiver and rules.constant_receivers \
                and _RUBY_CONSTANT.fullmatch(fact.get("qualifiedPrefix") or ""):
            # Terminal: a known constant without that class-level method (`User.where`, ActiveRecord's) is none.
            target = self._on_ruby_constant(block_id, fact["qualifiedPrefix"], record_id, family,
                                            lambda part: self._singleton_method(part, name))
            return target, CONFIDENCE_INFERRED, RESOLUTION_TYPE if target else None
        chain = fact.get("qualifiedPrefix")
        if family not in ("js", "py"):
            # C++ evaluates a written chain or call (`engine()->f()`); a plain `x.f()` was typed above.
            chain = c_family_parser.dotted(chain) if rules.evaluated_receivers and chain \
                and (chain != receiver or chain.endswith(")")) else None
        if not receiver_type and chain:
            # `this._editor.getModel().getValue()`, `c.run()` with `const c = Ctl.get(e)`; C++ `cfg.root()->child()`.
            head_type = fact.get("headType")
            if head_type == "=" and rules.evaluated_receivers:
                # C++ `auto& i = info[k]; i.app->f()`: what the file declares the head with, if one thing.
                head = _SEGMENT.match(chain)
                head_type = self._types(record_id).get(head.group()) if head else None
                head_type = None if head_type == "=" else head_type
            # Python: the head is a name the parser saw in its scope and could not type, never the file table's.
            owner = self._expr_type(chain, record_id, self._enclosing_type(block_id),
                                    head_type=head_type, head_type_arg=fact.get("headTypeArg"),
                                    scoped_head=family == "py" and not rules.file_wide_receiver_types)
            if owner:
                target = self._methods_on(owner, name)
                if target:
                    return target, CONFIDENCE_INFERRED, RESOLUTION_TYPE
        if not receiver_type:
            target = self._resolve_module_qualified_call(fact, record_id)
            if target or family != "py":
                return target, CONFIDENCE_INFERRED, RESOLUTION_MODULE if target else None
            if name in _PY_BUILTIN_METHODS:
                return None, CONFIDENCE_INFERRED, ExternalRef("")  # a container's method: no repo code, no library
            last = (fact.get("qualifiedPrefix") or receiver or "").rsplit(".", 1)[-1]
            call_file = self.index.file_by_record[record_id] or ""
            named = (self._py_named_like(last, name, call_file)
                     if _SEGMENT.fullmatch(last) and last not in ("self", "cls") else None)
            if named and self._py_reachable(call_file, named):
                return self._resolve_self_method(named, name), CONFIDENCE_INFERRED, RESOLUTION_NAME
            return self._py_unique_method(name, fact, record_id)

        if family == "go":
            return self._resolve_go_method(receiver_type, name, record_id)
        if "|" in receiver_type:  # `e: A | B`
            found: dict[str, None] = {}
            for member in receiver_type.split("|"):
                candidates = self._type_candidates(member, type_record, family)
                target = self._methods_on(candidates[0], name) if len(candidates) == 1 else None
                found.update(dict.fromkeys(target if isinstance(target, list) else [target] if target else []))
            return list(found) or None, CONFIDENCE_INFERRED, RESOLUTION_TYPE
        if rules.constant_receivers and _RUBY_CONSTANT.fullmatch(receiver_type):
            # Not `_type_candidates`: `User` beside an `Admin::User` is no ambiguity for Ruby's constant lookup.
            target = self._on_ruby_constant(block_id, receiver_type, record_id, family,
                                            lambda part: self._ruby_instance_method(part, name))
            return target, CONFIDENCE_INFERRED, RESOLUTION_TYPE
        type_candidates = self._type_candidates(receiver_type, type_record, family)
        if len(type_candidates) != 1:  # god-node guard
            if type_candidates:
                self.result.ambiguous_skipped += 1
            return None, CONFIDENCE_INFERRED, None
        target = self._methods_on(type_candidates[0], name)
        if self._out_of_scope(type_candidates[0], target, record_id):
            target = None
        if not target and fact.get("arrow") and fact.get("headTypeArg") \
                and self._resolve_self_method(type_candidates[0], "operator->"):
            pointee = self._type_candidates(fact["headTypeArg"], record_id, family)
            target = self._through_arrow(type_candidates[0], name, pointee[0] if len(pointee) == 1 else None)
        return target or None, CONFIDENCE_INFERRED, RESOLUTION_TYPE

    def _out_of_scope(self, owner: str, method: str | list[str] | None, record_id: str) -> bool:
        """Whether *method*, found on the impls the repo writes for an outside type (`_foreign_impls`), is a trait's
        the calling file does not bring into scope: `v.push(x)` on a `Vec` is Vec's own push, not the push of a
        repo trait implemented for Vec, unless the file uses that trait (under any name, `as _` too)."""
        row = self.index.rows[owner]
        if row is None or row.kind != "impl" or not isinstance(method, str):
            return False
        parent = self.index.rows[self.index.rows[method].parent_block_id or ""] if (self.index.rows[method] is not None) \
            else None
        if parent is None:
            return False
        if parent.kind != "impl":
            traits = [parent.key]   # a trait's default method, reached through an impl of it
        elif not any(fact.get("relation") in _TYPE_RELATIONS for fact in parent.pending_edges):
            return False   # an inherent impl: the type is the repo's own, defined where the index does not see
        else:
            # That impl's own trait (not every impl's on the type); one outside the repo (`impl AsRef<X> for
            # String`) is std's trait method, which no repo trait in scope makes the repo's.
            traits = self._declared_bases(parent.key)
        call_file = self.index.file_by_record[record_id] or ""
        visible = set(self.symbol_bindings.get(call_file, {}).values())
        return not any(t in visible or self.index.file_by_block[t] == call_file for t in traits)

    def _through_arrow(self, owner: str, name: str, pointee: str | None) -> str | None:
        """`x->open()` on `optional_ptr<Conn> x` (*pointee* Conn), whose type has no `open` but an `operator->`:
        Conn's `open`."""
        if not pointee or pointee.startswith("[]") or not self._resolve_self_method(owner, "operator->"):
            return None
        target = self._methods_on(pointee, name)
        return target if isinstance(target, str) else None

    def _constructed_type(self, name: str, qualifier: str | None, record_id: str, family: str | None) -> str | None:
        """The one class a construction names (`new ns::Conn(..)`, `Conn c(..)`): among the types the file sees,
        narrowed by the written qualifier, else by name alone. Never an alias or an enum: an alias's constructor is
        what it aliases (`v_atomicCounter n(0)` runs std::atomic's), and `new v_char8[n]` runs none."""
        scope = rules_for(family).type_scope
        call_file = self.index.file_by_record[record_id] or ""
        seen = scope(self.index, call_file, name, f"{qualifier}::{name}" if qualifier else None) if scope else []
        if not seen:
            seen = self._type_candidates(name, record_id, family)
        if qualifier:  # `std::string s(..)` is never a repo `class string`, however unique, nor `std::hash` one
            seen = [t for t in seen if self._written_as(t, qualifier, name) and not c_family_parser.in_std(qualifier)]
        return seen[0] if len(seen) == 1 and self.index.rows[seen[0]].kind in _CLASS_KINDS else None

    def _initialized_base(self, block_id: str, name: str, qualifier: str | None, record_id: str,
                          family: str | None) -> str | None:
        """What a constructor's `: Name(..)` constructs: the enclosing class itself (a delegating constructor), else
        its base so named (the written qualifier picks between same-named ones), else a class the file sees. A member
        of the class so named (`: m_count(0)`) is initialized, not constructed: None."""
        owner = self._enclosing_type(block_id)
        if owner and any(self.index.rows[cid].parent_block_id == owner and self.index.rows[cid].kind == "field"
                         for cid in self.index.candidates(name)):
            return None
        found = [t for t in ([owner, *self._base_types_of(owner)] if owner else ())
                 if self.index.rows[t].name == name and self.index.rows[t].kind in _CLASS_KINDS]
        found = [t for t in found if not qualifier or self._written_as(t, qualifier, name)]
        return found[0] if found else self._constructed_type(name, qualifier, record_id, family)

    def _written_as(self, block_id: str, qualifier: str, name: str) -> bool:
        """Whether *block_id*'s qualified name ends with the path written at the call (`ns::Conn`)."""
        path = (self.index.rows[block_id].qualified_name or "").partition(":")[2]
        return f".{path}".endswith(f".{c_family_parser.dotted(qualifier)}.{name}")

    def _field_of_enclosing_type(self, block_id: str, field_name: str, suffix: str = "") -> str | None:
        """The type block of *field_name* on the class *block_id* is a method of (or a base declaring it); *suffix*
        `<>` asks for its type's argument instead (`optional_ptr<Conn> m_c`: Conn)."""
        owner = self._enclosing_type(block_id)
        found = self._member_type(owner, field_name, 0, suffix) if owner else None
        return found if found and not found.startswith("[]") else None

    def _extension_method(self, fact: dict, record_id: str, family: str | None,
                          ) -> tuple[str | None, str, str | None]:
        """`services.AddCatalog()`: the extension method of that name the file sees whose `this` type is the
        receiver's, else one whose `this` type may be (unknown on either side, generic, or a base of the
        receiver's type); path proximity only breaks a tie among those."""
        hook = rules_for(family).extension_methods
        call_file = self.index.file_by_record[record_id] or ""
        visible = hook(self.index, call_file, fact.get("toName") or "") if hook else []
        if not visible:
            return None, CONFIDENCE_INFERRED, None
        receiver = fact.get("receiver")
        receiver_type = fact.get("receiverType") or (
            (self.index.type_table_by_record[record_id] or {}).get(receiver) if receiver else None)
        if receiver_type:
            exact = [cid for cid in visible if self._extended_type(cid) == _split_arity(receiver_type, family)[0]]
            accepted = self._receiver_type_names(receiver_type, record_id, family)
            if exact:
                visible = exact
            elif accepted is not None:  # else a type outside the repo (`List<T>`): its bases are unseen
                visible = [cid for cid in visible if self._extended_type(cid) in (None, *accepted)
                           or self.index.rows[cid].type_param_count]
        found = path_proximity_winner(visible, self.index.file_by_block, call_file)
        return (found[0], CONFIDENCE_INFERRED, RESOLUTION_EXTENSION) if len(found) == 1 \
            else (None, CONFIDENCE_INFERRED, None)

    def _extended_type(self, block_id: str) -> str | None:
        """The `this T` type an extension method extends, from its `this:T` modifier."""
        return next((m[5:] for m in self.index.rows[block_id].modifiers if m.startswith("this:")), None)

    def _receiver_type_names(self, type_name: str, record_id: str, family: str | None) -> set[str] | None:
        """*type_name* and the names of every base of the one repo type it means; None when it means no
        single repo type, so its bases are unknown."""
        candidates = self._type_candidates(type_name, record_id, family)
        if len(candidates) != 1:
            return None
        return {_split_arity(type_name, family)[0]} | {
            self.index.rows[t].name or "" for t, _ in self._type_chain(candidates[0])}

    def _fixture_type(self, name: str, record_id: str) -> tuple[str | None, str]:
        """(type, the record whose imports name it) of the pytest fixture *name* a test parameter receives:
        the calling file's own, else the nearest conftest.py above it, as pytest looks them up."""
        call_file = self.index.file_by_record[record_id] or ""
        key = f"{_FIXTURE_KEY}{name}"
        folder, here = call_file.rpartition("/")[0], record_id
        while True:
            typ = self._types(here).get(key) if here else None
            if typ:
                return typ, here
            if folder is None:
                return None, record_id
            here = self.index.record_by_file[f"{folder}/conftest.py" if folder else "conftest.py"]
            folder = (folder.rpartition("/")[0] if "/" in folder else "") if folder else None

    def _imported_from_outside(self, call_file: str, name: str) -> bool:
        """`from requests import Session`, or an import the resolver cannot place: no repo class so named."""
        return _is_external(self.symbol_bindings.get(call_file, {}).get(name))

    def _type_candidates(self, type_name: str, record_id: str, family: str | None) -> list[str]:
        """The types *type_name* can mean in a file: the one it imports or defines, if any. A C# type-table
        name carries its type-argument count (`IHandler`1`; none written is 0)."""
        if rules_for(family).qualified_path_separator:
            placed = self._placed_type_candidates(type_name, record_id, family)
            if placed is not None:
                return placed
            type_name = type_name.rpartition(rules_for(family).qualified_path_separator)[2]
        type_name, arity = _split_arity(type_name, family)
        call_file = self.index.file_by_record[record_id] or ""
        if family == "py" and self._imported_from_outside(call_file, type_name):
            return []
        type_candidates = [
            cid for cid in self.index.type_candidates(type_name)
            if family is None or self._family_of(cid) == family
        ]
        type_candidates = self._by_arity(type_candidates, arity, family)
        if len(type_candidates) > 1:
            bound = self.symbol_bindings.get(call_file, {}).get(type_name)
            local = [cid for cid in type_candidates
                     if (self.index.rows[cid] is not None) and self.index.rows[cid].file_path == call_file]
            scope = rules_for(family).type_scope
            if bound in type_candidates:
                type_candidates = [bound]
            elif len(local) == 1:
                type_candidates = local
            elif scope:
                type_candidates = scope(self.index, call_file, type_name, None) or type_candidates
        return type_candidates

    def _placed_type_candidates(self, type_name: str, record_id: str, family: str | None) -> list[str] | None:
        """`_type_candidates` where paths name items (`qualified_path_separator`): the decided answer, or None to
        go on by the bare name. `ast::Expr` is the type the path places, as a `use` of it would; a path outside the
        repo (`reqwest::Client`) or a name a `use` binds outside it is no repo type. A type `use`d under another
        name (`use s::Daemon as DaemonSettings`) is that type; with none of that name, the impls the repo writes
        for a type it does not define (`impl PathBufExt for PathBuf`) stand for it."""
        separator = rules_for(family).qualified_path_separator or ""
        call_file = self.index.file_by_record[record_id] or ""
        if separator in type_name:
            defining = self.imports.resolve(type_name, call_file, family)
            if not defining and not self.imports.in_repo(type_name, call_file, family):
                return []
            type_name = type_name.rpartition(separator)[2]
            placed = [cid for cid in self.index.candidates(type_name)
                      if cid in self.index.type_blocks and self.index.file_by_block[cid] == defining]
            if len(placed) == 1:
                return placed
        named = [cid for cid in self.index.candidates(type_name)
                 if cid in self.index.type_blocks and self._family_of(cid) == family]
        if not named and rules_for(family).impl_blocks_name_their_type:
            if (bound := self.symbol_bindings.get(call_file, {}).get(type_name)) in self.index.type_blocks:
                return [bound]
            return self._foreign_impls(type_name)[:1]
        outside = self._outside_imports_of(call_file, family).get(type_name)
        if outside and not self._in_repo_copy(outside, named):
            # shortcut: a repo trait impl on the outside type (`impl Ext for reqwest::Client`) is lost too;
            # upgrade when receiver typing keeps the outside type's path.
            return []
        return None

    def _outside_imports_of(self, file_path: str, family: str | None) -> dict[str, str]:
        """Local name -> outside path, for each name the file's `use`s bind outside the repo (`use reqwest::Client`),
        read from its own import facts: no binding of the file is needed, so no other file joins an incremental
        build for it."""
        if file_path not in self._outside_imports:
            found: dict[str, str] = {}
            for block_id in (self.index.blocks_by_record[(self.index.record_by_file[file_path] or "")] or ()):
                for fact in self.index.rows[block_id].pending_edges:
                    if fact.get("relation") != RecordRelations.IMPORTS.value:
                        continue
                    local, specifier = fact.get("localName") or fact.get("toName") or "", fact.get("qualifiedPrefix") or ""
                    found.pop(local, None)   # the last `use` of a name binds it
                    if not self.imports.resolve(specifier, file_path, family) \
                            and not self.imports.in_repo(specifier, file_path, family):
                        found[local] = specifier
            self._outside_imports[file_path] = found
        return self._outside_imports[file_path]

    def _in_repo_copy(self, specifier: str, candidates: list[str]) -> bool:
        """Whether an import the resolver cannot place still names repo code: a candidate's path has a folder
        or file named like its first segment (a vendored copy of the crate)."""
        package = specifier.split("::", 1)[0]
        for cid in candidates:
            parts = (self.index.rows[cid].file_path or "").split("/") if (self.index.rows[cid] is not None) else []
            if package and parts and (package in parts[:-1] or parts[-1].rsplit(".", 1)[0] == package):
                return True
        return False

    def _expr_type(self, expr: str, record_id: str, this_type: str | None, depth: int = 0, *,
                   head_type: str | None = None, array: bool = False,
                   head_type_arg: str | None = None, scoped_head: bool = False) -> str | None:
        """The type block a JS/TS receiver expression evaluates to, or None.

        Walks `a.b().c` left to right through the parser's type tables: a
        variable's declared type or initializer, a field's type on its owner (or a
        base), a method's or function's declared return type. Each table is read
        in its own file, so a type name resolves against that file's imports.
        *head_type* is the first name's type in the calling function, when the
        parser saw one. An array of T is `[]T`, returned only when *array*; an
        `xs[*]` expression is one element of `xs`. With *scoped_head*, a bare head
        is not looked up in the file's type table.
        """
        element = expr.endswith("[*]")
        if element:
            expr = expr[:-3]
        key = (record_id, this_type, expr, head_type, head_type_arg, element, scoped_head)
        if key not in self._expr_memo:
            self._expr_memo[key] = None  # a cycle (`a = a.next`) resolves to nothing
            self._expr_memo[key] = self._eval_expr(expr, record_id, this_type, depth, head_type, head_type_arg,
                                                   scoped_head=scoped_head)
        owner = self._expr_memo[key]
        if element:
            return owner[2:] if owner and owner.startswith("[]") else None
        return owner if array or not owner or not owner.startswith("[]") else None

    def _eval_expr(self, expr: str, record_id: str, this_type: str | None, depth: int,
                   head_type: str | None, head_type_arg: str | None = None, *,
                   scoped_head: bool = False) -> str | None:
        segments = _receiver_segments(expr) if depth < _EXPR_DEPTH else None
        owner = None
        if segments:
            (head, called, first_arg), rest = segments[0], segments[1:]
            py = lang_family(None, self.index.file_by_record[record_id]) == "py"
            if ((head == "this" or (py and head in ("self", "cls"))) and not called) or (py and head == "cls"):
                owner = this_type  # `cls(...)` in a classmethod constructs its class
            elif called and py and len(self._type_candidates(head, record_id, "py")) == 1:
                owner = self._type_candidates(head, record_id, "py")[0]  # `Foo(...).bar()`
            elif called and head in _CLASS_ARG_CALLS and _SEGMENT.fullmatch(first_arg) and first_arg[:1].isupper():
                owner = self._value_type(first_arg, record_id, this_type, depth)
            elif called:
                owner = self._return_type(self._resolve_function(head, record_id), depth)
            elif head_type:
                owner = self._declared_type(head_type, record_id, this_type, depth)
            else:
                owner = self._value_type(head, record_id, this_type, depth, file_wide=not scoped_head)
            # `IObservable<Foo>`'s argument, for a `read(): T` called on it next. A scoped
            # head keeps its own scope's argument: another function's `v` may differ.
            declared_arg = None if called or head == "this" else head_type_arg if head_type else \
                self._types(record_id).get(f"{head}<>")
            type_arg = self._declared_type(declared_arg, record_id, this_type, depth) if declared_arg else None
            for name, called, first_arg in rest:
                if called and name in _CLASS_ARG_CALLS and _SEGMENT.fullmatch(first_arg) and first_arg[:1].isupper():
                    # `accessor.get(IFoo)`, `createInstance(Foo)`: the service or class named,
                    # whatever the receiver's type.
                    owner, type_arg = self._value_type(first_arg, record_id, this_type, depth), None
                    continue
                if owner is None or owner.startswith("[]"):
                    owner = None
                    break
                if called:
                    method = self._resolve_self_method(owner, name)
                    owner = type_arg if self._returns_type_param(method) else self._return_type(method, depth)
                    type_arg = None
                else:
                    owner, type_arg = (self._member_type(owner, name, depth),
                                       self._member_type(owner, name, depth, suffix="<>"))
                    if owner is None and py:
                        # `self.model_admin` -> ModelAdmin
                        owner = self._py_named_like(name, call_file=self.index.file_by_record[record_id])
        return owner

    def _value_type(self, name: str, record_id: str, this_type: str | None, depth: int, *,
                    file_wide: bool = True) -> str | None:
        """A bare name: a typed variable, else a field of the class the code is in (C++ `m_list`), else a class it
        names (`Ctl.get()` is static)."""
        family = lang_family(None, self.index.file_by_record[record_id])
        declared = self._types(record_id).get(name) if file_wide else None
        if declared:
            return self._declared_type(declared, record_id, this_type, depth)
        field = self._member_type(this_type, name, depth) \
            if this_type and rules_for(family).implicit_member_receivers else None
        if field:
            return field
        candidates = self._type_candidates(name, record_id, family)
        if len(candidates) == 1:
            return candidates[0]
        if family != "py" or self._imported_from_outside(self.index.file_by_record[record_id] or "", name):
            return None
        return (self._py_imported_value(record_id, name, depth)
                or self._py_named_like(name, call_file=self.index.file_by_record[record_id]))

    def _py_imported_value(self, record_id: str, name: str, depth: int) -> str | None:
        """The type of a module-level value a Python file imports, read from the
        assignment in the module that defines it (through re-exporting `__init__`s).

        The calling file's own binding is resolved in this build; every later hop
        reads a package `__init__.py`'s IMPORTS facts, as `_follow_reexport` does, so
        an incremental build that did not re-resolve the `__init__` agrees with a full one.
        """
        file = self.index.file_by_record[record_id] or ""
        ref = self.value_imports.get(file, {}).get(name)
        for _ in range(_EXPR_DEPTH):
            if ref is None:
                return None
            file, name = ref
            target_record = self.index.record_by_file[file]
            declared = self._types(target_record).get(name)
            if declared:
                return self._declared_type(declared, target_record, None, depth + 1)
            ref = self._py_init_import(file, name)
        return None

    def _py_init_import(self, file_path: str, name: str) -> tuple[str, str] | None:
        """``(module, name there)`` a package `__init__.py` imports ``name`` from."""
        if not file_path.endswith("__init__.py"):
            return None
        record = self.index.record_by_file[file_path]
        for block_id in (self.index.blocks_by_record[record] or ()):
            row = self.index.rows[block_id]
            for fact in row.pending_edges if row else ():
                if (fact.get("relation") == RecordRelations.IMPORTS.value
                        and (fact.get("localName") or fact.get("toName")) == name):
                    source = self.imports.resolve(fact.get("qualifiedPrefix") or "", file_path, "py")
                    if source and source != file_path:
                        return source, fact.get("toName") or name
        return None

    def _py_named_like(self, name: str, method: str | None = None, call_file: str | None = None) -> str | None:
        """The class an untyped Python name spells, or None: `queryset` is QuerySet,
        `schema_editor` the one base of every `*SchemaEditor`, `old_field` a `*Field`.

        Tried in order: the whole name as an exact class name, then (two words or more)
        as a class-name suffix, then its last word as an exact class name. One word is
        never matched as a suffix: `cursor` is usually a driver's object, not the one
        repo class ending in Cursor. With *method*, only classes that have it count.
        Subclasses fold into their base; a guess needs exactly one class left, or,
        among unrelated classes of that name, exactly one that *call_file* can see
        (a model `field` where only the models package is imported, not the forms one).
        """
        if self._py_classes is None:
            # A function of the scan (kinds, names, families): kept for the build, not rebuilt by every unit's builder.
            built = self.index.__dict__.get("_py_classes_by_name")
            if built is None:
                built = {}
                for cid in self.index.type_blocks:
                    row = self.index.rows[cid]
                    if row is not None and row.name and self._family_of(cid) == "py":
                        built.setdefault(row.name.replace("_", "").lower(), []).append(cid)
                self.index.__dict__["_py_classes_by_name"] = built
            self._py_classes = built
        seen_from = (name, method, call_file)
        if seen_from in self._named_from_memo:
            self._replay_misses(self._named_misses.get(seen_from))
            return self._named_from_memo[seen_from]
        guess, misses = self._captured(lambda: self._named_guess(name, method, call_file))
        self._named_from_memo[seen_from] = guess
        if misses:
            self._named_misses[seen_from] = misses
        return guess

    def _named_guess(self, name: str, method: str | None, call_file: str | None) -> str | None:
        """The one class *call_file* can see that *name* (and *method*) point at; see the caller."""
        memo_key = (name, method)

        def guess_roots() -> list[str]:
            words = [w for w in name.lower().split("_") if w]
            tries = [("".join(words), True)] + ([("".join(words), False), (words[-1], True)] if len(words) > 1 else [])
            roots: list[str] = []
            for key, exact in tries:
                if len(key) <= 3:
                    continue
                hits = self._py_classes.get(key, []) if exact else [
                    cid for norm, cids in self._py_classes.items() if norm.endswith(key) for cid in cids]
                if method:
                    hits = [cid for cid in hits if self._resolve_self_method(cid, method)]
                roots = self._py_roots(hits)
                if roots:
                    break
            return roots

        if memo_key in self._named_memo:
            self._replay_misses(self._named_misses.get(memo_key))
            roots = self._named_memo[memo_key]
        else:
            roots, misses = self._captured(guess_roots)
            self._named_memo[memo_key] = roots
            if misses:
                self._named_misses[memo_key] = misses
        if call_file and not is_test_path(call_file):
            # App code never resolves into a test file, even when one class matches.
            roots = [cid for cid in roots if not is_test_path(self.index.file_by_block[cid] or "")]
        if len(roots) > 1 and call_file:
            roots = [cid for cid in roots if self._py_reachable(call_file, cid)]
        # Several unrelated classes the caller can all see: a guess would be a coin toss.
        return roots[0] if len(roots) == 1 else None

    def _py_reachable(self, call_file: str, target: str) -> bool:
        """Whether a guessed *target* is code *call_file* can see: its own file, a file it
        imports from, or a file under a package it imports (not the top-level package,
        which would cover the whole repo). App code never reaches into test files."""
        target_file = self.index.file_by_block[target] or ""
        if target_file == call_file:
            return True
        if is_test_path(target_file) and not is_test_path(call_file):
            return False
        if call_file not in self._py_reach:
            files = set(self.module_imports.get(call_file, ()))
            files |= {self.index.file_by_block[b] or "" for b in self.symbol_bindings.get(call_file, {}).values()}
            files |= {f for f, _ in self.value_imports.get(call_file, {}).values()}
            files.discard("")
            packages = {f.rsplit("/", 1)[0] + "/" for f in files
                        if f.endswith("__init__.py") and f.count("/") >= 2}
            self._py_reach[call_file] = (files, packages)
        files, packages = self._py_reach[call_file]
        return target_file in files or any(target_file.startswith(p) for p in packages)

    def _py_roots(self, classes: list[str]) -> list[str]:
        """*classes* without those that inherit from another of them."""
        wanted = set(classes)
        roots = []
        for cid in dict.fromkeys(classes):
            seen, queue, inherits = {cid}, list(self._base_types_of(cid)), False
            while queue and not inherits:
                base = queue.pop()
                if base in seen:
                    continue
                seen.add(base)
                inherits = base in wanted
                queue.extend(self._base_types_of(base))
            if not inherits:
                roots.append(cid)
        return roots

    def _py_unique_method(self, name: str, fact: dict, record_id: str) -> tuple[str | None, str, str | ExternalRef | None]:
        """An untyped Python receiver: the method if exactly one class in the repo defines
        that name. A dunder, a name several classes share, or a chain starting at a
        builtin or a third-party import (`os.path.splitext`) stays unresolved."""
        if not name or name.startswith("__") or name in _PY_BUILTIN_METHODS:
            return None, CONFIDENCE_INFERRED, None
        head = re.split(r"[.(\[]", fact.get("qualifiedPrefix") or fact.get("receiver") or "", maxsplit=1)[0]
        call_file = self.index.file_by_record[record_id] or ""
        if head in _PY_BUILTINS or any(map(_is_external, (self.symbol_bindings.get(call_file, {}).get(head),
                                                          self.module_bindings.get(call_file, {}).get(head)))):
            return None, CONFIDENCE_INFERRED, ExternalRef("")
        owners = [cid for cid in self.index.candidates(name)
                  if self._family_of(cid) == "py" and self._parent_of(cid) in self.index.type_blocks]
        if len(owners) != 1 or not self._py_reachable(call_file, owners[0]):
            return None, CONFIDENCE_INFERRED, None
        return owners[0], CONFIDENCE_INFERRED, RESOLUTION_NAME

    def _declared_type(self, declared: str, record_id: str, this_type: str | None, depth: int) -> str | None:
        if declared.startswith("="):
            return self._expr_type(declared[1:], record_id, this_type, depth + 1, array=True)
        is_array = declared.endswith("[]")
        family = lang_family(None, self.index.file_by_record[record_id])
        candidates = self._type_candidates(declared[:-2] if is_array else declared, record_id, family)
        if len(candidates) != 1:
            return None
        return "[]" + candidates[0] if is_array else candidates[0]

    def _member_type(self, owner: str, field_name: str, depth: int, suffix: str = "") -> str | None:
        """`owner.field`: its declared type on the owner or the nearest base declaring it.

        *suffix* `<>` asks for the type argument instead (`Foo` of `IObservable<Foo>`).
        """
        found = self._member_declared(owner, field_name, suffix)
        return self._declared_type(found[0], found[1], found[2], depth) if found else None

    def _member_declared(self, owner: str, field_name: str, suffix: str = "") -> tuple[str, str, str] | None:
        """(declared type, its file's record, the type declaring it) of `owner.field`, on the owner or the nearest
        base declaring it."""
        seen, queue = set(), [owner]
        while queue:
            current = queue.pop(0)
            if current in seen:
                continue
            seen.add(current)
            row = self.index.rows[current]
            if row is not None and row.name:
                declared = self._types(row.record_id).get(f"{row.name}.{field_name}{suffix}")
                if declared:
                    return declared, row.record_id, current
            queue.extend(self._base_types_of(current))
        return None

    def _chain_type(self, chain: str, record_id: str, this_type: str | None, family: str | None) -> str | None:
        """The type block a receiver chain `head.field.method()` evaluates to (`typed_receiver_chains`), or None.

        The head is `self`, a type, a call of a function, an associated function (`T::new()`, `Self::new()`) or a
        module path's function (`db::open()`), or a variable of the file's table; then each field's declared type
        and each method's return type, both read in their own file. A method the type lacks that only passes its
        value on (`unwrap()`, `clone()`) keeps the type.
        """
        key = (record_id, this_type, "=" + chain)
        if key not in self._expr_memo:
            self._expr_memo[key] = None  # a cycle resolves to nothing
            head, *rest = chain.split(".")
            state = self._chain_head(head, record_id, this_type, family)
            for segment in rest:
                if state is None:
                    break
                state = self._chain_step(state, segment, record_id)
            self._expr_memo[key] = state
        return self._expr_memo[key]

    def _chain_head(self, head: str, record_id: str, this_type: str | None, family: str | None) -> str | None:
        if head == "self":
            return this_type
        if not head.endswith("()"):
            # A variable of the file's table (a guess by name, its wrapper mark dropped), or a type the parser put
            # in for a local one (marked as that local holds it).
            file_wide = self._types(record_id).get(head)
            declared = _split_mark(file_wide)[1] if file_wide else (
                head if head.lstrip(HELD + POINTED).rpartition("::")[2][:1].isupper() else None)
            return self._typed(declared, record_id, this_type) if declared else None
        called = head[:-2]
        owner_path, _, name = called.rpartition("::")
        if not owner_path:
            return self._returned(self._resolve_function(called, record_id))
        owner_name = owner_path.rpartition("::")[2]
        if owner_name == "Self" or owner_name[:1].isupper():
            owner = this_type if owner_name == "Self" else self._declared_type(owner_path, record_id, this_type, 0)
            method = self._resolve_self_method(owner, name) if owner else None
            if method is None and (name == "default" or name[:1].isupper()):
                # `T::default()` from `#[derive(Default)]`, which the index does not see, or a variant `E::Io(..)`
                return owner
            return self._returned(method)
        call_file = self.index.file_by_record[record_id] or ""
        target, _, _ = self._qualified_path_target(called, name, call_file, family, RecordRelations.CALLS.value)
        return self._returned(target)

    def _chain_step(self, state: str, segment: str, record_id: str) -> str | None:
        """The chain's value after `.field` or `.method()`. A held value (`?T`: an Option, a Result, a Mutex) has its
        wrapper's methods, the value reached through `unwrap()` and the like; a pointer's (`*T`) are the value's,
        but for the pointer's own (`clone()`, `downgrade()`)."""
        mark, owner = _split_mark(state)
        if not segment.endswith("()"):
            if mark == HELD:
                return None
            found = self._member_declared(owner, segment)
            return self._typed(*found) if found else None
        name = segment[:-2]
        if mark == HELD:
            return owner if name in _UNWRAP_METHODS else state if name in _HOLDER_METHODS else None
        if mark == POINTED and name in _POINTER_METHODS:
            return owner if name in _POINTER_DEREFS else state
        method = self._resolve_self_method(owner, name)
        if method is not None and not self._out_of_scope(owner, method, record_id):
            return self._returned(method)
        return owner if name in _PASS_THROUGH_METHODS else None

    def _call_on(self, state: str, name: str, record_id: str) -> str | list[str] | None:
        """The method `.name()` runs on a chain value; none when it is a wrapper's own (`_chain_step`)."""
        mark, owner = _split_mark(state)
        if mark == HELD or (mark == POINTED and name in _POINTER_METHODS):
            return None
        target = self._methods_on(owner, name)
        return None if self._out_of_scope(owner, target, record_id) else target

    def _typed(self, declared: str, record_id: str, this_type: str | None) -> str | None:
        """A chain value from a type-table entry: the type block, marked by what wraps it (`?`, `*`)."""
        mark, name = _split_mark(declared)
        owner = self._declared_type(name, record_id, this_type, 0)
        return f"{mark}{owner}" if owner else None

    def _returned(self, target: str | None) -> str | None:
        """What a function or method returns, as a chain value."""
        declared, owner = self._declared_return(target)
        if not declared or declared.startswith("<"):
            return None
        return self._typed(declared, self.index.rows[target].record_id, owner)

    def _declared_return(self, target: str | None) -> tuple[str | None, str | None]:
        """(declared return type, owner) of a function or method block."""
        row = self.index.rows[target] if target else None
        if row is None or not row.name:
            return None, None
        owner = self._enclosing_type(target)
        returned = self._returned_class(row)
        if returned:  # C++: on the blocks themselves, so no other file's type table is needed
            return returned, owner
        owner_row = self.index.rows[owner] if owner else None
        key = f"{owner_row.name}.{row.name}()" if owner_row is not None else f"{row.name}()"
        return self._types(row.record_id).get(key), owner

    def _returned_class(self, row: BlockRow) -> str | None:
        """The class a C++ function or method returns (RETURNS), when it and its same-file overloads agree on one:
        the call's arguments are not read, so `void Copy(const S&)` beside `S Copy() const` is S, while `A* get(int)`
        beside `B* get()` is neither."""
        if not rules_for(self._family_of(row.key)).evaluated_receivers:
            return None
        path = _REPEAT_SUFFIX.sub("", row.qualified_name or "")
        found = {w[len(RETURNS):] for cid in self.index.candidates(row.name or "")
                 if (other := self.index.rows[cid]).record_id == row.record_id
                 and _REPEAT_SUFFIX.sub("", other.qualified_name or "") == path
                 for w in other.modifiers if w.startswith(RETURNS)}
        return next(iter(found)) if len(found) == 1 else None

    def _return_type(self, target: str | None, depth: int) -> str | None:
        declared, owner = self._declared_return(target)
        if not declared or declared.startswith("<"):
            return None
        return self._declared_type(declared, self.index.rows[target].record_id, owner, depth)

    def _returns_type_param(self, target: str | None) -> bool:
        """`read(): T` on `IObservable<T>`: what it returns is the receiver's type argument."""
        declared, _ = self._declared_return(target)
        return bool(declared and declared.startswith("<"))

    def _resolve_function(self, name: str, record_id: str) -> str | None:
        """A bare call's function, by import or same-file definition only: no counters, no guessing."""
        call_file = self.index.file_by_record[record_id] or ""
        bound = self.symbol_bindings.get(call_file, {}).get(name)
        if bound in self.index.callable_blocks:
            return bound
        local = [cid for cid in self._defined_in(call_file, name) if cid in self.index.callable_blocks]
        return local[0] if len(local) == 1 else None

    def _namespace_member(self, bound: str, receiver: str, name: str, record_id: str) -> str | None:
        """`Event.map()`: a function in a TS `namespace Event`, in the file the import
        binds (where it often shares its name with an interface) or in this file."""
        bound_row = self.index.rows[bound]
        ns_record, ns_name = (bound_row.record_id, bound_row.name) if bound_row is not None else (record_id, receiver)
        for ns in self._named_in(ns_record, ns_name):
            if self.index.rows[ns].kind != "module":
                continue
            for cid in self._named_in(ns_record, name):
                if self.index.rows[cid].parent_block_id == ns:
                    return cid
        return None

    def _resolve_go_method(self, receiver_type: str, name: str, record_id: str,
                           ) -> tuple[str | None, str, str | ExternalRef | None]:
        """`c.Get()` with `c *Client`: Go names a type by package, so `Client` is
        this package's and `rest.Client` the imported rest package's."""
        call_file = self.index.file_by_record[record_id] or ""
        qualifier, _, type_name = receiver_type.rpartition(".")
        if qualifier:
            package = self.module_bindings.get(call_file, {}).get(qualifier)
            if _is_external(package):
                return None, CONFIDENCE_INFERRED, package.member(f"{type_name}.{name}")
            if not package:
                return None, CONFIDENCE_INFERRED, None
        else:
            package = call_file
        owner = self._defined_or_reexported(package, type_name)
        if owner not in self.index.type_blocks:
            return None, CONFIDENCE_INFERRED, None
        # INFERRED as for every language: the type table is per file, not per scope.
        return self._promoted_method(owner, name), CONFIDENCE_INFERRED, RESOLUTION_TYPE

    def _go_call_result(self, call: str, name: str, record_id: str,
                        ) -> tuple[str | None, str, str | ExternalRef | None]:
        """`x := F(); x.m()` (the parser's `=F()`, `=pkg.F()`, `=F()#k` for result k): m on F's declared result,
        read and resolved in F's own file. A callee outside the repo, ambiguous or without a recorded result leaves
        no edge: never the file table's guess by the receiver's name, which is another function's variable."""
        if not call:   # `=`: a local the parser saw bound but could not type; never the package of that name
            return None, CONFIDENCE_INFERRED, None
        call_file = self.index.file_by_record[record_id] or ""
        call, _, position = call.partition("#")
        qualifier, _, function = call.removesuffix("()").rpartition(".")
        package = self.module_bindings.get(call_file, {}).get(qualifier) if qualifier else call_file
        files = self.imports.go_package_files(package) if package and not _is_external(package) else []
        if not qualifier and call_file not in files:
            # A _test.go file sees its own names and its package's other test files' helpers too.
            folder = call_file.rpartition("/")[0]
            bound = {v.rpartition("/")[0] for v in self.module_bindings.get(call_file, {}).values() if isinstance(v, str)}
            if "." in self.module_bindings.get(call_file, {}) or any(
                    f.rpartition("/")[0] not in bound and self._go_function_in_file(f, function)
                    for f in self.module_imports.get(call_file, ())):
                # A package imported with no name (`. "q"`) that defines F: in a `package p_test` file F is q's, and
                # the builder does not know the package clause, so neither p's F nor q's is taken.
                files = []
            files = [call_file, *files, *sorted({
                f for cid in self.index.candidates(function) if (f := self.index.file_by_block[cid] or "") != call_file
                and f.endswith("_test.go") and f.rpartition("/")[0] == folder})]
        hits = [hit for f in files if (hit := self._go_function_in_file(f, function))]
        row = self.index.rows[hits[0]] if len(hits) == 1 else None
        key = f"{function}()" + (f"#{position}" if position else "")
        returned = self._types(row.record_id).get(key) if row is not None else None
        if not returned:
            return None, CONFIDENCE_INFERRED, None
        return self._resolve_go_method(returned, name, row.record_id)

    def _go_function_in_file(self, file_path: str, name: str) -> str | None:
        """The top-level function *name* of a Go file. A method is top-level in Go too (`func (t *T) Make()`), and may
        come first: only functions are callees here."""
        key = (file_path, name)
        if key not in self._go_function_memo:
            record = self.index.record_by_file[file_path]
            self._go_function_memo[key] = next(
                (candidate for candidate in (self.index.blocks_by_record[record] or ())
                 if (row := self.index.rows[candidate]) and row.name == name and self._kind(candidate) == "function"
                 and self._at_module_scope(row) and candidate not in self.index.shadowed), None)
        return self._go_function_memo[key]

    def _promoted_method(self, owner: str, name: str) -> str | None:
        """Go: `m` on a struct, else on what it embeds, depth by depth. The shallowest single
        definition wins; two at one depth are ambiguous (the compiler rejects the call); a cycle ends.

        shortcut: only methods count, so a shallower embedded *field* named `m` does not hide a deeper method
        `m` as Go's selector rule says; walk fields too if that shows up as a wrong promoted call."""
        level, seen = [owner], {owner}
        while level:
            hits = {hit for t in level
                    if (hit := self.index.method_index[(t, name)] or self._method_by_owner_name(t, name))}
            if hits:
                return hits.pop() if len(hits) == 1 else None
            level = [base for t in level for base in self._base_types_of(t) if base not in seen]
            seen.update(level)
        return None

    def _resolve_bound_receiver(self, receiver: str, name: str, record_id: str, qualifier: str | None = None,
                                ) -> tuple[str | None, str, str | ExternalRef | None] | None:
        """`jobs.run()`, `ns.f()`, `Order.from_dict()`: a receiver an import or a
        same-file class names, or a type the family's scope shows the file
        (C++ `oatpp::base::Environment::tick()`). None when the receiver is none of those."""
        call_file = self.index.file_by_record[record_id] or ""
        # `a.conn.f()`: a receiver after a dot is a member of what precedes it, never a written path.
        attribute = bool(qualifier) and qualifier != receiver and qualifier.endswith(f".{receiver}")
        if attribute and (ref := self._library_path_ref(qualifier, name, call_file)) is not None:
            return None, CONFIDENCE_INFERRED, ref
        # Where receiver chains are typed, `self.config.colors.matched()`'s `colors` is a field, never an import.
        head = not (attribute and rules_for(lang_family(None, call_file)).typed_receiver_chains)
        module = self.module_bindings.get(call_file, {}).get(receiver) if head else None
        if _is_external(module):
            return None, CONFIDENCE_INFERRED, module.member(name)
        if module:
            target = self._defined_or_reexported(module, name)
            return target, CONFIDENCE_EXTRACTED, RESOLUTION_IMPORT if target else None
        bound = self.symbol_bindings.get(call_file, {}).get(receiver) if head else None
        if _is_external(bound):
            return None, CONFIDENCE_INFERRED, bound.member(name)
        member = self._namespace_member(bound or "", receiver, name, record_id)
        if member:
            return member, CONFIDENCE_EXTRACTED, RESOLUTION_IMPORT if bound else RESOLUTION_SAME_FILE
        if not bound:
            # The record's blocks named like the receiver, then the types among them: the name is on the row the unit already
            # holds, the type test costs a lookup of its own, so it runs on the few that match, not on every block of the file.
            rows = self.index.rows
            local = [cid for cid in (self.index.blocks_by_record[record_id] or ())
                     if (row := rows[cid]) is not None and row.name == receiver and cid in self.index.type_blocks]
            bound = local[0] if len(local) == 1 else None
        family = lang_family(None, call_file)
        rules = rules_for(family)
        if rules.qualified_callees and c_family_parser.in_std(qualifier):
            return None  # `std::numeric_limits<T>::max()` is the library's, never a repo specialization of it
        if not bound and rules.type_scope:
            seen = rules.type_scope(self.index, call_file, receiver, qualifier)
            if len(seen) == 1:
                target = self._resolve_self_method(seen[0], name)
                # `cfg->get_fn.get_bool(...)` calls what a function-pointer field holds, not the field.
                target = target if target in self.index.callable_blocks else None
                if target or not rules.qualified_callees:
                    guess = rules.scoped_type_is_guess and rules.scoped_type_is_guess(
                        call_file, self.index.file_by_block[seen[0]] or "")
                    return (target, CONFIDENCE_INFERRED if guess else CONFIDENCE_EXTRACTED,
                            RESOLUTION_MODULE if target else None)
        if not bound and rules.qualified_callees and not attribute:
            found = path_proximity_winner(
                self._linkable(rules.qualified_callees(self.index, call_file, name, qualifier or receiver),
                               call_file, family),
                self.index.file_by_block, call_file)
            if len(found) == 1:
                return found[0], CONFIDENCE_EXTRACTED, RESOLUTION_QUALIFIER
        if bound and bound in self.index.type_blocks:
            target = self._resolve_self_method(bound, name)
            return target, CONFIDENCE_EXTRACTED, RESOLUTION_IMPORT if target else None
        return None

    def _library_path_ref(self, qualifier: str, name: str, call_file: str) -> ExternalRef | None:
        """`datetime.datetime.now()`, `unittest.mock.patch()`, `BigInteger.ZERO.setBit()`: a dotted chain whose
        first name the file imports from a library is a path into that library, not an attribute."""
        first, _, rest = qualifier.partition(".")
        if not re.fullmatch(r"\w+(\.\w+)*", rest):
            return None  # `requests.get(url).json()`: a call's result, no static path
        if "class" in rest.split("."):
            return None  # `List.class.getMethod()` is java.lang.Class's method, nothing of java.util.List
        # shortcut: a parameter or local named like the import (`def f(datetime): datetime.x.y()`) still reads as
        # the import; upgrade when the parser marks a shadowed chain head as it does a shadowed receiver.
        binding = self.module_bindings.get(call_file, {}).get(first)
        if binding is None:  # not `or`: an ExternalRef is falsy
            binding = self.symbol_bindings.get(call_file, {}).get(first)
        return binding.member(f"{rest}.{name}") if _is_external(binding) else None

    def _top_level_in_file(self, file_path: str, name: str) -> str | None:
        key = (file_path, name)
        if key not in self._top_level_memo:
            record = self.index.record_by_file[file_path]
            self._top_level_memo[key] = next(
                (candidate for candidate in (self.index.blocks_by_record[record] or ())
                 if (row := self.index.rows[candidate]) and row.name == name and self._at_module_scope(row)
                 and candidate not in self.index.shadowed),
                None)
        return self._top_level_memo[key]

    def _at_module_scope(self, row: BlockRow) -> bool:
        """Whether *row* is defined at module scope: every block it hangs off is a statement (a module-level
        `if`/`try` branch), never a function or class."""
        seen: set[str] = set()
        while row.parent_block_id:
            if row.parent_block_id in seen:
                return False
            seen.add(row.parent_block_id)
            parent = self.index.rows[row.parent_block_id]
            if parent is None or parent.kind != "statements":
                return False
            row = parent
        return True

    def _defined_or_reexported(self, file_path: str, name: str) -> str | None:
        if file_path.endswith(".go"):
            # A Go package's names are shared by every file in its folder.
            files = self.imports.go_package_files(file_path)
            if file_path not in files:  # a _test.go file sees its own names too
                files = [file_path, *files]
            hits = [hit for f in files if (hit := self._top_level_in_file(f, name))]
            return hits[0] if len(hits) == 1 else None
        return self._top_level_in_file(file_path, name) or self._follow_reexport(
            file_path, name, lang_family(None, file_path))

    def _follow_reexport(self, file_path: str, name: str, family: str | None,
                         depth: int = 0) -> str | None:
        """The definition a module makes available under ``name`` by importing it.

        `models.ForeignKey` with `from django.db import models`: models/__init__.py
        defines nothing by that name; it imports it from fields/related.py. Read
        from the file's own IMPORTS facts, which a package `__init__.py` keeps on
        its nodes. Bounded, like barrel chains.
        """
        if family == "js":
            return self._follow_barrel(file_path, name, {file_path}, depth)
        # Only a package `__init__.py` keeps its imports on its nodes; following any
        # other module's imports would see them on a full build and not on an
        # incremental one, and the two must agree.
        if depth >= _MAX_REEXPORT_HOPS or not file_path.endswith("__init__.py"):
            return None
        # A named re-export (`from .related import ForeignKey`) wins; behind star imports, two definitions of
        # the name are ambiguous and bind nothing (as `_follow_barrel` does).
        # shortcut: Python binds in statement order, so a later `from .b import *` would override an earlier
        # named import; the named one always wins here. Follow the order if such packages show up.
        star_hits: set[str] = set()
        record = self.index.record_by_file[file_path]
        # Last first: of two named imports of the name, the later is the package's binding.
        for block_id in reversed(self.index.blocks_by_record[record] or ()):
            row = self.index.rows[block_id]
            # Only a module-level import binds the package's name: not a function's (`def _lazy(): from .b import
            # helper`), nor one in a class body (an imports block under the class). Module-level `if`/`try` count.
            module_level = row and row.kind not in CALLABLE_KINDS and not row.parent_block_id
            # An unconditional import is always an `imports` block; one in a `statements` block sits under an
            # `if`/`try`, where the first branch (`try`'s, not `except ImportError`'s fallback) is the usual binding.
            facts = (row.pending_edges if row.kind == "statements" else reversed(row.pending_edges)) \
                if module_level else ()
            for fact in facts:
                if fact.get("relation") != RecordRelations.IMPORTS.value:
                    continue
                star = fact.get("toName") == _STAR
                if not star and (fact.get("localName") or fact.get("toName")) != name:
                    continue
                source = self.imports.resolve(fact.get("qualifiedPrefix") or "", file_path, family)
                if not source or source == file_path or (star and not self._star_exports(source, name)):
                    continue
                original = name if star else (fact.get("toName") or name)
                hit = self._top_level_in_file(source, original) or self._follow_reexport(
                    source, original, family, depth + 1)
                if hit and not star:
                    return hit
                if hit:
                    star_hits.add(hit)
        return star_hits.pop() if len(star_hits) == 1 else None

    def _star_withholds(self, package: str, name: str, family: str | None) -> bool:
        """Whether a package `__init__.py` star-imports a module that defines *name* without exporting it."""
        if not package.endswith("__init__.py") or not rules_for(family).star_import_obeys_all:
            return False
        record = self.index.record_by_file[package]
        for block_id in (self.index.blocks_by_record[record] or ()):
            row = self.index.rows[block_id]
            for fact in row.pending_edges if row else ():
                if fact.get("relation") != RecordRelations.IMPORTS.value or fact.get("toName") != _STAR:
                    continue
                source = self.imports.resolve(fact.get("qualifiedPrefix") or "", package, family)
                if source and self._top_level_in_file(source, name) and not self._star_exports(source, name):
                    return True
        return False

    def _star_exports(self, file_path: str, name: str) -> bool:
        """Whether `from m import *` of *file_path* brings *name*: its literal `__all__` when it has one (the
        parser keeps it in the type table, models.STAR_EXPORTS_MARK), else every name without a leading `_`."""
        record = self.index.record_by_file[file_path]
        declared = self._types(record).get("__all__", "")
        if declared.startswith(STAR_EXPORTS_MARK):
            return name in declared[len(STAR_EXPORTS_MARK):].split(",")
        return not name.startswith("_")

    def _module_binding(self, file_path: str, name: str, caller: str | None) -> str | ExternalRef | None:
        """The module *name* is bound to where *caller* runs: an enclosing function's own import, else the last
        module-level one, else the file-wide binding (a function's import elsewhere: `import pkg2.models as m`
        in a helper never rebinds the module-level `m` a class base reads)."""
        local: tuple[int, str] | None = None
        module_level: tuple[int, str] | None = None
        for import_block, import_line in self.module_binding_sites.get(file_path, {}).get(name, ()):
            site = (import_line or 0, import_block)
            importer = self.index.rows[import_block]
            if importer is None or importer.kind not in CALLABLE_KINDS:
                module_level = max(module_level or site, site)
            elif caller and (caller == import_block or self._nested_in(caller, import_block)):
                local = max(local or site, site)
        chosen = local or module_level
        at = self.module_binding_at.get(file_path, {})
        if chosen and (chosen[1], name) in at:
            return at[(chosen[1], name)]
        return self.module_bindings.get(file_path, {}).get(name)

    def _own_definition_wins(self, file_path: str, name: str, caller: str | None, family: str | None,
                             binding_sites: dict[str, dict[str, list[tuple[str, int | None]]]],
                             use_line: int | None = None) -> bool:
        """Whether an import binding of *name*, made at *binding_sites* (module or symbol bindings), gives way to
        the file's own top-level definition of it, where the family's scoping allows it.

        Each import is judged in its own scope, never by which was written last: inside a function that imports
        the name (or nested in it), it stays the import; elsewhere only module-level imports bind it, and the
        definition wins when it starts after the last of them (`import time`, then `def time()`) and the use at
        *use_line* runs after it, or when there is none (the imports are all local to other functions)."""
        if not rules_for(family).definition_rebinds_import:
            return False
        own = self._top_level_in_file(file_path, name)
        sites = binding_sites.get(file_path, {}).get(name)
        if own is None or not sites:
            return False
        module_level: list[int | None] = []
        for import_block, import_line in sites:
            importer = self.index.rows[import_block]
            if importer is None or importer.kind not in CALLABLE_KINDS:
                module_level.append(import_line)
            elif caller and (caller == import_block or self._nested_in(caller, import_block)):
                return False
        if not module_level:
            return True
        own_line = self.index.rows[own].start_line
        if not (isinstance(own_line, int) and all(isinstance(line, int) for line in module_level)
                and own_line > max(module_level)):
            return False
        # A use run as the module loads (`class IsValid(GeoFuncMixin, Transform)` above its own
        # `class Transform`, `@helper` above `def helper`) sees the definition only once it has run; a function
        # body runs later and sees it. A decorator or default argument sits on or above its function's first
        # line and runs where the `def` statement does.
        # shortcut: a one-line function (body on the `def` line) reads as its header, and call facts merge per
        # name per block keeping the first line; carry a header span on the block if either shows up.
        row = self.index.rows[caller] if caller else None
        runs_in = caller
        if row is not None and isinstance(use_line, int) and isinstance(row.start_line, int) \
                and use_line <= row.start_line:
            runs_in = row.parent_block_id
        if self._runs_after_load(runs_in):
            return True
        if not isinstance(use_line, int):
            use_line = row.start_line if row is not None else None
        return isinstance(use_line, int) and use_line > own_line

    def _runs_after_load(self, block_id: str | None) -> bool:
        """Whether *block_id* is a function (or nested in one), so its code runs after the module has loaded."""
        seen: set[str] = set()
        while block_id and block_id not in seen:
            row = self.index.rows[block_id]
            if row is None:
                return False
            if row.kind in CALLABLE_KINDS:
                return True
            seen.add(block_id)
            block_id = row.parent_block_id
        return False

    def _follow_barrel(self, file_path: str, name: str, seen: set[str], depth: int = 0) -> str | None:
        """`import { f } from "@pkg/common"` with an index.ts of `export * from "./a"`, `"./b"`, …:
        the one module behind the barrel that defines ``f``.

        `walk_barrel_chain` stops at a barrel with several re-exports, where the name's
        module is decided by the name itself. Two definitions behind it is ambiguous and
        binds nothing. Read from `re_exports`, which every row feeds, so an incremental
        build follows the same chains as a full one.
        """
        if depth >= _MAX_REEXPORT_HOPS:
            return None
        hits = set()
        for onward in sorted(self.re_exports.get(file_path, ())):
            if onward in seen:
                continue
            hit = self._top_level_in_file(onward, name) or self._follow_barrel(
                onward, name, seen | {onward}, depth + 1)
            if hit:
                hits.add(hit)
        return hits.pop() if len(hits) == 1 else None

    def _enclosing_type(self, block_id: str) -> str | None:
        """The class a block sits in, through any intermediate scopes.

        A `self.x()` inside a closure nested in a method has the method as its
        parent, so a single parent hop would miss the class.
        """
        seen: set[str] = set()
        row = self.index.rows[block_id]
        # Ruby: a module owns its methods as a class does; `class << self` is its class's singleton side, not a type.
        mixins = rules_for(self._family_of(block_id)).modules_are_mixins
        while row is not None and row.parent_block_id and row.parent_block_id not in seen:
            parent_id = row.parent_block_id
            seen.add(parent_id)
            parent = self.index.rows[parent_id]
            if not mixins and parent_id in self.index.type_blocks:
                return parent_id
            if mixins and parent is not None and parent.name and (
                    parent_id in self.index.type_blocks or parent.kind == "module"):
                return parent_id
            row = parent
        return self._hooked_type(block_id)

    def _self_method(self, block_id: str, owner: str, method_name: str) -> str | None:
        """`m` called on self from *block_id*: `_resolve_self_method`, except where modules are mixins (Ruby), whose
        lookup keeps a method's kind through a mixin: an `include`d module gives instance callers its instance methods
        (never its `def self.`), an `extend`ed one gives singleton callers (`def self.`, the class body) its instance
        methods, and neither gives the other side anything. The owner's and its superclasses' own methods match
        either kind (Java's looseness)."""
        if not rules_for(self._family_of(owner)).modules_are_mixins:
            return self._resolve_self_method(owner, method_name)
        if not method_name:
            return None
        singleton, row = True, self.index.rows[block_id]
        while row is not None and row.key != owner:
            if row.kind == "method":
                singleton = STATIC in row.modifiers
                break
            row = self.index.rows[row.parent_block_id] if row.parent_block_id else None
        for container, mixed in self._ruby_ancestors(owner, singleton=singleton):
            for found in self._ruby_methods_named(container, method_name):
                if not (mixed and STATIC in self.index.rows[found].modifiers):
                    return found
        return None

    def _ruby_ancestors(self, owner: str, *, singleton: bool) -> Iterator[tuple[str, bool]]:
        """Where Ruby looks a method up from *owner*, nearest first, as (container, reached through a mixin: only its
        instance methods count) pairs. Each container is all blocks of its constant (a class reopened in another
        file). The instance side: the class, its `include`d modules (the last one first, each followed by its own
        includes), then the superclass's side. The singleton side: the same with `extend`ed modules."""
        seen: set[tuple[str, bool]] = set()

        def visit(container: str, *, mixed: bool) -> Iterator[tuple[str, bool]]:
            parts = [part for part in self._ruby_parts(container) if (part, mixed) not in seen]
            seen.update((part, mixed) for part in parts)
            yield from ((part, mixed) for part in parts)
            # One order for the constant, whichever block the lookup starts from: its blocks by path (the require
            # order is unknown), then line, so the last `include` of the last block is searched first from every block.
            bases = [base for part in sorted(parts, key=lambda cid: _source_order(self.index.rows[cid]))
                     for base in self._ruby_bases(part)]
            mixin = "include" if mixed or not singleton else "extend"
            for base, via in reversed(bases):
                if via == mixin:
                    yield from visit(base, mixed=True)
            for base, via in bases:
                if via == "inherit" and not mixed:
                    yield from visit(base, mixed=False)

        return visit(owner, mixed=False)

    def _ruby_parts(self, block_id: str) -> list[str]:
        """*block_id* and the other blocks of its constant (`class Admin::User` reopened in another file), of its kind:
        a same-named module elsewhere in the repo is another program's, as Ruby allows only one of them."""
        path = self._ruby_path(block_id)
        others = self._ruby_constant(block_id, "::" + path.replace(".", "::"), self._family_of(block_id)) if path else []
        kind = self._kind(block_id)
        return [block_id, *(cid for cid in others if cid != block_id and self._kind(cid) == kind)]

    def _ruby_constant(self, block_id: str, written: str, family: str | None) -> list[str]:
        """The blocks of the class or module the constant *written* names from *block_id*, by Ruby's lookup: under
        each enclosing namespace, innermost first (`User` inside `module Admin` is `Admin::User` first), then the top
        level; `::User` is the top level only. Never a nested class from outside its namespace (a NameError in Ruby).
        All blocks of one path are one constant: a class reopened in another file."""
        path = written.lstrip(":").replace("::", ".")
        by_path: dict[str, list[str]] = {}
        for cid in self.index.candidates(path.rpartition(".")[2]):
            if (cid in self.index.type_blocks or self._kind(cid) == "module") and self._family_of(cid) == family:
                by_path.setdefault(self._ruby_path(cid), []).append(cid)
        outer = ""
        if not written.startswith("::"):
            row = self.index.rows[block_id]
            own = block_id if row is not None and row.name and (
                block_id in self.index.type_blocks or row.kind == "module") else self._enclosing_type(block_id)
            outer = self._ruby_path(own) if own else ""
        while True:
            found = by_path.get(f"{outer}.{path}" if outer else path)
            if found or not outer:
                return found or []
            outer = outer.rpartition(".")[0]

    def _ruby_path(self, block_id: str) -> str:
        """`Admin.User` for `module Admin; class User` and for a compact `class Admin::User` alike."""
        return _REPEAT_SUFFIX.sub("", (self.index.rows[block_id].qualified_name or "").partition(":")[2])

    def _on_ruby_constant(self, block_id: str, written: str, record_id: str, family: str | None,
                          lookup: Callable[[str], str | list[str] | None]) -> str | None:
        """What *lookup* finds on the constant *written* names (across a reopened class's blocks): the one result,
        else the nearest of several by path."""
        found = list(dict.fromkeys(hit for part in self._ruby_constant(block_id, written, family)
                                   if isinstance(hit := lookup(part), str)))
        if len(found) > 1:
            found = path_proximity_winner(found, self.index.file_by_block, self.index.file_by_record[record_id] or "")
        return found[0] if len(found) == 1 else None

    def _ruby_constructed(self, block_id: str, name: str, qualifier: str | None, call_file: str,
                          family: str | None) -> str | None:
        """The class `User.new` / `Admin::User.new` constructs, by the constant lookup: the nearest of a reopened
        class's blocks (any of them is the class), the first by path on a tie."""
        parts = [cid for cid in self._ruby_constant(
            block_id, f"{qualifier.replace('.', '::')}::{name}" if qualifier else name, family)
            if cid in self.index.type_blocks]
        near = path_proximity_winner(parts, self.index.file_by_block, call_file) if len(parts) > 1 else parts
        return min(near, key=lambda cid: (self.index.file_by_block[cid] or "", cid)) if near else None

    def _singleton_method(self, owner: str, method_name: str) -> str | None:
        """*method_name* called on the class or module *owner* itself (`User.active`): a `def self.` / `class << self`
        method of it or a superclass, any method of a module (`module_function`, `extend self`: calling a plain
        instance method on a module fails, so working code means one of those), or an `extend`ed module's instance
        method. An `include`d module gives instance methods only, so it is not walked."""
        own = set(self._ruby_parts(owner)) if self._kind(owner) == "module" else set()
        for container, mixed in self._ruby_ancestors(owner, singleton=True):
            for found in self._ruby_methods_named(container, method_name):
                if (STATIC in self.index.rows[found].modifiers) != mixed or container in own:
                    return found
        return None

    def _ruby_instance_method(self, owner: str, method_name: str) -> str | None:
        """*method_name* on an instance of *owner* (`u = User.new; u.m`): its own, an inherited or an `include`d
        instance method, never a `def self.` one or an `extend`ed module's (NoMethodError on an instance)."""
        for container, _mixed in self._ruby_ancestors(owner, singleton=False):
            for found in self._ruby_methods_named(container, method_name):
                if STATIC not in self.index.rows[found].modifiers:
                    return found
        return None

    def _ruby_methods_named(self, owner: str, method_name: str) -> Iterator[str]:
        """Every method *method_name* of *owner*: `method_index` keeps one per name, and a class may define both
        `def active` and `def self.active`. The others are only looked for when the first one does not serve.
        Not `_method_by_owner_name`: Ruby defines methods in the body, and its `User.foo` path match would take a
        top-level `User` for an `Admin::User` (a reopened class's other blocks are `_ruby_parts`)."""
        first = self.index.method_index[(owner, method_name)]
        if first:
            yield first
        yield from (cid for cid in self.index.candidates(method_name)
                    if cid != first and cid in self.index.callable_blocks and self._enclosing_type(cid) == owner)

    def _ruby_bases(self, type_block: str) -> list[tuple[str, str]]:
        """The type's resolved bases with how each is reached, read through `_base_types_of` (its memo and misses)."""
        self._base_types_of(type_block)
        return self._base_vias.get(type_block, [])

    def _hooked_type(self, block_id: str) -> str | None:
        """The family's `enclosing_type` hook for *block_id*, given its file's import bindings."""
        hook = rules_for(self._family_of(block_id)).enclosing_type
        if hook is None:
            return None
        return hook(self.index, block_id, _FileBindings(self.symbol_bindings, (self.index.file_by_block[block_id] or "")))

    def _methods_on(self, owner: str, method_name: str) -> str | list[str] | None:
        """*method_name* on *owner*, or on each member when *owner* is a union alias."""
        direct = self._resolve_self_method(owner, method_name)
        if direct:
            return direct
        found = [m for m in dict.fromkeys(self._resolve_self_method(u, method_name)
                                          for u in self._union_members(owner)) if m]
        return found or None

    def _union_members(self, alias: str, depth: int = 0) -> list[str]:
        """The type blocks a `type X = A | B` alias stands for, nested aliases expanded."""
        row = self.index.rows[alias]
        if row is None or row.kind != "type_alias" or not row.name or depth > 3:
            return []
        value = self._types(row.record_id).get(f"{row.name}|") or ""
        family = self._family_of(alias)
        members: list[str] = []
        for name in filter(None, value.split("|")):
            found = self._type_candidates(name, row.record_id, family)
            if len(found) == 1:
                members += self._union_members(found[0], depth + 1) or found
        return members

    def _resolve_self_method(self, owner: str, method_name: str, *, prefer_body: bool = True) -> str | None:
        """`m` on a known type: the owner's own `m`, else the nearest base that defines it.

        Serves `self.m()` and `conn.m()` on a typed receiver alike. A call runs a body, so by default a
        base's DECLARATION (a C++ pure virtual) yields to a body further along, whatever the base-list
        order (a mixin); *prefer_body* False is the nearest declaration, which is what an override overrides.

        Calling a method the subclass never overrode is the common case, not an
        edge case: `BaseConnector.notify` has ~38 `await self.notify(...)` call
        sites across the connectors and every one of them resolved to nothing
        before this walk, leaving the method with no inbound CALLS at all.
        """
        if not method_name:
            return None
        if rules_for(self._family_of(owner)).impl_blocks_name_their_type:
            # A Rust type's impls are its parts, wherever they are: no lookup by name across the repo, which
            # reached another crate's same-named type.
            return next((found for _, parts in self._type_chain(owner) for part in parts
                         if (found := self.index.method_index[(part, method_name)])), None)
        declared_only = None
        for current, parts in self._type_chain(owner):
            for part in parts:
                found = self.index.method_index[(part, method_name)] or self._method_by_owner_name(
                    part, method_name)
                # The owner's own `m` is the target even when abstract. On a base a declaration (interface,
                # abstract, pure virtual) only names `m`: a base further along holds the body that runs (PHP
                # `implements HasDescription` + `use ContainerTrait`, a C++ mixin), whatever the base-list order.
                if found and (not prefer_body or current == owner
                              or DECLARATION not in self.index.rows[found].modifiers):
                    return found
                declared_only = declared_only or found
        return declared_only

    def _py_mro(self, cls: str, seen: frozenset[str] = frozenset()) -> list[str]:
        """A Python class's method resolution order (C3) over the bases the graph resolved.
        A cycle or an order C3 cannot make falls back to the class and its bases in order."""
        if cls in seen:
            return [cls]
        bases = self._base_types_of(cls)
        seqs = [self._py_mro(b, seen | {cls}) for b in bases] + [list(bases)]
        out = [cls]
        while any(seqs):
            seqs = [q for q in seqs if q]
            head = next((q[0] for q in seqs if not any(q[0] in other[1:] for other in seqs)), None)
            if head is None:
                return [cls, *dict.fromkeys(b for q in seqs for b in q)]
            out.append(head)
            seqs = [q[1:] if q[0] == head else q for q in seqs]
        return out

    def _method_by_owner_name(self, owner: str, method_name: str) -> str | None:
        """A method declared outside its type's body (Go `func (c *Context) Render`):
        named `method:Context.Render`, in the type's own package (its folder), or
        where the family's rules look for it."""
        row = self.index.rows[owner]
        if row is None or not row.name or not row.file_path:
            return None
        wanted = f"{row.name}.{method_name}"
        rules = rules_for(self._family_of(owner))
        repo_wide = rules.out_of_line_methods == "repo"
        # Under the type's namespaces too where the family says so (C/C++); there only a callable, as a
        # function-pointer field (`cfg->get_fn.get_bool`) is no method.
        namespaced = (f"{(row.qualified_name or '').partition(':')[2]}.{method_name}"
                      if rules.out_of_line_under_namespaces else None)
        folder = row.file_path.rsplit("/", 1)[0] if "/" in row.file_path else ""
        named = [cid for cid in self.index.candidates(method_name)
                 if (path := (self.index.rows[cid].qualified_name or "").partition(":")[2]) == wanted
                 or (path == namespaced and cid in self.index.callable_blocks)]
        hits = [cid for cid in named
                if ((self.index.file_by_block[cid] or "").rsplit("/", 1)[0]
                    if "/" in (self.index.file_by_block[cid] or "") else "") == folder]
        if not hits and named and repo_wide:
            # `Foo::bar()` in src/foo.cpp for `class Foo` in include/foo.h: the nearest one.
            hits = path_proximity_winner(named, self.index.file_by_block, row.file_path)
        return hits[0] if len(hits) == 1 else None

    def _base_types_of(self, type_block: str) -> list[str]:
        """Resolved base classes of a type, from its own heritage facts and its other parts'.

        Read from `pending_edges` rather than `self.edges`: `resolve_rest`
        interleaves heritage and call facts, so a subclass's heritage edge may
        not be written yet when one of its calls needs it.
        """
        cached = self._bases_memo.get(type_block)
        if cached is not None:
            self._replay_misses(self._bases_misses.get(type_block))
            return cached

        pairs, misses = self._captured(
            lambda: [pair for part in self._type_parts(type_block) for pair in self._declared_base_facts(part)])
        bases = [base for base, _ in pairs]
        if rules_for(self._family_of(type_block)).modules_are_mixins:
            self._base_vias[type_block] = [
                (base, "inherit" if fact.get("relation") != RecordRelations.IMPLEMENTS.value
                 else "extend" if fact.get("context") == SINGLETON_MIXIN else "include") for base, fact in pairs]
        self._bases_memo[type_block] = bases
        if misses:
            self._bases_misses[type_block] = misses
        return bases

    def _declared_bases(self, block_id: str) -> list[str]:
        """The resolved bases one declaration names in its own heritage facts (one part of a type)."""
        return [base for base, _ in self._declared_base_facts(block_id)]

    def _declared_base_facts(self, block_id: str) -> list[tuple[str, dict]]:
        """The resolved bases one declaration names in its own heritage facts (one part of a type), each with its fact."""
        row = self.index.rows[block_id]
        if row is None:
            return []
        family = self._family_of(block_id)
        found = ((self._resolve_type_name(fact.get("toName") or "", row.file_path or "", family,
                                          fact.get("qualifiedPrefix"), type_args=fact.get("typeArgs"),
                                          caller=block_id, line=fact.get("line"), relation=fact.get("relation")), fact)
                 for fact in row.pending_edges if fact.get("relation") in _TYPE_RELATIONS)
        return [(target, fact) for target, fact in found if target]

    def _type_chain(self, owner: str) -> Iterator[tuple[str, list[str]]]:
        """(type, its parts) from *owner* through every base, nearest first, each once."""
        seen: set[str] = set()
        queue = [owner]
        while queue:
            current = queue.pop(0)
            if current in seen:
                continue
            parts = self._type_parts(current)
            seen.update(parts)
            yield current, parts
            queue.extend(self._base_types_of(current))

    def _type_parts(self, type_block: str) -> list[str]:
        """The type's declarations: itself, then its other parts where the family has them: a C# `partial` type's
        other declarations, or where the family's impls name their type (Rust) its impls, whose methods and
        implemented traits (with their default methods) are its own."""
        rules = rules_for(self._family_of(type_block))
        if rules.type_parts:
            return [type_block, *rules.type_parts(self.index, type_block)]
        if not rules.impl_blocks_name_their_type:
            return [type_block]
        row = self.index.rows[type_block]
        if row is not None and row.kind == "impl":   # the first of a type's impls stands for a foreign type
            return self._foreign_impls(row.name or "") or [type_block]
        if type_block not in self._impls_of_type:
            # Only impls named like the type (or a `use ... as` name for it) can name it: their owners alone are
            # looked up, so only their files' bindings are read.
            names = self._impl_name_index().group(row.name) if row is not None and row.name else set()
            self._impls_of_type[type_block] = sorted(
                (block_id for name in names for block_id in self._impl_name_index().impls.get(name, ())
                 if self._impl_owner(block_id) == type_block),
                key=lambda block_id: _impl_order(self.index.rows[block_id]))
        return [type_block, *self._impls_of_type[type_block]]

    def _foreign_impls(self, name: str) -> list[str]:
        """The impls of a type named *name* that the repo does not define, in a stable order."""
        return [block_id for block_id in self._impl_name_index().impls.get(name, ())
                if self._impl_owner(block_id) is None]

    def _impl_owner(self, block_id: str) -> str | None:
        if block_id not in self._impl_owners:
            self._impl_owners[block_id] = self._hooked_type(block_id)
        return self._impl_owners[block_id]

    def _impl_name_index(self) -> _ImplNames:
        if self._impl_names is None:
            self._impl_names = _ImplNames.of(self.index)
        return self._impl_names

    def _prefix_candidates(self, candidates: list[str], prefix: str | None,
                           from_file: str, family: str | None, caller: str | None = None) -> list[str] | None:
        """One candidate selected by a dotted qualifier, or None to ignore it.

        A qualifier that resolves to a repo file (`pkg.mod.Parent`) keeps only
        definitions in that file. Otherwise the last segment is the enclosing
        type (`Outer.Inner`). Anything other than exactly one survivor is not
        evidence: the caller falls through to the bare-name ladder.
        """
        if not prefix:
            return None
        # `from django.db import models; class A(models.Model)`: the prefix is a module the file bound.
        bound = self._module_binding(from_file, prefix, caller)
        target_file = (bound if bound and not _is_external(bound)
                       else self.imports.resolve(prefix, from_file, family))
        if target_file:
            target_file = self.imports.walk_barrel_chain(target_file, self.re_exports)
            narrowed = [
                cid for cid in candidates
                if self.index.file_by_block[cid] == target_file
            ]
            if not narrowed and candidates:
                # `models.Model`: the package `__init__` imports it from its defining module, as a
                # module-qualified call follows it (`_resolve_module_qualified_call`).
                hit = self._defined_or_reexported(target_file, self.index.rows[candidates[0]].name or "")
                narrowed = [hit] if hit in candidates else []
        else:
            parent_name = prefix.rsplit(".", 1)[-1]
            narrowed = [
                cid for cid in candidates if self._parent_name(cid) == parent_name
            ]
        return narrowed if len(narrowed) == 1 else None

    def _parent_name(self, block_id: str) -> str | None:
        row = self.index.rows[block_id]
        if row is None or not row.parent_block_id:
            return None
        parent = self.index.rows[row.parent_block_id]
        return parent.name if parent else None

    def _resolve_type_name(self, name: str, from_file: str, family: str | None,
                           qualified_prefix: str | None = None, *, type_args: int | None = None,
                           caller: str | None = None, line: int | None = None, relation: str | None = None) -> str | None:
        """Name -> type block. Deliberately without `_resolve_direct`'s counters:
        a heritage hop taken while resolving a call is not itself a resolution
        the run should report on. *caller* and *line* place the use, as in `_resolve_direct`."""
        if not name:
            return None
        bound = self.symbol_bindings.get(from_file, {}).get(name) if not qualified_prefix else None
        if bound is not None and self._own_definition_wins(from_file, name, caller, family,
                                                           self.symbol_binding_sites, line):
            bound = None  # the file's own later definition, as INHERITS takes it in `_resolve_direct`
        if _is_external(bound):
            return None
        if bound in self.index.type_blocks:
            return bound
        module = self._module_binding(from_file, qualified_prefix, caller) if qualified_prefix else None
        if module:
            hit = self._defined_or_reexported(module, name)
            if hit in self.index.type_blocks:
                return hit
        if qualified_prefix and family == "go":
            return None  # `http.Server` is that package's type: never a repo type named like it elsewhere
        # Ruby: `include M` names a module, `class A < B` a class, never the other (as `_eligible` takes them).
        mixin = rules_for(family).modules_are_mixins and relation == RecordRelations.IMPLEMENTS.value
        candidates = [
            cid for cid in self.index.candidates(name)
            if (self._kind(cid) == "module" if mixin else cid in self.index.type_blocks)
        ]
        if family:
            candidates = [
                cid for cid in candidates
                if self._family_of(cid) == family
            ]
        pinned = self._prefix_candidates(candidates, qualified_prefix, from_file, family, caller)
        if pinned:
            return pinned[0]
        if qualified_prefix and rules_for(family).qualified_types_pin_or_external:
            return None  # as in `_resolve_direct`, so the base chain and INHERITS agree
        if len(candidates) > 1:
            same_file = [cid for cid in candidates
                         if self.index.file_by_block[cid] == from_file]
            # The scope a heritage fact resolves in (`_resolve_direct`), so the base chain and INHERITS agree.
            rules = rules_for(family)
            scope = set(rules.implicit_scope(self.index, from_file)) if rules.implicit_scope else set()
            with_evidence = same_file or self._nearest_scope_level([
                cid for cid in candidates
                if self._has_module_evidence(cid, from_file) or self.index.file_by_block[cid] in scope
            ], from_file, rules)
            candidates = with_evidence or candidates
            candidates = prefer_non_test(candidates, self.index.file_by_block, from_file)
            candidates = self._by_arity(candidates, type_args, family)
            candidates = path_proximity_winner(
                candidates, self.index.file_by_block, from_file
            )
        return candidates[0] if len(candidates) == 1 else None

    def _nearest_scope_level(self, candidates: list[str], from_file: str, rules: FamilyRules) -> list[str]:
        """Among several in-scope candidates, those of the nearest level the family's lookup order has
        (C#: innermost namespace first); unchanged without such an order."""
        if len(candidates) > 1 and rules.scope_levels:
            for level in rules.scope_levels(self.index, from_file):
                nearest = [cid for cid in candidates if self.index.file_by_block[cid] in level]
                if nearest:
                    return nearest
        return candidates

    def _by_arity(self, candidates: list[str], type_args: int | None, family: str | None) -> list[str]:
        """`IHandler<int>` beside `IHandler<T>` and a plain `IHandler`: the one taking that many type
        parameters, where the family's rule says arity names a type; else the candidates unchanged."""
        if type_args is None or len(candidates) < 2 or not rules_for(family).disambiguate_repeats_by_arity:
            return candidates
        matching = [cid for cid in candidates if self.index.rows[cid].type_param_count == type_args]
        return matching if len(matching) == 1 else candidates

    # -- step 8: prune ---------------------------------------------------

    def prune_dangling(self) -> list[tuple[tuple[str, str, str], tuple[str, str | None, int | None]]]:
        """Drop any edge whose endpoint is not a live node; ``(key, meta)`` pairs
        for ``edge_document``.

        The last safety net: a resolver bug can only make the graph smaller,
        never wrong.
        """
        # The index's own maps, not copies (membership only): a repo-sized set per slice or unit would be repo-sized memory.
        live_blocks = self.index.rows
        live_records = self.index.blocks_by_record
        return [
            (key, meta) for key, meta in self.edges.items()
            if self._endpoint_live(key[0], live_blocks, live_records)
            and self._endpoint_live(key[1], live_blocks, live_records)
        ]

    def _called_field(self, key: tuple[str, str, str]) -> BlockRow | None:
        row = self.index.rows[key[1].partition("/")[2]]
        return row if key[2] == RecordRelations.CALLS.value and row is not None and row.kind == "field" else None

    def called_field_records(self, edges: list[tuple]) -> set[str]:
        """Files holding a field some CALLS edge targets: their type tables say which hold functions."""
        return {row.record_id for key, _ in edges if (row := self._called_field(key)) is not None}

    def tag_callback_calls(self, edges: list[tuple], known: set[str]) -> list[tuple]:
        """Tag calls into a field that does not hold a function as `callback-property`.

        Only a field whose file's type table is in *known* is tagged: without it a
        function-valued field cannot be told from a callback slot.
        """
        out = []
        for key, (confidence, resolution, line) in edges:
            row = self._called_field(key)
            slot = row is not None and row.record_id in known and not self._function_valued(row)
            out.append((key, (confidence, RESOLUTION_CALLBACK if slot else resolution, line)))
        return out

    def _function_valued(self, row: BlockRow) -> bool:
        owner = self.index.rows[row.parent_block_id] if row.parent_block_id else None
        return owner is not None and \
            f"{owner.name}.{row.name}=>" in self._types(row.record_id)

    @staticmethod
    def _endpoint_live(key: str, live_blocks: Container[str], live_records: Container[str]) -> bool:
        collection, _, ident = key.partition("/")
        if collection == CollectionNames.BLOCKS.value:
            return live_blocks[ident] is not None
        if collection == CollectionNames.RECORDS.value:
            return live_records[ident] is not None
        return False


def _chunks(items: list, size: int = _WRITE_CHUNK) -> Iterator[list]:
    for start in range(0, len(items), size):
        yield items[start:start + size]


async def build_code_graph_edges(
    *,
    graph_provider: IGraphDBProvider,
    org_id: str,
    record_group_id: str,
    touched_record_ids: set[str] | None = None,
    deleted_names: set[str] = frozenset(),
    facts_source: CodeFactsSource | None = None,
    dry_run: bool = False,
    log: logging.Logger | None = None,
    fence: Callable[[], Awaitable[None]] | None = None,
    prior_selection: set[str] | None = None,
    prior_skipped: set[str] = frozenset(),
    persist_selection: Callable[[list[str]], Awaitable[None]] | None = None,
    costs: BuildCosts | None = None,
    guard: Callable[[str], None] | None = None,
    generation: int = 0,
    prior_go_modules: dict[str, str] | None = None,
) -> EdgeBuildResult:
    """Resolve and write the repo's cross-file edges.

    ``touched_record_ids`` selects an incremental run: the symbol table is still
    built from *every* block, but only the touched files and their dependents are
    re-resolved. It may be empty when only files were deleted: ``deleted_names``,
    the names those files defined (see ``deleted_files``), select the files
    that referenced them.

    ``facts_source`` supplies the full facts of the files being re-resolved;
    their nodes carry only the resident relations. Without one, node facts are
    used as they are, which is complete only for blocks projected before the
    residue change.

    ``fence`` is awaited before every write and raises if this build may no
    longer write -- its lease was lost and another build may own the repo.

    This build holds the whole repo's symbol index in memory. ``guard`` is called while it loads and after each slice it resolves, and
    raises when the process has outgrown what the caller reserved (``bounded_build`` then builds the repo bounded).
    ``persist_selection`` keeps the selection durably before the first write; a retry passes it back as
    ``prior_selection`` and takes the union with a fresh one, with the files an earlier build left out
    (``prior_skipped``), as the bounded build does.
    """
    started = time.monotonic()
    log = log or logger
    fence = fence or _no_fence
    scan_guard = {"guard": guard} if guard is not None else {}
    guard = guard or (lambda *_args: None)

    files = await _scan_repo_files(graph_provider, org_id, record_group_id)
    repo_paths = set(files.paths.values())
    # The CPU-bound phases run in a worker thread: this runs on the connectors
    # service's event loop, which a large repo held for minutes -- no HTTP, no
    # other syncs, no lease renewal, and Kafka sessions timing out.
    index = await _index_blocks(graph_provider, org_id, record_group_id, files, **scan_guard)
    guard("blocks indexed")
    ts_configs, ts_held = await _load_ts_configs(facts_source, org_id, files.paths)
    builder = await _off_loop(_Builder, index, org_id, record_group_id, log, repo_paths, ts_configs, generation=generation)
    builder.result.ts_configs_unread = len(ts_configs.unread)
    # Voted over the whole repo's imports, not over the files this build resolves (an incremental build's touched
    # files would otherwise vote alone and bind a Go import the whole build does not).
    repo_globals = await take_repo_globals(index, builder.imports, org_id, facts_source)
    if held_files := ts_held | repo_globals.held:
        facts_source = _Withheld(facts_source, held_files, repo_globals.exempt)
    repo_globals.apply(builder.imports)
    builder.result.blocks = len(index.rows)
    builder.result.files_total = len(index.blocks_by_record)

    changed_names = await _names_changed_by(graph_provider, index, org_id, touched_record_ids)
    if touched_record_ids is not None:
        changed_names |= deleted_names
    reresolve = await _off_loop(
        _select_reresolve_set, index, touched_record_ids, changed_names,
    )
    reresolve |= _go_package_importers(index, builder.imports, touched_record_ids)
    builder.result.go_modules = _vote_kept(repo_globals, prior_go_modules)
    if touched_record_ids is not None:
        reresolve |= _go_vote_importers(index, repo_paths, prior_go_modules, builder.result.go_modules)
    if touched_record_ids:
        reresolve |= await _records_pointing_into(
            graph_provider, index, org_id, record_group_id, touched_record_ids
        )
    if touched_record_ids is not None:
        dropped = await _type_imports_dropped(graph_provider, index, builder.imports, touched_record_ids)
        reresolve = await _off_loop(
            _with_impl_partners, index, reresolve, touched_record_ids, changed_names, dropped)
        reresolve |= _under_changed_ts_configs(ts_configs, files.paths, touched_record_ids, deleted_names, ts_held)
        # A retry: the edges the selection was taken from may be partly deleted by the build that died, so it also
        # resolves what that build chose and what an earlier one could not build.
        reresolve |= set(prior_selection or ()) | set(prior_skipped)
    else:
        # A full retry: the files with no blocks left that an earlier selection named still owe the removal of their old edges.
        reresolve |= cleanup_only(index, set(prior_selection or ()) | set(prior_skipped))
    if persist_selection is not None and not dry_run:
        if touched_record_ids is not None and costs is not None and prefer_full(len(reresolve), costs):
            # Past the crossover a full build is cheaper. A selected file with no blocks left is not part of it (it is in no
            # block table) but still owes the removal of its old record-to-record edges: it is kept, and persisted with the "*".
            reresolve = set(index.blocks_by_record) | cleanup_only(index, reresolve)
            touched_record_ids = None
        await persist_selection(["*", *sorted(cleanup_only(index, reresolve))] if touched_record_ids is None else sorted(reresolve))
    persisted = set(reresolve)
    builder.result.full = touched_record_ids is None
    builder.result.files_touched = len(touched_record_ids or ())
    builder.result.files_reresolved = len(reresolve)
    kept: set[str] = set()      # files that keep the edges they have: no readable facts, or they read one that had none
    if facts_source is not None and touched_record_ids is not None \
            and sum(1 for r in reresolve if index.blocks_by_record[r] is not None) > FULL_BUILD_CHUNK_FILES:
        # An incremental build holds every re-resolved file's calls at once: a header edit in a
        # kernel-size repo re-resolves most of it, which ran out of memory past 12 GB. Past a
        # slice, every file is built in slices instead; a full build writes what it would.
        log.info("Incremental build re-resolves %d files, more than a slice; building every file in slices",
                 len(reresolve))
        # A union: a touched file emptied of blocks still has its own edges removed.
        reresolve |= await _off_loop(_select_reresolve_set, index, None)
        builder.result.files_reresolved = len(reresolve)
        builder.result.full = True
        touched_record_ids = None
        if persist_selection is not None and not dry_run:
            # What a retry reads is a full build's selection, as when the cost crossover turns a build full.
            await persist_selection(["*", *sorted(cleanup_only(index, reresolve))])

    if facts_source is not None and touched_record_ids is None:
        return await _build_full_in_chunks(
            graph_provider, builder, index, org_id, record_group_id, reresolve,
            facts_source, dry_run=dry_run, log=log, fence=fence, started=started, guard=guard, generation=generation,
        )

    if facts_source is not None:
        # Only a file with blocks has stored facts. A sync touches docs, tests left
        # unindexed by policy and emptied files too: counted as unreadable, a fresh
        # repo's first build aborted on every retry (B3). They stay re-resolved, so
        # an emptied file still loses its old edges.
        with_blocks = {r for r in reresolve if (index.blocks_by_record[r] is not None)}
        unknown = await _load_facts(facts_source, index, org_id, with_blocks, builder.result, log, guard=guard)
        if _store_presumed_down(unknown, len(with_blocks), facts_source):
            raise EdgeBuildAbortedError(
                f"stored facts unreadable for {len(unknown)} of {len(with_blocks)} files; "
                "keeping the existing edges"
            )
        # A file whose facts are unknown keeps the edges it has: resolving it
        # from its node residue alone used to delete every call and import
        # edge it owned and report the build a success.
        unknown |= impl_owner_files(index, unknown) & reresolve
        reresolve -= unknown
        kept |= unknown
        builder.result.files_reresolved = len(reresolve)

    # A full build whose reads left files out has the same gap an incremental one has: what a resolution read of them is noted, and the
    # files that read it keep their edges (the dependency's bindings and type tables are absent from the build, not empty).
    incremental = facts_source is not None and (touched_record_ids is not None or bool(kept))
    if incremental:
        builder.track_unloaded(reresolve, set(reresolve))
    edges = await _off_loop(_resolve, builder, index, reresolve)
    guard("resolved")
    # Tried apart: a file first read for its type table may later need its bindings too.
    tried_bindings: set[str] = set()
    tried_types: set[str] = set()
    unreadable: set[str] = set()
    while incremental:
        # A chain through another file read what this incremental build had not
        # loaded: its type table (`apps.get_model()` with `apps = Apps()` there), or
        # its import bindings (`Service().ping()` with Service inheriting an imported
        # Base). Load the tables, re-resolve the files whose bindings were read, and
        # resolve again until nothing is missing, so what is written is what a full
        # build writes. Each round loads files no earlier round tried, so it ends.
        unbound = {index.record_by_file[f] for f in builder.bindings_missing}
        unbound = {r for r in unbound if (index.blocks_by_record[r] is not None)} - reresolve - tried_bindings
        if unbound:   # a type file joining the build rewrites its heritage: its impls' files join too
            unbound = await _off_loop(_with_impl_partners, index, unbound) - reresolve - tried_bindings
        missing_types = set(builder.types_missing) - builder.types_loaded - tried_types
        tried_bindings |= unbound
        tried_types |= missing_types
        if unbound:
            unknown = await _load_facts(facts_source, index, org_id, unbound, builder.result, log, guard=guard)
            reresolve |= unbound - unknown
            unreadable |= unknown
            guard("dependency facts loaded")
        if missing_types - reresolve:
            readable = await _load_type_tables(facts_source, index, org_id, missing_types - reresolve)
            unreadable |= missing_types - reresolve - readable
            guard("dependency type tables loaded")
        # A record whose resolution read a file that could not be read would be written
        # without what that file says, and lose edges a full build keeps: as a file whose
        # own facts are unreadable does, it keeps the edges it has.
        stale = builder.readers_of(unreadable) & reresolve
        if not unbound and not missing_types and not stale:
            break
        reresolve -= stale
        kept |= stale
        # Not the unreadable ones: the next round must still note who reads them.
        loaded = (builder.types_loaded | missing_types | reresolve) - unreadable
        result = replace(builder.result, pending_edges_seen=0, ambiguous_skipped=0,
                         edges_by_type={}, external_refs=0, unresolved=0,
                         files_reresolved=len(reresolve))
        builder = await _off_loop(_Builder, index, org_id, record_group_id, log, repo_paths, ts_configs, generation=generation)
        repo_globals.apply(builder.imports)
        builder.result = result
        builder.track_unloaded(reresolve, loaded)
        edges = await _off_loop(_resolve, builder, index, reresolve)
        guard("resolved again")        # a round loads more tables and builds a larger edge set than the first resolution was checked at
    called_fields = builder.called_field_records(edges)
    if facts_source is None:
        known = {r for r in called_fields if (index.type_table_by_record[r] is not None)}
    else:
        known = (called_fields & reresolve) | \
            await _load_type_tables(facts_source, index, org_id, called_fields - reresolve)
    edges = builder.tag_callback_calls(edges, known)
    guard("before writing")        # the last point at which a build over its reservation can still be bounded instead of written
    if persist_selection is not None and not dry_run and touched_record_ids is not None and reresolve != persisted:
        # Files joined the build while it resolved (a dependency's bindings were needed): a retry after a failure in the writes below
        # must resolve them too, so the selection it finds is the one written.
        await persist_selection(sorted(reresolve | kept))

    if not dry_run:
        # Write, then delete what this build did not write: deleting first
        # left readers an empty graph for the length of the writes, and a
        # failed write left it empty until the next build (R-8).
        now = int(time.time() * 1000)
        for chunk in _chunks(edges):
            await fence()
            await _write_edges_as_owner(
                graph_provider, [builder.edge_document(key, meta, now) for key, meta in chunk], fence)
        await _write_external_refs(graph_provider, builder, index, reresolve, fence)
        source_keys = _source_keys_for(index, reresolve)
        await fence()
        removed = await _delete_previous_edges(
            graph_provider, org_id, record_group_id, source_keys, builder.build_id,
            # An edge of a later generation is a later owner's write; this build's own generation is its own lineage
            # (a retry under the same lease). An edge with no generation (written before it existed) qualifies.
            before_generation=generation + 1, fence=fence,
        )
        builder.result.edges_removed = removed
    builder.result.skipped_files = sorted(kept)
    builder.result.edges_written = len(edges)
    builder.result.duration_s = time.monotonic() - started
    return builder.result


async def _no_fence() -> None:
    return None


def _without_calls(facts: list[dict] | tuple[dict, ...]) -> list[dict] | tuple[dict, ...]:
    """What another file's resolution may read of this file's facts: all but its calls.

    Imports, heritage and re-exports are read across files (bindings, base chains,
    barrels); calls only by the file that makes them.
    """
    return [fact for fact in facts if fact.get("relation") not in _CALL_RELATIONS] or ()


async def _build_full_in_chunks(
    graph_provider: IGraphDBProvider,
    builder: _Builder,
    index: SymbolIndex,
    org_id: str,
    record_group_id: str,
    reresolve: set[str],
    facts_source: CodeFactsSource,
    *,
    dry_run: bool,
    log: logging.Logger,
    fence: Callable[[], Awaitable[None]],
    started: float,
    guard: Callable[..., None],
    generation: int,
) -> EdgeBuildResult:
    """A full build that holds one slice of files' call facts at a time (the build of a repository that fits the host's memory).

    What resolving one file reads of another is its import bindings, its type
    table and its facts other than calls -- what an incremental build loads for
    the files it does not re-resolve. So every file's are loaded first, its
    imports bound, and then each slice's calls are resolved, written and dropped:
    the edges are those of resolving every file at once. The call facts read in
    the first pass wait on local disk, so each blob is read once. ``guard`` watches the first pass,
    while nothing is written, as it does the build that holds every file's facts.
    """
    result = builder.result
    guard("full build")        # says the build is a full one now, whatever it was asked for: a fallback to the bounded build must be one too
    with_blocks = record_order(index, [r for r in reresolve if index.blocks_by_record[r] is not None])
    kept: set[str] = set()
    with tempfile.TemporaryFile() as spill:
        async def park(calls: dict[str, dict[str, list[dict]]]) -> None:
            await _off_loop(pickle.dump, calls, spill, pickle.HIGHEST_PROTOCOL)

        unknown = await _load_facts(
            facts_source, index, org_id, set(with_blocks), result, log, guard=guard, park=park, order=with_blocks)
        if _store_presumed_down(unknown, len(with_blocks), facts_source):
            raise EdgeBuildAbortedError(
                f"stored facts unreadable for {len(unknown)} of {len(with_blocks)} files; "
                "keeping the existing edges"
            )
        # A file whose facts are unknown keeps the edges it has (see the build that holds every file's facts).
        unreadable = set(unknown)
        unknown |= impl_owner_files(index, unknown) & reresolve
        reresolve = reresolve - unknown
        kept |= unknown
        result.files_reresolved = len(reresolve)
        if kept:
            # A file whose resolution reads an unreadable file's bindings or type table keeps the edges it
            # has, as in an incremental build: resolved without them, it would lose calls a later build keeps.
            builder.track_unloaded(reresolve, set(reresolve))

        now = int(time.time() * 1000)
        written = 0

        async def flush(records: set[str]) -> None:
            nonlocal written
            if records:
                builder.written_from_elsewhere.update(
                    key for key in builder.edges if _source_record(index, key) not in records)
            if unreadable:
                stale = builder.readers_of(unreadable) & reresolve
                kept.update(stale)
                for key in [key for key in builder.edges if _source_record(index, key) in stale]:
                    del builder.edges[key]
                    builder.edge_context.pop(key, None)
                records = records - stale
            edges = await _off_loop(builder.prune_dangling)
            called_fields = builder.called_field_records(edges)
            known = (called_fields & reresolve) | \
                await _load_type_tables(facts_source, index, org_id, called_fields - reresolve)
            edges = builder.tag_callback_calls(edges, known)
            if not dry_run:
                for part in _chunks(edges):
                    await fence()
                    await _write_edges_as_owner(
                        graph_provider, [builder.edge_document(key, meta, now) for key, meta in part], fence)
                await _write_external_refs(graph_provider, builder, index, records, fence)
            written += len(edges)
            builder.edges.clear()
            builder.edge_context.clear()
            builder.external_refs_by_block.clear()

        imports_work = record_work(index, reresolve)
        await _off_loop(builder.resolve_imports, imports_work)
        builder.resolving = None
        del imports_work
        guard("resolved")
        guard("before writing")        # the last point at which a build over its reservation can still be bounded instead of written
        await flush(set())

        spill.seek(0)
        pending: dict[str, dict[str, list[dict]]] = {}
        slices = 0
        for chunk in _chunks([r for r in with_blocks if r not in unknown], FULL_BUILD_CHUNK_FILES):
            # The parked batches hold every readable file in the order it was parked: a slice is the next chunk of them.
            while not all(record_id in pending for record_id in chunk):
                pending.update(await _off_loop(pickle.load, spill))
            calls = {record_id: pending.pop(record_id) for record_id in chunk}
            for record_id, facts in calls.items():
                for block_id in (index.blocks_by_record[record_id] or ()):
                    index.rows[block_id] = replace(index.rows[block_id], pending_edges=facts.get(block_id, ()))
            records = set(calls)
            await _off_loop(_resolve_calls, builder, index, records)
            # The slice's calls and edges are held now: a build over its reservation here is built bounded instead, at the same
            # generation (its writes supersede what the earlier slices wrote: ``keep_newer``, and its final pass removes what it
            # did not write).
            guard("slice resolved")
            await flush(records)
            for record_id in records:
                for block_id in (index.blocks_by_record[record_id] or ()):
                    row = index.rows[block_id]
                    index.rows[block_id] = replace(row, pending_edges=_without_calls(row.pending_edges))
            builder.forget_per_file_lookups()
            slices += 1
            del calls

    reresolve -= kept
    result.files_reresolved = len(reresolve)
    if not dry_run:
        source_keys = _source_keys_for(index, reresolve)
        await fence()
        result.edges_removed = await _delete_previous_edges(
            graph_provider, org_id, record_group_id, source_keys, builder.build_id,
            # An edge of a later generation is a later owner's write; this build's own generation is its own lineage
            # (a retry under the same lease). An edge with no generation (written before it existed) qualifies.
            before_generation=generation + 1, fence=fence,
        )
    result.skipped_files = sorted(kept)
    result.edges_written = written
    result.duration_s = time.monotonic() - started
    return result


def _source_record(index: SymbolIndex, key: tuple[str, str, str]) -> str:
    """The file an edge starts in: its source block's, or the file itself (a TypeScript export)."""
    source = key[0].partition("/")[2]
    return index.record_by_block[source] or source


def _resolve_calls(builder: _Builder, index: SymbolIndex, records: set[str]) -> None:
    """Resolve the facts other than imports of *records*, whose imports every file's binding already holds."""
    work = [
        (block_id, fact)
        for record_id in sorted(records)
        for block_id in (index.blocks_by_record[record_id] or ())
        for fact in index.rows[block_id].pending_edges
    ]
    builder.result.pending_edges_seen += len(work)
    builder.resolve_rest(work)
    builder.resolving = None
    builder.link_overrides(records)


async def _write_external_refs(graph_provider: IGraphDBProvider, builder: _Builder, index: SymbolIndex,
                               record_ids: set[str], fence: Callable[[], Awaitable[None]]) -> None:
    """Block.externalRefs of the re-resolved files' blocks, written only where the list changed: rewriting every
    list would add a write per block to each build. Compared with the stored list the scan read, so a stale one
    (Neo4j merges a re-projection) is cleared to [] and a missing one (Arango replaces the document) is written
    again; missing and empty are the same "no refs"."""
    nodes: dict[str, dict[str, Any]] = {}
    generation = builder.generation
    for record_id in sorted(record_ids):
        for block_id in (index.blocks_by_record[record_id] or ()):
            refs = sorted(builder.external_refs_by_block.get(block_id, ()))
            row = index.rows[block_id]
            if refs != list(row.external_refs if row else ()):
                nodes[block_id] = {"externalRefs": refs, "externalRefsGeneration": generation}
    written = 0
    keys = list(nodes)
    for start in range(0, len(keys), _WRITE_CHUNK):
        await fence()
        # Written only while no later build has written the block's list (the generation is compared in the statement that writes, as
        # for the edges): an owner whose lease lapsed between the fence above and this write cannot put its list over the new owner's.
        written += len(await graph_provider.update_nodes_if(
            CollectionNames.BLOCKS.value, {key: nodes[key] for key in keys[start:start + _WRITE_CHUNK]},
            [Cond("externalRefsGeneration", NULL_OR_LE, generation)]))
    builder.result.external_refs_written += written      # a sliced build writes a slice's blocks at a time


def record_order(index: SymbolIndex, records: Iterable[str]) -> list[str]:
    """The order a build resolves files in: by path, then record id. A bounded build resolves its units in it, so an edge that
    several files' facts write (a Rust type's heritage, from each of its impls) keeps the same fact's data in both."""
    return sorted(records, key=lambda r: (index.file_by_record[r] or "", r))


def record_work(index: SymbolIndex, records: set[str]) -> list[tuple[str, dict]]:
    """The facts of these records in the whole build's order: the files in ``record_order``, each file's blocks in block order.

    Main's incremental ``_resolve`` took the records by id; this order is the whole build's (and a bounded build's), so a run that
    reads the same facts resolves them in the same order. No case I found has the order decide an edge: it keeps the runs alike."""
    return [(b, f) for r in record_order(index, records) for b in (index.blocks_by_record[r] or ())
            for f in index.rows[b].pending_edges]


def _resolve(builder: _Builder, index: SymbolIndex, reresolve: set[str]) -> list[tuple]:
    # In source order, as the full build's: `rows` is in scan order, so the last of two imports of a name differed.
    work = record_work(index, reresolve)
    builder.result.pending_edges_seen = len(work)
    builder.resolve_imports(work)
    builder.resolve_rest(work)
    builder.resolving = None
    builder.link_overrides(reresolve)
    return builder.prune_dangling()


# Files whose facts are read and installed at a time: a whole repo's facts are never loaded in one call.
_FACT_BATCH = 64
# A file's facts are known only once read (a few blocks can carry up to CODE_BLOCK_MAX_FACTS each), so the first batch is small; it doubles
# while a batch's facts stay under this many and halves when they do not, which keeps what one read holds before the guard looks bounded.
_FACT_BATCH_START = 8
_FACT_BATCH_FACTS = 100_000


async def _load_facts(
    source: CodeFactsSource,
    index: SymbolIndex,
    org_id: str,
    record_ids: set[str],
    result: EdgeBuildResult,
    log: logging.Logger,
    guard: Callable[..., None] | None = None,
    park: Callable[[dict[str, dict[str, list[dict]]]], Awaitable[None]] | None = None,
    order: list[str] | None = None,
) -> set[str]:
    """Swap the node residue for the blob's full facts on every re-resolved file.

    With ``park``, a file's row keeps all its facts but its calls, and each batch's calls are handed to ``park``
    instead of being held (a full build in slices resolves them later, a slice at a time); ``order`` is then the
    order the files are read and parked in.

    Runs after the re-resolve set is chosen, which only needs what the nodes
    carry. Returns the files whose facts could not be read or predate code
    metadata; the caller leaves their edges alone. Read a batch of files at a
    time, and ``guard`` (when given) is asked after each: a repo whose facts do
    not fit is found out while loading, not after.
    """
    unknown: set[str] = set()
    # A withheld file is counted in its config's or the Go vote's one summary line, not once per file and batch.
    withheld = source.held if isinstance(source, _Withheld) else frozenset()
    ordered = order if order is not None else sorted(record_ids)
    if guard is not None:
        guard("facts begin")
    done = 0
    start, size = 0, min(_FACT_BATCH_START, _FACT_BATCH)
    while start < len(ordered):
        batch = ordered[start:start + size]
        start += len(batch)
        loaded = await source.load(org_id, set(batch))
        held = sum(len(edges) for facts in loaded.values() for edges in facts.pending_edges.values())
        size = min(_FACT_BATCH, size * 2) if held <= _FACT_BATCH_FACTS else max(1, size // 2)
        parked: dict[str, dict[str, list[dict]]] = {}
        for record_id in batch:
            facts = loaded.get(record_id)
            if facts is None or not facts.recognised:
                result.facts_missing += 1
                unknown.add(record_id)
                if record_id not in withheld:
                    log.warning(
                        "No usable stored facts for record %s; keeping its existing edges",
                        record_id,
                    )
                continue
            result.facts_loaded += 1
            # A spilled index holds the unit's facts beside its rows (``pin``, dropped by ``unpin_all`` when the unit ends),
            # so the rows table is not written after the scan; an in-memory one swaps the row, as it always did.
            pin = getattr(index.rows, "pin", None)
            for block_id in (index.blocks_by_record[record_id] or ()):
                held = facts.pending_edges.get(block_id, [])
                loaded_row = replace(index.rows[block_id], pending_edges=_without_calls(held) if park is not None else held)
                if pin is not None:
                    pin(block_id, loaded_row)
                else:
                    index.rows[block_id] = loaded_row
            # A spilled index already holds the type table the pre-pass stored: writing the same table again, once per unit,
            # would be a write to a table the partitions otherwise only read.
            if facts.type_table and index.type_table_by_record[record_id] != facts.type_table:
                index.type_table_by_record[record_id] = facts.type_table
            if park is not None:
                parked[record_id] = facts.pending_edges
            done += 1
            if guard is not None:      # per file: one fact-heavy file must not get a whole batch's memory before it is noticed
                guard("facts", done, len(ordered))
        del loaded
        if park is not None:
            await park(parked)
        del parked
        if guard is not None:
            guard("facts loaded")
    return unknown


async def _load_ts_configs(source: CodeFactsSource | None, org_id: str,
                           paths: dict[str, str]) -> tuple[TsConfigs, set[str]]:
    """The repo's tsconfig/jsconfig settings, read from their stored JSON parse or, for a repository connector, their
    stored lines; and the JS/TS files under a config whose read failed, which keep the edges they have."""
    configs = {record_id: path for record_id, path in paths.items() if is_ts_config(path)}
    if source is None or not configs:
        return TsConfigs({}), set()
    loaded = await source.load(org_id, set(configs))
    # No blob (the JSON did not parse) or no fields in it: unread. Parsing stored lines and merging `extends` chains is
    # repo-controlled work: off the loop.
    ts_configs = await _off_loop(lambda: TsConfigs({
        path: (loaded[record_id].data_fields() or None) if record_id in loaded else None
        for record_id, path in configs.items()}))
    # A read that failed is not a repo without the config: resolving its folders by default rules would remove right edges.
    if not (failed := {record_id for record_id, facts in loaded.items() if facts.read_failed}):
        return ts_configs, set()
    # Only JS/TS resolution reads a tsconfig, and only the one nearest the file (with what it extends): a file of another
    # language, or under another config (a jsconfig beside a tsconfig is never selected), is built as usual.
    failed_paths = {configs[record_id] for record_id in failed if record_id in configs}
    held = {record_id for record_id, path in paths.items()
            if lang_family(None, path) in ("js", None) and ts_configs.nearest_reads(path, failed_paths)}
    logger.warning("%d tsconfig(s) unreadable; keeping the edges of %d file(s) under them", len(failed), len(held))
    return ts_configs, held


class _Withheld:
    """``source`` with ``held`` read as failed: every build path then keeps their edges and owes them, as for an unreadable blob.
    ``exempt`` (of ``held``) were held by choice, not unreadable: they are no sign the store is down (``_store_presumed_down``)."""

    def __init__(self, source: CodeFactsSource, held: set[str], exempt: frozenset[str] = frozenset()) -> None:
        self._source, self.held, self.exempt = source, held, exempt

    async def load(self, org_id: str, record_ids: set[str]) -> dict[str, RecordFacts]:
        from app.modules.code_graph.facts_source import RecordFacts
        out = await self._source.load(org_id, set(record_ids) - self.held)
        out.update({record_id: RecordFacts(recognised=False, read_failed=True) for record_id in record_ids & self.held})
        return out


def _store_presumed_down(unknown: set[str], files: int, source: CodeFactsSource | None) -> bool:
    """Whether so many of ``files`` were unreadable that the store is presumed down and the build aborts before any write."""
    counted = len(unknown - source.exempt) if isinstance(source, _Withheld) else len(unknown)
    return counted >= _MIN_MISSING_FACTS_TO_ABORT and counted > _MAX_MISSING_FACTS_SHARE * files


def _under_changed_ts_configs(configs: TsConfigs, paths: dict[str, str], touched: set[str],
                              deleted_names: set[str], held: set[str] = frozenset()) -> set[str]:
    """Every file under a folder whose tsconfig settings an added, edited or deleted config may have changed.

    ``held`` (the files under a config whose read failed) join when any config changed: the unread config may extend
    the changed one, so they are owed a rebuild and stay selected (and skipped) until it reads.

    A deleted config is known by the ``module:<path>`` its sync point keeps (``deleted_files``). That
    list holds every suffix of the path too; a suffix naming a live file is not the deleted one.
    """
    # shortcut: with no root tsconfig.json, deleting a nested one leaves its suffix `tsconfig.json`
    # unmatched, read as the root's, so the whole repo is re-resolved: correct but slow on a monorepo;
    # keep the deleted path whole on the sync point if that shows up.
    deleted = {name[len(MODULE_PREFIX):] for name in deleted_names if name.startswith(MODULE_PREFIX)}
    changed = {paths[r] for r in touched if r in paths and is_ts_config(paths[r])} \
        | {path for path in deleted - set(paths.values()) if is_ts_config(path)}
    if not changed:
        return set()
    folders = configs.folders_reading(changed)
    return {record_id for record_id, path in paths.items()
            if any(not folder or path.startswith(f"{folder}/") for folder in folders)} | held


async def _load_type_tables(source: CodeFactsSource, index: SymbolIndex, org_id: str,
                            record_ids: set[str]) -> set[str]:
    """Type tables of files this build did not re-resolve; the ones that could be read."""
    known: set[str] = set()
    for record_id, facts in (await source.load(org_id, record_ids)).items() if record_ids else ():
        if facts is not None and facts.recognised:
            known.add(record_id)
            if facts.type_table:
                index.type_table_by_record[record_id] = facts.type_table
    return known


async def _names_changed_by(graph_provider: IGraphDBProvider, index: SymbolIndex,
                            org_id: str, touched: set[str] | None) -> set[str]:
    """Names whose meaning the touched files may have changed.

    The definitions they added, removed, moved or re-kinded
    (``codeFiles.changedNames``; a removed one is no longer in their blocks),
    and the ``module:`` references that mean them, which is how an importer
    refers to a module that was just added or edited. Not every name they
    define: one edit to a file defining ``get`` re-resolved every file calling
    any ``get`` (R-7); callers already bound into the file are found by their
    edges instead (``_records_pointing_into``).
    Read for the touched records themselves rather than off the block scan: a
    file that lost every definition has no blocks left to be found by.
    """
    if not touched:
        return set()
    names: set[str] = set()
    for chunk in _chunks(sorted(touched), 2000):
        info = await graph_provider.get_file_paths_for_records(
            org_id=org_id, record_ids=chunk, raise_on_error=True
        )
        for record_id, file_info in info.items():
            names.update(file_info.changed_names)
            names.update(module_refs_of_path(file_info.file_path))
            if not file_info.has_code_file:
                # Nowhere to record its changes, so every name it defines.
                names.update((index.names_by_record[record_id] or ()))
    return names


def _macro_entry(raw: object) -> tuple[int, list[str]] | None:
    """A `macroTable` entry as (line, callee names); None for a malformed one, which then means no macro."""
    if not isinstance(raw, list) or len(raw) != 2 or not isinstance(raw[1], list):
        return None
    return (raw[0] if isinstance(raw[0], int) else 0), [c for c in raw[1] if isinstance(c, str)]


def _through_macros(index: SymbolIndex, names: set[str]) -> set[str]:
    """*names* plus every macro whose expansion reaches one: a file calling the macro calls what changed."""
    out = set(names)
    for _ in range(_MAX_MACRO_DEPTH):
        more = {macro for table in index.macro_table_by_record.values() for macro, raw in table.items()
                if macro not in out and (entry := _macro_entry(raw)) and not out.isdisjoint(entry[1])}
        if not more:
            break
        out |= more
    return out


def _select_reresolve_set(index: SymbolIndex, touched: set[str] | None,
                          changed_names: set[str] = frozenset()) -> set[str]:
    """Touched files plus the unchanged files whose edges they invalidate.

    A change in B can break an edge belonging to A: B deleting a symbol leaves
    A's edge dangling or binds it elsewhere, B adding one means A's unresolved
    reference should now resolve. Neither shows up in A's own timestamp, and a
    deleted name is no longer in B's blocks -- ``changed_names`` carries it.
    """
    if touched is None:
        return set(index.blocks_by_record)

    selected = set(touched)

    # B added or removed a name -> re-resolve anything that references that name.
    if changed_names:
        changed_names = _through_macros(index, changed_names) | _heritage_member_names(index, changed_names)
        for record_id, names in index.referenced_names_by_record.items():
            if record_id not in selected and not changed_names.isdisjoint(names):
                selected.add(record_id)
        selected |= _transitive_includers(index, changed_names)
    return selected


def _heritage_member_names(index: SymbolIndex, changed_names: set[str]) -> set[str]:
    """The member names of each base or mixin a type gained or lost (`HERITAGE_CHANGED_PREFIX`) and of everything it
    inherits in turn, by name: a call resolved through the type's old chain, or due to resolve through its new one,
    names one of them. Matched by name, so more files than needed may be selected, never fewer."""
    queue = [n[len(HERITAGE_CHANGED_PREFIX):] for n in changed_names if n.startswith(HERITAGE_CHANGED_PREFIX)]
    if not queue:
        return set()
    seen: set[str] = set()
    types: set[str] = set()
    while queue:
        name = queue.pop()
        if name in seen:
            continue
        seen.add(name)
        # Any block so named, not only `type_blocks`: a Ruby module is a mixin but no type.
        for block_id in index.candidates(name):
            if (row := index.rows[block_id]) is not None:
                types.add(block_id)
                queue.extend(f.get("toName") for f in row.pending_edges if f.get("toName") and f.get("relation")
                             in (RecordRelations.INHERITS.value, RecordRelations.IMPLEMENTS.value))
    # A member is a child block of the type, or a method declared outside it (Go `func (a A) Ping`, `method:A.Ping`)
    # in its package: read from the files of the types' folders.
    # shortcut: C++ `Foo::bar` in a file of another folder is not read; widen to the repo if that shows up.
    owners = {f"{(index.rows[t].qualified_name or '').partition(':')[2]}." for t in types}
    folders = {posixpath.dirname(index.rows[t].file_path or "") for t in types}
    out: set[str] = set()
    for record_id, file_path in index.file_by_record.items():
        if not file_path or posixpath.dirname(file_path) not in folders:
            continue
        for block_id in index.blocks_by_record[record_id] or ():
            row = index.rows[block_id]
            if row is not None and row.name and (row.parent_block_id in types or any(
                    (row.qualified_name or "").partition(":")[2].startswith(o) for o in owners)):
                out.add(row.name)
    return out


def _go_package_importers(index: SymbolIndex, imports: ImportResolution, touched: set[str] | None) -> set[str]:
    """The records importing the package of a touched non-test Go file, by its exact import path: a file added to a
    package owes each importer an IMPORTS_FROM edge, and the importer names the package (`module:example.com/app/store`),
    never the file. A body edit selects no more: the package's importers already point into the file."""
    # As the projection writes the importer's name (`module_ref`: a root module `example.com` is `module:example/com`).
    wanted = {ref for record_id in touched or ()
              if (file_path := index.file_by_record[record_id] or "").endswith(".go")
              for import_path in imports.go_import_paths(file_path) if (ref := module_ref(import_path, file_path))}
    if not wanted:
        return set()
    return {record_id for record_id, names in index.referenced_names_by_record.items()
            if not wanted.isdisjoint(names)}


def _vote_kept(repo_globals: RepoGlobals, prior: dict[str, str] | None) -> dict[str, str] | None:
    """The vote this build's Go edges stand under: the stored one when every Go file is held (an unreadable Go file, so
    no Go edge is written under the vote just taken), else that vote. Relies on the vote holding every Go file (CG42)."""
    return prior if repo_globals.held else (repo_globals.go_modules or {})


def _go_vote_importers(index: SymbolIndex, repo_paths: set[str], before: dict[str, str] | None,
                       now: dict[str, str] | None) -> set[str]:
    """The records naming a package under a go.mod folder whose module path the repo-wide vote changed (a go.mod added
    or removed, or an import edit elsewhere tipping the vote): under the old path they may hold edges that are now
    wrong, under the new one they owe edges. None *before*: no vote kept yet, nothing to compare."""
    if before is None or now is None or before == now:
        return set()
    roots = {root for root in before.keys() | now.keys() if before.get(root) != now.get(root)}
    folders = {posixpath.dirname(p) for p in repo_paths if p.endswith(".go") and not p.endswith("_test.go")}
    wanted: set[str] = set()
    for root in roots:
        for module in {before.get(root), now.get(root)} - {None}:
            for folder in folders:
                if folder == root:
                    path = module
                elif not root or folder.startswith(root + "/"):
                    path = f"{module}/{folder[len(root) + 1 if root else 0:]}"
                else:
                    continue
                if ref := module_ref(path):
                    wanted.add(ref)
    return {record_id for record_id, names in index.referenced_names_by_record.items() if not wanted.isdisjoint(names)}


def _transitive_includers(index: SymbolIndex, changed_names: set[str]) -> set[str]:
    """The records that see a file whose include list changed through their includes, at any depth: their
    direct includers are selected by the file's `module:` names, the rest only here."""
    by_family: dict[str, set[str]] = {}
    for name in changed_names:
        if name.startswith(INCLUDES_CHANGED_PREFIX):
            path = name[len(INCLUDES_CHANGED_PREFIX):]
            by_family.setdefault(lang_family(None, path) or "", set()).add(path)
    out: set[str] = set()
    for family, paths in by_family.items():
        hook = rules_for(family).includers
        out.update(index.record_by_file[p] for p in (hook(index, paths) if hook else ()) if index.record_by_file[p] is not None)
    return out


def _with_impl_partners(index: SymbolIndex, reresolve: set[str], touched: set[str] = frozenset(),
                        changed_names: set[str] = frozenset(), dropped_imports: set[str] = frozenset()) -> set[str]:
    """*reresolve* plus the files at the other end of an impl's heritage edge, which starts at the type the impl
    names (Rust), in another file. A type's file deletes and rewrites its types' heritage, from their impls' facts:
    every impl file of its types comes too. A touched file's impls may have changed or gone (a removed one's name is
    in *changed_names*): their types' files come too, to drop what they no longer implement. Matched by name, so a
    few same-named files more than needed may be re-resolved, never fewer. A link the current facts no longer hold
    (a `use ... as` alias or path edited away) is not matched by name at all: the types a touched file imported
    before this build and no longer does (*dropped_imports*) come too, whatever else shares their name.
    """
    names = _ImplNames.of(index)
    record = index.rows
    touched_impls = {name for name, blocks in names.impls.items() if any(record[b].record_id in touched for b in blocks)}
    selected = set(reresolve) | {record[b].record_id for b in dropped_imports if (record[b] is not None)}
    for name in set(changed_names) | touched_impls:
        selected.update(record[b].record_id for linked in names.group(name) for b in names.types.get(linked, ()))
    type_names = {name for name, blocks in names.types.items() if any(record[b].record_id in selected for b in blocks)}
    for name in type_names:
        selected.update(record[b].record_id for linked in names.group(name) for b in names.impls.get(linked, ()))
    return selected


def impl_owner_files(index: SymbolIndex, record_ids: set[str]) -> set[str]:
    """The files that define the types the impls in ``record_ids`` name (Rust). An impl's heritage edge starts at the type it names, in the
    type's file: a build that cannot read the impl's facts writes none of those edges, and the cleanup of the type's file would remove them,
    so those files are left as they are (and owed) with the impl's."""
    if not record_ids:
        return set()
    names = _ImplNames.of(index)
    record = index.rows
    owners: set[str] = set()
    for name, blocks in names.impls.items():
        if any(record[b].record_id in record_ids for b in blocks):
            owners.update(record[b].record_id for linked in names.group(name) for b in names.types.get(linked, ()))
    return owners


async def _type_imports_dropped(graph_provider: IGraphDBProvider, index: SymbolIndex, imports: ImportResolution,
                                touched: set[str]) -> set[str]:
    """The type blocks a touched file imported in the previous build (its IMPORTS edges, which this build has not
    replaced yet) that its current imports no longer reach, by the defining file and name, not the name alone. Only
    for files whose family's impls name their type (`_with_impl_partners`)."""
    found: set[str] = set()
    for record_id in sorted(touched):
        file_path = index.file_by_record[record_id]
        family = lang_family(None, file_path)
        if not file_path or not rules_for(family).impl_blocks_name_their_type:
            continue
        edges = await graph_provider.get_edges_from_node(
            f"{CollectionNames.RECORDS.value}/{record_id}", CollectionNames.RECORD_LINKS.value, raise_on_error=True)
        before = {target for edge in edges or ()
                  if edge.get("source") == CODE_GRAPH_SOURCE
                  and edge.get("relationshipType") == RecordRelations.IMPORTS.value
                  and (target := (edge.get("_to") or "").partition("/")[2]) in index.type_blocks}
        if not before:
            continue
        now = {(imports.resolve(fact.get("qualifiedPrefix") or "", file_path, family), fact.get("toName"))
               for block_id in (index.blocks_by_record[record_id] or ())
               for fact in index.rows[block_id].pending_edges
               if fact.get("relation") == RecordRelations.IMPORTS.value}
        found.update(b for b in before if (index.file_by_block[b], index.rows[b].name) not in now)
    return found


def cleanup_only(index: SymbolIndex, record_ids: Iterable[str]) -> set[str]:
    """The records among ``record_ids`` with no blocks (a file emptied since its edges were written): no facts to read, edges to remove."""
    return {r for r in record_ids if r != "*" and index.blocks_by_record[r] is None}


def _source_keys_for(index: SymbolIndex, record_ids: set[str]) -> list[str]:
    """Every `_from` key an edge produced by these records could carry."""
    keys: list[str] = []
    for record_id in record_ids:
        keys.append(f"{CollectionNames.RECORDS.value}/{record_id}")
        keys.extend(
            f"{CollectionNames.BLOCKS.value}/{block_id}"
            for block_id in (index.blocks_by_record[record_id] or ())
        )
    return keys


async def _records_pointing_into(
    graph_provider: IGraphDBProvider,
    index: SymbolIndex,
    org_id: str,
    record_group_id: str,
    touched: set[str],
) -> set[str]:
    """Records whose existing edges land inside a touched file.

    If B deletes or renames a symbol, A's edge into it is now dangling even
    though A never changed, so A has to be re-resolved to drop it.
    """
    target_keys = _source_keys_for(index, touched)
    if not target_keys:
        return set()

    found: set[str] = set()
    for chunk in _chunks(target_keys, 2000):
        rows = await graph_provider.get_edges_by_target_keys(
            target_keys=chunk,
            edge_collection=CollectionNames.RECORD_LINKS.value,
            filters={
                "source": CODE_GRAPH_SOURCE,
                "orgId": org_id,
                "recordGroupId": record_group_id,
            },
            raise_on_error=True,
        )
        for key in rows:
            if not isinstance(key, str):
                continue
            collection, _, ident = key.partition("/")
            if collection == CollectionNames.RECORDS.value:
                found.add(ident)
            elif collection == CollectionNames.BLOCKS.value:
                record_id = index.record_by_block[ident]
                if record_id:
                    found.add(record_id)
    return found


async def _write_edges_as_owner(graph_provider: IGraphDBProvider, edges: list[dict[str, Any]],
                                fence: Callable[[], Awaitable[None]] | None = None) -> None:
    """Write edges that never replace a newer build's. A store that refuses the write because another writer holds the edge (ArangoDB
    error 1200 while a newer build's transaction is open) may be telling this build it is no longer the owner: ``fence`` says whether
    it is (raising ``LeaseLostError`` when not). A build that still holds its lease gets the store's own error, so the failure is
    recorded and retried by the normal policy."""
    try:
        await graph_provider.batch_upsert_node_relations(edges, keep_newer=True)
    except Exception as exc:
        await _fence_after_conflict(graph_provider, exc, fence)
        raise


async def _fence_after_conflict(graph_provider: IGraphDBProvider, exc: Exception,
                                fence: Callable[[], Awaitable[None]] | None) -> None:
    """After a write conflict, ask whether this build still owns its lease; ``fence`` raises ``LeaseLostError`` when it does not."""
    if fence is not None and graph_provider.is_write_conflict(exc):
        await fence()


async def _delete_previous_edges(graph_provider: IGraphDBProvider, org_id: str,
                                 record_group_id: str, source_keys: list[str],
                                 build_id: str, before_generation: int | None = None,
                                 fence: Callable[[], Awaitable[None]] | None = None) -> int:
    """Remove the code_graph edges sourced by the re-resolved files that this
    build (``build_id``) did not write.

    Scoped by `_from`: an unscoped delete would erase edges belonging to files
    this run is not going to rebuild.
    """
    if not source_keys:
        return 0

    removed = 0
    for chunk in _chunks(source_keys, 2000):
        if fence is not None:
            await fence()
        try:
            removed += await graph_provider.delete_edges_by_source_keys(
                source_keys=chunk,
                edge_collection=CollectionNames.RECORD_LINKS.value,
                filters={
                    "source": CODE_GRAPH_SOURCE,
                    "orgId": org_id,
                    "recordGroupId": record_group_id,
                },
                exclude={"buildId": build_id},
                # An owner whose lease lapsed mid-pass must not remove what the next owner has written since.
                older_than={"buildGeneration": before_generation} if before_generation is not None else None,
            )
        except Exception as exc:
            if before_generation is not None:
                await _fence_after_conflict(graph_provider, exc, fence)
            raise
    return removed
