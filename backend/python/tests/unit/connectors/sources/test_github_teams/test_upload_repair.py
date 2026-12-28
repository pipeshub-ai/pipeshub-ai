"""Unit tests for ``upload_repair``: what earlier versions stored of uploads of other repositories goes, once.

The whole path, on real graph stores, is in ``tests/integration/github_teams/test_85_stored_uploads.py``. The stand-ins
here take the arguments of the real methods (``_strict``), so a call with one they do not have fails.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import inspect
import json
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, call

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    DeleteSource,
    OriginTypes,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.sync_point.sync_point import SyncPoint
from app.connectors.sources.github_teams import upload_repair
from app.connectors.sources.github_teams.comments import attachment_key
from app.connectors.sources.github_teams.record_removal import RecordRemover
from app.connectors.sources.github_teams.upload_repair import UploadRepair
from app.models.entities import (
    FileRecord,
    PullRequestRecord,
    Record,
    RecordType,
    TicketRecord,
)
from app.modules.parsers.markdown.markdown_it_parser import MarkdownItParser
from app.modules.transformers.blob_storage import BlobStorage
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.sources.client.github.github import GitHubResponse
from app.sources.external.github.github_async import GitHubAsyncDataSource

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

NOW = 1_000_000_000_000
HOUR = 60 * 60 * 1000
OWN = GitHubResponse(success=True)
FOREIGN = GitHubResponse(success=False, status_code=409, exception_type="UploadNotOfRepositoryError")
MISSING, SILENT = GitHubResponse(success=False, status_code=404), GitHubResponse(success=False, status_code=502)
IMAGE = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 40).decode()


def _record(cls: type[Record], rid: str, external_id: str, repo: int = 7, **fields: object) -> Any:  # noqa: ANN401
    group = "pull-requests" if "/pull/" in external_id else "work-items"
    return cls(**{
        "id": rid, "org_id": "org-1", "record_name": rid, "external_record_id": external_id, "version": 0,
        "record_type": {FileRecord: "FILE", TicketRecord: "TICKET", PullRequestRecord: "PULL_REQUEST"}[cls], "origin": OriginTypes.CONNECTOR,
        "connector_name": Connectors.GITHUB_TEAMS, "connector_id": "conn-1", "external_record_group_id": f"{repo}-{group}",
        "virtual_record_id": f"v-{rid}", "created_at": NOW - HOUR, "indexing_status": "COMPLETED", **fields,
    })


def _file(rid: str, parent: str = "7/issues/1", **fields: object) -> Any:  # noqa: ANN401
    url = f"https://github.com/user-attachments/files/{rid}/x.pdf"
    return _record(FileRecord, rid, attachment_key(url, parent), is_file=True, parent_external_record_id=parent, **fields)


def _strict(cls: type, **methods: Callable[..., Awaitable[object]]) -> SimpleNamespace:
    """These methods of the real class and no other, each with exactly the class's arguments."""
    def as_in(name: str, answer: Callable[..., Awaitable[object]]) -> AsyncMock:
        signature = inspect.signature(getattr(cls, name))

        async def run(*args: object, **kwargs: object) -> object:
            signature.bind(None, *args, **kwargs)
            return await answer(*args, **kwargs)

        return AsyncMock(side_effect=run)

    return SimpleNamespace(**{name: as_in(name, answer) for name, answer in methods.items()})


