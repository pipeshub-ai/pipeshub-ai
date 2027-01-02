import logging
import re
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from enum import Enum
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

from app.models.blocks import BlockType, GroupType
from app.models.entities import USER_EMAIL_PLACEHOLDER, answered_link
from app.utils.chat_helpers import (
    IMAGE_PLACEHOLDER_TEXT,
    as_blob_record,
    generate_text_fragment_url,
    get_enhanced_metadata,
    group_child_results,
    image_block_text,
    is_base64_image,
    valid_group_labels,
)
from app.utils.citation_fields import ASSEMBLED_TEXT, QuoteMemo, finish_answer_citations
from app.utils.error_class import error_text
from app.utils.logger import create_logger
from app.utils.logging_fields import log_event
from app.utils.text_fragments import SourceFormat, split_fragment_directive
from app.web.url import display_domain

# Initialize logger
logger = create_logger(__name__)

# Regex matching markdown links whose target is any of:
#   - internal tiny ref (ref1, ref2, ...)
#   - tiny web-ref URL (https://ref1.xyz)
#   - legacy full block web URL (/record/<id>/preview#blockIndex=N)
#   - any http(s):// URL used as a web citation target
# Kept permissive because web citations are arbitrary external URLs.
# Link text may hold a few "[", but a scan gives up past them. Answers carry model output, and
# scanning from every "[" of a long run to the next "]" takes quadratic time.
_LINK_TEXT = r'[^\[\]]*(?:\[[^\[\]]*){0,8}'
# The same for a target, whose unclosed "(" would otherwise be scanned from every link start.
_LINK_URL = r'https?://(?!\))[^)\[]*(?:\[[^)\[]*){0,8}'
_MD_LINK_PATTERN = rf'\[({_LINK_TEXT})\]\((ref\d+|{_LINK_URL})\)'

# Tiny web-ref URL format exposed to the LLM when the real URL exceeds TINY_URL_THRESHOLD.
# The embedded refN resolves through the shared CitationRefMapper, same as internal-search refs.
_TINY_WEB_REF_PATTERN = re.compile(r'^https?://(ref\d+)\.xyz/?$')

# URLs with length <= this are shown to the LLM verbatim; longer URLs are aliased as https://refN.xyz.
TINY_URL_THRESHOLD = 0

# Matches a markdown link [text](target) immediately followed by a parenthesized URL or
# bare ref that duplicates the same citation.  LLMs emit this when they see both the full
# URL (in sub-agent analyses) and the tiny-ref alias (in web-result context blocks):
#   [source](https://example.com/page) (https://ref123.xyz)
#   [source](ref5) (https://example.com/page)
_TRAILING_PAREN_URL_RE = re.compile(
    rf'(\[(?!\]){_LINK_TEXT}\]\((ref\d+|{_LINK_URL})\))'   # Grp 1: md link; Grp 2: target
    r'\s*'
    r'\((https?://[^\s)]+|ref\d+)\)'              # Grp 3: trailing URL/ref
)

# Matches two consecutive markdown links that may share the same URL target, e.g.:
#   [Bellandur Restaurants](https://ref6.xyz) [source](https://ref6.xyz)
#   [Title](ref3)[source](ref3)
_CONSECUTIVE_MD_LINKS_RE = re.compile(
    rf'(\[(?!\]){_LINK_TEXT}\]\((ref\d+|{_LINK_URL})\))'   # Grp 1: first md link; Grp 2: first target
    r'(\s*)'                                       # Grp 3: optional whitespace between links
    rf'(\[(?!\]){_LINK_TEXT}\]\((ref\d+|{_LINK_URL})\))'   # Grp 4: second md link; Grp 5: second target
)

# ── Malformed citation normalization ──────────────────────────────────────────
# Matches a markdown link whose target is a comma- or whitespace-separated list
# of two or more refs/URLs — a common LLM slip-up e.g. [source](ref1, ref2).
_LIST_URL = r'https?://(?![\s,)])[^\s,)\[]*(?:\[[^\s,)\[]*){0,8}'
_MULTI_REF_IN_LINK_RE = re.compile(
    rf'\[({_LINK_TEXT})\]\(('
    rf'(?:ref\d+|{_LIST_URL})'
    rf'(?:(?:\s*,\s*|\s+)(?:ref\d+|{_LIST_URL}))+'
    r')\)'
)

# Any markdown link, whatever its target. Matched first by the bare-ref passes
# so a ref inside an existing link's text or URL is never rewritten into a
# nested link.
_ANY_MD_LINK = rf'\[{_LINK_TEXT}\]\([^)\n\[]*(?:\[[^)\n\[]*){{0,8}}\)'

# The host of a tiny web-ref URL, ``https://refN.xyz``.
_TINY_URL = r'ref\d+\.xyz'
# What may not follow one: more of a host or a path (``ref5.xyz.example.com``, ``ref5.xyz/path``).
_TINY_URL_END = r'(?![\w/-]|\.[\w-])'

# Matches [refN] — a bracketed bare ref without a link target — which LLMs
# commonly emit instead of proper [source](refN).  Must run BEFORE
# _BARE_CITATION_NORMALIZE_RE to prevent double-bracket malformation
# (e.g. [ref3] → [[source](ref3)] when _wrap_bare_refs acts on the inner token).
_BRACKET_REF_RE = re.compile(
    rf'({_ANY_MD_LINK})'                            # Grp 1: existing md link — skip
    rf'|\[(ref\d+|https?://{_TINY_URL}/?)\](?!\()'   # Grp 2: [refN] or [https://refN.xyz], not followed by (
)

# Link target that looks like a citation ref: ``ref`` followed by hex digits and
# dashes, at least one of them a digit.  Covers the minted form ``ref12`` (see
# ``CitationRefMapper.get_or_create_ref`` in chat_helpers.py) and the
# unresolvable forms models invent from record ids, e.g.
# ``ref444d5fad-0bf9-4daa-8c29-cc133ca4a3a6``.  Ordinary words such as
# ``refund-policy`` or ``refs`` do not match.
_ANY_REF_TARGET = r'ref(?=[0-9A-Fa-f-]*\d)[0-9A-Fa-f-]+'

# Single-pass pattern used to wrap bare refN tokens and bare https://refN.xyz
# URLs that the LLM emitted outside proper markdown link syntax.
# Alternative 1 (Grp 1) matches any existing markdown link so the cursor skips
# over it — preventing double-processing of refs inside `[text](refN)`.
# Alternative 2 (Grp 2) matches a bare tiny web-ref URL.
# Alternative 3 (Grp 3) matches a bare refN word token.
_BARE_CITATION_NORMALIZE_RE = re.compile(
    rf'({_ANY_MD_LINK})'                            # Grp 1: existing md link — skip
    rf'|(https?://{_TINY_URL}/?){_TINY_URL_END}'     # Grp 2: bare tiny URL, not the start of a longer one
    # Not the name of a tiny URL: a standalone one has its scheme by now, so one left is part of a longer host or path.
    r'|\b(ref\d+)\b(?!\.xyz)'                       # Grp 3: bare refN token
)

# Includes dead ids like ref444d5fad-… so a wrapped one is unwrapped and then
# removed by _strip_unresolved_ref_citations instead of left half-stripped.
_REF_TOKEN = rf'(?:https?://ref\d+\.xyz/?|{_ANY_REF_TARGET})'

# A citation link written with extra wrapping: brackets/quotes around the
# ref, a link (or list of links) as the target, or brackets around the link,
# e.g. [source]([ref2]], [source](<ref2>), [source](ref1, [source](ref2)),
# [[source](ref2)]. Parsed by _parse_cited_link, not one regex, because the
# wrapping nests to any depth and a sentence paren after it must be kept.
# Only the first "[" of a run can start a match: a later one has the same tail to fail on.
_CITED_LINK_START_RE = re.compile(r'(?<!\[)(\[*)\[[^\[\]\n]*\]\(')
_CITED_LINK_HEAD_RE = re.compile(r'\[([^\[\]\n]*)\]\(')
_TARGET_GAP_RE = re.compile(r'[ \t.,;:]*')
_TARGET_SEP_RE = re.compile(r'[ \t]*[,;]?[ \t]*')
# LLMs mismatch ( and [, so either closes the other; quotes and <> only close
# their own opener, so [notes](ref2's-page) is not taken for a citation.
_LINK_TARGET_CLOSERS = ')]'
_WRAPPER_CLOSERS = {'[': '])', '(': ')]', '<': '>', '`': '`', '"': '"', "'": "'"}
_MAX_CITED_LINK_DEPTH = 8
_REF_TOKEN_RE = re.compile(_REF_TOKEN)


def extract_tiny_ref(target: str) -> str | None:
    """Return the inner refN from a tiny web-ref URL like https://ref1.xyz, else None."""
    if not target:
        return None
    m = _TINY_WEB_REF_PATTERN.match(target)
    return m.group(1) if m else None


def build_tiny_web_ref_url(ref: str) -> str:
    """Wrap a refN token into its LLM-facing tiny URL form (https://refN.xyz)."""
    return f"https://{ref}.xyz"


# A citation ref as a tool writes it for the model: the tiny web URL (with or
# without its scheme), or a bare ``refN`` that is not part of a word, a path, an
# assignment or a longer id. Only a whole token matches: nothing host- or
# path-like may follow (``https://ref1.xyz.evil``, ``…/path``, ``ref1.xyz``), or
# the rewrite would splice a URL into the middle of something else; nor may a
# tiny URL sit inside a longer one (``…?next=https://ref1.xyz``). Sentence
# punctuation may follow. A ref running into "…" was cut by a preview cap
# ("ref12" kept as "ref1"), so it is matched as `cut` and never taken for the
# ref it now reads as.
_REQUEST_REF_RE = re.compile(
    r'(?:(?<![\w/.=?&%#:+-])https?://|(?<![\w/.=-]))(?P<web>ref\d+)'
    r'(?:\.xyz(?:/(?![\w-]))?(?![\w/-]|\.[\w-])|(?P<webcut>(?:\.x?y?)?…))'
    r'|(?<![\w/.=-])(?P<bare>ref\d+)(?:(?P<cut>…)|(?![\w/-]|\.[\w-]))'
)

# What a ref becomes when no mapping says what it stood for. Neither a ref nor
# a URL, so the model cannot cite it and nothing resolves it.
EARLIER_TURN_REF = "earlier-turn source"


def rewrite_request_refs(text: str, ref_to_url: Mapping[str, str] | None) -> tuple[str, int, int]:
    """Make `text` safe to keep beyond the request whose refs it carries.

    ``refN`` ids are numbered per request, so a ref that outlives its request
    (a saved tool-result preview, a durable artifact) would resolve to whatever
    a later request numbers the same. Each ref `ref_to_url` knows becomes its
    URL, which is valid in any request; any other becomes ``EARLIER_TURN_REF``.
    Returns the text and the counts of refs expanded and made uncitable.
    """
    expanded = unresolved = 0

    def _replace(m: re.Match[str]) -> str:
        nonlocal expanded, unresolved
        if m.group("webcut") or m.group("cut"):
            unresolved += 1
            return f"{EARLIER_TURN_REF}…"
        url = (ref_to_url or {}).get(m.group("web") or m.group("bare"))
        if url:
            expanded += 1
            return url
        unresolved += 1
        return EARLIER_TURN_REF

    return _REQUEST_REF_RE.sub(_replace, text), expanded, unresolved


