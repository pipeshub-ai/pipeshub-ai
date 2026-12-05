"""Permission-aware hierarchy Location for retrieved records.

Retrieval-only (navigate's path is the breadcrumb trail the knowledge hub listing returns).

Flow:
1. One batched parent-adjacency query (structure + names)
2. Breadcrumb-priority walk in Python
3. One batched KH permission_role filter on unique ancestors
4. Accessible prefix from the root + render

Rendering is a prefix from the root: App segments are ACL-proven by the
search itself; below that, the trail stops at the first node the user has
no role on, so denied ids (and anything beneath them) never render.

Soft-fail is App-only (ACL-proven connector) or empty — never unfiltered
RG/parent ids from the record document.

A connected app's limit trims the trail further: only the part inside the
limit renders, so a file the limit names does not name the folder above it.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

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
    """Breadcrumb priority: nodeRelations record → belongsTo RG → belongsTo app."""
    for via, ptype in (
        ("nodeRelations", "record"),
        ("belongsTo", "recordGroup"),
        ("belongsTo", "app"),
    ):
        for edge in edges:
            if edge.get("via") == via and edge.get("parent_type") == ptype:
                return edge
    return None


def walk_ancestors(
    seed_id: str,
    adjacency: Mapping[str, Any],
    *,
    max_depth: int = _MAX_DEPTH,
) -> list[dict[str, Any]]:
    """Walk seed → root using ``pick_parent``. Returns root → immediate parent (excludes seed)."""
    nodes: Mapping[str, Any] = adjacency.get("nodes") or {}
    parents: Mapping[str, Any] = adjacency.get("parents") or {}

    trail: list[dict[str, Any]] = []
    current = seed_id
    visited: set[str] = {seed_id}

    for _ in range(max_depth):
        chosen = pick_parent(parents.get(current) or ())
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
    shown_groups: dict[str, list[str]] | None = None,
) -> dict[str, str]:
    """Resolve Location strings for retrieved records.

    ``connection_limit`` is a connected app's limit; the trail keeps only the
    part inside it. ``shown_groups``, when given, is filled with the record
    groups each rendered trail shows, from its segments (never its text).

    On provider failure / empty adjacency: App-only fallback from ``record_docs``,
    and only for an app the limit covers whole.
    """
    ids = list(dict.fromkeys(rid for rid in record_ids if rid))
    if not ids:
        return {}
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
            return _app_only_fallback_map(ids, fallback_docs)

        trails = {
            rid: walk_ancestors(rid, adjacency, max_depth=max_depth) for rid in ids
        }

        own = {rid: _app_of((record_docs or {}).get(rid)) for rid in ids}
        # Unique ancestors needing KH permission_role checks: every one but the record's own app.
        seen: set[str] = set()
        candidates: list[dict[str, str]] = []
        for rid, trail in trails.items():
            for seg in trail:
                seg_id = seg.get("id")
                if not seg_id or (seg.get("type") == "app" and own[rid] in (None, seg_id)) or seg_id in seen:
                    continue
                seen.add(seg_id)
                candidates.append({"id": seg_id, "type": seg.get("type") or "record"})

        accessible: set[str] = set()
        if candidates:
            if not user_key:
                logger.warning(
                    "resolve_ancestor_locations: no user_key — rendering App-only prefixes"
                )
            else:
                try:
                    accessible = set((await graph_provider.check_access(
                        user_key, org_id, node_ids=[c["id"] for c in candidates],
                    )).node_ids)
                except Exception as exc:
                    # Trails lose names, never gain them.
                    log_failure(logger, "search.location_access_failed", exc, include_error_text=False)
                    accessible = set()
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

        result: dict[str, str] = {}
        for rid, trail in trails.items():
            shown = filter_accessible_prefix(trail, accessible, own[rid])
            if connection_limit is not None:
                shown = keep_inside_limit(shown, connection_limit, _app_of((record_docs or {}).get(rid)))
            rendered = render_trail(shown)
            if rendered:
                result[rid] = rendered
                if shown_groups is not None:
                    shown_groups[rid] = [s["id"] for s in shown if s.get("type") == "recordGroup" and s.get("id")]
        return result
    except Exception as exc:
        log_failure(logger, "search.location_failed", exc, include_error_text=False)
        return _app_only_fallback_map(ids, fallback_docs)


def _app_of(doc: Mapping[str, Any] | None) -> str | None:
    if not isinstance(doc, dict):
        return None
    app_id = doc.get("connectorId") or doc.get("connector_id")
    return str(app_id) if app_id else None


def _app_only_fallback_map(
    record_ids: Sequence[str],
    record_docs: Mapping[str, Mapping[str, Any]] | None,
) -> dict[str, str]:
    if not record_docs:
        return {}
    result: dict[str, str] = {}
    for rid in record_ids:
        doc = record_docs.get(rid)
        if not isinstance(doc, dict):
            continue
        connector_id = doc.get("connectorId") or doc.get("connector_id")
        connector_name = doc.get("connectorName") or doc.get("connector_name")
        rendered = app_only_fallback(
            connector_id=str(connector_id) if connector_id else None,
            connector_name=str(connector_name) if connector_name else None,
        )
        if rendered:
            result[rid] = rendered
    return result
