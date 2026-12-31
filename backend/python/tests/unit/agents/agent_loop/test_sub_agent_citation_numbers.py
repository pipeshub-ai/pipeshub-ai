"""A sub-agent's text is drawn with the answer's citations, so its numbers must name its own sources."""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

from app.agents.agent_loop import respond
from app.agents.agent_loop.protocol.transcript_collector import TranscriptCollector
from app.agents.agent_loop.respond import AnswerFinalizer
from app.models.entities import forget_app_types, remember_app_types
from app.utils.citations import normalize_citations_and_chunks
from tests.unit.agents.adapter.conftest import make_context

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


class _Sink:
    async def write(self, event: object) -> bool:
        return True


async def _cut_off(shown: str) -> dict:
    context = make_context(protocol="agui", transcript_collector=TranscriptCollector())
    context.transcript_collector.parts = [
        {"type": "sub_agent", "runId": "run-1", "roleName": "researcher",
         "parts": [{"type": "text", "content": "Child found it [1](ref1)."}]},
        {"type": "text", "content": shown},
    ]
    finalizer = object.__new__(AnswerFinalizer)
    finalizer._context = context
    finalizer._collector = SimpleNamespace(
        citation_ref_mapper=SimpleNamespace(ref_to_url={"ref1": PAGE_A, "ref2": PAGE_B}),
        final_results=[], tool_records=[], virtual_records={}, web_records=[],
    )
    return await finalizer._emit_error_response(
        "LLM call failed: timed out", event_sink=_Sink(), error_code="model_timeout", cut_off_text=shown,
    )


async def test_a_cut_off_answer_numbers_its_sub_agents_citations_with_its_own() -> None:
    response = await _cut_off("Parent says [source](ref2)")
    assert response["errorCode"].startswith("answer_cut_off")
    pages = {c["chunkIndex"]: c["metadata"]["webUrl"] for c in response["citations"]}
    saved_child = response["parts"][0]["parts"][0]["content"]
    assert pages[_number(saved_child)] == PAGE_A
    assert pages[_number(response["answer"])] == PAGE_B


PAGE_C = "https://c.example/three"
_CHIP = re.compile(r"\[(\d+)\]\((https?://[^)\s]+)\)")


def _chip_pages(text: str, citations: list[dict]) -> list[str]:
    pages = {c["chunkIndex"]: c["metadata"]["webUrl"] for c in citations}
    return [pages[int(num)] for num, url in _CHIP.findall(text) if pages[int(num)] == url]


def test_a_link_split_across_parts_is_one_citation_and_every_chip_names_its_own_page() -> None:
    child = {"type": "text", "content": "Child [1](ref1). [source"}
    parts = [
        {"type": "sub_agent", "runId": "run-1", "parts": [child]},
        {"type": "text", "content": "](ref2) Parent [1](ref3)"},
    ]
    answer, citations = AnswerFinalizer._normalize_all_parts_citations(
        None, parts, [], [], {"ref1": PAGE_A, "ref2": PAGE_B, "ref3": PAGE_C}, {}, [],
    )
    assert "](" not in _CHIP.sub("", answer) and "Parent" in answer
    assert "[source" not in child["content"]
    assert _chip_pages(child["content"], citations) == [PAGE_A]
    assert _chip_pages(answer, citations) == [PAGE_B, PAGE_C]


@pytest.mark.parametrize(("earlier", "later"), [("Intro [source\n", "](ref2) Done."), ("Intro [source", "\n](ref2) Done.")])
def test_a_link_split_by_a_line_break_is_rejoined(earlier: str, later: str) -> None:
    parts = [{"type": "text", "content": earlier}, {"type": "text", "content": later}]
    AnswerFinalizer._normalize_all_parts_citations(None, parts, [], [], {"ref2": PAGE_B}, {}, [])
    for part in parts:
        assert "](" not in _CHIP.sub("", part["content"]), part["content"]
    assert parts[0]["content"] == "Intro"
    assert "Done." in parts[1]["content"] and "https://b.example/two" in parts[1]["content"]


def test_a_sub_agents_number_names_its_page_when_a_link_crosses_into_the_answer() -> None:
    child = {"type": "text", "content": "Child found it [1](ref1). Also [note"}
    parts = [
        {"type": "sub_agent", "runId": "run-1", "parts": [child]},
        {"type": "text", "content": "](ref3) Parent [1](ref2)"},
    ]
    answer, citations = AnswerFinalizer._normalize_all_parts_citations(
        None, parts, [], [], {"ref1": PAGE_A, "ref2": PAGE_B, "ref3": PAGE_C}, {}, [],
    )
    assert _chip_pages(child["content"], citations) == [PAGE_A]
    assert _chip_pages(answer, citations) == [PAGE_C, PAGE_B]


