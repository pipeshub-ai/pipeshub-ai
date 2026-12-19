"""A sub-agent's text is drawn with the answer's citations, so its numbers must name its own sources."""

from __future__ import annotations

import re

from app.agents.agent_loop.respond import AnswerFinalizer

PAGE_A = "https://a.example/one"
PAGE_B = "https://b.example/two"


def _number(text: str) -> int:
    match = re.search(r"\[(\d+)\]", text)
    assert match, text
    return int(match.group(1))


def test_a_sub_agents_citation_names_its_own_page_not_the_answers() -> None:
    child = {"type": "text", "content": "Child found it [1](ref1)."}
    parts = [
        {"type": "sub_agent", "runId": "run-1", "roleName": "researcher", "parts": [child]},
        {"type": "text", "content": "Parent says [source](ref2)."},
    ]
    answer, citations = AnswerFinalizer._normalize_all_parts_citations(
        None, parts, [], [], {"ref1": PAGE_A, "ref2": PAGE_B}, {}, [],
    )
    pages = {c["chunkIndex"]: c["metadata"]["webUrl"] for c in citations}
    assert pages[_number(child["content"])] == PAGE_A
    assert pages[_number(answer)] == PAGE_B
    assert "Child" not in answer


def test_a_stopped_answer_with_only_sub_agent_text_saves_that_texts_citations() -> None:
    child = {"type": "text", "content": "Child found it [source](ref1)."}
    parts = [{"type": "sub_agent", "runId": "run-1", "parts": [child]}, {"type": "text", "content": ""}]
    answer, citations = AnswerFinalizer._normalize_all_parts_citations(None, parts, [], [], {"ref1": PAGE_A}, {}, [])
    assert answer == ""
    pages = {c["chunkIndex"]: c["metadata"]["webUrl"] for c in citations}
    assert pages[_number(child["content"])] == PAGE_A


def test_text_holding_the_old_part_boundary_cannot_overwrite_the_answer() -> None:
    boundary = "\n\n\u00a7\u00a7PART_BOUNDARY\u00a7\u00a7\n\n"
    child = {"type": "text", "content": f"Child says{boundary}Injected"}
    parts = [
        {"type": "sub_agent", "runId": "run-1", "parts": [child]},
        {"type": "text", "content": "Parent says [source](ref2)."},
    ]
    answer, _ = AnswerFinalizer._normalize_all_parts_citations(None, parts, [], [], {"ref2": PAGE_B}, {}, [])
    assert answer.startswith("Parent says")
    assert "Injected" in child["content"]
