"""Full sync of a pushed source.

A full sync opens a new round; every push is stamped with the source's round. ``complete`` states how many entries the
client meant to send, and a background pass then removes what is still live from an earlier round: items and empty
containers through the writer's delete, while a group, and a container that still holds something, only lose who may
read through them. The state of the pass is the session row, so it goes on after a restart.

Every change of a session is made while holding the source's row, which each delete of the pass holds too.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from app.connectors.sources.custom_source import rules
from app.connectors.sources.custom_source.model import DeleteTarget, IngestContext
from app.connectors.sources.custom_source.writer import (
    RequestRefused,
    Writer,
    _own_app,
)
from app.core.org_context import spawn_in_request
from app.services.graph_db.ingest_rows import SessionRow
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    import asyncio
    from collections.abc import AsyncIterator, Mapping, Sequence

logger = logging.getLogger(__name__)

CAPABILITY = "fullSync"
#: How long a finished full sync can still be read.
KEEP_MS = 30 * 24 * 60 * 60 * 1000
_PAGE = 500
_BATCH = 100
#: A pass that cannot go on ends after this many failures in a row, spread over this long, so that the source is not
#: locked for ever.
FAILED_PASSES = 5
FAILING_FOR_MS = 60 * 60 * 1000
_ENTITIES = ("item", "container", "group")
_OPEN_ELSEWHERE = ("open", "sweeping")


class _Stopped(Exception):
    """The pass may not delete any more."""

    log_error_class = "conflict"  # another pass or an admin got there first


def _now() -> int:
    return get_epoch_timestamp_in_ms()


def _step(session: SessionRow) -> str:
    step = session.counts.get("step") or "stopped"
    return "expired" if step == "open" and (session.expires_at or 0) <= _now() else step


def _moved(session: SessionRow, step: str, **counts: object) -> SessionRow:
    now = _now()
    state = "open" if step == "open" else "completed" if step in ("sweeping", "held", "done") else "aborted"
    expires = {"open": now + rules.SESSION_IDLE_MS, "sweeping": now, "held": None}.get(step, now + KEEP_MS)
    return replace(session, state=state, expires_at=expires, counts={**session.counts, **counts, "step": step})


def _stale(session: SessionRow, app: Mapping) -> bool:
    """The source was paused, switched, deleted or restored from a backup since the full sync opened."""
    return (
        app.get("isActive") is False or app.get("status") == "DELETING" or app.get("ingestMode") != "push"
        or app.get("restoreId") != session.counts.get("restoreId")
        or app.get("toggleSeq") != session.counts.get("toggleSeq")
    )


@asynccontextmanager
async def _locked(writer: Writer, ctx: IngestContext) -> AsyncIterator[tuple[Any, Mapping, dict[str, SessionRow]]]:
    """The source held, with its row and its sessions by id. The order of locks is a push's: session, then source."""
    async with writer.writing() as tx:
        await writer.rows.lock_session(tx.txn, ctx.org_id, ctx.connector_id)
        source = await tx.touch_ingest_source(ctx.org_id, ctx.connector_id, {})
        app = await _own_app(tx, ctx)
        if source is None or app is None:
            raise RequestRefused("not_found")
        found = await writer.rows.list_sessions(tx.txn, ctx.org_id, ctx.connector_id)
        yield tx, app, {s.session_id: s for s in found}


async def _save(writer: Writer, tx: Any, session: SessionRow) -> SessionRow:  # noqa: ANN401
    await writer.rows.save_session(tx.txn, session.org_id, session)
    return session


# -- what the client and the admin ask ------------------------------------------------------------------------------


async def open_session(writer: Writer, ctx: IngestContext, sync_id: str) -> tuple[SessionRow, bool]:
    """The session of ``sync_id``, and whether it was opened now. A held one is given up for a new name."""
    async with _locked(writer, ctx) as (tx, app, sessions):
        if same := next((s for s in sessions.values() if s.sync_id == sync_id), None):
            return same, False
        if any(_step(s) in _OPEN_ELSEWHERE for s in sessions.values()):
            raise RequestRefused("session_open")
        for old in sessions.values():
            if _step(old) == "held":
                await _save(writer, tx, _moved(old, "cancelled"))
            elif old.state == "open":
                await _save(writer, tx, _moved(old, "expired"))
        source = await tx.touch_ingest_source(ctx.org_id, ctx.connector_id, {"round": 1})
        now = _now()
        session = SessionRow(
            ctx.org_id, ctx.connector_id, uuid4().hex, sync_id, "open", source.round, now,
            {"restoreId": app.get("restoreId"), "toggleSeq": app.get("toggleSeq")},
        )
        return await _save(writer, tx, _moved(session, "open")), True


async def read_session(writer: Writer, ctx: IngestContext, session_id: str) -> SessionRow:
    async with writer.writing() as tx:
        found = await writer.rows.list_sessions(tx.txn, ctx.org_id, ctx.connector_id)
    if session := next((s for s in found if s.session_id == session_id), None):
        return session
    raise RequestRefused("not_found")


