"""The admin routes of a custom source: ``/api/v1/connectors/{connectorId}/ingest-admin``.

For a person signed in who is an admin of the source's organization; no token of any kind. Who that is comes from the
request's authentication, never from what the caller sends. The credential routes are with the connector routes.
"""

from __future__ import annotations

import base64
import json
import re
from contextlib import AsyncExitStack, asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Protocol, TypeVar
from uuid import uuid4

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from app import edition_services
from app.api.middlewares.auth import (
    is_request_admin,
    require_interactive_session,
    require_scopes,
)
from app.config.constants.arangodb import CollectionNames
from app.config.constants.service import OAuthScopes
from app.connectors.api.permission_explain_router import _service as explain_service
from app.connectors.services.connector_intents import names_another_org
from app.connectors.sources.custom_source import (
    contract,
    credentials,
    entrance,
    problems,
    rules,
    sweep,
)
from app.connectors.sources.custom_source.entries import Invalid
from app.connectors.sources.custom_source.model import IngestContext
from app.connectors.sources.custom_source.writer import RequestRefused
from app.core.org_context import bound_org_id
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.services.featureflag.platform_settings import is_custom_sources_enabled
from app.services.graph_db.ingest_rows import INGEST_COLLECTIONS, ingest_rows_for
from app.services.janitor.node_call import NodeCallError
from app.services.permissions.errors import ViewerScopesUnavailable
from app.services.permissions.explain import ExplainNotFound
from app.utils.logger import create_logger
from app.utils.user_lookup import get_user_or_503

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.connectors.sources.custom_source.held import Confirmed
    from app.connectors.sources.custom_source.model import Entity, LedgerRow

logger = create_logger("custom_source_admin")

LIMITS = contract.LIMITS
ModelT = TypeVar("ModelT", bound=BaseModel)

_CONNECTOR_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_LIMIT_FIELD = "ingestItemLimit"
_NODES = {
    "item": CollectionNames.RECORDS.value,
    "container": CollectionNames.RECORD_GROUPS.value,
    "group": CollectionNames.GROUPS.value,
}

MESSAGES = {
    "invalid_request": "The request is not valid.",
    "not_found": "There is no such source.",
    "wrong_credential": "Sign in to manage this source.",
    "body_timeout": "The body did not arrive in time. Send the request again.",
    "not_supported_yet": "This is not supported yet.",
    "not_offered": "Full sync is not offered here.",
    "hold_changed": "What waits for a decision has changed. Read it again, then decide.",
    "source_deleting": "The source is being deleted.",
    "settings_changed": "The settings changed. Read them again, then save.",
    "body_too_large": "The request is too large.",
    "unsupported_media_type": "Send an uncompressed application/json body.",
    "if_match_required": "Read the settings first, then save.",
    "server_busy": "The server is busy. Send the request again later.",
}


def _refuse(code: str, message: str | None = None) -> HTTPException:
    status, retryable = contract.REQUEST_CODES[code]
    return HTTPException(
        status_code=status,
        detail={"reasonCode": code, "message": message or MESSAGES[code]},
        headers={"Retry-After": "1"} if retryable else None,
    )


_READ = [Depends(require_interactive_session), Depends(require_scopes(OAuthScopes.CONNECTOR_READ))]
_WRITE = [Depends(require_interactive_session), Depends(require_scopes(OAuthScopes.CONNECTOR_WRITE))]

router = APIRouter(prefix="/api/v1/connectors/{connector_id}/ingest-admin", tags=["Custom sources"])


async def _source(request: Request, connector_id: str, *, changes: bool = False) -> tuple[str, dict]:
    """The bound organization and its source, once the caller has passed. Everything but a token answers as a source that is not there."""
    # With the feature off, what exists can still be read and revoked, but not changed.
    if changes:
        entrance.refuse_where_not_offered()
    if changes and not await is_custom_sources_enabled(request.app.container.config_service(), on_unreadable="raise"):
        raise HTTPException(status_code=404, detail="Not Found")
    if not _CONNECTOR_ID.match(connector_id):
        raise _refuse("not_found")
    org_id = bound_org_id()
    if org_id is None:
        raise _refuse("not_found")
    try:
        app = await credentials.administered(
            request.app.state.graph_provider, request.state.user, connector_id, is_admin=is_request_admin(request),
        )
    except credentials.Refused as refused:
        raise _refuse(refused.code) from None
    # A store that does not scope its reads answers another organization's source too.
    if names_another_org(app, org_id):
        raise _refuse("not_found")
    return org_id, app


