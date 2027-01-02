"""A full sync (``custom_source.sweep``) on each graph store, through the real writer.

Environment: as ``test_custom_source_writer.py``.
"""
from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app import edition_services
from app.connectors.sources.custom_source import router, sweep, writer
from app.connectors.sources.custom_source.cleanup import CustomSourceCleanupTask
from app.connectors.sources.custom_source.model import (
    AccessChange,
    Body,
    Change,
    Content,
)
from app.connectors.sources.custom_source.push_addresses import AddressAnswer
from app.connectors.sources.custom_source.writer import RequestRefused
from app.core.org_context import for_org
from app.services.graph_db.ingest_rows import ingest_rows_for
from tests.integration.graph_db.test_custom_source_graph_writes import (
    _connect,
    _disconnect,
)
from tests.integration.graph_db.test_custom_source_writer import (
    CLIENT,
    Source,
    access,
    body,
    box,
    doc,
    held,
    to,
)
from tests.support.saved_ingest_rows import saved_rows  # noqa: F401 - watches every test here

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.connectors.sources.custom_source.model import IngestContext

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


@pytest.fixture(params=["neo4j", "postgres"])  # not offered on ArangoDB
async def s(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Source]:
    provider = await _connect(request.param, monkeypatch)
    source = Source(provider)
    source.ctx = dataclasses.replace(source.ctx, capabilities=source.ctx.capabilities | {"fullSync"})
    with for_org(source.org, job="custom-source-test"):
        await source.seed()
        try:
            await source.writer.apply(source.ctx, [box("box", "ann"), doc("kept", "bob"), doc("gone", "bob")])
            yield source
        finally:
            try:
                await source.clean()
            finally:
                await _disconnect(provider)


async def opened(s: Source, sync_id: str = "s1", ctx: IngestContext | None = None) -> str:
    return (await sweep.open_session(s.writer, ctx or s.ctx, sync_id))[0].session_id


def named(session: str, *changes: object) -> list:
    return [dataclasses.replace(c, session=session) for c in changes]


async def finished(s: Source, session: str, items: int) -> dict:
    await sweep.complete(s.writer, s.ctx, session, {"items": items, "containers": 1, "groups": 0})
    await sweep.run(s.writer, s.ctx, session)
    return sweep.view(await sweep.read_session(s.writer, s.ctx, session))


async def refused(call: object, code: str) -> None:
    with pytest.raises(RequestRefused) as found:
        await call
    assert found.value.code == code


async def test_what_was_not_sent_goes_and_an_old_push_does_not_bring_its_reader_back(s: Source) -> None:
    session = await opened(s)
    await s.writer.apply(s.ctx, named(session, box("box", "ann"), doc("kept", "bob")))
    done = await finished(s, session, items=1)
    assert (done["state"], done["removed"]) == ("done", 1)
    assert (await s.who("kept"), await s.who("gone")) == ({"bob"}, set())
    [again] = await s.writer.apply(s.ctx, [doc("gone", "bob")])
    assert again.error is not None and again.error.code == "item_deleted"
    assert await s.who("gone") == set()


async def test_an_entry_sent_and_not_saved_stays_and_without_the_note_it_goes(s: Source) -> None:
    session = await opened(s)
    await s.writer.apply(s.ctx, named(session, box("box", "ann"), doc("kept", "bob")))
    await s.writer.seen_in_session(s.ctx, session, [("item", "gone")])
    done = await finished(s, session, items=2)
    assert (done["state"], done["removed"]) == ("done", 0)
    assert await s.who("gone") == {"bob"}
    # The control: the next full sync says nothing of it.
    second = await opened(s, "s2")
    await s.writer.apply(s.ctx, named(second, box("box", "ann"), doc("kept", "bob")))
    assert (await finished(s, second, items=1))["removed"] == 1


