"""The worker splits a quoting question as Node does: both read ``quoted-selection.json``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from harness_core.context.quoted_selection import FOOTER, HEADER, split_quoted_selection

VECTORS = json.loads(
    (Path(__file__).resolve().parents[6] / "contracts/harness/vectors/quoted-selection.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("case", VECTORS["cases"], ids=lambda c: c["name"])
def test_a_question_is_split_as_node_splits_it(case: dict[str, object]) -> None:
    text = str(case["text"])
    split = split_quoted_selection(text)
    assert (split.excerpt is not None, split.question) == (case["quoted"], case["question"])
    if split.excerpt is None:
        assert split.question == text
    elif split.question:
        assert text == HEADER + split.excerpt + FOOTER + split.question
    else:
        assert text == HEADER + split.excerpt
