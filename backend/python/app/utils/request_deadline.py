"""A deadline for one request, readable by anything that runs under it.

A search answers callers that stop waiting: the MCP server, for one, gives up
on a request that has not started answering within ``PIPESHUB_MCP_TIMEOUT_MS``
(60 s by default) and tells the agent PipesHub did not answer. The steps of a
search each have their own limit, and the vector search's alone is 60 s
(``VECTOR_SEARCH_RETRY_BUDGET_SECONDS``), so a slow search used to run past the
caller and never return the partial results or the clear error it would have.

A route sets the deadline with ``deadline_after``; a step that can wait long
asks ``seconds_left`` and fits its own limit inside it. The deadline lives in a
context variable, so the searches a timeline runs side by side share it, and a
caller that sets none (the chat path, indexing) keeps every limit as it was.
"""

from __future__ import annotations

import contextlib
import logging
import math
import os
import time
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = [
    "MAX_DEADLINE_SECONDS", "PersonWaiting", "code_graph_deadline_seconds", "deadline_after", "graph_view_deadline_seconds",
    "knowledge_hub_deadline_seconds", "person_waits",
    "request_deadline", "search_deadline_seconds", "seconds_left", "source_answered",
]

logger = logging.getLogger(__name__)

_DEADLINE: ContextVar[float | None] = ContextVar("request_deadline", default=None)

# Every caller of these routes has stopped waiting long before (60 s for the MCP server and the code tools, 30 s for the
# explorer relay, 120 s for the local-repos proxy). A larger value only breaks the stores: PostgreSQL's statement_timeout
# overflows its int of ms past ~2.1e6 s and the Neo4j driver raises OverflowError on 1e308, so every read would fail.
MAX_DEADLINE_SECONDS = 300.0
_CLAMPED: set[str] = set()

# Inside the MCP server's default 60 s, with room for the gateway to save the
# search and send it on.
_DEFAULT_SEARCH_DEADLINE_SECONDS = 50.0
# Inside the 60 s the gateway waits for a listing (`KNOWLEDGE_HUB_NODES_TIMEOUT_MS` in
# backend/nodejs/apps/src/modules/knowledge_base/controllers/kb_controllers.ts), with room for it to send the answer
# on; the web app's own 90 s (`API_TIMEOUT` in frontend/lib/api/axios-instance.ts) is longer still. Past the gateway's
# wait nobody reads the listing: the gateway has answered 504, and the "busy, try again" 503 is sent to no one.
_DEFAULT_KNOWLEDGE_HUB_DEADLINE_SECONDS = 50.0


def _deadline_from_env(name: str, default: float) -> float | None:
    """Seconds from ``name``; ``None`` (no deadline) when it is ``0`` or less. A value that isn't a finite number
    (unreadable, ``nan``, ``inf``) gives ``default``; one above ``MAX_DEADLINE_SECONDS`` gives that (logged once)."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value):
        return default
    if value > MAX_DEADLINE_SECONDS:
        if name not in _CLAMPED:
            _CLAMPED.add(name)
            logger.warning("request_deadline.clamped", extra={"setting": name, "max_seconds": MAX_DEADLINE_SECONDS})
        return MAX_DEADLINE_SECONDS
    return value if value > 0 else None


# Inside the MCP server's 60 s wait for a code-graph tool (`TIMEOUT_MS` in backend/nodejs/apps/src/modules/mcp/
# code-graph.tools.ts), with room for a cancelled PostgreSQL unit's rollback wait (`ABORT_TIMEOUT_S` in
# app/core/db/uow.py, 5 s) and for the answer to travel back.
_DEFAULT_CODE_GRAPH_DEADLINE_SECONDS = 45.0


def code_graph_deadline_seconds() -> float | None:
    """How long one code-graph HTTP call may wait on the graph store, from ``CODE_GRAPH_DEADLINE_SECONDS``."""
    return _deadline_from_env("CODE_GRAPH_DEADLINE_SECONDS", _DEFAULT_CODE_GRAPH_DEADLINE_SECONDS)


# Inside the 30 s the gateway's graph-explorer relay waits (`TIMEOUT_MS` in backend/nodejs/apps/src/modules/
# enterprise_search/routes/graph-view.routes.ts), with room for a cancelled PostgreSQL unit's 5 s rollback wait.
_DEFAULT_GRAPH_VIEW_DEADLINE_SECONDS = 20.0


def graph_view_deadline_seconds() -> float | None:
    """How long one graph-explorer read (``/graph/*``) may wait on the graph store, from ``GRAPH_VIEW_DEADLINE_SECONDS``."""
    return _deadline_from_env("GRAPH_VIEW_DEADLINE_SECONDS", _DEFAULT_GRAPH_VIEW_DEADLINE_SECONDS)


def search_deadline_seconds() -> float | None:
    """How long a search may take, from ``SEARCH_DEADLINE_SECONDS``."""
    return _deadline_from_env("SEARCH_DEADLINE_SECONDS", _DEFAULT_SEARCH_DEADLINE_SECONDS)


def knowledge_hub_deadline_seconds() -> float | None:
    """How long a knowledge-hub listing may take, from ``KNOWLEDGE_HUB_DEADLINE_SECONDS``."""
    return _deadline_from_env("KNOWLEDGE_HUB_DEADLINE_SECONDS", _DEFAULT_KNOWLEDGE_HUB_DEADLINE_SECONDS)


@contextlib.contextmanager
def deadline_after(seconds: float | None) -> Iterator[None]:
    """Everything run inside has until ``seconds`` from now; ``None`` sets no
    deadline. An earlier deadline already set is kept."""
    if seconds is None:
        yield
        return
    deadline = time.monotonic() + seconds
    outer = _DEADLINE.get()
    token = _DEADLINE.set(deadline if outer is None else min(outer, deadline))
    try:
        yield
    finally:
        _DEADLINE.reset(token)


def request_deadline() -> float | None:
    """When the current deadline is, on ``time.monotonic``'s clock, or ``None`` when no deadline is set. Two callers under one
    deadline read the same value, which ``seconds_left`` added to the clock does not give."""
    return _DEADLINE.get()


def seconds_left() -> float | None:
    """Seconds until the current deadline (negative once it has passed), or
    ``None`` when no deadline is set."""
    deadline = _DEADLINE.get()
    return None if deadline is None else deadline - time.monotonic()


class PersonWaiting:
    """Somebody looks at a page while a source is asked: ``with`` it, the source has ``seconds`` to answer, and each
    answer starts them again (``source_answered``), so a long list that keeps coming is not cut. The same object can
    be entered again and goes on counting. Read only by the connectors that retry patiently, through ``person_waits``.
    Once left it limits nothing, also not a background task that was started inside and inherited it."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.until = time.monotonic() + seconds
        self.waiting = False

    def __enter__(self) -> None:
        self.waiting = True
        self._token = _PERSON.set(self)

    def __exit__(self, *_: object) -> None:
        self.waiting = False
        _PERSON.reset(self._token)


_PERSON: ContextVar[PersonWaiting | None] = ContextVar("person_waiting", default=None)


def person_waits() -> float | None:
    """Seconds a waiting person still gives the source (0 once they are over), or ``None`` when nobody waits."""
    person = _PERSON.get()
    return max(0.0, person.until - time.monotonic()) if person is not None and person.waiting else None


def source_answered() -> None:
    person = _PERSON.get()
    if person is not None:
        person.until = time.monotonic() + person.seconds
