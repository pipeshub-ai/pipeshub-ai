"""What a run saves of its search results stays within the items Node reads in one request, not only its bytes."""

from __future__ import annotations

import copy
import logging
import random
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents.agent_loop.artifact_provenance import named_sources, request_provenance
from app.agents.agent_loop.hooks.flow_guard import _KINDS, _WATCHED, request_label
from app.harness.citations import (
    DELTA_MAX_BYTES,
    DELTA_MAX_ITEMS,
    EVENT,
    TRIMMED_KEY,
    CitationJournal,
    bound_delta,
)
from app.harness.knowledge.provenance import untrusted_in
from app.harness.labels import citation_sources, own_record_ids
from app.modules.parsers.code_parser.code_file_parser import CodeFileParser
from app.utils.chat_helpers import CitationRefMapper
from harness_core.contracts import canonical_json
from harness_core.journal.bounds import (
    COMMIT_MAX_ITEMS,
    CONTAINER_MAX_ITEMS,
    json_items,
)
from harness_core.journal.commit_parts import (
    MAX_COMMIT_EVENTS,
    CommitUnit,
    commit_body,
    pack,
)
from harness_core.journal.types import NewEvent
from harness_core.logs import HarnessLog
from tests.support.log_capture import assert_not_logged, logged_line

GUARD_TS = Path(__file__).resolve().parents[5] / "backend/nodejs/apps/src/libs/utils/array-length-guard.ts"
LOG = HarnessLog.named("test")


def _node_limit(name: str) -> int:
    found = re.search(rf"const {name} = ([\d_]+);", GUARD_TS.read_text(encoding="utf-8"))
    assert found is not None, f"array-length-guard.ts no longer names {name}"
    return int(found.group(1))


NODE_ITEMS, NODE_ARRAY = _node_limit("DEFAULT_MAX_TOTAL_ITEMS"), _node_limit("DEFAULT_MAX_ARRAY_LENGTH")


def _journal(**state: Any) -> CitationJournal:  # noqa: ANN401
    return CitationJournal(SimpleNamespace(tool_state=state, root_agent_spec=None))


def _accepted(events: list[NewEvent]) -> bool:
    items, longest = json_items(commit_body("c", "a", 1, events))
    return items <= NODE_ITEMS and longest <= NODE_ARRAY


def _code_record(functions: int) -> dict[str, Any]:
    source = "\n".join(
        f"function f{i}(a) {{ return {' + '.join(f'f{(i * 7 + k) % functions}(a)' for k in range(10))}; }}"
        for i in range(functions)
    )
    container = CodeFileParser().parse_to_blocks(source.encode(), "big.js", "src/big.js", "javascript")
    return {"id": "rec-1", "record_name": "big.js", "block_containers": container.model_dump(mode="json", exclude_none=True)}


def _table_record(rows: int, columns: int) -> dict[str, Any]:
    cells = [f"cell {c}" for c in range(columns)]
    return {"id": "rec-t", "record_name": "Table", "block_containers": {"blocks": [
        {"index": i, "type": "table_row", "data": {
            "row_natural_language_text": " | ".join(cells), "row_number": i, "cells": cells,
            "cell_details": [{"type": "text", "text": c, "is_header": False} for c in cells],
        }} for i in range(rows)
    ]}}


def test_the_limits_are_nodes() -> None:
    assert (COMMIT_MAX_ITEMS, CONTAINER_MAX_ITEMS) == (NODE_ITEMS, NODE_ARRAY)


def test_a_large_code_file_is_saved_whole_without_its_unresolved_references() -> None:
    record = _code_record(2000)
    assert json_items(record)[0] > NODE_ITEMS, "as stored it is over the limit"
    delta = _journal(virtual_record_id_to_result={"vr-1": record}).delta("call-1")
    assert delta is not None
    assert _accepted([NewEvent(EVENT, delta)])
    saved = delta["records"]["vr-1"]  # type: ignore[index,call-overload]
    assert TRIMMED_KEY not in saved
    blocks, stored = saved["block_containers"]["blocks"], record["block_containers"]["blocks"]
    assert [b["data"] for b in blocks] == [b["data"] for b in stored], "every line is kept"
    assert blocks[5]["code_metadata"]["qualified_name"] == stored[5]["code_metadata"]["qualified_name"]
    assert "pending_edges" not in str(saved)
    assert stored[5]["code_metadata"]["pending_edges"], "the run's own copy is untouched"


