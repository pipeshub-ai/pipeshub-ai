"""This turn's evidence in a Private-mode chat, and which citations its answer may keep.

A Private-mode turn shows the model only evidence retrieved for the person asking now, in this turn; earlier turns'
evidence is never replayed (`private_history.py`). The passages go into the person's message as `<doc>` elements, each
under the citation id (``refN``) the turn's `CitationRefMapper` gives its block, the same ids every other renderer
of the turn uses.

An answer may cite only those ids, or a block link of this turn's evidence. Every other link target the model
writes (another id, a record id, a URL, a path) is reduced to the link's words, and a bare URL outside the set is
removed, so an answer cannot point at a record the turn did not show.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from app.ai_mode.tokens import estimate_tokens
from app.modules.retrieval.context.units import unit_children

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from app.utils.chat_helpers import CitationRefMapper

# --- the canonical evidence bytes ---------------------------------------------------------------------------------

_ATTR_ESCAPES: Final = {"&": "&amp;", '"': "&quot;", "<": "&lt;", ">": "&gt;", "\n": " ", "\r": " ", "\t": " "}
_BODY_CLOSE_RE: Final = re.compile(r"</doc\s*>", re.IGNORECASE)


def _attr(value: str) -> str:
    return "".join(_ATTR_ESCAPES.get(ch, ch) for ch in value)


def render_doc(ref: str, title: str, text: str) -> str:
    """One passage as the model sees it. The title cannot close its attribute and the text cannot close the
    element, so a document cannot write markup that reads as the runtime's."""
    body = _BODY_CLOSE_RE.sub("&lt;/doc&gt;", text.strip())
    return f'<doc id="{ref}" title="{_attr(title.strip())}">\n{body}\n</doc>'


@dataclass(frozen=True)
class ShownPassage:
    ref: str
    title: str
    text: str
    tokens: int

    def rendered(self) -> str:
        return render_doc(self.ref, self.title, self.text)


def _unit_text(unit: Mapping[str, Any]) -> str:
    content = unit.get("content")
    if isinstance(content, str) and content.strip():
        return content.strip()
    children = [c.get("content") for c in unit_children(dict(unit)) if isinstance(c, dict)]
    return "\n".join(c.strip() for c in children if isinstance(c, str) and c.strip())


def passages_from_units(
    units: Iterable[Mapping[str, Any]],
    records: Mapping[str, Mapping[str, Any]],
    mapper: CitationRefMapper,
    *,
    max_tokens: int | None,
) -> list[ShownPassage]:
    """This turn's evidence, most relevant first, kept within ``max_tokens`` (whole passages only).

    Each passage is minted its id on the turn's mapper only when it is kept, so the ids the model can cite are
    exactly the passages it was shown.
    """
    shown: list[ShownPassage] = []
    spent = 0
    seen: set[str] = set()
    for unit in units:
        url = unit.get("block_web_url") or ""
        text = _unit_text(unit)
        if not url or url in seen or not text or text.startswith("data:image"):
            continue
        record = records.get(unit.get("virtual_record_id") or "") or {}
        title = str(record.get("record_name") or (unit.get("metadata") or {}).get("recordName") or "")
        tokens = estimate_tokens(render_doc(mapper.peek_ref(url), title, text))
        if max_tokens is not None and spent + tokens > max_tokens:
            break
        spent += tokens
        seen.add(url)
        shown.append(ShownPassage(mapper.get_or_create_ref(url), title, text, tokens))
    return shown


def block_index_of_url(url: str, record_id: str) -> int | None:
    """The block index a block preview URL names, when it is a block of ``record_id``."""
    match = re.search(r"/record/([^/?#]+)/preview#blockIndex=(\d+)$", url or "")
    return int(match.group(2)) if match and match.group(1) == record_id else None


def evidence_text(passages: Iterable[ShownPassage]) -> str:
    return "\n".join(p.rendered() for p in passages)


# --- citations in an answer ---------------------------------------------------------------------------------------

# A markdown link or image: link text with one level of nested brackets; a target in angle brackets or one whose
# parentheses balance, escapes allowed; an optional title. Leading blanks are captured so a link dropped whole
# leaves no stray space.
_LINK_RE: Final = re.compile(
    r"([ \t]*)(!?)\[((?:[^\[\]\n]|\[[^\[\]\n]*\])*)\]"
    r"\(\s*(<[^<>\n]*>|(?:\\.|[^\s()\\]|\((?:\\.|[^\s()\\])*\))*)"
    r"(?:\s+(?:\"[^\"\n]*\"|'[^'\n]*'|\([^()\n]*\)))?\s*\)"
)
_BRACKET_REF_RE: Final = re.compile(r"\[\s*(ref\d+)\s*\]")
_BARE_REF_RE: Final = re.compile(r"(?<![\w/.=(\[-])(ref\d+)(?![\w/-])")
# Anything a markdown renderer (GFM autolinks included) could turn into a link: any scheme, `www.` and `mailto:`,
# in any case, with the parentheses or angle brackets around it.
_BARE_URL_RE: Final = re.compile(
    r"(?:(\()|(<))?(?P<url>\b(?:[a-z][a-z0-9+.\-]*://|www\.|mailto:)[^\s<>\"'`\])]*)(?(1)\))(?(2)>)",
    re.IGNORECASE,
)
_LABELS: Final = frozenset({"source", "sources", "src", "ref", "cite", "citation", ""})
# Link words that are only a citation number say nothing once the link is gone.
_NUMBER_ONLY_RE: Final = re.compile(r"[\d\s,;.]*")
_SLOT: Final = "\x00"