class _World:
    """The stored records of a connector, GitHub's answer for each upload, and what the repair does with them."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, records: list[Any], answers: dict[str, GitHubResponse] | None = None,
                 texts: dict[str, object] | None = None) -> None:
        self.records, self.answers, self.texts, self.docs = records, answers or {}, texts or {}, {}
        self.points: dict[str, dict[str, Any]] = {}
        self.asked: list[str] = []
        self.log: list[tuple[str, object]] = []
        self.now = NOW
        self.places_unknown = False  # the graph does not answer where the texts are stored
        self.unbuildable: set[str] = set()  # stored records the typed batch leaves out
        monkeypatch.setattr(upload_repair, "get_epoch_timestamp_in_ms", lambda: self.now)
        stored = _strict(BlobStorage, _download_record=self._text)  # only the download: the look-ups before it are the product's
        monkeypatch.setattr(BlobStorage, "_download_record", lambda _, *a, **kw: stored._download_record(*a, **kw))
        processor = _strict(
            DataSourceEntitiesProcessor, get_records_in_record_group=self._group, get_typed_record_by_external_id=self._typed,
            get_typed_records_by_ids=self._by_id, reindex_existing_records=self._reindex,
        )
        processor.org_id = "org-1"

        async def ds_call(op: Any, *args: object, **kwargs: object) -> GitHubResponse:  # noqa: ANN401
            return await op(*args, **kwargs)

        self.c = SimpleNamespace(
            scope="team", connector_id="conn-1", logger=logging.getLogger("test.upload_repair"), config_service=None,
            data_entities_processor=processor, runtime=SimpleNamespace(ds_call=ds_call), run_state=SimpleNamespace(rate_limited=False),
            record_sync_point=_strict(SyncPoint, read_sync_point=self._read_point, update_sync_point=self._write_point),
            record_remover=_strict(RecordRemover, remove_records=self._remove),
            data_source=_strict(GitHubAsyncDataSource, check_attachment=self._check),
            data_store_provider=SimpleNamespace(graph_provider=_strict(
                IGraphDBProvider, get_document=self._doc, get_nodes_by_field_in=self._places, get_nodes_by_filters=self._places_by_filter)),
        )

    # What the stores answer.

    async def _group(self, connector_id: str, external_group_id: str, limit: int, after_key: str | None = None, *,
                     visibility: RecordVisibility = RecordVisibility.LIVE) -> list[Any]:
        found = sorted((r for r in self.records if r.external_record_group_id == external_group_id), key=lambda r: r.id)
        return [r for r in found if r.id > (after_key or "") and (visibility is RecordVisibility.ALL or not r.is_deleted)][:limit]

    async def _typed(self, connector_id: str, external_record_id: str, *, raise_on_error: bool = False) -> Any:  # noqa: ANN401
        return next((r for r in self.records if r.external_record_id == external_record_id and not r.is_deleted), None)

    async def _by_id(self, record_ids: list[str], *, raise_on_error: bool = False) -> dict[str, Any]:
        return {r.id: r for r in self.records if r.id in record_ids and r.id not in self.unbuildable}

    async def _reindex(self, records: list[Any]) -> list[str]:
        assert records and all(type(r) is not Record for r in records), "a plain Record cannot be queued for indexing"
        self.log.append(("read again", [r.id for r in records]))
        return [r.id for r in records]

    async def _remove(self, records: list[Any], *, for_good: bool = False) -> None:
        if records:
            self.log.append(("removed for good" if for_good else "removed", [r.id for r in records]))
        self.records = [r for r in self.records if r not in records]

    async def _check(self, weburl: str, *, repository_id: int) -> GitHubResponse:
        self.asked.append(weburl.split("/")[-2])
        return self.answers.get(self.asked[-1], OWN)

    async def _read_point(self, key: str) -> dict[str, Any]:
        return dict(self.points.get(key, {}))

    async def _write_point(self, key: str, data: dict[str, Any]) -> dict[str, Any]:
        self.points[key] = {**self.points.get(key, {}), **data}
        return data

    async def _text(self, virtual_record_id: str, org_id: str, lookup_result: dict[str, Any] | None = None, **_: object) -> dict[str, Any]:
        assert lookup_result == self._place(virtual_record_id)
        text = self.texts[virtual_record_id.removeprefix("v-")]
        if isinstance(text, Exception):
            raise text
        return {"block_containers": {"blocks": [], "block_groups": [{"data": text}]}}

    def _place(self, virtual_record_id: str) -> dict[str, Any] | None:
        """As ``BlobStorage`` hands it on; None for a record without a stored text."""
        stored = virtual_record_id.removeprefix("v-") in self.texts
        return {"record_doc_id": f"doc-{virtual_record_id}", "fileSizeBytes": 10} if stored else None

    async def _places(self, collection: str, field_name: str, field_values: list[str], return_fields: list[str] | None = None,
                      transaction: str | None = None, *, raise_on_error: bool = False) -> list[dict[str, Any]]:
        """Every store answers a read that fails with nothing, unless ``raise_on_error`` asks for the error."""
        assert collection == CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value
        if self.places_unknown:
            if raise_on_error:
                raise ConnectionError("the graph does not answer")
            return []
        return [{"id": v, "virtualRecordId": v, **place} for v in field_values if (place := self._place(v))]

    async def _places_by_filter(self, collection: str, filters: dict[str, Any], return_fields: list[str] | None = None,
                                transaction: str | None = None, *, raise_on_error: bool = False, **_: object) -> list[dict[str, Any]]:
        return await self._places(collection, "virtualRecordId", [filters["virtualRecordId"]], raise_on_error=raise_on_error)

    async def _doc(self, document_key: str, collection: str, transaction: str | None = None, *, raise_on_error: bool = False) -> dict | None:
        if collection == CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value:
            return next(iter(await self._places(collection, "id", [document_key], raise_on_error=raise_on_error)), None)
        assert collection == "records" and raise_on_error
        r = next((r for r in self.records if r.id == document_key), None)
        stored = r and {
            "lastIndexTimestamp": NOW - HOUR, "indexingStatus": r.indexing_status, "recordType": RecordType(r.record_type).value,
            "isDeleted": r.is_deleted,
        }
        return self.docs.get(document_key, stored)

    # One sync's share.

    async def sync(self, *repos: int) -> dict[str, Any]:
        found = [SimpleNamespace(id=i, full_name=f"acme/r{i}") for i in repos or (7,)]
        repair = UploadRepair(self.c)
        self.completed = [await repair.check_files(repo) for repo in found]
        await repair.read_texts_again(found)
        return self.state(found[0].id)

    def state(self, repo: int = 7) -> dict[str, Any]:
        return self.points[next(k for k in self.points if f"{repo}-uploads" in k)]


async def test_a_foreign_file_goes_for_good_and_what_links_it_is_read_again(monkeypatch) -> None:
    world = _World(monkeypatch, [_file("1"), _file("2"), _record(TicketRecord, "issue", "7/issues/1")], {"2": FOREIGN})
    state = await world.sync()
    assert world.log == [("removed for good", ["2"]), ("read again", ["issue"])]
    assert state["filesChecked"] is True and state["keepOnFullSync"] is True and world.completed == [True]
    world.docs["issue"] = {"lastIndexTimestamp": world.now}
    world.asked.clear()
    await world.sync()
    assert not world.asked, "a repository is gone through once"


async def test_what_links_a_file_is_noted_before_the_file_goes(monkeypatch) -> None:
    """Once it is gone, nothing else tells; a queue that fails then must not lose it."""
    world = _World(monkeypatch, [_file("1"), _record(TicketRecord, "issue", "7/issues/1")], {"1": FOREIGN})
    world.c.data_entities_processor.reindex_existing_records.side_effect = ConnectionError("no broker")
    assert (await world.sync())["filesChecked"] is False
    assert world.completed == [False], "the sync counts as complete"
    world.c.data_entities_processor.reindex_existing_records.side_effect = world._reindex
    await world.sync()
    assert ("read again", ["issue"]) in world.log


async def test_a_file_in_the_trash_is_asked_about_too(monkeypatch) -> None:
    """It comes back with its content. What linked it is not read again: it links it no more, or is in the trash too."""
    gone = _file("1", is_deleted=True)
    given_up = _file("2", is_deleted=True)  # another record took its id over; a restore gives it back
    given_up.trashed_external_record_id, given_up.external_record_id = given_up.external_record_id, "trashed:2"
    kept, issue = _file("3", is_deleted=True), _record(TicketRecord, "issue", "7/issues/1")
    world = _World(monkeypatch, [gone, given_up, kept, issue], {"1": FOREIGN, "2": FOREIGN})
    await world.sync()
    assert world.log == [("removed for good", ["1", "2"])] and world.records == [kept, issue]


@pytest.mark.parametrize("record", [
    _file("1", virtual_record_id=None),                                                     # nothing of it was ever read
    _record(FileRecord, "2", "/7/blob/src/a.py", is_file=True),                             # a file of the code
], ids=["no content", "code"])
async def test_nothing_else_is_asked_about(monkeypatch, record: Any) -> None:  # noqa: ANN401
    world = _World(monkeypatch, [record], {"1": FOREIGN, "2": FOREIGN})
    state = await world.sync()
    assert not world.asked and world.records == [record] and state["filesChecked"] is True


async def test_a_personal_connector_needs_no_repair(monkeypatch) -> None:
    world = _World(monkeypatch, [_file("1"), _record(TicketRecord, "issue", "7/issues/1")], {"1": FOREIGN}, {"issue": f"![a]({IMAGE})"})
    world.c.scope = "personal"
    repair, repo = UploadRepair(world.c), SimpleNamespace(id=7)
    assert await repair.check_files(repo) is True
    await repair.read_texts_again([repo])
    assert not world.asked and not world.points and not world.log


async def test_only_the_files_without_a_clear_answer_are_asked_about_again(monkeypatch) -> None:
    world = _World(monkeypatch, [_file(str(i)) for i in range(1, 9)], {"3": SILENT})
    for _ in range(3):
        world.asked.clear()
        state = await world.sync()
        assert state["filesChecked"] is False and "3" in [r.id for r in world.records]
    assert world.asked == ["3"], "one file that never gets an answer had all the others asked about again"
    world.answers["3"] = FOREIGN
    state = await world.sync()
    assert state["filesChecked"] is True and "3" not in [r.id for r in world.records]


async def test_a_github_that_does_not_answer_is_left_alone_until_the_next_sync(monkeypatch) -> None:
    first = [_file(f"{i:03}") for i in range(100)]
    second = [_file("900", parent="8/issues/1", repo=8)]
    world = _World(monkeypatch, [*first, *second], {f.id: SILENT for f in (*first, *second)})
    await world.sync(7, 8)
    assert len(world.asked) == 3 * 8
    assert len(json.loads(world.state(7)["open"])) == 100 and json.loads(world.state(8)["open"]) == {"900": False}
    world.answers = {}
    await world.sync(7, 8)
    assert world.state(7)["filesChecked"] is world.state(8)["filesChecked"] is True


async def test_more_open_files_than_are_worth_noting_are_all_asked_about_again(monkeypatch) -> None:
    monkeypatch.setattr(upload_repair, "_OPEN_AT_MOST", 2)
    world = _World(monkeypatch, [_file(str(i)) for i in range(1, 5)], {"1": SILENT, "2": SILENT, "3": SILENT})
    assert json.loads((await world.sync())["open"]) == {"*": False}
    world.answers, world.asked = {"2": MISSING, "3": MISSING, "4": MISSING}, []
    assert json.loads((await world.sync())["open"]) == {"*": True} and sorted(world.asked) == ["1", "2", "3", "4"]
    world.answers = {"2": MISSING}
    assert (await world.sync())["filesChecked"] is True and [r.id for r in world.records] == ["1", "3", "4"]


@pytest.mark.parametrize(("answers", "left"), [
    ([MISSING], True), ([MISSING, OWN], True), ([MISSING, SILENT, MISSING], True),   # one bad hour at GitHub
    ([MISSING, MISSING], False), ([MISSING, SILENT, MISSING, MISSING], False), ([MISSING, FOREIGN], False), ([FOREIGN], False),
])
async def test_a_file_github_does_not_find_goes_when_two_syncs_in_a_row_say_so(monkeypatch, answers, left: bool) -> None:
    """One it names as another repository's goes at once."""
    world = _World(monkeypatch, [_file("1"), _file("2"), _record(TicketRecord, "issue", "7/issues/1")])
    for answer in answers:
        world.answers["1"] = answer
        state = await world.sync()
    assert ("1" in [r.id for r in world.records]) is left and "2" in [r.id for r in world.records]
    assert state["filesChecked"] is (answers[-1] is OWN or not left)


