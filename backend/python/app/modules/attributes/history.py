"""A record's change history: one document per record, kept by one pure function and written by compare-and-set.

The document, stored beside the record in the graph store (``IGraphDBProvider.read_record_histories`` and
``cas_record_histories``), holds:

- ``events``: transitions ``{k, f, t, at, by, src, o}``, oldest first by ``(at, src)``. ``k`` is a core field or catalog
  key; ``f`` and ``t`` are canonical ids, numbers, epoch-ms dates or short keywords (never labels, names or text); ``at``
  is the source's time; ``by`` is ``u:<raw id>`` or null; ``src`` names the source's own entry and item, stable on every
  read path of that source; ``o`` is ``source`` or ``observed``.
- ``cov``: per key, ``{from, o}``: events of that key at or after ``from`` are all held. Older ones may be held and are
  never served.
- ``capturedThrough``: the source version the capture has settled.

The store also keeps ``hrev``, the document's own counter: a write names the ``hrev`` it read and is refused when the
stored one moved. It is not the record's ``attrRev``: a history write bumps no record and starts no projection.

Every change goes through :func:`apply_history_change`: read, a pure function (:func:`merge`, :func:`erase_people`,
:func:`remove_keys`), compare-and-set on ``hrev``. No store computes a union.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.modules.attributes import claims
from app.modules.attributes.claims import (
    DERIVE_EPOCH,
    DERIVED_CHUNK,
    DERIVED_FROM,
    SOURCE_ATTRIBUTES,
    VALUES_AS_OF,
    ClaimWriteOutcome,
    decode_map,
    encode_map,
    write_claims,
)
from app.services.graph_db import page_budget
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

#: Release switch, off in the release that ships the store: that release writes no history, and deletes histories with
#: their records, so the release after it can turn capture on and still be rolled back by one release.
HISTORY_CAPTURE = False

#: Ceilings per record. A merge past either drops the oldest events and moves ``cov[k].from`` past them.
MAX_HISTORY_EVENTS = 2_000
MAX_HISTORY_BYTES = 262_144

#: Records per read or write statement.
MAX_HISTORY_IDS = 1_000

#: The wait before a compare-and-set round, after a refusal: uniform in [0, min(cap, base * 2**(round - 1))]. Writers refused
#: together would otherwise read and write again in step, and under load one of them lost every round.
CAS_BACKOFF_BASE_S = 0.01
CAS_BACKOFF_CAP_S = 0.25
#: A read page holds at most this many bytes of documents, whatever memory the process has.
MAX_READ_BYTES = 64 << 20
#: The read budget when the process cannot tell how much memory it may use.
FALLBACK_READ_BYTES = 16 << 20

#: The orphan sweep runs at least this often, so a history a delete left behind is gone within a day.
HISTORY_SWEEP_INTERVAL_S = 86_400

#: The person a history no longer names: an erased id in ``by``, ``f`` or ``t``.
ERASED = "u:erased"
PERSON_PREFIX = "u:"

SOURCE = "source"
OBSERVED = "observed"
_MODE_RANK = {OBSERVED: 0, SOURCE: 1}

EVENTS = "events"
COV = "cov"
CAPTURED_THROUGH = "capturedThrough"
HREV = "hrev"
_PERSON_FIELDS = ("by", "f", "t")
_EVENT_FIELDS = ("k", "f", "t", "at", "by", "src", "o")


class HistoryWriteConflict(RuntimeError):
    """Some histories were still changing after ``MAX_CAS_RETRIES`` rounds; the job retries them later."""

    def __init__(self, writer: str, pending: int) -> None:
        super().__init__(f"{writer}: {pending} history document(s) still changing after {claims.MAX_CAS_RETRIES} retries")
        self.writer = writer
        self.pending = pending


def empty() -> dict[str, Any]:
    return {EVENTS: [], COV: {}, CAPTURED_THROUGH: None}


def encode(doc: Mapping[str, Any]) -> str:
    """The stored text of a document: one encoding on every store, so its size is the same number everywhere."""
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def size(doc: Mapping[str, Any]) -> int:
    return len(encode(doc).encode())


def _event(raw: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(raw.get("src"), str) or not raw["src"]:
        raise ValueError("a history event needs its source's id in src")
    if not isinstance(raw.get("k"), str) or not raw["k"]:
        raise ValueError("a history event needs its key in k")
    if not isinstance(raw.get("at"), int) or isinstance(raw.get("at"), bool):
        raise ValueError("a history event needs its source time in at, epoch ms")
    if raw.get("o", SOURCE) not in _MODE_RANK:
        raise ValueError("a history event is source or observed")
    return {name: raw.get(name, SOURCE if name == "o" else None) for name in _EVENT_FIELDS}


def _holds_erased(value: object) -> bool:
    return value == ERASED or (isinstance(value, list) and ERASED in value)


def _same_src(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """One event of two that share a ``src``. They are equal by construction, except that a person erased in one copy stays
    erased: a page read before an erasure and merged after it must not bring the id back. Order does not matter."""
    first, second = sorted((a, b), key=encode)
    out = dict(first)
    for name in _PERSON_FIELDS:
        if _holds_erased(a.get(name)) or _holds_erased(b.get(name)):
            pick = a if _holds_erased(a.get(name)) else b
            out[name] = pick[name]
    return out


def _merge_cov(into: dict[str, dict[str, Any]], offered: Mapping[str, Mapping[str, Any]]) -> None:
    """Coverage per key is one interval up to now. A source mode wins over an observed one and starts the interval again;
    within one mode the earlier start wins (a back-fill reaches further back). A cut floor never moves back."""
    for key, raw in offered.items():
        start = raw.get("from")
        mode = raw.get("o", SOURCE)
        if mode not in _MODE_RANK or not isinstance(start, int):
            raise ValueError("a coverage entry is {from: epoch ms, o: source | observed}")
        held = into.get(key)
        if held is None or _MODE_RANK[mode] > _MODE_RANK[held["o"]]:
            into[key] = {"from": start, "o": mode, **({"cut": held["cut"]} if held and "cut" in held else {})}
        elif _MODE_RANK[mode] == _MODE_RANK[held["o"]]:
            held["from"] = min(held["from"], start)
    for entry in into.values():
        if "cut" in entry:
            entry["from"] = max(entry["from"], entry["cut"][0] + 1)


def _cut(doc: dict[str, Any]) -> int:
    """Drop the oldest events until the document is within both ceilings; the number dropped. Each key whose events were
    dropped is covered only after the newest of them."""
    events: list[dict[str, Any]] = doc[EVENTS]
    over_count = len(events) - MAX_HISTORY_EVENTS
    sizes = [len(encode(e).encode()) + 1 for e in events]
    total = size({**doc, EVENTS: []}) + sum(sizes) - (1 if events else 0)
    drop = 0
    while drop < len(events) and (drop < over_count or total > MAX_HISTORY_BYTES):
        total -= sizes[drop]
        drop += 1
    if not drop:
        return 0
    cov: dict[str, dict[str, Any]] = doc[COV]
    for gone in events[:drop]:
        entry = cov.setdefault(gone["k"], {"from": gone["at"] + 1, "o": gone["o"]})
        mark = [gone["at"], gone["src"]]
        entry["cut"] = max(entry.get("cut", mark), mark)
        entry["from"] = max(entry["from"], entry["cut"][0] + 1)
    doc[EVENTS] = events[drop:]
    return drop


def merge(
    doc: Mapping[str, Any] | None,
    events: Iterable[Mapping[str, Any]] = (),
    cov: Mapping[str, Mapping[str, Any]] | None = None,
    through: int | None = None,
) -> dict[str, Any]:
    """``doc`` with ``events`` added: the union by ``src``, sorted by ``(at, src)``, cut to the ceilings, with ``cov`` and
    ``through`` folded in. Any order and any replay of the same batches give the same document.

    Raises:
        ValueError: an event without ``src``, ``k`` or an integer ``at``, or a malformed coverage entry.
    """
    base = empty() if doc is None else {EVENTS: list(doc.get(EVENTS) or ()), COV: {k: dict(v) for k, v in (doc.get(COV) or {}).items()},
                                        CAPTURED_THROUGH: doc.get(CAPTURED_THROUGH)}
    by_src: dict[str, dict[str, Any]] = {e["src"]: dict(e) for e in base[EVENTS]}
    for raw in events:
        event = _event(raw)
        held = by_src.get(event["src"])
        by_src[event["src"]] = event if held is None else _same_src(held, event)
    base[EVENTS] = sorted(by_src.values(), key=lambda e: (e["at"], e["src"]))
    # an event at or before the newest one its key lost to a cut was dropped once and stays dropped: a replayed page
    # cannot grow it back
    base[EVENTS] = [e for e in base[EVENTS] if "cut" not in (c := base[COV].get(e["k"], {})) or [e["at"], e["src"]] > c["cut"]]
    if cov:
        _merge_cov(base[COV], cov)
    if through is not None:
        held_through = base[CAPTURED_THROUGH]
        base[CAPTURED_THROUGH] = through if held_through is None else max(held_through, through)
    dropped = _cut(base)
    if dropped:
        log_event(logger, "history.truncated", level=logging.DEBUG, reason="cut", events=dropped)
    return base


def erase_people(doc: Mapping[str, Any], raw_ids: Iterable[str]) -> dict[str, Any]:
    """``doc`` with each of ``raw_ids`` replaced by the tombstone wherever an event names it (``by``, ``f``, ``t``); the
    times and everything else stay."""
    gone = {f"{PERSON_PREFIX}{r}" for r in raw_ids if r}

    def scrub(value: object) -> object:
        if isinstance(value, str):
            return ERASED if value in gone else value
        if isinstance(value, list):
            return [ERASED if v in gone else v for v in value]
        return value

    return {**doc, EVENTS: [{**e, **{n: scrub(e.get(n)) for n in _PERSON_FIELDS}} for e in doc.get(EVENTS) or ()]}


def remove_keys(doc: Mapping[str, Any], keys: Iterable[str]) -> dict[str, Any]:
    """``doc`` without the events and coverage of ``keys``: keys that left the capture rule of their source."""
    drop = set(keys)
    return {**doc, EVENTS: [e for e in doc.get(EVENTS) or () if e["k"] not in drop],
            COV: {k: v for k, v in (doc.get(COV) or {}).items() if k not in drop}}


def covered_events(doc: Mapping[str, Any], key: str) -> list[dict[str, Any]]:
    """The events of ``key`` inside its coverage, oldest first: the only ones an answer may use."""
    entry = (doc.get(COV) or {}).get(key)
    if entry is None:
        return []
    return [e for e in doc.get(EVENTS) or () if e["k"] == key and e["at"] >= entry["from"]]


async def read_budget_bytes(graph: IGraphDBProvider) -> int:
    """Bytes one read page of documents may hold: a share of what this process can still use, within the store's
    per-transaction cap when it reports one, and never above ``MAX_READ_BYTES``."""
    budget = page_budget.process_memory_budget() or FALLBACK_READ_BYTES
    cap = await graph.transaction_memory_cap()
    if cap > 0:
        budget = min(budget, cap)
    return max(1, min(budget, MAX_READ_BYTES))


@dataclass
class HistoryWriteOutcome:
    written: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    cas_retries: int = 0


#: ``(record_id, stored document or None) -> new document``; returning the stored document unchanged writes nothing.
HistoryChange = Callable[[str, "Mapping[str, Any] | None"], "Mapping[str, Any] | None"]


async def read_histories(graph: IGraphDBProvider, org_id: str, record_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    """Every stored document of ``record_ids`` (``{record_id: {connectorId, doc, hrev}}``), read in pages bounded by ids
    and bytes. A record with no document is absent from the answer. A failed read raises."""
    budget = await read_budget_bytes(graph)
    out: dict[str, dict[str, Any]] = {}
    pending = list(dict.fromkeys(record_ids))
    while pending:
        page, pending = pending[:MAX_HISTORY_IDS], pending[MAX_HISTORY_IDS:]
        docs, not_returned = await graph.read_record_histories(org_id, page, max_bytes=budget)
        out.update(docs)
        pending = [*not_returned, *pending]
        if not docs and not_returned:
            raise RuntimeError("a history read returned nothing within its byte budget")
    return out


def cas_backoff(attempt: int) -> float:
    """Seconds to wait before compare-and-set round ``attempt`` (1 for the first retry): full jitter, bounded."""
    return random.uniform(0, min(CAS_BACKOFF_CAP_S, CAS_BACKOFF_BASE_S * 2 ** (attempt - 1)))


async def apply_history_change(
    graph: IGraphDBProvider,
    org_id: str,
    records: Mapping[str, str],
    change: HistoryChange,
    *,
    writer: str,
) -> HistoryWriteOutcome:
    """For each ``record_id -> connector_id`` of ``records``: read its document, compute the new one with ``change`` and
    write it under the ``hrev`` read; a refused write waits ``cas_backoff`` and is read and computed again, up to
    ``MAX_CAS_RETRIES`` rounds. A record that is gone, also one deleted while this runs, is reported in ``missing`` and gets
    no document: never an exception, and the other records are still written.

    Raises:
        HistoryWriteConflict: documents still refused after the last round.
    """
    outcome = HistoryWriteOutcome()
    pending = list(dict.fromkeys(records))
    refused_at: dict[str, int | None] = {}
    for attempt in range(claims.MAX_CAS_RETRIES + 1):
        if not pending:
            break
        if attempt:
            outcome.cas_retries += 1
            await asyncio.sleep(cas_backoff(attempt))
        stored = await read_histories(graph, org_id, pending)
        rows: list[tuple[str, str, dict[str, Any], int | None]] = []
        for record_id in pending:
            held = stored.get(record_id)
            expected = held[HREV] if held else None
            if record_id in refused_at and refused_at[record_id] == expected:
                # refused, and nothing has written it since: the record is gone (a write needs it to exist)
                outcome.missing.append(record_id)
                continue
            before = held["doc"] if held else None
            after = change(record_id, before)
            if after is None or (before is not None and encode(after) == encode(before)):
                outcome.unchanged.append(record_id)
                continue
            rows.append((record_id, records[record_id], dict(after), expected))
        if not rows:
            pending = []
            break
        written = set(await graph.cas_record_histories(org_id, rows))
        outcome.written.extend(r[0] for r in rows if r[0] in written)
        refused_at = {r[0]: r[3] for r in rows if r[0] not in written}
        pending = list(refused_at)
    if pending:
        log_event(logger, "history.merge.conflict", level=logging.WARNING, writer=writer, pending=len(pending),
                  cas_retries=outcome.cas_retries)
        raise HistoryWriteConflict(writer, len(pending))
    log_event(logger, "history.merge", level=logging.DEBUG, writer=writer, records=len(outcome.written),
              unchanged=len(outcome.unchanged), missing=len(outcome.missing), cas_retries=outcome.cas_retries)
    return outcome


async def merge_histories(
    graph: IGraphDBProvider,
    org_id: str,
    batches: Mapping[str, tuple[str, Sequence[Mapping[str, Any]], Mapping[str, Mapping[str, Any]] | None, int | None]],
    *,
    writer: str,
) -> HistoryWriteOutcome:
    """Merge ``record_id -> (connector_id, events, cov, through)`` into the stored documents. Writes nothing while
    ``HISTORY_CAPTURE`` is off."""
    if not HISTORY_CAPTURE:
        return HistoryWriteOutcome(unchanged=list(batches))
    return await apply_history_change(
        graph, org_id, {r: b[0] for r, b in batches.items()},
        lambda r, doc: merge(doc, batches[r][1], batches[r][2], batches[r][3]), writer=writer)


# Who reads a history. A principal class reads a key's history only where the source shows that class the change
# history of the key, and the actor only where the source shows that class who made the change. A connector or class
# not declared here reads nothing: it is restricted until its adapter says otherwise.


@dataclass(frozen=True)
class HistoryAudience:
    """The principal classes a connector shows history to, and those it shows the actor to."""

    history: frozenset[str]
    actor: frozenset[str]


HISTORY_AUDIENCE: dict[str, HistoryAudience] = {
    "JIRA": HistoryAudience(history=frozenset({"project_user"}), actor=frozenset({"project_user"})),
    "ZENDESK": HistoryAudience(history=frozenset({"agent"}), actor=frozenset({"agent"})),
    "SALESFORCE": HistoryAudience(history=frozenset({"record_reader"}), actor=frozenset({"record_reader"})),
    "LINEAR": HistoryAudience(history=frozenset({"team_member"}), actor=frozenset({"team_member"})),
    "CONFLUENCE": HistoryAudience(history=frozenset({"page_viewer"}), actor=frozenset({"page_viewer"})),
    "DRIVE": HistoryAudience(history=frozenset({"writer"}), actor=frozenset({"writer"})),
    "GITHUB": HistoryAudience(history=frozenset({"repo_reader"}), actor=frozenset({"repo_reader"})),
}


def readable(
    doc: Mapping[str, Any],
    *,
    connector: str,
    principal_class: str,
    readable_keys: Iterable[str],
) -> dict[str, Any]:
    """What ``principal_class`` may read of ``doc``: the events and coverage of the keys it holds a field grant on
    (``readable_keys``), and the actor only where the source shows it the actor. Nothing for a connector or class the
    source is not known to show history to."""
    audience = HISTORY_AUDIENCE.get(connector)
    if audience is None or principal_class not in audience.history:
        return empty()
    keys = set(readable_keys)
    show_actor = principal_class in audience.actor
    events = [e if show_actor else {**e, "by": None} for e in doc.get(EVENTS) or () if e["k"] in keys]
    return {EVENTS: events, COV: {k: v for k, v in (doc.get(COV) or {}).items() if k in keys},
            CAPTURED_THROUGH: doc.get(CAPTURED_THROUGH)}


# The derive guard. Keys derived from a history are claims in the reserved values chunk, written with the pair
# (derive epoch, hrev) they were derived from. The epoch moves when an input other than the history changes (the status
# map, a derived key's definition, the derive code); hrev moves on every history write and never restarts while the
# record lives, since a document is removed only with its record. A write whose pair is not above the stored one is
# skipped, so an older derive never lands over a newer one and an epoch move re-derives at an unchanged hrev.


def stored_derive_pair(values_as_of: Mapping[str, Any]) -> tuple[int, int] | None:
    epoch, hrev = values_as_of.get(DERIVE_EPOCH), values_as_of.get(DERIVED_FROM)
    if isinstance(epoch, int) and isinstance(hrev, int):
        return epoch, hrev
    return None


def derive_is_current(values_as_of: Mapping[str, Any], epoch: int, hrev: int) -> bool:
    """Whether the stored derive already covers ``(epoch, hrev)``: the guard's skip and reconcile's test."""
    stored = stored_derive_pair(values_as_of)
    return stored is not None and stored >= (epoch, hrev)


#: ``(record_id, history document or None, node) -> {key: value}``: the derived keys of one record.
Derive = Callable[[str, "Mapping[str, Any] | None", Mapping[str, Any]], Mapping[str, Any]]


async def write_derived(
    graph: IGraphDBProvider,
    org_id: str,
    collection: str,
    record_ids: Sequence[str],
    *,
    read_epoch: Callable[[], Awaitable[int]],
    derive: Derive,
    derived_keys: Iterable[str],
    writer: str,
) -> ClaimWriteOutcome:
    """Write the derived keys of ``record_ids`` through ``claims.write_claims``. Every round reads the epoch, then the
    histories, and writes a record only when (epoch, its ``hrev``) is above the stored pair; it replaces the keys of
    ``derived_keys`` and sets the guard entries and the chunk's ``capturedThrough``."""
    owned = set(derived_keys)
    state: dict[str, Any] = {}

    async def before_round(keys: list[str]) -> None:
        state["epoch"] = await read_epoch()
        state["docs"] = await read_histories(graph, org_id, keys)

    def mutate(key: str, node: Mapping[str, Any]) -> dict[str, Any] | None:
        held = state["docs"].get(key)
        hrev = held[HREV] if held else 0
        as_of = decode_map(node, VALUES_AS_OF)
        if derive_is_current(as_of, state["epoch"], hrev):
            return None
        doc = held["doc"] if held else None
        attrs = {k: v for k, v in decode_map(node, SOURCE_ATTRIBUTES).items() if k not in owned}
        attrs.update({k: v for k, v in derive(key, doc, node).items() if k in owned})
        as_of.update({DERIVE_EPOCH: state["epoch"], DERIVED_FROM: hrev,
                      str(DERIVED_CHUNK): doc.get(CAPTURED_THROUGH) if doc else None})
        return {SOURCE_ATTRIBUTES: encode_map(attrs), VALUES_AS_OF: encode_map(as_of)}

    return await write_claims(graph, collection, record_ids, mutate, writer=writer, before_round=before_round)
