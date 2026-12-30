"""Unit tests for app.utils.citations (new markdown-link citation format)."""

import random
import re
import time
from unittest.mock import MagicMock, patch

import pytest

from app.models.blocks import BlockType, GroupType
import app.utils.citations as citations_mod
from tests.support.cpu_budget import thread_cpu

from app.utils.citations import (
    _MD_LINK_PATTERN,
    ChatDocCitation,
    _clean_duplicate_citation_links,
    _extract_block_index_from_url,
    _extract_record_id_from_url,
    _find_web_record_by_url,
    _badge_url,
    _renumber_citation_links,
    build_tiny_web_ref_url,
    detect_hallucinated_citation_urls,
    display_url_for_llm,
    extract_tiny_ref,
    fix_json_string,
    normalize_citations_and_chunks,
    normalize_citations_and_chunks_for_agent,
)

# ---------------------------------------------------------------------------
# URL constants used across tests
# ---------------------------------------------------------------------------
BASE = "http://app.example.com"
REC1 = "rec-aaa-111"
REC2 = "rec-bbb-222"

# Decodes to a real PNG; is_base64_image() rejects placeholder payloads like abc123.
_VALID_MINIMAL_PNG_DATA_URI = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _url(record_id: str, block_index: int, base: str = BASE) -> str:
    """Build a canonical block preview URL."""
    return f"{base}/record/{record_id}/preview#blockIndex={block_index}"


def _grp_url(record_id: str, group_index: int, base: str = BASE) -> str:
    """Build a block-group preview URL (blockGroupIndex)."""
    return f"{base}/record/{record_id}/preview#blockGroupIndex={group_index}"


# ---------------------------------------------------------------------------
# Helpers for building mock documents
# ---------------------------------------------------------------------------
def _make_doc(virtual_record_id, block_index, content, block_type="text", metadata=None, block_web_url=None):
    """Build a minimal document dict matching what the citation code expects."""
    if block_web_url is None:
        block_web_url = _url(virtual_record_id, block_index)
    return {
        "virtual_record_id": virtual_record_id,
        "block_index": block_index,
        "block_type": block_type,
        "content": content,
        "block_web_url": block_web_url,
        "metadata": metadata or {
            "origin": "GOOGLE_WORKSPACE",
            "recordName": "Test Doc",
            "recordId": virtual_record_id,
            "mimeType": "application/pdf",
            "orgId": "org-1",
        },
    }


# ---------------------------------------------------------------------------
# fix_json_string
# ---------------------------------------------------------------------------
class TestFixJsonString:
    """Tests for fix_json_string()."""

    def test_newline_inside_string_is_escaped(self):
        raw = '{"key": "line1\nline2"}'
        result = fix_json_string(raw)
        assert result == '{"key": "line1\\nline2"}'

    def test_tab_inside_string_is_escaped(self):
        raw = '{"key": "col1\tcol2"}'
        result = fix_json_string(raw)
        assert result == '{"key": "col1\\tcol2"}'

    def test_carriage_return_inside_string_is_escaped(self):
        raw = '{"key": "line1\rline2"}'
        result = fix_json_string(raw)
        assert result == '{"key": "line1\\rline2"}'

    def test_control_chars_outside_string_are_kept(self):
        raw = '{\n  "key": "value"\n}'
        result = fix_json_string(raw)
        assert result == '{\n  "key": "value"\n}'

    def test_escaped_quote_inside_string(self):
        raw = '{"key": "say \\"hello\\""}'
        result = fix_json_string(raw)
        assert result == '{"key": "say \\"hello\\""}'

    def test_backslash_followed_by_normal_char(self):
        raw = '{"key": "already\\nescaped"}'
        result = fix_json_string(raw)
        assert result == '{"key": "already\\nescaped"}'

    def test_empty_string(self):
        assert fix_json_string("") == ""

    def test_no_strings_at_all(self):
        raw = "{123: 456}"
        assert fix_json_string(raw) == "{123: 456}"

    def test_control_char_below_space_inside_string(self):
        raw = '{"k": "val\x01ue"}'
        result = fix_json_string(raw)
        assert "\\u0001" in result

    def test_extended_ascii_range_inside_string(self):
        raw = '{"k": "val\x7fue"}'
        result = fix_json_string(raw)
        assert "\\u007f" in result

    def test_extended_ascii_at_boundary_159(self):
        raw = '{"k": "val\x9fue"}'
        result = fix_json_string(raw)
        assert "\\u009f" in result

    def test_char_above_159_inside_string_not_escaped(self):
        raw = '{"k": "val\xa0ue"}'
        result = fix_json_string(raw)
        assert "\\u00a0" not in result
        assert "\xa0" in result

    def test_multiple_strings(self):
        raw = '{"a": "line\none", "b": "col\tcol"}'
        result = fix_json_string(raw)
        assert '\\n' in result
        assert '\\t' in result

    def test_mixed_control_chars_inside_string(self):
        raw = '{"k": "a\n\r\tb"}'
        result = fix_json_string(raw)
        assert result == '{"k": "a\\n\\r\\tb"}'


# ---------------------------------------------------------------------------
# _extract_block_index_from_url
# ---------------------------------------------------------------------------
class TestExtractBlockIndexFromUrl:

    def test_simple_block_index(self):
        url = _url(REC1, 5)
        assert _extract_block_index_from_url(url) == 5

    def test_zero_block_index(self):
        url = _url(REC1, 0)
        assert _extract_block_index_from_url(url) == 0

    def test_large_block_index(self):
        url = _url(REC1, 9999)
        assert _extract_block_index_from_url(url) == 9999

    def test_url_without_block_index_returns_none(self):
        url = f"{BASE}/record/{REC1}/preview"
        assert _extract_block_index_from_url(url) is None

    def test_url_with_block_group_index_returns_none(self):
        # blockGroupIndex does NOT match blockIndex pattern
        url = _grp_url(REC1, 3)
        assert _extract_block_index_from_url(url) is None

    def test_empty_string_returns_none(self):
        assert _extract_block_index_from_url("") is None

    def test_arbitrary_string_returns_none(self):
        assert _extract_block_index_from_url("not a url") is None

    def test_block_index_fragment_only(self):
        assert _extract_block_index_from_url("#blockIndex=7") == 7


# ---------------------------------------------------------------------------
# _extract_record_id_from_url
# ---------------------------------------------------------------------------
class TestExtractRecordIdFromUrl:

    def test_extracts_simple_id(self):
        url = _url("abc-123", 0)
        assert _extract_record_id_from_url(url) == "abc-123"

    def test_extracts_uuid_style_id(self):
        uid = "550e8400-e29b-41d4-a716-446655440000"
        url = _url(uid, 1)
        assert _extract_record_id_from_url(url) == uid

    def test_url_without_record_returns_none(self):
        url = f"{BASE}/something/else"
        assert _extract_record_id_from_url(url) is None

    def test_empty_string_returns_none(self):
        assert _extract_record_id_from_url("") is None

    def test_plain_string_returns_none(self):
        assert _extract_record_id_from_url("no record here") is None

    def test_id_with_special_chars(self):
        url = f"{BASE}/record/rec_1.2/preview#blockIndex=0"
        assert _extract_record_id_from_url(url) == "rec_1.2"

    def test_extracts_record_landing_url_without_preview(self):
        url = f"{BASE}/record/{REC1}"
        assert _extract_record_id_from_url(url) == REC1


# ---------------------------------------------------------------------------
# _renumber_citation_links
# ---------------------------------------------------------------------------
class TestRenumberCitationLinks:

    def _make_matches(self, text):
        """Return regex matches for the same pattern used in citations.py."""
        pattern = r'\[([^\]]*?)\]\(([^)]*?/record/[^)]*?preview[^)]*?block(?:Group)?Index=\d+[^)]*?)\)'
        return list(re.finditer(pattern, text))

    def test_single_citation_renumbered(self):
        url = _url(REC1, 0)
        text = f"See [1]({url}) here."
        matches = self._make_matches(text)
        result = _renumber_citation_links(text, matches, {url: 5})
        assert "[5]" in result
        assert url in result

    def test_url_not_in_mapping_left_unchanged(self):
        url = _url(REC1, 0)
        text = f"See [1]({url}) here."
        matches = self._make_matches(text)
        result = _renumber_citation_links(text, matches, {})
        # Links whose URL is not in the mapping are left as-is
        assert result == text

    def test_multiple_citations_renumbered_in_order(self):
        url1 = _url(REC1, 0)
        url2 = _url(REC2, 3)
        text = f"A [1]({url1}) and B [2]({url2})."
        matches = self._make_matches(text)
        result = _renumber_citation_links(text, matches, {url1: 10, url2: 20})
        assert "[10]" in result
        assert "[20]" in result

    def test_reverse_order_preserves_positions(self):
        """Processing in reverse ensures string offsets remain valid."""
        url1 = _url(REC1, 0)
        url2 = _url(REC2, 1)
        text = f"[1]({url1}) then [2]({url2})"
        matches = self._make_matches(text)
        result = _renumber_citation_links(text, matches, {url1: 3, url2: 4})
        # Both replaced correctly
        assert "[3]" in result
        assert "[4]" in result
        assert result.index("[3]") < result.index("[4]")

    def test_empty_mapping_unchanged(self):
        url = _url(REC1, 0)
        text = f"[1]({url})"
        matches = self._make_matches(text)
        result = _renumber_citation_links(text, matches, {})
        # Links whose URL is not in the mapping are left as-is
        assert result == text

    def test_no_matches(self):
        text = "No citations here."
        result = _renumber_citation_links(text, [], {})
        assert result == text


# ---------------------------------------------------------------------------
# detect_hallucinated_citation_urls
# ---------------------------------------------------------------------------
class TestDetectHallucinatedCitationUrls:
    r"""detect_hallucinated_citation_urls only flags tiny refs (ref\d+).
    Full block URLs are outside its current scope and are silently skipped."""

    def test_no_citation_urls_returns_empty(self):
        result = detect_hallucinated_citation_urls("No citations here.")
        assert result == []

    def test_full_block_url_not_flagged(self):
        """Full block URLs are not examined — the function only handles tiny refs."""
        url = _url(REC1, 99)
        text = f"See [1]({url})."
        result = detect_hallucinated_citation_urls(text, records=[], flattened_final_results=[])
        assert url not in result

    def test_full_block_url_resolvable_not_flagged(self):
        """Resolvable full URLs are also not flagged (skipped entirely)."""
        url = _url(REC1, 0)
        text = f"See [1]({url})."
        doc = {"metadata": {"recordId": REC1}, "block_index": 0}
        result = detect_hallucinated_citation_urls(text, flattened_final_results=[doc])
        assert url not in result

    def test_none_defaults_do_not_raise(self):
        """None records and flattened_final_results should not raise."""
        url = _url(REC1, 99)
        text = f"[1]({url})"
        result = detect_hallucinated_citation_urls(text, records=None, flattened_final_results=None)
        # Full URL is skipped; result should be empty
        assert result == []


