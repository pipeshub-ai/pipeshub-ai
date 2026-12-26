"""What counts as an item a sync removed: in the trash, hidden, and purged later (no live services).

These decide whether every "it was deleted" test passes, so each way of being wrong has to fail: a record deleted
for good, one a person deleted, one still found by search or by its link, an API that is down, and a purge that
stopped half way.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from helper import cross_store, storage_layout
from helper import source_removal as sr
from helper.second_user import SecondUser

pytestmark = pytest.mark.unit

CID, RID, VRID = "conn-1", "rec-1", "vr-1"
TRASHED = {"id": RID, "isDeleted": True, "deleteSource": "CONNECTOR", "deletedAtTimestamp": 1_790_000_000_000}
OWNER = SecondUser(user_id="u1", graph_id="g1", email="owner@example.com", token="t",
                   base_url="http://pipeshub.test", timeout=5)


def _graph(*answers: dict[str, Any] | None) -> MagicMock:
    """A graph whose reads of the record give ``answers`` in turn, the last one from then on."""
    queue = list(answers)
    graph = MagicMock()
    graph.get_document = AsyncMock(side_effect=lambda *_a, **_k: queue.pop(0) if len(queue) > 1 else queue[0])
    return graph


# --------------------------------------------------------------------- #
# In the trash
# --------------------------------------------------------------------- #


async def test_a_record_a_sync_sent_to_the_trash_passes() -> None:
    graph = _graph(TRASHED)
    await sr.assert_in_trash(graph, RID, "plan.txt")
    graph.get_document.assert_awaited_once_with(RID, "records", raise_on_error=True)


@pytest.mark.parametrize("record,why", [
    (None, "gone from the graph"),
    ({**TRASHED, "isDeleted": False}, "live, not in the trash"),
    ({k: v for k, v in TRASHED.items() if k != "isDeleted"}, "live, not in the trash"),
    ({**TRASHED, "deleteSource": "USER"}, "not the connector"),
    ({**TRASHED, "deleteSource": None}, "not the connector"),
    ({**TRASHED, "deletedAtTimestamp": None}, "without a time"),
    ({**TRASHED, "deletedAtTimestamp": 0}, "without a time"),
], ids=["hard-deleted", "live", "no-mark", "by-a-person", "no-source", "no-time", "time-zero"])
async def test_anything_else_is_not_a_removal_by_a_sync(record: dict[str, Any] | None, why: str) -> None:
    with pytest.raises(AssertionError, match=f"plan.txt.*{why}"):
        await sr.assert_in_trash(_graph(record), RID, "plan.txt")


# --------------------------------------------------------------------- #
# Hidden, and reachable before
# --------------------------------------------------------------------- #


class _Resp:
    def __init__(self, status: int, *vrids: str) -> None:
        self.status_code = status
        self.vrids = vrids

    def json(self) -> dict[str, Any]:
        if self.status_code != 200:
            raise ValueError("no JSON body")
        return {"searchResponse": {"searchResults": [{"metadata": {"virtualRecordId": v}} for v in self.vrids]}}


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The search and open answers, given in turn, and who asked."""
    state = SimpleNamespace(search=[_Resp(200)], opened=[404], asked=[])

    def _next(queue: list[Any]) -> object:
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def _search(who: object, connector_id: str, query: str) -> object:
        state.asked.append((getattr(who, "email", who), connector_id, query))
        return _next(state.search)

    monkeypatch.setattr(sr, "_POLL_INTERVAL_SEC", 0.01)
    monkeypatch.setattr(sr, "search_connector_as", _search)
    monkeypatch.setattr(sr, "search_connector_as_admin", _search)
    monkeypatch.setattr(sr, "record_access_status", lambda user, rid: _next(state.opened))
    monkeypatch.setattr(sr, "record_access_status_as_admin", lambda client, rid: _next(state.opened))
    return state


ITEM = {"record_id": RID, "virtual_record_id": VRID, "query": "its own text", "what": "plan.txt"}


@pytest.mark.parametrize("denial", [403, 404])
async def test_hidden_is_a_search_miss_and_a_refused_link(api: SimpleNamespace, denial: int) -> None:
    api.search, api.opened = [_Resp(200, "vr-other")], [denial]
    await sr.assert_hidden("admin-client", CID, **ITEM, timeout=5)
    assert api.asked == [("admin-client", CID, "its own text")]


async def test_hidden_is_asked_as_the_person_who_had_it(api: SimpleNamespace) -> None:
    await sr.assert_hidden("admin-client", CID, **ITEM, as_user=OWNER, timeout=5)
    assert api.asked == [("owner@example.com", CID, "its own text")]


