"""A file's own facts as record query fields: extension, size and media type, read from what every file connector
already stores on the record and its file node."""

from __future__ import annotations

from typing import Any

import pytest

from app.modules.record_index.projection import core_row, type_row_of
from app.modules.retrieval.record_fields import FIELDS, FieldKind, Store
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query.evaluate import evaluate_all, field_value
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_types import FILE_TYPES

MB = 1024 * 1024


def _file(**over: Any) -> dict[str, Any]:  # noqa: ANN401
    row: dict[str, Any] = {
        "_key": "f1", "recordName": "plan.pdf", "recordType": "FILE", "connectorName": "BOX", "mimeType": "application/pdf",
        "sizeInBytes": 3 * MB, "file": {"extension": "pdf", "isFile": True, "sizeInBytes": None},
        "ticket": None, "project": None, "deal": None, "people": [], "organizations": [], "links": [],
    }
    row.update(over)
    return row


def _verdict(cond: dict[str, Any], row: dict[str, Any]) -> Any:  # noqa: ANN401
    return evaluate_all(RecordQuery.model_validate({"where": [cond]}).where, row)


def test_the_file_fields_are_registered_for_files_only() -> None:
    assert FILE_TYPES == frozenset({"FILE"})
    assert (FIELDS["extension"].kind, FIELDS["extension"].store) == (FieldKind.VALUE, Store.FILE)
    assert (FIELDS["size"].kind, FIELDS["size"].property) == (FieldKind.NUMBER, "sizeInBytes")
    assert (FIELDS["mime_type"].kind, FIELDS["mime_type"].property) == (FieldKind.VALUE, "mimeType")
    assert all(FIELDS[n].record_types == FILE_TYPES for n in ("extension", "size", "mime_type"))


def test_a_file_matches_on_its_extension_size_and_media_type() -> None:
    row = _file()
    assert _verdict({"field": "extension", "in": ["PDF"]}, row).value is True
    assert _verdict({"field": "extension", "in": ["docx"]}, row).value is False
    assert _verdict({"field": "size", "from": 1 * MB}, row).value is True
    assert _verdict({"field": "size", "to": 1 * MB}, row).value is False
    assert _verdict({"field": "mime_type", "in": ["Application/PDF"]}, row).value is True


def test_a_folder_has_no_extension_and_no_size_not_an_unknown_one() -> None:
    folder = _file(recordName="Plans", mimeType="text/directory", sizeInBytes=0,
                   file={"extension": None, "isFile": False, "sizeInBytes": 0})
    assert field_value(folder, "size") is None
    small = _verdict({"field": "size", "to": 1024}, folder)
    assert (small.value, small.absent) == (False, frozenset({"size"}))
    ext = _verdict({"field": "extension", "in": ["pdf"]}, folder)
    assert (ext.value, ext.absent) == (False, frozenset({"extension"}))


def test_a_file_written_before_the_record_held_its_size_reads_the_file_node() -> None:
    row = _file(sizeInBytes=None, file={"extension": "pdf", "isFile": True, "sizeInBytes": 2 * MB})
    assert field_value(row, "size") == 2 * MB


def test_a_file_with_no_stored_size_is_unknown_not_a_miss() -> None:
    row = _file(sizeInBytes=None, file={"extension": "pdf", "isFile": True})
    verdict = _verdict({"field": "size", "from": 1}, row)
    assert (verdict.value, verdict.unknown_fields) == (None, frozenset({"size"}))


@pytest.mark.parametrize("stored", ["application/unknown", "APPLICATION/UNKNOWN", None])
def test_a_media_type_the_source_did_not_tell_is_unknown(stored: str | None) -> None:
    row = _file(mimeType=stored)
    assert field_value(row, "mime_type") is None
    verdict = _verdict({"field": "mime_type", "in": ["application/pdf"]}, row)
    assert (verdict.value, verdict.unknown_fields) == (None, frozenset({"mime_type"}))


def test_a_file_without_its_file_node_is_unknown_for_the_extension() -> None:
    verdict = _verdict({"field": "extension", "in": ["pdf"]}, _file(file=None))
    assert (verdict.value, verdict.unknown_fields) == (None, frozenset({"extension"}))


def test_other_records_do_not_carry_the_file_fields_their_node_holds() -> None:
    mail = _file(recordType="MAIL", mimeType="text/html", sizeInBytes=10, file=None)
    assert field_value(mail, "mime_type") is None and field_value(mail, "size") is None
    assert _verdict({"field": "mime_type", "in": ["text/html"]}, mail).value is False


def test_the_row_view_shows_a_files_facts() -> None:
    view = engine.row_view(_file())
    assert (view["extension"], view["size"], view["mime_type"]) == ("pdf", 3 * MB, "application/pdf")


def test_the_index_projection_reads_the_file_node_as_the_query_does() -> None:
    assert type_row_of("FILE") == ("files", "file")
    node = {"_key": "f1", "recordType": "FILE", "mimeType": "application/pdf", "sizeInBytes": 5}
    row = core_row(node, {"extension": "pdf", "isFile": True, "sizeInBytes": None})
    assert (field_value(row, "extension"), field_value(row, "size"), field_value(row, "mime_type")) == ("pdf", 5, "application/pdf")


def test_the_postgresql_row_reads_the_file_node_over_the_same_type_edge() -> None:
    from app.services.graph_db.postgres import record_query as pg

    # The type nodes are read in one IN list over isOfType edges; the file node joins it, no new statement.
    assert pg._TYPED_COLLECTIONS.count("'files'") == 1
    row = pg._row("f1", {"recordType": "FILE", "mimeType": "application/pdf", "sizeInBytes": 9},
                  {"files": {"extension": "pdf", "isFile": True, "sizeInBytes": None}})
    assert row["file"] == {"extension": "pdf", "isFile": True, "sizeInBytes": None}
    assert (field_value(row, "extension"), field_value(row, "size"), field_value(row, "mime_type")) == ("pdf", 9, "application/pdf")
    assert pg._row("t1", {"recordType": "TICKET"}, {})["file"] is None
