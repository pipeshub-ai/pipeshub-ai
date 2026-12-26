"""What a user's delete passed to the heir (knowledge bases, agents, templates, personal skills, teams), kept
until the user's purge, so a restore inside the grace window gives back what the heir has not changed since.

Recorded before anything moves and merged across redeliveries; an item is given back while it still names the heir as
its creator and is unchanged: a collection by its name, as a start or a sync of the service also saves it, anything else
by the version it got at the hand-over. The collection of a project comes back with the project, and only then. Each item
goes back in one transaction, so a crashed give-back resumes. One that cannot be given back holds up no other: the record
stays until nothing is left to do, so the next delivery, the next restore or the operator command goes on with it.

The heir keeps only the access they had before: the hand-over's own edges are taken back, and what they replaced is
put back. A role the heir was given in between stays.

A project's hidden file collection comes back only when the last restore named it as the person's: the hand-over goes by
who created a collection, and may be recorded after the restore was asked for.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.configuration_service import NO_CHANGE, ConfigConflict
from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.core.org_context import org_of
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
    from collections.abc import Awaitable, Callable, Collection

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

# How often an item that keeps changing is read again before it is left for the next delivery.
_TRIES = 3


class ItemChanged(RuntimeError):
    """The item was changed between the read and the write that gives it back."""


def handover_key(org_id: str, user_id: str) -> str:
    return f"{HANDOVER_DIRECTORY}{org_id}/{user_id}"


async def _heir_before(graph: Any, heir_key: str, item: dict[str, Any]) -> dict[str, Any]:  # noqa: ANN401
    """The role the heir has on an item before it moves to them ("heirRole", None: none)."""
    held = await graph.get_edge(heir_key, _USERS, item["id"], item["c"], _PERMISSION, raise_on_error=True)
    return {"heirRole": (held or {}).get("role")}


def _merged(item: dict[str, Any], first: dict[str, Any] | None) -> dict[str, Any]:
    """``item`` as recorded again, for the same heir as ``first``. The delivery that stored ``first`` may have moved it
    already: an heir who is its owner by now is so by the hand-over, and ``first`` tells what they had. Any other role is
    what they have now."""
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
    """Adds ``items`` to the user's record, each with what the heir already holds on it. An item that goes to someone else
    names them ("heirUserId", "heirKey"), and so does, from then on, each item of an heir before this one: they still hold
    it. Raises when a store refuses, so nothing moves unrecorded."""
    key = handover_key(org_id, user_id)

    def of_heir(item: dict[str, Any]) -> tuple[Any, Any, str]:
        return item.get("c"), item.get("id"), item.get("heirKey") or heir_key

    # An item moves again only after it came back, so its new entry takes the place of the old one. The heirs of a team
    # own it side by side: each gives it back.
    replaced = {(i["c"], i["id"]) for i in items if i["c"] != _TEAMS}

    # A team's role is read under its own lock and comes with the item.
    items = [i if i["c"] == _TEAMS else {**i, **await _heir_before(graph, i.get("heirKey") or heir_key, i)} for i in items]

    def add(current: Any) -> dict[str, Any]:  # noqa: ANN401
        # Merged into the record as stored, so a hand-over recorded meanwhile keeps its items.
        kept = current.get("items") or [] if isinstance(current, dict) else []
        if kept and current.get("heirKey") != heir_key:
            before = {f: current.get(f) for f in ("heirUserId", "heirKey")}
            kept = [i if i.get("heirKey") else {**i, **before} for i in kept]
        first = {of_heir(i): i for i in kept}
        again = {of_heir(i) for i in items}
        return {
            "heirUserId": heir_user_id,
            "heirKey": heir_key,
            **({_THEIRS: current[_THEIRS]} if isinstance(current, dict) and _THEIRS in current else {}),
            "items": [i for i in kept if (i.get("c"), i.get("id")) not in replaced and of_heir(i) not in again]
            + [_merged(i, first.get(of_heir(i))) for i in items],
        }

    try:
        stored = await config_service.update_config(key, add, keep_in_cache=False)
    except (ConnectionError, ConfigConflict) as e:
        raise RuntimeError(f"the hand-over record of user {user_id} was not stored") from e
    if not stored:
        raise RuntimeError(f"the hand-over record of user {user_id} was not stored")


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


async def collections_to_follow(
    graph: Any, config_service: ConfigurationService, org_id: str, user_id: str, project_owners: dict[str, str],  # noqa: ANN401
) -> list[tuple[dict[str, Any], dict[str, Any], str, str]]:
    """What ``follow_projects`` takes back: (the recorded item, its collection now, the heir's user id, their graph key)."""
    record = await config_service.get_config(handover_key(org_id, user_id), use_cache=False, raise_on_error=True) if project_owners else None
    found = []
    for item in (record or {}).get("items") or []:
        key = str(item.get("id"))
        heir_user_id, heir_key = item.get("heirUserId") or record.get("heirUserId"), item.get("heirKey") or record.get("heirKey")
        if item.get("c") != _APPS or project_owners.get(key, heir_user_id) == heir_user_id:
            continue
        kb = await graph.get_document(key, _APPS, raise_on_error=True) or {}
        if org_of(kb) != org_id or kb.get("createdBy") != heir_user_id or kb.get("isDeleted"):
            continue
        found.append((item, kb, heir_user_id, heir_key))
    return found


async def follow_projects(
    graph: Any, config_service: ConfigurationService, org_id: str, user_id: str, user_key: str,  # noqa: ANN401
    project_owners: dict[str, str],
) -> None:
    """Before a hand-over: the recorded files of a project that is not with the heir who got them any more are the user's
    again, for the hand-over to pass them to the project's owner (``project_owners``). That heir keeps the access they had
    before, except an ownership. One changed meanwhile raises, so the event is delivered again."""
    for item, kb, heir_user_id, heir_key in await collections_to_follow(graph, config_service, org_id, user_id, project_owners):
        key = str(item["id"])
        # A project has one owner: an earlier OWNER is one left over, as in a give-back.
        role = item.get("heirRole")
        await give_back_item(graph, user_key, heir_key, kb, {**item, "heirRole": None if role == "OWNER" else role})
        await notify_kb_records_changed(key, org_id)
        await notify_principals_changed(org_id, user_ids=[heir_user_id])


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
    """The item is the user's again, and the heir has the role on it they had before the hand-over ("heirRole"), in place
    of the ownership they hold now. An heir without a permission on it gets none: it may have been taken away since that
    role was read. Returns what was written to the item."""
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
        # First: it locks the item, and refuses one that changed since it was read.
        if not await graph.update_node_fields_if_match(key, collection, update, unchanged, txn):
            raise ItemChanged(f"{collection}/{key} changed while it was given back")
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


class _GiveBack:
    """What one give-back did: ``given`` came back, ``failed`` could not be. Both name an item as "collection/id"."""

    def __init__(self) -> None:
        self.given: set[str] = set()
        self.failed: dict[str, Exception] = {}

    async def item(self, name: str, give: Callable[[bool], Awaitable[bool]]) -> None:
        """Runs ``give``, again when the item changed under it: ``give(True)`` reads it anew and decides anew."""
        for attempt in range(_TRIES):
            try:
                if await give(attempt > 0):
                    self.given.add(name)
            except ItemChanged as e:
                if attempt + 1 < _TRIES:
                    continue
                self.failed[name] = e
            except Exception as e:  # raised by the caller once the others are done
                self.failed[name] = e
            return


async def _give_back_items(
    graph: Any, org_id: str, user_id: str, user_key: str, record: dict[str, Any], returned: dict[str, str | None],  # noqa: ANN401
    done: _GiveBack, *, returned_by: str | None, projects_to_follow: bool, unnamed: bool,
) -> list[dict[str, Any]]:
    """Returns the items that wait for their project. ``returned_by``: whose roles ``returned`` tells."""
    heirs = {i.get("heirUserId") or record.get("heirUserId") for i in record.get("items") or []} - {None}
    theirs = record.get(_THEIRS)

    async def held_by_heir() -> dict[str, dict[str, Any]]:
        # Asked for by organization, as the hand-over does: a record cannot reach another organization's collection.
        return {
            str(kb.get("id") or kb.get("_key")): kb for heir in sorted(heirs) for kb in await graph.get_nodes_by_filters(
                _APPS, {"orgId": org_id, "type": Connectors.KNOWLEDGE_BASE.value, "createdBy": heir}, raise_on_error=True,
            )
        }

    kbs = await held_by_heir()
    waiting: list[dict[str, Any]] = []

    async def give(item: dict[str, Any], *, again: bool) -> bool:
        nonlocal kbs
        collection, key = item["c"], item["id"]
        heir_key, heir_user_id = str(item.get("heirKey") or record["heirKey"]), item.get("heirUserId") or record.get("heirUserId")
        if collection == _TEAMS:
            return await _give_back_team(graph, org_id, heir_key, heir_user_id, item)
        if again and collection == _APPS:
            kbs = await held_by_heir()
        doc = kbs.get(key) if collection == _APPS else await graph.get_document(key, collection, raise_on_error=True)
        held_by = heir_user_id if collection == _APPS else heir_key
        of_project = collection == _APPS and key in returned
        if projects_to_follow and not of_project and collection == _APPS and doc and doc.get("isHidden"):
            waiting.append(item)
            return False
        if (
            not doc or doc.get("isDeleted") or doc.get("createdBy") != held_by
            or not (of_project or _left_alone(doc, item))
            # A project's collection follows the project: the person may only have created it for someone else's.
            or (
                collection == _APPS and not of_project and doc.get("isHidden")
                and (not unnamed or (theirs is not None and key not in theirs))
            )
        ):
            if collection == _APPS and not of_project:
                await _leave_to_its_owner(graph, org_id, user_id, user_key, key)
            return False
        if of_project:
            # What the project gives the heir now decides whether they keep any; the role they had before, which one: a
            # viewer who edits through a team. A project has one owner: another OWNER is an older one left over.
            role, before = returned[key], item.get("heirRole")
            before = None if before == "OWNER" else before
            # The role is that of the project's heir. Someone else who holds the files has only what they had before.
            if heir_user_id != returned_by or (role and before):
                role = before
            item = {**item, "heirRole": role}
        await give_back_item(graph, user_key, heir_key, doc, item)
        return True

    for item in record.get("items") or []:
        if item.get("c") and item.get("id"):
            await done.item(f"{item['c']}/{item['id']}", lambda again, item=item: give(item, again=again))
    return waiting


async def _give_back_project_collections(
    graph: Any, org_id: str, user_id: str, user_key: str, heir_user_id: str, returned: dict[str, str | None],  # noqa: ANN401
    done: _GiveBack,
) -> None:
    """The hidden collections of the projects that came back and that no record names: made, or shared with the heir as
    the project's owner, while the project was theirs. Only what the heir still holds comes back."""
    heir = await graph.get_user_by_user_id(heir_user_id, raise_on_error=True, org_id=org_id) or {}
    heir_key = str(heir.get("id") or heir.get("_key") or "")
    if not heir_key:
        graph.logger.warning("The heir has no graph user; the project collections stay", extra={"target_user_id": heir_user_id})
        return

    async def hidden() -> dict[str, dict[str, Any]]:
        # By organization: an id of another organization's collection is not among them.
        return {
            str(kb.get("id") or kb.get("_key")): kb for kb in await graph.get_nodes_by_filters(
                _APPS, {"orgId": org_id, "type": Connectors.KNOWLEDGE_BASE.value, "isHidden": True}, raise_on_error=True,
            )
        }

    kbs = await hidden()

    async def give(key: str, *, again: bool) -> bool:
        nonlocal kbs
        if again:
            kbs = await hidden()
        kb = kbs.get(key)
        if not kb or kb.get("isDeleted"):
            return False
        of_heir = await graph.get_edge(heir_key, _USERS, key, _APPS, _PERMISSION, raise_on_error=True) or {}
        if kb.get("createdBy") != heir_user_id and of_heir.get("role") != "OWNER":
            # Given back by an earlier delivery, or someone else's by now.
            await _leave_to_its_owner(graph, org_id, user_id, user_key, key)
            return False
        # One an editor created, as older ones were, stays created by them.
        creator = {"createdBy": user_id} if kb.get("createdBy") == heir_user_id else {}
        await give_back_item(
            graph, user_key, heir_key, kb,
            {"c": _APPS, "id": key, "heirRole": returned[key], "set": creator},
        )
        return True

    for key in returned:
        await done.item(f"{_APPS}/{key}", lambda again, key=key: give(key, again=again))


async def _keep_only(
    config_service: ConfigurationService, key: str, items: list[dict[str, Any]], read: list[dict[str, Any]],
) -> None:
    """Of the items the record had when it was ``read``, it now names only ``items``; what another removal recorded
    meanwhile stays. A record that is gone meanwhile is not written again."""
    ids = {(i["c"], i["id"]) for i in items}

    def only(current: Any) -> Any:  # noqa: ANN401
        if not isinstance(current, dict):
            return NO_CHANGE
        kept = [i for i in current.get("items") or [] if (i.get("c"), i.get("id")) in ids or i not in read]
        return {**current, "items": kept}

    await config_service.update_config(key, only, keep_in_cache=False)


def returned_collections(payload: dict[str, Any]) -> dict[str, str | None] | None:
    """``returned`` of ``give_back_handover``, as a userAdded event says it. None: the event has no list."""
    named = payload.get("returnedCollections")
    return None if named is None else {c["id"]: c.get("heirRole") for c in named if c.get("id")}


async def give_back_handover(
    graph: Any,  # noqa: ANN401 - IGraphDBProvider
    config_service: ConfigurationService,
    org_id: str,
    user_id: str,
    user_key: str,
    *,
    heir_user_id: str | None = None,
    returned: dict[str, str | None] | None = None,
    projects_to_follow: bool = False,
) -> int:
    """A restored user gets back each recorded item the heir still holds unchanged; the record then goes. ``returned``
    names the collections of the projects that came back from ``heir_user_id``, each with the role the heir has there as
    a member of the project (None: they are none); those come back while the heir holds them, whatever they are called.
    A project's collection it does not name stays. Without ``returned`` nothing is known of the projects, as with an API
    service of the version before: their recorded collections then come back like any other.
    ``projects_to_follow``: the projects did not come back yet, so what the record says of their collections stays for the
    event that names them. Raises when something could not be given back, once everything else is; the record then stays.
    Returns how many came back."""
    unnamed = returned is None and not projects_to_follow
    returned = returned if returned and heir_user_id else {}
    record = await config_service.get_config(handover_key(org_id, user_id), use_cache=False, raise_on_error=True)
    # Which project file collections are the person's, by the last restore; None: restored by a Node API that doesn't say.
    theirs = record.get(_THEIRS) if isinstance(record, dict) else None
    if not isinstance(record, dict) or not record.get("heirKey"):
        record = {}
    if not record and not returned:
        return 0
    done, waiting = _GiveBack(), []
    try:
        if record:
            waiting = await _give_back_items(
                graph, org_id, user_id, user_key, record, returned, done, returned_by=heir_user_id,
                projects_to_follow=projects_to_follow, unnamed=unnamed,
            )
        rest = {k: role for k, role in returned.items() if f"{_APPS}/{k}" not in done.given | done.failed.keys()}
        if rest and heir_user_id:
            await _give_back_project_collections(graph, org_id, user_id, user_key, heir_user_id, rest, done)
    finally:
        # Every collection concerned, given back now or by an earlier delivery that stopped before this.
        for key in {str(i["id"]) for i in record.get("items") or [] if i.get("c") == _APPS and i.get("id")} | set(returned):
            await notify_kb_records_changed(key, org_id)
        heirs = {i.get("heirUserId") for i in record.get("items") or []}
        await notify_principals_changed(org_id, user_ids=sorted({u for u in (user_id, heir_user_id, record.get("heirUserId"), *heirs) if u}))
    if done.failed:
        graph.logger.error(
            "Not everything was given back to the restored user", extra={"target_user_id": user_id, "items": sorted(done.failed)},
        )
        raise next(iter(done.failed.values()))
    if waiting:
        await _keep_only(config_service, handover_key(org_id, user_id), waiting, record.get("items") or [])
    elif record and theirs is None:
        await forget_handover(config_service, org_id, user_id)
    elif record:
        def left_over(current: Any) -> Any:  # noqa: ANN401
            # A record that went meanwhile (the user was erased) stays gone.
            if not isinstance(current, dict) or _THEIRS not in current:
                return NO_CHANGE
            # What another removal recorded meanwhile is for the next restore.
            left = [i for i in current.get("items") or [] if i not in (record.get("items") or [])]
            return {**current, "items": left} if left else {_THEIRS: current[_THEIRS]}

        await config_service.update_config(handover_key(org_id, user_id), left_over, keep_in_cache=False)
    return len(done.given)
