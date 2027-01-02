"""What Salesforce hides from somebody is out of PipesHub with the sync that learns of it.

The next text of a record leaves it out as well (test_salesforce_field_security.py), but can take hours to come. So the last
one leaves search first, and with it go the values the store holds. Here the indexer is played too: what it made of each
record, and whether that is found.
"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import CollectionNames, EntityOrigin, ProgressStatus
from app.connectors.core.base.connector.connector_service import IncompleteSyncError
from app.connectors.sources.salesforce.connector import HIDDEN_FIELDS_SYNC_POINT_KEY
from app.connectors.sources.salesforce.soql_fields import DROPPABLE, LENT
from app.services.graph_db.common.full_sync_unlink import unseen_node_keys
from app.services.graph_db.common.record_visibility import (
    HAS_INDEXED_COPY,
    indexed_copy_fields,
    is_readable_record,
)
from app.services.graph_db.taxonomy import RECORD_ENRICHMENT_EDGE_COLLECTIONS
from app.sources.client.salesforce.salesforce import SalesforceResponse
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.support.trash_store import TRASH, VALUES_READ_OUT, TrashStore
from tests.unit.connectors.sources.test_salesforce_discussions import (
    CALL,
    FOR_ALL,
    INTERNAL,
    QUIET_CASE,
    QUIET_DEAL,
    _says,
    _speak_internally_too,
    _WorldWithPosts,
)
from tests.unit.connectors.sources.test_salesforce_field_security import (
    ANA,
    BO,
    CASE,
    FIELDS,
    GUS,
    PRODUCT,
    _linked,
)
from tests.unit.connectors.sources.test_salesforce_restored_items import DEAL, TASK

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.models.entities import Record

COMPLETED, OFF = ProgressStatus.COMPLETED.value, ProgressStatus.AUTO_INDEX_OFF.value


class _Indexed(_WorldWithPosts):
    def __init__(self) -> None:
        super().__init__()
        self._texts: dict[str, str] = {}
        self.unseen: list[str] = []      # the records the last full sync did not write, which it unlinks

    async def index(self) -> None:
        """Indexing works off what was sent to it. Where Salesforce gives no text, the record keeps the one it had."""
        waiting = {key for key, _ in self.trash.events}
        self.trash.events.clear()
        for record in (DEAL, CASE, TASK, PRODUCT, QUIET_DEAL, QUIET_CASE):
            row = self.trash.row(record)
            if row is None or row["_key"] not in waiting:
                continue
            try:
                self._texts[record] = await self.said(record)
            except HTTPException as e:
                if e.status_code == 429:
                    self.trash.events.append((row["_key"], "asks again later"))
                else:
                    row["indexingStatus"] = ProgressStatus.FAILED.value
                continue
            row.update(indexingStatus=COMPLETED, lastIndexTimestamp=get_epoch_timestamp_in_ms(), **indexed_copy_fields(COMPLETED))

    async def sync_and_index(self) -> None:
        await self.sync()
        await self.index()

    def found(self, record: str) -> str:
        """The text a search finds, or an open by id shows, of the record now."""
        return self._texts.get(record, "") if is_readable_record(self.trash.row(record)) else ""

    def sent_again(self) -> list[str]:
        """The records sent to be indexed since ``settle``, each as often as it was."""
        return sorted(self.trash.graph.get_node(CollectionNames.RECORDS.value, key)["externalRecordId"] for key, _ in self.trash.events)

    def links(self, record: str) -> list[dict[str, Any]]:
        """Those to and from the record that hold something about it."""
        node = f"{CollectionNames.RECORDS.value}/{self.trash.row(record)['_key']}"
        kinds = (CollectionNames.DEAL_INFO, CollectionNames.SOLD_IN, CollectionNames.ENTITY_RELATIONS)
        return [link for kind in kinds for link in self.trash.graph.edges.get(kind.value, []) if node in (link["_from"], link["_to"])]

    def kept(self, record: str) -> str:
        """Everything the store holds about the record."""
        return json.dumps([self.stored(record), self.links(record)], default=str)

    async def full_sync(self) -> None:
        """As the platform runs one: most checkpoints are gone, and the processor notes what it writes."""
        points, processor = self.trash.graph.sync_points, self.trash.processor
        for key in [key for key, point in points.items() if not point.get("keepOnFullSync")]:
            del points[key]
        run = processor.begin_full_sync_run(self.trash.connector_id)
        try:
            await self.sync()
        finally:
            processor.end_full_sync_run(self.trash.connector_id, run)
        records = CollectionNames.RECORDS.value
        rows = self.trash.graph.collections[records]
        unseen = unseen_node_keys({"record_keys": list(rows)}, run.by_collection)[records]
        self.unseen = [rows[key]["externalRecordId"] for key in unseen]

    def choose_by_hand(self) -> None:
        """People choose what is indexed."""
        self.config.setdefault("filters", {})["indexing"] = {
            "values": {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": True}}}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _Indexed:
    monkeypatch.setattr(TrashStore, "filter_linked_record_ids", _linked, raising=False)
    return _Indexed()


# A field, a record whose text says it, and what the text says then.
SAID = [
    ("Opportunity.Description", DEAL, "discount"), ("Case.Subject", CASE, "Leaking"), ("Task.Description", TASK, "settle"),
    ("Product2.Description", PRODUCT, "to make"), ("Task.Subject", DEAL, "lawsuit"),
]
SAID_IDS = ["deal", "case", "task", "product", "a task named by its deal"]
# What a record that still serves its last text can look like.
STATES = {
    "up to date": {"indexingStatus": COMPLETED},
    "waiting": {"indexingStatus": ProgressStatus.QUEUED.value},
    "being indexed": {"indexingStatus": ProgressStatus.IN_PROGRESS.value},
    "failed": {"indexingStatus": ProgressStatus.FAILED.value, "reason": "indexing stopped"},
    "switched off": {"indexingStatus": OFF},
    "only opened": {"indexingStatus": OFF, HAS_INDEXED_COPY: False, "parseNowStatus": "STORED", "parseNowRev": None, "contentRev": None},
}


class TestTheLastText:
    @pytest.mark.parametrize("state", STATES)
    @pytest.mark.parametrize(("field", "record", "words"), SAID, ids=SAID_IDS)
    async def test_it_is_neither_found_nor_opened_from_the_end_of_that_sync_on(
        self, world: _Indexed, field: str, record: str, words: str, state: str,
    ) -> None:
        """Before any new text is made."""
        await world.sync_and_index()
        world.trash.row(record).update(STATES[state])
        assert words in world.found(record)

        world.org.hide(field)
        await world.sync()

        assert world.found(record) == ""
        if state not in ("switched off", "only opened"):
            await world.index()
            assert world.found(record), "its new text is found"
            assert words not in world.found(record)

    @pytest.mark.parametrize(("field", "record", "words"), SAID, ids=SAID_IDS)
    async def test_it_comes_back_when_the_field_is_shown_again(self, world: _Indexed, field: str, record: str, words: str) -> None:
        world.org.hide(field)
        await world.sync_and_index()
        assert words not in world.found(record)

        world.org.show(field)
        await world.sync()
        assert world.found(record), "nothing in the text has to go meanwhile"
        await world.index()

        assert words in world.found(record)

    @pytest.mark.parametrize(("record", "words"), [(record, words) for _, record, words in SAID], ids=SAID_IDS)
    async def test_it_goes_too_when_salesforce_no_longer_says_who_may_see_what(
        self, world: _Indexed, record: str, words: str,
    ) -> None:
        """Every field that can be hidden counts as hidden then."""
        await world.sync_and_index()
        assert words in world.found(record)

        world.org.refused = {"PermissionSetAssignment": (403, "INSUFFICIENT_ACCESS")}
        await world.sync()
        assert world.found(record) == ""
        await world.index()

        assert world.found(record), "its new text is found"
        assert words not in world.found(record)

    async def test_it_stays_where_it_holds_nothing_hidden(self, world: _Indexed) -> None:
        await world.sync_and_index()

        world.org.hide("Case.Description")
        await world.sync()

        assert world.found(CASE) == ""
        for record, words in ((DEAL, "discount"), (TASK, "settle"), (PRODUCT, "to make")):
            assert words in world.found(record)

    async def test_it_stays_where_a_field_of_a_line_item_is_hidden(self, world: _Indexed) -> None:
        """No text says the quantity or the price of one."""
        await world.sync_and_index()
        world.settle()
        text = world.found(DEAL)
        assert text

        world.org.hide("OpportunityLineItem.Quantity")
        await world.sync()

        assert world.found(DEAL) == text
        assert "quantities" not in world.line_items()[0]
        assert not [line for line in world.problems() if "indexed again" in line]

    @pytest.mark.parametrize(("record", "fields", "held"), [
        (TASK, ("Task.Priority", "Task.Status"), ("priority", "status")),
        (PRODUCT, ("Product2.Family", "Product2.StockKeepingUnit"), ("productFamily", "sku")),
    ], ids=["task", "product"])
    async def test_it_stays_where_it_never_says_the_field(
        self, world: _Indexed, record: str, fields: tuple[str, ...], held: tuple[str, ...],
    ) -> None:
        """The value goes from the store all the same."""
        world.org.rows["Task"][TASK].update(Priority="High", Status="Open")
        world.org.rows["Product2"][PRODUCT].update(Family="Pumps", StockKeepingUnit="P-1")
        await world.sync_and_index()
        world.settle()
        text = world.found(record)
        assert text
        assert all(world.stored(record).get(name) for name in held)

        for field in fields:
            world.org.hide(field)
        for _ in range(2):
            await world.sync()
            assert world.found(record) == text
            assert world.sent_again() == []
            assert not [name for name in held if world.stored(record).get(name)]
        assert not [line for line in world.problems() if "indexed again" in line]

    async def test_it_goes_once(self, world: _Indexed) -> None:
        world.org.hide("Opportunity.Description")
        await world.sync_and_index()
        world.settle()
        text = world.found(DEAL)
        assert text

        for _ in range(2):
            await world.sync()

        assert world.found(DEAL) == text
        assert (world.trash.written, world.trash.events, world.problems()) == ([], [], [])

    async def test_it_goes_with_a_second_field_too(self, world: _Indexed) -> None:
        world.org.hide("Case.Description")
        await world.sync_and_index()
        assert "Leaking" in world.found(CASE)

        world.org.hide("Case.Subject")
        await world.sync()

        assert world.found(CASE) == ""

    async def test_the_admins_are_told_why_search_does_not_find_it(self, world: _Indexed) -> None:
        await world.sync_and_index()
        world.settle()

        world.org.hide("Case.Description")
        await world.sync()

        said = "\n".join(world.problems())
        assert said.count("Search does not find them until that is done") == 1
        assert "Description" in said

    async def test_a_first_sync_has_nothing_to_take_out(self, world: _Indexed) -> None:
        world.org.hide("Case.Description")

        await world.sync()

        assert not [line for line in world.problems() if "indexed again" in line]


class TestASyncThatDoesNotGetThere:
    """Salesforce says what is hidden, and then no more."""

    OBJECT = {DEAL: "Opportunity", CASE: "Case", TASK: "Task", PRODUCT: "Product2"}

    @pytest.mark.parametrize(("field", "record", "words"), SAID, ids=SAID_IDS)
    async def test_the_records_themselves_cannot_be_read(self, world: _Indexed, field: str, record: str, words: str) -> None:
        await world.sync_and_index()
        world.org.hide(field)
        world.org.refused = {self.OBJECT[record]: (503, "SERVER_UNAVAILABLE")}

        with pytest.raises(IncompleteSyncError):
            await world.connector.run_sync()
        assert world.found(record) == ""
        with pytest.raises(IncompleteSyncError):
            await world.connector.run_sync()
        assert world.found(record) == "", "nor after the next one"

        world.org.refused = {}
        await world.sync_and_index()
        assert world.found(record)
        assert words not in world.found(record)

    async def test_a_step_before_ends_the_sync(self, world: _Indexed) -> None:
        """The day's requests are used up, so the later kinds are not even tried."""
        await world.sync_and_index()
        for field in ("Case.Subject", "Task.Description", "Opportunity.Description"):
            world.org.hide(field)
        world.org.refused = {"Product2": (403, "REQUEST_LIMIT_EXCEEDED")}

        with pytest.raises(HTTPException):
            await world.connector.run_sync()

        assert (world.found(DEAL), world.found(CASE), world.found(TASK)) == ("", "", "")
        assert "Leaking" not in world.kept(CASE)

    async def test_the_texts_it_had_made_again_are_not_made_a_second_time(self, world: _Indexed) -> None:
        """That would use up the requests of the next day too."""
        await world.sync_and_index()
        for field in ("Case.Description", "Task.Description", "Opportunity.Description"):
            world.org.hide(field)
        world.settle()
        world.org.refused = {"Product2": (403, "REQUEST_LIMIT_EXCEEDED")}
        with pytest.raises(HTTPException):
            await world.connector.run_sync()
        assert world.sent_again() == sorted([DEAL, QUIET_DEAL, CASE, QUIET_CASE, TASK])
        world.org.refused = {}
        await world.index()
        texts = {record: world.found(record) for record in (DEAL, CASE, TASK)}
        assert all(texts.values())

        await world.sync()

        assert world.sent_again() == []
        assert {record: world.found(record) for record in texts} == texts

    async def test_the_service_is_stopped_in_a_later_step(self, world: _Indexed) -> None:
        """Nothing runs after that."""
        def stop() -> None:
            raise asyncio.CancelledError

        await world.sync_and_index()
        world.org.hide("Opportunity.Description")
        world.org.right_after["Product2"] = stop

        with pytest.raises(asyncio.CancelledError):
            await world.connector.run_sync()

        assert world.found(DEAL) == ""

    async def test_nobody_can_say_whether_partners_read_here(self, world: _Indexed, monkeypatch: pytest.MonkeyPatch) -> None:
        """Salesforce has said which fields it hides, and that is enough for those."""
        await world.connect(ANA, "Standard")
        await world.sync_and_index()
        world.org.hide("Opportunity.Description")
        answer = world.org._query

        def not_who_they_are(q: str, *, deleted: bool) -> SalesforceResponse:
            if "UserType, IsActive FROM User WHERE" not in q:
                return answer(q, deleted=deleted)
            return SalesforceResponse(
                success=False, error="HTTP 503", status_code=503, message='[{"errorCode": "SERVER_UNAVAILABLE", "message": "no"}]')

        with monkeypatch.context() as down:
            down.setattr(world.org, "_query", not_who_they_are)
            with pytest.raises(IncompleteSyncError):
                await world.connector.run_sync()
        assert world.found(DEAL) == ""

        await world.sync_and_index()

        assert world.found(DEAL)
        assert "discount" not in world.found(DEAL)

    @pytest.mark.parametrize("code", ["QUERY_TIMEOUT", "INVALID_QUERY_LOCATOR"])
    @pytest.mark.parametrize("asked", ["PermissionSetAssignment", "FieldPermissions"])
    async def test_rights_that_only_took_too_long_take_no_text_along(self, world: _Indexed, asked: str, code: str) -> None:
        """Salesforce answers 400 to that, as it does to what it refuses for good."""
        await world.sync_and_index()
        world.settle()
        texts = {record: world.found(record) for record in (DEAL, CASE, TASK, PRODUCT)}
        assert all(texts.values())
        world.org.refused = {asked: (400, code)}

        with pytest.raises(IncompleteSyncError):
            await world.connector.run_sync()
        world.org.refused = {}
        await world.sync()

        assert {record: world.found(record) for record in texts} == texts
        assert world.sent_again() == []

    @pytest.mark.parametrize("why", ["a field is hidden", "a partner reads here now"])
    async def test_a_record_that_cannot_be_written_has_the_others_made_again_once(self, world: _Indexed, why: str) -> None:
        """Every sync skips it, and says so."""
        await world.sync_and_index()
        world.org.rows["Case"][QUIET_CASE]["Contact"] = {"Email": 5}
        world.settle()
        if why == "a field is hidden":
            world.org.hide("Case.Description")
        else:
            await world.connect(GUS, "PowerPartner")

        await world.connector.run_sync()
        assert [record for record in world.sent_again() if record in (CASE, QUIET_CASE)] == sorted([CASE, QUIET_CASE])
        await world.index()
        assert world.found(CASE)
        assert world.found(QUIET_CASE), "its text can be made"
        for _ in range(2):
            await world.connector.run_sync()
            assert world.sent_again() == []

        del world.org.rows["Case"][QUIET_CASE]["Contact"]
        world.org.edit("Case", QUIET_CASE, Subject="Quiet no more", LastModifiedDate=world.org.later())
        await world.sync_and_index()
        assert world.stored(QUIET_CASE)["recordName"] == "Quiet no more"

    @staticmethod
    def _refuse_the_users(world: _Indexed, status: int, code: str) -> None:
        """Salesforce's answer to the first question of a sync, and no sync goes on without that list."""
        answer = SalesforceResponse(
            success=False, error=f"HTTP {status}", status_code=status, message=json.dumps([{"errorCode": code, "message": "no"}]))
        world.connector._sync_user_list.side_effect = lambda *_: world.connector._raise_failed_request(answer, "SOQL query", "users")

    async def test_the_very_first_question_ends_the_sync(self, world: _Indexed) -> None:
        await world.sync_and_index()
        world.org.hide("Case.Subject")
        self._refuse_the_users(world, 400, "INVALID_FIELD")

        with pytest.raises(HTTPException):
            await world.connector.run_sync()

        assert world.found(CASE) == ""
        assert "settle" in world.found(TASK)

    @pytest.mark.parametrize(("status", "code"), [(403, "API_DISABLED_FOR_ORG"), (404, "NOT_FOUND")])
    async def test_a_connected_user_who_gets_no_answer_at_all_takes_no_text_along(
        self, world: _Indexed, status: int, code: str,
    ) -> None:
        """Somebody took the use of the API from them, say. That tells nothing of who sees a field, and nobody could make a
        new text."""
        await world.sync_and_index()
        world.settle()
        texts = {record: world.found(record) for record in self.OBJECT}
        assert all(texts.values())

        world.org.refused = dict.fromkeys(("User", "PermissionSetAssignment", "ObjectPermissions", "FieldPermissions"), (status, code))
        self._refuse_the_users(world, status, code)
        for _ in range(2):
            with pytest.raises(HTTPException):
                await world.connector.run_sync()

        assert {record: world.found(record) for record in self.OBJECT} == texts
        assert world.stored(DEAL)["amount"] == 50000.0

        world.org.refused, world.connector._sync_user_list.side_effect = {}, None
        await world.sync()
        assert world.sent_again() == []

    async def test_a_line_that_breaks_later_is_not_judged_by_the_answer_that_ended_the_sync(self, world: _Indexed) -> None:
        """That one was a refusal. Without an answer nobody is refused anything."""
        await world.sync_and_index()
        texts = {record: world.found(record) for record in self.OBJECT}
        self._refuse_the_users(world, 400, "INVALID_FIELD")
        world.connector._describes.clear()      # the service was started again
        describe, cut = world.org.sobject_describe, []

        async def no_line(api_version: str, sobject: str) -> SalesforceResponse:
            if sobject in ("User", "Contact"):      # whose names a case shows
                cut.append(sobject)
                raise ConnectionError("no line to Salesforce")
            return await describe(api_version, sobject)

        world.org.sobject_describe = no_line
        with pytest.raises(HTTPException):
            await world.connector.run_sync()

        assert cut
        assert {record: world.found(record) for record in self.OBJECT} == texts

    async def test_salesforce_is_not_asked_on_about_each_kind_once_the_allowance_is_used_up(self, world: _Indexed) -> None:
        await world.sync_and_index()
        world.org.refused = {"PermissionSetAssignment": (403, "REQUEST_LIMIT_EXCEEDED")}
        world.org.asked.clear()

        with pytest.raises(HTTPException):
            await world.connector.run_sync()

        assert len([q for q in world.org.asked if " FROM PermissionSetAssignment " in q]) == 2, "before the first record, and at the end"

    async def test_what_was_taken_out_is_still_owed_after_the_field_is_shown_again(self, world: _Indexed) -> None:
        """Before the step that would have written it again got through."""
        await world.sync_and_index()
        world.org.hide("Opportunity.Amount")
        world.org.refused = {"Opportunity": (503, "SERVER_UNAVAILABLE")}
        with pytest.raises(IncompleteSyncError):
            await world.connector.run_sync()
        assert world.stored(DEAL).get("amount") is None

        world.org.show("Opportunity.Amount")
        world.org.refused = {}
        await world.sync_and_index()

        assert world.stored(DEAL)["amount"] == 50000.0
        assert "discount" in world.found(DEAL)

    async def test_an_interrupted_take_out_is_gone_through_again(self, world: _Indexed, monkeypatch: pytest.MonkeyPatch) -> None:
        await world.sync_and_index()
        world.org.hide("Case.Subject")
        with monkeypatch.context() as broken:
            broken.setattr(world.trash.processor, "drop_indexed_copies", AsyncMock(side_effect=ConnectionError("the store is away")))
            with pytest.raises(ConnectionError):
                await world.connector.run_sync()
        assert "Leaking" in world.found(CASE)

        await world.sync()

        assert world.found(CASE) == ""


