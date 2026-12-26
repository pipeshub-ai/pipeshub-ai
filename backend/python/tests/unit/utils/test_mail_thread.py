"""``mail_thread``: which mails of a thread a reader gets, and in what order."""
from __future__ import annotations

import pytest

from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.services.graph_db.postgres.core import _HOT_PAGE
from app.utils import mail_thread as module
from app.utils.chat_helpers import record_header_metadata
from app.utils.mail_thread import mail_thread
from app.utils.record_block_selection import API_READ_HINTS, FETCH_RECORD_HINTS
from tests.support.mail_threads import ORG, ROOT, USER, MailGraph


async def _thread(graph: MailGraph, record_id: str) -> list[str]:
    return [mail.id for mail in await mail_thread(graph, record_id, ORG, USER)]  # type: ignore[arg-type]


async def test_a_thread_is_listed_in_the_order_it_was_sent_whichever_mail_is_opened() -> None:
    graph = MailGraph()
    graph.add("reply", 200, index=ROOT + "B")
    graph.add("root", 100)
    graph.add("late", 300, index=ROOT + "BC")
    graph.add("elsewhere", 150, thread="t-2")
    assert await _thread(graph, "root") == await _thread(graph, "late") == ["root", "reply", "late"]

    root = (await mail_thread(graph, "root", ORG, USER))[0]  # type: ignore[arg-type]
    assert (root.name, root.sender, root.sent_at, root.modified_at) == ("Mail root", "root@x.io", 100, 101)


async def test_a_reply_sent_in_the_same_second_comes_after_the_mail_it_answers() -> None:
    graph = MailGraph()
    graph.add("a-reply", 100, index=ROOT + "B")
    graph.add("z-root", 100)
    assert await _thread(graph, "a-reply") == ["z-root", "a-reply"]


async def test_a_mail_the_reader_cannot_open_is_left_out_and_does_not_hide_the_ones_after_it() -> None:
    graph = MailGraph()
    graph.add("root", 100)
    graph.add("private", 200, readable=False)
    graph.add("late", 300)
    assert await _thread(graph, "root") == ["root", "late"]
    assert await _thread(graph, "private") == [], "nothing is told about a mail the reader cannot open"


async def test_another_connectors_copy_of_the_mailbox_is_left_out() -> None:
    graph = MailGraph()
    graph.add("root", 100)
    graph.add("reply", 200)
    graph.add("other-root", 100, connector="outlook-2", header="<root>")
    graph.add("other-only", 300, connector="outlook-2")
    assert await _thread(graph, "root") == ["root", "reply"]


async def test_a_mail_stored_as_sent_and_as_received_is_listed_once_and_the_opened_copy_wins() -> None:
    graph = MailGraph()
    graph.add("root", 100)
    graph.add("sent", 200, header="<note-to-self>")
    graph.add("received", 201, header="<note-to-self>")
    assert await _thread(graph, "root") == ["root", "sent"]
    assert await _thread(graph, "received") == ["root", "received"]


async def test_the_copy_the_caller_may_show_is_the_one_listed() -> None:
    """The sent copy comes first, but a caller limited to the Inbox may show only the received one."""
    graph = MailGraph()
    graph.add("root", 100)
    graph.add("sent", 200, header="<note-to-self>")
    graph.add("received", 201, header="<note-to-self>")

    async def inbox(ids: list[str]) -> set[str]:
        return set(ids) - {"sent"}

    mails = await mail_thread(graph, "root", ORG, USER, within=inbox)  # type: ignore[arg-type]
    assert [mail.id for mail in mails] == ["root", "received"]


async def test_a_mail_without_a_source_date_is_placed_by_when_it_was_stored() -> None:
    graph = MailGraph()
    graph.add("undated", 0, sourceCreatedAtTimestamp=None, createdAtTimestamp=250)
    graph.add("root", 100)
    graph.add("late", 300)
    assert await _thread(graph, "root") == ["root", "undated", "late"]


@pytest.mark.parametrize("thread_id", [None, ""])
async def test_a_record_without_a_thread_has_none(thread_id: str | None) -> None:
    graph = MailGraph()
    graph.add("root", 100, thread=thread_id)  # type: ignore[arg-type]
    assert await _thread(graph, "root") == []
    assert await _thread(graph, "a-ticket") == []


async def test_a_thread_past_the_limit_is_not_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "MAX_THREAD_MAILS", 3)
    graph = MailGraph()
    for i in range(3):
        graph.add(f"m{i}", i)
    assert await _thread(graph, "m0") == ["m0", "m1", "m2"]
    graph.add("copy", 1, connector="outlook-2")
    graph.add("private", 2, readable=False)
    assert await _thread(graph, "m0") == ["m0", "m1", "m2"], "what the reader does not get does not count"
    del graph.mails["private"]
    graph.add("m1-received", 1, header="<m1>")
    assert await _thread(graph, "m0") == ["m0", "m1", "m2"], "a mail's second copy does not count"
    del graph.mails["m1-received"]
    graph.add("m3", 3)
    assert await _thread(graph, "m0") == []


def test_the_read_is_small_enough_for_the_index() -> None:
    assert 2 * module.MAX_THREAD_MAILS <= _HOT_PAGE


async def test_an_access_check_that_cannot_answer_raises() -> None:
    graph = MailGraph()
    graph.add("root", 100)
    graph.access.fail_with(PermissionVerificationUnavailableError("graph down"))
    with pytest.raises(PermissionVerificationUnavailableError):
        await _thread(graph, "root")


@pytest.mark.parametrize("record_type", ["MAIL", "GROUP_MAIL"])
def test_a_mail_read_by_id_says_how_to_reach_the_rest_of_its_thread(record_type: str) -> None:
    record = {"record_type": record_type, "context_metadata": "Record ID: r"}
    assert "knowledgegraph__navigate with this Record ID" in record_header_metadata(record, FETCH_RECORD_HINTS)
    assert "again with mode=thread" in record_header_metadata(record, API_READ_HINTS)
    assert "thread" not in record_header_metadata({**record, "record_type": "FILE"}, API_READ_HINTS)
