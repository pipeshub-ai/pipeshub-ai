"""Per-user access: each user connects their own source account to a team connector.

A team connector in per-user mode shows each user only what the source returns to that user's
own credential. The admin's credential identifies the workspace and never grants anyone anything.
Each connection is kept next to the connector's config, one key per user, and is deleted with
the connector.
"""
from __future__ import annotations

import hashlib
import logging
import secrets
import unicodedata
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.config.configuration_service import (
    NO_CHANGE,
    ConfigurationService,
    delete_config_confirmed,
)
from app.core.org_context import spawn_in_request

# Every key here holds a credential or a person's access, so it is written with update_config: a stored value that
# cannot be read raises instead of being overwritten, and a store failure raises instead of answering False.
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Iterable

_logger = logging.getLogger(__name__)
_pruning: set[asyncio.Task[None]] = set()

ACCESS_MODE_FIELD = "accessMode"
ACCESS_MODE_WORKSPACE = "workspace"
ACCESS_MODE_PER_USER = "per_user"

STATUS_ACTIVE = "active"
STATUS_REVOKED = "revoked"

# How the user connected: a token they pasted, or the source's own sign-in (OAuth).
METHOD_TOKEN = "token"
METHOD_OAUTH = "oauth"
# Connected through the connector's own OAuth sign-in, which the user completed: no token of its own,
# reads with the connector's credential (one token, refreshed by the connector; Notion rotates refresh tokens).
METHOD_CONNECTOR = "connector"

# A user whose last complete listing is older than this loses access until one completes.
STALE_AFTER_MS = 48 * 60 * 60 * 1000

# Removal markers kept per user; only the newest is ever read (``_removed_at``).
REMOVAL_MARKERS_KEEP = 20


def connections_prefix(connector_id: str) -> str:
    return f"/services/connectors/{connector_id}/users/"


def connection_path(connector_id: str, user_id: str) -> str:
    return f"{connections_prefix(connector_id)}{user_id}"


def sign_in_prefix(connector_id: str) -> str:
    return f"/services/connectors/{connector_id}/sign-in/"


def sign_in_path(connector_id: str, user_id: str) -> str:
    """Where one user's OAuth sign-in keeps its state until the callback: per user, so two people
    signing in at once cannot overwrite each other's."""
    return f"{sign_in_prefix(connector_id)}{user_id}"


def invites_prefix(connector_id: str) -> str:
    return f"/services/connectors/{connector_id}/invites/"


def invite_path(connector_id: str, user_id: str) -> str:
    return f"{invites_prefix(connector_id)}{user_id}"


def links_prefix(connector_id: str) -> str:
    return f"/services/connectors/{connector_id}/links/"


def removals_prefix(connector_id: str) -> str:
    return f"/services/connectors/{connector_id}/removed/"


def removal_path(connector_id: str, user_id: str, removed_at: int) -> str:
    """One removal of the user's connection; a write of a connection made before the latest undoes itself.
    One key per removal, never overwritten, so the latest cannot be replaced by an older one."""
    return f"{removals_prefix(connector_id)}{user_id}/{removed_at}"


def members_path(connector_id: str) -> str:
    """The source's member list as the last sync read it, for the admin's roster."""
    return f"/services/connectors/{connector_id}/members"


def workspace_path(connector_id: str) -> str:
    """The name of the source workspace the connector reads, kept apart from every credential."""
    return f"/services/connectors/{connector_id}/workspace"


_WORKSPACE_NAME_MAX = 100
# Letters and symbols that show nothing: the Hangul fillers and the empty Braille pattern.
_BLANK = frozenset("\u115f\u1160\u3164\uffa0\u2800")


