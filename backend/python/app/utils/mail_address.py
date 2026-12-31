"""The one stored form of a mail address and its domain, shared by every mail connector and every reader.

An address is kept whole (plus tag and dots included): NFC, then lower-cased. Its domain is the lower-case
A-label. A non-ASCII domain goes through UTS-46, non-transitional, with the ``idna`` package. Python's built-in
``"idna"`` codec is IDNA 2003 and maps ``faß.de`` to ``fass.de``, which is another domain. An all-ASCII domain is
only lower-cased, so hosts with ``_`` and ``xn--`` labels are kept as they are. Anything that is not an address
(no ``@``, an Exchange legacy DN, group syntax, a domain that cannot be encoded) is ``None``: unknown, never a
guessed domain.

Every stored value, index and backfill depends on this form, so a change to it raises
``MAIL_ADDRESS_FORM_VERSION`` and needs a pass over every stored mail.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from email.utils import getaddresses
from typing import TYPE_CHECKING

import idna

if TYPE_CHECKING:
    from collections.abc import Iterable

MAIL_ADDRESS_FORM_VERSION = 1

# Graph's own limit on the recipients of one message, so an Outlook list is never cut. A stored list of this
# length is read as cut: a recipient it does not hold is unknown for that mail, not a miss.
MAIL_RECIPIENTS_STORED_MAX = 500


def split_address_header(value: str | None) -> list[str]:
    """The entries of an address header (To, Cc, Bcc), each kept as written, split only on commas outside quotes,
    angle brackets and comments, so ``"Doe, John" <j@x.com>`` stays one entry."""
    if not value:
        return []
    entries: list[str] = []
    current: list[str] = []
    in_quotes = escaped = False
    angle = comment = 0
    for char in value:
        if escaped:
            escaped = False
        elif char == "\\" and (in_quotes or comment):
            escaped = True
        elif in_quotes:
            in_quotes = char != '"'
        elif char == '"' and not comment:
            in_quotes = True
        elif char == "(":
            comment += 1
        elif char == ")" and comment:
            comment -= 1
        elif comment:
            pass
        elif char == "<":
            angle += 1
        elif char == ">" and angle:
            angle -= 1
        elif char == "," and not angle:
            entries.append("".join(current).strip())
            current = []
            continue
        current.append(char)
    entries.append("".join(current).strip())
    return [entry for entry in entries if entry]


def normalise_mail_domain(raw: str | None) -> str | None:
    """The stored form of a domain, or ``None`` when it is empty or cannot be encoded."""
    if not raw:
        return None
    domain = unicodedata.normalize("NFC", raw.strip())
    if domain.endswith("."):
        domain = domain[:-1]
    if not domain or "@" in domain or any(char.isspace() for char in domain):
        return None
    if domain.isascii():
        return domain.lower()
    try:
        return idna.encode(domain, uts46=True, transitional=False).decode("ascii").lower()
    except (idna.IDNAError, UnicodeError):
        return None


def _bare_address(bare: str) -> str | None:
    bare = bare.strip()
    # An Exchange legacy DN (/O=ExchangeLabs/OU=.../CN=...), which Graph returns for some internal and migrated mail.
    if not bare or bare.startswith("/"):
        return None
    local, sep, domain = bare.rpartition("@")
    if not sep or not local:
        return None
    normal_domain = normalise_mail_domain(domain)
    if normal_domain is None:
        return None
    return f"{unicodedata.normalize('NFC', local).lower()}@{normal_domain}"


# Deeper comment nesting than any real header has; the stdlib parser recurses per level and fails past about a thousand.
_MAX_COMMENT_DEPTH = 32


def _segments(text: str) -> list[tuple[str, bool]] | None:
    """``text`` less its comments, cut into (segment, is_quoted) pieces in one pass. ``None`` when a quote or comment
    is left open or comments nest past ``_MAX_COMMENT_DEPTH``."""
    pieces: list[tuple[str, bool]] = []
    current: list[str] = []
    quoted = escaped = False
    depth = 0
    for char in text:
        if escaped:
            escaped = False
            if not depth:
                current.append(char)
        elif char == "\\" and (quoted or depth):
            escaped = True
            if not depth:
                current.append(char)
        elif depth:
            if char == "(":
                depth += 1
                if depth > _MAX_COMMENT_DEPTH:
                    return None
            elif char == ")":
                depth -= 1
        elif quoted:
            current.append(char)
            if char == '"':
                pieces.append(("".join(current), True))
                current, quoted = [], False
        elif char == '"':
            pieces.append(("".join(current), False))
            current, quoted = [char], True
        elif char == "(":
            depth = 1
        else:
            current.append(char)
    if quoted or depth or escaped:
        return None
    pieces.append(("".join(current), False))
    return pieces


def _unfolded(segments: list[tuple[str, bool]]) -> str | None:
    """The segments joined, with the folding the RFC allows next to ``@`` and ``.`` removed in one pass; ``None``
    when whitespace is left anywhere else outside quotes (``a b@x.com``, ``a@exa mple.com``)."""
    out: list[str] = []
    for index, (segment, quoted) in enumerate(segments):
        if quoted:
            out.append(segment)
            continue
        i, n = 0, len(segment)
        while i < n:
            if not segment[i].isspace():
                out.append(segment[i])
                i += 1
                continue
            j = i
            while j < n and segment[j].isspace():
                j += 1
            before = out[-1] if out else ""
            after = segment[j] if j < n else ""
            edge = (not out and index == 0) or (j == n and index == len(segments) - 1)
            if not (edge or before in "@." and before or after in "@." and after):
                return None
            i = j
    return "".join(out).strip()


def _mailbox_text(entry: str) -> str | None:
    """The address as written in one entry: inside the angle brackets when there are any, else the entry less its
    group name; comments and folding removed. ``None`` when the entry is not well formed."""
    segments = _segments(entry.strip())
    if segments is None:
        return None
    text = "".join(segment for segment, _ in segments).strip()
    plain = "".join('"' * len(segment) if quoted else segment for segment, quoted in _segments(text) or [])
    opening = plain.rfind("<")
    if opening >= 0:
        closing = plain.find(">", opening)
        if closing < 0:
            return None
        text = text[opening + 1:closing]
    else:
        colon, at = plain.find(":"), plain.find("@")
        if 0 <= colon < at:  # "Team: a@x.com" opens a group
            text = text[colon + 1:]
    inner = _segments(text.strip())
    return None if inner is None else _unfolded(inner)


def _entry_address(entry: str) -> str | None:
    """The address one header entry holds, or ``None``. The parser joins words split by spaces
    (``a@exa mple.com`` gives ``a@example.com``) and repairs what it can, so what it returns must be what the entry
    writes, less comments and folding: a display name or a neighbouring entry never vouches for it. An entry that is
    not well formed is not handed to the parser at all."""
    entry = entry.strip()
    if entry.endswith(";"):  # the end of a group
        entry = entry[:-1]
    written = _mailbox_text(entry)
    if not written:
        return None
    try:
        parsed = getaddresses([entry])
    except RecursionError:
        return None
    for _name, bare in parsed:
        if bare and bare == written:
            return _bare_address(bare)
    return None


def _one_address(entry: str | None) -> str | None:
    """The stored form of the one mailbox ``entry`` holds, or ``None``. The only parse of an entry, for both paths."""
    if not entry:
        return None
    entry = unicodedata.normalize("NFC", entry).strip()
    # A legacy DN: the parser would read its "(...)" as a comment and its words as an address.
    if not entry or entry.startswith("/"):
        return None
    # Two mailboxes in one entry are not one address; the parser would hand back the last of them.
    if len(split_address_header(entry)) != 1:
        return None
    return _entry_address(entry)


# A group that names no member ("undisclosed-recipients:;"): an empty list said on purpose, not an unread one. Its name
# is words or quoted strings (RFC 5322 display-name), so '"Undisclosed recipients":;' is one too; the two branches
# start on different characters, so the match is linear.
_EMPTY_GROUP = re.compile(r'(?:[^:<>"@,\\]|"(?:[^"\\]|\\.)*")*:\s*;?')


def _is_empty_group(text: str) -> bool:
    """``text`` is a group that names no member. Comments are taken out first, by the same reader as an address's,
    so one inside the name ("Team (a@x.com):;") is no part of it, and one left open ("Team (private:;") is no group."""
    segments = _segments(text)
    return segments is not None and _EMPTY_GROUP.fullmatch("".join(segment for segment, _ in segments).strip()) is not None


@dataclass(frozen=True)
class MailAddressList:
    """What a recipient list gives: its addresses in stored form, and its entries that held no address, by kind.

    The raw values stay in the source's own field (``to``, ``cc``); only these counts leave this module."""

    addresses: list[str]
    legacy_dn: int = 0
    no_address: int = 0
    malformed: int = 0

    @property
    def unparsed(self) -> int:
        return self.legacy_dn + self.no_address + self.malformed

    def known(self) -> list[str] | None:
        """The addresses as a stored list, or ``None`` (unknown) when entries were given and none was an address:
        a list read as empty would say the mail had no such recipient."""
        return None if self.unparsed and not self.addresses else self.addresses


