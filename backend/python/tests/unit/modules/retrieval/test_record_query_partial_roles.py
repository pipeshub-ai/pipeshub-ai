"""A connector that names someone in a role on some records only (``record_people.PARTIAL_ROLE_WRITERS``): a record of
it with no edge of the role is not known, never "nobody holds it", and a total that names a person in the role over such
a connector is not exact."""

from __future__ import annotations

from typing import Any

import pytest

from app.config.constants.arangodb import Connectors, EntityRelations, OriginTypes
from app.connectors.core.base.data_processor import record_people
from app.connectors.core.base.data_processor.record_people import person_links
from app.connectors.sources.google.common.drive_people import (
    drive_file_people,
    drive_shared_with,
    set_drive_people,
)
from app.models.entities import FileRecord, RecordType
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query.evaluate import ROLE_CARRIERS, evaluate_all
from app.modules.retrieval.record_query.model import RecordQuery

EDITOR = EntityRelations.LAST_MODIFIED_BY.value
_ROLE_EDGE = {"editor": EDITOR, "author": EntityRelations.AUTHORED_BY.value, "owner": EntityRelations.OWNED_BY.value,
              "shared_with": EntityRelations.SHARED_WITH.value}


def _file(connector: str, *edges: str) -> dict[str, Any]:
    return {
        "_key": "f1", "recordType": "FILE", "connectorName": connector, "connectorId": "a1",
        "people": [{"role": e, "id": "u1", "name": "Ann"} for e in edges],
        ROLE_CARRIERS: frozenset(f"FILE:{e}" for e in _ROLE_EDGE.values()),
    }


def _verdict(cond: dict[str, Any], row: dict[str, Any]) -> bool | None:
    return evaluate_all(RecordQuery.model_validate({"where": [cond]}).where, row).value


def _nobody(role: str) -> dict[str, Any]:
    return {"person": {"role": role, "missing": True}}


def _someone(role: str) -> dict[str, Any]:
    return {"person": {"role": role, "missing": False}}


def test_dropbox_declares_who_last_changed_a_file_as_told_on_some_files_only() -> None:
    assert (Connectors.DROPBOX.value, "FILE", EntityRelations.LAST_MODIFIED_BY) in record_people.PARTIAL_ROLE_WRITERS


@pytest.mark.parametrize("role", ["editor"])
def test_a_dropbox_file_with_no_editor_edge_is_not_known_either_way(role: str) -> None:
    row = _file(Connectors.DROPBOX.value)
    assert _verdict(_nobody(role), row) is None
    assert _verdict(_someone(role), row) is None


def test_a_dropbox_file_with_an_editor_edge_is_decided() -> None:
    row = _file(Connectors.DROPBOX.value, EDITOR)
    assert _verdict(_someone("editor"), row) is True
    assert _verdict(_nobody("editor"), row) is False


def test_a_box_file_with_no_editor_edge_still_has_nobody_as_its_editor() -> None:
    # Box names the last editor on every whole read; it leaves the role untold only on a record read back from the
    # store, whose stored edge stays.
    row = _file(Connectors.BOX.value)
    assert _verdict(_nobody("editor"), row) is True
    assert _verdict(_someone("editor"), row) is False


def test_another_role_of_a_dropbox_file_is_unchanged() -> None:
    row = _file(Connectors.DROPBOX.value)
    assert _verdict(_nobody("owner"), row) is True


# --- Google Drive and Box, read through their own writers ----------------------------------------------------------

_BASE = {
    "id": "rec-1", "org_id": "org-1", "external_record_id": "ext-1", "record_name": "plan.pdf",
    "origin": OriginTypes.CONNECTOR.value, "connector_id": "a1", "version": 1, "source_created_at": 1000,
    "source_updated_at": 2000,
}
NO_ADDRESS = {"kind": "drive#user", "displayName": "Someone", "permissionId": "0999"}


def _row_of(record: FileRecord, connector: Connectors) -> dict[str, Any]:
    """The query row of ``record`` as its first sync leaves it: an edge for each person it links, no other."""
    row = _file(connector.value)
    row["people"] = [{"role": link.edge_type.value, "id": "u1", "name": "x"} for link in person_links(record)]
    return row


@pytest.mark.parametrize("connector", [Connectors.GOOGLE_DRIVE, Connectors.GOOGLE_DRIVE_WORKSPACE])
@pytest.mark.parametrize(("role", "metadata"), [
    ("editor", {"id": "f1", "lastModifyingUser": NO_ADDRESS}),
    ("owner", {"id": "f1", "owners": [NO_ADDRESS]}),
])
def test_a_drive_file_whose_person_came_without_an_address_is_not_held_by_nobody(
    connector: Connectors, role: str, metadata: dict[str, Any],
) -> None:
    record = FileRecord(record_type=RecordType.FILE, is_file=True, extension="pdf", connector_name=connector, **_BASE)
    set_drive_people(record, drive_file_people(metadata))
    assert _ROLE_EDGE[role] in record.people_unknown
    assert _verdict(_nobody(role), _row_of(record, connector)) is None


