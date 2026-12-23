"""What a user's delete passed to the heir (knowledge bases, agents, templates, personal skills, teams), kept
until the user's purge, so a restore inside the grace window gives back what the heir has not changed since.

Recorded before anything moves and merged across redeliveries; an item is given back while it still names the heir as
its creator and is unchanged: a collection by its name, as a start or a sync of the service also saves it, anything else
by the version it got at the hand-over. The collection of a project that came back always comes back with it. Each item
goes back in one transaction, so a crashed give-back resumes.

The heir keeps only the access they had before: the hand-over's own edges are taken back, and what they replaced is
put back. A role the heir was given in between stays.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.configuration_service import ConfigConflict
from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.services.cache.invalidation_hooks import (
    notify_kb_records_changed,
    notify_principals_changed,
)
from app.services.principal_lifecycle.user_transfer import (
    active_team_owner,
    drop_membership,
    lock_team,
    team_edge,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService

# Install-wide, named by the org, and erased with it (``org_purge.org_keyed_directories``).
HANDOVER_DIRECTORY = "/services/janitor/userPurge/handedOver/"

_APPS = CollectionNames.APPS.value
_USERS = CollectionNames.USERS.value
_TEAMS = CollectionNames.TEAMS.value
_PERMISSION = CollectionNames.PERMISSION.value


def handover_key(org_id: str, user_id: str) -> str:
    return f"{HANDOVER_DIRECTORY}{org_id}/{user_id}"


async def _heir_before(graph: Any, heir_key: str, item: dict[str, Any]) -> dict[str, Any]:  # noqa: ANN401
    """The role the heir has on an item before it moves to them ("heirRole", None: none)."""
    held = await graph.get_edge(heir_key, _USERS, item["id"], item["c"], _PERMISSION, raise_on_error=True)
    return {"heirRole": (held or {}).get("role")}


def _merged(item: dict[str, Any], first: dict[str, Any] | None) -> dict[str, Any]:
    """``item`` as recorded again. The delivery that stored ``first`` may have moved it already: an heir who is its
    owner by now is so by the hand-over, and ``first`` tells what they had. Any other role is what they have now."""
    if first is None or item.get("heirRole") != "OWNER":
        return item
    return {**{k: v for k, v in item.items() if k != "heirRole"}, **{k: v for k, v in first.items() if k == "heirRole"}}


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
    """Adds ``items`` to the user's record, each with what the heir already holds on it. Raises when a store refuses,
    so nothing moves unrecorded."""
    key = handover_key(org_id, user_id)
    new_ids = {(i["c"], i["id"]) for i in items}

    # A team's role is read under its own lock and comes with the item.
    items = [i if i["c"] == _TEAMS else {**i, **await _heir_before(graph, heir_key, i)} for i in items]

    def add(current: Any) -> dict[str, Any]:  # noqa: ANN401
        # Merged into the record as stored, so a hand-over recorded meanwhile keeps its items.
        kept = current.get("items", []) if isinstance(current, dict) and current.get("heirKey") == heir_key else []
        first = {(i.get("c"), i.get("id")): i for i in kept}
        return {
            "heirUserId": heir_user_id,
            "heirKey": heir_key,
            "items": [i for i in kept if (i.get("c"), i.get("id")) not in new_ids]
            + [_merged(i, first.get((i["c"], i["id"]))) for i in items],
        }

    try:
        stored = await config_service.update_config(key, add, keep_in_cache=False)
    except (ConnectionError, ConfigConflict) as e:
        raise RuntimeError(f"the hand-over record of user {user_id} was not stored") from e
    if not stored:
        raise RuntimeError(f"the hand-over record of user {user_id} was not stored")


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


async def give_back_item(
    graph: Any, user_key: str, heir_key: str, doc: dict[str, Any], item: dict[str, Any],  # noqa: ANN401
) -> dict[str, Any]:
    """The item is the user's again, and the heir has the role on it they had before the hand-over. With "ofProject" that
    role is what the project gives them, so they get it also when they have none. Returns what was written to the item."""
    collection, key = item["c"], str(item["id"])
    now = get_epoch_timestamp_in_ms()
    # A new save, as the hand-over was: an edit read while the heir held it is refused.
    held = int(doc.get("updatedAtTimestamp") or 0)
    update = {**(item.get("set") or {}), "updatedAtTimestamp": now if now > held else held + 1}
    unchanged = {f: doc.get(f) for f in ("createdBy", "updatedAtTimestamp")}

    def edge(who: str, role: str = "OWNER", **fields: Any) -> dict[str, Any]:  # noqa: ANN401
        return {
            "from_id": who, "from_collection": _USERS, "to_id": key, "to_collection": collection,
            "type": "USER", "role": role, "createdAtTimestamp": now, "updatedAtTimestamp": now, **fields,
        }

    async def write(tx_store: Any) -> None:  # noqa: ANN401
        txn = tx_store.txn
        # First: it locks the item, and refuses one that changed since it was read (the event is delivered again).
        if not await graph.update_node_fields_if_match(key, collection, update, unchanged, txn):
            raise RuntimeError(f"{collection}/{key} changed while it was given back")
        of_heir = await graph.get_edge(heir_key, _USERS, key, collection, _PERMISSION, txn, raise_on_error=True)
        # OWNER while they are its creator is what the hand-over made them; any other role was given to them since.
        if of_heir and of_heir.get("role") == "OWNER":
            if item.get("heirRole"):
                await tx_store.batch_create_edges([edge(heir_key, item["heirRole"])], _PERMISSION)
            else:
                await tx_store.batch_delete_edges([edge(heir_key)], _PERMISSION)
        elif not of_heir and item.get("ofProject") and item.get("heirRole"):
            await tx_store.batch_create_edges([edge(heir_key, item["heirRole"])], _PERMISSION)
        if collection != _APPS:
            await tx_store.batch_create_edges([edge(user_key)], _PERMISSION)
            return
        await tx_store.batch_create_edges(
            [edge(user_key, externalPermissionId="", lastUpdatedTimestampAtSource=now)], _PERMISSION,
        )
        await tx_store.ensure_app_membership(user_key, _USERS, key, is_external=False)
        await drop_membership(graph, heir_key, key, txn)

    await GraphDataStore(graph.logger, graph).execute_idempotent_in_transaction(write, explicit=True)
    return update


def _left_alone(doc: dict[str, Any], item: dict[str, Any]) -> bool:
    """Whether the heir did not change the item."""
    if item["c"] == _APPS:
        if "name" in item:
            return doc.get("name") == item["name"]
        # An entry without the name says what the collection was called before; the hand-over added its owner to that.
        before = (item.get("set") or {}).get("name")
        if before is not None:
            name = str(doc.get("name"))
            return name.startswith(f"{before} (") and name.endswith(")")
    return doc.get("updatedAtTimestamp") == item.get("at")


async def _leave_to_its_owner(graph: Any, org_id: str, user_id: str, user_key: str, key: str) -> None:  # noqa: ANN401
    """A collection that does not come back: the restored user, unless they created or own it (an earlier delivery
    gave it back), is no member of it. A hand-over by an earlier version left them one."""

    async def write(tx_store: Any) -> None:  # noqa: ANN401
        if not await tx_store.lock_app_if_unchanged(key, {"orgId": org_id, "type": Connectors.KNOWLEDGE_BASE.value}):
            return
        kb = await graph.get_document(key, _APPS, tx_store.txn, raise_on_error=True) or {}
        own = await graph.get_edge(user_key, _USERS, key, _APPS, _PERMISSION, tx_store.txn, raise_on_error=True) or {}
        if kb.get("createdBy") not in (user_id, user_key) and own.get("role") != "OWNER":
            await drop_membership(graph, user_key, key, tx_store.txn)

    await GraphDataStore(graph.logger, graph).execute_idempotent_in_transaction(write, explicit=True)


async def _give_back_items(
    graph: Any, org_id: str, user_id: str, user_key: str, record: dict[str, Any], returned: dict[str, str | None],  # noqa: ANN401
) -> list[str]:
    heir_key, heir_user_id = str(record["heirKey"]), record.get("heirUserId")
    # Asked for by organization, as the hand-over does: a record cannot reach another organization's collection.
    kbs = {
        str(kb.get("id") or kb.get("_key")): kb for kb in await graph.get_nodes_by_filters(
            _APPS, {"orgId": org_id, "type": Connectors.KNOWLEDGE_BASE.value, "createdBy": heir_user_id}, raise_on_error=True,
        )
    } if heir_user_id else {}
    given: list[str] = []
    for item in record.get("items") or []:
        collection, key = item.get("c"), item.get("id")
        if not collection or not key:
            continue
        if collection == _TEAMS:
            if await _give_back_team(graph, org_id, heir_key, heir_user_id, item):
                given.append(key)
            continue
        doc = kbs.get(key) if collection == _APPS else await graph.get_document(key, collection, raise_on_error=True)
        held_by = heir_user_id if collection == _APPS else heir_key
        of_project = collection == _APPS and key in returned
        if (
            not doc or doc.get("isDeleted") or doc.get("createdBy") != held_by
            or not (of_project or _left_alone(doc, item))
        ):
            if collection == _APPS and not of_project:
                await _leave_to_its_owner(graph, org_id, user_id, user_key, key)
            continue
        if of_project:
            # A project has one owner: any other ownership of its files is an older one left over.
            before = item.get("heirRole")
            role = before if before and before != "OWNER" else returned[key]
            item = {**item, "heirRole": role, "ofProject": True}  # noqa: PLW2901 - this item only
        await give_back_item(graph, user_key, heir_key, doc, item)
        given.append(key)
    return given


async def _give_back_project_collections(
    graph: Any, org_id: str, user_id: str, user_key: str, heir_user_id: str, returned: dict[str, str | None],  # noqa: ANN401
) -> int:
    """The hidden collections of the projects that came back and that no record names: made, or shared with the heir as
    the project's owner, while the project was theirs. Only what the heir still holds comes back."""
    heir = await graph.get_user_by_user_id(heir_user_id, raise_on_error=True, org_id=org_id) or {}
    heir_key = str(heir.get("id") or heir.get("_key") or "")
    if not heir_key:
        graph.logger.warning("The heir has no graph user; the project collections stay", extra={"target_user_id": heir_user_id})
        return 0
    given = 0
    # By organization: an id of another organization's collection is not among them.
    for kb in await graph.get_nodes_by_filters(
        _APPS, {"orgId": org_id, "type": Connectors.KNOWLEDGE_BASE.value, "isHidden": True}, raise_on_error=True,
    ):
        key = str(kb.get("id") or kb.get("_key"))
        if key not in returned or kb.get("isDeleted"):
            continue
        of_heir = await graph.get_edge(heir_key, _USERS, key, _APPS, _PERMISSION, raise_on_error=True) or {}
        if kb.get("createdBy") != heir_user_id and of_heir.get("role") != "OWNER":
            # Given back by an earlier delivery, or someone else's by now.
            await _leave_to_its_owner(graph, org_id, user_id, user_key, key)
            continue
        # One an editor created, as older ones were, stays created by them.
        creator = {"createdBy": user_id} if kb.get("createdBy") == heir_user_id else {}
        await give_back_item(
            graph, user_key, heir_key, kb,
            {"c": _APPS, "id": key, "heirRole": returned[key], "ofProject": True, "set": creator},
        )
        given += 1
    return given