@pytest.mark.parametrize("search,opened,seen", [
    (_Resp(200, VRID), 404, "HTTP 200, a hit; opening it: HTTP 404"),
    (_Resp(200), 200, "HTTP 200, a miss; opening it: HTTP 200"),
    (_Resp(500), 404, "HTTP 500, no usable answer; opening it: HTTP 404"),
    (_Resp(200), 503, "HTTP 200, a miss; opening it: HTTP 503"),
    (_Resp(404), 404, "HTTP 404, no usable answer"),
], ids=["found", "opens", "search-down", "api-down", "owner-refused-the-search"])
async def test_a_record_that_can_be_reached_or_not_asked_about_is_not_hidden(
    api: SimpleNamespace, search: _Resp, opened: int, seen: str,
) -> None:
    api.search, api.opened = [search], [opened]
    with pytest.raises(AssertionError, match=seen):
        await sr.assert_hidden("admin-client", CID, **ITEM, timeout=0.1)


async def test_hidden_waits_for_both_answers_at_once(api: SimpleNamespace) -> None:
    api.search, api.opened = [_Resp(200, VRID), _Resp(200)], [200, 200, 404]
    await sr.assert_hidden("admin-client", CID, **ITEM, timeout=5)
    assert len(api.asked) == 3


@pytest.mark.parametrize("search,opened", [(_Resp(200), 200), (_Resp(200, VRID), 404), (_Resp(500), 500)],
                         ids=["not-found", "not-opened", "down"])
async def test_reachable_needs_a_hit_and_an_open_record(api: SimpleNamespace, search: _Resp, opened: int) -> None:
    api.search, api.opened = [_Resp(200, VRID)], [200]
    await sr.assert_reachable("admin-client", CID, **ITEM, timeout=5)

    api.search, api.opened = [search], [opened]
    with pytest.raises(AssertionError, match="finds and opens record rec-1"):
        await sr.assert_reachable("admin-client", CID, **ITEM, timeout=0.1)


# --------------------------------------------------------------------- #
# A removed container
# --------------------------------------------------------------------- #


@pytest.mark.parametrize("group,removed", [
    (None, True), (SimpleNamespace(is_deleted_at_source=True), True), (SimpleNamespace(is_deleted_at_source=False), False),
], ids=["gone", "kept-for-its-trash", "live"])
async def test_a_group_is_removed_once_gone_or_marked(group: SimpleNamespace | None, *, removed: bool) -> None:
    graph = MagicMock()
    graph.get_record_group_by_external_id = AsyncMock(return_value=group)
    assert await sr.group_removed(graph, CID, "bucket") is removed


# --------------------------------------------------------------------- #
# Purged
# --------------------------------------------------------------------- #

FOOTPRINT = cross_store.RecordFootprint(
    record_name="plan.txt", record_id=RID, virtual_record_id=VRID, org_id="org-1",
    storage_prefix="org-1/PipesHub/records/conn-1/plan.txt", connector_id=CID,
)


def _stores(**left: str) -> list[MagicMock]:
    """The vector, blob and MongoDB probes; a store named in ``left`` still holds the record."""
    out = []
    for name, check in (("vector", "assert_embeddings_gone"), ("blob", "assert_blobs_gone"),
                        ("mongo", "assert_documents_under_path_gone")):
        probe = MagicMock()
        setattr(probe, check, AsyncMock(side_effect=AssertionError(left[name]) if name in left else None))
        out.append(probe)
    return out


async def test_purged_waits_for_the_trash_to_let_go_of_the_record(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cross_store, "_POLL_INTERVAL", 0.01)
    graph = _graph(TRASHED, TRASHED, None)
    await sr.wait_purged(FOOTPRINT, graph, *_stores(), timeout=5)
    assert graph.get_document.await_count == 3


async def test_a_record_still_in_the_trash_is_not_purged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cross_store, "_POLL_INTERVAL", 0.01)
    stores = _stores(vector="2 embeddings survived", mongo="1 document remains")
    with pytest.raises(AssertionError) as caught:
        await sr.wait_purged(FOOTPRINT, _graph(TRASHED), *stores, timeout=0.05)
    message = str(caught.value)
    assert "3 of 4 stores" in message and "in the trash" in message and "MongoDB" in message
    # The graph's delete is what empties the others, so without it they are looked at once, not waited for.
    assert stores[0].assert_embeddings_gone.await_args.kwargs == {"timeout": 0}


