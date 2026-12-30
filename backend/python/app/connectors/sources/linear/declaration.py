"""What the Linear connector declares about the records it writes (``connector_declaration``)."""

from __future__ import annotations

from app.config.constants.arangodb import EntityRelations, RecordRelations
from app.connectors.core.interfaces.connector.declaration import (
    ConnectorDeclaration,
    FieldDeclaration,
    LinkDirection,
    Membership,
    RecordTypeDeclaration,
    RoleDeclaration,
    SourceField,
)
from app.models.entities import RecordType

# Raised with any change to what the connector writes for a part declared below; that part's ``since`` takes it too.
LINEAR_DECLARATION_VERSION = 1

LINEAR_DECLARATION = ConnectorDeclaration(
    version=LINEAR_DECLARATION_VERSION,
    record_types=(
        RecordTypeDeclaration(
            RecordType.TICKET.value,
            roles=(
                RoleDeclaration(EntityRelations.ASSIGNED_TO.value),
                RoleDeclaration(EntityRelations.CREATED_BY.value),
                # Linear records who created an issue and nothing separate for who reported it.
                RoleDeclaration(EntityRelations.REPORTED_BY.value, applicable=False, closest=EntityRelations.CREATED_BY.value),
            ),
            fields=(FieldDeclaration("points", (SourceField("estimate", "Estimate"),)),),
            # Sub-issues hang under their parent issue through PARENT_CHILD.
            membership=Membership.parent_child(),
        ),
        RecordTypeDeclaration(
            RecordType.PROJECT.value,
            roles=(RoleDeclaration(EntityRelations.LEAD_BY.value),),
            # A project links to each of its issues (project -> issue), one hop.
            membership=Membership.link(RecordRelations.LINKED_TO.value, LinkDirection.OUT),
        ),
        # A cycle's issues name it in iterationIds by its external id.
        RecordTypeDeclaration(RecordType.ITERATION.value, membership=Membership.in_property("iterationIds")),
    ),
)
