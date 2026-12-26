"""Whether a reader may see an artifact, asked of many at once: while one of its versions is open to them.

`source_access` decides which are, for its owner and for anyone else, so this answers as the artifact's own routes do.
It says beside that why one is not shown: `denied` when what each version was made from is known and the reader can't
open all of it, `unresolved` when that is not known, the artifact is missing, or it is another org's.

What a version was made from is what `record_derivation` stored for it: an artifact the
harness publisher, the coding sandbox, `save_artifact`/`update_artifact`, image
generation or a legacy code toolset made (`artifact_provenance`) has known
sources; one saved before provenance was recorded, or whose request saw
something no record names (a connector action, MCP, a web fetch, an
operator's PostgreSQL), stays unknown, so hidden from everyone but its owner.
"""

from __future__ import annotations

import logging
from collections import Counter
from typing import TYPE_CHECKING, Any, cast

from app.models.entities import RecordType

from .source_access import AllBut, newest_open, withheld_versions

if TYPE_CHECKING:
    from collections.abc import Container, Sequence

    from app.services.record_content.authorizer import SourceStatus

    from .models import Actor

logger = logging.getLogger(__name__)

__all__ = [
    "ArtifactViewerAccess",
    "artifact_viewer_access",
    "is_artifact_record",
]


class ArtifactViewerAccess:
    def __init__(self, graph_provider: Any) -> None:  # noqa: ANN401 - IGraphDBProvider
        self._graph = graph_provider

    async def decide(self, actor: Actor, artifact_ids: Sequence[str]) -> dict[str, SourceStatus]:
        """One status per distinct id. I/O errors propagate so a caller fails closed.

        It asks about the sources alone, never whether the artifact was given to `actor`: only for a person the caller
        has found to be in the chat that shows it, and never by itself a reason to give out a name or content."""
        wanted = list(dict.fromkeys(aid for aid in artifact_ids if aid))
        if not wanted:
            return {}
        records = await self._graph.get_typed_records_batch(wanted)
        in_org = [aid for aid in wanted if _is_artifact_of(records.get(aid), actor.org_id)]
        withheld = await withheld_versions(self._graph, actor, in_org) if in_org else {}
        statuses: dict[str, SourceStatus] = dict.fromkeys(wanted, "unresolved")
        for aid in in_org:
            statuses[aid] = _status(_version_of(records[aid]), withheld.get(aid, frozenset()))
        counts = Counter(statuses.values())
        logger.info(
            "artifacts.viewer_access_checked requested=%d readable=%d denied=%d unresolved=%d",
            len(wanted),
            counts["readable"],
            counts["denied"],
            counts["unresolved"],
        )
        return statuses


def artifact_viewer_access(graph_provider: Any) -> ArtifactViewerAccess:  # noqa: ANN401 - IGraphDBProvider
    return ArtifactViewerAccess(graph_provider)


def is_artifact_record(record: object) -> bool:
    record_type = _field(record, "record_type", "recordType")
    return record_type in (RecordType.ARTIFACT, RecordType.ARTIFACT.value)


def _status(current: int, withheld: Container[int]) -> SourceStatus:
    versions = range(1, current + 1)
    if newest_open(versions, withheld) is not None:
        return "readable"
    unknown = isinstance(withheld, AllBut) and not withheld.known.issuperset(versions)
    return "unresolved" if unknown else "denied"


def _is_artifact_of(record: object, org_id: str) -> bool:
    return record is not None and is_artifact_record(record) and _field(record, "org_id", "orgId") == org_id


def _version_of(record: object) -> int:
    version = _field(record, "version", "version")
    return version if isinstance(version, int) and version >= 1 else 1


def _field(record: object, attribute: str, key: str) -> object:
    """A typed record's attribute, or the raw document's key."""
    value: object = getattr(record, attribute, None)
    if value is None and isinstance(record, dict):
        value = cast("dict[str, object]", record).get(key)
    return value
