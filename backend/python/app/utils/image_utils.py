import base64
import io
import math
import os
import re
from enum import Enum
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlparse

from app.config import file_types
from app.utils.error_class import error_text
from app.utils.logger import create_logger

if TYPE_CHECKING:
    from PIL.Image import Image as PILImage

logger = create_logger(__name__)

_BASE64_CHARSET_RE = re.compile(r"[A-Za-z0-9+/=_-]+")


def normalize_image_to_base64(image_uri: str | None) -> str | None:
    """Strip a ``data:...;base64,`` prefix (if present) and pad to a valid
    base64 length. Returns ``None`` for empty/non-base64 input.

    Shared by every multimodal image-embedding provider so each one doesn't
    reimplement the same data-URI parsing / padding logic.
    """
    try:
        if not image_uri or not isinstance(image_uri, str):
            return None
        uri = image_uri.strip()
        if uri.startswith("data:"):
            comma_index = uri.find(",")
            if comma_index == -1:
                return None
            # A data URI without `;base64` carries percent-encoded text, not
            # base64 — `data:image/svg+xml,<svg…>` would otherwise be handed
            # to an embedding provider as if it were image bytes.
            if ";base64" not in uri[:comma_index].lower():
                return None
            candidate = uri[comma_index + 1:]
        else:
            candidate = uri
        candidate = candidate.strip().replace("\n", "").replace("\r", "").replace(" ", "")
        if not _BASE64_CHARSET_RE.fullmatch(candidate):
            return None
        missing = (-len(candidate)) % 4
        if missing:
            candidate += "=" * missing
        return candidate
    except Exception:
        return None


def get_mime_type_from_base64(b64: str) -> str | None:
    # Decode only the first few bytes
    header = base64.b64decode(b64[:20])

    if header[:4] == b'\x89PNG':
        return 'image/png'
    if header[:3] == b'\xff\xd8\xff':
        return 'image/jpeg'
    if header[:6] in (b'GIF87a', b'GIF89a'):
        return 'image/gif'
    if header[:4] == b'RIFF' and header[8:12] == b'WEBP':
        return 'image/webp'
    if header[:2] == b'BM':
        return 'image/bmp'
    if header[:4] in (b'II*\x00', b'MM\x00*'):
        return 'image/tiff'
    if header[:4] == b'\x00\x00\x01\x00':
        return 'image/x-icon'

    return None

# Decoded size, which a byte cap does not bound: a small, highly compressible file can decode to
# hundreds of MB. Models are sent at most ~1.6k px a side, so a larger image buys nothing.
MAX_DECODED_PIXELS = 4096 * 4096


class ImageCheck(str, Enum):
    """Whether an image can be sent to a model, and if not, why (the value reads in a note)."""

    OK = "ok"
    UNREADABLE = "unreadable image data"
    TOO_LARGE = "image too large"
    ANIMATED = "animated image"


def check_image(content: bytes, *, max_pixels: int | None = MAX_DECODED_PIXELS) -> ImageCheck:
    """Whether ``content`` is a still image that decodes in full.

    A format signature or a readable header proves neither: a truncated or corrupt body passes
    both, and a provider refuses the whole model request over one such image. An animated image
    is refused: ``load()`` decodes only its first frame, so a damaged later frame would pass, and
    models read still images. ``max_pixels`` (None: only Pillow's own decompression-bomb guard)
    is checked against the header before any pixel is decoded. CPU-bound: run it off the event loop.
    """
    from PIL import Image

    try:
        with Image.open(io.BytesIO(content)) as image:
            if getattr(image, "is_animated", False):
                return ImageCheck.ANIMATED
            width, height = image.size
            if max_pixels is not None and width * height > max_pixels:
                return ImageCheck.TOO_LARGE
            image.load()
    except Image.DecompressionBombError:
        return ImageCheck.TOO_LARGE
    except Exception:  # Pillow raises many types (OSError, SyntaxError, ValueError, ...)
        return ImageCheck.UNREADABLE
    return ImageCheck.OK


