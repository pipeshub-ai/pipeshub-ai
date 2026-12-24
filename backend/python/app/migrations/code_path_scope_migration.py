"""One-time backfill of a code file's scope (``connectorId``, ``recordGroupId``) and a record group's ``repoKey`` (F-CODEPATH).

A path is looked up within its connector and repo by those fields; until an org is marked, the lookup reads every code file at the path, as
before. Batches are idempotent and resume where a stopped run left off. An org is marked only when none of its rows is left, so a run cut
short leaves lookups on the old path.

Cost: the first start after the upgrade walks the code files once, by key; when nothing is pending anywhere it writes a store-wide "settled"
marker, and every later start (and any org created later) is marked from that marker without reading a code file. Rows the backfill cannot
fill put their org on a skipped list (one WARNING per start with the count). A skipped org is tried again only after a wait that doubles with each failed
try (an hour, up to a day), at any start; a pass that settles marks the skipped orgs in the same step, and a write of the current build that stamps a key in
the org clears its skipped record (its rows are being repaired).

Rolling upgrade: the settled marker assumes writers give a row its scope as they write it. A build that predates the scope and still writes
after the marker is set leaves code files without ``connectorId``: the path lookup also reads those (by org and path) and keeps them when their
record is in the connector and repo, so they are found. Record groups such a build writes have no ``repoKey`` until a record is written into them
by the current build (which stamps it) or the store is walked again. A walk starts only when an org is unmarked and the settled marker is absent, so
to force one remove the settled marker **and** at least one org's readiness marker (and that org's skipped marker, if it has one); name the repo by its
group id meanwhile. Prefer to finish the upgrade of every replica before the first start of the new build.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import for_org, system
from app.core.org_jobs import for_each_org
from app.services.graph_db.interface.graph_db_provider import ScopeCursor
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from logging import Logger

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

MARKER = "code-path-scope-v1"
# A batch resumes after the last key the walk examined (ScopeCursor), so the walk reads each code file once.
_BATCH = 5000
_IDLE_PASSES = 3
# A pass is a walk of the code files from the start. An older build that keeps writing unscoped rows gives every pass new rows to fill, so the passes of
# one run are bounded whatever they update.
_MAX_PASSES = 10
# A skipped org is tried again after a wait that doubles with each failed try (its own fill and check cost its own code files), up to a day.
_RETRY_AFTER_MS = 3_600_000
_RETRY_CAP_MS = 24 * 3_600_000


def _now_ms() -> int:
    return get_epoch_timestamp_in_ms()


class _Stalled(RuntimeError):
    """A pass walked to the end and still found rows pending, again and again: the rows are ones the backfill cannot fill."""


def marker_key(org_id: str) -> str:
    # A sync point key is unique across the store on Neo4j and ArangoDB.
    return f"{MARKER}/{org_id}"


def settled_key() -> str:
    return f"{MARKER}/settled"


def skipped_key(org_id: str) -> str:
    return f"{MARKER}/skipped/{org_id}"


async def scope_ready(graph_provider: IGraphDBProvider, org_id: str) -> bool:
    """Whether this org's code files and record groups carry their scope (the backfill's marker)."""
    point = await graph_provider.get_sync_point(marker_key(org_id), CollectionNames.SYNC_POINTS.value, raise_on_error=True)
    return bool(point and point.get("done") is True)


async def _point_exists(graph_provider: IGraphDBProvider, key: str) -> bool:
    return bool(await graph_provider.get_sync_point(key, CollectionNames.SYNC_POINTS.value, raise_on_error=True))


async def fill_org(graph_provider: IGraphDBProvider, org_id: str) -> tuple[bool, int]:
    """Fill one org's rows by key pages like the store-wide walk, so the cost stays linear in the org's code files. Returns whether none is
    left and how many rows were updated; False when rows remain that the fill cannot reach."""
    total = idle = passes = 0
    cursor = ScopeCursor()
    while True:
        updated = await graph_provider.backfill_code_path_scope(_BATCH, org_id=org_id, cursor=cursor)
        total += updated
        if updated:
            idle = 0
        if updated or not cursor.exhausted:
            continue
        if not await graph_provider.code_path_scope_pending(org_id=org_id):
            return True, total
        idle += 1
        passes += 1
        cursor = ScopeCursor()
        if idle >= _IDLE_PASSES or passes >= _MAX_PASSES:
            return False, total


async def run_code_path_scope_backfill(graph_provider: IGraphDBProvider, logger: Logger) -> int:
    """Backfill every organisation and mark each once none of its rows is left. Returns how many rows were updated.

    The cost follows the work, not the number of organisations or code files:
    - orgs already marked are skipped on a marker read, and an org recorded as skipped (rows the backfill cannot fill) is not tried again;
    - once a pass has found nothing pending anywhere, a store-wide "settled" marker is written (every writer gives a row its scope as it writes
      it, so no row lacks it afterwards): a later start marks a new org on that and reads no code file;
    - otherwise the code files are walked once by key pages across all orgs, and the orgs marked when nothing is pending;
    - while an org is skipped the store cannot settle, so a start that finds an unmarked org does not walk the store again: that org and the skipped ones are
      each filled and marked on their own (a skipped org whose rows were repaired is marked). When the store has settled, a skipped org is marked again (a failed write of its marker is retried at the next start).
    An org the global pass cannot finish is checked on its own and, if rows remain, recorded as skipped (one WARNING) so the next start does not
    walk again after a wait; the others are still marked. Only real organisations are walked: an external organisation (a named entity or account of an org,
    ``parentOrgId``) holds no code files."""
    total = 0
    orgs: list[str] = []
    unmarked: list[str] = []
    skipped: list[str] = []
    due: list[str] = []          # the skipped orgs whose wait is over
    attempts: dict[str, int] = {}

    async def scan(org_id: str) -> None:
        orgs.append(org_id)
        if await scope_ready(graph_provider, org_id):
            return
        point = await graph_provider.get_sync_point(skipped_key(org_id), CollectionNames.SYNC_POINTS.value, raise_on_error=True)
        if not point:
            unmarked.append(org_id)
            return
        skipped.append(org_id)
        attempts[org_id] = int(point.get("attempts") or 0)
        if int(point.get("retryAt") or 0) <= _now_ms():
            due.append(org_id)
    # A failed org list raises: the run is then not taken as done.
    await for_each_org(graph_provider, "code_path_scope_scan", scan, logger, raise_on_error=True)
    if skipped:
        logger.warning("Code path scope backfill: %d org(s) skipped (rows the backfill cannot fill); remove an org's %s/skipped/<org> sync point to try it again",
                       len(skipped), MARKER)
    if not unmarked and not skipped:
        return 0
    # The store-wide marker lives with the first org (a sync point is kept per org on PostgreSQL); another first org just walks once more.
    anchor = min(orgs)

    async def settled_marker(write: bool = False) -> bool:  # noqa: FBT001, FBT002
        with for_org(anchor, job="code_path_scope_settled"):
            if write:
                await graph_provider.upsert_sync_point(settled_key(), {"orgId": anchor, "done": True}, CollectionNames.SYNC_POINTS.value)
                return True
            return await _point_exists(graph_provider, settled_key())
    settled = await settled_marker()
    if not unmarked:
        if not settled and not due:
            return 0          # a skipped org alone does not start a walk; one whose wait is over is tried on its own
        if settled:
            unmarked += skipped          # the store has settled: a skipped org whose marker write failed is marked again
            skipped = []
            due = []
    # While an org is skipped the store cannot settle, so a new org gets its own fill, not another store-wide walk.
    per_org = bool(skipped) and not settled
    if per_org:
        unmarked += due          # each is filled on its own, so a skipped org whose rows were repaired is marked, and one still stuck waits longer

    stalled = False
    if not settled and not per_org:
        idle = passes = 0
        try:
            with system("code_path_scope_backfill"):
                cursor = ScopeCursor()
                while True:
                    updated = await graph_provider.backfill_code_path_scope(_BATCH, cursor=cursor)
                    total += updated
                    if updated:
                        idle = 0
                    if updated or not cursor.exhausted:
                        continue          # a page that updated nothing is not progress: it does not reset the stall count
                    # Walked to the end with nothing updated. A writer may have filled what a batch picked, or a row was written behind the
                    # cursor: done only when none is left, else walk again from the start, a few times at most.
                    if not await graph_provider.code_path_scope_pending():
                        settled = True
                        break
                    idle += 1
                    passes += 1
                    cursor = ScopeCursor()
                    if idle >= _IDLE_PASSES or passes >= _MAX_PASSES:
                        raise _Stalled("code path scope backfill made no progress")
        except Exception as exc:
            stalled = isinstance(exc, _Stalled)          # a crash or an outage is not a stall: the org is tried again at the next start
            # The class only: an exception's text can carry user data. Each org is then judged on its own below.
            logger.warning("code_path_scope_backfill global pass stopped error=%s", type(exc).__name__)
        if settled:
            await settled_marker(write=True)
            unmarked += skipped          # nothing is pending anywhere now, so a skipped org's rows have been repaired or removed: mark it in the same step

    async def fill_one(org_id: str) -> bool:
        """Fill one org on its own (the store-wide walk is off while an org is skipped)."""
        nonlocal total
        done, updated = await fill_org(graph_provider, org_id)
        total += updated
        return done

    # Nothing pending anywhere: every unmarked org is done, with no further read of the code files. Otherwise each is asked for itself.
    async def mark(org_id: str) -> None:
        if org_id not in unmarked_set:
            return
        if not settled:
            rows_remain = not await fill_one(org_id) if per_org else await graph_provider.code_path_scope_pending(org_id=org_id)
            if rows_remain:
                if per_org or stalled:          # rows that no pass can fill: tried again after a wait that doubles each time
                    tries = attempts.get(org_id, 0) + 1
                    await graph_provider.upsert_sync_point(
                        skipped_key(org_id),
                        {"orgId": org_id, "done": False, "reason": "rows remain that the backfill cannot fill", "attempts": tries,
                         "retryAt": _now_ms() + min(_RETRY_AFTER_MS * 2 ** (tries - 1), _RETRY_CAP_MS)}, CollectionNames.SYNC_POINTS.value)
                raise RuntimeError("code path scope rows remain; the org stays unmarked and is tried again after a wait")
        await graph_provider.upsert_sync_point(marker_key(org_id), {"orgId": org_id, "done": True}, CollectionNames.SYNC_POINTS.value)
        if org_id in skipped_before:          # marked: its skipped record (attempts and wait) is not needed any more
            await graph_provider.remove_sync_point(skipped_key(org_id), CollectionNames.SYNC_POINTS.value)
    unmarked_set = set(unmarked)
    skipped_before = set(attempts)
    failed = await for_each_org(graph_provider, "code_path_scope_mark", mark, logger, raise_on_error=True)
    logger.info("Code path scope backfill: %d row(s) updated, %d org(s) left unmarked", total, len(failed))
    return total