def test_parts_numbered_one_by_one_share_one_numbering() -> None:
    refs = {"ref1": PAGE_A, "ref2": PAGE_B}
    child = {"type": "text", "content": "Child [1](ref1)."}
    root = {"type": "text", "content": "Parent [1](ref2), as the child said [2](ref1)."}

    def normalize(text: str) -> tuple[str, list[dict]]:
        return normalize_citations_and_chunks(text, [], [], ref_to_url=refs, virtual_record_id_to_result={}, web_records=[])

    answer, citations = respond._number_each_part([(child, True), (root, False)], normalize)
    assert answer == root["content"]
    assert _chip_pages(child["content"], citations) == [PAGE_A]
    assert _chip_pages(answer, citations) == [PAGE_B, PAGE_A]
    assert len(citations) == 2  # page A keeps the number the child gave it

    only_child = {"type": "text", "content": "Child [1](ref1)."}
    answer, citations = respond._number_each_part([(only_child, True)], normalize)
    assert answer == "" and _chip_pages(only_child["content"], citations) == [PAGE_A]


def test_a_record_linked_at_its_source_stays_cited_when_parts_are_numbered_one_by_one(request: pytest.FixtureRequest) -> None:
    request.addfinalizer(forget_app_types)
    remember_app_types({"conf-1": "Confluence"})
    held = "https://wiki.example/plan"
    record = {"id": "rec-1", "virtual_record_id": "v1", "record_name": "Plan", "connector_name": "CONFLUENCE", "connector_id": "conf-1", "weburl": held}
    refs = {"ref1": PAGE_A, "ref2": PAGE_B}

    def normalize(text: str) -> tuple[str, list[dict]]:
        return normalize_citations_and_chunks(text, [], [], ref_to_url=refs, virtual_record_id_to_result={"v1": record}, web_records=[])

    child = {"type": "text", "content": f"Child [1](ref1), see [Plan]({held})."}
    root = {"type": "text", "content": f"Parent [1](ref2), see [the plan]({held})."}
    answer, citations = respond._number_each_part([(child, True), (root, False)], normalize)
    assert _chip_pages(answer, citations) == [PAGE_B] and f"[the plan]({held})" in answer
    assert [c["metadata"]["webUrl"] for c in citations].count(held) == 1
    assert [c["chunkIndex"] for c in citations] == [1, 2, 3]


@pytest.mark.parametrize("linked_first", [True, False])
@pytest.mark.parametrize("cited_by", ["/record/rec-1", "/record/rec-1/preview#blockIndex=0"])
def test_a_record_linked_in_one_part_and_cited_in_another_is_one_source(
    request: pytest.FixtureRequest, *, linked_first: bool, cited_by: str,
) -> None:
    request.addfinalizer(forget_app_types)
    remember_app_types({"conf-1": "Confluence"})
    held = "https://wiki.example/plan"
    record = {
        "id": "rec-1", "virtual_record_id": "v1", "record_name": "Plan", "connector_name": "CONFLUENCE", "connector_id": "conf-1",
        "weburl": held, "mime_type": "text/html",
        "block_containers": {"blocks": [{"id": "b", "index": 0, "type": "text", "data": "The plan ships in May."}], "block_groups": []},
    }

    def normalize(text: str) -> tuple[str, list[dict]]:
        return normalize_citations_and_chunks(
            text, [], [], ref_to_url={"ref1": cited_by, "ref2": PAGE_B}, virtual_record_id_to_result={"v1": record}, web_records=[],
        )

    texts = [f"See [Plan]({held}).", "As the plan says [1](ref1), and more [2](ref2)."]
    parts = [({"type": "text", "content": text}, False) for text in (texts if linked_first else texts[::-1])]
    answer, citations = respond._number_each_part(parts, normalize)
    pages = [c["metadata"]["webUrl"].split("#")[0] for c in citations]
    assert pages == [held, PAGE_B]
    assert ("#:~:text=" in citations[0]["metadata"]["webUrl"]) == ("blockIndex" in cited_by)
    assert [c["chunkIndex"] for c in citations] == [1, 2]
    assert f"[1]({cited_by})" in answer and f"[2]({PAGE_B})" in answer and f"[Plan]({held})" in answer


@pytest.mark.parametrize("shown", ["???", ""])
async def test_an_error_answer_saves_no_citation_and_no_link_to_one(shown: str) -> None:
    # Something unreadable shown, or nothing at all: the answer is the timeout sentence, and the sub-agent's text
    # keeps its words without a link no citation backs.
    response = await _cut_off(shown)
    assert response["errorCode"] == "model_timeout"
    assert response["citations"] == []
    assert response["parts"][0]["parts"][0]["content"] == "Child found it."