def check_data_uri(image_uri: str, *, max_pixels: int | None = MAX_DECODED_PIXELS) -> ImageCheck:
    """``check_image`` for a base64 ``data:`` URI; UNREADABLE when it holds no base64 payload."""
    b64 = normalize_image_to_base64(image_uri)
    if not b64:
        return ImageCheck.UNREADABLE
    try:
        content = base64.b64decode(b64, validate=False)
    except Exception:
        return ImageCheck.UNREADABLE
    return check_image(content, max_pixels=max_pixels)


def read_image_dimensions(image_uri: str | None) -> tuple[int, int] | None:
    """`(width, height)` of an image, read from its header bytes alone.

    Selection needs a size signal for every image, but only the pdfplumber
    parser records `image_metadata.image_size` -- Docling, HTML and Markdown
    do not -- so most images arrive unmeasured. A full decode per image on the
    request path would be far too expensive; every format below states its
    dimensions within the first few dozen bytes, so ~200 decoded bytes answer
    the question.

    Returns None when the format is unrecognized or the header is truncated.
    Callers must treat None as "unknown", never as "too small" -- dropping a
    real figure because its header was unusual is the expensive mistake.

    Only the header is normalized and validated, so a payload that is corrupt
    past it still reports dimensions; it fails later, where it is decoded.
    """
    return _dimensions_from_base64(_normalized_head(image_uri, _HEADER_BASE64_CHARS))


# 512 base64 chars -> 384 bytes: past the JPEG APPn/EXIF blocks that commonly
# precede the SOF marker, and a multiple of 4.
_HEADER_BASE64_CHARS = 512


def _normalized_head(image_uri: str | None, length: int) -> str | None:
    """`normalize_image_to_base64(image_uri)[:length]` for a well-formed URI,
    normalizing only a prefix: the whole-payload pass costs ~2 ms per MB."""
    if not image_uri or not isinstance(image_uri, str):
        return None
    head_end = image_uri.find(",") + 1  # 0 for bare base64
    window = length + 64  # room for MIME line breaks
    while True:
        b64 = normalize_image_to_base64(image_uri[: head_end + window])
        # Padding adds up to 3 chars, so this many guarantees `length` real
        # ones. None may only mean the window held nothing but whitespace.
        if (b64 and len(b64) >= length + 3) or head_end + window >= len(image_uri):
            return b64[:length] if b64 else None
        window *= 2


def _dimensions_from_base64(b64: str | None) -> tuple[int, int] | None:
    if not b64:
        return None
    try:
        head = b64[:_HEADER_BASE64_CHARS]
        header = base64.b64decode(head + "=" * ((-len(head)) % 4))
    except Exception:
        return None

    try:
        if header[:8] == b"\x89PNG\r\n\x1a\n" and header[12:16] == b"IHDR":
            return (
                int.from_bytes(header[16:20], "big"),
                int.from_bytes(header[20:24], "big"),
            )
        if header[:6] in (b"GIF87a", b"GIF89a"):
            return (
                int.from_bytes(header[6:8], "little"),
                int.from_bytes(header[8:10], "little"),
            )
        if header[:4] == b"RIFF" and header[8:12] == b"WEBP":
            return _webp_dimensions(header)
        if header[:2] == b"\xff\xd8":
            return _jpeg_dimensions(header)
        if header[:2] == b"BM" and len(header) >= 26:
            return (
                int.from_bytes(header[18:22], "little", signed=True),
                abs(int.from_bytes(header[22:26], "little", signed=True)),
            )
    except Exception:
        return None
    return None


