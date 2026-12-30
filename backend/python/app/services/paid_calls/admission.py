"""Admission by bytes in flight: the endpoint holds each request's image in memory, so it admits by size, not count.

Measured: about 14.7 MB resident per 4 MB page. ``PAID_CALLS_MAX_INFLIGHT_BYTES`` (default 1 GiB per pod, about 69
pages) bounds the app pod's share. Past it the endpoint answers ``429`` with ``Retry-After``, and ``RemotePaidCalls``
retries within the page's own deadline, so a 240-page fan-in queues rather than fails.
"""

from __future__ import annotations

import os

DEFAULT_MAX_INFLIGHT_BYTES = 1 << 30
MAX_INFLIGHT_BYTES_ENV = "PAID_CALLS_MAX_INFLIGHT_BYTES"
#: One request larger than this is never admitted, whatever is in flight (a page image is a few MB).
MAX_REQUEST_BYTES = 64 << 20
RETRY_AFTER_SECONDS = 2


def max_inflight_bytes() -> int:
    try:
        value = int(os.environ.get(MAX_INFLIGHT_BYTES_ENV, DEFAULT_MAX_INFLIGHT_BYTES))
    except ValueError:
        return DEFAULT_MAX_INFLIGHT_BYTES
    return value if value > 0 else DEFAULT_MAX_INFLIGHT_BYTES


class BytesAdmission:
    """Not thread-safe by design: used from the event loop only (no await between check and update)."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._held = 0
        self.rejected = 0
        self.peak = 0

    @property
    def held(self) -> int:
        return self._held

    def try_acquire(self, size: int) -> bool:
        # An idle endpoint always admits one request, so a request bigger than the limit cannot starve forever.
        if size > MAX_REQUEST_BYTES or (self._held and self._held + size > self._limit):
            self.rejected += 1
            return False
        self._held += size
        self.peak = max(self.peak, self._held)
        return True

    def release(self, size: int) -> None:
        self._held = max(0, self._held - size)
