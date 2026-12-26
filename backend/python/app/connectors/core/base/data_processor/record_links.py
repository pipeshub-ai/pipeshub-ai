"""Records that point at other records by web address, across connectors.

A Slack message that pastes a pull request's address, or a ticket that quotes a
wiki page's, names a record another connector stores. These helpers turn such an
address into the forms that record's ``webUrl`` can take, so the two records can
be joined by an exact, indexed lookup.

Only the address is compared, never a guess from the text around it: a join is
made when one record's ``webUrl`` is the address another record links to.

The shape of a site's addresses belongs to its address scheme
(``connectors.core.interfaces.connector.addresses``, registered in
``connectors.core.registry.address_families``); this module names no site.

Named-entity extraction keeps every address a record mentions as a ``url``
entity (``app.modules.named_entities``). This is the other half: it finds the
record that lives at the address. The generic form is built by the same
normaliser, so the two agree on what counts as one address.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import SplitResult, urlsplit, urlunsplit

from markdown_it import MarkdownIt
from markdown_it.common import html_re
from markdown_it.common.utils import normalizeReference

from app.config.constants.arangodb import RecordRelations
from app.connectors.core.interfaces.connector.addresses import (
    AddressScheme,
    LinkTarget,
    address_parts,
    dedup,
)
from app.connectors.core.registry.address_families import REGISTRY
from app.models.entities import RecordType, RelatedExternalRecord
from app.modules.named_entities.domain.kinds import EntityKind
from app.modules.named_entities.normalizers.contacts import normalize_contact

if TYPE_CHECKING:
    from markdown_it.rules_inline import StateInline
    from markdown_it.token import Token

# Lookups per record are bounded: a message pasting a long list of addresses
# costs at most this many index reads when it is saved.
MAX_LINKED_URLS = 25

# Characters that end a sentence more often than an address.
_TRAILING = ".,;:!?)]}>'\""


def _clean(url: str) -> str:
    url = url.strip().replace("&amp;", "&")
    while url and url[-1] in _TRAILING:
        url = url[:-1]
    return url


def _without_fragment(parts: SplitResult) -> str:
    return urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1], parts.path, parts.query, ""))


def read_address(url: str, *, generic_only: bool = False) -> tuple[AddressScheme | None, LinkTarget | None]:
    """The scheme that reads ``url`` (None for a generic address) and its target. ``generic_only`` reads it as a
    generic address whatever scheme would read it."""
    return _read(url, generic_only=generic_only)


def _read(url: str, *, generic_only: bool = False) -> tuple[AddressScheme | None, LinkTarget | None]:
    """The scheme that reads ``url`` (None for a generic address) and its target."""
    if not isinstance(url, str):
        return None, None
    raw = _clean(url)
    parts = address_parts(raw)
    if parts is None:
        return None, None
    found = None if generic_only else REGISTRY.target(parts)
    if found is not None:
        return found

    contact = normalize_contact(EntityKind.URL, raw)
    if contact is None:
        return None, None
    canonical = contact.canonical
    return None, LinkTarget(
        canonical,
        dedup([_without_fragment(urlsplit(raw)), canonical, canonical + "/"]),
        RecordType.WEBPAGE,
    )


def link_target(url: str) -> LinkTarget | None:
    """The forms the record at ``url`` may be stored under, or None when ``url``
    is not a web address. A registered address scheme reads it when one can;
    otherwise it is a generic address."""
    return _read(url)[1]


def addresses_linking_to(weburl: str | None) -> tuple[str, ...]:
    """The ``webUrl`` a link record pointing at the record stored at ``weburl``
    can have. Used from the record's side, when it is indexed after the link was.

    A link record keeps the canonical form of what was pasted (``link_target``),
    so the canonical forms of this record's own address match it whatever query,
    anchor or tab the paste carried. Link records written before that kept the
    raw paste; the plain forms of it (trailing slash, a scheme's own extra forms)
    match those too.
    """
    if not isinstance(weburl, str) or not weburl:
        return ()
    scheme, target = _read(weburl)
    if target is None:
        return ()
    forms = [target.url, *target.candidates, _clean(weburl), target.url + "/"]
    if scheme is not None:
        forms.extend(scheme.linking_forms(target))
    return dedup(forms, cap=16)


def canonical_address(url: str) -> str:
    """The form a link record stores for a pasted address: what
    ``addresses_linking_to`` looks for. The address itself when it is not one
    ``link_target`` reads."""
    target = link_target(url)
    return target.url if target is not None else url


def related_for_urls(urls: list[str]) -> list[RelatedExternalRecord]:
    """One related record per distinct linked address, at most ``MAX_LINKED_URLS``.

    Each entry is resolved by address in any connector of the org and never
    creates a placeholder (see ``DataSourceEntitiesProcessor``).
    """
    related: list[RelatedExternalRecord] = []
    seen: set[str] = set()
    for url in urls:
        target = link_target(url)
        if target is None or target.url in seen:
            continue
        seen.add(target.url)
        related.append(RelatedExternalRecord(
            external_record_id=target.url,
            record_type=target.record_type,
            relation_type=RecordRelations.LINKED_TO,
            weburl=_clean(url),
        ))
        if len(related) >= MAX_LINKED_URLS:
            break
    return related


# Addresses in plain or Markdown text; Markdown's closing ")" is trimmed by _clean.
_URL_IN_TEXT = re.compile(r"https?://[^\s<>\"'\]\[|]+", re.IGNORECASE)
# Most bare keys read from one record's text.
MAX_ISSUE_KEYS = 25


def _walk_text(body: object, texts: list[str], urls: list[str], depth: int = 0) -> None:
    """Text and link targets of a string or an Atlassian document (ADF) tree."""
    if depth > 60 or body is None:
        return
    if isinstance(body, str):
        texts.append(body)
        return
    if isinstance(body, list):
        for item in body:
            _walk_text(item, texts, urls, depth + 1)
        return
    if not isinstance(body, dict):
        return
    text = body.get("text")
    if isinstance(text, str):
        texts.append(text)
    attrs = body.get("attrs")
    if isinstance(attrs, dict):
        urls.extend(attrs[key] for key in ("href", "url") if isinstance(attrs.get(key), str))
    for key in ("content", "marks"):
        if key in body:
            _walk_text(body[key], texts, urls, depth + 1)


# CommonMark, as GitHub renders an issue or pull request body: a parser, not patterns, decides what is code, so a fence
# inside a list or a quote, an escaped backtick and a code span that would cross paragraphs read as GitHub shows them.
# Links, images, emphasis and entities stay text: mentions_in reads addresses and keys from the raw link syntax, and
# their label and delimiter scans are what makes a run of "[" or "![" cost quadratic time. Without them the scan is
# linear, so one long body cannot stall the event loop this runs on. Autolinks stay on: "<" bounds their scan, and an
# autolink outranks a code span that starts inside it ("<https://x/a`b`c>" is one address). Reference definitions are
# read, so a reference link can close the labels around it; markdown_prose keeps the addresses of those a link uses.
class _SourceLinkText(MarkdownIt):
    """An autolink's text and a definition's address are as written: the stock ones are percent-decoded or -encoded
    ("spec%20v2" reads as "spec v2"), which would cut or change the address mentions_in reads."""

    def normalizeLinkText(self, link: str) -> str:
        return link

    def normalizeLink(self, url: str) -> str:
        return url


_MARKDOWN = _SourceLinkText("commonmark").disable(["link", "image", "emphasis", "entity"])
# GitHub's limit on an issue or pull request body. Longer text is cut to it before parsing: markdown-it-py's scan
# grows faster than linearly on a long run of "<" or "[", and this bounds it to a fraction of a second.
MAX_MARKDOWN_CHARS = 65536
# A whole tag, so a "<!--" inside a quoted attribute value is not read as a comment.
_HTML_TAG = re.compile(f"{html_re.open_tag}|{html_re.close_tag}")

# The pieces of a link's "](destination "title")", each matched without backtracking: possessive runs, and alternatives
# that start with different characters. Spaces and tabs with at most one line break between the parts.
_LINK_SPACE = re.compile(r"[ \t]*+(?:\n[ \t]*+)?+")
_POINTED_DESTINATION = re.compile(r"<(?:[^<>\n\\]|\\.)*+>")
_RAW_DESTINATION_RUN = re.compile(r"[^\s()\\\x00-\x1f\x7f]++")
_LINK_TITLE = re.compile(r'"(?:[^"\\]|\\.)*+"|\'(?:[^\'\\]|\\.)*+\'|\((?:[^()\\]|\\.)*+\)')
_ASCII_PUNCTUATION = frozenset("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")
# markdown-it-py's own limit on nested parentheses in a raw destination.
_MAX_DESTINATION_DEPTH = 32


def _raw_destination_end(src: str, at: int, end: int) -> tuple[bool, int]:
    """Where a raw destination that starts at ``at`` ends: at a space, a control character or a ")" that closes nothing.
    Parentheses must balance (the first value says whether they do); a backslash before ASCII punctuation escapes it."""
    depth = 0
    while at < end:
        if run := _RAW_DESTINATION_RUN.match(src, at, end):
            at = run.end()
            continue
        char = src[at]
        if char == "\\":
            at += 2 if at + 1 < end and src[at + 1] in _ASCII_PUNCTUATION else 1
        elif char == "(":
            depth += 1
            if depth > _MAX_DESTINATION_DEPTH:
                break
            at += 1
        elif char == ")" and depth > 0:
            depth -= 1
            at += 1
        else:
            break
    return depth == 0, at


def _link_tail_end(src: str, pos: int, end: int) -> tuple[int | None, int]:
    """Where the link tail "](destination "title")" at ``pos`` ends (None when it is no tail), and how far it was read."""
    at = _LINK_SPACE.match(src, pos + 2, end).end()
    if at < end and src[at] == "<":
        pointed = _POINTED_DESTINATION.match(src, at, end)
        if pointed is None:
            return None, at
        at = pointed.end()
    else:
        balanced, at = _raw_destination_end(src, at, end)
        if not balanced:
            return None, at
    spaced = _LINK_SPACE.match(src, at, end).end()
    if spaced > at and (title := _LINK_TITLE.match(src, spaced, end)):
        spaced = _LINK_SPACE.match(src, title.end(), end).end()
    at = spaced
    return (at + 1 if at < end and src[at] == ")" else None), at


@dataclass
class _LinkScan:
    """One inline text's link labels: whether each "[" still open is an image's, and the index below which a link's no
    longer counts, since a link formed after it (CommonMark: a link holds no other link, but may hold an image)."""

    src: str
    budget: int  # how much more text the link tails may read, so tails that never close cost a few passes at most
    images: list[bool] = field(default_factory=list)
    starts: list[int] = field(default_factory=list)  # where each open label's text starts
    inactive_below: int = 0


def _scan_of(state: StateInline) -> _LinkScan:
    scan = state.env.get("_links")
    if scan is None or scan.src is not state.src:
        scan = state.env["_links"] = _LinkScan(state.src, 2 * len(state.src) + 4096)
    return scan


def _link_label_open(state: StateInline, silent: bool) -> bool:  # noqa: FBT001 - markdown-it calls a rule so
    """Notes an unescaped "[" outside code (an escaped one and code spans are consumed before it is reached); it stays
    text."""
    src, pos = state.src, state.pos
    if not silent and src[pos] == "[":
        # "![" opens an image, unless the "!" is itself escaped.
        image = pos > 0 and src[pos - 1] == "!"
        at = pos - 2
        while image and at >= 0 and src[at] == "\\":
            at -= 1
        scan = _scan_of(state)
        scan.images.append(image and (pos - 2 - at) % 2 == 0)
        scan.starts.append(pos + 1)
    return False


# A link label: at most 999 characters and no unescaped bracket (CommonMark).
_REFERENCE_LABEL = re.compile(r"(?:[^\[\]\\]|\\.){0,999}+", re.DOTALL)


def _reference_end(state: StateInline, start: int, pos: int) -> int | None:
    """Where a reference link ("[b][ref]", "[b][]", "[b]") whose text runs from ``start`` to the "]" at ``pos`` ends, or
    None when its label names no definition in the body."""
    references = state.env.get("references")
    if not references:
        return None
    src, end = state.src, state.posMax
    after = pos + 1
    if after < end and src[after] == "[":
        label = _REFERENCE_LABEL.match(src, after + 1, end)
        if label.end() < end and src[label.end()] == "]":
            after = label.end() + 1
            if label.end() > label.start():
                return _used_reference(state, normalizeReference(label.group()), after)
    if not _REFERENCE_LABEL.fullmatch(src, start, pos):
        return None
    return _used_reference(state, normalizeReference(src[start:pos]), after)


def _used_reference(state: StateInline, key: str, after: int) -> int | None:
    """``after`` when ``key`` names a definition, which is then noted as used: only the addresses of definitions a link
    uses are rendered, so markdown_prose keeps no other."""
    if key not in state.env["references"]:
        return None
    # Keyed by the inline text that uses it, so markdown_prose puts the address where the link is, in reading order.
    # A dict keeps first-use order and holds each key once: a label used thousands of times stores one entry.
    state.env.setdefault("_used_references", {}).setdefault(state.src, {})[key] = None
    return after


def _link_destination(state: StateInline, silent: bool) -> bool:  # noqa: FBT001 - markdown-it calls a rule so
    """A link's "](destination)" as text, before code spans are found: a backtick in a destination is part of the
    address ("[spec](https://x/a`b`c)"), as GitHub reads it. The label stays prose; only a "]" that closes a "[" still
    open counts, and it closes it whether or not a destination follows."""
    src, pos = state.src, state.pos
    if src[pos] != "]" or silent:
        return False
    scan = _scan_of(state)
    if not scan.images:
        return False
    image = scan.images.pop()
    start = scan.starts.pop()
    active = image or len(scan.images) >= scan.inactive_below
    scan.inactive_below = min(scan.inactive_below, len(scan.images))
    if not active or scan.budget <= 0:
        return False
    tail_end = None
    if src.startswith("](", pos):
        tail_end, read_to = _link_tail_end(src, pos, state.posMax)
        scan.budget -= read_to - pos
    reference = tail_end is None
    if reference:
        # As CommonMark does, a "]" with no inline tail closes a reference link if its label names a definition.
        tail_end = _reference_end(state, start, pos)
        if tail_end is None:
            return False
    if not image:
        scan.inactive_below = len(scan.images)
    # A reference link's "[ref]" renders as nothing, so it is not prose: only an inline tail's address is kept.
    state.pending += "]" if reference else src[pos:tail_end]
    state.pos = tail_end
    return True


# Raw HTML where markdown-it-py's own rule would search a copy of the rest of the text from every "<", and run to its
# end for every comment, processing instruction or CDATA section that is never closed: quadratic on a run of them.
_HTML_INLINE = re.compile(html_re.HTML_TAG_RE.pattern.removeprefix("^"))
# An opener, the text that would close it, and where after the "<" that text may start at the earliest.
_HTML_CLOSERS = (("<!--", "-->", 2), ("<?", "?>", 2), ("<![CDATA[", "]]>", 9), ("<!", ">", 3))


def _html_inline(state: StateInline, silent: bool) -> bool:  # noqa: FBT001 - markdown-it calls a rule so
    src, pos = state.src, state.pos
    if src[pos] != "<" or pos + 2 >= state.posMax:
        return False
    second = src[pos + 1]
    if second not in "!?/" and not ("a" <= second.lower() <= "z"):
        return False
    if state.env.get("_closers_of") is not src:
        state.env["_closers_of"] = src
        state.env["_closers"] = {closer: src.rfind(closer) for _, closer, _ in _HTML_CLOSERS}
    for opener, closer, earliest in _HTML_CLOSERS:
        if src.startswith(opener, pos):
            if state.env["_closers"][closer] < pos + earliest:
                return False
            break
    tag = _HTML_INLINE.match(src, pos)
    if tag is None:
        return False
    if not silent:
        state.push("html_inline", "", 0).content = tag.group()
    state.pos = tag.end()
    return True


# GFM's extended autolinks, as cmark-gfm's autolink extension finds them: GitHub links a bare "http://", "https://" or
# "www." address to the next space or "<", so a backtick in it opens no code span ("https://x/a` and `K-1`" leaves K-1
# code). Outside any open label only, and the address stays text for mentions_in.
_URL_RUN = re.compile(r"[^ \t\n\v\f\r<]*+")
_URL_TRAILING = frozenset("?!.,:*_~'\"")
_SCHEMES = frozenset({"http", "https"})
_MAX_UNDERSCORED_DOTS = 10


def _ascii_alpha(char: str) -> bool:
    return char.isascii() and char.isalpha()


def _host_char(char: str) -> bool:
    if char.isascii():
        return char.isalnum()
    return not char.isspace() and unicodedata.category(char)[0] not in "PS"


def _valid_domain(src: str, at: int, end: int, *, need_dot: bool) -> bool:
    """cmark-gfm's check: a host character first, and no "_" in the last two segments unless the host has more than
    ten dots (its bound on the scan)."""
    if at >= end or not _host_char(src[at]):
        return False
    dots = last = before_last = 0
    while at < end:
        char = src[at]
        if char == "\\" and at + 1 < end:
            at += 1
            char = src[at]
        if char == "_":
            last += 1
        elif char == ".":
            before_last, last = last, 0
            dots += 1
        elif char != "-" and not _host_char(char):
            break
        at += 1
    if (before_last or last) and dots <= _MAX_UNDERSCORED_DOTS:
        return False
    return dots > 0 or not need_dot


def _autolink_end(src: str, start: int, end: int) -> int:
    """cmark-gfm's trim of an address's end: trailing punctuation, a ")" that closes nothing in it, an entity-like
    "&name;"."""
    opening, closing = src.count("(", start, end), src.count(")", start, end)
    while end > start:
        char = src[end - 1]
        if char == ")":
            if closing <= opening:
                break
            closing -= 1
            end -= 1
        elif char in _URL_TRAILING:
            end -= 1
        elif char == ";":
            at = end - 2
            while at > start and _ascii_alpha(src[at]):
                at -= 1
            end = at if at < end - 2 and src[at] == "&" else end - 1
        else:
            break
    return end


def _bare_url(state: StateInline, silent: bool) -> bool:  # noqa: FBT001 - markdown-it calls a rule so
    src, pos, end = state.src, state.pos, state.posMax
    if src[pos] == ":":
        if not src.startswith("://", pos):
            return False
        # The scheme is the whole run of letters before the ":" ("xhttps://" is none).
        pending = state.pending
        at = len(pending)
        while at > 0 and len(pending) - at <= len("https") and _ascii_alpha(pending[at - 1]):
            at -= 1
        if pending[at:].lower() not in _SCHEMES or (at > 0 and _ascii_alpha(pending[at - 1])):
            return False
        domain, need_dot = pos + 3, False
    elif src.startswith("www.", pos):
        if pos > 0 and src[pos - 1] not in "*_~( \t\n\v\f\r":
            return False
        domain, need_dot = pos, True
    else:
        return False
    scan = state.env.get("_links")
    if scan is not None and scan.src is src and scan.images:
        return False
    if not _valid_domain(src, domain, end, need_dot=need_dot):
        return False
    link_end = _autolink_end(src, pos, _URL_RUN.match(src, domain, end).end())
    if not silent:
        state.pending += src[pos:link_end]
    state.pos = link_end
    return True


_MARKDOWN.inline.add_terminator_char("w")
_MARKDOWN.inline.ruler.before("backticks", "bare_url", _bare_url)
_MARKDOWN.inline.ruler.before("backticks", "link_label_open", _link_label_open)
_MARKDOWN.inline.ruler.before("backticks", "link_destination", _link_destination)
_MARKDOWN.inline.ruler.at("html_inline", _html_inline)


def _without_comments(html: str) -> str:
    """Raw HTML without its comments; an unclosed one runs to the end, as in an HTML block. "<!-->" and "<!--->"
    are whole comments (CommonMark 0.31)."""
    kept: list[str] = []
    at = 0
    while (start := html.find("<", at)) != -1:
        kept.append(html[at:start])
        if html.startswith("<!--", start):
            end = html.find("-->", start + 2)
            if end == -1:
                return "".join(kept)
            kept.append(" ")
            at = end + 3
        elif tag := _HTML_TAG.match(html, start):
            kept.append(tag.group())
            at = tag.end()
        else:
            kept.append("<")
            at = start + 1
    kept.append(html[at:])
    return "".join(kept)


def _inline_prose(children: list[Token]) -> str:
    parts: list[str] = []
    for child in children:
        if child.type == "text":
            parts.append(child.content)
        elif child.type in ("softbreak", "hardbreak"):
            parts.append("\n")
        elif child.type == "html_inline":
            parts.append(" " if child.content.startswith("<!--") else child.content)
        elif child.type in ("link_open", "link_close"):
            parts.append(" ")  # an autolink: its text child is the address as written
        elif child.type == "code_inline":
            parts.append(" ")
    return "".join(parts)


def markdown_prose(text: str) -> str:
    """The text GitHub renders as prose from a Markdown body, for ``mentions_in``: code (fenced, indented, inline) and
    HTML comments are left out; links stay in their Markdown form, which ``mentions_in`` reads. Issue templates ship
    example links in comments, and pasted logs carry addresses and key-shaped words ("UTF-8"); neither is something
    the author meant to point at."""
    parts: list[str] = []
    # Line endings as the parser reads them before the cut, so a "\r\n" body keeps as much text as a "\n" one.
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    env: dict[str, object] = {}
    tokens = _MARKDOWN.parse(text[:MAX_MARKDOWN_CHARS], env)
    # A reference definition renders as nothing, but the links that use it point at its address: it is placed right
    # after the text of the first link that uses it, so it is read in the same order as an inline link would be.
    references = env.get("references")
    references = references if isinstance(references, dict) else {}
    used = env.get("_used_references")
    used = used if isinstance(used, dict) else {}
    placed: set[str] = set()
    for token in tokens:
        if token.type == "inline":
            parts.append(_inline_prose(token.children or []))
            # Identical inline texts use the same definitions, all placed after the first of them, so each text's
            # keys are read once rather than once per repeat of the paragraph.
            for key in used.pop(token.content, ()):
                ref = references.get(key)
                if key not in placed and isinstance(ref, dict) and ref.get("href"):
                    placed.add(key)
                    parts.append(ref["href"])
        elif token.type == "html_block":
            parts.append(_without_comments(token.content))
    return "\n".join(parts)


def mentions_in(*bodies: object) -> list[RelatedExternalRecord]:
    """The records a record's own text names: every web address it contains,
    and every bare key a registered address family reads (a Jira issue key).

    ``bodies`` are plain or Markdown strings (a pull request's title and
    description) or Atlassian document trees (a Jira description). An address
    is resolved as a pasted link is (``related_for_urls``); a key is resolved
    on every site of its family the org syncs, by the processor. Neither ever creates a
    placeholder: a key that names no synced issue ("UTF-8") joins nothing.
    """
    texts: list[str] = []
    urls: list[str] = []
    for body in bodies:
        _walk_text(body, texts, urls)
    for text in texts:
        urls.extend(_URL_IN_TEXT.findall(text))
    related = related_for_urls(urls)
    bare_key = REGISTRY.bare_key()
    if bare_key is None:
        return related
    keys = list(dict.fromkeys(
        key for text in texts for key in bare_key.pattern.findall(_URL_IN_TEXT.sub(" ", text))
    ))
    related.extend(
        RelatedExternalRecord(
            external_record_id=key,
            record_type=RecordType.TICKET,
            relation_type=RecordRelations.LINKED_TO,
            issue_key=key,
        )
        for key in keys[:MAX_ISSUE_KEYS]
    )
    return related

