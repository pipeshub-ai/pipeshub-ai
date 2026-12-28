"""Keep credentials in URLs out of logs and error messages."""

import re
from bisect import bisect_left
from urllib.parse import (
    parse_qsl,
    unquote,
    urlencode,
    urlparse,
    urlunparse,
)

from app.utils.sensitive_names import CREDENTIAL_WORDS, SENSITIVE_QUERY_PARAMS

REDACTED = "[REDACTED]"
REDACTED_URL = "<redacted-url>"  # what `redact_url` shows for a URL whose host the readings disagree on
_HTTP_SCHEMES = frozenset({"http", "https"})

# Azure SAS (sig), S3 SigV4 / GCS SigV2 (x-amz-signature / signature), GCS V4.
# Kept in step with SIGNED_URL_QUERY_PARAMS in the Node enterprise_search signed-url util.
SIGNATURE_QUERY_PARAMS = frozenset({"sig", "signature", "x-amz-signature", "x-goog-signature"})


def has_signature_query(url: str) -> bool:
    """True when the URL's query or fragment carries a storage-provider signature."""
    if not url:
        return False
    parts = re.split(r"[?#]", url)[1:]
    return any(
        key.lower() in SIGNATURE_QUERY_PARAMS
        for part in parts
        for key, _ in parse_qsl(part, keep_blank_values=True)
    )


# How many layers of URL-inside-a-parameter (or percent-encoding) are opened.
_MAX_NESTING = 3
_TRUNCATED = "[Truncated]"
# The longest URL redacted for a log line; the rest is dropped. Every pass
# below is linear, but there are many of them, and a request line or Referer
# comes from anyone, before authentication.
_MAX_LOGGED_TEXT_LENGTH = 8 * 1024


def _decode_name(key: str) -> str:
    """Parsers split on a raw ``&`` or ``=`` before decoding, so a pair sent as
    ``code%3Dvalue`` arrives as the single name "code=value", and one sent as
    ``code%253Dvalue`` is still ``code%3Dvalue`` after the parser's decode.
    Decoding stops once a raw ``&`` or ``=`` shows, so a ``%26`` inside a
    value stays part of that value when the name is split into pairs."""
    return _decode_layers(key, stop="&=")


def _decode_layers(text: str, stop: str = "") -> str:
    """Percent-decode up to ``_MAX_NESTING`` layers, stopping early once any
    character of ``stop`` shows."""
    for _ in range(_MAX_NESTING):
        if "%" not in text or any(c in text for c in stop):
            break
        decoded = unquote(text)
        if decoded == text:
            break
        text = decoded
    return text


_ESCAPE_RUN = re.compile(r"(?:%[0-9a-fA-F]{2})+")


def _decode_syntax(text: str) -> str:
    """One layer of decoding that never makes a new ``&`` or ``#``. Once a
    text has to be decoded to show its ``?`` and ``=``, an ``%26`` or ``%23``
    at that same layer may sit inside a value (``code%3D4%2F0Aea%26TAIL`` is
    the code ``4/0Aea&TAIL``), so it stays encoded and the parse below reads
    it as part of that value. Run by run, as the Node helper does."""
    return _ESCAPE_RUN.sub(
        lambda run: unquote(run.group()).replace("&", "%26").replace("#", "%23"), text
    )


def _param_name(key: str) -> str:
    return _decode_name(key).split("=", 1)[0]


def _logged_name(key: str) -> str:
    """The name a sensitive parameter is logged under: only its leading word
    characters, so whatever a decode left after them
    (``X-Amz-Signature%3D<sig>`` or ``code\\x00``) is never written out with it."""
    match = re.match(r"[\w.-]+", _param_name(key), re.ASCII)
    return match.group() if match else REDACTED


def _is_ascii_alphanumeric(ch: str) -> bool:
    return "0" <= ch <= "9" or "a" <= ch <= "z" or "A" <= ch <= "Z"


def _trim_non_alphanumeric(text: str) -> str:
    """An index scan rather than ``^[^a-zA-Z0-9]+|[^a-zA-Z0-9]+$``: the
    end-anchored alternative is retried from every offset of a long
    non-alphanumeric run. ASCII only, so ``ſ`` and the Kelvin sign are not
    letters here."""
    start, end = 0, len(text)
    while start < end and not _is_ascii_alphanumeric(text[start]):
        start += 1
    while end > start and not _is_ascii_alphanumeric(text[end - 1]):
        end -= 1
    return text[start:end]


