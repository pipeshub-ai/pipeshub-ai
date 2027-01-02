"""A file's own facts as record query fields: extension, size in bytes and media type, read from what every file connector
already stores on the record and its file node."""

from __future__ import annotations

from typing import Any

import pytest

from app.modules.record_index.projection import core_row, type_row_of
from app.modules.retrieval.record_fields import (
    FIELD_ALIASES,
    FIELDS,
    INTERNAL_FIELDS,
    FieldKind,
    Store,
    canonical_field,
)
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query.evaluate import evaluate_all, field_value
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.pushdown import pushdown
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
    assert (FIELDS["size_bytes"].kind, FIELDS["size_bytes"].property) == (FieldKind.NUMBER, "sizeInBytes")
    assert (FIELDS["mime_type"].kind, FIELDS["mime_type"].property) == (FieldKind.VALUE, "mimeType")
    assert all(FIELDS[n].record_types == FILE_TYPES for n in ("extension", "size_bytes", "mime_type"))


def test_a_file_matches_on_its_extension_size_and_media_type() -> None:
    row = _file()
    assert _verdict({"field": "extension", "in": ["PDF"]}, row).value is True
    assert _verdict({"field": "extension", "in": ["docx"]}, row).value is False
    assert _verdict({"field": "size_bytes", "from": 1 * MB}, row).value is True
    assert _verdict({"field": "size_bytes", "to": 1 * MB}, row).value is False
    assert _verdict({"field": "mime_type", "in": ["Application/PDF"]}, row).value is True


def test_a_folder_has_no_extension_and_no_size_not_an_unknown_one() -> None:
    folder = _file(recordName="Plans", mimeType="text/directory", sizeInBytes=0,
                   file={"extension": None, "isFile": False, "sizeInBytes": 0})
    assert field_value(folder, "size_bytes") is None
    small = _verdict({"field": "size_bytes", "to": 1024}, folder)
    assert (small.value, small.absent) == (False, frozenset({"size_bytes"}))
    ext = _verdict({"field": "extension", "in": ["pdf"]}, folder)
    assert (ext.value, ext.absent) == (False, frozenset({"extension"}))


def test_a_file_written_before_the_record_held_its_size_reads_the_file_node() -> None:
    row = _file(sizeInBytes=None, file={"extension": "pdf", "isFile": True, "sizeInBytes": 2 * MB})
    assert field_value(row, "size_bytes") == 2 * MB


def test_a_file_with_no_stored_size_is_unknown_not_a_miss() -> None:
    row = _file(sizeInBytes=None, file={"extension": "pdf", "isFile": True})
    verdict = _verdict({"field": "size_bytes", "from": 1}, row)
    assert (verdict.value, verdict.unknown_fields) == (None, frozenset({"size_bytes"}))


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
    assert field_value(mail, "mime_type") is None and field_value(mail, "size_bytes") is None
    assert _verdict({"field": "mime_type", "in": ["text/html"]}, mail).value is False


def test_the_row_view_shows_a_files_facts() -> None:
    view = engine.row_view(_file())
    assert (view["extension"], view["size_bytes"], view["mime_type"]) == ("pdf", 3 * MB, "application/pdf")


def test_the_index_projection_reads_the_file_node_as_the_query_does() -> None:
    assert type_row_of("FILE") == ("files", "file")
    node = {"_key": "f1", "recordType": "FILE", "mimeType": "application/pdf", "sizeInBytes": 5}
    row = core_row(node, {"extension": "pdf", "isFile": True, "sizeInBytes": None})
    assert (field_value(row, "extension"), field_value(row, "size_bytes"), field_value(row, "mime_type")) == ("pdf", 5, "application/pdf")


def test_the_postgresql_row_reads_the_file_node_over_the_same_type_edge() -> None:
    from app.services.graph_db.postgres import record_query as pg

    # The type nodes are read in one IN list over isOfType edges; the file node joins it, no new statement.
    assert pg._TYPED_COLLECTIONS.count("'files'") == 1
    row = pg._row("f1", {"recordType": "FILE", "mimeType": "application/pdf", "sizeInBytes": 9},
                  {"files": {"extension": "pdf", "isFile": True, "sizeInBytes": None}})
    assert row["file"] == {"extension": "pdf", "isFile": True, "sizeInBytes": None}
    assert (field_value(row, "extension"), field_value(row, "size_bytes"), field_value(row, "mime_type")) == ("pdf", 9, "application/pdf")
    assert pg._row("t1", {"recordType": "TICKET"}, {})["file"] is None


