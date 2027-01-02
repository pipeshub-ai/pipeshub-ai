"""The one way in for the body of a custom source request, under ``/ingest`` and ``/ingest-admin``.

It holds the places, reads within size and time, and hands the body to ``entries`` off the event loop. Both routers
use it and no route reads a body by itself.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from fastapi import HTTPException, Request

from app.config.custom_source_stores import NOT_ON_THIS_STORE, offered_here
from app.connectors.sources.custom_source import contract
from app.connectors.sources.custom_source.entries import (
    Decoded,
    RequestError,
    decode_push,
    decode_request,
)
from app.connectors.sources.custom_source.places import Caps, Places, PlacesBusy
from app.core.org_context import spawn_in_request

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from pydantic import BaseModel

LIMITS = contract.LIMITS

DECODING = 2
REQUEST_MESSAGES: dict[str, str] = {
    "invalid_request": "The request is not valid.",
    "not_authenticated": "Sign in with the credential of this source.",
    "wrong_credential": "This credential cannot push to a source.",
    "not_found": "Source not found.",
    "not_offered": "This install does not offer this route.",
    "body_timeout": "The body did not arrive in time. Send the request again.",
    "source_paused": "The source is paused.",
    "source_deleting": "The source is being deleted.",
    "session_open": "Another full sync of this source is open or still removing. Use its syncId, finish it, or try again later.",
    "session_closed": "This is not the open full sync of the source.",
    "hold_changed": "What waits for a decision has changed. Read it again, then decide.",
    "not_supported_yet": "This is not supported yet.",
    "settings_changed": "The settings changed. Read them again, then save.",
    "body_too_large": "The request is too large.",
    "unsupported_media_type": "Send an uncompressed application/json body.",
    "if_match_required": "Read the settings first, then save.",
    "too_many_requests": "Too many requests. Try again later.",
    "server_busy": "The server is busy. Send the request again later.",
}


class Process:
    """One per app: what all its requests share."""

    def __init__(self) -> None:
        self.places = Places()
        # Held while a body is read and until a working place is free, so the bodies in memory are counted too.
        self.bodies = Places(Caps(
            process=LIMITS["readingPlacesPerProcess"], org=LIMITS["readingPlacesPerOrg"],
            source=LIMITS["readingPlacesPerOrg"],
        ))
        self.reading = Places(Caps(
            process=LIMITS["readingPlacesPerProcess"], org=LIMITS["readingPlacesPerOrg"],
            source=LIMITS["readingPlacesPerOrg"], urgent=0,
        ))
        # One org never has more than one of them: what it sends cannot keep the others from being decoded.
        self.decoding = Places(Caps(process=DECODING, org=1, source=1, urgent=0))
        self.writes: set[asyncio.Task] = set()  # kept while they run, also after their request is gone
        self.counts: dict[tuple[str, str], Any] = {}  # indexing counts of a source
        self.counting: dict[tuple[str, str], asyncio.Task] = {}
        self.signing: dict[str, tuple[bool, float]] = {}  # by org: can storage sign a link, and when it was asked


def process(request: Request) -> Process:
    state = getattr(request.app.state, "custom_source_push", None)
    if state is None:
        state = request.app.state.custom_source_push = Process()
    return state


def refuse(code: str, message: str | None = None, *, retry_after: int | None = None, **more: object) -> HTTPException:
    status, retryable = contract.REQUEST_CODES[code]
    headers = {"Retry-After": str(retry_after or 1)} if retryable else None
    detail = {"reasonCode": code, "message": message or REQUEST_MESSAGES[code], **more}
    return HTTPException(status_code=status, detail=detail, headers=headers)


def refuse_where_not_offered() -> None:
    """Ahead of the flag: this one answer, whether the flag is stored as on or off."""
    if not offered_here():
        raise refuse("not_supported_yet", NOT_ON_THIS_STORE)


def refused(error: RequestError) -> HTTPException:
    """A request the decoder could not take, as its answer."""
    more: dict = {}
    if error.details:
        more["details"] = error.details
    if error.field_errors:
        more["fieldErrors"] = list(error.field_errors)
    return refuse(error.code, error.message, **more)


@asynccontextmanager
async def place(
    places: Places, ctx: Sender, *, urgent: bool = False, upload: bool = False, wait_seconds: float | None = None,
) -> AsyncIterator[set[asyncio.Task]]:
    """A place, and the set of ``Places.take`` whose tasks keep it."""
    try:
        async with places.take(
            str(ctx.org_id), ctx.connector_id, urgent=urgent, upload=upload, wait_seconds=wait_seconds,
        ) as work:
            yield work
    except PlacesBusy as busy:
        raise refuse("server_busy", retry_after=busy.retry_after_seconds) from None


# ---------------------------------------------------------------- the body


async def read_body(
    request: Request, *, urgent: bool = False, small: bool = False, seconds: float | None = None,
) -> bytes:
    """The body, within its size and time limits. ``small``: the size of an urgent one, the time of any other."""
    media = request.headers.get("content-type", "").split(";")[0].strip().lower()
    encoding = request.headers.get("content-encoding", "identity").strip().lower()
    if media != "application/json" or encoding not in ("", "identity"):
        raise refuse("unsupported_media_type")
    limit_name = "urgentRequestBytes" if urgent or small else "requestBytes"
    limit = LIMITS[limit_name]
    too_large = refuse("body_too_large", details={"limit": limit_name, "max": limit})
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise too_large
    chunks, size = [], 0
    try:
        async with asyncio.timeout(seconds or LIMITS["urgentBodySeconds" if urgent else "bodySeconds"]):
            async for chunk in request.stream():
                size += len(chunk)
                if size > limit:
                    raise too_large
                chunks.append(chunk)
    except TimeoutError:
        raise refuse("body_timeout") from None
    return b"".join(chunks)


class Sender(Protocol):
    org_id: str
    connector_id: str


@dataclass(frozen=True)
class Entered:
    parsed: Any
    """What was made of the body."""
    checked: Any
    """What ``check`` gave."""
    received: float
    """When the body had arrived."""
    work: set[asyncio.Task]
    """Of the place in ``places``: a task in it keeps the place until the task ends."""


async def enter(
    request: Request, who: Sender, stack: AsyncExitStack, places: Places, what: str | type[BaseModel], *,
    urgent: bool = False, upload: bool = False, small: bool = False, seconds: float | None = None,
    check: Callable[[], Awaitable] | None = None,
) -> Entered:
    """The one way in for a body, under ``/ingest`` and ``/ingest-admin``: no route reads or checks one by itself.

    ``what`` is the route of a batch, or the model of any other body. Nothing of the body is read before there is a
    place to hold it, and ``stack`` gives the place in ``places`` back. ``check`` runs once the body has arrived and
    before it is looked at. A request that cannot be read as sent is refused here."""
    state = process(request)
    async with place(state.bodies, who, urgent=urgent):
        body = await read_body(request, urgent=urgent, small=small, seconds=seconds)
        received = time.monotonic()
        work = await stack.enter_async_context(place(places, who, urgent=urgent, upload=upload))
    checked = await check() if check else None
    seconds_left = received + LIMITS["serverSeconds"] - time.monotonic()
    parsed = await decoded(state, who, body, what, seconds_left, urgent=urgent, work=work)
    del body
    if isinstance(parsed, RequestError):
        raise refused(parsed)
    if isinstance(parsed, Decoded) and parsed.request_error is not None:
        raise refused(parsed.request_error)
    return Entered(parsed, checked, received, work)


async def decoded(
    state: Process, who: Sender, body: bytes, what: str | type[BaseModel], seconds_left: float, *,
    urgent: bool, work: set[asyncio.Task] | None = None,
) -> Any:  # noqa: ANN401 - ``Decoded``, the model, or what is wrong with it
    """``decode_push`` or ``decode_request``, off the event loop. Every body but those of the urgent routes, which
    carry no text, waits its turn: at most ``DECODING`` at once, and one of an org. A thread is not stopped by a
    cancelled request, so the turn and ``work``, the place of the request, are held until it ends."""

    def start() -> asyncio.Task:
        parse = (
            decode_push(body, what, now_ms=int(time.time() * 1000)) if isinstance(what, str)
            else decode_request(body, what)
        )
        task = spawn_in_request(parse, name="custom-source-decode")
        if work is not None:
            work.add(task)
        return task

    if urgent:
        return await asyncio.shield(start())
    async with place(state.decoding, who, wait_seconds=seconds_left) as turn:
        task = start()
        turn.add(task)
        return await asyncio.shield(task)