async def test_a_purge_that_forgot_a_store_fails() -> None:
    with pytest.raises(AssertionError, match="(?s)1 of 4 stores.*blob storage: 2 files remain"):
        await sr.wait_purged(FOOTPRINT, _graph(None), *_stores(blob="2 files remain"), timeout=5)


async def test_an_unreadable_graph_is_not_a_purge() -> None:
    graph = MagicMock()
    graph.get_document = AsyncMock(side_effect=ConnectionError("graph down"))
    with pytest.raises(ConnectionError):
        await sr.wait_purged(FOOTPRINT, graph, *_stores(), timeout=5)


# --------------------------------------------------------------------- #
# The storage check, while the trash still holds the content
# --------------------------------------------------------------------- #

NOW = 1_790_000_480.0


def _holders(monkeypatch: pytest.MonkeyPatch, purge_timeout: int, *trashed_at: float | None) -> MagicMock:
    """A graph where only trashed records, trashed at these times, hold the content."""
    monkeypatch.setattr(storage_layout, "PURGE_TIMEOUT_SEC", purge_timeout)
    monkeypatch.setattr(storage_layout.time, "time", lambda: NOW)
    records = {
        f"r{i}": {**TRASHED, "deletedAtTimestamp": None if at is None else at * 1000} for i, at in enumerate(trashed_at)
    }
    graph = MagicMock()
    graph.get_records_by_virtual_record_id = AsyncMock(
        side_effect=lambda _vrid, *, raise_on_error, visibility="LIVE": list(records) if visibility == "DELETED" else [])
    graph.get_document = AsyncMock(side_effect=lambda rid, *_a, **_k: records[rid])
    return graph


async def test_content_waiting_for_the_purge_is_no_orphan(monkeypatch: pytest.MonkeyPatch) -> None:
    assert await storage_layout._why_orphaned(_holders(monkeypatch, 480, NOW - 479), VRID) is None
    # Two copies of one file: the content goes with the last of them.
    assert await storage_layout._why_orphaned(_holders(monkeypatch, 480, NOW - 9000, NOW - 5), VRID) is None


async def test_content_the_purge_should_have_taken_is_an_orphan(monkeypatch: pytest.MonkeyPatch) -> None:
    stuck = await storage_layout._why_orphaned(_holders(monkeypatch, 480, NOW - 481), VRID)
    assert stuck and "481s after the delete" in stuck and "480s" in stuck
    # The purge finds records by their time in the trash; one without a time stays for ever.
    assert await storage_layout._why_orphaned(_holders(monkeypatch, 480, None), VRID)


async def test_content_nobody_holds_is_an_orphan(monkeypatch: pytest.MonkeyPatch) -> None:
    assert await storage_layout._why_orphaned(_holders(monkeypatch, 480), VRID) == "no live record holds it"
    assert await storage_layout._why_orphaned(_holders(monkeypatch, 0), VRID) == "no live record holds it"


async def test_the_connector_check_reports_only_content_the_purge_left_behind(monkeypatch: pytest.MonkeyPatch) -> None:
    folder = f"records/{CID}/plan.txt"
    mongo, blob = MagicMock(), MagicMock()
    mongo.stored_record_documents = AsyncMock(return_value=[
        {"_id": f"{kind}-doc", "documentName": f"{kind}_{VRID}", "documentPath": f"org-1/PipesHub/{folder}"}
        for kind in ("record", "metadata")
    ])
    blob.files_under = AsyncMock(return_value=[
        f"/data/org-1/PipesHub/{folder}/{kind}-doc/{kind}_{VRID}.json" for kind in ("record", "metadata")
    ])
    probe = storage_layout.StorageLayoutProbe(mongo, blob, "org-1")

    async def problems(*trashed_at: float) -> list[str]:
        graph = _holders(monkeypatch, 480, *trashed_at)
        graph.get_records_by_status = AsyncMock(return_value=[])  # no live record at all
        return await probe.connector_problems(graph, CID)

    assert await problems(NOW - 60) == []
    for left, why in ((await problems(NOW - 600), "only the trash holds it"), (await problems(), "no live record holds it")):
        assert len(left) == 2 and all(p.startswith("orphan ") and why in p for p in left), left


async def test_a_stack_that_keeps_its_trash_for_days_has_no_overdue_purge(monkeypatch: pytest.MonkeyPatch) -> None:
    assert await storage_layout._why_orphaned(_holders(monkeypatch, 0, NOW - 86_400), VRID) is None
