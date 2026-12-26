"""What a deleted user owned passes to an heir (an admin): knowledge bases, agents, agent templates and the teams that
have no other active owner.

Shares the user gave others stay: only the user's own OWNER edge moves. Each item is selected by "still created
by the user" and moves in one transaction, its creator with its owner's edges: a second run finds nothing, a crashed one
resumes, and an heir named in between never shares an item with one named before. Every call is on the graph interface,
so the same steps run on every graph store.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.services.cache.invalidation_hooks import notify_principals_changed
from app.services.graph_db.conditions import EdgeSpec
from app.utils.time_conversion import get_epoch_timestamp_in_ms

_APPS = CollectionNames.APPS.value
_USERS = CollectionNames.USERS.value
_TEAMS = CollectionNames.TEAMS.value
_PERMISSION = CollectionNames.PERMISSION.value
_MEMBERSHIP = CollectionNames.USER_APP_RELATION.value

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    # Gets every item about to move, before any moves: ``{"c": collection, "id": key, "at": updatedAtTimestamp it
    # gets, "set": the fields that give it back}``. For a team, "at" is on the heir's edge and "set" holds the role
    # the heir had there (None: not a member).
    RecordMoves = Callable[[list[dict[str, Any]]], Awaitable[None]]


class HeirNotFoundError(RuntimeError):
    """The heir has no graph user yet; the event is redelivered until it has one."""


class HeirNotActiveError(RuntimeError):
    """The heir was removed or switched off since they were chosen. This call moved nothing; an heir has to be chosen again."""


@dataclass
class TransferResult:
    heir_key: str = ""
    kbs: int = 0
    agents: int = 0
    deactivated_agents: int = 0
    templates: int = 0
    teams: int = 0


def _key(doc: dict[str, Any]) -> str | None:
    key = doc.get("id") or doc.get("_key")
    return str(key) if key else None


def _can_act(user: dict[str, Any]) -> bool:
    """Removal clears isActive; deactivation only sets isDisabled. A user without isActive counts as active."""
    return user.get("isActive") is not False and user.get("isDisabled") is not True


async def shared_keys(graph: Any, collection: str, docs: list[dict[str, Any]], user_key: str | None) -> set[str]:  # noqa: ANN401
    """Those of ``docs`` someone besides the user reaches: a permission edge from another user, a team, a group or the
    org. Without ``user_key`` every edge counts as someone else's, so an item is kept rather than deleted."""
    keys = [k for d in docs if (k := _key(d))]
    if not keys:
        return set()
    own = f"{_USERS}/{user_key}" if user_key else None
    found = await graph.edge_neighbors(collection, keys, match=EdgeSpec(_PERMISSION, "in"))
    return {k for k, others in found.items() if any(o != own for o in others)}


def runs_as_creator(agent: dict[str, Any]) -> bool:
    """A service agent with no bound service account searches as its creator (see ``api/routes/agent.py``)."""
    return bool(agent.get("isServiceAccount")) and not agent.get("serviceAccountUserId")


async def _move_owner_edge(tx_store: Any, user_key: str | None, heir_key: str, key: str, collection: str, **edge: Any) -> None:  # noqa: ANN401
    """The heir's edge becomes OWNER (created, or its role replaced); the user's edge goes."""
    now = get_epoch_timestamp_in_ms()
    await tx_store.batch_create_edges([{
        "from_id": heir_key, "from_collection": _USERS, "to_id": key, "to_collection": collection,
        "type": "USER", "role": "OWNER", "createdAtTimestamp": now, "updatedAtTimestamp": now, **edge,
    }], _PERMISSION)
    if user_key:
        await tx_store.batch_delete_edges(
            [{"from_id": user_key, "from_collection": _USERS, "to_id": key, "to_collection": collection}], _PERMISSION,
        )


async def _move_item(
    graph: Any, user_key: str | None, to_key: str, collection: str, key: str, update: dict[str, Any],  # noqa: ANN401
) -> None:
    """The item is the new owner's (``update`` names them as its creator), all of it or nothing."""

    async def write(tx_store: Any) -> None:  # noqa: ANN401
        txn = tx_store.txn
        # First: it locks the item.
        await graph.update_node(key, collection, update, txn)
        if collection != _APPS:
            await _move_owner_edge(tx_store, user_key, to_key, key, collection)
            return
        await _move_owner_edge(
            tx_store, user_key, to_key, key, _APPS,
            externalPermissionId="", lastUpdatedTimestampAtSource=update["updatedAtTimestamp"],
        )
        await tx_store.ensure_app_membership(to_key, _USERS, key, is_external=False)
        if user_key:
            # A restore makes them a member again of what comes back; what the heir keeps is not theirs to read.
            await drop_membership(graph, user_key, key, txn)

    await GraphDataStore(graph.logger, graph).execute_idempotent_in_transaction(write, explicit=True)


