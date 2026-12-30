"""The record that every symbol point of a code file carries ``metadata.unitKind`` (see ``app.modules.indexing.symbol_unit_kind_backfill``).

``codeVectorScope: summary`` is answered only once it is set: before that, a symbol point written before the field existed would pass the
scope, and a code file would be cut to its summary in some answers and not in others.
"""
from __future__ import annotations

import contextlib
import time
from typing import Any

from app.services.vector_db.const.const import VECTOR_DB_COLLECTION_NAME

MARKER_KEY = f"/services/vectordb/{VECTOR_DB_COLLECTION_NAME}/symbolUnitKindBackfilled"      # under /services/vectordb/, which indexing may read and write (platform_0016) and every service may read

POSITION_KEY = f"{MARKER_KEY}/position"      # where the back-fill is: {"org": ..., "after": ...}, so a restart goes on from it
_SEEN = "_symbol_units_marked_seen"
_SEEN_SECONDS = 30.0

NOT_READY_MESSAGE = (
    "Summary-only code search is not ready yet: the code files already indexed are still being prepared for it. "
    "Try again later, or search without codeVectorScope."
)


async def is_backfilled(config_service: Any) -> bool:  # noqa: ANN401
    """Whether the symbol points are all marked. Anything but a clear yes (a store that cannot be read, a malformed value) is a no.

    A yes is kept for ``_SEEN_SECONDS`` in this process, so a busy summary search does not read the configuration store each time; an
    operator who deletes the marker to run the job again is obeyed everywhere within that time, with no reader restarted.
    """
    seen = getattr(config_service, _SEEN, None)
    if isinstance(seen, float) and time.monotonic() - seen < _SEEN_SECONDS:
        return True
    try:
        marked = await config_service.get_config(MARKER_KEY, False, use_cache=False, raise_on_error=True) is True
    except Exception:
        return False
    with contextlib.suppress(Exception):      # a service that takes no attribute just asks again
        setattr(config_service, _SEEN, time.monotonic() if marked else None)
    return marked


async def mark_backfilled(config_service: Any) -> None:  # noqa: ANN401
    if not await config_service.update_config(MARKER_KEY, lambda _current: True):
        raise RuntimeError("the symbol unit kind marker could not be written")