def _webp_dimensions(header: bytes) -> tuple[int, int] | None:
    """WebP stores dimensions differently in each of its three chunk types."""
    chunk = header[12:16]
    if chunk == b"VP8X" and len(header) >= 30:
        return (
            int.from_bytes(header[24:27], "little") + 1,
            int.from_bytes(header[27:30], "little") + 1,
        )
    if chunk == b"VP8L" and len(header) >= 25:
        bits = int.from_bytes(header[21:25], "little")
        return ((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1)
    if chunk == b"VP8 " and len(header) >= 30:
        return (
            int.from_bytes(header[26:28], "little") & 0x3FFF,
            int.from_bytes(header[28:30], "little") & 0x3FFF,
        )
    return None


# JPEG frame markers that carry dimensions. DHT/DAC/RST/SOS and the
# arithmetic-coded variants at 0xC4/0xC8/0xCC are not frame headers.
_JPEG_SOF_MARKERS = frozenset(
    {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
)


def _jpeg_dimensions(header: bytes) -> tuple[int, int] | None:
    """Walk JPEG segment headers to the first SOF, which holds the size."""
    i = 2
    end = len(header)
    while i + 9 < end:
        if header[i] != 0xFF:
            i += 1
            continue
        marker = header[i + 1]
        if marker in _JPEG_SOF_MARKERS:
            return (
                int.from_bytes(header[i + 7:i + 9], "big"),
                int.from_bytes(header[i + 5:i + 7], "big"),
            )
        segment_length = int.from_bytes(header[i + 2:i + 4], "big")
        if segment_length < 2:
            return None
        i += 2 + segment_length
    return None


# What separates a figure from page furniture. Used on both sides of the
# system -- indexing asks it before paying a VLM to describe an image, the
# query path asks it before spending a scarce image slot -- so the two can
# never disagree about what counts as content.
#
# Deliberately loose: a false keep costs one model call or one slot, a false
# drop loses content with no trace.
MIN_CONTENT_SHORT_EDGE_PX = 64      # below this: bullets, inline icons, spacers
MIN_CONTENT_AREA_PX = 10_000        # favicons, badges, avatars
MAX_CONTENT_ASPECT_RATIO = 10.0     # rules, dividers, gradient strips


def is_below_content_size(width: int | None, height: int | None) -> bool:
    """Too small to be a figure. Unknown dimensions are never "too small"."""
    if not width or not height:
        return False
    return min(width, height) < MIN_CONTENT_SHORT_EDGE_PX or width * height < MIN_CONTENT_AREA_PX


def is_extreme_aspect_ratio(width: int | None, height: int | None) -> bool:
    """Long and thin: a rule or a divider, not content."""
    if not width or not height:
        return False
    short_edge = min(width, height)
    return short_edge > 0 and (max(width, height) / short_edge) > MAX_CONTENT_ASPECT_RATIO


def is_decorative_image(width: int | None, height: int | None) -> bool:
    return is_below_content_size(width, height) or is_extreme_aspect_ratio(width, height)


def on_white(image: "PILImage") -> "PILImage":
    """*image* as RGB with its see-through parts white: dropping the alpha instead shows the colour stored under
    each transparent pixel, usually black."""
    from PIL import Image

    rgba = image.convert("RGBA")
    flat = Image.new("RGB", rgba.size, (255, 255, 255))
    flat.paste(rgba, mask=rgba.getchannel("A"))
    return flat


def _has_alpha(image: "PILImage") -> bool:
    return image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info


# On white, a picture with nothing darker than this (white text made for a dark page) cannot be read.
_FAINT_ON_WHITE = 215


def see_through_to_white_png(content: bytes) -> bytes | None:
    """A PNG of *content* on a white background, or None to keep the file as it is.

    A model reads the see-through part of a picture as black, so black text on it is lost. None for a picture
    without a see-through pixel, one that only shows on a dark background, one too large to decode here and one that
    cannot be decoded. CPU-bound: run it off the event loop.
    """
    from PIL import Image

    try:
        with Image.open(io.BytesIO(content)) as image:
            if not _has_alpha(image) or image.width * image.height > MAX_DECODED_PIXELS:
                return None
            if image.convert("RGBA").getchannel("A").getextrema()[0] == 255:  # fully opaque
                return None
            flat = on_white(image)
        if flat.convert("L").getextrema()[0] > _FAINT_ON_WHITE:
            return None
        buffer = io.BytesIO()
        flat.save(buffer, format="PNG")
        return buffer.getvalue()
    except Exception:
        logger.debug("Could not put a see-through picture on white; keeping it unchanged", exc_info=True)
        return None


def downscale_to_limits(
    image_uri: str,
    *,
    max_long_edge_px: int,
    max_bytes: int,
) -> str:
    """Re-encode `image_uri` to fit a model's limits, or return it unchanged.

    Only does work when the image actually exceeds a limit: providers cap both
    dimensions and payload size (Bedrock rejects an image over 3.75 MB;
    Anthropic tightens per-image dimensions once a request carries more than
    20 image blocks), and every model downscales internally anyway, so
    resolution beyond its native raster costs tokens and buys nothing.

    Never raises: an image we cannot re-encode is still better sent as-is than
    dropped, and the provider's own limits are enforced again at the wire.
    """
    b64 = normalize_image_to_base64(image_uri)
    if not b64:
        return image_uri

    dimensions = _dimensions_from_base64(b64)
    too_large = bool(dimensions) and max(dimensions) > max_long_edge_px  # type: ignore[arg-type]
    # 4 base64 chars per 3 bytes; compare against the encoded size, which is
    # what actually travels.
    too_heavy = (len(b64) * 3) // 4 > max_bytes
    if not (too_large or too_heavy):
        return image_uri

    try:
        import io

        from PIL import Image

        with Image.open(io.BytesIO(base64.b64decode(b64))) as source:
            # A JPEG decodes at a fraction of its size when asked, as long as
            # the result still covers the size asked for in both directions:
            # a 48 MP photo is then 9 MB of pixels, not 144.
            ratio = max_long_edge_px / max(source.size)
            if ratio < 1:
                source.draft(source.mode, (math.ceil(source.width * ratio), math.ceil(source.height * ratio)))
            if _has_alpha(source):
                image = on_white(source)  # JPEG has no alpha
            else:
                image = source.convert("RGB") if source.mode not in ("RGB", "L") else source.copy()
        if max(image.size) > max_long_edge_px:
            ratio = max_long_edge_px / max(image.size)
            image = image.resize(
                (max(1, int(image.width * ratio)), max(1, int(image.height * ratio))),
                Image.LANCZOS,
            )
        # JPEG at 85 is the standard "no visible artifacts" setting; heavier
        # compression starts making small text in screenshots unreadable,
        # which is usually the thing the model was sent the image to read.
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=85, optimize=True)
        encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    except Exception:
        logger.debug("Could not downscale image; sending it unchanged", exc_info=True)
        return image_uri

    if len(encoded) >= len(b64) and not too_large:
        # Re-encoding made it bigger (already-optimized PNG line art): keep
        # the original rather than paying more bytes for fewer pixels.
        return image_uri
    return f"data:image/jpeg;base64,{encoded}"


# What indexing keeps of an image. Nothing downstream uses more (chat sends at
# most 1568 px, classification shrinks to 2000), and a page of full-size photos
# held several copies of each at once.
INDEX_IMAGE_LONG_EDGE_PX = 2000
INDEX_IMAGE_MAX_BYTES = 5 * 1024 * 1024
# Images one record keeps, as data-URI characters; the pixels of the rest are not kept.
INDEX_RECORD_IMAGE_BYTES = 50 * 1024 * 1024


def fit_image_for_index(image_uri: str) -> str:
    """``image_uri`` within what indexing keeps; CPU-bound, so callers on an event loop run it in a thread."""
    return downscale_to_limits(
        image_uri, max_long_edge_px=INDEX_IMAGE_LONG_EDGE_PX, max_bytes=INDEX_IMAGE_MAX_BYTES,
    )


# Unwrapped base64 only: a payload broken into lines is left as it is.
_INLINE_IMAGE_RE = re.compile(r"data:image/[A-Za-z0-9.+-]+;base64,[A-Za-z0-9+/]{1024,}={0,2}")


def fit_inline_images(text: str) -> str:
    """*text* (an HTML page, a Markdown document) with every inline base64
    image shrunk to what indexing keeps, and those past
    ``INDEX_RECORD_IMAGE_BYTES`` taken out. The parsers then drop such an
    image, its alt text included, as they drop one whose download failed; a
    caption written in the page stays.

    Every parsing pass copies the whole document, so a page carrying its
    photos inline (a crawled page, an exported document) was copied with all
    of them: about nine times its size at the peak. Shrunk first, those copies
    are of little more than the text. CPU-bound: run it in a thread.
    """
    kept = 0

    def fit(match: re.Match[str]) -> str:
        nonlocal kept
        if kept >= INDEX_RECORD_IMAGE_BYTES:
            return ""
        uri = fit_image_for_index(match.group(0))
        kept += len(uri)
        return uri

    return _INLINE_IMAGE_RE.sub(fit, text)


# The formats OpenAI, Azure OpenAI and Anthropic all accept. Anything else in
# a request -- an SVG a connector inlined as an attachment, a BMP from a scan --
# makes the provider reject the whole request, not just that image.
LLM_IMAGE_MEDIA_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})


