"""Reading a record before it is indexed, end to end: the agent's read tool, the on-demand parse, the dedup claim (a
fakeredis server) and a record whose parse takes as long as a busy queue makes it.

Time is virtual, so a ten-minute parse runs at once. What must hold, however long the parse takes:

* a read that finds the content still being prepared is an answer, not a failure (three failures in a row block the
  tool for the rest of the turn), and tells the model how long the parse has run and what to do;
* every read of the record joins the one parse asked for, until it ends; none asks for another;
* a parse that ended while nobody was waiting ends the next read at once, and frees the record to be asked for again;
* once the content is stored, a read returns it.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.actions.knowledge_graph.ops.fetch import execute_fetch_record
from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.modules.pipeline import parse_now as parse_now_module
from tests.support.fake_redis_connection_provider import FakeRedisConnectionProvider
from tests.support.loop_clock import virtual_loop_time
from tests.support.record_access import InMemoryRecordAccess

if TYPE_CHECKING:
    from collections.abc import Iterator

    from app.agents.agent_loop_lib.core.tool_output import ToolOutput

pytestmark = pytest.mark.asyncio

ORG, USER = "org-1", "user-1"
DOC_IDS = [f"6c1d3a52-2f0e-4c8e-9d7a-3b5f0e1a2c4{i}" for i in range(5)]
REV = "rev-1"
BASE_MS = 1_789_380_000_000
WAIT = 55  # the shipped wait budget of one read


@dataclass
class Parse:
    """How indexing answers a parse request: it starts after ``queued_s`` and ends after ``done_s``, both counted
    from the request, with ``outcome`` (a parse-now marker status)."""

    done_s: float
    queued_s: float = 0
    outcome: str = "STORED"


@dataclass
class World:
    """Records not indexed yet, and an indexing service that parses each on request as its ``Parse`` says."""

    monkeypatch: pytest.MonkeyPatch
    parses: dict[str, Parse] = field(default_factory=dict)
    redis: FakeRedisConnectionProvider = field(default_factory=FakeRedisConnectionProvider)
    asked: list[tuple[str, float]] = field(default_factory=list)  # (record id, loop time) per event sent

    def now(self) -> float:
        return asyncio.get_running_loop().time()

    def doc(self, record_id: str) -> dict[str, Any]:
        doc = {
            "_key": record_id, "recordName": f"Plan {record_id[-1]}", "recordType": "FILE", "virtualRecordId": f"vr-{record_id}",
            "webUrl": f"https://wiki.test/{record_id[-1]}", "indexingStatus": ProgressStatus.QUEUED.value, "contentRev": REV,
        }
        asks = [t for rid, t in self.asked if rid == record_id]
        if not asks:
            return doc
        parse, since = self.parses[record_id], self.now() - asks[-1]
        if since >= parse.done_s:
            status, at = parse.outcome, asks[-1] + parse.done_s
        elif since >= parse.queued_s:
            status, at = "IN_PROGRESS", asks[-1] + parse.queued_s
        else:
            return doc
        return doc | {"parseNowStatus": status, "parseNowRev": REV, "parseNowAt": BASE_MS + int(at * 1000)}

    def graph(self) -> MagicMock:
        graph = MagicMock()
        graph.config_service = None
        access = InMemoryRecordAccess().user(USER, ORG)
        for record_id in self.parses:
            access = access.readable(USER, ORG, record_id)
        access.serve(graph)

        async def get_document(document_key: str, collection: str = "", **_kw: object) -> dict[str, Any] | None:
            return self.doc(document_key) if collection == CollectionNames.RECORDS.value else None

        graph.get_document = AsyncMock(side_effect=get_document)
        graph.get_record_by_id = AsyncMock(return_value=None)
        return graph

    async def send(self, _topic: str, event: dict[str, Any], key: str | None = None) -> bool:
        self.asked.append((event["payload"]["recordId"], self.now()))
        return True

    def events_for(self, record_id: str) -> int:
        return sum(rid == record_id for rid, _ in self.asked)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    world = World(monkeypatch)
    producer = MagicMock()
    producer.send_message = AsyncMock(side_effect=world.send)

    async def stored_content(vrid: str, mapping: dict[str, Any], *_a: object, **_kw: object) -> None:
        record_id = vrid.removeprefix("vr-")
        mapping[vrid] = {
            "id": record_id, "record_name": f"Plan {record_id[-1]}", "virtual_record_id": vrid, "record_type": "FILE",
            "context_metadata": f"Record ID: {record_id}", "frontend_url": "https://app.test",
            "block_containers": {
                "blocks": [{"index": 0, "type": "text", "parent_index": None, "data": f"Rollout steps of plan {record_id[-1]}"}],
                "block_groups": [],
            },
        }

    with patch.object(parse_now_module, "_get_producer", AsyncMock(return_value=producer)), \
            patch.object(parse_now_module, "optional_redis", AsyncMock(side_effect=lambda *_a: world.redis)), \
            patch("app.utils.fetch_full_record.parse_now_wait_seconds", AsyncMock(return_value=WAIT)), \
            patch("app.utils.fetch_full_record.BlobStorage", MagicMock()), \
            patch("app.utils.fetch_full_record.get_record", side_effect=stored_content):
        yield world


async def _start(world: World, **parses: Parse) -> None:
    """Run on a virtual clock, with indexing answering each record ``dN`` as its ``Parse`` says."""
    virtual_loop_time(world.monkeypatch)
    loop = asyncio.get_running_loop()
    clock = lambda: BASE_MS + int(loop.time() * 1000)  # noqa: E731
    world.monkeypatch.setattr(parse_now_module, "get_epoch_timestamp_in_ms", clock)
    world.monkeypatch.setattr("app.utils.fetch_full_record.get_epoch_timestamp_in_ms", clock)
    world.parses = {DOC_IDS[int(k[1:])]: v for k, v in parses.items()}


def _context(world: World) -> SimpleNamespace:
    config = MagicMock()
    config.get_config = AsyncMock(return_value={})
    return SimpleNamespace(
        org_id=ORG, user_id=USER, graph_provider=world.graph(), config_service=config, full_records_fetched=set(),
        tool_state={}, is_multimodal_llm=False, context_length=128_000, query="", retrieval_service=None,
    )


async def _read(context: SimpleNamespace, *record_ids: str) -> tuple[ToolOutput, float]:
    """One read by the agent, and how long it took."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    output, _ = await execute_fetch_record(
        context=context, virtual_records={}, citation_ref_mapper=None, record_ids=list(record_ids),
    )
    return output, loop.time() - started


