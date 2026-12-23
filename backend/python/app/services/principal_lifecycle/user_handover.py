"""What a user's delete passed to the heir (knowledge bases, agents, templates, personal skills, teams), kept
until the user's purge, so a restore inside the grace window gives back what the heir has not changed since.

Recorded before anything moves and merged across redeliveries; an item is given back while it still names the heir as
its creator and carries the version it got at the hand-over. Each item goes back in one transaction, so a crashed
give-back resumes.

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
    _member,
    active_team_owner,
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
_ORGS = CollectionNames.ORGS.value
_PERMISSION = CollectionNames.PERMISSION.value
_MEMBERSHIP = CollectionNames.USER_APP_RELATION.value
_HEIR_FIELDS = ("heirRole", "heirMember")


def handover_key(org_id: str, user_id: str) -> str:
    return f"{HANDOVER_DIRECTORY}{org_id}/{user_id}"


async def _heir_before(graph: Any, heir_key: str, item: dict[str, Any]) -> dict[str, Any]:  # noqa: ANN401
    """What the heir holds on an item before it moves to them: their role ("heirRole", None: none) and, on a
    collection, whether they already had a membership of it ("heirMember")."""

    async def held(edges: str) -> dict[str, Any] | None:
        return await graph.get_edge(heir_key, _USERS, item["id"], item["c"], edges, raise_on_error=True)

    before = {"heirRole": (await held(_PERMISSION) or {}).get("role")}
    return {**before, "heirMember": await held(_MEMBERSHIP) is not None} if item["c"] == _APPS else before


def _merged(item: dict[str, Any], first: dict[str, Any] | None) -> dict[str, Any]:
    """``item`` as recorded again. The delivery that stored ``first`` may have moved it already: an heir who is its
    owner by now is so by the hand-over, and ``first`` tells what they had. Any other role is what they have now, but
    a membership they did not have at first is still the hand-over's."""
    if first is None or "heirRole" not in item:
        return item
    if item["heirRole"] == "OWNER":
        return {**{k: v for k, v in item.items() if k not in _HEIR_FIELDS}, **{k: first[k] for k in _HEIR_FIELDS if k in first}}
    return {**item, "heirMember": item.get("heirMember") and first.get("heirMember")}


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


async def has_permission_beside(graph: Any, user_key: str, app_id: str, transaction: str | None = None) -> bool:  # noqa: ANN401
    """Whether something other than the user's own membership edge gives them the collection: a permission of theirs,
    of a team, group or role they are in, or of the organization, or a team's membership of it."""
    for edges in (_PERMISSION, _MEMBERSHIP):
        for edge in await graph.get_edges_to_node(f"{_APPS}/{app_id}", edges, transaction, raise_on_error=True):
            collection, _, holder = _member(edge).partition("/")
            if collection == _USERS:
                if edges == _PERMISSION and holder == user_key:
                    return True
            elif collection == _ORGS or await graph.get_edge(
                user_key, _USERS, holder, collection, _PERMISSION, transaction, raise_on_error=True,
            ):
                return True
    return False


async def _give_back_item(
    graph: Any, user_key: str, heir_key: str, doc: dict[str, Any], item: dict[str, Any],  # noqa: ANN401
) -> None:
    """The item is the user's again, and the heir holds on it what they held before the hand-over."""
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
        if collection != _APPS:
            await tx_store.batch_create_edges([edge(user_key)], _PERMISSION)
            return
        await tx_store.batch_create_edges(
            [edge(user_key, externalPermissionId="", lastUpdatedTimestampAtSource=now)], _PERMISSION,
        )
        await tx_store.ensure_app_membership(user_key, _USERS, key, is_external=False)
        # A membership alone opens the whole collection. Sharing never makes one (it writes permission edges, which
        # open it by themselves), so the heir's is the hand-over's unless they had it before. An entry that does not
        # say is decided by what else the heir holds: with no permission, only the hand-over can have made it.
        member = item.get("heirMember")
        if not (await has_permission_beside(graph, heir_key, key, txn) if member is None else member):
            await tx_store.batch_delete_edges([edge(heir_key)], _MEMBERSHIP)

    await GraphDataStore(graph.logger, graph).execute_idempotent_in_transaction(write, explicit=True)


async def _give_back_items(
    graph: Any, org_id: str, user_key: str, record: dict[str, Any],  # noqa: ANN401
) -> int:
    heir_key, heir_user_id = str(record["heirKey"]), record.get("heirUserId")
    # Asked for by organization, as the hand-over does: a record cannot reach another organization's collection.
    kbs = {
        str(kb.get("id") or kb.get("_key")): kb for kb in await graph.get_nodes_by_filters(
            _APPS, {"orgId": org_id, "type": Connectors.KNOWLEDGE_BASE.value, "createdBy": heir_user_id}, raise_on_error=True,
        )
    } if heir_user_id else {}
    given = 0
    for item in record.get("items") or []:
        collection, key = item.get("c"), item.get("id")
        if not collection or not key:
            continue
        if collection == _TEAMS:
            given += await _give_back_team(graph, org_id, heir_key, heir_user_id, item)
            continue
        doc = kbs.get(key) if collection == _APPS else await graph.get_document(key, collection, raise_on_error=True)
        held_by = heir_user_id if collection == _APPS else heir_key
        if not doc or doc.get("isDeleted") or doc.get("createdBy") != held_by or doc.get("updatedAtTimestamp") != item.get("at"):
            continue
        await _give_back_item(graph, user_key, heir_key, doc, item)
        given += 1
    return given


async def give_back_handover(
    graph: Any,  # noqa: ANN401 - IGraphDBProvider
    config_service: ConfigurationService,
    org_id: str,
    user_id: str,
    user_key: str,
) -> int:
    """A restored user gets back each recorded item the heir still holds unchanged; the record then goes. Returns how
    many came back."""
    record = await config_service.get_config(handover_key(org_id, user_id), use_cache=False, raise_on_error=True)
    if not isinstance(record, dict) or not record.get("heirKey"):
        return 0
    try:
        given = await _give_back_items(graph, org_id, user_key, record)
    finally:
        # Every collection of the record, given back now or by an earlier delivery that stopped before this.
        for item in record.get("items") or []:
            if item.get("c") == _APPS and item.get("id"):
                await notify_kb_records_changed(str(item["id"]), org_id)
        await notify_principals_changed(org_id, user_ids=[u for u in [record.get("heirUserId")] if u])
    await forget_handover(config_service, org_id, user_id)
    return given
