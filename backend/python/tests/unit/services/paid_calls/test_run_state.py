"""A run's keys live in Redis, so any replica can serve any call and finish the run."""

from __future__ import annotations

import json

import fakeredis

from app.services.paid_cache.run import FLUSH_KEYS, RunScope
from app.services.paid_calls.run_state import RedisRunScope, RunState, RunStore
from tests.support.paid_cache import MemoryResultStore

ORG, REC, REV = "org-1", "rec-1", "rev-1"
KEYS = 120


def _store(redis) -> RunStore:
    return RunStore(lambda: redis, lambda k: f"t:{k}")


async def _replica(run_store: RunStore, run_id: str) -> RedisRunScope:
    state = await run_store.load(run_id)
    assert state is not None
    return RedisRunScope(state, run_id, run_store)


async def _open(run_store: RunStore) -> str:
    await run_store.create("run-1", RunState(ORG, REC, REV, "jti-1"))
    return "run-1"


async def test_two_replicas_interleaving_one_run_close_with_one_manifest_of_all_keys() -> None:
    redis = fakeredis.FakeAsyncRedis()
    run_store = _store(redis)
    blobs = MemoryResultStore()
    run_id = await _open(run_store)
    a, b = await _replica(run_store, run_id), await _replica(run_store, run_id)
    for i in range(KEYS):
        await (a if i % 2 == 0 else b).note(blobs, f"results/k{i:03}", opens=True)
    await b.finish(blobs)

    paths = blobs.paths(ORG, REC)
    assert paths == [f"manifests/{REV}/parse.json"]                       # the open manifest was replaced by the final one
    manifest = json.loads(await blobs.get(ORG, REC, paths[0]))
    assert sorted(manifest["keys"]) == [f"results/k{i:03}" for i in range(KEYS)]
    assert "completedMs" in manifest


async def test_manifest_blob_writes_stay_within_the_in_process_baseline_plus_two() -> None:
    baseline_blobs = MemoryResultStore()
    baseline = RunScope(ORG, REC, REV, "parse")
    for i in range(KEYS):
        await baseline.note(baseline_blobs, f"results/k{i:03}", opens=True)
    await baseline.finish(baseline_blobs)
    baseline_writes = baseline_blobs.ops["replace"]
    assert baseline_writes >= KEYS // FLUSH_KEYS                           # the baseline is not trivially small

    redis = fakeredis.FakeAsyncRedis()
    run_store = _store(redis)
    blobs = MemoryResultStore()
    run_id = await _open(run_store)
    a, b = await _replica(run_store, run_id), await _replica(run_store, run_id)
    for i in range(KEYS):
        await (a if i % 2 == 0 else b).note(blobs, f"results/k{i:03}", opens=True)
    await a.finish(blobs)
    assert blobs.ops["replace"] <= baseline_writes + 2, (blobs.ops["replace"], baseline_writes)


async def test_a_crash_mid_run_keeps_the_open_manifest_and_another_replica_finishes_it() -> None:
    redis = fakeredis.FakeAsyncRedis()
    run_store = _store(redis)
    blobs = MemoryResultStore()
    run_id = await _open(run_store)
    crashed = await _replica(run_store, run_id)
    for i in range(FLUSH_KEYS + 10):
        await crashed.note(blobs, f"results/k{i:03}", opens=True)
    del crashed                                                           # the replica dies: nothing is closed
    open_path = f"manifests/{REV}/parse.open.json"
    open_keys = json.loads(await blobs.get(ORG, REC, open_path))["keys"]
    assert len(open_keys) >= FLUSH_KEYS                                   # what it paid for stays protected

    survivor = await _replica(run_store, run_id)
    await survivor.finish(blobs)
    final = json.loads(await blobs.get(ORG, REC, f"manifests/{REV}/parse.json"))
    assert len(final["keys"]) == FLUSH_KEYS + 10                          # the set survived the crash: nothing is lost


async def test_a_duplicate_key_is_one_entry_and_does_not_trigger_a_write() -> None:
    redis = fakeredis.FakeAsyncRedis()
    run_store = _store(redis)
    blobs = MemoryResultStore()
    run_id = await _open(run_store)
    scope = await _replica(run_store, run_id)
    await scope.note(blobs, "results/k1", opens=True)
    writes = blobs.ops["replace"]
    for _ in range(5):
        await scope.note(blobs, "results/k1", opens=True)
    assert blobs.ops["replace"] == writes
    assert await run_store.keys(run_id) == ["results/k1"]


async def test_a_refresh_confirmation_made_by_one_request_is_listed_by_another_requests_manifest() -> None:
    """Every endpoint request builds its own scope. A refresh's own write confirmed by one request was kept only in that
    scope, so the manifest another request (or the close) wrote did not list it, and a retry of the refresh paid again."""
    redis = fakeredis.FakeAsyncRedis()
    run_store = _store(redis)
    blobs = MemoryResultStore()
    await run_store.create("run-1", RunState(ORG, REC, REV, "jti-1", refresh=True, refresh_token="tok-1"))
    first = await _replica(run_store, "run-1")
    await first.note(blobs, "results/k-own", opens=True)
    await first.confirm_stored("results/k-own")
    del first                                                            # that request ends before any later flush
    closer = await _replica(run_store, "run-1")
    await closer.note(blobs, "results/k-other", opens=True)
    await closer.finish(blobs)
    manifest = json.loads(await blobs.get(ORG, REC, f"manifests/{REV}/parse.json"))
    assert manifest["ownKeys"] == ["results/k-own"]
    assert manifest["refreshToken"] == "tok-1"


def test_a_run_and_its_counters_outlive_the_longest_grant() -> None:
    """A record budget above the run's lifetime lost its run mid-record (410, then a requeue under a new grant): the
    grant is capped at the longest record budget, and the run state and the spend counters outlive it."""
    from app.services.paid_cache.locks import MAX_RECORD_BUDGET_S
    from app.services.paid_calls.ceilings import COUNTER_TTL_S
    from app.services.paid_calls.grant import GRANT_SLACK_SECONDS
    from app.services.paid_calls.issuer import bound_grant_claims, current_grant_ttl_s
    from app.services.paid_calls.run_state import RUN_TTL_S

    longest = MAX_RECORD_BUDGET_S + GRANT_SLACK_SECONDS
    assert RUN_TTL_S > longest and COUNTER_TTL_S > longest
    with bound_grant_claims({"rec": "r"}, record_budget_s=10 * 24 * 3600.0):
        assert current_grant_ttl_s() == longest
    with bound_grant_claims({"rec": "r"}, record_budget_s=900.0):
        assert current_grant_ttl_s() == 900.0 + GRANT_SLACK_SECONDS
