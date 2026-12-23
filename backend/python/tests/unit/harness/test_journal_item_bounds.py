"""What a run saves of its search results stays within the items Node reads in one request, not only its bytes."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.harness.citations import (
    DELTA_MAX_ITEMS,
    EVENT,
    TRIMMED_KEY,
    CitationJournal,
    bound_delta,
)
from app.modules.parsers.code_parser.code_file_parser import CodeFileParser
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


@pytest.mark.parametrize("field", ["refs", "webRecords", "finalResults", "records"])
def test_many_small_entries_are_held_too(field: str) -> None:
    entries = [{"url": f"https://x/{i}", "ref": f"ref{i}", "a": 1, "b": 2, "c": 3, "d": 4, "e": 5} for i in range(15_000)]
    data: dict[str, Any] = {field: {str(i): e for i, e in enumerate(entries)} if field == "records" else entries}
    bound_delta(data, log=LOG)
    assert json_items(data)[0] <= DELTA_MAX_ITEMS
    assert _accepted([NewEvent(EVENT, data)])
    assert data[field]["0" if field == "records" else 0]["url"] == "https://x/0", "the oldest are kept"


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
