"""What a Jira site's connector declares about the records it writes (``connector_declaration``).

Shared by the Jira Cloud and Data Center connectors. The story point fields are the site's own custom fields, so the
declaration exists only once the site's field list has been read (``work_field_ids``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.config.constants.arangodb import EntityRelations
from app.connectors.core.interfaces.connector.declaration import (
    ConnectorDeclaration,
    FieldDeclaration,
    Membership,
    PropertyKey,
    RecordTypeDeclaration,
    RoleDeclaration,
    SourceField,
)
from app.models.entities import RecordType

if TYPE_CHECKING:
    from app.connectors.sources.atlassian.jira.work_fields import WorkFieldIds

# Raised with any change to what the connector writes for a part declared below; that part's ``since`` takes it too.
JIRA_DECLARATION_VERSION = 1


def jira_declaration(ids: WorkFieldIds | None) -> ConnectorDeclaration | None:
    """None until the site's field list has been read: the story point fields behind ``points`` are not known."""
    if ids is None:
        return None
    points = (
        FieldDeclaration("points", tuple(SourceField(fid, ids.name_of(fid)) for fid in ids.story_points)),
    ) if ids.story_points else ()
    return ConnectorDeclaration(
        version=JIRA_DECLARATION_VERSION,
        record_types=(
            RecordTypeDeclaration(
                RecordType.TICKET.value,
                roles=tuple(RoleDeclaration(r.value) for r in (
                    EntityRelations.ASSIGNED_TO, EntityRelations.REPORTED_BY, EntityRelations.CREATED_BY,
                )),
                fields=points,
                # Epics and parents hold their children through PARENT_CHILD.
                membership=Membership.parent_child(),
            ),
            # A sprint's issues name it in iterationIds by its external id; a release's name it in fixVersions by name.
            RecordTypeDeclaration(RecordType.ITERATION.value, membership=Membership.in_property("iterationIds")),
            RecordTypeDeclaration(
                RecordType.RELEASE.value, membership=Membership.in_property("fixVersions", PropertyKey.NAME),
            ),
        ),
    )