async def test_a_new_entry_sent_and_not_saved_is_forgotten_in_time(s: Source) -> None:
    session = await opened(s)

    async def undefined() -> int:
        return (await s.provider.get_document(s.conn, "apps"))["ingestTotals"].get("undefined", 0)

    before = await undefined()
    await s.writer.seen_in_session(s.ctx, session, [("item", "never-saved"), ("item", "gone")])
    assert await undefined() == before + 1
    row = await s.row("item", "never-saved")
    assert row.expires_at is not None and (await s.row("item", "gone")).expires_at is None
    store = s.processor.data_store_provider
    task = CustomSourceCleanupTask(AsyncMock(), ingest_rows_for(store.graph_provider), store, writer=s.writer)
    later = SimpleNamespace(now_ms=row.expires_at + 1, dry_run=False, logger=logging.getLogger("test"))
    await task._expired(later, s.org, None)
    assert await s.row("item", "never-saved") is None
    assert await undefined() == before


async def test_a_push_naming_a_closed_or_another_source_s_session_changes_nothing(s: Source) -> None:
    session = await opened(s)
    await s.provider.batch_update_nodes(
        [{"_key": s.other_conn, "id": s.other_conn, "ingestMode": "push", "ingestCredentials": [CLIENT]}], "apps",
    )
    theirs = await opened(s, "s1", dataclasses.replace(s.ctx, connector_id=s.other_conn))
    assert theirs != session
    await refused(s.writer.apply(s.ctx, named(theirs, doc("late", "ann"))), "session_closed")
    await refused(sweep.complete(s.writer, s.ctx, theirs, {"items": 0, "containers": 0, "groups": 0}), "not_found")
    await sweep.abort(s.writer, s.ctx, session)
    await refused(s.writer.apply(s.ctx, named(session, doc("late", "ann"))), "session_closed")
    assert await s.record("late") is None
    await sweep.run(s.writer, s.ctx, session)
    assert await s.who("gone") == {"bob"}


async def test_what_is_pushed_after_complete_stays_and_two_passes_count_once(s: Source) -> None:
    session = await opened(s)
    await s.writer.apply(s.ctx, named(session, box("box", "ann"), doc("kept", "bob")))
    await sweep.complete(s.writer, s.ctx, session, {"items": 1, "containers": 1, "groups": 0})
    await s.writer.apply(s.ctx, [doc("new", "ann")])
    await asyncio.gather(sweep.run(s.writer, s.ctx, session), sweep.run(s.writer, s.ctx, session))
    await sweep.run(s.writer, s.ctx, session)
    done = sweep.view(await sweep.read_session(s.writer, s.ctx, session))
    assert (done["state"], done["removed"]) == ("done", 1)
    assert await s.who("new") == {"ann"}


async def test_of_two_opened_at_once_one_wins(s: Source) -> None:
    both = await asyncio.gather(opened(s, "a"), opened(s, "b"), return_exceptions=True)
    assert sorted(getattr(x, "code", "opened") for x in both) == ["opened", "session_open"]
    await sweep.abort(s.writer, s.ctx, next(x for x in both if isinstance(x, str)))
    same = await asyncio.gather(opened(s, "c"), opened(s, "c"))
    assert same[0] == same[1]


# -- what a full sync closed ------------------------------------------------------------------------------------


def team(version: int, *names: str) -> Change:
    return Change("group", "team", version=version, content=Content(title="team"),
                  access=access(version, "none", grants=to(*names)))


async def waiting(s: Source, entity: str, external_id: str) -> list:
    async with s.processor.data_store_provider.transaction() as tx:
        return await tx.push_rows().read_waiting(tx.txn, s.org, s.conn, [s.id(entity, external_id)])


async def approved(s: Source, session: str, held: dict) -> dict:
    await sweep.decide(s.writer, s.ctx, held["hold"]["holdId"], "approve")
    await sweep.run(s.writer, s.ctx, session)
    return sweep.view(await sweep.read_session(s.writer, s.ctx, session))


async def closed_box(s: Source) -> str:
    """``box`` holds a document that is sent and is itself not sent, so it is closed."""
    await s.writer.apply(s.ctx, [box("other", "ann")])
    session = await opened(s)
    await s.writer.apply(s.ctx, named(session, box("other", "ann"), doc("kept", "bob"), doc("gone", "bob")))
    done = await finished(s, session, items=2)
    if done["state"] == "held":  # half of the folders
        done = await approved(s, session, done)
    assert done["state"] == "done"
    assert await s.who("box", "container") == set()
    return session


