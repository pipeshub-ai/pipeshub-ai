from dataclasses import dataclass

from app.utils.html_to_blocks import TextBlock
from app.web.url import display_domain


@dataclass(frozen=True)
class WebResult:
    """One search hit, whichever provider found it."""

    url: str
    title: str
    snippet: str
    source: str  # id of the provider that returned it
    published: str | None = None  # as the provider gave it

    @property
    def domain(self) -> str:
        return display_domain(self.url)


@dataclass(frozen=True)
class WebImage:
    """An image a fetched page shows: its absolute http(s) address, not its bytes."""

    url: str
    alt: str = ""


@dataclass(frozen=True)
class LoadedImage:
    """An image's bytes as a ``data:`` URI, and where they were read (as ``WebPage``'s)."""

    data_uri: str
    hosts: tuple[str, ...] = ()
    addresses: tuple[str, ...] = ()


@dataclass(frozen=True)
class WebPage:
    """The readable text of one fetched page, and the images it shows in reading order."""

    url: str  # after redirects
    title: str
    blocks: tuple[TextBlock, ...]
    fetched_by: str
    images: tuple[WebImage, ...] = ()
    # False when the reader cannot tell where it landed: ``url`` is then no evidence of it.
    landed: bool = True
    # The addresses the page was read from, redirects included; empty when they are not known.
    addresses: tuple[str, ...] = ()
    # The hosts asked on the way, redirects included.
    hosts: tuple[str, ...] = ()


@dataclass(frozen=True)
class CallerContext:
    """Who a web request is made for."""

    org_id: str
    user_id: str
    conversation_id: str | None = None


@dataclass(frozen=True)
class Attempt:
    """One source tried by a fallback chain; ``error_type`` is None when it answered."""

    source: str
    error_type: str | None
    seconds: float
