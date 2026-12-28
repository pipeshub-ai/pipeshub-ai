"""Wait for a stopping run to take each cancel it defers (``finish_despite_cancel``), instead of sleeping."""

from __future__ import annotations

import asyncio
import logging
from contextlib import contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

_LOGGER = "app.connectors.core.attributes.kit"
_EVENT = "attributes.cleanup.cancel_deferred"


class _Deferred(logging.Handler):
    def __init__(self, seen: asyncio.Event) -> None:
        super().__init__(level=logging.DEBUG)
        self._seen = seen

    def emit(self, record: logging.LogRecord) -> None:
        if record.getMessage() == _EVENT:
            self._seen.set()


@contextmanager
def deferred_cancels() -> Iterator[asyncio.Event]:
    """An event set each time a cancel is deferred; clear it before the next cancel."""
    seen = asyncio.Event()
    logger = logging.getLogger(_LOGGER)
    handler, level = _Deferred(seen), logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield seen
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)


async def cancel_and_wait(task: asyncio.Future[object], seen: asyncio.Event) -> None:
    """Cancel ``task`` and return once it deferred that cancel."""
    seen.clear()
    task.cancel()
    await asyncio.wait_for(seen.wait(), timeout=5)