@pytest.mark.parametrize("gone", [False, True])
async def test_an_open_file_that_cannot_be_built_stays_open(monkeypatch, gone: bool) -> None:
    """The batch leaves it out as it does a deleted one, which is done."""
    world = _World(monkeypatch, [_file("theirs")], {"theirs": SILENT})
    await world.sync()
    world.answers, world.unbuildable = {"theirs": FOREIGN}, {"theirs"}
    if gone:
        world.records.clear()
    state = await world.sync()
    assert (state["filesChecked"], json.loads(state["open"])) == ((True, {}) if gone else (False, {"theirs": False}))
    world.unbuildable.clear()
    assert (await world.sync())["filesChecked"]
    assert world.log == ([] if gone else [("removed for good", ["theirs"])])


async def test_a_deletion_that_fails_forgets_nothing(monkeypatch) -> None:
    world = _World(monkeypatch, [_file("1")], {"1": MISSING})
    await world.sync()
    world.c.record_remover.remove_records.side_effect = RuntimeError("the graph")
    await world.sync()
    assert world.completed == [False] and json.loads(world.state()["open"]) == {"1": True}
    world.c.record_remover.remove_records.side_effect = world._remove
    assert (await world.sync())["filesChecked"] is True and not world.records


# ------------------------------------------------------------------ texts with an image


