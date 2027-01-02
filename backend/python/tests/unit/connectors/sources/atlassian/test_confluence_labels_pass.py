"""The pace of the Confluence labels pass, and how long a whole pass is projected to take."""

from __future__ import annotations

import random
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
    RotationUnit,
    listing_points,
    needs_size,
    pass_outlook,
    rotation_order,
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


def _units(*points: dict[str, Any]) -> list[RotationUnit]:
    return [RotationUnit(space_key=f"S{i}", record_type="CONFLUENCE_PAGE", point=p) for i, p in enumerate(points)]


def _simulated_oldest_read(units: list[dict[str, Any]], now: int) -> int:
    """The rotation step by step: the units in the pass's order, each page read in creation order at the pace of the
    pass under way (else its unit's last pace, or the mean last pace for a unit with none), and the oldest a list is
    when it is read again. A unit's pages past its last pass, up to its counted ``size``, take their time but were never
    read."""
    order = rotation_order([RotationUnit(u["space"], "CONFLUENCE_PAGE", u["point"]) for u in units])
    by_space = {u["space"]: u for u in units}
    pace = next((u["pace"] for u in units if "done" in u), None)
    known = [u["q"] for u in units if u["n"]]
    at, oldest = now, 0
    for unit in order:
        u = by_space[unit.space_key]
        stamps = [u["last_start"] + i * u["q"] for i in range(u["n"])]
        own = u["q"] if u["n"] else sum(known) / len(known)
        per_page = u["pace"] if "done" in u else (pace if pace is not None else own)
        for i in range(u.get("done", 0), max(u["n"], u.get("size", 0))):
            if i < u["n"]:
                oldest = max(oldest, at - stamps[i])
            at += per_page
    return oldest


