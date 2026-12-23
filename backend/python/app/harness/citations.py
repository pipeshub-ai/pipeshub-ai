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

import json
from typing import TYPE_CHECKING, Any, cast

from app.harness.contracts.generated.pipeshub.event_catalog import EVENT_MODELS
from app.models.citation_source import is_live_record_id
from app.utils.record_access import read_as_agent
from app.web.addresses import WEB_ADDRESSES_KEY, WebAddresses, web_addresses
from harness_core.contracts import (
    canonical_digest,
    canonical_json,
    validate_contract,
)
from harness_core.journal.types import NewEvent
from harness_core.kernel.core.usage_source import MAIN_SOURCE
from harness_core.kernel.durable.driver import (
    _journal_usage,  # pyright: ignore[reportPrivateUsage]
)
from harness_core.logs import HarnessLog

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from pydantic import BaseModel, JsonValue

    from harness_core.journal.types import JournalEvent

EVENT = "x.pipeshub.citations.recorded"
# A child run's citation sources in its result document (a fresh journal's first delta), adopted by its parent.
CHILD_SOURCES_KEY = "x.pipeshub.citations"
# The opt-in measurement frames (``includeRetrievalContext``) as the presenter journals them.
TELEMETRY_EVENT = "x.pipeshub.telemetry.recorded"


# One delta as journaled. Tool output fills it (a page's blocks, a tool's records), and a journal write over the content
# store's 8 MiB is refused (WP-62); past this the newest blocks are not recorded, and cannot be cited after a resume.
DELTA_MAX_BYTES = 4 * 1024 * 1024
# Dropped from in this order: the blocks first, then whole records (a record's blob holds the document's blocks) and
# the citation refs, which nothing upstream bounds either.
_BOUNDED_FIELDS = ("webRecords", "toolRecords", "finalResults", "webLinks", "records", "refs")
# The fields a call's label and integrity are read from (``labels.citation_sources``, ``provenance.untrusted_in``).
_SOURCE_FIELDS = frozenset({"toolRecords", "finalResults", "records"})
# What a trimmed web record keeps: enough to say a web page was read.
_WEB_STUB_KEYS = ("url", "sourceKind", "origin")
# A trimmed record or block keeps what names it (ids, connector, kind, publication, attributes), not what it says.
_CONTENT_KEYS = frozenset({"content", "block_containers", "blocks", "data", "text"})
_STUB_VALUE_MAX_BYTES = 1024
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


def _stub(entry: dict[str, Any], *, mark: bool = True) -> dict[str, Any]:
    """``entry`` without its content: every short value but the content keys, ``metadata`` likewise."""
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
    """``(key, entry)`` of a list or dict field, newest first."""
    items = data.get(field)
    if isinstance(items, dict):
        return [(k, items[k]) for k in reversed(items)]
    if isinstance(items, list):
        return [(i, items[i]) for i in range(len(items) - 1, -1, -1)]
    return []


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
    return record_id if record_id is not None and classify_record({"id": record_id}) == source else None


def _first_outsiders(data: dict[str, Any]) -> set[int]:
    """The first entry naming each outside-written source, in ``untrusted_in``'s order: kept, so it reads the same."""
    from app.harness.knowledge.provenance import source_label

    seen: set[str] = set()
    first: set[int] = set()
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


def _bound(data: dict[str, Any]) -> tuple[int, int, int]:
    """Trims ``data`` toward ``DELTA_MAX_BYTES`` in place; ``(entries trimmed, bytes before, bytes after)``.

    In turn, while it is over: web records go down to their address; records, blocks and tool records go down to a
    stub that names them as the whole entry did (``_stub``); the newest web links and refs go. Only if the stubs
    still do not fit, the newest stubs go too, each leaving its record id in ``knownRecordIds``; a stub no bare id
    can stand in for (``_named_id``), and the first stub of each outside-written source, stay.
    """
    before = size = len(canonical_json(data))
    if size <= DELTA_MAX_BYTES:
        return 0, before, size
    trimmed = 0

    def swap(field: str, key: Any, stub: Any, saved: int) -> None:  # noqa: ANN401 - a JSON value
        nonlocal size, trimmed
        size -= saved
        data[field][key] = stub
        trimmed += 1

    def drop(field: str, key: Any, entry: Any) -> None:  # noqa: ANN401 - a JSON value
        nonlocal size, trimmed
        items = data[field]
        del items[key]
        size -= len(canonical_json(entry)) + (len(canonical_json(key)) + 1 if isinstance(items, dict) else 0)
        size -= 1 if items else 0  # the comma that went with it
        trimmed += 1

    for field in _BOUNDED_FIELDS:
        for key, entry in _entries(data, field):
            if size <= DELTA_MAX_BYTES:
                break
            if field == "webRecords" or field in _SOURCE_FIELDS:
                if isinstance(entry, dict) and not entry.get(TRIMMED_KEY):
                    stub = (
                        {**{k: entry[k] for k in _WEB_STUB_KEYS if k in entry}, TRIMMED_KEY: True}
                        if field == "webRecords"
                        else _stub(entry)
                    )
                    saved = len(canonical_json(entry)) - len(canonical_json(stub))
                    if saved > 0:
                        swap(field, key, stub, saved)
            else:
                drop(field, key, entry)
    if size > DELTA_MAX_BYTES:
        keep = _first_outsiders(data)
        known = data.get("knownRecordIds")
        named = list(known) if isinstance(known, list) else []
        seen = set(named)
        for field in ("toolRecords", "finalResults", "records"):
            for key, entry in _entries(data, field):
                if size <= DELTA_MAX_BYTES:
                    break
                record_id = _named_id(entry)
                if record_id is None or id(entry) in keep:
                    continue
                drop(field, key, entry)
                if record_id not in seen:
                    seen.add(record_id)
                    named.append(record_id)
                    size += len(canonical_json(record_id)) + (1 if len(named) > 1 else len('"knownRecordIds":[],'))
        if len(named) > (len(known) if isinstance(known, list) else 0):
            data["knownRecordIds"] = named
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


