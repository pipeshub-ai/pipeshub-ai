"""Titles of web pages and search hits, as a reader sees them."""

import re

# A closing or self-closing tag, one with an attribute, or an opening tag of a text element.
_TITLE_TAG = re.compile(
    r"</[a-z][\w:-]*\s*>|<[a-z][\w:-]*\s*/>|<[a-z][\w:-]*(?:\s+[\w:-]+\s*=\s*(?:\"[^\"]*\"|'[^']*'))+\s*/?>"
    r"|<(?:b|strong|i|em|u|br|p|span|sub|sup|small|mark|font|content)>",
    re.IGNORECASE,
)


def plain_title(title: str) -> str:
    """A title on one line without the markup some sources put in it (``<content styleCode="bold">…<br/>``).
    Only a known shape of tag goes, so "List<String>" and "p < 0.05" stay."""
    return " ".join(_TITLE_TAG.sub(" ", title).split())
