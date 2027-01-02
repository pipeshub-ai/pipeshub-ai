"""find_symbol_path: how one symbol reaches another, hop by hop."""
from __future__ import annotations

import asyncio
import logging
from collections import deque
from typing import TYPE_CHECKING, Any

from app.agents.agent_loop.public_error import public_error
from app.config.constants.arangodb import RecordRelations
from app.modules.code_graph.guards import TYPE_KINDS, lang_family

from .neighbours import _override_closure
from .ops import (
    _BLOCKS,
    CODE_RELATIONS,
    STRUCTURAL_RELATIONS,
    TEST_ROLE,
    RecordAccess,
    SymbolRef,
    _readable_blocks,
    _readable_neighbour_rows,
    coverage_for,
    get_record_roles,
    resolve_symbol,
)
from .results import touched

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

__all__ = ["DEFAULT_MAX_DEPTH", "MAX_PATH_DEPTH", "find_symbol_path_impl"]

# One graph query per hop, so the model cannot buy an unbounded scan by
# asking for a deep path.
MAX_PATH_DEPTH = 8
# The search stops at the first path, so only a missing one pays for every hop; a
# shallower default made a 7-hop call chain read as "no path".
DEFAULT_MAX_DEPTH = MAX_PATH_DEPTH
# Ceiling on nodes expanded per side, so one hub symbol cannot walk the repo.
_MAX_VISITED = 4000
_FRONTIER_LIMIT = 2000
_FRONTIER_SCAN_LIMIT = 4 * _FRONTIER_LIMIT
# What `Foo()` runs: a Python, then a JS/TS constructor.
_CONSTRUCTORS = frozenset({"__init__", "constructor"})
_CONSTRUCTOR_BY_FAMILY = {"py": "__init__", "js": "constructor"}

# ---------------------------------------------------------------------------
# Tool 3 — how two symbols are connected
# ---------------------------------------------------------------------------

