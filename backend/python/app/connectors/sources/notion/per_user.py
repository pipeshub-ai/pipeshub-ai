"""Per-user access for the team Notion connector.

Notion's API has no page permission list, so in per-user mode each user connects their own
Notion account, and a page reaches a user only when their own credential lists it. This module
holds the pieces that do not need the connector: which token a call runs with and who a token
belongs to. The grant a pass writes is read from Notion, so it is in
``app.ee.permission_sync.notion_per_user``.
"""
from __future__ import annotations

import asyncio
import contextlib
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.config.configuration_service import NO_CHANGE
from app.connectors.core.base.token_service.oauth_service import (
    OAuthConfig,
    OAuthProvider,
    OAuthToken,
    RefreshTokenInvalidError,
)
from app.connectors.core.base.user_access import (
    UserConnection,
    clean_workspace_name,
    connection_path,
    delete_connection,
    get_connection,
    get_workspace_name,
    save_connection,
    save_workspace_name,
    with_noun,
)
from app.models.entities import RecordType
from app.sources.client.notion.notion import NotionClient, NotionRESTClientViaToken
from app.sources.external.notion.notion import NotionDataSource
from app.utils.cluster_refresh_lock import (
    HeldLock,
    RefreshLockTimeoutError,
    cluster_refresh_lock,
)
from app.utils.oauth_config import get_oauth_config

if TYPE_CHECKING:
    from collections.abc import Iterator
    from logging import Logger

    from app.config.configuration_service import ConfigurationService

# The registry name (ConnectorBuilder("Notion")), which is what an app document stores as its type.
CONNECTOR_TYPE = "Notion"

_UNAUTHORIZED = 401
_BAD_REQUEST = 400
_FORBIDDEN = 403
_NOT_FOUND = 404

# The connection whose credential the current task runs with. A context variable, not a
# connector attribute: a stream running beside a sync must never borrow the sync's token, or
# one user's listing could be read with another's and granted to the wrong person.
_ACTIVE: ContextVar[UserConnection | None] = ContextVar("notion_user_access_active", default=None)

# Records a pass grants to its user. Files are not here: they inherit from their page.
GRANTED_TYPES = frozenset({RecordType.WEBPAGE, RecordType.DATASOURCE})


def active_connection() -> UserConnection | None:
    return _ACTIVE.get()


@contextlib.contextmanager
def acting_as(connection: UserConnection) -> Iterator[None]:
    """Run the calls inside with this connection's credential."""
    token = _ACTIVE.set(connection)
    try:
        yield
    finally:
        _ACTIVE.reset(token)


class NotionAccessError(ValueError):
    """A credential that cannot be connected; the message is shown to the user."""


@dataclass(frozen=True)
class NotionIdentity:
    """Who a Notion credential acts as. ``workspace_id`` is None when ``/users/me`` does not say."""

    user_id: str
    email: str | None
    workspace_id: str | None


def parse_identity(me: dict[str, Any]) -> NotionIdentity:
    """Read ``GET /v1/users/me``. An OAuth token or a personal access token is a bot owned by a
    person (or answers as the person). A bot owned by the workspace (an integration secret) is
    nobody's own view and is refused."""
    kind = me.get("type")
    if kind == "person" and me.get("id"):
        return NotionIdentity(str(me["id"]), _email(me), None)
    if kind == "bot":
        bot = me.get("bot") or {}
        owner = bot.get("owner") or {}
        user = owner.get("user") or {}
        if owner.get("type") == "user" and user.get("id"):
            return NotionIdentity(str(user["id"]), _email(user), _workspace_id(bot))
        raise NotionAccessError(
            "This is an integration secret, which is not tied to a person. "
            "Paste a personal access token created under your own Notion account."
        )
    raise NotionAccessError("Notion did not say who this token belongs to.")


def _workspace_id(bot: dict[str, Any]) -> str | None:
    """The workspace a bot names; None for none, a blank or anything but text."""
    workspace_id = bot.get("workspace_id")
    return workspace_id if isinstance(workspace_id, str) and workspace_id.strip() else None