def request_refs_in(text: str) -> set[str]:
    """The ``refN`` ids `text` carries, as `rewrite_request_refs` finds them; a ref a preview cap cut is none."""
    return {
        m.group("web") or m.group("bare")
        for m in _REQUEST_REF_RE.finditer(text)
        if not (m.group("webcut") or m.group("cut"))
    }


def carry_request_refs(text: str, ref_to_url: Mapping[str, str] | None, mint: Callable[[str], str]) -> str:
    """`text` from an earlier request, with its refs made refs of this one.

    A turn kept for the request that answers its card (`parked_turn`) is put back as the model had
    it, refs and all, and this request numbers its own refs afresh: an earlier ``ref1`` would cite
    whatever this request numbers the same. So each ref `ref_to_url` (the earlier request's) knows
    becomes the ref `mint` gives its URL here, written as it was (``refN`` or its tiny URL); any
    other is made uncitable, as `rewrite_request_refs` makes it.
    """
    def _replace(m: re.Match[str]) -> str:
        if m.group("webcut") or m.group("cut"):
            return f"{EARLIER_TURN_REF}…"
        group = "web" if m.group("web") else "bare"
        url = (ref_to_url or {}).get(m.group(group))
        if not url:
            return EARLIER_TURN_REF
        start, end = m.start(group) - m.start(), m.end(group) - m.start()
        return m.group(0)[:start] + mint(url) + m.group(0)[end:]

    return _REQUEST_REF_RE.sub(_replace, text)


def _label_of_split_group(label: str, targets: list[str]) -> str:
    """The label for the links a group of sources is split into. The number of any of them only says "source": beside
    another of the group it would read as a figure of the sentence (``is_citation_label``). A lone source keeps its."""
    words = label.strip()
    return "source" if len(targets) > 1 and words and words in {ref_number(target) for target in targets} else label


def _expand_multi_ref_links(text: str) -> str:
    """Split ``[label](ref1, ref2)`` style links into separate ``[label](ref1) [source](ref2)`` links.

    Handles comma-separated and whitespace-separated ref lists inside a single
    markdown link target — a common LLM formatting mistake. The label is the
    sentence's once, so only the first link keeps it (renumbering keeps a
    meaningful label beside its number).
    """
    def _replacer(m: re.Match) -> str:
        link_text = m.group(1)
        targets = [t.strip() for t in re.split(r'[\s,]+', m.group(2)) if t.strip()]
        if len(targets) <= 1:
            return m.group(0)
        label = _label_of_split_group(link_text, targets)
        return ' '.join(f'[{label if i == 0 else "source"}]({t})' for i, t in enumerate(targets))

    return _MULTI_REF_IN_LINK_RE.sub(_replacer, text)


def split_ref_groups(text: str) -> str:
    """A link to several refs ("[x](ref1, ref2)", "[x]([ref1, ref2])") as one link for each."""
    return _expand_multi_ref_links(_unwrap_ref_link_targets(text))


def _parse_target_close(text: str, i: int, closers: str) -> int | None:
    j = _TARGET_GAP_RE.match(text, i).end()
    if j < len(text) and text[j] in closers:
        return j + 1
    # A truncated answer can end before the wrapper is closed.
    if j == len(text) or text[j] == '\n':
        return i
    return None


def _parse_ref_list(text: str, i: int, closers: str, depth: int) -> tuple[list[str], int] | None:
    """Parse ``item (sep item)* closer``; return the refs and the end past the closer."""
    refs: list[str] = []
    while True:
        item = _parse_ref_item(text, i, depth)
        if item is None:
            return None
        refs.extend(item[0])
        i = item[1]
        end = _parse_target_close(text, i, closers)
        if end is not None:
            return refs, end
        sep_end = _TARGET_SEP_RE.match(text, i).end()
        if sep_end == i and not text.startswith('[', i):
            return None
        i = sep_end


def _parse_ref_item(text: str, i: int, depth: int) -> tuple[list[str], int] | None:
    while i < len(text) and text[i] in ' \t':
        i += 1
    token = _REF_TOKEN_RE.match(text, i)
    if token:
        return [token.group(0)], token.end()
    if depth >= _MAX_CITED_LINK_DEPTH or i >= len(text) or text[i] not in _WRAPPER_CLOSERS:
        return None
    if text[i] == '[':
        link = _parse_cited_link(text, i, depth + 1)
        if link is not None:
            return link[1], link[2]
    return _parse_ref_list(text, i + 1, _WRAPPER_CLOSERS[text[i]], depth + 1)


def _parse_cited_link(text: str, i: int, depth: int) -> tuple[str, list[str], int] | None:
    """Parse ``[label](target)`` whose target holds only (wrapped) refs."""
    head = _CITED_LINK_HEAD_RE.match(text, i)
    if head is None:
        return None
    parsed = _parse_ref_list(text, head.end(), _LINK_TARGET_CLOSERS, depth)
    if parsed is None:
        return None
    return head.group(1), parsed[0], parsed[1]


def _unwrap_ref_link_targets(text: str) -> str:
    """Rewrite citation links with wrapped targets into plain ``[label](refN)`` links.

    Without this the bare-ref passes would turn the ref inside the target into
    its own link, leaving ``[source]([2](url))`` in the final answer.
    """
    out: list[str] = []
    pos = 0
    for m in _CITED_LINK_START_RE.finditer(text):
        if m.start() < pos:
            continue
        parsed = _parse_cited_link(text, m.end(1), 0)
        if parsed is None:
            continue
        label, refs, end = parsed
        outer = len(m.group(1))
        while outer and end < len(text) and text[end] == ']':
            outer -= 1
            end += 1
        label = _label_of_split_group(label, refs)
        # The label is the sentence's once (``_expand_multi_ref_links``).
        links = ' '.join(f'[{label if i == 0 else "source"}]({ref})' for i, ref in enumerate(refs))
        out.append(text[pos:m.start()] + '[' * outer + links)
        pos = end
    out.append(text[pos:])
    return ''.join(out)


def _normalize_bracket_refs(text: str) -> str:
    """Convert ``[refN]`` (bracketed bare ref) to ``[source](refN)``.

    LLMs sometimes emit ``[ref3]`` instead of ``[source](ref3)``.  If this is
    not handled first, ``_wrap_bare_refs`` converts the inner token and produces
    ``[[source](ref3)]`` — a double-bracket form that breaks renumbering because
    the regex captures the leading ``[`` as part of the link text.
    """
    def _replacer(m: re.Match) -> str:
        if m.group(1) is not None:
            return m.group(1)
        return f'[source]({m.group(2)})'

    return _BRACKET_REF_RE.sub(_replacer, text)


def _wrap_bare_refs(text: str) -> str:
    """Wrap bare ``refN`` tokens and bare ``https://refN.xyz`` URLs in markdown link syntax.

    Already-valid markdown links are left untouched (matched by the first
    alternative in ``_BARE_CITATION_NORMALIZE_RE`` so the cursor advances past them).
    """
    def _replacer(m: re.Match) -> str:
        if m.group(1) is not None:
            return m.group(1)   # existing valid markdown link — keep as-is
        if m.group(2):
            url = m.group(2)
            inner = extract_tiny_ref(url) or url
            return f'[source]({url})'
        if m.group(3):
            ref = m.group(3)
            return f'[source]({ref})'
        return m.group(0)

    return _BARE_CITATION_NORMALIZE_RE.sub(_replacer, text)


# A citation link whose target is a ref written loosely: ``[x](REF1)``, ``[x](ref 1)``, ``[x](#ref1)``, ``[x](ref_1)``,
# ``[x](ref1.xyz)``, ``[x](Citation ID: ref1)``. No later pass reads these as citations, so
# the answer showed the link's text and the claim lost its source.
_LOOSE_REF_LINK_RE = re.compile(
    rf'\[({_LINK_TEXT})\]\([ \t]*<?(?:citation[ \t]*id[ \t]*(?::[ \t]*)?)?#?ref[ _:#-]?(\d+)'
    r'(?:\.xyz)?/?>?[ \t]*\)',
    re.IGNORECASE,
)


def canonicalize_loose_ref_links(text: str) -> str:
    return _LOOSE_REF_LINK_RE.sub(lambda m: f'[{m.group(1)}](ref{m.group(2).lower()})', text)


# A tiny web-ref URL written without its scheme, ``ref5.xyz`` or ``//ref5.xyz``: models often drop ``https://`` from
# the Citation ID they copy. Every pass below reads only the full form, so the bare one stayed in the answer as a
# link to nowhere. Only a whole token: not inside a longer host, path or URL (``docs.ref5.xyz``, ``/a/ref5.xyz``,
# ``https://ref5.xyz``) or a list in a query (``?ids=a,ref5.xyz``; a list of refs is one), nor followed by more of one.
_REF_ITEM = (
    rf'(?:(?:(?:https?:)?//)?{_TINY_URL}(?:/(?![\w-]))?{_TINY_URL_END}(?![?#&=%@][\w:-])'
    rf'|ref\d+(?![\w/-]|[.?#&=%@]\w))'
)
# A list is matched from its first ref, so what comes before a comma tells a list from a query's values.
_REF_LIST = rf'(?<![\w/.:@%=?&#+-])(?<![\w/%=&+.-][,;])(?P<refs>{_REF_ITEM}(?:[,;]{_REF_ITEM})*)'
_ITEM_WITHOUT_SCHEME_RE = re.compile(rf'(^|[,;])(?://)?(?={_TINY_URL})')
# An ordinary URL. Its query or path may name a tiny one, which is then part of it.
_OTHER_URL = rf'https?://(?!{_TINY_URL}/?{_TINY_URL_END})[^\s<>"\[\]]+'
_LINK_HEAD = rf'\[{_LINK_TEXT}\]\('
_ADD_SCHEME_RE = re.compile(
    rf'(?P<head>{_LINK_HEAD})(?:(?P<target>[^)\n\[]*(?:\[[^)\n\[]*){{0,8}})(?=\)))?'
    rf'|{_OTHER_URL}|{_REF_LIST}'
)
# What the target of a citation link is made of: refs, a page listed beside them, and a link nested in the target.
_CITATION_TARGET_PART_RE = re.compile(
    rf'{_REF_LIST}|(?<![\w/.:@%=?&#+-]){_ANY_REF_TARGET}(?![\w/.?#&=%@-])|{_OTHER_URL}|{_LINK_HEAD}'
)
_CITATION_TARGET_REST = ' \t.,;:()[]<>`"\''
# ``[terms](https://example.com "ref5.xyz")``, or the title in ``'…'`` or ``(…)``: an ordinary link.
_TITLED_URL_RE = re.compile(rf'[ \t]*<?{_OTHER_URL}>?[ \t]+["\'(]')


