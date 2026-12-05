# pyright: ignore-file

"""
Drupal Wiki on the simulator – rate limits, server errors and listing edges
===========================================================================

The simulator's switches and faults make the wiki answer as a busy or broken one does; after each the sync must come
out right, and a failure must not take anyone's access away or hand it to someone else (sim_world.py).

  TC-DWSIM-FAIL-001  429 with Retry-After once the wiki's request budget is spent (knob throttle): the sync waits and
                     finishes, access parity
  TC-DWSIM-FAIL-002  503 on the first page listings and the first member query (transient): retried, access parity
  TC-DWSIM-FAIL-003  One space's page listing answers 503 on every try, during a full sync: the other spaces sync, the
                     failing space keeps its records and access; once the wiki recovers everything is right
  TC-DWSIM-FAIL-004  The wiki starts refusing the GraphQL member query (Drupal Wiki 8.44, graphql_mode refuse_pat):
                     protected spaces keep the access stored on the earlier run, nobody gains any
  TC-DWSIM-FAIL-005  The wiki caps a listing page at 20 (knob max_page_size) while the connector asks for 100: every
                     page of the wide and the deep space still arrives
  TC-DWSIM-FAIL-006  The token is revoked (answered 401, or as a live wiki answers it): nothing synced before is lost
                     or opened to anyone else, and the run is not recorded as a success [the live answer: strict xfail]
  TC-DWSIM-FAIL-K01  [strict xfail] The listing cap applied to a page of 100 attachments: every attachment arrives
"""

from __future__ import annotations

import pytest

from connectors.drupal_wiki.sim_world import DrupalWikiWorld, fault, op, succeeded

PAGES = r"^/api/rest/scope/api/page$"
CONNECTOR = "backend/python/app/connectors/sources/drupal_wiki/connector.py"
SHORT_ATTACHMENT_PAGE = (f"{CONNECTOR}:1354: GET /attachment answers a bare array, and the connector takes a page "
                         "shorter than the 100 it asked for as the last one; a wiki that caps the listing below 100 "
                         "(knob max_page_size) loses every attachment after the first page")
REVOKED_TOKEN_NOT_AUTH = (f"{CONNECTOR}:1877: only a 401 counts as a refused token, but Drupal Wiki answers an unknown "
                          "or revoked token with 400 or 403 and an HTML page (knob live_auth); each phase then fails "
                          "on its own, no auth notification is sent, and the run is recorded as succeeded")


def space_ids(w: DrupalWikiWorld, *names: str) -> set[int]:
    return {int(s) for s, sp in w.x["spaces"].items() if sp["name"] in names}


async def started(w: DrupalWikiWorld, *names: str, **start: object) -> set[int]:
    await w.start(enable=False, **start)
    w.include = space_ids(w, *names)
    assert len(w.include) == len(names)
    w.set_filters()
    w.oracle()
    return w.include


@pytest.mark.integration
@pytest.mark.drupal_wiki_sim
@pytest.mark.asyncio(loop_scope="session")
class TestDrupalWikiSimFailures:

    async def test_tc_dwsim_fail_001_rate_limited(self, drupal_wiki_world: DrupalWikiWorld) -> None:
        w = drupal_wiki_world
        await started(w, "Platform", "Payments", "Security",
                      knobs={"throttle": {"limit": 15, "window_s": 3, "retry_after": True, "status": 429}})
        assert succeeded(await w.enable())
        await w.assert_matches_source("under a 429 rate limit")
        throttled = sum((e.get("by_status") or {}).get("429", 0)
                        for e in w.sim.call("GET", "/_sim/calls")["endpoints"].values())
        assert throttled > 0, "the wiki never answered 429, so the test proves nothing"

    async def test_tc_dwsim_fail_002_transient_503(self, drupal_wiki_world: DrupalWikiWorld) -> None:
        w = drupal_wiki_world
        await started(w, "Platform", "Payments")
        w.faults(fault(PAGES, 503, first_n=2), fault(r"^/graphql$", 503, method="POST", first_n=1))
        assert succeeded(await w.enable())
        w.clear_faults()
        await w.assert_matches_source("after transient 503s")

    async def test_tc_dwsim_fail_003_one_space_keeps_failing(self, drupal_wiki_world: DrupalWikiWorld) -> None:
        w = drupal_wiki_world
        sid, other = sorted(await started(w, "Platform", "Payments"))
        assert succeeded(await w.enable())
        before = {r["externalRecordId"] for r in await w.records()}
        w.mutate(op("page_create", space=other, title="it-drupal-wiki page during the outage"))
        rule = fault(PAGES, 503)
        rule["match"]["query_regex"] = rf"(^|&)space={sid}(&|$)"
        w.faults(rule)
        await w.sync(full=True)
        w.clear_faults()
        after = {r["externalRecordId"] for r in await w.records()}
        lost = sorted(before - after)
        assert not lost, f"a full sync during an outage of space {sid} dropped records: {lost[:10]}"
        await w.assert_matches_source("while one space's listing fails")
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the wiki recovered")

    async def test_tc_dwsim_fail_004_graphql_refused_later(self, drupal_wiki_world: DrupalWikiWorld) -> None:
        w = drupal_wiki_world
        await started(w, "Platform", "Payments", "Protected space read through groups only")
        assert succeeded(await w.enable())
        w.oracle()
        w._granted_by_membership()  # read while the wiki still answers the member query
        w.sim.knobs({"graphql_mode": "refuse_pat"})
        w.mutate(op("page_create", space=min(w.include), title="it-drupal-wiki page while members are refused"))
        await w.sync()
        await w.assert_matches_source("after the wiki started refusing the member query")

    async def test_tc_dwsim_fail_005_listing_page_capped(self, drupal_wiki_world: DrupalWikiWorld) -> None:
        w = drupal_wiki_world
        await started(w, "Wide hierarchy", "Deep hierarchy", knobs={"max_page_size": 20})
        assert succeeded(await w.enable())
        await w.assert_matches_source("with listing pages capped at 20")

    @pytest.mark.xfail(strict=True, reason=SHORT_ATTACHMENT_PAGE)
    async def test_tc_dwsim_fail_k01_attachment_listing_capped(self, drupal_wiki_world: DrupalWikiWorld) -> None:
        w = drupal_wiki_world
        await started(w, "Exactly one full page", knobs={"max_page_size": 40})
        assert succeeded(await w.enable())
        await w.assert_matches_source("with listing pages capped at 40 (a page of 100 attachments)")

    @pytest.mark.parametrize("answer", [
        "401",
        pytest.param("live", marks=pytest.mark.xfail(strict=True, reason=REVOKED_TOKEN_NOT_AUTH)),
    ])
    async def test_tc_dwsim_fail_006_token_revoked(self, drupal_wiki_world: DrupalWikiWorld, answer: str) -> None:
        w = drupal_wiki_world
        await started(w, "Platform", "Payments", knobs={"live_auth": answer == "live"})
        assert succeeded(await w.enable())
        before = {r["externalRecordId"] for r in await w.records()}
        w.oracle()
        w._granted_by_membership()  # read while the wiki still accepts the token
        w.sim.knobs({"token_revoked": True})
        outcome = await w.sync()
        assert {r["externalRecordId"] for r in await w.records()} == before, "a refused token changed the records"
        await w.assert_matches_source("after the token was refused")
        assert not succeeded(outcome), "a sync with a revoked token reported success"
        w.sim.knobs({"token_revoked": False})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the token was accepted again")
