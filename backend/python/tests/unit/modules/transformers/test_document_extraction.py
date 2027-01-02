"""Unit tests for app.modules.transformers.document_extraction.

Covers:
- _downscale_base64_image
- _prepare_content (via DocumentExtraction instance)
"""

from __future__ import annotations

import base64
import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.blocks import Block, BlockType, DataFormat, SemanticMetadata

if TYPE_CHECKING:
    from app.modules.transformers.document_extraction import DocumentExtraction


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_text_block(text, index=0) -> Block:
    return Block(
        type=BlockType.TEXT,
        format=DataFormat.TXT,
        data=text,
        index=index,
    )


def _make_image_block(uri, fmt=DataFormat.BASE64, index=0) -> Block:
    return Block(
        type=BlockType.IMAGE,
        format=fmt,
        data={"uri": uri},
        index=index,
    )


def _make_table_row_block(data, index=0) -> Block:
    return Block(
        type=BlockType.TABLE_ROW,
        format=DataFormat.TXT,
        data=data,
        index=index,
    )


def _build_extractor() -> DocumentExtraction:
    """Build a DocumentExtraction instance with mocked dependencies."""
    from app.modules.transformers.document_extraction import DocumentExtraction

    logger = logging.getLogger("test-doc-extraction")
    graph_provider = MagicMock()
    config_service = MagicMock()
    return DocumentExtraction(logger, graph_provider, config_service)


def _call_downscale(data_uri, max_dim=2000) -> str | None:
    from app.modules.transformers.document_extraction import (
        _downscale_base64_image,
    )
    return _downscale_base64_image(data_uri, max_dim)


# =========================================================================
# _downscale_base64_image
# =========================================================================
class TestDownscaleBase64Image:
    """Tests for the module-level _downscale_base64_image function."""

    def test_pillow_not_installed_returns_none(self) -> None:
        """When PIL cannot be imported, the function returns None."""
        import builtins
        real_import = builtins.__import__

        def _blocked_import(name, *args, **kwargs) -> object:
            if name == "PIL" or name.startswith("PIL."):
                raise ImportError("mocked: no PIL")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=_blocked_import):
            result = _call_downscale("data:image/png;base64,AAAA")

        assert result is None

    def test_small_image_returned_unchanged(self) -> None:
        """An image that fits within max_dim is returned as-is."""
        fake_img = MagicMock()
        fake_img.size = (100, 200)

        with patch("PIL.Image.open", return_value=fake_img):
            raw_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 20
            b64 = base64.b64encode(raw_bytes).decode()
            uri = f"data:image/png;base64,{b64}"

            result = _call_downscale(uri, max_dim=2000)

        assert result == uri

    def test_large_image_gets_resized(self) -> None:
        """An image exceeding max_dim is downscaled."""
        fake_img = MagicMock()
        fake_img.size = (4000, 3000)
        fake_img.mode = "RGB"

        resized_img = MagicMock()
        fake_img.resize.return_value = resized_img

        def mock_save(buffer, *args, **kwargs) -> None:
            buffer.write(b"resized-data")

        resized_img.save = mock_save

        with patch("PIL.Image.open", return_value=fake_img), \
             patch("PIL.Image.LANCZOS", 1):
            raw_bytes = b"\x89PNG" + b"\x00" * 20
            b64 = base64.b64encode(raw_bytes).decode()
            uri = f"data:image/png;base64,{b64}"

            result = _call_downscale(uri, max_dim=2000)

        assert result is not None
        assert result.startswith("data:image/png;base64,")
        assert result != uri

    def test_jpeg_rgba_converted_to_rgb(self) -> None:
        """JPEG images with RGBA mode must be converted to RGB before save."""
        fake_img = MagicMock()
        fake_img.size = (5000, 3000)
        fake_img.mode = "RGBA"

        converted_img = MagicMock()
        converted_img.size = (5000, 3000)
        fake_img.convert.return_value = converted_img

        resized_img = MagicMock()
        converted_img.resize.return_value = resized_img

        def mock_save(buffer, *args, **kwargs) -> None:
            assert kwargs.get("format") == "JPEG"
            assert kwargs.get("quality") == 85
            buffer.write(b"jpeg-data")

        resized_img.save = mock_save

        with patch("PIL.Image.open", return_value=fake_img), \
             patch("PIL.Image.LANCZOS", 1):
            raw = b"\xff\xd8\xff" + b"\x00" * 20
            b64 = base64.b64encode(raw).decode()
            uri = f"data:image/jpeg;base64,{b64}"

            result = _call_downscale(uri, max_dim=2000)

        fake_img.convert.assert_called_once_with("RGB")
        assert result is not None
        assert result.startswith("data:image/jpeg;base64,")

    def test_jpeg_palette_mode_converted(self) -> None:
        """JPEG images with P (palette) mode must be converted to RGB."""
        fake_img = MagicMock()
        fake_img.size = (3000, 3000)
        fake_img.mode = "P"

        converted_img = MagicMock()
        fake_img.convert.return_value = converted_img
        resized_img = MagicMock()
        converted_img.resize.return_value = resized_img

        def mock_save(buffer, *args, **kwargs) -> None:
            buffer.write(b"data")

        resized_img.save = mock_save

        with patch("PIL.Image.open", return_value=fake_img), \
             patch("PIL.Image.LANCZOS", 1):
            raw = b"\xff\xd8\xff" + b"\x00" * 20
            b64 = base64.b64encode(raw).decode()
            uri = f"data:image/jpeg;base64,{b64}"

            result = _call_downscale(uri, max_dim=2000)

        fake_img.convert.assert_called_once_with("RGB")
        assert result is not None

    def test_jpeg_la_mode_converted(self) -> None:
        """JPEG images with LA mode must be converted to RGB."""
        fake_img = MagicMock()
        fake_img.size = (3000, 3000)
        fake_img.mode = "LA"

        converted_img = MagicMock()
        fake_img.convert.return_value = converted_img
        resized_img = MagicMock()
        converted_img.resize.return_value = resized_img

        def mock_save(buffer, *args, **kwargs) -> None:
            buffer.write(b"data")

        resized_img.save = mock_save

        with patch("PIL.Image.open", return_value=fake_img), \
             patch("PIL.Image.LANCZOS", 1):
            raw = b"\xff\xd8\xff" + b"\x00" * 20
            b64 = base64.b64encode(raw).decode()
            uri = f"data:image/jpeg;base64,{b64}"

            _call_downscale(uri, max_dim=2000)

        fake_img.convert.assert_called_once_with("RGB")

    def test_png_no_quality_kwarg(self) -> None:
        """PNG saves should not pass quality kwarg."""
        fake_img = MagicMock()
        fake_img.size = (4000, 3000)
        fake_img.mode = "RGB"

        resized_img = MagicMock()
        fake_img.resize.return_value = resized_img

        saved_kwargs = {}

        def mock_save(buffer, *args, **kwargs) -> None:
            saved_kwargs.update(kwargs)
            buffer.write(b"png-data")

        resized_img.save = mock_save

        with patch("PIL.Image.open", return_value=fake_img), \
             patch("PIL.Image.LANCZOS", 1):
            raw = b"\x89PNG" + b"\x00" * 20
            b64 = base64.b64encode(raw).decode()
            uri = f"data:image/png;base64,{b64}"

            _call_downscale(uri, max_dim=2000)

        assert "quality" not in saved_kwargs

    def test_unsupported_mime_returns_none(self) -> None:
        """Unsupported MIME types return None."""
        raw = b"\x00" * 20
        b64 = base64.b64encode(raw).decode()
        uri = f"data:image/bmp;base64,{b64}"

        result = _call_downscale(uri)

        assert result is None

    def test_corrupt_base64_returns_none(self) -> None:
        """Corrupted base64 data returns None instead of raising."""
        uri = "data:image/png;base64,NOT_VALID_BASE64!!!"

        result = _call_downscale(uri)

        assert result is None

    def test_missing_comma_in_data_uri_returns_none(self) -> None:
        """A data URI without a comma separator returns None."""
        uri = "data:image/png;base64AAAA"

        result = _call_downscale(uri)

        assert result is None


