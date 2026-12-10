"""The executor that builds a store's wire payload (protobuf messages, bulk bodies) off the event loop.

Not the record-CPU pool: that one also chunks records for minutes, so a build queued behind it would sit inside the
governed store call and read as a slow store. This module imports nothing from ``app``.
"""

import functools
from concurrent.futures import ThreadPoolExecutor


@functools.cache
def vector_wire_executor() -> ThreadPoolExecutor:
    """The process-wide two-thread pool for building store wire payloads."""
    return ThreadPoolExecutor(max_workers=2, thread_name_prefix="vector-wire")
