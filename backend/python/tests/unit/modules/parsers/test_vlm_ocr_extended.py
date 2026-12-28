"""
Extended tests for app.modules.parsers.pdf.vlm_ocr_strategy covering missing lines:
- __init__ (lines 86-91)
- _get_multimodal_llm: default not multimodal, fallback to first multimodal
- _get_multimodal_llm: no multimodal LLM found
- _call_llm_for_markdown: generic code block wrapper
- _preprocess_document: retry logic
- _preprocess_document: cancel remaining tasks on failure
- load_document exception
"""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.exceptions.indexing_exceptions import (
    AISettingsUnavailableError,
    DocumentProcessingError,
    MultimodalModelNotConfiguredError,
)
from app.exceptions.non_retryable import NonRetryableError
from app.modules.parsers.pdf.vlm_ocr_strategy import VLMOCRStrategy
from app.services.messaging.error_classifier import (
    MessageErrorClassifier,
    MessageErrorType,
)
from app.utils.opik import get_llm_invoke_config

# ============================================================================
# __init__
# ============================================================================


class TestVLMOCRInit:
    def test_init(self):
        logger = logging.getLogger("test")
        config = MagicMock()
        strategy = VLMOCRStrategy(logger, config)
        assert strategy.config == config
        assert strategy.doc is None
        assert strategy.llm is None
        assert strategy.llm_config is None
        assert strategy.document_analysis_result is None


# ============================================================================
# _get_multimodal_llm
# ============================================================================