def restore_known(state: dict[str, Any], ids: Sequence[object]) -> None:
    """``knownRecordIds`` back into the tools' state: an empty id is the mark of ``note_unnamed``, never a record."""
    from app.modules.agents.privacy.ledger import note_unnamed

    current = state.get("known_record_ids")
    state["known_record_ids"] = (current if isinstance(current, set) else set()) | {str(i) for i in ids if i}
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
    """``data`` held to ``DELTA_MAX_BYTES`` in place (``_bound``), logged with its size after whenever it was over."""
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
            except _UNRECORDABLE:
                whole = False
    return out, whole


def _recorded(entry: object) -> tuple[dict[str, Any] | None, bool]:
    """``(entry, named)`` for one record or block. One the journal cannot hold is recorded as a trimmed entry, by what
    names it, so it costs the others nothing; ``named`` is false when even that cannot say what was read."""
    try:
        plain = _plain(entry)
        _ = canonical_json(plain)
        if isinstance(plain, dict):
            return plain, True
    except _UNRECORDABLE:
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
    ) -> None:
        """``names_reader``: the claim's journal accepts ``asAgent`` (``AGENT_READS``), whose records these are.
        ``attempt_id``: this is that attempt's own journal, whose first delta says that it marks what no id names
        (``MARKS_UNNAMED``), where the claim's journal accepts it."""
        self._unsaid = attempt_id
        self._attempt_id = attempt_id
        self._context = context
        self._names_reader = names_reader
        self._registry = registry
        self._log = log or HarnessLog.named("app.harness.citations")
        self._refs = 0
        self._shorts = 0
        self._records: dict[str, str] = {}
        self._blocks = 0
        self._tool_records = 0
        self._known: set[str] = set()
        self._named: set[str] = set()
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
        """What changed since the last delta, held to ``DELTA_MAX_BYTES``; ``None`` when nothing did. Never raises for
        what the state holds: what cannot be recorded is named instead (``_salvaged``)."""
        data = self._gathered(call_id)
        if not data:
            return None
        data = self._bounded(data, call_id)
        self._log.debug(
            "citations.recorded",
            callId=call_id,
            **{field: len(value) for field, value in data.items() if field not in ("callId", "asAgent")},
        )
        return cast("dict[str, JsonValue]", data)

    def cited(self, narrow: Callable[[dict[str, JsonValue]], dict[str, JsonValue]]) -> dict[str, JsonValue] | None:
        """The state since the last delta narrowed by ``narrow`` to what an answer cites, then bounded: narrowing comes
        before the bound by construction (WP-81: a long research run's child read 6.8 MB of pages, the bound dropped the
        newest blocks before the narrowing ran, and 21 of the 32 sources its answer cited lost their page)."""
        whole = self._gathered(None)
        if not whole:
            return None
        return cast("dict[str, JsonValue]", self._bounded(cast("dict[str, Any]", narrow(whole)), None))

    def _bounded(self, data: dict[str, Any], call_id: str | None) -> dict[str, Any]:
        try:
            bound_delta(data, log=self._log, call_id=call_id)
        except Exception as exc:
            self._log.warning("citations.delta_failed", callId=call_id, errorType=type(exc).__name__)
            data = _salvaged(data)
            bound_delta(data, log=self._log, call_id=call_id)
        return data

    def _gathered(self, call_id: str | None) -> dict[str, Any]:
        """What changed since the last delta, unbounded; empty when nothing did."""
        state = self._state
        data: dict[str, Any] = {}
        failed = False
        try:
            self._gather(state, data)
        except Exception as exc:
            self._log.warning("citations.delta_failed", callId=call_id, errorType=type(exc).__name__)
            failed = True
        if not data and not failed:
            return {}
        if self._names_reader and read_as_agent(state):
            data["asAgent"] = True
        if call_id is not None:
            data["callId"] = call_id
        return _salvaged(data) if failed else data

    def _gather(self, state: dict[str, Any], data: dict[str, Any]) -> None:
        unnamed = False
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
            for vrid, record in records.items():
                # One the search could not fetch is held as None: nothing of it reached the model, and the event's
                # schema has no place for it.
                if record is None:
                    continue
                plain, whole = _recorded(record)
                digest = canonical_digest(plain)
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
            seen = getattr(self, attr)
            if isinstance(items, list) and len(items) > seen:
                added = [_recorded(item) for item in items[seen:]]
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
        known = state.get("known_record_ids")
        if isinstance(known, set) and known - self._known:
            data["knownRecordIds"] = sorted(str(k) for k in known - self._known)
            self._known |= {str(k) for k in known}
        from app.modules.agents.privacy.ledger import (
            NAMED_STATE_KEY,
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
        if unnamed or (state.get(UNNAMED_STATE_KEY) and not self._unnamed):
            # Something no id can name (``note_unnamed``): an empty id, which every reader of the event takes for a
            # source it cannot check, so the run's label and what it read are incomplete.
            data["knownRecordIds"] = ["", *cast("list[str]", data.get("knownRecordIds") or [])]
            self._unnamed = self._unnamed or bool(state.get(UNNAMED_STATE_KEY))
        self._request_state_delta(state, data)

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
                existing_records = state.get("tool_records")
                state["tool_records"] = [
                    *(existing_records if isinstance(existing_records, list) else []),
                    *data["toolRecords"],
                ]
                counts["toolRecords"] += len(data["toolRecords"])
            if data.get("knownRecordIds"):
                restore_known(state, data["knownRecordIds"])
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