def clean_workspace_name(value: object) -> str | None:
    """A workspace name fit to show: other people set it, so no control or direction characters, one line and a
    length limit. None when there is nothing to show."""
    if not isinstance(value, str):
        return None
    # The two joiners stay: several scripts and emoji need them.
    text = "".join(c for c in value if c.isspace() or c in "\u200c\u200d" or not unicodedata.category(c).startswith("C"))
    name = " ".join(text.split())[:_WORKSPACE_NAME_MAX].rstrip()
    # A letter, number, punctuation mark or symbol that can be seen; joiners or spaces alone are no name.
    return name if any(unicodedata.category(c)[0] in "LNPS" and c not in _BLANK for c in name) else None


def with_noun(name: str, noun: str) -> tuple[str, str]:
    """``name`` as a label and inside a sentence: "Acme workspace" and "the Acme workspace", or the name alone when
    it already says ``noun``."""
    if noun in name.casefold():
        return name, name
    return f"{name} {noun}", f"the {name} {noun}"


async def save_workspace_name(
    config_service: ConfigurationService, connector_id: str, workspace_id: object, name: object,
    *, keep_other_workspace: bool = False,
) -> None:
    """Keep the name the source gave for the connector's workspace. No name leaves the stored one, unless it was
    another workspace's. With ``keep_other_workspace``, a name stored for another workspace stays: the caller's
    workspace may be the one the connector just left. Best effort: the name only helps people choose, so a failure never stops the caller."""
    if not isinstance(workspace_id, str) or not workspace_id:
        return
    cleaned = clean_workspace_name(name)

    def keep(current: object) -> object:
        stored = current if isinstance(current, dict) else {}
        if stored.get("workspaceId") == workspace_id and (cleaned is None or stored.get("name") == cleaned):
            return NO_CHANGE
        if not stored and cleaned is None:
            return NO_CHANGE
        if keep_other_workspace and stored and stored.get("workspaceId") != workspace_id:
            return NO_CHANGE
        return {"workspaceId": workspace_id, "name": cleaned}

    try:
        await config_service.update_config(workspace_path(connector_id), keep, keep_in_cache=False)
        # As in save_connection: a write that raced the connector's delete must not outlive it.
        if await _connector_gone(config_service, connector_id):
            await forget_workspace_name(config_service, connector_id)
    except Exception as e:
        _logger.warning("Could not store the workspace name of connector %s: %s", connector_id, type(e).__name__)


async def forget_workspace_name(config_service: ConfigurationService, connector_id: str) -> None:
    """Drop the name when the connector's sign-in is replaced: it may now read another workspace. Best effort."""
    try:
        if not await delete_config_confirmed(config_service, workspace_path(connector_id)):
            _logger.warning("The store kept the workspace name of connector %s", connector_id)
    except Exception as e:
        _logger.warning("Could not drop the workspace name of connector %s: %s", connector_id, type(e).__name__)


async def get_workspace_name(
    config_service: ConfigurationService, connector_id: str, *, workspace_id: str | None = None
) -> str | None:
    """The stored workspace name, or None when unknown (or not ``workspace_id``'s). Never raises."""
    try:
        stored = await config_service.get_config(
            workspace_path(connector_id), use_cache=False, keep_in_cache=False, raise_on_error=True
        )
    except Exception as e:
        _logger.warning("Could not read the workspace name of connector %s: %s", connector_id, type(e).__name__)
        return None
    if not isinstance(stored, dict) or (workspace_id and stored.get("workspaceId") != workspace_id):
        return None
    return clean_workspace_name(stored.get("name"))


def access_mode(config: dict[str, Any] | None) -> str:
    """The connector's access mode from its sync config (flat, ``values`` or ``customValues``)."""
    sync = (config or {}).get("sync") or {}
    for source in (sync, sync.get("values"), sync.get("customValues")):
        if isinstance(source, dict) and source.get(ACCESS_MODE_FIELD):
            return str(source[ACCESS_MODE_FIELD])
    return ACCESS_MODE_WORKSPACE


def is_per_user(config: dict[str, Any] | None) -> bool:
    return access_mode(config) == ACCESS_MODE_PER_USER


