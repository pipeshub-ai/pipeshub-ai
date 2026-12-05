# pyright: ignore-file

"""
Zendesk on the simulator – a sync that cannot read is not a success, and removes nothing
========================================================================================

A sync whose reads were refused or kept failing must not end "succeeded", and must leave behind what it could not
re-read: no record goes and nobody loses access. Once Zendesk answers again, the next sync must match it. A sync that
meets a limit it can wait out (429 with Retry-After) or a fault that clears must end matching Zendesk. Every injected
fault must fire, or the test proves nothing.

  TC-ZDSIM-FAIL-001  Every token revoked and nothing to refresh it with: the sync fails and changes nothing; with
                     the token working again, the next sync brings the changes made meanwhile
  TC-ZDSIM-FAIL-002  The token belongs to an agent, not an admin: the sync fails and stores nothing
  TC-ZDSIM-FAIL-003  The incremental export limit (429 with Retry-After, three requests per six seconds, pages of
                     one): the sync waits and ends matching Zendesk
  TC-ZDSIM-FAIL-004  The ticket export keeps answering 503: the sync keeps every record and grant; once it answers,
                     the next sync brings the changes
  TC-ZDSIM-FAIL-008  A sync whose ticket export keeps failing does not report success [strict xfail: it ends
                     'succeeded' with a warning notification]
  TC-ZDSIM-FAIL-005  One 503 on the group list, one dropped connection on group memberships and a throttled export
                     on the first sync: whatever that sync reports, the next one matches Zendesk
  TC-ZDSIM-FAIL-006  A cursor Zendesk never issued in the middle of the ticket export (400 InvalidCursor): nothing is
                     removed, and the next sync matches
  TC-ZDSIM-FAIL-007  An account with no Help Center (its API answers 404): tickets still sync and match
"""

import pytest
from connectors.zendesk.sim_instances import desk, small
from connectors.zendesk.sim_world import _connector_indexing_models_configured  # noqa: F401 - fixture
from connectors.zendesk.sim_world import ZendeskWorld, fault, succeeded
from helper.oauth_token_helper import inject_access_token

TICKET_EXPORT = r"^/api/v2/incremental/tickets"
EXPORT_FAILURE_SUCCEEDS = (
    "A sync whose incremental ticket export keeps failing ends 'succeeded': the connector stops reading tickets "
    "(connector.py _sync_tickets, 'Zendesk incremental_tickets failed'), keeps its sync point, sends a warning "
    "notification and returns normally from run_sync, so the connector shows a successful sync while no ticket change "
    "since the last one is in PipesHub."
)
# More failures than the connector's retries for every request a run makes, so Zendesk never stops refusing.
KEEPS_FAILING = 500


