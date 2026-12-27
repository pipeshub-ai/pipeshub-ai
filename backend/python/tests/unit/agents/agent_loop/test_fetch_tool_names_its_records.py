"""The step that reads whole records names them before the read ends, from what the conversation was already shown."""

from __future__ import annotations

from typing import Any

import pytest

from app.agents.agent_loop.context import AgentContext
from app.agents.agent_loop.hooks.citations import (
    CitationCollector,
    _FetchFullRecordTool,  # pyright: ignore[reportPrivateUsage]
)
from app.modules.agents.qna.chat_state import remember_record_ids
from app.utils.chat_helpers import RecordIdShortener


def _summary(record_ids: Any, names: dict[str, str], **state: Any) -> str | None:  # noqa: ANN401
    context = AgentContext(org_id="org-1", user_id="user-1", user_email="u@example.com")
    context.tool_state.update(state)
    remember_record_ids(context.tool_state, names, names=names)
    return _FetchFullRecordTool(CitationCollector(context), context).summarize_args({"record_ids": record_ids})


def test_the_records_are_named() -> None:
    assert _summary(["a", "b"], {"a": "Report.pdf", "b": "Plan"}) == "Fetching 2 documents\n- Report.pdf\n- Plan"


def test_the_short_ids_the_model_was_given_are_resolved() -> None:
    shortener = RecordIdShortener()
    short = shortener.get_or_create_short_id("a")
    assert _summary([short], {"a": "Report.pdf"}, record_id_shortener=shortener) == "Fetching 1 document\n- Report.pdf"


def test_a_record_not_shown_before_is_counted_and_never_shown_as_an_id() -> None:
    assert _summary(["a", "x"], {"a": "Report.pdf"}) == "Fetching 2 documents\n- Report.pdf\n- and 1 more"


def test_a_name_stays_on_one_line() -> None:
    assert _summary("a", {"a": "Q3\n- report"}) == "Fetching 1 document\n- Q3 - report"


@pytest.mark.parametrize("record_ids", [["x"], [], None, 7, [["a"]], [{"id": "a"}]])
def test_with_no_name_known_the_summarizer_counts_them(record_ids: object) -> None:
    assert _summary(record_ids, {"a": "Report.pdf"}) is None
