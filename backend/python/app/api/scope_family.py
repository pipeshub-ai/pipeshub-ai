"""Keeps a connected app's token (an OAuth app or a personal access token) to the
family of sources its scopes name: collections (``kb:*``) or connectors
(``connector:*``).

A collection is itself a connector instance, so the routes that read, count or
reindex a source accept a scope of either family. Accepting the scope is not
enough: the route must also find the scope that names the source it reached, or
``kb:read`` opens every connector's records and ``connector:read`` every
collection's. Sessions and service tokens are not scope-restricted, and pass.
"""

from collections.abc import Iterable, Sequence
from typing import Any

from app.api.middlewares.auth import AuthRejected
from app.config.constants.arangodb import CollectionNames, Connectors
from app.config.constants.http_status_code import HttpStatusCode
from app.config.constants.service import OAuthScopes
from app.modules.authz.chat_content_access import is_chat_content
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.utils.user_lookup import get_document_or_503

#: Which family a source belongs to.
KB = "kb"
CONNECTOR = "connector"


def token_scopes(user: dict[str, Any] | None) -> list[str] | None:
    """The scopes of a connected app's token; None for a caller no scope limits.
    Authentication sets ``oauthScopes`` on every such token and refuses one without."""
    user = user or {}
    if not user.get("isOAuth") or "oauthScopes" not in user:
        return None
    return list(user["oauthScopes"] or ())


def family_covered(user: dict[str, Any] | None, family: str | None, scopes: dict[str, Sequence[str]]) -> bool:
    """Whether the caller holds one of ``scopes[family]``. A source of neither family
    (a chat attachment, an artifact) is the route's own scope check's alone."""
    held = token_scopes(user)
    if held is None or family is None:
        return True
    return any(scope in held for scope in scopes[family])


def refuse_uncovered_family(user: dict[str, Any] | None, family: str | None, scopes: dict[str, Sequence[str]]) -> None:
    """403, as a route's own scope check answers, when the caller's scopes do not name
    ``family``. Call it after the route's access check, so a source the user cannot
    open still answers as missing."""
    if not family_covered(user, family, scopes):
        required = " or ".join(scopes[family or ""])
        raise AuthRejected(
            HttpStatusCode.FORBIDDEN.value, f"Insufficient scope. Required: {required}", reason="insufficient_scope",
        )


def app_family(app_doc: dict[str, Any] | None) -> str | None:
    """The family of a connector instance (an app document); None when there is none."""
    if not app_doc:
        return None
    return KB if app_doc.get("type") == Connectors.KNOWLEDGE_BASE.value else CONNECTOR


async def node_family(graph_provider: IGraphDBProvider, node_id: str, apps: dict[str, str | None] | None = None) -> str | None:
    """The family of an app, record group, folder or record, by its id; None for a
    chat attachment, an artifact, or a node that does not exist. ``apps`` caches app
    families across calls."""
    apps = {} if apps is None else apps

    async def of_app(app_id: str | None) -> str | None:
        if not app_id:
            return None
        if app_id not in apps:
            apps[app_id] = app_family(await get_document_or_503(graph_provider, app_id, CollectionNames.APPS.value))
        return apps[app_id]

    if node_id in apps:
        return apps[node_id]
    for collection in (CollectionNames.RECORDS.value, CollectionNames.RECORD_GROUPS.value):
        doc = await get_document_or_503(graph_provider, node_id, collection)
        if doc is None:
            continue
        if is_chat_content(doc):
            return None
        if doc.get("connectorName") == Connectors.KNOWLEDGE_BASE.value:
            return KB
        return await of_app(doc.get("connectorId")) or CONNECTOR
    return await of_app(node_id)


async def refuse_node_outside_family(
    user: dict[str, Any] | None, graph_provider: IGraphDBProvider, node_id: str, scopes: dict[str, Sequence[str]],
) -> None:
    """``refuse_uncovered_family`` for a node known by its id."""
    if token_scopes(user) is None:
        return
    refuse_uncovered_family(user, await node_family(graph_provider, node_id), scopes)


async def ids_outside_family(
    user: dict[str, Any] | None, graph_provider: IGraphDBProvider, node_ids: Iterable[str], scopes: dict[str, Sequence[str]],
) -> set[str]:
    """Of ``node_ids``, those whose family the caller's scopes do not name; none for a
    caller no scope limits."""
    if token_scopes(user) is None:
        return set()
    apps: dict[str, str | None] = {}
    outside: set[str] = set()
    for node_id in dict.fromkeys(node_ids):
        if not family_covered(user, await node_family(graph_provider, node_id, apps), scopes):
            outside.add(node_id)
    return outside


def origins_for_family(user: dict[str, Any] | None, scopes: dict[str, Sequence[str]]) -> list[str] | None:
    """The knowledge hub origins (``COLLECTION``, ``CONNECTOR``) the caller's scopes
    name; None when they name both, or for a caller no scope limits."""
    if token_scopes(user) is None:
        return None
    origins = [
        origin for family, origin in ((KB, "COLLECTION"), (CONNECTOR, "CONNECTOR"))
        if family_covered(user, family, scopes)
    ]
    return None if len(origins) == 2 else origins  # both families


#: What a route asks of each family to read a source, and to reindex one.
READ: dict[str, Sequence[str]] = {KB: (OAuthScopes.KB_READ.value,), CONNECTOR: (OAuthScopes.CONNECTOR_READ.value,)}
REINDEX: dict[str, Sequence[str]] = {KB: (OAuthScopes.KB_WRITE.value,), CONNECTOR: (OAuthScopes.CONNECTOR_SYNC.value,)}