class TestAFieldTheConnectedUserMayNotSee:
    """Salesforce does not tell them that it exists, so nobody can be asked about it."""

    @staticmethod
    def hide_from_everybody(world: _Indexed, field: str) -> None:
        world.org.unlisted.add(field)
        for name in world.org.sets:
            world.org.hide(field, name)

    @staticmethod
    def show_to_everybody(world: _Indexed, field: str) -> None:
        world.org.unlisted.discard(field)
        for name in world.org.sets:
            world.org.show(field, name)

    @pytest.mark.parametrize(("field", "record", "words"), SAID, ids=SAID_IDS)
    async def test_one_they_saw_before_is_hidden_from_everybody(self, world: _Indexed, field: str, record: str, words: str) -> None:
        await world.sync_and_index()
        assert words in world.found(record)

        self.hide_from_everybody(world, field)
        await world.sync()
        assert world.found(record) == ""
        await world.index()
        assert world.found(record), "its new text is found"
        assert words not in world.found(record)
        world.settle()

        await world.sync()
        assert (world.trash.written, world.sent_again(), world.problems()) == ([], [], []), "once"

        self.show_to_everybody(world, field)
        await world.sync_and_index()
        assert words in world.found(record)

    async def test_its_value_goes_from_the_store(self, world: _Indexed) -> None:
        await world.sync_and_index()
        assert world.stored(DEAL)["amount"] == 50000.0

        self.hide_from_everybody(world, "Opportunity.Amount")
        world.org.refused = {"Opportunity": (503, "SERVER_UNAVAILABLE")}
        with pytest.raises(IncompleteSyncError):
            await world.connector.run_sync()

        assert world.stored(DEAL).get("amount") is None

    async def test_an_earlier_version_did_not_note_which_ones_they_see_and_the_first_sync_does(self, world: _Indexed) -> None:
        await world.sync_and_index()
        TestAfterAnEarlierVersion.update(world)
        await world.sync()
        world.settle()

        self.hide_from_everybody(world, "Case.Subject")
        await world.sync()

        assert world.found(CASE) == ""
        assert "Leaking" not in world.kept(CASE)

    async def test_one_that_is_new_to_them_and_shown_to_everybody_comes_with_the_next_change(self, world: _Indexed) -> None:
        world.org.unlisted = {"Opportunity.Description"}
        await world.sync_and_index()
        assert "discount" not in world.found(DEAL)
        world.settle()

        world.org.unlisted = set()
        await world.sync()
        assert world.sent_again() == []
        world.org.edit("Opportunity", DEAL, Amount=60000.0, LastModifiedDate=world.org.later())
        await world.sync_and_index()

        assert "discount" in world.found(DEAL)

    @pytest.mark.parametrize("field", ["Opportunity.Description", "Opportunity.NextStep"], ids=["one PipesHub shows", "another"])
    async def test_one_they_never_saw_is_in_no_text(self, world: _Indexed, field: str) -> None:
        """Each release of Salesforce brings some, and somebody may not see them. Nothing is made again for one."""
        world.org.unlisted = {field}
        world.org.hide(field)
        await world.sync_and_index()
        world.settle()
        text = world.found(DEAL)
        assert text

        world.org.unlisted = set()
        for _ in range(2):
            await world.sync()
            assert world.found(DEAL) == text
            assert (world.trash.written, world.sent_again(), world.problems()) == ([], [], [])

        world.org.edit("Opportunity", DEAL, Amount=60000.0, LastModifiedDate=world.org.later())
        await world.sync_and_index()
        assert "discount" not in world.found(DEAL) or field != "Opportunity.Description"

    async def test_nor_does_a_text_say_it_that_is_made_before_the_next_sync(self, world: _Indexed) -> None:
        """Which looks up who may see it."""
        world.org.unlisted = {"Opportunity.Description"}
        world.org.hide("Opportunity.Description")
        await world.sync()

        world.org.unlisted = set()
        text = await world.text(DEAL, world.another_process())

        assert "Big deal" in text
        assert "discount" not in text


