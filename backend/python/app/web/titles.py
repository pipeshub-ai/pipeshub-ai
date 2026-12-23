"""Titles of web pages and search hits, as a reader sees them."""

import re

# Formatting inside a run of text: removed without a space, so "H<sub>2</sub>O" stays "H2O".
_INLINE = frozenset("b strong i em u span sub sup small mark font content".split())
# Tags that wrap text and go only with their closing tag. Alone, "<b>" may be the title's subject: "HTML <b> vs <strong>".
_WRAPPERS = _INLINE | {"p"}
_TAG = re.compile(r"<(/?)([a-z][\w:-]*)((?:\s+[\w:-]+\s*=\s*(?:\"[^\"]*\"|'[^']*'))*)\s*(/?)>", re.IGNORECASE)


def _gap(name: str) -> str:
    return "" if name in _INLINE else " "


def plain_title(title: str) -> str:
    """A title on one line without the markup some sources put in it (``<content styleCode="bold">…<br/>``).
    Only a known shape of tag goes, so "List<String>" and "p < 0.05" stay.

    One pass: a closing tag pairs with the latest opening of its name, so ``<b>a <b>b</b> c</b>`` loses both pairs.
    """
    pieces: list[str] = []
    unclosed: dict[str, list[int]] = {}
    pos = 0
    for tag in _TAG.finditer(title):
        pieces.append(title[pos:tag.start()])
        pos = tag.end()
        closing, name, attributes, self_closing = tag.group(1), tag.group(2).lower(), tag.group(3), tag.group(4)
        if closing:
            if attributes or self_closing:
                pieces.append(tag.group(0))
                continue
            openings = unclosed.get(name)
            if not openings:
                # Nothing it closes: it may be the title's subject ("HTML <b> vs </b>", "List</String>").
                pieces.append(tag.group(0))
                continue
            pieces[openings.pop()] = _gap(name)
            pieces.append(_gap(name))
        elif self_closing or name == "br":
            pieces.append(" " if name == "br" else _gap(name))
        elif attributes or name in _WRAPPERS:
            # An opening with attributes is markup whether or not it is closed; a bare one only once it is.
            unclosed.setdefault(name, []).append(len(pieces))
            pieces.append(_gap(name) if attributes else tag.group(0))
        else:
            pieces.append(tag.group(0))
    pieces.append(title[pos:])
    return " ".join("".join(pieces).split())
