"""A record type is listed only where each record tells its assignees, by a link or by name (``stated_assignees.py``):
"issues with no assignee" counts each record of a listed type whose node names nobody."""

from __future__ import annotations

import pytest

from app.config.constants.arangodb import Connectors, EntityRelations, OriginTypes
from app.connectors.core.base.data_processor.record_people import person_links
from app.connectors.core.base.data_processor.stated_assignees import (
    STATED_ASSIGNEES,
    states_assignees,
)
from app.connectors.sources.atlassian.jira.declaration import jira_declaration
from app.connectors.sources.atlassian.jira.work_fields import WorkFieldIds
from app.connectors.sources.github.declaration import GITHUB_DECLARATION
from app.connectors.sources.linear.declaration import LINEAR_DECLARATION
from app.models.entities import PullRequestRecord, RecordType, TicketRecord

ASSIGNED = EntityRelations.ASSIGNED_TO
CODE_HOSTS = [Connectors.GITHUB, Connectors.GITHUB_TEAMS, Connectors.GITLAB, Connectors.GITLAB_PERSONAL]


@pytest.mark.parametrize(("connector", "declaration"), [
    (Connectors.JIRA, jira_declaration(WorkFieldIds())), (Connectors.LINEAR, LINEAR_DECLARATION), (Connectors.GITHUB, GITHUB_DECLARATION),
], ids=["jira", "linear", "github"])
def test_an_issue_is_listed_where_the_connector_declares_its_assignee(connector: Connectors, declaration: object) -> None:
    declared = {role.role for role in declaration.record_type(RecordType.TICKET.value).roles if role.applicable}
    assert ASSIGNED.value in declared and states_assignees(connector.value, RecordType.TICKET.value)


def test_a_connector_or_a_type_that_is_not_listed_says_nothing() -> None:
    # Zammad and custom sources keep an assignee nobody can be linked to, but tickets stored before they did name nobody.
    for connector in (Connectors.ZENDESK.value, Connectors.ZAMMAD.value, Connectors.CUSTOM_SOURCE.value, None, ""):
        assert not states_assignees(connector, RecordType.TICKET.value)
    assert not any(states_assignees(connector, other) for connector in STATED_ASSIGNEES for other in (RecordType.FILE.value, RecordType.CASE.value, None))


@pytest.mark.parametrize("connector", CODE_HOSTS)
def test_an_issue_links_its_assignee_and_a_pull_request_holds_the_login(connector: Connectors) -> None:
    base = {"record_name": "x", "external_record_id": "1", "version": 1, "origin": OriginTypes.CONNECTOR, "connector_name": connector, "connector_id": "c"}
    issue = TicketRecord(**base, record_type=RecordType.TICKET, is_email_hidden=True, assignee="octo", assignee_source_id=["7"])
    pull = PullRequestRecord(**base, record_type=RecordType.PULL_REQUEST, assignee=["octo"], assignee_email=[])
    assert [link.source_id for link in person_links(issue) if link.edge_type is ASSIGNED] == ["7"]
    assert not [link for link in person_links(pull) if link.edge_type is ASSIGNED] and pull.to_arango_record()["assignee"] == ["octo"]
    assert states_assignees(connector.value, RecordType.PULL_REQUEST.value)