def add(entity: str, external_id: str, name: str) -> AccessChange:
    return AccessChange(entity, external_id, version=2, base_version=1, add=to(name), remove=())


async def test_a_closed_folder_opens_only_by_its_whole_list(s: Source) -> None:
    await closed_box(s)
    [refused_change] = await s.writer.change_access(s.ctx, [add("container", "box", "ann")])
    assert refused_change.error is not None and refused_change.error.code == "base_version_mismatch"
    renamed = Change("container", "box", version=2, content=Content(title="new name"))
    [outcome] = await s.writer.apply(s.ctx, [renamed])
    assert outcome.error is None and [w.code for w in outcome.warnings] == ["not_in_sync"]
    assert await s.who("box", "container") == set()
    [whole] = await s.writer.apply(s.ctx, [box("box", "ann", version=3)])
    assert whole.error is None, whole.error
    assert await s.who("box", "container") == {"ann"}


async def test_the_same_list_at_the_same_version_opens_a_closed_folder(s: Source) -> None:
    await closed_box(s)
    [again] = await s.writer.apply(s.ctx, [box("box", "ann")])
    assert again.error is None, again.error
    assert await s.who("box", "container") == {"ann"}


async def test_closing_takes_the_waiting_addresses_too(s: Source) -> None:
    held(s, "cat")
    await s.writer.apply(s.ctx, [box("box", "ann", "cat", version=2)])
    assert await waiting(s, "container", "box"), "the control: the address waits"
    await closed_box(s)
    assert await waiting(s, "container", "box") == []


async def test_a_group_left_out_is_emptied_and_stays_empty_until_its_whole_list(s: Source) -> None:
    await s.writer.apply(s.ctx, [team(1, "ann")])
    session = await opened(s)
    await s.writer.apply(s.ctx, named(session, box("box", "ann"), doc("kept", "bob"), doc("gone", "bob")))
    await sweep.complete(s.writer, s.ctx, session, {"items": 2, "containers": 1, "groups": 0})
    await sweep.run(s.writer, s.ctx, session)
    view = sweep.view(await sweep.read_session(s.writer, s.ctx, session))
    # Nothing of one kind was sent.
    assert view["state"] == "held"
    await sweep.decide(s.writer, s.ctx, view["hold"]["holdId"], "approve")
    await sweep.run(s.writer, s.ctx, session)
    [refused_change] = await s.writer.change_access(s.ctx, [add("group", "team", "bob")])
    assert refused_change.error is not None and refused_change.error.code == "base_version_mismatch"
    [again] = await s.writer.apply(s.ctx, [team(1, "ann")])
    assert again.error is None, again.error
    assert (await s.row("group", "team")).last_error is None


# -- the pass, stopped and doubled ------------------------------------------------------------------------------


async def two_gone(s: Source) -> str:
    await s.writer.apply(s.ctx, [doc("gone2", "bob")])
    session = await opened(s)
    await s.writer.apply(s.ctx, named(session, box("box", "ann"), doc("kept", "bob")))
    await sweep.complete(s.writer, s.ctx, session, {"items": 1, "containers": 1, "groups": 0})
    return session


async def test_a_pass_killed_part_way_goes_on_and_counts_each_once(s: Source, monkeypatch: pytest.MonkeyPatch) -> None:
    session = await two_gone(s)
    delete, calls = s.writer.delete, []

    async def dies_on_the_second(*args: object, **kwargs: object) -> list:
        calls.append(1)
        if len(calls) == 2:
            raise ConnectionError("killed")
        return await delete(*args, **kwargs)

    monkeypatch.setattr(sweep, "_BATCH", 1)
    with monkeypatch.context() as broken:
        broken.setattr(s.writer, "delete", dies_on_the_second)
        with pytest.raises(ConnectionError):
            await sweep.run(s.writer, s.ctx, session)
    assert sweep.view(await sweep.read_session(s.writer, s.ctx, session))["state"] == "sweeping"
    await sweep.run(s.writer, s.ctx, session)
    done = sweep.view(await sweep.read_session(s.writer, s.ctx, session))
    assert (done["state"], done["removed"]) == ("done", 2)


