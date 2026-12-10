"""A release or sprint record is readable by exactly those who can read its project's tickets, on both graphs.

The record is written by ``save_work_periods`` through the real processor into
the Jira project group, with no grants of its own; the access check that
decides who reads a ticket decides who reads it, including after the
project's audience changes.
"""

from __future__ import annotations

import uuid

import pytest

from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
from app.connectors.core.work_periods import WorkPeriod, save_work_periods
from app.models.entities import (
    AppUser,
    ProjectRecord,
    RecordGroup,
    RecordGroupType,
    RecordType,
    TicketRecord,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.models.work_state import StateCategory

from ..processor_harness import build_processor
from ..write_path_support import ORG, _seed_app, _seed_user, _suffix

pytestmark = pytest.mark.integration


def _grant(email: str) -> Permission:
    return Permission(email=email, type=PermissionType.READ, entity_type=EntityType.USER)


class Project:
    def __init__(self, backend, processor, connector_id: str, emails: dict[str, str], users: dict[str, str]) -> None:
        self.backend, self.processor, self.connector_id = backend, processor, connector_id
        self.emails, self.users = emails, users
        self.project_id = f"proj-{_suffix()}"
        self.group = RecordGroup(
            org_id=ORG, name="KEEL", short_name="KEEL", external_group_id=self.project_id,
            connector_name=Connectors.JIRA, connector_id=connector_id, group_type=RecordGroupType.PROJECT,
        )
        self.ticket = TicketRecord(
            id=str(uuid.uuid4()), org_id=ORG, record_name="KEEL-1", record_type=RecordType.TICKET,
            external_record_id=f"issue-{_suffix()}", version=0, origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.JIRA, connector_id=connector_id, record_group_type=RecordGroupType.PROJECT,
            external_record_group_id=self.project_id, mime_type=MimeTypes.BLOCKS.value, inherit_permissions=True,
            fix_versions=["2.4"], iterations=["KEEL Sprint 12"],
        )
        self.periods = [
            WorkPeriod(external_id=f"jira-version-{_suffix()}", record_type=RecordType.RELEASE, name="2.4",
                       status="Unreleased", state_category=StateCategory.NOT_STARTED),
            WorkPeriod(external_id=f"jira-sprint-{_suffix()}", record_type=RecordType.ITERATION,
                       name="KEEL Sprint 12", status="active", state_category=StateCategory.IN_PROGRESS),
        ]

    async def write(self, audience: list[str]) -> None:
        await self.processor.on_new_record_groups([(self.group, [_grant(self.emails[p]) for p in audience])])
        await self.processor.on_new_records([(self.ticket, [])])
        await save_work_periods(
            self.processor, self.periods, connector_name=Connectors.JIRA, connector_id=self.connector_id,
            group_external_id=self.project_id, group_type=RecordGroupType.PROJECT,
        )

    async def node_id(self, external_id: str) -> str:
        record = await self.backend.provider.get_record_by_external_id(self.connector_id, external_id)
        assert record is not None, external_id
        return record.id

    async def readers(self, external_id: str) -> set[str]:
        node_id = await self.node_id(external_id)
        return {
            person for person, user_key in self.users.items()
            if node_id in set((await self.backend.provider.check_access(user_key, ORG, node_ids=[node_id])).node_ids)
        }


@pytest.fixture
async def project(backend) -> Project:
    processor, _ = build_processor(backend.provider, ORG)
    connector_id = f"conn-{_suffix()}"
    await _seed_app(backend, connector_id, name="Jira", app_type=Connectors.JIRA.value, app_group="Atlassian")
    emails = {person: f"{person}-{_suffix()}@acme.com" for person in ("ana", "ben", "cal")}
    users = {person: await _seed_user(backend, email) for person, email in emails.items()}
    await processor.on_new_app_users([
        AppUser(app_name=Connectors.JIRA, connector_id=connector_id, source_user_id=f"u-{person}",
                email=email, full_name=person, is_active=True)
        for person, email in emails.items()
    ])
    return Project(backend, processor, connector_id, emails, users)


async def test_release_and_sprint_have_their_projects_ticket_audience(project: Project) -> None:
    await project.write(["ana", "ben"])

    ticket_readers = await project.readers(project.ticket.external_record_id)
    assert ticket_readers == {"ana", "ben"}
    for period in project.periods:
        assert await project.readers(period.external_id) == ticket_readers, period.name


async def test_they_follow_the_project_when_its_audience_changes(project: Project) -> None:
    await project.write(["ana", "ben"])

    await project.processor.on_new_record_groups([(project.group, [_grant(project.emails["cal"])])])

    ticket_readers = await project.readers(project.ticket.external_record_id)
    assert ticket_readers == {"cal"}, "the group's grants are replaced, not added to"
    for period in project.periods:
        assert await project.readers(period.external_id) == ticket_readers, period.name


async def test_stored_on_the_projects_node_and_read_back_typed(project: Project) -> None:
    await project.write(["ana"])

    for period in project.periods:
        record = await project.backend.provider.get_record_by_id(await project.node_id(period.external_id))
        typed = await project.processor.get_typed_record_by_external_id(project.connector_id, period.external_id)
        assert record.record_type is period.record_type
        assert isinstance(typed, ProjectRecord), type(typed)
        assert (typed.status, typed.state_category) == (period.status, period.state_category.value)
