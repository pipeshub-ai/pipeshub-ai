"""The session and the pass of a full sync, over a fake writer that applies the real rules. The same cases over the
real stores: ``tests/integration/graph_db/test_custom_source_full_sync.py``."""

from __future__ import annotations

import copy
import inspect
import logging
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.connectors.sources.custom_source import rules, sweep
from app.connectors.sources.custom_source.model import (
    Decision,
    DeleteTarget,
    Facts,
    IngestContext,
    LedgerRow,
)
from app.connectors.sources.custom_source.writer import (
    RequestRefused,
    Writer,
    _GuardRefused,
)
from app.services.graph_db.ingest_rows import IngestRows
from app.services.graph_db.neo4j.ingest_rows import Neo4jIngestRows
from app.services.graph_db.postgres.ingest_rows import PostgresIngestRows
from app.utils.error_class import classify_error, level_for

ORG, SOURCE = "org-1", "src-1"
CAN = frozenset({"fullSync", "groups"})


class Killed(Exception):
    pass


class Store:
    """One graph store: rows, sessions and sources. A transaction is all or nothing."""

    def __init__(self) -> None:
        self.data = {"rows": {}, "sessions": {}, "apps": {}}
        self.commits = 0
        self.kill_at: int | None = None
        self.refuse_removal: set[str] = set()  # ids whose delete needs a job
        self.opened_again: set[str] = set()  # closed ids that something has given access to since
        self.during_delete: list = []

    def source(self, org: str = ORG, source: str = SOURCE) -> dict:
        return self.data["apps"].setdefault(
            (org, source), {"ingestMode": "push", "isActive": True, "ingestCredentials": ["client"], "ingestRound": 0}
        )

    # -- what ``sweep`` uses of the writer ---------------------------------------------------------------------------

    @property
    def rows(self) -> Store:
        return self

    @asynccontextmanager
    async def writing(self):  # noqa: ANN201
        before = copy.deepcopy(self.data)
        try:
            yield Tx(self)
            if self.data != before:
                self.commits += 1
                if self.commits == self.kill_at:
                    raise Killed
        except BaseException:
            self.data = before
            raise

    async def lock_session(self, _tx, org, source):  # noqa: ANN201
        return next((s for s in await self.list_sessions(_tx, org, source) if s.state == "open"), None)

    async def list_sessions(self, _tx, org, source):  # noqa: ANN201
        return [s for (o, c, _), s in self.data["sessions"].items() if (o, c) == (org, source)]

    async def save_session(self, _tx, org, row):  # noqa: ANN201
        assert row.org_id == org
        self.data["sessions"][(org, row.connector_id, row.session_id)] = row

    async def page(self, org, source, entity, after, limit):  # noqa: ANN201
        found = sorted(
            (r for (o, c, e, _), r in self.data["rows"].items() if (o, c, e) == (org, source, entity)),
            key=lambda r: r.id,
        )
        found = [r for r in found if r.id > (after or "")]
        return SimpleNamespace(rows=found[:limit], next=found[limit - 1].id if len(found) > limit else None)

    def holds(self, org: str, source: str, row: LedgerRow) -> bool:
        return row.entity == "container" and any(
            r.state == "live" and r.container == row.external_id
            for (o, c, _, _), r in self.data["rows"].items() if (o, c) == (org, source)
        )

    async def with_access(self, _ctx, rows):  # noqa: ANN201
        return {r.id for r in rows if r.external_id in self.opened_again}

    async def delete(self, ctx, targets: list[DeleteTarget], guard, **_):  # noqa: ANN201
        out = []
        for target in targets:
            if self.during_delete:
                self.during_delete.pop(0)()
            async with self.writing() as tx:
                await guard(tx, None)
                key = (ctx.org_id, ctx.connector_id, target.entity, target.external_id)
                row = self.data["rows"][key]
                has = self.holds(ctx.org_id, ctx.connector_id, row)
                decision: Decision = rules.decide_delete(
                    row, target, sweep._now(),
                    Facts(removing_lists=0, removals_left=0, has_children=has, has_items=has, below=0, parent_cycle=False,
                          source_uses_all=False, paused=False, deleting_below=False, deleting_above=False,
                          stored_grants=frozenset()),
                )
                error = None
                if decision.writes and target.external_id in self.refuse_removal:
                    error = SimpleNamespace(code="not_supported_yet")
                elif decision.writes:
                    self.data["rows"][key] = decision.writes.row
                out.append(SimpleNamespace(error=error, result=decision.result, external_id=target.external_id))
        return out

    async def not_removed(self, ctx, keys, round_) -> None:
        async with self.writing():
            for entity, external_id in keys:
                key = (ctx.org_id, ctx.connector_id, entity, external_id)
                if self.data["rows"][key].round < round_:
                    self.data["rows"][key] = replace(self.data["rows"][key], problem=rules.NOT_REMOVED)

    # -- what the tests do -------------------------------------------------------------------------------------------

    def put(self, entity: str, external_id: str, *, org: str = ORG, source: str = SOURCE,
            session: str | None = None, container: str | None = None) -> None:
        """A push of the entry: stamped with the source's round."""
        round_ = self.source(org, source)["ingestRound"]
        key = (org, source, entity, external_id)
        old = self.data["rows"].get(key) or LedgerRow(
            org, source, rules.internal_id(org, source, entity, external_id), entity, external_id,
            version=1, access_version=1, container=container,
        )
        state = "live"
        self.data["rows"][key] = replace(old, state=state, round=round_, session=session or old.session)

    def live(self, org: str = ORG, source: str = SOURCE) -> set[str]:
        return {e for (o, c, _, e), r in self.data["rows"].items() if (o, c) == (org, source) and r.state == "live"}


