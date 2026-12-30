"""What the Zendesk connector declares about the tickets it writes (``connector_declaration``).

A ticket links its requester (``REPORTED_BY``). It links no assignee and no submitter: a submitting agent is not
stored (``TICKET_GRANT_MODEL``), and a submitting requester is kept only as the creator's name, which writes no edge. A declaration
states only what the connector writes, so neither role is declared.

Custom fields and the built-in values kept beside them (``custom_fields.BUILTIN_SPECS``) are not declared here. They
are catalog attributes (``custom_fields.py``), and a declaration is readable by every user of the connector, so naming
a field Zendesk shows to staff alone would tell end users it exists.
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
ZENDESK_DECLARATION_VERSION = 2

ZENDESK_DECLARATION = ConnectorDeclaration(
    version=ZENDESK_DECLARATION_VERSION,
    record_types=(
        RecordTypeDeclaration(
            RecordType.TICKET.value,
            roles=(RoleDeclaration(EntityRelations.REPORTED_BY.value),),
            fields=(
                # The status end users see: a custom status's end-user label, else the ticket's status.
                FieldDeclaration("status", (SourceField("status", "Status"),)),
                FieldDeclaration("source_status", (SourceField("custom_status_id", "Ticket status"),
                                                   SourceField("status", "Status"))),
                FieldDeclaration("priority", (SourceField("priority", "Priority"),)),
                FieldDeclaration("item_type", (SourceField("type", "Type"),)),
                # A task's due date; Zendesk shows it to end users too.
                FieldDeclaration("due", (SourceField("due_at", "Due date"),), since=2),
            ),
        ),
    ),
)