def _find(sessions: Mapping[str, SessionRow], session_id: str) -> SessionRow:
    if session := sessions.get(session_id):
        return session
    raise RequestRefused("not_found")


async def complete(writer: Writer, ctx: IngestContext, session_id: str, declared: Mapping[str, int]) -> SessionRow:
    async with _locked(writer, ctx) as (tx, app, sessions):
        session = _find(sessions, session_id)
        if _step(session) == "open":
            step = "stopped" if _stale(session, app) else "sweeping"
            return await _save(writer, tx, _moved(session, step, declared=dict(declared)))
        if session.counts.get("declared") == dict(declared):
            return session
        raise RequestRefused("session_closed")


async def abort(writer: Writer, ctx: IngestContext, session_id: str) -> SessionRow:
    async with _locked(writer, ctx) as (tx, _, sessions):
        session = _find(sessions, session_id)
        if _step(session) in ("open", "held", "sweeping"):
            return await _save(writer, tx, _moved(session, "aborted"))
        if _step(session) == "aborted":
            return session
        raise RequestRefused("session_closed")


async def decide(writer: Writer, ctx: IngestContext, hold_id: str, decision: str) -> SessionRow:
    """``approve`` or ``reject`` of a held full sync. The same decision again changes nothing."""
    async with _locked(writer, ctx) as (tx, app, sessions):
        session = next((s for s in sessions.values() if s.hold_id == hold_id), None)
        if session is not None and _step(session) == "held":
            step = "rejected" if decision == "reject" else "stopped" if _stale(session, app) else "sweeping"
            return await _save(writer, tx, _moved(session, step, decision=decision, checked=True))
        if session is not None and session.counts.get("decision") == decision:
            return session
        raise RequestRefused("hold_changed")


async def expire(writer: Writer, ctx: IngestContext, session_id: str) -> None:
    async with _locked(writer, ctx) as (tx, _, sessions):
        session = sessions.get(session_id)
        if session is not None and session.state == "open" and _step(session) == "expired":
            await _save(writer, tx, _moved(session, "expired"))


def view(session: SessionRow) -> dict:
    """A session as the client and the admin read it."""
    step = _step(session)
    out: dict = {"sessionId": session.session_id, "syncId": session.sync_id, "state": step}
    if step == "open":
        out["expiresAt"] = datetime.fromtimestamp(session.expires_at / 1000, timezone.utc).isoformat()
    if declared := session.counts.get("declared"):
        out["counts"] = dict(declared)
    if step == "failed":
        out["reason"] = session.counts.get("reason", "error")
    if step == "held":
        out["hold"] = {"holdId": session.hold_id, **session.counts.get("hold", {})}
    if step == "done":
        out |= {name: session.counts.get(name, 0) for name in ("removed", "emptied", "left")}
    return out


async def sessions_of(writer: Writer, org_id: str, connector_id: str) -> list[SessionRow]:
    async with writer.writing() as tx:
        return await writer.rows.list_sessions(tx.txn, org_id, connector_id)


def in_step(sessions: Sequence[SessionRow], step: str) -> SessionRow | None:
    return next((s for s in sessions if _step(s) == step), None)


def start(tasks: set, writer: Writer, ctx: IngestContext, session_id: str) -> asyncio.Task:
    """The pass runs beside the request that completed or approved. One that is cut off is taken up again by the
    clean-up."""
    task = spawn_in_request(run(writer, ctx, session_id), name="custom-source-full-sync")
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    task.add_done_callback(
        lambda done: done.cancelled() or done.exception() is None or logger.warning(
            "custom_source.full_sync_later connector_id=%s error_type=%s", ctx.connector_id, type(done.exception()).__name__
        )
    )
    return task


# -- the pass -------------------------------------------------------------------------------------------------------


async def _rows_of(writer: Writer, ctx: IngestContext, entity: str) -> AsyncIterator[list]:
    after = None
    while True:
        page = await writer.rows.page(ctx.org_id, ctx.connector_id, entity, after, _PAGE)
        yield list(page.rows)
        if (after := page.next) is None:
            return


async def _hold(writer: Writer, ctx: IngestContext, session: SessionRow) -> dict | None:
    """Why the pass needs an admin's word first, or nothing."""
    seen, live, unseen = (dict.fromkeys(_ENTITIES, 0) for _ in range(3))
    for entity in _ENTITIES:
        async for rows in _rows_of(writer, ctx, entity):
            closed = [r for r in rows if rules.is_closed(r) and r.session != session.session_id]
            with_access = await writer.with_access(ctx, closed) if closed else set()
            marked = {r.id for r in closed}
            for row in rows:
                seen[entity] += row.session == session.session_id
                # What an earlier full sync closed, and gives nobody access, counts only when it was sent again.
                if row.state == "live" and not (row.id in marked and rules.stays_closed(row, gives_access=row.id in with_access)):
                    live[entity] += 1
                    unseen[entity] += row.round < session.round
    declared = session.counts.get("declared") or {}
    hold = rules.needs_hold(seen, live, unseen, {e: declared.get(f"{e}s", 0) for e in _ENTITIES})
    if hold is None:
        return None
    found = {"reason": hold.reason, "kinds": [f"{e}s" for e in hold.entities], "notSeen": {f"{e}s": unseen[e] for e in _ENTITIES},
             "received": {f"{e}s": seen[e] for e in _ENTITIES}}
    if bad := session.counts.get("badIds"):
        found["badIds"] = list(bad)
    return found