# ---------------------------------------------------------------------------
# normalize_citations_and_chunks — new markdown-link format
# ---------------------------------------------------------------------------
class TestNormalizeCitationsAndChunks:
    """Tests for normalize_citations_and_chunks() with markdown link citations."""

    def test_no_markdown_links_returns_unchanged(self):
        """Without markdown link citations, returns text unchanged and empty list."""
        docs = [_make_doc(REC1, 0, "chunk")]
        answer = "No citations here."
        result_text, citations = normalize_citations_and_chunks(answer, docs)
        assert result_text == "No citations here."
        assert citations == []

    def test_single_citation_renumbered(self):
        url = _url(REC1, 0)
        docs = [_make_doc(REC1, 0, "chunk zero", block_web_url=url)]
        answer = f"See [1]({url}) for details."
        result_text, citations = normalize_citations_and_chunks(answer, docs)
        assert "[1]" in result_text
        assert url in result_text
        assert len(citations) == 1
        assert citations[0]["chunkIndex"] == 1
        assert citations[0]["content"] == "chunk zero"

    def test_multiple_citations_sequential(self):
        url1 = _url(REC1, 0)
        url2 = _url(REC2, 3)
        docs = [
            _make_doc(REC1, 0, "first chunk", block_web_url=url1),
            _make_doc(REC2, 3, "second chunk", block_web_url=url2),
        ]
        answer = f"Point A [1]({url1}) and point B [2]({url2})."
        result_text, citations = normalize_citations_and_chunks(answer, docs)
        assert "[1]" in result_text
        assert "[2]" in result_text
        assert len(citations) == 2
        assert citations[0]["chunkIndex"] == 1
        assert citations[1]["chunkIndex"] == 2

    def test_duplicate_url_counted_once(self):
        url = _url(REC1, 0)
        docs = [_make_doc(REC1, 0, "only chunk", block_web_url=url)]
        answer = f"See [1]({url}) and again [1]({url})."
        result_text, citations = normalize_citations_and_chunks(answer, docs)
        # Both references should map to citation 1
        assert result_text.count("[1]") == 2
        assert len(citations) == 1

    def test_image_content_replaced_with_label(self):
        url = _url(REC1, 0)
        docs = [_make_doc(REC1, 0, _VALID_MINIMAL_PNG_DATA_URI, block_web_url=url)]
        answer = f"See [1]({url})."
        _, citations = normalize_citations_and_chunks(answer, docs)
        assert citations[0]["content"] == "Image"

    def test_citation_type_is_vectordb_document(self):
        url = _url(REC1, 0)
        docs = [_make_doc(REC1, 0, "some text", block_web_url=url)]
        answer = f"[1]({url})"
        _, citations = normalize_citations_and_chunks(answer, docs)
        assert citations[0]["citationType"] == "vectordb|document"

    def test_table_block_children_flattened(self):
        child_url1 = _url(REC1, 5)
        child_url2 = _url(REC1, 6)
        child1 = {
            "block_index": 5,
            "block_web_url": child_url1,
            "content": "row1 data",
            "metadata": {
                "origin": "O", "recordName": "N", "recordId": "R", "mimeType": "M", "orgId": "Org"
            },
        }
        child2 = {
            "block_index": 6,
            "block_web_url": child_url2,
            "content": "row2 data",
            "metadata": {
                "origin": "O", "recordName": "N", "recordId": "R", "mimeType": "M", "orgId": "Org"
            },
        }
        table_doc = {
            "virtual_record_id": REC1,
            "block_index": 4,
            "block_type": GroupType.TABLE.value,
            "block_web_url": None,
            "content": ("table summary", [child1, child2]),
            "metadata": {},
        }
        answer = f"Data [1]({child_url1}) and [2]({child_url2})."
        result_text, citations = normalize_citations_and_chunks(answer, [table_doc])
        assert "[1]" in result_text
        assert "[2]" in result_text
        assert citations[0]["content"] == "row1 data"
        assert citations[1]["content"] == "row2 data"

    def test_table_block_empty_children_uses_parent(self):
        """TABLE block with no children: parent URL is not indexed, so no citation is built.
        Its link leaves the text: it would be drawn as another citation's badge."""
        parent_url = _url(REC1, 4)
        table_doc = {
            "virtual_record_id": REC1,
            "block_index": 4,
            "block_type": GroupType.TABLE.value,
            "block_web_url": parent_url,
            "content": ("table summary text", []),
            "metadata": {
                "origin": "O", "recordName": "N", "recordId": "R", "mimeType": "M", "orgId": "Org"
            },
        }
        answer = f"See [1]({parent_url})."
        result_text, citations = normalize_citations_and_chunks(answer, [table_doc])
        assert citations == []
        assert result_text == "See."

    def test_url_not_in_docs_falls_back_to_records(self):
        """URL not in flattened results but matches a record in records list."""
        url = _url(REC1, 0)
        record = {
            "id": REC1,
            "virtual_record_id": "vr1",
            "origin": "GOOGLE_WORKSPACE",
            "record_name": "Test",
            "mime_type": "text/plain",
            "block_containers": {
                "blocks": [
                    {"type": BlockType.TEXT.value, "data": "block text", "citation_metadata": None, "index": 0},
                ]
            },
        }
        # Doc has a different block_web_url so won't match
        docs = [_make_doc("vr1", 0, "chunk", block_web_url="http://other/no-match")]
        answer = f"See [1]({url})."
        with patch("app.utils.citations.get_enhanced_metadata", return_value={
            "origin": "GOOGLE_WORKSPACE",
            "recordName": "Test",
            "recordId": REC1,
            "mimeType": "text/plain",
            "orgId": "org-1",
        }):
            result_text, citations = normalize_citations_and_chunks(answer, docs, records=[record])
        assert "[1]" in result_text
        assert len(citations) == 1
        assert citations[0]["content"] == "block text"

    def test_record_fallback_table_row_block(self):
        url = _url(REC1, 0)
        record = {
            "id": REC1,
            "block_containers": {
                "blocks": [{
                    "type": BlockType.TABLE_ROW.value,
                    "data": {"row_natural_language_text": "Row content here"},
                    "index": 0,
                }]
            },
        }
        docs = [_make_doc("vr1", 0, "chunk", block_web_url="http://no-match")]
        answer = f"See [1]({url})."
        with patch("app.utils.citations.get_enhanced_metadata", return_value={
            "origin": "O", "recordName": "N", "recordId": REC1, "mimeType": "M", "orgId": "Org",
        }):
            _, citations = normalize_citations_and_chunks(answer, docs, records=[record])
        assert citations[0]["content"] == "Row content here"

    def test_record_fallback_image_block(self):
        url = _url(REC1, 0)
        record = {
            "id": REC1,
            "block_containers": {
                "blocks": [{
                    "type": BlockType.IMAGE.value,
                    "data": {"uri": _VALID_MINIMAL_PNG_DATA_URI},
                    "index": 0,
                }]
            },
        }
        docs = [_make_doc("vr1", 0, "chunk", block_web_url="http://no-match")]
        answer = f"See [1]({url})."
        with patch("app.utils.citations.get_enhanced_metadata", return_value={
            "origin": "O", "recordName": "N", "recordId": REC1, "mimeType": "M", "orgId": "Org",
        }):
            _, citations = normalize_citations_and_chunks(answer, docs, records=[record])
        assert citations[0]["content"] == "Image"

    def test_record_fallback_block_index_out_of_range(self):
        url = _url(REC1, 99)
        record = {
            "id": REC1,
            "block_containers": {"blocks": [{"type": "text", "data": "x", "index": 0}]},
        }
        docs = []
        answer = f"See [1]({url})."
        _, citations = normalize_citations_and_chunks(answer, docs, records=[record])
        assert len(citations) == 0

    def test_url_not_matching_any_record_skipped(self):
        url = _url(REC1, 0)
        # No docs, no records with matching id
        answer = f"See [1]({url})."
        _, citations = normalize_citations_and_chunks(answer, [], records=[])
        assert len(citations) == 0

    def test_record_fallback_via_virtual_record_id_to_result(self):
        """Chat normalize should fallback via virtual_record_id_to_result when records/docs miss."""
        url = _url(REC1, 0)
        vrid_map = {
            "vr1": {
                "id": REC1,
                "block_containers": {
                    "blocks": [{"type": BlockType.TEXT.value, "data": "vrid fallback text", "index": 0}]
                },
            }
        }
        answer = f"See [1]({url})."
        with patch("app.utils.citations.get_enhanced_metadata", return_value={
            "origin": "O", "recordName": "N", "recordId": REC1, "mimeType": "M", "orgId": "Org",
        }):
            result_text, citations = normalize_citations_and_chunks(
                answer,
                final_results=[],
                records=[],
                virtual_record_id_to_result=vrid_map,
            )

        assert "[1]" in result_text
        assert len(citations) == 1
        assert citations[0]["content"] == "vrid fallback text"

    def test_record_fallback_via_virtual_record_id_to_result_image_block(self):
        """Chat normalize uses image label for IMAGE blocks from virtual_record_id_to_result fallback."""
        url = _url(REC1, 0)
        vrid_map = {
            "vr1": {
                "id": REC1,
                "block_containers": {
                    "blocks": [{
                        "type": BlockType.IMAGE.value,
                        "data": {"uri": _VALID_MINIMAL_PNG_DATA_URI},
                        "index": 0,
                    }]
                },
            }
        }
        answer = f"See [1]({url})."
        with patch("app.utils.citations.get_enhanced_metadata", return_value={
            "origin": "O", "recordName": "N", "recordId": REC1, "mimeType": "M", "orgId": "Org",
        }):
            _, citations = normalize_citations_and_chunks(
                answer,
                final_results=[],
                records=[],
                virtual_record_id_to_result=vrid_map,
            )

        assert len(citations) == 1
        assert citations[0]["content"] == "Image"

    def test_none_virtual_record_id_to_result_defaults_to_empty(self):
        """Passing None for virtual_record_id_to_result should not break chat normalize."""
        url = _url(REC1, 0)
        docs = [_make_doc(REC1, 0, "content", block_web_url=url)]
        answer = f"See [1]({url})."
        _, citations = normalize_citations_and_chunks(
            answer,
            docs,
            virtual_record_id_to_result=None,
        )
        assert len(citations) == 1

    def test_tuple_content_in_doc_unpacked(self):
        """When a doc has tuple content (e.g. table summary), the first item is used."""
        url = _url(REC1, 0)
        docs = [{
            "virtual_record_id": REC1,
            "block_index": 0,
            "block_type": "text",
            "block_web_url": url,
            "content": ("extracted text", []),
            "metadata": {"origin": "O", "recordName": "N", "recordId": REC1, "mimeType": "M", "orgId": "Org"},
        }]
        answer = f"See [1]({url})."
        _, citations = normalize_citations_and_chunks(answer, docs)
        assert citations[0]["content"] == "extracted text"

    def test_non_string_content_converted(self):
        url = _url(REC1, 0)
        docs = [{
            "virtual_record_id": REC1,
            "block_index": 0,
            "block_type": "text",
            "block_web_url": url,
            "content": 12345,
            "metadata": {"origin": "O", "recordName": "N", "recordId": REC1, "mimeType": "M", "orgId": "Org"},
        }]
        answer = f"See [1]({url})."
        _, citations = normalize_citations_and_chunks(answer, docs)
        assert citations[0]["content"] == "12345"

    def test_block_group_index_url_pattern_matched(self):
        """blockGroupIndex URLs also match the pattern."""
        url = _grp_url(REC1, 2)
        docs = [{
            "virtual_record_id": REC1,
            "block_index": 2,
            "block_type": "text",
            "block_web_url": url,
            "content": "group content",
            "metadata": {"origin": "O", "recordName": "N", "recordId": REC1, "mimeType": "M", "orgId": "Org"},
        }]
        answer = f"See [1]({url})."
        _, citations = normalize_citations_and_chunks(answer, docs)
        assert len(citations) == 1
        assert citations[0]["content"] == "group content"


# ---------------------------------------------------------------------------
# normalize_citations_and_chunks_for_agent — new markdown-link format
# ---------------------------------------------------------------------------
class TestNormalizeCitationsAndChunksForAgent:
    """Tests for normalize_citations_and_chunks_for_agent() with markdown link citations."""

    def test_no_markdown_links_returns_unchanged(self):
        docs = [_make_doc(REC1, 0, "chunk")]
        answer = "No citations here."
        result_text, citations = normalize_citations_and_chunks_for_agent(answer, docs)
        assert result_text == "No citations here."
        assert citations == []

    def test_single_citation_renumbered(self):
        url = _url(REC1, 0)
        docs = [_make_doc(REC1, 0, "agent chunk", block_web_url=url)]
        answer = f"See [1]({url})."
        result_text, citations = normalize_citations_and_chunks_for_agent(answer, docs)
        assert "[1]" in result_text
        assert len(citations) == 1
        assert citations[0]["content"] == "agent chunk"

    def test_metadata_enriched_from_virtual_record_id_to_result(self):
        url = _url(REC1, 0)
        docs = [{
            "virtual_record_id": "vr1",
            "block_index": 0,
            "block_type": "text",
            "block_web_url": url,
            "content": "some data",
            "metadata": {},  # empty
        }]
        vrid_map = {
            "vr1": {
                "origin": "SLACK",
                "record_name": "Channel Message",
                "id": "rec-99",
                "mime_type": "text/plain",
            }
        }
        answer = f"See [1]({url})."
        _, citations = normalize_citations_and_chunks_for_agent(
            answer, docs, virtual_record_id_to_result=vrid_map
        )
        meta = citations[0]["metadata"]
        assert meta["origin"] == "SLACK"
        assert meta["recordName"] == "Channel Message"
        assert meta["recordId"] == "rec-99"
        assert meta["mimeType"] == "text/plain"

    def test_metadata_enrichment_does_not_overwrite_existing_fields(self):
        """Existing metadata fields are preserved; only missing ones are filled."""
        url = _url(REC1, 0)
        docs = [{
            "virtual_record_id": "vr1",
            "block_index": 0,
            "block_type": "text",
            "block_web_url": url,
            "content": "data",
            "metadata": {"origin": "EXISTING_ORIGIN", "recordName": "Existing Name", "recordId": "R", "mimeType": "M", "orgId": "Org"},
        }]
        vrid_map = {
            "vr1": {
                "origin": "SHOULD_NOT_OVERWRITE",
                "record_name": "Also Should Not",
                "id": "R",
                "mime_type": "M",
            }
        }
        answer = f"See [1]({url})."
        _, citations = normalize_citations_and_chunks_for_agent(
            answer, docs, virtual_record_id_to_result=vrid_map
        )
        assert citations[0]["metadata"]["origin"] == "EXISTING_ORIGIN"
        assert citations[0]["metadata"]["recordName"] == "Existing Name"

    def test_missing_metadata_fields_default_to_empty(self):
        url = _url(REC1, 0)
        docs = [{
            "virtual_record_id": REC1,
            "block_index": 0,
            "block_type": "text",
            "block_web_url": url,
            "content": "data",
            "metadata": {},
        }]
        answer = f"See [1]({url})."
        _, citations = normalize_citations_and_chunks_for_agent(answer, docs)
        meta = citations[0]["metadata"]
        assert meta["origin"] == ""
        assert meta["recordName"] == ""
        assert meta["recordId"] == ""
        assert meta["mimeType"] == ""
        assert meta["orgId"] == ""

    def test_image_content_replaced_with_label(self):
        url = _url(REC1, 0)
        docs = [_make_doc(REC1, 0, _VALID_MINIMAL_PNG_DATA_URI, block_web_url=url)]
        answer = f"[1]({url})"
        _, citations = normalize_citations_and_chunks_for_agent(answer, docs)
        assert citations[0]["content"] == "Image"

    def test_table_block_children_flattened(self):
        child_url = _url(REC1, 10)
        child = {
            "virtual_record_id": REC1,
            "block_index": 10,
            "block_web_url": child_url,
            "content": "child row",
            "metadata": {"origin": "O", "recordName": "N", "recordId": REC1, "mimeType": "M", "orgId": "Org"},
        }
        table_doc = {
            "virtual_record_id": REC1,
            "block_index": 9,
            "block_type": GroupType.TABLE.value,
            "block_web_url": None,
            "content": ("summary", [child]),
            "metadata": {},
        }
        answer = f"See [1]({child_url})."
        result_text, citations = normalize_citations_and_chunks_for_agent(answer, [table_doc])
        assert "[1]" in result_text
        assert citations[0]["content"] == "child row"

    def test_record_fallback_via_records_list(self):
        url = _url(REC1, 0)
        record = {
            "id": REC1,
            "block_containers": {
                "blocks": [{"type": BlockType.TEXT.value, "data": "ticket text", "index": 0}]
            },
        }
        docs = [_make_doc("vr1", 0, "chunk", block_web_url="http://no-match")]
        answer = f"See [1]({url})."
        with patch("app.utils.citations.get_enhanced_metadata", return_value={
            "origin": "JIRA", "recordName": "TICKET-1", "recordId": REC1,
            "mimeType": "text/html", "orgId": "org-7",
        }):
            _, citations = normalize_citations_and_chunks_for_agent(
                answer, docs, records=[record]
            )
        assert len(citations) == 1
        assert citations[0]["content"] == "ticket text"

    def test_record_fallback_via_virtual_record_id_to_result(self):
        """URL not in docs or records, but found via virtual_record_id_to_result."""
        url = _url(REC1, 0)
        vrid_map = {
            "vr1": {
                "id": REC1,
                "block_containers": {
                    "blocks": [{"type": BlockType.TEXT.value, "data": "vrid text", "index": 0}]
                },
            }
        }
        docs = []
        answer = f"See [1]({url})."
        with patch("app.utils.citations.get_enhanced_metadata", return_value={
            "origin": "O", "recordName": "N", "recordId": REC1, "mimeType": "M", "orgId": "Org",
        }):
            _, citations = normalize_citations_and_chunks_for_agent(
                answer, docs, virtual_record_id_to_result=vrid_map
            )
        assert len(citations) == 1
        assert citations[0]["content"] == "vrid text"

    def test_record_fallback_table_row_block(self):
        url = _url(REC1, 0)
        record = {
            "id": REC1,
            "block_containers": {
                "blocks": [{
                    "type": BlockType.TABLE_ROW.value,
                    "data": {"row_natural_language_text": "Agent row data"},
                    "index": 0,
                }]
            },
        }
        docs = [_make_doc("vr1", 0, "chunk", block_web_url="http://no-match")]
        answer = f"See [1]({url})."
        with patch("app.utils.citations.get_enhanced_metadata", return_value={
            "origin": "O", "recordName": "N", "recordId": REC1, "mimeType": "M", "orgId": "Org",
        }):
            _, citations = normalize_citations_and_chunks_for_agent(
                answer, docs, records=[record]
            )
        assert citations[0]["content"] == "Agent row data"

    def test_record_fallback_image_block(self):
        url = _url(REC1, 0)
        record = {
            "id": REC1,
            "block_containers": {
                "blocks": [{
                    "type": BlockType.IMAGE.value,
                    "data": {"uri": _VALID_MINIMAL_PNG_DATA_URI},
                    "index": 0,
                }]
            },
        }
        docs = [_make_doc("vr1", 0, "chunk", block_web_url="http://no-match")]
        answer = f"See [1]({url})."
        with patch("app.utils.citations.get_enhanced_metadata", return_value={
            "origin": "O", "recordName": "N", "recordId": REC1, "mimeType": "M", "orgId": "Org",
        }):
            _, citations = normalize_citations_and_chunks_for_agent(
                answer, docs, records=[record]
            )
        assert citations[0]["content"] == "Image"

    def test_record_fallback_block_index_out_of_range(self):
        url = _url(REC1, 99)
        record = {
            "id": REC1,
            "block_containers": {"blocks": [{"type": "text", "data": "only block", "index": 0}]},
        }
        docs = []
        answer = f"See [1]({url})."
        _, citations = normalize_citations_and_chunks_for_agent(
            answer, docs, records=[record]
        )
        assert len(citations) == 0

    def test_url_not_matched_anywhere_skipped(self):
        url = _url(REC1, 0)
        docs = []
        answer = f"See [1]({url})."
        _, citations = normalize_citations_and_chunks_for_agent(answer, docs)
        assert len(citations) == 0

    def test_tuple_content_unpacked(self):
        url = _url(REC1, 0)
        docs = [{
            "virtual_record_id": REC1,
            "block_index": 0,
            "block_type": "text",
            "block_web_url": url,
            "content": ("text from tuple", []),
            "metadata": {"origin": "O", "recordName": "N", "recordId": REC1, "mimeType": "M", "orgId": "Org"},
        }]
        answer = f"See [1]({url})."
        _, citations = normalize_citations_and_chunks_for_agent(answer, docs)
        assert citations[0]["content"] == "text from tuple"

    def test_none_virtual_record_id_to_result_defaults_to_empty(self):
        url = _url(REC1, 0)
        docs = [_make_doc(REC1, 0, "content", block_web_url=url)]
        answer = f"See [1]({url})."
        _, citations = normalize_citations_and_chunks_for_agent(
            answer, docs, virtual_record_id_to_result=None
        )
        assert len(citations) == 1

    def test_none_records_defaults_to_empty(self):
        url = _url(REC1, 0)
        docs = [_make_doc(REC1, 0, "content", block_web_url=url)]
        answer = f"See [1]({url})."
        _, citations = normalize_citations_and_chunks_for_agent(
            answer, docs, records=None
        )
        assert len(citations) == 1