def _email(user: dict[str, Any]) -> str | None:
    email = (user.get("person") or {}).get("email")
    return email.strip() if isinstance(email, str) and email.strip() else None


async def verify_token(
    token: str,
    *,
    connector_id: str,
    config_service: ConfigurationService,
    logger: Logger,
    connector_name: str | None = None,
    sign_in: OAuthToken | None = None,
) -> NotionIdentity:
    """Who ``token`` acts as, after checking it may be connected to this connector by this person.

    ``sign_in`` is the token response when the person signed in with Notion rather than pasting a token.

    Raises NotionAccessError for a credential that must be refused (shown to the user) and
    RuntimeError when Notion could not be asked (try again later)."""
    user_client = NotionClient(NotionRESTClientViaToken(token))
    admin_client = await NotionClient.build_from_services(
        logger=logger, config_service=config_service, connector_instance_id=connector_id, connector_type="notion",
    )
    try:
        me = await NotionDataSource(user_client).retrieve_bot_user()
        if me.status_code == _UNAUTHORIZED:
            raise NotionAccessError("Notion did not accept this token. Check that it was copied in full.")
        if not me.success or me.data is None:
            raise RuntimeError(f"Notion could not be asked who the token belongs to: {me.error}")
        body = me.data.json()
        identity = parse_identity(body)

        # A personal access token is made with chosen capabilities, and /users/me answers whichever they are.
        readable = await NotionDataSource(user_client).search(request_body={"page_size": 1})
        if readable.status_code == _FORBIDDEN:
            raise NotionAccessError(
                "This token cannot read Notion pages. Create one with the Notion API capability and try again."
            )

        admin_me = await NotionDataSource(admin_client).retrieve_bot_user()
        admin_bot = ((admin_me.data.json() or {}).get("bot") or {}) if admin_me.success and admin_me.data else {}
        workspace_id = admin_bot.get("workspace_id")
        if not workspace_id:
            raise RuntimeError(f"Could not read the connector's Notion workspace: {admin_me.error}")
        name = clean_workspace_name(admin_bot.get("workspace_name"))
        check_token_workspace(
            body, connector_workspace_id=workspace_id, connector_id=connector_id, logger=logger,
            workspace_name=name or await get_workspace_name(config_service, connector_id, workspace_id=workspace_id),
            connector_name=connector_name, signed_in=sign_in is not None,
        )
        # Notion names a person's own workspace to them only at sign-in, or for a token of theirs.
        if not name and identity.workspace_id == workspace_id:
            name = clean_workspace_name((body.get("bot") or {}).get("workspace_name"))
        if not name and sign_in is not None and sign_in.workspace_id == workspace_id:
            name = clean_workspace_name(sign_in.workspace_name)
        await save_workspace_name(config_service, connector_id, workspace_id, name, keep_other_workspace=True)

        if not identity.workspace_id:
            # The answer names no workspace: the connector's own integration must know the person.
            # shortcut: a person's id is the same in every workspace they belong to, so such a token from another
            # workspace passes; what it lists is still granted only to its owner.
            member = await NotionDataSource(admin_client).retrieve_user(identity.user_id)
            if member.status_code in (_NOT_FOUND, _BAD_REQUEST):
                raise NotionAccessError("This Notion account is not a member of the connector's workspace.")
            if not member.success:
                raise RuntimeError(f"Could not check the account's workspace membership: {member.error}")
        return NotionIdentity(identity.user_id, identity.email, workspace_id)
    finally:
        for client in (user_client, admin_client):
            try:
                await client.get_client().close()
            except Exception as e:
                logger.warning("Failed to close a Notion client: %s", e)


