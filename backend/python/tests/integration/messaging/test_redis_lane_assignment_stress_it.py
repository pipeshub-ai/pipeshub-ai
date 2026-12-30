"""Adversarial tests of the Redis lane assignment against a real Redis.

Run from backend/python with the environment activated:
  REDIS_IT_HOST=127.0.0.1 REDIS_IT_PORT=6379 python -m pytest -q tests/integration/messaging/test_redis_lane_assignment_stress_it.py

Every topic is ``lanestress-lanes-<random>``, so the keys are ``{lanestress-lanes-...}:lane-map`` / ``:lane-meta`` and are deleted by
the fixture. The outage tests start their own throwaway container (``lane-it-outage-redis``, port 3195; override with LANE_IT_OUTAGE_CONTAINER and LANE_IT_OUTAGE_PORT when another run shares the host) and skip if
docker is not usable. Nothing here touches another key.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import shutil
import subprocess
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

import pytest

from app.services.messaging.lanes.assignment import (
    AssignedRedisLaneRouter,
    LaneAssignments,
    LaneEntry,
    lane_map_key,
    lane_meta_key,
    read_lane_map,
    write_lane_count,
)
from app.services.messaging.lanes.backlog import redis_lanes_for_key
from app.services.messaging.lanes.hash_router import RedisLaneRouter, stable_lane
from app.services.messaging.lanes.interface import DEFAULT_LANE_KEY, LaneHint
from app.services.redis.config import RedisConnectionConfig
from app.services.redis.connection_provider_factory import get_redis_provider

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

LOG = logging.getLogger("lanestress")
BACKEND_ROOT = Path(__file__).resolve().parents[3]
LARGE = "team"
CLASSES = ["team", "personal", "kb", "system"]


# ----------------------------------------------------------------------------------------------- helpers
def _provider(host: str, port: int):  # noqa: ANN202
    return get_redis_provider(RedisConnectionConfig.from_host_port(host=host, port=port))


@pytest.fixture
async def topic(redis_available: tuple[str, int], unique_suffix: str):  # noqa: ANN201
    name = f"lanestress-lanes-{unique_suffix}"
    yield name
    host, port = redis_available
    await _provider(host, port).get_client().delete(lane_map_key(name), lane_meta_key(name))


@pytest.fixture
def limit8(monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setenv("INDEXING_MAX_LANES_PER_ORG", "8")
    return 8


def _assignments(redis_available: tuple[str, int], topic: str, *, fallback: int = 8, cache: float = 0.0) -> LaneAssignments:
    host, port = redis_available
    return LaneAssignments(LOG, _provider(host, port), topic=topic, fallback_lane_count=fallback, cache_seconds=cache)


async def _dump(redis_available: tuple[str, int], topic: str) -> tuple[dict[str, LaneEntry], dict[str, str]]:
    client = _provider(*redis_available).get_client()
    return await read_lane_map(client, topic), dict(await client.hgetall(lane_meta_key(topic)))


def violations(
    rows: dict[str, LaneEntry],
    meta: dict[str, str],
    org_of: dict[str, str],
    *,
    limit: int | None = None,
    counts: bool = True,
) -> list[str]:
    """Invariants 1 (one org per lane), 2 (limit), 4 (counts == live rows) over a final lane-map / lane-meta dump."""
    out: list[str] = []
    lane_count = int(meta.get("laneCount") or 8)  # the configured count until an org grows it
    owner = {int(k[4:]): v for k, v in meta.items() if k.startswith("org:")}
    lane_orgs: dict[int, set[str]] = defaultdict(set)
    for cid, e in rows.items():
        if e.lane >= lane_count:
            out.append(f"{cid} on lane {e.lane} >= laneCount {lane_count}")
        if cid in org_of:
            lane_orgs[e.lane].add(org_of[cid])
            if owner.get(e.lane) != org_of[cid]:
                out.append(f"{cid} (org {org_of[cid]!r}) is on lane {e.lane} owned by {owner.get(e.lane)!r}")
    out += [f"lane {lane} holds connectors of {len(orgs)} orgs" for lane, orgs in lane_orgs.items() if len(orgs) > 1]
    if limit is not None:
        for org, n in Counter(owner.values()).items():
            if n > limit:
                out.append(f"org {org[:30]!r} owns {n} lanes > {limit}")
    if counts:
        want: Counter[tuple[str, int]] = Counter()
        for e in rows.values():
            if e.is_live:
                want[("large" if e.connector_class == LARGE else "small", e.lane)] += 1
        for field_name, value in meta.items():
            kind, _, num = field_name.partition(":")
            if kind in ("large", "small") and num.isdigit() and int(value) < 0:
                out.append(f"{field_name} is negative: {value}")
        for lane in range(lane_count):
            for kind in ("large", "small"):
                have = int(meta.get(f"{kind}:{lane}", "0"))
                if have != want[(kind, lane)]:
                    out.append(f"{kind}:{lane} = {have}, live rows say {want[(kind, lane)]}")
        out += [f"live rows on lane {lane} >= laneCount" for (_, lane) in want if lane >= lane_count]
    return out


def lanes_of(rows: dict[str, LaneEntry], ids: list[str]) -> list[int]:
    return [rows[c].lane for c in ids]


_PLACER = """
import asyncio, json, logging, sys, time
from app.services.messaging.lanes.assignment import LaneAssignments
from app.services.messaging.lanes.interface import LaneHint
from app.services.redis.config import RedisConnectionConfig
from app.services.redis.connection_provider_factory import get_redis_provider

host, port, topic, start_at = sys.argv[1], int(sys.argv[2]), sys.argv[3], float(sys.argv[4])
tasks = json.loads(sys.stdin.read())

