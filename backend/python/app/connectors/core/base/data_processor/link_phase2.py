"""Phase 2 of the link work: after the save committed, derive each owed holder's address-matched links.

Phase 1 (in the save's own transaction) stores the facts and marks the owed work in the store: a holder's link state
object gets ``work``, a key node whose targets changed gets a ``token``. This module runs that work, each step in a
unit of its own, and never inside an open transaction: a materialise that read inside the save's transaction could
miss a fact another save commits at the same time. Work it does not finish stays marked; the reconciler's ``holder``
and ``key`` lanes finish it.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from app.connectors.core.base.data_processor import link_events
from app.connectors.core.base.data_store.graph_data_store import in_store_transaction
from app.services.graph_db.common.link_marks import collecting_tokened_keys
from app.utils import error_class

if TYPE_CHECKING:
    import logging
    from collections.abc import Awaitable, Callable, Iterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

# Holders per materialise unit.
MAX_MATERIALISE_BATCH = 100
# Referrers per page of a key probe.
LINK_HOLDER_PAGE = 100
# Probe pages run inline after a save; past them the key keeps a cursor and the reconciler continues.
MAX_JOIN_PAGES_IN_SAVE = 20
# Write-conflict retries of one materialise unit (snapshot stores); past them the work stays owed.
MAX_LINK_TX_RETRIES = 5
# Wall time of one inline phase 2; the rest stays owed.
MAX_LINK_PHASE2_SECONDS = 5


@dataclass
class LinkWork:
    """Owed link work: holders (org, id) -> the work token phase 1 set, and keys (org, key) whose targets changed."""

    holders: dict[tuple[str, str], str | None] = field(default_factory=dict)
    keys: set[tuple[str, str]] = field(default_factory=set)

    def add_holders(self, org_id: str, ids: list[str], token: str | None) -> None:
        for holder_id in ids:
            self.holders[(org_id, holder_id)] = token

    def add_keys(self, org_id: str, keys: list[str]) -> None:
        self.keys.update((org_id, key) for key in keys)

    def merge(self, other: LinkWork) -> None:
        self.holders.update(other.holders)
        self.keys.update(other.keys)

    def __bool__(self) -> bool:
        return bool(self.holders or self.keys)


# The link work the writes inside one transaction owe: folded into the enclosing transaction's when nested, dropped
# with a rollback, and run (or handed to the caller) only once the outermost one has committed.
_PENDING_LINK_WORK: contextvars.ContextVar[LinkWork | None] = contextvars.ContextVar("pending_link_work", default=None)


def note_link_work(work: LinkWork) -> None:
    """Add work a write in the current transaction owes; nothing when no transaction collects it (the reconciler
    finds it from the stored marks)."""
    pending = _PENDING_LINK_WORK.get()
    if pending is not None and work:
        pending.merge(work)


def note_link_keys(org_id: str, keys: list[str]) -> None:
    pending = _PENDING_LINK_WORK.get()
    if pending is not None and keys:
        pending.add_keys(org_id, keys)


@contextlib.contextmanager
def collecting_link_work() -> Iterator[LinkWork]:
    """Collect the link work of a transaction's writes, the keys the store's own eligibility writers gave a token
    included. The caller folds it into the enclosing transaction's work after a commit, or runs it once the
    outermost commit returned."""
    work = LinkWork()
    token = _PENDING_LINK_WORK.set(work)
    with collecting_tokened_keys() as tokened:
        try:
            yield work
        finally:
            _PENDING_LINK_WORK.reset(token)
            work.keys.update(tokened)


def collecting() -> bool:
    return _PENDING_LINK_WORK.get() is not None


def current_link_work() -> LinkWork | None:
    """The link work the enclosing transaction (or slice) collects, if any."""
    return _PENDING_LINK_WORK.get()


@dataclass(frozen=True)
class ProbeResult:
    """How a key probe ended: whether it read the last page, and how many pages it read."""

    finished: bool
    pages: int


class LinkPhase2InTransaction(RuntimeError):
    """Phase 2 was started inside an open transaction: its reads could miss a fact committed beside it."""


async def _no_seam(_name: str) -> None:
    return None


# A test drives interleavings through this; production never waits on it.
_SEAM: contextvars.ContextVar[Callable[[str], Awaitable[None]]] = contextvars.ContextVar("link_seam", default=_no_seam)


async def seam(name: str) -> None:
    await _SEAM.get()(name)


def _batches(ids: list[str], size: int) -> Iterator[list[str]]:
    for start in range(0, len(ids), size):
        yield ids[start:start + size]


class LinkRunner:
    """Runs owed link work: materialises holders and probes keys, each step in a unit of its own."""

    def __init__(self, provider: IGraphDBProvider, logger: logging.Logger, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.provider = provider
        self.logger = logger
        self.clock = clock

    async def materialise(self, org_id: str, holders: dict[str, str | None], *, trigger: str) -> dict[str, int]:
        await seam("before_materialise")
        result = await self.provider.materialise_links(org_id, dict(sorted(holders.items())))
        outcome = "repaired" if (result or {}).get("written") or (result or {}).get("removed") else "unchanged"
        link_events.emit(link_events.MATERIALISE_DONE, trigger=trigger, outcome=outcome)
        return result or {}

    async def probe(self, org_id: str, key: str, *, max_pages: int | None, deadline: float | None, trigger: str) -> ProbeResult:
        """Materialise every referrer of ``key``. A probe stopped early leaves the key's token (and, past
        ``max_pages``, its cursor) for the ``key`` lane."""
        state = (await self.provider.link_key_states(org_id, [key])).get(key) or {}
        token, after = state.get("token"), state.get("cursor")
        pages = 0
        while True:
            await seam("before_probe_read")
            referrers = await self.provider.link_referrers(org_id, key, after, LINK_HOLDER_PAGE)
            if referrers:
                for batch in _batches(referrers, MAX_MATERIALISE_BATCH):
                    await self.materialise(org_id, dict.fromkeys(batch), trigger=trigger)
                after = referrers[-1]
            pages += 1
            last = len(referrers) < LINK_HOLDER_PAGE
            if last:
                await seam("before_clear")
                await self.provider.finish_key_probe(org_id, key, token, None)
                return ProbeResult(finished=True, pages=pages)
            if (max_pages is not None and pages >= max_pages) or (deadline is not None and self.clock() >= deadline):
                await self.provider.finish_key_probe(org_id, key, token, after)
                return ProbeResult(finished=False, pages=pages)

    async def run(self, work: LinkWork, *, trigger: str, connector_id: str | None = None) -> None:
        """Inline phase 2 after a commit: never raises (but cancellation), never runs inside a transaction, stops at
        ``MAX_LINK_PHASE2_SECONDS`` and leaves the rest owed."""
        if not work:
            return
        if in_store_transaction() or collecting():
            raise LinkPhase2InTransaction("link phase 2 must run after the transaction that owes it committed")
        deadline = self.clock() + MAX_LINK_PHASE2_SECONDS
        try:
            by_org: dict[str, dict[str, str | None]] = {}
            for (org_id, holder_id), token in work.holders.items():
                by_org.setdefault(org_id, {})[holder_id] = token
            for org_id, holders in sorted(by_org.items()):
                for batch in _batches(sorted(holders), MAX_MATERIALISE_BATCH):
                    if self.clock() >= deadline:
                        return
                    await self.materialise(org_id, {h: holders[h] for h in batch}, trigger="holder")
            for org_id, key in sorted(work.keys):
                if self.clock() >= deadline:
                    return
                await self.probe(org_id, key, max_pages=MAX_JOIN_PAGES_IN_SAVE, deadline=deadline, trigger="key")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error_class.log_failure(
                self.logger, "link_phase2.deferred", exc, include_error_text=False,
                trigger=trigger, connector_id=connector_id,
                record_count=len(work.holders) + len(work.keys),
            )
