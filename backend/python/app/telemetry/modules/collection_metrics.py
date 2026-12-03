"""Self-telemetry: whether this install currently consents to metric collection.

Set every push tick from the shared ``enableMetricCollection`` flag. Nothing is
pushed while consent is off, so at the collector an opt-out shows up as the series
going stale rather than an explicit ``0``. Where recording waits for consent
(``COLLECTION_NEEDS_CONSENT``) the ``0`` is not recorded either.
"""

from app.telemetry.backend import METRICS_BACKEND

METRIC_COLLECTION_ENABLED = METRICS_BACKEND.gauge(
    "pipeshub_metric_collection_enabled",
    "Metric collection consent for this install (1 = enabled, 0 = disabled)",
    ["service"],
)


def set_metric_collection_enabled(service: str, enabled: bool) -> None:
    METRIC_COLLECTION_ENABLED.set(service, value=1 if enabled else 0)