async def find_symbol_path_impl(
    *,
    graph_provider: IGraphDBProvider,
    connector_id: str,
    org_id: str,
    user_id: str,
    file_path_a: str,
    qualified_name_a: str,
    file_path_b: str,
    qualified_name_b: str,
    max_depth: int = DEFAULT_MAX_DEPTH,
    edge_types: list[str] | None = None,
    include_tests: bool = False,
    undirected: bool = False,
    repo: str | None = None,
) -> dict[str, Any]:
    """How a reaches b: calls, imports and heritage followed the way they point.

    Containment is walked both ways, so two methods of one class still connect
    through it. When a does not reach b, b reaching a is tried and reported as
    such. ``undirected`` ignores edge direction entirely; it answers "are these
    related at all", and a shared caller is enough to connect two symbols.
    """
    unknown = [e for e in (edge_types or []) if e not in CODE_RELATIONS]
    if unknown:
        return public_error(
            f"unknown edge_types {unknown}. Valid: {', '.join(CODE_RELATIONS)}"
        )

    max_depth = max(1, min(int(max_depth or DEFAULT_MAX_DEPTH), MAX_PATH_DEPTH))

    access = RecordAccess(graph_provider, org_id, user_id)
    start, end = await asyncio.gather(
        resolve_symbol(graph_provider, org_id, file_path_a, qualified_name_a, connector_id,
                       repo=repo, access=access),
        resolve_symbol(graph_provider, org_id, file_path_b, qualified_name_b, connector_id,
                       repo=repo, access=access),
    )
    # A missing endpoint and a denied one share the denial's payload.
    if start is None or end is None:
        return {"found": False, "hops": []}

    readable = await access.readable([start.get("recordId"), end.get("recordId")])
    if start.get("recordId") not in readable or end.get("recordId") not in readable:
        return {"found": False, "hops": []}

    if not include_tests:
        check_ids = {r for r in (start.get("recordId"), end.get("recordId")) if r}
        roles = await get_record_roles(graph_provider, org_id, check_ids)
        for sym in (start, end):
            if roles.get(sym.get("recordId")) == TEST_ROLE:
                return {
                    "found": False, "hops": [],
                    "note": "Endpoint is in a test file; set include_tests=true to include test files",
                }

    start_key = start.get("_key") or start.get("id")
    end_key = end.get("_key") or end.get("id")
    if start_key == end_key:
        return {"found": True, "hops": []}

    target_key, constructor_hop = (end_key, None) if undirected else await constructor_target(
        graph_provider, org_id, access, end)

    def implementations(keys: list[str]) -> Awaitable[tuple[dict[str, str], bool]]:
        # A call to a Java `native` / `.pyi` declaration runs its C/C++ implementation (inbound BINDS), as a call to
        # a base method runs an override.
        return _override_closure(graph_provider, org_id, access, keys, "inbound",
                                 relations=(RecordRelations.OVERRIDES.value, RecordRelations.BINDS.value))

    if start_key == target_key:
        edges, capped, calls_capped = [], False, False
    else:
        edges, capped, calls_capped = None, False, False
        # Plainest chain first: a chain of direct calls is what a reader can check line by line;
        # a hop through an implementation or an override reads as "not a call" and gets rejected.
        if edge_types or undirected:
            passes = [(edge_types, None if undirected else implementations, False)]
        else:
            # Calls, plus the step from a class a call constructs into its constructor. No other
            # containment: it would join a method to its siblings through their class.
            calls_only = [RecordRelations.CALLS.value, RecordRelations.METHOD.value, RecordRelations.DEFINES.value]
            passes = [(calls_only, None, True), (calls_only, implementations, True), (None, implementations, False)]
        for relations, impls, calls_mode in passes:
            edges, pass_capped = await _bfs_edges(
                graph_provider, start_key, target_key, max_depth=max_depth, relations=relations,
                undirected=undirected, org_id=org_id, access=access, implementations=impls,
                calls_mode=calls_mode,
            )
            # A later pass that finds a path does not undo an earlier pass's cap: what it dropped may hold a call chain.
            capped = capped or pass_capped
            calls_capped = calls_capped or (calls_mode and pass_capped)
            if edges is not None:
                break
    if edges is not None and constructor_hop:
        edges = [*edges, constructor_hop]
    reversed_path = False
    if edges is None and not undirected:
        edges, back_capped = await _bfs_edges(
            graph_provider, end_key, start_key, max_depth=max_depth, relations=edge_types,
            org_id=org_id, access=access, implementations=implementations,
        )
        capped = capped or back_capped
        reversed_path = edges is not None
    if edges is None:
        missed: dict[str, Any] = touched({"found": False, "hops": [], "searched_hops": max_depth},
                                         [start, end])
        if gap := coverage_for([start, end]):
            missed["coverage"] = gap
        if capped:
            missed["capped"] = True
            missed["note"] = (
                "The search hit its traversal cap before exhausting the graph, so "
                "no path here does not prove there is none. Narrow with "
                "`edge_types`, or start from symbols closer together."
            )
        elif not undirected and (not edge_types or RecordRelations.CALLS.value in edge_types):
            missed["note"] = await _unproven_note(graph_provider, target_key, org_id, access)
        return missed

    keys = {start_key, end_key}
    for edge in edges:
        keys.update(k for k in (edge["from"], edge["to"], edge.get("of")) if k)
    blocks = await _readable_blocks(graph_provider, org_id, access, sorted(keys),
                                     connector_id=connector_id)

    hops: list[dict[str, Any]] = []
    for edge in edges:
        src = blocks.get(edge["from"])
        dst = blocks.get(edge["to"])
        of = blocks.get(edge["of"]) if edge.get("of") else None
        if src is None or dst is None or (edge.get("of") and of is None):
            # A hop through something the caller cannot read is not a path they
            # are allowed to see.
            return {"found": False, "hops": []}
        # Only a class's constructor runs when the class is called (or is the start); a nested `__init__` does not.
        constructs = (edge["relation"] in STRUCTURAL_RELATIONS and edge["direction"] == "outbound"
                      and src.get("kind") in TYPE_KINDS and _is_constructor(dst.get("name"), dst.get("language"))
                      and (not hops or (hops[-1]["relation"] == RecordRelations.CALLS.value
                                        and hops[-1]["direction"] == "outbound")))
        hops.append({
            "from": SymbolRef.from_block(src),
            "to": SymbolRef.from_block(dst),
            "relation": edge["relation"],
            "direction": edge["direction"],
            **({"via": "implementation"} if of is not None else {}),
            **({"constructs": True} if constructs else {}),
            "explain": (f"constructing {src.get('qualifiedName')} runs {dst.get('qualifiedName')}" if constructs
                        else _explain_hop(src, dst, edge, of)),
        })

    found: dict[str, Any] = touched(
        {"found": True, "connector_id": connector_id, "hops": hops}, [start, end],
    )
    def direct(h: dict[str, Any]) -> bool:
        return not h.get("via") and (h["relation"] == RecordRelations.CALLS.value or h.get("constructs"))

    # An undirected search runs only the every-relation pass, so it proves nothing about call chains.
    if not edge_types and not undirected and not all(direct(h) for h in hops):
        found["note"] = (
            ("The call-only search hit its traversal cap, so a chain of direct calls may still exist; "
             if calls_capped else f"No chain of direct calls within {max_depth} hops joins them; ")
            + "this one also takes hops with `via` or a relation other than CALLS, which are not calls "
            "written in the code. For a call chain, read those hops' code: the call that really runs there "
            "may lead on.")
    if reversed_path:
        found["reversed"] = True
        found["note"] = (
            f"{qualified_name_a} does not reach {qualified_name_b}; the path runs "
            "the other way, from the second symbol to the first."
        )
    if capped:
        found["capped"] = True
    return found


