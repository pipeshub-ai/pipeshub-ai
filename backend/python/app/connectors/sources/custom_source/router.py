"""The push routes of a custom source: ``/api/v1/connectors/{connectorId}/ingest``.

With ``ENABLE_CUSTOM_SOURCES`` off the routes do not match. Every call is bound to
one source before anything is read or answered; org and source come from that
binding only.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from functools import partial
from typing import TYPE_CHECKING

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.routing import Match

from app.api.middlewares.auth import deny_service_tokens
from app.api.middlewares.ingest_scope import SWITCH_IN_SCOPE, accepts_ingest_token
from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.connectors.core.sync.progress_view import indexing_groups
from app.connectors.sources.custom_source import attributes as schemas
from app.connectors.sources.custom_source import (
    contract,
    credentials,
    problems,
    rules,
    sweep,
    watch,
)
from app.connectors.sources.custom_source.entrance import Process as _Process
from app.connectors.sources.custom_source.entrance import (
    enter,
    refuse_where_not_offered,
)
from app.connectors.sources.custom_source.entrance import place as _place
from app.connectors.sources.custom_source.entrance import process as _process
from app.connectors.sources.custom_source.entrance import refuse as _refuse
from app.connectors.sources.custom_source.entries import Decoded, Invalid
from app.connectors.sources.custom_source.model import UNSET
from app.connectors.sources.custom_source.problems import ENTRY_MESSAGES
from app.connectors.sources.custom_source.upload_routes import Steps, add_upload_routes
from app.connectors.sources.custom_source.upload_storage import (
    StorageBusy,
    StorageRejected,
    UploadStorage,
)
from app.connectors.sources.custom_source.writer import RequestRefused
from app.core.org_context import spawn_in_request
from app.modules.record_metadata.schemas import SchemaRuleError
from app.services.featureflag.platform_settings import (
    PLATFORM_SETTINGS_KEY,
    is_custom_sources_enabled,
)
from app.services.graph_db.ingest_rows import INGEST_COLLECTIONS, ingest_rows_for
from app.services.storage_documents import StorageUploadError, parse_upload_limit
from app.utils.error_class import log_failure
from app.utils.logger import create_logger

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterable

    from fastapi import FastAPI
    from starlette.types import ASGIApp, Receive, Scope, Send

    from app.connectors.sources.custom_source.model import (
        IngestContext,
        LedgerRow,
        Outcome,
    )

logger = create_logger("custom_source_routes")

LIMITS = contract.LIMITS
START_SECONDS = 25.0
"""No group of entries is started after this long."""
COUNTS_SECONDS = 60.0
COUNTS_KEPT = 10_000
# Bodies of pushes that add content, decoded at once per process.
_CONNECTOR_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_PUSH_PATH = re.compile(r"^/api/v1/connectors/[^/]+/ingest(?:/.*)?$")
_FLAG = SWITCH_IN_SCOPE
_ENTITIES = ("item", "container", "group")

_RETRY_AFTER = {"access_applying": 10, "entity_deleting": 10, "too_many_uploads": 60}


# ---------------------------------------------------------------- the gate


class _GatedRoute(watch.WatchedRoute):
    def matches(self, scope: Scope) -> tuple[Match, Scope]:
        if scope.get(_FLAG) is not True:
            return Match.NONE, {}
        return super().matches(scope)


class _FlagMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and _PUSH_PATH.match(scope.get("path", "")):
            try:
                refuse_where_not_offered()
            except HTTPException as refusal:
                await JSONResponse({"detail": refusal.detail}, refusal.status_code)(scope, receive, send)
                return
            try:
                config = scope["app"].container.config_service()
                # Settings kept per organization cannot be read before sign-in, which weighs the switch for the
                # token's organization (``weigh_push_switch``).
                if getattr(config, "settings_per_organization", False) is True:
                    scope[_FLAG] = False
                else:
                    scope[_FLAG] = await is_custom_sources_enabled(config) is True
            except Exception as e:
                logger.warning("custom_source.flag_unreadable error_type=%s", type(e).__name__)
                scope[_FLAG] = False
        await self.app(scope, receive, send)


ingest_router = APIRouter(
    prefix="/api/v1/connectors/{connectorId}/ingest",
    tags=["Custom sources"],
    route_class=_GatedRoute,
    # Never a service token. Which client may push to the source is ``_bind``'s.
    dependencies=[Depends(deny_service_tokens)],
)


def install_ingest_routes(app: FastAPI) -> None:
    """The push routes and the gate they need. Add the gate after authentication so it runs first."""
    app.include_router(ingest_router)
    app.add_middleware(_FlagMiddleware)


# ---------------------------------------------------------------- what a request needs


@dataclass
class _Counted:
    values: dict[str, int]
    at: float
    taken: float


async def _bind(request: Request) -> IngestContext:
    """The caller's source. Nothing is read or answered before this passes."""
    connector_id = request.path_params["connectorId"]
    if not _CONNECTOR_ID.match(connector_id):
        raise _refuse("not_found")
    try:
        ctx = await credentials.bind(request, connector_id)
    except credentials.Refused as refused:
        raise _refuse(refused.code) from None
    if not (ctx.org_id and ctx.client_id) or ctx.connector_id != connector_id:
        raise _refuse("not_found")
    return ctx