class TestWhatIndexingReadOutOfAText:
    """Topics, names and amounts are on the record, and stay there when its text only leaves search."""

    async def test_it_goes_with_the_text_and_what_salesforce_said_stays(self, world: _Indexed) -> None:
        await world.sync_and_index()
        graph, links = world.trash.graph, [*RECORD_ENRICHMENT_EDGE_COLLECTIONS, CollectionNames.ENTITY_RELATIONS.value]
        for record in (DEAL, CASE):
            key = world.trash.row(record)["_key"]
            for collection in links:
                graph.add_edge(collection, {
                    "_from": f"{CollectionNames.RECORDS.value}/{key}", "_to": f"{collection}/one", "origin": EntityOrigin.EXTRACTED.value})
            graph.collections.setdefault(VALUES_READ_OUT, {})[key] = [{"amount": 12}]
        read_out = {f"{collection}/one" for collection in links}

        def held(record: str) -> tuple[set[str], list[dict]]:
            key = world.trash.row(record)["_key"]
            to = {link["_to"] for collection in links for link in graph.edges[collection] if link["_from"].endswith(f"/{key}")}
            return to, graph.collections[VALUES_READ_OUT][key]

        (of_deal, _), of_case = held(DEAL), held(CASE)
        assert read_out < of_deal, "and the links Salesforce gave"
        world.org.hide("Opportunity.Description")
        world.org.refused = {"Opportunity": (503, "SERVER_UNAVAILABLE")}
        with pytest.raises(IncompleteSyncError):
            await world.connector.run_sync()

        assert held(DEAL) == (of_deal - read_out, []), "though no new text can be made"
        assert held(CASE) == of_case


