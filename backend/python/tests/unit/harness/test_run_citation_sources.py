"""The verify gate's citation check reads only text the run retrieved, never a page it knows only by its link."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.harness.run_gates import RunCitationSources
from harness_core.gates.verify import check_citations

PAGE = "https://a.example/one"


def _collector(web_records: list[dict[str, str]]) -> type:
    class _Collector:
        final_results: list = []
        tool_records: list = []
        virtual_records: dict = {}
        citation_ref_mapper = SimpleNamespace(ref_to_url={"ref1": PAGE})

        def __init__(self, _context: object) -> None:
            self.web_records = web_records

    return _Collector


async def test_a_page_known_only_by_its_link_has_no_source_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.agents.agent_loop.hooks.citations.CitationCollector", _collector([]))
    assert await RunCitationSources(None).source_text("ref1") is None


async def test_a_page_the_run_read_has_its_text(monkeypatch: pytest.MonkeyPatch) -> None:
    collector = _collector([{"url": PAGE, "content": "Deaths were 610,000."}])
    monkeypatch.setattr("app.agents.agent_loop.hooks.citations.CitationCollector", collector)
    assert await RunCitationSources(None).source_text("ref1") == "Deaths were 610,000."


SOURCE = "Net revenue rose 12% in the third quarter."


class _Read(RunCitationSources):
    async def source_text(self, target: str) -> str | None:
        return SOURCE if target == "ref1" else None


@pytest.mark.parametrize("cite", ["ref1", "[ref1]", "[fonte](REF1)", "[s](ref 1)", "[notes](ref1.invalid)", "[notes](ref1.xyz)"])
async def test_the_gate_checks_exactly_what_the_answer_will_show_as_a_citation(cite: str) -> None:
    answer = f'The report says "net revenue rose 40% in the third quarter" {cite}.'
    shown_as_citation = "(ref1)" in RunCitationSources(None).presented(answer)
    result = await check_citations(answer, _Read(None))
    assert result.passed is not shown_as_citation


async def test_a_bare_ref_beside_a_made_up_quote_fails_the_gate() -> None:
    result = await check_citations('The report says "net revenue rose 40% in the third quarter" ref1.', _Read(None))
    assert result.passed is False
