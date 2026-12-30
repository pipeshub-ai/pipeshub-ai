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


_QUOTED = re.compile(r'"(?:[^"\\]|\\.)*"')
# Whitespace next to "@" or "." is folding the RFC allows; whitespace anywhere else in an address is not.
_FOLDING = re.compile(r"\s*([@.])\s*")


def _unquoted(text: str) -> list[tuple[str, bool]]:
    """``text`` cut into (segment, is_quoted) pieces."""
    pieces: list[tuple[str, bool]] = []
    last = 0
    for match in _QUOTED.finditer(text):
        pieces.append((text[last:match.start()], False))
        pieces.append((match.group(0), True))
        last = match.end()
    pieces.append((text[last:], False))
    return pieces


def _without_comments(text: str) -> str:
    out: list[str] = []
    for segment, quoted in _unquoted(text):
        if quoted:
            out.append(segment)
            continue
        depth = 0
        for char in segment:
            if char == "(":
                depth += 1
            elif char == ")" and depth:
                depth -= 1
            elif not depth:
                out.append(char)
    return "".join(out)


def _mailbox_text(entry: str) -> str:
    """The address as written in one entry: inside the angle brackets when there are any, else the entry less its
    group name, comments and folding."""
    text = _without_comments(entry).strip()
    plain = "".join(segment if not quoted else '"' * len(segment) for segment, quoted in _unquoted(text))
    opening = plain.rfind("<")
    if opening >= 0:
        closing = plain.find(">", opening)
        text = text[opening + 1:closing if closing >= 0 else len(text)]
    else:
        colon, at = plain.find(":"), plain.find("@")
        if 0 <= colon < at:  # "Team: a@x.com" opens a group
            text = text[colon + 1:]
    return "".join(
        segment if quoted else _FOLDING.sub(r"\1", segment) for segment, quoted in _unquoted(text.strip())
    ).strip()


def _entry_address(entry: str) -> str | None:
    """The address one header entry holds, or ``None``. The parser joins words split by spaces
    (``a@exa mple.com`` gives ``a@example.com``), so what it returns must be what the entry writes, less comments
    and folding: a display name or a neighbouring entry never vouches for it."""
    entry = entry.strip()
    if entry.endswith(";"):  # the end of a group
        entry = entry[:-1]
    written = _mailbox_text(entry)
    for _name, bare in getaddresses([entry]):
        if bare and bare == written:
            return _bare_address(bare)
    return None


def mail_addresses(raw: str | Iterable[str] | None) -> list[str]:
    """Every address in ``raw`` in stored form, in order, deduplicated and cut at ``MAIL_RECIPIENTS_STORED_MAX``.

    ``raw`` is a header value (Gmail: ``Name <a@b.com>, c@d.com``), a bare address (Graph's
    ``emailAddress.address``) or a list of either. A list is read as one header, so a list that an older parser
    split inside a quoted display name joins back exactly. Each entry is then parsed on its own: the parser gives
    nothing at all for a header with one malformed entry, so a whole-header parse would lose the good ones.
    Entries that are not addresses are left out."""
    if raw is None:
        return []
    header = raw if isinstance(raw, str) else ", ".join(entry for entry in raw if entry)
    found: list[str] = []
    seen: set[str] = set()
    for entry in split_address_header(unicodedata.normalize("NFC", header)):
        # A legacy DN: the parser would read its "(...)" as a comment and its words as an address.
        if entry.startswith("/"):
            continue
        address = _entry_address(entry)
        if address is None or address in seen:
            continue
        seen.add(address)
        found.append(address)
        if len(found) >= MAIL_RECIPIENTS_STORED_MAX:
            break
    return found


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
