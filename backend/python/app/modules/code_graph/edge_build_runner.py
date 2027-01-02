from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from app import platform_events
from app.config.constants.arangodb import CollectionNames
from app.modules.code_graph import deleted_files, edge_build_trigger
from app.modules.code_graph.bounded_build import (
    ScratchDiskUnavailable,
    build_repo_edges,
)
from app.modules.code_graph.build_budget import WaitingOnMemory
from app.modules.code_graph.build_state import (
    GAP_SAMPLE_MAX,
    STUCK_AFTER_HOURS,
    STUCK_AFTER_MS,
    BuildOutcome,
    BuildStateStore,
    needs_full_build,
    still_owed,
)
from app.modules.code_graph.synced_commit import LAST_SYNCED_COMMIT
from app.services.graph_db.common.app_visibility import is_app_deleting
from app.utils.env_config import env_int

if TYPE_CHECKING:
    from logging import Logger

    from redis.asyncio import Redis

    from app.modules.code_graph.facts_source import CodeFactsSource
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

BuildLease = tuple[str, str]

# How many builds this process runs at once, and per org. A build is CPU-bound
# for seconds to minutes; nothing bounded them, so an onboarding burst ran one
# per repo in parallel on the connectors service.
_MAX_CONCURRENT_BUILDS = max(1, env_int("CODE_EDGE_BUILD_MAX_CONCURRENT", 2))
_MAX_BUILDS_PER_ORG = max(1, env_int("CODE_EDGE_BUILD_MAX_PER_ORG", 1))
# Requests that arrive during a build are served by the same lease, up to this
# many extra builds, so a busy repo's events can be acked instead of redelivered
# (SC-7); anything still owed after that waits for the reconciler.
_MAX_FOLLOW_UP_BUILDS = 3
_process_slots: dict[str, asyncio.Semaphore] = {}
_org_slots: dict[str, asyncio.Semaphore] = {}
_org_users: dict[str, int] = {}


@asynccontextmanager
async def _build_slot(org_id: str):  # noqa: ANN202 -- an async context manager
    """Wait for this org's turn, then for a process-wide one.

    Per org first, so one org's queue of repos never holds a global slot while
    it waits on itself.
    """
    process = _process_slots.setdefault("all", asyncio.Semaphore(_MAX_CONCURRENT_BUILDS))
    org = _org_slots.setdefault(org_id, asyncio.Semaphore(_MAX_BUILDS_PER_ORG))
    _org_users[org_id] = _org_users.get(org_id, 0) + 1
    try:
        async with org, process:
            yield
    finally:
        # Every org that ever built would otherwise keep a semaphore for good.
        _org_users[org_id] -= 1
        if not _org_users[org_id]:
            del _org_users[org_id]
            _org_slots.pop(org_id, None)


