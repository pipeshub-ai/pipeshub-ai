"""What a user's delete passed to the heir (knowledge bases, agents, templates, personal skills, teams), kept
until the user's purge, so a restore inside the grace window gives back what the heir has not changed since.

Recorded before anything moves and merged across redeliveries; an item is given back while it still names the heir as
its creator and carries the version it got at the hand-over (a collection: its name, because each sync, and so each
start of the service, moves its version). Its creator is rewritten last, as in the hand-over, so a
crashed give-back resumes. The heir keeps only the role they had on an item before the hand-over (``heirRole``).

A project's hidden file collection comes back only when the last restore named it as the person's: the hand-over goes by
who created a collection, and may be recorded after the restore was asked for.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.configuration_service import NO_CHANGE, ConfigConflict
from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.services.cache.invalidation_hooks import notify_principals_changed
from app.services.principal_lifecycle.user_transfer import (
    _move_owner_edge,
    active_team_owner,
    lock_team,
    team_edge,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Collection

    from app.config.configuration_service import ConfigurationService

# Install-wide, named by the org, and erased with it (``org_purge.org_keyed_directories``).
HANDOVER_DIRECTORY = "/services/janitor/userPurge/handedOver/"

_APPS = CollectionNames.APPS.value
_USERS = CollectionNames.USERS.value
# The project file collections the last restore named as the person's. It outlives the items: a delete that is recorded
# later is judged by it too.
_THEIRS = "projectCollections"
_TEAMS = CollectionNames.TEAMS.value
_PERMISSION = CollectionNames.PERMISSION.value


def handover_key(org_id: str, user_id: str) -> str:
    return f"{HANDOVER_DIRECTORY}{org_id}/{user_id}"


async def record_handover(
    graph: Any,  # noqa: ANN401 - IGraphDBProvider
    config_service: ConfigurationService,
    org_id: str,
    user_id: str,
    *,
    heir_user_id: str,
    heir_key: str,
    items: list[dict[str, Any]],
) -> None:
    """Adds ``items`` to the user's record, each with the role the heir already has on it. Raises when a store
    refuses, so nothing moves unrecorded."""
    key = handover_key(org_id, user_id)
    new_ids = {(i["c"], i["id"]) for i in items}
    for item in items:
        edge = await graph.get_edge(
            heir_key, _USERS, item["id"], item["c"], CollectionNames.PERMISSION.value, raise_on_error=True,
        )
        if edge and edge.get("role"):
            item["heirRole"] = edge["role"]

    def add(current: Any) -> dict[str, Any]:  # noqa: ANN401
        # Merged into the record as stored, so a hand-over recorded meanwhile keeps its items.
        kept = current.get("items", []) if isinstance(current, dict) and current.get("heirKey") == heir_key else []
        # A redelivery finds the heir as the owner the first run made them: what that run read of their role stands. Any
        # other role is the heir's own, and may have changed since an item that was given back was recorded.
        first = {(i.get("c"), i.get("id")): i.get("heirRole") for i in kept}
        return {
            "heirUserId": heir_user_id,
            "heirKey": heir_key,
            **({_THEIRS: current[_THEIRS]} if isinstance(current, dict) and _THEIRS in current else {}),
            "items": [i for i in kept if (i.get("c"), i.get("id")) not in new_ids]
            + [{**i, "heirRole": first.get((i["c"], i["id"]), "OWNER") if i.get("heirRole") == "OWNER" else i.get("heirRole")} for i in items],
        }

    try:
        stored = await config_service.update_config(key, add, keep_in_cache=False)
    except (ConnectionError, ConfigConflict) as e:
        raise RuntimeError(f"the hand-over record of user {user_id} was not stored") from e
    if not stored:
        raise RuntimeError(f"the hand-over record of user {user_id} was not stored")


async def drop_membership(graph: Any, user_key: str, kb_id: str) -> bool:  # noqa: ANN401
    """Takes away a person's membership edge of a collection they no longer own: on its own it lets them read all of
    it. Only owning a collection gives that edge. A share is a permission edge (theirs, or their team's) and stays, and
    so does an external collaborator's edge."""
    edge = await graph.get_edge(user_key, _USERS, kb_id, _APPS, CollectionNames.USER_APP_RELATION.value, raise_on_error=True)
    if not edge or edge.get("isExternalUser") is True:
        return False
    await graph.batch_delete_edges(
        [{"from_id": user_key, "from_collection": _USERS, "to_id": kb_id, "to_collection": _APPS}],
        CollectionNames.USER_APP_RELATION.value,
    )
    return True


async def keep_project_collections(
    config_service: ConfigurationService, org_id: str, user_id: str, collections: Collection[str],
) -> None:
    """Before a restore: the project file collections that are the person's. Raises when it cannot be stored."""
    await config_service.update_config(
        handover_key(org_id, user_id),
        lambda current: {**current, _THEIRS: sorted(collections)},
        default={},
        keep_in_cache=False,
    )


async def forget_handover(config_service: ConfigurationService, org_id: str, user_id: str) -> None:
    await config_service.delete_config(handover_key(org_id, user_id))


async def _give_back_team(
    graph: Any, org_id: str, heir_key: str, heir_user_id: str | None, item: dict[str, Any],  # noqa: ANN401
) -> bool:
    """The heir gets the role they had in the team before, or leaves it, while another active user owns it (the
    restored user, or whoever does by now) and the heir's edge is the one the hand-over wrote."""
    team_id = str(item["id"])

    async def write(tx_store: Any) -> bool:  # noqa: ANN401
        txn = tx_store.txn
        if not await lock_team(graph, org_id, team_id, txn):
            return False
        owned, edges = await active_team_owner(graph, team_id, heir_key, txn)
        held = edges.get(f"{_USERS}/{heir_key}")
        if not owned or not held or held.get("role") != "OWNER" or held.get("updatedAtTimestamp") != item.get("at"):
            return False
        role = (item.get("set") or {}).get("role")
        if role:
            await tx_store.batch_create_edges(
                [team_edge(heir_key, team_id, role, get_epoch_timestamp_in_ms(), held)], _PERMISSION,
            )
        else:
            await tx_store.batch_delete_edges(
                [{"from_id": heir_key, "from_collection": _USERS, "to_id": team_id, "to_collection": _TEAMS}], _PERMISSION,
            )
        return True

    if not await GraphDataStore(graph.logger, graph).execute_idempotent_in_transaction(write, explicit=True):
        return False
    await notify_principals_changed(org_id, user_ids=[heir_user_id] if heir_user_id else [])
    return True


async def give_back_handover(
    graph: Any,  # noqa: ANN401 - IGraphDBProvider
    config_service: ConfigurationService,
    org_id: str,
    user_id: str,
    user_key: str,
) -> int:
    """A restored user gets back each recorded item the heir still holds unchanged; the items then leave the record.
    Returns how many came back."""
    record = await config_service.get_config(handover_key(org_id, user_id), use_cache=False)
    if not isinstance(record, dict) or not record.get("heirKey"):
        return 0
    heir_key, heir_user_id = str(record["heirKey"]), record.get("heirUserId")
    # None: restored by a Node API that doesn't name them yet.
    theirs = record.get(_THEIRS)
    given = 0
    for item in record.get("items") or []:
        collection, key = item.get("c"), item.get("id")
        if not collection or not key:
            continue
        if collection == _TEAMS:
            given += await _give_back_team(graph, org_id, heir_key, heir_user_id, item)
            continue
        doc = await graph.get_document(key, collection, raise_on_error=True)
        held_by = heir_user_id if collection == _APPS else heir_key
        if not doc or doc.get("isDeleted") or doc.get("createdBy") != held_by:
            continue
        if collection == _APPS and doc.get("isHidden") is True and theirs is not None and key not in theirs:
            continue
        if doc.get("name") != item["name"] if "name" in item else doc.get("updatedAtTimestamp") != item.get("at"):
            continue
        now = get_epoch_timestamp_in_ms()
        before = item.get("heirRole")
        if collection == _APPS:
            await _move_owner_edge(
                graph, heir_key, user_key, key, _APPS, left_role=before, externalPermissionId="",
                lastUpdatedTimestampAtSource=now,
            )
            await graph.ensure_app_membership(user_key, _USERS, key, is_external=False)
            await drop_membership(graph, heir_key, key)
        else:
            await _move_owner_edge(graph, heir_key, user_key, key, collection, left_role=before)
        update = dict(item.get("set") or {})
        # A new save, as the hand-over was: an edit read while the heir held it is refused.
        held = int(doc.get("updatedAtTimestamp") or 0)
        update["updatedAtTimestamp"] = now if now > held else held + 1
        await graph.update_node(key, collection, update)
        given += 1

    def rest(current: Any) -> Any:  # noqa: ANN401
        # A record that went meanwhile (the user was erased) stays gone.
        if not isinstance(current, dict):
            return NO_CHANGE
        # What another removal recorded meanwhile is for the next restore.
        left = [i for i in current.get("items") or [] if i not in (record.get("items") or [])]
        return {**current, "items": left} if left else {k: v for k, v in current.items() if k == _THEIRS}

    await config_service.update_config(handover_key(org_id, user_id), rest, keep_in_cache=False)
    return given
