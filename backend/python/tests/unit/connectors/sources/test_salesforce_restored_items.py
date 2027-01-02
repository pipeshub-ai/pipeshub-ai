"""A file restored from Salesforce's recycle bin comes back from our trash, and so do the files of a restored record.

The deal, task and file steps, the deletion step and the entities processor are real. Salesforce is an in-memory org
that answers their SOQL, and our store keeps what a sync deletes in the trash (``tests/support/trash_store.py``).
"""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock
from urllib.parse import unquote

import pytest

from app.connectors.sources.salesforce.connector import SalesforceConnector
from app.sources.client.salesforce.salesforce import SalesforceResponse
from tests.support.trash_store import LIVE, TRASH, RestoredItemContract, TrashWorld

if TYPE_CHECKING:
    from collections.abc import Iterator

DEAL, TASK = "006000000000001AAA", "00T000000000001AAA"
PLAN, NOTES, OFFER = "069000000000001AAA", "069000000000002AAA", "069000000000003AAA"      # the documents
EMAIL = "02s000000000001AAA"
OLD = "2024-05-01T10:00:00.000+0000"
_VALUE = r"'((?:[^'\\]|\\.)*)'"
_IN = re.compile(rf"(\w+) IN \(((?:{_VALUE},? ?)+)\)")
_FLAG = re.compile(r"\b(IsActive|IsFrozen) = true")
_SINCE = re.compile(r"(\w+) (>=?|<=?) (\d{4}-\d\d-\d\dT[\d:]+)Z")
CONNECTOR_ID = "salesforce-1"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000+0000")