def _answer(output: ToolOutput) -> dict[str, Any]:
    assert output.success is True, output.error
    return json.loads(output.data)


async def test_a_ten_minute_parse_is_answered_not_failed_and_is_asked_for_once(world: World) -> None:
    await _start(world, d0=Parse(done_s=600, queued_s=240))
    context, rid = _context(world), DOC_IDS[0]

    waited = []
    for _ in range(3):  # the turn's reads, with other work between them
        output, took = await _read(context, rid)
        answer = _answer(output)
        assert answer["status"] == "content_being_prepared"
        assert took == pytest.approx(WAIT, abs=3)  # one read never holds the turn longer than its budget
        waited.append(answer["records"][0]["waitedSeconds"])
        message = answer["message"]
        assert "keeps running" in message and "Read it again by its ID a little later" in message
        assert "cannot be read" not in message and "Name: Plan 0" in message
        await asyncio.sleep(60)

    assert waited == sorted(waited) and waited[-1] >= 3 * WAIT + 2 * 60  # counted from the one request, not each read
    assert "asked for 4 min ago" in message
    assert world.events_for(rid) == 1  # every read joined the parse already asked for
    # The claim outlives the parse, so no read after the old 90 s asks again.
    assert await world.redis.get_client().ttl(f"parse-now:{ORG}:{rid}") > 10 * 60

    await asyncio.sleep(600)  # the person asks again later
    output, took = await _read(context, rid)

    assert output.success is True and "Rollout steps of plan 0" in output.data
    assert took < 1 and world.events_for(rid) == 1


async def test_a_parse_that_ends_within_the_wait_is_read_in_the_same_call(world: World) -> None:
    await _start(world, d0=Parse(done_s=12))
    output, took = await _read(_context(world), DOC_IDS[0])

    assert output.success is True and "Rollout steps of plan 0" in output.data
    assert 12 <= took < 20 and world.events_for(DOC_IDS[0]) == 1


