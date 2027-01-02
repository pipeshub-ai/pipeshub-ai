"""The pace of the Confluence labels pass, and how long a whole pass is projected to take."""

from __future__ import annotations

from typing import Any

from app.connectors.sources.atlassian.confluence_cloud.connector import (
    V1_EXPANSION_DEFAULT_LIMIT,
)
from app.connectors.sources.atlassian.confluence_cloud.labels_pass import (
    DAY_MS,
    PAGE_LABELS_PER_ITEM_MAX,
    PAGE_LABELS_REQUEST_RESERVE,
    PAGE_LABELS_ROTATION_LIMIT,
    ApiTokenPacer,
    OAuthPacer,
    listing_points,
    pass_outlook,
)
from app.connectors.sources.atlassian.core.points_ledger import (
    HOUR_MS,
    PointsLedger,
    QuotaReading,
    ledger_key,
)
from app.utils import clock
from tests.support.in_memory_config import InMemoryConfigService

SITE = "https://acme.atlassian.net"
T0 = 480_000 * HOUR_MS  # the top of a UTC hour
GLOBAL = {"Beta-RateLimit-Policy": '"global-app-quota";q=65000;w=3600'}


def _page(labels: int) -> dict[str, Any]:
    return {"id": "1", "metadata": {"labels": {"results": [{"name": f"l{i}"} for i in range(labels)]}}}


def _ledger(config: InMemoryConfigService, reading: QuotaReading | None = None) -> PointsLedger:
    return PointsLedger(config, ledger_key("client-1", SITE, reading))


async def _spend_all(pacer: OAuthPacer, headers: dict[str, str] | None, items: list[Any]) -> int:
    requests = 0
    while await pacer.allow():
        pacer.charge(200, headers, items)
        requests += 1
        assert requests < 10_000
    return requests


