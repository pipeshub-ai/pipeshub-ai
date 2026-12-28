"""Linear: a full sync hands every issue and project to the save with its links read, changed at Linear or not.

A link repair after a rollback asks for a full sync and relies on it: the save replaces a record's stored links
only when the record comes with ``related_external_records`` set. One left out as unchanged, or handed over with
``None``, keeps the links the rollback left behind.
"""

from unittest.mock import AsyncMock

from test_linear_connector_behaviour import (
    CONNECTOR_ID,
    _issue,
    _make_connector,
    _ok,
    _page,
    _team_rg,
    _ticket,
    _use_datasource,
)

from app.config.constants.arangodb import Connectors, OriginTypes
from app.connectors.sources.linear.connector import PROJECTS_CHECKPOINT_KEY
from app.models.entities import (
    ProjectRecord,
    Record,
    RecordGroupType,
    RecordType,
    TicketRecord,
)

UPDATED = "2024-06-01T10:00:00.000Z"


def handed_over(connector, kind: type[Record], external_id: str) -> list[Record]:
    """Every copy of the record handed to the save, new-record writes and content updates alike."""
    processor = connector.data_entities_processor
    written = [r for c in processor.on_new_records.await_args_list for r, _ in c.args[0]]
    written += [c.args[0] for c in processor.on_record_content_update.await_args_list]
    return [r for r in written if isinstance(r, kind) and r.external_record_id == external_id]


def links(record: Record) -> list[tuple[str, RecordType]]:
    return [(r.external_record_id, r.record_type) for r in record.related_external_records]


async def test_a_full_sync_hands_an_unchanged_issue_to_the_save_with_its_links_read() -> None:
    connector = _make_connector()
    stored = _ticket(source_updated_at=connector._parse_linear_datetime(UPDATED))
    connector.data_entities_processor.get_record_by_external_id = AsyncMock(
        side_effect=lambda **kw: stored if kw["external_record_id"] == "issue-1" else None)
    datasource = _use_datasource(connector, AsyncMock())
    datasource.issues = AsyncMock(return_value=_ok({"issues": _page([_issue(
        updatedAt=UPDATED,
        relations={"nodes": [{"type": "blocks", "relatedIssue": {"id": "issue-2"}}]},
    )])}))
    connector._children_of_arrived_issues = AsyncMock(return_value=[])

    # A full sync's prep deleted the team's checkpoint: the listing starts with no `updatedAt` cut.
    full, failed = await connector._sync_issues_for_teams([(_team_rg(), [])])

    assert (full, failed) == ({"team-1"}, [])
    assert "updatedAt" not in datasource.issues.await_args.kwargs["filter"]
    (record,) = handed_over(connector, TicketRecord, "issue-1")
    assert record.version == stored.version, "the issue is unchanged at Linear"
    assert record.related_external_records is not None, "None would keep the stored links"
    assert ("issue-2", RecordType.TICKET) in links(record)


async def test_a_full_sync_hands_an_unchanged_project_to_the_save_with_its_links_read() -> None:
    connector = _make_connector()
    stored = ProjectRecord(
        id="node-proj-1", org_id="org-1", record_name="Launch", record_type=RecordType.PROJECT,
        external_record_id="proj-1", version=3, origin=OriginTypes.CONNECTOR, connector_name=Connectors.LINEAR,
        connector_id=CONNECTOR_ID, external_record_group_id="team-1", record_group_type=RecordGroupType.PROJECT,
        source_updated_at=connector._parse_linear_datetime(UPDATED),
    )
    connector.data_entities_processor.get_record_by_external_id = AsyncMock(
        side_effect=lambda **kw: stored if kw["external_record_id"] == "proj-1" else None)
    project = {
        "id": "proj-1", "name": "Launch", "url": "https://linear.app/org/project/launch",
        "createdAt": "2024-01-01T10:00:00.000Z", "updatedAt": UPDATED,
        "teams": _page([{"id": "team-1"}]),
        "issues": _page([{"id": "issue-1"}]),
    }
    datasource = _use_datasource(connector, AsyncMock())
    datasource.projects = AsyncMock(return_value=_ok({"projects": _page([{"id": "proj-1"}])}))
    datasource.project = AsyncMock(return_value=_ok({"project": project}))

    # A full sync's prep deleted the projects checkpoint: the listing starts with no `updatedAt` cut.
    assert PROJECTS_CHECKPOINT_KEY not in connector.projects_sync_point.store
    await connector._sync_projects_for_teams([(_team_rg(), [])])

    assert "updatedAt" not in datasource.projects.await_args.kwargs["filter"]
    (record,) = handed_over(connector, ProjectRecord, "proj-1")
    assert record.version == stored.version, "the project is unchanged at Linear"
    assert record.related_external_records is not None, "None would keep the stored links"
    assert ("issue-1", RecordType.TICKET) in links(record)
