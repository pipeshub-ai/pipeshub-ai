"""A full sync beside everything else that writes: each call that could give access to what it closed, each change
of the source between reading a page and deleting, people who arrive later, and pushes that run beside the pass.

Environment: as ``test_custom_source_writer.py``.
"""
# ruff: noqa: F811, ANN201, ANN202 - imported fixtures; short local helpers
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import random
from typing import TYPE_CHECKING, Never

import pytest

from app.connectors.sources.custom_source import rules, sweep
from app.connectors.sources.custom_source.model import (
    UNSET,
    AccessChange,
    Change,
    Content,
    Grant,
)
from app.connectors.sources.custom_source.push_addresses import AddressAnswer
from app.connectors.sources.custom_source.writer import RequestRefused
from app.core.org_context import for_org
from tests.integration.graph_db.test_custom_source_doors import Doored
from tests.integration.graph_db.test_custom_source_full_sync import (
    named,
    opened,
    s,  # noqa: F401 - the fixture
)
from tests.integration.graph_db.test_custom_source_graph_writes import (
    _connect,
    _disconnect,
)
from tests.integration.graph_db.test_custom_source_writer import access, box, doc, to
from tests.support.saved_ingest_rows import saved_rows  # noqa: F401 - watches every test here

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


@pytest.fixture(params=["neo4j", "postgres"])  # not offered on ArangoDB
async def d(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Doored]:
    provider = await _connect(request.param, monkeypatch)
    await provider.ensure_schema()
    source = Doored(provider)
    source.ctx = dataclasses.replace(source.ctx, capabilities=source.ctx.capabilities | {"fullSync"})
    with for_org(source.org, job="custom-source-test"):
        await source.seed()
        try:
            yield source
        finally:
            try:
                await source.clean()
            finally:
                await _disconnect(provider)


def team(*names, version=1, id_="g"):
    return Change("group", id_, version=version, content=Content(title=id_), access=access(version, "none", *names))


async def go(s, sid, approve=True):
    found = await sweep.read_session(s.writer, s.ctx, sid)
    if sweep._step(found) == "open":
        await sweep.complete(s.writer, s.ctx, sid, {"items": 0, "containers": 0, "groups": 0})
    await sweep.run(s.writer, s.ctx, sid)
    now = await sweep.read_session(s.writer, s.ctx, sid)
    if approve and sweep._step(now) == "held":
        await sweep.decide(s.writer, s.ctx, now.hold_id, "approve")
        await sweep.run(s.writer, s.ctx, sid)
    return sweep.view(await sweep.read_session(s.writer, s.ctx, sid))


async def push(s, *c, sid=None):
    out = await s.writer.apply(s.ctx, named(sid, *c) if sid else list(c))
    return [o.error and o.error.code for o in out]


# -- who can open what a full sync closed ----------------------------------------------------------------

ITEM = doc("kept", version=2, container="sub", inherit="container", grants=(Grant("group", id="g"),))
ANN, BOB = to("ann"), to("bob")


def sub(acc=UNSET, version=2, **more):
    return Change("container", "sub", version=version, content=Content(title=f"v{version}"), access=acc, **more)


def grp(acc=UNSET, version=2, **more):
    return Change("group", "g", version=version, content=Content(title=f"v{version}"), access=acc, **more)


async def change(s, entity, add=(), remove=(), version=2):
    [o] = await s.writer.change_access(s.ctx, [AccessChange(entity, "sub" if entity == "container" else "g", version=version, base_version=1, add=add, remove=remove)])
    return o.error and o.error.code


async def child_move(s):
    return [*await push(s, dataclasses.replace(ITEM, version=3, container="box", access=access(3, "none", "bob"))),
            *await push(s, dataclasses.replace(ITEM, version=4, access=dataclasses.replace(ITEM.access, version=4)))]


