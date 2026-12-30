"""The server-side spend ceiling: provider calls (cache misses) per grant ``jti``, counted in Redis by core itself.

No issuer hint and no caller label is read: a stolen grant can spend at most the record's ceilings, for the record's org,
until ``exp``. Cache hits are free, so retries and Spot requeues that hit the cache never count. Past a ceiling the call is
refused with ``paid_ceiling`` (a counted, final answer). What the pod does with it depends on the call: an OCR call
fails the record, a table call gives that table plain text.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any, Protocol

from app.services.paid_cache import locks as lock_limits
from app.services.paid_calls.interface import PaidCeilingExceeded, TablePurpose

if TYPE_CHECKING:
    from collections.abc import Callable

#: The legitimate maximum on one page is 6: up to ``MAX_RETRY_ATTEMPTS`` + 1 = 3 sends, one resend at a larger cap and two
#: halves (a test reads the 6 from the strategy's constants). The two above cover a repeat after a lost response.
OCR_LEGITIMATE_CALLS_PER_PAGE = 6
OCR_CALLS_PER_PAGE = OCR_LEGITIMATE_CALLS_PER_PAGE + 2

#: Table spend is two record-level counters, filled by core from the calls it serves (a caller's label bounds nothing).
#: ``table_calls`` counts the misses of the eight purposes other than ``table_rows``: a table spends at most 2 (the library),
#: 3 (CSV) or 5 (Excel: 1 + 3 + 1). ``table_rows`` counts the rows carried by missed ``table_rows`` calls: under any model
#: behaviour the library carries at most 2.63 x a table's rows, and a record describes at most
#: ``max_table_rows_for_llm()`` rows. The default is 6 x that budget: a plain 3 x + 500 is below the margin of 2 over the
#: corpus (2 x 2.63 x budget), which the test refuses. The defaults are provisional; ``test_corpus_ceilings`` fails unless each is at least
#: twice what the corpus spends (``TABLE_CEILING_MARGIN``).
TABLE_CALLS_ENV = "PAID_CALLS_TABLE_CALLS_PER_RECORD"
TABLE_ROWS_ENV = "PAID_CALLS_TABLE_ROWS_PER_RECORD"
DEFAULT_TABLE_CALLS_PER_RECORD = 2500
TABLE_CEILING_MARGIN = 2

#: Counters outlive the longest grant: a record budget is capped at ``MAX_RECORD_BUDGET_S`` (the grant's ``exp`` is that
#: plus its slack), which is inside the open-manifest window by its margin. A counter that expired first would let a
#: grant still in date spend its ceiling again.
COUNTER_TTL_S = lock_limits.OPEN_MANIFEST_PROTECTS_S


def _env_int(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, default))
    except ValueError:
        return default
    return value if value > 0 else default


def table_calls_ceiling() -> int:
    return _env_int(TABLE_CALLS_ENV, DEFAULT_TABLE_CALLS_PER_RECORD)


def table_rows_ceiling() -> int:
    from app.utils.concurrency import max_table_rows_for_llm

    return _env_int(TABLE_ROWS_ENV, 6 * max_table_rows_for_llm())


class Counters(Protocol):
    async def incr(self, key: str, ttl_s: int) -> int: ...

    async def incr_by(self, key: str, amount: int, ttl_s: int) -> int: ...

    async def add_member(self, key: str, member: str, ttl_s: int) -> int:
        """Adds ``member`` to the set at ``key``; returns the set's size."""
        ...


class MemoryCounters:
    """Process-local counters (tests, and a single-replica dev run)."""

    def __init__(self) -> None:
        self._n: dict[str, int] = {}
        self._sets: dict[str, set[str]] = {}

    async def incr(self, key: str, ttl_s: int) -> int:
        return await self.incr_by(key, 1, ttl_s)

    async def incr_by(self, key: str, amount: int, ttl_s: int) -> int:
        self._n[key] = self._n.get(key, 0) + amount
        return self._n[key]

    async def add_member(self, key: str, member: str, ttl_s: int) -> int:
        members = self._sets.setdefault(key, set())
        members.add(member)
        return len(members)


#: The count and its expiry are one atomic step: with a separate EXPIRE, a failure between the two answered a retryable
#: store error, the retry counted again and found the key already set, and the counter never expired. A key found without
#: an expiry (left by such a failure before this script) gets one. The TTL is set once, so a busy grant does not keep
#: its counters alive past ``COUNTER_TTL_S`` from its first call.
_INCR_BY_WITH_TTL = """
local total = redis.call('INCRBY', KEYS[1], ARGV[1])
if redis.call('TTL', KEYS[1]) < 0 then redis.call('EXPIRE', KEYS[1], ARGV[2]) end
return total
"""
_ADD_MEMBER_WITH_TTL = """
redis.call('SADD', KEYS[1], ARGV[1])
if redis.call('TTL', KEYS[1]) < 0 then redis.call('EXPIRE', KEYS[1], ARGV[2]) end
return redis.call('SCARD', KEYS[1])
"""


class RedisCounters:
    """Counters on the fleet's Redis; ``client`` is called per use (the client of the calling event loop)."""

    def __init__(self, client: Callable[[], Any], key: Callable[[str], str]) -> None:
        self._client = client
        self._key = key

    async def incr(self, key: str, ttl_s: int) -> int:
        return await self.incr_by(key, 1, ttl_s)

    async def incr_by(self, key: str, amount: int, ttl_s: int) -> int:
        return int(await self._client().eval(_INCR_BY_WITH_TTL, 1, self._key(key), amount, ttl_s))

    async def add_member(self, key: str, member: str, ttl_s: int) -> int:
        return int(await self._client().eval(_ADD_MEMBER_WITH_TTL, 1, self._key(key), member, ttl_s))


class SpendCeilings:
    """Counts the provider calls of one grant and refuses past a ceiling."""

    def __init__(self, counters: Counters, *, max_pages: Callable[[], int]) -> None:
        self._counters = counters
        self._max_pages = max_pages

    async def charge_ocr_page(self, jti: str, page_number: int) -> None:
        """One provider call (a cache miss) on ``page_number``."""
        pages = await self._counters.add_member(f"pcc:{jti}:ocr:pages", str(page_number), COUNTER_TTL_S)
        if pages > self._max_pages():
            raise PaidCeilingExceeded("ocr_pages")
        calls = await self._counters.incr(f"pcc:{jti}:ocr:p{page_number}", COUNTER_TTL_S)
        if calls > OCR_CALLS_PER_PAGE:
            raise PaidCeilingExceeded("ocr_page_calls")

    async def charge_table(self, jti: str, purpose: TablePurpose, *, rows: int = 0) -> None:
        """One provider call (a cache miss) of ``purpose``; ``rows`` is what a ``table_rows`` call carries."""
        if purpose is TablePurpose.TABLE_ROWS:
            carried = await self._counters.incr_by(f"pcc:{jti}:t:rows", max(rows, 1), COUNTER_TTL_S)
            if carried > table_rows_ceiling():
                raise PaidCeilingExceeded("table_rows")
            return
        calls = await self._counters.incr(f"pcc:{jti}:t:calls", COUNTER_TTL_S)
        if calls > table_calls_ceiling():
            raise PaidCeilingExceeded("table_calls")
