"""A repo's code-graph build state, kept on its ``codeEdgeBuild`` sync point.

``BuildStateStore`` is the only code that reads or writes that sync point: the
indexing side marks a build as owed, a build begins and settles, the reconciler
reads what is owed and what is due, and the API reports it. A build's settle is a
compare-and-set on the lease token it began under and the request ids it read, so
a build that lost its lease, or a request that lands while it settles, is never
overwritten (O-6).
"""
from __future__ import annotations

import json
import logging
import random
import time
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any, NamedTuple
from uuid import uuid4

from app.config.constants.arangodb import CollectionNames
from app.modules.code_graph.version import EDGE_RULES_VERSION
from app.utils.env_config import env_int, env_positive_int
from app.utils.error_class import failure_reason, log_failure

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from logging import Logger

    from app.modules.code_graph.edge_builder import EdgeBuildResult
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

__all__ = [
    "BuildOutcome",
    "BuildState",
    "BuildStateStore",
    "GraphStatus",
    "claimed_build_already_ran",
    "PendingBuild",
    "RetryPolicy",
    "SYNC_POINT_SUFFIX",
    "SYNC_POINT_TYPE",
    "full_build_still_owed",
    "graph_status",
    "is_due",
    "needs_full_build",
    "new_request_id",
    "record_group_id_from_key",
    "request_is_stale",
    "still_owed",
    "sync_point_key_for",
]

SYNC_POINT_SUFFIX = "code-edge-build"
SYNC_POINT_TYPE = "codeEdgeBuild"
# A full sync that finds nothing changed re-indexes nothing, so nobody would ask for the build again: the repo's edges
# stay, and so does the state that says they are built.
_KEPT = {"keepOnFullSync": True}
# A request younger than this still has its message in flight (the publish
# dedupe window in edge_build_trigger is the same length).
REQUEST_IN_FLIGHT_MS = 60_000
# A repo whose files are still indexing is asked about again by the request its
# last file makes; the reconciler only needs to look back now and then.
_DEFER_MS = 30 * 60_000
_SETTLE_ATTEMPTS = 3
_OWED_FILES_RETRY_MS = 10 * 60_000
_WAITING_RETRY_MAX_MS = 10 * 60_000        # a build waiting for memory or scratch disk is tried again within this
_OWED_FILES_RETRY_MAX_MS = 6 * 3_600_000
# Unfinished records whose count has not moved across this service's deferred checks for this long have stopped moving: the build
# goes ahead without them (their re-sends are the indexing side's job) instead of waiting on them for ever.
STUCK_AFTER_HOURS = env_positive_int("CODE_EDGE_BUILD_STUCK_AFTER_HOURS", 6)
STUCK_AFTER_MS = STUCK_AFTER_HOURS * 3_600_000
GAP_SAMPLE_MAX = 5


class BuildOutcome(str, Enum):
    """What the last build attempt did; stored as ``edgeBuildStatus``."""

    BUILDING = "building"
    READY = "ready"
    WAITING_ON_INDEXING = "waiting_on_indexing"
    RETRYING = "retrying"
    FAILED = "failed"
    TOO_LARGE = "too_large"   # kept so rows written by older releases still parse; never written now
    # The graph is built except the files in ``skipped`` (they keep the edges they had).
    PARTIAL = "partial"
    # No build could run for want of memory or scratch disk; retried, never a failure.
    WAITING_ON_MEMORY = "waiting_on_memory"
    DEFERRED_DISK = "deferred_disk"


class GraphStatus(str, Enum):
    """What a reader of the repo's graph should be told about it."""

    NEVER_BUILT = "never_built"
    BUILDING = "building"
    READY = "ready"
    # Built, and a newer change is waiting for the next build.
    STALE = "stale"
    WAITING_ON_INDEXING = "waiting_on_indexing"
    RETRYING = "retrying"
    FAILED = "failed"
    TOO_LARGE = "too_large"
    PARTIAL = "partial"
    WAITING_ON_MEMORY = "waiting_on_memory"
    DEFERRED_DISK = "deferred_disk"