# --- names, value forms, stored 0, ``missing``, scan scope -------------------------------------------------------


@pytest.mark.parametrize(("asked", "field"), [
    ("size", "size_bytes"), ("file_size", "size_bytes"), ("file_extension", "extension"),
    ("media_type", "mime_type"), ("content_type", "mime_type"), ("Size", "size_bytes"),
])
def test_a_files_facts_are_reached_by_their_other_names(asked: str, field: str) -> None:
    assert canonical_field(asked) == field
    assert FIELD_ALIASES[asked.lower()] == field


def test_file_type_names_no_field() -> None:
    # It could mean pdf, "document" or a media type, and collides with record_type FILE.
    with pytest.raises(ValueError, match="unknown field"):
        canonical_field("file_type")


@pytest.mark.parametrize("stored", ["pdf", "PDF", ".pdf", " .Pdf "])
def test_an_extension_reads_lower_case_without_its_dot(stored: str) -> None:
    row = _file(file={"extension": stored, "isFile": True})
    assert field_value(row, "extension") == "pdf"
    assert _verdict({"field": "extension", "in": ["pdf"]}, row).value is True


def test_a_grouping_by_extension_never_splits_one_extension() -> None:
    rows = [_file(_key=f"f{i}", file={"extension": e, "isFile": True}) for i, e in enumerate(["pdf", "PDF", ".pdf"])]
    result = engine._result(RecordQuery.model_validate({"group_by": {"field": "extension"}}), rows, approximate=False)
    assert [(g.label, g.count) for g in result.groups] == [("pdf", 3)]


def test_an_extension_stored_as_unknown_is_not_known() -> None:
    row = _file(file={"extension": "unknown", "isFile": True})
    assert field_value(row, "extension") is None
    verdict = _verdict({"field": "extension", "in": ["pdf"]}, row)
    assert (verdict.value, verdict.unknown_fields) == (None, frozenset({"extension"}))


def test_a_media_type_reads_lower_case() -> None:
    assert field_value(_file(mimeType="Application/PDF"), "mime_type") == "application/pdf"


def test_a_stored_size_of_0_on_a_file_is_not_known() -> None:
    # Google Drive stores int(metadata.get("size", 0) or 0) for a file whose size it was not told.
    row = _file(sizeInBytes=0, file={"extension": "gdoc", "isFile": True, "sizeInBytes": 0})
    assert field_value(row, "size_bytes") is None
    verdict = _verdict({"field": "size_bytes", "to": 1024}, row)
    assert (verdict.value, verdict.unknown_fields) == (None, frozenset({"size_bytes"}))


def test_a_file_without_its_file_node_and_a_stored_0_is_not_known() -> None:
    verdict = _verdict({"field": "size_bytes", "to": 1024}, _file(sizeInBytes=0, file=None))
    assert (verdict.value, verdict.unknown_fields) == (None, frozenset({"size_bytes"}))


def test_a_record_size_of_0_reads_the_file_nodes_size() -> None:
    assert field_value(_file(sizeInBytes=0, file={"extension": "pdf", "isFile": True, "sizeInBytes": 7}), "size_bytes") == 7


@pytest.mark.parametrize("op", ["min", "avg", "sum"])
def test_an_aggregate_leaves_an_unknown_size_out_and_counts_it_not_known(op: str) -> None:
    rows = [_file(_key="a", sizeInBytes=10), _file(_key="b", sizeInBytes=30), _file(_key="z", sizeInBytes=0),
            _file(_key="d", sizeInBytes=0, file={"extension": None, "isFile": False, "sizeInBytes": 0})]
    query = RecordQuery.model_validate({"aggregate": {"op": op, "field": "size_bytes"}})
    result = engine._result(query, rows, approximate=False)
    assert result.value == {"min": 10, "avg": 20, "sum": 40}[op]
    # The folder holds no size; the file whose size was not told is not known.
    assert (result.value_missing, result.value_unknown) == (1, 1)


