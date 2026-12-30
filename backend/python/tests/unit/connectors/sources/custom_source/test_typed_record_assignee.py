"""An item keeps the names of its assignees on the record, also of one without an address, who gets no edge."""

import pytest

from app.config.constants.arangodb import Connectors, OriginTypes
from app.connectors.sources.custom_source.graph_writes import typed_record
from app.models.entities import Record, RecordType


def _record() -> Record:
    return Record(id="r1", org_id="o1", record_name="Broken link", record_type=RecordType.FILE, external_record_id="x1",
                  version=0, origin=OriginTypes.CONNECTOR, connector_name=Connectors.UNKNOWN, connector_id="c1")


@pytest.mark.parametrize(("kind", "named", "nobody"), [
    ("ticket", "Lee, Di", None), ("case", "Lee, Di", None),
    ("pull_request", ["Lee", "Di"], []),
])
def test_the_record_names_its_assignees_and_never_an_address(kind: str, named: object, nobody: object) -> None:
    people = [{"role": "assignee", "name": "Lee"}, {"role": "assignee", "name": "Di", "email": "di@example.test"},
              {"role": "assignee", "email": "bo@example.test"}, {"role": "reporter", "name": "Cy"}]
    record = typed_record(_record(), {"type": kind, "people": people})
    assert record.assignee == named and "example.test" not in record.to_llm_context() + (record.status_summary() or "")
    assert typed_record(_record(), {"type": kind, "people": people[3:]}).assignee == nobody
    assert typed_record(_record(), {"type": kind}).assignee == nobody
