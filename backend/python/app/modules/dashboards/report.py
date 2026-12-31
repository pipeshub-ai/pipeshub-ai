"""A report: what the tiles of a dashboard show its maker now, kept as an artifact of one version.

``make_report`` asks the one evaluator, as the maker, and stores the answer with the ids of every record a fact of which is
in it. Who may read it later is not decided here: the artifact registry gives a version only to people who can open all it
was made from (``artifact_registry/source_access``). What this module owes that rule is the list. So a part of an answer that
speaks of a record which is not on the list is left out (``_KEPT``), and a report that says something no record on the list
stands for (nothing was found, or not everything was counted) is stored as one whose sources are not known: its maker's alone.

A report holds no name and no email of a person that this module wrote: it holds their ids, and whoever opens it is shown the
names they may see then. So it never has to be written again when somebody leaves, or is called something else.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
from collections import Counter
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final
from zoneinfo import ZoneInfo

from app.core.org_context import spawn_in_request
from app.models.entities import ArtifactType
from app.modules.dashboards.availability import dashboards_on
from app.modules.dashboards.contract import QueryKey, query_conditions
from app.modules.dashboards.describe import ids_to_keep, names_person
from app.modules.dashboards.evaluator import (
    Asked,
    answer,
    answer_description,
    apart,
)
from app.modules.dashboards.limits import KEYED_AT_ONCE
from app.modules.dashboards.source import RecordsSource
from app.modules.dashboards.words import Word, named, tile_words
from app.services.artifact_registry.access import AccessDeniedError
from app.services.artifact_registry.erasure import ArtifactEraser
from app.services.artifact_registry.models import Actor, ArtifactProvenance
from app.services.artifact_registry.registry import ArtifactRegistryService
from app.utils import clock
from app.utils.error_class import log_failure
from app.utils.logging_fields import log_event
from harness_core.artifacts.types import MAX_PROVENANCE_SOURCES

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence

    from app.config.configuration_service import ConfigurationService
    from app.modules.dashboards.contract import Definition, TileRef
    from app.modules.dashboards.evaluator import Answer
    from app.modules.dashboards.limits import Limits
    from app.modules.dashboards.plan import QueryRun
    from app.modules.dashboards.result import HoldsRole, RunOutcome
    from app.modules.dashboards.viewer import Viewer
    from app.modules.dashboards.words import Words
    from app.modules.retrieval.record_query.relative_time import TimeAnchor

logger = logging.getLogger(__name__)

# Of what ``read_report`` reads. A stored report is never written again, so a new shape is a new version beside this one, and
# every version keeps an example that a test reads (tests/unit/modules/dashboards/stored_reports).
REPORT_SCHEMA_VERSION: Final = 1
REPORT_MIME_TYPE: Final = "application/vnd.pipeshub.dashboard-snapshot+json"
# Every source of a report is kept with it, so that the deletion of any of them reaches it. A report of more is not made. As
# many as the record query counts for one question before it stops.
MOST_SOURCES: Final = 20_000
# The parts of a tile's answer that speak of nothing but the records it matched. The others do not: records left out for a
# field they lack or never carry, archived ones, ones that could not be judged, the apps that were read.
_KEPT: Final = (
    "value", "total", "lowerBound", "withoutNumber", "groups", "otherGroups", "groupsCapped", "ungrouped", "olderRecords", "rows")
# What a viewer needs of the tile itself, to draw it. ``group_by`` says what the keys of its bars are: a person's id has no label;
# ``measure`` which field ``withoutNumber`` speaks of.
_DRAWN: Final = ("title", "width", "columns", "text", "group_by", "measure")
_A_PERSON: Final = Word("a person")
_UNNAMED: Final[Mapping[str, Word]] = MappingProxyType({
    "container": Word("something that is not counted here"),
    "parent": Word("something that is not counted here")})
# Whom a report was counted for: its owner, whom the registry knows, so it does not say who that is.
_THE_MAKER: Final = Word("", "maker")
# What looking up which people the counted records name may take, once the numbers are there. Without it a person is "a person".
_NAMING_SECONDS: Final = 3.0


class ReportsOff(Exception):
    """Dashboards are off, for this build or this organisation: no report is made. Those there are stay readable."""


class TooManySources(ValueError):
    """More records than a report can keep the ids of."""


class RecordsChanged(Exception):
    """A record of the report was deleted or closed to its maker while it was written, so nothing was kept. Trying again
    gives a report without it."""


class UnknownReport(ValueError):
    """The bytes are no report of a version this build reads."""


@dataclass(frozen=True)
class Report:
    """``only_for_maker``: why nobody else may read it, a reason for each tile that is the cause (``tile`` None: the whole
    report); empty for one that may be shared."""

    artifact_id: str
    only_for_maker: tuple[Mapping[str, Any], ...]


@dataclass
class _Sources:
    ids: set[str] = field(default_factory=set[str])
    # One of the records that each query counted, the same one each time.
    one_of: dict[str, str] = field(default_factory=dict[str, str])

    def of(self, definition: Definition, anchor: TimeAnchor) -> _Noting:
        return _Noting(RecordsSource(definition, anchor), self)


@dataclass(frozen=True)
class _Noting:
    """A ``TileSource`` that keeps which records its numbers come from."""

    inner: RecordsSource
    sources: _Sources

    async def run(self, viewer: Viewer, run: QueryRun, deadline: float) -> RunOutcome:
        outcome = await self.inner.run(viewer, run, deadline)
        if outcome.result is not None and (counted := outcome.result.matched_ids):
            self.sources.ids |= counted
            self.sources.one_of[run.query] = min(counted)
        return outcome

    async def holds_role(self, viewer: Viewer, deadline: float) -> HoldsRole:
        return await self.inner.holds_role(viewer, deadline)


async def make_report(
    definition: Definition, viewer_of: Callable[[], Awaitable[Viewer]], limits: Limits, *, org_id: str, user_id: str,
    graph: Any, blobs: Any, config_service: ConfigurationService,  # noqa: ANN401 - IGraphDBProvider, BlobStorage
) -> Report:
    """A report of ``definition`` for the person ``viewer_of`` gives, who is ``user_id``. Raises ReportsOff, TooManySources,
    RecordsChanged, and what ``evaluator.answer`` and ``answer_description`` raise; nothing is stored then."""
    if not await dashboards_on(config_service):
        raise ReportsOff
    sources = _Sources()
    viewer, described, bodies = await _answers(definition, viewer_of, limits, sources, org_id=org_id, user_id=user_id)
    shown = {tile["tile"]: tile for body in bodies for tile in body["tiles"]}
    refs = [listed.get("id", place) for place, listed in enumerate(definition.data["tiles"])]
    names = {QueryKey(n["kind"], n["id"]): n["name"] for n in described["names"]}
    on_records = await _people_on(viewer, definition, sources.one_of)
    kept_as = await ids_to_keep(viewer, {person for _, person in on_records} | {
        bar["key"] for ref in refs if _by_person(definition, ref) for bar in shown[ref].get("groups", ())})
    people: set[str] = set()
    tiles = []
    for ref in refs:
        query = None if ref in definition.unsupported else definition.tile(ref).get("query")
        # A person is told of only where both know them: the maker is shown people, and a counted record names this one.
        known = {key.id for key, name in names.items() if key.kind == "person" and name is not None and (str(query), key.id) in on_records}
        tiles.append(_tile(definition, ref, shown[ref], _Told(names, known, kept_as, sources.ids, people)))
    if len(sources.ids) > MOST_SOURCES:
        raise TooManySources
    why = _only_for_maker(definition, tiles, sources.ids)
    first = bodies[0]
    made_at = int(first.get("now") or clock.now_ms())
    zone = str(first.get("timezone") or "UTC")
    content = {
        "schemaVersion": REPORT_SCHEMA_VERSION, "definitionVersion": definition.data["schemaVersion"],
        "title": definition.data["title"], "layout": definition.data["layout"],
        "madeAt": made_at, "timezone": zone, "onlyForMaker": why, "people": sorted(people), "tiles": tiles,
    }
    artifact_id = await _stored(
        Actor(org_id=org_id, user_id=user_id), content, sorted(sources.ids), known=not why, name=_name(made_at, zone),
        graph=graph, blobs=blobs)
    # Not how many records: beside a query with a key that would tell what is told nowhere.
    log_event(logger, "dashboards.report_made", tiles=len(tiles), only_for_maker=bool(why),
              **{f"because_{reason}": n for reason, n in Counter(w["reason"] for w in why).items()})
    return Report(artifact_id, tuple(why))


def read_report(stored: bytes) -> dict[str, Any]:
    """A report as it was stored. The one way to read one: a version this build does not know is refused, never guessed at."""
    try:
        content = json.loads(stored)
    except ValueError as exc:
        raise UnknownReport from exc
    version = content.get("schemaVersion") if isinstance(content, dict) else None
    if type(version) is not int or version != REPORT_SCHEMA_VERSION:
        raise UnknownReport
    return content


async def _people_on(viewer: Viewer, definition: Definition, one_of: Mapping[str, str]) -> set[tuple[str, str]]:
    """By query and key, the people whom every record that a query counted names."""
    asked = [(query, person) for query in one_of for person in sorted(_people_of_every_match(definition.data["queries"][query]["where"]))]
    try:
        async with asyncio.timeout(_NAMING_SECONDS):
            return {(query, person) for query, person in asked if await names_person(viewer, one_of[query], person)}
    except Exception as exc:
        log_failure(logger, "dashboards.report_people_unread", exc, include_error_text=False)
        return set()


async def _answers(
    definition: Definition, viewer_of: Callable[[], Awaitable[Viewer]], limits: Limits, sources: _Sources, *, org_id: str,
    user_id: str,
) -> tuple[Viewer, dict[str, Any], list[dict[str, Any]]]:
    """Who looked, what each tile counts, and the answers of the whole page, asked for as a page asks, all of one viewer: one access, one
    reading of the clock. The numbers alone do not say it: an answer does not wait for the names its sentence holds."""
    turns = asyncio.Semaphore(KEYED_AT_ONCE)

    async def made() -> Viewer:
        return await viewer_of()

    looking = spawn_in_request(made())

    async def the_viewer() -> Viewer:
        return await asyncio.shield(looking)

    async def body_of(answering: Awaitable[Answer]) -> dict[str, Any]:
        got = await answering
        await got.sent()
        return got.body

    async def asked(tiles: Sequence[TileRef]) -> dict[str, Any]:
        async with turns:
            return await body_of(answer(
                Asked(definition, tuple(tiles)), the_viewer, limits, org_id=org_id, user_id=user_id, started=clock.monotonic(),
                source_of=sources.of))

    try:
        # Each ends by itself, so that every place in the limits is given back.
        ended = await asyncio.gather(
            body_of(answer_description(
                definition, the_viewer, limits, org_id=org_id, user_id=user_id, started=clock.monotonic())),
            *(asked(group) for group in apart(definition)), return_exceptions=True)
    except BaseException:
        looking.cancel()
        raise
    bodies: list[dict[str, Any]] = []
    for got in ended:
        if isinstance(got, BaseException):
            raise got
        bodies.append(got)
    return await looking, bodies[0], bodies[1:]


def _tile(
    definition: Definition, ref: TileRef, answered: Mapping[str, Any], told: _Told,
) -> dict[str, Any]:
    """A tile as it is kept. Its sentence says whom it was counted for, since others read it too."""
    kept: dict[str, Any] = {"tile": ref, "type": answered["type"], "status": answered["status"], "reason": answered["reason"]}
    if ref in definition.unsupported:
        return kept
    tile = definition.tile(ref)
    kept |= {part: tile[part] for part in _DRAWN if part in tile}
    kept |= {part: answered[part] for part in _KEPT if answered.get(part) is not None}
    if "groups" in kept and _by_person(definition, ref):
        kept["groups"] = told.bars(kept["groups"])
    if words := tile_words(definition, ref, _THE_MAKER):
        kept["sentence"] = told.sentence(words)
    return kept


def _by_person(definition: Definition, ref: TileRef) -> bool:
    return ref not in definition.unsupported and "person_role" in definition.tile(ref).get("group_by", {})


@dataclass
class _Told:
    """What a tile of a report tells of, and the only way it gets in: ``name`` for a place, ``person`` for somebody."""

    names: Mapping[QueryKey, str | None]
    # The people this tile may tell of in its sentence.
    known: Collection[str]
    # By any id of a person, the one that is kept (``ids_to_keep``).
    kept_as: Mapping[str, str]
    sources: set[str]
    people: set[str]

    def name(self, key: QueryKey) -> str | None:
        """Makes the thing a source as it gives the name, whatever the name is: one that shows nothing still tells that there is
        such a thing."""
        name = self.names.get(key)
        if name is not None:
            self.sources.add(key.id)
        return name

    def person(self, person_id: str) -> str:
        """The id alone, listed with the report's people. Whoever opens the report is told the name they may see then."""
        kept = self.kept_as[person_id]
        self.people.add(kept)
        return kept

    def bars(self, groups: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Bars of people without their labels, and in an order that does not follow from them."""
        return sorted(({"key": self.person(g["key"]), "count": g["count"]} for g in groups), key=lambda bar: (-bar["count"], bar["key"]))

    def sentence(self, words: Words) -> list[dict[str, str]]:
        """``words`` with names for places and ids for people, and for a key without either words that say nothing of the thing
        or its maker's access to it."""
        return [self._word(word) for word in words]

    def _word(self, word: Word) -> dict[str, str]:
        if word.kind == "maker":
            return {"kind": "maker"}
        if word.kind == "person" and word.text in self.known:
            return {"kind": "person", "id": self.person(word.text)}
        if word.kind == "person":
            word = _A_PERSON
        elif word.kind in _UNNAMED and self.names.get(QueryKey(word.kind, word.text)) is None:
            word = _UNNAMED[word.kind]
        (said,) = named((word,), self.name)
        return {"text": said.text, "kind": said.kind}


def _people_of_every_match(where: Sequence[Mapping[str, Any]]) -> set[str]:
    """The people whose role every record that fits ``where`` holds: not one of several, nor one that is ruled out."""
    out: set[str] = set()
    for condition in where:
        if len(ids := condition.get("person", {}).get("ids", ())) == 1:
            out |= set(ids)
        out |= _people_of_every_match(condition.get("all_of", ()))
    return out


def _speaks_of_parents(definition: Definition, ref: TileRef) -> bool:
    """Whether the tile asks if a record has a parent the maker can open, without saying which: an answer about records that
    are not in the report, and that a reader of it may not know of."""
    query = definition.data["queries"][definition.tile(ref)["query"]]
    return any("missing" in condition.get("parent", {}) for condition in query_conditions(query))


def _only_for_maker(
    definition: Definition, tiles: Sequence[Mapping[str, Any]], sources: set[str],
) -> list[dict[str, Any]]:
    """Why nobody but the maker may read these tiles. "Nothing" is true for the maker alone, and no record stands for it."""
    why: list[dict[str, Any]] = []
    for tile in tiles:
        if tile["status"] != "ok":
            why.append({"tile": tile["tile"], "reason": tile["reason"]})
        elif tile["type"] != "text" and not tile.get("total"):
            why.append({"tile": tile["tile"], "reason": "zero"})
        elif tile["type"] != "text" and _speaks_of_parents(definition, tile["tile"]):
            why.append({"tile": tile["tile"], "reason": "parents_not_named"})
    if not sources and not why:
        # Kept as known, no source at all would open it to everybody it is given to.
        why.append({"tile": None, "reason": "no_records"})
    if len(sources) > MAX_PROVENANCE_SOURCES:
        why.append({"tile": None, "reason": "too_many_records"})
    return why


def _name(made_at: int, zone: str) -> str:
    """The artifact's name is told in more places than its content, so it holds nothing of the dashboard."""
    return f"Report {dt.datetime.fromtimestamp(made_at / 1000, tz=ZoneInfo(zone)):%Y-%m-%d %H.%M}.json"


async def _stored(
    maker: Actor, content: Mapping[str, Any], sources: list[str], *, known: bool, name: str, graph: Any, blobs: Any,  # noqa: ANN401
) -> str:
    """The id of the report. It is written by a task of its own: a request that is cancelled in the middle, a closed page, would
    leave a file that nothing leads to. Then what was written is taken back, without anybody waiting for it."""
    writing = spawn_in_request(_written(maker, content, sources, known=known, name=name, graph=graph, blobs=blobs))
    try:
        return await asyncio.shield(writing)
    except asyncio.CancelledError:
        undoing = spawn_in_request(_unwanted(writing, ArtifactEraser(graph, blobs), maker.org_id))
        _UNDOING.add(undoing)
        undoing.add_done_callback(_UNDOING.discard)
        raise


# Held here, as a task that nothing refers to may be dropped before it ends.
_UNDOING: Final[set[asyncio.Task[None]]] = set()


async def _unwanted(writing: asyncio.Task[str], eraser: ArtifactEraser, org_id: str) -> None:
    _ = await asyncio.wait({writing})
    if writing.cancelled() or writing.exception() is not None:
        return      # it took back what it wrote itself
    await _erased(eraser, org_id, writing.result())


async def _erased(eraser: ArtifactEraser, org_id: str, artifact_id: str) -> None:
    """Never raises: a report that stays is found by an erase, through its sources and its owner."""
    try:
        await eraser.erase_one(org_id, artifact_id)
    except Exception as exc:
        log_failure(logger, "dashboards.report_not_taken_back", exc, include_error_text=False, artifact_id=artifact_id)


async def _written(
    maker: Actor, content: Mapping[str, Any], sources: list[str], *, known: bool, name: str, graph: Any, blobs: Any,  # noqa: ANN401
) -> str:
    registry = ArtifactRegistryService(graph, blobs)
    # Whole or not at all: ``provenance`` makes it so.
    made = await registry.register(
        actor=maker, name=name, artifact_type=ArtifactType.DASHBOARD_SNAPSHOT, mime_type=REPORT_MIME_TYPE,
        content=json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode(), conversation_id=None,
        source_tool="dashboards",
        provenance=ArtifactProvenance(
            version=1, run_id="", task_id="dashboard-report", source_record_ids=sources if known else None,
            named_record_ids=None if known else sources, recorded_at=int(content["madeAt"]),
            # Its maker is given it as any reader is, only while they can open every source themselves: a record that is
            # published to them opens nothing here.
            made_for_another=True,
        ),
    )
    # A record deleted before the report was there to be found kept its text in it. Read now, after it is there: whatever is
    # deleted later finds the report by its sources.
    try:
        _ = await registry.access.authorize_version(maker, made.artifact_id)
    except BaseException as exc:
        await _erased(ArtifactEraser(graph, blobs), maker.org_id, made.artifact_id)
        if isinstance(exc, AccessDeniedError):
            raise RecordsChanged from None
        raise
    return made.artifact_id


__all__ = [
    "MOST_SOURCES",
    "REPORT_SCHEMA_VERSION",
    "RecordsChanged",
    "Report",
    "ReportsOff",
    "TooManySources",
    "UnknownReport",
    "make_report",
    "read_report",
]