def _writer(request: Request) -> object:
    writer = getattr(request.app.state, "custom_source_writer", None)
    if writer is None:
        raise _refuse("server_busy", retry_after=30)
    return writer


async def _source_doc(request: Request, ctx: IngestContext) -> dict:
    found = await request.app.state.graph_provider.get_nodes_by_field_in(
        CollectionNames.APPS.value, "_key", [ctx.connector_id], None, raise_on_error=True
    )
    doc = next((d for d in found or [] if d.get("orgId") == ctx.org_id), None)
    if doc is None:
        raise _refuse("not_found")
    return doc


def _flags(doc: dict) -> dict:
    out: dict = {}
    if doc.get("resyncRequired"):
        out["resyncRequired"] = True
    if doc.get("restoreId"):
        out["restoreId"] = doc["restoreId"]
    return out


async def _served(request: Request, ctx: IngestContext, *, paused_too: bool = False) -> dict:
    """The source of a push. While it is paused nothing is taken whole; entry pushes pass ``paused_too``, and the
    writer then takes only what takes access away."""
    doc = await _source_doc(request, ctx)
    if not paused_too and doc.get("isActive") is False:
        raise _refuse("source_paused")
    return doc


# ---------------------------------------------------------------- answers


def _message(code: str) -> str:
    # An edition may add codes of its own.
    return ENTRY_MESSAGES.get(code, "The entry was not saved as asked.")


def _error(code: str, *, retryable: bool, details: dict | None = None, field_errors: object = ()) -> dict:
    details = dict(details or {})
    field_errors = list(field_errors or ())
    text = details.pop("message", None) or _message(code)
    if field := details.pop("field", None):
        field_errors.append({"field": field, "message": text})
    error: dict = {"code": code, "message": text, "retryable": retryable}
    if retryable:
        error["retryAfterSeconds"] = _RETRY_AFTER.get(code, 1)
    if details:
        error["details"] = details
    if field_errors:
        error["fieldErrors"] = field_errors
    return error


def _named(index: int, entity: str | None, external_id: str | None) -> dict:
    out: dict = {"index": index}
    if entity:
        out["entity"] = entity
    if external_id is not None:
        out["id"] = external_id
    return out


def _result(ctx: IngestContext, index: int, outcome: Outcome) -> dict:
    out = _named(index, outcome.entity, outcome.external_id)
    for name in ("content", "access", "result"):
        if (value := getattr(outcome, name)) is not None:
            out[name] = value
    if outcome.entity == "item" and {outcome.content, outcome.access} & {"applied", "unchanged", "applying"}:
        out["recordId"] = rules.internal_id(ctx.org_id, ctx.connector_id, "item", outcome.external_id)
    if outcome.warnings:
        out["warnings"] = [{"code": w.code, **({"ref": w.ref} if w.ref else {})} for w in outcome.warnings]
    if problem := outcome.error:
        out["error"] = _error(problem.code, retryable=problem.retryable, details=problem.details)
    return out


def _answer(results: list[dict], doc: dict) -> dict:
    return {"failed": sum("error" in r for r in results), "results": results, **_flags(doc)}


