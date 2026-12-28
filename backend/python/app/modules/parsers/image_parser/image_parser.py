import asyncio
import base64
import io
import logging
import time
from http import HTTPStatus
from typing import Any
from urllib.parse import unquote, urlparse

from app.config.file_types import FILE_TYPES, Route
from app.exceptions.indexing_exceptions import DocumentProcessingError
from app.modules.ocr.limits import limits_from_env
from app.modules.parsers.image_parser import svg_core
from app.modules.transformers.image_description import (
    DEFAULT_MAX_IMAGES_PER_RECORD,
    MAX_IMAGES_ENV_VAR,
)
from app.utils.env_config import env_positive_int
from app.utils.env_utils import env_int
from app.utils.image_utils import (
    INDEX_IMAGE_LONG_EDGE_PX,
    INDEX_RECORD_IMAGE_BYTES,
    eight_bit_on_white,
    fit_image_for_index,
    get_extension_from_mimetype,
    see_through_to_white_png,
    supported_mime_types,
)
from app.utils.public_http import (
    PublicFetchError,
    PublicFetchLimits,
    PublicUrlFetcher,
    UnsafeUrlError,
)
from app.utils.url_redaction import redact_url
from app.services.parsing.interface import ParseResult

try:
    from cairosvg import svg2png
except Exception:
    svg2png = None

from app.models.blocks import (
    Block,
    BlocksContainer,
    BlockType,
    CitationMetadata,
    DataFormat,
)
from app.utils.error_class import error_text

VALID_IMAGE_EXTENSIONS = ['.png', '.jpg', '.jpeg', '.webp','.svg']
# Image URLs come from document bodies (uploads, synced mail, crawled pages), so a
# document's author chooses them: they must never reach internal addresses.
# A larger image is dropped rather than buffered whole: a document's image URL can
# serve any amount. downscale_to_limits fits accepted images to each model.
_MAX_IMAGE_BYTES = 20 * 1024 * 1024
_IMAGE_FETCH_LIMITS = PublicFetchLimits(max_bytes=_MAX_IMAGE_BYTES, timeout_s=10.0)
# One call's remote images, refused and failed ones included. The fetch's own timeout is for each read, so a server that
# sends a byte at a time would hold it open: the whole fetch has a limit, and all of them together.
_MAX_REMOTE_IMAGES = env_positive_int("INDEX_MAX_REMOTE_IMAGES", 500)
_IMAGE_FETCH_DEADLINE_S = 30.0
_REMOTE_IMAGES_DEADLINE_S = 300.0
_MAX_PARALLEL_IMAGE_FETCHES = 4
# Image-route types a vision model refuses as a data URI (GIF, BMP, TIFF): read with Pillow and sent as PNG.
_READ_AS_PNG = frozenset(
    ext
    for ft in FILE_TYPES
    if ft.route is Route.IMAGE and ft.key != "svg" and ft.canonical_mime not in supported_mime_types
    for ext in ft.extensions
)
_logger = logging.getLogger(__name__)


def _png_data_uri(frame: Any) -> str:  # noqa: ANN401 - a Pillow image, imported lazily
    """``frame`` as a PNG data URI no larger than indexing keeps, in a mode a vision model reads."""
    from PIL import Image

    flat = eight_bit_on_white(frame)
    # A copy in every case (the frame is the open TIFF, seeked); a bilevel scan becomes grey, so shrinking it keeps
    # its text instead of dropping pixels.
    ready = flat.convert("L" if flat.mode in ("1", "L") else "RGB")
    ready.thumbnail((INDEX_IMAGE_LONG_EDGE_PX, INDEX_IMAGE_LONG_EDGE_PX), Image.LANCZOS)
    buffer = io.BytesIO()
    ready.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


