"""Whether an org may be erased: the one predicate the org erase and every writer that must stop for it read.

An org is erasable when its graph node is gone or says ``isActive`` is False (the org-deleted event wrote it). The erase
refuses any other org; a background writer (the record-index projector) writes nothing for an erasable org, and reads
the predicate again right before each write, so a write started before the org went inactive cannot land after the
erase's last check unless it was already in the store's hands.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames

if TYPE_CHECKING:
    from collections.abc import Mapping


def org_node_erasable(org: Mapping[str, Any] | None) -> bool:
    return org is None or org.get("isActive") is False


async def org_erasable(graph: Any, org_id: str) -> bool:  # noqa: ANN401 - IGraphDBProvider, or a test's in-memory graph
    """A failed read raises: an outage is never read as "erasable" or as "live"."""
    return org_node_erasable(await graph.get_document(org_id, CollectionNames.ORGS.value, raise_on_error=True))