def from_elsewhere(membership: dict[str, Any]) -> bool:
    """Whether a source system or an outside invitation made this membership."""
    return membership.get("isExternalUser") is True or bool(membership.get("sourceUserId"))


async def drop_membership(graph: Any, user_key: str, app_id: str, transaction: str | None = None) -> None:  # noqa: ANN401
    """The user is no member of the collection any more, unless their membership came from elsewhere.
    A membership opens the whole collection by itself, and only its owner is given one: sharing writes a permission,
    which stays and opens it alone."""
    held = await graph.get_edge(user_key, _USERS, app_id, _APPS, _MEMBERSHIP, transaction, raise_on_error=True)
    if held is not None and not from_elsewhere(held):
        await graph.batch_delete_edges(
            [{"from_id": user_key, "from_collection": _USERS, "to_id": app_id, "to_collection": _APPS}], _MEMBERSHIP, transaction,
        )


def _member(edge: dict[str, Any]) -> str:
    """Who a team edge comes from, as ``collection/key``: the stores name the ends in either of two ways."""
    return edge.get("_from") or f"{edge.get('from_collection')}/{edge.get('from_id')}"


def team_edge(user_key: str, team_id: str, role: str, at: int, held: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "from_id": user_key, "from_collection": _USERS, "to_id": team_id, "to_collection": _TEAMS,
        "type": "USER", "role": role, "createdAtTimestamp": (held or {}).get("createdAtTimestamp") or at, "updatedAtTimestamp": at,
    }


async def lock_team(graph: Any, org_id: str, team_id: str, transaction: str) -> bool:  # noqa: ANN401
    """Writes the org's team first, as every edit of a team does: what this transaction then reads of its members
    cannot change under it. False: the org has no such team any more."""
    # The write itself asks for the organization: one that is not the team's, or a team that is gone, matches nothing.
    return bool(await graph.update_node_fields_if_match(
        team_id, _TEAMS, {"updatedAtTimestamp": get_epoch_timestamp_in_ms()}, {"orgId": org_id}, transaction,
    ))


async def active_team_owner(
    graph: Any, team_id: str, but: str, transaction: str | None = None,  # noqa: ANN401
) -> tuple[bool, dict[str, dict[str, Any]]]:
    """Whether an active user other than ``but`` owns the team, and the team's edges by who they come from."""
    edges = {
        _member(e): e
        for e in await graph.get_edges_to_node(f"{_TEAMS}/{team_id}", _PERMISSION, transaction, raise_on_error=True)
    }
    for member, edge in edges.items():
        collection, _, key = member.partition("/")
        if edge.get("role") != "OWNER" or collection != _USERS or key == but:
            continue
        owner = await graph.get_document(key, _USERS, transaction, raise_on_error=True)
        if owner and _can_act(owner):
            return True, edges
    return False, edges


async def _needs_heir(
    graph: Any, team_id: str, user_key: str, heir_key: str, transaction: str | None = None,  # noqa: ANN401
) -> tuple[bool, dict[str, Any] | None]:
    """Whether the heir is to become the team's owner, and the heir's edge to it (None: no member). An heir who owns
    it already, active or not, has nothing to get: a second run keeps the role the first one recorded."""
    owned, edges = await active_team_owner(graph, team_id, user_key, transaction)
    held = edges.get(f"{_USERS}/{heir_key}")
    return not owned and (held or {}).get("role") != "OWNER", held


async def _teams_left_without_owner(graph: Any, org_id: str, user_key: str, heir_key: str) -> list[tuple[str, dict[str, Any] | None]]:  # noqa: ANN401
    """The org's teams the user owns and no other active user does, each with the heir's edge to it.
    The "All" team is the org's own and has no owner to replace."""
    out: list[tuple[str, dict[str, Any] | None]] = []
    for row in await graph.get_user_team_roles(user_key, org_id):
        team_id = str(row["teamId"])
        if row.get("role") != "OWNER" or team_id == f"all_{org_id}":
            continue
        needed, held = await _needs_heir(graph, team_id, user_key, heir_key)
        if needed:
            out.append((team_id, held))
    return out