def _is_citation_target(target: str) -> bool:
    rest = _CITATION_TARGET_PART_RE.sub('', target)
    return not rest.strip(_CITATION_TARGET_REST) and not _TITLED_URL_RE.match(target)


def _add_tiny_url_scheme(text: str) -> str:
    """Give every scheme-less tiny web-ref URL its ``https://``, so it resolves as a citation or goes as a dead one.

    A link's words are never changed, and its target only when it is a citation: ``[terms](/list?ids=a,ref5.xyz)``
    is somebody's page, and with a scheme added it would name another one.
    """
    def _replacer(m: re.Match[str]) -> str:
        if m.group("refs"):
            return _ITEM_WITHOUT_SCHEME_RE.sub(r'\1https://', m.group("refs"))
        target = m.group("target")
        if target and _is_citation_target(target):
            return m.group("head") + _ADD_SCHEME_RE.sub(_replacer, target)
        return m.group(0)

    return _ADD_SCHEME_RE.sub(_replacer, text)


def normalize_malformed_citations(text: str) -> str:
    """Coerce malformed LLM citation formats into standard ``[label](refN)`` links.

    Runs before the main citation resolution pipeline so that all subsequent
    steps see only well-formed markdown links.

    Handled patterns (non-exhaustive):

    * Loosely written ref        ``[source](REF 3)``        →  ``[source](ref3)``
    * Wrapped ref in a link      ``[source]([ref3])``       →  ``[source](ref3)``
    * Bracketed bare ref         ``[ref3]``                 →  ``[source](ref3)``
    * Multiple refs in one link  ``[source](ref1, ref2)``  →  ``[source](ref1) [source](ref2)``
    * Bare refN token            ``ref5``                   →  ``[source](ref5)``
    * Bare tiny web-ref URL      ``https://ref5.xyz``       →  ``[source](https://ref5.xyz)``
    * Tiny web-ref URL, no scheme ``//ref5.xyz``, ``ref5.xyz``  →  ``https://ref5.xyz``
    """
    text = canonicalize_loose_ref_links(text)
    text = _add_tiny_url_scheme(text)
    text = _normalize_context_label_refs(text)
    text = _unwrap_ref_link_targets(text)
    text = _expand_multi_ref_links(text)
    text = _normalize_bracket_refs(text)
    text = _wrap_bare_refs(text)
    return text


# A context block is shown to the model as ``[12|ref5] text``. A model that cites
# by copying that label leaves ``[12|`` and ``]`` around the link once the ref is
# wrapped, so the whole label (or a comma list of them) becomes the links.
_CONTEXT_LABEL_REFS_RE = re.compile(r'\[(\d+\|ref\d+(?:\s*,\s*\d+\|ref\d+)*)\]')


def _normalize_context_label_refs(text: str) -> str:
    return _CONTEXT_LABEL_REFS_RE.sub(
        lambda m: " ".join(f"[source]({label.split('|', 1)[1].strip()})" for label in m.group(1).split(",")),
        text,
    )


class WebCitationStyle(str, Enum):
    """How a web result's link and its Citation ID reach a model (``tool_state[WEB_CITATION_STYLE]``).

    ``ALIAS``: one ``url/Citation ID: https://refN.xyz`` line, token-cheap, for the chat loop, whose answer
    pipeline maps every ``refN`` back. ``SEPARATE``: ``url: <page>`` and ``Citation ID: refN`` as two fields,
    for a coding engine: only its final answer is mapped back, so an alias it fetched, wrote into a file or
    passed to a tool stayed a dead link (ENGCITE)."""

    ALIAS = "alias"
    SEPARATE = "separate"


WEB_CITATION_STYLE = "web_citation_style"


def citation_ref_for_llm(url: str, ref_mapper: "object | None") -> str | None:
    """The ``refN`` that cites ``url`` (registered in ``ref_mapper``), or None without a mapper."""
    if not url or ref_mapper is None:
        return None
    return ref_mapper.get_or_create_ref(url)


def display_url_for_llm(url: str, ref_mapper: "object | None") -> str:
    """Return the citation form the LLM should see for a web URL.

    Short URLs (<= TINY_URL_THRESHOLD) are emitted verbatim so the LLM can cite them
    directly. Longer URLs are aliased through the ref_mapper as https://refN.xyz so
    small models do not mangle them.
    """
    if not url:
        return url
    if len(url) <= TINY_URL_THRESHOLD or ref_mapper is None:
        return url
    return build_tiny_web_ref_url(citation_ref_for_llm(url, ref_mapper))

def _link_label(md_link: str) -> str:
    return md_link[1:md_link.index('](')]


def _clean_duplicate_citation_links(
    text: str,
    ref_to_url: dict[str, str] | None = None,
) -> str:
    """Remove duplicate citation links that refer to the same URL.

    Handles two LLM emission patterns:
    1. A markdown link followed by a parenthesized duplicate URL/ref:
           [source](https://example.com/page) (https://ref123.xyz)
    2. Two consecutive markdown links with different labels but the same URL:
           [Bellandur Restaurants](https://ref6.xyz) [source](https://ref6.xyz)
    In both cases the second (redundant) reference is removed.
    """
    def _trailing_paren_replacer(m: re.Match) -> str:
        md_link = m.group(1)
        link_target = m.group(2)
        trailing = m.group(3)

        if _TINY_WEB_REF_PATTERN.match(trailing):
            return md_link

        if re.match(r'^ref\d+$', link_target) or _TINY_WEB_REF_PATTERN.match(link_target):
            return md_link

        resolved_link = _resolve_ref(link_target, ref_to_url)
        resolved_trailing = _resolve_ref(trailing, ref_to_url)
        if resolved_link == resolved_trailing:
            return md_link

        return m.group(0)

    def _consecutive_links_replacer(m: re.Match) -> str:
        first_link = m.group(1)
        first_target = m.group(2)
        second_target = m.group(5)

        resolved_first = _resolve_ref(first_target, ref_to_url)
        resolved_second = _resolve_ref(second_target, ref_to_url)
        if resolved_first == resolved_second:
            second_link = m.group(4)
            # "[source](ref1) [Pricing review](ref1)": keep the link whose text names the source.
            # A dead target gets no badge, so there a URL is text worth keeping.
            first_label, second_label = _link_label(first_link), _link_label(second_link)
            if _REF_TOKEN_RE.fullmatch(resolved_first):
                if _is_real_url_text(second_label) and not _is_real_url_text(first_label):
                    return second_link
                disposable = _is_label_or_id
            else:
                disposable = _is_citation_label
            # A word like "source" goes before a figure. Beside a name, a figure is only a number: there each label's
            # own digits count as its source's.
            for first_own, second_own in (
                (ref_number(first_target), ref_number(second_target)),
                (first_label.strip(), second_label.strip()),
            ):
                if disposable(first_label, (first_own,)) and not disposable(second_label, (second_own,)):
                    return second_link
            return first_link

        return m.group(0)

    text = _TRAILING_PAREN_URL_RE.sub(_trailing_paren_replacer, text)
    text = _CONSECUTIVE_MD_LINKS_RE.sub(_consecutive_links_replacer, text)
    return text

@dataclass
class ChatDocCitation:
    content: str
    metadata: dict[str, Any]
    chunkindex: int



def fix_json_string(json_str) -> str:
    """Fix control characters in JSON string values without parsing."""
    result = ""
    in_string = False
    escaped = False
    ascii_start = 32
    ascii_end = 127
    extended_ascii_end = 159
    for c in json_str:
        if escaped:
            # Previous character was a backslash, this character is escaped
            result += c
            escaped = False
            continue

        if c == "\\":
            # This is a backslash, next character will be escaped
            result += c
            escaped = True
            continue

        if c == '"':
            # This is a quote, toggle whether we're in a string
            in_string = not in_string
            result += c
            continue

        if in_string:
            # We're inside a string, escape control characters properly
            if c == "\n":
                result += "\\n"
            elif c == "\r":
                result += "\\r"
            elif c == "\t":
                result += "\\t"
            elif ord(c) < ascii_start or (ord(c) >= ascii_end and ord(c) <= extended_ascii_end):
                # Other control characters as unicode escapes
                result += f"\\u{ord(c):04x}"
            else:
                result += c
        else:
            # Not in a string, keep as is
            result += c
    return result


def _resolve_ref(target: str, ref_to_url: dict[str, str] | None) -> str:
    """Resolve a citation target — if it's a tiny ref (refN) or tiny web-ref URL (https://refN.xyz),
    return the full URL from the mapping; otherwise return as-is."""
    if not ref_to_url:
        return target
    if target in ref_to_url:
        return ref_to_url[target]
    inner_ref = extract_tiny_ref(target)
    if inner_ref and inner_ref in ref_to_url:
        return ref_to_url[inner_ref]
    return target

# A ``[text](ref…)`` or ``[text](https://refN.xyz)`` link.  Resolvable refs were already
# rewritten to ``[N](url)`` by the time this runs, so whatever still matches is dead.  One
# pattern, so a later link sees every earlier one already stripped.
_UNRESOLVED_REF_LINK_RE = re.compile(rf'\[({_LINK_TEXT})\]\(' + _REF_TOKEN + r'\)')
# Matched against stripped text, and no two whitespace runs here can reach the same spaces:
# overlapping runs make a failed match cubic in the length of the text.
# Also the harness's generic forms (P4.11 CR-2): "src", "cite", "reference" and a footnote-style "[^3]".
# "Source" in the product's other languages too: a model answering in Italian writes [fonte](ref1).
_CITATION_LABEL_RE = re.compile(
    r'(?:(?:sources?|src|refs?|references?|links?|citations?|cite'
    r'|fonte|fonti|fuentes?|quellen?|zdroje?|स्रोत|출처|来源|來源|出处|出處)(?:\s*#)?(?:\s*\d+)?'
    r'|\[?\^?\d+\]?(?:\s*[,;]\s*\d+)*)?',
    re.IGNORECASE,
)
# Digits that are a figure of the sentence, not a source's number: "527", "2024", "1,250".
_FIGURE_RE = re.compile(r'\d{3,}|\d{1,3}(?:,\d{3})+')
# Link text that only names the target: a ref token or a record id.  Meaningless to a reader,
# so it goes even when the link is dead and no badge replaces it.
_LINK_ID_TEXT_RE = re.compile(
    rf'^(?:{_REF_TOKEN}|(?://)?{_TINY_URL}/?'
    r'|[0-9A-Fa-f]{8}(?:-?[0-9A-Fa-f]{4}){3}-?[0-9A-Fa-f]{12}'
    r'|[0-9A-Fa-f]{24})$'
)
# Link text that is a URL: redundant next to a badge that links there, but a dead link's only trace.
_LINK_URL_TEXT_RE = re.compile(r'^<?(?:https?://|www\.)\S*>?$')
_LINK_TEXT_WRAPPERS = ' \t\n`\'"[]()<>'
# A badge, or the label-only link that becomes one.
_CITATION_BADGE = rf'\[{_CITATION_LABEL_RE.pattern}\]\([^)]*\)'
# How far back an already-written copy of the link text is looked for.
_LINK_TEXT_ECHO_WINDOW = 2000
# The closing bracket right after a link, which goes when the link leaves nothing in them.
_CLOSING_BRACKET_RE = re.compile(r'[ \t]*\)')