async def _push(request: Request, route: str, write: str, *, urgent: bool = False) -> dict:
    """One batch: bind, read, take a place, decode, write, answer. ``write`` names the writer's method."""
    ctx = await _bind(request)
    state = _process(request)
    async with AsyncExitStack() as stack:
        entered = await enter(
            request, ctx, stack, state.places, route, urgent=urgent,
            check=partial(_served, request, ctx, paused_too=True),
        )
        decoded, doc, received, work = entered.parsed, entered.checked, entered.received, entered.work
        watch.place_waited(watch.route_of("/ingest" + route), time.monotonic() - received)
        results = {
            r.index: {
                **_named(r.index, r.entity, r.external_id),
                "error": _error(r.code, retryable=contract.ENTRY_CODES[r.code], field_errors=r.field_errors),
            }
            for r in decoded.refused
        }
        changes = decoded.changes
        if session := decoded.session:
            if sweep.CAPABILITY not in ctx.capabilities:
                raise _refuse("not_offered")
            changes = tuple((index, replace(change, session=session)) for index, change in changes)
        paused = doc.get("isActive") is False
        if route == "/items" and changes:
            changes, unfit = await _typed(request, ctx, changes, paused=paused)
            results |= unfit
        if changes:
            outcomes = await _write(
                state, getattr(_writer(request), write), ctx, [change for _, change in changes],
                received + START_SECONDS, work,
            )
            for (index, _), outcome in zip(changes, outcomes, strict=True):
                results[index] = _result(ctx, index, outcome)
            # The source was resumed after we read it: declare now what was skipped above.
            if route == "/items" and paused and any(o.content == "applied" for o in outcomes):
                try:
                    await _schemas(request).ensure_standard(ctx.org_id, ctx.connector_id)
                except Exception as e:
                    # The items are saved: their answers are not lost. The next push of items declares.
                    logger.warning(
                        "custom_source.standard_undeclared connector_id=%s error_type=%s", ctx.connector_id, type(e).__name__
                    )
        if session:
            await _mark_seen(request, ctx, session, decoded, results.values())
    watch.log_write(ctx.connector_id, ctx.client_id, watch.route_of("/ingest" + route), results.values(),
                    request.headers.get("content-length"), time.monotonic() - received)
    answer = _answer([results[i] for i in sorted(results)], doc)
    try:
        answer["resendNeeded"] = await problems.resend_needed(
            request.app.state.graph_provider, ctx.org_id, ctx.connector_id
        )
    except Exception as e:
        # The batch is saved: its answers are not lost for a count, which is left out.
        logger.warning("custom_source.resend_unknown connector_id=%s error_type=%s", ctx.connector_id, type(e).__name__)
    return answer


async def _write(
    state: _Process, method: Callable, ctx: IngestContext, changes: list, deadline: float, work: set[asyncio.Task],
) -> list[Outcome]:
    """The writer stops by itself at ``deadline`` and says what it saved, so it is never cancelled: a request that
    is given up leaves it running. In ``work``, the set of the request's place, it keeps that place until it ends."""
    task = spawn_in_request(method(ctx, changes, deadline=deadline), name="custom-source-write")
    state.writes.add(task)
    work.add(task)
    task.add_done_callback(state.writes.discard)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.wait({task})
        raise
    except RuntimeError as e:
        # The writer refuses a whole request with a ``code``.
        if (code := getattr(e, "code", None)) in contract.REQUEST_CODES:
            raise _refuse(code, getattr(e, "message", None)) from None
        raise


@ingest_router.post("/groups")
@accepts_ingest_token
async def push_groups(request: Request) -> dict:
    return await _push(request, "/groups", "apply")


@ingest_router.post("/containers")
@accepts_ingest_token
async def push_containers(request: Request) -> dict:
    return await _push(request, "/containers", "apply")


@ingest_router.post("/items")
@accepts_ingest_token
async def push_items(request: Request) -> dict:
    return await _push(request, "/items", "apply")


@ingest_router.post("/items/access")
@accepts_ingest_token
async def push_item_access(request: Request) -> dict:
    return await _push(request, "/items/access", "apply", urgent=True)


@ingest_router.post("/delete")
@accepts_ingest_token
async def push_delete(request: Request) -> dict:
    return await _push(request, "/delete", "delete", urgent=True)


@ingest_router.post("/access/changes")
@accepts_ingest_token
async def push_access_changes(request: Request) -> dict:
    return await _push(request, "/access/changes", "change_access", urgent=True)


