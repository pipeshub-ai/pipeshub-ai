"""Ask for the entity index points that a write lost to be written again.

Indexing writes entity points (a record's title, its folder or project, its people, topics and categories) beside the
record's content, and a point it cannot write does not fail the record. Nothing wrote such a point again until another record
of the same folder or topic happened to be indexed. The graph still holds everything the point is made of, so the document
whose rebuild pass writes that kind of point is marked as given up (``EntityIndexState.EXHAUSTED``): the org's next daily
sweep queues the pass once more (``EntityIndexRebuilder._requeue_given_up_passes``), and points that are there already are
not embedded again.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames
from app.modules.indexing.entity_index_rebuild import EntityIndexState
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

#: One mark is enough for every point lost in this time: a refused burst loses hundreds.
_MARKED_FOR_S = 600.0
_MAX_MARKS = 10_000

_marked: dict[tuple[str, str], float] = {}
_lock = threading.Lock()


def _due(collection: str, key: str) -> bool:
    now = time.monotonic()
    with _lock:
        if now - _marked.get((collection, key), float("-inf")) < _MARKED_FOR_S:
            return False
        if len(_marked) >= _MAX_MARKS:
            _marked.clear()
        _marked[(collection, key)] = now
        return True


async def points_lost(
    graph: IGraphDBProvider, logger: logging.Logger, *, connector_id: str | None = None, org_id: str | None = None,
) -> None:
    """Points were not written: ``connector_id`` for records and record groups (the connector's pass writes them), ``org_id``
    for people, organisations and the taxonomy (the org's pass does). Never raises: the record itself is indexed."""
    for collection, key in ((CollectionNames.APPS.value, connector_id), (CollectionNames.ORGS.value, org_id)):
        if not key or not _due(collection, key):
            continue
        try:
            await graph.update_node(key, collection, {EntityIndexState.EXHAUSTED: True})
        except Exception as e:
            with _lock:
                _marked.pop((collection, key), None)
            log_failure(logger, "entity_index.repair_mark_failed", e, level=logging.WARNING, include_error_text=False)


def forget_marks() -> None:
    """Drop what was marked (tests)."""
    with _lock:
        _marked.clear()