async def test_the_clean_up_takes_a_pass_up_again_without_waiting_for_it(s: Source, monkeypatch: pytest.MonkeyPatch) -> None:
    session = await two_gone(s)
    delete, go_on, calls = s.writer.delete, asyncio.Event(), []

    async def slow(*args: object, **kwargs: object) -> list:
        calls.append(1)
        await go_on.wait()
        return await delete(*args, **kwargs)

    monkeypatch.setattr(s.writer, "delete", slow)
    monkeypatch.setattr(
        edition_services, "custom_source_edition",
        lambda: SimpleNamespace(capabilities=AsyncMock(return_value=s.ctx.capabilities)),
    )
    store = s.processor.data_store_provider
    task = CustomSourceCleanupTask(AsyncMock(), ingest_rows_for(store.graph_provider), store, writer=s.writer)
    later = SimpleNamespace(now_ms=2**52, dry_run=False, logger=logging.getLogger("test"))
    for _ in range(2):  # the next pass of the clean-up comes while this one still runs
        await asyncio.wait_for(task._sessions(later, s.org, None), timeout=5)
    running = list(task._sweeps.values())
    assert len(running) == 1
    go_on.set()
    await asyncio.gather(*running)
    done = sweep.view(await sweep.read_session(s.writer, s.ctx, session))
    assert (done["state"], done["removed"], len(calls)) == ("done", 2, 1)


async def test_an_entry_sent_between_the_read_and_the_delete_stays(s: Source, monkeypatch: pytest.MonkeyPatch) -> None:
    session = await two_gone(s)
    delete, sent = s.writer.delete, []

    async def after_a_push(*args: object, **kwargs: object) -> list:
        if not sent:
            sent.append(await s.writer.apply(s.ctx, [doc("gone", "bob", version=2, text="new")]))
        return await delete(*args, **kwargs)

    monkeypatch.setattr(s.writer, "delete", after_a_push)
    await sweep.run(s.writer, s.ctx, session)
    done = sweep.view(await sweep.read_session(s.writer, s.ctx, session))
    assert (done["state"], done["removed"]) == ("done", 1)
    assert await s.who("gone") == {"bob"}


async def test_a_new_sync_and_an_approval_of_the_held_one_cannot_both_win(s: Source) -> None:
    session = await opened(s)
    await sweep.complete(s.writer, s.ctx, session, {"items": 0, "containers": 0, "groups": 0})
    await sweep.run(s.writer, s.ctx, session)
    hold = sweep.view(await sweep.read_session(s.writer, s.ctx, session))["hold"]["holdId"]
    both = await asyncio.gather(
        sweep.decide(s.writer, s.ctx, hold, "approve"), opened(s, "s2"), return_exceptions=True,
    )
    assert sorted(getattr(x, "code", "won") for x in both) in (["session_open", "won"], ["hold_changed", "won"])
    await sweep.run(s.writer, s.ctx, session)
    gone = await s.who("gone")
    assert gone == (set() if not isinstance(both[0], Exception) else {"bob"})


async def test_a_folder_given_access_under_the_mark_is_counted_and_closed_again(s: Source) -> None:
    await closed_box(s)
    await s.writer.apply(s.ctx, [box("box", "ann", version=3)])
    # As a server that does not know the mark leaves it.
    row = await s.row("container", "box")
    async with s.processor.data_store_provider.transaction() as tx:
        await tx.save_ingest_rows(s.org, [dataclasses.replace(row, access_state="unresolved", last_error="not_in_sync")])
    session = await opened(s, "s2")
    await s.writer.apply(s.ctx, named(session, box("other", "ann"), doc("kept", "bob"), doc("gone", "bob")))
    done = await finished(s, session, items=2)
    assert (done["state"], done["hold"]["kinds"]) == ("held", ["containers"])
    await approved(s, session, done)
    assert await s.who("box", "container") == set()


