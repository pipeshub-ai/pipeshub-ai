"""How many Knowledge Hub read workers an install runs (``KH_READ_WORKERS``).

Set: that count, at most ``MAX_WORKERS`` (more read loops stop paying past about four). Blank: ``AUTO_WORKERS`` when the graph is
PostgreSQL and the container has at least ``MIN_CPUS`` CPUs and ``MIN_MEMORY`` bytes, else 0. Each worker is a process of a few hundred
MB, so smaller installs run none and serve the Knowledge Hub from the connectors service as before. Only the PostgreSQL read path has been
measured with read workers, so other graph stores run none unless the operator sets a count.
"""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING

from app.capacity.knobs import knob_value
from app.capacity.policy import _budget
from app.capacity.sources import resolve_facts

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.capacity.facts import CapacityFacts

KNOB = "KH_READ_WORKERS"
MAX_WORKERS = 8
AUTO_WORKERS = 2
MIN_CPUS = 4.0
MIN_MEMORY = 12 << 30

logger = logging.getLogger(__name__)


def kh_read_workers(env: Mapping[str, str] | None = None, facts: CapacityFacts | None = None) -> int:
    """The number of read workers to run; 0 runs none. A malformed value runs none rather than failing the start."""
    env = os.environ if env is None else env
    try:
        explicit = knob_value(env, KNOB)
    except ValueError:
        logger.warning("%s is not an integer; no Knowledge Hub read workers run", KNOB)
        return 0
    if explicit is not None:
        return min(max(0, int(explicit)), MAX_WORKERS)  # type: ignore[call-overload]
    if (env.get("DATA_STORE") or "").strip().lower() != "postgres":
        return 0
    budget = _budget(facts or resolve_facts(env, probe_gpu=False), env, [])
    return AUTO_WORKERS if budget.cpus >= MIN_CPUS and budget.mem_bytes >= MIN_MEMORY else 0
