"""Inline SVG written as text (``;utf8,``) in a page's image source is rendered, not decoded as base64."""
import base64

import pytest

from app.modules.parsers.image_parser.image_parser import ImageParser

SVG = "<svg xmlns='http://www.w3.org/2000/svg' width='10' height='10'>\n  <rect width='10' height='10'/>\n</svg>"


@pytest.mark.parametrize("url", ["data:image/svg+xml;utf8," + SVG, "data:image/svg+xml,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%20width='10'%20height='10'%3E%3C/svg%3E"])
def test_a_text_payload_is_base64_encoded(url: str) -> None:
    out = ImageParser._svg_data_url_as_base64(url)
    assert out.startswith("data:image/svg+xml;base64,")
    assert b"<svg" in base64.b64decode(out.split(",", 1)[1])


def test_a_base64_payload_is_left_alone() -> None:
    url = "data:image/svg+xml;base64," + base64.b64encode(SVG.encode()).decode()
    assert ImageParser._svg_data_url_as_base64(url) == url


@pytest.mark.asyncio
async def test_the_text_svg_becomes_a_png() -> None:
    out = await ImageParser.urls_to_base64(["data:image/svg+xml;utf8," + SVG], allow_remote_fetch=False)
    assert out[0] is not None and out[0].startswith("data:image/png;base64,")


@pytest.mark.asyncio
async def test_the_text_payload_is_normalised_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    seen: list[str] = []
    real = ImageParser._svg_data_url_as_base64

    def spy(url: str) -> str:
        seen.append(threading.current_thread().name)
        return real(url)

    monkeypatch.setattr(ImageParser, "_svg_data_url_as_base64", staticmethod(spy))
    out = await ImageParser.urls_to_base64(["data:image/svg+xml;utf8," + SVG], allow_remote_fetch=False)
    assert out[0] is not None
    assert seen and seen[0] != threading.main_thread().name
