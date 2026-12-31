"""Citation sources journaled with the calls that produced them (PA-8).

Legacy tools keep what citations are built from in the request's
``tool_state``: the reference numbers the model saw (``citation_ref_mapper``),
record short ids (``record_id_shortener``), the records and blocks
(``virtual_record_id_to_result``, ``final_results``, ``tool_records``), the
record ids navigation surfaced (``known_record_ids``, and in order with their
names ``known_record_names``, which an unresolved fetch shows), the records
fetched with selection and web records; an opted-in run's auxiliary model calls
(the ``usage_ledger`` its ``run_usage`` frame counts) and the MCP servers the
answer's sign-in card lists (``mcp_sign_in_needed``) ride along. That
state lives in one process. A durable run journals what each call added, as
``x.pipeshub.citations.recorded`` with the call's outcome (and what the
pre-run steps added, with the pre-run commit), and a resumed attempt on
another worker replays those deltas before it runs anything, so the answer's
citations, the numbers the model already cites and the ids it passes to
tools resolve as in an uninterrupted run.
"""

from __future__ import annotations

import hashlib
import json
import traceback
from copy import copy
from typing import TYPE_CHECKING, Any, cast

from app.harness.contracts.generated.pipeshub.event_catalog import EVENT_MODELS
from app.harness.grounding import SEARCHABLE_WORDS_KEY, searchable_words
from app.models.citation_source import is_live_record_id
from app.utils.record_access import read_as_agent
from app.web.addresses import WEB_ADDRESSES_KEY, WebAddresses, web_addresses
from harness_core.contracts import canonical_json, validate_contract
from harness_core.journal.bounds import CONTAINER_MAX_ITEMS, json_items
from harness_core.journal.types import NewEvent
from harness_core.kernel.core.usage_source import MAIN_SOURCE
from harness_core.kernel.durable.driver import (
    _journal_usage,  # pyright: ignore[reportPrivateUsage]
)
from harness_core.logs import HarnessLog

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from pydantic import BaseModel, JsonValue

    from app.harness.labels import LabelSource
    from harness_core.journal.types import JournalEvent

EVENT = "x.pipeshub.citations.recorded"
# A child run's citation sources in its result document (a fresh journal's first delta), adopted by its parent.
CHILD_SOURCES_KEY = "x.pipeshub.citations"
# The opt-in measurement frames (``includeRetrievalContext``) as the presenter journals them.
TELEMETRY_EVENT = "x.pipeshub.telemetry.recorded"


# One delta as journaled. Tool output fills it (a page's blocks, a tool's records), and a journal write over the content
# store's 8 MiB is refused (WP-62); past this the newest blocks are not recorded, and cannot be cited after a resume.
DELTA_MAX_BYTES = 4 * 1024 * 1024
# What one delta may hold of the array items and object keys Node reads in a commit (``COMMIT_EVENTS_MAX_ITEMS``): the
# rest is for the outcome and the run's ending, which may have to commit with it.
DELTA_MAX_ITEMS = 60_000
# What one field of a delta may hold: a place is left for the entry that says something is missing (``_LeftOut``).
_FIELD_MAX_ITEMS = CONTAINER_MAX_ITEMS - 1
# What a stub may hold of a delta's bounds: one over either (its attributes, say) keeps only who wrote it.
_STUB_MAX_ITEMS = 1_000
_STUB_MAX_BYTES = 64 * 1024
# What indexing keeps on a block for itself and nothing reads after retrieval: a source file's unresolved references and
# name tables (the code graph reads them from the stored record), a table row's second copy of its cells.
_INDEXING_CODE_KEYS = ("pending_edges", "type_table", "macro_table")
_INDEXING_ROW_KEY = "cell_details"
# Dropped from in this order: the blocks first, then whole records (a record's blob holds the document's blocks) and
# the citation refs, which nothing upstream bounds either.
_BOUNDED_FIELDS = ("webRecords", "toolRecords", "finalResults", "webLinks", "records", "refs")
# Lists that hold ids, not content, cut last: nothing in the delta can stand in for what goes, so it is incomplete.
_ID_FIELDS = ("knownRecordNames", "shortIds", "fetchSelectedRecords", "skillLabels", "knownRecordIds")
# The fields a call's label and integrity are read from (``labels.citation_sources``, ``provenance.untrusted_in``).
_SOURCE_FIELDS = frozenset({"toolRecords", "finalResults", "records"})
# All that a delta's label is read from: those, the bare ids and the labels of earlier-written content.
_LABELLED_FIELDS = _SOURCE_FIELDS | {"knownRecordIds", "skillLabels"}
# What a trimmed web record keeps: enough to say a web page was read.
_WEB_STUB_KEYS = ("url", "sourceKind", "origin")
# What says who wrote an entry (``provenance.source_label``).
_WRITER_KEYS = ("connector", "connector_name", "connectorName", "sourceKind", "origin")
# A trimmed record or block keeps what names it (ids, connector, kind, publication, attributes), not what it says.
_CONTENT_KEYS = frozenset({"content", "block_containers", "blocks", "data", "text"})
_STUB_VALUE_MAX_BYTES = 1024
# What the blocks trimmed in one delta may keep, together, of the words grounding matches (``searchable_words``): room
# for some hundred full blocks, and a small part of what the excerpts an answer cites have.
STUB_WORDS_MAX_BYTES = 256 * 1024
# What ``labels.classify_record`` and ``provenance.source_label`` read: kept in a stub whatever its length.
_LABEL_KEYS = frozenset({
    "recordId", "record_id", "id", "_key",
    "connector", "connector_name", "connectorName", "connectorId", "connector_id",
    "sourceKind", "origin", "externalRecordId", "external_record_id",
    "publicationId", "publication_id", "recordType", "record_type", "attributes",
})
# Marks an entry the trim cut down: labels read it, ``restore`` leaves it out of the tools' state.
TRIMMED_KEY = "trimmed"
# The tool-state key that holds the trimmed entries a run restored or adopted, apart from the content the tools read,
# so the run's later citation data (a child's export to its parent among it) names them too.
STUBS_STATE_KEY = "citation_stubs"
# What a ``CitationJournal`` holds besides its place in the state: a delta that fails puts only that place back.
_NOT_COUNTED = frozenset({"_context", "_registry", "_log"})


def _stub(entry: dict[str, Any], *, mark: bool = True) -> dict[str, Any]:
    """``entry`` without its content: every short value but the content keys, ``metadata`` likewise. A block's
    ``searchable_words`` are added apart (``_StubWords``)."""
    out: dict[str, Any] = {}
    for key, value in entry.items():
        if key in _LABEL_KEYS:
            out[key] = value
            continue
        if key in _CONTENT_KEYS or (isinstance(value, str) and len(value) > _STUB_VALUE_MAX_BYTES):
            continue
        if key == "metadata" and isinstance(value, dict):
            out[key] = _stub(cast("dict[str, Any]", value), mark=False)
        elif isinstance(value, str | int | float | bool) or value is None:
            out[key] = value  # a short scalar: no need to encode it to know it fits
        elif len(canonical_json(value)) <= _STUB_VALUE_MAX_BYTES:
            out[key] = value
    if mark:
        out[TRIMMED_KEY] = True
    return out


