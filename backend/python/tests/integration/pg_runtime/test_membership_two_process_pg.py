"""The two-process schedules of ``tests/integration/coordination/test_membership_two_process.py`` with the token in PostgreSQL
(``REDIS_MODE=postgres``): the same cases, the key in ``platform.kv_entries``."""
# ruff: noqa: ANN201
from __future__ import annotations

import os

import pytest

from app.services.vector_db import membership_seq as seq
from tests.support import membership_two_process as tp

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
_real_membership_seq = seq.membership_seq


@pytest.fixture
def world(runtime, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(seq, "membership_seq", _real_membership_seq)
    monkeypatch.setenv("REDIS_MODE", "postgres")
    monkeypatch.setenv("PG_CORE_URL", os.environ["PG_RUNTIME_TEST_URL"])
    monkeypatch.setenv("PG_POOLER", "none")
    w = tp.TwoProcessWorld(None, monkeypatch)
    yield w
    w.close()


async def test_a_restoring_sync_that_fails_after_its_bump_never_lets_the_first_run_skip(world: tp.TwoProcessWorld) -> None:
    expected = await world.first_index_run()
    await world.write_points(0, 5, expected.connector_ids, delay=0)
    world.other_process([tp.Step("B"), tp.Step("A", fail_after_bump=True)])
    vdb = await world.resync(expected)
    assert vdb.writes > 0 and world.memberships() == {("A",)}


async def test_a_refused_bump_never_lets_the_first_run_skip(world: tp.TwoProcessWorld) -> None:
    expected = await world.first_index_run()
    await world.write_points(0, 5, expected.connector_ids, delay=0)
    world.other_process([tp.Step("B", refuse_bump=True), tp.Step("A", refuse_bump=True, fail_after_bump=True)])
    vdb = await world.resync(expected)
    assert vdb.writes > 0 and world.memberships() == {("A",)}


async def test_with_no_change_at_all_the_first_run_skips(world: tp.TwoProcessWorld) -> None:
    expected = await world.first_index_run()
    await world.write_points(0, 5, expected.connector_ids, delay=0)
    vdb = await world.resync(expected)
    assert vdb.writes == 0


async def test_negative_control_a_process_that_never_bumps_leaves_stale_points(world: tp.TwoProcessWorld) -> None:
    expected = await world.first_index_run()
    await world.write_points(0, 5, expected.connector_ids, delay=0)
    world.other_process([tp.Step("B", bumps_off=True), tp.Step("A", bumps_off=True, fail_after_bump=True)])
    vdb = await world.resync(expected)
    assert vdb.writes == 0 and world.memberships() == {("B",)}


async def test_process_2_changes_membership_while_process_1_is_still_writing_its_points(world: tp.TwoProcessWorld) -> None:
    """A real overlap, held by handshakes: process 1 writes two points and releases process 2, which changes them to B and pauses;
    process 1 writes four more at A and lets process 2 go on, which changes back to A (the restoring write fails after its bump).
    Process 1 must not skip, and every point must end at A."""
    expected = await world.first_index_run()
    world.start_other([tp.Step("B", pause_after=True), tp.Step("A", fail_after_bump=True)])
    await world.write_points(0, 2, expected.connector_ids)
    world.release_other()
    world.wait_stepped()
    assert world.memberships() == {("B",)}, "process 2 did not apply B to the points process 1 had written"
    await world.write_points(2, 6, expected.connector_ids)   # process 2 has changed membership and waits
    assert world.memberships() == {("A",), ("B",)}
    world.resume_other()
    world.wait_other()
    assert world.outcomes() == [None, tp.PAYLOAD_FAILURE]
    vdb = await world.resync(expected)
    assert vdb.writes > 0, "process 1 skipped although process 2 changed membership while it wrote"
    assert world.memberships() == {("A",)}


async def test_a_skip_off_writer_whose_two_fences_both_fail_does_not_complete_its_change(world: tp.TwoProcessWorld) -> None:
    """Mixed rollout: the writer runs with the skip off, its bump is refused and the refused mark cannot be written. Its change to B must
    stop before the write. With the graph then back at A, the skip-on reader that bound A sees an unchanged world and skips over points
    that are still right."""
    expected = await world.first_index_run()
    await world.write_points(0, 5, expected.connector_ids, delay=0)
    world.other_process([tp.Step("B", refuse_bump=True, mark_fails=True)])
    assert world.outcomes() == [tp.FENCE_UNAVAILABLE], "the change to B was not stopped by the unavailable fence"
    assert world.memberships() == {("A",)}, "the unfenced change B was written"
    world.set_graph("A")
    vdb = await world.resync(expected)
    assert vdb.writes == 0 and world.memberships() == {("A",)}