@dataclass
class UserConnection:
    """One PipesHub user's credential for the connector's source.

    ``email`` is the PipesHub user's email: the grants a sync writes go to it. ``source_*`` name
    the source account the credential belongs to, checked when the user connected. A credential
    from the source's sign-in (OAuth) may also have a ``refresh_token``.
    """

    user_id: str
    email: str
    token: str
    source_user_id: str
    source_email: str
    workspace_id: str | None = None
    status: str = STATUS_ACTIVE
    connected_at: int = field(default_factory=get_epoch_timestamp_in_ms)
    last_complete_listing_at: int | None = None
    last_error: str | None = None
    refresh_token: str | None = None
    method: str = METHOD_TOKEN

    @property
    def active(self) -> bool:
        return self.status == STATUS_ACTIVE

    def stale(self, now_ms: int) -> bool:
        """No complete listing within ``STALE_AFTER_MS``: its stored view can no longer be trusted."""
        since = self.last_complete_listing_at or self.connected_at
        return now_ms - since > STALE_AFTER_MS

    def to_dict(self) -> dict[str, Any]:
        return {
            "userId": self.user_id,
            "email": self.email,
            "token": self.token,
            "sourceUserId": self.source_user_id,
            "sourceEmail": self.source_email,
            "workspaceId": self.workspace_id,
            "status": self.status,
            "connectedAt": self.connected_at,
            "lastCompleteListingAt": self.last_complete_listing_at,
            "lastError": self.last_error,
            "refreshToken": self.refresh_token,
            "method": self.method,
        }

    def public(self) -> dict[str, Any]:
        """What the API may return: everything but the credential. The connector's sign-in is an OAuth
        sign-in to the API, flagged by ``viaConnector``, so ``method`` keeps the values clients know."""
        data = self.to_dict()
        del data["token"], data["refreshToken"]
        data["viaConnector"] = self.method == METHOD_CONNECTOR
        if data["viaConnector"]:
            data["method"] = METHOD_OAUTH
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> UserConnection:
        # A refresh (OAuthProvider.refresh_access_token) stores the rotated pair under ``credentials``
        # first; that pair is the live one even when the save after it did not happen.
        rotated = data.get("credentials") if isinstance(data.get("credentials"), dict) else {}
        return cls(
            user_id=str(data["userId"]),
            email=str(data["email"]),
            token=str(rotated.get("access_token") or data["token"]),
            refresh_token=rotated.get("refresh_token") or data.get("refreshToken"),
            method=str(data.get("method") or METHOD_TOKEN),
            source_user_id=str(data.get("sourceUserId") or ""),
            source_email=str(data.get("sourceEmail") or ""),
            workspace_id=data.get("workspaceId"),
            status=str(data.get("status") or STATUS_ACTIVE),
            connected_at=int(data.get("connectedAt") or 0),
            last_complete_listing_at=data.get("lastCompleteListingAt"),
            last_error=data.get("lastError"),
        )


async def get_connection(
    config_service: ConfigurationService, connector_id: str, user_id: str
) -> UserConnection | None:
    """The user's connection, or None when they have none. A failed read raises."""
    data = await config_service.get_config(
        connection_path(connector_id, user_id), use_cache=False, keep_in_cache=False, raise_on_error=True
    )
    connection = UserConnection.from_dict(data) if _holds_connection(data) else None
    if connection is not None and _removed(connection, await _removed_at(config_service, connector_id, user_id)):
        return None
    return connection


def _after(key: str, prefix: str) -> str:
    """What follows ``prefix`` in a listed key. A store may list keys under a scope of its own
    (``{org}/services/...``), so the prefix is found, not assumed to start the key."""
    at = key.find(prefix)
    return key[at + len(prefix):] if at >= 0 else key


def _holds_connection(data: object) -> bool:
    return isinstance(data, dict) and bool(data.get("token") or data.get("method") == METHOD_CONNECTOR)


async def was_removed(config_service: ConfigurationService, connector_id: str, user_id: str) -> bool:
    """Whether the user's connection was ever removed (by them or an admin)."""
    return bool(await _removed_at(config_service, connector_id, user_id))