async def _body(request: Request, model: type[ModelT]) -> ModelT:
    """The body, read only after the caller has passed, and by the way in of every push."""
    who = SimpleNamespace(org_id=bound_org_id(), connector_id=request.path_params["connector_id"])
    try:
        async with AsyncExitStack() as stack:
            asked = (await entrance.enter(
                request, who, stack, entrance.process(request).reading, model, small=True,
                seconds=LIMITS["urgentBodySeconds"],
            )).parsed
    except HTTPException as refused:
        # The same refusal, in the words of these routes.
        code = refused.detail["reasonCode"]
        detail = {**refused.detail, "message": MESSAGES.get(code, refused.detail["message"])}
        raise HTTPException(refused.status_code, detail, refused.headers) from None
    if isinstance(asked, Invalid):
        raise _refuse("invalid_request")
    return asked


# ---------------------------------------------------------------- settings


def _etag(limit: object) -> str:
    return f'"{"none" if limit is None else int(limit)}"'


def _settings(response: Response, app: dict, limit: object) -> dict:
    response.headers["ETag"] = _etag(limit)
    # Set while the source waits for everything to be sent again; a restore from backup gives no reason of its own.
    waits = bool(app.get("resyncRequired"))
    return {
        "itemsPerSource": None if limit is None else int(limit),
        "reopenNeeded": waits,
        "reopenReason": (app.get("resyncReason") or "restore") if waits else None,
    }


@router.get("/settings", dependencies=_READ)
async def read_settings(connector_id: str, request: Request, response: Response) -> dict:
    _, app = await _source(request, connector_id)
    return _settings(response, app, app.get(_LIMIT_FIELD))


@router.put("/settings", dependencies=_WRITE)
async def save_settings(connector_id: str, request: Request, response: Response) -> dict:
    org_id, app = await _source(request, connector_id, changes=True)
    seen = request.headers.get("if-match")
    if seen is None:
        raise _refuse("if_match_required")
    asked = await _body(request, contract.SettingsRequest)
    stored = app.get(_LIMIT_FIELD)
    graph_provider = request.app.state.graph_provider
    # The write is conditional too: two saves that both read the old value cannot both succeed.
    try:
        saved = seen == _etag(stored) and await credentials.when_free(
            graph_provider, lambda: graph_provider.update_node_fields_if_match(
                connector_id, CollectionNames.APPS.value, {_LIMIT_FIELD: asked.itemsPerSource},
                {_LIMIT_FIELD: stored, "orgId": org_id},
            ),
        )
    except credentials.Refused as refused:
        raise _refuse(refused.code, refused.message) from None
    if not saved:
        raise _refuse("settings_changed")
    logger.info(
        "custom_source.settings_changed connector_id=%s org_id=%s user_id=%s",
        connector_id, org_id, request.state.user.get("userId"),
    )
    return _settings(response, app, asked.itemsPerSource)


# ---------------------------------------------------------------- one entry


async def _live_row(request: Request, org_id: str, connector_id: str, entity: Entity, external_id: str) -> LedgerRow:
    """The entry's ledger row, looked up by the organization and source that passed, never by an id alone."""
    node_id = rules.internal_id(org_id, connector_id, entity, external_id)
    graph = request.app.state.graph_provider
    async with _reading(graph) as tx:
        row = (await ingest_rows_for(graph).read_rows(tx, org_id, connector_id, [node_id])).get(node_id)
    if row is None or row.state != "live" or (row.org_id, row.connector_id) != (org_id, connector_id):
        raise _refuse("not_found", "There is no such entry in this source.")
    return row


@asynccontextmanager
async def _reading(graph_provider: object) -> AsyncIterator[str]:
    tx = await graph_provider.begin_transaction(read=list(INGEST_COLLECTIONS), write=[], explicit=True)
    try:
        yield tx
    finally:
        await graph_provider.rollback_transaction(tx)


def _cursor(node_id: str, last: tuple[str, str]) -> str:
    return base64.urlsafe_b64encode(json.dumps([node_id, *last]).encode()).decode()


def _after(cursor: str | None, node_id: str) -> tuple[str, str] | None:
    """A cursor holds a position in one entry's list and is refused for any other; the node's id names its source."""
    if cursor is None:
        return None
    try:
        node, kind, address = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        if node == node_id and isinstance(kind, str) and isinstance(address, str):
            return kind, address
    except (ValueError, TypeError):
        pass
    raise _refuse("invalid_request", "The cursor is not valid for this entry.")


