"""``is_folder``: whether a FILE record is a folder, from its file node's isFile. ``record_type`` has no folder value,
so without it a count of files in a folder counts the subfolders too."""

from __future__ import annotations

from typing import Any

import pytest

from app.agents.actions.knowledge_graph.ops.record_query import (
    field_guide,
    type_fields_guide,
)
from app.modules.retrieval.record_fields import (
    FIELDS,
    LAZY_FIELDS_POINTER,
    LAZY_TYPES,
    FieldKind,
    Store,
)
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query.evaluate import (
    VALUE_UNKNOWN,
    evaluate_all,
    field_value,
    unassigned,
)
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.pushdown import pushdown


def _file(key: str, *, is_file: object = True, size: int | None = 2048, **over: Any) -> dict[str, Any]:  # noqa: ANN401
    row: dict[str, Any] = {
        "_key": key, "recordName": key, "recordType": "FILE", "connectorName": "DRIVE", "mimeType": "application/pdf",
        "sizeInBytes": size, "file": {"extension": "pdf", "isFile": is_file, "sizeInBytes": size},
        "ticket": None, "project": None, "deal": None, "people": [], "organizations": [], "links": [],
    }
    row.update(over)
    return row


def _folder(key: str) -> dict[str, Any]:
    return _file(key, is_file=False, size=0, mimeType="application/vnd.google-apps.folder",
                 file={"extension": None, "isFile": False, "sizeInBytes": 0})


def _mail(key: str = "m1") -> dict[str, Any]:
    return _file(key, recordType="MAIL", mimeType="text/html", file=None)


def q(**kw: object) -> RecordQuery:
    return RecordQuery.model_validate(kw)


def _verdict(cond: dict[str, Any], row: dict[str, Any]) -> Any:  # noqa: ANN401
    return evaluate_all(q(where=[cond]).where, row)


NOT_A_FOLDER = {"field": "is_folder", "in": ["FALSE"]}


def test_is_folder_is_a_lazy_flag_of_the_file_node() -> None:
    spec = FIELDS["is_folder"]
    assert (spec.kind, spec.store, spec.property, spec.record_types) == (
        FieldKind.VALUE, Store.FILE, "isFile", frozenset({"FILE"}))
    assert (spec.flag, spec.lazy, spec.values) == (True, True, ("TRUE", "FALSE"))


def test_a_folder_reads_true_and_a_file_false() -> None:
    assert field_value(_folder("d"), "is_folder") == "TRUE"
    assert field_value(_file("f"), "is_folder") == "FALSE"
    assert _verdict(NOT_A_FOLDER, _file("f")).value is True
    assert _verdict(NOT_A_FOLDER, _folder("d")).value is False
    assert _verdict({"field": "is_folder", "in": ["true"]}, _folder("d")).value is True


@pytest.mark.parametrize("stored", [None, "false", 0])
def test_a_file_record_with_no_boolean_stored_is_not_known_never_false(stored: object) -> None:
    row = _file("f", is_file=stored)
    assert field_value(row, "is_folder") is None
    for cond in (NOT_A_FOLDER, {"field": "is_folder", "in": ["TRUE"]}, {"field": "is_folder", "missing": True}):
        verdict = _verdict(cond, row)
        assert (verdict.value, verdict.unknown_fields) == (None, frozenset({"is_folder"}))


def test_a_file_record_without_its_file_node_is_not_known() -> None:
    verdict = _verdict(NOT_A_FOLDER, _file("f", file=None))
    assert (verdict.value, verdict.unknown_fields) == (None, frozenset({"is_folder"}))


def test_a_record_outside_files_does_not_carry_it() -> None:
    mail = _mail()
    assert field_value(mail, "is_folder") is None
    assert _verdict(NOT_A_FOLDER, mail).value is False
    assert _verdict({"field": "is_folder", "in": ["TRUE"]}, mail).value is False
    assert _verdict({"field": "is_folder", "missing": False}, mail).value is False
    # A file part another record's row carries is not its own: never read as a folder or a file.
    stray = _mail() | {"file": {"extension": None, "isFile": False}}
    assert field_value(stray, "is_folder") is None


