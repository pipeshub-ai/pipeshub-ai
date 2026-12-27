"""Errors every vector provider raises when a write or scoped read does not name its organisation."""

from __future__ import annotations

from app.exceptions.non_retryable import NonRetryableError


class VectorOrgError(NonRetryableError):
    """A write or scoped read arrived without, or against the wrong, organisation."""


class OrgRequired(VectorOrgError):
    pass


class OrgMismatch(VectorOrgError):
    pass


class SpaceMismatch(VectorOrgError):
    pass


class VectorsNotFetchable(NotImplementedError):
    """The store cannot return the stored vectors of a point (``IVectorDBService.scroll_with_vectors``). A caller that wanted to move a
    point to a new id without embedding its text again falls back to embedding it."""


class PartialResult(RuntimeError):
    """A store answered a read with fewer results than it holds (a query that ran out of time, a shard that failed), or said so. A caller
    that acts on "every point of these records" must treat it as a failure: the missing points would keep whatever they carry."""


class FilterFieldNotReady(Exception):
    """The store cannot answer by one of the filter's fields yet: its index does not hold the field, or is still filling it from the
    points it already had. Refused rather than answered from the points reached so far. A caller may ask again without that field."""


class UnsupportedStorageLayout(NonRetryableError, ValueError):
    """A ``CollectionConfig`` asks for a quantization, encoding or memory tier this store (or this server version) cannot build.
    Raised at collection creation instead of building a different layout than the operator chose."""


class ServerVersionUnknown(RuntimeError):
    """A layout or a search that depends on the server's release was asked of a server whose release could not be read.

    Retryable, unlike ``UnsupportedStorageLayout``: the release is unknown, not too old. Building anyway could make a
    server that ignores the requested settings build another layout and report success; searching anyway could count
    term rarity over points outside the search's filter.
    """


EXACT_TOO_MANY = "too_many"
EXACT_BUSY = "busy"
EXACT_UNSUPPORTED = "unsupported"


class ExactSearchRefused(NonRetryableError):
    """A search asked for ``HybridSearchRequest.exact`` that this store cannot run exactly. Raised instead of answering from an
    approximate index. ``reason`` tells the caller which answer is honest: ``too_many`` (more points than the exact scan reads, so
    rank another way), ``busy`` (the store could not count or scan in its budget right now; nothing is known about the size, so
    the ranking did not run) or ``unsupported`` (this collection cannot be scored exactly)."""

    def __init__(self, message: str, *, reason: str = EXACT_TOO_MANY) -> None:
        super().__init__(message)
        self.reason = reason


class SparseLegUnavailable(NonRetryableError):
    """A request ranked by its sparse vector alone reached a collection that keeps no sparse vectors. An empty list would read as
    "no passage holds these words"; this collection cannot say."""
