"""An update whose revision is already indexed is skipped before its download; anything else still runs."""
from __future__ import annotations

import asyncio
import contextvars

import pytest

from app.config.constants.arangodb import Connectors, EventTypes, ProgressStatus
from app.modules.indexing.connector_off_events import (
    INDEXED_REVISION_FIELD,
    already_indexed,
    begin_run_revision,
    indexed_checksum_fields,
    indexed_revision_fields,
    note_run_checksum,
    revision_indexed,
)

UPDATE = EventTypes.UPDATE_RECORD.value
NEW_OR_REINDEX = pytest.mark.parametrize("event_type", [EventTypes.NEW_RECORD.value, EventTypes.REINDEX_RECORD.value])


def _record(**fields: object) -> dict:
    return {
        "_key": "r1",
        "connectorName": Connectors.GOOGLE_DRIVE.value,
        "indexingStatus": ProgressStatus.COMPLETED.value,
        "externalRevisionId": "rev-2",
        INDEXED_REVISION_FIELD: "rev-2",
        **fields,
    }


def test_a_repeated_update_at_the_indexed_revision_is_skipped() -> None:
    assert already_indexed(UPDATE, {}, _record())


@pytest.mark.parametrize("fields", [
    {INDEXED_REVISION_FIELD: "rev-1"},                     # the connector saved a newer revision: it runs
    {INDEXED_REVISION_FIELD: None},                        # indexed before the stamp existed
    {"externalRevisionId": None, INDEXED_REVISION_FIELD: None},
    {"externalRevisionId": "", INDEXED_REVISION_FIELD: ""},
    {"indexingStatus": ProgressStatus.FAILED.value},       # failed at this revision: retried
    {"indexingStatus": ProgressStatus.QUEUED.value},
    {"extractionStatus": ProgressStatus.IN_PROGRESS.value},  # enrichment cut short
    {"connectorName": Connectors.CONFLUENCE.value},        # sends same-revision updates on purpose
    {"connectorName": Connectors.OUTLOOK.value},
])
def test_an_update_runs_unless_its_revision_is_known_indexed(fields: dict) -> None:
    assert not already_indexed(UPDATE, {}, _record(**fields))


@pytest.mark.parametrize("flag", ["forceReindex", "vectorDbOnly", "stages", "parseNow", "refreshPaidOutputs", "firstUse"])
def test_an_update_that_asks_for_the_run_is_never_skipped(flag: str) -> None:
    assert not already_indexed(UPDATE, {flag: ["x"] if flag == "stages" else True}, _record())


# Linear and GitHub send a changed item as a new record, and so do most connectors: the rule is not one of their names.
@NEW_OR_REINDEX
@pytest.mark.parametrize("connector", [Connectors.LINEAR.value, Connectors.GITHUB_TEAMS.value, Connectors.GOOGLE_DRIVE.value])
def test_an_edit_saved_while_an_earlier_revision_was_indexed_runs(event_type: str, connector: str) -> None:
    """That run marked the record COMPLETED with the revision it read; the record names the edit's."""
    edited = _record(connectorName=connector, **{INDEXED_REVISION_FIELD: "rev-1"})
    assert not already_indexed(event_type, {}, edited)
    assert already_indexed(event_type, {}, {**edited, INDEXED_REVISION_FIELD: "rev-2"})  # once it ran, its event does nothing


@NEW_OR_REINDEX
@pytest.mark.parametrize("fields", [
    {},                                                          # the indexed revision is the record's
    {INDEXED_REVISION_FIELD: None},                              # indexed before the stamp existed
    {"externalRevisionId": None, INDEXED_REVISION_FIELD: None},  # a source that gives no revision
    {"externalRevisionId": None, INDEXED_REVISION_FIELD: "rev-1"},
    {"externalRevisionId": "", INDEXED_REVISION_FIELD: "rev-1"},
])
def test_a_repeated_event_is_skipped_unless_the_copy_is_known_to_be_older(event_type: str, fields: dict) -> None:
    assert already_indexed(event_type, {}, _record(connectorName=Connectors.LINEAR.value, **fields))


@NEW_OR_REINDEX
@pytest.mark.parametrize("flag", ["vectorDbOnly", "stages", "parseNow", "refreshPaidOutputs", "firstUse"])
def test_an_event_that_asks_for_something_else_indexes_no_edit(event_type: str, flag: str) -> None:
    """The edit's own event does; a search that asks for topics must not parse a file again."""
    payload = {flag: ["x"] if flag == "stages" else True}
    assert already_indexed(event_type, payload, _record(**{INDEXED_REVISION_FIELD: "rev-1"}))


def test_revision_indexed_reads_the_graph_not_the_event() -> None:
    """An event naming an old revision finds the record already at the indexed newer one: nothing to do."""
    assert revision_indexed({"externalRevisionId": "rev-1"}, _record())


def test_the_stamp_is_the_revision_read_at_the_start_and_only_for_that_record() -> None:
    def run() -> tuple[dict, dict]:
        begin_run_revision(_record(externalRevisionId="rev-3"))
        return indexed_revision_fields("r1"), indexed_revision_fields("other")

    mine, other = contextvars.copy_context().run(run)
    assert mine == {INDEXED_REVISION_FIELD: "rev-3"}
    assert other == {}
    assert indexed_revision_fields("r1") == {}  # outside a run nothing is stamped


def test_an_empty_revision_clears_the_stamp() -> None:
    def run() -> dict:
        begin_run_revision(_record(externalRevisionId=""))
        return indexed_revision_fields("r1")

    assert contextvars.copy_context().run(run) == {INDEXED_REVISION_FIELD: None}


def test_the_stamp_reaches_a_task_the_run_starts() -> None:
    async def read() -> dict:
        return indexed_revision_fields("r1")

    async def main() -> dict:
        begin_run_revision(_record())
        return await asyncio.create_task(read())

    assert asyncio.run(main()) == {INDEXED_REVISION_FIELD: "rev-2"}


def test_the_checksum_of_the_bytes_indexed_goes_with_the_completing_write() -> None:
    """Also when a task the run started hashed them, and only for the record that was hashed."""
    async def run() -> tuple[dict, dict, dict]:
        begin_run_revision(_record(md5Checksum="saved-later"))
        before = indexed_checksum_fields("r1")

        async def check() -> None:
            note_run_checksum("r1", "indexed")

        await asyncio.create_task(check())
        return before, indexed_checksum_fields("r1"), indexed_checksum_fields("other")

    assert asyncio.run(run()) == ({}, {"md5Checksum": "indexed"}, {})
    assert indexed_checksum_fields("r1") == {}  # outside a run nothing is stamped


def test_bytes_with_nothing_to_compare_clear_the_checksum() -> None:
    def run() -> dict:
        begin_run_revision(_record())
        note_run_checksum("r1", None)
        return indexed_checksum_fields("r1")

    assert contextvars.copy_context().run(run) == {"md5Checksum": None}


def test_the_next_run_does_not_inherit_the_checksum() -> None:
    def run() -> dict:
        begin_run_revision(_record())
        note_run_checksum("r1", "indexed")
        begin_run_revision(_record())
        return indexed_checksum_fields("r1")

    assert contextvars.copy_context().run(run) == {}
