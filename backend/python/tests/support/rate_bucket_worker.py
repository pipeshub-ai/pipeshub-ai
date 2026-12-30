"""One OS process of a multi-process rate bucket test: ``python -m tests.support.rate_bucket_worker URL NAMESPACE KEY MEMBER
SECONDS START_EPOCH``. It admits against the shared bucket on a real Redis (600 RPM) until SECONDS have passed since
START_EPOCH and prints the wall-clock times of its sends as JSON."""

from __future__ import annotations

import asyncio
import json
import sys
import time

from app.services.llm_gateway import rate_bucket_ops as ops
from app.services.llm_gateway.fleet_redis import FleetRedis
from app.services.llm_gateway.rate_bucket import (
    BucketKey,
    RateLimits,
    RedisEngine,
    _args,
)


async def main(url: str, namespace: str, pk: str, member: str, seconds: float, start: float) -> None:
    import redis.asyncio as aioredis

    client = aioredis.from_url(url, decode_responses=True)
    engine = RedisEngine(FleetRedis(lambda: client, namespace))
    key, limits, sends = BucketKey(pk), RateLimits(rpm=600), []

    async def worker() -> None:
        while time.time() < start + seconds:
            r = await engine.call(key, _args("ADMIT", limits, member=member, cost_r=1))
            if r.code == ops.OK:
                await asyncio.sleep(r.head[0] / 1e6)
                sends.append(time.time())
            elif r.code == ops.BUSY:
                await asyncio.sleep(max(50_000, min(r.head[0], 2_000_000)) / 1e6)  # head is in microseconds
            else:
                raise SystemExit(f"unexpected reply {r.code}")

    await asyncio.sleep(max(0.0, start - time.time()))
    await asyncio.gather(worker(), worker())
    await client.aclose()
    print(json.dumps(sends))


if __name__ == "__main__":
    a = sys.argv
    asyncio.run(main(a[1], a[2], a[3], a[4], float(a[5]), float(a[6])))