async def _full_sync(request: Request) -> IngestContext:
    """Where full sync is not offered it is said so to the source's own client, so it can tell this from a wrong
    address."""
    ctx = await _bind(request)
    if sweep.CAPABILITY not in ctx.capabilities:
        raise _refuse("not_offered")
    return ctx


@ingest_router.post("/sessions", responses={201: {"description": "Opened by this request."}})
@accepts_ingest_token
async def open_full_sync(request: Request) -> JSONResponse:
    ctx = await _full_sync(request)
    async with AsyncExitStack() as stack:
        entered = await enter(
            request, ctx, stack, _process(request).places, contract.SessionRequest, small=True,
            check=partial(_served, request, ctx),
        )
        if isinstance(entered.parsed, Invalid):
            raise _refuse("invalid_request", fieldErrors=list(entered.parsed.fields))
        session, created = await _session_call(sweep.open_session(_writer(request), ctx, entered.parsed.syncId))
    headers = {"Location": f"{request.url.path}/{session.session_id}"} if created else None
    return JSONResponse(sweep.view(session), status_code=201 if created else 200, headers=headers)


@ingest_router.get("/sessions/{sessionId}")
@accepts_ingest_token
async def read_full_sync(request: Request) -> dict:
    ctx = await _full_sync(request)
    async with _place(_process(request).reading, ctx):
        return sweep.view(await _session_call(
            sweep.read_session(_writer(request), ctx, request.path_params["sessionId"])
        ))


@ingest_router.post("/sessions/{sessionId}/complete")
@accepts_ingest_token
async def complete_full_sync(request: Request) -> dict:
    ctx = await _full_sync(request)
    async with AsyncExitStack() as stack:
        entered = await enter(
            request, ctx, stack, _process(request).places, contract.SessionCompleteRequest, small=True,
            check=partial(_served, request, ctx, paused_too=True),
        )
        if isinstance(entered.parsed, Invalid):
            raise _refuse("invalid_request", fieldErrors=list(entered.parsed.fields))
        session = await _session_call(sweep.complete(
            _writer(request), ctx, request.path_params["sessionId"], entered.parsed.counts.model_dump(),
        ))
    answer = sweep.view(session)
    if answer["state"] == "sweeping":
        sweep.start(_process(request).writes, _writer(request), ctx, session.session_id)
    return answer


@ingest_router.post("/sessions/{sessionId}/abort")
@accepts_ingest_token
async def abort_full_sync(request: Request) -> dict:
    ctx = await _full_sync(request)
    async with _place(_process(request).places, ctx):
        return sweep.view(await _session_call(
            sweep.abort(_writer(request), ctx, request.path_params["sessionId"])
        ))


add_upload_routes(ingest_router, Steps(
    bind=_bind, enter=enter, served=_served, process=_process, writer=_writer,
    refuse=_refuse, error=_error, named=_named, answer=_answer,
))


# ---------------------------------------------------------------- attributes


def _schemas(request: Request) -> schemas.Schemas:
    return schemas.Schemas(request.app.container.config_service())


@asynccontextmanager
async def _definitions_reachable(ctx: IngestContext) -> AsyncIterator[None]:
    """A definition that cannot be read is not one that does not exist: nothing is stored unchecked."""
    try:
        yield
    except (schemas.Unchangeable, SchemaRuleError, HTTPException):
        raise
    except Exception as e:
        logger.warning("custom_source.schema_unreachable connector_id=%s error_type=%s", ctx.connector_id, type(e).__name__)
        raise _refuse("server_busy", retry_after=5) from None