def is_sensitive_query_key(key: str) -> bool:
    """Stray non-alphanumeric bytes around the name (``code%00``, ``code.``,
    ``code ``) do not hide it."""
    name = _trim_non_alphanumeric(_param_name(key))
    if name.lower() in SENSITIVE_QUERY_PARAMS:
        return True
    words = [w for w in re.split(r"[^a-z0-9]+", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name).lower()) if w]
    return any(
        word in CREDENTIAL_WORDS or (word == "api" and words[i + 1 : i + 2] == ["key"])
        for i, word in enumerate(words)
    )


_URL_AUTHORITY_END = frozenset("/?#\\")
_PAIR_SEPARATORS = re.compile(r"[?&;#]")
_IPV6_LITERAL = re.compile(r"\[[^\[\]/?#\s]*\]")  # its colons (and zone id) are not a user:password
_AT = re.compile(r"@|%(?:25)*40", re.IGNORECASE)  # a raw or percent-encoded `@`, as `_ANY_AT` reads it
_SCHEME_SEPARATOR = re.compile(r"^[a-z][a-z0-9+.\-]*://", re.IGNORECASE)


def _userinfo_at_beyond(rest: str, authority_len: int) -> bool:
    """Whether the text after the authority holds an ``@`` that a lenient parser reads as the end of
    the user info (rule 2 of ``redact_url``). Linear: the facts about the text before each ``@`` are
    taken once, and each ``@`` is checked with a binary search."""
    masked = _IPV6_LITERAL.sub(lambda m: " " * len(m.group()), rest)  # same length, no IPv6 colons
    first_colon = masked.find(":")
    authority_has_colon = 0 <= first_colon < authority_len
    first_query = min((i for i in (rest.find("?"), rest.find("#")) if i != -1), default=len(rest))
    separators = [m.start() for m in _PAIR_SEPARATORS.finditer(rest)]
    equals = [m.start() for m in re.finditer("=", rest)]
    for at in _AT.finditer(rest, authority_len):
        i = at.start()
        if i < first_query:  # in the path
            if first_colon == -1 or first_colon > i:
                continue  # `medium.com/@alice`: a name in the path, not a credential
            return True
        if not authority_has_colon:
            sep = separators[bisect_left(separators, i) - 1]
            nxt = bisect_left(equals, sep + 2)
            if nxt < len(equals) and equals[nxt] < i:
                continue  # `?email=a@b.com`: the `@` is inside a value
        return True
    return False


def redact_url(url: str) -> str:
    """Scheme + host[:port] + path only: userinfo, query and fragment can carry tokens.

    One rule decides where the host is. A browser ends the authority (RFC 3986) at the first
    ``/``, ``?``, ``#`` or ``\\``. A lenient parser (curl, requests) reads the last ``@`` of the
    whole remainder as the end of the user info, so a ``/``, ``?`` or ``#`` inside a user name or
    password moves the host. Then:

    1. Authority: the text after ``scheme://`` up to the first ``/ ? # \\``. Its host is what
       follows its last ``@``; the user info before it is dropped.
    2. If a later ``@`` (raw, or percent-encoded as ``%40``) could end the user info, the readings
       disagree about the host: show ``<redacted-url>``. It is not user info only when it is
       a path ``@name`` with no ``:`` before it (outside an IPv6 literal), or it is inside a
       ``name=value`` query pair and the authority has no ``:``. So ``user:pw/x@host``, ``token?x@host``,
       ``host:8080/a@b``, ``user:1234?email=a@host`` and ``a@b.com:80/x@host`` are redacted, and
       ``medium.com/@alice`` and ``host/p?email=a@b.com`` are kept.
    3. A port that is not a number, a ``%`` in the host, or an authority that ``urlparse`` reads
       differently (a ``\\``): show ``<redacted-url>``.
    4. Otherwise show the scheme, the host and port both readings agree on, and the path.
    """
    try:
        parsed = urlparse(url)
    except ValueError:
        return "<unparseable-url>"
    if not parsed.scheme or not parsed.netloc:
        return REDACTED_URL
    opening = _SCHEME_SEPARATOR.match(url)
    if not opening:
        return REDACTED_URL
    rest = url[opening.end() :]
    authority_len = next((i for i, c in enumerate(rest) if c in _URL_AUTHORITY_END), len(rest))
    authority = rest[:authority_len]
    if authority != parsed.netloc or _userinfo_at_beyond(rest, authority_len):
        return REDACTED_URL
    hostinfo = authority.rsplit("@", 1)[-1]
    if hostinfo.startswith("["):  # bracketed IPv6, whose zone id may be encoded
        _, _, port = hostinfo.partition("]")
        if port and not (port.startswith(":") and (port[1:].isdigit() or port == ":")):
            return REDACTED_URL
    else:
        try:
            parsed.port  # noqa: B018 - raises ValueError for a port that is not a number
        except ValueError:
            return REDACTED_URL
        if "%" in hostinfo.partition(":")[0]:
            return REDACTED_URL
    return urlunparse((parsed.scheme, hostinfo, parsed.path or "", "", "", ""))


