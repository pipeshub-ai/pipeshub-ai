"""The record that every symbol point of a code file carries ``metadata.unitKind`` (see ``app.modules.indexing.symbol_unit_kind_backfill``).

``codeVectorScope: summary`` is answered only once it is set: before that, a symbol point written before the field existed would pass the
scope, and a code file would be cut to its summary in some answers and not in others.
"""
from __future__ import annotations

from typing import Any

from app.services.vector_db.const.const import VECTOR_DB_COLLECTION_NAME

MARKER_KEY = f"/services/vector-db/{VECTOR_DB_COLLECTION_NAME}/symbolUnitKindBackfilled"

NOT_READY_MESSAGE = (
    "Summary-only code search is not ready yet: the code files already indexed are still being prepared for it. "
    "Try again later, or search without codeVectorScope."
)


async def is_backfilled(config_service: Any) -> bool:  # noqa: ANN401
    """Whether the symbol points are all marked. Anything but a clear yes (a store that cannot be read, a malformed value) is a no."""
    try:
        return await config_service.get_config(MARKER_KEY, False, use_cache=False, raise_on_error=True) is True
    except Exception:
        return False


async def mark_backfilled(config_service: Any) -> None:  # noqa: ANN401
    if not await config_service.set_config(MARKER_KEY, True):
        raise RuntimeError("the symbol unit kind marker could not be written")
