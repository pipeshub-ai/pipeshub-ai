"""The same file has the same upload id every time, so what is under way for one life of it must not touch the next;
and what an item holds is stored once, and not lost."""
from __future__ import annotations

import asyncio

import pytest

from app.connectors.sources.custom_source import cleanup
from app.connectors.sources.custom_source.content import Content, Ready, Waiting
from app.connectors.sources.custom_source.contract import LIMITS
from app.connectors.sources.custom_source.model import Body
from app.services.graph_db.ingest_rows import UploadRow
from tests.unit.connectors.sources.custom_source.test_cleanup import sweep
from tests.unit.connectors.sources.custom_source.test_content import (
    checked,
    keep,
    refused,
    uploaded,
)
from tests.unit.connectors.sources.custom_source.upload_fakes import (
    DAY,
    LEASE,
    MINUTE,
    Killed,
    World,
    context,
    entry,
    owner,
)


def copies(world: World) -> set[str]:
    return set(world.storage.copies.values())


async def used_again(world: World) -> str:
    """The same file, sent, checked and attached to its item. Answers the document it names."""
    ready = await checked(world)
    await keep(world, ready.upload_id)
    return world.rows.uploads["o1", ready.upload_id].document_id


async def expire(world: World) -> None:
    world.now += DAY + MINUTE
    await sweep(world)


async def test_a_copy_that_finishes_after_its_upload_expired_leaves_the_next_one_alone() -> None:
    world = World()
    waiting = await uploaded(world)
    document: list[str] = []

    async def meanwhile() -> None:
        await expire(world)
        document.append(await used_again(world))

    world.storage.during_copy = meanwhile
    [late] = await world.content.finish(context(), [waiting.upload_id])

    assert late.code in ("not_uploaded", "upload_not_found")
    assert copies(world) == set(document)


async def test_an_answer_that_comes_after_its_upload_expired_is_not_given_to_the_next_one() -> None:
    world = World()
    waiting = await uploaded(world)

    async def meanwhile() -> None:
        await expire(world)
        await uploaded(world)

    world.storage.after_ready = meanwhile
    [late] = await world.content.finish(context(), [waiting.upload_id])

    assert late.code == "upload_not_found"
    assert world.states() == ["waiting"]
    [ready] = await world.content.finish(context(), [waiting.upload_id])
    await keep(world, ready.upload_id)
    assert copies(world) == {world.rows.uploads["o1", ready.upload_id].document_id}


async def test_a_clean_up_that_stalled_does_not_delete_the_next_one() -> None:
    world = World()
    await checked(world)
    world.now += DAY + MINUTE
    real = world.storage.delete
    document: list[str] = []

    async def stalls(org_id: str, **body: object) -> None:
        world.storage.delete = real
        await sweep(world, orgs=["o1"])  # another run does the work, and the file is used again
        document.append(await used_again(world))
        await real(org_id, **body)

    world.storage.delete = stalls
    await sweep(world)

    assert copies(world) == set(document)
    states = {r.upload_id[:3]: r.state for r in world.rows.uploads.values()}
    assert states["up_"] == "kept" and states["doc"] == "kept"


async def test_a_stalled_clean_up_leaves_the_row_of_the_next_one() -> None:
    world = World()
    await checked(world)
    world.now += DAY + MINUTE
    real = world.storage.delete
    later: list[str] = []

    async def stalls(org_id: str, **body: object) -> None:
        world.storage.delete = real
        await sweep(world, orgs=["o1"])
        waiting = await uploaded(world)
        await world.content.abort(context(), [waiting.upload_id])
        later.append(waiting.upload_id)
        await real(org_id, **body)

    world.storage.delete = stalls
    await sweep(world)

    assert ("o1", later[0]) in world.rows.uploads, "its link still writes, so its row has to stay"


async def test_keep_takes_only_the_document_it_was_told() -> None:
    world = World()
    ready = await checked(world)
    with pytest.raises(RuntimeError, match="not ready"):
        async with world.graph.transaction() as tx:
            await world.content.keep(tx, "o1", "s1", ready.upload_id, "another")
    assert world.states() == ["ready"]


# -- stored once ---------------------------------------------------------------------------------------------------


