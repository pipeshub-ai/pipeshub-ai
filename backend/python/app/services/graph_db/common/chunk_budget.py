"""How many keys of the unreadable-caller list one statement may carry (QA-N1a-32).

Each store derives it from the memory one statement is allowed to use and the bytes one key costs it, as Neo4j does from
``db.memory.transaction.max`` (neo4j_provider._uncounted_chunk_size). The per-key costs are measured:
  ArangoDB 3.12.4  131 B/key of ``peakMemoryUsage`` for 36-character keys, flat from 50k to 1M keys (QA N1a round 4).
  PostgreSQL 17    40 B/key for the ``text[]`` datum (``pg_column_size``, 36-character keys, 50k and 1M elements); the hashed
                   ``= ANY`` lookup keeps about as much again, so 80.
"""

from __future__ import annotations

from app.services.graph_db.common.uncalled_scan import DEFAULT_CHUNK

ARANGO_BYTES_PER_KEY = 131
ARANGO_QUERY_SHARE_PERCENT = 1  # of the server's memory one statement may take
POSTGRES_BYTES_PER_KEY = 80
MIN_CHUNK = 1000  # below this the statements outnumber the keys they save


def chunk_keys(budget_bytes: int | None, bytes_per_key: int) -> int:
    """Keys per statement for a statement memory budget; DEFAULT_CHUNK when the store would not say what it is."""
    if not budget_bytes or budget_bytes <= 0:
        return DEFAULT_CHUNK
    return max(MIN_CHUNK, budget_bytes // bytes_per_key)


def arango_budget_bytes(physical_memory_bytes: int | None) -> int | None:
    """What one ArangoDB statement may take: a share of the server's memory (None when it did not report it)."""
    return physical_memory_bytes * ARANGO_QUERY_SHARE_PERCENT // 100 if physical_memory_bytes else None


_UNITS = {"b": 1, "kb": 1024, "mb": 1024**2, "gb": 1024**3, "tb": 1024**4}


def postgres_budget_bytes(work_mem: str | None) -> int | None:
    """``SHOW work_mem`` ("4MB", "64MB", "1GB", "512kB") in bytes; None when unreadable."""
    text = (work_mem or "").strip().lower()
    digits = text.rstrip("abkmgt")
    unit = text[len(digits):] or "kb"
    return int(digits) * _UNITS[unit] if digits.isdigit() and unit in _UNITS else None