async def give_back_handover(
    graph: Any,  # noqa: ANN401 - IGraphDBProvider
    config_service: ConfigurationService,
    org_id: str,
    user_id: str,
    user_key: str,
    *,
    heir_user_id: str | None = None,
    returned: dict[str, str | None] | None = None,
) -> int:
    """A restored user gets back each recorded item the heir still holds unchanged; the record then goes. ``returned``
    names the collections of the projects that came back from ``heir_user_id``, each with the role the heir has there as
    a member of the project (None: they are none); those come back while the heir holds them, whatever they are called. Returns how many came back."""
    returned = returned if returned and heir_user_id else {}
    record = await config_service.get_config(handover_key(org_id, user_id), use_cache=False, raise_on_error=True)
    if not isinstance(record, dict) or not record.get("heirKey"):
        record = {}
    if not record and not returned:
        return 0
    try:
        done = await _give_back_items(graph, org_id, user_id, user_key, record, returned) if record else []
        given = len(done)
        rest = {k: role for k, role in returned.items() if k not in done}
        if rest and heir_user_id:
            given += await _give_back_project_collections(graph, org_id, user_id, user_key, heir_user_id, rest)
    finally:
        # Every collection concerned, given back now or by an earlier delivery that stopped before this.
        for key in {str(i["id"]) for i in record.get("items") or [] if i.get("c") == _APPS and i.get("id")} | set(returned):
            await notify_kb_records_changed(key, org_id)
        await notify_principals_changed(org_id, user_ids=sorted({u for u in (user_id, heir_user_id, record.get("heirUserId")) if u}))
    if record:
        await forget_handover(config_service, org_id, user_id)
    return given