def check_token_workspace(
    me: dict[str, Any], *, connector_workspace_id: str | None, connector_id: str, logger: Logger,
    workspace_name: str | None = None, connector_name: str | None = None, signed_in: bool = False,
) -> None:
    """Refuse a token whose ``/users/me`` is a bot of another workspace. A bot that names no workspace
    is logged and let through: that alone does not show it is another one."""
    if me.get("type") != "bot":
        return
    bot = me.get("bot") or {}
    workspace_id = _workspace_id(bot)
    if workspace_id is None:
        logger.warning(
            "Notion did not name the workspace of a connected account on connector %s (Notion user %s)",
            connector_id, ((bot.get("owner") or {}).get("user") or {}).get("id"),
        )
    elif workspace_id != connector_workspace_id:
        raise NotionAccessError(other_workspace_message(workspace_name, connector_name, signed_in=signed_in))


def other_workspace_message(workspace: str | None, connector: str | None, *, signed_in: bool) -> str:
    uses = with_noun(connector, "connector")[1] if connector else "this connector"
    which = with_noun(workspace, "workspace")[1] if workspace else None
    if signed_in:
        if workspace:
            return f"You chose a different Notion workspace. Try again and choose {which} when Notion asks."
        return (
            f"You chose a different Notion workspace from the one {uses} uses. "
            "Ask your admin which one to choose, then try again."
        )
    if workspace:
        return f"This token belongs to a different Notion workspace. Create a token in {which} and try again."
    return (
        f"This token belongs to a different Notion workspace from the one {uses} uses. "
        "Ask your admin which one it is, then try again."
    )


def has_oauth_app(config: dict[str, Any] | None) -> bool:
    """Users can sign in with Notion when the connector itself uses a Notion OAuth app."""
    auth = (config or {}).get("auth") or {}
    return str(auth.get("authType") or "").upper() == "OAUTH"


async def user_oauth_config(
    connector_id: str,
    *,
    config_service: ConfigurationService,
    org_id: str,
    logger: Logger,
    container: Any = None,  # noqa: ANN401 - the app container is untyped
) -> OAuthConfig:
    """The connector's Notion OAuth app, for a user's own sign-in and its refreshes."""
    config = await config_service.get_config(
        f"/services/connectors/{connector_id}/config", use_cache=False, raise_on_error=True
    )
    if not has_oauth_app(config if isinstance(config, dict) else None):
        raise NotionAccessError(
            "This connector has no Notion OAuth app to sign in with. Paste a personal access token instead."
        )
    # Imported here: the router imports the connectors, this module among them.
    from app.connectors.api.router import _build_oauth_flow_config

    flow = await _build_oauth_flow_config(
        auth_config=config["auth"], connector_type=CONNECTOR_TYPE.upper(), org_id=org_id,
        config_service=config_service, logger=logger, container=container, registry_type=CONNECTOR_TYPE,
    )
    return get_oauth_config(flow)


# One refresh at a time per connection in this process: Notion rotates the refresh token, so a
# second refresh with the same one is refused and would look like a revoked sign-in.
_REFRESH_LOCKS: dict[tuple[str, str], asyncio.Lock] = {}


def refresh_lock(connector_id: str, user_id: str) -> asyncio.Lock:
    """Held while a connection's token is refreshed; removing the connection takes it too, so a refresh
    that read the connection cannot write it back after it was deleted. Per process: a refresh also takes
    the lock every process shares (``connection_refresh_lock_key``), and re-reads the connection before it stores."""
    return _REFRESH_LOCKS.setdefault((connector_id, user_id), asyncio.Lock())


def connection_refresh_lock_key(connector_id: str, user_id: str) -> str:
    """The lock every process takes on refreshing one user's connection. Not under the connections' own prefix."""
    return f"/services/connectors/{connector_id}/user-refresh-locks/{user_id}"


