"""What a write has to tell once it is committed is told in the end, whatever fails or dies after the commit.

Environment: NEO4J_IT_URI, ARANGO_IT_URL, PG_CORE_URL, as for the writer's tests.
"""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.connectors.sources.custom_source import writer
from app.connectors.sources.custom_source.model import Content, DeleteTarget
from tests.integration.graph_db.test_custom_source_lost_event import swept
from tests.integration.graph_db.test_custom_source_no_content_reindex import (
    Indexing,
    set_up,
)
from tests.integration.graph_db.test_custom_source_writer import (
    Killed,
    Source,
    as_indexed,
    body,
    box,
    doc,
    s,  # noqa: F401 - one source over one store
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

TITLES, RECORDS = "record-title-events", "record-events"
#: Every step between the commit and the answer: which one goes wrong.
STEPS = ["at once", "content", "access", "titles", "events", "forget"]


#: The steps a write has nothing to do at, so that nothing can go wrong there.
NOTHING_TO_DO = {
    "move": {"content"},
    "new text": {"access", "titles", "forget"},
    "delete item": {"content", "access"},
    "delete container": {"content", "access", "events"},
}


class Held(Exception):
    """Another write held the rows for longer than this one may wait."""


async def _made(s: Source) -> None:  # noqa: F811
    """Two containers; one item to rename and move, one to delete, and a container to delete."""
    pushed = await s.writer.apply(s.ctx, [
        box("box"), box("other"), box("old"), doc("doc", "ann"), doc("gone", "ann"),
    ])
    assert [o.error for o in pushed] == [None] * 5, pushed
    await s.indexed("doc", "vrid-doc")
    await s.indexed("gone", "vrid-gone")
    assert await s.writer.send_unsent(s.org, s.conn) == 0
    s.sent()


def _moved() -> Any:  # noqa: ANN401
    change = doc("doc", "ann", version=2, container="other")
    return dataclasses.replace(change, content=Content(title="Renamed", body=body("hello")))


def _breaks(
    s: Source, monkeypatch: pytest.MonkeyPatch, step: str, error: type[BaseException],  # noqa: F811
) -> tuple[list[str], list[dict]]:
    """``step`` raises ``error`` once: the first list says that it did, the second what the broker did not take then."""
    hit: list[str] = []
    refused: list[dict] = []

    def fail() -> None:
        if not hit:
            hit.append(step)
            raise error

    def before(owner: object, name: str) -> None:
        real = getattr(owner, name)

        async def broken(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            fail()
            return await real(*args, **kwargs)

        monkeypatch.setattr(owner, name, broken)

    if step == "at once":
        before(s.writer, "_tell")
    elif step == "content":
        before(s.processor, "publish_record_events")
    elif step == "access":
        before(s.processor, "_access_changed")
    elif step == "forget":
        before(s.writer, "_forget_owed")
    else:
        topic = TITLES if step == "titles" else RECORDS

        def send(to: str, messages: list) -> list[bool]:
            if to == topic and not hit:
                refused.extend(message["payload"] for _, message in messages)
                fail()
            return [True] * len(messages)

        s.processor.messaging_producer.send_messages.side_effect = send
    provider = s.processor.data_store_provider.graph_provider
    conflict = provider.is_write_conflict
    monkeypatch.setattr(provider, "is_write_conflict", lambda e: isinstance(e, Held) or conflict(e))
    return hit, refused


def _told(sent: list[tuple[str, dict]], refused: list[dict] | None = None) -> set[tuple[str, str]]:
    """What the broker took. It was handed the ``refused`` ones too."""
    return {
        (event, p.get("virtualRecordId") if event == "syncVectorMembership" else p["recordId"])
        for event, p in sent if not any(p is one for one in refused or [])
    }


async def _only_the_sweep_sends_it(s: Source) -> None:  # noqa: F811
    """New content is not owed on the entry's row: its record waits as not started, for the sweep for stranded records."""
    key = s.id("item", "doc")

    async def sends(minutes: int) -> list[str]:
        return [topic for topic, _, _, record in await swept(s, minutes) if record == key]

    assert (await s.record("doc"))["indexingStatus"] == ProgressStatus.NOT_STARTED.value
    assert await sends(6) == [], "too soon: the event may still be on its way"
    assert await sends(120) == [RECORDS]
    await as_indexed(s, "doc", "vrid-doc")
    assert await sends(24 * 60) == []


@pytest.mark.parametrize("what", list(NOTHING_TO_DO))
# Nothing is asked of a store "at once", so no lock can be held there: only the kill.
@pytest.mark.parametrize(("error", "step"), [(e, step) for e in (Held, Killed) for step in STEPS if (e, step) != (Held, "at once")])
async def test_what_a_write_owes_is_told_after_a_refusal_or_a_kill(
    s: Source, monkeypatch: pytest.MonkeyPatch, what: str, step: str, error: type[BaseException],  # noqa: F811
) -> None:
    await _made(s)
    ids = {name: s.id("item", name) for name in ("doc", "gone")}
    if what == "move":
        ask = lambda w: w.apply(s.ctx, [_moved()])  # noqa: E731
        due = {("upsert", ids["doc"]), ("syncVectorMembership", "vrid-doc")}
    elif what == "new text":
        ask = lambda w: w.apply(s.ctx, [doc("doc", "ann", version=2, text="other")])  # noqa: E731
        due = {("updateRecord", ids["doc"])}
    elif what == "delete item":
        ask = lambda w: w.delete(s.ctx, [DeleteTarget("item", "gone", 2)])  # noqa: E731
        due = {("delete", ids["gone"]), ("deleteRecord", ids["gone"])}
    else:
        ask = lambda w: w.delete(s.ctx, [DeleteTarget("container", "old", 2)])  # noqa: E731
        due = {("delete", s.id("container", "old"))}
    with monkeypatch.context() as broken:
        broken.setattr(writer, "_BROKER_PAUSE", 0)
        hit, refused = _breaks(s, broken, step, error)
        broke = step not in NOTHING_TO_DO[what]
        if error is Killed and broke:
            with pytest.raises(Killed):
                await ask(s.writer)
        else:
            [outcome] = await ask(s.writer)
            assert outcome.error is None, outcome
            assert outcome.content != "unchanged", "the write was made again and so told nobody"
        assert hit == ([step] if broke else [])
    s.processor.messaging_producer.send_messages.side_effect = lambda _topic, messages: [True] * len(messages)
    told = _told(s.sent(), refused)

    # The process that starts next knows only what is stored.
    after = writer.Writer(s.processor, s.content, s._drop, s.ask, turns=writer.Turns())
    await after.send_unsent(s.org, s.conn)
    told |= _told(s.sent())

    if what == "new text" and step in ("at once", "content", "events"):
        assert not due & told
        await _only_the_sweep_sends_it(s)
    else:
        assert due <= told, f"never told: {due - told}"
    assert await after.send_unsent(s.org, s.conn) == 0, "and nothing is owed any more"
    assert s.sent() == []


# A new text drops nothing, and owes no title and nothing on its row: it can only fail at its own event.
@pytest.mark.parametrize(("what", "step"), [
    *((what, step) for what in ("move", "delete item") for step in ("nowhere", "waiting", "titles", "events", "forget")),
    ("new text", "nowhere"), ("new text", "events"),
])
async def test_what_a_write_owes_is_told_while_the_saved_lists_cannot_be_dropped(
    s: Source, monkeypatch: pytest.MonkeyPatch, what: str, step: str,  # noqa: F811
) -> None:
    """The server with the saved lists does not answer. The broker does: a push that goes on tells everything itself, and
    what one that dies after its commit did not tell is told by the next process. The drop goes on by itself."""
    await _made(s)
    ids = {name: s.id("item", name) for name in ("doc", "gone")}
    if what == "move":
        ask = lambda: s.writer.apply(s.ctx, [_moved()])  # noqa: E731
        due = {("upsert", ids["doc"]), ("syncVectorMembership", "vrid-doc")}
    elif what == "new text":
        ask = lambda: s.writer.apply(s.ctx, [doc("doc", "ann", version=2, text="other")])  # noqa: E731
        due = {("updateRecord", ids["doc"])}
    else:
        ask = lambda: s.writer.delete(s.ctx, [DeleteTarget("item", "gone", 2)])  # noqa: E731
        due = {("delete", ids["gone"]), ("deleteRecord", ids["gone"])}
    answers, begun, ended = asyncio.Event(), [], asyncio.Semaphore(0)

    async def hangs(*_args: object) -> None:
        begun.append(1)
        await answers.wait()
        ended.release()

    refused: list[dict] = []
    with monkeypatch.context() as broken:
        broken.setattr(writer, "_CACHE_SECONDS", 0.2)
        broken.setattr(writer, "_DROP_SECONDS", 0.2)
        broken.setattr(writer, "_BROKER_PAUSE", 0)
        broken.setattr(s.writer, "_drop", hangs)
        broken.setattr(s.processor, "_access_changed", hangs)
        if step == "waiting":
            waited = writer._After.dropped

            async def dies(after: Any, drop: Any) -> bool:  # noqa: ANN401
                assert not await waited(after, drop)
                raise Killed

            broken.setattr(writer._After, "dropped", dies)
        elif step != "nowhere":
            _, refused = _breaks(s, broken, step, Killed)
        if step == "nowhere":
            [outcome] = await ask()
            assert outcome.error is None, outcome
        else:
            with pytest.raises(Killed):
                await ask()
    s.processor.messaging_producer.send_messages.side_effect = lambda _topic, messages: [True] * len(messages)
    told = _told(s.sent(), refused)
    assert bool(begun) == (what != "new text")
    assert ended.locked()

    if step == "nowhere":
        assert due <= told, f"left for later: {due - told}"
    after = writer.Writer(s.processor, s.content, s._drop, s.ask, turns=writer.Turns())
    await after.send_unsent(s.org, s.conn)
    told |= _told(s.sent())
    if what == "new text" and step == "events":
        assert not due & told
        await _only_the_sweep_sends_it(s)
    else:
        assert due <= told, f"never told: {due - told}"
    assert await after.send_unsent(s.org, s.conn) == 0, "and nothing is owed any more"

    answers.set()
    async with asyncio.timeout(5):
        for _ in begun:
            await ended.acquire()


async def test_a_text_that_was_not_announced_waits_for_the_sweep_unless_another_text_comes(
    s: Source,  # noqa: F811
) -> None:
    """The same text again changes nothing and announces nothing, whatever its version."""
    await set_up(s)
    producer = s.processor.messaging_producer
    producer.send_messages.side_effect = TimeoutError("the broker does not answer")
    await s.writer.apply(s.ctx, [doc("doc", "ann", text="the text")])
    producer.send_messages.side_effect = lambda _topic, messages: [True] * len(messages)
    s.sent()
    key = s.id("item", "doc")

    for version in (1, 2):
        [again] = await s.writer.apply(s.ctx, [doc("doc", "ann", version=version, text="the text")])
        assert again.content == "unchanged"
        assert not {("newRecord", key), ("updateRecord", key)} & _told(s.sent())
    await _only_the_sweep_sends_it(s)

    [other] = await s.writer.apply(s.ctx, [doc("doc", "ann", version=3, text="another text")])
    assert other.content == "applied"
    assert ("updateRecord", key) in _told(s.sent())


async def test_a_title_the_broker_did_not_take_is_kept_and_sent_again(
    s: Source, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    monkeypatch.setattr(writer, "_BROKER_PAUSE", 0)
    await _made(s)
    producer = s.processor.messaging_producer
    producer.send_messages.side_effect = lambda topic, messages: [topic != TITLES] * len(messages)
    await s.writer.apply(s.ctx, [_moved()])
    assert (await s.row("item", "doc")).retry_at is not None
    s.sent()
    producer.send_messages.side_effect = lambda _topic, messages: [True] * len(messages)

    assert await s.writer.send_unsent(s.org, s.conn) == 1

    assert _told(s.sent()) == {("upsert", s.id("item", "doc"))}, "only what is still owed"
    assert (await s.row("item", "doc")).retry_at is None


async def test_what_one_push_is_sending_is_not_sent_by_another_at_the_same_time(
    s: Source, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    await _made(s)
    seen: list[int] = []

    async def send(_topic: str, messages: list) -> list[bool]:
        if not seen:
            seen.append(-1)
            seen.append(await s.writer.send_unsent(s.org, s.conn))
        return [True] * len(messages)

    s.processor.messaging_producer.send_messages.side_effect = send
    await s.writer.apply(s.ctx, [_moved()])

    assert seen == [-1, 0]
    assert sorted(e for e, _ in s.sent()) == ["syncVectorMembership", "upsert"]
    assert not s.writer._telling


async def test_new_content_cut_off_after_the_broker_took_it_is_indexed_once_however_often_it_is_sent(
    s: Source, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    """The broker has the message and its answer never comes: the item is not marked as queued, so the sweep sends it again."""
    monkeypatch.setattr(writer, "_AFTER_SECONDS", 0.5)
    await set_up(s)
    taken: list[dict] = []

    async def send(topic: str, messages: list) -> list[bool]:
        if topic == RECORDS:  # not for its title, which goes first and would use up the time
            taken.extend(message for _, message in messages)
            await asyncio.sleep(60)
        return [True] * len(messages)

    s.processor.messaging_producer.send_messages.side_effect = send
    [outcome] = await s.writer.apply(s.ctx, [doc("doc", "ann", text="the text")])
    assert outcome.error is None
    assert (await s.record("doc"))["indexingStatus"] == ProgressStatus.NOT_STARTED.value
    [message] = [m for m in taken if m["eventType"] == "newRecord"]

    indexing = Indexing(s)
    indexing.fetch.side_effect, indexing.fetch.return_value = None, {"data": b"the text"}
    await indexing.handle(message["eventType"], message["payload"])
    assert (indexing.raised, indexing.parsed) == ([], 1)
    await as_indexed(s, "doc", "vrid-doc")
    await indexing.handle(message["eventType"], message["payload"])
    assert (indexing.raised, indexing.parsed) == ([], 1), "the second one finds the text indexed"
    assert (await s.record("doc"))["indexingStatus"] == ProgressStatus.COMPLETED.value
