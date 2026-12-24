import asyncio
import base64
import contextlib
import contextvars
import logging
import os
import re
import tempfile
import threading
import zlib
from io import BytesIO
from typing import TYPE_CHECKING, Any, Dict, Optional, cast

import numpy as np
import pdfplumber
from langchain.chat_models.base import BaseChatModel
from langchain_core.messages import HumanMessage
from PIL import Image

from app.core.org_context import spawn_in_request
from app.exceptions.indexing_exceptions import (
    AISettingsUnavailableError,
    DocumentProcessingError,
    MultimodalModelNotConfiguredError,
)
from app.exceptions.non_retryable import NonRetryableError
from app.modules.parsers.pdf.ocr_handler import OCRStrategy
from app.modules.parsers.pdf.pdf_rasterizer import (
    cancel_on,
    render_batch_from_path_sync,
)
from app.services.llm_gateway.gateway import get_llm_gateway, provider_key
from app.services.paid_cache import NotCached, cache_key, paid_cache_for
from app.services.paid_cache.keys import KIND_OCR_PAGE, sha256_hex
from app.services.paid_calls.interface import PaidCallFailed, PaidCallsLeaves
from app.services.paid_calls.tripwire import PaidCallOutsideCore
from app.utils.aimodels import (
    INDEXING_SDK_RETRIES,
    LLMProvider,
    coerce_message_content_to_text,
    is_multimodal_llm,
)
from app.utils.env_config import env_int, env_positive_int
from app.utils.error_class import (
    classify_error,
    log_failure,
    model_key_level,
)
from app.utils.is_truncated import is_truncated
from app.utils.llm import (
    LLMUnavailableError,
    build_chat_model,
    get_llm_for_role,
    load_ai_models,
)
from app.utils.opik import get_llm_invoke_config

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.config.configuration_service import ConfigurationService

# Every page is one model call, so a longer scan is refused rather than read at any cost.
MAX_PAGES_ENV = "VLM_OCR_MAX_PAGES"
DEFAULT_MAX_PAGES = 500


def vlm_ocr_max_pages() -> int:
    return max(1, env_int(MAX_PAGES_ENV, DEFAULT_MAX_PAGES))



# A cut-off page is resent once at this cap (OpenAI-compatible endpoints only), leaving this much of the context for the input.
RETRY_OUTPUT_TOKENS_ENV = "VLM_OCR_MAX_OUTPUT_TOKENS_RETRY"
DEFAULT_RETRY_OUTPUT_TOKENS = 16384
CONTEXT_INPUT_HEADROOM = 8192
# A text layer shorter than this says too little to stand in for a page (``needs_ocr``'s MIN_TEXT_LENGTH).
MIN_TEXT_LAYER_CHARS = 100
# The split row is the one with the least ink in this middle band of the page.
SPLIT_BAND = (0.3, 0.7)


class VlmOutputTruncated(DocumentProcessingError):
    """The model's answer for a page was cut off at its output-token cap. ``partial`` is the cleaned text it gave;
    ``usage`` the provider's output and reasoning token counts, where it reported them."""

    def __init__(self, message: str, partial: str = "", usage: dict[str, int] | None = None) -> None:
        super().__init__(message)
        self.partial = partial
        self.usage = usage or {}
        #: Set when the answer came from the trusted core: whether a larger resend is possible for the model
        #: (the parsing process cannot know; ``None`` for an answer this process produced itself).
        self.resend_possible: bool | None = None
        #: Set with ``resend_possible``: whether core's answer cost a provider request.
        self.sent: bool = False


def _output_usage(response: object) -> dict[str, int]:
    """``output_tokens`` and ``reasoning_tokens`` from a reply's usage, each only when the provider reported it."""
    usage = getattr(response, "usage_metadata", None)
    if not isinstance(usage, dict):
        return {}
    details = usage.get("output_token_details")
    counts = {
        "output_tokens": usage.get("output_tokens"),
        "reasoning_tokens": details.get("reasoning") if isinstance(details, dict) else None,
    }
    return {name: value for name, value in counts.items() if isinstance(value, int) and not isinstance(value, bool)}


def _lines_repeat_at_end(lines: list[str]) -> tuple[int, int]:
    """``(unit, copies)`` of the shortest run of lines (up to 8) repeated at least 3 times at the end, else ``(0, 0)``."""
    stripped = [line.strip() for line in lines]
    total = len(stripped)
    for unit in range(1, 9):
        if total < 3 * unit:
            break
        tail = stripped[total - unit:]
        copies = 1
        while (copies + 1) * unit <= total and stripped[total - (copies + 1) * unit:total - copies * unit] == tail:
            copies += 1
        if copies >= 3:
            return unit, copies
    return 0, 0


def _tail_repeats(text: str) -> bool:
    """Whether a cut-off answer ends in a loop (the model repeating itself until the cap), not in dense content."""
    if _lines_repeat_at_end([line for line in text.split("\n")[:-1] if line.strip()])[1]:
        return True
    return _compresses_like_a_loop(text[-2000:], 1000)


def _compresses_like_a_loop(text: str, min_length: int) -> bool:
    """A loop within one line (or of near-identical lines) compresses far better than any page of text does."""
    raw = text.encode()
    return len(raw) >= min_length and len(zlib.compress(raw)) < 0.1 * len(raw)


