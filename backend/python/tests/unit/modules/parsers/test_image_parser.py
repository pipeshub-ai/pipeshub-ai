"""Unit tests for app.modules.parsers.image_parser.image_parser.ImageParser."""

import asyncio
import base64
import io
import socket
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from PIL import Image

from app.exceptions.indexing_exceptions import DocumentProcessingError
from app.modules.parsers.image_parser import image_parser as image_parser_module
from app.modules.parsers.image_parser.image_parser import ImageParser
from app.utils.public_http import PublicFetchError, PublicFetchResponse, PublicUrlFetcher


@pytest.fixture
def logger():
    return MagicMock()


@pytest.fixture
def parser(logger):
    return ImageParser(logger)


def _picture(mode: str, file_format: str, *, see_through: bool, ink: int = 0) -> bytes:
    """A square of *ink* on a 20 x 20 ground that is see-through or, when not, solid grey."""
    image = Image.new("RGBA", (20, 20), (0, 0, 0, 0) if see_through else (90, 90, 90, 255))
    image.paste((ink, ink, ink, 255), (5, 5, 15, 15))
    options: dict[str, object] = {"lossless": True} if file_format == "webp" else {}
    if mode == "P":
        palette = Image.new("P", image.size, 0)
        palette.putpalette([*([0, 0, 0] if see_through else [90, 90, 90]), ink, ink, ink])
        palette.paste(1, (5, 5, 15, 15))
        image = palette
        if see_through:
            options["transparency"] = 0
    elif mode != "RGBA":
        image = image.convert(mode)
    buffer = io.BytesIO()
    image.save(buffer, format=file_format, **options)
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# parse_image -- normal (non-SVG)
# ---------------------------------------------------------------------------
class TestParseImage:
    def test_creates_blocks_container_with_image_block(self, parser):
        content = b"fake-png-bytes"
        result = parser.parse_image(content, "png")
        assert len(result.blocks) == 1
        assert result.block_groups == []
        block = result.blocks[0]
        assert block.type == "image"
        assert block.format == "base64"
        expected_b64 = base64.b64encode(content).decode("utf-8")
        assert block.data["uri"] == f"data:image/png;base64,{expected_b64}"

    def test_base64_encoding_correct(self, parser):
        content = b"\x89PNG\r\n\x1a\n"
        result = parser.parse_image(content, "jpeg")
        block = result.blocks[0]
        assert block.data["uri"].startswith("data:image/jpeg;base64,")
        # Verify base64 round-trip
        b64_part = block.data["uri"].split(",", 1)[1]
        assert base64.b64decode(b64_part) == content

    @pytest.mark.parametrize(("mode", "file_format"), [("RGBA", "png"), ("P", "png"), ("LA", "png"), ("RGBA", "webp")])
    def test_a_see_through_picture_gets_a_white_background(self, parser: ImageParser, mode: str, file_format: str) -> None:
        block = parser.parse_image(_picture(mode, file_format, see_through=True), file_format).blocks[0]

        header, payload = block.data["uri"].split(",", 1)
        assert header == "data:image/png;base64"
        shown = Image.open(io.BytesIO(base64.b64decode(payload)))
        assert shown.mode == "RGB"
        assert shown.getpixel((0, 0)) == (255, 255, 255)
        assert shown.getpixel((10, 10)) == (0, 0, 0)

    @pytest.mark.parametrize(("mode", "file_format"), [("RGBA", "png"), ("P", "png"), ("RGB", "png"), ("RGBA", "webp")])
    def test_a_picture_without_a_see_through_pixel_is_kept_as_it_is(
        self, parser: ImageParser, mode: str, file_format: str
    ) -> None:
        content = _picture(mode, file_format, see_through=False)

        uri = parser.parse_image(content, file_format).blocks[0].data["uri"]

        assert uri == f"data:image/{file_format};base64,{base64.b64encode(content).decode()}"

    def test_white_text_made_for_a_dark_page_is_kept_as_it_is(self, parser: ImageParser) -> None:
        content = _picture("RGBA", "png", see_through=True, ink=255)

        assert base64.b64decode(parser.parse_image(content, "png").blocks[0].data["uri"].split(",", 1)[1]) == content

    def test_block_index_is_zero(self, parser):
        result = parser.parse_image(b"data", "png")
        assert result.blocks[0].index == 0


