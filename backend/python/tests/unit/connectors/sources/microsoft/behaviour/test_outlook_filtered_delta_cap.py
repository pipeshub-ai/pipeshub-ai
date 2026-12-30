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
    from ms_graph_fakes import FakeCheckpointStore, MicrosoftCloudStub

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


def as_saved_before_the_cap_fix(checkpoints: FakeCheckpointStore) -> None:
    """The folder links an install had before reads went past the cap: the same fields, without the mark."""
    for key, value in checkpoints.sync_points.items():
        if "/folders/" in key:
            value.pop("read_past_filter_cap", None)


def folder_link(checkpoints: FakeCheckpointStore) -> dict[str, Any]:
    return next(v for k, v in checkpoints.sync_points.items() if "/folders/" in k)


async def cut_by_the_old_reader(outlook: Any, box: CappedFolder, checkpoints: FakeCheckpointStore,  # noqa: ANN401
                                monkeypatch: pytest.MonkeyPatch, cap: int, *, then: list[dict[str, Any]] | None = None) -> None:
    """Runs of a reader that took a filtered round cut at the cap for a complete one, as the connectors did before;
    a second run, after the changes ``then``, continues the saved link."""
    monkeypatch.setattr(OutlookSyncConfig, "FILTERED_DELTA_CAP", 10**9)
    await outlook.run_sync()
    if then is not None:
        box.change(*then)
        await outlook.run_sync()
    monkeypatch.setattr(OutlookSyncConfig, "FILTERED_DELTA_CAP", cap)
    as_saved_before_the_cap_fix(checkpoints)
    box.rounds.clear()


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

    async def _narrowed_after_old_mail_was_stored(self, outlook, store, serve, small_cap) -> CappedFolder:
        """old00001 is stored before the Received Date start moves past it; the folder is then read whole, so its link
        has no filter and later rounds list older mail too."""
        box = serve([*(mail(n) for n in range(10)), mail(1, old=True)], cap=small_cap)
        await outlook.run_sync()
        filter_by_date(outlook)
        box.expired = True
        await outlook.run_sync()
        assert box.rounds == ["whole", "filtered", "whole"]
        box.expired = False
        return box

    async def test_older_mail_unlinked_by_a_full_sync_in_dry_run_is_not_written_back(
        self, outlook, store, serve, small_cap,
    ) -> None:
        box = await self._narrowed_after_old_mail_was_stored(outlook, store, serve, small_cap)
        # The sweep after the full sync takes the links and grants of mail it did not see; in dry run the record stays.
        kept = store.records["old00001"]
        store.records["old00001"] = kept.model_copy(update={"inherit_permissions": False})
        store.record_permissions["old00001"] = []
        store.inherit_edges["old00001"] = False
        written = times_written(store)["old00001"]
        box.change({**mail(1, old=True, change_key="ck2"), "subject": "Edited"})

        await outlook.run_sync()

        assert times_written(store)["old00001"] == written, "an unlinked mail outside the window is not written again"
        assert store.inherit_edges["old00001"] is False
        assert store.record_permissions["old00001"] == []

    async def test_older_mail_still_linked_is_written_on_a_change(self, outlook, store, serve, small_cap) -> None:
        box = await self._narrowed_after_old_mail_was_stored(outlook, store, serve, small_cap)
        written = times_written(store)["old00001"]
        box.change({**mail(1, old=True, change_key="ck2"), "subject": "Edited"})

        await outlook.run_sync()

        assert times_written(store)["old00001"] == written + 1
        assert store.records["old00001"].record_name == "Edited"

    async def test_an_older_mail_edited_past_the_cap_in_a_round_without_the_filter_is_written(
        self, outlook, store, serve, small_cap,
    ) -> None:
        """A link without the filter is never cut, so its round is not dropped part way for a read of the whole folder,
        which leaves older mail out."""
        box = await self._narrowed_after_old_mail_was_stored(outlook, store, serve, small_cap)
        box.change(*(mail(n) for n in range(20, 20 + small_cap)), {**mail(1, old=True, change_key="ck2"), "subject": "Edited"})

        await outlook.run_sync()

        assert store.records["old00001"].record_name == "Edited"
        assert {f"m{n:05d}" for n in range(20, 20 + small_cap)} <= set(store.records)
        assert box.rounds[3:] == ["changes"], "no read of the whole folder after a round that cannot be cut"

    async def test_an_older_mail_removed_past_the_cap_in_a_round_without_the_filter_is_deleted(
        self, outlook, store, serve, small_cap,
    ) -> None:
        box = await self._narrowed_after_old_mail_was_stored(outlook, store, serve, small_cap)
        box.change(*(mail(n) for n in range(20, 20 + small_cap)), removed("old00001"))

        await outlook.run_sync()

        assert "old00001" not in store.records
        assert "old00001" in store.deleted_external

    async def _old_mail_stored_on_a_filtered_link(self, outlook, store, serve, small_cap, checkpoints) -> CappedFolder:
        """old00001 is stored, live and linked, and the folder's saved link carries the date filter, so a round of it
        that reaches the cap is read again whole."""
        box = serve([*(mail(n) for n in range(3)), mail(1, old=True)], cap=small_cap)
        await outlook.run_sync()
        assert "old00001" in store.records
        filter_by_date(outlook)
        for state in box._links.values():
            state.filtered = True
        folder_link(checkpoints)["link_filtered"] = True
        return box

    async def _removed_then_relisted_past_the_cap(self, outlook, box: CappedFolder, small_cap) -> None:
        box.change(removed("old00001"), *(mail(n) for n in range(10, 10 + small_cap)))
        box.on_new_round = lambda: box.change(mail(1, old=True, change_key="ck2"))
        await outlook.run_sync()
        assert box.rounds[-2:] == ["changes", "whole"]

    async def test_an_older_mail_put_back_before_the_whole_read_cancels_its_removal(
        self, outlook, store, serve, small_cap, checkpoints,
    ) -> None:
        box = await self._old_mail_stored_on_a_filtered_link(outlook, store, serve, small_cap, checkpoints)

        await self._removed_then_relisted_past_the_cap(outlook, box, small_cap)

        assert "old00001" in store.records, "the relist cancels the removal the cut round reported"
        assert "old00001" not in store.deleted_external

    async def test_an_older_mail_put_back_then_edited_during_the_whole_read_is_stored_at_its_newer_version(
        self, outlook, store, serve, small_cap, checkpoints,
    ) -> None:
        """Graph lists the mail again at a newer change key in the same read; the saved link moves past that version."""
        box = await self._old_mail_stored_on_a_filtered_link(outlook, store, serve, small_cap, checkpoints)
        rows = box._rows
        edited = {**mail(1, old=True, change_key="ck3"), "subject": "Edited during the read"}
        box._rows = lambda entries, filtered: rows(entries, filtered) + ([] if filtered else [edited])

        await self._removed_then_relisted_past_the_cap(outlook, box, small_cap)

        assert store.records["old00001"].record_name == "Edited during the read"
        assert "old00001" not in store.deleted_external

    async def test_an_older_mail_in_the_trash_put_back_before_the_whole_read_is_not_restored(
        self, outlook, store, serve, small_cap, checkpoints,
    ) -> None:
        box = await self._old_mail_stored_on_a_filtered_link(outlook, store, serve, small_cap, checkpoints)
        store.keep_trash()
        store._remove("old00001")
        written = times_written(store)["old00001"]

        await self._removed_then_relisted_past_the_cap(outlook, box, small_cap)

        assert times_written(store)["old00001"] == written
        assert "old00001" not in store.records
        assert "old00001" not in getattr(store, "restored", [])

    async def test_an_older_mail_unlinked_put_back_before_the_whole_read_is_not_written_back(
        self, outlook, store, serve, small_cap, checkpoints,
    ) -> None:
        box = await self._old_mail_stored_on_a_filtered_link(outlook, store, serve, small_cap, checkpoints)
        kept = store.records["old00001"]
        store.records["old00001"] = kept.model_copy(update={"inherit_permissions": False})
        store.record_permissions["old00001"] = []
        store.inherit_edges["old00001"] = False
        written = times_written(store)["old00001"]

        await self._removed_then_relisted_past_the_cap(outlook, box, small_cap)

        assert times_written(store)["old00001"] == written, "an unlinked mail outside the window is not written again"
        assert "old00001" in store.deleted_external, "its removal stands"

    async def test_a_fresh_read_past_the_cap_looks_up_no_older_mail(self, outlook, store, serve, small_cap, monkeypatch) -> None:
        box = serve([*(mail(n) for n in range(small_cap + 3)), *(mail(n, old=True) for n in range(4))], cap=small_cap)
        await outlook.run_sync()  # without a filter, so the older mail is stored
        filter_by_date(outlook)
        box.expired = True
        written = times_written(store)
        lookups: list[str] = []

        async def counted(message_id: str) -> bool:
            lookups.append(message_id)
            return True

        monkeypatch.setattr(outlook, "_is_mail_stored", counted)

        await outlook.run_sync()

        assert box.rounds[-2:] == ["filtered", "whole"]
        assert lookups == []
        assert all(times_written(store)[f"old{n:05d}"] == written[f"old{n:05d}"] for n in range(4))

    async def test_the_saved_link_records_whether_it_carries_the_filter(self, outlook, store, serve, small_cap, checkpoints) -> None:
        box = serve([mail(n) for n in range(3)], cap=small_cap)
        filter_by_date(outlook)
        await outlook.run_sync()
        assert folder_link(checkpoints)["link_filtered"] is True
        box.change(*(mail(n) for n in range(10, 10 + small_cap)))

        await outlook.run_sync()

        assert box.rounds == ["filtered", "changes", "whole"], "a filtered round at the cap is still read again"
        assert folder_link(checkpoints)["link_filtered"] is False

    async def test_older_mail_in_the_trash_is_not_restored_by_a_change(self, outlook, store, serve, small_cap) -> None:
        box = await self._narrowed_after_old_mail_was_stored(outlook, store, serve, small_cap)
        store.keep_trash()
        store._remove("old00001")
        written = times_written(store)["old00001"]
        box.change({**mail(1, old=True, change_key="ck2"), "subject": "Edited"})

        await outlook.run_sync()

        assert times_written(store)["old00001"] == written
        assert "old00001" not in store.records
        assert "old00001" in store.trash
        assert "old00001" not in getattr(store, "restored", [])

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

    async def test_a_folder_cut_by_a_link_saved_before_the_fix_is_read_whole_once(
        self, outlook, store, serve, small_cap, checkpoints, monkeypatch,
    ) -> None:
        inside = [mail(n) for n in range(small_cap + 5)]
        box = serve([*inside, mail(1, old=True)], cap=small_cap)
        filter_by_date(outlook)
        await cut_by_the_old_reader(outlook, box, checkpoints, monkeypatch, small_cap)
        assert len(store.records) == small_cap, "the old reader stored only the mail of the cut round"

        await outlook.run_sync()

        assert set(store.records) == {m["id"] for m in inside}, "the mail the cut left out comes back"
        assert box.rounds == ["filtered", "whole"]
        assert store.deleted_external == []
        assert folder_link(checkpoints)["read_past_filter_cap"] is True
        box.change(mail(small_cap + 5))

        await outlook.run_sync()

        assert box.rounds == ["filtered", "whole", "changes"], "the folder is read whole only once"
        assert len(store.records) == small_cap + 6

    async def test_a_small_folder_with_a_link_saved_before_the_fix_is_read_again_too(
        self, outlook, store, serve, small_cap, checkpoints, monkeypatch,
    ) -> None:
        """The mail stored cannot show that a round was not cut, so size is no reason to keep a link."""
        box = serve([mail(1), mail(2)], cap=small_cap)
        filter_by_date(outlook)
        await cut_by_the_old_reader(outlook, box, checkpoints, monkeypatch, small_cap)

        await outlook.run_sync()
        await outlook.run_sync()

        assert box.rounds == ["filtered", "changes"]
        assert set(store.records) == {"m00001", "m00002"}

    async def test_without_a_date_filter_a_link_saved_before_the_fix_is_continued(
        self, outlook, store, serve, small_cap, checkpoints, monkeypatch,
    ) -> None:
        box = serve([mail(n) for n in range(small_cap + 5)], cap=small_cap)
        await cut_by_the_old_reader(outlook, box, checkpoints, monkeypatch, small_cap)

        await outlook.run_sync()

        assert box.rounds == ["changes"], "a link without a filter is never cut"

    async def test_the_read_again_deletes_only_mail_that_is_gone(
        self, outlook, store, serve, small_cap, checkpoints, monkeypatch,
    ) -> None:
        inside = [mail(n) for n in range(small_cap + 5)]
        box = serve([*inside, mail(1, old=True)], cap=small_cap)
        filter_by_date(outlook)
        await cut_by_the_old_reader(outlook, box, checkpoints, monkeypatch, small_cap, then=[mail(20), mail(21)])
        assert {"m00020", "m00021"} <= set(store.records), "stored from a later round, past the cut"
        del box.mails["m00003"]  # gone without a removal the old link will ever report

        await outlook.run_sync()

        assert store.deleted_external == ["m00003"], "only the mail missing from the whole folder"
        assert set(store.records) == {m["id"] for m in inside} - {"m00003"} | {"m00020", "m00021"}

    async def test_a_read_again_that_fails_part_way_deletes_nothing_and_keeps_the_old_link(
        self, outlook, store, serve, small_cap, checkpoints, monkeypatch,
    ) -> None:
        inside = [mail(n) for n in range(small_cap + 5)]
        box = serve(inside, cap=small_cap)
        filter_by_date(outlook)
        await cut_by_the_old_reader(outlook, box, checkpoints, monkeypatch, small_cap, then=[mail(20)])
        old_link = dict(folder_link(checkpoints))
        del box.mails["m00003"]
        answer = box.answer

        def fail_inside_the_whole_read(request: httpx.Request) -> httpx.Response:
            state = box._links.get(box.cloud.query(request).get("$deltatoken", ""))
            if state is not None and not state.filtered and state.rows is not None and state.at >= 4:
                return graph_error(400, "ErrorInvalidRequest")
            return answer(request)

        box.cloud.on("GET", delta_path(box.user, box.folder_id), fail_inside_the_whole_read)
        with contextlib.suppress(Exception):  # the personal connector fails a run whose only folder failed
            await outlook.run_sync()

        assert box.rounds == ["filtered", "whole"]
        assert store.deleted_external == [], "neither the cut round nor part of the whole read proves a mail gone"
        assert {"m00003", "m00020"} <= set(store.records)
        assert folder_link(checkpoints) == old_link, "the old link and its missing mark stay, so the next run reads again"
        box.cloud.on("GET", delta_path(box.user, box.folder_id), answer)

        await outlook.run_sync()

        assert store.deleted_external == ["m00003"]
        assert set(store.records) == {m["id"] for m in inside} - {"m00003"} | {"m00020"}
        assert folder_link(checkpoints)["read_past_filter_cap"] is True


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
    assert pages[-1][1:] == ("D", True, False)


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

    assert [m.id for messages, _, _, _ in pages for m in messages] == [m.id for m in inside]
    assert started == rounds
    assert pages[-1][1] == f"{rounds[-1]}-link"


