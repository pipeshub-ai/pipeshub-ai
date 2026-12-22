"""HTML hrefs with spaces and parentheses, from parsing to embedded text."""

import pytest

from app.models.blocks import BlocksContainer, BlockType
from app.modules.parsers.html_parser.html_to_blocks import HtmlToBlocksConverter
from tests.unit.modules.transformers.test_vectorstore_embedding_text import (
    _capturing_vectorstore,
    _index,
)

PNG = "data:image/png;base64,iVBORw0KGgo="


def _convert(body: str) -> BlocksContainer:
    return HtmlToBlocksConverter().convert(f"<html><body>{body}</body></html>")


async def _embedded(container: BlocksContainer) -> list[str]:
    vs, capture = _capturing_vectorstore()
    await _index(vs, container)
    return capture.dense


def _texts(container: BlocksContainer) -> list[str]:
    return [b.data.strip() for b in container.blocks if b.type == BlockType.TEXT and b.data]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("anchor", "stored_href", "embedded"),
    [
        (
            '<a href="https://en.wikipedia.org/wiki/New York">New York</a> is big',
            "https://en.wikipedia.org/wiki/New%20York",
            "New York is big",
        ),
        (
            '<a href="https://en.wikipedia.org/wiki/New York (state)#History">History</a> next',
            "https://en.wikipedia.org/wiki/New%20York%20%28state%29#History",
            "History next",
        ),
        (
            '<a href="https://example.com/docs/Report (final).pdf">Report</a> ok',
            "https://example.com/docs/Report%20%28final%29.pdf",
            "Report ok",
        ),
        (
            '<a href="https://example.com/docs/Report (Q3 (final)).pdf">Report</a> ok',
            "https://example.com/docs/Report%20%28Q3%20%28final%29%29.pdf",
            "Report ok",
        ),
        (
            '<a href="https://en.wikipedia.org/wiki/New York (borough (Manhattan))#History">'
            "History</a> next",
            "https://en.wikipedia.org/wiki/New%20York%20%28borough%20%28Manhattan%29%29#History",
            "History next",
        ),
        (
            '<a href="https://example.com/wiki/New York (borough (Manhattan))">Page</a>',
            "https://example.com/wiki/New%20York%20%28borough%20%28Manhattan%29%29",
            "Page",
        ),
        (
            '<a href="https://en.wikipedia.org/wiki/New&nbsp;York&nbsp;(state)#History">History</a> next',
            "https://en.wikipedia.org/wiki/New%C2%A0York%C2%A0%28state%29#History",
            "History next",
        ),
        (
            '<a href="https://en.wikipedia.org/wiki/New York">https://en.wikipedia.org/wiki/New York</a>'
            " is big",
            "https://en.wikipedia.org/wiki/New%20York",
            "en.wikipedia.org is big",
        ),
        (
            '<a href="https://example.com/docs/Report (final).pdf">'
            "https://example.com/docs/Report (final).pdf</a>",
            "https://example.com/docs/Report%20%28final%29.pdf",
            "example.com",
        ),
        (
            '<a href="https://example.com/guide">https://example.com/guide for details</a>',
            "https://example.com/guide",
            "example.com for details",
        ),
        (
            '<a href="https://example.com/docs">https://example.com/docs (opens in a new tab)</a>',
            "https://example.com/docs",
            "example.com (opens in a new tab)",
        ),
        (
            '<a href="https://example.com/docs/Acme Corp" title="Acme">Acme Corp</a> ok',
            '(https://example.com/docs/Acme%20Corp "Acme")',
            "Acme Corp ok",
        ),
    ],
)
async def test_href_is_stored_encoded_and_embedded_as_anchor_text(
    anchor: str, stored_href: str, embedded: str
) -> None:
    container = _convert(f"<p>{anchor}</p>")

    [stored] = _texts(container)
    assert stored_href in stored
    assert await _embedded(container) == [embedded]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("href", "encoded"),
    [
        ("https://example.com/a b", "https://example.com/a%20b"),
        (
            "https://example.com/docs/New York (HQ).pdf",
            "https://example.com/docs/New%20York%20%28HQ%29.pdf",
        ),
        (
            "https://example.com/docs/Report (Q3 (final)).pdf",
            "https://example.com/docs/Report%20%28Q3%20%28final%29%29.pdf",
        ),
        (
            "https://example.com/docs/New&nbsp;York&nbsp;(HQ).pdf",
            "https://example.com/docs/New%C2%A0York%C2%A0%28HQ%29.pdf",
        ),
    ],
)
async def test_linked_image_leaves_no_bracket_fragments(href: str, encoded: str) -> None:
    container = _convert(
        f'<p>Carol <a href="{href}"><img alt="Profile" src="{PNG}"></a> joined '
        f'<a href="{href}">the team</a></p>'
    )

    assert _texts(container) == ["Carol", f"joined [the team]({encoded})"]
    assert [b.type for b in container.blocks].count(BlockType.IMAGE) == 1
    assert [text.strip() for text in await _embedded(container)] == [
        "Carol", "joined the team", "Profile",
    ]


def test_inline_data_uri_source_is_not_encoded() -> None:
    svg = "data:image/svg+xml;base64,PHN2ZyB4bWxucz0naHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmcnPjwvc3ZnPg=="
    container = _convert(f'<p><img alt="Logo" src="{svg}"></p>')

    image = next(b for b in container.blocks if b.type == BlockType.IMAGE)
    assert image.data["uri"] == svg


def test_inline_data_uri_that_is_not_base64_gets_no_image_block() -> None:
    """An IMAGE block holds a base64 URI only; a text one would fail the page's validation."""
    svg = "data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg'></svg>"
    container = _convert(f'<p>before</p><img alt="Logo" src="{svg}">')

    assert not [b for b in container.blocks if b.type == BlockType.IMAGE]


@pytest.mark.parametrize(
    "uri",
    ["data:image/png;BASE64,AAAA", "data:image/png;base64", "data:image/svg+xml;utf8,<svg/>", "data:text/plain;base64,AAAA", ""],
)
def test_only_the_data_uri_form_the_block_validator_accepts_is_embedded(uri: str) -> None:
    from app.modules.parsers.html_parser.html_to_blocks import _is_embedded_image

    assert not _is_embedded_image(uri)


def test_a_base64_data_uri_is_embedded() -> None:
    from app.modules.parsers.html_parser.html_to_blocks import _is_embedded_image

    assert _is_embedded_image(PNG)


def test_the_markdown_lookup_counts_every_image_of_a_repeated_alt() -> None:
    """The emission advances its ordinal for every image segment; the lookup counts the same images, so the second
    image gets its own URI and an unsupported first one gets none."""
    from app.modules.parsers.html_parser.html_to_blocks import _DomWalker

    svg = "data:image/svg+xml;utf8,<svg/>"
    markdown = f"![Logo]({svg}) between ![Logo]({PNG})"
    walker = _DomWalker.__new__(_DomWalker)
    assert walker._uri_from_markdown("Logo", markdown, skip=0) is None
    assert walker._uri_from_markdown("Logo", markdown, skip=1) == PNG


def test_the_first_srcset_candidate_may_be_a_data_uri_with_a_comma_of_its_own() -> None:
    container = _convert(f'<img alt="pic" srcset="{PNG} 1x, data:image/png;base64,QUJD 2x">')
    images = [b for b in container.blocks if b.type == BlockType.IMAGE]
    assert [b.data["uri"] for b in images] == [PNG]