# What ends an address inside a path, raw or percent-encoded. A quote inside a name (`o'brien`) or before the @ does not.
_PATH_TOKEN_END = re.compile(
    r"""([/"(),;:]|%2[289C]|%3[AB]|(?<![A-Za-z0-9])(?:'|%27)|(?:'|%27)(?![A-Za-z0-9@]|%(?:25)*40))""", re.IGNORECASE
)
_ENCODED_SLASH = re.compile(r"(%(?:25)*2F)", re.IGNORECASE)
_AT_SIGN = re.compile(r"@|%(?:25)*40")  # raw, or percent-encoded once or more
_ENCODED_DOT = re.compile(r"%(?:25)*2E", re.IGNORECASE)


def _holds_email(token: str) -> bool:
    before, *after = _AT_SIGN.split(_ENCODED_DOT.sub(".", token))
    # A domain has a dot and no number as its last label, so `@alice` and `package@1.2.3` are no address.
    names = [part.rstrip(".").rpartition(".") for part in after]
    return any(bool(domain and last and not last[0].isdigit()) for domain, _, last in names) and bool(before or len(after) > 1)


def _mask_addresses(token: str) -> str:
    """The name of an address may hold an encoded slash, so what stands before one is masked with it; a slash after the
    address ends it."""
    if not _AT_SIGN.search(token):
        return token
    pieces = _ENCODED_SLASH.split(token)  # text at even places, the slashes between
    shown: list[str] = []
    start = 0
    for i in range(0, len(pieces), 2):
        if _holds_email(pieces[i]):
            shown += [REDACTED, *pieces[i + 1:i + 2]]
            start = i + 2
    return "".join(shown + pieces[start:])


def redact_url_for_request_log(url: str) -> str:
    """``redact_url`` with each email address in the path masked too, for the log line of a request: Microsoft Graph and
    Google name a mailbox or a calendar by its address there. Not part of ``redact_url``, whose result is also shown to
    the person who entered the URL. Linear in the length of the URL."""
    shown = redact_url(url)
    scheme, separator, rest = shown.partition("://")
    host, slash, path = rest.partition("/")
    if not _AT_SIGN.search(path):
        return shown
    masked = "".join(_mask_addresses(token) for token in _PATH_TOKEN_END.split(path))
    return f"{scheme}{separator}{host}{slash}{masked}"


def is_ambiguous_url(url: str) -> bool:
    """True when *url* has an authority whose host the parsers disagree on (``redact_url`` shows
    ``<redacted-url>`` for it), so a pass that keeps part of the URL cannot tell what is a password."""
    try:
        has_authority = bool(urlparse(url).netloc)
    except ValueError:
        return True  # a bracket or other syntax the parser rejects: treat the whole URL as ambiguous
    return has_authority and redact_url(url) == REDACTED_URL


# Encoded `=`, `?`, `#`, `&`, `@`, `://`, or a further layer of encoding (`%25`).
_ENCODED_URL_SYNTAX = re.compile(r"%(3d|3f|23|26|40|25)|%3a%2f%2f", re.IGNORECASE)

