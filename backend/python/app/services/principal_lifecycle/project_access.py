"""Ends what a person was given of their own on the hidden file collections of projects.

A project's file collection follows the project's members, and only the service that keeps the projects knows who they
are: it names the collections that stay theirs. Every call is on the graph interface, so the same steps run on every
graph store, and a second run finds nothing left.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.core.org_context import org_of
from app.services.cache.invalidation_hooks import (
    notify_kb_records_changed,
    notify_principals_changed,
)
from app.services.graph_db.conditions import EdgeSpec
from app.services.principal_lifecycle.user_handover import keep_project_collections
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Collection

    from app.config.configuration_service import ConfigurationService

_APPS = CollectionNames.APPS.value
_USERS = CollectionNames.USERS.value
# A membership opens the whole collection by itself, as a grant does. The collection's creator field opens nothing alone.
_PERMISSION = CollectionNames.PERMISSION.value
_MEMBERSHIP = CollectionNames.USER_APP_RELATION.value
_OWN_ACCESS = (_PERMISSION, _MEMBERSHIP)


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


def _own(user_key: str, kb: str) -> dict[str, str]:
    return {"from_id": user_key, "from_collection": _USERS, "to_id": kb, "to_collection": _APPS}


async def end_project_file_access(
    graph: Any,  # noqa: ANN401 - IGraphDBProvider
    config_service: ConfigurationService,
    org_id: str,
    user_id: str,
    *,
    keep: Collection[str],
    restore: bool,
    given_before: int | None = None,
    only: Collection[str] | None = None,
) -> list[dict[str, Any]]:
    """Takes the person's own grants and memberships on the project collections not in ``keep``, whoever created them. What
    a team or the organization is given stays, and so does any other collection. With ``restore`` (the account is about
    to come back) ``keep`` also says which project collections it may give back, whether the hand-over is recorded by now
    or not. A removal must not do that: which of them come back is known only when the person does. The person's own
    edges are read, not the collections' lists of people, which leave out someone removed. What was given at
    ``given_before`` (epoch ms) or later stays: ``keep`` was read before that, and says nothing of what somebody who
    came back meanwhile has just been given. With ``only`` no other collection is looked at; an empty one is none.

    All of it goes or, when a read or write fails, none, and that raises. Returns what was taken, a collection each, for
    ``give_back_project_file_access``; a person this organization does not have has nothing."""
    user = await graph.get_user_by_user_id(user_id, raise_on_error=True, org_id=org_id) or {}
    user_key = str(user.get("id") or user.get("_key") or "")
    if not user_key:
        return []
    if restore:
        await keep_project_collections(config_service, org_id, user_id, keep)
    held: set[str] = set()
    for edges in _OWN_ACCESS:
        found = await graph.edge_neighbors(_USERS, [user_key], match=EdgeSpec(edges, "out", _APPS))
        held |= {other.split("/", 1)[1] for other in found.get(user_key, [])}
    if only is not None:
        held &= set(only)
    closing = sorted(await _project_collections(graph, org_id, held - set(keep)))

    async def write(tx_store: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        taken = []
        for kb in closing:
            gone: dict[str, dict[str, Any]] = {}
            for edges in _OWN_ACCESS:
                if given_before is not None:
                    # Written first: a grant being given right now waits for this, or is what is read next.
                    await graph.update_edge(
                        f"{_USERS}/{user_key}", f"{_APPS}/{kb}", {"updatedAtTimestamp": get_epoch_timestamp_in_ms()}, edges, tx_store.txn,
                    )
                edge = await graph.get_edge(user_key, _USERS, kb, _APPS, edges, tx_store.txn, raise_on_error=True)
                # Every grant writes the time it was created anew.
                if edge is None or (given_before is not None and (edge.get("createdAtTimestamp") or 0) >= given_before):
                    continue
                await tx_store.batch_delete_edges([_own(user_key, kb)], edges)
                gone[edges] = edge
            if gone:
                taken.append({"id": kb, "role": gone.get(_PERMISSION, {}).get("role"), "listed": _MEMBERSHIP in gone})
        return taken

    taken = await GraphDataStore(graph.logger, graph).execute_idempotent_in_transaction(write, explicit=True) if closing else []
    # Also when nothing was left: an earlier run may have stopped between the delete and this.
    await _tell_records(org_id, taken)
    await notify_principals_changed(org_id, user_ids=[user_id])
    return taken


async def give_back_project_file_access(
    graph: Any,  # noqa: ANN401 - IGraphDBProvider
    org_id: str,
    user_id: str,
    taken: Collection[dict[str, Any]],
) -> int:
    """The account stays after all: what ``end_project_file_access`` took is theirs again. What they were given since is
    left as it is. Only for a project collection and a person of this organization. Returns how many collections."""
    user = await graph.get_user_by_user_id(user_id, raise_on_error=True, org_id=org_id) or {}
    user_key = str(user.get("id") or user.get("_key") or "")
    if not user_key:
        return 0
    ours = await _project_collections(graph, org_id, {t["id"] for t in taken})
    back = [t for t in taken if t["id"] in ours]
    now = get_epoch_timestamp_in_ms()
    grants = [
        {**_own(user_key, t["id"]), "type": "USER", "role": t["role"], "createdAtTimestamp": now, "updatedAtTimestamp": now}
        for t in back if t["role"]
    ]
    if grants:
        await graph.create_edges_if_absent(grants, _PERMISSION)
    for t in back:
        if t["listed"]:
            await graph.ensure_app_membership(user_key, _USERS, t["id"], is_external=False)
    if back:
        await _tell_records(org_id, back)
        await notify_principals_changed(org_id, user_ids=[user_id])
    return len(back)


async def _tell_records(org_id: str, collections: Collection[dict[str, Any]]) -> None:
    for c in collections:
        await notify_kb_records_changed(c["id"], org_id)