async def _parsed(markdown: str) -> dict[str, Any]:
    """The stored form of a text, made as the indexing pipeline makes it (``Processor._process_single_blockgroup``)."""
    parser = MarkdownItParser()
    text, images = parser.extract_and_replace_images(markdown)
    container = await parser.parse_to_blocks(text, {i["new_alt_text"]: i["url"] for i in images} or None)
    return {"block_containers": container.model_dump(mode="json")}


async def test_an_image_is_found_in_the_stored_form_of_a_text() -> None:
    with_image = await _parsed(f"Look:\n\n![the login page]({IMAGE})\n\nbroken")
    assert any(b["type"] == "image" for b in with_image["block_containers"]["blocks"])
    assert upload_repair._holds_image(with_image)
    assert upload_repair._holds_image({"block_containers": {"blocks": [], "block_groups": [{"data": f"![a]({IMAGE})"}]}})
    assert not upload_repair._holds_image(await _parsed("Look: the login page\n\n| a | b |\n|---|---|\n| 1 | 2 |"))
    assert not upload_repair._holds_image({"block_containers": None}) and not upload_repair._holds_image(None)


def _issues(count: int, **fields: object) -> list[Any]:
    return [_record(TicketRecord, f"i{n}", f"7/issues/{n}", **fields) for n in range(count)]