class _Org:
    """Rows by object and id. A delete hides a row from every query but queryAll; an undelete brings it back and moves
    its SystemModstamp alone, as Salesforce does."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)

    def add(self, sobject: str, row_id: str, **fields: object) -> None:
        self.rows[sobject][row_id] = {
            "Id": row_id, "IsDeleted": False, "CreatedDate": OLD, "LastModifiedDate": OLD, "SystemModstamp": OLD, **fields,
        }

    def add_file(self, document: str, name: str, record: str, record_type: str) -> None:
        self.add("ContentDocument", document)
        extension = name.rpartition(".")[2]
        self.add("ContentVersion", f"068{document[3:]}", ContentDocumentId=document, Title=name, PathOnClient=name,
                 ContentSize=3, FileExtension=extension, FileType=extension.upper(), Checksum=f"md5-{name}")
        self.add("ContentDocumentLink", f"{document}-{record}", ContentDocumentId=document, LinkedEntityId=record,
                 LinkedEntity={"Type": record_type})

    def with_what_goes_with(self, record_id: str) -> Iterator[dict[str, Any]]:
        """The row, and those Salesforce deletes and undeletes with it: a deal's tasks, the versions of a document, and
        the links between files and records."""
        for rows in self.rows.values():
            for row in rows.values():
                if record_id in (row["Id"], row.get("WhatId"), row.get("ContentDocumentId"), row.get("LinkedEntityId")):
                    yield row

    def set_deleted(self, record_id: str, *, deleted: bool) -> None:
        for row in self.with_what_goes_with(record_id):
            row.update(IsDeleted=deleted, SystemModstamp=_now())

    # --- the REST calls ------------------------------------------------------------------------------------------

    def _matches(self, row: dict[str, Any], where: str) -> bool:
        if "(SELECT" in where:
            return False      # deals and cases by their Chatter posts: there are none
        if not all(row.get(flag, True) for flag in _FLAG.findall(where)):
            return False
        named = [(field, row.get(field) or "", values) for field, values, _last in _IN.findall(where)]
        return all(self._is_one_of(*one) for one in named) and all(
            {">=": row[field][:19] >= at, ">": row[field][:19] > at, "<=": row[field][:19] <= at, "<": row[field][:19] < at}[op]
            for field, op, at in _SINCE.findall(where)
        )

    @staticmethod
    def _is_one_of(field: str, value: str, values: str) -> bool:
        """An id has 15 or 18 characters. Any other text is compared whole, upper and lower case alike."""
        listed = [re.sub(r"\\(.)", r"\1", one) for one in re.findall(_VALUE, values)]
        if field.endswith("Id"):
            return value[:15] in {one[:15] for one in listed}
        return value.lower() in {one.lower() for one in listed}

    def _query(self, q: str, *, deleted: bool) -> SalesforceResponse:
        sobject = re.search(r" FROM (\w+)", q).group(1)
        where = q.partition(" WHERE ")[2].partition(" ORDER BY ")[0]
        if len(_IN.findall(where)) < where.count(" IN ('"):
            return SalesforceResponse(success=False, error="MALFORMED_QUERY", status_code=400)      # an unescaped quote
        deleted = deleted and "IsDeleted = false" not in where
        found = [dict(r) for r in self.rows[sobject].values() if (deleted or not r["IsDeleted"]) and self._matches(r, where)]
        return SalesforceResponse(success=True, data={"records": found, "done": True, "totalSize": len(found)})

    async def soql_query(self, api_version: str, q: str) -> SalesforceResponse:
        return self._query(q, deleted=False)

    async def soql_query_all(self, api_version: str, q: str) -> SalesforceResponse:
        return self._query(q, deleted=True)

    async def composite(self, version: str, data: dict[str, Any]) -> SalesforceResponse:
        answers = [(part, self._query(unquote(part["url"].partition("?q=")[2]), deleted="/queryAll/" in part["url"]))
                   for part in data["compositeRequest"]]
        return SalesforceResponse(success=True, data={"compositeResponse": [
            {"referenceId": part["referenceId"], "httpStatusCode": answer.status_code or 200, "body": answer.data}
            for part, answer in answers]})

    async def sobject_describe(self, api_version: str, sobject: str) -> SalesforceResponse:
        return SalesforceResponse(success=False, error="HTTP 404", status_code=404)      # every field is asked for

    async def s_object_get_deleted(self, sobject_api_name: str, version: str, start: str, end: str) -> SalesforceResponse:
        if sobject_api_name == "ContentDocument":
            return SalesforceResponse(success=False, error="INVALID_TYPE", status_code=400)      # not replicable
        gone = [{"id": r["Id"]} for r in self.rows[sobject_api_name].values() if r["IsDeleted"]]
        return SalesforceResponse(success=True, data={"deletedRecords": gone, "latestDateCovered": None}, status_code=200)


class _Salesforce:
    """A deal with a task, each with a file. ``item`` is the deal's: a file is stored once per record it is on."""

    item = f"{PLAN}-{DEAL}"
    task_file = f"{NOTES}-{TASK}"
    version_step = 0

    def __init__(self) -> None:
        self.org = _Org()
        self.org.add("Opportunity", DEAL, Name="Big deal", StageName="Open")
        self.org.add("Task", TASK, Subject="Call", Status="Open", WhatId=DEAL, What={"Type": "Opportunity"})
        self.org.add_file(PLAN, "plan.pdf", DEAL, "Opportunity")
        self.org.add_file(NOTES, "notes.pdf", TASK, "Task")
        self.trash = TrashWorld(CONNECTOR_ID)
        self.config: dict[str, Any] = {}
        config_service = AsyncMock()
        config_service.get_config.side_effect = AsyncMock(return_value=self.config)
        self.connector = SalesforceConnector(
            logger=logging.getLogger("test.salesforce"), data_entities_processor=self.trash.processor,
            data_store_provider=self.trash.provider, config_service=config_service, connector_id=CONNECTOR_ID,
        )
        self.connector.data_source = self.org
        self.connector.salesforce_instance_url = "https://acme.my.salesforce.com"
        self.connector._get_api_version = AsyncMock(return_value="59.0")
        self.connector._sync_accounts = AsyncMock(return_value=set())
        # Everybody may see every field; test_salesforce_field_security.py has the rights.
        self.connector._field_rights = AsyncMock(return_value=(frozenset(), frozenset()))
        for name in (
            "_reinitialize_token_if_needed", "_notify", "_sync_user_list", "_sync_roles", "_sync_user_groups",
            "_sync_contacts", "_sync_leads", "_sync_products", "_sync_sold_in_edges", "_sync_permissions_edges",
        ):
            setattr(self.connector, name, AsyncMock())

    async def sync(self) -> None:
        await self.connector.run_sync()
        assert self.connector.full_sync_coverage().complete

    async def full_sync(self) -> None:
        self.trash.graph.sync_points.clear()
        await self.sync()

    def delete(self, record_id: str = PLAN) -> None:
        self.org.set_deleted(record_id, deleted=True)

    def restore(self, record_id: str = PLAN) -> None:
        self.org.set_deleted(record_id, deleted=False)

    def where(self, *items: str) -> list[str | None]:
        return [self.trash.where(item) for item in items]


