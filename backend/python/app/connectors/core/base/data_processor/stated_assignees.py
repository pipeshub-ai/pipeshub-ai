"""Of which records a source tells every assignee, by a link or by name: one with neither has nobody assigned.

That a source's records carry ``ASSIGNED_TO`` (its role carriers) shows itself only once somebody is assigned to something
there. In a source where nobody is, an issue with no assignee looks like a file, of which nothing is known. So the types
where each record tells it by itself stand here. An issue of these connectors links whoever is assigned, and a pull or merge
request holds the logins, linked or not. A connector that keeps nothing of an owner it cannot link must not stand here
(a case owned by a queue, an owner without an address): its record would read as assigned to nobody.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING

from app.config.constants.arangodb import Connectors
from app.models.entities import RecordType

if TYPE_CHECKING:
    from collections.abc import Mapping

_ISSUES = frozenset({RecordType.TICKET.value})
_ISSUES_AND_PULLS = _ISSUES | {RecordType.PULL_REQUEST.value}

STATED_ASSIGNEES: Mapping[str, frozenset[str]] = MappingProxyType({
    **dict.fromkeys((Connectors.JIRA.value, Connectors.JIRA_PERSONAL.value, Connectors.JIRA_CLOUD_PERSONAL.value,
                     Connectors.JIRA_DATA_CENTER.value, Connectors.JIRA_DATA_CENTER_PERSONAL.value,
                     Connectors.LINEAR.value), _ISSUES),
    **dict.fromkeys((Connectors.GITHUB.value, Connectors.GITHUB_TEAMS.value,
                     Connectors.GITLAB.value, Connectors.GITLAB_PERSONAL.value), _ISSUES_AND_PULLS),
})


def states_assignees(connector_name: object, record_type: object) -> bool:
    """Whether each record of the type tells its assignees; False for a connector or a type not listed."""
    return record_type in STATED_ASSIGNEES.get(str(connector_name or ""), frozenset())


__all__ = ["STATED_ASSIGNEES", "states_assignees"]
