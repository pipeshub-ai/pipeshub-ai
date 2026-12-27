"""The record-filter engine's constants, each overridable by an environment variable read at call time.

None of them decides an answer from records the reader cannot read: page sizes, the estimate ceiling, the memo and the
in-flight limit change how much work is done and in what order, never the set of matches. ``k`` is decided on readable
matches only, and the deadline answers the generic timed-out error, never a partial answer.
"""
from __future__ import annotations

import os

_DEFAULTS = {
    "RECORD_FILTER_PAGE": 1_000,
    "RECORD_FILTER_K": 10_000,
    "RECORD_FILTER_INFLIGHT": 2,
    "RECORD_FILTER_MEMO_MAX": 100_000,
    "RECORD_FILTER_ESTIMATE_CEILING": 50_000,
    "RECORD_FILTER_NEO4J_WINDOW": 20_000,
}
# A search that sets no deadline of its own (chat, agents) still stops here.
_DEFAULT_DEADLINE_SECONDS = 45.0


def _int(name: str) -> int:
    raw = os.getenv(name, "").strip()
    try:
        value = int(raw) if raw else _DEFAULTS[name]
    except ValueError:
        value = _DEFAULTS[name]
    return value if value > 0 else _DEFAULTS[name]


def page_size() -> int:
    return _int("RECORD_FILTER_PAGE")


def k() -> int:
    return _int("RECORD_FILTER_K")


def inflight() -> int:
    return _int("RECORD_FILTER_INFLIGHT")


def memo_max() -> int:
    return _int("RECORD_FILTER_MEMO_MAX")


def estimate_ceiling() -> int:
    return _int("RECORD_FILTER_ESTIMATE_CEILING")


def neo4j_window() -> int:
    return _int("RECORD_FILTER_NEO4J_WINDOW")


def default_deadline_seconds() -> float:
    raw = os.getenv("RECORD_FILTER_DEADLINE_SECONDS", "").strip()
    try:
        value = float(raw) if raw else _DEFAULT_DEADLINE_SECONDS
    except ValueError:
        value = _DEFAULT_DEADLINE_SECONDS
    return value if value > 0 else _DEFAULT_DEADLINE_SECONDS


def driver_override() -> str:
    """``RECORD_FILTER_DRIVER``: ``kind`` never drives from the reader's readable walk, ``reader`` drives from it
    whenever the walk is complete; anything else (the default) chooses by the estimates. The driver changes the work
    and the time, never the answer, so this is an operational switch, not a behaviour."""
    raw = os.getenv("RECORD_FILTER_DRIVER", "").strip().lower()
    return raw if raw in ("kind", "reader") else "auto"


__all__ = [
    "default_deadline_seconds", "driver_override", "estimate_ceiling", "inflight", "k", "memo_max", "neo4j_window",
    "page_size",
]
