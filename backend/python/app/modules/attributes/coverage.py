"""Per-key coverage records: for each ``(connector, key)``, whether the record index can answer the key.

- ``indexed``: every record of the connector was read with the key's chunk at least once (a later change of a record makes
  that record's keys of the chunk unknown, by the stale rule of ``values_pass.chunk_is_current``, not the key's coverage).
- ``building``: the key's chunk is assigned and its first full pass has not finished.
- ``not_fetched``: the key fits in no chunk (past ``MAX_VALUE_PASSES``): no record holds it, so it answers as an unknown field.
- ``stale``: the projection must be redone for the key (an epoch bump); set by the projector.
- ``volatile``: a computed source field that changes without its record changing; never part of an exact answer.

One KV document per connector, rewritten by compare-and-set: the values pass and the projector write it from different
processes. ``keys`` holds the values pass's states (never ``stale``). The projector's marks sit beside it, as an overlay
neither writer's rewrite drops: ``stale`` maps a key to the key epoch it was marked for, and ``first_pass`` says the
connector's first full pass has not ended. ``load`` answers the effective state: a marked key is ``stale``, and while
``first_pass`` holds an ``indexed`` key is ``building``. Marks are idempotent and a release drops a key only up to the
epoch its pass started with, so a crash between marking and saving the projector's own state, or a replica marking a
newer epoch meanwhile, never leaves a key stale for ever nor clears one too early.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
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
#: What ``keys`` may hold: ``stale`` is only ever the projector's overlay.
STORED_STATES = (INDEXED, NOT_FETCHED, BUILDING, VOLATILE)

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


def plan(definitions: Iterable[AttributeDefinition], done_chunks: Iterable[int]) -> dict[str, str]:
    """The values pass's coverage of every key of ``definitions`` given the chunks whose first full pass has finished.
    The projector's ``stale`` marks are not in it: they are the overlay ``CoverageStore`` keeps beside it."""
    ordered = list(definitions)
    chunks = chunk_of(ordered)
    done = set(done_chunks)
    out: dict[str, str] = {}
    for d in ordered:
        if d.volatile:
            out[d.key] = VOLATILE
        elif d.key not in chunks:
            out[d.key] = NOT_FETCHED
        else:
            out[d.key] = INDEXED if chunks[d.key] in done else BUILDING
    return out


def _key(org_id: str, connector_id: str) -> str:
    return f"{COVERAGE_ROOT}/{org_id}/{hashlib.sha256(connector_id.encode()).hexdigest()[:32]}"


@dataclass(frozen=True)
class _Doc:
    keys: dict[str, str]
    stale: dict[str, int]
    first_pass: bool


def _decode(raw: Any) -> _Doc:  # noqa: ANN401
    if raw is None:
        return _Doc({}, {}, False)
    keys = raw.get("keys") if isinstance(raw, dict) else None
    if not isinstance(keys, dict) or any(not isinstance(v, str) or v not in STORED_STATES for v in keys.values()):
        raise CoverageUnreadable("coverage document is malformed")
    stale = raw.get("stale", {})
    if not isinstance(stale, dict) or any(not isinstance(e, int) or isinstance(e, bool) for e in stale.values()):
        raise CoverageUnreadable("coverage document is malformed")
    first_pass = raw.get("first_pass", False)
    if not isinstance(first_pass, bool):
        raise CoverageUnreadable("coverage document is malformed")
    return _Doc(dict(keys), dict(stale), first_pass)


def effective(doc: _Doc) -> dict[str, str]:
    """What a reader acts on: the values pass's state under the projector's overlay. A key with no state of its own
    stays without one: marked ``stale`` it would claim a pass that never ran."""
    out: dict[str, str] = {}
    for key, state in doc.keys.items():
        if key in doc.stale:
            out[key] = STALE
        elif doc.first_pass and state == INDEXED:
            out[key] = BUILDING
        else:
            out[key] = state
    return out


