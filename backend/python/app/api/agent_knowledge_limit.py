"""An agent's knowledge sources as a connected app with a knowledge limit may see and save them.

The app is shown a source outside its limit by its id only, as an editor who may not open its connector is
(``knowledge_scope.hide_names_the_viewer_cannot_open``). It may attach only what its limit covers, and a save never
drops or changes a source it does not cover whole. Nothing changes for a request without a limit.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException, Request

from app.api.connection_limit import connection_apps, ids_outside_connection
from app.api.middlewares.auth import connection_limit
from app.config.constants.arangodb import CollectionNames
from app.config.constants.http_status_code import HttpStatusCode
from app.core.org_context import org_of
from app.modules.agents.knowledge_scope import (
    _narrowed_to,
    _without_titles,
    source_reach,
)
from app.modules.agents.service.errors import InvalidRequestError
from app.utils.user_lookup import read_or_503

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

Entry = Mapping[str, Any]
#: The record group and record ids a source is limited to; None for a whole source.
Reach = frozenset[str] | None

CANNOT_RESTORE_VERSION_MESSAGE = (
    "This version changes knowledge this connected app is not shared with, so it cannot go back to it. "
    "Do it in PipesHub, or use a token without a limit."
)


def _source_id(entry: Entry) -> str:
    return str(entry.get("connectorId") or "").strip()


def _reaches(entries: Mapping[str, Entry]) -> dict[str, Reach]:
    reaches: dict[str, Reach] = {}
    for source, entry in entries.items():
        limit = _narrowed_to(dict(entry), set(entries))
        reaches[source] = None if limit is None else frozenset(i for ids in limit.values() for i in ids)
    return reaches


def _node_id(node: Entry) -> str | None:
    """The id of a node saved in a source's filters; None when it names nothing."""
    node_id = node.get("id")
    return node_id if isinstance(node_id, str) and node_id else None


def _saved_nodes(filters: object) -> list[dict[str, Any]]:
    """The nodes saved in ``filters``, for their titles."""
    if isinstance(filters, str):
        try:
            filters = json.loads(filters)
        except ValueError:
            return []
    nodes = filters.get("nodes") if isinstance(filters, dict) else None
    return [n for n in nodes if isinstance(n, dict)] if isinstance(nodes, list) else []


async def hide_sources_outside_connection(
    request: Request, graph_provider: IGraphDBProvider, knowledge_lists: Iterable[Sequence[object]],
    user_id: str, org_id: str,
) -> None:
    """Show, in place, the id instead of the name of every knowledge source outside the calling app's limit, and leave
    out the saved title of every folder and file outside it, or that has no id to tell by. A source the limit reaches only in part keeps its name,
    as in the sources a chat turn lists. The ids that limit a source stay."""
    if connection_limit(request.state.user) is None:
        return
    entries = [k for ks in knowledge_lists for k in ks or [] if isinstance(k, dict) and k.get("connectorId")]
    if not entries:
        return
    whole, partial = await connection_apps(request, graph_provider, org_id, user_id)
    titled = {i for k in entries for key in ("filters", "filtersParsed") for n in _saved_nodes(k.get(key)) if (i := _node_id(n))}
    inside = titled - await ids_outside_connection(request, graph_provider, org_id, user_id, titled)
    for k in entries:
        if _source_id(k) not in whole | partial:
            k["name"] = k["displayName"] = k["connectorId"]
        for key in ("filters", "filtersParsed"):
            if key in k:
                k[key] = _without_titles(k[key], inside)


async def _nodes_by_source(graph_provider: IGraphDBProvider, node_ids: Iterable[str], org_id: str) -> dict[str, set[str]]:
    """Of ``node_ids``, by source, the record groups and records of the organisation that lie in it: also those in the
    trash or that the user may not open, which ``ids_outside_connection`` reads as outside every limit."""
    ids = list(node_ids)
    lying: dict[str, set[str]] = {}
    if not ids:
        return lying
    for collection in (CollectionNames.RECORD_GROUPS.value, CollectionNames.RECORDS.value):
        for node in await read_or_503(graph_provider.get_nodes_by_field_in(collection, "id", ids, raise_on_error=True)):
            if org_of(node) == org_id:
                lying.setdefault(str(node.get("connectorId")), set()).add(str(node.get("id") or node.get("_key")))
    return lying


