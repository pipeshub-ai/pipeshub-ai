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
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from fastapi import HTTPException, status

if TYPE_CHECKING:
    from app.modules.retrieval.selection_scope import NamedNode

#: How long a cursor that carries an ``ext`` may be used, in seconds.
EXT_CURSOR_MAX_AGE = 900

#: The most apps a listing may put before its other rows (``KnowledgeHubListing.app_ids``); the listing returns at most one more, which says "cut".
LEADING_APPS_MAX = 500

#: The one detail every failure of an active listing answers with.
LISTING_UNAVAILABLE_DETAIL = "The listing is not available right now. Please try again in a few seconds."


def listing_unavailable() -> HTTPException:
    """The constant 503 of an active listing: no cause, count, id or exception text."""
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=LISTING_UNAVAILABLE_DETAIL,
        headers={"Retry-After": "5"},
    )


@dataclass(frozen=True)
class RootGate:
    """Who the viewer is for a root listing, as ``KnowledgeHubService.root_gate`` and ``flatten_gate`` settle it.

    ``access`` holds ``gated_app_ids`` (hidden and excluded apps and the connection limit already taken out), and ``grantee_ids``
    (plus ``by_connector`` once ``v3`` is True). ``narrowed`` is the sorted ``connector_ids`` the root listing was narrowed to by a
    connection limit, None when it was not.
    """

    user_key: str
    access: dict[str, Any]
    excluded: frozenset[str]
    within: frozenset[str] | None
    limit_apps: list[str] | None
    narrowed: list[str] | None
    #: True when ``access`` is the fresh ``get_knowledge_hub_access_v3`` answer (it holds ``by_connector``).
    v3: bool = False


@dataclass(frozen=True)
class NamedSet:
    """What ``named_nodes`` answers: the nodes the listing is made of (None when it is not read from them), and whether the
    request must then be read without the 422 that a listing too wide to scan answers."""

    nodes: "list[NamedNode] | None" = None
    no_422: bool = False
    #: Settles the arrow (``hasChildren``) of the rows of ONE page, by their ids, after the page was cut (filters, order and offset applied): an answer for the ids it knows, the row's own
    #: rule for the rest. It raises ``NamedFallback`` when it cannot answer in time, and the request is then read the way a listing that cannot be named is read.
    arrows: "Callable[[list[str]], Awaitable[dict[str, bool]]] | None" = field(default=None, compare=False)
    #: The listing fields of the rows of ONE page that the node's own document does not carry (the connector, size and extension, the parent the row is listed under...), by row id, built
    #: the way the provider builds its rows. Asked for the rows of ONE page, after the page was cut, unless the request filters or sorts by a value only it supplies (the size, the connector): then it is asked for every named id
    #: (at most ``NAMED_MAX``) before the cut. It raises ``NamedFallback`` the same way.
    fields: "Callable[[list[str]], Awaitable[dict[str, Mapping[str, Any]]]] | None" = field(default=None, compare=False)
    #: Whether the ``record_types`` filter of the store this listing reads holds a folder whose record type matches (the rows of the PostgreSQL listing: any record) or only the rows that are records
    #: (Neo4j and ArangoDB: ``nodeType = 'record'``). A listing names the store's own rule; the default is the one every listing had.
    record_types_hold_folders: bool = field(default=True, compare=False)


class NamedFallback(Exception):
    """A listing that named its nodes cannot finish the page (its arrows ran out of time): the request is read from the provider's own pages instead."""


NO_NAMED = NamedSet(None, False)

#: Reads the root gate of the request (once, when asked). The router passes it to ``named_nodes``; an answer of None means the
#: viewer is unknown.
GateReader = Callable[[], Awaitable["RootGate | None"]]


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
        """The ids among the rows that pass the scope. Read only when ``active``."""
        ...

    def unavailable(self) -> HTTPException:
        """The one answer for every failure while active."""
        ...

    async def named_nodes(self, prepared: object, gate: GateReader) -> NamedSet:
        """The nodes of a root listing that can be named without scanning, already readable by the viewer, or ``NO_NAMED`` to
        have the listing read by the refill. Asked only of an active listing at the root, with no search text, and not on a
        search cursor's page. ``gate()`` reads the root gate, once. A listing with nothing to name inherits this default."""
        return NO_NAMED

    async def app_ids(self, prepared: object, gate: GateReader) -> Sequence[str]:
        """Ids of apps (connectors and collections) the listing puts BEFORE its other rows, at most ``LEADING_APPS_MAX + 1`` (one past the most says the answer was cut).
        Asked only of an active listing at the root whose request names the app type. The caller keeps to the apps the viewer's gate lets through, the connection limit
        and the request's filters, and builds the rows from the hub's own root read. A listing that adds none inherits this default."""
        return ()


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

    async def named_nodes(self, prepared: object, gate: GateReader) -> NamedSet:
        return NO_NAMED

    async def app_ids(self, prepared: object, gate: GateReader) -> Sequence[str]:
        return ()


NO_LISTING: KnowledgeHubListing = _NoListing()