def ref_number(target: str) -> str:
    """The number a ref token carries: "7" for "ref7" and "https://ref7.xyz", else ""."""
    match = re.match(r'(?:https?://)?ref(\d+)(?![\w-])', target)
    return match.group(1) if match else ''


def is_citation_label(link_text: str, own_numbers: Collection[str] = ()) -> bool:
    """Link words that only say "source" (in any of the product's languages) or give a citation number.

    A figure is no citation number unless it is the source's own (``own_numbers``: its ref's, its badge's). One or two
    digits always count as one: "[42](ref1)" cannot be told from a citation.
    """
    words = link_text.strip()
    if _FIGURE_RE.fullmatch(words) and words not in own_numbers:
        return False
    return bool(_CITATION_LABEL_RE.fullmatch(words))


def _is_label_or_id(link_text: str, own_numbers: Collection[str] = ()) -> bool:
    return bool(is_citation_label(link_text, own_numbers) or _LINK_ID_TEXT_RE.match(link_text.strip(_LINK_TEXT_WRAPPERS)))


def _is_url_text(link_text: str) -> bool:
    return bool(_LINK_URL_TEXT_RE.match(link_text.strip(_LINK_TEXT_WRAPPERS)))


def _is_real_url_text(link_text: str) -> bool:
    """A URL that is not itself a ref token: "https://ref99.xyz" is a dead reference, not an address."""
    return _is_url_text(link_text) and not _is_label_or_id(link_text)


def _is_citation_label(link_text: str, own_numbers: Collection[str] = ()) -> bool:
    """True when link text carries no prose: a generic label ("source", "ref 2")
    or the target itself (a URL, ref or record id)."""
    return _is_label_or_id(link_text, own_numbers) or _is_url_text(link_text)


def _already_written(kept: str, preceding: str) -> bool:
    """True when ``preceding`` ends with ``kept``, as plain text or another link's
    text, optionally followed by badges."""
    echo = re.compile(rf'(?<!\w){re.escape(kept)}(?:\]\([^)]*\))?\s*(?:{_CITATION_BADGE}\s*)*$', re.IGNORECASE)
    return bool(echo.search(preceding[-(len(kept) + _LINK_TEXT_ECHO_WINDOW):]))


def kept_citation_link_text(link_text: str, preceding: str, own_numbers: Collection[str] = ()) -> str:
    """The prose a citation link keeps in the sentence once its link becomes a badge.

    Empty for a label, and for text the answer already wrote just before the
    link (``the Q3 review [Q3 review](ref1)``) or before the badges in front of
    it (``[Q3 review](ref1, ref2)`` expands to one link per ref).
    """
    if _is_citation_label(link_text, own_numbers):
        return ''
    kept = link_text.strip()
    return '' if _already_written(kept, preceding) else kept


# Words that do not say which source is meant, and the words a sentence leads into a document's name with
# ("see the [Travel policy](ref1)"), after which the name belongs to the sentence.
_FILLER_WORDS = frozenset("a an and at by for from in of on or the to with".split())
_LEADS_INTO_NAME = _FILLER_WORDS | frozenset(
    "about according also as is are was were be called named titled see read per via under than that this these "
    "those its their our your my his her which who while where when if not both either into like over between "
    "owns own owned uses use used covers says said shows states defines requires follows cites updates replaces "
    # Verbs whose object is the document itself: "Please review [Travel policy](ref1)."
    "review reviewed consult consulted check checked open opened refer download downloaded attach attached "
    "visit visited find found follow signed sign".split()
)
# What a document is, singular as `_name_words` gives it: "FDA guidance" names fda.gov whatever the page's title.
_DOCUMENT_WORDS = frozenset(
    "article book database doc document file fact faq guidance guide guideline information label manual note notice "
    "overview page policy record regulation report review rule sheet site sop source standard summary update website".split()
)
_SITE_SUFFIXES = frozenset("www com org net gov edu int eu co uk io".split())
_WORD_RE = re.compile(r'\w+')
# "NW-118", "report-q3.pdf": the answer itself rather than a label for where it came from.
_IDENTIFIER_TEXT_RE = re.compile(r'\S*\d\S*|\S(?:.*\S)?\.[A-Za-z][A-Za-z0-9]{0,4}')
_TRAILING_BADGES_RE = re.compile(rf'(?:\s*{_CITATION_BADGE})+\s*$', re.IGNORECASE)
_LIST_MARKER_RE = re.compile(r'[\s#>*+-]*\w{1,3}[.)]')
_ABBREVIATION_END_RE = re.compile(
    r'\b(?:e\.g|i\.e|etc|vs|cf|no|nos|sec|art|fig|dr|mr|mrs|ms|st|inc|ltd|corp|co|llc|plc|u\.s|u\.k|approx|est'
    r'|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\.$',
    re.IGNORECASE,
)
_SENTENCE_END = ('.', '!', '?', '。', '！', '？')
# What follows a link that closes its sentence, line or table cell, or that another link follows.
_AFTER_LABEL_RE = re.compile(r'[ \t]*(?:$|[\n.,;)|\[])')
# The same after a finished sentence, without the comma: "[Travel policy](ref1), however, …" opens the next one.
_ENDS_AFTER_SENTENCE_RE = re.compile(r'[ \t]*(?:$|[\n.;)|\[])')
_NEXT_SENTENCE_RE = re.compile(r'[ \t]+[A-Z]')
# A capitalised word that only opens a sentence, so the label before it cannot be that sentence's subject.
_SENTENCE_OPENER_RE = re.compile(
    r'[ \t]+(?:The|A|An|This|That|These|Those|It|They|There|You|Your|We|In|On|At|For|From|If|When|While|After|Before|As|To|And'
    r'|But|Also|However|Each|All|Any|No)\b'
)


def _name_words(text: str) -> list[str]:
    """The words of a name, lower-cased and singular, without fillers."""
    words = (w for w in _WORD_RE.findall(text.lower().replace('_', ' ')) if w not in _FILLER_WORDS)
    return [w[:-1] if len(w) > 3 and w.endswith('s') else w for w in words]


def _source_words(citation: dict[str, Any]) -> frozenset[str]:
    """The words a reader could name a citation's source with: its title and, for a web page, its site."""
    metadata = citation.get("metadata") or {}
    words = set(_name_words(str(metadata.get("recordName") or "")))
    if str(citation.get("citationType") or "").startswith("web"):
        host = display_domain(str(metadata.get("webUrl") or ""))
        words.update(_name_words(" ".join(part for part in host.split(".") if part not in _SITE_SUFFIXES)))
    return frozenset(words)


def _names_only_source(kept: str, source_words: Collection[str]) -> bool:
    """Whether ``kept`` is the source's name and nothing the answer says: every word is the source's own (its title or
    site) or a kind of document ("FDA guidance"). One word more ("Travel policy, reimbursement denied") may be the
    answer, so the label stays."""
    words = set(_name_words(kept))
    return bool(words) and set(source_words) >= words - _DOCUMENT_WORDS


def _is_file_name(kept: str, name: str) -> bool:
    """Whether ``kept`` names a file rather than labelling where a fact came from: an id or ``name.ext``, or one token
    written as code (``[`Dockerfile`](ref1)``), a dotfile (``.gitignore``) or the record's own name."""
    bare = kept.strip('`*_')
    if _IDENTIFIER_TEXT_RE.fullmatch(bare):
        return True
    if not bare or any(ch.isspace() for ch in bare):
        return False
    return kept.startswith('`') or bare.startswith('.') or bare == name.strip()


def _source_label_as_shown(
    kept: str, written: str, following: str, source_words: Collection[str], name: str = ''
) -> str:
    """``kept`` as the sentence can carry it when it only names the cited source.

    Models write the source's name where the prompt asks for "source". Beside its badge that name is a loose
    fragment: "… are enforceable requirements. FDA guidance [1]". After a finished sentence it goes, as the badge
    already names the source; run on from the sentence it is put in brackets, as nothing says the sentence does not
    need it. Text that is part of the sentence, or does not name the source, stays as written.
    """
    words = _name_words(kept)
    if (
        not words
        or words[0] not in source_words
        or not _names_only_source(kept, source_words)
        or _is_file_name(kept, name)
    ):
        return kept
    before_badges = _TRAILING_BADGES_RE.sub('', written)
    line = before_badges.rsplit('\n', 1)[-1].rstrip(' \t*_"”’\'')
    if not line or _LIST_MARKER_RE.fullmatch(line) or _ABBREVIATION_END_RE.search(line):
        return kept
    closes = _AFTER_LABEL_RE.match(following)
    if line.endswith(_SENTENCE_END):
        if _ENDS_AFTER_SENTENCE_RE.match(following) or _SENTENCE_OPENER_RE.match(following):
            return ''
        return f"({kept})" if _NEXT_SENTENCE_RE.match(following) else kept
    last_word = re.search(r'(?<!\w)\w+[)%]?$', line)
    if (
        closes
        and last_word
        and before_badges == written
        and written[-1:].isspace()
        and last_word.group().lower() not in _LEADS_INTO_NAME
    ):
        return f"({kept})"
    return kept


def _spaced(kept: str, written: str) -> str:
    """``kept`` set apart from the word it would otherwise run into: two link texts side by side
    (``[NW-112](ref3)[NW-114](ref4)``) stay two words (P4.11 CR-1)."""
    joined = bool(kept) and bool(written) and not written[-1].isspace() and written[-1] not in "([{"
    return f" {kept}" if joined else kept


def sub_in_order(pattern: re.Pattern[str], text: str, replace: Callable[[re.Match[str], str], str]) -> str:
    """``pattern.sub`` whose ``replace(match, written)`` also gets the output
    written so far, so it sees earlier replacements rather than the raw text."""
    out = ''
    pos = 0
    for match in pattern.finditer(text):
        out += text[pos:match.start()]
        out += replace(match, out)
        pos = match.end()
    return out + text[pos:]


def _badge_url(url: str) -> str:
    """``url`` with ``(`` and ``)`` percent-encoded, so ``[N](url)`` cannot end early in a
    reader that stops a link at the first ``)``. Browsers treat both forms as the same address."""
    return url.replace("(", "%28").replace(")", "%29")