async def knowledge_to_save(
    request: Request, graph_provider: IGraphDBProvider, user_id: str, org_id: str,
    incoming: dict[str, dict[str, Any]], stored_knowledge: Sequence[object], *, restores_version: bool = False,
    kept_before: set[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """The knowledge a save writes, from what it sent (``_parse_knowledge_sources``' output) and what the agent has.

    A stored source the calling app's limit does not cover, or covers only in part, stays as it is stored, whether the
    save repeats it, narrows it or leaves it out: the app cannot tell what it would drop. A source the limit names whole
    covers every node that lies in it, so a save may drop one the user cannot open, or use that source whole. Anything the save adds must
    lie inside the limit, and is refused as a source that does not exist is. A save that restores a version replaces
    the knowledge whole, so it is refused when that would add or change anything outside the limit.

    ``kept_before`` holds the sources an earlier try of the same save kept, and takes in those of this one: they stay as
    they are stored now, also when the limit has come to cover them. The app left them out as sources it can't drop."""
    if connection_limit(request.state.user) is None:
        return incoming
    stored = {_source_id(k): k for k in stored_knowledge or [] if isinstance(k, dict) and _source_id(k)}
    sent, had = _reaches(incoming), _reaches(stored)
    whole, partial = await connection_apps(request, graph_provider, org_id, user_id)
    node_ids = {i for reach in (*sent.values(), *had.values()) for i in reach or ()}
    outside = await ids_outside_connection(request, graph_provider, org_id, user_id, node_ids)

    def covered(source: str, reach: Reach) -> bool:
        if reach is None:
            return source in whole
        return source in whole | partial and bool(reach) and not reach & outside

    kept = {source for source, reach in had.items() if not covered(source, reach)}
    unopened = {source: reach & outside for source in kept & whole if (reach := had[source])}
    lying = await _nodes_by_source(graph_provider, {i for ids in unopened.values() for i in ids}, org_id)
    # A save that still names such a node is held to the stored source: the app was shown it without its title.
    kept -= {
        source for source, ids in unopened.items()
        if ids and ids <= lying.get(source, set()) and not ids & (sent.get(source) or frozenset())
    }
    if restores_version:
        # The record groups and the records apart: the same id in the other list reaches something else.
        now, before = source_reach(incoming.values()), source_reach(stored.values())
        changed = [s for s in kept if s not in now or now[s] != before[s]]
        added = [s for s, reach in sent.items() if s not in kept and not covered(s, reach)]
        if changed or added:
            raise HTTPException(status_code=HttpStatusCode.FORBIDDEN.value, detail=CANNOT_RESTORE_VERSION_MESSAGE)
        return incoming
    if kept_before is not None:
        kept_before |= kept
        kept = kept_before & stored.keys()

    def adds_nothing(source: str) -> bool:
        now, before = sent[source], had[source]
        return now == before or (now is not None and before is not None and now <= before)

    refused = [s for s in sent if not (adds_nothing(s) if s in kept else covered(s, sent[s]))]
    absent = [s for s in refused if s not in whole | partial]
    if absent:
        raise InvalidRequestError(f"Knowledge source(s) not found: {', '.join(absent)}.")
    if refused:
        raise InvalidRequestError(f"Some of the items chosen in these knowledge sources were not found: {', '.join(refused)}.")
    return {
        source: _as_stored(stored[source]) if source in kept else _with_saved_titles(incoming[source], stored.get(source))
        for source in dict.fromkeys((*stored, *incoming)) if source in kept or source in incoming
    }


def _as_stored(entry: Entry) -> dict[str, Any]:
    filters = entry.get("filters")
    if not (isinstance(filters, str) and filters.strip()):
        filters = entry.get("filtersParsed", filters)
    return {"connectorId": _source_id(entry), "filters": filters or {}}


def _with_saved_titles(entry: dict[str, Any], stored: Entry | None) -> dict[str, Any]:
    """``entry`` with the stored title of each node it names without one: the app may have been shown it that way.
    Nodes without an id cannot be told apart, so a save that repeats one keeps them all as they are stored."""
    nodes = _saved_nodes(entry["filters"])
    if stored is None or all(n.get("name") for n in nodes):
        return entry
    saved = [n for n in _saved_nodes(_as_stored(stored)["filters"]) if n.get("name")]
    names = {i: n["name"] for n in saved if (i := _node_id(n))}
    without_id = [n for n in saved if not _node_id(n)]
    titled = [
        {**n, "name": names[i]} if not n.get("name") and (i := _node_id(n)) in names else n
        for n in nodes if n.get("name") or _node_id(n) or not without_id
    ]
    if len(titled) < len(nodes):
        titled += without_id
    return {**entry, "filters": {**entry["filters"], "nodes": titled}}