# ---------------------------------------------------------------------------
# Added tests to raise coverage
# ---------------------------------------------------------------------------

from app.utils.citations import (  # noqa: E402  # pylint: disable=wrong-import-position
    _expand_multi_ref_links,
    _find_record_by_id,
    _normalize_bracket_refs,
    _resolve_ref,
    _safe_stringify_content,
    _wrap_bare_refs,
    normalize_malformed_citations,
)


# ---------------------------------------------------------------------------
# _normalize_bracket_refs
# ---------------------------------------------------------------------------


class TestNormalizeBracketRefs:
    """Unit tests for _normalize_bracket_refs (bracketed bare refN tokens)."""

    def test_bracket_ref_becomes_markdown_link(self):
        assert _normalize_bracket_refs("See [ref3] for detail.") == "See [source](ref3) for detail."

    def test_multiple_bracket_refs(self):
        out = _normalize_bracket_refs("[ref1] and [ref2]")
        assert out == "[source](ref1) and [source](ref2)"

    def test_existing_markdown_link_untouched(self):
        text = "Use [source](ref5) here."
        assert _normalize_bracket_refs(text) == text

    def test_https_link_inside_md_link_untouched(self):
        text = "Link [label](https://example.com/a) end."
        assert _normalize_bracket_refs(text) == text

    def test_a_copied_context_label_becomes_the_link(self) -> None:
        """Blocks are labelled ``[12|ref5]`` for the model; a copied label must not
        leave ``[12|`` and ``]`` around the citation."""
        assert normalize_malformed_citations("Revenue was 5M [12|ref5].") == "Revenue was 5M [source](ref5)."

    def test_a_list_of_copied_context_labels_becomes_links(self) -> None:
        out = normalize_malformed_citations("Both [12|ref5, 13|ref6] agree.")
        assert out == "Both [source](ref5) [source](ref6) agree."

    def test_a_bracketed_pair_of_numbers_is_left_alone(self) -> None:
        assert normalize_malformed_citations("Seasons [2024|2025] differ.") == "Seasons [2024|2025] differ."

    def test_normalize_malformed_avoids_double_brackets(self):
        """[refN] must become [source](refN) without _wrap_bare_refs adding an extra leading [."""
        out = normalize_malformed_citations("Answer per [ref7].")
        assert "[source](ref7)" in out
        assert "[[source]" not in out


class TestRefWrappedInsideLinkTarget:
    """A link whose target is a citation ref wrapped in stray brackets, quotes
    or a nested link must become one numbered citation, not a link nested in
    another link's URL."""

    URL1 = _url(REC1, 0)
    URL2 = _url(REC1, 6)

    def _normalize(self, answer: str) -> tuple[str, list]:
        docs = [
            _make_doc(REC1, 0, "intro", block_web_url=self.URL1),
            _make_doc(REC1, 6, "height row", block_web_url=self.URL2),
        ]
        return normalize_citations_and_chunks(
            answer, docs, records=[], ref_to_url={"ref1": self.URL1, "ref2": self.URL2},
        )

    def test_bracketed_ref_target_with_mismatched_closer(self) -> None:
        normalized, cites = self._normalize("He is 1.95 m tall [source]([ref2]].")
        assert normalized == f"He is 1.95 m tall [1]({self.URL2})."
        assert len(cites) == 1

    def test_wrapped_ref_targets_become_plain_citations(self) -> None:
        for target in ("[ref2]", " ref2 ", "<ref2>", "`ref2`", '"ref2"', "(ref2)", "ref2."):
            normalized, _ = self._normalize(f"Tall [source]({target}).")
            assert normalized == f"Tall [1]({self.URL2}).", target

    def test_link_nested_as_target(self) -> None:
        normalized, _ = self._normalize("Tall [source]([source](ref2)).")
        assert normalized == f"Tall [1]({self.URL2})."

    def test_citation_wrapped_in_outer_brackets(self) -> None:
        normalized, _ = self._normalize("Tall [[source](ref2)].")
        assert normalized == f"Tall [1]({self.URL2})."

    def test_mixed_bracketed_ref_list(self) -> None:
        normalized, cites = self._normalize("Tall [source](ref1, [ref2]).")
        assert normalized == f"Tall [1]({self.URL1}) [2]({self.URL2})."
        assert len(cites) == 2

    def test_sentence_paren_after_wrapped_ref_is_kept(self) -> None:
        normalized, _ = self._normalize("Tall (see [source]([ref2])).")
        assert normalized == f"Tall (see [1]({self.URL2}))."

    def test_punctuation_between_closers_keeps_one_paren(self) -> None:
        for answer, expected in (
            ("Tall [source]([ref2].).", f"Tall [1]({self.URL2})."),
            ("Tall (see [source]([ref2].)).", f"Tall (see [1]({self.URL2}))."),
            ("Tall [source](<ref2>.).", f"Tall [1]({self.URL2})."),
        ):
            normalized, _ = self._normalize(answer)
            assert normalized == expected, answer

    def test_target_that_only_starts_with_a_ref_is_untouched(self) -> None:
        for text in ("See [notes](ref2's-page).", 'See [source](ref2 "title").'):
            assert normalize_malformed_citations(text) == text

    def test_doubly_wrapped_targets_are_fully_unwrapped(self) -> None:
        for answer in ("Tall [source]([source]([ref2])).", "Tall [[[source](ref2)]]."):
            normalized, _ = self._normalize(answer)
            assert normalized == f"Tall [1]({self.URL2}).", answer

    def test_deeply_nested_link_targets_are_fully_unwrapped(self) -> None:
        normalized, _ = self._normalize("Tall " + "[source](" * 6 + "ref2" + ")" * 6 + ".")
        assert normalized == f"Tall [1]({self.URL2})."

    def test_deep_outer_brackets_are_fully_unwrapped(self) -> None:
        normalized, _ = self._normalize("Tall [[[[source](ref2)]]].")
        assert normalized == f"Tall [1]({self.URL2})."

    def test_mixed_ref_and_link_lists_become_one_citation_each(self) -> None:
        for answer in (
            "Tall [source](ref1, [source](ref2)).",
            "Tall [source]([source](ref1), ref2).",
            "Tall [source]([source](ref1), [ref2]).",
            "Tall [source]([ref1], [source](ref2)).",
            "Tall [source]([source](ref1), [source]([ref2])).",
        ):
            normalized, cites = self._normalize(answer)
            assert normalized == f"Tall [1]({self.URL1}) [2]({self.URL2}).", answer
            assert len(cites) == 2, answer

    def test_wrapper_left_open_at_end_of_line(self) -> None:
        normalized, _ = self._normalize("Tall [source]([ref2]\nNext line.")
        assert normalized == f"Tall [1]({self.URL2})\nNext line."

    def test_list_of_links_nested_as_target(self) -> None:
        normalized, cites = self._normalize("Tall [source]([source](ref1), [source](ref2)).")
        assert normalized == f"Tall [1]({self.URL1}) [2]({self.URL2})."
        assert len(cites) == 2

    def test_ref_inside_ordinary_link_url_is_not_rewritten(self) -> None:
        text = "Read [the notes](/docs/ref2/intro) and [ref2 spec](https://example.com/ref2)."
        assert normalize_malformed_citations(text) == text

    def test_an_unclosed_link_does_not_hide_refs_on_later_lines(self) -> None:
        normalized = normalize_malformed_citations("Draft [note](see below\nTall ref2 (approx).")
        assert normalized.endswith("Tall [source](ref2) (approx).")

    def test_ordinary_links_untouched_next_to_citation(self) -> None:
        answer = (
            "See [guide](https://example.com/guide_(v2)) and "
            "[ref site](https://ref2.xyz.example.com/a) [source](ref1)."
        )
        normalized, cites = self._normalize(answer)
        assert "[guide](https://example.com/guide_(v2))" in normalized
        assert "[ref site](https://ref2.xyz.example.com/a)" in normalized
        assert f"[1]({self.URL1})" in normalized
        assert len(cites) == 1


class TestResolveRef:
    def test_ref_resolved_via_mapping(self):
        """Tiny ref present in mapping returns the full URL."""
        mapping = {"ref1": "http://full/url#blockIndex=0"}
        assert _resolve_ref("ref1", mapping) == "http://full/url#blockIndex=0"

    def test_tiny_web_url_maps_through_inner_ref(self):
        assert _resolve_ref("https://ref1.xyz/", {"ref1": "http://canonical/page"}) == (
            "http://canonical/page"
        )

    def test_ref_not_in_mapping_returns_target(self):
        assert _resolve_ref("ref99", {"ref1": "x"}) == "ref99"

    def test_none_mapping_returns_target(self):
        assert _resolve_ref("ref1", None) == "ref1"

    def test_empty_dict_mapping_returns_target_unresolved(self):
        """Empty ``ref_to_url`` is falsy — same early return as ``None``."""
        assert _resolve_ref("ref1", {}) == "ref1"


class TestTinyRefHelpers:
    def test_extract_tiny_ref_empty(self):
        assert extract_tiny_ref("") is None

    def test_extract_tiny_ref_non_match(self):
        assert extract_tiny_ref("http://regular.example") is None

    def test_extract_tiny_ref_strips_https_form(self):
        assert extract_tiny_ref("http://ref9.xyz") == "ref9"

    def test_build_tiny_web_ref_url(self):
        assert build_tiny_web_ref_url("ref2") == "https://ref2.xyz"


class TestDisplayUrlForLlm:
    def test_empty_url(self):
        mapper = MagicMock()
        assert display_url_for_llm("", mapper) == ""

    def test_none_mapper_returns_verbatim(self):
        u = "https://corp.example/long/path?q=1"
        assert display_url_for_llm(u, None) is u

    def test_mapper_replaces_with_tiny_web_ref_url(self):
        mapper = MagicMock()
        mapper.get_or_create_ref.return_value = "ref55"
        u = "https://docs.example/guide#section"
        assert display_url_for_llm(u, mapper) == "https://ref55.xyz"
        mapper.get_or_create_ref.assert_called_once_with(u)


class TestCleanDuplicateCitationLinks:
    def test_trailing_paren_same_as_link_target_removed(self):
        t = "[source](https://example.com/article) (https://example.com/article)"
        assert _clean_duplicate_citation_links(t) == "[source](https://example.com/article)"

    def test_trailing_https_ref_xyz_always_stripped_keep_first_link_only(self):
        t = "[s](https://example.com/long) (https://ref901.xyz)"
        assert _clean_duplicate_citation_links(t) == "[s](https://example.com/long)"

    def test_kept_when_paren_target_differs_from_resolved_link(self):
        t = "[s](https://example.com/a) (https://other.com/b)"
        assert _clean_duplicate_citation_links(t) == t

    def test_ref_mapped_same_as_paren_url(self):
        full = "https://resolved-target.example/path"
        t = "[q](ref1) (https://resolved-target.example/path)"
        assert _clean_duplicate_citation_links(t, {"ref1": full}) == "[q](ref1)"

    def test_consecutive_md_links_same_url_collapsed(self):
        u = "https://ref707.xyz"
        combo = f"[Site title]({u}) [more]({u})"
        assert _clean_duplicate_citation_links(combo) == f"[Site title]({u})"

    def test_consecutive_without_space_between(self):
        u = "https://dup.example/page"
        combo = f"[A]({u})[cite]({u})"
        assert _clean_duplicate_citation_links(combo) == f"[A]({u})"

    def test_consecutive_different_urls_kept(self):
        t = "[A](https://one.example/a) [B](https://two.example/b)"
        assert _clean_duplicate_citation_links(t) == t


class TestRenumberCitationLinksMarkdownPattern:
    def test_blank_link_label_still_renumbered(self):
        """Empty link text still matches ``_MD_LINK_PATTERN`` and renumbers like any citation."""
        page = "https://edge.example/about"
        text = f"Odd []({page})."
        matches = list(re.finditer(citations_mod._MD_LINK_PATTERN, text))
        out = _renumber_citation_links(text, matches, {page: 9})
        assert "[9]" in out

    def test_descriptive_link_text_stays_beside_the_numeric_badge(self):
        """P4.11 CR-1: the anchor text is the sentence's, so it stays, followed by ``[N](full_url)``."""
        page = "https://readable.example/guide"
        text = f"Details in [Installation guide]({page}) please."
        matches = list(re.finditer(citations_mod._MD_LINK_PATTERN, text))
        out = _renumber_citation_links(text, matches, {page: 4})
        assert out == f"Details in Installation guide [4]({page}) please."
        assert "[Installation guide]" not in out


class TestChatDocCitation:
    def test_dataclass_roundtrip_fields(self):
        c = ChatDocCitation(content="body", metadata={"m": True}, chunkindex=2)
        assert c.content == "body" and c.metadata == {"m": True} and c.chunkindex == 2


class TestFindWebRecordByUrl:
    def test_empty_url_returns_none_without_iterating(self):
        assert _find_web_record_by_url("", [{"url": "x"}]) is None

    def test_exact_match_wins_over_page_level_fallback(self):
        """Two records share a page but only one matches the exact
        fragment-keyed URL cited — the exact match must win."""
        page = "https://example.com/article"
        exact = f"{page}#:~:text=exact%20block"
        other = f"{page}#:~:text=other%20block"
        records = [{"url": other, "content": "other block"}, {"url": exact, "content": "exact block"}]
        assert _find_web_record_by_url(exact, records)["content"] == "exact block"

    def test_bare_page_url_falls_back_to_fragment_keyed_record(self):
        """A model that paraphrases a per-block citation down to the bare
        page URL must still resolve to that page's record instead of
        being dropped."""
        page = "https://example.com/article"
        fragment_url = f"{page}#:~:text=highlighted%20text"
        records = [{"url": fragment_url, "content": "highlighted text"}]
        assert _find_web_record_by_url(page, records)["content"] == "highlighted text"

    def test_page_level_fallback_uses_precomputed_index(self):
        page = "https://example.com/article"
        fragment_url = f"{page}#:~:text=highlighted%20text"
        records = [{"url": fragment_url, "content": "highlighted text"}]
        index = {page: records[0]}
        assert _find_web_record_by_url(page, [], page_index=index)["content"] == "highlighted text"

    def test_no_fragment_and_no_exact_match_returns_none(self):
        """A bare URL with no matching page in `web_records` at all must
        not spuriously match some unrelated page."""
        records = [{"url": "https://example.com/other-page", "content": "x"}]
        assert _find_web_record_by_url("https://example.com/article", records) is None


class TestDetectHallucinatedExtras:
    def test_duplicate_tiny_refs_count_once(self):
        r = detect_hallucinated_citation_urls("[1](ref5) duplicate [z](ref5)")
        assert r == ["ref5"]


