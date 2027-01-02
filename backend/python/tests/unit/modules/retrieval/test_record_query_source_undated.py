"""Source times a connector's source gives none of for some records (``carried_fields.SOURCE_UNDATED``): Dropbox keeps no
creation time for an item and no time for a folder, so a Dropbox record with none stored is not known for the date, never
"no date" and never outside a window. Every other connector is judged as before."""

from __future__ import annotations

from typing import Any

import pytest

from app.config.constants.arangodb import Connectors
from app.modules.retrieval.carried_fields import SOURCE_UNDATED, unwritten_by_connector
from app.modules.retrieval.record_query.evaluate import evaluate_all, tally
from app.modules.retrieval.record_query.model import RecordQuery, day_start_ms

DROPBOXES = (Connectors.DROPBOX.value, Connectors.DROPBOX_PERSONAL.value)
MARCH = day_start_ms("2026-03-10")


def _file(connector: str, *, created: int | None = None, updated: int | None = None) -> dict[str, Any]:
    return {"_key": "f", "recordName": "plan.pdf", "recordType": "FILE", "connectorName": connector,
            "createdAt": created, "updatedAt": updated, "ticket": None, "people": [], "organizations": [], "links": []}


def q(**kw: object) -> RecordQuery:
    return RecordQuery.model_validate(kw)


def _verdict(cond: dict[str, Any], row: dict[str, Any]) -> bool | None:
    return evaluate_all(q(where=[cond]).where, row).value


def _in_march(field: str) -> dict[str, Any]:
    return {"field": field, "from": "2026-03-01", "to": "2026-03-31"}


@pytest.mark.parametrize("connector", DROPBOXES)
@pytest.mark.parametrize("field", ["created", "updated"])
def test_a_dropbox_record_with_no_time_stored_is_not_known_for_it(connector: str, field: str) -> None:
    assert connector in SOURCE_UNDATED[field] and unwritten_by_connector(field, connector)
    row = _file(connector)
    for cond in (_in_march(field), {"not": _in_march(field)}, {"field": field, "missing": True},
                 {"field": field, "missing": False}):
        assert _verdict(cond, row) is None, cond
    found = tally(q(where=[_in_march(field)]), [row])
    assert not found.matched and found.unknown == {field: 1} and not found.lacking


@pytest.mark.parametrize("connector", DROPBOXES)
def test_a_dropbox_file_with_its_modified_time_is_decided_by_it(connector: str) -> None:
    row = _file(connector, updated=MARCH)
    assert _verdict(_in_march("updated"), row) is True
    assert _verdict({"field": "updated", "from": "2026-04-01"}, row) is False


@pytest.mark.parametrize("connector", [Connectors.BOX.value, Connectors.GOOGLE_DRIVE.value, Connectors.JIRA.value])
def test_another_connectors_record_with_no_time_is_judged_as_before(connector: str) -> None:
    assert not unwritten_by_connector("created", connector)
    row = _file(connector)
    assert _verdict(_in_march("created"), row) is False
    assert _verdict({"field": "created", "missing": True}, row) is True
