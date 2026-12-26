"""The link reconciler: finishes owed link work from stored state alone, and keys records stored before link keys.

Phase 2 runs inline after each save (``link_phase2``); what it did not finish (a crash, a failure, the time cap, a
writer outside the processor) stays marked in the store: ``work`` on a holder's link state object, ``token`` (and an
overflow ``cursor``) on a key node. One leader per deployment reads the oldest marks across orgs and repairs each
inside its org:

- ``holder`` lane: holders whose work is older than ``LINK_WORK_GRACE_MS``, materialised;
- ``key`` lane: keys whose token is older than the grace, or that carry a cursor (an overflow continues at once),
  probed from their cursor.

The backfill attaches the keys of every record stored before link keys existed, and turns each link record a
connector kept under a message into the message's stored references, one page per org per tick. Budgets are per tick
for the whole deployment. Once an org's backfill is done, the same budget walks the windows a build without link writes
left after it (``link_catchup``). Never on the save path; never reads through the query side.
"""

from __future__ import annotations

import asyncio
import bisect
import contextlib
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import RecordRelations
from app.connectors.core.base.data_processor import link_events
from app.connectors.core.base.data_processor.link_catchup import (
    BACKFILL_STARTED_AT,
    CURSOR_KIND,
    CatchUp,
    ensure_written,
)
from app.connectors.core.base.data_processor.link_catchup import (
    marker_id as cursor_id,
)
from app.connectors.core.base.data_processor.link_phase2 import (
    MAX_MATERIALISE_BATCH,
    LinkRunner,
    ProbeResult,
)
from app.connectors.core.base.data_processor.record_refs import (
    LINK_KEYS_VERSION,
    SYNC_PART,
    address_references,
    keys_at,
    keys_digest,
    refs_digest,
)
from app.core.org_context import for_org, system
from app.models.entities import RecordType
from app.utils import error_class
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    import logging
    from collections.abc import Awaitable, Callable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

LEADER_KEY = "link_reconcile:leader"
# Owed work younger than this is the inline phase 2's: the lane leaves it alone.
LINK_WORK_GRACE_MS = 120_000
LINK_HOLDER_PER_TICK = 500
LINK_KEY_PAGES_PER_TICK = 50
LINK_RECONCILE_TICK_S = 60
LINK_RECONCILE_TICK_BUDGET_S = 20
LINK_BACKFILL_PAGE = 500
LINK_BACKFILL_PAGES_PER_TICK = 4
LEASE_TTL_SECONDS = 5 * 60
STARTUP_GRACE_SECONDS = 90.0
_MAX_BACKOFF_MULTIPLIER = 8


@dataclass(frozen=True)
class BackfillStep:
    """One org's backfill in a tick: whether the org is done, and how many pages it read."""

    done: bool
    pages: int


@dataclass
class BackfillPlan:
    """One backfill page's writes: the keys to attach and the references to replace, as store rows."""

    attach: list[dict] = field(default_factory=list)
    refs: list[dict] = field(default_factory=list)


def plan_backfill_page(org_id: str, rows: list[dict]) -> BackfillPlan:
    """The writes one page of stored rows owes, from the rows alone: no I/O and no model per row.

    The backfill runs it off the event loop (``asyncio.to_thread``), so it reads only state built at import (the
    address registry) and the rows it is given. Each write names the digest the row was read with: a save that
    changed the record since then wins, and the write is dropped. A holder's addresses are its ``LINK`` children's,
    all of them (``holderUrls``), not those that happen to fall on this page: the children of one holder are spread
    over the org's pages, and its references are written once."""
    plan = BackfillPlan()
    holders: dict[str, list[str]] = {}
    for row in rows:
        if row.get("recordType") == RecordType.LINK.value:
            holder_id = row.get("holderId")
            if holder_id and row.get("holderRefsDigest") is None:
                holders.setdefault(str(holder_id), [str(u) for u in row.get("holderUrls") or [] if u])
            continue
        keys = keys_at(org_id, row.get("webUrl"), row.get("recordType"),
                       dependent=bool(row.get("isDependentNode")), placeholder=bool(row.get("isPlaceholder")))
        digest = keys_digest(keys)
        if digest != row.get("linkKeysDigest"):
            plan.attach.append({"id": str(row["id"]), "keys": [k.as_row() for k in keys.keys], "dependent": keys.dependent,
                                "origin": keys.origin, "digest": digest, "expect": {"digest": row.get("linkKeysDigest")}})
    for holder_id, urls in holders.items():
        found = address_references(org_id, urls, RecordRelations.LINKED_TO.value, count_generic=False)
        plan.refs.append({"id": holder_id, "part": SYNC_PART, "refs": [r.as_row() for r in found], "ensureState": True,
                          "digest": refs_digest(found), "expect": {"digest": None}})
    return plan


