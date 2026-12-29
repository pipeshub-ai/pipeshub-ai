"""The janitor's measure of what only the stores know, for every organisation: the oldest item of a custom source that waits to be
indexed, the oldest row past its date, delete events not yet sent, sources closed for no stored reason, and on PostgreSQL the
age of the head of the change log.

It reads only and writes nothing. A read that fails leaves the last value standing, so an alert cannot clear on a failure.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import (
    WAITING_RECORD_STATUSES,
    AccessLimit,
    CollectionNames,
)
from app.connectors.core.base.data_store.graph_data_store import RESYNC_FIELDS
from app.connectors.sources.custom_source import watch
from app.core.org_context import for_org
from app.modules.indexing.record_diagnostics import FIRST_QUEUED_AT
from app.services.graph_db.common.push_door import is_custom_source
from app.services.janitor.task import BatchResult
from app.services.janitor.tasks.orgs import org_ids

if TYPE_CHECKING:
    from app.services.janitor.task import JanitorContext

_PAGE = 1_000
_SOURCE_SECONDS = 30.0      # what reading one source may take of a run, which the janitor cuts off as a whole
_SUMS = (watch.UNSENT, watch.CLOSED_WITHOUT_REASON)


def _waiting_since(record: dict) -> int | None:
    """A record never indexed has waited since it was made, one indexed before since its run first went in line: a sweep
    that queues it again must not make it young."""
    if not record.get("lastIndexTimestamp"):
        return record.get("createdAtTimestamp")
    return record.get(FIRST_QUEUED_AT) or record.get("queuedAtTimestamp") or record.get("updatedAtTimestamp")


class _Cut(Exception):
    """A source took its whole share of the run; ``found`` is what was read until then."""

    def __init__(self, found: float) -> None:
        super().__init__(found)
        self.found = found


class CustomSourceWatchTask:
    name = "customSourceWatch"
    interval_seconds = 300.0
    leased = True
    default_enabled = True
    default_dry_run = False
    setting_keys: tuple[str, ...] = ()

    def __init__(self, rows: Any = None) -> None:  # noqa: ANN401
        self._rows = rows
        # org: (the id seen at the head of its log, when it was first seen there)
        self._heads: dict[str, tuple[int, int]] = {}
        self._last: dict[str, float] = {}

    async def run_batch(self, ctx: JanitorContext) -> BatchResult:
        # shortcut: every org and every waiting item in one run; give it a cursor when a run takes longer than its interval
        if self._rows is None:
            from app.services.graph_db.ingest_rows import ingest_rows_for

            self._rows = ingest_rows_for(ctx.graph_provider)
        finished = False
        try:
            result = await self._measure(ctx)
            finished = True
            return result
        finally:
            if not finished:
                ctx.logger.warning("%s: the run did not finish; the last values are served again", self.name)
            # Also when the run fails or is timed out: a value that is not set again ends, and its alert with it.
            for name, value in self._last.items():
                watch.set_gauge(name, value, 3 * self.interval_seconds)

    async def _measure(self, ctx: JanitorContext) -> BatchResult:
        values = {watch.NOT_INDEXED_AGE: 0.0, watch.EXPIRED_AGE: 0.0, watch.UNSENT: 0.0, watch.CHANGE_HEAD_AGE: 0.0,
                  watch.CLOSED_WITHOUT_REASON: 0.0}
        failed: set[str] = set()
        heads: dict[str, tuple[int, int]] = {}
        orgs = await org_ids(ctx.graph_provider)
        try:
            await self._measure_orgs(ctx, orgs, values, failed, heads)
        except BaseException:
            for name, read in values.items():    # what was read so far may raise a value, never lower it
                self._last[name] = max(read, self._last.get(name, 0.0))
            raise
        self._heads = heads
        for name, read in values.items():
            self._last[name] = max(read, self._last.get(name, 0.0)) if name in failed else read
        return BatchResult(processed=len(orgs), failed=len(failed))

    async def _measure_orgs(
        self, ctx: JanitorContext, orgs: list[str], values: dict[str, float], failed: set[str],
        heads: dict[str, tuple[int, int]],
    ) -> None:
        for org in orgs:
            with for_org(org, job=f"janitor.{self.name}"):
                for name, measure in (
                    (watch.NOT_INDEXED_AGE, self._not_indexed_age), (watch.EXPIRED_AGE, self._expired_age),
                    (watch.UNSENT, self._unsent), (watch.CLOSED_WITHOUT_REASON, self._closed_without_reason),
                ):
                    try:
                        found = await measure(ctx, org)
                    except _Cut as cut:
                        failed.add(name)    # a part was read: it may raise the value, never lower it
                        ctx.logger.warning("%s: %s was not read to its end", self.name, name)
                        found = cut.found
                    except Exception as error:
                        failed.add(name)
                        ctx.logger.warning("%s: %s was not read (%s)", self.name, name, type(error).__name__)
                        continue
                    values[name] = values[name] + found if name in _SUMS else max(values[name], found)
                try:
                    head = await ctx.graph_provider.change_log_head(org)
                except Exception as error:
                    failed.add(watch.CHANGE_HEAD_AGE)
                    ctx.logger.warning("%s: the change log was not read (%s)", self.name, type(error).__name__)
                    head = self._heads.get(org, (None,))[0]
                if head is not None:
                    seen, since = self._heads.get(org, (None, ctx.now_ms))
                    heads[org] = (head, since if seen == head else ctx.now_ms)
                    values[watch.CHANGE_HEAD_AGE] = max(
                        values[watch.CHANGE_HEAD_AGE], (ctx.now_ms - heads[org][1]) / 1000)

    async def _not_indexed_age(self, ctx: JanitorContext, org: str) -> float:
        graph = ctx.graph_provider
        apps = await graph.get_nodes_by_filters(CollectionNames.APPS.value, {"orgId": org}, raise_on_error=True)
        oldest_of_all, cut = 0.0, False
        for app in apps or []:
            # A paused source indexes nothing, and one being deleted is on its way out: neither has an operator's answer.
            if not is_custom_source(app.get("type")) or app.get("isActive") is False or app.get("status") == "DELETING":
                continue
            source = str(app.get("_key") or app.get("id"))
            count, oldest = 0, 0.0
            until = time.monotonic() + _SOURCE_SECONDS
            # IN_PROGRESS is left out: indexing's stale recovery puts a stuck one back in line, where it is seen here.
            for status in WAITING_RECORD_STATUSES:
                after = None
                while True:
                    page = await graph.get_waiting_record_page(org, source, status, after, _PAGE, count_foreign=False)
                    for record in page:
                        since = _waiting_since(record)
                        if record.get("isDeleted") or not since:
                            continue
                        count += 1
                        oldest = max(oldest, (ctx.now_ms - since) / 1000)
                    # Not the number of documents: a store may leave rows of another organisation out of a page.
                    if page.rows_read < _PAGE:
                        break
                    after = page.last_key
                    if time.monotonic() > until:
                        cut = True
                        ctx.logger.warning("%s: source %s was cut after %d items", self.name, source, count)
                        break
            if count:
                watch.log_backlog(source, count, oldest)
            oldest_of_all = max(oldest_of_all, oldest)
        if cut:
            raise _Cut(oldest_of_all)
        return oldest_of_all

    async def _closed_without_reason(self, ctx: JanitorContext, org: str) -> float:
        """Sources nobody can read and nothing opens again: what closed them could not store why."""
        apps = await ctx.graph_provider.get_nodes_by_filters(CollectionNames.APPS.value, {"orgId": org}, raise_on_error=True)
        found = [app for app in apps or [] if is_custom_source(app.get("type")) and app.get("status") != "DELETING"
                 and app.get("accessLimit") == AccessLimit.NONE.value and not app.get("resyncReason")
                 # Start-up lifts a pending check only where no resync field is set; any other stays closed.
                 and (not app.get("accessCheckPending") or any(app.get(field) for field in RESYNC_FIELDS))]
        for app in found:
            watch.log_closed_without_reason(str(app.get("_key") or app.get("id")))
        return float(len(found))

    async def _expired_age(self, ctx: JanitorContext, org: str) -> float:
        page = await self._rows.page_expired(org, ctx.now_ms, None, 1)
        return (ctx.now_ms - page.rows[0].expires_at) / 1000 if page.rows else 0.0

    async def _unsent(self, ctx: JanitorContext, org: str) -> float:
        page = await self._rows.page_due(org, "retry", ctx.now_ms, None, _PAGE)
        return float(len(page.rows))


__all__ = ["CustomSourceWatchTask"]
