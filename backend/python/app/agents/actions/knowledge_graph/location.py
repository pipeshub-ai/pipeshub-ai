"""Permission-aware hierarchy Location for retrieved records.

Retrieval-only (navigate's path is the breadcrumb trail the knowledge hub listing returns).

Flow:
1. One batched parent-adjacency query (structure + names, every parent)
2. One batched KH permission_role check on every non-app node of it
3. Breadcrumb-priority walk in Python over parents that are an app or that
   the user may read

The walk never steps onto a node the user cannot read, so the trail is the
one the user would get if every such node were deleted: a hidden parent
neither shortens nor changes it. App segments are ACL-proven by the search.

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

from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    from app.modules.retrieval.selection_scope import SelectionScope
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

_MAX_DEPTH = 20

# The record-group ids a record's rendered trail shows, on its record entry next to ``location``.
LOCATION_GROUP_IDS_KEY = "locationGroupIds"

_TYPE_LABELS: dict[str, str] = {
    "app": "App ID",
    "recordGroup": "Record Group ID",
    "record": "Record ID",
}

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


def walk_ancestors(
    seed_id: str,
    adjacency: Mapping[str, Any],
    *,
    max_depth: int = _MAX_DEPTH,
    readable: Collection[str] | None = None,
    own_app: str | None = None,
) -> list[dict[str, Any]]:
    """Walk seed → root using ``pick_parent``. Returns root → immediate parent (excludes seed).

    ``readable``, when given, is what the user may read: only a parent in it, or the record's own app (``own_app``;
    with it unknown, any app), is a step, as if every other node were not there."""
    nodes: Mapping[str, Any] = adjacency.get("nodes") or {}
    parents: Mapping[str, Any] = adjacency.get("parents") or {}

    trail: list[dict[str, Any]] = []
    current = seed_id
    visited: set[str] = {seed_id}

    for _ in range(max_depth):
        edges = parents.get(current) or ()
        if readable is not None:
            edges = [
                e for e in edges
                if e.get("parent_id") in readable or (e.get("parent_type") == "app" and own_app in (None, e.get("parent_id")))
            ]
        chosen = pick_parent(edges)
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
    """Render ``Name (App ID: id) -> Name (Record Group ID: id) -> Name (Record ID: id)``."""
    parts: list[str] = []
    for seg in segments:
        seg_id = seg.get("id") or ""
        label = _TYPE_LABELS.get(seg.get("type"), "Record ID")
        name = seg.get("name") or seg_id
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
) -> dict[str, list[Mapping[str, Any]]]:
    """The shown ancestor segments (``{"id", "type", "name"}``, root first) of retrieved records, which the caller
    has found readable; a record with none is absent. The walk steps only onto apps and nodes the user may read, so
    the trail is the one the record would have if every node the user cannot read were deleted. A trail always starts
    at the record's app: one whose readable walk stops short of it gets the app put in front.

    ``connection_limit`` is a connected app's limit; the trail keeps only the
    part inside it.

    On provider failure / empty adjacency / failed access check: App-only fallback from ``record_docs``, and only
    for an app the limit covers whole; those records are added to ``failed_out``.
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
        adjacency = await graph_provider.get_record_parent_adjacency(
            ids, org_id, max_depth=max_depth
        )
        if not adjacency or not adjacency.get("nodes"):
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
        if candidates:
            if not user_key:
                logger.warning(
                    "resolve_ancestor_locations: no user_key — rendering App-only prefixes"
                )
                failed.update(ids)
            else:
                try:
                    accessible = set((await graph_provider.check_access(
                        user_key, org_id, node_ids=candidates,
                    )).node_ids)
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

        result: dict[str, list[Mapping[str, Any]]] = {}
        for rid in ids:
            walked = walk_ancestors(rid, adjacency, max_depth=max_depth, readable=readable, own_app=own[rid])
            if not walked or walked[0].get("type") != "app":
                app = _app_node(rid, adjacency, (record_docs or {}).get(rid))
                walked = [app, *walked] if app else walked
            shown = mark_display_hidden(filter_accessible_prefix(walked, readable, own[rid]))
            if connection_limit is not None:
                shown = keep_inside_limit(shown, connection_limit, _app_of((record_docs or {}).get(rid)))
            if shown:
                result[rid] = list(shown)
        return result
    except Exception as exc:
        log_failure(logger, "search.location_failed", exc, include_error_text=False)
        failed.update(ids)
        return _app_only_fallback_map(ids, fallback_docs)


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