def test_a_large_table_is_saved_whole_without_the_second_copy_of_its_cells() -> None:
    record = _table_record(1500, 20)
    assert json_items(record)[0] > NODE_ITEMS
    delta = _journal(tool_records=[record]).delta("call-1")
    assert delta is not None and _accepted([NewEvent(EVENT, delta)])
    [saved] = delta["toolRecords"]  # type: ignore[misc]
    assert TRIMMED_KEY not in saved  # type: ignore[operator]
    assert saved["block_containers"]["blocks"][3]["data"]["cells"] == [f"cell {c}" for c in range(20)]  # type: ignore[index,call-overload]


@pytest.mark.parametrize(("rows", "columns"), [(6000, 20), (NODE_ARRAY + 1, 1)])
async def test_a_record_still_too_large_is_named_and_its_hits_keep_their_text(rows: int, columns: int) -> None:
    hits = [{"virtual_record_id": "vr-t", "block_index": i, "content": f"hit {i}"} for i in range(20)]
    small = {"id": "rec-s", "record_name": "Small", "block_containers": {"blocks": [{"data": "short"}]}}
    delta = _journal(
        virtual_record_id_to_result={"vr-t": _table_record(rows, columns), "vr-s": small}, final_results=hits,
    ).delta("call-1")
    assert delta is not None and _accepted([NewEvent(EVENT, delta)])
    assert json_items(delta)[0] <= DELTA_MAX_ITEMS
    assert delta["records"] == {"vr-t": {"id": "rec-t", "record_name": "Table", TRIMMED_KEY: True}, "vr-s": small}
    assert delta["finalResults"] == hits, "what the search answered keeps the text an answer cites"


def test_only_what_is_saved_is_trimmed_and_reported(caplog: pytest.LogCaptureFixture) -> None:
    """Naming the sources of a file or an answer saves nothing, so nothing is trimmed for it and no line says so."""
    state = {
        "virtual_record_id_to_result": {"vr-t": _table_record(6000, 20)},
        "all_tool_results": [{"tool_name": "knowledgegraph__search", "status": "success"}],
        _WATCHED: True, _KINDS: {"records"},
    }
    caplog.set_level(logging.INFO)
    made = request_provenance(state, task_id="t")
    label = request_label(SimpleNamespace(tool_state=state))
    assert (made.source_record_ids, made.named_record_ids) == (["rec-t"], ["rec-t"])
    assert label == {"complete": True, "sources": [{"kind": "indexed", "recordId": "rec-t"}]}
    assert named_sources(state) == {"rec-t"}
    assert_not_logged(caplog.records, "citations.delta_items_bounded", "citations.delta_bounded")

    delta = _journal(**state).delta("call-1")
    assert delta is not None and json_items(delta)[0] <= DELTA_MAX_ITEMS
    _ = logged_line(caplog.records, logging.WARNING, "citations.delta_items_bounded")


@pytest.mark.parametrize("state", [
    {"known_record_ids": {"rec-1", "rec-\ud800"}},
    {"known_record_ids": {"rec-1"}, "virtual_record_id_to_result": {"vr-\ud800": {"id": "rec-2"}}},
], ids=["id", "record-key"])
def test_a_view_of_what_cannot_be_saved_is_as_incomplete_as_the_delta(state: dict[str, Any]) -> None:
    view, delta = _journal(**state).view(), _journal(**state).delta()
    assert delta is not None
    assert citation_sources(view) == citation_sources(delta)
    assert not citation_sources(view).complete
    assert own_record_ids(view) == own_record_ids(delta)


def test_a_view_of_nothing_is_empty() -> None:
    assert _journal().view() == {}


@pytest.mark.parametrize("field", ["refs", "webRecords", "finalResults", "records"])
def test_many_small_entries_are_held_too(field: str) -> None:
    entries = [{"url": f"https://x/{i}", "ref": f"ref{i}", "a": 1, "b": 2, "c": 3, "d": 4, "e": 5} for i in range(15_000)]
    data: dict[str, Any] = {field: {str(i): e for i, e in enumerate(entries)} if field == "records" else entries}
    bound_delta(data, log=LOG)
    assert json_items(data)[0] <= DELTA_MAX_ITEMS
    assert _accepted([NewEvent(EVENT, data)])
    assert data[field]["0" if field == "records" else 0]["url"] == "https://x/0", "the oldest are kept"
    # Entries that name no record cannot be accounted for by an id; a page or a citation number was never a record.
    assert (MARK in data.get("toolRecords", [])) is (field in ("finalResults", "records"))


MARK = {TRIMMED_KEY: True}


def _hit(record_id: str, index: int, **more: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "virtual_record_id": f"v-{record_id}", "block_index": index, "content": "x", "score": 1,
        "metadata": {"recordId": record_id, "recordName": "n", "connector": "DRIVE", "orgId": "o", "mimeType": "m", **more},
    }