def _trim_partial(text: str) -> str:
    """The part of a cut-off answer that can be indexed: without the line the cut fell in, an unfinished table row, or a
    repeating tail. Output that is mostly a loop is dropped whole."""
    lines = text.split("\n")[:-1]
    while lines and lines[-1].lstrip().startswith("|") and not lines[-1].rstrip().endswith("|"):
        lines.pop()
    while lines and not lines[-1].strip():
        lines.pop()
    before = len("\n".join(lines))
    while lines and _compresses_like_a_loop(lines[-1], 200):
        lines.pop()
    unit, copies = _lines_repeat_at_end(lines)
    if copies:
        lines = lines[:len(lines) - (copies - 1) * unit]
    kept = "\n".join(lines).strip()
    return "" if before and (before - len(kept)) * 2 > before else kept


def _png_data_url(image: Image.Image) -> str:
    buf = BytesIO()
    image.save(buf, format="PNG")
    return f"data:image/png;base64,{base64.b64encode(buf.getvalue()).decode('utf-8')}"


def _split_page_image(data_url: str) -> tuple[str, str]:
    """The page image as top and bottom halves, cut at the row with the least ink in the middle of the page.

    shortcut: a cut on a low-ink row splits no text line, but the bottom half of a table loses its header row, a two-column
    page reads top-left, top-right, bottom-left, bottom-right, and a page scanned sideways (no /Rotate) is cut across its
    lines. All of these still index the page's words; a layout-aware split would need region detection.
    """
    raw = base64.b64decode(data_url.split(",", 1)[1])
    with Image.open(BytesIO(raw)) as image:
        image.load()
        width, height = image.size
        ink = 255 - np.asarray(image.convert("L"), dtype=np.int64)
        low, high = int(height * SPLIT_BAND[0]), max(int(height * SPLIT_BAND[1]), int(height * SPLIT_BAND[0]) + 1)
        cut = low + int(ink[low:high].sum(axis=1).argmin())
        return _png_data_url(image.crop((0, 0, width, cut))), _png_data_url(image.crop((0, cut, width, height)))


def _context_length(llm_config: dict[str, Any]) -> int | None:
    """The context window an admin set, in either shape the config manager sends; None when unset or unusable."""
    for source in (llm_config, llm_config.get("configuration") or {}):
        raw = source.get("contextLength")
        if raw in (None, ""):
            continue
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None
    return None


def _without_frames(error: BaseException) -> BaseException:
    """Drop the tracebacks of *error* and of every exception chained to it.

    A traceback keeps the frames of the failed call alive, and those frames hold
    the page image; ``with_traceback(None)`` alone leaves ``__cause__`` and
    ``__context__`` holding theirs.
    """
    pending: list[BaseException] = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        current.__traceback__ = None
        pending.extend(e for e in (current.__cause__, current.__context__) if e is not None)
    return error


class _RenderSink:
    """Where a pool thread hands over rendered pages.

    The thread keeps its job and arguments until it next runs, which can be after
    the awaiting coroutine has moved on or been cancelled; a render can even finish
    after that. Images passed back as a result or kept in a plain dict would stay
    alive there. Once closed, the sink holds nothing and takes nothing.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pages: dict[int, str] = {}
        self._closed = False

    def put(self, pages: dict[int, str]) -> None:
        with self._lock:
            if not self._closed:
                self._pages.update(pages)

    def close(self) -> dict[int, str]:
        with self._lock:
            self._closed = True
            pages, self._pages = self._pages, {}
        return pages

class VLMOCRStrategy(OCRStrategy):
    """OCR strategy that uses Vision Language Models to convert PDF pages to markdown"""

    # Concurrency limit for processing pages
    CONCURRENCY_LIMIT = int(os.getenv('CONCURRENCY_LIMIT', '10'))

    # Number of retry attempts for page processing (excluding the initial attempt)
    MAX_RETRY_ATTEMPTS = 2

    # False (the default): the first page a provider refuses for good (a ``NonRetryableError``) stops the whole
    # document, as whole-document OCR needs. True: that page alone is given up, listed in ``refused_pages`` and
    # left empty, and the other pages are still read. A refusal is not the unsent ``LLMUnavailableError``, which
    # always stops the run. Declared on the class too, because tests build strategies with ``__new__``.
    contain_page_refusals = False

    #: Core's page reader, for a record whose paid calls run in the trusted core: ``await remote_pages(image_base64,
    #: page_number, resend)`` returns ``(markdown, sent)`` or raises ``VlmOutputTruncated`` (with ``resend_possible``
    #: and ``sent``).
    #: ``None``: this process reads the page itself (today's route). Declared on the class too, because tests build
    #: strategies with ``__new__``.
    remote_pages: "Optional[Callable[[str, int, bool], Awaitable[tuple[str, bool]]]]" = None
    #: Awaited before each provider call this strategy makes (a cache miss), with the page number. The trusted core
    #: sets it to count the call against the grant's spend ceiling.
    provider_call_hook: "Optional[Callable[[int], Awaitable[None]]]" = None
    _remote_resend = False

    # Default DPI for rendering pages (configurable via RENDER_DPI env var)
    RENDER_DPI = int(os.getenv('RENDER_DPI', '200'))

    # Pages rendered per process-pool submission to cap worker memory usage.
    # At 200 DPI each page is ~11 MB as a numpy array; 20 pages ≈ 220 MB peak.
    PAGE_RENDER_BATCH_SIZE = int(os.getenv('PAGE_RENDER_BATCH_SIZE', '20'))
    MAX_OUTPUT_TOKENS = env_positive_int("VLM_OCR_MAX_OUTPUT_TOKENS", 4096)
    RETRY_MAX_OUTPUT_TOKENS = env_positive_int(RETRY_OUTPUT_TOKENS_ENV, DEFAULT_RETRY_OUTPUT_TOKENS)
    # The indexing role's effort. A reasoning model left at the factory default spends most of a page's output cap on
    # reasoning, and the page's text is cut off. The factory sends it only to a model flagged as reasoning.
    REASONING_EFFORT = "low"
    # pdfplumber pages of one document share its file: their text layers are read one at a time.
    _TEXT_LAYER_LOCK = threading.Lock()
    _MULTIPLICATION_ASTERISK = re.compile(
        r"(?<![0-9A-Za-z])(?P<left>\d[\dA-Za-z]*)\s*\*\s*(?=\d)"
    )
    # Default prompt template
    DEFAULT_PROMPT = """# Role