def accept_turn_citations(text: str, mapper: CitationRefMapper) -> tuple[str, int, int]:
    """``text`` with only citations of this turn's evidence: a link whose target is one of the turn's ids, or one of
    its block links, stays; any other link keeps its words and loses its target (words that are only a label or a
    number go too); a bracketed or bare id outside the set and a bare URL outside it are removed. Returns the text
    and the counts kept and removed."""
    ref_to_url = mapper.ref_to_url
    urls = set(ref_to_url.values())
    kept_links: list[str] = []
    kept = removed = 0

    def keep(link_text: str) -> str:
        kept_links.append(link_text)
        return f"{_SLOT}{len(kept_links) - 1}{_SLOT}"

    def link(match: re.Match[str]) -> str:
        nonlocal kept, removed
        space, bang, words, target = match.groups()
        target = target[1:-1].strip() if target.startswith("<") else target
        if target in ref_to_url or target in urls:
            kept += 1
            return space + keep(f"{bang}[{words}]({target})")
        removed += 1
        dropped = words.strip().lower() in _LABELS or _NUMBER_ONLY_RE.fullmatch(words)
        return "" if dropped else space + words

    def bracket(match: re.Match[str]) -> str:
        nonlocal kept, removed
        if match.group(1) in ref_to_url:
            kept += 1
            return keep(f"[source]({match.group(1)})")
        removed += 1
        return ""

    def bare(match: re.Match[str]) -> str:
        nonlocal removed
        if match.group(1) in ref_to_url:
            return match.group(0)
        removed += 1
        return ""

    def bare_url(match: re.Match[str]) -> str:
        nonlocal removed
        if match.group("url") in urls:
            return match.group(0)
        removed += 1
        return ""

    # Kept links are set aside while the rest is searched, so nothing outside them can pass as one.
    text = _LINK_RE.sub(link, text.replace(_SLOT, ""))
    text = _BRACKET_REF_RE.sub(bracket, text)
    text = _BARE_URL_RE.sub(bare_url, _BARE_REF_RE.sub(bare, text))
    text = re.sub(f"{_SLOT}(\\d+){_SLOT}", lambda m: kept_links[int(m.group(1))], text)
    return text, kept, removed


# A streamed answer is sent only up to where nothing later can change it: before a link still open (up to this many
# characters, past which it is not a link worth waiting for) and before the last word, which may still grow into a
# URL or an id.
_STREAM_HOLD_MAX_CHARS: Final = 400
_LAST_WORD_RE: Final = re.compile(r"\s*\S*\Z")


def _close_paren(text: str, start: int) -> int | None:
    depth = 0
    i = start
    while i < len(text):
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        elif ch == "\n":
            return i
        i += 1
    return None


def _open_link_start(text: str) -> int | None:
    """Where a markdown link that has not closed yet starts, if one has not."""
    depth, start, i = 0, 0, 0
    while i < len(text):
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "[":
            if depth == 0:
                start = i - 1 if i and text[i - 1] == "!" else i
            depth += 1
        elif ch == "\n":
            depth = 0
        elif ch == "]" and depth:
            depth -= 1
            if depth == 0:
                if i + 1 == len(text):
                    return start
                if text[i + 1] == "(":
                    close = _close_paren(text, i + 1)
                    if close is None:
                        return start
                    i = close
                elif text[i + 1] == "[":
                    depth = 1
                    i += 1
        i += 1
    return start if depth else None


def settled_for_stream(text: str) -> str:
    """The part of a streamed answer that later text cannot turn into a link or an id: filtering it gives a prefix
    of what filtering the whole answer gives, so it can be sent as it streams."""
    end = len(text)

    def held(part: str) -> bool:
        start = _open_link_start(part)
        return start is not None and end - start <= _STREAM_HOLD_MAX_CHARS

    while True:
        if held(text):
            text = text[: _open_link_start(text)]
        text = text[: len(text) - len(_LAST_WORD_RE.search(text).group())]
        # Leaving out the last word can reopen a link that closed inside it.
        if not held(text):
            return text


__all__ = [
    "ShownPassage", "accept_turn_citations", "block_index_of_url", "evidence_text", "passages_from_units", "render_doc",
    "settled_for_stream",
]
