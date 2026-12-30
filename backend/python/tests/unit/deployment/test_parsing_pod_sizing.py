"""The chart's parsing pod is sized from the documented minimum (docs/parse-memory-estimate.md, "Parse pod")."""
from __future__ import annotations

import pathlib
import re

from app.services.resource_governor.pod_footprint import documented_minimum_limit_bytes

VALUES = pathlib.Path(__file__).resolve().parents[5] / "deployment" / "helm" / "pipeshub-ai" / "values.yaml"
_UNITS = {"Gi": 2**30, "Mi": 2**20}


def _parsing_memory(kind: str) -> int:
    text = VALUES.read_text()
    block = text[text.index("\nparsing:\n"):]
    block = block[: block.index("terminationGracePeriodSeconds")]
    resources = block[block.index("resources:"):]
    section = resources[resources.index(f"{kind}:"):]
    match = re.search(r"memory:\s*(\d+)(Gi|Mi)", section)
    assert match, section
    return int(match.group(1)) * _UNITS[match.group(2)]


def test_the_chart_limit_is_at_least_the_documented_minimum() -> None:
    assert _parsing_memory("limits") >= documented_minimum_limit_bytes()


def test_the_chart_request_covers_the_settled_working_set_and_the_formula_is_written_down() -> None:
    from app.services.resource_governor.pod_footprint import SETTLED_MAX_BYTES

    assert SETTLED_MAX_BYTES <= _parsing_memory("requests") <= _parsing_memory("limits")
    assert "parse-memory-estimate.md" in VALUES.read_text()