async def test_only_texts_with_an_image_from_before_are_read_again(monkeypatch) -> None:
    new = _record(TicketRecord, "new", "7/issues/50", created_at=NOW + 1)
    unread = _record(TicketRecord, "unread", "7/issues/51", virtual_record_id=None)
    pull = _record(PullRequestRecord, "pull", "7/pull/3")
    texts = {"i0": f"![a]({IMAGE})", "i1": "no image", "new": f"![a]({IMAGE})", "pull": f"![a]({IMAGE})"}
    world = _World(monkeypatch, [*_issues(3), new, unread, pull], texts=texts)
    state = await world.sync()
    assert [ids for what, ids in world.log if what == "read again" and ids] == [["i0"], ["pull"]]
    assert state["group"] == 2 and json.loads(state["waiting"]) == {"i0": NOW, "pull": NOW}


@pytest.mark.parametrize(("cls", "place", "waits"), [
    (TicketRecord, "issues", [4, 4, 2, 0, 0, 0]),          # 2 requests each
    (PullRequestRecord, "pull", [2, 2, 2, 2, 2, 0]),       # 6
])
async def test_what_waits_costs_no_more_than_allowed(monkeypatch, cls, place, waits) -> None:
    monkeypatch.setattr(upload_repair, "_REQUESTS_AT_MOST", 8)
    monkeypatch.setattr(upload_repair, "_TEXTS_PAGE", 1)
    records = [_record(cls, f"i{n}", f"7/{place}/{n}") for n in range(10)]
    world = _World(monkeypatch, records, texts={f"i{n}": f"![a]({IMAGE})" for n in range(10)})
    seen: list[int] = []
    for _ in range(6):
        waiting = json.loads((await world.sync())["waiting"])
        seen.append(len(waiting))
        world.now += HOUR
        for i in waiting:  # indexed until the next sync
            world.docs[i] = {"lastIndexTimestamp": world.now, "indexingStatus": "COMPLETED", "recordType": records[0].record_type}
    assert seen == waits
    asked = [i for what, ids in world.log if what == "read again" for i in ids]
    assert sorted(asked) == sorted(f"i{n}" for n in range(10)), "each once"


async def test_no_more_stored_texts_are_looked_at_with_one_sync_than_allowed(monkeypatch) -> None:
    monkeypatch.setattr(upload_repair, "_TEXTS_AT_MOST", 4)
    monkeypatch.setattr(upload_repair, "_TEXTS_PAGE", 2)
    world = _World(monkeypatch, _issues(9), texts={"i8": f"![a]({IMAGE})"})
    waiting = [json.loads((await world.sync())["waiting"]) for _ in range(3)]
    assert waiting == [{}, {}, {"i8": NOW}], "each sync goes on where the last one stopped"


