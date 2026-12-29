"""Both Outlook connectors over a mail folder that, like Graph, ends a filtered delta round at 5,000 messages.

"Applying $filter in a delta query returns only up to 5,000 messages": Graph then sends a normal delta link and
no error (https://learn.microsoft.com/en-us/graph/delta-query-messages, read 2026-12-28).
"""

from __future__ import annotations

import contextlib
import logging
from collections import Counter
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
import test_outlook_sync_behaviour as behaviour
from ms_graph_fakes import graph_error, json_response, page
from msgraph.generated.models.message import Message
from test_outlook_sync_behaviour import (  # noqa: F401
    INBOX,
    ME_INBOX,
    OID,
    api,
    connector,
    db,
    delta_path,
    delta_url,
    fresh_notification_backoff,
    message,
    removed,
    run_full_sync,
    set_sync_filters,
)

from app.connectors.sources.microsoft.common.outlook_constants import OutlookSyncConfig
from app.connectors.sources.microsoft.common.outlook_folders import read_delta_pages

if TYPE_CHECKING:
    from collections.abc import Callable

    import httpx
    from ms_graph_fakes import MicrosoftCloudStub

    from app.connectors.sources.microsoft.outlook.connector import OutlookConnector
    from app.connectors.sources.microsoft.outlook_individual.connector import (
        OutlookIndividualConnector,
    )

GRAPH_CAP = 5000
WINDOW_START = datetime(2024, 4, 1, tzinfo=timezone.utc)


def mail(number: int, *, old: bool = False, change_key: str = "ck") -> dict[str, Any]:
    received = WINDOW_START + timedelta(minutes=number) if not old else WINDOW_START - timedelta(days=30, minutes=number)
    stamp = received.strftime("%Y-%m-%dT%H:%M:%SZ")
    name = f"{'old' if old else 'm'}{number:05d}"
    return {**message(name, f"Mail {name}", change_key=f"{change_key}-{name}"), "createdDateTime": stamp,
            "receivedDateTime": stamp, "sentDateTime": stamp}


class CappedFolder:
    """One folder's delta. A filtered round is cut at ``cap`` messages; the query is carried in the links."""

    def __init__(self, cloud: MicrosoftCloudStub, user: str, folder_id: str, mails: list[dict[str, Any]], cap: int = GRAPH_CAP) -> None:
        self.cloud, self.user, self.folder_id, self.cap = cloud, user, folder_id, cap
        self.mails = {m["id"]: m for m in mails}
        self.changes: list[dict[str, Any]] = []
        self.expired = False
        self.rounds: list[str] = []  # "filtered" or "whole" for each full read, "changes" for each saved link
        self.on_new_round = lambda: None
        self._links: dict[str, SimpleNamespace] = {}
        cloud.on("GET", delta_path(user, folder_id), self.answer)

    def change(self, *entries: dict[str, Any]) -> None:
        for entry in entries:
            self.changes.append(entry)
            if "@removed" in entry:
                self.mails.pop(entry["id"], None)
            else:
                self.mails[entry["id"]] = entry

    def _link(self, **state: Any) -> str:  # noqa: ANN401
        token = f"T{len(self._links)}"
        self._links[token] = SimpleNamespace(**state)
        return delta_url(token, self.user, self.folder_id)

    def answer(self, request: httpx.Request) -> httpx.Response:
        query = self.cloud.query(request)
        token = query.get("$deltatoken")
        if token is None:
            self.on_new_round()
            filtered = "$filter" in query
            self.rounds.append("filtered" if filtered else "whole")
            state = SimpleNamespace(filtered=filtered, rows=self._rows(list(self.mails.values()), filtered), at=0, upto=len(self.changes))
        else:
            state = self._links[token]
            if state.rows is None:
                if self.expired:
                    return graph_error(410, "syncStateNotFound")
                self.rounds.append("changes")
                state = SimpleNamespace(filtered=state.filtered, rows=self._rows(self.changes[state.upto:], state.filtered),
                                        at=0, upto=len(self.changes))
        size = OutlookSyncConfig.MESSAGE_PAGE_SIZE
        rows, end = state.rows[state.at:state.at + size], state.at + size
        if end < len(state.rows):
            return json_response(page(rows, next_link=self._link(filtered=state.filtered, rows=state.rows, at=end, upto=state.upto)))
        return json_response(page(rows, delta_link=self._link(filtered=state.filtered, rows=None, at=0, upto=state.upto)))

    def _rows(self, entries: list[dict[str, Any]], filtered: bool) -> list[dict[str, Any]]:
        if not filtered:
            return entries
        start = WINDOW_START.strftime("%Y-%m-%dT%H:%M:%SZ")
        return [m for m in entries if "@removed" in m or m["receivedDateTime"] >= start][:self.cap]