def _entries(data: dict[str, Any], field: str) -> list[tuple[Any, Any]]:
    """``(key, entry)`` of a list or dict field, newest first; but the newest ref, which always stays: a resumed run
    numbers on from it, so no number is given twice."""
    items = data.get(field)
    if isinstance(items, dict):
        return [(k, items[k]) for k in reversed(items)]
    if isinstance(items, list):
        last = len(items) - (2 if field == "refs" else 1)
        return [(i, items[i]) for i in range(last, -1, -1)]
    return []


def _cut_down(field: str, entry: dict[str, Any]) -> dict[str, Any]:
    """``entry`` as its stub; one whose names alone are too many keeps only who wrote it, which reads as incomplete."""
    stub = _web_stub(entry) if field == "webRecords" else _stub(entry)
    if json_items(stub)[0] <= _STUB_MAX_ITEMS and len(canonical_json(stub)) <= _STUB_MAX_BYTES:
        return stub
    metadata = entry.get("metadata")
    written = cast("dict[str, Any]", metadata) if isinstance(metadata, dict) else {}
    return {**{k: v for k in _WRITER_KEYS if isinstance(v := written.get(k) or entry.get(k), str)}, TRIMMED_KEY: True}


class _StubWords:
    """Gives a trimmed block the words grounding matches it on, within ``STUB_WORDS_MAX_BYTES`` for the delta. Node's
    redaction of a deleted record keeps only ``_LABEL_KEYS``, so the words go with the record."""

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data
        self._room = STUB_WORDS_MAX_BYTES - sum(_size(block[SEARCHABLE_WORDS_KEY]) for _, block in self._holders())

    def _holders(self) -> list[tuple[int, dict[str, Any]]]:
        blocks = self._data.get("finalResults")
        return [(i, b) for i, b in enumerate(blocks or ()) if isinstance(b, dict) and SEARCHABLE_WORDS_KEY in b]

    def _take(self, at: int, block: dict[str, Any]) -> int:
        """The block at ``at`` without its words, as a copy: a restored stub is the run's own. The bytes that freed."""
        rest = {key: value for key, value in block.items() if key != SEARCHABLE_WORDS_KEY}
        self._data["finalResults"][at] = rest
        return _size(block) - _size(rest)

    def cut_down(self, field: str, entry: dict[str, Any]) -> dict[str, Any]:
        """``_cut_down``, with the entry's words when it is a block, they fit and the stub is still the smaller."""
        stub = _cut_down(field, entry)
        if field != "finalResults":
            return stub
        held = entry.get(SEARCHABLE_WORDS_KEY)
        words = held if isinstance(held, str) else searchable_words(entry)
        size = _size(words)
        worded = {**stub, SEARCHABLE_WORDS_KEY: words}
        # An entry that is a stub already has its words counted.
        if (size > self._room and not isinstance(held, str)) or _size(worded) >= _size(entry):
            return stub
        if not isinstance(held, str):
            self._room -= size
        return worded

    def hold(self) -> None:
        """Takes the oldest words out until the rest fit: stubs of several deltas, each within the bound, come together
        in what a resumed run or a child exports."""
        for at, block in self._holders():
            if self._room >= 0:
                return
            self._room += _size(block[SEARCHABLE_WORDS_KEY])
            _ = self._take(at, block)

    def drop(self) -> int:
        """Takes every block's words out; the bytes that freed."""
        return sum(self._take(at, block) for at, block in self._holders())


class _LeftOut:
    """What the entries a bound drops leave in the delta, so that none goes unnoticed: the record id of each joins
    ``knownRecordIds``; when it has none, the bare id is not the same source or that list is full, the delta says it is
    incomplete (an entry that names nothing, which every reader of its sources takes as a source nobody can check)."""

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data
        self._seen = set(data.get("knownRecordIds") or ())
        self._lost: dict[LabelSource, bool] = {}
        self.incomplete = False

    def note(self, entry: object) -> str | None:
        """Accounts for the dropped ``entry``; the record id it added to ``knownRecordIds``, if it did."""
        from app.harness.labels import classify_record

        record_id = _named_id(entry)
        if record_id is not None:
            if record_id in self._seen:
                return None
            named = self._data.setdefault("knownRecordIds", [])
            if len(named) < CONTAINER_MAX_ITEMS:
                self._seen.add(record_id)
                named.append(record_id)
                return record_id
        metadata = entry.get("metadata") if isinstance(entry, dict) else None
        source = classify_record(metadata if isinstance(metadata, dict) else entry) if isinstance(entry, dict) else None
        if source is None:
            self.incomplete = True
        elif source != "web":  # a web page names no record
            self._lost[source] = self._lost.get(source, False) or bool(source.attributes)
        return None

    def mark(self) -> bool:
        """Marks the delta when a source it dropped is named by nothing it kept; whether it added the mark."""
        from app.harness.labels import citation_sources

        if self._lost and not self.incomplete:
            kept = {source: bool(source.attributes) for source in citation_sources({**self._data, "skillLabels": None}).sources}
            self.incomplete = any(s not in kept or (attributed and not kept[s]) for s, attributed in self._lost.items())
        mark = {TRIMMED_KEY: True}
        if not self.incomplete or mark in (tools := self._data.setdefault("toolRecords", [])):
            return False
        tools.append(mark)
        return True


def _drop_while(
    over: Callable[[], bool], data: dict[str, Any], fields: Sequence[str], drop: Callable[[str, Any, Any], None]
) -> None:
    """Drops the newest entries of ``fields`` while ``over``: first those a bare id can stand in for. The first entry
    of each outside-written source stays."""
    if not over():
        return
    keep = _first_outsiders(data)
    for nameable in (True, False):
        for field in fields:
            for key, entry in _entries(data, field):
                if not over():
                    return
                if id(entry) in keep or (nameable and field in _SOURCE_FIELDS and _named_id(entry) is None):
                    continue
                drop(field, key, entry)


def _halve_ids(over: Callable[[], bool], data: dict[str, Any], left: _LeftOut) -> int:
    """Cuts the lists of ids to their newer half while ``over``; how many went. The last short id stays,
    as the newest ref does."""
    cut = 0
    for field in _ID_FIELDS:
        while len(data.get(field) or ()) > (field == "shortIds") and over():
            half = (len(data[field]) + 1) // 2
            data[field] = data[field][half:]
            left.incomplete = True
            cut += half
    return cut


