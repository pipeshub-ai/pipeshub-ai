"""Per-key coverage records: for each ``(connector, key)``, whether the record index can answer the key.

- ``indexed``: every record of the connector was read with the key's chunk at least once (a later change of a record makes
  that record's keys of the chunk unknown, by the stale rule of ``values_pass.chunk_is_current``, not the key's coverage).
- ``building``: the key's chunk is assigned and its first full pass has not finished.
- ``not_fetched``: the key fits in no chunk (past ``MAX_VALUE_PASSES``): no record holds it, so it answers as an unknown field.
- ``stale``: the projection must be redone for the key (an epoch bump); set by the projector.
- ``volatile``: a computed source field that changes without its record changing; never part of an exact answer.

One KV document per connector, rewritten by compare-and-set: the values pass and the projector write it from different processes.
"""

from __future__ import annotations

import hashlib
import logging
from typing import TYPE_CHECKING, Any

from app.modules.attributes.values_pass import assign_chunks
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from app.config.configuration_service import ConfigurationService
    from app.modules.attributes.definition import AttributeDefinition

logger = logging.getLogger(__name__)

INDEXED = "indexed"
NOT_FETCHED = "not_fetched"
BUILDING = "building"
STALE = "stale"
VOLATILE = "volatile"
STATES = (INDEXED, NOT_FETCHED, BUILDING, STALE, VOLATILE)

COVERAGE_ROOT = "/services/attributeCoverage/v1"
MAX_CAS_RETRIES = 5


class CoverageUnreadable(ValueError):
    """A stored coverage document that is not a map of known states: read as an outage, never as "nothing indexed"."""


class CoverageWriteConflict(RuntimeError):
    """Every compare-and-set round lost to another writer."""


def chunk_of(definitions: Iterable[AttributeDefinition]) -> dict[str, int]:
    """Each definition's values chunk: the one stored on it when assigned (``values_chunk``), else the next free place,
    so a key's chunk never moves once the catalog has given it one."""
    ordered = list(definitions)
    assigned = {d.key: d.values_chunk for d in ordered if d.values_chunk > 0}
    return assign_chunks([d.key for d in ordered], assigned)


def plan(definitions: Iterable[AttributeDefinition], done_chunks: Iterable[int],
         held: Mapping[str, str] | None = None) -> dict[str, str]:
    """The coverage of every key of ``definitions`` given the chunks whose first full pass has finished. A ``stale`` mark
    in ``held`` stays until the projector clears it."""
    ordered = list(definitions)
    chunks = chunk_of(ordered)
    done = set(done_chunks)
    out: dict[str, str] = {}
    for d in ordered:
        if d.volatile:
            out[d.key] = VOLATILE
        elif d.key not in chunks:
            out[d.key] = NOT_FETCHED
        elif (held or {}).get(d.key) == STALE:
            out[d.key] = STALE
        else:
            out[d.key] = INDEXED if chunks[d.key] in done else BUILDING
    return out


def _key(org_id: str, connector_id: str) -> str:
    return f"{COVERAGE_ROOT}/{org_id}/{hashlib.sha256(connector_id.encode()).hexdigest()[:32]}"


def _decode(raw: Any) -> dict[str, str]:  # noqa: ANN401
    if raw is None:
        return {}
    keys = raw.get("keys") if isinstance(raw, dict) else None
    if not isinstance(keys, dict) or any(not isinstance(v, str) or v not in STATES for v in keys.values()):
        raise CoverageUnreadable("coverage document is malformed")
    return dict(keys)


class CoverageStore:
    def __init__(self, config: ConfigurationService) -> None:
        self._config = config

    async def load(self, org_id: str, connector_id: str) -> dict[str, str]:
        """``{key: state}`` of the connector; empty when none was written. A store failure raises."""
        return _decode(await self._config.get_config(_key(org_id, connector_id), use_cache=False, raise_on_error=True))

    async def update(self, org_id: str, connector_id: str,
                     mutate: Callable[[dict[str, str]], dict[str, str]]) -> dict[str, str]:
        """Rewrite the connector's coverage as ``mutate(current)``, by compare-and-set; returns what was stored."""
        key = _key(org_id, connector_id)
        for attempt in range(MAX_CAS_RETRIES):
            raw = await self._config.get_config(key, use_cache=False, raise_on_error=True)
            current = _decode(raw)
            wanted = mutate(dict(current))
            if any(v not in STATES for v in wanted.values()):
                raise ValueError("coverage states are one of STATES")
            if wanted == current and raw is not None:
                return current
            doc = {"connectorId": connector_id, "keys": wanted}
            if await self._config.compare_and_set_config(key, raw, doc):
                log_event(logger, "attributes.coverage.written", level=logging.DEBUG, connector_id=connector_id,
                          keys=len(wanted), indexed=sum(v == INDEXED for v in wanted.values()), cas_retries=attempt)
                return wanted
        log_event(logger, "attributes.coverage.conflict", level=logging.WARNING, connector_id=connector_id,
                  cas_retries=MAX_CAS_RETRIES)
        raise CoverageWriteConflict(f"coverage of connector {connector_id} lost every compare-and-set round")

    async def record_pass(self, org_id: str, connector_id: str, definitions: Iterable[AttributeDefinition],
                          done_chunks: Iterable[int]) -> dict[str, str]:
        """After a pass: the keys of ``definitions`` planned with ``done_chunks`` finished. A key ``indexed`` before stays
        so; a key that was not (new, or back after a pass without it) is ``building`` until a pass finishes its chunk,
        even when the other keys of that chunk are indexed. Keys no longer in ``definitions`` are dropped.

        ``indexed`` is carried per key, not per chunk, because chunk places are by position: removing a key moves the
        keys after it, so a chunk's other keys being indexed says nothing about a key that just entered it. Carrying it
        per key is enough while two things hold: the document holds exactly the keys the connector fetches (at most
        ``CHUNK_SIZE``, so all in chunk 1), and only chunk 1 is read. A connector that reads more chunks needs the
        chunk placement stored first, so an indexed key cannot move to a chunk whose values its records never had."""
        ordered = list(definitions)

        def mutate(current: dict[str, str]) -> dict[str, str]:
            planned = plan(ordered, set(done_chunks), current)
            return {k: INDEXED if v == BUILDING and current.get(k) == INDEXED else v for k, v in planned.items()}

        return await self.update(org_id, connector_id, mutate)
