"""An item whose text was replaced waits to be indexed again, and until then its earlier text answers searches. Whoever
gets access with or after the new text never sees the earlier one: every change arrives over the push routes (or by an
account that opens), and the new reader looks while the item waits.
"""
from __future__ import annotations

import asyncio
import contextlib
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import connectors_main
from app.config.constants.arangodb import CollectionNames as C
from app.connectors.core.base.data_store.graph_data_store import (
    GraphDataStore,
    GraphTransactionStore,
)
from app.connectors.sources.custom_source import busy, old_text, rules
from app.connectors.sources.custom_source.push_addresses import AddressAnswer
from app.core.org_context import for_org
from app.exceptions.indexing_exceptions import SupersededRun
from app.harness.knowledge.service import Caller, KnowledgePublications
from app.modules.indexing.connector_off_events import begin_run_revision
from app.modules.indexing.replaced_content import write_end
from app.services.graph_db.common.record_visibility import (
    INDEXED_REVISION,
    is_readable_record,
)
from app.services.graph_db.conditions import EQ, Cond
from app.services.graph_db.ingest_rows import RowKey, ingest_rows_for
from harness_core.knowledge.publications import Audience, PublicationDraft
from tests.integration.graph_db.replaced_content_contract import Run
from tests.integration.graph_db.test_custom_source_doors import (
    d,  # noqa: F401 - the fixture
)
from tests.integration.graph_db.test_custom_source_push_routes import (  # noqa: F401 - source: the fixture
    Source,
    logger,
    source,
)
from tests.integration.graph_db.test_custom_source_writer import (
    Content_,
    as_indexed,
    box,
    doc,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from harness_core.knowledge.publications import Principal
    from tests.integration.graph_db.test_custom_source_doors import Doored

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


def access(version: int, *names: str, inherit: str = "none", **more: object) -> dict:
    grants = [{"type": "user", "email": f"{name}@x.io"} for name in names]
    combine = {} if inherit == "none" else {"combine": "any"}
    return {"version": version, "inheritFrom": inherit, "grants": grants, **combine, **more}


class Pushed:
    """The source behind its routes, with a stand-in for the file storage."""

    def __init__(self, source: Source) -> None:  # noqa: F811
        self.source, self.world = source, source.world
        self.provider = source.world.provider
        connectors_main.app.state.custom_source_writer._content = Content_(GraphDataStore(logger, self.provider))

    def id(self, external_id: str, entity: str = "item") -> str:
        return rules.internal_id(self.world.org, self.world.conn, entity, external_id)

    async def send(self, path: str, **body: object) -> None:
        answer = await self.source.send("POST", path, body)
        assert answer.status_code == 200 and answer.json()["failed"] == 0, answer.text

    async def boxes(self, *boxes: dict) -> None:
        await self.send("/containers", containers=[{"name": b["id"], **b} for b in boxes])

    async def item(self, version: int, text: str | None = None, *, id: str = "doc", **more: Any) -> None:  # noqa: A002, ANN401
        content = {} if text is None else {"content": {"text": text}}
        self.world.made[C.RECORDS.value].add(self.id(id))  # also when the request fails halfway
        await self.send("/items", items=[{"id": id, "version": version, "title": id, **content, **more}])

    async def record(self, external_id: str = "doc") -> dict:
        return await self.provider.get_document(self.id(external_id), C.RECORDS.value)

    async def indexed(self, external_id: str = "doc") -> None:
        """The run of the item's text ends well."""
        key, record = self.id(external_id), await self.record(external_id)
        await self.provider.batch_update_nodes([{
            "_key": key, "id": key, "virtualRecordId": f"v-{key}", "indexingStatus": "COMPLETED", "hasIndexedCopy": True,
            INDEXED_REVISION: record["externalRevisionId"],
        }], C.RECORDS.value)

    async def sees(self, external_id: str = "doc") -> set[str]:
        """Who gets the stored text of the item, by a search and by opening it: the same people."""
        ways = await self.ways(external_id)
        assert ways["search"] == ways["opening"], ways
        return ways["search"]

    async def ways(self, external_id: str = "doc") -> dict[str, set[str]]:
        """Who gets it by each way. They are read one after the other: beside a write the two may differ."""
        key, ways = self.id(external_id), {"search": set(), "opening": set()}
        for name, (user_key, user_id) in self.world.people.items():
            searched = await self.provider.get_accessible_virtual_record_ids(user_id, self.world.org)
            may_open = key in (await self.provider.check_access(user_key, self.world.org, node_ids=[key])).node_ids
            # The text is looked at last: access that is there already meets whatever text is still readable.
            if key in searched.values():
                ways["search"].add(name)
            if may_open and is_readable_record(await self.record(external_id)):
                ways["opening"].add(name)
        return ways


@pytest.fixture
async def p(source: Source) -> Pushed:  # noqa: F811
    """An indexed item that ann reads, in ``box`` and under nothing; ``other`` is a container bob reads."""
    pushed = Pushed(source)
    await pushed.boxes({"id": "box", "version": 1, "access": access(1)},
                       {"id": "other", "version": 1, "access": access(1, "bob")})
    await pushed.item(1, "first text", container="box", access=access(1, "ann"))
    await pushed.indexed()
    assert await pushed.sees() == {"ann"}
    return pushed


async def test_a_text_replaced_alone_leaves_the_earlier_one_to_its_readers(p: Pushed) -> None:
    await p.item(2, "second text", container="box", access=access(2, "ann"))
    assert await p.sees() == {"ann"}
    await p.item(3, "third text", container="box", access=access(3, "ann"))
    assert await p.sees() == {"ann"}
    await p.boxes({"id": "box", "version": 2, "name": "Renamed", "access": access(2)})
    await p.boxes({"id": "new", "version": 1, "access": access(1, "bob")})
    assert await p.sees() == {"ann"}, "neither a new container nor a new name lets anybody in"


WITH_THE_TEXT = {
    "a grant": {"container": "box", "access": access(2, "ann", "bob")},
    "another list": {"container": "box", "access": access(2, "bob")},
    "inheritance and place": {"container": "other", "access": access(2, "ann", inherit="container")},
}


@pytest.mark.parametrize("change", WITH_THE_TEXT)
async def test_who_comes_with_the_new_text_waits_for_it(p: Pushed, change: str) -> None:
    await p.item(2, "second text", **WITH_THE_TEXT[change])
    assert await p.sees() == set()
    await p.item(3, "third text", **{**WITH_THE_TEXT[change], "access": {**WITH_THE_TEXT[change]["access"], "version": 3}})
    assert await p.sees() == set(), "a later text brought the earlier one back"
    await p.indexed()
    assert "bob" in await p.sees()


async def _list(p: Pushed) -> None:
    await p.send("/items/access", items=[{"id": "doc", "access": access(3, "ann", "bob")}])


async def _one_more(p: Pushed) -> None:
    await p.send("/access/changes", changes=[
        {"entity": "item", "id": "doc", "version": 3, "baseVersion": 2, "add": [{"type": "user", "email": "bob@x.io"}]}])


async def _place(p: Pushed) -> None:
    await p.item(3, container="other", access=access(3, "ann", inherit="container"))


@pytest.mark.parametrize("change", [_list, _one_more, _place])
async def test_who_comes_while_the_new_text_waits_waits_too(p: Pushed, change: Callable[[Pushed], Awaitable[None]]) -> None:
    await p.item(2, "second text", container="box", access=access(2, "ann"))
    assert await p.sees() == {"ann"}
    await change(p)
    assert "bob" in await p.world.readers(p.id("doc")), "the change let nobody in"
    assert await p.sees() == set()
    await p.indexed()
    assert "bob" in await p.sees()


async def test_a_run_that_fails_leaves_the_earlier_text_hidden(p: Pushed) -> None:
    await p.item(2, "second text", container="box", access=access(2, "ann", "bob"))
    record = await p.record()
    begin_run_revision({**record, "_key": p.id("doc")})
    assert await write_end(p.provider, p.id("doc"), {"indexingStatus": "FAILED", "reason": "unreadable"})
    assert await p.sees() == set()
    assert (await p.record())["reason"] == "unreadable"


# -- from above ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("later", [False, True], ids=["with-the-text", "after-it"])
async def test_a_text_that_comes_back_waits_for_its_own_run(p: Pushed, later: bool) -> None:
    """The run of the text in between may have written over the stored copy, so the copy is not taken for the first text's."""
    first = (await p.record())["externalRevisionId"]
    await p.item(2, "second text", container="box", access=access(2, "ann"))
    if later:
        await p.item(3, "first text", container="box", access=access(3, "ann"))
        assert await p.sees() == {"ann"}, "nobody new: the copy stays"
        await p.send("/items/access", items=[{"id": "doc", "access": access(4, "ann", "bob")}])
    else:
        await p.item(3, "first text", container="box", access=access(3, "ann", "bob"))
    assert (await p.record())["externalRevisionId"] == first, "the same text has the same revision"
    assert "bob" in await p.world.readers(p.id("doc"))
    assert await p.sees() == set()
    await p.indexed()
    assert await p.sees() == {"ann", "bob"}


async def test_a_text_that_comes_back_is_not_published_before_its_own_run(p: Pushed) -> None:
    await p.item(2, "second text", container="box", access=access(2, "ann"))
    await p.item(3, "first text", container="box", access=access(3, "ann"))
    service, bob = await _published(p, f"{C.APPS.value}/{p.world.conn}")
    assert await service.published_map(bob) == {}
    await p.indexed()
    assert len(await service.published_map(bob)) == 1


async def _box_opens(p: Pushed) -> None:
    await p.boxes({"id": "box", "version": 5, "access": access(5, "bob")})


async def _outer_opens(p: Pushed) -> None:
    await p.boxes({"id": "outer", "version": 5, "access": access(5, "bob")})


async def _outer_gets_one(p: Pushed) -> None:
    await p.send("/access/changes", changes=[
        {"entity": "container", "id": "outer", "version": 5, "baseVersion": 1, "add": [{"type": "user", "email": "bob@x.io"}]}])


async def _box_moves(p: Pushed) -> None:
    await p.boxes({"id": "box", "version": 5, "parent": "other", "access": access(5, inherit="parent")})


@pytest.mark.parametrize("change", [_box_opens, _outer_opens, _outer_gets_one, _box_moves])
async def test_who_comes_through_a_container_waits_too(p: Pushed, change: Callable[[Pushed], Awaitable[None]]) -> None:
    await p.boxes({"id": "outer", "version": 1, "access": access(1)})
    await p.boxes({"id": "box", "version": 2, "parent": "outer", "access": access(2, inherit="parent")})
    await p.item(2, container="box", access=access(2, "ann", inherit="container"))
    await p.indexed()
    await p.item(3, "second text", container="box", access=access(3, "ann", inherit="container"))
    assert await p.sees() == {"ann"}
    await change(p)
    assert "bob" in await p.world.readers(p.id("doc")), "the change let nobody in"
    assert await p.sees() == set()
    await p.indexed()
    assert await p.sees() == {"ann", "bob"}


async def test_who_comes_through_the_item_above_waits_too(p: Pushed) -> None:
    child = {"id": "child", "container": "box", "parent": "doc"}
    await p.item(1, "first text", **child, access=access(1, inherit="parent"))
    await p.indexed("child")
    await p.item(2, "second text", **child, access=access(2, inherit="parent"))
    assert await p.sees("child") == {"ann"}
    await p.send("/items/access", items=[{"id": "doc", "access": access(3, "ann", "bob")}])
    assert "bob" in await p.world.readers(p.id("child"))
    assert await p.sees("child") == set()


async def test_only_the_source_whose_access_changed_loses_its_earlier_texts(p: Pushed) -> None:
    """Also when more items wait than one transaction hides, and one is saved between the last page and the change."""
    patch = pytest.MonkeyPatch()
    names = [f"n{i}" for i in range(5)]
    for name in names:
        await p.item(1, "first text", id=name, container="box", access=access(1, "ann", inherit="container"))
        await p.indexed(name)
        await p.item(2, "second text", id=name, container="box", access=access(2, "ann", inherit="container"))
        assert await p.sees(name) == {"ann"}, name
    await p.item(1, "first text", id="late", container="box", access=access(1, "ann", inherit="container"))
    await p.indexed("late")
    drained, real = [], old_text.drain

    async def then_a_save(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        await real(*args, **kwargs)
        if not drained:
            drained.append(1)
            await p.item(2, "second text", id="late", container="box", access=access(2, "ann", inherit="container"))
            assert await p.sees("late") == {"ann"}, "the save did not leave its earlier text readable"

    patch.setattr(old_text, "PAGE", 2)
    patch.setattr(old_text, "drain", then_a_save)
    try:
        await _box_opens(p)
    finally:
        patch.undo()
    assert drained
    for name in (*names, "late"):
        assert "bob" in await p.world.readers(p.id(name))
        assert await p.sees(name) == set(), name


async def test_a_push_that_first_hides_many_earlier_texts_is_saved(p: Pushed) -> None:
    """Hiding them is progress, not waiting for a held row: the push goes on although no refused try is allowed at all."""
    names = [f"n{i}" for i in range(5)]
    for name in names:
        await p.item(1, "first text", id=name, container="box", access=access(1, "ann", inherit="container"))
        await p.indexed(name)
        await p.item(2, "second text", id=name, container="box", access=access(2, "ann", inherit="container"))
        assert await p.sees(name) == {"ann"}, name
    drains, real = [], old_text.drain

    async def slowly(*args: Any, until: float, **kwargs: Any) -> None:  # noqa: ANN401
        drains.append(until - time.monotonic())
        await asyncio.sleep(2)
        await real(*args, until=until, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(old_text, "PAGE", 2)
        patch.setattr(old_text, "drain", slowly)
        patch.setattr(busy, "SECONDS", 0.0)
        began = time.monotonic()
        await _box_opens(p)
        took = time.monotonic() - began
    assert len(drains) == 1
    assert 2 <= took < drains[0], "saved after the drain, before the time of the push was over"
    for name in names:
        assert "bob" in await p.world.readers(p.id(name))
        assert await p.sees(name) == set(), name


async def test_a_held_row_of_an_earlier_text_keeps_no_push_waiting(p: Pushed) -> None:
    """Held longer than a push may wait: it is answered in time, to be sent again, and has changed nothing. Neo4j refuses
    nothing, it waits inside the database until the row is free: there the push is saved then."""
    names = [f"n{i}" for i in range(3)]
    for name in names:
        await p.item(1, "first text", id=name, container="box", access=access(1, "ann", inherit="container"))
        await p.indexed(name)
        await p.item(2, "second text", id=name, container="box", access=access(2, "ann", inherit="container"))
        assert await p.sees(name) == {"ann"}, name
    store = GraphDataStore(logger, p.provider)
    rows = [RowKey(p.id(name), "item", name) for name in names]
    is_held, free = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        async with store.transaction(explicit=True) as tx:
            await tx.lock_ingest_rows(p.world.org, p.world.conn, rows)
            is_held.set()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(free.wait(), 60 if refuses else 5)

    async def state() -> tuple:
        node = p.id("box", "container")
        async with store.transaction() as tx:
            found = await ingest_rows_for(p.provider).read_rows(tx.txn, p.world.org, p.world.conn, [node])
        return found[node], await p.provider.get_document(node, C.RECORD_GROUPS.value)

    refuses = type(p.provider).__name__ != "Neo4jProvider"
    holder = asyncio.create_task(hold())
    await is_held.wait()
    box = {"id": "box", "name": "renamed", "version": 5, "access": access(5, "bob")}
    before = await state()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(old_text, "PAGE", 2)
        began = time.monotonic()
        answer = await p.source.send("POST", "/containers", {"containers": [box]})
        took = time.monotonic() - began
        if refuses:
            assert took < 30, answer.text
            [result] = answer.json()["results"]
            assert "not_processed" in str(result), result
            assert "'retryable': True" in str(result), result
            assert answer.json()["failed"] == 1
            assert await state() == before, "nothing of it is stored"
            for name in names:
                assert "bob" not in await p.world.readers(p.id(name))
                assert await p.sees(name) == {"ann"}, name
        free.set()
        await holder
        await p.send("/containers", containers=[box])
    stored = await state()
    assert (stored[0].version, stored[1]["groupName"]) == (5, "renamed")
    for name in names:
        assert "bob" in await p.world.readers(p.id(name))
        assert await p.sees(name) == set(), name


@pytest.mark.parametrize("first", ["doc", "box", None, None, None])
async def test_a_text_and_a_change_above_it_saved_at_once(p: Pushed, first: str | None) -> None:
    """``first``: whose save is under way when the other one is sent; None sends both together."""
    await p.item(2, container="box", access=access(2, "ann", inherit="container"))
    await p.indexed()
    seen: list[set[str]] = []
    real, saved, under_way = GraphTransactionStore.save_ingest_rows, [], asyncio.Event()

    async def save(self: Any, org_id: str, rows: Any) -> None:  # noqa: ANN401
        """A save holds the source from before its rows to the commit, so the last one to write them was the second."""
        saved.extend(r.external_id for r in rows)
        under_way.set()
        await real(self, org_id, rows)

    async def when_the_other_is_under_way(work: Awaitable[None]) -> None:
        await under_way.wait()
        await work

    async def look(done: asyncio.Event) -> None:
        while not done.is_set():
            first = (await p.record()).get("externalRevisionId")
            now = set().union(*(await p.ways()).values())
            if first != old and "bob" in now:
                seen.append(now)

    old, done = (await p.record())["externalRevisionId"], asyncio.Event()
    looking = asyncio.create_task(look(done))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(GraphTransactionStore, "save_ingest_rows", save)
        works = {"doc": p.item(3, "second text", container="box", access=access(3, "ann", inherit="container")), "box": _box_opens(p)}
        await asyncio.gather(*(
            work if first in (None, name) else when_the_other_is_under_way(work) for name, work in works.items()))
    done.set()
    await looking
    record = await p.record()
    assert record["externalRevisionId"] != old
    assert (await p.world.readers(p.id("doc"))) == {"ann", "bob"}
    assert first in (None, saved[0])
    assert set(saved) == {"doc", "box"}
    if saved[-1] == "box":
        assert not seen, "bob came after the new text and was given the old one"
        assert await p.sees() == set()
    else:
        assert saved[-1] == "doc"
        assert await p.sees() == {"ann", "bob"}, "bob had the old text while it was the current one"


async def test_a_run_that_ends_during_the_save_is_seen_by_it(p: Pushed) -> None:
    await p.item(1, "first text", id="slow", container="box", access=access(1, "ann", inherit="container"))
    key = p.id("slow")
    revision = (await p.record("slow"))["externalRevisionId"]
    real, ends = GraphTransactionStore.get_record_by_key, []

    async def run_ends() -> None:
        await p.provider.update_node_fields_if(key, C.RECORDS.value, {
            "virtualRecordId": f"v-{key}", "indexingStatus": "COMPLETED", "hasIndexedCopy": True, INDEXED_REVISION: revision,
        }, [Cond("externalRevisionId", EQ, revision)])

    async def then_the_run_ends(self: Any, record_key: str, **kwargs: Any) -> Any:  # noqa: ANN401
        found = await real(self, record_key, **kwargs)
        if record_key == key and not ends:
            ends.append(asyncio.create_task(run_ends()))
            await asyncio.wait(ends, timeout=1)
        return found

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(GraphTransactionStore, "get_record_by_key", then_the_run_ends)
        await p.item(2, "second text", id="slow", container="box", access=access(2, "ann", inherit="container"))
        failed = await asyncio.gather(*ends, return_exceptions=True)
    assert ends
    for error in failed:  # the run may lose the rows to the push, and nothing else
        assert error is None or p.provider.is_write_conflict(error), error
    await _box_opens(p)
    assert "bob" in await p.world.readers(key)
    assert await p.sees("slow") == set()


async def test_an_earlier_text_parsed_on_demand_is_gone_with_the_new_one(p: Pushed) -> None:
    await p.item(1, "first text", id="asked", container="box", access=access(1, "ann"))
    key, sha = p.id("asked"), "ab" * 32
    stored = {"_key": key, "id": key, "virtualRecordId": f"v-{key}", "contentRev": sha[:16], "parseNowRev": sha[:16],
              "parseNowStatus": "STORED"}
    await p.provider.batch_update_nodes([{**stored, "externalRevisionId": sha}], C.RECORDS.value)
    # Parsed and not indexed: it can be opened, and a search does not find it.
    assert await p.ways("asked") == {"search": set(), "opening": {"ann"}}
    await p.item(2, "second text", id="asked", container="box", access=access(2, "ann", "bob"))
    assert await p.sees("asked") == set()
    # The run that parsed the earlier text ends only now.
    await p.provider.batch_update_nodes([stored], C.RECORDS.value)
    assert await p.sees("asked") == set()


# -- a run that still works on the earlier text ---------------------------------------------------------------------


async def _reads(p: Pushed) -> Run:
    """A run that has read the item as it is now."""
    key = p.id("doc")
    run = Run(SimpleNamespace(provider=p.provider, org=p.world.org), key)
    run.context.run(begin_run_revision, {"_key": key, "externalRevisionId": (await p.record())["externalRevisionId"]})
    return run


@pytest.mark.parametrize("at_once", [False, True], ids=["save-first", "at-once"])
@pytest.mark.parametrize("ends", ["indexed", "failed"])
async def test_an_item_replaced_with_new_readers_while_its_run_works(p: Pushed, ends: str, at_once: bool) -> None:
    """Text and readers change while the run of the second text works. bob never gets the first or the second text, whatever
    that run's end, and gets the third as soon as its own run is done."""
    await p.item(2, "second text", container="box", access=access(2, "ann"))
    second = (await p.record())["externalRevisionId"]
    run, wrong, over = await _reads(p), [], asyncio.Event()

    async def end() -> None:
        if ends == "indexed":
            with contextlib.suppress(SupersededRun):
                await run.finish()
            return
        begin_run_revision({"_key": p.id("doc"), "externalRevisionId": second})
        with for_org(p.world.org, job="old-text-test"):
            await write_end(p.provider, p.id("doc"), {"indexingStatus": "FAILED", "reason": "unreadable"})

    async def look() -> None:
        while not over.is_set():
            if "bob" in set().union(*(await p.ways()).values()):
                wrong.append(await p.record())

    async def save() -> None:
        await p.item(3, "third text", container="box", access=access(3, "ann", "bob"))

    looking = asyncio.create_task(look())
    if at_once:
        await asyncio.gather(save(), end())
    else:
        await save()
        await end()
    over.set()
    await looking
    assert not wrong
    assert "bob" in await p.world.readers(p.id("doc"))
    assert await p.sees() == set()

    assert await (await _reads(p)).finish()
    stored = await p.record()
    assert stored["indexingStatus"] == "COMPLETED"
    assert stored[INDEXED_REVISION] == stored["externalRevisionId"] != second
    assert await p.sees() == {"ann", "bob"}


async def test_a_rebuild_from_the_stored_copy_brings_no_earlier_text_back(p: Pushed) -> None:
    """The search index is built again from what is stored, which for a waiting item is its earlier text."""
    async def rebuilt() -> bool:
        run = await _reads(p)
        finish = run.sink._update_indexing_status

        async def from_the_copy(ctx: Any) -> bool:  # noqa: ANN401
            ctx.settings["skip_blob"] = True
            return await finish(ctx)

        run.sink._update_indexing_status = from_the_copy
        try:
            return await run.finish()
        except SupersededRun:
            return False

    assert await rebuilt(), "an item whose stored copy is of its own text is finished by it"
    await p.item(2, "second text", container="box", access=access(2, "ann"))
    assert not await rebuilt()
    assert await p.sees() == {"ann"}
    assert (await p.record())["indexingStatus"] != "COMPLETED"
    await p.item(3, "third text", container="box", access=access(3, "ann", "bob"))
    assert not await rebuilt()
    assert await p.sees() == set()
    await p.indexed()
    assert await p.sees() == {"ann", "bob"}


# -- publications ----------------------------------------------------------------------------------------------------


async def _published(p: Pushed, *containers: str, reader: str = "bob") -> tuple[KnowledgePublications, Principal]:
    """The containers published by ann, who reads the item, to the whole organisation."""
    service = KnowledgePublications(p.provider, MagicMock(), now_ms=lambda: 1_000)
    service.enabled = AsyncMock(return_value=True)
    ann = p.world.people["ann"][1]
    for container in containers:
        collection, key = container.split("/")
        if collection == C.APPS.value:
            await p.provider.batch_create_edges([{
                "from_id": p.world.org, "from_collection": C.ORGS.value, "to_id": key, "to_collection": collection,
                "createdAtTimestamp": 1,
            }], C.ORG_APP_RELATION.value)
        await service.create(Caller(ann, p.world.org, is_admin=True),
                             PublicationDraft(p.world.org, container, Audience(org=True), "full", ann))
    principal = await service.principal(p.world.people[reader][1], p.world.org)
    assert principal is not None
    return service, principal


@pytest.mark.parametrize("whole", [True, False])
async def test_a_publication_shares_no_earlier_text(p: Pushed, whole: bool) -> None:
    container = f"{C.APPS.value}/{p.world.conn}" if whole else f"{C.RECORD_GROUPS.value}/{p.id('box', 'container')}"
    bob, key = p.world.people["bob"][1], p.id("doc")
    await p.item(2, "second text", container="box", access=access(2, "ann"))
    service, principal = await _published(p, container)
    assert await service.published_map(principal) == {}
    assert await service.read_decision(bob, p.world.org, key, own=False) == "denied"
    assert await service.disclosed(bob, p.world.org, [key]) == set()
    assert await p.sees() == {"ann"}, "ann could read the earlier text before"
    await p.indexed()
    assert [rid for rid, _ in (await service.published_map(principal)).values()] == [key]
    assert await service.read_decision(bob, p.world.org, key, own=False) == "published_full"
    assert await service.disclosed(bob, p.world.org, [key]) == {key}


async def test_a_publication_takes_nothing_from_who_is_named_on_the_item(p: Pushed) -> None:
    """bob is on the item's own list and in the audience, cat only in the audience: the same moment, two answers."""
    await p.item(2, container="box", access=access(2, "ann", "bob"))
    await p.indexed()
    service, cat = await _published(p, f"{C.APPS.value}/{p.world.conn}", reader="cat")
    key, org = p.id("doc"), p.world.org
    assert [rid for rid, _ in (await service.published_map(cat)).values()] == [key]
    await p.item(3, "second text", container="box", access=access(3, "ann", "bob"))
    assert await p.sees() == {"ann", "bob"}
    (bob_key, bob), (cat_key, cat_id) = p.world.people["bob"], p.world.people["cat"]
    for user_key, user_id, decision in ((bob_key, bob, "own"), (cat_key, cat_id, "denied")):
        own = key in (await p.provider.check_access(user_key, org, node_ids=[key])).node_ids
        assert await service.read_decision(user_id, org, key, own=own) == decision
    assert await service.published_map(cat) == {}
    await p.indexed()
    assert [rid for rid, _ in (await service.published_map(cat)).values()] == [key]
    assert await p.sees() == {"ann", "bob"}


async def test_a_publication_of_another_source_hides_nothing(p: Pushed) -> None:
    await p.item(2, "second text", container="box", access=access(2, "ann"))
    service, principal = await _published(p, f"{C.APPS.value}/{p.world.other_conn}")
    assert await service.published_map(principal) == {}
    assert await p.sees() == {"ann"}
    assert (await p.record())["hasIndexedCopy"] is True


# -- accounts --------------------------------------------------------------------------------------------------------


async def _replaced(d: Doored) -> None:  # noqa: F811
    """An item ann and bob are named on, whose text ann still reads in its earlier form."""
    await d.settle("ann")
    await d.push(box(), doc("doc", "ann", "bob"))
    await as_indexed(d, "doc", "old")
    await d.push(doc("doc", "ann", "bob", version=2, text="second text"))
    assert (await d.record("doc"))["hasIndexedCopy"]


async def test_an_account_that_opens_does_not_get_the_earlier_text(d: Doored) -> None:  # noqa: F811
    await _replaced(d)
    assert await d.who("doc") == {"ann"}
    await d.settle("bob")
    assert await d.who("doc") == {"ann", "bob"}
    assert (await d.record("doc"))["hasIndexedCopy"] is False


async def test_an_account_whose_hold_is_lifted_does_not_get_the_earlier_text(d: Doored) -> None:  # noqa: F811
    d.accounts["bob@x.io"] = AddressAnswer(d.uid("bob"), "life-1", on_hold=True)
    await _replaced(d)
    await d.settle("bob")
    assert (await d.record("doc"))["hasIndexedCopy"], "nobody was let in"
    d.accounts["bob@x.io"] = AddressAnswer(d.uid("bob"), "life-1")
    await d.settle("bob")
    # The next push of the list gives bob what waited.
    await d.push(doc("doc", "ann", "bob", version=2, text="second text"))
    assert "bob" in await d.who("doc")
    assert (await d.record("doc"))["hasIndexedCopy"] is False


async def test_an_address_that_gets_its_first_account_does_not_get_the_earlier_text(d: Doored) -> None:  # noqa: F811
    await d.settle("ann", "bob")
    d.accounts.pop("bob@x.io")
    await _replaced(d)
    assert await d.penned("bob@x.io") == 1
    d.accounts["bob@x.io"] = AddressAnswer(d.uid("bob"), "life-1")
    await d.settle("bob")
    assert "bob" in await d.who("doc")
    assert (await d.record("doc"))["hasIndexedCopy"] is False
