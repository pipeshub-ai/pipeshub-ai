"""A deleted knowledge base is taken out of every agent's knowledge limits, and a limit is never widened."""

from __future__ import annotations

import json
from typing import Any

from app.agents.knowledge_cleanup import KNOWLEDGE, drop_from_agent_knowledge


class Graph:
    def __init__(self, docs: dict[str, dict[str, Any]]) -> None:
        self.docs = docs
        self.removed: list[str] = []
        self.edits: dict[str, str] = {}

    async def get_documents_paginated(
        self, collection: str, limit: int = 50, sort_field: str = "_key", after_key: str | None = None,
        raise_on_error: bool = False,
    ) -> list[dict]:
        assert collection == KNOWLEDGE
        keys = sorted(k for k in self.docs if after_key is None or k > after_key)[:limit]
        return [{"_key": k, **self.docs[k]} for k in keys]

    def _edit_meanwhile(self, key: str) -> None:
        """An agent edit saved between the page read and the write (once per key)."""
        edit = self.edits.pop(key, None)
        if edit is not None:
            self.docs[key]["filters"] = edit

    async def update_node_fields_if_match(self, key: str, collection: str, updates: dict, expected: dict) -> bool:
        self._edit_meanwhile(key)
        if any(self.docs[key].get(f) != v for f, v in expected.items()):
            return False
        self.docs[key].update(updates)
        return True

    async def delete_nodes_if(self, collection: str, keys: list[str], *, conditions: list) -> list[str]:
        from app.services.graph_db.conditions import holds

        gone = []
        for key in keys:
            self._edit_meanwhile(key)
            if all(holds(c, self.docs[key]) for c in conditions):
                self.removed.append(key)
                self.docs.pop(key)
                gone.append(key)
        return gone

    async def get_document(self, key: str, collection: str, raise_on_error: bool = False) -> dict | None:
        return self.docs.get(key)


async def test_the_deleted_id_leaves_a_limit_and_a_limit_left_empty_takes_its_source_with_it() -> None:
    graph = Graph({
        "k-two": {"filters": json.dumps({"recordGroups": ["kb-gone", "kb-kept"], "other": 1})},
        "k-only": {"filters": json.dumps({"recordGroups": ["kb-gone"]})},
        "k-other": {"filters": json.dumps({"recordGroups": ["kb-kept"]})},
        "k-whole": {"connectorId": "kb-gone", "filters": ""},
        "k-bad": {"filters": "kb-gone{"},
    })

    assert await drop_from_agent_knowledge(graph, "kb-gone") == {"edited": 1, "removed": 1}  # type: ignore[arg-type]

    edited = json.loads(graph.docs["k-two"]["filters"])
    assert edited["recordGroups"] == ["kb-kept"] and edited["other"] == 1
    assert graph.removed == ["k-only"]
    assert json.loads(graph.docs["k-other"]["filters"]) == {"recordGroups": ["kb-kept"]}
    assert graph.docs["k-whole"]["filters"] == "" and graph.docs["k-bad"]["filters"] == "kb-gone{"


async def test_every_page_is_read() -> None:
    graph = Graph({f"k{i:04d}": {"filters": json.dumps({"recordGroups": ["kb-gone", "x"]})} for i in range(1201)})

    assert await drop_from_agent_knowledge(graph, "kb-gone") == {"edited": 1201, "removed": 0}  # type: ignore[arg-type]


async def test_an_agent_edit_saved_meanwhile_is_kept_and_the_id_still_goes() -> None:
    graph = Graph({
        "k-edit": {"filters": json.dumps({"recordGroups": ["kb-gone", "kb-a"]})},
        "k-only": {"filters": json.dumps({"recordGroups": ["kb-gone"]})},
    })
    graph.edits = {"k-edit": json.dumps({"recordGroups": ["kb-gone", "kb-a", "kb-new"]}),
                   "k-only": json.dumps({"recordGroups": ["kb-gone", "kb-new"]})}

    assert await drop_from_agent_knowledge(graph, "kb-gone") == {"edited": 2, "removed": 0}  # type: ignore[arg-type]

    assert json.loads(graph.docs["k-edit"]["filters"])["recordGroups"] == ["kb-a", "kb-new"]
    assert json.loads(graph.docs["k-only"]["filters"])["recordGroups"] == ["kb-new"], "the source the agent widened was deleted"
