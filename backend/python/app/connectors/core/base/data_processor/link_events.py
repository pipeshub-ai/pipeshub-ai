"""Counted events of the link work: names and enum fields only, never an org, key, address or record id."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)

RECONCILE_ITEM = "links.reconcile.item"
RECONCILE_LAG = "links.reconcile.lag"
MATERIALISE_DONE = "links.materialise.done"
RECONCILE_DRIFT = "links.reconcile.drift"
KEYED_GENERIC = "links.reference.keyed_generic"

# Each event's fields and the values they take.
CATALOG: dict[str, dict[str, frozenset[str]]] = {
    RECONCILE_ITEM: {
        "lane": frozenset({"holder", "key", "audit", "gc"}),
        "outcome": frozenset({"repaired", "unchanged", "retried", "failed"}),
    },
    RECONCILE_LAG: {
        "lane": frozenset({"holder", "key", "audit", "gc"}),
        "bucket": frozenset({"lt_5m", "lt_1h", "lt_1d", "ge_1d"}),
    },
    MATERIALISE_DONE: {
        "trigger": frozenset({"holder", "key", "lane_holder", "lane_key", "audit"}),
        "outcome": frozenset({"repaired", "unchanged", "retried", "failed"}),
    },
    RECONCILE_DRIFT: {"lane": frozenset({"holder", "key", "audit", "gc"})},
    KEYED_GENERIC: {"family": frozenset({"unknown"})},
}

_listeners: list[Callable[[str, dict[str, str]], None]] = []


def add_listener(listener: Callable[[str, dict[str, str]], None]) -> Callable[[], None]:
    """Hear every event; returns the call that stops it."""
    _listeners.append(listener)
    return lambda: _listeners.remove(listener) if listener in _listeners else None


def emit(name: str, **fields: str) -> None:
    """Count one event. Never raises: a listener's failure is dropped."""
    expected = CATALOG.get(name)
    if expected is None or set(fields) != set(expected) or any(v not in expected[k] for k, v in fields.items()):
        logger.warning("links.event.uncatalogued", extra={"event_name": name})
        return
    logger.debug(name, extra=fields)
    for listener in _listeners:
        try:
            listener(name, dict(fields))
        except Exception:
            logger.debug("links.event.listener_failed", extra={"event_name": name})


def lag_bucket(age_ms: int) -> str:
    minute = 60_000
    if age_ms < 5 * minute:
        return "lt_5m"
    if age_ms < 60 * minute:
        return "lt_1h"
    if age_ms < 24 * 60 * minute:
        return "lt_1d"
    return "ge_1d"
