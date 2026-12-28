"""The worker splits a question sent with its Slack thread as Node does: both read ``thread-text.json``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from harness_core.context.quoted_selection import split_quoted_selection
from harness_core.context.thread_text import typed_question

VECTORS = json.loads(
    (Path(__file__).resolve().parents[6] / "contracts/harness/vectors/thread-text.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("case", VECTORS["cases"], ids=lambda c: c["name"])
def test_a_question_is_split_as_node_splits_it(case: dict[str, str]) -> None:
    text, typed = case["text"], case["typed"]
    assert typed_question(text) == typed
    split = split_quoted_selection(text)
    assert (split.excerpt is not None, split.question) == (typed != text, typed)
