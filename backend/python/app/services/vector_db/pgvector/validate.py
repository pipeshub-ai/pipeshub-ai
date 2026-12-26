"""Does bit HNSW plus a halfvec rerank find the exact neighbours in this embedding space?

Binary quantisation keeps the sign of each dimension; how much ranking survives depends on the model. A space that has data is checked: sampled stored vectors are used as queries (each one's own point
left out of both answers, so the query does not find itself), and the vector-index tier (the real statement, at the real rerank depth and
settings) is compared with an exact scan of the same org. The verdict is stored per org and space (``space_checks``), so a restart
or another process does not repeat the scan; it is repeated after ``check_recheck_s``. A process claims a due check in that row
before it scans (``claim``): of the processes that find it due at once, one runs it, and the claim holds ``check_backoff_s`` (at least
``CHECK_LEASE_S``, the longest a check runs) times the attempts since the last finished check, so a check that could not finish (no slot in the background pool, a timeout, a process
that stopped) is not retried before then. Below the floor (0.95) the space is served by a bounded path and flagged ``quantization``
(see ``dense.choose``).
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from app import platform_events
from app.services.vector_db.pgvector import dense
from app.services.vector_db.pgvector.visibility import Scope

if TYPE_CHECKING:
    from datetime import datetime

    from app.core.db import KernelDB, Tx
    from app.services.vector_db.pgvector.tuning import Tuning

CHECK_DEADLINE_S = 90     # wall-clock budget of one check from its start (pool, slot, bounds and samples): no sample is started after it
CHECK_STATEMENT_MS = 60_000     # per statement of the check and of its save (with the wait for a connection), never above the org's limit
# The longest one check can run, its save included. The check runs once (no re-run) and starts no sample after the deadline, so past it
# only the step in flight finishes: its setup (bounds, then settings: 2 statements) or one sample (next, exact, index: 3 statements).
# Then its save, one attempt of one statement. That is at most 90 s + 3 x 60 s + 60 s = 330 s, plus 30 s for the transactions' own
# begin and end and the event loop: 360 s. A claim holds at least this long, whatever check_backoff_s says, so a second process never
# claims a check that is still scanning or saving.
CHECK_LEASE_S = CHECK_DEADLINE_S + (3 + 1) * CHECK_STATEMENT_MS / 1000 + 30
LEG = 20          # the check asks for ten results the way a search does: a leg of twice the limit
SCAN_BUDGET_ROWS = 30_000_000     # rows the check may scan in total (about half a minute of exact scans)
_BOUNDS = "/* pipeshub:pgvector.check_bounds */ SELECT min(p.point_sk), max(p.point_sk) FROM retrieval.points p WHERE p.org_id = $1 AND p.collection_id = $2 AND p.space_id = $3"
_NEXT = ("/* pipeshub:pgvector.check_next */ SELECT p.point_sk, p.embedding::text AS v FROM retrieval.points p WHERE p.org_id = $1 AND p.collection_id = $2 AND p.space_id = $3 "
         "AND p.point_sk >= $4 ORDER BY p.point_sk LIMIT 1")
_LOAD = ("/* pipeshub:pgvector.space_check_load */ SELECT recall, checked_at, next_try_at, attempts, now() AS now "
         "FROM retrieval.space_checks WHERE org_id = $1 AND space_id = $2")
# checked_at is when the check began (its claim's time; a check on demand: when it is stored). A check that began before the stored verdict's
# does not replace it: two checks that overlapped, in this process or another, keep the newer.
_SAVE = ("/* pipeshub:pgvector.space_check_save */ INSERT INTO retrieval.space_checks AS c (org_id, space_id, recall, samples, checked_at, attempts, next_try_at) "
         "VALUES ($1, $2, $3, $4, coalesce($5, now()), 0, NULL) ON CONFLICT (org_id, space_id) DO UPDATE SET recall = EXCLUDED.recall, "
         "samples = EXCLUDED.samples, checked_at = EXCLUDED.checked_at, attempts = 0, next_try_at = NULL "
         "WHERE c.checked_at IS NULL OR c.checked_at <= EXCLUDED.checked_at RETURNING true")
# The row lock of ON CONFLICT DO UPDATE serialises processes that claim at once; its WHERE is the ``due`` of ``load`` re-read on the
# latest row, so the loser gets no row back. now() is the transaction start, so this needs the lease (CHECK_LEASE_S at least) to outlast
# the winner's one-statement claim.
_CLAIM = ("/* pipeshub:pgvector.space_check_claim */ INSERT INTO retrieval.space_checks AS c (org_id, space_id, attempts, next_try_at) "
          "VALUES ($1, $2, 1, now() + make_interval(secs => $3)) ON CONFLICT (org_id, space_id) DO UPDATE SET "
          "attempts = c.attempts + 1, next_try_at = now() + make_interval(secs => $3 * (c.attempts + 1)) "
          "WHERE (c.checked_at IS NULL OR c.checked_at < now() - make_interval(secs => $4)) AND (c.next_try_at IS NULL OR c.next_try_at <= now()) "
          "RETURNING now()")


@dataclass(frozen=True)
class Stored:
    recall: float | None
    due: bool           # a check should run now: none finished yet, or the last one is older than check_recheck_s, and no back-off holds
    checked_at: datetime | None = None     # when the stored verdict's check began


def samples_for(t: Tuning, rows: int) -> int:
    """Queries to check: ``validate_sample``, fewer on a big leaf (each one is an exact scan of the org), never fewer than 5."""
    return max(5, min(t.validate_sample, SCAN_BUDGET_ROWS // max(rows, 1)))


async def load(db: KernelDB, t: Tuning, org: str, space_id: int) -> Stored:
    """The stored verdict of the org's space and whether a check is due. Call inside the org's scope."""
    async def read(tx: Tx) -> Stored:
        r = await tx.fetchrow(_LOAD, org, space_id)
        if r is None:
            return Stored(None, True)
        stale = r["checked_at"] is None or (r["now"] - r["checked_at"]).total_seconds() > t.check_recheck_s
        held = r["next_try_at"] is not None and r["next_try_at"] > r["now"]
        return Stored(r["recall"], stale and not held, r["checked_at"])

    return await db.run(read, custom_plan=True)


async def save(db: KernelDB, org: str, space_id: int, recall: float, samples: int, *, started_at: datetime | None = None) -> bool:
    """Store the verdict of a check that began at ``started_at`` (the claim's time; None: now). False: a newer verdict is stored."""
    # One attempt, not db.run: its retries would outlast the claim's lease (CHECK_LEASE_S). A failed save is the caller's to hold.
    async with db.uow(write=True, timeout_ms=CHECK_STATEMENT_MS, custom_plan=True) as tx:
        return bool(await tx.fetchval(_SAVE, org, space_id, recall, samples, started_at))


async def claim(db: KernelDB, t: Tuning, org: str, space_id: int) -> datetime | None:
    """Claim the space's due check for this process: the claim's time (the database's) when it is this process's to run, None when it
    is not due (another process claimed it or stored a verdict). Raises when the claim cannot be written (a read-only connection): then
    do not check."""
    async def write(tx: Tx) -> datetime | None:
        return await tx.fetchval(_CLAIM, org, space_id, max(t.check_backoff_s, CHECK_LEASE_S), t.check_recheck_s)

    return await db.run(write, write=True, custom_plan=True)


async def bit_recall(db: KernelDB, t: Tuning, org: str, collection_id: int, space_id: int, dim: int, metric: str,
                     *, samples: int | None = None, seed: int | None = None) -> float | None:
    """Mean recall of the vector-index tier against exact search over ``samples`` stored vectors used as queries (default
    ``validate_sample``), or None when the space holds no points. Takes a slot of the background pool (``Rejected`` when none is
    free: the claim holds the back-off)."""
    rng = random.Random(seed)
    depth = t.rerank_depth(LEG)
    deadline = time.monotonic() + CHECK_DEADLINE_S

    async def run(tx: Tx) -> float | None:
        await dense.admit(tx, "bg", t.check_slots, t.admission_wait_ms)
        lo, hi = await tx.fetchrow(_BOUNDS, org, collection_id, space_id) or (None, None)
        if lo is None:
            return None
        await dense.vector_index_settings(tx, t, depth)
        seen: list[float] = []
        for _ in range(samples or t.validate_sample):
            if time.monotonic() >= deadline:
                break                  # the mean of the samples taken so far is the verdict
            row = await tx.fetchrow(_NEXT, org, collection_id, space_id, rng.randint(lo, hi))
            if row is None:
                continue
            q = dense.Query(org, collection_id, space_id, dim, metric, row["v"], Scope(), LEG + 1, anti=True)
            own = row["point_sk"]       # the query's own point is rank 1 of both answers and says nothing: leave it out
            want = [r["point_sk"] for r in await tx.fetch(dense.exact_sql(q), *q.args(LEG + 1)) if r["point_sk"] != own][:LEG]
            got = {r["point_sk"] for r in await tx.fetch(dense.index_sql(q), *q.args(LEG + 1, depth)) if r["point_sk"] != own}
            if want:
                seen.append(len(set(want) & got) / len(want))
        return sum(seen) / len(seen) if seen else None

    # Once, not db.run: its re-run after a conflict would scan again past the claim's lease. A conflict fails this check; the claim's back-off follows.
    async with db.uow(timeout_ms=CHECK_STATEMENT_MS, custom_plan=True) as tx:
        mean = await run(tx)
    if mean is not None:
        platform_events.emit("vector_search.quantization.validated", verdict="ok" if mean >= t.validate_floor else "below_floor", recall=mean)
    return mean