async def test_what_still_waits_counts(monkeypatch) -> None:
    monkeypatch.setattr(upload_repair, "_REQUESTS_AT_MOST", 4)
    monkeypatch.setattr(upload_repair, "_TEXTS_PAGE", 1)
    world = _World(monkeypatch, _issues(6), texts={f"i{n}": f"![a]({IMAGE})" for n in range(6)})
    for _ in range(3):
        assert sorted(json.loads((await world.sync())["waiting"])) == ["i0", "i1"], "indexing did not get on, and more were queued"


@pytest.mark.parametrize(("doc", "hours", "again"), [
    ({"lastIndexTimestamp": NOW + 5, "indexingStatus": "COMPLETED"}, 1, None),              # read since
    ({"lastIndexTimestamp": NOW + 5, "indexingStatus": "FAILED"}, 1, None),                 # read since, a later change failed
    ({"lastIndexTimestamp": NOW - HOUR, "indexingStatus": "COMPLETED"}, 1, False),          # its turn has not come yet
    ({"lastIndexTimestamp": NOW - HOUR, "indexingStatus": "QUEUED"}, 1, False),
    ({"lastIndexTimestamp": NOW - HOUR, "indexingStatus": "FAILED"}, 1, True),              # the old text is still searched
    ({"lastIndexTimestamp": NOW - HOUR, "indexingStatus": "QUEUED"}, 25, True),             # its event was lost
    ({"indexingStatus": "FAILED"}, 1, True),
    ({"isDeleted": True, "indexingStatus": "FAILED"}, 25, False),                           # in the trash: when it is back
    (None, 1, None),
])
async def test_a_text_counts_as_read_once_it_was_indexed_after_it_was_asked_for(monkeypatch, doc, hours, again) -> None:
    world = _World(monkeypatch, _issues(1), texts={"i0": f"![a]({IMAGE})"})
    await world.sync()
    world.log.clear()
    world.docs, world.now = {"i0": doc}, NOW + hours * HOUR
    waiting = json.loads((await world.sync())["waiting"])
    assert waiting == ({} if again is None else {"i0": world.now if again else NOW})
    assert [ids for what, ids in world.log if what == "read again"] == ([["i0"]] if again else [])


async def test_one_that_did_not_reach_the_queue_is_asked_for_with_the_next_sync(monkeypatch) -> None:
    world = _World(monkeypatch, _issues(1), texts={"i0": f"![a]({IMAGE})"})
    world.c.data_entities_processor.reindex_existing_records.side_effect = AsyncMock(return_value=[])
    assert json.loads((await world.sync())["waiting"]) == {"i0": 0}
    world.c.data_entities_processor.reindex_existing_records.side_effect = world._reindex
    world.docs["i0"] = {"lastIndexTimestamp": NOW + 5, "indexingStatus": "COMPLETED"}  # for another reason
    assert json.loads((await world.sync())["waiting"]) == {"i0": NOW}


@pytest.mark.parametrize("broken_off", [ConnectionError("no broker"), asyncio.CancelledError()], ids=["queue down", "sync stopped"])
async def test_texts_whose_queueing_breaks_off_are_asked_for_with_the_next_sync(monkeypatch, broken_off: BaseException) -> None:
    """Noted as asked for, they would wait a day for an event that was never sent."""
    records = [*_issues(2), _record(TicketRecord, "sent", "7/issues/9", indexing_status="QUEUED")]
    world = _World(monkeypatch, records, texts=dict.fromkeys(("i0", "i1", "sent"), f"![a]({IMAGE})"))
    world.c.data_entities_processor.reindex_existing_records.side_effect = broken_off
    with contextlib.suppress(asyncio.CancelledError):
        await world.sync()
    assert json.loads(world.state()["waiting"]) == {"i0": 0, "i1": 0, "sent": NOW}
    world.c.data_entities_processor.reindex_existing_records.side_effect = world._reindex
    world.now = NOW + HOUR
    await world.sync()
    assert world.log == [("read again", ["i0", "i1"])]