_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*://", re.IGNORECASE)
# Where a URL that can carry `user:password@` starts: `scheme://`, a
# protocol-relative `//`, or `scheme:` written without the `//`.
_USERINFO_START = re.compile(r"^(?:[a-z][a-z0-9+.-]*:)?//|^[a-z][a-z0-9+.-]*:", re.IGNORECASE)
_USERINFO_COLON = re.compile(r":|%(?:25)*3a", re.IGNORECASE)
# A user name never holds the end of an authority, raw or encoded. It may
# hold an `@` (`alice@example.com:pw@host`) or whitespace (`John Doe:pw@host`).
_NOT_A_USER = re.compile(r"[/?#\[\]]|%(?:25)*(?:2f|3f|23)", re.IGNORECASE)
# `host:8080/…` is a port, not a password: one or more digits, then a raw `/`,
# `?`, `#`, `,` (several hosts), whitespace or the end, and no `@` raw or
# encoded before the query, fragment or end. Past that `?` or `#`, each `&`,
# `;`, `?` or `#` segment that holds an `@` must have an `=` before it: in a
# query an `@` sits inside a pair (`?page=1&email=a@b.com`), while a userinfo
# `@` does not (`app:1234?page=1&secret@host`).
_QUERY_SEGMENT = r"(?:(?!%(?:25)*40)[^@=&;?#])*(?:=[^&;?#]*)?"
_PORT = (
    r"\d+(?=[/?#,\s]|$)(?:(?!%(?:25)*40)[^?#@])*"
    rf"(?:$|[?#]{_QUERY_SEGMENT}(?:[&;?#]{_QUERY_SEGMENT})*$)"
)
_ANY_AT = re.compile(r"@|%(?:25)*40", re.IGNORECASE)
# Query or fragment syntax, raw or encoded, inside what is read as a password.
_QUERY_MARK = re.compile(r"[?#;&]|%(?:25)*(?:3f|23|3b|26)", re.IGNORECASE)


def _split_password_url(url: str) -> tuple[str, str, str] | None:
    """Split a URL that carries a password into (the text before it, the user
    name, what follows it: ``@host…`` or ``?…``), or return None when there is
    none. Kept deliberately simple, since every finer rule has missed an
    encoding; it matches the Node helper:

    - The user name runs to the first ``:`` and holds no ``/``, ``?`` or
      ``#``; it may hold an ``@`` or whitespace.
    - If a port follows that ``:`` (see ``_PORT``), it is not a password.
    - Otherwise everything up to the last ``@`` in the rest of the text is
      the password, whatever it holds (``/``, ``?``, ``#``, spaces, a further
      ``@``, raw or encoded). Nothing is decoded, so the text after that
      ``@`` stays exactly as written.
    - The host after it is kept only when that ``@`` is the only one and no
      query or fragment syntax comes before it. Otherwise either reading
      could put part of a secret there, so the host is replaced too.
    - A ``//`` URL with no ``@`` at all (``https://user:pw?x=1``) has the text
      after the ``:`` replaced up to its query.

    This over-reads ``http://h:abc/x`` or ``https://u:p@h/a@b`` and loses some
    of them to the redaction, which costs readability and never a secret."""
    start = _USERINFO_START.match(url)
    if not start:
        return None
    after = url[start.end():]
    colon = _USERINFO_COLON.search(after)
    if not colon:
        return None
    user = after[: colon.start()]
    if _NOT_A_USER.search(user):
        return None
    rest = after[colon.end():]
    if re.match(_PORT, rest, re.IGNORECASE):
        return None
    ats = list(_ANY_AT.finditer(rest))
    if not ats:
        if not start.group().endswith("//"):
            return None
        query = re.search(r"[?#]|%(?:25)*(?:3f|23)", rest, re.IGNORECASE)
        return start.group(), user, rest[query.start() :] if query else ""
    last = ats[-1]
    settled = len(ats) == 1 and not _QUERY_MARK.search(rest[: last.start()])
    return start.group(), user, "@" + (rest[last.end() :] if settled else REDACTED)


def _redact_userinfo(url: str) -> str:
    """Replace the password of a ``scheme://user:password@host`` URL, for any
    scheme, keeping the user name and host readable as the Node helper does.
    Done on the text, since ``urlparse`` reads a ``/`` in a password as the
    start of the path."""
    parts = _split_password_url(url)
    if parts is None:
        return url
    start, user, rest = parts
    return f"{start}{user}:REDACTED{rest}"