async def refresh_connection(
    connection: UserConnection,
    *,
    connector_id: str,
    config_service: ConfigurationService,
    org_id: str,
    logger: Logger,
) -> bool | None:
    """After Notion refused ``connection``'s token: get a live one into ``connection`` (in place,
    so a task already acting as it uses the new token).

    True: ``connection`` holds a newer token. False: there is none to be had (no refresh token,
    Notion refused it, or the user disconnected); the user must connect again. None: the refresh
    could not be tried or failed for another reason; try again later.
    """
    try:
        async with refresh_lock(connector_id, connection.user_id), cluster_refresh_lock(
            config_service, connection_refresh_lock_key(connector_id, connection.user_id)
        ) as lock:
            return await _refresh_connection_locked(
                connection, lock, connector_id=connector_id, config_service=config_service, org_id=org_id, logger=logger,
            )
    except RefreshLockTimeoutError:
        return None  # another process is refreshing it; the caller tries again later


async def _refresh_connection_locked(
    connection: UserConnection,
    lock: HeldLock,
    *,
    connector_id: str,
    config_service: ConfigurationService,
    org_id: str,
    logger: Logger,
) -> bool | None:
    stored = await get_connection(config_service, connector_id, connection.user_id)
    if stored is None or stored.connected_at != connection.connected_at:
        return False  # disconnected, or connected again: this connection is over
    if stored.token != connection.token:
        _adopt(connection, stored)  # another task already refreshed it
        return True
    if not stored.refresh_token:
        return False
    try:
        oauth_config = await user_oauth_config(
            connector_id, config_service=config_service, org_id=org_id, logger=logger
        )
        # Stored below, and only over the refresh token spent here.
        provider = OAuthProvider(
            oauth_config, config_service, connection_path(connector_id, connection.user_id),
            refresh_token_of=_connection_refresh_token,
        )
        try:
            token = await provider.refresh_access_token(stored.refresh_token, persist=False)
        finally:
            await provider.close()
    except RefreshTokenInvalidError:
        # Refused: unless another process refreshed it meanwhile, the sign-in is over.
        latest = await get_connection(config_service, connector_id, connection.user_id)
        if latest is not None and latest.connected_at == connection.connected_at and latest.token != stored.token:
            _adopt(connection, latest)
            return True
        return False
    except NotionAccessError:
        return False
    except Exception as e:
        logger.warning("Could not refresh the Notion sign-in of user %s: %s", connection.user_id, e)
        return None

    if not await lock.held():
        # Another process may be refreshing this connection now: storing over it could keep a spent refresh token.
        logger.warning("Notion sign-in of user %s renewed after its refresh lock expired; not stored", connection.user_id)
        return None
    latest = await get_connection(config_service, connector_id, connection.user_id)
    if latest is None:
        # Disconnected while refreshing: the refresh must not leave a credential behind.
        await delete_connection(config_service, connector_id, connection.user_id)
        return False
    if latest.connected_at != connection.connected_at:
        # Connected again while refreshing: the new connection keeps its own token.
        await _drop_rotated(config_service, connector_id, connection.user_id)
        return False
    if latest.refresh_token != stored.refresh_token:
        _adopt(connection, latest)  # stored by another refresh meanwhile: keep it, not this one
        return True
    latest.token = token.access_token
    latest.refresh_token = token.refresh_token or stored.refresh_token
    if not await save_connection(config_service, connector_id, latest):
        return False  # removed while refreshing, from another process
    _adopt(connection, latest)
    return True


def _connection_refresh_token(record: dict[str, Any]) -> str | None:
    """The refresh token a stored connection holds: the rotated one the provider stored under ``credentials``, else the one
    the connection was saved with (``refreshToken``)."""
    rotated = record.get("credentials")
    if isinstance(rotated, dict) and rotated.get("refresh_token"):
        return rotated["refresh_token"]
    return record.get("refreshToken")


async def _drop_rotated(config_service: ConfigurationService, connector_id: str, user_id: str) -> None:
    def drop(data: Any) -> Any:  # noqa: ANN401
        if not (isinstance(data, dict) and "credentials" in data):
            return NO_CHANGE
        del data["credentials"]
        return data

    await config_service.update_config(connection_path(connector_id, user_id), drop, keep_in_cache=False)


def _adopt(connection: UserConnection, stored: UserConnection) -> None:
    connection.token, connection.refresh_token = stored.token, stored.refresh_token