@pytest.fixture
def source() -> _Salesforce:
    return _Salesforce()


class TestSalesforceFiles(RestoredItemContract):
    async def test_a_full_sync_brings_it_back_too(self, source: _Salesforce) -> None:
        await self.deleted_at_the_source(source)

        source.restore()
        await source.full_sync()

        assert source.where(source.item) == [LIVE]
        assert source.trash.indexed_again(source.item)

    async def test_taken_off_its_deal_and_attached_again_it_comes_back(self, source: _Salesforce) -> None:
        """Attaching a file does not change the file itself."""
        await source.sync()
        link = source.org.rows["ContentDocumentLink"].pop(f"{PLAN}-{DEAL}")
        await source.sync()
        assert source.where(source.item) == [TRASH]

        source.org.rows["ContentDocumentLink"][link["Id"]] = link
        await source.sync()

        assert source.where(source.item) == [LIVE]

    async def test_a_restored_deal_brings_its_files_and_those_of_its_tasks(self, source: _Salesforce) -> None:
        await source.sync()
        source.delete(DEAL)
        source.org.set_deleted(f"{NOTES}-{TASK}", deleted=True)      # its task went with it, and that file's link
        await source.sync()
        everything = (DEAL, source.item, TASK, source.task_file)
        assert source.where(*everything) == [TRASH] * 4

        source.restore(DEAL)
        source.org.set_deleted(f"{NOTES}-{TASK}", deleted=False)
        await source.sync()

        assert source.where(*everything) == [LIVE] * 4

    async def test_a_restored_task_brings_the_files_of_its_email(self, source: _Salesforce) -> None:
        """An email is a task and an EmailMessage, and its files are on the latter: nothing about them changes."""
        source.org.add("EmailMessage", EMAIL, ActivityId=TASK)
        source.org.add_file(OFFER, "offer.pdf", EMAIL, "EmailMessage")
        await source.sync()
        offer = f"{OFFER}-{TASK}"
        assert source.where(TASK, offer) == [LIVE] * 2
        source.delete(TASK)
        await source.sync()
        assert source.where(TASK, offer) == [TRASH] * 2

        source.restore(TASK)
        await source.sync()

        assert source.where(TASK, offer) == [LIVE] * 2

    @pytest.mark.parametrize("record", [DEAL, TASK], ids=["deal", "task"])
    async def test_a_restored_record_does_not_return_with_its_old_grants(self, source: _Salesforce, record: str) -> None:
        """The access step grants it to its readers afterwards. When it cannot read who they are it leaves the stored
        grants alone; here it does nothing at all."""
        await source.sync()
        source.delete(DEAL)
        await source.sync()
        assert source.where(DEAL, TASK) == [TRASH] * 2
        source.trash.grant(record, self.REVOKED)

        source.restore(DEAL)
        await source.sync()

        assert source.where(DEAL, TASK) == [LIVE] * 2
        assert source.trash.readers(record) == set()

    async def test_what_a_filter_leaves_out_stays_with_its_files(self, source: _Salesforce) -> None:
        await source.sync()
        source.delete(DEAL)
        await source.sync()
        source.trash.settle()
        left_out = (DEAL, source.item, TASK)
        assert source.where(*left_out) == [TRASH] * 3
        start = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
        source.config["filters"] = {"sync": {"values": {
            "created": {"operator": "is_after", "type": "datetime", "value": {"start": start, "end": None}},
        }}}

        source.restore(DEAL)
        source.org.rows["ContentVersion"][f"068{PLAN[3:]}"]["SystemModstamp"] = _now()      # the file is read again
        await source.sync()

        assert source.where(*left_out) == [TRASH] * 3
        assert source.trash.events == []

    async def test_a_file_stamped_again_without_a_change_is_left_alone(self, source: _Salesforce) -> None:
        await source.sync()
        source.trash.settle()

        source.org.rows["ContentVersion"][f"068{PLAN[3:]}"]["SystemModstamp"] = _now()
        await source.sync()

        assert source.item not in source.trash.written
        assert source.trash.events == []