async def _typed(
    request: Request, ctx: IngestContext, changes: list, *, paused: bool,
) -> tuple[list, dict[int, dict]]:
    """The items with their values checked and times as numbers, and the answers of those that do not fit."""
    declared = _schemas(request)
    good, refused, versions = [], {}, {}
    async with _definitions_reachable(ctx):
        if not paused:  # nothing is declared for a paused source: its pushes only take away
            await declared.ensure_standard(ctx.org_id, ctx.connector_id)
        for index, change in changes:
            content = change.content
            if content.fields is not UNSET and content.fields:
                content = replace(content, fields=schemas.normalise_standard(content.fields))
            if content.attributes is not UNSET and content.attributes:
                version = content.attributes["schema_version"]
                if version not in versions:
                    versions[version] = await declared.fields(ctx.org_id, ctx.connector_id, version)
                try:
                    if versions[version] is None:
                        raise schemas.BadValue("attributes.schemaVersion", "This version of the schema is not declared.")
                    values, sent = schemas.normalise_values(versions[version], content.attributes["values"])
                except schemas.BadValue as bad:
                    refused[index] = {
                        **_named(index, change.entity, change.external_id),
                        "error": _error(
                            "attribute_invalid", retryable=False,
                            field_errors=[{"field": bad.field, "message": bad.message}],
                        ),
                    }
                    continue
                content = schemas.with_values(content, values, sent)
            good.append((index, replace(change, content=content)))
    return good, refused


async def _mark_seen(
    request: Request, ctx: IngestContext, session: str, decoded: Decoded, results: Iterable[dict],
) -> None:
    """A full sync must not take what was sent and not saved. If the session is closed, a request that saved entries
    still answers for them, and one that saved nothing fails. If the store fails, see ``_noted``."""
    results = list(results)
    keys = [
        (r["entity"], r["id"]) for r in results
        if "entity" in r and "id" in r and r.get("error", {}).get("code") not in (None, "not_processed", "source_paused")
    ]
    bad = [refused.bad_id for refused in decoded.refused if refused.bad_id]
    if keys or bad or not decoded.changes:
        try:
            await _noted(_writer(request), ctx, session, keys, bad)
        except RequestRefused as refused:
            saved = {"applied", "applying", "unchanged"}
            if not any(saved & {r.get("content"), r.get("access"), r.get("result")} for r in results):
                raise _refuse(refused.code) from None
            logger.warning(
                "custom_source.full_sync_not_noted connector_id=%s reason=%s", ctx.connector_id, refused.code
            )


async def _noted(writer: object, ctx: IngestContext, session: str, keys: list, bad: list) -> None:
    """``seen_in_session``, tried again when the store fails. If it cannot be done, the whole request is to be sent
    again, whatever it saved: the full sync would otherwise not hear of these entries."""
    for attempt in range(3):
        try:
            await writer.seen_in_session(ctx, session, keys, bad)
            return
        except RequestRefused:
            raise
        except Exception as e:
            if attempt == 2:
                log_failure(
                    logger, "custom_source.full_sync_not_noted", e, level=logging.WARNING,
                    include_error_text=False, connector_id=ctx.connector_id,
                )
                raise _refuse("server_busy", retry_after=10) from None
            await asyncio.sleep(0.1 * 2 ** attempt)


async def _session_call(call: Awaitable) -> object:
    try:
        return await call
    except RequestRefused as refused:
        raise _refuse(refused.code, retry_after=30 if refused.code == "session_open" else None) from None


@ingest_router.put("/schema")
@accepts_ingest_token
async def declare_schema(request: Request) -> dict:
    ctx = await _bind(request)
    async with AsyncExitStack() as stack:
        entered = await enter(
            request, ctx, stack, _process(request).places, contract.SchemaRequest, small=True,
            check=partial(_served, request, ctx),
        )
        asked = entered.parsed
        if isinstance(asked, Invalid):
            raise _schema_refusal(asked)
        try:
            async with _definitions_reachable(ctx):
                return await _schemas(request).declare(ctx.org_id, ctx.connector_id, asked.properties)
        except schemas.Unchangeable as e:
            raise _refuse("invalid_request", fieldErrors=[{"field": e.field, "message": e.message}]) from None
        except SchemaRuleError as e:
            raise _refuse("invalid_request", fieldErrors=[{"field": e.property, "message": e.message}]) from None


def _schema_refusal(wrong: Invalid) -> HTTPException:
    """The first thing wrong with a declared set, naming its field."""
    first = wrong.first
    where = [str(part) for part in first["loc"]]
    if named := (first.get("ctx") or {}).get("field"):
        where.append(named)
    code = "not_supported_yet" if first["type"] == "not_supported_yet" else "invalid_request"
    return _refuse(code, fieldErrors=[{"field": ".".join(where), "message": first["msg"]}])


