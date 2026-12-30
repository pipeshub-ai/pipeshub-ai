"""Permission-aware hierarchy Location for retrieved records.

Retrieval-only (navigate's path is the breadcrumb trail the knowledge hub listing returns).

Flow:
1. Batched parent-adjacency reads (structure + names, every parent), each going on
   where the last stopped, so hidden folders never cut a trail short
2. One batched KH permission_role check on every non-app node of it
3. Breadcrumb-priority walk in Python over that world, which names only
   apps and nodes the user may read

The trail is the one the record has in the world where no node the user
cannot read ever existed: a hidden node's children hang from its parents. So a
hidden parent neither shortens nor changes the trail: it is the same with or
without the hidden folder. App segments are ACL-proven by the search.

Soft-fail is App-only (ACL-proven connector) or empty — never unfiltered
RG/parent ids from the record document. A displayed trail does not
soft-fail: ``failed_out`` names the records whose trail could not be read,
and a caller that shows the trail shows none for them.

A connected app's limit trims the trail further: only the part inside the
limit renders, so a file the limit names does not name the folder above it.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from app.services.graph_db.common.utils import CONTAINMENT_MAX_DEPTH
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    from app.modules.retrieval.selection_scope import SelectionScope
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

_MAX_DEPTH = 20
#: Hierarchy hops a trail's read climbs at most, hidden folders included: a guard against cycles and abuse, not a
#: product limit. A record whose chain is longer gets no trail (the same answer whatever the chain holds).
_MAX_HOPS = CONTAINMENT_MAX_DEPTH

# The record-group ids a record's rendered trail shows, on its record entry next to ``location``.
LOCATION_GROUP_IDS_KEY = "locationGroupIds"

_TYPE_LABELS: dict[str, str] = {
    "app": "App ID",
    "recordGroup": "Record Group ID",
    "record": "Record ID",
}

# Set on a trail's segments that are placeholders. A person's view of the trail ignores it.
_PLACEHOLDER = "placeholder"

# Adjacency shape (built by both graph providers):
#   {"nodes": {id: {"id", "type", "name"}},
#    "parents": {child_id: [{"parent_id", "parent_type", "via"}, ...]}}


def pick_parent(edges: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """Breadcrumb priority: nodeRelations record → belongsTo RG → belongsTo app. Within a tier the lowest parent id
    wins: stores return edges in no set order, and a record with two parents must show one trail every time."""
    for via, ptype in (
        ("nodeRelations", "record"),
        ("belongsTo", "recordGroup"),
        ("belongsTo", "app"),
    ):
        tier = [e for e in edges if e.get("via") == via and e.get("parent_type") == ptype]
        if tier:
            return min(tier, key=lambda e: str(e.get("parent_id") or ""))
    return None


#: How a node of each kind is reached from its child, for a parent that stands in for a hidden one.
_VIA_OF = {"record": "nodeRelations", "recordGroup": "belongsTo", "app": "belongsTo"}


def walk_ancestors(
    seed_id: str,
    adjacency: Mapping[str, Any],
    *,
    max_depth: int = _MAX_DEPTH,
    readable: Collection[str] | None = None,
    own_app: str | None = None,
) -> list[dict[str, Any]]:
    """Walk seed → root using ``pick_parent``. Returns root → immediate parent (excludes seed).

    ``readable``, when given, is what the user may read (the record's own app, ``own_app``, always is; with it
    unknown, any app). The trail is the one the record has in the world where no node the reader cannot read ever
    existed: a hidden node's children hang from its parents. So a hidden folder changes neither the trail nor its
    length: the trail is the same with or without it, and it never names one."""
    nodes: Mapping[str, Any] = adjacency.get("nodes") or {}
    parents: Mapping[str, Any] = adjacency.get("parents") or {}

    def shown(edge: Mapping[str, Any]) -> bool:
        return readable is None or edge.get("parent_id") in readable or (
            edge.get("parent_type") == "app" and own_app in (None, edge.get("parent_id"))
        )

    # shortcut: a record held by its app alone under a hidden folder of a group keeps that group (the world without
    # the folder has none); no connector writes that shape today, revisit if one does.
    def steps(node_id: str, seen: frozenset[str]) -> list[Mapping[str, Any]]:
        """The node's parents in the world where no hidden node ever existed: a hidden parent is replaced by its own
        parents, each reached the way a node of its kind is (a record by a hierarchy edge, a group or app by
        membership). Another connector's app the reader cannot read is no step. Each hidden node is expanded once,
        so the cost is linear in the hidden nodes above, however long their runs or however many paths join them."""
        out: list[Mapping[str, Any]] = []
        expanded: set[str] = set(seen)
        todo: list[tuple[str, bool]] = [(node_id, False)]
        while todo:
            current, spliced = todo.pop()
            for edge in parents.get(current) or ():
                parent_id = edge.get("parent_id")
                if not parent_id or parent_id in seen:
                    continue
                if shown(edge):
                    out.append({**edge, "via": _VIA_OF.get(edge.get("parent_type"), edge.get("via"))} if spliced else edge)
                elif edge.get("parent_type") != "app" and parent_id not in expanded:
                    expanded.add(parent_id)
                    todo.append((parent_id, True))
        return out

    trail: list[dict[str, Any]] = []
    current = seed_id
    visited: set[str] = {seed_id}

    for _ in range(max_depth):
        chosen = pick_parent(steps(current, frozenset(visited)))
        if chosen is None:
            break
        parent_id = chosen.get("parent_id")
        if not parent_id or parent_id in visited:
            break
        node = nodes.get(parent_id)
        if not isinstance(node, dict):
            break
        visited.add(parent_id)
        trail.append(node)
        if node.get("type") == "app":
            break
        current = parent_id

    trail.reverse()
    return trail


def filter_accessible_prefix(
    trail: Sequence[Mapping[str, Any]],
    accessible_ids: set[str],
    own_app: str | None = None,
) -> list[Mapping[str, Any]]:
    """Keep the accessible prefix from the root; break at the first denied node.

    The record's own app needs no check (retrieval ACL already verified app access);
    another connector's app the trail climbs into is kept only when accessible. With
    ``own_app`` unknown every app segment is taken as the record's own.
    Depth-cap and permission truncation render identically (no marker), so a
    short trail never reveals that a denied ancestor exists.
    """
    prefix: list[Mapping[str, Any]] = []
    for seg in trail:
        if seg.get("id") in accessible_ids or (seg.get("type") == "app" and own_app in (None, seg.get("id"))):
            prefix.append(seg)
        else:
            break
    return prefix


def keep_inside_limit(
    trail: Sequence[Mapping[str, Any]],
    limit: SelectionScope,
    app_id: str | None,
) -> list[Mapping[str, Any]]:
    """The part of a trail inside a connected app's limit: from the first
    segment the limit covers down. A limit covers whole subtrees, so
    everything below that segment is inside it too."""
    for index, seg in enumerate(trail):
        if limit.admits({"id": seg.get("id"), "connectorId": app_id}):
            return list(trail[index:])
    return []


def render_trail(segments: Sequence[Mapping[str, Any]]) -> str:
    """Render ``Name (App ID: id) -> Name (Record Group ID: id) -> Name (Record ID: id)``. A placeholder is left out:
    nobody can open it, so no reader could be given its name."""
    parts: list[str] = []
    for seg in segments:
        if seg.get(_PLACEHOLDER):
            continue
        seg_id = seg.get("id") or ""
        label = _TYPE_LABELS.get(seg.get("type"), "Record ID")
        # The trail is one line of a record's header, whatever a name holds: ``keep_shown_locations`` cuts by line.
        name = " ".join(str(seg.get("name") or seg_id).split())
        parts.append(f"{name} ({label}: {seg_id})")
    return " -> ".join(parts)


def app_only_fallback(
    *,
    connector_id: str | None,
    connector_name: str | None,
) -> str:
    """ACL-safe soft-fail: App segment only (never RG / parent record ids)."""
    if not connector_id:
        return ""
    return f"{connector_name or connector_id} (App ID: {connector_id})"


async def resolve_ancestor_locations(
    record_ids: Sequence[str],
    *,
    graph_provider: "IGraphDBProvider",
    org_id: str,
    user_key: str,
    record_docs: Mapping[str, Mapping[str, Any]] | None = None,
    max_depth: int = _MAX_DEPTH,
    connection_limit: SelectionScope | None = None,
    trails_out: dict[str, list[Mapping[str, Any]]] | None = None,
    failed_out: set[str] | None = None,
    shown_groups: dict[str, list[str]] | None = None,
) -> dict[str, str]:
    """Location strings for retrieved records: ``resolve_ancestor_trails`` rendered. ``trails_out``, when given,
    receives the shown segments too, so a caller that also displays the trail reads the graph once; ``failed_out``
    receives the records whose trail could not be read (their string is the App-only soft-fail); ``shown_groups``
    receives the record groups each rendered trail shows, from its segments (never its text)."""
    trails = await resolve_ancestor_trails(
        record_ids, graph_provider=graph_provider, org_id=org_id, user_key=user_key,
        record_docs=record_docs, max_depth=max_depth, connection_limit=connection_limit, failed_out=failed_out,
    )
    if trails_out is not None:
        trails_out.update(trails)
    result = {rid: rendered for rid, trail in trails.items() if (rendered := render_trail(trail))}
    if shown_groups is not None:
        shown_groups.update(
            {rid: [s["id"] for s in trails[rid] if s.get("type") == "recordGroup" and s.get("id")] for rid in result}
        )
    return result


def _named(trail: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [seg for seg in trail if isinstance(seg.get("name"), str) and seg["name"].strip()]


def trail_names(trail: Sequence[Mapping[str, Any]]) -> list[str]:
    """The names of a shown trail, root first, for display. A segment without a name is left out: its id is no name."""
    return [str(seg["name"]) for seg in _named(trail)]


_DRIVE_GROUP = "DRIVE"
_DRIVE_ROOT_NAME = "root"


def display_location(trail: list[str], kinds: list[str]) -> list[str]:
    """``trail`` (names, root first) as shown to a person. ``kinds`` gives each segment's kind: ``app``, ``record``,
    or a record group's ``groupType`` (``recordGroup`` when it has none). A document library's top folder is a stored
    record named ``root`` (the source's own name for it); it says nothing to a reader, so a record segment named
    ``root`` directly under a ``DRIVE`` record group is left out. Display only: the stored hierarchy keeps it."""
    return [name for i, name in enumerate(trail) if not _library_root(i, trail, kinds)]


def _library_root(i: int, names: Sequence[str], kinds: Sequence[str]) -> bool:
    return kinds[i] == "record" and names[i] == _DRIVE_ROOT_NAME and i > 0 and kinds[i - 1] == _DRIVE_GROUP


_DISPLAY_HIDDEN = "displayHidden"


def mark_display_hidden(trail: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """``trail`` with the segments ``display_location`` leaves out marked, so the mark survives a cut above them (a
    connected app's limit can start the trail at the ``root`` folder itself). The model's rendering ignores it."""
    kinds = [_kind(seg) for seg in trail]
    names = [str(seg.get("name") or "") for seg in trail]
    return [{**seg, _DISPLAY_HIDDEN: True} if _library_root(i, names, kinds) else seg for i, seg in enumerate(trail)]


def _kind(seg: Mapping[str, Any]) -> str:
    if seg.get("type") == "recordGroup":
        return str(seg.get("groupType") or "recordGroup")
    return str(seg.get("type") or "record")


def shown_location(trail: Sequence[Mapping[str, Any]] | None) -> list[str] | None:
    """A shown trail's names as a person sees them (``display_location``), or None when there are none."""
    named = [seg for seg in _named(trail or ()) if not seg.get(_DISPLAY_HIDDEN)]
    names = display_location([str(seg["name"]) for seg in named], [_kind(seg) for seg in named])
    return names or None


async def resolve_ancestor_trails(
    record_ids: Sequence[str],
    *,
    graph_provider: "IGraphDBProvider",
    org_id: str,
    user_key: str,
    record_docs: Mapping[str, Mapping[str, Any]] | None = None,
    max_depth: int = _MAX_DEPTH,
    connection_limit: SelectionScope | None = None,
    failed_out: set[str] | None = None,
    cut_out: set[str] | None = None,
) -> dict[str, list[Mapping[str, Any]]]:
    """The shown ancestor segments (``{"id", "type", "name"}``, root first) of retrieved records, which the caller
    has found readable; a record with none is absent. The walk names only apps and nodes the user may read, in the
    world where no hidden node ever existed, so a hidden folder changes nothing. A trail always starts
    at the record's app: one whose readable walk stops short of it gets the app put in front.

    ``connection_limit`` is a connected app's limit; the trail keeps only the
    part inside it.

    On provider failure / empty adjacency / failed access check, and for a record whose chain is longer than
    ``_MAX_HOPS`` (``read_parent_adjacency``): App-only fallback from ``record_docs``, and only for an app the limit
    covers whole; those records are added to ``failed_out``. ``cut_out`` receives the records whose walk ran out of
    readable steps (``max_depth``) before the app, so their trail is not the whole way up.
    """
    ids = list(dict.fromkeys(rid for rid in record_ids if rid))
    if not ids:
        return {}
    failed = failed_out if failed_out is not None else set()
    fallback_docs = record_docs
    if connection_limit is not None:
        fallback_docs = {
            rid: doc for rid, doc in (record_docs or {}).items()
            if _app_of(doc) in connection_limit.app_ids
        }

    try:
        adjacency, unread = await read_parent_adjacency(graph_provider, ids, org_id, max_depth=max_depth)
        # A chain past the read's bound, or one a read left unread: no trail, whatever the chain holds.
        failed.update(unread)
        fallback = _app_only_fallback_map([rid for rid in ids if rid in unread], fallback_docs)
        if not adjacency.get("nodes"):
            logger.warning(
                "resolve_ancestor_locations: empty adjacency for %d seeds — App-only fallback",
                len(ids),
            )
            failed.update(ids)
            return _app_only_fallback_map(ids, fallback_docs)

        nodes: Mapping[str, Any] = adjacency.get("nodes") or {}
        # The record's own app: its document's, else the one the adjacency gives its node.
        own = {
            rid: _app_of((record_docs or {}).get(rid))
            or (str(nodes[rid]["connectorId"]) if isinstance(nodes.get(rid), dict) and nodes[rid].get("connectorId") else None)
            for rid in ids
        }
        # Every non-seed node of the adjacency, so the walk can choose among readable parents; the seeds are the
        # caller's readable records. An app is checked unless it is the record's own (retrieval ACL covered that one):
        # another connector's app a trail climbs into is kept only when readable.
        candidates = [
            nid for nid, node in nodes.items()
            if nid not in ids and isinstance(node, dict)
            and (node.get("type") != "app" or any(app not in (None, nid) for app in own.values()))
        ]
        accessible: set[str] = set()
        placeholders: frozenset[str] = frozenset()
        if candidates:
            if not user_key:
                logger.warning(
                    "resolve_ancestor_locations: no user_key — rendering App-only prefixes"
                )
                failed.update(ids)
            else:
                try:
                    check = await graph_provider.check_access(user_key, org_id, node_ids=candidates)
                    accessible = set(check.node_ids)
                    placeholders = frozenset(getattr(check, "placeholder_ids", None) or ())
                except Exception as exc:
                    # Trails lose names, never gain them.
                    log_failure(logger, "search.location_access_failed", exc, include_error_text=False)
                    accessible = set()
                    failed.update(ids)
                else:
                    if not accessible:
                        # ACL search just returned hits for this user, so zero
                        # accessible ancestors is contradictory — likely a
                        # user_key mixup that soft-fail would otherwise hide.
                        logger.warning(
                            "resolve_ancestor_locations: 0/%d ancestors accessible "
                            "despite ACL-filtered hits — check user_key wiring",
                            len(candidates),
                        )
        readable = accessible | set(ids)

        result: dict[str, list[Mapping[str, Any]]] = dict(fallback)
        for rid in (rid for rid in ids if rid not in unread):
            walked = walk_ancestors(rid, adjacency, max_depth=max_depth, readable=readable, own_app=own[rid])
            if cut_out is not None and len(walked) >= max_depth and walked[0].get("type") != "app":
                cut_out.add(rid)    # the readable steps ran out before the app: the trail is not the whole way up
            if not walked or walked[0].get("type") != "app":
                app = _app_node(rid, adjacency, (record_docs or {}).get(rid))
                walked = [app, *walked] if app else walked
            shown = mark_display_hidden(filter_accessible_prefix(walked, readable, own[rid]))
            if connection_limit is not None:
                shown = keep_inside_limit(shown, connection_limit, _app_of((record_docs or {}).get(rid)))
            if shown:
                result[rid] = [{**seg, _PLACEHOLDER: True} if seg.get("id") in placeholders else seg for seg in shown]
        return result
    except Exception as exc:
        log_failure(logger, "search.location_failed", exc, include_error_text=False)
        failed.update(ids)
        return _app_only_fallback_map(ids, fallback_docs)


async def read_parent_adjacency(
    graph_provider: "IGraphDBProvider", record_ids: Sequence[str], org_id: str, *, max_depth: int = _MAX_DEPTH,
) -> tuple[dict[str, Any], set[str]]:
    """The records' parent adjacency up to their roots, and the records whose chain it does not hold whole.

    A store's read climbs ``max_depth`` hierarchy hops, hidden folders included, so one read alone would cut a
    trail at a depth that hidden folders decide. Reads go on from where the last one stopped until every record
    parent within ``_MAX_HOPS`` hops of each record is held (``max_depth`` bounds readable steps, in the walk).
    A record with an ancestor further up than that, or whose chain a read left unread, is returned as unread: its
    caller shows it no trail, the same answer whatever the chain holds. Cost: at most ``_MAX_HOPS / max_depth``
    reads more, each of the store's own bound, and only for chains deeper than one read."""
    adjacency = await graph_provider.get_record_parent_adjacency(list(record_ids), org_id, max_depth=max_depth)
    nodes: dict[str, Any] = dict((adjacency or {}).get("nodes") or {})
    parents: dict[str, Any] = dict((adjacency or {}).get("parents") or {})
    step = max(1, int(max_depth))
    for _ in range(-(-_MAX_HOPS // step)):
        hops = _record_hops(record_ids, parents)
        frontier = sorted({
            str(e["parent_id"]) for nid, hop in hops.items() if hop < _MAX_HOPS
            for e in parents.get(nid) or () if _record_parent(e) and e["parent_id"] not in nodes
        })
        if not frontier:
            break
        more = await graph_provider.get_record_parent_adjacency(frontier, org_id, max_depth=max_depth)
        if not (more or {}).get("nodes"):
            break
        nodes.update(more["nodes"])
        parents.update(more.get("parents") or {})
    unread = {rid for rid in record_ids if rid in nodes and not _held_whole(rid, nodes, parents)}
    return {"nodes": nodes, "parents": parents}, unread


def _record_parent(edge: Mapping[str, Any]) -> bool:
    return edge.get("parent_type") == "record" and bool(edge.get("parent_id"))


def _record_hops(seeds: Sequence[str], parents: Mapping[str, Any]) -> dict[str, int]:
    """Each record reached up the hierarchy edges from any seed, with its fewest hops from one."""
    hops = {str(s): 0 for s in seeds}
    level = list(hops)
    while level:
        nxt = []
        for nid in level:
            for e in parents.get(nid) or ():
                pid = str(e.get("parent_id"))
                if _record_parent(e) and pid not in hops:
                    hops[pid] = hops[nid] + 1
                    nxt.append(pid)
        level = nxt
    return hops


def _held_whole(seed: str, nodes: Mapping[str, Any], parents: Mapping[str, Any]) -> bool:
    """Whether every record above ``seed`` is held and within ``_MAX_HOPS`` hops of it, and every group above those
    records is held: a store's group walk is bounded too, and the reads here go on from records only, so a group
    parent the adjacency lacks means the trail may miss a readable group above it."""
    hops = _record_hops([seed], parents)
    if not all(
        pid in nodes and hop < _MAX_HOPS
        for nid, hop in hops.items()
        for e in parents.get(nid) or () if _record_parent(e) and (pid := str(e["parent_id"]))
    ):
        return False
    seen, level = set(hops), list(hops)
    while level:
        above = []
        for nid in level:
            for e in parents.get(nid) or ():
                if e.get("parent_type") != "recordGroup" or not e.get("parent_id"):
                    continue
                pid = str(e["parent_id"])
                if pid not in nodes:
                    return False
                if pid not in seen:
                    seen.add(pid)
                    above.append(pid)
        level = above
    return True


def _app_node(
    seed_id: str, adjacency: Mapping[str, Any], doc: Mapping[str, Any] | None,
) -> Mapping[str, Any] | None:
    """The record's own app (its ``connectorId``), which every reader of the record may see. The providers put each
    record's app in the adjacency whatever lies between; nothing on the path decides it."""
    nodes: Mapping[str, Any] = adjacency.get("nodes") or {}
    seed = nodes.get(seed_id)
    app_id = (seed.get("connectorId") if isinstance(seed, dict) else None) or _app_of(doc)
    node = nodes.get(app_id or "")
    return node if isinstance(node, dict) and node.get("type") == "app" else None


def _app_of(doc: Mapping[str, Any] | None) -> str | None:
    if not isinstance(doc, dict):
        return None
    app_id = doc.get("connectorId") or doc.get("connector_id")
    return str(app_id) if app_id else None


def _app_only_fallback_map(
    record_ids: Sequence[str],
    record_docs: Mapping[str, Mapping[str, Any]] | None,
) -> dict[str, list[Mapping[str, Any]]]:
    if not record_docs:
        return {}
    result: dict[str, list[Mapping[str, Any]]] = {}
    for rid in record_ids:
        doc = record_docs.get(rid)
        if not isinstance(doc, dict):
            continue
        connector_id = doc.get("connectorId") or doc.get("connector_id")
        if not connector_id:
            continue
        connector_name = doc.get("connectorName") or doc.get("connector_name")
        result[rid] = [{"id": str(connector_id), "type": "app", "name": str(connector_name) if connector_name else None}]
    return result
