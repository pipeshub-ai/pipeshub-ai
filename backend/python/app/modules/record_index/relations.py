"""The core's side of a pack's relations: the ``GraphView`` a resolver reads through, and the one call that runs a
resolver (``resolve_relation``).

The view is what keeps a pack inside the asker's access: it walks only from records the asker may read and returns
only records the asker may read, whatever the store under it answers. The store side is two ports, so each graph
store binds them with its own queries (``LinkReader``) and the asker's access check (``Admit``).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Protocol, TypeVar

from app.utils import error_class
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from app.modules.record_index.packs import PackRegistry

logger = logging.getLogger(__name__)
_T = TypeVar("_T")

#: Records one relation call may start from; a relation answers about a page of records, not a whole org.
MAX_RELATION_INPUT = 1_000

#: The ids among the given ones the asker may read.
Admit = Callable[[Sequence[str]], Awaitable[frozenset[str]]]


class LinkReader(Protocol):
    """A graph store's raw reads, before access is applied."""

    async def linked(self, record_ids: Sequence[str], relations: Sequence[str]) -> Mapping[str, frozenset[str]]: ...

    async def children(self, record_ids: Sequence[str]) -> Mapping[str, frozenset[str]]: ...


class UnknownRelation(LookupError):
    pass


class AccessCheckedGraphView:
    """``GraphView`` for one asker: never walks from, and never returns, a record the asker may not read."""

    def __init__(self, reader: LinkReader, admit: Admit) -> None:
        self._reader = reader
        self._admit = admit

    async def _filtered(self, record_ids: Sequence[str],
                        read: Callable[[list[str]], Awaitable[Mapping[str, frozenset[str]]]]) -> dict[str, frozenset[str]]:
        starts = sorted(await self._admit(list(dict.fromkeys(record_ids))))
        if not starts:
            return {}
        raw = await read(starts)
        reached = sorted({t for r in starts for t in raw.get(r, frozenset())})
        readable = await self._admit(reached) if reached else frozenset()
        return {r: frozenset(raw.get(r, frozenset()) & readable) for r in starts}

    async def admitted(self, record_ids: Sequence[str]) -> frozenset[str]:
        return await self._admit(list(record_ids)) if record_ids else frozenset()

    async def linked(self, record_ids: Sequence[str], relations: Sequence[str] = ()) -> Mapping[str, frozenset[str]]:
        return await self._filtered(record_ids, lambda ids: self._reader.linked(ids, list(relations)))

    async def children(self, record_ids: Sequence[str]) -> Mapping[str, frozenset[str]]:
        return await self._filtered(record_ids, self._reader.children)


class _WatchedView:
    """``view`` as a resolver sees it, remembering a failure of its own reads so a resolver cannot turn it into a refusal."""

    def __init__(self, view: AccessCheckedGraphView) -> None:
        self._view = view
        self.failure: Exception | None = None

    async def _call(self, read: Awaitable[_T]) -> _T:
        try:
            return await read
        except Exception as exc:
            self.failure = exc
            raise

    async def admitted(self, record_ids: Sequence[str]) -> frozenset[str]:
        return await self._call(self._view.admitted(record_ids))

    async def linked(self, record_ids: Sequence[str], relations: Sequence[str] = ()) -> Mapping[str, frozenset[str]]:
        return await self._call(self._view.linked(record_ids, relations))

    async def children(self, record_ids: Sequence[str]) -> Mapping[str, frozenset[str]]:
        return await self._call(self._view.children(record_ids))

async def resolve_relation(registry: PackRegistry, relation: str, record_ids: Sequence[str],
                           view: AccessCheckedGraphView) -> set[str]:
    """The records ``relation`` (``<pack>.<name>``) relates ``record_ids`` to, as the asker of ``view`` may read them.
    A resolver is someone else's code, so its answer is cut to what the view admits once more."""
    resolver = registry.resolver(relation)
    if resolver is None:
        raise UnknownRelation(relation)
    if len(record_ids) > MAX_RELATION_INPUT:
        raise ValueError(f"a relation starts from at most {MAX_RELATION_INPUT} records")
    watched = _WatchedView(view)
    try:
        found = await resolver.resolve(list(record_ids), watched)
        answer = {r for r in found if isinstance(r, str)}
    except Exception as exc:
        if watched.failure is not None:
            # The view's own read failed (a graph or permission outage): an outage, never an empty answer.
            raise watched.failure from exc
        # A pack is someone else's code: one that raises while answering contributes nothing, as in PackRegistry._each.
        error_class.log_failure(logger, "pack_relation.failed", exc, include_error_text=False, relation=relation)
        return set()
    if watched.failure is not None:
        # The resolver caught the view's failure and answered anyway: its answer was built without the records it missed.
        raise watched.failure
    admitted = await view.admitted(sorted(answer))
    log_event(logger, "pack_relation.resolved", level=logging.DEBUG, relation=relation, from_count=len(record_ids),
              found_count=len(answer), admitted_count=len(admitted))
    return set(admitted)