def _hideable() -> list[tuple[str, str]]:
    """Per object, each field a record of it holds that Salesforce can hide, under the name of its right."""
    found: list[tuple[str, str]] = []
    for sobject in ("Product2", "Opportunity", "OpportunityLineItem", "Case", "Task"):
        names = {name.lower(): f"{sobject}.{name}" for name in FIELDS[sobject]}
        found += [(sobject, LENT.get(item) or names[item]) for item in sorted(DROPPABLE[sobject]) if item in LENT or "." not in item]
    return found


class TestStoredValues:
    """A value is emptied as if the record had been written without it."""

    RECORD = {"Product2": PRODUCT, "Opportunity": DEAL, "OpportunityLineItem": DEAL, "Case": CASE, "Task": TASK}

    @staticmethod
    def full() -> _Indexed:
        """Every field of every kind has a value."""
        world = _Indexed()
        rows = world.org.rows
        rows["Product2"][PRODUCT].update(Family="Pumps")
        rows["Opportunity"][DEAL].update(Type="New Business", IsWon=True, IsClosed=True, CreatedById=BO, LastModifiedById=BO)
        rows["Case"][CASE].update(Type="Problem", IsClosed=True, Status="Handed over",
                                  ClosedDate="2024-06-02T09:00:00.000+0000", LastModifiedById=BO)
        rows["Task"][TASK].update(Priority="High", ActivityDate="2024-06-01", TaskSubtype="Email", Status="Completed",
                                  LastModifiedById=BO)
        return world

    def held(self, world: _Indexed, sobject: str) -> dict[str, Any]:
        """The values of the record's kind, and what its links say. Not when or under which id it was written."""
        record = self.RECORD[sobject]
        kinds = (CollectionNames.DEALS, CollectionNames.TICKETS, CollectionNames.PRODUCTS)
        key = world.trash.row(record)["_key"]
        [own] = [row for kind in kinds if (row := world.trash.graph.collections.get(kind.value, {}).get(key))]
        held = {name: value for name, value in own.items() if value not in (None, "") and name not in ("_key", "id")}
        said = ("relationshipType", "edgeType", "stage", "quantities", "unitPrices", "totalPrices")
        held["links"] = sorted(str({name: link.get(name) for name in said}) for link in world.links(record))
        return held

    @pytest.mark.parametrize(("sobject", "field"), _hideable())
    async def test_what_is_emptied_is_what_a_record_written_without_the_field_lacks(
        self, world: _Indexed, monkeypatch: pytest.MonkeyPatch, sobject: str, field: str,
    ) -> None:
        owner, _, name = field.partition(".")
        monkeypatch.setitem(FIELDS[owner], name, (FIELDS[owner][name][0], True))      # some can be hidden only in theory
        never, later = self.full(), self.full()
        never.org.hide(field)
        await never.sync()
        await later.sync()
        before = self.held(later, sobject)

        later.org.hide(field)
        later.org.refused = {sobject: (503, "SERVER_UNAVAILABLE")}
        with pytest.raises(IncompleteSyncError):
            await later.connector.run_sync()

        now, without = self.held(later, sobject), self.held(never, sobject)
        if field.endswith((".Description", ".Subject")) or (sobject, field) == ("Opportunity", "User.Name"):
            assert now == before, "only the text and the name say these"
        else:
            assert before != without, "the field is somewhere"
        if sobject == "OpportunityLineItem":
            assert later.line_items() == [], "a link holds all three, and comes back without this one"
        elif field == "Opportunity.StageName":
            assert "Open" not in later.kept(DEAL)
        else:
            if field == "Case.Status":
                assert without.pop("stateCategory") == "done", "another field says it too, and it waits for that one"
            assert now == without

    @pytest.mark.parametrize(("field", "record", "words"), [("Case.Subject", CASE, "Leaking"), ("Task.Subject", TASK, "lawsuit")])
    async def test_a_name_that_was_the_field_goes_from_the_store_and_from_the_search_by_title(
        self, world: _Indexed, field: str, record: str, words: str,
    ) -> None:
        await world.sync_and_index()
        titles = world.trash.processor._publish_record_titles
        titles.reset_mock()
        world.org.hide(field)
        world.org.refused = {field.partition(".")[0]: (503, "SERVER_UNAVAILABLE")}

        with pytest.raises(IncompleteSyncError):
            await world.connector.run_sync()

        assert words not in world.kept(record)
        assert record in world.trash.row(record)["recordName"]
        published = {r.external_record_id: r.record_name for call in titles.await_args_list for r in call.args[0]}
        assert published[record] == world.trash.row(record)["recordName"]

    @pytest.mark.parametrize(("field", "record", "words"), [("Case.Subject", CASE, "Leaking"), ("Task.Subject", TASK, "lawsuit")])
    async def test_a_text_made_while_the_store_still_has_the_name_does_not_say_it(
        self, world: _Indexed, monkeypatch: pytest.MonkeyPatch, field: str, record: str, words: str,
    ) -> None:
        """Indexing can take up a record it was sent before, as soon as the last text is out."""
        await world.sync_and_index()
        made: list[str] = []
        drop = world.trash.processor.drop_indexed_copies

        async def then_index(records: list[Record], connector_id: str) -> None:
            await drop(records, connector_id)
            if record in [r.external_record_id for r in records]:
                assert words in world.trash.row(record)["recordName"]
                made.append(await world.said(record))

        monkeypatch.setattr(world.trash.processor, "drop_indexed_copies", then_index)
        world.org.hide(field)
        await world.sync()

        [text] = made
        assert words not in text

    async def test_a_name_that_says_something_else_stays(self, world: _Indexed) -> None:
        await world.sync_and_index()
        world.org.hide("Opportunity.Amount")
        world.org.hide("Case.Description")

        await world.sync()

        assert (world.trash.row(DEAL)["recordName"], world.trash.row(CASE)["recordName"]) == ("Big deal", "Leaking pump")


