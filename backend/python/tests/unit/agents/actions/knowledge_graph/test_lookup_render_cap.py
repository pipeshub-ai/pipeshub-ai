"""A record lookup never shows part of a match: what the byte cap cuts goes whole.

The ids a lookup returns as shown are the ones the answer's label names and the model may fetch. A match the cap
cut after its Record ID line (or, without a context block, after its name) would put an id or a name in front of the
model that neither names, so the cap drops the whole match instead.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.actions.knowledge_graph import views
from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph
from app.agents.actions.knowledge_graph.models import LookupMatch, LookupResult
from app.agents.actions.knowledge_graph.ops.scope import KnowledgeScope
from app.agents.actions.knowledge_graph.views import render_lookup_result_with_ids
from app.harness.citations import CitationJournal
from app.harness.labels import citation_sources


def _match(record_id: str, name: str, *, block: bool) -> LookupMatch:
    return LookupMatch(
        id=record_id, name=name, record_type="TICKET", connector_name="JIRA", web_url=None,
        indexing_status="COMPLETED", identifier_used=record_id,
        context_block=f"Record ID: {record_id}\nName: {name}\nCreated At: 2026-10-26" if block else None,
    )


def _render(*matches: LookupMatch) -> tuple[str, list[str]]:
    return render_lookup_result_with_ids(LookupResult(matches=list(matches), ambiguous=False, not_found_identifiers=[]))


def test_a_match_cut_after_its_record_id_line_is_left_out_whole() -> None:
    long_name = "x" * (views._MAX_RESPONSE_BYTES + 100)
    text, emitted = _render(_match("rec-a", "Login bug", block=True), _match("rec-b", long_name, block=True))
    assert emitted == ["rec-a"]
    assert "rec-a" in text
    assert "rec-b" not in text
    assert "xxxx" not in text
    assert text.endswith(views._TRUNCATION_LINE)


def test_a_match_cut_after_its_name_is_left_out_whole() -> None:
    """Without a context block the name comes before the id: a cut there would show a name no label names."""
    second = _match("rec-b", "Secret roadmap", block=False)
    cuts = 0
    for size in range(views._MAX_RESPONSE_BYTES - 400, views._MAX_RESPONSE_BYTES):
        text, emitted = _render(_match("rec-a", "y" * size, block=True), second)
        assert ("Secret roadmap" in text) == ("rec-b" in emitted), size
        assert ("rec-b" in text) == ("rec-b" in emitted), size
        cuts += "rec-b" not in emitted
    assert cuts


def test_every_id_in_the_text_is_one_it_returns_as_shown() -> None:
    """Whatever the cap cuts, an id in the text is an emitted one: the label and the fetch gate cover all of it."""
    for size in range(200, 1200, 37):
        names = [f"n{i}-" + "z" * size for i in range(60)]
        matches = [_match(f"rec-{i:02d}", name, block=i % 2 == 0) for i, name in enumerate(names)]
        text, emitted = _render(*matches)
        shown = {m.id for m in matches if m.id in text}
        assert shown == set(emitted), size
        assert len(text.encode("utf-8")) <= views._MAX_RESPONSE_BYTES + len(views._TRUNCATION_LINE.encode("utf-8")) + 1
        assert all(name not in text for m, name in zip(matches, names) if m.id not in emitted), size


def test_a_cut_inside_an_earlier_match_keeps_the_byte_cap() -> None:
    """The cap cuts inside the first match's long summary, after its name: the next match shows nothing, and the
    text stays within the cap rather than restoring the first match whole."""
    first = _match("rec-a", "Login bug", block=True)
    first.context_block = f"{first.context_block}\nSummary: " + "s" * 30_000
    text, emitted = _render(first, _match("rec-b", "Crash", block=True))
    assert emitted == ["rec-a"]
    assert "rec-b" not in text
    assert len(text.encode("utf-8")) <= views._MAX_RESPONSE_BYTES + len(views._TRUNCATION_LINE.encode("utf-8")) + 1
    assert text.endswith(views._TRUNCATION_LINE)

def test_an_uncut_lookup_is_unchanged() -> None:
    text, emitted = _render(_match("rec-a", "Login bug", block=True), _match("rec-b", "Crash", block=False))
    assert emitted == ["rec-a", "rec-b"]
    assert views._TRUNCATION_LINE not in text


@pytest.mark.asyncio
async def test_a_cut_lookup_whose_citations_failed_journals_every_record_its_text_shows() -> None:
    """End to end through the harness label: the listed records cannot be loaded for citations (nothing reaches
    ``tool_records``) and the cap cuts the second match inside its block. The citation journal's delta then names
    exactly the records whose ids the text shows, so the label built from it is never complete without one."""
    long_name = "x" * (views._MAX_RESPONSE_BYTES - 120)
    matches = [_match("rec-a", "Login bug", block=True), _match("rec-b", long_name, block=True)]
    provider = AsyncMock()
    provider.get_records_by_record_ids.side_effect = RuntimeError("graph down")
    state: dict[str, Any] = {"graph_provider": provider, "org_id": "o1", "user_id": "u1"}
    catalog = MagicMock()
    catalog.is_empty.return_value = False
    resolver = AsyncMock()
    resolver.resolve_many.return_value = LookupResult(matches=matches, ambiguous=False, not_found_identifiers=[])
    kg_module = "app.agents.actions.knowledge_graph.knowledge_graph"
    with (
        patch("app.utils.chat_helpers.get_record_id_shortener_if_enabled", return_value=None),
        patch(f"{kg_module}._get_user_key", new_callable=AsyncMock, return_value="k1"),
        patch(f"{kg_module}.ConnectorCatalog.build", new_callable=AsyncMock, return_value=catalog),
        patch(f"{kg_module}.resolve_scope", new_callable=AsyncMock, return_value=KnowledgeScope(app_ids=("app-1",), kb_ids=())),
        patch(f"{kg_module}.RecordResolver", return_value=resolver),
        patch(
            "app.agents.actions.knowledge_graph.listing_citations.resolve_frontend_url",
            new_callable=AsyncMock, return_value="https://pipeshub.example",
        ),
    ):
        kg = KnowledgeGraph.__new__(KnowledgeGraph)
        kg.state = state
        ok, text = await kg.lookup_record(["PA-1", "PA-2"])
    assert ok is True
    provider.get_records_by_record_ids.assert_awaited()
    assert not state.get("tool_records")
    assert "rec-a" in text
    delta = CitationJournal(SimpleNamespace(tool_state=state)).delta("call-1")
    assert delta is not None
    label = citation_sources(delta)
    assert label.complete
    named = {source.record_id for source in label.sources}
    shown = {m.id for m in matches if m.id in text}
    assert shown <= named
    assert named == {"rec-a"}