def _collect(entries: Iterable[str | None], limit: int | None) -> MailAddressList:
    found: list[str] = []
    seen: set[str] = set()
    kinds = {"legacy_dn": 0, "no_address": 0, "malformed": 0}
    for entry in entries:
        address = _one_address(entry)
        if address is None:
            text = unicodedata.normalize("NFC", entry).strip() if entry else ""
            # An entry with no text (a Graph recipient with no address) is a recipient all the same.
            if not text:
                kinds["no_address"] += 1
            elif text.startswith("/"):
                kinds["legacy_dn"] += 1
            elif not _is_empty_group(text):
                kinds["malformed"] += 1
            continue
        if address in seen:
            continue
        seen.add(address)
        found.append(address)
        if limit is not None and len(found) >= limit:
            break
    return MailAddressList(found, **kinds)


def parse_address_header(
    raw: str | Iterable[str] | None, *, limit: int | None = MAIL_RECIPIENTS_STORED_MAX,
) -> MailAddressList:
    """Every address in the header ``raw`` in stored form, in order, deduplicated and cut at ``limit``.

    ``raw`` is a header value (Gmail: ``Name <a@b.com>, c@d.com``), a bare address, or a list of header pieces. A
    list is read as one header, so a list that an older parser split inside a quoted display name joins back
    exactly. Each entry is then parsed on its own: the parser gives nothing at all for a header with one malformed
    entry, so a whole-header parse would lose the good ones.

    A source that gives one mailbox per entry (Graph's recipients) uses ``parse_address_entries``: joined into a
    header, an open comment, quote or angle bracket in one entry would swallow the separator before the next."""
    if raw is None:
        return MailAddressList([])
    header = raw if isinstance(raw, str) else ", ".join(entry for entry in raw if entry)
    return _collect(split_address_header(unicodedata.normalize("NFC", header)), limit)