def _renumber_citation_links(
    text: str,
    md_matches: list,
    url_to_citation_num: dict[str, int],
    ref_to_url: dict[str, str] | None = None,
    uncited: Collection[str] = (),
    citations: Collection[dict[str, Any]] = (),
) -> str:
    """
    Replace citation markdown links with sequential ``[N](url)`` badges.
    Resolves tiny refs to full URLs in the output so the frontend receives full URLs.

    A generic label ("source", "3") is replaced by the badge.  Descriptive text
    ("the Velora renewal", a ticket id such as ``NW-118``) is part of the sentence,
    so it stays as plain text in front of the badge: ``the Velora renewal [1](url)``.
    A name of the source itself (looked up in ``citations``) that is no part of the
    sentence does not stay loose in it (``_source_label_as_shown``).

    A link to a record or a block of one that no citation could be made for (``uncited``) is not one the
    answer can show: its URL goes and its descriptive text stays, as for a dead ref.
    Left as a link, a reader draws it as a badge with some other citation's number.
    """
    source_words = {c.get("chunkIndex"): _source_words(c) for c in citations}
    source_names = {c.get("chunkIndex"): str((c.get("metadata") or {}).get("recordName") or "") for c in citations}
    out = ''
    pos = 0
    for match in md_matches:
        raw_target = match.group(2).strip()
        full_url = _resolve_ref(raw_target, ref_to_url)
        new_num = url_to_citation_num.get(full_url)
        dropped = new_num is None and full_url in uncited
        own_numbers = (ref_number(raw_target), str(new_num))
        # Looked up raw above; written into the badge with parentheses encoded.
        full_url = _badge_url(full_url)
        out += text[pos:match.start()]
        pos = match.end()
        if dropped:
            kept = kept_citation_link_text(match.group(1), out, own_numbers)
            if kept:
                out += _spaced(kept, out)
            else:
                # Nothing is left of it: the space before it goes too, and brackets it stood alone in.
                out = out.rstrip(' \t')
                closing = _CLOSING_BRACKET_RE.match(text, pos)
                if closing and out.endswith('('):
                    out = out[:-1].rstrip(' \t')
                    pos = closing.end()
        elif new_num is None:
            out += match.group(0)
        else:
            # Dead links before this one are stripped only after the walk; strip them in
            # the window the echo check reads, so their kept text counts as written.
            written = _strip_unresolved_ref_citations(out[-(len(match.group(1)) + _LINK_TEXT_ECHO_WINDOW):])
            kept = kept_citation_link_text(match.group(1), written, own_numbers)
            if kept:
                kept = _source_label_as_shown(
                    kept, written, text[pos:], source_words.get(new_num, ()), source_names.get(new_num, '')
                )
            out += f"{_spaced(kept, out)} [{new_num}]({full_url})" if kept else f"[{new_num}]({full_url})"
    out += text[pos:]
    return _strip_unresolved_ref_citations(out)


def dead_link_text(link_text: str, written: str, own_numbers: Collection[str] = ()) -> str:
    """What a citation link that resolves to nothing leaves after ``written``: its words, or nothing for a label, an
    id or words the answer already wrote just before it."""
    if _is_label_or_id(link_text, own_numbers):
        return ''
    kept = link_text.strip()
    return '' if _already_written(kept, written) else _spaced(kept, written)


def _strip_unresolved_ref_citations(text: str) -> str:
    """Remove the ``(ref…)`` link of ``[text](ref…)`` citations that survived renumbering, keeping meaningful text.

    These are dead references — typically carried over from a prior
    conversation turn whose ``CitationRefMapper`` no longer exists, or
    invented by the model from a record id (``[source](ref444d5fad-…)``),
    which no mapper ever mints.  Leaving them renders as broken
    ``[source](ref209)`` links in the UI.  The link goes; descriptive text
    ("India – Wikipedia") stays in the sentence, a label goes with it.
    """
    def text_of(m: re.Match[str], written: str) -> str:
        return dead_link_text(m.group(1), written, (ref_number(m.group(0)[len(m.group(1)) + 3:]),))

    return sub_in_order(_UNRESOLVED_REF_LINK_RE, text, text_of)


def _extract_block_index_from_url(url: str) -> int | None:
    """Extract blockIndex value from a block web URL like /record/abc/preview#blockIndex=5"""
    m = re.search(r'blockIndex=(\d+)', url)
    if m:
        return int(m.group(1))
    return None

@lru_cache(maxsize=4096)      # every preview of an answer asks again for every link of the turn
def _extract_record_id_from_url(url: str) -> str | None:
    """Extract recordId from block preview or record landing URLs."""
    m = re.search(r'/record/([^/]+)/preview', url)
    if m:
        return m.group(1)
    m = re.search(r'/record/([^/?#]+)', url)
    if m:
        return m.group(1)
    return None


def cited_record_ids(text: str, ref_to_url: dict[str, str] | None) -> set[str]:
    """The records ``text`` links, by a Citation ID of this request or by the address of their page."""
    urls = (_resolve_ref(m.group(2).strip(), ref_to_url) for m in re.finditer(_MD_LINK_PATTERN, text))
    return {rid for url in urls if (rid := _extract_record_id_from_url(url))}


def _find_record_by_id(
    record_id: str,
    records: list[dict[str, Any]],
    virtual_record_id_to_result: dict[str, dict[str, Any]] | None,
    *,
    listed: bool = False,
) -> dict[str, Any] | None:
    # A listing's citation quotes what the listing showed, even when a search
    # or a read in the same turn holds the record too.
    if listed:
        for r in records:
            if r.get("id") == record_id and LISTED_FACTS_KEY in r:
                return r
    if virtual_record_id_to_result:
        for rec in virtual_record_id_to_result.values():
            if rec and rec.get("id") == record_id:
                return rec
    for r in records:
        if r.get("id") == record_id:
            return r
    return None


# `blockType` of a record-page citation, which cites no block: its text is
# what a listing (navigate, lookup_record) stated about the record, the
# record's summary (`BlockType.RECORD_SUMMARY`), the text the keyword (grep)
# search matched in the record, or only the record's name. Only matched text
# is quoted from the record itself.
RECORD_PAGE_LISTED_FACTS = "listed_facts"
RECORD_PAGE_MATCHED_TEXT = "matched_text"
RECORD_PAGE_NAME_ONLY = "record_name"

# On a record a listing made citable: what the listing said about it.
LISTED_FACTS_KEY = "_listed_facts"
# Marks a listing's record-page citation URL, so it never shares a Citation ID
# with that record's summary citation, which quotes the record itself.
_LISTING_URL_SUFFIX = "?cited=listing"


def listing_citation_url(record_page_url: str) -> str:
    return f"{record_page_url}{_LISTING_URL_SUFFIX}" if record_page_url else ""


def is_listing_citation_url(url: str) -> bool:
    return url.endswith(_LISTING_URL_SUFFIX)


def _record_page_text(record: dict[str, Any]) -> tuple[str, str]:
    """The text a record-page citation shows, and the ``blockType`` naming it."""
    name = record.get("record_name") or "Record"
    # A grep hit has no summary until its blob is read; the text it matched
    # says more than its name, which the citation already shows as its title.
    summary = (record.get("semantic_metadata") or {}).get("summary")
    matched = record.get("_match_snippet")
    # A listed record is cited for what the listing said, and a listing that
    # showed only the name (list_files) is cited by the name.
    if LISTED_FACTS_KEY in record:
        snippet, kind = record[LISTED_FACTS_KEY] or name, RECORD_PAGE_LISTED_FACTS
    elif summary:
        snippet, kind = summary, BlockType.RECORD_SUMMARY.value
    elif matched:
        snippet, kind = matched, RECORD_PAGE_MATCHED_TEXT
    else:
        snippet, kind = name, RECORD_PAGE_NAME_ONLY
    if not isinstance(snippet, str):
        snippet = _safe_stringify_content(value=snippet)
    snippet = snippet.strip()
    if not snippet:
        return name, RECORD_PAGE_NAME_ONLY
    return snippet, kind


def _source_address(record: dict[str, Any]) -> str | None:
    """Where ``record`` (in the blob's shape) opens at its source, as stored. None when the record or its source hides
    the link, when it is no web address, or when a shared mailbox's link still waits for the reader's email."""
    address = answered_link(
        record.get("weburl"), record.get("hide_weburl"), record.get("connector_name"), None,
        connector_id=record.get("connector_id"),
    )
    if not address or not address.startswith(("https://", "http://")) or USER_EMAIL_PLACEHOLDER in address:
        return None
    return address


def _append_record_page_citation(
    record: dict[str, Any],
    url: str,
    new_citations: list[dict[str, Any]],
    url_to_citation_num: dict[str, int],
    citation_num: int,
) -> int:
    """Build citation metadata for /record/{id} (header / landing page), not a specific block.

    Like a block's citation it opens the record at its source; the record's page is for one that gives no address there.
    """
    record = as_blob_record(record)
    display_content, text_kind = _record_page_text(record)
    meta = get_enhanced_metadata(
        record,
        None,
        {"webUrl": _source_address(record) or url.removesuffix(_LISTING_URL_SUFFIX), "blockText": display_content, },
    )
    # Set after the metadata is built, so the citation's link is made exactly
    # as before: a caller can tell the record's own words from a summary.
    meta["blockType"] = text_kind
    new_citations.append({
        "content": display_content,
        "chunkIndex": citation_num,
        "metadata": meta,
        "citationType": "vectordb|document",
    })
    url_to_citation_num[url] = citation_num
    return citation_num + 1


def _cite_linked_sources(
    urls: list[str],
    records: list[dict[str, Any]],
    virtual_record_id_to_result: dict[str, dict[str, Any]] | None,
    new_citations: list[dict[str, Any]],
    citation_num: int,
) -> None:
    """Cite each held record the answer links at its source and cites nowhere: after the numbered citations and with no
    number in the text, whose link stays as written. The address a citation carries is the stored one: a link that
    differs from it in anything cites nothing."""
    cited = {_page_of(c["metadata"].get("webUrl") or "") for c in new_citations}
    linked = [u for u in dict.fromkeys(urls) if _page_of(u) not in cited and _extract_record_id_from_url(u) is None]
    if not linked:
        return
    held: dict[str, dict[str, Any]] = {}
    for record in (*(virtual_record_id_to_result or {}).values(), *records):
        if record and (address := _source_address(as_blob_record(record))):
            held.setdefault(address, record)
    for url in linked:
        if url in held:
            citation_num = _append_record_page_citation(held[url], url, new_citations, {}, citation_num)


def _page_of(url: str) -> str:
    """Strip the fragment directive so a bare page URL can be compared
    against fragment-keyed web records (see `generate_text_fragment_url`)."""
    return split_fragment_directive(url)[0]