# =========================================================================
# _prepare_content
# =========================================================================
class TestPrepareContent:
    """Tests for DocumentExtraction._prepare_content."""

    def test_text_blocks_added(self) -> None:
        ext = _build_extractor()
        blocks = [_make_text_block("Hello world", index=0)]

        result = ext._prepare_content(blocks, is_multimodal_llm=False, context_length=128000, allow_remote_image_uri=True)

        assert len(result) == 1
        assert result[0]["type"] == "text"
        assert result[0]["text"] == "Hello world"

    def test_empty_text_data_skipped(self) -> None:
        ext = _build_extractor()
        blocks = [Block(type=BlockType.TEXT, format=DataFormat.TXT, data=None, index=0)]

        result = ext._prepare_content(blocks, is_multimodal_llm=False, context_length=128000, allow_remote_image_uri=True)

        assert len(result) == 0

    def test_image_blocks_skipped_when_not_multimodal(self) -> None:
        ext = _build_extractor()
        blocks = [
            _make_image_block("data:image/png;base64,AAAA", index=0),
        ]

        result = ext._prepare_content(blocks, is_multimodal_llm=False, context_length=128000, allow_remote_image_uri=True)

        assert len(result) == 0

    def test_image_blocks_added_when_multimodal(self) -> None:
        ext = _build_extractor()

        raw = b"\x89PNG" + b"\x00" * 20
        b64 = base64.b64encode(raw).decode()
        uri = f"data:image/png;base64,{b64}"
        blocks = [_make_image_block(uri, index=0)]

        with patch(
            "app.modules.transformers.document_extraction._downscale_base64_image",
            return_value=uri,
        ):
            result = ext._prepare_content(blocks, is_multimodal_llm=True, context_length=128000, allow_remote_image_uri=True)

        assert len(result) == 1
        assert result[0]["type"] == "image_url"
        assert result[0]["image_url"]["url"] == uri

    def test_image_cap_at_50(self) -> None:
        ext = _build_extractor()

        raw = b"\x89PNG" + b"\x00" * 20
        b64 = base64.b64encode(raw).decode()
        uri = f"data:image/png;base64,{b64}"

        blocks = [_make_image_block(uri, index=i) for i in range(60)]

        with patch(
            "app.modules.transformers.document_extraction._downscale_base64_image",
            return_value=uri,
        ):
            result = ext._prepare_content(blocks, is_multimodal_llm=True, context_length=128000, allow_remote_image_uri=True)

        image_items = [r for r in result if r["type"] == "image_url"]
        assert len(image_items) == 50

    def test_token_budget_truncates(self) -> None:
        """Content is truncated once the token budget is exceeded."""
        ext = _build_extractor()

        # Use a small context length so the budget is low
        # context_length=100 => MAX_TOKENS = 85
        # With the fallback heuristic (~4 chars/token), a 400-char string
        # would be ~100 tokens, exceeding the 85 budget.
        blocks = [
            _make_text_block("A" * 100, index=0),  # ~25 tokens
            _make_text_block("B" * 100, index=1),  # ~25 tokens
            _make_text_block("C" * 100, index=2),  # ~25 tokens
            _make_text_block("D" * 400, index=3),  # ~100 tokens -- would exceed budget
        ]

        with patch.dict("sys.modules", {"tiktoken": None}):
            result = ext._prepare_content(blocks, is_multimodal_llm=False, context_length=100, allow_remote_image_uri=True)

        # The first three should fit; the fourth should be truncated away
        assert len(result) == 3

    def test_http_url_image_passed_through(self) -> None:
        ext = _build_extractor()
        blocks = [_make_image_block("https://example.com/image.png", index=0)]

        result = ext._prepare_content(blocks, is_multimodal_llm=True, context_length=128000, allow_remote_image_uri=True)

        assert len(result) == 1
        assert result[0]["image_url"]["url"] == "https://example.com/image.png"

    def test_http_url_image_no_downscale(self) -> None:
        """Remote URLs should not go through _downscale_base64_image."""
        ext = _build_extractor()
        blocks = [_make_image_block("http://example.com/img.jpg", index=0)]

        with patch(
            "app.modules.transformers.document_extraction._downscale_base64_image",
        ) as mock_ds:
            result = ext._prepare_content(blocks, is_multimodal_llm=True, context_length=128000, allow_remote_image_uri=True)

        mock_ds.assert_not_called()
        assert len(result) == 1

    def test_a_remote_url_is_not_sent_to_the_provider_when_not_allowed(self) -> None:
        """The provider fetches the URL itself, which is a fetch indexing must not cause for pushed content."""
        ext = _build_extractor()
        blocks = [
            _make_image_block("https://example.com/a.png", index=0),
            _make_image_block("http://example.com/b.png", index=1),
        ]

        result = ext._prepare_content(blocks, is_multimodal_llm=True, context_length=128000, allow_remote_image_uri=False)

        assert result == []

    async def test_apply_withholds_remote_uris_for_a_pushed_record(self) -> None:
        ext = _build_extractor()
        ext.process_document = AsyncMock(return_value=None)
        for pushed in (True, False):
            record = MagicMock(push_origin=pushed, external_revision_id="123")
            record.block_containers.blocks, record.block_containers.block_groups = [], []

            await ext.apply(MagicMock(record=record))

            assert ext.process_document.await_args.kwargs["allow_remote_image_uri"] is (not pushed)

    async def test_apply_withholds_remote_uris_for_a_record_with_the_push_revision_tag(self) -> None:
        ext = _build_extractor()
        ext.process_document = AsyncMock(return_value=None)
        record = MagicMock(push_origin=False, external_revision_id="pb1:" + "a" * 64 + ":" + "b" * 16)
        record.block_containers.blocks, record.block_containers.block_groups = [], []

        await ext.apply(MagicMock(record=record))

        assert ext.process_document.await_args.kwargs["allow_remote_image_uri"] is False

    def test_unsupported_image_format_skipped(self) -> None:
        ext = _build_extractor()
        blocks = [_make_image_block("data:image/tiff;base64,AAAA", index=0)]

        result = ext._prepare_content(blocks, is_multimodal_llm=True, context_length=128000, allow_remote_image_uri=True)

        assert len(result) == 0

    def test_downscale_failure_skips_image(self) -> None:
        ext = _build_extractor()

        raw = b"\x89PNG" + b"\x00" * 20
        b64 = base64.b64encode(raw).decode()
        uri = f"data:image/png;base64,{b64}"
        blocks = [_make_image_block(uri, index=0)]

        with patch(
            "app.modules.transformers.document_extraction._downscale_base64_image",
            return_value=None,
        ):
            result = ext._prepare_content(blocks, is_multimodal_llm=True, context_length=128000, allow_remote_image_uri=True)

        assert len(result) == 0

    def test_table_row_block_dict_data(self) -> None:
        ext = _build_extractor()
        blocks = [
            _make_table_row_block(
                {"row_natural_language_text": "Row 1 data"}, index=0
            )
        ]

        result = ext._prepare_content(blocks, is_multimodal_llm=False, context_length=128000, allow_remote_image_uri=True)

        assert len(result) == 1
        assert result[0]["type"] == "text"
        assert result[0]["text"] == "Row 1 data"

    def test_table_row_block_non_dict_data(self) -> None:
        ext = _build_extractor()
        blocks = [_make_table_row_block("plain text row", index=0)]

        result = ext._prepare_content(blocks, is_multimodal_llm=False, context_length=128000, allow_remote_image_uri=True)

        assert len(result) == 1
        assert result[0]["text"] == "plain text row"

    def test_image_without_uri_skipped(self) -> None:
        ext = _build_extractor()
        blocks = [
            Block(
                type=BlockType.IMAGE,
                format=DataFormat.BASE64,
                data={"uri": None},
                index=0,
            )
        ]

        result = ext._prepare_content(blocks, is_multimodal_llm=True, context_length=128000, allow_remote_image_uri=True)

        assert len(result) == 0

    def test_image_with_no_data_skipped(self) -> None:
        ext = _build_extractor()
        blocks = [
            Block(
                type=BlockType.IMAGE,
                format=DataFormat.BASE64,
                data=None,
                index=0,
            )
        ]

        result = ext._prepare_content(blocks, is_multimodal_llm=True, context_length=128000, allow_remote_image_uri=True)

        assert len(result) == 0

    def test_image_non_base64_format_skipped(self) -> None:
        ext = _build_extractor()
        blocks = [
            Block(
                type=BlockType.IMAGE,
                format=DataFormat.TXT,
                data={"uri": "data:image/png;base64,AAAA"},
                index=0,
            )
        ]

        result = ext._prepare_content(blocks, is_multimodal_llm=True, context_length=128000, allow_remote_image_uri=True)

        assert len(result) == 0

    def test_invalid_image_url_format_skipped(self) -> None:
        ext = _build_extractor()
        blocks = [_make_image_block("ftp://invalid/image.png", index=0)]

        result = ext._prepare_content(blocks, is_multimodal_llm=True, context_length=128000, allow_remote_image_uri=True)

        assert len(result) == 0

    def test_mixed_blocks(self) -> None:
        ext = _build_extractor()

        raw = b"\x89PNG" + b"\x00" * 20
        b64 = base64.b64encode(raw).decode()
        uri = f"data:image/png;base64,{b64}"

        blocks = [
            _make_text_block("Text 1", index=0),
            _make_image_block(uri, index=1),
            _make_text_block("Text 2", index=2),
            _make_table_row_block({"row_natural_language_text": "Row"}, index=3),
        ]

        with patch(
            "app.modules.transformers.document_extraction._downscale_base64_image",
            return_value=uri,
        ):
            result = ext._prepare_content(blocks, is_multimodal_llm=True, context_length=128000, allow_remote_image_uri=True)

        assert len(result) == 4
        types = [r["type"] for r in result]
        assert types == ["text", "image_url", "text", "text"]

    def test_empty_blocks_list(self) -> None:
        ext = _build_extractor()

        result = ext._prepare_content([], is_multimodal_llm=True, context_length=128000, allow_remote_image_uri=True)

        assert result == []

    def test_table_row_with_none_data_skipped(self) -> None:
        ext = _build_extractor()
        blocks = [_make_table_row_block(None, index=0)]

        result = ext._prepare_content(blocks, is_multimodal_llm=False, context_length=128000, allow_remote_image_uri=True)

        assert len(result) == 0


