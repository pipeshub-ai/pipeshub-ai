"""Two processes on one real Redis: a first-index run in this process, membership changes applied by another (``REDIS_RUNTIME_TEST_URL``).

Every schedule ends with no wrong skip and every point at the membership the graph names. The last case is the negative control: a
process older than the bumps shows a wrong skip, which is why the release order exists."""
from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest

from app.services.vector_db import membership_seq as seq
from tests.support import membership_two_process as tp
from tests.support.require_service import missing

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
_real_membership_seq = seq.membership_seq


def _redis() -> tuple[str, int]:
    url = os.environ.get("REDIS_RUNTIME_TEST_URL", "")
    if not url:
        missing("REDIS_RUNTIME_TEST_URL is not set")
    host, _, port = url.rpartition(":")
    return host, int(port)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[tp.TwoProcessWorld]:
    import redis

    monkeypatch.setattr(seq, "membership_seq", _real_membership_seq)
    monkeypatch.delenv("REDIS_MODE", raising=False)
    host, port = _redis()
    w = tp.TwoProcessWorld((host, port), monkeypatch)
    yield w
    w.close()
    # the one key this world opened, and nothing else
    with redis.Redis(host=host, port=port) as r:
        r.delete(f"membership-token:{w.vrid}")


async def test_a_restoring_sync_that_fails_after_its_bump_never_lets_the_first_run_skip(world: tp.TwoProcessWorld) -> None:
    expected = await world.first_index_run()
    await world.write_points(0, 5, expected.connector_ids, delay=0)
    world.other_process([tp.Step("B"), tp.Step("A", fail_after_bump=True)])
    assert world.memberships() == {("B",)}, "the change to B was not applied"
    vdb = await world.resync(expected)
    assert vdb.writes > 0, "the first run skipped over points left at B"
    assert world.memberships() == {("A",)}


async def test_a_refused_bump_never_lets_the_first_run_skip(world: tp.TwoProcessWorld) -> None:
    expected = await world.first_index_run()
    await world.write_points(0, 5, expected.connector_ids, delay=0)
    world.other_process([tp.Step("B", refuse_bump=True), tp.Step("A", refuse_bump=True, fail_after_bump=True)])
    vdb = await world.resync(expected)
    assert vdb.writes > 0
    assert world.memberships() == {("A",)}


async def test_with_no_change_at_all_the_first_run_skips(world: tp.TwoProcessWorld) -> None:
    expected = await world.first_index_run()
    await world.write_points(0, 5, expected.connector_ids, delay=0)
    vdb = await world.resync(expected)
    assert vdb.writes == 0 and world.memberships() == {("A",)}


async def test_release_mix_a_process_with_the_skip_off_beside_a_skipper_never_skips_wrongly(world: tp.TwoProcessWorld) -> None:
    expected = await world.first_index_run()
    await world.write_points(0, 5, expected.connector_ids, delay=0)
    world.other_process([tp.Step("B", skip_on=True), tp.Step("A", skip_on=True, fail_after_bump=True)])
    vdb = await world.resync(expected, skip_on=False)
    assert vdb.writes > 0 and world.memberships() == {("A",)}


async def test_negative_control_a_process_that_never_bumps_beside_a_skipper_leaves_stale_points(world: tp.TwoProcessWorld) -> None:
    """The unsupported mix (a process older than the bumps): the change to B and back is invisible to the token, so the skip is wrong."""
    expected = await world.first_index_run()
    await world.write_points(0, 5, expected.connector_ids, delay=0)
    world.other_process([tp.Step("B", bumps_off=True), tp.Step("A", bumps_off=True, fail_after_bump=True)])
    vdb = await world.resync(expected)
    assert vdb.writes == 0 and world.memberships() == {("B",)}, "documented: a fleet with a process that does not bump must not run the skip"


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