def _build_web_record_page_index(
    web_records: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Maps page URL (fragment stripped) -> the first web record for that
    page. Built once per normalization call so the page-level fallback
    below doesn't rescan `web_records` for every citation target —
    `TerminalAnswerStreamer` re-runs the containing normalizer on every
    streamed token, so an O(web_records) rescan per URL would make citation
    resolution O(tokens x unique_urls x web_records)."""
    index: dict[str, dict[str, Any]] = {}
    for rec in web_records:
        page = _page_of(rec.get("url", ""))
        if page and page not in index:
            index[page] = rec
    return index


def _find_web_record_by_url(
    url: str,
    web_records: list[dict[str, Any]],
    page_index: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Find a web record for `url`. Exact match first (per-block
    precision), then a page-level fallback: models sometimes paraphrase a
    per-block `#:~:text=` citation down to the bare page URL, which would
    otherwise never match and silently drop the citation."""
    if not url:
        return None
    for rec in web_records:
        if rec.get("url") == url:
            return rec
    page = _page_of(url)
    if page_index is not None:
        return page_index.get(page)
    for rec in web_records:
        if _page_of(rec.get("url", "")) == page:
            return rec
    return None


def _try_append_web_citation(
    url: str,
    web_records: list[dict[str, Any]],
    page_index: dict[str, dict[str, Any]],
    new_citations: list[dict[str, Any]],
    url_to_citation_num: dict[str, int],
    citation_num: int,
) -> tuple[bool, int]:
    """Shared web-record branch for `_normalize_markdown_link_citations`
    and its `_for_agent` twin: web citations are keyed by URL, not by the
    `final_results`/`records` block indexes the rest of this module
    resolves against, so they need their own lookup before falling through
    to record/vectordb resolution.

    Returns `(handled, next_citation_num)`. `handled=True` means the
    caller should move on to the next URL regardless of whether a citation
    was appended — a web record with no content is dropped, not passed
    through to record-based matching (a URL that happens to also look like
    a record URL should not be double-resolved).
    """
    if not web_records:
        return False, citation_num
    web_rec = _find_web_record_by_url(url, web_records, page_index)
    if not web_rec:
        return False, citation_num
    web_content = web_rec.get("content", "")
    if not web_content:
        return True, citation_num
    page = _page_of(url)
    # A file of a repository the run fetched (ADR-RUN-01 D3): public as a page is, named as the repository and path.
    repository = web_rec.get("sourceKind") == "repository"
    new_citations.append({
        "content": _safe_stringify_content(value=web_content),
        "chunkIndex": citation_num,
        "metadata": {
            "recordId": page,
            "mimeType": "text/plain" if repository else "text/html",
            # The page's title, else its site: the URL itself is what the UI showed before.
            "recordName": web_rec.get("title") or display_domain(page) or page,
            "webUrl": url,
            "origin": "REPOSITORY" if repository else "WEB_SEARCH",
            "orgId": web_rec.get("org_id", ""),
            "connector": "REPOSITORY" if repository else "WEB",
            "recordType": "WEBPAGE",
            **({"sourceKind": "web"} if repository else {}),
            # Cited by its link alone, from no text the run read: the verify gate must not take it as a passage.
            **({"linkOnly": True} if web_rec.get("linkOnly") else {}),
        },
        "citationType": "web|repository" if repository else "web|url",
    })
    url_to_citation_num[url] = citation_num
    return True, citation_num + 1


# A block preview link, as `build_block_web_url` writes it: the fragment says it is the app's own.
_BLOCK_PREVIEW_RE = re.compile(r"/record/[^/?#]+/preview#blockIndex=\d")


@lru_cache(maxsize=4096)
def _is_block_preview(url: str) -> bool:
    return _BLOCK_PREVIEW_RE.search(url) is not None


def _app_origins(urls: Iterable[str], virtual_record_id_to_result: Mapping[str, Any] | None) -> set[tuple[str, str, int | None]]:
    """The origins this turn's record links were built with: of the block preview links among ``urls``, which must be the
    platform's own, never the answer's, and of the ``frontend_url`` of the records in hand. Empty when none is known."""
    return {_origin(url) for url in urls if url.startswith(("https://", "http://")) and _is_block_preview(url)} | {
        _origin(rec["frontend_url"]) for rec in (virtual_record_id_to_result or {}).values()
        if isinstance(rec, dict) and isinstance(rec.get("frontend_url"), str) and rec["frontend_url"]
    }


def _without_other_sites(urls: Collection[str], app_origins: Collection[tuple[str, str, int | None]]) -> set[str]:
    """``urls`` less the pages of another site whose path only looks like a record's. All of them with no origin known."""
    return {url for url in urls if not app_origins or not urlsplit(url).hostname or _origin(url) in app_origins}


def _minted_web_pages(
    ref_to_url: Mapping[str, str] | None, virtual_record_id_to_result: Mapping[str, Any] | None = None,
) -> set[str]:
    """The web pages a tool gave the model a ref for: an http(s) URL that is not a record's page."""
    urls = [url for url in (ref_to_url or {}).values() if url.startswith(("https://", "http://"))]
    # `/record/42` on another site is a web page. With no origin known, every `/record/` link stays a record's.
    app_origins = _app_origins(urls, virtual_record_id_to_result)
    return {
        url for url in urls
        if _extract_record_id_from_url(url) is None
        or (app_origins and _origin(url) not in app_origins and not _is_block_preview(url))
    }


@lru_cache(maxsize=4096)
def _origin(url: str) -> tuple[str, str, int | None]:
    """Scheme, host and effective port: `https://a.example` and `https://a.example:443` are one origin."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    try:
        port = parts.port
    except ValueError:
        port = None
    return scheme, parts.hostname or "", port or {"http": 80, "https": 443}.get(scheme)


def _names_a_held_record(
    url: str, records: list[dict[str, Any]], virtual_record_id_to_result: dict[str, dict[str, Any]] | None,
) -> bool:
    """A `/record/{id}` link to a record this turn holds: cited as that record, never as a page of its link."""
    record_id = _extract_record_id_from_url(url)
    return record_id is not None and _find_record_by_id(record_id, records or [], virtual_record_id_to_result) is not None


def _cite_minted_web_page(
    url: str,
    minted_web_pages: set[str],
    new_citations: list[dict[str, Any]],
    url_to_citation_num: dict[str, int],
    citation_num: int,
) -> int:
    """A web page cited by its ref that no web record covers gets a citation of its link alone: its record can
    be missing (an earlier request's result, a sub-agent's, a fetched block with no text) or cut down, and without it
    the citation was dropped, leaving its text as a placeholder with no link."""
    if url in url_to_citation_num or url not in minted_web_pages:
        return citation_num
    page = _page_of(url)
    return _try_append_web_citation(
        url, [{"url": url, "content": page, "linkOnly": True}], {}, new_citations, url_to_citation_num, citation_num,
    )[1]


def _safe_stringify_content(value: Any) -> str:
    """Convert citation content to string without raising."""
    try:
        return str(value)
    except Exception as exc:
        logger.warning("Failed to cast citation content to string: %s", error_text(exc))
        return ""


def _shown_content(content: str, doc: dict[str, Any]) -> str:
    """A search result's content as a citation shows it: an image's pixels as the words read off it, if any."""
    if not is_base64_image(content):
        return content
    metadata = doc.get("metadata") or {}
    for text in (doc.get("image_description"), metadata.get("blockText")):
        if isinstance(text, str) and text.strip() and text != IMAGE_PLACEHOLDER_TEXT:
            return text
    return "Image"


def _resolve_fragment_content(
    blocks: list[dict[str, Any]], container_index: int
) -> tuple[str, str]:
    """Assemble citation content from child fragment blocks of a container.

    When a block (table row, list item, etc.) contains inline images, the parser
    splits it into an empty container plus TEXT/IMAGE children linked via
    parent_block_index.

    Returns:
        (display_content, fragment_text) — display may include "Image" placeholders;
        fragment_text is text-only for #:~:text= URL highlighting on the source page.
    """
    display_parts: list[str] = []
    text_parts: list[str] = []
    for child in _fragment_children(blocks, container_index):
        if child.get("type") == BlockType.IMAGE.value:
            display_parts.append(image_block_text(child) or "Image")
        elif _contributes_fragment_text(child):
            text = child["data"].strip()
            display_parts.append(text)
            text_parts.append(text)
    if not display_parts:
        return "", ""
    if not text_parts:
        read = [p for p in display_parts if p != "Image"]
        return " ".join(read) or "Image", ""
    return " ".join(display_parts), " ".join(text_parts)


def _fragment_children_format(
    blocks: list[dict[str, Any]], container_index: int
) -> SourceFormat | None:
    """Format of the first child whose text `_resolve_fragment_content` joined."""
    for child in _fragment_children(blocks, container_index):
        if _contributes_fragment_text(child):
            return SourceFormat.from_data_format(child.get("format"))
    return None


def _fragment_children(blocks: list[dict[str, Any]], container_index: int) -> list[dict[str, Any]]:
    children = [b for b in blocks if b.get("parent_block_index") == container_index]
    children.sort(key=lambda b: b.get("index", 0))
    return children


def _contributes_fragment_text(child: dict[str, Any]) -> bool:
    data = child.get("data")
    return child.get("type") != BlockType.IMAGE.value and isinstance(data, str) and bool(data.strip())


def _enrich_metadata_from_fragment(
    metadata: dict[str, Any],
    record: dict[str, Any],
    display_content: str,
    fragment_text: str,
    source_format: SourceFormat | None = None,
) -> None:
    """Fill blockText/webUrl when primary block data was empty (image-split container).

    No-op when blockText is already set, so the normal (non-fragment) path is unchanged.
    """
    if metadata.get("blockText"):
        return
    metadata["blockText"] = display_content
    # Joined from the children, with a placeholder per image: shown, but not the source's words to quote.
    metadata[ASSEMBLED_TEXT] = True
    if not fragment_text or metadata.get("hideWeburl"):
        return
    origin = metadata.get("origin") or record.get("origin") or ""
    record_type = metadata.get("recordType") or record.get("record_type") or ""
    if origin == "UPLOAD" or record_type == "MAIL":
        return
    base_url = answered_link(
        record.get("weburl"), False, metadata.get("connector") or record.get("connector_name"), None,
        connector_id=metadata.get("connectorId") or record.get("connector_id"),
    )
    if not base_url:
        return
    metadata["webUrl"] = generate_text_fragment_url(base_url, fragment_text, source_format)


def detect_hallucinated_citation_urls(
    answer_text: str,
    records: list[dict[str, Any]] | None = None,
    flattened_final_results: list[dict[str, Any]] | None = None,
    virtual_record_id_to_result: dict[str, dict[str, Any]] | None = None,
    ref_to_url: dict[str, str] | None = None,
) -> list[str]:
    """
    Detect citation targets in answer_text that don't match any known block.

    Handles both tiny refs (ref1, ref2) and legacy full URLs.

    Returns:
            - hallucinated: targets found in answer that could not be resolved
    """
    if records is None:
        records = []
    if flattened_final_results is None:
        flattened_final_results = []

    md_matches = list(re.finditer(_MD_LINK_PATTERN, answer_text))
    if not md_matches:
        return []

    unique_targets = []
    seen = set()
    for match in md_matches:
        target = match.group(2).strip()
        if target not in seen:
            unique_targets.append(target)
            seen.add(target)

    hallucinated = []
    for target in unique_targets:
        # Tiny ref: valid iff it exists in the ref_to_url mapping
        if re.match(r'^ref\d+$', target):
            if ref_to_url and target in ref_to_url:
                continue
            hallucinated.append(target)
        else:
            continue

    return hallucinated


def cited_ref_ids(text: str) -> int:
    """How many citation ids ``text`` cites as a finished answer's normalization reads it: the ``[x](refN)`` and
    ``[x](https://refN.xyz)`` links left after `normalize_malformed_citations` (grouped, wrapped and bare forms
    included). A caller that removes citations before normalizing counts them with this, so its count is the
    normalizer's own."""
    return sum(1 for _ in _UNRESOLVED_REF_LINK_RE.finditer(normalize_malformed_citations(text)))


def _log_unresolved_refs(answer_text: str, ref_to_url: dict[str, str] | None, dropped_before: int = 0) -> None:
    """One warning when a finished answer cites refs (``[x](refN)``, ``[x](https://refN.xyz)``, after
    `normalize_malformed_citations`) that the turn's ref map does not hold, or the caller already dropped some
    (``dropped_before``: a Private turn's or an engine's citations of sources the turn did not show or read): those
    citations are missing from the saved answer. Counts only, no text."""
    targets = [m.group(0)[m.group(0).index("](") + 2:-1] for m in _UNRESOLVED_REF_LINK_RE.finditer(answer_text)]
    unresolved = len([t for t in targets if _resolve_ref(t, ref_to_url) == t]) + dropped_before
    if unresolved:
        log_event(logger, "citations.unresolved_refs", level=logging.WARNING, cited=len(targets) + dropped_before,
                  unresolved=unresolved, dropped_before=dropped_before, has_ref_map=ref_to_url is not None)


def normalize_citations_and_chunks(
    answer_text: str,
    final_results: list[dict[str, Any]],
    records: list[dict[str, Any]] = None,
    ref_to_url: dict[str, str] | None = None,
    virtual_record_id_to_result: dict[str, dict[str, Any]] | None = None,
    web_records: list[dict[str, Any]] | None = None,
    quote_memo: QuoteMemo | None = None,
    *,
    report_unresolved: bool = False,
    dropped_before: int = 0,
) -> tuple[str, list[dict[str, Any]]]:
    """
    Normalize citation numbers in answer text to be sequential (1,2,3...)
    and create corresponding citation chunks with correct mapping.

    Supports tiny refs (ref1, ref2), legacy full URL citations, and web citations (#wcite=).
    A caller that resolves one answer again as it streams passes the same `quote_memo` each time.
    """

    if records is None:
        records = []
    if virtual_record_id_to_result is None:
        virtual_record_id_to_result = {}

    answer_text = normalize_malformed_citations(answer_text)
    if report_unresolved:
        # Only where an answer is finished: live refreshes normalize the same growing text many times.
        _log_unresolved_refs(answer_text, ref_to_url, dropped_before)
    answer_text = _clean_duplicate_citation_links(answer_text, ref_to_url)
    md_matches = list(re.finditer(_MD_LINK_PATTERN, answer_text))

    if md_matches:
        answer_text, citations = _normalize_markdown_link_citations(
            answer_text, md_matches, final_results, records,
            ref_to_url=ref_to_url,
            virtual_record_id_to_result=virtual_record_id_to_result,
            web_records=web_records,
        )
        return answer_text, finish_answer_citations(citations, quote_memo)

    return _strip_unresolved_ref_citations(answer_text), []


def _normalize_markdown_link_citations(
    answer_text: str,
    md_matches: list,
    final_results: list[dict[str, Any]],
    records: list[dict[str, Any]],
    ref_to_url: dict[str, str] | None = None,
    virtual_record_id_to_result: dict[str, dict[str, Any]] | None = None,
    web_records: list[dict[str, Any]] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """
    Normalize markdown link citations [text](target) where target is a tiny ref or full URL.
    Maps each citation to the corresponding block in final_results, records, or web_records
    and renumbers sequentially.
    """
    if web_records is None:
        web_records = []

    url_to_doc_index = {}
    flattened_final_results = []

    for doc in final_results:
        block_type = doc.get("block_type")
        # "code" labels both BlockType.CODE (leaf) and GroupType.CODE (group).
        # Only groups have content shaped as a (summary, children) tuple;
        # leaf blocks carry a plain string that must not be unpacked as a tuple.
        child_results = group_child_results(doc)
        if (
            block_type == GroupType.TABLE.value or block_type in valid_group_labels
        ) and child_results is not None:
            if child_results:
                for child in child_results:
                    child_url = child.get("block_web_url")
                    if child_url:
                        flattened_final_results.append(child)
                        url_to_doc_index[child_url] = len(flattened_final_results) - 1
        else:
            doc_url = doc.get("block_web_url")
            if doc_url:
                flattened_final_results.append(doc)
                url_to_doc_index[doc_url] = len(flattened_final_results) - 1

    # Collect unique citation targets, resolving refs to full URLs
    unique_urls = []
    seen_urls = set()
    for match in md_matches:
        raw_target = match.group(2).strip()
        full_url = _resolve_ref(raw_target, ref_to_url)
        if full_url not in seen_urls:
            unique_urls.append(full_url)
            seen_urls.add(full_url)

    url_to_citation_num = {}
    new_citations = []
    new_citation_num = 1
    web_page_index = _build_web_record_page_index(web_records)
    minted_web_pages = _minted_web_pages(ref_to_url, virtual_record_id_to_result)

    def _append_citation_from_record(
        record: dict[str, Any],
        record_id: str,
        block_index: int,
        empty_data_log_prefix: str,
        url: str,
    ) -> bool:
        nonlocal new_citation_num

        block_container = record.get("block_containers", {}) or {}
        blocks = block_container.get("blocks", []) or []
        if not (0 <= block_index < len(blocks)):
            return False

        block = blocks[block_index]
        enhanced_metadata = get_enhanced_metadata(record, block, {})
        block_type = block.get("type")
        data = block.get("data")
        
        if data is None:
            logger.warning(
                "[KB-CITE] normalize(chat): %s | record_id=%s block_index=%s block_type=%s",
                empty_data_log_prefix, record_id, block_index, block_type,
            )
            return False

        if block_type == BlockType.TABLE_ROW.value:
            data = data.get("row_natural_language_text", "")
        elif block_type == BlockType.IMAGE.value:
            data = image_block_text(block) or data.get("uri", "")

        if not data:
            display, fragment_text = _resolve_fragment_content(blocks, block_index)
            if not display:
                logger.warning(
                    "[KB-CITE] normalize(chat): %s | record_id=%s block_index=%s block_type=%s",
                    empty_data_log_prefix, record_id, block_index, block_type,
                )
                return False
            _enrich_metadata_from_fragment(
                enhanced_metadata, record, display, fragment_text, _fragment_children_format(blocks, block_index)
            )
            data = display
        citation_content = "Image" if is_base64_image(data) else _safe_stringify_content(value=data)
        if not citation_content:
            return False

        new_citations.append({
            "content": citation_content,
            "chunkIndex": new_citation_num,
            "metadata": enhanced_metadata,
            "citationType": "vectordb|document",
        })
        url_to_citation_num[url] = new_citation_num
        new_citation_num += 1
        return True

    # Links to a record, or to a block of one, that no citation could be made for: their URLs go from the text.
    uncited: set[str] = set()
    for url in unique_urls:
        handled, new_citation_num = _try_append_web_citation(
            url, web_records, web_page_index, new_citations, url_to_citation_num, new_citation_num,
        )
        if url not in url_to_doc_index and not _names_a_held_record(
            url, records, virtual_record_id_to_result,
        ):
            new_citation_num = _cite_minted_web_page(
                url, minted_web_pages, new_citations, url_to_citation_num, new_citation_num,
            )
        if handled or url in url_to_citation_num:
            continue

        if url in url_to_doc_index:
            idx = url_to_doc_index[url]
            doc = flattened_final_results[idx]
            content = doc.get("content", "")
            if isinstance(content, tuple):
                content = content[0]
            elif not isinstance(content, str):
                content = _safe_stringify_content(value=content)

            if not content:
                uncited.add(url)
                continue

            new_citations.append({
                "content": _shown_content(content, doc),
                "chunkIndex": new_citation_num,
                "metadata": doc.get("metadata", {}),
                "citationType": "vectordb|document",
            })
            url_to_citation_num[url] = new_citation_num
            new_citation_num += 1
        else:
            # Try matching by record_id + block_index extracted from URL,
            # or record landing URL /record/{id} (record-level / header citation).
            record_id = _extract_record_id_from_url(url)
            block_index = _extract_block_index_from_url(url)
            if record_id is not None and block_index is None:
                rec = _find_record_by_id(
                    record_id, records, virtual_record_id_to_result, listed=is_listing_citation_url(url),
                )
                if rec and url not in url_to_citation_num:
                    new_citation_num = _append_record_page_citation(
                        rec, url, new_citations, url_to_citation_num, new_citation_num
                    )
                elif not rec:
                    uncited.add(url)
                    logger.warning(
                        "[KB-CITE] normalize(chat): DROPPED record-page citation | url=%s record_id=%s records_len=%d vrid_map_len=%d",
                        url, record_id,
                        len(records) if records else 0,
                        len(virtual_record_id_to_result) if virtual_record_id_to_result else 0,
                    )
            elif record_id is not None and block_index is not None:
                _matched = False
                for r in records:
                    if r.get("id") == record_id:
                        _matched = _append_citation_from_record(
                            record=r,
                            record_id=record_id,
                            block_index=block_index,
                            empty_data_log_prefix="records fallback empty data",
                            url=url,
                        )
                        break

                if not _matched and virtual_record_id_to_result:
                    for rec in virtual_record_id_to_result.values():
                        if rec and rec.get("id") == record_id:
                            _matched = _append_citation_from_record(
                                record=rec,
                                record_id=record_id,
                                block_index=block_index,
                                empty_data_log_prefix="vrid_map fallback empty data",
                                url=url,
                            )
                            break

                if not _matched:
                    uncited.add(url)
                    logger.warning(
                        "[KB-CITE] normalize(chat): DROPPED citation | url=%s record_id=%s block_index=%s records_len=%d vrid_map_len=%d",
                        url, record_id, block_index,
                        len(records) if records else 0,
                        len(virtual_record_id_to_result) if virtual_record_id_to_result else 0,
                    )


    uncited = _without_other_sites(
        uncited, _app_origins([*url_to_doc_index, *(ref_to_url or {}).values()], virtual_record_id_to_result),
    )
    answer_text = _renumber_citation_links(
        answer_text, md_matches, url_to_citation_num, ref_to_url=ref_to_url, uncited=uncited,
        citations=new_citations,
    )

    _cite_linked_sources(unique_urls, records, virtual_record_id_to_result, new_citations, new_citation_num)
    return answer_text, new_citations


def normalize_citations_and_chunks_for_agent(
    answer_text: str,
    final_results: list[dict[str, Any]],
    virtual_record_id_to_result: dict[str, dict[str, Any]] | None = None,
    records: list[dict[str, Any]] | None = None,
    ref_to_url: dict[str, str] | None = None,
    web_records: list[dict[str, Any]] | None = None,
    quote_memo: QuoteMemo | None = None,
    *,
    report_unresolved: bool = False,
    dropped_before: int = 0,
) -> tuple[str, list[dict[str, Any]]]:
    """
    Normalize citation numbers in answer text to be sequential (1,2,3...)
    and create corresponding citation chunks with correct mapping.

    Supports both tiny refs (ref1, ref2) and legacy full URL citations.
    """
    if records is None:
        records = []
    if virtual_record_id_to_result is None:
        virtual_record_id_to_result = {}

    answer_text = normalize_malformed_citations(answer_text)
    if report_unresolved:
        # Only where an answer is finished: live refreshes normalize the same growing text many times.
        _log_unresolved_refs(answer_text, ref_to_url, dropped_before)
    answer_text = _clean_duplicate_citation_links(answer_text, ref_to_url)
    md_matches = list(re.finditer(_MD_LINK_PATTERN, answer_text))

    if md_matches:
        answer_text, citations = _normalize_markdown_link_citations_for_agent(
            answer_text, md_matches, final_results, virtual_record_id_to_result, records,
            ref_to_url=ref_to_url, web_records=web_records,
        )
        return answer_text, finish_answer_citations(citations, quote_memo)

    return _strip_unresolved_ref_citations(answer_text), []

def _normalize_markdown_link_citations_for_agent(
    answer_text: str,
    md_matches: list,
    final_results: list[dict[str, Any]],
    virtual_record_id_to_result: dict[str, dict[str, Any]],
    records: list[dict[str, Any]],
    ref_to_url: dict[str, str] | None = None,
    web_records: list[dict[str, Any]] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """
    Normalize markdown link citations for agent workflow.
    Maps each citation to the corresponding block and renumbers sequentially.
    Enhances metadata from virtual_record_id_to_result.
    """
    if web_records is None:
        web_records = []

    url_to_doc_index = {}
    flattened_final_results = []

    for doc in final_results:
        virtual_record_id = doc.get("virtual_record_id")
        block_type = doc.get("block_type")
        # "code" labels both BlockType.CODE (leaf) and GroupType.CODE (group).
        # Only groups have content shaped as a (summary, children) tuple;
        # leaf blocks carry a plain string that must not be unpacked as a tuple.
        child_results = group_child_results(doc)
        if (
            block_type == GroupType.TABLE.value or block_type in valid_group_labels
        ) and child_results is not None:
            if child_results:
                for child in child_results:
                    child_url = child.get("block_web_url")
                    if child_url:
                        flattened_final_results.append(child)
                        url_to_doc_index[child_url] = len(flattened_final_results) - 1
        else:
            doc_url = doc.get("block_web_url")
            if doc_url:
                flattened_final_results.append(doc)
                url_to_doc_index[doc_url] = len(flattened_final_results) - 1

    # Collect unique citation targets, resolving refs to full URLs
    unique_urls = []
    seen_urls = set()
    for match in md_matches:
        raw_target = match.group(2).strip()
        full_url = _resolve_ref(raw_target, ref_to_url)
        if full_url not in seen_urls:
            unique_urls.append(full_url)
            seen_urls.add(full_url)

    url_to_citation_num = {}
    new_citations = []
    new_citation_num = 1
    web_page_index = _build_web_record_page_index(web_records)
    minted_web_pages = _minted_web_pages(ref_to_url, virtual_record_id_to_result)
    # Links to a record, or to a block of one, that no citation could be made for: their URLs go from the text.
    uncited: set[str] = set()

    for url in unique_urls:
        handled, new_citation_num = _try_append_web_citation(
            url, web_records, web_page_index, new_citations, url_to_citation_num, new_citation_num,
        )
        if url not in url_to_doc_index and not _names_a_held_record(
            url, records, virtual_record_id_to_result,
        ):
            new_citation_num = _cite_minted_web_page(
                url, minted_web_pages, new_citations, url_to_citation_num, new_citation_num,
            )
        if handled or url in url_to_citation_num:
            continue

        if url in url_to_doc_index:
            idx = url_to_doc_index[url]
            doc = flattened_final_results[idx]
            content = doc.get("content", "")
            metadata = doc.get("metadata", {}) or {}

            if virtual_record_id_to_result:
                virtual_record_id = doc.get("virtual_record_id") or metadata.get("virtualRecordId")
                if virtual_record_id and virtual_record_id in virtual_record_id_to_result:
                    record = virtual_record_id_to_result[virtual_record_id]
                    if not metadata.get("origin"):
                        metadata["origin"] = record.get("origin", "")
                    if not metadata.get("recordName"):
                        metadata["recordName"] = record.get("record_name", "")
                    if not metadata.get("recordId"):
                        metadata["recordId"] = record.get("id", "")
                    if not metadata.get("mimeType"):
                        metadata["mimeType"] = record.get("mime_type", "")

            # Ensure required fields
            metadata["origin"] = metadata.get("origin") or ""
            metadata["recordName"] = metadata.get("recordName") or ""
            metadata["recordId"] = metadata.get("recordId") or ""
            metadata["mimeType"] = metadata.get("mimeType") or ""
            metadata["orgId"] = metadata.get("orgId") or ""

            if isinstance(content, tuple):
                content = content[0]
            elif not isinstance(content, str):
                content = _safe_stringify_content(value=content)

            if not content:
                uncited.add(url)
                continue

            new_citations.append({
                "content": _shown_content(content, doc),
                "chunkIndex": new_citation_num,
                "metadata": metadata,
                "citationType": "vectordb|document",
            })
            url_to_citation_num[url] = new_citation_num
            new_citation_num += 1
        else:
            record_id = _extract_record_id_from_url(url)
            block_index = _extract_block_index_from_url(url)
            if record_id is not None and block_index is None:
                rec = _find_record_by_id(
                    record_id, records, virtual_record_id_to_result, listed=is_listing_citation_url(url),
                )
                if rec and url not in url_to_citation_num:
                    new_citation_num = _append_record_page_citation(
                        rec, url, new_citations, url_to_citation_num, new_citation_num
                    )
                elif not rec:
                    uncited.add(url)
                    logger.warning(
                        "[KB-CITE] normalize(agent): DROPPED record-page citation | url=%s record_id=%s records_len=%d vrid_map_len=%d",
                        url, record_id,
                        len(records) if records else 0,
                        len(virtual_record_id_to_result) if virtual_record_id_to_result else 0,
                    )
            elif record_id is not None and block_index is not None:
                # Search in records from tool calls
                for r in records:
                    if r.get("id") == record_id:
                        block_container = r.get("block_containers", {}) or {}
                        blocks = block_container.get("blocks", []) or []
                        if 0 <= block_index < len(blocks):
                            block = blocks[block_index]
                            enhanced_metadata = get_enhanced_metadata(r, block, {})
                            enhanced_metadata["origin"] = enhanced_metadata.get("origin") or ""
                            enhanced_metadata["recordName"] = enhanced_metadata.get("recordName") or ""
                            enhanced_metadata["recordId"] = enhanced_metadata.get("recordId") or ""
                            enhanced_metadata["mimeType"] = enhanced_metadata.get("mimeType") or ""
                            enhanced_metadata["orgId"] = enhanced_metadata.get("orgId") or ""
                            bt = block.get("type")
                            data = block.get("data")
                            if bt == BlockType.TABLE_ROW.value:
                                data = data.get("row_natural_language_text", "")
                            elif bt == BlockType.IMAGE.value:
                                data = image_block_text(block) or data.get("uri", "")
                            if not data:
                                display, fragment_text = _resolve_fragment_content(
                                    blocks, block_index
                                )
                                if not display:
                                    continue
                                _enrich_metadata_from_fragment(
                                    enhanced_metadata, r, display, fragment_text, _fragment_children_format(blocks, block_index)
                                )
                                data = display
                            citation_content = "Image" if is_base64_image(data) else _safe_stringify_content(value=data)
                            if not citation_content:
                                continue
                            new_citations.append({
                                "content": citation_content,
                                "chunkIndex": new_citation_num,
                                "metadata": enhanced_metadata,
                                "citationType": "vectordb|document",
                            })
                            url_to_citation_num[url] = new_citation_num
                            new_citation_num += 1
                        break

                # Also search in virtual_record_id_to_result
                if url not in url_to_citation_num:
                    for rec in virtual_record_id_to_result.values():
                        if rec and rec.get("id") == record_id:
                            block_container = rec.get("block_containers", {}) or {}
                            blocks = block_container.get("blocks", []) or []
                            if 0 <= block_index < len(blocks):
                                block = blocks[block_index]
                                enhanced_metadata = get_enhanced_metadata(rec, block, {})
                                enhanced_metadata["origin"] = enhanced_metadata.get("origin") or ""
                                enhanced_metadata["recordName"] = enhanced_metadata.get("recordName") or ""
                                enhanced_metadata["recordId"] = enhanced_metadata.get("recordId") or ""
                                enhanced_metadata["mimeType"] = enhanced_metadata.get("mimeType") or ""
                                enhanced_metadata["orgId"] = enhanced_metadata.get("orgId") or ""
                                bt = block.get("type")
                                data = block.get("data")
                                if data is None:
                                    logger.warning(
                                        " Data is None for block_index=%s",
                                        block_index,
                                    )
                                    continue
                                if bt == BlockType.TABLE_ROW.value:
                                    data = data.get("row_natural_language_text", "")
                                elif bt == BlockType.IMAGE.value:
                                    data = image_block_text(block) or data.get("uri", "")
                                if not data:
                                    display, fragment_text = _resolve_fragment_content(
                                        blocks, block_index
                                    )
                                    if not display:
                                        continue
                                    _enrich_metadata_from_fragment(
                                        enhanced_metadata, rec, display, fragment_text, _fragment_children_format(blocks, block_index)
                                    )
                                    data = display
                                citation_content = "Image" if is_base64_image(data) else _safe_stringify_content(value=data)
                                if not citation_content:
                                    continue
                                new_citations.append({
                                    "content": citation_content,
                                    "chunkIndex": new_citation_num,
                                    "metadata": enhanced_metadata,
                                    "citationType": "vectordb|document",
                                })
                                url_to_citation_num[url] = new_citation_num
                                new_citation_num += 1
                            break
                if url not in url_to_citation_num:
                    uncited.add(url)
                    logger.warning(
                        "[KB-CITE] normalize(agent): DROPPED citation | url=%s record_id=%s block_index=%s records_len=%d vrid_map_len=%d",
                        url, record_id, block_index,
                        len(records) if records else 0,
                        len(virtual_record_id_to_result) if virtual_record_id_to_result else 0,
                    )
                continue




    uncited = _without_other_sites(
        uncited, _app_origins([*url_to_doc_index, *(ref_to_url or {}).values()], virtual_record_id_to_result),
    )
    answer_text = _renumber_citation_links(
        answer_text, md_matches, url_to_citation_num, ref_to_url=ref_to_url, uncited=uncited,
        citations=new_citations,
    )

    return answer_text, new_citations