@ingest_router.get("/schema")
@accepts_ingest_token
async def read_schema(request: Request) -> dict:
    ctx = await _bind(request)
    asked = request.query_params.get("schemaVersion")
    if asked is not None and not (asked.isascii() and asked.isdigit() and len(asked) <= 4 and 1 <= int(asked) <= 1000):
        raise _refuse("invalid_request", fieldErrors=[{"field": "schemaVersion", "message": "Takes 1 to 1000."}])
    async with _place(_process(request).reading, ctx):
        await _source_doc(request, ctx)
        async with _definitions_reachable(ctx):
            found = await _schemas(request).get(ctx.org_id, ctx.connector_id, int(asked) if asked else None)
    if found is None:
        raise _refuse("not_found", "No such version of the schema.")
    return found


# ---------------------------------------------------------------- the source


# Each capability of ``GET /`` and the routes under ``/ingest`` it is carried out by: it is false until all of them
# are registered, whatever an edition grants.
CAPABILITY_ROUTES: dict[str, tuple[str, ...]] = {
    "groups": ("/groups",),
    "orgGrants": ("/containers", "/items"),
    "combineAll": ("/containers", "/items"),
    "fullSync": ("/sessions", "/sessions/{sessionId}", "/sessions/{sessionId}/complete", "/sessions/{sessionId}/abort"),
    "listFiles": ("/uploads", "/uploads/complete", "/uploads/abort"),
    "attributes": ("/schema",),
    "attributeFilters": ("/schema",),
    "uploads": ("/uploads", "/uploads/complete", "/uploads/abort"),
}


def _built(capability: str) -> bool:
    registered = {route.path.removeprefix(ingest_router.prefix) for route in ingest_router.routes}
    return registered.issuperset(CAPABILITY_ROUTES[capability])


@ingest_router.get("")
@accepts_ingest_token
async def read_source(request: Request) -> dict:
    ctx = await _bind(request)
    state = _process(request)
    async with _place(state.reading, ctx):
        doc = await _source_doc(request, ctx)
        counts = await _counts(request, state, ctx)
        totals = doc.get("ingestTotals") or {}
        if isinstance(totals, str):
            totals = json.loads(totals)
        granted = {
            "groups": "groups" in ctx.capabilities,
            "orgGrants": "orgGrants" in ctx.capabilities and bool(doc.get("orgGrantsAllowed")),
            "combineAll": "combineAll" in ctx.capabilities,
            "fullSync": sweep.CAPABILITY in ctx.capabilities,
            # Upload routes alone do not make it true: the fields that name a list are still refused.
            "listFiles": not {"grantsRef", "membersRef"} & set(contract.RESERVED_FIELDS),
            "attributes": True,
            # Declared attributes are checked, stored and answered to the source. No person is shown one or can filter by one yet.
            "attributeFilters": False,
            "uploads": await _signs_links(request, state, ctx),
        }
        opened = None
        writer = getattr(request.app.state, "custom_source_writer", None)
        if sweep.CAPABILITY in ctx.capabilities and writer is not None and (
            found := sweep.in_step(await sweep.sessions_of(writer, ctx.org_id, ctx.connector_id), "open")
        ):
            opened = sweep.view(found)
        return {
            "state": "paused" if doc.get("isActive") is False else "active",
            "openSession": opened,
            "resendNeeded": await problems.resend_needed(request.app.state.graph_provider, ctx.org_id, ctx.connector_id),
            "counts": {
                "live": int(totals.get("items", 0)),
                **counts.values,
                "at": _iso(counts.at),
            },
            "capabilities": {name: offered and _built(name) for name, offered in granted.items()},
            "limits": await _limits(request, doc),
            **_flags(doc),
        }


async def _limits(request: Request, doc: dict) -> dict:
    names = (
        "requestBytes", "requestsInFlight", "itemsPerRequest", "grantsPerRequest", "inlineBytes", "attributeBytes",
        "imgTagsPerText",
        "itemGrants", "inlineList", "changeEntries", "unfinishedUploads", "urgentRequestBytes", "factsBytes",
        "peoplePerItem", "linksPerItem", "containerLevels", "unfinishedUploadBytesPerOrg", "jsonContainers",
        "namesPerObject",
    )
    limits = {name: LIMITS[name] for name in names}
    try:
        settings = await request.app.container.config_service().get_config(
            PLATFORM_SETTINGS_KEY, default={}, raise_on_error=True
        )
    except Exception as e:
        logger.warning("custom_source.file_limit_unreadable error_type=%s", type(e).__name__)
        raise _refuse("server_busy", retry_after=10) from None
    limits["fileBytes"] = parse_upload_limit(settings)
    if doc.get("ingestItemLimit") is not None:
        limits["itemsPerSource"] = int(doc["ingestItemLimit"])
    return limits