def _redact_name(key: str, depth: int) -> str:
    """A name that decodes to more than one pair (``page%3D1%26code%3D<code>``
    is the single name "page=1&code=<code>") is logged with those pairs
    redacted. Returns the name unchanged when nothing in it was secret."""
    name = _decode_name(key)
    if depth > _MAX_NESTING or not re.search(r"[=&]", name):
        return key
    # Split on the raw separators only. Each value stays encoded, so a `%26`
    # inside a nested code is still part of that code when the value is
    # itself parsed as a URL or query. Every `&` here was decoded, though, so
    # one may have been inside the secret just redacted: nothing after a
    # redacted pair is kept.
    out = []
    for pair in name.split("&"):
        pair_key, eq, value = pair.partition("=")
        if is_sensitive_query_key(pair_key):
            out.append(f"{_logged_name(pair_key)}={REDACTED}")
            return "&".join(out)
        key_out = _redact_name(pair_key, depth + 1)
        value_out = _redact_embedded(value, depth + 1) if eq else value
        if key_out == pair_key and value_out == value:
            out.append(pair)
            continue
        out.append(f"{key_out}={value_out}" if eq else key_out)
        return "&".join(out)
    return key


def _redact_pairs(segment: str, depth: int, *, trusted: bool) -> str:
    """``trusted`` says whether the ``&`` separators of ``segment`` were
    written as raw ``&`` in the logged URL. In text that had to be decoded
    first, an ``&`` may have been an ``%26`` inside the secret just redacted,
    so nothing after a redacted pair is kept."""
    pairs = parse_qsl(segment, keep_blank_values=True)
    changed = False
    out = []
    for key, value in pairs:
        if is_sensitive_query_key(key):
            out.append((_logged_name(key), REDACTED))
        else:
            name = _redact_name(key, depth)
            inner = _redact_embedded(value, depth + 1)
            out.append((name, inner))
            if name == key and inner == value:
                continue
        changed = True
        if not trusted:
            break
    return urlencode(out, safe="[]") if changed else segment


def _redact_embedded(value: str, depth: int, *, trusted: bool = False) -> str:
    """A parameter value can itself be a URL or query string (``returnTo``,
    ``redirect_uri``), possibly encoded once more than the outer URL."""
    if depth > _MAX_NESTING or not value:
        return value
    if "?" in value or "#" in value:
        return _redact_segments(value, depth, trusted=trusted)
    # A decoded `scheme://user:password@host` may have no query of its own.
    text = _redact_userinfo(value)
    if text != value and ("?" in text or "#" in text):
        return _redact_segments(text, depth, trusted=trusted)
    if "=" in text:
        return _redact_pairs(text, depth, trusted=trusted)
    if _ENCODED_URL_SYNTAX.search(text):
        # No new `&` or `#` is made, so the separators keep the trust they had.
        decoded = _decode_syntax(text)
        if decoded != text:
            inner = _redact_embedded(decoded, depth + 1, trusted=trusted)
            if inner != decoded:
                return inner
    return text


# Path, query and fragment, split as a URL parser does: the query runs from
# the first `?` to the first `#`, so a `?` inside a value stays in it.
_URL_PARTS = re.compile(r"([^?#]*)(?:\?([^#]*))?(?:#(.*))?", re.DOTALL)


def _redact_segments(url: str, depth: int, *, trusted: bool) -> str:
    url = _redact_userinfo(url)
    match = _URL_PARTS.fullmatch(url)
    path, query, fragment = match.groups() if match else (url, None, None)
    if query is None and fragment is None:
        # A whole URL logged percent-encoded hides its `?` as `%3F`.
        return _redact_embedded(url, depth, trusted=trusted) if depth == 0 else url
    try:
        redacted_query = _redact_pairs(query, depth, trusted=trusted) if query is not None else None
    except ValueError:
        return path
    if fragment is not None:
        if redacted_query != query and not trusted:
            # A decoded `#` may have been inside the secret just redacted.
            fragment = None
        else:
            # uvicorn's h11 protocol keeps a literal `#token=...` in the path.
            fragment = _redact_embedded(fragment, depth + 1, trusted=trusted)
    out = path
    if redacted_query is not None:
        out += f"?{redacted_query}"
    if fragment is not None:
        out += f"#{fragment}"
    return out