class TestWebRecordsCitationsPath:
    """Cover web search citation assembly in normalize_citations_*"""

    WEB = "https://search.example/snippet?q=1#page"

    def test_normalize_chat_builds_web_citation(self):
        answer = f"Found [article]({self.WEB})."
        rows = [{"url": self.WEB, "content": "HTML snippet ok", "org_id": "o-9"}]
        _, cites = normalize_citations_and_chunks(
            answer,
            [],
            records=[],
            web_records=rows,
        )
        assert len(cites) == 1
        assert cites[0]["citationType"] == "web|url"
        assert cites[0]["content"] == "HTML snippet ok"
        assert cites[0]["metadata"]["connector"] == "WEB"

    def test_empty_web_record_content_skips(self):
        answer = f"See [site]({self.WEB})."
        rows = [{"url": self.WEB, "content": "", "org_id": ""}]
        _, cites = normalize_citations_and_chunks(
            answer, [], records=[], web_records=rows
        )
        assert cites == []

    def test_normalize_agent_web_records(self):
        answer = f"Web [cite]({self.WEB})."
        rows = [{"url": self.WEB, "content": "agent web text", "org_id": ""}]
        _, cites = normalize_citations_and_chunks_for_agent(
            answer, [], records=[], web_records=rows
        )
        assert len(cites) == 1 and cites[0]["content"] == "agent web text"

    def test_normalize_agent_skips_when_web_record_content_empty(self):
        answer = f"Web [cite]({self.WEB})."
        rows = [{"url": self.WEB, "content": "", "org_id": ""}]
        _, cites = normalize_citations_and_chunks_for_agent(
            answer, [], records=[], web_records=rows,
        )
        assert cites == []

    def test_web_records_list_but_no_hit_falls_through_to_vectordb(self):
        url = _url(REC1, 0)
        docs = [_make_doc(REC1, 0, "from vector", block_web_url=url)]
        answer = f"Use [doc]({url})."
        decoy = [{"url": "http://different", "content": "noise", "org_id": ""}]
        _, cites = normalize_citations_and_chunks(
            answer, docs, web_records=decoy
        )
        assert len(cites) == 1 and cites[0]["content"] == "from vector"

    def test_normalize_agent_web_records_list_no_hit_falls_through(self):
        """Non-matching ``web_records`` rows must not skip vector hits (agent pipeline)."""
        url = _url(REC1, 0)
        docs = [_make_doc(REC1, 0, "from vector agent", block_web_url=url)]
        answer = f"Use [doc]({url})."
        decoy = [{"url": "http://different", "content": "noise", "org_id": ""}]
        _, cites = normalize_citations_and_chunks_for_agent(
            answer, docs, web_records=decoy
        )
        assert len(cites) == 1 and cites[0]["content"] == "from vector agent"

    def test_normalize_chat_resolves_bare_page_url_against_fragment_record(self):
        """The specific failure this fix addresses: the model cites the
        bare page URL (no `#:~:text=` fragment) instead of the exact
        per-block citation it was shown — the page-level fallback in
        `_find_web_record_by_url` must still resolve it to a numbered
        citation instead of silently dropping it."""
        page = "https://example.com/article"
        fragment_url = f"{page}#:~:text=some%20highlighted%20text"
        answer = f"Found [source]({page})."
        rows = [{"url": fragment_url, "content": "some highlighted text", "org_id": ""}]

        normalized, cites = normalize_citations_and_chunks(
            answer, [], records=[], web_records=rows,
        )

        assert normalized == "Found [1](https://example.com/article)."
        assert len(cites) == 1
        assert cites[0]["citationType"] == "web|url"
        assert cites[0]["content"] == "some highlighted text"

    def test_normalize_chat_exact_fragment_match_beats_page_fallback(self):
        """When two fragment-keyed records share a page, citing the exact
        fragment URL must resolve to THAT block, not an arbitrary page match."""
        page = "https://example.com/article"
        first = f"{page}#:~:text=first%20block"
        second = f"{page}#:~:text=second%20block"
        answer = f"See [source]({second})."
        rows = [
            {"url": first, "content": "first block text", "org_id": ""},
            {"url": second, "content": "second block text", "org_id": ""},
        ]

        _, cites = normalize_citations_and_chunks(answer, [], records=[], web_records=rows)

        assert len(cites) == 1
        assert cites[0]["content"] == "second block text"


class TestNonPipesHubLinksPassThrough:
    """Service-tool links (Jira issues, Drive files, Slack permalinks) are
    matched by `_MD_LINK_PATTERN` like any other markdown link, so they enter
    the resolver — but renumbering only rewrites a link whose target resolved
    to a citation (`_renumber_citation_links`). An unresolvable target is left
    exactly as the model wrote it, keeping its own display text.

    This is what keeps `[PROJ-123](https://jira.example.com/browse/PROJ-123)`
    a normal clickable link instead of a `[1](...)` citation chip."""

    JIRA = "https://jira.example.com/browse/PROJ-123"

    def test_service_link_alone_is_untouched_and_produces_no_citation(self):
        answer = f"Fixed in [PROJ-123]({self.JIRA})."

        normalized, cites = normalize_citations_and_chunks(answer, [], records=[])

        assert normalized == answer
        assert cites == []

    def test_service_link_survives_alongside_an_internal_ref_citation(self):
        url = _url(REC1, 0)
        docs = [_make_doc(REC1, 0, "runbook step", block_web_url=url)]
        answer = f"Fixed in [PROJ-123]({self.JIRA}) per the runbook [source](ref1)."

        normalized, cites = normalize_citations_and_chunks(
            answer, docs, records=[], ref_to_url={"ref1": url},
        )

        assert f"[PROJ-123]({self.JIRA})" in normalized
        assert f"[1]({url})" in normalized
        assert len(cites) == 1

    def test_service_link_survives_alongside_a_web_citation(self):
        web_url = "https://news.example.com/story"
        answer = (
            f"Tracked in [PROJ-123]({self.JIRA}); coverage confirms it "
            "[source](https://ref7.xyz)."
        )
        rows = [{"url": web_url, "content": "story body", "org_id": ""}]

        normalized, cites = normalize_citations_and_chunks(
            answer, [], records=[], ref_to_url={"ref7": web_url}, web_records=rows,
        )

        assert f"[PROJ-123]({self.JIRA})" in normalized
        assert f"[1]({web_url})" in normalized
        assert len(cites) == 1
        assert cites[0]["citationType"] == "web|url"

    def test_citation_numbering_ignores_unresolvable_service_links(self):
        """Two service links before a real citation must not consume citation
        numbers — the resolved one is still `[1]`."""
        docs = [_make_doc(REC1, 0, "block text", block_web_url=_url(REC1, 0))]
        answer = (
            f"See [PROJ-123]({self.JIRA}) and "
            "[the doc](https://drive.example.com/file/d/abc/view), plus "
            "[source](ref1)."
        )

        normalized, cites = normalize_citations_and_chunks(
            answer, docs, records=[], ref_to_url={"ref1": _url(REC1, 0)},
        )

        assert len(cites) == 1
        assert cites[0]["chunkIndex"] == 1
        assert "[1](" in normalized
        assert "[2](" not in normalized

    def test_adjacent_service_link_and_citation_are_both_kept(self):
        """`_clean_duplicate_citation_links` collapses two consecutive links
        only when they resolve to the SAME target — a service link followed by
        a citation for a different source must survive intact."""
        web_url = "https://news.example.com/story"
        answer = f"[PROJ-123]({self.JIRA}) [source](https://ref7.xyz)"
        rows = [{"url": web_url, "content": "story body", "org_id": ""}]

        normalized, cites = normalize_citations_and_chunks(
            answer, [], records=[], ref_to_url={"ref7": web_url}, web_records=rows,
        )

        assert f"[PROJ-123]({self.JIRA})" in normalized
        assert f"[1]({web_url})" in normalized
        assert len(cites) == 1

    def test_parenthesized_ref_after_a_service_link_keeps_both(self):
        """`_TRAILING_PAREN_URL_RE` drops a trailing parenthesized tiny ref
        unconditionally (the LLM double-citing one source). That would eat a
        real citation written as `[PROJ-123](jira) (https://ref7.xyz)` — except
        `normalize_malformed_citations` runs FIRST and wraps the bare ref into
        `[source](...)`, so the dedup pattern no longer matches it."""
        web_url = "https://news.example.com/story"
        answer = f"Tracked in [PROJ-123]({self.JIRA}) (https://ref7.xyz)."
        rows = [{"url": web_url, "content": "story body", "org_id": ""}]

        normalized, cites = normalize_citations_and_chunks(
            answer, [], records=[], ref_to_url={"ref7": web_url}, web_records=rows,
        )

        assert f"[PROJ-123]({self.JIRA})" in normalized
        assert f"[1]({web_url})" in normalized
        assert len(cites) == 1


class TestFlattenListGroupDocs:
    def test_list_child_url_indexed_like_table(self):
        child_url = _url(REC1, 41)
        list_doc = {
            "virtual_record_id": REC1,
            "block_index": 40,
            "block_type": GroupType.LIST.value,
            "block_web_url": None,
            "content": (
                "",
                [
                    {
                        "block_web_url": child_url,
                        "content": "item one",
                        "metadata": {"origin": "O", "recordName": "N", "recordId": REC1, "mimeType": "M", "orgId": "Org"},
                    }
                ],
            ),
            "metadata": {},
        }
        answer = f"Bullet [1]({child_url})."
        _, cites = normalize_citations_and_chunks(answer, [list_doc])
        assert len(cites) == 1 and cites[0]["content"] == "item one"


class TestFindRecordByIdDirect:
    """Direct coverage for ``_find_record_by_id`` virtual-map vs records ordering."""

    def test_virtual_map_without_match_falls_back_to_records(self):
        rec = {"id": REC1, "record_name": "FromList"}
        assert _find_record_by_id(
            REC1,
            [rec],
            {"vr": {"id": "other-record"}},
        ) is rec

    def test_empty_virtual_map_uses_records(self):
        rec = {"id": REC1}
        assert _find_record_by_id(REC1, [rec], {}) is rec


class TestFlattenDocEdgeCases:
    """Table / plain docs that omit ``block_web_url`` do not populate the URL index."""

    def test_table_child_without_block_web_url_skips_indexing(self):
        table_doc = {
            "virtual_record_id": REC1,
            "block_index": 4,
            "block_type": GroupType.TABLE.value,
            "block_web_url": None,
            "content": (
                "summary",
                [{
                    "block_index": 5,
                    "block_web_url": None,
                    "content": "not in index",
                    "metadata": {},
                }],
            ),
            "metadata": {},
        }
        answer = f"See [1]({_url(REC1, 0)})."
        _, cites = normalize_citations_and_chunks(answer, [table_doc], records=[])
        assert cites == []

    def test_plain_doc_without_block_web_url_not_indexed(self):
        doc = {
            "virtual_record_id": REC1,
            "block_index": 0,
            "block_type": "text",
            "block_web_url": None,
            "content": "body",
            "metadata": {},
        }
        answer = f"See [1]({_url(REC1, 0)})."
        _, cites = normalize_citations_and_chunks(answer, [doc], records=[])
        assert cites == []

    def test_agent_table_child_without_block_web_url(self):
        table_doc = {
            "virtual_record_id": REC1,
            "block_index": 4,
            "block_type": GroupType.TABLE.value,
            "block_web_url": None,
            "content": (
                "summary",
                [{
                    "block_index": 5,
                    "block_web_url": None,
                    "content": "x",
                    "metadata": {},
                }],
            ),
            "metadata": {},
        }
        answer = f"See [1]({_url(REC1, 0)})."
        _, cites = normalize_citations_and_chunks_for_agent(answer, [table_doc], records=[])
        assert cites == []

    def test_agent_plain_doc_without_block_web_url(self):
        doc = {
            "virtual_record_id": REC1,
            "block_index": 0,
            "block_type": "text",
            "block_web_url": None,
            "content": "body",
            "metadata": {},
        }
        answer = f"See [1]({_url(REC1, 0)})."
        _, cites = normalize_citations_and_chunks_for_agent(answer, [doc], records=[])
        assert cites == []


class TestAgentVirtualMetadataWhenUnlinked:
    """``virtual_record_id_to_result`` present but doc not linked — skip per-field merge."""

    def test_enrichment_skips_when_doc_has_no_virtual_link_to_map(self):
        url = _url(REC1, 0)
        docs = [{
            "virtual_record_id": None,
            "block_index": 0,
            "block_type": "text",
            "block_web_url": url,
            "content": "chunk text",
            "metadata": {},
        }]
        vmap = {
            "vr-only": {
                "origin": "SHOULD_NOT_APPLY",
                "record_name": "Nope",
                "id": "x",
                "mime_type": "text/plain",
            }
        }
        _, cites = normalize_citations_and_chunks_for_agent(
            f"[1]({url})", docs, virtual_record_id_to_result=vmap
        )
        assert cites[0]["metadata"]["origin"] == ""
        assert cites[0]["metadata"]["recordName"] == ""


class TestBlockFallbackVirtualWhenRecordOob:
    """Record matches id but ``block_index`` out of range; virtual map still resolves."""

    def test_chat_uses_virtual_when_record_block_index_oob(self):
        url = _url(REC1, 1)
        record_shallow = {
            "id": REC1,
            "block_containers": {
                "blocks": [
                    {"type": BlockType.TEXT.value, "data": "only idx0", "index": 0},
                ]
            },
        }
        vrid_map = {
            "vr1": {
                "id": REC1,
                "block_containers": {
                    "blocks": [
                        {"type": BlockType.TEXT.value, "data": "a", "index": 0},
                        {"type": BlockType.TEXT.value, "data": "from vrid", "index": 1},
                    ]
                },
            },
        }
        answer = f"See [1]({url})."
        with patch("app.utils.citations.get_enhanced_metadata", return_value={
            "origin": "O", "recordName": "N", "recordId": REC1, "mimeType": "M", "orgId": "Org",
        }):
            _, cites = normalize_citations_and_chunks(
                answer, [], records=[record_shallow],
                virtual_record_id_to_result=vrid_map,
            )
        assert len(cites) == 1
        assert cites[0]["content"] == "from vrid"

    def test_agent_uses_virtual_when_record_block_index_oob(self):
        url = _url(REC1, 1)
        record_shallow = {
            "id": REC1,
            "block_containers": {
                "blocks": [
                    {"type": BlockType.TEXT.value, "data": "block zero only", "index": 0},
                ]
            },
        }
        vrid_map = {
            "vr1": {
                "id": REC1,
                "block_containers": {
                    "blocks": [
                        {"type": BlockType.TEXT.value, "data": "wrong", "index": 0},
                        {"type": BlockType.TEXT.value, "data": "from virtual map", "index": 1},
                    ]
                },
            },
        }
        answer = f"See [1]({url})."
        with patch("app.utils.citations.get_enhanced_metadata", return_value={
            "origin": "O", "recordName": "N", "recordId": REC1, "mimeType": "M", "orgId": "Org",
        }):
            _, cites = normalize_citations_and_chunks_for_agent(
                answer,
                [],
                records=[record_shallow],
                virtual_record_id_to_result=vrid_map,
            )
        assert len(cites) == 1
        assert cites[0]["content"] == "from virtual map"


class TestAppendCitationEmptyDataBranches:
    def test_chat_record_block_without_data_logged(self):
        url = _url(REC1, 0)
        record = {
            "id": REC1,
            "block_containers": {"blocks": [
                {"type": BlockType.TEXT.value, "data": None, "index": 0},
            ]},
        }
        answer = f"See [src]({url})."
        with patch("app.utils.citations.logger") as log:
            _, cites = normalize_citations_and_chunks(answer, [], records=[record])
        assert cites == []
        log.warning.assert_called()

    def test_agent_virtual_block_data_none_logs(self):
        url = _url(REC1, 0)
        vrid = {
            "vr1": {
                "id": REC1,
                "block_containers": {"blocks": [
                    {"type": BlockType.TEXT.value, "data": None, "index": 0},
                ]},
            }
        }
        answer = f"See [agent]({url})."
        with patch("app.utils.citations.logger") as log:
            _, cites = normalize_citations_and_chunks_for_agent(
                answer, [], records=[], virtual_record_id_to_result=vrid,
            )
        assert cites == []
        log.warning.assert_called()


