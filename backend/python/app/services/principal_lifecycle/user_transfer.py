"""What a deleted user owned passes to an heir (an admin): knowledge bases, agents and agent templates.

Shares the user gave others stay: only the user's own OWNER edge moves. Each item is selected by "still created
by the user" and its creator is rewritten last, so a second run finds nothing and a crashed one resumes. Every call
is on the graph interface, so the same steps run on every graph store.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames, Connectors
from app.services.graph_db.conditions import EdgeSpec
from app.utils.time_conversion import get_epoch_timestamp_in_ms

_APPS = CollectionNames.APPS.value
_USERS = CollectionNames.USERS.value
_PERMISSION = CollectionNames.PERMISSION.value

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    # Gets every item about to move, before any moves: ``{"c": collection, "id": key, "at": updatedAtTimestamp it
    # gets, "set": the fields that give it back}``.
    RecordMoves = Callable[[list[dict[str, Any]]], Awaitable[None]]


class HeirNotFoundError(RuntimeError):
    """The heir has no graph user yet; the event is redelivered until it has one."""


@dataclass
class TransferResult:
    heir_key: str = ""
    kbs: int = 0
    agents: int = 0
    deactivated_agents: int = 0
    templates: int = 0


def _key(doc: dict[str, Any]) -> str | None:
    key = doc.get("id") or doc.get("_key")
    return str(key) if key else None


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


async def _move_owner_edge(
    graph: Any, user_key: str | None, heir_key: str, key: str, collection: str, *, left_role: str | None = None, **edge: Any,  # noqa: ANN401
) -> None:
    """The heir's edge becomes OWNER (created, or its role replaced); the user's edge goes, or falls back to
    ``left_role``."""
    now = get_epoch_timestamp_in_ms()
    await graph.batch_create_edges([{
        "from_id": holder, "from_collection": _USERS, "to_id": key, "to_collection": collection,
        "type": "USER", "role": role, "createdAtTimestamp": now, "updatedAtTimestamp": now, **edge,
    } for holder, role in ((heir_key, "OWNER"), (user_key, left_role)) if holder and role], _PERMISSION)
    if user_key and not left_role:
        await graph.batch_delete_edges(
            [{"from_id": user_key, "from_collection": _USERS, "to_id": key, "to_collection": collection}], _PERMISSION,
        )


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
) -> TransferResult:
    """Moves the user's knowledge bases (created by ``user_id``), agents and templates (created by ``user_key``).
    Without ``user_key`` (no graph user is known) only the knowledge bases move. With ``only_shared`` (the admin chose
    to delete the user's data) only those someone else reaches move; the purge deletes the rest.

    Agents that would run as their creator are switched off on the way, so none starts running with the heir's
    rights until the heir turns it back on. With ``dry_run`` it only counts. ``record`` gets what is about to move
    before anything does, so a restore can give it back.
    """
    heir = await graph.get_user_by_user_id(heir_user_id, raise_on_error=True, org_id=org_id)
    heir_key = _key(heir or {})
    if not heir_key:
        raise HeirNotFoundError(f"heir {heir_user_id} has no graph user")
    result = TransferResult(heir_key=heir_key)

    kbs = await graph.get_nodes_by_filters(
        _APPS, {"orgId": org_id, "type": Connectors.KNOWLEDGE_BASE.value, "createdBy": user_id}, raise_on_error=True,
    )
    agents = await graph.get_nodes_by_filters(
        CollectionNames.AGENT_INSTANCES.value, {"createdBy": user_key}, raise_on_error=True,
    ) if user_key else []
    templates = await graph.get_nodes_by_filters(
        CollectionNames.AGENT_TEMPLATES.value, {"createdBy": user_key}, raise_on_error=True,
    ) if user_key else []
    if only_shared:
        kbs, agents, templates = [
            [d for d in docs if _key(d) in keep]
            for docs, keep in [
                (kbs, await shared_keys(graph, _APPS, kbs, user_key)),
                (agents, await shared_keys(graph, CollectionNames.AGENT_INSTANCES.value, agents, user_key)),
                (templates, await shared_keys(graph, CollectionNames.AGENT_TEMPLATES.value, templates, user_key)),
            ]
        ]
    if dry_run:
        result.kbs, result.agents, result.templates = len(kbs), len(agents), len(templates)
        result.deactivated_agents = sum(1 for a in agents if runs_as_creator(a))
        return result

    user = (await graph.get_document(user_key, _USERS, raise_on_error=True) if user_key else None) or {}
    default_kb = user.get("defaultKnowledgeBaseId")
    now = get_epoch_timestamp_in_ms()
    # (collection, key, the item before, its update), planned first so ``record`` sees them all before any moves.
    planned: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []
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
    if record is not None and planned:
        await record([
            # An absent isActive reads as active; other absent fields stay as the hand-over left them.
            {"c": c, "id": key, "at": now, **({"name": update.get("name", doc.get("name"))} if c == _APPS else {}), "set": {
                f: v for f in update if f != "updatedAtTimestamp"
                if (v := doc.get(f, True if f == "isActive" else None)) is not None
            }}
            for c, key, doc, update in planned
        ])

    for collection, key, _doc, update in planned:
        if collection == _APPS:
            await _move_owner_edge(
                graph, user_key, heir_key, key, _APPS, externalPermissionId="", lastUpdatedTimestampAtSource=now,
            )
            await graph.ensure_app_membership(heir_key, _USERS, key, is_external=False)
            if user_key:
                # Left behind, it would let the person read the collection again once they are restored.
                await graph.batch_delete_edges(
                    [{"from_id": user_key, "from_collection": _USERS, "to_id": key, "to_collection": _APPS}],
                    CollectionNames.USER_APP_RELATION.value,
                )
            result.kbs += 1
        else:
            await _move_owner_edge(graph, user_key, heir_key, key, collection)
            if collection == CollectionNames.AGENT_INSTANCES.value:
                result.agents += 1
                result.deactivated_agents += "isActive" in update
            else:
                result.templates += 1
        await graph.update_node(key, collection, update)
    return result
