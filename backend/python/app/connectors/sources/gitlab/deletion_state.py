"""The stored state of the deleted-item check: one small document per project and kind.

The document has three properties, because the graph stores differ on what a property may hold (Neo4j
rejects maps and lists with nulls; ArangoDB and Neo4j drop a property set to null):

    {"v": 2, "rev": 117, "s": "<JSON text of the state, at most 8 KB>", "keepOnFullSync": true}

``s`` holds everything else, so no store ever sees a nested value. A key missing from ``s`` reads as its default.
Writes are compare-and-set on ``rev``: a run that lost to another run reads again, merges and writes once more
(``merge_states``), and gives the write up when it loses twice. Every step the check takes is repeatable, so a
skipped write costs at most the steps since the last one. A full sync keeps the document (``keepOnFullSync``): it says
nothing about a 404, so a first 404 waiting in ``confirm`` must outlive it.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.utils import error_class

from .constants import DELETION_CONFIRM_MAX, DELETION_RETRY_MAX

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.connectors.core.base.sync_point.sync_point import SyncPoint

STATE_VERSION = 2
MAX_STATE_BYTES = 8 * 1024
FRESH_AFTER_MS = 7 * 24 * 3600 * 1000

# What an older build left in the document: dropped on the first write of this one.
_LEGACY_FIELDS = ("total", "checked_at", "sweep_pending")

_DEFAULTS: dict[str, Any] = {
    "dcur": 0, "rcur": "", "rfb": 0, "passes": 0, "rpasses": 0,
    "gap": 0, "delta": 0, "susp": 0, "bday": 0, "bused": 0, "cfail": 0, "cskip": 0,
    "last": 0, "v2_at": 0, "cr": [-1, -1], "retry": [], "confirm": [], "bad": [],
    # The poison-page resume point, the watchdog, the smoothed run spacing. A missing key reads as its default.
    "rafter": 0, "rpos": [0, []], "rfail": 0, "rskips": 0, "d_start": 0, "r_start": 0,
    "d_wd": 0, "r_wd": 0, "rss": False, "ivl": 0,
    # When GitLab's count first read 0 for stored items (0: it does not now), and the z0 whose release was reported
    "z0": 0, "zrep": 0,
}

logger = logging.getLogger(__name__)


def _is_int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _int_list(v: object) -> bool:
    return isinstance(v, list) and all(_is_int(i) for i in v)


def _fits(key: str, v: object) -> bool:
    """Whether a stored value has the type its key is read as (the type of the key's default)."""
    if key == "cr":
        return isinstance(v, list) and len(v) == 2 and all(_is_int(i) for i in v)
    if key == "rpos":
        return isinstance(v, list) and len(v) == 2 and _is_int(v[0]) and _int_list(v[1])
    if key == "retry":
        return _int_list(v)
    if key in ("bad", "confirm"):
        return isinstance(v, list) and all(isinstance(p, list) and len(p) == 2 and all(_is_int(i) for i in p) for p in v)
    default = _DEFAULTS[key]
    if isinstance(default, bool):
        return isinstance(v, bool)
    if isinstance(default, str):
        return isinstance(v, str)
    return _is_int(v)


def clean_state(raw: dict[str, Any]) -> dict[str, Any]:
    """``raw`` with every known key of the wrong type read as its default (a key the state does not know is kept)."""
    out = {**raw}
    for key in _DEFAULTS:
        out[key] = raw[key] if key in raw and _fits(key, raw[key]) else json.loads(json.dumps(_DEFAULTS[key]))
    return out


class StateTooLarge(ValueError):
    """The state does not fit the document; the caller stops the sweep instead of dropping entries.
    ``DeletionStateStore.save`` lets it escape: it is a fault of the state, not a lost race."""


@dataclass(frozen=True)
class LoadedState:
    """What a read found. ``rev`` is what a write must expect (``None``: no ``rev`` stored yet).
    ``exists``: the document exists, whatever it holds. ``fresh``: the state is not usable and ``s`` is the default."""

    s: dict[str, Any]
    rev: int | None
    exists: bool
    fresh: bool


def default_state() -> dict[str, Any]:
    return json.loads(json.dumps(_DEFAULTS))


def encode_state(s: dict[str, Any]) -> str:
    text = json.dumps(s, separators=(",", ":"), sort_keys=True)
    if len(text.encode()) > MAX_STATE_BYTES:
        raise StateTooLarge(f"the state is {len(text.encode())} bytes, over {MAX_STATE_BYTES}")
    return text


def _started(s: dict[str, Any], now_ms: int) -> dict[str, Any]:
    """A pass that has no start time starts now, so a state that is new to this build never reads as a stalled pass."""
    return {**s, "d_start": s["d_start"] or now_ms, "r_start": s["r_start"] or now_ms}


def decode_state(raw: dict[str, Any] | None, now_ms: int) -> LoadedState:
    """Read a stored document. A document that is not this version, has no parsable ``s``, carries
    ``sweep_pending`` (an older build wrote beside ours) or is older than a week is fresh: the check starts a pass
    again, which costs calls and never removes anything."""
    if not raw:
        return LoadedState(_started(default_state(), now_ms), None, exists=False, fresh=True)
    rev = raw.get("rev")
    rev = rev if _is_int(rev) else None
    fresh = LoadedState(_started(default_state(), now_ms), rev, exists=True, fresh=True)
    if raw.get("v") != STATE_VERSION or raw.get("sweep_pending") is not None:
        return fresh
    try:
        stored = json.loads(raw.get("s") or "")
    except (TypeError, ValueError):
        return fresh
    if not isinstance(stored, dict):
        return fresh
    s = clean_state({**default_state(), **stored})
    if now_ms - s["v2_at"] > FRESH_AFTER_MS:
        return fresh
    return LoadedState(_started(s, now_ms), rev, exists=True, fresh=False)


def _later(mine: dict[str, Any], theirs: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """(later writer, earlier writer) by the run's own clock; a tie keeps ours as the later."""
    return (theirs, mine) if theirs["last"] > mine["last"] else (mine, theirs)


_D_FIELDS = ("dcur", "d_start", "d_wd")
_R_FIELDS = ("rcur", "rafter", "rpos", "rfb", "rfail", "rskips", "r_start", "r_wd")


def _r_key(s: dict[str, Any]) -> tuple[int, bool, int, int]:
    # Within a pass REST mode always comes after GraphQL mode (it is entered mid-pass and runs to the end); in GraphQL
    # mode ``rpos[0]`` grows with the scan, because the order is CREATED_ASC.
    return (s["rpasses"], s["rfb"] > 0, s["rfb"] if s["rfb"] > 0 else s["rpos"][0], s["last"])


def merge_states(mine: dict[str, Any], theirs: dict[str, Any], base: dict[str, Any]) -> dict[str, Any]:
    """The state after two runs wrote from the same ``rev``: no work either run recorded is lost.

    ``base`` is the state ``mine`` was built on (what this run last read or wrote), so that ``bused`` can add what
    this run spent since, to what the other run recorded.

    - D: ``dcur``, ``d_start`` and ``d_wd`` come from the run further by (``passes``, ``dcur``).
    - R: ``rcur`` is an opaque GitLab cursor that cannot be ordered, so every R field (``rcur``, ``rafter``, ``rpos``,
      ``rfb``, ``rfail``, ``rskips``, ``r_start``, ``r_wd``) comes together from the run further by (``rpasses``, REST
      mode, position, ``last``).
    - ``retry`` is a union, cut to ``DELETION_RETRY_MAX``; ``bad`` is a union by batch, keeping the larger failure count.
    - ``confirm`` (``[iid, first 404 ms]``) is a union keeping the earlier time per iid, without the entries ``base``
      had that either run dropped since (the item was seen again or removed): a drop is never undone by a merge. It
      is cut to the ``DELETION_CONFIRM_MAX`` earliest, so one run never removes more than that.
    - Counters (``passes``, ``rpasses``, ``cfail``) take the larger; ``rss`` is or'ed.
    - ``bused``: on one boost day it is theirs plus what this run spent since ``base``; on different days it is the later
      day's.
    - Everything else (the count hint, ranges, times, ``ivl``) comes from the later writer.
    """
    mine, theirs, base = clean_state(mine), clean_state(theirs), clean_state(base)
    late, early = _later(mine, theirs)
    out = {**early, **late}
    for key in ("passes", "rpasses", "cfail"):
        out[key] = max(mine[key], theirs[key])
    out["rss"] = mine["rss"] or theirs["rss"]
    d_win = max((mine, theirs), key=lambda x: (x["passes"], x["dcur"]))
    out.update({k: d_win[k] for k in _D_FIELDS})
    r_win = max((mine, theirs), key=_r_key)
    out.update({k: r_win[k] for k in _R_FIELDS})
    if mine["bday"] == theirs["bday"]:
        spent = mine["bused"] - (base["bused"] if base["bday"] == mine["bday"] else 0)
        out["bday"], out["bused"] = mine["bday"], theirs["bused"] + max(0, spent)
    else:
        day = max((mine, theirs), key=lambda x: x["bday"])
        out["bday"], out["bused"] = day["bday"], day["bused"]
    out["retry"] = sorted({*mine["retry"], *theirs["retry"]})[:DELETION_RETRY_MAX]   # one dropped waits for the next pass
    ours, others = {tuple(e) for e in mine["confirm"]}, {tuple(e) for e in theirs["confirm"]}
    dropped = {tuple(e) for e in base["confirm"]} - (ours & others)
    confirm: dict[int, int] = {}
    for iid, at in [*mine["confirm"], *theirs["confirm"]]:
        if (iid, at) not in dropped:
            confirm[iid] = min(confirm.get(iid, at), at)
    # At most DELETION_CONFIRM_MAX, the earliest first 404s kept: a dropped entry only delays its removal
    earliest = sorted(confirm.items(), key=lambda e: (e[1], e[0]))[:DELETION_CONFIRM_MAX]
    out["confirm"] = sorted([k, v] for k, v in earliest)
    bad: dict[int, int] = {}
    for first, runs in [*mine["bad"], *theirs["bad"]]:
        bad[first] = max(bad.get(first, 0), runs)
    out["bad"] = sorted([k, v] for k, v in bad.items())
    return out


def _store_errors() -> tuple[type[BaseException], ...]:
    """What a provider or the network raises when a write conflicts or the store cannot be reached. Not a bare
    ``Exception``: a ``TypeError`` or ``KeyError`` here is a bug and must surface. The provider classes are imported when
    the process has them (a deployment uses one store), so this module needs none of them."""
    errors: list[type[BaseException]] = [OSError, asyncio.TimeoutError]   # connection drops, resets, timeouts
    try:
        from app.services.graph_db.arango.arango_http_client import ArangoQueryError
        errors.append(ArangoQueryError)                                    # a write-write conflict (error 1200) surfaces as this
    except ImportError:
        pass
    try:
        from app.services.graph_db.neo4j.neo4j_client import (
            Neo4jError,
            ServiceUnavailable,
        )
        errors += [Neo4jError, ServiceUnavailable]                         # transient and deadlock errors
    except ImportError:
        pass
    from app.exceptions.graph_db_exceptions import Neo4jUnavailableError
    errors.append(Neo4jUnavailableError)                                   # no driver, or a reconnect that failed
    try:
        from asyncpg.exceptions import InterfaceError, PostgresError
        errors += [PostgresError, InterfaceError]                          # serialization failure, deadlock, closed connection
    except ImportError:
        pass
    return tuple(errors)


class DeletionStateStore:
    """Reads and writes one state document through the connector's sync point."""

    def __init__(self, sync_point: SyncPoint, key: str, clock_ms: Callable[[], int]) -> None:
        self._sp = sync_point
        self._key = key
        self._clock_ms = clock_ms

    async def load(self) -> LoadedState:
        """Raises when the read fails: a failed read is not an empty state."""
        return decode_state(await self._sp.read_sync_point(self._key) or None, self._clock_ms())

    def _document(self, s: dict[str, Any], rev: int) -> dict[str, Any]:
        return {"v": STATE_VERSION, "rev": rev, "s": encode_state(s), "keepOnFullSync": True,
                **dict.fromkeys(_LEGACY_FIELDS)}

    async def save(self, loaded: LoadedState, s: dict[str, Any]) -> LoadedState | None:
        """Write ``s`` over what ``loaded`` read. Returns what was stored (a later write expects it), or ``None``
        when the write was left out: another run wrote first twice, the store raised twice, or the document is gone.
        The caller keeps going: its work is repeatable. Pass the returned state to the next ``save``.

        A store or network error counts as a lost compare-and-set (the write may even have committed), and none escapes.
        ``StateTooLarge`` escapes: it is a fault of the state, which a merge only makes bigger, so the caller stops the sweep."""
        # Stamped on every write: an older build that takes over leaves it to age, which is how a later build knows to start over.
        s = {**s, "v2_at": self._clock_ms()}
        errors = _store_errors()
        if not loaded.exists:
            document = self._document(s, 1)             # built before any try: the size error must reach the caller
            try:
                await self._sp.update_sync_point(self._key, document)
            except errors as exc:
                error_class.log_failure(logger, "gitlab.deletion_state.write_failed", exc, level=logging.WARNING,
                                        include_error_text=False, sync_point_key=self._key)
                return None
            return LoadedState(s, 1, exists=True, fresh=False)
        mine, base = s, loaded
        for _attempt in range(2):
            rev = (base.rev or 0) + 1
            document = self._document(mine, rev)        # may raise StateTooLarge; never inside the try
            try:
                if await self._sp.update_sync_point_if(self._key, {"rev": base.rev}, document):
                    return LoadedState(mine, rev, exists=True, fresh=False)
                raised: BaseException | None = None
            except errors as exc:
                raised = exc
            try:
                raw = await self._sp.read_sync_point(self._key) or None
            except errors as exc:
                error_class.log_failure(logger, "gitlab.deletion_state.reread_failed", exc, level=logging.WARNING,
                                        include_error_text=False, sync_point_key=self._key,
                                        write_error_type=type(raised).__name__ if raised else "lost_race")
                return None
            current = decode_state(raw, self._clock_ms())
            if not current.exists:
                return None                              # removed while we ran: never re-created
            if raised is not None and raw is not None and raw.get("rev") == rev and raw.get("s") == document["s"]:
                return LoadedState(mine, rev, exists=True, fresh=False)   # the write committed before the error
            mine = mine if current.fresh else merge_states(mine, current.s, base.s)
            base = current
        logger.warning("The deletion-check state of %s was not written: lost the compare-and-set twice", self._key)
        return None
