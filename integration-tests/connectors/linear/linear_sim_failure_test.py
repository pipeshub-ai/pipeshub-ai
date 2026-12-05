# pyright: ignore-file

"""
Linear on the simulator – rate limits, server errors and credentials
====================================================================

Faults are the simulator's own (``/_sim/linear/op-faults`` and its switches), never the core's fault file, which
simulators of one data directory share. A fault that never fired fails the test: it would prove nothing.

  TC-LINSIM-ERR-001  RATELIMITED (429 with Retry-After) on the issue listing is waited out; nothing is lost
  TC-LINSIM-ERR-002  503s on the team and issue listings are retried; nothing is lost
  TC-LINSIM-ERR-003  Linear's own rate limit (5 requests per 4 seconds) is waited out on a first sync
  TC-LINSIM-ERR-004  A revoked API key stops the sync and removes nothing; with a new key the next sync recovers
  TC-LINSIM-ERR-005  Unicode, a very long description and an empty one, and a thread of 120 comments sync intact
"""

from __future__ import annotations

import pytest
from connectors.linear.linear_sim_workspaces import API_KEY, SPARE_KEY, workspace
from connectors.linear.linear_sim_world import LinearWorld, patiently, succeeded


@pytest.mark.integration
@pytest.mark.linear_sim
@pytest.mark.asyncio(loop_scope="session")
class TestLinearSimFailures:

    async def test_tc_linsim_err_001_rate_limited_listing(self, linear_world: LinearWorld) -> None:
        w = linear_world
        await w.start(workspace(), enable=False)
        w.op_faults({"operation": "issues", "status": 429, "first_n": 2})
        assert succeeded(await w.enable())
        w.clear_op_faults()
        await w.assert_matches_source("after a first sync whose issue listing was rate limited twice")

    async def test_tc_linsim_err_002_server_errors(self, linear_world: LinearWorld) -> None:
        w = linear_world
        assert succeeded(await w.start(workspace()))
        w.ops({"op": "add_issue", "key": "after-503", "team": "ENG", "title": "Made before the 503s",
               "creator": "bob"})
        w.op_faults({"operation": "teams", "status": 503, "first_n": 1},
                    {"operation": "issues", "status": 503, "first_n": 2})
        assert succeeded(await w.sync())
        w.clear_op_faults()
        await w.assert_matches_source("after an incremental sync through 503s")

    async def test_tc_linsim_err_003_linear_rate_limit(self, linear_world: LinearWorld) -> None:
        w = linear_world
        assert succeeded(await w.start(workspace(), behaviours={"requests_per_hour": 5, "rate_window_s": 4}))
        stats = w.sim.call("GET", "/_sim/linear/stats")
        assert stats.get("rate_limited", 0) > 0, f"the allowance never ran out, so nothing was tested: {stats}"
        await w.assert_matches_source("after a first sync at 5 requests every 4 seconds")

    async def test_tc_linsim_err_004_revoked_key(self, linear_world: LinearWorld) -> None:
        w = linear_world
        assert succeeded(await w.start(workspace()))
        before = {r["externalRecordId"] for r in await w.records()}
        w.sim.call("POST", "/_sim/linear/keys/revoke", {"key": API_KEY})
        w.ops({"op": "delete_issue", "issue": "eng-4"})
        outcome = await w.sync()
        assert not succeeded(outcome), f"a sync with a revoked key ended {outcome!r}"
        kept = {r["externalRecordId"] for r in await w.records()}
        assert before <= kept, f"a refused sync removed {len(before - kept)} record(s)"
        await w.disable()
        patiently(lambda: w.client.update_connector_config(
            w.connector_id, {"auth": {"authType": "API_TOKEN", "apiToken": SPARE_KEY}}))
        assert succeeded(await w._run(lambda: w.client.toggle_sync(w.connector_id, enable=True)))
        await w.assert_matches_source("after the key was replaced")

    async def test_tc_linsim_err_005_unusual_content(self, linear_world: LinearWorld) -> None:
        w = linear_world
        long_text = "Ünïcödé ✓ 日本語 עברית " * 4000
        assert succeeded(await w.start(workspace(extra_ops=[
            {"op": "add_issue", "key": "long", "team": "ENG", "title": "x" * 255, "description": long_text,
             "creator": "bob"},
            {"op": "add_issue", "key": "empty", "team": "OPS", "title": "  spaces / slashes \\ \"quotes\"  ",
             "description": "", "creator": "bob"},
            *({"op": "add_comment", "issue": "eng-2", "user": "bob", "body": f"comment {n} 🎉"} for n in range(120)),
        ])))
        await w.assert_matches_source("with unusual titles, a long and an empty description and a long thread")
        long_record = await w.record_of(w.ext_id("issues", "long"))
        assert long_record is not None, "the issue with a long description was not synced"