def _bound_items(data: dict[str, Any]) -> int:
    """Trims ``data`` toward ``DELTA_MAX_ITEMS`` in place; how many entries it trimmed.

    A record's blob holds nearly all of them, so whole records go down to their stub first, the largest first: the
    blocks a search answered (``finalResults``) keep the text an answer cites. An entry with a longer array than Node
    reads always goes down to its stub, and a field with more entries than that loses its newest. What is dropped is
    accounted for (``_LeftOut``)."""
    total, longest = json_items(data)
    if total <= DELTA_MAX_ITEMS and longest <= _FIELD_MAX_ITEMS:
        return 0
    trimmed = 0
    for field in _ID_FIELDS:
        # The newest are kept: the names are in the order shown, and the last short id is where numbering goes on.
        listed = data.get(field) or []
        kept = [e for e in listed if json_items(e)[1] <= CONTAINER_MAX_ITEMS][-CONTAINER_MAX_ITEMS:]
        if len(kept) < len(listed):
            data[field] = kept
            trimmed += len(listed) - len(kept)
    left = _LeftOut(data)
    left.incomplete = trimmed > 0

    def drop(field: str, key: Any, entry: Any) -> None:  # noqa: ANN401 - a JSON value
        nonlocal total, trimmed
        del data[field][key]
        total -= json_items(entry)[0] + 1
        trimmed += 1
        if field in _SOURCE_FIELDS and left.note(entry) is not None:
            total += 1

    for field in _BOUNDED_FIELDS:
        _drop_while(lambda f=field: len(data.get(f) or ()) > _FIELD_MAX_ITEMS, data, (field,), drop)
    total, _ = json_items(data)
    words = _StubWords(data)
    most = DELTA_MAX_ITEMS - 4  # room for what ``mark`` adds, and the key of ``knownRecordIds``
    entries: list[tuple[bool, int, bool, str, Any, Any]] = []
    for field in ("records", "toolRecords", "webRecords", "finalResults"):
        for key, entry in _entries(data, field):
            items, longest = json_items(entry)
            fits = longest <= CONTAINER_MAX_ITEMS
            if isinstance(entry, dict):
                entries.append((field not in ("records", "toolRecords"), -items, fits, field, key, entry))
            elif not fits:
                drop(field, key, entry)
    for _, items, fits, field, key, entry in sorted(entries, key=lambda e: e[:2]):
        if fits and total <= most:
            continue
        stub = words.cut_down(field, entry)
        saved = -items - json_items(stub)[0]
        if saved > 0:
            data[field][key] = stub
            total -= saved
            trimmed += 1
    fields = ("webLinks", "refs", "webRecords", "toolRecords", "records", "finalResults")
    _drop_while(lambda: total > most, data, fields, drop)
    if total > most:
        trimmed += _halve_ids(lambda: json_items(data)[0] > most, data, left)
    left.mark()
    return trimmed


def _web_stub(entry: dict[str, Any]) -> dict[str, Any]:
    return {**{k: entry[k] for k in _WEB_STUB_KEYS if k in entry}, TRIMMED_KEY: True}


def _named_id(entry: object) -> str | None:
    """The record id a bare ``knownRecordIds`` entry can stand in for ``entry`` with; ``None`` when it cannot."""
    from app.harness.labels import classify_record

    if not isinstance(entry, dict):
        return None
    metadata = entry.get("metadata")
    record = cast("dict[str, Any]", metadata) if isinstance(metadata, dict) else entry
    source = classify_record(record)
    if source is None or source == "web":
        return None
    record_id = next((v for k in ("recordId", "record_id", "id", "_key") if isinstance(v := record.get(k), str) and v), None)
    # Only where the bare id names the same source: a publication, attributes or another kind would be lost.
    same = record_id is not None and not source.attributes and classify_record({"id": record_id}) == source
    return record_id if same else None


def _first_outsiders(data: dict[str, Any]) -> set[int]:
    """The first entry naming each outside-written source, in ``untrusted_in``'s order: kept, so it reads the same."""
    from app.harness.knowledge.provenance import source_label

    seen: set[str] = set()
    first: set[int] = {id(entry) for entry in (data.get("webRecords") or [])[:1]}
    for field in ("records", "toolRecords", "finalResults"):
        items = data.get(field)
        for entry in items.values() if isinstance(items, dict) else items if isinstance(items, list) else ():
            if not isinstance(entry, dict):
                continue
            metadata = entry.get("metadata")
            label = source_label(cast("dict[str, Any]", metadata) if isinstance(metadata, dict) else entry)
            if label is None and isinstance(metadata, dict):
                label = source_label(entry)
            if label is not None and label not in seen:
                seen.add(label)
                first.add(id(entry))
    return first


def _size(value: object) -> int:
    """The bytes ``value`` takes in the journal, near enough for a bound: a float may be written a few characters longer
    or shorter. ``canonical_json`` is ten times slower, and a delta can hold a large file."""
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


def _bound(data: dict[str, Any]) -> tuple[int, int, int]:
    """Trims ``data`` toward ``DELTA_MAX_BYTES`` in place; ``(entries trimmed, bytes before, bytes after)``.

    In turn, while it is over: web records go down to their address; records, blocks and tool records go down to a
    stub that names them as the whole entry did (``_stub``), a block's with its ``searchable_words``; the newest web
    links and refs go. Only if the stubs still do not fit, those words go, then the newest stubs (``_drop_while``),
    then ids, each accounted for (``_LeftOut``).
    """
    before = size = _size(data)
    if size <= DELTA_MAX_BYTES:
        _ = canonical_json(data)  # what the journal cannot hold fails here, not in the commit
        return 0, before, size
    trimmed = 0
    left = _LeftOut(data)
    words = _StubWords(data)
    most = DELTA_MAX_BYTES - 64  # room for what ``mark`` adds

    def swap(field: str, key: Any, stub: Any, saved: int) -> None:  # noqa: ANN401 - a JSON value
        nonlocal size, trimmed
        size -= saved
        data[field][key] = stub
        trimmed += 1

    def drop(field: str, key: Any, entry: Any) -> None:  # noqa: ANN401 - a JSON value
        nonlocal size, trimmed
        items = data[field]
        del items[key]
        size -= _size(entry) + (_size(key) + 1 if isinstance(items, dict) else 0)
        size -= 1 if items else 0  # the comma that went with it
        trimmed += 1
        first = "knownRecordIds" not in data
        if field in _SOURCE_FIELDS and (record_id := left.note(entry)) is not None:
            named = data["knownRecordIds"]
            size += _size(record_id) + (1 if len(named) > 1 else 0) + (len(',"knownRecordIds":[]') if first else 0)

    for field in _BOUNDED_FIELDS:
        for key, entry in _entries(data, field):
            if size <= most:
                break
            if field == "webRecords" or field in _SOURCE_FIELDS:
                if isinstance(entry, dict) and not entry.get(TRIMMED_KEY):
                    stub = words.cut_down(field, entry)
                    saved = _size(entry) - _size(stub)
                    if saved > 0:
                        swap(field, key, stub, saved)
            else:
                drop(field, key, entry)
    if size > most:  # a source's name before the words of any
        size -= words.drop()
    _drop_while(lambda: size > most, data, ("webRecords", "toolRecords", "finalResults", "records"), drop)
    if size > most:
        trimmed += _halve_ids(lambda: _size(data) > most, data, left)
        size = _size(data)
    if left.mark():
        size = _size(data)
    _ = canonical_json(data)
    return trimmed, before, size


