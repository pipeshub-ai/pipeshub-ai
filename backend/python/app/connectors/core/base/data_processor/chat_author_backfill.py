"""Starts the chat-author backfill (``chat_authors``) of a chat connector, beside its sync and never in front of it.
Connectors start it through ``DataSourceEntitiesProcessor.start_chat_author_backfill``, never with a graph provider of their own.

The graph keeps the cursor and a claim on the connector, so this runs as a detached task that pages until the connector is
stamped, another process holds it, or a page fails; a failed or stopped run resumes at the cursor the next time a sync starts.
No call to the source. Once every older record is copied, the connector is stamped ``CHAT_AUTHORS_VERSION`` only when each
of its chat records carries ``authorsPartial``: a record no write has marked since is not settled without the source, so the
copied stamp stays and its author answers keep their line until a sync rewrites it.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.data_processor.chat_authors import (
    CHAT_AUTHORS_COPIED_VERSION,
    CHAT_AUTHORS_PAGE_SIZE,
    CHAT_AUTHORS_VERSION,
    CHAT_AUTHORS_VERSION_FIELD,
)
from app.core.org_context import for_org, spawn_detached
from app.utils import error_class
from app.utils.logging_fields import log_event
from app.utils.loop_share import LoopShare

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

# Between pages, so the backfill leaves the graph to syncs, indexing and queries.
PAGE_PAUSE_SECONDS = 0.5
_MAX_LOOP_PAUSE_SECONDS = 5.0

# One run per connector in this process.
_running: dict[tuple[str, str], asyncio.Task[None]] = {}


def start_chat_author_backfill(graph: IGraphDBProvider | None, org_id: str, app_id: str, logger: logging.Logger) -> asyncio.Task[None] | None:
    """Starts the connector's backfill unless this process already runs it; returns the task, or None when one is running or the
    connector's store is not a graph."""
    if graph is None or not org_id or not app_id:
        return None
    key = (org_id, app_id)
    task = _running.get(key)
    if task is not None and not task.done():
        return None
    task = spawn_detached(_run(graph, org_id, app_id, logger), name="chat-authors")
    _running[key] = task
    task.add_done_callback(lambda t: _running.pop(key, None) if _running.get(key) is t else None)
    return task


async def _run(graph: IGraphDBProvider, org_id: str, app_id: str, logger: logging.Logger) -> None:
    pacer = LoopShare(max_pause_seconds=_MAX_LOOP_PAUSE_SECONDS)
    pages = 0
    with for_org(org_id, job="chat_authors"):
        try:
            stamp = (await graph.get_chat_author_stamps(org_id, [app_id])).get(app_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # the next sync's start reads it again
            error_class.log_failure(logger, "chat_authors.stamp_not_read", exc, include_error_text=False, app_id=app_id)
            return
        if stamp == CHAT_AUTHORS_VERSION:
            return
        if stamp == CHAT_AUTHORS_COPIED_VERSION:
            await _settle(graph, org_id, app_id, logger)
            return
        while True:
            pacer.begin()
            try:
                done = await graph.backfill_chat_authors(org_id, app_id, limit=CHAT_AUTHORS_PAGE_SIZE)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # the cursor stays: the next sync's start resumes there
                error_class.log_failure(logger, "chat_authors.page_failed", exc, include_error_text=False, app_id=app_id, pages=pages)
                return
            pages += 1
            if done is None:
                log_event(logger, "chat_authors.held_elsewhere", level=logging.DEBUG, app_id=app_id, pages=pages)
                return
            if done:
                log_event(logger, "chat_authors.done", app_id=app_id, pages=pages)
                await _settle(graph, org_id, app_id, logger)
                return
            await pacer.pause()
            await asyncio.sleep(PAGE_PAUSE_SECONDS)


async def _settle(graph: IGraphDBProvider, org_id: str, app_id: str, logger: logging.Logger) -> None:
    """Stamp the copied connector ``CHAT_AUTHORS_VERSION`` once none of its chat records lacks ``authorsPartial``. A write
    from now on always marks a chat record, so none goes back to unmarked. A failed read or write leaves the copied stamp,
    which the record query reads as not every author linked."""
    try:
        if await graph.chat_records_unmarked(org_id, app_id):
            log_event(logger, "chat_authors.unsettled", level=logging.DEBUG, app_id=app_id)
            return
        await graph.batch_update_nodes([{"id": app_id, CHAT_AUTHORS_VERSION_FIELD: CHAT_AUTHORS_VERSION}],
                                       CollectionNames.APPS.value)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        error_class.log_failure(logger, "chat_authors.settle_failed", exc, include_error_text=False, app_id=app_id)
        return
    log_event(logger, "chat_authors.settled", app_id=app_id)


__all__ = ["start_chat_author_backfill"]
