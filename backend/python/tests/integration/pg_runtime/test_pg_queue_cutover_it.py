"""Rows queued by older code (no lane_key) survive the upgrade: exactly once, per-key order, every state.

An older producer's INSERT is replayed in raw SQL (it names no lane_key), so the test needs only the migrated database
(pg_runtime env), not the older code. Everything is under topic cutover-<uuid> and removed afterwards.
"""
import json
import uuid

import pytest

from app.services.messaging.postgres.queue import PgQueue

pytestmark = pytest.mark.asyncio

OLD_PUBLISH = """
WITH m AS (INSERT INTO platform.queue_messages (topic, msg_key, value) VALUES ($1, $2, $3) RETURNING id, msg_key)
INSERT INTO platform.queue_deliveries (group_id, topic, message_id, msg_key) SELECT $4, $1, m.id, m.msg_key FROM m"""


async def _old_publish(q: PgQueue, topic: str, group: str, key: str, i: int) -> None:
    async with await q._write() as tx:
        await tx.execute(OLD_PUBLISH, topic, key, json.dumps({"payload": {"recordId": f"{key}#{i}", "orgId": "cutover-o", "connectorId": "cutover-c"}}), group)


@pytest.mark.parametrize("ordered", [False, True])
async def test_null_lane_rows_and_laned_rows_drain_exactly_once_in_key_order(runtime, ordered) -> None:
    q = PgQueue(runtime)
    topic, group = f"cutover-{uuid.uuid4().hex[:8]}", "cutover-idx"
    try:
        await q.ensure_group(topic, group, from_start=False)
        keys = [f"cutover-k{i}" for i in range(6)]
        for key in keys:                       # queued before the rollout, by a producer that knows no lane
            for i in range(8):
                await _old_publish(q, topic, group, key, i)
        live = await q.claim(group, [topic], "c-live", 4, 3600)          # a claim still held
        expired = await q.claim(group, [topic], "c-exp", 4, 3600)        # a consumer that died: its lease is expired below
        retry = await q.claim(group, [topic], "c-r", 4, 3600)
        for d in retry:
            await q.nack(group, d, 0, "x")
        dead = await q.claim(group, [topic], "c-d", 2, 3600)
        for d in dead:
            await q.dead(group, d, "boom")
        for key in keys:                       # after: the new producer, same keys, with lanes
            await q.publish(topic, [(key, json.dumps({"payload": {"recordId": f"{key}#new{i}"}})) for i in range(3)], [f"cutover-o/{key}"] * 3)
        async with await q._write() as tx:     # "c-exp" died, and the "live" holder too: their leases run out
            await tx.execute("UPDATE platform.queue_deliveries SET locked_until = now() - interval '1 second' WHERE group_id=$1 AND status='claimed'", group)
        seen = []
        for _ in range(200):
            ds = await q.claim(group, [topic], "c-new", 10, 60, ordered=ordered)
            if not ds:
                break
            for d in ds:
                seen.append(json.loads(d.value)["payload"]["recordId"])
                assert await q.ack(group, d)
        dead_ids = {d.message_id for d in dead}
        total = len(keys) * 11 - len(dead)
        assert len(seen) == len(set(seen)) == total, (len(seen), total)
        if ordered:   # a later event of a key never starts before an earlier one of the same key (old rows are NULL-lane)
            for key in keys:
                mine = [s for s in seen if s.startswith(key + "#")]
                olds = [s for s in mine if "#new" not in s]
                if mine and olds:
                    assert mine.index(olds[-1]) < min((mine.index(s) for s in mine if "#new" in s), default=10**9), key
        assert dead_ids and not (dead_ids & {d.message_id for d in live + expired})
    finally:
        await q.drop_group(topic, group)
        async with await q._write() as tx:
            await tx.execute("DELETE FROM platform.queue_messages WHERE topic=$1", topic)