def filter_by_date(outlook: Any) -> None:  # noqa: ANN401
    set_sync_filters(outlook, received_date={
        "operator": "is_after", "type": "datetime", "value": {"start": int(WINDOW_START.timestamp() * 1000), "end": None},
    })


def times_written(store: behaviour.OutlookRecordsDb) -> Counter[str]:
    return Counter(r.external_record_id for batch in store.record_batches for r in batch)


@pytest.fixture
def small_cap(monkeypatch: pytest.MonkeyPatch) -> int:
    """The same limit at a size that keeps a test short (pages of 2, rounds cut at 6)."""
    monkeypatch.setattr(OutlookSyncConfig, "FILTERED_DELTA_CAP", 6, raising=False)
    monkeypatch.setattr(OutlookSyncConfig, "MESSAGE_PAGE_SIZE", 2)
    return 6


class _CapContract:
    """What each connector does; a subclass gives ``outlook``, ``store`` and ``serve``."""

    async def test_a_folder_with_more_mail_in_the_window_than_the_cap_is_read_whole(self, outlook, store, serve, small_cap) -> None:
        inside = [mail(n) for n in range(small_cap + 5)]
        box = serve([*inside, *(mail(n, old=True) for n in range(5))], cap=small_cap)
        filter_by_date(outlook)

        await outlook.run_sync()

        assert set(store.records) == {m["id"] for m in inside}, "every mail in the window and none before it"
        assert set(times_written(store).values()) == {1}, "a mail both reads list is written once"
        assert box.rounds == ["filtered", "whole"]
        assert store.deleted_external == []

    async def test_exactly_the_cap_is_not_taken_for_a_complete_read(self, outlook, store, serve, small_cap) -> None:
        box = serve([mail(n) for n in range(small_cap)], cap=small_cap)
        filter_by_date(outlook)

        await outlook.run_sync()
        box.change(mail(small_cap))
        await outlook.run_sync()

        assert len(store.records) == small_cap + 1
        assert box.rounds == ["filtered", "whole", "changes"], "the re-read happens once"

    async def test_a_reset_of_a_large_folder_deletes_only_the_mail_that_is_gone(self, outlook, store, serve, small_cap) -> None:
        inside = [mail(n) for n in range(small_cap + 5)]
        box = serve([*inside, mail(0, old=True)], cap=small_cap)
        await outlook.run_sync()  # without a date filter, so all of it is stored
        assert len(store.records) == small_cap + 6
        filter_by_date(outlook)
        box.expired = True
        box.change(removed("m00008"))

        await outlook.run_sync()

        assert set(store.deleted_external) == {"m00008"}
        assert set(store.records) == {m["id"] for m in inside} - {"m00008"} | {"old00000"}

    async def test_a_small_folder_reads_and_deletes_as_before(self, outlook, store, serve) -> None:
        box = serve([mail(1), mail(2), mail(1, old=True)])
        filter_by_date(outlook)

        await outlook.run_sync()
        box.change(mail(3), removed("m00001"))
        await outlook.run_sync()

        assert set(store.records) == {"m00002", "m00003"}
        assert box.rounds == ["filtered", "changes"]

    async def test_a_round_of_changes_that_reaches_the_cap_is_read_whole(self, outlook, store, serve, small_cap) -> None:
        box = serve([mail(n) for n in range(3)], cap=small_cap)
        filter_by_date(outlook)
        await outlook.run_sync()
        box.change(removed("m00000"), *(mail(n) for n in range(10, 20)))

        await outlook.run_sync()

        assert set(store.records) == {"m00001", "m00002", *(f"m{n:05d}" for n in range(10, 20))}
        assert box.rounds == ["filtered", "changes", "whole"]

    async def test_a_mail_removed_and_put_back_during_the_reads_is_kept(self, outlook, store, serve, small_cap) -> None:
        box = serve([mail(n) for n in range(3)], cap=small_cap)
        filter_by_date(outlook)
        await outlook.run_sync()
        box.change(removed("m00000"), *(mail(n) for n in range(10, 20)))
        box.on_new_round = lambda: box.change(mail(0))

        await outlook.run_sync()

        assert "m00000" in store.records

    async def test_a_mail_that_leaves_between_the_two_reads_is_removed(self, outlook, store, serve, small_cap) -> None:
        box = serve([mail(n) for n in range(10)], cap=small_cap)
        filter_by_date(outlook)
        box.on_new_round = lambda: box.change(removed("m00000")) if box.rounds else None

        await outlook.run_sync()

        assert set(store.records) == {f"m{n:05d}" for n in range(1, 10)}

    async def test_later_changes_of_a_whole_read_follow_the_date_window(self, outlook, store, serve, small_cap) -> None:
        box = serve([*(mail(n) for n in range(10)), mail(1, old=True)], cap=small_cap)
        await outlook.run_sync()  # no filter yet: old00001 is stored
        filter_by_date(outlook)
        box.expired = True
        await outlook.run_sync()
        assert box.rounds == ["whole", "filtered", "whole"]
        box.expired = False
        box.change({**mail(1, old=True, change_key="ck2"), "subject": "Edited"}, mail(2, old=True), mail(11))

        await outlook.run_sync()

        assert store.records["old00001"].record_name == "Edited", "a stored mail's edit is taken whatever its age"
        assert "old00002" not in store.records, "older than the window and not stored"
        assert "m00011" in store.records

    async def test_a_failure_in_the_second_read_keeps_the_mail_and_saves_no_link(self, outlook, store, serve, small_cap) -> None:
        box = serve([mail(n) for n in range(10)], cap=small_cap)
        filter_by_date(outlook)
        answer = box.answer

        def fail_whole_read(request: httpx.Request) -> httpx.Response:
            query = box.cloud.query(request)
            if "$filter" not in query and "$deltatoken" not in query:
                return graph_error(400, "ErrorInvalidRequest")
            return answer(request)

        box.cloud.on("GET", delta_path(box.user, box.folder_id), fail_whole_read)
        with contextlib.suppress(Exception):  # the personal connector fails a run whose only folder failed
            await outlook.run_sync()
        assert store.deleted_external == []
        box.cloud.on("GET", delta_path(box.user, box.folder_id), answer)

        await outlook.run_sync()

        assert len(store.records) == 10
        assert "changes" not in box.rounds, "the cut read left no link to continue"