def to_llm_image_format(image_uri: str, *, max_long_edge_px: int) -> str | None:
    """`image_uri` in a format every LLM API accepts, or None.

    Decided from the bytes, not the declared media type. A supported raster is
    returned unchanged, or relabeled when its header names the wrong type.
    SVG, BMP, TIFF and ICO are rasterized to PNG. None means the image is in
    one of those formats and could not be converted, so the caller must fall
    back to its text. URLs and bytes this cannot identify pass through as-is.
    """
    header, sep, payload = image_uri.partition(",")
    if not (header.startswith("data:") and sep and ";base64" in header.lower()):
        return image_uri
    # Wrapped base64 (RFC 2045 line breaks) would fail the fixed-width header
    # decode below and slip through unconverted.
    if re.search(r"\s", payload):
        payload = "".join(payload.split())
        image_uri = f"{header},{payload}"
    try:
        media_type = get_mime_type_from_base64(payload[:20])
        is_svg = media_type is None and _looks_like_svg(payload)
    except Exception:
        return image_uri
    if media_type in LLM_IMAGE_MEDIA_TYPES:
        if header[len("data:"):].split(";", 1)[0].lower() == media_type:
            return image_uri
        return f"data:{media_type};base64,{payload}"
    if media_type is None and not is_svg:
        declared = header[len("data:"):].split(";", 1)[0].lower()
        # Declared as a format providers reject but unrecognizable (svgz, a
        # long prolog): sending it would still 400 the request.
        if declared.startswith("image/") and declared not in LLM_IMAGE_MEDIA_TYPES:
            return None
        return image_uri

    b64 = normalize_image_to_base64(image_uri)
    if not b64:
        return None
    try:
        if is_svg:
            png_b64 = _rasterize_svg(b64, max_long_edge_px)
        else:
            import io

            from PIL import Image

            with Image.open(io.BytesIO(base64.b64decode(b64))) as source:
                image = source.convert("RGBA") if source.mode not in ("RGB", "RGBA", "L") else source.copy()
            # Bound it here: a full-size scan would otherwise be PNG-encoded
            # only for downscale_to_limits to decode and shrink it again.
            image.thumbnail((max_long_edge_px, max_long_edge_px))
            buffer = io.BytesIO()
            image.save(buffer, format="PNG")
            png_b64 = base64.b64encode(buffer.getvalue()).decode("ascii")
    except Exception as e:
        logger.warning("Could not convert %s image to PNG for the LLM: %s", media_type or "svg", error_text(e))
        return None
    return f"data:image/png;base64,{png_b64}"