async def _give_team(
    graph: Any, org_id: str, team_id: str, user_key: str, heir_key: str, role: str | None, at: int,  # noqa: ANN401
) -> bool:
    """The heir becomes an owner of the team, if it still needs one. ``role`` is the heir's as recorded: when it
    changed since, nothing is written and the event is delivered again, which records the new one."""

    async def write(tx_store: Any) -> bool:  # noqa: ANN401
        txn = tx_store.txn
        if not await lock_team(graph, org_id, team_id, txn):
            return False
        needed, held = await _needs_heir(graph, team_id, user_key, heir_key, txn)
        if not needed:
            return False
        if (held or {}).get("role") != role:
            raise RuntimeError(f"the heir's role in team {team_id} changed during the hand-over")
        await tx_store.batch_create_edges([team_edge(heir_key, team_id, "OWNER", at, held)], _PERMISSION)
        return True

    return await GraphDataStore(graph.logger, graph).execute_idempotent_in_transaction(write, explicit=True)


def project_owners(payload: dict[str, Any]) -> dict[str, str]:
    """``project_owners`` of ``transfer_user_ownership``, as an event says it; none when an older sender wrote it."""
    return {str(c["id"]): str(c["ownerUserId"]) for c in payload.get("projectCollections") or [] if c.get("id") and c.get("ownerUserId")}