# ---------------------------------------------------------------------------
# parse_image -- SVG conversion
# ---------------------------------------------------------------------------
class TestParseImageSVG:
    def test_svg_calls_conversion(self, parser):
        svg_content = b'<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>'
        fake_png_b64 = base64.b64encode(b"fakepng").decode("utf-8")

        with patch.object(parser, "svg_base64_to_png_base64", return_value=fake_png_b64) as mock_convert:
            result = parser.parse_image(svg_content, "svg")
            mock_convert.assert_called_once()
            block = result.blocks[0]
            assert block.data["uri"] == f"data:image/png;base64,{fake_png_b64}"

    def test_svg_conversion_failure_raises(self, parser):
        with patch.object(parser, "svg_base64_to_png_base64", side_effect=Exception("conversion failed")):
            with pytest.raises(DocumentProcessingError, match="Failed to convert SVG to PNG"):
                parser.parse_image(b"<svg></svg>", "svg")

    def test_svg_case_insensitive(self, parser):
        fake_png_b64 = base64.b64encode(b"fakepng").decode("utf-8")
        with patch.object(parser, "svg_base64_to_png_base64", return_value=fake_png_b64):
            result = parser.parse_image(b"<svg></svg>", "SVG")
            assert result.blocks[0].data["uri"].startswith("data:image/png;base64,")


# ---------------------------------------------------------------------------
# _is_valid_image_url
# ---------------------------------------------------------------------------
class TestIsValidImageUrl:
    def test_http_with_image_extension(self, parser):
        assert parser._is_valid_image_url("http://example.com/image.png") is True

    def test_https_with_image_extension(self, parser):
        assert parser._is_valid_image_url("https://example.com/photo.jpg") is True

    def test_https_jpeg_extension(self, parser):
        assert parser._is_valid_image_url("https://example.com/photo.jpeg") is True

    def test_https_webp_extension(self, parser):
        assert parser._is_valid_image_url("https://example.com/photo.webp") is True

    def test_https_svg_extension(self, parser):
        assert parser._is_valid_image_url("https://example.com/icon.svg") is True

    def test_non_http_scheme_returns_false(self, parser):
        assert parser._is_valid_image_url("ftp://example.com/image.png") is False

    def test_none_returns_false(self, parser):
        assert parser._is_valid_image_url(None) is False

    def test_empty_string_returns_false(self, parser):
        assert parser._is_valid_image_url("") is False

    def test_non_string_returns_false(self, parser):
        assert parser._is_valid_image_url(12345) is False

    def test_http_url_without_image_extension_still_valid(self, parser):
        # The implementation returns True for any valid http/https URL
        # because it says "allow it but will check content-type later"
        assert parser._is_valid_image_url("https://example.com/api/image?id=123") is True

    def test_relative_path_returns_false(self, parser):
        assert parser._is_valid_image_url("/images/photo.png") is False


# ---------------------------------------------------------------------------
# _is_valid_image_content_type
# ---------------------------------------------------------------------------
class TestIsValidImageContentType:
    def test_image_png(self, parser):
        assert parser._is_valid_image_content_type("image/png") is True

    def test_image_jpeg(self, parser):
        assert parser._is_valid_image_content_type("image/jpeg") is True

    def test_image_webp(self, parser):
        assert parser._is_valid_image_content_type("image/webp") is True

    def test_image_svg(self, parser):
        assert parser._is_valid_image_content_type("image/svg+xml") is True

    def test_text_html_returns_false(self, parser):
        assert parser._is_valid_image_content_type("text/html") is False

    def test_application_json_returns_false(self, parser):
        assert parser._is_valid_image_content_type("application/json") is False

    def test_none_returns_false(self, parser):
        assert parser._is_valid_image_content_type(None) is False

    def test_empty_string_returns_false(self, parser):
        assert parser._is_valid_image_content_type("") is False

    def test_image_with_charset_suffix(self, parser):
        assert parser._is_valid_image_content_type("image/png; charset=utf-8") is True

    def test_case_insensitive(self, parser):
        assert parser._is_valid_image_content_type("Image/PNG") is True