async def _removed_at(config_service: ConfigurationService, connector_id: str, user_id: str) -> int:
    """The user's latest removal (epoch ms), 0 when there was none."""
    prefix = f"{removals_prefix(connector_id)}{user_id}/"
    times = [_after(key, prefix) for key in await config_service.list_keys_in_directory(prefix)]
    return max((int(t) for t in times if t.isdigit()), default=0)


def _removed(connection: UserConnection, removed_at: int) -> bool:
    """Made before the user's last removal: a stale write a crash left behind (see save_connection)."""
    return bool(removed_at) and removed_at >= connection.connected_at


async def _connector_gone(config_service: ConfigurationService, connector_id: str) -> bool:
    config = await config_service.get_config(
        f"/services/connectors/{connector_id}/config", use_cache=False, keep_in_cache=False, raise_on_error=True
    )
    return config is None


async def save_connection(
    config_service: ConfigurationService, connector_id: str, connection: UserConnection
) -> bool:
    """Store the connection. False when it was removed after it was made (``mark_removed``), or when the
    connector is gone: then the write is undone. The removal is marked before it deletes, and checked here after
    the write, so whichever process writes a stale connection, one of the two deletes it; the store has no
    conditional write to do it in one. A connector delete removes its config before it sweeps the rest of its
    keys, so the same holds for a write that races it (the removal markers go with the connector)."""
    await config_service.update_config(
        connection_path(connector_id, connection.user_id), lambda _current: connection.to_dict(), keep_in_cache=False
    )
    if _removed(connection, await _removed_at(config_service, connector_id, connection.user_id)) or await _connector_gone(
        config_service, connector_id
    ):
        # Every read skips it already; the delete only clears the credential, and only while it is still this
        # write's (a newer connection another process stored meanwhile stays). A failed delete leaves it unread.
        stored = await config_service.get_config(
            connection_path(connector_id, connection.user_id), use_cache=False, keep_in_cache=False
        )
        if isinstance(stored, dict) and int(stored.get("connectedAt") or 0) == connection.connected_at:
            await delete_connection(config_service, connector_id, connection.user_id)
        return False
    return True


async def mark_removed(config_service: ConfigurationService, connector_id: str, user_id: str, now_ms: int) -> None:
    """Record a removal before deleting the connection (see ``save_connection``)."""
    await config_service.update_config(
        removal_path(connector_id, user_id, now_ms), lambda _current: {"removedAt": now_ms}, keep_in_cache=False
    )
    await _prune_removals_quietly(config_service, connector_id, user_id)


async def prune_removals(
    config_service: ConfigurationService, connector_id: str, user_id: str, keep: int = REMOVAL_MARKERS_KEEP
) -> int:
    """Delete all but the user's newest ``keep`` removal markers; returns how many went. The newest decides
    ``_removed_at``, so its answer does not change."""
    prefix = f"{removals_prefix(connector_id)}{user_id}/"
    markers = sorted(
        (int(stamp), key)
        for key in await config_service.list_keys_in_directory(prefix)
        if (stamp := _after(key, prefix)).isdigit()
    )
    removed = 0
    for _, key in markers[:-keep] if keep > 0 else markers:
        if await delete_config_confirmed(config_service, key):
            removed += 1
    return removed


async def _prune_removals_quietly(config_service: ConfigurationService, connector_id: str, user_id: str) -> None:
    # The marker is written; an over-cap set is pruned on a later removal or listing.
    try:
        await prune_removals(config_service, connector_id, user_id)
    except Exception as exc:
        _logger.warning("Could not prune removal markers of a user on %s: %s", connector_id, type(exc).__name__)


async def delete_connection(config_service: ConfigurationService, connector_id: str, user_id: str) -> bool:
    """True when the connection is gone, also when there was none."""
    return await delete_config_confirmed(config_service, connection_path(connector_id, user_id))