def parse_address_entries(
    entries: Iterable[str | None] | None, *, limit: int | None = MAIL_RECIPIENTS_STORED_MAX,
) -> MailAddressList:
    """The addresses of structured entries, one mailbox each, in order, deduplicated and cut at ``limit``.

    Each entry is parsed alone, never joined to or split from another, so its syntax cannot reach a neighbour; an
    entry that is not exactly one address (two mailboxes in it included) counts as unparsed."""
    if entries is None:
        return MailAddressList([])
    return _collect(entries, limit)


def mail_addresses(
    raw: str | Iterable[str] | None, *, limit: int | None = MAIL_RECIPIENTS_STORED_MAX,
) -> list[str]:
    """The addresses of ``parse_address_header``; entries that are not addresses are left out."""
    return parse_address_header(raw, limit=limit).addresses


def mail_address_entries(
    entries: Iterable[str | None] | None, *, limit: int | None = MAIL_RECIPIENTS_STORED_MAX,
) -> list[str]:
    """The addresses of ``parse_address_entries``; entries that are not one address are left out."""
    return parse_address_entries(entries, limit=limit).addresses


def normalise_mail_address(raw: str | None) -> str | None:
    """The stored form of one address (``Name <a@b.com>`` or ``a@b.com``), or ``None`` when ``raw`` holds no
    address. When a header names several mailboxes (a From with more than one), the first is taken."""
    found = mail_addresses(raw)
    return found[0] if found else None


def mail_address_domain(address: str | None) -> str | None:
    """The domain of an address already in stored form."""
    if not address or "@" not in address:
        return None
    return address.rpartition("@")[2] or None


def mail_domains(addresses: Iterable[str]) -> list[str]:
    """The domains of stored-form addresses, in order, deduplicated and cut at ``MAIL_RECIPIENTS_STORED_MAX``."""
    domains = dict.fromkeys(d for d in map(mail_address_domain, addresses) if d)
    return list(domains)[:MAIL_RECIPIENTS_STORED_MAX]