You are a precise document OCR specialist. Convert the provided document image to clean, accurate markdown.

# Core Instructions
1. **Extract all visible text** exactly as written—preserve spelling, punctuation, capitalization, and numbers verbatim
2. **Maintain reading order**: top-to-bottom, left-to-right (or appropriate order for multi-column layouts)
3. **Preserve document hierarchy** using markdown: `#` for titles, `##` for sections, `###` for subsections

# Formatting Rules

## Text Styling
- **Bold** for text that appears bold/emphasized
- *Italic* for italicized text
- `code` for monospaced/typed text

## Lists
- Use `-` for unordered lists
- Use `1.` for numbered lists
- Preserve nested indentation

## Tables
- Convert all tables to markdown table format
- Use `|` separators and `---` header dividers
- Align columns appropriately

## Images & Visual Elements
- Include ALL images, photos, diagrams, charts, logos, and illustrations
- Use format: `{{IMAGE: description}}`
- Place image placeholders in their correct reading order position within the document
- Descriptions should be informative and detailed:
  - For charts/graphs: include type, axis labels, legend info, and key data points
  - For diagrams: describe structure, flow direction, and labeled components
  - For logos: include company/brand name if identifiable
  - For photos: describe subject, setting, and relevant details
  - For decorative images: brief description is sufficient
- If the entire page is a single image with no text: `{{IMAGE: comprehensive description}}`

### Image Examples
- Logo: `{{IMAGE: Acme Corp logo - red triangle with company name below}}`
- Chart: `{{IMAGE: Bar chart showing Q1-Q4 revenue on x-axis, dollars in millions on y-axis, values ranging from $10M to $45M}}`
- Photo: `{{IMAGE: Team of five people gathered around conference table in modern office}}`
- Diagram: `{{IMAGE: Flowchart with 5 boxes connected by arrows showing approval process: Submit → Review → Approve → Implement → Complete}}`

## Special Elements
- Checkboxes: `[ ]` (unchecked) or `[x]` (checked)
- Preserve line breaks where semantically meaningful
- Represent horizontal rules as `---`

