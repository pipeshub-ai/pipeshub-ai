"""The tiles of a dashboard for one person, now.

``read_asked`` reads what was asked and refuses what is wrong with it, before anything is looked up. ``answer`` then makes
the viewer, starts every query of the page in one place (``_Page._run_all``), decides each tile (``result.tile_result``) and
gives a body to send. A query that names something by its key comes alone in its request: when it finds nothing the person
may open, or names a place they are not shown, its answer is sent ``KEYED_SECONDS`` after the request began, whatever
happened inside, and no line of the log tells what did.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import Counter
from dataclasses import dataclass, field, replace
from hashlib import sha256
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import spawn_in_request
from app.modules.dashboards.contract import (
    Definition,
    DefinitionRefused,
    Refusal,
    TileNotRunnable,
    TileRef,
    lost_a_key,
    query_keys,
)
from app.modules.dashboards.describe import (
    Names,
    NamesUnread,
    describe,
    places,
    with_people,
)
from app.modules.dashboards.limits import (
    ANSWER_SECONDS,
    FOLLOW_UP_SECONDS,
    KEYED_SECONDS,
    LAST_SYNC_SECONDS,
    LEAST_RUN_SECONDS,
    QUIET_MINUTES,
    RUNS_AT_ONCE,
    Limits,
    LimitsUnavailable,
    Places,
    a_turn,
)
from app.modules.dashboards.plan import (
    PageMarkRefused,
    QueryRun,
    named_apps,
    plan_runs,
    without_places,
)
from app.modules.dashboards.result import (
    HoldsRole,
    Keys,
    RunOutcome,
    TileResult,
    ViewerFacts,
    tile_result,
)
from app.modules.dashboards.source import RecordsSource, TileSource
from app.modules.dashboards.words import request_anchor, tile_words
from app.modules.retrieval.entity_permissions import EntityAccessError
from app.modules.retrieval.listing_cursor import CursorSealer
from app.modules.retrieval.record_query.folded import log_not_asked
from app.utils import clock
from app.utils.db_query_log import slow_queries_untold
from app.utils.error_class import log_failure
from app.utils.logging_fields import log_event
from harness_core.contracts import canonical_json

if TYPE_CHECKING:
    from collections.abc import (
        Awaitable,
        Callable,
        Coroutine,
        Iterable,
        Mapping,
        Sequence,
    )

    from app.modules.dashboards.viewer import Viewer
    from app.modules.dashboards.words import Words
    from app.modules.retrieval.record_query.relative_time import TimeAnchor

logger = logging.getLogger(__name__)

IN_RUN_NOTE: Final = "The saved dashboard will count everything you can open."
DATES_NOTE: Final = "It does not keep to the dates chosen for this chat."
# As many sources as one answer names; the rest are counted.
_MOST_SOURCES: Final = 50
_MARK_LABEL: Final = b"dashboard-page-mark-v1"
_NO_MARKS: Final[Mapping[TileRef, str]] = MappingProxyType({})


class AskedWrongly(ValueError):
    """The request cannot be answered as asked; ``code`` says why, in a word of ours."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Asked:
    """What one request asks for. ``follow_up``: only the tiles that were too slow, given more time. ``by_person``: the
    person asked for it themselves, so a query that was hushed is run. ``dashboard`` only binds page marks. ``draft``: it is
    being written, so what cannot be counted for its author is refused and not only said."""

    definition: Definition
    tiles: tuple[TileRef, ...]
    marks: Mapping[TileRef, str] = field(default_factory=lambda: _NO_MARKS)
    dashboard: str | None = None
    follow_up: bool = False
    by_person: bool = False
    draft: bool = False
    # The runs it takes, without the page marks, which only the viewer can open.
    runs: tuple[QueryRun, ...] = field(init=False)
    # The one query of it that names something by its key.
    keyed: str | None = field(init=False)

    def __post_init__(self) -> None:
        shown = self.shown
        if len(set(self.tiles)) != len(self.tiles) or not self.tiles or any(
                ref not in shown and ref not in self.definition.unsupported for ref in self.tiles):
            raise AskedWrongly("unknown_tile")
        queries = {tile["query"] for tile in shown.values() if "query" in tile}
        keyed = [name for name in queries if names_a_key(self.definition, name)]
        if keyed and (len(queries) > 1 or self.follow_up):
            raise AskedWrongly("ask_apart")
        if any(ref not in shown or shown[ref]["type"] != "table" for ref in self.marks):
            raise AskedWrongly("page_mark_refused")
        object.__setattr__(self, "keyed", keyed[0] if keyed else None)
        object.__setattr__(self, "runs", plan_runs(self.definition, shown))

    @property
    def shown(self) -> dict[TileRef, dict[str, Any]]:
        """The tiles asked for that this version can read, in the order asked."""
        out = {}
        for ref in self.tiles:
            try:
                out[ref] = self.definition.tile(ref)
            except TileNotRunnable:
                continue
        return out

    @property
    def questions(self) -> frozenset[str]:
        """Each query it asks, as text: the same one is the same text in another dashboard too."""
        return frozenset(canonical_json(self.definition.data["queries"][run.query]).decode() for run in self.runs)

    @property
    def seconds(self) -> float:
        return KEYED_SECONDS if self.keyed else FOLLOW_UP_SECONDS if self.follow_up else ANSWER_SECONDS