async def test_the_whole_read_after_a_cut_round_looks_up_only_older_mail_that_round_removed(small_cap) -> None:
    older = [Message(id=f"old{n}", change_key=f"ock{n}", received_date_time=WINDOW_START - timedelta(days=n + 1)) for n in range(40)]
    inside = [Message(id=f"m{n}", change_key=f"ck{n}", received_date_time=WINDOW_START + timedelta(minutes=n)) for n in range(small_cap)]
    lookups: list[str] = []

    async def is_stored(message_id: str) -> bool:
        lookups.append(message_id)
        return True

    async def fetch_page(url: str | None, headers: dict[str, str] | None = None, *, filtered: bool = True) -> SimpleNamespace:
        if url == "saved":
            rows = [Message(id="old3", additional_data={"@removed": {"reason": "deleted"}}), *inside]
        else:
            assert url is None and not filtered
            rows = [*older, *inside]
        return SimpleNamespace(success=True, data=SimpleNamespace(value=rows, odata_next_link=None, odata_delta_link="D"))

    pages = [p async for p in read_delta_pages(
        fetch_page, "saved", "inbox", logging.getLogger("test.outlook"), received_after=WINDOW_START, is_stored=is_stored,
    )]

    whole = [m.id for m in pages[-1][0]]
    assert "old3" in whole, "the relist of a mail the cut round removed is handed on"
    assert not set(whole) & {m.id for m in older} - {"old3"}
    assert lookups == ["old3"], "one lookup, for that mail only"


