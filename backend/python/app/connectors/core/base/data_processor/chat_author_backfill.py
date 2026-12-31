"""Starts the chat-author backfill (``chat_authors``) of a chat connector, beside its sync and never in front of it.
Connectors start it through ``DataSourceEntitiesProcessor.start_chat_author_backfill``, never with a graph provider of their own.

The graph keeps the cursor and a claim on the connector, so this runs as a detached task that pages until the connector is
stamped, another process holds it, or a page fails; a failed or stopped run resumes at the cursor the next time a sync starts.
No call to the source.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from app.connectors.core.base.data_processor.chat_authors import CHAT_AUTHORS_PAGE_SIZE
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
                return
            await pacer.pause()
            await asyncio.sleep(PAGE_PAUSE_SECONDS)


__all__ = ["start_chat_author_backfill"]