@pytest.mark.parametrize("connector", [Connectors.GOOGLE_DRIVE, Connectors.GOOGLE_DRIVE_WORKSPACE])
def test_a_drive_file_whose_shares_were_not_told_is_not_shared_with_nobody(connector: Connectors) -> None:
    record = FileRecord(record_type=RecordType.FILE, is_file=True, extension="pdf", connector_name=connector, **_BASE)
    # The parent's sharing could not be read, and My Drive does not say which grants were made on the item.
    record.shared_with = drive_shared_with([], owner_ids=set(), parent_grants=None, has_details=False)
    assert record.shared_with is None
    assert _verdict(_nobody("shared_with"), _row_of(record, connector)) is None


# --- Google Drive tells no author ------------------------------------------------------------------------------------
# Drive's File has no creator field and ownership can be transferred, so the owner is not the author. An older build wrote
# the owner as AUTHORED_BY; a file not re-synced since keeps that edge, and the role carriers still list FILE:AUTHORED_BY.

_DRIVES = [Connectors.GOOGLE_DRIVE, Connectors.GOOGLE_DRIVE_WORKSPACE]
AUTHOR = EntityRelations.AUTHORED_BY


@pytest.mark.parametrize("connector", _DRIVES)
def test_drive_declares_a_files_author_as_never_told(connector: Connectors) -> None:
    assert (connector.value, RecordType.FILE.value, AUTHOR) not in record_people.PARTIAL_ROLE_WRITERS
    assert (connector.value, RecordType.FILE.value, AUTHOR) in record_people.UNTOLD_ROLES


def test_drives_line_no_longer_names_the_author() -> None:
    for connector in _DRIVES:
        assert "author" not in record_people.PARTIAL_ROLE_NOTES[connector.value]


@pytest.mark.parametrize("connector", _DRIVES)
def test_whether_anyone_wrote_a_drive_file_is_not_known(connector: Connectors) -> None:
    row = _file(connector.value)
    assert _verdict(_nobody("author"), row) is None
    assert _verdict(_someone("author"), row) is None


@pytest.mark.parametrize("connector", _DRIVES)
def test_a_drive_file_is_never_a_possible_match_for_a_named_author(connector: Connectors) -> None:
    """The recall check offers a hit with no edge back as possible only where the record type carries the role."""
    query = RecordQuery.model_validate({"where": [{"person": {"role": "author", "ids": ["u1"]}}]})
    assert evaluate_all(query.where, _file(connector.value), recall=True).value is False


def test_another_sources_file_still_carries_its_author() -> None:
    query = RecordQuery.model_validate({"where": [{"person": {"role": "author", "ids": ["u1"]}}]})
    assert evaluate_all(query.where, _file(Connectors.BOX.value), recall=True).value is None
    assert _verdict(_nobody("author"), _file(Connectors.BOX.value)) is True


@pytest.mark.parametrize("connector", _DRIVES)
def test_an_author_edge_an_older_build_left_on_a_drive_file_is_not_read(connector: Connectors) -> None:
    from app.services.graph_db.common.record_query_rows import drop_untold_people

    rows = drop_untold_people([_file(connector.value, AUTHOR.value, EntityRelations.OWNED_BY.value)])
    assert [p["role"] for p in rows[0]["people"]] == [EntityRelations.OWNED_BY.value]


def test_a_drive_file_is_not_said_to_wait_for_the_check_of_its_author() -> None:
    """The check which roles a source writes never decides a role it does not tell."""
    query = RecordQuery.model_validate({"where": [_nobody("author")]})
    rows = [_file(c.value) for c in (*_DRIVES, Connectors.BOX)]
    for row in rows:
        del row[ROLE_CARRIERS]
    assert [engine._roles_unchecked(query, [row], {}) for row in rows] == [{}, {}, {"author": 1}]


def test_an_author_edge_of_another_source_is_read() -> None:
    from app.services.graph_db.common.record_query_rows import drop_untold_people

    rows = drop_untold_people([_file(Connectors.BOX.value, AUTHOR.value)])
    assert [p["role"] for p in rows[0]["people"]] == [AUTHOR.value]


def test_a_box_file_whose_collaborations_were_not_read_is_not_shared_with_nobody() -> None:
    # A read that was not whole, or made without a licence key, leaves shared_with None (``BoxConnector`` file entry).
    assert _verdict(_nobody("shared_with"), _file(Connectors.BOX.value)) is None