# Enough inbound calls to find one the caller can read without loading a hub's every caller.
_CALLER_PROBE = 50
_CALLER_SCAN_LIMIT = 20 * _CALLER_PROBE


async def _unproven_note(
    graph_provider: IGraphDBProvider, target_key: str, org_id: str, access: RecordAccess,
) -> str:
    """Why an uncapped miss is still not proof: CALLS holds only calls whose receiver type is
    known, so an untyped call, a getattr or a callback can join two symbols the graph does not.

    Only readable callers count: "something calls it" from a hidden file would reveal that file.
    """
    async def probe(relation: str, direction: str = "inbound") -> str:
        """"linked" (a readable edge), "unknown" (the scan limit hit before one was read) or "none"."""
        rows, _, spent = await _readable_neighbour_rows(
            graph_provider, org_id, access, [target_key], [relation], direction,
            page=_CALLER_PROBE, budget=_CALLER_SCAN_LIMIT, want=1,
            accept=lambda r: r.get("collection") == _BLOCKS and bool(r.get("key")),
        )
        return "linked" if rows else "unknown" if spent else "none"

    if await probe(RecordRelations.CALLS.value) != "none":  # a spent scan cannot say nothing calls it
        reason = ("No chain of linked calls joins them, but calls the graph could not link (on values "
                  "of unknown type, through getattr or callbacks) can. ")
    elif (handover := await probe(RecordRelations.INDIRECT_CALL.value)) == "linked":
        # A handover is a possible call, not a definite one: say which the graph holds.
        reason = ("Nothing in the graph calls the second symbol directly, but it is handed over as a "
                  "value (INDIRECT_CALL: a callback or table entry), so it may run wherever that value "
                  "goes; calls the graph could not link (on values of unknown type, through getattr) "
                  "can join them too. ")
    elif handover == "unknown":
        reason = ("Nothing in the graph calls the second symbol directly, and the scan limit was reached "
                  "before it could tell whether anything hands it over as a value; calls the graph could "
                  "not link (on values of unknown type, through getattr or callbacks) can join them. ")
    elif await probe(RecordRelations.BINDS.value, "outbound") != "none":
        # A JNI / pybind11 implementation: calls reach it through the declaration it implements.
        reason = ("Nothing in the graph calls the second symbol directly, but it implements a declaration in "
                  "another language (BINDS, an inferred binding), and calls to that declaration reach it; no "
                  "linked chain joins the first symbol to that declaration, though calls the graph could not link "
                  "(on values of unknown type, through getattr or callbacks) can. ")
    else:
        reason = ("Nothing in the graph calls the second symbol, so every call to it is one the graph "
                  "could not link (through getattr, a callback, or a value of unknown type), and this "
                  "search cannot tell whether the first reaches it. ")
    return (reason + "Before answering that it is not reached, read the calls the first symbol "
            "makes and follow them; a call counts even when it sits in a branch only some "
            "arguments take.")


async def constructor_target(
    graph_provider: IGraphDBProvider, org_id: str, access: RecordAccess, end: dict[str, Any],
) -> tuple[str, dict[str, str] | None]:
    """Where a directed search to ``end`` should aim, and the hop to add after it.

    `Foo()` is an edge to the class, and a path does not step from a class it reached into its members: a path to a
    constructor is a path to its class, then the one step down into it. Anything else is aimed at as it is.
    """
    end_key = end.get("_key") or end.get("id")
    if not _is_constructor(end.get("name"), end.get("language")) or not end.get("parentBlockId"):
        return end_key, None
    # Only the one row asked about is kept, so other members of a big class cannot crowd it out.
    rows, _, _ = await _readable_neighbour_rows(
        graph_provider, org_id, access, [end["parentBlockId"]], list(STRUCTURAL_RELATIONS), "outbound",
        page=_FRONTIER_LIMIT, budget=_FRONTIER_SCAN_LIMIT, want=1, accept=lambda r: r.get("key") == end_key,
    )
    relation = next((r.get("relationshipType") for r in rows), None)
    if not relation:
        return end_key, None
    return end["parentBlockId"], {"from": end["parentBlockId"], "to": end_key, "relation": relation,
                                  "direction": "outbound"}