OPENERS = {
    "rename": lambda s: push(s, sub(), grp()),
    "rename_same_parent": lambda s: push(s, sub(parent="box")),
    "move_without_access": lambda s: push(s, sub(parent="other")),
    "restore_of": lambda s: push(s, sub(restore_of=1), grp(restore_of=1)),
    "remove_only": lambda s: push(s, sub(access(2, "parent", "ann", "bob"), parent="box", mode="remove_only"), grp(access(2, "none", "bob"), mode="remove_only")),
    "remove_only_same": lambda s: push(s, sub(access(1, "parent", "bob"), version=1, parent="box", mode="remove_only")),
    "older_list": lambda s: push(s, sub(access(0, "parent", "ann", "bob"), parent="box")),
    "change_add_group": lambda s: change(s, "group", add=to("cat")),
    "change_add_folder": lambda s: change(s, "container", add=to("cat")),
    "change_remove_group": lambda s: change(s, "group", remove=to("bob")),
    "child_folder": lambda s: push(s, box("low", "cat", parent="sub")),
    "parent_again": lambda s: push(s, box("box", "ann", "cat", version=3)),
    "child_move": child_move,
}


@pytest.mark.parametrize("how", list(OPENERS))
async def test_opener(s, how) -> None:
    assert await push(s, box("other", "cat"), box("sub", "bob", parent="box"), team("bob"), ITEM) == [None] * 4
    assert await s.who("kept") == {"ann", "bob"}
    sid = await opened(s)
    await push(s, box("box", "ann"), box("other", "cat"), ITEM, sid=sid)
    done = await go(s, sid)
    assert (done["state"], done["emptied"], done["left"]) == ("done", 2, 0), done
    assert await s.who("kept") == set()
    await OPENERS[how](s)
    now = await s.who("kept")
    sid = await opened(s, "s2")
    last = dataclasses.replace(ITEM, version=4, access=dataclasses.replace(ITEM.access, version=4)) if how == "child_move" else ITEM
    await push(s, box("box", "ann", *(("cat",) if how == "parent_again" else ()), version=3 if how == "parent_again" else 1), box("other", "cat"), last, sid=sid)
    done = await go(s, sid)
    after = await s.who("kept")
    # The whole list again, at the version last stored: opens.
    max((await s.row("group", "g")).access_version, (await s.row("container", "sub")).access_version)
    vg, vs = (await s.row("group", "g")).access_version, (await s.row("container", "sub")).access_version
    whole = await push(s, grp(access(vg, "none", "bob"), version=9), sub(access(vs, "parent", "bob"), version=9, parent="box"))
    assert (now, after) == (set(), set())
    assert whole == [None, None] and {"ann", "bob"} <= await s.who("kept")


# -- the pass beside other writers --------------------------------------------------------------------------

async def test_group_opened_by_a_change_call(s) -> None:
    d = doc("kept", "ann", version=2, grants=(*to("ann"), Grant("group", id="g")))
    assert await push(s, team("bob"), d) == [None, None]
    assert await s.who("kept") == {"ann", "bob"}
    sid = await opened(s)
    await push(s, box("box", "ann"), d, sid=sid)
    await go(s, sid)
    assert await s.who("kept") == {"ann"}
    [o] = await s.writer.change_access(s.ctx, [AccessChange("group", "g", version=2, base_version=1, add=to("cat"), remove=())])
    sid = await opened(s, "s2")
    await push(s, box("box", "ann"), d, sid=sid)
    await go(s, sid)
    assert await s.who("kept") == {"ann"}


async def test_folder_opened_by_a_rename(s) -> None:
    child = box("sub", "bob", parent="box")
    await push(s, child, doc("kept", version=2, container="sub", inherit="container"))
    assert await s.who("kept") == {"ann", "bob"}
    for n in ("s1", "s2"):
        sid = await opened(s, n)
        await push(s, box("box", "ann"), doc("kept", version=2, container="sub", inherit="container"), sid=sid)
        await go(s, sid)
        assert await s.who("kept") == set(), n
        await push(s, Change("container", "sub", version=2, content=Content(title="renamed")))


async def test_seen_folder_in_an_unseen_one_and_reopening(s) -> None:
    sub = box("sub", "bob", parent="box")
    d = doc("kept", version=2, container="sub", inherit="container")
    await push(s, sub, d)
    sid = await opened(s)
    await push(s, sub, d, sid=sid)
    await go(s, sid)
    assert await s.who("kept") == {"bob"}
    await push(s, box("box", "ann"))
    assert await s.who("kept") == {"ann", "bob"}