def stopped_at_the_write_s_read(monkeypatch: pytest.MonkeyPatch) -> tuple[asyncio.Event, asyncio.Event]:
    """The next push waits right after its write read the source: the first event says so, the second lets it go on."""
    read_source, reading, go_on, reads = writer._own_app, asyncio.Event(), asyncio.Event(), []

    async def read_then_wait(*args: object) -> object:
        found = await read_source(*args)
        reads.append(1)
        if len(reads) == 2:  # the first looks up what has to be stored; the second is the write's own
            reading.set()
            await go_on.wait()
        return found

    monkeypatch.setattr(writer, "_own_app", read_then_wait)
    return reading, go_on


@pytest.mark.parametrize("behind", [False, True], ids=["row-has-the-round", "row-is-behind"])
async def test_a_push_answered_after_a_full_sync_opened_counts_for_it(
    s: Source, monkeypatch: pytest.MonkeyPatch, behind: bool,
) -> None:
    if behind:
        # An abandoned full sync leaves what is stored a round behind, so sending it again writes the round down.
        await sweep.abort(s.writer, s.ctx, await opened(s, "abandoned"))
    reading, go_on = stopped_at_the_write_s_read(monkeypatch)
    push = asyncio.create_task(s.writer.apply(s.ctx, [doc("gone", "bob")]))
    await asyncio.wait_for(reading.wait(), 20)
    session = await opened(s, "s2")
    go_on.set()
    [outcome] = await push
    assert outcome.error is None
    await s.writer.apply(s.ctx, named(session, box("box", "ann"), doc("kept", "bob")))
    done = await finished(s, session, items=1)
    assert (done["state"], done["removed"], await s.who("gone")) == ("done", 0, {"bob"})


def to_gone(base: int, **grants: tuple) -> AccessChange:
    return AccessChange("item", "gone", base + 1, base, **{"add": (), "remove": (), **grants})


@pytest.mark.parametrize("what", ["adds", "removes", "repeats"])
async def test_an_access_change_accepted_once_a_full_sync_is_open_counts_for_it(s: Source, what: str) -> None:
    await s.writer.apply(s.ctx, [doc("gone", "bob", "ann", access_version=2)])
    change = to_gone(2, add=to("cat")) if what == "adds" else to_gone(2, remove=to("ann"))
    if what == "repeats":
        await s.writer.change_access(s.ctx, [change])
    session = await opened(s)
    [outcome] = await s.writer.change_access(s.ctx, [change])
    assert (outcome.access, outcome.error) == ("unchanged" if what == "repeats" else "applied", None)
    assert (await s.row("item", "gone")).session is None
    await s.writer.apply(s.ctx, named(session, box("box", "ann"), doc("kept", "bob")))
    done = await finished(s, session, items=1)
    assert (done["state"], done["removed"]) == ("done", 0)
    assert await s.who("gone") == ({"ann", "bob", "cat"} if what == "adds" else {"bob"})


async def test_a_refused_access_change_does_not_count_for_a_full_sync(s: Source) -> None:
    session = await opened(s)
    [outcome] = await s.writer.change_access(s.ctx, [to_gone(7, add=to("cat"))])
    assert outcome.error is not None
    await s.writer.apply(s.ctx, named(session, box("box", "ann"), doc("kept", "bob")))
    assert (await finished(s, session, items=1))["removed"] == 1


async def apart(org_id: str, call: object) -> object:
    """``call()`` bound to another organization, as its own request would be."""
    async def bound() -> object:
        with for_org(org_id, job="custom-source-test"):
            return await call()
    return await asyncio.get_running_loop().create_task(bound(), context=contextvars.Context())


@pytest.fixture
async def namesake(s: Source) -> AsyncIterator[Source]:
    """Another organization whose source and people carry the same ids and addresses."""
    other = Source(s.provider)
    other.people = {name: (node, s.people[name][1]) for name, (node, _) in other.people.items()}
    other.accounts = dict(s.accounts)

    async def set_up() -> None:
        await other.seed()
        await other.writer.apply(other.ctx, [box("box", "ann"), doc("kept", "bob"), doc("gone", "bob")])

    try:
        await apart(other.org, set_up)
        yield other
    finally:
        await apart(other.org, other.clean)