class Tx:
    def __init__(self, store: Store) -> None:
        self.store, self.txn = store, "tx"

    async def touch_ingest_source(self, org, source, deltas):  # noqa: ANN201
        app = self.store.source(org, source)
        app["ingestRound"] += deltas.get("round", 0)
        return SimpleNamespace(round=app["ingestRound"])


async def own_app(tx: Tx, ctx: IngestContext) -> dict:
    return dict(tx.store.source(ctx.org_id, ctx.connector_id))


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    monkeypatch.setattr(sweep, "_own_app", own_app)
    return Store()


def ctx(org: str = ORG, source: str = SOURCE, can: frozenset = CAN) -> IngestContext:
    return IngestContext(org, source, "client", "client", "request", can)


def counts(items: int = 0, containers: int = 0, groups: int = 0) -> dict:
    return {"items": items, "containers": containers, "groups": groups}


async def refused(call, code: str) -> None:
    with pytest.raises(RequestRefused) as found:
        await call
    assert found.value.code == code


def old_source(store: Store, items: int = 20) -> None:
    for n in range(items):
        store.put("item", f"i{n}")


async def synced(store: Store, sent: range, name: str = "s1", declared: int | None = None) -> str:
    session, _ = await sweep.open_session(store, ctx(), name)
    for n in sent:
        store.put("item", f"i{n}", session=session.session_id)
    done = await sweep.complete(store, ctx(), session.session_id, counts(len(sent) if declared is None else declared))
    assert done.counts["step"] == "sweeping"
    return session.session_id


async def state(store: Store, session_id: str) -> dict:
    return sweep.view(await sweep.read_session(store, ctx(), session_id))


async def test_what_was_not_sent_goes_and_what_was_stays(store: Store) -> None:
    old_source(store)
    session = await synced(store, range(18))
    assert store.live() == {f"i{n}" for n in range(20)}  # complete itself removes nothing
    await sweep.run(store, ctx(), session)
    assert store.live() == {f"i{n}" for n in range(18)}
    assert (await state(store, session))["state"] == "done"
    assert (await state(store, session))["removed"] == 2


