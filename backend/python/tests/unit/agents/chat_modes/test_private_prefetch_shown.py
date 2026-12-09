"""A Private-mode prefetch records as read only the passages the model was shown.

The evidence share can keep record A and leave out record B. The answer's readers are judged on the records it rests on
(`sources_read_of_state`), so B must not be recorded: a reader who can open A but not B would otherwise lose an answer
the model wrote from A alone.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents.agent_loop import private_turn
from app.agents.chat_modes.prefetch import PrefetchResult
from app.agents.chat_modes.setup import _apply_private_prefetch
from app.utils.chat_helpers import CitationRefMapper


def _unit(vrid: str, text: str) -> dict[str, Any]:
    return {
        "virtual_record_id": vrid,
        "block_index": 0,
        "block_web_url": f"https://app.example/record/{vrid}/preview#blockIndex=0",
        "content": text,
        "metadata": {"recordName": f"Record {vrid}"},
    }


def _record(vrid: str) -> dict[str, Any]:
    return {"id": f"id-{vrid}", "virtual_record_id": vrid, "record_name": f"Record {vrid}"}


def _goal() -> Any:  # noqa: ANN401 - a goal stand-in
    return SimpleNamespace(attachment_text="", request_text=lambda: "what is the policy?")


@pytest.fixture
def shared_a_only(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    a, b = _unit("a", "Policy A says to rotate keys every month."), _unit("b", "word " * 600)
    records = {"a": _record("a"), "b": _record("b")}
    result = PrefetchResult(
        formatted_context="", final_results=[a, b], virtual_record_id_to_result=records,
        tool_records=list(records.values()), citation_ref_mapper=CitationRefMapper(), is_empty=False,
        ranked_results=[a, b],
    )
    # Room for the first passage only.
    monkeypatch.setattr(private_turn, "evidence_share", lambda *_: 60)
    context = SimpleNamespace(tool_state={})
    _apply_private_prefetch(context, _goal(), result, log=logging.getLogger(__name__))  # type: ignore[arg-type]
    return context.tool_state


def test_only_the_shown_record_is_recorded_as_read(shared_a_only: dict[str, Any]) -> None:
    assert [p.ref for p in shared_a_only[private_turn.SHOWN_STATE_KEY]] == ["ref1"]
    assert [r["virtual_record_id"] for r in shared_a_only["final_results"]] == ["a"]
    assert set(shared_a_only["virtual_record_id_to_result"]) == {"a"}
    assert [r["virtual_record_id"] for r in shared_a_only["tool_records"]] == ["a"]


def test_the_records_remembered_as_shown_are_the_shown_ones(shared_a_only: dict[str, Any]) -> None:
    remembered = {key: value for key, value in shared_a_only.items() if "id-b" in repr(value)}
    assert remembered == {}
    assert any("id-a" in repr(value) for value in shared_a_only.values())


def test_retrieved_images_reach_the_first_call_as_on_the_ordinary_path(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.agents.chat_modes.setup import RETRIEVED_IMAGES_NOTE

    a = _unit("a", "Policy A says to rotate keys every month.")
    image = {"image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}}
    result = PrefetchResult(
        formatted_context="", final_results=[a], virtual_record_id_to_result={"a": _record("a")},
        tool_records=[_record("a")], citation_ref_mapper=CitationRefMapper(), is_empty=False,
        ranked_results=[a], collected_images=[image],
    )
    monkeypatch.setattr(private_turn, "evidence_share", lambda *_: 600)
    context = SimpleNamespace(tool_state={}, attachment_image_blocks=[])
    goal = SimpleNamespace(attachment_text="", constraints=[], request_text=lambda: "what does the chart show?")
    _apply_private_prefetch(context, goal, result, log=logging.getLogger(__name__))  # type: ignore[arg-type]
    assert context.attachment_image_blocks == [image]
    assert RETRIEVED_IMAGES_NOTE in goal.constraints