class TestATaskNoStepReadsAnyMore:
    """Its step leaves it out, and it stays as it was last stored."""

    @staticmethod
    def move(world: _Indexed, record: str, kind: str) -> None:
        world.org.edit("Task", TASK, WhatId=record, What={"Type": kind}, LastModifiedDate=world.org.later())

    @pytest.mark.parametrize(("record", "kind"), [
        ("701000000000001AAA", "Campaign"), ("800000000000001AAA", "Contract"), ("a01000000000001AAA", "Project__c"),
    ])
    async def test_one_that_was_moved_to_a_record_pipeshub_does_not_keep(self, world: _Indexed, record: str, kind: str) -> None:
        await world.sync_and_index()
        self.move(world, record, kind)
        await world.sync_and_index()
        before = world.trash.row(TASK) | {}
        assert "settle" in world.found(TASK)

        world.org.hide("Task.Description")
        await world.sync()
        assert world.found(TASK) == ""

        await world.index()
        assert "lawsuit" in world.found(TASK), "the rest of it is found again"
        assert "settle" not in world.found(TASK)
        after = world.trash.row(TASK)
        same = ("externalGroupId", "externalParentId", "recordName", "isDeleted")
        assert {name: after.get(name) for name in same} == {name: before.get(name) for name in same}
        for _ in range(3):
            await world.sync_and_index()
        assert "settle" not in world.found(TASK)

    async def test_it_gets_the_field_back(self, world: _Indexed) -> None:
        world.org.hide("Task.Description")
        await world.sync_and_index()
        self.move(world, "701000000000001AAA", "Campaign")
        await world.sync_and_index()

        world.org.show("Task.Description")
        await world.sync_and_index()

        assert "settle" in world.found(TASK)

    async def test_one_salesforce_archived(self, world: _Indexed) -> None:
        await world.sync_and_index()
        world.org.rows["Task"][TASK].update(IsArchived=True)

        world.org.hide("Task.Description")
        await world.sync_and_index()

        assert "lawsuit" in world.found(TASK)
        assert "settle" not in world.found(TASK)

    async def test_one_that_is_gone_in_salesforce_is_not_found_again(self, world: _Indexed) -> None:
        await world.sync_and_index()
        self.move(world, "701000000000001AAA", "Campaign")
        await world.sync_and_index()
        del world.org.rows["Task"][TASK]

        world.org.hide("Task.Description")
        await world.sync_and_index()

        assert world.found(TASK) == ""

    async def test_one_that_was_deleted_since_the_last_sync_is_not_written_again(self, world: _Indexed) -> None:
        await world.sync_and_index()
        self.move(world, "701000000000001AAA", "Campaign")
        await world.sync_and_index()
        world.settle()
        world.delete(TASK)

        world.org.hide("Task.Description")
        await world.sync()

        assert world.where(TASK) == [TRASH]
        assert TASK not in (*world.trash.written, *world.sent_again())

    async def test_no_stand_in_is_made_for_the_case_it_was_on(self, world: _Indexed) -> None:
        """The case is gone for good by now, and the deal the task is on is one the date filter leaves out."""
        await world.sync_and_index()
        gone, left_out = "500000000000099AAA", "006000000000077AAA"
        self.move(world, left_out, "Opportunity")
        world.trash.row(TASK)["externalParentId"] = gone

        world.org.hide("Task.Description")
        await world.sync_and_index()

        assert "lawsuit" in world.found(TASK)
        assert world.trash.row(gone) is None

    async def test_one_in_the_recycle_bin_gets_no_text(self, world: _Indexed) -> None:
        """It is asked for the way that finds archived ones, and this way finds deleted ones too."""
        await world.sync()
        world.org.delete(TASK)

        with pytest.raises(HTTPException) as gone:
            await world.said(TASK)

        assert gone.value.status_code == 404


class TestRecordsChosenByHand:
    """No save sends these to be indexed: somebody asked for each."""

    async def test_those_that_were_chosen_are_indexed_again_and_no_others(self, world: _Indexed) -> None:
        world.choose_by_hand()
        await world.sync()
        assert world.trash.events == []
        for record in (DEAL, TASK):
            world._texts[record] = await world.said(record)
            world.trash.row(record).update(indexingStatus=COMPLETED, **indexed_copy_fields(COMPLETED))
        world.trash.row(TASK).update(indexingStatus=OFF)      # it changed since, and its last text is still found

        for field in ("Opportunity.Description", "Task.Description", "Case.Description"):
            world.org.hide(field)
        await world.sync()
        assert (world.found(DEAL), world.found(TASK)) == ("", "")
        await world.index()

        assert "lawsuit" in world.found(DEAL)
        assert "discount" not in world.found(DEAL)
        assert "lawsuit" in world.found(TASK)
        assert "settle" not in world.found(TASK)
        assert world.found(CASE) == "", "nobody asked for it"
        assert world.trash.row(CASE)["indexingStatus"] == OFF

    async def test_one_that_could_not_be_sent_is_sent_by_the_next_sync(self, world: _Indexed, monkeypatch: pytest.MonkeyPatch) -> None:
        """It was switched off since it was chosen. Without its last text it would look like one nobody chose."""
        world.choose_by_hand()
        await world.sync()
        world._texts[TASK] = await world.said(TASK)
        world.trash.row(TASK).update(**indexed_copy_fields(COMPLETED), indexingStatus=OFF)
        assert "settle" in world.found(TASK)
        world.org.hide("Task.Description")
        with monkeypatch.context() as broken:
            broken.setattr(world.trash.processor, "reindex_existing_records", AsyncMock(side_effect=ConnectionError("the broker is away")))
            with pytest.raises(ConnectionError):
                await world.connector.run_sync()
        assert world.found(TASK) == ""

        await world.sync_and_index()

        assert "lawsuit" in world.found(TASK)
        assert "settle" not in world.found(TASK)

    async def test_a_task_no_step_reads_any_more_is_not_indexed_for_it(self, world: _Indexed) -> None:
        world.choose_by_hand()
        await world.sync()
        TestATaskNoStepReadsAnyMore.move(world, "701000000000001AAA", "Campaign")

        world.org.hide("Task.Description")
        await world.sync()

        assert world.trash.events == []
        assert world.trash.row(TASK)["indexingStatus"] == OFF


class TestARecordInTheTrash:
    @pytest.mark.parametrize("state", [
        "indexed by every sync", "chosen by hand", "left by an earlier version", "while Salesforce gives no deals",
    ])
    async def test_its_last_text_goes_and_no_other_is_made_until_it_is_back(self, world: _Indexed, state: str) -> None:
        await world.sync_and_index()
        world.delete(DEAL)
        await world.sync()
        assert world.where(DEAL) == [TRASH]
        assert world.found(DEAL), "what would be there again"
        if state == "chosen by hand":
            world.choose_by_hand()

        world.org.hide("Opportunity.Description")
        if state == "left by an earlier version":
            await world.sync()
            world.trash.row(DEAL).update(lastIndexTimestamp=1_700_000_000_000)
            TestAfterAnEarlierVersion.update(world)
        if state == "while Salesforce gives no deals":
            world.org.refused = {"Opportunity": (503, "SERVER_UNAVAILABLE")}
            with pytest.raises(IncompleteSyncError):
                await world.connector.run_sync()
            assert world.sent_again() == [QUIET_DEAL]
        else:
            await world.sync()

        assert world.found(DEAL) == ""
        assert world.trash.row(DEAL)["_key"] not in [key for key, _ in world.trash.events]