def _cut_round_then_whole_read(saved_round: list[Message], whole_read: list[Message]) -> Callable[..., Any]:
    async def fetch_page(url: str | None, headers: dict[str, str] | None = None, *, filtered: bool = True) -> SimpleNamespace:
        if url == "saved":
            rows = saved_round
        else:
            assert url is None and not filtered
            rows = whole_read
        return SimpleNamespace(success=True, data=SimpleNamespace(value=rows, odata_next_link=None, odata_delta_link="D"))
    return fetch_page


async def _read_counting_lookups(fetch_page: Callable[..., Any]) -> tuple[list[tuple[str, str | None]], list[str]]:
    lookups: list[str] = []

    async def is_stored(message_id: str) -> bool:
        lookups.append(message_id)
        return True

    pages = [p async for p in read_delta_pages(
        fetch_page, "saved", "inbox", logging.getLogger("test.outlook"), received_after=WINDOW_START, is_stored=is_stored,
    )]
    return [(m.id, m.change_key) for messages, _, _, _ in pages for m in messages], lookups


def _older(n: int, change_key: str) -> Message:
    return Message(id=f"old{n}", change_key=change_key, received_date_time=WINDOW_START - timedelta(days=n + 1))


_INSIDE = [Message(id=f"m{n}", change_key=f"ck{n}", received_date_time=WINDOW_START + timedelta(minutes=n)) for n in range(6)]