async def transfer_user_ownership(
    graph: Any,  # noqa: ANN401 - IGraphDBProvider
    org_id: str,
    *,
    user_key: str | None,
    user_id: str,
    heir_user_id: str,
    dry_run: bool = False,
    record: RecordMoves | None = None,
    only_shared: bool = False,
    also_to_inactive: Literal["everything", "project files"] | None = None,
    project_owners: dict[str, str] | None = None,
) -> TransferResult:
    """Moves the user's knowledge bases (created by ``user_id``), agents and templates (created by ``user_key``).
    Without ``user_key`` (no graph user is known) only the knowledge bases move. A team they alone owned gets the heir as
    an owner; their own edge to it stays, so a restore finds them in their teams. With ``only_shared`` (the admin chose
    to delete the user's data) only those someone else reaches move; the purge deletes the rest.

    Agents that would run as their creator are switched off on the way, so none starts running with the heir's
    rights until the heir turns it back on. With ``dry_run`` it only counts. ``record`` gets what is about to move
    before anything does, so a restore can give it back.

    An heir who can't use the account raises ``HeirNotActiveError`` before anything is recorded or moved: what they got
    would be out of everyone's reach, and go with their own purge. ``also_to_inactive`` names what such an heir gets all
    the same; an heir who can act gets everything. The project files stay from an heir who was removed: their own removal
    has passed the projects on to someone else by then. This is for files whose owner is not in ``project_owners``.

    ``project_owners`` names, by collection, who owns its project: it goes to them, who may be an earlier heir. While the
    project is still the user's own, it stays too.
    """
    heir = await graph.get_user_by_user_id(heir_user_id, raise_on_error=True, org_id=org_id)
    heir_key = _key(heir or {})
    if not heir_key:
        raise HeirNotFoundError(f"heir {heir_user_id} has no graph user")
    can_act = _can_act(heir)
    if not can_act and also_to_inactive is None:
        raise HeirNotActiveError(f"heir {heir_user_id} is removed or switched off")
    files_only = not can_act and also_to_inactive == "project files"
    result = TransferResult(heir_key=heir_key)
    project_owners = project_owners or {}

    kbs = await graph.get_nodes_by_filters(
        _APPS, {"orgId": org_id, "type": Connectors.KNOWLEDGE_BASE.value, "createdBy": user_id}, raise_on_error=True,
    )
    of_projects = [kb for kb in kbs if project_owners.get(_key(kb), user_id) != user_id]
    kbs = [kb for kb in kbs if _key(kb) not in project_owners]
    agents = await graph.get_nodes_by_filters(
        CollectionNames.AGENT_INSTANCES.value, {"createdBy": user_key}, raise_on_error=True,
    ) if user_key else []
    templates = await graph.get_nodes_by_filters(
        CollectionNames.AGENT_TEMPLATES.value, {"createdBy": user_key}, raise_on_error=True,
    ) if user_key else []
    if files_only:
        # Not ``of_projects``: those go to their project's owner, whoever the heir is.
        has_projects = heir.get("isActive") is not False
        kbs, agents, templates = [kb for kb in kbs if has_projects and kb.get("isHidden") is True], [], []
    if only_shared:
        kbs, agents, templates = [
            [d for d in docs if _key(d) in keep]
            for docs, keep in [
                (kbs, await shared_keys(graph, _APPS, kbs, user_key)),
                (agents, await shared_keys(graph, CollectionNames.AGENT_INSTANCES.value, agents, user_key)),
                (templates, await shared_keys(graph, CollectionNames.AGENT_TEMPLATES.value, templates, user_key)),
            ]
        ]
    # Whatever the admin chose for the data: a team is its members', and someone has to be able to manage it.
    teams = await _teams_left_without_owner(graph, org_id, user_key, heir_key) if user_key and not files_only else []
    if dry_run:
        result.teams = len(teams)
        result.kbs, result.agents, result.templates = len(kbs) + len(of_projects), len(agents), len(templates)
        result.deactivated_agents = sum(1 for a in agents if runs_as_creator(a))
        return result

    user = (await graph.get_document(user_key, _USERS, raise_on_error=True) if user_key else None) or {}
    default_kb = user.get("defaultKnowledgeBaseId")
    now = get_epoch_timestamp_in_ms()
    # (collection, key, the item before, its update), planned first so ``record`` sees them all before any moves.
    planned: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []
    # Who gets a collection that does not go to the heir: (user id, graph key), by collection.
    others: dict[str, tuple[str, str]] = {}
    not_found: set[str] = set()
    for kb in of_projects:
        key = _key(kb)
        owner_id = project_owners[key]
        # Also when their account is switched off or removed: the project is still theirs, and moves with their own removal.
        owner_key = _key(await graph.get_user_by_user_id(owner_id, raise_on_error=True, org_id=org_id) or {})
        if not owner_key:
            not_found.add(owner_id)
            continue
        others[key] = (owner_id, owner_key)
        planned.append((_APPS, key, kb, {"createdBy": owner_id, "updatedAtTimestamp": now}))
    for kb in kbs:
        key = _key(kb)
        if not key:
            continue
        update: dict[str, Any] = {"createdBy": heir_user_id, "updatedAtTimestamp": now}
        # The user's default stays a visible knowledge base of the heir, named after its old owner, instead of a
        # second hidden default.
        if key == default_kb or kb.get("hideConnector"):
            update["hideConnector"] = False
            update["name"] = f"{kb.get('name') or 'Private'} ({user.get('email') or user_id})"
        planned.append((_APPS, key, kb, update))
    for collection, docs in (
        (CollectionNames.AGENT_INSTANCES.value, agents),
        (CollectionNames.AGENT_TEMPLATES.value, templates),
    ):
        for doc in docs:
            key = _key(doc)
            if not key:
                continue
            update = {"createdBy": heir_key, "updatedAtTimestamp": now}
            if collection == CollectionNames.AGENT_INSTANCES.value and runs_as_creator(doc) and doc.get("isActive") is not False:
                update["isActive"] = False
            planned.append((collection, key, doc, update))
    if record is not None and (planned or teams):
        await record([
            # An absent isActive reads as active; other absent fields stay as the hand-over left them.
            {"c": c, "id": key, "at": now, "set": {
                f: v for f in update if f != "updatedAtTimestamp"
                if (v := doc.get(f, True if f == "isActive" else None)) is not None
            },
                # What a collection is called from now on: a restore knows by it whether the heir changed it.
                **({"name": update.get("name", doc.get("name"))} if c == _APPS else {}),
                **({"heirUserId": others[key][0], "heirKey": others[key][1]} if c == _APPS and key in others else {})}
            for c, key, doc, update in planned
        ] + [
            {"c": _TEAMS, "id": team_id, "at": now, "set": {"role": (held or {}).get("role")}} for team_id, held in teams
        ])

    for team_id, held in teams:
        if not await _give_team(graph, org_id, team_id, user_key, heir_key, (held or {}).get("role"), now):
            continue
        result.teams += 1
        await notify_principals_changed(org_id, user_ids=[heir_user_id])  # what is shared with a team is the heir's to read now

    for collection, key, _doc, update in planned:
        to_key = others[key][1] if collection == _APPS and key in others else heir_key
        await _move_item(graph, user_key, to_key, collection, key, update)
        if collection == _APPS:
            result.kbs += 1
        elif collection == CollectionNames.AGENT_INSTANCES.value:
            result.agents += 1
            result.deactivated_agents += "isActive" in update
        else:
            result.templates += 1
    if not_found:
        # Not to the heir instead: the files stay until the event is delivered again.
        raise HeirNotFoundError(f"project owner(s) {sorted(not_found)} have no graph user")
    return result