async def _bfs_edges(
    graph_provider: IGraphDBProvider,
    start_key: str,
    end_key: str,
    *,
    max_depth: int,
    relations: list[str] | None = None,
    undirected: bool = False,
    org_id: str = "",
    access: RecordAccess | None = None,
    implementations: Callable[[list[str]], Awaitable[tuple[dict[str, str], bool]]] | None = None,
    calls_mode: bool = False,
) -> tuple[list[dict[str, str]] | None, bool]:
    """Breadth-first search from ``start_key`` towards ``end_key``.

    Defaults to all of `CODE_RELATIONS`, structural edges included. Two methods
    of the same class are connected only through their container, so
    narrowing this to the cross-file edges finds no path between them.

    A directed path has one shape: out to the symbol's containers (and down into
    one of their members), then along cross-file edges the way they point.
    Walking containment freely connected a method to whatever its sibling
    methods call; stepping down after a call made a call into a class (its
    constructor) a call of every method it has; and walking calls both ways
    connected two helpers through any caller they share. ``undirected`` drops
    the shape and the direction entirely.

    Done in Python rather than with a native shortest-path call so it behaves
    identically on Arango and Neo4j, and so each hop keeps the relation type and
    direction a native call would not return.

    ``access`` keeps the search to blocks the caller may read, so a path
    through a hidden file neither shows nor hides a readable one (S-7).

    ``implementations`` (directed walks): a call to a base or interface method
    also steps to every readable method overriding it, since the call runs one
    of those (the hop is the call, ``of`` the method it names). Unranked and
    uncapped: unlike get_neighbour's list, a search needs them all, and
    ``_MAX_VISITED`` bounds it.

    Returns ``(edges, capped)``. ``capped`` is set whenever a frontier or row
    cap bit, so the caller can say that an absent path is unproven.
    """
    all_relations = list(relations) if relations else list(CODE_RELATIONS)
    start = (start_key, _CLIMBING)
    parents: dict[tuple[str, int], tuple[tuple[str, int], str, str, str | None]] = {}
    visited = {start}
    frontier = [start]
    capped = False
    # Callee -> the implementations walked from it ([] when none): each callee is looked up once.
    impls_of: dict[str, list[str]] = {}
    # Block key -> (name, kind), looked up once per search (calls_mode).
    block_info: dict[str, tuple[str, str, str]] = {}

    for _ in range(max_depth):
        if not frontier:
            break
        if len(frontier) > _FRONTIER_LIMIT:
            capped = True
        frontier = frontier[:_FRONTIER_LIMIT]
        phases_by_key: dict[str, list[int]] = {}
        for key, phase in frontier:
            phases_by_key.setdefault(key, []).append(phase)
        def steppable(row: dict[str, Any], phases_by_key: dict[str, list[int]] = phases_by_key) -> bool:
            if not (row.get("collection") == _BLOCKS and row.get("key") and row.get("anchorKey")):
                return False
            steps = [step for phase in phases_by_key.get(row["anchorKey"], ())
                     if (step := _next_phase(phase, row, undirected=undirected, calls_mode=calls_mode)) is not None]
            if any((row["key"], step) not in visited for step in steps):
                return True
            # A callee already reached another way (say through OVERRIDES) still leads on to its implementations,
            # until they have been looked up once.
            return bool(steps) and _dispatches(row, implementations) and row["key"] not in impls_of

        # The shape rules and the access check run per page inside the fetch, so
        # neither a hub's unreadable callers nor its dropped ones fill the cap.
        crossing = [r for r in all_relations if r not in STRUCTURAL_RELATIONS] if calls_mode else all_relations
        rows, hit_cap = await _neighbour_rows(graph_provider, phases_by_key, crossing,
                                              undirected=undirected, accept=steppable,
                                              org_id=org_id, access=access, climb=not calls_mode)
        capped = capped or hit_cap
        if calls_mode:
            # A step into a class's members is only the constructor that `new C()` / `C()` runs, so only the
            # classes on the frontier are opened: a method's members never fill the frontier cap.
            unseen = [k for k in phases_by_key if k not in block_info]
            block_info.update(await _block_info(graph_provider, unseen))
            classes = {k: v for k, v in phases_by_key.items() if block_info.get(k, ("", "", ""))[1] in TYPE_KINDS}
            if classes:
                inner, inner_cap = await _neighbour_rows(
                    graph_provider, classes, [r for r in all_relations if r in STRUCTURAL_RELATIONS],
                    undirected=False, accept=steppable, org_id=org_id, access=access, climb=False)
                capped = capped or inner_cap
                members = [r["key"] for r in inner if r["key"] not in block_info]
                block_info.update(await _block_info(graph_provider, members))
                rows = [*rows, *(r for r in inner if _is_constructor(*block_info.get(r["key"], ("", "", ""))[::2]))]
        if implementations is not None:
            callees = [row for row in rows if _dispatches(row, implementations)]
            new = list(dict.fromkeys(row["key"] for row in callees if row["key"] not in impls_of))
            if new:
                found, spent = await implementations(new)
                capped = capped or spent
                impls_of.update({key: [] for key in new})
                for impl, callee in found.items():
                    impls_of[callee].append(impl)
            # After the real edges, so a direct call to an implementation is the hop that names it.
            rows = [*rows, *({**row, "key": impl, "_impl_of": row["key"]}
                             for row in callees for impl in impls_of[row["key"]])]

        next_frontier: list[tuple[str, int]] = []
        for row in rows:
            if row.get("collection") != _BLOCKS:
                continue
            key = row.get("key")
            anchor = row.get("anchorKey")
            if not key or not anchor:
                continue
            for phase in phases_by_key.get(anchor, ()):
                step = _next_phase(phase, row, undirected=undirected, calls_mode=calls_mode)
                if step is None:
                    continue
                state = (key, step)
                if state in visited:
                    continue
                visited.add(state)
                parents[state] = ((anchor, phase), row.get("relationshipType"),
                                  row.get("direction"), row.get("_impl_of"))
                if key == end_key:
                    return _unwind(parents, start, state), capped
                next_frontier.append(state)
                if len(visited) > _MAX_VISITED:
                    logger.info("Path search hit the visited-node ceiling")
                    return None, True
        frontier = next_frontier

    return None, capped