@pytest.mark.parametrize("missing", [True, False])
@pytest.mark.parametrize(("name", "row"), [
    ("size_bytes", _file(sizeInBytes=0, file={"extension": "pdf", "isFile": True, "sizeInBytes": 0})),
    ("size_bytes", _file(sizeInBytes=None, file=None)),
    ("mime_type", _file(mimeType="application/unknown")),
    ("mime_type", _file(mimeType=None)),
    ("extension", _file(file={"extension": "unknown", "isFile": True})),
    ("extension", _file(file=None)),
])
def test_missing_never_matches_a_file_whose_value_is_not_known(name: str, row: dict[str, Any], missing: bool) -> None:
    verdict = _verdict({"field": name, "missing": missing}, row)
    assert (verdict.value, verdict.unknown_fields) == (None, frozenset({name}))


@pytest.mark.parametrize("missing", [True, False])
@pytest.mark.parametrize("name", ["size_bytes", "mime_type", "extension"])
def test_missing_matches_no_record_outside_files(name: str, missing: bool) -> None:
    mail = _file(recordType="MAIL", mimeType=None, sizeInBytes=None, file=None)
    assert _verdict({"field": name, "missing": missing}, mail).value is False


def test_a_folder_lacks_a_size_and_an_extension() -> None:
    folder = _file(recordName="Plans", mimeType="text/directory", sizeInBytes=0,
                   file={"extension": None, "isFile": False, "sizeInBytes": 0})
    assert _verdict({"field": "size_bytes", "missing": True}, folder).value is True
    assert _verdict({"field": "size_bytes", "missing": False}, folder).value is False
    assert _verdict({"field": "extension", "missing": True}, folder).value is True
    assert _verdict({"field": "mime_type", "missing": False}, folder).value is True


def test_missing_on_a_file_with_a_value_is_decided() -> None:
    row = _file()
    assert _verdict({"field": "size_bytes", "missing": False}, row).value is True
    assert _verdict({"field": "size_bytes", "missing": True}, row).value is False


def test_missing_on_other_fields_is_unchanged() -> None:
    mail = _file(recordType="MAIL", file=None)
    assert _verdict({"field": "points", "missing": True}, mail).value is True


@pytest.mark.parametrize("args", [
    {"where": [{"field": "size_bytes", "from": 1}]},
    {"where": [{"field": "mime_type", "missing": True}]},
    {"group_by": {"field": "extension"}},
    {"aggregate": {"op": "sum", "field": "size"}},
])
def test_a_question_on_a_files_facts_scans_files_only(args: dict[str, Any]) -> None:
    assert pushdown(RecordQuery.model_validate(args)).get("record_types") == ["FILE"]


def test_a_named_record_type_is_kept() -> None:
    query = RecordQuery.model_validate({"where": [{"field": "record_type", "in": ["MAIL"]}],
                                        "group_by": {"field": "mime_type"}})
    assert pushdown(query)["record_types"] == ["MAIL"]


def test_a_files_fact_in_one_branch_of_any_of_does_not_narrow_the_scan() -> None:
    query = RecordQuery.model_validate({"where": [{"any_of": [{"field": "size_bytes", "from": 1},
                                                              {"field": "status", "in": ["OPEN"]}]}]})
    assert "record_types" not in pushdown(query)


def test_shared_is_refused_as_a_field_and_points_at_the_role() -> None:
    with pytest.raises(ValueError, match="shared_with"):
        RecordQuery.model_validate({"where": [{"field": "shared", "in": ["true"]}]})


def test_no_record_query_field_reads_the_shared_flag() -> None:
    # Each connector means something else by isShared (a link, a facet, "not mine"), so an exact total over it is wrong.
    declared = [*FIELDS.values(), *INTERNAL_FIELDS.values()]
    assert all(f.property != "isShared" for f in declared)
    assert "shared" not in FIELDS and "shared" not in FIELD_ALIASES