@pytest.mark.parametrize("url", ["https://x/{}", "https://x/{}/" + "a" * 600], ids=["items", "bytes"])
async def test_a_resumed_run_never_gives_a_number_twice(url: str) -> None:
    mapper = CitationRefMapper()
    for i in range(12_000):
        mapper.get_or_create_ref(url.format(i))
    delta = _journal(citation_ref_mapper=mapper).delta("c")
    assert delta is not None and _accepted([NewEvent(EVENT, delta)])
    assert len(canonical_json(delta)) <= DELTA_MAX_BYTES
    resumed = _journal()
    await resumed.restore([SimpleNamespace(type=EVENT, data=delta, seq=1, run_id="r")])  # type: ignore[list-item]
    after: CitationRefMapper = resumed._state["citation_ref_mapper"]
    assert len(after.ref_to_url) < 12_000
    assert after.ref_to_url.items() <= mapper.ref_to_url.items(), "a ref that was not saved names nothing"
    assert after.get_or_create_ref("https://x/new") == "ref12001"
    # A page shown again whose ref was not saved gets a new number too.
    assert after.get_or_create_ref(url.format(11_000)) == "ref12002"


def test_the_last_short_id_stays_when_the_ids_do_not_fit() -> None:
    data: dict[str, Any] = {
        "shortIds": [{"full": f"r{i}", "short": f"R{i}"} for i in range(9000)],
        "knownRecordIds": [f"{i}-" + "k" * 1000 for i in range(9000)],
    }
    bound_delta(data, log=LOG)
    assert len(canonical_json(data)) <= DELTA_MAX_BYTES
    assert data["shortIds"][-1] == {"full": "r8999", "short": "R8999"}


def test_a_record_whose_only_hit_was_dropped_is_still_named() -> None:
    delta = _journal(final_results=[*(_hit("rec-long", i) for i in range(6000)), _hit("rec-last", 0)]).delta("c")
    assert delta is not None and _accepted([NewEvent(EVENT, delta)])
    assert len(delta["finalResults"]) < 6000  # type: ignore[arg-type]
    label = citation_sources(delta)
    assert {s.record_id for s in label.sources} == {"rec-long", "rec-last"}
    assert label.complete, "every record is named, so nothing is missing"


def test_tool_records_past_the_longest_list_are_named_or_the_sources_are_incomplete() -> None:
    whole = [{"id": f"rec-{i}", "connector_name": "DRIVE"} for i in range(NODE_ARRAY + 501)]
    delta = _journal(tool_records=whole).delta("c")
    assert delta is not None and _accepted([NewEvent(EVENT, delta)])
    assert _names(delta) == {r["id"] for r in whole} and MARK not in delta["toolRecords"]  # type: ignore[operator]
    # The same with no room left in the list of ids.
    known = {f"known-{i}" for i in range(NODE_ARRAY)}
    full = _journal(tool_records=whole, known_record_ids=known).delta("c")
    assert full is not None and _accepted([NewEvent(EVENT, full)])
    assert MARK in full["toolRecords"] and not citation_sources(full).complete  # type: ignore[operator]


@pytest.mark.parametrize("more", [{"publicationId": "pub-1"}, {"connector": "ATTACHMENTS"}, {"recordId": None}])
def test_an_entry_a_bare_id_cannot_stand_in_for_leaves_the_sources_incomplete(more: dict[str, Any]) -> None:
    data: dict[str, Any] = {"finalResults": [_hit(f"rec-{i}", i, **more) for i in range(NODE_ARRAY + 1)]}
    bound_delta(data, log=LOG)
    assert _accepted([NewEvent(EVENT, data)])
    assert MARK in data["toolRecords"]
    assert not citation_sources(data).complete


@pytest.mark.parametrize("field", ["knownRecordIds", "knownRecordNames", "shortIds", "fetchSelectedRecords"])
def test_a_list_of_ids_longer_than_node_reads_is_cut_and_says_so(field: str) -> None:
    def entry(i: int) -> Any:  # noqa: ANN401
        named = {"knownRecordNames": {"id": f"r{i}", "name": "n"}, "shortIds": {"full": f"r{i}", "short": f"R{i}"}}
        return named.get(field, f"r{i}")

    exact: dict[str, Any] = {field: [entry(i) for i in range(NODE_ARRAY)]}
    bound_delta(exact, log=LOG)
    assert len(exact[field]) == NODE_ARRAY and "toolRecords" not in exact
    data: dict[str, Any] = {field: [entry(i) for i in range(NODE_ARRAY + 1)]}
    bound_delta(data, log=LOG)
    assert _accepted([NewEvent(EVENT, data)])
    assert data[field][-1] == entry(NODE_ARRAY), "the newest are kept"
    assert data["toolRecords"] == [MARK] and not citation_sources(data).complete