@router.post("/readers", dependencies=_READ)
async def read_readers(connector_id: str, request: Request) -> dict:
    org_id, _ = await _source(request, connector_id)
    asked = await _body(request, contract.ReadersRequest)
    row = await _live_row(request, org_id, connector_id, asked.entity, asked.id)
    after = _after(asked.cursor, row.id)
    edges = await request.app.state.graph_provider.get_edges_to_node(
        f"{_NODES[asked.entity]}/{row.id}", CollectionNames.PERMISSION.value, raise_on_error=True,
    )
    # A grant made for an address carries it; one for a group or the organization has none.
    readers = sorted({(str(e.get("type") or "").lower(), e.get("pushAddress") or "") for e in edges})
    if after is not None:
        readers = [r for r in readers if r > after]
    page = readers[:asked.limit]
    more = len(readers) > len(page)
    answer: dict = {
        "entity": asked.entity,
        "id": asked.id,
        "readers": [{"type": kind, "email": address} if address else {"type": kind} for kind, address in page],
        "nextCursor": _cursor(row.id, page[-1]) if more else None,
        "hasMore": more,
    }
    if row.entity != "group":
        answer |= {"inheritFrom": row.inherit_from, "combine": row.combine}
    return answer


@router.post("/explain", dependencies=_READ)
async def explain_access(connector_id: str, request: Request) -> dict:
    """The same check as the connector's permission explain route, by the caller's own id and an address. The Node
    backend counts it against the same limit."""
    org_id, _ = await _source(request, connector_id)
    asked = await _body(request, contract.ExplainRequest)
    row = await _live_row(request, org_id, connector_id, asked.entity, asked.id)
    graph = request.app.state.graph_provider
    found = await graph.get_users_by_emails([rules.lower_address(asked.email)], org_id=org_id, raise_on_error=True)
    person = next(iter(found.values()), None)
    asker = await get_user_or_503(graph, request.state.user.get("userId"))
    asker_key = (asker or {}).get("id") or (asker or {}).get("_key")
    not_found = _refuse("not_found", "There is no such person or entry.")
    if person is None or not asker_key:
        raise not_found
    try:
        result = await explain_service(request, graph).explain(
            org_id, person.id, row.id, asker_key=asker_key, connector_id=connector_id,
        )
    except ExplainNotFound:
        raise not_found from None
    except (ViewerScopesUnavailable, PermissionVerificationUnavailableError):
        raise _refuse("server_busy") from None
    return result.as_dict()


# ---------------------------------------------------------------- held addresses and problems


class HeldStore(Protocol):
    """What the held-address routes need of the stores. Every call names the organization and the source."""

    async def page(self, org_id: str, connector_id: str, after: str, limit: int) -> tuple[list[tuple[str, str]], str | None]:
        """``(address, seen)`` of the addresses the source waits for that can be confirmed, among the next ``limit``
        after ``after``, and where to go on (None: done)."""
        ...

    async def confirm(self, org_id: str, connector_id: str, address: str, seen: str, confirmed_by: str) -> Confirmed:
        """The account that ``seen`` was taken from gets what waits for it."""
        ...


def held_store(request: Request) -> HeldStore:
    # imported here: a process that never serves these routes loads no row store
    from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
    from app.connectors.sources.custom_source.held import Held

    store = GraphDataStore(logger, request.app.state.graph_provider)
    return Held(store, request.app.container.config_service())


@asynccontextmanager
async def _asking() -> AsyncIterator[None]:
    """The user service that does not answer as agreed is a busy server: nothing is assumed."""
    try:
        yield
    except (httpx.HTTPError, NodeCallError):
        logger.warning("custom_source.held_addresses_not_answered")
        raise _refuse("server_busy") from None


def _query_limit(request: Request) -> int:
    text = request.query_params.get("limit", str(LIMITS["pageSize"]))
    if not (text.isascii() and text.isdigit() and len(text) <= 4 and 1 <= int(text) <= LIMITS["pageSize"]):
        raise _refuse("invalid_request")
    return int(text)


