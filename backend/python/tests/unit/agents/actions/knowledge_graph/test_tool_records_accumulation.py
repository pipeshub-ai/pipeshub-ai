"""The run's ``tool_records`` holds every record a search showed, across searches.

The records a search shows are built by ``get_record``: they carry ``id`` and ``virtual_record_id`` and no ``_id``. Keyed on
``_id``, every record of the run keyed on ``None``, so after the first search (or a prefetch) no later search's records joined.
These run the real search pipeline with records of that shape; only retrieval, blob loading and graph enrichment are stood in for.
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.actions.knowledge_graph.ops.results import dedupe_append_tool_records
from app.agents.actions.knowledge_graph.ops.search import execute_search
from app.agents.actions.knowledge_graph.ops.timeline import _remember_shown, _Shown
from app.harness.citations import EVENT, CitationJournal
from app.models.blocks import BlockType
from app.utils.citations import LISTED_FACTS_KEY, normalize_citations_and_chunks
from harness_core.journal import JournalEvent

_SEARCH = "app.agents.actions.knowledge_graph.ops.search"
_BUILDER = "app.modules.retrieval.context.builder"


@pytest.fixture(autouse=True)
def _targeted_retrieval_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TARGETED_RETRIEVAL", "false")


def _record(vrid: str) -> dict[str, Any]:
    """A record as ``get_record`` builds it: ``id``, ``virtual_record_id``, no ``_id``."""
    return {
        "id": f"rec-{vrid}",
        "virtual_record_id": vrid,
        "record_name": f"Doc {vrid}",
        "context_metadata": f"Record ID: rec-{vrid}\nName: Doc {vrid}",
        "frontend_url": "https://app.example",
        "block_containers": {
            "blocks": [{"type": BlockType.TEXT.value, "data": f"{vrid} block {i}"} for i in range(3)],
            "block_groups": [],
        },
    }


def _unit(vrid: str, score: float) -> dict[str, Any]:
    return {"virtual_record_id": vrid, "block_index": 1, "block_type": BlockType.TEXT.value, "content": f"{vrid} block 1",
            "metadata": {}, "score": score}


def _state(**extra: Any) -> dict[str, Any]:  # noqa: ANN401
    retrieval = AsyncMock()
    retrieval.search_with_filters.return_value = {
        "status_code": 200,
        "searchResults": [{"virtual_record_id": v} for v in ("a", "b", "c", "d")],
        "virtual_to_record_map": {},
    }
    return {"logger": MagicMock(), "retrieval_service": retrieval, "graph_provider": AsyncMock(), "config_service": None,
            "org_id": "o1", "user_id": "u1", "filters": {"apps": ["app-1"], "kb": []}, **extra}


async def _search(state: dict[str, Any], vrids: list[str]) -> None:
    records = {v: _record(v) for v in vrids}
    units = [_unit(v, 0.9 - i / 10) for i, v in enumerate(vrids)]

    async def flatten(_results, _blob, _org, _mm, vr_map, *_a, **_kw) -> list[dict[str, Any]]:
        vr_map.update(records)
        return [dict(u) for u in units]

    with patch(f"{_BUILDER}.get_flattened_results", side_effect=flatten), \
            patch(f"{_BUILDER}.enrich_records_with_graph_context", new_callable=AsyncMock), \
            patch(f"{_SEARCH}.BlobStorage"):
        await execute_search(state, "annual fee")


def _ids(state: dict[str, Any]) -> list[str]:
    return [r["id"] for r in state["tool_records"]]


@pytest.mark.asyncio
async def test_a_second_search_adds_the_records_it_showed() -> None:
    state = _state()
    await _search(state, ["a", "b"])
    await _search(state, ["c", "d"])
    assert _ids(state) == ["rec-a", "rec-b", "rec-c", "rec-d"]


@pytest.mark.asyncio
async def test_a_search_after_a_prefetch_adds_the_records_it_showed() -> None:
    """The prefetch puts its records in ``tool_records`` first (``chat_modes/setup.py``); a search in the run still adds its own."""
    state = _state(tool_records=[_record("p1"), _record("p2")])
    await _search(state, ["c"])
    assert _ids(state) == ["rec-p1", "rec-p2", "rec-c"]


@pytest.mark.asyncio
async def test_a_record_shown_again_is_held_once_newest_shown_last() -> None:
    state = _state()
    await _search(state, ["a", "b"])
    await _search(state, ["c", "a"])
    assert _ids(state) == ["rec-b", "rec-c", "rec-a"]


@pytest.mark.asyncio
async def test_a_citation_of_the_second_searchs_record_normalises() -> None:
    """Measured: this normalised before the fix too, with or without ``virtual_record_id_to_result``, because the cited block is in
    ``final_results``, which every search appends to. Pinned so the fix keeps it: the citation resolves to the block its link names."""
    state = _state()
    await _search(state, ["a", "b"])
    await _search(state, ["c"])
    refs = state["citation_ref_mapper"].ref_to_url
    ref, url = next((r, url) for r, url in refs.items() if "/rec-c/" in url)
    block = re.search(r"blockIndex=(\d+)", url).group(1)
    answer = f"The fee is in the third document [{ref}]."
    for vmap in (state["virtual_record_id_to_result"], None):
        normalized, citations = normalize_citations_and_chunks(
            answer, state["final_results"], state["tool_records"], ref_to_url=refs, virtual_record_id_to_result=vmap,
        )
        assert [c["content"] for c in citations] == [f"c block {block}"], (vmap is None, normalized)
        assert re.search(r"\[1\]", normalized), normalized


def test_a_listing_row_is_kept_beside_the_record_it_lists() -> None:
    listed = {"id": "rec-a", "virtual_record_id": "a", LISTED_FACTS_KEY: "amount: 10"}
    got = dedupe_append_tool_records([listed], [_record("a")])
    assert got[0] is listed and [r["id"] for r in got] == ["rec-a", "rec-a"]


def test_records_keyed_by_graph_key_or_content_id_and_unkeyed_ones_are_kept() -> None:
    by_key = {"_key": "k1", "virtual_record_id": "x"}
    by_vrid = {"virtual_record_id": "y"}
    nothing = {"record_name": "no identity"}
    got = dedupe_append_tool_records([by_key, by_vrid, nothing, "not a record"], [{"_key": "k1", "virtual_record_id": "x", "n": 2}, {"virtual_record_id": "y", "n": 2}])
    assert got[:2] == [nothing, "not a record"] and [r.get("n") for r in got[2:]] == [2, 2]
    assert dedupe_append_tool_records({"oops": 1}, [by_vrid]) == [by_vrid]


def _context(state: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(tool_state=state, root_agent_spec=None)


def _event(seq: int, data: dict[str, Any]) -> JournalEvent:
    return JournalEvent(
        org_id="org-1", session_id="ses-1", stream_id="ses-1", seq=seq, run_id="run-1", attempt_id="att-1", fence=1,
        type=EVENT, schema_version=1, critical=False, ts="2026-10-01T12:00:00Z", writer="worker", visibility="owner",
        data=data,
    )


async def _restored_ids(events: list[JournalEvent]) -> list[str]:
    resumed: dict[str, Any] = {}
    await CitationJournal(_context(resumed)).restore(events)
    return [r["id"] for r in resumed.get("tool_records") or []]


@pytest.mark.asyncio
async def test_a_resumed_run_restores_tool_records_after_a_search_shows_a_record_again() -> None:
    """The citation journal rebuilds the list a search left, though a re-shown record moved: every record, in order."""
    state = _state()
    journal = CitationJournal(_context(state))
    events = []
    for seq, vrids in enumerate((["a", "b"], ["c", "a"]), 1):
        await _search(state, vrids)
        delta = journal.delta(f"c{seq}")
        assert delta is not None
        events.append(_event(seq, dict(delta)))
    assert _ids(state) == ["rec-b", "rec-c", "rec-a"]
    assert await _restored_ids(events) == _ids(state)


@pytest.mark.asyncio
async def test_a_resumed_run_restores_tool_records_after_a_timeline_shows_a_record_again() -> None:
    state: dict[str, Any] = {}
    journal = CitationJournal(_context(state))
    events = []
    for seq, vrids in enumerate((["a", "b"], ["c", "a"]), 1):
        _remember_shown(state, _Shown(records={v: _record(v) for v in vrids}))
        delta = journal.delta(f"c{seq}")
        assert delta is not None
        events.append(_event(seq, dict(delta)))
    assert _ids(state) == ["rec-b", "rec-c", "rec-a"]
    assert await _restored_ids(events) == _ids(state)


def test_records_that_share_an_id_are_each_kept_by_their_content_id() -> None:
    """Records with one id can hold different content (each stored part of a file is read as the file's record, with its
    own content id), and records with different ids can share stored content: each is kept, and only the same record
    shown again replaces its copy."""
    part_1, part_2 = {**_record("p1"), "id": "rec-file"}, {**_record("p2"), "id": "rec-file"}
    held = dedupe_append_tool_records([], [part_1, part_2])
    assert [r["virtual_record_id"] for r in held] == ["p1", "p2"]
    again = {**_record("p1"), "id": "rec-file", "record_name": "newer"}
    assert [(r["virtual_record_id"], r["record_name"]) for r in dedupe_append_tool_records(held, [again])] == [
        ("p2", "Doc p2"), ("p1", "newer"),
    ]
    one, two = {**_record("same"), "id": "rec-1"}, {**_record("same"), "id": "rec-2"}
    assert [r["id"] for r in dedupe_append_tool_records([one], [two])] == ["rec-1", "rec-2"]


@pytest.mark.asyncio
async def test_records_that_share_an_id_both_survive_a_journal_round_trip() -> None:
    state: dict[str, Any] = {}
    journal = CitationJournal(_context(state))
    events = []
    for seq, vrid in enumerate(("p1", "p2"), 1):
        state["tool_records"] = dedupe_append_tool_records(state.get("tool_records"), [{**_record(vrid), "id": "rec-file"}])
        delta = journal.delta(f"c{seq}")
        assert delta is not None
        events.append(_event(seq, dict(delta)))
    resumed: dict[str, Any] = {}
    await CitationJournal(_context(resumed)).restore(events)
    assert [r["virtual_record_id"] for r in resumed["tool_records"]] == [r["virtual_record_id"] for r in state["tool_records"]] == ["p1", "p2"]


def _row(rid: str, facts: str) -> dict[str, Any]:
    return {"id": rid, "record_name": f"Doc {rid}", LISTED_FACTS_KEY: facts}


@pytest.mark.parametrize("child_facts", ["owner: Ann", ""])
def test_a_childs_listing_of_a_record_the_parent_listed_keeps_both_listings_facts(child_facts: str) -> None:
    """A citation of the parent's listing row keeps its URL after the child's sources are adopted, so the row it resolves
    to must still quote what the parent's listing said, joined with what the child's said (as a listing run twice does)."""
    from app.harness.assembly.deep import _merge  # pyright: ignore[reportPrivateUsage]

    state: dict[str, Any] = {"tool_records": [_row("rec-a", "amount: 10"), _record("b")]}
    _merge(state, {"toolRecords": [_row("rec-a", child_facts)]})
    rows = [r for r in state["tool_records"] if LISTED_FACTS_KEY in r]
    assert [(r["id"], r[LISTED_FACTS_KEY]) for r in rows] == [("rec-a", " · ".join(f for f in ("amount: 10", child_facts) if f))]


def test_a_record_shown_again_is_still_replaced_whole() -> None:
    """Joining is for a listing's facts only: a content record shown again replaces its earlier copy."""
    older, newer = {**_record("a"), "record_name": "old"}, {**_record("a"), "record_name": "new"}
    assert dedupe_append_tool_records([older], [newer]) == [newer]


