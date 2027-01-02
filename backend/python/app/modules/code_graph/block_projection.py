"""Project a parsed code file's blocks into ArangoDB nodes and local edges.

Writes the structural relations whose endpoints are both known while parsing a
single file -- CONTAINS, METHOD, DEFINES. Cross-file relations are carried on
each node as ``pendingEdges`` and resolved later by ``edge_builder``.

A block deliberately does not carry its file path. The path belongs to the
record (``codeFiles.filePath``) and changes without the blocks changing -- a
directory rename moves every file and touches no symbol -- so readers join on
``recordId`` rather than storing ~30 copies per file that then go stale.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames, RecordRelations
from app.modules.code_graph.family_rules import rules_for
from app.modules.code_graph.guards import lang_family
from app.modules.code_graph.module_refs import (
    HERITAGE_CHANGED_PREFIX,
    includes_changed_ref,
    module_ref,
)
from app.modules.code_graph.version import parse_version, parser_version_for
from app.modules.parsers.code_parser.languages.csharp import GLOBAL_USING
from app.modules.parsers.code_parser.models import (
    DECLARATION,
    FIXTURE_MARK,
    RETURNS,
    STATIC,
)
from app.utils.error_class import error_text

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Iterator

    from app.models.blocks import Block, BlockGroup, BlocksContainer
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

__all__ = [
    "BlockProjectionContext",
    "FILE_SUMMARY_QUALIFIED_NAME",
    "RESIDENT_RELATIONS",
    "block_key_for",
    "changed_folder_scope",
    "changed_heritage",
    "changed_includes",
    "changed_macros",
    "drop_code_file_blocks",
    "serialize_block_for_graph",
    "write_code_file_blocks_to_graph",
]

_STRUCTURE_CONSTRAINT_PREFIX = "structure"
FILE_SUMMARY_QUALIFIED_NAME = "file_summary:1"

# The only facts kept on the node: what the edge builder reads for *every* file
# on *every* build. Heritage, to walk the base classes of files it is not
# re-resolving; re-exports, to follow barrel chains through them. Calls and
# imports -- most of the bytes -- are read only for the files being re-resolved
# and come from the record's blob, which holds this same parse.
RESIDENT_RELATIONS = frozenset({
    RecordRelations.INHERITS.value,
    RecordRelations.IMPLEMENTS.value,
    RecordRelations.RE_EXPORTS.value,
})
# A module specifier (`.base`, `shopkit.pricing`) never matches a defined symbol
# name, so the per-file name list keeps only its last segment: the module's own
# name, which is what a build compares when that module is added or changed.
_MODULE_SPECIFIER_RELATIONS = frozenset({
    RecordRelations.IMPORTS_FROM.value,
    RecordRelations.RE_EXPORTS.value,
})

# A projected block should be well under this. Exceeding it means pendingEdges
# grew unexpectedly, which matters because these are traversed nodes and there
# is no configured ArangoDB document-size headroom in this deployment.
_NODE_SIZE_WARN_BYTES = 10240

_WRITE_CHUNK = 500
_RETRY_DELAYS = (0.1, 0.2, 0.4)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BlockProjectionContext:
    org_id: str
    record_id: str
    record_group_id: str | None
    connector_id: str | None
    language: str | None = None
    # Repo-relative path; a Python package's `__init__.py` keeps its imports on
    # the node (see RESIDENT_RELATIONS).
    file_path: str | None = None


def block_key_for(record_id: str, qualified_name: str) -> str:
    """Deterministic Arango ``_key`` for a symbol.

    Scoped by *record* rather than by file path. The qualified name is only
    unique within a file, so something must disambiguate it -- and the record
    survives a move where the path does not: the connector detects renames
    (`_reconcile_sha_moves`) and `on_records_moved` reuses the existing vertex,
    keeping the same id. A path-derived key would change on every rename, and
    since a pure rename emits no re-index event, nothing would ever repair it.

    The record id is a uuid4, so nothing further is needed to make this unique.
    `recordGroupId` in particular must stay out: a cross-group move keeps the
    record and swaps the group, which would re-key every block of the file and
    strand its edges -- the same failure a path-derived key has.

    Deterministic so re-runs produce identical keys and existing CONTAINS edges
    stay valid.
    """
    digest = hashlib.sha256(f"{record_id}:{qualified_name}".encode("utf-8"))
    return digest.hexdigest()[:32]


def _now_ms() -> int:
    return int(time.time() * 1000)


def serialize_block_for_graph(
    item: Block | BlockGroup,
    ctx: BlockProjectionContext,
    *,
    block_id: str,
    is_block_group: bool,
    parent_block_id: str | None,
) -> dict[str, Any]:
    """The single place a block becomes a graph document.

    Every writer goes through here. Letting each writer stringify enums on its
    own is how field-name drift starts.
    """
    # The Arango `blocks` schema rejects these server-side; Neo4j has no
    # equivalent (existence constraints are Enterprise-only and its app-side
    # validation skips `required`), so the invariant is held here for both. A
    # block without them is unscoped: every org-filtered lookup misses it.
    if not (isinstance(ctx.org_id, str) and ctx.org_id):
        raise ValueError(f"block {block_id!r} has no orgId")
    if not (isinstance(ctx.record_id, str) and ctx.record_id):
        raise ValueError(f"block {block_id!r} has no recordId")
    meta = item.code_metadata
    now = _now_ms()
    doc: dict[str, Any] = {
        "id": block_id,
        "orgId": ctx.org_id,
        "recordId": ctx.record_id,
        "recordGroupId": ctx.record_group_id,
        "connectorId": ctx.connector_id,
        "name": item.name,
        # What a bare-name lookup matches on, exactly and through an index (SC-6).
        # lower(), not casefold(): it must equal the databases' LOWER/toLower,
        # which the backfill uses.
        "nameFolded": item.name.lower() if item.name else None,
        # The parser and projection this block was made by (O-10).
        # The stored `language` below decides it, so the stamp and the backfill's per-language count agree.
        "parserVersion": parser_version_for((meta.language or ctx.language) if meta else None),
        "index": item.index,
        "isBlockGroup": is_block_group,
        "isExternal": False,
        "parentBlockId": parent_block_id,
        "contentHash": item.content_hash,
        "createdAtTimestamp": now,
        "updatedAtTimestamp": now,
        # Every optional field is written even when empty. Neo4j upserts with
        # `SET n += props`, which cannot drop a key that is simply absent,
        # while Arango replaces the whole document -- so omitting one here
        # means the two backends disagree the moment a symbol loses its last
        # cross-file reference, and the stale `pendingEdges` resolves the
        # removed edge back into existence. `None` is what clears a Neo4j
        # property, and the schema admits it for all of these.
        "subType": item.sub_type.value if item.sub_type is not None else None,
        "kind": ((meta.kind or "").lower() or None) if meta else None,
        "modifiers": (meta.modifiers or None) if meta else None,
        # The edge builder drops a member value landing on one: `self.text` reads a property.
        "isAccessor": True if meta and meta.is_accessor else None,
        "qualifiedName": meta.qualified_name if meta else None,
        "typeParamCount": (meta.type_param_count or None) if meta else None,
        "startLine": meta.start_line if meta else None,
        "endLine": meta.end_line if meta else None,
        "language": (meta.language or ctx.language) if meta else None,
        "pendingEdges": (_resident_facts(meta.pending_edges, package_init=_is_package_init(ctx.file_path),
                                         imports=rules_for(lang_family(meta.language or ctx.language,
                                                                       ctx.file_path)).resident_imports)
                         or None)
        if meta else None,
        # Both moved to the blob. Still written, as None, so a node projected
        # before that change is cleared instead of keeping a stale copy.
        "typeTable": None,
        # Unlike typeTable, read for every file on every build: a header's macros expand in files it is not
        # re-resolving.
        "macroTable": (meta.macro_table or None) if meta else None,
        # Moved to codeFiles node. Still written as None so nodes projected
        # before that change are cleared.
        "referencedNames": None,
    }
    return doc


def _is_package_init(file_path: str | None) -> bool:
    # Any Rust module can re-export with `pub use` (`time.rs` beside `time/`), not only mod.rs and lib.rs.
    return bool(file_path) and (file_path.rsplit("/", 1)[-1] == "__init__.py" or file_path.endswith(".rs"))


def _resident_facts(facts: list[dict] | None, *, package_init: bool = False, imports: bool = False) -> list[dict]:
    """A package `__init__.py`'s imports are its re-exports (`from .base import
    Model` makes `models.Model`), which every build follows, so they stay too; so
    do the IMPORTS_FROM of a family whose rules keep them (`resident_imports`: a
    C/C++ file sees what its includes include, through headers an incremental
    build is not re-resolving), and a C# `global using`, which scopes every file
    of its project."""
    keep = RESIDENT_RELATIONS | ({RecordRelations.IMPORTS.value} if package_init else frozenset()) \
        | ({RecordRelations.IMPORTS_FROM.value} if imports else frozenset())
    return [fact for fact in facts or () if fact.get("relation") in keep or fact.get("context") == GLOBAL_USING]



def _folder_scope(folder: str) -> str:
    """The name a file under *folder* references so a change to the folder's `global using`s re-resolves it."""
    return f"folder-scope:{folder}"


def _folder_scopes(file_path: str | None) -> set[str]:
    if not file_path or not file_path.endswith(".cs"):
        return set()
    parts = file_path.split("/")[:-1]
    return {_folder_scope("/".join(parts[:i])) for i in range(len(parts) + 1)}


def _global_usings(rows: Iterable[dict]) -> set[str]:
    return {fact.get("toName") for row in rows for fact in row.get("pendingEdges") or ()
            if fact.get("context") == GLOBAL_USING}


def changed_folder_scope(file_path: str | None, before: Iterable[dict], after: Iterable[dict]) -> set[str]:
    """The file's folder scope when its `global using`s changed (added, edited or removed)."""
    if not file_path or _global_usings(before) == _global_usings(after):
        return set()
    return {_folder_scope(file_path.rpartition("/")[0])}


def _referenced_names(container: BlocksContainer, file_path: str | None = None) -> list[str] | None:
    """Every symbol name the file references, deduplicated, plus the modules it imports.

    The edge builder's only question about a file it is not re-resolving is
    "does it mention a name the changed files define?" -- this answers it
    without the facts themselves. Modules go in as ``module:<path>``
    (``module_refs``), resolved against *file_path* where relative.
    """
    names: set[str] = _folder_scopes(file_path)
    # A C++ receiver is typed by declarations elsewhere: its class (`Conn* c; c->open()`, which a second Conn or a
    # forward declaration given a body makes ambiguous) and, for a field (`m_list.notify()`), the field's own
    # declaration (_changed_member_types). Either changing re-resolves this file.
    receivers = rules_for(lang_family(None, file_path)).implicit_member_receivers
    for item in (*container.block_groups, *container.blocks):
        meta = item.code_metadata
        for fact in (meta.pending_edges if meta else None) or ():
            receiver_type = fact.get("receiverType")
            if isinstance(receiver_type, str) and receiver_type.startswith("=") \
                    and rules_for(lang_family(meta.language, file_path)).typed_receiver_chains:
                # `=self.config().colors` is typed through `config` and `colors` wherever they are declared, so a
                # file changing one re-resolves this one.
                names.update(re.findall(r"\w+", receiver_type))
            if receivers and fact.get("isMemberCall"):
                names.update(n for n in (fact.get("receiver"), fact.get("receiverType"))
                             if isinstance(n, str) and n.isidentifier())
            if isinstance(receiver_type, str) and receiver_type.startswith(FIXTURE_MARK):
                # `def test_x(svc): svc.run()` is typed by the fixture `svc` (here or a conftest.py above), so a
                # fixture added, removed or renamed there re-resolves this file.
                # shortcut: an edit that changes only the fixture's return type keeps its name, so it does not;
                # add the fixture's file to the referencer set if stale fixture types show up.
                names.add(receiver_type[len(FIXTURE_MARK):])
            name = fact.get("toName")
            if not isinstance(name, str) or not name:
                continue
            if fact.get("relation") in _MODULE_SPECIFIER_RELATIONS:
                ref = module_ref(name, file_path)
                if ref:
                    names.add(ref)
                continue
            names.add(name)
            # `from pkg import sub` may import a module, not a name in pkg.
            prefix = fact.get("qualifiedPrefix")
            if isinstance(prefix, str) and prefix and "/" not in prefix:
                ref = module_ref(prefix + ("" if prefix.endswith(".") else ".") + name, file_path)
                if ref:
                    names.add(ref)
    return sorted(names) or None


# How long a file keeps reporting names whose definitions it changed. Builds
# normally run minutes after a projection; this only has to outlast a build
# that keeps failing.
# shortcut: names are not cleared once a build has used them, so a file edited
# again within the TTL re-selects their referencers; clear them conditionally
# (on changedNamesAt) after a successful build if that shows up in build sizes.
_CHANGED_NAMES_TTL_MS = 7 * 24 * 3600 * 1000


def changed_macros(before: Iterable[dict[str, Any]], after: Iterable[dict[str, Any]]) -> set[str]:
    """The macros the file added, removed or gave other callees: every file calling one expands it anew.
    Only the callees count, so a line inserted above a macro re-selects no caller elsewhere."""
    def callees(docs: Iterable[dict[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for doc in docs:
            table = _decoded(doc.get("macroTable"))
            for name, entry in (table if isinstance(table, dict) else {}).items():
                out[name] = entry[1] if isinstance(entry, list) and len(entry) > 1 else entry
        return out

    old, new = callees(before), callees(after)
    return {name for name in old.keys() | new.keys() if old.get(name) != new.get(name)}


def changed_includes(file_path: str | None, before: Iterable[dict[str, Any]],
                     after: Iterable[dict[str, Any]]) -> set[str]:
    """The file's include-change mark when its `#include` list changed (added, edited, emptied or deleted), for a
    family whose include facts stay on its nodes: every file including it, transitively, sees through it."""
    if not file_path or not rules_for(lang_family(None, file_path)).resident_imports:
        return set()

    def includes(rows: Iterable[dict[str, Any]]) -> set[str]:
        return {fact.get("toName") for row in rows for fact in _decoded(row.get("pendingEdges")) or ()
                if isinstance(fact, dict) and fact.get("relation") == RecordRelations.IMPORTS_FROM.value}

    return {includes_changed_ref(file_path)} if includes(before) != includes(after) else set()


def changed_heritage(before: Iterable[dict[str, Any]], after: Iterable[dict[str, Any]]) -> set[str]:
    """A mark per base or mixin a block gained, lost or moved (`class C(A)` now `C(B)`, `C(A, B)` now `C(B, A)`, a reopened
    Ruby class's `include M`, `include` turned `extend`, `Base` now `Base<int>`, or only the import binding its name changed),
    and per base of a block added to or removed from a file already
    projected (a rename is both): a call elsewhere that resolved through the old chain, maybe from a subclass, or now
    resolves through the new one, names a method of it."""
    def bases(rows: Iterable[dict[str, Any]]) -> dict[Any, set[tuple]]:
        out: dict[Any, set[tuple]] = {}
        for row in rows:
            heritage = [f for f in _decoded(row.get("pendingEdges")) or () if isinstance(f, dict)
                        and f.get("relation") in (RecordRelations.INHERITS.value, RecordRelations.IMPLEMENTS.value)]
            # The position is part of the fact: the base order is the method resolution order.
            out.setdefault(row.get("_key") or row.get("id"), set()).update(
                (f.get("relation"), f.get("toName"), f.get("qualifiedPrefix"), f.get("context"), f.get("typeArgs"), i,
                 tuple(f.get("boundTo") or ()))
                for i, f in enumerate(heritage))
        return out
    was, now = bases(before), bases(after)
    # shortcut: a file's first projection marks nothing (else every base of the repo stays marked for the changedNames
    # TTL, and a body edit reselects much of it), so a new file defining a base that was dangling does not rebind a
    # caller two hops away (`Sub(Service)` with `Service` new) until a full build; upgrade with the TTL's (clear marks
    # once a build has used them).
    if not was:
        return set()
    moved = [base for key in was.keys() | now.keys() for base in was.get(key, set()) ^ now.get(key, set())]
    return {HERITAGE_CHANGED_PREFIX + name for base in moved
            for name in (base[1], base[6][1] if base[6] and not base[2] else None) if name}


def _bind_heritage(docs: list[dict[str, Any]], facts: Iterable[dict[str, Any]]) -> None:
    """Stamp each base or mixin fact with the import binding its name (`boundTo`: module, declared name), from the
    file's import facts, which its nodes do not keep: `changed_heritage` then sees an import-only swap
    (`from m1 import Base` now `m2`) and an aliased base's declared name (`Base1 as Left`)."""
    binds = {f.get("localName") or f.get("toName"): [f.get("qualifiedPrefix"), f.get("toName")]
             for f in facts if isinstance(f, dict) and f.get("toName") and (f.get("relation") == RecordRelations.IMPORTS.value
             or (f.get("relation") == RecordRelations.IMPORTS_FROM.value and f.get("localName")))}
    if not binds:
        return
    def bound(f: dict[str, Any]) -> list | None:
        if f.get("relation") in (RecordRelations.INHERITS.value, RecordRelations.IMPLEMENTS.value):
            return binds.get((f.get("qualifiedPrefix") or f.get("toName") or "").split(".")[0])
        return None
    for doc in docs:
        if doc.get("pendingEdges"):     # copies: the facts are the parsed container's, which the blob keeps as parsed
            doc["pendingEdges"] = [{**f, "boundTo": b} if (b := bound(f)) else f for f in doc["pendingEdges"]]


def _decoded(value: Any) -> Any:  # noqa: ANN401 -- a stored map or list, or its JSON
    """A stored map or list; Neo4j keeps one as JSON."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _changed_linkage(before: Iterable[dict[str, Any]], after: Iterable[dict[str, Any]]) -> set[str]:
    """Blocks kept under one id that gained or lost STATIC or DECLARATION, or changed the class they return (C++
    RETURNS): a call in another file may now reach one, or no longer may (a forward declaration `class Conn;` given
    a body is a second Conn), or a chain through one (`pool.get()->open()`) now types another class."""
    def marks(row: dict[str, Any]) -> tuple[bool, bool, tuple[str, ...]]:
        words = row.get("modifiers") or ()
        return STATIC in words, DECLARATION in words, tuple(w for w in words if w.startswith(RETURNS))
    was = {row.get("_key") or row.get("id"): marks(row) for row in before}
    return {doc["name"] for doc in after if doc.get("name") and doc["id"] in was and was[doc["id"]] != marks(doc)}


def _changed_member_types(before: Iterable[dict[str, Any]], after: Iterable[dict[str, Any]]) -> set[str]:
    """Fields kept under one id whose text changed, where a field's declared type types a receiver in another file
    (`typed_receiver_chains`, `implicit_member_receivers`): Rust's `colors: Colors` becoming `colors: Paint` retypes
    `a.config.colors.matched()` elsewhere; C++'s `CoroutineWaitList m_list;` becoming `Other m_list;` in foo.hpp
    retypes `m_list.notify()` in foo.cpp."""
    def typed_by_fields(language: str | None) -> bool:
        rules = rules_for(lang_family(language, None))
        return rules.typed_receiver_chains or rules.implicit_member_receivers
    was = {row.get("_key") or row.get("id"): row.get("contentHash") for row in before if row.get("kind") == "field"}
    return {doc["name"] for doc in after if doc.get("name") and doc["id"] in was
            and was[doc["id"]] != doc.get("contentHash") and typed_by_fields(doc.get("language"))}


def _merge_changed_names(code_file: dict[str, Any], changed: set[str]) -> dict[str, Any]:
    """``changedNames`` for the codeFiles node: these names plus recent earlier ones.

    The next incremental build re-resolves every file that references one of
    them. Without it, a file that dropped a definition left its callers bound
    to nothing, or never bound them to another definition of the same name,
    until a full rebuild (R-3); and selecting by every name the file defines
    re-resolved most of the repo on any edit (R-7). Earlier names are kept,
    not replaced: a second projection can land before the build that was meant
    to see the first.
    """
    now = _now_ms()
    earlier = code_file.get("changedNames") or []
    if now - (code_file.get("changedNamesAt") or 0) > _CHANGED_NAMES_TTL_MS:
        earlier = []
    return {"changedNames": sorted(changed | set(earlier)), "changedNamesAt": now}


def _assert_projection_size(doc: dict[str, Any], log: logging.Logger) -> None:
    encoded = json.dumps(doc, default=str).encode("utf-8")
    if len(encoded) <= _NODE_SIZE_WARN_BYTES:
        return
    sizes = {
        key: len(json.dumps(value, default=str).encode("utf-8"))
        for key, value in doc.items()
    }
    largest = sorted(sizes.items(), key=lambda kv: kv[1], reverse=True)[:5]
    log.warning(
        "Oversized block projection: recordId=%s blockId=%s bytes=%d largest=%s",
        doc.get("recordId"), doc.get("id"), len(encoded), largest,
    )


async def _with_retry[T](coro_factory: Callable[[], Awaitable[T]], *, what: str, log: logging.Logger) -> T:
    last: Exception | None = None
    for attempt, delay in enumerate((*_RETRY_DELAYS, None)):
        try:
            return await coro_factory()
        except Exception as exc:  # retried then re-raised
            last = exc
            if delay is None:
                break
            log.warning("%s failed (attempt %d), retrying in %.1fs: %s", what, attempt + 1, delay, error_text(exc))
            await asyncio.sleep(delay)
    raise last  # type: ignore[misc]


async def _both[A, B](first: Awaitable[A], second: Awaitable[B]) -> tuple[A, B]:
    """Await two independent calls together. Both run to the end, then the first
    failure is raised as it is, as two sequential awaits would raise it."""
    results = await asyncio.gather(first, second, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return results[0], results[1]  # type: ignore[return-value]


def _chunks(items: list, size: int = _WRITE_CHUNK) -> Iterator[list]:
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _keep_producer_stamp(docs: list[dict[str, Any]], produced: str | None) -> None:
    """A parser older than this side's version table (a pod not yet upgraded) made these blocks: they keep its
    stamp, so the backfill still finds them stale. A malformed stamp is read as no stamp."""
    try:
        older = parse_version(produced) if produced else None
    except ValueError:
        return
    for doc in docs if older else ():
        if older < parse_version(doc["parserVersion"]):
            doc["parserVersion"] = produced


async def write_code_file_blocks_to_graph(
    *,
    graph_provider: IGraphDBProvider,
    context: BlockProjectionContext,
    block_containers: BlocksContainer,
    logger: logging.Logger | None = None,
) -> dict[str, int]:
    """Replace this record's blocks and their structural edges.

    Returns counters: blocks_written, edges_written, blocks_removed.
    """
    log = logger or globals()["logger"]
    if not block_containers or (not block_containers.blocks and not block_containers.block_groups):
        return {"blocks_written": 0, "edges_written": 0, "blocks_removed": 0}

    docs: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    record_key = f"{CollectionNames.RECORDS.value}/{context.record_id}"

    group_ids: dict[int, str] = {}
    for group in block_containers.block_groups:
        meta = group.code_metadata
        if meta is None or not meta.qualified_name:
            continue
        gid = block_key_for(context.record_id, meta.qualified_name)
        group_ids[group.index] = gid
        doc = serialize_block_for_graph(
            group, context, block_id=gid, is_block_group=True, parent_block_id=None
        )
        _assert_projection_size(doc, log)
        docs.append(doc)
        edges.append(_structural_edge(record_key, gid, RecordRelations.CONTAINS.value, context))

    # Ids before edges: a nested block names its parent block by index, and the
    # parent is not guaranteed to have been serialized yet.
    block_ids: dict[int, str] = {}
    for block in block_containers.blocks:
        meta = block.code_metadata
        qualified_name = meta.qualified_name if meta else None
        if not qualified_name:
            # The file-summary block has no symbol of its own; give it a fixed
            # identity so it still lands and can carry the file's name list.
            qualified_name = FILE_SUMMARY_QUALIFIED_NAME
        block_ids[block.index] = block_key_for(context.record_id, qualified_name)

    for block in block_containers.blocks:
        meta = block.code_metadata
        bid = block_ids[block.index]
        # A definition nested in another definition hangs off that block; a member
        # of a top-level type hangs off its group. The parser sets one or the
        # other, never both.
        parent_bid = (
            block_ids.get(block.parent_block_index)
            if block.parent_block_index is not None else None
        )
        parent_gid = group_ids.get(block.parent_index) if block.parent_index is not None else None
        parent_id = parent_bid or parent_gid
        doc = serialize_block_for_graph(
            block, context, block_id=bid, is_block_group=False, parent_block_id=parent_id
        )
        _assert_projection_size(doc, log)
        docs.append(doc)

        parent_key = (
            f"{CollectionNames.BLOCKS.value}/{parent_id}" if parent_id else record_key
        )
        relation = _local_relation_for(
            meta.kind if meta else None, has_parent=parent_id is not None,
            nested=parent_bid is not None,
        )
        edges.append(_structural_edge(parent_key, bid, relation, context))

    _keep_producer_stamp(docs, block_containers.code_facts_version)
    _bind_heritage(docs, (f for item in (*block_containers.block_groups, *block_containers.blocks) if item.code_metadata
                          for f in item.code_metadata.pending_edges or ()))
    fresh_ids = {doc["id"] for doc in docs}

    # The two reads are independent: one round trip of latency, not two.
    existing, code_file = await _both(
        _with_retry(
            lambda: graph_provider.get_nodes_by_filters(
                collection=CollectionNames.BLOCKS.value,
                filters={"recordId": context.record_id},
                return_fields=["_key", "name", "kind", "pendingEdges", "macroTable", "modifiers", "contentHash"],
            ),
            what="load existing blocks", log=log,
        ),
        _with_retry(
            lambda: graph_provider.get_document(
                context.record_id, CollectionNames.CODE_FILES.value, raise_on_error=True
            ),
            what="load codeFiles node", log=log,
        ),
    )
    existing = existing or []
    existing_ids = {row.get("_key") or row.get("id") for row in existing}
    stale_ids = [bid for bid in existing_ids - fresh_ids if bid]
    # By identity (qualified name, and kind), not bare name: a definition that
    # moved between classes, or became a class, can rebind callers elsewhere.
    before = {(row.get("_key") or row.get("id"), row.get("kind")): row.get("name") for row in existing}
    after = {(doc["id"], doc.get("kind")): doc.get("name") for doc in docs}
    changed = {
        name for key, name in (*before.items(), *after.items())
        if name and key[1] != "file_summary" and (key not in before or key not in after)
    } | changed_macros(existing, docs) | _changed_linkage(existing, docs) | _changed_member_types(existing, docs) \
        | changed_includes(context.file_path, existing, docs) | changed_folder_scope(context.file_path, existing, docs) \
        | changed_heritage(existing, docs)

    # referencedNames is written to the codeFiles node, not a block. The edge
    # builder queries it alongside filePath, avoiding a block-scan join.
    referenced = _referenced_names(block_containers, (code_file or {}).get("filePath"))
    code_file_update: Callable[[], Awaitable[Any]] | None = None
    if referenced is not None or changed:
        if code_file:
            updates: dict[str, Any] = {}
            if referenced is not None:
                updates["referencedNames"] = referenced
            if changed:
                updates.update(_merge_changed_names(code_file, changed))
            # Written alongside the first block chunk below: neither reads the other.
            def code_file_update() -> Awaitable[Any]:
                return _with_retry(
                    lambda: graph_provider.update_node(
                        context.record_id, CollectionNames.CODE_FILES.value, updates,
                    ),
                    what="update codeFiles names", log=log,
                )
        elif docs and referenced is not None:
            # No codeFiles node (an uploaded .py): updating one would 404 and
            # fail the record. The symbol index falls back to the names on the
            # file's blocks, so they go on the first one.
            docs[0]["referencedNames"] = referenced

    # Edges first, then nodes. Deleting nodes alone leaves orphaned CONTAINS
    # edges behind on every rename, which accumulate silently.
    if stale_ids:
        await _with_retry(
            lambda: _delete_edges_for_blocks(graph_provider, stale_ids),
            what="delete stale block edges", log=log,
        )
        await _with_retry(
            lambda: graph_provider.delete_nodes(stale_ids, CollectionNames.BLOCKS.value),
            what="delete stale blocks", log=log,
        )

    for chunk in _chunks(docs):
        upsert = _with_retry(
            lambda c=chunk: graph_provider.batch_upsert_nodes(c, CollectionNames.BLOCKS.value),
            what="upsert blocks", log=log,
        )
        if code_file_update is not None:
            await _both(upsert, code_file_update())
            code_file_update = None
        else:
            await upsert
    if code_file_update is not None:
        await code_file_update()
    for chunk in _chunks(edges):
        await _with_retry(
            lambda c=chunk: graph_provider.batch_upsert_node_relations(c),
            what="upsert structural edges", log=log,
        )

    return {
        "blocks_written": len(docs),
        "edges_written": len(edges),
        "blocks_removed": len(stale_ids),
    }


async def drop_code_file_blocks(
    graph_provider: IGraphDBProvider, record_id: str, log: logging.Logger | None = None,
) -> None:
    """Delete a code file's blocks, remembering the names they defined.

    For a file emptied, made unparseable or skipped: it still exists, so it is
    in the next build's touched set, and its lost names send that build to the
    files that called into it.
    """
    log = log or logger
    existing = await _with_retry(
        lambda: graph_provider.get_nodes_by_filters(
            collection=CollectionNames.BLOCKS.value,
            filters={"recordId": record_id},
            return_fields=["name", "kind", "pendingEdges", "macroTable"],
        ),
        what="load existing blocks", log=log,
    ) or []
    removed = {
        row.get("name") for row in existing
        if row.get("name") and row.get("kind") != "file_summary"
    } | changed_macros(existing, ()) | changed_heritage(existing, ())
    if removed or any(row.get("pendingEdges") for row in existing):
        code_file = await _with_retry(
            lambda: graph_provider.get_document(
                record_id, CollectionNames.CODE_FILES.value, raise_on_error=True
            ),
            what="load codeFiles node", log=log,
        )
        removed |= changed_includes((code_file or {}).get("filePath"), existing, ()) \
            | changed_folder_scope((code_file or {}).get("filePath"), existing, ())
        if code_file and removed:
            await _with_retry(
                lambda: graph_provider.update_node(
                    record_id, CollectionNames.CODE_FILES.value,
                    _merge_changed_names(code_file, removed),
                ),
                what="update codeFiles changedNames", log=log,
            )
    await graph_provider.delete_blocks_for_records([record_id])


def _local_relation_for(kind: str | None, *, has_parent: bool, nested: bool = False) -> str:
    """Structural relation pointing from a block's parent to the block.

    ``nested`` means the parent is a block rather than a group -- a definition
    inside another definition, which the enclosing one defines.
    """
    if not has_parent:
        return RecordRelations.CONTAINS.value
    if kind in ("method", "constructor"):
        return RecordRelations.METHOD.value
    if kind == "field" or nested:
        return RecordRelations.DEFINES.value
    return RecordRelations.CONTAINS.value


def _structural_edge(from_key: str, to_block_id: str, relation: str,
                     ctx: BlockProjectionContext) -> dict[str, Any]:
    to_key = f"{CollectionNames.BLOCKS.value}/{to_block_id}"
    return {
        "_from": from_key,
        "_to": to_key,
        "relationshipType": relation,
        # Provenance-scoped so cleanup can never cross producers.
        "constraintName": f"{_STRUCTURE_CONSTRAINT_PREFIX}:{relation.lower()}:{from_key}:{to_key}",
        "orgId": ctx.org_id,
        "recordGroupId": ctx.record_group_id,
        "createdAtTimestamp": _now_ms(),
        "updatedAtTimestamp": _now_ms(),
    }


async def _delete_edges_for_blocks(
    graph_provider: IGraphDBProvider, block_ids: list[str]
) -> None:
    for chunk in _chunks(block_ids, 5000):
        await graph_provider.delete_edges_touching_nodes(
            node_keys=chunk,
            node_collection=CollectionNames.BLOCKS.value,
            edge_collection=CollectionNames.RECORD_LINKS.value,
        )

