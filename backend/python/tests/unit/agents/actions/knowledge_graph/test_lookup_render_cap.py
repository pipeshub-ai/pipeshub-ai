"""A record lookup never shows part of a match: what the byte cap cuts goes whole.

The ids a lookup returns as shown are the ones the answer's label names and the model may fetch. A match the cap
cut after its Record ID line (or, without a context block, after its name) would put an id or a name in front of the
model that neither names, so the cap drops the whole match instead.
"""

from __future__ import annotations

from app.agents.actions.knowledge_graph import views
from app.agents.actions.knowledge_graph.models import LookupMatch, LookupResult
from app.agents.actions.knowledge_graph.views import render_lookup_result_with_ids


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
        assert all(name not in text for m, name in zip(matches, names) if m.id not in emitted), size


def test_an_uncut_lookup_is_unchanged() -> None:
    text, emitted = _render(_match("rec-a", "Login bug", block=True), _match("rec-b", "Crash", block=False))
    assert emitted == ["rec-a", "rec-b"]
    assert views._TRUNCATION_LINE not in text