# =========================================================================
# extract_metadata
# =========================================================================
class TestExtractMetadata:
    """Tests for DocumentExtraction.extract_metadata."""

    @pytest.mark.asyncio
    async def test_extract_metadata_success_with_structured_output(self) -> None:
        """When structured LLM output succeeds, return the classification."""
        from app.modules.transformers.document_extraction import (
            DocumentClassification,
            SubCategories,
        )

        ext = _build_extractor()

        fake_classification = DocumentClassification(
            departments=["Engineering"],
            category="Technical",
            subcategories=SubCategories(level1="Software", level2="Backend", level3="API"),
            languages=["English"],
            topics=["microservices"],
            summary="A document about microservices.",
        )

        fake_llm = MagicMock()
        fake_config = {"isMultimodal": False, "contextLength": 128000}

        blocks = [_make_text_block("Hello world about microservices")]

        with patch(
            "app.modules.transformers.document_extraction.get_llm_for_role",
            return_value=(fake_llm, fake_config),
        ), patch.object(
            ext, "graph_provider"
        ) as mock_graph, patch(
            "app.modules.transformers.document_extraction.invoke_with_structured_output_and_reflection",
            return_value=fake_classification,
        ):
            mock_graph.get_departments = AsyncMock(return_value=["Engineering"])

            result = await ext.extract_metadata(blocks, "org-1", allow_remote_image_uri=True)

        assert result is not None
        assert result.departments == ["Engineering"]
        assert result.summary == "A document about microservices."

    @pytest.mark.asyncio
    async def test_extract_metadata_structured_fails_falls_back(self) -> None:
        """When structured output returns None, falls back to _fallback_summary."""
        from unittest.mock import AsyncMock

        from app.modules.transformers.document_extraction import (
            DocumentClassification,
            SubCategories,
        )

        ext = _build_extractor()

        fallback_result = DocumentClassification(
            departments=[],
            category="",
            subcategories=SubCategories(level1="", level2="", level3=""),
            languages=[],
            topics=[],
            summary="Fallback summary text",
        )

        fake_llm = MagicMock()
        fake_config = {"isMultimodal": False, "contextLength": 128000}

        blocks = [_make_text_block("Some content")]

        with patch(
            "app.modules.transformers.document_extraction.get_llm_for_role",
            return_value=(fake_llm, fake_config),
        ), patch.object(
            ext, "graph_provider"
        ) as mock_graph, patch(
            "app.modules.transformers.document_extraction.invoke_with_structured_output_and_reflection",
            return_value=None,
        ), patch.object(
            ext, "_fallback_summary", new_callable=AsyncMock, return_value=fallback_result
        ) as mock_fallback:
            mock_graph.get_departments = AsyncMock(return_value=[])

            result = await ext.extract_metadata(blocks, "org-1", allow_remote_image_uri=True)

        assert result is not None
        assert result.summary == "Fallback summary text"
        mock_fallback.assert_awaited_once()
        # The fallback summary follows the same summary rules as structured extraction.
        sent = mock_fallback.await_args.args[1]
        assert "**Summary**" in sent[0]["text"]
        assert sent[-1]["text"] == "<file_content>\nSome content\n</file_content>"

    @pytest.mark.asyncio
    async def test_reply_without_tool_call_takes_the_summary_fallback(self) -> None:
        """A Bedrock model that answers without the tool gives no structured answer; the record gets the summary."""
        from unittest.mock import AsyncMock

        from langchain_aws import ChatBedrockConverse

        from app.modules.transformers.document_extraction import (
            DocumentClassification,
            SubCategories,
        )

        ext = _build_extractor()
        fallback_result = DocumentClassification(
            departments=[],
            category="",
            subcategories=SubCategories(level1="", level2="", level3=""),
            languages=[],
            topics=[],
            summary="Fallback summary text",
        )
        fake_llm = MagicMock(spec=ChatBedrockConverse)
        structured = MagicMock()
        structured.ainvoke = AsyncMock(return_value=None)
        fake_llm.with_structured_output = MagicMock(return_value=structured)
        fake_config = {"isMultimodal": False, "contextLength": 128000}

        with patch(
            "app.modules.transformers.document_extraction.get_llm_for_role",
            return_value=(fake_llm, fake_config),
        ), patch.object(
            ext, "graph_provider"
        ) as mock_graph, patch.object(
            ext, "_fallback_summary", new_callable=AsyncMock, return_value=fallback_result
        ) as mock_fallback:
            mock_graph.get_departments = AsyncMock(return_value=[])

            result = await ext.extract_metadata(
                [_make_text_block("Some content")], "org-1", allow_remote_image_uri=True,
            )

        assert result is not None
        assert result.summary == "Fallback summary text"
        mock_fallback.assert_awaited_once()
        sent = mock_fallback.await_args.args[1]
        assert "**Summary**" in sent[0]["text"]
        assert sent[-1]["text"] == "<file_content>\nSome content\n</file_content>"

    @pytest.mark.asyncio
    async def test_extract_metadata_empty_content_returns_none(self) -> None:
        """When no blocks produce content, returns None."""
        from unittest.mock import AsyncMock

        ext = _build_extractor()

        fake_llm = MagicMock()
        fake_config = {"isMultimodal": False, "contextLength": 128000}

        blocks = []  # empty

        with patch(
            "app.modules.transformers.document_extraction.get_llm_for_role",
            return_value=(fake_llm, fake_config),
        ), patch.object(
            ext, "graph_provider"
        ) as mock_graph:
            mock_graph.get_departments = AsyncMock(return_value=["Dept"])

            result = await ext.extract_metadata(blocks, "org-1", allow_remote_image_uri=True)

        assert result is None


