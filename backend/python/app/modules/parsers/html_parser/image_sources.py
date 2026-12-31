"""The image sources of an HTML document, as the HTML parsers read them.

One function decides what an ``<img>`` points at, so a check made before storing
a document and the extraction made when it is indexed cannot disagree about
which URLs are in it. Only the standard library is imported, so a worker process can use it
without loading the HTML converter.
"""
from __future__ import annotations

from html.parser import HTMLParser
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

    from bs4.element import Tag


def img_source(img_tag: Tag) -> str:
    """The ``src`` of an ``<img>``, else the first ``srcset`` entry; empty when it has neither."""
    src = img_tag.get("src", "").strip()
    if not src:
        srcset = img_tag.get("srcset", "")
        if srcset:
            first_part = srcset.split(",")[0].split()
            if first_part:
                src = first_part[0].strip()
    return src


class _Images(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.sources: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "img":
            self.sources.append(img_source({name: value or "" for name, value in attrs}))


def iter_img_sources(html_content: str) -> Iterator[str]:
    """The source of every ``<img>`` of ``html_content``, in order, empty ones included."""
    # The tokenizer BeautifulSoup reads with, without building its tree: nested tags made that seconds of CPU.
    parser = _Images()
    parser.feed(html_content)
    parser.close()
    yield from parser.sources