class TestAgentMetadataMergeFromVirtualMap:
    def test_virtual_record_id_only_in_metadata_payload(self):
        url = _url(REC1, 0)
        docs = [{
            "virtual_record_id": None,
            "block_index": 0,
            "block_type": "text",
            "block_web_url": url,
            "content": "chunk",
            "metadata": {"virtualRecordId": "vr-meta"},
        }]
        vmap = {"vr-meta": {"origin": "CONFL", "record_name": "Rn", "id": "rid-1", "mime_type": "text/plain"}}
        _, cites = normalize_citations_and_chunks_for_agent(
            f"[1]({url})", docs, virtual_record_id_to_result=vmap,
        )
        meta = cites[0]["metadata"]
        assert meta["origin"] == "CONFL" and meta["recordName"] == "Rn"


class TestExpandMultiRefLinksEdge:
    def test_replacer_returns_original_when_split_yields_single(self):
        class _DummyMatch:
            def group(self, n: int) -> str:
                if n == 0:
                    return "[lbl](solo_only)"
                if n == 1:
                    return "lbl"
                if n == 2:
                    return "solo_only"
                raise AssertionError(n)

        mock_pat = MagicMock()

        def fake_sub(fn, _text):
            return fn(_DummyMatch())

        mock_pat.sub = fake_sub
        with patch.object(citations_mod, "_MULTI_REF_IN_LINK_RE", mock_pat):
            assert citations_mod._expand_multi_ref_links("ignore") == "[lbl](solo_only)"

    def test_wrap_bare_refs_unknown_match_returns_group_zero(self):
        class _BareMatch:
            def group(self, n: int) -> object:
                if n == 0:
                    return "keepme"
                return None

        mock_pat = MagicMock()

        def fake_sub(fn, _text):
            return fn(_BareMatch())

        mock_pat.sub = fake_sub
        with patch.object(citations_mod, "_BARE_CITATION_NORMALIZE_RE", mock_pat):
            assert citations_mod._wrap_bare_refs("x") == "keepme"


class TestFindRecordByVirtualMapWithNoneEntries:
    def test_skips_none_values_in_virtual_map(self):
        """``_find_record_by_id`` must ignore ``None`` map entries."""

        landing = f"{BASE}/record/{REC1}"
        real_rec = {
            "id": REC1,
            "record_name": "SkipNoneWorks",
            "block_containers": {"blocks": []},
        }
        vmap = {"nulled_entry": None, "real_record": real_rec}
        _, cites = normalize_citations_and_chunks(
            f"See [h]({landing}).",
            [],
            records=[],
            virtual_record_id_to_result=vmap,
        )
        assert len(cites) == 1
        assert "SkipNoneWorks" in cites[0]["content"]


class TestSafeStringifyContent:
    def test_int_value(self):
        assert _safe_stringify_content(123) == "123"

    def test_none_value(self):
        assert _safe_stringify_content(None) == "None"

    def test_exception_returns_empty_string(self):
        """Cover lines 118-120 — objects whose __str__ raises are handled gracefully."""

        class BadStr:
            def __str__(self):
                raise RuntimeError("boom")

        assert _safe_stringify_content(BadStr()) == ""


class TestDetectHallucinatedTinyRefs:
    """Cover lines 204-206 — tiny ref detection with ref_to_url map."""

    def test_tiny_ref_resolved_via_mapping(self):
        url = _url(REC1, 0)
        text = "See [1](ref1)."
        doc = {"metadata": {"recordId": REC1}, "block_index": 0}
        result = detect_hallucinated_citation_urls(
            text,
            flattened_final_results=[doc],
            ref_to_url={"ref1": url},
        )
        # ref1 is in ref_to_url, so it is NOT hallucinated.
        assert result == []

    def test_tiny_ref_missing_from_mapping_is_hallucinated(self):
        text = "See [1](ref42)."
        result = detect_hallucinated_citation_urls(
            text, ref_to_url={"ref1": "something"}
        )
        assert "ref42" in result

    def test_tiny_ref_without_mapping_is_hallucinated(self):
        text = "See [1](ref1)."
        result = detect_hallucinated_citation_urls(text)
        assert "ref1" in result


class TestNormalizeCitationsExtra:
    """Additional tests raising branch coverage in normalize_citations_and_chunks."""

    def test_url_mapped_to_doc_with_empty_content_skipped(self):
        """When stringified content is falsy the citation is skipped, and its
        link leaves the text: it would be drawn as another citation's badge."""
        url = _url(REC1, 0)
        docs = [{
            "virtual_record_id": REC1,
            "block_index": 0,
            "block_type": "text",
            "block_web_url": url,
            "content": "",
            "metadata": {},
        }]
        answer = f"See [1]({url})."
        result_text, citations = normalize_citations_and_chunks(answer, docs)
        assert citations == []
        assert result_text == "See."

    def test_record_fallback_table_row_with_empty_text_skipped(self):
        """Cover line 327 — TABLE_ROW block whose text is empty is skipped."""
        url = _url(REC1, 0)
        record = {
            "id": REC1,
            "block_containers": {
                "blocks": [{
                    "type": BlockType.TABLE_ROW.value,
                    "data": {"row_natural_language_text": ""},
                    "index": 0,
                }]
            },
        }
        answer = f"See [1]({url})."
        with patch("app.utils.citations.get_enhanced_metadata", return_value={}):
            _, citations = normalize_citations_and_chunks(answer, [], records=[record])
        assert citations == []

    def test_record_fallback_image_empty_uri_skipped(self):
        """Cover line 327 — IMAGE block without uri is skipped."""
        url = _url(REC1, 0)
        record = {
            "id": REC1,
            "block_containers": {
                "blocks": [{
                    "type": BlockType.IMAGE.value,
                    "data": {"uri": ""},
                    "index": 0,
                }]
            },
        }
        answer = f"See [1]({url})."
        with patch("app.utils.citations.get_enhanced_metadata", return_value={}):
            _, citations = normalize_citations_and_chunks(answer, [], records=[record])
        assert citations == []

    def test_tiny_ref_resolved_via_mapping(self):
        """Tiny ref resolves to a full URL that maps to a doc."""
        url = _url(REC1, 0)
        docs = [_make_doc(REC1, 0, "hello", block_web_url=url)]
        answer = "Fact [1](ref1)."
        result_text, citations = normalize_citations_and_chunks(
            answer, docs, ref_to_url={"ref1": url}
        )
        # After renumbering, the rewritten markdown link should contain the full URL.
        assert url in result_text
        assert len(citations) == 1
        assert citations[0]["content"] == "hello"


class TestNormalizeAgentCitationsExtra:
    """Additional tests raising branch coverage in the agent variant."""

    def test_tuple_content_with_non_string_still_handled(self):
        """Cover line 452 — non-string, non-tuple content goes through _safe_stringify_content."""
        url = _url(REC1, 0)
        docs = [{
            "virtual_record_id": REC1,
            "block_index": 0,
            "block_type": "text",
            "block_web_url": url,
            "content": 98765,  # int → stringified
            "metadata": {"origin": "O", "recordName": "N", "recordId": REC1, "mimeType": "M", "orgId": "Org"},
        }]
        answer = f"See [1]({url})."
        _, citations = normalize_citations_and_chunks_for_agent(answer, docs)
        assert citations[0]["content"] == "98765"

    def test_empty_content_in_matched_doc_skipped(self):
        """Cover line 455 — doc with empty content is skipped."""
        url = _url(REC1, 0)
        docs = [{
            "virtual_record_id": REC1,
            "block_index": 0,
            "block_type": "text",
            "block_web_url": url,
            "content": "",
            "metadata": {},
        }]
        answer = f"See [1]({url})."
        _, citations = normalize_citations_and_chunks_for_agent(answer, docs)
        assert citations == []

    def test_records_fallback_table_row_empty_text_skipped(self):
        """Cover line 489 — TABLE_ROW record fallback with empty text is skipped."""
        url = _url(REC1, 0)
        record = {
            "id": REC1,
            "block_containers": {
                "blocks": [{
                    "type": BlockType.TABLE_ROW.value,
                    "data": {"row_natural_language_text": ""},
                    "index": 0,
                }]
            },
        }
        answer = f"See [1]({url})."
        with patch("app.utils.citations.get_enhanced_metadata", return_value={}):
            _, citations = normalize_citations_and_chunks_for_agent(
                answer, [], records=[record]
            )
        assert citations == []

    def test_records_fallback_image_empty_uri_skipped(self):
        """Cover line 489 — IMAGE record fallback with empty uri is skipped."""
        url = _url(REC1, 0)
        record = {
            "id": REC1,
            "block_containers": {
                "blocks": [{
                    "type": BlockType.IMAGE.value,
                    "data": {"uri": ""},
                    "index": 0,
                }]
            },
        }
        answer = f"See [1]({url})."
        with patch("app.utils.citations.get_enhanced_metadata", return_value={}):
            _, citations = normalize_citations_and_chunks_for_agent(
                answer, [], records=[record]
            )
        assert citations == []

    def test_virtual_record_id_fallback_table_row_empty_text_skipped(self):
        """Cover lines 520/522 — virtual_record_id fallback for TABLE_ROW with empty text."""
        url = _url(REC1, 0)
        vrid_map = {
            "vr1": {
                "id": REC1,
                "block_containers": {
                    "blocks": [{
                        "type": BlockType.TABLE_ROW.value,
                        "data": {"row_natural_language_text": ""},
                        "index": 0,
                    }]
                },
            }
        }
        answer = f"See [1]({url})."
        with patch("app.utils.citations.get_enhanced_metadata", return_value={}):
            _, citations = normalize_citations_and_chunks_for_agent(
                answer, [], virtual_record_id_to_result=vrid_map
            )
        assert citations == []

    def test_virtual_record_id_fallback_image_empty_uri_skipped(self):
        """Cover line 524 — virtual_record_id fallback for IMAGE with empty uri."""
        url = _url(REC1, 0)
        vrid_map = {
            "vr1": {
                "id": REC1,
                "block_containers": {
                    "blocks": [{
                        "type": BlockType.IMAGE.value,
                        "data": {"uri": ""},
                        "index": 0,
                    }]
                },
            }
        }
        answer = f"See [1]({url})."
        with patch("app.utils.citations.get_enhanced_metadata", return_value={}):
            _, citations = normalize_citations_and_chunks_for_agent(
                answer, [], virtual_record_id_to_result=vrid_map
            )
        assert citations == []

    def test_virtual_record_id_fallback_non_image_type_resolves(self):
        """Cover line 527 — virtual_record_id fallback succeeds for plain text blocks."""
        url = _url(REC1, 0)
        vrid_map = {
            "vr1": {
                "id": REC1,
                "block_containers": {
                    "blocks": [{
                        "type": BlockType.TEXT.value,
                        "data": "real text content",
                        "index": 0,
                    }]
                },
            }
        }
        answer = f"See [1]({url})."
        with patch("app.utils.citations.get_enhanced_metadata", return_value={}):
            _, citations = normalize_citations_and_chunks_for_agent(
                answer, [], virtual_record_id_to_result=vrid_map
            )
        assert len(citations) == 1
        assert citations[0]["content"] == "real text content"

    def test_tiny_ref_path_with_ref_to_url(self):
        """The agent variant should also resolve tiny refs."""
        url = _url(REC1, 0)
        docs = [_make_doc(REC1, 0, "agent content", block_web_url=url)]
        answer = "Fact [1](ref7)."
        result_text, citations = normalize_citations_and_chunks_for_agent(
            answer, docs, ref_to_url={"ref7": url}
        )
        assert url in result_text
        assert len(citations) == 1
        assert citations[0]["content"] == "agent content"


# ---------------------------------------------------------------------------
# normalize_malformed_citations — pre-processing step
# ---------------------------------------------------------------------------

class TestExpandMultiRefLinks:
    """Unit tests for _expand_multi_ref_links()."""

    def test_comma_separated_refs_split(self):
        text = "[source](ref632, ref633)"
        result = _expand_multi_ref_links(text)
        assert result == "[source](ref632) [source](ref633)"

    def test_three_comma_separated_refs(self):
        text = "[source](ref1, ref2, ref3)"
        result = _expand_multi_ref_links(text)
        assert result == "[source](ref1) [source](ref2) [source](ref3)"

    def test_space_separated_refs_split(self):
        text = "[source](ref5 ref6)"
        result = _expand_multi_ref_links(text)
        assert result == "[source](ref5) [source](ref6)"

    def test_mixed_ref_and_url_split(self):
        text = "[source](ref1, https://example.com/page)"
        result = _expand_multi_ref_links(text)
        assert result == "[source](ref1) [source](https://example.com/page)"

    def test_two_tiny_urls_split(self):
        text = "[source](https://ref1.xyz, https://ref2.xyz)"
        result = _expand_multi_ref_links(text)
        assert result == "[source](https://ref1.xyz) [source](https://ref2.xyz)"

    def test_single_ref_unchanged(self):
        text = "[source](ref1)"
        assert _expand_multi_ref_links(text) == text

    def test_no_refs_unchanged(self):
        text = "Plain text with no links."
        assert _expand_multi_ref_links(text) == text

    def test_multiple_multi_ref_links_in_text(self):
        text = "See [a](ref1, ref2) and [b](ref3, ref4)."
        result = _expand_multi_ref_links(text)
        assert "[a](ref1)" in result
        assert "[source](ref2)" in result
        assert "[b](ref3)" in result
        assert "[source](ref4)" in result

    def test_preserves_link_text(self):
        text = "[My Link Text](ref10, ref11)"
        result = _expand_multi_ref_links(text)
        assert result == "[My Link Text](ref10) [source](ref11)", "the label once, on the first"


class TestWrapBareRefs:
    """Unit tests for _wrap_bare_refs()."""

    def test_bare_ref_wrapped(self):
        result = _wrap_bare_refs("See ref5 for details.")
        assert "[source](ref5)" in result

    def test_bare_tiny_url_wrapped(self):
        result = _wrap_bare_refs("See https://ref5.xyz for details.")
        assert "[source](https://ref5.xyz)" in result

    def test_existing_markdown_link_untouched(self):
        text = "See [source](ref5) here."
        result = _wrap_bare_refs(text)
        assert result == text

    def test_existing_tiny_url_link_untouched(self):
        text = "[source](https://ref5.xyz)"
        result = _wrap_bare_refs(text)
        assert result == text

    def test_ref_in_word_not_matched(self):
        # "reference5" should not be matched because 'e' follows 'ref' not a digit
        result = _wrap_bare_refs("See reference5 here.")
        assert "[ref" not in result

    def test_multiple_bare_refs(self):
        result = _wrap_bare_refs("Data from ref1 and ref2.")
        assert "[source](ref1)" in result
        assert "[source](ref2)" in result

    def test_bare_ref_at_end_of_sentence(self):
        result = _wrap_bare_refs("Supported by ref7.")
        assert "[source](ref7)" in result

    def test_bare_ref_in_parentheses(self):
        result = _wrap_bare_refs("(ref8)")
        assert "[source](ref8)" in result

    def test_no_refs_unchanged(self):
        text = "No citations here."
        assert _wrap_bare_refs(text) == text