# ---------------------------------------------------------------------------
# _fetch_single_url
# ---------------------------------------------------------------------------
def _fetcher(status=200, content_type="image/png", content=b"fake-image-data", url="https://example.com/image.png"):
    fetcher = MagicMock()
    fetcher.get = AsyncMock(
        return_value=PublicFetchResponse(
            url=url, status_code=status, headers={"content-type": content_type}, content=content
        )
    )
    return fetcher


class TestFetchSingleUrl:
    @pytest.mark.asyncio
    async def test_data_image_url_returned_as_is(self, parser):
        fetcher = _fetcher()
        data_url = "data:image/png;base64,iVBORw0KGgo="
        result = await parser._fetch_single_url(fetcher, data_url, allow_remote_fetch=True)
        assert result == data_url
        fetcher.get.assert_not_called()

    @pytest.mark.asyncio
    async def test_data_image_non_svg_returned_as_is(self, parser):
        data_url = "data:image/jpeg;base64,/9j/4AAQ"
        result = await parser._fetch_single_url(_fetcher(), data_url, allow_remote_fetch=True)
        assert result == data_url

    @pytest.mark.asyncio
    async def test_svg_data_url_converted(self, parser):
        fake_png_b64 = base64.b64encode(b"fake-png").decode("utf-8")
        svg_data_url = "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4="

        with patch.object(ImageParser, "svg_base64_to_png_base64_async", AsyncMock(return_value=fake_png_b64)) as mock_convert:
            result = await parser._fetch_single_url(_fetcher(), svg_data_url, allow_remote_fetch=True)
            mock_convert.assert_called_once_with(svg_data_url)
            assert result == f"data:image/png;base64,{fake_png_b64}"

    @pytest.mark.asyncio
    async def test_invalid_url_returns_none(self, parser):
        fetcher = _fetcher()
        result = await parser._fetch_single_url(fetcher, "ftp://not-http.com/img.png", allow_remote_fetch=True)
        assert result is None
        fetcher.get.assert_not_called()

    @pytest.mark.asyncio
    async def test_http_url_success(self, parser):
        with patch("app.modules.parsers.image_parser.image_parser.get_extension_from_mimetype", return_value="png"):
            result = await parser._fetch_single_url(_fetcher(), "https://example.com/image.png", allow_remote_fetch=True)

        assert result == f"data:image/png;base64,{base64.b64encode(b'fake-image-data').decode()}"

    @pytest.mark.asyncio
    async def test_http_url_invalid_content_type(self, parser):
        result = await parser._fetch_single_url(
            _fetcher(content_type="text/html"), "https://example.com/not-image",
            allow_remote_fetch=True
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_http_url_empty_content(self, parser):
        with patch("app.modules.parsers.image_parser.image_parser.get_extension_from_mimetype", return_value="png"):
            result = await parser._fetch_single_url(_fetcher(content=b""), "https://example.com/empty.png", allow_remote_fetch=True)

        assert result is None

    @pytest.mark.asyncio
    async def test_http_url_no_extension(self, parser):
        with patch("app.modules.parsers.image_parser.image_parser.get_extension_from_mimetype", return_value=None):
            result = await parser._fetch_single_url(_fetcher(), "https://example.com/img", allow_remote_fetch=True)

        assert result is None

    @pytest.mark.asyncio
    async def test_http_url_svg_extension_converts(self, parser):
        fetcher = _fetcher(
            content_type="image/svg+xml",
            content=b'<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>',
        )
        fake_png_b64 = base64.b64encode(b"fake-png").decode("utf-8")

        with patch("app.modules.parsers.image_parser.image_parser.get_extension_from_mimetype", return_value="svg"), \
             patch.object(ImageParser, "svg_base64_to_png_base64_async", AsyncMock(return_value=fake_png_b64)):
            result = await parser._fetch_single_url(fetcher, "https://example.com/icon.svg", allow_remote_fetch=True)

        assert result == f"data:image/png;base64,{fake_png_b64}"

    @pytest.mark.asyncio
    async def test_http_403_returns_none(self, parser):
        result = await parser._fetch_single_url(_fetcher(status=403), "https://example.com/protected.png", allow_remote_fetch=True)
        assert result is None

    @pytest.mark.asyncio
    async def test_http_404_returns_none(self, parser):
        result = await parser._fetch_single_url(_fetcher(status=404), "https://example.com/missing.png", allow_remote_fetch=True)
        assert result is None

    @pytest.mark.asyncio
    async def test_fetch_error_returns_none(self, parser):
        fetcher = MagicMock()
        fetcher.get = AsyncMock(side_effect=PublicFetchError("connection refused"))

        result = await parser._fetch_single_url(fetcher, "https://example.com/img.png", logger=parser.logger, allow_remote_fetch=True)
        assert result is None
        assert "Network error" in parser.logger.warning.call_args[0][0]

    @pytest.mark.asyncio
    async def test_generic_exception_returns_none(self, parser):
        fetcher = MagicMock()
        fetcher.get = AsyncMock(side_effect=Exception("unexpected"))

        result = await parser._fetch_single_url(fetcher, "https://example.com/img.png", allow_remote_fetch=True)
        assert result is None


# ---------------------------------------------------------------------------
# _fetch_single_url -- SSRF: document-supplied URLs must not reach internal hosts
# ---------------------------------------------------------------------------
_PUBLIC_DNS = {"cdn.example.com": ["93.184.215.14"], "internal.example.com": ["10.0.0.5"]}


@pytest.fixture
def fake_dns(monkeypatch):
    def fake_getaddrinfo(host, *_, **__):
        if host not in _PUBLIC_DNS:
            raise socket.gaierror(f"unknown host {host}")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 0)) for a in _PUBLIC_DNS[host]]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)


