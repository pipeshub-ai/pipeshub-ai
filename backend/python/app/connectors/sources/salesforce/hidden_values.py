"""Empties, in PipesHub's own store, what records hold of a field Salesforce now hides from somebody who can read them, and
what indexing read out of texts that said it.

The next write of a record leaves the value out (``soql_fields.without_hidden``). But it needs Salesforce to answer, and some
stored records no step writes again. So the value goes from the store first, and Salesforce is not asked.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from app.config.constants.arangodb import (
    RECORD_TYPE_COLLECTION_MAPPING,
    CollectionNames,
    EntityOrigin,
    EntityRelations,
)
from app.connectors.sources.salesforce.soql_fields import LIST_PRICE

if TYPE_CHECKING:
    from collections.abc import Collection

    from app.connectors.core.base.data_store.data_store import DataStoreProvider
    from app.models.entities import Record

_BATCH = 500
_READ_OUT_BATCH = 100      # several statements a record, in one transaction

# By object and selected field (``soql_fields.DROPPABLE``), the properties of the record's type document that hold it.
_TICKET = {
    "status": ("status", "stateCategory"), "isclosed": ("stateCategory",), "priority": ("priority",),
    "type": ("type",), "tasksubtype": ("type",), "activitydate": ("dueDateTimestamp",),
    "owner.name": ("assignee",), "owner.email": ("assigneeEmail",),
    "contact.name": ("reporterName",), "contact.email": ("reporterEmail",),
    "createdby.name": ("creatorName",), "createdby.email": ("creatorEmail",),
}
KEPT_IN: dict[str, dict[str, tuple[str, ...]]] = {
    "Product2": {
        "productcode": ("productCode",), "family": ("productFamily",), "isactive": ("isActive",), "stockkeepingunit": ("sku",),
        LIST_PRICE.lower(): ("listPrice",),
    },
    "Opportunity": {
        "amount": ("amount",), "expectedrevenue": ("expectedRevenue",), "closedate": ("expectedCloseDate", "closeDate"),
        "probability": ("conversionProbability",), "type": ("type",), "iswon": ("isWon",), "isclosed": ("isClosed",),
    },
    # A case's resolved date is kept only while it is closed, so it says what IsClosed says.
    "Case": {**_TICKET, "isclosed": ("stateCategory", "resolvedAtTimestamp"), "closeddate": ("resolvedAtTimestamp",)},
    "Task": _TICKET,
}
# The links to a deal that hold one, by edge collection, and those a case or task has to a person by their email.
_LINKS_TO_DEAL = {
    "Opportunity": {"stagename": CollectionNames.DEAL_INFO.value},
    "OpportunityLineItem": dict.fromkeys(("quantity", "unitprice", "totalprice"), CollectionNames.SOLD_IN.value),
}
_BY_EMAIL = {
    "owner.email": EntityRelations.ASSIGNED_TO.value, "contact.email": EntityRelations.REPORTED_BY.value,
    "createdby.email": EntityRelations.CREATED_BY.value,
}
_BY_ID = {"createdbyid": EntityRelations.CREATED_BY.value, "lastmodifiedbyid": EntityRelations.LAST_MODIFIED_BY.value}
_LINKS_TO_PEOPLE = {"Opportunity": _BY_ID, "Case": {**_BY_EMAIL, **_BY_ID}, "Task": {**_BY_EMAIL, **_BY_ID}}
_CASE_WITHOUT_SUBJECT = re.compile(r"Case \S*\d\S*")      # a number the org writes in its own way, as CS-0012


def named_by_subject(sobject: str, withheld: Collection[str], records: list[Record]) -> list[Record]:
    """Those of these stored records whose name is their subject, while that is ``withheld``. One without a subject is called
    by its number or its id."""
    if "subject" not in withheld:
        return []
    return [
        record for record in records if record.record_name != f"{sobject} {record.external_record_id}"
        and not (sobject == "Case" and _CASE_WITHOUT_SUBJECT.fullmatch(record.record_name))
    ]


async def drop_what_was_read_out(store: DataStoreProvider, records: list[Record]) -> None:
    """Remove what indexing read out of the texts of these records: topics, names, amounts. A copy that is only taken out of
    search leaves them on the record until the next text has been read."""
    for start in range(0, len(records), _READ_OUT_BATCH):
        async with store.transaction() as tx_store:
            await tx_store.drop_derived_data([record.id for record in records[start:start + _READ_OUT_BATCH]])


async def empty_hidden_values(
    store: DataStoreProvider, sobject: str, withheld: Collection[str], records: list[Record],
) -> list[Record]:
    """Empty what these stored records, all of one type, hold of the fields ``withheld`` of ``sobject``. To a full sync
    they still count as unseen. Returns those whose name was one of these fields, under the name they have now: their
    titles in search have to follow."""
    def held(table: dict[str, dict[str, str]]) -> list[str]:
        return sorted({place for field, place in table.get(sobject, {}).items() if field in withheld})

    emptied = {name: None for field, names in KEPT_IN.get(sobject, {}).items() if field in withheld for name in names}
    links, people = held(_LINKS_TO_DEAL), held(_LINKS_TO_PEOPLE)
    renamed: list[Record] = []
    for start in range(0, len(records), _BATCH):
        batch = records[start:start + _BATCH]
        named = [
            record.model_copy(update={"record_name": f"{sobject} {record.external_record_id}"})
            for record in named_by_subject(sobject, withheld, batch)
        ]
        async with store.transaction() as tx_store:
            if emptied:
                await tx_store.batch_update_nodes(
                    [{"id": record.id, **emptied} for record in batch],
                    RECORD_TYPE_COLLECTION_MAPPING[batch[0].record_type.value],
                )
            if named:
                await tx_store.batch_update_nodes(
                    [{"id": record.id, "recordName": record.record_name} for record in named],
                    CollectionNames.RECORDS.value,
                )
            for collection in links:
                for record in batch:
                    await tx_store.delete_edges_to(record.id, CollectionNames.RECORDS.value, collection)
            if people:
                await tx_store.replace_records_entity_relations(
                    {record.id: [] for record in batch}, [CollectionNames.USERS.value, CollectionNames.PEOPLE.value],
                    EntityOrigin.INFERRED.value, keep_edge_types=[kind.value for kind in EntityRelations if kind.value not in people],
                )
        renamed += named
    return renamed