class TestAfterAnEarlierVersion:
    """The first sync after the update finds the notes and the texts of the version before."""

    @staticmethod
    def update(world: _Indexed) -> None:
        """As the version before left the store, a day ago."""
        points = world.trash.graph.sync_points
        for key in [key for key in points if key.endswith(("_texts", "/discussions"))]:
            del points[key]
        note = world.point(HIDDEN_FIELDS_SYNC_POINT_KEY)
        for name in [name for name in note if name.endswith(("LeftOutEverywhere", "LookedUp"))]:
            del note[name]
        world.settle()
        note["updatedAtTimestamp"] = get_epoch_timestamp_in_ms() - 24 * 3600 * 1000
        world.connector._noted_before = None      # the service was started anew

    @pytest.fixture
    async def updated(self, world: _Indexed) -> _Indexed:
        world.org.hide("Opportunity.Description")
        world.org.hide("Case.Subject")
        world.org.rows["Case"][CASE]["CaseNumber"] = "CS-0012"      # as the org wants it
        await world.sync_and_index()
        self.update(world)
        return world

    async def test_where_nothing_is_hidden_nothing_is_read_again(self, world: _Indexed) -> None:
        await world.sync_and_index()
        self.update(world)
        texts = {record: world.found(record) for record in (DEAL, CASE, TASK, PRODUCT)}
        assert all(texts.values())

        await world.sync()

        assert {record: world.found(record) for record in texts} == texts
        assert (world.trash.written, world.trash.events, world.problems()) == ([], [], [])

    @pytest.mark.parametrize("minutes", [-60, 5, None], ids=["an hour before", "begun before", "nobody knows when"])
    async def test_only_a_text_from_before_the_field_was_hidden_goes(self, updated: _Indexed, minutes: int | None) -> None:
        """The deal's: it waits since, or has failed. It may have been read before, and finished a little later."""
        noted = updated.point(HIDDEN_FIELDS_SYNC_POINT_KEY)["updatedAtTimestamp"]
        finished = None if minutes is None else noted + minutes * 60_000
        updated._texts[DEAL] = "The board wants a discount"
        updated.trash.row(DEAL).update(indexingStatus=ProgressStatus.FAILED.value, lastIndexTimestamp=finished)
        case = updated.found(CASE)
        assert case

        await updated.sync()
        assert updated.found(DEAL) == ""
        assert updated.found(CASE) == case, "made after"
        await updated.index()

        assert "lawsuit" in updated.found(DEAL)
        assert "discount" not in updated.found(DEAL)

    async def test_every_text_goes_while_only_the_creator_of_the_connector_reads_it(self, updated: _Indexed) -> None:
        """One made without a licence says every field, and that version did not take its note back then."""
        updated.limit = "CREATOR"
        updated._texts[DEAL] = "The board wants a discount"
        assert updated.trash.row(DEAL)["lastIndexTimestamp"] > updated.point(HIDDEN_FIELDS_SYNC_POINT_KEY)["updatedAtTimestamp"]

        await updated.sync()
        assert updated.found(DEAL) == ""
        await updated.index()

        assert "lawsuit" in updated.found(DEAL)
        assert "discount" not in updated.found(DEAL)

    async def test_so_does_one_that_was_opened_nobody_knows_when(self, updated: _Indexed) -> None:
        updated.trash.row(DEAL).update(STATES["only opened"])
        assert updated.found(DEAL)

        await updated.sync()

        assert updated.found(DEAL) == ""

    @staticmethod
    def describes_deals_only_after(world: _Indexed, kind: str) -> None:
        """Salesforce does so once the sync has read the records of that kind."""
        world.org.undescribed = {"Opportunity"}
        world.connector._describes = {}
        world.org.right_after[kind] = world.org.undescribed.clear

    async def test_a_kind_salesforce_describes_only_later_in_the_sync_loses_no_more(self, updated: _Indexed) -> None:
        """What the sync notes of the other kinds meanwhile says nothing about its texts."""
        self.describes_deals_only_after(updated, "Product2")
        deal = updated.found(DEAL)
        assert deal

        await updated.sync()

        assert updated.point(HIDDEN_FIELDS_SYNC_POINT_KEY)["OpportunityLeftOutEverywhere"], "it was looked at"
        assert updated.found(DEAL) == deal

    async def test_nor_one_that_it_describes_only_after_its_step(self, updated: _Indexed) -> None:
        self.describes_deals_only_after(updated, "Task")
        deal = updated.found(DEAL)
        assert deal

        with pytest.raises(IncompleteSyncError, match="Opportunity"):
            await updated.connector.run_sync()

        assert updated.point(HIDDEN_FIELDS_SYNC_POINT_KEY)["OpportunityLeftOutEverywhere"], "it was looked at"
        assert updated.found(DEAL) == deal

    async def test_a_text_asked_for_before_the_first_sync_leaves_out_internal_posts_too(self, world: _Indexed) -> None:
        """The note of the version before does not name them."""
        await world.connect(GUS, "PowerPartner")
        world.org.comment(CASE, "He never pays", public=False)
        world.org.hide("Case.Subject")
        await world.sync()
        self.update(world)
        world.point(HIDDEN_FIELDS_SYNC_POINT_KEY)["Case"] = ["case.subject"]

        text = await world.said(CASE)

        assert "Serial number" in text
        assert not [words for words in ("He never pays", "Leaking") if words in text]

    async def test_many_such_texts_are_made_again_with_a_few_queries(self, world: _Indexed) -> None:
        deals = [f"006{number:012}AAA" for number in range(100, 130)]
        for deal in deals:
            world.org.add("Opportunity", deal, Name=f"Deal {deal}", StageName="Open")
            world.org.post(deal, f"A word on {deal}")
        world.org.hide("Opportunity.Description")
        await world.sync()
        for deal in deals:
            await world.text(deal)
        self.update(world)

        await world.sync()
        assert {world.trash.row(deal)["_key"] for deal in deals} <= {key for key, _ in world.trash.events}
        world.org.asked.clear()
        for deal in deals:
            assert f"A word on {deal}" in await world.said(deal)

        assert len(world.queries_for_what_was_said()) <= 5

    async def test_a_field_that_comes_after_it_is_in_no_text(self, world: _Indexed) -> None:
        """The first sync notes which ones there are, also of a kind that version had noted hidden fields of."""
        world.org.unlisted = {"Opportunity.NextStep"}
        for field in ("Opportunity.NextStep", "Opportunity.Description"):
            world.org.hide(field)
        await world.sync_and_index()
        self.update(world)
        await world.sync()
        text = world.found(DEAL)
        assert text

        world.org.unlisted = set()
        await world.sync()

        assert (world.found(DEAL), world.sent_again()) == (text, [])

    async def test_that_is_looked_at_once(self, updated: _Indexed) -> None:
        await updated.sync_and_index()
        updated.trash.row(DEAL).update(lastIndexTimestamp=1_700_000_000_000)
        text = updated.found(DEAL)

        await updated.sync()

        assert updated.found(DEAL) == text

    @pytest.mark.parametrize("later", [False, True], ids=["at the start", "with the deals"])
    async def test_what_people_answered_to_a_call_whose_words_are_hidden_goes(self, world: _Indexed, *, later: bool) -> None:
        """Whatever the note of the version before says of them."""
        world.org.add("Task", CALL, Subject="Call with Bo", Description="He is cross", Status="Completed", TaskSubtype="Call",
                      WhatId=DEAL, What={"Type": "Opportunity"})
        world.org.reply(world.org.post(CALL, kind="CallLogPost"), "No wonder")
        world.org.hide("Task.Description")
        await world.sync_and_index()
        world._texts[DEAL] += "No wonder"
        self.update(world)
        if later:
            self.describes_deals_only_after(world, "Product2")

        await world.sync()
        assert world.found(DEAL) == ""
        await world.index()

        assert "discount" in world.found(DEAL)
        assert "No wonder" not in world.found(DEAL)

    async def test_what_a_line_item_holds_goes_from_the_store(self, world: _Indexed) -> None:
        """Also while Salesforce gives no line items."""
        await world.sync_and_index()
        links = [dict(link) for link in world.line_items()]
        world.org.hide("OpportunityLineItem.Quantity")
        await world.sync_and_index()
        world.line_items()[:] = links
        self.update(world)
        world.org.refused = {"OpportunityLineItem": (503, "SERVER_UNAVAILABLE")}

        with pytest.raises(IncompleteSyncError):
            await world.connector.run_sync()
        assert world.line_items() == []

        world.org.refused = {}
        await world.sync()
        [line] = world.line_items()
        assert "quantities" not in line
        assert line["totalPrices"] == [51.0]

    async def test_a_record_that_version_never_wrote_again_is_known_by_its_name(self, world: _Indexed) -> None:
        """A task that was moved to a campaign. Without its subject, also a later text said the name it was stored with."""
        await world.sync_and_index()
        TestATaskNoStepReadsAnyMore.move(world, "701000000000001AAA", "Campaign")
        world.org.hide("Task.Subject")
        await world.sync_and_index()
        world.trash.row(TASK)["recordName"] = world._texts[TASK] = "Call about the lawsuit"
        self.update(world)

        await world.sync()
        assert world.found(TASK) == ""
        assert "lawsuit" not in world.kept(TASK)
        await world.index()

        assert "settle" in world.found(TASK)
        assert "lawsuit" not in world.found(TASK)