class TestNormalizeMalformedCitations:
    """Integration tests for normalize_malformed_citations()."""

    def test_multi_ref_link_expanded_and_not_double_wrapped(self):
        text = "[source](ref1, ref2)"
        result = normalize_malformed_citations(text)
        assert result == "[source](ref1) [source](ref2)"

    def test_bare_ref_wrapped(self):
        result = normalize_malformed_citations("Fact from ref3.")
        assert "[source](ref3)" in result

    def test_bare_tiny_url_wrapped(self):
        result = normalize_malformed_citations("See https://ref3.xyz.")
        assert "[source](https://ref3.xyz)" in result

    def test_existing_valid_link_untouched(self):
        text = "See [1](ref5) here."
        result = normalize_malformed_citations(text)
        assert result == text

    def test_combined_malformed_and_valid(self):
        text = "Good [1](ref1). Also [source](ref2, ref3) and bare ref4."
        result = normalize_malformed_citations(text)
        assert "[1](ref1)" in result           # existing link untouched
        assert "[source](ref2)" in result      # split multi-ref
        assert "[source](ref3)" in result
        assert "[source](ref4)" in result       # bare ref wrapped

    def test_a_link_with_one_source_keeps_its_number_and_a_group_does_not(self) -> None:
        for text in ("See [7](ref7).", "See [124](ref124).", "See [7](https://ref7.xyz)."):
            assert normalize_malformed_citations(text) == text
        assert normalize_malformed_citations("See [7]([ref7]).") == "See [7](ref7)."
        assert normalize_malformed_citations("See [7](ref7, ref8).") == "See [source](ref7) [source](ref8)."

    def test_bracket_ref_normalized_then_wrapping_pipeline(self):
        """Bracket refs participate in the full normalize_malformed_citations chain."""
        text = "[ref2] plus ref3"
        result = normalize_malformed_citations(text)
        assert "[source](ref2)" in result
        assert "[source](ref3)" in result

    def test_end_to_end_resolution_multi_ref(self):
        """[source](ref1, ref2) resolves both citations through the full pipeline."""
        url1 = _url(REC1, 0)
        url2 = _url(REC2, 3)
        docs = [
            _make_doc(REC1, 0, "first chunk", block_web_url=url1),
            _make_doc(REC2, 3, "second chunk", block_web_url=url2),
        ]
        answer = "[source](ref1, ref2)"
        result_text, citations = normalize_citations_and_chunks(
            answer, docs, ref_to_url={"ref1": url1, "ref2": url2}
        )
        assert len(citations) == 2
        assert citations[0]["content"] == "first chunk"
        assert citations[1]["content"] == "second chunk"

    def test_end_to_end_resolution_bare_ref(self):
        """A bare refN in text is resolved into a proper citation."""
        url = _url(REC1, 0)
        docs = [_make_doc(REC1, 0, "chunk content", block_web_url=url)]
        answer = "Supported by ref1."
        result_text, citations = normalize_citations_and_chunks(
            answer, docs, ref_to_url={"ref1": url}
        )
        assert len(citations) == 1
        assert citations[0]["content"] == "chunk content"
        assert url in result_text

    def test_end_to_end_resolution_bare_tiny_url(self):
        """A bare https://refN.xyz in text is resolved into a proper citation."""
        url = _url(REC1, 0)
        docs = [_make_doc(REC1, 0, "chunk content", block_web_url=url)]
        answer = "Supported by https://ref1.xyz."
        result_text, citations = normalize_citations_and_chunks(
            answer, docs, ref_to_url={"ref1": url}
        )
        assert len(citations) == 1
        assert citations[0]["content"] == "chunk content"
        assert url in result_text

    def test_end_to_end_agent_multi_ref(self):
        """Multi-ref link resolves through the agent pipeline."""
        url1 = _url(REC1, 0)
        url2 = _url(REC2, 3)
        docs = [
            _make_doc(REC1, 0, "agent chunk 1", block_web_url=url1),
            _make_doc(REC2, 3, "agent chunk 2", block_web_url=url2),
        ]
        answer = "Evidence [source](ref1, ref2)."
        result_text, citations = normalize_citations_and_chunks_for_agent(
            answer, docs, ref_to_url={"ref1": url1, "ref2": url2}
        )
        assert len(citations) == 2
        assert citations[0]["content"] == "agent chunk 1"
        assert citations[1]["content"] == "agent chunk 2"


class TestRecordLandingPageCitations:
    """Record /header URLs (/record/{id}) map to record-level citation chunks."""

    def test_chat_finds_record_via_records_list(self):
        landing = f"{BASE}/record/{REC1}"
        record = {
            "id": REC1,
            "record_name": "Named Record",
            "semantic_metadata": {"summary": "Summary line"},
            "block_containers": {"blocks": [], "block_groups": []},
        }
        answer = f"Overview [doc]({landing})."
        _, citations = normalize_citations_and_chunks(answer, [], records=[record])
        assert len(citations) == 1
        assert citations[0]["content"] == "Summary line"

    def test_chat_record_page_non_string_summary_is_stringified(self):
        landing = f"{BASE}/record/{REC1}"
        record = {
            "id": REC1,
            "record_name": "Named Record",
            "semantic_metadata": {"summary": 42},
            "block_containers": {"blocks": [], "block_groups": []},
        }
        answer = f"Overview [doc]({landing})."
        _, citations = normalize_citations_and_chunks(answer, [], records=[record])
        assert len(citations) == 1
        assert citations[0]["content"] == "42"

    def test_chat_finds_record_via_virtual_record_id_map(self):
        landing = f"{BASE}/record/{REC1}"
        rec = {
            "id": REC1,
            "record_name": "VR Map Record",
            "block_containers": {"blocks": [], "block_groups": []},
        }
        answer = f"See [r]({landing})."
        _, citations = normalize_citations_and_chunks(
            answer, [], records=[], virtual_record_id_to_result={"vr-x": rec},
        )
        assert len(citations) == 1
        assert "VR Map Record" in citations[0]["content"]

    def test_chat_warns_when_record_missing(self):
        landing = f"{BASE}/record/{REC1}"
        answer = f"x [d]({landing})."
        with patch("app.utils.citations.logger") as log:
            _, citations = normalize_citations_and_chunks(answer, [], records=[])
        assert citations == []
        log.warning.assert_called()

    def test_agent_record_landing_page(self):
        landing = f"{BASE}/record/{REC1}"
        record = {
            "id": REC1,
            "record_name": "Agent Landing",
            "block_containers": {"blocks": [], "block_groups": []},
        }
        answer = f"y [t]({landing})."
        _, citations = normalize_citations_and_chunks_for_agent(
            answer, [], records=[record],
        )
        assert len(citations) == 1
        assert "Agent Landing" in citations[0]["content"]

    def test_agent_warns_when_record_missing(self):
        landing = f"{BASE}/record/{REC1}"
        answer = f"z [t]({landing})."
        with patch("app.utils.citations.logger") as log:
            _, citations = normalize_citations_and_chunks_for_agent(answer, [], records=[])
        assert citations == []
        log.warning.assert_called()

    @pytest.mark.parametrize("normalize", [normalize_citations_and_chunks, normalize_citations_and_chunks_for_agent])
    @pytest.mark.parametrize(("answer", "expected"), [
        # A label goes, with the space before it and brackets it stood alone in.
        ("The plan is owned by the sales team ([source]({landing})).", "The plan is owned by the sales team."),
        ("The plan is owned by the sales team ( [1]({landing}) ).", "The plan is owned by the sales team."),
        ("Owned by the sales team [1]({landing}) and run by finance.", "Owned by the sales team and run by finance."),
        # Descriptive text stays in the sentence, without the link.
        ("The plan is owned by the sales team ([the owner record]({landing})).", "The plan is owned by the sales team (the owner record)."),
    ])
    def test_a_record_page_link_whose_record_is_missing_keeps_no_link(self, normalize, answer, expected) -> None:
        """A record page link no citation could be made for (a run resumed after an approval card lacks
        the record its first part read) leaves no link: a reader would draw it as a badge carrying
        another citation's number and title."""
        landing = f"{BASE}/record/{REC1}"
        result_text, citations = normalize(answer.format(landing=landing), [], records=[])
        assert citations == []
        assert result_text == expected

    @pytest.mark.parametrize("normalize", [normalize_citations_and_chunks, normalize_citations_and_chunks_for_agent])
    def test_two_record_page_links_side_by_side_that_go_stay_two_words(self, normalize) -> None:
        first, second = f"{BASE}/record/{REC1}", f"{BASE}/record/{REC2}"
        result_text, citations = normalize(f"Open items: [renewal terms]({first})[invoice dates]({second}).", [], records=[])
        assert citations == []
        assert result_text == "Open items: renewal terms invoice dates."

    @pytest.mark.parametrize("normalize", [normalize_citations_and_chunks, normalize_citations_and_chunks_for_agent])
    def test_the_other_citations_keep_their_numbers_when_a_record_page_link_goes(self, normalize) -> None:
        landing = f"{BASE}/record/{REC1}"
        wiki = "https://en.wikipedia.org/wiki/Larch"
        web = [{"url": wiki, "title": "Larch - Wikipedia", "content": "The larch is a deciduous conifer."}]
        answer = f"Owned by the sales team [1]({landing}). The larch is a conifer [2]({wiki}). See [the site](https://example.com/q)."
        result_text, citations = normalize(answer, [], records=[], web_records=web)
        assert result_text == f"Owned by the sales team. The larch is a conifer [1]({wiki}). See [the site](https://example.com/q)."
        assert [c["chunkIndex"] for c in citations] == [1]

    @staticmethod
    def _two_blocks() -> dict:
        return {"id": REC1, "virtual_record_id": "vr-1", "block_containers": {"blocks": [
            {"type": "text", "data": "Refunds are paid within 14 days."}, {"type": "text", "data": "Fees are not refunded."}]}}

    @pytest.mark.parametrize("normalize", [normalize_citations_and_chunks, normalize_citations_and_chunks_for_agent])
    @pytest.mark.parametrize(("answer", "expected"), [
        # Repeated from an earlier answer with its old number, which is now another source's.
        ("Fees are kept [1]({gone}). Paid in 14 days [2]({held}).", "Fees are kept. Paid in 14 days [1]({held})."),
        ("Paid in 14 days [1]({held}), fees are kept [2]({gone}) [3]({held2}).",
         "Paid in 14 days [1]({held}), fees are kept [2]({held2})."),
        # Words of the sentence stay, without the link; also of a link the person had pasted.
        ("As [the refund policy]({gone}) says, it is paid in 14 days [1]({held}).",
         "As the refund policy says, it is paid in 14 days [1]({held})."),
        # A block past the end of a record in hand is no source either.
        ("Fees are kept [1]({past}). Paid in 14 days [2]({held}).", "Fees are kept. Paid in 14 days [1]({held})."),
        # Links to other sites are not citations of a record.
        ("Paid in 14 days [1]({held}). See [the site](https://example.com/q).",
         "Paid in 14 days [1]({held}). See [the site](https://example.com/q)."),
    ])
    def test_a_block_link_no_citation_could_be_made_for_keeps_no_link(self, normalize, answer, expected) -> None:
        """Left in the text, such a link is drawn as a badge with its own number, which another citation holds by then."""
        urls = {"gone": _url(REC2, 1), "past": _url(REC1, 9), "held": _url(REC1, 0), "held2": _url(REC1, 1)}
        text, citations = normalize(answer.format(**urls), [], records=[self._two_blocks()])
        assert text == expected.format(**urls)
        assert [c["chunkIndex"] for c in citations] == list(range(1, len(citations) + 1))
        # What a live refresh does with the text it already normalized changes nothing more.
        assert normalize(text, [], records=[self._two_blocks()])[0] == text

    @pytest.mark.parametrize("normalize", [normalize_citations_and_chunks, normalize_citations_and_chunks_for_agent])
    @pytest.mark.parametrize("path", ["/record/42", "/record/42/preview#blockIndex=0"])
    def test_a_page_of_another_site_with_a_record_like_path_keeps_its_link(self, normalize, path) -> None:
        """The app's own address is the one the turn's refs and records carry; the answer's links do not say it."""
        site = f"https://catalog.example{path}"
        answer = f"Paid in 14 days [source](ref1). See [the site]({site}). Fees are kept [2]({_url(REC2, 1)})."
        text, _ = normalize(answer, [], records=[self._two_blocks()], ref_to_url={"ref1": _url(REC1, 0)})
        assert text == f"Paid in 14 days [1]({_url(REC1, 0)}). See [the site]({site}). Fees are kept."

    @pytest.mark.parametrize("normalize", [normalize_citations_and_chunks, normalize_citations_and_chunks_for_agent])
    def test_an_answer_whose_every_block_link_goes_keeps_its_sentences(self, normalize) -> None:
        answer = f"Fees are kept [1]({_url(REC1, 0)}). Paid in 14 days ([source]({_url(REC2, 3)}))."
        assert normalize(answer, [], records=[]) == ("Fees are kept. Paid in 14 days.", [])


class _TruthyButEmptyStr:
    """Test double whose bool is True but str() returns empty."""

    def __bool__(self):
        return True

    def __str__(self):
        return ""


class TestEmptyStringifiedContentSkip:
    """Cover lines 330, 492, 527 — citation_content empty after stringification."""

    def test_records_fallback_skipped_when_stringification_is_empty(self):
        url = _url(REC1, 0)
        record = {
            "id": REC1,
            "block_containers": {
                "blocks": [{
                    "type": "text",
                    "data": _TruthyButEmptyStr(),
                    "index": 0,
                }]
            },
        }
        answer = f"See [1]({url})."
        with patch("app.utils.citations.get_enhanced_metadata", return_value={}):
            _, citations = normalize_citations_and_chunks(answer, [], records=[record])
        assert citations == []

    def test_agent_records_fallback_skipped_when_stringification_is_empty(self):
        url = _url(REC1, 0)
        record = {
            "id": REC1,
            "block_containers": {
                "blocks": [{
                    "type": "text",
                    "data": _TruthyButEmptyStr(),
                    "index": 0,
                }]
            },
        }
        answer = f"See [1]({url})."
        with patch("app.utils.citations.get_enhanced_metadata", return_value={}):
            _, citations = normalize_citations_and_chunks_for_agent(
                answer, [], records=[record]
            )
        assert citations == []

    def test_agent_virtual_fallback_skipped_when_stringification_is_empty(self):
        url = _url(REC1, 0)
        vrid_map = {
            "vr1": {
                "id": REC1,
                "block_containers": {
                    "blocks": [{
                        "type": "text",
                        "data": _TruthyButEmptyStr(),
                        "index": 0,
                    }]
                },
            }
        }
        answer = f"See [1]({url})."
        with patch("app.utils.citations.get_enhanced_metadata", return_value={}):
            _, citations = normalize_citations_and_chunks_for_agent(
                answer, [], virtual_record_id_to_result=vrid_map
            )
        assert citations == []


class TestCodeBlockAndCodeGroupAreDistinguished:
    """`GroupType.CODE` and `BlockType.CODE` are both the string "code".

    A group's content is a `(summary, children)` pair; a block's is its source
    string. Keying off the label alone unpacked that string character by
    character -- `too many values to unpack (expected 2)` at answer-stream time.
    """

    def _leaf(self, index: int, text: str) -> dict:
        return {
            "block_type": GroupType.CODE.value,
            "content": text,
            "block_web_url": _url(REC1, index),
            "virtual_record_id": "vr1",
            "metadata": {"recordName": "runner.py", "virtualRecordId": "vr1",
                         "blockIndex": index},
        }

    def test_top_level_code_block_does_not_crash_the_normalizer(self):
        leaf = self._leaf(3, "def main():\n    return 1\n")
        answer = f"See [x]({_url(REC1, 3)})."
        # Would raise ValueError before the shape check.
        normalized, citations = normalize_citations_and_chunks(answer, [leaf], [], [])
        assert "[1]" in normalized
        assert len(citations) == 1

    def test_top_level_code_block_still_gets_its_citation(self):
        # Guarding without a leaf fallthrough would silently drop this instead.
        leaf = self._leaf(3, "def main():\n    return 1\n")
        _, citations = normalize_citations_and_chunks(
            f"See [x]({_url(REC1, 3)}).", [leaf], [], []
        )
        assert citations[0]["content"] == "def main():\n    return 1\n"

    def test_code_group_still_expands_to_its_children(self):
        child = self._leaf(9, "def run(self):\n    pass\n")
        group = {
            "block_type": GroupType.CODE.value,
            "content": ("", [child]),
            "block_web_url": _url(REC1, 8),
            "virtual_record_id": "vr1",
            "metadata": {"recordName": "runner.py", "virtualRecordId": "vr1",
                         "blockIndex": 8},
        }
        _, citations = normalize_citations_and_chunks(
            f"See [x]({_url(REC1, 9)}).", [group], [], []
        )
        assert len(citations) == 1
        assert citations[0]["content"] == "def run(self):\n    pass\n"

    def test_empty_code_group_contributes_nothing(self):
        group = {
            "block_type": GroupType.CODE.value,
            "content": ("", []),
            "block_web_url": _url(REC1, 8),
            "virtual_record_id": "vr1",
            "metadata": {"recordName": "runner.py", "virtualRecordId": "vr1",
                         "blockIndex": 8},
        }
        _, citations = normalize_citations_and_chunks(
            f"See [x]({_url(REC1, 8)}).", [group], [], []
        )
        assert citations == []