async def list_connections(config_service: ConfigurationService, connector_id: str) -> list[UserConnection]:
    """Every user's connection to the connector. A failed read raises: an empty list is read as
    "nobody is connected", which takes everyone's access away."""
    connections: list[UserConnection] = []
    for key in await config_service.list_keys_in_directory(connections_prefix(connector_id)):
        data = await config_service.get_config(key, use_cache=False, keep_in_cache=False, raise_on_error=True)
        if _holds_connection(data):
            connections.append(UserConnection.from_dict(data))
    # Removals listed after the connections were read: a stale write needs its removal marked before it,
    # so every marker that can make a connection read above stale is in this list.
    markers_per_user: dict[str, int] = {}
    for key in await config_service.list_keys_in_directory(removals_prefix(connector_id)):
        user = _after(key, removals_prefix(connector_id)).split("/", 1)[0]
        markers_per_user[user] = markers_per_user.get(user, 0) + 1
    removed_users = set(markers_per_user)
    for user, count in markers_per_user.items():
        if count > REMOVAL_MARKERS_KEEP:
            # In the caller's context: the store is read and written as the caller's organisation.
            task = spawn_in_request(_prune_removals_quietly(config_service, connector_id, user))
            _pruning.add(task)
            task.add_done_callback(_pruning.discard)
    return [
        c for c in connections
        if c.user_id not in removed_users or not _removed(c, await _removed_at(config_service, connector_id, c.user_id))
    ]


async def delete_all_connections(config_service: ConfigurationService, connector_id: str) -> bool:
    """Delete every user's connection to the connector, their invites and connect links, and the
    member list, for a connector being deleted. True when all are gone."""
    gone = True
    for prefix in (
        connections_prefix(connector_id), sign_in_prefix(connector_id),
        invites_prefix(connector_id), links_prefix(connector_id), removals_prefix(connector_id),
    ):
        for key in await config_service.list_keys_in_directory(prefix):
            gone = await delete_config_confirmed(config_service, key) and gone
    gone = await delete_config_confirmed(config_service, workspace_path(connector_id)) and gone
    return await delete_config_confirmed(config_service, members_path(connector_id)) and gone


# ==================== Invites ====================

_DAY_MS = 24 * 60 * 60 * 1000
# Reminders after the first invite: the second send once this much passed since the first, the third after this.
REMINDER_AFTER_MS = (3 * _DAY_MS, 10 * _DAY_MS)
# Never two sends to one person closer than this (a reminder, or a re-sent invite from "invite all").
MIN_SEND_GAP_MS = _DAY_MS


@dataclass
class Invite:
    """What a user was sent asking them to connect, and whether they asked for no more reminders."""

    user_id: str
    first_sent_at: int | None = None
    last_sent_at: int | None = None
    send_count: int = 0
    opted_out: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "userId": self.user_id,
            "firstSentAt": self.first_sent_at,
            "lastSentAt": self.last_sent_at,
            "sendCount": self.send_count,
            "optedOut": self.opted_out,
        }

    def public(self) -> dict[str, Any]:
        data = self.to_dict()
        del data["userId"]
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Invite:
        return cls(
            user_id=str(data["userId"]),
            first_sent_at=data.get("firstSentAt"),
            last_sent_at=data.get("lastSentAt"),
            send_count=int(data.get("sendCount") or 0),
            opted_out=bool(data.get("optedOut")),
        )

    def sent(self, now_ms: int) -> None:
        if self.first_sent_at is None:
            self.first_sent_at = now_ms
        self.last_sent_at = now_ms
        self.send_count += 1

    def recently_sent(self, now_ms: int) -> bool:
        return self.last_sent_at is not None and now_ms - self.last_sent_at < MIN_SEND_GAP_MS

    def reminder_due(self, now_ms: int) -> bool:
        """A reminder is due once 3 and once 10 days after the first send, unless something was sent
        since that date (an admin's re-send counts), then never again; never within a day of the last send."""
        if self.opted_out or self.first_sent_at is None or self.last_sent_at is None or self.recently_sent(now_ms):
            return False
        dates = [self.first_sent_at + after for after in REMINDER_AFTER_MS]
        return any(self.last_sent_at < date <= now_ms for date in dates)