async def _search_records(state: dict[str, Any], records: dict[str, dict[str, Any]]) -> None:
    units = [_unit(v, 0.9 - i / 10) for i, v in enumerate(records)]

    async def flatten(_results, _blob, _org, _mm, vr_map, *_a, **_kw) -> list[dict[str, Any]]:
        vr_map.update(records)
        return [dict(u) for u in units]

    with patch(f"{_BUILDER}.get_flattened_results", side_effect=flatten), \
            patch(f"{_BUILDER}.enrich_records_with_graph_context", new_callable=AsyncMock), \
            patch(f"{_SEARCH}.BlobStorage"):
        await execute_search(state, "annual fee")


@pytest.mark.asyncio
async def test_one_search_and_a_later_one_keep_every_record_that_shares_an_id() -> None:
    """A search shows one record per content id; two of them can carry one id (stored parts of one file)."""
    state = _state()
    parts = {v: {**_record(v), "id": "rec-file"} for v in ("p1", "p2")}
    await _search_records(state, parts)
    assert sorted(r["virtual_record_id"] for r in state["tool_records"]) == ["p1", "p2"]
    await _search_records(state, {"p2": parts["p2"]})
    assert sorted(r["virtual_record_id"] for r in state["tool_records"]) == ["p1", "p2"]