async def _signs_links(request: Request, state: _Process, ctx: IngestContext) -> bool:
    """Whether storage gives this organization a link to send a file to: a client must know before it sends one.

    Signing a link stores nothing. What cannot be asked now is answered ``False`` and asked again next time."""
    org_id = str(ctx.org_id)
    known = state.signing.get(org_id)
    if known and time.monotonic() - known[1] < COUNTS_SECONDS:
        return known[0]
    try:
        await UploadStorage(request.app.container.config_service(), logger).sign(
            org_id, connectorId=ctx.connector_id, uploadId="capability-probe", extension="txt", size=1,
            sha256=hashlib.sha256(b"x").hexdigest(),
        )
        signs = True
    except StorageRejected:
        signs = False
    except (StorageBusy, StorageUploadError, ValueError, KeyError) as e:
        logger.warning("custom_source.signing_unknown connector_id=%s error_type=%s", ctx.connector_id, type(e).__name__)
        return False
    state.signing.pop(org_id, None)
    while len(state.signing) >= COUNTS_KEPT:
        del state.signing[next(iter(state.signing))]
    state.signing[org_id] = (signs, time.monotonic())
    return signs


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


async def _counts(request: Request, state: _Process, ctx: IngestContext) -> _Counted:
    """Indexing counts, worked out at most once a minute and only for a source somebody asks about. The first
    question waits for them; later ones are answered with the last counts while new ones are worked out."""
    key = (str(ctx.org_id), ctx.connector_id)
    counted = state.counts.get(key)
    if counted and time.monotonic() - counted.taken < COUNTS_SECONDS:
        return counted
    task = state.counting.get(key)
    if task is None:
        task = spawn_in_request(_count(request.app.state.graph_provider, state, key), name="custom-source-counts")
        state.counting[key] = task
        task.add_done_callback(lambda done: _counted_done(state, key, done))
    return counted or await asyncio.shield(task)


async def _count(graph_provider: object, state: _Process, key: tuple[str, str]) -> _Counted:
    connector_id = key[1]
    # By connector id: the connector's stats follow record groups, so an item under none would be missed.
    # The caller has already read the source's own document under this org (``_source_doc``).
    try:
        statuses = await graph_provider.count_connector_records_by_status(
            connector_id, [status.value for status in ProgressStatus]
        )
    except Exception as e:
        logger.warning("custom_source.counts_unreadable connector_id=%s error_type=%s", connector_id, type(e).__name__)
        raise _refuse("server_busy", retry_after=10) from None
    counted = _Counted(
        indexing_groups(statuses),
        at=time.time(), taken=time.monotonic(),
    )
    state.counts.pop(key, None)
    while len(state.counts) >= COUNTS_KEPT:
        del state.counts[next(iter(state.counts))]
    state.counts[key] = counted
    return counted


def _counted_done(state: _Process, key: tuple[str, str], task: asyncio.Task) -> None:
    state.counting.pop(key, None)
    if not task.cancelled() and (error := task.exception()):
        logger.warning("custom_source.counts_failed connector_id=%s error_type=%s", key[1], type(error).__name__)


# ---------------------------------------------------------------- status and problems


@asynccontextmanager
async def _reading(graph_provider: object) -> AsyncIterator[str]:
    tx = await graph_provider.begin_transaction(read=list(INGEST_COLLECTIONS), write=[], explicit=True)
    try:
        yield tx
    finally:
        await graph_provider.rollback_transaction(tx)