class BuildState(NamedTuple):
    last_build: int | None
    pending: bool
    requested_at: int | None
    # Unique per request; a build compares it with the one it started under,
    # so no clock has to agree with another service's.
    request_id: str | None = None
    # Set when a change only a full rebuild sees -- a deleted code file leaves
    # no record for an incremental build to start from. Cleared, by the same
    # id comparison, by the full build that served it.
    full_request_id: str | None = None
    outcome: str | None = None
    attempts: int = 0
    next_attempt_at: int | None = None
    last_error: str | None = None
    lease_token: str | None = None
    last_full_build: int | None = None
    # EDGE_RULES_VERSION of the last full build; another means rebuild in full.
    build_version: str | None = None
    # The records the running build selected, written before its first edge. A retry builds the union of this and a
    # fresh selection: the previous edges it was chosen from may be partly deleted after a crash.
    selection: tuple[str, ...] | None = None
    # Files a build could not process; they keep their edges and join every later selection until one builds.
    skipped: tuple[str, ...] = ()
    # What the last full and the last incremental build cost: the crossover between them is derived from these.
    full_duration_ms: int | None = None
    incremental_duration_ms: int | None = None
    incremental_records: int | None = None
    # Handed out by ``begin``, one more than the last build's: a later owner of the lease always holds a higher one.
    generation: int = 0
    # Retries of files a build left out (no readable facts), counted to space them out; reset when none is left.
    owed_attempts: int = 0
    # Times in a row a build found no memory or scratch disk: its own count, so waiting never stretches the retry gap of left-out files.
    waited_attempts: int = 0
    # When the last build that ran to the end started, including one that found nothing new and so kept the watermark
    # (``last_build``) where it was: the graph has seen every change made before this time.
    last_check: int | None = None
    # The graph covers at least this commit: ``lastSyncedCommit`` when the last build that left no file out (FAILED files aside)
    # began (read before its drain check). A sync that lands during the build can add some of its own edges too.
    graph_commit: str | None = None
    # The lowest count of the group's unfinished records across its deferred builds, and since when no check went below it: a
    # floor that holds for ``STUCK_AFTER_MS`` is records that stopped moving, and the build goes ahead without them.
    unfinished: int | None = None
    unfinished_since: int | None = None
    # What the last settled build left out for good, until a later build finds it gone: FAILED code files and stuck records it built
    # around, and up to ``GAP_SAMPLE_MAX`` of them as {"path", "status"}, ordered by record key (stored as JSON strings: a Neo4j
    # property cannot hold a map).
    failed_files: int = 0
    stuck_files: int = 0
    gap_sample: tuple[dict[str, str], ...] = ()
    # The Go module vote the last completed build resolved under (go.mod folder -> module path); None: not kept yet.
    go_modules: dict[str, str] | None = None


class PendingBuild(NamedTuple):
    org_id: str
    connector_id: str
    record_group_id: str
    state: BuildState


@dataclass(frozen=True)
class RetryPolicy:
    """Exponential backoff with jitter, ending in a terminal failure (O-5)."""

    base_ms: int = 60_000
    max_ms: int = 6 * 3_600_000
    max_failures: int = 6

    def next_attempt_at(self, failures: int, now_ms: int,
                        rand: Callable[[], float] = random.random) -> int | None:
        """When to retry after the ``failures``-th consecutive failure; None means give up."""
        if failures >= self.max_failures:
            return None
        delay = min(self.max_ms, self.base_ms * 2 ** max(0, failures - 1))
        return now_ms + int(delay * (1 + 0.2 * rand()))


DEFAULT_RETRY_POLICY = RetryPolicy(
    max_failures=max(1, env_int("CODE_EDGE_BUILD_MAX_FAILURES", 6)),
)


def sync_point_key_for(record_group_id: str) -> str:
    return f"{record_group_id}/{SYNC_POINT_SUFFIX}"


def record_group_id_from_key(sync_point_key: object) -> str | None:
    """Inverse of ``sync_point_key_for``; None for a key of another type."""
    if not isinstance(sync_point_key, str):
        return None
    record_group_id, sep, suffix = sync_point_key.rpartition("/")
    if not sep or suffix != SYNC_POINT_SUFFIX or not record_group_id:
        return None
    return record_group_id


def new_request_id() -> str:
    return uuid4().hex


def still_owed(state: BuildState, started_at_ms: int,
               started_request_id: str | None = None) -> bool:
    """Whether a build leaves one owed: someone asked again while it ran.

    That request was for records this build may not have seen, so clearing
    ``edgeBuildPending`` there would erase it. Decided by request id when there
    is one: comparing ``edgeBuildRequestedAt`` (the indexing service's clock)
    with ``started_at_ms`` (this service's) loses a request whenever the two
    clocks disagree by more than the gap between them. A mark written before
    request ids existed falls back to that comparison.
    """
    if state.request_id is not None or started_request_id is not None:
        return state.pending and state.request_id != started_request_id
    return state.requested_at is not None and state.requested_at > started_at_ms