class TestPassOutlook:
    """``pass_outlook`` projects the oldest a label list will be when the pass reads it again."""

    def test_a_unit_waits_for_the_passes_of_the_units_ahead_of_it(self) -> None:
        """Lists 18 days old behind a 20-day pass are about 38 days old when their turn comes."""
        now = 100 * DAY_MS
        outlook = pass_outlook(_units(
            {"lastPassStartedAt": now - 18 * DAY_MS, "lastPassEndedAt": now - 1 * DAY_MS, "lastPassPages": 20},
            {"lastPassStartedAt": now - 20 * DAY_MS, "lastPassEndedAt": now, "lastPassPages": 20},
        ), now)
        assert round(outlook.projected_days) == 38

    def test_a_unit_waits_for_the_rest_of_the_pass_under_way_ahead_of_it(self) -> None:
        now = 100 * DAY_MS
        outlook = pass_outlook(_units(
            # 10 of 30 pages in 10 days: 20 days to go.
            {"passStartedAt": now - 10 * DAY_MS, "passPages": 10, "lastPassStartedAt": now - 25 * DAY_MS,
             "lastPassEndedAt": now - 15 * DAY_MS, "lastPassPages": 30},
            {"lastPassStartedAt": now - 15 * DAY_MS, "lastPassEndedAt": now - 5 * DAY_MS, "lastPassPages": 10},
        ), now)
        assert round(outlook.projected_days) == 35

    def test_with_no_pass_under_way_each_list_is_read_again_at_the_age_of_the_oldest(self) -> None:
        """A pass reads by creation: the pages a 20-day pass read at its start, 25 days ago, are the first the next pass
        reads, and those it read at its end are reached about 20 days in, at about the same age."""
        now = 100 * DAY_MS
        outlook = pass_outlook(_units({"lastPassStartedAt": now - 25 * DAY_MS, "lastPassEndedAt": now - 5 * DAY_MS,
                                       "lastPassPages": 20}), now)
        assert round(outlook.projected_days) == 25

    def test_a_pass_slower_than_the_last_one_lets_its_unreached_lists_age_by_the_difference(self) -> None:
        now = 100 * DAY_MS
        outlook = pass_outlook(_units({"passStartedAt": now - 10 * DAY_MS, "passPages": 10,
                                       "lastPassStartedAt": now - 30 * DAY_MS, "lastPassEndedAt": now - 10 * DAY_MS,
                                       "lastPassPages": 40}), now)
        # Pages read every day against every half day last time: the last page is read again at about 39.5 days old.
        assert round(outlook.projected_days) == 40

    def test_units_behind_one_whose_rest_is_not_known_are_projected_as_a_floor(self) -> None:
        """A first pass under way, a unit not started and a pass past its last size have no known rest: the units behind
        them wait at least as long as now, so the projection is a floor, not an estimate."""
        now = 100 * DAY_MS
        behind = {"lastPassStartedAt": now - 20 * DAY_MS, "lastPassEndedAt": now - 10 * DAY_MS, "lastPassPages": 10}
        for ahead in (
            {"passStartedAt": now - 15 * DAY_MS, "passPages": 15},
            {},
            {"passStartedAt": now - 12 * DAY_MS, "passPages": 12, "lastPassStartedAt": now - 30 * DAY_MS,
             "lastPassEndedAt": now - 25 * DAY_MS, "lastPassPages": 10},
        ):
            outlook = pass_outlook(_units(ahead, behind), now)
            assert outlook.projection_floor, ahead
            assert outlook.projected_days is not None and outlook.projected_days >= 20

    def test_a_counted_unit_never_begun_holds_up_the_units_behind_it(self) -> None:
        """Counted at 20 pages and read at the last pace of the others (a page a day), a unit never begun holds lists 20
        days old behind it for 20 days."""
        now = 100 * DAY_MS
        outlook = pass_outlook(_units(
            {"sizedPages": 20},
            {"lastPassStartedAt": now - 20 * DAY_MS, "lastPassEndedAt": now - 10 * DAY_MS, "lastPassPages": 10},
        ), now)
        assert round(outlook.projected_days) == 40 and not outlook.projection_floor and outlook.never_read

    def test_a_counted_first_pass_holds_up_the_units_behind_it_for_its_rest(self) -> None:
        now = 100 * DAY_MS
        outlook = pass_outlook(_units(
            # 5 of 15 pages in 5 days: 10 days to go.
            {"passStartedAt": now - 5 * DAY_MS, "passPages": 5, "sizedPages": 15},
            {"lastPassStartedAt": now - 25 * DAY_MS, "lastPassEndedAt": now - 15 * DAY_MS, "lastPassPages": 10},
        ), now)
        assert round(outlook.projected_days) == 35 and not outlook.projection_floor

    def test_a_pass_read_past_its_count_is_a_floor_again(self) -> None:
        now = 100 * DAY_MS
        outlook = pass_outlook(_units(
            {"passStartedAt": now - 16 * DAY_MS, "passPages": 16, "sizedPages": 15},
            {"lastPassStartedAt": now - 25 * DAY_MS, "lastPassEndedAt": now - 15 * DAY_MS, "lastPassPages": 10},
        ), now)
        assert outlook.projection_floor


    def test_a_pass_at_or_past_its_last_size_is_at_least_as_old_as_it_has_run(self) -> None:
        """Its lists read this pass are read again only after its unknown rest: as old as the pass at the least."""
        now = 100 * DAY_MS
        for done in (10, 12):
            outlook = pass_outlook(_units({"passStartedAt": now - 40 * DAY_MS, "passPages": done,
                                           "lastPassStartedAt": now - 60 * DAY_MS, "lastPassEndedAt": now - 45 * DAY_MS,
                                           "lastPassPages": 10}), now)
            assert outlook.projected_days is not None and round(outlook.projected_days) == 40, done
            assert outlook.projection_floor, done

    def test_a_unit_whose_rest_is_not_known_but_is_last_leaves_the_projection_whole(self) -> None:
        now = 100 * DAY_MS
        outlook = pass_outlook(_units(
            {"lastPassStartedAt": now - 20 * DAY_MS, "lastPassEndedAt": now - 10 * DAY_MS, "lastPassPages": 10},
            {"lastPassStartedAt": now - 5 * DAY_MS, "lastPassEndedAt": now - 4 * DAY_MS, "lastPassPages": 10,
             "passStartedAt": now - 3 * DAY_MS, "passPages": 30},
        ), now)
        assert not outlook.projection_floor

    def test_the_share_of_pages_read_in_30_days_and_the_oldest_read(self) -> None:
        now = 100 * DAY_MS
        outlook = pass_outlook(_units(
            {"passStartedAt": now - 20 * DAY_MS, "passPages": 500, "lastPassStartedAt": now - 60 * DAY_MS,
             "lastPassEndedAt": now - 21 * DAY_MS, "lastPassPages": 1_000},
            {"lastPassStartedAt": now - 3 * DAY_MS, "lastPassEndedAt": now - 2 * DAY_MS, "lastPassPages": 100},
        ), now)
        assert outlook.oldest_read_at == now - 60 * DAY_MS and not outlook.never_read
        assert outlook.pages == 1_100 and outlook.fresh_pages == 600

    def test_a_first_pass_is_as_long_as_it_has_run_and_a_unit_with_no_progress_was_never_read(self) -> None:
        now = 100 * DAY_MS
        outlook = pass_outlook(_units({"passStartedAt": now - 35 * DAY_MS, "passPages": 10}), now)
        assert round(outlook.projected_days) == 35 and outlook.never_read
        assert pass_outlook(_units({"lastPassStartedAt": now - DAY_MS, "lastPassEndedAt": now, "lastPassPages": 5}, {}),
                            now).never_read

    def test_the_projection_is_the_rotation_played_out(self) -> None:
        rng = random.Random(7)
        now = 1_000 * DAY_MS
        for _ in range(300):
            units = []
            for i in range(rng.randint(1, 6)):
                n, q = rng.randint(1, 30), rng.randint(1, 5) * HOUR_MS
                last_start = now - rng.randint(0, 60) * DAY_MS - n * q
                units.append({"space": f"S{i}", "n": n, "q": q, "last_start": last_start, "point": {
                    "lastPassStartedAt": last_start, "lastPassEndedAt": last_start + n * q, "lastPassPages": n}})
                if rng.random() < 0.3:
                    # The space grew since its last pass, and a count has sized this one.
                    units[-1]["size"] = units[-1]["point"]["sizedPages"] = n + rng.randint(1, 10)
            if rng.random() < 0.3:
                # A unit never begun, sized by a count: it goes first and its pages were never read.
                size = rng.randint(1, 30)
                units.append({"space": "S9", "n": 0, "q": 0, "last_start": 0, "size": size,
                              "point": {"sizedPages": size}})
            if rng.random() < 0.6:
                u = min((x for x in units if x["n"]), key=lambda x: (x["last_start"], x["space"]))
                if u["n"] > 1:
                    u["done"], u["pace"] = rng.randint(1, u["n"] - 1), rng.randint(1, 8) * HOUR_MS
                    u["point"].update(passStartedAt=now - u["done"] * u["pace"], passPages=u["done"])
            projected = pass_outlook([RotationUnit(u["space"], "CONFLUENCE_PAGE", u["point"]) for u in units], now)
            assert projected.projected_days is not None and not projected.projection_floor
            assert abs(projected.projected_days * DAY_MS - _simulated_oldest_read(units, now)) < 1, units


class TestNeedsSize:
    """``needs_size``: which units the pass counts before it projects."""

    def test_a_unit_with_no_whole_pass_and_no_count_is_counted(self) -> None:
        assert needs_size({}) and needs_size({"passStartedAt": 1, "passPages": 3})
        assert not needs_size({"passStartedAt": 1, "passPages": 3, "sizedPages": 10, "sizings": 1})

    def test_a_pass_past_its_size_is_counted_again_once(self) -> None:
        grown = {"passStartedAt": 1, "passPages": 12, "lastPassStartedAt": 0, "lastPassEndedAt": 1, "lastPassPages": 10}
        assert needs_size(grown)
        assert needs_size({**grown, "sizedPages": 11, "sizings": 1})
        assert not needs_size({**grown, "sizedPages": 11, "sizings": 2})

    def test_a_unit_with_a_whole_pass_and_a_pass_within_it_is_not_counted(self) -> None:
        last = {"lastPassStartedAt": 0, "lastPassEndedAt": 1, "lastPassPages": 10}
        assert not needs_size(last) and not needs_size({**last, "passStartedAt": 1, "passPages": 9})
