"""``/uploads``, ``/uploads/complete`` and ``/uploads/abort`` of the push routes.

A file goes from the client to storage by a signed link, so no route here takes one. What a request needs before and
around its work is the push routes' own, handed in as ``Steps``. The links in an answer are credentials: nothing here
logs one.
"""

from __future__ import annotations

from contextlib import AsyncExitStack
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any

from fastapi import (
    Request,  # noqa: TC002 - FastAPI reads the annotations of the routes when they are made
)

from app.api.middlewares.ingest_scope import accepts_ingest_token
from app.connectors.sources.custom_source import contract
from app.connectors.sources.custom_source.content import (
    Aborted,
    Ready,
    Unchanged,
    Waiting,
)
from app.connectors.sources.custom_source.entries import Invalid
from app.services.storage_documents import StorageUploadError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from fastapi import APIRouter
    from pydantic import BaseModel

    from app.connectors.sources.custom_source.model import IngestContext, Problem

ENTITY = "item"
"""Only items have files here."""


@dataclass(frozen=True)
class Steps:
    """The push routes' own: binding, reading the body, the shared places and the shapes of answers."""

    bind: Callable
    enter: Callable
    served: Callable
    process: Callable
    writer: Callable
    refuse: Callable
    error: Callable
    named: Callable
    answer: Callable


_steps: Steps
"""The push routes' own, set when the routes are added."""


async def _run(
    request: Request, what: str | type[BaseModel], work: Callable[[IngestContext, Any, Any], Awaitable], *,
    place: bool, small: bool = False,
) -> dict:
    """Bind, come in, then ``work(ctx, content, parsed)`` gives the results."""
    ctx = await _steps.bind(request)
    try:
        async with AsyncExitStack() as stack:
            entered = await _steps.enter(
                request, ctx, stack, _steps.process(request).places, what, upload=place, small=small,
                check=partial(_steps.served, request, ctx),
            )
            content = _steps.writer(request)._content
            try:
                results = await work(ctx, content, entered.parsed)
            except Exception as e:
                if content.lost_its_turn(e):
                    raise _steps.refuse("server_busy", retry_after=5) from None
                raise
    except StorageUploadError:
        raise _steps.refuse("server_busy", retry_after=10) from None
    except RuntimeError as e:
        # ``content`` refuses a whole request with a ``code``.
        if (code := getattr(e, "code", None)) in contract.REQUEST_CODES:
            raise _steps.refuse(code, getattr(e, "message", None)) from None
        raise
    return _steps.answer(results, entered.checked)


def _failed(problem: Problem) -> dict:
    said = {"message": problem.details["message"]} if "message" in problem.details else None
    return _steps.error(problem.code, retryable=problem.retryable, details=said)


def _upload_ids(asked: object) -> list[str]:
    if isinstance(asked, Invalid):
        raise _steps.refuse(
            "invalid_request", f"Send up to {contract.LIMITS['itemsPerRequest']} upload ids in uploads."
        )
    return asked.uploads


def _of_uploads(ids: list[str], outcomes: list) -> list[dict]:
    results = []
    for index, (upload_id, outcome) in enumerate(zip(ids, outcomes, strict=True)):
        out = {**_steps.named(index, ENTITY, None), "uploadId": upload_id}
        if isinstance(outcome, Ready):
            out |= {"result": "ready", "contentRef": outcome.content_ref}
        elif isinstance(outcome, Aborted):
            out["result"] = "removing"
        else:
            out["error"] = _failed(outcome)
        results.append(out)
    return results


@accepts_ingest_token
async def start_uploads(request: Request) -> dict:
    async def work(ctx: IngestContext, content: Any, decoded: Any) -> list[dict]:  # noqa: ANN401
        results = {
            r.index: {
                **_steps.named(r.index, r.entity, r.external_id),
                "error": _steps.error(r.code, retryable=contract.ENTRY_CODES[r.code], field_errors=r.field_errors),
            }
            for r in decoded.refused
        }
        entries = [entry for _, entry in decoded.changes]
        outcomes = await content.start(ctx, entries) if entries else []
        held = await _refs_of_held(ctx, content, outcomes)
        for (index, entry), outcome in zip(decoded.changes, outcomes, strict=True):
            out = _steps.named(index, ENTITY, entry.id)
            if isinstance(outcome, Waiting):
                out |= {
                    "result": "waiting", "uploadId": outcome.upload_id, "method": outcome.method,
                    "url": outcome.url, "headers": outcome.headers,
                    "expiresInSeconds": outcome.expires_in_seconds,
                }
            elif isinstance(outcome, Unchanged):
                out |= {"result": "unchanged", "uploadId": outcome.upload_id}
                if ref := held.get(outcome.upload_id):
                    out["contentRef"] = ref
            elif isinstance(outcome, Ready):
                out |= {"result": "ready", "uploadId": outcome.upload_id, "contentRef": outcome.content_ref}
            else:
                out["error"] = _failed(outcome)
            results[index] = out
        return [results[i] for i in sorted(results)]

    return await _run(request, "/uploads", work, place=True)


@accepts_ingest_token
async def complete_uploads(request: Request) -> dict:
    async def work(ctx: IngestContext, content: Any, asked: Any) -> list[dict]:  # noqa: ANN401
        ids = _upload_ids(asked)
        return _of_uploads(ids, await content.finish(ctx, ids) if ids else [])

    return await _run(request, contract.UploadIdsRequest, work, place=True, small=True)


@accepts_ingest_token
async def abort_uploads(request: Request) -> dict:
    async def work(ctx: IngestContext, content: Any, asked: Any) -> list[dict]:  # noqa: ANN401
        ids = _upload_ids(asked)
        return _of_uploads(ids, await content.abort(ctx, ids) if ids else [])

    return await _run(request, contract.UploadIdsRequest, work, place=False, small=True)


def add_upload_routes(router: APIRouter, push: Steps) -> None:
    """One push router per process: its steps are kept here, so that every endpoint is a named module function."""
    global _steps  # noqa: PLW0603
    _steps = push
    for path, endpoint in (
        ("/uploads", start_uploads), ("/uploads/complete", complete_uploads), ("/uploads/abort", abort_uploads),
    ):
        router.post(path)(endpoint)


async def _refs_of_held(ctx: IngestContext, content: Any, outcomes: list) -> dict[str, str]:  # noqa: ANN401
    """A ``contentRef`` for each file an item already holds: the client pushes with it, as with a new one. Finishing a
    finished upload gives one, and touches no storage."""
    ids = [o.upload_id for o in outcomes if isinstance(o, Unchanged)]
    if not ids:
        return {}
    return {o.upload_id: o.content_ref for o in await content.finish(ctx, ids) if isinstance(o, Ready)}