async def test_a_removed_older_mail_listed_twice_by_the_whole_read_is_handed_on_at_both_versions(small_cap) -> None:
    handed, lookups = await _read_counting_lookups(_cut_round_then_whole_read(
        [Message(id="old3", additional_data={"@removed": {"reason": "deleted"}}), *_INSIDE],
        [_older(1, "a"), _older(3, "k1"), *_INSIDE, _older(3, "k2")],
    ))

    assert [h for h in handed if h[0] == "old3"][-2:] == [("old3", "k1"), ("old3", "k2")]
    assert ("old1", "a") not in handed
    assert lookups == ["old3"]


async def test_an_older_mail_the_cut_round_changed_is_handed_on_again_by_the_whole_read_without_a_lookup(small_cap) -> None:
    handed, lookups = await _read_counting_lookups(_cut_round_then_whole_read(
        [_older(3, "k1"), *_INSIDE[:5], _older(3, "k2")],
        [_older(1, "a"), _older(3, "k3"), *_INSIDE],
    ))

    assert [h for h in handed if h[0] == "old3"] == [("old3", "k1"), ("old3", "k2"), ("old3", "k3")]
    assert ("old1", "a") not in handed
    assert lookups == ["old3"], "one lookup per older mail for the whole call"


async def test_an_older_mail_found_not_live_stays_out_on_every_later_listing(small_cap) -> None:
    lookups: list[str] = []

    async def is_stored(message_id: str) -> bool:
        lookups.append(message_id)
        return False

    fetch_page = _cut_round_then_whole_read(
        [_older(3, "k1"), Message(id="old3", additional_data={"@removed": {"reason": "deleted"}}), *_INSIDE],
        [_older(3, "k2"), *_INSIDE, _older(3, "k3")],
    )
    pages = [p async for p in read_delta_pages(
        fetch_page, "saved", "inbox", logging.getLogger("test.outlook"), received_after=WINDOW_START, is_stored=is_stored,
    )]
    handed = [(m.id, m.change_key) for messages, _, _, _ in pages for m in messages if m.id == "old3"]

    assert handed == [("old3", None)], "only the removal is handed on"
    assert lookups == ["old3"]