@pytest.mark.parametrize(("sent", "declared", "reason"), [
    (range(0), None, "source_empty"),
    (range(9), None, "too_many_deletes"),
    (range(19), 20, "counts_mismatch"),
])
async def test_a_held_sync_removes_nothing_until_an_admin_approves(
    store: Store, sent: range, declared: int | None, reason: str,
) -> None:
    old_source(store)
    session = await synced(store, sent, declared=declared)
    await sweep.run(store, ctx(), session)
    await sweep.run(store, ctx(), session)
    held = await state(store, session)
    assert (held["state"], held["hold"]["reason"], len(store.live())) == ("held", reason, 20)
    store.put("item", "i19")  # sent again while the admin thinks
    await sweep.decide(store, ctx(), held["hold"]["holdId"], "approve")
    await sweep.run(store, ctx(), session)
    assert store.live() == {f"i{n}" for n in sent} | {"i19"}


async def test_the_same_decision_again_is_the_same_and_another_is_refused(store: Store) -> None:
    old_source(store)
    session = await synced(store, range(1))
    await sweep.run(store, ctx(), session)
    hold = (await state(store, session))["hold"]["holdId"]
    await sweep.decide(store, ctx(), hold, "reject")
    await sweep.decide(store, ctx(), hold, "reject")
    await refused(sweep.decide(store, ctx(), hold, "approve"), "hold_changed")
    await refused(sweep.decide(store, ctx(), "0" * 32, "approve"), "hold_changed")
    await sweep.run(store, ctx(), session)
    assert len(store.live()) == 20


async def test_one_full_sync_at_a_time(store: Store) -> None:
    old_source(store)
    first, created = await sweep.open_session(store, ctx(), "a")
    again, created_again = await sweep.open_session(store, ctx(), "a")
    assert (created, created_again, again.session_id) == (True, False, first.session_id)
    await refused(sweep.open_session(store, ctx(), "b"), "session_open")
    assert store.source()["ingestRound"] == 1
    for n in range(20):
        store.put("item", f"i{n}", session=first.session_id)
    await sweep.complete(store, ctx(), first.session_id, counts(20))
    await refused(sweep.open_session(store, ctx(), "b"), "session_open")  # still removing
    await sweep.complete(store, ctx(), first.session_id, counts(20))
    await refused(sweep.complete(store, ctx(), first.session_id, counts(19)), "session_closed")


async def test_a_new_sync_gives_up_a_held_one(store: Store) -> None:
    old_source(store)
    held = await synced(store, range(1))
    await sweep.run(store, ctx(), held)
    hold = (await state(store, held))["hold"]["holdId"]
    await sweep.open_session(store, ctx(), "s2")
    assert (await state(store, held))["state"] == "cancelled"
    await refused(sweep.decide(store, ctx(), hold, "approve"), "hold_changed")
    await sweep.run(store, ctx(), held)
    assert len(store.live()) == 20


def _pause(store: Store) -> None:
    store.source().update(isActive=False, toggleSeq=1)


def _pause_and_resume(store: Store) -> None:
    store.source().update(isActive=True, toggleSeq=2)


def _deleting(store: Store) -> None:
    store.source().update(status="DELETING")


def _restored(store: Store) -> None:
    store.source().update(restoreId="after-a-backup")


def _no_credential(store: Store) -> None:
    store.source().update(ingestCredentials=[])


STOPPERS = [_pause, _pause_and_resume, _deleting, _restored, _no_credential]


@pytest.mark.parametrize("stop", STOPPERS)
async def test_nothing_goes_once_the_source_changed(store: Store, stop) -> None:
    old_source(store)
    session = await synced(store, range(18))
    stop(store)
    await sweep.run(store, ctx(), session)
    assert (len(store.live()), (await state(store, session))["state"]) == (20, "stopped")