def full_build_still_owed(state: BuildState, started_full_request_id: str | None) -> bool:
    """Whether a full rebuild is still owed after a build that started under *started_full_request_id*.

    Only a full build serves the request it saw; one asked for while it ran
    carries a new id and stays.
    """
    return state.full_request_id is not None and state.full_request_id != started_full_request_id


def request_is_stale(state: BuildState, now_ms: int) -> bool:
    """A pending build whose request is older than the dedupe window.

    Such a request is presumed lost, so the dedupe claim must not suppress the
    next one. A pending mark with no timestamp predates the field and is
    treated the same way.
    """
    if not state.pending:
        return False
    if state.requested_at is None:
        return True
    return now_ms - state.requested_at > REQUEST_IN_FLIGHT_MS


def claimed_build_already_ran(state: BuildState, now_ms: int) -> bool:
    """The build the current dedupe claim was taken for has started and settled.

    A request that loses the claim relies on that build reading it. When the
    build already started inside the window and none is running, nothing will:
    the request sat pending until the reconciler's sweep (up to 10 min, B3).
    """
    return (state.outcome != BuildOutcome.BUILDING.value and state.last_build is not None
            and now_ms - state.last_build < REQUEST_IN_FLIGHT_MS)


def is_due(state: BuildState, now_ms: int) -> bool:
    """Whether the reconciler should start this owed build now.

    A terminal failure waits for a new request, which the indexing side sends
    on the repo's next change; backoff holds a retry until its time.
    """
    if state.outcome == BuildOutcome.FAILED.value:
        return False
    if state.outcome == BuildOutcome.TOO_LARGE.value:
        # Written by a release that refused a repository for its size, owed or not (it cleared the mark unless a request came during
        # the count) and with a day's wait if it kept it. No size is refused now: the repository is built at once.
        return True
    if not request_is_stale(state, now_ms):
        return False
    return state.next_attempt_at is None or state.next_attempt_at <= now_ms


def needs_full_build(state: BuildState) -> bool:
    """A full rebuild is owed, never built, or the last one ran under another version."""
    return (state.full_request_id is not None or state.last_build is None
            or state.build_version != EDGE_RULES_VERSION)


def graph_status(state: BuildState | None) -> GraphStatus:
    """The one status a person or an agent is told for a repo's graph."""
    if state is None:
        return GraphStatus.NEVER_BUILT
    if state.outcome in (BuildOutcome.FAILED.value, BuildOutcome.RETRYING.value,
                         BuildOutcome.TOO_LARGE.value, BuildOutcome.BUILDING.value,
                         BuildOutcome.WAITING_ON_INDEXING.value, BuildOutcome.PARTIAL.value,
                         BuildOutcome.WAITING_ON_MEMORY.value, BuildOutcome.DEFERRED_DISK.value):
        return GraphStatus(state.outcome)
    if state.last_build is None:
        return GraphStatus.NEVER_BUILT
    # Edges resolved by other rules are stale until the full rebuild the reconciler owes them runs.
    return GraphStatus.STALE if state.pending or state.build_version != EDGE_RULES_VERSION else GraphStatus.READY


async def reported_graph_status(graph_provider: IGraphDBProvider, org_id: str, record_group_id: str,
                                state: BuildState | None) -> GraphStatus:
    """``graph_status``, except that a built graph whose repo still has files indexing is waiting on them: no build is
    asked for until the last one finishes, so the stored state still says ready. Raises when the records cannot be read."""
    from app.modules.code_graph.edge_build_trigger import group_has_unfinished_records
    status = graph_status(state)
    if status in (GraphStatus.READY, GraphStatus.STALE) and await group_has_unfinished_records(
            graph_provider, org_id, record_group_id):
        return GraphStatus.WAITING_ON_INDEXING
    return status


_STATE_FIELDS = (
    "lastEdgeBuildAt", "edgeBuildPending", "edgeBuildRequestedAt", "edgeBuildRequestId",
    "edgeBuildFullRequestId", "edgeBuildStatus", "edgeBuildAttempts", "edgeBuildNextAttemptAt",
    "edgeBuildLastError", "edgeBuildLeaseToken", "lastFullEdgeBuildAt", "edgeBuildVersion",
    "edgeBuildSelection", "edgeBuildSkipped", "edgeBuildFullDurationMs", "edgeBuildIncDurationMs",
    "edgeBuildIncRecords", "edgeBuildGeneration", "edgeBuildOwedAttempts",
    "edgeBuildWaitedAttempts", "lastEdgeCheckAt", "graphCommit", "edgeBuildUnfinished", "edgeBuildUnfinishedSince",
    "edgeBuildFailedFiles", "edgeBuildStuckFiles", "edgeBuildGapSample",
    "edgeBuildGoModules",
)