def _recording_fetcher(handler):
    seen = []

    def record(request):
        seen.append(request)
        return handler(request)

    return PublicUrlFetcher(transport=httpx.MockTransport(record)), seen


class TestFetchSingleUrlBlocksInternalHosts:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1:9411/SSRF-MARKER-ALPHA.png",
            "http://localhost/x.png",
            "http://169.254.169.254/latest/meta-data/x.png",
            "http://10.0.0.5/admin.png",
            "http://internal.example.com/logo.png",
        ],
    )
    async def test_internal_address_is_never_requested(self, parser, fake_dns, url):
        fetcher, seen = _recording_fetcher(lambda r: httpx.Response(200, headers={"content-type": "image/png"}, content=b"x"))

        result = await parser._fetch_single_url(fetcher, url, allow_remote_fetch=True)

        assert result is None
        assert seen == []

    @pytest.mark.asyncio
    async def test_redirect_to_metadata_address_is_not_followed(self, parser, fake_dns):
        fetcher, seen = _recording_fetcher(
            lambda r: httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/x.png"})
        )

        result = await parser._fetch_single_url(fetcher, "https://cdn.example.com/logo.png", allow_remote_fetch=True)

        assert result is None
        assert len(seen) == 1

    @pytest.mark.asyncio
    async def test_public_image_is_still_fetched(self, parser, fake_dns):
        fetcher, seen = _recording_fetcher(
            lambda r: httpx.Response(200, headers={"content-type": "image/png"}, content=b"png-bytes")
        )

        result = await parser._fetch_single_url(fetcher, "https://cdn.example.com/logo.png", allow_remote_fetch=True)

        assert result == f"data:image/png;base64,{base64.b64encode(b'png-bytes').decode()}"
        assert len(seen) == 1