async def _records(graph_provider: object, ctx: IngestContext, ids: list[str]) -> dict[str, dict]:
    if not ids:
        return {}
    found = await graph_provider.get_nodes_by_field_in(
        CollectionNames.RECORDS.value, "_key", ids,
        ["id", "orgId", "connectorId", "indexingStatus", "reason"], raise_on_error=True,
    )
    records = {
        d["id"]: d for d in found or []
        if d.get("orgId") == ctx.org_id and d.get("connectorId") == ctx.connector_id
    }
    try:
        await problems.shown_as(records, graph_provider)
    except problems.ShownUnreadable as e:
        logger.warning("custom_source.shown_state_unreadable connector_id=%s error_type=%s", ctx.connector_id, e)
        raise _refuse("server_busy", retry_after=10) from None
    return records


@ingest_router.post("/status")
@accepts_ingest_token
async def read_status(request: Request) -> dict:
    ctx = await _bind(request)
    async with AsyncExitStack() as stack:
        entered = await enter(
            request, ctx, stack, _process(request).reading, contract.StatusRequest, small=True,
            check=partial(_served, request, ctx, paused_too=True),
        )
        asked, doc = entered.parsed, entered.checked
        if isinstance(asked, Invalid):
            named = [error for error in asked.fields if error["field"]]
            raise _refuse(
                "invalid_request", f"Ask for 1 to {LIMITS['itemsPerRequest']} ids in items, containers and groups.",
                **({"fieldErrors": named} if named else {}),
            )
        wanted = [
            (index, entity, external_id, rules.internal_id(ctx.org_id, ctx.connector_id, entity, external_id))
            for entity in _ENTITIES
            for index, external_id in enumerate(getattr(asked, f"{entity}s") or [])
        ]
        graph = request.app.state.graph_provider
        store = ingest_rows_for(graph)
        ids = list({w[3] for w in wanted})
        async with _reading(graph) as tx:
            rows = await store.read_rows(tx, ctx.org_id, ctx.connector_id, ids)
            details = await store.read_details(tx, ctx.org_id, ctx.connector_id, list(rows))
        live_items = [r.id for r in rows.values() if r.entity == "item" and r.state == "live"]
        records = await _records(graph, ctx, live_items)
        results = [
            _status(index, entity, external_id, rows.get(node), details.get(node), records.get(node), ctx)
            for index, entity, external_id, node in wanted
        ]
    return _answer(results, doc)


def _status(
    index: int, entity: str, external_id: str, row: LedgerRow | None, details: object, record: dict | None,
    ctx: IngestContext,
) -> dict:
    out = _named(index, entity, external_id)
    if row is None or (row.org_id, row.connector_id) != (ctx.org_id, ctx.connector_id):
        return {**out, "state": "unknown"}
    out["state"] = "deleted" if row.state == "swept" else row.state
    versions = {"version": row.version, "accessVersion": row.access_version, "deleteVersion": row.delete_version}
    out |= {name: value for name, value in versions.items() if value is not None}
    if out["state"] in ("deleted", "deleting"):
        return out
    out["accessState"] = row.access_state
    if record is not None:
        out["recordId"] = row.id
        if record.get("indexingStatus"):
            out["indexing"] = record["indexingStatus"]
        if reason := problems.indexing_reason(record):
            out["indexingReason"] = reason
    if details is not None and details.connector_id == ctx.connector_id:
        facts = details.facts or {}
        out |= {name: facts[name] for name in ("type", "people", "links", "fields") if facts.get(name) is not None}
        if fields := out.get("fields"):
            out["fields"] = schemas.as_sent({k: v for k, v in fields.items() if k != "sent"}, fields.get("sent"))
        if attributes := details.attributes:
            values = schemas.as_sent(attributes["values"], attributes.get("sent"))
            out["attributes"] = {"schemaVersion": attributes["schema_version"], "values": values}
    return out


@ingest_router.get("/problems")
@accepts_ingest_token
async def read_problems(request: Request) -> dict:
    ctx = await _bind(request)
    state = _process(request)
    async with _place(state.reading, ctx):
        await _source_doc(request, ctx)
        graph = request.app.state.graph_provider
        try:
            return await problems.page(
                graph, ingest_rows_for(graph), ctx.org_id, ctx.connector_id,
                request.query_params.get("cursor"), request.query_params.get("limit"),
            )
        except problems.BadQuery as bad:
            raise _refuse("invalid_request", bad.message) from None
        except problems.ShownUnreadable as e:
            logger.warning("custom_source.shown_state_unreadable connector_id=%s error_type=%s", ctx.connector_id, e)
            raise _refuse("server_busy", retry_after=10) from None
