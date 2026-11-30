"""T-give-up: a record whose source refuses every send ends FAILED after the allowance, with the sweep re-sending it each time its wait ends.

``retryNotBefore`` is the rate-limit handler's own state: it reads it to carry a run of waits on and to end the run after the allowance (``plan_deferral``). The sweep must
not write it: a sweep that cleared it on every re-send started a new run each time, and a record whose source kept refusing was re-sent for ever. The sweep's claim clears
only ``deferralPending`` (its own flag, the key of its seek of waits that have ended). The loop here is the two of them, on a clock the test moves.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.indexing_main import _republish_stranded_records
from app.modules.indexing.rate_limit_deferral import deferral_updates, plan_deferral
from tests.support.fake_record_graph import FakeRecordGraph

HOUR_MS = 3_600_000
ALLOWANCE_S = 24 * 3600


async def _loop(monkeypatch: pytest.MonkeyPatch, *, sweep_clears_the_wait: bool) -> tuple[str, int]:
    """Run until the record fails or ten days pass; (final status, sends the sweep made)."""
    monkeypatch.setenv("STRANDED_RECORD_REPUBLISH_AFTER_SECONDS", "3600")
    monkeypatch.setenv("STRANDED_SWEEP_LEGACY_WALK", "false")
    clock = {"now": 1_800_000_000_000}
    graph = FakeRecordGraph()
    graph.add_queued("r1", "c1", clock["now"] - 3 * HOUR_MS, updatedAtTimestamp=clock["now"] - 3 * HOUR_MS)
    graph.records["r1"]["queuedAtTimestamp"] = clock["now"]
    sends = 0

    async def run_coordination(coro):  # noqa: ANN001, ANN202
        return await coro

    if sweep_clears_the_wait:                       # the negative control: the claim of r3 of the design, which this test exists to fail
        real = graph.update_node_fields_if_match

        async def clearing(key, collection, updates, expected, *a, **k):  # noqa: ANN001, ANN002, ANN003, ANN202
            if "deferralPending" in updates:
                updates = {**updates, "retryNotBefore": None, "rateLimitedSince": None}
            return await real(key, collection, updates, expected, *a, **k)

        graph.update_node_fields_if_match = clearing  # type: ignore[method-assign]

    def defer(now: int) -> bool:
        """The handler's refusal of a send: put the record back with a wait, or fail it when the run of waits has gone on too long."""
        record = graph.records["r1"]
        plan = plan_deferral(record, 1800, now_ms=now, max_total_seconds=ALLOWANCE_S)
        if plan.give_up:
            record["indexingStatus"] = "FAILED"
            return False
        record.update(deferral_updates(plan, reason="rate limited", record=record, now_ms=now))
        return True

    assert defer(clock["now"])
    end = clock["now"] + 10 * 24 * HOUR_MS
    with patch("app.indexing_main.get_epoch_timestamp_in_ms", lambda: clock["now"]):
        while clock["now"] < end and graph.records["r1"]["indexingStatus"] != "FAILED":
            clock["now"] += 20 * 60_000
            producer = AsyncMock()
            await _republish_stranded_records(
                graph_provider=graph, logger=MagicMock(), producer=producer, run_coordination=run_coordination, concurrency_manager=None, page_size=10, org_id="org-1",
            )
            if producer.send_event.await_count:
                sends += producer.send_event.await_count
                defer(clock["now"])                  # the consumer picks the event up, calls the source, which refuses again
    return graph.records["r1"]["indexingStatus"], sends


@pytest.mark.asyncio
async def test_a_record_the_source_keeps_refusing_ends_failed_after_the_allowance(monkeypatch: pytest.MonkeyPatch) -> None:
    status, sends = await _loop(monkeypatch, sweep_clears_the_wait=False)
    assert status == "FAILED", f"still {status} after ten days and {sends} sends: the run of waits never ended"
    assert 2 <= sends <= 60                       # re-sent each time its wait ended (a wait is at least thirty minutes), and no more


@pytest.mark.asyncio
async def test_a_sweep_that_cleared_the_wait_on_each_resend_would_never_let_it_end(monkeypatch: pytest.MonkeyPatch) -> None:
    status, _sends = await _loop(monkeypatch, sweep_clears_the_wait=True)
    assert status != "FAILED"
