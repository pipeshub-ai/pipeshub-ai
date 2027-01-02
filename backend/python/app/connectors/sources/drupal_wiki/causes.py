"""What went wrong in a Drupal Wiki sync, in the words of its log lines: the cause, and what to do about it.

A log that reaches support is often only its end, or only its warnings, so those have to be enough.
"""

import re
import time
from dataclasses import dataclass

from app.sources.client.drupal_wiki.drupal_wiki import describe_exception
from app.utils.error_class import OUR_BUGS

_BUGS = "|".join(bug.__name__ for bug in OUR_BUGS)

# The first that fits. Our own database before the wiki: both time out and refuse connections.
_WHAT_TO_DO = tuple((re.compile(pattern, re.IGNORECASE), advice) for pattern, advice in (
    (rf"\b({_BUGS}|IndexError|ValidationError)\b(?!.*\(HTTP \d)",
     "Send this log to PipesHub. This is a mistake in PipesHub, not in the wiki"),
    (r"\bMemoryError|Cannot allocate memory", "Give the PipesHub container more memory"),
    (r"No space left|ENOSPC|persist to disk", "Make room on the disk of the server. It is full"),
    (r"^Could not read the list of (people|spaces) from Drupal Wiki", "See the problem named before this one, it is the reason"),
    (r"has not given one list of attachments", "See the problems with the attachments of single pages, they say why"),
    # Before a sync: its settings, the address, the token
    (r"SecretUnavailable",
     "Put the old SECRET_KEY back, or save the wiki's address and token in the connector again. PipesHub cannot read its own "
     "stored settings with this key"),
    (r"connector configuration for instance|Auth configuration not found|is required for Drupal Wiki",
     "Check that PipesHub's Redis runs, then save the wiki's address and token in the connector again. PipesHub found none"),
    # A loopback address is refused with the switch of the next rule off too, so that advice would not help.
    (r"isn't allowed: it must not point to this server|"
     r"[\"\s](([^\s\"]+\.)?localhost\.?|127(\.\d+){1,3}|::1)\"? (is a private or internal|isn't allowed: it must be a public) address",
     "Enter the wiki's real address. For PipesHub, localhost and 127.0.0.1 are its own container"),
    (r"must be a public address|which this deployment does not allow",
     "Set PIPESHUB_BLOCK_PRIVATE_ADDRESSES to false for the pipeshub-ai service, or use a public address of the wiki. This "
     "PipesHub does not call private ones"),
    (r"plain HTTP request was sent to HTTPS port|requires TLS", "Write https:// in front of the wiki's address"),
    (r"connection test.*HTTP 404", "Use the address of the wiki's start page. There is no Drupal Wiki at this one"),
    (r"does not let this token read the list of people",
     "Check that the whole token is in the connector, 'pat:' included, that it was not revoked and its user is not blocked, "
     "and that this user may see the list of people in the wiki"),
    (r"rejected the personal access token",
     "Create a new token in Drupal Wiki (User settings > API-Token) and save it in the connector. If its user is blocked, "
     "unblock them first"),
    # PipesHub's own stores
    (r"neo4j|arango|psycopg|asyncpg|from the pool|ServiceUnavailable|SessionExpired|\bTransientError",
     "Check PipesHub's own database: its container, memory and disk. It did not answer, the wiki is not the reason"),
    (r"redis|kafka|\bConnectionError: Error \d+|Timeout (reading from|connecting to) |OOM command not allowed",
     "Check PipesHub's Redis or Kafka: its container, memory and disk. It did not answer, the wiki is not the reason"),
    (r"^Could not remove from PipesHub the Drupal Wiki space",
     "Nothing yet, the next sync tries again. An error above says why PipesHub's own database did not do it"),
    # What this wiki does, or its user may see
    (r"^Kept the stored access", "Nothing. The next sync that can read the other space decides it"),
    (r"refused to list the members of the protected spaces",
     "Ask Drupal Wiki's support to allow the GraphQL query RoleMemberManagerData. The wiki refuses it, so PipesHub cannot know "
     "who may read these spaces"),
    (r"read the page structure of (?!the Drupal Wiki space)",
     "Nothing, no page is missing because of it. The wiki refuses the GraphQL query SpaceContentStructure, and only Drupal "
     "Wiki's support can allow it"),
    (r"of the Spaces filter to this token",
     "Make the token's user a member of these spaces, or take them out of the Spaces filter"),
    (r"Drupal Wiki counts \d+ page",
     "Let the token's user read the others too, if they belong in PipesHub. The wiki does not show them to this user"),
    (r"same rows again|again and again",
     "Send this line to Drupal Wiki's support. Asked for the next part of a list, their API sends the same part again"),
    (r"without (an id|its home space|their lists)|no space at all|empty window|without saying whether it is the last",
     "Send this line to Drupal Wiki's support. The answer is not what their API describes"),
    (r"not done after",
     "Look at this page in the wiki. If it does not have tens of thousands of attachments, send this line to Drupal Wiki's "
     "support, because their list of them does not end"),
    # What the wiki answers
    (r"broken JSON|DecodingError",
     "Check the size and time limits of the proxy in front of the wiki. The answer was cut off on its way"),
    (r"something other than data|TooManyRedirects",
     "Open the wiki's address from the PipesHub server. Something else answers there, for example a login page, a maintenance "
     "page or a proxy"),
    (r"HTTP 40[13]\b", "Let the token's user read this in Drupal Wiki, if it belongs in PipesHub"),
    (r"HTTP 404\b", "Nothing, unless it should be there. Then it was deleted, or the token's user cannot see it"),
    (r"HTTP 429\b",
     "Ask the wiki's administrator for a higher limit, or sync less often. The wiki limits how often this token may ask"),
    (r"HTTP 50[234]\b",
     "Ask the wiki's administrator if it lasts. The wiki, or a proxy in front of it, was not available: a restart, maintenance "
     "or overload"),
    (r"HTTP 5\d\d\b",
     "Ask the wiki's administrator to look into the wiki's own log at that time (the times here are those of the PipesHub "
     "container, usually UTC). The wiki itself failed"),
    (r"HTTP 407\b|ProxyError",
     "Check HTTP_PROXY and HTTPS_PROXY of the PipesHub container. The proxy on the way to the wiki refuses PipesHub"),
    (r"HTTP 4\d\d\b", "Send this log to PipesHub. The wiki does not accept what PipesHub asks"),
    # No answer
    (r"certificate has expired", "Renew the wiki's certificate. It has expired"),
    (r"certificate is not yet valid", "Check the clock of the PipesHub server. The wiki's certificate is not valid yet"),
    (r"certificate is not valid for",
     "Use a name the wiki's certificate holds as the wiki's address in the connector. It is for another name"),
    (r"CERTIFICATE_VERIFY_FAILED",
     "Give the pipeshub-ai service a file with the public certificate authorities and the wiki's own one, name it in "
     "SSL_CERT_FILE and start the service again. PipesHub does not trust the wiki's certificate"),
    (r"WRONG_VERSION_NUMBER|RECORD_LAYER_FAILURE",
     "Check http or https and the port in the wiki's address. Nothing speaks https there"),
    (r"\bSSL\b",
     "Check the TLS versions of the wiki's web server, and the proxy in between. The two do not agree on a secure connection"),
    (r"name resolution|Name or service not known|getaddrinfo|nodename nor servname|find a server named|resolve hostname|"
     r"addresses resolved|Looking up .* timed out",
     "Check the wiki's address in the connector, and the DNS of the PipesHub container. It does not find this name"),
    (r"took \d+ s for each answer", "Check the load of the wiki, and the network and proxy in between"),
    (r"(?<!Connect)Timeout|no complete answer",
     "If only this one request hangs, look in the wiki at what it asks for, for example a page with very many attachments. If "
     "many do, check the load of the wiki, and the network and proxy in between"),
    (r"ConnectError|ConnectTimeout|connection attempts failed|disconnected|RemoteProtocolError|ReadError|WriteError|ConnectionRefused",
     "Check that the wiki runs, and the firewall and proxy in between. It cannot be reached or closes the connection"),
))
# One kind of problem can hit hundreds of pages. Their numbers and names are all that differs then.
_WHICH = re.compile(r"\b(page|space|group|user|attachment) \d+|'[^']{1,100}'")
# What a text written for the notice tells the admin to do, which the advice here says better
_OWN_ADVICE = re.compile(r"\. Check that the wiki address points at the wiki itself[^.]*\.?$")


