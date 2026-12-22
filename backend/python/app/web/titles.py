"""Titles of web pages and search hits, as a reader sees them."""

import re

_ATTRIBUTES = r"(?:\s+[\w:-]+\s*=\s*(?:\"[^\"]*\"|'[^']*'))*"
# Formatting inside a run of text: removed without a space, so "H<sub>2</sub>O" stays "H2O".
_INLINE = "b|strong|i|em|u|span|sub|sup|small|mark|font|content"
# A wrapper with its closing tag. Alone, "<b>" may be the title's subject: "HTML <b> vs <strong>".
_WRAPPER = re.compile(rf"<({_INLINE}|p){_ATTRIBUTES}\s*>(.*?)</\1\s*>", re.IGNORECASE | re.DOTALL)
_LINE_BREAK = re.compile(r"<br\s*/?>", re.IGNORECASE)
# What is markup whatever surrounds it: a closing or self-closing tag, or one with an attribute.
_TAG = re.compile(
    rf"</([a-z][\w:-]*)\s*>|<([a-z][\w:-]*)\s*/>|<([a-z][\w:-]*)(?:\s+[\w:-]+\s*=\s*(?:\"[^\"]*\"|'[^']*'))+\s*/?>",
    re.IGNORECASE,
)
_INLINE_NAMES = frozenset(_INLINE.split("|"))


def _unwrapped(match: re.Match[str]) -> str:
    inner = _WRAPPER.sub(_unwrapped, match.group(2))
    return inner if match.group(1).lower() in _INLINE_NAMES else f" {inner} "


def _tag_gone(match: re.Match[str]) -> str:
    name = next(group for group in match.groups() if group)
    return "" if name.lower() in _INLINE_NAMES else " "


def plain_title(title: str) -> str:
    """A title on one line without the markup some sources put in it (``<content styleCode="bold">…<br/>``).
    Only a known shape of tag goes, so "List<String>" and "p < 0.05" stay."""
    text = _WRAPPER.sub(_unwrapped, title)
    text = _TAG.sub(_tag_gone, _LINE_BREAK.sub(" ", text))
    return " ".join(text.split())
