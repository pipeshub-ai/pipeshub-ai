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

# A markdown link with any target: the target ends at the first ")" that is not inside parentheses.
_LINK_RE: Final = re.compile(r"\[([^\[\]\n]*)\]\(\s*([^()\s]*(?:\([^()\s]*\)[^()\s]*)*)\s*\)")
_BRACKET_REF_RE: Final = re.compile(r"\[\s*(ref\d+)\s*\]")
_BARE_REF_RE: Final = re.compile(r"(?<![\w/.=(\[-])(ref\d+)(?![\w/-])")
_BARE_URL_RE: Final = re.compile(r"(?<![(\w])https?://[^\s)\]>]+")
_LABELS: Final = frozenset({"source", "sources", "src", "ref", "cite", "citation", ""})


def accept_turn_citations(text: str, mapper: CitationRefMapper) -> tuple[str, int, int]:
    """``text`` with only citations of this turn's evidence: a link whose target is one of the turn's ids, or one of
    its block links, stays; any other link keeps its words and loses its target; a bracketed or bare id outside the
    set and a bare URL outside it are removed. Returns the text and the counts kept and removed."""
    ref_to_url = mapper.ref_to_url
    urls = set(ref_to_url.values())
    kept = removed = 0

    def link(match: re.Match[str]) -> str:
        nonlocal kept, removed
        words, target = match.group(1), match.group(2)
        if target in ref_to_url or target in urls:
            kept += 1
            return match.group(0)
        removed += 1
        return "" if words.strip().lower() in _LABELS else words

    def bracket(match: re.Match[str]) -> str:
        nonlocal kept, removed
        if match.group(1) in ref_to_url:
            kept += 1
            return f"[source]({match.group(1)})"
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
        if match.group(0) in urls:
            return match.group(0)
        removed += 1
        return ""

    text = _LINK_RE.sub(link, text)
    text = _BRACKET_REF_RE.sub(bracket, text)
    # Links are settled; what is left outside them is bare.
    parts = re.split(r"(\[[^\[\]\n]*\]\([^)\n]*\))", text)
    for i in range(0, len(parts), 2):
        parts[i] = _BARE_URL_RE.sub(bare_url, _BARE_REF_RE.sub(bare, parts[i]))
    return "".join(parts), kept, removed


__all__ = ["ShownPassage", "accept_turn_citations", "block_index_of_url", "evidence_text", "passages_from_units", "render_doc"]
