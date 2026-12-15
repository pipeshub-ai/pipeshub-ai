"""Real OS processes ("pods") running the real boot resume against one real Redis, for ``test_resume_claim_processes_redis``.

Each pod runs ``resume_sync_services`` at a random offset. Faults per pod, from a seed: killed (``os._exit``) while a
connector initialises, its whole event loop blocked past the lease (a stalled holder), renew errors injected. An oracle
list on the same Redis records every sync start, whether started in the pod or published to the dispatcher.
"""
from __future__ import annotations

import asyncio
import logging
import os
import random
import time

LEASE = 2


def pod(idx: int, store_port: int, oracle_port: int, world: str, ids: list[str], seed: int, plan: dict) -> None:
    os.environ["CONNECTOR_RESUME_LEASE_SECONDS"] = str(LEASE)
    os.environ["MESSAGE_BROKER"] = "redis"
    os.environ.pop("REDIS_MODE", None)
    from unittest.mock import AsyncMock, MagicMock, patch

    import redis as sync_redis

    from app.connectors.core.factory.connector_factory import ConnectorFactory
    from app.connectors.core.sync import resume_claim as rc
    from app.connectors.core.sync import sync_dispatcher as sd
    from app.connectors.core.sync.sync_coordinator import Admission, SyncLease
    from app.connectors_main import resume_sync_services
    from app.services.messaging.config import RedisConfig

    logging.basicConfig(level=logging.ERROR)
    log = logging.getLogger(f"pod{idx}")
    oracle = sync_redis.Redis(host="127.0.0.1", port=oracle_port, decode_responses=True)
    rnd = random.Random(f"{seed}-{idx}")
    time.sleep(plan["offset"])
    config = RedisConfig(host="127.0.0.1", port=store_port)
    inits = {"n": 0}

    async def initialize_connector(*_a, **_k):  # noqa: ANN202
        inits["n"] += 1
        if plan.get("kill_at") == inits["n"]:
            oracle.rpush(f"{world}:events", f"kill:{idx}")
            os._exit(17)  # dies while holding the lease, nothing started
        if plan.get("stall_at") == inits["n"]:
            oracle.rpush(f"{world}:events", f"stall:{idx}")
            time.sleep(LEASE * 2.5)  # the whole loop blocked: heartbeat cannot renew
        await asyncio.sleep(rnd.uniform(0, 0.3))
        return MagicMock()

    async def run_sync_task(connector, connector_id, *a, **k) -> None:
        oracle.rpush(f"{world}:starts", f"{connector_id}:{idx}:direct")
        await asyncio.sleep(0.05)

    class Dispatcher:
        async def submit(self, spec):  # noqa: ANN202
            oracle.rpush(f"{world}:starts", f"{spec.connector_id}:{idx}:published")
            return sd.SubmitResult.ACCEPTED

    sd.set_dispatcher(Dispatcher())
    real_renew = rc.ResumeClaimStore.renew

    real_finish = rc.ResumeClaimStore.finish

    async def recording_finish(self, cid, token, *, started):  # noqa: ANN202
        written = await real_finish(self, cid, token, started=started)
        if written and started:
            oracle.rpush(f"{world}:events", f"marker:{cid}:{idx}")  # the marker is in place: for the oracle's ordering
        return written

    async def flaky_renew(self, cid, token, **kwargs):  # noqa: ANN202
        if rnd.random() < plan.get("renew_error_p", 0):
            return rc.Renewal.ERROR
        return await real_renew(self, cid, token, **kwargs)

    apps = [{"_key": i, "type": "S3"} for i in ids]
    data_store = MagicMock()
    data_store.graph_provider.get_all_orgs = AsyncMock(return_value=[{"_key": "o1"}])
    data_store.graph_provider.get_org_apps = AsyncMock(return_value=apps)
    data_store.graph_provider.get_users = AsyncMock(return_value=[{"id": "u1"}])
    data_store.graph_provider.update_node = AsyncMock()
    config_service = AsyncMock()
    config_service.get_config = AsyncMock(return_value={"sync": {"selectedStrategy": "SCHEDULED"}})
    container = MagicMock()
    container.logger = MagicMock(return_value=log)
    container.connectors_map = {}
    container.config_service.return_value.get_redis_config = AsyncMock(return_value=config)
    coordinator = MagicMock()
    coordinator.begin = AsyncMock(return_value=(Admission.GRANTED, SyncLease("c", "t", 1)))

    async def spawn(lease, coro):  # noqa: ANN202
        await coro
        return MagicMock()

    coordinator.spawn = spawn
    coordinator.end = AsyncMock()

    async def main() -> None:
        import contextlib
        store = await rc.ResumeClaimStore.open(log, config)
        oracle.rpush(f"{world}:events", f"store:{idx}:{'yes' if store else 'no'}")
        claim = rc.ResumeClaim(log, store)
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch("app.connectors_main.scope_org_resources", AsyncMock(return_value=(config_service, data_store))))
            stack.enter_context(patch.object(ConnectorFactory, "initialize_connector", initialize_connector))
            stack.enter_context(patch("app.connectors.core.factory.connector_factory.get_coordinator", return_value=coordinator))
            stack.enter_context(patch("app.connectors.core.factory.connector_factory.run_sync_task", run_sync_task))
            stack.enter_context(patch("app.connectors_main.sync_executor_enabled", return_value=False))
            if plan.get("skew_ms"):
                skew = plan["skew_ms"]  # the pod's own clock, which stamps its claims and markers
                stack.enter_context(patch.object(rc, "_now_ms", lambda: int(time.time() * 1000) + skew))
            stack.enter_context(patch("app.connectors_main._make_resume_claim", AsyncMock(return_value=claim)))
            stack.enter_context(patch.object(rc.ResumeClaimStore, "renew", flaky_renew))
            stack.enter_context(patch.object(rc.ResumeClaimStore, "finish", recording_finish))
            await resume_sync_services(container, data_store)
            # stay up while takeover waiters run (they poll every max(1, lease/4) s)
            deadline = time.monotonic() + plan["linger"]
            while time.monotonic() < deadline:
                if claim._waiters == 0:
                    break
                await asyncio.sleep(0.2)
        if store is not None and store.tripped:
            oracle.rpush(f"{world}:events", f"tripped:{idx}")
        oracle.rpush(f"{world}:events", f"exit:{idx}")

    asyncio.run(main())
