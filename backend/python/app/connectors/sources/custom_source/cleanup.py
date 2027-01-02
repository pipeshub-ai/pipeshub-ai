"""The janitor's part of custom sources, one org and one kind of thing per batch.

Uploads: a file that no item took within its day goes, and one that is
``removing`` is deleted until its row can be forgotten. ``kept`` files are never
read here. Events: the deletes the message broker did not take, sent again.
Rows: the ledger's rows that have passed their date.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from app import edition_services
from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.sources.custom_source import graph_writes, rules, sweep, watch
from app.connectors.sources.custom_source.content import (
    GRACE_MS,
    Content,
    removal_due,
)
from app.connectors.sources.custom_source.contract import LIMITS
from app.connectors.sources.custom_source.doors import doors_for
from app.connectors.sources.custom_source.model import IngestContext
from app.connectors.sources.custom_source.push_addresses import asker
from app.connectors.sources.custom_source.upload_storage import (
    StorageElsewhere,
    UploadStorage,
)
from app.connectors.sources.custom_source.writer import Writer
from app.core.org_context import for_org
from app.edition_services import get_data_entities_processor_cls
from app.services.cache.invalidation_hooks import notify_connector_permissions_changed
from app.services.graph_db.ingest_rows import RowKey, UploadRow, ingest_rows_for
from app.services.janitor.task import BatchResult
from app.services.janitor.tasks.orgs import advance, org_ids, position
from app.utils import error_class

if TYPE_CHECKING:
    from app.connectors.sources.custom_source.model import LedgerRow
    from app.services.graph_db.ingest_rows import IngestRows
    from app.services.janitor.task import JanitorContext

_UPLOADS_PAGE = 200
_ROWS_PAGE = 1_000
# The events go before the rows: an expired row is forgotten with what it still owes.
_PHASES = ("uploads", "events", "rows", "doors", "sessions")
_EVENTS_PAGE = 100
#: One batch's time for events, and the most one source may take of it.
_EVENTS_SECONDS = 60.0
_SOURCE_SECONDS = 20.0
#: Passes of full syncs taken up again that run beside the batches at once.
_PASSES = 4
#: Orgs and kinds looked at in one batch while there is nothing to do in them.
_STEPS = 125
_DAY_MS = LIMITS["uploadSeconds"] * 1000
#: How long a row whose file could not be deleted waits, so that the rows behind it are reached.
RETRY_MS = 60 * 60 * 1000
_PLACED = (
    CollectionNames.BELONGS_TO.value,
    CollectionNames.INHERIT_PERMISSIONS.value,
    CollectionNames.NODE_RELATIONS.value,
)


class CustomSourceCleanupTask:
    name = "customSourceCleanup"
    interval_seconds = 900.0
    leased = True
    default_enabled = True
    default_dry_run = False
    setting_keys: tuple[str, ...] = ()

    def __init__(
        self, content: Content | None = None, rows: IngestRows | None = None, store: Any = None,  # noqa: ANN401
        writer: Writer | None = None,
    ) -> None:
        self._parts = None if content is None else (content, rows, store)
        self._writer = writer
        self._sweeps: dict[str, asyncio.Task] = {}  # the passes taken up again that are still running, by session

    def _built(self, ctx: JanitorContext) -> tuple[Content, IngestRows, Any]:
        if self._parts is None:
            store = GraphDataStore(ctx.logger, ctx.graph_provider)
            rows = ingest_rows_for(ctx.graph_provider)
            storage = UploadStorage(ctx.raw_config_service, ctx.logger)
            self._parts = (Content(store, rows, storage, ctx.raw_config_service), rows, store)
        return self._parts

    async def _sender(self, ctx: JanitorContext) -> Writer:
        """Built when there is first something to send."""
        if self._writer is None:
            content = self._built(ctx)[0]
            # The container's store, as at start-up, so that the processor gets the kind it is made for.
            store = await ctx.app_container.data_store()
            processor = get_data_entities_processor_cls()(ctx.logger, store, ctx.app_container.config_service())
            await processor.initialize(org_agnostic=True)

            async def drop_access(org_id: str, connector_id: str) -> None:
                await notify_connector_permissions_changed(connector_id, org_id, at_once=True)

            self._writer = Writer(processor, content, drop_access, asker(ctx.raw_config_service))
        return self._writer

    async def run_batch(self, ctx: JanitorContext) -> BatchResult:
        orgs = await org_ids(ctx.graph_provider)
        totals: Counter[str] = Counter()
        cursor: dict[str, Any] | None = ctx.cursor
        for _ in range(_STEPS):
            at = position(cursor, orgs, _PHASES)
            if at is None:
                return BatchResult(**totals)
            org, phase, after = at
            with for_org(org, job=f"janitor.{self.name}"):
                if phase == "uploads":
                    counts, next_key = await self._uploads(ctx, org)
                elif phase == "events":
                    counts, next_key = await self._events(ctx, org, after)
                elif phase == "sessions":
                    counts, next_key = await self._sessions(ctx, org, after)
                elif phase == "doors":
                    counts, next_key = await self._settle_doors(ctx, org, after)
                else:
                    counts, next_key = await self._expired(ctx, org, after)
            totals.update(counts)
            cursor = advance(orgs, _PHASES, org, phase, next_key, page_full=next_key is not None)
            if cursor is None or counts["processed"]:
                break
        return BatchResult(**totals, more=cursor is not None, cursor=cursor or {})

    async def _sessions(self, ctx: JanitorContext, org: str, after: str | None) -> tuple[dict[str, int], str | None]:
        """Idle full syncs end, completed ones are carried on, and old ones are forgotten."""
        _, rows, store = self._built(ctx)
        page = await rows.page_expired_sessions(org, ctx.now_ms, after, _EVENTS_PAGE)
        counts = {"processed": len(page.rows), "failed": 0}
        if ctx.dry_run or not page.rows:
            return counts, page.next
        capabilities = await edition_services.custom_source_edition().capabilities(org)
        for session in page.rows:
            source = IngestContext(org, session.connector_id, "cleanup", "", self.name, capabilities)
            try:
                if session.state == "open":
                    await sweep.expire(await self._sender(ctx), source, session.session_id)
                elif session.counts.get("step") == "sweeping":
                    # Beside the batch, which has a deadline and other work: a pass takes as long as the source needs.
                    sender = await self._sender(ctx)
                    self._sweeps = {key: task for key, task in self._sweeps.items() if not task.done()}
                    if session.session_id not in self._sweeps and len(self._sweeps) < _PASSES:  # or the next run
                        self._sweeps[session.session_id] = sweep.start(set(), sender, source, session.session_id)
                else:
                    async with store.transaction(explicit=True) as tx:
                        await rows.delete_sessions(tx.txn, org, [session.session_id], ctx.now_ms)
            except Exception as e:
                counts["failed"] += 1
                error_class.log_failure(
                    ctx.logger, "custom_source.full_sync_left", e, level=logging.WARNING, include_error_text=False,
                    connector_id=session.connector_id, session_id=session.session_id,
                )
        return counts, page.next

    async def _settle_doors(self, ctx: JanitorContext, org: str, after: str | None) -> tuple[dict[str, int], str | None]:
        """Accounts that joined or were confirmed get what is listed for them; see ``doors``."""
        if ctx.dry_run:
            return {"processed": 0}, None
        try:
            found, next_key = await doors_for(self._built(ctx)[2], ctx.raw_config_service).settle_page(org, after)
        except Exception:
            ctx.logger.warning("%s: the doors of an org are left for later", self.name, exc_info=True)
            return {"processed": 0, "failed": 1}, None
        return {"processed": found}, next_key

    async def _uploads(self, ctx: JanitorContext, org: str) -> tuple[dict[str, int], str | None]:
        content, rows, store = self._built(ctx)
        due = await rows.page_unfinished_uploads(org, ctx.now_ms - _DAY_MS, _UPLOADS_PAGE)
        counts = {"processed": len(due), "deleted": 0, "failed": 0, "skipped": 0}
        left: Counter[str] = Counter()
        given_up: dict[str, list[str]] = {}
        if due:
            ctx.logger.info(
                "%s: %d upload(s) due, the oldest for %d s", self.name, len(due),
                (ctx.now_ms - _DAY_MS - due[0].updated_at) // 1000,
            )
        if ctx.dry_run:
            return counts, None
        for row in due:
            item = f"upload:{row.connector_id}:{row.upload_id}"
            try:
                started = time.monotonic()
                deleted = await self._upload(ctx, content, rows, store, row)
                counts["deleted"] += deleted
                if deleted:
                    watch.log_sweep(row.connector_id, "uploads", deleted, 0, time.monotonic() - started)
                    ctx.attempts.ok(item)
            except StorageElsewhere:
                # The storage may be put back, so it is tried a few times; then the file stays where it is, and is said to.
                full = not ctx.attempts.attempts(item) and len(ctx.attempts) >= ctx.attempts.cap
                if not full:
                    ctx.attempts.fail(item)
                if full or ctx.attempts.blocked(item):
                    left[row.connector_id] += await self._forget(content, rows, store, row)
                    given_up.setdefault(row.connector_id, []).append(row.upload_id)
                    ctx.attempts.ok(item)
                else:
                    counts["failed"] += 1
                    await self._put_off(content, rows, store, row, ctx.now_ms - _DAY_MS + RETRY_MS)
            except Exception:
                counts["failed"] += 1
                watch.log_sweep(row.connector_id, "uploads", 0, 1, 0)
                ctx.logger.warning("%s: an upload is left for later", self.name, exc_info=True)
                await self._put_off(content, rows, store, row, ctx.now_ms - _DAY_MS + RETRY_MS)
        for connector_id, files in left.items():
            counts["skipped"] += files
            watch.log_files_left(connector_id, files, given_up[connector_id])
        # What was taken is deleted, given up or put off, so a full page means there is more behind it.
        return counts, "more" if len(due) == _UPLOADS_PAGE else None

    async def _upload(
        self, ctx: JanitorContext, content: Content, rows: IngestRows, store: Any, row: UploadRow,  # noqa: ANN401
    ) -> int:
        async with store.transaction(explicit=True) as tx:
            held = await content.hold(tx, row)
            # Given another day since it was listed (a client has a new link for it), or a later life of the id.
            if held is None or (held.updated_at, held.created_at) != (row.updated_at, row.created_at):
                return 0
            waits = (held.link_until or 0) + GRACE_MS > ctx.now_ms
            if held.state != "removing" or waits:
                due = removal_due(held.link_until, ctx.now_ms) if waits else held.updated_at
                await rows.move_upload(
                    tx.txn, held.org_id, held.connector_id, held.upload_id, held.state, "removing", updated_at=due,
                )
        if waits:
            return 0
        await content.delete_files(held)
        return await self._forget(content, rows, store, held)

    @staticmethod
    async def _forget(content: Content, rows: IngestRows, store: Any, row: UploadRow) -> int:  # noqa: ANN401
        """Drop the row of a file that is dealt with; how many were dropped."""
        async with store.transaction(explicit=True) as tx:
            last = await content.hold(tx, replace(row, state="removing"))
            # Another run may have finished this one, and the id been taken again since.
            if last is None or last.created_at != row.created_at:
                return 0
            return await rows.delete_uploads(tx.txn, row.org_id, row.connector_id, [row.upload_id])

    @staticmethod
    async def _put_off(content: Content, rows: IngestRows, store: Any, row: UploadRow, until: int) -> None:  # noqa: ANN401
        """To ``removing``, so it does not hold up the next page. Only as it was listed: a client may have renewed it
        since, which can be why clean-up's own transaction failed."""
        async with store.transaction(explicit=True) as tx:
            found = await rows.read_uploads(tx.txn, row.org_id, row.connector_id, [row.upload_id])
            current = found.get(row.upload_id)
            held = None if current is None else await content.hold(tx, current)
            if held is None or held.created_at != row.created_at:
                return
            # Nobody renews a ``removing`` row: this clean-up made it one before the delete failed.
            if held.state != "removing" and (held.state, held.updated_at, held.link_until) != (
                row.state, row.updated_at, row.link_until,
            ):
                return
            await rows.move_upload(
                tx.txn, row.org_id, row.connector_id, row.upload_id, held.state, "removing", updated_at=until,
            )

    async def _events(self, ctx: JanitorContext, org: str, after: str | None) -> tuple[dict[str, int], str | None]:
        """A page of one org's unsent deletes, source by source: one that fails does not stop the others."""
        _, rows, _ = self._built(ctx)
        page = await rows.page_due(org, "retry", ctx.now_ms, after, _EVENTS_PAGE)
        counts = {"processed": len(page.rows), "deleted": 0, "failed": 0}
        if ctx.dry_run:
            return counts, page.next
        until = asyncio.get_running_loop().time() + _EVENTS_SECONDS
        for connector, waiting in Counter(row.connector_id for row in page.rows).items():
            left = until - asyncio.get_running_loop().time()
            if left <= 0:
                break  # still due: the next run has them
            try:
                writer = await self._sender(ctx)
                sent = await asyncio.wait_for(
                    writer.send_unsent(org, connector, limit=_EVENTS_PAGE), min(left, _SOURCE_SECONDS),
                )
                counts["failed"] += max(0, waiting - sent)
            except Exception:
                counts["failed"] += waiting
                ctx.logger.warning("%s: unsent events of a source are left for later", self.name, exc_info=True)
        return counts, page.next

    async def _expired(self, ctx: JanitorContext, org: str, after: str | None) -> tuple[dict[str, int], str | None]:
        _, rows, store = self._built(ctx)
        page = await rows.page_expired(org, ctx.now_ms, after, _ROWS_PAGE)
        counts = {"processed": len(page.rows), "deleted": 0, "failed": 0}
        if page.rows and after is None:
            ctx.logger.info(
                "%s: expired rows, the oldest for %d s", self.name, (ctx.now_ms - page.rows[0].expires_at) // 1000,
            )
        if ctx.dry_run:
            return counts, page.next
        by_source: dict[str, list[LedgerRow]] = {}
        for row in page.rows:
            by_source.setdefault(row.connector_id, []).append(row)
        for connector, found in by_source.items():
            try:
                started = time.monotonic()
                deleted = await self._drop(ctx, rows, store, org, connector, found)
                counts["deleted"] += deleted
                if deleted:
                    watch.log_sweep(connector, "rows", deleted, 0, time.monotonic() - started)
            except Exception:
                counts["failed"] += len(found)
                watch.log_sweep(connector, "rows", 0, len(found), 0)
                ctx.logger.warning("%s: expired rows of a source are left for later", self.name, exc_info=True)
        return counts, page.next

    async def _drop(
        self, ctx: JanitorContext, rows: IngestRows, store: Any, org: str, connector: str,  # noqa: ANN401
        found: list[LedgerRow],
    ) -> int:
        """One source's expired rows, checked again under their locks."""
        async with store.transaction(explicit=True) as tx:
            keys = [RowKey(r.id, r.entity, r.external_id) for r in found]
            held = await rows.lock_rows(tx.txn, org, connector, keys)
            gone: list[str] = []
            uncounted = 0
            kept: list[LedgerRow] = []
            for row in held.values():
                # A row the lock has just inserted was deleted meanwhile.
                inserted = row.state == "undefined" and row.version is None and row.expires_at is None
                if not inserted and (row.expires_at is None or row.expires_at > ctx.now_ms):
                    continue
                if not inserted and await self._still_named(tx, row):
                    kept.append(replace(row, expires_at=ctx.now_ms + rules.TOMBSTONE_MS))
                    continue
                if not inserted:
                    await graph_writes.remove_nodes(tx, [graph_writes.Node(org, connector, row.entity, row.id)])
                gone.append(row.id)
                uncounted += not inserted and row.state == "undefined"
            if kept:
                await rows.save_rows(tx.txn, org, kept)
            deleted = await rows.delete_rows(tx.txn, org, connector, gone) if gone else 0
            # Take turns with whatever else is writing this source; it may be gone itself.
            await rows.touch_source(tx.txn, org, connector, {"undefined": -uncounted} if uncounted else {})
        return deleted

    @staticmethod
    async def _still_named(tx: Any, row: LedgerRow) -> bool:  # noqa: ANN401
        """Whether something still needs this row's node: a grant names a group, or an entry is filed below."""
        node = f"{graph_writes.COLLECTION[row.entity]}/{row.id}"
        if row.entity == "group":
            return bool(await tx.get_edges_from_node(node, CollectionNames.PERMISSION.value, raise_on_error=True))
        if row.state in ("deleted", "swept"):
            return False
        for edges in _PLACED:
            if await tx.get_edges_to_node(node, edges, raise_on_error=True):
                return True
        return False


__all__ = ["RETRY_MS", "CustomSourceCleanupTask"]
