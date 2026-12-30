"""One scenario of the boot-resume World with what long runs and repair passes need: runs that beat through the product's own
``sync_runner._touch_while_running``, per-pod stale-repair loops (the product's ``_repair_org_stale_syncs``, gated on ``store_clock_ready``
as ``repair_stale_syncs`` is), pods booting at arbitrary times, rows set up as dead SYNCING rows, and the counters a scenario asserts:
licences begun on a live row (``live_licences``: a concurrent start), runs superseded, repairs written on live and on dead rows, notes written,
and the ERROR ``boot_resume.clock_skew`` lines per pod.

The coordinator is OSS's, one per pod (``liveness="oss_local"``: a process admits only the runs it holds), or a fleet-wide one that can
(``leases``) or cannot (``leases_unreadable``) be read.
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import logging
from typing import Any
from unittest.mock import patch

from app.connectors.core.sync import resume_claim as rc
from app.connectors.core.sync import sync_runner as sr
from app.connectors.core.sync.resume_claim import PgResumeClaimStore
from tests.support.resume_fake_pg import FakePg
from tests.support.resume_world import _POD, World, run_virtual

LOG = logging.getLogger("resume_cells")
NEVER = 10**6


class _Grab(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.lines: collections.Counter = collections.Counter()
        self.by_pod: collections.Counter = collections.Counter()

    def emit(self, record: logging.LogRecord) -> None:
        msg = record.getMessage()
        key = msg.split(":")[0] if msg.startswith("boot_resume.") else msg[:70]
        self.lines[(record.levelname, key)] += 1
        if key == "boot_resume.clock_skew":
            self.by_pod[_POD.get()] += 1


async def _repair_loop(world: World, i: int, every: float) -> None:
    import app.connectors_main as cm

    _POD.set(i)
    p = world.pods[i]
    while p.proc is None:  # noqa: ASYNC110 - polls the model's pod, which sets a plain attribute when it boots
        await asyncio.sleep(1.0)
    rc._PROCESS_VAR.set(p.proc)
    while not p.crashed:
        await asyncio.sleep(every)
        if p.crashed:
            return
        if not rc.store_clock_ready():
            continue
        with contextlib.suppress(Exception):
            await cm._repair_org_stale_syncs(world._graph_shared(), LOG, "o0")


def cell(*, n: int = 10, skews: list[float], boots: list[float], open_after: list[float], kind: str = "webhook", run_seconds: float = 900.0,
         heartbeat: bool = True, liveness: str = "oss_local", crash: dict[int, float] | None = None, repair_every: float | None = None,
         dead: float | None = None, stamp_pod: int = 0, limit: float = 9000.0, reply: float = 0.3, oss_replicas: bool = True,
         extra: Any = None, hold_until: float | None = None, runs_die: bool = False, consumer_pod: Any = None) -> dict:  # noqa: ANN401
    """``boots``: boot time per pod; ``open_after``: when each pod's store opens (``NEVER``: never); ``dead``: the writer's skew, rows set up as
    dead SYNCING rows with a pod-clock start and heartbeat a minute old on that clock; ``liveness``: oss_local | leases | leases_unreadable."""
    ids = [f"c{i:03d}" for i in range(n)]
    always = kind in ("queued", "webhook")
    out: dict = {}

    async def go() -> None:
        pg = FakePg(reply)
        world = World(ids, pods=len(boots), stagger=0.0, flagged=set(ids) if always else set(), queued=set(ids) if always else set(),
                      no_stamp=set(ids) if always else set(), webhook=set(ids) if kind == "webhook" else set(),
                      store_now_ms=lambda: pg.now_ms(), run_seconds=run_seconds, skews=skews, stamp_pod=stamp_pod, real_open=True,
                      local_coordinator=(liveness == "oss_local"), heartbeat=heartbeat, consumer_pod=consumer_pod)
        world.runs_die_with_writer = runs_die
        for i, b in enumerate(boots):
            world.pods[i].boot_at = b

        async def open_store(i: int) -> PgResumeClaimStore:
            await asyncio.sleep(open_after[i])
            return PgResumeClaimStore(LOG, pg.client(i), 3)

        world.open_store = open_store
        world.leases_unreadable = liveness == "leases_unreadable"
        if dead is not None:
            world.make_rows()
            now = pg.now_ms()
            for c in ids:
                at = now + int(dead * 1000) - 60_000
                world.rows[c].update(status="SYNCING", pendingResync=False, lastSyncStartedAtTimestamp=at, updatedAtTimestamp=at,
                                     syncStartClock="pod", syncHeartbeatClock="pod")
            world.make_rows = lambda: None
        notes: list = []
        real_observe, real_repair = sr.observe_pod_heartbeat, sr.repair_stale_sync

        async def observe(graph: Any, cid: str, doc: dict, now_ms: int) -> bool:  # noqa: ANN401
            got = await real_observe(graph, cid, doc, now_ms)
            if got:
                notes.append((cid, round(asyncio.get_running_loop().time(), 1), _POD.get(), now_ms - pg.now_ms()))
            return got

        async def repair(graph: Any, cid: str, doc: dict, now_ms: int, *a: Any, **k: Any) -> bool:  # noqa: ANN401
            got = await real_repair(graph, cid, doc, now_ms, *a, **k)
            if got:
                (world.live_repairs if cid in world.running else world.dead_repairs).append((cid, round(asyncio.get_running_loop().time(), 1), _POD.get()))
            return got

        grab = _Grab()
        root = logging.getLogger()
        root.addHandler(grab)
        patches = [patch("app.connectors_main.repair_stale_sync", repair), patch("app.connectors_main.observe_pod_heartbeat", observe)]
        if oss_replicas:
            patches.append(patch("app.connectors_main.max_connector_workers", return_value=2))
        try:
            for p in patches:
                p.start()
            with world.patched():
                world.start()
                loop = asyncio.get_running_loop()
                for i, at in (crash or {}).items():
                    loop.call_later(at, world.crash, i)
                rep_tasks = [loop.create_task(_repair_loop(world, i, repair_every)) for i in range(len(boots))] if repair_every else []
                if extra is not None:
                    extra(world, pg, loop)
                if hold_until is not None:
                    world.fault_task = loop.create_task(asyncio.sleep(hold_until))  # keeps the world (and its repair passes) running
                await world.settle(limit)
                for t in rep_tasks:
                    t.cancel()
                out.update(
                    runs={c: list(world.runs[c]) for c in ids}, rep=world.report(), rows={c: dict(world.rows[c]) for c in ids},
                    live_licences=list(world.live_licences), refused_live=list(world.refused_live), notes=list(notes),
                    superseded=list(world.superseded), live_repairs=list(world.live_repairs), dead_repairs=list(world.dead_repairs),
                    log=dict(world.log), killed=list(world.killed_runs), still_running=dict(world.running),
                )
                await world.close()
        finally:
            for p in reversed(patches):
                p.stop()
            root.removeHandler(grab)
        out["alarm"] = sum(v for (_lvl, k), v in grab.lines.items() if k == "boot_resume.clock_skew")
        out["alarm_by_pod"] = dict(grab.by_pod)
        out["lines"] = dict(grab.lines)

    run_virtual(go)
    out["twice"] = {c: r for c, r in out["runs"].items() if len(r) > 1}
    return out


def summary(tag: str, o: dict) -> str:
    r = o["rep"]
    return (f"{tag} twice={len(o['twice'])} unstarted={r['unstarted']} webhook_missed={r['webhook_missed']} alarm={o['alarm']} "
            f"live_licences={len(o['live_licences'])} refused_live={len(o['refused_live'])} superseded={len(o['superseded'])} "
            f"live_repairs={len(o['live_repairs'])} dead_repairs={len(o['dead_repairs'])} notes={len(o['notes'])}")