# ---------------------------------------------------------------------------
# urls_to_base64
# ---------------------------------------------------------------------------
class TestUrlsToBase64:
    @pytest.mark.asyncio
    async def test_multiple_urls(self, parser):
        """Multiple URLs processed concurrently."""
        fake_b64 = "data:image/png;base64,abc"
        with patch.object(ImageParser, "_fetch_single_url", new_callable=AsyncMock, return_value=fake_b64):
            result = await parser.urls_to_base64(["https://a.com/1.png", "https://b.com/2.png"], allow_remote_fetch=True)
        assert len(result) == 2
        assert all(r == fake_b64 for r in result)

    @pytest.mark.asyncio
    async def test_mixed_success_failure(self, parser):
        """Mix of successful and failed URL fetches."""
        call_count = [0]

        async def mock_fetch(fetcher, url, logger=None, **_kwargs):
            call_count[0] += 1
            if "fail" in url:
                return None
            return "data:image/png;base64,abc"

        with patch.object(ImageParser, "_fetch_single_url", side_effect=mock_fetch):
            result = await parser.urls_to_base64(["https://ok.com/1.png", "https://fail.com/2.png", "https://ok.com/3.png"], allow_remote_fetch=True)
        assert len(result) == 3
        assert result[0] == "data:image/png;base64,abc"
        assert result[1] is None
        assert result[2] == "data:image/png;base64,abc"

    @pytest.mark.asyncio
    async def test_one_document_makes_a_limited_number_of_fetches(self, parser, monkeypatch) -> None:
        """Failed fetches count, a URL is fetched once, and inline images are not fetches."""
        monkeypatch.setattr(image_parser_module, "_MAX_REMOTE_IMAGES", 3)
        inline = "data:image/png;base64,abc"
        fetch = AsyncMock(side_effect=lambda _f, url, **_k: url if url.startswith("data:") else None)
        with patch.object(ImageParser, "_fetch_single_url", fetch):
            urls = [f"https://slow.example/{i}.png" for i in range(10)]
            result = await parser.urls_to_base64([*urls, urls[0], inline, inline], allow_remote_fetch=True)
        assert [c.args[1] for c in fetch.await_args_list] == [*urls[:3], inline]
        assert result == [None] * 11 + [result[-1]] * 2 and result[-1]

    @pytest.mark.asyncio
    async def test_a_slow_server_holds_a_fetch_only_for_so_long(self, parser, monkeypatch) -> None:
        monkeypatch.setattr(image_parser_module, "_IMAGE_FETCH_DEADLINE_S", 0.01)
        monkeypatch.setattr(image_parser_module, "_REMOTE_IMAGES_DEADLINE_S", 0.05)
        monkeypatch.setattr(image_parser_module, "_MAX_PARALLEL_IMAGE_FETCHES", 1)

        async def drip(*_a: object) -> None:
            await asyncio.sleep(30)

        get = AsyncMock(side_effect=drip)
        with patch.object(image_parser_module.PublicUrlFetcher, "get", get):
            urls = [f"https://slow.example/{i}.png" for i in range(50)]
            assert await asyncio.wait_for(parser.urls_to_base64(urls, allow_remote_fetch=True), 5) == [None] * 50
        assert get.await_count < 10

    @pytest.mark.asyncio
    async def test_a_fetch_gets_only_the_time_left_for_all_of_them(self, parser, monkeypatch) -> None:
        monkeypatch.setattr(image_parser_module, "_REMOTE_IMAGES_DEADLINE_S", 5.0)
        fetch = AsyncMock(return_value=None)
        with patch.object(ImageParser, "_fetch_single_url", fetch):
            await parser.urls_to_base64(["https://slow.example/a.png"], allow_remote_fetch=True)
        assert 0 < fetch.await_args.kwargs["deadline_s"] <= 5.0

    @pytest.mark.asyncio
    async def test_a_repeated_image_is_counted_each_time_it_appears(self, parser, monkeypatch) -> None:
        image = "data:image/png;base64,abc"
        monkeypatch.setattr(image_parser_module, "INDEX_RECORD_IMAGE_BYTES", 2 * len(image))
        fetch = AsyncMock(return_value=image)
        with patch.object(ImageParser, "_fetch_single_url", fetch):
            result = await parser.urls_to_base64(["https://x.example/a.png"] * 5, allow_remote_fetch=True)
        assert fetch.await_count == 1
        assert result == [image, image, None, None, None]

    @pytest.mark.asyncio
    async def test_a_later_repeat_does_not_take_the_room_of_an_earlier_image(self, parser, monkeypatch) -> None:
        big, small = "data:image/png;base64," + "a" * 80, "data:image/png;base64,b"
        monkeypatch.setattr(image_parser_module, "INDEX_RECORD_IMAGE_BYTES", 2 * len(big))
        monkeypatch.setattr(image_parser_module, "_MAX_PARALLEL_IMAGE_FETCHES", 1)
        fetch = AsyncMock(side_effect=lambda _f, url, **_k: big if url.endswith("a.png") else small)
        a, b = "https://x.example/a.png", "https://x.example/b.png"
        with patch.object(ImageParser, "_fetch_single_url", fetch):
            assert await parser.urls_to_base64([a, b, a, a], allow_remote_fetch=True) == [big, small, big, None]

    @pytest.mark.asyncio
    async def test_empty_urls(self, parser):
        """Empty URL list returns empty list."""
        result = await parser.urls_to_base64([], allow_remote_fetch=True)
        assert result == []

    @pytest.mark.asyncio
    async def test_already_base64_url(self, parser):
        """Already-base64 URLs pass through."""
        data_url = "data:image/png;base64,iVBORw0KGgo="
        with patch.object(ImageParser, "_fetch_single_url", new_callable=AsyncMock, return_value=data_url):
            result = await parser.urls_to_base64([data_url], allow_remote_fetch=True)
        assert result[0] == data_url