@dataclass(frozen=True)
class Answer:
    """A body to send, and what is left to do once it was sent: ``sent`` gives its places back."""

    body: dict[str, Any]
    _places: Places
    _limits: Limits
    _hush: str | None = None

    async def sent(self) -> None:
        try:
            if self._hush is not None:
                await self._limits.hush(self._hush)
        except Exception as exc:
            log_failure(logger, "dashboards.not_hushed", exc, include_error_text=False)
        finally:
            await self._places.release()


def names_a_key(definition: Definition, query: str | None = None) -> bool:
    """Whether ``query`` of ``definition``, or any of its queries, names something by its key."""
    queries = definition.data["queries"]
    return any(query_keys(queries[name]) for name in ([query] if query is not None else queries))


def apart(definition: Definition) -> list[list[TileRef]]:
    """The tiles as they are to be asked for: those of queries without keys together, and those of each other query on
    their own."""
    together: list[TileRef] = []
    alone: dict[str, list[TileRef]] = {}
    for place, listed in enumerate(definition.data["tiles"]):
        ref = listed.get("id", place)
        name = None if ref in definition.unsupported else definition.tile(ref).get("query")
        keyed = name is not None and names_a_key(definition, name)
        (alone.setdefault(str(name), []) if keyed else together).append(ref)
    return [group for group in (together, *alone.values()) if group]


async def answer(
    asked: Asked, viewer_of: Callable[[], Awaitable[Viewer]], limits: Limits, *, org_id: str, user_id: str, started: float,
    source_of: Callable[[Definition, Any], TileSource] = RecordsSource,
) -> Answer:
    """The answer to ``asked``, whose request began at ``started`` (``clock.monotonic``). The caller calls its ``sent``
    after sending it, whatever became of the sending. Raises OverLimit and LimitsUnavailable, AskedWrongly for a page mark
    that was not made for this person, dashboard, tile and query, DefinitionRefused for a draft (``Asked.draft``), and
    EntityAccessError when page marks cannot be made or read now."""
    seconds = asked.seconds
    held = await _taken(limits.take(
        org_id, user_id, runs=len(asked.runs), keyed=asked.keyed is not None, seconds=seconds),
        started + min(seconds, ANSWER_SECONDS))
    try:
        if asked.follow_up:
            more = await _in_time(limits.more_time(org_id, user_id, asked.questions), started + ANSWER_SECONDS)
            if more is None:
                raise LimitsUnavailable
            seconds = seconds if more else ANSWER_SECONDS
        with _untold(asked.keyed is not None):
            body, hush = await _Page(asked, limits, source_of, (org_id, user_id), started, started + seconds).made(viewer_of)
    except BaseException:
        await held.release()
        raise
    return Answer(body, held, limits, hush)


