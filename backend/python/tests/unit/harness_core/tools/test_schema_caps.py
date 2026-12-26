"""A capped array parameter: the cap is enforced, and never sent to the model as ``maxItems``.

Models read ``maxItems`` in a parameter's schema as an argument name and send ``maxItems`` with the call; the tool then
refuses it as unexpected (seen with the knowledge-graph tools' ``people`` parameter, every such call failed once).
"""

from __future__ import annotations

import json
from typing import Any, override

import pytest

from harness_core.tools.base import ParameterType, Tool, ToolOutput, ToolParameter
from harness_core.tools.errors import ToolValidationError


class CappedTool(Tool):
    @property
    @override
    def name(self) -> str:
        return "capped"

    @property
    @override
    def short_description(self) -> str:
        return "capped"

    @property
    @override
    def description(self) -> str:
        return "capped"

    @property
    @override
    def path(self) -> str:
        return "/tools/test/capped"

    @property
    @override
    def parameters(self) -> list[ToolParameter]:
        return [
            ToolParameter(name="query", type=ParameterType.STRING, description="what to look for"),
            ToolParameter(
                name="people", type=ParameterType.ARRAY, description="at most 3 people", required=False,
                items={"type": "string"}, max_items=3,
            ),
        ]

    @override
    async def execute(self, **kwargs: Any) -> ToolOutput:
        return ToolOutput(success=True, data=kwargs)


def test_the_schema_never_names_max_items() -> None:
    schema = CappedTool().to_schema().input_schema
    assert "maxItems" not in json.dumps(schema)
    assert schema["properties"]["people"]["description"] == "at most 3 people"


def test_the_cap_is_still_enforced() -> None:
    with pytest.raises(ToolValidationError, match="takes at most 3 items"):
        CappedTool().validate({"query": "x", "people": ["a", "b", "c", "d"]})
    CappedTool().validate({"query": "x", "people": ["a", "b", "c"]})


def test_a_max_items_argument_is_refused_as_unexpected() -> None:
    """What a model sent when it saw the keyword: the refusal this change removes the cause of."""
    with pytest.raises(ToolValidationError, match="unexpected argument"):
        CappedTool().validate({"query": "x", "maxItems": 3})