async def get_invite(config_service: ConfigurationService, connector_id: str, user_id: str) -> Invite | None:
    data = await config_service.get_config(
        invite_path(connector_id, user_id), use_cache=False, keep_in_cache=False, raise_on_error=True
    )
    return Invite.from_dict(data) if isinstance(data, dict) and data.get("userId") else None


async def save_invite(config_service: ConfigurationService, connector_id: str, invite: Invite) -> None:
    await config_service.update_config(
        invite_path(connector_id, invite.user_id), lambda _current: invite.to_dict(), keep_in_cache=False
    )


async def delete_invite(config_service: ConfigurationService, connector_id: str, user_id: str) -> bool:
    return await delete_config_confirmed(config_service, invite_path(connector_id, user_id))


async def list_invites(config_service: ConfigurationService, connector_id: str) -> dict[str, Invite]:
    invites: dict[str, Invite] = {}
    for key in await config_service.list_keys_in_directory(invites_prefix(connector_id)):
        data = await config_service.get_config(key, use_cache=False, keep_in_cache=False, raise_on_error=True)
        if isinstance(data, dict) and data.get("userId"):
            invite = Invite.from_dict(data)
            invites[invite.user_id] = invite
    return invites


# ==================== Connect links ====================

# How long a connect link from an email works.
LINK_TTL_DAYS = 7
LINK_TTL_MS = LINK_TTL_DAYS * _DAY_MS
# Links a user may hold at once (the invite and its reminders); the oldest goes first.
_MAX_LINKS_PER_USER = 3
_LINK_SEPARATOR = "."


def _link_key(connector_id: str, user_id: str) -> str:
    """All of one user's links, in one key: sending or removing them never reads anyone else's."""
    return f"{links_prefix(connector_id)}{user_id}"


def _hash(secret: str) -> str:
    # Only a hash is stored: whoever reads the store cannot rebuild a working link from it.
    return hashlib.sha256(secret.encode()).hexdigest()


@dataclass
class ConnectLink:
    """A link that lets one user connect their own account without signing in to PipesHub first.
    It names who they are; the sign-in still checks that the source account has their email."""

    connector_id: str
    user_id: str
    org_id: str
    expires_at: int


async def _user_links(config_service: ConfigurationService, connector_id: str, user_id: str) -> dict[str, Any]:
    data = await config_service.get_config(
        _link_key(connector_id, user_id), use_cache=False, keep_in_cache=False, raise_on_error=True
    )
    return data if isinstance(data, dict) and isinstance(data.get("links"), list) else {}


async def create_link(
    config_service: ConfigurationService, connector_id: str, user_id: str, org_id: str, now_ms: int
) -> str:
    """A new link token for ``user_id``: ``<orgId>.<connectorId>.<userId>.<secret>``. Their earlier links
    keep working until they expire, up to the newest few. The org comes first so a public route can read
    the link inside that org (``link_org_id``) before it knows anything else."""
    if not user_id or _LINK_SEPARATOR in user_id or "/" in user_id:
        raise ValueError("A connect link needs a plain user id")
    if not org_id or _LINK_SEPARATOR in org_id or "/" in org_id:
        raise ValueError("A connect link needs a plain org id")
    secret = secrets.token_urlsafe(32)

    def add_link(current: Any) -> dict[str, Any]:  # noqa: ANN401
        # From the stored record, re-read on a lost race, so a link created concurrently is kept.
        stored = current if isinstance(current, dict) and isinstance(current.get("links"), list) else {}
        links = [x for x in stored.get("links", []) if isinstance(x, dict) and int(x.get("expiresAt") or 0) > now_ms]
        links = [*links, {"hash": _hash(secret), "expiresAt": now_ms + LINK_TTL_MS}][-_MAX_LINKS_PER_USER:]
        return {"userId": user_id, "orgId": org_id, "links": links}

    await config_service.update_config(_link_key(connector_id, user_id), add_link, keep_in_cache=False)
    return _LINK_SEPARATOR.join((org_id, connector_id, user_id, secret))


