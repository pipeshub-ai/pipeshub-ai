"""The extension point of the Knowledge Hub listing: one more set of request parameters that narrow a listing.

An edition that adds such parameters supplies a ``KnowledgeHubListing`` through ``edition_services.knowledge_hub_listing``.
The build ships ``NO_LISTING``, whose every member does nothing, so a listing without the hook is exactly what it was.

How a request meets the hook:

* ``canonical(params)`` turns the request's extra parameters into one text, ``ext`` (None when the request sent none).
  ``ext`` is the only thing a cursor carries about the hook; what ``prepare(ext)`` builds from it, the *scope*, is held in
  memory for the request, reached only through ``scope(...)``, and never enters a cursor, a filter or a log.
* The router resolves ``ext`` once (the request's, else the cursor's), calls ``prepare(ext)`` once, and runs every read of
  the request inside ``boundary()`` and ``scope(prepared)``.
* ``active`` says whether this request carries an ``ext``. An inactive listing changes nothing: no deadline, no forced
  search, no cursor key.
* ``unavailable()`` is the one answer for every failure of an active listing, so a failure says nothing about its cause.
"""

import contextlib
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from typing import Any, Protocol, runtime_checkable

from fastapi import HTTPException, status

#: How long a cursor that carries an ``ext`` may be used, in seconds.
EXT_CURSOR_MAX_AGE = 900

#: The one detail every failure of an active listing answers with.
LISTING_UNAVAILABLE_DETAIL = "The listing is not available right now. Please try again in a few seconds."


def listing_unavailable() -> HTTPException:
    """The constant 503 of an active listing: no cause, count, id or exception text."""
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=LISTING_UNAVAILABLE_DETAIL,
        headers={"Retry-After": "5"},
    )


@runtime_checkable
class KnowledgeHubListing(Protocol):
    """What an edition's listing hook provides. See the module text."""

    #: True when this request carries an ``ext`` (its own or its cursor's).
    active: bool

    def canonical(self, params: Mapping[str, str]) -> str | None:
        """The request's extra parameters as one ``ext`` text; None when it sent none. Pure: no I/O.
        Raises ``HTTPException`` 400 for a malformed value, without echoing it."""
        ...

    async def prepare(self, ext: str) -> object:
        """What ``ext`` admits, built once per request. Raises ``HTTPException`` 400 for an ``ext`` the viewer may not use."""
        ...

    def boundary(self) -> contextlib.AbstractContextManager[None]:
        """A context every read of the request runs inside (a read budget)."""
        ...

    def scope(self, prepared: object) -> contextlib.AbstractAsyncContextManager[None]:
        """Makes ``prepared`` the scope of the reads made inside it."""
        ...

    def deadline_seconds(self) -> float | None:
        """The length of the request deadline while active; read only when ``active``."""
        ...

    async def admits(self, items: Sequence[Any]) -> frozenset[str]:
        """The ids among the listing's own rows (below-app named nodes) that pass the scope. Read only when ``active``."""
        ...

    def unavailable(self) -> HTTPException:
        """The one answer for every failure while active."""
        ...


class _NoListing:
    """The listing of a build with no hook: every member does nothing."""

    active = False

    def canonical(self, params: Mapping[str, str]) -> None:
        return None

    async def prepare(self, ext: str) -> None:
        return None

    @contextlib.contextmanager
    def boundary(self) -> Iterator[None]:
        yield

    @contextlib.asynccontextmanager
    async def scope(self, prepared: object) -> AsyncIterator[None]:
        yield

    def deadline_seconds(self) -> None:
        return None

    async def admits(self, items: Sequence[Any]) -> frozenset[str]:
        return frozenset()

    def unavailable(self) -> HTTPException:
        return listing_unavailable()


NO_LISTING: KnowledgeHubListing = _NoListing()
