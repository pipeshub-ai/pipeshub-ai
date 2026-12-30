"""What the Salesforce connector declares about the records it writes (``connector_declaration``).

Only the normalised fields are declared, each with the standard field it is read from. Person roles and membership
are left undeclared, so a reader takes them from what the graph shows. A task is declared nothing: no registered
field applies to its record type. Custom fields are not declared: they are
catalog attributes (``custom_fields.py``), and a declaration is readable by every user of the connector, so naming a
field that field-level security hides would tell its readers it exists.
"""

from __future__ import annotations

from app.connectors.core.interfaces.connector.declaration import (
    ConnectorDeclaration,
    FieldDeclaration,
    RecordTypeDeclaration,
    SourceField,
)
from app.models.entities import RecordType

# Raised with any change to what the connector writes for a part declared below; that part's ``since`` takes it too.
SALESFORCE_DECLARATION_VERSION = 1

_TICKET_FIELDS = (
    FieldDeclaration("status", (SourceField("Status", "Status"),)),
    FieldDeclaration("priority", (SourceField("Priority", "Priority"),)),
)

SALESFORCE_DECLARATION = ConnectorDeclaration(
    version=SALESFORCE_DECLARATION_VERSION,
    record_types=(
        RecordTypeDeclaration(
            RecordType.CASE.value,
            fields=(*_TICKET_FIELDS, FieldDeclaration("item_type", (SourceField("Type", "Case Type"),))),
        ),
        RecordTypeDeclaration(
            RecordType.DEAL.value,
            fields=(
                FieldDeclaration("amount", (SourceField("Amount", "Amount"),)),
                FieldDeclaration("close_date", (SourceField("CloseDate", "Close Date"),)),
            ),
        ),
    ),
)
