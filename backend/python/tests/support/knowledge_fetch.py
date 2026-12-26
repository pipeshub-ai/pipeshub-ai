"""Shared setup for the knowledge-graph fetch tests: stored records shaped as the blob store returns them, a stand-in
agent context, the fetch run end to end against a stubbed record tool, and readers of what it showed.

Used by the fetch sizing, private-budget, fetch-by-ref, size-by-chars and whole-document suites, so none of them
imports another collected test module.
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from app.agents.actions.knowledge_graph.ops.fetch import execute_fetch_record
from app.agents.agent_loop.private_turn import PROFILE_STATE_KEY
from app.agents.chat_modes.private_mode import ChatProfile
from app.ai_mode.budget import STARTING_BUDGETS
from app.ai_mode.contract import load_contract
from app.ai_mode.resolver import ResolvedMode
from app.models.blocks import BlockType, GroupType

CITE_RULE = "\n\nCite facts from the above"
# How `text_record` writes each block: "<name> para <index> ...".
PARA = re.compile(r"\b(\w+) para (\d+)\b")


def text_record(name: str, blocks: int, chars: int) -> dict[str, Any]:
    """A stored text record ``rec-<name>`` of ``blocks`` blocks of ``chars`` characters each."""
    return {
        "id": f"rec-{name}",
        "virtual_record_id": f"vr-{name}",
        "record_name": f"Doc {name}",
        "frontend_url": "https://app.test",
        "context_metadata": f"Record ID: rec-{name}\nName: Doc {name}",
        "block_containers": {
            "blocks": [
                {"index": i, "type": BlockType.TEXT.value,
                 "data": (f"{name} para {i} " + "lorem ipsum " * (chars // 12 + 1))[:chars]}
                for i in range(blocks)
            ],
            "block_groups": [],
        },
    }


def sheet(name: str, rows: int) -> dict[str, Any]:
    """A stored spreadsheet record: one table of ``rows`` rows."""
    record = text_record(name, 0, 0)
    record["block_containers"] = {
        "blocks": [
            {"index": i, "type": BlockType.TABLE_ROW.value, "parent_index": 0,
             "data": {"row_natural_language_text": (f"row {i}: " + "cell value " * 10)[:50]}}
            for i in range(rows)
        ],
        "block_groups": [{
            "index": 0, "type": GroupType.TABLE.value, "data": {"table_summary": "Sheet1"},
            "children": {"block_ranges": [{"start": 0, "end": rows - 1}]},
        }],
    }
    return record


def hits(name: str, indices: list[int]) -> MagicMock:
    """A retrieval service whose search matches these blocks of ``rec-<name>``, best first."""
    service = MagicMock()
    service.search_with_filters = AsyncMock(return_value={"searchResults": [
        {"metadata": {"virtualRecordId": f"vr-{name}", "blockIndex": i}, "score": 1.0 - n / 100}
        for n, i in enumerate(indices)
    ]})
    return service


def fetch_context(**overrides: object) -> SimpleNamespace:
    """A stand-in agent context for a fetch (Cloud)."""
    graph = AsyncMock()
    graph.config_service = MagicMock()
    values: dict[str, Any] = {
        "model_name": "gpt-4", "org_id": "org-1", "user_id": "user-1",
        "graph_provider": graph, "full_records_fetched": set(), "tool_state": {},
        "is_multimodal_llm": False, "context_length": 128_000, "query": "q",
        "retrieval_service": None, "needs_whole_document": False,
        "include_retrieval_context": True,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def cpu_profile() -> ChatProfile:
    """The cpu mode's chat profile, with its starting budget."""
    contract = load_contract()
    return ChatProfile(
        ResolvedMode("cpu", contract.policy("cpu"), "stored", False, None, contract.version, {}), STARTING_BUDGETS["cpu"],
    )


def private_context(**overrides: object) -> SimpleNamespace:
    """`fetch_context` on a cpu turn."""
    context = fetch_context(**overrides)
    context.tool_state[PROFILE_STATE_KEY] = cpu_profile()
    return context


async def fetch_parts(context: SimpleNamespace, records: list[dict[str, Any]], **kwargs: object) -> list:
    """The fetch's output as a list, run end to end with the record tool answering ``records``: its text and any
    images it returned."""
    structured = MagicMock()
    structured.coroutine = AsyncMock(return_value={"ok": True, "records": records, "not_available_ids": []})
    with patch("app.utils.fetch_full_record.create_fetch_full_record_tool", return_value=structured):
        output, mapper = await execute_fetch_record(
            context=context, virtual_records={},
            citation_ref_mapper=context.tool_state.get("citation_ref_mapper"),
            record_ids=[r["id"] for r in records], reason="read it", **kwargs,
        )
    context.tool_state["citation_ref_mapper"] = mapper
    data = output.data
    return list(data) if isinstance(data, list) else [str(data)]


async def fetch(context: SimpleNamespace, records: list[dict[str, Any]], **kwargs: object) -> str:
    """The fetch's text (`fetch_parts`, images left out)."""
    parts = await fetch_parts(context, records, **kwargs)
    return "".join(getattr(part, "text", part if isinstance(part, str) else "") or "" for part in parts)


def shown(text: str, name: str) -> set[int]:
    """The blocks of ``rec-<name>`` (a `text_record`) that ``text`` shows."""
    return {int(i) for n, i in PARA.findall(text) if n == name}


def outcome(context: SimpleNamespace, record_id: str) -> dict[str, Any]:
    """The last render-ledger entry the fetch wrote for ``record_id``."""
    return context.tool_state["fetch_render_outcomes"][record_id][-1]


def records_part(text: str) -> str:
    """The fetch's text up to its citation rule."""
    return text[:text.index(CITE_RULE)]