def _looks_like_svg(b64: str) -> bool:
    # 1368 base64 chars -> 1026 bytes: room for an XML prolog and a comment
    # before the <svg> tag, and a multiple of 4 so the decoder accepts it.
    chunk = b64[:1368]
    head = base64.b64decode(chunk + "=" * (-len(chunk) % 4)).decode("utf-8", errors="ignore").lower()
    return "<svg" in head or "<?xml" in head


def is_damaged_image(image_uri: str) -> bool:
    """Whether a ``data:`` URI is a picture of a type indexing reads whose data does not decode (cut short, corrupt).

    An SVG is not decoded here and a type indexing does not read (EMF, HEIC) is not damaged: neither counts. Nor does a
    picture over ``MAX_DECODED_PIXELS``, which is not decoded. CPU-bound: run it off the event loop.
    """
    if check_data_uri(image_uri) is not ImageCheck.UNREADABLE:
        return False
    b64 = normalize_image_to_base64(image_uri) or ""
    try:
        if get_mime_type_from_base64(b64) is not None:
            return True
        if _looks_like_svg(b64):
            return False
    except Exception:  # not base64 at all: only the declared type is left to go by
        logger.debug("Could not read the first bytes of an inline image", exc_info=True)
    declared = image_uri.partition(",")[0].removeprefix("data:").split(";", 1)[0].strip().lower()
    return declared == "image/jpg" or declared in LLM_IMAGE_MEDIA_TYPES


