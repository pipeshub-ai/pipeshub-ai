"""An item keeps its assignee on the record, also one without an address, who gets no edge."""

import pytest

from app.config.constants.arangodb import Connectors, OriginTypes
from app.connectors.sources.custom_source.graph_writes import typed_record
from app.models.entities import Record, RecordType


def _record() -> Record:
    return Record(id="r1", org_id="o1", record_name="Broken link", record_type=RecordType.FILE, external_record_id="x1",
                  version=0, origin=OriginTypes.CONNECTOR, connector_name=Connectors.UNKNOWN, connector_id="c1")


@pytest.mark.parametrize(("kind", "named", "nobody"), [
    ("ticket", "Lee, bo@example.test", None), ("case", "Lee, bo@example.test", None),
    ("pull_request", ["Lee", "bo@example.test"], []),
])
def test_the_record_names_its_assignees_with_or_without_an_address(kind: str, named: object, nobody: object) -> None:
    people = [{"role": "assignee", "name": "Lee"}, {"role": "assignee", "email": "bo@example.test"}, {"role": "reporter", "name": "Cy"}]
    assert typed_record(_record(), {"type": kind, "people": people}).assignee == named
    assert typed_record(_record(), {"type": kind, "people": people[2:]}).assignee == nobody
    assert typed_record(_record(), {"type": kind}).assignee == nobody
