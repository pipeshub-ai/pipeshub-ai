"""Redis answered with part of the matches, points changed under a delete, or the index holds what they were before: none of these
may read as "nothing is left", and none may take somebody else's points.

The same on a real server: ``tests/integration/coordination/test_redis_vector_over_memory_limit.py`` and
``tests/integration/vector_db/test_redis_membership_delete.py``. The reply shapes are the ones Redis 8.4 sends.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import fakeredis
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ResponseError

from app.services.vector_db.errors import PartialResult
from app.services.vector_db.models import FieldCondition, FilterExpression
from app.services.vector_db.redis import redis_vector
from app.services.vector_db.redis.config import RedisVectorConfig
from app.services.vector_db.redis.utils import fields_match, whole_ft_reply
from tests.support.redis_schema import deleted_keys, with_schema

OUT_OF_MEMORY = b"Coordinator failed to execute the query due to insufficient memory"
UNFINISHED_SCAN = b"Index contains partial data due to an indexing failure caused by insufficient memory"
CAPPED = b"Query TIMEOUT exceeded the configured maximum; effective timeout was capped"
ORG = FieldCondition(key="metadata.orgId", value="o1")
OWNED = FieldCondition(key="connectorIds", value="A")
MATCHING = FilterExpression(must=[ORG, OWNED])
OWNED_ALONE = FilterExpression(must=[ORG, OWNED, FieldCondition(key="connectorIds", values_count_lte=1)])


def found(*rows: dict, total: int | None = None, warning: tuple[bytes, ...] = ()) -> dict:
    return {b"attributes": [], b"format": b"STRING", b"results": list(rows), b"total_results": len(rows) if total is None else total,
            b"warning": list(warning)}


def service(execute: AsyncMock) -> redis_vector.RedisVectorService:
    svc = with_schema(redis_vector.RedisVectorService(RedisVectorConfig()))
    svc.client = MagicMock(execute_command=execute)
    return svc


@pytest.mark.parametrize(("resp3", "ids_only", "resp2"), [
    (found({b"id": b"c:1", b"values": []}, total=9), True, [9, b"c:1"]),
    (found({b"id": b"c:1", b"extra_attributes": {b"g": b"a,B", b"n": b"3"}, b"values": []}), False, [1, b"c:1", [b"g", b"a,B", b"n", b"3"]]),
    (found({b"id": b"c:1", b"extra_attributes": {}, b"values": []}), False, [1, b"c:1", []]),
    (found({b"id": b"c:1", b"extra_attributes": None, b"values": []}), False, [1, b"c:1", None]),
    (found(total=7), True, [7]),
    ([found({b"extra_attributes": {b"__key": b"c:1"}, b"values": []}), 42], False, [[1, [b"__key", b"c:1"]], 42]),
    ([found({b"extra_attributes": None, b"values": []}), 0], False, [[1, None], 0]),
    ([[1, [b"__key", b"c:1"]], 42], False, [[1, [b"__key", b"c:1"]], 42]),
], ids=["ids", "fields", "a row without the asked field", "a row that changed meanwhile", "count", "cursor", "cursor, changed row", "RESP2"])
def test_a_resp3_reply_reads_as_its_resp2_twin(resp3: Any, ids_only: bool, resp2: list) -> None:  # noqa: ANN401
    assert whole_ft_reply(resp3, "c_idx", ids_only=ids_only) == resp2


@pytest.mark.parametrize("cut", [OUT_OF_MEMORY, b"Timeout limit was reached"])
@pytest.mark.parametrize("cursor", [False, True])
def test_a_cut_reply_is_an_error(cut: bytes, cursor: bool) -> None:
    reply = found(warning=(cut,))
    with pytest.raises(PartialResult, match=cut.decode()[:20]):
        whole_ft_reply([reply, 0] if cursor else reply, "c_idx")


def test_a_warning_that_says_nothing_about_the_reply_refuses_nothing() -> None:
    """The failed scan is a state every reply carries until the server restarts: refusing on it would stop every delete until then."""
    assert whole_ft_reply(found(total=3, warning=(UNFINISHED_SCAN, CAPPED)), "c_idx", ids_only=True) == [3]


@pytest.mark.parametrize("call", [
    lambda svc: svc.count_points("c", MATCHING),
    lambda svc: svc.scroll("c", MATCHING, limit=10),
    lambda svc: svc.delete_points("c", MATCHING),
    lambda svc: svc.delete_points("c", OWNED_ALONE),
    lambda svc: svc.set_payload("c", {"connectorIds": ["B"]}, MATCHING),
], ids=["count", "scroll", "delete", "delete of points owned alone", "payload write"])
async def test_over_the_memory_limit_nothing_reads_as_no_matches(call: Any) -> None:  # noqa: ANN401
    async def execute(*args: object) -> object:
        assert args[0] in ("FT.SEARCH", "FT.AGGREGATE"), f"sent after a cut reply: {args[0]}"
        return [found(warning=(OUT_OF_MEMORY,)), 0] if args[0] == "FT.AGGREGATE" else found(warning=(OUT_OF_MEMORY,))

    with pytest.raises(RuntimeError, match="insufficient memory"):
        await call(service(AsyncMock(side_effect=execute)))


async def test_a_cut_page_of_an_open_cursor_stops_the_delete_and_closes_the_cursor() -> None:
    row = {b"extra_attributes": {b"__key": b"c:1", b"connectorIds": b"A", b"metadata_orgId": b"o1"}, b"values": []}
    execute = AsyncMock(side_effect=[[found(row), 42], 0, [found(warning=(b"Timeout limit was reached",)), 42], b"OK"])
    with pytest.raises(RuntimeError, match="aborted after 1 point"):
        await service(execute).delete_points("c", OWNED_ALONE)
    assert execute.await_args.args[:2] == ("FT.CURSOR", "DEL")


async def test_the_delete_script_takes_only_points_that_still_hold_what_the_search_read() -> None:
    redis = fakeredis.FakeAsyncRedis()
    read = {"connectorIds": b"A", "metadata_orgId": b"o1"}
    for key in ("same", "taken over", "same, no groups"):
        await redis.hset(key, mapping={**read, "page_content": "text"})
    await redis.hset("taken over", "connectorIds", "A,B")
    svc = service(redis.execute_command)
    rows = [(key.encode(), read) for key in ("same", "taken over", "gone already")] + [(b"same, no groups", {**read, "recordGroupIds": None})]

    left = await svc._delete_unchanged(["connectorIds", "metadata_orgId", "recordGroupIds"], rows)

    assert left == 2
    assert await redis.keys("*") == [b"taken over"]
    await redis.aclose()


@pytest.mark.parametrize("wanted", [MATCHING, OWNED_ALONE], ids=["by value", "owned alone"])
async def test_a_row_that_came_back_without_its_fields_is_read_again(wanted: FilterExpression, monkeypatch: pytest.MonkeyPatch) -> None:
    """With search-workers on, a point rewritten while the query runs comes back empty. It may match still."""
    monkeypatch.setattr(redis_vector, "_SETTLE_DELAY_SECONDS", 0.0)
    fields = {b"connectorIds": b"A", b"metadata_orgId": b"o1"}
    pages = [None, fields]

    async def execute(*args: object) -> object:
        if args[0] == "EVAL":
            return 0
        read = pages.pop(0) if pages else "end"
        if args[0] == "FT.AGGREGATE":
            rows = [] if read == "end" else [{b"extra_attributes": read and {b"__key": b"c:1", **read}, b"values": []}]
            return [found(*rows), 0]
        return found(*([] if read == "end" else [{b"id": b"c:1", b"extra_attributes": read, b"values": []}]))

    sent = AsyncMock(side_effect=execute)
    await service(sent).delete_points("c", wanted)
    assert deleted_keys(sent) == [b"c:1"]


@pytest.mark.parametrize("wanted", [MATCHING, OWNED_ALONE], ids=["by value", "owned alone"])
async def test_points_that_keep_changing_end_in_an_error_not_in_a_loop(wanted: FilterExpression, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(redis_vector, "_SETTLE_DELAY_SECONDS", 0.0)
    fields = {b"connectorIds": b"A", b"metadata_orgId": b"o1"}

    async def execute(*args: object) -> object:
        if args[0] == "EVAL":
            return args[2]      # every point of the step was left alone
        if args[0] == "FT.AGGREGATE":
            return [found({b"extra_attributes": {b"__key": b"c:1", **fields}, b"values": []}), 0]
        return found({b"id": b"c:1", b"extra_attributes": fields, b"values": []})

    with pytest.raises(RuntimeError, match=r"left 1 point\(s\) behind"):
        await service(AsyncMock(side_effect=execute)).delete_points("c", wanted)


class IndexThatStopped:
    """The server after a background scan met its memory limit: a search still finds a point by the owners it had then
    (``index``), and answers with the ones it has now (``stored``)."""

    def __init__(self, points: dict[str, tuple[str, str]], *, cursors: bool = True) -> None:
        self.index = {key: then for key, (then, _) in points.items()}
        self.stored = {key: now for key, (_, now) in points.items()}
        self.cursors, self.searches = cursors, 0

    async def answer(self, *args: Any) -> object:  # noqa: ANN401
        if args[0] == "EVAL":
            for key in args[3:3 + args[2]]:
                del self.index[key.decode()], self.stored[key.decode()]
            return 0
        self.searches += 1
        assert self.searches < 20, "it does not end"
        hits = [key for key, owners in self.index.items() if "A" in owners.split(",")]
        fields = {key: self.fields(key) for key in hits}
        if "RETURN" in args:
            at = args.index("RETURN")
            fields = {key: {n: v for n, v in row.items() if n.decode() in args[at + 2:at + 2 + int(args[at + 1])]} for key, row in fields.items()}
        if args[0] == "FT.AGGREGATE":
            if not self.cursors:
                raise ResponseError("unknown command 'FT.AGGREGATE'")
            return [found(*({b"extra_attributes": {b"__key": key.encode(), **fields[key]}, b"values": []} for key in hits)), 0]
        if "NOCONTENT" in args:
            return found(total=len(hits))
        at = args.index("LIMIT")
        page = hits[int(args[at + 1]):int(args[at + 1]) + int(args[at + 2])]
        return found(*({b"id": key.encode(), b"extra_attributes": fields[key], b"values": []} for key in page), total=len(hits))

    def fields(self, key: str) -> dict[bytes, bytes]:
        return {b"connectorIds": self.stored[key].encode(), b"metadata_orgId": b"o1", b"metadata_virtualRecordId": key.encode()}

    def pipeline(self, **_: object) -> SimpleNamespace:
        asked: list[tuple] = []

        async def execute() -> list:
            return [[self.fields(key).get(name.encode()) for name in names] if names else self.fields(key) for _, key, *names in asked]

        return SimpleNamespace(execute_command=lambda *args: asked.append(args), execute=execute)


@pytest.mark.parametrize("cursors", [True, False], ids=["", "a server without cursors"])
@pytest.mark.parametrize("wanted", [MATCHING, OWNED_ALONE], ids=["by value", "owned alone"])
async def test_a_point_the_index_still_gives_to_the_deleted_connector_stays_with_its_present_owner(
    wanted: FilterExpression, cursors: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(redis_vector, "_DELETE_PAGE_SIZE", 2)
    # The ones that stay come first in every search from the start.
    server = IndexThatStopped({"taken1": ("A", "B"), "taken2": ("A,B", "B"), "none": ("A", ""), "own1": ("A", "A"), "own2": ("A", "A")}, cursors=cursors)

    await service(AsyncMock(side_effect=server.answer)).delete_points("c", wanted)

    assert server.stored == {"taken1": "B", "taken2": "B", "none": ""}


@pytest.mark.parametrize("window", [None, 1], ids=["", "past the result window"])
async def test_a_page_holds_only_points_that_match_by_their_own_fields_and_an_empty_one_is_the_end(
    window: int | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if window:
        monkeypatch.setattr(redis_vector, "_MAX_SEARCH_RESULTS", window)
    server = IndexThatStopped({"taken1": ("A", "B"), "taken2": ("A", "C"), "own": ("A,B", "A,B"), "taken3": ("A", "B")})
    svc = service(AsyncMock(side_effect=server.answer))
    svc.client.pipeline = server.pipeline

    page = await svc.scroll("c", MATCHING, limit=2, with_payload=["metadata.virtualRecordId"])
    assert [p.id for p in page.points] == ["own"] and page.next_offset is None
    assert page.points[0].payload["metadata"] == {"virtualRecordId": "own"}, "only what was asked for"
    assert page.points[0].payload["connectorIds"] == []

    server.stored["own"] = "B"
    page = await svc.scroll("c", MATCHING, limit=1)
    assert (page.points, page.next_offset) == ([], None)


@pytest.mark.parametrize(("fields", "expected"), [
    ({"connectorIds": b"A", "metadata_orgId": b"o1"}, True),
    ({"connectorIds": b"B, a ,C", "metadata_orgId": b"O1"}, True),      # as the index reads a tag: without case and outer blanks
    ({"connectorIds": b"AB", "metadata_orgId": b"o1"}, False),
    ({"connectorIds": b"", "metadata_orgId": b"o1"}, False),
    ({"metadata_orgId": b"o1"}, True),      # nothing said about its owners
    ({"connectorIds": b"A", "metadata_orgId": b"o1", "metadata_contentRev": b"r1"}, False),
    ({"connectorIds": b"A", "metadata_orgId": b"o1", "metadata_contentRev": b"r2"}, True),
    ({"connectorIds": b"A", "metadata_orgId": b"o1", "metadata_blockId": b"b3"}, False),
    ({"connectorIds": b"A", "metadata_orgId": b"o1", "metadata_blockId": b"b2"}, True),
    ({"connectorIds": b"A", "metadata_orgId": b"o1", "metadata_saidAt": b"20"}, True),      # its condition names no value
])
def test_what_a_points_own_fields_say_about_a_filter(fields: dict[str, bytes], expected: bool) -> None:
    wanted = FilterExpression(
        must=[ORG, OWNED, FieldCondition(key="metadata.saidAt")],
        should=[FieldCondition(key="metadata.blockId", value="b1"), FieldCondition(key="metadata.blockId", values=["b2"])],
        must_not=[FieldCondition(key="metadata.contentRev", value="r1")],
    )
    assert fields_match(fields, wanted) is expected


async def test_a_collection_that_is_not_there_is_dropped_and_a_failed_drop_is_an_error() -> None:
    await service(AsyncMock(side_effect=[ResponseError("Unknown index name"), 0])).delete_collection("c")
    with pytest.raises(RedisConnectionError):
        await service(AsyncMock(side_effect=RedisConnectionError("connection reset"))).delete_collection("c")
