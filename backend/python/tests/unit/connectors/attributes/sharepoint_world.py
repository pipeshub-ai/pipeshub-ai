"""Two small SharePoint document libraries for the attribute adapter: their columns answers and the files' ``listItem``
fields, in the shapes of https://learn.microsoft.com/en-us/graph/api/resources/columndefinition and
https://learn.microsoft.com/en-us/graph/api/listitem-get.

What it holds on purpose: one column name in both libraries with other kinds, a renamed column (display name apart from
its name), a multi-choice column and a choice a file still holds after it left the column, a calculated column, empty
columns (left out of ``fields``), the columns SharePoint keeps itself (hidden, read-only, reserved names, the title),
person, lookup and several-line text columns, a column with no facet (a managed metadata one, as the columns answer gives
it), and a file whose delta item came without its fields.
"""

from __future__ import annotations

import copy
from typing import Any

from app.connectors.core.attributes.kit import field_ref
from app.connectors.sources.microsoft.common.column_attributes import (
    DRIVE_KEY,
    FIELDS_KEY,
    FILE_READER,
    column_items,
)

LIB_CONTRACTS = "b!contracts-drive-0001"
LIB_INVOICES = "b!invoices-drive-0002"


def _col(name: str, display: str | None = None, **facet: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"id": f"id-{name}", "name": name, "displayName": display or name, "hidden": False, "readOnly": False,
            "required": False, "indexed": False, **facet}


_CONTRACT_COLUMNS = [
    _col("Title", text={"allowMultipleLines": False}),
    _col("FileLeafRef", "Name", text={"allowMultipleLines": False}),
    _col("Created", readOnly=True, dateTime={"format": "dateTime"}),
    _col("Author", "Created By", readOnly=True, personOrGroup={"allowMultipleSelection": False}),
    _col("_UIVersionString", "Version", text={"allowMultipleLines": False}),
    _col("ComplianceFlags", hidden=True, text={"allowMultipleLines": False}),
    _col("Status", choice={"choices": ["Draft", "Signed", "Expired"], "displayAs": "dropDownMenu"}),
    _col("Regions", choice={"choices": ["EMEA", "AMER", "APAC"], "displayAs": "checkBoxes"}),
    _col("Value", "Contract value", currency={"locale": "en-us"}),
    _col("Renewal", boolean={}),
    _col("EndDate", "End date", dateTime={"format": "dateOnly", "displayAs": "default"}),
    _col("Vendor", text={"allowMultipleLines": False, "maxLength": 255}),
    _col("Notes", text={"allowMultipleLines": True}),
    _col("Reviewer", personOrGroup={"allowMultipleSelection": False, "chooseFromType": "peopleOnly"}),
    _col("Project", lookup={"listId": "list-projects", "columnName": "Title"}),
    _col("Margin", calculated={"outputType": "number", "formula": "=[Value]*0.1"}),
    # A managed metadata column: the columns answer carries no term facet.
    _col("Topic"),
]

_INVOICE_COLUMNS = [
    _col("Title", text={"allowMultipleLines": False}),
    # The same name as a choice in the other library.
    _col("Status", number={"decimalPlaces": "none"}),
    _col("Paid", boolean={}),
]

DEFINITIONS: list[dict[str, Any]] = [*column_items(LIB_CONTRACTS, _CONTRACT_COLUMNS),
                                     *column_items(LIB_INVOICES, _INVOICE_COLUMNS)]


def _file(drive_id: str, fields: dict[str, Any] | None) -> dict[str, Any]:
    return {DRIVE_KEY: drive_id, FIELDS_KEY: fields}


RECORDS: list[dict[str, Any]] = [
    _file(LIB_CONTRACTS, {
        "Title": "MSA", "FileLeafRef": "msa.docx", "Status": "Signed", "Regions": ["EMEA", "APAC"], "Value": 125000.5,
        "Renewal": True, "EndDate": "2027-03-31T07:00:00Z", "Vendor": "Northwind", "Notes": "long notes",
        "ReviewerLookupId": "12", "ProjectLookupId": "3", "Margin": 12500.05,
        "Topic": {"Label": "Legal", "TermGuid": "5b1f0000-0000-4000-8000-000000000001", "WssId": 4},
    }),
    # A choice removed from the column that the file still holds; every other column empty, so left out.
    _file(LIB_CONTRACTS, {"Status": "Archived", "FileLeafRef": "old.pdf"}),
    _file(LIB_INVOICES, {"Status": 3, "Paid": False}),
    # A delta item without its fields: every column of its library is unread.
    _file(LIB_INVOICES, None),
]


def ref(drive_id: str, name: str) -> str:
    return field_ref(drive_id, name)


ATTRIBUTE_IDS = frozenset({
    ref(LIB_CONTRACTS, name) for name in ("Status", "Regions", "Value", "Renewal", "EndDate", "Vendor", "Margin")
} | {ref(LIB_INVOICES, name) for name in ("Status", "Paid")})
#: A library's owner can leave any column out of the views a reader uses.
HIDDEN = {FILE_READER: ATTRIBUTE_IDS}


def renamed(definitions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{**d, "column": {**d["column"], "displayName": f"{d['column']['displayName']} (renamed)"}}
            for d in definitions]


def _other(value: Any) -> Any:  # noqa: ANN401
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return value + 1_000
    if isinstance(value, list):
        return [f"twin-{v}" for v in value] or ["twin"]
    if isinstance(value, str) and value[:4].isdigit():
        return "1999-12-31T00:00:00Z"
    return f"twin-{value}" if value else "twin"


def twin(world: tuple[list[dict[str, Any]], list[dict[str, Any]]],
         field_ids: frozenset[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    definitions, records = copy.deepcopy(world)
    for d in definitions:
        column = d["column"]
        if ref(d[DRIVE_KEY], column["name"]) in field_ids:
            column["displayName"] = f"Twin {column['name']} label"
            if "choice" in column:
                column["choice"]["choices"] = [f"twin-{c}" for c in column["choice"]["choices"]]
    for i, record in enumerate(records):
        fields = record[FIELDS_KEY]
        if fields is None:
            continue
        for name in list(fields):
            if ref(record[DRIVE_KEY], name) not in field_ids:
                continue
            if i == 0:
                del fields[name]
            else:
                fields[name] = _other(fields[name])
    return definitions, records