class TestTeamConnector(_CapContract):
    @pytest.fixture
    def outlook(self, connector) -> OutlookConnector:  # noqa: F811
        return connector

    @pytest.fixture
    def store(self, db) -> behaviour.OutlookRecordsDb:  # noqa: F811
        return db

    @pytest.fixture
    def serve(self, api) -> Callable[..., CappedFolder]:  # noqa: F811
        return lambda mails, **kwargs: CappedFolder(api, "u-ana", INBOX, mails, **kwargs)

    async def test_a_full_sync_reports_every_mail_as_seen(self, outlook, store, serve, small_cap) -> None:
        inside = [mail(n) for n in range(10)]
        serve([*inside, mail(1, old=True)], cap=small_cap)
        filter_by_date(outlook)

        seen = await run_full_sync(outlook, store)

        assert {m["id"] for m in inside} <= seen["records"]
        assert "old00001" not in seen["records"]


class TestPersonalConnector(_CapContract):
    personal_api = behaviour.TestOutlookPersonal.personal_api
    personal = behaviour.TestOutlookPersonal.personal

    @pytest.fixture
    def outlook(self, personal) -> OutlookIndividualConnector:
        return personal

    @pytest.fixture
    def store(self, personal) -> behaviour.OutlookRecordsDb:
        return self.db

    @pytest.fixture
    def serve(self, personal_api) -> Callable[..., CappedFolder]:
        return lambda mails, **kwargs: CappedFolder(personal_api, OID, ME_INBOX, mails, **kwargs)