def explained(cause: str) -> str:
    """The cause, and what to do about it where that is known."""
    advice = next((advice for pattern, advice in _WHAT_TO_DO if pattern.search(cause)), None)
    return f"{_OWN_ADVICE.sub('', cause).rstrip('.')}. What to do: {advice}" if advice else cause.rstrip(".")


def whole_reason(error: BaseException | None) -> str:
    """An error with everything that caused it, each text once."""
    links: list[str] = []
    while error is not None and len(links) < 5:
        text = describe_exception(error)
        said = text.partition(": ")[2]
        if not (said and links and links[-1].endswith(said)):
            links.append(text)
        error = error.__cause__
    return "; caused by ".join(links) or "it gave no reason"


@dataclass
class _Kind:
    first: str
    began: str
    last: str
    times: int = 1


class Problems:
    """The problems of one run, each kind of them once: its first case, how many there are, and from when to when."""

    def __init__(self) -> None:
        self._kinds: dict[str, _Kind] = {}

    def add(self, cause: str) -> bool:
        """Whether it is the first of its kind."""
        now = time.strftime("%H:%M:%S")  # as the log's own times
        which = _WHICH.sub(lambda name: name.group(1) or "''", cause)
        if kind := self._kinds.get(which):
            kind.times, kind.last = kind.times + 1, now
            return False
        self._kinds[which] = _Kind(cause, now, now)
        return True

    def lines(self) -> list[str]:
        """The most frequent first."""
        return [
            (f"that came {k.times} times from {k.began} to {k.last}, the first was" if k.times > 1 else f"at {k.began}")
            + f": {explained(k.first)}"
            for k in sorted(self._kinds.values(), key=lambda k: -k.times)
        ]
