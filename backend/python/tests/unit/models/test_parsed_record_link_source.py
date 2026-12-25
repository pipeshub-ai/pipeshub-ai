"""A parser reads a missing or unknown ``connectorName`` as a default source so the record still loads, but that
default must not decide the source link: the link rule reads the name the document held, and a missing or unknown
one keeps no link (the record's own page instead)."""

import pytest

from app.models.entities import FileRecord, Record, answered_link, remember_app_types
from app.models.record_convert import convert_record_dict_to_record
from app.utils.chat_helpers import create_record_instance_from_dict

_ONEDRIVE_URL = "https://contoso-my.sharepoint.com/personal/dana/Documents/Board%20Secret/plan.docx"


def _doc(**overrides) -> dict:
    doc = {
        "_key": "r1", "orgId": "o1", "recordName": "plan.docx", "recordType": "FILE",
        "externalRecordId": "ext-1", "version": 1, "origin": "CONNECTOR", "connectorId": "c1",
        "mimeType": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "webUrl": _ONEDRIVE_URL, "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
    }
    doc.update(overrides)
    return {k: v for k, v in doc.items() if v is not None}


@pytest.fixture(autouse=True)
def _box_app() -> None:
    remember_app_types({"c1": "Box"})       # the records' app, as the store holds it


_FILE_DOC = {"_key": "r1", "orgId": "o1", "name": "plan.docx", "isFile": True, "extension": "docx"}


def _parsed(conn) -> list:
    base = _doc(connectorName=conn)
    return [
        Record.from_arango_base_record(base),
        FileRecord.from_arango_record(_FILE_DOC, base),
        convert_record_dict_to_record(base),
    ]


@pytest.mark.parametrize("conn", [None, "NEW_CONNECTOR"])
def test_a_parsed_record_with_no_known_source_prints_no_folder(conn) -> None:
    for record in _parsed(conn):
        context = record.to_llm_context(frontend_url="https://app.example")
        assert "Board%20Secret" not in context and "sharepoint.com" not in context, type(record).__name__
        assert answered_link(record.weburl, record.hide_weburl, record.link_source, record.id,
                             connector_id=record.connector_id) == "/record/r1"


def test_a_parsed_record_of_a_source_that_keeps_its_link_keeps_it() -> None:
    url = "https://app.box.com/file/42"
    record = FileRecord.from_arango_record(_FILE_DOC, _doc(connectorName="BOX", webUrl=url))
    assert url in record.to_llm_context(frontend_url="https://app.example")


def test_a_record_built_by_a_connector_reads_its_own_source() -> None:
    record = Record.from_arango_base_record(_doc(connectorName="BOX", webUrl="https://app.box.com/file/42"))
    built = Record(**{k: getattr(record, k) for k in ("id", "org_id", "record_name", "record_type",
                                                        "external_record_id", "connector_name", "connector_id",
                                                        "weburl", "origin", "version")})
    assert built.link_source == built.connector_name


def test_a_search_header_with_no_source_name_prints_no_folder() -> None:
    record = create_record_instance_from_dict({
        "id": "r1", "record_name": "plan.docx", "record_type": "FILE", "weburl": _ONEDRIVE_URL,
        "connector_name": None, "origin": "CONNECTOR", "version": 1,
    })
    assert record is not None
    assert "Board%20Secret" not in record.to_llm_context(frontend_url="https://app.example")