@pytest.mark.parametrize("field", ["hidden before", "new since"])
async def test_a_text_made_without_a_licence_goes_when_there_is_one_again(world: _Indexed, field: str) -> None:
    """Without one the connector's owner is the only reader, and gets what their sign-in sees."""
    world.org.hide("Opportunity.Description")
    if field == "new since":
        world.org.unlisted = {"Opportunity.Description"}
    await world.sync_and_index()
    assert "discount" not in world.found(DEAL)
    world.org.unlisted = set()
    skips = world.trash.processor.skips_permission_writes
    world.trash.processor.skips_permission_writes = AsyncMock(return_value=True)
    world.org.edit("Opportunity", DEAL, Amount=60000.0, LastModifiedDate=world.org.later())
    await world.sync_and_index()
    assert "discount" in world.found(DEAL)

    world.trash.processor.skips_permission_writes = skips
    await world.sync()

    assert world.found(DEAL) == ""


@pytest.mark.parametrize(("field", "record", "name"), [
    ("Product2.ProductCode", PRODUCT, "productCode"), ("Opportunity.Amount", DEAL, "amount"),
    ("Case.Priority", CASE, "priority"), ("Task.Status", TASK, "status"),
], ids=["product", "deal", "case", "task"])
async def test_what_is_owed_when_the_licence_ends_comes_back(world: _Indexed, field: str, record: str, name: str) -> None:
    """And the service was started again, so nothing is known about the fields."""
    await world.sync_and_index()
    value = world.stored(record)[name]
    assert value
    world.org.hide(field)
    world.org.refused = {field.partition(".")[0]: (503, "SERVER_UNAVAILABLE")}
    with pytest.raises(IncompleteSyncError):
        await world.connector.run_sync()
    assert world.stored(record).get(name) is None
    world.org.refused = {}
    world.connector._describes, world.connector._field_security = {}, None
    world.trash.processor.skips_permission_writes = AsyncMock(return_value=True)

    await world.sync()

    assert world.stored(record)[name] == value


async def test_a_full_sync_without_a_licence_brings_back_what_was_left_out(world: _Indexed) -> None:
    """The connector's owner is the only reader from then on, and nobody is asked about the fields any more."""
    world.org.hide("Opportunity.Description")
    await world.sync_and_index()
    world.settle()
    world.trash.processor.skips_permission_writes = AsyncMock(return_value=True)
    await world.sync()
    assert "discount" not in world.found(DEAL)

    await world.full_sync()
    assert world.sent_again() == sorted([DEAL, QUIET_DEAL])
    await world.index()
    assert "discount" in world.found(DEAL)
    world.settle()

    await world.full_sync()
    assert world.sent_again() == [], "once"


async def test_one_shown_again_while_there_was_no_licence_comes_back_when_there_is_one(world: _Indexed) -> None:
    """A sync in between asked nobody. The records it did not write still lack the field."""
    world.org.hide("Opportunity.Description")
    await world.sync_and_index()
    skips = world.trash.processor.skips_permission_writes
    world.trash.processor.skips_permission_writes = AsyncMock(return_value=True)
    await world.sync_and_index()
    world.org.show("Opportunity.Description")
    assert "discount" not in world.found(DEAL)

    world.trash.processor.skips_permission_writes = skips
    await world.sync_and_index()

    assert "discount" in world.found(DEAL)


async def test_a_full_sync_knows_what_was_left_out_before(world: _Indexed) -> None:
    """It clears the checkpoints, and no text goes for that."""
    world.org.hide("Opportunity.Description")
    await world.sync_and_index()
    world.settle()
    text = world.found(DEAL)

    await world.full_sync()

    assert world.found(DEAL) == text
    assert not [line for line in world.problems() if "indexed again" in line]