# =========================================================================
# _fallback_summary
# =========================================================================
class TestFallbackSummary:
    """Tests for DocumentExtraction._fallback_summary."""

    @pytest.mark.asyncio
    async def test_fallback_success(self) -> None:
        from unittest.mock import AsyncMock

        ext = _build_extractor()

        mock_response = MagicMock()
        mock_response.content = "This is a summary of the doc."

        llm = AsyncMock()
        llm.ainvoke = AsyncMock(return_value=mock_response)

        message_content = [
            {"type": "text", "text": "Document Content: "},
            {"type": "text", "text": "Hello world document."},
        ]

        result = await ext._fallback_summary(llm, message_content)

        assert result is not None
        assert result.summary == "This is a summary of the doc."
        # Only the summary is known: None fields tell the graph writer to keep
        # the record's existing department/topic/language edges.
        assert result.departments is None
        assert result.topics is None
        assert result.languages is None
        assert result.categories == []

    @pytest.mark.asyncio
    async def test_fallback_empty_response_returns_none(self) -> None:
        from unittest.mock import AsyncMock

        ext = _build_extractor()

        mock_response = MagicMock()
        mock_response.content = ""

        llm = AsyncMock()
        llm.ainvoke = AsyncMock(return_value=mock_response)

        result = await ext._fallback_summary(llm, [{"type": "text", "text": "content"}])

        assert result is None

    @pytest.mark.asyncio
    async def test_fallback_exception_returns_none(self) -> None:
        from unittest.mock import AsyncMock

        ext = _build_extractor()

        llm = AsyncMock()
        llm.ainvoke = AsyncMock(side_effect=Exception("LLM failure"))

        result = await ext._fallback_summary(llm, [{"type": "text", "text": "content"}])

        assert result is None

    @pytest.mark.asyncio
    async def test_fallback_list_content_blocks_coerced(self) -> None:
        """Gemini returns content as a list of blocks; must not crash on .strip()."""
        from unittest.mock import AsyncMock

        ext = _build_extractor()

        mock_response = MagicMock()
        mock_response.content = [
            {"type": "text", "text": "Summary "},
            {"type": "text", "text": "of the doc."},
        ]

        llm = AsyncMock()
        llm.ainvoke = AsyncMock(return_value=mock_response)

        result = await ext._fallback_summary(llm, [{"type": "text", "text": "content"}])

        assert result is not None
        assert result.summary == "Summary of the doc."

    @pytest.mark.asyncio
    async def test_fallback_list_content_ignores_image_blocks(self) -> None:
        """Non-text blocks in list content are ignored before .strip()."""
        from unittest.mock import AsyncMock

        ext = _build_extractor()

        mock_response = MagicMock()
        mock_response.content = [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
            {"type": "text", "text": "  Text-only summary.  "},
        ]

        llm = AsyncMock()
        llm.ainvoke = AsyncMock(return_value=mock_response)

        result = await ext._fallback_summary(llm, [{"type": "text", "text": "content"}])

        assert result is not None
        assert result.summary == "Text-only summary."

    @pytest.mark.asyncio
    async def test_fallback_string_response(self) -> None:
        from unittest.mock import AsyncMock

        ext = _build_extractor()

        llm = AsyncMock()
        llm.ainvoke = AsyncMock(return_value="Plain string summary")

        result = await ext._fallback_summary(llm, [{"type": "text", "text": "content"}])

        assert result is not None
        assert result.summary == "Plain string summary"


