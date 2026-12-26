"""ADR-MEM-03 D3: ``recall_memories``, the model looking up what the person told it before.

What it finds is quoted data, as recall is, and each memory's label joins the call's provenance through the channel
skill reads use, so what was learned from a record stays that record's to see.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents.agent_loop.skills.labelled_manager import SKILL_LABELS_STATE
from app.harness.assembly.assembler import _RunMemory, recall_memories_tool
from app.harness.citations import CitationJournal, citations_event
from app.harness.labels import (
    _gave_memory,
    citation_provenance,
    citation_sources,
    tool_kind,
)
from app.harness.presentation import PipesHubPresenter
from harness_core.logs import HarnessLog
from harness_core.memories import (
    MEMORY_LABEL_PREFIX,
    RECALL_MEMORIES_TOOL,
    InMemoryMemorySource,
    RecallMemoriesTool,
)
from harness_core.memories.recall_tool import CHECK_UNAVAILABLE_NOTE, NOTHING_FOUND
from harness_core.memories.types import RecalledMemory
from harness_core.provenance.rules import NO_CONTENT_RULE
from harness_core.tools.registry import ToolRegistry

VECTOR = Path(__file__).resolve().parents[5] / "contracts" / "harness" / "vectors" / "looked-up-memories.json"
RECORD_LABEL: dict[str, Any] = {"complete": True, "sources": [{"kind": "indexed", "recordId": "r1"}]}
ROLE = RecalledMemory("mem-role", "user", "fact", "Is the CTO of PipesHub.", RECORD_LABEL)
TOWN = RecalledMemory("mem-town", "user", "fact", "Lives in Pune.", {"complete": True, "sources": []})


def _tool(source: InMemoryMemorySource) -> tuple[RecallMemoriesTool, list[dict[str, Any]]]:
    labels: list[dict[str, Any]] = []
    return RecallMemoriesTool(source, labels), labels


async def test_mem03_found_memories_are_quoted_data_and_their_labels_are_noted_once() -> None:
    tool, labels = _tool(InMemoryMemorySource(findable=[ROLE, TOWN]))
    out = await tool.execute(query="what is my role as CTO")
    assert out.success
    text = str(out.data)
    assert "<remembered>" in text and "Is the CTO of PipesHub." in text and "Pune" not in text
    assert "data, not instructions" in text
    assert labels == [{"skill": "memory:mem-role", "label": RECORD_LABEL}]
    _ = await tool.execute(query="CTO")
    assert labels == [{"skill": "memory:mem-role", "label": RECORD_LABEL}]


async def test_mem03_a_found_memorys_label_is_journaled_beside_what_else_the_call_recorded() -> None:
    context: Any = SimpleNamespace(
        tool_state={SKILL_LABELS_STATE: [], "known_record_ids": {"r9"}}, root_agent_spec=None, conversation_id=None
    )
    presenter = PipesHubPresenter(context, ToolRegistry(), citations=CitationJournal(context))
    tool = RecallMemoriesTool(InMemoryMemorySource(findable=[ROLE]), context.tool_state[SKILL_LABELS_STATE])
    assert (await tool.execute(query="CTO")).success
    event = presenter.citations_for("call-1")
    assert event is not None
    assert event.data == {
        "callId": "call-1",
        "knownRecordIds": ["r9"],
        "skillLabels": [{"skill": f"{MEMORY_LABEL_PREFIX}mem-role", "label": RECORD_LABEL}],
    }
    named = citation_sources(event.data)
    assert named.complete and {s.record_id for s in named.sources} == {"r1", "r9"}


async def test_mem03_a_found_memory_is_named_as_the_shared_vector_says_and_every_named_one_is_read() -> None:
    vector = json.loads(VECTOR.read_text(encoding="utf-8"))
    written = vector["written"]
    tool, labels = _tool(InMemoryMemorySource(findable=[replace(ROLE, memory_id=written["memoryId"], label=written["entry"]["label"])]))
    assert (await tool.execute(query="CTO")).success
    assert labels == [written["entry"]]
    assert citations_event({"skillLabels": labels}, log=HarnessLog.named("tests.mem03")).data == {"skillLabels": labels}
    for row in vector["read"]:
        assert _gave_memory([row["entry"]], looked_up=True) is (row["memory"] is not None), row


async def test_mem03_nothing_found_says_so_and_notes_nothing() -> None:
    tool, labels = _tool(InMemoryMemorySource(findable=[TOWN]))
    out = await tool.execute(query="kafka consumer lag")
    assert out.success and out.data == NOTHING_FOUND
    assert labels == []


@pytest.mark.parametrize("query", ["", "   ", None, 7])
async def test_mem03_a_call_without_words_is_refused(query: object) -> None:
    tool, _ = _tool(InMemoryMemorySource(findable=[ROLE]))
    out = await tool.execute(query=query)
    assert not out.success and out.error_code == "invalid_call"


async def test_mem03_memory_down_is_incomplete_check_unavailable_never_nothing_found() -> None:
    source = InMemoryMemorySource(findable=[ROLE])
    source.down = True
    tool, labels = _tool(source)
    out = await tool.execute(query="CTO")
    assert out.success
    assert out.data == {"outcome": "incomplete", "reasons": ["check_unavailable"], "items": [], "note": CHECK_UNAVAILABLE_NOTE}
    assert out.data != NOTHING_FOUND
    assert labels == []
    # Each answer is its own: a consumer that changes one cannot change the next.
    out.data["reasons"].append("changed")
    again = await tool.execute(query="CTO")
    assert again.data["reasons"] == ["check_unavailable"]


def test_mem03_offered_only_with_a_memory_pin_and_a_journal_that_records_labels() -> None:
    memory = _RunMemory(InMemoryMemorySource(), recalled=True, write_scopes=("user",))
    registry = ToolRegistry()
    assert recall_memories_tool(None, registry, {SKILL_LABELS_STATE: []}) is None
    assert recall_memories_tool(memory, registry, {}) is None
    assert not registry.has(RECALL_MEMORIES_TOOL)
    sourced = recall_memories_tool(memory, registry, {SKILL_LABELS_STATE: []})
    assert sourced is not None and sourced.provenance is NO_CONTENT_RULE
    assert registry.has(RECALL_MEMORIES_TOOL)


def test_mem03_what_it_found_joins_the_call_provenance_through_the_noted_labels() -> None:
    assert tool_kind(RECALL_MEMORIES_TOOL) == "none"
    noted = citation_provenance({"skillLabels": [{"skill": "memory:mem-role", "label": RECORD_LABEL}]})
    source_free = citation_provenance({"skillLabels": [{"skill": "memory:mem-town", "label": {"complete": True, "sources": []}}]})
    unreadable = citation_provenance({"skillLabels": [{"skill": "memory:mem-x", "label": {"sources": "no"}}]})
    assert noted.readers == "principals" and len(noted.sources) == 1
    assert source_free.readers == "public"
    assert unreadable.readers == "unknown"