class TestDeadRefLinksWithNonNumericIds:
    """Models sometimes cite ``[source](ref<record id>)`` — a ref built from a
    UUID or hash rather than one the citation mapper minted.  Valid refs are
    always ``ref`` plus digits (``CitationRefMapper.get_or_create_ref``), so a
    link like this can never resolve and must not reach the user as a dead link.
    """

    DEAD = "ref444d5fad-0bf9-4daa-8c29-cc133ca4a3a6"
    # A UUID whose first segment is all digits: ``\bref\d+\b`` matches its
    # prefix, so the bare-ref wrapper must not rewrite it into a nested link.
    DEAD_DIGIT_PREFIX = "ref12345678-90ab-cdef-1234-567890abcdef"

    def test_strip_removes_uuid_ref_link(self) -> None:
        from app.utils.citations import _strip_unresolved_ref_citations
        text = f"a [source]({self.DEAD}) b"
        assert _strip_unresolved_ref_citations(text) == "a  b"

    def test_dead_uuid_ref_stripped_and_real_ref_kept(self) -> None:
        url = _url(REC1, 0)
        docs = [_make_doc(REC1, 0, "release notes", block_web_url=url)]
        answer = f"Shipped in May [source](ref1) and fixed later [source]({self.DEAD})."

        normalized, cites = normalize_citations_and_chunks(
            answer, docs, records=[], ref_to_url={"ref1": url},
        )

        assert f"[1]({url})" in normalized
        assert "ref444d5fad" not in normalized
        assert len(cites) == 1

    def test_dead_uuid_ref_stripped_when_it_is_the_only_citation(self) -> None:
        answer = f"Fixed later [source]({self.DEAD})."
        normalized, cites = normalize_citations_and_chunks(
            answer, [], records=[], ref_to_url={},
        )
        assert normalized == "Fixed later ."
        assert cites == []

    def test_dead_uuid_ref_stripped_on_agent_path(self) -> None:
        url = _url(REC1, 0)
        docs = [_make_doc(REC1, 0, "release notes", block_web_url=url)]
        answer = f"Shipped [source](ref1) and [source]({self.DEAD})."
        normalized, _ = normalize_citations_and_chunks_for_agent(
            answer, docs, records=[], ref_to_url={"ref1": url},
        )
        assert f"[1]({url})" in normalized
        assert "ref444d5fad" not in normalized

    def test_uuid_with_all_digit_first_segment_is_not_nested(self) -> None:
        answer = f"Fixed later [source]({self.DEAD_DIGIT_PREFIX})."
        normalized, _ = normalize_citations_and_chunks(
            answer, [], records=[], ref_to_url={},
        )
        assert normalized == "Fixed later ."

    def test_ordinary_relative_link_starting_with_ref_is_kept(self) -> None:
        url = _url(REC1, 0)
        docs = [_make_doc(REC1, 0, "policy", block_web_url=url)]
        answer = "See [Refund policy](refund-policy) and [source](ref1)."
        normalized, _ = normalize_citations_and_chunks(
            answer, docs, records=[], ref_to_url={"ref1": url},
        )
        assert "[Refund policy](refund-policy)" in normalized
        assert f"[1]({url})" in normalized

    def test_wrapped_dead_uuid_ref_is_unwrapped_then_stripped(self) -> None:
        for answer in (
            f"Fixed later [source]([{self.DEAD}]).",
            f"Fixed later [source](<{self.DEAD}>).",
            f"Fixed later [source]([source]({self.DEAD})).",
            f"Fixed later [[source]({self.DEAD})].",
            f"Fixed later [source]([{self.DEAD_DIGIT_PREFIX}]).",
        ):
            normalized, _ = normalize_citations_and_chunks(answer, [], records=[], ref_to_url={})
            assert normalized == "Fixed later .", answer

    def test_dead_uuid_ref_in_a_list_with_a_real_ref(self) -> None:
        url = _url(REC1, 0)
        docs = [_make_doc(REC1, 0, "release notes", block_web_url=url)]
        for answer in (
            f"Shipped [source](ref1, {self.DEAD}).",
            f"Shipped [source]([source](ref1), [source]({self.DEAD})).",
        ):
            normalized, cites = normalize_citations_and_chunks(
                answer, docs, records=[], ref_to_url={"ref1": url},
            )
            assert normalized == f"Shipped [1]({url}) .", answer
            assert len(cites) == 1


class TestDescriptiveLinkTextIsKept:
    """A model that writes a title as link text ("In the [Velora renewal](ref1), …")
    must not lose those words when the link becomes a numbered badge."""

    U1 = _url(REC1, 0)
    U2 = _url(REC2, 3)
    DOCS = [
        _make_doc(REC1, 0, "discount cap 15%", block_web_url=_url(REC1, 0)),
        _make_doc(REC2, 3, "security review", block_web_url=_url(REC2, 3)),
    ]
    REFS = {"ref1": _url(REC1, 0), "ref2": _url(REC2, 3)}
    NORMALIZERS = [normalize_citations_and_chunks, normalize_citations_and_chunks_for_agent]

    def _normalize(self, normalizer, answer: str) -> str:
        text, _ = normalizer(answer, self.DOCS, records=[], ref_to_url=self.REFS)
        return text

    @pytest.mark.parametrize("normalizer", NORMALIZERS)
    def test_title_link_keeps_its_text_before_the_badge(self, normalizer) -> None:
        out = self._normalize(normalizer, "In the [Velora AI Solutions opportunity](ref1), the cap is 15%.")
        assert out == f"In the Velora AI Solutions opportunity [1]({self.U1}), the cap is 15%."

    @pytest.mark.parametrize("normalizer", NORMALIZERS)
    @pytest.mark.parametrize("label", ["source", "Sources", "1", "ref", "ref 2", "Source #3", "1, 2", "", " "])
    def test_generic_label_becomes_only_the_badge(self, normalizer, label) -> None:
        out = self._normalize(normalizer, f"The cap is 15% [{label}](ref1).")
        assert out == f"The cap is 15% [1]({self.U1})."

    @pytest.mark.parametrize("normalizer", NORMALIZERS)
    @pytest.mark.parametrize("label", [
        "ref1", "https://ref1.xyz", _url(REC1, 0), "<http://app.example.com/record/x>",
        "444d5fad-0bf9-4daa-8c29-cc133ca4a3a6", "`65f1c0de9a1b2c3d4e5f6a7b`",
    ])
    def test_link_text_that_restates_the_target_is_dropped(self, normalizer, label) -> None:
        out = self._normalize(normalizer, f"The cap is 15% [{label}](ref1).")
        assert out == f"The cap is 15% [1]({self.U1})."

    @pytest.mark.parametrize("normalizer", NORMALIZERS)
    @pytest.mark.parametrize("figure", ["527", "2024", "1,250", "12,500,000"])
    def test_a_figure_written_as_link_text_stays_in_the_answer(self, normalizer, figure) -> None:
        out = self._normalize(normalizer, f"The team closed [{figure}](ref1) tickets.")
        assert out == f"The team closed {figure} [1]({self.U1}) tickets."
        assert self._normalize(normalizer, out) == out
        assert self._normalize(normalizer, f"The team closed [{figure}](ref9) tickets.") == f"The team closed {figure} tickets."

    @pytest.mark.parametrize("normalizer", NORMALIZERS)
    def test_beside_a_name_for_the_same_source_a_figure_goes(self, normalizer) -> None:
        for links in ("[527](ref1) [Pricing review](ref1)", "[Pricing review](ref1) [527](ref1)"):
            assert self._normalize(normalizer, f"See {links}.") == f"See Pricing review [1]({self.U1})."
        text, _ = normalizer("See [124](ref124) [the policy](ref124).", self.DOCS, records=[], ref_to_url={"ref124": self.U1})
        assert text == f"See the policy [1]({self.U1})."

    @pytest.mark.parametrize("normalizer", NORMALIZERS)
    def test_a_long_number_that_is_the_sources_own_is_a_label(self, normalizer) -> None:
        text, _ = normalizer("The cap is 15% [124](ref124).", self.DOCS, records=[], ref_to_url={"ref124": self.U1})
        assert text == f"The cap is 15% [1]({self.U1})."
        assert self._normalize(normalizer, "The cap is 15% [124](ref124).") == "The cap is 15% ."
        # An id that only begins with those digits is another source's.
        invented = "Revenue in [2024](ref2024abcd-0bf9-4daa-8c29-cc133ca4a3a6) grew."
        assert self._normalize(normalizer, invented) == "Revenue in 2024 grew."

    @pytest.mark.parametrize("normalizer", NORMALIZERS)
    def test_beside_a_word_for_the_same_source_a_figure_stays(self, normalizer) -> None:
        for links in ("[source](ref1) [527](ref1)", "[527](ref1) [source](ref1)"):
            assert self._normalize(normalizer, f"Closed {links}.") == f"Closed 527 [1]({self.U1})."
        for links in ("[source](ref124) [124](ref124)", "[124](ref124) [source](ref124)"):
            text, _ = normalizer(f"See {links}.", self.DOCS, records=[], ref_to_url={"ref124": self.U1})
            assert text == f"See [1]({self.U1})."

    @pytest.mark.parametrize("normalizer", NORMALIZERS)
    @pytest.mark.parametrize("group", ["ref124,ref125", "ref125, ref124", "[ref124, ref125]", "(ref125,ref124)"])
    def test_the_number_of_any_source_of_a_group_is_a_label(self, normalizer, group) -> None:
        refs = {"ref124": self.U1, "ref125": self.U2}
        for number in ("124", "125"):
            text, _ = normalizer(f"Fact [{number}]({group}).", self.DOCS, records=[], ref_to_url=refs)
            assert not re.search(r"\b12[45]\b", re.sub(r"\([^)]*\)", "", text)), text
        text, _ = normalizer(f"Closed [527]({group}) tickets.", self.DOCS, records=[], ref_to_url=refs)
        assert text.startswith("Closed 527 [") and text.count("527") == 1

    @pytest.mark.parametrize("normalizer", NORMALIZERS)
    def test_several_links_in_one_sentence(self, normalizer) -> None:
        out = self._normalize(
            normalizer,
            "Both the [Velora renewal](ref2) and the [pricing review](ref1) cap it [source](ref1).",
        )
        assert out == (
            f"Both the Velora renewal [1]({self.U2}) and the pricing review [2]({self.U1})"
            f" cap it [2]({self.U1})."
        )

    @pytest.mark.parametrize("normalizer", NORMALIZERS)
    def test_same_target_gets_the_same_number(self, normalizer) -> None:
        out = self._normalize(normalizer, "The [pricing review](ref1) says 15%; the [pricing review](ref1) also caps it.")
        assert out == (
            f"The pricing review [1]({self.U1}) says 15%; the pricing review [1]({self.U1}) also caps it."
        )

    @pytest.mark.parametrize("normalizer", NORMALIZERS)
    def test_text_already_written_before_the_link_is_not_repeated(self, normalizer) -> None:
        out = self._normalize(normalizer, "The pricing review [Pricing Review](ref1) caps it.")
        assert out == f"The pricing review [1]({self.U1}) caps it."

    @pytest.mark.parametrize("normalizer", NORMALIZERS)
    def test_text_is_not_dropped_for_a_partial_word_match(self, normalizer) -> None:
        out = self._normalize(normalizer, "An opinion [ion](ref1) here.")
        assert out == f"An opinion ion [1]({self.U1}) here."

    @pytest.mark.parametrize("normalizer", NORMALIZERS)
    def test_one_link_to_several_refs_writes_the_text_once(self, normalizer) -> None:
        out = self._normalize(normalizer, "Per the [pricing review](ref1, ref2), 15%.")
        assert out == f"Per the pricing review [1]({self.U1}) [2]({self.U2}), 15%."

    @pytest.mark.parametrize("normalizer", NORMALIZERS)
    def test_dead_ref_keeps_descriptive_text_and_drops_a_label(self, normalizer) -> None:
        out = self._normalize(normalizer, "In the [Q2 forecast](ref99), it held [source](ref98). Cap 15% [source](ref1).")
        assert out == f"In the Q2 forecast, it held . Cap 15% [1]({self.U1})."

    @pytest.mark.parametrize("normalizer", NORMALIZERS)
    def test_dead_web_ref_keeps_a_url_written_as_its_text(self, normalizer) -> None:
        out = self._normalize(normalizer, "See [https://docs.vendor.com/pricing](https://ref99.xyz). Cap 15% [source](ref1).")
        assert out == f"See https://docs.vendor.com/pricing. Cap 15% [1]({self.U1})."

    @pytest.mark.parametrize("normalizer", NORMALIZERS)
    @pytest.mark.parametrize("links", [
        "[https://docs.vendor.com/pricing](https://ref99.xyz) [Pricing review](https://ref99.xyz)",
        "[Pricing review](https://ref99.xyz) [https://docs.vendor.com/pricing](https://ref99.xyz)",
    ])
    def test_dead_web_ref_keeps_a_url_text_over_a_title_on_the_same_target(self, normalizer, links) -> None:
        out = self._normalize(normalizer, f"See {links}. Cap 15% [source](ref1).")
        assert out == f"See https://docs.vendor.com/pricing. Cap 15% [1]({self.U1})."

    @pytest.mark.parametrize("normalizer", NORMALIZERS)
    @pytest.mark.parametrize("links", [
        "[Pricing review](https://ref99.xyz) [https://ref99.xyz](https://ref99.xyz)",
        "[Pricing review](ref99) [https://ref99.xyz](ref99)",
        "[https://ref99.xyz](https://ref99.xyz) [Pricing review](https://ref99.xyz)",
    ])
    def test_dead_ref_keeps_a_title_over_a_ref_token_written_as_a_url(self, normalizer, links) -> None:
        out = self._normalize(normalizer, f"See {links}. Cap 15% [source](ref1).")
        assert out == f"See Pricing review. Cap 15% [1]({self.U1})."

    @pytest.mark.parametrize("normalizer", NORMALIZERS)
    @pytest.mark.parametrize("label", ["ref99", "https://ref99.xyz", "444d5fad-0bf9-4daa-8c29-cc133ca4a3a6"])
    def test_dead_ref_drops_a_ref_or_id_written_as_its_text(self, normalizer, label) -> None:
        out = self._normalize(normalizer, f"It held [{label}](https://ref99.xyz). Cap 15% [source](ref1).")
        assert out == f"It held . Cap 15% [1]({self.U1})."

    @pytest.mark.parametrize("normalizer", NORMALIZERS)
    def test_dead_ref_text_already_written_before_the_link_is_not_repeated(self, normalizer) -> None:
        out = self._normalize(normalizer, "The Q2 forecast [Q2 forecast](ref99) slipped. Cap 15% [source](ref1).")
        assert out == f"The Q2 forecast  slipped. Cap 15% [1]({self.U1})."

    @pytest.mark.parametrize("normalizer", NORMALIZERS)
    @pytest.mark.parametrize("first,second", [("ref98", "https://ref99.xyz"), ("https://ref99.xyz", "ref98")])
    def test_two_dead_links_of_either_shape_write_their_text_once(self, normalizer, first, second) -> None:
        out = self._normalize(normalizer, f"See [Q2 forecast]({first}) [Q2 forecast]({second}). Cap 15% [source](ref1).")
        assert out == f"See Q2 forecast . Cap 15% [1]({self.U1})."

    @pytest.mark.parametrize("normalizer", NORMALIZERS)
    @pytest.mark.parametrize("dead", ["ref99", "https://ref99.xyz", "ref444d5fad-0bf9-4daa-8c29-cc133ca4a3a6"])
    def test_a_dead_link_before_a_live_one_with_the_same_text_writes_it_once(self, normalizer, dead) -> None:
        out = self._normalize(normalizer, f"See [Q2 forecast]({dead}) [Q2 forecast](ref1).")
        assert out == f"See Q2 forecast [1]({self.U1})."

    @pytest.mark.parametrize("normalizer", NORMALIZERS)
    def test_text_of_a_plain_link_just_before_is_not_repeated(self, normalizer) -> None:
        out = self._normalize(normalizer, "See the [Q2 forecast](https://example.com/q2) [Q2 forecast](ref1).")
        assert out == f"See the [Q2 forecast](https://example.com/q2) [1]({self.U1})."

    @pytest.mark.parametrize("normalizer", NORMALIZERS)
    def test_a_label_and_a_title_on_the_same_target_keep_the_title(self, normalizer) -> None:
        out = self._normalize(normalizer, "The cap is 15% [source](ref1) [Pricing review](ref1).")
        assert out == f"The cap is 15% Pricing review [1]({self.U1})."

    def test_streamed_prefixes_only_ever_grow(self) -> None:
        """The streaming path emits ``normalized[prev_len:]`` per chunk, so the
        normalized text of a prefix must be a prefix of the next one."""
        answer = (
            "In the [Velora renewal](ref2), the [pricing review](ref1) caps it at 15% [source](ref1); "
            "the pricing review [pricing review](ref1) also names an owner."
        )
        cuts = [m.end() for m in re.finditer(r"\)", answer)] + [len(answer)]
        previous = ""
        for cut in cuts:
            current = self._normalize(normalize_citations_and_chunks, answer[:cut])
            assert current.startswith(previous)
            previous = current
        assert "Velora renewal [1]" in previous and "pricing review [2]" in previous