def untrimmed(data: Mapping[str, Any]) -> dict[str, Any]:
    """``data`` as a restore or a parent's adoption applies it: the entries the trim cut down are left out (they name
    a source, not content to cite, and would take a whole entry's place), and their record ids join
    ``knownRecordIds``, so the run's tool state still holds every record it read."""
    out = dict(data)
    known = data.get("knownRecordIds")
    named: list[str] = list(known) if isinstance(known, list) else []
    for field in ("records", "finalResults", "toolRecords", "webRecords"):
        items = data.get(field)
        if not isinstance(items, dict | list):
            continue
        entries = items.items() if isinstance(items, dict) else enumerate(items)
        kept = {k: v for k, v in entries if not (isinstance(v, dict) and v.get(TRIMMED_KEY))}
        for v in items.values() if isinstance(items, dict) else items:
            record_id = _any_id(v) if isinstance(v, dict) and v.get(TRIMMED_KEY) else None
            # A live id alone names nothing checkable: it would make the delta's label incomplete.
            if record_id is not None and not is_live_record_id(record_id) and record_id not in named:
                named.append(record_id)
        out[field] = kept if isinstance(items, dict) else list(kept.values())
    if named:
        out["knownRecordIds"] = named
    return out


def restore_known(state: dict[str, Any], data: Mapping[str, Any]) -> None:
    """A delta's ``knownRecordIds`` back into the tools' state, those a call only counted apart (``counted_in``), and what
    its figures rest on: an empty id is the mark of ``note_unnamed``, never a record."""
    from app.harness.labels import TALLIED, counted_in
    from app.modules.agents.privacy.ledger import (
        note_unnamed,
        remember_counted,
        remember_tallied,
    )

    if tallied := counted_in(data, skill=TALLIED):
        remember_tallied(state, tallied)
    if not data.get("knownRecordIds"):
        return
    ids, counted = cast("list[object]", data["knownRecordIds"]), counted_in(data)
    remember_counted(state, counted)
    current = state.get("known_record_ids")
    state["known_record_ids"] = (current if isinstance(current, set) else set()) | {str(i) for i in ids if i} - counted
    if "" in ids:
        note_unnamed(state)


def trimmed_only(data: Mapping[str, Any]) -> dict[str, Any]:
    """The entries of ``data`` the trim cut down, by field: what ``untrimmed`` leaves out of the tools' state."""
    out: dict[str, Any] = {}
    for field in ("records", "finalResults", "toolRecords", "webRecords"):
        items = data.get(field)
        if isinstance(items, dict):
            kept: Any = {k: v for k, v in items.items() if isinstance(v, dict) and v.get(TRIMMED_KEY)}
        elif isinstance(items, list):
            kept = [v for v in items if isinstance(v, dict) and v.get(TRIMMED_KEY)]
        else:
            continue
        if kept:
            out[field] = kept
    return out


def keep_stubs(state: dict[str, Any], data: Mapping[str, Any]) -> None:
    """The trimmed entries of ``data`` into ``state``'s citation-only store (``STUBS_STATE_KEY``)."""
    stubs = trimmed_only(data)
    if not stubs:
        return
    kept = state.setdefault(STUBS_STATE_KEY, {})
    for field, entries in stubs.items():
        if isinstance(entries, dict):
            kept[field] = {**kept.get(field, {}), **entries}
        else:
            kept[field] = [*kept.get(field, []), *entries]


def _any_id(entry: dict[str, Any]) -> str | None:
    metadata = entry.get("metadata")
    record = cast("dict[str, Any]", metadata) if isinstance(metadata, dict) else entry
    if str(record.get("sourceKind") or "").strip().lower() == "chat":
        return None  # a chat message's id is no record's: listed as one, it would be checked as one
    return next((v for k in ("recordId", "record_id", "id", "_key") if isinstance(v := record.get(k), str) and v), None)


def bound_delta(data: dict[str, Any], *, log: HarnessLog, call_id: str | None = None) -> None:
    """``data`` held to ``DELTA_MAX_ITEMS`` and ``DELTA_MAX_BYTES`` in place, logged whenever it was over."""
    _StubWords(data).hold()
    trimmed_items = _bound_items(data)
    if trimmed_items:
        log.warning(
            "citations.delta_items_bounded",
            callId=call_id,
            trimmed=trimmed_items,
            maxItems=DELTA_MAX_ITEMS,
            itemsAfter=json_items(data)[0],
        )
    trimmed, before, after = _bound(data)
    if before > DELTA_MAX_BYTES:
        log.warning(
            "citations.delta_bounded",
            callId=call_id,
            trimmed=trimmed,  # stubbed or dropped
            maxBytes=DELTA_MAX_BYTES,
            bytesBefore=before,
            bytesAfter=after,
            fit=after <= DELTA_MAX_BYTES,
        )


def _plain(value: object) -> Any:  # noqa: ANN401 - JSON-safe copy of tool state
    return json.loads(json.dumps(value, default=str))


# What a value the journal cannot hold raises (NaN, a whole number past 2^53, a lone surrogate, a schema's refusal, a
# loop): ``CanonicalJsonError`` and pydantic's ``ValidationError`` are ``ValueError``s.
_UNRECORDABLE = (ValueError, TypeError, RecursionError)


def _checked(data: dict[str, Any]) -> dict[str, Any]:
    """``data`` as the event's schema takes it; raises one of ``_UNRECORDABLE``."""
    clean = _plain(data)
    _ = validate_contract(cast("type[BaseModel]", EVENT_MODELS[EVENT].model_fields["data"].annotation), clean)
    return clean