# Output
Return ONLY the extracted markdown. No preamble, no explanations, no commentary."""

    def __init__(
        self, logger: logging.Logger, config: "ConfigurationService", *, contain_page_refusals: bool = False,
        remote_pages: "Optional[Callable[[str, int, bool], Awaitable[tuple[str, bool]]]]" = None,
    ) -> None:
        """
        Initialize VLM OCR strategy

        Args:
            logger: Logger instance
            config: ConfigurationService instance
            contain_page_refusals: keep reading the other pages when the provider refuses one (see the class attribute)
        """
        super().__init__(logger)
        self.config = config
        self.contain_page_refusals = contain_page_refusals
        self.remote_pages = remote_pages
        self.doc = None
        self.llm = None
        self.llm_config = None
        self.document_analysis_result = None
        self._pdf_path = None
        self._page_images: Dict[int, str] = {}

    async def _create_llm_from_config(self, config: Dict[str, Any]) -> BaseChatModel:
        """Helper to create an LLM instance from a configuration dictionary, inside the org's region pin."""
        self.llm_config = config
        provider = config["provider"]
        model_string = config.get("configuration", {}).get("model")
        if model_string:
            model_names = [name.strip() for name in model_string.split(",") if name.strip()]
            model_name = model_names[0] if model_names else None
        else:
            model_name = None
        # The gateway is the one retry layer of a page's paid call: the SDK client repeats nothing.
        return await build_chat_model(
            self.config, provider, config, model_name,
            reasoning_effort=self.REASONING_EFFORT, sdk_retries=INDEXING_SDK_RETRIES,
        )

    async def _get_multimodal_llm(self) -> BaseChatModel:
        """
        Get a multimodal LLM for VLM OCR.

        Selection priority:
        1. Indexing role assignment, if the assigned model is multimodal.
        2. Default LLM, if it is multimodal.
        3. First available multimodal LLM.

        Returns:
            BaseChatModel: Multimodal LLM instance

        Raises:
            MultimodalModelNotConfiguredError: If no multimodal LLM is configured
            AISettingsUnavailableError: If the AI settings could not be read
            LLMUnavailableError: If the org's model placement rule could not be read
            DocumentProcessingError: If the model client could not be built
        """
        self.logger.debug("Getting multimodal LLM for VLM OCR")

        try:
            # 1. Check indexing role assignment first — use it if multimodal
            try:
                _, role_config = await get_llm_for_role(
                    self.config, "indexing", reasoning_effort=self.REASONING_EFFORT, sdk_retries=INDEXING_SDK_RETRIES,
                )
                if is_multimodal_llm(role_config):
                    self.logger.debug(
                        f"Using indexing-role LLM for VLM OCR: {role_config.get('provider')}"
                    )
                    return await self._create_llm_from_config(role_config)
            except Exception as e:
                # The scan below may still find a multimodal model; logged so a
                # role lookup that fails on every scanned page is visible.
                log_failure(
                    self.logger, "vlm_ocr.indexing_role_unresolved", e,
                    level=logging.WARNING, include_error_text=False,
                )

            # 2. Scan all LLM configs for the best multimodal candidate
            # `{}` until an admin saves AI settings. A store that cannot be read
            # raises instead: an outage, retried, never "no model is set up".
            try:
                ai_models = await load_ai_models(self.config, raise_on_error=True)
            except Exception as e:
                raise AISettingsUnavailableError(
                    "Could not read the workspace's AI settings",
                    details={"error": str(e)},
                ) from e
            raw_configs = ai_models.get("llm")
            llm_configs: list[dict[str, Any]] = (
                [cast("dict[str, Any]", c) for c in cast("list[object]", raw_configs) if isinstance(c, dict)]
                if isinstance(raw_configs, list)
                else []
            )

            if not llm_configs:
                # The settings were read and hold no model at all (a new org):
                # the same fact as holding no multimodal one.
                raise MultimodalModelNotConfiguredError(
                    "No LLM configurations found",
                    details={"required": "multimodal LLM"},
                )

            default_config = None
            first_multimodal_config = None

            for config in llm_configs:
                is_default = config.get("isDefault", False)
                is_multimodal = is_multimodal_llm(config)

                if is_default and is_multimodal:
                    self.logger.debug(f"Using default multimodal LLM: {config.get('provider')}")
                    return await self._create_llm_from_config(config)

                if is_default:
                    default_config = config

                if is_multimodal and first_multimodal_config is None:
                    first_multimodal_config = config

            if default_config:
                provider = default_config.get("provider", "unknown")
                model_string = default_config.get("configuration", {}).get("model", "unknown")
                self.logger.warning(
                    f"Default LLM does not support multimodal capabilities. "
                    f"Provider: {provider}, Model: {model_string}. "
                    f"Using first available multimodal LLM..."
                )

            if first_multimodal_config:
                return await self._create_llm_from_config(first_multimodal_config)

            error_msg = (
                "No multimodal LLM found in configuration. "
                "VLM OCR requires a multimodal LLM. Please configure at least one multimodal LLM."
            )
            raise MultimodalModelNotConfiguredError(
                error_msg,
                details={"required": "multimodal LLM"},
            )

        except (DocumentProcessingError, AISettingsUnavailableError, LLMUnavailableError):
            # An outage keeps its type: under a plain DocumentProcessingError the parse route answered it 500.
            raise
        except Exception as e:
            raise DocumentProcessingError(
                f"Failed to get multimodal LLM: {str(e)}",
                details={"error": str(e)},
            ) from e

    def _render_page_batch_to_base64(self, page_numbers: list[int]) -> Dict[int, str]:
        """Render a batch of pages via pdfplumber in an isolated worker process.

        Only the requested *page_numbers* are rasterised in one pool submission,
        keeping per-worker memory proportional to the batch size rather than the
        full document.
        """
        if not self._pdf_path:
            raise RuntimeError(
                "PDF source path not initialized; load_document must run first"
            )
        rendered_pages = render_batch_from_path_sync(
            self._pdf_path,
            page_numbers,
            self.RENDER_DPI,
        )
        page_images: Dict[int, str] = {}
        for page_number, (image_array, _) in rendered_pages.items():
            buf = BytesIO()
            Image.fromarray(image_array).save(buf, format="PNG")
            img_base64 = base64.b64encode(buf.getvalue()).decode("utf-8")
            page_images[page_number] = f"data:image/png;base64,{img_base64}"
        return page_images

    async def _preload_page_images(self, page_numbers: Optional[list[int]] = None) -> None:
        """Rasterise pages in batches to avoid OOM in the process-pool worker.

        With *page_numbers* only those pages are rendered and added to
        ``_page_images``; without it every page is rendered and kept.
        """
        total = len(self.doc.pages)
        wanted = page_numbers if page_numbers is not None else list(range(1, total + 1))
        batch_size = max(1, self.PAGE_RENDER_BATCH_SIZE)

        for start in range(0, len(wanted), batch_size):
            batch = wanted[start : start + batch_size]
            self.logger.debug(
                "Rendering page batch %d–%d of %d", batch[0], batch[-1], total
            )
            sink = _RenderSink()
            stop = threading.Event()
            try:
                # The thread copies this context, so its render can see the event.
                with cancel_on(stop):
                    await asyncio.to_thread(self._render_into, batch, sink)
                self._page_images.update(sink.close())
            except asyncio.CancelledError:
                # A thread cannot be cancelled; this tells a render waiting for a lane to leave.
                stop.set()
                raise
            finally:
                sink.close()

    def _render_into(self, page_numbers: list[int], sink: "_RenderSink") -> None:
        sink.put(self._render_page_batch_to_base64(page_numbers))

    _coerce_content_to_text = staticmethod(coerce_message_content_to_text)

    def _invoke_kwargs(self, max_tokens: int | None = None) -> dict[str, Any]:
        invoke_kwargs: dict[str, Any] = {}
        if (
            self.llm_config
            and self.llm_config.get("provider") == LLMProvider.OPENAI_COMPATIBLE.value
        ):
            invoke_kwargs = {
                "max_tokens": max_tokens or self.MAX_OUTPUT_TOKENS,
                "temperature": 0,
            }
            model_name = str(
                self.llm_config.get("configuration", {}).get("model", "")
            ).lower()
            if "qwen" in model_name:
                invoke_kwargs["extra_body"] = {
                    "chat_template_kwargs": {"enable_thinking": False},
                }
        return invoke_kwargs

    def _note_page_sent(self) -> None:
        """A request of this attempt reached the provider (a stored page result is not one)."""
        self._attempt_sent = True

    async def _send_page(self, image_base64: str, page_number: int, max_tokens: int | None = None) -> str:
        """One paid model call for a page, noting that it went out unless the provider refused it before sending."""
        if self.provider_call_hook is not None:
            await self.provider_call_hook(page_number)
        try:
            markdown = await self._ocr_page_with_model(image_base64, page_number, max_tokens)
        except LLMUnavailableError as error:
            if error.sent is not False:
                self._note_page_sent()
            raise
        except Exception:
            self._note_page_sent()
            raise
        self._note_page_sent()
        return markdown

    async def _call_llm_for_markdown(
        self, image_base64: str, page_number: int, max_tokens: int | None = None,
    ) -> str:
        """The page's markdown: the record's stored result for this page render, or one paid model call.

        A retry of a failed document, a replay, a replica race and a re-update of the same record all reach
        the same key (the page render's hash, the model, the prompt and the call's params), so a page that was
        read once is never paid for again. An empty page is returned but not stored.
        """
        if self.remote_pages is not None:
            return await self._remote_markdown(image_base64, page_number, max_tokens)
        llm = self.llm
        key = None if llm is None else cache_key(
            KIND_OCR_PAGE,
            llm=llm,
            prompt=self.DEFAULT_PROMPT,
            input_digest=sha256_hex(image_base64),
            params={**self._invoke_kwargs(max_tokens), "dpi": self.RENDER_DPI},
        )
        if key is None:
            return await self._send_page(image_base64, page_number, max_tokens)

        async def compute() -> "str | NotCached[str]":
            markdown = await self._send_page(image_base64, page_number, max_tokens)
            return markdown if markdown else NotCached(markdown)

        return await paid_cache_for(self.config, self.logger).get_or_compute(key, compute)

    async def _remote_markdown(self, image_base64: str, page_number: int, max_tokens: int | None) -> str:
        """The page read by the trusted core (the cache, the model and the gateway are its). A cut-off answer comes back
        as ``VlmOutputTruncated``, so ``read_page`` reads the page another way exactly as for a local call."""
        assert self.remote_pages is not None
        try:
            markdown, sent = await self.remote_pages(image_base64, page_number, max_tokens is not None)
        except VlmOutputTruncated as cut:
            self._remote_resend = bool(cut.resend_possible)
            if cut.sent:
                self._note_page_sent()
            raise
        except LLMUnavailableError as error:
            if error.sent is not False:
                self._note_page_sent()
            raise
        except PaidCallFailed:
            # Core's model call failed after it went out, as ``_send_page`` counts any failure of its own call.
            self._note_page_sent()
            raise
        if sent:
            # Core's provider request counts like this process's own; a page core served from its cache does not.
            self._note_page_sent()
        return markdown

    async def _ocr_page_with_model(self, image_base64: str, page_number: int, max_tokens: int | None = None) -> str:
        """One paid call: the page image to markdown."""
        # Format prompt with page number
        prompt = self.DEFAULT_PROMPT

        # Create multimodal message
        message = HumanMessage(
            content=[
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": image_base64}},
            ]
        )

        # Call LLM
        self.logger.debug(f"Calling LLM for page {page_number}")
        invoke_kwargs = self._invoke_kwargs(max_tokens)

        llm = self.llm
        if llm is None:
            raise DocumentProcessingError("VLM OCR has no model loaded")
        response = await get_llm_gateway().invoke(
            llm,
            [message],
            provider=provider_key(llm),
            call_site="vlm_ocr",
            config=get_llm_invoke_config(llm),
            **invoke_kwargs,
        )

        # Extract content. LangChain message content may be a plain string or
        # a list of content blocks (e.g. Gemini returns the latter), so coerce
        # to text before any string handling.
        raw_content = getattr(response, "content", response)
        markdown_content = self._coerce_content_to_text(raw_content)
        markdown_content = self._MULTIPLICATION_ASTERISK.sub(
            r"\g<left>×", markdown_content
        )

        # Clean up: Remove markdown code block wrapper if present
        markdown_content = markdown_content.strip()
        if markdown_content.startswith("```markdown"):
            markdown_content = markdown_content[len("```markdown"):].strip()
            if markdown_content.endswith("```"):
                markdown_content = markdown_content[:-3].strip()
        elif markdown_content.startswith("```"):
            # Handle generic code block wrapper
            markdown_content = markdown_content[3:].strip()
            if markdown_content.endswith("```"):
                markdown_content = markdown_content[:-3].strip()

        if is_truncated(response):
            # A cut-off answer is never stored (the result cache sees the raise), but its text may still be indexed.
            raise VlmOutputTruncated(
                f"VLM OCR output was truncated for page {page_number}", partial=markdown_content,
                usage=_output_usage(response),
            )

        self.logger.debug(f"Received markdown for page {page_number} ({len(markdown_content)} chars)")
        return markdown_content

    async def process_page(self, page, page_number: Optional[int] = None) -> Dict[str, Any]:
        """
        Process a single PDF page with VLM OCR

        Args:
            page: pdfplumber page object
            page_number: 1-based page number (derived from page if not provided)

        Returns:
            Dict containing page markdown and metadata
        """
        if page_number is None:
            page_number = page.page_number
        self.logger.debug(f"Processing page {page_number} with VLM OCR")

        image_base64 = self._page_images.get(page_number)
        if image_base64 is None:
            raise KeyError(f"No pre-rendered image for page {page_number}")
        markdown = await self._call_llm_for_markdown(image_base64, page_number)

        return {
            "page_number": page_number,
            "markdown": markdown,
            "width": page.width,
            "height": page.height,
        }

    def _retry_cap(self) -> int | None:
        """The cap of the one larger resend of a cut-off page, or None when there is none.

        Only an OpenAI-compatible call carries a per-call cap (``_invoke_kwargs``); other providers would get the same
        answer again. A configured context window bounds it, so the input still fits.
        """
        if self.remote_pages is not None:
            # Core knows the model; the cap itself is its choice. Any value stands for "a resend is possible".
            return self.RETRY_MAX_OUTPUT_TOKENS if self._remote_resend else None
        config = self.llm_config or {}
        if config.get("provider") != LLMProvider.OPENAI_COMPATIBLE.value:
            return None
        cap = self.RETRY_MAX_OUTPUT_TOKENS
        context = _context_length(config)
        if context is not None and context > 0:
            cap = min(cap, context - CONTEXT_INPUT_HEADROOM)
        return cap if cap > self.MAX_OUTPUT_TOKENS else None

    def _text_layer(self, page: Any) -> str:  # noqa: ANN401
        """The page's own text layer, when it is readable and long enough to stand in for the page; else ``""``."""
        with self._TEXT_LAYER_LOCK:
            try:
                if OCRStrategy.has_unreadable_text(page):
                    return ""
                text = page.extract_text()
            except Exception:
                return ""
        text = text.strip() if isinstance(text, str) else ""
        return text if len(text) >= MIN_TEXT_LAYER_CHARS else ""

    async def _read_halves(self, image_base64: str, page_number: int) -> "tuple[str, bool] | None":
        """The page read as two halves: ``(text, read whole)``, or None when the image could not be split."""
        try:
            halves = await asyncio.to_thread(_split_page_image, image_base64)
        except Exception as error:
            log_failure(self.logger, "vlm_ocr.page_split_failed", error, include_error_text=False, page=page_number)
            return None
        texts: list[str] = []
        whole = True
        for half in halves:
            try:
                texts.append(await self._call_llm_for_markdown(half, page_number))
            except (NonRetryableError, LLMUnavailableError):
                raise
            except VlmOutputTruncated as cut:
                texts.append(_trim_partial(cut.partial))
                whole = False
            except Exception as error:
                log_failure(self.logger, "vlm_ocr.page_half_failed", error, include_error_text=False, page=page_number)
                whole = False
        return "\n\n".join(text for text in texts if text), whole

    async def _read_cut_off_page(self, page: Any, page_number: int, cut: VlmOutputTruncated) -> "tuple[str, bool]":  # noqa: ANN401
        """A page whose answer was cut off at the output cap: ``(its text, read whole)``.

        Tried in order: one resend at a larger cap (when there is one and the cut-off answer is not a loop, which fills any
        cap and would only run into the client timeout), the page in two halves, then the longer of what the halves read
        and the page's text layer, and last the cut-off answers trimmed of their incomplete end.

        shortcut: a page that ends partial is not cached, so every reindex of the record pays its sends again; storing
        partial results would need a cache entry that says it is partial.
        """
        partials = [cut.partial]
        image = self._page_images.get(page_number)
        cap = self._retry_cap()
        loops = _tail_repeats(cut.partial)
        self.logger.warning(
            "vlm_ocr.page_truncated",
            extra={"page": page_number, "tail_repeats": loops, "resend": bool(cap and not loops), **cut.usage},
        )
        if image is not None and cap is not None and not loops:
            try:
                markdown = await self._call_llm_for_markdown(image, page_number, max_tokens=cap)
                # The first send ran into the cap, so the page has text: an empty answer is not a read.
                if markdown:
                    return markdown, True
            except (NonRetryableError, LLMUnavailableError):
                raise
            except VlmOutputTruncated as again:
                partials.append(again.partial)
            except Exception as error:
                # A server that refuses the larger cap (a 400 on prompt + max_tokens over its context) still gets the halves.
                log_failure(self.logger, "vlm_ocr.page_resend_failed", error, include_error_text=False, page=page_number)
        read = ""
        if image is not None:
            halves = await self._read_halves(image, page_number)
            if halves is not None:
                read, whole = halves
                if whole and read:
                    return read, True
        # The halves read in part, or not at all: the page's own text layer may hold more of it.
        best = max(read, await asyncio.to_thread(self._text_layer, page), key=len)
        if best:
            return best, False
        trimmed = [kept for kept in map(_trim_partial, partials) if kept]
        return (max(trimmed, key=len) if trimmed else ""), False

    async def _preprocess_document(self) -> Dict[str, Any]:
        """
        Process all pages concurrently with semaphore limiting

        Returns:
            Dict containing pages with markdown and metadata
        """
        pages = self.doc.pages
        self._attempt_sent = False
        self.logger.debug(f"Processing {len(pages)} pages with VLM OCR (concurrency: {self.CONCURRENCY_LIMIT})")

        semaphore = asyncio.Semaphore(self.CONCURRENCY_LIMIT)
        # Pages that yielded no text at all. Only a count and the last error, without its frames, are kept, so failed
        # pages keep no images.
        unreadable_count = 0
        # Pages not read whole (no text, or only part of it): the record's note names them.
        unreadable_pages: list[int] = []
        # Pages the provider refused for good (only when ``contain_page_refusals``), and the class names of the failures.
        refused_pages: list[int] = []
        failure_classes: list[str] = []
        # A page's failed attempt that is not a provider refusal was answered or timed out on the wire: a request went out.
        retried_after_send = False
        last_unreadable: Exception | None = None

        def unread(page: object, page_number: int, markdown: str, error: Exception) -> dict[str, Any]:
            nonlocal unreadable_count, last_unreadable
            unreadable_pages.append(page_number)
            failure_classes.append(type(error).__name__)
            if not markdown:
                unreadable_count += 1
                _without_frames(error)
                last_unreadable = error
            return {
                "page_number": page_number,
                "markdown": markdown,
                "width": getattr(page, "width", None),
                "height": getattr(page, "height", None),
            }

        async def process_page_with_retry(page: object, page_number: int) -> dict[str, Any]:
            """One page, and with ``contain_page_refusals`` a refusal from any path of its call gives up that page only."""
            try:
                return await read_page(page, page_number)
            except NonRetryableError as refusal:
                if not self.contain_page_refusals or isinstance(refusal, PaidCallsLeaves | PaidCallOutsideCore):
                    raise
                _without_frames(refusal)
                refused_pages.append(page_number)
                failure_classes.append(type(refusal).__name__)
                self._page_images.pop(page_number, None)
                return {
                    "page_number": page_number,
                    "markdown": "",
                    "width": getattr(page, "width", None),
                    "height": getattr(page, "height", None),
                }

        async def read_page(page: object, page_number: int) -> dict[str, Any]:
            """Process page with retry logic (3 total attempts); a cut-off page is read another way instead."""
            nonlocal retried_after_send
            async with semaphore:
                for attempt in range(self.MAX_RETRY_ATTEMPTS + 1):
                    try:
                        result = await self.process_page(page, page_number)
                        # The page is done: free its image now, not when the batch ends.
                        self._page_images.pop(page_number, None)
                        return result
                    except (NonRetryableError, LLMUnavailableError):
                        # A provider that is down, or a call that must not be retried: blank pages
                        # would index an empty document, so the record fails as a whole.
                        raise
                    except VlmOutputTruncated as cut:
                        # The same send comes back cut off again: the page is read another way, never just resent.
                        retried_after_send = True
                        markdown, whole = await self._read_cut_off_page(page, page_number, cut)
                        if whole:
                            return {
                                "page_number": page_number,
                                "markdown": markdown,
                                "width": getattr(page, "width", None),
                                "height": getattr(page, "height", None),
                            }
                        log_failure(
                            self.logger, "vlm_ocr.page_failed", cut, include_error_text=False,
                            page=page_number, attempts=attempt + 1, partial=bool(markdown),
                        )
                        return unread(page, page_number, markdown, cut)
                    except Exception as e:
                        retried_after_send = True
                        if attempt < self.MAX_RETRY_ATTEMPTS:
                            self.logger.warning(
                                "VLM OCR page %d failed (attempt %d of %d); retrying",
                                page_number, attempt + 1, self.MAX_RETRY_ATTEMPTS + 1,
                                extra={"error_type": type(e).__name__},
                            )
                        else:
                            # One page the model cannot read must not cost the document.
                            log_failure(
                                self.logger, "vlm_ocr.page_failed", e, include_error_text=False,
                                level=model_key_level(classify_error(e)), page=page_number, attempts=attempt + 1,
                            )
                            return unread(page, page_number, "", e)
                raise AssertionError("unreachable: the last attempt returns")

        # Rolling window: at most `window` rendered page images are alive at once
        # (PAGE_RENDER_BATCH_SIZE). A producer renders pages in order as window slots
        # free up; CONCURRENCY_LIMIT workers take pages as soon as they are rendered, so
        # a slow page never holds up the others. A slot is freed when the page's image is
        # dropped (its call succeeded or it was given up).
        window = max(1, self.PAGE_RENDER_BATCH_SIZE)
        # A render hands the parent its pages as arrays (up to 30 MB each) until they are
        # encoded, so a chunk is capped at the default's 5 pages: a raised window then keeps
        # more encoded images alive, never more arrays, and the parent's 0.5 GiB estimate holds.
        render_chunk = max(1, min(window // 4, 5))
        slots = asyncio.Semaphore(window)
        ready: asyncio.Queue[Optional[int]] = asyncio.Queue()
        n_workers = max(1, min(self.CONCURRENCY_LIMIT, len(pages)))
        results: dict[int, dict[str, Any]] = {}

        async def produce() -> None:
            next_page = 1
            total = len(pages)
            while next_page <= total:
                want = min(render_chunk, total - next_page + 1)
                for _ in range(want):
                    await slots.acquire()
                numbers = list(range(next_page, next_page + want))
                next_page += want
                await self._preload_page_images(numbers)
                for number in numbers:
                    ready.put_nowait(number)
            for _ in range(n_workers):
                ready.put_nowait(None)

        async def work() -> None:
            while (number := await ready.get()) is not None:
                try:
                    results[number] = await process_page_with_retry(pages[number - 1], number)
                finally:
                    self._page_images.pop(number, None)
                    slots.release()

        tasks = [spawn_in_request(produce())]
        tasks += [spawn_in_request(work()) for _ in range(n_workers)]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            self.logger.debug("Cancelling all remaining tasks due to failure")
            for task in tasks:
                if not task.done():
                    task.cancel()
            # Each stopped worker keeps its error, and that error's frames hold the
            # image of the page it was reading.
            outcomes = await asyncio.gather(*tasks, return_exceptions=True)
            for outcome in outcomes:
                if isinstance(outcome, BaseException):
                    _without_frames(outcome)
            # A provider's refusal before anything was sent says the record is not at fault, but only when no page sent: a page
            # that went out (answered, failed or unreadable) may be what opened the circuit, so the attempt counts.
            refusals = [o for o in outcomes if isinstance(o, LLMUnavailableError) and o.sent is False]
            any_sent = getattr(self, "_attempt_sent", False) or unreadable_count > 0 or retried_after_send or any(
                isinstance(o, LLMUnavailableError) and o.sent is not False for o in outcomes
            )
            if any_sent:
                # Every refusal: the one that ends the run is whichever settled first, not the first in task order.
                for refusal in refusals:
                    refusal.sent = True
                    refusal.requests = max(refusal.requests, 1)
            raise
        finally:
            del tasks
            self._page_images = {}
        pages_results = [results[n] for n in range(1, len(pages) + 1)]

        if pages and last_unreadable is not None and unreadable_count == len(pages):
            # Every page yielding no text at all (no rendered images, every answer a loop) is
            # systemic: an empty document would be indexed as a success. Fail the record (its outcome line says so, once).
            self.logger.info("VLM OCR could not read any of the %d pages", len(pages))
            raise last_unreadable

        doc_markdown = "\n\n---\n\n".join([page["markdown"] for page in pages_results])
        result = {
            "pages": pages_results,
            "markdown": doc_markdown,
            "total_pages": len(pages),
            "unreadable_pages": sorted(unreadable_pages),
            "refused_pages": sorted(refused_pages),
            "failure_classes": failure_classes,
        }

        self.logger.debug(f"Completed processing {len(pages)} pages")
        return result

    @staticmethod
    def _open_pdf_sync(content: bytes) -> "tuple[str, Any, int]":
        """Write *content* to a temp file and open it. Returns (path, doc, page count).

        Cleans up after itself when it fails, so a caller only owns what it gets back.
        """
        tmp = tempfile.NamedTemporaryFile(
            delete=False, suffix=".pdf", prefix="pipeshub_vlm_"
        )
        doc = None
        try:
            try:
                tmp.write(content)
                tmp.flush()
            finally:
                tmp.close()
            doc = pdfplumber.open(tmp.name)
            return tmp.name, doc, len(doc.pages)
        except BaseException:
            if doc is not None:
                doc.close()
            with contextlib.suppress(OSError):
                os.unlink(tmp.name)
            raise

    @staticmethod
    def _release_pdf_sync(path: Optional[str], doc: object) -> None:
        if doc is not None:
            with contextlib.suppress(Exception):
                doc.close()
        if path:
            with contextlib.suppress(OSError):
                os.unlink(path)

    async def _open_pdf_off_loop(self, content: bytes) -> "tuple[str, Any, int]":
        """Run ``_open_pdf_sync`` in a thread without leaking its file on cancellation.

        The side that finishes second releases the file: the thread when the caller has
        already given up, the caller when the thread handed it over first. Neither relies
        on a loop callback, so the file is released even if the loop closes mid-open.
        """
        lock = threading.Lock()
        abandoned = False
        handed_over: "Optional[tuple[str, Any, int]]" = None

        def open_and_hand_over() -> "Optional[tuple[str, Any, int]]":
            nonlocal handed_over
            opened = self._open_pdf_sync(content)
            with lock:
                if not abandoned:
                    handed_over = opened
                    return opened
            self._release_pdf_sync(opened[0], opened[1])
            return None

        loop = asyncio.get_running_loop()
        fut = loop.run_in_executor(None, contextvars.copy_context().run, open_and_hand_over)
        try:
            opened = await asyncio.shield(fut)
        except asyncio.CancelledError:
            with lock:
                abandoned = True
                orphan, handed_over = handed_over, None
            if orphan is not None:
                # Closing and unlinking can be slow; keep them off the loop.
                try:
                    loop.run_in_executor(None, self._release_pdf_sync, orphan[0], orphan[1])
                except RuntimeError:  # the executor is already shut down
                    self._release_pdf_sync(orphan[0], orphan[1])
            raise
        return cast("tuple[str, Any, int]", opened)

    async def load_document(self, content: bytes) -> None:
        """
        Load PDF document and initialize LLM

        Args:
            content: PDF document content as bytes
        """
        self.logger.debug("Loading document for VLM OCR processing")

        try:
            self.logger.debug("Loading PDF with pdfplumber")
            # Writing the file and parsing its page tree is blocking work that grows
            # with the PDF; scanned and damaged files make it the slowest part.
            self._pdf_path, self.doc, page_count = await self._open_pdf_off_loop(content)
            self.logger.debug(f"Loaded PDF with {page_count} pages")
            max_pages = vlm_ocr_max_pages()
            if page_count > max_pages:
                raise DocumentProcessingError(
                    f"The file is too large for OCR: {page_count} pages, more than the "
                    f"{max_pages} read with OCR ({MAX_PAGES_ENV})"
                )

            if self.remote_pages is None:
                self.logger.debug("Getting multimodal LLM")
                self.llm = await self._get_multimodal_llm()

            self.logger.debug("Processing document pages")
            self.document_analysis_result = await self._preprocess_document()

            self.logger.debug("Document loaded and processed successfully")
        finally:
            doc, path = self.doc, self._pdf_path
            self.doc = None
            self._pdf_path = None
            if doc is not None or path:
                await asyncio.shield(
                    asyncio.get_running_loop().run_in_executor(
                        None, self._release_pdf_sync, path, doc
                    )
                )