def link_org_id(token: str) -> str | None:
    """The org a link token names (its first part), or None when the token is malformed."""
    org_id = token.split(_LINK_SEPARATOR, 1)[0]
    return org_id if org_id and "/" not in org_id and _LINK_SEPARATOR in token else None


async def resolve_link(config_service: ConfigurationService, token: str, now_ms: int) -> ConnectLink | None:
    """The link ``token`` names, or None when it is malformed, unknown or expired. Call it inside the
    org ``link_org_id`` names: the link is stored there, and a token naming another org finds nothing."""
    parts = token.split(_LINK_SEPARATOR, 3)
    if len(parts) != 4 or not all(parts) or any("/" in p for p in parts[:3]):
        return None
    org_id, connector_id, user_id, secret = parts
    data = await _user_links(config_service, connector_id, user_id)
    if str(data.get("userId") or "") != user_id or str(data.get("orgId") or "") != org_id:
        return None
    wanted = _hash(secret)
    for link in data["links"]:
        if isinstance(link, dict) and secrets.compare_digest(str(link.get("hash") or ""), wanted):
            expires_at = int(link.get("expiresAt") or 0)
            if expires_at <= now_ms:
                return None
            return ConnectLink(connector_id, user_id, str(data["orgId"]), expires_at)
    return None


async def delete_user_links(config_service: ConfigurationService, connector_id: str, user_id: str) -> bool:
    """Delete every connect link of ``user_id`` (once they connected, or were removed)."""
    return await delete_config_confirmed(config_service, _link_key(connector_id, user_id))


async def delete_user_everywhere(config_service: ConfigurationService, connector_ids: Iterable[str], user_id: str) -> int:
    """A deleted user's connection, invite, connect links and pending sign-in on each of these connectors.

    A held connection is marked removed first, so a writer that read it earlier cannot bring it back
    (``save_connection``). Returns how many connections were removed; raises when a key could not be deleted,
    so the caller retries. Running it again finds nothing.
    """
    removed = 0
    for connector_id in connector_ids:
        held = await config_service.get_config(
            connection_path(connector_id, user_id), use_cache=False, keep_in_cache=False, raise_on_error=True
        )
        if held is not None:
            await mark_removed(config_service, connector_id, user_id, get_epoch_timestamp_in_ms())
            removed += 1
        gone = (
            await delete_connection(config_service, connector_id, user_id)
            and await delete_invite(config_service, connector_id, user_id)
            and await delete_user_links(config_service, connector_id, user_id)
            and await delete_config_confirmed(config_service, sign_in_path(connector_id, user_id))
        )
        if not gone:
            raise RuntimeError(f"Could not delete the per-user keys of a deleted user on connector {connector_id}")
    return removed


# ==================== Member list ====================


async def save_members(
    config_service: ConfigurationService, connector_id: str, members: list[dict[str, Any]], now_ms: int
) -> None:
    """``members``: ``{"sourceUserId", "name", "email"}`` for each person the source lists with an email."""
    await config_service.update_config(
        members_path(connector_id), lambda _current: {"updatedAt": now_ms, "members": members}, keep_in_cache=False
    )


async def get_members(
    config_service: ConfigurationService, connector_id: str
) -> tuple[list[dict[str, Any]], int | None]:
    """The member list the last sync read, and when; ``([], None)`` before any."""
    data = await config_service.get_config(
        members_path(connector_id), use_cache=False, keep_in_cache=False, raise_on_error=True
    )
    if not isinstance(data, dict):
        return [], None
    members = [m for m in data.get("members") or [] if isinstance(m, dict) and m.get("email")]
    return members, data.get("updatedAt")