async def test_what_was_sent_goes_once_it_is_checked_and_again_after_the_link_ends() -> None:
    world = World()
    waiting = await uploaded(world)
    [ready] = await world.content.finish(context(), [waiting.upload_id])
    assert world.storage.sent == {}
    await keep(world, ready.upload_id)
    world.storage.sent[waiting.url] = b"hello"  # the link still writes

    await sweep(world)
    assert world.storage.sent, "not before the link has ended"
    world.now += 25 * MINUTE
    await sweep(world)

    assert world.storage.sent == {} and len(world.storage.copies) == 1
    assert world.states() == ["kept", "kept"]


async def test_kept_inline_files_are_stored_once() -> None:
    world = World()
    for n in range(5):
        stored = await world.content.store_inline(context(), owner(f"i{n}"), Body("text", "text/plain", f"t{n}"))
        async with world.graph.transaction() as tx:
            await world.content.keep(tx, "o1", "s1", stored.upload_id, stored.document_id)
    for _ in range(3):
        world.now += 10 * DAY
        await sweep(world)
    assert world.storage.sent == {} and len(world.storage.copies) == 5


# -- a copy whose maker died -----------------------------------------------------------------------------------------


async def test_the_same_text_goes_through_once_the_time_of_the_copy_that_died_is_over() -> None:
    world = World()
    body = Body("text", "text/plain", "hello")

    async def dies() -> None:
        raise Killed

    world.storage.during_copy = dies
    with pytest.raises(Killed):
        await world.content.store_inline(context(), owner("a"), body)
    world.now += LEASE - MINUTE
    assert await refused(world.content.store_inline(context(), owner("a"), body)) == "server_busy"

    world.now += MINUTE
    stored = await world.content.store_inline(context(), owner("a"), body)

    assert copies(world) == {stored.document_id} and world.states() == ["ready"] and world.storage.sent == {}
    assert await world.content.store_inline(context(), owner("a"), body) == stored


# -- a file its item already holds ---------------------------------------------------------------------------------


async def test_a_ref_for_a_file_the_item_holds_answers_as_before_and_keeps_it() -> None:
    world = World()
    ready = await checked(world)
    first = await world.content.read_ref(context(), owner("a"), ready.content_ref)
    assert (first.name, first.mime_type, first.size) == ("a.txt", "text/plain", 5)
    async with world.graph.transaction() as tx:
        await world.content.keep(tx, "o1", "s1", first.upload_id, first.document_id)

    world.now += 3 * DAY  # the answer to the push was lost, long ago
    [again] = await world.content.finish(context(), [first.upload_id])
    assert isinstance(again, Ready)
    second = await world.content.read_ref(context(), owner("a"), again.content_ref)
    assert second == first

    def held() -> list[str]:
        return sorted(r.state for r in world.rows.uploads.values() if not r.upload_id.startswith("tmp_"))

    # pushed again: keeping what is held succeeds, and dropping "the old file", which is this one, does nothing
    async with world.graph.transaction() as tx:
        await world.content.keep(tx, "o1", "s1", second.upload_id, second.document_id)
        await world.content.release(tx, "o1", "s1", second.document_id)
    assert held() == ["kept", "kept"] and len(world.storage.copies) == 1
    # a later delete of the item does drop it
    async with world.graph.transaction() as tx:
        await world.content.release(tx, "o1", "s1", second.document_id)
    assert held() == ["removing"]


# -- limits --------------------------------------------------------------------------------------------------------


def removing(world: World, count: int, source: str) -> None:
    for n in range(count):
        row = UploadRow(
            "o1", source, f"up_old{source}{n}", "o", "removing", world.now, world.now - DAY - 1, size=10**9,
        )
        world.rows.uploads["o1", row.upload_id] = row


