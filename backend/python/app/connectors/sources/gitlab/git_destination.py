"""Where git may connect: the address rule the connector's REST client holds (``AddressGuardAdapter``), applied to git.

The GitLab address is one a person typed, so git must not reach what the REST client refuses (loopback, link-local, cloud metadata,
private addresses when the deployment blocks them, and anything but public addresses for a connector whose client asks for that). The
host is resolved here, off the event loop, and every address must pass the client's rule; git is then told to connect only to those
addresses (``http.curloptResolve``), so a second lookup by git cannot move it. Redirects and proxies are already off for every git
command of the cache (``git_cli.HARDENED_BASE``). A host that is refused or does not resolve is not reached through git at all: the
caller serves the project from the API, whose client checks each request itself.
"""

from __future__ import annotations

import asyncio
import ipaddress
import time
from typing import TYPE_CHECKING, Any, Final

from app.agents.mcp.url_guard import _RESOLVE_TTL_SECONDS
from app.utils.url_fetcher import (
    FetchError,
    UnresolvableHostError,
    private_addresses_blocked,
    resolve_public_http_target,
)

if TYPE_CHECKING:
    from collections.abc import Callable

REFUSED: Final = "address_refused"
UNRESOLVED: Final = "address_unresolved"
UNCHECKED: Final = "address_unchecked"


class GitDestinationRefused(Exception):
    """Git may not connect to the GitLab address now; ``cause`` is one of ``REFUSED``, ``UNRESOLVED``, ``UNCHECKED``."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


def client_rule(connector: Any) -> bool | None:  # noqa: ANN401
    """The REST client's ``allow_private``: False holds it to public addresses, None is the deployment's rule."""
    for value in (getattr(getattr(connector, "external_client", None), "allow_private", None),
                  getattr(getattr(connector, "data_source", None), "_allow_private", None)):
        if isinstance(value, bool):
            return value
    return None


def resolve_entries(url: str, *, allow_private: bool | None) -> tuple[str, ...]:
    """The ``http.curloptResolve`` entries that pin ``url``'s host to its checked addresses. Blocking: it looks the name up."""
    allow = not private_addresses_blocked() if allow_private is None else allow_private
    try:
        target = resolve_public_http_target(url, block_non_global=not allow, allow_private=allow)
    except UnresolvableHostError as e:
        raise GitDestinationRefused(UNRESOLVED) from e
    except (FetchError, ValueError) as e:  # ValueError: a URL urlsplit refuses (an unclosed IPv6 bracket)
        raise GitDestinationRefused(REFUSED) from e
    try:
        ipaddress.ip_address(target.host.strip("[]"))
    except ValueError:
        pass
    else:
        return ()  # an address literal is not looked up: it was checked as it is
    addresses = ",".join(f"[{a}]" if a.version == 6 else str(a) for a in target.addresses)
    return (f"{target.host}:{target.port}:{addresses}",)


class GitDestination:
    """The checked addresses of the GitLab host for git, kept for a short time (as the REST client keeps its pins)."""

    def __init__(self, base: Callable[[], str], allow_private: Callable[[], bool | None]) -> None:
        self._base, self._allow_private = base, allow_private
        self._checked: tuple[str, float, tuple[str, ...]] | None = None

    async def check(self) -> tuple[str, ...]:
        """Resolve and check the host (again once the kept answer is old). Raises ``GitDestinationRefused``."""
        base = self._base()
        kept = self._checked
        if kept is not None and kept[0] == base and time.monotonic() - kept[1] < _RESOLVE_TTL_SECONDS:
            return kept[2]
        self._checked = None
        entries = await asyncio.to_thread(resolve_entries, base, allow_private=self._allow_private())
        self._checked = (base, time.monotonic(), entries)
        return entries

    def pinned(self) -> tuple[str, ...]:
        """The entries of the last check, for a git command started after it. An address checked a while ago is still one that passed;
        at worst it no longer answers. Raises ``GitDestinationRefused`` when nothing was checked for this host."""
        kept = self._checked
        if kept is None or kept[0] != self._base():
            raise GitDestinationRefused(UNCHECKED)
        return kept[2]
