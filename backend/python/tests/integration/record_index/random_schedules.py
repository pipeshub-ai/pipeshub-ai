"""Seeded random schedules of the writers of document v2, run against one store's writer, checked at quiescence.

Each seed inserts a few records, then runs at once: attribute writers (pages of random records at random revisions,
some as repairs), a deleter and a scope writer, with random yields between their steps so the store sees them
interleaved. At quiescence:

1. a live record's attribute part is the one of its highest fence (each fence has one content, so it is defined);
2. its scope part carries the last scope write's token;
3. a deleted record is a tombstone at ``MAX_FENCE`` that keeps no value;
4. every id of every call is in exactly one of written, superseded and unproven, and none is unproven after the
   store's last try (``tries``: 1, unless its writer may give up on a contended document);
5. replaying every attribute write changes nothing and answers superseded.
"""

from __future__ import annotations

import asyncio
import os
import random
import uuid
from typing import TYPE_CHECKING

from app.services.vector_db.record_index import MAX_FENCE, stale_marker_scope
from tests.unit.modules.record_index.conformance import CONNECTOR, doc

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

    from app.services.vector_db.record_index import (
        FencedWriteOutcome,
        IndexDocumentV2,
        IndexWriterV2,
    )
    from tests.unit.modules.record_index.conformance import WriteScope

RECORDS = 8
ATTRIBUTE_WRITERS = 4
STEPS = 5
#: Seeds per store: every run but a pull request's, whose CI legs share one time limit with the other suites.
SEEDS = 500
PULL_REQUEST_SEEDS = 100
#: Between two tries of a write, as the projector leaves time between two runs.
RETRY_PAUSE_S = 0.02


def schedule_seeds() -> range:
    """The seeds to run: fewer on a pull request's CI run (GitHub's own event name), all of them otherwise."""
    return range(PULL_REQUEST_SEEDS if os.environ.get("GITHUB_EVENT_NAME") == "pull_request" else SEEDS)


def _content(rid: str, rev: int) -> list[str]:
    return [f"rev={rev}", f"rid={rid}"]


def _page(org: str, rng: random.Random, ids: list[str]) -> list[IndexDocumentV2]:
    return [doc(org, rid, rev=(rev := rng.randint(1, 30)), kw=_content(rid, rev)) for rid in rng.sample(ids, rng.randint(1, 4))]


async def _proven(send: Callable[[set[str]], Awaitable[FencedWriteOutcome]], ids: Iterable[str], tries: int) -> str | None:
    """Send ``ids``, then again only what the try before left unproven, up to ``tries`` times. What is wrong, or None."""
    left = set(ids)
    for attempt in range(tries):
        if attempt:
            await asyncio.sleep(RETRY_PAUSE_S)
        out = await send(left)
        parts = (out.written, out.superseded, out.unproven)
        if set().union(*parts) != left or sum(len(p) for p in parts) != len(left) or not out.inserted <= out.written:
            return "outcome sets are not a partition of the call's ids"
        left = set(out.unproven)
        if not left:
            return None
    return f"unproven ids after try {tries}"


async def one_schedule(writer: IndexWriterV2, write_scope: WriteScope, seed: int, *, tries: int = 1) -> list[str]:
    rng = random.Random(seed)
    org = uuid.uuid4().hex[:24]
    ids = [f"r{i}" for i in range(RECORDS)]
    errors: list[str] = []
    await writer.upsert_attributes_fenced([doc(org, rid, rev=0, kw=_content(rid, 0)) for rid in ids],
                                          insert_scope=stale_marker_scope)
    writes: list[tuple[list[IndexDocumentV2], bool]] = []
    deleted: set[str] = set()
    last_token: dict[str, str] = {}

    async def yield_some() -> None:
        for _ in range(rng.randint(0, 3)):
            await asyncio.sleep(0)

    async def attribute_writer() -> None:
        for _ in range(STEPS):
            page, repair = _page(org, rng, ids), rng.random() < 0.2
            writes.append((page, repair))
            await yield_some()

            async def send(left: set[str], page: list[IndexDocumentV2] = page, repair: bool = repair) -> FencedWriteOutcome:
                return await writer.upsert_attributes_fenced([d for d in page if d.record_id in left],
                                                             insert_scope=stale_marker_scope, repair=repair)

            if (e := await _proven(send, (d.record_id for d in page), tries)) is not None:
                errors.append(f"seed {seed}: write: {e}")

    async def deleter() -> None:
        for _ in range(2):
            await yield_some()
            victims = rng.sample(ids, rng.randint(0, 2))
            deleted.update(victims)

            async def send(left: set[str]) -> FencedWriteOutcome:
                return await writer.delete_fenced(org, CONNECTOR, sorted(left), deleted_at_ms=seed + 1)

            if (e := await _proven(send, victims, tries)) is not None:
                errors.append(f"seed {seed}: delete: {e}")

    async def scope_writer() -> None:
        for step in range(STEPS):
            await yield_some()
            target = rng.sample(ids, rng.randint(1, 3))
            token = f"t{seed}-{step}"
            await write_scope(writer, org, target, {"scopeFence": step + 1, "scopeToken": token})
            last_token.update(dict.fromkeys(target, token))

    await asyncio.gather(*(attribute_writer() for _ in range(ATTRIBUTE_WRITERS)), deleter(), scope_writer())

    best: dict[str, int] = dict.fromkeys(ids, 0)
    for page, _ in writes:
        for d in page:
            best[d.record_id] = max(best[d.record_id], d.attributes["attrRev"])
    stored = await writer.read(org, ids)
    for rid in ids:
        s = stored.get(rid)
        if s is None:
            errors.append(f"seed {seed}: {rid} is gone")
            continue
        if rid in deleted:
            if not (s["tombstone"] is True and s["fence"] == MAX_FENCE and s["attr_kw"] in (None, [])):
                errors.append(f"seed {seed}: {rid} deleted but not a tombstone")
            continue
        if s["attrRev"] != best[rid] or s["attr_kw"] != sorted(_content(rid, best[rid])) or s["tombstone"] is not False:
            errors.append(f"seed {seed}: {rid} at rev {s['attrRev']}, expected {best[rid]}")
        if rid in last_token and s.get("scopeToken") != last_token[rid]:
            errors.append(f"seed {seed}: {rid} lost its last scope write")

    before = stored
    for page, repair in writes:
        out = await writer.upsert_attributes_fenced(page, insert_scope=stale_marker_scope, repair=repair)
        if out.written:
            errors.append(f"seed {seed}: a replay wrote {sorted(out.written)}")
    if await writer.read(org, ids) != before:
        errors.append(f"seed {seed}: a replay changed the store")
    return errors


async def run_random_schedules(writer: IndexWriterV2, write_scope: WriteScope, *, seeds: Iterable[int],
                               tries: int = 1) -> list[str]:
    violations: list[str] = []
    for seed in seeds:
        violations += await one_schedule(writer, write_scope, seed, tries=tries)
    return violations