class CoverageStore:
    def __init__(self, config: ConfigurationService) -> None:
        self._config = config

    async def load(self, org_id: str, connector_id: str) -> dict[str, str]:
        """``{key: state}`` of the connector, the projector's overlay applied; empty when none was written. A store
        failure raises."""
        return effective(_decode(await self._config.get_config(_key(org_id, connector_id), use_cache=False,
                                                                 raise_on_error=True)))

    async def load_stored(self, org_id: str, connector_id: str) -> dict[str, str]:
        """The values pass's own states, for a writer deciding what to change: what the projector's overlay hides now
        answers again once its pass has ended. A store failure raises."""
        return dict(_decode(await self._config.get_config(_key(org_id, connector_id), use_cache=False,
                                                          raise_on_error=True)).keys)

    async def _rewrite(self, org_id: str, connector_id: str, change: Callable[[_Doc], _Doc]) -> _Doc:
        key = _key(org_id, connector_id)
        for attempt in range(MAX_CAS_RETRIES):
            raw = await self._config.get_config(key, use_cache=False, raise_on_error=True)
            current = _decode(raw)
            wanted = change(_Doc(dict(current.keys), dict(current.stale), current.first_pass))
            if any(v not in STORED_STATES for v in wanted.keys.values()):
                raise ValueError("stored coverage states are one of STORED_STATES")
            if wanted == current and raw is not None:
                return current
            doc: dict[str, Any] = {"connectorId": connector_id, "keys": wanted.keys}
            if wanted.stale:
                doc["stale"] = wanted.stale
            if wanted.first_pass:
                doc["first_pass"] = True
            if await self._config.compare_and_set_config(key, raw, doc):
                log_event(logger, "attributes.coverage.written", level=logging.DEBUG, connector_id=connector_id,
                          keys=len(wanted.keys), indexed=sum(v == INDEXED for v in wanted.keys.values()),
                          stale=len(wanted.stale), first_pass=wanted.first_pass, cas_retries=attempt)
                return wanted
        log_event(logger, "attributes.coverage.conflict", level=logging.WARNING, connector_id=connector_id,
                  cas_retries=MAX_CAS_RETRIES)
        raise CoverageWriteConflict(f"coverage of connector {connector_id} lost every compare-and-set round")

    async def update(self, org_id: str, connector_id: str,
                     mutate: Callable[[dict[str, str]], dict[str, str]]) -> dict[str, str]:
        """Rewrite the values pass's states as ``mutate(current)``, by compare-and-set, keeping the projector's overlay;
        returns the states stored."""
        def change(doc: _Doc) -> _Doc:
            return _Doc(mutate(dict(doc.keys)), doc.stale, doc.first_pass)

        return dict((await self._rewrite(org_id, connector_id, change)).keys)

    async def hold(self, org_id: str, connector_id: str, stale: Mapping[str, int], *, first_pass: bool) -> None:
        """The projector, before a pass: mark ``stale`` keys at their key epochs (a mark already at a higher epoch
        stays), and the first pass as running. Idempotent: a pass started again marks the same keys again."""
        def change(doc: _Doc) -> _Doc:
            marks = dict(doc.stale)
            for key, epoch in stale.items():
                marks[key] = max(epoch, marks.get(key, epoch))
            return _Doc(doc.keys, marks, doc.first_pass or first_pass)

        await self._rewrite(org_id, connector_id, change)

    async def release(self, org_id: str, connector_id: str, upto: Mapping[str, int], *, first_pass: bool) -> None:
        """The projector, after a pass that started at key epochs ``upto``: drop each mark at or below the epoch its key
        had then; a mark for a newer epoch, or for a key the pass did not know, stays for the pass that knows it.
        ``first_pass`` ends the first pass's overlay."""
        def change(doc: _Doc) -> _Doc:
            marks = {k: e for k, e in doc.stale.items() if k not in upto or e > upto[k]}
            return _Doc(doc.keys, marks, doc.first_pass and not first_pass)

        await self._rewrite(org_id, connector_id, change)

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

        def change(doc: _Doc) -> _Doc:
            planned = plan(ordered, set(done_chunks))
            keys = {k: INDEXED if v == BUILDING and doc.keys.get(k) == INDEXED else v for k, v in planned.items()}
            return _Doc(keys, doc.stale, doc.first_pass)

        # What a reader acts on: the pass's states under the projector's overlay, as ``load`` answers them.
        return effective(await self._rewrite(org_id, connector_id, change))
