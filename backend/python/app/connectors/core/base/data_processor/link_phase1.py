"""Phase 1 of the link work: inside the save's transaction, store what a record refers to and where it lives.

A save queues the record's key row, and its reference row when it read the record's links, each with the digest of
its facts. The store compares that digest with the stored one under the record's lock, in the statement that writes,
and skips a row whose digest matches: an unchanged record costs no link write, and a save that read the record before
another save of it committed still writes its own facts. The rows of a whole transaction go in two batched statements
at its end, with the owed-work marks (a holder's ``work``, a key's ``token``) in those same statements. Phase 1 reads
no other record's link facts; phase 2 (``link_phase2``) derives the links after the commit.

The digests and the facts they describe are written by the same statement, never by the record's upsert: a digest
committed over a failed fact write would make every later save skip the write. The upsert leaves the stored digests
alone.
"""

from __future__ import annotations

import contextlib
import contextvars
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from app.connectors.core.base.data_processor.link_phase2 import LinkWork
from app.connectors.core.base.data_processor.record_refs import (
    SYNC_PART,
    RecordKeys,
    keys_digest,
    keys_of,
    references_of,
    refs_digest,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Iterator

    from app.models.entities import Record


@dataclass
class PendingLinkFacts:
    """The link facts of one transaction's saves, written at its end."""

    org_id: str
    refs: dict[str, dict] = field(default_factory=dict)
    attach: dict[str, dict] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.refs or self.attach)


_PENDING_LINK_FACTS: contextvars.ContextVar[PendingLinkFacts | None] = contextvars.ContextVar(
    "pending_link_facts", default=None
)


@contextlib.contextmanager
def collecting_link_facts(org_id: str) -> Iterator[PendingLinkFacts]:
    facts = PendingLinkFacts(org_id)
    token = _PENDING_LINK_FACTS.set(facts)
    try:
        yield facts
    finally:
        _PENDING_LINK_FACTS.reset(token)


def prepare_record_links(record: Record, existing: Record | None, *, reads_links: bool = True) -> None:
    """Queue the link rows of ``record``; ``existing`` is the stored copy the save read, or None for a new record.

    The key row is always queued. The reference row is queued unless ``reads_links`` is false (a record of a kind that
    holds no links) or ``record.related_external_records`` is None (the connector did not read the record's links on
    this save): then its references are kept as stored. Whether a row is written is decided by the store, under the
    record's lock: ``existing`` was read without it. Outside a collecting transaction nothing is queued, and the next
    save that collects writes the facts. The record's digest fields are cleared, so its upsert keeps the stored ones.
    """
    stored_keys = existing.link_keys_digest if existing is not None else None
    stored_refs = existing.link_refs_digest if existing is not None else None
    record.link_keys_digest = record.link_refs_digest = None
    record.mark_link_digests_written()
    facts = _PENDING_LINK_FACTS.get()
    if facts is None:
        return
    # A placeholder lives at no key: a new one, or one that never had keys, owes nothing.
    if record.is_placeholder and stored_keys is None:
        return
    org_id = facts.org_id
    keys = keys_of(org_id, record)
    # A later save of the same record in this transaction replaces the row: the last save's facts are the ones written.
    facts.attach[record.id] = _attach_row(record.id, keys, keys_digest(keys))
    if record.is_placeholder or not reads_links or record.related_external_records is None:
        return
    refs = references_of(org_id, record.related_external_records)
    # A record saved before link keys existed has address-matched edges and no stored reference: its first save that
    # reads its links owes a materialise even with no reference, which owns those edges from then on.
    legacy = existing is not None and stored_refs is None
    facts.refs[record.id] = {
        "id": record.id, "part": SYNC_PART, "refs": [r.as_row() for r in refs], "ensureState": legacy,
        "digest": refs_digest(refs),
    }


def _attach_row(record_id: str, keys: RecordKeys, digest: str) -> dict:
    return {"id": record_id, "keys": [k.as_row() for k in keys.keys], "dependent": keys.dependent,
            "origin": keys.origin, "digest": digest}


async def flush_link_facts(facts: PendingLinkFacts, tx_store: object) -> LinkWork:
    """Write the queued facts in the transaction, references before keys. Returns the work the writes owe."""
    work = LinkWork()
    if not facts:
        return work
    token = uuid.uuid4().hex
    now = get_epoch_timestamp_in_ms()
    if facts.refs:
        holders = await tx_store.replace_record_refs(facts.org_id, list(facts.refs.values()), token, now)
        work.add_holders(facts.org_id, holders or [], token)
    if facts.attach:
        owed = await tx_store.attach_link_keys(facts.org_id, list(facts.attach.values()), token, now) or {}
        work.add_keys(facts.org_id, owed.get("keys") or [])
        work.add_holders(facts.org_id, owed.get("holders") or [], token)
    facts.refs.clear()
    facts.attach.clear()
    return work
