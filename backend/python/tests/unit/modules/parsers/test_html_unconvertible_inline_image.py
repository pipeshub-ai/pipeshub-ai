"""An inline image the page writes as text, or one that cannot be converted, must not fail the whole page.

A ``data:image/svg+xml;utf8,<svg ...>`` source could not be turned into a base64 image; the block kept the raw
URI, block validation refused it (IMAGE_URI_INVALID) and the record ended FAILED.
"""
import logging

import pytest

from app.modules.parsers.html_parser.selectolax_html_parser import SelectolaxHtmlParser
from app.modules.transformers.block_container_validator import BlockContainerValidator

PAGE = b"""<!doctype html>
Accent colour should not leak into images.<br>
<img src="data:image/svg+xml;utf8,
<svg xmlns='http://www.w3.org/2000/svg' width='10' height='10'>
  <foreignObject width='10px' height='10px'><body xmlns='http://www.w3.org/1999/xhtml'><div></div></body></foreignObject>
</svg>">
<img alt="dot" src="data:image/png;utf8,not-base64">
"""


def _validate(container) -> None:
    BlockContainerValidator(logger=logging.getLogger("t"), record_id="r", virtual_record_id="v", record_name="p.html").validate(container)


@pytest.mark.asyncio
async def test_a_page_with_an_inline_text_image_validates_even_when_the_image_cannot_be_converted(monkeypatch) -> None:
    from app.modules.parsers.image_parser.image_parser import ImageParser

    monkeypatch.setattr(ImageParser, "_svg_data_url_as_base64", staticmethod(lambda url: url))  # the old, failing conversion
    result = await SelectolaxHtmlParser(allow_remote_fetch=False).parse(PAGE, "p.html")
    _validate(result.block_container)
    assert any("Accent colour" in str(b.data) for b in result.block_container.blocks)
    for block in result.block_container.blocks:
        if block.type.value == "image":
            assert ";base64," in block.data["uri"]


@pytest.mark.asyncio
async def test_the_text_svg_is_still_converted_when_it_can_be() -> None:
    page = b"<p>x</p><img src=\"data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='10' height='10'><rect width='10' height='10'/></svg>\">"
    result = await SelectolaxHtmlParser(allow_remote_fetch=False).parse(page, "p.html")
    _validate(result.block_container)
    assert [b for b in result.block_container.blocks if b.type.value == "image"]


@pytest.mark.asyncio
@pytest.mark.parametrize("parser_name", ["selectolax"])
async def test_a_template_placeholder_in_a_url_does_not_fail_the_page(parser_name: str) -> None:
    """``http://[WEBSERVER]/x.gif`` is not a URL (a bracketed host that is not an address): urlparse raises ValueError."""
    page = b'<a href="http://[WEBSERVER]/q">results</a><img src="http://[WEBSERVER]/onebox.gif"><p>stored on your computer</p>'
    result = await SelectolaxHtmlParser(allow_remote_fetch=False).parse(page, "onebox.html")
    assert any("stored on your computer" in str(b.data) for b in result.block_container.blocks)