async def answer_description(
    definition: Definition, viewer_of: Callable[[], Awaitable[Viewer]], limits: Limits, *, org_id: str, user_id: str,
    started: float, draft: bool = False,
) -> Answer:
    """What each tile of ``definition`` counts, in words with the names this viewer may see, and how its tiles are to be
    asked for. When a key names nothing the viewer is shown, the answer waits as that of such a query does. Raises
    NamesUnread beside what ``answer`` raises, and DefinitionRefused for a draft whose author cannot be counted it."""
    until = started + KEYED_SECONDS
    held = await _taken(limits.take(org_id, user_id, runs=1, keyed=False, seconds=KEYED_SECONDS), until)
    try:
        with _untold(names_a_key(definition)):
            body = await _described(definition, viewer_of, until, draft=draft)
    except BaseException:
        await held.release()
        raise
    return Answer(body, held, limits)


async def _described(
    definition: Definition, viewer_of: Callable[[], Awaitable[Viewer]], until: float, *, draft: bool,
) -> dict[str, Any]:
    viewer = await _in_time(viewer_of(), until)
    if viewer is None:
        raise NamesUnread
    queries = definition.data["queries"]
    names = Names({}, frozenset())
    # A viewer for whom nothing can be counted is told why, tile by tile, as they are when they ask for the numbers.
    if viewer.unsupported is None:
        names = await describe(viewer, (k for query in queries.values() for k in query_keys(query)), until)
    # A query that lost a key is to be repaired first: its tile keeps the sentence that says where.
    both = {name for name, query in queries.items() if not lost_a_key(query) and _names_both(viewer, query, names)}
    if draft and both:
        if None in names.of.values():
            await asyncio.sleep(max(0.0, until - clock.monotonic()))
        raise _refused_draft(definition, min(both))
    tiles = []
    for place, listed in enumerate(definition.data["tiles"]):
        ref = listed.get("id", place)
        why = "newer_version" if ref in definition.unsupported else viewer.unsupported
        if why is None and definition.tile(ref).get("query") in both:
            why = "collection_and_folder"
        if why is not None:
            tiles.append({"tile": ref, "status": "unsupported", "reason": why})
            continue
        tile = definition.tile(ref)
        keys = query_keys(queries[tile["query"]]) if "query" in tile else ()
        broken = "query" in tile and lost_a_key(queries[tile["query"]])
        # The words of a tile to repair say where the key was; it never counts, whoever asks.
        said = {"status": "unsupported", "reason": "needs_repair"} if broken else {"status": "ok"}
        tiles.append({
            "tile": ref, "type": tile["type"], **said, "sentence": _parts(names.words(tile_words(definition, ref))),
            "namesNothingYouCanOpen": any(names.of[k] is None for k in keys)})
    body = {"tiles": tiles,
            "requests": [{"tiles": group, "keyed": Asked(definition, tuple(group)).keyed is not None}
                         for group in apart(definition)],
            "names": [{"kind": k.kind, "id": k.id, "name": name} for k, name in names.of.items()]}
    if None in names.of.values():
        await asyncio.sleep(max(0.0, until - clock.monotonic()))
    return body


async def _taken(taking: Coroutine[Any, Any, Places], until: float) -> Places:
    """The places of an answer, which has to have them by ``until``: waiting for them is a part of its time. Raises
    LimitsUnavailable. What is taken after that, or for a caller that gave up, is given back."""
    task = spawn_in_request(taking)
    try:
        done, _ = await asyncio.wait({task}, timeout=max(0.0, until - clock.monotonic()))
    except BaseException:
        if task.done() and not task.cancelled() and task.exception() is None:
            await task.result().release()
        task.cancel()  # it gives back what it has
        raise
    if not done:
        task.cancel()
        raise LimitsUnavailable
    return task.result()


