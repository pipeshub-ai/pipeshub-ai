"""Keyword grep's merge for an agent's caller and under dates.

The merge runs for real over a graph at its interface (``grep_world``): a service-account agent's hits are decided
for its caller too, before the cap; a record whose date is not a finite number is outside every date bound. Under
dates grep says its matches may be incomplete, as its per-connector cut comes before them.
"""
from __future__ import annotations

import json
import logging
import math
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.utils.pattern_match import (
    FILTERED_GREP_NOTE,
    PatternMatchCoverage,
    merge_pattern_match_results,
    render_pattern_match_coverage_note,
)
from harness_core.knowledge.publications import ReadGrant
from tests.unit.utils.grep_world import (
    CALLER,
    ORG,
    READER,
    GrepWorld,
    NoPublications,
    OwnOnlyPublications,
    config_service,
)

pytestmark = pytest.mark.asyncio
LOG = logging.getLogger("grep-filters-test")


@pytest.fixture
def world(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> GrepWorld:  # noqa: ANN401
    monkeypatch.setenv("HOME", str(tmp_path))
    # Landlock may be missing where the unit suite runs; the scan itself is the same.
    monkeypatch.setenv("STORAGE_SEARCH_ALLOW_UNCONFINED", "true")
    monkeypatch.setenv("PATTERN_MATCH_INDEX", "false")
    return GrepWorld(str(tmp_path))


def hits(world: GrepWorld, *names: str, **fields: Any) -> list[dict]:  # noqa: ANN401
    return [{"virtual_record_id": world.record(n).vrid, "connector_id": world.record(n).connector, **fields} for n in names]


def names(world: GrepWorld, entries: list[dict]) -> list[str]:
    return [world.name(e["virtual_record_id"]) for e in entries]


async def merge(world: GrepWorld, raw: list[dict], *, caller: str | None = None, max_records: int = 50,
                time_range: dict | None = None, coverage: PatternMatchCoverage | None = None, graph: Any = None,  # noqa: ANN401
                publications: Any = None) -> tuple[list[dict], dict]:  # noqa: ANN401
    by_vrid: dict[str, dict] = {}
    entries = await merge_pattern_match_results(
        raw_records=raw, virtual_record_id_to_result=by_vrid, user_id=READER, org_id=ORG, blob_store=MagicMock(),
        graph_provider=graph or world.graph(), is_multimodal_llm=False, logger_instance=MagicMock(),
        max_records=max_records, time_range=time_range, coverage=coverage,
        caller_user_id=caller, publications=publications or NoPublications(),
    )
    return entries, by_vrid


# ---- an agent's caller ------------------------------------------------------------------------------------------------


async def test_unread_publications_keep_the_callers_own_matches(world: GrepWorld) -> None:
    class Unread(OwnOnlyPublications):
        async def read_grants(self, user_id: str | None, org_id: str, record_ids: Any, *, own: Any) -> dict:  # noqa: ANN401
            if not own.intersection(record_ids):
                raise RuntimeError("publications unavailable")
            return {rid: ReadGrant("own") for rid in record_ids if rid in own}

    for v in ("v1", "v2"):
        world.add(v, "c1", "falcon")
    world.grant(READER, "v1", "v2")
    world.grant(CALLER, "v2")
    entries, _ = await merge(world, hits(world, "v1", "v2"), caller=CALLER, publications=Unread())
    assert names(world, entries) == ["v2"]


async def test_merge_gate_runs_before_cap(world: GrepWorld) -> None:
    """The agent's caller reads only the third hit. With one listed, it is that one, and nothing reads as cut."""
    for v in ("v1", "v2", "v3"):
        world.add(v, "c1", "falcon")
    world.grant(READER, "v1", "v2", "v3")
    world.grant(CALLER, "v3")
    found = [{**h, "match_count": str(10 - n)} for n, h in enumerate(hits(world, "v1", "v2", "v3"))]
    coverage = PatternMatchCoverage()
    entries, _ = await merge(world, found, caller=CALLER, max_records=1, coverage=coverage,
                             publications=OwnOnlyPublications())
    assert names(world, entries) == ["v3"]
    assert not coverage.records_truncated


async def test_a_record_only_the_reader_opens_is_never_listed_for_its_caller(world: GrepWorld) -> None:
    world.add("mine", "c1", "falcon")
    world.add("shared", "c1", "falcon")
    world.grant(READER, "mine", "shared")
    world.grant(CALLER, "shared")
    entries, _ = await merge(world, hits(world, "mine", "shared"), caller=CALLER, publications=OwnOnlyPublications())
    assert names(world, entries) == ["shared"]


async def test_gate_skipped_without_caller(world: GrepWorld) -> None:
    world.add("v1", "c1", "falcon")
    world.grant(READER, "v1")
    graph = world.graph()
    for caller in (None, READER):
        entries, _ = await merge(world, hits(world, "v1"), caller=caller, graph=graph)
        assert names(world, entries) == ["v1"]
    graph.check_access.assert_not_called()


async def test_a_gate_that_cannot_decide_lists_nothing(world: GrepWorld) -> None:
    world.add("v1", "c1", "falcon")
    world.grant(READER, "v1")
    world.grant(CALLER, "v1")
    graph = world.graph()
    graph.check_access = AsyncMock(side_effect=RuntimeError("down"))
    entries, _ = await merge(world, hits(world, "v1"), caller=CALLER, graph=graph)
    assert entries == []


# ---- dates ------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("stamp", [math.nan, math.inf, -math.inf])
async def test_non_finite_dates_fail_bounds(world: GrepWorld, stamp: float) -> None:
    world.add("v1", "c1", "falcon", created=stamp)
    world.grant(READER, "v1")
    for bounds in ({"source_created_after_ms": 1}, {"source_created_before_ms": 10**15}):
        entries, _ = await merge(world, hits(world, "v1"), time_range=bounds)
        assert entries == [], bounds
    # control: a finite stamp inside the bounds is kept
    world.records[0].created = 5000
    entries, _ = await merge(world, hits(world, "v1"), time_range={"source_created_after_ms": 1})
    assert names(world, entries) == ["v1"]


def test_filtered_note_is_rendered() -> None:
    coverage = PatternMatchCoverage(filter_incomplete=True)
    assert not coverage.complete
    assert FILTERED_GREP_NOTE in render_pattern_match_coverage_note(coverage)


# ---- through execute_search ------------------------------------------------------------------------------------------


def _retrieval() -> MagicMock:
    retrieval = MagicMock()
    retrieval.scope_for = AsyncMock(side_effect=AssertionError("no scope is computed under dates alone"))
    retrieval.search_with_filters = AsyncMock(return_value={
        "status_code": 200, "searchResults": [], "virtual_to_record_map": {},
    })
    retrieval.lexical_search_available = AsyncMock(return_value=False)
    return retrieval


def _state(world: GrepWorld, retrieval: Any, filters: dict, **extra: Any) -> dict:  # noqa: ANN401
    return {
        "logger": LOG, "retrieval_service": retrieval, "graph_provider": world.graph(),
        "config_service": config_service(), "org_id": ORG, "user_id": READER,
        "user_info": {"userId": READER, "orgId": ORG}, "filters": filters, "final_results": [], **extra,
    }


@pytest.fixture
def plain_search(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.agents.actions.knowledge_graph.ops.timeline import (
        TIMELINE_SUMMARIES_ENV_VAR,
    )

    monkeypatch.setenv(TIMELINE_SUMMARIES_ENV_VAR, "false")


async def test_dates_only_grep_sets_coverage_note(world: GrepWorld, plain_search: None) -> None:
    """Under dates grep keeps today's per-connector cut before the dates, and says so, whatever matched."""
    from app.agents.actions.knowledge_graph.ops.search import execute_search
    from app.modules.retrieval.turn_filters import TURN_TIME_RANGE_STATE_KEY

    world.add("a", "c1", "nothing here")
    world.grant(READER, "a")
    dated = _state(world, _retrieval(), {"apps": ["c1"], "kb": []}, **{TURN_TIME_RANGE_STATE_KEY: {"source_created_after_ms": 1}})
    out = await execute_search(dated, "falcon")
    assert FILTERED_GREP_NOTE in (out if isinstance(out, str) else json.dumps(out))
    # control: without dates there is no such note
    out = await execute_search(_state(world, _retrieval(), {"apps": ["c1"], "kb": []}), "falcon")
    assert FILTERED_GREP_NOTE not in (out if isinstance(out, str) else json.dumps(out))


async def test_an_agents_grep_answers_its_caller(world: GrepWorld, plain_search: None) -> None:
    """``execute_search`` hands the merge the agent's caller: a keyword hit only the agent's reader opens is not
    listed for its caller; the one both read is. Without a caller both are."""
    from unittest.mock import patch

    from app.agents.actions.knowledge_graph.ops import search as search_ops
    from app.agents.actions.knowledge_graph.ops.search import execute_search

    world.add("mine", "c1", "falcon")
    world.add("shared", "c1", "falcon")
    world.grant(READER, "mine", "shared")
    world.grant(CALLER, "shared")
    seen: list[str | None] = []
    real = search_ops.merge_pattern_match_results

    async def spy(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        seen.append(kwargs.get("caller_user_id"))
        return await real(*args, **kwargs)

    filters = {"apps": ["c1"], "kb": []}
    agent = _state(world, _retrieval(), filters)
    agent["user_info"] = {**agent["user_info"], "callerUserId": CALLER}
    with patch.object(search_ops, "merge_pattern_match_results", spy), \
            patch("app.harness.knowledge.read_gate.KnowledgePublications", return_value=OwnOnlyPublications()):
        out = await execute_search(agent, "falcon")
        text = out if isinstance(out, str) else json.dumps(out)
        assert seen == [CALLER]
        assert "doc shared" in text and "doc mine" not in text, text
        out = await execute_search(_state(world, _retrieval(), filters), "falcon")
        text = out if isinstance(out, str) else json.dumps(out)
        assert "doc shared" in text and "doc mine" in text, text
