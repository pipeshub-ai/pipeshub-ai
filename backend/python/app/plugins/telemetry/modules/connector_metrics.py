"""Connector current-state metrics, refreshed from the graph DB on a tick
(see connectors_main).
"""

import threading
import time

from app.plugins.telemetry.backend import METRICS_BACKEND, GaugeHandle

# Gauge is current state, so clearing + re-setting each refresh (to drop removed
# connectors) is correct.
CONNECTOR_ACTIVE = METRICS_BACKEND.gauge(
    "pipeshub_connector_active",
    "Number of active connector instances by connector type",
    ["connector", "domain"],
)


def set_connector_active(counts: dict) -> None:
    """Replace the connector_active series with the current per-type counts.

    ``counts`` keys may be a plain ``connector`` string (domain reported as
    ``"unknown"``) or a ``(connector, domain)`` tuple when the org email-domain
    is known, so dashboards can exclude internal (PipesHub) orgs.
    """
    CONNECTOR_ACTIVE.clear()
    for key, count in counts.items():
        if isinstance(key, tuple):
            connector, domain = (key[0] or "unknown"), (key[1] or "unknown")
        else:
            connector, domain = (key or "unknown"), "unknown"
        CONNECTOR_ACTIVE.set(connector, domain, value=count)


# ``pipeshub.usage.records`` of the usage contract. Counts arrive one org at a time, so the last count of each org
# is kept and the series are rebuilt from them: an org past the cap is added into ``other`` rather than given a
# series of its own, and an org not counted again for a day (deleted, or the count switched off) drops out.
RECORDS = METRICS_BACKEND.gauge(
    "pipeshub_usage_records",
    "Records the install holds, by connector type and indexing status",
    ["connector_type", "indexing_status", "org"],
)
# Which connectors each org has configured and how they are doing, from the same per-org snapshot and with the same
# org cap: type and one of four statuses (disabled, syncing, failing, healthy), never a connector's name or settings.
ORG_CONNECTORS = METRICS_BACKEND.gauge(
    "pipeshub_org_connectors",
    "Connector instances an org has configured, by connector type and status (disabled, syncing, failing, healthy)",
    ["connector_type", "status", "org"],
)
OTHER = "other"
MAX_ORGS = 500
STALE_AFTER_SECONDS = 24 * 60 * 60

_Counts = dict[tuple[str, str], int]
_records: dict[str, tuple[float, _Counts, _Counts]] = {}
_records_lock = threading.Lock()


def _rebuild(gauge: GaugeHandle, by_org: dict[str, _Counts]) -> None:
    series: dict[tuple[str, str, str], int] = {}
    # sorted: which orgs keep their own series must not depend on arrival order
    for index, org in enumerate(sorted(by_org)):
        label = org if index < MAX_ORGS else OTHER
        for (first, second), count in by_org[org].items():
            key = (first, second, label)
            series[key] = series.get(key, 0) + count
    gauge.clear()
    for key, count in series.items():
        gauge.set(*key, value=count)


def set_records(org_id: str, counts: dict, *, complete: bool = True, connectors: dict | None = None) -> None:
    """Replace one org's record counts (``(connector type, indexing status) -> count``) and connector counts
    (``(connector type, status) -> instances``), and rebuild both gauges.

    A count that is not ``complete`` is still the best known, so it is shown like any other.
    """
    now = time.monotonic()
    with _records_lock:
        _records[org_id] = (
            now,
            {(str(c), str(s)): int(n) for (c, s), n in counts.items()},
            {(str(c), str(s)): int(n) for (c, s), n in (connectors or {}).items()},
        )
        for stale in [org for org, (seen, _r, _c) in _records.items() if now - seen > STALE_AFTER_SECONDS]:
            del _records[stale]
        _rebuild(RECORDS, {org: records for org, (_s, records, _c) in _records.items()})
        _rebuild(ORG_CONNECTORS, {org: instances for org, (_s, _r, instances) in _records.items()})


def forget_records() -> None:
    """Drop every org's kept count. For tests."""
    with _records_lock:
        _records.clear()
        RECORDS.clear()
        ORG_CONNECTORS.clear()


# The boot resume of connectors after a restart (app/connectors/core/sync/resume_claim.py).
BOOT_RESUME_PENDING = METRICS_BACKEND.gauge(
    "pipeshub_connector_boot_resume_pending", "Connectors the boot resume has not finished, by state", ["state"]
)
BOOT_RESUME_OLDEST = METRICS_BACKEND.gauge(
    "pipeshub_connector_boot_resume_oldest_pending_seconds", "Age of the oldest connector the boot resume has not finished", []
)
BOOT_RESUME_UNCLAIMED = METRICS_BACKEND.gauge(
    "pipeshub_connector_boot_resume_unclaimed", "1 when CONNECTOR_RESUME_WITHOUT_CLAIM is in force", []
)
BOOT_RESUME_TAKEN_OVER = METRICS_BACKEND.counter(
    "pipeshub_connector_boot_resume_taken_over_total", "Resumes taken over from a holder that stalled or died", []
)
BOOT_RESUME_CLOCK_SKEW = METRICS_BACKEND.gauge(
    "pipeshub_connector_boot_resume_clock_skew_seconds", "This pod's clock minus the claim store's, absolute, as last measured", []
)
BOOT_RESUME_CLOCK_SKEWED = METRICS_BACKEND.gauge(
    "pipeshub_connector_boot_resume_clock_skewed",
    "1 when the pod's clock is further from the claim store's than the resume tolerates",
    [],
)


def set_boot_resume(
    resuming: float, waiting_for_store: float, oldest_seconds: float, *, unclaimed: bool, clock_skew_seconds: float, clock_skewed: bool
) -> None:
    BOOT_RESUME_PENDING.clear()
    BOOT_RESUME_PENDING.set("resuming", value=resuming)
    BOOT_RESUME_PENDING.set("waiting_for_store", value=waiting_for_store)
    BOOT_RESUME_OLDEST.set(value=oldest_seconds)
    BOOT_RESUME_UNCLAIMED.set(value=1.0 if unclaimed else 0.0)
    BOOT_RESUME_CLOCK_SKEW.set(value=clock_skew_seconds)
    BOOT_RESUME_CLOCK_SKEWED.set(value=1.0 if clock_skewed else 0.0)
