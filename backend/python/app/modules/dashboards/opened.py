"""A stored report as one person is shown it now.

``open_report`` gives a report only to whom the artifact registry gives it: the read check comes before the file and the names.
Only what kind of artifact it is was looked at before, and one that is no report is answered like one that is not there. A report holds the ids of people and no names (``report.py``), so the names are looked up here, by the
rule of a live tile and for the person who opens it, never for its maker. Whether dashboards are on is not asked: a report that
was made stays readable.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from app.config.constants.arangodb import CollectionNames
from app.models.entities import ArtifactType
from app.modules.dashboards.describe import name_people
from app.modules.dashboards.report import read_report
from app.modules.dashboards.words import A_PERSON, YOU
from app.services.artifact_registry.access import (
    AccessDeniedError,
    ArtifactNotFoundError,
)
from app.services.artifact_registry.models import Actor
from app.services.artifact_registry.registry import ArtifactRegistryService
from app.services.artifact_registry.sharing import ArtifactSharingService
from app.utils import clock

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from app.modules.dashboards.viewer import Viewer

logger = logging.getLogger(__name__)

# What looking up all names of a report may take. The numbers are there without them.
NAMING_SECONDS: Final = 5.0
_MAKER: Final = "the person who made this report"
_NOT_READ: Final = f"{A_PERSON.text} whose name could not be read"


class NoSuchReport(LookupError):
    """There is none for this person: it does not exist, was never given to them, or is another kind of file."""


@dataclass
class ReportClosed(PermissionError):
    """It is theirs, or was given to them, and they can't open everything it was made from. Why is told to nobody: that a record
    was deleted, and that it was closed to them, read the same."""

    own: bool
    shared_by: str | None
    shared_at: int | None

    def __post_init__(self) -> None:
        super().__init__("report closed")


async def open_report(
    artifact_id: str, viewer_of: Callable[[], Awaitable[Viewer]], *, org_id: str, user_id: str, graph: Any, blobs: Any,  # noqa: ANN401
) -> dict[str, Any]:
    """The report with the names this person may see. Raises NoSuchReport, ReportClosed, ``report.UnknownReport``, and what the
    stores raise when they are away: an outage is none of these."""
    actor = Actor(org_id=org_id, user_id=user_id)
    registry = ArtifactRegistryService(graph, blobs)
    await _refuse_other_files(graph, artifact_id)
    try:
        stored = await registry.get_content(actor=actor, artifact_id=artifact_id)
    except AccessDeniedError:
        # The registry gives one answer to whoever was never given it and whoever can't open its sources. The second know it exists.
        if (has := await ArtifactSharingService(graph).standing(actor, artifact_id)) is None:
            raise NoSuchReport from None
        raise ReportClosed(has.own, has.shared_by, has.shared_at) from None
    except ArtifactNotFoundError:
        raise NoSuchReport from None
    content = read_report(stored)
    names: Mapping[str, str | None] = {}
    if people := content["people"]:
        names = await name_people(await viewer_of(), people, clock.monotonic() + NAMING_SECONDS)
    has = await ArtifactSharingService(graph).standing(actor, artifact_id)
    own = has is not None and has.own
    shown = _Shown(names, own=own)
    return {
        "id": artifact_id, "own": own, "title": content["title"], "layout": content["layout"], "madeAt": content["madeAt"],
        "timezone": content["timezone"], "onlyForMaker": content["onlyForMaker"],
        "namesUnread": any(person not in names for person in people),
        "tiles": [shown.tile(tile) for tile in content["tiles"]],
    }


@dataclass(frozen=True)
class _Shown:
    names: Mapping[str, str | None]
    own: bool

    def tile(self, tile: Mapping[str, Any]) -> dict[str, Any]:
        out = dict(tile)
        if "groups" in out and "person_role" in out.get("group_by", {}):
            out["groups"] = [self._bar(place, bar) for place, bar in enumerate(out["groups"], 1)]
        if "sentence" in out:
            out["sentence"] = [self._word(word) for word in out["sentence"]]
        return out

    def _bar(self, place: int, bar: Mapping[str, Any]) -> dict[str, Any]:
        """A number takes the place of the person's id, of which the page has no use: it would tell somebody hidden from another."""
        key = bar["key"]
        return {**bar, "key": str(place), "label": self.names.get(key), **({} if key in self.names else {"nameUnread": True})}

    def _word(self, word: Mapping[str, str]) -> dict[str, str]:
        if word["kind"] == "maker":
            return {"text": YOU.text if self.own else _MAKER, "kind": "plain"}
        if word["kind"] != "person":
            return dict(word)
        if name := self.names.get(word["id"]):
            return {"text": name, "kind": "person"}
        return {"text": A_PERSON.text if word["id"] in self.names else _NOT_READ, "kind": "plain"}


async def _refuse_other_files(graph: Any, artifact_id: str) -> None:  # noqa: ANN401
    doc = await graph.get_document(artifact_id, CollectionNames.ARTIFACTS.value, raise_on_error=True)
    if (doc or {}).get("artifactType") != ArtifactType.DASHBOARD_SNAPSHOT.value:
        raise NoSuchReport


__all__ = ["NoSuchReport", "ReportClosed", "open_report"]
