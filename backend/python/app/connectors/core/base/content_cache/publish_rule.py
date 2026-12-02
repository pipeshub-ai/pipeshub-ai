"""The classifier's publish rule: the data source entities processor's own answer, applied to a kept entry."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.connectors.core.base.content_cache.types import KeptEntry, StoredRow
    from app.models.entities import Record


def would_publish_for(
    build_incoming: Callable[[KeptEntry], Record], *, publishes_event: bool = True
) -> Callable[[KeptEntry, StoredRow | None], bool]:
    """``RepoIndex.classify``'s ``would_publish``, from the record the connector would save for a kept entry.

    ``build_incoming`` must build the same record the sync saves for that entry (name, mime, revision, requested status), or
    the held set is not the saved set. The rule itself is ``save_would_publish``; nothing is copied here.
    """
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        save_would_publish,
    )

    def would_publish(kept: KeptEntry, stored: StoredRow | None) -> bool:
        return save_would_publish(build_incoming(kept), stored, publishes_event=publishes_event)

    return would_publish