# ---------------------------------------------------------------------------
# svg_base64_to_png_base64
# ---------------------------------------------------------------------------
class TestSvgBase64ToPngBase64:
    def test_valid_svg(self, parser):
        """Valid SVG base64 converts to PNG base64."""
        svg_content = '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100"><rect/></svg>'
        svg_b64 = base64.b64encode(svg_content.encode()).decode()

        with patch("app.modules.parsers.image_parser.image_parser.svg2png", return_value=b"fake-png"):
            result = ImageParser._svg_to_png_in_process(svg_b64)
        expected = base64.b64encode(b"fake-png").decode()
        assert result == expected

    def test_a_see_through_svg_gets_a_white_background(self) -> None:
        """Black text on nothing became a black square for the model."""
        svg_b64 = base64.b64encode(b'<svg xmlns="http://www.w3.org/2000/svg" width="9" height="9"><text>a</text></svg>').decode()
        with patch("app.modules.parsers.image_parser.image_parser.svg2png", return_value=b"p") as render:
            ImageParser._svg_to_png_in_process(svg_b64)
        assert render.call_args.kwargs["background_color"] == "white"

    def test_svg_with_data_uri_prefix(self, parser):
        """SVG with data:image/svg+xml;base64, prefix works."""
        svg_content = '<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>'
        svg_b64 = base64.b64encode(svg_content.encode()).decode()
        data_uri = f"data:image/svg+xml;base64,{svg_b64}"

        with patch("app.modules.parsers.image_parser.image_parser.svg2png", return_value=b"fake-png"):
            result = ImageParser._svg_to_png_in_process(data_uri)
        assert result == base64.b64encode(b"fake-png").decode()

    def test_invalid_base64_raises(self, parser):
        """Invalid base64 raises DocumentProcessingError."""
        with pytest.raises(DocumentProcessingError, match="Invalid base64"):
            ImageParser._svg_to_png_in_process("not-valid-base64!!!")

    def test_non_svg_content_raises(self, parser):
        """Non-SVG content raises DocumentProcessingError."""
        non_svg = base64.b64encode(b"this is not SVG content").decode()
        with pytest.raises(DocumentProcessingError, match="not appear to be valid SVG"):
            ImageParser._svg_to_png_in_process(non_svg)

    def test_svg2png_none_raises(self, parser):
        """When cairosvg is not available, raises DocumentProcessingError with dependency message."""
        svg_content = '<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>'
        svg_b64 = base64.b64encode(svg_content.encode()).decode()

        with patch("app.modules.parsers.image_parser.image_parser.svg2png", None):
            with pytest.raises(DocumentProcessingError) as exc_info:
                ImageParser._svg_to_png_in_process(svg_b64)
            # Verify the message mentions cairosvg dependency
            assert "cairosvg" in str(exc_info.value).lower()
            assert "dependency" in str(exc_info.value).lower()

    def test_svg_conversion_error_raises_document_processing_error(self, parser):
        """SVG conversion errors are wrapped in DocumentProcessingError."""
        svg_content = '<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>'
        svg_b64 = base64.b64encode(svg_content.encode()).decode()

        # Mock svg2png to raise an error
        with patch("app.modules.parsers.image_parser.image_parser.svg2png", side_effect=RuntimeError("SVG rendering failed")):
            with pytest.raises(DocumentProcessingError, match="SVG to PNG conversion failed"):
                ImageParser._svg_to_png_in_process(svg_b64)

    def test_custom_dimensions(self, parser):
        """Custom output_width and output_height are passed to svg2png."""
        svg_content = '<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>'
        svg_b64 = base64.b64encode(svg_content.encode()).decode()

        with patch("app.modules.parsers.image_parser.image_parser.svg2png", return_value=b"png") as mock_svg2png:
            ImageParser._svg_to_png_in_process(svg_b64, output_width=200, output_height=300)
            call_kwargs = mock_svg2png.call_args[1]
            assert call_kwargs["output_width"] == 200
            assert call_kwargs["output_height"] == 300

    def test_with_background_color(self, parser):
        """background_color is passed to svg2png."""
        svg_content = '<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>'
        svg_b64 = base64.b64encode(svg_content.encode()).decode()

        with patch("app.modules.parsers.image_parser.image_parser.svg2png", return_value=b"png") as mock_svg2png:
            ImageParser._svg_to_png_in_process(svg_b64, background_color="white")
            call_kwargs = mock_svg2png.call_args[1]
            assert call_kwargs["background_color"] == "white"


