"""The points ledger every install of an Atlassian OAuth app shares, and the quota headers it reads.

Header names and meanings: https://developer.atlassian.com/cloud/confluence/rate-limiting/ and
https://developer.atlassian.com/cloud/jira/platform/rate-limiting/ (both updated 2026-12-30, read 2027-01-02).
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.connectors.sources.atlassian.core.points_ledger import (
    HOUR_MS,
    LEDGER_KEY_PREFIX,
    PointsLedger,
    QuotaReading,
    ledger_key,
)
from tests.support.in_memory_config import InMemoryConfigService


class _Interleaving(InMemoryConfigService):
    """Every read yields, so two claimers' read-then-swap steps interleave as two processes' would."""

    async def get_config(self, key: str, default: Any = None, use_cache: bool = True, **kw: Any) -> Any:  # noqa: ANN401
        value = await super().get_config(key, default, use_cache, **kw)
        await asyncio.sleep(0)
        return value


class _Down(InMemoryConfigService):
    async def get_config(self, *_: Any, **__: Any) -> Any:  # noqa: ANN401
        raise ConnectionError("store down")


HOUR = 480_000


class TestTheLedger:
    async def test_two_concurrent_claimers_never_together_pass_the_cap(self) -> None:
        config = _Interleaving()

        async def claimer() -> list[int]:
            ledger = PointsLedger(config, "k")
            return [await ledger.claim(700, 5_000, hour=HOUR) for _ in range(10)]
        first, second = await asyncio.gather(claimer(), claimer())
        assert sum(first) + sum(second) == 5_000 and first and second
        assert await PointsLedger(config, "k").spent(hour=HOUR) == 5_000

    async def test_a_new_utc_hour_starts_the_count_again_in_the_same_key(self) -> None:
        config = InMemoryConfigService()
        ledger = PointsLedger(config, "k")
        assert await ledger.claim(5_000, 5_000, hour=HOUR) == 5_000
        assert await ledger.claim(1, 5_000, hour=HOUR) == 0
        assert await ledger.claim(300, 5_000, hour=HOUR + 1) == 300
        assert config.values == {"k": {"hour": HOUR + 1, "spent": 300}}, "one key, no key per hour"

    async def test_a_claim_grants_what_is_left_under_the_cap_and_unspent_points_come_back(self) -> None:
        ledger = PointsLedger(InMemoryConfigService(), "k")
        assert await ledger.claim(4_000, 5_000, hour=HOUR) == 4_000
        assert await ledger.claim(4_000, 5_000, hour=HOUR) == 1_000
        await ledger.give_back(1_500, hour=HOUR)
        assert await ledger.spent(hour=HOUR) == 3_500
        await ledger.give_back(1_000, hour=HOUR - 1)
        assert await ledger.spent(hour=HOUR) == 3_500, "points of an hour gone are not given to this one"

    async def test_a_store_that_does_not_answer_raises_rather_than_grant(self) -> None:
        with pytest.raises(ConnectionError):
            await PointsLedger(_Down(), "k").claim(100, 5_000, hour=HOUR)


GLOBAL = {"Beta-RateLimit-Policy": '"global-app-quota";q=65000;w=3600'}
TENANT = {"RateLimit-Policy": '"conf-quota-tenant-based";q=150000;w=3600', "RateLimit": '"conf-quota-tenant-based";r=20000;t=60'}


class TestTheHeaders:
    @pytest.mark.parametrize(("headers", "reading"), [
        pytest.param(GLOBAL, QuotaReading("global-app-quota", 65_000, None, False), id="beta-global"),
        pytest.param({"ratelimit-policy": '"global-app-quota";q=65000;w=3600', "ratelimit": '"global-app-quota";r=9000;t=30',
                      "X-RateLimit-NearLimit": "true"}, QuotaReading("global-app-quota", 65_000, 9_000, True), id="enforced"),
        pytest.param(TENANT, QuotaReading("conf-quota-tenant-based", 150_000, 20_000, False), id="tenant"),
        pytest.param({"X-RateLimit-Limit": "40000", "X-RateLimit-Remaining": "12"}, QuotaReading(None, None, None, False),
                     id="burst-headers-are-not-the-quota"),
        pytest.param({}, QuotaReading(None, None, None, False), id="none"),
    ])
    def test_a_reading(self, headers: dict[str, str], reading: QuotaReading) -> None:
        assert QuotaReading.of(headers) == reading

    def test_the_key_is_the_apps_in_the_global_pool_and_the_apps_on_the_site_in_a_tenant_pool(self) -> None:
        site = "https://acme.atlassian.net"
        global_key = ledger_key("client-1", site, QuotaReading.of(GLOBAL))
        assert global_key == ledger_key("client-1", "https://other.atlassian.net", QuotaReading.of(GLOBAL))
        assert global_key == ledger_key("client-1", site, None) == ledger_key("client-1", site, QuotaReading.of({})), \
            "no header: the global pool"
        assert global_key != ledger_key("client-2", site, QuotaReading.of(GLOBAL))
        tenant = ledger_key("client-1", site, QuotaReading.of(TENANT))
        assert tenant != global_key
        assert tenant == ledger_key("client-1", "https://ACME.atlassian.net ", QuotaReading.of(TENANT))
        assert tenant != ledger_key("client-1", "https://other.atlassian.net", QuotaReading.of(TENANT))
        assert global_key.startswith(LEDGER_KEY_PREFIX + "app/") and tenant.startswith(LEDGER_KEY_PREFIX + "tenant/")
        assert "client-1" not in global_key + tenant

    def test_an_hour_is_a_utc_hour(self) -> None:
        assert HOUR_MS == 3_600_000
