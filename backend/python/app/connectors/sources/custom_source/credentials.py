"""Which credential may push to which source.

The pair is stored on the source's own app document (``ingestCredentials``), with the source's ``orgId``, and checked
here on every call: this service's port can be reached directly, so what a caller of it claims is never taken from
another service. The client itself, its secret and its tokens are the Node backend's.

``graph_provider`` is the store the request already has; nothing here imports one.
"""

from __future__ import annotations

import asyncio
import random
from typing import TYPE_CHECKING
from uuid import uuid4

from app import edition_services
from app.api.middlewares.ingest_scope import INGEST_SCOPE
from app.api.middlewares.principal_kind import PRINCIPAL_APP, PRINCIPAL_HUMAN
from app.config.constants.arangodb import CollectionNames
from app.connectors.sources.custom_source import busy
from app.connectors.sources.custom_source.model import (
    PUSH_MODE,
    IngestContext,
    is_custom_source,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping
    from typing import Any

#: Ids of the clients the Node backend makes for pushing; no other app can hold the push scope.
CLIENT_ID_PREFIX = "ingest-"
CREDENTIALS_FIELD = "ingestCredentials"
_DELETING = "DELETING"
_ATTEMPTS = 5

# One message per code, so that two refusals of one kind cannot be told apart.
_MESSAGES = {
    "not_found": "There is no such source.",
    "wrong_credential": "This credential cannot be used here.",
    "source_deleting": "This source is being removed.",
    "invalid_request": "This is not a push credential.",
    "server_busy": "The source is busy. Try again.",
}


# What start-up's check (``connector.check_every_source``) has established in this process. Until it has listed the
# sources of every org, no push gets in; after that, none into a source it could not settle. The store says the latter
# too (``accessCheckPending``), unless that write failed as well.
sources_listed = False
unconfirmed: set[str] = set()


class Refused(Exception):
    """``code`` is one of ``contract.REQUEST_CODES``."""

    def __init__(self, code: str) -> None:
        self.message = _MESSAGES[code]
        super().__init__(self.message)
        self.code = code


async def bind(request: Any, connector_id: str) -> IngestContext:  # noqa: ANN401 - a request, without the HTTP library
    """The context of a push call, or ``Refused``. The checks, in this order: a push client (an app, not a person or an
    ordinary app) with the push scope and no other; a client bound to this source; a source of the caller's org; a custom
    source that is not being removed, in an active org. A source the caller's credential does not belong to answers as
    one that does not exist.

    A paused source binds: reading its state is still allowed, and the routes and the writer refuse what writes."""
    user = request.state.user
    org_id, client_id = user.get("orgId"), user.get("oauthClientId")
    if (
        user.get("isOAuth") is not True
        or user.get("principalKind") != PRINCIPAL_APP
        or list(user.get("oauthScopes") or ()) != [INGEST_SCOPE]
        or not str(client_id or "").startswith(CLIENT_ID_PREFIX)
    ):
        raise Refused("wrong_credential")
    graph_provider = request.app.state.graph_provider

    app = await _app(graph_provider, connector_id)
    if app is None or client_id not in (app.get(CREDENTIALS_FIELD) or ()):
        raise Refused("not_found")
    if not org_id or app.get("orgId") != org_id:
        raise Refused("not_found")
    if not is_custom_source(app) or app.get("ingestMode") != PUSH_MODE or not isinstance(app.get("isActive"), bool):
        raise Refused("not_found")
    if app.get("status") == _DELETING:
        raise Refused("source_deleting")
    if not sources_listed or app.get("accessCheckPending") or connector_id in unconfirmed:
        raise Refused("server_busy")
    org = await graph_provider.get_document(org_id, CollectionNames.ORGS.value, raise_on_error=True)
    if not org or org.get("isActive") is not True:
        raise Refused("not_found")

    capabilities = await edition_services.custom_source_edition().capabilities(org_id)
    return IngestContext(
        org_id=org_id, connector_id=connector_id, actor=user.get("userId") or client_id, client_id=client_id,
        request_id=request.headers.get("x-request-id") or str(uuid4()), capabilities=capabilities,
    )


async def listed(graph_provider: Any, user: Mapping[str, Any], connector_id: str, *, is_admin: bool) -> list[str]:  # noqa: ANN401
    """The client ids bound to the source."""
    app = await _administered(graph_provider, user, connector_id, is_admin=is_admin)
    return list(app.get(CREDENTIALS_FIELD) or ())


async def attach(
    graph_provider: Any, user: Mapping[str, Any], connector_id: str, client_id: str, *, is_admin: bool,  # noqa: ANN401
) -> list[str]:
    """Bind a client the Node backend just made. Answers the client ids that stop working because of it, which the
    caller then removes."""
    for _ in range(_ATTEMPTS):
        app = await _administered(graph_provider, user, connector_id, is_admin=is_admin)
        if app.get("status") == _DELETING:
            raise Refused("source_deleting")
        if not client_id.startswith(CLIENT_ID_PREFIX):
            raise Refused("invalid_request")
        slots = edition_services.custom_source_edition().credential_slots
        before = [c for c in app.get(CREDENTIALS_FIELD) or () if c != client_id]
        kept = [*before, client_id][-slots:]
        if await _save(graph_provider, connector_id, app, kept):
            return [c for c in before if c not in kept]
    raise Refused("server_busy")


async def detach(
    graph_provider: Any, user: Mapping[str, Any], connector_id: str, client_id: str, *, is_admin: bool,  # noqa: ANN401
) -> None:
    """Unbind a client: its next call is refused. An id the source does not hold changes nothing."""
    for _ in range(_ATTEMPTS):
        app = await _administered(graph_provider, user, connector_id, is_admin=is_admin)
        bound = list(app.get(CREDENTIALS_FIELD) or ())
        if client_id not in bound or await _save(graph_provider, connector_id, app, [c for c in bound if c != client_id]):
            return
    raise Refused("server_busy")


async def _administered(
    graph_provider: Any, user: Mapping[str, Any], connector_id: str, *, is_admin: bool,  # noqa: ANN401
) -> dict[str, Any]:
    """The source, for a person signed in (never a token) who is an admin of its org."""
    if user.get("isOAuth") is True or user.get("principalKind") != PRINCIPAL_HUMAN:
        raise Refused("wrong_credential")
    app = await _app(graph_provider, connector_id)
    if not is_admin or app is None or not user.get("orgId") or app.get("orgId") != user["orgId"] or not is_custom_source(app):
        raise Refused("not_found")
    return app


administered = _administered  # the admin routes pass the same gate


async def _app(graph_provider: Any, connector_id: str) -> dict[str, Any] | None:  # noqa: ANN401
    """Raising: a read that failed must not look like a source that is not there."""
    return await graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)


async def when_free(graph_provider: Any, write: Callable[[], Awaitable[bool]]) -> bool:  # noqa: ANN401
    """``write`` to the source's row, again for a few seconds while others hold it; then ``Refused``. A write that lost
    its turn has stored nothing."""
    tries = busy.Tries()
    while True:
        try:
            return await write()
        except Exception as error:
            if not (graph_provider.is_write_conflict(error) or graph_provider.is_transient_error(error, explicit=True)):
                raise
            if not tries.again():
                raise Refused("server_busy") from error
            await asyncio.sleep(random.uniform(0.05, 0.25))


async def _save(graph_provider: Any, connector_id: str, read: Mapping[str, Any], client_ids: list[str]) -> bool:  # noqa: ANN401
    """Only while the source's row still holds what was read, so that of two writers one starts again. A source that
    is gone is found by that next read."""
    return await when_free(graph_provider, lambda: graph_provider.update_node_fields_if_match(
        connector_id, CollectionNames.APPS.value, {CREDENTIALS_FIELD: client_ids},
        {CREDENTIALS_FIELD: read.get(CREDENTIALS_FIELD), "status": read.get("status"), "orgId": read["orgId"]},
    ))