# =========================================================================
# apply
# =========================================================================
class TestDocumentExtractionApply:
    """Tests for DocumentExtraction.apply."""

    @pytest.mark.asyncio
    async def test_apply_success_sets_semantic_metadata(self) -> None:
        from unittest.mock import AsyncMock

        from app.modules.transformers.document_extraction import (
            DocumentClassification,
            SubCategories,
        )

        ext = _build_extractor()

        fake_classification = DocumentClassification(
            departments=["HR"],
            category="Policy",
            subcategories=SubCategories(level1="Benefits", level2="Health", level3="Insurance"),
            languages=["English"],
            topics=["benefits"],
            summary="A benefits policy document.",
        )

        ext.process_document = AsyncMock(return_value=fake_classification)

        record = MagicMock()
        record.block_containers.blocks = [_make_text_block("content")]
        record.org_id = "org-123"
        record.semantic_metadata = None

        ctx = MagicMock()
        ctx.record = record
        record.record_type.value = "FILE"

        await ext.apply(ctx)

        assert record.semantic_metadata is not None
        assert record.semantic_metadata.departments == ["HR"]
        assert record.semantic_metadata.summary == "A benefits policy document."

    @pytest.mark.asyncio
    async def test_apply_extraction_returns_none(self) -> None:
        from unittest.mock import AsyncMock

        ext = _build_extractor()
        ext.process_document = AsyncMock(return_value=None)

        record = MagicMock()
        record.block_containers.blocks = []
        record.org_id = "org-123"

        ctx = MagicMock()
        ctx.record = record
        record.record_type.value = "FILE"

        await ext.apply(ctx)

        assert record.semantic_metadata is None


# =========================================================================
# _prepare_content — deeper: image downscaling, token budget, TABLE_ROW
# =========================================================================
class TestPrepareContentDeeper:
    """Deeper tests for _prepare_content covering remaining branches."""

    def test_image_downscale_called_for_base64(self) -> None:
        """Downscale function is called for base64 images."""
        ext = _build_extractor()

        raw = b"\x89PNG" + b"\x00" * 20
        b64 = base64.b64encode(raw).decode()
        uri = f"data:image/png;base64,{b64}"
        blocks = [_make_image_block(uri, index=0)]

        with patch(
            "app.modules.transformers.document_extraction._downscale_base64_image",
            return_value=uri,
        ) as mock_ds:
            ext._prepare_content(blocks, is_multimodal_llm=True, context_length=128000, allow_remote_image_uri=True)
            mock_ds.assert_called_once()

    def test_token_budget_exhaustion_stops_processing(self) -> None:
        """When token budget is exceeded, remaining blocks are skipped."""
        ext = _build_extractor()

        # With context_length=50, budget ~ 42 tokens
        # Each block of 200 chars ~50 tokens -> first fits, second exceeds
        blocks = [
            _make_text_block("A" * 160, index=0),  # ~40 tokens
            _make_text_block("B" * 200, index=1),  # ~50 tokens -> exceeds
        ]

        with patch.dict("sys.modules", {"tiktoken": None}):
            result = ext._prepare_content(blocks, is_multimodal_llm=False, context_length=50, allow_remote_image_uri=True)

        # Only first block should fit
        assert len(result) == 1

    def test_table_row_dict_with_missing_key(self) -> None:
        """TABLE_ROW with dict data missing row_natural_language_text yields empty text."""
        ext = _build_extractor()
        blocks = [_make_table_row_block({"other_key": "value"}, index=0)]

        result = ext._prepare_content(blocks, is_multimodal_llm=False, context_length=128000, allow_remote_image_uri=True)

        # The dict.get("row_natural_language_text") returns None, which is falsy,
        # so the text becomes "" (empty string)
        assert len(result) == 1
        assert result[0]["text"] == ""

    def test_multiple_images_at_cap(self) -> None:
        """Exactly 50 images are allowed."""
        ext = _build_extractor()

        raw = b"\x89PNG" + b"\x00" * 20
        b64 = base64.b64encode(raw).decode()
        uri = f"data:image/png;base64,{b64}"

        blocks = [_make_image_block(uri, index=i) for i in range(50)]

        with patch(
            "app.modules.transformers.document_extraction._downscale_base64_image",
            return_value=uri,
        ):
            result = ext._prepare_content(blocks, is_multimodal_llm=True, context_length=128000, allow_remote_image_uri=True)

        image_items = [r for r in result if r["type"] == "image_url"]
        assert len(image_items) == 50

    def test_image_jpeg_format_accepted(self) -> None:
        """JPEG images are accepted."""
        ext = _build_extractor()
        raw = b"\xff\xd8\xff" + b"\x00" * 20
        b64 = base64.b64encode(raw).decode()
        uri = f"data:image/jpeg;base64,{b64}"
        blocks = [_make_image_block(uri, index=0)]

        with patch(
            "app.modules.transformers.document_extraction._downscale_base64_image",
            return_value=uri,
        ):
            result = ext._prepare_content(blocks, is_multimodal_llm=True, context_length=128000, allow_remote_image_uri=True)

        assert len(result) == 1
        assert result[0]["type"] == "image_url"

    def test_mixed_text_table_row_image(self) -> None:
        """Mixed text, table_row, and image blocks are all processed."""
        ext = _build_extractor()

        raw = b"\x89PNG" + b"\x00" * 20
        b64 = base64.b64encode(raw).decode()
        uri = f"data:image/png;base64,{b64}"

        blocks = [
            _make_text_block("First paragraph", index=0),
            _make_table_row_block({"row_natural_language_text": "Row data"}, index=1),
            _make_image_block(uri, index=2),
            _make_text_block("Second paragraph", index=3),
        ]

        with patch(
            "app.modules.transformers.document_extraction._downscale_base64_image",
            return_value=uri,
        ):
            result = ext._prepare_content(blocks, is_multimodal_llm=True, context_length=128000, allow_remote_image_uri=True)

        assert len(result) == 4
        types = [r["type"] for r in result]
        assert types == ["text", "text", "image_url", "text"]