def _ms_or_none(value: object) -> int | None:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _str_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _state_from_row(row: dict[str, Any]) -> BuildState:
    return BuildState(
        _ms_or_none(row.get("lastEdgeBuildAt")),
        bool(row.get("edgeBuildPending")),
        _ms_or_none(row.get("edgeBuildRequestedAt")),
        _str_or_none(row.get("edgeBuildRequestId")),
        _str_or_none(row.get("edgeBuildFullRequestId")),
        _str_or_none(row.get("edgeBuildStatus")),
        _ms_or_none(row.get("edgeBuildAttempts")) or 0,
        _ms_or_none(row.get("edgeBuildNextAttemptAt")),
        _str_or_none(row.get("edgeBuildLastError")),
        _str_or_none(row.get("edgeBuildLeaseToken")),
        _ms_or_none(row.get("lastFullEdgeBuildAt")),
        _str_or_none(row.get("edgeBuildVersion")),
        _str_tuple(row.get("edgeBuildSelection")) if row.get("edgeBuildSelection") is not None else None,
        _str_tuple(row.get("edgeBuildSkipped")),
        _ms_or_none(row.get("edgeBuildFullDurationMs")),
        _ms_or_none(row.get("edgeBuildIncDurationMs")),
        _ms_or_none(row.get("edgeBuildIncRecords")),
        _ms_or_none(row.get("edgeBuildGeneration")) or 0,
        _ms_or_none(row.get("edgeBuildOwedAttempts")) or 0,
        _ms_or_none(row.get("edgeBuildWaitedAttempts")) or 0,
        _ms_or_none(row.get("lastEdgeCheckAt")),
        _str_or_none(row.get("graphCommit")),
        _ms_or_none(row.get("edgeBuildUnfinished")),
        _ms_or_none(row.get("edgeBuildUnfinishedSince")),
        _ms_or_none(row.get("edgeBuildFailedFiles")) or 0,
        _ms_or_none(row.get("edgeBuildStuckFiles")) or 0,
        _gap_sample(row.get("edgeBuildGapSample")),
        _go_modules_or_none(row.get("edgeBuildGoModules")),
    )


def _gap_sample(value: object) -> tuple[dict[str, str], ...]:
    out = []
    for item in _str_tuple(value)[:GAP_SAMPLE_MAX]:
        try:
            entry = json.loads(item)
        except ValueError:
            continue
        if isinstance(entry, dict):
            out.append(entry)
    return tuple(out)