async def test_files_on_their_way_out_do_not_count(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    monkeypatch.setitem(LIMITS, "unfinishedUploads", 2)
    removing(world, 60, "s2")
    removing(world, 60, "s1")

    assert [type(r) for r in await world.content.start(context(), [entry()])] == [Waiting]
    await world.content.store_inline(context(), owner("b"), Body("text", "text/plain", "x"))


async def test_clean_up_goes_on_while_a_page_is_full(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    monkeypatch.setattr(cleanup, "_UPLOADS_PAGE", 3)
    removing(world, 20, "s1")
    await sweep(world)
    assert world.rows.uploads == {}


async def test_a_dry_run_of_a_full_page_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    monkeypatch.setattr(cleanup, "_UPLOADS_PAGE", 3)
    removing(world, 20, "s1")
    assert len(await asyncio.wait_for(sweep(world, dry_run=True), 5)) < 5
    assert len(world.rows.uploads) == 20


async def test_one_walk_of_many_orgs_takes_few_batches() -> None:
    world = World()
    assert len(await sweep(world, orgs=[f"o{n:04}" for n in range(1000)])) <= 40


async def test_the_totals_are_read_once_per_request() -> None:
    world = World()
    ctx = context()
    for n in range(20):
        await world.content.store_inline(ctx, owner(f"i{n}"), Body("text", "text/plain", f"t{n}"))
    assert world.rows.totals_read == [("o1", "s1"), ("o1", None)]
    world.rows.totals_read.clear()
    await world.content.start(context(), [entry(f"c{n}") for n in range(20)])
    assert world.rows.totals_read == [("o1", "s1"), ("o1", None)]


async def test_what_a_request_has_added_counts_against_it(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    monkeypatch.setitem(LIMITS, "unfinishedUploads", 2)
    ctx = context()
    for n in range(2):
        await world.content.store_inline(ctx, owner(f"i{n}"), Body("text", "text/plain", f"t{n}"))
    assert await refused(world.content.store_inline(ctx, owner("i2"), Body("text", "text/plain", "t2"))) == "server_busy"


# -- smaller -------------------------------------------------------------------------------------------------------


async def test_one_refusal_of_storage_answers_that_file_only() -> None:
    world = World()
    first = await uploaded(world, external_id="a")
    second = await uploaded(world, external_id="b")
    world.storage.refuse = {first.upload_id: 422}

    results = await world.content.finish(context(), [first.upload_id, second.upload_id])
    assert [getattr(r, "code", None) for r in results] == ["not_uploaded", None]
    results = await world.content.start(context(), [entry("a"), entry("c")])
    assert [getattr(r, "code", None) for r in results] == ["not_uploaded", None]


async def test_a_text_that_changes_back_and_forth_is_never_refused() -> None:
    world = World()
    held = None
    for n in range(20):
        stored = await world.content.store_inline(context(), owner("a"), Body("text", "text/plain", "AB"[n % 2]))
        async with world.graph.transaction() as tx:
            await world.content.keep(tx, "o1", "s1", stored.upload_id, stored.document_id)
            if held is not None:
                await world.content.release(tx, "o1", "s1", held)
        held = stored.document_id


async def test_an_abort_answers_in_its_time_however_slow_storage_is() -> None:
    world = World()
    ids = [(await uploaded(world, external_id=f"a{n}")).upload_id for n in range(30)]

    async def never(*_: object, **__: object) -> None:
        await asyncio.sleep(60)

    world.storage.delete = never
    world.content._budget = 0.1

    results = await asyncio.wait_for(world.content.abort(context(), ids), 5)

    assert len(results) == 30 and world.states() == ["removing"] * 30


async def test_an_upload_clean_up_cannot_claim_is_put_off(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    await checked(world)
    world.now += DAY + MINUTE

    real = Content.hold

    async def fails(self: Content, tx: object, row: UploadRow) -> None:
        monkeypatch.setattr(Content, "hold", real)
        raise RuntimeError("the store")

    monkeypatch.setattr(Content, "hold", fails)
    await sweep(world, orgs=["o1"])

    [row] = world.rows.uploads.values()
    assert row.state == "removing" and row.updated_at > world.now - DAY, "so it does not hold up the next page"


async def test_clean_up_leaves_an_upload_renewed_while_it_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    waiting = await uploaded(world)
    world.now += DAY + MINUTE
    async def fails_after_a_renewal(*_: object) -> int:
        await uploaded(world)  # the client asks again; clean-up's own transaction loses to it
        raise RuntimeError("write conflict")

    monkeypatch.setattr(cleanup.CustomSourceCleanupTask, "_upload", fails_after_a_renewal)
    await sweep(world, orgs=["o1"])

    assert world.states() == ["waiting"]
    [ready] = await world.content.finish(context(), [waiting.upload_id])
    assert isinstance(ready, Ready)


async def test_one_context_is_not_refused_for_what_it_has_since_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    monkeypatch.setitem(LIMITS, "unfinishedUploads", 2)
    ctx = context()
    for n in range(5):
        stored = await world.content.store_inline(ctx, owner(f"i{n}"), Body("text", "text/plain", f"t{n}"))
        async with world.graph.transaction() as tx:
            await world.content.keep(tx, "o1", "s1", stored.upload_id, stored.document_id)