class TestLooselyWrittenRefLinksKeepTheirCitation:
    """A citation link whose target is a ref written loosely was left as a link no pass read, so the answer
    showed its text and the claim lost its citation."""

    U1 = _url(REC1, 0)
    DOCS = [_make_doc(REC1, 0, "canone 1.850,00", block_web_url=_url(REC1, 0))]
    REFS = {"ref1": _url(REC1, 0)}

    @pytest.mark.parametrize("normalizer", [normalize_citations_and_chunks, normalize_citations_and_chunks_for_agent])
    @pytest.mark.parametrize("target", [
        "ref1", "ref 1", "REF1", "Ref 1", "#ref1", "ref_1", "ref-1", "ref:1", " ref1 ", "<ref1>",
        "ref1.xyz", "https://ref1.xyz", "Citation ID: ref1", "Citation ID ref1",
    ])
    def test_the_claim_keeps_its_citation(self, normalizer, target) -> None:
        text, cites = normalizer(f"Il canone è € 1.850,00 [fonte]({target}).", self.DOCS, records=[], ref_to_url=self.REFS)
        assert text == f"Il canone è € 1.850,00 [1]({self.U1}).", target
        assert len(cites) == 1

    @pytest.mark.parametrize("target", ["https://example.com/ref1", "ref1.html", "refunds", "#ref-section", "ref2024-notes"])
    def test_an_ordinary_link_stays_a_link(self, target) -> None:
        answer = f"See [the terms]({target}) first."
        text, cites = normalize_citations_and_chunks(answer, self.DOCS, records=[], ref_to_url=self.REFS)
        assert text == answer
        assert cites == []

    def test_a_long_run_of_spaces_after_citation_id_is_rejected_quickly(self) -> None:
        answer = "[x](Citation ID" + " " * 20000 + "x)"
        # The same length with a colon was linear before the fix too: the bound is relative to it, not to a host.
        control = "[x](Citation ID:" + " " * 20000 + "x)"
        with thread_cpu() as base:
            assert normalize_malformed_citations(control) == control
        with thread_cpu() as cpu:
            assert normalize_malformed_citations(answer) == answer
        assert cpu.seconds < 10 * base.seconds + 0.05

    @pytest.mark.parametrize("label", ["fonte", "Fonti", "fuente", "Quelle", "zdroj", "स्रोत", "출처", "来源", "出處"])
    def test_source_in_another_language_is_a_label(self, label) -> None:
        text, _ = normalize_citations_and_chunks(f"Cap 15% [{label}](ref1).", self.DOCS, records=[], ref_to_url=self.REFS)
        assert text == f"Cap 15% [1]({self.U1})."


class TestMintedWebPageWithoutRecordKeepsItsLink:
    """A web page the model cites by the ref a tool gave it, with no web record to make the citation of (an
    earlier request's result, a sub-agent's, a fetched block with no text, a record cut down), was dropped: its text
    stayed as a placeholder with no link."""

    REF = "ref7"
    PAGE = "https://www.who.int/news/malaria#:~:text=610%2C000"

    @pytest.mark.parametrize("normalizer", [normalize_citations_and_chunks, normalize_citations_and_chunks_for_agent])
    @pytest.mark.parametrize("web_records", [[], [{"url": "https://www.who.int/news/malaria#:~:text=610%2C000", "content": ""}]])
    @pytest.mark.parametrize("target", [REF, f"https://{REF}.xyz"])
    def test_the_citation_links_the_page(self, normalizer, web_records, target) -> None:
        text, cites = normalizer(
            f"Deaths were 610,000 [source]({target}).", [], records=[], ref_to_url={self.REF: self.PAGE},
            web_records=web_records,
        )
        assert text == f"Deaths were 610,000 [1]({self.PAGE})."
        assert len(cites) == 1
        assert cites[0]["citationType"] == "web|url"
        assert cites[0]["metadata"]["webUrl"] == self.PAGE
        assert cites[0]["metadata"]["recordName"] == "who.int"

    def test_a_record_page_ref_is_not_taken_for_a_web_page(self) -> None:
        dead_record = _url("rec-gone", 0)
        text, cites = normalize_citations_and_chunks(
            f"Cap [source]({self.REF}).", [], records=[], ref_to_url={self.REF: dead_record},
        )
        assert cites == [] and "record" not in text

    CATALOG = "https://catalog.example/record/42"
    # The origin the turn's record links were built with: a record's own, as the retrieval set it.
    APP_RECORDS = {"vr-1": {"id": "rec-other", "frontend_url": "https://app.example.com"}}

    def _cite(self, refs, records=(), vmap=None) -> tuple[str, list]:
        return normalize_citations_and_chunks(
            f"Cap [source]({self.REF}).", [], records=list(records), ref_to_url=refs,
            virtual_record_id_to_result=vmap,
        )

    @pytest.mark.parametrize("origin_from", ["record", "block preview"])
    def test_a_record_path_on_another_site_is_a_web_page(self, monkeypatch, origin_from) -> None:
        monkeypatch.delenv("FRONTEND_PUBLIC_URL", raising=False)
        refs = {self.REF: self.CATALOG}
        if origin_from == "block preview":
            refs["ref8"] = _url("rec-other", 0)
        _, cites = self._cite(refs, vmap=self.APP_RECORDS if origin_from == "record" else None)
        assert [c["metadata"]["webUrl"] for c in cites] == [self.CATALOG]

    def test_a_preview_shaped_path_without_a_block_index_names_no_app_origin(self) -> None:
        refs = {self.REF: self.CATALOG, "ref8": "https://catalog.example/record/42/preview"}
        _, cites = self._cite(refs, vmap=self.APP_RECORDS)
        assert [c["metadata"]["webUrl"] for c in cites] == [self.CATALOG]

    @pytest.mark.parametrize("landing", ["https://app.example.com/record/rec-gone", "https://app.example.com:443/record/rec-gone"])
    def test_a_record_landing_page_on_the_apps_origin_is_still_a_record(self, landing) -> None:
        refs = {self.REF: landing, "ref8": _url("rec-other", 0, base="https://app.example.com")}
        text, cites = self._cite(refs, vmap=self.APP_RECORDS)
        assert cites == [] and "record" not in text

    def test_a_record_the_turn_holds_is_cited_as_that_record_before_any_web_page(self) -> None:
        record = {
            "id": REC1, "record_name": "Named Record", "semantic_metadata": {"summary": "Summary line"},
            "block_containers": {"blocks": [], "block_groups": []},
        }
        refs = {self.REF: f"https://catalog.example/record/{REC1}", "ref8": _url("rec-other", 0)}
        _, cites = self._cite(refs, records=[record])
        assert [c["content"] for c in cites] == ["Summary line"]

    def test_an_invented_ref_is_still_dropped(self) -> None:
        text, cites = normalize_citations_and_chunks(
            "Deaths were 610,000 [source](https://ref9.xyz).", [], records=[],
            ref_to_url={self.REF: self.PAGE},
        )
        assert text == "Deaths were 610,000 ." and cites == []


# ---------------------------------------------------------------------------
# _badge_url: citation badges written into the answer
# ---------------------------------------------------------------------------
_WIKI = "https://en.wikipedia.org/wiki/Python_(programming_language)#:~:text=a"


class TestBadgeUrl:
    def test_encodes_parentheses(self) -> None:
        assert _badge_url(_WIKI) == "https://en.wikipedia.org/wiki/Python_%28programming_language%29#:~:text=a"

    def test_encodes_nested_parentheses(self) -> None:
        assert _badge_url("https://x.test/wiki/A_(b_(c))") == "https://x.test/wiki/A_%28b_%28c%29%29"

    def test_leaves_other_urls_unchanged(self) -> None:
        for url in ("https://x.test/page#:~:text=Q3%20results", "/record/abc-123/preview#blockIndex=4"):
            assert _badge_url(url) == url

    def test_renumbered_badge_for_a_parenthesised_url_has_no_raw_parens(self) -> None:
        text = "Python 3.0 shipped in 2008 [source](ref1)."
        matches = list(re.finditer(_MD_LINK_PATTERN, text))
        result = _renumber_citation_links(text, matches, {_WIKI: 1}, ref_to_url={"ref1": _WIKI})
        assert result == (
            "Python 3.0 shipped in 2008 "
            "[1](https://en.wikipedia.org/wiki/Python_%28programming_language%29#:~:text=a)."
        )


# The patterns as they were before their scans were bounded, kept as the reference
# for what must not change.
_LEGACY_LABEL_RE = re.compile(
    r'^\s*(?:(?:sources?|src|refs?|references?|links?|citations?|cite)\s*#?\s*\d*'
    r'|\[?\^?\d+\]?(?:\s*[,;]\s*\d+)*)?\s*$',
    re.IGNORECASE,
)
_LEGACY_LINK_PATTERNS = {
    "_MD_LINK_PATTERN": r'\[([^\]]*?)\]\((ref\d+|https?://[^)]+)\)',
    "_ANY_MD_LINK": r'\[[^\]]*?\]\([^)\n]*\)',
    "_CITED_LINK_START_RE": r'(\[*)\[[^\[\]\n]*\]\(',
    "_UNRESOLVED_REF_LINK_RE": r'\[([^\]]*?)\]\(' + citations_mod._REF_TOKEN + r'\)',
    "_TRAILING_PAREN_URL_RE": (
        r'(\[[^\]]+\]\((ref\d+|https?://[^)]+)\))\s*\((https?://[^\s)]+|ref\d+)\)'
    ),
    "_CONSECUTIVE_MD_LINKS_RE": (
        r'(\[[^\]]+\]\((ref\d+|https?://[^)]+)\))(\s*)(\[[^\]]+\]\((ref\d+|https?://[^)]+)\))'
    ),
    "_MULTI_REF_IN_LINK_RE": (
        r'\[([^\]]*?)\]\(((?:ref\d+|https?://[^\s,)]+)(?:(?:\s*,\s*|\s+)(?:ref\d+|https?://[^\s,)]+))+)\)'
    ),
}
_SCAN_LIMIT = 50_000


class TestCitationScansAreBounded:
    """Answers carry model output, so no shape of link text may make normalizing it superlinear."""

    @pytest.mark.parametrize("make", [
        pytest.param(lambda n: "[" + " " * n + "x](ref1)", id="spaces-in-label"),
        pytest.param(lambda n: "[source" + " " * n + "x](ref1)", id="spaces-after-label-word"),
        pytest.param(lambda n: "[ref" + " " * (n // 2) + "#" + " " * (n // 2) + "x](ref1)", id="spaces-around-hash"),
        pytest.param(lambda n: "[" + "\t" * n + "x](ref1)", id="tabs-in-label"),
        pytest.param(lambda n: "[" * n, id="open-brackets"),
        pytest.param(lambda n: "[" * n + "](", id="open-brackets-then-target"),
        pytest.param(lambda n: "[ref" * (n // 4), id="open-bracketed-refs"),
        pytest.param(lambda n: "[a](" * (n // 4), id="unclosed-link-targets"),
        pytest.param(lambda n: "[a](https://b " * (n // 14), id="unclosed-url-targets"),
        pytest.param(lambda n: "[a](https://b" * (n // 13), id="unclosed-url-list-targets"),
    ])
    def test_normalizing_time_grows_linearly(self, make) -> None:
        """Sixteen times the text takes about 16x the CPU if linear and 256x if quadratic.

        The work is in the regex engine, which reports no counts (the Python bytecode a call runs is
        the same at both sizes), so this stays a ratio of times. It is CPU time of this thread, the
        best of five, with the bound at 64x: four times above linear and four below quadratic. Four
        times the text against an 8x bound left only twice the linear ratio, which a loaded runner can
        cross.
        """
        def best_cpu(text: str) -> float:
            times = []
            for _ in range(5):
                started = time.thread_time()
                citations_mod.normalize_citations_and_chunks(text, [])
                times.append(time.thread_time() - started)
            return min(times)

        assert best_cpu(make(_SCAN_LIMIT)) < 64 * max(best_cpu(make(_SCAN_LIMIT // 16)), 0.001)

    @pytest.mark.parametrize("seed", range(4))
    def test_label_check_accepts_what_it_always_did(self, seed: int) -> None:
        tokens = [
            " ", "  ", "\t", "\n", " ", " ", "\x1c", "#", "1", "23", ",", ";", ", ", "source", "Sources",
            "REF", "refs", "link", "links", "citation", "Citations", "x", "s", "ref1", "-", ".", "(", "]", "é", "١",
            "src", "cite", "Reference", "references", "[", "^", "[^",
        ]
        rng = random.Random(seed)
        for _ in range(20_000):
            text = "".join(rng.choice(tokens) for _ in range(rng.randint(0, 8)))
            assert bool(citations_mod._CITATION_LABEL_RE.fullmatch(text.strip())) == bool(_LEGACY_LABEL_RE.match(text)), repr(text)

    @pytest.mark.parametrize("name", sorted(_LEGACY_LINK_PATTERNS))
    @pytest.mark.parametrize("seed", range(3))
    def test_link_patterns_match_what_they_always_did(self, name: str, seed: int) -> None:
        tokens = [
            "[", "[", "]", "](", ")", "(", " ", "\n", ",", "source", "Title", "ref1", "ref2", "https://a.io/b",
            "https://ref3.xyz", "ref444d5fad-0bf9-4daa-8c29-cc133ca4a3a6", "1", "x",
        ]
        current = getattr(citations_mod, name)
        current = re.compile(current) if isinstance(current, str) else current
        legacy = re.compile(_LEGACY_LINK_PATTERNS[name])
        rng = random.Random(seed)
        for _ in range(8_000):
            # Too few tokens to put more "[" inside a link than these scans allow.
            text = "".join(rng.choice(tokens) for _ in range(rng.randint(0, 9)))
            found = [(m.span(), m.groups()) for m in current.finditer(text)]
            assert found == [(m.span(), m.groups()) for m in legacy.finditer(text)], repr(text)

    def test_a_long_citation_title_is_still_a_citation(self) -> None:
        title = "A very long document title " * 500
        out = citations_mod._strip_unresolved_ref_citations(f"See [{title}](ref1).")
        assert out == f"See {title.strip()}."