@pytest.mark.integration
@pytest.mark.zendesk_sim
@pytest.mark.asyncio(loop_scope="session")
class TestZendeskSimFailure:

    async def test_tc_zdsim_fail_001_revoked_token(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        assert succeeded(await w.start(desk()))
        before = await w.holdings()
        w.sim.call("POST", "/_sim/zendesk/tokens/revoke")
        w.sim.call("POST", "/_sim/zendesk/refresh/revoke")
        w.ops({"op": "update_ticket", "ticket": "t_support", "group": "billing"},
              {"op": "delete_ticket", "ticket": "t_closed"})
        outcome = await w.sync()
        assert not succeeded(outcome), "a sync whose every Zendesk read was refused (401) reported success"
        await w.assert_holdings_kept(before, "after a sync with a revoked token")
        # A new token for the same admin, as a new sign-in would give.
        fresh = w.sim.call("POST", "/_sim/zendesk/tokens", {"user": "admin", "scope": "read"})["access_token"]
        await w.disable()
        inject_access_token(w.connector_id, fresh)
        assert succeeded(await w.enable())
        await w.assert_matches_source("after a new token")

    async def test_tc_zdsim_fail_002_token_of_an_agent(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        account = desk()
        account["oauth"]["user"] = "sam"
        outcome = await w.start(account)
        assert not succeeded(outcome), f"a sync signed in as an agent, not an admin, reported {outcome}"
        assert not await w.records(), "a sync signed in as an agent stored records"

    async def test_tc_zdsim_fail_003_export_rate_limit(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        assert succeeded(await w.start(small(), behaviours={"incremental_rate_limit_per_min": 3, "quota_window_s": 6,
                                                            "incremental_page_size": 1}))
        stats = w.sim.call("GET", "/_sim/zendesk/stats")
        assert stats["rate_limited"] > 0, f"the export limit was never reached, so the test proves nothing: {stats}"
        await w.assert_matches_source("after a sync throttled by the export limit")

    async def test_tc_zdsim_fail_004_ticket_export_keeps_failing(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        assert succeeded(await w.start(desk()))
        before = await w.holdings()
        w.ops({"op": "delete_ticket", "ticket": "t_closed"},
              {"op": "update_ticket", "ticket": "t_billing", "subject": "Billing ticket (escalated)"},
              {"op": "add_ticket", "key": "t_late", "subject": "Filed during the outage", "requester": "nora",
               "group": "billing"})
        w.sim.set_faults(fault(TICKET_EXPORT, 503, max_times=KEEPS_FAILING))
        await w.sync()
        fired = w.sim.faults_fired()
        w.sim.clear_faults()
        assert fired, "the ticket export was never faulted, so the test proves nothing"
        await w.assert_holdings_kept(before, "after a sync whose ticket export kept failing")
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the ticket export answered again")

    @pytest.mark.xfail(strict=True, reason=EXPORT_FAILURE_SUCCEEDS)
    async def test_tc_zdsim_fail_008_failed_export_is_not_a_success(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        assert succeeded(await w.start(small()))
        w.sim.set_faults(fault(TICKET_EXPORT, 503, max_times=KEEPS_FAILING))
        outcome = await w.sync()
        fired = w.sim.faults_fired()
        w.sim.clear_faults()
        assert fired, "the ticket export was never faulted, so the test proves nothing"
        assert not succeeded(outcome), "a sync whose ticket export kept failing (503) reported success"

    async def test_tc_zdsim_fail_005_transient_faults(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        await w.start(small(), enable=False)
        w.sim.set_faults(
            {"match": {"path_regex": TICKET_EXPORT}, "trigger": {"max_times": 1},
             "effect": {"type": "rate_limit", "capacity": 1, "refill_per_s": 1}},
            fault(r"^/api/v2/groups", 503, max_times=1),
            {"match": {"path_regex": r"^/api/v2/group_memberships"}, "trigger": {"max_times": 1},
             "effect": {"type": "reset"}})
        outcome = await w.enable()
        fired = w.sim.faults_fired()
        w.sim.clear_faults()
        assert fired, "no fault fired, so the test proves nothing"
        if not succeeded(outcome):
            assert succeeded(await w.sync()), "the sync after the faults cleared did not succeed"
        await w.assert_matches_source(f"after a first sync that met transient faults ({outcome})")

    async def test_tc_zdsim_fail_006_bad_export_cursor(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        assert succeeded(await w.start(desk(), behaviours={"incremental_page_size": 2}))
        before = await w.holdings()
        w.ops(*[{"op": "update_ticket", "ticket": t, "priority": "urgent"}
                for t in ("t_support", "t_billing", "t_secret", "t_assigned", "t_cc")])
        w.sim.set_faults({"match": {"path_regex": TICKET_EXPORT}, "trigger": {"max_times": 1},
                          "effect": {"type": "shape", "ops": [{"path": "after_cursor", "value": "garbage"}]}})
        await w.sync()
        stats = w.sim.call("GET", "/_sim/zendesk/stats")
        w.sim.clear_faults()
        assert stats["statuses"].get("400", 0) >= 1, f"the bad cursor was never sent back: {stats['statuses']}"
        await w.assert_holdings_kept(before, "after a sync that met a cursor Zendesk never issued")
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the sync that followed the bad cursor")

    async def test_tc_zdsim_fail_007_no_help_center(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        account = desk()
        account["plan"] = {"help_center": False}
        outcome = await w.start(account)
        await w.assert_matches_source(f"an account with no Help Center (sync {outcome})")