async def test_seen_child_of_a_swept_parent_gets_no_fallback(s) -> None:
    kid = doc("kid", parent="gone", inherit="parent")
    await push(s, doc("gone", "cat", version=2), kid)
    assert await s.who("kid") == {"cat"}
    sid = await opened(s)
    await push(s, box("box", "ann"), doc("kept", "bob"), kid, sid=sid)
    await go(s, sid)
    assert (await s.who("gone"), await s.who("kid")) == (set(), set())


async def test_removed_person_stays_out_of_a_closed_folder(s) -> None:
    d = doc("kept", version=2, inherit="container")
    await push(s, box("box", "ann", "cat", version=7), d)
    await push(s, box("box", "ann", version=8))
    sid = await opened(s)
    await push(s, d, sid=sid)
    await go(s, sid)
    assert await s.who("kept") == set()
    await push(s, box("box", "ann", "cat", version=7))
    assert await s.who("kept") == set()
    await push(s, box("box", "ann", version=8))
    assert await s.who("kept") == {"ann"}


@pytest.mark.parametrize("what", ["abort", "pause", "resume", "deleting", "restore", "crash"])
async def test_between_the_page_and_the_delete(s, monkeypatch, what) -> None:
    sid = await opened(s)
    await push(s, box("box", "ann"), doc("kept", "bob"), sid=sid)
    await sweep.complete(s.writer, s.ctx, sid, {"items": 1, "containers": 1, "groups": 0})
    real, once = s.writer.delete, []

    async def first(*a, **k):
        if not once:
            once.append(1)
            if what == "abort":
                await sweep.abort(s.writer, s.ctx, sid)
            elif what == "crash":
                raise ConnectionError("killed")
            else:
                await s.set_source(**{"pause": {"isActive": False}, "resume": {"toggleSeq": 9}, "deleting": {"status": "DELETING"},
                                      "restore": {"restoreId": "r"}}[what])
        return await real(*a, **k)

    monkeypatch.setattr(s.writer, "delete", first)
    if what == "crash":
        with pytest.raises(ConnectionError):
            await sweep.run(s.writer, s.ctx, sid)
    else:
        await sweep.run(s.writer, s.ctx, sid)
    await sweep.run(s.writer, s.ctx, sid)
    state = sweep.view(await sweep.read_session(s.writer, s.ctx, sid))["state"]
    row = await s.row("item", "gone")
    assert row.state == ("swept" if what == "crash" else "live")
    assert state == {"crash": "done", "abort": "aborted"}.get(what, "stopped")


async def test_idle_24_hours(s, monkeypatch) -> None:
    sid = await opened(s)
    await push(s, box("box", "ann"), sid=sid)
    later = sweep._now() + rules.SESSION_IDLE_MS + 1
    monkeypatch.setattr(sweep, "_now", lambda: later)
    with pytest.raises(RequestRefused):
        await sweep.complete(s.writer, s.ctx, sid, {"items": 0, "containers": 1, "groups": 0})
    await sweep.run(s.writer, s.ctx, sid)
    assert await s.who("gone") == {"bob"}


