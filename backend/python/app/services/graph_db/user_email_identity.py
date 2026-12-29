"""Classify graph users that share an email after a verified profile change."""

from __future__ import annotations

import functools
import re
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid5

from app.config.constants.arangodb import CollectionNames
from app.utils.error_class import error_text

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

# A new login user's graph node is keyed by (org, userId), not by a random id, so every writer of one user (the
# userAdded event, a redelivery of it, the user's own first requests, any number of workers) upserts the same node:
# the store's unique key on the id makes them converge. (A default knowledge base is not keyed this way: its key
# would come back after a delete, and cleanup queued for the deleted one would reach the new one.)
_LOGIN_USER_NAMESPACE = UUID("6f1c1d2e-5a0b-4f7e-9c3d-2b8e4a6f0c11")


def login_user_key(org_id: str, user_id: str) -> str:
    return str(uuid5(_LOGIN_USER_NAMESPACE, f"{org_id}:{user_id}"))


_MONGO_OBJECT_ID = re.compile(r"^[a-fA-F0-9]{24}$")

STUB_EDGE_COLLECTIONS = (
    CollectionNames.PERMISSION.value,
    CollectionNames.BELONGS_TO.value,
    CollectionNames.USER_APP_RELATION.value,
    CollectionNames.USER_DRIVE_RELATION.value,
    CollectionNames.AUTHENTICATED_AS.value,
    CollectionNames.ENTITY_RELATIONS.value,
)

# One AUTHENTICATED_AS edge exists per connector, so connectorId is part of the
# edge's identity: two connectors linking the same two users must both survive.
# ENTITY_RELATIONS holds CREATED_BY / ASSIGNED_TO / REPORTED_BY on the same
# record/user pair, so edgeType must be part of the identity as well.
STUB_EDGE_IDENTITY_FIELDS: dict[str, tuple[str, ...]] = {
    CollectionNames.AUTHENTICATED_AS.value: ("connectorId",),
    CollectionNames.ENTITY_RELATIONS.value: ("edgeType",),
}

# When the stub and the login already hold a PERMISSION to the same node, the
# stronger role is kept; roles not listed rank lowest.
PERMISSION_ROLE_RANK: dict[str, int] = {
    "OWNER": 6,
    "ADMIN": 5,
    "ORGANIZER": 5,
    "EDITOR": 4,
    "FILEORGANIZER": 4,
    "WRITER": 3,
    "COMMENTER": 2,
    "READER": 1,
}

VERIFIED_EMAIL_WRITE_COLLECTIONS = (
    CollectionNames.USERS.value,
    *STUB_EDGE_COLLECTIONS,
)


class GraphUserEmailConflictError(Exception):
    """Another real login graph user already owns this email."""

    def __init__(self, message: str, *, conflicting_user_id: str | None = None) -> None:
        super().__init__(message)
        self.conflicting_user_id = conflicting_user_id


class EmailPeerChangedError(RuntimeError):
    """Another graph user of the address changed between the read and the write; nothing was merged."""


def reads_changed_peers_again(
    apply: Callable[[Any, str, str, str], Awaitable[dict | None]],
) -> Callable[[Any, str, str, str], Awaitable[dict | None]]:
    """For a store's ``apply_verified_user_email``: users of the address that changed meanwhile are read and judged once
    more. When they change again it is a conflict: the address is not written while its holder is not known. A store that
    reports the other writer as a write conflict means the same."""

    def changed_meanwhile(self: Any, error: Exception) -> bool:  # noqa: ANN401
        return isinstance(error, EmailPeerChangedError) or self.is_write_conflict(error)

    @functools.wraps(apply)
    async def wrapped(self: Any, user_id: str, org_id: str, email: str) -> dict | None:  # noqa: ANN401
        try:
            return await apply(self, user_id, org_id, email)
        except Exception as e:
            if not changed_meanwhile(self, e):
                raise
            self.logger.info("Another graph user of the address of user %s changed meanwhile; reading them again", user_id)
        try:
            return await apply(self, user_id, org_id, email)
        except Exception as e:
            if not changed_meanwhile(self, e):
                raise
            raise GraphUserEmailConflictError("Another graph user of the address keeps changing") from e

    return wrapped


def graph_user_key(user: dict) -> str | None:
    key = user.get("id") or user.get("_key")
    return str(key) if key else None


