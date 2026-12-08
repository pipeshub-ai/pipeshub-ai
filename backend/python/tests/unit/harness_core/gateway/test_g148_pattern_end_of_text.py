"""G-148: a closing ``$`` in a tool's argument schema is the end of the text, as pydantic and zod read it.

Python's own ``$`` also matches before a trailing newline, so ``"/cache\\n"`` passed ``^/[^ ]+$`` at the Tool Gateway
and was then refused by the pydantic and zod models that parse the same document.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from harness_core.gateway.arguments import ArgumentCheck, pattern_program

_RUN_SPEC = (
    Path(__file__).resolve().parents[6]
    / "contracts/harness/ext/pipeshub/run-spec.schema.json"
)


def _cache_path_pattern() -> str:
    schema = json.loads(_RUN_SPEC.read_text(encoding="utf-8"))
    pattern = schema["$defs"]["Environment"]["properties"]["cachePaths"]["items"][
        "pattern"
    ]
    assert isinstance(pattern, str) and pattern.endswith("$")
    return pattern


def _schema(pattern: str, **extra: Any) -> dict[str, Any]:
    return {
        **extra,
        "type": "object",
        "properties": {"path": {"type": "string", "pattern": pattern}},
        "required": ["path"],
    }


def _problems(schema: dict[str, Any], path: str) -> list[str]:
    return [e.problem for e in ArgumentCheck().check("tool", schema, {"path": path})]


@pytest.mark.parametrize("path", ["/cache\n", "/cache\n\n", "/ca\nche"])
def test_a_value_ending_in_a_newline_does_not_match_a_dollar_anchored_pattern(
    path: str,
) -> None:
    (problem,) = _problems(_schema(_cache_path_pattern()), path)
    assert "does not match the pattern" in problem


def test_a_clean_value_still_matches() -> None:
    assert _problems(_schema(_cache_path_pattern()), "/cache") == []


@pytest.mark.parametrize(
    "draft",
    [
        "http://json-schema.org/draft-07/schema#",
        "https://json-schema.org/draft/2019-09/schema",
    ],
)
def test_an_older_draft_reads_the_pattern_the_same_way(draft: str) -> None:
    assert _problems(_schema("^[A-Z]+$", **{"$schema": draft}), "AB\n") != []
    assert _problems(_schema("^[A-Z]+$", **{"$schema": draft}), "AB") == []


def test_a_dollar_sign_the_pattern_escapes_stays_a_dollar_sign() -> None:
    assert pattern_program("^a\\$").search("a$") is not None
    assert pattern_program("^a\\\\$").search("a\\") is not None
    assert pattern_program("^a\\\\$").search("a\\\n") is None


def test_a_pattern_without_a_closing_dollar_is_read_as_written() -> None:
    assert pattern_program("^abc").search("abc\n") is not None
    assert pattern_program("abc").search("xxabcxx") is not None