@router.get("/held-emails", dependencies=_READ)
async def list_held_emails(connector_id: str, request: Request) -> dict:
    org_id, _ = await _source(request, connector_id)
    limit = _query_limit(request)
    # A cursor names its source, as one of readers names its entry.
    after = _after(request.query_params.get("cursor"), connector_id)
    async with _asking():
        found, more = await held_store(request).page(org_id, connector_id, after[1] if after else "", limit)
    return {
        "heldEmails": [{"email": address, "released": True, "seen": seen} for address, seen in found],
        "nextCursor": _cursor(connector_id, ("held", more)) if more else None,
        "hasMore": more is not None,
    }


@router.post("/held-emails/confirm", dependencies=_WRITE)
async def confirm_held_email(connector_id: str, request: Request) -> dict:
    org_id, _ = await _source(request, connector_id, changes=True)
    asked = await _body(request, contract.ConfirmHeldEmailRequest)
    user_id = request.state.user.get("userId")
    async with _asking():
        result = await held_store(request).confirm(
            org_id, connector_id, rules.lower_address(asked.email), asked.seen, user_id,
        )
    # The record of who let an address through; the address itself is not logged.
    logger.info(
        "custom_source.held_email_confirmed connector_id=%s org_id=%s user_id=%s result=%s",
        connector_id, org_id, user_id, result,
    )
    return {"email": asked.email, "result": result}


@router.get("/problems", dependencies=_READ)
async def list_problems(connector_id: str, request: Request) -> dict:
    org_id, _ = await _source(request, connector_id)
    graph = request.app.state.graph_provider
    try:
        return await problems.page(
            graph, ingest_rows_for(graph), org_id, connector_id,
            request.query_params.get("cursor"), request.query_params.get("limit"),
        )
    except problems.BadQuery as bad:
        raise _refuse("invalid_request", bad.message) from None
    except problems.ShownUnreadable:
        raise _refuse("server_busy") from None


# ---------------------------------------------------------------- full sync


@router.get("/full-sync", dependencies=_READ)
async def read_full_sync(connector_id: str, request: Request) -> dict:
    """The full sync that waits for a decision, and the last one if it failed."""
    org_id, _ = await _source(request, connector_id)
    writer = getattr(request.app.state, "custom_source_writer", None)
    sessions = [] if writer is None else await sweep.sessions_of(writer, org_id, connector_id)
    held = sweep.in_step(sessions, "held")
    last = max(sessions, key=lambda s: s.round, default=None)
    failed = None if last is None or sweep.view(last)["state"] != "failed" else sweep.view(last)
    return {"held": None if held is None else sweep.view(held), "failed": failed}


@router.post("/full-sync/{hold_id}/decision", dependencies=_WRITE)
async def decide_full_sync(connector_id: str, hold_id: str, request: Request) -> dict:
    org_id, _ = await _source(request, connector_id, changes=True)
    asked = await _body(request, contract.FullSyncDecisionRequest)
    capabilities = await edition_services.custom_source_edition().capabilities(org_id)
    if sweep.CAPABILITY not in capabilities:
        raise _refuse("not_offered")
    writer = getattr(request.app.state, "custom_source_writer", None)
    if writer is None:
        raise _refuse("server_busy")
    user_id = str(request.state.user.get("userId"))
    ctx = IngestContext(org_id, connector_id, user_id, "", str(uuid4()), capabilities)
    try:
        session = await sweep.decide(writer, ctx, hold_id, asked.decision)
    except RequestRefused as refused:
        raise _refuse(refused.code) from None
    logger.info(
        "custom_source.full_sync_decision connector_id=%s org_id=%s user_id=%s hold_id=%s decision=%s",
        connector_id, org_id, user_id, session.hold_id, asked.decision,
    )
    if sweep.view(session)["state"] == "sweeping":
        sweep.start(entrance.process(request).writes, writer, ctx, session.session_id)
    return sweep.view(session)


# ---------------------------------------------------------------- what needs background jobs


async def _not_yet(request: Request, connector_id: str, model: type[BaseModel], *, changes: bool = False) -> None:
    await _source(request, connector_id, changes=changes)
    await _body(request, model)
    raise _refuse("not_supported_yet")


@router.post("/credentials/{client_id}/revoke-and-close", dependencies=_WRITE)
async def revoke_and_close(connector_id: str, client_id: str, request: Request) -> None:
    """Changes nothing yet; revoking the credential is the ``DELETE`` route."""
    await _not_yet(request, connector_id, contract.RevokeAndCloseRequest)


@router.post("/reopen", dependencies=_WRITE)
async def reopen(connector_id: str, request: Request) -> None:
    await _not_yet(request, connector_id, contract.ReopenRequest, changes=True)