# =========================================================================
# extract_metadata — deeper: multimodal LLM, context length handling
# =========================================================================
class TestExtractMetadataDeeper:
    """Deeper tests for extract_metadata."""

    @pytest.mark.asyncio
    async def test_extract_metadata_with_multimodal_llm(self) -> None:
        """When LLM config has isMultimodal=True, images are included."""
        from unittest.mock import AsyncMock

        from app.modules.transformers.document_extraction import (
            DocumentClassification,
            SubCategories,
        )

        ext = _build_extractor()

        fake_classification = DocumentClassification(
            departments=["Engineering"],
            category="Technical",
            subcategories=SubCategories(level1="Software", level2="", level3=""),
            languages=["English"],
            topics=["API"],
            summary="API documentation with images.",
        )

        fake_llm = MagicMock()
        fake_config = {"isMultimodal": True, "contextLength": 128000}

        raw = b"\x89PNG" + b"\x00" * 20
        b64 = base64.b64encode(raw).decode()
        uri = f"data:image/png;base64,{b64}"
        blocks = [
            _make_text_block("API documentation"),
            _make_image_block(uri, index=1),
        ]

        with patch(
            "app.modules.transformers.document_extraction.get_llm_for_role",
            return_value=(fake_llm, fake_config),
        ), patch.object(
            ext, "graph_provider"
        ) as mock_graph, patch(
            "app.modules.transformers.document_extraction.invoke_with_structured_output_and_reflection",
            return_value=fake_classification,
        ), patch(
            "app.modules.transformers.document_extraction._downscale_base64_image",
            return_value=uri,
        ):
            mock_graph.get_departments = AsyncMock(return_value=["Engineering"])

            result = await ext.extract_metadata(blocks, "org-1", allow_remote_image_uri=True)

        assert result is not None
        assert result.summary == "API documentation with images."

    @pytest.mark.asyncio
    async def test_extract_metadata_small_context_length(self) -> None:
        """When context length is small, content is truncated."""
        from unittest.mock import AsyncMock

        from app.modules.transformers.document_extraction import (
            DocumentClassification,
            SubCategories,
        )

        ext = _build_extractor()

        fake_classification = DocumentClassification(
            departments=[],
            category="General",
            subcategories=SubCategories(level1="", level2="", level3=""),
            languages=["English"],
            topics=[],
            summary="Short summary.",
        )

        fake_llm = MagicMock()
        fake_config = {"isMultimodal": False, "contextLength": 100}

        blocks = [
            _make_text_block("Short text"),
        ]

        with patch(
            "app.modules.transformers.document_extraction.get_llm_for_role",
            return_value=(fake_llm, fake_config),
        ), patch.object(
            ext, "graph_provider"
        ) as mock_graph, patch(
            "app.modules.transformers.document_extraction.invoke_with_structured_output_and_reflection",
            return_value=fake_classification,
        ):
            mock_graph.get_departments = AsyncMock(return_value=[])

            result = await ext.extract_metadata(blocks, "org-1", allow_remote_image_uri=True)

        assert result is not None
        assert result.summary == "Short summary."

    @pytest.mark.asyncio
    async def test_extract_metadata_llm_exception_propagates(self) -> None:
        """When get_llm_for_role raises, the exception propagates to the caller."""
        ext = _build_extractor()
        ext.graph_provider.get_departments = AsyncMock(return_value=[])

        with patch(
            "app.modules.transformers.document_extraction.get_llm_for_role",
            side_effect=RuntimeError("LLM unavailable"),
        ):
            with pytest.raises(RuntimeError, match="LLM unavailable"):
                await ext.extract_metadata([_make_text_block("text")], "org-1", allow_remote_image_uri=True)


# =========================================================================
# extract_metadata / classify — record_name / record_type substitution
# =========================================================================
class TestRecordMetadataSubstitution:
    """The prompt carries {record_name}/{record_type} as classification
    evidence; both must reach the filled prompt without .format() exploding
    on braces that occur naturally in connector-sourced file names."""

    @pytest.mark.asyncio
    async def test_extract_metadata_substitutes_record_name_and_type(self) -> None:
        from app.modules.transformers.document_extraction import (
            DocumentClassification,
            SubCategories,
        )

        ext = _build_extractor()
        fake_classification = DocumentClassification(
            departments=[],
            category="General",
            subcategories=SubCategories(level1="", level2="", level3=""),
            languages=["English"],
            topics=[],
            summary="Summary.",
        )
        fake_llm = MagicMock()
        fake_config = {"isMultimodal": False, "contextLength": 128000}
        blocks = [_make_text_block("Some content")]

        with patch(
            "app.modules.transformers.document_extraction.get_llm_for_role",
            return_value=(fake_llm, fake_config),
        ), patch.object(
            ext, "graph_provider"
        ) as mock_graph, patch(
            "app.modules.transformers.document_extraction.invoke_with_structured_output_and_reflection",
            new_callable=AsyncMock,
            return_value=fake_classification,
        ) as mock_invoke:
            mock_graph.get_departments = AsyncMock(return_value=[])

            await ext.extract_metadata(
                blocks, "org-1", record_name="Q3 Board Deck.pdf", record_type="FILE",
                allow_remote_image_uri=True
            )

        messages = mock_invoke.call_args[0][1]
        filled_prompt = messages[1].content[0]["text"]
        assert "Q3 Board Deck.pdf" in filled_prompt
        assert "FILE" in filled_prompt
        assert "{record_name}" not in filled_prompt
        assert "{record_type}" not in filled_prompt

    @pytest.mark.asyncio
    async def test_extract_metadata_defaults_when_record_metadata_missing(self) -> None:
        from app.modules.transformers.document_extraction import (
            DocumentClassification,
            SubCategories,
        )

        ext = _build_extractor()
        fake_classification = DocumentClassification(
            departments=[],
            category="General",
            subcategories=SubCategories(level1="", level2="", level3=""),
            languages=["English"],
            topics=[],
            summary="Summary.",
        )
        fake_llm = MagicMock()
        fake_config = {"isMultimodal": False, "contextLength": 128000}
        blocks = [_make_text_block("Some content")]

        with patch(
            "app.modules.transformers.document_extraction.get_llm_for_role",
            return_value=(fake_llm, fake_config),
        ), patch.object(
            ext, "graph_provider"
        ) as mock_graph, patch(
            "app.modules.transformers.document_extraction.invoke_with_structured_output_and_reflection",
            new_callable=AsyncMock,
            return_value=fake_classification,
        ) as mock_invoke:
            mock_graph.get_departments = AsyncMock(return_value=[])

            await ext.extract_metadata(blocks, "org-1", allow_remote_image_uri=True)

        messages = mock_invoke.call_args[0][1]
        filled_prompt = messages[1].content[0]["text"]
        assert "(unknown)" in filled_prompt

    @pytest.mark.asyncio
    async def test_classify_record_name_with_braces_does_not_raise(self) -> None:
        """A record name from a connector can legitimately contain braces
        (e.g. "report_{final}.pdf"); `.format()` would raise on that, which
        is why substitution uses `.replace()` instead."""
        from app.modules.transformers.document_extraction import (
            DocumentClassification,
            SubCategories,
        )

        ext = _build_extractor()
        fake_classification = DocumentClassification(
            departments=[],
            category="General",
            subcategories=SubCategories(level1="", level2="", level3=""),
            languages=["English"],
            topics=[],
            summary="Summary.",
        )
        fake_llm = MagicMock()
        fake_config = {"isMultimodal": False, "contextLength": 128000}
        blocks = [_make_text_block("Some content")]

        with patch(
            "app.modules.transformers.document_extraction.get_llm_for_role",
            return_value=(fake_llm, fake_config),
        ), patch(
            "app.modules.transformers.document_extraction.invoke_with_structured_output_and_reflection",
            new_callable=AsyncMock,
            return_value=fake_classification,
        ) as mock_invoke:
            result = await ext.classify(
                blocks,
                "org-1",
                departments=["Engineering"],
                record_name="report_{final}.pdf",
                record_type="FILE",
            )

        assert result is not None
        messages = mock_invoke.call_args[0][1]
        filled_prompt = messages[1].content[0]["text"]
        assert "report_{final}.pdf" in filled_prompt


