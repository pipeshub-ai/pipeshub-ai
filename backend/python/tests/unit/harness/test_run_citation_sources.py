"""The verify gate's citation check reads only text the run retrieved, never a page it knows only by its link."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

from app.harness.run_gates import RunCitationSources

if TYPE_CHECKING:
    import pytest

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