@pytest.mark.parametrize("change", ["another-account", "made-anew", "removed"])
@pytest.mark.parametrize("beside", [False, True], ids=["alone", "beside-an-unchanged-entry"])
async def test_a_source_resumed_during_a_push_checks_whose_account_a_person_is(
    s: Source, namesake: Source, monkeypatch: pytest.MonkeyPatch, change: str, beside: bool,
) -> None:
    await sweep.abort(s.writer, s.ctx, await opened(s, "abandoned"))
    await s.set_source(isActive=False)
    reading, go_on = stopped_at_the_write_s_read(monkeypatch)
    sent = [*([doc("kept", "bob")] if beside else []), doc("gone", "bob", "ann", access_version=2)]
    push = asyncio.create_task(s.writer.apply(s.ctx, sent))
    await asyncio.wait_for(reading.wait(), 20)
    ann, account = s.people["ann"]
    if change == "removed":
        await s.provider.delete_nodes_and_edges([ann], "users")
        s.accounts["ann@x.io"] = AddressAnswer(used_before=True)
    else:
        owner, life = ("somebody-else", "life-9") if change == "another-account" else (account, "life-0")
        await s.provider.batch_update_nodes(
            [{"_key": ann, "id": ann, "pushOwnerAccount": owner, "pushOwnerLife": life}], "users",
        )
    await s.set_source(isActive=True)
    go_on.set()
    await push

    async def on_gone(source: Source) -> str:
        async with source.processor.data_store_provider.transaction() as tx:
            node = f"records/{source.id('item', 'gone')}"
            return str(await tx.get_edges_to_node(node, "permission", raise_on_error=True))

    theirs = [node for node, _ in namesake.people.values()]
    for _ in range(2):  # after the change, and with the same grant sent again
        granted = await on_gone(s)
        assert ann not in granted
        assert not [node for node in theirs if node in granted]
        await s.writer.apply(s.ctx, sent)

    async def untouched() -> None:
        assert await namesake.who("gone") == {"bob"}
        assert (await namesake.row("item", "gone")).round == 0
        assert not [node for node, _ in s.people.values() if node in await on_gone(namesake)]

    await apart(namesake.org, untouched)


async def test_a_group_a_folder_and_an_uploaded_file_sent_once_a_full_sync_is_open_stay(s: Source) -> None:
    team = Change("group", "team", version=1, content=Content(title="team"), access=access(1, "none", "cat"))
    shelf = box("shelf", "cat")
    await s.writer.apply(s.ctx, [team, shelf])
    session = await opened(s)
    owner = s.id("item", "gone")
    upload = await s.content.store_inline(s.ctx, owner, body("from a file"))
    s.content.refs[(s.org, s.conn, owner, "ref-1")] = upload.upload_id
    content = Content(title="gone", body=Body("ref", ref="ref-1"))
    file = Change("item", "gone", version=2, content=content, container="box", access=access(1, "none", "bob"))
    outcomes = await s.writer.apply(s.ctx, [team, shelf, file])
    assert [o.error for o in outcomes] == [None] * 3
    sent_within = Change("group", "other", version=1, content=Content(title="other"), access=access(1, "none", "cat"))
    await s.writer.apply(s.ctx, named(session, sent_within, box("box", "ann"), doc("kept", "bob")))
    await sweep.complete(s.writer, s.ctx, session, {"items": 1, "containers": 1, "groups": 1})
    await sweep.run(s.writer, s.ctx, session)
    done = sweep.view(await sweep.read_session(s.writer, s.ctx, session))
    assert (done["state"], done.get("removed"), done.get("emptied")) == ("done", 0, 0), done
    for entity, external_id in (("group", "team"), ("container", "shelf"), ("item", "gone")):
        row = await s.row(entity, external_id)
        assert (row.state, row.last_error) == ("live", None), external_id
    assert await s.who("shelf", "container") == {"cat"}