@pytest.mark.parametrize("seed", [7311, 90210, 4477])
async def test_random_pushes_beside_the_sweep(s, seed) -> None:
    r = random.Random(seed)
    ids = [f"i{n}" for n in range(24)]
    boxes = [f"b{n}" for n in range(4)]
    home = {i: r.choice(boxes) for i in ids}

    def of(i: str) -> Change:
        return doc(i, container=home[i], inherit="container", version=2)

    await push(s, *(box(b, r.choice(("ann", "bob"))) for b in boxes))
    await push(s, *(of(i) for i in ids))
    for round_ in range(3):
        sid = await opened(s, f"r{round_}")
        sent = [i for i in ids if r.random() < .6]
        sb = {b for b in boxes if r.random() < .6}
        for b in sb:
            await push(s, box(b, "ann", version=10 + round_), sid=sid)
        res = await push(s, *(of(i) for i in sent), sid=sid) if sent else []
        taken = {i for i, e in zip(sent, res) if e is None}
        await sweep.complete(s.writer, s.ctx, sid, {"items": 0, "containers": 0, "groups": 0})
        await sweep.run(s.writer, s.ctx, sid)
        held = await sweep.read_session(s.writer, s.ctx, sid)
        late = [i for i in ids if i not in sent and r.random() < .5 and (await s.row("item", i)).state == "live"]
        if sweep._step(held) == "held":
            await sweep.decide(s.writer, s.ctx, held.hold_id, "approve")
        saved = []

        async def later(late: list[str], saved: list[str]) -> None:
            for i in late:
                await asyncio.sleep(r.random() / 50)
                [e] = await push(s, of(i))
                if e is None:
                    saved.append(i)

        await asyncio.gather(sweep.run(s.writer, s.ctx, sid), later(late, saved), sweep.run(s.writer, s.ctx, sid))
        await sweep.run(s.writer, s.ctx, sid)
        v = sweep.view(await sweep.read_session(s.writer, s.ctx, sid))
        live = {i for i in ids if (await s.row("item", i)).state == "live"}
        assert v["state"] == "done"
        assert live == taken | set(saved)
        for i in live:
            assert await s.who(i) == ({"ann"} if home[i] in sb else set()), (i, home[i])


async def test_a_pass_that_keeps_failing_ends_and_frees_the_source(s, monkeypatch) -> None:
    sid = await opened(s)
    await push(s, box("box", "ann"), sid=sid)
    await sweep.complete(s.writer, s.ctx, sid, {"items": 0, "containers": 1, "groups": 0})
    real, start = s.writer.rows.page, sweep._now()

    async def broken(*a) -> Never:
        raise ConnectionError("store away")

    states = []
    monkeypatch.setattr(s.writer.rows, "page", broken)
    for n in range(6):
        monkeypatch.setattr(sweep, "_now", lambda n=n: start + n * 15 * 60_000)
        with contextlib.suppress(ConnectionError):
            await sweep.run(s.writer, s.ctx, sid)
        states.append(sweep.view(await sweep.read_session(s.writer, s.ctx, sid))["state"])
    monkeypatch.setattr(s.writer.rows, "page", real)
    assert states[:4] == ["sweeping"] * 4 and states[-1] == "failed"
    await sweep.run(s.writer, s.ctx, sid)
    assert await s.who("gone") == {"bob"}
    assert await opened(s, "next") != sid


# -- people who arrive later --------------------------------------------------------------------------------

@pytest.mark.parametrize("first", [True, False], ids=["waited_before", "held_before"])
async def test_an_account_that_comes_after_the_close_gets_nothing(d, first) -> None:
    item = doc("doc", version=1, inherit="container")
    await d.settle("bob")
    if first:
        await d.settle("ann")
        await d.push(box("box", "ann"), item)
        await d.provider.close_push_doors(d.org, [d.uid("ann")])
        d.accounts["ann@x.io"] = AddressAnswer(d.uid("ann"), "life-2")
        await d.push(box("box", "ann", "bob", "new", version=2))
    else:
        await d.push(box("box", "ann", "bob", "new", version=2), item)
    sid = await opened(d)
    await push(d, item, sid=sid)
    await go(d, sid)
    assert await d.who("doc") == set()
    await d.settle()
    await d.hourly()
    assert (await d.who("doc"), await d.waiting("box", "container")) == (set(), {})
    await push(d, box("box", "ann", "bob", "new", version=2))
    await d.settle()
    await d.hourly()
    assert "bob" in await d.who("doc")


async def test_a_folder_with_too_many_readers_is_named_and_the_rest_goes_on(d) -> None:
    many = [f"p{n}" for n in range(600)]
    await d.push(box("box", *many), box("two", "bob"), doc("doc", version=1, inherit="container"))
    row = await d.row("container", "box")
    async with d.processor.data_store_provider.transaction(explicit=True) as tx:
        await d.writer.rows.save_rows(tx.txn, d.org, [dataclasses.replace(row, grant_count=rules.MAX_INLINE_GRANTS + 1)])
    sid = await opened(d)
    await push(d, doc("doc", version=1, inherit="container"), sid=sid)
    done = await go(d, sid)
    assert (done["state"], done["left"], (await d.row("container", "two")).state) == ("done", 1, "swept")
