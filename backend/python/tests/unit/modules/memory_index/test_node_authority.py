"""``NodeMemoryAuthority``: the projector's reads of Node's memory-index routes, over a mock transport."""
from __future__ import annotations

import json

import httpx
import pytest

from app.modules.memory_index.items import PartitionKey
from app.modules.memory_index.node_authority import (
    MemoryAuthorityUnavailable,
    NodeMemoryAuthority,
)
from app.modules.memory_index.passages import PASSAGE_CHARS, PASSAGE_VERSION

ORG = "a" * 24
P = PartitionKey("person", "u1")
K1, K2 = "1" * 64, "2" * 64
SAID = 1_766_400_000_000


class Creds:
    async def worker_credential(self) -> str:
        return "worker-cred"


def _authority(handler) -> tuple[NodeMemoryAuthority, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    client = httpx.AsyncClient(base_url="http://node:3002", transport=httpx.MockTransport(record))
    return NodeMemoryAuthority(base_url="http://node:3002", credentials=Creds(), http_client=client), seen


async def test_read_gives_live_parts_split_into_passages_with_speaker_time_and_the_splitter_in_the_version() -> None:
    long = "word " * 1000
    body = {"items": [
        {"itemId": K1, "version": "v1", "text": "I moved to Pune", "speaker": "user", "saidAt": SAID,
         "origins": [{"start": 0, "end": 15, "origin": "unknown"}]},
        {"itemId": K2, "version": "v2", "text": long, "speaker": "assistant", "saidAt": SAID + 1, "origins": []},
        {"itemId": "3" * 64, "version": "v3", "text": "not asked for", "speaker": "user", "saidAt": SAID, "origins": []},
    ]}
    authority, seen = _authority(lambda r: httpx.Response(200, json=body))
    items = await authority.read(ORG, P, [K2, K1])
    assert set(items) == {K1, K2}
    short, split = items[K1], items[K2]
    assert (short.speaker, short.said_at_ms, short.version, short.point_spans()) == ("user", SAID, f"v1.{PASSAGE_VERSION}", ((0, 15),))
    assert short.origin_of((0, 15)) == "unknown"
    assert split.speaker == "assistant" and len(split.point_spans()) > 1
    assert all(b - a <= PASSAGE_CHARS for a, b in split.point_spans())
    [request] = seen
    assert request.url.path == f"/api/v1/agent-harness/internal/memory-index/orgs/{ORG}/items"
    assert request.headers["authorization"] == "Bearer worker-cred"
    assert json.loads(request.content) == {"partitionKey": "person:u1", "itemIds": [K1, K2]}


async def test_origins_measured_in_utf16_by_node_are_code_points_here() -> None:
    # "I 😀 Pune": Node's text.length is 9 (the emoji is two UTF-16 units), Python's len is 8.
    text = "I \U0001F600 Pune"
    body = {"items": [{"itemId": K1, "version": "v1", "text": text, "speaker": "user", "saidAt": SAID,
                       "origins": [{"start": 0, "end": 4, "origin": "pasted"}, {"start": 4, "end": 9, "origin": "unknown"}]}]}
    authority, _ = _authority(lambda r: httpx.Response(200, json=body))
    item = (await authority.read(ORG, P, [K1]))[K1]
    assert item.origins == ((0, 3, "pasted"), (3, 8, "unknown"))


async def test_changes_listing_partitions_owners_and_orgs() -> None:
    def answer(r: httpx.Request) -> httpx.Response:
        path = r.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, json={
            "changes": {"feed": {"seq": 7, "itemIds": [K1]}},
            "listing": {"seq": 7, "versions": {K1: "v1"}, "nextCursor": None},
            "partitions": {"partitionKeys": ["person:u1", "person:u2"]},
            "owners": {"partitionKeys": ["person:u1"]},
            "orgs": {"orgIds": [ORG]},
            "deleted-orgs": {"orgIds": ["gone"]},
        }[path])

    authority, seen = _authority(answer)
    feed = await authority.changes_since(ORG, P, 3)
    assert feed is not None and (feed.seq, feed.item_ids) == (7, (K1,))
    assert dict(seen[-1].url.params) == {"partitionKey": "person:u1", "after": "3"}
    page = await authority.list_partition(ORG, P, None, 1000)
    assert (page.seq, page.versions, page.next_cursor) == (7, {K1: f"v1.{PASSAGE_VERSION}"}, None)
    assert seen[-1].url.params["limit"] == "500"
    assert await authority.partitions(ORG) == [P, PartitionKey("person", "u2")]
    assert await authority.existing(ORG, [P, PartitionKey("person", "u2")]) == {P}
    assert await authority.orgs() == [ORG]
    assert await authority.deleted_orgs() == ["gone"]


@pytest.mark.parametrize("body", [{}, {"orgIds": None}, {"orgIds": "abc"}, {"orgIds": [ORG, ""]}, {"orgIds": [ORG, None]}])
async def test_a_list_of_deleted_orgs_that_is_not_whole_raises(body: dict) -> None:
    authority, _ = _authority(lambda r: httpx.Response(200, json=body))
    with pytest.raises(MemoryAuthorityUnavailable):
        await authority.deleted_orgs()


async def test_a_feed_that_cannot_say_is_none() -> None:
    authority, _ = _authority(lambda r: httpx.Response(200, json={"feed": None}))
    assert await authority.changes_since(ORG, P, 0) is None


@pytest.mark.parametrize("response", [
    httpx.Response(503, json={"error": "down"}),
    httpx.Response(401),
    httpx.Response(200, content=b"not json"),
    httpx.Response(200, json={"items": [{"itemId": K1, "version": "v", "text": "x", "speaker": "user", "saidAt": "soon"}]}),
    httpx.Response(200, json={"items": [{"itemId": K1, "version": "v", "text": "x", "speaker": "robot", "saidAt": SAID}]}),
])
async def test_anything_but_a_well_formed_200_raises_never_reads_as_no_part(response: httpx.Response) -> None:
    authority, _ = _authority(lambda r: response)
    with pytest.raises(MemoryAuthorityUnavailable):
        await authority.read(ORG, P, [K1])


async def test_node_unreachable_raises_without_the_transport_text() -> None:
    def down(r: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connect to http://user:secret@node refused")

    authority, _ = _authority(down)
    with pytest.raises(MemoryAuthorityUnavailable) as raised:
        await authority.list_partition(ORG, P, None, 10)
    assert "secret" not in str(raised.value)