class TestGetMultimodalLLM:
    @pytest.mark.asyncio
    async def test_default_multimodal(self):
        logger = logging.getLogger("test")
        config = AsyncMock()
        config.get_config = AsyncMock(return_value={
            "llm": [
                {
                    "provider": "openai",
                    "isDefault": True,
                    "isMultimodal": True,
                    "configuration": {"model": "gpt-4o"},
                }
            ]
        })

        strategy = VLMOCRStrategy(logger, config)
        with patch.object(strategy, "_create_llm_from_config", return_value=MagicMock()) as mock_create:
            llm = await strategy._get_multimodal_llm()
            mock_create.assert_called_once()

    @pytest.mark.asyncio
    async def test_default_not_multimodal_fallback(self):
        logger = logging.getLogger("test")
        config = AsyncMock()
        config.get_config = AsyncMock(return_value={
            "llm": [
                {
                    "provider": "openai",
                    "isDefault": True,
                    "isMultimodal": False,
                    "configuration": {"model": "gpt-4"},
                },
                {
                    "provider": "openai",
                    "isDefault": False,
                    "isMultimodal": True,
                    "configuration": {"model": "gpt-4o"},
                },
            ]
        })

        strategy = VLMOCRStrategy(logger, config)
        with patch.object(strategy, "_create_llm_from_config", return_value=MagicMock()) as mock_create:
            llm = await strategy._get_multimodal_llm()
            # Should use the second config (first multimodal)
            call_config = mock_create.call_args[0][0]
            assert call_config["configuration"]["model"] == "gpt-4o"

    @pytest.mark.asyncio
    async def test_no_multimodal_raises(self):
        logger = logging.getLogger("test")
        config = AsyncMock()
        config.get_config = AsyncMock(return_value={
            "llm": [
                {
                    "provider": "openai",
                    "isDefault": True,
                    "isMultimodal": False,
                    "configuration": {"model": "gpt-4"},
                },
            ]
        })

        strategy = VLMOCRStrategy(logger, config)
        with pytest.raises(MultimodalModelNotConfiguredError, match="No multimodal LLM found"):
            await strategy._get_multimodal_llm()

    @pytest.mark.asyncio
    async def test_no_llm_configs_raises(self):
        logger = logging.getLogger("test")
        config = AsyncMock()
        config.get_config = AsyncMock(return_value={"llm": []})

        strategy = VLMOCRStrategy(logger, config)
        # Settings read and holding no model at all: the same fact as no multimodal one.
        with pytest.raises(MultimodalModelNotConfiguredError, match="No LLM configurations found"):
            await strategy._get_multimodal_llm()
        # Read strictly, so an empty list cannot be a store that failed to answer.
        assert any(c.kwargs.get("raise_on_error") is True for c in config.get_config.await_args_list)

    @pytest.mark.asyncio
    async def test_a_settings_store_that_cannot_be_read_stays_retryable(self) -> None:
        logger = logging.getLogger("test")
        config = AsyncMock()
        config.get_config = AsyncMock(side_effect=ConnectionError("etcd unreachable"))

        strategy = VLMOCRStrategy(logger, config)
        with pytest.raises(AISettingsUnavailableError) as exc_info:
            await strategy._get_multimodal_llm()
        # Not a DocumentProcessingError, which the classifier treats as final;
        # the store's own error stays the cause.
        assert not isinstance(exc_info.value, DocumentProcessingError)
        assert isinstance(exc_info.value.__cause__, ConnectionError)
        assert MessageErrorClassifier.classify_by_exception(exc_info.value) == MessageErrorType.TRANSIENT

    @pytest.mark.asyncio
    async def test_a_placement_rule_that_cannot_be_read_is_raised_as_the_outage(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Not wrapped in a plain DocumentProcessingError, which the parsing service answered 500 (re-sent, breaker charged)."""
        from app.utils.llm import PLACEMENT_UNREADABLE, LLMUnavailableError
        from harness_core.access.errors import AccessPolicyUnavailable
        from tests.support.model_placement import placement_unreadable

        placement_unreadable(monkeypatch)
        config = AsyncMock()
        config.get_config = AsyncMock(return_value={"llm": [
            {"provider": "openai", "isDefault": True, "isMultimodal": True, "configuration": {"model": "gpt-4o"}},
        ]})

        with pytest.raises(LLMUnavailableError) as exc_info:
            await VLMOCRStrategy(logging.getLogger("test"), config)._get_multimodal_llm()
        assert not isinstance(exc_info.value, DocumentProcessingError)
        assert str(exc_info.value) == PLACEMENT_UNREADABLE
        assert isinstance(exc_info.value.__cause__, AccessPolicyUnavailable)

    @pytest.mark.asyncio
    async def test_a_model_client_that_cannot_be_built_is_still_a_processing_error(self) -> None:
        """Not an outage: keeps the wrapper and its final verdict."""
        config = AsyncMock()
        config.get_config = AsyncMock(return_value={"llm": [
            {"provider": "openai", "isDefault": True, "isMultimodal": True, "configuration": {"model": "gpt-4o"}},
        ]})

        with patch("app.utils.llm.get_generator_model_async", AsyncMock(side_effect=KeyError("model"))), \
                pytest.raises(DocumentProcessingError, match="Failed to get multimodal LLM") as exc_info:
            await VLMOCRStrategy(logging.getLogger("test"), config)._get_multimodal_llm()
        assert type(exc_info.value) is DocumentProcessingError
        assert MessageErrorClassifier.classify_by_exception(exc_info.value) == MessageErrorType.TERMINAL


# ============================================================================
# _call_llm_for_markdown - generic code block wrapper
# ============================================================================


class TestCallLLMForMarkdown:
    @pytest.mark.asyncio
    async def test_measurement_asterisks_are_preserved_as_multiplication(self):
        logger = logging.getLogger("test")
        strategy = VLMOCRStrategy(logger, MagicMock())

        mock_response = MagicMock()
        mock_response.content = "| Dimensions | 30mm*30mm*33mm (w/o lens) |"
        strategy.llm = AsyncMock()
        strategy.llm.ainvoke = AsyncMock(return_value=mock_response)

        result = await strategy._call_llm_for_markdown("data:image/png;base64,abc", 1)

        assert result == "| Dimensions | 30mm×30mm×33mm (w/o lens) |"

    @pytest.mark.asyncio
    async def test_identifier_asterisks_are_not_changed(self):
        logger = logging.getLogger("test")
        strategy = VLMOCRStrategy(logger, MagicMock())

        mock_response = MagicMock()
        mock_response.content = "Identifiers AB*12 and note*1"
        strategy.llm = AsyncMock()
        strategy.llm.ainvoke = AsyncMock(return_value=mock_response)

        result = await strategy._call_llm_for_markdown("data:image/png;base64,abc", 1)

        assert result == "Identifiers AB*12 and note*1"

    @pytest.mark.asyncio
    async def test_qwen_openai_compatible_ocr_is_bounded_and_non_thinking(self):
        logger = logging.getLogger("test")
        strategy = VLMOCRStrategy(logger, MagicMock())
        strategy.llm_config = {
            "provider": "openAICompatible",
            "configuration": {"model": "Qwen/Qwen3-VL-8B-Instruct"},
        }

        mock_response = MagicMock()
        mock_response.content = "# Header"
        strategy.llm = AsyncMock()
        strategy.llm.ainvoke = AsyncMock(return_value=mock_response)

        await strategy._call_llm_for_markdown("data:image/png;base64,abc", 1)

        _, kwargs = strategy.llm.ainvoke.await_args
        assert kwargs == {
            "config": get_llm_invoke_config(strategy.llm),
            "max_tokens": 4096,
            "temperature": 0,
            "extra_body": {
                "chat_template_kwargs": {"enable_thinking": False},
            },
        }

    @pytest.mark.asyncio
    async def test_other_openai_compatible_ocr_uses_standard_options(self):
        logger = logging.getLogger("test")
        strategy = VLMOCRStrategy(logger, MagicMock())
        strategy.llm_config = {
            "provider": "openAICompatible",
            "configuration": {"model": "other/model"},
        }

        mock_response = MagicMock()
        mock_response.content = "# Header"
        strategy.llm = AsyncMock()
        strategy.llm.ainvoke = AsyncMock(return_value=mock_response)

        await strategy._call_llm_for_markdown("data:image/png;base64,abc", 1)

        _, kwargs = strategy.llm.ainvoke.await_args
        assert kwargs == {
            "config": get_llm_invoke_config(strategy.llm),
            "max_tokens": 4096,
            "temperature": 0,
        }

    @pytest.mark.asyncio
    async def test_openai_compatible_ocr_sends_no_temperature_to_a_model_that_refuses_it(self) -> None:
        logger = logging.getLogger("test")
        strategy = VLMOCRStrategy(logger, MagicMock())
        strategy.llm_config = {
            "provider": "openAICompatible",
            "configuration": {"model": "claude-opus-5-5"},
        }

        mock_response = MagicMock()
        mock_response.content = "# Header"
        strategy.llm = AsyncMock()
        strategy.llm.ainvoke = AsyncMock(return_value=mock_response)

        await strategy._call_llm_for_markdown("data:image/png;base64,abc", 1)

        _, kwargs = strategy.llm.ainvoke.await_args
        assert "temperature" not in kwargs

    @pytest.mark.parametrize(("models", "expected"), [
        ("Qwen/Qwen3-VL-8B-Instruct,claude-opus-5-5", {
            "max_tokens": 4096, "temperature": 0, "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
        }),
        ("claude-opus-5-5, Qwen/Qwen3-VL-8B-Instruct", {"max_tokens": 4096}),
    ])
    def test_openai_compatible_ocr_options_follow_the_first_model_of_a_list(self, models: str, expected: dict) -> None:
        """The call goes to the first model only, so a later one must not change its options."""
        strategy = VLMOCRStrategy(logging.getLogger("test"), MagicMock())
        strategy.llm_config = {"provider": "openAICompatible", "configuration": {"model": models}}

        assert strategy._invoke_kwargs() == expected

    @pytest.mark.asyncio
    async def test_truncated_response_is_rejected(self):
        logger = logging.getLogger("test")
        strategy = VLMOCRStrategy(logger, MagicMock())

        mock_response = MagicMock()
        mock_response.content = "| incomplete table"
        mock_response.response_metadata = {"finish_reason": "length"}
        strategy.llm = AsyncMock()
        strategy.llm.ainvoke = AsyncMock(return_value=mock_response)

        with pytest.raises(DocumentProcessingError, match="output was truncated"):
            await strategy._call_llm_for_markdown("data:image/png;base64,abc", 1)

    @pytest.mark.asyncio
    async def test_generic_code_block_stripped(self):
        logger = logging.getLogger("test")
        config = MagicMock()
        strategy = VLMOCRStrategy(logger, config)

        mock_response = MagicMock()
        mock_response.content = "```\n# Header\nSome content\n```"

        strategy.llm = AsyncMock()
        strategy.llm.ainvoke = AsyncMock(return_value=mock_response)

        result = await strategy._call_llm_for_markdown("data:image/png;base64,abc", 1)
        assert result == "# Header\nSome content"

    @pytest.mark.asyncio
    async def test_markdown_code_block_stripped(self):
        logger = logging.getLogger("test")
        config = MagicMock()
        strategy = VLMOCRStrategy(logger, config)

        mock_response = MagicMock()
        mock_response.content = "```markdown\n# Header\n```"

        strategy.llm = AsyncMock()
        strategy.llm.ainvoke = AsyncMock(return_value=mock_response)

        result = await strategy._call_llm_for_markdown("data:image/png;base64,abc", 1)
        assert result == "# Header"

    @pytest.mark.asyncio
    async def test_llm_exception(self):
        logger = logging.getLogger("test")
        config = MagicMock()
        strategy = VLMOCRStrategy(logger, config)

        strategy.llm = AsyncMock()
        strategy.llm.ainvoke = AsyncMock(side_effect=Exception("LLM error"))

        with pytest.raises(Exception, match="LLM error"):
            await strategy._call_llm_for_markdown("data:image/png;base64,abc", 1)

    @pytest.mark.asyncio
    async def test_list_content_blocks_coerced_to_text(self):
        """Gemini returns content as a list of blocks; it must not crash on .strip()."""
        logger = logging.getLogger("test")
        config = MagicMock()
        strategy = VLMOCRStrategy(logger, config)

        mock_response = MagicMock()
        mock_response.content = [
            {"type": "text", "text": "# Header\n"},
            {"type": "text", "text": "Some content"},
        ]

        strategy.llm = AsyncMock()
        strategy.llm.ainvoke = AsyncMock(return_value=mock_response)

        result = await strategy._call_llm_for_markdown("data:image/png;base64,abc", 1)
        assert result == "# Header\nSome content"

    @pytest.mark.asyncio
    async def test_list_content_with_code_fence_coerced_and_stripped(self):
        logger = logging.getLogger("test")
        config = MagicMock()
        strategy = VLMOCRStrategy(logger, config)

        mock_response = MagicMock()
        mock_response.content = ["```markdown\n# Title\n```"]

        strategy.llm = AsyncMock()
        strategy.llm.ainvoke = AsyncMock(return_value=mock_response)

        result = await strategy._call_llm_for_markdown("data:image/png;base64,abc", 1)
        assert result == "# Title"

    def test_coerce_content_to_text_variants(self):
        assert VLMOCRStrategy._coerce_content_to_text("plain") == "plain"
        assert VLMOCRStrategy._coerce_content_to_text(None) == ""
        assert (
            VLMOCRStrategy._coerce_content_to_text(["a", {"type": "text", "text": "b"}])
            == "ab"
        )
        # Non-text blocks (e.g. image parts) are ignored, not stringified.
        assert (
            VLMOCRStrategy._coerce_content_to_text(
                [{"type": "image_url", "image_url": {"url": "x"}}, {"type": "text", "text": "ok"}]
            )
            == "ok"
        )


# ============================================================================
# _preprocess_document - retry and cancellation
# ============================================================================


class TestPreprocessDocument:
    @pytest.mark.asyncio
    async def test_retry_on_failure(self):
        """Test retry logic in _preprocess_document."""
        logger = logging.getLogger("test")
        config = MagicMock()
        strategy = VLMOCRStrategy(logger, config)

        # Simulate a document with 1 page
        mock_page = MagicMock()
        strategy.doc = MagicMock()
        strategy.doc.pages = [mock_page]

        call_count = 0

        async def mock_process_page(page, page_number=None):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise Exception("Temporary failure")
            return {"page_number": 1, "markdown": "# Page 1", "width": 100, "height": 200}

        with patch.object(
            strategy, "_preload_page_images", new_callable=AsyncMock
        ), patch.object(strategy, "process_page", side_effect=mock_process_page):
            result = await strategy._preprocess_document()
            assert result["total_pages"] == 1
            assert call_count == 2  # 1 failure + 1 success

    @pytest.mark.asyncio
    async def test_a_page_that_keeps_failing_is_indexed_empty(self) -> None:
        """One page the model cannot read does not cost the document."""
        strategy = VLMOCRStrategy(logging.getLogger("test"), MagicMock())
        strategy.doc = MagicMock()
        strategy.doc.pages = [MagicMock(), MagicMock()]

        async def mock_process_page(page: object, page_number: int | None = None) -> dict[str, object]:
            if page_number == 2:
                raise Exception("Persistent failure")
            return {"page_number": page_number, "markdown": "# Page 1", "width": 100, "height": 200}

        with patch.object(
            strategy, "_preload_page_images", new_callable=AsyncMock
        ), patch.object(strategy, "process_page", side_effect=mock_process_page):
            result = await strategy._preprocess_document()
        assert result["total_pages"] == 2
        assert [page["markdown"] for page in result["pages"]] == ["# Page 1", ""]

    @pytest.mark.asyncio
    async def test_a_document_no_page_of_which_can_be_read_fails(self) -> None:
        """Every page failing alike is systemic, not one bad page: the record fails and is retried."""
        strategy = VLMOCRStrategy(logging.getLogger("test"), MagicMock())
        strategy.doc = MagicMock()
        strategy.doc.pages = [MagicMock(), MagicMock()]

        async def broken(page: object, page_number: int | None = None) -> dict[str, object]:
            raise ValueError("no rendered image for the page")

        with patch.object(strategy, "_preload_page_images", new_callable=AsyncMock), patch.object(
            strategy, "process_page", side_effect=broken
        ):
            with pytest.raises(ValueError, match="no rendered image"):
                await strategy._preprocess_document()

    @pytest.mark.asyncio
    async def test_a_final_error_is_not_retried(self) -> None:
        logger = logging.getLogger("test")
        strategy = VLMOCRStrategy(logger, MagicMock())
        strategy.doc = MagicMock()
        strategy.doc.pages = [MagicMock()]

        mock_process = AsyncMock(
            side_effect=NonRetryableError("capped")
        )

        with patch.object(
            strategy, "_preload_page_images", new_callable=AsyncMock
        ), patch.object(strategy, "process_page", mock_process):
            with pytest.raises(NonRetryableError):
                await strategy._preprocess_document()

        assert mock_process.await_count == 1

    @pytest.mark.asyncio
    async def test_a_provider_outage_fails_the_document_to_retry_it_whole(self) -> None:
        """Blank pages would index an empty document; the record fails and is retried."""
        from app.services.llm_gateway.gateway import ProviderUnavailableError
        from app.utils.llm import LLMUnavailableError

        strategy = VLMOCRStrategy(logging.getLogger("test"), MagicMock())
        strategy.doc = MagicMock()
        strategy.doc.pages = [MagicMock()]
        calls = 0

        async def down(page: object, page_number: int | None = None) -> None:
            nonlocal calls
            calls += 1
            raise ProviderUnavailableError("provider down", provider="p")

        with patch.object(strategy, "_preload_page_images", new_callable=AsyncMock), patch.object(
            strategy, "process_page", side_effect=down
        ):
            with pytest.raises(LLMUnavailableError):
                await strategy._preprocess_document()
        assert calls == 1


# ============================================================================
# load_document exception
# ============================================================================


class TestLoadDocument:
    @pytest.mark.asyncio
    async def test_load_document_unlinks_temp_file(self):
        """Temp PDF path is removed after load_document completes."""
        import os

        logger = logging.getLogger("test")
        config = MagicMock()
        strategy = VLMOCRStrategy(logger, config)

        mock_doc = MagicMock()
        mock_doc.pages = [MagicMock()]
        temp_path = "/tmp/pipeshub_vlm_test.pdf"

        with patch(
            "app.modules.parsers.pdf.vlm_ocr_strategy.tempfile.NamedTemporaryFile"
        ) as mock_tmp, patch(
            "app.modules.parsers.pdf.vlm_ocr_strategy.pdfplumber.open",
            return_value=mock_doc,
        ), patch(
            "app.modules.parsers.pdf.vlm_ocr_strategy.os.unlink"
        ) as mock_unlink, patch.object(
            strategy,
            "_get_multimodal_llm",
            new_callable=AsyncMock,
            return_value=MagicMock(),
        ), patch.object(
            strategy,
            "_preprocess_document",
            new_callable=AsyncMock,
            return_value={"pages": [], "markdown": "", "total_pages": 1},
        ):
            mock_file = MagicMock()
            mock_file.name = temp_path
            mock_tmp.return_value = mock_file
            await strategy.load_document(b"fake pdf content")

        mock_unlink.assert_called_once_with(temp_path)
        assert strategy._pdf_path is None
        assert strategy._page_images == {}

    @pytest.mark.asyncio
    async def test_load_document_exception(self):
        logger = logging.getLogger("test")
        config = MagicMock()
        strategy = VLMOCRStrategy(logger, config)

        def _boom(_stream):
            raise Exception("PDF parse error")

        with patch(
            "app.modules.parsers.pdf.vlm_ocr_strategy.pdfplumber.open",
            side_effect=_boom,
        ):
            with pytest.raises(Exception, match="PDF parse error"):
                await strategy.load_document(b"fake_pdf_content")


class TestUnsavedAiSettings:
    @pytest.mark.asyncio
    async def test_an_org_that_never_saved_ai_settings_gets_a_readable_error(self) -> None:
        """get_config returns None until settings are saved; that must not surface as an AttributeError."""
        strategy = VLMOCRStrategy(logging.getLogger("test"), MagicMock())
        strategy.config.get_config = AsyncMock(return_value=None)
        with patch(
            "app.modules.parsers.pdf.vlm_ocr_strategy.get_llm_for_role", AsyncMock(side_effect=ValueError("no llm"))
        ):
            with pytest.raises(DocumentProcessingError, match="No LLM configurations found"):
                await strategy._get_multimodal_llm()