def _dispatches(row: dict[str, Any], implementations: object) -> bool:
    """A call whose callee's implementations a directed walk also steps to."""
    return (implementations is not None and row.get("direction") == "outbound"
            and row.get("relationshipType") == RecordRelations.CALLS.value)


async def _neighbour_rows(
    graph_provider: IGraphDBProvider,
    phases_by_key: dict[str, list[int]],
    relations: list[str],
    *,
    undirected: bool,
    accept: Callable[[dict[str, Any]], bool],
    org_id: str,
    access: RecordAccess | None,
    climb: bool = True,
) -> tuple[list[dict[str, Any]], bool]:
    """The frontier's neighbours a walk in this shape can step to, and whether a cap bit.

    A directed walk only ever takes outbound edges, plus inbound structural ones
    while climbing out of the start symbol's containers (`_next_phase`), so it
    asks for just those instead of every edge both ways.
    """
    # A provider failure propagates: `_run` turns it into an error, whereas
    # `found: False` here would be read as "no path exists".
    async def fetch(keys: list[str], rels: list[str], direction: str) -> tuple[list[dict[str, Any]], bool]:
        rows, over, spent = await _readable_neighbour_rows(
            graph_provider, org_id, access, keys, rels, direction, page=_FRONTIER_LIMIT + 1,
            budget=_FRONTIER_SCAN_LIMIT, want=_FRONTIER_LIMIT, accept=accept,
        )
        return rows, over or spent

    if undirected:
        batches = [await fetch(list(phases_by_key), relations, "any")]
    else:
        batches = [await fetch(list(phases_by_key), relations, "outbound")]
        climbing = [key for key, phases in phases_by_key.items() if _CLIMBING in phases] if climb else []
        structural = [rel for rel in relations if rel in STRUCTURAL_RELATIONS]
        if climbing and structural:
            batches.append(await fetch(climbing, structural, "inbound"))
    return [row for rows, _ in batches for row in rows], any(hit for _, hit in batches)


# Where a directed path is in its shape: climbing out of the start symbol's
# containers, crossing along outbound edges, or descending into a container.
_CLIMBING, _CROSSING, _DESCENDING = 0, 1, 2


