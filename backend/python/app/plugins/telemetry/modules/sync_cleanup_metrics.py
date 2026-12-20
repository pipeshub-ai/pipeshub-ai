"""Deletes driven by what a sync saw, by a disconnect, by an indexing change, and vendor grant revokes.

Labels are bounded: connector type and outcome, never a connector or org id.
"""

from app.plugins.telemetry.backend import METRICS_BACKEND

FULL_SYNC_DELETE_RUNS = METRICS_BACKEND.counter(
    "pipeshub_full_sync_delete_total",
    "Full syncs that planned deletes of what they no longer saw, by outcome",
    ["connector_type", "outcome"],
)

FULL_SYNC_DELETE_RECORDS = METRICS_BACKEND.counter(
    "pipeshub_full_sync_delete_records",
    "Records a full sync deleted (or would delete) because it no longer saw them",
    ["connector_type", "outcome"],
)

PER_USER_DISCONNECT_DELETE = METRICS_BACKEND.counter(
    "pipeshub_per_user_disconnect_delete_records",
    "Records deleted (or that would be) because the only user who could read them disconnected",
    ["connector_type", "outcome"],
)

DEINDEX_RECORDS = METRICS_BACKEND.counter(
    "pipeshub_indexing_off_deindex_records",
    "Records whose index was removed (or would be) because an indexing filter now leaves them out",
    ["outcome"],
)

VENDOR_REVOKE = METRICS_BACKEND.counter(
    "pipeshub_vendor_revoke_total",
    "Vendor OAuth grant revokes on connector delete or disconnect, by outcome",
    ["provider", "outcome"],
)


def record_full_sync_delete(connector_type: str, outcome: str, records: int) -> None:
    FULL_SYNC_DELETE_RUNS.inc(connector_type or "unknown", outcome)
    if records > 0:
        FULL_SYNC_DELETE_RECORDS.inc(connector_type or "unknown", outcome, value=records)


def record_per_user_disconnect_delete(connector_type: str, outcome: str, records: int) -> None:
    PER_USER_DISCONNECT_DELETE.inc(connector_type or "unknown", outcome, value=max(records, 0))


def record_deindex(outcome: str, records: int) -> None:
    if records > 0:
        DEINDEX_RECORDS.inc(outcome, value=records)


def record_vendor_revoke(provider: str, outcome: str) -> None:
    VENDOR_REVOKE.inc(provider or "unknown", outcome)