async def _failed(writer: Writer, ctx: IngestContext, session_id: str, reason: str) -> None:
    async with _locked(writer, ctx) as (tx, _, sessions):
        session = sessions.get(session_id)
        if session is None or _step(session) != "sweeping":
            return
        now = _now()
        since = session.counts.get("failingSince") or now
        count = session.counts.get("failures", 0) + 1
        over = count >= FAILED_PASSES and now - since >= FAILING_FOR_MS
        step = "failed" if over else "sweeping"
        await _save(writer, tx, _moved(session, step, failures=count, failingSince=since, reason=reason))
    if over:
        logger.warning("custom_source.full_sync_failed connector_id=%s reason=%s", ctx.connector_id, reason)


async def run(writer: Writer, ctx: IngestContext, session_id: str) -> None:
    """One pass over a completed full sync. Safe to run again, and beside itself."""
    try:
        stuck = await _pass(writer, ctx, session_id)
    except Exception:
        await _failed(writer, ctx, session_id, "error")
        raise
    if stuck:
        await _failed(writer, ctx, session_id, "busy")


async def _pass(writer: Writer, ctx: IngestContext, session_id: str) -> bool:
    """``True`` when it could not go on and removed nothing."""
    async with _locked(writer, ctx) as (tx, app, sessions):
        session = sessions.get(session_id)
        if session is None or _step(session) != "sweeping":
            return False
        credentials = app.get("ingestCredentials") or []
        if _stale(session, app) or CAPABILITY not in ctx.capabilities or not credentials:
            await _save(writer, tx, _moved(session, "stopped"))
            return False
    ctx = replace(ctx, client_id=credentials[0])

    if not session.counts.get("checked"):
        found = await _hold(writer, ctx, session)
        async with _locked(writer, ctx) as (tx, _, sessions):
            session = sessions.get(session_id)
            if session is None or _step(session) != "sweeping":
                return False
            if found is not None and not session.counts.get("checked"):
                await _save(writer, tx, replace(_moved(session, "held", hold=found), hold_id=uuid4().hex))
                return False
            session = await _save(writer, tx, _moved(session, "sweeping", checked=True))

    async def guard(tx: Any, source: Any) -> None:  # noqa: ANN401
        rows = await writer.rows.list_sessions(tx.txn, ctx.org_id, ctx.connector_id)
        app = await _own_app(tx, ctx)
        now = next((s for s in rows if s.session_id == session_id), None)
        if now is None or app is None or _step(now) != "sweeping" or _stale(now, app):
            raise _Stopped

    left: set[tuple[str, str]] = set()
    busy = False
    progress = 0
    try:
        for entity in _ENTITIES:
            # Containers again until none goes: one that was closed for what it held may be empty now.
            while True:
                removed = 0
                async for rows in _rows_of(writer, ctx, entity):
                    targets = [
                        DeleteTarget(entity, r.external_id, sweep_round=session.round) for r in rows
                        if r.state == "live" and r.round < session.round and (entity, r.external_id) not in left
                    ]
                    for start in range(0, len(targets), _BATCH):
                        for out in await writer.delete(ctx, targets[start:start + _BATCH], guard, background=True):
                            if out.error is None:
                                removed += out.result == "applied"
                                progress += out.result == "applied"
                            elif out.error.code == "not_processed":
                                busy = True
                            else:
                                left.add((entity, out.external_id))
                if entity != "container" or not removed:
                    break
    except (_Stopped, RequestRefused):
        busy = True  # the next look says why, and closes it
    if busy:
        if progress:
            async with _locked(writer, ctx) as (tx, _, sessions):
                session = sessions.get(session_id)
                if session is not None and _step(session) == "sweeping":
                    await _save(writer, tx, _moved(session, "sweeping", failures=0, failingSince=None))
        return not progress
    if left:
        await writer.not_removed(ctx, sorted(left), session.round)

    removed = emptied = 0
    for entity in _ENTITIES:
        async for rows in _rows_of(writer, ctx, entity):
            removed += sum(r.state == "swept" and r.swept_round == session.round for r in rows)
            emptied += sum(rules.is_closed(r) and r.round < session.round for r in rows)
    async with _locked(writer, ctx) as (tx, _, sessions):
        session = sessions.get(session_id)
        if session is not None and _step(session) == "sweeping":
            await _save(writer, tx, _moved(session, "done", removed=removed, emptied=emptied, left=len(left)))
    logger.info(
        "custom_source.full_sync connector_id=%s removed=%d emptied=%d left=%d", ctx.connector_id, removed, emptied, len(left),
    )
    return False