class CodeEdgeBuildRunner:
    def __init__(
        self,
        graph_provider: IGraphDBProvider,
        redis: Redis,
        log: Logger,
        facts_source: CodeFactsSource | None = None,
        state: BuildStateStore | None = None,
    ) -> None:
        self._graph_provider = graph_provider
        self._redis = redis
        self._log = log
        self._facts_source = facts_source
        self._state = state or BuildStateStore(graph_provider, log)

    async def acquire(
        self,
        *,
        org_id: str,
        record_group_id: str,
    ) -> BuildLease | None:
        return await edge_build_trigger.acquire_build_lock(
            self._redis,
            org_id,
            record_group_id,
        )

    async def release(self, lease: BuildLease) -> None:
        await edge_build_trigger.release_build_lock(
            self._redis,
            lease[0],
            lease[1],
        )

    async def run(
        self,
        *,
        org_id: str,
        connector_id: str,
        record_group_id: str,
        lease: BuildLease | None = None,
    ) -> bool:
        """Build until nothing is owed or the follow-up cap is reached.

        True when the cap was reached with a request still owed, so the caller can
        start the next run at once instead of leaving it to the reconciler's sweep.
        """
        owned_lease = lease or await self.acquire(
            org_id=org_id,
            record_group_id=record_group_id,
        )
        if owned_lease is None:
            raise RuntimeError(
                f"Code edge build is already running for {org_id}/{record_group_id}"
            )

        renewal = asyncio.create_task(
            edge_build_trigger.renew_build_lock_until_cancelled(
                self._redis,
                owned_lease[0],
                owned_lease[1],
                self._log,
            )
        )
        try:
            async with _build_slot(org_id):
                if not await self._connector_stays(connector_id, record_group_id):
                    return False
                for _ in range(1 + _MAX_FOLLOW_UP_BUILDS):
                    built, started_at_ms, started_request_id = await self._build(
                        org_id=org_id, connector_id=connector_id, record_group_id=record_group_id, lease=owned_lease)
                    # A request that landed during the build. Files a build left out keep the repo owed too, but
                    # building them again at once would only repeat what just happened: the reconciler retries those.
                    if not built or not still_owed(await self._state.read_or_empty(org_id, record_group_id),
                                                   started_at_ms, started_request_id):
                        return False
                return True
        except edge_build_trigger.LeaseLostError:
            platform_events.emit("code_graph.build.settled", outcome="lease_lost")
            # The state now belongs to whichever build took the lock; it settles it.
            self._log.error(
                "Code edge build for org=%s record_group=%s stopped: it lost its lock",
                org_id, record_group_id,
            )
            raise
        except Exception as exc:
            platform_events.emit("code_graph.build.settled", outcome="error")
            self._log.exception(
                "Automatic code edge build failed for org=%s record_group=%s",
                org_id,
                record_group_id,
            )
            try:
                await self._state.settle_failed(
                    org_id, record_group_id, lease_token=owned_lease[1],
                    now_ms=_now_ms(), error=exc,
                )
            except Exception:
                self._log.exception("Failed to record the failed code edge build for "
                                    "record_group=%s", record_group_id)
            raise
        finally:
            renewal.cancel()
            await asyncio.gather(renewal, return_exceptions=True)
            try:
                await self.release(owned_lease)
            except Exception:
                self._log.exception(
                    "Failed to release code edge build lock for org=%s "
                    "record_group=%s",
                    org_id,
                    record_group_id,
                )

    async def _connector_stays(self, connector_id: str, record_group_id: str) -> bool:
        """False when the repo's connector or its record group is gone (a repository taken out of the connector, one
        in the trash), whose leftover state is then removed, or the connector is being deleted: a build would write a
        state the delete no longer takes. One that is put back is still owed its build."""
        app = await self._graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)
        if app is None:
            await self._state.forget(record_group_id)
            self._log.info("Code edge build dropped: its connector is gone | connector=%s record_group=%s", connector_id, record_group_id)
            return False
        if is_app_deleting(app):
            return False
        group = await self._graph_provider.get_document(record_group_id, CollectionNames.RECORD_GROUPS.value, raise_on_error=True)
        if group is None or group.get("isDeletedAtSource"):
            await self._state.forget(record_group_id)
            self._log.info("Code edge build dropped: its repository is gone | connector=%s record_group=%s", connector_id, record_group_id)
            return False
        return True

    async def _build(self, *, org_id: str, connector_id: str, record_group_id: str,
                     lease: BuildLease) -> tuple[bool, int, str | None]:
        """One build: whether it settled (so a request it missed can follow), when it started and under which request."""
        token = lease[1]
        start = await self._state.begin(org_id, connector_id, record_group_id, token)
        # Read before the drain check: a sync writes its records before it stamps the commit, so every file of the
        # commit read here is indexed once the check passes.
        group = await self._graph_provider.get_document(
            record_group_id, CollectionNames.RECORD_GROUPS.value, raise_on_error=True) or {}
        graph_commit = group.get(LAST_SYNCED_COMMIT) or None
        unfinished = await edge_build_trigger.count_unfinished_records(self._graph_provider, org_id, record_group_id)
        if unfinished:
            now = _now_ms()
            # Measured on this service's own clock across its deferred checks. ``floor`` is the lowest count since ``since``: only
            # a drop below it is progress, so files a busy repo's syncs add and finish do not restart the clock of a stuck one.
            floor, since = start.unfinished, start.unfinished_since
            if floor is None or since is None or unfinished < floor:
                floor, since = unfinished, now
            # Files an earlier build went around wait no longer, but still count against the cap: the repo may have shrunk since.
            held = (bool(start.stuck_files) and unfinished <= start.stuck_files) or now - since >= STUCK_AFTER_MS
            # Built around only while they are a small share: an indexing outage must not build every repo from a few files.
            too_many = held and unfinished > max(
                20, await edge_build_trigger.count_records(self._graph_provider, org_id, record_group_id) // 10)
            if not held or too_many:
                self._log.info(
                    "Code edge build for org=%s record_group=%s deferred: files are still "
                    "indexing; the last of them asks again", org_id, record_group_id,
                )
                await self._state.settle_deferred(
                    org_id, record_group_id, lease_token=token, now_ms=now, unfinished=floor, since=since,
                    error=(f"{unfinished} file(s) stuck in indexing for over {STUCK_AFTER_HOURS} h; "
                           "too many to build without") if too_many else None)
                platform_events.emit("code_graph.build.settled", outcome="waiting_on_indexing")
                return False, now, start.request_id
            self._log.warning("code_edge_build.built_around_stuck_records",
                              extra={"org_id": org_id, "record_group_id": record_group_id, "stuck_records": unfinished})
        elif start.unfinished is not None or start.unfinished_since is not None or start.stuck_files:
            # Kept before the build, which can wait or fail and then settles without them: a file queued later starts its own clock.
            await self._state.forget_unfinished(record_group_id, lease_token=token)
        failed, gap_sample = await edge_build_trigger.record_gaps(
            self._graph_provider, org_id, connector_id, record_group_id, stuck=unfinished, limit=GAP_SAMPLE_MAX)
        gaps = {"failed": failed, "stuck": unfinished, "gap_sample": gap_sample}
        outcome = "partial" if failed or unfinished else "ready"

        # Read before the watermark query: a record updated in between is
        # invisible now and would otherwise also fall below the next run.
        started_at_ms = _now_ms()

        # Read before the build: a file deleted while it runs is served by the next.
        deleted = await deleted_files.pending(self._graph_provider, org_id, record_group_id)
        touched_record_ids = None
        if not needs_full_build(start):
            touched_record_ids = await edge_build_trigger.records_updated_since(
                self._graph_provider,
                org_id,
                record_group_id,
                start.last_build,
            )
            # Files an earlier build left out are still owed: a request that finds nothing new is the retry for them.
            if not touched_record_ids and not deleted.keys and not start.skipped:
                await self._state.settle_built(
                    org_id, record_group_id, lease_token=token, start=start,
                    started_at_ms=started_at_ms, advance_watermark=False, full=False, graph_commit=graph_commit, **gaps,
                )
                platform_events.emit("code_graph.build.settled", outcome=outcome)
                return True, started_at_ms, start.request_id

        self._log.info(
            "Automatic code edge build starting for org=%s record_group=%s "
            "mode=%s touched_records=%s deleted_files=%s",
            org_id,
            record_group_id,
            "incremental" if touched_record_ids is not None else "full",
            (
                len(touched_record_ids)
                if touched_record_ids is not None
                else "all"
            ),
            len(deleted.keys),
        )
        try:
            result = await build_repo_edges(
                graph_provider=self._graph_provider,
                org_id=org_id,
                record_group_id=record_group_id,
                touched_record_ids=touched_record_ids,
                deleted_names=deleted.names,
                facts_source=self._facts_source,
                state=start,
                log=self._log,
                fence=lambda: edge_build_trigger.assert_lease_held(self._redis, *lease),
                persist_selection=lambda records: self._state.persist_selection(
                    org_id, connector_id, record_group_id, records, lease_token=token),
            )
        except (WaitingOnMemory, ScratchDiskUnavailable) as exc:
            # Not a failure and not a verdict on the repo's size: the host has no room right now. Tried again later.
            waiting = (BuildOutcome.WAITING_ON_MEMORY if isinstance(exc, WaitingOnMemory)
                       else BuildOutcome.DEFERRED_DISK)
            self._log.warning("code_edge_build.waiting", extra={"org_id": org_id, "record_group_id": record_group_id, "outcome": waiting.value,
                                                              "reason": type(exc).__name__})
            await self._state.settle_waiting(org_id, record_group_id, lease_token=token, now_ms=_now_ms(),
                                             outcome=waiting, reason=str(exc), waited=start.waited_attempts)
            platform_events.emit("code_graph.build.settled", outcome=waiting.value)
            return False, started_at_ms, start.request_id
        if result.facts_missing:
            # Those files kept their old edges; holding the watermark back
            # keeps them in the next build instead of skipping them for good.
            self._log.warning(
                "Code edge build for org=%s record_group=%s skipped %d file(s) "
                "without readable facts; the watermark stays where it was",
                org_id, record_group_id, result.facts_missing,
            )
        settled = await self._state.settle_built(
            org_id, record_group_id, lease_token=token, start=start,
            started_at_ms=started_at_ms, advance_watermark=not result.facts_missing,
            full=touched_record_ids is None or result.full, result=result, skipped=result.skipped_files,
            graph_commit=None if result.facts_missing else graph_commit, **gaps,
        )
        if settled and not result.facts_missing:
            # Kept while the watermark stays: the next build covers the same
            # changes again and needs the names to find the same callers.
            await deleted_files.forget(self._graph_provider, deleted.keys, self._log)
        platform_events.emit(
            "code_graph.build.settled",
            outcome="partial" if result.skipped_files else outcome,
            mode="full" if touched_record_ids is None or result.full else "incremental",
            duration_seconds=result.duration_s,
            edges_by_relation=dict(result.edges_by_type),
            external_references=result.external_refs,
            unresolved_references=result.unresolved,
            ambiguous_references=result.ambiguous_skipped,
            files_without_facts=result.facts_missing,
        )
        self._log.info(
            "Automatic code edge build complete: %s",
            result.as_log_fields(),
        )
        return True, started_at_ms, start.request_id


def _now_ms() -> int:
    return int(time.time() * 1000)


__all__ = ["BuildLease", "CodeEdgeBuildRunner"]
