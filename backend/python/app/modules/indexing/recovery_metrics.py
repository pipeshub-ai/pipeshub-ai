"""Counters of the recovery sweeps, defined here and not in ``indexing_main``.

``indexing_main`` runs as ``__main__`` and is imported again under its own name by the container's wiring, so a counter defined in it is
registered twice and the service exits with ``DuplicateTimeseries``. A module is executed once per process, whichever name imports it.
"""
from __future__ import annotations

from app.telemetry.backend import METRICS_BACKEND

# Waiting records whose orgId is not that of their connector's owner, seen by the stranded sweep and left alone.
FOREIGN_ORG_WAITING_RECORDS = METRICS_BACKEND.counter(
    "pipeshub_stranded_foreign_org_records_total",
    "Waiting records found on a connector owned by another organisation and left unswept by the stranded-record sweep. Neo4j counts the rows its read sees; ArangoDB and PostgreSQL never read another organisation's rows, so they report 0",
    [],
)

# A recovery scan whose index is missing or populating is skipped for the pass. The provider says so once per index; this counts every skipped pass, so
# a scan that never runs (an index that never comes online) shows as a rate, not as one old line.
INDEX_NOT_READY_SKIPS = METRICS_BACKEND.counter(
    "pipeshub_recovery_index_not_ready_skips_total",
    "Recovery scans skipped for a pass because the index they seek is missing or still populating",
    ["sweep"],
)