@pytest.mark.parametrize("stop", STOPPERS[:-1])
async def test_a_pass_stops_part_way(store: Store, stop) -> None:
    old_source(store)
    session = await synced(store, range(15))
    store.during_delete = [lambda: None] * 2 + [lambda: stop(store)]
    await sweep.run(store, ctx(), session)
    assert len(store.live()) == 18  # two went before it
    await sweep.run(store, ctx(), session)
    assert (len(store.live()), (await state(store, session))["state"]) == (18, "stopped")


@pytest.mark.parametrize("how", ["abort", "expire", "not offered"])
async def test_nothing_goes_after_abort_a_day_without_a_push_or_without_the_capability(
    store: Store, how: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_source(store)
    session, _ = await sweep.open_session(store, ctx(), "a")
    session = session.session_id
    if how == "abort":
        await sweep.abort(store, ctx(), session)
        await refused(sweep.complete(store, ctx(), session, counts(0)), "session_closed")
    elif how == "expire":
        later = sweep._now() + rules.SESSION_IDLE_MS + 1
        monkeypatch.setattr(sweep, "_now", lambda: later)
        await refused(sweep.complete(store, ctx(), session, counts(0)), "session_closed")
        await sweep.expire(store, ctx(), session)
    else:
        await sweep.complete(store, ctx(), session, counts(0))
    await sweep.run(store, ctx(can=frozenset() if how == "not offered" else CAN), session)
    assert len(store.live()) == 20


async def test_a_push_during_the_pass_survives(store: Store) -> None:
    old_source(store)
    session = await synced(store, range(15))
    store.during_delete = [lambda: [store.put("item", f"i{n}") for n in range(15, 20)]]
    await sweep.run(store, ctx(), session)
    assert len(store.live()) == 20


def _twenty_one(store: Store) -> None:
    old_source(store)
    store.put("container", "folder")
    store.put("container", "kept")
    store.put("item", "inside", container="kept")
    store.put("group", "team")


async def _whole(store: Store, session: str | None) -> str:
    """The client's full sync up to the end of the pass, taken up wherever it was left."""
    if session is None:
        session = (await sweep.open_session(store, ctx(), "a"))[0].session_id
        for n in range(18):
            store.put("item", f"i{n}", session=session)
        store.put("item", "inside", session=session)
    await sweep.complete(store, ctx(), session, counts(19))
    return session


async def _play(store: Store) -> None:
    session = await _whole(store, None)
    await sweep.run(store, ctx(), session)
    held = await state(store, session)
    await sweep.decide(store, ctx(), held["hold"]["holdId"], "approve")
    await sweep.run(store, ctx(), session)


async def test_a_kill_at_any_write_ends_the_same_way(store: Store) -> None:
    _twenty_one(store)
    await _play(store)
    wanted, writes = store.live(), store.commits
    assert wanted == {*(f"i{n}" for n in range(18)), "inside", "kept", "team"}  # one folder gone, one closed
    assert writes > 6
    for kill in range(1, writes + 1):
        again = Store()
        _twenty_one(again)
        again.kill_at = kill
        with pytest.raises(Killed):
            await _play(again)
        assert again.live() >= wanted, f"killed at write {kill}"
        # Started again: what the client and the janitor would do.
        session = await _whole(again, next((k[2] for k in again.data["sessions"]), None))
        for _ in range(3):
            await sweep.run(again, ctx(), session)
            now = await state(again, session)
            if now["state"] == "held":
                await sweep.decide(again, ctx(), now["hold"]["holdId"], "approve")
        assert (again.live(), now["state"]) == (wanted, "done"), f"killed at write {kill}"


async def test_what_is_still_there_is_counted_and_named(store: Store) -> None:
    _twenty_one(store)
    store.refuse_removal = {"i19"}
    await _play(store)
    session = next(k[2] for k in store.data["sessions"])
    done = await state(store, session)
    # A group and a folder that holds something lose their readers; one delete needs a job that does not exist.
    assert (done["state"], done["removed"], done["emptied"], done["left"]) == ("done", 2, 2, 1)
    row = store.data["rows"][(ORG, SOURCE, "item", "i19")]
    assert (row.state, row.problem) == ("live", rules.NOT_REMOVED)


@pytest.mark.parametrize("other", [("org-2", SOURCE), (ORG, "src-2")])
async def test_another_org_or_source_reaches_nothing(store: Store, other: tuple[str, str]) -> None:
    old_source(store)
    store.put("item", "theirs", org=other[0], source=other[1])
    session = await synced(store, range(1))
    await sweep.run(store, ctx(), session)
    hold = (await state(store, session))["hold"]["holdId"]
    them = ctx(*other)
    await refused(sweep.read_session(store, them, session), "not_found")
    await refused(sweep.complete(store, them, session, counts(1)), "not_found")
    await refused(sweep.abort(store, them, session), "not_found")
    await refused(sweep.decide(store, them, hold, "approve"), "hold_changed")
    await sweep.run(store, them, session)
    mine, _ = await sweep.open_session(store, them, "s1")
    assert mine.session_id != session
    assert (len(store.live()), store.live(*other)) == (20, {"theirs"})


async def _broken(*_: object, **__: object) -> list:
    raise TypeError("a call the store does not take")


async def test_a_pass_that_keeps_failing_ends_and_lets_the_next_sync_start(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_source(store)
    session = await synced(store, range(15))
    monkeypatch.setattr(store, "delete", _broken)
    now = sweep._now()
    for n in range(sweep.FAILED_PASSES):
        # The last one an hour after the first.
        monkeypatch.setattr(sweep, "_now", lambda n=n: now + n * sweep.FAILING_FOR_MS // (sweep.FAILED_PASSES - 1))
        assert (await state(store, session))["state"] == "sweeping"
        with pytest.raises(TypeError):
            await sweep.run(store, ctx(), session)
    ended = await state(store, session)
    assert (ended["state"], ended["reason"]) == ("failed", "error")
    assert len(store.live()) == 20
    assert (await sweep.open_session(store, ctx(), "next"))[1]


def _shape(function: object) -> int:
    return len([p for p in inspect.signature(function).parameters.values()
                if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD) and p.name != "self"])


def test_the_fake_store_takes_what_the_real_ones_take() -> None:
    """A fake with an argument too many hid a call that no real store takes."""
    for real in (IngestRows, Neo4jIngestRows, PostgresIngestRows, Writer):
        for name, function in vars(Store).items():
            if name.startswith("_") or name not in vars(real) or not inspect.isfunction(function):
                continue
            assert _shape(function) == _shape(vars(real)[name]), f"{real.__name__}.{name}"


@pytest.mark.parametrize("opened", [False, True], ids=["closed", "given access since, mark still there"])
async def test_what_is_closed_counts_again_once_something_gives_access(store: Store, opened: bool) -> None:
    old_source(store, 1)
    store.put("container", "kept")
    store.put("item", "inside", container="kept")
    key = (ORG, SOURCE, "container", "kept")
    store.data["rows"][key] = replace(store.data["rows"][key], last_error=rules.NOT_IN_SYNC)
    store.opened_again = {"kept"} if opened else set()
    session, _ = await sweep.open_session(store, ctx(), "s1")
    for n in ("i0", "inside"):
        store.put("item", n, session=session.session_id)
    await sweep.complete(store, ctx(), session.session_id, counts(2))
    await sweep.run(store, ctx(), session.session_id)
    now = await state(store, session.session_id)
    assert (now["state"], now.get("hold", {}).get("kinds")) == (("held", ["containers"]) if opened else ("done", None))


def test_an_expected_refusal_is_not_logged_as_a_fault() -> None:
    for error in (RequestRefused("session_closed"), _GuardRefused(sweep._Stopped())):
        assert level_for(classify_error(error)) < logging.ERROR
    assert level_for(classify_error(_GuardRefused(KeyError("a bug in a guard")))) == logging.ERROR