def test_no_record_query_statement_reads_the_shared_flag() -> None:
    import inspect

    from app.modules.record_index import projection
    from app.modules.retrieval.record_query import engine as engine_module
    from app.modules.retrieval.record_query import evaluate
    from app.modules.retrieval.record_query import pushdown as pushdown_module
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
    from app.services.graph_db.postgres import record_query as pg

    sources = [inspect.getsource(m) for m in (projection, engine_module, evaluate, pushdown_module, pg)]
    sources += [inspect.getsource(m) for m in (
        ArangoHTTPProvider.get_record_query_rows, ArangoHTTPProvider._record_query_hydration,
        Neo4jProvider.get_record_query_rows, Neo4jProvider._record_query_row,
    )]
    assert not [s for s in sources if "isShared" in s or "is_shared" in s]


def test_a_folder_named_with_a_dot_has_no_extension() -> None:
    # OneDrive stores "pdf" for a folder named Plans.pdf.
    folder = _file(recordName="Plans.pdf", mimeType="text/directory", sizeInBytes=0,
                   file={"extension": "pdf", "isFile": False, "sizeInBytes": 0})
    assert field_value(folder, "extension") is None
    verdict = _verdict({"field": "extension", "in": ["pdf"]}, folder)
    assert (verdict.value, verdict.absent) == (False, frozenset({"extension"}))


def test_a_placeholder_media_type_on_a_mail_is_no_value_not_an_unknown_one() -> None:
    mail = _file(recordType="MAIL", mimeType="application/unknown", sizeInBytes=None, file=None)
    assert _verdict({"field": "mime_type", "in": ["application/pdf"]}, mail).value is False
    assert _verdict({"not": {"field": "mime_type", "in": ["application/pdf"]}}, mail).value is True


def test_a_record_type_named_in_an_any_of_branch_keeps_the_scan_wide() -> None:
    query = RecordQuery.model_validate({
        "where": [{"any_of": [{"field": "record_type", "in": ["MAIL"]}, {"field": "record_type", "in": ["FILE"]}]}],
        "group_by": {"field": "mime_type"},
    })
    assert "record_types" not in pushdown(query)


@pytest.mark.parametrize(("field", "unknown_row", "label"), [
    ("extension", {"file": {"extension": "unknown", "isFile": True, "sizeInBytes": None}}, "unknown (extension not stored)"),
    ("mime_type", {"mimeType": "application/unknown"}, "unknown (mime_type not stored)"),
])
def test_a_grouping_puts_a_value_stored_as_unknown_with_the_unknown_never_with_none(
    field: str, unknown_row: dict[str, Any], label: str,
) -> None:
    # As "missing" judges it: a stored "unknown" is not known.
    rows = [_file(_key="u1", **unknown_row)]
    result = engine._result(RecordQuery.model_validate({"group_by": {"field": field}}), rows, approximate=False)
    assert [(g.label, g.count) for g in result.unassigned] == [(label, 1)]
    assert _verdict({"field": field, "missing": True}, rows[0]).value is None


def test_a_grouping_by_extension_puts_a_folder_with_none() -> None:
    folder = _file(_key="d1", file={"extension": None, "isFile": False, "sizeInBytes": None})
    result = engine._result(RecordQuery.model_validate({"group_by": {"field": "extension"}}), [folder], approximate=False)
    assert [(g.label, g.count) for g in result.unassigned] == [("(no extension)", 1)]


def test_a_native_google_doc_is_found_by_its_media_type_not_as_a_word_file() -> None:
    doc = _file(recordName="Plan", connectorName="DRIVE", mimeType="application/vnd.google-apps.document",
                file={"extension": None, "isFile": True, "sizeInBytes": None})
    assert _verdict({"field": "mime_type", "in": ["application/vnd.google-apps.document"]}, doc).value is True
    assert _verdict({"field": "extension", "in": ["docx"]}, doc).value is False
    assert _verdict({"field": "extension", "missing": True}, doc).value is True


def test_the_descriptions_say_how_folders_and_native_documents_are_stored() -> None:
    mime = FIELDS["mime_type"].description
    assert "text/directory" in mime and "is_folder" in mime
    assert "as its source reports it" not in mime
    assert "application/vnd.google-apps.document" in mime
    assert "no extension" in FIELDS["extension"].description