class LinkReconciler:
    """One tick of the ``holder`` and ``key`` lanes and of the backfill."""

    def __init__(
        self,
        provider: IGraphDBProvider,
        logger: logging.Logger,
        *,
        clock_ms: Callable[[], int] = get_epoch_timestamp_in_ms,
        monotonic: Callable[[], float] = time.monotonic,
        transaction: Callable[[], Any] | None = None,
    ) -> None:
        self.provider = provider
        self.logger = logger
        self.clock_ms = clock_ms
        self.monotonic = monotonic
        # A real transaction for one backfill page: its facts and digests commit together.
        self.transaction = transaction
        self.runner = LinkRunner(provider, logger, clock=monotonic)
        self.catch_up = CatchUp(provider, logger, self._backfill_page, clock_ms=clock_ms, monotonic=monotonic)
        # The org the last tick's backfill stopped in: the next tick starts after it.
        self._backfill_last_org: str | None = None

    async def holder_lane(self, *, grace_ms: int = LINK_WORK_GRACE_MS, deadline: float | None = None) -> int:
        now = self.clock_ms()
        with system("link_reconcile"):
            rows = await self.provider.owed_link_holders(now - grace_ms, LINK_HOLDER_PER_TICK)
        by_org: dict[str, dict[str, str | None]] = defaultdict(dict)
        for row in rows or []:
            by_org[row.org_id][row.id] = row.work
            if row.work_at is not None:
                link_events.emit(link_events.RECONCILE_LAG, lane="holder", bucket=link_events.lag_bucket(now - row.work_at))
        done = 0
        for org_id, holders in sorted(by_org.items()):
            ids = sorted(holders)
            for start in range(0, len(ids), MAX_MATERIALISE_BATCH):
                if deadline is not None and self.monotonic() >= deadline:
                    return done
                batch = {h: holders[h] for h in ids[start:start + MAX_MATERIALISE_BATCH]}
                outcome = await self._repair("holder", org_id, self.runner.materialise(org_id, batch, trigger="lane_holder"))
                done += len(batch) if outcome != "failed" else 0
        return done

    async def key_lane(self, *, grace_ms: int = LINK_WORK_GRACE_MS, deadline: float | None = None) -> int:
        now = self.clock_ms()
        with system("link_reconcile"):
            rows = await self.provider.owed_link_keys(now - grace_ms, LINK_KEY_PAGES_PER_TICK)
        pages_left = LINK_KEY_PAGES_PER_TICK
        done = 0
        for row in rows or []:
            if pages_left <= 0 or (deadline is not None and self.monotonic() >= deadline):
                break
            if row.token_at is not None:
                link_events.emit(link_events.RECONCILE_LAG, lane="key", bucket=link_events.lag_bucket(now - row.token_at))
            read: list[ProbeResult] = []
            outcome = await self._repair("key", row.org_id, self._probe(row.org_id, row.key, pages_left, deadline, read))
            # The budget is pages for the whole tick: a key whose probe failed is charged one.
            pages_left -= read[0].pages if read else 1
            done += outcome != "failed"
        return done

    async def _probe(self, org_id: str, key: str, pages: int, deadline: float | None, read: list[ProbeResult]) -> ProbeResult:
        result = await self.runner.probe(org_id, key, max_pages=pages, deadline=deadline, trigger="lane_key")
        read.append(result)
        return result

    async def _repair(self, lane: str, org_id: str, step: Awaitable[Any]) -> str:
        try:
            with for_org(org_id, job="link_reconcile"):
                result = await step
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error_class.log_failure(self.logger, "link_reconcile.item_failed", exc, include_error_text=False, lane=lane)
            link_events.emit(link_events.RECONCILE_ITEM, lane=lane, outcome="failed")
            return "failed"
        if isinstance(result, dict):
            outcome = "repaired" if result.get("written") or result.get("removed") or result.get("cleared") else "unchanged"
        else:
            outcome = "repaired"
        link_events.emit(link_events.RECONCILE_ITEM, lane=lane, outcome=outcome)
        return outcome

    async def run_dirty_lanes_once(self, *, grace_ms: int = LINK_WORK_GRACE_MS, deadline: float | None = None) -> int:
        """One pass of both lanes; returns how many items they took."""
        return await self.holder_lane(grace_ms=grace_ms, deadline=deadline) + await self.key_lane(
            grace_ms=grace_ms, deadline=deadline)

    # -- backfill ---------------------------------------------------------------------------------------------------------
    async def backfill_org(self, org_id: str, *, pages: int = LINK_BACKFILL_PAGES_PER_TICK,
                           deadline: float | None = None) -> BackfillStep:
        """Key up to ``pages`` pages of the org's records, starting no page after ``deadline`` (the first excepted, so
        a tick that reaches the org always moves it on); once they are all keyed, walk the org's catch-up windows
        with the same budget. Inside ``for_org``."""
        # A failed read is not an absent marker: read as one, the walk starts again and moves the backfill's start
        # past the records an older build wrote before it, which no catch-up window then reaches.
        marker = await self.provider.get_document(cursor_id(org_id), "linkStates", raise_on_error=True)
        current = bool(marker) and marker.get("linkKeysVersion") == LINK_KEYS_VERSION
        if current and marker.get("linkKeysBackfilledAt"):
            if not self.catch_up.owes(org_id, marker):
                return BackfillStep(done=True, pages=0)
            step = await self.catch_up.org_step(org_id, marker, pages=pages, deadline=deadline)
            return BackfillStep(done=step.done, pages=step.pages)
        after = marker.get("backfillAfter") if current else None
        # A walk that starts again (no marker, or one for another key version) owns the marker's done mark and start time:
        # the upserts below merge, so an older version's mark would end the new walk after its first page.
        # A current walk with no recorded start began before starts were recorded: its start is unknown, so 0.
        fresh = (({} if marker.get(BACKFILL_STARTED_AT) is not None else {BACKFILL_STARTED_AT: 0}) if current
                 else {BACKFILL_STARTED_AT: self.clock_ms(), "linkKeysBackfilledAt": None})
        for read in range(1, pages + 1):
            if read > 1 and deadline is not None and self.monotonic() >= deadline:
                return BackfillStep(done=False, pages=read - 1)
            rows = await self.provider.link_backfill_page(org_id, after, LINK_BACKFILL_PAGE)
            if rows:
                await self._backfill_page(org_id, rows)
                after = str(rows[-1]["id"])
            done = len(rows or []) < LINK_BACKFILL_PAGE
            state = {"_key": cursor_id(org_id), "id": cursor_id(org_id), "orgId": org_id, "kind": CURSOR_KIND,
                     "linkKeysVersion": LINK_KEYS_VERSION, "backfillAfter": after, **fresh}
            fresh = {}
            if done:
                state["linkKeysBackfilledAt"] = self.clock_ms()
            # Taken as written, a refused marker loses the walk's start or done mark, and the walk moves on past it.
            ensure_written("the link backfill marker",
                           result=await self.provider.batch_upsert_nodes([state], "linkStates"))
            if done:
                return BackfillStep(done=True, pages=read)
        return BackfillStep(done=False, pages=pages)

    async def _backfill_page(self, org_id: str, rows: list[dict]) -> None:
        # A page is hundreds of address parses: off the loop, or every sync on this process waits for it.
        plan = await asyncio.to_thread(plan_backfill_page, org_id, rows)
        if not (plan.attach or plan.refs):
            return
        token, now = uuid.uuid4().hex, self.clock_ms()
        # The marks these writes set are the lanes' after the grace: a backfill of a large org probes no key inline.
        async with self._unit() as tx:
            if plan.refs:
                await tx.replace_record_refs(org_id, plan.refs, token, now)
            if plan.attach:
                await tx.attach_link_keys(org_id, plan.attach, token, now)

    @contextlib.asynccontextmanager
    async def _unit(self):  # noqa: ANN202
        if self.transaction is None:
            yield _Direct(self.provider)
            return
        async with self.transaction() as tx:
            yield tx

    async def tick(self, orgs: Callable[[], Awaitable[list[str]]] | None = None) -> dict[str, int]:
        deadline = self.monotonic() + LINK_RECONCILE_TICK_BUDGET_S
        out = {"holder": await self.holder_lane(deadline=deadline), "key": await self.key_lane(deadline=deadline)}
        if orgs is not None:
            backfilled = 0
            # The page budget is the tick's, shared by every org.
            pages_left = LINK_BACKFILL_PAGES_PER_TICK
            for org_id in self._backfill_order(await orgs()):
                if pages_left <= 0 or self.monotonic() >= deadline:
                    break
                self._backfill_last_org = org_id
                try:
                    with for_org(org_id, job="link_backfill"):
                        step = await self.backfill_org(org_id, pages=pages_left, deadline=deadline)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    error_class.log_failure(self.logger, "link_backfill.page_failed", exc, include_error_text=False)
                    pages_left -= 1
                    continue
                pages_left -= step.pages
                backfilled += step.done
            out["backfilled"] = backfilled
        return out

    def _backfill_order(self, orgs: list[str]) -> list[str]:
        """Every org once, in id order, from the one after where the last tick stopped: an org whose backlog fills
        each tick's budget does not hold back the orgs after it."""
        ids = sorted(set(orgs))
        start = bisect.bisect_right(ids, self._backfill_last_org) if self._backfill_last_org is not None else 0
        return ids[start:] + ids[:start]


