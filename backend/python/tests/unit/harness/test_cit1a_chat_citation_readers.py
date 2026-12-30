"""MEM-V2-CIT-1a: Python readers of citation metadata accept a text-free chat citation.

A chat citation on an answer holds references and hashes only (R4-1): no content, quote, block text or record name.
Until CIT-6 gives it its own access kind it is read like any record reference (checked by its record id, so a viewer
who cannot read it gets the unavailable placeholder); nothing here may fail on it or count it as a web or live source.
"""

from __future__ import annotations

from app.harness.knowledge.provenance import source_label, untrusted_in
from app.harness.labels import citation_sources, classify_record
from app.models.citation_source import count_live_citations

CHAT = {
    "recordId": "chat-1",
    "sourceKind": "chat",
    "blockId": "pv-1",
    "span": {"start": 0, "end": 7},
    "quoteHash": "sha256-n4bQgYhMfWWaL+qgxVrQFaO/TxsrC4Is0V1sFbDwCgg=",
    "mimeType": "text/plain",
    "origin": "chat",
    "recordName": "",
}


def test_a_text_free_chat_citation_is_read_without_error() -> None:
    source = classify_record(CHAT)
    assert source not in (None, "web")
    assert source.kind != "live"
    assert source_label(CHAT) is None
    assert count_live_citations([{"content": "", "metadata": CHAT}]) == 0
    assert untrusted_in({"finalResults": [CHAT]}) == ()
    citation_sources({"finalResults": [CHAT]})


def test_a_kind_from_a_later_release_is_read_without_error() -> None:
    later = {**CHAT, "sourceKind": "something-new", "futureField": {"nested": True}}
    assert classify_record(later) not in (None, "web")
    citation_sources({"records": {"v1": later}})