def redact_sensitive_query_params(url: str) -> str:
    """Replace the values of credential-bearing query params, keeping the path
    and the rest of the query so access logs stay useful.

    Every segment after a raw ``?`` or ``#`` is treated as query pairs: uvicorn's
    h11 protocol splits the request target only at ``?``, so a literal
    ``#token=...`` sent by a client reaches the access log unparsed. URLs
    nested in parameter values are redacted the same way, a bounded number of
    layers deep, as are the password of a ``user:password@`` URL and pairs
    hidden in a percent-encoded parameter name.
    """
    if not url:
        return url
    if len(url) <= _MAX_LOGGED_TEXT_LENGTH:
        return _redact_whole_url(url)
    # The cut is moved back to a separator, since it could fall inside a
    # secret. A name always comes before its value, so what is kept reads as
    # it did in the whole URL, with one exception: a password runs to the
    # last `@`, so once a dropped `@` could end one, no reading of the kept
    # text can be trusted and none of it is logged.
    end = _MAX_LOGGED_TEXT_LENGTH
    while end > 0 and url[end - 1] not in _CUT_AFTER:
        end -= 1
    if _ANY_AT.search(url, end):
        return f"{REDACTED}{_TRUNCATED}"
    return f"{_redact_whole_url(url[:end])}{_TRUNCATED}"


# Where a URL cut for the log may end: after a raw separator, so that no name
# or value is kept in part.
_CUT_AFTER = frozenset("/?#&;=:@")


def _redact_whole_url(url: str) -> str:
    # The logged text itself: its raw `&` and `#` are real separators.
    redacted = _redact_segments(url, 0, trusted=True)
    return _redact_wholly(url) if _has_residual_secret(redacted) else redacted


# The safety net below the structural pass. However a URL was encoded, a
# secret only matters if some decoding of the logged text shows it as a
# sensitive `name=value` or a `user:password@` URL. So the output is decoded
# layer by layer, and if any layer still shows one, the text is replaced
# wholesale instead of trusting the parse that missed it.
_MAX_SCAN_LAYERS = 10
# The pieces `_shows_password_url` reads a head and a port with, as written in
# `_PORT` and in the regex that function replaces.
_NOT_SCHEME_CHAR = re.compile(r"[^a-z0-9+.-]", re.IGNORECASE)
_SCHEME_CHAR = re.compile(r"[a-z0-9+.-]", re.IGNORECASE)
_SCHEME_START = re.compile(r"[a-z]", re.IGNORECASE)
_AUTHORITY_END = frozenset("/?#:[]")
_REDACTED_AT = re.compile(r"REDACTED@", re.IGNORECASE)
_PORT_DIGITS = re.compile(r"\d+(?=[/?#,\s]|$)", re.IGNORECASE)
_PORT_END = re.compile(r"[?#@]|%(?:25)*40", re.IGNORECASE)
_QUERY_SEPARATOR = re.compile(r"[&;?#]")
_WHOLE_QUERY_SEGMENT = re.compile(_QUERY_SEGMENT, re.IGNORECASE)


