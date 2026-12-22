"""The shared knowledge-graph fetch setup (`tests.support.knowledge_fetch`) does what its suites rely on."""

from __future__ import annotations

import pytest

from app.agents.agent_loop.private_turn import PROFILE_STATE_KEY
from tests.support.knowledge_fetch import (
    fetch,
    fetch_context,
    hits,
    outcome,
    private_context,
    records_part,
    sheet,
    shown,
    text_record,
)


def test_the_stored_records_have_the_shape_the_fetch_reads() -> None:
    record = text_record("a", 3, 40)
    assert record["id"] == "rec-a" and len(record["block_containers"]["blocks"]) == 3
    assert record["block_containers"]["blocks"][1]["data"].startswith("a para 1 ")
    assert sheet("s", 5)["block_containers"]["block_groups"][0]["children"]["block_ranges"] == [{"start": 0, "end": 4}]


async def test_a_small_record_is_fetched_whole_and_its_blocks_read_back() -> None:
    context = fetch_context()
    text = await fetch(context, [text_record("a", 3, 40)])
    assert shown(text, "a") == {0, 1, 2}
    assert shown(records_part(text), "a") == {0, 1, 2}
    assert outcome(context, "rec-a")["complete"] is True


@pytest.mark.parametrize("indices", [[], [5, 2]])
async def test_hits_answer_the_blocks_asked_for_best_first(indices: list[int]) -> None:
    answer = await hits("a", indices).search_with_filters()
    assert [r["metadata"]["blockIndex"] for r in answer["searchResults"]] == indices


def test_a_private_context_runs_on_the_cpu_profile() -> None:
    profile = private_context().tool_state[PROFILE_STATE_KEY]
    assert profile.private and profile.resolved.mode == "cpu"
