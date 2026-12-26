"""This turn's evidence in a Private-mode chat, and which citations its answer may keep.

A Private-mode turn shows the model only evidence retrieved for the person asking now, in this turn; earlier turns'
evidence is never replayed (`private_history.py`). The passages go into the person's message as `<doc>` elements, each
under the citation id (``refN``) the turn's `CitationRefMapper` gives its block, the same ids every other renderer
of the turn uses.

An answer may cite only those ids, or a block link of this turn's evidence. Every other link target the model
writes (another id, a record id, a URL, a path) is reduced to the link's words, and a bare URL outside the set is
removed, so an answer cannot point at a record the turn did not show.

A passage can hold several blocks (a table's rows, a form's fields) under one id. A citation of such a passage is
pointed at the block of it that shares the most words with the claim it follows, so the link opens that block.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

import regex

from app.ai_mode.tokens import estimate_tokens
from app.modules.retrieval.context.evidence import TEXT_CUT_KEY
from app.modules.retrieval.context.ranking import overlap_scores
from app.modules.retrieval.context.units import unit_children
from app.utils.citations import (
    canonicalize_loose_ref_links,
    extract_tiny_ref,
    is_citation_label,
    ref_number,
    split_ref_groups,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping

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
    # A passage of several blocks: each block's link and text, in the order shown. Empty for a single block.
    blocks: tuple[tuple[str, str], ...] = ()
    # Cut to fit the room: its start only, so its blocks were not shown whole.
    trimmed: bool = False

    def rendered(self) -> str:
        return render_doc(self.ref, self.title, self.text)


def _unit_text(unit: Mapping[str, Any]) -> str:
    content = unit.get("content")
    if isinstance(content, str) and content.strip():
        return content.strip()
    children = [c.get("content") for c in unit_children(dict(unit)) if isinstance(c, dict)]
    text = "\n".join(c.strip() for c in children if isinstance(c, str) and c.strip())
    if text:
        return text
    # A table returned as its summary alone (no text rows) is still evidence: its summary is the passage.
    summary = content[0] if isinstance(content, tuple) and content and isinstance(content[0], str) else ""
    return summary.strip()


_BLOCK_INDEX: Final = "#blockIndex="


def _unit_blocks(unit: Mapping[str, Any], url: str) -> tuple[tuple[str, str], ...]:
    """The link and text of each block a passage of several blocks shows (the unit's children)."""
    # shortcut: a relative link (no public frontend URL configured) is no citation target `normalize_citations_and_chunks`
    # reads, so such a passage keeps its one link; resolve the block through the ref mapper if that setup matters.
    if isinstance(unit.get("content"), str) or _BLOCK_INDEX not in url or not url.startswith(("https://", "http://")):
        return ()
    base = url[: url.rindex(_BLOCK_INDEX)]
    blocks = tuple(
        (f"{base}{_BLOCK_INDEX}{index}", content.strip())
        for child in unit_children(dict(unit))
        if isinstance(index := child.get("block_index"), int) and not isinstance(index, bool)
        and isinstance(content := child.get("content"), str) and content.strip() and not content.startswith("data:")
    )
    return blocks if len(blocks) > 1 else ()


# The least a trimmed passage keeps: below this it would show a title and a sliver, not evidence.
_MIN_TRIMMED_TOKENS: Final = 40
_TRIM_MARK: Final = " …"


# How far back a cut looks for a space before it settles for a character boundary (scripts written without spaces).
_TRIM_WORD_WINDOW: Final = 80


def _clean_cut(text: str, end: int) -> int:
    """``end`` moved back to a boundary a reader sees as one: the last space within reach, else the last grapheme
    cluster boundary (never between a letter and its vowel sign, inside a conjunct or an emoji sequence)."""
    space = text.rfind(" ", max(0, end - _TRIM_WORD_WINDOW), end + 1)
    if space > 0:
        return space
    boundary = 0
    for cluster in regex.finditer(r"\X", text[: end + _TRIM_WORD_WINDOW]):
        if cluster.end() > end:
            break
        boundary = cluster.end()
    return boundary


def _trimmed(ref: str, title: str, text: str, max_tokens: int) -> str | None:
    """The longest start of ``text``, cut at a word or grapheme boundary, whose rendered passage (with a trim mark)
    fits ``max_tokens``; None when even a useful start does not fit."""
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if estimate_tokens(render_doc(ref, title, text[:mid].rstrip() + _TRIM_MARK)) <= max_tokens:
            low = mid
        else:
            high = mid - 1
    kept = text[: _clean_cut(text, low)].rstrip() if low < len(text) else text
    if not kept or estimate_tokens(kept) < _MIN_TRIMMED_TOKENS:
        return None
    return kept + _TRIM_MARK


def passages_from_units(
    units: Iterable[Mapping[str, Any]],
    records: Mapping[str, Mapping[str, Any]],
    mapper: CitationRefMapper,
    *,
    max_tokens: int | None,
    first_max_tokens: int | None = None,
    keep: int = 1,
    trim_first: bool = False,
) -> list[ShownPassage]:
    """This turn's evidence, in the order given, kept within ``max_tokens`` (whole passages only). The first ``keep``
    passages may use up to ``first_max_tokens`` together when that is more, so a share smaller than the passages a
    turn must show still shows them. With ``trim_first``, a first passage larger than that is cut to fit (its start,
    marked), rather than showing nothing.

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
        cap = max_tokens
        if len(shown) < keep and first_max_tokens is not None and max_tokens is not None:
            cap = max(max_tokens, first_max_tokens)
        blocks = _unit_blocks(unit, url)
        if cap is not None and spent + tokens > cap:
            cut = _trimmed(mapper.peek_ref(url), title, text, cap) if trim_first and not shown else None
            if cut is None:
                break
            text = cut
            blocks = _blocks_in_prefix(blocks, text)
            tokens = estimate_tokens(render_doc(mapper.peek_ref(url), title, text))
        spent += tokens
        seen.add(url)
        shown.append(ShownPassage(mapper.get_or_create_ref(url), title, text, tokens, blocks, trimmed=text != _unit_text(unit) or bool(unit.get(TEXT_CUT_KEY))))
    return shown


def _blocks_in_prefix(blocks: tuple[tuple[str, str], ...], prefix: str) -> tuple[tuple[str, str], ...]:
    """The blocks a cut passage still shows whole, found in order: a later row with the same text as an earlier one
    is shown only where its own place is inside the cut."""
    kept: list[tuple[str, str]] = []
    position = 0
    for url, block_text in blocks:
        at = prefix.find(block_text, position)
        if at < 0:
            break
        kept.append((url, block_text))
        position = at + len(block_text)
    return tuple(kept)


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


def _ids_in(written: str) -> int:
    """How many citation ids a removed link or bare URL names, read as the finished answer's normalization reads them
    (`cited_ref_ids`), so a form it accepts counts and one it rejects does not."""
    from app.utils.citations import cited_ref_ids

    return cited_ref_ids(written)

# Anything a markdown renderer (GFM autolinks included) could turn into a link: any scheme, `www.` and `mailto:`,
# in any case, with the parentheses or angle brackets around it.
_BARE_URL_RE: Final = re.compile(
    r"(?:(\()|(<))?(?P<url>\b(?:[a-z][a-z0-9+.\-]*://|www\.|mailto:)[^\s<>\"'`\])]*)(?(1)\))(?(2)>)",
    re.IGNORECASE,
)
# Link words that are only a citation number say nothing once the link is gone.
_AROUND_A_NUMBER: Final = " \t\n,;."
_SLOT: Final = "\x00"


def accept_turn_citations(
    text: str, mapper: CitationRefMapper, passages: Iterable[ShownPassage] = (),
) -> tuple[str, int, int]:
    """`accepted_turn_citations` without the count of citation ids removed."""
    return accepted_turn_citations(text, mapper, passages)[:3]


def accepted_turn_citations(
    text: str, mapper: CitationRefMapper, passages: Iterable[ShownPassage] = (),
) -> tuple[str, int, int, int]:
    """``text`` with only citations of this turn's evidence: a link whose target is one of the turn's ids, or one of
    its block links, stays; any other link keeps its words and loses its target (words that are only a label or a
    number go too); a bracketed or bare id outside the set and a bare URL outside it are removed. A kept link to one
    of ``passages`` that holds several blocks then points at the block its claim came from. Returns the text, the
    counts kept and removed, and how many of those removed named a citation id (``refN``, ``https://refN.xyz``)."""
    ref_to_url = mapper.ref_to_url
    passages = list(passages)
    # The blocks a passage of several blocks shows are cited by their own links too, as the passage's ref is.
    urls = set(ref_to_url.values()) | {url for passage in passages for url, _ in passage.blocks}
    kept_links: list[str] = []
    kept = removed = removed_refs = 0

    def keep(link_text: str) -> str:
        kept_links.append(link_text)
        return f"{_SLOT}{len(kept_links) - 1}{_SLOT}"

    def link(match: re.Match[str]) -> str:
        nonlocal kept, removed, removed_refs
        space, bang, words, target = match.groups()
        target = target[1:-1].strip() if target.startswith("<") else target
        if target in ref_to_url or target in urls:
            kept += 1
            return space + keep(f"{bang}[{words}]({target})")
        removed += 1
        removed_refs += _ids_in(match.group(0))
        dropped = _only_cites(words, target)
        return "" if dropped else space + words

    def bracket(match: re.Match[str]) -> str:
        nonlocal kept, removed, removed_refs
        if match.group(1) in ref_to_url:
            kept += 1
            return keep(f"[source]({match.group(1)})")
        removed += 1
        removed_refs += 1
        return ""

    def bare(match: re.Match[str]) -> str:
        nonlocal removed, removed_refs
        if match.group(1) in ref_to_url:
            return match.group(0)
        removed += 1
        removed_refs += 1
        return ""

    def bare_url(match: re.Match[str]) -> str:
        nonlocal removed, removed_refs
        if match.group("url") in urls:
            return match.group(0)
        removed += 1
        removed_refs += bool(extract_tiny_ref(match.group("url").rstrip(".,;:!?)")))  # not ref8.xyz.example
        return ""

    # Kept links are set aside while the rest is searched, so nothing outside them can pass as one. A loosely
    # written id (`REF1`, `ref 1`) is read as the id the answer will show, as the presenter reads it.
    text = _LINK_RE.sub(link, split_ref_groups(canonicalize_loose_ref_links(text.replace(_SLOT, ""))))
    text = _BRACKET_REF_RE.sub(bracket, text)
    text = _BARE_URL_RE.sub(bare_url, _BARE_REF_RE.sub(bare, text))
    text = re.sub(f"{_SLOT}(\\d+){_SLOT}", lambda m: kept_links[int(m.group(1))], text)
    return _cite_blocks(text, passages, ref_to_url), kept, removed, removed_refs


# A fenced code block's opening line: up to three spaces, then three or more backticks or tildes.
_FENCE_RE: Final = re.compile(r" {0,3}(`{3,}|~{3,})")
_BACKTICKS_RE: Final = re.compile(r"`+")
# A link of an earlier turn's answer that is a citation: to a record's page, or to a citation id.
_RECORD_LINK_RE: Final = re.compile(r"/record/[^/\s]+(?:/preview)?(?:[#?]|$)|^ref\d+$")
# Citation numbers with only blanks between them. Never three digits: "10 000" is a figure.
_NUMBER_LIST_RE: Final = re.compile(r"\d{1,2}(?:\s+\d{1,2})+")
# What may stand between two citations of one run: blanks and one comma or semicolon (ASCII or full-width, and the
# ideographic comma). A full stop ends a sentence, so it never joins a run.
_BETWEEN_CITATIONS_RE: Final = re.compile(r"[ \t]*[,;\uff0c\u3001\uff1b]?[ \t]*")


def _code_spans(text: str) -> list[tuple[int, int]]:
    """Where ``text`` holds code: fenced blocks (to their closing fence, or to the end) and inline code spans."""
    spans: list[tuple[int, int]] = []
    fence: tuple[str, int, int] | None = None  # character, length, start
    prose_start = 0
    pos = 0
    for line in text.splitlines(keepends=True):
        opener = _FENCE_RE.match(line)
        if fence is None and opener:
            spans += _inline_code(text, prose_start, pos)
            fence = (opener.group(1)[0], len(opener.group(1)), pos)
        elif fence is not None and opener and opener.group(1)[0] == fence[0] and len(opener.group(1)) >= fence[1] \
                and not line[opener.end():].strip():
            spans.append((fence[2], pos + len(line)))
            fence, prose_start = None, pos + len(line)
        pos += len(line)
    if fence is not None:
        spans.append((fence[2], len(text)))
    else:
        spans += _inline_code(text, prose_start, len(text))
    return spans


def _inline_code(text: str, start: int, end: int) -> list[tuple[int, int]]:
    """Inline code spans between ``start`` and ``end``: a run of backticks to the next run of the same length."""
    runs = [(m.start(), m.end()) for m in _BACKTICKS_RE.finditer(text, start, end)]
    by_length: dict[int, list[int]] = {}
    for i, (a, b) in enumerate(runs):
        by_length.setdefault(b - a, []).append(i)
    spans: list[tuple[int, int]] = []
    taken = -1
    for i, (a, b) in enumerate(runs):
        if i <= taken:
            continue
        same = by_length[b - a]
        k = bisect.bisect_right(same, i)
        if k < len(same):
            spans.append((a, runs[same[k]][1]))
            taken = same[k]
    return spans


def _only_cites(words: str, target: str, badges: Collection[str] = ()) -> bool:
    """Whether a link's words only name its source: a label, a number, or several short numbers ("1 2") on a citation's
    link. On any other link such a list is the answer's own ("open 24 7")."""
    words = words.strip(_AROUND_A_NUMBER)
    # Of a group of sources, the number of any of them.
    numbers = [ref_number(source) for source in re.split(r"[,;]", target)]
    if is_citation_label(words, (*(numbers if all(numbers) else ()), *badges)):
        return True
    # The whole target first: a record's address may hold a comma of its own.
    return _NUMBER_LIST_RE.fullmatch(words) is not None and (
        _RECORD_LINK_RE.search(target) is not None
        or all(_RECORD_LINK_RE.search(source) or extract_tiny_ref(source) for source in re.split(r"[,;]", target))
    )


def _badge_numbers(text: str) -> frozenset[str]:
    """The numbers of a stored answer's badges: they count from 1, so a number that follows on is one, a figure is not."""
    code = _code_spans(text)
    numbers = {
        m.group(3).strip(_AROUND_A_NUMBER) for m in _LINK_RE.finditer(text)
        if not m.group(2) and not any(start <= m.start(2) < end for start, end in code)
    }
    last = 0
    while str(last + 1) in numbers:
        last += 1
    return frozenset(str(n) for n in range(1, last + 1))


def _citation_edits(prose: str, offset: int, badges: frozenset[str] = frozenset()) -> list[tuple[int, int, str]]:
    """The citations in a stretch of prose, as (start, end, replacement) in the answer's positions: a link keeps its
    words unless they are only a label or a number; an id goes. A run of citations goes with the blanks and the
    separators between them and the blanks before it (after it, when it opens a line)."""
    found: list[tuple[int, int, str]] = []
    for m in _LINK_RE.finditer(prose):
        _space, bang, words, target = m.groups()
        target = target[1:-1].strip() if target.startswith("<") else target
        label = _only_cites(words, target, badges)
        # The whole target first: a record's address may hold a comma or a semicolon of its own.
        cites = label or _RECORD_LINK_RE.search(target) or all(
            _RECORD_LINK_RE.search(source.strip()) for source in re.split(r"[,;]", target)
        )
        if bang or not cites:
            continue
        found.append((m.start(2), m.end(), "" if label else words))
    links = [(m.start(), m.end()) for m in _LINK_RE.finditer(prose)]
    starts = [a for a, _ in links]
    for pattern in (_BRACKET_REF_RE, _BARE_REF_RE):
        for m in pattern.finditer(prose):
            k = bisect.bisect_right(starts, m.start()) - 1
            if k < 0 or m.start() >= links[k][1]:  # an id inside a link is the link's to keep or drop
                found.append((m.start(), m.end(), ""))
    edits: list[tuple[int, int, str]] = []
    reach = 0
    for start, end, words in sorted(found):
        # An id inside a bracketed id ("[ ref3 ]") is the bracket's: of overlapping matches the first is kept.
        if start < reach:
            continue
        reach = end
        if edits and not words and not edits[-1][2] \
                and _BETWEEN_CITATIONS_RE.fullmatch(prose, edits[-1][1], start):
            edits[-1] = (edits[-1][0], end, "")
        else:
            edits.append((start, end, words))
    tidy: list[tuple[int, int, str]] = []
    for start, end, words in edits:
        left, right = start, end
        if not words:
            while left > 0 and prose[left - 1] in " \t":
                left -= 1
            if left == start and (start == 0 or prose[start - 1] == "\n"):
                while right < len(prose) and prose[right] in " \t":
                    right += 1
        tidy.append((left + offset, right + offset, words))
    return tidy


def replayable_answer(text: str) -> str:
    """An earlier answer as a later turn replays it, with its citations removed: links to a record or to a citation id
    keep their words, unless the words are only a label or a number; then the link goes, with the blanks and
    separators that stood only between citations. Citation ids go too. The model then sees only this turn's ids, and
    neither copies an old link nor reuses an old id. Code and every other part of the answer stay byte for byte. A pure
    function of the stored text: the replayed history is the same bytes on every turn, so it stays cached."""
    # A loosely written id (`REF1`, `#ref1`) is read as this turn's answer filter reads it, or it would cite this turn's.
    parts, pos = [], 0
    for start, end in sorted(_code_spans(text)):
        parts += [split_ref_groups(canonicalize_loose_ref_links(text[pos:start])), text[start:end]]
        pos = end
    text = "".join([*parts, split_ref_groups(canonicalize_loose_ref_links(text[pos:]))])
    edits: list[tuple[int, int, str]] = []
    badges = _badge_numbers(text)
    pos = 0
    for start, end in sorted(_code_spans(text)):
        edits += _citation_edits(text[pos:start], pos, badges)
        pos = end
    edits += _citation_edits(text[pos:], pos, badges)
    out, last = [], 0
    for start, end, words in edits:
        out += [text[last:start], words]
        last = end
    return "".join([*out, text[last:]])


def _best_block(claim: str, blocks: tuple[tuple[str, str], ...]) -> str | None:
    """The link of the block sharing the most with ``claim`` (`ranking.overlap_scores`). None when no block shares a
    word; the first block wins a tie."""
    scores = overlap_scores(claim, [text for _, text in blocks])
    best = max(range(len(blocks)), key=lambda i: scores[i])
    return blocks[best][0] if scores[best] > 0 else None


def _claim_before(text: str, start: int) -> str:
    """The words a citation at ``start`` follows: the last stretch of text with a word in it between the citations
    before it in the same paragraph. Only text before the citation is read, so a streamed prefix cites the same."""
    paragraph = text[text.rfind("\n\n", 0, start) + 1: start]
    stretches = _LINK_RE.split(paragraph)[::5]
    return next((part for part in reversed(stretches) if re.search(r"[^\W_]", part)), "")


def _cite_blocks(text: str, passages: Iterable[ShownPassage], ref_to_url: Mapping[str, str]) -> str:
    """Each link to a passage of several blocks, pointed at the block its claim came from."""
    blocks_by_url = {ref_to_url.get(p.ref, ""): p.blocks for p in passages if p.blocks}
    if not blocks_by_url:
        return text

    def point(match: re.Match[str]) -> str:
        space, bang, words, target = match.groups()
        bare = target[1:-1].strip() if target.startswith("<") else target
        blocks = blocks_by_url.get(ref_to_url.get(bare, bare))
        block = _best_block(_claim_before(text, match.start()), blocks) if blocks else None
        return f"{space}{bang}[{words}]({block})" if block else match.group(0)

    return _LINK_RE.sub(point, text)


# A streamed answer is sent only up to where nothing later can change it: before a link still open (a link never
# spans a line, so a newline ends the wait) and before the last word, which may still grow into a URL or an id.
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
    def held(part: str) -> bool:
        # However long: text released from an open link would stop being a prefix of the filtered answer once the
        # link closes on a target outside the turn (its bracket and target are then removed).
        return _open_link_start(part) is not None

    while True:
        if held(text):
            text = text[: _open_link_start(text)]
        text = text[: len(text) - len(_LAST_WORD_RE.search(text).group())]
        # Leaving out the last word can reopen a link that closed inside it.
        if not held(text):
            return text


__all__ = [
    "ShownPassage", "accept_turn_citations", "block_index_of_url", "evidence_text", "passages_from_units", "render_doc",
    "replayable_answer", "settled_for_stream",
]