def _shows_password_url(text: str) -> bool:
    r"""The shapes `_split_password_url` reads, anywhere in the text: a user
    name (which may hold an `@` or whitespace) after `//`, or a
    `scheme:user:` with no `//`, then a `:` followed by neither a port nor
    `REDACTED@`, and an `@` somewhere after it, past any spaces. A
    `user:REDACTED` with an `@` still to come is caught too: the redaction
    stopped short of the real end of the password.

    This is the regex
      (?:^|[^a-z0-9+.-])(?:[a-z][a-z0-9+.-]*:)?//[^/?#:\[\]]*:
      | (?:^|[^a-z0-9+.-])[a-z][a-z0-9+.-]*:[^/?#:\[\]]+:
    each followed by (?!REDACTED@)(?!_PORT)[^@]*@, read in one pass, as the
    Node helper does. As a regex, every head re-ran the port check to the end
    of the text, which took seconds on 16 KiB of `,//a:1`. Here the port check
    reuses what it found: the first `?`, `#` or `@` after a head, and the last
    query segment no port accepts."""
    last_at = text.rfind("@")
    if last_at == -1:
        return False

    separators = [m.start() for m in _QUERY_SEPARATOR.finditer(text)]
    last_bad_segment = -1
    for k, at in enumerate(separators):
        end = separators[k + 1] if k + 1 < len(separators) else len(text)
        if not _WHOLE_QUERY_SEGMENT.fullmatch(text, at + 1, end):
            last_bad_segment = at
    port_end = -1

    def is_port(at: int) -> bool:
        nonlocal port_end
        if not _PORT_DIGITS.match(text, at):
            return False
        if port_end < at:
            found = _PORT_END.search(text, at)
            port_end = found.start() if found else len(text)
        return port_end == len(text) or (text[port_end] in "?#" and port_end > last_bad_segment)

    # The last of `/?#:[]` seen, and whether a head may end at the next `:`
    # with what follows it as the user name: `//` there, or a `scheme:`.
    authority_end = -1
    after_slashes = after_scheme = False
    scheme_run = -1
    for i in range(last_at):
        ch = text[i]
        if (
            ch == ":"
            and (after_slashes or (after_scheme and authority_end < i - 1))
            and not _REDACTED_AT.match(text, i + 1)
            and not is_port(i + 1)
        ):
            return True
        if ch in _AUTHORITY_END:
            after_slashes = (
                ch == "/"
                and i >= 1
                and text[i - 1] == "/"
                and (i == 1 or bool(_NOT_SCHEME_CHAR.match(text[i - 2])))
            )
            after_scheme = ch == ":" and scheme_run != -1 and bool(_SCHEME_START.match(text[scheme_run]))
            authority_end = i
        if not _SCHEME_CHAR.match(ch):
            scheme_run = -1
        elif scheme_run == -1:
            scheme_run = i
    return False


_REDACTED_VALUES = frozenset({"", REDACTED, "REDACTED", "%5BREDACTED%5D", "%5bredacted%5d"})


_ENDS_IN_MARKER = re.compile(r"(?:^|[^a-zA-Z0-9])\[?REDACTED\]?$")
# The same, when the value starts with a separator (`[REDACTED]=?<code>`): a
# marker followed by `=` and anything but an empty value or another marker.
_MARKER_THEN_VALUE = re.compile(r"(?:^|[^a-zA-Z0-9])\[?REDACTED\]?=(?!=*(?:$|[&#;])|\[REDACTED\]|REDACTED\b)")


def _shows_secret_pair(layer: str) -> bool:
    """Every ``name=`` in a segment counts, not just the first: in
    ``returnTo=code=<code>`` or ``code=[REDACTED]=<code>`` the secret follows a
    later ``=``. A value runs to the next ``?``, ``&``, ``#`` or ``;``;
    whitespace does not end it, so ``code =<code>`` is still one pair. A name
    that ends in a redaction marker also counts: the marker may have
    replaced the sensitive name itself (``//u:p@[REDACTED]=<code>``, where
    the host held ``…?code``)."""
    if _MARKER_THEN_VALUE.search(layer):
        return True
    for segment in re.split(r"[?&#;]", layer):
        parts = segment.split("=")
        for k in range(len(parts) - 1):
            name = parts[k]
            if not name or not (is_sensitive_query_key(name) or _ENDS_IN_MARKER.search(name)):
                continue
            # Joined only for a sensitive name, as the Node helper does: joining
            # the rest for every name is quadratic in a long run of `=`.
            # Parsers add a trailing `=` to a bare name, so `[REDACTED]=` is clean.
            if "=".join(parts[k + 1 :]).rstrip("=") not in _REDACTED_VALUES:
                return True
    return False


def _has_residual_secret(text: str) -> bool:
    layer = text
    for _ in range(_MAX_SCAN_LAYERS):
        # Every password shape ends at an `@`, so only the text up to the
        # last one is scanned; that keeps long text with none (or none late)
        # cheap.
        last_at = layer.rfind("@")
        if last_at != -1 and _shows_password_url(layer[: last_at + 1]):
            return True
        if _shows_secret_pair(layer):
            return True
        decoded = unquote(layer)
        if decoded == layer:
            return False
        layer = decoded
    return False


# Where the kept part of a fallback ends: any query or fragment, an encoded
# character, and every separator the scan above splits pairs on.
_KEPT_TEXT_END = re.compile(r"[?#%;&=\s]")


