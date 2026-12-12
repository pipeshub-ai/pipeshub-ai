"""What the membership token did (``app/services/vector_db/membership_seq.py``), per process."""

from app.plugins.telemetry.backend import METRICS_BACKEND

MEMBERSHIP_RESYNC = METRICS_BACKEND.counter(
    "pipeshub_membership_resync_total",
    "Post-write membership resyncs of first-index records, by outcome",
    ["outcome"],
)
MEMBERSHIP_BUMP_FAILED = METRICS_BACKEND.counter(
    "pipeshub_membership_seq_bump_failed_total",
    "Membership token bumps the coordination store did not take (the refused mark is written)",
    [],
)
MEMBERSHIP_REFUSED_MARK = METRICS_BACKEND.counter(
    "pipeshub_membership_refused_mark_total",
    "Writes of the refused mark after a refused bump, by result",
    ["result"],
)