def _go_modules_or_none(value: object) -> dict[str, str] | None:
    try:
        out = json.loads(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return out if isinstance(out, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in out.items()) else None


def _str_tuple(value: object) -> tuple[str, ...]:
    return tuple(v for v in value if isinstance(v, str)) if isinstance(value, (list, tuple)) else ()


def _non_empty(value: object) -> bool:
    return isinstance(value, str) and bool(value)


class BuildStateStore:
    """Reads and writes a repo's ``codeEdgeBuild`` sync point."""

    def __init__(self, graph_provider: IGraphDBProvider, log: Logger | None = None,
                 retry_policy: RetryPolicy = DEFAULT_RETRY_POLICY) -> None:
        self._graph = graph_provider
        self._log = log
        self._retry = retry_policy

    # -- reads ------------------------------------------------------------

    async def read(self, org_id: str, record_group_id: str) -> BuildState | None:
        """The repo's state; None when it has never been asked for a build."""
        rows = await self._graph.get_nodes_by_filters(
            collection=CollectionNames.SYNC_POINTS.value,
            filters={"orgId": org_id, "syncPointKey": sync_point_key_for(record_group_id)},
            return_fields=list(_STATE_FIELDS),
            # Unreadable must not read as "never built, nothing owed": a finishing
            # build would clear a request it never saw.
            raise_on_error=True,
        )
        return _state_from_row(rows[0]) if rows else None

    async def read_many(self, org_id: str, record_group_ids: list[str]) -> dict[str, BuildState]:
        """The state of each repo that has one, in one read; raises like ``read``."""
        if not record_group_ids:
            return {}
        rows = await self._graph.get_nodes_by_field_in(
            collection=CollectionNames.SYNC_POINTS.value, field_name="syncPointKey",
            field_values=[sync_point_key_for(g) for g in record_group_ids],
            return_fields=["orgId", "syncPointKey", *_STATE_FIELDS], raise_on_error=True,
        ) or []
        out: dict[str, BuildState] = {}
        for row in rows:
            group = record_group_id_from_key(row.get("syncPointKey"))
            if row.get("orgId") == org_id and group and group not in out:
                out[group] = _state_from_row(row)
        return out

    async def read_or_empty(self, org_id: str, record_group_id: str) -> BuildState:
        return await self.read(org_id, record_group_id) or BuildState(None, False, None)

    async def all(self, org_id: str | None = None, *, owed_only: bool = False) -> list[PendingBuild]:
        """Every repo's state, of ``org_id`` or of every org; with ``owed_only``, those still marked pending.

        The mark is written before the request is published and cleared only
        when a build settles, so a build that died with its process, or whose
        request was dead-lettered, is still visible here afterwards.
        """
        base: dict[str, Any] = {"syncDataPointType": SYNC_POINT_TYPE, **({"orgId": org_id} if org_id is not None else {})}
        # Owed: marked pending, or refused for its size by a release that had a limit. Those releases settled the refusal with
        # ``edgeBuildPending`` false, and no size is refused now.
        reads = [{**base, "edgeBuildPending": True}, {**base, "edgeBuildStatus": BuildOutcome.TOO_LARGE.value}] if owed_only else [base]
        rows: list[dict[str, Any]] = []
        seen: set[Any] = set()      # by sync point key: it names one repository, and an org's rows are read together
        for filters in reads:
            for row in await self._graph.get_nodes_by_filters(
                collection=CollectionNames.SYNC_POINTS.value,
                filters=filters,
                return_fields=["orgId", "connectorId", "syncPointKey", *_STATE_FIELDS],
                raise_on_error=True,
            ) or []:
                if row.get("syncPointKey") not in seen:
                    seen.add(row.get("syncPointKey"))
                    rows.append(row)
        out: list[PendingBuild] = []
        for row in rows or []:
            record_group_id = record_group_id_from_key(row.get("syncPointKey"))
            org_id, connector_id = row.get("orgId"), row.get("connectorId")
            if not record_group_id or not _non_empty(org_id) or not _non_empty(connector_id):
                continue
            out.append(PendingBuild(str(org_id), str(connector_id), record_group_id,
                                    _state_from_row(row)))
        return out

    # -- requests ---------------------------------------------------------

    async def mark_requested(self, org_id: str, connector_id: str, record_group_id: str,
                             now_ms: int) -> None:
        """Mark a build as owed. Written on every request, before any publish."""
        await self._upsert(org_id, connector_id, record_group_id, {
            "edgeBuildPending": True,
            "edgeBuildRequestedAt": now_ms,
            "edgeBuildRequestId": new_request_id(),
        })

    async def request_full(self, org_id: str, connector_id: str, record_group_id: str) -> None:
        """Owe a full rebuild: a change an incremental build cannot see."""
        await self._upsert(org_id, connector_id, record_group_id,
                           {"edgeBuildFullRequestId": new_request_id()})

    async def forget(self, record_group_id: str) -> None:
        """Remove the state of a repo whose connector is gone. Nothing else would: the connector's delete is over, and the
        scheduled full rebuild asks for every state there is."""
        await self._graph.remove_sync_point(sync_point_key_for(record_group_id), CollectionNames.SYNC_POINTS.value)

    # -- one build's lifecycle ---------------------------------------------

    async def begin(self, org_id: str, connector_id: str, record_group_id: str,
                    lease_token: str) -> BuildState:
        """Claim the state for this build's lease and return what it starts from."""
        from app.modules.code_graph.edge_build_trigger import LeaseLostError
        before = await self.read_or_empty(org_id, record_group_id)
        generation = before.generation
        if generation <= 0:
            # No state, or none that counts: the state can be gone (a full sync used to delete it) while the
            # repo's edges stay. The counter starts above what those edges already say, or every edge the earlier builds
            # wrote would outrank the next builds.
            generation = await self._highest_edge_generation(org_id, record_group_id)
        claim = {
            "edgeBuildStatus": BuildOutcome.BUILDING.value,
            "edgeBuildLeaseToken": lease_token,
            "edgeBuildGeneration": generation + 1,
            **_KEPT,
        }
        key = sync_point_key_for(record_group_id)
        if before.generation <= 0 and before.lease_token is None and not await self._graph.get_sync_point(
                key, CollectionNames.SYNC_POINTS.value, raise_on_error=True):
            # No state exists: it is created, not overwritten, so of two owners that both read it empty exactly one wins.
            created = await self._graph.create_sync_point_if_absent(
                sync_point_key=key,
                sync_point_data={"orgId": org_id, "connectorId": connector_id, "syncDataPointType": SYNC_POINT_TYPE, **claim},
                collection=CollectionNames.SYNC_POINTS.value)
            if created:
                return await self._own_claim(record_group_id, org_id, lease_token, generation + 1)
            # Something wrote the point first. A request's mark is no owner's: the point then has neither a lease nor a generation, and
            # this build claims it below. Anything else is another build's claim.
            current = await self.read_or_empty(org_id, record_group_id)
            if current.lease_token is not None or current.generation > 0:
                raise LeaseLostError(f"another build created the state of {record_group_id} while this one began")
        # Compare-and-set on the generation and owner read above: an owner that stalled here past its lease would otherwise write its
        # older counter over the one a later build has since advanced (and the next build would then number its edges below ones that
        # exist).
        applied = await self._graph.update_sync_point_if(
            sync_point_key=key,
            expected={"edgeBuildGeneration": before.generation or None, "edgeBuildLeaseToken": before.lease_token},
            sync_point_data=claim, collection=CollectionNames.SYNC_POINTS.value)
        if not applied:
            raise LeaseLostError(f"another build took the state of {record_group_id} over while this one began")
        return await self._own_claim(record_group_id, org_id, lease_token, generation + 1)

    async def _own_claim(self, record_group_id: str, org_id: str, lease_token: str, generation: int) -> BuildState:
        """The state this build just claimed. It is read back for what a build starts from, and it must still be this build's claim: a
        build that took the state over in between has this one's generation, and two builds must never number their edges alike."""
        from app.modules.code_graph.edge_build_trigger import LeaseLostError
        state = await self.read_or_empty(org_id, record_group_id)
        if state.lease_token != lease_token or state.generation != generation:
            raise LeaseLostError(f"another build took the state of {record_group_id} over right after this one claimed it")
        return state

    async def _highest_edge_generation(self, org_id: str, record_group_id: str) -> int:
        """The highest generation any of the repo's code-graph edges carries (one aggregate statement)."""
        from app.modules.code_graph.edge_builder import CODE_GRAPH_SOURCE
        try:
            return int(await self._graph.max_edge_generation(
                edge_collection=CollectionNames.RECORD_LINKS.value,
                filters={"source": CODE_GRAPH_SOURCE, "orgId": org_id, "recordGroupId": record_group_id}) or 0)
        except NotImplementedError:      # a store without the statement: nothing to start above
            return 0

    async def persist_selection(self, org_id: str, connector_id: str, record_group_id: str,
                                records: Iterable[str], *, lease_token: str | None = None) -> None:
        """Keep the selection durably before the build writes anything. With ``lease_token`` the write happens only while that lease still
        owns the state (compared in the same statement): a build that paused after choosing its records must not replace the selection
        of the build that has taken over."""
        data = {"edgeBuildSelection": sorted(set(records))}
        if lease_token is None:
            await self._upsert(org_id, connector_id, record_group_id, data)
            return
        applied = await self._graph.update_sync_point_if(
            sync_point_key=sync_point_key_for(record_group_id), expected={"edgeBuildLeaseToken": lease_token},
            sync_point_data=data, collection=CollectionNames.SYNC_POINTS.value)
        if not applied:
            from app.modules.code_graph.edge_build_trigger import LeaseLostError
            raise LeaseLostError(f"the build of {record_group_id} lost the state before it could keep its selection")

    async def forget_unfinished(self, record_group_id: str, *, lease_token: str) -> None:
        """No record is unfinished: drop the stuck clock and the stuck count, while this lease still owns the state."""
        applied = await self._graph.update_sync_point_if(
            sync_point_key=sync_point_key_for(record_group_id), expected={"edgeBuildLeaseToken": lease_token},
            sync_point_data={"edgeBuildUnfinished": None, "edgeBuildUnfinishedSince": None, "edgeBuildStuckFiles": None},
            collection=CollectionNames.SYNC_POINTS.value)
        if not applied:
            from app.modules.code_graph.edge_build_trigger import LeaseLostError
            raise LeaseLostError(f"the build of {record_group_id} lost the state before it could clear its stuck clock")

    async def settle_waiting(self, org_id: str, record_group_id: str, *, lease_token: str, now_ms: int,
                             outcome: BuildOutcome, reason: str, retry_after_ms: int = 60_000, waited: int = 0) -> bool:
        """No memory or scratch disk for a build now: it stays owed and is tried again, never counted as a failure.

        ``waited`` is how many times in a row it has waited: the gap doubles each time (a minute, then 2, 4, 8, 10 at most), so a host
        that stays full is not asked every minute, and a build that gets in resets it (``settle_built`` zeroes the count)."""
        gap_ms = min(_WAITING_RETRY_MAX_MS, retry_after_ms * 2 ** min(max(waited, 0), 10))
        return await self._settle(org_id, record_group_id, lease_token, lambda _: {
            "edgeBuildStatus": outcome.value,
            "edgeBuildPending": True,
            "edgeBuildWaitedAttempts": max(waited, 0) + 1,
            "edgeBuildNextAttemptAt": now_ms + gap_ms,
            "edgeBuildLastError": reason[:500],
        })

    async def settle_built(self, org_id: str, record_group_id: str, *, lease_token: str,
                           start: BuildState, started_at_ms: int, advance_watermark: bool,
                           full: bool, result: EdgeBuildResult | None = None,
                           skipped: Iterable[str] | None = None, graph_commit: str | None = None,
                           failed: int = 0, stuck: int = 0, gap_sample: Iterable[dict[str, str]] = ()) -> bool:
        """A build ran to the end (or found nothing to do).

        ``skipped`` files could not be processed: the repo is reported partial, stays owed, and they join the next
        selection. ``None`` means this settle built nothing and knows nothing new about them, so the persisted list is
        kept as it is; an empty list says every one was built. ``graph_commit`` is stamped only when no file is owed;
        otherwise the commit of the last complete build stays. ``failed`` FAILED code files and ``stuck`` records the build went
        around also make it partial, but not owed: a reindex or a delete of one asks for its own build, which counts again.
        """
        owed_files = tuple(sorted(set(start.skipped if skipped is None else skipped)))
        sample = [json.dumps(g, ensure_ascii=False) for g in list(gap_sample)[:GAP_SAMPLE_MAX]]

        owed_attempts = (start.owed_attempts + 1) if owed_files else 0
        gap_ms = min(_OWED_FILES_RETRY_MAX_MS, _OWED_FILES_RETRY_MS * 2 ** min(max(owed_attempts - 1, 0), 10))

        def data(now: BuildState) -> dict[str, Any]:
            out: dict[str, Any] = {
                "edgeBuildStatus": (BuildOutcome.PARTIAL if owed_files or failed or stuck else BuildOutcome.READY).value,
                "edgeBuildFailedFiles": failed or None,
                "edgeBuildStuckFiles": stuck or None,
                "edgeBuildGapSample": sample or None,
                "edgeBuildUnfinished": None,
                "edgeBuildUnfinishedSince": None,
                "edgeBuildOwedAttempts": owed_attempts,
                "edgeBuildWaitedAttempts": 0,
                "edgeBuildSelection": None,       # the build completed: its persisted selection is spent
                # Owed until built: a request that finds nothing new would otherwise never retry them.
                "edgeBuildPending": still_owed(now, started_at_ms, start.request_id) or bool(owed_files),
                "edgeBuildAttempts": 0,
                # Left-out files are retried by the reconciler later, not on the very next sweep.
                "edgeBuildNextAttemptAt": int(time.time() * 1000) + gap_ms if owed_files else None,
                # Surfaced: which state the repo is in and when it is tried next (never a file name or a path).
                "edgeBuildLastError": "; ".join(filter(None, (
                    (f"{len(owed_files)} file(s) have no readable facts; attempt {owed_attempts}, "
                     f"next in {gap_ms // 60_000} min") if owed_files else None,
                    f"{failed} file(s) failed indexing" if failed else None,
                    f"{stuck} file(s) stuck in indexing for over {STUCK_AFTER_HOURS} h" if stuck else None))) or None,
            }
            if skipped is not None:
                out["edgeBuildSkipped"] = list(owed_files) or None
            # A build around stuck records does not cover the commit; FAILED files are reported, not waited for.
            if graph_commit is not None and not owed_files and not stuck:
                out["graphCommit"] = graph_commit
            # Also when the watermark stays: a check that found nothing new still saw every change made before it began.
            out["lastEdgeCheckAt"] = started_at_ms
            if advance_watermark:
                out["lastEdgeBuildAt"] = started_at_ms
                if full:
                    out["lastFullEdgeBuildAt"] = started_at_ms
                    out["edgeBuildVersion"] = EDGE_RULES_VERSION
                    if not full_build_still_owed(now, start.full_request_id):
                        out["edgeBuildFullRequestId"] = None
            if result is not None:
                out["edgeBuildLastDurationMs"] = int(result.duration_s * 1000)
                if full:
                    out["edgeBuildFullDurationMs"] = int(result.duration_s * 1000)
                elif result.files_reresolved:
                    out["edgeBuildIncDurationMs"] = int(result.duration_s * 1000)
                    out["edgeBuildIncRecords"] = result.files_reresolved
                out["edgeBuildLastEdgesWritten"] = result.edges_written
                out["edgeBuildLastEdgesRemoved"] = result.edges_removed
                out["edgeBuildLastFilesReresolved"] = result.files_reresolved
                if result.go_modules is not None:    # a JSON string: Neo4j holds no map, ArangoDB would merge one with the old vote
                    out["edgeBuildGoModules"] = json.dumps(result.go_modules, sort_keys=True)
            return out
        try:
            return await self._settle(org_id, record_group_id, lease_token, data)
        except Exception as exc:
            if not sample:
                raise
            # The sample only names files for the agent note: a build that ran is not failed for it, so it settles without one.
            if self._log:
                log_failure(self._log, "code_edge_build.gap_sample_not_saved", exc, level=logging.WARNING,
                            include_error_text=False, record_group_id=record_group_id)
            sample = []
            return await self._settle(org_id, record_group_id, lease_token, data)

    async def settle_deferred(self, org_id: str, record_group_id: str, *, lease_token: str,
                              now_ms: int, unfinished: int | None = None, since: int | None = None,
                              error: str | None = None) -> bool:
        """Files are still indexing; the last one to finish asks again. ``unfinished`` and ``since`` keep the stuck clock;
        ``error`` says why a wait past it goes on (never a file name or a path)."""
        return await self._settle(org_id, record_group_id, lease_token, lambda _: {
            "edgeBuildStatus": BuildOutcome.WAITING_ON_INDEXING.value,
            "edgeBuildNextAttemptAt": now_ms + _DEFER_MS,
            "edgeBuildUnfinished": unfinished,
            "edgeBuildUnfinishedSince": since,
            "edgeBuildLastError": error,
        })

    async def settle_failed(self, org_id: str, record_group_id: str, *, lease_token: str,
                            now_ms: int, error: BaseException) -> bool:
        """Count the failure and schedule the retry, or give up (O-5). The build stays owed."""
        # Lazy: edge_builder is a heavy module.
        from app.modules.code_graph.edge_builder import EdgeBuildAbortedError

        # Our own abort message holds counts only; any other error's text can quote what a store was sent (file paths).
        reason = str(error)[:500] if isinstance(error, EdgeBuildAbortedError) else failure_reason(error)

        def data(now: BuildState) -> dict[str, Any]:
            failures = now.attempts + 1
            retry_at = self._retry.next_attempt_at(failures, now_ms)
            return {
                "edgeBuildStatus": (BuildOutcome.RETRYING if retry_at is not None
                                    else BuildOutcome.FAILED).value,
                "edgeBuildPending": True,
                "edgeBuildAttempts": failures,
                "edgeBuildNextAttemptAt": retry_at,
                "edgeBuildLastError": reason,
            }
        return await self._settle(org_id, record_group_id, lease_token, data)

    # -- internals ---------------------------------------------------------

    async def _upsert(self, org_id: str, connector_id: str, record_group_id: str,
                      data: dict[str, Any]) -> None:
        await self._graph.upsert_sync_point(
            sync_point_key=sync_point_key_for(record_group_id),
            sync_point_data={"orgId": org_id, "connectorId": connector_id,
                             "syncDataPointType": SYNC_POINT_TYPE, **_KEPT, **data},
            collection=CollectionNames.SYNC_POINTS.value,
        )

    async def _settle(self, org_id: str, record_group_id: str, lease_token: str,
                      data_for: Callable[[BuildState], dict[str, Any]]) -> bool:
        """Write ``data_for(current state)`` only if this lease still owns the state
        and no request landed since it was read; re-read and retry if one did.

        Returns False when another build's lease has taken the state over.
        """
        for _ in range(_SETTLE_ATTEMPTS):
            now = await self.read_or_empty(org_id, record_group_id)
            if now.lease_token != lease_token:
                if self._log:
                    self._log.warning(
                        "Code edge build for record_group=%s lost its state to another "
                        "build; not settling", record_group_id,
                    )
                return False
            applied = await self._graph.update_sync_point_if(
                sync_point_key=sync_point_key_for(record_group_id),
                expected={
                    "edgeBuildLeaseToken": lease_token,
                    "edgeBuildRequestId": now.request_id,
                    "edgeBuildFullRequestId": now.full_request_id,
                },
                sync_point_data={**data_for(now), "edgeBuildLeaseToken": None},
                collection=CollectionNames.SYNC_POINTS.value,
            )
            if applied:
                return True
        raise RuntimeError(
            f"Could not settle the code edge build for {record_group_id}: its state "
            f"kept changing for {_SETTLE_ATTEMPTS} attempts"
        )
