"""What the model is told about each knowledge tool (its path, descriptions and argument schema) is pinned.

A change to a tool's code must not change these by accident: the snapshot in ``fixtures/kg_tool_schemas.json`` is
rewritten only on purpose, with ``python -m tests.unit.agents.actions.knowledge_graph.test_kg_tool_schema_snapshot``
run from ``backend/python``, and the diff is reviewed with the change.
"""
from __future__ import annotations

import dataclasses
import enum
import inspect
import json
from pathlib import Path
from typing import Any

from app.agent_loop_lib.tools.decorators import TOOL_META_ATTR
from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph
from app.agents.actions.knowledge_hub.knowledge_hub import KnowledgeHub

SNAPSHOT = Path(__file__).parent / "fixtures" / "kg_tool_schemas.json"


def _plain(value: object) -> object:
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def tool_surfaces() -> dict[str, Any]:
    out: dict[str, Any] = {}
    for toolset in (KnowledgeGraph, KnowledgeHub):
        for name, method in inspect.getmembers(toolset, predicate=inspect.isfunction):
            meta = getattr(method, TOOL_META_ATTR, None)
            if meta is None:
                continue
            out[meta.path] = {
                "method": name,
                "short_description": meta.short_description,
                "description": meta.description,
                "display_name": meta.display_name,
                "result_schema": _plain(meta.result_schema),
                "parameters": [_plain(dataclasses.asdict(p)) for p in meta.parameters],
                "signature": [p for p in inspect.signature(method).parameters if p != "self"],
            }
    return dict(sorted(out.items()))


def test_every_knowledge_tool_tells_the_model_what_the_snapshot_says() -> None:
    assert tool_surfaces() == json.loads(SNAPSHOT.read_text(encoding="utf-8"))


if __name__ == "__main__":
    SNAPSHOT.write_text(json.dumps(tool_surfaces(), indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
