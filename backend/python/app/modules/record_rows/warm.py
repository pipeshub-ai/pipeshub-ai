"""Keep record rows' reads warm: at start, and again after the graph server restarts.

A cold store spends seconds planning and reading the statements of a rows answer (the access read, the listing, the
checks, the projection): measured about 42 s for a first answer at 25,000 documents against about 4 s warm, so the first
answers after a start or a store restart run past the rows deadline and answer ``unavailable``. This sends, per org, the
exact answer a real call sends (``compute_rows`` with the default request and its field list, as up to ``WARM_USERS`` of
the org's active users, every answer discarded), each org on its own budget, ``ORG_CONCURRENCY`` orgs at a time. Before
them it has the store plan the connector access read (``warm_search_plans``), which a search runs too.

It runs at start (the query service waits up to ``READY_WAIT_SECONDS`` for it before it reports ready, then it carries on
in the background) and again when the server's start time changes (``server_started_at``, read every ``CHECK_SECONDS``;
the driver reconnects an idle pool to a restarted server in place, so nothing else shows it; a rows answer that failed
asks for a read at once). While a warm-up after a restart runs (at most ``HOLD_LIMIT_SECONDS``), every rows call answers a
typed ``warming_up`` at once (``holding``); the start-up warm-up holds nothing, as the store may well be warm.

shortcut: a store client without a start time (ArangoDB, PostgreSQL) is warmed at start only; read their restarts if a
cold store there is seen to miss the deadline.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import TYPE_CHECKING, Any, ClassVar

from app import edition_services
from app.core.org_context import for_org, spawn_detached, system
from app.modules.record_rows.engine import RowsRequest, RowsTooMany, compute_rows
from app.utils import error_class

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

#: Users per org whose answers are sent: the plans are shared, the data each reads is warmed too.
WARM_USERS = 3
#: Each org's own budget, whatever the others take.
ORG_BUDGET_SECONDS = 120.0
ORG_CONCURRENCY = 4
#: How often the server's start time is read.
CHECK_SECONDS = 15.0
#: The longest start-up waits for the first warm-up before the service reports ready.
READY_WAIT_SECONDS = 20.0
START_TIME_READ_SECONDS = 10.0
#: Past this, a warm-up after a restart that has not finished stops holding rows calls (they run cold, as before it).
HOLD_LIMIT_SECONDS = 300.0

def warming() -> bool:
    """Whether a warm-up is running in this process now."""
    return RowsWarmup.current is not None and RowsWarmup.current.running


def holding() -> bool:
    """Whether rows calls answer ``warming_up`` now: a warm-up after a restart this process saw is running (for at most
    ``HOLD_LIMIT_SECONDS``). Process state only, so the answer is the same for every viewer and every world.

    shortcut: a flag of this module's own; when another warm-up holds its calls the same way, share one signal."""
    current = RowsWarmup.current
    return (current is not None and current.holding_since is not None
            and time.monotonic() - current.holding_since < HOLD_LIMIT_SECONDS)


def suspect_restart() -> None:
    """A rows answer failed: read the server's start time now rather than at the next tick."""
    if RowsWarmup.current is not None:
        RowsWarmup.current.wake.set()


class RowsWarmup:
    #: This process's warm-up, while one runs.
    current: ClassVar[RowsWarmup | None] = None

    def __init__(self, graph: IGraphDBProvider, config_service: Any, logger: logging.Logger) -> None:  # noqa: ANN401
        self.graph, self.config_service, self.logger = graph, config_service, logger
        self.running = False
        self.runs = 0
        self.holding_since: float | None = None  # set while a warm-up after a seen restart runs
        self.wake = asyncio.Event()
        self.first_done = asyncio.Event()

    async def _warm_org(self, org_id: str) -> None:
        # The answers below run the connector access read only when one of the warmed users has a connector.
        try:
            await self.graph.warm_search_plans(org_id)
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.step_failed", e, level=logging.WARNING,
                                    include_error_text=False, op="rows_warmup", step="search_plans")
        users = await self.graph.get_users(org_id, active=True)
        ext = edition_services.record_rows_ext()
        req = RowsRequest.parse({}, ext)
        for user in [u for u in users or [] if u.get("userId")][:WARM_USERS]:
            with contextlib.suppress(RowsTooMany):  # its reads up to the bound are warm all the same
                await compute_rows(self.graph, ext, req, org_id=org_id, user_id=str(user["userId"]),
                                   config_service=self.config_service, deadline=time.monotonic() + ORG_BUDGET_SECONDS)

    async def warm_once(self) -> None:
        """Every org once, each on its own budget, ``ORG_CONCURRENCY`` at a time. A failure is a WARNING, never raised."""
        self.running = True
        try:
            with system("rows_warmup"):
                # bounded like each org: a hung read must not keep the monitor from seeing the next restart
                orgs = await asyncio.wait_for(self.graph.get_all_orgs(active=True, raise_on_error=True),
                                              ORG_BUDGET_SECONDS) or []
            slots = asyncio.Semaphore(ORG_CONCURRENCY)

            async def one(org_id: str) -> None:
                async with slots:
                    with for_org(org_id, job="rows_warmup"):  # the failure line below carries the org from it
                        try:
                            await asyncio.wait_for(self._warm_org(org_id), ORG_BUDGET_SECONDS)
                        except Exception as e:
                            error_class.log_failure(self.logger, "graph.provider.step_failed", e, level=logging.WARNING,
                                                    include_error_text=False, op="rows_warmup")

            await asyncio.gather(*(one(str(o.get("_key") or o.get("id"))) for o in orgs if o.get("_key") or o.get("id")))
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.step_failed", e, level=logging.WARNING,
                                    include_error_text=False, op="rows_warmup")
        finally:
            self.running = False
            self.runs += 1
            self.first_done.set()

    async def _server_started(self) -> object | None:
        """The store server's start time, or None when the client offers none or the read failed (a server still down)."""
        read = getattr(getattr(self.graph, "client", None), "server_started_at", None)
        if not callable(read):
            return None
        try:
            return await asyncio.wait_for(read(), START_TIME_READ_SECONDS)
        except Exception:
            return None

    async def keep(self) -> None:
        try:
            started = await self._server_started()
            await self.warm_once()
            while True:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.wake.wait(), CHECK_SECONDS)
                self.wake.clear()
                now = await self._server_started()
                if now is not None and started is None:
                    # The first start time this process has read is a baseline, not a restart: the read at start failed,
                    # so the warm-up then may not have reached the store. Warm again without holding any call.
                    started = now
                    await self.warm_once()
                elif now is not None and now != started:
                    started = now
                    self.logger.info("record_rows.warmup.restart_seen")
                    self.holding_since = time.monotonic()
                    try:
                        await self.warm_once()
                    finally:
                        self.holding_since = None
        finally:
            if RowsWarmup.current is self:
                RowsWarmup.current = None


async def start_rows_warmup(graph: IGraphDBProvider, config_service: Any, logger: logging.Logger) -> asyncio.Task:  # noqa: ANN401
    """Start keeping the rows reads warm (this process, until the task is cancelled) and wait up to ``READY_WAIT_SECONDS``
    for the first warm-up."""
    warmup = RowsWarmup(graph, config_service, logger)
    RowsWarmup.current = warmup
    task = spawn_detached(warmup.keep(), name="rows-warmup")
    try:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(warmup.first_done.wait(), READY_WAIT_SECONDS)
    except asyncio.CancelledError:
        # The caller never receives the task, so nothing else could stop it: it would run for the loop's lifetime.
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if RowsWarmup.current is warmup:
            RowsWarmup.current = None
        raise
    return task
