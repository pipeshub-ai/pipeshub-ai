"""Records that point at other records by web address, across connectors.

A Slack message that pastes a pull request's address, or a ticket that quotes a
wiki page's, names a record another connector stores. These helpers turn such an
address into the forms that record's ``webUrl`` can take, so the two records can
be joined by an exact, indexed lookup.

Only the address is compared, never a guess from the text around it: a join is
made when one record's ``webUrl`` is the address another record links to.

Named-entity extraction keeps every address a record mentions as a ``url``
entity (``app.modules.named_entities``). This is the other half: it finds the
record that lives at the address. The generic form is built by the same
normaliser, so the two agree on what counts as one address.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import SplitResult, urlsplit, urlunsplit

from markdown_it import MarkdownIt
from markdown_it.common import html_re

from app.config.constants.arangodb import RecordRelations
from app.models.entities import RecordType, RelatedExternalRecord
from app.modules.named_entities.domain.kinds import EntityKind
from app.modules.named_entities.normalizers.contacts import normalize_contact

if TYPE_CHECKING:
    from markdown_it.rules_inline import StateInline
    from markdown_it.token import Token

# Lookups per record are bounded: a message pasting a long list of addresses
# costs at most this many index reads when it is saved.
MAX_LINKED_URLS = 25

# Every form a record's address can be stored under is looked up exactly, so
# this caps the reads per address as well.
_MAX_CANDIDATES = 8

# ``/{owner}/{repo}/pull/{n}`` or ``/issues/{n}``, then any tab or anchor.
_GITHUB_PATH = re.compile(r"^/([^/]+)/([^/]+)/(pull|issues)/(\d+)(?:/.*)?$")
# The tabs of a pull request page. A pasted link often opens one of them.
_GITHUB_PR_TABS = ("files", "commits", "checks", "changes")
# ``.../browse/KEY-123``. Jira serves an issue at this address on every site.
_JIRA_PATH = re.compile(r"^(.*?)/browse/([A-Z][A-Z0-9_]+-\d+)/?$")
# ``.../wiki/spaces/SPACE/pages/123/Title``. The title part changes with the page.
_CONFLUENCE_PATH = re.compile(r"^(.*?/spaces/[^/]+/pages/\d+)(?:/[^/]*)?/?$")

# Characters that end a sentence more often than an address.
_TRAILING = ".,;:!?)]}>'\""


@dataclass(frozen=True)
class LinkTarget:
    """Where a linked address can be found.

    ``candidates`` are the exact ``webUrl`` values the linked record may be
    stored under, most likely first. ``record_type`` is the kind of record the
    address usually names; it is only a label, since a link never creates one.
    """

    url: str
    candidates: tuple[str, ...]
    record_type: RecordType


def _clean(url: str) -> str:
    url = url.strip().replace("&amp;", "&")
    while url and url[-1] in _TRAILING:
        url = url[:-1]
    return url


def _dedup(values: list[str], cap: int = _MAX_CANDIDATES) -> tuple[str, ...]:
    seen: list[str] = []
    for value in values:
        if value and value not in seen:
            seen.append(value)
    return tuple(seen[:cap])


def _is_github_host(host: str) -> bool:
    # github.com, or a GitHub Enterprise server named for it (github.corp.example).
    # Another site's /a/b/issues/1 is not a GitHub address.
    return host == "github.com" or host.endswith(".github.com") or "github" in host.split(".")


def _origin(parts: SplitResult) -> str:
    # userinfo (``user:pass@``) is a credential, never part of the address.
    host = parts.netloc.rsplit("@", 1)[-1].casefold()
    return f"{(parts.scheme or 'https').casefold()}://{host}"


def _without_fragment(parts: SplitResult) -> str:
    return urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1], parts.path, parts.query, ""))


def link_target(url: str) -> LinkTarget | None:
    """The forms the record at ``url`` may be stored under, or None when ``url``
    is not a web address."""
    if not isinstance(url, str):
        return None
    raw = _clean(url)
    try:
        parts = urlsplit(raw)
    except ValueError:
        return None
    if parts.scheme.casefold() not in ("http", "https") or not parts.netloc:
        return None
    origin = _origin(parts)
    path = parts.path

    github = _GITHUB_PATH.match(path) if _is_github_host(origin.split("://", 1)[1]) else None
    if github:
        owner, repo, kind, number = github.groups()
        base = f"{origin}/{owner}/{repo}"
        pull, issue = f"{base}/pull/{number}", f"{base}/issues/{number}"
        # GitHub serves a pull request at either address; the record keeps the
        # one GitHub gave it.
        if kind == "pull":
            return LinkTarget(pull, _dedup([pull, issue]), RecordType.PULL_REQUEST)
        return LinkTarget(issue, _dedup([issue, pull]), RecordType.TICKET)

    jira = _JIRA_PATH.match(path)
    if jira:
        prefix, key = jira.groups()
        browse = f"{origin}{prefix}/browse/{key}"
        return LinkTarget(browse, _dedup([browse]), RecordType.TICKET)

    confluence = _CONFLUENCE_PATH.match(path)
    if confluence:
        page = f"{origin}{confluence.group(1)}"
        as_pasted = f"{origin}{path.rstrip('/')}"
        return LinkTarget(page, _dedup([as_pasted, page]), RecordType.CONFLUENCE_PAGE)

    contact = normalize_contact(EntityKind.URL, raw)
    if contact is None:
        return None
    canonical = contact.canonical
    return LinkTarget(
        canonical,
        _dedup([_without_fragment(parts), canonical, canonical + "/"]),
        RecordType.WEBPAGE,
    )


def addresses_linking_to(weburl: str | None) -> tuple[str, ...]:
    """The ``webUrl`` a link record pointing at the record stored at ``weburl``
    can have. Used from the record's side, when it is indexed after the link was.

    A link record keeps the canonical form of what was pasted (``link_target``),
    so the canonical forms of this record's own address match it whatever query,
    anchor or tab the paste carried. Link records written before that kept the
    raw paste; the plain forms of it (trailing slash, a pull request tab) match
    those too.
    """
    if not isinstance(weburl, str) or not weburl:
        return ()
    target = link_target(weburl)
    if target is None:
        return ()
    forms = [target.url, *target.candidates, _clean(weburl), target.url + "/"]
    if target.record_type is RecordType.PULL_REQUEST:
        forms.extend(f"{target.url}/{tab}" for tab in _GITHUB_PR_TABS)
    return _dedup(forms, cap=16)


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


# A Jira issue key: project key, a dash, the number. Not preceded by a letter,
# digit, "/" or "-", so the key inside ".../browse/PA-1" (an address) or
# "X-PA-1" is not read again on its own.
_ISSUE_KEY = re.compile(r"(?<![A-Za-z0-9_/\-])([A-Z][A-Z0-9_]{1,9}-[1-9]\d{0,6})(?![A-Za-z0-9_\-])")
# Addresses in plain or Markdown text; Markdown's closing ")" is trimmed by _clean.
_URL_IN_TEXT = re.compile(r"https?://[^\s<>\"'\]\[|]+", re.IGNORECASE)
# Most issue keys read from one record's text.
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
# autolink outranks a code span that starts inside it ("<https://x/a`b`c>" is one address).
class _SourceLinkText(MarkdownIt):
    """An autolink's text is its address as written: the stock text is percent-decoded ("spec%20v2" reads as
    "spec v2"), which would cut the address mentions_in reads at the space."""

    def normalizeLinkText(self, link: str) -> str:
        return link


_MARKDOWN = _SourceLinkText("commonmark").disable(["link", "image", "reference", "emphasis", "entity"])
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
        _scan_of(state).images.append(image and (pos - 2 - at) % 2 == 0)
    return False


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
    active = image or len(scan.images) >= scan.inactive_below
    scan.inactive_below = min(scan.inactive_below, len(scan.images))
    if not active or not src.startswith("](", pos) or scan.budget <= 0:
        return False
    tail_end, read_to = _link_tail_end(src, pos, state.posMax)
    scan.budget -= read_to - pos
    if tail_end is None:
        return False
    if not image:
        scan.inactive_below = len(scan.images)
    state.pending += src[pos:tail_end]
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
    # Accepted gap: GFM's extended autolink takes a bare URL that ends in a backtick ("https://x.example/a`") whole, so
    # no code span opens there; this parser has no bare-URL autolink and opens one, so prose up to the next backtick
    # is dropped. Such URLs are rare, and the cost is a missed mention, never a wrong one.
    parts: list[str] = []
    # Line endings as the parser reads them before the cut, so a "\r\n" body keeps as much text as a "\n" one.
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    for token in _MARKDOWN.parse(text[:MAX_MARKDOWN_CHARS]):
        if token.type == "inline":
            parts.append(_inline_prose(token.children or []))
        elif token.type == "html_block":
            parts.append(_without_comments(token.content))
    return "\n".join(parts)


def mentions_in(*bodies: object) -> list[RelatedExternalRecord]:
    """The records a record's own text names: every web address it contains,
    and every Jira issue key.

    ``bodies`` are plain or Markdown strings (a pull request's title and
    description) or Atlassian document trees (a Jira description). An address
    is resolved as a pasted link is (``related_for_urls``); a key is resolved
    on every Jira site the org syncs, by the processor. Neither ever creates a
    placeholder: a key that names no synced issue ("UTF-8") joins nothing.
    """
    texts: list[str] = []
    urls: list[str] = []
    for body in bodies:
        _walk_text(body, texts, urls)
    for text in texts:
        urls.extend(_URL_IN_TEXT.findall(text))
    related = related_for_urls(urls)
    keys = list(dict.fromkeys(
        key for text in texts for key in _ISSUE_KEY.findall(_URL_IN_TEXT.sub(" ", text))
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

