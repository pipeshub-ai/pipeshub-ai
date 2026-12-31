"""GmailMailboxSync against an in-memory mailbox, store and sync point.

The rules under test (module docstring of gmail_mailbox_sync): the sync point moves only past stored work, a full
read resumes where it stopped, unread threads and messages are read again on the next sync, trash and spam are out
of scope, and an expired history leads to a full read that removes what Gmail no longer has.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any

import pytest
from _gmail_errors_fixtures import http_error
from googleapiclient.errors import HttpError

from app.connectors.sources.google.common.gmail_call_policy import GmailCallPolicy
from app.connectors.sources.google.common.gmail_mailbox_sync import (
    GmailMailboxApi,
    GmailMailboxSync,
    MailboxWindow,
    RecordsIncomplete,
)
from app.connectors.sources.google.common.gmail_sync_health import GmailSyncHealth
from tests.support.log_capture import assert_not_logged

MAILBOX = "a@x.example"


class FakeGmail:
    """One mailbox: threads of messages, a history log, and failures to inject per call."""

    def __init__(self) -> None:
        self.messages: dict[str, dict[str, Any]] = {}
        self.history: list[dict[str, Any]] = []
        self.history_id = 100
        self.min_history = 0
        self.fail: dict[str, list[BaseException]] = {}
        self.page_size = 2
        self.formats: list[tuple[str, str]] = []  # (message id, format) of each messages.get

    def add(self, mid: str, tid: str, labels: list[str], date: int) -> None:
        self.messages[mid] = {"id": mid, "threadId": tid, "labelIds": labels, "internalDate": str(date)}
        self.history_id += 3
        self.history.append({"id": str(self.history_id), "messagesAdded": [{"message": dict(self.messages[mid])}]})

    def relabel(self, mid: str, labels: list[str]) -> None:
        self.messages[mid]["labelIds"] = labels
        self.history_id += 3
        self.history.append({"id": str(self.history_id),
                             "labelsAdded": [{"message": dict(self.messages[mid]), "labelIds": labels}]})

    def change_labels(self, mid: str, added: list[str] = (), removed: list[str] = ()) -> None:
        """A label change as Google documents it: the history names the message by id and thread id only."""
        before = self.messages[mid]["labelIds"]
        self.messages[mid]["labelIds"] = [lab for lab in before if lab not in removed] + \
            [lab for lab in added if lab not in before]
        ref = {"id": mid, "threadId": self.messages[mid]["threadId"]}
        for kind, labels in (("labelsAdded", added), ("labelsRemoved", removed)):
            if labels:
                self.history_id += 3
                self.history.append({"id": str(self.history_id), "messages": [ref],
                                     kind: [{"message": dict(ref), "labelIds": list(labels)}]})

    def delete(self, mid: str) -> None:
        gone = self.messages.pop(mid)
        self.history_id += 3
        self.history.append({"id": str(self.history_id), "messagesDeleted": [{"message": gone}]})

    def _maybe_fail(self, name: str) -> None:
        if self.fail.get(name):
            raise self.fail[name].pop(0)

    async def users_get_profile(self, userId: str) -> dict[str, Any]:
        return {"emailAddress": MAILBOX, "historyId": str(self.history_id)}

    async def users_threads_list(self, userId: str, maxResults: int, pageToken: str | None, q: str | None) -> dict:
        self._maybe_fail("threads.list")
        threads = sorted({m["threadId"] for m in self.messages.values()
                          if not set(m["labelIds"]) & {"TRASH", "SPAM"}})
        start = int(pageToken or 0)
        page = threads[start:start + self.page_size]
        out: dict[str, Any] = {"threads": [{"id": t} for t in page]}
        if start + self.page_size < len(threads):
            out["nextPageToken"] = str(start + self.page_size)
        return out

    async def users_threads_get(self, userId: str, **kwargs) -> dict:
        thread_id = kwargs["id"]
        self._maybe_fail(f"threads.get:{thread_id}")
        msgs = [dict(m) for m in self.messages.values() if m["threadId"] == thread_id]
        if not msgs:
            raise http_error(404, "notFound")
        return {"id": thread_id, "messages": msgs}

    async def users_messages_get(self, userId: str, **kwargs) -> dict:
        message_id = kwargs["id"]
        self.formats.append((message_id, kwargs["format"]))
        self._maybe_fail(f"messages.get:{message_id}")
        if message_id not in self.messages:
            raise http_error(404, "notFound")
        message = dict(self.messages[message_id])
        if kwargs["format"] == "minimal":
            return {k: message[k] for k in ("id", "threadId", "labelIds")}
        return message

    async def users_history_list(self, userId: str, startHistoryId: str, historyTypes: list[str], maxResults: int,
                                 pageToken: str | None) -> dict:
        self._maybe_fail("history.list")
        if int(startHistoryId) < self.min_history:
            raise http_error(404, "notFound")
        records = [r for r in self.history if int(r["id"]) > int(startHistoryId)]
        return {"historyId": str(self.history_id), **({"history": records} if records else {})}


class FakeStore:
    """The parts of DataSourceEntitiesProcessor the mailbox sync uses, over a dict of records."""

    def __init__(self) -> None:
        self.records: dict[str, SimpleNamespace] = {}
        self.siblings: list[tuple[str, str]] = []
        self.fail_writes = 0
        self.writes = 0
        self.mail_labels: dict[str, list[str]] = {}  # the mails documents' labelIds, by record id
        self.label_writes = 0
        self.metadata_writes = 0
        self.fail_label_reads = 0
        self.vanish_before_label_write: list[str] = []

    async def get_record_by_external_id(self, connector_id: str, external_id: str) -> SimpleNamespace | None:
        return self.records.get(external_id)

    async def on_new_records(self, batch: list, replace_permissions: bool = True) -> None:
        if self.fail_writes:
            self.fail_writes -= 1
            raise RuntimeError("store down")
        self.writes += 1
        for record, _ in batch:
            self.records[record.external_record_id] = record
            self.mail_labels[record.id] = list(record.label_ids)

    async def on_record_metadata_update(self, record: SimpleNamespace) -> None:
        self.metadata_writes += 1
        self.records[record.external_record_id] = record
        self.mail_labels[record.id] = list(record.label_ids)

    async def get_nodes_by_field_in(self, collection: str, field: str, values: list, return_fields: list,
                                    *, raise_on_error: bool = False) -> list[dict]:
        assert (collection, field, raise_on_error) == ("mails", "_key", True)
        if self.fail_label_reads:
            self.fail_label_reads -= 1
            raise RuntimeError("store down")
        return [{"_key": key, "labelIds": self.mail_labels[key]} for key in values if key in self.mail_labels]

    async def batch_update_nodes(self, nodes: list[dict], collection: str) -> bool:
        assert collection == "mails"
        self.label_writes += 1
        for key in self.vanish_before_label_write:
            self.mail_labels.pop(key, None)
        found = True
        for node in nodes:
            assert set(node) == {"_key", "labelIds"}, "a label change writes the labels alone"
            if node["_key"] not in self.mail_labels:
                found = False  # as the stores: an update creates nothing, and says only that some node was missing
                continue
            self.mail_labels[node["_key"]] = list(node["labelIds"])
        return found

    def labels_of(self, mid: str) -> list[str]:
        return sorted(self.mail_labels[self.records[mid].id])

    async def create_record_relation(self, a: str, b: str, kind: str) -> None:
        ids = {r.id for r in self.records.values()}
        assert a in ids and b in ids, "a link is written only between stored records"
        self.siblings.append((a, b))

    async def get_records_by_parent(self, connector_id: str, parent: str, record_type: str) -> list:
        return [r for r in self.records.values() if getattr(r, "parent", None) == parent]

    async def on_record_deleted(self, record_id: str) -> None:
        for ext, record in list(self.records.items()):
            if record.id == record_id:
                del self.records[ext]

    async def get_records_in_record_group(self, connector_id: str, group: str, limit: int,
                                          after: str | None = None) -> list:
        page = sorted((r for r in self.records.values() if r.external_record_group_id == group), key=lambda r: r.id)
        if after:
            page = [r for r in page if r.id > after]
        return page[:limit]


class FakeSyncPoint:
    def __init__(self) -> None:
        self.data: dict[str, dict] = {}

    async def read_sync_point(self, key: str) -> dict:
        return dict(self.data.get(key, {}))

    async def update_sync_point(self, key: str, value: dict) -> None:
        self.data[key] = dict(value)


async def build_records(message: dict, thread_id: str) -> list:
    labels = message.get("labelIds") or []
    group = f"{MAILBOX}:{'SENT' if 'SENT' in labels else 'INBOX' if 'INBOX' in labels else 'OTHERS'}"
    record = SimpleNamespace(id=f"r-{message['id']}", external_record_id=message["id"], record_type="MAIL",
                             external_record_group_id=group, source_created_at=int(message["internalDate"]),
                             label_ids=list(labels))
    return [(record, [])]


class NoWait:
    async def __call__(self, seconds: float) -> None:
        return None


def make(gmail: FakeGmail, store: FakeStore, point: FakeSyncPoint, health: GmailSyncHealth | None = None,
         window: MailboxWindow | None = None) -> GmailMailboxSync:
    async def datasource() -> FakeGmail:
        return gmail

    policy = GmailCallPolicy(logging.getLogger("t"), sleep=NoWait())
    return GmailMailboxSync(mailbox=MAILBOX, api=GmailMailboxApi(datasource, MAILBOX, policy),
                            build_records=build_records, processor=store, connector_id="c", sync_point=point,
                            sync_point_key="k", health=health or GmailSyncHealth(), logger=logging.getLogger("t"),
                            window=window or MailboxWindow(), batch_size=2)


def mailbox_of(n: int) -> FakeGmail:
    gmail = FakeGmail()
    for i in range(n):
        gmail.add(f"m{i}", f"t{i}", ["INBOX"], 1000 + i)
    return gmail


@pytest.mark.asyncio
async def test_first_sync_stores_every_thread_and_sets_the_cursor() -> None:
    gmail, store, point = mailbox_of(5), FakeStore(), FakeSyncPoint()
    await make(gmail, store, point).run()
    assert set(store.records) == {f"m{i}" for i in range(5)}
    assert point.data["k"]["historyId"] == "115" and point.data["k"]["fullSyncHistoryId"] is None


@pytest.mark.asyncio
async def test_an_interrupted_full_read_resumes_without_skipping() -> None:
    gmail, store, point = mailbox_of(6), FakeStore(), FakeSyncPoint()
    calls = {"n": 0}
    original = gmail.users_threads_list

    async def second_page_breaks(**kwargs) -> dict:
        calls["n"] += 1
        if calls["n"] == 2:
            raise http_error(400, "invalidArgument", "Bad Request")
        return await original(**kwargs)

    gmail.users_threads_list = second_page_breaks  # type: ignore[method-assign]
    with pytest.raises(HttpError):
        await make(gmail, store, point).run()
    assert not point.data["k"].get("historyId"), "the cursor is not set while the read is unfinished"
    assert point.data["k"]["fullSyncPageToken"] == "2", "the read records the page it reached after storing it"
    gmail.users_threads_list = original  # type: ignore[method-assign]
    await make(gmail, store, point).run()
    assert set(store.records) == {f"m{i}" for i in range(6)}


@pytest.mark.asyncio
async def test_a_failed_thread_is_read_on_the_next_sync(caplog) -> None:
    gmail, store, point = mailbox_of(3), FakeStore(), FakeSyncPoint()
    failure = http_error(400, "invalidArgument")
    failure.uri = f"https://gmail.googleapis.com/gmail/v1/users/{MAILBOX}/threads/t1"
    gmail.fail["threads.get:t1"] = [failure]
    health = GmailSyncHealth()
    await make(gmail, store, point, health).run()
    assert "m1" not in store.records and not health.complete
    assert_not_logged(caplog.records, MAILBOX)
    assert point.data["k"]["retryThreads"] == ["t1"]
    await make(gmail, store, point).run()
    assert "m1" in store.records and point.data["k"]["retryThreads"] == []


@pytest.mark.asyncio
async def test_incremental_follows_adds_moves_trash_spam_and_deletes() -> None:
    gmail, store, point = mailbox_of(4), FakeStore(), FakeSyncPoint()
    await make(gmail, store, point).run()
    gmail.add("new", "t0", ["Label_3"], 2000)  # a filter skipped the inbox
    gmail.relabel("m1", ["Label_3"])  # archived
    gmail.relabel("m2", ["TRASH"])
    gmail.relabel("m3", ["SPAM"])
    gmail.delete("m0")
    await make(gmail, store, point).run()
    assert "new" in store.records
    assert store.records["m1"].external_record_group_id == f"{MAILBOX}:OTHERS"
    assert not {"m0", "m2", "m3"} & set(store.records)


@pytest.mark.asyncio
async def test_a_label_added_without_a_folder_move_is_written_alone() -> None:
    gmail, store, point = mailbox_of(2), FakeStore(), FakeSyncPoint()
    gmail.messages["m0"]["labelIds"] = ["INBOX", "UNREAD"]
    await make(gmail, store, point).run()
    writes = store.writes
    gmail.change_labels("m0", added=["STARRED", "Label_7"])
    sync = make(gmail, store, point)
    await sync.run()
    assert store.labels_of("m0") == ["INBOX", "Label_7", "STARRED", "UNREAD"]
    assert store.records["m0"].external_record_group_id == f"{MAILBOX}:INBOX"
    assert (store.writes, store.metadata_writes) == (writes, 0), "no record is rebuilt, so nothing is indexed again"
    assert gmail.formats[-1] == ("m0", "minimal") and sync.api.calls.get("messages.get:full") is None
    assert sync.stats["relabelled"] == 1


@pytest.mark.asyncio
async def test_a_label_removed_without_a_folder_move_is_written_alone() -> None:
    gmail, store, point = mailbox_of(2), FakeStore(), FakeSyncPoint()
    gmail.messages["m1"]["labelIds"] = ["INBOX", "UNREAD", "Label_7"]
    await make(gmail, store, point).run()
    gmail.change_labels("m1", removed=["UNREAD", "Label_7"])
    await make(gmail, store, point).run()
    assert store.labels_of("m1") == ["INBOX"]
    assert store.labels_of("m0") == ["INBOX"], "a message history did not name is left alone"


@pytest.mark.asyncio
async def test_a_label_change_with_labels_in_the_history_needs_no_read() -> None:
    gmail, store, point = mailbox_of(1), FakeStore(), FakeSyncPoint()
    await make(gmail, store, point).run()
    gmail.relabel("m0", ["INBOX", "IMPORTANT"])
    sync = make(gmail, store, point)
    await sync.run()
    assert store.labels_of("m0") == ["IMPORTANT", "INBOX"]
    assert not any(name.startswith("messages.get") for name in sync.api.calls)


@pytest.mark.asyncio
async def test_labels_that_did_not_change_are_not_written_again() -> None:
    gmail, store, point = mailbox_of(1), FakeStore(), FakeSyncPoint()
    await make(gmail, store, point).run()
    gmail.change_labels("m0", added=["STARRED"])
    gmail.change_labels("m0", removed=["STARRED"])
    await make(gmail, store, point).run()
    assert store.labels_of("m0") == ["INBOX"] and store.label_writes == 0


@pytest.mark.asyncio
async def test_a_mail_removed_before_its_label_write_is_not_counted_written() -> None:
    gmail, store, point = mailbox_of(2), FakeStore(), FakeSyncPoint()
    await make(gmail, store, point).run()
    gmail.change_labels("m0", added=["STARRED"])
    gmail.change_labels("m1", added=["STARRED"])
    store.vanish_before_label_write = ["r-m1"]
    sync = make(gmail, store, point)
    await sync.run()
    assert store.mail_labels["r-m0"] == ["INBOX", "STARRED"] and "r-m1" not in store.mail_labels
    assert sync.stats["relabelled"] == 1


@pytest.mark.asyncio
async def test_a_label_change_that_moves_the_message_rebuilds_it() -> None:
    gmail, store, point = mailbox_of(1), FakeStore(), FakeSyncPoint()
    await make(gmail, store, point).run()
    gmail.change_labels("m0", removed=["INBOX"], added=["Label_7"])
    await make(gmail, store, point).run()
    assert store.records["m0"].external_record_group_id == f"{MAILBOX}:OTHERS"
    assert store.labels_of("m0") == ["Label_7"] and store.metadata_writes == 1
    assert [fmt for mid, fmt in gmail.formats if mid == "m0"] == ["minimal", "full"]


@pytest.mark.asyncio
async def test_a_label_change_that_trashes_the_message_needs_no_full_read() -> None:
    gmail, store, point = mailbox_of(1), FakeStore(), FakeSyncPoint()
    await make(gmail, store, point).run()
    gmail.change_labels("m0", removed=["INBOX"], added=["TRASH"])
    await make(gmail, store, point).run()
    assert "m0" not in store.records
    assert [fmt for mid, fmt in gmail.formats if mid == "m0"] == ["minimal"]


@pytest.mark.asyncio
async def test_a_failed_label_read_is_kept_for_the_next_sync(caplog) -> None:
    gmail, store, point = mailbox_of(1), FakeStore(), FakeSyncPoint()
    await make(gmail, store, point).run()
    gmail.change_labels("m0", added=["Label_secret_name"])
    gmail.fail["messages.get:m0"] = [http_error(400, "invalidArgument")]
    with caplog.at_level(logging.DEBUG):
        await make(gmail, store, point).run()
    assert store.labels_of("m0") == ["INBOX"] and point.data["k"]["retryMessages"] == ["m0"]
    await make(gmail, store, point).run()
    assert store.labels_of("m0") == ["INBOX", "Label_secret_name"] and point.data["k"]["retryMessages"] == []
    assert_not_logged(caplog.records, "Label_secret_name")
    assert_not_logged(caplog.records, MAILBOX)


@pytest.mark.asyncio
async def test_a_failed_stored_label_read_fails_the_sync_and_moves_nothing() -> None:
    gmail, store, point = mailbox_of(1), FakeStore(), FakeSyncPoint()
    await make(gmail, store, point).run()
    cursor = point.data["k"]["historyId"]
    gmail.change_labels("m0", added=["STARRED"])
    store.fail_label_reads = 1
    with pytest.raises(RuntimeError):
        await make(gmail, store, point).run()
    assert point.data["k"]["historyId"] == cursor and store.labels_of("m0") == ["INBOX"]
    await make(gmail, store, point).run()
    assert store.labels_of("m0") == ["INBOX", "STARRED"]


@pytest.mark.asyncio
async def test_expired_history_writes_the_labels_gmail_has_now() -> None:
    gmail, store, point = mailbox_of(2), FakeStore(), FakeSyncPoint()
    gmail.messages["m0"]["labelIds"] = ["INBOX", "UNREAD"]
    await make(gmail, store, point).run()
    gmail.change_labels("m0", added=["STARRED"], removed=["UNREAD"])
    gmail.min_history = gmail.history_id + 1
    sync = make(gmail, store, point)
    await sync.run()
    assert store.labels_of("m0") == ["INBOX", "STARRED"]
    assert point.data["k"]["fullSyncReconcile"] is False and sync.api.calls.get("history.list") == 1


@pytest.mark.asyncio
async def test_a_history_error_moves_nothing() -> None:
    gmail, store, point = mailbox_of(2), FakeStore(), FakeSyncPoint()
    await make(gmail, store, point).run()
    cursor = point.data["k"]["historyId"]
    gmail.add("late", "t9", ["INBOX"], 3000)
    gmail.fail["history.list"] = [http_error(400, "invalidArgument")]
    with pytest.raises(HttpError):
        await make(gmail, store, point).run()
    assert point.data["k"]["historyId"] == cursor
    await make(gmail, store, point).run()
    assert "late" in store.records


@pytest.mark.asyncio
async def test_a_store_failure_moves_nothing() -> None:
    gmail, store, point = mailbox_of(2), FakeStore(), FakeSyncPoint()
    await make(gmail, store, point).run()
    cursor = point.data["k"]["historyId"]
    gmail.add("late", "t9", ["INBOX"], 3000)
    store.fail_writes = 1
    with pytest.raises(RuntimeError):
        await make(gmail, store, point).run()
    assert point.data["k"]["historyId"] == cursor
    await make(gmail, store, point).run()
    assert "late" in store.records


@pytest.mark.asyncio
async def test_a_failed_message_read_is_kept_and_read_again() -> None:
    gmail, store, point = mailbox_of(1), FakeStore(), FakeSyncPoint()
    await make(gmail, store, point).run()
    gmail.add("late", "t9", ["INBOX"], 3000)
    gmail.fail["messages.get:late"] = [http_error(400, "invalidArgument")]
    await make(gmail, store, point).run()
    assert "late" not in store.records and point.data["k"]["retryMessages"] == ["late"]
    await make(gmail, store, point).run()
    assert "late" in store.records and point.data["k"]["retryMessages"] == []


@pytest.mark.asyncio
async def test_a_failed_thread_keeps_reconciliation_until_the_next_full_read() -> None:
    gmail, store, point = mailbox_of(3), FakeStore(), FakeSyncPoint()
    await make(gmail, store, point).run()
    gmail.delete("m0")
    gmail.min_history = gmail.history_id + 1
    gmail.fail["threads.get:t2"] = [http_error(400, "invalidArgument")]
    await make(gmail, store, point).run()
    assert "m0" in store.records, "a reconciliation that could not read a thread removes nothing"
    assert point.data["k"]["fullSyncReconcile"] is True
    await make(gmail, store, point).run()
    assert "m0" not in store.records and "m2" in store.records
    assert point.data["k"]["fullSyncReconcile"] is False


@pytest.mark.asyncio
async def test_expired_history_reads_again_and_removes_what_is_gone() -> None:
    gmail, store, point = mailbox_of(3), FakeStore(), FakeSyncPoint()
    await make(gmail, store, point).run()
    gmail.delete("m1")
    gmail.add("during", "t7", ["INBOX"], 4000)
    gmail.min_history = gmail.history_id + 1
    await make(gmail, store, point).run()
    assert "during" in store.records and "m1" not in store.records and "m0" in store.records


@pytest.mark.asyncio
async def test_expired_history_keeps_mail_outside_the_window() -> None:
    gmail, store, point = mailbox_of(3), FakeStore(), FakeSyncPoint()
    await make(gmail, store, point).run()
    gmail.min_history = gmail.history_id + 1
    await make(gmail, store, point, window=MailboxWindow(start_ms=1001)).run()
    assert "m0" in store.records, "a record older than the window is not known to be gone"


@pytest.mark.asyncio
async def test_trashed_message_in_a_live_thread_is_not_stored() -> None:
    gmail, store, point = FakeGmail(), FakeStore(), FakeSyncPoint()
    gmail.add("a", "t", ["INBOX"], 1)
    gmail.add("b", "t", ["TRASH"], 2)
    gmail.add("c", "t", ["SENT"], 3)
    await make(gmail, store, point).run()
    assert set(store.records) == {"a", "c"}
    assert store.siblings == [("r-a", "r-c")]


@pytest.mark.asyncio
async def test_old_sync_point_written_mid_read_restarts_the_read() -> None:
    gmail, store, point = mailbox_of(3), FakeStore(), FakeSyncPoint()
    point.data["k"] = {"pageToken": "2", "historyId": "50"}
    await make(gmail, store, point).run()
    assert set(store.records) == {"m0", "m1", "m2"}
    assert point.data["k"]["historyId"] == "50", "the read resumes the history from where the old read began"


@pytest.mark.asyncio
async def test_a_saved_page_token_gmail_refuses_restarts_the_read_once() -> None:
    gmail, store, point = mailbox_of(4), FakeStore(), FakeSyncPoint()
    point.data["k"] = {"fullSyncHistoryId": "100", "fullSyncPageToken": "stale"}
    original = gmail.users_threads_list

    async def refuses_stale(**kwargs) -> dict:
        if kwargs.get("pageToken") == "stale":
            raise http_error(400, "invalidArgument", "Invalid pageToken")
        return await original(**kwargs)

    gmail.users_threads_list = refuses_stale  # type: ignore[method-assign]
    await make(gmail, store, point).run()
    assert set(store.records) == {f"m{i}" for i in range(4)}


@pytest.mark.asyncio
async def test_a_page_refused_mid_read_fails_the_mailbox_instead_of_looping() -> None:
    gmail, store, point = mailbox_of(6), FakeStore(), FakeSyncPoint()
    original = gmail.users_threads_list

    async def page_two_always_refused(**kwargs) -> dict:
        if kwargs.get("pageToken"):
            raise http_error(400, "invalidArgument", "Bad Request")
        return await original(**kwargs)

    gmail.users_threads_list = page_two_always_refused  # type: ignore[method-assign]
    with pytest.raises(HttpError):
        await make(gmail, store, point).run()


class Unanswered:
    """build_records for a mailbox where Google does not answer for a file some messages link to (`missing`)."""

    def __init__(self, *missing: str) -> None:
        self.missing = set(missing)
        self.built: list[str] = []

    async def __call__(self, message: dict, thread_id: str) -> list:
        self.built.append(message["id"])
        records = await build_records(message, thread_id)
        if message["id"] in self.missing:
            raise RecordsIncomplete(records)
        return records


def with_build(sync: GmailMailboxSync, build: Unanswered) -> GmailMailboxSync:
    sync.build_records = build
    return sync


@pytest.mark.asyncio
async def test_a_thread_whose_records_are_incomplete_is_read_again_until_they_are_complete() -> None:
    # A link stored with placeholder values was never replaced: an unchanged mail is not read again. The mail is
    # stored, and its thread is read again on the next sync until every record could be built.
    gmail, store, point = mailbox_of(3), FakeStore(), FakeSyncPoint()
    build = Unanswered("m1")
    await with_build(make(gmail, store, point), build).run()
    assert {"m0", "m1", "m2"} <= set(store.records)
    assert point.data["k"]["retryThreads"] == ["t1"]
    build.built.clear()
    await with_build(make(gmail, store, point), build).run()  # Google still does not answer
    assert build.built == ["m1"] and point.data["k"]["retryThreads"] == ["t1"]
    build.missing.clear()
    build.built.clear()
    await with_build(make(gmail, store, point), build).run()
    assert build.built == ["m1"] and point.data["k"]["retryThreads"] == []
    build.built.clear()
    await with_build(make(gmail, store, point), build).run()
    assert build.built == []


@pytest.mark.asyncio
async def test_an_incomplete_thread_does_not_hold_back_removing_what_gmail_no_longer_has() -> None:
    # The thread was read, so the full read saw all its messages: only a thread that could not be read keeps the
    # removal for a later read.
    gmail, store, point = mailbox_of(3), FakeStore(), FakeSyncPoint()
    await make(gmail, store, point).run()
    gmail.delete("m2")
    gmail.min_history = gmail.history_id + 1
    await with_build(make(gmail, store, point), Unanswered("m1")).run()
    assert "m2" not in store.records and {"m0", "m1"} <= set(store.records)
    assert point.data["k"]["retryThreads"] == ["t1"] and not point.data["k"]["fullSyncReconcile"]


@pytest.mark.asyncio
async def test_a_new_message_with_incomplete_records_is_read_again_through_its_thread() -> None:
    gmail, store, point = mailbox_of(2), FakeStore(), FakeSyncPoint()
    await make(gmail, store, point).run()
    gmail.add("m9", "t9", ["INBOX"], 5000)
    build = Unanswered("m9")
    await with_build(make(gmail, store, point), build).run()
    assert "m9" in store.records and point.data["k"]["retryThreads"] == ["t9"]
    build.missing.clear()
    build.built.clear()
    await with_build(make(gmail, store, point), build).run()
    assert build.built == ["m9"] and point.data["k"]["retryThreads"] == []


class CheckpointFailsOnce(FakeSyncPoint):
    """Refuses the first write that moves the history id on, as a store going down or the process stopping right
    after the run stored its records would."""

    def __init__(self, data: dict[str, dict]) -> None:
        super().__init__()
        self.data = data
        self.failed = False

    async def update_sync_point(self, key: str, value: dict) -> None:
        if not self.failed and value.get("historyId") != self.data.get(key, {}).get("historyId"):
            self.failed = True
            raise RuntimeError("checkpoint store down")
        await super().update_sync_point(key, value)


@pytest.mark.asyncio
async def test_a_retry_is_kept_when_the_checkpoint_after_the_records_is_lost() -> None:
    # The partial mail is stored before the run's last checkpoint. Were the retry saved only with it, a lost
    # checkpoint would lose the retry too, and replaying the history finds the stored mail unchanged and never
    # builds it again.
    gmail, store, point = mailbox_of(2), FakeStore(), FakeSyncPoint()
    await make(gmail, store, point).run()
    gmail.add("m9", "t9", ["INBOX"], 5000)
    build = Unanswered("m9")
    failing = CheckpointFailsOnce(point.data)
    with pytest.raises(RuntimeError):
        await with_build(make(gmail, store, failing), build).run()
    assert "m9" in store.records
    build.missing.clear()
    build.built.clear()
    await with_build(make(gmail, store, failing), build).run()
    assert build.built == ["m9"] and failing.data["k"]["retryThreads"] == []


class WatchedLock(asyncio.Lock):
    """A write lock that says when a second writer has to wait for it."""

    def __init__(self, contended: asyncio.Event) -> None:
        super().__init__()
        self.contended = contended

    async def acquire(self) -> bool:
        if self.locked():
            self.contended.set()
        return await super().acquire()


class OverlapStore(FakeStore):
    """Records how many writes (new records, moves, deletes) run at once.

    A write of a kind in `hold` waits inside the store until that kind's event is set, so a test can keep one write
    open while the other mailbox reaches its own write. `competitor` is set once a second write is inside the store.
    """

    def __init__(self) -> None:
        super().__init__()
        self.running = 0
        self.most_at_once = 0
        self.kinds_at_once: set[frozenset[str]] = set()
        self._now: list[str] = []
        self.hold: dict[str, asyncio.Event] = {}
        self.entered: dict[str, asyncio.Event] = {kind: asyncio.Event() for kind in ("new", "move", "delete")}
        self.competitor = asyncio.Event()

    async def _write(self, kind: str, write: Any) -> None:  # noqa: ANN401 - the wrapped store call
        self.running += 1
        self._now.append(kind)
        self.most_at_once = max(self.most_at_once, self.running)
        if self.running > 1:
            self.kinds_at_once.add(frozenset(self._now))
            self.competitor.set()
        self.entered[kind].set()
        try:
            if kind in self.hold:
                await self.hold[kind].wait()
            await write
        finally:
            self.running -= 1
            self._now.remove(kind)

    async def on_new_records(self, batch: list, replace_permissions: bool = True) -> None:
        await self._write("new", super().on_new_records(batch, replace_permissions))

    async def on_record_metadata_update(self, record: SimpleNamespace) -> None:
        await self._write("move", super().on_record_metadata_update(record))

    async def on_record_deleted(self, record_id: str) -> None:
        await self._write("delete", super().on_record_deleted(record_id))


@pytest.mark.asyncio
@pytest.mark.parametrize("shared_lock,most_at_once", [(True, 1), (False, 2)])
async def test_mailboxes_sharing_a_write_lock_write_one_at_a_time(shared_lock: bool, most_at_once: int) -> None:
    # Side-by-side mailboxes link the same people, and their concurrent record transactions deadlocked on them.
    store = OverlapStore()
    lock = WatchedLock(store.competitor) if shared_lock else None
    release = store.hold["new"] = asyncio.Event()
    syncs = []
    for _ in range(2):
        sync = make(mailbox_of(4), store, FakeSyncPoint())
        sync.write_lock = lock
        syncs.append(sync)
    both = asyncio.gather(*(s.run() for s in syncs))
    # The first write stays open until the other mailbox is inside the store too, or waiting for the lock.
    await asyncio.wait_for(store.competitor.wait(), timeout=10)
    release.set()
    await asyncio.wait_for(both, timeout=10)
    assert store.most_at_once == most_at_once
    assert set(store.records) == {f"m{i}" for i in range(4)}


@pytest.mark.asyncio
@pytest.mark.parametrize("shared_lock", [True, False])
@pytest.mark.parametrize("kind", ["move", "delete"])
async def test_moves_and_deletes_take_the_write_lock_too(shared_lock: bool, kind: str) -> None:
    # A move rewrites a mail's person edges and a delete detaches them, so either one running beside another
    # mailbox's record write locks the same people in a different order, like two record writes do.
    store = OverlapStore()
    first = mailbox_of(6)
    first_point = FakeSyncPoint()
    await make(first, store, first_point).run()
    first.relabel("m0", ["Label_3"])  # archived: leaves INBOX
    first.relabel("m1", ["SENT"])
    first.delete("m2")
    first.relabel("m3", ["TRASH"])
    first.delete("m4")
    second = FakeGmail()
    for i in range(8):
        second.add(f"n{i}", f"u{i}", ["INBOX"], 2000 + i)
    store.most_at_once, store.kinds_at_once = 0, set()
    lock = WatchedLock(store.competitor) if shared_lock else None
    release = store.hold[kind] = asyncio.Event()
    changes, reads = make(first, store, first_point), make(second, store, FakeSyncPoint())
    changes.write_lock = reads.write_lock = lock
    changing = asyncio.ensure_future(changes.run())
    await asyncio.wait_for(store.entered[kind].wait(), timeout=10)
    # The other mailbox starts its first read while the move or delete is still open.
    reading = asyncio.ensure_future(reads.run())
    await asyncio.wait_for(store.competitor.wait(), timeout=10)
    release.set()
    await asyncio.wait_for(asyncio.gather(changing, reading), timeout=10)
    assert changes.stats["moved"] == 2 and changes.stats["deleted"] == 3
    assert store.records["m0"].external_record_group_id == f"{MAILBOX}:OTHERS"
    assert store.records["m1"].external_record_group_id == f"{MAILBOX}:SENT"
    assert not {"m2", "m3", "m4"} & set(store.records)
    assert {f"n{i}" for i in range(8)} <= set(store.records)
    if shared_lock:
        assert store.most_at_once == 1
    else:
        assert frozenset({kind, "new"}) in store.kinds_at_once


@pytest.mark.asyncio
async def test_a_move_writes_the_records_still_queued_under_the_lock() -> None:
    # A move flushes the queue first, and that flush takes the lock: holding it around the flush would hang here.
    gmail = mailbox_of(2)
    store = FakeStore()
    sync = make(gmail, store, FakeSyncPoint())
    sync.write_lock = asyncio.Lock()
    sync.batch_size = 10
    await sync._add_message(gmail.messages["m0"], "t0", None)
    assert "m0" not in store.records
    await asyncio.wait_for(sync._move(dict(gmail.messages["m1"], labelIds=["SENT"]), "t1"), timeout=5)
    assert store.writes == 1
    assert store.records["m0"].external_record_group_id == f"{MAILBOX}:INBOX"
    assert store.records["m1"].external_record_group_id == f"{MAILBOX}:SENT"
    assert not sync.write_lock.locked()