def _redact_wholly(url: str) -> str:
    """The fallback when the parse missed a secret: keep the scheme and host
    of an absolute URL, or the path of a relative one, and replace the rest.
    If even that kept part shows a secret, nothing is kept."""
    scheme = _SCHEME.match(url)
    parts = _split_password_url(url)
    kept = REDACTED
    if parts:
        # The host is what follows the password, if anything was kept there.
        start, _, rest = parts
        host = re.split(r"[/?#%;&=\s]", rest[1:], maxsplit=1)[0] if rest.startswith("@") else ""
        kept = f"{start}{host}/{REDACTED}"
    elif scheme:
        # The authority after any raw `user@`. It ends at the first encoded
        # character, so an encoded `@` further on is never read as a boundary.
        # The port is left out too: when no password could be split off, what
        # follows the `:` may still be the start of one.
        authority = re.split(r"[/?#%;&=\s]", url[scheme.end():], maxsplit=1)[0]
        host = re.match(r"\[[^\]]*\]|[^:]*", authority.split("@")[-1])
        kept = f"{scheme.group()}{host.group() if host else ''}/{REDACTED}"
    elif url.startswith("/"):
        kept = f"{_KEPT_TEXT_END.split(url, maxsplit=1)[0]}?{REDACTED}"
    return REDACTED if _has_residual_secret(kept) else kept


_SENTENCE_PUNCTUATION = frozenset(".,;:!?")
_QUOTES = frozenset("'\"")
_CLOSERS = {"]": "[", ")": "(", "}": "{", ">": "<"}
_SCHEME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+.-")
_MAX_SCHEME_LENGTH = 32


def url_end(url: str) -> int:
    """Where *url* ends once trailing quotes, sentence punctuation and closers with no opener in it
    are cut. One pass from the end, with the bracket counts taken once, so it is linear."""
    opened = {c: url.count(c) for c in _CLOSERS.values()}
    closed = {c: url.count(c) for c in _CLOSERS}
    end = len(url)
    while end:
        c = url[end - 1]
        if c in _SENTENCE_PUNCTUATION or c in _QUOTES:
            end -= 1
        elif c in _CLOSERS and closed[c] > opened[_CLOSERS[c]]:
            closed[c] -= 1
            end -= 1
        else:
            break
    return end


def _find(text: str, needle: str, start: int) -> int:
    """``text.find(needle, start)``. The one place the span scan searches, so a test can count it."""
    return text.find(needle, start)


def url_spans(text: str, schemes: frozenset[str] | None = None) -> list[tuple[int, int]]:
    """``(start, end)`` of the URL in each whitespace-separated word of *text*, in order.

    A URL runs from its scheme to the end of the word, less trailing quotes, punctuation and closers
    that no opener in it balances (``url_end``). Nothing inside the word ends it, so a quote, a ``)`` or
    a ``](`` in a password or token stays part of the URL and is redacted with it. With *schemes* (lower
    case) only those count, and one glued to other letters (``see:http://``) is still found. Linear."""
    spans: list[tuple[int, int]] = []
    for word_match in re.finditer(r"\S+", text):
        word, base, pos = word_match.group(), word_match.start(), 0
        while (sep := _find(word, "://", pos)) != -1:
            start = sep
            while start > max(pos, sep - _MAX_SCHEME_LENGTH) and word[start - 1] in _SCHEME_CHARS:
                start -= 1
            pos = sep + 3
            if schemes is not None:
                scheme = word[start:sep].lower()
                start = next((sep - len(k) for k in sorted(schemes, key=len, reverse=True) if scheme.endswith(k)), -1)
                if start < 0:
                    continue
            end = start + url_end(word[start:])
            if end > sep:
                spans.append((base + start, base + end))
            break
    return spans


def _redact_spans(text: str, schemes: frozenset[str] | None = None) -> str:
    out, last = [], 0
    for start, end in url_spans(text, schemes):
        url = text[start:end]
        shown = redact_url(url)
        scheme_end = url.find("://")
        if shown.lower().startswith(url[:scheme_end].lower() + "://"):
            shown = url[:scheme_end] + shown[scheme_end:]  # keep the scheme as written
        out.append(text[last:start])
        out.append(shown)
        last = end
    out.append(text[last:])
    return "".join(out)


def redact_urls_in_text(text: str) -> str:
    """`text` with every http(s) URL in it reduced as `redact_url` does."""
    return _redact_spans(text, _HTTP_SCHEMES)