def _names(data: dict[str, Any]) -> set[str]:
    """Every record id ``data`` names, wherever it names it."""
    out = {*data.get("knownRecordIds", []), *data.get("fetchSelectedRecords", [])}
    out |= {n["id"] for n in data.get("knownRecordNames", [])} | {s["full"] for s in data.get("shortIds", [])}
    entries = [*data.get("records", {}).values(), *data.get("toolRecords", []), *data.get("finalResults", [])]
    for entry in entries:
        named = entry.get("metadata", entry) if isinstance(entry, dict) else {}
        out.add(named.get("recordId") or named.get("id") or "")
    return out - {""}


def _random_delta(rng: random.Random) -> dict[str, Any]:
    # Half of them hold only what a bare id can stand in for, and short lists of ids: nothing of those may be missing.
    plain = rng.random() < 0.5
    connectors = ["DRIVE", "SLACK", "CONFLUENCE", *([] if plain else ["ATTACHMENTS", "IMAGE_GENERATION"])]
    kinds = rng.sample(connectors, rng.randint(1, len(connectors)))
    text = "x" * rng.choice([1, 1, 200, 2000])

    def count(*, ids: bool = False) -> int:
        return rng.choice([0, 3, 700] if plain and ids else [0, 0, 3, 700, 4500, 9999, 10_000, 10_001, 14_000])

    def hit(i: int) -> dict[str, Any]:
        more: dict[str, Any] = {"connector": rng.choice(kinds)}
        if not plain and rng.random() < 0.01:
            more["publicationId"] = f"p{i}"
        if not plain and rng.random() < 0.0002:
            more["recordId"] = None
        return {**_hit(f"h{rng.randrange(4_000 if plain else 20_000)}", i, **more), "content": text}

    def record(i: int) -> Any:  # noqa: ANN401
        size = rng.choice([0, 0, 0, 1, 10, 10_001 if rng.random() < 0.01 else 2])
        return {
            "id": f"r{i}", "connector_name": rng.choice(kinds), "path": ["p"] * rng.choice([0, 0, 40]),
            "block_containers": {"blocks": [{"data": text}] * size},
        }

    data: dict[str, Any] = {
        "records": {f"vr{i}": record(i) for i in range(count())},
        "toolRecords": [record(20_000 + i) for i in range(count())],
        "finalResults": [hit(i) for i in range(count())],
        "webRecords": [{"url": f"https://x/{i}", "content": text} for i in range(count())],
        "refs": [{"url": f"https://x/{i}", "ref": f"ref{i}"} for i in range(count())],
        "knownRecordIds": [f"k{i}" for i in range(count(ids=True))],
        "knownRecordNames": [{"id": f"k{i}", "name": "n" * 30} for i in range(count(ids=True))],
        "shortIds": [{"full": f"s{i}", "short": f"R{i}"} for i in range(count(ids=True))],
        "fetchSelectedRecords": [f"f{i}" for i in range(count(ids=True))],
    }
    return {field: value for field, value in data.items() if value}


@pytest.mark.parametrize("seed", range(16))
def test_any_delta_is_held_and_names_every_record_or_says_it_does_not(seed: int) -> None:
    whole = _random_delta(random.Random(seed))
    held = copy.deepcopy(whole)
    bound_delta(held, log=LOG)
    assert _accepted([NewEvent(EVENT, held)])
    assert json_items(held)[0] <= DELTA_MAX_ITEMS and len(canonical_json(held)) <= DELTA_MAX_BYTES
    before, after = citation_sources(whole), citation_sources(held)
    if MARK in held.get("toolRecords", []):
        assert not after.complete
    else:
        assert _names(whole) <= _names(held)
        assert after == before, "the reader's check is asked the same records"
    assert set(untrusted_in(whole)) == set(untrusted_in(held)), "who wrote it is never lost"


def test_a_full_commit_of_small_events_is_within_the_items_too() -> None:
    events = [NewEvent("t", {f"k{i}": i for i in range(26)}) for _ in range(MAX_COMMIT_EVENTS - 1)]
    assert len(pack([*events, NewEvent("t", {"rows": [[0] * 9000] * 9})])) == 1
    assert _accepted([*events, NewEvent("t", {"rows": [[0] * 9000] * 9})])


def test_calls_that_together_hold_too_many_items_are_cut_into_commits_node_accepts() -> None:
    def call(name: str) -> CommitUnit:
        rows = [[0] * 100 for _ in range(600)]
        return CommitUnit((NewEvent("tool.outcome", {"n": name}), NewEvent(EVENT, {"n": name, "rows": rows})))

    parts = pack([call(f"c{i}") for i in range(4)])
    assert all(_accepted(part) for part in parts)
    assert [[e.data["n"] for e in part] for part in parts] == [[f"c{i}"] * 2 for i in range(4)], "no call is cut"
