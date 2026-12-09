"""The revisions a copy of a record's enrichment is allowed to run between.

Copying a twin's edges onto a copy reads the twin and writes the copy by id. Between the settle's read of the two records and the write, either
can move to another content revision (a re-index of the copy, a re-index of the twin). A fence travels with the copy call and is checked where the
edges are read and written: the copy runs only while the target holds ``target_rev`` and the source holds ``source_rev``; a revision-less record
holds the empty revision. A copy the fence refuses writes nothing and is reported (``False`` or :class:`CopyFenceError`), so the caller keeps the
copy owed and retries it against records that match."""

from dataclasses import dataclass


class CopyFenceError(RuntimeError):
    """The copy or its source moved to another revision; nothing was copied for the revision the settle read."""


@dataclass(frozen=True)
class CopyFence:
    target_rev: str
    source_rev: str