@pytest.mark.parametrize("status", ["NOT_STARTED", "QUEUED", "IN_PROGRESS"])
async def test_one_this_sync_has_queued_already_is_followed_but_not_queued_twice(monkeypatch, status: str) -> None:
    """Changed on GitHub, or back from the trash. If that read fails, it is asked for like any other."""
    world = _World(monkeypatch, _issues(1, indexing_status=status), texts={"i0": f"![a]({IMAGE})"})
    assert json.loads((await world.sync())["waiting"]) == {"i0": NOW}
    assert not world.log
    world.records[0].indexing_status, world.now = "FAILED", NOW + HOUR
    await world.sync()
    assert world.log == [("read again", ["i0"])]


async def test_a_text_with_an_image_in_the_trash_goes_for_good(monkeypatch) -> None:
    """A sync that brings it back stores it anew. One a person deleted never comes back by itself and stays in the trash."""
    deleted = {"by_sync": DeleteSource.CONNECTOR, "by_person": DeleteSource.USER, "plain": DeleteSource.CONNECTOR}
    records = [_record(TicketRecord, rid, f"7/issues/{rid}", is_deleted=True, delete_source=by) for rid, by in deleted.items()]
    world = _World(monkeypatch, records, texts={"by_sync": f"![a]({IMAGE})", "by_person": f"![a]({IMAGE})", "plain": "no image"})
    state = await world.sync()
    assert world.log == [("removed for good", ["by_sync"])]
    assert state["group"] == 2 and json.loads(state["waiting"]) == {}


async def test_a_text_that_cannot_be_read_may_hold_an_image(monkeypatch) -> None:
    world = _World(monkeypatch, _issues(3), texts={"i0": ConnectionError("broken"), "i1": "no image"})
    assert json.loads((await world.sync())["waiting"]) == {"i0": NOW}


async def test_a_storage_that_is_down_has_nothing_read_again(monkeypatch) -> None:
    world = _World(monkeypatch, _issues(3), texts={f"i{n}": ConnectionError("down") for n in range(3)})
    state = await world.sync()
    assert (state["group"], state["after"], json.loads(state["waiting"])) == (0, "", {})
    world.texts = {"i2": f"![a]({IMAGE})"}
    assert json.loads((await world.sync())["waiting"]) == {"i2": NOW}, "the next sync goes on from there"


async def test_a_graph_that_does_not_say_where_the_texts_are_stored_hides_no_image(monkeypatch) -> None:
    """An answer that failed is not "no text stored": the sync after it looks at the same texts."""
    monkeypatch.setattr(upload_repair, "_TEXTS_PAGE", 2)
    world = _World(monkeypatch, _issues(5), texts={f"i{n}": f"![a]({IMAGE})" if n % 2 else "no image" for n in range(4)})
    world.places_unknown = True
    state = await world.sync()
    assert (state["group"], state["after"], json.loads(state["waiting"])) == (0, "", {})
    world.places_unknown = False
    state = await world.sync()
    assert state["group"] == 2 and json.loads(state["waiting"]) == {"i1": NOW, "i3": NOW}


async def test_the_log_says_what_failed_without_the_store_s_own_text(monkeypatch, caplog) -> None:
    world = _World(monkeypatch, _issues(1), texts={"i0": "no image"})
    world.places_unknown = True
    await world.sync()
    line = next(r.getMessage() for r in caplog.records if "images in the stored texts" in r.getMessage())
    assert "ConnectionError" in line and "the graph does not answer" not in caplog.text


async def test_a_text_that_cannot_be_built_goes_on_waiting(monkeypatch) -> None:
    world = _World(monkeypatch, _issues(1), texts={"i0": f"![a]({IMAGE})"})
    await world.sync()
    world.docs["i0"] = {"lastIndexTimestamp": NOW - HOUR, "indexingStatus": "FAILED"}
    world.unbuildable, world.now = {"i0"}, NOW + HOUR
    assert json.loads((await world.sync())["waiting"]) == {"i0": 0}
    world.unbuildable.clear()
    assert json.loads((await world.sync())["waiting"]) == {"i0": world.now}


async def test_nothing_is_read_again_while_github_s_limit_is_reached(monkeypatch) -> None:
    world = _World(monkeypatch, _issues(1), texts={"i0": f"![a]({IMAGE})"})
    world.c.run_state.rate_limited = True
    assert json.loads((await world.sync())["waiting"]) == {}
    world.c.run_state.rate_limited = False
    assert json.loads((await world.sync())["waiting"]) == {"i0": NOW}
    assert world.c.data_entities_processor.reindex_existing_records.await_args_list == [call(world.records)]
