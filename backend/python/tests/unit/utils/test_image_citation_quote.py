"""A citation of an image block quotes the words a vision model read off the image.

Scanned pages, slide screenshots and posters reach the index as image blocks whose
text is in ``image_metadata.description``. Their citations used to quote the literal
"image", so a reader could not check what the answer relied on.
"""

from app.models.blocks import BlockType
from app.utils.chat_helpers import get_enhanced_metadata
from app.utils.citations import (
    _resolve_fragment_content,
    normalize_citations_and_chunks,
    normalize_citations_and_chunks_for_agent,
)

BASE = "http://app.example.com"
REC = "rec-img-1"
READ_TEXT = "Batch KX-4471 expires 2027-03-14"
# Decodes to a real PNG; is_base64_image() rejects placeholder payloads.
PNG_URI = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _url(block_index: int) -> str:
    return f"{BASE}/record/{REC}/preview#blockIndex={block_index}"


def _image_block(index: int = 0, description: str | None = READ_TEXT) -> dict:
    block = {"id": f"b{index}", "index": index, "type": BlockType.IMAGE.value, "data": {"uri": PNG_URI}}
    if description is not None:
        block["image_metadata"] = {"description": description}
    return block


def _record(*blocks: dict) -> dict:
    return {
        "id": REC,
        "virtual_record_id": "vr-img-1",
        "record_name": "scan.tiff",
        "mime_type": "image/tiff",
        "block_containers": {"blocks": list(blocks), "block_groups": []},
    }


class TestEnhancedMetadata:
    def test_image_block_quotes_its_read_text(self) -> None:
        meta = get_enhanced_metadata(_record(_image_block()), _image_block(), {})
        assert meta["blockText"] == READ_TEXT

    def test_image_block_without_text_keeps_the_placeholder(self) -> None:
        block = _image_block(description=None)
        assert get_enhanced_metadata(_record(block), block, {})["blockText"] == "image"

    def test_image_block_with_text_but_no_pixels(self) -> None:
        # A search-sourced image block carries its text in data, not the URI.
        block = {"index": 0, "type": BlockType.IMAGE.value, "data": {"uri": None, "description": READ_TEXT}}
        assert get_enhanced_metadata(_record(block), block, {})["blockText"] == READ_TEXT


class TestChatCitations:
    def test_record_path_quotes_read_text(self) -> None:
        record = _record(_image_block())
        answer = f"It expires in March 2027 [1]({_url(0)})."
        _, citations = normalize_citations_and_chunks(answer, [], records=[record])
        assert citations[0]["content"] == READ_TEXT
        assert citations[0]["metadata"]["blockText"] == READ_TEXT

    def test_record_path_without_text_still_says_image(self) -> None:
        record = _record(_image_block(description=None))
        _, citations = normalize_citations_and_chunks(f"See [1]({_url(0)}).", [], records=[record])
        assert citations[0]["content"] == "Image"

    def test_search_result_path_quotes_read_text(self) -> None:
        # A multimodal answer sends the pixels as the result's content and keeps the text beside them.
        doc = {
            "virtual_record_id": "vr-img-1",
            "block_index": 0,
            "block_type": BlockType.IMAGE.value,
            "content": PNG_URI,
            "image_description": READ_TEXT,
            "block_web_url": _url(0),
            "metadata": {"recordId": REC, "recordName": "scan.tiff", "blockText": READ_TEXT},
        }
        _, citations = normalize_citations_and_chunks(f"See [1]({_url(0)}).", [doc])
        assert citations[0]["content"] == READ_TEXT


class TestAgentCitations:
    def test_record_path_quotes_read_text(self) -> None:
        record = _record(_image_block())
        _, citations = normalize_citations_and_chunks_for_agent(
            f"See [1]({_url(0)}).", [], records=[record],
        )
        assert citations[0]["content"] == READ_TEXT

    def test_search_result_path_quotes_read_text(self) -> None:
        doc = {
            "virtual_record_id": "vr-img-1",
            "block_index": 0,
            "block_type": BlockType.IMAGE.value,
            "content": PNG_URI,
            "block_web_url": _url(0),
            "metadata": {"recordId": REC, "recordName": "scan.tiff", "blockText": READ_TEXT},
        }
        _, citations = normalize_citations_and_chunks_for_agent(f"See [1]({_url(0)}).", [doc])
        assert citations[0]["content"] == READ_TEXT


def test_fragment_container_quotes_inline_image_text() -> None:
    container = {"index": 0, "type": BlockType.TEXT.value, "data": ""}
    image = {**_image_block(index=1), "parent_block_index": 0}
    display, fragment = _resolve_fragment_content([container, image], 0)
    assert display == READ_TEXT
    # The page's own text is what a #:~:text= link can find; read text is not on the page.
    assert fragment == ""