# ---------------------------------------------------------------------------
# _extract_svg_dimensions
# ---------------------------------------------------------------------------
class TestExtractSvgDimensions:
    def test_width_height_attributes(self):
        svg = '<svg width="200" height="300"><rect/></svg>'
        w, h = ImageParser._extract_svg_dimensions(svg)
        assert w == 200
        assert h == 300

    def test_width_height_with_units(self):
        svg = '<svg width="200px" height="300pt"><rect/></svg>'
        w, h = ImageParser._extract_svg_dimensions(svg)
        assert w == 200
        assert h == 300

    def test_viewbox_fallback(self):
        svg = '<svg viewBox="0 0 400 600"><rect/></svg>'
        w, h = ImageParser._extract_svg_dimensions(svg)
        assert w == 400
        assert h == 600

    def test_no_dimensions(self):
        svg = '<svg><rect/></svg>'
        w, h = ImageParser._extract_svg_dimensions(svg)
        assert w is None
        assert h is None

    def test_no_svg_tag(self):
        w, h = ImageParser._extract_svg_dimensions("<div>not svg</div>")
        assert w is None
        assert h is None

    def test_width_only_viewbox_for_height(self):
        svg = '<svg width="200" viewBox="0 0 400 600"><rect/></svg>'
        w, h = ImageParser._extract_svg_dimensions(svg)
        assert w == 200
        assert h == 600

    def test_height_only_viewbox_for_width(self):
        svg = '<svg height="300" viewBox="0 0 400 600"><rect/></svg>'
        w, h = ImageParser._extract_svg_dimensions(svg)
        assert w == 400
        assert h == 300

    def test_invalid_width_value(self):
        svg = '<svg width="abc" height="300"><rect/></svg>'
        w, h = ImageParser._extract_svg_dimensions(svg)
        # "abc" has no digits, so width is None => viewBox fallback
        assert h == 300

    def test_float_dimensions(self):
        svg = '<svg width="200.5" height="300.7"><rect/></svg>'
        w, h = ImageParser._extract_svg_dimensions(svg)
        assert w == 200
        assert h == 300