def _untold(keyed: bool) -> contextlib.AbstractContextManager[None]:  # noqa: FBT001
    """Around the work for something named by its key: how long the store took for it is in no line."""
    return slow_queries_untold() if keyed else contextlib.nullcontext()


class _Page:
    """One answer being made."""

    def __init__(
        self, asked: Asked, limits: Limits, source_of: Callable[[Definition, Any], TileSource], who: tuple[str, str],
        started: float, until: float,
    ) -> None:
        self._asked, self._limits, self._source_of, self._who = asked, limits, source_of, who
        self._started, self._until = started, until
        self._role: asyncio.Task[HoldsRole] | None = None
        # The names of the query's keys, for its sentence; None while they are not there.
        self._named: Names | None = None
        # Whether every run had its turn, and what was begun beside the runs.
        self._all_ran = True
        self._begun: list[asyncio.Task[Any]] = []

    async def made(self, viewer_of: Callable[[], Awaitable[Viewer]]) -> tuple[dict[str, Any], str | None]:
        """The body, and what to hush. Nothing begun for it outlives it."""
        try:
            return await self._made(viewer_of)
        finally:
            for task in self._begun:
                task.cancel()

    def _begin(self, work: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = spawn_in_request(work)
        self._begun.append(task)
        return task

    async def _made(self, viewer_of: Callable[[], Awaitable[Viewer]]) -> tuple[dict[str, Any], str | None]:
        asked = self._asked
        viewer = await _in_time(viewer_of(), self._until)
        if viewer is None:
            results = {ref: _refused(asked, ref) or TileResult("failed", "unavailable") for ref in asked.tiles}
            self._tell(results, ())
            return self._body(None, results, None), None
        cannot = {ref: viewer.cannot(tile, asked.definition.data["queries"][tile["query"]])
                  for ref, tile in asked.shown.items() if "query" in tile}
        ask = [ref for ref, why in cannot.items() if why is None] if viewer.context is not None else []
        marks = await self._opened(viewer) if ask else {}
        try:
            runs = plan_runs(asked.definition, ask, {ref: mark for ref, mark in marks.items() if ref in ask})
        except PageMarkRefused:
            raise AskedWrongly("page_mark_refused") from None
        zone = asked.definition.data["timezone"]
        anchor = request_anchor(viewer.now_ms, viewer.zone if zone == "viewer" else zone)
        source = self._source_of(asked.definition, anchor)
        names, keys, outcomes, hush = None, "none", [RunOutcome("failed")] * len(runs), None
        if asked.keyed is not None and runs:
            names, keys, outcomes, hush = await self._keyed(viewer, runs, anchor)
        elif runs:
            outcomes = await self._run_all(viewer, source, runs)
        both = names is not None and _names_both(viewer, asked.definition.data["queries"][str(asked.keyed)], names)
        if both:
            cannot = dict.fromkeys(cannot, "collection_and_folder")
        results = await self._decided(viewer, source, runs, outcomes, names, keys, cannot)
        sources, more = await self._sources(viewer, outcomes, results)
        for ref, result in results.items():
            if result.next_mark is not None:
                sealed = await self._of_marks(self._sealer(viewer, ref).seal(result.next_mark.encode()))
                results[ref] = replace(result, next_mark=sealed)
        body = self._body(viewer, results, self._named) | ({"sources": sources} if sources else {}) | ({"moreSources": more} if more else {})
        if not any(r.reason == "nothing_visible" for r in results.values()):
            hush = None
        if asked.keyed is not None and runs and (
                not (both or _found_something(outcomes)) or not _all_places_shown(names)):
            # The last step but the log, so that nothing done for this answer moves the time it is sent at, and that no line
            # is written at a time which tells when the work was done.
            await asyncio.sleep(max(0.0, self._until - clock.monotonic()))
        self._tell(results, outcomes)
        if both and asked.draft:
            raise _refused_draft(asked.definition, str(asked.keyed))
        return body, hush

    async def _run_all(self, viewer: Viewer, source: TileSource, runs: Sequence[QueryRun]) -> list[RunOutcome]:
        """The one place where the queries of a page are started, so that they can share work: ``RUNS_AT_ONCE`` at a
        time, each when the worker has a turn for it, and those not ready in time are too slow."""
        slots = asyncio.Semaphore(RUNS_AT_ONCE)
        ran: list[QueryRun] = []

        async def one(run: QueryRun) -> RunOutcome:
            async with slots, a_turn(*self._who, self._until):
                if self._until - clock.monotonic() < LEAST_RUN_SECONDS:
                    return RunOutcome("timed_out")
                ran.append(run)
                outcome = await source.run(viewer, run, self._until)
            if _leaves_role_open(outcome) and _needs_me(self._asked.definition.data["queries"][run.query]["where"], frozenset()):
                self._ask_role(viewer, source)
            return outcome

        started = [spawn_in_request(one(run)) for run in runs]
        try:
            done, _ = await asyncio.wait(started, timeout=max(0.0, self._until - clock.monotonic()))
        finally:
            for task in started:
                task.cancel()
        self._all_ran = len(ran) == len(runs)
        return [task.result() if task in done else RunOutcome("timed_out") for task in started]

    def _ask_role(self, viewer: Viewer, source: TileSource) -> asyncio.Task[HoldsRole]:
        """Whether the viewer holds any role, asked once for the whole answer."""
        if self._role is None:
            self._role = self._begin(self._role_asked(viewer, source))
        return self._role

    async def _role_asked(self, viewer: Viewer, source: TileSource) -> HoldsRole:
        async with a_turn(*self._who, self._until):
            return await source.holds_role(viewer, self._until)

    # --- a query that names something by its key -------------------------------------------------------------------------

    async def _keyed(
        self, viewer: Viewer, runs: Sequence[QueryRun], anchor: TimeAnchor,
    ) -> tuple[Names | None, Keys, list[RunOutcome], str | None]:
        """What the viewer is shown of the query's keys and what its answer may say for that, how its runs ended, and what to
        hush if they are shown nothing."""
        definition, name = self._asked.definition, str(self._asked.keyed)
        query = definition.data["queries"][name]
        seen = await _places(viewer, query, self._until)
        if seen is None:
            # Which places take part is not known, so nothing is asked: an outage, the same for whatever they name.
            return None, "none", [RunOutcome("failed")] * len(runs), None
        naming = self._begin(with_people(viewer, seen, self._until))
        # A container or record they are not shown takes no part in the question, whether it exists or not. What is then
        # answered is about the rest, and says so; without any rest there is nothing to run.
        where = without_places(query["where"], lambda key: seen.of.get(key) is not None)
        keys: Keys = "others"
        outcomes, hush = [RunOutcome("timed_out")] * len(runs), None
        if where is not None and not _names_both(viewer, {"where": where}, seen):
            left = {**query, "where": where}
            keys, what = _keys(left, seen), _what(viewer, definition, left)
            if keys != "others" or not await self._left_alone(what):
                data = {**definition.data, "queries": {**definition.data["queries"], name: left}}
                outcomes = await self._run_all(viewer, self._source_of(replace(definition, data=data), anchor), runs)
                # A failure, or a run that had no turn, says nothing about the question: the next look may ask it again.
                if self._all_ran and not any(o.ended == "failed" for o in outcomes):
                    hush = what
        # Names that are not there when the numbers are do not hold them up.
        if naming.done() or not _found_something(outcomes):
            self._named = await _in_time(naming, self._until)
        return seen, keys, outcomes, hush

    async def _left_alone(self, what: str) -> bool:
        """Whether ``what`` showed nothing a while ago and is not run again now."""

        async def quiet() -> bool:
            return await self._limits.is_quiet(what) and not (self._asked.by_person and await self._limits.again(what))

        try:
            return bool(await _in_time(quiet(), self._until))
        except Exception as exc:
            log_failure(logger, "dashboards.quiet_unread", exc, include_error_text=False)
            return False

    # --- from runs to tiles -------------------------------------------------------------------------------------------------

    async def _decided(
        self, viewer: Viewer, source: TileSource, runs: Sequence[QueryRun], outcomes: Sequence[RunOutcome],
        names: Names | None, keys: Keys, cannot: Mapping[TileRef, Any],
    ) -> dict[TileRef, TileResult]:
        asked, queries = self._asked, self._asked.definition.data["queries"]
        ran = {ref: outcome for run, outcome in zip(runs, outcomes, strict=True) for ref in run.tiles}
        # One run of a query that found something settles it for the others: "nothing you can open" would be untrue there.
        if keys == "others" and _found_something(outcomes):
            keys = "others_all_visible"
        decided: dict[TileRef, TileResult] = {}
        for ref in asked.tiles:
            if (refused := _refused(asked, ref)) is not None:
                decided[ref] = refused
                continue
            tile = asked.shown[ref]
            if tile["type"] == "text":
                decided[ref] = TileResult("ok")
                continue
            query = queries[tile["query"]]
            facts = ViewerFacts(
                keys=keys, unsupported=cannot[ref], access_unread=viewer.context is None,
                left_out=viewer.context is not None and viewer.context.left_out,
                needs_me=_needs_me(query["where"], names.mine if names is not None else frozenset()))
            outcome = ran.get(ref, RunOutcome("failed"))
            result = tile_result(outcome, tile, facts)
            if facts.needs_me and result.reason == "unfinished" and _leaves_role_open(outcome):
                role = await _in_time(asyncio.shield(self._ask_role(viewer, source)), self._until)
                result = tile_result(outcome, tile, replace(facts, caller_holds_role=role or "unknown"))
            decided[ref] = result
        return decided

    async def _sources(
        self, viewer: Viewer, outcomes: Sequence[RunOutcome], results: Mapping[TileRef, TileResult],
    ) -> tuple[list[dict[str, Any]], int]:
        """The apps that were read, named as the viewer sees them, and when each was last brought up to date; and how many
        more there are. None beside a tile that shows nothing: that such an answer lacks them must not say why."""
        if all(r.value is None and r.lower_bound is None for r in results.values()):
            return [], 0
        names = viewer.context.app_names if viewer.context is not None else {}
        ids = sorted({c for o in outcomes if o.result is not None for c in o.result.connector_ids}, key=lambda i: (names.get(i, ""), i))
        shown = ids[:_MOST_SOURCES]
        synced: dict[str, Any] = {}
        try:
            # The numbers are there: they do not wait long for this.
            soon = min(self._until, clock.monotonic() + LAST_SYNC_SECONDS)
            docs = await _in_time(viewer.graph.get_nodes_by_field_in(
                CollectionNames.APPS.value, "id", shown, return_fields=["id", "lastSyncFinishedAtTimestamp"],
                raise_on_error=True), soon)
            synced = {str(d["id"]): d.get("lastSyncFinishedAtTimestamp") for d in docs or ()}
        except Exception as exc:
            log_failure(logger, "dashboards.last_sync_unread", exc, include_error_text=False)
        return [{"name": names.get(i), "lastSyncedAt": synced.get(i)} for i in shown], len(ids) - len(shown)

    # --- page marks -------------------------------------------------------------------------------------------------------------

    def _sealer(self, viewer: Viewer, ref: TileRef) -> CursorSealer:
        tile = self._asked.definition.tile(ref)
        bound_to = canonical_json([
            viewer.org_id, viewer.user_id, self._asked.dashboard, ref, tile["sort"],
            self._asked.definition.data["queries"][tile["query"]]])
        return CursorSealer(viewer.config_service, _MARK_LABEL, bound_to)

    async def _of_marks(self, work: Awaitable[Any]) -> Any:  # noqa: ANN401 - a mark, or what is in one
        """``work`` within the answer's time. Raises EntityAccessError when the secret of the marks is not there."""
        done = await _in_time(work, self._until)
        if done is None:
            raise EntityAccessError("the secret of the page marks was not read in time")
        return done

    async def _opened(self, viewer: Viewer) -> dict[TileRef, str]:
        try:
            return {ref: (await self._of_marks(self._sealer(viewer, ref).unseal(mark))).decode()
                    for ref, mark in self._asked.marks.items()}
        except ValueError:
            raise AskedWrongly("page_mark_refused") from None

    # --- the body ----------------------------------------------------------------------------------------------------------------

    def _body(
        self, viewer: Viewer | None, results: Mapping[TileRef, TileResult], names: Names | None,
    ) -> dict[str, Any]:
        asked = self._asked
        zone = asked.definition.data["timezone"]
        body: dict[str, Any] = {"tiles": [self._tile(ref, results[ref], names) for ref in asked.tiles]}
        if viewer is not None:
            read_in = viewer.zone if zone == "viewer" else zone
            anchor = request_anchor(viewer.now_ms, read_in)
            body |= {"now": viewer.now_ms, "today": anchor.today().isoformat(), "timezone": read_in,
                     "timezoneOf": "viewer" if zone == "viewer" else "dashboard", "narrowed": viewer.narrowed}
            if viewer.in_run:
                body["note"] = f"{IN_RUN_NOTE} {DATES_NOTE}" if viewer.dated else IN_RUN_NOTE
        return body

    def _tell(self, results: Mapping[TileRef, TileResult], outcomes: Iterable[RunOutcome]) -> None:
        """The lines of this answer, written when it is made and not before."""
        for outcome in outcomes:
            if outcome.error is not None:
                log_failure(logger, "dashboards.run_failed", outcome.error, include_error_text=False)
            if outcome.result is not None and outcome.result.not_asked is not None:
                log_not_asked(logger, outcome.result.not_asked)
        keyed = self._asked.keyed is not None
        took = {} if keyed else {"duration_ms": int((clock.monotonic() - self._started) * 1000)}
        log_event(
            logger, "dashboards.evaluated", tiles=len(results), runs=len(self._asked.runs), keyed=keyed, **took,
            **{f"tiles_{status}": n for status, n in Counter(r.status for r in results.values()).items()})

    def _tile(self, ref: TileRef, result: TileResult, names: Names | None) -> dict[str, Any]:
        tile = self._asked.shown.get(ref, {})
        out: dict[str, Any] = {
            "tile": ref, "type": tile.get("type"), "status": result.status, "reason": result.reason, "value": result.value}
        if tile.get("type") == "text":
            return out
        # What is absent is none, 0 or not so.
        also = {
            "total": result.total, "lowerBound": result.lower_bound, "undecided": result.undecided or None,
            "withoutNumber": result.without_number or None, "lacking": dict(result.lacking) or None,
            "neverCarried": dict(result.never_carried) or None, "archivedNotCounted": result.archived or None,
            "leftOut": result.left_out or None,
            "checkAgainAfterSeconds": QUIET_MINUTES * 60 if result.reason == "nothing_visible" else None,
        }
        if result.value is not None and tile["type"] in ("bar", "line"):
            also |= {
                "groups": [{"key": g.key, "label": g.label, "count": g.count} for g in result.groups],
                "otherGroups": result.other_groups, "groupsCapped": result.groups_capped or None,
                "ungrouped": result.ungrouped or None, "olderRecords": result.older or None,
            }
        if result.value is not None and tile["type"] == "table":
            also |= {
                "rows": [{**{k: row[k] for k in ("title", "url", "app")}, "id": row["record_id"],
                          "cells": {c: row["cells"].get(c) for c in tile["columns"] if c != "title"}} for row in result.rows],
                "nextPageMark": result.next_mark,
            }
        if tile:
            also["sentence"] = _sentence(self._asked.definition, ref, names)
        return out | {name: value for name, value in also.items() if value is not None}


def _refused(asked: Asked, ref: TileRef) -> TileResult | None:
    return TileResult("unsupported", "newer_version") if ref in asked.definition.unsupported else None


def _found_something(outcomes: Iterable[RunOutcome]) -> bool:
    return any(o.result is not None and o.result.total for o in outcomes)


def _names_both(viewer: Viewer, query: Mapping[str, Any], names: Names) -> bool:
    """Whether ``query`` names an app and a container inside one, and the viewer is shown both. One question to the record
    query asks for either, whatever else the query names and whether anything could match it."""
    if viewer.context is None:
        return False
    shown = [key.id for key in query_keys(query) if key.kind == "container" and names.of.get(key) is not None]
    return named_apps({"where": [{"container": {"ids": shown}}]}, viewer.context.app_ids)[1]


def _refused_draft(definition: Definition, query: str) -> DefinitionRefused:
    place = next(n for n, c in enumerate(definition.data["queries"][query]["where"]) if "container" in c)
    return DefinitionRefused(Refusal("misplaced", f"queries.{query}.where[{place}].container"))


def _all_places_shown(names: Names | None) -> bool:
    return names is not None and all(name is not None for key, name in names.of.items() if key.kind != "person")


def _leaves_role_open(outcome: RunOutcome) -> bool:
    """Only a zero that is known to be one asks whether the viewer holds a role at all."""
    return outcome.result is not None and not outcome.result.total and outcome.result.checked_all and not outcome.reach_cut


async def _in_time(work: Awaitable[Any], until: float) -> Any:  # noqa: ANN401 - whatever the work gives
    """What ``work`` gives, or None when it is not ready at ``until``. It is not waited for after that, not even to stop."""

    async def run() -> Any:  # noqa: ANN401
        return await work

    task = spawn_in_request(run())
    try:
        done, _ = await asyncio.wait({task}, timeout=max(0.0, until - clock.monotonic()))
    finally:
        task.cancel()  # changes nothing for one that is ready
    return task.result() if done else None


async def _places(viewer: Viewer, query: Mapping[str, Any], until: float) -> Names | None:
    try:
        return await _in_time(places(viewer, query_keys(query), until), until)
    except NamesUnread:
        return None


def _keys(query: Mapping[str, Any], names: Names) -> Keys:
    """Of a query without the places they are not shown: only another person still counts as not shown, also when their name
    was."""
    others = any(k.kind == "person" and k.id not in names.mine for k in query_keys(query))
    return "others" if others else "others_all_visible"


def _needs_me(where: Iterable[Mapping[str, Any]], mine: frozenset[str]) -> bool:
    """Whether every match must be the viewer's own: not when they are one branch of an any_of, or negated."""
    return any(
        ("person" in c and ("is" in c["person"] or (bool(c["person"].get("ids")) and set(c["person"]["ids"]) <= mine)))
        or _needs_me(c.get("all_of", ()), mine) for c in where)


def _what(viewer: Viewer, definition: Definition, query: Mapping[str, Any]) -> str:
    """What a hushed query is known by: the person, everything that limits what is counted for them now, the day it is for
    them, and the question; never a tile or a dashboard."""
    limits = [sorted(viewer.context.app_ids), sorted(map(repr, viewer.context.row_scopes))] if viewer.context is not None else []
    zone = viewer.zone if definition.data["timezone"] == "viewer" else definition.data["timezone"]
    return sha256(canonical_json([
        viewer.org_id, viewer.user_id, limits, zone, request_anchor(viewer.now_ms, zone).today().isoformat(),
        definition.data["weekStartsOn"], query,
    ])).hexdigest()[:40]


def _sentence(definition: Definition, ref: TileRef, names: Names | None) -> list[dict[str, str]] | None:
    """What a tile counts, with names for its keys; None for a text, and while the names could not be read."""
    words = tile_words(definition, ref)
    if names is not None:
        words = names.words(words)
    elif any(w.kind not in ("plain", "value") for w in words):
        return None
    return _parts(words) or None


def _parts(words: Words) -> list[dict[str, str]]:
    return [{"text": word.text, "kind": word.kind} for word in words]


__all__ = ["DATES_NOTE", "IN_RUN_NOTE", "Answer", "Asked", "AskedWrongly", "answer", "answer_description", "apart"]
