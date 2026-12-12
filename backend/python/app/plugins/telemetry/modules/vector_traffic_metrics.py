"""How full each vector-store traffic lane is (``app/services/vector_db/traffic.py``), per process.

A lane that sits at its limit with callers waiting is where to look before raising its concurrency.
"""

from app.plugins.telemetry.backend import METRICS_BACKEND

VECTOR_LANE_LIMIT = METRICS_BACKEND.gauge(
    "pipeshub_vector_lane_limit",
    "Calls a vector-store traffic lane lets in at once in this process",
    ["lane"],
)
VECTOR_LANE_IN_USE = METRICS_BACKEND.gauge(
    "pipeshub_vector_lane_in_use",
    "Vector-store calls holding a slot of the lane in this process",
    ["lane"],
)
VECTOR_LANE_WAITING = METRICS_BACKEND.gauge(
    "pipeshub_vector_lane_waiting",
    "Vector-store calls queued for a slot of the lane in this process",
    ["lane"],
)


VECTOR_WRITE_STATUS = METRICS_BACKEND.counter(
    "pipeshub_vector_write_status_total",
    "Qdrant waited writes by operation and the status the server reported",
    ["op", "status"],
)