class TestWhenAnOutsiderJoins:
    """A partner or customer gets to read here. Nothing changes about a deal, a case or what was said about them."""

    @pytest.fixture
    async def spoken(self, world: _Indexed) -> _Indexed:
        """Every text was made while only employees could read it."""
        _speak_internally_too(world.org)
        await world.connect(BO, "Standard")
        await world.connect(GUS, "PowerPartner", account=False)
        await world.sync_and_index()
        for record in (DEAL, CASE):      # the same was posted on both
            assert _says(world.found(record), (*INTERNAL[DEAL], *FOR_ALL[DEAL])) == {True}
        world.settle()
        return world

    async def _with_an_account(self, world: _Indexed) -> None:
        world.trash.add_user(f"{GUS}@example.com")

    async def _as_a_new_user(self, world: _Indexed) -> None:
        """The sync that links them is the one that has to know."""
        world.links_in_its_user_step(f"{GUS[:14]}4AAA", "CspLitePortal")

    @pytest.mark.parametrize("join", [_with_an_account, _as_a_new_user], ids=["gets an account", "is new in Salesforce"])
    async def test_what_is_internal_is_gone_from_the_end_of_that_sync_on(
        self, spoken: _Indexed, join: Callable[[TestWhenAnOutsiderJoins, _Indexed], Awaitable[None]],
    ) -> None:
        await join(self, spoken)
        await spoken.sync()

        assert (spoken.found(DEAL), spoken.found(CASE)) == ("", ""), "before any new text is made"
        await spoken.index()
        for record in (DEAL, CASE):
            assert _says(spoken.found(record), INTERNAL[record]) == {False}
            assert _says(spoken.found(record), FOR_ALL[record]) == {True}

    @pytest.mark.parametrize("join", [_with_an_account, _as_a_new_user], ids=["gets an account", "is new in Salesforce"])
    async def test_also_when_that_sync_ends_before_the_deals(
        self, spoken: _Indexed, join: Callable[[TestWhenAnOutsiderJoins, _Indexed], Awaitable[None]],
    ) -> None:
        """The day's requests are used up."""
        await join(self, spoken)
        spoken.org.refused = {"Product2": (403, "REQUEST_LIMIT_EXCEEDED")}

        with pytest.raises(HTTPException):
            await spoken.connector.run_sync()

        assert (spoken.found(DEAL), spoken.found(CASE)) == ("", "")

    async def test_also_when_nobody_can_be_asked_about_a_new_user_any_more_by_then(self, spoken: _Indexed) -> None:
        """The day's requests end with the products. Who the new user is was asked right after they were linked."""
        await self._as_a_new_user(spoken)
        used_up = dict.fromkeys(("User", "Opportunity", "Case", "Task"), (403, "REQUEST_LIMIT_EXCEEDED"))
        spoken.org.right_after["Product2"] = lambda: spoken.org.refused.update(used_up)

        with pytest.raises(HTTPException):
            await spoken.connector.run_sync()

        assert (spoken.found(DEAL), spoken.found(CASE)) == ("", "")

    @pytest.mark.parametrize("ends", ["switched off", "frozen"])
    async def test_also_when_an_employee_stays_as_a_partner_only(self, spoken: _Indexed, ends: str) -> None:
        """Salesforce has two users with one address. The employee's ends, and the connector stays linked to that one,
        because the other can still sign in: whoever has the address reads here what the partner user may."""
        spoken.add_user_with_the_address_of(BO, "PowerPartner")
        await spoken.sync()
        assert _says(spoken.found(DEAL), INTERNAL[DEAL]) == {True}, "an employee still"
        if ends == "frozen":
            await spoken.freeze(BO)
        else:
            spoken.switch_off(BO)
            spoken.connector._sync_user_list.side_effect = None
        await spoken.sync()

        assert (spoken.found(DEAL), spoken.found(CASE)) == ("", "")
        await spoken.index()
        for record in (DEAL, CASE):
            assert _says(spoken.found(record), INTERNAL[record]) == {False}
            assert _says(spoken.found(record), FOR_ALL[record]) == {True}

    async def test_also_while_no_new_text_can_be_made(self, spoken: _Indexed) -> None:
        await self._with_an_account(spoken)
        spoken.org.refused = {"FeedItem": (503, "SERVER_UNAVAILABLE"), "CaseComment": (503, "SERVER_UNAVAILABLE")}

        for _ in range(2):
            with pytest.raises(IncompleteSyncError):
                await spoken.connector.run_sync()
            await spoken.index()
            assert (spoken.found(DEAL), spoken.found(CASE)) == ("", "")

    @pytest.mark.parametrize("leaves", ["closes the account", "is switched off in Salesforce"])
    async def test_it_is_back_when_the_last_one_leaves(self, spoken: _Indexed, leaves: str) -> None:
        other = f"{GUS[:14]}4AAA"
        await spoken.connect(other, "CspLitePortal")
        await self._with_an_account(spoken)
        await spoken.sync_and_index()
        spoken.settle()

        spoken.close_account(other)
        await spoken.sync()
        assert (spoken.sent_again(), _says(spoken.found(CASE), INTERNAL[CASE])) == ([], {False}), "one is still there"

        if leaves == "closes the account":
            spoken.close_account(GUS)
        else:
            spoken.switch_off(GUS)
        await spoken.sync()
        assert spoken.found(DEAL), "nothing in the text has to go meanwhile"
        await spoken.index()

        for record in (DEAL, CASE):
            assert _says(spoken.found(record), (*INTERNAL[record], *FOR_ALL[record])) == {True}

    async def test_one_who_is_switched_off_counts_until_the_connector_is_taken_from_them(self, spoken: _Indexed) -> None:
        """Their access here ends with their link to the connector, and the list that ends it can be refused."""
        await self._with_an_account(spoken)
        await spoken.sync_and_index()
        spoken.settle()

        spoken.switch_off(GUS)
        spoken.connector._sync_user_list.side_effect = None
        await spoken.sync()

        assert (spoken.sent_again(), _says(spoken.found(CASE), INTERNAL[CASE])) == ([], {False})

    async def test_an_employee_who_leaves_takes_no_text_along(self, spoken: _Indexed) -> None:
        spoken.org.user_types[BO] = "CsnOnly"      # has only Chatter from now on
        spoken.switch_off(BO)

        await spoken.sync()

        assert (spoken.trash.written, spoken.sent_again()) == ([], [])
        for record in (DEAL, CASE):
            assert _says(spoken.found(record), (*INTERNAL[DEAL], *FOR_ALL[DEAL])) == {True}


class TestWhenTaskTextsAreLeftOut:
    """Of deals and cases, for any reason: ``_field_rights`` names ``task.subject`` and ``task.description`` for them."""

    @pytest.fixture
    async def called(self, world: _Indexed) -> _Indexed:
        """A deal and a case with a logged call each, for a connected user who needs Chatter for what was said."""
        world.org.lists_posts = False
        for number, record in enumerate((DEAL, CASE)):
            call = f"{CALL[:14]}{5 + number}AAA"
            world.org.add("Task", call, Subject="Call with Bo", Description="He is cross", Status="Completed", TaskSubtype="Call",
                          WhatId=record, What={"Type": "Opportunity" if record == DEAL else "Case"})
            world.org.reply(world.org.post(call, kind="CallLogPost"), "No wonder")
        await world.sync_and_index()
        return world

    @staticmethod
    def leave_out(world: _Indexed) -> None:
        rights = world.connector._field_rights

        async def with_task_texts(api_version: str, sobject: str, **how: bool) -> tuple[frozenset[str], frozenset[str]]:
            asked, hidden = await rights(api_version, sobject, **how)
            left_out = frozenset({"task.subject", "task.description"}) if sobject in ("Opportunity", "Case") else frozenset()
            return asked, hidden | left_out

        world.connector._field_rights = with_task_texts

    @pytest.mark.parametrize("record", [DEAL, CASE])
    async def test_the_last_text_goes_though_chatter_gives_no_new_one(self, called: _Indexed, record: str) -> None:
        """No field is hidden from anybody, and Chatter's hourly limit is used up."""
        says = ("Call with Bo", "He is cross", "No wonder")
        assert not [words for words in says if words not in called.found(record)]
        called.org.feed_answer = (503, "REQUEST_LIMIT_EXCEEDED")
        fields = [q for q in called.org.asked if " FROM FieldPermissions " in q]

        self.leave_out(called)
        await called.sync_and_index()
        assert called.found(record) == ""
        await called.sync_and_index()
        assert called.found(record) == "", "nor after the next sync"

        called.org.feed_answer = None
        await called.index()
        assert called.found(record), "the hour is over"
        assert not [words for words in says if words in called.found(record)]
        assert fields, "the rights themselves were asked for, and show everything"

    @pytest.mark.parametrize("found_out", ["at once", "in a later step"])
    async def test_also_in_a_sync_that_ends_before_the_deals(self, called: _Indexed, found_out: str) -> None:
        """Those texts are made again all the same, and the admins hear why search does not find them meanwhile."""
        if found_out == "at once":
            self.leave_out(called)
        else:
            called.connector._sync_roles.side_effect = lambda *_: self.leave_out(called)
        called.settle()
        called.org.refused = {"Product2": (403, "REQUEST_LIMIT_EXCEEDED")}

        with pytest.raises(HTTPException):
            await called.connector.run_sync()

        assert (called.found(DEAL), called.found(CASE)) == ("", "")
        assert called.sent_again() == sorted([DEAL, QUIET_DEAL, CASE, QUIET_CASE])
        told = [call.args[0].message for call in called.connector._notify.await_args_list]
        assert len([message for message in told if "Search does not find them until that is done" in message]) == 1
        await called.index()
        for record in (DEAL, CASE):
            assert called.found(record), "its new text is found"
            assert not [words for words in ("Call with Bo", "He is cross", "No wonder") if words in called.found(record)]

    async def test_a_sync_that_only_misses_the_deals_sends_them_too(self, called: _Indexed) -> None:
        called.settle()
        self.leave_out(called)
        called.org.refused = {"Opportunity": (503, "SERVER_UNAVAILABLE")}

        with pytest.raises(IncompleteSyncError):
            await called.connector.run_sync()

        assert (called.found(DEAL), called.found(CASE)) == ("", "")
        assert called.sent_again() == sorted([DEAL, QUIET_DEAL, CASE, QUIET_CASE]), "each once"
        called.org.refused = {}
        await called.index()
        assert called.found(DEAL)
        assert "He is cross" not in called.found(DEAL)

    @pytest.mark.parametrize("record", [DEAL, CASE])
    async def test_they_come_back(self, called: _Indexed, record: str) -> None:
        rights = called.connector._field_rights
        self.leave_out(called)
        await called.sync_and_index()
        assert "He is cross" not in called.found(record)

        called.connector._field_rights = rights
        await called.sync_and_index()

        assert "He is cross" in called.found(record)
        assert "No wonder" in called.found(record)