def _named_only(entry: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """What names ``entry`` (its label keys, ``metadata`` likewise), and whether all of that could be kept."""
    out: dict[str, Any] = {}
    whole = True
    for key, value in entry.items():
        if key == "metadata" and isinstance(value, dict):
            out[key], kept = _named_only(cast("dict[str, Any]", value))
            whole = whole and kept
        elif key in _LABEL_KEYS or key == "url":
            try:
                clean = _plain(value)
                _ = canonical_json(clean)
                out[key] = clean
            except Exception:  # an object's own text may raise anything
                whole = False
    return out, whole


def _recorded(entry: object, plain_of: Callable[[object], Any]) -> tuple[dict[str, Any] | None, bool]:
    """``(entry, named)`` for one record or block, copied by ``plain_of``. One the journal cannot hold is recorded as a
    trimmed entry, by what names it, so it costs the others nothing; ``named`` is false when even that cannot say what
    was read."""
    try:
        plain = plain_of(entry)
        _ = canonical_json(plain)
        if isinstance(plain, dict):
            return plain, True
    except Exception:  # an object's own text may raise anything
        pass
    if not isinstance(entry, dict):
        return None, False
    stub, whole = _named_only(cast("dict[str, Any]", entry))
    return {**stub, TRIMMED_KEY: True}, whole


def _ids_in(field: str, value: object) -> list[str]:
    """The record ids a source field names that the journal can hold."""
    if field not in _SOURCE_FIELDS and field != "knownRecordIds":
        return []
    entries = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    ids = [_any_id(e) if isinstance(e, dict) else e for e in entries]
    return [i for i in ids if isinstance(i, str) and i and i.isprintable()]


def _numbers_in(entries: list[dict[str, str]]) -> list[dict[str, str]]:
    """The refs or short ids the journal can hold; the newest in any case, its text made readable: a resumed run numbers
    on from it, so no number is given twice."""
    clean = [{key: str(text).encode("utf-8", "replace").decode() for key, text in entry.items()} for entry in entries]
    return [c for i, c in enumerate(clean) if c == entries[i] or i == len(clean) - 1]


def _salvaged(data: Mapping[str, Any]) -> dict[str, Any]:
    """What can be recorded of a delta that cannot be recorded whole: the fields that can, the record ids of those that
    cannot, and an empty id, which says something was read that no id names (``note_unnamed``). The state the delta
    came from has moved on, so nothing else would say the call read anything."""
    kept: dict[str, Any] = {}
    ids: list[str] = []
    for field, value in data.items():
        try:
            clean = _checked({field: value})
            _ = canonical_json(clean)
        except _UNRECORDABLE:
            if field in ("refs", "shortIds"):
                kept[field] = _numbers_in(value)
            else:
                ids.extend(_ids_in(field, value))
        else:
            kept.update(clean)
    kept["knownRecordIds"] = list(dict.fromkeys(["", *(kept.get("knownRecordIds") or []), *ids]))
    return kept


def citations_event(data: Mapping[str, Any], *, log: HarnessLog) -> NewEvent:
    """One delta as its journal event. One the event's schema refuses is never left out (``_salvaged``)."""
    try:
        clean = _checked(dict(data))
    except _UNRECORDABLE as exc:
        log.warning("presentation.dropped", eventType=EVENT, reason="schema", errorType=type(exc).__name__)
        clean = _salvaged(data)
        bound_delta(clean, log=log)
    return NewEvent(EVENT, clean, critical=False)


def _plain_record(value: object) -> Any:  # noqa: ANN401 - JSON-safe copy of a record
    """``_plain`` without what its blocks carry for indexing alone, which can be most of a large file's record."""
    record = _plain(value)
    containers = record.get("block_containers") if isinstance(record, dict) else None
    if not isinstance(containers, dict):
        return record
    for bucket in ("blocks", "block_groups"):
        blocks = containers.get(bucket)
        for block in blocks if isinstance(blocks, list) else ():
            if not isinstance(block, dict):
                continue
            if isinstance(code := block.get("code_metadata"), dict):
                for key in _INDEXING_CODE_KEYS:
                    code.pop(key, None)
            if isinstance(row := block.get("data"), dict):
                row.pop(_INDEXING_ROW_KEY, None)
    return record


def _names(entry: dict[str, Any]) -> dict[str, Any]:
    """The values of ``entry`` that say which source it is (its label keys, ``metadata`` likewise), as they are."""
    out: dict[str, Any] = {}
    for key, value in entry.items():
        if key == "metadata" and isinstance(value, dict):
            out[key] = _names(cast("dict[str, Any]", value))
        elif key in _LABEL_KEYS or key == "url":
            out[key] = value
    return out


def _plain_names(value: object) -> Any:  # noqa: ANN401 - JSON-safe copy of what names a record
    """``_plain`` of what names a record or block: its content, which can be a whole document, is never read."""
    return _plain(_names(cast("dict[str, Any]", value))) if isinstance(value, dict) else None


def _only_sources(data: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """The fields of a delta that ``labels.citation_sources`` and ``labels.own_record_ids`` read."""
    return {field: value for field, value in data.items() if field in _LABELLED_FIELDS}


def _digest(plain: object) -> str:
    """Tells two copies of a record apart within this process; not the contract's digest, which is ten times slower."""
    return hashlib.sha256(json.dumps(plain, sort_keys=True).encode()).hexdigest()


def _mark(record: object) -> tuple[Any, ...] | None:
    """What changes when ``record`` does, without reading its text again: its fields, and which blocks it holds. Every
    call looks at every record the run has read. The tools change a record's fields and swap its blocks, never what is
    inside one. ``None`` for what has no such mark: it is copied every time."""
    if not isinstance(record, dict):
        return None
    fields = dict(record)
    blocks: list[tuple[Any, ...]] = []
    if isinstance(containers := fields.get("block_containers"), dict):
        fields["block_containers"] = rest = dict(containers)
        blocks.extend((key, *rest.pop(key)) for key in ("blocks", "block_groups") if isinstance(rest.get(key), list))
    try:
        return (json.dumps(fields, default=str), *blocks)
    except Exception:  # an object's own text may raise anything; its copy says what is wrong with it
        return None


class CitationJournal:
    """The run's citation state: what to journal after a call, and its restore."""

    def __init__(
        self,
        context: Any,  # noqa: ANN401 - the legacy AgentContext the tools run in
        *,
        registry: Any = None,  # noqa: ANN401 - the run's ToolRegistry
        log: HarnessLog | None = None,
        names_reader: bool = False,
        attempt_id: str | None = None,
        sources_only: bool = False,
    ) -> None:
        """``names_reader``: the claim's journal accepts ``asAgent`` (``AGENT_READS``), whose records these are.
        ``attempt_id``: this is that attempt's own journal, whose first delta says that it marks what no id names
        (``MARKS_UNNAMED``), where the claim's journal accepts it.
        ``sources_only``: its deltas are only asked which sources they name, never saved or restored: they hold no
        content, which is not copied either (whole documents, on the loop every request shares)."""
        self._sources_only = sources_only
        self._unsaid = attempt_id
        self._attempt_id = attempt_id
        self._context = context
        self._names_reader = names_reader
        self._registry = registry
        self._log = log or HarnessLog.named("app.harness.citations")
        self._refs = 0
        self._shorts = 0
        self._records: dict[str, str] = {}
        self._marks: dict[str, tuple[Any, ...] | None] = {}
        self._blocks = 0
        self._tool_records: list[Any] = []  # the entries journaled, as held: the list is not only appended to
        self._known: set[str] = set()
        self._named: set[str] = set()
        self._counted: set[str] = set()
        self._tallied: set[str] = set()
        self._unnamed = False
        self._web = 0
        self._web_links = 0
        self._names: list[tuple[str, str]] = []
        self._selected: set[str] = set()
        self._usage = 0
        self._sign_in: list[dict[str, Any]] = []
        self._skill_labels = 0
        self._stubs: dict[str, int] = {}

    @property
    def _ledger(self) -> Any:  # noqa: ANN401 - a UsageLedger
        """An opted-in run's model calls (what its ``run_usage`` frame counts); None otherwise."""
        if getattr(self._context, "include_retrieval_context", False) is not True:
            return None
        return getattr(self._context, "usage_ledger", None)

    @property
    def _state(self) -> dict[str, Any]:
        return self._context.tool_state

    @property
    def unsaid(self) -> bool:
        """The attempt has yet to say that it marks what no id names, and can."""
        return self._unsaid is not None and isinstance(self._state.get("skill_labels"), list)

    # ---- recording ----

    def delta(self, call_id: str | None = None) -> dict[str, JsonValue] | None:
        """What changed since the last delta, held to its bounds (``bound_delta``); ``None`` when nothing did. An
        entry that cannot be recorded is named instead and costs the others nothing (``_recorded``, ``_salvaged``)."""
        data = self._built(call_id, _only_sources if self._sources_only else lambda whole: whole)
        if data is not None:
            self._log.debug(
                "citations.recorded",
                callId=call_id,
                **{field: len(value) for field, value in data.items() if field not in ("callId", "asAgent")},  # type: ignore[arg-type]
            )
        return data

    def _built(
        self, call_id: str | None, narrow: Callable[[dict[str, JsonValue]], dict[str, JsonValue]]
    ) -> dict[str, JsonValue] | None:
        """What changed since the last delta, narrowed by ``narrow``, then bounded; ``None`` when nothing did.

        One that cannot be built names a source nobody can check, so the run's label and the sources its answer read
        are incomplete rather than empty; what it would have carried goes with the next delta that can be built."""
        before = {name: copy(value) for name, value in vars(self).items() if name not in _NOT_COUNTED}
        try:
            whole = self._gathered(call_id)
            return self._bounded(narrow(whole), call_id) if whole else None
        except Exception as exc:
            vars(self).update(before)
            at = traceback.extract_tb(exc.__traceback__)[-1]
            self._log.warning(
                "citations.delta_failed", callId=call_id, errorType=type(exc).__name__, at=f"{at.name}:{at.lineno}",
            )
            return {"toolRecords": [{TRIMMED_KEY: True}], **self._last_numbers(), **self._said_of(call_id)}

    def _said_of(self, call_id: str | None) -> dict[str, JsonValue]:
        """What a delta says of itself: its call, and that its records were read as the agent."""
        said: dict[str, JsonValue] = {}
        if self._names_reader and read_as_agent(self._state):
            said["asAgent"] = True
        if call_id is not None:
            said["callId"] = call_id
        return said

    def _last_numbers(self) -> dict[str, JsonValue]:
        """The newest ref and short id not saved yet: the model was shown them, so a resumed run numbers on from them."""
        last: dict[str, JsonValue] = {}
        mapper, shortener = self._state.get("citation_ref_mapper"), self._state.get("record_id_shortener")
        if mapper is not None and len(refs := list(mapper.url_to_ref.items())) > self._refs:
            last["refs"] = cast("JsonValue", _numbers_in([{"url": refs[-1][0], "ref": refs[-1][1]}]))
        if shortener is not None and len(ids := shortener.entries()) > self._shorts:
            last["shortIds"] = cast("JsonValue", _numbers_in([{"full": ids[-1][0], "short": ids[-1][1]}]))
        return last

    def cited(self, narrow: Callable[[dict[str, JsonValue]], dict[str, JsonValue]]) -> dict[str, JsonValue] | None:
        """The state since the last delta narrowed by ``narrow`` to what an answer cites, then bounded: narrowing comes
        before the bound by construction (WP-81: a long research run's child read 6.8 MB of pages, the bound dropped the
        newest blocks before the narrowing ran, and 21 of the 32 sources its answer cited lost their page)."""
        return self._built(None, narrow)

    def _bounded(self, data: dict[str, Any], call_id: str | None) -> dict[str, Any]:
        try:
            bound_delta(data, log=self._log, call_id=call_id)
        except Exception as exc:
            self._log.warning("citations.delta_failed", callId=call_id, errorType=type(exc).__name__)
            data = _salvaged(data)
            bound_delta(data, log=self._log, call_id=call_id)
        return data

    def _gathered(self, call_id: str | None) -> dict[str, JsonValue]:
        """What changed since the last delta, unbounded; empty when nothing did."""
        state = self._state
        data: dict[str, Any] = {}
        self._gather(state, data)
        return {**data, **self._said_of(call_id)} if data else {}

    def _gather(self, state: dict[str, Any], data: dict[str, Any]) -> None:
        unnamed = False
        plain_record, plain_block = (_plain_names, _plain_names) if self._sources_only else (_plain_record, _plain)
        mapper = state.get("citation_ref_mapper")
        if mapper is not None:
            pairs = list(mapper.url_to_ref.items())
            if len(pairs) > self._refs:
                data["refs"] = [{"url": url, "ref": ref} for url, ref in pairs[self._refs :]]
                self._refs = len(pairs)
        shortener = state.get("record_id_shortener")
        if shortener is not None:
            entries = shortener.entries()
            if len(entries) > self._shorts:
                data["shortIds"] = [{"full": f, "short": s} for f, s in entries[self._shorts :]]
                self._shorts = len(entries)
        stubs = state.get(STUBS_STATE_KEY) if isinstance(state.get(STUBS_STATE_KEY), dict) else {}
        records = state.get("virtual_record_id_to_result")
        if isinstance(stubs.get("records"), dict):
            records = {**stubs["records"], **(records if isinstance(records, dict) else {})}
        if isinstance(records, dict) and records:
            changed: dict[str, Any] = {}
            marks, self._marks = self._marks, {}
            for vrid, record in records.items():
                # One the search could not fetch is held as None: nothing of it reached the model, and the event's
                # schema has no place for it.
                if record is None:
                    continue
                # The mark reads every field but the blocks; what names a record is less to copy than that.
                mark = self._marks[str(vrid)] = None if self._sources_only else _mark(record)
                if mark is not None and mark == marks.get(str(vrid)):
                    continue
                plain, whole = _recorded(record, plain_record)
                digest = _digest(plain)
                if self._records.get(str(vrid)) != digest:
                    self._records[str(vrid)] = digest
                    unnamed = unnamed or not whole
                    if plain is not None:
                        changed[str(vrid)] = plain
            if changed:
                data["records"] = changed
        for key, field, attr in (
            ("final_results", "finalResults", "_blocks"),
            ("tool_records", "toolRecords", "_tool_records"),
            ("web_records", "webRecords", "_web"),
        ):
            items = state.get(key)
            if key == "tool_records":  # not only appended to: a record shown again moves to the end
                if isinstance(items, list):
                    if shown := self._tool_records_shown(items):
                        added = [_recorded(item, plain_record) for item in shown]
                        unnamed = unnamed or not all(whole for _, whole in added)
                        data[field] = [plain for plain, _ in added if plain is not None]
                    self._tool_records = list(items)
                continue
            seen = getattr(self, attr)
            if isinstance(items, list) and len(items) > seen:
                added = [_recorded(item, plain_block) for item in items[seen:]]
                unnamed = unnamed or not all(whole for _, whole in added)
                data[field] = [plain for plain, _ in added if plain is not None]
                setattr(self, attr, len(items))
        for field in ("finalResults", "toolRecords", "webRecords"):
            items = stubs.get(field)
            seen = self._stubs.get(field, 0)
            if isinstance(items, list) and len(items) > seen:
                have = data.get(field)
                data[field] = [*(have if isinstance(have, list) else []), *items[seen:]]
                self._stubs[field] = len(items)
        given = state.get(WEB_ADDRESSES_KEY)
        if isinstance(given, WebAddresses) and len(given.recorded) > self._web_links:
            data["webLinks"] = [_plain(entry) for entry in given.recorded[self._web_links :]]
            self._web_links = len(given.recorded)
        from app.agents.agent_loop.skills.labelled_manager import SKILL_LABELS_STATE
        from app.harness.labels import (
            MAX_LABEL_SOURCES,
            counted_entry,
            tallied_entry,
        )
        from app.modules.agents.privacy.sources_read import only_counted, only_tallied

        known = state.get("known_record_ids")
        if isinstance(known, set) and known - self._known:
            data["knownRecordIds"] = sorted(str(k) for k in known - self._known)
            self._known |= {str(k) for k in known}
        from app.modules.agents.privacy.ledger import (
            COUNTED_STATE_KEY,
            NAMED_STATE_KEY,
            TALLIED_STATE_KEY,
            UNNAMED_STATE_KEY,
        )

        named = state.get(NAMED_STATE_KEY)
        if isinstance(named, set) and named - self._named:
            # What a listing named by name alone (folders, record groups, apps), for the run's label: today's ledger
            # names them too (``note_named``). The access check reads a container's id as it reads a record's.
            # shortcut: a resumed run restores them as surfaced record ids, so its fetch may be asked for one (the
            # reader's access check still decides); give them their own field when the event's contract next changes.
            fresh = {str(k) for k in named} - self._named
            data["knownRecordIds"] = sorted({*cast("list[str]", data.get("knownRecordIds") or []), *fresh})
            self._named |= fresh
        counted = {str(k) for k in state.get(COUNTED_STATE_KEY) or ()} - self._counted
        if counted:
            data["knownRecordIds"] = sorted({*cast("list[str]", data.get("knownRecordIds") or []), *counted})
            self._counted |= counted
        says = isinstance(state.get(SKILL_LABELS_STATE), list)
        tallied = {str(k) for k in state.get(TALLIED_STATE_KEY) or ()} - self._tallied
        self._tallied |= tallied
        apart = tallied & only_tallied(state) if tallied and says else set()
        if len(apart) > MAX_LABEL_SOURCES:
            apart = set()
        if tallied - apart:
            data["knownRecordIds"] = sorted({*cast("list[str]", data.get("knownRecordIds") or []), *(tallied - apart)})
        if unnamed or (state.get(UNNAMED_STATE_KEY) and not self._unnamed):
            # Something no id can name (``note_unnamed``): an empty id, which every reader of the event takes for a
            # source it cannot check, so the run's label and what it read are incomplete.
            data["knownRecordIds"] = ["", *cast("list[str]", data.get("knownRecordIds") or [])]
            self._unnamed = self._unnamed or bool(state.get(UNNAMED_STATE_KEY))
        self._request_state_delta(state, data)
        # Said beside the ids, where the journal takes such entries (``SKILL_LABELS_STATE``): else each counts as read.
        only = counted & only_counted(state)
        entries = [counted_entry(only)] if says and 0 < len(only) <= MAX_LABEL_SOURCES else []
        entries += [tallied_entry(apart)] if apart else []
        if entries:
            data["skillLabels"] = [*cast("list[Any]", data.get("skillLabels") or []), *entries]

    def _tool_records_shown(self, current: list[Any]) -> list[Any]:
        """What ``current`` holds that the journal has not: the entries a restore merges onto what it has, as the tools
        merge what they show (``dedupe_append_tool_records``), to rebuild ``current``.

        A record shown again moves to the end, so this is the shortest tail of ``current`` that rebuilds it: the new and
        re-shown entries, not the whole list. A change the merge cannot rebuild (an entry dropped and never shown again;
        no tool does that) is journaled whole, and the restore keeps the dropped entry too, in front.
        """
        from app.agents.actions.knowledge_graph.ops.results import (
            dedupe_append_tool_records,
            tool_record_slot,
        )

        journaled = self._tool_records
        last = {slot: i for i, entry in enumerate(current) if (slot := tool_record_slot(entry)) is not None}
        held = start = 0
        for i, entry in enumerate(current):
            # An entry shown again at or after i: the restore's merge drops its earlier copy.
            while held < len(journaled) and journaled[held] is not entry and last.get(tool_record_slot(journaled[held]), -1) >= i:
                held += 1
            if held >= len(journaled) or journaled[held] is not entry:
                break
            held += 1
            start = i + 1
        tail = current[start:]
        rebuilt = dedupe_append_tool_records(journaled, tail)
        if len(rebuilt) == len(current) and all(a is b for a, b in zip(rebuilt, current, strict=True)):
            return tail
        self._log.warning("citations.tool_records_whole", held=len(journaled), now=len(current))
        return list(current)

    def _request_state_delta(self, state: dict[str, Any], data: dict[str, Any]) -> None:
        """Per-request state the tools read back and the model sees: the id-recovery list (re-ordered as
        records are re-shown, so journaled whole when it changes) and the records fetched with selection."""
        from app.agents.actions.knowledge_graph.ops.fetch import (
            FETCH_SELECTED_RECORDS_KEY,
        )
        from app.agents.agent_loop.skills.labelled_manager import SKILL_LABELS_STATE
        from app.harness.labels import marks_unnamed

        names = state.get("known_record_names")
        if isinstance(names, dict):
            current = [(str(rid), str(name or "")) for rid, name in names.items()]
            if current != self._names:
                data["knownRecordNames"] = [{"id": rid, "name": name} for rid, name in current]
                self._names = current
        selected = state.get(FETCH_SELECTED_RECORDS_KEY)
        if isinstance(selected, set) and selected - self._selected:
            data["fetchSelectedRecords"] = sorted(str(r) for r in selected - self._selected)
            self._selected |= {str(r) for r in selected}
        ledger = self._ledger
        if ledger is not None:
            entries = ledger.entries
            # The main loop's calls are journaled as model responses already.
            calls = [
                {"source": source, "tokens": _journal_usage(usage)}
                for source, usage in entries[self._usage :]
                if source != MAIN_SOURCE
            ]
            self._usage = len(entries)
            if calls:
                data["usage"] = calls
        sign_in = getattr(self._context, "mcp_sign_in_needed", None)
        if sign_in and sign_in != self._sign_in:
            data["mcpSignIn"] = _plain(sign_in)
            self._sign_in = _plain(sign_in)
        skill_labels = state.get(SKILL_LABELS_STATE)
        said = [marks_unnamed(self._unsaid)] if self._unsaid and isinstance(skill_labels, list) else []
        if isinstance(skill_labels, list) and (said or len(skill_labels) > self._skill_labels):
            # The labels of agent-written skill content the call handed the model (FOLLOWUPS1-1): label evidence,
            # nothing to restore.
            data["skillLabels"] = _plain([*said, *skill_labels[self._skill_labels :]])
            self._skill_labels = len(skill_labels)
            self._unsaid = None

    # ---- restoring ----

    async def restore(self, events: Sequence[JournalEvent]) -> None:
        """Replays the run's journaled deltas into this process's state."""
        from app.agents.actions.knowledge_graph.ops.fetch import (
            FETCH_SELECTED_RECORDS_KEY,
        )
        from app.agents.actions.knowledge_graph.ops.results import (
            dedupe_append_final_results,
            dedupe_append_tool_records,
        )
        from app.agents.agent_loop.hooks.citations import (
            ensure_fetch_full_record_available,
        )
        from app.agents.agent_loop.hooks.completion_gate import restore_gate_state
        from app.agents.agent_loop.mcp_sign_in import merge_sign_in
        from app.utils.chat_helpers import (
            CitationRefMapper,
            get_record_id_shortener_if_enabled,
        )
        from harness_core.kernel.core.responses import TokenUsage

        restore_gate_state(self._context, events)
        recorded = [e for e in events if e.type == EVENT]
        if not recorded:
            self._resume_telemetry(events)
            return
        state = self._state
        ledger = self._ledger
        counts = {"events": len(recorded), "refs": 0, "shortIds": 0, "records": 0, "blocks": 0, "toolRecords": 0}
        for event in recorded:
            data = cast("dict[str, Any]", event.data)
            if data.get("refs"):
                mapper = state.get("citation_ref_mapper")
                if mapper is None:
                    mapper = state["citation_ref_mapper"] = CitationRefMapper()
                pairs = [(r["url"], r["ref"]) for r in data["refs"]]
                mapper.restore(pairs)
                counts["refs"] += len(pairs)
            if data.get("shortIds"):
                shortener = state.get("record_id_shortener") or get_record_id_shortener_if_enabled(state)
                if shortener is not None:
                    shortener.restore([(s["full"], s["short"]) for s in data["shortIds"]])
                    counts["shortIds"] += len(data["shortIds"])
            keep_stubs(state, data)
            data = untrimmed(data)
            if data.get("records"):
                existing = state.get("virtual_record_id_to_result")
                state["virtual_record_id_to_result"] = {
                    **(existing if isinstance(existing, dict) else {}),
                    **data["records"],
                }
                counts["records"] += len(data["records"])
            if data.get("finalResults"):
                state["final_results"] = dedupe_append_final_results(
                    state.get("final_results") or [], list(data["finalResults"])
                )
                counts["blocks"] += len(data["finalResults"])
            if data.get("toolRecords"):
                # Merged as the tools merge what they show: a record shown again replaces its earlier copy, at the end.
                state["tool_records"] = dedupe_append_tool_records(state.get("tool_records"), list(data["toolRecords"]))
                counts["toolRecords"] += len(data["toolRecords"])
            restore_known(state, data)
            if data.get("webRecords"):
                existing_web = state.get("web_records")
                state["web_records"] = [
                    *(existing_web if isinstance(existing_web, list) else []),
                    *data["webRecords"],
                ]
            for entry in data.get("webLinks") or []:
                if isinstance(entry, dict) and isinstance(entry.get("links"), list):
                    web_addresses(state).note_links(str(entry.get("page") or ""), entry["links"])
            if data.get("knownRecordNames"):
                state["known_record_names"] = {n["id"]: n["name"] for n in data["knownRecordNames"]}
            if data.get("fetchSelectedRecords"):
                state.setdefault(FETCH_SELECTED_RECORDS_KEY, set()).update(data["fetchSelectedRecords"])
            if data.get("usage") and ledger is not None:
                for call in data["usage"]:
                    tokens = call["tokens"]
                    ledger.add(call["source"], TokenUsage(
                        input_tokens=tokens["inputTokens"], output_tokens=tokens["outputTokens"],
                        cache_read_tokens=tokens.get("cacheReadTokens", 0),
                        cache_write_tokens=tokens.get("cacheWriteTokens", 0),
                    ))
            # Merged into what this attempt's MCP discovery noted already.
            for entry in data.get("mcpSignIn") or []:
                merge_sign_in(self._context, entry)
        # What was restored is already journaled: the next delta starts after it.
        _ = self.delta()
        # Not what this attempt has yet to say.
        self._unsaid = self._attempt_id
        self._resume_telemetry(events)
        if state.get("virtual_record_id_to_result") or state.get("known_record_ids"):
            ensure_fetch_full_record_available(self._context, registry=self._registry)
        self._log.info("citations.rebuilt", **counts)

    def _resume_telemetry(self, events: Sequence[JournalEvent]) -> None:
        """An opted-in run's ``retrieval_context`` frames are journaled (SYNC2-F1): the restored sources are
        reported already, so a resumed attempt's next frame carries only what is new."""
        if getattr(self._context, "include_retrieval_context", False) is not True:
            return
        reported = sum(
            1 for e in events if e.type == TELEMETRY_EVENT and (e.data or {}).get("name") == "retrieval_context"
        )
        self._context.retrieval_ledger.resume(self._state, reported)


__all__ = ["CHILD_SOURCES_KEY", "EVENT", "TELEMETRY_EVENT", "CitationJournal", "bound_delta", "citations_event"]