def _is_constructor(name: str | None, language: str | None) -> bool:
    """Whether a method of this name is what constructing its class runs, in its language."""
    want = _CONSTRUCTOR_BY_FAMILY.get(lang_family(language) or "")
    return name == want if want else name in _CONSTRUCTORS


async def _block_info(graph_provider: IGraphDBProvider, keys: list[str]) -> dict[str, tuple[str, str, str]]:
    """(name, kind, language) of each block; unknown keys get empty strings, so they are not asked again."""
    if not keys:
        return {}
    rows = await graph_provider.get_nodes_by_field_in(
        collection=_BLOCKS, field_name="_key", field_values=keys, raise_on_error=True)
    found = {(r.get("_key") or r.get("id")): (r.get("name") or "", r.get("kind") or "", r.get("language") or "")
             for r in rows or []}
    return {k: found.get(k, ("", "", "")) for k in keys}


def _next_phase(phase: int, row: dict[str, Any], *, undirected: bool, calls_mode: bool = False) -> int | None:
    if undirected:
        return _CLIMBING
    structural = row.get("relationshipType") in STRUCTURAL_RELATIONS
    outbound = row.get("direction") == "outbound"
    if calls_mode:
        # Calls only, and from a class a call reached into its constructor (filtered by name by the caller).
        # A start class's own constructor step is a call chain too: `constructs` marks it (find_symbol_path_impl).
        if structural:
            return _CROSSING if outbound and phase != _DESCENDING else None
        return _CROSSING if outbound else None
    if structural and not outbound:
        return _CLIMBING if phase == _CLIMBING else None
    if structural:
        # A call into a class is its constructor, not a call of each of its methods,
        # so only a path still climbing out of the start may step down; once down,
        # it may go on through nested definitions.
        if phase == _DESCENDING:
            return _DESCENDING if row.get("relationshipType") == RecordRelations.DEFINES.value else None
        return _DESCENDING if phase == _CLIMBING else None
    if outbound and phase != _DESCENDING:
        return _CROSSING
    return None


_HOP_VERBS = {
    RecordRelations.CALLS.value: "calls",
    RecordRelations.INDIRECT_CALL.value: "may call (as a value)",
    RecordRelations.IMPORTS.value: "imports",
    RecordRelations.IMPORTS_FROM.value: "imports from",
    RecordRelations.RE_EXPORTS.value: "re-exports",
    RecordRelations.EXPORTS.value: "exports",
    RecordRelations.INHERITS.value: "inherits from",
    RecordRelations.IMPLEMENTS.value: "implements",
    RecordRelations.OVERRIDES.value: "overrides",
    RecordRelations.BINDS.value: "implements, across languages (inferred binding),",
    RecordRelations.CONTAINS.value: "contains",
    RecordRelations.METHOD.value: "has method",
    RecordRelations.DEFINES.value: "defines",
}


def _explain_hop(src: dict[str, Any], dst: dict[str, Any], edge: dict[str, str],
                 of: dict[str, Any] | None = None) -> str:
    """One sentence per hop, in the direction the edge points; *of*: the base method an implementation hop's
    call names."""
    head, tail = (src, dst) if edge.get("direction") != "inbound" else (dst, src)
    verb = _HOP_VERBS.get(edge.get("relation") or "", (edge.get("relation") or "").lower())
    if edge.get("relation") == RecordRelations.CALLS.value \
            and lang_family(head.get("language")) != lang_family((of or tail).get("language")):
        # The builder never links a call across languages by name: only a binding (pybind11) does, by convention.
        verb = "calls, across languages (inferred binding),"
    if of is not None:
        across = " across languages (inferred binding)" \
            if lang_family(of.get("language")) != lang_family(tail.get("language")) else ""
        return (f"{head.get('qualifiedName')} {verb} {of.get('qualifiedName')}, "
                f"implemented{across} by {tail.get('qualifiedName')}")
    return f"{head.get('qualifiedName')} {verb} {tail.get('qualifiedName')}"


def _unwind(
    parents: dict[tuple[str, int], tuple[tuple[str, int], str, str, str | None]],
    start: tuple[str, int],
    end: tuple[str, int],
) -> list[dict[str, str]]:
    chain: deque[dict[str, str]] = deque()
    cursor = end
    while cursor != start:
        previous, relation, direction, impl_of = parents[cursor]
        chain.appendleft({
            "from": previous[0],
            "to": cursor[0],
            "relation": relation,
            "direction": direction,
            **({"of": impl_of} if impl_of else {}),
        })
        cursor = previous
    return list(chain)