class TestOAuthPacer:
    async def test_the_pass_takes_half_the_apps_points_an_hour_through_the_shared_ledger(self) -> None:
        config = InMemoryConfigService()
        with clock.use_clock(T0 + 60_000):
            pacer = OAuthPacer(config, "client-1", SITE)
            await _spend_all(pacer, GLOBAL, [_page(1)] * 50)
            await pacer.close()
            assert await _ledger(config).spent(hour=T0 // HOUR_MS) <= 65_000 // 2
            assert await _ledger(config).spent(hour=T0 // HOUR_MS) > 65_000 // 2 - PAGE_LABELS_REQUEST_RESERVE
            # Another install of the same app, in the same hour, finds the share spent.
            other = OAuthPacer(config, "client-1", "https://other.atlassian.net")
            assert await other.allow() is False

    async def test_a_listing_with_full_label_pages_never_takes_the_pass_past_its_share(self) -> None:
        full = [_page(V1_EXPANSION_DEFAULT_LIMIT)] * PAGE_LABELS_ROTATION_LIMIT
        assert listing_points(full) == PAGE_LABELS_REQUEST_RESERVE, "the reserve is the most one listing can cost"
        assert PAGE_LABELS_PER_ITEM_MAX == V1_EXPANSION_DEFAULT_LIMIT
        config = InMemoryConfigService()
        with clock.use_clock(T0 + 60_000):
            pacer = OAuthPacer(config, "client-1", SITE)
            await _spend_all(pacer, GLOBAL, full)
            await pacer.close()
        assert await _ledger(config).spent(hour=T0 // HOUR_MS) <= 65_000 // 2

    async def test_the_ledger_is_written_a_few_times_an_hour_not_once_a_request(self) -> None:
        writes: list[str] = []

        class Counting(InMemoryConfigService):
            async def compare_and_set_config(self, key: str, expected: Any, new: Any) -> bool:  # noqa: ANN401
                writes.append(key)
                return await super().compare_and_set_config(key, expected, new)

        with clock.use_clock(T0 + 60_000):
            pacer = OAuthPacer(Counting(), "client-1", SITE)
            requests = await _spend_all(pacer, GLOBAL, [_page(1)] * 50)
            await pacer.close()
        assert requests > 300 and len(writes) <= 30

    async def test_a_new_utc_hour_gives_the_pass_a_new_share(self) -> None:
        config = InMemoryConfigService()
        pacer = OAuthPacer(config, "client-1", SITE)
        with clock.use_clock(T0 + 60_000):
            await _spend_all(pacer, GLOBAL, [_page(1)] * 50)
        pacer.stopped = False
        with clock.use_clock(T0 + HOUR_MS + 60_000):
            assert await pacer.allow() is True

    async def test_the_charge_is_the_drop_in_remaining_the_server_shows(self) -> None:
        config = InMemoryConfigService()
        with clock.use_clock(T0 + 60_000):
            pacer = OAuthPacer(config, "client-1", SITE)
            assert await pacer.allow()
            pacer.charge(200, {**GLOBAL, "Beta-RateLimit": '"global-app-quota";r=10000;t=60'}, [_page(0)])
            assert await pacer.allow()
            pacer.charge(200, {**GLOBAL, "Beta-RateLimit": '"global-app-quota";r=9700;t=60'}, [_page(0)])
        assert pacer.counts.points == listing_points([_page(0)]) + 300

    async def test_the_server_saying_near_the_limit_stops_the_pass(self) -> None:
        with clock.use_clock(T0 + 60_000):
            pacer = OAuthPacer(InMemoryConfigService(), "client-1", SITE)
            assert await pacer.allow()
            pacer.charge(200, {**GLOBAL, "X-RateLimit-NearLimit": "true"}, [_page(1)])
            assert await pacer.allow() is False

    async def test_near_limit_alone_stops_the_pass_and_keeps_the_pool_it_read(self) -> None:
        """The burst headers can carry NearLimit on an answer with no points policy: it still stops the pass, and the
        empty reading does not move the pass to another pool's ledger."""
        tenant = {"RateLimit-Policy": '"conf-quota-tenant-based";q=150000;w=3600'}
        with clock.use_clock(T0 + 60_000):
            pacer = OAuthPacer(InMemoryConfigService(), "client-1", SITE)
            assert await pacer.allow()
            pacer.charge(200, tenant, [_page(0)])
            assert await pacer.allow()
            pacer.charge(200, {"X-RateLimit-NearLimit": "true"}, [_page(0)])
            assert pacer.ledger().key == ledger_key("client-1", SITE, QuotaReading.of(tenant))
            assert await pacer.allow() is False

    async def test_a_429_stops_the_pass_for_this_sync(self) -> None:
        with clock.use_clock(T0 + 60_000):
            pacer = OAuthPacer(InMemoryConfigService(), "client-1", SITE)
            assert await pacer.allow()
            pacer.charge(429, {"Retry-After": "1800"}, [])
            assert await pacer.allow() is False

    async def test_in_the_last_minutes_of_the_hour_idle_points_are_used_while_the_server_says_there_is_room(self) -> None:
        roomy = {**GLOBAL}
        tight = {**GLOBAL, "Beta-RateLimit": '"global-app-quota";r=10000;t=60'}
        for headers, past_half in ((roomy, True), (tight, False), ({}, False)):
            config = InMemoryConfigService()
            with clock.use_clock(T0 + HOUR_MS - 10 * 60_000):
                pacer = OAuthPacer(config, "client-1", SITE)
                await _spend_all(pacer, headers, [_page(1)] * 50)
                await pacer.close()
            spent = await _ledger(config, QuotaReading.of(headers)).spent(hour=T0 // HOUR_MS)
            assert (spent > 65_000 // 2) is past_half, headers

    async def test_a_tenant_pool_named_by_the_server_is_counted_under_the_site(self) -> None:
        tenant = {"RateLimit-Policy": '"conf-quota-tenant-based";q=150000;w=3600'}
        config = InMemoryConfigService()
        with clock.use_clock(T0 + 60_000):
            pacer = OAuthPacer(config, "client-1", SITE)
            await _spend_all(pacer, tenant, [_page(1)] * 50)
            await pacer.close()
        hour = T0 // HOUR_MS
        assert await _ledger(config, QuotaReading.of(tenant)).spent(hour=hour) > 65_000
        assert await _ledger(config).spent(hour=hour) <= PAGE_LABELS_REQUEST_RESERVE * 2, "only the first claim"

    async def test_points_held_and_not_spent_are_given_back(self) -> None:
        config = InMemoryConfigService()
        with clock.use_clock(T0 + 60_000):
            pacer = OAuthPacer(config, "client-1", SITE)
            assert await pacer.allow()
            pacer.charge(200, GLOBAL, [_page(0)])
            await pacer.close()
            assert await _ledger(config).spent(hour=T0 // HOUR_MS) == listing_points([_page(0)])


class TestApiTokenPacer:
    async def test_an_api_token_has_no_points_cap_and_stops_on_a_429(self) -> None:
        pacer = ApiTokenPacer()
        for _ in range(5_000):
            assert await pacer.allow()
            pacer.charge(200, {}, [_page(3)] * 50)
        pacer.charge(429, {"Retry-After": "5"}, [])
        assert await pacer.allow() is False


    async def test_an_api_token_pass_stops_when_its_time_in_the_sync_is_spent(self) -> None:
        """No quota bounds it, so the pass keeps to a fixed time in each sync, at most 15 minutes, and goes on at the
        next one."""
        now = [1_000.0]
        with clock.use_monotonic(lambda: now[0]):
            pacer = ApiTokenPacer()
            now[0] += 60
            assert await pacer.allow()
            pacer.charge(200, {}, [_page(1)] * 50)
            now[0] += 15 * 60
            assert await pacer.allow() is False
            assert pacer.stopped


class TestPassOutlook:
    def test_a_pass_projected_from_the_last_whole_pass_and_this_ones_pace(self) -> None:
        now = 100 * DAY_MS
        outlook = pass_outlook([
            # Half way after 20 days: about 40.
            {"passStartedAt": now - 20 * DAY_MS, "passPages": 500, "lastPassStartedAt": now - 60 * DAY_MS,
             "lastPassEndedAt": now - 21 * DAY_MS, "lastPassPages": 1_000},
            {"lastPassStartedAt": now - 3 * DAY_MS, "lastPassEndedAt": now - 2 * DAY_MS, "lastPassPages": 100},
        ], now)
        # Its last page was read 21 days ago, at the end of a 39-day pass; this one reaches it in 20 days, at 41 days old.
        assert round(outlook.projected_days) == 41
        assert outlook.oldest_read_at == now - 60 * DAY_MS and not outlook.never_read
        assert outlook.pages == 1_100 and outlook.fresh_pages == 600

    def test_a_short_pass_that_ended_long_ago_is_read_as_the_age_of_its_oldest_list(self) -> None:
        """What a reader sees is how old a list is: a pass of an hour that began 40 days ago, with none since, leaves
        lists 40 days old however short the pass was."""
        now = 100 * DAY_MS
        outlook = pass_outlook([{"lastPassStartedAt": now - 40 * DAY_MS, "lastPassEndedAt": now - 40 * DAY_MS + HOUR_MS,
                                 "lastPassPages": 20}], now)
        assert round(outlook.projected_days) == 40

    def test_with_no_pass_under_way_each_list_is_read_again_at_the_age_of_the_oldest(self) -> None:
        """A pass reads by creation: the pages a 20-day pass read at its start, 25 days ago, are the first the next pass
        reads, and those it read at its end are reached about 20 days in, at about the same age. Not 45."""
        now = 100 * DAY_MS
        outlook = pass_outlook([{"lastPassStartedAt": now - 25 * DAY_MS, "lastPassEndedAt": now - 5 * DAY_MS,
                                 "lastPassPages": 20}], now)
        assert round(outlook.projected_days) == 25

    def test_a_pass_slower_than_the_last_one_lets_its_unreached_lists_age_by_the_difference(self) -> None:
        """Pages not reached yet hold the last pass's reads, taken in the same order: a page is read again the last
        pass's length after it was read, plus however much slower this pass is."""
        now = 100 * DAY_MS
        outlook = pass_outlook([{"passStartedAt": now - 10 * DAY_MS, "passPages": 10, "lastPassStartedAt": now - 30 * DAY_MS,
                                 "lastPassEndedAt": now - 10 * DAY_MS, "lastPassPages": 40}], now)
        # This pass takes 40 days (10 of 40 pages in 10), the last took 20: its last page is read at 20 + 20 days old.
        assert round(outlook.projected_days) == 40

    def test_a_unit_waits_for_the_passes_of_the_units_ahead_of_it(self) -> None:
        """Units run one after another, the one whose last pass began longest ago first: lists 18 days old behind a
        20-day pass are about 38 days old when their turn comes."""
        now = 100 * DAY_MS
        outlook = pass_outlook([
            {"lastPassStartedAt": now - 18 * DAY_MS, "lastPassEndedAt": now - 1 * DAY_MS, "lastPassPages": 20},
            {"lastPassStartedAt": now - 20 * DAY_MS, "lastPassEndedAt": now, "lastPassPages": 20},
        ], now)
        assert round(outlook.projected_days) == 38

    def test_a_unit_with_no_progress_yet_was_never_read(self) -> None:
        now = 100 * DAY_MS
        outlook = pass_outlook([{"lastPassStartedAt": now - DAY_MS, "lastPassEndedAt": now, "lastPassPages": 5}, {}], now)
        assert outlook.never_read

    def test_a_first_pass_is_as_long_as_it_has_run_and_some_lists_were_never_read(self) -> None:
        now = 100 * DAY_MS
        outlook = pass_outlook([{"passStartedAt": now - 35 * DAY_MS, "passPages": 10}], now)
        assert round(outlook.projected_days) == 35 and outlook.never_read
