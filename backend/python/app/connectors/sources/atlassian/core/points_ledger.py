"""The points an OAuth app's background reads spend each UTC hour, counted once for every install of the app.

Atlassian's points quota is one count an hour per OAuth app across Jira and Confluence, reset at the top of each UTC
hour, and a request past it is refused until the reset, with no partial throttling. In the default global pool
(policy ``global-app-quota``) every tenant of the app shares it; an app Atlassian moved to the per-tenant pool (a
``tenant`` policy) has one per site (https://developer.atlassian.com/cloud/confluence/rate-limiting/ and
https://developer.atlassian.com/cloud/jira/platform/rate-limiting/, both updated 2026-12-30, read 2027-01-02). So the
spend is kept in one ledger per pool (``ledger_key``), in the key-value store every connector instance, org and process
reads through ``ConfigurationService``, and changed only by compare-and-set. A store that does not answer raises: the
reads stop rather than spend blind. Any Atlassian connector of the same app that spends from it uses the same key.

The ledger is one key per client id holding ``{hour, spent}``; a swap in a new hour starts the count again, so no key is
left behind per hour (a swapped key has no TTL). A pass claims points in chunks and spends them locally, so the key is
written a few times an hour, not once a request; what a pass does not spend it gives back.

The response headers the page documents for the points quota: ``RateLimit-Policy: "<name>";q=<points>;w=<seconds>``
and ``RateLimit: "<name>";r=<remaining>;t=<seconds to reset>``, sent with a ``Beta-`` prefix until enforcement, where
``r`` appears only once more than about 80% of the quota is used. Both spellings are read: enforcement was due
2026-03-02, so the unprefixed names may be the ones sent. ``X-RateLimit-Limit`` and ``X-RateLimit-Remaining`` are the
per-second burst limits, not the quota; ``X-RateLimit-NearLimit: true`` says less than 20% remains. A response that names
no points policy is read as the global pool at ``DEFAULT_POINTS_PER_HOUR``.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import random
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from app.config.configuration_service import ConfigurationService

HOUR_MS = 60 * 60 * 1000
# The default global pool, when no response has said the app's quota.
DEFAULT_POINTS_PER_HOUR = 65_000
LEDGER_KEY_PREFIX = "/services/connectors/atlassian/pointsLedger/"
POLICY_HEADERS = ("ratelimit-policy", "beta-ratelimit-policy")
REMAINING_HEADERS = ("ratelimit", "beta-ratelimit")
NEAR_LIMIT_HEADER = "x-ratelimit-nearlimit"
GLOBAL_POLICY = "global-app-quota"
# Tries of one compare-and-set before the ledger is taken as not answering, with a growing random wait between them so a
# writer that keeps winning does not starve the others. A store failure can hide a swap that landed; a claim applied
# twice only leaves the pass less to spend.
_CAS_ATTEMPTS = 10
_CAS_BACKOFF_S = 0.02

_PARAM = re.compile(r"(?:^|;)\s*([a-z]+)\s*=\s*(\d+)")
_NAME = re.compile(r'^\s*"([^"]+)"')


def _lowered(headers: Mapping[str, str] | None) -> dict[str, str]:
    return {str(k).lower(): v for k, v in (headers or {}).items() if isinstance(v, str)}


def _param(headers: dict[str, str], names: tuple[str, ...], param: str) -> int | None:
    for name in names:
        value = headers.get(name)
        if value is None:
            continue
        for key, number in _PARAM.findall(value):
            if key == param:
                return int(number)
    return None


@dataclass(frozen=True)
class QuotaReading:
    """What one response said of the points quota: the policy's name and hourly limit (``q``; both None when the
    response names no points policy), the points left (``r``, sent only near the limit), and whether the server said
    less than 20% remains."""

    policy: str | None
    limit: int | None
    remaining: int | None
    near_limit: bool

    @staticmethod
    def of(headers: Mapping[str, str] | None) -> QuotaReading:
        lowered = _lowered(headers)
        named = next((m.group(1) for h in POLICY_HEADERS if (m := _NAME.match(lowered.get(h, "")))), None)
        return QuotaReading(
            policy=named,
            limit=_param(lowered, POLICY_HEADERS, "q"),
            remaining=_param(lowered, REMAINING_HEADERS, "r"),
            near_limit=lowered.get(NEAR_LIMIT_HEADER, "").strip().lower() == "true",
        )

    @property
    def per_tenant(self) -> bool:
        return self.policy is not None and "tenant" in self.policy


def ledger_key(client_id: str, site: str | None, reading: QuotaReading | None) -> str:
    """The ledger of the pool a request spends from: the app's (client id) in the global pool, the app's on that site in
    the per-tenant pool. No reading, or one naming no policy, is the global pool: the shared one, never a larger share."""
    tenant = reading is not None and reading.per_tenant and site
    name = f"{client_id}\n{site.strip().lower()}" if tenant else client_id
    return LEDGER_KEY_PREFIX + ("tenant/" if tenant else "app/") + hashlib.sha256(name.encode()).hexdigest()[:32]


def utc_hour(now_ms: int) -> int:
    return now_ms // HOUR_MS


class PointsLedger:
    """The points one OAuth app's labels pass has claimed in the current UTC hour, for every install of the app."""

    def __init__(self, config_service: ConfigurationService, key: str) -> None:
        self._config = config_service
        self.key = key

    async def _swap(self, change: Callable[[int], tuple[int | None, int]], hour: int) -> int:
        """Apply ``change(spent) -> (new spent or None to leave it, result)`` to ``hour``'s count; a stored count of an
        earlier hour reads as 0, and once a later hour is stored an earlier one is left alone (its points are gone).
        Raises when the store does not answer or the swap keeps losing."""
        for attempt in range(_CAS_ATTEMPTS):
            if attempt:
                await asyncio.sleep(random.uniform(0, _CAS_BACKOFF_S * attempt))
            stored = await self._config.get_config(self.key, use_cache=False, raise_on_error=True)
            current = copy.deepcopy(stored) if isinstance(stored, dict) else None
            stored_hour = current.get("hour") if current else None
            if isinstance(stored_hour, int) and stored_hour > hour:
                return 0
            spent = current.get("spent") if current and current.get("hour") == hour else 0
            spent = spent if isinstance(spent, int) and not isinstance(spent, bool) and spent >= 0 else 0
            new_spent, result = change(spent)
            if new_spent is None:
                return result
            if await self._config.compare_and_set_config(self.key, current, {"hour": hour, "spent": max(new_spent, 0)}):
                return result
        raise ConnectionError("the labels pass points ledger kept changing under this process")

    async def claim(self, points: int, cap: int, *, hour: int) -> int:
        """Claim up to ``points`` of ``hour`` without the count passing ``cap``; the points granted (0: none left)."""
        def change(spent: int) -> tuple[int | None, int]:
            granted = max(min(points, cap - spent), 0)
            return (spent + granted, granted) if granted else (None, 0)
        return await self._swap(change, hour)

    async def give_back(self, points: int, *, hour: int) -> None:
        """Return claimed points not spent. Only to the hour they were claimed in: a later hour started again at 0."""
        if points > 0:
            await self._swap(lambda spent: (spent - points, 0), hour)

    async def spent(self, *, hour: int) -> int:
        return await self._swap(lambda spent: (None, spent), hour)