# =========================================================================
# _downscale_base64_image — additional edge cases
# =========================================================================
class TestDownscaleDeeper:
    """Additional edge cases for _downscale_base64_image."""

    def test_exact_max_dim_returned_unchanged(self) -> None:
        """Image exactly at max_dim is returned unchanged."""
        fake_img = MagicMock()
        fake_img.size = (2000, 2000)

        with patch("PIL.Image.open", return_value=fake_img):
            raw_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 20
            b64 = base64.b64encode(raw_bytes).decode()
            uri = f"data:image/png;base64,{b64}"

            result = _call_downscale(uri, max_dim=2000)

        assert result == uri

    def test_gif_format_returns_none(self) -> None:
        """GIF format is not supported."""
        raw = b"GIF89a" + b"\x00" * 20
        b64 = base64.b64encode(raw).decode()
        uri = f"data:image/gif;base64,{b64}"

        result = _call_downscale(uri)
        assert result is None


# =========================================================================
# Prompt caching — the instructions are a prefix shared by every record
# =========================================================================
class TestCacheablePrefix:
    """Providers cache a request's prefix only when it is byte-identical, so
    nothing that varies per record may appear before the document."""

    @staticmethod
    async def _messages(
        ext: object, llm: object, *, record_name: str, record_type: str, text: str, org_id: str = "org-1",
    ) -> tuple[list, dict | None]:
        from app.modules.transformers.document_extraction import (
            DocumentClassification,
            SubCategories,
        )

        fake = DocumentClassification(
            departments=[], category="General",
            subcategories=SubCategories(level1="", level2="", level3=""),
            languages=["English"], topics=[], summary="Summary.",
        )
        config = {"isMultimodal": False, "contextLength": 128000, "configuration": {"model": "gpt-5.4"}}
        with patch(
            "app.modules.transformers.document_extraction.get_llm_for_role",
            return_value=(llm, config),
        ), patch(
            "app.modules.transformers.document_extraction.invoke_with_structured_output_and_reflection",
            new_callable=AsyncMock,
            return_value=fake,
        ) as mock_invoke:
            await ext.classify(
                [_make_text_block(text)], org_id, departments=["Engineering", "Sales"],
                record_name=record_name, record_type=record_type,
            )
        cache = mock_invoke.call_args.kwargs.get("prompt_cache")
        return cache.finalize(mock_invoke.call_args[0][1]) if cache else (mock_invoke.call_args[0][1], None)

    @pytest.mark.asyncio
    async def test_prefix_is_byte_identical_across_records(self) -> None:
        ext = _build_extractor()
        first, _ = await self._messages(
            ext, MagicMock(), record_name="Q3 Board Deck.pdf", record_type="FILE", text="Revenue grew 12%.",
        )
        second, _ = await self._messages(
            ext, MagicMock(), record_name="ENG-42 outage.md", record_type="TICKET", text="The API returned 502s.",
        )
        assert type(first[0]).__name__ == "SystemMessage"
        assert first[0].content == second[0].content
        assert "Q3 Board Deck.pdf" not in first[0].content
        assert "Engineering" in first[0].content
        assert "Q3 Board Deck.pdf" in first[1].content[0]["text"]
        assert first[1].content[-1]["text"] == "<file_content>\nRevenue grew 12%.\n</file_content>"

    @pytest.mark.asyncio
    async def test_azure_requests_name_the_extraction_cache(self) -> None:
        from langchain_openai import AzureChatOpenAI

        llm = AzureChatOpenAI(
            azure_endpoint="https://acme.openai.azure.com", azure_deployment="gpt-5.4",
            api_version="2025-04-01-preview", api_key="test",
        )
        ext = _build_extractor()
        _, kwargs_a = await self._messages(ext, llm, record_name="a.pdf", record_type="FILE", text="x")
        _, kwargs_b = await self._messages(ext, llm, record_name="a.pdf", record_type="FILE", text="y")
        _, other_org = await self._messages(ext, llm, record_name="a.pdf", record_type="FILE", text="x", org_id="org-2")
        assert kwargs_a["prompt_cache_key"].startswith("pipeshub:")
        assert ":document-extraction:" in kwargs_a["prompt_cache_key"]
        assert kwargs_a == kwargs_b
        assert other_org["prompt_cache_key"] != kwargs_a["prompt_cache_key"]

    @pytest.mark.asyncio
    async def test_a_refusal_is_remembered_under_the_configured_model(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The deployment name differs from the configured model: the refusal must be
        recorded under the name the strategy is chosen with, or every record resends it.
        Only the refused parameter is recorded; the key still routes the next record."""
        from langchain_openai import AzureChatOpenAI

        # A retention is sent only when the operator opts in.
        monkeypatch.setenv("PIPESHUB_PROMPT_CACHE_RETENTION", "24h")

        from app.agent_loop_lib.transport.prompt_cache import REJECTED_CACHE_PARAMS

        llm = AzureChatOpenAI(
            azure_endpoint="https://acme.openai.azure.com", azure_deployment="prod-54",
            api_version="2025-04-01-preview", api_key="test",
        )
        ext = _build_extractor()
        REJECTED_CACHE_PARAMS.clear()
        try:
            with patch(
                "app.modules.transformers.document_extraction.invoke_with_structured_output_and_reflection",
                new_callable=AsyncMock, return_value=None,
            ) as mock_invoke, patch.object(
                # Without one the call raises ExtractionLLMError, which is not under test here.
                ext, "_fallback_summary", AsyncMock(return_value=SemanticMetadata(summary="s"))
            ), patch(
                "app.modules.transformers.document_extraction.get_llm_for_role",
                return_value=(llm, {"contextLength": 128000, "configuration": {"model": "gpt-5.4"}}),
            ):
                await ext.classify([_make_text_block("x")], "org-1", departments=["Sales"], record_name="a", record_type="FILE")
                assert set(mock_invoke.call_args.kwargs["prompt_cache"].finalize([])[1]) == {
                    "prompt_cache_key", "prompt_cache_retention",
                }
                mock_invoke.call_args.kwargs["on_cache_rejected"](frozenset({"prompt_cache_retention"}))
                await ext.classify([_make_text_block("y")], "org-1", departments=["Sales"], record_name="b", record_type="FILE")
            assert set(mock_invoke.call_args.kwargs["prompt_cache"].finalize([])[1]) == {"prompt_cache_key"}
        finally:
            REJECTED_CACHE_PARAMS.clear()

    @pytest.mark.asyncio
    async def test_a_refused_retention_is_dropped_and_the_key_kept(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A 400 naming one cache parameter takes only that one off this
        record's resend and off every later record's request."""
        from langchain_core.messages import AIMessage

        # A retention is sent only when the operator opts in.
        monkeypatch.setenv("PIPESHUB_PROMPT_CACHE_RETENTION", "24h")

        from app.agent_loop_lib.transport.prompt_cache import REJECTED_CACHE_PARAMS
        from app.modules.transformers.document_extraction import DocumentClassification

        class _Refused(Exception):
            status_code = 400

        reply = DocumentClassification(
            departments=["Sales"], category="General",
            subcategories={"level1": "", "level2": "", "level3": ""},
            languages=["English"], topics=[], summary="Summary.",
        ).model_dump_json()

        class AzureChatOpenAI:  # cache_target recognises the provider by class name
            azure_endpoint = "https://acme.openai.azure.com"
            deployment_name = "prod-54"
            model_name = None
            callbacks = None

            def __init__(self) -> None:
                self.sent: list[set[str]] = []

            async def ainvoke(self, messages: list, **kwargs: object) -> AIMessage:
                self.sent.append({name for name in kwargs if name.startswith("prompt_cache")})
                if "prompt_cache_retention" in kwargs:
                    raise _Refused("Error code: 400 - Unrecognized request argument supplied: prompt_cache_retention")
                return AIMessage(content=reply)

        llm = AzureChatOpenAI()
        ext = _build_extractor()
        config = {"contextLength": 128000, "configuration": {"model": "gpt-5.4"}}
        REJECTED_CACHE_PARAMS.clear()
        try:
            with patch(
                "app.modules.transformers.document_extraction.get_llm_for_role", return_value=(llm, config),
            ), patch("app.utils.streaming._apply_structured_output", side_effect=lambda model, schema: model):
                first = await ext.classify([_make_text_block("x")], "org-1", departments=["Sales"], record_name="a", record_type="FILE")
                second = await ext.classify([_make_text_block("y")], "org-1", departments=["Sales"], record_name="b", record_type="FILE")
        finally:
            REJECTED_CACHE_PARAMS.clear()
        assert first.departments == ["Sales"] and second.departments == ["Sales"]
        key = {"prompt_cache_key"}
        assert llm.sent == [key | {"prompt_cache_retention"}, key, key]

    @pytest.mark.asyncio
    async def test_a_refused_cache_point_is_stripped_and_not_sent_again(self) -> None:
        """Bedrock's cache points live in the messages, not the kwargs. A refusal
        resends the request without them, and the next record sends none."""
        import json

        from langchain_core.messages import AIMessage

        from app.agent_loop_lib.transport.prompt_cache import REJECTED_CACHE_PARAMS
        from app.modules.transformers.document_extraction import DocumentClassification

        class _Refused(Exception):
            status_code = 400

        reply = DocumentClassification(
            departments=["Sales"], category="General",
            subcategories={"level1": "", "level2": "", "level3": ""},
            languages=["English"], topics=[], summary="Summary.",
        ).model_dump_json()

        class ChatBedrockConverse:  # cache_target recognises the provider by class name
            base_model_id = "anthropic.claude-sonnet-4-20250514-v1:0"
            endpoint_url = None
            region_name = "us-east-1"
            callbacks = None

            def __init__(self) -> None:
                self.requests: list[str] = []

            async def ainvoke(self, messages: list, **kwargs: object) -> AIMessage:
                sent = json.dumps([message.content for message in messages])
                self.requests.append(sent)
                if "cachePoint" in sent:
                    raise _Refused("ValidationException: 400 extraneous key [cachePoint] is not permitted")
                return AIMessage(content=reply)

        llm = ChatBedrockConverse()
        ext = _build_extractor()
        config = {"contextLength": 128000, "configuration": {"model": llm.base_model_id}}
        REJECTED_CACHE_PARAMS.clear()
        try:
            with patch(
                "app.modules.transformers.document_extraction.get_llm_for_role", return_value=(llm, config),
            ), patch("app.utils.streaming._apply_structured_output", side_effect=lambda model, schema: model):
                first = await ext.classify([_make_text_block("x")], "org-1", departments=["Sales"], record_name="a", record_type="FILE")
                second = await ext.classify([_make_text_block("y")], "org-1", departments=["Sales"], record_name="b", record_type="FILE")
        finally:
            REJECTED_CACHE_PARAMS.clear()
        assert first.departments == ["Sales"] and second.departments == ["Sales"]
        assert ["cachePoint" in sent for sent in llm.requests] == [True, False, False]

    @pytest.mark.asyncio
    async def test_unknown_providers_get_no_cache_parameters(self) -> None:
        ext = _build_extractor()
        _, kwargs = await self._messages(ext, MagicMock(), record_name="a.pdf", record_type="FILE", text="x")
        assert kwargs == {}