async def test_the_links_of_a_shared_mailbox_are_read_from_the_same_unfiltered_page(small_cap) -> None:
    """The page read for a shared mailbox's links must list the mails of the page it stands beside."""
    calls: list[tuple[str | None, bool, bool]] = []

    async def fetch_page(url: str | None, headers: dict[str, str] | None = None, *, filtered: bool = True) -> SimpleNamespace:
        calls.append((url, headers is not None, filtered))
        count = small_cap if filtered else small_cap + 1
        rows = [Message(id=f"m{n}", change_key=f"ck{n}", received_date_time=WINDOW_START, web_link=f"link-{n}") for n in range(count)]
        return SimpleNamespace(success=True, data=SimpleNamespace(value=rows, odata_next_link=None, odata_delta_link="D"))


    pages = [p async for p in read_delta_pages(
        fetch_page, None, "inbox", logging.getLogger("test.outlook"), shared_mailbox=True, received_after=WINDOW_START,
    )]

    assert calls == [(None, False, True), (None, True, True), (None, False, False), (None, True, False)]
    assert [(m.id, m.web_link) for m in pages[-1][0]] == [("m6", "link-6")]
    assert pages[-1][1:] == ("D", True)


@pytest.mark.parametrize(("in_window", "rounds"), [
    (GRAPH_CAP + 250, ["filtered", "whole"]), (GRAPH_CAP, ["filtered", "whole"]), (GRAPH_CAP - 1, ["filtered"]),
])
async def test_the_shared_reader_lists_every_mail_in_the_window_once_at_graphs_real_size(in_window, rounds) -> None:
    """Plain SDK messages, no HTTP: parsing 10,000 mails through the SDK is too slow for a unit shard."""
    inside = [Message(id=f"m{n}", change_key=f"ck{n}", received_date_time=WINDOW_START + timedelta(minutes=n)) for n in range(in_window)]
    older = [Message(id=f"old{n}", change_key=f"ock{n}", received_date_time=WINDOW_START - timedelta(minutes=n + 1)) for n in range(130)]
    started: list[str] = []

    async def fetch_page(url: str | None, headers: dict[str, str] | None = None, *, filtered: bool = True) -> SimpleNamespace:
        if url is None:
            started.append("filtered" if filtered else "whole")
            url = f"{started[-1]}:0"
        kind, at = url.split(":")
        rows, end = inside[:GRAPH_CAP] if kind == "filtered" else older + inside, int(at) + 100
        done = end >= len(rows)
        return SimpleNamespace(success=True, data=SimpleNamespace(
            value=rows[int(at):end], odata_next_link=None if done else f"{kind}:{end}", odata_delta_link=f"{kind}-link" if done else None,
        ))

    pages = [p async for p in read_delta_pages(
        fetch_page, None, "inbox", logging.getLogger("test.outlook"), received_after=WINDOW_START,
    )]

    assert [m.id for messages, _, _ in pages for m in messages] == [m.id for m in inside]
    assert started == rounds
    assert pages[-1][1] == f"{rounds[-1]}-link"