def _rasterize_svg(b64: str, max_long_edge_px: int) -> str:
    """PNG base64 for an SVG.

    The output is sized to the model's long-edge limit up front: an SVG may
    declare any size, and rendering it at that size first would make cairo
    allocate the full raster on the request path.
    """
    from app.modules.parsers.image_parser.image_parser import ImageParser

    svg_text = base64.b64decode(b64).decode("utf-8", errors="ignore")
    width, height = ImageParser._extract_svg_dimensions(svg_text)
    if width and height and max(width, height) > max_long_edge_px:
        ratio = max_long_edge_px / max(width, height)
        width, height = max(1, int(width * ratio)), max(1, int(height * ratio))
    # With one side undeclared the converter fills in a default for it, so
    # the declared side alone still has to be capped.
    width = min(width, max_long_edge_px) if width else None
    height = min(height, max_long_edge_px) if height else None
    # Transparent SVGs (diagrams usually are) read as black-on-black once a
    # provider flattens the alpha channel.
    return ImageParser.svg_base64_to_png_base64(
        b64, output_width=width, output_height=height, background_color="white",
    )


def get_extension_from_mimetype(mime_type: str | None) -> str | None:
    return file_types.extension_for_mime(mime_type)

def get_image_info_from_url(url: str) -> tuple[str | None, str | None]:
    """
    Extract image extension and guessed MIME type from URL only.
    Does NOT make any network request.

    Returns:
        {
            "extension": ".png" | None,
            "mime": "image/png" | None
        }
    """
    if not url:
        return None, None

    # remove query params and decode URL
    path = unquote(urlparse(url).path)

    # extract extension
    _, ext = os.path.splitext(path)
    ext = ext.lower()

    if not ext:
        return None, None

    return ext, EXT_TO_MIME.get(ext)  # None if unknown


supported_mime_types = ["image/png", "image/jpeg", "image/webp"]


# extension -> MIME mapping
EXT_TO_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".avif": "image/avif",
    ".heic": "image/heic",
    ".heif": "image/heif",
}


mime_to_extension = file_types.MIME_EXTENSION_HINTS


def eight_bit_on_white(frame: Any) -> Any:  # noqa: ANN401 - PIL images
    """``frame`` with wide greys scaled to 8 bits and any transparency put on white; other frames as they are.

    A plain 8-bit conversion clips wide greys (16- or 32-bit integers, floats) to white or black, and turns
    transparent pixels black, so text on them is lost. Integers up to 16 bits are scaled by the bit depth their
    brightest value needs (at least 8: 0..4095 as 12-bit, 0..255 as 8-bit), floats up to 1.0 keep their scale;
    larger values are scaled by the frame's brightest. Floats have no fixed range: past 1.0 they are always
    scaled by their brightest, as a 16-bit scale would turn floats of a few hundred black."""
    if frame.mode.startswith("I;16") or frame.mode in ("I", "F"):
        wide = frame.convert("F") if frame.mode == "F" else frame.convert("I").convert("F")
        brightest = wide.getextrema()[1]
        if frame.mode == "F":
            scale = 255.0 if brightest <= 1.0 else 255.0 / brightest
        else:
            # Scaled by the depth the values use: 12-bit scanner output in a 16-bit file, or 8-bit values in an
            # ``I`` frame, would come out near black under a fixed 16-bit scale.
            depth = (1 << max(8, int(brightest).bit_length())) - 1
            scale = 255.0 / depth if brightest <= 65535 else 255.0 / brightest
        return wide.point(lambda v: v * scale).convert("L")
    if _has_alpha(frame):
        return on_white(frame)
    return frame
