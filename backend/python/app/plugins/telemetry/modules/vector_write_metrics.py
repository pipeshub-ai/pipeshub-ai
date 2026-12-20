"""What the vector point writer and the completion check did (``app/modules/transformers/point_writer.py``, ``vectorstore.py``), per process."""

from app.plugins.telemetry.backend import METRICS_BACKEND

VECTOR_WRITE_FLUSHES = METRICS_BACKEND.counter(
    "pipeshub_vector_write_flushes_total",
    "Flushes the vector point writer sent to the store, by outcome",
    ["outcome"],
)
VECTOR_WRITE_POINTS = METRICS_BACKEND.counter(
    "pipeshub_vector_write_points_total",
    "Points the vector point writer wrote and the store acknowledged",
    [],
)
VECTOR_WRITE_VERIFY_DEGRADED = METRICS_BACKEND.counter(
    "pipeshub_vector_write_verify_degraded_total",
    "Completion checks that could not read at the strongest consistency and read at the default one",
    [],
)
VECTOR_WRITE_VERIFY_MISSING = METRICS_BACKEND.counter(
    "pipeshub_vector_write_verify_missing_total",
    "Points a completion check did not find, by phase",
    ["phase"],
)
VECTOR_WRITE_RESENT_POINTS = METRICS_BACKEND.counter(
    "pipeshub_vector_write_resent_points_total",
    "Points written again because the completion check did not find them",
    [],
)