class _Direct:
    """The provider's link writes outside a transaction (a store that commits each statement)."""

    def __init__(self, provider: IGraphDBProvider) -> None:
        self.provider = provider

    async def replace_record_refs(self, *args: Any) -> list[str]:  # noqa: ANN401
        return await self.provider.replace_record_refs(*args)

    async def attach_link_keys(self, *args: Any) -> dict:  # noqa: ANN401
        return await self.provider.attach_link_keys(*args)



async def run_link_reconcile_loop(
    app_container: Any,  # noqa: ANN401
    graph_provider: IGraphDBProvider,
    *,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> None:
    """The leader-leased loop in the connectors service."""
    from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
    from app.connectors.core.sync.sync_coordinator import leader_owner_identity
    from app.core.org_jobs import for_each_org
    from app.modules.indexing.vector_membership_backfill import (
        VectorMembershipBackfillLeaderLock,
    )
    from app.services.messaging.utils import MessagingUtils

    logger = app_container.logger()
    await sleep(STARTUP_GRACE_SECONDS)
    owner = f"link-reconcile:{leader_owner_identity()}"
    lock: VectorMembershipBackfillLeaderLock | None = None
    store = GraphDataStore(logger, graph_provider)
    reconciler = LinkReconciler(graph_provider, logger, transaction=lambda: store.transaction(explicit=True))

    async def orgs() -> list[str]:
        found: list[str] = []

        async def note(org_id: str) -> None:
            found.append(org_id)

        await for_each_org(graph_provider, "link_backfill", note, logger)
        return found

    backoff = 1
    try:
        while True:
            try:
                if lock is None:
                    lock = VectorMembershipBackfillLeaderLock(
                        logger, await MessagingUtils._get_redis_config(app_container), owner,
                        ttl_seconds=LEASE_TTL_SECONDS, key=LEADER_KEY,
                    )
                if await lock.try_acquire():
                    await reconciler.tick(orgs)
                backoff = 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                error_class.log_failure(logger, "link_reconcile.tick_failed", exc, include_error_text=False)
                if lock is not None:
                    await lock.close()
                    lock = None
                backoff = min(backoff * 2, _MAX_BACKOFF_MULTIPLIER)
            await sleep(LINK_RECONCILE_TICK_S * backoff)
    finally:
        if lock is not None:
            await lock.release()
            await lock.close()