async def test_a_batch_sent_again_after_it_could_not_be_noted_makes_the_counts_match(
    s: Source, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = await opened(s)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(custom_source_writer=s.writer)))
    decoded = SimpleNamespace(refused=(), changes=(1,))
    # "gone" did not fit what is asked of it, so only the note can tell the full sync that it was sent.
    results = [{"entity": "item", "id": "gone", "error": {"code": "invalid_entry"}}]
    batch = named(session, box("box", "ann"), doc("kept", "bob"))
    await s.writer.apply(s.ctx, batch)
    with monkeypatch.context() as broken:
        broken.setattr(s.writer, "seen_in_session", AsyncMock(side_effect=ConnectionError()))
        with pytest.raises(HTTPException) as failed:
            await router._mark_seen(request, s.ctx, session, decoded, results)
    assert failed.value.status_code == 503
    assert [o.error for o in await s.writer.apply(s.ctx, batch)] == [None, None]
    await router._mark_seen(request, s.ctx, session, decoded, results)
    done = await finished(s, session, items=2)
    assert (done["state"], done["removed"]) == ("done", 0), done


async def after(seconds: float, call: object) -> object:
    await asyncio.sleep(seconds)
    return await call


# At once, the end comes before every push that names the session; later ones let some or all of them be saved.
@pytest.mark.parametrize("later", [0, 0.04, 0.08, 0.12, 0.2])
@pytest.mark.parametrize("end", ["abort", "complete"])
async def test_pushes_crossing_the_end_of_a_full_sync_keep_what_they_send(s: Source, end: str, later: float) -> None:
    session = await opened(s)
    await s.writer.apply(s.ctx, named(session, box("box", "ann")))
    ending = sweep.abort(s.writer, s.ctx, session) if end == "abort" \
        else sweep.complete(s.writer, s.ctx, session, {"items": 1, "containers": 1, "groups": 0})
    plain, _, *sent = await asyncio.gather(
        s.writer.apply(s.ctx, [doc("gone", "bob")]), after(later, ending),
        *(s.writer.apply(s.ctx, named(session, doc("gone", "bob"))) for _ in range(4)), return_exceptions=True,
    )
    assert [o.error for o in plain] == [None]
    for answer in sent:  # saved, or too late for the session
        assert answer.code == "session_closed" if isinstance(answer, RequestRefused) else [o.error for o in answer] == [None]
    await sweep.run(s.writer, s.ctx, session)
    view = sweep.view(await sweep.read_session(s.writer, s.ctx, session))
    if view["state"] == "held":  # complete came before every push that named the session
        view = await approved(s, session, view)
    left = ("aborted", "live") if end == "abort" else ("done", "swept")
    assert (view["state"], (await s.row("item", "kept")).state) == left, view
    assert (await s.row("item", "gone")).state == "live"


async def test_a_row_s_round_never_goes_back(s: Source) -> None:
    await opened(s)
    await s.writer.apply(s.ctx, [doc("kept", "bob")])
    held_row = await s.row("item", "kept")
    assert held_row.round == 1
    # As a save from a read made before the round was raised.
    async with s.processor.data_store_provider.transaction() as tx:
        await tx.save_ingest_rows(s.org, [dataclasses.replace(held_row, round=0)])
    assert (await s.row("item", "kept")).round == 1


async def test_an_unchanged_push_takes_the_source_s_lock_only_to_write_a_new_round_down(s: Source) -> None:
    async def taken() -> int:
        # Every write of the source under its lock counts one here.
        before = (await s.provider.get_document(s.conn, "apps"))["ingestSeq"]
        await s.writer.apply(s.ctx, [box("box", "ann"), doc("kept", "bob"), doc("gone", "bob")])
        return (await s.provider.get_document(s.conn, "apps"))["ingestSeq"] - before

    assert await taken() == 0
    await sweep.abort(s.writer, s.ctx, await opened(s, "abandoned"))
    assert [await taken(), await taken()] == [1, 0]