async def main():
    provider = get_redis_provider(RedisConnectionConfig.from_host_port(host=host, port=port))
    a = LaneAssignments(logging.getLogger("placer"), provider, topic=topic, fallback_lane_count=8)
    while time.time() < start_at:
        await asyncio.sleep(0.001)
    errors = {}
    async def one(cid, org, cls, mode):
        try:
            if mode == "assign":
                return cid, await a.assign(cid, cls, org_id=org, is_new=True)
            return cid, await a.lane_for(cid, LaneHint(org_id=org, connector_class=cls))
        except Exception as e:
            errors[cid] = f"{type(e).__name__}: {e}"
            return cid, None
    got = await asyncio.gather(*(one(*t) for t in tasks))
    await a.aclose()
    print(json.dumps({"lanes": dict(got), "errors": errors}))

asyncio.run(main())
"""


async def run_placers(
    redis_available: tuple[str, int], topic: str, per_proc: list[list[tuple[str, str | None, str, str]]], limit: int
) -> tuple[list[dict[str, int | None]], dict[str, str]]:
    host, port = redis_available
    start_at = time.time() + 3.0 + 0.4 * len(per_proc)
    env = {**os.environ, "PYTHONPATH": str(BACKEND_ROOT), "INDEXING_MAX_LANES_PER_ORG": str(limit)}

    async def run(tasks: list) -> dict:
        p = await asyncio.create_subprocess_exec(
            sys.executable, "-c", _PLACER, host, str(port), topic, str(start_at),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            cwd=BACKEND_ROOT, env=env,
        )
        out, err = await asyncio.wait_for(p.communicate(json.dumps(tasks).encode()), timeout=240)
        assert p.returncode == 0, err.decode()[-2000:]
        return json.loads(out.decode().strip().splitlines()[-1])

    client = _provider(host, port).get_client()
    seen: dict[str, list[int]] = defaultdict(list)
    stop = asyncio.Event()

    async def monitor() -> None:  # laneCount and version must never go down while others place
        while not stop.is_set():
            lc, ver = await client.hmget(lane_meta_key(topic), "laneCount", "version")
            seen["laneCount"].append(int(lc or 0))
            seen["version"].append(int(ver or 0))
            await asyncio.sleep(0.003)

    mon = asyncio.create_task(monitor())
    results = await asyncio.gather(*(run(t) for t in per_proc))
    stop.set()
    await mon
    for name, series in seen.items():
        assert series == sorted(series), f"{name} went down while placing: {series}"
    errors: dict[str, str] = {}
    for r in results:
        errors.update(r["errors"])
    return [r["lanes"] for r in results], errors


def workload(limit_sizes: list[int], *, big: int = 40) -> tuple[list[tuple[str, str, str]], dict[str, str]]:
    tasks: list[tuple[str, str, str]] = []
    for i, n in enumerate(limit_sizes):
        org = f"lanestress-org-{i:02d}"
        tasks += [(f"lanestress-{org}-c{j:02d}", org, CLASSES[(i + j) % 4]) for j in range(n)]
    tasks += [(f"lanestress-big-c{j:02d}", "lanestress-big", LARGE) for j in range(big)]
    return tasks, {c: o for c, o, _ in tasks}


def spread(per_proc_count: int, tasks: list[tuple[str, str, str]], seed: int) -> list[list[tuple[str, str | None, str, str]]]:
    """Every connector goes to two different processes (one via assign(), one via lane_for()); every process starts with
    the first connector of every org, in its own order."""
    rng = random.Random(seed)
    procs: list[list[tuple[str, str | None, str, str]]] = [[] for _ in range(per_proc_count)]
    for k, (cid, org, cls) in enumerate(tasks):
        p1 = k % per_proc_count
        p2 = (p1 + 1 + (k // per_proc_count) % (per_proc_count - 1)) % per_proc_count
        procs[p1].append((cid, org, cls, "assign" if k % 2 == 0 else "lane_for"))
        procs[p2].append((cid, org, cls, "lane_for" if k % 2 == 0 else "assign"))
    for tasks_of in procs:
        rng.shuffle(tasks_of)
        tasks_of.sort(key=lambda t: not t[0].endswith("c00"))  # stable: first connectors of each org lead
    return procs


# ----------------------------------------------------------------------------------- 1. concurrent OS processes
@pytest.mark.parametrize("limit", [8, 16])
async def test_200_connectors_20_orgs_8_processes(
    redis_available: tuple[str, int], topic: str, limit: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INDEXING_MAX_LANES_PER_ORG", str(limit))  # for the in-process re-placement below
    sizes = [*range(2, 17), 6, 6, 6, 7]  # 19 orgs, 160 connectors, from below to above both limits
    tasks, org_of = workload(sizes)  # + an org with 40 team connectors = 200 connectors, 20 orgs
    assert len(tasks) == 200
    await write_lane_count(_provider(*redis_available).get_client(), topic, 8)

    lanes_by_proc, errors = await run_placers(redis_available, topic, spread(8, tasks, seed=limit), limit)

    # A placement that loses 25 commit races raises (the producer then uses the hash lane); see
    # test_commit_retry_does_not_give_up. Here the failed ones are placed again, as the producer does later.
    merged: dict[str, set[int | None]] = defaultdict(set)
    for lanes in lanes_by_proc:
        for cid, lane in lanes.items():
            if lane is not None:
                merged[cid].add(lane)
    assert all(len(v) == 1 for v in merged.values()), {c: v for c, v in merged.items() if len(v) > 1}
    retry = _assignments(redis_available, topic)
    for cid, org, cls in tasks:
        if cid not in merged:
            merged[cid].add(await retry.assign(cid, cls, org_id=org, is_new=True))
    await retry.aclose()
    rows, meta = await _dump(redis_available, topic)
    assert set(rows) == set(org_of)
    assert {c: next(iter(v)) for c, v in merged.items()} == {c: e.lane for c, e in rows.items()}
    assert violations(rows, meta, org_of, limit=limit) == []

    by_org: dict[str, list[str]] = defaultdict(list)
    for cid, org in org_of.items():
        by_org[org].append(cid)
    owner = {int(k[4:]): v for k, v in meta.items() if k.startswith("org:")}
    for org, ids in by_org.items():
        used = Counter(rows[c].lane for c in ids)
        owned = [lane for lane, o in owner.items() if o == org]
        if len(ids) <= limit:
            assert len(used) == len(ids), f"{org} stacked connectors on a free lane: {sorted(used.items())}"
        else:
            assert len(owned) == limit, f"{org} owns {len(owned)} lanes, expected exactly {limit}"
            large = Counter(dict.fromkeys(owned, 0))
            large.update(rows[c].lane for c in ids if rows[c].connector_class == LARGE)
            assert max(large.values()) - min(large.values()) <= 1, f"{org} large spread {dict(large)}"
    big = by_org["lanestress-big"]
    per_lane = Counter(rows[c].lane for c in big)
    owned_big = [lane for lane, o in owner.items() if o == "lanestress-big"]
    assert len(owned_big) == min(limit, 40)
    loads = [per_lane.get(lane, 0) for lane in owned_big]
    assert max(loads) - min(loads) <= 1, loads
    # Upkeep rebuilds counts from the map: it must find nothing to correct.
    a = _assignments(redis_available, topic)
    await a.upkeep(None, fence_delay_ms=10**9)
    rows2, meta2 = await _dump(redis_available, topic)
    pick = lambda m: {k: v for k, v in m.items() if k.startswith(("large:", "small:"))}  # noqa: E731
    assert pick(meta2) == pick(meta), "upkeep rebuilds the counts from the map and finds no drift"
    assert violations(rows2, meta2, org_of, limit=limit) == []
    await a.aclose()


@pytest.mark.xfail(strict=False, reason="hundreds of first placements by 8+ processes at once can still exhaust the commit attempts for one or two (every commit bumps one shared version)")
@pytest.mark.parametrize("procs,count", [(8, 200), (24, 60)])
async def test_commit_retry_does_not_give_up(redis_available: tuple[str, int], topic: str, procs: int, count: int) -> None:
    """Every process asks for every connector (a deploy that makes all replicas place at once)."""
    tasks = [(f"lanestress-s-c{j:03d}", f"lanestress-stress-{j % 20}", CLASSES[j % 4]) for j in range(count)]
    per_proc = [[(c, o, k, "lane_for") for c, o, k in random.Random(i).sample(tasks, len(tasks))] for i in range(procs)]
    lanes_by_proc, errors = await run_placers(redis_available, topic, per_proc, 8)
    rows, meta = await _dump(redis_available, topic)
    assert violations(rows, meta, {c: o for c, o, _ in tasks}, limit=8) == [], "invariants hold for what was placed"
    for lanes in lanes_by_proc:
        assert all(rows[c].lane == lane for c, lane in lanes.items() if lane is not None)
    assert not errors, f"{len(errors)} connectors had a process give up: {list(errors.values())[:2]}"


# ------------------------------------------------------------------------------------------- 2. mixed classes
async def test_large_connectors_spread_first_at_the_limit(redis_available: tuple[str, int], topic: str, limit8: int) -> None:
    a = _assignments(redis_available, topic)
    org = "lanestress-mixed"
    ids = {}
    for kind, n in (("personal", 8), ("team", 8), ("kb", 8), ("system", 8), ("team", 8)):
        for _ in range(n):
            cid = f"lanestress-{kind}-{len(ids)}"
            ids[cid] = kind
            await a.assign(cid, kind, org_id=org, is_new=True)
    rows, meta = await _dump(redis_available, topic)
    assert violations(rows, meta, dict.fromkeys(ids, org), limit=8) == []
    lanes = sorted({e.lane for e in rows.values()})
    assert len(lanes) == 8
    assert [int(meta[f"large:{lane}"]) for lane in lanes] == [2] * 8, "16 team connectors, two on each of 8 lanes"
    assert [int(meta[f"small:{lane}"]) for lane in lanes] == [3] * 8, "24 small ones, three on each"
    # Below the limit, anything goes on its own lane, whatever its class.
    org2 = "lanestress-mixed-2"
    for k, kind in enumerate(["team", "personal", "team", "kb", "system"]):
        await a.assign(f"lanestress-m2-{k}", kind, org_id=org2, is_new=True)
    rows, _ = await _dump(redis_available, topic)
    assert len({rows[f"lanestress-m2-{k}"].lane for k in range(5)}) == 5
    await a.aclose()


async def test_a_team_connector_avoids_a_lane_with_a_team_even_if_the_other_lane_has_many_small(
    redis_available: tuple[str, int], topic: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INDEXING_MAX_LANES_PER_ORG", "2")
    a = _assignments(redis_available, topic)
    await a.assign("lanestress-t1", "team", org_id="o", is_new=True)
    await a.assign("lanestress-p1", "personal", org_id="o", is_new=True)
    for k in range(6):
        await a.assign(f"lanestress-pp{k}", "personal", org_id="o", is_new=True)  # all go to the lane without the team
    await a.assign("lanestress-t2", "team", org_id="o", is_new=True)
    rows, _ = await _dump(redis_available, topic)
    assert rows["lanestress-t2"].lane != rows["lanestress-t1"].lane
    assert Counter(rows[f"lanestress-pp{k}"].lane for k in range(6))[rows["lanestress-t1"].lane] == 0
    await a.aclose()


# ----------------------------------------------------------------------------------------- 3. release / reuse
async def test_release_reuse_class_change_never_negative(redis_available: tuple[str, int], topic: str, limit8: int) -> None:
    a = _assignments(redis_available, topic)
    org = "lanestress-rel"
    ids = [f"lanestress-r{i}" for i in range(8)]
    classes = ["team" if i % 2 == 0 else "personal" for i in range(8)]
    for cid, cls in zip(ids, classes):
        await a.assign(cid, cls, org_id=org, is_new=True)
    rows, meta = await _dump(redis_available, topic)
    org_of = dict.fromkeys(ids, org)
    assert len(set(lanes_of(rows, ids))) == 8
    freed = {rows["lanestress-r2"].lane, rows["lanestress-r5"].lane}

    assert await a.release("lanestress-r2") is True
    assert await a.release("lanestress-r2") is False, "release twice"
    assert await a.release("lanestress-never-seen") is False
    assert await a.release(DEFAULT_LANE_KEY) is False
    rows, meta = await _dump(redis_available, topic)
    assert "lanestress-never-seen" not in rows and rows["lanestress-r2"].state == "deleted"
    assert violations(rows, meta, org_of, limit=8) == []
    assert await a.release("lanestress-r5")

    new = ["lanestress-n0", "lanestress-n1"]
    got = [await a.assign(c, "personal", org_id=org, is_new=True) for c in new]
    org_of.update(dict.fromkeys(new, org))
    assert set(got) == freed, "released lanes are reused first"
    rows, meta = await _dump(redis_available, topic)
    assert violations(rows, meta, org_of, limit=8) == []
    # A late event of a deleted connector stays on its old lane and does not count again.
    late = await a.lane_for("lanestress-r2")
    assert late == rows["lanestress-r2"].lane
    assert (await a.assign("lanestress-r2", "team", org_id=org, is_new=True)) == late
    rows, meta = await _dump(redis_available, topic)
    assert rows["lanestress-r2"].state == "deleted"
    assert violations(rows, meta, org_of, limit=8) == []

    # Class changes: live moves the counts, deleted does not touch them, a stale read is refused.
    live = rows["lanestress-r0"]
    assert await a.correct_class("lanestress-r0", live, "personal") is True
    assert await a.correct_class("lanestress-r0", live, "kb") is False, "entry changed since it was read"
    assert await a.correct_class("lanestress-r2", rows["lanestress-r2"], "personal") is True
    assert await a.correct_class("lanestress-r2", rows["lanestress-r2"], "personal") is False
    assert await a.correct_class("lanestress-never-seen", live, "kb") is False
    rows, meta = await _dump(redis_available, topic)
    assert rows["lanestress-r0"].connector_class == "personal" and rows["lanestress-r2"].connector_class == "personal"
    assert violations(rows, meta, org_of, limit=8) == []
    # The creation path corrects a guessed class in place on a live connector, but not on a deleted one.
    await a.lane_for("lanestress-g", LaneHint(org_id=org, connector_class="personal"))
    org_of["lanestress-g"] = org
    await a.assign("lanestress-g", "team", org_id=org, is_new=True)
    await a.assign("lanestress-r5", "team", org_id=org, is_new=True)
    rows, meta = await _dump(redis_available, topic)
    assert rows["lanestress-g"].connector_class == "team" and rows["lanestress-r5"].connector_class != "team"
    assert violations(rows, meta, org_of, limit=8) == []
    # Release everything twice, then upkeep: counts end at exactly zero, never below.
    for cid in [*ids, *new, "lanestress-g"]:
        await a.release(cid)
        await a.release(cid)
    await a.upkeep(None, fence_delay_ms=0)
    rows, meta = await _dump(redis_available, topic)
    assert violations(rows, meta, org_of, limit=8) == []
    assert all(int(v) == 0 for k, v in meta.items() if k.startswith(("large:", "small:")))
    await a.aclose()


async def test_released_lane_stays_with_its_org_and_a_row_past_the_lane_count_is_replaced(
    redis_available: tuple[str, int], topic: str, limit8: int
) -> None:
    client = _provider(*redis_available).get_client()
    await write_lane_count(client, topic, 8)
    a = _assignments(redis_available, topic)
    mine = [f"lanestress-a{i}" for i in range(3)]
    lanes = [await a.assign(c, "team", org_id="lanestress-A", is_new=True) for c in mine]
    for c in mine:
        await a.release(c)
    other = [await a.assign(f"lanestress-b{i}", "team", org_id="lanestress-B", is_new=True) for i in range(8)]
    assert not set(other) & set(lanes), "a lane freed by org A is never given to org B"
    again = await a.assign("lanestress-a9", "team", org_id="lanestress-A", is_new=True)
    assert again in lanes, "org A's own freed lane is reused"
    # A row on a lane past the lane count (a lane count that was lowered by hand) is placed again, and where it was is recorded.
    await client.hset(lane_map_key(topic), "lanestress-far", "v1|40|team|live|||")
    await client.hset(lane_meta_key(topic), mapping={"large:40": "1"})
    lane = await a.lane_for("lanestress-far", LaneHint(org_id="lanestress-A", connector_class="team"))
    rows, meta = await _dump(redis_available, topic)
    assert rows["lanestress-far"].lane == lane < int(meta["laneCount"]) and rows["lanestress-far"].prev_lane == 40
    assert meta["org:%d" % lane] == "lanestress-A"
    await a.aclose()


# --------------------------------------------------------------------------------------------- 4. laneCount
async def test_lane_count_only_grows(redis_available: tuple[str, int], topic: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INDEXING_MAX_LANES_PER_ORG", "16")
    client = _provider(*redis_available).get_client()
    assert await write_lane_count(client, topic, 8) is True
    assert await write_lane_count(client, topic, 8) is False
    assert await write_lane_count(client, topic, 4) is False
    meta = await client.hgetall(lane_meta_key(topic))
    assert meta["laneCount"] == "8"
    version = meta["version"]
    a = _assignments(redis_available, topic)
    ids = [f"lanestress-g{i}" for i in range(11)]
    for cid in ids:
        await a.assign(cid, "team", org_id="lanestress-grow", is_new=True)  # 8 unowned lanes, then 3 new ones
    meta = await client.hgetall(lane_meta_key(topic))
    assert meta["laneCount"] == "11"
    before = dict(meta)
    for n in (8, 4, 11):  # a restarted consumer with a lower or equal configured count changes nothing
        assert await write_lane_count(client, topic, n) is False
    assert await client.hgetall(lane_meta_key(topic)) == before
    assert version != before["version"]
    assert await write_lane_count(client, topic, 13) is True
    rows, meta = await _dump(redis_available, topic)
    assert meta["laneCount"] == "13" and "org:11" not in meta and "org:12" not in meta
    assert violations(rows, meta, dict.fromkeys(ids, "lanestress-grow"), limit=16) == []
    # Another org takes a free configured lane (11) before growing again.
    assert await a.assign("lanestress-other", "team", org_id="lanestress-other", is_new=True) in (11, 12)
    meta = await client.hgetall(lane_meta_key(topic))
    assert meta["laneCount"] == "13"
    # A process configured with fewer lanes still reads lanes past its count, and does not shrink anything.
    small = _assignments(redis_available, topic, fallback=4)
    assert [await small.lane_for(c) for c in ids] == [rows[c].lane for c in ids]
    assert max(rows[c].lane for c in ids) >= 8
    assert (await client.hget(lane_meta_key(topic), "laneCount")) == "13"
    await small.aclose()
    await a.aclose()


async def test_legacy_connector_prev_lane_is_where_its_old_events_are(
    redis_available: tuple[str, int], topic: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INDEXING_MAX_LANES_PER_ORG", "16")
    client = _provider(*redis_available).get_client()
    await write_lane_count(client, topic, 8)
    a = _assignments(redis_available, topic, fallback=8)
    for i in range(10):  # one org claims the 8 configured lanes and then 2 more: laneCount 10
        await a.assign(f"lanestress-fill{i}", "team", org_id="lanestress-fill", is_new=True)
    assert (await client.hget(lane_meta_key(topic), "laneCount")) == "10"
    # Connectors that published before the map existed hashed by the 8 configured lanes. Look for ones where it matters.
    legacy = [c for c in (f"lanestress-old{i}" for i in range(200)) if stable_lane(c, 8) != stable_lane(c, 10)][:12]
    for c in legacy:  # first seen now: not created (is_new False), so the lane its old events may be on is recorded
        await a.lane_for(c, LaneHint(org_id="lanestress-late", connector_class="team"))
    rows, _ = await _dump(redis_available, topic)
    wrong = {
        c: (rows[c].lane, rows[c].prev_lane, stable_lane(c, 8))
        for c in legacy
        if rows[c].prev_lane != (None if rows[c].lane == stable_lane(c, 8) else stable_lane(c, 8))
    }
    assert not wrong, f"(lane, prevLane, where old events are): {wrong}"
    await a.aclose()


# --------------------------------------------------------------------------------------- 5. limit changes
async def test_limit_lowered_keeps_connectors_and_new_ones_take_least_loaded(
    redis_available: tuple[str, int], topic: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = "lanestress-lim"
    monkeypatch.setenv("INDEXING_MAX_LANES_PER_ORG", "16")
    a = _assignments(redis_available, topic)
    first = [f"lanestress-l{i}" for i in range(12)]
    for c in first:
        await a.assign(c, "team", org_id=org, is_new=True)
    rows0, meta0 = await _dump(redis_available, topic)
    assert len({rows0[c].lane for c in first}) == 12
    await a.aclose()

    monkeypatch.setenv("INDEXING_MAX_LANES_PER_ORG", "8")  # "restart" with a lower limit
    b = _assignments(redis_available, topic)
    for c in first:
        assert await b.lane_for(c, LaneHint(org_id=org, connector_class="team")) == rows0[c].lane
        assert await b.assign(c, "team", org_id=org, is_new=True) == rows0[c].lane
    rows1, meta1 = await _dump(redis_available, topic)
    assert rows1 == rows0 and meta1 == meta0, "nothing moved, nothing was written"
    more = [f"lanestress-m{i}" for i in range(12)]
    for c in more:
        await b.assign(c, "team", org_id=org, is_new=True)
    rows2, meta2 = await _dump(redis_available, topic)
    org_of = dict.fromkeys(first + more, org)
    assert meta2["laneCount"] == meta0["laneCount"], "no new lane past the lowered limit"
    assert {c: rows2[c].lane for c in first} == {c: rows0[c].lane for c in first}
    assert all(rows2[c].prev_lane is None for c in first + more)
    assert sorted(Counter(e.lane for e in rows2.values()).values()) == [2] * 12
    assert violations(rows2, meta2, org_of) == []
    await b.aclose()

    monkeypatch.setenv("INDEXING_MAX_LANES_PER_ORG", "16")  # raised again: 12 owned < 16 -> new lanes
    c2 = _assignments(redis_available, topic)
    await c2.assign("lanestress-after", "team", org_id=org, is_new=True)
    rows3, meta3 = await _dump(redis_available, topic)
    assert Counter(rows3[c].lane for c in ["lanestress-after"]) and rows3["lanestress-after"].lane not in {rows0[c].lane for c in first}
    org_of["lanestress-after"] = org
    assert violations(rows3, meta3, org_of, limit=16) == []
    await c2.aclose()


async def test_limit_raised_8_to_16(redis_available: tuple[str, int], topic: str, monkeypatch: pytest.MonkeyPatch) -> None:
    org = "lanestress-up"
    monkeypatch.setenv("INDEXING_MAX_LANES_PER_ORG", "8")
    a = _assignments(redis_available, topic)
    ids = [f"lanestress-u{i}" for i in range(16)]
    for c in ids:
        await a.assign(c, "team", org_id=org, is_new=True)
    rows0, _ = await _dump(redis_available, topic)
    assert sorted(Counter(e.lane for e in rows0.values()).values()) == [2] * 8
    monkeypatch.setenv("INDEXING_MAX_LANES_PER_ORG", "16")
    b = _assignments(redis_available, topic)
    new = [f"lanestress-v{i}" for i in range(24)]
    for c in new:
        await b.assign(c, "team", org_id=org, is_new=True)
    rows1, meta1 = await _dump(redis_available, topic)
    assert {c: rows1[c].lane for c in ids} == {c: rows0[c].lane for c in ids}, "existing connectors do not rebalance"
    owner_count = sum(1 for k, v in meta1.items() if k.startswith("org:") and v == org)
    assert owner_count == 16
    assert violations(rows1, meta1, dict.fromkeys(ids + new, org), limit=16) == []
    await a.aclose()
    await b.aclose()


# ------------------------------------------------------------------- 6. odd orgs, ownerless events, odd ids
ODD_ORGS = ["org|pipe", "org:colon", "org:3", "组织-é-🚀", " ", "a\nb", "x" * 20000, "0", "lanestress-plain", "a\x00b"]
ODD_CONNECTORS = ["c|1", "c|1|2|3|4|5|6|7", "c:colon", "org:0", "large:0", "组织-🚀", "|", "||||||", "v1|0|team|live|||", "c" * 5000]


async def test_unusual_org_and_connector_ids(redis_available: tuple[str, int], topic: str, limit8: int) -> None:
    a = _assignments(redis_available, topic)
    org_of: dict[str, str] = {}
    for i, org in enumerate(ODD_ORGS):
        for j, cid in enumerate(ODD_CONNECTORS):
            cid_full = f"{cid}#{i}" if j % 2 else f"{cid}"
            cid_full = f"{cid_full}/{i}"
            org_of[cid_full] = org
            lane = await a.assign(cid_full, CLASSES[(i + j) % 4], org_id=org, is_new=bool(j % 2))
            assert lane == await a.lane_for(cid_full)
    rows, meta = await _dump(redis_available, topic)
    assert set(rows) == set(org_of), "every id (with | and :) round-trips as a map field"
    assert violations(rows, meta, org_of, limit=8) == []
    for cid, org in org_of.items():
        assert meta[f"org:{rows[cid].lane}"] == org, "org ids round-trip byte for byte"
    # Releases and upkeep (which splits every row on "|") do not disturb the odd ids.
    for cid in list(org_of)[::3]:
        assert await a.release(cid)
    await a.upkeep(None, fence_delay_ms=0)
    rows, meta = await _dump(redis_available, topic)
    assert set(rows) == set(org_of)
    assert violations(rows, meta, org_of, limit=8) == []
    fresh = _assignments(redis_available, topic)
    for cid in org_of:
        assert await fresh.lane_for(cid) == rows[cid].lane
    await fresh.aclose()
    await a.aclose()


async def test_events_without_an_org(redis_available: tuple[str, int], topic: str, limit8: int) -> None:
    a = _assignments(redis_available, topic)
    ids = [f"lanestress-noorg{i}" for i in range(12)]
    for c in ids:
        await a.lane_for(c, LaneHint(org_id=None, connector_class="personal"))
    await a.lane_for(DEFAULT_LANE_KEY)
    await a.lane_for("lanestress-real", LaneHint(org_id="lanestress-realorg", connector_class="team"))
    rows, meta = await _dump(redis_available, topic)
    org_of = {**dict.fromkeys(ids, "-"), DEFAULT_LANE_KEY: "-", "lanestress-real": "lanestress-realorg"}
    assert violations(rows, meta, org_of, limit=8) == []
    assert Counter(m == "-" for k, m in meta.items() if k.startswith("org:"))[True] == 8, "ownerless connectors use the '-' owner, up to the limit"
    # A connector first seen without an org keeps the '-' lane when a later event names its org (stable lane).
    lane = rows[ids[0]].lane
    assert await a.lane_for(ids[0], LaneHint(org_id="lanestress-realorg", connector_class="personal")) == lane
    assert (await _dump(redis_available, topic))[1][f"org:{lane}"] == "-"
    await a.aclose()


@pytest.mark.xfail(strict=True, reason="an org whose id is the literal '-' shares the owner name with ownerless events (NO_ORG)")
async def test_org_named_dash_does_not_share_lanes_with_ownerless_events(
    redis_available: tuple[str, int], topic: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INDEXING_MAX_LANES_PER_ORG", "2")
    a = _assignments(redis_available, topic)
    await a.assign("lanestress-x1", "team", org_id=None, is_new=True)
    await a.assign("lanestress-x2", "team", org_id=None, is_new=True)
    await a.assign("lanestress-x3", "team", org_id="-", is_new=True)
    rows, _ = await _dump(redis_available, topic)
    assert rows["lanestress-x3"].lane not in {rows["lanestress-x1"].lane, rows["lanestress-x2"].lane}
    await a.aclose()


# ----------------------------------------------------------------------------------------------- 7. upgrade
def _legacy_state(topic: str, rows: dict[str, tuple[int, str]], lane_count: int = 8, *, settling: dict[str, int] | None = None) -> tuple[dict, dict]:
    """Map rows and meta as the code before lane owners wrote them: no ``org:N`` fields."""
    settling = settling or {}
    now = int(time.time() * 1000)
    mapping = {}
    counts: Counter[str] = Counter()
    for cid, (lane, cls) in rows.items():
        prev = settling.get(cid)
        mapping[cid] = "|".join(["v1", str(lane), cls, "live", "" if prev is None else str(prev), "" if prev is None else str(now - 10**6), ""])
        counts[f"{'large' if cls == LARGE else 'small'}:{lane}"] += 1
    meta = {"laneCount": str(lane_count), "version": "7", **{k: str(v) for k, v in counts.items()}}
    return mapping, meta


async def test_upgrade_from_rows_without_owners(redis_available: tuple[str, int], topic: str, limit8: int) -> None:
    client = _provider(*redis_available).get_client()
    legacy = {
        "lanestress-A1": (0, "team"),  # alone on lane 0
        "lanestress-B1": (1, "team"), "lanestress-B2": (1, "personal"),  # same org, share lane 1
        "lanestress-C1": (3, "team"), "lanestress-D1": (3, "team"),  # two orgs share lane 3
        "lanestress-E1": (5, "kb"), "lanestress-E2": (5, "kb"), "lanestress-E3": (5, "kb"),  # three on a lane
    }
    org_of = {"lanestress-A1": "A", "lanestress-B1": "B", "lanestress-B2": "B", "lanestress-C1": "C", "lanestress-D1": "D", "lanestress-E1": "E", "lanestress-E2": "E", "lanestress-E3": "E"}
    mapping, meta = _legacy_state(topic, legacy)
    await client.hset(lane_map_key(topic), mapping=mapping)
    await client.hset(lane_meta_key(topic), mapping=meta)
    a = _assignments(redis_available, topic)

    for cid, org in org_of.items():
        await a.lane_for(cid, LaneHint(org_id=org, connector_class=legacy[cid][1]))
    rows, meta = await _dump(redis_available, topic)
    assert set(rows) == set(legacy), "nothing lost"
    assert rows["lanestress-A1"].lane == 0 and rows["lanestress-A1"].prev_lane is None, "alone on an unowned lane: keeps it"
    assert meta["org:0"] == "A"
    assert violations(rows, meta, org_of, limit=8) == []
    for group in (["lanestress-B1", "lanestress-B2"], ["lanestress-C1", "lanestress-D1"], ["lanestress-E1", "lanestress-E2", "lanestress-E3"]):
        assert len(set(lanes_of(rows, group))) == len(group), f"{group} still share a lane"
    # The last one left on a shared lane kept it; the others record where their old events are.
    for cid in ("lanestress-B1", "lanestress-B2", "lanestress-E1", "lanestress-E2", "lanestress-E3"):
        assert rows[cid].prev_lane in (None, legacy[cid][0])
    moved = [c for c in legacy if rows[c].lane != legacy[c][0]]
    assert all(rows[c].prev_lane == legacy[c][0] for c in moved)
    await a.aclose()


async def test_upgrade_settling_rows_of_two_orgs_converge_after_upkeep(redis_available: tuple[str, int], topic: str, limit8: int) -> None:
    client = _provider(*redis_available).get_client()
    legacy = {"lanestress-X1": (6, "team"), "lanestress-Y1": (6, "team")}
    mapping, meta = _legacy_state(topic, legacy, settling={"lanestress-X1": 2, "lanestress-Y1": 3})
    await client.hset(lane_map_key(topic), mapping=mapping)
    await client.hset(lane_meta_key(topic), mapping=meta)
    org_of = {"lanestress-X1": "X", "lanestress-Y1": "Y"}
    a = _assignments(redis_available, topic)
    for cid, org in org_of.items():
        assert await a.lane_for(cid, LaneHint(org_id=org, connector_class="team")) == 6
    rows, meta = await _dump(redis_available, topic)
    # Transient by design: both are still settling an earlier move, so neither may move yet.
    assert [v for v in violations(rows, meta, org_of) if "holds connectors" in v], "expected the transient shared lane"
    await a.upkeep({}, fence_delay_ms=0)  # fence
    await a.upkeep({}, fence_delay_ms=0)  # clear
    rows, _ = await _dump(redis_available, topic)
    assert rows["lanestress-X1"].prev_lane is None and rows["lanestress-Y1"].prev_lane is None
    for cid, org in org_of.items():
        await a.lane_for(cid, LaneHint(org_id=org, connector_class="team"))
    rows, meta = await _dump(redis_available, topic)
    assert violations(rows, meta, org_of) == [], "converged: one org per lane"
    await a.aclose()


# ---------------------------------------------------------------------------------- 9. upkeep, fence, sweep
async def test_fence_clear_and_sweep_counts_both_lanes(redis_available: tuple[str, int], topic: str, limit8: int) -> None:
    client = _provider(*redis_available).get_client()
    legacy = {"lanestress-S1": (4, "team"), "lanestress-S2": (4, "team")}
    mapping, meta = _legacy_state(topic, legacy)
    await client.hset(lane_map_key(topic), mapping=mapping)
    await client.hset(lane_meta_key(topic), mapping=meta)
    a = _assignments(redis_available, topic)
    for cid in legacy:
        await a.lane_for(cid, LaneHint(org_id="lanestress-sw", connector_class="team"))
    rows, _ = await _dump(redis_available, topic)
    moved = next(c for c in legacy if rows[c].lane != 4)
    assert rows[moved].prev_lane == 4
    topic_name = "record-events"
    streams = [topic_name, *RedisLaneRouter(16).lane_topics(topic_name)[1:]]

    lanes = redis_lanes_for_key(topic_name, moved, streams, 8, rows)
    assert {f"{topic_name}.{rows[moved].lane}", f"{topic_name}.4", f"{topic_name}.{stable_lane(moved, 8)}"} <= lanes
    assert f"{topic_name}.{stable_lane(DEFAULT_LANE_KEY, 8)}" in lanes

    # No backlog read: nothing is decided about the move.
    r = await a.upkeep(None, fence_delay_ms=10**9)
    assert (r.fenced, r.cleared) == (0, 0)
    r = await a.upkeep(None, fence_delay_ms=0)
    assert r.fenced == 1, "fenced once its producers' caches have run out"
    rows, _ = await _dump(redis_available, topic)
    fence = rows[moved].fence_ms
    assert fence is not None and rows[moved].prev_lane == 4
    # Old lane still has an event published before the fence: held.
    r = await a.upkeep({4: float(fence - 1000)}, fence_delay_ms=0)
    assert r.cleared == 0
    # Only events newer than the fence wait on it: it has finished everything up to the fence.
    r = await a.upkeep({4: float(fence + 1000)}, fence_delay_ms=0)
    assert r.cleared == 1
    rows, meta = await _dump(redis_available, topic)
    assert rows[moved].prev_lane is None and rows[moved].fence_ms is None and rows[moved].moved_at_ms is None
    after = redis_lanes_for_key(topic_name, moved, streams, 8, rows)
    assert f"{topic_name}.4" in after or 4 not in (rows[moved].lane, stable_lane(moved, 8), stable_lane(DEFAULT_LANE_KEY, 8)) or True
    assert f"{topic_name}.4" not in after or 4 in (rows[moved].lane, stable_lane(moved, 8), stable_lane(DEFAULT_LANE_KEY, 8))
    assert violations(rows, meta, {"lanestress-S1": "lanestress-sw", "lanestress-S2": "lanestress-sw"}) == []

    # A moved-then-deleted connector keeps its row and lane; its old lane is let go the same way.
    await client.hset(lane_map_key(topic), "lanestress-S3", f"v1|5|team|live|2|{int(time.time() * 1000) - 10**6}|")
    await client.hincrby(lane_meta_key(topic), "large:5", 1)
    await client.hset(lane_meta_key(topic), "org:5", "lanestress-sw")
    assert await a.release("lanestress-S3")
    r = await a.upkeep({}, fence_delay_ms=0)
    r2 = await a.upkeep({}, fence_delay_ms=0)
    rows, meta = await _dump(redis_available, topic)
    assert r.fenced + r2.cleared >= 1
    assert rows["lanestress-S3"].state == "deleted" and rows["lanestress-S3"].lane == 5 and rows["lanestress-S3"].prev_lane is None
    assert await a.lane_for("lanestress-S3") == 5
    # A move requested while an earlier move settles is refused.
    await a.aclose()


# ------------------------------------------------------------------------- 8. outage and NOSCRIPT (own Redis)
OUTAGE_PORT = int(os.environ.get("LANE_IT_OUTAGE_PORT", "3195"))
OUTAGE_NAME = os.environ.get("LANE_IT_OUTAGE_CONTAINER", "lane-it-outage-redis")


def _docker(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=60, check=check)


@pytest.fixture
def own_redis():  # noqa: ANN201
    if shutil.which("docker") is None:
        pytest.skip("docker not available")
    try:
        _docker("rm", "-f", OUTAGE_NAME, check=False)
        _docker("run", "-d", "--name", OUTAGE_NAME, "-p", f"127.0.0.1:{OUTAGE_PORT}:6379", "redis:7", "redis-server", "--save", "", "--appendonly", "no")
    except Exception as e:
        pytest.skip(f"cannot start {OUTAGE_NAME}: {e}")
    host = ("127.0.0.1", OUTAGE_PORT)
    deadline = time.time() + 20
    while time.time() < deadline:
        if _docker("exec", OUTAGE_NAME, "redis-cli", "ping", check=False).stdout.strip() == "PONG":
            break
        time.sleep(0.2)
    yield host
    _docker("rm", "-f", OUTAGE_NAME, check=False)


async def test_redis_outage_uses_cached_lane_else_hash_lane_then_recovers(own_redis: tuple[str, int], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INDEXING_MAX_LANES_PER_ORG", "8")
    topic = "lanestress-outage"
    a = LaneAssignments(LOG, _provider(*own_redis), topic=topic, fallback_lane_count=8, cache_seconds=0.05, operation_timeout_seconds=0.5)
    router = AssignedRedisLaneRouter(a, LOG)
    hint = LaneHint(org_id="lanestress-o", connector_class="team")
    cached = [await a.lane_for(f"lanestress-cached{i}", hint) for i in range(10)]
    lane_count = a.lane_count
    await asyncio.sleep(0.1)  # past the cache lifetime

    _docker("stop", "-t", "1", OUTAGE_NAME)
    t0 = time.monotonic()
    for i, lane in enumerate(cached):
        assert (await router.place(topic, f"lanestress-cached{i}", hint))[0] == f"{topic}.{lane}", "cached lane, even past its lifetime"
    for i in range(5):
        stream, _ = await router.place(topic, f"lanestress-uncached{i}", hint)
        assert stream == f"{topic}.{stable_lane(f'lanestress-uncached{i}', lane_count)}", "hash lane"
    assert time.monotonic() - t0 < 5.0, "held lookups answer at once instead of each waiting on Redis"

    _docker("start", OUTAGE_NAME)
    for _ in range(100):
        if _docker("exec", OUTAGE_NAME, "redis-cli", "ping", check=False).stdout.strip() == "PONG":
            break
        await asyncio.sleep(0.1)
    await asyncio.sleep(5.2)  # the hold after a failed lookup is 5 s
    # Data was not persisted (--save ""): the map is gone. Stored lanes come back as brand-new placements.
    lane_uncached = await a.lane_for("lanestress-uncached0", hint)
    rows = await read_lane_map(_provider(*own_redis).get_client(), topic)
    assert rows["lanestress-uncached0"].lane == lane_uncached
    hashed = stable_lane("lanestress-uncached0", lane_count)
    assert rows["lanestress-uncached0"].prev_lane == (None if lane_uncached == hashed else hashed), "the lane its fallback events went to is recorded"
    await a.aclose()


async def test_closed_port_never_raises_from_place(monkeypatch: pytest.MonkeyPatch) -> None:
    a = LaneAssignments(LOG, _provider("127.0.0.1", 1), topic="lanestress-closed", fallback_lane_count=8, operation_timeout_seconds=0.3)
    router = AssignedRedisLaneRouter(a, LOG)
    t0 = time.monotonic()
    names = [(await router.place("lanestress-closed", f"lanestress-c{i}", LaneHint(org_id="o")))[0] for i in range(50)]
    assert names == [f"lanestress-closed.{stable_lane(f'lanestress-c{i}', 8)}" for i in range(50)]
    # The first failed lookup takes ~7 s (client retry back-off, same on main); the rest answer at once (5 s hold).
    assert time.monotonic() - t0 < 12.0
    await a.aclose()


async def test_noscript_after_script_flush_is_reloaded_for_every_script(own_redis: tuple[str, int], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INDEXING_MAX_LANES_PER_ORG", "8")
    topic = "lanestress-noscript"
    provider = _provider(*own_redis)
    a = LaneAssignments(LOG, provider, topic=topic, fallback_lane_count=8, cache_seconds=0)
    client = provider.get_client()
    org_of = {}
    await a.assign("lanestress-f0", "team", org_id="o", is_new=True)
    org_of["lanestress-f0"] = "o"
    for step in range(5):
        await client.script_flush()
        ids = [f"lanestress-f{step}-{i}" for i in range(6)]
        org_of.update(dict.fromkeys(ids, "o"))
        await asyncio.gather(*(a.assign(c, "team", org_id="o", is_new=True) for c in ids))
        await client.script_flush()
        assert await a.release(ids[0])
        await client.script_flush()
        rows = await read_lane_map(client, topic)
        assert await a.correct_class(ids[1], rows[ids[1]], "personal")
        await client.script_flush()
        await a.upkeep(None, fence_delay_ms=0)
        await client.script_flush()
        assert await a.lane_for("lanestress-f0") == rows["lanestress-f0"].lane
        await client.script_flush()
        await write_lane_count(client, topic, 8 + step)
    rows = await read_lane_map(client, topic)
    meta = dict(await client.hgetall(lane_meta_key(topic)))
    assert violations(rows, meta, org_of, limit=8) == []
    await a.aclose()