# ---------------------------------------------------------------------------
# _sanitize_svg_content
# ---------------------------------------------------------------------------
class TestSanitizeSvgContent:
    def test_adds_xmlns_when_missing(self):
        svg = '<svg><rect/></svg>'
        result = ImageParser._sanitize_svg_content(svg)
        assert b'xmlns="http://www.w3.org/2000/svg"' in result

    def test_preserves_existing_xmlns(self):
        svg = '<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>'
        result = ImageParser._sanitize_svg_content(svg)
        # Should not duplicate
        assert result.count(b'xmlns="http://www.w3.org/2000/svg"') == 1

    def test_adds_xlink_namespace(self):
        svg = '<svg xmlns="http://www.w3.org/2000/svg"><use xlink:href="#id"/></svg>'
        result = ImageParser._sanitize_svg_content(svg)
        assert b'xmlns:xlink="http://www.w3.org/1999/xlink"' in result

    def test_no_svg_tag_returns_as_is(self):
        content = "<div>not svg</div>"
        result = ImageParser._sanitize_svg_content(content)
        assert result == content.encode("utf-8")

    def test_returns_bytes(self):
        svg = '<svg><rect/></svg>'
        result = ImageParser._sanitize_svg_content(svg)
        assert isinstance(result, bytes)

    def test_xmlns_prefix_only(self):
        """SVG with xmlns: prefix but no base xmlns."""
        svg = '<svg xmlns:custom="http://custom.com"><rect/></svg>'
        result = ImageParser._sanitize_svg_content(svg)
        assert b'xmlns="http://www.w3.org/2000/svg"' in result

    def test_resolves_css_var_fallbacks(self) -> None:
        svg = '<svg xmlns="http://www.w3.org/2000/svg"><rect fill="var(--fill-0, #B4B4B4)"/></svg>'
        result = ImageParser._sanitize_svg_content(svg)
        assert b'fill="#B4B4B4"' in result
        assert b'var(' not in result


# ---------------------------------------------------------------------------
# _resolve_css_var_fallbacks
# ---------------------------------------------------------------------------
class TestResolveCssVarFallbacks:
    def test_attribute_fallback(self) -> None:
        assert ImageParser._resolve_css_var_fallbacks('fill="var(--fill-0, #B4B4B4)"') == 'fill="#B4B4B4"'

    def test_style_fallback(self) -> None:
        result = ImageParser._resolve_css_var_fallbacks('style="fill: var(--a,#fff); stroke: var(--b, red)"')
        assert result == 'style="fill: #fff; stroke: red"'

    def test_fallback_with_parentheses(self) -> None:
        result = ImageParser._resolve_css_var_fallbacks('fill="var(--c, rgb(1, 2, 3))"')
        assert result == 'fill="rgb(1, 2, 3)"'

    def test_nested_var_fallback(self) -> None:
        result = ImageParser._resolve_css_var_fallbacks('fill="var(--a, var(--b, #123456))"')
        assert result == 'fill="#123456"'

    def test_var_without_fallback_left_as_is(self) -> None:
        svg = 'fill="var(--a)" stroke="var(--b, #000)"'
        assert ImageParser._resolve_css_var_fallbacks(svg) == 'fill="var(--a)" stroke="#000"'

    def test_unbalanced_var_left_as_is(self) -> None:
        svg = 'fill="var(--a, #fff"'
        assert ImageParser._resolve_css_var_fallbacks(svg) == svg

    def test_unbalanced_inner_var_keeps_resolved_prefix(self) -> None:
        svg = 'stroke="var(--a, red)" fill="var(--b, var(--c, #fff)"'
        result = ImageParser._resolve_css_var_fallbacks(svg)
        assert result == 'stroke="red" fill="var(--b, var(--c, #fff)"'

    def test_deep_nesting_does_not_recurse(self) -> None:
        depth = 50_000
        svg = 'fill="' + 'var(--a, ' * depth + '#123456' + ')' * depth + '"'
        assert ImageParser._resolve_css_var_fallbacks(svg) == 'fill="#123456"'

    def test_no_var_unchanged(self) -> None:
        svg = '<svg><rect fill="#B4B4B4"/></svg>'
        assert ImageParser._resolve_css_var_fallbacks(svg) is svg

    def test_svg_with_css_var_colors_converts(self) -> None:
        """The file-icon SVGs that failed to index with "invalid literal for int() with base 16: 'ar'"."""
        # cairosvg imports but cannot load without the native cairo library.
        if image_parser_module.svg2png is None:
            pytest.skip("cairosvg is not available")
        svg = (
            '<svg width="100%" height="100%" viewBox="0 0 13 9" fill="none" xmlns="http://www.w3.org/2000/svg">'
            '<rect width="13" height="9" rx="1.45455" fill="var(--fill-0, #B4B4B4)"/>'
            '<path d="M4 3H5V6H4Z" fill="var(--fill-0, #212225)"/>'
            '</svg>'
        )
        png_b64 = ImageParser._svg_to_png_in_process(base64.b64encode(svg.encode()).decode())
        assert base64.b64decode(png_b64).startswith(b"\x89PNG")