def test_negation_keeps_the_files_and_the_records_outside_files() -> None:
    not_folder = {"not": {"field": "is_folder", "in": ["TRUE"]}}
    assert _verdict(not_folder, _file("f")).value is True
    assert _verdict(not_folder, _folder("d")).value is False
    assert _verdict(not_folder, _mail()).value is True
    verdict = _verdict(not_folder, _file("u", is_file=None))
    assert (verdict.value, verdict.unknown_fields) == (None, frozenset({"is_folder"}))


def _rows() -> list[dict[str, Any]]:
    # Two folders, a file of 2 KB, a file stored with size 0 (Drive stores 0 for a size it was not told) and one whose
    # file node holds no isFile.
    return [_folder("d1"), _folder("d2"), _file("f1"), _file("f0", size=0), _file("u", is_file=None)]


def test_a_count_of_files_leaves_the_folders_out_and_keeps_a_file_stored_with_size_0() -> None:
    rows = _rows()
    files = engine._result(q(where=[NOT_A_FOLDER]), rows, approximate=False)
    assert files.total == 2
    assert {r["record_id"] for r in files.rows} == {"f1", "f0"}
    assert dict(files.unknown) == {"is_folder": 1}
    # The workaround it replaces: a stored 0 is not known, so the file with size 0 is lost.
    by_size = engine._result(q(where=[{"field": "size_bytes", "missing": False}]), rows, approximate=False)
    assert {r["record_id"] for r in by_size.rows} == {"f1", "u"}
    # Record type alone counts the folders as files.
    by_type = engine._result(q(where=[{"field": "record_type", "in": ["FILE"]}]), rows, approximate=False)
    assert by_type.total == 5


def test_a_grouping_by_is_folder_splits_folders_from_files_and_keeps_the_unknown_apart() -> None:
    result = engine._result(q(group_by={"field": "is_folder"}), _rows(), approximate=False)
    assert sorted((g.label, g.count) for g in result.groups) == [("FALSE", 2), ("TRUE", 2)]
    lines = [(g.key, g.label, g.count) for g in unassigned(q(group_by={"field": "is_folder"}), _rows())]
    assert lines == [(VALUE_UNKNOWN, "unknown (is_folder not stored)", 1)]


@pytest.mark.parametrize("args", [
    {"where": [NOT_A_FOLDER]},
    {"where": [{"field": "is_folder", "missing": True}]},
    {"group_by": {"field": "is_folder"}},
])
def test_a_question_on_is_folder_scans_files_only(args: dict[str, Any]) -> None:
    assert pushdown(q(**args)).get("record_types") == ["FILE"]


def test_a_negated_is_folder_does_not_narrow_the_scan() -> None:
    assert "record_types" not in pushdown(q(where=[{"not": {"field": "is_folder", "in": ["TRUE"]}}]))


def test_the_row_view_is_unchanged() -> None:
    # A listed row shows what it showed before: a list filtered on is_folder already says which it is.
    assert "is_folder" not in engine.row_view(_file("f"))
    assert "is_folder" not in engine.row_view(_folder("d"), query=q(where=[{"field": "is_folder", "in": ["TRUE"]}]))


def test_it_is_reached_lazily_with_the_recipe_for_a_count_of_files() -> None:
    assert "is_folder" not in field_guide()
    assert "FILE" in LAZY_TYPES
    assert q(describe=["file"]).described_types == ["FILE"]
    guide = type_fields_guide("FILE")
    assert "- is_folder: value (TRUE, FALSE);" in guide
    assert "extension" not in guide, "the listed file fields stay in the base text, not the type's describe"
    assert "is_folder in [FALSE]" in guide
    assert '{"field": "is_folder", "in": ["FALSE"]}' in LAZY_FIELDS_POINTER
