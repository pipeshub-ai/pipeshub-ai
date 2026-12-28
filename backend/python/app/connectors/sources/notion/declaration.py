"""What the Notion connector declares about the records it writes (``connector_declaration``).

Pages and data sources link who created them (``AUTHORED_BY``) and who last edited them (``LAST_MODIFIED_BY``), from
the object's ``created_by`` and ``last_edited_by``. A page's sub-pages, and a data source's rows, hang under it through
``PARENT_CHILD``.

Database properties are not declared here. They are catalog attributes (``property_attributes.py``), and a declaration
is readable by every user of the connector, so naming a property there would tell people who cannot open its database
that it exists.
"""

from __future__ import annotations

from app.config.constants.arangodb import EntityRelations
from app.connectors.core.interfaces.connector.declaration import (
    ConnectorDeclaration,
    Membership,
    RecordTypeDeclaration,
    RoleDeclaration,
)
from app.models.entities import RecordType

# Raised with any change to what the connector writes for a part declared below; that part's ``since`` takes it too.
NOTION_DECLARATION_VERSION = 1

_ROLES = (
    RoleDeclaration(EntityRelations.AUTHORED_BY.value),
    RoleDeclaration(EntityRelations.LAST_MODIFIED_BY.value),
)

NOTION_DECLARATION = ConnectorDeclaration(
    version=NOTION_DECLARATION_VERSION,
    record_types=tuple(
        RecordTypeDeclaration(t.value, roles=_ROLES, membership=Membership.parent_child())
        for t in (RecordType.WEBPAGE, RecordType.DATASOURCE)
    ),
)