async def test_a_second_reader_joins_the_parse_and_is_told_how_long_it_has_run(world: World) -> None:
    await _start(world, d0=Parse(done_s=900))
    await _read(_context(world), DOC_IDS[0])
    await asyncio.sleep(100)

    answer = _answer((await _read(_context(world), DOC_IDS[0]))[0])  # another person, another chat

    assert world.events_for(DOC_IDS[0]) == 1
    assert answer["records"][0]["waitedSeconds"] >= WAIT + 100 + WAIT - 1


async def test_a_parse_that_failed_while_nobody_waited_ends_the_next_read_at_once(world: World) -> None:
    await _start(world, d0=Parse(done_s=120, outcome="FAILED"))
    context, rid = _context(world), DOC_IDS[0]
    _answer((await _read(context, rid))[0])  # times out while the parse still runs
    await asyncio.sleep(200)  # it fails meanwhile; the claim is still held

    output, took = await _read(context, rid)

    assert took < 5  # its first look sees the failure: no waiting out the budget for an outcome that came already
    assert output.success is False and "being prepared" not in output.error and "indexing it failed" in output.error
    # The claim was freed, so the next read asks for a new parse.
    await _read(context, rid)
    assert world.events_for(rid) == 2


@pytest.mark.parametrize(("outcome", "says"), [
    ("EMPTY", "it had no text to index"),
    ("PASSWORD_PROTECTED", "it is password-protected"),
    ("FILE_TYPE_NOT_SUPPORTED", "its file type cannot be indexed"),
])
async def test_a_parse_that_ends_for_good_says_why_and_is_not_asked_again(world: World, outcome: str, says: str) -> None:
    await _start(world, d0=Parse(done_s=5, outcome=outcome))
    context, rid = _context(world), DOC_IDS[0]

    output, took = await _read(context, rid)
    again, _ = await _read(context, rid)

    assert took < 10 and says in output.error and "being prepared" not in output.error
    assert says in again.error and world.events_for(rid) == 1


async def test_more_records_than_one_call_may_prepare_are_answered_not_failed(world: World) -> None:
    await _start(world, **{f"d{i}": Parse(done_s=300) for i in range(4)})

    answer = _answer((await _read(_context(world), *DOC_IDS[:4]))[0])

    assert answer["status"] == "content_being_prepared" and len(answer["records"]) == 4
    assert len(world.asked) == parse_now_module.max_per_call() == 3
    assert "read it again by its ID in a call of its own" in answer["message"]


async def test_a_read_that_finds_some_content_answers_with_it_and_names_the_rest(world: World) -> None:
    await _start(world, d0=Parse(done_s=5), d1=Parse(done_s=500))

    output, _ = await _read(_context(world), DOC_IDS[0], DOC_IDS[1])

    assert output.success is True and "Rollout steps of plan 0" in output.data
    assert "Content being prepared" in output.data and "Plan 1" in output.data


async def test_a_claim_taken_before_claims_held_their_time_is_joined_with_the_time_unknown(world: World) -> None:
    await _start(world, d0=Parse(done_s=900))
    await world.redis.get_client().set(f"parse-now:{ORG}:{DOC_IDS[0]}", "1")  # an older build's claim

    answer = _answer((await _read(_context(world), DOC_IDS[0]))[0])

    assert world.events_for(DOC_IDS[0]) == 0  # joined, not asked again
    assert answer["records"][0]["waitedSeconds"] <= WAIT + 1  # counted from this read, not from 1970


async def test_a_read_frees_only_the_claim_it_joined(world: World) -> None:
    await _start(world)
    ask = parse_now_module.ParseNow(MagicMock(), MagicMock(), redis_provider=world.redis)
    key, client = f"parse-now:{ORG}:{DOC_IDS[0]}", world.redis.get_client()
    await client.set(key, "1000000000001")
    ask.asked_at[DOC_IDS[0]] = 1_000_000_000_000  # this read joined an earlier claim, since freed and taken again

    await ask.release(DOC_IDS[0], ORG)
    assert await client.get(key) is not None

    ask.asked_at[DOC_IDS[0]] = 1_000_000_000_001
    await ask.release(DOC_IDS[0], ORG)
    assert await client.get(key) is None
