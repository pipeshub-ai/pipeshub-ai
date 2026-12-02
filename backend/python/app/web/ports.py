"""The interfaces web search and fetch are built from. Each failure is raised as a ``WebError``."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, Protocol

from app.web.deadline import Deadline
from app.web.models import Attempt, CallerContext, WebPage, WebResult
from app.web.site_rules import SearchScope

HopCheck = Callable[[str], Awaitable[bool]]
# Whether a rendered page's browser may make one request: ``(url, is_document)``.
RequestRule = Callable[[str, bool], bool]


class Source(Protocol):
    """Anything a fallback chain can try."""

    @property
    def id(self) -> str: ...

    @property
    def cooldown_key(self) -> str:
        """What a failure is remembered under: an engine blocking this server, or one API key."""
        ...


class SearchProvider(Source, Protocol):
    async def search(self, query: str, deadline: Deadline) -> list[WebResult]: ...


class ContentFetcher(Source, Protocol):
    async def fetch(self, url: str, deadline: Deadline, *, allow_hop: HopCheck | None = None) -> WebPage:
        """``allow_hop`` is asked about each redirect target before it is requested."""
        ...


@dataclass(frozen=True)
class AccessRequest:
    action: Literal["search", "fetch"]
    target: str  # the query for a search, the canonical URL for a fetch
    caller: CallerContext


@dataclass(frozen=True)
class AccessDecision:
    allowed: bool
    reason: str = ""  # shown to people when refused
    hint: str = ""  # what the model should do next, when it differs from the default for a refusal
    # Refused by a policy an admin set (not by the address check): the step says so, and a refused
    # redirect is reported as this refusal rather than as the fetch failing.
    policy: bool = False


class WebAccessGate(Protocol):
    """Decides whether a search or a fetch may happen. Asked before every search, every fetch
    and every redirect, and about every search result before it is shown."""

    async def check(self, request: AccessRequest) -> AccessDecision: ...

    async def after_search(self, request: AccessRequest, attempts: tuple[Attempt, ...]) -> None:
        """Told once a search it allowed has run, answered or failed, with the sources it tried.
        Not told of a search stopped before any source was tried."""
        ...


# Optional members a gate may define, read through the functions below; a gate without them gets the
# defaults, which change nothing:
#   search_scope() -> SearchScope       sites to search first or only, and to ask providers to leave out
#   is_approved(url) -> bool            a page from a site the organization marked approved
#   agent_note() -> str                 what the agent is told up front, added to the web tools' descriptions
#   request_rule() -> RequestRule|None  which requests a rendered page's browser may make


def search_scope(gate: object) -> SearchScope:
    scope = getattr(gate, "search_scope", None)
    return scope() if callable(scope) else SearchScope()


def is_approved(gate: object, url: str) -> bool:
    approved = getattr(gate, "is_approved", None)
    return callable(approved) and approved(url) is True


def agent_note(gate: object) -> str:
    note = getattr(gate, "agent_note", None)
    text = note() if callable(note) else ""
    return text if isinstance(text, str) else ""


def request_rule(gate: object) -> RequestRule | None:
    rule = getattr(gate, "request_rule", None)
    return rule() if callable(rule) else None