class ImageParser:
    def __init__(self, logger) -> None:
        self.logger = logger

    async def parse(
        self,
        content: bytes,
        record_name: str,
        config: dict[str, Any] | None = None,
    ) -> ParseResult:
        extension = config.get("extension")
        # SVG->PNG conversion (cairosvg) is synchronous and can be slow for
        # complex vector graphics; keep it off the event loop.
        block_container = await asyncio.to_thread(self.parse_image, content, extension)
        return ParseResult(
            block_container=block_container,
            metadata={"record_name": record_name},
        )

    def parse_image(self, image_content: bytes, extension: str) -> BlocksContainer:
        if extension.lower() in _READ_AS_PNG:
            blocks = [
                Block(
                    index=i,
                    type=BlockType.IMAGE.value,
                    format=DataFormat.BASE64.value,
                    data={"uri": uri},
                    citation_metadata=CitationMetadata(page_number=page),
                )
                for i, (page, uri) in enumerate(self._frames_as_png(image_content))
            ]
            return BlocksContainer(blocks=blocks, block_groups=[])

        base64_encoded_content = base64.b64encode(image_content).decode("utf-8")

        # Handle SVG images by converting to PNG
        if extension.lower() == 'svg':
            self.logger.debug("Detected SVG image; converting to PNG")
            try:
                png_base64 = self.svg_base64_to_png_base64(base64_encoded_content)
                base64_image = f"data:image/png;base64,{png_base64}"
            except Exception as e:
                self.logger.warning(f"Failed to convert SVG to PNG: {error_text(e)}")
                raise DocumentProcessingError(
                    f"Failed to convert SVG to PNG: {e}",
                    details={"error": str(e)},
                ) from e
        else:
            on_white = see_through_to_white_png(image_content)
            if on_white is not None:
                base64_image = f"data:image/png;base64,{base64.b64encode(on_white).decode('ascii')}"
            else:
                base64_image = f"data:image/{extension};base64,{base64_encoded_content}"

        self.logger.debug(f"Base64 image: {base64_image[:100]}")

        image_block = Block(
            index=0,
            type=BlockType.IMAGE.value,
            format=DataFormat.BASE64.value,
            data={"uri": base64_image},
        )
        return BlocksContainer(blocks=[image_block], block_groups=[])

    def _frames_as_png(self, content: bytes) -> list[tuple[int, str]]:
        """Each frame of a TIFF (its pages), or the first frame of anything else, as (page number, data URI fitted for
        indexing).

        Frames stop at the number of images one record may have described, once the record's image budget is
        used, or at the OCR route's page cap (``OCR_MAX_PAGES``), skipped frames included. A frame whose header holds more pixels than a page may (``OCR_MAX_PAGE_MPIXELS``, as on the OCR route)
        is skipped before it is decoded: a small file can decode to gigabytes. A damaged later frame keeps the frames
        read before it; a picture with no frame read is a processing error."""
        from PIL import Image, ImageSequence

        cap = env_int(MAX_IMAGES_ENV_VAR, DEFAULT_MAX_IMAGES_PER_RECORD, lo=1, hi=1_000)
        limits = limits_from_env()
        max_pixels = limits.max_page_mpixels * 1_000_000
        frames: list[tuple[int, str]] = []
        kept = page = 0
        try:
            with Image.open(io.BytesIO(content)) as image:
                # A TIFF's frames are pages (scans, faxes); a GIF's are an animation, read by its first frame.
                for page, frame in enumerate(ImageSequence.Iterator(image) if image.format == "TIFF" else (image,), 1):
                    # Skipped frames count toward the page cap, as on the OCR route: a TIFF of over-cap frames ends.
                    if len(frames) >= cap or kept >= INDEX_RECORD_IMAGE_BYTES or page > limits.max_pages:
                        self.logger.info("Image has more frames than are kept; kept the first %d", len(frames))
                        break
                    if frame.width * frame.height > max_pixels:
                        self.logger.warning("Image frame %d is over the page pixel cap; not read", page)
                        continue
                    uri = fit_image_for_index(_png_data_uri(frame))
                    kept += len(uri)
                    frames.append((page, uri))
        except Exception as e:  # Pillow raises many types (OSError, SyntaxError, DecompressionBombError, ...)
            if not frames:
                raise DocumentProcessingError(
                    "Could not read the image", details={"error": type(e).__name__},
                ) from e
            self.logger.warning(
                "Image frame %d could not be read (%s); kept the %d frames before it", page, type(e).__name__,
                len(frames),
            )
        if not frames:
            raise DocumentProcessingError("No frame of the image is within the page pixel cap")
        return frames

    @staticmethod
    def _is_valid_image_url(url: str) -> bool:
        """
        Validate if URL appears to be an image URL by checking:
        1. File extension in the URL path
        2. URL format (http/https)
        """
        if not url or not isinstance(url, str):
            return False

        # Must be HTTP or HTTPS URL
        if not url.startswith('http://') and not url.startswith('https://'):
            return False

        try:
            parsed = urlparse(url)
            path = unquote(parsed.path.lower())

            # Valid image extensions


            # Check if URL path ends with a valid image extension
            if any(path.endswith(ext) for ext in VALID_IMAGE_EXTENSIONS):
                return True

        except Exception:
            pass

        # If we can't determine from URL, allow it but will check content-type later
        return True

    @staticmethod
    def _is_valid_image_content_type(content_type: str) -> bool:
        """
        Validate content type and return True for valid image types.
        """
        if not content_type:
            return False

        content_type = content_type.lower().split(';')[0].strip()

        # Must be an image content type
        if not content_type.startswith('image/'):
            return False

        return True

    @staticmethod
    def _log_http_error(log: logging.Logger, url: str, status: int) -> None:
        if status == HTTPStatus.FORBIDDEN:
            if 'X-Amz-Expires' in url:
                log.warning(
                    f"Access denied (403) for signed URL - likely expired or invalid signature: {redact_url(url)}"
                )
            else:
                log.warning(f"Access denied (403) for URL - insufficient permissions: {redact_url(url)}")
        elif status == HTTPStatus.NOT_FOUND:
            log.warning(f"Image not found (404) at URL: {redact_url(url)}")
        elif status >= HTTPStatus.INTERNAL_SERVER_ERROR:
            log.warning(f"Server error ({status}) when fetching URL: {redact_url(url)}")
        else:
            log.warning(f"HTTP error ({status}) when fetching URL: {redact_url(url)}")

    @staticmethod
    def _svg_data_url_as_base64(url: str) -> str:
        """*url* with its payload base64-encoded: ``data:image/svg+xml;utf8,<svg ...>`` (percent-encoded or raw
        text, as pages write inline SVG) is not base64 and would be decoded as if it were."""
        from urllib.parse import unquote_to_bytes

        header, _, payload = url.partition(",")
        if header.lower().endswith(";base64"):
            return url
        encoded = base64.b64encode(unquote_to_bytes(payload)).decode("ascii")
        return f"data:image/svg+xml;base64,{encoded}"

    @staticmethod
    async def _fetch_single_url(
        fetcher: PublicUrlFetcher | None,
        url: str,
        logger: logging.Logger | None = None,
        *,
        allow_remote_fetch: bool,
        deadline_s: float | None = None,
    ) -> str | None:
        log = logger or _logger
        deadline_s = _IMAGE_FETCH_DEADLINE_S if deadline_s is None else deadline_s
        try:

            # Check if already a base64 data URL
            if url.startswith('data:image/'):
                # Skip SVG images - check the MIME type in the data URL
                if url.startswith('data:image/svg+xml'):
                    log.debug("Data URL is SVG; converting SVG base64 to PNG base64")
                    # Percent-decoding and re-encoding a large payload is CPU work: off the event loop.
                    svg_data_url = await asyncio.to_thread(ImageParser._svg_data_url_as_base64, url)
                    return "data:image/png;base64," + await ImageParser.svg_base64_to_png_base64_async(svg_data_url)

                log.debug("URL is already base64 encoded")
                return url

            if not allow_remote_fetch or fetcher is None:
                log.warning(f"Remote image not fetched for this content: {redact_url(url)}")
                return None

            # Validate URL format before attempting to fetch
            if not ImageParser._is_valid_image_url(url):
                log.warning(f"URL does not appear to be an image URL: {redact_url(url)}")
                return None

            try:
                response = await asyncio.wait_for(fetcher.get(url, _IMAGE_FETCH_LIMITS), deadline_s)
            except TimeoutError:
                log.warning(f"Image not received within {deadline_s:.0f} s: {redact_url(url)}")
                return None
            except UnsafeUrlError as e:
                log.warning(f"Skipping image on a non-public address: {redact_url(url)} ({error_text(e)})")
                return None
            except PublicFetchError as e:
                log.warning(f"Network error when fetching URL: {redact_url(url)} (Error: {error_text(e)})")
                return None

            if not HTTPStatus.OK <= response.status_code < HTTPStatus.MULTIPLE_CHOICES:
                ImageParser._log_http_error(log, url, response.status_code)
                return None

            get_content_type_header = response.headers.get('content-type', '').lower()
            get_content_type = get_content_type_header.split(';')[0].strip()
            is_valid = ImageParser._is_valid_image_content_type(get_content_type)
            log.debug(f"GET content-type for URL {redact_url(url)} => {get_content_type}")

            if not is_valid:
                log.info(f"Content-type invalid during GET: {get_content_type} from URL: {redact_url(url)}")
                return None

            extension = get_extension_from_mimetype(get_content_type)
            if not extension:
                log.info(f"Extension couldn't be determined for URL: {redact_url(url)}; skipping image")
                return None

            if f".{extension}" not in VALID_IMAGE_EXTENSIONS:
                log.info(f"Extension {extension} not in valid image extensions, from URL: {redact_url(url)}; skipping image")
                return None

            content = response.content
            if not content:
                log.info(f"Empty content received from URL: {redact_url(url)}")
                return None

            base64_encoded = base64.b64encode(content).decode('utf-8')
            if 'svg' in extension:
                log.debug("Detected SVG extension from GET; converting SVG base64 to PNG base64")
                return "data:image/png;base64," + await ImageParser.svg_base64_to_png_base64_async(base64_encoded)

            log.debug(f"Converted URL to base64 for {extension}: {redact_url(url)}")
            return f"data:image/{extension};base64,{base64_encoded}"

        except Exception as e:
            log.error(f"Failed to convert URL to base64: {redact_url(url)}, error: {error_text(e)}")
            return None

    @staticmethod
    async def urls_to_base64(
        urls: list[str],
        logger: logging.Logger | None = None,
        *,
        allow_remote_fetch: bool,
    ) -> list[str | None]:
        """
        Convert a list of image URLs to base64 encoded strings asynchronously.
        A base64 data URL is not fetched. Every image is shrunk to what
        indexing keeps (``fit_image_for_index``), and once this call's images
        reach ``INDEX_RECORD_IMAGE_BYTES`` the rest are not fetched (None).
        Each remote URL is fetched once, up to ``_MAX_REMOTE_IMAGES`` of them and
        for ``_REMOTE_IMAGES_DEADLINE_S`` in all.
        SVG images are skipped and None is appended instead.

        Args:
            urls: List of image URLs or base64 data URLs
            logger: Optional logger; defaults to module logger when omitted
            allow_remote_fetch: Required, with no default: ``False`` leaves every
                non-``data:`` URL unfetched (None). Content a caller pushed
                passes ``False``; a call site that does not say is a TypeError.

        Returns:
            List of base64 encoded image strings (None for SVG images or failed conversions)
        """
        fetcher = PublicUrlFetcher() if allow_remote_fetch else None
        # Each image is held whole, and again as base64, until it is shrunk:
        # fetched all at once, a page of photos was held at full size together.
        slots = asyncio.Semaphore(_MAX_PARALLEL_IMAGE_FETCHES)
        # Downloads overlap; decoding does not: each holds a photo's pixels.
        fitting = asyncio.Lock()
        kept = skipped = remote = refused = 0
        stop_at = time.monotonic() + _REMOTE_IMAGES_DEADLINE_S

        async def fetch(url: str) -> str | None:
            nonlocal kept, skipped, remote, refused
            async with slots:
                if kept >= INDEX_RECORD_IMAGE_BYTES:
                    skipped += 1
                    return None
                left = _IMAGE_FETCH_DEADLINE_S
                if allow_remote_fetch and not url.startswith("data:"):
                    left = min(left, stop_at - time.monotonic())
                    if remote >= _MAX_REMOTE_IMAGES or left <= 0:
                        refused += 1
                        return None
                    remote += 1
                uri = await ImageParser._fetch_single_url(
                    fetcher, url, logger=logger, allow_remote_fetch=allow_remote_fetch, deadline_s=left
                )
                if uri is None:
                    return None
                async with fitting:
                    uri = await asyncio.to_thread(fit_image_for_index, uri)
                kept += len(uri)  # once: what each position holds is counted below, in the document's order
                return uri

        distinct = list(dict.fromkeys(urls))
        fetched = dict(zip(distinct, await asyncio.gather(*(fetch(url) for url in distinct)), strict=True))
        # Every position holds its own copy of the data further on, so a repeated image is counted each time.
        base64_images: list[str | None] = []
        held = 0
        for url in urls:
            uri = fetched[url]
            if uri is not None and held >= INDEX_RECORD_IMAGE_BYTES:
                skipped += 1
                uri = None
            held += len(uri or "")
            base64_images.append(uri)
        if refused:
            (logger or _logger).warning("%d remote image(s) not fetched: one document's limit is reached", refused)
        if skipped:
            (logger or _logger).info(
                "Image budget of %d MB reached; %d image(s) left out",
                INDEX_RECORD_IMAGE_BYTES // (1024 * 1024), skipped,
            )
        return base64_images

    @staticmethod
    def _extract_svg_dimensions(svg_str: str) -> tuple[int | None, int | None]:
        """Width and height of an SVG from its attributes or viewBox."""
        return svg_core.extract_svg_dimensions(svg_str)

    @staticmethod
    def _resolve_css_var_fallbacks(svg_str: str) -> str:
        """Replace each CSS ``var(--name, fallback)`` with its fallback."""
        return svg_core.resolve_css_var_fallbacks(svg_str)

    @staticmethod
    def _sanitize_svg_content(svg_str: str) -> bytes:
        """Repair namespace declarations and ``var()`` values cairosvg cannot read."""
        return svg_core.sanitize_svg_content(svg_str)

    @staticmethod
    def _svg_to_png_in_process(
        svg_base64: str,
        output_width: int | None = None,
        output_height: int | None = None,
        scale: float = 1.0,
        background_color: str | None = None
    ) -> str:
        """SVG base64 to PNG base64 in this process (what the SVG worker runs)."""
        return svg_core.convert(
            svg_base64, output_width, output_height, scale, background_color, svg2png=svg2png
        )

    @staticmethod
    def svg_base64_to_png_base64(
        svg_base64: str,
        output_width: int | None = None,
        output_height: int | None = None,
        scale: float = 1.0,
        background_color: str | None = None
    ) -> str:
        """Convert an SVG (base64, with or without data URI prefix) to PNG base64.

        Runs in a child process with a wall-clock deadline and a memory cap
        (``svg_worker.run_bounded``), since the SVG comes from a document.
        Raises ``DocumentProcessingError`` when it is refused, overruns or fails.
        """
        from app.modules.parsers.image_parser import svg_worker

        return svg_worker.run_bounded(
            svg_base64, output_width, output_height, scale, background_color
        )

    @staticmethod
    async def svg_base64_to_png_base64_async(svg_base64: str) -> str:
        """``svg_base64_to_png_base64`` for async callers: a parse-pool worker when
        the service has one, otherwise a child process of its own."""
        from app.modules.parsers.image_parser import svg_worker

        return await svg_worker.render_async(svg_base64)
