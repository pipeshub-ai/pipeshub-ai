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
from app.config.constants.http_status_code import HttpStatusCode
from app.modules.agents.knowledge_scope import _narrowed_to, _without_titles
from app.modules.agents.service.errors import InvalidRequestError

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


def _titled_nodes(filters: object) -> list[str]:
    """The ids of the nodes whose titles are saved in ``filters``."""
    if isinstance(filters, str):
        try:
            filters = json.loads(filters)
        except ValueError:
            return []
    nodes = filters.get("nodes") if isinstance(filters, dict) else None
    return [n["id"] for n in nodes if isinstance(n, dict) and isinstance(n.get("id"), str)] if isinstance(nodes, list) else []


async def hide_sources_outside_connection(
    request: Request, graph_provider: IGraphDBProvider, knowledge_lists: Iterable[Sequence[object]],
    user_id: str, org_id: str,
) -> None:
    """Show, in place, the id instead of the name of every knowledge source outside the calling app's limit, and leave
    out the saved title of every folder and file outside it. A source the limit reaches only in part keeps its name,
    as in the sources a chat turn lists. The ids that limit a source stay."""
    if connection_limit(request.state.user) is None:
        return
    entries = [k for ks in knowledge_lists for k in ks or [] if isinstance(k, dict) and k.get("connectorId")]
    if not entries:
        return
    whole, partial = await connection_apps(request, graph_provider, org_id, user_id)
    titled = {i for k in entries for key in ("filters", "filtersParsed") for i in _titled_nodes(k.get(key))}
    outside = await ids_outside_connection(request, graph_provider, org_id, user_id, titled)
    for k in entries:
        if _source_id(k) not in whole | partial:
            k["name"] = k["displayName"] = k["connectorId"]
        for key in ("filters", "filtersParsed"):
            if key in k:
                k[key] = _without_titles(k[key], outside)


async def knowledge_to_save(
    request: Request, graph_provider: IGraphDBProvider, user_id: str, org_id: str,
    incoming: dict[str, dict[str, Any]], stored_knowledge: Sequence[object], *, restores_version: bool = False,
) -> dict[str, dict[str, Any]]:
    """The knowledge a save writes, from what it sent (``_parse_knowledge_sources``' output) and what the agent has.

    A stored source the calling app's limit does not cover, or covers only in part, stays as it is stored, whether the
    save repeats it, narrows it or leaves it out: the app cannot tell what it would drop. Anything the save adds must
    lie inside the limit, and is refused as a source that does not exist is. A save that restores a version replaces
    the knowledge whole, so it is refused when that would add or change anything outside the limit."""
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
    if restores_version:
        changed = [s for s in kept if s not in sent or sent[s] != had[s]]
        added = [s for s, reach in sent.items() if s not in kept and not covered(s, reach)]
        if changed or added:
            raise HTTPException(status_code=HttpStatusCode.FORBIDDEN.value, detail=CANNOT_RESTORE_VERSION_MESSAGE)
        return incoming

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
        source: _as_stored(stored[source]) if source in kept else incoming[source]
        for source in dict.fromkeys((*stored, *incoming)) if source in kept or source in incoming
    }


def _as_stored(entry: Entry) -> dict[str, Any]:
    filters = entry.get("filters")
    if not (isinstance(filters, str) and filters.strip()):
        filters = entry.get("filtersParsed", filters)
    return {"connectorId": _source_id(entry), "filters": filters or {}}