async def connector_ids_of_users(provider, user_keys: list[str], *, transaction: str | None = None) -> list[str]:
    """Connectors the given graph users belong to, read before they are merged away.

    Best-effort: the result only drives cache invalidation, so a lookup failure
    must not fail the email change. ``transaction``: the caller's open one, read
    in it instead of on a second connection.
    """
    connector_ids: set[str] = set()
    for user_key in user_keys:
        try:
            apps = await provider.get_user_apps(user_key, **({"transaction": transaction} if transaction else {}))
        except Exception as e:
            provider.logger.warning("Could not list connectors of graph user %s: %s", user_key, error_text(e))
            continue
        for app in apps or []:
            connector_id = app.get("id") or app.get("_key")
            if connector_id:
                connector_ids.add(str(connector_id))
    return sorted(connector_ids)


def classify_email_peer(keep_user_id: str, keep_key: str, peer: dict) -> str:
    """Return 'self', 'stub', or 'login' for a graph user that shares an email."""
    peer_key = graph_user_key(peer)
    if peer_key and peer_key == keep_key:
        return "self"
    peer_uid = str(peer.get("userId") or "").strip()
    if peer_uid and peer_uid == keep_user_id:
        return "self"
    # Connector stubs are created inactive and carry the source account id as
    # userId, which for older Atlassian accounts is also 24 hex characters.
    # Real logins are always written active, so only an explicit False clears it.
    if peer_uid and _MONGO_OBJECT_ID.fullmatch(peer_uid) and peer.get("isActive") is not False:
        return "login"
    return "stub"


def released_address(user_id: str) -> str:
    """The address of an account that gave up its own; Node's ``releasedAddress`` writes the same."""
    return f"removed+{user_id}@removed.invalid"


async def is_account_node(provider: IGraphDBProvider, org_id: str, node: dict, transaction: str | None = None) -> bool:
    """Whether a graph user is, or was, someone's account, and so is never handed to another account of its address.

    A connector's stub never carries these marks. Nodes older than all of them still hold the membership of the
    org's "All" team that every account gets. A grant that a custom source gave by address is such a mark too: only an
    account's node gets one, and it is not for whoever has the address next.
    """
    from app.services.graph_db.push_rows import push_rows_for

    key, user_id = graph_user_key(node), str(node.get("userId") or "")
    if not key or not user_id:
        return False
    if (
        node.get("kind")
        or node.get("connectorStub") is False
        or node.get("defaultKnowledgeBaseId")
        or key == login_user_key(org_id, user_id)
    ):
        return True
    if await provider.get_edge(
        key, CollectionNames.USERS.value, f"all_{org_id}", CollectionNames.TEAMS.value,
        CollectionNames.PERMISSION.value, transaction, raise_on_error=True,
    ) is not None:
        return True
    return bool(await push_rows_for(provider).page_grants(org_id, CollectionNames.USERS.value, key, "", 1, tx=transaction))


async def split_stub_peers(
    provider: IGraphDBProvider, org_id: str, peers: list[dict], transaction: str | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Of the peers ``classify_email_peer`` calls stubs: the keys to merge, and the removed accounts among them, which
    keep what they had and only give up the address (key -> the address they get)."""
    stubs: list[str] = []
    released: dict[str, str] = {}
    for peer in peers:
        key = graph_user_key(peer)
        if not key:
            continue
        if await is_account_node(provider, org_id, peer, transaction):
            released[key] = released_address(str(peer["userId"]))
        else:
            stubs.append(key)
    return stubs, released


async def lock_stub(provider: IGraphDBProvider, org_id: str, stub_key: str, transaction: str) -> None:
    """Locks a stub that is about to be merged away and refuses it when a custom source has given it a grant since it was
    chosen: the grant would be lost, and its push was answered as applied. Asked again, the stub counts as an account."""
    from app.services.graph_db.push_rows import push_rows_for

    users = CollectionNames.USERS.value
    await provider.lock_nodes(users, [stub_key], transaction)
    if await push_rows_for(provider).page_grants(org_id, users, stub_key, "", 1, tx=transaction):
        raise RuntimeError("A user node got a grant while it was being merged; nothing was changed")


async def release_addresses(
    provider: IGraphDBProvider, peers: list[dict], released: dict[str, str], transaction: str | None = None,
) -> None:
    """Writes the addresses ``split_stub_peers`` gave out, each only while the account still is as ``peers`` was read: one
    restored or given another address meanwhile keeps its own, and the caller's transaction fails (``reads_changed_peers_again``)."""
    for peer in peers:
        key = graph_user_key(peer)
        if key in released and not await provider.update_node_fields_if_match(
            key, CollectionNames.USERS.value, {"email": released[key]},
            {field: peer.get(field) for field in ("email", "isActive")}, transaction,
        ):
            raise EmailPeerChangedError(f"graph user {key} changed while its address was given up")
