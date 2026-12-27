"""The budgeted record-content route: who may read, and what reaches the reader.

The reading itself is covered in `tests/unit/utils/test_record_reader.py`.
These pin the gate in front of it -- the same access check as the connector
service's content route -- and that each mode reads what it says it reads.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.api.routes import records as route
from app.core.org_context import OrgContext, bind
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.models.blocks import BlockType
from app.modules.authz import chat_content_access
from app.modules.demo_data import access as demo_access
from app.utils import mail_thread as mail_thread_module
from app.utils.fetch_full_record import STORAGE_ERROR, UNAVAILABLE
from app.utils.user_messages import DATABASE_UNREACHABLE
from tests.support import mail_threads
from tests.support.record_access import InMemoryRecordAccess
from tests.unit.services.artifact_registry.fakes import stored_provenance

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

USER = {"userId": "u-1", "orgId": "o-1"}


def _record(record_id: str, *texts: str, created: int = 0) -> dict:
    return {
        "id": record_id,
        "virtual_record_id": f"v-{record_id}",
        "context_metadata": f"Record ID: {record_id}",
        "source_created_at": created,
        "block_containers": {
            "blocks": [
                {"index": i, "type": BlockType.TEXT.value, "parent_index": None, "data": t}
                for i, t in enumerate(texts)
            ],
            "block_groups": [],
        },
    }


def _request(*, access: bool = True, record_id: str = "r-1") -> tuple[SimpleNamespace, MagicMock, MagicMock]:
    graph = MagicMock()
    records = InMemoryRecordAccess().user("u-1", "o-1")
    (records.readable("u-1", "o-1", record_id) if access else records).serve(graph)
    graph.get_document = AsyncMock(return_value={"connectorId": "c-1"})
    retrieval = MagicMock()
    retrieval.search_with_filters = AsyncMock(return_value={"searchResults": []})
    container = SimpleNamespace(
        logger=lambda: MagicMock(),
        config_service=lambda: MagicMock(),
        graph_provider=AsyncMock(return_value=graph),
        blob_store=AsyncMock(return_value=MagicMock()),
        retrieval_service=AsyncMock(return_value=retrieval),
        redis_provider=AsyncMock(return_value=None),
    )
    request = SimpleNamespace(app=SimpleNamespace(container=container), state=SimpleNamespace(user=USER))
    return request, graph, retrieval


async def _read(request: SimpleNamespace, record_id: str = "r-1", **params: object) -> dict:
    defaults = {
        "mode": "record", "query": None, "start_block": None, "start_record": 0, "max_chars": 40_000, "extract": False,
    }
    user = request.state.user
    with bind(OrgContext(user["orgId"], user["userId"], "user", "jwt", "req-1")):  # as the auth middleware does
        return await route.read_record_content(record_id, request, **{**defaults, **params})


class _no_scope:
    def __init__(self, *_args: object, **_kw: object) -> None:
        pass

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_exc: object) -> None:
        return None


@pytest.fixture(autouse=True)
def _demo_data_visible() -> Iterator[None]:
    with patch.object(demo_access, "is_hidden_demo_record", AsyncMock(return_value=False)):
        yield


class TestAccess:
    async def test_no_access_is_the_404_a_missing_record_gets_and_nothing_is_read(self) -> None:
        # The access check returns no ids alike for a record the caller can't open and for an id that names
        # no record, so both get this answer and a refusal never says whether the record exists.
        request, _, _ = _request(access=False)
        fetch = AsyncMock()
        with patch.object(route, "_fetch_multiple_records_impl", fetch), pytest.raises(HTTPException) as err:
            await _read(request)
        assert (err.value.status_code, err.value.detail) == (404, "Record not found")
        fetch.assert_not_awaited()

    async def test_one_access_check_is_made_and_the_fetch_reuses_it(self) -> None:
        request, graph, _ = _request()
        graph.check_access = AsyncMock(wraps=graph.check_access)
        fetch = AsyncMock(return_value={"ok": False})
        with patch.object(route, "_fetch_multiple_records_impl", fetch):
            await _read(request)
        graph.check_access.assert_awaited_once()
        assert fetch.await_args.kwargs["accessible"] == {"r-1"}

    async def test_a_store_that_failed_mid_read_is_a_503_not_no_record(self) -> None:
        request, _, _ = _request()
        failed = {"ok": False, "not_available_ids": ["r-1"], "unavailable_reasons": {"r-1": "storage_error"}}
        with patch.object(route, "_fetch_multiple_records_impl", AsyncMock(return_value=failed)), \
                pytest.raises(HTTPException) as err:
            await _read(request)
        assert (err.value.status_code, err.value.headers) == (503, {"Retry-After": "5"})

    async def test_no_access_to_the_thread_record_is_the_same_404(self) -> None:
        request, _, _ = _request(access=False)
        thread = AsyncMock()
        with patch.object(route, "_fetch_thread_records_impl", thread), pytest.raises(HTTPException) as err:
            await _read(request, mode="thread")
        assert (err.value.status_code, err.value.detail) == (404, "Record not found")
        thread.assert_not_awaited()

    async def test_switched_off_demo_data_is_a_404(self) -> None:
        request, _, _ = _request()
        with patch.object(demo_access, "is_hidden_demo_record", AsyncMock(return_value=True)), \
                pytest.raises(HTTPException) as err:
            await _read(request)
        assert err.value.status_code == 404


class TestChatFiles:
    """A chat's file is the installed chat access's to open, whatever the graph says of it alone."""

    FILES = (
        {"connectorId": "attachments_o-1", "connectorName": "ATTACHMENTS", "recordType": "FILE"},
        {"connectorId": "sandbox", "connectorName": "CODING_SANDBOX", "recordType": "ARTIFACT"},
    )

    @staticmethod
    def _installed(monkeypatch: pytest.MonkeyPatch, *, opens: bool) -> AsyncMock:
        access = MagicMock(graph_grants_chat_content=False, can_read_chat_content=AsyncMock(return_value=opens))
        monkeypatch.setattr(chat_content_access, "get_chat_content_access", lambda: access)
        return access.can_read_chat_content

    @staticmethod
    def _made_from(graph: MagicMock, *versions: list[str] | None) -> None:
        """What each version of the file is known to be made from; the reader is not its owner."""
        graph.get_edge = AsyncMock(return_value=None)
        graph.get_nodes_by_field_in = AsyncMock(return_value=[{"id": "r-1", "provenance": stored_provenance(*versions)}])

    async def test_a_made_file_needs_what_it_was_made_from_to_be_known(self, monkeypatch: pytest.MonkeyPatch) -> None:
        request, graph, _ = _request(access=False)
        graph.get_document = AsyncMock(return_value={"id": "r-1", "orgId": "o-1", **self.FILES[1]})
        self._made_from(graph, None)
        self._installed(monkeypatch, opens=True)
        fetch = AsyncMock()
        with patch.object(route, "_fetch_multiple_records_impl", fetch), pytest.raises(HTTPException) as err:
            await _read(request)
        assert (err.value.status_code, err.value.detail) == (404, "Record not found")
        fetch.assert_not_awaited()

    @pytest.mark.parametrize("doc", FILES)
    async def test_a_file_the_chat_opens_is_read_without_a_graph_grant(
        self, monkeypatch: pytest.MonkeyPatch, doc: dict[str, str],
    ) -> None:
        request, graph, _ = _request(access=False)
        graph.get_document = AsyncMock(return_value={"id": "r-1", "orgId": "o-1", **doc})
        self._made_from(graph, [])
        asked = self._installed(monkeypatch, opens=True)
        fetch = AsyncMock(return_value={"ok": True, "records": [_record("r-1", "in the file")]})
        with patch.object(route, "_fetch_multiple_records_impl", fetch):
            body = await _read(request)
        assert "in the file" in body["content"]
        assert fetch.await_args.kwargs["accessible"] == {"r-1"}
        assert (asked.await_args.kwargs["user_id"], asked.await_args.kwargs["org_id"]) == ("u-1", "o-1")

    @pytest.mark.parametrize("doc", FILES)
    async def test_a_file_the_chat_does_not_open_is_the_same_404(
        self, monkeypatch: pytest.MonkeyPatch, doc: dict[str, str],
    ) -> None:
        request, graph, _ = _request(access=False)
        graph.get_document = AsyncMock(return_value={"id": "r-1", "orgId": "o-1", **doc})
        self._installed(monkeypatch, opens=False)
        fetch = AsyncMock()
        with patch.object(route, "_fetch_multiple_records_impl", fetch), pytest.raises(HTTPException) as err:
            await _read(request)
        assert (err.value.status_code, err.value.detail) == (404, "Record not found")
        fetch.assert_not_awaited()

    async def test_a_check_that_cannot_be_made_is_a_503(self) -> None:
        request, graph, _ = _request()
        graph.get_document = AsyncMock(return_value={"id": "r-1", "orgId": "o-1", **self.FILES[0]})
        InMemoryRecordAccess().fail_with(PermissionVerificationUnavailableError()).serve(graph)
        with pytest.raises(HTTPException) as err:
            await _read(request)
        assert (err.value.status_code, err.value.headers) == (503, {"Retry-After": "5"})


class TestRecordMode:
    async def test_the_read_is_bounded_and_says_how_to_continue(self) -> None:
        request, _, _ = _request()
        record = _record("r-1", *[f"block {i} " + "x" * 400 for i in range(200)])
        fetch = AsyncMock(return_value={"ok": True, "records": [record]})

        with patch.object(route, "_fetch_multiple_records_impl", fetch):
            body = await _read(request, max_chars=5_000)

        assert fetch.await_args.kwargs["user_id"] == "u-1"
        assert body["chars"] <= 5_000
        assert body["complete"] is False
        assert body["nextStartBlock"] > 0

    async def test_a_query_ranks_the_blocks_of_this_record_only(self) -> None:
        request, _, retrieval = _request()
        record = _record("r-1", *[f"block {i} " + "x" * 400 for i in range(200)])
        retrieval.search_with_filters.return_value = {
            "searchResults": [{"metadata": {"virtualRecordId": "v-r-1", "blockIndex": 150}}],
        }

        with patch.object(route, "_fetch_multiple_records_impl",
                          AsyncMock(return_value={"ok": True, "records": [record]})):
            body = await _read(request, query="what changed in block 150", max_chars=5_000)

        assert body["order"] == "relevance"
        assert "block 150 " in body["content"]
        assert retrieval.search_with_filters.await_args.kwargs["virtual_record_ids_from_tool"] == ["v-r-1"]

    async def test_extract_hands_the_record_and_query_to_the_reader(self) -> None:
        request, _, _ = _request()
        record = _record("r-1", "The ASF had 65 sponsors.")
        extract = AsyncMock(return_value={"content": "65 sponsors", "order": "extract"})

        with patch.object(route, "_fetch_multiple_records_impl",
                          AsyncMock(return_value={"ok": True, "records": [record]})), \
                patch.object(route, "extract_record", extract), \
                patch.object(route, "call_scope", _no_scope):
            body = await _read(request, query=" sponsors ", extract=True, max_chars=5_000)

        assert body == {"content": "65 sponsors", "order": "extract"}
        assert extract.await_args.args[0] is record
        assert extract.await_args.kwargs["query"] == "sponsors"
        assert extract.await_args.kwargs["fallback_chars"] == 5_000
        assert extract.await_args.kwargs["user_id"] == "u-1"

    async def test_the_reader_runs_on_the_users_identity(self) -> None:
        request, _, _ = _request()
        record = _record("r-1", "The ASF had 65 sponsors.")
        scopes: list[tuple] = []

        class _Scope:
            def __init__(self, principal: object, workload: object, **_kw: object) -> None:
                scopes.append((principal, workload))

            async def __aenter__(self) -> None:
                return None

            async def __aexit__(self, *_exc: object) -> None:
                return None

        with patch.object(route, "_fetch_multiple_records_impl",
                          AsyncMock(return_value={"ok": True, "records": [record]})), \
                patch.object(route, "extract_record", AsyncMock(return_value={"order": "extract"})), \
                patch.object(route, "principal_from_request_user", lambda user: ("principal", user["userId"])), \
                patch.object(route, "call_scope", _Scope):
            await _read(request, query="sponsors", extract=True)

        assert scopes == [(("principal", "u-1"), route.Workload.SEARCH)]

    async def test_a_refusal_inside_the_extract_keeps_its_status(self) -> None:
        request, _, _ = _request()
        record = _record("r-1", "text")
        with patch.object(route, "_fetch_multiple_records_impl",
                          AsyncMock(return_value={"ok": True, "records": [record]})), \
                patch.object(route, "extract_record",
                             AsyncMock(side_effect=HTTPException(status_code=403, detail="no identity"))), \
                patch.object(route, "call_scope", _no_scope), \
                pytest.raises(HTTPException) as err:
            await _read(request, query="sponsors", extract=True)
        assert err.value.status_code == 403

    @pytest.mark.parametrize("params", [
        {"query": None},
        {"query": "  "},
        {"query": "sponsors", "start_block": 3},
        {"query": "sponsors", "mode": "thread"},
    ])
    async def test_extract_without_one_record_and_a_query_is_a_422(self, params: dict) -> None:
        request, graph, _ = _request()
        with pytest.raises(HTTPException) as err:
            await _read(request, extract=True, **params)
        assert err.value.status_code == 422
        assert graph.check_access.__self__.asked_about == [], "refused before any access check"

    async def test_a_record_without_indexed_content_is_described(self) -> None:
        request, _, _ = _request()
        fetch = AsyncMock(return_value={
            "ok": False,
            "not_indexed_records": {"r-1": {"status": "QUEUED", "context": "Record ID: r-1"}},
        })

        with patch.object(route, "_fetch_multiple_records_impl", fetch):
            body = await _read(request)

        assert body["content"].startswith("Record ID: r-1")
        assert body["complete"] is True

    async def test_a_record_still_being_prepared_says_so_and_is_marked(self) -> None:
        request, _, _ = _request()
        fetch = AsyncMock(return_value={
            "ok": False,
            "not_indexed_records": {
                "r-1": {"status": "QUEUED", "context": "Record ID: r-1", "preparing": "waiting"},
            },
        })

        with patch.object(route, "_fetch_multiple_records_impl", fetch):
            body = await _read(request)

        assert body["preparing"] is True
        assert "Content being prepared" in body["content"]
        # The note is the whole answer for now: there is no later block to ask for.
        assert body["complete"] is True and body["nextStartBlock"] is None

    async def test_an_unindexed_record_that_is_not_being_prepared_is_not_marked(self) -> None:
        request, _, _ = _request()
        fetch = AsyncMock(return_value={
            "ok": False,
            "not_indexed_records": {"r-1": {"status": "FAILED", "context": "Record ID: r-1"}},
        })

        with patch.object(route, "_fetch_multiple_records_impl", fetch):
            body = await _read(request)

        assert "preparing" not in body

    async def test_a_store_that_failed_with_no_records_is_the_503_with_the_outage_sentence(self) -> None:
        """The reader answers a failed graph or blob read with a reason, not an exception: it is still an outage."""
        request, _, _ = _request()
        fetch = AsyncMock(return_value={
            "ok": False, "records": [], "not_indexed_records": {}, "unavailable_reasons": {"r-1": STORAGE_ERROR},
        })

        with patch.object(route, "_fetch_multiple_records_impl", fetch), pytest.raises(HTTPException) as err:
            await _read(request)

        assert (err.value.status_code, err.value.detail) == (503, DATABASE_UNREACHABLE)

    async def test_a_record_that_is_not_there_still_reads_no_record_found(self) -> None:
        request, _, _ = _request()
        fetch = AsyncMock(return_value={
            "ok": False, "records": [], "not_indexed_records": {}, "unavailable_reasons": {"r-1": UNAVAILABLE},
        })

        with patch.object(route, "_fetch_multiple_records_impl", fetch):
            body = await _read(request)

        assert body["content"] == "No record found"

    async def test_the_first_page_may_start_a_parse_and_a_later_page_never_does(self) -> None:
        request, _, _ = _request()
        fetch = AsyncMock(return_value={"ok": False, "not_indexed_records": {}})

        with patch.object(route, "_fetch_multiple_records_impl", fetch):
            await _read(request)
            await _read(request, start_block=0)
            await _read(request, start_block=40)

        first, zero, later = (call.kwargs["parse_now"] for call in fetch.await_args_list)
        assert first is not None and zero is not None and later is None

    async def test_no_access_starts_no_parse(self) -> None:
        request, _, _ = _request(access=False)
        fetch = AsyncMock()

        with patch.object(route, "_fetch_multiple_records_impl", fetch), pytest.raises(HTTPException) as err:
            await _read(request)

        assert err.value.status_code == 404
        fetch.assert_not_awaited()

    async def test_hidden_demo_data_starts_no_parse(self) -> None:
        request, _, _ = _request()
        fetch = AsyncMock()

        with patch.object(demo_access, "is_hidden_demo_record", AsyncMock(return_value=True)),                 patch.object(route, "_fetch_multiple_records_impl", fetch), pytest.raises(HTTPException) as err:
            await _read(request)

        assert err.value.status_code == 404
        fetch.assert_not_awaited()


class TestThreadMode:
    async def test_every_reply_the_caller_can_see_comes_back_in_order(self) -> None:
        request, _, _ = _request()
        records = [
            _record("t-0", "parent: deploy failing", created=1),
            _record("t-1", "reply: cache", "reply: fixed", created=2),
        ]
        thread = AsyncMock(return_value={"ok": True, "records": records, "skipped_record_ids": ["t-9"]})

        with patch.object(route, "_resolve_thread_record_group", AsyncMock(return_value={"record_group_id": "g"})), \
                patch.object(route, "_fetch_thread_records_impl", thread):
            body = await _read(request, mode="thread")

        # The listing is the permission-checked one, run as the caller.
        assert thread.await_args.kwargs["user_id"] == "u-1"
        assert thread.await_args.kwargs["record_id"] == "r-1"
        assert body["mode"] == "thread"
        assert body["content"].index("deploy failing") < body["content"].index("reply: fixed")
        assert body["complete"] is True
        assert body["unreadableRecordIds"] == ["t-9"]

    async def test_the_thread_cursor_reaches_the_reader(self) -> None:
        """`start_block` applies to the record at `start_record`."""
        request, _, _ = _request()
        records = [
            _record("t-0", "parent", created=1),
            _record("t-1", *[f"reply {i}" for i in range(6)], created=2),
        ]
        with patch.object(route, "_resolve_thread_record_group", AsyncMock(return_value={"record_group_id": "g"})), \
                patch.object(route, "_fetch_thread_records_impl",
                             AsyncMock(return_value={"ok": True, "records": records})):
            body = await _read(request, mode="thread", start_record=1, start_block=4)

        assert body["startRecord"] == 1 and body["startBlock"] == 4
        assert "reply 4" in body["content"] and "reply 3" not in body["content"]
        assert "parent" not in body["content"]

    async def test_a_thread_lookup_that_fails_is_a_500_not_a_claim_about_the_record(self) -> None:
        request, _, _ = _request()
        resolve = AsyncMock(side_effect=RuntimeError("graph down"))
        with patch.object(route, "_resolve_thread_record_group", resolve), \
                pytest.raises(HTTPException) as err:
            await _read(request, mode="thread")
        assert err.value.status_code == 500
        assert resolve.await_args.kwargs["raise_on_error"] is True

    async def test_a_record_in_no_thread_is_a_422_that_says_why(self) -> None:
        request, graph, _ = _request()
        graph.get_document = AsyncMock(return_value=None)  # not a mail either
        with patch.object(route, "_resolve_thread_record_group", AsyncMock(return_value=None)), \
                patch.object(route, "_resolve_slack_channel_record", AsyncMock(return_value=None)), \
                pytest.raises(HTTPException) as err:
            await _read(request, mode="thread")
        assert err.value.status_code == 422
        assert "not part of a Slack or email thread" in err.value.detail
        assert "without thread mode" in err.value.detail

    async def test_a_failed_channel_lookup_is_a_500(self) -> None:
        request, _, _ = _request()
        channel = AsyncMock(side_effect=RuntimeError("graph down"))
        with patch.object(route, "_resolve_thread_record_group", AsyncMock(return_value=None)), \
                patch.object(route, "_resolve_slack_channel_record", channel), \
                pytest.raises(HTTPException) as err:
            await _read(request, mode="thread")
        assert err.value.status_code == 500
        assert channel.await_args.kwargs["raise_on_error"] is True

    async def test_a_channel_record_reads_with_its_threads_and_says_so_first(self) -> None:
        """A run of channel messages reads as itself, then its threads' replies,
        with the note leading the first page and inside the budget."""
        request, _, _ = _request(record_id="burst")
        records = [
            _record("burst", "parent: deploy failing\n\nReply Count: 2", created=1),
            _record("t-1", "reply: cache", "reply: fixed", created=2),
        ]
        note = "This record holds 3 Slack messages; 1 of them started a thread."
        thread = AsyncMock(return_value={
            "ok": True, "records": records, "skipped_record_ids": [], "note": note,
            "threads": [{"thread_record_group_id": "g-1", "record_count": 1}], "threads_not_read": 0,
        })
        channel = {"connector_id": "c", "org_id": "o-1", "channel_id": "C1", "is_message": True, "timestamps": []}
        with patch.object(route, "_resolve_thread_record_group", AsyncMock(return_value=None)), \
                patch.object(route, "_resolve_slack_channel_record", AsyncMock(return_value=channel)), \
                patch.object(route, "_fetch_thread_records_impl", thread):
            body = await _read(request, record_id="burst", mode="thread", max_chars=2_000)

        assert body["mode"] == "thread"
        assert body["content"].startswith(f"[{note}]")
        assert body["content"].index("deploy failing") < body["content"].index("reply: fixed")
        assert body["chars"] <= 2_000 and body["maxChars"] == 2_000
        assert body["threads"] == [{"threadRecordGroupId": "g-1", "recordCount": 1}]
        assert body["threadsNotRead"] == 0

    async def test_the_note_is_not_repeated_on_later_pages(self) -> None:
        request, _, _ = _request()
        records = [_record("burst", "parent", created=1), _record("t-1", "reply", created=2)]
        thread = AsyncMock(return_value={"ok": True, "records": records, "note": "Note.", "threads": []})
        with patch.object(route, "_resolve_thread_record_group", AsyncMock(return_value=None)), \
                patch.object(route, "_resolve_slack_channel_record", AsyncMock(return_value={"org_id": "o-1"})), \
                patch.object(route, "_fetch_thread_records_impl", thread):
            body = await _read(request, mode="thread", start_record=1)
        assert "Note." not in body["content"]
        assert "reply" in body["content"]

    async def test_a_message_without_replies_reads_as_itself(self) -> None:
        request, _, _ = _request(record_id="msg")
        records = [_record("msg", "just one message", created=1)]
        thread = AsyncMock(return_value={
            "ok": True, "records": records, "note": "No replies: returned on its own.", "threads": [],
        })
        with patch.object(route, "_resolve_thread_record_group", AsyncMock(return_value=None)), \
                patch.object(route, "_resolve_slack_channel_record", AsyncMock(return_value={"org_id": "o-1"})), \
                patch.object(route, "_fetch_thread_records_impl", thread):
            body = await _read(request, record_id="msg", mode="thread")
        assert "just one message" in body["content"]
        assert body["content"].startswith("[No replies")
        assert body["threadRecordCount"] == 1 and body["complete"] is True
        assert body["threads"] == [] and body["threadsNotRead"] == 0


class TestMailThreadMode:
    """`mode=thread` on a mail: the mails of its thread that the caller may open, oldest first, a page at a time."""

    @pytest.fixture(autouse=True)
    def _not_from_slack(self) -> Iterator[None]:
        with patch.object(route, "_resolve_thread_record_group", AsyncMock(return_value=None)), \
                patch.object(route, "_resolve_slack_channel_record", AsyncMock(return_value=None)):
            yield

    @staticmethod
    def _thread(mails: int) -> mail_threads.MailGraph:
        graph = mail_threads.MailGraph()
        for i in range(mails):
            graph.add(f"m{i}", 100 + i, index=mail_threads.ROOT + "B" * i)
        return graph

    @staticmethod
    async def _read_mail(
        graph: mail_threads.MailGraph, record_id: str, *, unreadable: tuple[str, ...] = (), **params: object,
    ) -> tuple[dict, list[str]]:
        """The response, and the ids whose content was loaded for it."""
        request, _, _ = _request()
        request.app.container.graph_provider = AsyncMock(return_value=graph)
        request.state.user = {"userId": mail_threads.USER, "orgId": mail_threads.ORG}

        async def load(record_ids: list[str], accessible: set[str], **_: object) -> dict:
            assert accessible == set(record_ids), "the thread's own access check is not made twice"
            records = [_record(i, f"text of {i}") for i in record_ids if i not in unreadable]
            return {"ok": bool(records), "records": records}

        fetch = AsyncMock(side_effect=load)
        with patch.object(route, "_fetch_multiple_records_impl", fetch):
            body = await _read(request, record_id=record_id, mode="thread", **params)
        return body, fetch.await_args.kwargs["record_ids"]

    async def test_the_whole_thread_comes_back_in_the_order_it_was_sent(self) -> None:
        graph = self._thread(3)
        graph.add("private", 101, readable=False)
        body, _ = await self._read_mail(graph, "m1")
        assert [r["recordId"] for r in body["records"]] == ["m0", "m1", "m2"]
        assert body["threadRecordCount"] == 3 and body["complete"] is True and body["nextStartRecord"] is None
        assert "private" not in str(body)
        assert "Email thread:" not in body["content"], "a thread read does not point at itself"

    async def test_a_long_thread_is_loaded_a_page_at_a_time_and_each_mail_is_read_once(self) -> None:
        graph = self._thread(5)
        read: list[str] = []
        cursor = {"start_record": 0, "start_block": None}
        with patch.object(route, "_MAIL_THREAD_PAGE", 2):
            for _ in range(5):
                body, loaded = await self._read_mail(graph, "m3", **cursor)
                assert len(loaded) <= 2 and body["threadRecordCount"] == 5
                read += [r["recordId"] for r in body["records"]]
                if body["complete"]:
                    break
                cursor = {"start_record": body["nextStartRecord"], "start_block": body["nextStartBlock"]}
        assert read == ["m0", "m1", "m2", "m3", "m4"] and body["complete"] is True

    async def test_mails_that_cannot_be_loaded_are_named_and_the_read_goes_on(self) -> None:
        graph = self._thread(4)
        with patch.object(route, "_MAIL_THREAD_PAGE", 2):
            body, _ = await self._read_mail(graph, "m0", unreadable=("m0", "m1"))
            assert body["records"] == [] and body["unreadableRecordIds"] == ["m0", "m1"]
            assert body["complete"] is False and body["nextStartRecord"] == 2, "the next page, not the same one again"
            body, _ = await self._read_mail(graph, "m0", unreadable=("m3",), start_record=2)
        assert [r["recordId"] for r in body["records"]] == ["m2"] and body["unreadableRecordIds"] == ["m3"]
        assert body["complete"] is True

    async def test_a_cursor_past_the_end_says_so(self) -> None:
        body, loaded = await self._read_mail(self._thread(2), "m0", start_record=9)
        assert loaded == [] and "this thread has 2" in body["content"] and body["complete"] is True

    async def test_mails_outside_a_connected_apps_limit_are_left_out(self) -> None:
        with patch.object(route, "ids_outside_connection", AsyncMock(return_value={"m1"})):
            body, loaded = await self._read_mail(self._thread(3), "m0")
        assert loaded == ["m0", "m2"] and body["threadRecordCount"] == 2

    async def test_a_thread_past_the_limit_is_a_422(self) -> None:
        with patch.object(mail_thread_module, "MAX_THREAD_MAILS", 2), pytest.raises(HTTPException) as err:
            await self._read_mail(self._thread(3), "m0")
        assert err.value.status_code == 422

    async def test_a_thread_that_cannot_be_read_is_a_500_not_a_claim_about_the_mail(self) -> None:
        graph = self._thread(2)
        graph.get_documents_paginated = AsyncMock(side_effect=RuntimeError("graph down"))  # type: ignore[method-assign]
        with pytest.raises(HTTPException) as err:
            await self._read_mail(graph, "m0")
        assert err.value.status_code == 500


class TestOverHttp:
    """Parameter names and bounds as the API gateway sends them."""

    @staticmethod
    def _client(user: dict, container: SimpleNamespace) -> "TestClient":  # noqa: F821
        from fastapi import FastAPI, Request, Response
        from fastapi.testclient import TestClient

        app = FastAPI()
        app.container = container

        @app.middleware("http")
        async def _user(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
            request.state.user = user
            return await call_next(request)

        app.include_router(route.router, prefix="/api/v1")
        return TestClient(app)

    def test_start_block_and_max_chars_reach_the_reader(self) -> None:
        request, _, _ = _request()
        record = _record("r-1", *[f"block {i} " + "x" * 400 for i in range(50)])
        client = self._client(USER, request.app.container)
        with patch.object(route, "_fetch_multiple_records_impl",
                          AsyncMock(return_value={"ok": True, "records": [record]})):
            body = client.get("/api/v1/records/r-1/read?start_block=10&max_chars=3000").json()

        assert body["startBlock"] == 10
        assert body["maxChars"] == 3_000
        assert body["chars"] <= 3_000
        assert "block 10 " in body["content"] and "block 9 " not in body["content"]

    def test_a_budget_outside_the_bounds_is_refused(self) -> None:
        request, _, _ = _request()
        client = self._client(USER, request.app.container)
        assert client.get("/api/v1/records/r-1/read?max_chars=100").status_code == 422
        assert client.get("/api/v1/records/r-1/read?max_chars=1000000").status_code == 422
        assert client.get("/api/v1/records/r-1/read?mode=channel").status_code == 422

    def test_a_token_without_connector_read_is_refused(self) -> None:
        request, _, _ = _request()
        user = {**USER, "isOAuth": True, "oauthScopes": ["semantic:write"]}
        client = self._client(user, request.app.container)
        assert client.get("/api/v1/records/r-1/read").status_code == 403


def test_the_spec_documents_both_answers_of_a_record_without_content() -> None:
    """The spec names the retryable 503 of a failed store read on both record routes (Node keeps an upstream 503 and its
    Retry-After), and keeps the 200 `No record found` of an indexed record with no stored content: clients, the MCP
    tool among them, key on that literal."""
    from pathlib import Path

    import yaml

    spec = yaml.safe_load(
        (Path(__file__).resolve().parents[5] / "nodejs/apps/src/modules/api-docs/pipeshub-openapi.yaml").read_text()
    )
    content = spec["paths"]["/connectors/record/{recordId}/content"]["get"]["responses"]
    assert "No record found" in content["200"]["description"]
    assert "failed in a store" in content["503"]["description"] and "Retry-After" in content["503"]["headers"]
    assert "502" not in content
    schema = spec["components"]["schemas"]["GetRecordContentResponseSchema"]["description"]
    assert "No record found" in schema and "`503`" in schema
    blocks = spec["paths"]["/connectors/record/{recordId}/blocks/{blockIndex}"]["get"]["responses"]
    assert "a store failed" in blocks["503"]["description"] and "502" not in blocks