# --- the total of a question that names a person in such a role -----------------------------------------------------


def _context(**types: str) -> EntityAccessContext:
    return EntityAccessContext(
        org_id="o1", user_key="u1", app_level_app_ids=frozenset(), record_level_app_ids=frozenset(types),
        record_group_ids=frozenset(), app_names=dict.fromkeys(types, "x"), app_types=types,
    )


def _named(role: str | None) -> RecordQuery:
    person: dict[str, Any] = {"name": "Ann", "ids": ["u1"]}
    if role is not None:
        person["role"] = role
    return RecordQuery.model_validate({"where": [{"person": person}]})


def test_a_total_naming_an_editor_over_dropbox_is_not_exact_and_says_why() -> None:
    lines = engine._partly_written_roles(_context(a1="DROPBOX", a2="JIRA"), _named("editor"), ["a1", "a2"])
    assert lines == [record_people.PARTIAL_ROLE_NOTES["DROPBOX"]]
    assert lines[0].startswith("not exact: Dropbox")


@pytest.mark.parametrize(("types", "query"), [
    ({"a1": "BOX"}, _named("editor")),
    ({"a1": "DROPBOX"}, _named("owner")),
    ({"a1": "DROPBOX"}, _named(None)),
    ({"a1": "DROPBOX"}, RecordQuery.model_validate({"where": [_nobody("editor")]})),
    ({"a1": "JIRA"}, _named("editor")),
])
def test_other_questions_keep_their_total(types: dict[str, str], query: RecordQuery) -> None:
    assert engine._partly_written_roles(_context(**types), query, list(types)) == []


def test_a_dropbox_connector_out_of_scope_says_nothing() -> None:
    assert engine._partly_written_roles(_context(a1="DROPBOX", a2="JIRA"), _named("editor"), ["a2"]) == []


def _named_where(role: str, *conditions: dict[str, Any]) -> RecordQuery:
    return RecordQuery.model_validate({"where": [{"person": {"name": "Ann", "ids": ["u1"], "role": role}}, *conditions]})


_DROPBOX_DRIVE_JIRA = {"a1": "DROPBOX", "a2": "DRIVE", "a3": "JIRA"}


@pytest.mark.parametrize(("role", "condition", "expected"), [
    ("editor", {"field": "source", "in": ["JIRA"]}, []),
    ("author", {"field": "record_type", "in": ["MAIL"]}, []),
    ("editor", {"field": "source", "in": ["dropbox"]}, ["DROPBOX"]),
    ("editor", {"field": "record_type", "in": ["FILE"]}, ["DRIVE", "DROPBOX"]),
], ids=["another_source", "another_record_type", "that_source", "that_record_type"])
def test_a_source_or_record_type_every_record_must_have_keeps_only_the_lines_of_what_it_admits(
    role: str, condition: dict[str, Any], expected: list[str],
) -> None:
    lines = engine._partly_written_roles(_context(**_DROPBOX_DRIVE_JIRA), _named_where(role, condition),
                                         list(_DROPBOX_DRIVE_JIRA))
    assert lines == [record_people.PARTIAL_ROLE_NOTES[c] for c in expected]


@pytest.mark.parametrize("condition", [
    {"any_of": [{"field": "source", "in": ["JIRA"]}, {"field": "record_type", "in": ["FILE"]}]},
    {"not": {"field": "source", "in": ["DROPBOX"]}},
], ids=["any_of", "not"])
def test_a_source_condition_records_need_not_all_meet_keeps_every_line(condition: dict[str, Any]) -> None:
    lines = engine._partly_written_roles(_context(**_DROPBOX_DRIVE_JIRA), _named_where("editor", condition),
                                         list(_DROPBOX_DRIVE_JIRA))
    assert lines == [record_people.PARTIAL_ROLE_NOTES[c] for c in ("DRIVE", "DROPBOX")]


def test_every_declared_source_has_its_line() -> None:
    assert {connector for connector, _kind, _edge in record_people.PARTIAL_ROLE_WRITERS} <= set(record_people.PARTIAL_ROLE_NOTES)


def test_a_file_whose_source_never_told_is_not_said_to_wait_for_the_role_check() -> None:
    """The check which roles a source writes decides nothing for it, so "ask again in a minute" would never come true."""
    query = RecordQuery.model_validate({"where": [_nobody("editor")]})
    rows = [_file(c.value) for c in (Connectors.DROPBOX, Connectors.BOX)]
    for row in rows:
        del row[ROLE_CARRIERS]
    assert [engine._roles_unchecked(query, [row], {}) for row in rows] == [{}, {"editor": 1}]
