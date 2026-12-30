"""The ``full`` knowledge-graph mode, for tests of the tools that serve people,
companies and named entities."""

from __future__ import annotations

from app.agent_loop_lib.tools.base import ToolOutput
from app.agents.agent_loop.knowledge_graph_policy import (
    KnowledgeGraphMode,
    KnowledgeGraphPolicy,
)


def full_mode(*, named_entities: bool = True) -> KnowledgeGraphPolicy:
    return KnowledgeGraphPolicy(mode=KnowledgeGraphMode.FULL, named_entities=named_entities)


def answered(out: object) -> tuple[bool, str]:
    """A tool's answer as ``(ok, text)``: a refusal that carries a code is a ``ToolOutput``."""
    return (out.success, out.error or out.data) if isinstance(out, ToolOutput) else out
