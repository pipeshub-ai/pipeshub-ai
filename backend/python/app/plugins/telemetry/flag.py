"""Master switch for the telemetry package.

``TELEMETRY_COLLECTION_FLAG`` decides whether any telemetry code runs: no
metrics middleware, no registry, no event buffer, no pusher, no gauge refresh
loops when it is off. Unset or empty falls back to the edition default in
``app.edition``, and an edition that always collects (``USAGE_DATA_ALWAYS_ON``)
does not read it at all. This is separate from the per-install ``enableMetricCollection``
consent in the KV store, which only matters once this flag is on.
"""

import os
import sys
import threading
from collections.abc import Callable

from app.edition import (
    COLLECTION_NEEDS_CONSENT,
    METRICS_CONSENT_DEFAULT,
    USAGE_DATA_ALWAYS_ON,
    USAGE_DATA_DEFAULT_ENABLED,
)

TELEMETRY_COLLECTION_FLAG = "TELEMETRY_COLLECTION_FLAG"


_ignored_flag_noticed = threading.Event()


def telemetry_enabled() -> bool:
    raw = os.getenv(TELEMETRY_COLLECTION_FLAG, "").strip()
    if USAGE_DATA_ALWAYS_ON:
        if raw and not _ignored_flag_noticed.is_set():
            _ignored_flag_noticed.set()
            sys.stderr.write(f"{TELEMETRY_COLLECTION_FLAG} is not read on this build: usage data is always collected\n")
        return True
    if not raw:
        return USAGE_DATA_DEFAULT_ENABLED
    return raw.lower() == "true"


class _Consent:
    """The admin's Data Collection switch, as the pusher last read it."""

    given = METRICS_CONSENT_DEFAULT
    # Held across a write's check and the write, and by a change of the switch: once the switch is off, no write that
    # checked it before can land after it, so a reset that follows the change leaves nothing behind.
    lock = threading.Lock()


def set_collection_consent(given: bool) -> None:  # noqa: FBT001 - the switch's one value
    with _Consent.lock:
        _Consent.given = given


def telemetry_collecting() -> bool:
    """Whether anything may be recorded right now: the deployment allows telemetry
    and, where recording waits for consent (``COLLECTION_NEEDS_CONSENT`` in
    ``app.edition``), an admin has switched Data Collection on, so the admin can
    always see and stop whatever is collected."""
    return telemetry_enabled() and (not COLLECTION_NEEDS_CONSENT or _Consent.given)


def record_if_collecting(write: Callable[[], None]) -> None:
    """Run ``write`` (one metric write) only while ``telemetry_collecting()``, atomically with a change of the switch
    where recording waits for it."""
    if not COLLECTION_NEEDS_CONSENT:
        if telemetry_enabled():
            write()
        return
    with _Consent.lock:
        if telemetry_collecting():
            write()
