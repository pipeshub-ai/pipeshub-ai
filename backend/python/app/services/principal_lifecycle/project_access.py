"""Ends what a person was given of their own on the hidden file collections of projects.

A project's file collection follows the project's members, and only the service that keeps the projects knows who they
are: it names the collections that stay theirs. Every call is on the graph interface, so the same steps run on every
graph store, and a second run finds nothing left.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.configuration_service import NO_CHANGE
from app.config.constants.arangodb import CollectionNames, Connectors
from app.core.org_context import org_of
from app.services.cache.invalidation_hooks import (
    notify_kb_records_changed,
    notify_principals_changed,
)
from app.services.graph_db.conditions import EdgeSpec
from app.services.principal_lifecycle.user_handover import handover_key

if TYPE_CHECKING:
    from collections.abc import Collection

    from app.config.configuration_service import ConfigurationService

_APPS = CollectionNames.APPS.value
_USERS = CollectionNames.USERS.value
# A membership opens the whole collection by itself, as a grant does. The collection's creator field opens nothing alone.
_OWN_ACCESS = (CollectionNames.PERMISSION.value, CollectionNames.USER_APP_RELATION.value)


async def _project_collections(graph: Any, org_id: str, ids: Collection[str]) -> set[str]:  # noqa: ANN401
    """Those of ``ids`` that are the hidden file collection of a project of this organization."""
    if not ids:
        return set()
    apps = await graph.get_nodes_by_field_in(
        _APPS, "id", sorted(ids), ["id", "orgId", "type", "isHidden"], raise_on_error=True,
    )
    return {
        str(a["id"]) for a in apps
        if org_of(a) == org_id and a.get("type") == Connectors.KNOWLEDGE_BASE.value and a.get("isHidden") is True
    }


async def _forget_recorded(
    graph: Any, config_service: ConfigurationService, org_id: str, user_id: str, keep: Collection[str],  # noqa: ANN401
) -> None:
    """A restore gives back what the hand-over recorded. A collection the person only created for someone else's project
    is among it, and is not theirs."""
    key = handover_key(org_id, user_id)
    record = await config_service.get_config(key, use_cache=False, raise_on_error=True)
    items = record.get("items") or [] if isinstance(record, dict) else []
    recorded = {str(i["id"]) for i in items if i.get("c") == _APPS and i.get("id")}
    not_theirs = await _project_collections(graph, org_id, recorded - set(keep))
    if not not_theirs:
        return

    def without(current: Any) -> Any:  # noqa: ANN401
        if not isinstance(current, dict):
            return NO_CHANGE
        return {**current, "items": [
            i for i in current.get("items") or [] if i.get("c") != _APPS or str(i.get("id")) not in not_theirs
        ]}

    # Raises when it cannot be stored.
    await config_service.update_config(key, without, keep_in_cache=False)


async def end_project_file_access(
    graph: Any,  # noqa: ANN401 - IGraphDBProvider
    config_service: ConfigurationService,
    org_id: str,
    user_id: str,
    *,
    keep: Collection[str],
    restore: bool,
) -> int:
    """Takes the person's own grants and memberships on the project collections not in ``keep``, whoever created them. What
    a team or the organization is given stays, and so does any other collection. With ``restore`` (the account is about
    to come back) those collections are also left out of what it gives back. A removal must not do that: when it runs
    again the projects are already the heir's, so ``keep`` no longer names what the hand-over recorded as theirs. The person's own edges are read, not the collections' lists of people, which leave out
    someone removed. A failed read or write raises. Returns how many collections were closed to them; a person this
    organization does not have has none."""
    user = await graph.get_user_by_user_id(user_id, raise_on_error=True, org_id=org_id) or {}
    user_key = str(user.get("id") or user.get("_key") or "")
    if not user_key:
        return 0
    if restore:
        await _forget_recorded(graph, config_service, org_id, user_id, keep)
    held: set[str] = set()
    for edges in _OWN_ACCESS:
        found = await graph.edge_neighbors(_USERS, [user_key], match=EdgeSpec(edges, "out", _APPS))
        held |= {other.split("/", 1)[1] for other in found.get(user_key, [])}
    closed = sorted(await _project_collections(graph, org_id, held - set(keep)))
    if closed:
        own = [{"from_id": user_key, "from_collection": _USERS, "to_id": kb, "to_collection": _APPS} for kb in closed]
        for edges in _OWN_ACCESS:
            await graph.batch_delete_edges(own, edges)
        for kb in closed:
            await notify_kb_records_changed(kb, org_id)
    # Also when nothing was left: an earlier run may have stopped between the delete and this.
    await notify_principals_changed(org_id, user_ids=[user_id])
    return len(closed)
