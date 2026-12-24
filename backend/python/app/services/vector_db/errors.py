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
    """A layout that needs a minimum server release was asked of a server whose release could not be read.

    Retryable, unlike ``UnsupportedStorageLayout``: the release is unknown, not too old. Building anyway could make a
    server that ignores the requested settings build another layout and report success.
    """
