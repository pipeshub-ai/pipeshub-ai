"""The vector database's search working set against its memory, from the hourly memory report."""

from app.telemetry.backend import METRICS_BACKEND

VECTOR_DB_MEMORY_NEEDED = METRICS_BACKEND.gauge(
    "pipeshub_vector_db_memory_needed_bytes",
    "Estimated memory the vector database needs to keep search in memory (index working set plus process)",
    ["store"],
)
VECTOR_DB_MEMORY_INDEX = METRICS_BACKEND.gauge(
    "pipeshub_vector_db_memory_index_bytes",
    "Estimated index working set every search touches (quantized vectors, graph, sparse and payload indexes)",
    ["store"],
)
VECTOR_DB_MEMORY_AVAILABLE = METRICS_BACKEND.gauge(
    "pipeshub_vector_db_memory_available_bytes",
    "Memory the vector database has (its configured limit, or the host's RAM); absent when unknown",
    ["store", "source"],
)
VECTOR_DB_MEMORY_POINTS = METRICS_BACKEND.gauge(
    "pipeshub_vector_db_memory_points",
    "Points counted by the vector database memory report",
    ["store"],
)
VECTOR_DB_MEMORY_INSUFFICIENT = METRICS_BACKEND.gauge(
    "pipeshub_vector_db_memory_insufficient",
    "1 while the estimated search working set is larger than the vector database's memory",
    ["store"],
)
VECTOR_DB_MEMORY_WRITE_NEEDED = METRICS_BACKEND.gauge(
    "pipeshub_vector_db_memory_write_needed_bytes",
    "Estimated memory the vector database needs while indexing: the search figure plus the page cache the largest "
    "segment merge reads",
    ["store"],
)
VECTOR_DB_MEMORY_WRITE_INSUFFICIENT = METRICS_BACKEND.gauge(
    "pipeshub_vector_db_memory_write_insufficient",
    "1 while the estimated memory for indexing is larger than the vector database's memory",
    ["store"],
)
