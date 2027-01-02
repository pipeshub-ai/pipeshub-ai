"""What an answer's tools read: the records they returned to the model, cited or not.

An answer can state a fact its own search returned without citing it, so Node
shows another person's answer to a reader only when every record its run read
is readable to that reader now. The answer carries the list as `sourcesRead`
(`{"recordIds": [...], "complete": bool}`), built from the request's tool state
as the citation journal reads it (``app.harness.citations``): the records and
blocks the tools put there, the record ids navigation surfaced, and what a
tool showed by name alone (``ledger.remember_named``: a listing's folders, record
groups and apps, whose ids the reader's access check reads as it reads a
record's, and the records an entity search took its names from) or counted
(``ledger.remember_counted``: listed too, and again under `counted` where the run
read nothing else of them; ``ledger.remember_tallied``: the same of what a record
query's figures rest on, under `tallied`, which counts for everyone but the asker). Public web
results name no record and are left out. A chat message, an item that names no
record, or a list past `MAX_SOURCES_READ`, makes it incomplete, which Node treats
as unknown.

It only describes what was read; nothing here reaches the model.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from app.modules.agents.privacy.ledger import (
    COUNTED_STATE_KEY,
    NAMED_STATE_KEY,
    TALLIED_STATE_KEY,
    UNNAMED_STATE_KEY,
)
from app.utils.record_access import read_as_agent

# Ids kept at most; past it the list is incomplete.
MAX_SOURCES_READ = 2000

_ID_KEYS = ("recordId", "record_id", "id", "_key")


def _record_id(item: Mapping[str, Any]) -> str | None:
    for key in _ID_KEYS:
        value = item.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _is_web(item: Mapping[str, Any]) -> bool:
    return item.get("sourceKind") == "web" or item.get("origin") == "WEB_SEARCH"


def _is_chat(item: Mapping[str, Any]) -> bool:
    kind = item.get("sourceKind")
    return isinstance(kind, str) and kind.strip().lower() == "chat"


def _shown(items: Iterable[Any]) -> tuple[set[str], bool]:
    """The records of the entries a tool returned, and whether each entry names its own."""
    ids: set[str] = set()
    complete = True
    for item in items:
        # A record the search could not fetch is held as None: nothing of it reached the model.
        if item is None:
            continue
        if not isinstance(item, Mapping):
            complete = False
            continue
        metadata = item.get("metadata")
        entry = metadata if isinstance(metadata, Mapping) else item
        if _is_web(entry):
            continue
        # Private to its conversation, which no record check decides; listed, Node's deletion sweep would read the
        # chat's id as a deleted record.
        if _is_chat(entry):
            complete = False
            continue
        record_id = _record_id(entry)
        if record_id is None:
            complete = False
        else:
            ids.add(record_id)
    return ids, complete


def sources_read(
    *,
    records: Mapping[str, Any] | None = None,
    final_results: Iterable[Any] | None = None,
    tool_records: Iterable[Any] | None = None,
    known_record_ids: Iterable[Any] | None = None,
    counted_record_ids: Iterable[str] = (),
    tallied_record_ids: Iterable[str] = (),
) -> dict[str, Any] | None:
    """The `sourcesRead` an answer carries; None when its tools read no record."""
    ids, complete = _shown([*(records or {}).values(), *(final_results or ()), *(tool_records or ())])
    for known in known_record_ids or ():
        if isinstance(known, str) and known:
            ids.add(known)
        else:
            complete = False
    counted = sorted(set(counted_record_ids) - ids)
    ids.update(counted)
    tallied = sorted(set(tallied_record_ids) - ids)
    if not ids and not tallied and complete:
        return None
    if len(ids) + len(tallied) > MAX_SOURCES_READ:
        # Nothing says of a list that was cut which of it was only tallied, so none of that is on it.
        return {"recordIds": sorted(ids)[:MAX_SOURCES_READ], "complete": False}
    return {
        "recordIds": sorted({*ids, *tallied}), "complete": complete,
        **({"counted": counted} if counted else {}), **({"tallied": tallied} if tallied else {}),
    }


def only_counted(state: Mapping[str, Any]) -> set[str]:
    """The records the run's results counted (``remember_counted``) and did not return, surface or name, without the files
    that came with the question: the model was given those."""
    return {str(i) for i in state.get(COUNTED_STATE_KEY) or ()} - _more_than_counted(state)


def only_tallied(state: Mapping[str, Any]) -> set[str]:
    """``only_counted`` of what a record query's figures rest on (``remember_tallied``), without what was counted as well."""
    tallied = {str(i) for i in state.get(TALLIED_STATE_KEY) or ()} - {str(i) for i in state.get(COUNTED_STATE_KEY) or ()}
    return tallied - _more_than_counted(state) if tallied else tallied


def _more_than_counted(state: Mapping[str, Any]) -> set[str]:
    """The records of which the run was given more than that they are there."""
    records = state.get("virtual_record_id_to_result")
    returned, _ = _shown([
        *(records.values() if isinstance(records, Mapping) else ()),
        *(_list(state.get("final_results")) or ()), *(_list(state.get("tool_records")) or ()),
    ])
    shown = {i for key in ("known_record_ids", NAMED_STATE_KEY) for i in state.get(key) or ()}
    files = {a.get("recordId") for a in state.get("attachments") or () if isinstance(a, Mapping)}
    return {str(i) for i in returned | shown | files if i}


def sources_read_of_state(state: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """`sources_read` of a request's tool state (``context.tool_state``); never raises."""
    if not state:
        return None
    try:
        records = state.get("virtual_record_id_to_result")
        known = [
            i for key in ("known_record_ids", NAMED_STATE_KEY)
            if isinstance(ids := state.get(key), (set, frozenset, list, tuple)) for i in ids
        ]
        counted = only_counted(state)
        tallied = only_tallied(state)
        known.extend({*(state.get(COUNTED_STATE_KEY) or ())} - counted)
        # A file the question brought is on the list only for what a figure says of it.
        known.extend({*(state.get(TALLIED_STATE_KEY) or ())} - tallied - counted)
        read = sources_read(
            records=records if isinstance(records, Mapping) else None,
            final_results=_list(state.get("final_results")),
            tool_records=_list(state.get("tool_records")),
            known_record_ids=known,
            counted_record_ids=counted,
            tallied_record_ids=tallied,
        )
        if state.get(UNNAMED_STATE_KEY):
            read = {**(read or {"recordIds": []}), "complete": False}
        # Read as a service agent, not as the asker: Node shows the asker their own answer without asking for each.
        return {**read, "asAgent": True} if read is not None and read_as_agent(state) else read
    except Exception:
        return {"recordIds": [], "complete": False}


def _list(value: object) -> list[Any] | None:
    return value if isinstance(value, list) else None


__all__ = ["MAX_SOURCES_READ", "only_counted", "only_tallied", "sources_read", "sources_read_of_state"]
