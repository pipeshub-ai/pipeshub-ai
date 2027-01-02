"""What the GitHub connectors (personal and teams, which build records with the same code) declare about the issues and
pull requests they write (``connector_declaration``).

An issue links each assignee (``ASSIGNED_TO``) and the account that opened it (``REPORTED_BY``, and ``AUTHORED_BY``,
since GitHub calls that account the issue's author) by GitHub user id. GitHub keeps no creator apart from that account,
so ``CREATED_BY`` is not applicable and the reporter is the closest.

A pull request links its author (``CREATED_BY`` and ``AUTHORED_BY``), each assignee (``ASSIGNED_TO``) and each requested
reviewer (``REVIEWED_BY``) by GitHub user id. GitHub's listing names only the reviewers still requested, not those who
have already reviewed. A pull request has no reporter. Sub-issue membership is not declared: what a query reads for
it comes from the graph.

Label attributes are not named here. They are catalog attributes (``issue_labels.py``), and a declaration is readable
by every user of the connector, so it names no repository and no label.
"""

from __future__ import annotations

from app.config.constants.arangodb import EntityRelations
from app.connectors.core.interfaces.connector.declaration import (
    ConnectorDeclaration,
    FieldDeclaration,
    RecordTypeDeclaration,
    RoleDeclaration,
    SourceField,
)
from app.models.entities import RecordType

# Raised with any change to what the connector writes for a part declared below; that part's ``since`` takes it too.
GITHUB_DECLARATION_VERSION = 2

GITHUB_DECLARATION = ConnectorDeclaration(
    version=GITHUB_DECLARATION_VERSION,
    record_types=(
        RecordTypeDeclaration(
            RecordType.TICKET.value,
            roles=(
                RoleDeclaration(EntityRelations.ASSIGNED_TO.value),
                RoleDeclaration(EntityRelations.REPORTED_BY.value),
                RoleDeclaration(EntityRelations.AUTHORED_BY.value, since=2),
                RoleDeclaration(EntityRelations.CREATED_BY.value, applicable=False,
                                closest=EntityRelations.REPORTED_BY.value),
            ),
            fields=(
                FieldDeclaration("labels", (SourceField("labels", "Labels"),)),
                FieldDeclaration("item_type", (SourceField("type", "Type"),)),
                FieldDeclaration("milestone", (SourceField("milestone", "Milestone"),)),
            ),
        ),
        RecordTypeDeclaration(
            RecordType.PULL_REQUEST.value,
            roles=(
                RoleDeclaration(EntityRelations.CREATED_BY.value, since=2),
                RoleDeclaration(EntityRelations.AUTHORED_BY.value, since=2),
                RoleDeclaration(EntityRelations.ASSIGNED_TO.value, since=2),
                RoleDeclaration(EntityRelations.REVIEWED_BY.value, since=2),
                RoleDeclaration(EntityRelations.REPORTED_BY.value, applicable=False,
                                closest=EntityRelations.AUTHORED_BY.value, since=2),
            ),
        ),
    ),
)
